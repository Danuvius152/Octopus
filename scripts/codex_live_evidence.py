"""Reconcile the serial Codex matrix with native pytest evidence."""

import argparse
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple

from .backend_inputs import json_digest
from .backend_pytest import (
    NODE_ID_PROPERTY,
    TestCase,
    complete_failure_stream,
    native_cases,
    require_same_nodes,
    validate_execution,
)
from .check_evidence import Evidence, stable_bytes

SELECTION = "real and (real_codex or codex_bin) and not real_claude and not knowledge_eval and not wiki_perf"
PYTEST_FAILURE = "Codex pytest did not pass every selected case; inspect pytest.log"
QUESTION_STAGES = ("request", "writeback", "persistence", "retirement")


def matches(node: str, target: str) -> bool:
    return node == target or node.partition("[")[0] == target or node.partition("[")[0].startswith(target + "::")


def check_questions(junit: bytes, expected: list[str], questions: dict[str, Any],
                    phases: dict[str, list[dict[str, Any]]]) -> None:
    require_same_nodes(set(questions), expected, "Native question evidence")
    properties = {}
    for case in ET.fromstring(junit).iter("testcase"):
        for entry in case.findall("properties/property[@name='octopus.codex.question']"):
            raw = case.find(f"properties/property[@name='{NODE_ID_PROPERTY}']")
            if raw is None:
                raise ValueError("Missing node ID for question evidence")
            node = json.loads(raw.attrib["value"])
            if node in properties:
                raise ValueError(f"Duplicate question evidence for {node}")
            properties[node] = json.loads(entry.attrib["value"])
    # A capability probe can stop setup before the fixture registers its
    # finalizer. A completed setup always requires the native stage property.
    for node in expected:
        if node in phases and phases[node][0]["outcome"] != "passed":
            properties.setdefault(node, dict.fromkeys(QUESTION_STAGES, "unknown"))
    if properties != {node: questions[node] for node in phases if node in questions}:
        raise ValueError("JUnit question evidence disagrees with the selected nodes or stages")


class NativeSelection(NamedTuple):
    cases: list[TestCase]
    selection: dict[str, Any]
    execution: dict[str, Any]


def native_selection(output: Path, targets: list[str], read: Callable[[Path], bytes] = Path.read_bytes) -> NativeSelection:
    selection = json.loads(read(output / "pytest-selection.json"))
    if selection["unmatched_targets"]:
        raise ValueError("Codex live targets matched no eligible cases: " + ", ".join(selection["unmatched_targets"]))
    data = json.loads(read(output / "pytest-execution.json"))
    cases = native_cases(data)
    selected = [case.nodeid for case in cases]
    if (selection["selected"] != selected or data["targets"] != (targets or ["tests/"])
            or data["marker"] != SELECTION or data["keyword"] or data["collection_skips"]):
        raise ValueError("Codex pytest selection mismatch or collection skip")
    if (not selected or len(selected) != len(set(selected)) or data["collections"] != {"serial": selected}
            or any(not any(matches(node, target) for node in selected) for target in targets)
            or targets and any(not any(matches(node, target) for target in targets) for node in selected)):
        raise ValueError("Codex pytest did not collect exactly the requested scope")
    if not selection["required_clis"] or not set(selection["required_clis"]) <= {"native", "codex"}:
        raise ValueError("Missing Codex CLI requirements in native selection")
    return NativeSelection(cases, selection, data)


