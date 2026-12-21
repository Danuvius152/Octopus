"""Check backend capabilities, collection changes and recovery after interruption."""

from __future__ import annotations

import errno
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
from scripts.backend_ledger import read_ledger
from tests.check_fixtures import (
    active_failures,
    assert_only_failure_added,
    backend_check,
    git,
    make_backend_gate,
    observe_results,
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
    assert json.loads(Path(gate["execution_context"]).read_text())["targets"] == ["tests/test_gate.py"]
    assert gate["reused_files"] == 1 and gate["counts"]["passed"] == 1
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
    assert json.loads(Path(row["execution_context"]).read_text())["targets"] == missing
    assert row["reused_files"] == 1 and row["counts"]["passed"] == 2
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
    (root / "tests/test_antigravity_steering.py").write_text("""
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


@pytest.mark.parametrize(("change", "action"), [("none", "reuse"), ("edit", "supplement"), ("add", "run")])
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
    ledger = json.loads((root / ".git/octopus-check/backend.json").read_text())
    assert set(ledger["passed"]) == {"tests/test_gate.py"}
    assert runner.run_checks(root, [backend], tmp_path / "restored") == 0
    [restored] = json.loads((tmp_path / "restored/results.json").read_text())["gates"]
    assert restored["reused_files"] == 1
    assert json.loads(Path(restored["execution_context"]).read_text())["targets"] == [name]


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
            # A file outside the original collection requires discovery.
            assert execution["targets"] == ["tests/"] and row["executed_files"] == 2
        else:
            assert execution["targets"] == [name] and row["reused_files"] == 1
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
    assert row["action"] == "supplement" and row["reused_files"] == 1
    [gap] = row["coverage_gaps"]
    assert (gap["file"], gap["code"], gap["phase"], gap["category"]) == (name, "high-fd", "call", "required")
    result, row = backend_check(root, env, tmp_path / "recovered")
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(Path(row["execution_context"]).read_text())["targets"] == [name]
    assert row["reused_files"] == 1 and not row.get("retest_report")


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
    assert list(plan["targets"]) == consumers and plan["nodes"] is None
    assert runner.run_checks(root, gates, tmp_path / "blocked-run") == 1
    [row] = json.loads((tmp_path / "blocked-run/results.json").read_text())["gates"]
    assert any(gap["code"] == "tmpfs" and gap["phase"] == "collection" for gap in row["coverage_gaps"])
    assert sorted((gap["file"], gap["code"]) for gap in row["coverage_gaps"]) == [
        (name, "tmpfs" if name.endswith("check_runner.py") else "pidfd") for name in consumers
    ]
    blocked.unlink()
    assert runner.run_checks(root, gates, tmp_path / "restored") == 0
    [row] = json.loads((tmp_path / "restored/results.json").read_text())["gates"]
    assert row["reused_files"] == 1 and json.loads(Path(row["execution_context"]).read_text())["targets"] == consumers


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
    assert result.returncode == 1 and row["reused_files"] == 1
    assert [gap["category"] for gap in row["coverage_gaps"]] == ["conflict", "conflict"]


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
    state.write_text("xfail")
    assert runner.run_checks(root, gates, tmp_path / "xfail") == 1
    [row] = json.loads((tmp_path / "xfail/results.json").read_text())["gates"]
    assert row["returncode"] == 0 and row["counts"]["skipped"] == 1 and not row["coverage_gaps"]
    assert ET.parse(row["report"]).find(".//skipped").get("type") == "pytest.xfail"
    assert "did not pass previously failing nodes" in row["evidence_error"]
    state.write_text("restored")
    assert runner.run_checks(root, gates, tmp_path / "restored") == 0
    [row] = json.loads((tmp_path / "restored/results.json").read_text())["gates"]
    assert json.loads(Path(row["retest_report"]).read_text())["tests/test_gate.py"]["report"] == first["report"]


def test_skipped_collector_and_changing_failures_keep_their_own_scope_and_reports(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    state = tmp_path / "phase"
    (root / "tests/test_gate.py").write_text(f"""
import pytest
from pathlib import Path
@pytest.mark.parametrize('value', ['first', 'second'])
def test_case(value): assert value != Path({str(state)!r}).read_text()
""")
    (root / "tests/test_missing.py").write_text(f"""
import pytest
from pathlib import Path
if Path({str(state)!r}).read_text() != 'green':
    pytest.skip('unavailable', allow_module_level=True)
def test_unblocked(): pass
""")
    (root / "tests/test_other.py").write_text("def test_independent(): pass\n")
    reports = {}
    for phase in ("first", "second", "green"):
        state.write_text(phase)
        output = tmp_path / phase
        assert runner.run_checks(root, [make_backend_gate(root)], output) == int(phase != "green")
        [row] = json.loads((output / "results.json").read_text())["gates"]
        assert not row["evidence_error"] and not row.get("rebuild_reason")
        if phase != "first":
            assert row["reused_files"] == 1
            assert json.loads(Path(row["execution_context"]).read_text())["targets"] == [
                "tests/test_gate.py", "tests/test_missing.py",
            ]
        if phase != "green":
            [failed] = row["failed_nodes"]
            assert failed.endswith(f"[{phase}]")
            reports[failed] = {"call": [row["report"]]}
        else:
            retest = json.loads(Path(row["retest_report"]).read_text())
            assert retest["tests/test_gate.py"]["phase_reports"] == reports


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

    replace = os.replace

    def reject_revocation(source, target):
        if target == ledger and fault == "write":
            raise OSError("cannot revoke passing file")
        return replace(source, target)

    monkeypatch.setattr(runner, "capability_inputs", lose_pidfd_under_lock)
    monkeypatch.setattr(os, "replace", reject_revocation)
    expected = 143 if fault == "stop" else 1
    assert runner.run_checks(root, gates, output, cold=True, publish_ledger=True) == expected
    report = json.loads(summary.read_text())
    [row] = report["gates"]
    assert not report["success"] and report["exit_code"] == expected
    if fault == "write":
        assert row["returncode"] is None and "cannot revoke passing file" in row["evidence_error"]
        assert (ledger.stat().st_ino, ledger.read_bytes()) == before
        return
    assert row["returncode"] == 0 and not json.loads(ledger.read_text())["passed"]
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


@pytest.mark.parametrize("staged,scenario", [
    (False, "call"), (True, "pure"), (False, "collection-skip"), (True, "teardown"), (True, "scan"),
])
def test_backend_rebuild_keeps_first_failure(pytest_checkout, tmp_path, monkeypatch, staged, scenario):
    root, env = pytest_checkout
    fails = scenario != "pure"
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    a, b = "tests/test_other.py", "tests/test_gate.py"
    for name in (a, b):
        (root / name).write_text("def test_ok(): pass\n")
    gate = make_backend_gate(root)

    def check(label, staged, expected):
        git(root, env, "add", "tests")
        output = tmp_path / label
        assert runner.run_checks(root, [gate], output, staged=staged) == expected
        [row] = json.loads((output / "results.json").read_text())["gates"]
        return row, json.loads(Path(row["execution_context"]).read_text())

    check("seed", staged, 0)
    blocked = tmp_path / "collection-disabled"
    if scenario == "collection-skip":
        blocked.touch()
    (root / a).write_text(f"""
from pathlib import Path
import pytest
if Path({str(blocked)!r}).exists():
    pytest.skip("unavailable", allow_module_level=True)
@pytest.mark.real
def test_live(): assert False
""")
    (root / b).write_text(f"""
from pathlib import Path
import pytest

def fail_once():
    flag = Path({str(tmp_path / 'once')!r})
    if {fails} and not flag.exists():
        flag.touch()
        assert False

@pytest.fixture
def cleanup():
    yield
    if {scenario == "teardown"}:
        fail_once()

values = ["a"] if {scenario == "scan"} else []
if not Path({str(tmp_path / 'short')!r}).exists():
    values.append("x::y")

@pytest.mark.parametrize("value", values)
def test_retry(value, cleanup):
    if value == "x::y" and {scenario != "teardown"}:
        fail_once()
""")
    node = b + "::test_retry[x::y]"
    if scenario == "scan":
        git(root, env, "add", "tests")
        fault_output = tmp_path / "scan-fault"
        with monkeypatch.context() as fault:
            fail_selection_scan(fault, root / ".git/octopus-check")
            assert runner.run_checks(root, [gate], fault_output, staged=staged) == 1
        [rejected] = json.loads((fault_output / "results.json").read_text())["gates"]
        assert "fixture selection scan failure" in rejected["evidence_error"]
        assert not (tmp_path / "once").exists()
        assert rejected["returncode"] is None and rejected["execution_context"] is None
        assert not (fault_output / "pytest.xml").exists()
    first, detail = check("first", staged, int(fails))
    assert first["rebuild_reason"] and (tmp_path / "first/pytest.xml").exists()
    if fails:
        assert first["returncode"] == 1 and not first["evidence_error"]
        assert first["first_failure"]["phase"] == ("teardown" if scenario == "teardown" else "call")
        if scenario == "teardown":
            assert first["counts"]["errors"] == 1 and ET.parse(first["report"]).find(".//error") is not None
        assert first["failed_nodes"] == [node] and Path(first["failure_log"]).is_file()
        assert detail["targets"] == sorted([a, b])
        assert not (tmp_path / "first/pytest-rebuild.xml").exists()
        if scenario == "scan":
            short = tmp_path / "short"
            short.touch()
            pending, retry = check("missing", not staged, 1)
            assert pending["returncode"] == 0 and node in pending["evidence_error"]
            assert retry["targets"] == ["tests/"] and pending["rebuild_reason"] == first["rebuild_reason"]
            saved = json.loads((root / ".git/octopus-check/backend.json").read_text())
            assert not saved["passed"] and active_failures(saved)[b]["report"] == first["report"]
            short.unlink()
        if scenario == "collection-skip":
            pending, retry = check("blocked", not staged, 1)
            assert "collection" in pending["evidence_error"] and retry["collection_skips"]
            assert retry["targets"] == ["tests/"] and not pending.get("retest_report")
            saved = json.loads((root / ".git/octopus-check/backend.json").read_text())
            assert not saved["passed"] and saved["selection"][a]["nodes"] == [a + "::test_ok"]
            assert active_failures(saved)[b]["report"] == first["report"]
            blocked.unlink()
        rebuilt, detail = check("explicit", not staged, 0)
        assert json.loads(Path(rebuilt["retest_report"]).read_text())[b]["report"] == first["report"]
    else:
        assert Path(first["report"]).name == "pytest-rebuild.xml"
        assert json.loads((tmp_path / "first/pytest-execution.json").read_text())["targets"] == sorted([a, b])
    expected = [b + "::test_retry[a]", node] if scenario == "scan" else [node]
    assert detail["targets"] == ["tests/"] and list(detail["collections"].values()) == [expected]
    assert set(detail["phases"]) == set(expected)
    assert [item["outcome"] for item in detail["phases"][node]] == ["passed"] * 3
    assert json.loads((root / ".git/octopus-check/backend.json").read_text())["files"] == [b]


@pytest.mark.parametrize("change", ["removed", "local", "staged", "release"])
def test_shrinking_selection_conflict_preserves_concurrent_failure(
    pytest_checkout, tmp_path, check_backend, monkeypatch, change,
):
    root, env = pytest_checkout
    a, b = "tests/test_other.py", "tests/test_gate.py"
    ledger = root / ".git/octopus-check/backend.json"
    flag = tmp_path / "phase"
    (root / a).write_text(f"""
from pathlib import Path
import pytest
phase = Path({str(flag)!r}).read_text()
@pytest.mark.parametrize("value", ["a"] if phase == "conflict" else ["a", "b"])
def test_other(value):
    assert phase != "seed" or value != "b"
""")
    (root / b).write_text("def test_ok(): pass\n")

    def check(phase, expected):
        flag.write_text(phase)
        git(root, env, "add", "tests")
        return check_backend(phase, expected, staged=phase == "conflict" and change in ("removed", "staged"),
                             release=phase == "conflict" and change == "release")

    third = root / "tests/test_third.py"
    if change == "removed":
        third.write_text("def test_old(): pass\n")
    seed = check("seed", 1)
    third.write_text("# no selected tests\n" if change == "removed" else "def test_new(): pass\n")
    (root / b).write_text(f"""
from pathlib import Path
def test_retry():
    assert Path({str(flag)!r}).read_text() != "conflict"
if Path({str(flag)!r}).read_text() != "short":
    def test_also_collected(): pass
""")
    history = read_ledger(ledger)
    history.passed.clear()
    history.sources.clear()
    history.failed.clear()
    if change == "removed":
        # Both observations apply during the conflict. The older one must
        # never replace the active expectation for test_other[b].
        history.selection[a] = runner.FileSelection(history.selection[a].key, [a + "::test_other[a]"])
    else:
        # Another shared input cannot vouch for this new version of B.
        history.shared_key = "other"
        history.selection[b] = runner.FileSelection(
            runner.backend_inputs(root, output=tmp_path / "snapshot").files[b], [b + "::test_retry"],
        )
    snapshot = runner.selection_path(ledger.parent, history)
    snapshot.write_text(json.dumps(history.as_json()))
    # Adding an independent file restores the seed's shared key only after
    # collection. A loses a parameter while the new version of B fails.
    write = runner.atomic_json

    def without_snapshot(path, *args, **kwargs):
        if path.name.startswith("backend-selection-"):
            raise OSError("selection snapshots unavailable")
        return write(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if change == "release":
            patch.setattr(runner, "atomic_json", without_snapshot)
        conflict = check("conflict", 1)
    assert "test_other[b]" in conflict["evidence_error"] and conflict["failed_nodes"] == [b + "::test_retry"]
    saved = json.loads(ledger.read_text())
    if change == "removed":
        snapshot.unlink()
        assert saved["rebuild_reason"] and not saved["passed"]
        assert saved["selection"][b]["nodes"] == [b + "::test_retry", b + "::test_also_collected"]
    assert active_failures(saved)[b]["report"] == conflict["report"]
    assert saved["selection"][a]["nodes"] == [a + "::test_other[a]", a + "::test_other[b]"]
    assert "test_also_collected" in check("short", 1)["evidence_error"]
    restored = check("restored", 0)
    assert restored["action"] == "run" and restored["executed_files"] == (2 if change == "removed" else 3)
    original = json.loads(Path(restored["retest_report"]).read_text())
    assert original[a]["report"] == seed["report"] and original[b]["report"] == conflict["report"]


def test_fresh_teardown_failure_keeps_selection_after_file_leaves_suite(pytest_checkout, tmp_path, check_backend):
    root, env = pytest_checkout
    extra = root / "tests/test_extra.py"
    name = "tests/test_gate.py"
    phase = tmp_path / "phase"
    extra.write_text("def test_extra(): pass\n")
    (root / name).write_text("def test_gate(): pass\n")
    git(root, env, "add", "tests")
    check_backend("seed", 0)

    extra.write_text("import pytest\n@pytest.mark.real\ndef test_extra(): pass\n")
    (root / name).write_text(f"""
from pathlib import Path
import pytest
phase = Path({str(phase)!r}).read_text()
@pytest.fixture
def cleanup(value):
    yield
    assert (phase, value) != ("fail", "a")
@pytest.mark.parametrize("value", ["a"] if phase == "short" else ["a", "b"])
def test_gate(value, cleanup): pass
""")
    git(root, env, "add", "tests")
    phase.write_text("fail")
    failed = check_backend("failed", 1, fresh=True)
    assert not failed["evidence_error"] and failed["first_failure"]["phase"] == "teardown"
    assert failed["failed_nodes"] == [name + "::test_gate[a]"]
    phase.write_text("short")
    short = check_backend("short", 1)
    assert short["returncode"] == 0 and "test_gate[b]" in short["evidence_error"]
    phase.write_text("restored")
    restored = check_backend("restored", 0, staged=True)
    assert json.loads(Path(restored["retest_report"]).read_text())[name]["report"] == failed["report"]
    assert check_backend("reuse", 0)["executed_files"] == 0


def test_release_conflict_keeps_known_nodes_across_shared_input_switch(pytest_checkout, tmp_path, check_backend):
    root, env = pytest_checkout
    shared = root / "tests/shared.json"
    phase = tmp_path / "phase"
    for name, short in (("test_gate", "retry"), ("test_other", "conflict")):
        (root / f"tests/{name}.py").write_text(f"""
from pathlib import Path
import pytest
phase = Path({str(phase)!r}).read_text()
@pytest.mark.parametrize("value", ["a"] if phase == {short!r} else ["a", "b"])
def {name}(value):
    assert (phase, value, {name!r}) != ("conflict", "a", "test_gate")
""")
    shared.write_text("0")
    git(root, env, "add", "tests")
    phase.write_text("seed")
    check_backend("seed", 0)
    phase.write_text("conflict")
    failed = check_backend("failed", 1, release=True)
    assert "test_other[b]" in failed["evidence_error"]
    assert failed["failed_nodes"] == ["tests/test_gate.py::test_gate[a]"]

    phase.write_text("switch")
    shared.write_text("1")
    check_backend("switch", 0)
    assert check_backend("reuse", 0)["executed_files"] == 0
    shared.write_text("0")
    phase.write_text("retry")
    missing = check_backend("short", 1, staged=True)
    assert missing["returncode"] == 0 and "test_gate[b]" in missing["evidence_error"]
    phase.write_text("restore")
    restored = check_backend("restore", 0, staged=True)
    assert json.loads(Path(restored["retest_report"]).read_text())["tests/test_gate.py"]["report"] == failed["report"]


def test_release_conflict_uses_the_failure_scope_when_two_collections_match(pytest_checkout, tmp_path, check_backend):
    root, env = pytest_checkout
    ledger = root / ".git/octopus-check/backend.json"
    extra = root / "tests/test_extra.py"
    live = "import pytest\n@pytest.mark.real\ndef test_extra(): pass\n"
    fail = tmp_path / "fail"
    name = "tests/test_gate.py"
    (root / name).write_text(f"""
import pytest
from pathlib import Path
@pytest.mark.parametrize("value", ["a"] if "mark.real" in Path({str(extra)!r}).read_text() else ["a", "b"])
def test_gate(value): assert not Path({str(fail)!r}).exists()
""")
    extra.write_text(live)
    git(root, env, "add", "tests")
    check_backend("original", 0)
    original = read_ledger(ledger)
    original.passed.clear()
    original.sources.clear()
    runner.selection_path(ledger.parent, original).write_text(json.dumps(original.as_json()))
    extra.write_text("def test_extra(): pass\n")
    check_backend("expanded", 0)
    active = read_ledger(ledger)
    assert active.shared_key != original.shared_key and len(active.selection[name].nodes) == 2

    extra.write_text(live)
    fail.touch()
    conflict = check_backend("conflict", 1, release=True)
    assert conflict["evidence_error"] and conflict["failed_nodes"] == [name + "::test_gate[a]"]
    fail.unlink()
    shared = root / "tests/shared.json"
    shared.write_text("1")
    check_backend("switch", 0)
    shared.unlink()
    restored = check_backend("restored", 0, staged=True)
    assert json.loads(Path(restored["retest_report"]).read_text())[name]["report"] == conflict["report"]
    assert check_backend("reuse", 0)["executed_files"] == 0


@pytest.mark.parametrize("change", ["shared", "drift", "deleted"])
def test_selection_survives_old_ledger_displacement(pytest_checkout, tmp_path, monkeypatch, check_backend, change):
    root, env = pytest_checkout
    drifted = False

    def environment(checkout, distribution):
        nonlocal drifted
        receipt = tmp_path / "switch/results.json"
        if change == "drift" and distribution == "worksteal" and receipt.exists():
            if json.loads(receipt.read_text())["gates"][0]["returncode"] == 0:
                drifted = True
                return "changed-at-final-probe"
        return distribution

    monkeypatch.setattr(runner, "formal_inputs", environment)

    ledger = root / ".git/octopus-check/backend.json"
    a, b = root / "tests/test_other.py", root / "tests/test_gate.py"
    shared = root / "tests/shared.json"
    fail, short = tmp_path / "fail", tmp_path / "short"
    a.write_text("def test_other(): pass\n")
    shared.write_text("0")
    source = f"""
import pytest
from pathlib import Path

@pytest.fixture
def cleanup(value):
    yield
    if value == "b" and Path({str(fail)!r}).exists():
        raise RuntimeError("cleanup failed")

@pytest.mark.parametrize("value", ["a"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_value(value, cleanup): pass
"""
    b.write_text(source.replace('["a", "b"]', '["a", "old"]') if change == "deleted" else source)
    git(root, env, "add", "tests")
    check_backend("seed", 0)
    original = ledger.read_bytes()
    if change == "deleted":
        a.unlink()
        b.write_text(source)
    else:
        shared.write_text("1")
    git(root, env, "add", "-A", "tests")
    fail.touch()
    failed = check_backend("failure", 1, release=True)
    assert failed["first_failure"]["phase"] == "teardown" and not failed["evidence_error"]
    assert_only_failure_added(ledger, original, failed)
    original = ledger.read_bytes()
    [snapshot] = ledger.parent.glob("backend-selection-*.json")
    observed = snapshot.read_bytes()
    node = "tests/test_gate.py::test_value[b]"
    assert node in json.loads(observed)["selection"]["tests/test_gate.py"]["nodes"]
    fail.unlink()
    if change != "deleted":
        switched = check_backend("switch", int(change == "drift"), dist="worksteal", release=True)
        assert drifted == (change == "drift")
        if drifted:
            assert "environment changed" in switched["evidence_error"]
        assert (ledger.read_bytes() == original) == drifted
    short.touch()
    missing = check_backend("missing", 1, staged=True)
    assert missing["returncode"] == 0 and node in missing["evidence_error"]
    assert snapshot.read_bytes() == observed
    short.unlink()
    restored = check_backend("restored", 0)
    assert node in json.loads(Path(restored["execution_context"]).read_text())["phases"]
    assert json.loads(Path(restored["retest_report"]).read_text())["tests/test_gate.py"]["report"] == failed["report"]
    if change == "shared":
        a.write_text("def test_revised(): pass\n")
        supplement = check_backend("supplement", 0)
        detail = json.loads(Path(supplement["execution_context"]).read_text())
        assert detail["targets"] == ["tests/test_other.py"] and supplement["reused_files"] == 1


@pytest.mark.parametrize("entry", ["local", "release", "staged"])
def test_new_shared_inputs_can_publish_after_a_failed_release(pytest_checkout, tmp_path, check_backend, entry):
    root, env = pytest_checkout
    extra = root / "tests/test_extra.py"
    # Newly collected files leave the shared digest. An added file can
    # restore the old digest, while a formerly real-only file changes it.
    real = "import pytest\n@pytest.mark.real\ndef test_extra(): pass\n"
    if entry != "staged":
        extra.write_text(real)
    fail, short = tmp_path / "fail", tmp_path / "short"
    fail.touch()
    name = "tests/test_gate.py"
    (root / name).write_text(f"""
from pathlib import Path
import pytest

@pytest.fixture
def cleanup(value):
    yield
    if value == "b":
        assert not Path({str(fail)!r}).exists()

@pytest.mark.parametrize("value", ["b"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_value(value, cleanup): pass
""")
    git(root, env, "add", "tests")
    failed = check_backend("failed", 1, release=True)
    [reason] = json.loads((tmp_path / "failed/results.json").read_text())["blockers"]["pytest"]
    assert "test_gate.py::test_value[b] teardown on gw0" in reason and "no partial reuse" in reason
    fail.unlink()
    extra.write_text("def test_extra(): pass\n")
    git(root, env, "add", "tests")
    fixed = check_backend("fixed", 0, release=entry == "release", staged=entry == "staged")
    assert fixed["action"] == "run"
    assert read_ledger(root / ".git/octopus-check/backend.json") is not None
    gate = make_backend_gate(root)
    assert runner.backend_plan(gate)["targets"] == ()
    commit = check_backend("commit", 0, staged=True)
    assert commit["action"] == "reuse" and commit["executed_files"] == 0
    if entry == "staged":
        assert json.loads(Path(fixed["retest_report"]).read_text())[name]["report"] == failed["report"]
        # A further independent file again restores this same key only
        # after collection. Failure must revoke the earlier pass.
        (root / "tests/test_more.py").write_text("def test_more(): pass\n")
        fail.touch()
        again = check_backend("again", 1)
        saved = read_ledger(root / ".git/octopus-check/backend.json")
        assert saved is not None and not saved.passed
        assert active_failures(saved.as_json())[name]["report"] == again["report"]
        return
    extra.write_text(real)
    git(root, env, "add", "tests")
    assert runner.backend_plan(gate)["targets"] == ("tests/",)
    short.touch()
    missing = check_backend("missing", 1)
    assert missing["returncode"] == 0 and "test_value[a]" in missing["evidence_error"]
    short.unlink()
    restored = check_backend("restored", 0, staged=True)
    assert json.loads(Path(restored["execution_context"]).read_text())["targets"] == ["tests/"]
    assert json.loads(Path(restored["retest_report"]).read_text())[name]["report"] == failed["report"]


@pytest.mark.parametrize("entry", ["staged", "release", "other-pass"])
def test_environment_switch_preserves_pending_backend_rebuild(pytest_checkout, tmp_path, check_backend, entry):
    root, env = pytest_checkout
    a, b = "tests/test_other.py", "tests/test_gate.py"
    ledger = root / ".git/octopus-check/backend.json"
    for name in (a, b):
        (root / name).write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests")
    check_backend("green", 0)

    first, cleanup, short = (tmp_path / name for name in ("first", "cleanup", "short"))
    first.touch()
    (root / a).write_text("import pytest\n@pytest.mark.real\ndef test_live(): assert False\n")
    (root / b).write_text(f"""
from pathlib import Path
import pytest

@pytest.fixture
def teardown(value):
    yield
    if value == "b" and Path({str(cleanup)!r}).exists():
        raise RuntimeError("other environment")

@pytest.mark.parametrize("value", ["a"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_value(value, teardown):
    assert value != "b" or not Path({str(first)!r}).exists()
""")
    git(root, env, "add", "tests")
    node = b + "::test_value[b]"
    original = check_backend("shrink", 1, staged=True)
    assert original["failed_nodes"] == [node] and original["rebuild_reason"]
    before = ledger.read_bytes()
    saved = json.loads(before)
    assert not saved["passed"] and active_failures(saved)[b]["report"] == original["report"]
    first.unlink()
    if entry != "other-pass":
        cleanup.touch()
    row = check_backend("other", int(entry != "other-pass"), dist="worksteal",
                        release=entry == "release", staged=entry == "staged")
    if entry == "other-pass":
        assert check_backend("commit", 0, dist="worksteal", staged=True)["action"] == "reuse"
    else:
        assert row["first_failure"]["phase"] == "teardown" and not row["evidence_error"]
        assert_only_failure_added(ledger, before, row)
    before = ledger.read_bytes()
    [snapshot] = ledger.parent.glob("backend-selection-*.json")
    observed = json.loads(snapshot.read_text())
    assert not observed["passed"] and not observed["failed"] and not observed["rebuild_reason"]
    assert (observed["shared_key"] == saved["shared_key"]) == (entry == "other-pass")
    assert observed["selection"][b] == saved["selection"][b]

    cleanup.unlink(missing_ok=True)
    short.touch()
    if entry in ("release", "staged"):
        row = check_backend("lost-other", 1, dist="worksteal", release=entry == "release", staged=entry == "staged")
        assert row["returncode"] == 0 and node in row["evidence_error"]
        # The missing node invalidates only the other environment's latest
        # explanation. All coverage and retest obligations must survive.
        expected = json.loads(before)
        [other] = [group for key, group in expected["failed"].items() if key != saved["shared_key"]]
        [latest] = other["latest"]
        assert latest[0] == b and latest[3] == other["entries"][0]["report"]
        latest[2:] = [latest[2] + 1, None]
        assert json.loads(snapshot.read_text()) == observed
        assert json.loads(ledger.read_bytes()) == expected
    if entry == "other-pass":
        for mode in ("fresh", "release"):
            row = check_backend(mode, 1, dist="worksteal", fresh=mode == "fresh", release=mode == "release")
            assert row["returncode"] == 0 and node in row["evidence_error"]
            assert not json.loads(ledger.read_text())["passed"]
        short.unlink()
        row = check_backend("recovered", 0, dist="worksteal", release=True)
        assert node in json.loads(Path(row["execution_context"]).read_text())["phases"]
        short.touch()
    row = check_backend("missing", 1)
    assert row["returncode"] == 0 and node in row["evidence_error"] and not row.get("retest_report")
    short.unlink()
    row = check_backend("restored", 0, staged=True)
    detail = json.loads(Path(row["execution_context"]).read_text())
    assert detail["targets"] == ["tests/"] and node in detail["phases"]
    assert json.loads(Path(row["retest_report"]).read_text())[b] == active_failures(saved)[b]
    assert json.loads(ledger.read_text())["files"] == [b]


@pytest.mark.parametrize("entry,loss", [
    ("local", "hook"), ("staged", "generation"), ("fresh", "generation"), ("release", "hook"),
])
def test_backend_refuses_unexplained_parameter_loss(pytest_checkout, tmp_path, monkeypatch, entry, loss):
    root, env = pytest_checkout
    staged = entry == "staged"
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    marker = tmp_path / "short"
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path
def pytest_collection_modifyitems(items):
    if {loss == "hook"} and Path({str(marker)!r}).exists():
        items.pop()
""")
    (root / "tests/test_gate.py").write_text(f"""
import pytest
from pathlib import Path
short = Path({str(marker)!r}).exists()
@pytest.mark.parametrize("value", ["a"] if {loss == "generation"} and short else ["a", "b"])
def test_value(value):
    assert short or value != "a"
""")
    git(root, env, "add", "tests")
    gate = make_backend_gate(root)
    assert runner.run_checks(root, [gate], tmp_path / "seed", staged=staged) == 1
    marker.touch()
    output = tmp_path / "lost"
    assert runner.run_checks(root, [gate], output, staged=staged, fresh=entry == "fresh",
                             cold=entry == "release", publish_ledger=entry == "release") == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["returncode"] == 0 and row["evidence_error"] and "selection" in row["evidence_error"]
    assert not row.get("retest_report") and not (output / "pytest-rebuild.xml").exists()
    assert not json.loads((root / ".git/octopus-check/backend.json").read_text())["passed"]


@pytest.mark.parametrize("interrupt", [False, True])
def test_fresh_revokes_pass_without_forgetting_the_verified_selection(pytest_checkout, tmp_path, monkeypatch, interrupt):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    marker = tmp_path / "short"
    name = "tests/test_gate.py"
    (root / name).write_text(f"""
import pytest
from pathlib import Path
@pytest.mark.parametrize("value", ["a"] if Path({str(marker)!r}).exists() else ["a", "b"])
def test_value(value): pass
""")
    git(root, env, "add", "tests")
    gate = make_backend_gate(root)
    ledger = root / ".git/octopus-check/backend.json"
    assert runner.run_checks(root, [gate], tmp_path / "green") == 0
    original = json.loads(ledger.read_text())
    assert name in original["passed"]
    marker.touch()
    first = tmp_path / "fresh"
    if interrupt:
        def stop_on_dispatch(report):
            if report["gates"][0]["status"] == "incomplete":
                signal.raise_signal(signal.SIGTERM)

        observe_results(monkeypatch, first, stop_on_dispatch)
    assert runner.run_checks(root, [gate], first, fresh=True) == (143 if interrupt else 1)
    retry = tmp_path / "retry"
    assert runner.run_checks(root, [gate], retry, staged=True) == 1
    for output in ([retry] if interrupt else [first, retry]):
        [row] = json.loads((output / "results.json").read_text())["gates"]
        assert "test_value[b]" in row["evidence_error"] and row["returncode"] == 0
    revoked = json.loads(ledger.read_text())
    assert not revoked["passed"] and revoked["selection"] == original["selection"]
    marker.unlink()
    assert runner.run_checks(root, [gate], tmp_path / "restored") == 0
    assert json.loads(ledger.read_text())["passed"] == original["passed"]


@pytest.mark.parametrize("lose_timing", [False, True])
def test_shrinking_retest_distinguishes_diagnostic_failure_from_lost_timing(
    pytest_checkout, tmp_path, check_backend, monkeypatch, lose_timing, capfd,
):
    root, _ = pytest_checkout
    pending, removed, neighbor = "tests/test_gate.py", "tests/test_other.py", "tests/test_neighbor.py"
    ready = tmp_path / "ready"
    (root / pending).write_text(f"from pathlib import Path\ndef test_retry(): assert Path({str(ready)!r}).exists()\n")
    for name in (removed, neighbor):
        (root / name).write_text("def test_ok(): pass\n")
    if lose_timing:
        with (root / "scripts/pytest_worker/sitecustomize.py").open("a") as startup:
            startup.write(f"""
open_path = Path.open
def break_stream(self, mode='r', *args, **kwargs):
    if self.name == 'pytest-execution-timing.jsonl' and mode == 'xb' and Path({str(ready)!r}).exists():
        raise OSError('fixture timing write failure')
    return open_path(self, mode, *args, **kwargs)
Path.open = break_stream
""")
    first = check_backend("first", 1)
    assert first["failed_files"] == [pending]
    ready.touch()
    (root / removed).write_text("import pytest\n@pytest.mark.real\ndef test_live(): assert False\n")
    ledger = root / ".git/octopus-check/backend.json"
    replace = os.replace
    rejected = False

    def reject_diagnostic_once(source, target):
        nonlocal rejected
        if target == ledger and not rejected:
            proposed = json.loads(Path(source).read_bytes())
            [group] = proposed["failed"].values()
            if group["latest"][0][-1] is None:
                # The mandatory revocation already succeeded.
                assert list(json.loads(ledger.read_bytes())["passed"]) == [neighbor]
                rejected = True
                raise OSError("fixture diagnostic write failure")
        return replace(source, target)

    monkeypatch.setattr(os, "replace", reject_diagnostic_once)
    row = check_backend("retry", int(lose_timing))
    assert rejected and "fixture diagnostic write failure" in row["cache_warning"]
    assert row["cache_warning"] in capfd.readouterr().err
    output = tmp_path / "retry"
    supplement = json.loads((output / "pytest-execution.json").read_bytes())
    assert supplement["targets"] == sorted([pending, removed])
    assert supplement["phases"][pending + "::test_retry"][1]["outcome"] == "passed"
    rebuild = output / "pytest-rebuild-execution.json"
    if lose_timing:
        assert "timing is incomplete" in row["cache_warning"]
        assert "incomplete evidence" in row["evidence_error"] and not rebuild.exists()
        assert pending in active_failures(json.loads(ledger.read_bytes()))
    else:
        assert not row["evidence_error"] and row["execution_context"] == str(rebuild)
        full = json.loads(rebuild.read_bytes())
        assert full["targets"] == ["tests/"]
        assert set(full["phases"]) == {pending + "::test_retry", neighbor + "::test_ok"}
        assert check_backend("recovered", 0)["action"] == "reuse"


def test_backend_rebuild_rejects_empty_full_selection(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    source = root / "tests/test_gate.py"
    source.write_text("def test_ok(): pass\n")
    gate = make_backend_gate(root)
    assert runner.run_checks(root, [gate], tmp_path / "seed") == 0
    source.write_text("import pytest\n@pytest.mark.real\ndef test_forbidden(): assert False\n")
    git(root, env, "add", "tests")
    output = tmp_path / "empty"
    assert runner.run_checks(root, [gate], output, staged=True) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert "collected no selected tests" in row["evidence_error"] and row["rebuild_reason"]
    assert (output / "pytest.xml").is_file() and (output / "pytest-rebuild.xml").is_file()
    assert not json.loads((root / ".git/octopus-check/backend.json").read_text())["passed"]


@pytest.mark.parametrize("fault", ["first", "expanded", "unknown", "write"])
def test_backend_recovers_after_interrupted_revocation(pytest_checkout, tmp_path, fault):
    root, env = pytest_checkout
    a, b, c = "tests/test_gate.py", "tests/test_bg_tasks.py", "tests/test_other.py"
    for name in (a, b, c):
        (root / name).write_text("def test_ok(): pass\n")
    changed = tmp_path / "pidfd-unavailable"
    fixture_capabilities(root, f"""
REQUIREMENTS["pidfd"] = replace(REQUIREMENTS["pidfd"], available=lambda: not Path({str(changed)!r}).exists())
""")
    output = tmp_path / "interrupted"
    ledger = root / ".git/octopus-check/backend.json"
    preload = tmp_path / "preload"
    preload.mkdir()
    # Kill only the fixture runner, either before the first worker or after
    # its retirement, when the final probe has widened the affected scope.
    (preload / "sitecustomize.py").write_text(f"""
import os, signal, sys
from pathlib import Path
if "scripts.check_runner" in sys.orig_argv and {str(output)!r} in sys.orig_argv:
    sync, replace = os.fsync, os.replace
    ledger = Path({str(ledger)!r})
    def sync_directory(fd):
        sync(fd)
        if {fault!r} == "first" and Path(f"/proc/self/fd/{{fd}}").resolve() == ledger.parent:
            os.kill(os.getpid(), signal.SIGKILL)
    def replace_ledger(source, destination):
        if destination == ledger and Path({str(changed)!r}).exists():
            if {fault!r} == "write":
                os.replace = replace
                raise OSError("fixture additional revocation failed")
            os.kill(os.getpid(), signal.SIGKILL)
        replace(source, destination)
    os.fsync, os.replace = sync_directory, replace_ledger
""")
    env["PYTHONPATH"] = os.pathsep.join(map(str, (preload, root)))
    result, _ = backend_check(root, env, tmp_path / "seed")
    assert result.returncode == 0, result.stdout + result.stderr
    (root / a).write_text(f"from pathlib import Path\ndef test_changed(): Path({str(changed)!r}).touch()\n")
    result, row = backend_check(root, env, output)
    assert result.returncode == (1 if fault == "write" else -signal.SIGKILL), result.stdout + result.stderr
    remaining = set(json.loads(ledger.read_text())["passed"])
    if fault == "write":
        assert "additional revocation failed" in row["evidence_error"]
        assert not remaining
    else:
        assert json.loads((output / "results.json").read_text())["state"] == "incomplete"
        assert remaining == {b, c}

    original = output / "pytest-execution.json"
    if fault == "first":
        assert not original.exists() and row["returncode"] is None
    else:
        assert row["retired"] and row["returncode"] == 0
        assert changed.exists() and json.loads(original.read_text())["targets"] == [a]
        changed.unlink()
    (root / a).write_text("def test_ok(): pass\n")
    if fault == "expanded":
        # The operator can identify and repair B from the fixture evidence.
        (root / b).write_text("def test_restored(): pass\n")
    if fault == "unknown":
        output.rename(tmp_path / "unavailable")
    args = ["--fresh"] if fault == "unknown" else []
    result, row = backend_check(root, env, tmp_path / "recovery", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    actual = json.loads(Path(row["execution_context"]).read_text())["phases"]
    expected = {"first": {a}, "expanded": {a, b}}.get(fault, {a, b, c})
    assert {node.partition("::")[0] for node in actual} == expected
    assert row["reused_files"] == 3 - len(expected)


def test_cancelled_rebuild_does_not_report_the_supplement_as_its_execution(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    source, other = root / "tests/test_gate.py", root / "tests/test_other.py"
    for path in (source, other):
        path.write_text("def test_ok(): pass\n")
    git(root, env, "add", "--", "tests")
    gates = [make_backend_gate(root)]
    assert runner.run_checks(root, gates, tmp_path / "seed") == 0
    short = tmp_path / "short"
    source.write_text(f"""
from pathlib import Path
import pytest
@pytest.mark.parametrize("value", ["a"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_changed(value): pass
""")
    other.write_text("# no selected tests\n")
    output = tmp_path / "rebuild"
    progress = []

    def cancel(report):
        [row] = report["gates"]
        if row["status"] == "incomplete" and row["action"] == "run":
            progress.append(row)
            signal.raise_signal(signal.SIGTERM)

    observe_results(monkeypatch, output, cancel)
    assert runner.run_checks(root, gates, output) == 128 + signal.SIGTERM
    assert (output / "pytest-execution.json").is_file()
    assert not (output / "pytest-execution-failures.jsonl").exists()
    [attempt] = progress
    assert attempt["execution_context"] == str(output / "pytest-rebuild-execution.json")
    assert not attempt.get("retired") and not attempt.get("failed_nodes") and not attempt.get("failed_files")
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["status"] == "interrupted" and row["returncode"] is None
    assert row["report"] is row["execution_context"] is row["failure_log"] is None
    assert not row.get("failed_nodes") and not row.get("failed_files")

    ledger = root / ".git/octopus-check/backend.json"
    pending = json.loads(ledger.read_text())
    assert pending["rebuild_reason"] and not pending["selection"]["tests/test_other.py"]["nodes"]
    node = "tests/test_gate.py::test_changed[b]"
    assert node in pending["selection"]["tests/test_gate.py"]["nodes"]
    alternate = [make_backend_gate(root, dist="worksteal")]
    assert runner.run_checks(root, alternate, tmp_path / "switch") == 0
    [snapshot] = ledger.parent.glob("backend-selection-*.json")
    assert json.loads(snapshot.read_text())["selection"] == pending["selection"]
    archived = read_ledger(snapshot, selection_only=True)
    assert archived is not None and not archived.passed and not archived.failed and not archived.rebuild_reason
    assert read_ledger(snapshot) is None
    short.touch()
    missing = tmp_path / "missing"
    assert runner.run_checks(root, gates, missing) == 1
    [row] = json.loads((missing / "results.json").read_text())["gates"]
    assert row["returncode"] == 0 and node in row["evidence_error"]
    short.unlink()
    restored = tmp_path / "restored"
    assert runner.run_checks(root, gates, restored) == 0
    assert node in json.loads((restored / "pytest-execution.json").read_text())["phases"]
    assert json.loads(ledger.read_text())["files"] == ["tests/test_gate.py"]


def fail_selection_scan(monkeypatch, directory):
    scan = os.scandir

    def fail_scan(path="."):
        if not isinstance(path, int) and Path(path) == directory:
            raise OSError(errno.EIO, "fixture selection scan failure")
        return scan(path)

    monkeypatch.setattr(os, "scandir", fail_scan)


@pytest.mark.parametrize("entry", ["staged", "release"])
def test_selection_scan_fault_blocks_coverage_and_allows_recovery(pytest_checkout, tmp_path, monkeypatch, entry):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda root, distribution: distribution)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    short = tmp_path / "short"
    (root / "tests/test_gate.py").write_text(f"""
from pathlib import Path
import pytest
@pytest.mark.parametrize("value", ["a"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_value(value): pass
""")
    git(root, env, "add", "tests")
    gates = [make_backend_gate(root)]
    assert runner.run_checks(root, gates, tmp_path / "seed", cold=True, publish_ledger=True) == 0
    assert runner.run_checks(root, [make_backend_gate(root, dist="worksteal")], tmp_path / "switch") == 0
    directory = root / ".git/octopus-check"
    ledger = directory / "backend.json"
    previous = ledger.read_bytes()
    [snapshot] = directory.glob("backend-selection-*.json")
    observed = snapshot.read_bytes()
    short.touch()

    def reject(label, reason):
        output = tmp_path / label
        release = entry == "release"
        assert runner.run_checks(root, gates, output, cold=release, publish_ledger=release, staged=not release) == 1
        [row] = json.loads((output / "results.json").read_text())["gates"]
        # Both entries read snapshots before dispatch. Only the reduced collection needs pytest.
        assert row["returncode"] == (0 if label == "missing" else None)
        assert reason in row["evidence_error"]
        assert ledger.read_bytes() == previous and snapshot.read_bytes() == observed

    with monkeypatch.context() as fault:
        fail_selection_scan(fault, directory)
        reject("fault", "fixture selection scan failure")
    read = Path.read_text

    def corrupt_snapshot(path, *args, **kwargs):
        return "{}" if path == snapshot else read(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "read_text", corrupt_snapshot)
        reject("corrupt", "Cannot verify pytest selection snapshot")
    reject("missing", "test_value[b]")
    short.unlink()
    restored = tmp_path / "restored"
    assert runner.run_checks(root, gates, restored) == 0
    assert "tests/test_gate.py::test_value[b]" in json.loads((restored / "pytest-execution.json").read_text())["phases"]
