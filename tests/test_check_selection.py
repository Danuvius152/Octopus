"""Check backend capabilities, collection changes and recovery after interruption."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts import check_runner as runner
from tests.check_fixtures import (
    backend_check,
    git,
    make_backend_gate,
    run_diagnostics,
)
from tests.check_fixtures import check_backend as check_backend
from tests.check_fixtures import hook_env as hook_env
from tests.check_fixtures import pytest_checkout as pytest_checkout
from tests.check_fixtures import pytest_template as pytest_template

pytestmark = pytest.mark.gate_selftest

# Backend ledger rules, validation seams & native pytest representatives


def test_formal_backend_rejects_an_unclassified_skip_and_retests_only_its_file(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    unavailable = tmp_path / "unavailable"
    unavailable.touch()
    (root / "tests/test_gate.py").write_text(f"""
import pytest
from pathlib import Path

def test_requirement():
    if Path({str(unavailable)!r}).exists():
        pytest.skip("undeclared requirement")
""")
    (root / "tests/test_other.py").write_text(
        "import pytest\n@pytest.mark.parametrize('value', range(5))\ndef test_ok(value): pass\n"
    )
    result, gate = backend_check(root, env, tmp_path / "missing")
    assert gate["returncode"] == 0 and gate["counts"]["passed"] == 5 and gate["counts"]["skipped"] == 1
    assert result.returncode == 1 and gate["status"] == "failed"
    [gap] = gate["coverage_gaps"]
    assert (gap["file"], gap["nodeid"], gap["phase"], gap["worker"], gap["category"]) == (
        "tests/test_gate.py", "tests/test_gate.py::test_requirement", "call", "gw0", "unknown",
    )
    unavailable.unlink()
    result, gate = backend_check(root, env, tmp_path / "recovered")
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(Path(gate["execution_context"]).read_text())["targets"] == ["tests/"]
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("run", 2, 0)
    assert gate["counts"]["passed"] == 6
    assert not gate.get("retest_passed_files")


def test_release_keeps_each_skipped_collector_pending_across_staged_recovery(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    unavailable = tmp_path / "offline"
    unavailable.touch()
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path
import pytest
def check():
    if Path({str(unavailable)!r}).exists():
        pytest.skip('unavailable', allow_module_level=True)
""")
    missing = ["tests/test_first.py", "tests/test_second.py"]
    for name in missing:
        (root / name).write_text("from conftest import check\ncheck()\ndef test_back(): pass\n")
    git(root, env, "add", "tests")
    gates = [make_backend_gate(root)]
    assert runner.run_checks(root, gates, tmp_path / "cold", cold=True, publish_ledger=True) == 1
    [row] = json.loads((tmp_path / "cold/results.json").read_text())["gates"]
    assert not row["evidence_error"] and row["returncode"] == 0, row
    assert sorted((gap["file"], gap["worker"]) for gap in row["coverage_gaps"]) == [
        (name, worker) for name in missing for worker in ("gw0", "gw1")
    ]
    assert len(ET.parse(row["report"]).findall(".//skipped")) == 1
    detail = json.loads(Path(row["execution_context"]).read_text())
    events = [json.loads(line) for line in (tmp_path / "cold/pytest-execution-worker-events.jsonl").read_text().splitlines()]
    wrong = {**detail, "collection_skips": [["", "tests.unrelated"]]}
    with pytest.raises(ValueError, match="collection skips disagree"):
        runner.verify_skips(wrong, events, {}, {})
    events[0]["skipped_collectors"].pop()
    with pytest.raises(ValueError, match="inconsistent pytest worker collection skips"):
        runner.verify_skips(detail, events, {}, {})
    unavailable.unlink()
    assert runner.run_checks(root, gates, tmp_path / "staged", staged=True) == 0
    [row] = json.loads((tmp_path / "staged/results.json").read_text())["gates"]
    assert json.loads(Path(row["execution_context"]).read_text())["targets"] == ["tests/"]
    assert (row["action"], row["executed_files"], row["reused_files"]) == ("run", 3, 0)
    assert row["counts"]["passed"] == 3
    assert runner.run_checks(root, gates, tmp_path / "local") == 0
    [row] = json.loads((tmp_path / "local/results.json").read_text())["gates"]
    assert row["action"] == "reuse" and row["reused_files"] == 3


