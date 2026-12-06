"""Exercise the installed hook scheduler against real verification inputs."""

import inspect
import json
import os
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

from scripts.pytest_evidence import failure_details

PROJECT = Path(__file__).resolve().parents[1]
# These subprocesses may start a collection and six module runs under xdist.
FULL_BACKEND_FIXTURE_TIMEOUT = 45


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


@pytest.fixture
def hook_env():
    return {key: value for key, value in os.environ.items() if not key.startswith(("LEFTHOOK", "GIT_"))}


@pytest.fixture
def hooks(tmp_path, hook_env):
    git(tmp_path, hook_env, "init", "-q")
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
    return set(re.findall(r"EXECUTED:([a-z-]+)", result.stdout)) - {"backend-evidence"}


@pytest.mark.parametrize("path", [
    "web/src/components/ChatView.tsx", "web/e2e/run.ts", "web/tests/e2eSelection.test.ts",
    "web/vite.config.ts", "web/playwright.config.ts", "web/eslint.config.js", "web/tsconfig.e2e.json",
    "web/patches/vitest@4.1.12.patch", "web/src/lib/recordingReplay.json",
    "tests/fixtures/codex-file-change-result.json", "tests/fixtures/wiki-command-cases.json", "server/app_agent_client.js",
])
def test_frontend_inputs_trigger_all_existing_frontend_checks(hooks, path):
    assert {"eslint", "tsc", "vitest"} <= staged_checks(hooks, path)


def test_unrelated_document_does_not_run_product_checks(hooks):
    assert staged_checks(hooks, "docs/user-guide.md") == set()


