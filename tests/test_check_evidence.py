"""Check focused diagnostics, Vitest evidence and combined release settlement."""

from __future__ import annotations

import fcntl
import inspect
import json
import os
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

from scripts import backend_inputs as backend_environment_inputs
from scripts import check_runner as runner
from scripts import vitest_project
from scripts.backend_pytest import failure_stream_path
from scripts.pytest_evidence import failure_details
from tests.check_fixtures import (
    PROJECT,
    active_failures,
    backend_check,
    commit_fixture,
    git,
    make_backend_gate,
    make_vitest_gates,
    observe_results,
    run_diagnostics,
    vitest_environment_keys,
)
from tests.check_fixtures import hook_env as hook_env
from tests.check_fixtures import pytest_checkout as pytest_checkout
from tests.check_fixtures import pytest_template as pytest_template
from tests.check_fixtures import vitest_checkout as vitest_checkout
from tests.check_fixtures import vitest_template as vitest_template

pytestmark = pytest.mark.gate_selftest

# Focused pytest diagnostics & incremental failure persistence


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


def test_focused_pytest_keeps_observed_failure_during_and_after_interruption(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "interrupted pytest evidence"
    target = "tests/test_gate.py"
    running = tmp_path / "second-test-pid"
    (root / target).write_text(f"""
import os, time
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
    failure_log = failure_stream_path(execution)
    with (tmp_path / "runner.log").open("w+") as log, subprocess.Popen(
        command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
    ) as process:
        try:
            deadline = time.monotonic() + 15
            while not (running.is_file() and running.stat().st_size and failure_log.is_file() and failure_log.stat().st_size):
                if process.poll() is not None or time.monotonic() >= deadline:
                    log.seek(0)
                    pytest.fail(f"Failure stream and running test did not overlap:\n{log.read()}")
                time.sleep(0.02)

            test_pid = int(running.read_text())
            os.kill(test_pid, 0)
            # Final summary is not written yet; the incremental failure stream is readable mid-run.
            assert not execution.exists()
            [failure] = [json.loads(line) for line in failure_log.read_text().splitlines()]
            assert failure["kind"] == "failure"
            assert failure["nodeid"] == f"{target}::test_a"
            assert failure["phase"] == "call" and failure["worker"] is None
            assert "ValueError: failure before interruption" in failure["error"]
            assert root / failure["location"]["file"] == root / target
            assert failure["location"]["line"] == 6

            while "first_failure" not in json.loads(manifest.read_text())["gates"][0]:
                if time.monotonic() >= deadline:
                    pytest.fail("No first failure notification during the next test")
                time.sleep(0.02)
            report = json.loads(manifest.read_text())
            assert report["format_version"] == 3 and report["head"] and report["dirty"]
            assert report["inputs_sha256"] and report["env_sha256"]
            assert report["inputs_changed"] is None and report["exit_code"] is None
            assert {"inputs_before", "inputs_after"}.isdisjoint(report)
            [gate] = report["gates"]
            assert gate["status"] == "incomplete" and gate["failure_log"] == str(failure_log)
            notice = gate["first_failure"]
            assert notice["nodeid"] == failure["nodeid"] and notice["phase"] == "call"
            assert notice["worker"] is None and notice["location"] == failure["location"]
            assert notice["delay_seconds"] >= 0
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=15)

    assert process.returncode == 128 + signal.SIGTERM
    assert not Path(f"/proc/{test_pid}").exists()
    for log_path in (tmp_path / "runner.log", output / "pytest-focused.log"):
        content = log_path.read_text()
        assert content.count("First pytest failure") == 1
        assert "pytest-focused" in content and f"{target}::test_a" in content and "serial" in content
    assert [json.loads(line) for line in failure_log.read_text().splitlines()] == [failure]
    report = json.loads(manifest.read_text())
    assert report["state"] == "interrupted" and not report["success"]
    [gate] = report["gates"]
    assert report["exit_code"] == process.returncode and report["inputs_changed"] is None
    assert gate["status"] == "interrupted" and gate["counts"] is None
    assert gate["report"] is None and gate["execution_context"] is None
    assert gate["failure_log"] == str(failure_log)


@pytest.mark.parametrize("mode", ["console", "serial", "parallel"])
def test_focused_selection_accounts_for_every_target(pytest_checkout, tmp_path, mode):
    root, env = pytest_checkout
    target = "tests/test_gate.py"
    calls = tmp_path / "calls"
    (root / target).write_text(f"""
from pathlib import Path
import pytest

@pytest.mark.parametrize("value", ["a::b", "other"])
def test_value(value):
    with Path({str(calls)!r}).open("a") as stream:
        print(value, file=stream)

@pytest.mark.real
def test_live():
    raise AssertionError("excluded")
""")
    parent = f"{target}::test_value"
    missing = [f"{target}::test_live", f"{parent}[a]", f"{target}::test_val"]
    command = ["./scripts/check.sh"]
    if mode == "parallel":
        command.extend(["--release", "--pytest-workers", "2"])
    if mode != "console":
        command.extend(["--output", str(tmp_path / "out")])
    for node in [target, parent, f"{parent}[a::b]", *missing]:
        command.extend(["--pytest-target", node])
    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True, timeout=20)
    assert result.returncode == 1, result.stdout + result.stderr
    assert sorted(calls.read_text().splitlines()) == ["a::b", "other"]
    assert not (root / ".git/octopus-check/backend.json").exists()
    assert all(f"0 selected: {name}" in result.stdout for name in missing)
    if mode != "console":
        [row] = json.loads((tmp_path / "out/results.json").read_text())["gates"]
        assert row["returncode"] == 0 and row["counts"]["passed"] == 2
        assert row["target_counts"] == {target: 2, parent: 2, f"{parent}[a::b]": 1, **dict.fromkeys(missing, 0)}


@pytest.mark.parametrize("workers", [0, 2])
def test_focused_reports_unselected_targets_when_native_resolution_aborts(pytest_checkout, tmp_path, workers):
    root, env = pytest_checkout
    output = tmp_path / "out"
    targets = ["tests/test_gate.py::test_pass_only", "tests/test_gate.py::test_absent"]
    result = subprocess.run(
        ["./scripts/check.sh", "--release", "--pytest-workers", str(workers), "--output", str(output),
         "--pytest-target", targets[0], "--pytest-target", targets[1]],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["returncode"] != 0 and row["target_counts"] == dict.fromkeys(targets, 0)
    assert all(f"0 selected: {name}" in row["evidence_error"] for name in targets)


def test_focused_pytest_cli_certifies_explicit_target_and_console_imports(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "focused"
    target = "tests/test_gate.py"
    (root / "httpx.py").write_text("raise RuntimeError('loaded shadow module')\n")
    (root / target).write_text("import httpx\ndef test_pass_only(): assert httpx.Client\ndef test_other(): assert False\n")
    result = subprocess.run(
        ["./scripts/check.sh", "--pytest-target", f"{target}::test_pass_only", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = json.loads((output / "results.json").read_text())
    [focused] = evidence["gates"]
    assert evidence["success"] and focused["id"] == "pytest-focused" and focused["counts"]["passed"] == 1
    assert Path(focused["execution_context"]).is_file()
    assert focused["failure_log"] is None and "execution" not in focused
    assert not failure_stream_path(Path(focused["execution_context"])).exists()


def test_release_focused_summary_preserves_selection_and_links(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "release"
    target = "tests/test_gate.py::test_pass_only"
    extra = "tests/.agents/data.txt"
    (root / extra).parent.mkdir(exist_ok=True)
    (root / extra).write_text("test input")
    result = subprocess.run(
        ["./scripts/check.sh", "--release", "--pytest-target", target, "--pytest-input", extra, "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((output / "results.json").read_text())
    assert report["format_version"] == 3 and report["inputs_changed"] is False
    [row] = report["gates"]
    assert target in row["argv"] and row["cwd"] == str(root)
    assert extra in row["source_files"] and row["selection_environment"]["PYTEST_ADDOPTS"] is None
    assert "execution" not in row and row["failure_log"] is None
    assert json.loads(Path(row["execution_context"]).read_text())["targets"] == [target]


def test_focused_diagnostics_preserve_context_plugin_text_surrogates_and_reporters(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    target = "tests/test_gate.py"

    # Inherited xdist env vars and an unrelated plugin named dsession do not confuse focused diagnostics.
    (root / "dsession.py").write_text("def pytest_configure(config): config.fixture_plugin_loaded = True\n")
    (root / target).write_text(
        "import os\ndef test_ctx(pytestconfig):\n"
        "    assert pytestconfig.fixture_plugin_loaded\n"
        "    assert os.environ['PYTEST_XDIST_WORKER'] == 'gw-parent'\n"
    )
    ev1 = tmp_path / "ctx.json"
    r1 = run_diagnostics(
        root, {**env, "PYTEST_XDIST_WORKER": "gw-parent", "PYTEST_PLUGINS": "dsession", "PYTHONPATH": str(root)},
        ev1, str(root / ".venv/bin/pytest"), target, "-q",
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert json.loads(ev1.read_text())["workers_started"] == 0
    (root / "dsession.py").unlink()

    # Plugin custom longrepr with --tb=no and surrogate exceptions are both retained in final JSON and stream.
    (root / target).write_text("def test_a(): raise ValueError(chr(0xdcff))\ndef test_b(): pass\n")
    ev2 = tmp_path / "surrogate.json"
    r2 = run_diagnostics(root, env, ev2, str(root / ".venv/bin/pytest"), target, "-q")
    assert r2.returncode == 1
    [surrogate_fail] = json.loads(ev2.read_text())["failures"]
    assert f"ValueError: {chr(0xdcff)}" in surrogate_fail["error"]
    [streamed] = [json.loads(line) for line in failure_stream_path(ev2).read_text().splitlines()]
    assert streamed["error"] == surrogate_fail["error"]

    # Report consumer hook raising still preserves the original test failure ahead of the internal error.
    (root / target).write_text("def test_failure(): assert False, 'expected fixture failure'\n")
    (root / "tests/conftest.py").write_text(f"""from types import SimpleNamespace
import pytest
{inspect.getsource(TerminalOnly)}
{inspect.getsource(WithLocation)}
class BrokenReporter:
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_logreport(self, report):
        if report.failed:
            raise OSError('report consumer failed')
        return (yield)
@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item):
    report = yield
    if report.failed:
        report.longrepr = WithLocation(item.path, 1)
    return report
def pytest_configure(config):
    config.pluginmanager.register(BrokenReporter())
""")
    ev3 = tmp_path / "reporter.json"
    r3 = run_diagnostics(root, env, ev3, str(root / ".venv/bin/pytest"), "--tb=no", "-rN", target, "-q")
    assert r3.returncode == 3
    original, consumer = json.loads(ev3.read_text())["failures"]
    assert original["nodeid"] == f"{target}::test_failure" and original["error"] == "original failure text"
    assert root / original["location"]["file"] == root / target and original["location"]["line"] == 1
    assert consumer["phase"] == "internal" and "OSError: report consumer failed" in consumer["error"]


@pytest.mark.parametrize(("source", "expected_code", "expected_phase", "snippet"), [
    ("test-module", 2, "collection", "ImportError: intentional import failure"),
    ("conftest", 4, "collection", "ImportError: intentional import failure"),
    ("plugin-syntax", 1, "collection", "SyntaxError: invalid syntax"),
    ("environment-plugin", 1, "collection", "missing_octopus_environment_plugin"),
    ("configuration-usage", 4, "internal", "UsageError: cannot configure fixture plugin"),
    ("conftest-system-exit", 1, "collection", "SystemExit: primary conftest import abort"),
])
def test_focused_diagnostics_record_import_and_startup_errors(
    pytest_checkout, tmp_path, source, expected_code, expected_phase, snippet,
):
    root, env = pytest_checkout
    target = "tests/test_gate.py"
    conftest = root / "tests/conftest.py"
    if source == "test-module":
        (root / target).write_text("raise ImportError('intentional import failure')\n")
    elif source == "conftest":
        conftest.write_text("raise ImportError('intentional import failure')\n")
    elif source == "plugin-syntax":
        conftest.write_text("pytest_plugins = ['octopus_fixture_plugin']\n")
        (root / "tests/octopus_fixture_plugin.py").write_text("def :\n")
    elif source == "environment-plugin":
        env["PYTEST_PLUGINS"] = "missing_octopus_environment_plugin"
    elif source == "configuration-usage":
        conftest.write_text(
            "import pytest\ndef pytest_configure():\n    try:\n        import missing_cfg\n"
            "    except ImportError as err:\n        raise pytest.UsageError('cannot configure fixture plugin') from err\n"
        )
    elif source == "conftest-system-exit":
        conftest.write_text("raise SystemExit('primary conftest import abort')\n")

    ev = tmp_path / "startup.json"
    result = run_diagnostics(root, env, ev, str(root / ".venv/bin/pytest"), target, "-q")
    assert result.returncode == expected_code, result.stdout + result.stderr
    [failure] = json.loads(ev.read_text())["failures"]
    assert failure["phase"] == expected_phase and failure["worker"] is None and snippet in failure["error"]


@pytest.mark.parametrize(("hook", "phase", "exit_code"), [
    ("pytest_collection_modifyitems", "collection", 17),
    ("pytest_collection_modifyitems", "collection", 0),
    ("pytest_configure", "startup", 17),
    ("pytest_configure", "startup", 0),
])
def test_focused_diagnostics_record_only_failed_explicit_exits(pytest_checkout, tmp_path, hook, phase, exit_code):
    root, env = pytest_checkout
    conftest = root / "tests/conftest.py"
    statement = {
        17: "pytest.exit('execution rejected by validation plugin', returncode=17)",
        0: "pytest.exit('execution stopped successfully', returncode=0)",
        2: "raise KeyboardInterrupt",
    }[exit_code]
    conftest.write_text(f"import pytest\ndef {hook}():\n    {statement}\n")
    ev = tmp_path / "exit.json"
    result = run_diagnostics(root, env, ev, str(root / ".venv/bin/pytest"), "tests/test_gate.py", "-q")
    assert result.returncode == exit_code, result.stdout + result.stderr
    if exit_code == 17:
        [failure] = json.loads(ev.read_text())["failures"]
        assert failure["phase"] == phase and "execution rejected by validation plugin" in failure["error"]
        assert root / failure["location"]["file"] == conftest and failure["location"]["line"] == 3
    elif phase == "collection":
        assert json.loads(ev.read_text())["failures"] == []
    else:
        assert not ev.exists()


@pytest.mark.parametrize("mode", ["diagnostic", "release"])
def test_focused_pytest_reports_unwritable_execution_artifact(pytest_checkout, tmp_path, monkeypatch, mode):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "source_identity", lambda *_: {})
    monkeypatch.setattr(runner, "environment_identity", lambda *_: {})
    output = tmp_path / f"unwritable-{mode}"
    execution = output / "pytest-focused-execution.json"
    (root / "tests/conftest.py").write_text(
        f"from pathlib import Path\ndef pytest_sessionstart(): Path({str(execution)!r}).mkdir()\n"
    )
    target = "tests/test_gate.py::test_pass_only"
    gate = runner.Gate(
        "pytest-focused", "focused",
        (str(root / ".venv/bin/python"), "-m", "pytest", "-c", "pyproject.toml", target, "-q"),
        root, target, "pytest", source_files=("tests/test_gate.py",),
        pytest_context="required" if mode == "release" else "diagnostic", pytest_selection="focused",
    )
    assert runner.run_checks(root, [gate], output) == int(mode == "release")
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["returncode"] == 0 and row["counts"]["passed"] == 1
    assert bool(row["evidence_error"]) == (mode == "release")
    assert row["execution_context"] is None and row["failure_log"] is None
    assert "Cannot save pytest diagnostic evidence" in (output / "pytest-focused.log").read_text()


def test_focused_parallel_diagnostics_attribute_worker_collection_internal_and_crash_errors(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    target = "tests/test_gate.py"

    # Worker collection error attributed via DSession observer.
    (root / target).write_text("raise ImportError('worker collection import failure')\n")
    ev1 = tmp_path / "collect.json"
    r1 = run_diagnostics(root, env, ev1, str(root / ".venv/bin/pytest"), "-n", "1", target, "-q")
    assert r1.returncode == 1
    data1 = json.loads(ev1.read_text())
    [f1] = data1["failures"]
    assert f1["nodeid"] == target and f1["phase"] == "collection" and f1["worker"] == "gw0"

    # Worker internal error during collection attributed to gw1.
    (root / target).write_text("def test_ok(): pass\n")
    (root / "tests/conftest.py").write_text(
        "def pytest_collection_modifyitems(config):\n"
        "    if getattr(config, 'workerinput', {}).get('workerid') == 'gw1':\n"
        "        raise RuntimeError('worker collection hook failure')\n"
    )
    ev2 = tmp_path / "internal.json"
    r2 = run_diagnostics(root, env, ev2, str(root / ".venv/bin/pytest"), "-n", "2", target, "-q")
    assert r2.returncode in (0, 1, 3)
    [f2] = [item for item in json.loads(ev2.read_text())["failures"] if "worker collection hook failure" in item["error"]]
    assert f2["phase"] == "internal" and f2["worker"] == "gw1"

    # Worker crash records both failure node and worker_crashes entry.
    (root / "tests/conftest.py").unlink()
    (root / target).write_text("import os\ndef test_crash(): os._exit(17)\n")
    ev3 = tmp_path / "crash.json"
    r3 = run_diagnostics(root, env, ev3, str(root / ".venv/bin/pytest"), "-n", "1", "--max-worker-restart=0", target, "-q")
    assert r3.returncode == 1
    data3 = json.loads(ev3.read_text())
    assert data3["failures"][0]["nodeid"] == f"{target}::test_crash" and data3["failures"][0]["worker"] == "gw0"
    assert data3["worker_crashes"][0]["worker"] == "gw0"


# Vitest project gates & hooks


@pytest.mark.parametrize(("project", "path", "expected"), [
    ("frontend", "web/src/smoke.test.ts", True),
    ("tooling", "web/src/smoke.test.ts", False),
    ("frontend", "web/root.test.ts", True),
    ("tooling", "web/root.test.ts", False),
    ("frontend", "web/src/test-results/extra.test.ts", True),
    ("tooling", "web/src/test-results/extra.test.ts", False),
    ("frontend", "server/app_agent_client.js", False),
    ("tooling", "server/app_agent_client.js", True),
    ("frontend", "tests/fixtures/wiki-command-cases.json", True),
    ("tooling", "tests/fixtures/wiki-command-cases.json", True),
    ("frontend", "web/public/icon-192.png", False),
    ("tooling", "web/public/icon-192.png", True),
    ("frontend", "web/e2e/.cache/regression.spec.ts", False),
    ("tooling", "web/e2e/.cache/regression.spec.ts", True),
    ("frontend", "web/.cache/dep.js", False),
    ("tooling", "web/tests/smoke.test.ts", True),
    ("frontend", "web/tests/vitestEvidence.ts", True),
    ("tooling", "web/tests/vitestEvidence.ts", True),
    ("frontend", "scripts/check_temp.py", True),
])
def test_vitest_project_input_boundaries(project, path, expected):
    assert vitest_project.uses_path(project, path) is expected


@pytest.mark.parametrize("tool", ["bun", "node"])
def test_vitest_tracks_fallback_tools_relative_to_web(vitest_checkout, monkeypatch, tool):
    root, _ = vitest_checkout
    web = root / "web"
    for name, body in (("broken", "#!/missing/fixture-interpreter\n"), ("next", "#!/bin/sh\necho first\n")):
        directory = web / name
        directory.mkdir()
        binary = directory / tool
        binary.write_text(body)
        binary.chmod(0o700)
    monkeypatch.setenv("PATH", "broken:next", prepend=os.pathsep)
    assert subprocess.check_output([tool], cwd=web, env=vitest_project.environment(), text=True).strip() == "first"
    before = vitest_environment_keys(root)
    (web / "next" / tool).write_text("#!/bin/sh\necho other\n")
    assert subprocess.check_output([tool], cwd=web, env=vitest_project.environment(), text=True).strip() == "other"
    assert all(a != b for a, b in zip(before, vitest_environment_keys(root), strict=True))


@pytest.mark.parametrize("tool", ["bun", "node"])
def test_vitest_tracks_interpreter_without_touching_script(vitest_checkout, tmp_path, monkeypatch, tool):
    root, _ = vitest_checkout
    web = root / "web"
    monkeypatch.setenv("PATH", "../../first:../../next", prepend=os.pathsep)
    for directory, body in (("first", "#!../../interpreter\n"), ("next", "#!/bin/sh\necho fallback\n")):
        launch = tmp_path / directory / tool
        launch.parent.mkdir()
        launch.write_text(body)
        launch.chmod(0o700)
    script = tmp_path / "first" / tool
    original = backend_environment_inputs.metadata_identity(script)
    interpreter = tmp_path / "interpreter"

    def observe(expected):
        assert backend_environment_inputs.metadata_identity(script) == original
        result = subprocess.check_output([tool], cwd=web, env=vitest_project.environment(), text=True)
        assert result.strip() == expected
        return vitest_environment_keys(root)

    before = observe("fallback")
    for name in ("one", "two"):
        target = tmp_path / name
        target.write_text(f"#!/bin/sh\necho {name}\n")
        target.chmod(0o700)
        interpreter.unlink(missing_ok=True)
        interpreter.symlink_to(target)
        after = observe(name)
        assert all(a != b for a, b in zip(before, after, strict=True))
        before = after
    interpreter.unlink()
    assert all(a != b for a, b in zip(before, observe("fallback"), strict=True))


def test_vitest_env_shebang_searches_path_after_env_starts(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    monkeypatch.setenv("PATH", "../../shim:../../next", prepend=os.pathsep)
    for directory, body in (("shim", "#!/usr/bin/env probe-shell\n"), ("next", "#!/bin/sh\nexit 32\n")):
        launch = tmp_path / directory / "bun"
        launch.parent.mkdir()
        launch.write_text(body)
        launch.chmod(0o700)

    def observe(code):
        result = subprocess.run(["bun"], cwd=root / "web", env=vitest_project.environment(), capture_output=True)
        assert result.returncode == code
        return vitest_environment_keys(root)

    # env started successfully, so a missing command cannot fall back to next/bun.
    before = observe(127)
    shell = tmp_path / "next/probe-shell"
    shell.write_text("#!/bin/sh\nexit 31\n")
    shell.chmod(0o700)
    assert all(a != b for a, b in zip(before, observe(31), strict=True))


def test_vitest_checks_effective_git_helper_directory(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    monkeypatch.delenv("GIT_EXEC_PATH", raising=False)
    baseline = vitest_environment_keys(root)
    default = subprocess.check_output(["git", "--exec-path"], cwd=root / "web", text=True).strip()
    monkeypatch.setenv("GIT_EXEC_PATH", default)
    assert vitest_environment_keys(root) == baseline
    helper = tmp_path / "git-probe"
    helper.write_text("#!/bin/sh\nexit 41\n")
    helper.chmod(0o700)
    monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path))
    assert subprocess.run(["git", "probe"], cwd=root / "web", env=vitest_project.environment()).returncode == 41
    assert all(a != b for a, b in zip(baseline, vitest_environment_keys(root), strict=True))


def test_vitest_unknown_git_default_still_launches_with_original_environment(vitest_checkout, tmp_path, monkeypatch, capfd):
    root, _ = vitest_checkout
    monkeypatch.delenv("GIT_EXEC_PATH", raising=False)
    monkeypatch.setenv("PATH", "../../shim", prepend=os.pathsep)
    shim = tmp_path / "shim/git"
    shim.parent.mkdir()
    shim.write_text("#!/bin/sh\necho private-git-marker >&2\nexit 31\n")
    shim.chmod(0o700)
    (root / "web/src/git.test.ts").write_text("""
import { expect, test } from "vitest";
test("no injected override", () => expect(process.env.GIT_EXEC_PATH).toBeUndefined());
""")
    output = tmp_path / "unknown"
    assert runner.run_checks(root, make_vitest_gates(root, "frontend"), output) == 1
    report = json.loads((output / "results.json").read_text())
    [row] = report["gates"]
    assert row["returncode"] == 0 and row["action"] == "run"
    assert "GIT_EXEC_PATH" in row["evidence_error"] and report["inputs_changed"] is None
    out, err = capfd.readouterr()
    assert "private-git-marker" not in out + err + json.dumps(report)
    assert not (root / ".git/octopus-check/vitest-frontend.json").exists()


def test_vitest_dispatches_the_environment_sampled_before_launch(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    output = tmp_path / "launch"
    monkeypatch.setenv("OCTOPUS_E2E_SCOPE", "shared")

    def change_after_sampling(report):
        [row] = report["gates"]
        if row.get("inputs") and row["status"] == "not-run":
            monkeypatch.setenv("OCTOPUS_E2E_SCOPE", "bogus")

    observe_results(monkeypatch, output, change_after_sampling)
    assert runner.run_checks(root, make_vitest_gates(root, "tooling"), output) == 1
    report = json.loads((output / "results.json").read_text())
    [row] = report["gates"]
    assert report["inputs_changed"] and row["returncode"] == 0
    assert row["environment_drift"] == {"dimensions": ["variables"], "keys": ["OCTOPUS_E2E_SCOPE"]}
    assert not (root / ".git/octopus-check/vitest-tooling.json").exists()


def test_vitest_bun_uses_ancestor_script_interpreter(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    web = root / "web"
    package = web / "package.json"
    package.write_text(package.read_text().replace("node node_modules/vitest/vitest.mjs", "vitest"))
    entry = root / "node_modules/.bin/vitest"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!../../interpreter\n")
    entry.chmod(0o700)
    original = backend_environment_inputs.metadata_identity(entry)
    interpreter = tmp_path / "interpreter"
    marker = tmp_path / "selected"

    def check(name, action, code=0):
        assert backend_environment_inputs.metadata_identity(entry) == original
        output = tmp_path / name
        assert runner.run_checks(root, make_vitest_gates(root), output) == code
        gates = json.loads((output / "results.json").read_text())["gates"]
        assert [row["action"] for row in gates] == [action, action]
        return gates

    for name in ("first", "second"):
        target = tmp_path / name
        target.write_text(f'#!/bin/sh\necho {name} >> ../../selected\nshift\nexec node node_modules/vitest/vitest.mjs "$@"\n')
        target.chmod(0o700)
        interpreter.unlink(missing_ok=True)
        interpreter.symlink_to(target)
        gates = check(f"run-{name}", "run")
        if name == "second":
            assert all(row["environment_changes"] == {"dimensions": ["tools"], "keys": []} for row in gates)
        check(f"reuse-{name}", "reuse")
        assert marker.read_text().splitlines() == [name, name]
        marker.unlink()
    interpreter.unlink()
    gates = check("missing", "run", code=1)
    assert all(row["returncode"] and row["environment_changes"]["dimensions"] == ["tools"] for row in gates)
    assert not marker.exists()


def test_vitest_tooling_launches_child_bun_from_package_path(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    entry = root / "node_modules/.bin/bun"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!../../child-interpreter\n")
    entry.chmod(0o700)
    original = backend_environment_inputs.metadata_identity(entry)
    (root / "web/tests/child.test.ts").write_text("""
import { spawnSync } from "node:child_process";
import { expect, test } from "vitest";
test("child bun", () => expect(spawnSync("bun", ["--version"]).status).toBe(0));
""")
    interpreter = tmp_path / "child-interpreter"
    for label, action in (("first", "run"), ("warm", "reuse"), ("second", "run")):
        if action == "run":
            target = tmp_path / f"child-{label}"
            target.write_text(f"#!/bin/sh\necho {label} >> ../../selected\n")
            target.chmod(0o700)
            interpreter.unlink(missing_ok=True)
            interpreter.symlink_to(target)
        assert backend_environment_inputs.metadata_identity(entry) == original
        output = tmp_path / label
        assert runner.run_checks(root, make_vitest_gates(root), output) == 0
        frontend, tooling = json.loads((output / "results.json").read_text())["gates"]
        assert frontend["action"] == ("run" if label == "first" else "reuse")
        assert tooling["action"] == action
    assert (tmp_path / "selected").read_text().splitlines() == ["first", "second"]


@pytest.mark.parametrize(("layout", "relative"), [
    ("ownership", "../../probe-bin"),
    ("linked", "node_modules/child-bin"),
    ("audit", "../../../probe-bin"),
    ("shared-audit", "../../shared/.cache/octopus-tests/../../../../probe-bin"),
    ("ui", "../probe-bin"),
    ("ui-empty", "../probe-bin"),
    ("unreachable", "missing/../../../probe-bin"),
    ("through-bin", "node_modules/.bin/../../../../probe-bin"),
    ("partition", "evidence/1-chromium-main/../../../../probe-bin"),
])
def test_vitest_tooling_child_path_uses_fixture_cwd(vitest_checkout, tmp_path, monkeypatch, layout, relative):
    root, _ = vitest_checkout
    home = tmp_path / "home"
    cache = tmp_path / "cache"
    if layout == "linked":
        # The same Node script starts Vitest from web and runs again inside
        # the linked fixture. Only the latter interpreter is replaced.
        outer = tmp_path / "interpreter"
        outer.write_text(f'#!/bin/sh\nshift\nexec {shlex.quote(shutil.which("node"))} "$@"\n')
        outer.chmod(0o700)
    homes = {"ui-empty": "", "shared-audit": "../shared"}
    monkeypatch.setenv("HOME", homes.get(layout, str(home)))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("PATH", relative, prepend=os.pathsep)
    base = cache / "octopus-tests/check-tmp"
    if layout.startswith("ui"):
        base = (root / "web" if layout == "ui-empty" else home) / ".cache/octopus-tests"
    base.mkdir(mode=0o700, parents=True)
    tool = "node" if layout in {"linked", "partition"} else "bun"
    entry = root / "web/node_modules/child-bin/node" if layout == "linked" else base / "probe-bin" / tool
    entry.parent.mkdir()
    entry.write_text("#!../../interpreter\n" if layout == "linked" else f"#!{relative}/interpreter\n")
    entry.chmod(0o700)
    original = backend_environment_inputs.metadata_identity(entry)
    marker = tmp_path / "observed"
    (root / "web/tests/child.test.ts").write_text(f"""
import {{ spawnSync }} from "node:child_process";
import {{ mkdirSync, mkdtempSync, rmSync, symlinkSync }} from "node:fs";
import {{ homedir, tmpdir }} from "node:os";
import {{ join, resolve }} from "node:path";
import {{ expect, test }} from "vitest";
test("child tool", () => {{
  const layout = {json.dumps(layout)};
  const parent = layout.startsWith("ui") ? join(homedir(), ".cache/octopus-tests") : tmpdir();
  const work = mkdtempSync(join(parent, "fixture-"));
  try {{
    const cwd = layout.endsWith("audit") ? mkdtempSync(join(work, "runner-")) : work;
    // A previous sibling launched run.ts with the same relative HOME.
    if (layout === "shared-audit") mkdirSync(join(work, homedir(), ".cache/octopus-tests"), {{recursive: true}});
    if (layout === "linked") symlinkSync(resolve("node_modules"), join(cwd, "node_modules"));
    if (layout === "through-bin") mkdirSync(join(cwd, "node_modules/.bin"), {{recursive: true}});
    if (layout === "partition") mkdirSync(join(cwd, "evidence/1-chromium-main"), {{recursive: true}});
    expect(spawnSync("{tool}", ["--version"], {{ cwd }}).status).toBe(0);
  }} finally {{ rmSync(work, {{ recursive: true, force: true }}); }}
}});
""")
    for label, action in (("first", "run"), ("warm", "reuse"), ("second", "run")):
        if action == "run":
            interpreter = base / "interpreter" if layout == "linked" else entry.with_name("interpreter")
            interpreter.write_text(f"#!/bin/sh\necho {label} >> {shlex.quote(str(marker))}\n")
            interpreter.chmod(0o700)
        output = tmp_path / label
        assert runner.run_checks(root, make_vitest_gates(root, "tooling"), output) == 0
        [row] = json.loads((output / "results.json").read_text())["gates"]
        assert backend_environment_inputs.metadata_identity(entry) == original
        if layout == "unreachable":
            assert not marker.exists()
            assert row["action"] == ("run" if label == "first" else "reuse")
            continue
        assert row["action"] == action
        if label == "second":
            assert row["environment_changes"] == {"dimensions": ["tools"], "keys": []}
        assert marker.read_text().splitlines() == (["first", "second"] if label == "second" else ["first"])


@pytest.mark.parametrize(("home", "relative"), [
    (".", ".cache/octopus-tests/../../../../probe-bin"),
    ("profile/../user/data", "user/data/.cache/../../../../../probe-bin"),
    ("../shared", "../shared/.cache/octopus-tests/../../../../probe-bin"),
])
def test_vitest_tracks_node_after_runner_creates_cache(vitest_checkout, tmp_path, monkeypatch, home, relative):
    root, _ = vitest_checkout
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("PATH", relative, prepend=os.pathsep)
    node = cache / "octopus-tests/check-tmp/probe-bin/node"
    node.parent.mkdir(parents=True)
    node.write_text(f"#!{relative}/interpreter\n")
    node.chmod(0o700)
    original = backend_environment_inputs.metadata_identity(node)
    marker = tmp_path / "observed"
    # Run the real Bun entry through collection. The selected Node interpreter
    # supplies an empty collection so the runner stops before launching services.
    (root / "web/tests/child.test.ts").write_text(f"""
import {{ spawnSync }} from "node:child_process";
import {{ mkdirSync, mkdtempSync, rmSync, writeFileSync }} from "node:fs";
import {{ tmpdir }} from "node:os";
import {{ join }} from "node:path";
import {{ expect, test }} from "vitest";
test("collection tool", () => {{
  const cwd = mkdtempSync(join(tmpdir(), "fixture-"));
  try {{
    const bin = join(cwd, "node_modules/.bin");
    mkdirSync(bin, {{recursive: true}});
    writeFileSync(join(bin, "playwright"), "#!/usr/bin/env node\\n", {{mode: 0o700}});
    const result = spawnSync("bun", [{json.dumps(str(PROJECT / "web/e2e/run.ts"))}, "offline"],
      {{ cwd, encoding: "utf8" }});
    expect(result.stderr).toContain("No tests found");
    expect(result.status).toBe(1);
  }} finally {{ rmSync(cwd, {{ recursive: true, force: true }}); }}
}});
""")
    for label, action in (("first", "run"), ("warm", "reuse"), ("second", "run")):
        if action == "run":
            interpreter = node.with_name("interpreter")
            interpreter.write_text(f"#!/bin/sh\necho {label} >> {shlex.quote(str(marker))}\n"
                                   "echo '{\"errors\":[],\"suites\":[]}'\n")
            interpreter.chmod(0o700)
        output = tmp_path / label
        assert runner.run_checks(root, make_vitest_gates(root, "tooling"), output) == 0
        [row] = json.loads((output / "results.json").read_text())["gates"]
        assert backend_environment_inputs.metadata_identity(node) == original
        assert row["action"] == action
        if label == "second":
            assert row["environment_changes"] == {"dimensions": ["tools"], "keys": []}
        assert marker.read_text().splitlines() == (["first", "second"] if label == "second" else ["first"])


def test_vitest_shell_shebang_tracks_external_script_argument(vitest_checkout, tmp_path, monkeypatch):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web")
    shim = tmp_path / "shim/bun"
    shim.parent.mkdir()
    shim.write_text("#!/bin/sh ../../selector\n")
    shim.chmod(0o700)
    original = backend_environment_inputs.metadata_identity(shim)
    real_bun = shlex.quote(shutil.which("bun"))
    monkeypatch.setenv("PATH", "../../shim", prepend=os.pathsep)
    selector = tmp_path / "selector"
    for name, action in (("first", "run"), ("warm", "reuse"), ("second", "run")):
        if action == "run":
            selector.write_text(f'echo {name} >> ../../selected\nshift\nexec {real_bun} "$@"\n')
        assert backend_environment_inputs.metadata_identity(shim) == original
        output = tmp_path / name
        assert runner.run_checks(root, make_vitest_gates(root), output, staged=name != "first") == 0
        rows = json.loads((output / "results.json").read_text())["gates"]
        assert [row["action"] for row in rows] == [action, action]
    assert (tmp_path / "selected").read_text().splitlines() == ["first", "first", "second", "second"]


def test_vitest_unverifiable_interpreter_runs_without_reuse(vitest_checkout, tmp_path, monkeypatch, capfd):
    root, env = vitest_checkout
    smoke = root / "web/src/smoke.test.ts"
    original_test = smoke.read_text()
    smoke.write_text(original_test.replace("toBe(4)", "toBe(5)"))
    gates = make_vitest_gates(root, "frontend")
    ledger = root / ".git/octopus-check/vitest-frontend.json"
    assert runner.run_checks(root, gates, tmp_path / "failed") == 1
    pending = json.loads(ledger.read_text())["failures"]
    assert pending
    smoke.write_text(original_test)
    git(root, env, "add", "--", "web")
    shim = tmp_path / "shim"
    shim.mkdir()
    bun = shim / "bun"
    bun.write_text(f"#!/bin/sh\nexec {shlex.quote(shutil.which('bun'))} \"$@\"\n")
    bun.chmod(0o700)
    monkeypatch.setenv("PATH", "../../shim", prepend=os.pathsep)
    assert runner.run_checks(root, gates, tmp_path / "warm", staged=True) == 0
    original = ledger.read_bytes()
    assert "key" in json.loads(original)
    read = Path.open

    def unreadable(path, *args, **kwargs):
        if path.name == "bun" and path.parent.name == "shim":
            raise PermissionError("private-path-marker")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable)
    monkeypatch.setenv("LANG", "private-lang-marker")
    for name in ("ci", "release", "hook"):
        output = tmp_path / name
        assert runner.run_checks(root, gates, output, cold=name != "hook", publish_ledger=name == "release",
                                 staged=name == "hook") == 1
        report = json.loads((output / "results.json").read_text())
        assert report["inputs_changed"] is None and "private-path-marker" not in json.dumps(report)
        [row] = report["gates"]
        assert row["action"] == "run" and row["executed_files"] == 1
        assert row["returncode"] == 0 and "unverified" in row["evidence_error"]
        if name == "ci":
            assert ledger.read_bytes() == original
        else:
            remaining = json.loads(ledger.read_text())
            assert "key" not in remaining and remaining["failures"] == pending
        if name == "release":
            assert row["environment_changes"] == {"dimensions": ["variables"], "keys": ["LANG"], "unknown": ["tools"]}
            out, err = capfd.readouterr()
            assert "variables, LANG" in out and "private-lang-marker" not in out + err + json.dumps(report)
    monkeypatch.setattr(Path, "open", read)
    assert runner.run_checks(root, gates, tmp_path / "recovered", staged=True) == 0
    assert json.loads((tmp_path / "recovered/results.json").read_text())["gates"][0]["action"] == "run"


def test_vitest_explains_project_environment_without_values(vitest_checkout, tmp_path, monkeypatch, capfd):
    root, _ = vitest_checkout
    gates = make_vitest_gates(root)
    ledger = root / ".git/octopus-check"
    private = "VITE_PRIVATE_LABEL"
    sentinel = "hidden-fixture-value"

    def check(name, actions):
        output = tmp_path / name
        assert runner.run_checks(root, gates, output) == 0
        receipt = (output / "results.json").read_text()
        out, err = capfd.readouterr()
        records = "".join(path.read_text() for path in ledger.glob("vitest-*.json"))
        for forbidden in (sentinel, private):
            assert forbidden not in receipt + out + err + records
        rows = json.loads(receipt)["gates"]
        assert [row["action"] for row in rows] == actions
        return [row["environment_changes"] for row in rows]

    assert check("initial", ["run", "run"]) == [None, None]
    monkeypatch.setenv("UNRELATED_PROBE", sentinel)
    unchanged = {"dimensions": [], "keys": []}
    assert check("unrelated", ["reuse", "reuse"]) == [unchanged, unchanged]
    monkeypatch.setenv("PYTHONUNBUFFERED", sentinel)
    assert check("python", ["reuse", "run"]) == [
        unchanged, {"dimensions": ["variables"], "keys": ["PYTHONUNBUFFERED"]}]

    old = ledger / "vitest-frontend.json"
    record = json.loads(old.read_text())
    del record["environment"]
    old.write_text(json.dumps(record))
    monkeypatch.setenv("LANGUAGE", sentinel)
    monkeypatch.setenv(private, sentinel)
    monkeypatch.setenv("PATH", "../../empty", prepend=os.pathsep)
    (root / "web/node_modules/fixture").write_text("updated")
    assert check("shared", ["run", "run"]) == [
        None, {"dimensions": ["dependencies", "variables"], "keys": ["LANGUAGE", "PATH"]}]


def test_vitest_pass_counts_on_read_and_write(tmp_path):
    path = tmp_path / "vitest-tooling.json"
    counts = dict(total=2, passed=0, skipped=1, todo=1, failed=0)
    row = dict(report=str(tmp_path / "native.json"), executed_files=1, counts=counts)
    valid = vitest_project.pass_record("key", row)
    path.write_text(json.dumps(valid))
    assert vitest_project.read_ledger(path) == valid
    for files, values in [
        (False, counts), (0, counts), (True, counts),
        (1, dict.fromkeys(counts, 0)), (1, counts | {"total": 3}),
        (1, counts | {"passed": -1, "skipped": 2}), (1, counts | {"failed": False}),
        (1, counts | {"failed": 1, "todo": 0}),
    ]:
        path.write_text(json.dumps({**valid, "files": files, "counts": values}))
        assert "key" not in vitest_project.read_ledger(path)
        with pytest.raises(ValueError):
            vitest_project.pass_record("key", dict(row, executed_files=files, counts=values))


def test_vitest_checks_native_details_against_completed_modules(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    (root / "web/tests/skips.test.ts").write_text("""
import { describe, test } from 'vitest'
describe('group', () => { test.skip('later', () => {}); test.todo('maybe') })
describe.todo('future')
""")
    output = tmp_path / "complete"
    assert runner.run_checks(root, make_vitest_gates(root, "tooling"), output) == 0
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["counts"] == dict(total=5, passed=1, skipped=2, todo=2, failed=0)
    native = Path(row["report"]).read_text()
    detail = (Path(row["diagnostics"]) / "run.json").read_text()
    for fault in ("truncate", "swap", "missing-file", "duplicate", "project", "suite-state",
                  "suite-total", "running", "wrong-sum", "boolean", "negative", "exit"):
        report, receipt = json.loads(native), json.loads(detail)
        result = row.copy()
        files = report["testResults"]
        module = next(m for m in receipt["modules"] if m["file"].endswith("/skips.test.ts"))
        if fault == "truncate":
            files[0]["assertionResults"].pop()
        elif fault == "swap":
            files[0]["assertionResults"], files[1]["assertionResults"] = (
                files[1]["assertionResults"], files[0]["assertionResults"])
        elif fault == "missing-file":
            files.pop()
        elif fault == "duplicate":
            receipt["modules"].append(module)
        elif fault == "project":
            module["project"] = "frontend"
        elif fault == "suite-state":
            module["suites"][0]["state"] = "pending"
        elif fault == "suite-total":
            report["numPassedTestSuites"] += 1
        elif fault == "running":
            files[0]["assertionResults"][0]["status"] = "pending"
        elif fault == "wrong-sum":
            report["numPassedTests"] = 2
        elif fault == "boolean":
            report["numPassedTests"] = True
        elif fault == "negative":
            report["numFailedTests"] = -1
        else:
            result["returncode"] = 1
        with pytest.raises(ValueError):
            vitest_project.project_evidence(report, receipt, "tooling", result)


def test_vitest_all_skipped_and_zero_assertion_initialization_failure(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    gates = make_vitest_gates(root)
    (root / "web/src/smoke.test.ts").write_text("import { test } from 'vitest'; test.skip('later', () => {}); test.todo('todo')")
    (root / "web/tests/smoke.test.ts").write_text("throw Error('initialization failed')")
    output = tmp_path / "results"
    assert runner.run_checks(root, gates, output) == 1
    skipped, failed = json.loads((output / "results.json").read_text())["gates"]
    assert skipped["status"] == "passed" and skipped["counts"] == dict(total=2, passed=0, failed=0, skipped=1, todo=1)
    assert failed["status"] == "failed" and failed["counts"]["total"] == 0 and not failed["evidence_error"]
    assert_pending_vitest(root / ".git/octopus-check/vitest-tooling.json", failed)


def test_vitest_hit_rechecks_project_receipt_and_native_files(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    gates = make_vitest_gates(root)

    def check(label, expected):
        output = tmp_path / label
        assert runner.run_checks(root, gates, output) == 0
        rows = json.loads((output / "results.json").read_text())["gates"]
        assert [row["action"] for row in rows] == expected
        return rows

    _, tooling = check("first", ["run", "run"])
    receipt = tmp_path / "first/results.json"
    data = json.loads(receipt.read_text())
    data["gates"][0]["cache_warning"] = "post-commit warning"
    receipt.write_text(json.dumps(data))
    check("warm", ["reuse", "reuse"])
    data["gates"][0]["command_sha256"] = "changed"
    receipt.write_text(json.dumps(data))
    _, hit = check("changed-command", ["run", "reuse"])
    assert hit["sources"] == [tooling["report"]]
    detail = Path(tooling["diagnostics"]) / "run.json"
    original = detail.read_bytes()
    detail.write_bytes(original.replace(b"passed", b"failed"))
    assert detail.read_bytes() != original and detail.stat().st_size == len(original)
    check("changed-end", ["reuse", "run"])


def test_vitest_project_gates_reuse_ci_isolation_and_config_selection(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    web = root / "web"
    (web / "extra.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    # Separate vitest.config.ts must not override vite.config.ts used by formal gates.
    (web / "vitest.config.ts").write_text(
        (web / "vite.config.ts").read_text().replace("['*.test.ts', 'src/**/*.test.ts']", "['src/smoke.test.ts']")
    )
    smoke = web / "tests/smoke.test.ts"
    smoke.write_text(smoke.read_text() + """
test('fixture child does not inherit outer browser reservation', () => {
  expect(process.env.OCTOPUS_TARGETED_CHECK_DIR).toBeUndefined();
});
""")
    control = tmp_path / "outer-control"
    control.mkdir()
    monkeypatch.setenv("OCTOPUS_TARGETED_CHECK_DIR", str(control))
    gates = make_vitest_gates(root)

    # Cold --ci allows Vite to create .vite-temp without writing local ledgers.
    out_ci = tmp_path / "ci"
    assert runner.run_checks(root, gates, out_ci, cold=True) == 0
    assert (web / "node_modules/.vite-temp").is_dir()
    ci_report = json.loads((out_ci / "results.json").read_text())
    assert ci_report["success"] and ci_report["inputs_changed"] is False
    assert [(g["id"], g["executed_files"]) for g in ci_report["gates"]] == [("vitest-frontend", 2), ("vitest-tooling", 1)]
    assert not (root / ".git/octopus-check").exists()

    # Local run publishes passes; second run reuses both; frontend edit reruns only frontend.
    assert runner.run_checks(root, gates, tmp_path / "local-first") == 0
    assert runner.run_checks(root, gates, tmp_path / "local-warm") == 0
    warm_actions = {g["id"]: g["action"] for g in json.loads((tmp_path / "local-warm/results.json").read_text())["gates"]}
    assert warm_actions == {"vitest-frontend": "reuse", "vitest-tooling": "reuse"}

    (web / "src/smoke.test.ts").write_text((web / "src/smoke.test.ts").read_text() + "// edit\n")
    assert runner.run_checks(root, gates, tmp_path / "local-fe") == 0
    fe_actions = {g["id"]: g["action"] for g in json.loads((tmp_path / "local-fe/results.json").read_text())["gates"]}
    assert fe_actions == {"vitest-frontend": "run", "vitest-tooling": "reuse"}

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "other-cache"))
    moved = tmp_path / "moved-cache"
    assert runner.run_checks(root, gates, moved) == 0
    assert [g["action"] for g in json.loads((moved / "results.json").read_text())["gates"]] == ["run", "run"]

    monkeypatch.setenv("OCTOPUS_E2E_SCOPE", "bogus")
    invalid = tmp_path / "invalid-scope"
    assert runner.run_checks(root, gates, invalid) == 1
    for gate in gates:
        assert "Unknown E2E state scope" in (invalid / f"{gate.id}.log").read_text()


def test_vitest_failure_attribution_stderr_safety_and_pass_revocation(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    web = root / "web"
    tests = web / "tests"
    smoke = tests / "smoke.test.ts"
    original = smoke.read_text()
    gate = make_vitest_gates(root, "tooling")
    ledger = root / ".git/octopus-check/vitest-tooling.json"

    # Ordinary test stderr mentioning close diagnostics still passes and publishes a pass.
    smoke.write_text(original + """
test('stderr', () => {
  console.error('error during close')
  console.error('[vitest-pool]: Failed to terminate forks worker for test files smoke.test.ts.')
})
""")
    assert runner.run_checks(root, gate, tmp_path / "stderr-ok") == 0
    assert ledger.exists()

    # Global setup close failure fails the gate and revokes the previous pass.
    (tests / "close.ts").write_text(
        "export default function setup() { return () => { throw new Error('close fixture failure'); }; }\n"
    )
    monkeypatch.setenv("NODE_ENV", "verify-close")
    assert runner.run_checks(root, gate, tmp_path / "close-fail") == 1
    assert "close fixture failure" in (tmp_path / "close-fail/vitest-tooling.log").read_text()
    [close] = json.loads((tmp_path / "close-fail/results.json").read_text())["gates"]
    assert "error during close" in close["execution_error"] and not close["evidence_error"]
    assert not ledger.exists()
    monkeypatch.delenv("NODE_ENV")

    # Suite, file, and assertion failures are attributed in diagnostics and leave no pass.
    (tests / "suite.test.ts").write_text(
        "import { beforeAll, describe, test } from 'vitest';\n"
        "describe('nested suite', () => { beforeAll(() => { throw new Error('suite init failed'); }); test('x', () => {}); });\n"
    )
    (tests / "file.test.ts").write_text("throw new Error('file init failed');\n")
    (tests / "assertion.test.ts").write_text("import { expect, test } from 'vitest';\ntest('assert case', () => expect(3).toBe(4));\n")
    assert runner.run_checks(root, gate, tmp_path / "failures") == 1
    [row] = json.loads((tmp_path / "failures/results.json").read_text())["gates"]
    assert any(node.endswith("assertion.test.ts::assert case") for node in row["failed_nodes"])
    diag = json.loads((Path(row["diagnostics"]) / "run.json").read_text())
    modules = {Path(m["file"]).name: m for m in diag["modules"]}
    assert modules["file.test.ts"]["errors"][0]["message"] == "file init failed"
    assert modules["suite.test.ts"]["suites"][0]["errors"][0]["message"] == "suite init failed"
    assert not row["evidence_error"]
    assert_pending_vitest(ledger, row)


def assert_pending_vitest(ledger, row):
    record = json.loads(ledger.read_text())
    assert "key" not in record and not record.get("sources")
    [pending] = record["failures"].values()
    assert pending and all(item["latest"] == row["report"] for item in pending)


@pytest.mark.parametrize("fault", ["pool", "timeout", "both"])
def test_vitest_shutdown_errors_after_run_end(vitest_checkout, tmp_path, monkeypatch, fault):
    root, _ = vitest_checkout
    web = root / "web"
    if fault == "pool":
        monkeypatch.setenv("NODE_ENV", "verify-pool")
        message = "Failed to terminate"
    else:
        monkeypatch.setenv("NODE_ENV", "verify-close")
        config = web / "vite.config.ts"
        config.write_text(config.read_text().replace("400 : 10000", "400 : 500"))
        if fault == "timeout":
            # Vitest starts its process timeout only after global teardown resolves.
            teardown = "setTimeout(() => {}, 3000)"
            message = "process timeout"
        else:
            teardown = "throw Error('close failed')"
            message = "error during close"
            (web / "tests/smoke.test.ts").write_text("import { test } from 'vitest'; test('broken', () => {throw Error()})")
        (web / "tests/close.ts").write_text(f"export default () => () => {{ {teardown} }}")
    output = tmp_path / fault
    assert runner.run_checks(root, make_vitest_gates(root, "tooling"), output) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert message in row["execution_error"] and not row["evidence_error"]
    assert row["returncode"] == 1
    if fault == "both":
        assert row["failed_nodes"][0].endswith("::broken")
        assert_pending_vitest(root / ".git/octopus-check/vitest-tooling.json", row)


def test_vitest_stop_retires_global_teardown_before_native_timeout(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    env["NODE_ENV"] = "verify-close"
    shutil.copy2(PROJECT / "scripts/targeted_check.py", root / "scripts/targeted_check.py")
    control, output, marker = (tmp_path / name for name in ("control", "output", "closing"))
    (root / "web/tests/close.ts").write_text(f"""
import {{ writeFileSync }} from 'node:fs'
export default () => async () => {{
  writeFileSync({json.dumps(str(marker))}, String(process.pid))
  await new Promise(resolve => setTimeout(resolve, 30000))
}}
""")
    cli = [sys.executable, "-m", "scripts.targeted_check"]
    command = ["./scripts/check.sh", "--gate", "vitest-tooling", "--output", str(output)]
    process = subprocess.Popen([*cli, "run", str(control), "--", *command], cwd=root, env=env)
    try:
        deadline = time.monotonic() + 15
        while not marker.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        assert (output / "vitest-tooling-diagnostics/run.json").is_file()
    finally:
        subprocess.run([*cli, "stop", str(control)], cwd=root, env=env, check=True, timeout=5)
        process.wait(timeout=20)
    assert process.returncode == 143 and not (Path("/proc") / marker.read_text()).exists()
    assert json.loads((control / "retirement.json").read_text())["stop_requested"]
    assert json.loads((output / "results.json").read_text())["state"] == "interrupted"
    ledger = root / ".git/octopus-check/vitest-tooling.json"
    assert not ledger.exists()
    with ledger.with_suffix(".lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_vitest_unhandled_error_preserves_confirmed_failures(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    gate = make_vitest_gates(root, "tooling")
    mode = tmp_path / "mode"
    (root / "web/tests/smoke.test.ts").write_text(f"""
import {{ test }} from 'vitest'
import {{ readFileSync }} from 'node:fs'
const mode = readFileSync({json.dumps(str(mode))}, 'utf8')
test('independent', async () => {{
  if (mode !== 'skip') {{
    void Promise.reject(Error('unhandled in worker'))
    await new Promise(resolve => setImmediate(resolve))
  }}
}})
test.skipIf(mode === 'skip')('broken', () => {{ if (mode === 'both') throw Error('broken') }})
""")
    for fault in ("only", "both", "skip"):
        mode.write_text(fault)
        output = tmp_path / fault
        assert runner.run_checks(root, gate, output) == 1
        [row] = json.loads((output / "results.json").read_text())["gates"]
        if fault == "skip":
            assert row["returncode"] == 0 and "broken" in row["evidence_error"]
        else:
            assert json.loads((Path(row["diagnostics"]) / "run.json").read_text())["unhandled_errors"]
            assert not row["evidence_error"] and "unhandled" in row["execution_error"]
            if fault == "both":
                assert_pending_vitest(root / ".git/octopus-check/vitest-tooling.json", row)


def test_vitest_keeps_all_failed_cases_until_complete_retest(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    gate = make_vitest_gates(root, "tooling")
    ledger = root / ".git/octopus-check/vitest-tooling.json"
    mode = tmp_path / "mode"
    source = root / "web/tests/smoke.test.ts"
    original = f"""
import {{ test }} from 'vitest'
import {{ readFileSync }} from 'node:fs'
const mode = readFileSync({json.dumps(str(mode))}, 'utf8')
for (let i = 0; i < 24; i++) {{
  if (i === 21 && mode === 'missing') continue
  const run = i === 21 && mode === 'skip' ? test.skip : i === 21 && mode === 'todo' ? test.todo : test
  run('case ' + i, () => {{ if (mode === 'all' || mode === String(i)) throw Error('broken') }})
}}
"""
    source.write_text(original)

    def check(label, value, code, **options):
        mode.write_text(value)
        output = tmp_path / label
        assert runner.run_checks(root, gate, output, **options) == code
        [row] = json.loads((output / "results.json").read_text())["gates"]
        return row

    first = check("first", "21", 1)
    failed = check("second", "all", 1)
    assert failed["failed_nodes_count"] == 24 and len(failed["failed_nodes"]) == 20
    check("third", "22", 1)
    source.write_text(original + "// different input\n")
    assert "retest_report" not in check("changed", "missing", 0)
    assert check("changed-hit", "missing", 0)["action"] == "reuse"
    source.write_text(original)
    for fault in ("missing", "skip", "todo"):
        gap = check(fault, fault, 1, fresh=fault == "skip")
        assert gap["returncode"] == 0 and "case 21" in gap["evidence_error"]
        assert "retest_report" not in gap

    previous = ledger.read_bytes()
    replace = os.replace

    def fail_terminal(src, dst):
        if dst == tmp_path / "terminal/results.json" and json.loads(Path(src).read_text())["state"] == "complete":
            raise OSError("terminal unavailable")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_terminal)
        check("terminal", "pass", 1)
    assert ledger.read_bytes() == previous

    def fail_publish(src, dst):
        if dst == tmp_path / "details/vitest-tooling-retests.json":
            raise OSError("retest details unavailable")
        if dst == ledger:
            raise OSError("ledger unavailable")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_publish)
        assert "ledger unavailable" in check("failure-write", "23", 1)["evidence_error"]
        assert "retest details unavailable" in check("details", "pass", 0)["cache_warning"]
        assert "ledger unavailable" in check("warning", "pass", 0)["cache_warning"]
    assert ledger.read_bytes() == previous
    assert check("still-missing", "missing", 1)["action"] == "run"
    retry = check("complete", "pass", 0)
    assert retry["retest_passed_files"] == [str(source)]
    history = json.loads(Path(retry["retest_report"]).read_text())
    assert len(history) == 24
    [middle] = [item for item in history if item["path"] == ["case 21"]]
    assert middle["first"] == first["report"] and middle["latest"] == failed["report"]
    assert check("hit", "pass", 0)["action"] == "reuse"


def test_vitest_reports_flaky_only_after_final_confirmation(vitest_checkout, tmp_path, capfd):
    root, _ = vitest_checkout
    gate = make_vitest_gates(root, "tooling")
    source = root / "web/tests/smoke.test.ts"
    mode = tmp_path / "mode"
    original = f"""
import {{ test }} from 'vitest'
import {{ readFileSync, appendFileSync }} from 'node:fs'
test('original', () => {{
  const mode = readFileSync({json.dumps(str(mode))}, 'utf8')
  if (mode === 'fail') throw Error('failed')
  if (mode === 'drift') appendFileSync({json.dumps(str(source))}, '// changed')
}})
"""
    source.write_text(original)
    mode.write_text("fail")
    assert runner.run_checks(root, gate, tmp_path / "fail") == 1
    mode.write_text("drift")
    assert runner.run_checks(root, gate, tmp_path / "drift") == 1
    report = json.loads((tmp_path / "drift/results.json").read_text())
    [row] = report["gates"]
    assert report["inputs_changed"] and row["status"] == "failed" and row["returncode"] == 0
    assert Path(row["retest_report"]).is_file() and not row.get("retest_passed_files")
    assert "FLAKY" not in capfd.readouterr().out
    source.write_text(original)
    mode.write_text("fixed")
    assert runner.run_checks(root, gate, tmp_path / "fixed") == 0
    assert "FLAKY" in capfd.readouterr().out


def test_vitest_failure_belongs_to_executed_inputs(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    gate = make_vitest_gates(root, "tooling")
    source = root / "web/tests/smoke.test.ts"
    trigger = tmp_path / "edit"
    original = f"""
import {{ test }} from 'vitest'
import {{ existsSync, appendFileSync }} from 'node:fs'
if (existsSync({json.dumps(str(trigger))})) {{
  appendFileSync({json.dumps(str(source))}, '// concurrent change')
  test('transient', () => {{ throw Error() }})
}}
test('stable', () => {{}})
"""
    source.write_text(original)
    trigger.touch()
    assert runner.run_checks(root, gate, tmp_path / "drift") == 1
    assert json.loads((tmp_path / "drift/results.json").read_text())["inputs_changed"]
    trigger.unlink()
    source.write_text(original)
    assert runner.run_checks(root, gate, tmp_path / "stable") == 0
    assert "retest_report" not in json.loads((tmp_path / "stable/results.json").read_text())["gates"][0]


def test_vitest_same_named_suites_have_independent_results(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    gate = make_vitest_gates(root, "tooling")
    flag = tmp_path / "fail"
    (root / "web/tests/smoke.test.ts").write_text(f"""
import {{ existsSync }} from 'node:fs'
import {{ describe, test }} from 'vitest'
describe('duplicate', () => test('one', () => {{}}))
if (existsSync({json.dumps(str(flag))})) describe('duplicate', () => {{
  test('two', () => {{ throw Error('failed in second suite') }})
}})
""")
    flag.touch()
    assert runner.run_checks(root, gate, tmp_path / "first") == 1
    [first] = json.loads((tmp_path / "first/results.json").read_text())["gates"]
    assert not first["evidence_error"] and first["failed_nodes"][0].endswith("::duplicate two")
    flag.unlink()
    assert runner.run_checks(root, gate, tmp_path / "missing") == 1
    [gap] = json.loads((tmp_path / "missing/results.json").read_text())["gates"]
    assert gap["returncode"] == 0 and "two" in gap["evidence_error"]


@pytest.mark.parametrize("same_line", [False, True])
def test_vitest_same_title_cannot_substitute_a_skipped_failure(vitest_checkout, tmp_path, same_line):
    root, _ = vitest_checkout
    gate = make_vitest_gates(root, "tooling")
    mode = tmp_path / "mode"
    cases = ("test.for([1, 2])('same', (n, ctx) => run(n, ctx))" if same_line else
             "test('same', ctx => run(1, ctx))\ntest('same', ctx => run(2, ctx))")
    (root / "web/tests/smoke.test.ts").write_text(f"""
import {{ test }} from 'vitest'
import {{ readFileSync }} from 'node:fs'
const mode = readFileSync({json.dumps(str(mode))}, 'utf8')
function run(n, ctx) {{
  if (mode === 'other' && n === 1 || mode !== 'other' && mode !== 'all' && n === 2) ctx.skip()
  if (mode === 'fail') throw Error('first')
}}
{cases}
""")
    mode.write_text("fail")
    assert runner.run_checks(root, gate, tmp_path / "first") == 1
    [file] = json.loads((tmp_path / "first/vitest-tooling.json").read_text())["testResults"]
    a, b = file["assertionResults"]
    assert (a["status"], b["status"]) == ("failed", "skipped")
    assert (a["location"] == b["location"]) == same_line
    mode.write_text("other")
    assert runner.run_checks(root, gate, tmp_path / "swapped") == 1
    [gap] = json.loads((tmp_path / "swapped/results.json").read_text())["gates"]
    assert gap["returncode"] == 0 and "same" in gap["evidence_error"]
    mode.write_text("all" if same_line else "original")
    assert runner.run_checks(root, gate, tmp_path / "covered") == 0


def test_vitest_repeated_parameter_titles_keep_original_coverage(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    monkeypatch.delenv(runner.TARGETED_CHECK_DIR, raising=False)
    gate = make_vitest_gates(root, "tooling")
    runs = root / ".git/octopus-check/runs"
    mode = tmp_path / "mode"
    source = root / "web/tests/smoke.test.ts"
    original = f"""
import {{ test }} from 'vitest'
import {{ readFileSync }} from 'node:fs'
const mode = readFileSync({json.dumps(str(mode))}, 'utf8')
test.each(mode === 'missing' ? [1] : [1, 2])('same title', n => {{
  if (n === 2 && mode === 'fail') throw Error('second parameter failed')
}})
"""
    source.write_text(original)
    mode.write_text("fail")
    assert runner.run_checks(root, gate) == 1
    [first] = runs.iterdir()
    assert runner.run_checks(root, gate) == 1
    [latest] = set(runs.iterdir()) - {first}
    mode.write_text("missing")
    source.write_text(original + "// independent input\n")
    for _ in range(5):
        assert runner.run_checks(root, gate) == 0
    assert (latest / "vitest-tooling.json").is_file()
    source.write_text(original)
    assert runner.run_checks(root, gate) == 1
    mode.write_text("pass")
    assert runner.run_checks(root, gate) == 0
    assert (first / "vitest-tooling.json").is_file() and not latest.exists()


def test_vitest_retest_covers_failed_suites_and_empty_modules(vitest_checkout, tmp_path):
    root, _ = vitest_checkout
    gate = make_vitest_gates(root, "tooling")
    mode = tmp_path / "fault"
    tests = root / "web/tests"
    (tests / "smoke.test.ts").unlink()
    read = f"import {{ readFileSync }} from 'node:fs'; const mode = readFileSync({json.dumps(str(mode))}, 'utf8')\n"
    (tests / "init.test.ts").write_text(read + """
import { test } from 'vitest'
if (mode === 'init') throw Error('cannot initialize')
test.skipIf(mode === 'skip-module')('started', () => {})
""")
    (tests / "suite.test.ts").write_text(read + """
import { test, beforeAll, describe } from 'vitest'
test('independent', () => {})
if (mode !== 'missing-suite') describe('outer', () => describe('inner', () => {
  beforeAll(() => { if (mode.startsWith('fail')) throw Error('hook') })
  test('always', () => {})
  if (mode !== 'fail-second') test.skipIf(mode === 'skip-original')('x', () => {})
  if (mode !== 'fail-first' && mode !== 'omit-later') test('y', () => {})
  test.skip('legitimate skip', () => {})
  test.todo('future')
}))
""")

    def check(fault, code):
        mode.write_text(fault)
        output = tmp_path / fault
        assert runner.run_checks(root, gate, output, fresh=True) == code
        return json.loads((output / "results.json").read_text())["gates"][0]

    for failure in ("init", "fail-first", "fail-second"):
        row = check(failure, 1)
        assert not row["evidence_error"] and row["counts"]["failed"] == 0
    for gap in ("missing-suite", "skip-original", "omit-later", "skip-module"):
        row = check(gap, 1)
        assert row["returncode"] == 0 and "previously failing" in row["evidence_error"]
    assert len(check("complete", 0)["retest_passed_files"]) == 2


def test_vitest_release_revokes_only_confirmed_failed_project(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    failure = tmp_path / "fail-tooling"
    test_file = root / "web/tests/smoke.test.ts"
    with test_file.open("a") as stream:
        stream.write(f"""
import {{ existsSync }} from 'node:fs';
test('controlled failure', () => expect(existsSync({json.dumps(str(failure))})).toBe(false));
""")
    git(root, env, "add", "--", "web")

    def check(name, mode, *args, code=0):
        output = tmp_path / name
        result = subprocess.run(
            ["./scripts/check.sh", mode, *args, "--output", str(output)], cwd=root, env=env,
            text=True, capture_output=True, timeout=25,
        )
        assert result.returncode == code, result.stdout + result.stderr
        return json.loads((output / "results.json").read_text())["gates"]

    ledger = root / ".git/octopus-check"
    frontend_ledger = ledger / "vitest-frontend.json"
    tooling_ledger = ledger / "vitest-tooling.json"
    warm_frontend, warm_tooling = check("staged-warm", "--staged-vitest")
    assert [row["executed_files"] for row in (warm_frontend, warm_tooling)] == [1, 1]
    passes = {path: (path.stat().st_ino, path.read_bytes()) for path in (frontend_ledger, tooling_ledger)}

    failure.touch()
    ci_frontend, ci_tooling = check("cold-ci", "--ci", "--gate", "vitest", code=1)
    assert [row["executed_files"] for row in (ci_frontend, ci_tooling)] == [1, 1]
    assert json.loads(Path(ci_tooling["report"]).read_text())["numFailedTests"] == 1
    for path, record in passes.items():
        assert (path.stat().st_ino, path.read_bytes()) == record

    frontend, tooling = check("cold-release", "--release", "--gate", "vitest", code=1)
    assert [row["executed_files"] for row in (frontend, tooling)] == [1, 1]
    assert tooling["inputs"] == warm_tooling["inputs"]
    assert tooling["failed_nodes"][0].endswith("smoke.test.ts::controlled failure")
    receipt = json.loads((Path(tooling["diagnostics"]) / "run.json").read_text())
    [module] = receipt["modules"]
    assert receipt["reason"] == "failed" and module["state"] == "failed"
    assert receipt["selected"] == [{"project": "tooling", "file": str(test_file)}]
    assert_pending_vitest(tooling_ledger, tooling)
    assert frontend_ledger.stat().st_ino != passes[frontend_ledger][0]

    local, failed = check("local", "--gate", "vitest", code=1)
    assert (local["action"], local["executed_files"], local["reused_files"]) == ("reuse", 0, 1)
    assert failed["action"] == "run" and failed["counts"]["failed"] == 1
    [single] = check("tooling-only", "--gate", "vitest-tooling", code=1)
    assert single["id"] == "vitest-tooling" and single["executed_files"] == 1 and not single["reused_files"]
    fresh = check("fresh", "--fresh", "--gate", "vitest", code=1)
    assert [row["executed_files"] for row in fresh] == [1, 1]
    before = tooling_ledger.read_bytes()
    failure.unlink()
    assert [row["executed_files"] for row in check("ci-green", "--ci", "--gate", "vitest")] == [1, 1]
    assert tooling_ledger.read_bytes() == before
    frontend, tooling = check("staged-retest", "--staged-vitest")
    assert (frontend["action"], frontend["executed_files"], frontend["reused_files"]) == ("reuse", 0, 1)
    assert (tooling["action"], tooling["executed_files"], tooling["reused_files"]) == ("run", 1, 0)
    assert tooling["retest_passed_files"] == [str(test_file)]


COMBINED_RELEASE = ("./scripts/check.sh", "--release", "--gate", "pytest", "--gate", "vitest-tooling", "--output")


@pytest.mark.parametrize("project", ["backend", "vitest-tooling"])
@pytest.mark.parametrize("release", [False, True])
def test_revocation_sync_failure_blocks_dispatch(vitest_checkout, tmp_path, monkeypatch, project, release):
    root, env = vitest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "--", "web", "tests")
    gates = [make_backend_gate(root)] if project == "backend" else make_vitest_gates(root, "tooling")
    assert runner.run_checks(root, gates, tmp_path / "seed") == 0
    ledger = root / ".git/octopus-check" / f"{project}.json"
    assert ledger.is_file()
    sync = runner.sync_directory

    def reject_revocation(directory):
        if directory == ledger.parent:
            raise OSError("revocation sync failed")
        sync(directory)

    output = tmp_path / "cold"
    with monkeypatch.context() as failure:
        failure.setattr(runner, "sync_directory", reject_revocation)
        assert runner.run_checks(root, gates, output, cold=release, publish_ledger=release, fresh=not release) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert "revocation sync failed" in row["evidence_error"]
    assert row["returncode"] is None and row["report"] is None
    assert runner.run_checks(root, gates, tmp_path / "retry") == 0
    [retry] = json.loads((tmp_path / "retry/results.json").read_text())["gates"]
    assert retry["executed_files"] == 1


def test_release_waits_for_all_writers_before_sampling_and_can_stop(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    state = tmp_path / "control"
    state.mkdir()
    monkeypatch.setenv("OCTOPUS_TARGETED_CHECK_DIR", str(state))
    locks = root / ".git/octopus-check"
    locks.mkdir()
    gates = [*make_vitest_gates(root, "tooling", "frontend"), make_backend_gate(root)]
    output = tmp_path / "combined"
    flock = fcntl.flock
    waiting = []

    def observe_wait(file, operation):
        try:
            return flock(file, operation)
        except BlockingIOError:
            waiting.append(Path(file.name).name)
            for name in ("backend.lock", "vitest-frontend.lock"):
                with (locks / name).open("a") as earlier, pytest.raises(BlockingIOError):
                    flock(earlier, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (state / "stop").touch()
            raise

    with (locks / "vitest-tooling.lock").open("a") as busy:
        flock(busy, fcntl.LOCK_EX)
        monkeypatch.setattr(fcntl, "flock", observe_wait)
        monkeypatch.setattr(runner, "backend_inputs", lambda *_a, **_kw: pytest.fail("sampled before ownership"))
        assert runner.run_checks(root, gates, output, cold=True, publish_ledger=True) == 143
    assert waiting == ["vitest-tooling.lock"]
    result = json.loads((output / "results.json").read_text())
    assert result["state"] == "interrupted" and all(row["returncode"] is None for row in result["gates"])
    for name in ("backend.lock", "vitest-frontend.lock"):
        with (locks / name).open("a") as released:
            flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)


def combined_release(root, env, output, *, returncode=0):
    result = subprocess.run([*COMBINED_RELEASE, str(output)], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == returncode, result.stdout + result.stderr
    return json.loads((output / "results.json").read_text())


def staged_tooling_row(root, env, output):
    staged = subprocess.run(["./scripts/check.sh", "--staged-vitest", "--output", str(output)],
                            cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    return next(row for row in json.loads((output / "results.json").read_text())["gates"]
                if row["id"] == "vitest-tooling")


@pytest.fixture
def cold_release_failures(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    pytest_fail, vitest_fail = (tmp_path / name for name in ("pytest-fail", "vitest-fail"))
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_gate(): assert not Path({str(pytest_fail)!r}).exists()\n"
    )
    smoke = root / "web/tests/smoke.test.ts"
    with smoke.open("a") as stream:
        stream.write(f"""
import {{ existsSync }} from 'node:fs';
test('controlled failure', () => expect(existsSync({json.dumps(str(vitest_fail))})).toBe(false));
""")
    git(root, env, "add", "--", "tests", "web")
    return root, env, pytest_fail, vitest_fail


@pytest.mark.parametrize("phase", ["before", "after", "between", "backend-failed", "vitest-failed"])
def test_targeted_stop_orders_combined_cold_release_settlement(cold_release_failures, tmp_path, phase):
    root, env, pytest_fail, vitest_fail = cold_release_failures
    shutil.copy2(PROJECT / "scripts/targeted_check.py", root / "scripts/targeted_check.py")
    output, state, paused, resume = (tmp_path / name for name in ("release", "run", "paused", "resume"))
    summary = output / "results.json"
    preload = tmp_path / "preload"
    preload.mkdir()
    # Stop outside the lock during preparation. At each actual replacement,
    # an independent lock descriptor must see the stop coordinator excluded.
    (preload / "sitecustomize.py").write_text(f"""
import fcntl, json, os, sys, time
from pathlib import Path
if "scripts.check_runner" in sys.orig_argv and {str(output)!r} in sys.orig_argv:
    summary = Path({str(summary)!r})
    phase = {phase!r}
    sync, replace = os.fsync, os.replace
    def observe_sync(fd):
        sync(fd)
        path = Path(f"/proc/self/fd/{{fd}}").resolve()
        if not path.name.startswith(".results-"):
            return
        if path.parent == summary.parent:
            pause = phase == "before" and json.loads(path.read_bytes()).get("state") == "complete"
        else:
            pause = (phase == "between" and path.parent.name == "octopus-check"
                     and (path.parent / "backend.json").is_file())
        if pause:
            wait()
    def wait():
        Path({str(paused)!r}).touch()
        while not Path({str(resume)!r}).exists():
            time.sleep(0.02)
    def observe_replace(source, destination):
        terminal = destination == summary and json.loads(Path(source).read_bytes()).get("state") == "complete"
        if terminal or Path(destination).name in ("backend.json", "vitest-tooling.json"):
            with Path({str(state / "dispatch.lock")!r}).open("a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise AssertionError("replacement outside dispatch lock")
        replace(source, destination)
    def after_sync(fd):
        observe_sync(fd)
        if (phase in ("after", "backend-failed", "vitest-failed")
                and Path(f"/proc/self/fd/{{fd}}").resolve() == summary.parent
                and json.loads(summary.read_bytes())["state"] == "complete"):
            wait()
    os.replace, os.fsync = observe_replace, after_sync
""")
    env["PYTHONPATH"] = os.pathsep.join(map(str, (preload, root)))
    if phase == "backend-failed":
        pytest_fail.touch()
    if phase == "vitest-failed":
        vitest_fail.touch()
    cli = [sys.executable, "-m", "scripts.targeted_check"]
    process = subprocess.Popen([*cli, "run", str(state), "--", *COMBINED_RELEASE, str(output)], cwd=root, env=env)
    try:
        deadline = time.monotonic() + 25
        while not paused.exists():
            assert process.poll() is None and time.monotonic() < deadline, "did not reach settlement"
            time.sleep(0.02)
        before_stop = json.loads(summary.read_text())
        for name in ("backend", "vitest-tooling"):
            with (root / f".git/octopus-check/{name}.lock").open("a") as lock, pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Observe the stop file independently of the coordinator's TERM.
        process.send_signal(signal.SIGSTOP)
        stopped = os.waitid(os.P_PID, process.pid, os.WSTOPPED | os.WEXITED | os.WNOWAIT)
        assert stopped is not None and stopped.si_code == os.CLD_STOPPED
        subprocess.run([*cli, "stop", str(state)], cwd=root, env=env, check=True, timeout=5)
        resume.touch()
        pid = json.loads((state / "launch.json").read_text())["runner_pid"]
        deadline = time.monotonic() + 10
        while Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] != "Z":
            assert time.monotonic() < deadline, "inner runner did not exit after stop"
            time.sleep(0.02)
        receipt = json.loads(summary.read_text())
        if phase == "before":
            assert before_stop["state"] == "incomplete" and receipt["state"] == "interrupted"
        else:
            assert receipt == before_stop and receipt["state"] == "complete"
            assert receipt["exit_code"] == int(phase.endswith("failed"))
        gates = {row["id"]: row for row in receipt["gates"]}
        assert gates["pytest"]["returncode"] == int(phase == "backend-failed")
        assert gates["vitest-tooling"]["returncode"] == int(phase == "vitest-failed")
        ledger = root / ".git/octopus-check"
        backend = ledger / "backend.json"
        assert (backend.exists() and bool(json.loads(backend.read_text())["passed"])) == (phase == "between")
        if phase == "backend-failed":
            assert active_failures(json.loads(backend.read_text()))["tests/test_gate.py"]["report"] == gates["pytest"]["report"]
        if phase == "vitest-failed":
            assert_pending_vitest(ledger / "vitest-tooling.json", gates["vitest-tooling"])
        else:
            assert not (ledger / "vitest-tooling.json").exists()
        assert not (state / "retirement.json").exists()
        process.send_signal(signal.SIGCONT)
        assert process.wait(timeout=15) == 128 + signal.SIGTERM
        retirement = json.loads((state / "retirement.json").read_text())
        assert retirement["stop_requested"] and retirement["returncode"] == 143
    finally:
        resume.touch()
        if process.poll() is None:
            process.send_signal(signal.SIGCONT)
            subprocess.run([*cli, "stop", str(state)], cwd=root, env=env, timeout=5)
            process.wait(timeout=15)


@pytest.mark.parametrize("fault", ["source-drift", "vitest-report"])
def test_combined_cold_release_uses_run_and_gate_evidence(vitest_checkout, tmp_path, fault):
    root, env = vitest_checkout
    fail, omit_report = (tmp_path / name for name in ("fail-pytest", "omit-vitest"))
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_gate(): assert not Path({str(fail)!r}).exists()\n"
    )
    shared = root / "tests/shared.json"
    shared.write_text("1\n")
    with (root / "web/vite.config.ts").open("a") as stream:
        stream.write(f"""
import {{ existsSync, unlinkSync }} from 'node:fs';
import {{ join }} from 'node:path';
const writeReceipt = reporter.onTestRunEnd.bind(reporter);
reporter.onTestRunEnd = async (...args) => {{
  await writeReceipt(...args);
  if (existsSync({json.dumps(str(omit_report))})) {{
    unlinkSync(join(process.env.OCTOPUS_VITEST_EVIDENCE_DIR, 'run.json'));
  }}
}};
""")
    git(root, env, "add", "--", "tests", "web")
    evidence = tmp_path / "release"
    summary = evidence / "results.json"
    preload = tmp_path / "preload"
    preload.mkdir()
    if fault == "source-drift":
        # Change only a backend input during the last run-level environment
        # probe. The subsequent full source sample must see the change.
        (preload / "sitecustomize.py").write_text(f"""
import json, sys
from pathlib import Path
if "scripts.check_runner" in sys.orig_argv and {str(evidence)!r} in sys.orig_argv:
    from scripts import python_environment
    inspect = python_environment.inspect_environment

    def edit_before_final_source_sample(*args, **kwargs):
        result = inspect(*args, **kwargs)
        receipt = json.loads(Path({str(summary)!r}).read_text())
        if receipt["state"] == "incomplete" and all(row["status"] in ("passed", "failed") for row in receipt["gates"]):
            Path({str(shared)!r}).write_text("2\\n")
        return result

    python_environment.inspect_environment = edit_before_final_source_sample
""")
        env["PYTHONPATH"] = os.pathsep.join(map(str, (preload, root)))

    combined_release(root, env, tmp_path / "seed")
    ledger = root / ".git/octopus-check"
    backend, tooling = (ledger / name for name in ("backend.json", "vitest-tooling.json"))
    assert json.loads(backend.read_text())["passed"] and tooling.is_file()

    fail.touch()
    if fault == "vitest-report":
        omit_report.touch()
    receipt = combined_release(root, env, evidence, returncode=1)
    assert receipt["state"] == "complete" and not receipt["success"]
    gates = {row["id"]: row for row in receipt["gates"]}
    pytest_row, vitest_row = gates["pytest"], gates["vitest-tooling"]
    assert pytest_row["failed_files"] == ["tests/test_gate.py"]
    assert ET.parse(pytest_row["report"]).find(".//testcase/failure") is not None
    assert json.loads(Path(vitest_row["report"]).read_text())["numPassedTests"] == 1
    run_end = Path(vitest_row["diagnostics"]) / "run.json"
    assert not tooling.exists() and not json.loads(backend.read_text())["passed"]
    assert active_failures(json.loads(backend.read_text()))["tests/test_gate.py"]["report"] == pytest_row["report"]
    if fault == "source-drift":
        assert shared.read_text() == "2\n"
        assert receipt["inputs_changed"] and receipt["changed_paths"] == ["tests/shared.json"]
        assert "tests/shared.json" in receipt["evidence_errors"][0]
        assert json.loads(run_end.read_text())["reason"] == "passed"
        shared.write_text("1\n")
    else:
        assert receipt["inputs_changed"] is False and receipt["evidence_errors"] == []
        assert vitest_row["status"] == "failed" and "run.json" in vitest_row["reason"]
        assert not run_end.exists()
        assert not json.loads(backend.read_text())["passed"]
        omit_report.unlink()

    fail.unlink()
    staged, row = backend_check(root, env, tmp_path / "staged-pytest", staged=True)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert (row["executed_files"], row["reused_files"]) == (1, 0)
    tooling_row = staged_tooling_row(root, env, tmp_path / "staged-vitest")
    assert (tooling_row["executed_files"], tooling_row["reused_files"]) == (1, 0)


@pytest.mark.parametrize("later_mode", ["release", "local", "staged", "fresh"])
def test_combined_release_serializes_before_selection(cold_release_failures, tmp_path, later_mode):
    root, env, pytest_fail, vitest_fail = cold_release_failures
    older_out, paused, resume = (tmp_path / name for name in ("older", "paused", "resume"))
    older_summary = older_out / "results.json"
    preload = tmp_path / "preload"
    preload.mkdir()
    later_out, waiting = tmp_path / "later", tmp_path / "waiting"
    # Stop the first writer after both native runs and observe actual lock
    # contention from the second entry point before allowing settlement.
    (preload / "sitecustomize.py").write_text(f"""
import json, sys, time
from pathlib import Path
if "scripts.check_runner" in sys.orig_argv and {str(older_out)!r} in sys.orig_argv:
    from scripts import python_environment
    inspect = python_environment.inspect_environment

    def pause_after_native_passes(*args, **kwargs):
        result = inspect(*args, **kwargs)
        receipt = json.loads(Path({str(older_summary)!r}).read_text())
        if receipt["state"] == "incomplete" and all(row["status"] == "passed" for row in receipt["gates"]):
            Path({str(paused)!r}).touch()
            while not Path({str(resume)!r}).exists():
                time.sleep(0.02)
        return result

    python_environment.inspect_environment = pause_after_native_passes
if "scripts.check_runner" in sys.orig_argv and {str(later_out)!r} in sys.orig_argv:
    import fcntl
    flock = fcntl.flock
    def observe_lock(file, operation):
        try:
            return flock(file, operation)
        except BlockingIOError:
            if Path(file.name).name == "backend.lock":
                Path({str(waiting)!r}).touch()
            raise
    fcntl.flock = observe_lock
""")
    env["PYTHONPATH"] = os.pathsep.join(map(str, (preload, root)))
    ledger = root / ".git/octopus-check"
    backend, tooling = (ledger / name for name in ("backend.json", "vitest-tooling.json"))

    waiter = None
    older = subprocess.Popen([*COMBINED_RELEASE, str(older_out)], cwd=root, env=env)
    try:
        deadline = time.monotonic() + 25
        while not paused.exists():
            assert older.poll() is None and time.monotonic() < deadline, "did not reach final input observation"
            time.sleep(0.02)
        passed = {row["id"]: row for row in json.loads(older_summary.read_text())["gates"]}
        pytest_pass, vitest_pass = passed["pytest"], passed["vitest-tooling"]
        junit_pass = Path(pytest_pass["report"])
        vitest_json_pass = Path(vitest_pass["report"])
        earlier_reports = {path: path.read_bytes() for path in (junit_pass, vitest_json_pass)}
        assert ET.parse(junit_pass).find(".//failure") is None
        assert json.loads(vitest_json_pass.read_text())["numPassedTests"] == 2

        pytest_fail.touch()
        vitest_fail.touch()
        command = list(COMBINED_RELEASE)
        if later_mode == "local":
            command.remove("--release")
        elif later_mode == "fresh":
            command[1] = "--fresh"
        elif later_mode == "staged":
            command = ["./scripts/check.sh", "--staged-backend", "--output"]
        waiter = subprocess.Popen([*command, str(later_out)], cwd=root, env=env)
        deadline = time.monotonic() + 10
        while not waiting.exists():
            assert waiter.poll() is None and time.monotonic() < deadline, "second writer did not wait"
            time.sleep(0.02)
        pending = json.loads((later_out / "results.json").read_text())
        assert pending["state"] == "incomplete" and all(row["returncode"] is None for row in pending["gates"])
        resume.touch()
        assert older.wait(timeout=30) == 0
        assert waiter.wait(timeout=30) == int(later_mode in ("release", "fresh"))
        earlier = json.loads(older_summary.read_text())
        later = json.loads((later_out / "results.json").read_text())
        assert earlier["success"] and not later["inputs_changed"]
        for path, contents in earlier_reports.items():
            assert path.read_bytes() == contents
        if later_mode in ("local", "staged"):
            assert len(later["gates"]) == (1 if later_mode == "staged" else 2)
            assert all(row["action"] == "reuse" and row["executed_files"] == 0 for row in later["gates"])
            return
        failed = {row["id"]: row for row in later["gates"]}
        pytest_failed, vitest_failed = failed["pytest"], failed["vitest-tooling"]
        assert all(row["action"] == "run" and row["executed_files"] > 0 for row in later["gates"])
        junit_fail = Path(pytest_failed["report"])
        vitest_json_fail = Path(vitest_failed["report"])
        assert ET.parse(junit_fail).find(".//testcase/failure") is not None
        assert json.loads(vitest_json_fail.read_text())["numFailedTests"] == 1
        assert not json.loads(backend.read_text())["passed"]
        assert_pending_vitest(tooling, vitest_failed)
        for key in ("head", "inputs_sha256", "env_sha256"):
            assert earlier[key] == later[key]
        assert vitest_pass["inputs"] == vitest_failed["inputs"]
    finally:
        resume.touch()
        if older.poll() is None:
            older.wait(timeout=30)
        if waiter is not None and waiter.poll() is None:
            waiter.wait(timeout=30)

    pytest_fail.unlink()
    vitest_fail.unlink()
    staged, row = backend_check(root, env, tmp_path / "staged-pytest", staged=True)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert (row["executed_files"], row["reused_files"]) == (1, 0)
    tooling_row = staged_tooling_row(root, env, tmp_path / "staged-vitest")
    assert (tooling_row["executed_files"], tooling_row["reused_files"]) == (1, 0)


def test_vitest_release_requires_complete_agreeing_failure_evidence(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    env["NODE_ENV"] = "verify-close"
    web = root / "web"
    mode = tmp_path / "tooling-mode"
    marker = json.dumps(str(mode))
    tests = web / "tests"
    suite = tests / "suite.test.ts"
    suite.write_text(f"""
import {{ existsSync, readFileSync }} from 'node:fs';
import {{ aroundAll, beforeAll, describe, test }} from 'vitest';
const fault = existsSync({marker}) ? readFileSync({marker}, 'utf8') : '';
let markStarted;
const started = new Promise(resolve => {{ markStarted = resolve; }});
aroundAll(async runSuite => {{
  if (fault !== 'pending') {{
    await runSuite();
    return;
  }}
  void runSuite();
  await started;
  throw new Error('suite hook failed with a running case');
}});
describe('suite failure', () => {{
  beforeAll(() => {{
    if (fault && fault !== 'close' && fault !== 'pending') throw new Error('suite init failed');
  }});
  test('suite case', async () => {{
    if (fault === 'pending') {{
      markStarted();
      await new Promise(() => {{}});
    }}
  }});
}});
""")
    (tests / "close.ts").write_text(f"""
import {{ existsSync, readFileSync }} from 'node:fs';
export default function setup() {{
  return () => {{
    if (existsSync({marker}) && readFileSync({marker}, 'utf8') === 'close') throw new Error('close fixture failure');
  }};
}}
""")
    with (web / "vite.config.ts").open("a") as stream:
        stream.write(f"""
import {{ existsSync, readFileSync, unlinkSync, writeFileSync }} from 'node:fs';
import {{ join }} from 'node:path';
const writeReceipt = reporter.onTestRunEnd.bind(reporter);
reporter.onTestRunEnd = async (...args) => {{
  await writeReceipt(...args);
  if (args[2] !== 'failed' || !existsSync({marker})) return;
  const fault = readFileSync({marker}, 'utf8');
  const path = join(process.env.OCTOPUS_VITEST_EVIDENCE_DIR, 'run.json');
  if (fault === 'missing') {{
    unlinkSync(path);
  }} else if (fault === 'queued' || fault === 'disagreement') {{
    const report = JSON.parse(readFileSync(path, 'utf8'));
    report.modules.find(module => module.file.endsWith('/smoke.test.ts')).state =
      fault === 'queued' ? 'queued' : 'failed';
    writeFileSync(path, JSON.stringify(report));
  }}
}};
""")
    git(root, env, "add", "--", "web")

    def check(name, *args, code=0):
        output = tmp_path / name
        result = subprocess.run(
            ["./scripts/check.sh", *args, "--output", str(output)], cwd=root, env=env,
            text=True, capture_output=True, timeout=25,
        )
        assert result.returncode == code, result.stdout + result.stderr
        return next(row for row in json.loads((output / "results.json").read_text())["gates"]
                    if row["id"] == "vitest-tooling")

    count = 2
    ledger = root / ".git/octopus-check/vitest-tooling.json"
    warm = check("staged-warm", "--staged-vitest")
    assert warm["status"] == "passed" and warm["executed_files"] == count
    assert ledger.is_file()

    for fault in ("close", "queued", "disagreement", "missing"):
        mode.write_text(fault)
        row = check(fault, "--release", "--gate", "vitest-tooling", code=1)
        assert row["status"] == "failed" and row["inputs"] == warm["inputs"]
        assert not ledger.exists()
        if fault == "close":
            receipt = json.loads((Path(row["diagnostics"]) / "run.json").read_text())
            assert receipt["reason"] == "passed"
            assert "close fixture failure" in Path(row["log"]).read_text()
        else:
            assert "Native report unavailable" in row["reason"]

    mode.write_text("pending")
    row = check("pending", "--release", "--gate", "vitest-tooling", code=1)
    assert row["status"] == "failed" and row["inputs"] == warm["inputs"]
    native = json.loads(Path(row["report"]).read_text())
    [entry] = [item for item in native["testResults"] if item["name"] == str(suite)]
    assert entry["status"] == "failed" and entry["assertionResults"][0]["status"] == "pending"
    receipt = json.loads((Path(row["diagnostics"]) / "run.json").read_text())
    [module] = [item for item in receipt["modules"] if item["state"] == "failed"]
    assert module["errors"][0]["message"] == "suite hook failed with a running case"
    assert not ledger.exists()
    assert "Native report unavailable" in row["reason"]

    mode.unlink()
    retry = check("staged-retry", "--staged-vitest")
    assert (retry["action"], retry["executed_files"], retry["reused_files"]) == ("run", count, 0)

    mode.write_text("suite")
    row = check("suite", "--release", "--gate", "vitest-tooling", code=1)
    assert row["counts"]["failed"] == 0 and row["failed_nodes"] == []
    native = json.loads(Path(row["report"]).read_text())
    [entry] = [item for item in native["testResults"] if item["name"] == str(suite)]
    assert entry["assertionResults"][0]["status"] == "skipped"
    receipt = json.loads((Path(row["diagnostics"]) / "run.json").read_text())
    [module] = [item for item in receipt["modules"] if item["state"] == "failed"]
    assert module["suites"][0]["errors"][0]["message"] == "suite init failed"
    assert_pending_vitest(ledger, row)


def test_release_requires_every_selected_projects_initial_inputs(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")

    def fail_tooling_probe(path):
        raise OSError("private-installation-marker")

    monkeypatch.setattr(vitest_project, "frontend_installation_metadata", fail_tooling_probe)
    gates = [make_backend_gate(root), *make_vitest_gates(root, "tooling")]
    output = tmp_path / "partial-release"
    assert runner.run_checks(root, gates, output, cold=True, publish_ledger=True) == 1
    report = json.loads((output / "results.json").read_text())
    backend, tooling = report["gates"]
    assert backend["status"] == "passed" and "Cannot inspect Vitest environment" in tooling["reason"]
    assert "private-installation-marker" not in json.dumps(report) and tooling["returncode"] is None
    assert report["inputs_changed"] is None
    assert not (root / ".git/octopus-check/backend.json").exists()


@pytest.mark.parametrize("when", ["validation", "verified"])
def test_formal_interrupt_respects_native_validation(pytest_checkout, tmp_path, monkeypatch, when):
    root, _ = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    output = tmp_path / "formal"
    read = Path.read_bytes

    def during_validation(path):
        if path == output / "pytest.xml":
            signal.raise_signal(signal.SIGTERM)
        return read(path)

    def after_validation(report):
        if report["state"] == "incomplete" and report["gates"][0]["status"] == "passed":
            signal.raise_signal(signal.SIGTERM)

    if when == "validation":
        monkeypatch.setattr(Path, "read_bytes", during_validation)
    else:
        observe_results(monkeypatch, output, after_validation)
    assert runner.run_checks(root, [make_backend_gate(root)], output) == 128 + signal.SIGTERM
    report = json.loads((output / "results.json").read_text())
    [row] = report["gates"]
    assert report["state"] == "interrupted" and report["inputs_changed"] is None
    assert row["returncode"] == 0 and Path(row["report"]).is_file()
    assert row["status"] == ("interrupted" if when == "validation" else "passed")
    assert (row["counts"] is None) == (when == "validation")
    assert not (root / ".git/octopus-check/backend.json").exists()


@pytest.mark.parametrize("entry", ["local", "release", "release-vitest"])
def test_missing_report_at_ledger_commit_prevents_reuse(vitest_checkout, tmp_path, monkeypatch, entry):
    root, _ = vitest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    vitest = entry == "release-vitest"
    gates = make_vitest_gates(root, "tooling") if vitest else [make_backend_gate(root)]
    output = tmp_path / "lost"
    native = output / ("vitest-tooling.json" if vitest else "pytest.xml")
    owner, name = (vitest_project, "project_environment") if vitest else (runner, "formal_inputs")
    probe = getattr(owner, name)

    def remove_during_last_check(*args):
        result = probe(*args)
        report = json.loads((output / "results.json").read_text())
        if native.exists() and report["gates"][0]["returncode"] == 0:
            assert report["state"] == "incomplete"
            native.unlink()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, remove_during_last_check)
        release = entry != "local"
        code = runner.run_checks(root, gates, output, cold=release, publish_ledger=release)
    assert not native.exists()
    retry = tmp_path / "retry"
    assert runner.run_checks(root, gates, retry) == 0
    assert json.loads((retry / "results.json").read_text())["gates"][0]["action"] == "run"
    report = json.loads((output / "results.json").read_text())
    [row] = report["gates"]
    assert code == report["exit_code"] == 1 and not report["success"]
    assert report["inputs_changed"] is False and row["status"] == "failed"
    assert row["report"] is None and native.name in row["evidence_error"]


@pytest.mark.parametrize("kind", ["backend", "vitest-tooling"])
@pytest.mark.parametrize("broken_filter", [False, True])
def test_staged_receipt_rechecks_links_after_final_filter(vitest_checkout, tmp_path, monkeypatch, kind, broken_filter):
    root, env = vitest_checkout
    output = tmp_path / "staged"
    native = output / ("pytest.xml" if kind == "backend" else "vitest-tooling.json")
    fixture = "tests/fixture.txt" if kind == "backend" else "web/tests/fixture.ts"
    (root / fixture).write_text("// original\n")
    (root / ".gitattributes").write_text(f"{fixture} filter=fixture\n")
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    script = tmp_path / "filter.py"
    script.write_text(f"""
import sys
from pathlib import Path
data = sys.stdin.buffer.read()
report = Path({str(native)!r})
if report.exists():
    report.unlink()
    if {broken_filter!r}:
        sys.exit(1)
sys.stdout.buffer.write(data)
""")
    git(root, env, "config", "filter.fixture.smudge", shlex.join([sys.executable, str(script)]))
    git(root, env, "config", "filter.fixture.required", "true")
    git(root, env, "config", "filter.fixture.clean", "cat")
    git(root, env, "add", "--", ".gitattributes", "tests", "web")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gates = [make_backend_gate(root)] if kind == "backend" else make_vitest_gates(root, "tooling")
    reports = []
    observe_results(monkeypatch, output, reports.append)
    code = runner.run_checks(root, gates, output, staged=True)
    assert not native.exists() and any(r["gates"][0]["status"] == "passed" for r in reports)
    assert code == 1 and not any(r["success"] for r in reports)
    assert reports[-1]["inputs_changed"] is (None if broken_filter else False)
    [row] = reports[-1]["gates"]
    assert row["status"] == "failed" and row["report"] is None and row["evidence_error"]
    assert not (root / f".git/octopus-check/{kind}.json").exists()


@pytest.mark.parametrize("missing", ["pytest.xml", "pytest-execution-timing.jsonl"])
def test_staged_backend_checks_evidence_after_receipt_before_caching(pytest_checkout, tmp_path, monkeypatch, missing):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "--", "tests")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    output = tmp_path / "staged"

    def remove_after_receipt(report):
        if report["state"] == "complete":
            (output / missing).unlink(missing_ok=True)

    observe_results(monkeypatch, output, remove_after_receipt)
    code = runner.run_checks(root, [make_backend_gate(root)], output, staged=True)
    report = json.loads((output / "results.json").read_text())
    [row] = report["gates"]
    assert not (root / ".git/octopus-check/backend.json").exists()
    assert report["inputs_changed"] is False and row["returncode"] == 0
    assert code == 0 and report["success"] and missing in row["cache_warning"]
    assert row["status"] == "passed" and row["report"] == str(output / "pytest.xml")


@pytest.mark.parametrize(("kind", "missing"), [
    ("backend", "pytest-execution.json"),
    ("vitest-tooling", "vitest-tooling.json"),
    ("vitest-tooling", "vitest-tooling-diagnostics/run.json"),
])
def test_staged_missing_evidence_cannot_publish_a_pass(vitest_checkout, tmp_path, monkeypatch, kind, missing):
    root, env = vitest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "--", "tests", "web")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gates = [make_backend_gate(root)] if kind == "backend" else make_vitest_gates(root, "tooling")
    output = tmp_path / "staged"

    def remove_after_pass(report):
        if report["state"] == "incomplete" and report["gates"][0]["status"] == "passed":
            (output / missing).unlink()

    observe_results(monkeypatch, output, remove_after_pass)
    assert runner.run_checks(root, gates, output, staged=True) == 1
    report = json.loads((output / "results.json").read_text())
    [row] = report["gates"]
    assert report["inputs_changed"] is False and not report["success"]
    assert row["returncode"] == 0 and row["status"] == "failed" and missing in row["evidence_error"]
    assert not (root / f".git/octopus-check/{kind}.json").exists()


def test_mixed_progress_is_unknown_until_final_verification(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gates = [make_backend_gate(root), *make_vitest_gates(root, "frontend")]
    source = root / "web/src/smoke.test.ts"
    original = source.read_bytes()
    output = tmp_path / "interrupted"
    reports = []

    def stop_before_final(report):
        reports.append(report)
        if report["state"] == "incomplete" and report["gates"][1]["status"] == "passed":
            source.write_bytes(original + b"// late edit\n")
            signal.raise_signal(signal.SIGTERM)

    observe_results(monkeypatch, output, stop_before_final)
    assert runner.run_checks(root, gates, output) == 128 + signal.SIGTERM
    assert reports[-1]["state"] == "interrupted" and not reports[-1]["success"]
    settled = [report["gates"][0] for report in reports if report["gates"][0].get("settled")]
    assert len(settled) >= 2 and all(row == settled[0] for row in settled)
    assert settled[0]["inputs_changed"] is False and settled[0]["inputs"]["inputs_sha256"]
    assert source.read_bytes() != original
    assert all(report["inputs_changed"] is None for report in reports)
    source.write_bytes(original)
    for name, expected in (("restore", ["reuse", "run"]), ("warm", ["reuse", "reuse"])):
        followup = tmp_path / name
        assert runner.run_checks(root, gates, followup) == 0
        report = json.loads((followup / "results.json").read_text())
        assert report["inputs_changed"] is False
        assert [row["action"] for row in report["gates"]] == expected
        for row in report["gates"]:
            if row["action"] == "reuse":
                assert row["report"] is row["execution_context"] is row["failure_log"] is None
                assert row["executed_files"] == 0 and row["reused_files"] > 0
    assert json.loads((output / "results.json").read_text()) == reports[-1]


def test_staged_vitest_existing_conflict_is_not_execution_drift(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    oid = subprocess.check_output(["git", "rev-parse", "HEAD:web/package.json"], cwd=root, env=env, text=True).strip()
    subprocess.run(["git", "update-index", "--index-info"], cwd=root, env=env, check=True, text=True,
                   input=f"0 {'0' * len(oid)}\tweb/package.json\n100644 {oid} 2\tweb/package.json\n")
    output = tmp_path / "conflict"
    assert runner.run_checks(root, make_vitest_gates(root), output, staged=True) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["inputs_changed"] is None
    assert all("Unmerged index paths" in row["reason"] for row in report["gates"])


@pytest.mark.parametrize("mode", ["staged", "local", "release", "staged-baseline"])
def test_backend_reports_drift_before_another_probe_fails(vitest_checkout, tmp_path, monkeypatch, mode):
    root, env = vitest_checkout
    source = root / "tests/test_gate.py"
    source.write_text("def test_ok(): pass\n")
    git(root, env, "add", "--", "tests", "web")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setenv("TZ", "UTC")
    output = tmp_path / mode

    def fail_environment(base):
        raise OSError("fixture installation unavailable")

    def change_after_pass(report):
        if report["state"] != "incomplete" or report["gates"][0]["status"] != "passed":
            return
        if mode == "staged":
            source.write_text("def test_new(): pass\n")
            git(root, env, "add", "--", "tests")
            monkeypatch.setattr(backend_environment_inputs, "backend_node_tools", fail_environment)
        else:
            if mode != "staged-baseline":
                monkeypatch.setenv("TZ", "Asia/Taipei")
            (root / "scripts/test-case-imports-baseline.json").write_text("{}")

    observe_results(monkeypatch, output, change_after_pass)
    release = mode == "release"
    assert runner.run_checks(root, [make_backend_gate(root)], output, staged=mode.startswith("staged"),
                             cold=release, publish_ledger=release) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["inputs_changed"] is True
    if mode == "staged":
        assert report["changed_paths"] == ["tests/test_gate.py"]
        assert "fixture installation unavailable" in report["gates"][0]["reason"]
    else:
        assert report["changed_paths"] == ["scripts/test-case-imports-baseline.json"]
        assert ("Verification environment changed during execution" in report["evidence_errors"]) == (mode != "staged-baseline")
        error = report["evidence_errors"][-1] if release else report["gates"][0]["reason"]
        assert "Invalid test-case import baseline" in error
    assert not (root / ".git/octopus-check/backend.json").exists()


@pytest.mark.parametrize("kind", ["backend", "vitest"])
def test_staged_gate_ignores_unrelated_clean_filter(vitest_checkout, tmp_path, kind):
    root, env = vitest_checkout
    git(root, env, "add", "--", "tests", "web")
    commit_fixture(root, env)
    if kind == "backend":
        source, unrelated = "tests/test_gate.py", "web/src/smoke.test.ts"
        (root / source).write_text("def test_green(): pass\n")
    else:
        source, unrelated = "web/src/smoke.test.ts", "web/tests/smoke.test.ts"
        (root / source).write_text((root / source).read_text() + "// frontend edit\n")
    git(root, env, "add", "--", source)
    marker = tmp_path / "unrelated-filter"
    git(root, env, "config", "filter.broken.clean", f"touch {shlex.quote(str(marker))} && exit 1")
    git(root, env, "config", "filter.broken.required", "true")
    (root / ".git/info/attributes").write_text(f"{unrelated} filter=broken\n")
    (root / unrelated).write_text("// trigger clean\n")
    out = tmp_path / "selected"
    result = subprocess.run(["./scripts/check.sh", f"--staged-{kind}", "--output", str(out)],
                            cwd=root, env=env, text=True, capture_output=True, timeout=30)
    assert not marker.exists(), result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((out / "results.json").read_text())
    assert report["inputs_changed"] is False
    assert [row["action"] for row in report["gates"]] == (["run"] if kind == "backend" else ["run", "skip"])


@pytest.mark.parametrize("kind", ["backend", "vitest", "backend-link", "vitest-link"])
def test_staged_index_change_survives_failed_worktree_filter(vitest_checkout, tmp_path, monkeypatch, kind):
    root, env = vitest_checkout
    backend = kind.startswith("backend")
    source = "tests/test_gate.py" if backend else "web/src/smoke.test.ts"
    if kind.endswith("-link"):
        source = "docs/external.md"
        (root / "docs").mkdir()
        (root / source).write_text("linked fixture\n")
        link = root / ("tests/fixture.txt" if backend else "web/src/fixture.txt")
        link.symlink_to(os.path.relpath(root / source, link.parent))
        git(root, env, "add", "--", source)
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "--", "tests", "web")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    output = tmp_path / "filter"
    gates = [make_backend_gate(root)] if backend else make_vitest_gates(root, "frontend")
    marker = tmp_path / "filter-ran"
    git(root, env, "config", "filter.broken.clean", f"touch {shlex.quote(str(marker))} && exit 1")
    git(root, env, "config", "filter.broken.required", "true")

    def change_index_and_break_filter(report):
        if report["state"] != "incomplete" or report["gates"][0]["status"] != "passed":
            return
        (root / "web/package.json").write_text("{}")
        git(root, env, "add", "--", "web/package.json")
        (root / ".git/info/attributes").write_text(f"{source} filter=broken\n")
        (root / source).write_text("// activate filter\n")

    observe_results(monkeypatch, output, change_index_and_break_filter)
    assert runner.run_checks(root, gates, output, staged=True) == 1
    report = json.loads((output / "results.json").read_text())
    assert marker.exists() and "diff" in report["gates"][0]["reason"]
    assert report["inputs_changed"] is True and report["changed_paths"] == ["web/package.json"]
    assert not list((root / ".git/octopus-check").glob("*.json"))


def test_vitest_environment_drift_survives_a_later_source_error(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    output = tmp_path / "drift"
    monkeypatch.setenv("TZ", "UTC")

    def break_source_probe(report):
        if report["state"] == "incomplete" and report["gates"][0]["status"] == "passed":
            monkeypatch.setenv("TZ", "Asia/Taipei")
            (root / ".git").rename(root / "unavailable")

    observe_results(monkeypatch, output, break_source_probe)
    assert runner.run_checks(root, make_vitest_gates(root, "frontend"), output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["inputs_changed"] is True
    assert "Verification environment changed during execution" in report["evidence_errors"]
    assert report["gates"][0]["environment_drift"] == {"dimensions": ["variables"], "keys": ["TZ"]}
    assert "HEAD" in report["gates"][0]["reason"]


@pytest.mark.parametrize("projects", [("tooling",), ("frontend", "tooling")])
def test_vitest_unconfirmed_inputs_stay_unknown(vitest_checkout, tmp_path, monkeypatch, capfd, projects):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web")
    output = tmp_path / "probe-error"
    reports = []
    original_stat = Path.stat

    def fail_final_probe(path, **kwargs):
        if path == root / ".venv/bin/python" and reports and reports[-1]["gates"][-1]["status"] == "passed":
            raise OSError("private-probe-marker")
        return original_stat(path, **kwargs)

    observe_results(monkeypatch, output, reports.append)
    monkeypatch.setattr(Path, "stat", fail_final_probe)
    assert runner.run_checks(root, make_vitest_gates(root, *projects), output, staged=len(projects) > 1) == 1
    assert "Vitest environment" in reports[-1]["gates"][-1]["reason"]
    out, err = capfd.readouterr()
    assert "private-probe-marker" not in out + err + json.dumps(reports)
    assert all(report["inputs_changed"] is None for report in reports)
    assert not list((root / ".git/octopus-check").glob("vitest-*.json"))


@pytest.mark.parametrize("when", ["initial", "second"])
def test_staged_cancellation_preserves_observed_gates(vitest_checkout, tmp_path, monkeypatch, when):
    root, env = vitest_checkout
    (root / "web/src/smoke.test.ts").write_text("import { test } from 'vitest'; test('fail', () => {throw Error()})")
    git(root, env, "add", "--", "web")
    output = tmp_path / "cancelled"

    def cancel(report):
        if report["state"] == "incomplete" and (when == "initial" or report["gates"][1]["status"] == "incomplete"):
            signal.raise_signal(signal.SIGTERM)

    observe_results(monkeypatch, output, cancel)
    assert runner.run_checks(root, make_vitest_gates(root), output, staged=True) == 128 + signal.SIGTERM
    report = json.loads((output / "results.json").read_text())
    assert report["state"] == "interrupted" and report["inputs_changed"] is None
    first, second = report["gates"]
    if when == "initial":
        assert first["status"] == second["status"] == "not-run"
    else:
        assert first["status"] == "failed" and first["counts"]["failed"] == 1
        assert Path(first["report"]).is_file() and Path(first["diagnostics"]).is_dir()
        assert second["status"] == "interrupted"
    assert second["report"] is second["execution_context"] is second["failure_log"] is None


@pytest.mark.parametrize("kind", ["backend", "vitest"])
@pytest.mark.parametrize("change", ["index-path", "index-only", "attributes", "head", "worktree"])
def test_skipped_scope_detects_late_changes(vitest_checkout, tmp_path, monkeypatch, kind, change):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web", "tests")
    commit_fixture(root, env)
    source = "tests/test_gate.py" if kind == "backend" else "web/tests/smoke.test.ts"
    gates = [make_backend_gate(root)] if kind == "backend" else make_vitest_gates(root)
    output = tmp_path / "out"
    reports = []

    def after_skip(report):
        reports.append(report)
        if report["state"] != "incomplete" or not all(row["status"] == "passed" for row in report["gates"]):
            return
        if change == "index-path":
            alternate = tmp_path / "alternate"
            shutil.copyfile(root / ".git/index", alternate)
            monkeypatch.setenv("GIT_INDEX_FILE", str(alternate))
        elif change == "index-only":
            git(root, env, "update-index", "--chmod=+x", source)
        elif change == "attributes":
            (root / ".git/info/attributes").write_text(f"{source} text eol=crlf\n")
        elif change == "head":
            git(root, env, "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test", "-c",
                "user.email=test@example.invalid", "commit", "--allow-empty", "--no-gpg-sign", "-qm", "new HEAD")
        else:
            (root / source).write_text("late edit\n")

    observe_results(monkeypatch, output, after_skip)
    assert runner.run_checks(root, gates, output, staged=True) == 1
    assert all(row["action"] == "skip" for row in reports[-1]["gates"])
    assert reports[-1]["inputs_changed"] is True and not any(report["success"] for report in reports)
    if change not in {"index-path", "head"}:
        assert reports[-1]["changed_paths"] == [source]


def test_vitest_reuse_checks_attributes_of_skipped_project(vitest_checkout, tmp_path, monkeypatch):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web", "tests")
    commit_fixture(root, env)
    source = root / "web/src/smoke.test.ts"
    source.write_text(source.read_text() + "// frontend edit\n")
    git(root, env, "add", "--", "web/src")
    gates = make_vitest_gates(root)
    assert runner.run_checks(root, gates, tmp_path / "seed", staged=True) == 0
    output = tmp_path / "reuse"
    skipped = "web/tests/smoke.test.ts"

    def alter_tooling(report):
        if report["state"] == "incomplete" and report["gates"][0].get("action") == "reuse":
            (root / ".git/info/attributes").write_text(f"{skipped} text eol=crlf\n")

    observe_results(monkeypatch, output, alter_tooling)
    assert runner.run_checks(root, gates, output, staged=True) == 1
    receipt = json.loads((output / "results.json").read_text())
    assert [row["action"] for row in receipt["gates"]] == ["reuse", "skip"]
    assert receipt["inputs_changed"] is True and receipt["changed_paths"] == [skipped]


def test_staged_skips_keep_verified_index_result_on_late_interrupt(vitest_checkout, tmp_path, monkeypatch):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web", "tests")
    commit_fixture(root, env)
    output = tmp_path / "skip"
    reports = []

    def interrupt_on_receipt(report):
        reports.append(report)
        if report["state"] == "complete":
            signal.raise_signal(signal.SIGTERM)

    observe_results(monkeypatch, output, interrupt_on_receipt)
    assert runner.run_checks(root, make_vitest_gates(root), output, staged=True) == 128 + signal.SIGTERM
    assert [report["state"] for report in reports if report["finished_at"]] == ["complete"]
    assert all(row["action"] == "skip" for row in reports[-1]["gates"])
    assert reports[-1]["success"] and reports[-1]["exit_code"] == 0
    assert all(row["status"] == "passed" and row["report"] is None for row in reports[-1]["gates"])
    assert reports[-1]["inputs_changed"] is False


@pytest.mark.parametrize("restage", [False, True])
def test_staged_warning_rechecks_index_before_committing_success(pytest_checkout, tmp_path, monkeypatch, restage):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    source = root / "tests/test_gate.py"
    source.write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests")
    output = tmp_path / "staged"
    proposals = []
    write = runner.atomic_json

    def amend(path, value, **options):
        if path == output / "results.json" and value["success"]:
            proposals.append(value["gates"][0].get("cache_warning"))
            if len(proposals) == 1:
                (output / "pytest-execution-timing.json").unlink()
            elif restage:
                source.write_text("def test_unverified(): assert False\n")
                git(root, env, "add", "tests")
        write(path, value, **options)

    monkeypatch.setattr(runner, "atomic_json", amend)
    status = runner.run_checks(root, [make_backend_gate(root)], output, staged=True)
    result = json.loads((output / "results.json").read_text())
    assert len(proposals) == 2 and proposals[0] is None and "timing" in proposals[1]
    assert status == result["exit_code"] == int(restage)
    assert result["inputs_changed"] is restage and result["success"] is not restage
    assert not (root / ".git/octopus-check/backend.json").exists()
    if restage:
        assert result["changed_paths"] == ["tests/test_gate.py"]


@pytest.mark.parametrize(("event", "changed"), [
    ("index-error", None), ("restage-then-error", True), ("restage", True), ("stable", False),
])
def test_staged_partial_success_rechecks_index_before_publication(vitest_checkout, tmp_path, monkeypatch, event, changed):
    root, env = vitest_checkout
    git(root, env, "add", "--", "web", "tests")
    output = tmp_path / "staged"
    source = root / "web/src/smoke.test.ts"
    proposals = []
    write = runner.atomic_json

    def unavailable(*args, **kwargs):
        raise OSError("second probe unavailable")

    def amend(path, value, **options):
        if path == output / "results.json" and value["state"] == "complete":
            frontend, tooling = value["gates"]
            proposals.append((frontend["status"], tooling["status"]))
            if len(proposals) == 1:
                Path(tooling["report"]).unlink()
            elif len(proposals) == 2:
                if event.startswith("restage"):
                    source.write_text(source.read_text() + "// late edit\n")
                    git(root, env, "add", "--", "web/src")
                if event == "index-error":
                    monkeypatch.setattr(runner, "read_git_index", unavailable)
                if event == "restage-then-error":
                    monkeypatch.setattr(runner, "read_git_inputs", unavailable)
        write(path, value, **options)

    monkeypatch.setattr(runner, "atomic_json", amend)
    assert runner.run_checks(root, make_vitest_gates(root), output, staged=True) == 1
    result = json.loads((output / "results.json").read_text())
    assert proposals[:2] == [("passed", "passed"), ("passed", "failed")]
    assert not result["success"] and result["exit_code"] == 1
    if event.endswith("error"):
        assert "second probe unavailable" in result["evidence_errors"]
    assert result["inputs_changed"] is changed
    ledger = root / ".git/octopus-check"
    assert not (ledger / "vitest-tooling.json").exists()
    assert (ledger / "vitest-frontend.json").exists() == (event == "stable")
    if changed:
        assert result["changed_paths"] == ["web/src/smoke.test.ts"]


def test_release_rechecks_backend_after_repeating_project_confirmation(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gates = [make_backend_gate(root), *make_vitest_gates(root, "frontend")]
    output = tmp_path / "release"
    write = runner.atomic_json

    def unavailable(*args):
        raise OSError("backend probe unavailable")

    def amend(path, value, **options):
        if path == output / "results.json" and value["success"]:
            if value["gates"][0].get("cache_warning"):
                # Vitest will finish its second check before the backend probe.
                monkeypatch.setattr(runner, "formal_inputs", unavailable)
            else:
                (output / "pytest-execution-timing.json").unlink()
        write(path, value, **options)

    monkeypatch.setattr(runner, "atomic_json", amend)
    assert runner.run_checks(root, gates, output, cold=True, publish_ledger=True) == 1
    result = json.loads((output / "results.json").read_text())
    assert "backend probe unavailable" in result["evidence_errors"]
    assert not result["success"] and result["inputs_changed"] is None
    assert not list((root / ".git/octopus-check").glob("*.json"))


def test_staged_rejection_survives_discarding_a_proposed_receipt(pytest_checkout, tmp_path, monkeypatch, capfd):
    root, env = pytest_checkout
    source = root / "tests/test_gate.py"
    original = "def test_ok(): pass\n"
    source.write_text(original)
    git(root, env, "add", "--", "tests")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    output = tmp_path / "staged"
    ledger = root / ".git/octopus-check/backend.json"
    unlink = Path.unlink

    def drift_before_confirmation(report):
        if report["state"] == "incomplete" and report["gates"][0]["status"] == "passed":
            source.write_text("def test_unverified(): pass\n")

    def fail_discard(path, **kwargs):
        if path.parent == output and path.name.startswith(".results-") and path.exists():
            source.write_text(original)
            raise OSError("fixture receipt cleanup failed")
        return unlink(path, **kwargs)

    observe_results(monkeypatch, output, drift_before_confirmation)
    monkeypatch.setattr(Path, "unlink", fail_discard)
    assert runner.run_checks(root, [make_backend_gate(root)], output, staged=True) == 1
    report = json.loads((output / "results.json").read_text())
    assert source.read_text() == original and not ledger.exists()
    assert report["inputs_changed"] is True and report["changed_paths"] == ["tests/test_gate.py"]
    assert not report["success"] and report["exit_code"] == 1
    assert "fixture receipt cleanup failed" in capfd.readouterr().err


@pytest.mark.parametrize(("kind", "fault"), [
    *((gate, error) for gate in ("backend", "vitest-tooling") for error in ("receipt", "sync", "ledger")),
    ("local-backend", "ledger"),
    ("backend", "receipt-and-cleanup"),
])
def test_pass_confirmation_and_optional_ledger_failure(
    vitest_checkout, tmp_path, monkeypatch, capfd, kind, fault,
):
    root, env = vitest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "--", "tests", "web")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    gates = make_vitest_gates(root, "tooling") if kind == "vitest-tooling" else [make_backend_gate(root)]
    output = tmp_path / "staged"
    receipt = output / "results.json"
    ledger = root / f".git/octopus-check/{kind.removeprefix('local-')}.json"
    replace = os.replace
    fsync = os.fsync
    unlink = Path.unlink
    iterdir = Path.iterdir

    def installation_unavailable(path):
        if path == root / "web/node_modules":
            raise OSError("fixture installation unavailable after cache failure")
        return iterdir(path)

    def reject_replace(source, destination):
        if fault.startswith("receipt") and destination == receipt and json.loads(Path(source).read_text())["state"] == "complete":
            monkeypatch.setattr(os, "replace", replace)
            raise OSError(f"fixture {fault} write failure")
        if fault == "ledger" and destination == ledger:
            monkeypatch.setattr(Path, "iterdir", installation_unavailable)
            raise OSError("fixture ledger write failure")
        replace(source, destination)

    def reject_cleanup(path, **kwargs):
        if fault == "receipt-and-cleanup" and path.parent == output and path.exists():
            raise OSError("fixture receipt cleanup failed")
        return unlink(path, **kwargs)

    def reject_sync(fd):
        if (fault == "sync" and Path(f"/proc/self/fd/{fd}").resolve() == output
                and json.loads(receipt.read_text())["state"] == "complete"):
            raise OSError("fixture sync write failure")
        fsync(fd)

    monkeypatch.setattr(os, "replace", reject_replace)
    monkeypatch.setattr(os, "fsync", reject_sync)
    monkeypatch.setattr(Path, "unlink", reject_cleanup)
    assert runner.run_checks(root, gates, output, staged=kind != "local-backend") == int(fault != "ledger")
    assert f"fixture {fault} write failure" in capfd.readouterr().err
    assert not ledger.exists()
    report = json.loads(receipt.read_text())
    assert report["format_version"] == 3 and {"inputs_before", "inputs_after"}.isdisjoint(report)
    [row] = report["gates"]
    if fault.startswith("receipt"):
        assert report["state"] == "incomplete" and report["inputs_changed"] is None
        return
    assert report["success"] and report["exit_code"] == 0 and report["inputs_changed"] is False
    assert row["status"] == "passed" and row["executed_files"] == 1
    if fault == "ledger":
        assert "fixture ledger write failure" in row["cache_warning"]
