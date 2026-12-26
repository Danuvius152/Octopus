"""Check staged input boundaries, hook routing, plans and real commits."""

from __future__ import annotations

import fcntl
import json
import os
import py_compile
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import venv
from pathlib import Path

import pytest
import yaml

from scripts import backend_inputs as backend_environment_inputs
from scripts import check_runner as runner
from scripts.backend_inputs import (
    backend_inputs,
    backend_uses_path,
    formal_backend_environment,
)
from scripts.backend_ledger import read_whole_gate_pass
from scripts.backend_pytest import TestCase as PytestCase
from scripts.backend_pytest import (
    native_cases,
    native_worker_inputs,
    validate_execution,
)
from scripts.contract_inputs import HOOK_PATHS, SNAPSHOT_PATHS
from tests.check_fixtures import (
    PROJECT,
    backend_check,
    commit_fixture,
    commit_with_contracts,
    git,
    install_check_commit_hook,
    make_backend_gate,
    observe_results,
    run_pre_commit,
    vitest_environment_keys,
)
from tests.check_fixtures import check_backend as check_backend
from tests.check_fixtures import contracts_checkout as contracts_checkout
from tests.check_fixtures import contracts_template as contracts_template
from tests.check_fixtures import hook_env as hook_env
from tests.check_fixtures import hooks as hooks
from tests.check_fixtures import hooks_template as hooks_template
from tests.check_fixtures import pytest_checkout as pytest_checkout
from tests.check_fixtures import pytest_template as pytest_template
from tests.check_fixtures import vitest_checkout as vitest_checkout
from tests.check_fixtures import vitest_template as vitest_template

pytestmark = pytest.mark.gate_selftest


def staged_checks(root: Path, env: dict[str, str], path: str) -> set[str]:
    changed = root / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.touch(exist_ok=True)
    git(root, env, "add", "--", path)
    try:
        result = run_pre_commit(root, env)
        assert result.returncode == 0, result.stdout + result.stderr
        return set(re.findall(r"EXECUTED:([a-z-]+)", result.stdout)) - {"backend-evidence", "vitest-evidence"}
    finally:
        git(root, env, "rm", "--cached", "-qf", "--", path)


# Lefthook glob routing & contract trigger paths


def test_unrelated_document_does_not_run_product_checks(hooks):
    root, env = hooks
    assert staged_checks(root, env, "docs/user-guide.md") == set()