def pytest_result(output: Path, native: NativeSelection, code: int,
                  read: Callable[[Path], bytes] = Path.read_bytes) -> dict[str, Any]:
    cases, selection, data = native
    selected = selection["selected"]
    completed = selection["completed"]
    if (not completed or selected[:len(completed)] != completed or list(data["phases"]) != completed
            or len(completed) < len(selected) and (code != 1 or selection["fail_fast"] is not True)):
        raise ValueError("Codex execution is not a confirmed prefix of the selection")
    # Only after proving order against the complete collection can we check
    # the executed part with the same strict phase/JUnit rules as a full run.
    junit = read(output / "pytest.xml")
    counts, _, hidden = validate_execution(
        cases[:len(completed)], {**data, "collections": {"serial": completed}}, code,
        junit,
    )
    if hidden or data["raw_teardown_failures"]:
        raise ValueError("Hidden Codex pytest teardown failure")
    nodes: dict[str, list[str]] = {"passed": [], "failed": [], "skipped": [], "unexecuted": selected[len(completed):]}
    for node, phases in data["phases"].items():
        outcomes = {phase["outcome"] for phase in phases}
        nodes["failed" if "failed" in outcomes else "skipped" if "skipped" in outcomes else "passed"].append(node)
    if code and (nodes["failed"] != completed[-1:] or selection["fail_fast"] is not True):
        raise ValueError("Codex pytest failure is inconsistent with -x")
    questions = selection["questions"]
    check_questions(junit, data["question_nodes"], questions, data["phases"])
    for node, stages in questions.items():
        if (node not in selected or set(stages) != set(QUESTION_STAGES)
                or not set(stages.values()) <= {"passed", "failed", "unknown"}
                or node in nodes["passed"] and set(stages.values()) != {"passed"}
                or node in nodes["unexecuted"] and set(stages.values()) != {"unknown"}):
            raise ValueError(f"Invalid native question evidence for {node}")
    return {"passed": counts["passed"], "failed": counts["failed"] + counts["errors"],
            "skipped": counts["skipped"], "exit_code": code, "nodes": nodes,
            "required_clis": selection["required_clis"], "questions": questions, "clean_teardown": not counts["errors"]}


def scoped_inputs(shared: str, binaries: dict[str, Any], roles: Iterable[str]) -> str:
    return json_digest([shared, {role: binaries[role] for role in roles}])


def selection_evidence(report: Path, details: dict[str, Any], targets: tuple[str, ...], row: dict[str, Any],
                       evidence: Evidence) -> tuple[NativeSelection, str | None]:
    """Bind both the selected scope and a possible pre-execution refusal to the native files."""
    if json_digest(json.loads(evidence.read(report))) != json_digest(details):
        raise ValueError("Codex result changed during verification")
    if details["selection"]["pytest"] != {"scope": "targets" if targets else "full", "targets": list(targets)}:
        raise ValueError("Codex selection disagrees with requested targets")
    native = native_selection(report.parent, list(targets), evidence.read)
    required = native.selection["required_clis"]
    row.update(required_clis=required, selection=details["selection"]["pytest"])
    unavailable = details.get("unavailable_clis", {})
    blocked = {role: unavailable[role] for role in required if role in unavailable}
    if blocked:
        execution = details["execution"]["pytest"]
        if (details["passed"] is not False or "pytest" in details["suites"]
                or execution["dispatched"] is not True or execution["retired"] is not True
                or execution.get("execution_error") or execution["exit_code"] != 4
                or native.execution["exit_code"] != 4 or native.execution["phases"] != {}
                or native.execution["session_finish_completed"] is not True
                or native.execution["pytest_main_completed"] is not True):
            raise ValueError("Unconfirmed Codex collection block")
        evidence.confirm()
        row["live_files"] = {Path(k): v[1] for k, v in evidence.artifacts.items()}
        row["live_nodes"] = {"passed": [], "failed": [], "skipped": [], "unexecuted": native.selection["selected"]}
        return native, f"Unverified Codex executable identity: {blocked}"
    return native, None


def check_live_inputs(details: dict[str, Any]) -> None:
    if details.get("live_inputs_changed", False) is not False:
        raise ValueError("Codex live inputs changed during execution")
    if details.get("selected_login_unchanged") is not True:
        raise ValueError("Unconfirmed Codex login")


def release_input_evidence(report: Path, details: dict[str, Any], targets: tuple[str, ...], row: dict[str, Any],
                           evidence: Evidence | None = None) -> NativeSelection:
    """A skipped test can still identify its inputs for independent gate settlement."""
    native, reason = selection_evidence(report, details, targets, row, evidence or Evidence(str(report)))
    if reason:
        raise ValueError(reason)
    inputs = details.get("live_inputs_sha256")
    shared = details.get("live_shared_sha256")
    if (not isinstance(shared, str) or not re.fullmatch("[0-9a-f]{64}", shared)
            or inputs != scoped_inputs(shared, details["executables"], row["required_clis"])):
        raise ValueError("Missing or invalid Codex live input digest")
    check_live_inputs(details)
    row.update(live_inputs_sha256=inputs, live_shared_sha256=shared, live_sources={case.file for case in native.cases},
               executables=details["executables"])
    return native


