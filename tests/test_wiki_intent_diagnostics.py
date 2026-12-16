"""Exercise the live test's own pytest reports without a model or login probe."""

import json
import subprocess
import sys
from pathlib import Path

from scripts.backend_pytest import failure_stream_path
from tests.wiki_intent_replay import SECRET

TARGET = "tests/test_wiki_intent_real.py"


def test_private_intent_reports(tmp_path):
    evidence = tmp_path / "execution.json"
    junit = tmp_path / "report.xml"
    public = tmp_path / "test_public.py"
    public.write_text("import logging\ndef test_public(): logging.error('visible public log')\n")
    log = tmp_path / "pytest.log"
    result = subprocess.run([
        sys.executable, "scripts/pytest_diagnostics.py", str(evidence), "--focused", "-m", "pytest",
        "-p", "tests.wiki_intent_replay", TARGET, str(public), "--showlocals", "--setup-show", "-q",
        "--log-cli-level=ERROR", "--log-file", str(log),
        "--junitxml", str(junit), "-o", "junit_logging=all", "-o", f"cache_dir={tmp_path}/cache",
    ], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=45)
    assert result.returncode == 1
    failures = failure_stream_path(evidence).read_text()
    selection = evidence.with_suffix(".selection.json").read_text()
    for output in (result.stdout, log.read_text()):
        assert "visible public log" in output
    for output in (result.stdout, result.stderr, junit.read_text(), failures, evidence.read_text(), selection, log.read_text()):
        for token in (SECRET, "/wiki", "维护"):
            escaped = json.dumps(token)[1:-1]
            assert all(form not in output for form in (token, escaped, json.dumps(escaped)[1:-1]))

    expected = {
        "partial": ("stage=settle", "job=completed_with_attention", "article=chosen status=done",
                    "article=other status=attention phase=settled terminal=failed",
                    "recording=committed receipt=matched change=none index=verified"),
        "attempt": ("receipt=mismatch",),
        "session": ("receipt=mismatch",),
        "missing": ("receipt=absent change=unknown index=unknown linked=no",),
        "identity": ("receipt=unknown",),
        "recording": ("terminal=unknown request=unknown recording=unconfirmed",),
        "terminal": ("request=mismatch",),
        "prepared": ("receipt=matched change=prepared index=unverified",),
        "applied": ("receipt=matched change=applied index=unverified",),
        "body": ("check=submission-bytes article=instructions", "reason=bytes-changed"),
        "outside": ("check=final-bytes article=outside", "reason=bytes-changed"),
        "timeout": ("stage=wait", "job=running", "article=other status=pending", "failure=timeout"),
        "closed": ("stage=submit", "admission=closed", "terminal=unknown recording=none"),
        "submit-timeout": ("stage=submit", "admission=accepted", "failure=timeout"),
        "exception": ("stage=submit",),
        "setup": ("stage=setup",),
        "submission": ("stage=submit", "terminal=failed recording=committed"),
        "unexpected": ("stage=select", "reason=selection-mismatch"),
        "binding": ("check=worker-binding article=chosen",),
        "origin": ("check=wiki-origin article=chosen",),
    }
    events = [json.loads(line) for line in failures.splitlines()]
    assert len(events) == len(expected) + 1
    for case, facts in expected.items():
        [event] = [row for row in events if row["nodeid"].endswith(f"[{case}-maintenance]")
                   and row["phase"] != "teardown"]
        assert all(fact in event["error"] for fact in facts), case
    [cleanup] = [row for row in events if row["phase"] == "teardown"]
    assert "stage=teardown" in cleanup["error"]
    for output in (result.stdout, junit.read_text()):
        assert "article=other status=attention" in output
    phases = json.loads(selection)["phases"]
    assert len(phases) == len(expected) + 2
    [success] = [steps for node, steps in phases.items() if node.endswith("[success-maintenance]")]
    assert success == [{"phase": phase, "outcome": "passed"} for phase in ("setup", "call", "teardown")]
