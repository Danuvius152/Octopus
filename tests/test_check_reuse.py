"""Check file reuse, shared effects and failure evidence in native pytest runs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts import check_runner as runner
from scripts.backend_inputs import backend_inputs
from scripts.backend_ledger import read_ledger
from tests.check_fixtures import (
    PROJECT,
    active_failures,
    backend_check,
    git,
    install_check_commit_hook,
    make_backend_gate,
    run_diagnostics,
)
from tests.check_fixtures import check_backend as check_backend
from tests.check_fixtures import hook_env as hook_env
from tests.check_fixtures import pytest_checkout as pytest_checkout
from tests.check_fixtures import pytest_template as pytest_template

pytestmark = pytest.mark.gate_selftest


@pytest.fixture
def controller_log(pytest_checkout, tmp_path) -> Path:
    root, _ = pytest_checkout
    controllers = tmp_path / "controllers"
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path
def pytest_sessionstart(session):
    if not hasattr(session.config, "workerinput"):
        with Path({str(controllers)!r}).open("a") as trace:
            trace.write("controller\\n")
""")
    return controllers


def test_local_backend_reuses_green_run_and_invalidates_on_shared_conftest(pytest_checkout, tmp_path, controller_log):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text(
        "import os, pytest\ndef test_passes(): assert os.environ['OCTOPUS_ENV_FILE'] == '/dev/null'\n"
        "@pytest.mark.gate_selftest\ndef test_opt_in_only(): pytest.fail('self-test ran by default')\n"
    )
    (root / ".env").symlink_to(tmp_path / "outside.env")
    result, first = backend_check(root, env, tmp_path / "first")
    assert result.returncode == 0 and first["action"] == "run", result.stdout + result.stderr

    # Unrelated docs/frontend edits keep warm reuse at 0 pytest controllers.
    (root / "docs").mkdir()
    (root / "docs/guide.md").write_text("Edited guide")
    (root / "web/src").mkdir()
    (root / "web/src/Chat.tsx").write_text("export const name = 'UI';\n")
    result, warm = backend_check(root, env, tmp_path / "unchanged")
    assert result.returncode == 0 and warm["action"] == "reuse", result.stdout + result.stderr
    assert controller_log.read_text().splitlines() == ["controller"]

    # An ignored root conftest invalidates the shared key and triggers a full rebuild.
    with (root / ".git/info/exclude").open("a") as excludes:
        excludes.write("\n/conftest.py\n")
    (root / "conftest.py").write_text("raise RuntimeError('new root pytest config')\n")
    snap_after = backend_inputs(root, output=tmp_path / "invalidated")
    ledger = read_ledger(root / ".git/octopus-check/backend.json")
    assert ledger is not None and "conftest.py" in snap_after.files
    assert ledger.shared_key != snap_after.shared_key(ledger.files, "any-env")
    result, invalid = backend_check(root, env, tmp_path / "invalidated")
    assert result.returncode == 1 and invalid["action"] == "run"
    assert "new root pytest config" in Path(invalid["log"]).read_text()


@pytest.mark.parametrize("entry", ["local", "staged", "release"])
def test_drifted_native_failure_does_not_bind_to_restored_inputs(pytest_checkout, tmp_path, monkeypatch, entry):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    name = "tests/test_gate.py"
    source = root / name
    original = "def test_original(): pass\n"
    source.write_text(original)
    git(root, env, "add", "tests")
    gate = make_backend_gate(root)
    run = runner.run_native_backend

    def edit_after_sample(*args):
        source.write_text(original + "def test_transient(): assert False\n")
        return run(*args)

    release = entry == "release"
    output = tmp_path / "drift"
    with monkeypatch.context() as patch:
        patch.setattr(runner, "run_native_backend", edit_after_sample)
        assert runner.run_checks(root, [gate], output, cold=release, publish_ledger=release, staged=entry == "staged") == 1
    drift = json.loads((output / "results.json").read_text())
    [row] = drift["gates"]
    assert drift["inputs_changed"] and name in drift["changed_paths"]
    assert row["returncode"] == 1 and row["failed_nodes"] == [name + "::test_transient"]
    assert ET.parse(row["report"]).find(".//testcase[@name='test_transient']/failure") is not None
    source.write_text(original)
    retry = tmp_path / "restored"
    assert runner.run_checks(root, [gate], retry, cold=not release, publish_ledger=not release, staged=release) == 0
    [restored] = json.loads((retry / "results.json").read_text())["gates"]
    assert restored["executed_files"] == 1 and not restored.get("retest_report")
    assert list(json.loads(Path(restored["execution_context"]).read_text())["phases"]) == [name + "::test_original"]
    assert not json.loads((root / ".git/octopus-check/backend.json").read_text())["failed"]


@pytest.mark.parametrize("release", [False, True])
def test_backend_failure_record_is_required_before_settlement(pytest_checkout, tmp_path, monkeypatch, release):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    (root / "tests/test_gate.py").write_text("def test_gate(): assert False\n")
    (root / "tests/test_other.py").write_text("def test_other(): pass\n")
    ledger = root / ".git/octopus-check/backend.json"
    replace = os.replace

    def reject_failure(source, target):
        if target == ledger and json.loads(Path(source).read_text())["failed"]:
            assert not json.loads(Path(source).read_text())["passed"]
            raise OSError("cannot save known failure")
        replace(source, target)

    monkeypatch.setattr(os, "replace", reject_failure)
    output = tmp_path / "failed"
    assert runner.run_checks(root, [make_backend_gate(root)], output, cold=release, publish_ledger=release) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert "cannot save known failure" in row["evidence_error"]
    assert not ledger.exists() and row["first_failure"]["phase"] == "call"


def version_three_ledger(current, name, first):
    # Version 3 predates both per-file sources and release history.
    legacy = {key: current[key] for key in (
        "head", "shared_key", "files", "env_key", "rebuild_reason", "selection",
    )}
    legacy["version"] = 3
    legacy["passed"] = {path: key for path, key in current["passed"].items() if path != name}
    legacy["failed"] = {name: {"key": current["selection"][name]["key"],
                               "nodes": first["failed_nodes"], "report": first["report"]}}
    return legacy


def test_pre_provenance_ledger_retests_failures_without_reusing_passes(pytest_checkout, tmp_path, check_backend):
    root, _ = pytest_checkout
    name = "tests/test_gate.py"
    ledger = root / ".git/octopus-check/backend.json"
    ready = tmp_path / "ready"
    (root / "tests/test_other.py").write_text("def test_peer(): pass\n")
    (root / name).write_text(f"from pathlib import Path\ndef test_gate(): assert Path({str(ready)!r}).exists()\n")

    # Start without a release checkpoint, as on the first run after an upgrade.
    first = check_backend("first", 1)
    legacy = version_three_ledger(json.loads(ledger.read_text()), name, first)
    assert set(legacy["passed"]) == {"tests/test_other.py"}
    assert not runner.history_marker(ledger).exists()
    ledger.write_text(json.dumps(legacy))
    ready.touch()
    migrated = check_backend("legacy", 0)
    assert migrated["executed_files"] == 2 and not migrated["reused_files"]
    assert json.loads(Path(migrated["retest_report"]).read_text())[name]["report"] == first["report"]
    updated = json.loads(ledger.read_text())
    assert not updated["failed"] and not updated["receipts"] and not updated["delivery"]


