"""Check file reuse, shared effects and failure evidence in native pytest runs."""

from __future__ import annotations

import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts import check_runner as runner
from scripts.backend_inputs import backend_inputs
from scripts.backend_ledger import read_whole_gate_pass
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

    # An ignored root conftest invalidates the whole-gate pass and triggers a full rerun.
    with (root / ".git/info/exclude").open("a") as excludes:
        excludes.write("\n/conftest.py\n")
    (root / "conftest.py").write_text("raise RuntimeError('new root pytest config')\n")
    snap_after = backend_inputs(root, output=tmp_path / "invalidated")
    record = read_whole_gate_pass(root / ".git/octopus-check/backend.json")
    assert record is not None and "conftest.py" in snap_after.files
    assert not record.matches(snap_after, record.env_key, record.capabilities)[0]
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
    assert read_whole_gate_pass(root / ".git/octopus-check/backend.json") is not None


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
    assert fault_gate["counts"]["passed"] == 1 and fault_gate["cache_warning"]
    assert not (root / ".git/octopus-check/backend.json").exists()


@pytest.mark.parametrize(("scenario", "test", "hooks_code", "reason"), [
    ("collection", "def test_invalid(: pass", "", "collection"),
    ("crash", "def test_crash(): os._exit(7)", "", "named test case"),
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
    assert not ledger.exists()
    phase.write_text("fixed")
    assert runner.run_checks(root, gates, tmp_path / "fixed") == 0
    [fixed] = json.loads((tmp_path / "fixed/results.json").read_text())["gates"]
    assert (fixed["action"], fixed["executed_files"], fixed["reused_files"]) == ("run", 2, 0)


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
