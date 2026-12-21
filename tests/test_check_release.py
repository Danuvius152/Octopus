"""Check backend release settlement, revocation and commit reuse."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts import check_runner as runner
from scripts.backend_inputs import backend_inputs
from scripts.backend_pytest import (
    native_cases,
    validate_execution,
)
from tests.check_fixtures import (
    PROJECT,
    active_failures,
    assert_only_failure_added,
    backend_check,
    git,
    install_check_commit_hook,
    make_backend_gate,
    make_vitest_gates,
)
from tests.check_fixtures import check_backend as check_backend
from tests.check_fixtures import hook_env as hook_env
from tests.check_fixtures import hooks as hooks
from tests.check_fixtures import hooks_template as hooks_template
from tests.check_fixtures import pytest_checkout as pytest_checkout
from tests.check_fixtures import pytest_template as pytest_template
from tests.check_fixtures import vitest_checkout as vitest_checkout
from tests.check_fixtures import vitest_template as vitest_template

pytestmark = pytest.mark.gate_selftest


def delivery_plan(root, env, path):
    path.write_bytes(subprocess.run(
        ["./scripts/check.sh", "--gate", "pytest", "--plan"], cwd=root, env=env,
        check=True, capture_output=True, timeout=30,
    ).stdout)
    return json.loads(path.read_bytes())


def verify_delivery(root, env, *paths):
    return subprocess.run(
        ["bash", "-c", '. scripts/toolchain-env.sh && exec .venv/bin/python -B -X pycache_prefix=/dev/null '
         '-m scripts.backend_delivery "$@"',
         "verify", *map(str, paths)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )


@pytest.mark.parametrize("last", [
    "", "def test_other(): pass", "import pytest\n@pytest.mark.xfail(run=False, reason='skip')\ndef test_case_20(): pass",
], ids=["deleted", "renamed", "skipped"])
def test_backend_delivery_requires_the_failure_beyond_the_summary(pytest_checkout, tmp_path, last):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    source.write_text("".join(f"def test_case_{n:02}(): assert False\n" for n in range(21)))
    git(root, env, "add", "tests")
    cold = tmp_path / "cold"
    failed, row = backend_check(root, env, cold, "--release")
    assert failed.returncode == 1 and row["failed_nodes_count"] == 21
    assert len(row["failed_nodes"]) == 20
    source.write_text("".join(f"def test_case_{n:02}(): assert True\n" for n in range(20)) + last)
    plan = tmp_path / "plan.json"
    assert delivery_plan(root, env, plan)["targets"] == ["tests/test_gate.py"]
    supplement = tmp_path / "supplement"
    passed, row = backend_check(root, env, supplement)
    assert passed.returncode == 0 and row["action"] == "supplement"
    verification = verify_delivery(root, env, cold / "results.json", plan, supplement / "results.json")
    assert verification.returncode != 0
    assert "tests/test_gate.py::test_case_20" in verification.stderr


def test_backend_delivery_and_real_commit_hook(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    command = install_check_commit_hook(root, env, "backend-evidence")
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    starts = tmp_path / "starts"
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path
def pytest_sessionstart(session):
    with Path({str(starts)!r}).open('a') as stream:
        print(getattr(session.config, 'workerinput', {{}}).get('workerid', 'controller'), file=stream)
""")
    for n in range(3):
        (root / f"tests/test_peer_{n}.py").write_text("def test_peer(): pass\n")
    source = root / "tests/test_gate.py"
    source.write_text("def test_count(): assert len([1]) == 2\n")
    git(root, env, "add", "tests")

    def run(label, expected, *args):
        starts.write_text("")
        start = time.monotonic()
        result, row = backend_check(root, env, tmp_path / label, *args)
        processes = starts.read_text().splitlines()
        print(label, row.get("reason"), row.get("executed_files"), processes, time.monotonic() - start)
        assert result.returncode == expected, result.stdout + result.stderr
        assert sorted(processes) == ["controller", "gw0", "gw1"]
        return row

    cold = run("cold", 1, "--release")
    assert cold["executed_files"] == 4
    source.write_text("def test_count(): assert len([1, 2]) == 2\n")
    plan = tmp_path / "plan.json"
    assert delivery_plan(root, env, plan)["targets"] == ["tests/test_gate.py"]
    final = run("supplement", 0)
    assert (final["executed_files"], final["reused_files"]) == (1, 3)
    chain = [tmp_path / "cold/results.json", plan, tmp_path / "supplement/results.json"]
    pending = verify_delivery(root, env, *chain)
    assert pending.returncode == 1 and "Scenario review required" in pending.stderr, pending.stderr
    context = json.loads(pending.stdout)
    node = "tests/test_gate.py::test_count"
    assert set(context["failures"]) == {node}
    review = tmp_path / "review.json"
    record = {"context": context, "reviewer": "fixture reviewer", "verdict": "preserved",
              "scenarios": {node: {"trigger": "two list entries", "assertion": "length must be two",
                                   "regression": context["regression"][node], "ordering": "serial",
                                   "observation": "one entry fails the same assertion"}}}
    review.write_text(json.dumps(record))
    approved = verify_delivery(root, env, *chain, "--review", review)
    assert approved.returncode == 0, approved.stderr
    assert json.loads(approved.stdout)["verified"] is True
    ledger = root / ".git/octopus-check/backend.json"
    for artifact in (ledger, chain[0], Path(cold["execution_context"]), Path(final["report"]), plan, review):
        original = artifact.read_bytes()
        if artifact == ledger:
            old = json.loads(original)
            del old["delivery"]
            artifact.write_text(json.dumps(old))
        elif artifact == review:
            review.write_text(json.dumps({**record, "scenarios": {}}))
        elif artifact == plan:
            plan.write_text(json.dumps({**json.loads(original), "targets": ["tests/"]}))
        elif artifact == chain[0]:
            artifact.write_text(json.dumps({**json.loads(original), "state": "interrupted"}))
        else:
            artifact.write_bytes(original + b" ")
        assert verify_delivery(root, env, *chain, "--review", review).returncode == 1, artifact
        artifact.write_bytes(original)
    shared = root / "tests/conftest.py"
    original = shared.read_bytes()
    shared.write_bytes(original + b"# fixture change\n")
    assert verify_delivery(root, env, *chain, "--review", review).returncode == 1
    shared.write_bytes(original)
    git(root, env, "add", "tests")
    starts.write_text("")
    start = time.monotonic()
    hook = tmp_path / "hook"
    commit = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(hook)},
                            text=True, capture_output=True, timeout=30)
    assert commit.returncode == 0, commit.stdout + commit.stderr
    [row] = json.loads((hook / "results.json").read_bytes())["gates"]
    print("hook", row["reason"], row["executed_files"], starts.read_text().splitlines(), time.monotonic() - start)
    assert (row["action"], row["executed_files"], row["reused_files"]) == ("reuse", 0, 4)
    assert not starts.read_bytes()


def test_delivery_requires_ledger_publication_after_the_receipt(pytest_checkout, tmp_path, check_backend, monkeypatch):
    root, env = pytest_checkout
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    check_backend("cold", 1, release=True)
    ledger = root / ".git/octopus-check/backend.json"
    assert json.loads(ledger.read_bytes())["delivery"]
    (root / "tests/test_gate.py").write_text("def test_failure(): assert True\n")
    replace = os.replace
    receipt = tmp_path / "fixed/results.json"

    def interrupt_publication(source, destination):
        if destination == ledger and json.loads(receipt.read_bytes())["state"] == "complete":
            assert not json.loads(ledger.read_bytes())["delivery"]
            raise OSError("fixture stopped publication")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", interrupt_publication)
    row = check_backend("fixed", 0)
    assert "fixture stopped publication" in row["cache_warning"]
    assert not json.loads(ledger.read_bytes())["delivery"]


