"""Exercise the installed hook scheduler against real verification inputs."""

import inspect
import json
import os
import py_compile
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts.backend_inputs import backend_uses_path
from scripts.pytest_evidence import failure_details

PROJECT = Path(__file__).resolve().parents[1]


def git(root, env, *args):
    subprocess.run(["git", *args], cwd=root, env=env, check=True, timeout=15)


def commit_fixture(root, env):
    git(root, env, "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
        "-c", "user.email=test@example.invalid", "commit", "--no-gpg-sign", "-qm", "Baseline")


def run_pre_commit(root, env, *args, timeout=15):
    executable = shutil.which("lefthook")
    assert executable, "Install the required hook tool using scripts/setup-hooks.sh"
    try:
        return subprocess.run(
            [executable, "run", "pre-commit", "--no-auto-install", "--no-stage-fixed", "--no-tty", *args],
            cwd=root, env=env, text=True, capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        error.add_note(f"Hook command {args!r}; pytest worker {os.environ.get('PYTEST_XDIST_WORKER', 'serial')}")
        for label, data in (("stdout", error.stdout), ("stderr", error.stderr)):
            if data:
                error.add_note(f"Last 4096 bytes of {label}:\n{data[-4096:].decode(errors='replace')}")
        raise


def commit_with_contracts(root, env):
    git(root, env, "config", "core.hooksPath", ".git/hooks")
    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, timeout=15)
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    hook_env = {**env, "LEFTHOOK_EXCLUDE": ",".join(name for name in commands if name != "contracts")}
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--no-gpg-sign",
         "-m", "Check the selected contracts inputs"],
        cwd=root, env=hook_env, text=True, capture_output=True, timeout=15,
    )


@pytest.fixture
def hook_env():
    return {key: value for key, value in os.environ.items() if not key.startswith(("LEFTHOOK", "GIT_"))}