def browser_counts(raw: bytes) -> dict[str, int]:
    report = json.loads(raw)
    stats = report["stats"]
    if any(type(stats[k]) is not int or stats[k] < 0 for k in ("expected", "skipped", "unexpected", "flaky")):
        raise ValueError("Invalid browser counts")
    return {"passed": stats["expected"], "skipped": stats["skipped"],
            "failed": stats["unexpected"] + stats["flaky"] + len(report.get("errors", []))}


def split_sealed_audit(audit: bytes, execution: dict[str, Any]) -> tuple[list[bytes], list[bytes]]:
    """The result binds the closed pytest prefix even when the browser could not append."""
    lines = audit.splitlines(keepends=True)
    boundary = execution["audit_records"]
    if (type(boundary) is not int or not 0 < boundary <= len(lines)
            or hashlib.sha256(b"".join(lines[:boundary])).hexdigest() != execution["audit_sha256"]):
        raise ValueError("Unconfirmed pytest audit boundary")
    return lines[:boundary], lines[boundary:]


def audit_records(evidence: Evidence, root: Path, details: dict[str, Any], suite: str) -> None:
    network = details["network"]
    pytest = details["execution"].get("pytest", {})
    path = root / "network.jsonl"
    prefix_only = suite == "pytest" and "audit_records" in pytest
    # The committed result binds the pytest prefix. Only the browser owns
    # subsequent bytes, including any incomplete append after a write error.
    audit = stable_bytes(path)[0] if prefix_only else evidence.read(path)
    if "audit_records" in pytest:
        prefix, suffix = split_sealed_audit(audit, pytest)
        lines = prefix if suite == "pytest" else suffix
    else:
        lines = audit.splitlines(keepends=True)
    if not prefix_only:
        if hashlib.sha256(audit).hexdigest() != network["sha256"] or not audit.endswith(b"\n"):
            raise ValueError("Codex network audit changed")
        if (network["errors"] or network["unsettled"] or network["authentication_attempts"]
                or network["stop_reason"] is not None or not network["tunnels"]):
            raise ValueError("Unconfirmed Codex network audit")
        all_records = [json.loads(line) for line in audit.splitlines()]
        if (sum(r["outcome"] == "forwarded" for r in all_records) != network["tunnels"]
                or len(all_records) != network["tunnels"] + network["client_closed"]):
            raise ValueError("Invalid Codex network counts")
    records = [json.loads(line) for line in lines]
    if (any(r["method"] != "CONNECT" or not r["host"] or not 0 < r["port"] <= 65535
            or r["outcome"] not in ("forwarded", "client_closed") for r in records)
            or not any(r["outcome"] == "forwarded" for r in records)):
        raise ValueError(f"Unconfirmed {suite} network audit")


def check_browser_execution(details: dict[str, Any]) -> None:
    """Check the supervised child independently of the release wrapper's exit."""
    check_live_inputs(details)
    if details["selection"].get("browser") != {"scope": "smoke"}:
        raise ValueError("Unconfirmed Codex browser selection")
    execution = details["execution"]["browser"]
    if execution.get("execution_error") is not None:
        raise ValueError(f"Browser supervision failed: {execution['execution_error']}")
    if execution["dispatched"] is False:
        if (not execution["stop_reason"] or execution["stop_reason"] != details["network"]["stop_reason"]
                or "exit_code" in execution or "retired" in execution or details["passed"] is not False
                or "browser" in details["suites"]):
            raise ValueError("Unconfirmed browser dispatch block")
        return
    if execution["dispatched"] is not True or execution["retired"] is not True:
        raise ValueError("Unconfirmed browser retirement")
    code = execution.get("exit_code")
    summary = details["suites"].get("browser")
    if (type(code) is not int or (details["passed"] is True and code != 0)
            or summary is not None and (type(summary["exit_code"]) is not int or summary["exit_code"] != code)):
        raise ValueError("Unconfirmed browser exit")