@pytest.mark.parametrize("fault", [
    "write", "missing-digest", "lost-entry", "first-write", "missing", "empty", "rollback", "cancel", "marker-write",
    "drift", "cold-drift", "events", "cold-events",
])
def test_delivery_recovers_failed_history_before_replacing_it(pytest_checkout, tmp_path, check_backend, monkeypatch, fault):
    from scripts.backend_delivery import verify

    root, env = pytest_checkout
    monkeypatch.chdir(root)
    gate = make_backend_gate(root)
    ledger = root / ".git/octopus-check/backend.json"
    source = root / "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    source.write_text("def test_seed(): pass\n")
    peer.write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    first = fault == "first-write" or fault.startswith("cold-")
    if not first:
        check_backend("seed", 0, release=True)
        seed = ledger.read_bytes()
    source.write_text("def test_lost(): assert False\n")
    if not first:
        assert runner.backend_plan(gate)["delivery_parent"]
    replace = os.replace
    rejected = False

    def fail_first_write(src, dest):
        nonlocal rejected
        target = runner.history_marker(ledger) if fault == "marker-write" else ledger
        if dest == target and not rejected and (target != ledger or json.loads(Path(src).read_bytes())["failed"]):
            rejected = True
            raise OSError("fixture first failure write")
        replace(src, dest)

    native = runner.run_native_backend

    def interrupt_confirmation(*args, **kwargs):
        result = native(*args, **kwargs)
        assert result.failed
        if fault == "cancel":
            signal.raise_signal(signal.SIGTERM)
        peer.write_text("def test_peer(): assert 2\n")
        return result

    run_gate = runner.run_gate
    events = tmp_path / "red/pytest-execution-worker-events.jsonl"
    original_events = b""

    def truncate_events(*args, **kwargs):
        nonlocal original_events
        run_gate(*args, **kwargs)
        original_events = events.read_bytes()
        assert original_events.endswith(b"\n")
        events.write_bytes(original_events[:-1])

    with monkeypatch.context() as patch:
        if fault.endswith("write"):
            patch.setattr(os, "replace", fail_first_write)
        if fault == "cancel" or fault.endswith("drift"):
            patch.setattr(runner, "run_native_backend", interrupt_confirmation)
        if fault.endswith("events"):
            patch.setattr(runner, "run_gate", truncate_events)
        failed = check_backend("red", 143 if fault == "cancel" else 1, release=first)
    node = "tests/test_gate.py::test_lost"
    assert failed["failed_nodes"] == [node]
    source.write_text("def test_seed(): pass\n")
    if fault.endswith(("drift", "events")) or fault == "cancel":
        report = json.loads((tmp_path / "red/results.json").read_bytes())
        if fault.endswith("drift"):
            assert report["inputs_changed"] and "tests/test_peer.py" in report["changed_paths"]
            peer.write_text("def test_peer(): pass\n")
        elif fault.endswith("events"):
            assert "incomplete row" in failed["evidence_error"]
            pending = ledger.with_name("backend.lock").read_bytes()
            git(root, env, "add", "tests")
            assert check_backend("staged", 0, staged=True)["executed_files"] == 2
            for cold in (True, False):
                blocked = check_backend(f"unverified-{cold}", 1, release=cold)
                assert blocked["returncode"] is None and "restore" in blocked["evidence_error"]
                assert ledger.with_name("backend.lock").read_bytes() == pending
            events.write_bytes(original_events)
            execution = Path(failed["execution_context"])
            saved = execution.read_bytes()
            execution.write_bytes(saved + b" ")
            assert "execution changed" in check_backend("changed", 1, release=True)["evidence_error"]
            execution.write_bytes(saved)
        else:
            assert report["state"] == "interrupted"
        assert "recovery under lock" in runner.backend_plan(gate)["pending_checks"]
    elif fault.endswith("write"):
        assert rejected and "fixture first failure write" in failed["evidence_error"]
        lock = ledger.with_name("backend.lock")
        pending = lock.read_bytes()
        assert runner.backend_plan(gate)["targets"] == ["tests/"]
        assert lock.read_bytes() == pending
        if not first:
            lock.write_bytes(pending.splitlines(keepends=True)[0])
            blocked = check_backend("partial-record", 1, release=True)
            assert "Unresolved native pytest failure" in blocked["evidence_error"]
            execution = Path(failed["execution_context"])
            detail = execution.read_bytes()
            execution.unlink()
            blocked = check_backend("lost-detail", 1, release=True)
            assert "Unresolved native pytest failure" in blocked["evidence_error"]
            execution.write_bytes(detail)
            lock.write_bytes(pending)
    else:
        before = ledger.read_bytes()
        damaged = json.loads(before)
        if fault == "missing":
            ledger.unlink()
        elif fault == "empty":
            ledger.write_text("{}")
        elif fault == "rollback":
            ledger.write_bytes(seed)
        else:
            if fault == "missing-digest":
                del damaged["receipts"][-1]["digest"]
            else:
                damaged["receipts"].pop()
            ledger.write_text(json.dumps(damaged))
        bad = ledger.read_bytes() if ledger.exists() else None
        for cold in (True, False):
            blocked = check_backend(f"damaged-{cold}", 1, release=cold)
            assert "restore" in blocked["evidence_error"] and blocked["returncode"] is None
            assert (ledger.read_bytes() if ledger.exists() else None) == bad
        ledger.write_bytes(before)
    check_backend("green", 0, release=True)
    assert not ledger.with_name("backend.lock").read_bytes()
    recovered = json.loads(ledger.read_bytes())
    if fault.endswith(("drift", "events")) or fault == "cancel":
        assert not recovered["failed"] and recovered["receipts"][-2]["failure"]["delivery"]["review_only"]
    assert len(recovered["receipts"]) == (2 if first else 3)
    restored = runner.DeliveryReference(**recovered["receipts"][-2])
    assert restored.read()["report"] == failed["report"]
    peer.write_text("def test_peer(): assert 1\n")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(runner.backend_plan(gate)))
    assert check_backend("last", 0)["action"] == "supplement"
    with pytest.raises(ValueError, match=f"Original failures without a final pass: .*{node}"):
        verify([tmp_path / "green/results.json", plan, tmp_path / "last/results.json"], None)


@pytest.mark.parametrize(("cold", "missing_link"), [
    (False, None), (True, None), (False, "report"), (True, "report"), (True, "execution_context"),
])
def test_delivery_recovers_stop_before_native_validation(
    pytest_checkout, tmp_path, check_backend, monkeypatch, cold, missing_link,
):
    from scripts.backend_delivery import verify

    root, env = pytest_checkout
    monkeypatch.chdir(root)
    source = root / "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    source.write_text("def test_seed(): pass\n")
    peer.write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    if not cold:
        check_backend("seed", 0, release=True)
    source.write_text("def test_lost(): assert False\n")
    gate = make_backend_gate(root)
    if not cold:
        assert runner.backend_plan(gate)["delivery_parent"]
    node = "tests/test_gate.py::test_lost"
    execution = tmp_path / "red/pytest-execution.json"
    junit = tmp_path / "red/pytest.xml"
    run_gate = runner.run_gate
    refresh = runner.refresh_links
    parked = tmp_path / "original"

    def hide_attachment_at_shutdown(row):
        if missing_link and "interrupted_execution" in row and not parked.exists():
            Path(row[missing_link]).rename(parked)
        return refresh(row)

    def stop_after_retirement(*args, **kwargs):
        run_gate(*args, **kwargs)
        assert json.loads(execution.read_bytes())["failures"][0]["nodeid"] == node
        signal.raise_signal(signal.SIGTERM)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "run_gate", stop_after_retirement)
        patch.setattr(runner, "refresh_links", hide_attachment_at_shutdown)
        failed = check_backend("red", 143, release=cold)
    assert failed["retired"] and failed["returncode"] == 1
    lock = root / ".git/octopus-check/backend.lock"
    pending = lock.read_bytes()
    [header] = pending.splitlines()
    [_, dispatch] = json.loads(header)
    original_key = dispatch["request"]["delivery"]["files"]["tests/test_gate.py"]
    if missing_link:
        assert failed[missing_link] is None and parked.is_file()
        blocked = check_backend("absent", 1, release=True)
        assert blocked["returncode"] is None and "restore" in blocked["evidence_error"]
        assert lock.read_bytes() == pending
        attachment = Path(dispatch["request"][missing_link])
        if missing_link == "report":
            attachment.write_bytes(b"<testsuites/>")
            blocked = check_backend("invalid", 1, release=True)
            assert blocked["returncode"] is None and "restore" in blocked["evidence_error"]
            assert lock.read_bytes() == pending
        parked.replace(attachment)
    assert "recovery under lock" in runner.backend_plan(gate)["pending_checks"]
    source.write_text("def test_seed(): pass\n")
    git(root, env, "add", "tests")
    assert check_backend("staged", 0, staged=True)["executed_files"] == 2
    assert pending and lock.read_bytes() == pending
    receipt = tmp_path / "red/results.json"
    saved = receipt.read_bytes()
    for field, value in (("retired", False), ("inputs", {}), ("returncode", 0),
                         ("report", str(tmp_path / "other.xml")), ("execution_context", str(tmp_path / "other.json")),
                         ("failure_log", str(tmp_path / "other.jsonl"))):
        changed = json.loads(saved)
        changed["gates"][0][field] = value
        receipt.write_bytes(json.dumps(changed).encode())
        blocked = check_backend(f"wrong-{field}", 1, release=True)
        assert blocked["returncode"] is None and "restore" in blocked["evidence_error"]
        assert lock.read_bytes() == pending
    receipt.write_bytes(saved)
    original = execution.read_bytes()
    execution.write_bytes(original + b" ")
    blocked = check_backend("tampered", 1, release=True)
    assert blocked["returncode"] is None and "execution changed" in blocked["evidence_error"]
    assert lock.read_bytes() == pending
    execution.write_bytes(original)
    check_backend("green", 0, release=True)
    assert not lock.read_bytes()
    ledger = json.loads(lock.with_name("backend.json").read_bytes())
    history = ledger["receipts"][-2]["failure"]
    assert history["report"] == str(junit) and history["execution_context"] == str(execution)
    assert history["inputs"] == failed["inputs"]
    assert history["delivery"]["review_only"] and not history["delivery"]["covered"] and not ledger["failed"]
    assert history["delivery"]["files"] == {"tests/test_gate.py": original_key}
    assert original_key != ledger["selection"]["tests/test_gate.py"]["key"]
    peer.write_text("def test_peer(): assert 1\n")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(runner.backend_plan(gate)))
    assert check_backend("last", 0)["action"] == "supplement"
    with pytest.raises(ValueError, match=f"Original failures without a final pass: .*{node}"):
        verify([tmp_path / "green/results.json", plan, tmp_path / "last/results.json"], None)


@pytest.mark.parametrize("cold", [False, True])
def test_delivery_recovers_crashed_node(pytest_checkout, tmp_path, check_backend, monkeypatch, cold):
    from scripts.backend_delivery import verify

    root, env = pytest_checkout
    monkeypatch.chdir(root)
    source = root / "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    peer.write_text("def test_peer(): pass\n")
    source.write_text("def test_seed(): pass\n")
    git(root, env, "add", "tests")
    gate = make_backend_gate(root)
    if not cold:
        check_backend("seed", 0, release=True)
    earlier = "def test_before(): assert False\n" if cold else ""
    source.write_text("import os\n" + earlier + "def test_crash(): os._exit(17)\n")
    if not cold:
        assert runner.backend_plan(gate)["delivery_parent"]
    failed = check_backend("crash", 1, release=cold)
    detail = json.loads(Path(failed["execution_context"]).read_bytes())
    node = "tests/test_gate.py::test_crash"
    expected = ["tests/test_gate.py::test_before", node] if cold else [node]
    assert failed["failed_nodes"] == expected and detail["failures"][-1]["phase"] == "???"
    assert detail["worker_crashes"] and "workers did not finish normally" in failed["evidence_error"]
    repaired = earlier.replace("False", "True")
    source.write_text(repaired + "def test_seed(): pass\n")
    if cold:
        junit = Path(failed["report"])
        original = junit.read_bytes()
        tree = ET.fromstring(original)
        extra = ET.SubElement(tree[0], "testcase", classname="tests.test_peer", name="test_peer")
        ET.SubElement(extra, "failure")
        junit.write_bytes(ET.tostring(tree))
        stopped = check_backend("conflicting-junit", 1, release=True)
        assert stopped["returncode"] is None and "restore" in stopped["evidence_error"]
        junit.write_bytes(original)
    check_backend("green", 0, release=True)
    peer.write_text("def test_peer(): assert 1\n")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(runner.backend_plan(gate)))
    assert check_backend("last", 0)["action"] == "supplement"
    chain = [tmp_path / "green/results.json", plan, tmp_path / "last/results.json"]
    with pytest.raises(ValueError, match=f"Original failures without a final pass: .*{node}"):
        verify(chain, None)
    source.write_text(repaired + "def test_crash(): assert 1\n")
    plan2 = tmp_path / "plan2.json"
    plan2.write_text(json.dumps(runner.backend_plan(gate)))
    assert check_backend("restored", 0)["action"] == "supplement"
    chain.extend([plan2, tmp_path / "restored/results.json"])
    context = verify(chain, None)
    assert set(context["failures"]) == set(expected)
    assert context["failures"][node][0]["report"] == failed["report"]
    assert context["regression"][node]["report"] == str(tmp_path / "restored/pytest.xml")
    Path(failed["execution_context"]).with_name("pytest-execution-failures.jsonl").unlink()
    with pytest.raises((OSError, ValueError)):
        verify(chain, None)


