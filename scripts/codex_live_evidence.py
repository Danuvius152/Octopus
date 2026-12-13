"""Reconcile the serial Codex matrix with native pytest evidence."""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, NamedTuple

from .backend_inputs import file_digest
from .backend_pytest import (
    NODE_ID_PROPERTY,
    TestCase,
    complete_failure_stream,
    native_cases,
    require_same_nodes,
    validate_execution,
)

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


def native_selection(output: Path, targets: list[str]) -> NativeSelection:
    selection = json.loads((output / "pytest-selection.json").read_bytes())
    if selection["unmatched_targets"]:
        raise ValueError("Codex live targets matched no eligible cases: " + ", ".join(selection["unmatched_targets"]))
    data = json.loads((output / "pytest-execution.json").read_bytes())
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


def pytest_result(output: Path, native: NativeSelection, code: int) -> dict[str, Any]:
    cases, selection, data = native
    selected = selection["selected"]
    completed = selection["completed"]
    if (not completed or selected[:len(completed)] != completed or list(data["phases"]) != completed
            or len(completed) < len(selected) and (code != 1 or selection["fail_fast"] is not True)):
        raise ValueError("Codex execution is not a confirmed prefix of the selection")
    # Only after proving order against the complete collection can we check
    # the executed part with the same strict phase/JUnit rules as a full run.
    junit = (output / "pytest.xml").read_bytes()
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


def release_input_evidence(report: Path, details: dict[str, Any], targets: tuple[str, ...]) -> tuple[str, set[str]]:
    """A skipped test can still identify its inputs for independent gate settlement."""
    inputs = details.get("live_inputs_sha256")
    if not isinstance(inputs, str) or not re.fullmatch("[0-9a-f]{64}", inputs):
        raise ValueError("Missing or invalid Codex live input digest")
    if details["selected_login_unchanged"] is not True:
        raise ValueError("Unconfirmed Codex login")
    native = native_selection(report.parent, list(targets))
    return inputs, {case.file for case in native.cases}


def release_evidence(report: Path, details: dict[str, Any], targets: tuple[str, ...], code: int) -> dict[Path, str]:
    """Reopen native files after the live runner exits, including ordinary -x failures."""
    root = report.parent
    execution = details["execution"]["pytest"]
    if (code not in (0, 1) or execution["exit_code"] != code or details["passed"] is not (code == 0)
            or details["errors"] != ([f"RuntimeError: {PYTEST_FAILURE}"] if code else [])):
        raise ValueError("Codex live runner and pytest outcomes disagree")
    network = details["network"]
    if (not network["tunnels"] or network["errors"]
            or network["unsettled"] or network["authentication_attempts"] or network["stop_reason"] is not None):
        raise ValueError("Unconfirmed Codex network audit")
    files = ["result.json", "pytest.xml", "pytest.log", "pytest-selection.json", "pytest-execution.json", "network.jsonl"]
    if code:
        files.append("pytest-execution-failures.jsonl")
    hashes = {root / name: file_digest(root / name) for name in files}
    if hashes[root / "network.jsonl"] != network["sha256"]:
        raise ValueError("Codex network audit changed")
    observed = pytest_result(root, native_selection(root, list(targets)), code)
    if observed != details["suites"]["pytest"] or observed["skipped"] or not observed["clean_teardown"]:
        raise ValueError("Codex pytest evidence conflicts, includes skips or lacks clean setup and teardown")
    for node in observed["nodes"]["failed"]:
        if node in observed["questions"] and observed["questions"][node]["retirement"] != "passed":
            raise ValueError("Unconfirmed question retirement")
    context = root / "pytest-execution.json"
    if not complete_failure_stream(context, json.loads(context.read_bytes())["failures"]):
        raise ValueError("Incomplete Codex pytest failure stream")
    return hashes


def rerun_scope(report: dict[str, Any], row: dict[str, Any]) -> dict[str, Any] | None:
    """Advice for manual comparison only. A direct live invocation cannot establish these conditions."""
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