@pytest.mark.parametrize(("path", "expected"), [
    ("server/models.py", {"ruff", "mypy", "test-support-imports", "architecture-nag", "contracts"}),
    ("server/routers/sessions.py", {"ruff", "mypy", "test-support-imports", "architecture-nag", "contracts"}),
    ("server/routers/nested/example.py", {"ruff", "mypy", "test-support-imports", "architecture-nag", "contracts"}),
    ("server/submission_models.py", {"ruff", "mypy", "test-support-imports", "architecture-nag", "contracts"}),
    ("server/wiki/contracts.py", {"ruff", "mypy", "test-support-imports", "architecture-nag", "contracts"}),
    ("server/db/users.py", {"ruff", "mypy", "test-support-imports", "architecture-nag", "contracts"}),
    ("tests/test_check_runner.py", {"ruff", "test-support-imports"}),
    ("scripts/check_runner.py", {"ruff", "test-support-imports"}),
    ("scripts/check.sh", {"ruff", "test-support-imports"}),
    ("scripts/dump-openapi.py", {"ruff", "test-support-imports", "contracts"}),
    ("scripts/check-contracts.sh", {"contracts"}),
    ("scripts/generate-contracts.sh", {"contracts"}),
    ("scripts/snapshot-contract-source.py", {"ruff", "test-support-imports", "contracts"}),
    ("scripts/staged_source.py", {"ruff", "test-support-imports", "contracts"}),
    ("scripts/toolchain-env.sh", {"ruff", "test-support-imports", "eslint", "tsc", "vitest", "contracts"}),
    ("lefthook.yml", {"ruff", "test-support-imports", "eslint", "tsc", "vitest", "contracts"}),
    ("pyproject.toml", {"ruff", "mypy", "test-support-imports", "contracts"}),
    ("constraints-python.txt", {"ruff", "mypy", "test-support-imports", "contracts"}),
    ("constraints-wiki.txt", {"contracts"}),
    ("web/release-entry-assets.mjs", {"eslint", "tsc", "vitest"}),
    ("web/package.json", {"eslint", "tsc", "vitest", "contracts"}),
    ("web/bun.lock", {"eslint", "tsc", "vitest", "contracts"}),
    ("web/bunfig.toml", {"contracts"}),
    ("web/src/api/contracts.ts", {"eslint", "tsc", "vitest", "contracts"}),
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
                 "scripts/backend_pytest.py", "scripts/backend_inputs.py", "scripts/backend_reuse.py",
                 "scripts/backend_staged.py", "scripts/staged_source.py",
                 "scripts/check_test_imports.py", "scripts/python_environment.py",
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


def seed_backend_modules(tests):
    for domain in ("wiki", "antigravity", "codex", "claude", "connector"):
        (tests / f"test_{domain}_probe.py").write_text("def test_domain(): pass\n")


@pytest.mark.parametrize("operation", ["edit", "delete", "move"])
def test_backend_gate_responds_to_staged_shared_json_fixture(pytest_checkout, tmp_path, operation):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    fixture = root / "tests/fixtures/codex-file-change-result.json"
    fixture.parent.mkdir()
    fixture.write_text('{"status":"before"}\n')
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    if operation == "edit":
        fixture.write_text('{"status":"after"}\n')
        git(root, env, "add", "--", str(fixture))
    elif operation == "delete":
        git(root, env, "rm", "--", str(fixture))
    else:
        git(root, env, "mv", "--", str(fixture), "moved-fixture.json")
    output = tmp_path / "fixture evidence"
    env["OCTOPUS_PYTEST_OUTPUT"] = str(output)
    result = run_pre_commit(root, env, "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["id"] == "pytest" and gate["status"] == "passed"
    assert gate["counts"]["total"] == 6


def test_backend_exclusion_requires_full_evidence(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    git(root, env, "add", "--", "tests")
    env["LEFTHOOK_EXCLUDE"] = "pytest"
    output = tmp_path / "must not execute"
    env["OCTOPUS_PYTEST_OUTPUT"] = str(output)

    result = run_pre_commit(root, env, "--command", "backend-evidence")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "OCTOPUS_PYTEST_CLAIM" in result.stdout + result.stderr
    assert not output.exists()


def test_backend_evidence_is_unneeded_for_staged_guide_only(pytest_checkout):
    root, env = pytest_checkout
    git(root, env, "reset", "--", "tests/test_gate.py")
    guide = root / "docs/user-guide.md"
    guide.parent.mkdir()
    guide.write_text("# Guide\n")
    git(root, env, "add", "--", str(guide))
    result = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest"}, "--command", "backend-evidence")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No staged backend inputs" in result.stdout
    # A test-resource symlink makes the same document a backend input.
    linked = root / "tests/fixture.md"
    linked.symlink_to("../docs/user-guide.md")
    git(root, env, "add", "--", str(linked))
    commit_fixture(root, env)
    guide.write_text("# Updated input\n")
    git(root, env, "add", "--", str(guide))
    result = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest"}, "--command", "backend-evidence")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "OCTOPUS_PYTEST_CLAIM" in result.stdout + result.stderr


@pytest.mark.parametrize("target_kind", ["tracked", "double-root", "local", "external-working-copy", "unstaged-selector"])
def test_browser_spec_staged_gate_respects_local_dotenv_target(pytest_checkout, tmp_path, target_kind):
    root, env = pytest_checkout
    git(root, env, "reset", "--", "tests/test_gate.py")
    spec = root / "web/e2e/values.spec.ts"
    spec.parent.mkdir()
    spec.write_text("HOOK_SETTING=before\n")
    git(root, env, "add", "--", str(spec))
    commit_fixture(root, env)
    local_target = root / ".env.local"
    local_target.write_text("HOOK_SETTING=local\n")
    selector = "untracked.env" if target_kind == "unstaged-selector" else ".env"
    destination = "/" + str(spec) if target_kind == "double-root" else local_target if target_kind == "local" else spec
    (root / selector).symlink_to(destination)
    spec.write_text("HOOK_SETTING=after\n")
    git(root, env, "add", "--", str(spec))
    if target_kind == "external-working-copy":
        external = tmp_path / "external.env"
        external.write_text("HOOK_SETTING=outside-checkout\n")
        spec.unlink()
        spec.symlink_to(external)

    result = run_pre_commit(root, {**env, "OCTOPUS_ENV_FILE": selector, "LEFTHOOK_EXCLUDE": "pytest"},
                            "--command", "backend-evidence")

    output = result.stdout + result.stderr
    if target_kind in {"local", "unstaged-selector"}:
        assert result.returncode == 0 and "No staged backend inputs" in output, output
    else:
        assert result.returncode == 1 and "OCTOPUS_PYTEST_CLAIM" in output, output


@pytest.mark.parametrize("indirect", [False, True], ids=["direct-link", "indirect-link"])
def test_backend_claim_rejects_a_staged_target_of_local_dotenv(pytest_checkout, tmp_path, indirect):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    spec = root / "web/e2e/values.spec.ts"
    spec.parent.mkdir()
    before = "HOOK_SETTING=before\n"
    after = "HOOK_SETTING=staged\n"
    spec.write_text(before)
    if indirect:
        (root / ".env").symlink_to(".env.local")
        (root / ".env.local").symlink_to("web/e2e/values.spec.ts")
    else:
        (root / ".env").symlink_to("web/e2e/values.spec.ts")
    git(root, env, "add", "--", "tests", str(spec))
    commit_fixture(root, env)
    env["OCTOPUS_ENV_FILE"] = ".env"
    original = tmp_path / "original"
    result, report = run_backend_cli(root, env, original, "--gate", "pytest")
    assert result.returncode == 0 and report["success"], result.stdout + result.stderr

    spec.write_text(after)
    git(root, env, "add", "--", str(spec))
    spec.write_text(before)
    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, timeout=15)
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    claim_env = {
        **env,
        "LEFTHOOK_EXCLUDE": ",".join(["pytest", *(name for name in commands if name != "backend-evidence")]),
        "OCTOPUS_PYTEST_CLAIM": str(original),
    }
    result = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--no-gpg-sign", "-m", "Claim"],
        cwd=root, env=claim_env, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Backend candidate does not match the Git index" in result.stdout + result.stderr
    assert "web/e2e/values.spec.ts" in result.stdout + result.stderr, result.stdout + result.stderr

    output = tmp_path / "staged"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence",
                            timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    assert spec.read_text() == before


@pytest.mark.parametrize("deleted", [False, True], ids=["local-target", "deleted-target"])
def test_staged_backend_keeps_local_dotenv_inputs_without_restoring_deletions(pytest_checkout, tmp_path, deleted):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    browser = root / "web/e2e"
    browser.mkdir()
    target = browser / ".env.profile.spec.ts"
    target.write_text("HOOK_SETTING=local\n")
    ignore = root / ".gitignore"
    ignore.write_text(ignore.read_text() + "\nweb/e2e/.env.*\n")
    (root / ".env").symlink_to(".env.local")
    (root / ".env.local").symlink_to("web/e2e/.env.profile.spec.ts")
    test_core = root / "tests/test_gate.py"
    expected = None if deleted else "local"
    test_core.write_text(
        "from dotenv import dotenv_values\n\n"
        f"def test_core(): assert dotenv_values('.env').get('HOOK_SETTING') == {expected!r}\n",
    )
    if deleted:
        git(root, env, "add", "-f", "--", str(target))
        git(root, env, "add", "--", ".gitignore", "tests")
        commit_fixture(root, env)
        git(root, env, "rm", "--cached", "--", str(target))
    else:
        git(root, env, "add", "--", ".gitignore", "tests")
        test_core.write_text("def test_core(): assert False, 'only in the working tree'\n")

    output = tmp_path / "staged"
    result = run_pre_commit(root, {**env, "OCTOPUS_ENV_FILE": ".env", "OCTOPUS_PYTEST_OUTPUT": str(output)},
                            "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout, result.stdout
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "passed" and gate["counts"]["total"] == 6
    assert target.read_text() == "HOOK_SETTING=local\n"


def test_staged_backend_does_not_import_a_dotenv_targets_unstaged_conftest(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    marker = tmp_path / "unstaged plugin ran"
    plugin = root / "tests/conftest.py"
    plugin.write_text(
        "from pathlib import Path\n\n"
        f"def pytest_configure(): Path({str(marker)!r}).touch()\n",
    )
    (root / ".env").symlink_to("tests/conftest.py")
    test_core = root / "tests/test_gate.py"
    test_core.write_text("def test_core(): pass\n")
    git(root, env, "add", "--", "tests/test_*.py")
    env["OCTOPUS_ENV_FILE"] = ".env"
    original = tmp_path / "original"
    result, report = run_backend_cli(root, env, original, "--gate", "pytest")
    assert result.returncode == 0 and report["success"], result.stdout + result.stderr
    marker.unlink()

    result = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest", "OCTOPUS_PYTEST_CLAIM": str(original)},
                            "--command", "backend-evidence")
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "tests/conftest.py: missing from the index" in output, output
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "staged")}, "--command",
                            "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    assert not marker.exists()


def test_staged_dotenv_does_not_read_through_a_replaced_checkout_directory(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    external = tmp_path / "external"
    external.mkdir()
    (external / "local.env").write_text("HOOK_SETTING=outside-checkout\n")
    settings_dir = root / "config"
    settings_dir.symlink_to(external, target_is_directory=True)
    ignore = root / ".gitignore"
    ignore.write_text(ignore.read_text() + "\nconfig/local.env\n")
    (root / ".env").symlink_to("config/local.env")
    (root / "tests/test_gate.py").write_text(
        "from dotenv import dotenv_values\n\n"
        "def test_core(): assert dotenv_values('.env').get('HOOK_SETTING') is None\n",
    )
    git(root, env, "add", "--", ".gitignore", "config", "tests")
    commit_fixture(root, env)
    settings_dir.unlink()
    settings_dir.mkdir()
    tracked = settings_dir / "staged.txt"
    tracked.touch()
    git(root, env, "add", "-A", "--", "config")
    tracked.unlink()
    settings_dir.rmdir()
    settings_dir.symlink_to(external, target_is_directory=True)

    result = run_pre_commit(root, {**env, "OCTOPUS_ENV_FILE": ".env", "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "staged")},
                            "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout


@pytest.mark.parametrize("direct", [False, True], ids=["linked", "direct"])
def test_staged_local_dotenv_can_use_an_existing_dependency_mount(pytest_checkout, tmp_path, direct):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    selector = ".venv/pyvenv.cfg" if direct else ".env.local"
    if not direct:
        (root / selector).symlink_to(".venv/pyvenv.cfg")
    test_core = root / "tests/test_gate.py"
    test_core.write_text(
        "from pathlib import Path\n\n"
        f"def test_core(): assert Path({selector!r}).samefile('.venv/pyvenv.cfg')\n",
    )
    git(root, env, "add", "--", "tests")
    test_core.write_text("def test_core(): assert False, 'only in the working tree'\n")

    result = run_pre_commit(root, {**env, "OCTOPUS_ENV_FILE": selector,
                                  "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "staged")},
                            "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout


@pytest.mark.parametrize("source", ["staged", "installed", "local-results"])
def test_staged_dotenv_reads_the_effective_configured_source(pytest_checkout, tmp_path, source):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    if source == "local-results":
        selector = "tests/test-results/local.env"
        (root / selector).parent.mkdir()
        (root / selector).write_text("HOOK_SETTING=local-results\n")
    elif source == "staged":
        mount = root / ".venv"
        origin = mount.resolve()
        mount.unlink()
        (mount / "bin").mkdir(parents=True)
        for tool in (origin / "bin").iterdir():
            (mount / "bin" / tool.name).symlink_to(tool)
        (mount / "lib").symlink_to(origin / "lib", target_is_directory=True)
        (mount / "pyvenv.cfg").symlink_to(origin / "pyvenv.cfg")
        config = root / "config"
        config.mkdir()
        tracked = config / "settings.env"
        tracked.write_text("HOOK_SETTING=staged\n")
        git(root, env, "add", "--", tracked)
        tracked.write_text("HOOK_SETTING=working-tree\n")
        (mount / "config").symlink_to(config, target_is_directory=True)
        selector = ".venv/config/settings.env"
    else:
        mount = root / "web/node_modules"
        mount.mkdir()
        (mount / "values.env").write_text("HOOK_SETTING=installed\n")
        (mount / "selected.env").symlink_to("values.env")
        selector = "web/node_modules/selected.env"
    test = root / "tests/test_gate.py"
    test.write_text(
        "import os\n"
        "from dotenv import dotenv_values\n\n"
        "def test_core():\n"
        f"    assert dotenv_values(os.environ['OCTOPUS_ENV_FILE']).get('HOOK_SETTING') == {source!r}\n",
    )
    git(root, env, "add", "--", "tests")
    if source != "staged":
        test.write_text("def test_core(): assert False, 'only in the working tree'\n")

    result = run_pre_commit(root, {**env, "OCTOPUS_ENV_FILE": selector,
                                  "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "staged")},
                            "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    if source == "staged":
        assert tracked.read_text() == "HOOK_SETTING=working-tree\n"


@pytest.mark.parametrize("default_selector", [False, True], ids=["staged-link", "default-selector"])
def test_staged_dotenv_follows_git_after_an_external_alias(pytest_checkout, tmp_path, default_selector):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    config = root / "config"
    config.mkdir()
    (config / "before.env").write_text("HOOK_SETTING=before\n")
    (config / "after.env").write_text("HOOK_SETTING=after\n")
    alias = config / "alias.env"
    alias.symlink_to("before.env")
    git(root, env, "add", "--", "config")
    commit_fixture(root, env)
    if default_selector:
        env.pop("OCTOPUS_ENV_FILE", None)
        expected = "before"
    else:
        env["OCTOPUS_ENV_FILE"] = ".env"
        alias.unlink()
        alias.symlink_to("after.env")
        git(root, env, "add", "--", alias)
        alias.unlink()
        alias.symlink_to("before.env")
        expected = "after"
    external = tmp_path / "selected.env"
    external.symlink_to(alias)
    (root / ".env").symlink_to(external)
    test = root / "tests/test_gate.py"
    test.write_text(
        "import os\n"
        "from dotenv import dotenv_values\n\n"
        "def test_core():\n"
        f"    assert dotenv_values(os.environ['OCTOPUS_ENV_FILE'])['HOOK_SETTING'] == {expected!r}\n",
    )
    git(root, env, "add", "--", "tests")

    output = tmp_path / "staged"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence",
                            timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    assert os.readlink(alias) == "before.env"
    claim = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest", "OCTOPUS_PYTEST_CLAIM": str(output)},
                           "--command", "backend-evidence")
    assert claim.returncode == 0, claim.stdout + claim.stderr
    assert "Claimed the full backend pass" in claim.stdout


@pytest.mark.parametrize("direct", [False, True], ids=["linked", "direct"])
def test_staged_dotenv_does_not_add_a_local_source_resource(pytest_checkout, tmp_path, direct):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    resource = root / "tests/.env.fixture.txt"
    ignore = root / ".gitignore"
    ignore.write_text(ignore.read_text() + "\ntests/.env.fixture.txt\n")
    resource.write_text("HOOK_SETTING=local\n")
    selector = "tests/.env.fixture.txt" if direct else ".env"
    if not direct:
        (root / selector).symlink_to("tests/.env.fixture.txt")
    config_assertion = "    assert dotenv_values('.env')['HOOK_SETTING'] == 'local'\n" if not direct else ""
    marker = tmp_path / "resource was visible"
    (root / "tests/test_gate.py").write_text(
        "from pathlib import Path\n"
        "from dotenv import dotenv_values\n\n"
        "def test_core():\n"
        f"{config_assertion}"
        f"    if Path('tests/.env.fixture.txt').exists(): Path({str(marker)!r}).touch()\n",
    )
    git(root, env, "add", "--", ".gitignore", "tests")
    env["OCTOPUS_ENV_FILE"] = selector
    original = tmp_path / "original"
    result, report = run_backend_cli(root, env, original, "--gate", "pytest")
    assert result.returncode == 0 and report["success"], result.stdout + result.stderr
    marker.unlink()

    result = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest", "OCTOPUS_PYTEST_CLAIM": str(original)},
                            "--command", "backend-evidence")
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "tests/.env.fixture.txt: missing from the index" in output, output
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "staged")}, "--command",
                            "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    assert not marker.exists()


def test_backend_claim_rejects_a_different_external_dotenv_target_with_equal_bytes(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    git(root, env, "add", "--", "tests")
    original_target = tmp_path / "before.env"
    new_target = tmp_path / "after.env"
    original_target.write_text("HOOK_SETTING=unchanged\n")
    new_target.write_bytes(original_target.read_bytes())
    selector = root / ".env.local"
    selector.symlink_to(original_target)
    env["OCTOPUS_ENV_FILE"] = selector.name
    original = tmp_path / "original"
    result, report = run_backend_cli(root, env, original, "--gate", "pytest")
    assert result.returncode == 0 and report["success"], result.stdout + result.stderr

    selector.unlink()
    selector.symlink_to(new_target)
    result = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest", "OCTOPUS_PYTEST_CLAIM": str(original)},
                            "--command", "backend-evidence")
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "dotenv target differs" in output, output


def test_staged_dotenv_reuses_the_copied_frontend_installation(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    package = root / "web/node_modules/commit-verify"
    package.mkdir(parents=True)
    tracked = package / "tracked.cjs"
    tracked.touch()
    (package / "local.env").write_text("HOOK_SETTING=installed\n")
    (root / ".env.local").symlink_to("web/node_modules/commit-verify/local.env")
    test_core = root / "tests/test_gate.py"
    test_core.write_text(
        "from pathlib import Path\n"
        "from dotenv import dotenv_values\n\n"
        "def test_core():\n"
        "    assert dotenv_values('.env.local')['HOOK_SETTING'] == 'installed'\n"
        "    assert Path('.env.local').samefile('web/node_modules/commit-verify/local.env')\n",
    )
    git(root, env, "add", "-f", "--", str(tracked))
    git(root, env, "add", "--", "tests")
    test_core.write_text("def test_core(): assert False, 'only in the working tree'\n")

    result = run_pre_commit(root, {**env, "OCTOPUS_ENV_FILE": ".env.local",
                                  "OCTOPUS_PYTEST_OUTPUT": str(tmp_path / "staged")},
                            "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout


def test_backend_claim_verifies_the_index_offered_by_git_commit(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    resource = "tests/fixtures/codex-file-change-result.json"
    additional = "tests/fixtures/new-input.json"
    other = "tests/fixtures/another-input.json"
    (root / resource).parent.mkdir()
    (root / resource).write_text('"original"\n')
    (root / other).write_text('"baseline"\n')
    dotenv = root / "tracked.env"
    dotenv.write_text("HOOK_SETTING=original\n")
    env["OCTOPUS_ENV_FILE"] = str(dotenv)
    (root / "tests/test_gate.py").write_text(
        "import json\nfrom pathlib import Path\n\n"
        f"def test_core(): assert json.loads(Path({resource!r}).read_text()) != 'failure'\n",
    )
    git(root, env, "add", "--", "tests", str(dotenv))
    commit_fixture(root, env)

    (root / resource).write_text('"failure"\n')
    git(root, env, "add", "--", resource)
    (root / resource).write_text('"repaired"\n')
    (root / additional).write_text('"new"\n')
    output = tmp_path / "staged failure"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence", timeout=30)
    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    core = next(module for module in gate["modules"] if module["id"] == "core")
    assert "assert 'failure' != 'failure'" in Path(core["log"]).read_text()
    assert core["cwd"] != str(root)

    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, timeout=15)
    passing = tmp_path / "combined backend evidence"
    ready = tmp_path / "remove evidence during final index read"
    first_read = tmp_path / "first index read"
    junit = passing / "pytest-core.xml"
    actual_git = shutil.which("git")
    git_shim = tmp_path / "toolchain/git"
    git_shim.parent.mkdir()
    git_shim.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = write-tree ] && [ -f {shlex.quote(str(ready))} ]; then\n'
        f"  if [ -f {shlex.quote(str(first_read))} ]; then rm -- {shlex.quote(str(junit))};\n"
        f"  else touch -- {shlex.quote(str(first_read))}; fi\n"
        "fi\n"
        f'exec {shlex.quote(actual_git)} "$@"\n',
    )
    git_shim.chmod(0o700)
    env["PATH"] = os.pathsep.join((str(git_shim.parent), env["PATH"]))
    result, _ = run_backend_cli(root, env, passing, "--gate", "pytest")
    assert result.returncode == 0, result.stdout + result.stderr
    dotenv.write_text("HOOK_SETTING=only-in-the-working-tree\n")
    doc = root / "docs/user-guide.md"
    doc.parent.mkdir()
    doc.write_text("# A guide change after the backend check\n")
    git(root, env, "add", "--", str(doc))
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    env.update(
        LEFTHOOK_EXCLUDE=",".join(["pytest", *(name for name in commands if name != "backend-evidence")]),
        OCTOPUS_PYTEST_CLAIM=str(passing),
        OCTOPUS_PYTEST_OUTPUT=str(tmp_path / "must not execute"),
    )
    commit = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--no-gpg-sign", "-m", "Repair"]

    result = subprocess.run(commit, cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"{resource}: staged contents" in result.stdout + result.stderr
    assert f"{additional}: missing from the index" in result.stdout + result.stderr

    git(root, env, "add", "--", resource, additional)
    result = run_pre_commit(root, env, "--command", "backend-evidence")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Claimed the full backend pass" in result.stdout

    (root / other).write_text('"staged outside the requested commit"\n')
    git(root, env, "add", "--", other)
    result = subprocess.run([*commit, "--only", "--", resource, additional], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Claimed the full backend pass" in result.stdout + result.stderr
    staged = subprocess.check_output(["git", "diff", "--cached", "--name-only"], cwd=root, env=env, text=True)
    assert set(staged.splitlines()) == {other, "docs/user-guide.md"}
    assert not Path(env["OCTOPUS_PYTEST_OUTPUT"]).exists()

    # Restore the original commit base so the same evidence still applies
    # to a relevant staged change when an original artifact disappears.
    git(root, env, "reset", "--soft", "HEAD^")
    (root / other).write_text('"baseline"\n')
    git(root, env, "add", "--", other)
    ready.touch()
    result = run_pre_commit(root, env, "--command", "backend-evidence")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Backend evidence changed during claim" in result.stdout + result.stderr
    assert "pytest-core.xml" in result.stdout + result.stderr
    assert not junit.exists()
    ready.unlink()
    result = run_pre_commit(root, env, "--command", "backend-evidence")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "pytest-core.xml" in result.stdout + result.stderr
    assert not Path(env["OCTOPUS_PYTEST_OUTPUT"]).exists()


@pytest.mark.parametrize("local", [False, True], ids=["staged-absolute-dotenv", "ignored-local-dotenv"])
def test_staged_backend_uses_the_correct_settings_in_its_snapshot(pytest_checkout, tmp_path, local):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    dotenv = root / (".env.local" if local else "tracked.env")
    dotenv.write_text("HOOK_PROBE=expected\n")
    (root / "tests/test_gate.py").write_text(
        "import os\nfrom dotenv import dotenv_values\n\n"
        "def test_core(): assert dotenv_values(os.environ['OCTOPUS_ENV_FILE'])['HOOK_PROBE'] == 'expected'\n",
    )
    git(root, env, "add", "--", "tests")
    if local:
        # An ordinary untracked input forces the same staged snapshot path.
        (root / "tests/not-in-the-index.json").write_text("{}\n")
    else:
        git(root, env, "add", "--", str(dotenv))
        dotenv.write_text("HOOK_PROBE=from-working-tree\n")
    output = tmp_path / "dotenv evidence"
    env.update(OCTOPUS_ENV_FILE=str(dotenv), OCTOPUS_PYTEST_OUTPUT=str(output))
    result = run_pre_commit(root, env, "--command", "backend-evidence", timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "passed" and gate["counts"]["total"] == 6


@pytest.mark.parametrize("change", ["delete", "guide"])
def test_backend_gate_checks_the_selected_tracked_dotenv(pytest_checkout, tmp_path, change):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    path = ".env.local" if change == "delete" else "docs/user-guide.md"
    dotenv = root / path
    dotenv.parent.mkdir(exist_ok=True)
    dotenv.write_text("HOOK_PROBE=expected\n")
    (root / "tests/test_gate.py").write_text(
        "import os\nfrom dotenv import dotenv_values\n\n"
        "def test_core(): assert dotenv_values(os.environ['OCTOPUS_ENV_FILE']).get('HOOK_PROBE') == 'expected'\n",
    )
    git(root, env, "add", "-f", "--", "tests", path)
    commit_fixture(root, env)
    if change == "delete":
        git(root, env, "rm", "--cached", "--", path)
    else:
        dotenv.write_text("HOOK_PROBE=from-the-index\n")
        git(root, env, "add", "--", path)
    output = tmp_path / "staged dotenv failure"
    env.update(OCTOPUS_ENV_FILE=str(dotenv), OCTOPUS_PYTEST_OUTPUT=str(output))
    result = run_pre_commit(root, env, "--command", "backend-evidence", timeout=30)
    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    core = next(module for module in gate["modules"] if module["id"] == "core")
    assert core["status"] == "failed"


@pytest.mark.parametrize("double_root", [False, True], ids=["single-root", "double-root"])
def test_staged_backend_relocates_absolute_repo_symlinks(pytest_checkout, tmp_path, double_root):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    target = root / "tests/resource.txt"
    target.write_text("from the index\n")
    target.chmod(0o700)
    (root / "tests/link-to-resource").symlink_to("/" + str(target) if double_root else target)
    (root / "tests/test_gate.py").write_text(
        "import stat\nfrom pathlib import Path\n\n"
        "def test_core():\n"
        "    link = Path('tests/link-to-resource')\n"
        "    assert link.read_text() == 'from the index\\n'\n"
        "    assert link.stat().st_mode & stat.S_IXUSR\n",
    )
    git(root, env, "add", "--", "tests")
    target.write_text("only in working tree\n")
    target.chmod(0o600)
    output = tmp_path / "symlink evidence"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence", timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "passed"


@pytest.mark.parametrize("scenario", ["claim-after-run", "tracked-install", "index-drift", "settings-drift"])
def test_isolated_backend_checks_inputs_after_checkout_removal(pytest_checkout, tmp_path, scenario):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    resource = "tests/settings.json"
    (root / resource).write_text('"staged"\n')
    body = (
        "import json, os\nfrom pathlib import Path\nfrom dotenv import dotenv_values\n\n"
        "def test_core():\n"
        f"    assert json.loads(Path({resource!r}).read_text()) == 'staged'\n"
    )
    dotenv = tmp_path / "external.env"
    if scenario == "settings-drift":
        dotenv.write_text("HOOK_PROBE=expected\n")
        env["OCTOPUS_ENV_FILE"] = os.path.relpath(dotenv, root)
        body += "    assert dotenv_values(os.environ['OCTOPUS_ENV_FILE'])['HOOK_PROBE'] == 'expected'\n"
    tracked_dependency_input = "web/node_modules/commit-verify/index.cjs"
    dependency = root / tracked_dependency_input
    sibling = dependency.with_name("sibling.cjs")
    if scenario == "claim-after-run":
        venv = root / ".venv"
        installed = venv.resolve(strict=True)
        venv.unlink()
        shutil.copytree(installed, venv, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        dependency.parent.mkdir(parents=True)
        dependency.write_text("module.exports = 'installed';\n")
        body += f"    assert Path({tracked_dependency_input!r}).is_file()\n"
    elif scenario == "tracked-install":
        dependency.parent.mkdir(parents=True)
        removed = dependency.with_name("removed.cjs")
        removed.write_text("module.exports = 'retired';\n")
        git(root, env, "add", "-f", "--", str(removed))
        commit_fixture(root, env)
        git(root, env, "rm", "--cached", "--", str(removed))
        dependency.write_text("module.exports = 'staged';\n")
        git(root, env, "add", "-f", "--", tracked_dependency_input)
        dependency.write_text("module.exports = 'working tree';\n")
        sibling.write_text("console.log(require('./index.cjs'));\n")
        launcher = dependency.parent.parent / ".bin/verify"
        launcher.parent.mkdir()
        launcher.symlink_to(sibling)
        body += (
            "    import subprocess\n"
            f"    assert subprocess.check_output(['node', {launcher.relative_to(root).as_posix()!r}], text=True).strip() == 'staged'\n"
            f"    assert not Path({removed.relative_to(root).as_posix()!r}).exists()\n"
        )
    (root / "tests/test_gate.py").write_text(body)
    # Git preserves the owner executable bit, regardless of the runner's umask.
    (root / "scripts/check.sh").chmod(0o755)
    git(root, env, "add", "--", "tests")
    if scenario != "tracked-install":
        (root / resource).write_text('"working tree"\n')
    if scenario.endswith("-drift"):
        actual_git = shlex.quote(shutil.which("git"))
        git_shim = tmp_path / "tools/git"
        git_shim.parent.mkdir()
        if scenario == "index-drift":
            mutation = f"{actual_git} -C {shlex.quote(str(root))} add -- {shlex.quote(resource)}"
        else:
            mutation = f"echo HOOK_PROBE=from-cleanup > {shlex.quote(str(dotenv))}"
        git_shim.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = worktree ] && [ "$2" = remove ]; then\n'
            f"  {mutation} || exit 1\n"
            "fi\n"
            f'exec {actual_git} "$@"\n',
        )
        git_shim.chmod(0o700)
        env["PATH"] = os.pathsep.join((str(git_shim.parent), env["PATH"]))
    output = tmp_path / "isolated backend evidence"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence", timeout=30)
    assert "Verifying the staged backend candidate" in result.stdout
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "passed"
    if scenario == "index-drift":
        staged = subprocess.check_output(["git", "show", f":{resource}"], cwd=root, env=env, text=True)
        assert staged == '"working tree"\n'
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"Backend inputs changed in the index during verification: {resource}" in result.stdout + result.stderr
    elif scenario == "settings-drift":
        assert dotenv.read_text() == "HOOK_PROBE=from-cleanup\n"
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"Local settings input {dotenv} changed during backend verification" in result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        unexpected_execution = tmp_path / "must not execute"
        env.update(LEFTHOOK_EXCLUDE="pytest", OCTOPUS_PYTEST_CLAIM=str(output),
                   OCTOPUS_PYTEST_OUTPUT=str(unexpected_execution))
        result = run_pre_commit(root, env, "--command", "backend-evidence")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Claimed the full backend pass" in result.stdout
        assert not unexpected_execution.exists()
        if scenario == "claim-after-run":
            git(root, env, "add", "-f", "--", tracked_dependency_input)
            result = run_pre_commit(root, env, "--command", "backend-evidence")
            assert result.returncode == 1, result.stdout + result.stderr
            assert f"{tracked_dependency_input}: missing from the checked candidate" in result.stdout + result.stderr
        else:
            sibling.write_text("console.log('different installed package');\n")
            result = run_pre_commit(root, env, "--command", "backend-evidence")
            assert result.returncode == 1, result.stdout + result.stderr
            assert "installed_frontend" in result.stdout + result.stderr
            assert not unexpected_execution.exists()


@pytest.mark.parametrize("change", ["file-to-directory", "directory-to-file"])
def test_staged_backend_preserves_installed_files_across_frontend_path_type_changes(pytest_checkout, tmp_path, change):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    slot = root / "web/node_modules/commit-verify/package-slot"
    previous = slot if change == "file-to-directory" else slot / "old.cjs"
    current = slot / "index.cjs" if change == "file-to-directory" else slot
    previous.parent.mkdir(parents=True)
    previous.write_text("module.exports = 'obsolete';\n")
    git(root, env, "add", "-f", "--", str(previous))
    commit_fixture(root, env)
    git(root, env, "rm", "--", str(previous))
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_text("module.exports = 'staged';\n")
    git(root, env, "add", "-f", "--", str(current))
    current.write_text("module.exports = 'working tree';\n")
    # The installed entry still applies after the transition. In the
    # file-to-directory case it sits beneath the old tracked path.
    sibling = current.with_name("installed.cjs")
    sibling.write_text(f"console.log(require('./{current.name}'));\n")
    (root / "tests/test_gate.py").write_text(
        "import subprocess\nfrom pathlib import Path\n\n"
        "def test_core():\n"
        f"    assert Path({slot.relative_to(root).as_posix()!r}).is_dir() is {change == 'file-to-directory'!r}\n"
        f"    assert subprocess.check_output(['node', {sibling.relative_to(root).as_posix()!r}], text=True).strip() == 'staged'\n"
    )
    git(root, env, "add", "--", "tests")

    output = tmp_path / "isolated swap evidence"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence", timeout=45)
    assert "Verifying the staged backend candidate" in result.stdout
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((output / "results.json").read_text())["success"]
    unexpected = tmp_path / "must not execute"
    result = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest", "OCTOPUS_PYTEST_CLAIM": str(output),
                                   "OCTOPUS_PYTEST_OUTPUT": str(unexpected)}, "--command", "backend-evidence")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Claimed the full backend pass" in result.stdout
    assert not unexpected.exists()


def test_backend_claim_reuses_full_evidence_with_frontend_intent_to_add(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    package = root / "web/node_modules/commit-verify"
    package.mkdir(parents=True)
    intent = package / "installed.cjs"
    intent.write_text("module.exports = 'installed';\n")
    git(root, env, "add", "-f", "-N", "--", str(intent))
    empty = package / "empty.cjs"
    empty.touch()
    git(root, env, "add", "-f", "--", str(empty))
    (root / "tests/test_gate.py").write_text(
        "from pathlib import Path\n\n"
        f"def test_core(): assert Path({intent.relative_to(root).as_posix()!r}).is_file()\n",
    )
    git(root, env, "add", "--", "tests")
    output = tmp_path / "complete worktree evidence"
    result, report = run_backend_cli(root, env, output, "--gate", "pytest")
    assert result.returncode == 0 and report["success"], result.stdout + result.stderr

    unexpected = tmp_path / "must not execute"
    result = run_pre_commit(root, {**env, "LEFTHOOK_EXCLUDE": "pytest", "OCTOPUS_PYTEST_CLAIM": str(output),
                                   "OCTOPUS_PYTEST_OUTPUT": str(unexpected)}, "--command", "backend-evidence")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Claimed the full backend pass" in result.stdout
    assert not unexpected.exists()


def test_staged_frontend_directory_does_not_follow_a_working_tree_link(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    package = root / "web/node_modules/commit-verify"
    package.mkdir(parents=True)
    payload = package / "index.cjs"
    payload.write_text("module.exports = 'staged';\n")
    git(root, env, "add", "-f", "--", str(payload))
    local = root / ".scratch/local-install"
    local.parent.mkdir()
    package.rename(local)
    (local / "only-in-working-tree.cjs").touch()
    package.symlink_to(local, target_is_directory=True)
    (root / "tests/test_gate.py").write_text(
        "from pathlib import Path\n\n"
        "def test_core():\n"
        f"    package = Path({package.relative_to(root).as_posix()!r})\n"
        "    assert (package / 'index.cjs').read_text() == \"module.exports = 'staged';\\n\"\n"
        "    assert not (package / 'only-in-working-tree.cjs').exists()\n"
    )
    git(root, env, "add", "--", "tests")
    output = tmp_path / "isolated directory evidence"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence", timeout=45)
    assert "Verifying the staged backend candidate" in result.stdout
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("worker_only", [False, True], ids=["collection", "worker"])
def test_staged_backend_refuses_plugins_outside_the_candidate(pytest_checkout, tmp_path, worker_only):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    tests = root / "tests"
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    module = root / ".scratch/only_worktree_plugin.py"
    module.parent.mkdir()
    module.write_text("def pytest_configure(config): pass\n")
    if worker_only:
        (tests / "test_more_core.py").write_text("def test_more_core(): pass\n")
        plugin = (
            "def pytest_configure(config):\n"
            "    if hasattr(config, 'workerinput'):\n"
            "        import only_worktree_plugin\n"
            "        config.pluginmanager.register(only_worktree_plugin)\n"
        )
    else:
        plugin = "pytest_plugins = ['only_worktree_plugin']\n"
    (tests / "conftest.py").write_text(f"import sys\nsys.path.insert(0, {str(module.parent)!r})\n{plugin}")
    git(root, env, "add", "--", "tests")
    output = tmp_path / "unverified plugin evidence"
    result = run_pre_commit(root, {**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, "--command", "backend-evidence", timeout=30)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Verifying the staged backend candidate" in result.stdout
    assert "only_worktree_plugin" in result.stdout + result.stderr
    assert "Cannot verify" in result.stdout + result.stderr


@pytest.mark.parametrize("retirement", ["normal", "first-failure", "unconfirmed"])
def test_cancelling_the_staged_backend_retires_its_process_and_checkout(pytest_checkout, tmp_path, retirement):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    marker = tmp_path / "active test pid"
    (root / "tests/test_gate.py").write_text(
        "import json, os, time\nfrom pathlib import Path\n\n"
        "def test_wait_for_cancellation():\n"
        f"    marker = Path({str(marker)!r})\n"
        "    pending = marker.with_suffix('.pending')\n"
        "    pending.write_text(json.dumps([os.getpid(), str(Path.cwd())]))\n"
        "    pending.replace(marker)\n"
        "    time.sleep(90)\n",
    )
    git(root, env, "add", "--", "tests")
    (root / "tests/unstaged-input.json").touch()
    env["TMPDIR"] = str(tmp_path)
    observed = tmp_path / "checkout seen by retirement retry"
    if retirement != "normal":
        injector = tmp_path / "inject-retirement-failure"
        injector.mkdir()
        (injector / "sitecustomize.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "if 'scripts.backend_staged' in sys.orig_argv:\n"
            "    from scripts.check_runner import GateChildren\n"
            "    original = GateChildren.retire\n"
            "    attempts = 0\n"
            "    def retire(owner):\n"
            "        global attempts\n"
            "        if owner.process is None: return original(owner)\n"
            "        attempts += 1\n"
            "        if attempts == 1: raise OSError('Injected first retirement failure')\n"
            f"        snapshot = Path(json.loads(Path({str(marker)!r}).read_text())[1])\n"
            f"        Path({str(observed)!r}).write_text(str(snapshot.is_dir()))\n"
            f"        if {retirement == 'unconfirmed'!r}:\n"
            "            try: original(owner)\n"
            "            finally:\n"
            "                owner.retirement_confirmed = False\n"
            "                raise OSError('Injected unconfirmed retirement')\n"
            "        return original(owner)\n"
            "    GateChildren.retire = retire\n",
        )
        env["PYTHONPATH"] = os.pathsep.join((str(injector), str(root)))
    worktrees = ["git", "worktree", "list", "--porcelain"]
    before = subprocess.check_output(worktrees, cwd=root, env=env)
    with subprocess.Popen(["./scripts/check.sh", "--staged-backend"], cwd=root, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True) as process:
        test_process = None
        snapshot = None
        try:
            deadline = time.monotonic() + 30
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert marker.exists(), "The staged backend never dispatched its core test"
            pid, cwd = json.loads(marker.read_text())
            test_process = Path(f"/proc/{pid}")
            snapshot = Path(cwd)
            assert subprocess.check_output(worktrees, cwd=root, env=env) != before
            process.send_signal(signal.SIGTERM)
            log, _ = process.communicate(timeout=25)
            diagnostic = log.decode(errors="replace")
            if retirement != "normal":
                assert observed.read_text() == "True"
            assert not test_process.exists()
            if retirement == "unconfirmed":
                assert process.returncode == 1, diagnostic
                assert str(snapshot) in diagnostic and "pending backend retirement" in diagnostic
                assert (snapshot / ".git").is_file()
                assert subprocess.check_output(worktrees, cwd=root, env=env) != before
            else:
                assert process.returncode == 128 + signal.SIGTERM, diagnostic
                assert not snapshot.parent.exists()
                assert subprocess.check_output(worktrees, cwd=root, env=env) == before
        finally:
            if process.poll() is None or (test_process is not None and test_process.exists()):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if snapshot is not None and (snapshot / ".git").is_file():
                git(root, env, "worktree", "remove", "--force", str(snapshot))


@pytest.mark.parametrize(("variable", "value"), [
    ("PYTEST_ADDOPTS", "-k pass_only"),
    ("PYTEST_PLUGINS", "custom_pytest_plugin"),
    ("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1"),
])
def test_full_pytest_hook_refuses_inherited_selection(pytest_checkout, tmp_path, variable, value):
    root, env = pytest_checkout
    output = tmp_path / "refused hook evidence"
    env[variable] = value
    env["OCTOPUS_PYTEST_OUTPUT"] = str(output)

    result = run_pre_commit(root, env, "--command", "backend-evidence")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "bringing up nodes" not in result.stdout
    message = f"Unset {variable} to certify the requested pytest selection"
    assert message in result.stdout
    evidence = json.loads((output / "results.json").read_text())
    [full] = evidence["gates"]
    assert evidence["state"] == "complete" and not evidence["success"]
    assert full["id"] == "pytest" and full["evidence_error"] == message
    assert full["selection_environment"][variable] == value
    assert full["returncode"] is None and full["log"] is None and full["report"] is None


def test_pytest_hook_certifies_full_coverage_without_an_explicit_evidence_directory(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    git(root, env, "add", "--", "tests")
    env.pop("OCTOPUS_PYTEST_OUTPUT", None)
    env["TMPDIR"] = str(tmp_path)

    result = run_pre_commit(root, env, "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)

    assert result.returncode == 0, result.stdout + result.stderr
    [report] = tmp_path.glob("octopus-check-*/results.json")
    [gate] = json.loads(report.read_text())["gates"]
    assert gate["id"] == "pytest" and gate["status"] == "passed"
    assert gate["counts"]["total"] == 6
    assert all(Path(module["record"]).is_file() for module in gate["modules"])


@pytest.mark.parametrize(("entry", "code", "local_config"), [
    ("hook", 1, False),
    ("hook", 5, False),
    ("hook", 1, True),
    ("combined", 1, True),
])
def test_full_pytest_preserves_failed_execution(pytest_checkout, tmp_path, entry, code, local_config):
    root, env = pytest_checkout
    if code == 5:
        (root / "tests/test_gate.py").write_text("import pytest\n@pytest.mark.real\ndef test_live(): assert False\n")
        git(root, env, "add", "--", "tests/test_gate.py")
    else:
        seed_backend_modules(root / "tests")
    git(root, env, "add", "--", "tests")
    if local_config:
        (root / "pytest.ini").write_text("[pytest]\naddopts = -k pass_only\n")
    output = tmp_path / "failed pytest evidence"
    if entry == "hook":
        env["OCTOPUS_PYTEST_OUTPUT"] = str(output)
        result = run_pre_commit(root, env, "--command", "backend-evidence", timeout=FULL_BACKEND_FIXTURE_TIMEOUT)
    else:
        result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                                cwd=root, env=env, text=True, capture_output=True, timeout=FULL_BACKEND_FIXTURE_TIMEOUT)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"(exit {code})" in result.stdout
    evidence = json.loads((output / "results.json").read_text())
    [full] = evidence["gates"]
    assert evidence["state"] == "complete" and not evidence["success"]
    assert full["id"] == "pytest" and full["status"] == "failed"
    assert full["returncode"] == code
    if code == 1:
        assert full["evidence_error"] is None
        assert full["counts"]["passed"] == 6 and full["counts"]["failed"] == 1
        core = next(module for module in full["modules"] if module["id"] == "core")
        assert core["counts"]["passed"] == 1 and core["counts"]["failed"] == 1
        assert "expected fixture failure" in Path(core["log"]).read_text()
        assert Path(core["report"]).is_file()
        assert json.loads(Path(core["record"]).read_text())["state"] == "complete"
    else:
        assert "Native full pytest collection failed" in full["evidence_error"]
        assert all(module["status"] == "not-run" for module in full["modules"])


def test_full_pytest_rejects_same_count_with_different_parameter_identity(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "collection mismatch evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("""
import pytest

@pytest.mark.parametrize("mode", ["planned", "substituted"])
def test_core(mode):
    pass
""")
    (tests / "conftest.py").write_text("""
def pytest_collection_modifyitems(config, items):
    exclude = "substituted" if config.option.collectonly else "planned"
    items[:] = [item for item in items if not item.nodeid.endswith(f"[{exclude}]")]
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["status"] == "failed"
    core = next(module for module in gate["modules"] if module["id"] == "core")
    assert ET.parse(core["report"]).find("testsuite").get("tests") == "1"
    assert "tests/test_gate.py::test_core[planned]" in core["evidence_error"]
    assert "tests/test_gate.py::test_core[substituted]" in core["evidence_error"]


def test_full_pytest_continues_after_a_certified_worker_failure(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "full evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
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
    assert gate["evidence_error"] is None
    assert gate["counts"] == {"total": 9, "passed": 6, "failed": 1, "skipped": 2, "errors": 0}
    modules = {module["id"]: module for module in gate["modules"]}
    assert list(modules) == ["wiki", "native-agy", "native-codex", "native-claude", "extensions", "core"]
    wiki = modules["wiki"]
    assert wiki["status"] == "failed" and wiki["retired"] is True
    assert wiki["workers_started"] == 2 and wiki["argv"][4:6] == ["-m", "pytest"]
    assert "ordinary wiki failure" in Path(wiki["log"]).read_text()
    other_modules = [module for module in modules.values() if module is not wiki]
    assert all(module["status"] == "passed" for module in other_modules)
    assert all(json.loads(Path(module["record"]).read_text())["state"] == "complete" for module in modules.values())


def test_backend_scope_without_output_uses_formal_selection_and_records_only_its_domain(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    env["TMPDIR"] = str(tmp_path)
    command = ["./scripts/check.sh", "--scope", "wiki"]
    blocked = subprocess.run(command, cwd=root, env={**env, "PYTEST_ADDOPTS": "-k test_domain"},
                             text=True, capture_output=True, timeout=20)
    assert blocked.returncode == 1
    assert "Unset PYTEST_ADDOPTS to certify the requested pytest selection" in blocked.stdout
    assert "pytest module wiki" not in blocked.stdout

    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=20)

    assert result.returncode == 0, result.stdout + result.stderr
    report = Path(result.stdout.rsplit("Evidence: ", 1)[1].strip())
    [gate] = json.loads(report.read_text())["gates"]
    [wiki] = gate["modules"]
    assert gate["id"] == "pytest-wiki" and wiki["status"] == "passed"
    assert gate["counts"]["total"] == 1 and gate["planned_cases"] == 7
    assert Path(wiki["record"]).is_file()


def test_backend_plan_reuses_an_unaffected_module_after_an_agy_fix(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    source = root / "server/harness/_agy_acp_codec.py"
    source.parent.mkdir(parents=True)
    source.write_text("def limit(): return 100\n")
    original = tmp_path / "original"
    previous = subprocess.run(
        ["./scripts/check.sh", "--scope", "native-codex", "--output", str(original)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert previous.returncode == 0, previous.stdout + previous.stderr

    source.write_text("def limit(): return 200\n")
    preview = tmp_path / "preview"
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "pytest", "--plan", "--reuse-from", str(original), "--output", str(preview)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((preview / "results.json").read_text())
    assert report["success"] is False
    [gate] = report["gates"]
    modules = {module["id"]: module for module in gate["modules"]}
    assert modules["native-agy"]["action"] == "run"
    assert modules["native-codex"]["action"] == "reuse"
    assert modules["native-codex"]["record"] == str(original / "pytest-native-codex-result.json")
    assert not list(preview.glob("pytest-*-result.json"))


def run_backend_cli(root, env, output, *args, instrument=None):
    entry = ["./scripts/check.sh"] if instrument is None else [
        "bash", "-c", '. ./scripts/toolchain-env.sh && export PYTHONUNBUFFERED=1 && exec "$@"',
        "instrumented-check", str(root / ".venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null",
        "-c", instrument,
    ]
    process = subprocess.run([*entry, *args, "--output", str(output)],
                             cwd=root, env=env, text=True, capture_output=True, timeout=45)
    return process, json.loads((output / "results.json").read_text())


def test_playwright_specs_reuse_backend_evidence_until_shared_inputs_change(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    (root / "server").mkdir()
    (root / "server/__init__.py").touch()
    browser = root / "web/e2e"
    browser.mkdir()
    spec = browser / "flow.spec.ts"
    linked_spec = browser / "linked.spec.ts"
    for path in (spec, linked_spec):
        path.write_text('const greeting = "before";\n')
    (root / "tests/linked-resource.txt").symlink_to("../web/e2e/linked.spec.ts")
    git(root, env, "add", "--", "server", "tests", "web/e2e")
    commit_fixture(root, env)
    backend_change = root / "tests/backend-fixture.json"
    backend_change.write_text("{}\n")
    git(root, env, "add", "--", str(backend_change))

    original = tmp_path / "original"
    process, report = run_backend_cli(root, env, original, "--gate", "pytest")
    assert process.returncode == 0 and report["success"], process.stdout + process.stderr

    spec.write_text('const greeting = "after";\n')
    git(root, env, "add", "--", str(spec))
    combined = tmp_path / "combined"
    process, report = run_backend_cli(root, env, combined, "--gate", "pytest", "--reuse-from", str(original))
    assert process.returncode == 0 and report["success"], process.stdout + process.stderr
    [backend] = report["gates"]
    assert [module["action"] for module in backend["modules"]] == ["reuse"] * 6, backend["modules"]
    assert not list(combined.glob("pytest-*-result.json"))

    git(root, env, "reset", "--", str(backend_change))
    commit_env = {**env, "LEFTHOOK_EXCLUDE": "pytest"}
    result = run_pre_commit(root, commit_env, "--command", "backend-evidence")
    assert result.returncode == 0 and "No staged backend inputs" in result.stdout, result.stdout + result.stderr
    git(root, env, "add", "--", str(backend_change))
    spec.write_text('const greeting = "only in the working tree";\n')
    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, timeout=15)
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    hook_output = tmp_path / "must not execute"
    claim_env = {
        **env,
        "LEFTHOOK_EXCLUDE": ",".join(["pytest", *(name for name in commands if name != "backend-evidence")]),
        "OCTOPUS_PYTEST_CLAIM": str(combined),
        "OCTOPUS_PYTEST_OUTPUT": str(hook_output),
    }
    commit = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--no-gpg-sign", "-m", "Claim"],
        cwd=root, env=claim_env, text=True, capture_output=True, timeout=30,
    )
    assert commit.returncode == 0, commit.stdout + commit.stderr
    assert "Claimed the full backend pass" in commit.stdout + commit.stderr
    assert not hook_output.exists()

    linked_spec.write_text('const greeting = "changed through link";\n')
    fixture = browser / "shared-fixture.json"
    fixture.write_text("{}\n")
    git(root, env, "add", "--", str(linked_spec))
    result = run_pre_commit(root, claim_env, "--command", "backend-evidence")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "tests/linked-resource.txt" in result.stdout + result.stderr
    assert not hook_output.exists()
    process, report = run_backend_cli(root, env, tmp_path / "preview", "--gate", "pytest", "--plan",
                                      "--reuse-from", str(original))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = report["gates"]
    for module in backend["modules"]:
        assert module["action"] == "run"
        [source] = module["sources"]
        assert set(source["reasons"]) == {
            "changed: tests/linked-resource.txt", "added: web/e2e/shared-fixture.json",
        }


def test_backend_cannot_certify_browser_specs_registered_as_plugins(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    browser = root / "web/e2e"
    browser.mkdir()
    (browser / "plugin.spec.ts").write_text("const browserOnly = true;\n")
    (root / "tests/conftest.py").write_text("""
from pathlib import Path
from types import ModuleType

def pytest_configure(config):
    plugin = ModuleType("browser_plugin")
    plugin.__file__ = str(Path("web/e2e/plugin.spec.ts").resolve())
    config.pluginmanager.register(plugin)
""")
    process, report = run_backend_cli(root, env, tmp_path / "preview", "--gate", "pytest", "--plan")
    assert process.returncode == 1, process.stdout + process.stderr
    [backend] = report["gates"]
    assert backend["evidence_error"] == "Browser specs may not supply pytest plugins: web/e2e/plugin.spec.ts"


def test_backend_reuses_evidence_in_a_git_ignored_checkout_directory(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    git(root, env, "add", "--", "tests")
    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, timeout=15)

    original = root / "tests/.agents/original"
    process, report = run_backend_cli(root, env, original, "--gate", "pytest")
    assert process.returncode == 0 and report["inputs_changed"] is False, process.stdout + process.stderr

    combined = root / "tests/.agents/combined"
    process, report = run_backend_cli(root, env, combined, "--gate", "pytest", "--reuse-from", str(original))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = report["gates"]
    assert len(backend["modules"]) == 6
    assert all(module["action"] == "reuse" for module in backend["modules"]), backend["modules"]
    assert backend["remaining"] == []

    hook_output = tmp_path / "must not execute"
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    claim_env = {
        **env,
        "LEFTHOOK_EXCLUDE": ",".join(["pytest", *(name for name in commands if name != "backend-evidence")]),
        "OCTOPUS_PYTEST_CLAIM": str(combined),
        "OCTOPUS_PYTEST_OUTPUT": str(hook_output),
    }
    commit = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--no-gpg-sign", "-m", "Claim"],
        cwd=root, env=claim_env, text=True, capture_output=True, timeout=30,
    )
    assert commit.returncode == 0, commit.stdout + commit.stderr
    assert "Claimed the full backend pass" in commit.stdout + commit.stderr
    assert not hook_output.exists()

    (original / "actual-input.json").write_text("{}")
    process, report = run_backend_cli(root, env, tmp_path / "preview", "--gate", "pytest", "--plan",
                                      "--reuse-from", str(original), "--reuse-from", str(combined))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = report["gates"]
    assert len(backend["modules"]) == 6
    for module in backend["modules"]:
        assert module["action"] == "run"
        assert any("added: tests/.agents/original/actual-input.json" in source["reasons"]
                   for source in module["sources"])


@pytest.mark.parametrize("dependency", ["lefthook", "installed-frontend-generator"])
def test_backend_invalidates_evidence_when_a_runtime_tool_changes(pytest_checkout, tmp_path, dependency):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    if dependency == "lefthook":
        env["HOME"] = str(tmp_path / "home")
        tool = tmp_path / "bin/lefthook"
        env["PATH"] = f"{tool.parent}:{env['PATH']}"
        invocation = "['lefthook', '--version']"
    else:
        tool = root / "web/node_modules/.bin/openapi-typescript"
        invocation = f"[{str(tool)!r}]"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\nprintf 'initial\\n'\n")
    tool.chmod(0o755)
    (root / "tests/test_gate.py").write_text(f"""
import subprocess

def test_runtime_tool():
    assert subprocess.check_output({invocation}, text=True).strip() == 'initial'
""")
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "core")
    assert process.returncode == 0, process.stdout + process.stderr
    tool.write_text("#!/bin/sh\nprintf 'changed\\n'\n")

    process, report = run_backend_cli(root, env, tmp_path / "preview", "--scope", "core", "--plan",
                                      "--reuse-from", str(original))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = report["gates"]
    [core] = backend["modules"]
    assert core["action"] == "run"


@pytest.mark.parametrize("ignored", [False, True], ids=["test-plugin", "ignored-plugin"])
def test_backend_invalidates_a_collected_autouse_plugin_in_another_module(pytest_checkout, tmp_path, ignored):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "__init__.py").touch()
    if ignored:
        source = root / ".scratch/hidden_setup.py"
        source.parent.mkdir()
        registration = (
            f"import sys\nsys.path.insert(0, {str(source.parent)!r})\n"
            "pytest_plugins = ['hidden_setup']\n"
        )
    else:
        source = tests / "test_wiki_fixtures.py"
        registration = "pytest_plugins = ['tests.test_wiki_fixtures']\n"
    (tests / "conftest.py").write_text(registration)
    setup = "import pytest\n\n@pytest.fixture(autouse=True)\ndef install():\n    assert {passes}\n"
    source.write_text(setup.format(passes=True))
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "native-codex")
    assert process.returncode == 0, process.stdout + process.stderr
    source.write_text(setup.format(passes=False))

    process, report = run_backend_cli(root, env, tmp_path / "rerun", "--scope", "native-codex",
                                      "--reuse-from", str(original))
    assert process.returncode == 1, process.stdout + process.stderr
    [backend] = report["gates"]
    [codex] = backend["modules"]
    assert codex["action"] == "run" and codex["status"] == "failed"
    assert str(source.relative_to(root)) in " ".join(codex["sources"][0]["reasons"])
    assert codex["returncode"] == 1 and Path(codex["record"]).is_file()
    [failure] = json.loads(Path(codex["execution_context"]).read_text())["failures"]
    assert failure["phase"] == "setup" and root / failure["location"]["file"] == source


def test_backend_reruns_changed_ignored_collected_test(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    source = tests / "test-results/test_wiki_extra.py"
    source.parent.mkdir()
    source.write_text("def test_extra(): assert True\n")
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "wiki")
    assert process.returncode == 0, process.stdout + process.stderr
    source.write_text("def test_extra(): assert False\n")

    process, report = run_backend_cli(root, env, tmp_path / "rerun", "--scope", "wiki", "--reuse-from", str(original))
    assert process.returncode == 1, process.stdout + process.stderr
    [backend] = report["gates"]
    [wiki] = backend["modules"]
    assert wiki["action"] == "run" and wiki["status"] == "failed"
    assert "changed: tests/test-results/test_wiki_extra.py" in wiki["sources"][0]["reasons"]


@pytest.mark.parametrize("phase", ["collection", "worker", "worker-sessionfinish"])
def test_backend_reruns_with_an_unverifiable_external_plugin(pytest_checkout, tmp_path, phase):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    external = tmp_path / "external pytest plugins"
    external.mkdir()
    plugin = external / "external_setup.py"
    setup = "import pytest\n\n@pytest.fixture(autouse=True)\ndef install():\n    assert {passes}\n"
    late = phase == "worker-sessionfinish"
    cleanup = tmp_path / "worker-cleanup"
    if late:
        setup = (
            f"from pathlib import Path\n\ndef pytest_unconfigure(config):\n"
            f"    Path({str(cleanup)!r}).write_text(str({{passes}}))\n"
        )
    plugin.write_text(setup.format(passes=True))
    config = root / "pyproject.toml"
    config.write_text(config.read_text().replace('testpaths = ["tests"]', f'testpaths = ["tests"]\npythonpath = [{json.dumps(str(external))}]'))
    registration = "pytest_plugins = ['external_setup']\n"
    if phase != "collection":
        (root / "tests/test_codex_peer.py").write_text("def test_peer(): pass\n")
        registration = """
def pytest_sessionstart(session):
    if hasattr(session.config, 'workerinput'):
        session.config.pluginmanager.import_plugin('external_setup')
"""
    if late:
        registration = """
import pytest

@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session):
    result = yield
    if hasattr(session.config, 'workerinput'):
        session.config.pluginmanager.import_plugin('external_setup')
    return result
"""
    (root / "tests/conftest.py").write_text(registration)
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "native-codex")
    assert process.returncode == 0, process.stdout + process.stderr
    if late:
        assert cleanup.read_text() == "True"

    plugin.write_text(setup.format(passes=False))
    process, report = run_backend_cli(root, env, tmp_path / "rerun", "--scope", "native-codex", "--reuse-from", str(original))
    assert process.returncode == (0 if late else 1), process.stdout + process.stderr
    [backend] = report["gates"]
    [codex] = backend["modules"]
    assert codex["action"] == "run"
    assert codex["status"] == ("passed" if late else "failed")
    assert str(plugin) in " ".join(codex["sources"][0]["reasons"])
    if late:
        assert cleanup.read_text() == "False"


@pytest.mark.parametrize("variable", ["GIT_CONFIG_GLOBAL", "GIT_TEMPLATE_DIR"])
def test_backend_git_subprocesses_use_the_pinned_configuration(pytest_checkout, tmp_path, variable):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("""
import subprocess

def test_local_commit(tmp_path):
    subprocess.run(['git', 'init', '-q'], cwd=tmp_path, check=True)
    assert (tmp_path / '.git/hooks').is_dir()
    assert (tmp_path / '.git/info/exclude').is_file()
    subprocess.run(['git', '-c', 'user.email=git@example.invalid', '-c', 'user.name=Test',
                    'commit', '-qm', 'Baseline', '--allow-empty'], cwd=tmp_path, check=True)
""")
    if variable == "GIT_CONFIG_GLOBAL":
        setting = tmp_path / "global.gitconfig"
        good, bad = ("[commit]\n    gpgSign = false\n", "[commit]\n    gpgSign = true\n")
        env[variable] = str(setting)
    else:
        template = tmp_path / "template"
        exclude = template / "info/exclude"
        exclude.parent.mkdir(parents=True)
        exclude.touch()
        setting = template / "hooks/pre-commit"
        setting.parent.mkdir()
        setting.touch(mode=0o755)
        good, bad = ("#!/bin/sh\nexit 0\n", "#!/bin/sh\nexit 1\n")
        env[variable] = str(template)
    setting.write_text(good)
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "core")
    assert process.returncode == 0, process.stdout + process.stderr

    setting.write_text(bad)
    process, _ = run_backend_cli(root, env, tmp_path / "direct", "--scope", "core")
    assert process.returncode == 0, process.stdout + process.stderr
    process, report = run_backend_cli(root, env, tmp_path / "reuse", "--scope", "core", "--reuse-from", str(original))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = report["gates"]
    [core] = backend["modules"]
    assert core["action"] == "reuse" and core["status"] == "passed"


@pytest.mark.parametrize("setting", ["dotenv", "case-insensitive"])
def test_backend_reruns_when_effective_settings_change(pytest_checkout, tmp_path, setting):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "server").mkdir()
    (root / "server/__init__.py").touch()
    shutil.copy2(PROJECT / "server/config.py", root / "server/config.py")
    (root / "tests/test_gate.py").write_text(
        "from server.config import settings\n\n"
        "def test_backend(): assert settings.default_backend == 'claude-code'\n",
    )
    env = {name: value for name, value in env.items() if name.upper() != "OCTOPUS_DEFAULT_BACKEND"}
    env.update(HOME=str(tmp_path), OCTOPUS_ENV_FILE="~/.test-settings")
    dotenv = tmp_path / ".test-settings"
    if setting == "dotenv":
        dotenv.write_text("OCTOPUS_DEFAULT_BACKEND=claude-code\n")
    else:
        env["octopus_default_backend"] = "claude-code"
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "core")
    assert process.returncode == 0, process.stdout + process.stderr
    if setting == "dotenv":
        dotenv.write_text("OCTOPUS_DEFAULT_BACKEND=codex\n")
    else:
        env["octopus_default_backend"] = "codex"

    process, report = run_backend_cli(root, env, tmp_path / "rerun", "--scope", "core", "--reuse-from", str(original))
    assert process.returncode == 1, process.stdout + process.stderr
    [backend] = report["gates"]
    [core] = backend["modules"]
    assert core["action"] == "run" and core["status"] == "failed"


def test_backend_reruns_when_loopback_proxy_bypass_changes(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("""
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import httpx

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

def test_loopback_request():
    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            assert httpx.get(f'http://127.0.0.1:{server.server_port}', timeout=2).status_code == 200
        finally:
            server.shutdown()
            thread.join()
""")
    env = {name: value for name, value in env.items() if not name.lower().endswith("_proxy")}
    env.update(http_proxy="http://127.0.0.1:0", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "core")
    assert process.returncode == 0, process.stdout + process.stderr
    env.update(NO_PROXY="", no_proxy="")

    process, report = run_backend_cli(root, env, tmp_path / "rerun", "--scope", "core", "--reuse-from", str(original))
    assert process.returncode == 1, process.stdout + process.stderr
    [backend] = report["gates"]
    [core] = backend["modules"]
    assert core["action"] == "run" and core["status"] == "failed"


def test_backend_subprocess_cannot_import_a_missing_candidate_module_from_elsewhere(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    package = root / "server"
    package.mkdir()
    previous = tmp_path / "previous package"
    previous.mkdir()
    (previous / "mode.py").write_text("MODE = 'old'\n")
    (package / "__init__.py").write_text(f"__path__.append({str(previous)!r})\n")
    (tests / "test_gate.py").write_text("""
import subprocess
import sys

def test_no_import_from_previous_checkout():
    result = subprocess.run([sys.executable, '-c', 'import server.mode'], capture_output=True, text=True)
    assert result.returncode != 0
    assert "No module named 'server.mode'" in result.stderr
""")
    process, _ = run_backend_cli(root, env, tmp_path / "evidence", "--scope", "core")
    assert process.returncode == 0, process.stdout + process.stderr


def codec_source(root, contents):
    package = root / "server/harness"
    package.mkdir(parents=True)
    for directory in (package.parent, package):
        (directory / "__init__.py").touch()
    source = package / "_agy_acp_codec.py"
    source.write_text(contents)
    return source


def test_backend_expands_an_agy_module_initialization_change(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    source = codec_source(root, "def limit(): return 100\n")
    (tests / "conftest.py").write_text("""
import pytest

@pytest.fixture(autouse=True)
def install():
    import server.harness._agy_acp_codec
""")
    original = tmp_path / "original"
    process, _ = run_backend_cli(root, env, original, "--scope", "native-codex")
    assert process.returncode == 0, process.stdout + process.stderr
    source.write_text("def limit(): return 100\nraise RuntimeError('failure during shared installation')\n")

    process, report = run_backend_cli(root, env, tmp_path / "preview", "--scope", "native-codex", "--plan",
                                      "--reuse-from", str(original))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = report["gates"]
    [codex] = backend["modules"]
    assert codex["action"] == "run"


def test_backend_reruns_agy_and_core_consumers_with_fresh_bytecode(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    source = codec_source(root, "def limit(): return 100\n")
    (tests / "test_antigravity_probe.py").write_text(
        "from server.harness._agy_acp_codec import limit\n\ndef test_limit(): assert limit() == 200\n",
    )
    (tests / "test_acp_extra.py").write_text("def test_agy_peer(): pass\n")
    (tests / "test_gate.py").write_text("""
import subprocess
import sys
from pathlib import Path

def test_core_consumer_agrees_with_source():
    value = subprocess.check_output(
        [sys.executable, '-c', 'from server.harness._agy_acp_codec import limit; print(limit())'],
        text=True,
    ).strip()
    assert value == Path('server/harness/_agy_acp_codec.py').read_text().split()[-1]
""")
    # A timestamp-based file in the ordinary cache would continue to load 100.
    interpreter = root / ".venv/bin/python"
    clean_env = {key: val for key, val in env.items() if key != "PYTHONPYCACHEPREFIX"}
    subprocess.run([interpreter, "-m", "py_compile", source], cwd=root, env=clean_env, check=True, timeout=10)
    assert list(source.parent.glob("__pycache__/_agy_acp_codec.*.pyc"))
    previous = tmp_path / "original"
    process, original = run_backend_cli(root, env, previous, "--gate", "pytest")
    assert process.returncode == 1, process.stdout + process.stderr
    [backend] = original["gates"]
    assert [module["id"] for module in backend["modules"] if module["status"] == "failed"] == ["native-agy"]
    assert all(Path(module["record"]).is_file() for module in backend["modules"])
    stat = source.stat()
    source.write_text("def limit(): return 200\n")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    output = tmp_path / "rerun"
    process, report = run_backend_cli(root, env, output, "--gate", "pytest", "--reuse-from", str(previous))

    assert process.returncode == 0, process.stdout + process.stderr
    assert report["success"] is True
    [backend] = report["gates"]
    assert not backend["remaining"]
    assert set(backend["quick_checks"]) == {"mypy", "python-syntax"}
    assert {module["id"] for module in backend["modules"] if module["action"] == "run"} == {"native-agy", "core"}
    assert {path.name for path in output.glob("pytest-*-result.json")} == {
        "pytest-native-agy-result.json", "pytest-core-result.json",
    }


@pytest.mark.parametrize("private_change", [False, True], ids=["all-reusable", "with-reruns"])
def test_backend_type_failure_blocks_cross_candidate_pass(pytest_checkout, tmp_path, private_change):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    good = "def limit() -> int:\n    return 100\n"
    bad = good.replace("100", "'invalid'")
    codec = codec_source(root, good if private_change else bad)
    previous = tmp_path / "original"
    process, original = run_backend_cli(root, env, previous, "--gate", "pytest")
    assert process.returncode == 0, process.stdout + process.stderr
    assert original["success"] is True
    if private_change:
        codec.write_text(bad)
    else:
        # Pin the same runtime bytes in a different Git candidate.
        commit_fixture(root, env)

    output = tmp_path / "types-fail"
    process, report = run_backend_cli(root, env, output, "--gate", "mypy", "--gate", "pytest",
                                      "--reuse-from", str(previous))

    assert process.returncode == 1 and report["success"] is False
    types, backend = report["gates"]
    assert types["returncode"] == 1
    assert backend["quick_checks"]["mypy"] == types
    assert "lacks passing mypy evidence" in backend["evidence_error"]
    reruns = [module for module in backend["modules"] if module["action"] == "run"]
    expected = {"native-agy", "core"} if private_change else set()
    assert {module["id"] for module in reruns} == expected
    assert all(module["status"] == "passed" for module in reruns)
    assert {record.name for record in output.glob("pytest-*-result.json")} == {
        f"pytest-{scope}-result.json" for scope in expected
    }


def test_backend_plan_accounts_for_shared_and_unknown_inputs(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "__init__.py").touch()
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    wiki = tests / "test_wiki_probe.py"
    wiki.write_text("VALUE = 1\ndef test_domain(): pass\n")
    (tests / "test_codex_probe.py").write_text(
        "from tests.test_wiki_probe import VALUE\n\ndef test_domain(): assert VALUE > 0\n",
    )
    conftest = tests / "conftest.py"
    original_fixture = "import pytest\n\n@pytest.fixture(autouse=True)\ndef install():\n    yield\n"
    conftest.write_text(original_fixture)
    ignored = root / ".agents/fixture"
    ignored.parent.mkdir()
    ignored.write_text("initial")
    (tests / "runtime-data").symlink_to(ignored)
    unknown = root / "runtime-assets/provider.json"
    unknown.parent.mkdir()
    unknown.write_text("{}")
    previous = tmp_path / "original"
    process, _ = run_backend_cli(root, env, previous, "--gate", "pytest")
    assert process.returncode == 0, process.stdout + process.stderr

    def preview(name, expected):
        process, report = run_backend_cli(root, env, tmp_path / name, "--plan", "--reuse-from", str(previous))
        assert process.returncode == 0, process.stdout + process.stderr
        [backend] = report["gates"]
        modules = backend["modules"]
        assert {module["id"] for module in modules if module["action"] == "run"} == expected
        assert all(module["sources"][0]["reasons"] for module in modules if module["action"] == "run")
        return modules

    everyone = {"wiki", "native-agy", "native-codex", "native-claude", "extensions", "core"}
    wiki.write_text("VALUE = 2\ndef test_domain(): pass\n")
    preview("cross-test-consumer", {"wiki", "native-codex"})
    wiki.write_text("VALUE = 1\ndef test_domain(): pass\n")

    conftest.write_text(original_fixture.replace("    yield", "    value = 1\n    yield\n    assert value"))
    modules = preview("shared-fixture", everyone)
    assert all(module["sources"][0]["reasons"] == ["changed: tests/conftest.py"] for module in modules)
    conftest.write_text(original_fixture)
    conftest.rename(root / "relocated.py")
    modules = preview("shared-move", everyone)
    assert all(set(module["sources"][0]["reasons"]) == {
        "installed checkout pytest plugins changed",
        "added: relocated.py (unmapped input; all modules affected)",
        "deleted: tests/conftest.py",
    } for module in modules)
    (root / "relocated.py").rename(conftest)

    unknown.write_text('{"changed": true}')
    (unknown.parent / "second.json").touch()
    modules = preview("unknown-production-inputs", everyone)
    assert any("unmapped input" in reason for reason in modules[0]["sources"][0]["reasons"])
    unknown.write_text("{}")
    (unknown.parent / "second.json").unlink()

    ignored.write_text("changed")
    modules = preview("ignored-link-target", everyone)
    assert all(module["sources"][0]["reasons"] == ["changed: tests/runtime-data"] for module in modules)
    ignored.write_text("initial")

    with (root / "scripts/pytest_diagnostics.py").open("a") as launcher:
        launcher.write("\n# New authenticator revision.\n")
    modules = preview("authenticator-change", everyone)
    assert all("Backend authenticator changed" in module["sources"][0]["reasons"][0] for module in modules)


def test_backend_plan_keeps_applicable_parallel_failures_in_both_source_orders(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    tests = root / "tests"
    seed_backend_modules(tests)
    next_outcome = tmp_path / "fail in parallel"
    (tests / "test_knowledge_probe.py").write_text(f"""
import os
from pathlib import Path

def test_parallel_outcome():
    assert 'PYTEST_XDIST_WORKER' not in os.environ or not Path({str(next_outcome)!r}).exists()
""")
    passed = tmp_path / "passed"
    failed = tmp_path / "failed"
    process, _ = run_backend_cli(root, env, passed, "--scope", "wiki")
    assert process.returncode == 0, process.stdout + process.stderr
    reused = tmp_path / "reused"
    process, report = run_backend_cli(root, env, reused, "--scope", "wiki", "--reuse-from", str(passed))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = report["gates"]
    [wiki] = backend["modules"]
    assert wiki["action"] == "reuse" and not (reused / "pytest-wiki-result.json").exists()
    next_outcome.touch()
    process, _ = run_backend_cli(root, env, failed, "--scope", "wiki")
    assert process.returncode == 1 and (failed / "pytest-wiki-result.json").is_file()
    focused = tmp_path / "focused"
    process, _ = run_backend_cli(root, env, focused, "--pytest-target", "tests/test_knowledge_probe.py")
    assert process.returncode == 0, process.stdout + process.stderr

    for index, sources in enumerate(((passed, failed), (failed, passed))):
        arguments = [option for directory in (*sources, focused) for option in ("--reuse-from", str(directory))]
        process, report = run_backend_cli(root, env, tmp_path / f"plan-{index}", "--scope", "wiki", "--plan", *arguments)
        assert process.returncode == 0, process.stdout + process.stderr
        [backend] = report["gates"]
        [wiki] = backend["modules"]
        assert wiki["action"] == "run"
        assert {source["status"] for source in wiki["sources"]} == {"applicable", "failed", "invalid"}


@pytest.mark.parametrize("mutation", ["later-gate", "final-scan", "in-place-junit"])
def test_backend_rejects_source_changes_before_publication(pytest_checkout, tmp_path, mutation):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    outcome = tmp_path / "fail-codex"
    (tests / "test_codex_probe.py").write_text(
        f"from pathlib import Path\n\ndef test_codex(): assert not Path({str(outcome)!r}).exists()\n",
    )
    failed = tmp_path / "failed"
    record = failed / "pytest-native-codex-result.json"
    log = failed / "pytest-native-codex.log"
    held_record, held_log = tmp_path / "held-record.json", tmp_path / "held.log"
    publish = "" if mutation != "later-gate" else f"""
import {{ renameSync }} from "node:fs";
renameSync({json.dumps(str(held_log))}, {json.dumps(str(log))});
renameSync({json.dumps(str(held_record))}, {json.dumps(str(record))});
"""
    (root / "web/package.json").write_text('{"name":"test-fixture","scripts":{"test":"bun fixture.js"}}')
    (root / "web/fixture.js").write_text(f"""
{publish}
const report = process.argv.find((arg) => arg.startsWith("--outputFile=")).slice("--outputFile=".length);
await Bun.write(report, JSON.stringify({{
    numTotalTests: 1, numPassedTests: 1, numFailedTests: 0, numPendingTests: 0, numTodoTests: 0,
}}));
""")
    passed = tmp_path / "passed"
    process, _ = run_backend_cli(root, env, passed, "--gate", "pytest")
    assert process.returncode == 0, process.stdout + process.stderr
    outcome.touch()
    process, _ = run_backend_cli(root, env, failed, "--scope", "native-codex")
    assert process.returncode == 1 and record.is_file(), process.stdout + process.stderr
    record.rename(held_record)
    log.rename(held_log)

    output = tmp_path / "aggregate"
    args = ("--gate", "pytest", "--gate", "vitest", "--reuse-from", str(passed), "--reuse-from", str(failed))
    junit = passed / "pytest-native-codex.xml"
    if mutation != "later-gate":
        change = f"""
        os.replace({str(held_log)!r}, {str(log)!r})
        os.replace({str(held_record)!r}, {str(record)!r})
""" if mutation == "final-scan" else f"""
        artifact = Path({str(junit)!r})
        before_directory = artifact.parent.stat()
        inode = artifact.stat().st_ino
        artifact.write_text('<testsuites/>')
        assert artifact.stat().st_ino == inode
        assert artifact.parent.stat().st_ctime_ns == before_directory.st_ctime_ns
"""
        restore_during_scan = f"""
import os
import sys
from pathlib import Path
from scripts import check_runner
from scripts.backend_reuse import SourcePlan

read = SourcePlan.read_module
def restore(source, scope):
    if scope == 'native-claude' and Path({str(output / 'vitest.json')!r}).is_file():
        SourcePlan.read_module = read
{change}
    return read(source, scope)

SourcePlan.read_module = restore
sys.exit(check_runner.main())
"""
        process, report = run_backend_cli(root, env, output, *args, instrument=restore_during_scan)
    else:
        process, report = run_backend_cli(root, env, output, *args)
    assert process.returncode == 1 and report["success"] is False, process.stdout + process.stderr
    backend, frontend = report["gates"]
    assert frontend["status"] == "passed"
    codex = next(module for module in backend["modules"] if module["id"] == "native-codex")
    assert codex["status"] == "failed" and "native-codex" in backend["remaining"]
    if mutation == "in-place-junit":
        assert str(junit) in backend["evidence_error"]
    elif mutation == "final-scan":
        assert record.is_file()
        assert str(failed) in backend["evidence_error"]
    else:
        assert record.is_file()
        assert codex["sources"][1]["status"] == "failed" and str(record) in backend["evidence_error"]


@pytest.mark.parametrize("lost", [
    "original-module-junit", "current-type-check", "during-scan-mypy", "during-scan-collection", "during-scan-module",
])
def test_backend_rechecks_source_and_quick_evidence_at_publication(pytest_checkout, tmp_path, lost):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
    codec = codec_source(root, "def limit() -> int: return 100\n")
    original, output = tmp_path / "original", tmp_path / "rerun"
    artifact = {
        "original-module-junit": original / "pytest-wiki.xml",
        "current-type-check": output / "mypy.log",
        "during-scan-mypy": output / "mypy.log",
        "during-scan-collection": output / "pytest-collection-execution.json",
        "during-scan-module": output / "pytest-native-agy.xml",
    }[lost]
    during_scan = lost.startswith("during-scan-")
    unlink = "" if during_scan else f"unlinkSync({json.dumps(str(artifact))});"
    (root / "web/package.json").write_text('{"name":"test-fixture","scripts":{"test":"bun fixture.js"}}')
    (root / "web/fixture.js").write_text(f"""
import {{ unlinkSync }} from "node:fs";
{unlink}
const report = process.argv.find((arg) => arg.startsWith("--outputFile=")).slice("--outputFile=".length);
await Bun.write(report, JSON.stringify({{
    numTotalTests: 1, numPassedTests: 1, numFailedTests: 0, numPendingTests: 0, numTodoTests: 0,
}}));
""")
    process, _ = run_backend_cli(root, env, original, "--gate", "pytest")
    assert process.returncode == 0, process.stdout + process.stderr
    commit_fixture(root, env)
    if lost == "during-scan-module":
        codec.write_text("def limit() -> int: return 200\n")

    instrument = None
    if during_scan:
        instrument = f"""
import sys
from pathlib import Path
from scripts import check_runner
from scripts.backend_reuse import SourcePlan

read = SourcePlan.read_module
def remove_current_artifact(source, scope):
    if scope == 'native-claude' and Path({str(output / 'vitest.json')!r}).is_file():
        SourcePlan.read_module = read
        Path({str(artifact)!r}).unlink()
    return read(source, scope)

SourcePlan.read_module = remove_current_artifact
sys.exit(check_runner.main())
"""
    process, report = run_backend_cli(root, env, output, "--gate", "mypy", "--gate", "pytest", "--gate", "vitest",
                                      "--reuse-from", str(original), instrument=instrument)

    assert process.returncode == 1 and report["success"] is False
    types, backend, frontend = report["gates"]
    assert types["returncode"] == 0 and frontend["status"] == "passed"
    assert backend["status"] == "failed" and str(artifact) in backend["evidence_error"]
    reruns = {"native-agy", "core"} if lost == "during-scan-module" else set()
    assert {module["id"] for module in backend["modules"] if module["action"] == "run"} == reruns
    assert {record.name for record in output.glob("pytest-*-result.json")} == {
        f"pytest-{scope}-result.json" for scope in reruns
    }
    if lost == "during-scan-module":
        assert backend["remaining"] == ["native-agy"]


@pytest.mark.parametrize("damage_local_report", [False, True], ids=["active-source", "active-source-and-lost-junit"])
def test_backend_cannot_sign_reuse_while_an_explicit_source_can_publish(pytest_checkout, tmp_path, damage_local_report):
    root, env = pytest_checkout
    seed_backend_modules(root / "tests")
    original, output = tmp_path / "original", tmp_path / "aggregate"
    junit = output / "pytest-native-agy.xml"
    source_args = ("--scope", "native-codex")
    aggregate_args = source_args
    if damage_local_report:
        (root / "tests/test_gate.py").write_text("def test_core(): pass\n")
        codec = codec_source(root, "def limit() -> int: return 100\n")
        (root / "web/package.json").write_text('{"name":"test-fixture","scripts":{"test":"bun fixture.js"}}')
        (root / "web/fixture.js").write_text(f"""
import {{ unlinkSync }} from "node:fs";
unlinkSync({json.dumps(str(junit))});
const report = process.argv.find((arg) => arg.startsWith("--outputFile=")).slice("--outputFile=".length);
await Bun.write(report, JSON.stringify({{
    numTotalTests: 1, numPassedTests: 1, numFailedTests: 0, numPendingTests: 0, numTodoTests: 0,
}}));
""")
        source_args = ("--gate", "pytest")
        aggregate_args = (*source_args, "--gate", "vitest")
    process, _ = run_backend_cli(root, env, original, *source_args)
    assert process.returncode == 0, process.stdout + process.stderr
    if damage_local_report:
        codec.write_text("def limit() -> int: return 200\n")

    active, release = tmp_path / "active-source", tmp_path / "release-writer"
    pause_before_modules = f"""
import sys
import time
from pathlib import Path
from scripts import check_runner

save = check_runner.atomic_json
def pause(path, value, **options):
    save(path, value, **options)
    if path.name == 'pytest-plan.json':
        deadline = time.monotonic() + 40
        while not Path({str(release)!r}).exists():
            if time.monotonic() >= deadline:
                raise ValueError('test did not release the source writer')
            time.sleep(0.02)

check_runner.atomic_json = pause
sys.exit(check_runner.main())
"""
    with subprocess.Popen(
        ["bash", "-c", '. ./scripts/toolchain-env.sh && export PYTHONUNBUFFERED=1 && exec "$@"',
         "pause-source", str(root / ".venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null",
         "-c", pause_before_modules, "--scope", "native-codex", "--output", str(active)],
        cwd=root, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as writer:
        try:
            plan = active / "pytest-plan.json"
            deadline = time.monotonic() + 15
            while not plan.exists() and writer.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert plan.is_file() and writer.poll() is None
            process, report = run_backend_cli(root, env, output, *aggregate_args,
                                              "--reuse-from", str(original), "--reuse-from", str(active))
        finally:
            release.touch()
            stdout, stderr = writer.communicate(timeout=35)
        assert writer.returncode == 0 and (active / "pytest-native-codex-result.json").is_file(), stdout + stderr
    assert process.returncode == 1 and not report["success"], process.stdout + process.stderr
    backend, *later = report["gates"]
    assert str(active) in backend["evidence_error"]
    if damage_local_report:
        [frontend] = later
        assert frontend["status"] == "passed" and str(junit) in backend["evidence_error"]
        modules = {module["id"]: module for module in backend["modules"]}
        agy, core = modules["native-agy"], modules["core"]
        assert agy["action"] == "run" and agy["status"] == "failed" and str(junit) in agy["evidence_error"]
        assert core["action"] == "run" and core["status"] == "passed" and Path(core["record"]).is_file()
        assert set(backend["remaining"]) == set(modules) - {"core"}
    else:
        assert not later and backend["remaining"] == ["native-codex"]


@pytest.mark.parametrize(("filename", "message"), [
    ("test_connector_probe.py", "Required pytest modules have no matching tests: extensions"),
    ("test_acp_wiki_overlap.py", "Multiple pytest modules own tests/test_acp_wiki_overlap.py"),
])
def test_backend_refuses_an_invalid_domain_plan(pytest_checkout, tmp_path, filename, message):
    root, env = pytest_checkout
    tests = root / "tests"
    seed_backend_modules(tests)
    output = tmp_path / "invalid plan evidence"
    if filename == "test_connector_probe.py":
        (tests / filename).unlink()
    else:
        (tests / filename).write_text("def test_ambiguous(): pass\n")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=20)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert message in gate["evidence_error"]
    assert all(module["status"] == "not-run" for module in gate["modules"])


@pytest.mark.parametrize("mode", [
    "worker-crash", "worker-exit-7", "worker-exit-0", "worker-unconfigure", "worker-unconfigure-0",
    "serial-unconfigure", "missing-phases", "xml-contradiction", "xml-missing",
])
def test_backend_does_not_dispatch_after_infrastructure_failure(pytest_checkout, tmp_path, mode):
    root, env = pytest_checkout
    output = tmp_path / "full evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    if mode.startswith("worker-"):
        env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
        (tests / "test_wiki_neighbor.py").write_text("def test_neighbor(): pass\n")
    conftest, message = {
        "worker-crash": ("", "Pytest workers did not finish normally"),
        "worker-exit-7": ("""
import pytest

@pytest.hookimpl(wrapper=True)
def pytest_runtestloop(session):
    result = yield
    if getattr(session.config, "workerinput", {}).get("workerid") == "gw0":
        pytest.exit("worker ended abnormally after the phases closed", returncode=7)
    return result
""", "exited with unexpected status 7"),
        "worker-unconfigure": ("""
import os

def pytest_unconfigure(config):
    if getattr(config, "workerinput", {}).get("workerid") == "gw0":
        os._exit(7)
""", "process exited with status 7"),
        "serial-unconfigure": ("""
import os

def pytest_unconfigure(config):
    if not config.option.collectonly:
        os._exit(0)
""", "did not confirm controller cleanup"),
        "missing-phases": ("""
def pytest_runtest_protocol(item):
    return True
""", "Actual pytest results: missing"),
        "xml-contradiction": ("""
import pathlib
import pytest

@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session):
    result = yield
    if session.config.option.xmlpath:
        path = pathlib.Path(session.config.option.xmlpath)
        path.write_text(path.read_text().replace("pytest.xfail", "pytest.skip"))
    return result
""", "Native JUnit results disagree with pytest phases"),
        "xml-missing": ("""
import pathlib
import pytest

@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session):
    result = yield
    if session.config.option.xmlpath:
        pathlib.Path(session.config.option.xmlpath).unlink()
    return result
""", "pytest-wiki.xml"),
    }[{"worker-exit-0": "worker-exit-7", "worker-unconfigure-0": "worker-unconfigure"}.get(mode, mode)]
    if mode == "worker-exit-0":
        conftest = conftest.replace("returncode=7", "returncode=0")
        message = "exited with unexpected status 0"
    if mode == "worker-unconfigure-0":
        conftest = conftest.replace("os._exit(7)", "os._exit(0)")
        message = "did not confirm cleanup"
    if mode == "worker-crash":
        (tests / "test_wiki_probe.py").write_text("import os\ndef test_crash(): os._exit(7)\n")
    elif mode == "xml-contradiction":
        (tests / "test_wiki_probe.py").write_text("import pytest\n@pytest.mark.xfail\ndef test_xfail(): assert False\n")
    (tests / "conftest.py").write_text(conftest)

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    wiki, *remaining = gate["modules"]
    assert wiki["status"] == "failed" and message in wiki["evidence_error"], result.stdout + result.stderr
    assert all(module["status"] == "not-run" and module["reason"] for module in remaining)
    assert not list(output.glob("pytest-*-result.json"))


@pytest.mark.parametrize("damaged", [False, True], ids=["intact", "damaged"])
def test_backend_interruption_rechecks_independently_completed_modules(pytest_checkout, tmp_path, damaged):
    root, env = pytest_checkout
    output = tmp_path / "interrupted evidence"
    ready = tmp_path / "test-ready"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_antigravity_probe.py").write_text(f"""
import os
import time
from pathlib import Path

def test_waiting():
    if {damaged!r}:
        Path({str(output / 'pytest-wiki.xml')!r}).unlink()
    ready = Path({str(ready)!r})
    ready.with_suffix(".tmp").write_text(str(os.getpid()))
    ready.with_suffix(".tmp").replace(ready)
    time.sleep(60)
""")
    with subprocess.Popen(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                          cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            deadline = time.monotonic() + 20
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            pid = int(ready.read_text())
        finally:
            process.terminate()
        assert process.wait(timeout=15) == 128 + signal.SIGTERM

    assert not Path(f"/proc/{pid}").exists()
    evidence = json.loads((output / "results.json").read_text())
    [gate] = evidence["gates"]
    wiki, agy, *remaining = gate["modules"]
    assert evidence["state"] == "interrupted"
    assert evidence["exit_code"] == 128 + signal.SIGTERM
    assert json.loads(Path(wiki["record"]).read_text())["state"] == "complete"
    if damaged:
        assert wiki["status"] == "failed" and "pytest-wiki.xml" in wiki["evidence_error"]
    else:
        assert wiki["status"] == "passed"
    assert agy["status"] == "interrupted" and not (output / "pytest-native-agy-result.json").exists()
    assert all(module["status"] == "not-run" and module["reason"] for module in remaining)


@pytest.mark.parametrize("entry", ["collection", "serial", "worker"])
def test_backend_requires_pytest_main_to_return_to_its_caller(pytest_checkout, tmp_path, entry):
    root, env = pytest_checkout
    output = tmp_path / "late exit evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    if entry == "worker":
        env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
        (tests / "test_wiki_neighbor.py").write_text("def test_neighbor(): pass\n")
    (tests / "conftest.py").write_text(f"""
import os
import pytest

@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    result = yield
    worker = getattr(config, "workerinput", {{}}).get("workerid")
    if config.option.collectonly:
        entry = "collection"
    else:
        entry = "worker" if worker == "gw0" else "serial" if worker is None else None
    if entry == {entry!r}:
        os._exit(0)
    return result
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    wiki, *remaining = gate["modules"]
    if entry == "collection":
        assert wiki["status"] == "not-run" and "Native full pytest collection" in gate["evidence_error"]
    else:
        message = "did not confirm cleanup" if entry == "worker" else "did not confirm controller cleanup"
        assert wiki["status"] == "failed" and message in wiki["evidence_error"]
    assert all(module["status"] == "not-run" for module in remaining)
    assert not list(output.glob("pytest-*-result.json"))


@pytest.mark.parametrize("entry", ["collection", "serial", "worker"])
def test_backend_rejects_sessionfinish_exit_after_reporting(pytest_checkout, tmp_path, entry):
    root, env = pytest_checkout
    output = tmp_path / "session finish evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    if entry == "worker":
        env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
        (tests / "test_wiki_neighbor.py").write_text("def test_neighbor(): pass\n")
    (tests / "conftest.py").write_text(f"""
import pytest

@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session):
    result = yield
    config = session.config
    worker = getattr(config, "workerinput", {{}}).get("workerid")
    if config.option.collectonly:
        entry = "collection"
    else:
        entry = "worker" if worker == "gw0" else "serial" if worker is None else None
    if entry == {entry!r}:
        pytest.exit("session cleanup interrupted after reporting", returncode=0)
    return result
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    wiki, *remaining = gate["modules"]
    if entry == "collection":
        assert gate["collection"]["returncode"] == 0
        assert wiki["status"] == "not-run" and "Native full pytest collection" in gate["evidence_error"]
    else:
        assert wiki["returncode"] == 0 and ET.parse(wiki["report"]).findall(".//testcase")
        message = "did not confirm cleanup" if entry == "worker" else "did not finish pytest_sessionfinish"
        assert wiki["status"] == "failed" and message in wiki["evidence_error"]
    execution = gate["collection"] if entry == "collection" else wiki
    diagnostics = json.loads(Path(execution["execution_context"]).read_text())
    assert diagnostics["pytest_main_completed"] is True
    if entry == "worker":
        assert diagnostics["session_finish_completed"] is True
        assert diagnostics["workers"]["gw0"]["cleanup_confirmed"] is False
    else:
        assert diagnostics["session_finish_completed"] is False
        assert any(failure["phase"] == "sessionfinish" and "session cleanup interrupted" in failure["error"]
                   for failure in diagnostics["failures"])
    assert all(module["status"] == "not-run" for module in remaining)
    assert not list(output.glob("pytest-*-result.json"))


def test_backend_worker_rejects_internal_error_converted_to_zero_exit(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "worker internal error evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    (tests / "test_wiki_neighbor.py").write_text("def test_neighbor(): pass\n")
    (tests / "conftest.py").write_text("""
import pytest

class LateFailure:
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtestloop(self):
        yield
        raise RuntimeError("worker failure after all results")

    @pytest.hookimpl(tryfirst=True)
    def pytest_internalerror(self):
        pytest.exit("worker internal error handler returned zero", returncode=0)

def pytest_sessionstart(session):
    config = session.config
    if getattr(config, "workerinput", {}).get("workerid") == "gw0":
        config.pluginmanager.register(LateFailure())
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    wiki, *remaining = gate["modules"]
    assert wiki["returncode"] == 0 and ET.parse(wiki["report"]).findall(".//testcase")
    assert wiki["status"] == "failed" and "did not confirm cleanup" in wiki["evidence_error"]
    assert all(module["status"] == "not-run" for module in remaining)
    assert not list(output.glob("pytest-*-result.json"))


def test_backend_interruption_during_record_sync_keeps_verified_publication(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "interrupted publication"
    seed_backend_modules(root / "tests")
    record = output / "pytest-wiki-result.json"
    interrupt_after_rename = f"""
import os
import signal
import sys
from pathlib import Path
from scripts import check_runner

sync = check_runner.sync_directory
def interrupt(path):
    if Path({str(record)!r}).is_file():
        check_runner.sync_directory = sync
        os.kill(os.getpid(), signal.SIGTERM)
    sync(path)

check_runner.sync_directory = interrupt
sys.exit(check_runner.main())
"""

    # Match check.sh's toolchain and interpreter so recovery can reuse the
    # original evidence under the same effective environment.
    result = subprocess.run(
        ["bash", "-c", '. ./scripts/toolchain-env.sh && export PYTHONUNBUFFERED=1 && exec "$@"',
         "interrupt-after-rename", str(root / ".venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null",
         "-c", interrupt_after_rename, "--gate", "pytest", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )

    assert result.returncode == 128 + signal.SIGTERM, result.stdout + result.stderr
    evidence = json.loads((output / "results.json").read_text())
    [gate] = evidence["gates"]
    wiki, *remaining = gate["modules"]
    assert evidence["state"] == "interrupted" and not evidence["evidence_errors"]
    assert wiki["status"] == "passed" and wiki["record"] == str(record) and wiki["record_sha256"]
    assert json.loads(record.read_text())["state"] == "complete"
    assert all(module["status"] == "not-run" and module["reason"] for module in remaining)

    # A killed parent need not have updated its summary after the record's
    # atomic rename. The independently complete module is still discoverable.
    (output / "results.json").unlink()
    reused = tmp_path / "reused"
    process, recovered = run_backend_cli(root, env, reused, "--scope", "wiki", "--reuse-from", str(output))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = recovered["gates"]
    [wiki] = backend["modules"]
    assert wiki["action"] == "reuse" and wiki["record"] == str(record)
    assert backend["cross_candidate_reuse"] is False
    assert not (reused / record.name).exists()

    process, preview = run_backend_cli(root, env, tmp_path / "preview", "--scope", "wiki", "--plan",
                                       "--reuse-from", str(reused))
    assert process.returncode == 0, process.stdout + process.stderr
    [backend] = preview["gates"]
    [wiki] = backend["modules"]
    assert wiki["action"] == "run" and wiki["sources"][0]["status"] == "missing"


def test_backend_distinguishes_junit_phase_errors_from_retirement_proof(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "cleanup evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_wiki_probe.py").write_text("""
import pytest

@pytest.fixture
def cleanup_fails():
    yield
    raise RuntimeError("test cleanup failed")

@pytest.fixture
def cleanup_skips():
    yield
    pytest.skip("teardown skipped")

@pytest.fixture
def setup_skips():
    pytest.skip("setup skipped")

def test_setup_skipped(cleanup_fails, setup_skips): pass
def test_call_failed(cleanup_fails): assert False
def test_call_passed(cleanup_skips): pass
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    wiki, *remaining = gate["modules"]
    assert wiki["junit_counts"] == {"total": 5, "passed_calls": 1, "failed": 1, "errors": 2, "skipped": 2}
    assert wiki["counts"] == {"total": 3, "passed": 0, "failed": 0, "errors": 2, "skipped": 1}
    assert wiki["retired"] is True and "resource retirement unconfirmed" in wiki["evidence_error"]
    assert all(module["status"] == "not-run" for module in remaining)
    assert not list(output.glob("pytest-*-result.json"))


def test_backend_stops_after_input_drift_with_the_same_collection(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "drift evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_antigravity_probe.py").write_text(f"""
from pathlib import Path

def test_drift():
    target = Path({str(tests / 'test_gate.py')!r})
    target.write_text(target.read_text() + "# changed after collection\\n")
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    evidence = json.loads((output / "results.json").read_text())
    [gate] = evidence["gates"]
    wiki, agy, *remaining = gate["modules"]
    assert evidence["inputs_changed"] is True
    assert Path(wiki["record"]).is_file()
    assert agy["returncode"] == 0 and "inputs changed during" in agy["evidence_error"]
    assert "record" not in agy and all(module["status"] == "not-run" for module in remaining)


@pytest.mark.parametrize("distributed", [False, True], ids=["serial", "parallel"])
def test_backend_xfail_cannot_certify_failed_cleanup(pytest_checkout, tmp_path, distributed):
    root, env = pytest_checkout
    output = tmp_path / "cleanup evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    if distributed:
        env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
        (tests / "test_wiki_neighbor.py").write_text("def test_neighbor(): pass\n")
    (tests / "test_wiki_probe.py").write_text("""
import pytest

@pytest.fixture
def broken_cleanup():
    yield
    raise RuntimeError("test cleanup failed")

@pytest.mark.xfail(reason="known test assertion")
def test_known_failure(broken_cleanup):
    assert False
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=20)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    wiki, *remaining = gate["modules"]
    assert wiki["returncode"] == 0 and wiki["junit_counts"]["skipped"] == 2
    assert "resource retirement unconfirmed" in wiki["evidence_error"]
    assert "record" not in wiki and all(module["status"] == "not-run" for module in remaining)


@pytest.mark.parametrize("action", ["delete", "replace"])
def test_backend_rechecks_completed_modules_before_continuing(pytest_checkout, tmp_path, action):
    root, env = pytest_checkout
    output = tmp_path / "changed evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    artifact = output / "pytest-wiki.xml"
    mutation = 'target.unlink()' if action == "delete" else 'target.write_text("<testsuites/>")'
    (tests / "test_antigravity_probe.py").write_text(f"""
from pathlib import Path

def test_changes_prior_report():
    target = Path({str(artifact)!r})
    {mutation}
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=20)

    assert result.returncode == 1, result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    wiki, agy, *remaining = gate["modules"]
    assert str(artifact) in wiki["evidence_error"]
    assert wiki["status"] == "failed" and agy["returncode"] == 0
    assert all(module["status"] == "not-run" for module in remaining)


def test_backend_artifacts_are_rechecked_at_batch_publication(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "batch evidence"
    tests = root / "tests"
    seed_backend_modules(tests)
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    (root / "web/package.json").write_text('{"name":"test-fixture","scripts":{"test":"bun fixture.js"}}')
    (root / "web/fixture.js").write_text(f"""
import {{ unlinkSync }} from "node:fs";

unlinkSync({json.dumps(str(output / 'pytest-wiki.xml'))});
const report = process.argv.find((arg) => arg.startsWith("--outputFile=")).slice("--outputFile=".length);
await Bun.write(report, JSON.stringify({{
    numTotalTests: 1, numPassedTests: 1, numFailedTests: 0, numPendingTests: 0, numTodoTests: 0,
}}));
""")

    result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--gate", "vitest", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 1, result.stdout + result.stderr
    evidence = json.loads((output / "results.json").read_text())
    backend, frontend = evidence["gates"]
    wiki, *remaining = backend["modules"]
    assert evidence["state"] == "complete" and not evidence["success"]
    assert frontend["status"] == "passed" and backend["status"] == "failed"
    assert wiki["status"] == "failed" and "pytest-wiki.xml" in wiki["evidence_error"]
    assert Path(wiki["record"]).is_file() and all(module["status"] == "passed" for module in remaining)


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


@pytest.mark.parametrize("release", [False, True], ids=["diagnostic", "release"])
def test_focused_pytest_reports_an_unwritable_execution_artifact(pytest_checkout, tmp_path, release):
    root, env = pytest_checkout
    output = tmp_path / "focused evidence"
    execution = output / "pytest-focused-execution.json"
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path

def pytest_sessionstart():
    Path({str(execution)!r}).mkdir()
""")
    command = ["./scripts/check.sh", "--pytest-target", "tests/test_gate.py::test_pass_only", "--output", str(output)]
    if release:
        command.append("--release")
    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=15)

    assert result.returncode == int(release), result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    assert gate["returncode"] == 0 and gate["counts"]["passed"] == 1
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
             "--observe-selection", "-m", "pytest", "-n", "2", "--dist=loadfile", "--max-worker-restart=0",
             f"--junitxml={junit}", "-q", "tests/test_gate.py", "tests/test_neighbor.py"],
            cwd=root, env=env, stdout=subprocess.PIPE,
            stderr=full if fault == "write-with-stderr" else subprocess.PIPE, text=True, timeout=15,
        )
    assert process.returncode == 1, process.stdout
    execution = json.loads(evidence.read_text())
    assert execution["exit_code"] == 1
    assert execution["pytest_main_completed"]
    assert len(execution["workers"]) == 2
    assert all(worker["cleanup_confirmed"] for worker in execution["workers"].values())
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

    git(root, env, "config", "core.hooksPath", ".git/hooks")
    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, timeout=15)
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    env["LEFTHOOK_EXCLUDE"] = ",".join(name for name in commands if name != "contracts")
    commit = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
              "commit", "--no-gpg-sign", "-m", "Import the new module"]
    result = subprocess.run(commit, cwd=root, env=env, text=True, capture_output=True, timeout=15)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "No module named 'server.future_dependency'" in result.stdout + result.stderr

    git(root, env, "add", dependency)
    result = subprocess.run(commit, cwd=root, env=env, text=True, capture_output=True, timeout=15)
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
        stream.write('\ncp -- "$output" "$root/web/src/api/contracts.ts"\n')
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