def browser_execution(details: dict[str, Any]) -> dict[str, Any]:
    execution = details["execution"]["browser"]
    return {name: execution.get(name) for name in ("dispatched", "exit_code", "retired", "execution_error", "stop_reason")}


def record_browser_release(report: Path, details: dict[str, Any], row: dict[str, Any]) -> None:
    """Preserve inner supervision even when no Playwright report was produced."""
    raw = stable_bytes(report)[0]
    if json_digest(json.loads(raw)) != json_digest(details):
        raise ValueError("Browser result changed during verification")
    row["browser_files"] = {report: hashlib.sha256(raw).hexdigest()}
    row["browser_execution"] = browser_execution(details)
    check_browser_execution(details)
    if (type(details["passed"]) is not bool or type(row["returncode"]) is not int
            or row["returncode"] != int(not details["passed"])):
        raise ValueError("Conflicting Codex browser wrapper exit")
    if details["passed"]:
        files = browser_evidence(report)
        if files[report] != row["browser_files"][report]:
            raise ValueError("Browser result changed during verification")
        row["browser_files"] = files


def browser_evidence(report: Path) -> dict[Path, str]:
    evidence = Evidence(str(report))
    details = json.loads(evidence.read(report))
    root = report.parent
    check_browser_execution(details)
    summary = browser_counts(evidence.read(root / "browser.json"))
    if (details["passed"] is not True or details["errors"]
            or not summary["passed"] or summary["failed"] or summary["skipped"]
            or {**summary, "exit_code": 0} != details["suites"]["browser"]):
        raise ValueError("Unconfirmed Codex browser execution")
    audit_records(evidence, root, details, "browser")
    evidence.read(root / "browser.log")
    evidence.confirm()
    return {Path(k): v[1] for k, v in evidence.artifacts.items()}


def record_live_evidence(report: Path, details: dict[str, Any], targets: tuple[str, ...],
                         row: dict[str, Any]) -> list[str]:
    """Bind the suite verdict to the same bytes used by the native validators."""
    root = report.parent
    evidence = Evidence(str(report))
    native = release_input_evidence(report, details, targets, row, evidence)
    code = row["returncode"]
    execution = details["execution"]["pytest"]
    browser = details["execution"].get("browser")
    if (execution["dispatched"] is not True or execution.get("execution_error")
            or type(code) is not int or code not in (0, 1) or type(execution["exit_code"]) is not int or execution["exit_code"] != code
            or execution["retired"] is not True):
        raise ValueError("Unconfirmed Codex execution")
    if "audit_records" in execution:
        # This prefix was closed before dispatching the browser. Subsequent
        # browser failures cannot invalidate it or supply a missing tunnel.
        if code or not browser or "browser" not in details["selection"]:
            raise ValueError("Unconfirmed suite boundary")
        check_browser_execution(details)
    else:
        errors = [f"RuntimeError: {PYTEST_FAILURE}"] if code else []
        if browser or details["passed"] is not (not errors) or details["errors"] != errors:
            raise ValueError("Codex live runner and pytest outcomes disagree")
    audit_records(evidence, root, details, "pytest")
    evidence.read(root / "pytest.log")
    observed = pytest_result(root, native, code, evidence.read)
    if observed != details["suites"]["pytest"] or observed["skipped"] or not observed["clean_teardown"]:
        raise ValueError("Codex pytest evidence conflicts, includes skips or lacks clean setup and teardown")
    for node in observed["nodes"]["failed"]:
        if node in observed["questions"] and observed["questions"][node]["retirement"] != "passed":
            raise ValueError("Unconfirmed question retirement")
    context = root / "pytest-execution.json"
    if not complete_failure_stream(context, native.execution["failures"], evidence.read):
        raise ValueError("Incomplete Codex pytest failure stream")
    binaries = details["executables"]
    if not set(observed["required_clis"]) <= binaries.keys():
        raise ValueError("Missing Codex executable evidence")
    for binary in binaries.values():
        if (binary["format"] != "ELF" or not Path(binary["path"]).is_absolute()
                or not Path(binary["resolved"]).is_absolute() or not binary["version"]
                or not re.fullmatch("[0-9a-f]{64}", binary["sha256"])):
            raise ValueError("Incomplete Codex executable evidence")
    evidence.confirm()
    row.update(live_files={Path(k): v[1] for k, v in evidence.artifacts.items()}, live_nodes=observed["nodes"])
    return native.selection["selected"]