def test_lefthook_routes_direct_nested_cross_directory_and_renamed_inputs(hooks):
    root, env = hooks
    cases = [
        ("web/src/components/ChatView.tsx", {"eslint", "tsc"}),
        ("web/vite.config.ts", {"eslint", "tsc"}),
        ("web/patches/pdfjs-dist@6.5.438.patch", {"eslint", "tsc"}),
        ("tests/fixtures/wiki-command-cases.json", {"eslint", "tsc"}),
        ("tests/fixtures/legacy-message-extension.json", {"eslint", "tsc"}),
        ("server/app_agent_client.js", {"eslint", "tsc", "contracts"}),
        ("server/models.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
        ("server/routers/nested/example.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
        ("server/package-resource.json", {"contracts"}),
        ("tests/test_check_runner.py", {"ruff"}),
        ("scripts/check.sh", {"ruff"}),
        ("scripts/dump-openapi.py", {"ruff", "contracts"}),
        ("scripts/toolchain-env.sh", {"ruff", "eslint", "tsc", "contracts"}),
        ("lefthook.yml", {"ruff", "eslint", "tsc", "contracts"}),
        ("pyproject.toml", {"ruff", "mypy", "python-pins", "contracts"}),
        ("constraints-python.txt", {"ruff", "mypy", "python-pins", "contracts"}),
        ("scripts/python_environment.py", {"ruff", "python-pins"}),
        ("constraints-wiki.txt", {"contracts"}),
        ("web/bun.lock", {"eslint", "tsc", "contracts"}),
        ("web/src/api/contracts.ts", {"eslint", "tsc", "contracts"}),
        ("docs/implemented/memory.md", {"docs-index"}),
        ("docs/plans/example/plan.md", {"docs-index"}),
    ]
    for path, expected in cases:
        assert staged_checks(root, env, path) == expected, path

    # Renaming the generated contract out of its original path still triggers contracts.
    contract = root / "web/src/api/contracts.ts"
    contract.parent.mkdir(parents=True, exist_ok=True)
    contract.write_text("export type Payload = string;\n")
    git(root, env, "add", "--", "web/src/api/contracts.ts")
    commit_fixture(root, env)
    git(root, env, "mv", "--", "web/src/api/contracts.ts", "shifted-contract.md")
    result = run_pre_commit(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXECUTED:contracts" in result.stdout

    (root / "server/sessions").mkdir()
    (root / "server/sessions/owner.py").touch()
    git(root, env, "add", "--", "server/sessions/owner.py")
    commit_fixture(root, env)
    git(root, env, "rm", "--", "server/sessions/owner.py")
    result = run_pre_commit(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXECUTED:contracts" in result.stdout

    # Pure deletions must still trigger index, lint, typecheck, pin and contract checks.
    deletion_cases = [
        ("docs/implemented/memory.md", {"docs-index"}),
        ("server/sessions/owner.py", {"ruff", "mypy", "contracts"}),
        ("web/src/components/ChatView.tsx", {"eslint", "tsc"}),
        ("constraints-python.txt", {"python-pins", "ruff", "mypy", "contracts"}),
    ]
    for path, _ in deletion_cases:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
        git(root, env, "add", "--", path)
    commit_fixture(root, env)
    for path, expected in deletion_cases:
        git(root, env, "rm", "-q", "--", path)
        result = run_pre_commit(root, env)
        assert result.returncode == 0, result.stdout + result.stderr
        executed = set(re.findall(r"EXECUTED:([a-z-]+)", result.stdout)) - {"backend-evidence", "vitest-evidence"}
        assert expected <= executed, (path, expected, executed)
        git(root, env, "checkout", "HEAD", "--", path)


def test_lefthook_and_contract_inputs_declare_expected_patterns():
    config = yaml.safe_load((PROJECT / "lefthook.yml").read_text())["pre-commit"]["commands"]
    assert set(config) >= {
        "python-pins", "ruff", "mypy", "eslint", "tsc",
        "vitest-evidence", "backend-evidence", "docs-index", "contracts",
    }
    for name in ("python-pins", "ruff", "mypy", "eslint", "tsc", "docs-index"):
        assert "skip" in config[name] and "glob" not in config[name], name
    assert config["eslint"]["skip"] == config["tsc"]["skip"]
    frontend_skip = config["eslint"]["skip"][0]["run"]
    for required in (
        "web/release-entry-assets.mjs", "web/bun.lock", "web/patches/*.patch",
        "tests/fixtures/codex-file-change-result.json", "tests/fixtures/wiki-command-cases.json",
        "tests/fixtures/legacy-message-extension.json",
        "server/app_agent_client.js", "lefthook.yml", "scripts/toolchain-env.sh",
    ):
        assert required in frontend_skip
    assert set(SNAPSHOT_PATHS) <= set(HOOK_PATHS)
    for path in (
        "server", "scripts/dump-openapi.py", "scripts/generate-contracts.sh",
        "scripts/pytest_worker/sitecustomize.py", "scripts/check-contracts.sh",
        "scripts/contract_inputs.py", "scripts/snapshot-contract-source.py",
        "scripts/staged_source.py", "web/bunfig.toml", "web/src/api/contracts.ts",
    ):
        assert path in HOOK_PATHS


# Backend input boundaries & staged checkout difference rules


@pytest.mark.parametrize(("path", "relevant"), [
    ("docs/guide.md", False),
    ("docs/reference/protocol.json", True),
    ("web/src/Chat.tsx", False),
    ("web/src/theme.css", False),
    ("web/vite.config.ts", False),
    ("web/e2e/browser.spec.ts", False),
    ("web/tests/vitestEvidence.ts", True),
    ("web/src/lib/recordingReplay.json", True),
    ("web/src/lib/browserProjectionReplay.json", True),
    ("web/src/lib/agyAnswerOutcomeReplay.json", True),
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


@pytest.mark.parametrize("difference", [
    "hidden", "ignored-deletion", "ignored-fixture", "ignored-link-target",
    "partial", "intent-to-add", "crlf", "symlink-chain",
])
def test_staged_differences_reject_checkout_mismatches_and_allow_managed_web_dist(pytest_checkout, tmp_path, difference):
    root, env = pytest_checkout
    output = tmp_path / "out"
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
    elif difference == "ignored-link-target":
        path = root / "test-results/backend-fixture.txt"
        path.parent.mkdir()
        path.write_text("present\n")
        (root / ".git/info/exclude").write_text("test-results/\n")
        (root / "tests/linked.txt").symlink_to("../test-results/backend-fixture.txt")
        git(root, env, "add", "--", "tests/linked.txt")
    elif difference == "partial":
        path = root / "tests/test_gate.py"
        path.write_text(path.read_text() + "# unstaged\n")
    elif difference == "intent-to-add":
        path = root / "tests/test_added.py"
        path.write_text("def test_added(): pass\n")
        git(root, env, "add", "-N", "--", "tests/test_added.py")
    elif difference == "crlf":
        assert not subprocess.check_output(["git", "diff", "--name-only"], cwd=root, env=env)
    elif difference == "symlink-chain":
        path.unlink()
        path.symlink_to("../../tests/red.txt")
        git(root, env, "add", "--", "web/src/intermediate")
        path.unlink()
        path.symlink_to("../../tests/green.txt")

    def run_git(cwd, *args, input_bytes=None, env_override=None):
        return subprocess.check_output(["git", *args], cwd=cwd, input=input_bytes, env=env_override or env)

    snap = backend_inputs(root, output=output, run_filtered=lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env))
    index = root / ".git/index"
    original = index.stat(), index.read_bytes()
    mismatches = snap.staged_differences(root, lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env), generated_root="web/dist")
    assert index.stat().st_ino == original[0].st_ino and index.read_bytes() == original[1]
    expected_path = path.relative_to(root).as_posix()
    assert expected_path in mismatches

    # Managed web/dist assets stay fingerprinted without blocking staged commits once the mismatch is staged.
    if difference in {"ignored-fixture", "ignored-link-target"}:
        with (root / ".git/info/exclude").open("a") as exclude:
            exclude.write("\nweb/dist/\n")
        dist = root / "web/dist"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("<html></html>\n")
        git(root, env, "add", "-f", "--", expected_path)
        fixed = backend_inputs(root, output=output)
        assert "web/dist/index.html" in fixed.files
        assert fixed.staged_differences(root, lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env), generated_root="web/dist") == set()
    elif difference == "crlf":
        path.unlink()
        git(root, env, "checkout-index", "--", "tests/fixture.txt")
        assert path.read_bytes() == b"present\r\n"
        fixed = backend_inputs(root, output=output)
        assert fixed.staged_differences(root, lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env), generated_root="web/dist") == set()


@pytest.mark.parametrize(("hook", "variable"), [
    ("backend-evidence", "OCTOPUS_PYTEST_OUTPUT"), ("vitest-evidence", "OCTOPUS_VITEST_OUTPUT"),
])
def test_document_only_hook_binds_the_active_index_without_resolving_broken_links(
    vitest_checkout, tmp_path, hook, variable,
):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web", "tests")
    commit_fixture(root, env)
    (root / "tests/broken").symlink_to("missing")
    (root / "web/src/broken").symlink_to("missing")
    (root / "notes.md").write_text("docs\n")
    git(root, env, "add", "--", "notes.md")

    def skip(name, index):
        out = tmp_path / name
        result = run_pre_commit(root, {**env, variable: str(out), "GIT_INDEX_FILE": str(index)}, "--command", hook)
        assert result.returncode == 0, result.stdout + result.stderr
        report = json.loads((out / "results.json").read_text())
        assert report["inputs_changed"] is False and all(row["action"] == "skip" for row in report["gates"])
        assert report["index"]["path"] == str(index)
        assert report["head"] == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, env=env, text=True).strip()
        assert re.fullmatch("[0-9a-f]{64}", report["index"]["sha256"])
        return report["index"]["sha256"]

    active = root / ".git/index"
    digest = skip("ordinary", active)
    alternate = tmp_path / "alternate index"
    shutil.copyfile(active, alternate)
    assert skip("alternate", alternate) == digest
    # Change only the staged mode, leaving all worktree contents fixed.
    git(root, {**env, "GIT_INDEX_FILE": str(alternate)}, "update-index", "--chmod=+x", "notes.md")
    assert skip("mode", alternate) != digest


@pytest.mark.parametrize(("hook", "variable", "source"), [
    ("backend-evidence", "OCTOPUS_PYTEST_OUTPUT", "tests/test_gate.py"),
    ("vitest-evidence", "OCTOPUS_VITEST_OUTPUT", "web/src/smoke.test.ts"),
])
def test_hook_rechecks_an_equivalent_index_before_reusing_filtered_inputs(
    vitest_checkout, tmp_path, hook, variable, source,
):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web", "tests")
    commit_fixture(root, env)
    (root / ".git/info/attributes").write_text(f"{source} text eol=lf\n")
    # Suppress Lefthook's own git status refresh before it dispatches the
    # hook. A write-tree on the active index would still replace it.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    path = root / source
    path.write_text("def test_green(): pass\n" if source.endswith(".py") else path.read_text() + "// edit\n")
    git(root, env, "add", "--", source)
    active = root / ".git/index"
    alternate = tmp_path / "alternate"
    shutil.copyfile(active, alternate)
    receipts = []
    for index, action in [(active, "run"), (alternate, "reuse")]:
        output = tmp_path / action
        original = index.stat().st_ino, index.read_bytes()
        result = run_pre_commit(root, {**env, variable: str(output), "GIT_INDEX_FILE": str(index)},
                                "--command", hook, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (index.stat().st_ino, index.read_bytes()) == original
        report = json.loads((output / "results.json").read_text())
        assert report["inputs_changed"] is False and report["index"]["path"] == str(index)
        assert report["gates"][0]["action"] == action
        receipts.append(report["index"]["sha256"])
    assert receipts[0] == receipts[1]

    # A rename out of scope still selects the deleted source. Leaving its
    # bytes in the worktree must block the hook before it runs a test.
    git(root, env, "mv", "--", source, "moved.md")
    shutil.copyfile(root / "moved.md", path)
    output = tmp_path / "rename"
    result = run_pre_commit(root, {**env, variable: str(output)}, "--command", hook)
    assert result.returncode != 0
    row = json.loads((output / "results.json").read_text())["gates"][0]
    assert source in row["reason"] and row["returncode"] is None


@pytest.mark.parametrize(("hook", "variable", "source", "reference"), [
    ("backend-evidence", "OCTOPUS_PYTEST_OUTPUT", "tests/f", "../docs/alias.md/data.md"),
    ("vitest-evidence", "OCTOPUS_VITEST_OUTPUT", "web/src/f", "../../docs/alias.md/data.md"),
    ("vitest-evidence", "OCTOPUS_VITEST_OUTPUT", "web/tests/f", "../../docs/alias.md/data.md"),
])
def test_hook_rejects_deleted_intermediate_link(vitest_checkout, tmp_path, hook, variable, source, reference):
    root, env = vitest_checkout
    (root / "docs/dir").mkdir(parents=True)
    (root / "docs/dir/data.md").write_text("fixture\n")
    (root / "docs/alias.md").symlink_to("dir")
    (root / source).symlink_to(reference)
    assert (root / source).read_text() == "fixture\n"
    git(root, env, "add", "--", "web", "tests", "docs")
    commit_fixture(root, env)
    git(root, env, "rm", "--", "docs/alias.md")
    out = tmp_path / "deleted-link"
    result = run_pre_commit(root, {**env, variable: str(out)}, "--command", hook)
    assert result.returncode != 0, result.stdout + result.stderr
    receipt = json.loads((out / "results.json").read_text())
    assert not receipt["success"] and "alias.md" in json.dumps(receipt)
    assert all(row["returncode"] is None for row in receipt["gates"])


@pytest.mark.parametrize("change", ["modified", "renamed", "deleted", "unrelated"])
def test_vitest_reporter_invalidates_shared_backend_coverage(pytest_checkout, tmp_path, change):
    root, env = pytest_checkout
    reporter = root / "web/tests/vitestEvidence.ts"
    reporter.parent.mkdir()
    shutil.copyfile(PROJECT / "web/tests/vitestEvidence.ts", reporter)
    git(root, env, "add", "--", "web/tests")
    commit_fixture(root, env)
    baseline = backend_environment_inputs.json_digest(backend_inputs(root, output=tmp_path / "baseline").files)

    if change == "renamed":
        reporter.rename(reporter.with_name("moved.ts"))
    elif change == "deleted":
        reporter.unlink()
    elif change == "modified":
        reporter.write_text("throw new Error('broken reporter')\n")
    else:
        reporter.with_name("unrelated.test.ts").write_text("export {}\n")

    relevant = change != "unrelated"
    local = backend_inputs(root, output=tmp_path / "local")
    assert (backend_environment_inputs.json_digest(local.files) != baseline) is relevant
    git(root, env, "add", "-A", "--", "web/tests")
    staged = backend_inputs(root, output=tmp_path / "staged", all_gates=True)
    assert bool(staged.git.staged & staged.git.indexed_inputs(root, backend_uses_path)) is relevant
    assert (backend_environment_inputs.json_digest(staged.for_ledger().files) != baseline) is relevant


def test_index_link_resolution_decides_skip_versus_reject(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    fixtures = root / "web/src"
    fixtures.mkdir()
    original = fixtures / "index fixture.md"
    alternative = fixtures / "worktree fixture.md"
    original.write_text("green\n")
    alternative.write_text("green\n")
    link = root / "tests/fixture"
    link.symlink_to("../web/src/index fixture.md")
    git(root, env, "add", "--", "tests", "web/src")
    commit_fixture(root, env)
    link.unlink()
    link.symlink_to("../web/src/worktree fixture.md")

    (root / "CHANGELOG.md").write_text("Documentation only\n")
    git(root, env, "add", "--", "CHANGELOG.md")
    snap = backend_inputs(root, output=tmp_path / "out1")
    assert snap.git.staged.isdisjoint(snap.git.indexed_inputs(root, backend_uses_path))

    original.write_text("red\n")
    git(root, env, "add", "--", "web/src/index fixture.md")
    snap2 = backend_inputs(root, output=tmp_path / "out2")
    assert not snap2.git.staged.isdisjoint(snap2.git.indexed_inputs(root, backend_uses_path))
    assert "tests/fixture" in snap2.staged_differences(root, runner.git_bytes, generated_root="web/dist")


def test_backend_ledger_rules_and_invalidation_seams(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    (root / "tests/test_gate.py").write_text("def test_one(): pass\n")
    (root / "tests/test_other.py").write_text("def test_two(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)

    calls: list[tuple[str, ...]] = []

    def fake_native(gate, output, row, snapshot, save, targets, *_):
        calls.append(targets)
        (output / f"{gate.id}.xml").touch()
        (output / f"{gate.id}-execution.json").touch()
        row.update(status="passed", returncode=0, counts={"total": 2, "passed": 2, "failed": 0, "errors": 0, "skipped": 0},
                   report=str(output / f"{gate.id}.xml"), execution_context=str(output / f"{gate.id}-execution.json"))
        row["evidence"] = runner.Evidence(row["report"])
        row["evidence"].read(Path(row["report"]))
        files = {"tests/test_gate.py", "tests/test_other.py"} if targets == ("tests/",) else set(targets)
        return runner.NativeBackendResult(frozenset(files), len(files), {}, streams_complete=True)

    monkeypatch.setattr(runner, "run_native_backend", fake_native)
    gate = make_backend_gate(root)
    ledger_path = root / ".git/octopus-check/backend.json"

    # Incompatible ledger version triggers a fresh full run.
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text('{"version": 99}')
    assert read_whole_gate_pass(ledger_path) is None
    assert runner.run_checks(root, [gate], tmp_path / "incompat") == 0
    assert calls == [("tests/",)]

    # --fresh failure to unlink ledger fails before dispatching pytest.
    ledger_path.unlink()
    ledger_path.mkdir()
    assert runner.run_checks(root, [gate], tmp_path / "fresh-fail", fresh=True) == 1
    assert len(calls) == 1
    ledger_path.rmdir()
    assert runner.run_checks(root, [gate], tmp_path / "rebuild-clean") == 0
    assert len(calls) == 2

    # Clean HEAD switch changing a test file rebuilds; docs-only commit still reuses.
    (root / "tests/test_gate.py").write_text("def test_v2(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    commit_fixture(root, env)
    assert runner.run_checks(root, [gate], tmp_path / "head-test-change") == 0
    assert calls[-1] == ("tests/",)
    (root / "CHANGELOG.md").write_text("Docs only\n")
    git(root, env, "add", "--", "CHANGELOG.md")
    commit_fixture(root, env)
    assert runner.run_checks(root, [gate], tmp_path / "head-docs-only") == 0
    assert len(calls) == 3  # Reused without running pytest.

    # New test-case import is rejected before running pytest.
    (root / "tests/test_gate.py").write_text("from tests.test_other import test_two\ndef test_v2(): test_two()\n")
    assert runner.run_checks(root, [gate], tmp_path / "bad-import") == 1
    bad_gate = json.loads((tmp_path / "bad-import/results.json").read_text())["gates"][0]
    assert "tests.test_other:test_two" in bad_gate["reason"]
    assert len(calls) == 3

    # Editing a single independent test file triggers a full rerun (whole-gate model).
    (root / "tests/test_gate.py").write_text("def test_v3(): pass\n")
    assert runner.run_checks(root, [gate], tmp_path / "single-file-edit") == 0
    assert calls[-1] == ("tests/",)
    single_row = json.loads((tmp_path / "single-file-edit/results.json").read_text())["gates"][0]
    assert (single_row["action"], single_row["executed_files"], single_row["reused_files"]) == ("run", 2, 0)
    assert single_row["reason"] == "backend inputs changed"

    # Corrupt ledger automatically triggers a cold run without blocking.
    ledger_path.write_text("{")
    assert read_whole_gate_pass(ledger_path) is None
    assert runner.run_checks(root, [gate], tmp_path / "corrupt-ledger") == 0
    assert calls[-1] == ("tests/",)

    # Ledger publication failure preserves pass with cache_warning; next run re-runs full gate.
    (root / "tests/test_other.py").write_text("def test_two_b(): pass\n")
    real_atomic = runner.atomic_json

    def fail_ledger_publish(path, value, **kwargs):
        if path.name == "backend.json":
            raise OSError("unwritable ledger")
        return real_atomic(path, value, **kwargs)

    monkeypatch.setattr(runner, "atomic_json", fail_ledger_publish)
    assert runner.run_checks(root, [gate], tmp_path / "pub-fail") == 0
    pub_row = json.loads((tmp_path / "pub-fail/results.json").read_text())["gates"][0]
    assert pub_row["cache_warning"]
    monkeypatch.setattr(runner, "atomic_json", real_atomic)
    assert runner.run_checks(root, [gate], tmp_path / "pub-retry") == 0
    retry_row = json.loads((tmp_path / "pub-retry/results.json").read_text())["gates"][0]
    assert (retry_row["action"], retry_row["executed_files"]) == ("run", 2)

    # Cold --release and linked worktree never share or overwrite the primary worktree ledger.
    before_bytes = ledger_path.read_bytes()
    assert runner.run_checks(root, [gate], tmp_path / "cold", cold=True) == 0
    assert ledger_path.read_bytes() == before_bytes
    linked = tmp_path / "linked-wt"
    git(root, env, "worktree", "add", "--detach", str(linked))
    try:
        (linked / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        assert runner.run_checks(linked, [make_backend_gate(linked)], tmp_path / "linked-run") == 0
        linked_row = json.loads((tmp_path / "linked-run/results.json").read_text())["gates"][0]
        assert linked_row["reason"] == "no usable backend ledger"
    finally:
        git(root, env, "worktree", "remove", "--force", str(linked))

    # Edit during environment recheck or later joint gate fails the run without publishing.
    edited = False
    target_file = root / "tests/test_other.py"

    def mutating_env(*_):
        nonlocal edited
        if edited:
            target_file.write_text("def test_drift(): assert False\n")
        else:
            edited = True
        return "fixed-env"

    monkeypatch.setattr(runner, "formal_inputs", mutating_env)
    assert runner.run_checks(root, [gate], tmp_path / "env-drift", fresh=True) == 1
    drift_report = json.loads((tmp_path / "env-drift/results.json").read_text())
    assert drift_report["inputs_changed"] and drift_report["changed_paths"] == ["tests/test_other.py"]
    assert not ledger_path.exists()

    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    later_gate = runner.Gate(
        "docs-index", "later",
        (sys.executable, "-c", 'from pathlib import Path; Path("tests/test_other.py").write_text("def test_later(): pass\\n")'),
        root, "later",
    )
    assert runner.run_checks(root, [gate, later_gate], tmp_path / "joint-drift") == 1
    joint = json.loads((tmp_path / "joint-drift/results.json").read_text())
    assert joint["inputs_changed"] and joint["changed_paths"] == ["tests/test_other.py"]
    assert joint["gates"][0]["settled"] and joint["gates"][0]["status"] == "passed"
    assert "Verification inputs changed during execution: tests/test_other.py" in joint["blockers"]["pytest"]


@pytest.mark.parametrize(("mutation", "expected_error"), [
    ("empty", "collected no selected tests"),
    ("collection-failure", "Native pytest collection failed"),
    ("mismatched-collection", "Actual pytest collection"),
    ("missing-phases", "Actual pytest results: missing"),
    ("worker-crash", "workers did not finish normally"),
    ("worker-nonzero-proc", "process exited with status 9"),
    ("missing-worker-event", "Native pytest worker shutdown: missing"),
    ("swallowed-sessionfinish", "failed during execution or shutdown"),
    ("unverified-plugin", "Cannot verify native pytest plugin inputs"),
])
def test_native_backend_validation_seams_reject_incomplete_evidence(mutation, expected_error):
    nodeid = "tests/test_a.py::test_ok"
    data = {
        "pytest_main_completed": True,
        "session_finish_completed": True,
        "workers_started": 1,
        "worker_crashes": [],
        "collection_workers": ["gw0"],
        "collections": {"gw0": [nodeid]},
        "collection_skips": [],
        "workers": {"gw0": {"exit_code": 0, "stopped": False, "process_returncode": 0, "pid": 1234}},
        "phases": {nodeid: [
            {"phase": "setup", "outcome": "passed", "xfail": False, "worker": "gw0", "index": 0, "duration_seconds": 0.0, "teardown_error": None},
            {"phase": "call", "outcome": "passed", "xfail": False, "worker": "gw0", "index": 0, "duration_seconds": 0.0, "teardown_error": None},
            {"phase": "teardown", "outcome": "passed", "xfail": False, "worker": "gw0", "index": 0, "duration_seconds": 0.0, "teardown_error": False},
        ]},
        "failures": [],
        "exit_code": 0,
        "checkout_plugins": [],
        "unverified_plugins": [],
    }
    events = [{
        "worker": "gw0", "pid": 1234, "exit_code": 0, "session_finish_completed": True,
        "errors": [], "exception": None, "session_finish_error": None,
        "checkout_plugins": [], "unverified_plugins": [],
    }]
    junit = (
        b'<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0">'
        b'<testcase classname="tests.test_a" name="test_ok">'
        b'<properties><property name="octopus.pytest.nodeid" value="&quot;tests/test_a.py::test_ok&quot;"/></properties>'
        b'</testcase></testsuite></testsuites>'
    )
    if mutation == "empty":
        data["collections"] = {"gw0": []}
    elif mutation == "collection-failure":
        data["failures"].append({"nodeid": "tests/test_a.py", "phase": "collection", "worker": "gw0"})
    elif mutation == "mismatched-collection":
        data["collections"]["gw0"] = [nodeid, "tests/test_a.py::test_extra"]
    elif mutation == "missing-phases":
        data["phases"] = {}
    elif mutation == "worker-crash":
        data["worker_crashes"].append({"worker": "gw0", "error": "crashed"})
    elif mutation == "worker-nonzero-proc":
        data["workers"]["gw0"]["process_returncode"] = 9
    elif mutation == "missing-worker-event":
        events = []
    elif mutation == "swallowed-sessionfinish":
        events[0]["session_finish_completed"] = False
    elif mutation == "unverified-plugin":
        events[0]["unverified_plugins"] = ["/outside/plugin.py"]

    with pytest.raises(ValueError, match=expected_error):
        if mutation in {"empty", "collection-failure"}:
            native_cases(data)
        elif mutation in {"missing-worker-event", "swallowed-sessionfinish", "unverified-plugin"}:
            native_worker_inputs(data, events)
        else:
            cases = [PytestCase("tests/test_a.py", nodeid)]
            validate_execution(cases, data, 0, junit)


def gate_environment_keys(root: Path) -> tuple[str, ...]:
    return (runner.formal_inputs(root, "loadfile"), *vitest_environment_keys(root))


def test_gate_keys_observe_installed_files_behind_vitest_links(pytest_checkout, tmp_path):
    root, _ = pytest_checkout
    modules = root / "web/node_modules"
    binaries = modules / ".bin"
    binaries.mkdir(parents=True)
    package = tmp_path / "installed"
    package.mkdir()
    (modules / "vitest").symlink_to(package)
    entry = package / "vitest.mjs"
    entry.write_text("import './cli.mjs'\n")
    cli = package / "cli.mjs"
    cli.write_text("export default 1\n")
    (binaries / "vitest").symlink_to("../vitest/vitest.mjs")

    baseline = gate_environment_keys(root)
    for cache in (".vite", ".vite-temp"):
        (modules / cache).mkdir()
        (modules / cache / "generated.js").touch()
    assert gate_environment_keys(root) == baseline
    unrelated = modules / "frontend-only"
    unrelated.mkdir()
    (unrelated / "theme.js").write_text("export default 1")
    changed = gate_environment_keys(root)
    assert changed[0] == baseline[0] and changed[1:] != baseline[1:]
    (package / "package.json").write_text('{"dependencies":{"nested":"1"}}')
    nested = package / "node_modules/nested"
    nested.mkdir(parents=True)
    (nested / "package.json").write_text('{"dependencies":{"fixture-tools":"1"}}')
    tool = modules / "fixture-tools"
    tool.mkdir()
    target = tool / "index.js"
    target.write_text("export default 1")
    baseline = gate_environment_keys(root)
    for path in (entry, cli, target):
        original = path.stat()
        path.write_bytes(b"x" * original.st_size)
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        changed = gate_environment_keys(root)
        assert all(a != b for a, b in zip(baseline, changed, strict=True)), path
        baseline = changed


def test_gate_keys_track_the_effective_disk_root_and_inherited_settings(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    first, second, cache = (tmp_path / name for name in ("first", "second", "cache"))
    first.mkdir()
    second.mkdir()
    cache.symlink_to(first)
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.delenv("NODE_ENV", raising=False)
    baseline = gate_environment_keys(root)
    cache.unlink()
    cache.symlink_to(second)
    moved = gate_environment_keys(root)
    assert all(a != b for a, b in zip(baseline, moved, strict=True))
    monkeypatch.setenv("NODE_ENV", "test")
    assert gate_environment_keys(root) == moved
    monkeypatch.setenv("NODE_ENV", "verify-pool")
    assert all(a != b for a, b in zip(vitest_environment_keys(root), moved[1:], strict=True))


def test_formal_probes_ignore_only_overridden_runtime_paths(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    observed = tmp_path / "observed"
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    script = tmp_path / "filter.py"
    keys = ("TMPDIR", "TEMP", "TMP", "OCTOPUS_CHECK_RUNTIME", "OCTOPUS_TEST_TMPFS",
            "PYTEST_DEBUG_TEMPROOT", "PYTHONPYCACHEPREFIX")
    script.write_text(f"""
import os, sys
with open({str(observed)!r}, "a") as stream:
    print(sys.argv[1], *(key for key in {keys!r} if key in os.environ), file=stream)
    if sys.argv[1] == "smudge":
        print(os.environ["GIT_INDEX_FILE"], file=stream)
sys.stdout.buffer.write(sys.stdin.buffer.read())
""")
    for direction in ("clean", "smudge"):
        git(root, env, "config", f"filter.fixture.{direction}", shlex.join([sys.executable, str(script), direction]))
    (root / ".gitattributes").write_text("tests/test_gate.py filter=fixture\n")
    git(root, env, "add", "--", ".gitattributes", "tests")
    observed.unlink(missing_ok=True)
    baseline = runner.formal_inputs(root, "loadfile")
    for outer in (tmp_path / "outer-a", tmp_path / "outer-b"):
        outer.mkdir()
        for key in keys:
            monkeypatch.setenv(key, str(outer))
        monkeypatch.setattr(tempfile, "tempdir", str(outer))
        source = root / "tests/test_gate.py"
        source.touch()
        snapshot = backend_inputs(root, output=tmp_path / "evidence")
        assert not snapshot.staged_differences(root, runner.git_bytes)
    commands = observed.read_text().splitlines()
    assert commands.count("clean") >= 2 and commands.count("smudge") == 2
    indexes = [Path(line) for line in commands if line not in {"clean", "smudge"}]
    assert len(indexes) == 2
    for index in indexes:
        assert index.is_relative_to(cache / "octopus-tests/check-tmp") and not index.parent.exists()
    assert runner.formal_inputs(root, "loadfile") == baseline
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "outer-imports"))
    assert runner.formal_inputs(root, "loadfile") != baseline

    # Only the formal interpreter's checkout path contains this distribution.
    metadata = root / "scripts/pytest_worker/fixture-1.dist-info/METADATA"
    metadata.parent.mkdir()
    metadata.write_text("Name: fixture\nVersion: 1\n")
    installed = runner.formal_inputs(root, "loadfile")
    metadata.write_text("Name: fixture\nVersion: 2\n")
    assert runner.formal_inputs(root, "loadfile") != installed


def test_backend_hits_depend_only_on_their_original_attempts(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    a, b, c = ("tests/test_gate.py", "tests/test_second.py", "tests/test_third.py")
    for name in (a, b, c):
        (root / name).write_text("def test_ok(): pass\n")

    def check(label, expected):
        output = tmp_path / label
        assert runner.run_checks(root, [make_backend_gate(root)], output) == 0
        [row] = json.loads((output / "results.json").read_text())["gates"]
        assert row["executed_files"] == len(expected) and row["reused_files"] == 3 - len(expected)
        if expected:
            assert set(json.loads(Path(row["execution_context"]).read_text())["phases"]) == {
                name + "::test_ok" for name in expected
            }
        return row

    original = check("first", [a, b, c])
    (root / a).write_text("def test_ok(): assert True\n")
    changed = check("edit", [a, b, c])
    junit = Path(original["report"])
    data = junit.read_bytes()
    junit.write_bytes(data.replace(b"test_ok", b"test_no"))
    assert junit.stat().st_size == len(data) and junit.read_bytes() != data
    # Editing original report does not affect the newer whole-gate pass.
    check("still-hit", [])
    read = Path.read_bytes
    reads = []

    def count_reads(path):
        reads.append(path)
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", count_reads)
        hit = check("hit", [])
    assert hit["sources"] == [changed["report"]]
    assert reads.count(Path(changed["report"])) == 1
    (tmp_path / "hit/results.json").unlink()
    (tmp_path / "first/results.json").unlink()
    check("direct", [])
    Path(changed["execution_context"]).unlink()
    check("missing", [a, b, c])
    ledger = root / ".git/octopus-check/backend.json"
    saved = json.loads(ledger.read_text())
    saved["proof"] = {}
    ledger.write_text(json.dumps(saved))
    check("unknown", [a, b, c])


def test_late_timing_change_keeps_native_verdict_without_publishing(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    output = tmp_path / "late"
    timing = output / "pytest-execution-timing.json"

    def replace_timing(receipt):
        if receipt["state"] == "incomplete" and receipt["gates"][0]["status"] == "passed":
            timing.write_bytes(b" " * timing.stat().st_size)

    observe_results(monkeypatch, output, replace_timing)
    assert runner.run_checks(root, [make_backend_gate(root)], output) == 0
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["status"] == "passed" and timing.name in row["cache_warning"]
    assert not (root / ".git/octopus-check/backend.json").exists()


@pytest.mark.parametrize("phase", ["read", "reuse"])
def test_original_report_change_prevents_settlement(pytest_checkout, tmp_path, monkeypatch, phase):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    peer = root / "tests/test_other.py"
    peer.write_text("def test_peer(): pass\n")
    (root / "tests/test_gate.py").write_text("def test_gate(): pass\n")
    gate = make_backend_gate(root)
    first, output = tmp_path / "first", tmp_path / "current"
    junit = first / "pytest.xml"
    if phase == "read":
        read = Path.read_bytes

        def replace_during_read(path):
            data = read(path)
            if path == junit:
                replacement = path.with_suffix(".new")
                replacement.write_bytes(data.replace(b"test_gate", b"test_lost"))
                replacement.replace(path)
            return data

        monkeypatch.setattr(Path, "read_bytes", replace_during_read)
        output = first
    else:
        assert runner.run_checks(root, [gate], first) == 0

        def remove_after_selection(receipt):
            if receipt["state"] == "incomplete" and receipt["gates"][0]["status"] == "passed":
                junit.unlink(missing_ok=True)

        observe_results(monkeypatch, output, remove_after_selection)
    assert runner.run_checks(root, [gate], output) == 1
    result = json.loads((output / "results.json").read_text())
    [row] = result["gates"]
    assert not result["success"] and str(junit) in row["evidence_error"]
    if phase != "read":
        assert row["action"] == phase
    else:
        assert not (root / ".git/octopus-check/backend.json").exists()


def test_default_runs_keep_first_failure_pass_sources_and_three_unreferenced(pytest_checkout, tmp_path, monkeypatch, capfd):
    root, _ = pytest_checkout
    monkeypatch.delenv(runner.TARGETED_CHECK_DIR, raising=False)
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gate = make_backend_gate(root)
    runs = root / ".git/octopus-check/runs"
    ready = tmp_path / "ready"
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_gate(): assert Path({str(ready)!r}).exists()\n"
    )
    (root / "tests/test_other.py").write_text("def test_ok(): pass\n")

    def check(expected=0):
        before = set(runs.iterdir()) if runs.is_dir() else set()
        assert runner.run_checks(root, [gate]) == expected
        [created] = set(runs.iterdir()) - before
        return created

    first = check(1)
    ready.touch()
    recovered = check()
    # Neither the explicit output nor a copy placed under runs belongs to the cleaner.
    explicit = tmp_path / "caller"
    assert runner.run_checks(root, [gate], explicit) == 0
    copy = runs / "run-copy"
    shutil.copytree(recovered, copy)
    hits = [check() for _ in range(5)]
    assert not hits[0].exists() and not hits[1].exists()
    assert set(runs.iterdir()) == {first, recovered, copy, *hits[-3:]}
    assert (explicit / "results.json").is_file()
    for source in (first, recovered, copy):
        assert (source / "pytest.xml").is_file()
    assert json.loads((hits[-1] / "results.json").read_text())["gates"][0]["executed_files"] == 0

    delete = shutil.rmtree

    def fail_one(path, *args, **kwargs):
        if path == hits[-3]:
            raise OSError("cannot remove old run")
        return delete(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", fail_one)
        kept = check()
    assert "cannot remove old run" in capfd.readouterr().err
    assert hits[-3].exists() and json.loads((kept / "results.json").read_text())["success"]
    newest = check()
    assert set(runs.iterdir()) == {first, recovered, copy, hits[-1], kept, newest}


def test_default_cleanup_tracks_pending_failures_and_skips_unreadable_ledger(pytest_checkout, tmp_path, monkeypatch, capfd):
    root, _ = pytest_checkout
    monkeypatch.delenv(runner.TARGETED_CHECK_DIR, raising=False)
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gate = make_backend_gate(root)
    runs = root / ".git/octopus-check/runs"
    ledger = runs.parent / "backend.json"
    failing = tmp_path / "failing"
    case = root / "tests/test_gate.py"
    original = f"""
from pathlib import Path
import pytest
@pytest.mark.parametrize("value", ["A", "B"])
def test_gate(value): assert value != Path({str(failing)!r}).read_text()
"""
    case.write_text(original)
    failing.write_text("A")
    assert runner.run_checks(root, [gate]) == 1
    [first] = runs.iterdir()
    assert runner.run_checks(root, [gate]) == 1
    [latest] = set(runs.iterdir()) - {first}
    failing.write_text("B")
    assert runner.run_checks(root, [gate]) == 1
    [other] = set(runs.iterdir()) - {first, latest}
    case.write_text("def test_other_input(): pass\n")
    for _ in range(5):
        assert runner.run_checks(root, [gate]) == 0
    assert read_whole_gate_pass(ledger) is not None
    assert (first / "pytest.xml").is_file()
    assert (latest / "pytest.xml").is_file()
    assert (other / "pytest.xml").is_file()

    before = set(runs.iterdir())
    saved = ledger.read_bytes()
    write = runner.atomic_json

    def damage_after_commit(path, value, **kwargs):
        write(path, value, **kwargs)
        if path.name == "results.json" and value["state"] == "complete":
            ledger.write_text("{")

    with monkeypatch.context() as patch:
        patch.setattr(runner, "atomic_json", damage_after_commit)
        assert runner.run_checks(root, [gate]) == 0
    assert "Cannot read" in capfd.readouterr().err and before.issubset(set(runs.iterdir()))
    ledger.write_bytes(saved)
    failing.write_text("")
    case.write_text(original)
    assert runner.run_checks(root, [gate]) == 0
    assert read_whole_gate_pass(ledger) is not None
    assert (first / "pytest.xml").exists() and (other / "pytest.xml").exists() and (latest / "pytest.xml").exists()


def test_default_cleanup_excludes_waiters_and_unfinished_terminals(vitest_checkout, tmp_path, monkeypatch):
    root, env = vitest_checkout
    monkeypatch.delenv(runner.TARGETED_CHECK_DIR, raising=False)
    env.pop(runner.TARGETED_CHECK_DIR, None)
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    runs = root / ".git/octopus-check/runs"
    paused = tmp_path / "paused"
    program = f"""
import signal
from pathlib import Path
from scripts import check_runner
def pause(*args):
    Path({str(paused)!r}).touch()
    signal.pause()
check_runner.publish_cache = pause
raise SystemExit(check_runner.main())
"""
    owner = subprocess.Popen([sys.executable, "-c", program, "--gate", "pytest"], cwd=root, env=env)
    waiter = None
    try:
        deadline = time.monotonic() + 25
        while not paused.exists():
            assert owner.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        [terminal] = runs.iterdir()
        assert json.loads((terminal / "results.json").read_text())["state"] == "complete"
        waiter = subprocess.Popen([sys.executable, "-m", "scripts.check_runner", "--gate", "pytest"], cwd=root, env=env)
        while len(list(runs.glob("*/results.json"))) != 2:
            assert waiter.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        [waiting] = set(runs.iterdir()) - {terminal}
        for _ in range(5):
            subprocess.run([sys.executable, "-m", "scripts.check_runner", "--gate", "vitest-tooling"],
                           cwd=root, env=env, check=True, timeout=20)
        assert waiter.poll() is None and json.loads((waiting / "results.json").read_text())["state"] == "incomplete"
        assert (terminal / "pytest.xml").is_file() and not (terminal / "completed.json").exists()
    finally:
        if waiter is not None:
            waiter.terminate()
            waiter.wait(timeout=5)
        owner.kill()
        owner.wait(timeout=5)
    assert owner.returncode == -signal.SIGKILL
    tooling = set(runs.iterdir()) - {terminal, waiting}
    assert len(tooling) == 4
    for _ in range(5):
        assert runner.run_checks(root, [make_backend_gate(root)]) == 0
    assert (terminal / "pytest.xml").is_file() and waiting.exists()
    assert tooling.issubset(set(runs.iterdir()))


def test_default_cleanup_waits_for_outer_retirement(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    monkeypatch.delenv(runner.TARGETED_CHECK_DIR, raising=False)
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    shutil.copy2(PROJECT / "scripts/targeted_check.py", root / "scripts/targeted_check.py")
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    runs = root / ".git/octopus-check/runs"
    control, paused, resume = (tmp_path / name for name in ("control", "paused", "resume"))
    gate = make_backend_gate(root)
    assert runner.run_checks(root, [gate]) == 0
    [original] = runs.iterdir()
    program = f"""
import time
from pathlib import Path
from scripts import check_runner
check_runner.formal_inputs = lambda *_: "fixed"
assert check_runner.main() == 0
Path({str(paused)!r}).touch()
while not Path({str(resume)!r}).exists():
    time.sleep(0.02)
"""
    owner = subprocess.Popen([sys.executable, "-m", "scripts.targeted_check", "run", str(control),
                              "--", sys.executable, "-c", program, "--gate", "pytest"], cwd=root, env=env)
    try:
        deadline = time.monotonic() + 20
        while not paused.exists():
            assert owner.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        [pending] = set(runs.iterdir()) - {original}
        assert json.loads((pending / "results.json").read_text())["gates"][0]["action"] == "reuse"
        for _ in range(4):
            assert runner.run_checks(root, [gate]) == 0
        assert not (control / "retirement.json").exists() and pending.exists()
    finally:
        resume.touch()
        owner.wait(timeout=10)
    assert owner.returncode == 0 and json.loads((control / "retirement.json").read_text())["returncode"] == 0
    assert runner.run_checks(root, [gate]) == 0
    assert not pending.exists() and original.exists()


def test_default_formal_evidence_survives_temp_cleanup_per_worktree(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    env.pop("OCTOPUS_PYTEST_OUTPUT", None)
    (root / "tests/test_gate.py").write_text("def test_passes(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    runs = root / ".git/octopus-check/runs"
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        result = run_pre_commit(root, {**env, "TMPDIR": scratch}, "--command", "backend-evidence", timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
    [original] = runs.glob("*/results.json")
    [row] = json.loads(original.read_text())["gates"]
    assert row["executed_files"] == 1 and Path(row["report"]).is_file()

    def check(checkout):
        local = subprocess.run(["./scripts/check.sh", "--gate", "pytest"], cwd=checkout, env=env,
                               text=True, capture_output=True, timeout=30)
        assert local.returncode == 0, local.stdout + local.stderr
        return Path(local.stdout.split("Evidence: ")[-1].strip())

    warm = check(root)
    assert warm.parent.parent == runs and warm != original
    assert json.loads(warm.read_text())["gates"][0]["executed_files"] == 0
    commit_fixture(root, env)
    linked = tmp_path / "linked"
    git(root, env, "worktree", "add", "--detach", str(linked))
    try:
        (linked / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        other = check(linked)
        private = subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], cwd=linked, env=env, text=True)
        assert other.parent.parent == Path(private.strip()) / "octopus-check/runs"
        assert json.loads(other.read_text())["gates"][0]["executed_files"] == 1
        assert set(runs.glob("*/results.json")) == {original, warm}
    finally:
        git(root, env, "worktree", "remove", "--force", str(linked))


def test_staged_backend_reuses_pass_across_shells(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    env.pop("OCTOPUS_MCP_BEARER_BG", None)
    env.pop("OCTOPUS_VITEST_OUTPUT", None)
    system_directory = "/usr/local/sbin"
    env["PATH"] = os.pathsep.join(path for path in env["PATH"].split(os.pathsep) if path != system_directory)
    source = root / "tests/test_gate.py"
    source.write_text(
        "import os\n"
        "def test_scope():\n"
        "    assert 'OCTOPUS_MCP_BEARER_BG' not in os.environ\n"
        "    assert 'OCTOPUS_VITEST_OUTPUT' not in os.environ\n"
        "    run = os.environ['OCTOPUS_CHECK_RUNTIME']\n"
        "    assert run == os.environ['TMPDIR'] == os.environ['TEMP'] == os.environ['TMP']\n"
        "    assert run == os.environ['PYTEST_DEBUG_TEMPROOT']\n"
        "    assert os.environ['PYTHONPYCACHEPREFIX'] == run + '/bytecode'\n"
        "    assert 'OCTOPUS_TEST_TMPFS' not in os.environ\n"
    )
    git(root, env, "add", "--", "tests/test_gate.py")
    first, row = backend_check(root, env, tmp_path / "passing-shell")
    assert first.returncode == 0 and row["executed_files"] == 1, first.stdout + first.stderr

    unused_bin = tmp_path / "other-shell-bin"
    unused_bin.mkdir()
    staged_env = {
        **env,
        "PATH": os.pathsep.join((str(unused_bin), system_directory, env["PATH"])),
        "LC_ALL": "C",
        "LC_CTYPE": "C",
        "OCTOPUS_MCP_BEARER_BG": "fixture-turn-binding",
        "OCTOPUS_VITEST_OUTPUT": str(tmp_path / "elsewhere"),
        **dict.fromkeys(("TMPDIR", "TEMP", "TMP", "OCTOPUS_CHECK_RUNTIME", "OCTOPUS_TEST_TMPFS",
                         "PYTEST_DEBUG_TEMPROOT", "PYTHONPYCACHEPREFIX"), str(tmp_path / "outer")),
    }
    staged, row = backend_check(root, staged_env, tmp_path / "staged-shell", staged=True)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert (row["executed_files"], row["reused_files"]) == (0, 1)

    # The shell variables also stay outside the actual pytest subprocess.
    cold, row = backend_check(root, staged_env, tmp_path / "changed-shell-cold", "--fresh")
    assert cold.returncode == 0 and row["executed_files"] == 1, cold.stdout + cold.stderr

    moved = {**staged_env, "XDG_CACHE_HOME": str(tmp_path / "other-cache")}
    rerun, row = backend_check(root, moved, tmp_path / "changed-disk-root", staged=True)
    assert rerun.returncode == 0 and row["executed_files"] == 1, rerun.stdout + rerun.stderr


def test_formal_backend_keeps_selected_python_launch_context(monkeypatch, tmp_path):
    environment = tmp_path / "fixture-venv"
    venv.EnvBuilder(symlinks=True).create(environment)
    (environment / "bin/bun").write_text("#!/bin/sh\nexit 0\n")
    (environment / "bin/bun").chmod(0o755)
    system_python = Path(sys.base_prefix) / "bin/python3"
    venv_python = environment / "bin/python3"
    assert system_python.samefile(venv_python)

    paths = []
    fallback = os.get_exec_path()
    for first, second in ((system_python, venv_python), (venv_python, system_python)):
        monkeypatch.setenv("PATH", os.pathsep.join(map(str, (first.parent, second.parent, *fallback))))
        command = ["python3", "-c", "import sys; print(sys.prefix)"]
        expected = subprocess.check_output(command, text=True)
        formal = formal_backend_environment(PROJECT)
        assert subprocess.check_output(command, env=formal, text=True) == expected
        paths.append(formal["PATH"])

    assert paths[0] != paths[1]


def test_formal_backend_fingerprints_python_launch_entry(monkeypatch, tmp_path):
    environment = tmp_path / "fixture-venv"
    venv.EnvBuilder(symlinks=True).create(environment)
    venv_bin = environment / "bin"
    (venv_bin / "bun").write_text("#!/bin/sh\nexit 0\n")
    (venv_bin / "bun").chmod(0o755)
    command = ["python3", "-c", "import sys; print(sys.prefix)"]
    fallback_prefix = subprocess.check_output(command, env=formal_backend_environment(PROJECT), text=True).strip()
    monkeypatch.setenv("PATH", os.pathsep.join((str(venv_bin), *os.get_exec_path())))
    before = formal_backend_environment(PROJECT)
    fingerprint = runner.formal_inputs(PROJECT, "loadfile")
    assert subprocess.check_output(command, env=before, text=True).strip() == str(environment)

    (venv_bin / "python3").unlink()

    after = formal_backend_environment(PROJECT)
    assert before["PATH"] == after["PATH"]
    assert subprocess.check_output(command, env=after, text=True).strip() == fallback_prefix
    assert runner.formal_inputs(PROJECT, "loadfile") != fingerprint

    (venv_bin / "python3").symlink_to("python")
    original_config = runner.formal_inputs(PROJECT, "loadfile")
    config = environment / "pyvenv.cfg"
    config.write_text(config.read_text().replace("include-system-site-packages = false", "include-system-site-packages = true"))
    assert runner.formal_inputs(PROJECT, "loadfile") != original_config


def test_formal_backend_ignores_unlaunchable_cyclic_link(monkeypatch, tmp_path):
    bun = tmp_path / "bun"
    bun.write_text("#!/bin/sh\nexit 0\n")
    bun.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), *os.get_exec_path())))
    fingerprint = runner.formal_inputs(PROJECT, "loadfile")
    cyclic = tmp_path / "cyclic"
    cyclic.symlink_to(cyclic.name)
    assert runner.formal_inputs(PROJECT, "loadfile") == fingerprint


def test_formal_backend_strips_service_process_env_vars(pytest_checkout, tmp_path, monkeypatch):
    service_env = {
        "WEB_CONCURRENCY": "2",
        "UVICORN_WORKERS": "4",
        "UVICORN_HOST": "0.0.0.0",
        "INVOCATION_ID": "11" * 16,
    }
    for key, value in service_env.items():
        monkeypatch.setenv(key, value)
    formal = formal_backend_environment(PROJECT)
    for key in service_env:
        assert key not in formal

    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text(
        "import os\n"
        "def test_no_service_env():\n"
        "    for key in ('WEB_CONCURRENCY', 'UVICORN_WORKERS', 'UVICORN_HOST', 'INVOCATION_ID'):\n"
        "        assert key not in os.environ, f'{key} leaked into pytest'\n"
    )
    clean_env = {k: v for k, v in env.items() if k not in service_env}
    first, first_row = backend_check(root, clean_env, tmp_path / "clean")
    assert first.returncode == 0 and first_row["action"] == "run", first.stdout + first.stderr

    polluted_env = {**clean_env, **service_env}
    second, second_row = backend_check(root, polluted_env, tmp_path / "polluted")
    assert second.returncode == 0 and second_row["action"] == "reuse", second.stdout + second.stderr
    assert second_row["inputs"]["env_sha256"] == first_row["inputs"]["env_sha256"]

    cold, cold_row = backend_check(root, polluted_env, tmp_path / "polluted-fresh", "--fresh")
    assert cold.returncode == 0 and cold_row["action"] == "run", cold.stdout + cold.stderr
    assert cold_row["inputs"]["env_sha256"] == first_row["inputs"]["env_sha256"]


def test_fixture_search_checks_only_colliding_names(monkeypatch, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    for directory in (first, second):
        directory.mkdir()
        (directory / "peer").touch(mode=0o755)
    unique = first / "only-here"
    unique.touch(mode=0o755)
    monkeypatch.setattr(backend_environment_inputs, "SYSTEM_PATH", (str(first), str(second)))
    access = os.access
    checked = set()

    def observe(path, *args, **kwargs):
        checked.add(os.fsdecode(path))
        return access(path, *args, **kwargs)

    monkeypatch.setattr(os, "access", observe)
    search = [str(second), str(first)]
    assert backend_environment_inputs.fixture_search_path(search) == os.pathsep.join(search)
    assert str(unique) not in checked


def test_formal_backend_preserves_executable_fallback_order(monkeypatch, tmp_path):
    directories = [tmp_path / name for name in ("broken", "first", "second")]
    for directory, script in zip(directories, (
        f"#!{tmp_path}/missing\n", "#!/bin/sh\nprintf 'first'\n", "#!/bin/sh\nprintf 'second'\n",
    ), strict=True):
        directory.mkdir()
        tool = directory / "node"
        tool.write_text(script)
        tool.chmod(0o755)

    broken, first, second = directories
    system = os.get_exec_path()
    fingerprints = []
    for available, other in ((first, second), (second, first)):
        monkeypatch.setenv("PATH", os.pathsep.join(map(str, (broken, available, other, *system))))
        expected = subprocess.check_output(["node"], text=True)
        assert expected == available.name
        assert subprocess.check_output(["node"], env=formal_backend_environment(PROJECT), text=True) == expected
        fingerprints.append(runner.formal_inputs(PROJECT, "loadfile"))
    assert fingerprints[0] != fingerprints[1]


def test_formal_backend_reuses_standard_path_aliases(monkeypatch, tmp_path):
    directory = tmp_path / "system-sbin"
    directory.mkdir()
    tool = directory / "fixture-tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    alias = tmp_path / "sbin"
    alias.symlink_to(directory, target_is_directory=True)
    monkeypatch.setattr(backend_environment_inputs, "SYSTEM_PATH", (
        *backend_environment_inputs.SYSTEM_PATH, str(directory), str(alias),
    ))
    base = os.get_exec_path()
    monkeypatch.setenv("PATH", os.pathsep.join((*base, str(directory), str(alias))))
    before = runner.formal_inputs(PROJECT, "loadfile")
    monkeypatch.setenv("PATH", os.pathsep.join((*base, str(alias), str(directory))))
    assert runner.formal_inputs(PROJECT, "loadfile") == before


def test_formal_backend_tracks_shell_forwarding_target_same_version_and_rejects_dynamic_exec(monkeypatch, tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    link = tmp_path / "active-bun"
    wrapper = shim / "bun"
    wrapper.write_text(f'#!/bin/sh\nexec "{link}" "$@"\n')
    wrapper.chmod(0o755)
    t1 = tmp_path / "bun-one"
    t2 = tmp_path / "bun-two"
    for target in (t1, t2):
        target.write_text("#!/bin/sh\necho 1.0.0\n")
        target.chmod(0o755)
    link.symlink_to(t1)
    monkeypatch.setenv("PATH", os.pathsep.join((str(shim), *os.get_exec_path())))
    first = runner.formal_inputs(PROJECT, "loadfile")
    link.unlink()
    link.symlink_to(t2)
    second = runner.formal_inputs(PROJECT, "loadfile")
    assert first != second

    wrapper.write_text('#!/bin/sh\nexec "$DYNAMIC_BUN" "$@"\n')
    with pytest.raises(ValueError, match="Cannot verify backend tool executable target"):
        runner.formal_inputs(PROJECT, "loadfile")


def test_formal_backend_tracks_nested_shell_wrapper_and_rejects_fail_open_forms(monkeypatch, tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    outer = shim / "bun"
    inner = tmp_path / "inner.sh"
    target = tmp_path / "active-bun"
    t1, t2 = tmp_path / "bun-one", tmp_path / "bun-two"
    for item in (t1, t2):
        item.write_text("#!/bin/sh\necho 1.0.0\n")
        item.chmod(0o755)
    target.symlink_to(t1)
    inner.write_text(f'#!/bin/sh\nexec "{target}" "$@"\n')
    outer.write_text(f'#!/bin/sh\nexec /bin/sh "{inner}" "$@"\n')
    outer.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(shim), *os.get_exec_path())))
    first = runner.formal_inputs(PROJECT, "loadfile")
    target.unlink()
    target.symlink_to(t2)
    second = runner.formal_inputs(PROJECT, "loadfile")
    assert first != second

    for body in (
        "#!/bin/sh\n" + ("# padding\n" * 900) + f'exec "{t1}" "$@"\n',
        f'#!/bin/sh\ncd /tmp; exec "{t1}" "$@"\n',
        '#!/bin/sh\nexec ~/bin/bun "$@"\n',
        '#!/bin/sh\nexec \\\n  /bin/echo "$@"\n',
        f'#!/bin/sh\nexec env FOO=1 "{t1}" "$@"\n',
        '#!/bin/sh\nexec /bin/sh "$@"\n',
    ):
        outer.write_text(body)
        with pytest.raises(ValueError, match="Cannot verify backend tool executable target"):
            runner.formal_inputs(PROJECT, "loadfile")


def test_staged_backend_reuses_path_order_independent_of_tool_precedence(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    system_git = shutil.which("git", path=os.defpath)
    assert system_git is not None
    home, bun_dir, node_dir = (tmp_path / name for name in ("home", "bun-bin", "node-bin"))
    for directory in (home, bun_dir, node_dir):
        directory.mkdir()
    for path, output in ((bun_dir / "bun", "0"), (bun_dir / "git", "91"), (node_dir / "node", "0")):
        path.write_text(f"#!/bin/sh\nexit {output}\n")
        path.chmod(0o755)
    (root / "tests/test_gate.py").write_text(
        "import os, subprocess\ndef test_git():\n"
        "    assert not any(k.lower().endswith('_proxy') for k in os.environ)\n"
        "    subprocess.run(['git', '--version'], check=True)\n"
    )
    git(root, env, "add", "--", "tests/test_gate.py")

    git_dir = Path(system_git).parent
    paths = [(git_dir, bun_dir, node_dir), (node_dir, git_dir, bun_dir)]
    variants = [
        {**env, "HOME": str(home), "PATH": os.pathsep.join((*map(str, directories), env["PATH"]))}
        for directories in paths
    ]
    first, row = backend_check(root, {**variants[0], "HTTPS_PROXY": "http://localhost:8001"}, tmp_path / "original-order")
    assert first.returncode == 0 and row["executed_files"] == 1, first.stdout + first.stderr
    git(root, env, "config", "alias.local-show", "show")
    variants[1].update(https_proxy="http://localhost:8002", NO_PROXY="localhost", All_Proxy="http://localhost:8003")
    for index, variant in enumerate(variants):
        staged, row = backend_check(root, variant, tmp_path / f"staged-order-{index}", staged=True)
        assert staged.returncode == 0, staged.stdout + staged.stderr
        assert (row["action"], row["executed_files"], row["reused_files"]) == ("reuse", 0, 1)


@pytest.mark.parametrize(("failure", "reason"), [
    ("os._exit(17)", "named test case"),
    ("assert False", "backend environment changed"),
])
def test_staged_backend_without_passes_preserves_other_environment_pass(pytest_checkout, tmp_path, failure, reason):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text(
        "import os\n"
        "def test_worker():\n"
        "    if os.environ.get('PYTHONHASHSEED') == '41':\n"
        f"        {failure}\n"
    )
    git(root, env, "add", "--", "tests/test_gate.py")
    original = {**env, "PYTHONHASHSEED": "40"}
    first, row = backend_check(root, original, tmp_path / "original")
    assert first.returncode == 0 and row["executed_files"] == 1, first.stdout + first.stderr
    ledger = root / ".git/octopus-check/backend.json"
    before = ledger.read_bytes()

    failed, row = backend_check(
        root, {**env, "PYTHONHASHSEED": "41"}, tmp_path / "other-environment", staged=True,
    )
    assert failed.returncode != 0 and row["status"] == "failed"
    assert reason in row["reason"]
    assert ledger.read_bytes() == before
    reused, row = backend_check(root, original, tmp_path / "return-to-original", staged=True)
    assert reused.returncode == 0, reused.stdout + reused.stderr
    assert (row["executed_files"], row["reused_files"]) == (0, 1)


def backend_plan(root: Path, env: dict[str, str]) -> dict:
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "pytest", "--plan"],
        cwd=root, env=env, text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_backend_plan_does_not_collect_or_create_a_ledger(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    marker = tmp_path / "collected"
    (root / "tests/conftest.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    index = root / ".git/index"
    before = index.stat()
    plan = backend_plan(root, env)
    assert plan["targets"] == ["tests/"] and plan["nodes"] is None
    assert plan["sources"] == [] and plan["reason"] == "no usable backend ledger"
    assert plan["ledger_head"] is plan["inputs_match"] is plan["environment_changed"] is plan["capabilities_changed"] is None
    for removed in ("reused_files", "delivery_parent", "delivery_workers", "reusable_count",
                    "recorded_passes", "shared_inputs_match", "latest_failure", "gaps"):
        assert removed not in plan
    assert not marker.exists() and not (root / ".git/octopus-check").exists()
    assert (index.stat().st_ino, index.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_backend_plan_leaves_split_index_untouched(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    excludes = tmp_path / "excludes"
    excludes.write_text("aux/\n")
    include = tmp_path / "conditional"
    include.write_text("[core]\n\texcludesFile = /dev/null\n")
    git(root, env, "config", "core.excludesFile", str(excludes))
    git(root, env, "config", f"includeIf.gitdir:{root}/.git.path", str(include))
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests")
    git(root, env, "config", "core.splitIndex", "true")
    first, _ = backend_check(root, env, tmp_path / "first")
    assert first.returncode == 0, first.stdout + first.stderr
    git(root, env, "update-index", "--split-index")
    (root / "tests/test_gate.py").touch()

    def indexes():
        paths = [root / ".git/index", *(root / ".git").glob("sharedindex.*")]
        return {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in paths}

    before = indexes()
    assert len(before) > 1
    plan = backend_plan(root, env)
    assert plan["targets"] == [] and "tests/test_gate.py" in plan["changed_paths"]["git"]
    (root / "aux").mkdir()
    (root / "aux/fixture.data").touch()
    plan = backend_plan(root, env)
    assert plan["targets"] == ["tests/"] and "aux/fixture.data" in plan["changed_paths"]["git"]
    assert indexes() == before
    result, row = backend_check(root, env, tmp_path / "changed")
    assert result.returncode == 0 and json.loads(Path(row["execution_context"]).read_text())["targets"] == plan["targets"]


def test_staged_tree_leaves_split_index_untouched(pytest_checkout, tmp_path):
    from scripts.staged_source import staged_tree

    root, env = pytest_checkout
    git(root, env, "config", "core.splitIndex", "true")
    git(root, env, "config", "splitIndex.maxPercentChange", "0")
    (root / "tests/test_a.py").write_text("def test_a(): pass\n")
    (root / "tests/test_b.py").write_text("def test_b(): pass\n")
    git(root, env, "add", "tests")
    git(root, env, "update-index", "--split-index")
    # Update an entry with unstaged->staged write-tree trigger while maxPercentChange=0.
    (root / "tests/test_a.py").write_text("def test_a(): assert True\n")
    git(root, env, "add", "tests/test_a.py")
    calls = []
    real_check_output = subprocess.check_output

    def spy_check_output(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return real_check_output(cmd, *args, **kwargs)

    def indexes():
        paths = [root / ".git/index", *(root / ".git").glob("sharedindex.*")]
        return {p: (p.stat().st_ino, p.stat().st_size, p.read_bytes()) for p in paths}

    before = indexes()
    assert len(before) > 1
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "check_output", spy_check_output)
        tree = staged_tree(root, tmp_path / "index.copy", env=env)
    assert re.fullmatch(r"[0-9a-f]{40,64}", tree)
    assert indexes() == before
    write_tree_cmds = [cmd for cmd in calls if "write-tree" in cmd]
    assert write_tree_cmds and write_tree_cmds[0][:3] == ["git", "-c", "core.splitIndex=false"]


@pytest.mark.parametrize("kind", ["backend", "vitest"])
def test_index_time_collision_rechecks_equal_size_edit(vitest_checkout, tmp_path, kind):
    root, env = vitest_checkout
    git(root, env, "config", "core.trustctime", "false")
    git(root, env, "config", "core.checkStat", "minimal")
    name = "tests/test_gate.py" if kind == "backend" else "web/src/smoke.test.ts"
    source = root / name
    if kind == "backend":
        source.write_text("def test_one(): pass\n")
    else:
        source.write_text(source.read_text().replace("example", "one"))
    timestamp = time.time_ns() - 10_000_000_000
    os.utime(source, ns=(timestamp, timestamp))
    git(root, env, "add", "--", name)
    os.utime(root / ".git/index", ns=(timestamp, timestamp))
    if kind == "backend":
        first, _ = backend_check(root, env, tmp_path / "first")
        assert first.returncode == 0, first.stdout + first.stderr
    source.write_text(source.read_text().replace("one", "two"))
    os.utime(source, ns=(timestamp, timestamp))
    if kind == "backend":
        assert backend_plan(root, env)["targets"] == ["tests/"]
    output = tmp_path / "staged"
    result = subprocess.run(["./scripts/check.sh", f"--staged-{kind}", "--output", str(output)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode != 0
    report = json.loads((output / "results.json").read_text())
    assert any(name in (row.get("evidence_error") or "") for row in report["gates"]), report
    if kind == "backend":
        local, row = backend_check(root, env, tmp_path / "local")
        assert local.returncode == 0 and row["executed_files"] == 1
        execution = json.loads(Path(row["execution_context"]).read_text())
        assert list(execution["phases"]) == [f"{name}::test_two"]


def test_cancel_backend_plan_retires_filter_and_removes_probes(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    command = ["./scripts/check.sh", "--gate", "pytest", "--plan"]
    ready = tmp_path / "filter-pid"
    cache = tmp_path / "cache"
    observed = tmp_path / "filter-observed"
    handler = tmp_path / "filter.py"
    handler.write_text(f"""
import os, signal, sys
from pathlib import Path
def stop(*_):
    Path({str(observed)!r}).write_text(str(Path(os.environ["GIT_INDEX_FILE"]).exists()))
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
Path({str(ready)!r}).write_text(str(os.getpid()))
signal.pause()
""")
    git(root, env, "config", "filter.slow.clean", "exec " + shlex.join([sys.executable, str(handler)]))
    (root / ".git/info/attributes").write_text("tests/test_gate.py filter=slow\n")
    (root / "tests/test_gate.py").write_text("def test_changed(): pass\n")
    with subprocess.Popen(command, cwd=root,
                          env={**env, "XDG_CACHE_HOME": str(cache)}, start_new_session=True) as process:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() or not ready.stat().st_size:
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            pid = int(ready.read_text())
            process.terminate()
            assert process.wait(timeout=10) == 143
            assert not Path(f"/proc/{pid}").exists()
            assert observed.read_text() == "True"
            assert not list((cache / "octopus-tests/check-tmp").glob("run-*"))
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_backend_plan_rejects_output_and_filtered_environment(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "unused"
    for args, extra, message in [
        (["--gate", "pytest", "--output", str(output)], {}, "--output"),
        (["--gate", "pytest", "--fresh"], {}, "--fresh"),
        (["--gate", "ruff"], {}, "--gate pytest"),
        (["--gate", "pytest"], {"PYTEST_ADDOPTS": "-k pass_only"}, "PYTEST_ADDOPTS"),
    ]:
        result = subprocess.run(["./scripts/check.sh", "--plan", *args], cwd=root, env={**env, **extra},
                                text=True, capture_output=True, timeout=15)
        assert result.returncode != 0 and message in result.stderr
    assert not output.exists() and not (root / ".git/octopus-check").exists()


def test_backend_plan_waits_for_writer_without_claiming_old_passes(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_one(): pass\n")
    output = tmp_path / "first"
    result, row = backend_check(root, env, output)
    assert result.returncode == 0, result.stdout + result.stderr
    directory = root / ".git/octopus-check"

    def artifacts():
        return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_size)
                for folder in (directory, output) for p in folder.rglob("*") if p.is_file()}

    before = artifacts()
    with (directory / "backend.lock").open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        waiting = backend_plan(root, env)
        assert waiting["status"] == "waiting" and waiting["targets"] is None
        assert waiting["sources"] == [] and "reused_files" not in waiting
    hit = backend_plan(root, env)
    assert hit["targets"] == [] and hit["nodes"] == 1
    assert hit["sources"] == [row["report"]] and "reused_files" not in hit
    assert artifacts() == before


def test_fresh_rejects_release_and_ci_and_runs_cold_staged_backend(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    for mode in ("--release", "--ci"):
        rejected = subprocess.run(
            ["./scripts/check.sh", mode, "--fresh", "--output", str(tmp_path / f"reject-{mode[2:]}")],
            cwd=root, env=env, text=True, capture_output=True, timeout=15,
        )
        assert rejected.returncode == 2 and "--fresh" in rejected.stderr

    (root / "tests/test_gate.py").write_text("def test_staged_fresh(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    first, first_row = backend_check(root, env, tmp_path / "seed", staged=True)
    assert first.returncode == 0 and first_row["action"] == "run", first.stdout + first.stderr

    warm, warm_row = backend_check(root, env, tmp_path / "warm", staged=True)
    assert warm.returncode == 0 and warm_row["action"] == "reuse", warm.stdout + warm.stderr

    cold, cold_row = backend_check(root, env, tmp_path / "cold", "--fresh", staged=True)
    assert cold.returncode == 0, cold.stdout + cold.stderr
    assert cold_row["action"] == "run" and cold_row["executed_files"] >= 1 and cold_row["reused_files"] == 0


def test_backend_resamples_after_preview_and_lock_wait(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    test = root / "tests/test_gate.py"
    test.write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests")
    commit_fixture(root, env)
    shared = root / "helper.py"
    shared.write_text("VALUE = 1\n")
    first, _ = backend_check(root, env, tmp_path / "initial")
    assert first.returncode == 0, first.stdout + first.stderr
    shared.unlink()
    restored = backend_plan(root, env)
    assert restored["targets"] == ["tests/"] and restored["inputs_match"] is False
    assert restored["changed_paths"]["git"] == []
    shared.write_text("VALUE = 1\n")
    assert backend_plan(root, env)["targets"] == []

    output = tmp_path / "after"
    with (root / ".git/octopus-check/backend.lock").open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        process = subprocess.Popen(["./scripts/check.sh", "--gate", "pytest", "--output", str(output)],
                                   cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.monotonic() + 15
            while not (output / "results.json").exists():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            test.write_text("def test_after_wait(): pass\n")
        finally:
            fcntl.flock(writer, fcntl.LOCK_UN)
            log, _ = process.communicate(timeout=30)
    assert process.returncode == 0, log
    execution = json.loads((output / "pytest-execution.json").read_text())
    assert execution["targets"] == ["tests/"]
    assert list(execution["phases"]) == ["tests/test_gate.py::test_after_wait"]

    (root / "tests/test_new.py").write_text("def test_added(): pass\n")
    added = backend_plan(root, env)
    assert added["targets"] == ["tests/"] and added["nodes"] is None
    assert "tests/test_new.py" in added["changed_paths"]["git"]
    git(root, env, "add", "--", "tests", "helper.py")
    commit_fixture(root, env)
    committed = backend_plan(root, env)
    assert committed["targets"] == ["tests/"] and committed["changed_paths"]["git"] == []
    assert committed["changed_paths"]["commits"] == ["helper.py", "tests/test_gate.py", "tests/test_new.py"]


# Real git commit backend hook: reuse, full rerun, rejection & cancel


def test_real_commit_backend_hook_reuses_and_rejects_partial_staging(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_green(): pass\n")
    alternate_index = tmp_path / "alternate-index"
    shutil.copyfile(root / ".git/index", alternate_index)
    command = install_check_commit_hook(root, env, "backend-evidence")
    result, _ = backend_check(root, env, tmp_path / "local")
    assert result.returncode == 0, result.stdout + result.stderr

    # Unrelated unstaged frontend file is allowed; covered alternate index starts 0 pytest.
    (root / "web/src").mkdir()
    (root / "web/src/browser.ts").write_text("export const answer = 42;\n")
    active = {**env, "GIT_INDEX_FILE": str(alternate_index)}
    git(root, active, "add", "--", "tests/test_gate.py")
    out_reuse = tmp_path / "commit-reuse"
    result = subprocess.run(command, cwd=root, env={**active, "OCTOPUS_PYTEST_OUTPUT": str(out_reuse)},
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((out_reuse / "results.json").read_text())
    assert receipt["index"]["path"] == str(alternate_index) and receipt["inputs_changed"] is False
    [gate] = receipt["gates"]
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("reuse", 0, 1)
    assert not (out_reuse / "pytest-execution.json").exists()

    # Related partial staging is rejected before pytest starts.
    (root / "tests/test_gate.py").write_text("def test_v2(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    (root / "tests/test_gate.py").write_text("def test_v2(): pass\n# unstaged\n")
    out_partial = tmp_path / "commit-partial"
    rejected = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(out_partial)},
                              text=True, capture_output=True, timeout=30)
    assert rejected.returncode == 1
    [rejected_gate] = json.loads((out_partial / "results.json").read_text())["gates"]
    assert "tests/test_gate.py" in rejected_gate["reason"]
    assert not (out_partial / "pytest-execution.json").exists()

    # Staging the full edit reruns the entire backend gate and commits.
    git(root, env, "add", "--", "tests/test_gate.py")
    out_rerun = tmp_path / "commit-rerun"
    committed = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(out_rerun)},
                               text=True, capture_output=True, timeout=30)
    assert committed.returncode == 0, committed.stdout + committed.stderr
    receipt = json.loads((out_rerun / "results.json").read_text())
    assert receipt["index"]["path"] == str(root / ".git/index") and receipt["inputs_changed"] is False
    [rerun_gate] = receipt["gates"]
    assert (rerun_gate["action"], rerun_gate["executed_files"], rerun_gate["reused_files"]) == ("run", 1, 0)


def test_real_commit_retires_pytest_on_git_cancel_and_revokes_stale_passes(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    test = root / "tests/test_gate.py"
    original = "def test_initial(): pass\n"
    test.write_text(original)
    (root / "tests/test_other.py").write_text("def test_other(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    command = install_check_commit_hook(root, env, "backend-evidence")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr

    ready = tmp_path / "ready"
    test.write_text(f"""
import json, os, subprocess, sys, time
from pathlib import Path
def test_in_progress():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"], start_new_session=True)
    state = json.dumps([os.getpid(), child.pid, os.environ["OCTOPUS_CHECK_RUNTIME"]])
    marker = Path({str(ready)!r})
    marker.with_suffix(".tmp").write_text(state)
    marker.with_suffix(".tmp").replace(marker)
    time.sleep(15)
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
            process.terminate()
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode, stdout + stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=20)
    assert all(not Path(f"/proc/{pid}").exists() for pid in (worker, child))
    assert not Path(temporary).exists()
    report = json.loads((output / "results.json").read_text())
    assert report["state"] == "interrupted" and report["exit_code"] == 128 + signal.SIGTERM
    with (root / ".git/octopus-check/backend.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    # The cancelled new candidate has no pass; original's pass remains valid only for original.
    assert backend_plan(root, env)["targets"] == ["tests/"]
    assert read_whole_gate_pass(root / ".git/octopus-check/backend.json") is not None
    # Reverting to original restores the exact matching pass.
    test.write_text(original)
    git(root, env, "add", "--", "tests/test_gate.py")
    assert backend_plan(root, env)["targets"] == []
    # Filtered PYTEST_ADDOPTS is rejected before dispatch and leaves the matching pass untouched.
    rejected_out = tmp_path / "rejected-addopts"
    rejected_addopts = subprocess.run(
        ["./scripts/check.sh", "--fresh", "--gate", "pytest", "--output", str(rejected_out)],
        cwd=root, env={**env, "PYTEST_ADDOPTS": "-k nonexistent"}, text=True, capture_output=True, timeout=30,
    )
    assert rejected_addopts.returncode == 1
    assert read_whole_gate_pass(root / ".git/octopus-check/backend.json") is not None
    # A matching --fresh run replaces the pass cleanly.
    res_fresh, row_fresh = backend_check(root, env, tmp_path / "fresh-ok", "--fresh")
    assert res_fresh.returncode == 0 and row_fresh["action"] == "run"


@pytest.mark.parametrize("event", ["publish", "reuse", "final-publish", "final-reuse", "final-skip", "attributes"])
def test_staged_finalization_rejects_late_index_and_attribute_changes(pytest_checkout, tmp_path, monkeypatch, event):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    test = root / "tests/test_gate.py"
    if event == "attributes":
        (root / "tests/fixture.txt").write_bytes(b"present\n")
    test.write_text("def test_staged(): pass\n")
    git(root, env, "add", "--", "tests")
    if event == "final-skip":
        commit_fixture(root, env)
        (root / "CHANGELOG.md").write_text("Documentation only\n")
        git(root, env, "add", "--", "CHANGELOG.md")

    def fake_native(gate, output, row, snapshot, save, targets, *_):
        if event == "attributes":
            (root / ".git/info/attributes").write_text("tests/fixture.txt text eol=crlf\n")
        (output / "pytest.xml").touch()
        (output / "pytest-execution.json").touch()
        row.update(status="passed", returncode=0, counts={"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0},
                   report=str(output / "pytest.xml"), execution_context=str(output / "pytest-execution.json"))
        row["evidence"] = runner.Evidence(row["report"])
        row["evidence"].read(Path(row["report"]))
        name = "tests/test_gate.py"
        return runner.NativeBackendResult(frozenset({name}), 1, {}, streams_complete=True)

    monkeypatch.setattr(runner, "run_native_backend", fake_native)
    gate = make_backend_gate(root)
    ledger = root / ".git/octopus-check/backend.json"
    prior = None
    if event in ("reuse", "final-reuse"):
        assert runner.run_checks(root, [gate], tmp_path / "local") == 0
        prior = ledger.read_bytes()

    real_atomic = runner.atomic_json

    def stage_late_edit():
        test.write_text("def test_changed(): assert False\n")
        git(root, env, "add", "--", "tests/test_gate.py")

    def save_with_late_edit(path, value, **options):
        if (event in ("final-publish", "final-reuse", "final-skip") and path.name == "results.json"
                and value["state"] == "complete" and value["success"]):
            stage_late_edit()
        if event == "publish" and path.name == "results.json" and value["state"] == "complete" and value["success"]:
            check = options["before_replace"]

            def before_replace():
                stage_late_edit()
                return check()

            options["before_replace"] = before_replace
        real_atomic(path, value, **options)
        if (event == "reuse" and path.name == "results.json" and value["state"] == "incomplete"
                and value["gates"][0].get("action") == "reuse" and not value["inputs_changed"]):
            stage_late_edit()

    monkeypatch.setattr(runner, "atomic_json", save_with_late_edit)
    out = tmp_path / "late"
    assert runner.run_checks(root, [gate], out, staged=True) == 1
    report = json.loads((out / "results.json").read_text())
    assert report["inputs_changed"] and not report["success"]
    assert report["changed_paths"] == ["tests/fixture.txt" if event == "attributes" else "tests/test_gate.py"]
    if event == "final-skip":
        assert report["gates"][0]["action"] == "skip" and not ledger.exists()
    elif prior is None:
        assert not ledger.exists()
    else:
        assert ledger.read_bytes() == prior


def test_unconfirmed_filter_retirement_keeps_index_and_stream_directories(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    (root / ".gitattributes").write_text("tests/test_gate.py text\n")
    git(root, env, "add", "--", ".gitattributes", "tests")
    retire = runner.GateChildren.retire

    def lose_confirmation(owner):
        retire(owner)  # Reap the real child before simulating a missing confirmation.
        if owner.process and owner.process.args[:2] == ["git", "checkout-index"]:
            owner.retirement_confirmed = False
            raise OSError("checkout retirement unconfirmed")

    monkeypatch.setattr(runner.GateChildren, "retire", lose_confirmation)
    output = tmp_path / "evidence"
    previous = runner.subreaper()
    try:
        assert runner.run_checks(root, [make_backend_gate(root)], output, staged=True) == 1
    finally:
        runner.subreaper(previous)
    report = json.loads((output / "results.json").read_text())
    assert not report["success"] and report["gates"][0]["evidence_error"] == "checkout retirement unconfirmed"
    assert not (root / ".git/octopus-check/backend.json").exists()
    runs = list((cache / "octopus-tests/check-tmp").glob("run-*"))
    assert len(runs) == 2 and all((path / ".lease").is_file() for path in runs)
    index, = [path for path in runs if (path / "index").is_file()]
    assert (index / "files/tests/test_gate.py").is_file()


def test_real_commit_guards_final_git_filter_on_cancel(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    counts, ready, release = (tmp_path / name for name in ("filter-count", "filter-ready", "filter-release"))
    filtr = tmp_path / "filter.py"
    filtr.write_text(f"""
import os, sys, time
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
    (root / "tests/test_gate.py").write_text("def test_pass(): pass\n")
    git(root, env, "config", "filter.fixture.smudge", shlex.join([sys.executable, str(filtr)]))
    git(root, env, "add", "--", ".gitattributes", "tests")
    command = install_check_commit_hook(root, env, "backend-evidence")
    output = tmp_path / "commit"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    cache = tmp_path / "cache"
    base = cache / "octopus-tests/check-tmp"
    hook_env = {**env, "OCTOPUS_PYTEST_OUTPUT": str(output), "TMPDIR": str(scratch), "XDG_CACHE_HOME": str(cache)}
    with subprocess.Popen(command, cwd=root, env=hook_env, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as git_process:
        try:
            until = time.monotonic() + 15
            while not ready.exists() and git_process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert ready.exists(), git_process.poll()
            pid = int(ready.read_text())
            index, = base.glob("run-*/index")
            assert index.is_file() and not list(scratch.iterdir())
            git_process.terminate()
            stdout, stderr = git_process.communicate(timeout=10)
            assert git_process.returncode, stdout + stderr
        finally:
            release.touch()
            if git_process.poll() is None:
                git_process.kill()
            git_process.communicate(timeout=30)

    assert not Path(f"/proc/{pid}").exists()
    assert not list(base.glob("run-*")) and not list(scratch.iterdir())
    report = json.loads((output / "results.json").read_text())
    assert not report["success"] and report["state"] == "interrupted"
    assert not (root / ".git/octopus-check/backend.json").exists()


def test_vitest_hook_reuses_staged_rejects_ignored_and_handles_drift(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    web = root / "web"
    (web / "source.local.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    with (root / ".gitignore").open("a") as ignore:
        ignore.write("\n/web/source.local.test.ts\n")
    git(root, env, "add", "--", ".gitignore", "web")
    commit_fixture(root, env)
    command = install_check_commit_hook(root, env, "vitest-evidence")

    # Stage a frontend test; ignored source.local.test.ts blocks the hook before running Vitest.
    (web / "eslint.config.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    git(root, env, "add", "--", "web/eslint.config.test.ts")
    out_ignored = tmp_path / "ignored"
    blocked = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_VITEST_OUTPUT": str(out_ignored)},
                             text=True, capture_output=True, timeout=25)
    assert blocked.returncode != 0
    frontend, tooling = json.loads((out_ignored / "results.json").read_text())["gates"]
    assert "web/source.local.test.ts" in frontend["reason"] and tooling["action"] == "skip"

    # Removing the ignored file lets --release publish and staged vitest reuse it with 0 Vitest runs.
    (web / "source.local.test.ts").unlink()
    warm_fe = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "vitest-frontend", "--output", str(tmp_path / "warm-fe")],
        cwd=root, env=env, text=True, capture_output=True, timeout=25,
    )
    assert warm_fe.returncode == 0, warm_fe.stdout + warm_fe.stderr
    out_ok = tmp_path / "ok"
    ok = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_VITEST_OUTPUT": str(out_ok)},
                        text=True, capture_output=True, timeout=25)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    receipt = json.loads((out_ok / "results.json").read_text())
    assert receipt["index"]["path"] == str(root / ".git/index") and receipt["inputs_changed"] is False
    frontend, tooling = receipt["gates"]
    assert (frontend["action"], tooling["action"]) == ("reuse", "skip")

    # Staged drift during an in-flight tooling hook fails the commit without publishing a pass.
    ready, release = tmp_path / "t-ready", tmp_path / "t-release"
    (web / "tests/smoke.test.ts").write_text(f"""
import {{ existsSync, writeFileSync }} from 'node:fs';
import {{ test }} from 'vitest';
test('hold', async () => {{
  writeFileSync({json.dumps(str(ready))}, '');
  while (!existsSync({json.dumps(str(release))})) await new Promise(r => setTimeout(r, 20));
}}, 10000);
""")
    git(root, env, "add", "--", "web/tests/smoke.test.ts")
    out_drift = tmp_path / "drift"
    with subprocess.Popen(command, cwd=root, env={**env, "OCTOPUS_VITEST_OUTPUT": str(out_drift)},
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            deadline = time.monotonic() + 12
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            (web / "src/smoke.test.ts").write_text((web / "src/smoke.test.ts").read_text() + "// mid-run\n")
            git(root, env, "add", "--", "web/src/smoke.test.ts")
        finally:
            release.touch()
            proc.communicate(timeout=20)
    drift_report = json.loads((out_drift / "results.json").read_text())
    assert proc.returncode != 0 and not drift_report["success"]
    assert "web/src/smoke.test.ts" in drift_report["changed_paths"]


# OpenAPI contracts check (working-tree & staged pre-commit hook)


def test_real_commit_reuses_both_suites_but_rechecks_owner_contract(vitest_checkout, contracts_template, tmp_path):
    root, env = vitest_checkout
    for folder in ("scripts", "server", "web/src/api"):
        shutil.copytree(contracts_template / folder, root / folder, dirs_exist_ok=True, symlinks=True)
    generator = root / "web/node_modules/.bin/openapi-typescript"
    generator.parent.mkdir()
    generator.symlink_to(PROJECT / "web/node_modules/.bin/openapi-typescript")
    package = root / "web/package.json"
    manifest = json.loads(package.read_text())
    scripts = json.loads((contracts_template / "web/package.json").read_text())["scripts"]
    manifest["scripts"]["generate:contracts"] = scripts["generate:contracts"]
    package.write_text(json.dumps(manifest))
    (root / "tests/test_gate.py").write_text("def test_green(): pass\n")
    # Give the fixture a schema field derived solely from the nested Owner module.
    owner = root / "server/sessions/owner.py"
    owner.parent.mkdir()
    owner.write_text("class SessionOwner:\n    field = 'original'\n")
    (root / "server/submission_models.py").write_text(
        "from pydantic import create_model\nfrom server.sessions.owner import SessionOwner\n"
        "Reply = create_model('Reply', **{SessionOwner.field: (str, ...)})\n"
    )
    git(root, env, "add", "--", "tests", "web", "scripts", "server")
    command = install_check_commit_hook(root, env, "contracts", "vitest-evidence", "backend-evidence")
    warm = subprocess.run(
        ["./scripts/check.sh", "--gate", "vitest", "--gate", "pytest", "--gate", "contracts",
         "--output", str(tmp_path / "warm")], cwd=root, env=env, text=True, capture_output=True, timeout=40,
    )
    assert warm.returncode == 0, warm.stdout + warm.stderr
    env.update(OCTOPUS_PYTEST_OUTPUT=str(tmp_path / "backend"), OCTOPUS_VITEST_OUTPUT=str(tmp_path / "vitest"))
    accepted = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=30)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "contracts.ts is in sync" in accepted.stdout + accepted.stderr
    for suite, ids in (("backend", ["pytest"]), ("vitest", ["vitest-frontend", "vitest-tooling"])):
        receipt = json.loads((tmp_path / suite / "results.json").read_text())
        assert receipt["success"] and receipt["inputs_changed"] is False
        assert [row["id"] for row in receipt["gates"]] == ids
        for row in receipt["gates"]:
            assert (row["action"], row["executed_files"], row["reused_files"]) == ("reuse", 0, 1)

    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, env=env)
    owner.write_text("class SessionOwner:\n    field = 'changed'\n")
    git(root, env, "add", "--", "server/sessions/owner.py")
    env.update(OCTOPUS_PYTEST_OUTPUT=str(tmp_path / "changed"), OCTOPUS_VITEST_OUTPUT=str(tmp_path / "unrelated"))
    blocked = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=30)
    assert blocked.returncode == 1 and "contracts.ts is STALE" in blocked.stdout + blocked.stderr
    assert "changed: string" in blocked.stdout + blocked.stderr
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, env=env) == head
    [backend] = json.loads((tmp_path / "changed/results.json").read_text())["gates"]
    assert backend["action"] == "run" and backend["status"] == "passed"
    projects = json.loads((tmp_path / "unrelated/results.json").read_text())["gates"]
    assert [gate["action"] for gate in projects] == ["skip", "skip"]


def test_working_tree_contract_check_source_isolation_and_failure_paths(contracts_checkout, tmp_path):
    root, env, _ = contracts_checkout
    contract = root / "web/src/api/contracts.ts"
    before = contract.read_bytes()
    model = root / "server/submission_models.py"

    # Imports current working-tree source directly without copying.
    probe = tmp_path / "schema-source"
    with model.open("a") as stream:
        stream.write("\nfrom os import environ\nfrom pathlib import Path\n"
                     "if 'SCHEMA_SOURCE_PROBE' in environ: Path(environ['SCHEMA_SOURCE_PROBE']).write_text(__file__)\n")
    r_ok = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env={**env, "SCHEMA_SOURCE_PROBE": str(probe)},
                          text=True, capture_output=True, timeout=15)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert Path(probe.read_text()) == model and contract.read_bytes() == before

    # Timestamp-identical .pyc cannot mask modified schema source.
    original_stat = model.stat()
    py_compile.compile(str(model), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    model.write_bytes(model.read_bytes().replace(b"original: str", b"modified: str"))
    os.utime(model, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    r_stale = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env, text=True, capture_output=True, timeout=15)
    assert r_stale.returncode == 1 and "contracts.ts is STALE" in r_stale.stderr and "modified: string" in r_stale.stderr

    # Bytecode without source is rejected.
    py_compile.compile(str(model), cfile=str(model.with_suffix(".pyc")), doraise=True)
    model.unlink()
    r_nosrc = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env, text=True, capture_output=True, timeout=15)
    assert r_nosrc.returncode == 1 and "No source for 'server.submission_models'" in r_nosrc.stderr

    # Missing generate:contracts command fails clearly.
    manifest = root / "web/package.json"
    pkg = json.loads(manifest.read_text())
    del pkg["scripts"]["generate:contracts"]
    manifest.write_text(json.dumps(pkg))
    r_nocmd = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env, text=True, capture_output=True, timeout=15)
    assert r_nocmd.returncode == 1 and "generate:contracts" in r_nocmd.stderr


def test_staged_contract_hook_checks_alternate_index_links_and_protects_worktree(contracts_checkout):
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

    # Unrelated commit skips contracts even with an unstaged broken extractor.
    (root / unrelated[0]).write_text("documentation only")
    git(root, env, "add", "--", unrelated[0])
    extractor = root / "scripts/staged_source.py"
    extractor_src = extractor.read_text()
    extractor.write_text("broken =\n")
    skip = commit_with_contracts(root, env)
    assert skip.returncode == 0 and "contracts.ts is in sync" not in skip.stdout + skip.stderr
    extractor.write_text(extractor_src)

    # Alternate GIT_INDEX_FILE uses staged resource bytes, ignoring unstaged edits.
    alternate = {**env, "GIT_INDEX_FILE": "alternate index", "EXPECT_STAGED_PROJECTION": "1"}
    git(root, alternate, "read-tree", "HEAD")
    (root / resource).write_text("staged_field")
    git(root, alternate, "add", "--", resource)
    generate()
    (root / resource).write_text("unstaged_field")
    blocked = commit_with_contracts(root, alternate)
    assert blocked.returncode == 1 and "staged_field: string" in blocked.stdout + blocked.stderr
    assert "unstaged_field" not in blocked.stdout + blocked.stderr
    git(root, alternate, "add", "--", "web/src/api/contracts.ts")
    accepted = commit_with_contracts(root, alternate)
    assert accepted.returncode == 0 and "contracts.ts is in sync" in accepted.stdout + accepted.stderr


def test_staged_contract_hook_rejects_escape_links_missing_inputs_and_intent_to_add(contracts_checkout):
    root, env, _ = contracts_checkout

    # Symlink escaping the snapshot is rejected.
    link = root / "server/field-name.txt"
    link.symlink_to("../../field-name.txt")
    git(root, env, "add", "--", "server/field-name.txt")
    r_esc = run_pre_commit(root, env, "--command", "contracts")
    assert r_esc.returncode == 1 and "links outside the snapshot: server/field-name.txt" in r_esc.stdout + r_esc.stderr
    git(root, env, "rm", "--cached", "-f", "--", "server/field-name.txt")
    link.unlink()

    # Intent-to-add files are excluded from the staged snapshot.
    dep = "server/future_dependency.py"
    (root / dep).write_text("# future\n")
    git(root, env, "add", "--intent-to-add", dep)
    with (root / "server/main.py").open("a") as stream:
        stream.write("\nimport server.future_dependency\n")
    git(root, env, "add", "server/main.py")
    r_ita = run_pre_commit(root, env, "--command", "contracts")
    assert r_ita.returncode == 1 and "No module named 'server.future_dependency'" in r_ita.stdout + r_ita.stderr
    git(root, env, "add", dep)
    r_ita_ok = run_pre_commit(root, env, "--command", "contracts")
    assert r_ita_ok.returncode == 0 and "contracts.ts is in sync" in r_ita_ok.stdout

    # Deleting a required staged input while keeping it on disk fails the hook.
    git(root, env, "rm", "--cached", "--", "web/package.json")
    r_del = run_pre_commit(root, {**env, "TMPDIR": str(root / "web")}, "--command", "contracts")
    assert r_del.returncode == 1 and "web/package.json is missing" in r_del.stdout + r_del.stderr


def test_contract_hook_preserves_worktree_under_formal_parent_and_local_git_settings(contracts_checkout):
    root, env, _ = contracts_checkout
    contract = root / "web/src/api/contracts.ts"
    original = contract.read_bytes()

    # Generator attempting to overwrite the working-tree contract cannot hide staleness.
    (root / "server/submission_models.py").write_text(
        "from pydantic import BaseModel\nclass Reply(BaseModel):\n    original: str\n    added_field: str\n"
    )
    with (root / "scripts/generate-contracts.sh").open("a") as stream:
        stream.write('\nif [[ "$output" != "$root/web/src/api/contracts.ts" ]]; then\n'
                     '  cp -- "$output" "$root/web/src/api/contracts.ts"\nfi\n')
    git(root, env, "add", "server/submission_models.py", "scripts/generate-contracts.sh")
    hook_env = {**env, "PYTHONPATH": str(PROJECT / "scripts/pytest_worker"),
                "OCTOPUS_FORMAL_PYTEST_ROOT": str(PROJECT), "TMPDIR": "."}
    git(root, env, "config", "core.autocrlf", "true")
    (root / ".gitattributes").write_text("scripts/generate-contracts.sh eol=crlf export-ignore\n")
    git(root, env, "add", ".gitattributes")
    blocked = run_pre_commit(root, hook_env, "--command", "contracts")
    assert blocked.returncode == 1 and "contracts.ts is STALE" in blocked.stdout + blocked.stderr
    assert "added_field" in blocked.stdout + blocked.stderr and contract.read_bytes() == original


def test_whole_gate_pass_rejects_legacy_corrupt_and_partial_edits(pytest_checkout, tmp_path):
    from scripts.backend_ledger import (
        WHOLE_GATE_VERSION,
        WholeGatePass,
        read_whole_gate_pass,
    )

    root, env = pytest_checkout
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    commit_fixture(root, env)
    inputs = backend_inputs(root, output=tmp_path / "out")

    ledger = tmp_path / "backend.json"
    assert read_whole_gate_pass(ledger) is None
    for payload in (
        "{",
        "[]",
        json.dumps({"version": 3, "head": inputs.git.head, "passed": {"tests/test_gate.py": "100644:a"}}),
        json.dumps({"version": 4, "head": inputs.git.head, "passed": dict(inputs.files), "files": sorted(inputs.files)}),
        json.dumps({"version": WHOLE_GATE_VERSION, "head": "not-hex", "inputs_sha256": "x", "env_key": "e",
                    "capabilities": {}, "files": ["tests/test_gate.py"], "nodes": 1, "report": "r", "proof": {}}),
        json.dumps({"version": WHOLE_GATE_VERSION, "head": inputs.git.head, "inputs_sha256": "x", "env_key": "e",
                    "capabilities": {"pidfd": "yes"}, "files": ["tests/test_gate.py"], "nodes": 1,
                    "report": "r", "proof": {}}),
        json.dumps({"version": WHOLE_GATE_VERSION, "head": inputs.git.head, "inputs_sha256": "x", "env_key": "e",
                    "capabilities": {}, "files": [], "nodes": 1, "report": "r", "proof": {}}),
        json.dumps({"version": WHOLE_GATE_VERSION, "head": inputs.git.head, "inputs_sha256": "x", "env_key": "e",
                    "capabilities": {}, "files": ["tests/test_gate.py"], "nodes": True, "report": "r", "proof": {}}),
    ):
        ledger.write_text(payload)
        assert read_whole_gate_pass(ledger) is None, payload

    valid = WholeGatePass(
        head=inputs.git.head,
        inputs_sha256=backend_environment_inputs.json_digest(inputs.files),
        env_key="env-1",
        capabilities={"pidfd": True},
        files=tuple(sorted(k for k in inputs.files if k.startswith("tests/"))),
        nodes=2,
        report=str(tmp_path / "pytest.xml"),
        proof={"artifacts": {}, "settled": "abc"},
        counts={"total": 2, "passed": 2, "failed": 0, "errors": 0, "skipped": 0},
    )
    ledger.write_text(json.dumps(valid.as_json()))
    loaded = read_whole_gate_pass(ledger)
    assert loaded == valid
    assert loaded.matches(inputs, "env-1", {"pidfd": True}) == (True, "all backend inputs covered")
    assert loaded.matches(inputs, "env-2", {"pidfd": True})[0] is False
    assert loaded.matches(inputs, "env-1", {"pidfd": False})[0] is False
    (root / "tests/test_peer.py").write_text("def test_peer(): assert True\n")
    edited = backend_inputs(root, output=tmp_path / "out")
    assert loaded.matches(edited, "env-1", {"pidfd": True}) == (False, "backend inputs changed")


@pytest.mark.parametrize("mode", ["--staged-backend", "--staged-vitest"])
@pytest.mark.parametrize("case", ["hidden", "denied", "vanished", "exited", "unwatchable", "reused"])
def test_staged_checks_require_a_watch_only_after_identifying_git(monkeypatch, capsys, tmp_path, mode, case):
    from scripts import backend_staged

    output = tmp_path / "checks"
    monkeypatch.setattr(sys, "argv", ["check", mode, "--output", str(output)])
    real_open = Path.open
    pidfd_open = os.pidfd_open
    dispatched = []
    opened = []

    def hide_parent(self, *args, **kwargs):
        if self == Path(f"/proc/{git_process.pid}/stat"):
            raise PermissionError("hidepid")
        return real_open(self, *args, **kwargs)

    def watch(pid):
        assert pid == git_process.pid and case != "hidden"
        if case == "denied":
            raise PermissionError("permission denied")
        if case == "vanished":
            raise ProcessLookupError("no such process")
        if case == "reused":
            # Reap the identified Git, then model pidfd_open resolving the
            # number to another live process without forcing kernel PID reuse.
            git_process.communicate(timeout=3)
            opened.append(pidfd_open(os.getpid()))
            return opened[-1]
        # Like an exited process's pidfd, a pipe at EOF is immediately readable.
        read, write = os.pipe()
        os.close(write)
        opened.append(read)
        return read

    def dispatch(*args, **kwargs):
        dispatched.append(kwargs["caller"])
        return 0

    def reject_watch(*args):
        raise ValueError("filedescriptor out of range in select()")

    monkeypatch.setattr(backend_staged, "detach_hook_runner", lambda: pytest.fail("unexpected detach"))
    monkeypatch.setattr(runner, "run_checks", dispatch)
    try:
        with subprocess.Popen(["git", "hash-object", "--stdin"], stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL) as git_process:
            if case == "unwatchable":
                monkeypatch.setattr(runner.select, "select", reject_watch)
            if case == "hidden":
                monkeypatch.setattr(Path, "open", hide_parent)
            monkeypatch.setattr(os, "pidfd_open", watch)
            monkeypatch.setattr(os, "getppid", lambda: git_process.pid)
            code = runner.main()
        if case == "hidden":
            assert code == 0 and dispatched == [None]
        else:
            assert code == (128 + signal.SIGTERM if case == "exited" else 1)
            assert not dispatched and not output.exists()
            error = capsys.readouterr().err.lower()
            reason = {"denied": "permission denied", "unwatchable": "out of range"}.get(case, "exited")
            assert "git" in error and reason in error
        assert len(opened) == int(case in {"exited", "unwatchable", "reused"})
    finally:
        for fd in opened:
            try:
                os.fstat(fd)
            except OSError:
                pass
            else:
                os.close(fd)
                pytest.fail("Git watch descriptor leaked")