def test_backend_failure_survives_cold_switch_and_failed_publication(pytest_checkout, tmp_path, monkeypatch, check_backend):
    root, _ = pytest_checkout
    name = "tests/test_gate.py"
    ledger = root / ".git/octopus-check/backend.json"
    ready, short = tmp_path / "ready", tmp_path / "short"
    (root / "tests/test_other.py").write_text("def test_peer(): pass\n")
    (root / name).write_text(f"""
from pathlib import Path
import pytest
@pytest.mark.parametrize("value", ["a"] if Path({str(short)!r}).exists() else ["a", "b"])
def test_gate(value):
    assert value == "a" or Path({str(ready)!r}).exists()
""")

    first = check_backend("first", 1, release=True)
    ready.touch()
    assert check_backend("other", 0, dist="worksteal", fresh=True)["executed_files"] == 2
    assert check_backend("other-hit", 0, dist="worksteal")["action"] == "reuse"
    assert first["report"] in ledger.read_text()
    short.touch()
    missing = check_backend("missing", 1)
    assert missing["returncode"] == 0 and "test_gate[b]" in missing["evidence_error"]
    short.unlink()
    replace = os.replace

    def reject_pass(source, target):
        if target == ledger and json.loads(Path(source).read_text())["passed"]:
            raise OSError("lost optional write")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", reject_pass)
        passed = check_backend("pass", 0, release=True)
    assert "lost optional write" in passed["cache_warning"]
    assert first["report"] in ledger.read_text()
    retried = check_backend("retry", 0)
    for row in (passed, retried):
        assert json.loads(Path(row["retest_report"]).read_text())[name]["report"] == first["report"]
    assert first["report"] not in ledger.read_text()
    assert check_backend("hit", 0)["action"] == "reuse"

    # A same-HEAD rollback cannot discard the release failure, even if the
    # replacement uses a valid old format without any delivery fields.
    current = json.loads(ledger.read_text())
    legacy = version_three_ledger(current, name, first)
    marker = runner.history_marker(ledger)
    checkpoint = marker.read_bytes()
    assert current["receipts"]
    for label, replacement in (("mixed", current | legacy), ("rollback", legacy)):
        contents = json.dumps(replacement)
        ledger.write_text(contents)
        blocked = check_backend(label, 1)
        assert blocked["returncode"] is None and "restore backend history" in blocked["evidence_error"]
        assert ledger.read_text() == contents and marker.read_bytes() == checkpoint
    ledger.write_text(json.dumps(current))
    assert check_backend("restored", 0)["action"] == "reuse"


def test_failed_file_versions_close_only_on_matching_execution(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    name = "tests/test_gate.py"
    ready = tmp_path / "ready"
    ledger = root / ".git/octopus-check/backend.json"

    def check(label, version, expected):
        (root / name).write_text(
            f"from pathlib import Path\ndef test_{version}(): assert Path({str(ready)!r}).exists()\n"
        )
        output = tmp_path / label
        assert runner.run_checks(root, [make_backend_gate(root)], output) == expected
        [row] = json.loads((output / "results.json").read_text())["gates"]
        return row

    first = check("first", "a", 1)
    second = check("second", "b", 1)
    ready.touch()
    for version, original in (("a", first), ("b", second)):
        assert original["report"] in ledger.read_text()
        row = check("retry-" + version, version, 0)
        assert json.loads(Path(row["retest_report"]).read_text())[name]["report"] == original["report"]
        assert original["report"] not in ledger.read_text()
    assert not json.loads(ledger.read_text())["failed"]


@pytest.mark.parametrize("mode", ["shared", "alias", "dir-fd", "private", "both-locked", "writer-locked", "child", "sqlite"])
def test_backend_shared_resource_restoration(pytest_checkout, tmp_path, monkeypatch, mode):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    state = tmp_path / "state"
    if mode == "sqlite":
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(state, isolation_level=None)) as db:
            db.execute("CREATE TABLE sample (value TEXT)")
            db.execute("INSERT INTO sample VALUES ('0')")
    else:
        state.write_text("0")
    (tmp_path / "private").write_text("0")
    if mode in ("alias", "dir-fd"):
        private = tmp_path / "writer"
        private.mkdir()
        if mode == "alias":
            # A pre-existing link leaves no symlink event in the writer case.
            (private / "alias").symlink_to(state)
    # Only this fixture owns the two paths. Its reader may run in another
    # process. The writer releases the lock only after restoring the value.
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path
import fcntl, json, os, time, subprocess, sys, pytest, sqlite3
from contextlib import chdir, closing
state = Path({str(state)!r})
mode = "both-locked" if state.with_name("fixed").exists() else {mode!r}
ack = state.with_name("observed")
def read(path):
    if mode == 'sqlite' and path == state:
        with closing(sqlite3.connect(path)) as db:
            return db.execute("SELECT value FROM sample").fetchone()[0]
    return path.read_text()
def write(value):
    if mode == "dir-fd":
        directory = os.open(state.parent, os.O_DIRECTORY)
        try:
            with chdir(state.parent / "writer"):
                fd = os.open("state", os.O_WRONLY, dir_fd=directory)
                try:
                    os.write(fd, value.encode())
                finally:
                    os.close(fd)
        finally:
            os.close(directory)
    elif mode == 'sqlite':
        with closing(sqlite3.connect(state, isolation_level=None)) as db:
            db.execute("UPDATE sample SET value = ?", (value,))
    else:
        destination = state.parent / "writer/alias" if mode == "alias" else state
        destination.write_text(value)
def wait_for(path, value):
    deadline = time.monotonic() + 8
    while not path.exists() or read(path) != value:
        assert time.monotonic() < deadline
        time.sleep(.01)
@pytest.fixture
def octopus_write_consumers(request):
    affected = {{}}
    if not hasattr(request.config, "workerinput") or ({mode == "private"} and state.with_name("fixed").exists()):
        yield affected
        return
    with state.open('r') as lock:
        if mode in ('both-locked', 'writer-locked', 'child'):
            fcntl.flock(lock, fcntl.LOCK_EX)
        write("1")
        try:
            wait_for(ack, "waiting" if mode == "both-locked" else "0" if mode == "private" else "1")
            yield affected
        finally:
            write("0")
            if mode == "shared":
                # The first notice must be available before this teardown can finish.
                manifest = state.parent / "overlap/results.json"
                deadline = time.monotonic() + 8
                while "first_failure" not in json.loads(manifest.read_text())["gates"][0]:
                    assert time.monotonic() < deadline
                    time.sleep(.01)
            affected[state] = [] if mode in ("private", "both-locked") else ["tests/test_b.py"]
@pytest.fixture
def reader():
    wait_for(state, "1")
    with state.open('r') as lock:
        if mode == "both-locked":
            ack.write_text("waiting")
            fcntl.flock(lock, fcntl.LOCK_SH)
        if mode == "child":
            value = subprocess.check_output([sys.executable, '-c', 'import sys;print(open(sys.argv[1]).read())',
                                             str(state)], text=True).strip()
        else:
            value = read(state.with_name("private") if mode == "private" else state)
        ack.write_text(value)
""")
    (root / "tests/test_a.py").write_text(f"""
from pathlib import Path
import pytest
@pytest.fixture
def tmp_path(): return Path({str(tmp_path / "writer")!r})
def test_writer(octopus_write_consumers, tmp_path):
    observed = Path({str(tmp_path / "observed")!r})
    if observed.exists() and (observed.read_text() == "1" or {mode in ("private", "both-locked")}):
        raise RuntimeError("same")