def rerun_scope(report: dict[str, Any], row: dict[str, Any]) -> dict[str, Any] | None:
    """Advise on this run only. A supplement still requires full reconciliation."""
    inputs = row.get("live_inputs_sha256")
    if (report["state"] != "complete" or report["inputs_changed"] is not False or report["evidence_errors"]
            or not report.get("inputs_sha256") or not report.get("env_sha256") or not report.get("head")
            or row.get("retired") is not True or row.get("execution_error") or row.get("evidence_error")
            or (row["status"], row["returncode"]) not in (("failed", 1), ("passed", 0))
            or not row.get("live_files") or not isinstance(inputs, str) or not re.fullmatch("[0-9a-f]{64}", inputs)):
        return {"scope": "full"}
    if row["status"] == "passed":
        return None
    nodes = row["live_nodes"]
    return {"scope": "targets", "targets": nodes["failed"] + nodes["unexecuted"]}


def receipt_digest(receipt: dict[str, Any]) -> str:
    """Bind the final gate and its native file manifest to this supervisor's verdict."""
    return json_digest({key: value for key, value in receipt.items() if key != "live_receipt_sha256"})


class BlockedSelection(ValueError):
    def __init__(self, reason: str, nodes: list[str]):
        super().__init__(reason)
        self.nodes = nodes


def settled_pytest(receipt: dict[str, Any]) -> dict[str, Any]:
    """An interrupted or unstarted gate need not have a report or a selection."""
    state = receipt["state"]
    errors = receipt.get("evidence_errors", [])
    if state != "complete":
        reason = f"Codex verification {state} (exit {receipt.get('exit_code')})"
        raise ValueError(" — ".join([reason, *errors]))
    if receipt["format_version"] != 3 or not receipt["started_at"] or not receipt["finished_at"]:
        raise ValueError("Incomplete Codex verification receipt")
    if receipt.get("live_receipt_sha256") != receipt_digest(receipt):
        raise ValueError("Final receipt changed")
    if errors:
        raise ValueError(" — ".join(errors))
    gates = receipt["gates"]
    [row] = [gate for gate in gates if gate["id"] == "codex-live-pytest"]
    if (len({g["id"] for g in gates}) != len(gates)
            or any(g["status"] not in {"passed", "failed", "not-run"} for g in gates)
            or receipt["success"] is not all(g["status"] == "passed" for g in gates)
            or type(receipt["exit_code"]) is not int or receipt["exit_code"] != int(not receipt["success"])):
        raise ValueError("Conflicting exit and status")
    if row.get("execution_error"):
        raise ValueError(row["execution_error"])
    if row.get("evidence_error"):
        nodes = row.get("live_nodes")
        if (nodes and row["status"] == "failed" and row.get("retired") is True and type(row["returncode"]) is int
                and nodes["unexecuted"] and not any(nodes[k] for k in ("passed", "failed", "skipped"))):
            return row  # Only a verified collection block can supply this diagnostic.
        raise ValueError(row["evidence_error"])
    if (type(row["returncode"]) is not int or (row["status"], row["returncode"]) not in (
            ("passed", 0), ("failed", 1))):
        raise ValueError("Codex pytest did not run or its exit conflicts with its status")
    if receipt.get("codex_login_unchanged") is not True:
        raise ValueError("Missing or changed Codex login during verification")
    if (receipt["inputs_changed"] is not False or receipt["evidence_errors"] != []
            or row["live_scope_checked"] is not True or row["retired"] is not True
            or row["execution_error"] is not None or row["evidence_error"] is not None):
        raise ValueError("Incomplete execution, changed inputs, missing retirement or evidence error")
    return row