@pytest.mark.parametrize("conflict", [False, True])
def test_empty_collection_reports_skipped_file_and_compares_workers(pytest_checkout, tmp_path, monkeypatch, conflict):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    (root / "tests/test_gate.py").write_text(f"""
import os, pytest
message = os.environ['PYTEST_XDIST_WORKER'] if {conflict} else 'unavailable'
pytest.skip(message, allow_module_level=True)
""")
    assert runner.run_checks(root, [make_backend_gate(root)], tmp_path / "out") == 1
    [row] = json.loads((tmp_path / "out/results.json").read_text())["gates"]
    assert row["returncode"] == 5
    assert {gap["file"] for gap in row["coverage_gaps"]} == {"tests/test_gate.py"}
    if conflict:
        assert "collection skips disagree" in row["evidence_error"]
    else:
        assert not row["evidence_error"] and row["counts"]["total"] == 0


def test_declared_capabilities_report_native_phase_and_preserve_diagnostic_exit(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    fixture_capabilities(root, """
for code in ("mount", "pidfd", "tmpfs", "reftable"):
    REQUIREMENTS[code] = replace(REQUIREMENTS[code], available=lambda: False)
for code in ("high-fd", "search-only", "no-search"):
    REQUIREMENTS[code] = replace(REQUIREMENTS[code], available=lambda: True)
""")
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    (root / "tests/test_antigravity_acp_questions.py").write_text("""
import pytest
from scripts.pytest_capabilities import require
@pytest.fixture
def private_mount(): require("mount")
def test_mount(private_mount): pass
""")
    (root / "tests/test_harness_core.py").write_text("""
from scripts.pytest_capabilities import require
def test_pidfd(): require("pidfd")
""")
    (root / "tests/test_fork_helpers.py").write_text("""
from scripts.pytest_capabilities import require
def test_git(): require("reftable")
""")
    (root / "tests/test_check_runner.py").write_text("""
import pytest
from scripts.pytest_capabilities import reason
pytest.skip(reason("tmpfs"), allow_module_level=True)
""")
    diagnostic = tmp_path / "diag.json"
    result = run_diagnostics(root, env, diagnostic, "-m", "pytest", "tests/", "-n", "0")
    assert result.returncode == 0, result.stdout + result.stderr
    expected = {("mount", "setup"), ("pidfd", "call"), ("tmpfs", "collection"), ("reftable", "call")}
    assert {(s["code"], s["phase"]) for s in json.loads(diagnostic.read_text())["skip_reports"]} == expected
    result, row = backend_check(root, env, tmp_path / "missing")
    assert result.returncode == 1 and row["returncode"] == 0 and not row["evidence_error"], row
    assert {(g["code"], g["phase"]) for g in row["coverage_gaps"] if g["category"] == "required"} == expected


def fixture_capabilities(root, source):
    support = root / "scripts/pytest_capabilities.py"
    before, entry, after = support.read_text().partition('if __name__ == "__main__":')
    assert entry
    support.write_text(before + "from dataclasses import replace\n" + source + "\n" + entry + after)


@pytest.mark.parametrize("change", ["add", "remove"])
def test_combined_gate_preserves_initial_capability_scope(pytest_checkout, tmp_path, monkeypatch, change):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    fixture_capabilities(root, 'REQUIREMENTS["tmpfs"] = replace(REQUIREMENTS["tmpfs"], available=lambda: True)')
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    name = "tests/test_check_runner.py"
    test = "def test_consumer(): pass\n"
    if change == "remove":
        (root / name).write_text(test)
    operation = "unlink()" if change == "remove" else f"write_text({test!r})"
    edit = runner.Gate("prepare", "prepare", (sys.executable, "-c", f"from pathlib import Path; Path({name!r}).{operation}"),
                       root, "fixture")
    output = tmp_path / change
    assert runner.run_checks(root, [edit, make_backend_gate(root)], output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["state"] == "complete" and report["exit_code"] == 1 and not report["success"]
    assert report["inputs_changed"] and report["changed_paths"] == [name]
    row = report["gates"][1]
    assert row["returncode"] == 0 and row["status"] == "passed" and row["settled"]
    assert f"Verification inputs changed during execution: {name}" in report["blockers"]["pytest"]
    assert ("tmpfs" in row["capabilities"]) == (change == "add")


@pytest.mark.parametrize(("change", "action"), [("none", "reuse"), ("edit", "run"), ("add", "run")])
def test_combined_gate_revokes_transient_capability_hit(pytest_checkout, tmp_path, monkeypatch, change, action):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    name = "tests/test_check_runner.py"
    if change != "add":
        (root / name).write_text("def test_consumer(): pass\n")
    (root / "tests/test_gate.py").write_text("def test_other(): pass\n")
    backend = make_backend_gate(root)
    fixture_capabilities(root, 'REQUIREMENTS["tmpfs"] = replace(REQUIREMENTS["tmpfs"], available=lambda: True)')
    assert runner.run_checks(root, [backend], tmp_path / "seed") == 0

    command = "pass" if change == "none" else f"from pathlib import Path; Path({name!r}).write_text('def test_edited(): pass')"
    prepare = runner.Gate("prepare", "prepare", (sys.executable, "-c", command), root, "fixture")
    samples = iter([False, True, True, False])
    probe = runner.capability_inputs

    def transient(*args):
        observed = probe(*args)
        available = next(samples)
        return {"tmpfs": available} if "tmpfs" in observed else {}

    with monkeypatch.context() as patch:
        patch.setattr(runner, "capability_inputs", transient)
        assert runner.run_checks(root, [prepare, backend], tmp_path / "combined") == 1
    assert not list(samples)
    report = json.loads((tmp_path / "combined/results.json").read_text())
    assert report["state"] == "complete" and report["inputs_changed"] is True
    assert "Verification environment changed during execution" in report["evidence_errors"]
    row = report["gates"][1]
    assert row["settled"] and row["inputs_changed"] is False
    assert row["status"] == "passed" and row["action"] == action
    reasons = report["blockers"]["pytest"]
    assert reasons.count("Verification environment changed during execution") == 1
    if change != "none":
        assert f"Verification inputs changed during execution: {name}" in reasons
    ledger = root / ".git/octopus-check/backend.json"
    assert not ledger.exists()
    assert runner.run_checks(root, [backend], tmp_path / "restored") == 0
    [restored] = json.loads((tmp_path / "restored/results.json").read_text())["gates"]
    assert (restored["action"], restored["executed_files"], restored["reused_files"]) == ("run", 2, 0)
    assert json.loads(Path(restored["execution_context"]).read_text())["targets"] == ["tests/"]


@pytest.mark.parametrize("change", ["remove", "edit", "add", "environment"])
def test_combined_gate_records_transient_backend_scope(pytest_checkout, tmp_path, monkeypatch, change):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    marker = tmp_path / "different-env"
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "other" if marker.exists() else "fixed")
    blocked = tmp_path / "blocked"
    fixture_capabilities(root, f"""
REQUIREMENTS["tmpfs"] = replace(REQUIREMENTS["tmpfs"], available=lambda: not Path({str(blocked)!r}).exists())
""")
    name = "tests/test_check_runner.py"
    consumer = root / name
    seed = "def test_original(): pass\n"
    (root / "tests/test_gate.py").write_text("def test_other(): pass\n")
    frontend = "web/src/check.ts"
    (root / frontend).parent.mkdir(parents=True, exist_ok=True)
    (root / frontend).write_text("export {}\n")
    if change != "remove":
        consumer.write_text(seed)
    backend = make_backend_gate(root)
    assert runner.run_checks(root, [backend], tmp_path / "seed") == 0
    ledger = root / ".git/octopus-check/backend.json"
    before = ledger.read_bytes()

    target = marker if change == "environment" else consumer
    if change == "remove":
        blocked.touch()
    if change == "add":
        consumer.unlink()
    else:
        target.write_text("def test_new(): pass\n")

    def switch(label, content):
        operation = "unlink()" if content is None else f"write_text({content!r})"
        code = f"from pathlib import Path; Path({str(target)!r}).{operation}"
        return runner.Gate(label, label, (sys.executable, "-c", code), root, "fixture")

    prepare = switch("prepare", seed if change in {"edit", "add"} else None)
    restore = switch("restore", None if change == "add" else target.read_text())
    output = tmp_path / "combined"
    assert runner.run_checks(root, [prepare, backend, restore], output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["state"] == "complete" and report["inputs_changed"] is True
    assert report["gates"][1]["action"] == "reuse" and report["gates"][2]["status"] == "passed"
    if change == "environment":
        assert "Verification environment changed during execution" in report["evidence_errors"]
    else:
        assert report["changed_paths"] == [name]
    assert ledger.read_bytes() == before
    if change in {"remove", "edit"}:
        blocked.unlink(missing_ok=True)
        assert runner.run_checks(root, [backend], tmp_path / "restored") == 0
        [row] = json.loads((tmp_path / "restored/results.json").read_text())["gates"]
        execution = json.loads(Path(row["execution_context"]).read_text())
        if change == "remove":
            assert execution["targets"] == ["tests/"] and row["executed_files"] == 2
        else:
            assert execution["targets"] == ["tests/"] and row["executed_files"] == 2 and row["reused_files"] == 0
        # The combined snapshot also includes inputs outside backend coverage.
        other = runner.Gate("other", "other", (sys.executable, "-c", "pass"), root, "fixture", source_files=(frontend,))
        assert runner.run_checks(root, [other, backend], tmp_path / "hit") == 0
        stable = json.loads((tmp_path / "hit/results.json").read_text())
        assert stable["inputs_changed"] is False
        hit = stable["gates"][1]
        assert hit["action"] == "reuse" and hit["reused_files"] == 2


def fixture_storage(root, tmp_path, failure=None):
    fixture_capabilities(root, f"""
from unittest.mock import patch
from scripts import check_temp
base = Path({str(tmp_path)!r})
blocked = base / "blocked"
original = tempfile.TemporaryDirectory
remove = shutil.rmtree
def directory(*, dir):
    assert dir == Path("/dev/shm")
    if blocked.exists():
        raise PermissionError("read-only mount")
    return original(dir=base, prefix='outer-')
def deny(path, *args, **kwargs):
    if {failure!r} and Path(path).name.startswith({'run-' if failure == 'private' else 'outer-'!r}):
        raise PermissionError('fixture deletion failed')
    return remove(path, *args, **kwargs)
def storage():
    with (patch.object(check_temp, "require_tmpfs_capacity", lambda path: None),
          patch.object(check_temp, "temp_base", lambda mount: base / "private"),
          patch.object(tempfile, "TemporaryDirectory", directory), patch.object(shutil, "rmtree", deny)):
        return tmpfs_available()
REQUIREMENTS["tmpfs"] = replace(REQUIREMENTS["tmpfs"], available=storage)
REQUIREMENTS["pidfd"] = replace(REQUIREMENTS["pidfd"], available=lambda: not blocked.exists())
""")


@pytest.mark.parametrize("failure", ["private", "outer"])
def test_tmpfs_probe_cleanup_is_an_error_not_a_skip(pytest_checkout, tmp_path, failure):
    root, env = pytest_checkout
    fixture_storage(root, tmp_path, failure)
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    (root / "tests/test_check_runner.py").write_text(
        "from scripts.pytest_capabilities import require\ndef test_storage(): require('tmpfs')\n"
    )
    diagnostic = tmp_path / "diagnostic.json"
    result = run_diagnostics(root, env, diagnostic, "-m", "pytest", "tests/", "-n", "0")
    assert result.returncode == 1 and "fixture deletion failed" in result.stdout
    detail = json.loads(diagnostic.read_text())
    assert not detail["skip_reports"] and detail["failures"][0]["phase"] == "call"
    result, row = backend_check(root, env, tmp_path / "formal")
    assert result.returncode == 1 and "fixture deletion failed" in row["evidence_error"]
    assert not (root / ".git/octopus-check/backend.json").exists()


def test_staged_hit_rechecks_hard_limit_and_restores_only_the_affected_file(pytest_checkout, tmp_path):
    import resource

    root, env = pytest_checkout
    name = "tests/test_antigravity_steering.py"
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    real_limit = hard == resource.RLIM_INFINITY or hard >= 1026
    reduced = tmp_path / "low-limit"
    fixture_capabilities(root, f"""
for code in ("mount", "pidfd"):
    REQUIREMENTS[code] = replace(REQUIREMENTS[code], available=lambda: True)
if not {real_limit}:
    resource.getrlimit = lambda which: (1024, 1024 if Path({str(reduced)!r}).exists() else 1026)
""")
    (root / name).write_text(
        "from scripts.pytest_capabilities import require\ndef test_high(): require('high-fd')\n"
    )
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests", "scripts")
    result, _ = backend_check(root, env, tmp_path / "seed")
    assert result.returncode == 0, result.stdout + result.stderr
    out = tmp_path / "low"
    # Lower only the child hard limit. On hosts already below the threshold
    # the isolated fixture supplies both samples instead.
    if real_limit:
        result = subprocess.run([
            sys.executable, "-c", "import os, resource, sys; resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024)); "
            "os.execv(sys.argv[1], sys.argv[1:])", "./scripts/check.sh", "--staged-backend", "--output", str(out),
        ], cwd=root, env=env, capture_output=True, text=True, timeout=30)
    else:
        reduced.touch()
        result, _ = backend_check(root, env, out, staged=True)
        reduced.unlink()
    [row] = json.loads((out / "results.json").read_text())["gates"]
    assert result.returncode == 1 and row["returncode"] == 0, row
    assert row["action"] == "run" and row["executed_files"] == 2 and row["reused_files"] == 0
    [gap] = row["coverage_gaps"]
    assert (gap["file"], gap["code"], gap["phase"], gap["category"]) == (name, "high-fd", "call", "required")
    result, row = backend_check(root, env, tmp_path / "recovered")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (row["action"], row["executed_files"], row["reused_files"]) == ("reuse", 0, 2)
    assert not row.get("retest_report")


def test_degraded_pidfd_and_unwritable_tmpfs_invalidate_only_consumers(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    blocked = tmp_path / "blocked"
    fixture_storage(root, tmp_path)
    consumers = ["tests/test_agents_api.py", "tests/test_bg_tasks.py", "tests/test_check_runner.py"]
    for name in [*consumers[:2], "tests/test_gate.py"]:
        (root / name).write_text("def test_ok(): pass\n")
    (root / "tests/test_check_runner.py").write_text("""
import pytest
from scripts.pytest_capabilities import REQUIREMENTS, reason
if not REQUIREMENTS["tmpfs"].available():
    pytest.skip(reason("tmpfs"), allow_module_level=True)
def test_storage(): pass
""")
    gates = [make_backend_gate(root)]
    assert runner.run_checks(root, gates, tmp_path / "seed") == 0
    assert runner.backend_plan(gates[0])["nodes"] == 4
    blocked.touch()
    plan = runner.backend_plan(gates[0])
    assert plan["targets"] == ["tests/"] and plan["nodes"] is None
    assert runner.run_checks(root, gates, tmp_path / "blocked-run") == 1
    [row] = json.loads((tmp_path / "blocked-run/results.json").read_text())["gates"]
    assert any(gap["code"] == "tmpfs" and gap["phase"] == "collection" for gap in row["coverage_gaps"])
    assert sorted((gap["file"], gap["code"]) for gap in row["coverage_gaps"]) == [
        (name, "tmpfs" if name.endswith("check_runner.py") else "pidfd") for name in consumers
    ]
    blocked.unlink()
    assert runner.run_checks(root, gates, tmp_path / "restored") == 0
    [row] = json.loads((tmp_path / "restored/results.json").read_text())["gates"]
    assert (row["action"], row["executed_files"], row["reused_files"]) == ("reuse", 0, 4)


def test_platform_exclusions_require_the_declared_condition_and_node(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    support = root / "scripts/pytest_capabilities.py"
    # The fixture's platform lacks procfs until the flag is removed.
    flag = tmp_path / "no-procfs"
    flag.touch()
    support.write_text(support.read_text().replace('lambda: sys.platform == "linux"', f'lambda: not Path({str(flag)!r}).exists()'))
    (root / "tests/test_gate.py").write_text("def test_one(): pass\ndef test_two(): pass\n")
    (root / "tests/test_foundation_review_boundaries.py").write_text("""
import pytest
from scripts.pytest_capabilities import reason
@pytest.mark.parametrize('i', [1, 2])
@pytest.mark.skip(reason=reason('linux-procfs'))
def test_zombie_leader_with_a_live_thread_is_not_a_retired_group(i): pass
""")
    result, row = backend_check(root, env, tmp_path / "excluded")
    assert result.returncode == 0, row
    assert row["counts"]["passed"] == 2 and row["counts"]["skipped"] == 2
    assert len(row["platform_exclusions"]) == 2 and not row["coverage_gaps"]
    flag.unlink()
    result, row = backend_check(root, env, tmp_path / "conflict")
    assert result.returncode == 1 and row["reused_files"] == 0
    assert [gap["category"] for gap in row["coverage_gaps"]] == ["conflict", "conflict"]


def test_linux_procfs_capability_covers_both_declared_tests_only():
    from scripts.pytest_capabilities import classify, reason

    skip_msg = reason("linux-procfs")
    assert classify(
        "tests/test_foundation_review_boundaries.py::test_zombie_leader_with_a_live_thread_is_not_a_retired_group",
        "setup", skip_msg,
    ) == ("platform", "linux-procfs")
    assert classify(
        "tests/test_harness_start_retirement.py::test_group_exit_accepts_only_exited_members_then_an_empty_group",
        "setup", skip_msg,
    ) == ("platform", "linux-procfs")
    assert classify(
        "tests/test_harness_start_retirement.py::test_unrelated_case",
        "setup", skip_msg,
    ) == ("conflict", "linux-procfs")


def test_gap_does_not_close_an_earlier_assertion(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    state = tmp_path / "state"
    (root / "tests/test_other.py").write_text("def test_ok(): pass\n")
    (root / "tests/test_gate.py").write_text(f"""
from pathlib import Path
import pytest
state = Path({str(state)!r}).read_text()
@pytest.mark.xfail(condition=state == 'xfail', reason="expected only in the xfail round")
def test_assertion(): assert state not in ('first', 'xfail')
@pytest.fixture
def need():
    if state == 'gap': pytest.skip("missing fixture")
def test_other(need): pass
""")
    gates = [make_backend_gate(root)]
    state.write_text("first")
    assert runner.run_checks(root, gates, tmp_path / "first") == 1
    [first] = json.loads((tmp_path / "first/results.json").read_text())["gates"]
    assert first["failed_nodes"] == ["tests/test_gate.py::test_assertion"]
    assert first["first_failure"]["phase"] == "call" and first["counts"]["failed"] == 1
    assert first["counts"]["errors"] == 0
    state.write_text("gap")
    assert runner.run_checks(root, gates, tmp_path / "gap", cold=True, publish_ledger=True) == 1
    [row] = json.loads((tmp_path / "gap/results.json").read_text())["gates"]
    assert row["returncode"] == 0 and row["counts"]["passed"] == 2 and row["counts"]["skipped"] == 1
    assert row["coverage_gaps"][0]["phase"] == "setup" and not row.get("retest_report")
    assert not (root / ".git/octopus-check/backend.json").exists()
    state.write_text("restored")
    assert runner.run_checks(root, gates, tmp_path / "restored") == 0
    [row] = json.loads((tmp_path / "restored/results.json").read_text())["gates"]
    assert (row["action"], row["executed_files"], row["reused_files"]) == ("run", 2, 0)


@pytest.mark.parametrize("fault", ["stop", "write", "cleanup", "none"])
def test_release_capability_drift_is_fatal_and_revocation_obeys_stop(pytest_checkout, tmp_path, monkeypatch, fault):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    state = tmp_path / "control"
    state.mkdir()
    monkeypatch.setenv("OCTOPUS_TARGETED_CHECK_DIR", str(state))
    ledger = root / ".git/octopus-check/backend.json"
    (root / "tests/test_gate.py").write_text("def test_other(): pass\n")
    (root / "tests/test_bg_tasks.py").write_text("def test_consumer(): pass\n")
    gates = [make_backend_gate(root)]
    monkeypatch.setattr(runner, "capability_inputs", lambda *_: {"pidfd": True})
    assert runner.run_checks(root, gates, tmp_path / "seed") == 0
    before = ledger.stat().st_ino, ledger.read_bytes()
    output = tmp_path / "release"
    summary = output / "results.json"

    def lose_pidfd_under_lock(*_):
        if not (output / "pytest-execution.json").exists():
            return {"pidfd": True}
        with ledger.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if fault == "cleanup":
                    raise ValueError("fixture capability probe cleanup failed")
                if fault == "stop":
                    with (state / "dispatch.lock").open("a") as dispatch:
                        fcntl.flock(dispatch, fcntl.LOCK_EX)
                        (state / "stop").touch()
                return {"pidfd": False}
        return {"pidfd": True}

    unlink = Path.unlink

    def reject_revocation(self, missing_ok=False):
        if self == ledger and fault == "write":
            raise OSError("cannot revoke passing file")
        return unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(runner, "capability_inputs", lose_pidfd_under_lock)
    monkeypatch.setattr(Path, "unlink", reject_revocation)
    expected = 143 if fault == "stop" else 1
    assert runner.run_checks(root, gates, output, cold=True, publish_ledger=True) == expected
    report = json.loads(summary.read_text())
    [row] = report["gates"]
    assert not report["success"] and report["exit_code"] == expected
    if fault == "write":
        assert row["returncode"] is None and "cannot revoke passing file" in row["evidence_error"]
        assert (ledger.stat().st_ino, ledger.read_bytes()) == before
        return
    assert row["returncode"] == 0 and not ledger.exists()
    if fault == "cleanup":
        assert report["inputs_changed"] is None and "probe cleanup failed" in report["evidence_errors"][-1]
    else:
        assert report["inputs_changed"] is True and "environment changed" in row["evidence_error"]


def test_strict_xpass_is_a_real_failure_alongside_a_teardown_skip(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (root / "tests/test_gate.py").write_text("""
import pytest
@pytest.fixture
def cleanup():
    yield
    pytest.skip("unconfirmed cleanup")
def test_cleanup(cleanup): pass
@pytest.mark.xfail(strict=True)
def test_strict(): pass
""")
    assert runner.run_checks(root, [make_backend_gate(root)], tmp_path / "strict") == 1
    [row] = json.loads((tmp_path / "strict/results.json").read_text())["gates"]
    assert row["returncode"] == 1 and row["failed_nodes"] == ["tests/test_gate.py::test_strict"]
    assert row["coverage_gaps"][0]["phase"] == "teardown" and not row["evidence_error"]


@pytest.mark.parametrize("fault", ["first", "expanded", "unknown", "write"])
def test_backend_recovers_after_interrupted_revocation(pytest_checkout, tmp_path, fault):
    root, env = pytest_checkout
    a, b, c = "tests/test_gate.py", "tests/test_bg_tasks.py", "tests/test_other.py"
    trigger = tmp_path / "trigger-degrade"
    changed = tmp_path / "pidfd-unavailable"
    (root / a).write_text(
        f"from pathlib import Path\ndef test_changed():\n"
        f"    if Path({str(trigger)!r}).exists():\n"
        f"        Path({str(changed)!r}).touch()\n"
    )
    for name in (b, c):
        (root / name).write_text("def test_ok(): pass\n")
    fixture_capabilities(root, f"""
REQUIREMENTS["pidfd"] = replace(REQUIREMENTS["pidfd"], available=lambda: not Path({str(changed)!r}).exists())
""")
    output = tmp_path / "interrupted"
    ledger = root / ".git/octopus-check/backend.json"
    preload = tmp_path / "preload"
    preload.mkdir()
    # Fault pre-dispatch revocation or post-run publication under the real runner.
    (preload / "sitecustomize.py").write_text(f"""
import os, signal, sys
from pathlib import Path
if "scripts.check_runner" in sys.orig_argv and {str(output)!r} in sys.orig_argv:
    sync, unlink = os.fsync, Path.unlink
    ledger = Path({str(ledger)!r})
    def sync_directory(fd):
        sync(fd)
        if {fault!r} == "first" and Path(f"/proc/self/fd/{{fd}}").resolve() == ledger.parent:
            os.kill(os.getpid(), signal.SIGKILL)
        if ({fault!r} == "unknown" and Path({str(changed)!r}).exists()
                and Path(f"/proc/self/fd/{{fd}}").resolve() == ledger.parent):
            os.kill(os.getpid(), signal.SIGKILL)
    def unlink_ledger(self, missing_ok=False):
        if self == ledger and {fault!r} == "write":
            Path.unlink = unlink
            raise OSError("fixture additional revocation failed")
        return unlink(self, missing_ok=missing_ok)
    os.fsync, Path.unlink = sync_directory, unlink_ledger
""")
    env["PYTHONPATH"] = os.pathsep.join(map(str, (preload, root)))
    result, _ = backend_check(root, env, tmp_path / "seed")
    assert result.returncode == 0, result.stdout + result.stderr
    trigger.touch()
    result, row = backend_check(root, env, output, "--fresh")
    if fault == "write":
        assert result.returncode == 1, result.stdout + result.stderr
        assert row["returncode"] is None and "additional revocation failed" in row["evidence_error"]
        assert ledger.exists()
    elif fault == "first":
        assert result.returncode == -signal.SIGKILL, result.stdout + result.stderr
        assert not ledger.exists() and not (output / "pytest-execution.json").exists()
        assert json.loads((output / "results.json").read_text())["state"] == "incomplete"
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert not ledger.exists() and row["retired"] and row["returncode"] == 0
        assert changed.exists() and json.loads((output / "pytest-execution.json").read_text())["targets"] == ["tests/"]
        changed.unlink()
    trigger.unlink()
    if fault == "expanded":
        (root / b).write_text("def test_restored(): pass\n")
    if fault == "unknown":
        output.rename(tmp_path / "unavailable")
    args = ["--fresh"] if fault == "unknown" else []
    result, row = backend_check(root, env, tmp_path / "recovery", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    if fault == "write":
        assert (row["action"], row["executed_files"], row["reused_files"]) == ("reuse", 0, 3)
    else:
        actual = json.loads(Path(row["execution_context"]).read_text())["phases"]
        assert {node.partition("::")[0] for node in actual} == {a, b, c}
        assert row["reused_files"] == 0