""")
    (root / "tests/test_b.py").write_text("def test_reader(reader): pass\n")
    (root / "tests/test_gate.py").write_text("def test_independent(): pass\n")
    output = tmp_path / "overlap"
    assert runner.run_checks(root, [make_backend_gate(root)], output) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    execution = json.loads(Path(row["execution_context"]).read_text())
    assert execution["workers_started"] == 2 and execution["distribution"] == "loadfile"
    assert row["failed_nodes"] == ["tests/test_a.py::test_writer"] and row["counts"]["passed"] == 2
    isolated = mode in ("private", "both-locked")
    [writer] = row["failed_nodes"]
    teardown = execution["phases"][writer][-1]
    assert row["first_failure"]["nodeid"] == writer and row["first_failure"]["phase"] == "call"
    assert teardown["outcome"] == "passed" and teardown["restored"] is True
    if isolated:
        assert teardown["consumers"] == [] and teardown["write_reason"] is None
        assert not row.get("write_effects")
    else:
        reason, readers = ("unknown path", None) if mode == "dir-fd" else ("shared write", ["tests/test_b.py"])
        assert (teardown["write_reason"], teardown["consumers"]) == (reason, readers)
        assert row["write_effects"] == {writer: {"reason": reason, "consumers": readers}}
    if mode == "sqlite":
        with closing(sqlite3.connect(state)) as db:
            assert db.execute("SELECT value FROM sample").fetchone() == ("0",)
    else:
        assert state.read_text() == "0"
    assert (tmp_path / "observed").read_text() == ("0" if isolated else "1")
    passed = json.loads((root / ".git/octopus-check/backend.json").read_text())["passed"]
    if mode == "dir-fd":
        assert not passed
    else:
        assert set(passed) == ({"tests/test_gate.py", "tests/test_b.py"} if isolated else {"tests/test_gate.py"})
    if mode not in ("private", "dir-fd", "shared"):
        return
    ledger = root / ".git/octopus-check/backend.json"
    (tmp_path / "observed").unlink()
    if mode == "shared":
        before = ledger.read_bytes()
        isolated_run = tmp_path / "alone"
        subprocess.run(["./scripts/check.sh", "--pytest-target", "tests/test_a.py", "--output", str(isolated_run)],
                       cwd=root, env=env, timeout=30, check=True)
        assert ledger.read_bytes() == before
    (tmp_path / "fixed").touch()
    assert runner.run_checks(root, [make_backend_gate(root)], tmp_path / "retry") == 0
    [fixed] = json.loads((tmp_path / "retry/results.json").read_text())["gates"]
    retry = json.loads(Path(fixed["execution_context"]).read_text())
    expected = {"private": ["tests/test_a.py"], "shared": ["tests/test_a.py", "tests/test_b.py"], "dir-fd": ["tests/"]}
    assert retry["targets"] == expected[mode] and retry["distribution"] == "loadfile"
    assert fixed["reused_files"] == len(passed) and retry["workers_started"] == 2
    if not isolated:
        assert {p[0]["worker"] for p in retry["phases"].values()} == {"gw0", "gw1"}
        assert (tmp_path / "observed").read_text() == "0"
    assert fixed["retest_passed_files"] == ["tests/test_a.py"] and not json.loads(ledger.read_text())["failed"]


@pytest.mark.parametrize("drift", [False, True])
def test_backend_supplement_retracts_only_matching_consumers_before_final_probe(pytest_checkout, tmp_path, monkeypatch, drift):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gates = [make_backend_gate(root)]
    writer = root / "tests/test_a.py"
    for name in ("a", "b", "gate"):
        (root / f"tests/test_{name}.py").write_text("def test_seed(): pass\n")
    assert runner.run_checks(root, gates, tmp_path / "seed") == 0
    resource = tmp_path / "shared"
    writer.write_text(f"""
from pathlib import Path
import pytest
@pytest.fixture
def octopus_write_consumers(): return {{Path({str(resource)!r}): ["tests/test_b.py"]}}
def test_writer(octopus_write_consumers):
    Path({str(resource)!r}).write_text("dirty")
    raise RuntimeError("shared")
""")
    if drift:
        probe = runner.formal_inputs
        monkeypatch.setattr(runner, "formal_inputs", lambda *a: "changed" if resource.exists() else probe(*a))
    assert runner.run_checks(root, gates, tmp_path / "affected") == 1
    report = json.loads((tmp_path / "affected/results.json").read_text())
    [row] = report["gates"]
    assert report["inputs_changed"] is drift and (row["executed_files"], row["reused_files"]) == (1, 1)
    assert row["failed_files"] == ["tests/test_a.py"]
    assert list(json.loads((root / ".git/octopus-check/backend.json").read_text())["passed"]) == ["tests/test_gate.py"]
    resource.unlink()
    writer.write_text("def test_fixed(): pass\n")
    git(root, env, "add", "tests")
    assert runner.run_checks(root, gates, tmp_path / "stage", staged=True) == 0
    [retry] = json.loads((tmp_path / "stage/results.json").read_text())["gates"]
    assert json.loads(Path(retry["execution_context"]).read_text())["targets"] == ["tests/test_a.py", "tests/test_b.py"]
    assert retry["reused_files"] == 1


@pytest.mark.parametrize("external", [False, True])
def test_unbounded_failure_revokes_prior_success(pytest_checkout, tmp_path, monkeypatch, external):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (root / "tests/conftest.py").write_text("""
import pytest
@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    if item.name == "test_before": raise AssertionError('same')
    result = yield
    if item.name == "test_after": raise AssertionError('same')
    return result
@pytest.fixture
def broken(): raise AssertionError('same')
@pytest.fixture(scope='session')
def shared(): return []
""")
    gate = make_backend_gate(root)
    (root / "tests/test_gate.py").write_text("def test_seed(): pass\n")
    peer = "tests/test_peer.py"
    (root / peer).write_text("def test_peer(): pass\n")
    assert runner.run_checks(root, [gate], tmp_path / "seed") == 0
    framework = """
from functools import wraps
def test_before(): pass
def test_after(): pass
def test_fixture(request): request.getfixturevalue('broken')
def decorate(fn):
    @wraps(fn)
    def inner(): raise AssertionError('same')
    return inner
@decorate
def test_decorator(): pass
"""
    shared = f"""
import subprocess, sys
from pathlib import Path
def test_session(request):
    request.getfixturevalue('shared').append(1)
    raise AssertionError('same')
def test_write():
    Path({str(tmp_path / "external")!r}).write_text("1")
    raise AssertionError('same')
def test_child():
    # An explicit cwd exercises the recorded launch, without an additional posix_spawn audit event.
    subprocess.run([sys.executable, "-c", "pass"], cwd=Path.cwd(), check=True)
    raise AssertionError('same')
"""
    (root / "tests/test_gate.py").write_text(shared if external else framework)
    output = tmp_path / "risk"
    assert runner.run_checks(root, [gate], output) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert not row["evidence_error"] and row["failed_files"] == ["tests/test_gate.py"]
    detail = json.loads(Path(row["execution_context"]).read_text())
    assert len(detail["failures"]) == (3 if external else 4)
    for failure in detail["failures"]:
        assert failure["test_body"] is external
        assert (detail["phases"][failure["nodeid"]][-1]["consumers"] is None) is external
    assert row["executed_files"] == 1 and row["reused_files"] == 0 and not row.get("sources")
    assert not json.loads((root / ".git/octopus-check/backend.json").read_text())["passed"]
    if external:
        assert row["write_effects"]["tests/test_gate.py::test_child"] == {
            "reason": "command mismatch", "consumers": None,
        }
        assert {node.split("::")[-1]: phases[-1]["write_reason"]
                for node, phases in detail["phases"].items()} == {
            "test_session": "long-lived fixture",
            "test_write": "shared write",
            "test_child": "command mismatch",
        }


@pytest.mark.parametrize("change", [
    "os.environ['OCTOPUS_LEAK_TEST'] = 'dirty'",
    "os.chdir('tests')",
    "resource.setrlimit(resource.RLIMIT_NOFILE, (512, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))",
    "os.open(os.devnull, os.O_RDONLY)",
])
def test_backend_worker_pollution_follows_execution_order(pytest_checkout, tmp_path, monkeypatch, change):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (root / "tests/test_gate.py").write_text("def test_before(): pass\n")
    (root / "tests/test_b.py").write_text(f"""
