"""Check backend release settlement, revocation and commit reuse."""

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
from scripts.backend_ledger import WHOLE_GATE_VERSION, read_whole_gate_pass
from scripts.backend_pytest import (
    native_cases,
    validate_execution,
)
from tests.check_fixtures import (
    PROJECT,
    backend_check,
    git,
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
    label = "error" if kind == "setup" else "failure"
    assert ET.parse(gate["report"]).find(f".//{label}") is not None
    assert all(worker["process_returncode"] == 0 for worker in execution["workers"].values())
    timing = tmp_path / "failed/pytest-execution-timing.json"
    assert json.loads(timing.read_text())["complete"] is True
    assert not ledger.exists()
    assert gate["failed_files"] == ["tests/test_gate.py"]

    fail.unlink()
    staged_gate = check_backend("staged", 0, staged=True)
    assert staged_gate["action"] == "run"
    assert staged_gate["reused_files"] == 0
    assert staged_gate["executed_files"] == (1 if kind == "assertion" else 2)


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
        expected = {"crash": "named test case", "missing-junit": "pytest.xml",
                    "wrong-junit": "Native JUnit suite counts disagree"}
        assert expected[problem] in gate["reason"], gate
    assert read_whole_gate_pass(ledger) is None and json.loads(before)["version"] == WHOLE_GATE_VERSION
    assert not ledger.exists()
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
    else:
        assert gate["failed_files"] == ["tests/test_gate.py"]
    assert ledger.read_bytes() == other_ledger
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
    assert read_whole_gate_pass(ledger) is not None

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
    assert not ledger.exists()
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
    assert not ledger.exists()
    assert json.loads(before)["version"] == WHOLE_GATE_VERSION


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
        assert "Move pytest plugins out of test-case files" in gate["reason"]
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
    original_inputs = json.loads(backend.read_text())["inputs_sha256"]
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
    assert json.loads(backend.read_text())["inputs_sha256"] == original_inputs
    assert frontend.is_file()
    retry = tmp_path / "retry"
    assert runner.run_checks(root, gates, retry) == 1
    changed, unchanged = json.loads((retry / "results.json").read_text())["gates"]
    assert changed["status"] == "failed" and changed.get("action") != "reuse"
    assert unchanged["action"] == "reuse"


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
    assert not ledger_path.exists()

    # Staged pytest reruns the entire backend gate (no partial file reuse).
    flake_flag.write_text("ok\n")
    retest_res, retest_gate = backend_check(root, env, tmp_path / "staged-retest", staged=True)
    assert retest_res.returncode == 0, retest_res.stdout + retest_res.stderr
    assert (retest_gate["action"], retest_gate["executed_files"], retest_gate["reused_files"]) == ("run", 2, 0)
    assert read_whole_gate_pass(ledger_path) is not None


def test_focused_pytest_target_cannot_satisfy_staged_backend_gate(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "tests")
    focused_out = tmp_path / "focused"
    focused = subprocess.run(
        ["./scripts/check.sh", "--pytest-target", "tests/test_gate.py", "--output", str(focused_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert focused.returncode == 0, focused.stdout + focused.stderr
    assert not (root / ".git/octopus-check/backend.json").exists()

    plan = delivery_plan(root, env, tmp_path / "plan.json")
    assert plan["targets"] == ["tests/"]
    staged, row = backend_check(root, env, tmp_path / "staged", staged=True)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert (row["action"], row["executed_files"], row["reused_files"]) == ("run", 2, 0)


def test_legacy_v4_ledger_history_marker_and_nonempty_lock_auto_cold_run(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests")
    inputs = backend_inputs(root, output=tmp_path / "snap")
    ledger_dir = root / ".git/octopus-check"
    ledger_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Simulate an existing v4 all-passed ledger, history checkpoint and dirty lock.
    (ledger_dir / "backend.json").write_text(json.dumps({
        "version": 4, "head": inputs.git.head, "shared_key": "legacy",
        "files": ["tests/test_gate.py"], "passed": {"tests/test_gate.py": inputs.files["tests/test_gate.py"]},
        "failed": {}, "receipts": [{"path": "old", "digest": "old"}], "receipt_head": None,
        "history_sha256": "broken",
    }))
    (ledger_dir / "backend.lock").write_bytes(b"pending-legacy-wal-record\n")
    (root / ".git/octopus-backend-history").write_text(json.dumps({
        "head": inputs.git.head, "count": 1, "digest": "legacy",
    }))

    plan = delivery_plan(root, env, tmp_path / "plan.json")
    assert plan["status"] == "planned" and plan["targets"] == ["tests/"]
    assert plan["reason"] == "no usable backend ledger"
    for removed in ("reused_files", "delivery_parent", "delivery_workers"):
        assert removed not in plan

    run_res, row = backend_check(root, env, tmp_path / "cold")
    assert run_res.returncode == 0, run_res.stdout + run_res.stderr
    assert (row["action"], row["executed_files"], row["reused_files"]) == ("run", 1, 0)
    upgraded = read_whole_gate_pass(ledger_dir / "backend.json")
    assert upgraded is not None and upgraded.nodes == 1


def _setup_codex_live_checkout(root, env, tmp_path, monkeypatch, boundary):
    (root / "tests/test_gate.py").write_text(
        "import pytest\n"
        "def test_gate(): pass\n"
        "@pytest.mark.real\n@pytest.mark.real_codex\ndef test_live(): pass\n"
    )
    (root / "tests/conftest.py").write_text(
        'def pytest_addoption(parser): parser.addoption("--run-real", action="store_true")\n'
    )
    for name in ("codex_live_selection.py", "codex_live_evidence.py"):
        shutil.copy2(PROJECT / "scripts" / name, root / "scripts")
    (root / "scripts/codex_live.py").write_text(f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(PROJECT)!r})
from scripts import codex_live
codex_live.ROOT = Path.cwd()
execute = codex_live.execute
def controlled(*args, **kwargs):
    kwargs["proxy"].record("models.example", 443, "forwarded")
    return execute(*args, **kwargs)
codex_live.execute = controlled
raise SystemExit(codex_live.main())
""")
    git(root, env, "add", "tests", "scripts")
    login = tmp_path / "selected"
    login.mkdir()
    (login / "auth.json").write_text("fixture")
    (login / "codex").symlink_to(sys.executable)
    boundary.allow_fake_executable(login / "codex")
    monkeypatch.setenv("CODEX_HOME", str(login))
    monkeypatch.setenv("PATH", str(login), prepend=os.pathsep)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    backend = make_backend_gate(root)
    [live] = [g for g in runner.release_gates(root, supervisor=False, codex_full=True) if g.id == "codex-live-pytest"]
    return backend, live, login


def test_release_codex_live_confirms_once_on_clean_pass(
    pytest_checkout, tmp_path, monkeypatch, _hermetic_execution_boundary,
):
    from scripts import codex_live as real_codex_live

    root, env = pytest_checkout
    backend, live, _ = _setup_codex_live_checkout(root, env, tmp_path, monkeypatch, _hermetic_execution_boundary)

    confirm_calls = 0
    original_confirm = real_codex_live.confirm_live_inputs

    def count_confirm(*args, **kwargs):
        nonlocal confirm_calls
        confirm_calls += 1
        return original_confirm(*args, **kwargs)

    monkeypatch.setattr(real_codex_live, "confirm_live_inputs", count_confirm)
    output = tmp_path / "release-clean"
    assert runner.run_checks(root, [backend, live], output, cold=True, publish_ledger=True) == 0
    receipt = json.loads((output / "results.json").read_text())
    _, live_row = receipt["gates"]
    assert receipt["success"] is True
    assert receipt["inputs_changed"] is False
    assert receipt["codex_login_unchanged"] is True
    assert live_row["status"] == "passed"
    assert live_row["live_scope_checked"] is True
    assert confirm_calls == 1


def test_release_codex_live_confirmation_failure_blocks_gate_row(
    pytest_checkout, tmp_path, monkeypatch, _hermetic_execution_boundary,
):
    from scripts import codex_live as real_codex_live

    root, env = pytest_checkout
    backend, live, _ = _setup_codex_live_checkout(root, env, tmp_path, monkeypatch, _hermetic_execution_boundary)

    def fail_confirm(*args, **kwargs):
        raise ValueError("Could not verify selected Codex login")

    monkeypatch.setattr(real_codex_live, "confirm_live_inputs", fail_confirm)
    output = tmp_path / "release-confirm-fail"
    assert runner.run_checks(root, [backend, live], output, cold=True, publish_ledger=True) == 1
    receipt = json.loads((output / "results.json").read_text())
    backend_row, live_row = receipt["gates"]
    assert receipt["success"] is False
    assert backend_row["status"] == "passed"
    assert "codex-live-pytest" in receipt["blockers"]
    assert live_row["status"] == "failed"
    assert "Could not verify selected Codex login" in live_row["evidence_error"]


def test_release_vitest_does_not_confirm_codex_live_before_live_check(
    vitest_checkout, tmp_path, monkeypatch, _hermetic_execution_boundary,
):
    from scripts import codex_live as real_codex_live

    root, env = vitest_checkout
    backend, live, _ = _setup_codex_live_checkout(root, env, tmp_path, monkeypatch, _hermetic_execution_boundary)
    vitest_gate = make_vitest_gates(root, "frontend")[0]
    git(root, env, "add", "web")

    def leave_unconfirmed(*args, **kwargs):
        # Simulate confirm_live_inputs returning early without calling verification.confirm.
        return None

    monkeypatch.setattr(real_codex_live, "confirm_live_inputs", leave_unconfirmed)
    output = tmp_path / "release-unconfirmed"
    runner.run_checks(root, [backend, vitest_gate, live], output, cold=True, publish_ledger=True)
    receipt = json.loads((output / "results.json").read_text())
    _, _, live_row = receipt["gates"]
    assert receipt["inputs_changed"] is not False
    assert live_row["live_scope_checked"] is not True