@pytest.fixture
def hooks(tmp_path, hook_env):
    git(tmp_path, hook_env, "init", "-q")
    (tmp_path / "scripts").mkdir()
    shutil.copy2(PROJECT / "scripts/contract_inputs.py", tmp_path / "scripts")
    (tmp_path / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    config = yaml.safe_load((PROJECT / "lefthook.yml").read_text())
    config.pop("rc", None)
    for name, command in config["pre-commit"]["commands"].items():
        command["run"] = f"{shlex.quote(sys.executable)} -c {shlex.quote(f'print(\"EXECUTED:{name}\")')}"
    (tmp_path / "lefthook.yml").write_text(yaml.safe_dump(config))
    return tmp_path, hook_env


def staged_checks(hooks, path):
    root, env = hooks
    changed = root / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.touch(exist_ok=True)
    git(root, env, "add", "--", path)
    result = run_pre_commit(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    # Backend input selection happens inside its command and is exercised
    # separately with the real runner. This fixture only checks Lefthook globs.
    return set(re.findall(r"EXECUTED:([a-z-]+)", result.stdout)) - {"backend-evidence", "vitest-evidence"}


@pytest.mark.parametrize("path", [
    "web/src/components/ChatView.tsx", "web/e2e/run.ts", "web/tests/e2eSelection.test.ts",
    "web/vite.config.ts", "web/playwright.config.ts", "web/eslint.config.js", "web/tsconfig.e2e.json",
    "web/patches/pdfjs-dist@6.5.438.patch", "web/src/lib/recordingReplay.json",
    "tests/fixtures/codex-file-change-result.json", "tests/fixtures/wiki-command-cases.json", "server/app_agent_client.js",
])
def test_frontend_inputs_trigger_static_checks(hooks, path):
    assert {"eslint", "tsc"} <= staged_checks(hooks, path)


def test_unrelated_document_does_not_run_product_checks(hooks):
    assert staged_checks(hooks, "docs/user-guide.md") == set()


@pytest.mark.parametrize(("path", "expected"), [
    ("server/models.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
    ("server/routers/sessions.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
    ("server/routers/nested/example.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
    ("server/submission_models.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
    ("server/wiki/contracts.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
    ("server/db/users.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
    ("server/package-resource.json", {"contracts"}),
    ("tests/test_check_runner.py", {"ruff"}),
    ("scripts/check_runner.py", {"ruff"}),
    ("scripts/check.sh", {"ruff"}),
    ("scripts/dump-openapi.py", {"ruff", "contracts"}),
    ("scripts/check-contracts.sh", {"contracts"}),
    ("scripts/generate-contracts.sh", {"contracts"}),
    ("scripts/contract_inputs.py", {"ruff", "contracts"}),
    ("scripts/pytest_worker/sitecustomize.py", {"ruff", "contracts"}),
    ("scripts/snapshot-contract-source.py", {"ruff", "contracts"}),
    ("scripts/staged_source.py", {"ruff", "contracts"}),
    ("scripts/toolchain-env.sh", {"ruff", "eslint", "tsc", "contracts"}),
    ("lefthook.yml", {"ruff", "eslint", "tsc", "contracts"}),
    ("pyproject.toml", {"ruff", "mypy", "contracts"}),
    ("constraints-python.txt", {"ruff", "mypy", "contracts"}),
    ("constraints-wiki.txt", {"contracts"}),
    ("web/release-entry-assets.mjs", {"eslint", "tsc"}),
    ("web/package.json", {"eslint", "tsc", "contracts"}),
    ("web/bun.lock", {"eslint", "tsc", "contracts"}),
    ("web/bunfig.toml", {"contracts"}),
    ("web/src/api/contracts.ts", {"eslint", "tsc", "contracts"}),
    ("docs/implemented/memory.md", {"docs-index"}),
    ("docs/plans/example/plan.md", {"docs-index"}),
])
def test_other_existing_gates_match_direct_and_nested_inputs(hooks, path, expected):
    assert staged_checks(hooks, path) == expected


def test_renaming_contract_out_of_its_original_path_still_runs_check(hooks):
    root, env = hooks
    path = "web/src/api/contracts.ts"
    (root / path).parent.mkdir(parents=True)
    (root / path).write_text("export type Payload = string;\n")
    git(root, env, "add", "--", path)
    commit_fixture(root, env)
    git(root, env, "mv", "--", path, "shifted-contract.md")

    result = run_pre_commit(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXECUTED:contracts" in result.stdout


@pytest.fixture
def pytest_checkout(tmp_path, hook_env):
    root = tmp_path / "moved pytest checkout"
    root.mkdir()
    env = {key: value for key, value in hook_env.items() if not key.startswith("PYTEST_")}
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "1"
    git(root, env, "init", "-q")
    for path in (".gitignore", "lefthook.yml", "pyproject.toml", "scripts/check.sh",
                 "scripts/check_runner.py", "scripts/pytest_diagnostics.py", "scripts/pytest_evidence.py",
                 "scripts/backend_pytest.py", "scripts/backend_inputs.py", "scripts/backend_ledger.py",
                 "scripts/backend_staged.py", "scripts/check_temp.py", "scripts/staged_source.py", "scripts/vitest_project.py",
                 "scripts/check_test_imports.py", "scripts/test-case-imports-baseline.json", "scripts/python_environment.py",
                 "scripts/pytest_worker/octopus_pytest_worker.py", "scripts/pytest_worker/sitecustomize.py",
                 "scripts/git-test-template/hooks/.gitkeep", "scripts/git-test-template/info/exclude",
                 "scripts/toolchain-env.sh"):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(PROJECT / path, target)
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "web").mkdir()
    (root / "web/package.json").write_text('{"name":"pytest-hook-fixture","private":true}\n')
    git(root, env, "add", "--", ".gitignore", "lefthook.yml", "pyproject.toml", "scripts", "web/package.json")
    commit_fixture(root, env)
    source = root / "tests/test_gate.py"
    source.parent.mkdir()
    source.write_text("def test_pass_only(): pass\ndef test_failure(): assert False, 'expected fixture failure'\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    return root, env


def test_local_backend_reuses_a_green_run_without_starting_pytest(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_passes(): pass\n")
    controllers = tmp_path / "controllers"
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path

def pytest_sessionstart(session):
    if not hasattr(session.config, "workerinput"):
        with Path({str(controllers)!r}).open("a") as trace:
            trace.write("controller\\n")
""")
    for name in ("first", "unchanged"):
        if name == "unchanged":
            (root / "docs").mkdir()
            (root / "docs/guide.md").write_text("Edited guide")
            (root / "web/src").mkdir()
            (root / "web/src/Chat.tsx").write_text("export const name = 'UI';\n")
        output = tmp_path / name
        result = subprocess.run(
            ["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
            cwd=root, env=env, text=True, capture_output=True, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    assert controllers.read_text().splitlines() == ["controller"]
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["action"] == "reuse"


def backend_check(root, env, output, *args):
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "pytest", "--output", str(output), *args],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    return result, gate


@pytest.mark.parametrize(("path", "relevant"), [
    ("docs/guide.md", False),
    ("docs/reference/protocol.json", True),
    ("web/src/Chat.tsx", False),
    ("web/vite.config.ts", False),
    ("web/e2e/browser.spec.ts", False),
    ("web/src/lib/typedImportReplyReplay.json", True),
    ("web/src/lib/wsProducerFixtures.json", True),
    ("web/bun.lock", True),
    ("server/app_agent_client.js", True),
    ("tests/test_example_real.py", True),
    ("web/src/.gitattributes", True),
    (".env", False),
    ("unmapped.toml", True),
])
def test_backend_input_boundaries(path, relevant):
    assert backend_uses_path(path) is relevant


def test_backend_retries_only_missing_files_and_preserves_original_failure(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    ready = tmp_path / "provider-ready"
    (root / "tests/test_gate.py").write_text(f"""
from pathlib import Path

def test_flaky():
    assert Path({str(ready)!r}).is_file()
""")
    (root / "tests/test_other.py").write_text("def test_pass(): pass\n")

    failed, first = backend_check(root, env, tmp_path / "failed")
    assert failed.returncode == 1 and first["counts"]["passed"] == 1
    assert first["failed_nodes"] == ["tests/test_gate.py::test_flaky"]
    ready.touch()
    passed, second = backend_check(root, env, tmp_path / "retest")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "⚠ FLAKY" in passed.stdout
    assert (second["action"], second["executed_files"], second["reused_files"]) == ("supplement", 1, 1)
    execution = json.loads(Path(second["execution_context"]).read_text())
    assert execution["targets"] == ["tests/test_gate.py"]
    assert list(execution["phases"]) == ["tests/test_gate.py::test_flaky"]
    original = json.loads(Path(second["retest_report"]).read_text())
    assert original["tests/test_gate.py"]["nodes"] == first["failed_nodes"]
    assert original["tests/test_gate.py"]["report"] == first["report"]


def test_backend_rebuilds_selection_when_an_incremental_file_becomes_live_only(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    trial = root / "tests/test_gate.py"
    trial.write_text("def test_offline(): pass\n")
    (root / "tests/test_other.py").write_text("def test_still_offline(): pass\n")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr

    trial.write_text("import pytest\n@pytest.mark.real\ndef test_live(): assert False\n")
    result, rebuilt = backend_check(root, env, tmp_path / "rebuild")
    assert result.returncode == 0, result.stdout + result.stderr
    assert rebuilt["reason"] == "an incremental file no longer has selected tests"
    assert rebuilt["counts"]["total"] == 1
    assert Path(rebuilt["execution_context"]).name == "pytest-rebuild-execution.json"
    assert json.loads((tmp_path / "rebuild/pytest-execution.json").read_text())["exit_code"] == 5

    trial.write_text(trial.read_text() + "# Different live consumer\n")
    result, changed = backend_check(root, env, tmp_path / "live-change")
    assert result.returncode == 0, result.stdout + result.stderr
    assert changed["reason"] == "shared backend inputs changed"


def test_backend_clears_before_fresh_and_ignores_the_local_dotenv(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text(
        "import os\n\ndef test_dotenv(): assert os.environ['OCTOPUS_ENV_FILE'] == '/dev/null'\n"
    )
    (root / ".env").symlink_to(tmp_path / "outside.env")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr
    ledger = root / ".git/octopus-check/backend.json"
    ledger.write_text('{"version": 99}')
    result, gate = backend_check(root, env, tmp_path / "incompatible")
    assert result.returncode == 0 and gate["action"] == "run", result.stdout + result.stderr

    ledger.unlink()
    ledger.mkdir()
    result, gate = backend_check(root, env, tmp_path / "cannot-clear", "--fresh")
    assert result.returncode == 1 and "backend.json" in gate["reason"]
    assert not (tmp_path / "cannot-clear/pytest-execution.json").exists()


def test_backend_rejects_new_case_imports_before_supplementing(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    gate = root / "tests/test_gate.py"
    gate.write_text("def test_independent(): pass\n")
    (root / "tests/test_other.py").write_text("def test_other(): pass\n")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr

    gate.write_text("from tests.test_other import test_other as helper\n\ndef test_independent(): helper()\n")
    result, failure = backend_check(root, env, tmp_path / "new-import")
    assert result.returncode == 1 and "tests.test_other:test_other" in failure["reason"]
    assert not (tmp_path / "new-import/pytest-execution.json").exists()


def test_backend_rechecks_after_cache_publication_fails(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    path = root / "tests/test_gate.py"
    path.write_text("def test_pass(): pass\n")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr

    path.write_text("def test_changed(): pass\n")
    output = tmp_path / "failed-publication"
    instrument = """
import sys
from scripts import check_runner as runner

save = runner.atomic_json

def fail_publication(path, value, **options):
    if path.name == "backend.json" and "tests/test_gate.py" in value["passed"]:
        raise OSError("retained output but ledger is unwritable")
    return save(path, value, **options)

runner.atomic_json = fail_publication
sys.argv = ["check.sh", *sys.argv[1:]]
raise SystemExit(runner.main())
"""
    result = subprocess.run(["bash", "-c", '. ./scripts/toolchain-env.sh && export PYTHONUNBUFFERED=1 && exec "$@"',
                             "check.sh", str(root / ".venv/bin/python"), "-B", "-c", instrument,
                             "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["counts"]["passed"] == 1 and gate["cache_warning"]

    result, retried = backend_check(root, env, tmp_path / "retry-publication")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (retried["action"], retried["executed_files"]) == ("supplement", 1)


def test_ignored_root_conftest_invalidates_warm_backend_pass(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_pass(): pass\n")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr
    with (root / ".git/info/exclude").open("a") as excludes:
        excludes.write("\n/conftest.py\n")
    (root / "conftest.py").write_text("raise RuntimeError('new root pytest config')\n")
    result, gate = backend_check(root, env, tmp_path / "changed")
    assert result.returncode == 1 and gate["action"] == "run", result.stdout + result.stderr
    assert "new root pytest config" in Path(gate["log"]).read_text()


def test_clean_head_switch_rebuilds_backend_coverage_for_changed_tests(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    gate = root / "tests/test_gate.py"
    gate.write_text("def test_old(): pass\n")
    (root / "tests/test_other.py").write_text("def test_other(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    gate.write_text("def test_new(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    commit_fixture(root, env)
    git(root, env, "checkout", "--detach", "HEAD^")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr
    git(root, env, "checkout", "--detach", "@{-1}")
    result, changed = backend_check(root, env, tmp_path / "new-head")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (changed["action"], changed["executed_files"], changed["reused_files"]) == ("run", 2, 0)
    (root / "CHANGELOG.md").write_text("Documentation only\n")
    git(root, env, "add", "--", "CHANGELOG.md")
    commit_fixture(root, env)
    result, same_coverage = backend_check(root, env, tmp_path / "docs-head")
    assert result.returncode == 0 and same_coverage["action"] == "reuse", result.stdout + result.stderr


def test_timing_write_failure_keeps_pass_uncached(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    ready = tmp_path / "ready"
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_pass(): assert Path({str(ready)!r}).exists()\n"
    )
    with (root / "scripts/pytest_worker/sitecustomize.py").open("a") as startup:
        startup.write("""
import os

if os.environ.get("FIXTURE_NO_TIMING"):
    original_open = Path.open

    def broken_timing(self, mode="r", *args, **kwargs):
        if self.name.endswith("-execution-timing.jsonl") and mode == "xb":
            raise OSError("fixture timing write failure")
        return original_open(self, mode, *args, **kwargs)

    Path.open = broken_timing
""")
    result, failure = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 1 and failure["failed_nodes"] == ["tests/test_gate.py::test_pass"]
    ready.touch()
    result, gate = backend_check(root, {**env, "FIXTURE_NO_TIMING": "1"}, tmp_path / "timing-fault")
    assert result.returncode == 0 and gate["counts"]["passed"] == 1, result.stdout + result.stderr
    assert gate["cache_warning"]
    assert "⚠ FLAKY" in result.stdout
    assert json.loads(Path(gate["retest_report"]).read_text())["tests/test_gate.py"]["report"] == failure["report"]
    ledger = json.loads((root / ".git/octopus-check/backend.json").read_text())
    assert not ledger["passed"] and "tests/test_gate.py" in ledger["failed"]

    result, gate = backend_check(root, env, tmp_path / "retry")
    assert result.returncode == 0 and gate["executed_files"] == 1, result.stdout + result.stderr


def test_local_backend_rejects_edit_during_environment_recheck(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    test_file = root / "tests/test_gate.py"
    test_file.write_text("def test_pass(): pass\n")
    changed = "def test_changed(): assert False\n"
    first_probe = tmp_path / "first-probe"
    preamble = f"""
from pathlib import Path

marker = Path({str(first_probe)!r})
if marker.is_file():
    Path({str(test_file)!r}).write_text({changed!r})
else:
    marker.touch()
"""
    with (root / "scripts/python_environment.py").open("a") as script:
        script.write(f"\n_INSPECT = {preamble!r} + _INSPECT\n")

    output = tmp_path / "drift"
    result, gate = backend_check(root, env, output)
    assert test_file.read_text() == changed and gate["counts"]["passed"] == 1
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads((output / "results.json").read_text())
    assert report["inputs_changed"] and not report["success"]
    assert report["changed_paths"] == ["tests/test_gate.py"]
    assert not (root / ".git/octopus-check/backend.json").exists()


def test_joint_local_check_rejects_input_drift_from_later_gate(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_pass(): pass\n")
    (root / "scripts/gen-docs-index.py").write_text(
        'from pathlib import Path\nPath("tests/test_gate.py").write_text("def test_changed(): assert False\\n")\n'
    )
    output = tmp_path / "joint"
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "pytest", "--gate", "docs-index", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads((output / "results.json").read_text())
    assert not report["success"] and report["inputs_changed"]
    assert report["changed_paths"] == ["tests/test_gate.py"]


def test_cold_release_and_linked_worktree_do_not_use_the_local_ledger(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_here(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr
    ledger = root / ".git/octopus-check/backend.json"
    evidence = ledger.read_bytes()
    result, cold = backend_check(root, env, tmp_path / "release", "--release")
    assert result.returncode == 0, result.stdout + result.stderr
    assert cold["executed_files"] == 1 and ledger.read_bytes() == evidence

    checkout = tmp_path / "second-worktree"
    git(root, env, "worktree", "add", "--detach", str(checkout))
    (checkout / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (checkout / "tests/test_gate.py").write_text("def test_here(): assert False\n")
    try:
        result, failed = backend_check(checkout, env, tmp_path / "second")
        assert result.returncode == 1 and failed["reason"] == "no usable backend ledger"
    finally:
        git(root, env, "worktree", "remove", "--force", str(checkout))
    result, reused = backend_check(root, env, tmp_path / "original-worktree")
    assert result.returncode == 0 and reused["action"] == "reuse"


def install_check_commit_hook(root, env, gate):
    subprocess.run(["lefthook", "install"], cwd=root, env=env, check=True, capture_output=True, timeout=15)
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    env["LEFTHOOK_EXCLUDE"] = ",".join(name for name in commands if name != gate)
    return ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--no-gpg-sign", "-qm", "Test installed hook"]


def install_backend_commit_hook(root, env):
    return install_check_commit_hook(root, env, "backend-evidence")


def test_real_commit_reuses_local_pass_for_the_active_index(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_green(): pass\n")
    alternate_index = tmp_path / "alternate-index"
    shutil.copyfile(root / ".git/index", alternate_index)
    command = install_backend_commit_hook(root, env)
    result, _ = backend_check(root, env, tmp_path / "local")
    assert result.returncode == 0, result.stdout + result.stderr
    (root / "web/src").mkdir()
    (root / "web/src/browser.ts").write_text("export const answer = 42;\n")
    active = {**env, "GIT_INDEX_FILE": str(alternate_index)}
    git(root, active, "add", "--", "tests/test_gate.py")
    output = tmp_path / "commit"
    result = subprocess.run(command, cwd=root, env={**active, "OCTOPUS_PYTEST_OUTPUT": str(output)},
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("reuse", 0, 1)
    assert not (output / "pytest-execution.json").exists()


@pytest.mark.parametrize("event", ["git-cancel", "index-change"])
def test_real_commit_retires_pytest_and_revokes_stale_passes(pytest_checkout, tmp_path, event):
    root, env = pytest_checkout
    test = root / "tests/test_gate.py"
    original = "def test_initial(): pass\n"
    test.write_text(original)
    (root / "tests/test_other.py").write_text("def test_other(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    command = install_backend_commit_hook(root, env)
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr
    ready = tmp_path / "ready"
    finish = tmp_path / "finish"
    test.write_text(f"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

def test_in_progress():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"], start_new_session=True)
    state = json.dumps([os.getpid(), child.pid, os.environ["OCTOPUS_CHECK_RUNTIME"]])
    marker = Path({str(ready)!r})
    marker.with_suffix(".tmp").write_text(state)
    marker.with_suffix(".tmp").replace(marker)
    deadline = time.monotonic() + 15
    while not Path({str(finish)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.02)
""")
    git(root, env, "add", "--", "tests/test_gate.py")
    output = tmp_path / "in-flight"
    with subprocess.Popen(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(output)},
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            worker, child, temporary = json.loads(ready.read_text())
            if event == "git-cancel":
                process.terminate()
            else:
                (root / "CHANGELOG.md").write_text("Changed index\n")
                git(root, env, "add", "--", "CHANGELOG.md")
                finish.touch()
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode, stdout + stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=20)
    assert all(not Path(f"/proc/{pid}").exists() for pid in (worker, child))
    assert not Path(temporary).exists()
    report = json.loads((output / "results.json").read_text())
    if event == "git-cancel":
        assert report["state"] == "interrupted"
    else:
        assert report["inputs_changed"] and "CHANGELOG.md" in report["changed_paths"]

    test.write_text(original)
    result, gate = backend_check(root, env, tmp_path / "after-revert")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("supplement", 1, 1)


@pytest.mark.parametrize("difference", [
    "hidden", "ignored-deletion", "ignored-fixture", "ignored-link-target", "partial", "intent-to-add", "crlf",
    "symlink-chain",
])
def test_real_commit_rejects_related_checkout_differences(pytest_checkout, tmp_path, difference):
    root, env = pytest_checkout
    path = root / "tests/fixture.txt"
    path.write_text("present\n")
    (root / ".gitignore").write_text((root / ".gitignore").read_text() + "\ntests/fixture.txt\n")
    git(root, env, "add", "--", ".gitignore")
    if difference != "ignored-fixture":
        git(root, env, "add", "-f", "--", "tests/fixture.txt")
    if difference == "crlf":
        (root / ".gitattributes").write_text("tests/fixture.txt text eol=crlf\n")
        git(root, env, "add", "--", ".gitattributes")
    if difference == "symlink-chain":
        (root / "web/src").mkdir()
        path = root / "web/src/intermediate"
        path.symlink_to("../../tests/green.txt")
        (root / "tests/linked").symlink_to("../web/src/intermediate")
        (root / "tests/green.txt").write_text("green\n")
        (root / "tests/red.txt").write_text("red\n")
        git(root, env, "add", "--", "web/src/intermediate", "tests")
    commit_fixture(root, env)
    (root / "tests/test_gate.py").write_text("def test_staged(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    if difference == "hidden":
        git(root, env, "update-index", "--assume-unchanged", "tests/fixture.txt")
        path.write_text("hidden change\n")
    elif difference == "ignored-deletion":
        git(root, env, "rm", "--cached", "--", "tests/fixture.txt")
    elif difference == "ignored-fixture":
        (root / "tests/test_gate.py").write_text(
            'from pathlib import Path\ndef test_fixture(): assert Path("tests/fixture.txt").read_text() == "present\\n"\n'
        )
        git(root, env, "add", "--", "tests/test_gate.py")
    elif difference == "ignored-link-target":
        path = root / "test-results/backend-fixture.txt"
        path.parent.mkdir()
        path.write_text("present\n")
        (root / ".git/info/exclude").write_text("test-results/\n")
        (root / "tests/linked.txt").symlink_to("../test-results/backend-fixture.txt")
        (root / "tests/test_gate.py").write_text(
            'from pathlib import Path\ndef test_fixture(): assert Path("tests/linked.txt").read_text() == "present\\n"\n'
        )
        git(root, env, "add", "--", "tests/test_gate.py", "tests/linked.txt")
    elif difference == "partial":
        path = root / "tests/test_gate.py"
        path.write_text(path.read_text() + "# unstaged\n")
    elif difference == "intent-to-add":
        path = root / "tests/test_added.py"
        path.write_text("def test_added(): pass\n")
        git(root, env, "add", "-N", "--", "tests/test_added.py")
    elif difference == "crlf":
        (root / "tests/test_gate.py").write_text(
            'from pathlib import Path\ndef test_newlines(): assert Path("tests/fixture.txt").read_bytes() == b"present\\n"\n'
        )
        git(root, env, "add", "--", "tests/test_gate.py")
        assert not subprocess.check_output(["git", "diff", "--name-only"], cwd=root, env=env)
        local, _ = backend_check(root, env, tmp_path / "local")
        assert local.returncode == 0, local.stdout + local.stderr
    elif difference == "symlink-chain":
        (root / "tests/test_gate.py").write_text(
            'from pathlib import Path\ndef test_link(): assert Path("tests/linked").read_text() == "green\\n"\n'
        )
        git(root, env, "add", "--", "tests/test_gate.py")
        path.unlink()
        path.symlink_to("../../tests/red.txt")
        git(root, env, "add", "--", "web/src/intermediate")
        path.unlink()
        path.symlink_to("../../tests/green.txt")

    command = install_backend_commit_hook(root, env)
    output = tmp_path / "rejected"
    result = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(output)},
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert path.relative_to(root).as_posix() in gate["reason"]
    assert not (output / "pytest-execution.json").exists()
    if difference in {"ignored-fixture", "ignored-link-target"}:
        with (root / ".git/info/exclude").open("a") as exclude:
            exclude.write("\nweb/dist/\n")
        dist = root / "web/dist"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("<html></html>\n")
        git(root, env, "add", "-f", "--", path.relative_to(root).as_posix())
        result = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "matching")},
                                text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
    if difference == "crlf":
        assert "backend input differences" in gate["reason"]
        path.unlink()
        git(root, env, "checkout-index", "--", "tests/fixture.txt")
        assert path.read_bytes() == b"present\r\n"
        (root / "tests/test_gate.py").write_text(
            'from pathlib import Path\ndef test_newlines(): assert Path("tests/fixture.txt").read_bytes() == b"present\\r\\n"\n'
        )
        git(root, env, "add", "--", "tests/test_gate.py")
        result = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "matching")},
                                text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("event", ["publish", "reuse", "final-publish", "final-reuse", "final-skip", "final-cancel", "attributes"])
def test_real_commit_rejects_index_change_during_finalization(pytest_checkout, tmp_path, event):
    root, env = pytest_checkout
    script = root / "scripts/check_runner.py"
    source = script.read_text()
    script.write_text(source.replace('if __name__ == "__main__":', '''
_atomic = atomic_json

def stage_late_edit():
    Path("tests/test_gate.py").write_text("def test_changed(): assert False\\n")
    subprocess.run(["git", "add", "--", "tests/test_gate.py"], check=True)

def save_with_late_edit(path, value, **options):
    event = os.environ.get("FIXTURE_EDIT_DURING")
    if (event in ("final-publish", "final-reuse", "final-skip", "final-cancel") and path.name == "results.json"
            and value["state"] == "complete" and value["success"]):
        if event == "final-cancel":
            pid = int(os.environ["FIXTURE_GIT_PID"])
            caller = os.pidfd_open(pid)
            try:
                os.kill(pid, signal.SIGTERM)
                assert select.select([caller], [], [], 5)[0]
            finally:
                os.close(caller)
        else:
            stage_late_edit()
    if event == "publish" and path.name == "backend.json" and value["passed"]:
        check = options["before_replace"]

        def before_replace():
            # The replacement is ready, and the final publication guard is next.
            stage_late_edit()
            return check()

        options["before_replace"] = before_replace
    _atomic(path, value, **options)
    if (event == "reuse" and path.name == "results.json" and value["state"] == "incomplete"
            and value["gates"][0].get("action") == "reuse" and not value["inputs_changed"]):
        stage_late_edit()

atomic_json = save_with_late_edit

if __name__ == "__main__":'''))
    git(root, env, "add", "--", "scripts/check_runner.py")
    commit_fixture(root, env)
    test = root / "tests/test_gate.py"
    if event == "attributes":
        (root / "tests/fixture.txt").write_bytes(b"present\n")
        test.write_text(r"""
from pathlib import Path

def test_staged():
    assert Path("tests/fixture.txt").read_bytes() == b"present\n"
    Path(".git/info/attributes").write_text("tests/fixture.txt text eol=crlf\n")
""")
    else:
        test.write_text("def test_staged(): pass\n")
    git(root, env, "add", "--", "tests")
    if event == "final-skip":
        commit_fixture(root, env)
        (root / "CHANGELOG.md").write_text("Documentation only\n")
        git(root, env, "add", "--", "CHANGELOG.md")
    command = install_backend_commit_hook(root, env)
    if event == "final-cancel":
        command = ["bash", "-c", 'export FIXTURE_GIT_PID=$$; exec "$@"', "commit", *command]
    ledger = root / ".git/octopus-check/backend.json"
    prior = None
    if event in ("reuse", "final-reuse"):
        result, _ = backend_check(root, env, tmp_path / "local")
        assert result.returncode == 0, result.stdout + result.stderr
        prior = ledger.read_bytes()
    output = tmp_path / "late-edit"
    result = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(output), "FIXTURE_EDIT_DURING": event},
                            text=True, capture_output=True, timeout=30)
    if event == "final-cancel":
        assert result.returncode == -signal.SIGTERM, result.stdout + result.stderr
        report = json.loads((output / "results.json").read_text())
        assert report["state"] == "interrupted" and not report["success"]
        assert not ledger.exists()
        return
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads((output / "results.json").read_text())
    assert report["inputs_changed"] and not report["success"]
    assert report["changed_paths"] == ["tests/fixture.txt" if event == "attributes" else "tests/test_gate.py"]
    if event == "final-skip":
        assert report["gates"][0]["action"] == "skip"
        assert not (output / "pytest-execution.json").exists()
        assert not ledger.exists()
    elif prior is None:
        assert report["gates"][0]["counts"]["passed"] == 1
        assert not ledger.exists()
    else:
        assert report["gates"][0]["executed_files"] == 0
        assert ledger.read_bytes() == prior


def test_real_commit_follows_index_links_when_deciding_to_skip(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    fixtures = root / "web/src"
    fixtures.mkdir()
    original = fixtures / "index fixture.md"
    alternative = fixtures / "worktree fixture.md"
    original.write_text("green\n")
    alternative.write_text("green\n")
    link = root / "tests/fixture"
    link.symlink_to("../web/src/index fixture.md")
    (root / "tests/test_gate.py").write_text(
        'from pathlib import Path\ndef test_fixture(): assert Path("tests/fixture").read_text() == "green\\n"\n'
    )
    git(root, env, "add", "--", "tests", "web/src")
    commit_fixture(root, env)
    link.unlink()
    link.symlink_to("../web/src/worktree fixture.md")
    command = install_backend_commit_hook(root, env)

    (root / "CHANGELOG.md").write_text("Documentation only\n")
    git(root, env, "add", "--", "CHANGELOG.md")
    output = tmp_path / "unrelated"
    result = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(output)},
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((output / "results.json").read_text())["gates"][0]["action"] == "skip"
    assert not (output / "pytest-execution.json").exists()

    original.write_text("red\n")
    git(root, env, "add", "--", "web/src/index fixture.md")
    output = tmp_path / "related"
    result = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(output)},
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "tests/fixture" in json.loads((output / "results.json").read_text())["gates"][0]["reason"]
    assert not (output / "pytest-execution.json").exists()


@pytest.mark.parametrize("event", ["index-change", "worktree-change", "attributes-change", "cancel"])
def test_real_commit_guards_the_final_git_filter(pytest_checkout, tmp_path, event):
    root, env = pytest_checkout
    counts, ready, release = (tmp_path / name for name in ("filter-count", "filter-ready", "filter-release"))
    filtr = tmp_path / "filter.py"
    filtr.write_text(f"""
import os
import sys
import time
from pathlib import Path

contents = sys.stdin.buffer.read()
counts = Path({str(counts)!r})
number = int(counts.read_text()) + 1 if counts.is_file() else 1
counts.write_text(str(number))
if number == 2:
    marker = Path({str(ready)!r})
    marker.with_suffix(".tmp").write_text(str(os.getpid()))
    marker.with_suffix(".tmp").replace(marker)
    until = time.monotonic() + 25
    while not Path({str(release)!r}).exists() and time.monotonic() < until:
        time.sleep(0.02)
sys.stdout.buffer.write(contents)
""")
    (root / ".gitattributes").write_text("tests/fixture.txt filter=fixture\n")
    (root / "tests/fixture.txt").write_text("green\n")
    trial = root / "tests/test_gate.py"
    trial.write_text("def test_pass(): pass\n")
    git(root, env, "config", "filter.fixture.smudge", shlex.join([sys.executable, str(filtr)]))
    git(root, env, "add", "--", ".gitattributes", "tests")
    command = install_backend_commit_hook(root, env)
    output = tmp_path / "commit"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    hook_env = {**env, "OCTOPUS_PYTEST_OUTPUT": str(output), "TMPDIR": str(scratch)}
    with subprocess.Popen(command, cwd=root, env=hook_env, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as git_process:
        try:
            until = time.monotonic() + 15
            while not ready.exists() and git_process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert ready.exists(), git_process.poll()
            pid = int(ready.read_text())
            assert len(list(scratch.glob("octopus-converted-inputs-*"))) == 1
            if event == "cancel":
                git_process.terminate()
            else:
                if event == "attributes-change":
                    (root / ".git/info/attributes").write_text("tests/fixture.txt -filter text eol=crlf\n")
                else:
                    trial.write_text("def test_fail(): assert False\n")
                    if event == "index-change":
                        git(root, env, "add", "--", "tests/test_gate.py")
                release.touch()
            stdout, stderr = git_process.communicate(timeout=10)
            assert git_process.returncode, stdout + stderr
        finally:
            release.touch()
            if git_process.poll() is None:
                git_process.kill()
            git_process.communicate(timeout=30)

    assert not Path(f"/proc/{pid}").exists()
    assert not list(scratch.glob("octopus-converted-inputs-*"))
    report = json.loads((output / "results.json").read_text())
    assert not report["success"]
    if event == "cancel":
        assert report["state"] == "interrupted"
    else:
        assert report["inputs_changed"]
        expected = "tests/fixture.txt" if event == "attributes-change" else "tests/test_gate.py"
        assert report["changed_paths"] == [expected]
    assert not (root / ".git/octopus-check/backend.json").exists()


def test_release_pytest_reports_assertion_failure_after_finishing_the_full_selection(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "full evidence"
    tests = root / "tests"
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    (tests / "test_wiki_failure.py").write_text("def test_failure(): assert False, 'ordinary wiki failure'\n")
    (tests / "test_wiki_probe.py").write_text("""
import pytest

@pytest.mark.skip
def test_skip(): pass

@pytest.mark.xfail(reason="")
def test_xfail(): assert False

@pytest.mark.xfail
def test_xpass(): pass
""")

    result = subprocess.run(["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "failed"
    assert gate["counts"] == {"total": 5, "passed": 2, "failed": 1, "skipped": 2, "errors": 0}
    assert gate["failed_nodes"] == ["tests/test_wiki_failure.py::test_failure"]
    assert "ordinary wiki failure" in Path(gate["log"]).read_text()


@pytest.mark.parametrize("mode", ["--release", "--ci"])
def test_cold_backend_entry_runs_one_controller_and_retains_native_evidence(pytest_checkout, tmp_path, mode):
    root, env = pytest_checkout
    tests = root / "tests"
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    (tests / "test_wiki_probe.py").write_text("def test_wiki(): pass\n")
    controllers = tmp_path / "controllers.txt"
    (tests / "conftest.py").write_text(f"""
from pathlib import Path

def pytest_sessionstart(session):
    if not hasattr(session.config, 'workerinput'):
        with Path({str(controllers)!r}).open('a') as stream:
            print(session.config.args, file=stream)
""")
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    output = tmp_path / "cold evidence"
    scheduling = ["--pytest-dist", "worksteal"] if mode == "--ci" else []

    result = subprocess.run(["./scripts/check.sh", mode, "--gate", "pytest", "--output", str(output), *scheduling],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 0, result.stdout + result.stderr
    assert controllers.read_text().splitlines() == ["['tests/']"]
    evidence = json.loads((output / "results.json").read_text())
    assert evidence["success"] and evidence["inputs_changed"] is False
    assert {"head", "inputs_sha256", "env_sha256"} <= evidence.keys()
    assert {"inputs_before", "inputs_after"}.isdisjoint(evidence)
    [gate] = evidence["gates"]
    assert gate["counts"] == {"total": 2, "passed": 2, "failed": 0, "skipped": 0, "errors": 0}
    assert gate["failed_nodes"] == []
    assert {"argv", "modules"}.isdisjoint(gate)
    assert len(ET.parse(gate["report"]).findall(".//testcase")) == 2
    assert Path(gate["log"]).is_file()
    diagnostics = json.loads((output / "pytest-execution.json").read_text())
    assert diagnostics["workers_started"] == 2
    assert diagnostics["distribution"] == ("worksteal" if scheduling else "loadfile")


@pytest.mark.parametrize(("scenario", "test", "hooks", "reason"), [
    ("empty", "", "", "collected no selected tests"),
    ("collection", "def test_invalid(: pass", "", "collection"),
    ("mismatched-collection", "def test_one(): pass\ndef test_two(): pass", """
def pytest_collection_modifyitems(config, items):
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw0':
        items.pop()
""", "collection"),
    ("missing-phases", "def test_ok(): pass", "def pytest_runtest_protocol(item): return True", "pytest results: missing"),
    ("crash", "def test_crash(): os._exit(7)", "", "workers did not finish normally"),
    ("late-exception", "def test_ok(): pass", """
def pytest_unconfigure(config):
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw0':
        raise RuntimeError('worker cleanup crashed')
""", "did not confirm normal shutdown"),
    ("late-zero-exit", "def test_ok(): pass", """
def pytest_unconfigure(config):
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw0':
        os._exit(0)
""", "worker shutdown: missing"),
    ("outer-wrapper-exception", "def test_ok(): pass", """
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    result = yield
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw0':
        raise RuntimeError('outer worker wrapper failed')
    return result
""", "worker"),
    ("outer-wrapper-zero-exit", "def test_ok(): pass", """
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    result = yield
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw0':
        os._exit(0)
    return result
""", "worker shutdown: missing"),
    ("truncated-worker-events", "def test_ok(): pass", """
import atexit
from pathlib import Path

def pytest_configure(config):
    if not hasattr(config, 'workerinput'):
        events = Path(os.environ['OCTOPUS_PYTEST_WORKER_EVENTS'])
        atexit.register(events.write_text, '')
""", "worker shutdown: missing"),
    ("incomplete-worker-event", "def test_ok(): pass", """
import atexit
from pathlib import Path

def pytest_configure(config):
    if not hasattr(config, 'workerinput'):
        events = Path(os.environ['OCTOPUS_PYTEST_WORKER_EVENTS'])
        atexit.register(lambda: events.write_bytes(events.read_bytes().removesuffix(b'\\n')))
""", "diagnostics ended with an incomplete row"),
    ("swallowed-exit", "def test_ok(): pass", """
def pytest_sessionfinish(session):
    if getattr(session.config, 'workerinput', {}).get('workerid') == 'gw0':
        pytest.exit('worker sessionfinish exited early', returncode=0)
""", "worker"),
    ("hidden-teardown", """
@pytest.fixture
def broken_finalizer():
    yield
    raise RuntimeError('unexpected finalizer error')

@pytest.mark.xfail
def test_xfail_teardown(broken_finalizer):
    assert False
""", "", "unexpected teardown exception"),
])
def test_cold_backend_rejects_incomplete_native_execution(pytest_checkout, tmp_path, scenario, test, hooks, reason):
    root, env = pytest_checkout
    tests = root / "tests"
    (tests / "test_gate.py").write_text(f"import os\nimport pytest\n{test}\n")
    (tests / "conftest.py").write_text(f"import os\nimport pytest\n{hooks}\n")
    output = tmp_path / "failed evidence"
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"

    result = subprocess.run(["./scripts/check.sh", "--ci", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    summary = json.loads((output / "results.json").read_text())
    [gate] = summary["gates"]
    assert not summary["success"] and gate["status"] == "failed"
    assert reason in gate["reason"], (gate, result.stdout)
    if scenario == "mismatched-collection":
        assert "Different tests were collected" in Path(gate["log"]).read_text()
    if scenario == "collection":
        diagnostics = json.loads((output / "pytest-execution.json").read_text())
        [failure] = [item for item in diagnostics["failures"] if item["nodeid"] == "tests/test_gate.py"]
        assert failure["phase"] == "collection" and failure["worker"] in {"gw0", "gw1"}
        assert "SyntaxError" in failure["error"]
    if scenario == "outer-wrapper-exception":
        events = (output / "pytest-execution-worker-events.jsonl").read_text().splitlines()
        assert any("outer worker wrapper failed" in (json.loads(line)["exception"] or "") for line in events)
    if scenario == "hidden-teardown":
        diagnostics = json.loads((output / "pytest-execution.json").read_text())
        [nodeid] = gate["failed_nodes"]
        assert nodeid == "tests/test_gate.py::test_xfail_teardown"
        assert "unexpected finalizer error" in diagnostics["raw_teardown_failures"][nodeid]


def test_cold_backend_rejects_ignored_input_drift_after_execution(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    fixture = root / "tests" / "generated.json"
    fixture.write_text("1")
    (root / ".gitignore").write_text("tests/generated.json\n")
    (root / "tests" / "test_gate.py").write_text(f"""
from pathlib import Path

def test_edit():
    Path({str(fixture)!r}).write_text('2')
""")
    output = tmp_path / "drift evidence"

    result = subprocess.run(["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    summary = json.loads((output / "results.json").read_text())
    [gate] = summary["gates"]
    assert summary["inputs_changed"] and not summary["success"]
    assert "tests/generated.json" in summary["evidence_errors"][0]
    assert gate["status"] == "failed"
    assert gate["counts"]["passed"] == 1


@pytest.fixture
def vitest_checkout(pytest_checkout):
    root, env = pytest_checkout
    web = root / "web"
    modules = web / "node_modules"
    modules.mkdir()
    (modules / "vitest").symlink_to(PROJECT / "web/node_modules/vitest", target_is_directory=True)
    command = "node node_modules/vitest/vitest.mjs run --maxWorkers=1"
    (web / "package.json").write_text(json.dumps({
        "name": "vitest-project-fixture", "type": "module",
        "scripts": {f"test:{project}": f"{command} --project={project}" for project in ("frontend", "tooling")},
    }))
    evidence = json.dumps(str(PROJECT / "web/tests/vitestEvidence.ts"))
    (web / "vite.config.ts").write_text(f"""
import {{ defineConfig }} from 'vitest/config';
import {{ ForksPoolWorker }} from 'vitest/node';
import {{ VitestEvidence }} from {evidence};
const reporter = new VitestEvidence(process.env.OCTOPUS_VITEST_EVIDENCE_DIR);
const verification = {{ name: 'report', configureVitest({{ vitest }}) {{
  if (!vitest.config.reporters.includes(reporter)) vitest.config.reporters.push(reporter);
}} }};
if (process.env.OCTOPUS_E2E_SCOPE === 'bogus') throw new Error('Unknown E2E state scope');
class FailingWorker extends ForksPoolWorker {{
  async stop() {{
    await super.stop();
    throw new Error('pool fixture stop failure');
  }}
}}
const pool = {{ name: 'verification-pool', createPoolWorker: options => new FailingWorker(options) }};
const verifyPool = process.env.NODE_ENV === 'verify-pool';
export default defineConfig({{ test: {{ teardownTimeout: verifyPool ? 400 : 10000, projects: [
  {{ extends: true, plugins: [verification],
    test: {{ name: 'frontend', include: ['*.test.ts', 'src/**/*.test.ts'] }} }},
  {{ extends: true, plugins: [verification], test: {{
    name: 'tooling', include: ['tests/*.test.ts'],
    globalSetup: process.env.NODE_ENV === 'verify-close' ? './tests/close.ts' : undefined,
    pool: verifyPool ? pool : 'forks',
  }} }},
] }} }});
""")
    source = """
import { expect, test } from 'vitest';
test('example', () => expect(2 + 2).toBe(4));
test.skip('intentional skip', () => {});
test.todo('future case');
"""
    for folder in ("src", "tests"):
        (web / folder).mkdir()
        (web / folder / "smoke.test.ts").write_text(source)
    return root, env


def test_cold_ci_allows_vite_to_create_its_cache_on_a_fresh_install(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    output = tmp_path / "fresh ci evidence"

    result = subprocess.run(["./scripts/check.sh", "--ci", "--gate", "pytest", "--gate", "vitest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert (root / "web/node_modules/.vite-temp").is_dir(), result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = json.loads((output / "results.json").read_text())
    assert evidence["success"] and evidence["inputs_changed"] is False
    assert [(gate["id"], gate["counts"]["passed"]) for gate in evidence["gates"]] == [
        ("pytest", 1), ("vitest-frontend", 1), ("vitest-tooling", 1),
    ]
    assert not (root / ".git/octopus-check").exists()


def test_tooling_fixture_does_not_inherit_outer_playwright_reservation(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    control = tmp_path / "outer-control"
    control.mkdir()
    smoke = root / "web/tests/smoke.test.ts"
    smoke.write_text(smoke.read_text() + """
test('fixture child cannot join the outer browser reservation', () => {
  expect(process.env.OCTOPUS_TARGETED_CHECK_DIR).toBeUndefined();
});
""")
    result = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "vitest-tooling", "--output", str(tmp_path / "evidence")],
        cwd=root, env={**env, "OCTOPUS_TARGETED_CHECK_DIR": str(control)}, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_vitest_project_gates_reuse_only_unchanged_inputs(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    web = root / "web"
    source = (web / "src/smoke.test.ts").read_text()

    def actions(label, *options):
        output = tmp_path / label
        result = subprocess.run(
            ["./scripts/check.sh", "--gate", "vitest-frontend", "--gate", "vitest-tooling", "--output", str(output),
             *options], cwd=root, env=env, text=True, capture_output=True, timeout=25,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        evidence = json.loads((output / "results.json").read_text())
        assert evidence["success"]
        return {gate["id"]: gate["action"] for gate in evidence["gates"]}

    assert actions("first") == {"vitest-frontend": "run", "vitest-tooling": "run"}
    assert actions("warm") == {"vitest-frontend": "reuse", "vitest-tooling": "reuse"}
    (web / "src/smoke.test.ts").write_text(source + "// frontend edit\n")
    assert actions("frontend") == {"vitest-frontend": "run", "vitest-tooling": "reuse"}
    (root / "server").mkdir()
    (root / "server/app_agent_client.js").write_text("// tooling edit\n")
    assert actions("tooling") == {"vitest-frontend": "reuse", "vitest-tooling": "run"}
    ledgers = list((root / ".git/octopus-check").glob("vitest-*.json"))
    assert len(ledgers) == 2
    before = [path.stat().st_ino for path in ledgers]
    assert actions("ci", "--ci") == {"vitest-frontend": "run", "vitest-tooling": "run"}
    assert [path.stat().st_ino for path in ledgers] == before
    assert actions("after-ci") == {"vitest-frontend": "reuse", "vitest-tooling": "reuse"}
    (web / "root.test.ts").write_text(source)
    assert actions("new-root-test") == {"vitest-frontend": "run", "vitest-tooling": "reuse"}
    fixtures = root / "tests/fixtures"
    fixtures.mkdir()
    (fixtures / "wiki-command-cases.json").write_text("[]\n")
    assert actions("new-shared-fixture") == {"vitest-frontend": "run", "vitest-tooling": "run"}
    ignored = web / "src/test-results/extra.test.ts"
    ignored.parent.mkdir()
    ignored.write_text(source)
    assert actions("new-nested-ignored-test") == {"vitest-frontend": "run", "vitest-tooling": "reuse"}


@pytest.mark.parametrize("fault", ["close", "worker", "pool-stop"])
def test_vitest_failed_project_does_not_leave_a_pass(vitest_checkout, tmp_path, fault):
    root, env = vitest_checkout
    (root / "web/tests/close.ts").write_text(
        "export default function setup() { return () => {\n"
        "  process.stdout.write('closing without a newline');\n"
        "  process.stderr.write('controller stderr without a newline');\n"
        "  throw new Error('close fixture failure');\n"
        "}; }\n"
    )
    ledger = root / ".git/octopus-check/vitest-tooling.json"

    def check(label, environment):
        output = tmp_path / label
        result = subprocess.run(
            ["./scripts/check.sh", "--gate", "vitest-tooling", "--output", str(output)],
            cwd=root, env=environment, text=True, capture_output=True, timeout=20,
        )
        [row] = json.loads((output / "results.json").read_text())["gates"]
        return result, row

    result, _ = check("warm", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ledger.exists()
    source = root / "web/tests/smoke.test.ts"
    passing = source.read_text()
    if fault == "close":
        broken_env = {**env, "NODE_ENV": "verify-close"}
    elif fault == "pool-stop":
        broken_env = {**env, "NODE_ENV": "verify-pool"}
    else:
        broken_env = env
        source.write_text("import { test } from 'vitest'; test('worker crash', () => process.exit(42));\n")
    result, row = check("failed", broken_env)
    assert result.returncode == 1 and row["status"] == "failed", result.stdout + result.stderr
    if fault in {"close", "pool-stop"}:
        assert row["returncode"] != 0 and row["counts"]["passed"] == 1
        expected = "error during close Error: close fixture failure" if fault == "close" else "Failed to terminate"
        assert expected in Path(row["log"]).read_text()
    assert not ledger.exists()
    source.write_text(passing)
    result, row = check("recovery", env)
    assert result.returncode == 0 and row["action"] == "run", result.stdout + result.stderr
    assert ledger.exists()


def test_vitest_reports_attribute_test_suite_and_file_failures(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    tests = root / "web/tests"
    (tests / "suite.test.ts").write_text("""
import { beforeAll, describe, test } from 'vitest';
describe('nested suite', () => {
  beforeAll(() => { throw new Error('suite initialization failed'); });
  test('never reached', () => {});
});
""")
    (tests / "file.test.ts").write_text("throw new Error('file initialization failed');\n")
    (tests / "assertion.test.ts").write_text("""
import { expect, test } from 'vitest';
test('assertion case', () => expect(3).toBe(4));
""")
    output = tmp_path / "failures"
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "vitest-tooling", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert any(node.endswith("assertion.test.ts::assertion case") for node in gate["failed_nodes"])
    report = json.loads((Path(gate["diagnostics"]) / "run.json").read_text())
    assert report["reason"] == "failed"
    modules = {Path(module["file"]).name: module for module in report["modules"]}
    assert modules["file.test.ts"]["errors"][0]["message"] == "file initialization failed"
    [suite] = modules["suite.test.ts"]["suites"]
    assert suite["name"].endswith("nested suite")
    assert suite["errors"][0]["message"] == "suite initialization failed"
    assert not (root / ".git/octopus-check/vitest-tooling.json").exists()


@pytest.mark.parametrize("event", ["index-drift", "cancel", "ci-drift", "local-drift"])
def test_vitest_rechecks_both_projects_at_the_end(vitest_checkout, tmp_path, event):
    root, env = vitest_checkout
    web = root / "web"
    git(root, env, "add", "--", "web")
    commit_fixture(root, env)
    command = install_check_commit_hook(root, env, "vitest-evidence")
    alternate_index = tmp_path / "active-index"
    shutil.copyfile(root / ".git/index", alternate_index)
    active = {**env, "GIT_INDEX_FILE": str(alternate_index)}
    ready, release = tmp_path / "tooling-ready", tmp_path / "tooling-release"
    (web / "tests/smoke.test.ts").write_text(f"""
import {{ existsSync, writeFileSync }} from 'node:fs';
import {{ test }} from 'vitest';
test('hold tooling project', async () => {{
  writeFileSync({json.dumps(str(ready))}, '');
  while (!existsSync({json.dumps(str(release))})) await new Promise(resolve => setTimeout(resolve, 20));
}}, 10000);
""")
    git(root, active, "add", "--", "web/tests/smoke.test.ts")
    output = tmp_path / event
    if event == "ci-drift":
        command = ["./scripts/check.sh", "--ci", "--gate", "vitest", "--output", str(output)]
    elif event == "local-drift":
        warm = subprocess.run(
            ["./scripts/check.sh", "--gate", "vitest-frontend", "--output", str(tmp_path / "warm-frontend")],
            cwd=root, env=active, text=True, capture_output=True, timeout=20,
        )
        assert warm.returncode == 0, warm.stdout + warm.stderr
        command = ["./scripts/check.sh", "--gate", "vitest", "--output", str(output)]
    with subprocess.Popen(command, cwd=root, env={**active, "OCTOPUS_VITEST_OUTPUT": str(output)},
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            until = time.monotonic() + 12
            while not ready.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert ready.exists(), process.poll()
            if event == "cancel":
                process.terminate()
            else:
                frontend = web / "src/smoke.test.ts"
                frontend.write_text(frontend.read_text() + "// staged while tooling ran\n")
                if event == "index-drift":
                    git(root, active, "add", "--", "web/src/smoke.test.ts")
        finally:
            if event != "cancel":
                release.touch()
            stdout, stderr = process.communicate(timeout=20)
    report = json.loads((output / "results.json").read_text())
    assert process.returncode != 0 and not report["success"], stdout + stderr
    if event == "cancel":
        assert report["state"] == "interrupted"
    else:
        assert "web/src/smoke.test.ts" in report["changed_paths"]
    frontend, tooling = report["gates"]
    expect_frontend = {"ci-drift": "run", "local-drift": "reuse"}.get(event, "skip")
    assert (frontend["action"], tooling["action"]) == (expect_frontend, "run")
    ledgers = {file.name for file in (root / ".git/octopus-check").glob("vitest-*.json")}
    assert ledgers == ({"vitest-frontend.json"} if event == "local-drift" else set())


def test_vitest_preserves_test_stderr_without_treating_it_as_shutdown_failure(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    test = root / "web/tests/smoke.test.ts"
    test.write_text(test.read_text() + """
test('writes an ordinary diagnostic', () => {
  console.error('fixture handled an error during close normally');
  console.error('error during close is part of the test output');
  process.stderr.write('error during close is ordinary raw test stderr\\n');
});
""")
    output = tmp_path / "ordinary-stderr"
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "vitest-tooling", "--output", str(output)],
        cwd=root, env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert "error during close is part of the test output" in Path(gate["log"]).read_text()
    assert "error during close is ordinary raw test stderr" in Path(gate["log"]).read_text()
    assert (root / ".git/octopus-check/vitest-tooling.json").exists()


def test_vitest_still_runs_tooling_when_frontend_inputs_are_invalid(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    external = tmp_path / "external.test.ts"
    external.write_text((root / "web/src/smoke.test.ts").read_text())
    (root / "web/src/external.test.ts").symlink_to(external)
    output = tmp_path / "invalid-project-input"
    result = subprocess.run(["./scripts/check.sh", "--gate", "vitest", "--output", str(output)],
                            cwd=root, env=env, capture_output=True, text=True, timeout=20)
    report = json.loads((output / "results.json").read_text())
    frontend, tooling = report["gates"]
    assert result.returncode == 1 and not report["success"], result.stdout + result.stderr
    assert frontend["status"] == "failed" and "external.test.ts" in frontend["reason"]
    assert (tooling["status"], tooling["action"], tooling["executed_files"]) == ("passed", "run", 1)
    assert (root / ".git/octopus-check/vitest-tooling.json").exists()


def test_vitest_hook_reuses_local_worktree_and_checks_ignored_sources(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    web = root / "web"
    (web / "public").mkdir()
    (web / "public/icon-192.png").write_bytes(b"fixture")
    (web / "source.local.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    with (root / ".gitignore").open("a") as ignore:
        ignore.write("\n/web/source.local.test.ts\n")
    git(root, env, "add", "--", ".gitignore", "web")
    commit_fixture(root, env)
    command = install_check_commit_hook(root, env, "vitest-evidence")

    output = tmp_path / "warm"
    smoke = web / "eslint.config.test.ts"
    smoke.write_text((web / "src/smoke.test.ts").read_text())
    git(root, env, "add", "--", "web/eslint.config.test.ts")
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "vitest-frontend", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    [frontend] = json.loads((output / "results.json").read_text())["gates"]
    assert frontend["executed_files"] == 3

    def hook(label):
        output = tmp_path / label
        result = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_VITEST_OUTPUT": str(output)},
                                text=True, capture_output=True, timeout=20)
        return result, json.loads((output / "results.json").read_text())["gates"]

    result, [frontend, tooling] = hook("ignored")
    assert result.returncode != 0 and "web/source.local.test.ts" in frontend["reason"]
    assert tooling["action"] == "skip"
    (web / "source.local.test.ts").unlink()
    # Publish the same source again after removing the ignored test.
    output = tmp_path / "tracked-only"
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "vitest-frontend", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    result, [frontend, tooling] = hook("tracked-hook")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (frontend["action"], tooling["action"]) == ("reuse", "skip")
    git(root, env, "rm", "--", "web/public/icon-192.png")
    result, [frontend, tooling] = hook("tooling-fixture-removed")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (frontend["action"], tooling["action"]) == ("skip", "run")
    e2e_cached = web / "e2e/.cache/regression.spec.ts"
    e2e_cached.parent.mkdir(parents=True)
    e2e_cached.write_text("// Playwright collection input\n")
    git(root, env, "add", "--", "web/e2e/.cache/regression.spec.ts")
    result, [frontend, tooling] = hook("playwright-collection-input")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (frontend["action"], tooling["action"]) == ("skip", "run")


def test_formal_vitest_uses_vite_config_and_rechecks_tooling_environment(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    web = root / "web"
    (web / "extra.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    # A separate diagnostic config deliberately narrows the same named project.
    (web / "vitest.config.ts").write_text(
        (web / "vite.config.ts").read_text().replace("['*.test.ts', 'src/**/*.test.ts']", "['src/smoke.test.ts']")
    )

    def run(label, gate, environment, *options):
        output = tmp_path / label
        result = subprocess.run(["./scripts/check.sh", "--gate", gate, "--output", str(output), *options],
                                cwd=root, env=environment, text=True, capture_output=True, timeout=20)
        [row] = json.loads((output / "results.json").read_text())["gates"]
        return result, row

    result, frontend = run("frontend", "vitest-frontend", env)
    assert result.returncode == 0 and frontend["executed_files"] == 2, result.stdout + result.stderr
    result, _ = run("warm", "vitest-tooling", env)
    assert result.returncode == 0, result.stdout + result.stderr
    narrowed = {**env, "OCTOPUS_E2E_SCOPE": "bogus"}
    for label, options in (("local-invalid", ()), ("ci-invalid", ("--ci",))):
        result, row = run(label, "vitest-tooling", narrowed, *options)
        assert result.returncode != 0 and row["action"] == "run", result.stdout + result.stderr
        assert "Unknown E2E state scope" in Path(row["log"]).read_text()


def test_combined_cli_certifies_only_the_explicit_pytest_target(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    target = "tests/test_gate.py::test_pass_only"

    result = subprocess.run(["./scripts/check.sh", "--pytest-target", target, "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 0, result.stdout + result.stderr
    evidence = json.loads((output / "results.json").read_text())
    [focused] = evidence["gates"]
    assert evidence["success"] and focused["id"] == "pytest-focused"
    assert target in focused["scope"] and focused["counts"]["passed"] == 1


def test_focused_pytest_output_preserves_console_import_resolution(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    target = "tests/test_gate.py"
    (root / "httpx.py").write_text("raise RuntimeError('loaded the shadow module')\n")
    (root / target).write_text("import httpx\n\ndef test_import(): assert httpx.Client\n")
    command = ["./scripts/check.sh", "--pytest-target", target]

    for options in ([], ["--output", str(output)]):
        result = subprocess.run([*command, *options], cwd=root, env=env, text=True,
                                capture_output=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["counts"]["passed"] == 1 and Path(gate["execution_context"]).is_file()


def test_focused_pytest_output_preserves_inherited_xdist_context(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    target = "tests/test_gate.py"
    env.update(PYTEST_XDIST_WORKER="gw-parent", PYTEST_XDIST_TESTRUNUID="parent-run", PYTEST_XDIST_WORKER_COUNT="3")
    (root / target).write_text("""
import os

def test_inherited_context():
    assert os.environ['PYTEST_XDIST_WORKER'] == 'gw-parent'
    assert os.environ['PYTEST_XDIST_TESTRUNUID'] == 'parent-run'
    assert os.environ['PYTEST_XDIST_WORKER_COUNT'] == '3'
""")

    result = subprocess.run(["./scripts/check.sh", "--pytest-target", target, "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["counts"]["passed"] == 1
    assert json.loads(Path(gate["execution_context"]).read_text())["workers_started"] == 0


def test_focused_pytest_accepts_an_unrelated_plugin_named_dsession(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    target = "tests/test_gate.py"
    env.update(PYTEST_PLUGINS="dsession", PYTHONPATH=str(root))
    (root / "dsession.py").write_text("def pytest_configure(config): config.fixture_plugin_loaded = True\n")
    (root / target).write_text("def test_plugin(pytestconfig): assert pytestconfig.fixture_plugin_loaded\n")

    result = subprocess.run(["./scripts/check.sh", "--pytest-target", target, "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["returncode"] == 0 and gate["counts"]["passed"] == 1
    assert json.loads(Path(gate["execution_context"]).read_text())["workers_started"] == 0


class BrokenRenderer:
    def __str__(self):
        return "original failure text"

    def toterminal(self, writer):
        raise RuntimeError("renderer failure")


class TerminalOnly:
    def toterminal(self, writer):
        writer.line("original failure text")


class WithLocation(TerminalOnly):
    def __init__(self, path, line):
        self.reprcrash = SimpleNamespace(path=path, lineno=line, message="original failure text")


@pytest.mark.parametrize(("representation", "location"), [
    (BrokenRenderer(), {"file": "tests/test_gate.py", "line": 1}),
    (TerminalOnly(), {"file": "tests/test_gate.py", "line": 1}),
    (WithLocation(Path("tests/crash.py"), 2), {"file": "tests/crash.py", "line": 2}),
    (WithLocation(7, True), {"file": "tests/test_gate.py", "line": 1}),
], ids=["broken-renderer", "terminal-only", "structured-location", "invalid-location"])
def test_failure_details_keeps_original_text_and_resolves_location(representation, location):
    report = pytest.TestReport(
        nodeid="tests/test_gate.py::test_a", location=("tests/test_gate.py", 0, "test_a"),
        keywords={}, outcome="failed", longrepr=representation, when="call",
    )
    assert failure_details(report) == {"error": "original failure text", "location": location}


@pytest.mark.parametrize("release", [False, True], ids=["diagnostic", "release"])
def test_focused_pytest_keeps_plugin_failure_text_and_location(pytest_checkout, tmp_path, release):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    target = "tests/test_gate.py"
    config = root / "pyproject.toml"
    config.write_text(config.read_text().replace('addopts = "--strict-markers"', 'addopts = "--strict-markers --tb=no -rN"'))
    (root / target).write_text("def test_a():\n    assert False\n\ndef test_b(): pass\n")
    (root / "tests/conftest.py").write_text(f"""from types import SimpleNamespace

import pytest

{inspect.getsource(TerminalOnly)}
{inspect.getsource(WithLocation)}

@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item):
    report = yield
    if report.failed:
        report.longrepr = WithLocation(item.path, 2)
    return report
""")
    command = ["./scripts/check.sh", "--pytest-target", target, "--output", str(output)]
    if release:
        command.append("--release")

    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["returncode"] == 1
    assert gate["counts"] == {"passed": 1, "failed": 1, "errors": 0, "skipped": 0, "total": 2}
    [failure] = json.loads(Path(gate["execution_context"]).read_text())["failures"]
    assert failure["nodeid"] == f"{target}::test_a"
    assert failure["error"] == "original failure text"
    assert root / failure["location"]["file"] == root / target and failure["location"]["line"] == 2


def test_focused_pytest_retains_surrogate_failure_and_executes_next_test(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    target = "tests/test_gate.py"
    (root / target).write_text("def test_a(): raise ValueError(chr(0xdcff))\ndef test_b(): pass\n")

    result = subprocess.run(["./scripts/check.sh", "--pytest-target", target, "--output", str(output)],
                            cwd=root, env=env, errors="surrogateescape", capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["returncode"] == 1
    assert gate["counts"] == {"passed": 1, "failed": 1, "errors": 0, "skipped": 0, "total": 2}
    [failure] = json.loads(Path(gate["execution_context"]).read_text())["failures"]
    assert failure["nodeid"] == f"{target}::test_a"
    assert f"ValueError: {chr(0xdcff)}" in failure["error"]


@pytest.mark.parametrize("release", [False, True], ids=["diagnostic", "release"])
@pytest.mark.parametrize("wrapper", [False, True], ids=["hook", "wrapper"])
def test_focused_pytest_saves_failure_before_a_report_consumer_raises(pytest_checkout, tmp_path, release, wrapper):
    root, env = pytest_checkout
    output = tmp_path / "report consumer evidence"
    target = "tests/test_gate.py"
    decorator = "    @pytest.hookimpl(wrapper=True, tryfirst=True)\n" if wrapper else ""
    tail = "        return (yield)\n" if wrapper else ""
    (root / "tests/conftest.py").write_text(f"""
import pytest

class BrokenReporter:
{decorator}    def pytest_runtest_logreport(self, report):
        if report.failed:
            raise OSError('report consumer failed')
{tail}
def pytest_configure(config):
    config.pluginmanager.register(BrokenReporter())
""")
    command = ["./scripts/check.sh", "--pytest-target", target, "--output", str(output)]
    if release:
        command.append("--release")

    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["returncode"] == 3
    original, consumer = json.loads(Path(gate["execution_context"]).read_text())["failures"]
    assert original["nodeid"] == f"{target}::test_failure" and original["phase"] == "call"
    assert "AssertionError: expected fixture failure" in original["error"]
    assert consumer["phase"] == "internal" and "OSError: report consumer failed" in consumer["error"]


@pytest.mark.parametrize("mode", ["diagnostic", "release", "release-mixed"])
def test_focused_pytest_reports_an_unwritable_execution_artifact(pytest_checkout, tmp_path, mode):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    execution = output / "pytest-focused-execution.json"
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path

def pytest_sessionstart():
    Path({str(execution)!r}).mkdir()
""")
    target = "tests/test_gate.py::test_pass_only"
    command = ["./scripts/check.sh", "--pytest-target", target, "--output", str(output)]
    release = mode != "diagnostic"
    if release:
        command.append("--release")
    if mode == "release-mixed":
        command.extend(["--gate", "test-imports"])
    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == int(release), result.stdout + result.stderr
    rows = {row["id"]: row for row in json.loads((output / "results.json").read_text())["gates"]}
    gate = rows["pytest-focused"]
    if mode == "release-mixed":
        assert rows["test-imports"]["status"] == "passed"
    assert gate["returncode"] == 0 and gate["counts"]["passed"] == 1
    assert target in gate["argv"] and "tests/test_gate.py" in gate["source_files"]
    assert bool(gate["evidence_error"]) == release
    assert "Cannot save pytest diagnostic evidence" in (output / "pytest-focused.log").read_text()


@pytest.mark.parametrize("fault", ["write-with-stderr", "flush"])
def test_phase_timing_fault_preserves_formal_failure_evidence(pytest_checkout, tmp_path, fault):
    root, env = pytest_checkout
    startup = root / "scripts/pytest_worker"
    evidence = tmp_path / "execution.json"
    timing_stream = tmp_path / "execution-timing.jsonl"
    junit = tmp_path / "report.xml"
    (root / "tests/test_neighbor.py").write_text("def test_neighbor(): pass\n")
    buffering = 0 if fault == "write-with-stderr" else -1
    with (startup / "sitecustomize.py").open("a") as stream:
        stream.write(f"""
open_path = Path.open

def fail_timing_output(self, mode="r", *args, **kwargs):
    if self == Path({str(timing_stream)!r}) and mode == "xb":
        open_path(self, mode).close()
        return open_path(Path("/dev/full"), "wb", buffering={buffering})
    return open_path(self, mode, *args, **kwargs)

Path.open = fail_timing_output
""")
    env.update(PYTHONPATH=os.pathsep.join(map(str, (startup, root))), OCTOPUS_FORMAL_PYTEST_ROOT=str(root))
    with Path("/dev/full").open("wb", buffering=0) as full:
        process = subprocess.run(
            [str(root / ".venv/bin/python"), str(root / "scripts/pytest_diagnostics.py"), str(evidence),
             "--native-backend", "-m", "pytest", "-n", "2", "--dist=loadfile", "--max-worker-restart=0",
             f"--junitxml={junit}", "-q", "tests/test_gate.py", "tests/test_neighbor.py"],
            cwd=root, env=env, stdout=subprocess.PIPE,
            stderr=full if fault == "write-with-stderr" else subprocess.PIPE, text=True, timeout=15,
        )
    assert process.returncode == 1, process.stdout
    execution = json.loads(evidence.read_text())
    assert execution["exit_code"] == 1
    assert execution["pytest_main_completed"]
    assert len(execution["workers"]) == 2
    events = [json.loads(line) for line in (tmp_path / "execution-worker-events.jsonl").read_text().splitlines()]
    assert {event["worker"] for event in events} == execution["workers"].keys()
    assert all(event["session_finish_completed"] and event["exception"] is None for event in events)
    assert all(worker["process_returncode"] == 0 for worker in execution["workers"].values())
    [failure] = execution["failures"]
    assert failure["phase"] == "call" and "expected fixture failure" in failure["error"]
    [junit_failure] = ET.parse(junit).findall(".//failure")
    assert "expected fixture failure" in junit_failure.attrib["message"]
    assert timing_stream.stat().st_size == 0
    assert json.loads((tmp_path / "execution-timing.json").read_text()) == {
        "exit_code": 1, "row_count": None, "stream_closed": True, "complete": False,
    }


def test_focused_pytest_keeps_observed_failure_after_interruption(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "interrupted pytest evidence"
    target = "tests/test_gate.py"
    running = tmp_path / "second-test-pid"
    (root / target).write_text(f"""
import os
import time
from pathlib import Path


def test_a():
    raise ValueError('failure before interruption')


def test_b():
    Path({str(running)!r}).write_text(str(os.getpid()))
    time.sleep(60)
""")
    command = ["./scripts/check.sh", "--pytest-target", target, "--output", str(output)]
    manifest = output / "results.json"
    execution = output / "pytest-focused-execution.json"
    with (tmp_path / "runner.log").open("w+") as log, subprocess.Popen(
        command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
    ) as process:
        try:
            deadline = time.monotonic() + 15
            while not (running.is_file() and running.stat().st_size and execution.is_file()):
                if process.poll() is not None or time.monotonic() >= deadline:
                    log.seek(0)
                    pytest.fail(f"Failure evidence and the running test did not overlap:\n{log.read()}")
                time.sleep(0.02)

            test_pid = int(running.read_text())
            os.kill(test_pid, 0)
            observed = json.loads(execution.read_text())
            [failure] = observed["failures"]
            assert failure["nodeid"] == f"{target}::test_a"
            assert failure["phase"] == "call" and failure["worker"] is None
            assert "ValueError: failure before interruption" in failure["error"]
            assert "raise ValueError" in failure["error"]
            assert root / failure["location"]["file"] == root / target
            assert failure["location"]["line"] == 8
            assert observed["targets"] == [target] and observed["exit_code"] is None

            report = json.loads(manifest.read_text())
            assert report["inputs_before"]["source"]["head"]
            [gate] = report["gates"]
            assert gate["status"] == "incomplete" and target in gate["argv"]
            assert gate["execution_context"] == str(execution)
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=15)

    assert process.returncode == 128 + signal.SIGTERM
    assert not Path(f"/proc/{test_pid}").exists()
    assert json.loads(execution.read_text()) == observed
    report = json.loads(manifest.read_text())
    assert report["state"] == "interrupted" and not report["success"]
    [gate] = report["gates"]
    assert gate["status"] == "interrupted" and gate["counts"] is None
    assert not Path(gate["report"]).exists()


@pytest.mark.parametrize("source", [
    "test-module", "conftest", "conftest-plugin", "plugin-runtime", "plugin-syntax", "environment-plugin",
])
def test_focused_pytest_records_the_original_import_error(pytest_checkout, tmp_path, source):
    root, env = pytest_checkout
    output = tmp_path / "import evidence"
    target = "tests/test_gate.py"
    broken = target if source == "test-module" else "tests/conftest.py"
    if source == "environment-plugin":
        env["PYTEST_PLUGINS"] = "missing_octopus_environment_plugin"
    elif source in ("plugin-runtime", "plugin-syntax"):
        (root / broken).write_text("pytest_plugins = ['octopus_fixture_plugin']\n")
        (root / "tests/octopus_fixture_plugin.py").write_text(
            "raise RuntimeError('intentional plugin failure')\n" if source == "plugin-runtime" else "def :\n"
        )
    elif source == "conftest-plugin":
        (root / broken).write_text("pytest_plugins = ['missing_octopus_fixture_plugin']\n")
    else:
        (root / broken).write_text("raise ImportError('intentional import failure')\n")
    if source == "conftest":
        env["PYTEST_XDIST_WORKER"] = "gw-parent"

    result = subprocess.run(["./scripts/check.sh", "--pytest-target", target, "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "failed"
    assert gate["returncode"] == (2 if source == "test-module" else 4 if source == "conftest" else 1)
    execution = json.loads(Path(gate["execution_context"]).read_text())
    [failure] = execution["failures"]
    assert failure["phase"] == "collection" and failure["worker"] is None
    if source == "conftest-plugin":
        assert "No module named 'missing_octopus_fixture_plugin'" in failure["error"]
    elif source == "environment-plugin":
        assert "No module named 'missing_octopus_environment_plugin'" in failure["error"]
    elif source in ("plugin-runtime", "plugin-syntax"):
        expected = "RuntimeError: intentional plugin failure" if source == "plugin-runtime" else "SyntaxError: invalid syntax"
        assert expected in failure["error"]
        assert Path(failure["location"]["file"]).name == "octopus_fixture_plugin.py"
        assert failure["location"]["line"] == 1
    else:
        assert root / failure["nodeid"] == root / broken
        assert "ImportError: intentional import failure" in failure["error"]
        assert root / failure["location"]["file"] == root / broken
    assert execution["targets"] == ([target] if source == "test-module" else [])


@pytest.mark.parametrize(("source", "exit_code", "release"), [
    ("configuration", 3, False), ("configuration", 3, True),
    ("configuration-usage", 4, True),
    ("conftest-syntax", 4, False), ("conftest-syntax", 4, True),
    ("addopts-plugin", 1, True), ("conftest-system-exit", 1, False),
])
def test_focused_pytest_records_startup_errors(pytest_checkout, tmp_path, release, source, exit_code):
    root, env = pytest_checkout
    output = tmp_path / "startup evidence"
    conftest = root / "tests/conftest.py"
    if source == "configuration":
        conftest.write_text("def pytest_configure():\n    import missing_octopus_configuration_plugin\n")
    elif source == "configuration-usage":
        conftest.write_text("""import pytest

def pytest_configure():
    try:
        import missing_octopus_configuration_plugin
    except ImportError as error:
        raise pytest.UsageError('cannot configure fixture plugin') from error
""")
    elif source == "addopts-plugin":
        config = root / "pyproject.toml"
        config.write_text(config.read_text().replace(
            'addopts = "--strict-markers"', 'addopts = "--strict-markers -p missing_octopus_addopts_plugin"',
        ))
    elif source == "conftest-system-exit":
        conftest.write_text("raise SystemExit('primary conftest import abort')\n")
    else:
        conftest.write_text("def :\n")
    command = ["./scripts/check.sh", "--pytest-target", "tests/test_gate.py", "--output", str(output)]
    if release:
        command.append("--release")

    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["returncode"] == exit_code
    execution = json.loads(Path(gate["execution_context"]).read_text())
    [failure] = execution["failures"]
    assert failure["worker"] is None
    if source.startswith("configuration"):
        assert failure["phase"] == "internal"
        assert "No module named 'missing_octopus_configuration_plugin'" in failure["error"]
        if source == "configuration-usage":
            assert "UsageError: cannot configure fixture plugin" in failure["error"]
        assert root / failure["location"]["file"] == conftest
        assert failure["location"]["line"] == (2 if source == "configuration" else 5)
    elif source == "addopts-plugin":
        assert failure["phase"] == "collection"
        assert "No module named 'missing_octopus_addopts_plugin'" in failure["error"]
    elif source == "conftest-system-exit":
        assert failure["phase"] == "collection"
        assert "SystemExit: primary conftest import abort" in failure["error"]
        assert root / failure["location"]["file"] == conftest
        assert failure["location"]["line"] == 1
    else:
        assert failure["phase"] == "collection" and failure["nodeid"] == "tests/conftest.py"
        assert "SyntaxError: invalid syntax" in failure["error"]
        assert root / failure["location"]["file"] == conftest
        assert failure["location"]["line"] == 1
    assert execution["targets"] == (["tests/test_gate.py"] if source.startswith("configuration") else [])
    assert "tests/test_gate.py" in gate["source_files"] and "tests/test_gate.py" in gate["argv"]


@pytest.mark.parametrize(("hook", "phase", "exit_code", "release"), [
    ("pytest_collection_modifyitems", "collection", 17, False),
    ("pytest_collection_modifyitems", "collection", 0, False),
    ("pytest_collection_modifyitems", "collection", 0, True),
    ("pytest_collection_modifyitems", "collection", 2, True),
    ("pytest_configure", "startup", 17, True),
    ("pytest_configure", "startup", 0, False),
    ("pytest_configure", "startup", 2, False),
    ("pytest_sessionstart", "startup", 17, False),
    ("pytest_sessionstart", "startup", 0, True),
    ("pytest_sessionstart", "startup", 2, True),
])
def test_focused_pytest_records_only_failed_explicit_exits(pytest_checkout, tmp_path, hook, phase, exit_code, release):
    root, env = pytest_checkout
    output = tmp_path / "explicit exit evidence"
    conftest = root / "tests/conftest.py"
    statement = {
        17: "pytest.exit('execution rejected by validation plugin', returncode=17)",
        0: "pytest.exit('execution stopped successfully', returncode=0)",
        2: "raise KeyboardInterrupt",
    }[exit_code]
    conftest.write_text(f"import pytest\n\ndef {hook}():\n    {statement}\n")
    command = ["./scripts/check.sh", "--pytest-target", "tests/test_gate.py", "--output", str(output)]
    if release:
        command.append("--release")

    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == int(bool(exit_code) or release or phase == "startup"), result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["returncode"] == exit_code
    path = Path(gate["execution_context"])
    if exit_code == 17:
        [failure] = json.loads(path.read_text())["failures"]
        assert failure["phase"] == phase
        assert "execution rejected by validation plugin" in failure["error"]
        assert hook in failure["error"]
        assert root / failure["location"]["file"] == conftest
        assert failure["location"]["line"] == 4
    elif phase == "collection":
        assert json.loads(path.read_text())["failures"] == []
    else:
        assert not path.exists()


@pytest.mark.parametrize("workers", ["1", "auto"])
def test_focused_pytest_attributes_collection_errors_from_configured_xdist(pytest_checkout, tmp_path, workers):
    root, env = pytest_checkout
    output = tmp_path / "parallel evidence"
    target = "tests/test_gate.py"
    config = root / "pyproject.toml"
    config.write_text(config.read_text().replace('addopts = "--strict-markers"', f'addopts = "--strict-markers -n {workers}"'))
    (root / target).write_text("raise ImportError('intentional worker module import failure')\n")

    result = subprocess.run(["./scripts/check.sh", "--pytest-target", target, "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["counts"]["errors"] == 1
    execution = json.loads(Path(gate["execution_context"]).read_text())
    assert execution["distribution"] == "load"
    assert execution["workers_requested"] == execution["workers_started"] == 1
    [failure] = execution["failures"]
    assert failure["nodeid"] == target and failure["phase"] == "collection" and failure["worker"] == "gw0"
    assert "ImportError: intentional worker module import failure" in failure["error"]


@pytest.mark.parametrize("during_collection", [False, True], ids=["crash", "internal-error"])
def test_focused_parallel_pytest_records_an_observable_worker_error(pytest_checkout, tmp_path, during_collection):
    root, env = pytest_checkout
    output = tmp_path / "worker crash evidence"
    target = "tests/test_gate.py"
    if during_collection:
        (root / "tests/conftest.py").write_text("""
def pytest_collection_modifyitems(config):
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw1':
        raise RuntimeError('intentional worker collection hook failure')
""")
    else:
        (root / target).write_text("import os\n\ndef test_crash(): os._exit(17)\n")

    result = subprocess.run(["./scripts/check.sh", "--release", "--pytest-target", target,
                             "--pytest-workers", "2" if during_collection else "1", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "failed"
    execution = json.loads(Path(gate["execution_context"]).read_text())
    if during_collection:
        [failure] = [item for item in execution["failures"]
                     if "RuntimeError: intentional worker collection hook failure" in item["error"]]
        assert failure["phase"] == "internal"
        assert execution["workers_requested"] == 2 and failure["worker"] == "gw1"
        assert "tests/conftest.py" in failure["error"]
        assert failure["location"] is None
    else:
        [failure] = execution["failures"]
        assert failure["nodeid"] == f"{target}::test_crash" and failure["worker"] == "gw0"
        assert "worker 'gw0' crashed while running 'tests/test_gate.py::test_crash'" in failure["error"]
        [crash] = execution["worker_crashes"]
        assert crash["worker"] == "gw0" and crash["error"]


@pytest.fixture
def contracts_checkout(tmp_path, hook_env):
    root = tmp_path / "moved checkout"
    root.mkdir()
    git(root, hook_env, "init", "-q")
    for path in (".gitignore", "lefthook.yml", "scripts/check-contracts.sh",
                 "scripts/dump-openapi.py", "scripts/generate-contracts.sh", "scripts/snapshot-contract-source.py",
                 "scripts/contract_inputs.py", "scripts/pytest_worker/sitecustomize.py",
                 "scripts/staged_source.py", "scripts/toolchain-env.sh", "web/package.json"):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(PROJECT / path, target)
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "web/node_modules").symlink_to(PROJECT / "web/node_modules", target_is_directory=True)
    hook_env["OCTOPUS_ENV_FILE"] = os.devnull

    model = root / "server/submission_models.py"
    model.parent.mkdir()
    (model.parent / "__init__.py").touch()
    (model.parent / "models.py").write_text(
        "from typing import Literal\n"
        "from pydantic import BaseModel\n"
        "RuntimeMessageKind = Literal['text', 'result', 'tool_patch']\n"
        "class LegacyMessageContent(BaseModel):\n"
        "    type: str\n"
        "    content: object\n"
    )
    (model.parent / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from server.models import LegacyMessageContent\n"
        "from server.submission_models import Reply\n"
        "app = FastAPI()\n"
        "@app.get('/message')\n"
        "def get_message() -> LegacyMessageContent:\n"
        "    return LegacyMessageContent(type='text', content='hello')\n"
        "@app.post('/items')\n"
        "def create_item(item: Reply) -> Reply:\n"
        "    return item\n"
    )
    model.write_text("from pydantic import BaseModel\nclass Reply(BaseModel):\n    original: str\n")
    contract = root / "web/src/api/contracts.ts"
    contract.parent.mkdir(parents=True)

    def generate():
        result = subprocess.run(["bun", "run", "generate:contracts"], cwd=root / "web",
                                env=hook_env, text=True, capture_output=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr

    generate()
    git(root, hook_env, "add", "--", ".gitignore", "lefthook.yml", "scripts", "server",
        "web/package.json", str(contract.relative_to(root)))
    commit_fixture(root, hook_env)
    return root, hook_env, generate


def test_working_tree_contract_check_imports_current_source_without_copying(contracts_checkout, tmp_path):
    root, env, _ = contracts_checkout
    contract = root / "web/src/api/contracts.ts"
    before = contract.read_bytes()
    source_probe = tmp_path / "schema-source"
    env["SCHEMA_SOURCE_PROBE"] = str(source_probe)
    with (root / "server/submission_models.py").open("a") as stream:
        stream.write(
            "\nfrom os import environ\n"
            "from pathlib import Path\n"
            "Path(environ['SCHEMA_SOURCE_PROBE']).write_text(__file__)\n"
        )

    result = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env,
                            text=True, capture_output=True, timeout=15)

    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(source_probe.read_text()) == root / "server/submission_models.py"
    assert contract.read_bytes() == before


def test_working_tree_contract_check_reads_source_when_bytecode_looks_current(contracts_checkout):
    root, env, _ = contracts_checkout
    model = root / "server/submission_models.py"
    original = model.stat()
    py_compile.compile(str(model), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    model.write_bytes(model.read_bytes().replace(b"original: str", b"modified: str"))
    os.utime(model, ns=(original.st_atime_ns, original.st_mtime_ns))

    result = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env,
                            text=True, capture_output=True, timeout=15)

    assert result.returncode == 1 and "contracts.ts is STALE" in result.stderr
    assert "modified: string" in result.stderr


def test_working_tree_contract_check_rejects_bytecode_without_schema_source(contracts_checkout):
    root, env, _ = contracts_checkout
    model = root / "server/submission_models.py"
    py_compile.compile(str(model), cfile=str(model.with_suffix(".pyc")), doraise=True)
    model.unlink()

    result = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env,
                            text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "No source for 'server.submission_models'" in result.stderr


@pytest.mark.parametrize("staged", [True, False], ids=["hook", "working-tree"])
@pytest.mark.parametrize(
    "destination", ["$output", "$root/web/src/api/contracts.ts"], ids=["output-variable", "default-path"],
)
def test_contract_check_validates_public_generation_output(contracts_checkout, staged, destination):
    root, env, _ = contracts_checkout
    contract = root / "web/src/api/contracts.ts"
    original = contract.read_bytes()
    generator = "scripts/generate-contracts.sh"
    with (root / generator).open("a") as script:
        script.write(f'\nprintf \'\\nexport type Postprocessed = string;\\n\' >> "{destination}"\n')

    if staged:
        git(root, env, "add", "--", generator)
        result = commit_with_contracts(root, env)
    else:
        result = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env,
                                text=True, capture_output=True, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "contracts.ts is STALE" in result.stdout + result.stderr
    assert "Postprocessed" in result.stdout + result.stderr
    assert contract.read_bytes() == original


def test_staged_contract_check_requires_a_newly_published_file(contracts_checkout):
    root, env, _ = contracts_checkout
    manifest = root / "web/package.json"
    package = json.loads(manifest.read_text())
    package["scripts"]["generate:contracts"] = "true"
    manifest.write_text(json.dumps(package))
    git(root, env, "add", "--", "web/package.json")

    result = commit_with_contracts(root, env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "generate:contracts did not produce" in result.stdout + result.stderr


def test_working_tree_contract_check_rejects_missing_generation_command(contracts_checkout):
    root, env, _ = contracts_checkout
    manifest = root / "web/package.json"
    package = json.loads(manifest.read_text())
    del package["scripts"]["generate:contracts"]
    manifest.write_text(json.dumps(package))

    result = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env,
                            text=True, capture_output=True, timeout=15)

    assert result.returncode == 1
    assert "generate:contracts" in result.stderr


@pytest.mark.parametrize("extractor", ["staged_source.py", "snapshot-contract-source.py"])
def test_contract_hook_skips_unrelated_commit_with_unstaged_extractor_error(contracts_checkout, extractor):
    root, env, _ = contracts_checkout
    (root / "notes.md").write_text("Documentation only")
    git(root, env, "add", "--", "notes.md")
    (root / "scripts" / extractor).write_text("broken =\n")

    result = commit_with_contracts(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "contracts.ts is in sync" not in result.stdout + result.stderr


def test_contract_hook_checks_staged_resources_from_an_alternate_index(contracts_checkout):
    root, env, generate = contracts_checkout
    resource = "server/resources/field-name.txt"
    unrelated = ("docs/notes.md", "tests/unrelated.txt", "web/src/unrelated.ts")
    for path in unrelated:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("unrelated")
    (root / resource).parent.mkdir()
    (root / resource).write_text("original")
    (root / "server/field-name.txt").symlink_to("resources/field-name.txt")
    (root / "server/submission_models.py").write_text(
        "from importlib.resources import files\n"
        "from os import environ\n"
        "from pathlib import Path\n"
        "from pydantic import create_model\n"
        "root = Path(__file__).resolve().parents[1]\n"
        "if environ.get('EXPECT_STAGED_PROJECTION'):\n"
        f"    assert all(not (root / path).exists() for path in {unrelated!r})\n"
        "Reply = create_model('Reply', **{files('server').joinpath('field-name.txt').read_text(): (str, ...)})\n"
    )
    generate()
    git(root, env, "add", "--", "server", "web/src/api/contracts.ts", *unrelated)
    commit_fixture(root, env)

    (root / unrelated[0]).write_text("documentation only")
    git(root, env, "add", "--", unrelated[0])
    skip = commit_with_contracts(root, env)
    assert skip.returncode == 0 and "contracts.ts is in sync" not in skip.stdout + skip.stderr

    alternate = {**env, "GIT_INDEX_FILE": "alternate index", "EXPECT_STAGED_PROJECTION": "1"}
    git(root, alternate, "read-tree", "HEAD")
    (root / resource).write_text("staged_field")
    git(root, alternate, "add", "--", resource)
    generate()
    (root / resource).write_text("unstaged_field")

    blocked = commit_with_contracts(root, alternate)
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "staged_field: string" in blocked.stdout + blocked.stderr
    assert "unstaged_field" not in blocked.stdout + blocked.stderr
    git(root, alternate, "add", "--", "web/src/api/contracts.ts")
    accepted = commit_with_contracts(root, alternate)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "contracts.ts is in sync" in accepted.stdout + accepted.stderr


def test_contract_hook_rejects_a_resource_link_outside_the_snapshot(contracts_checkout):
    root, env, _ = contracts_checkout
    link = root / "server/field-name.txt"
    link.symlink_to("../../field-name.txt")
    git(root, env, "add", "--", str(link.relative_to(root)))

    result = commit_with_contracts(root, env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "OpenAPI index input links outside the snapshot: server/field-name.txt" in result.stdout + result.stderr


def test_contract_hook_preserves_the_raw_staged_resource_link_target(contracts_checkout):
    root, env, _ = contracts_checkout
    (root / "server/field-name.txt").write_text("field")
    (root / "server/schema-resource.txt").symlink_to("field-name.txt/")
    with (root / "server/submission_models.py").open("a") as stream:
        stream.write(
            "\nfrom importlib.resources import files\n"
            "files('server').joinpath('schema-resource.txt').read_text()\n"
        )
    git(root, env, "add", "--", "server")

    result = commit_with_contracts(root, env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "schema-resource.txt" in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("path", "operation", "message"),
    [
        ("server/main.py", "delete", "No module named 'server.main'"),
        ("scripts/pytest_worker/sitecustomize.py", "delete", "No such file or directory"),
        ("web/package.json", "delete", "web/package.json is missing"),
        ("web/src/api/contracts.ts", "move", "contracts.ts is missing"),
    ],
)
def test_contract_hook_rejects_missing_staged_inputs(contracts_checkout, path, operation, message):
    root, env, _ = contracts_checkout
    if operation == "delete":
        # Keep a copy in the working tree so the hook must observe the index.
        git(root, env, "rm", "--cached", "--", path)
        if path == "scripts/pytest_worker/sitecustomize.py":
            env["PYTHONPATH"] = str(root)
        elif path == "web/package.json":
            env["TMPDIR"] = str(root / "web")
    else:
        git(root, env, "mv", "--", path, "moved-contract.ts")

    result = commit_with_contracts(root, env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stdout + result.stderr


@pytest.mark.parametrize("formal_parent", [False, True])
def test_changes_to_model_require_staging_the_regenerated_contract(contracts_checkout, formal_parent):
    root, hook_env, generate = contracts_checkout
    if formal_parent:
        hook_env["PYTHONPATH"] = str(PROJECT / "scripts/pytest_worker")
        hook_env["OCTOPUS_FORMAL_PYTEST_ROOT"] = str(PROJECT)
    model = root / "server/submission_models.py"
    contract = root / "web/src/api/contracts.ts"
    with model.open("a") as stream:
        stream.write("    staged_field: str\n")
    git(root, hook_env, "add", str(model.relative_to(root)))
    generate()
    regenerated = contract.read_bytes()
    assert b"staged_field" in regenerated

    blocked = run_pre_commit(root, hook_env, "--command", "contracts")
    assert blocked.returncode == 1
    assert "contracts.ts is STALE" in blocked.stdout and "staged_field" in blocked.stdout
    assert contract.read_bytes() == regenerated

    git(root, hook_env, "add", str(contract.relative_to(root)))
    with model.open("a") as stream:
        stream.write("    unstaged_field: str\n")
    accepted = run_pre_commit(root, hook_env, "--command", "contracts")
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "contracts.ts is in sync" in accepted.stdout


def test_staged_check_excludes_intent_to_add_files(contracts_checkout):
    root, env, _ = contracts_checkout
    dependency = "server/future_dependency.py"
    (root / dependency).write_text("# Intended for a later commit\n")
    git(root, env, "add", "--intent-to-add", dependency)
    with (root / "server/main.py").open("a") as stream:
        stream.write("\nimport server.future_dependency\n")
    git(root, env, "add", "server/main.py")

    result = commit_with_contracts(root, env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "No module named 'server.future_dependency'" in result.stdout + result.stderr

    git(root, env, "add", dependency)
    result = commit_with_contracts(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "contracts.ts is in sync" in result.stdout + result.stderr


@pytest.mark.parametrize("setting", ["autocrlf", "relative_tmpdir"])
def test_staged_check_accepts_unchanged_contract_with_local_settings(contracts_checkout, setting):
    root, env, _ = contracts_checkout
    generator = "scripts/generate-contracts.sh"
    with (root / generator).open("a") as stream:
        stream.write("\n# Schema stays the same.\n")
    git(root, env, "add", generator)
    if setting == "autocrlf":
        (root / ".gitattributes").write_text(f"{generator} eol=crlf export-ignore\n")
        git(root, env, "add", ".gitattributes")
        git(root, env, "config", "core.autocrlf", "true")
    else:
        env["TMPDIR"] = "."

    result = run_pre_commit(root, env, "--command", "contracts")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "contracts.ts is in sync" in result.stdout


@pytest.mark.parametrize("staged", [True, False], ids=["hook", "working-tree"])
def test_generator_cannot_replace_the_checked_contract(contracts_checkout, staged):
    root, env, _ = contracts_checkout
    contract = root / "web/src/api/contracts.ts"
    original = contract.read_bytes()
    (root / "server/new_model.py").write_text(
        "from pydantic import BaseModel\nclass NewModel(BaseModel):\n    added_field: str\n"
    )
    (root / "server/submission_models.py").write_text(
        "from server.new_model import NewModel\nclass Reply(NewModel):\n    original: str\n"
    )
    with (root / "scripts/generate-contracts.sh").open("a") as stream:
        stream.write('\nif [[ "$output" != "$root/web/src/api/contracts.ts" ]]; then\n'
                     '  cp -- "$output" "$root/web/src/api/contracts.ts"\nfi\n')
    if staged:
        git(root, env, "add", "server", "scripts/generate-contracts.sh")
        result = run_pre_commit(root, env, "--command", "contracts")
    else:
        env["TMPDIR"] = "."
        result = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env,
                                text=True, capture_output=True, timeout=15)

    assert contract.read_bytes() == original
    assert result.returncode == 1, result.stdout + result.stderr
    assert "contracts.ts is STALE" in result.stdout + result.stderr
    assert "added_field" in result.stdout + result.stderr