import os, resource
def test_leak():
    {change}
    raise RuntimeError('same')
""")
    (root / "tests/test_a.py").write_text(
        "import os\ndef test_after(): assert os.environ['OCTOPUS_LEAK_TEST'] == 'dirty'\n"
        if "os.environ" in change else "def test_after(): pass\n"
    )
    (root / "tests/conftest.py").write_text("def pytest_collection_modifyitems(items): items.reverse()\n")
    output = tmp_path / "leak"
    assert runner.run_checks(root, [make_backend_gate(root)], output) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    execution = json.loads(Path(row["execution_context"]).read_text())
    assert list(execution["phases"]) == [
        "tests/test_gate.py::test_before", "tests/test_b.py::test_leak", "tests/test_a.py::test_after",
    ]
    assert row["failed_files"] == ["tests/test_b.py"]
    assert list(json.loads((root / ".git/octopus-check/backend.json").read_text())["passed"]) == ["tests/test_gate.py"]


def test_worksteal_retests_whole_file_when_one_worker_is_dirty(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    (root / "tests/test_a.py").write_text("def test_before(): pass\n")
    (root / "tests/test_b.py").write_text("""
import os
def test_leak():
    os.open(os.devnull, os.O_RDONLY)
    raise RuntimeError("same")
""")
    # Six nodes, three per worker. The middle file straddles the two queues.
    for label in ("c", "gate"):
        (root / f"tests/test_{label}.py").write_text("""
import pytest
@pytest.mark.parametrize("value", [1, 2])
def test_split(value): pass
""")
    assert runner.run_checks(root, [make_backend_gate(root, dist="worksteal")], tmp_path / "split") == 1
    [row] = json.loads((tmp_path / "split/results.json").read_text())["gates"]
    native = json.loads(Path(row["execution_context"]).read_text())
    assert native["distribution"] == "worksteal" and native["workers_started"] == 2
    assert {phases[0]["worker"] for node, phases in native["phases"].items()
            if node.startswith("tests/test_c.py::")} == {"gw0", "gw1"}
    assert set(json.loads((root / ".git/octopus-check/backend.json").read_text())["passed"]) == {
        "tests/test_a.py", "tests/test_gate.py",
    }


def test_backend_supplements_only_incomplete_files_through_commit(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    state = tmp_path / "pending"
    state.write_text("abc")
    for label, signature in [("a", "def"), ("b", "async def"), ("c", "@wrap\ndef")]:
        (root / f"tests/test_{label}.py").write_text(f"""
from pathlib import Path
from functools import wraps
import pytest
def wrap(fn):
    @wraps(fn)
    def inner(*args, **kwargs): return fn(*args, **kwargs)
    return inner
@pytest.mark.parametrize('value', [1, 2])
{signature} test_case(value):
    if '{label}' in Path({str(state)!r}).read_text():
        raise RuntimeError('same')
""")
    (root / "tests/test_gate.py").write_text("def test_independent(): pass\n")
    git(root, env, "add", "tests")
    first, failed = backend_check(root, env, tmp_path / "first")
    assert first.returncode == 1 and failed["counts"]["failed"] == 6
    for number, (pending, targets) in enumerate([("b", "abc"), ("", "b")]):
        state.write_text(pending)
        result, row = backend_check(root, env, tmp_path / f"supplement-{number}")
        assert result.returncode == int(bool(pending)), result.stdout
        assert (row["executed_files"], row["reused_files"]) == (len(targets), 4 - len(targets))
        assert json.loads(Path(row["execution_context"]).read_text())["targets"] == [
            f"tests/test_{name}.py" for name in targets
        ]
        assert "FLAKY" in result.stdout
        retests = json.loads(Path(row["retest_report"]).read_text())
        assert set(retests) == {f"tests/test_{name}.py" for name in targets if name not in pending}
        assert all(item["report"] == failed["report"] for item in retests.values())
    command = install_check_commit_hook(root, env, "backend-evidence")
    output = tmp_path / "commit"
    subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(output)}, check=True, timeout=30)
    receipt = json.loads((output / "results.json").read_text())
    [gate] = receipt["gates"]
    assert receipt["index"]["path"] == str(root / ".git/index") and receipt["inputs_changed"] is False
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("reuse", 0, 4)
    assert not (output / "pytest-execution.json").exists()


def test_backend_failed_phases_and_flaky_need_final_confirmation(pytest_checkout, tmp_path, monkeypatch, capfd):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    mode = tmp_path / "mode"
    name = "tests/test_gate.py"
    source = root / name
    original = f"""
from pathlib import Path
import pytest
mode = Path({str(mode)!r}).read_text()
@pytest.fixture
def resource():
    yield
    if mode in ("double", "cleanup"): raise RuntimeError("cleanup")
@pytest.mark.parametrize('value', range(22))
def test_case(resource, value):
    if mode == 'double': raise RuntimeError("call")
    if mode == "skip" and value == 21: pytest.xfail("unverified")
    if mode == 'drift' and value == 21: Path(__file__).write_text("# changed")
"""
    source.write_text(original)

    def check(phase):
        mode.write_text(phase)
        out = tmp_path / phase
        assert runner.run_checks(root, [make_backend_gate(root)], out) == int(phase != "fixed")
        return json.loads((out / "results.json").read_text())["gates"][0]

    double = check("double")
    assert double["failed_nodes_count"] == 22 and len(double["failed_nodes"]) == 20
    cleanup = check("cleanup")
    assert "test_case[21]" in check("skip")["evidence_error"]
    drift = check("drift")
    assert drift["returncode"] == 0 and not drift.get("retest_passed_files")
    assert "FLAKY" not in capfd.readouterr().out
    source.write_text(original)
    fixed = check("fixed")
    assert "FLAKY" in capfd.readouterr().out
    history = json.loads(Path(fixed["retest_report"]).read_text())[name]
    assert len(history["nodes"]) == 22
    assert history["phase_reports"][name + "::test_case[21]"] == {
        "call": [double["report"]], "teardown": [double["report"], cleanup["report"]],
    }


@pytest.mark.parametrize("cold_retry", [False, True])
def test_formal_supplement_keeps_the_failing_worker_count(pytest_checkout, tmp_path, cold_retry):
    root, env = pytest_checkout
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "3" if cold_retry else "2"
    if cold_retry:
        # The original failure can itself be a two-file supplement after
        # a larger cold run. A later release must still reproduce its count.
        for label in ("gate", "peer", "other"):
            (root / f"tests/test_{label}.py").write_text("def test_seed(): pass\n")
        seed, _ = backend_check(root, env, tmp_path / "seed")
        assert seed.returncode == 0
    fixed = tmp_path / "ready"
    (root / "tests/test_gate.py").write_text(f"""
import os
from pathlib import Path
def test_parallel():
    if os.environ.get("PYTEST_XDIST_WORKER_COUNT") == "2" and not Path({str(fixed)!r}).exists():
        raise RuntimeError("two workers")