def verify_browser_release(report: Path, row: dict[str, Any]) -> None:
    """Reconcile both supervisors even for an ordinary failed browser suite."""
    if row.get("execution_error"):
        raise ValueError(f"Browser wrapper failed: {row['execution_error']}")
    if (row["report"] != str(report) or row["retired"] is not True or type(row["returncode"]) is not int
            or (row["status"], row["returncode"]) not in (("passed", 0), ("failed", 1))):
        raise ValueError("Unconfirmed Codex browser wrapper exit or retirement")
    raw = stable_bytes(report)[0]
    if hashlib.sha256(raw).hexdigest() != row["browser_files"]["result.json"]:
        raise ValueError("Browser result changed after settlement")
    details = json.loads(raw)
    if json_digest(row["browser_execution"]) != json_digest(browser_execution(details)):
        raise ValueError("Native browser supervision disagrees with receipt")
    check_browser_execution(details)
    if details["passed"] is not (row["returncode"] == 0) or row["evidence_error"]:
        raise ValueError(row["evidence_error"] or "Browser result disagrees with wrapper exit")


def verify_round(path: Path) -> tuple[dict[str, Any], list[str], str]:
    if path.name != "results.json":
        raise ValueError("Expected a committed results.json")
    receipt = json.loads(stable_bytes(path)[0])
    row = settled_pytest(receipt)
    gates = receipt["gates"]
    if not row.get("report") or not row.get("selection"):
        raise ValueError(row.get("evidence_error") or "Missing Codex pytest report or selection")
    report = Path(row["report"])
    if report not in (path.parent / "result.json", path.parent / "codex-live-pytest/result.json"):
        raise ValueError("Native report belongs to another run")
    targets = row["selection"]["targets"]
    if not isinstance(targets, list) or len(set(targets)) != len(targets):
        raise ValueError("Duplicate or invalid targets")
    observed: dict[str, Any] = {"returncode": row["returncode"]}
    if row.get("evidence_error"):
        nodes = row.get("live_nodes")
        details = json.loads(stable_bytes(report)[0])
        _, reason = selection_evidence(report, details, tuple(targets), observed, Evidence(str(report)))
        if reason:
            files = {file.name: sha for file, sha in observed["live_files"].items()}
            expected_exit = details["execution"]["pytest"]["exit_code"] if report.parent == path.parent else 1
            if (row["returncode"] == expected_exit and row["evidence_error"].endswith(reason)
                    and row["live_files"] == files and row["required_clis"] == observed["required_clis"]
                    and nodes == observed["live_nodes"]):
                raise BlockedSelection(reason, nodes["unexecuted"])
            raise ValueError("Native collection block disagrees with receipt")
        raise ValueError(row["evidence_error"])
    scope = row["live_scope"]
    if (not receipt["head"] or scope["head"] != receipt["head"] or not row["executables"]
            or not row["live_sources"] or not row["live_files"] or not row["live_nodes"]
            or not all(re.fullmatch("[0-9a-f]{64}", digest) for digest in (
                receipt["inputs_sha256"], receipt["env_sha256"], row["live_inputs_sha256"],
                scope["inputs_sha256"], scope["config_sha256"], scope["env_sha256"], scope["capabilities_sha256"],
                *row["live_files"].values()))):
        raise ValueError("Missing input or native file identity")
    if not isinstance(row["duration_seconds"], (float, int)) or row["duration_seconds"] < 0:
        raise ValueError("Missing execution duration")
    details = json.loads(stable_bytes(report)[0])
    selected = record_live_evidence(report, details, tuple(targets), observed)
    observed["live_files"] = {file.name: sha for file, sha in observed["live_files"].items()}
    observed["live_sources"] = sorted(observed["live_sources"])
    # The outer probe can discard an optional proof that changed after pytest.
    if not set(observed["required_clis"]) <= row["executables"].keys():
        raise ValueError("Missing required Codex executable at final verification")
    observed["executables"] = {role: observed["executables"][role] for role in row["executables"]}
    for key, value in observed.items():
        if row[key] != value:
            raise ValueError(f"Native evidence disagrees with receipt: {key}")
    browser = next((g for g in gates if g["id"] == "codex-live-browser"), None)
    joint = report.parent != path.parent
    selected_browser = receipt["codex_browser_selected"] if joint else "browser" in details["selection"]
    if selected_browser is not (browser is not None):
        raise ValueError("Codex browser gate disagrees with the selected suites")
    if "audit_records" in details["execution"]["pytest"]:
        dispatch = details["execution"]["browser"]
        if (not browser or browser["report"] != str(report)
                or browser["execution_error"] is not None
                or (dispatch["dispatched"] and type(browser["returncode"]) is not int)
                or browser["returncode"] != dispatch.get("exit_code")
                or browser["retired"] is not dispatch.get("retired")
                or (browser["status"] != "not-run") is not dispatch["dispatched"]):
            raise ValueError("Conflicting browser dispatch or retirement evidence")
    target = path.parent / "codex-live-browser/result.json" if joint else report
    if browser and joint:
        # A proxy block prevents inner dispatch, never the release wrapper.
        verify_browser_release(target, browser)
        if browser["browser_execution"]["dispatched"] is False:
            return row, selected, "not-run"
    if browser is None or browser["status"] != "passed":
        return row, selected, browser["status"] if browser else "not-selected"
    try:
        if (browser["report"] == str(target) and browser["retired"] is True and browser["returncode"] == 0
                and not browser["evidence_error"] and not browser["execution_error"]
                and browser["browser_files"] == {p.name: digest for p, digest in browser_evidence(target).items()}):
            return row, selected, "passed"
    except (KeyError, OSError, TypeError, AttributeError, ValueError):
        pass
    return row, selected, "unverified"


