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
from scripts.backend_ledger import Ledger, read_ledger
from scripts.backend_pytest import TestCase as PytestCase
from scripts.backend_pytest import (
    native_cases,
    native_worker_inputs,
    validate_execution,
)
from scripts.contract_inputs import HOOK_PATHS, SNAPSHOT_PATHS
from tests.check_fixtures import (
    PROJECT,
    active_failures,
    assert_only_failure_added,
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
        ("pyproject.toml", {"ruff", "mypy", "contracts"}),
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


def test_lefthook_and_contract_inputs_declare_expected_patterns():
    config = yaml.safe_load((PROJECT / "lefthook.yml").read_text())["pre-commit"]["commands"]
    assert set(config) >= {"ruff", "mypy", "eslint", "tsc", "vitest-evidence", "backend-evidence", "docs-index", "contracts"}
    assert config["eslint"]["glob"] == config["tsc"]["glob"]
    for required in (
        "web/release-entry-assets.mjs", "web/bun.lock", "web/patches/*.patch",
        "tests/fixtures/codex-file-change-result.json", "tests/fixtures/wiki-command-cases.json",
        "tests/fixtures/legacy-message-extension.json",
        "server/app_agent_client.js", "lefthook.yml", "scripts/toolchain-env.sh",
    ):
        assert required in config["eslint"]["glob"]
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
    selected = {"tests/test_gate.py"}
    baseline = backend_inputs(root, output=tmp_path / "baseline").shared_key(selected, "same-env")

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
    assert (local.shared_key(selected, "same-env") != baseline) is relevant
    git(root, env, "add", "-A", "--", "web/tests")
    staged = backend_inputs(root, output=tmp_path / "staged", all_gates=True)
    assert bool(staged.git.staged & staged.git.indexed_inputs(root, backend_uses_path)) is relevant
    assert (staged.for_ledger().shared_key(selected, "same-env") != baseline) is relevant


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


def test_cross_head_selection_is_independent_of_local_edits(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    first, second = "tests/test_gate.py", "tests/test_other.py"
    original = "def test_one(): pass\n"
    (root / first).write_text(original)
    (root / second).write_text("def test_two(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)

    def snapshot():
        return backend_inputs(root, output=tmp_path / "out")

    before = snapshot()
    ledger = Ledger(before.git.head, "", {first, second}, {name: before.files[name] for name in (first, second)})
    (root / "notes.md").touch()
    git(root, env, "add", "--", "notes.md")
    commit_fixture(root, env)
    assert ledger.pending(root, snapshot())[1] == ()
    (root / second).write_text("def test_local(): pass\n")
    assert ledger.pending(root, snapshot())[1] == (second,)
    git(root, env, "restore", "--", second)
    (root / first).write_text("def test_new_revision(): pass\n")
    git(root, env, "add", "--", first)
    commit_fixture(root, env)
    (root / "untracked.md").touch()
    assert ledger.pending(root, snapshot())[1] == ("tests/",)
    # Even reverting the changed file locally cannot conceal a revision switch.
    (root / first).write_text(original)
    (root / second).write_text("def test_local(): pass\n")
    git(root, env, "add", "--", second)
    assert ledger.pending(root, snapshot())[1] == ("tests/",)


@pytest.mark.parametrize("rename", [False, True])
def test_committing_a_verified_removal_preserves_selection(pytest_checkout, tmp_path, rename):
    root, env = pytest_checkout
    first, second, moved = "tests/test_gate.py", "tests/test_other.py", "tests/test_moved.py"
    original = (root / first).read_bytes()
    (root / second).write_text("def test_other(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)

    def snapshot():
        return backend_inputs(root, output=tmp_path / "out")

    def coverage(inputs, files):
        return Ledger(inputs.git.head, inputs.shared_key(files, "env"), files,
                      {name: inputs.files[name] for name in files})

    prior = coverage(snapshot(), {first, second})
    if rename:
        git(root, env, "mv", "--", first, moved)
    else:
        git(root, env, "rm", "--", first)
    verified = coverage(snapshot(), {second, moved} if rename else {second})
    commit_fixture(root, env)
    current = snapshot()
    assert verified.matches_shared_inputs(current, "env")
    assert verified.pending(root, current)[1] == ()
    (root / second).write_text("def test_edited(): pass\n")
    assert verified.pending(root, snapshot())[1] == (second,)
    # Restore the pre-commit layout locally. Its old coverage cannot conceal
    # the removal in HEAD, even when every worktree file matches that record.
    if rename:
        (root / moved).unlink()
    (root / second).write_text("def test_other(): pass\n")
    (root / first).write_bytes(original)
    restored = snapshot()
    assert prior.matches_shared_inputs(restored, "env")
    assert prior.pending(root, restored)[1] == ("tests/",)


def test_local_restore_of_shared_input_cannot_hide_a_revision_switch(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    shared = root / "tests/conftest.py"
    shared.write_text("# old fixture\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    before = backend_inputs(root, output=tmp_path / "out")
    name = "tests/test_gate.py"
    ledger = Ledger(before.git.head, before.shared_key({name}, "env"), {name}, {name: before.files[name]})
    shared.write_text("# new fixture\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    shared.write_text("# old fixture\n")
    current = backend_inputs(root, output=tmp_path / "out")
    assert ledger.matches_shared_inputs(current, "env")
    assert ledger.pending(root, current)[1] == ("tests/",)


def test_cross_head_converted_content_is_not_identified_by_its_clean_blob(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    name = "tests/test_gate.py"
    (root / ".gitattributes").write_text(f"{name} text eol=crlf\n")
    (root / name).write_bytes(b"def test_first(): pass\r\n")
    git(root, env, "add", "--", ".gitattributes", name)
    before = backend_inputs(root, output=tmp_path / "out")
    ledger = Ledger(before.git.head, "", {name}, {name: before.files[name]})
    commit_fixture(root, env)
    (root / name).write_bytes(b"def test_second(): pass\r\n")
    assert ledger.pending(root, backend_inputs(root, output=tmp_path / "out"))[1] == ("tests/",)


def test_only_independent_cases_can_be_supplemented_after_cold_publication(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    case = "tests/test_session_fork.py"
    peer = "tests/test_codex_app_server_fork.py"
    helper = "tests/session_fork_support.py"
    subprocess_target = "tests/test_account_setup.py"
    selected = {case, peer, subprocess_target, "tests/test_service_layout.py"}
    for name in (*selected, helper):
        (root / name).touch()
    (root / subprocess_target).write_text("def test_compete(): pass\n")
    git(root, env, "add", "--", "tests")
    output = tmp_path / "evidence"
    initial = backend_inputs(root, output=output, all_gates=True).for_ledger()
    ledger = Ledger(initial.git.head, initial.shared_key(selected, "env"), selected,
                    {name: initial.files[name] for name in selected})

    (root / case).write_text("# independent case fix\n")
    edited = backend_inputs(root, output=output)
    assert ledger.matches_shared_inputs(edited, "env")
    assert ledger.pending(root, edited)[1] == (case,)

    (root / case).write_text("")
    (root / helper).write_text("# shared fixture fix\n")
    assert not ledger.matches_shared_inputs(backend_inputs(root, output=output), "env")

    (root / helper).write_text("")
    (root / subprocess_target).write_text("def test_renamed(): pass\n")
    assert not ledger.matches_shared_inputs(backend_inputs(root, output=output), "env")


def test_backend_ledger_rules_and_invalidation_seams(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    (root / "tests/test_gate.py").write_text("def test_one(): pass\n")
    (root / "tests/test_other.py").write_text("def test_two(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)

    calls: list[tuple[str, ...]] = []
    outcomes: list[set[str]] = []

    def fake_native(gate, output, row, snapshot, save, targets, *_):
        calls.append(targets)
        (output / f"{gate.id}.xml").touch()
        (output / f"{gate.id}-execution.json").touch()
        row.update(status="passed", returncode=0, counts={"total": 2, "passed": 2, "failed": 0, "errors": 0, "skipped": 0},
                   report=str(output / f"{gate.id}.xml"), execution_context=str(output / f"{gate.id}-execution.json"))
        row["evidence"] = runner.Evidence(row["report"])
        row["evidence"].read(Path(row["report"]))
        files = {"tests/test_gate.py", "tests/test_other.py"} if targets == ("tests/",) else set(targets)
        if outcomes:
            files = outcomes.pop(0)
        selection = {name: runner.FileSelection(snapshot.files[name], [name + "::test_ok"]) for name in files}
        return runner.NativeBackendResult(selection, {}, can_reuse_files=True, streams_complete=True)

    monkeypatch.setattr(runner, "run_native_backend", fake_native)
    gate = make_backend_gate(root)
    ledger_path = root / ".git/octopus-check/backend.json"

    # Incompatible ledger version triggers a fresh full run.
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text('{"version": 99}')
    assert read_ledger(ledger_path) is None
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

    # New test-case import is rejected before supplementing.
    (root / "tests/test_gate.py").write_text("from tests.test_other import test_two\ndef test_v2(): test_two()\n")
    assert runner.run_checks(root, [gate], tmp_path / "bad-import") == 1
    bad_gate = json.loads((tmp_path / "bad-import/results.json").read_text())["gates"][0]
    assert "tests.test_other:test_two" in bad_gate["reason"]
    assert len(calls) == 3

    # Incremental file losing its last selected test triggers pytest-rebuild.
    (root / "tests/test_gate.py").write_text("import pytest\n@pytest.mark.real\ndef test_live(): pass\n")
    outcomes.extend([set(), {"tests/test_other.py"}])
    assert runner.run_checks(root, [gate], tmp_path / "live-only") == 0
    assert calls[-2:] == [("tests/test_gate.py",), ("tests/",)]
    rebuilt = json.loads((tmp_path / "live-only/results.json").read_text())["gates"][0]
    assert rebuilt["reason"] == "an incremental file no longer has selected tests"
    assert list(json.loads(ledger_path.read_text())["sources"]) == [str(tmp_path / "live-only/pytest-rebuild.xml")]
    # Subsequent edit to the unselected live file invalidates shared inputs.
    (root / "tests/test_gate.py").write_text("import pytest\n@pytest.mark.real\ndef test_live(): assert True\n")
    outcomes.append({"tests/test_other.py"})
    assert runner.run_checks(root, [gate], tmp_path / "live-edit") == 0
    assert json.loads((tmp_path / "live-edit/results.json").read_text())["gates"][0]["reason"] == "shared backend inputs changed"

    # Ledger publication failure preserves pass with cache_warning; next run supplements.
    (root / "tests/test_other.py").write_text("def test_two_b(): pass\n")
    real_atomic = runner.atomic_json

    def fail_ledger_publish(path, value, **kwargs):
        if path.name == "backend.json" and "tests/test_other.py" in value["passed"]:
            raise OSError("unwritable ledger")
        return real_atomic(path, value, **kwargs)

    monkeypatch.setattr(runner, "atomic_json", fail_ledger_publish)
    assert runner.run_checks(root, [gate], tmp_path / "pub-fail") == 0
    pub_row = json.loads((tmp_path / "pub-fail/results.json").read_text())["gates"][0]
    assert pub_row["cache_warning"]
    monkeypatch.setattr(runner, "atomic_json", real_atomic)
    assert runner.run_checks(root, [gate], tmp_path / "pub-retry") == 0
    retry_row = json.loads((tmp_path / "pub-retry/results.json").read_text())["gates"][0]
    assert (retry_row["action"], retry_row["executed_files"]) == ("supplement", 1)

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
    assert not json.loads(ledger_path.read_text())["passed"]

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
    changed = check("edit", [a])
    junit = Path(original["report"])
    data = junit.read_bytes()
    junit.write_bytes(data.replace(b"test_ok", b"test_no"))
    assert junit.stat().st_size == len(data) and junit.read_bytes() != data
    rebuilt = check("replaced", [b, c])
    read = Path.read_bytes
    reads = []

    def count_reads(path):
        reads.append(path)
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", count_reads)
        hit = check("hit", [])
    assert set(hit["sources"]) == {changed["report"], rebuilt["report"]}
    assert reads.count(Path(rebuilt["report"])) == 1
    (tmp_path / "hit/results.json").unlink()
    (tmp_path / "first/results.json").unlink()
    check("direct", [])
    Path(changed["execution_context"]).unlink()
    check("missing", [a])
    ledger = root / ".git/octopus-check/backend.json"
    saved = json.loads(ledger.read_text())
    del saved["sources"][rebuilt["report"]]["proof"]
    ledger.write_text(json.dumps(saved))
    check("unknown", [b, c])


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


@pytest.mark.parametrize("phase", ["read", "reuse", "supplement"])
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
        if phase == "supplement":
            peer.write_text("def test_edited(): pass\n")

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
    failure = active_failures(json.loads(ledger.read_text()))["tests/test_gate.py"]
    assert (latest / "pytest.xml").is_file()
    a, b = ("tests/test_gate.py::test_gate[" + value + "]" for value in ("A", "B"))
    assert [Path(path).parent for path in failure["phase_reports"][a]["call"]] == [first, latest]
    assert [Path(path).parent for path in failure["phase_reports"][b]["call"]] == [other]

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
    assert not json.loads(ledger.read_text())["failed"]
    assert (first / "pytest.xml").exists() and (other / "pytest.xml").exists() and not latest.exists()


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
    ("os._exit(17)", "workers did not finish normally"),
    ("assert False", "shared backend inputs changed"),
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
    if failure == "assert False":
        assert_only_failure_added(ledger, before, row)
    else:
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
    assert plan["reused_files"] == [] and plan["reason"] == "no usable backend ledger"
    assert plan["ledger_head"] is plan["recorded_passes"] is plan["shared_inputs_match"] is None
    assert plan["reusable_count"] == 0 and plan["latest_failure"] is None
    assert not marker.exists() and not (root / ".git/octopus-check").exists()
    assert (index.stat().st_ino, index.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_backend_plan_distinguishes_the_active_passes_from_a_later_blocker(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    source.write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests")
    commit_fixture(root, env)
    first, _ = backend_check(root, env, tmp_path / "first")
    assert first.returncode == 0, first.stdout + first.stderr
    ledger = root / ".git/octopus-check/backend.json"
    head = json.loads(ledger.read_bytes())["head"]
    assert head
    source.write_text("import subprocess, sys\ndef test_child():\n"
                      "    subprocess.run([sys.executable, '-c', 'pass', 'PRIVATE_ARG'], cwd='.', check=True)\n"
                      "    assert False\n")
    git(root, env, "add", "tests")
    commit_fixture(root, env)
    changed = {**env, "PYTHONHASHSEED": "41"}
    for label in ("failure", "retry"):
        output = tmp_path / label
        result, row = backend_check(root, changed, output)
        assert result.returncode == 1 and row["reuse_blocker"] == "unknown write scope"

    def artifacts():
        return {p: (p.stat().st_mtime_ns, p.read_bytes())
                for p in [ledger, root / ".git/index", *output.rglob("*")] if p.is_file()}

    before = artifacts()
    plan = backend_plan(root, changed)
    assert plan["ledger_head"] == head and plan["recorded_passes"] == 1
    assert plan["shared_inputs_match"] is False and plan["reusable_count"] == 0
    assert plan["latest_failure"] == {
        "report": row["report"], "reuse_blocker": "unknown write scope", "write_reasons": ["command mismatch"],
    }
    assert "PRIVATE_ARG" not in json.dumps(plan)
    assert backend_plan(root, env)["latest_failure"] is None
    assert artifacts() == before
    for name in ("pytest-execution-worker-events.jsonl", "pytest-execution-timing.jsonl", "pytest-execution-failures.jsonl"):
        stream = output / name
        original = stream.read_bytes()
        stream.unlink()
        assert backend_plan(root, changed)["latest_failure"] is None
        if "worker-events" in name:
            foreign = (tmp_path / "failure" / name).read_bytes()
            assert original and original != foreign
            stream.write_bytes(foreign)
            assert backend_plan(root, changed)["latest_failure"] is None
            events = [json.loads(line) for line in original.splitlines()]
            events[0]["skipped_collectors"] = [["tests/test_gate.py", ["tests/test_gate.py", 1, "skip"]]]
            stream.write_text("".join(json.dumps(event) + "\n" for event in events))
            assert backend_plan(root, changed)["latest_failure"] is None
        stream.write_bytes(original + b"{}\n")
        assert backend_plan(root, changed)["latest_failure"] is None
        stream.write_bytes(original)
        assert backend_plan(root, changed)["latest_failure"] == plan["latest_failure"]
    damaged = json.loads((output / "results.json").read_bytes())
    damaged["gates"][0]["reuse_blocker"] = "teardown failed"
    (output / "results.json").write_text(json.dumps(damaged))
    assert backend_plan(root, changed)["latest_failure"] is None
    (output / "results.json").write_text("{}")
    assert backend_plan(root, changed)["latest_failure"] is None


def test_backend_plan_uses_dispatch_order_and_forgets_a_blocker_after_a_crash(
    pytest_checkout, tmp_path, check_backend, monkeypatch,
):
    root, _ = pytest_checkout
    mode = tmp_path / "mode"
    (root / "tests/test_gate.py").write_text(f"""
import os
from pathlib import Path
mode = Path({str(mode)!r})
def test_first():
    assert mode.read_text() != 'first'
def test_second():
    if mode.read_text() == 'crash':
        os._exit(7)
    assert mode.read_text() != 'second'
""")
    lock = runner.ledger_lock

    def let_other_writer_go_first(path, caller):
        # The outer runner has published its start time but not acquired
        # backend.lock. Let the newer runner execute and settle first.
        monkeypatch.setattr(runner, "ledger_lock", lock)
        mode.write_text("first")
        old = check_backend("first", 1)
        assert old["failed_nodes"] == ["tests/test_gate.py::test_first"]
        mode.write_text("second")
        return lock(path, caller)

    monkeypatch.setattr(runner, "ledger_lock", let_other_writer_go_first)
    new = check_backend("second", 1)
    assert new["failed_nodes"] == ["tests/test_gate.py::test_second"]
    gate = make_backend_gate(root)
    before = runner.backend_plan(gate)
    assert before["latest_failure"]["report"] == new["report"]
    mode.write_text("crash")
    row = check_backend("crash", 1)
    assert "workers did not finish normally" in row["evidence_error"]
    after = runner.backend_plan(gate)
    assert after["latest_failure"] is None
    assert after["targets"] == before["targets"] and after["gaps"] == before["gaps"]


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
        assert backend_plan(root, env)["targets"] == [name]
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


@pytest.mark.parametrize("entry", ["plan", "delivery"])
def test_cancel_backend_plan_retires_filter_and_removes_probes(pytest_checkout, tmp_path, entry):
    root, env = pytest_checkout
    command = ["./scripts/check.sh", "--gate", "pytest", "--plan"]
    if entry == "delivery":
        (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
        cold, _ = backend_check(root, env, tmp_path / "cold", "--release")
        assert cold.returncode == 1
        # Verification samples the live tree before consuming the supplied receipts.
        command = [".venv/bin/python", "-B", "-X", "pycache_prefix=/dev/null", "-m", "scripts.backend_delivery",
                   str(tmp_path / "cold/results.json"), "plan.json", "supplement/results.json"]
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
        assert waiting["reused_files"] == waiting["sources"] == []
    hit = backend_plan(root, env)
    assert hit["targets"] == [] and hit["nodes"] == 1
    assert hit["reused_files"] == ["tests/test_gate.py"] and hit["sources"] == [row["report"]]
    assert artifacts() == before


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
    assert restored["targets"] == ["tests/"] and restored["changed_paths"]["shared"] is None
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
    assert execution["targets"] == ["tests/test_gate.py"]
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


def test_backend_plan_explains_mixed_gaps_before_staged_execution(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    a, b, c = "tests/test_gate.py", "tests/test_changed.py", "tests/test_ok.py"
    for name in (b, c):
        (root / name).write_text("def test_ok(): pass\n")
    first, failed = backend_check(root, env, tmp_path / "first")
    assert first.returncode == 1 and failed["counts"]["failed"] == 1
    (root / b).write_text("def test_changed(): pass\n")
    git(root, env, "add", "tests")
    plan = backend_plan(root, env)
    assert plan["targets"] == [b, a] and plan["reused_files"] == [c]
    assert plan["recorded_passes"] == 2 and plan["reusable_count"] == 1
    assert plan["shared_inputs_match"] is True
    assert plan["latest_failure"] == {"report": failed["report"], "reuse_blocker": None, "write_reasons": []}
    assert plan["gaps"]["failures"] == [a] and plan["changed_paths"]["selection"] == [b]
    assert plan["nodes"] is None and "collection" in plan["pending_checks"]
    result, second = backend_check(root, env, tmp_path / "second", staged=True)
    assert result.returncode == 1 and second["reused_files"] == 1
    assert json.loads(Path(second["execution_context"]).read_text())["targets"] == plan["targets"]

    Path(failed["report"]).unlink()
    missing = backend_plan(root, env)
    assert missing["targets"] == [a, c] and missing["reused_files"] == [b]
    assert missing["gaps"]["evidence"] == [c] and missing["sources"] == [second["report"]]
    assert missing["nodes"] == 4


# Real git commit backend hook: reuse, supplement, rejection & cancel


def test_real_commit_backend_hook_reuses_supplements_and_rejects_partial_staging(pytest_checkout, tmp_path):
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

    # Staging the full edit supplements automatically and commits.
    git(root, env, "add", "--", "tests/test_gate.py")
    out_supp = tmp_path / "commit-supplement"
    committed = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(out_supp)},
                               text=True, capture_output=True, timeout=30)
    assert committed.returncode == 0, committed.stdout + committed.stderr
    receipt = json.loads((out_supp / "results.json").read_text())
    assert receipt["index"]["path"] == str(root / ".git/index") and receipt["inputs_changed"] is False
    [supp_gate] = receipt["gates"]
    assert (supp_gate["action"], supp_gate["executed_files"]) == ("supplement", 1)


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
    assert json.loads((output / "results.json").read_text())["state"] == "interrupted"

    # Reverting to the previously passing version still requires rerunning the revoked file.
    test.write_text(original)
    ledger = read_ledger(root / ".git/octopus-check/backend.json")
    assert ledger is not None
    assert "tests/test_gate.py" not in ledger.passed and "tests/test_other.py" in ledger.passed
    assert ledger.pending(root, backend_inputs(root, output=tmp_path / "after-revert"))[1] == ("tests/test_gate.py",)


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
        selection = {name: runner.FileSelection(snapshot.files[name], [name + "::test_staged"])}
        return runner.NativeBackendResult(selection, {}, can_reuse_files=True, streams_complete=True)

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