""")
    (root / "tests/test_peer.py").write_text("def test_neighbor(): pass\n")
    git(root, env, "add", "tests")
    first, original = backend_check(root, env, tmp_path / "first")
    assert first.returncode == 1 and original["failed_files"] == ["tests/test_gate.py"]
    ledger = root / ".git/octopus-check/backend.json"
    before = ledger.read_bytes()
    isolated = tmp_path / "alone"
    subprocess.run(["./scripts/check.sh", "--pytest-target", "tests/test_gate.py", "--output", str(isolated)],
                   cwd=root, env=env, timeout=30, check=True)
    assert ledger.read_bytes() == before
    retry, failed = backend_check(root, env, tmp_path / "staged", staged=True)
    assert retry.returncode == 1 and "FLAKY" not in retry.stdout
    assert active_failures(json.loads(ledger.read_text()))["tests/test_gate.py"]["report"] == original["report"]
    fixed.touch()
    final, passed = backend_check(root, env, tmp_path / "fixed", *(["--release"] if cold_retry else []))
    assert final.returncode == 0 and "FLAKY" in final.stdout
    for row in (failed, passed):
        details = json.loads(Path(row["execution_context"]).read_text())
        assert details["workers_started"] == 2 and details["distribution"] == "loadfile"
        if row is passed and cold_retry:
            assert details["targets"] == ["tests/"] and row["executed_files"] == 3
        else:
            assert details["targets"] == ["tests/test_gate.py"] and row["reused_files"] == 1 + int(cold_retry)
    assert json.loads(Path(passed["retest_report"]).read_text())["tests/test_gate.py"]["report"] == original["report"]


@pytest.mark.parametrize("scenario", ["pass", "repeat", "xfail"])
def test_formal_retests_settle_different_worker_counts_in_turn(pytest_checkout, tmp_path, monkeypatch, scenario):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "3")
    gates = [make_backend_gate(root)]
    names = ["tests/test_gate.py", "tests/test_peer.py", "tests/test_other.py"]
    a, b, c = (root / name for name in names)
    ready = tmp_path / "ready"
    omit = tmp_path / "omit"
    failing = f"""
from pathlib import Path
def test_case():
    assert Path({str(ready)!r}).exists()
"""
    original = failing if scenario != "xfail" else f"""
import os
from pathlib import Path
import pytest
@pytest.mark.parametrize("value", ["x"] if Path({str(omit)!r}).exists() else ["x", "y"])
def test_case(value):
    if value == "y":
        if os.environ["PYTEST_XDIST_WORKER_COUNT"] == "3":
            pytest.xfail("only verified with two workers")
        assert Path({str(ready)!r}).exists()
"""

    def check(label, expected, workers, *, release=False):
        out = tmp_path / label
        assert runner.run_checks(root, gates, out, cold=release, publish_ledger=release) == expected
        [row] = json.loads((out / "results.json").read_text())["gates"]
        if workers:
            assert json.loads(Path(row["execution_context"]).read_text())["workers_started"] == workers
        return row

    for path in (a, b, c):
        path.write_text("def test_seed(): pass\n")
    check("seed", 0, 3)
    a.write_text(original)
    c.write_text("def test_changed(): pass\n")
    first = check("two", 1, 2)
    a.write_text("def test_temporary(): pass\n")
    b.write_text(failing)
    c.write_text("def test_changed_again(): pass\n")
    second = check("three", 1, 3)
    a.write_text(original)
    if scenario == "repeat":
        # A second failure at three workers must not replace the original at two.
        repeated = check("repeated", 1, 3)
        assert repeated["failed_files"] == names[:2]
    ready.touch()
    if scenario == "xfail":
        omit.touch()
        missing = check("missing", 1, 3)
        assert "test_case[y]" in missing["evidence_error"] and not missing.get("retest_report")
        omit.unlink()
    mixed = check("mixed", 1, 3, release=scenario == "repeat")
    assert mixed["returncode"] == 0 and not mixed["evidence_error"]
    assert mixed["counts"]["skipped"] == int(scenario == "xfail")
    assert f"{names[0]} with 2 workers" in mixed["reason"]
    assert mixed["retest_passed_files"] == [names[1]]
    details = json.loads(Path(mixed["retest_report"]).read_text())
    assert details[names[1]]["report"] == second["report"]
    if scenario == "repeat":
        assert details[names[0]]["report"] == repeated["report"]
    else:
        assert names[0] not in details
    last = check("remaining", 0, 2)
    assert last["executed_files"] == 1 and last["reused_files"] == 2
    assert last["retest_passed_files"] == [names[0]]
    assert json.loads(Path(last["retest_report"]).read_text())[names[0]]["report"] == first["report"]
    assert check("done", 0, 0)["executed_files"] == 0


def test_worker_change_cannot_replace_the_failed_file_selection(
    pytest_checkout, tmp_path, monkeypatch, check_backend, controller_log,
):
    root, _ = pytest_checkout
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    name = "tests/test_gate.py"
    shared = root / "tests/shared.json"
    phase = tmp_path / "phase"
    shared.write_text("0")
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    (root / name).write_text("def test_seed(): pass\n")
    check_backend("seed", 0)
    (root / name).write_text(f"""
from pathlib import Path
import pytest
phase = Path({str(phase)!r}).read_text()
@pytest.mark.parametrize("value", ["a"] if phase == "short" else ["a", "b"])
def test_gate(value):
    assert value != "a" or phase == "pass"
""")
    phase.write_text("fail")
    first = check_backend("single", 1)
    assert first["executed_files"] == 1 and not first["evidence_error"]
    assert first["counts"]["total"] == 2 and first["failed_nodes"] == [name + "::test_gate[a]"]
    shared.write_text("1")
    phase.write_text("pass")
    switched = check_backend("switch", 0)
    assert switched["executed_files"] == 2
    before = controller_log.read_bytes()
    hit = check_backend("switch-hit", 0)
    assert hit["action"] == "reuse" and hit["sources"] == [switched["report"]]
    assert (hit["executed_files"], hit["reused_files"]) == (0, 2)
    assert controller_log.read_bytes() == before

    shared.write_text("0")
    phase.write_text("short")
    second = check_backend("parallel", 1)
    assert second["failed_nodes"] == [name + "::test_gate[a]"] and "test_gate[b]" in second["evidence_error"]
    phase.write_text("pass")
    fixed = check_backend("restored", 0)
    assert json.loads(Path(fixed["execution_context"]).read_text())["workers_started"] == 4
    history = json.loads(Path(fixed["retest_report"]).read_text())[name]
    assert {(item["workers"], item["report"]) for item in [history, *history["additional_failures"]]} == {
        (1, first["report"]), (4, second["report"]),
    }
    assert check_backend("reuse", 0)["executed_files"] == 0


def test_formal_retest_preserves_each_closed_failure_in_one_file(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    name = "tests/test_gate.py"
    peer = root / "tests/test_peer.py"
    phase = tmp_path / "phase"
    gates = [make_backend_gate(root)]

    def check(label, expected):
        phase.write_text(label)
        out = tmp_path / label
        assert runner.run_checks(root, gates, out) == expected
        [row] = json.loads((out / "results.json").read_text())["gates"]
        return row

    peer.write_text("def test_peer(): pass\n")
    (root / name).write_text("def test_seed(): pass\n")
    check("seed", 0)
    (root / name).write_text(f"""
from pathlib import Path
import pytest
phase = Path({str(phase)!r}).read_text()
@pytest.fixture
def cleanup(value):
    yield
    if value == "y" and phase == "teardown":
        raise RuntimeError("cleanup")
@pytest.mark.parametrize("value", ["x", "y"])
def test_case(value, cleanup):
    assert value != "x" or phase != "call"