def test_delivery_retires_probe_descendants_before_resampling_git(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    # A successful cold run only publishes delivery evidence for multiple files.
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    marker = tmp_path / "probe"
    support = root / "scripts/pytest_capabilities.py"
    before, entry, after = support.read_text().partition('if __name__ == "__main__":')
    assert entry
    # Like bwrap's PID namespace helper, the descendant exits without its
    # parent waiting for it. Only exercise adoption under the delivery CLI.
    support.write_text(before + f"""
def available():
    marker = Path({str(marker)!r})
    if marker.exists():
        pid = os.fork()
        if not pid:
            os._exit(0)
        marker.write_text(str(pid))
    return True

REQUIREMENTS["helper"] = Requirement(frozenset(["tests/test_gate.py"]), "helper", available)
""" + entry + after)
    cold = tmp_path / "cold"
    result, row = backend_check(root, env, cold, "--release")
    assert result.returncode == 0, result.stdout + result.stderr
    assert row.get("delivery"), row
    marker.touch()
    pending = verify_delivery(root, env, cold / "results.json")
    assert marker.read_text().isdigit(), pending.stderr
    assert pending.returncode == 1 and "Scenario review required" in pending.stderr, pending.stderr
    assert json.loads(pending.stdout)["failures"] == {}


def test_delivery_checks_worker_events_across_crash_recovery(pytest_checkout, tmp_path):
    from scripts.backend_delivery import read_execution
    from scripts.check_evidence import fingerprint

    root, env = pytest_checkout
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"

    def cold(label, expected):
        result, row = backend_check(root, env, tmp_path / label, "--release")
        assert result.returncode == expected, result.stdout + result.stderr
        return row

    source = root / "tests/test_gate.py"
    passing = "def test_crash(): pass\n"
    source.write_text(passing)
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    cold("seed", 0)
    source.write_text("import os\ndef test_crash(): os._exit(17)\n")
    failed = cold("crash", 1)
    source.write_text(passing)
    detail = json.loads(Path(failed["execution_context"]).read_bytes())
    [crashed] = detail["worker_crashes"]
    worker = crashed["worker"]
    assert detail["workers"][worker]["process_returncode"] == 17
    events = tmp_path / "crash/pytest-execution-worker-events.jsonl"
    original = events.read_bytes()
    [other] = [json.loads(line) for line in original.splitlines()]
    assert other["worker"] != worker
    foreign = (tmp_path / "seed" / events.name).read_bytes()
    assert all(event["pid"] != detail["workers"][event["worker"]]["pid"]
               for event in map(json.loads, foreign.splitlines()))
    events.write_bytes(foreign)
    blocked = cold("unrelated", 1)
    assert blocked["returncode"] is None and "worker" in blocked["evidence_error"]
    events.write_bytes(original)
    cold("green", 0)
    receipt = tmp_path / "green/results.json"
    pending = verify_delivery(root, env, receipt)
    assert pending.returncode == 1 and "Scenario review required" in pending.stderr, pending.stderr
    context = json.loads(pending.stdout)
    node = "tests/test_gate.py::test_crash"
    assert context["failures"][node][0]["report"] == failed["report"]
    review = tmp_path / "review.json"
    review.write_text(json.dumps({
        "context": context, "reviewer": "fixture reviewer", "verdict": "preserved",
        "scenarios": {node: {"trigger": "worker runs test_crash", "assertion": "worker must finish normally",
                             "regression": context["regression"][node], "ordering": "serial",
                             "observation": "the original worker exited with code 17"}},
    }))
    approved = verify_delivery(root, env, receipt, "--review", review)
    assert approved.returncode == 0, approved.stderr
    assert json.loads(approved.stdout)["verified"] is True

    ledger = json.loads((root / ".git/octopus-check/backend.json").read_bytes())
    history = ledger["receipts"][-2]["failure"]
    changes = [
        {"pid": -1}, {"exit_code": 99}, {"session_finish_completed": False}, {"errors": ["late error"]},
        {"eligible_sha256": "wrong selection"},
    ]
    altered = [json.dumps(other | change).encode() + b"\n" for change in changes]
    for bad in (foreign, b"", original * 2, *altered):
        events.write_bytes(bad)
        # A matching file fingerprint cannot establish worker identity.
        history["delivery"]["artifacts"][str(events)] = fingerprint(bad)
        with pytest.raises(ValueError, match="worker"):
            read_execution(history, historical=True)
    events.write_bytes(original)


@pytest.mark.parametrize("phase", ["call", "setup"])
def test_delivery_recovers_failure_with_teardown_crash(pytest_checkout, tmp_path, check_backend, monkeypatch, phase):
    from scripts.backend_delivery import read_execution, verify
    from scripts.check_evidence import fingerprint

    root, env = pytest_checkout
    monkeypatch.chdir(root)
    source = root / "tests/test_gate.py"
    failing = "def test_both(cleanup): assert False" if phase == "call" else """
@pytest.fixture
def ready(cleanup):
    assert False

def test_both(ready): pass
"""
    source.write_text(f"""import os
import pytest

def test_before(): assert False

@pytest.fixture
def cleanup():
    yield
    os._exit(17)

{failing}
""")
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    failed = check_backend("crash", 1, release=True)
    detail = json.loads(Path(failed["execution_context"]).read_bytes())
    node = "tests/test_gate.py::test_both"
    before = "tests/test_gate.py::test_before"
    assert [(f["nodeid"], f["phase"]) for f in detail["failures"]] == [
        (before, "call"), (node, phase), (node, "???"),
    ]
    junit = Path(failed["report"])
    original = junit.read_bytes()
    tree = ET.fromstring(original)
    case = tree.find(".//testcase[@name='test_both']")
    assert [item.tag for item in case] == ["failure" if phase == "call" else "error", "error"]
    assert case.find("properties") is None
    source.write_text("def test_before(): pass\ndef test_both(): assert True\n")
    case.set("name", "test_other")
    junit.write_bytes(ET.tostring(tree))
    blocked = check_backend("wrong-name", 1, release=True)
    assert blocked["returncode"] is None and "restore" in blocked["evidence_error"]
    case.set("name", "test_both")
    case.remove(case[0])
    junit.write_bytes(ET.tostring(tree))
    incomplete = check_backend("missing-phase", 1, release=True)
    assert incomplete["returncode"] is None and "Conflicting native JUnit" in incomplete["evidence_error"]
    junit.write_bytes(original)
    check_backend("green", 0, release=True)
    context = verify([tmp_path / "green/results.json"], None)
    assert [item["report"] for item in context["failures"][node]] == [failed["report"]] * 2
    assert context["regression"][node]["report"] == str(tmp_path / "green/pytest.xml")

    ledger = json.loads((root / ".git/octopus-check/backend.json").read_bytes())
    history = ledger["receipts"][-2]["failure"]
    execution = Path(failed["execution_context"])
    raw = execution.read_bytes()
    # The first failure already names this node. A missing second failure
    # must be detected even when the file fingerprint agrees.
    for outcome in ("failed", "skipped"):
        detail["phases"][before][-1].update(outcome=outcome, teardown_error=True)
        if outcome == "skipped":
            detail["raw_teardown_failures"][before] = "masked cleanup failure"
        changed = json.dumps(detail).encode()
        execution.write_bytes(changed)
        history["delivery"]["artifacts"][str(execution)] = fingerprint(changed)
        with pytest.raises(ValueError, match="failure diagnostics disagree"):
            read_execution(history, historical=True)
    execution.write_bytes(raw)
    assert [item["phase"] for item in context["failures"][node]] == [phase, "???"]
    assert [item["worker"] for item in context["failures"][node]] == [
        failure["worker"] for failure in detail["failures"] if failure["nodeid"] == node
    ]


@pytest.mark.parametrize("conflict", ["stream", "junit", "stop"])
def test_delivery_preserves_disputed_failure(pytest_checkout, tmp_path, check_backend, monkeypatch, conflict):
    root, env = pytest_checkout
    monkeypatch.chdir(root)
    source = root / "tests/test_gate.py"
    source.write_text("def test_case(): pass\n")
    git(root, env, "add", "tests")
    run_gate = runner.run_gate

    def contradict(*args, **kwargs):
        run_gate(*args, **kwargs)
        directory = tmp_path / "conflict"
        if conflict == "junit":
            junit = directory / "pytest.xml"
            tree = ET.parse(junit)
            ET.SubElement(tree.find(".//testcase"), "failure")
            tree.write(junit)
        else:
            event = {"kind": "failure", "nodeid": "tests/test_gate.py::test_case", "phase": "call", "worker": "gw0"}
            (directory / "pytest-execution-failures.jsonl").write_text(json.dumps(event) + "\n")
        if conflict == "stop":
            signal.raise_signal(signal.SIGTERM)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "run_gate", contradict)
        check_backend("conflict", 143 if conflict == "stop" else 1, release=True)
    source.write_text("def test_other(): pass\n")
    lock = root / ".git/octopus-check/backend.lock"
    pending = lock.read_bytes()
    for cold in (True, False):
        blocked = check_backend(f"blocked-{cold}", 1, release=cold)
        assert blocked["returncode"] is None and "restore" in blocked["evidence_error"]
        assert pending and lock.read_bytes() == pending