def coverage(paths: list[Path]) -> dict[str, Any]:
    """Read only committed evidence. A later selection cannot redefine the original obligation."""
    original: list[str] = []
    sources: dict[str, str] = {}
    rejected = []
    runs = []
    seen = set()
    first: dict[str, Any] | None = None
    for index, path in enumerate(paths):
        try:
            path = path.resolve()
            if path in seen:
                raise ValueError("Duplicate receipt")
            seen.add(path)
            row, selected, browser = verify_round(path)
            if index == 0:
                first, original = row, selected
            elif first is None:
                raise ValueError("Original selection unavailable")
            else:
                roles = set(first["required_clis"])
                if (not set(row["required_clis"]) <= roles
                        or any(first["executables"][role] != row["executables"].get(role) for role in roles)):
                    raise ValueError("Incomparable inputs: executables")
                for key in ("live_shared_sha256", "live_scope"):
                    if first[key] != row[key]:
                        raise ValueError(f"Incomparable inputs: {key}")
                targets = row["selection"]["targets"]
                expected = [node for node in original if not targets or any(matches(node, t) for t in targets)]
                if selected != expected or sources.keys() & set(selected):
                    raise ValueError("Duplicate, missing, out-of-order or out-of-scope supplement")
            nodes = row["live_nodes"]
            sources.update(dict.fromkeys(nodes["passed"], str(path)))
            runs.append({"receipt": str(path), "nodes": nodes, "browser": browser,
                         "duration_seconds": row["duration_seconds"]})
        except BlockedSelection as error:
            rejected.append({"receipt": str(path), "reason": str(error), "unexecuted": error.nodes})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ET.ParseError) as error:
            rejected.append({"receipt": str(path), "reason": str(error)})
    missing = [node for node in original if node not in sources]
    return {"passed": bool(original) and not missing and not rejected, "runs": runs, "sources": sources,
            "reused": runs[0]["nodes"]["passed"] if runs else [],
            "supplemented": [node for run in runs[1:] for node in run["nodes"]["passed"]],
            "missing": missing, "rejected": rejected,
            "rerun": {"scope": "full"} if rejected else {"scope": "targets", "targets": missing} if missing else None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path, nargs="+", help="Original results.json followed by supplements in order")
    result = coverage(parser.parse_args().receipts)
    print(json.dumps(result, indent=2))
    raise SystemExit(int(not result["passed"]))