""")
    first = check("call", 1)
    peer.write_text("def test_changed(): pass\n")
    second = check("teardown", 1)
    fixed = check("fixed", 0)
    assert fixed["retest_passed_files"] == [name]
    history = json.loads(Path(fixed["retest_report"]).read_text())[name]
    assert history["report"] == first["report"] and history["workers"] == 1
    assert history["phase_reports"] == {name + "::test_case[x]": {"call": [first["report"]]}}
    [other] = history["additional_failures"]
    assert other["report"] == second["report"] and other["workers"] == 2
    assert other["phase_reports"] == {name + "::test_case[y]": {"teardown": [second["report"]]}}
    assert check("done", 0)["executed_files"] == 0


async def test_only_a_live_private_listener_bounds_callback_writes(monkeypatch, request):
    import asyncio
    import socket

    from scripts.pytest_worker import octopus_pytest_worker as worker

    effects = worker.CaseEffects()
    monkeypatch.setattr(worker, "_current", effects)
    async with await asyncio.start_server(lambda *_: None, "127.0.0.1", 0) as listener:
        address = listener.sockets[0].getsockname()
        worker.observe_write("octopus.test_callback", (listener,))
        with socket.socket() as tcp:
            worker.observe_write("socket.connect", (tcp, address))
            assert effects.write_scope(request.node) == (None, "active callback")
        with socket.socket(type=socket.SOCK_DGRAM) as udp:
            other = worker.CaseEffects()
            monkeypatch.setattr(worker, "_current", other)
            worker.observe_write("octopus.test_callback", (listener,))
            worker.observe_write("socket.connect", (udp, address))
            assert other.write_scope(request.node) == (None, "other unknown")
            monkeypatch.setattr(worker, "_current", effects)
    assert effects.write_scope(request.node) == ([], None)
    with socket.socket() as tcp:
        worker.observe_write("socket.connect", (tcp, address))
    assert effects.write_scope(request.node) == (None, "other unknown")


@pytest.mark.parametrize("extra", [False, True, "forced", "withdrawn", "render"])
async def test_each_private_launch_needs_its_own_retirement(
    tmp_path, monkeypatch, request, octopus_write_consumers, extra,
):
    import asyncio

    from scripts.pytest_worker import octopus_pytest_worker as worker
    from server.harness import run
    from tests.harness_profiles import PrivateModel

    script = tmp_path / "peer.py"
    script.write_text("import time; time.sleep(30)\n" if extra == "forced" else "pass\n")
    peer = PrivateModel(script, monkeypatch, octopus_write_consumers)
    if extra == "render":
        peer.render(cwd=str(tmp_path))
    command, options = run.prepare_spawn(*peer.render(cwd=str(tmp_path)))
    if extra == "withdrawn":
        # An unrelated spawn has the same command, directory and environment
        # values. It did not receive this invocation's prepared options.
        options = {**options, "env": options["env"].copy()}
    effects = worker.CaseEffects()
    monkeypatch.setattr(worker, "_current", effects)
    # The outer self-test runs without the formal worker's audit hook.
    event = (command[0], command, tmp_path, None)
    worker.observe_write("subprocess.Popen", event)
    process = await asyncio.create_subprocess_exec(*command, **options)
    if extra != "forced":
        await process.wait()
    if extra is True:
        worker.observe_write("subprocess.Popen", event)
        duplicate = await asyncio.create_subprocess_exec(*command, cwd=tmp_path, start_new_session=True)
        await duplicate.wait()
    await peer.retire()
    assert process.returncode == (-9 if extra == "forced" else 0)
    if extra and extra != "render":
        assert effects.write_scope(request.node) == (None, "command mismatch")
        return
    assert effects.write_scope(request.node) == ([], None)
    worker.observe_write("subprocess.Popen", event)
    subprocess.run(command, cwd=tmp_path, check=True)
    assert effects.write_scope(request.node) == (None, "command mismatch")


def test_native_peer_registration_belongs_to_the_authorized_launch(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    shutil.copytree(PROJECT / "server", root / "server", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("__init__", "native_app_server", "accounts", "harness_profiles", "codex_jsonl", "conftest",
                 "hermetic_guard", "wiki_cost_probe", "_fixtures/jsonl_frames", "_fixtures/fake_app_server"):
        path = Path("tests") / f"{name}.py"
        (root / path).parent.mkdir(exist_ok=True)
        shutil.copyfile(PROJECT / path, root / path)
    neighbor = "tests/test_neighbor.py"
    (root / neighbor).write_text("def test_independent(): pass\n")
    source = root / "tests/test_gate.py"
    case = """
import asyncio, sys, pytest
from server.config import settings
from server.harness import get_harness, run
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_models import ACP_ARGS
from server.harness.profile import TurnContext
from server.harness.run import RunConfig
from tests.harness_profiles import PrivateModel
from tests.native_app_server import PEER, native_runtime, until

async def test_acp(tmp_path, monkeypatch, octopus_write_consumers, _hermetic_execution_boundary):
    binary = tmp_path / "agy"
    binary.write_text("#!/bin/sh\\nexit 0\\n")
    binary.chmod(0o700)
    _hermetic_execution_boundary.allow_fake_executable(binary)
    monkeypatch.setattr(settings, "antigravity_cli_binary", str(binary))
    peer = PrivateModel(binary, monkeypatch, octopus_write_consumers)
    peer.track_driver(monkeypatch, AntigravityDriver, expected=(str(binary), *ACP_ARGS))
    driver = AntigravityDriver(get_harness("antigravity-cli").profile)
    context = TurnContext("input", str(tmp_path), None, "", None, None, None, [], None)
    driver.build_argv(context)
    command, options = run.prepare_spawn(*driver.build_argv(context))
    if "withdrawn" in SCENARIOS:
        # The authorized call never spawns. Another caller independently
        # prepares the very same command while the first awaits permission.
        command, options = run.prepare_spawn(command, {"cwd": str(tmp_path)})
    process = await asyncio.create_subprocess_exec(*command, **options)
    assert await process.wait() == 0
    await peer.retire()
    pytest.fail("expected body failure")

@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_model(native_runtime, tmp_path, monkeypatch, scenario):
    manager, database, session, mode, starts, _ = native_runtime
    get_harness("codex").validate_configuration(RunConfig())
    get_harness("codex").validate_replay(RunConfig(), "check", str(tmp_path))
    authorize = database.require_run_authority
    extra = []
    async def at_authority(*args):
        await authorize(*args)
        if starts and not extra and scenario in {"extra", "withdrawn"}:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-u", str(PEER), str(tmp_path), "normal",
                cwd=tmp_path, start_new_session=True, stdin=asyncio.subprocess.DEVNULL)
            extra.append(await process.wait())
            if scenario == "withdrawn":
                raise RuntimeError("authority withdrawn")
    monkeypatch.setattr(database, "require_run_authority", at_authority)
    if scenario == "unknown":
        mode[0] = "unregistered"
    if scenario == "child":
        mode[0] = "control_group"
    receipt = await manager.start_message(session.id, "bounded writes", wiki_mode=None)
    if scenario == "child":
        try:
            await until(lambda: (tmp_path / "native-group-ready").exists())
        finally:
            (tmp_path / "native-group-release").touch()
        await manager.interrupt(session.id)
    await asyncio.wait_for(receipt.wait(), 5)
    assert len(starts) == 1 and extra == ([0] if scenario in {"extra", "withdrawn"} else [])
    assert (tmp_path / "native-business.jsonl").exists() == (scenario != "withdrawn")
    pytest.fail("expected body failure")