def test_delivery_allows_new_cold_run_after_collection_error(pytest_checkout, check_backend):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    source.write_text("def test_broken(: pass\n")
    git(root, env, "add", "tests")
    failed = check_backend("broken", 1, release=True)
    assert "collection" in failed["evidence_error"]
    source.write_text("def test_fixed(): pass\n")
    assert check_backend("corrected", 0, release=True)["executed_files"] == 1


def test_delivery_follows_new_failures_even_without_published_passes(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    cold = tmp_path / "cold"
    result, _ = backend_check(root, env, cold, "--release")
    assert result.returncode == 1
    chain = [cold / "results.json"]

    def supplement(label, code, expected):
        source.write_text(code)
        plan = tmp_path / f"{label}.json"
        assert delivery_plan(root, env, plan)["targets"] == ["tests/test_gate.py"]
        result, row = backend_check(root, env, tmp_path / label)
        assert result.returncode == expected and row["action"] == "supplement", row
        chain.extend([plan, tmp_path / label / "results.json"])

    repaired = "def test_failure(): assert 1 == 1\n"
    supplement("new", repaired + "def test_new(): assert False\n", 1)
    source.write_text(repaired + "def test_new(): assert True\n")
    assert delivery_plan(root, env, tmp_path / "before-loss.json")["delivery_parent"]
    for path in (chain[-1], cold / "pytest.xml"):
        saved = path.read_bytes()
        path.unlink()
        assert "delivery_parent" not in delivery_plan(root, env, tmp_path / f"missing-{path.name}.json")
        rejected, row = backend_check(root, env, tmp_path / f"missing-{path.name}")
        assert rejected.returncode == 1 and row["returncode"] is None
        assert "run a cold release" in row["reason"]
        path.write_bytes(saved)
    supplement("both", repaired + "def test_new(): assert True\n", 0)
    supplement("lost", repaired, 0)
    omitted = verify_delivery(root, env, chain[0], *chain[3:])
    assert omitted.returncode == 1 and "unrelated" in omitted.stderr
    lost = verify_delivery(root, env, *chain)
    assert lost.returncode == 1 and "tests/test_gate.py::test_new" in lost.stderr


@pytest.mark.parametrize(("auto", "started", "repeat"), [(3, 2, False), (0, 0, False), (3, 2, True)])
def test_delivery_preserves_release_worker_settings(pytest_checkout, tmp_path, auto, started, repeat):
    root, env = pytest_checkout
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = str(auto)
    source = root / "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    for file in (source, peer, root / "tests/test_other.py"):
        file.write_text("def test_seed(): pass\n")
    if auto:
        assert backend_check(root, env, tmp_path / "seed")[0].returncode == 0
    # A serial controller can observe its own failure diagnostics as an
    # unknown shared write. Exercise its scheduling on a clean release.
    source.write_text("def test_count(): assert False\n" if auto else "def test_count(): assert 1\n")
    peer.write_text("def test_peer(): pass\n")
    if auto:
        # This two-file failure constrains the cold run even with auto=3.
        assert backend_check(root, env, tmp_path / "two")[0].returncode == 1
    cold = tmp_path / "cold"
    failed, row = backend_check(root, env, cold, "--release")
    assert failed.returncode == int(bool(auto)) and row["delivery"]["workers"] == started, row
    source.write_text("def test_count(): assert True\n")
    if repeat:
        cold = tmp_path / "again"
        green, row = backend_check(root, env, cold, "--release")
        assert green.returncode == 0 and row["delivery"]["workers"] == auto
        peer.write_text("def test_peer(): assert True\n")
    plan = tmp_path / "plan.json"
    assert delivery_plan(root, env, plan)["delivery_workers"] == (auto if repeat else started)
    passed, row = backend_check(root, env, tmp_path / "fixed")
    assert passed.returncode == 0 and row["executed_files"] == 1
    result = verify_delivery(root, env, cold / "results.json", plan, tmp_path / "fixed/results.json")
    if repeat:
        assert result.returncode == 1 and "test_count" in result.stderr and "worker" in result.stderr
        assert not result.stdout
        return
    assert "Scenario review required" in result.stderr, result.stderr
    context = json.loads(result.stdout)
    assert context["workers"] == started and context["requested_distribution"] == "loadfile"
    assert context["distribution"] == ("loadfile" if started else "no")


def test_delivery_survives_a_late_vitest_warning(vitest_checkout, tmp_path, monkeypatch):
    root, env = vitest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests", "web")
    replace = os.replace

    def reject_vitest(source, destination):
        if destination.name == "vitest-frontend.json":
            raise OSError("fixture late Vitest publication failure")
        replace(source, destination)

    gate = make_backend_gate(root)
    cold = tmp_path / "cold"
    # Exercise the release receipt writer without launching a live provider.
    summary = runner.results_summary
    live_digests = []

    def with_live_receipt(report):
        if report.get("state") == "complete":
            live = {"id": "codex-live-pytest", "status": "passed", "returncode": 0, "report": None}
            result = summary({**report, "gates": [*report["gates"], live]})
            live_digests.append(result["live_receipt_sha256"])
            return result
        return summary(report)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "results_summary", with_live_receipt)
        patch.setattr(os, "replace", reject_vitest)
        assert runner.run_checks(root, [gate, *make_vitest_gates(root, "frontend")], cold,
                                 cold=True, publish_ledger=True) == 1
    receipt = cold / "results.json"
    backend, frontend, live = json.loads(receipt.read_bytes())["gates"]
    assert live["id"] == "codex-live-pytest" and live_digests[0] != live_digests[-1]
    assert backend["failed_nodes"] and "fixture late Vitest" in frontend["cache_warning"]
    (root / "tests/test_gate.py").write_text("def test_failure(): assert True\n")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(runner.backend_plan(gate)))
    assert runner.run_checks(root, [gate], tmp_path / "fixed") == 0
    from scripts.backend_delivery import verify

    monkeypatch.chdir(root)
    context = verify([receipt, plan, tmp_path / "fixed/results.json"], None)
    assert set(context["failures"]) == set(backend["failed_nodes"])


@pytest.mark.parametrize("displaced", [False, True])
def test_delivery_keeps_new_failures_from_a_cold_run_without_passes(pytest_checkout, tmp_path, displaced):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    source.write_text("def test_initial(): pass\n")
    peer.write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    assert backend_check(root, env, tmp_path / "first", "--release")[0].returncode == 0
    shared = root / "tests/conftest.py"
    if displaced:
        shared.write_text("# Changed shared input\n")
    source.write_text("def test_new(): assert False\n")
    peer.write_text("def test_peer(): assert False\n")
    red, row = backend_check(root, env, tmp_path / "red", "--release")
    assert red.returncode == 1 and set(row["failed_nodes"]) == {
        "tests/test_gate.py::test_new", "tests/test_peer.py::test_peer",
    }
    ledger = json.loads((root / ".git/octopus-check/backend.json").read_text())
    assert not ledger["delivery"] and len(ledger["receipts"]) == 2
    assert row["delivery"]["review_only"] and not row["delivery"]["covered"]
    if displaced:
        assert len(ledger["passed"]) == 2
        [snapshot] = (root / ".git/octopus-check").glob("backend-selection-*.json")
        assert not json.loads(snapshot.read_text())["receipts"]
        shared.unlink()
    else:
        assert not ledger["passed"]
    source.write_text("def test_initial(): pass\n")
    peer.write_text("def test_peer(): assert True\n")
    cold = tmp_path / "green"
    assert backend_check(root, env, cold, "--release")[0].returncode == 0
    peer.write_text("def test_peer(): assert 1\n")
    plan = tmp_path / "plan.json"
    assert delivery_plan(root, env, plan)["targets"] == ["tests/test_peer.py"]
    assert backend_check(root, env, tmp_path / "last")[0].returncode == 0
    rejected = verify_delivery(root, env, cold / "results.json", plan, tmp_path / "last/results.json")
    assert rejected.returncode == 1 and "tests/test_gate.py::test_new" in rejected.stderr
    assert not rejected.stdout


@pytest.mark.parametrize("case", ["shrink", "first", "snapshot", "publication", "hidden"])
def test_delivery_replays_failures_independently_of_coverage(
    pytest_checkout, tmp_path, monkeypatch, check_backend, case,
):
    from scripts.backend_delivery import verify

    root, env = pytest_checkout
    monkeypatch.chdir(root)
    source = root / "tests/test_gate.py"
    other = root / "tests/test_other.py"
    peer = root / "tests/test_peer.py"
    for path in (source, other, peer):
        path.write_text("def test_seed(): pass\n")
    git(root, env, "add", "tests")
    gate = make_backend_gate(root)
    check_backend("seed", 0, release=case != "first")
    source.write_text("def test_new(): assert False\n")
    shared = root / "tests/conftest.py"
    if case == "shrink":
        other.write_text("# no selected cases\n")
        assert runner.backend_plan(gate)["targets"] == ("tests/test_gate.py", "tests/test_other.py")
    elif case == "hidden":
        source.write_text("""
import pytest
@pytest.fixture
def cleanup():
    yield
    raise RuntimeError("cleanup")
@pytest.mark.xfail(reason="expected call")
def test_new(cleanup): assert False
""")
    elif case != "publication":
        shared.write_text("# different shared inputs\n")
        for path in (other, peer):
            path.write_text("def test_seed(): assert False\n")
    replace = os.replace

    def reject_cache(src, dest):
        if case == "publication" and dest.name == "backend.json":
            if json.loads((tmp_path / "fault/results.json").read_bytes())["state"] == "complete":
                raise OSError("coverage publication failed")
        if dest.name.startswith("backend-selection-"):
            raise OSError("snapshot unavailable")
        replace(src, dest)

    with monkeypatch.context() as patch:
        if case in ("snapshot", "publication"):
            patch.setattr(os, "replace", reject_cache)
        failed = check_backend("fault", 1, release=case != "shrink")
    node = "tests/test_gate.py::test_new"
    assert node in failed["failed_nodes"] and not failed["evidence_error"]
    saved = json.loads((root / ".git/octopus-check/backend.json").read_bytes())
    assert not saved["delivery"] and saved["receipts"][-1] == vars(runner.DeliveryReference.from_failure(failed))
    if case == "shrink":
        assert failed["action"] == "supplement" and failed["rebuild_reason"]
    if case == "snapshot":
        assert "snapshot unavailable" in failed["cache_warning"]
    if case == "publication":
        assert "coverage publication failed" in failed["cache_warning"]
    if case == "hidden":
        assert failed["returncode"] == 0 and failed["first_failure"]["phase"] == "teardown"
    shared.unlink(missing_ok=True)
    source.write_text("def test_new(): assert True\n" if case == "hidden" else "def test_seed(): pass\n")
    for path in (other, peer):
        path.write_text("def test_seed(): pass\n")
    check_backend("green", 0, release=True)
    peer.write_text("def test_seed(): assert 1\n")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(runner.backend_plan(gate)))
    assert check_backend("last", 0)["action"] == "supplement"
    chain = [tmp_path / "green/results.json", plan, tmp_path / "last/results.json"]
    if case == "hidden":
        context = verify(chain, None)
        assert context["failures"][node][0]["report"] == failed["report"]
        assert context["regression"][node]["report"] == str(tmp_path / "green/pytest.xml")
    else:
        with pytest.raises(ValueError, match=f"Original failures without a final pass: .*{node}"):
            verify(chain, None)


def test_repeat_cold_run_keeps_the_original_scenario(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    peer.write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    original, failure = backend_check(root, env, tmp_path / "first", "--release")
    assert original.returncode == 1
    source.write_text("def test_failure(): pass\n")
    cold = tmp_path / "second"
    assert backend_check(root, env, cold, "--release")[0].returncode == 0
    peer.write_text("def test_peer(): assert 1\n")
    plan = tmp_path / "plan.json"
    assert delivery_plan(root, env, plan)["targets"] == ["tests/test_peer.py"]
    assert backend_check(root, env, tmp_path / "last")[0].returncode == 0
    chain = [cold / "results.json", plan, tmp_path / "last/results.json"]
    pending = verify_delivery(root, env, *chain)
    assert "Scenario review required" in pending.stderr
    context = json.loads(pending.stdout)
    review = tmp_path / "review.json"
    review.write_text(json.dumps({"context": context, "reviewer": "fixture reviewer",
                                  "verdict": "preserved", "scenarios": {}}))
    rejected = verify_delivery(root, env, *chain, "--review", review)
    assert rejected.returncode == 1 and "Incomplete failure review" in rejected.stderr
    assert context["failures"]["tests/test_gate.py::test_failure"][0]["report"] == failure["report"]


def test_delivery_rejects_a_new_release_or_hook_between_preview_and_supplement(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    cold = tmp_path / "cold"
    other = tmp_path / "other"
    plan = tmp_path / "plan.json"
    original = source.read_bytes()
    assert backend_check(root, env, cold, "--release")[0].returncode == 1
    source.write_text("def test_failure(): assert True\n")
    assert delivery_plan(root, env, plan)["delivery_parent"]
    source.write_bytes(original)
    failed, row = backend_check(root, env, other, "--release")
    assert failed.returncode == 1 and row["executed_files"] == 2
    source.write_text("def test_failure(): assert True\n")
    assert backend_check(root, env, tmp_path / "fixed")[0].returncode == 0
    for first in (cold, other):
        rejected = verify_delivery(root, env, first / "results.json", plan, tmp_path / "fixed/results.json")
        assert rejected.returncode == 1 and not rejected.stdout
    source.write_text("def test_failure(): assert 2 == 2\n")
    git(root, env, "add", "tests")
    assert delivery_plan(root, env, plan)["delivery_parent"]
    hook, row = backend_check(root, env, tmp_path / "hook", staged=True)
    assert hook.returncode == 0 and row["executed_files"] == 1
    hit, row = backend_check(root, env, tmp_path / "hit")
    assert hit.returncode == 0 and row["executed_files"] == 0
    assert not json.loads((root / ".git/octopus-check/backend.json").read_text())["delivery"]
    for entry in ("hook", "hit"):
        rejected = verify_delivery(root, env, other / "results.json", plan, tmp_path / entry / "results.json")
        assert rejected.returncode == 1 and "Missing delivery" in rejected.stderr


@pytest.mark.parametrize("removed", ["assert count == 2", "assert ready.wait(1)"])
def test_green_supplement_cannot_replace_review_of_a_weakened_test(pytest_checkout, tmp_path, removed):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    original = """from threading import Event, Thread
def test_count():
    ready = Event()
    values = [1]
    def publish():
        ready.set()
    producer = Thread(target=publish)
    producer.start()
    assert ready.wait(1)
    count = len(values)
    producer.join()
    assert count == 2
"""
    source.write_text(original)
    git(root, env, "add", "tests")
    cold = tmp_path / "cold"
    assert backend_check(root, env, cold, "--release")[0].returncode == 1
    fixed = original.replace("values = [1]", "values = [1, 2]")
    chain = [cold / "results.json"]
    review = tmp_path / "review.json"
    for label, code in (("fixed", fixed), ("weakened", fixed.replace(removed, ""))):
        source.write_text(code)
        plan = tmp_path / f"{label}.json"
        assert delivery_plan(root, env, plan)["delivery_parent"]
        assert backend_check(root, env, tmp_path / label)[0].returncode == 0
        chain.extend([plan, tmp_path / label / "results.json"])
        pending = verify_delivery(root, env, *chain)
        assert pending.returncode == 1 and "Scenario review required" in pending.stderr
        if label == "weakened":
            stale = verify_delivery(root, env, *chain, "--review", review)
            assert stale.returncode == 1 and "different candidate" in stale.stderr
        context = json.loads(pending.stdout)
        node = "tests/test_gate.py::test_count"
        reference = context["regression"][node]
        scenario = {"trigger": "release after producer signal", "assertion": "count == 2",
                    "observation": "count of one fails", "ordering": "controlled", "sequence": "wait before sampling",
                    "regression": reference, "evidence": reference}
        record = {"context": context, "reviewer": "fixture reviewer",
                  "verdict": "preserved" if label == "fixed" else "weakened",
                  "scenarios": {node: scenario}}
        if label == "fixed":
            prior = reference
        else:
            for key in ("regression", "evidence"):
                for invalid in (None, prior, {**reference, "report": str(tmp_path / "missing.xml")}):
                    review.write_text(json.dumps({**record, "verdict": "preserved",
                                                  "scenarios": {node: {**scenario, key: invalid}}}))
                    rejected = verify_delivery(root, env, *chain, "--review", review)
                    assert rejected.returncode == 1 and "Wrong" in rejected.stderr
        review.write_text(json.dumps(record))
        result = verify_delivery(root, env, *chain, "--review", review)
        assert result.returncode == (0 if label == "fixed" else 1), result.stderr


def test_cold_release_runs_one_controller_and_rejects_ignored_drift(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    tests = root / "tests"
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    (tests / "test_wiki_probe.py").write_text(
        "import pytest\n"
        "@pytest.mark.xfail(run=False, reason='not run')\ndef test_not_run(): pass\n"
        "@pytest.mark.xfail(reason='')\ndef test_xfail(): assert False\n"
        "@pytest.mark.xfail\ndef test_xpass(): pass\n"
    )
    controllers = tmp_path / "controllers.txt"
    (tests / "conftest.py").write_text(f"""
from pathlib import Path
def pytest_sessionstart(session):
    if not hasattr(session.config, 'workerinput'):
        with Path({str(controllers)!r}).open('a') as stream:
            print(session.config.args, file=stream)
""")
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    output = tmp_path / "release-cold"
    result = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert controllers.read_text().splitlines() == ["['tests/']"]
    evidence = json.loads((output / "results.json").read_text())
    assert evidence["success"] and evidence["inputs_changed"] is False
    assert {"head", "inputs_sha256", "env_sha256"} <= evidence.keys()
    assert {"inputs_before", "inputs_after"}.isdisjoint(evidence)
    [gate] = evidence["gates"]
    assert gate["counts"] == {"total": 4, "passed": 2, "failed": 0, "skipped": 2, "errors": 0}
    assert {"argv", "modules"}.isdisjoint(gate)
    assert len(ET.parse(gate["report"]).findall(".//testcase")) == 4
    diagnostics = json.loads((output / "pytest-execution.json").read_text())
    assert diagnostics["workers_started"] == 2 and diagnostics["distribution"] == "loadfile"
    empty = next(item for item in diagnostics["skip_reports"] if item["reason"] == "")
    for key in ("code", "reason"):
        original = empty.pop(key)
        with pytest.raises(ValueError, match="Invalid pytest xfail reason"):
            runner.verify_skips(diagnostics, [], {}, {})
        empty[key] = original
    empty["reason"] = "altered explanation"
    with pytest.raises(ValueError, match="JUnit skip reasons"):
        validate_execution(native_cases(diagnostics), diagnostics, 0, Path(gate["report"]).read_bytes())

    # Cold --ci with worksteal detects ignored fixture drift after execution.
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    fixture = tests / "generated.json"
    fixture.write_text("1")
    (root / ".gitignore").write_text("tests/generated.json\n")
    (tests / "test_gate.py").write_text(
        f"from pathlib import Path\ndef test_edit(): Path({str(fixture)!r}).write_text('2')\n"
    )
    drift_out = tmp_path / "ci-drift"
    assert runner.run_checks(root, [make_backend_gate(root, dist="worksteal")], drift_out, cold=True) == 1
    drift = json.loads((drift_out / "results.json").read_text())
    assert drift["inputs_changed"] and not drift["success"]
    assert "tests/generated.json" in drift["evidence_errors"][0]
    assert json.loads((drift_out / "pytest-execution.json").read_text())["distribution"] == "worksteal"


@pytest.mark.parametrize("kind", ["assertion", "call", "setup"])
def test_local_release_revokes_matching_backend_pass_on_confirmed_failure(pytest_checkout, tmp_path, check_backend, kind):
    root, env = pytest_checkout
    fail = tmp_path / "fail"
    source = root / "tests/test_gate.py"
    trigger = f"if Path({str(fail)!r}).exists():"
    if kind == "setup":
        scenario = f"@pytest.fixture(autouse=True)\ndef setup():\n    {trigger}\n        raise RuntimeError('setup')\n"
        test = "def test_gate(): pass\n"
    else:
        scenario = ""
        failure = "assert False" if kind == "assertion" else "raise RuntimeError('call')"
        test = f"def test_gate():\n    {trigger}\n        {failure}\n"
    source.write_text(f"from pathlib import Path\nimport pytest\n{scenario}{test}")
    if kind != "assertion":
        (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")

    check_backend("green", 0, release=True)
    ledger = root / ".git/octopus-check/backend.json"
    assert ledger.exists()

    fail.touch()
    gate = check_backend("failed", 1, release=True)
    assert gate["failed_nodes"] == ["tests/test_gate.py::test_gate"]
    execution = json.loads(Path(gate["execution_context"]).read_text())
    [failure] = execution["failures"]
    assert failure["phase"] == ("setup" if kind == "setup" else "call")
    assert failure.get("assertion", False) is (kind == "assertion")
    label = "error" if kind == "setup" else "failure"
    assert ET.parse(gate["report"]).find(f".//{label}") is not None
    assert all(worker["process_returncode"] == 0 for worker in execution["workers"].values())
    timing = tmp_path / "failed/pytest-execution-timing.json"
    assert json.loads(timing.read_text())["complete"] is True
    assert list(json.loads(ledger.read_text())["passed"]) == (["tests/test_peer.py"] if kind == "call" else [])
    assert gate["failed_files"] == ["tests/test_gate.py"]

    fail.unlink()
    staged_gate = check_backend("staged", 0, staged=True)
    assert staged_gate["action"] == ("supplement" if kind == "call" else "run")
    assert staged_gate["reused_files"] == int(kind == "call")
    assert staged_gate["executed_files"] == (2 if kind == "setup" else 1)


@pytest.mark.parametrize(("entry", "prior"), [
    ("release", "same"), ("release", "changed"), ("staged", "changed"), ("local", "none"),
])
def test_teardown_revocation_retains_parameter_selection_across_retries(pytest_checkout, tmp_path, check_backend, entry, prior):
    root, env = pytest_checkout
    fail, short = tmp_path / "fail", tmp_path / "short"
    name = "tests/test_gate.py"
    source = f"""
import pytest
from pathlib import Path

@pytest.fixture
def cleanup(value):
    yield
    if value == "b" and Path({str(fail)!r}).exists():
        raise RuntimeError("teardown failed")

@pytest.mark.parametrize("value", ["a"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_value(value, cleanup): pass
"""
    ledger = root / ".git/octopus-check/backend.json"
    if prior != "none":
        (root / name).write_text(source.replace('["a", "b"]', '["a", "old"]') if prior == "changed" else source)
        git(root, env, "add", "tests")
        check_backend("green", 0, release=True)
        original = json.loads(ledger.read_text())
    (root / name).write_text(source)
    git(root, env, "add", "tests")
    fail.touch()
    row = check_backend("failed", 1, release=entry == "release", staged=entry == "staged")
    assert not row["evidence_error"]
    assert row["failed_nodes"] == [name + "::test_value[b]"] and row["first_failure"]["phase"] == "teardown"
    expected = [name + "::test_value[a]", name + "::test_value[b]"]
    assert sorted(json.loads(Path(row["execution_context"]).read_text())["phases"]) == expected
    current_key = backend_inputs(root, output=tmp_path / "snapshot").files[name]
    if prior != "none":
        assert (original["selection"][name]["key"] != current_key) == (prior == "changed")
    revoked = json.loads(ledger.read_text())
    assert not revoked["passed"] and revoked["selection"][name] == {"key": current_key, "nodes": expected}

    fail.unlink()
    short.touch()
    row = check_backend("missing", 1, staged=entry == "local")
    assert row["returncode"] == 0 and "test_value[b]" in row["evidence_error"]
    revoked = json.loads(ledger.read_text())
    assert not revoked["passed"] and revoked["selection"][name] == {"key": current_key, "nodes": expected}

    short.unlink()
    row = check_backend("restored", 0, staged=True)
    detail = json.loads(Path(row["execution_context"]).read_text())
    assert detail["targets"] == (["tests/"] if entry == "release" or prior == "none" else [name])
    assert sorted(detail["phases"]) == expected and json.loads(ledger.read_text())["passed"] == {name: current_key}


def break_pytest_stream(root, fault, stream):
    with (root / "scripts/pytest_worker/sitecustomize.py").open("a") as startup:
        startup.write(f"""
open_path = Path.open
def broken_stream(self, mode='r', *args, **kwargs):
    if self.name.endswith('-execution-{stream}.jsonl') and mode in ('xb', 'ab') and Path({str(fault)!r}).exists():
        raise OSError('fixture stream unavailable')
    return open_path(self, mode, *args, **kwargs)
Path.open = broken_stream
""")


@pytest.mark.parametrize("problem", ["timing", "failures", "cancel"])
def test_delivery_retains_native_failure_before_receipt(
    pytest_checkout, tmp_path, monkeypatch, check_backend, problem,
):
    from scripts.backend_delivery import verify

    root, env = pytest_checkout
    monkeypatch.chdir(root)
    source = root / "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    source.write_text("def test_original(): assert False\n")
    peer.write_text("def test_peer(): pass\n")
    fault = tmp_path / "omit-stream"
    ledger = root / ".git/octopus-check/backend.json"
    write = runner.atomic_json

    def cancel_after_failure(path, value, **kwargs):
        write(path, value, **kwargs)
        if path == ledger and value["failed"]:
            signal.raise_signal(signal.SIGTERM)

    if problem != "cancel":
        break_pytest_stream(root, fault, problem)
        fault.touch()
    git(root, env, "add", "tests", "scripts")
    with monkeypatch.context() as patch:
        if problem == "cancel":
            patch.setattr(runner, "atomic_json", cancel_after_failure)
        failed = check_backend("failed", 143 if problem == "cancel" else 1, release=True)
    node = "tests/test_gate.py::test_original"
    assert failed["failed_nodes"] == [node] and not failed["evidence_error"]
    saved = json.loads(ledger.read_bytes())
    assert saved["failed"] and not saved["passed"] and not saved["delivery"]
    [reference] = saved["receipts"]
    observation = reference["failure"]
    assert observation["delivery"]["review_only"] and not observation["delivery"]["covered"]
    assert set(observation["delivery"]["files"]) == {"tests/test_gate.py"}
    if problem == "cancel":
        assert json.loads((tmp_path / "failed/results.json").read_bytes())["state"] == "interrupted"
        source.write_text("def test_original(): assert True\n")
    else:
        assert "incomplete" in failed["cache_warning"].lower()
        fault.unlink()
        source.write_text("def test_other(): pass\n")
    check_backend("green", 0, release=True)
    peer.write_text("def test_peer(): assert 1\n")
    plan = tmp_path / "plan.json"
    gate = make_backend_gate(root)
    preview = runner.backend_plan(gate)
    assert preview.get("delivery_parent"), preview
    plan.write_text(json.dumps(preview))
    assert check_backend("last", 0)["action"] == "supplement"
    chain = [tmp_path / "green/results.json", plan, tmp_path / "last/results.json"]
    if problem == "cancel":
        context = verify(chain, None)
        assert context["failures"][node][0]["report"] == failed["report"]
        assert context["regression"][node]["report"] == str(tmp_path / "green/pytest.xml")
        # A failure reference must stand on its own if the interrupted
        # run never replaced its progress report.
        (tmp_path / "failed/results.json").unlink()
        assert verify(chain, None) == context
        before = ledger.read_bytes()
        changed = json.loads(before)
        changed["receipts"][0]["failure"]["returncode"] = 0
        ledger.write_text(json.dumps(changed))
        with pytest.raises(ValueError, match="Invalid backend failure evidence"):
            verify(chain, None)
        ledger.write_bytes(before)
        junit = Path(failed["report"])
        junit.write_bytes(junit.read_bytes() + b" ")
        with pytest.raises(ValueError, match="Changed pytest execution"):
            verify(chain, None)
    else:
        with pytest.raises(ValueError, match=f"Original failures without a final pass: .*{node}"):
            verify(chain, None)


@pytest.mark.parametrize("problem", ["crash", "missing-junit", "wrong-junit", "timing"])
def test_release_does_not_restore_revoked_pass_on_incomplete_evidence(pytest_checkout, tmp_path, check_backend, problem):
    root, env = pytest_checkout
    fault = tmp_path / "fault"
    (root / "tests/test_gate.py").write_text(f"""
from pathlib import Path
import os

def test_gate():
    if Path({str(fault)!r}).exists():
        if {problem!r} == 'crash':
            os._exit(17)
        assert False
""")
    if problem.endswith("junit"):
        (root / "tests/conftest.py").write_text(f"""
from pathlib import Path

def pytest_unconfigure(config):
    if not hasattr(config, 'workerinput') and Path({str(fault)!r}).exists():
        report = Path(config.option.xmlpath)
        if {problem!r} == 'missing-junit':
            report.unlink()
        else:
            report.write_text(report.read_text().replace('failures="1"', 'failures="0"'))
""")
    if problem == "timing":
        break_pytest_stream(root, fault, "timing")
    git(root, env, "add", "tests", "scripts")
    check_backend("green", 0, release=True)
    ledger = root / ".git/octopus-check/backend.json"
    before = ledger.read_bytes()

    fault.touch()
    gate = check_backend("failed", 1, release=True)
    assert gate["status"] == "failed"
    if problem == "timing":
        assert "Pytest phase timing is incomplete" in gate["cache_warning"]
        assert gate["failed_nodes"] == ["tests/test_gate.py::test_gate"]
    else:
        expected = {"crash": "workers did not finish normally", "missing-junit": "pytest.xml",
                    "wrong-junit": "Native JUnit suite counts disagree"}
        assert expected[problem] in gate["reason"], gate
    assert json.loads(before)["passed"] and not json.loads(ledger.read_text())["passed"]
    fault.unlink()
    gate = check_backend("staged", 0, staged=True)
    assert (gate["executed_files"], gate["reused_files"]) == (1, 0)


@pytest.mark.parametrize("failure", ["assert False", "raise RuntimeError('unexpected call failure')", "pytest.skip('gap')"])
def test_release_failure_preserves_other_environment_pass_before_dispatch(
    pytest_checkout, tmp_path, check_backend, failure,
):
    root, env = pytest_checkout
    fail = tmp_path / "fail"
    (root / "tests/test_gate.py").write_text(f"""
import pytest
from pathlib import Path

def test_gate():
    if Path({str(fail)!r}).exists():
        {failure}
""")
    git(root, env, "add", "tests")
    ledger = root / ".git/octopus-check/backend.json"
    gate = check_backend("prior-loadfile", 0, release=True)
    assert json.loads(Path(gate["execution_context"]).read_text())["distribution"] == "loadfile"
    other_ledger = ledger.read_bytes()
    fail.touch()
    gate = check_backend("failed-worksteal", 1, dist="worksteal", release=True)
    if failure.startswith("pytest.skip"):
        assert not gate["failed_files"] and gate["coverage_gaps"][0]["file"] == "tests/test_gate.py"
        assert ledger.read_bytes() == other_ledger
    else:
        assert gate["failed_files"] == ["tests/test_gate.py"]
        assert_only_failure_added(ledger, other_ledger, gate)
    assert json.loads(Path(gate["execution_context"]).read_text())["distribution"] == "worksteal"
    fail.unlink()
    gate = check_backend("staged", 0, staged=True)
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("reuse", 0, 1)


@pytest.mark.parametrize("fault", ["skip", "lost-junit", "missing-count"])
def test_combined_release_codex_fault_revokes_failed_backend_pass(
    pytest_checkout, tmp_path, monkeypatch, fault, _hermetic_execution_boundary,
):
    root, env = pytest_checkout
    fail = tmp_path / "fail"
    (root / "tests/test_gate.py").write_text(
        f"import pytest\nfrom pathlib import Path\ndef test_gate(): assert not Path({str(fail)!r}).exists()\n"
        "@pytest.mark.real\n@pytest.mark.real_codex\ndef test_live():\n"
        + ("    pytest.skip('unavailable')\n" if fault == "skip" else "    pass\n")
    )
    (root / "tests/conftest.py").write_text(
        'def pytest_addoption(parser): parser.addoption("--run-real", action="store_true")\n'
    )
    for name in ("codex_live_selection.py", "codex_live_evidence.py"):
        shutil.copy2(PROJECT / "scripts" / name, root / "scripts")
    (root / "scripts/codex_live.py").write_text(f"""
import json
import sys
from pathlib import Path
sys.path.insert(0, {str(PROJECT)!r})
from scripts import codex_live
codex_live.ROOT = Path.cwd()
execute = codex_live.execute
def controlled(*args, **kwargs):
    kwargs["proxy"].record("models.example", 443, "forwarded")
    code = execute(*args, **kwargs)
    if {fault!r} == "lost-junit":
        kwargs["log"].with_name("pytest.xml").unlink()
    return code
codex_live.execute = controlled
code = codex_live.main()
if {fault!r} == "missing-count":
    report = Path(sys.argv[sys.argv.index("--output") + 1]) / "result.json"
    details = json.loads(report.read_text())
    del details["suites"]["pytest"]["passed"]
    report.write_text(json.dumps(details))
raise SystemExit(code)
""")
    git(root, env, "add", "tests", "scripts")
    login = tmp_path / "selected"
    login.mkdir()
    (login / "auth.json").write_text("fixture")
    (login / "codex").symlink_to(sys.executable)
    _hermetic_execution_boundary.allow_fake_executable(login / "codex")
    monkeypatch.setenv("CODEX_HOME", str(login))
    monkeypatch.setenv("PATH", str(login), prepend=os.pathsep)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    backend = make_backend_gate(root)
    [live] = [g for g in runner.release_gates(root, supervisor=False, codex_full=True) if g.id == "codex-live-pytest"]
    assert runner.run_checks(root, [backend], tmp_path / "seed", cold=True, publish_ledger=True) == 0
    ledger = root / ".git/octopus-check/backend.json"
    assert json.loads(ledger.read_text())["passed"]

    def staged_counts(name):
        out = tmp_path / name
        assert runner.run_checks(root, [backend], out, staged=True) == 0
        [row] = json.loads((out / "results.json").read_text())["gates"]
        return row["executed_files"], row["reused_files"]

    assert staged_counts("before") == (0, 1)
    fail.touch()
    output = tmp_path / "release"
    assert runner.run_checks(root, [backend, live], output, cold=True, publish_ledger=True) == 1
    receipt = json.loads((output / "results.json").read_text())
    failed, live_row = receipt["gates"]
    assert failed["failed_files"] == ["tests/test_gate.py"]
    assert live_row["status"] == "failed" and live_row["rerun"] == {"scope": "full"}
    if fault == "skip":
        assert live_row["counts"]["skipped"] == 1
    elif fault == "lost-junit":
        assert "pytest.xml" in json.loads(Path(live_row["report"]).read_text())["errors"][0]
    else:
        assert live_row["returncode"] == 0 and live_row["counts"] is None
        assert "passed" in live_row["evidence_error"]
    assert not json.loads(ledger.read_text())["passed"]
    assert receipt["inputs_changed"] is False and not receipt["success"]
    fail.unlink()
    assert staged_counts("after") == (1, 0)


@pytest.mark.parametrize("change", ["added", "modified", "removed", "frontend-only"])
def test_combined_release_rechecks_backend_files_after_the_environment_probe(pytest_checkout, tmp_path, monkeypatch, change):
    root, _ = pytest_checkout
    fail = tmp_path / "fail"
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_gate(): assert not Path({str(fail)!r}).exists()\n"
    )
    shared = root / "tests/shared-fixture.json"
    frontend = root / "web/src/fixture.txt"
    frontend.parent.mkdir()
    frontend.write_text("initial\n")
    if change != "added":
        shared.write_text("1\n")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    backend = make_backend_gate(root)
    other = runner.Gate("other", "other gate", (str(root / ".venv/bin/python"), "-c", "pass"), root, "fixture")
    assert runner.run_checks(root, [backend, other], tmp_path / "green", cold=True, publish_ledger=True) == 0
    ledger = root / ".git/octopus-check/backend.json"
    before = ledger.read_bytes()

    fail.touch()
    out = tmp_path / "failed"
    formal_inputs = runner.formal_inputs
    injected = False

    def change_after_environment(checkout, distribution):
        nonlocal injected
        identity = formal_inputs(checkout, distribution)
        progress = json.loads((out / "results.json").read_text())
        if not injected and progress["gates"][1]["returncode"] == 0:
            assert progress["state"] == "incomplete"
            injected = True
            if change == "removed":
                shared.unlink()
            elif change == "frontend-only":
                frontend.write_text("changed\n")
            else:
                shared.write_text("2\n")
        return identity

    monkeypatch.setattr(runner, "formal_inputs", change_after_environment)
    assert runner.run_checks(root, [backend, other], out, cold=True, publish_ledger=True) == 1
    summary = json.loads((out / "results.json").read_text())
    assert injected and summary["inputs_changed"] is True
    assert summary["gates"][0]["failed_files"] == ["tests/test_gate.py"]
    changed = frontend if change == "frontend-only" else shared
    assert summary["changed_paths"] == [str(changed.relative_to(root))]
    revoked = json.loads(ledger.read_text())
    assert not revoked["passed"] and revoked["selection"] == json.loads(before)["selection"]


def test_combined_release_cannot_use_frontend_symlink_to_certify_backend_plugin(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    (root / "tests/__init__.py").touch()
    (root / "tests/conftest.py").write_text("pytest_plugins = ('tests.test_gate',)\n")
    (root / "tests/test_gate.py").write_text("def test_gate(): pass\n")
    alias = root / "web/src/fixture-alias.txt"
    alias.parent.mkdir()
    alias.symlink_to("../../tests/test_gate.py")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    backend = make_backend_gate(root)
    other = runner.Gate("other", "other gate", (str(root / ".venv/bin/python"), "-c", "pass"), root, "fixture")

    for label, gates in (("single", [backend]), ("combined", [backend, other])):
        out = tmp_path / label
        assert runner.run_checks(root, gates, out, cold=True, publish_ledger=True) == 1
        gate = json.loads((out / "results.json").read_text())["gates"][0]
        assert gate["returncode"] == 0
        assert "Move pytest plugins out of independently reusable test files" in gate["reason"]
        execution = json.loads(Path(gate["execution_context"]).read_text())
        assert "tests/test_gate.py" in execution["checkout_plugins"]
        assert not (root / ".git/octopus-check/backend.json").exists()


def test_combined_release_cannot_publish_pytest_pass_for_inputs_it_did_not_run(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    shared = root / "tests/shared-fixture.txt"
    shared.write_text("accepted\n")
    (root / "tests/test_gate.py").write_text(
        "from pathlib import Path\ndef test_gate():\n"
        "    assert Path('tests/shared-fixture.txt').read_text() == 'accepted\\n'\n"
    )
    git(root, env, "add", "tests")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    backend = make_backend_gate(root)
    other = runner.Gate("other", "other gate", (str(root / ".venv/bin/python"), "-c", "pass"), root, "fixture")
    out = tmp_path / "combined"
    execution = out / "pytest-execution.json"
    capture = runner.backend_inputs
    environment = runner.formal_inputs

    def edit_after_combined_sample(*args, **kwargs):
        snapshot = capture(*args, **kwargs)
        if kwargs.get("all_gates"):
            shared.write_text("rejected\n")
        return snapshot

    def restore_for_execution(*args, **kwargs):
        if not execution.exists():
            shared.write_text("accepted\n")
        return environment(*args, **kwargs)

    with monkeypatch.context() as hooks:
        hooks.setattr(runner, "backend_inputs", edit_after_combined_sample)
        hooks.setattr(runner, "formal_inputs", restore_for_execution)
        assert runner.run_checks(root, [backend, other], out, cold=True, publish_ledger=True) == 0
    summary = json.loads((out / "results.json").read_text())
    assert summary["inputs_changed"] is False and summary["gates"][0]["counts"]["passed"] == 1
    assert shared.read_text() == "rejected\n"

    git(root, env, "add", "tests/shared-fixture.txt")
    staged_out = tmp_path / "staged"
    result = runner.run_checks(root, [backend], staged_out, staged=True)
    [staged] = json.loads((staged_out / "results.json").read_text())["gates"]
    assert result == 1 and staged["action"] == "run" and staged["executed_files"] == 1
    assert staged["failed_nodes"] == ["tests/test_gate.py::test_gate"]


def test_edit_after_release_receipt_does_not_change_settlement(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    test = root / "tests/test_gate.py"
    test.write_text("def test_gate(): pass\n")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gates = [make_backend_gate(root), *make_vitest_gates(root, "frontend")]
    assert runner.run_checks(root, gates, tmp_path / "green", cold=True, publish_ledger=True) == 0
    ledger_dir = root / ".git/octopus-check"
    backend = ledger_dir / "backend.json"
    frontend = ledger_dir / "vitest-frontend.json"
    original_key = json.loads(backend.read_text())["passed"]["tests/test_gate.py"]
    atomic_json = runner.atomic_json
    injected = False

    def edit_after_final_summary(path, payload, **options):
        nonlocal injected
        saved = atomic_json(path, payload, **options)
        if path.name == "results.json" and payload["state"] == "complete" and not injected:
            injected = True
            test.write_text("def test_gate(\n")
        return saved

    monkeypatch.setattr(runner, "atomic_json", edit_after_final_summary)
    out = tmp_path / "combined"
    assert runner.run_checks(root, gates, out, cold=True, publish_ledger=True) == 0
    report = json.loads((out / "results.json").read_text())
    backend_row, vitest_row = report["gates"]
    assert injected and report["success"] and report["exit_code"] == 0
    assert backend_row["status"] == vitest_row["status"] == "passed"
    assert json.loads(backend.read_text())["passed"]["tests/test_gate.py"] == original_key
    assert frontend.is_file()
    retry = tmp_path / "retry"
    assert runner.run_checks(root, gates, retry) == 1
    changed, unchanged = json.loads((retry / "results.json").read_text())["gates"]
    assert changed["status"] == "failed" and changed.get("action") != "reuse"
    assert unchanged["action"] == "reuse"


def test_release_partial_worksteal_results_replace_loadfile_ledger(pytest_checkout, tmp_path, check_backend):
    root, env = pytest_checkout
    fail = tmp_path / "fail"
    short = tmp_path / "short"
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_gate(): assert not Path({str(fail)!r}).exists()\n"
    )
    (root / "tests/test_peer.py").write_text(f"""
from pathlib import Path
import pytest

@pytest.mark.parametrize("value", ["a"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_peer(value): pass
""")
    git(root, env, "add", "tests")
    check_backend("green-loadfile", 0, release=True)
    ledger = root / ".git/octopus-check/backend.json"
    before = json.loads(ledger.read_text())

    fail.touch()
    failed = check_backend("partial-worksteal", 1, release=True, dist="worksteal")
    assert json.loads(Path(failed["execution_context"]).read_text())["distribution"] == "worksteal"
    after = json.loads(ledger.read_text())
    assert after["shared_key"] != before["shared_key"]
    assert list(after["passed"]) == ["tests/test_peer.py"]
    assert active_failures(after)["tests/test_gate.py"]["nodes"] == ["tests/test_gate.py::test_gate"]

    fail.unlink()
    short.touch()
    row = check_backend("lost-loadfile", 1, staged=True)
    assert row["returncode"] == 0 and "test_peer[b]" in row["evidence_error"]
    assert after["delivery"] and json.loads(ledger.read_text()) == {**after, "delivery": None}
    short.unlink()
    gate = check_backend("staged-loadfile", 0, staged=True)
    assert gate["reason"] == "shared backend inputs changed"
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("run", 2, 0)
    short.touch()
    row = check_backend("lost-worksteal", 1, dist="worksteal")
    assert row["returncode"] == 0 and "test_peer[b]" in row["evidence_error"]


def test_release_runs_with_pending_failure_when_diagnostic_write_fails(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    ready = tmp_path / "ready"
    source = root / "tests/test_gate.py"
    source.write_text(f"from pathlib import Path\ndef test_pending(): assert Path({str(ready)!r}).exists()\n")
    directory = root / ".git/octopus-check"
    ledger = directory / "backend.json"

    def preview():
        result = subprocess.run(["./scripts/check.sh", "--gate", "pytest", "--plan"], cwd=root, env=env,
                                text=True, capture_output=True, timeout=15, check=True)
        return json.loads(result.stdout)

    failed, original = backend_check(root, env, tmp_path / "initial", "--release")
    assert failed.returncode == 1 and original["failed_nodes"] == ["tests/test_gate.py::test_pending"]
    before = ledger.read_bytes()
    assert not json.loads(before)["passed"]
    plan = preview()
    assert plan["latest_failure"]["report"] == original["report"]
    ready.touch()
    directory.chmod(0o500)
    try:
        result, row = backend_check(root, env, tmp_path / "read-only", "--release")
    finally:
        directory.chmod(0o700)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "attempt diagnostics" in row["cache_warning"]
    assert row["executed_files"] == 1 and row["reused_files"] == 0
    detail = json.loads(Path(row["execution_context"]).read_bytes())
    assert detail["targets"] == ["tests/"]
    assert detail["phases"]["tests/test_gate.py::test_pending"][1]["outcome"] == "passed"
    assert ledger.read_bytes() == before

    def artifacts():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir() if p.is_file()}

    unchanged = artifacts()
    pending = preview()
    assert pending["latest_failure"] is None and pending["targets"] == plan["targets"]
    assert artifacts() == unchanged
    ready.unlink()
    retried, latest = backend_check(root, env, tmp_path / "retry", "--release")
    assert retried.returncode == 1 and preview()["latest_failure"]["report"] == latest["report"]


def test_local_release_publishes_backend_ledger_for_commit_reuse_while_ci_and_failures_do_not(
    pytest_checkout, tmp_path,
):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests/test_gate.py")
    git(root, env, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline test")
    (root / "tests/test_gate.py").write_text("def test_ok(): assert 1 + 1 == 2\n")
    git(root, env, "add", "tests/test_gate.py")

    ledger_path = root / ".git/octopus-check/backend.json"
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"

    # --ci cold run never writes the local ledger.
    ci_out = tmp_path / "ci-run"
    ci_res = subprocess.run(
        ["./scripts/check.sh", "--ci", "--gate", "pytest", "--output", str(ci_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert ci_res.returncode == 0, ci_res.stdout + ci_res.stderr
    assert not ledger_path.exists()

    # Local --release runs cold, publishes the verified pass, and git commit reuses it with 0 pytest runs.
    rel_out = tmp_path / "release-run"
    rel_res = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(rel_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert rel_res.returncode == 0, rel_res.stdout + rel_res.stderr
    assert ledger_path.is_file()

    commit_out = tmp_path / "commit-reuse"
    commit_res = subprocess.run(
        ["./scripts/check.sh", "--staged-backend", "--output", str(commit_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert commit_res.returncode == 0, commit_res.stdout + commit_res.stderr
    [commit_gate] = json.loads((commit_out / "results.json").read_text())["gates"]
    assert commit_gate["action"] == "reuse" and commit_gate["executed_files"] == 0

    before_ci = ledger_path.read_bytes()
    ci_warm, ci_gate = backend_check(root, env, tmp_path / "ci-warm", "--ci")
    assert ci_warm.returncode == 0, ci_warm.stdout + ci_warm.stderr
    assert ci_gate["action"] == "run" and ci_gate["reused_files"] == 0
    assert ledger_path.read_bytes() == before_ci

    # A second --release still runs cold even when the ledger is warm.
    rel2_out = tmp_path / "release-still-cold"
    rel2_res = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(rel2_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert rel2_res.returncode == 0, rel2_res.stdout + rel2_res.stderr
    [rel2_gate] = json.loads((rel2_out / "results.json").read_text())["gates"]
    assert rel2_gate["action"] == "run" and rel2_gate["reused_files"] == 0

    # Unwritable ledger directory records cache_warning without failing --release.
    ledger_dir = root / ".git/octopus-check"
    ledger_path.unlink()
    ledger_dir.chmod(0o500)
    try:
        warn_out = tmp_path / "release-warn"
        warn_res = subprocess.run(
            ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(warn_out)],
            cwd=root, env=env, text=True, capture_output=True, timeout=30,
        )
        assert warn_res.returncode == 0, warn_res.stdout + warn_res.stderr
        [warn_gate] = json.loads((warn_out / "results.json").read_text())["gates"]
        assert warn_gate["cache_warning"]
    finally:
        ledger_dir.chmod(0o700)

    # Ordinary assertion failure in one file preserves completed passing files in the local ledger
    # while keeping the failing file pending for local incremental retest (and --release stays failed).
    flake_flag = tmp_path / "pass-now"
    (root / "tests/test_pass.py").write_text("def test_other(): assert True\n")
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_flaky(): assert Path({str(flake_flag)!r}).exists()\n"
    )
    git(root, env, "add", "tests/test_pass.py", "tests/test_gate.py")
    partial_out = tmp_path / "release-partial"
    partial_res = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(partial_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert partial_res.returncode != 0
    assert ledger_path.is_file()
    saved = json.loads(ledger_path.read_text())
    assert "tests/test_pass.py" in saved["passed"]
    assert "tests/test_gate.py" not in saved["passed"]
    assert "tests/test_gate.py" in active_failures(saved)

    # Staged pytest runs only the failing file and reports the unchanged-input retest.
    flake_flag.write_text("ok\n")
    retest_res, retest_gate = backend_check(root, env, tmp_path / "staged-retest", staged=True)
    assert retest_res.returncode == 0, retest_res.stdout + retest_res.stderr
    assert retest_gate["executed_files"] == 1 and retest_gate["reused_files"] == 1
    assert retest_gate["retest_passed_files"] == ["tests/test_gate.py"]
    assert "FLAKY" in retest_res.stdout
    assert ledger_path.is_file()