"""
    for scenarios in (["private"], ["extra", "withdrawn", "unknown", "child"]):
        source.write_text(case.replace("SCENARIOS", repr(scenarios)))
        result, row = backend_check(root, env, tmp_path / scenarios[0])
        assert result.returncode == 1 and not row.get("evidence_error"), result.stdout + result.stderr
        detail = json.loads(Path(row["execution_context"]).read_text())
        assert len(detail["failures"]) == len(scenarios) + 1
        for failure in detail["failures"]:
            assert failure["test_body"] and "Failed: expected body failure" in failure["error"], failure["error"]
        private = scenarios == ["private"]
        for node in ["test_acp", *(f"test_model[{scenario}]" for scenario in scenarios)]:
            teardown = detail["phases"][f"tests/test_gate.py::{node}"][-1]
            assert teardown["consumers"] == ([] if private else None)
            assert teardown["write_reason"] == (None if private else "command mismatch")
        ledger = json.loads((root / ".git/octopus-check/backend.json").read_text())
        assert list(ledger["passed"]) == ([neighbor] if private else [])


@pytest.mark.parametrize("effect", ["private", "link", "hardlink", "other-cwd"])
async def test_native_peer_requires_private_outputs_through_exit(
    tmp_path, monkeypatch, request, octopus_write_consumers, effect,
):
    import asyncio

    from scripts.pytest_worker import octopus_pytest_worker as worker
    from tests.native_app_server import PEER, NativePeer

    root = tmp_path / "private"
    root.mkdir()
    shared = tmp_path / "shared"
    shared.write_text("")
    target = root / "native-frames.jsonl"
    if effect == "link":
        target.symlink_to(shared)
    if effect == "hardlink":
        target.hardlink_to(shared)
    peer = NativePeer(root, monkeypatch, octopus_write_consumers, request)
    command = [sys.executable, "-u", str(PEER), str(root), "normal"]
    cwd = tmp_path if effect == "other-cwd" else root
    options = {"cwd": cwd, "env": os.environ.copy(), "start_new_session": True}
    peer.prepare(command, options)
    effects = worker.CaseEffects()
    monkeypatch.setattr(worker, "_current", effects)
    worker.observe_write("subprocess.Popen", (command[0], command, cwd, None))
    process = await asyncio.create_subprocess_exec(*command, **options, stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE)
    await asyncio.wait_for(process.communicate(b'{"method":"initialize","id":1}\n'), 5)
    assert process.returncode == 0
    if effect in {"link", "hardlink"}:
        assert shared.read_text()
        target.unlink()
        shared.write_text("")
    await peer.retire()
    assert effects.write_scope(request.node) == (([], None) if effect == "private" else (None, "command mismatch"))


def test_private_creation_and_unresolved_link(tmp_path):
    from scripts.pytest_worker.octopus_pytest_worker import CaseEffects

    effects = CaseEffects()
    new = tmp_path / "account/users/workspace"
    effects.write_path(str(new), entry=True)
    shared = tmp_path / "shared"
    shared.mkdir()
    (tmp_path / "alias").symlink_to(shared)
    effects.write_path(str(tmp_path / "alias/users/workspace"), entry=True)
    assert effects.unknown_reason is None and effects.writes == {str(new), str(shared / "users/workspace")}
    link = tmp_path / "loop"
    link.symlink_to(link)
    effects.write_path(str(link))
    assert effects.unknown_reason == "unknown path"


def test_backend_private_tmp_path_does_not_revoke_an_independent_file(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    case = root / "tests/test_gate.py"
    (root / "tests/account_helper.py").write_text("NAME = 'account'\n")
    (root / "tests/conftest.py").write_text("""
import pytest
@pytest.fixture(autouse=True)
def octopus_private_account(tmp_path_factory):
    from tests.account_helper import NAME
    root = tmp_path_factory.getbasetemp() / NAME
    root.mkdir(exist_ok=True)
    return root
""")
    case.write_text("def test_initial(): pass\n")
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    gates = [make_backend_gate(root)]
    assert runner.run_checks(root, gates, tmp_path / "seed") == 0
    case.write_text("""
import sqlite3
def helper(tmp_path):
    database = tmp_path / 'account/users/local.db'
    database.parent.mkdir(parents=True)
    sqlite3.connect(database).close()
    database.replace(tmp_path / 'saved.db')
    (tmp_path / 'current').symlink_to('saved.db')
    raise RuntimeError("private")
def test_private(tmp_path):
    helper(tmp_path)
""")
    assert runner.run_checks(root, gates, tmp_path / "fail") == 1
    case.write_text("def test_fixed(tmp_path): pass\n")
    assert runner.run_checks(root, gates, tmp_path / "retry") == 0
    [row] = json.loads((tmp_path / "retry/results.json").read_text())["gates"]
    assert (row["executed_files"], row["reused_files"]) == (1, 1)
    assert json.loads(Path(row["execution_context"]).read_text())["targets"] == ["tests/test_gate.py"]


def test_backend_partial_publish_supplement_and_flaky_retest(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    ready = tmp_path / "provider-ready"
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_flaky(): assert Path({str(ready)!r}).is_file()\n"
    )
    (root / "tests/test_other.py").write_text("def test_pass(): pass\n")
    gate = make_backend_gate(root)

    out_fail = tmp_path / "failed"
    assert runner.run_checks(root, [gate], out_fail) == 1
    [first] = json.loads((out_fail / "results.json").read_text())["gates"]
    assert first["counts"]["passed"] == 1 and first["failed_nodes"] == ["tests/test_gate.py::test_flaky"]

    ready.touch()
    out_pass = tmp_path / "retest"
    assert runner.run_checks(root, [gate], out_pass) == 0
    [second] = json.loads((out_pass / "results.json").read_text())["gates"]
    assert (second["action"], second["executed_files"], second["reused_files"]) == ("supplement", 1, 1)
    execution = json.loads(Path(second["execution_context"]).read_text())
    assert execution["targets"] == ["tests/test_gate.py"]
    assert list(execution["phases"]) == ["tests/test_gate.py::test_flaky"]
    original = json.loads(Path(second["retest_report"]).read_text())
    assert original["tests/test_gate.py"]["nodes"] == first["failed_nodes"]
    assert original["tests/test_gate.py"]["report"] == first["report"]


@pytest.mark.parametrize("fault", ["truncated", "replacement", "closed", "exit", "missing-event", "wrong-event", "lost-event"])
def test_backend_distinguishes_timing_and_failure_stream_faults(pytest_checkout, tmp_path, monkeypatch, fault):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    failing = fault.endswith("-event")
    (root / "tests/test_gate.py").write_text(f"def test_signal(): assert {not failing}\n")
    output = tmp_path / "report"
    timing = output / "pytest-execution-timing.json"
    stream = timing.with_suffix(".jsonl")
    events = output / "pytest-execution-failures.jsonl"
    if fault == "lost-event":
        with (root / "scripts/pytest_worker/sitecustomize.py").open("a") as startup:
            startup.write("""
original_open = Path.open
def no_events(self, mode="r", *args, **kwargs):
    if self.name.endswith("-execution-failures.jsonl") and mode == "ab":
        raise OSError("unavailable notification stream")
    return original_open(self, mode, *args, **kwargs)
Path.open = no_events
""")
    read = Path.read_bytes

    def corrupt(path):
        if path == output / "pytest.xml":
            if fault == "truncated":
                stream.write_bytes(read(stream)[:-1])
            elif fault == "replacement":
                stream.write_text(stream.read_text().replace("test_signal", "test_absent"))
            elif fault in ("closed", "exit"):
                summary = json.loads(timing.read_text())
                summary.update({"stream_closed": False} if fault == "closed" else {"exit_code": 1})
                timing.write_text(json.dumps(summary))
            elif fault == "missing-event":
                events.unlink()
            elif fault == "wrong-event":
                events.write_text(events.read_text().replace("test_signal", "test_absent"))
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", corrupt)
    later = runner.Gate("later", "later", (sys.executable, "-c", "pass"), root, "independent")
    assert runner.run_checks(root, [make_backend_gate(root), later], output) == int(failing)
    row, independent = json.loads((output / "results.json").read_text())["gates"]
    assert independent["status"] == "passed"
    ledger = root / ".git/octopus-check/backend.json"
    if failing and not row["evidence_error"]:
        saved = json.loads(ledger.read_text())
        assert not saved["passed"] and active_failures(saved)["tests/test_gate.py"]["report"] == row["report"]
    else:
        assert not ledger.exists()
    if failing:
        assert row["counts"]["failed"] == 1 and row["failed_nodes"] == ["tests/test_gate.py::test_signal"]
        if fault == "lost-event":
            assert "first_failure" not in row and row["failure_log"] is None and not row["evidence_error"]
            return
        assert row["first_failure"]["worker"] == "gw0" and row["first_failure"]["delay_seconds"] >= 0
        assert Path(row["log"]).read_text().count("First pytest failure") == 1
        if fault == "missing-event":
            assert row["failure_log"] is None and not row["evidence_error"]
        else:
            assert "failure stream" in row["evidence_error"]
    else:
        assert row["status"] == "passed" and not row["evidence_error"]
        assert "timing" in row["cache_warning"]


def test_timing_write_failure_keeps_pass_uncached(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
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
    gate = make_backend_gate(root)
    assert runner.run_checks(root, [gate], tmp_path / "initial") == 1
    ready.touch()
    monkeypatch.setenv("FIXTURE_NO_TIMING", "1")
    assert runner.run_checks(root, [gate], tmp_path / "timing-fault") == 0
    [fault_gate] = json.loads((tmp_path / "timing-fault/results.json").read_text())["gates"]
    assert fault_gate["counts"]["passed"] == 1 and fault_gate["cache_warning"] and fault_gate["retest_report"]
    ledger = json.loads((root / ".git/octopus-check/backend.json").read_text())
    assert not ledger["passed"] and "tests/test_gate.py" in active_failures(ledger)
    parsed = read_ledger(root / ".git/octopus-check/backend.json")
    assert parsed is not None
    assert parsed.pending(root, backend_inputs(root, output=tmp_path / "check-pending"))[1] == ("tests/test_gate.py",)


@pytest.mark.parametrize(("scenario", "test", "hooks_code", "reason"), [
    ("collection", "def test_invalid(: pass", "", "collection"),
    ("crash", "def test_crash(): os._exit(7)", "", "workers did not finish normally"),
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
def test_native_backend_rejects_real_worker_collection_and_teardown_faults(
    pytest_checkout, tmp_path, monkeypatch, scenario, test, hooks_code, reason,
):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (root / "tests/test_gate.py").write_text(f"import os\nimport pytest\n{test}\n")
    (root / "tests/conftest.py").write_text(f"import os\nimport pytest\n{hooks_code}\n")
    output = tmp_path / "fault"
    assert runner.run_checks(root, [make_backend_gate(root)], output, cold=True) == 1
    summary = json.loads((output / "results.json").read_text())
    [gate] = summary["gates"]
    assert not summary["success"] and gate["status"] == "failed"
    assert reason in gate["reason"], gate
    if scenario == "collection":
        diagnostics = json.loads((output / "pytest-execution.json").read_text())
        [failure] = [item for item in diagnostics["failures"] if item["nodeid"] == "tests/test_gate.py"]
        assert failure["phase"] == "collection" and failure["worker"] in {"gw0", "gw1"} and "SyntaxError" in failure["error"]
    elif scenario == "outer-wrapper-exception":
        events = (output / "pytest-execution-worker-events.jsonl").read_text().splitlines()
        assert any("outer worker wrapper failed" in (json.loads(line)["exception"] or "") for line in events)
    elif scenario == "hidden-teardown":
        diagnostics = json.loads((output / "pytest-execution.json").read_text())
        [nodeid] = gate["failed_nodes"]
        assert nodeid == "tests/test_gate.py::test_xfail_teardown"
        assert "unexpected finalizer error" in diagnostics["raw_teardown_failures"][nodeid]


@pytest.mark.parametrize("release", [False, True])
def test_xfail_teardown_requires_retesting_the_original_parameter(pytest_checkout, tmp_path, monkeypatch, release, capfd):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    phase = tmp_path / "phase"
    name = "tests/test_gate.py"
    (root / name).write_text(f"""
from pathlib import Path
import pytest
mode = Path({str(phase)!r}).read_text()
@pytest.fixture
def cleanup(value):
    yield
    if mode == "broken" and value == "y": raise RuntimeError("cleanup")
@pytest.mark.parametrize("value", ["x"] if mode == "short" else ["x", "y"])
@pytest.mark.xfail(mode == "broken", reason="expected call")
def test_case(value, cleanup):
    assert mode != "broken"
""")
    (root / "tests/test_other.py").write_text("def test_independent(): pass\n")
    ledger = root / ".git/octopus-check/backend.json"
    node = name + "::test_case[y]"
    gates = [make_backend_gate(root)]
    phase.write_text("broken")
    assert runner.run_checks(root, gates, tmp_path / "broken", cold=release, publish_ledger=release) == 1
    [first] = json.loads((tmp_path / "broken/results.json").read_text())["gates"]
    assert first["returncode"] == 0 and first["failed_nodes"] == [node]
    notice = first["first_failure"]
    assert first["counts"]["skipped"] == 2 and first["counts"]["errors"] == 0
    assert (notice["nodeid"], notice["phase"], notice["worker"]) == (node, "teardown", "gw0")
    assert notice["location"]["file"].endswith(name) and notice["location"]["line"] == 8
    for output in (capfd.readouterr().out, Path(first["log"]).read_text()):
        assert output.count("First pytest failure") == 1
        assert f"{node} teardown on gw0 at " in output
    saved = json.loads(ledger.read_text())
    assert not saved["passed"]
    assert active_failures(saved)[name]["phase_reports"] == {node: {"teardown": [first["report"]]}}
    phase.write_text("short")
    assert runner.run_checks(root, gates, tmp_path / "short") == 1
    assert node in json.loads((tmp_path / "short/results.json").read_text())["gates"][0]["evidence_error"]
    phase.write_text("fixed")
    assert runner.run_checks(root, gates, tmp_path / "fixed") == 0
    [fixed] = json.loads((tmp_path / "fixed/results.json").read_text())["gates"]
    assert json.loads(Path(fixed["retest_report"]).read_text())[name]["report"] == first["report"]


def test_phase_timing_fault_preserves_formal_failure_evidence(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    startup = root / "scripts/pytest_worker"
    evidence = tmp_path / "execution.json"
    timing_stream = tmp_path / "execution-timing.jsonl"
    junit = tmp_path / "report.xml"
    (root / "tests/test_neighbor.py").write_text("def test_neighbor(): pass\n")
    with (startup / "sitecustomize.py").open("a") as stream:
        stream.write(f"""
open_path = Path.open
def fail_timing_output(self, mode="r", *args, **kwargs):
    if self == Path({str(timing_stream)!r}) and mode == "xb":
        open_path(self, mode).close()
        return open_path(Path("/dev/full"), "wb", buffering=0)
    return open_path(self, mode, *args, **kwargs)
Path.open = fail_timing_output
""")
    env.update(PYTHONPATH=os.pathsep.join(map(str, (startup, root))), OCTOPUS_FORMAL_PYTEST_ROOT=str(root))
    with Path("/dev/full").open("wb", buffering=0) as full:
        process = run_diagnostics(
            root, env, evidence, "-m", "pytest", "-n", "2", "--dist=loadfile", "--max-worker-restart=0",
            f"--junitxml={junit}", "-q", "tests/test_gate.py", "tests/test_neighbor.py",
            native_backend=True, stderr=full,
        )
    assert process.returncode == 1, process.stdout
    execution = json.loads(evidence.read_text())
    assert execution["exit_code"] == 1 and execution["pytest_main_completed"] and len(execution["workers"]) == 2
    [failure] = execution["failures"]
    assert failure["phase"] == "call" and "expected fixture failure" in failure["error"]
    assert len(ET.parse(junit).findall(".//failure")) == 1
    assert json.loads((tmp_path / "execution-timing.json").read_text()) == {
        "exit_code": 1, "row_count": None, "stream_closed": True, "complete": False,
    }
