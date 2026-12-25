"""Verify native collection, execution and worker completion."""

from __future__ import annotations

import json
import math
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any

from .pytest_capabilities import REQUIREMENTS, classify, reason

NODE_ID_PROPERTY = "octopus.pytest.nodeid"
OUTCOMES = {"passed", "failed", "skipped"}


@dataclass(frozen=True)
class TestCase:
    file: str
    nodeid: str


def phase_timing_paths(execution: Path) -> tuple[Path, Path]:
    summary = execution.with_name(f"{execution.stem}-timing.json")
    return summary, summary.with_suffix(".jsonl")


def failure_stream_path(execution: Path) -> Path:
    return execution.with_name(f"{execution.stem}-failures.jsonl")


def worker_events_path(execution: Path) -> Path:
    return execution.with_name(f"{execution.stem}-worker-events.jsonl")


def parse_worker_events(data: bytes) -> list[dict[str, Any]]:
    if data and not data.endswith(b"\n"):
        raise ValueError("Native pytest worker diagnostics ended with an incomplete row")
    return [json.loads(line) for line in data.splitlines()]


def _infer_crash_phase(prior: list[dict[str, Any]]) -> str:
    names = [phase["phase"] for phase in prior]
    if not names:
        return "setup"
    if names == ["setup"]:
        return "call" if prior[0]["outcome"] == "passed" else "teardown"
    if names == ["setup", "call"]:
        return "teardown"
    return "???"


def classify_worker_crash(data: dict[str, Any]) -> dict[str, Any] | None:
    """Distinguish incomplete collection worker loss from named test case crashes."""
    worker_crashes = data.get("worker_crashes", [])
    workers = data.get("workers")
    workers_started = data.get("workers_started", 0)
    collection_workers = data.get("collection_workers")
    collections = data.get("collections")
    phases = data.get("phases")
    failures = data.get("failures", [])
    crash_workers = {item["worker"] for item in worker_crashes if item.get("worker")}
    named_crashes = [failure for failure in failures if failure.get("phase") == "???" and failure.get("nodeid")]
    if named_crashes:
        crash_workers.update(failure["worker"] for failure in named_crashes if failure.get("worker"))
        nodes = []
        for failure in named_crashes:
            prior = (phases or {}).get(failure["nodeid"], [])
            nodes.append({
                "nodeid": failure["nodeid"],
                "worker": failure.get("worker"),
                "phase": _infer_crash_phase(prior) if phases is not None else "???",
                "report_phase": failure["phase"],
                "prior_phases": [phase["phase"] for phase in prior],
            })
        return {"kind": "named_case_crash", "workers": sorted(crash_workers), "nodes": nodes}
    if isinstance(workers, dict) and workers:
        missing_collectors = set(workers) - set(collection_workers or ())
        count_mismatch = len(workers) != workers_started
        incomplete_collection = bool(missing_collectors) or not collections or count_mismatch
        if worker_crashes or missing_collectors or count_mismatch:
            if incomplete_collection:
                return {"kind": "collection_worker_lost", "workers": sorted(crash_workers | missing_collectors), "nodes": []}
            return {"kind": "worker_crash", "workers": sorted(crash_workers), "nodes": []}
        return None
    if workers_started > 0 and not collections and not phases:
        return {"kind": "collection_worker_lost", "workers": sorted(crash_workers), "nodes": []}
    if worker_crashes:
        kind = "collection_worker_lost" if not failures and not phases else "worker_crash"
        return {"kind": kind, "workers": sorted(crash_workers), "nodes": []}
    return None


def validate_failure_diagnostics(data: dict[str, Any]) -> set[str]:
    """Match every observed failure, including cleanup failures masked by xfail."""
    expected: Counter = Counter()
    hidden = set()
    for node, phases in data["phases"].items():
        for phase in phases:
            name = phase["phase"]
            if name == "teardown":
                if type(phase["teardown_error"]) is not bool:
                    raise ValueError(f"Missing pytest teardown observation for {node!r}")
                if phase["teardown_error"] and phase["outcome"] != "failed":
                    hidden.add(node)
                    expected[node, name, phase["worker"]] += 1
            if phase["outcome"] == "failed":
                expected[node, name, phase["worker"]] += 1
    actual = Counter((f["nodeid"], f["phase"], f["worker"]) for f in data["failures"])
    if actual != expected:
        raise ValueError("Pytest failure diagnostics disagree with observed test phases")
    if set(data["raw_teardown_failures"]) != hidden:
        raise ValueError("Native pytest teardown diagnostics disagree with observed phases")
    return hidden


def complete_timing(summary: Path, stream: Path, data: dict[str, Any], read: Callable[[Path], bytes]) -> bool:
    """Check each node's phase order while allowing other workers to interleave."""
    try:
        metadata = json.loads(read(summary))
        phases = data["phases"]
        expected = sum(map(len, phases.values()))
        if (metadata["complete"] is not True or metadata["stream_closed"] is not True
            or type(metadata["exit_code"]) is not int or metadata["exit_code"] != data["exit_code"]
            or type(metadata["row_count"]) is not int or metadata["row_count"] != expected):
            return False
        seen: Counter[str] = Counter()
        started = []
        with BytesIO(read(stream)) as rows:
            for line in rows:
                if not line.endswith(b"\n"):
                    return False
                row = json.loads(line)
                node = row["nodeid"]
                if not seen[node]:
                    started.append(node)
                phase = phases[node][seen[node]]
                if (row["file"] != node.partition("::")[0]
                    or any(row[key] != phase[key] for key in ("worker", "phase", "outcome", "duration_seconds"))
                    or any(type(row[key]) not in (float, int) or not math.isfinite(row[key])
                           for key in ("duration_seconds", "started_at", "finished_at"))
                    or row["duration_seconds"] < 0 or not 0 < row["started_at"] <= row["finished_at"]):
                    return False
                seen[node] += 1
        return seen.total() == expected and started == list(phases)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
        return False


def complete_failure_stream(
    execution: Path, failures: list[dict[str, Any]], read: Callable[[Path], bytes] = Path.read_bytes,
) -> bool:
    """A missing notification is recoverable. A conflicting observation is not."""
    try:
        with BytesIO(read(failure_stream_path(execution))) as stream:
            remaining = iter(failures)
            count = 0
            for line in stream:
                if not line.endswith(b"\n"):
                    return False
                event = json.loads(line)
                event.pop("observed_at", None)
                if event.pop("kind") != "failure" or not any(item == event for item in remaining):
                    raise ValueError("Pytest failure stream disagrees with native execution")
                count += 1
        return count == len(failures)
    except FileNotFoundError:
        return not failures


def require_same_nodes(expected: set[str], actual: list[str], description: str) -> None:
    duplicates = sorted(nodeid for nodeid, count in Counter(actual).items() if count > 1)
    actual_set = set(actual)
    missing = sorted(expected - actual_set)
    extra = sorted(actual_set - expected)
    if missing or extra or duplicates:
        details = [
            f"{reason} ({len(nodes)}): {nodes[:5]!r}"
            for reason, nodes in (("missing", missing), ("unexpected", extra), ("duplicate", duplicates))
            if nodes
        ]
        raise ValueError(f"{description}: {', '.join(details)}")


def native_junit_suite(xml: bytes) -> ET.Element:
    suites = ET.fromstring(xml)
    if suites.tag != "testsuites" or len(suites) != 1 or suites[0].tag != "testsuite":
        raise ValueError("Expected one native pytest JUnit suite")
    return suites[0]


def validate_junit(
    xml: bytes, expected: Counter, passed_calls: int, combined_teardown_errors: int,
    skips: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    # Use the pinned pytest reporter's projection in addition to our raw ID.
    from _pytest.junitxml import bin_xml_escape, mangle_test_address

    suite = native_junit_suite(xml)
    rows: Counter = Counter()
    reasons: Counter = Counter()
    native = {"errors": 0, "failed": 0, "skipped": 0}
    for case in suite.findall("testcase"):
        distinct = case.findall(f"properties/property[@name='{NODE_ID_PROPERTY}']")
        if len(distinct) > 1:
            raise ValueError("Duplicate node ID property in native JUnit")
        identity: str | tuple[str | None, str | None]
        if distinct:
            nodeid = json.loads(distinct[0].attrib["value"])
            names = mangle_test_address(nodeid)
            if (case.get("classname"), case.get("name")) != (".".join(names[:-1]), bin_xml_escape(names[-1])):
                raise ValueError(f"Native JUnit name disagrees with node ID {nodeid!r}")
            identity = nodeid
        else:
            # Collection skips have no TestReport or raw ID property.
            identity = (case.get("classname"), case.get("name"))
        labels = []
        for element in case:
            if element.tag == "failure":
                native["failed"] += 1
                labels.append("failure")
            elif element.tag == "error":
                native["errors"] += 1
                labels.append("error")
            elif element.tag == "skipped":
                native["skipped"] += 1
                labels.append(element.attrib.get("type", "collection-skip"))
                if labels[-1] in {"pytest.skip", "pytest.xfail"}:
                    reasons[identity, labels[-1], element.get("message")] += 1
        rows[identity, tuple(labels)] += 1
    if rows != expected:
        missing = list((expected - rows).elements())[:5]
        extra = list((rows - expected).elements())[:5]
        raise ValueError(f"Native JUnit results disagree with pytest phases: missing {missing!r}, unexpected {extra!r}")
    if skips is not None:
        expected_reasons: Counter = Counter()
        for item in skips:
            if item["phase"] == "collection":
                continue
            xfail = item["category"] == "xfail"
            message = item["reason"].removeprefix("reason: ") if xfail else item["reason"]
            expected_reasons[item["nodeid"], "pytest.xfail" if xfail else "pytest.skip", bin_xml_escape(message)] += 1
        if reasons != expected_reasons:
            raise ValueError("Native JUnit skip reasons disagree with pytest reports")
    native_total = sum(native.values()) + passed_calls - combined_teardown_errors
    attributes = {"tests": native_total, "failures": native["failed"], "errors": native["errors"], "skipped": native["skipped"]}
    if any(suite.get(key) != str(value) for key, value in attributes.items()):
        raise ValueError("Native JUnit suite counts disagree with pytest phases")
    return {"total": native_total, "passed_calls": passed_calls, **native}


def require_complete_phases(nodeid: str, phases: list[dict[str, Any]]) -> None:
    names = [phase["phase"] for phase in phases]
    expected = ["setup", "call", "teardown"] if phases and phases[0]["outcome"] == "passed" else ["setup", "teardown"]
    if not names or names != expected:
        raise ValueError(f"Incomplete pytest phase chain for {nodeid!r}: {names}")


def validate_phase_chain(
    nodeid: str, phases: list[dict[str, Any]], workers: dict[str, Any], selected: list[str] | None,
) -> None:
    require_complete_phases(nodeid, phases)
    worker, index = phases[0]["worker"], phases[0]["index"]
    if workers:
        if (worker not in workers or selected is None or type(index) is not int
                or not 0 <= index < len(selected) or selected[index] != nodeid):
            raise ValueError(f"Pytest phase has no matching worker and collection index: {nodeid!r}")
    elif worker is not None or index is not None:
        raise ValueError(f"Serial pytest phase carries a worker identity: {nodeid!r}")
    for phase in phases:
        if (phase["worker"], phase["index"]) != (worker, index) or phase["outcome"] not in OUTCOMES:
            raise ValueError(f"Inconsistent pytest phases for {nodeid!r}")


def validate_execution(
    cases: list[TestCase], data: dict[str, Any], returncode: int | None, junit: bytes, *,
    allow_empty: bool = False,
) -> tuple[dict[str, int], dict[str, int], bool]:
    if data["pytest_main_completed"] is not True:
        raise ValueError("Pytest execution did not confirm controller cleanup")
    if data["session_finish_completed"] is not True:
        raise ValueError("Pytest execution did not finish pytest_sessionfinish")
    expected = {case.nodeid for case in cases}
    empty = not expected and allow_empty
    workers = data["workers"]
    collections = data["collections"]
    if data["worker_crashes"] or len(workers) != data["workers_started"]:
        raise ValueError("Pytest workers did not finish normally")
    selected = None
    if workers:
        # xdist checks identical, ordered collections before scheduling.
        require_same_nodes(set(workers), data["collection_workers"], "Native pytest worker collections")
        if len(collections) != 1 or not collections.keys() <= workers.keys():
            raise ValueError("Missing the native pytest collection")
        selected = next(iter(collections.values()))
    elif collections.keys() != {"serial"}:
        raise ValueError("Missing actual serial pytest collection")
    for worker, collected in collections.items():
        require_same_nodes(expected, collected, f"Actual pytest collection ({worker})")

    results = data["phases"]
    require_same_nodes(expected, list(results), "Actual pytest results")
    counts = {"total": len(cases), "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    worker_failures: set[str] = set()
    xml_rows: Counter = Counter()
    passed_calls = combined_teardown_errors = 0
    for nodeid, phases in results.items():
        validate_phase_chain(nodeid, phases, workers, selected)
        worker = phases[0]["worker"]
        tags: list[str] = []
        summary = "passed"
        call_failed = False
        for phase in phases:
            name, outcome = phase["phase"], phase["outcome"]
            if outcome == "failed":
                if worker is not None:
                    worker_failures.add(worker)
                if name == "call":
                    call_failed = True
                    summary = "failed"
                    tags.append("failure")
                else:
                    summary = "errors"
                    if name == "teardown":
                        if call_failed:
                            xml_rows[nodeid, tuple(tags)] += 1
                            tags = []
                        else:
                            combined_teardown_errors += 1
                    tags.append("error")
            elif outcome == "skipped":
                if summary == "passed":
                    summary = "skipped"
                tags.append("pytest.xfail" if phase["xfail"] else "pytest.skip")
            elif name == "call":
                passed_calls += 1
        xml_rows[nodeid, tuple(tags)] += 1
        counts[summary] += 1

    for worker, completion in workers.items():
        status = completion["exit_code"]
        if (completion["stopped"]
            or type(status) is not int
            or status != (5 if empty else int(worker in worker_failures))):
            raise ValueError(f"Pytest worker {worker} exited with unexpected status {status}")
        process_status = completion["process_returncode"]
        if process_status is None:
            raise ValueError(f"Pytest worker {worker} process exit unconfirmed")
        if process_status != 0:
            raise ValueError(f"Pytest worker {worker} process exited with status {process_status}")
    hidden = validate_failure_diagnostics(data)
    native_failed = bool(counts["failed"] or counts["errors"])
    if data["exit_code"] != returncode or returncode != (5 if empty else int(native_failed)):
        raise ValueError(f"Unexpected pytest exit status {returncode}, diagnostics {data['exit_code']}")
    for classname, name in data["collection_skips"]:
        xml_rows[(classname, name), ("collection-skip",)] += 1
    native = validate_junit(junit, xml_rows, passed_calls, combined_teardown_errors, data.get("skip_reports"))
    return counts, native, bool(hidden)


def native_cases(data: dict[str, Any], *, allow_empty: bool = False) -> list[TestCase]:
    collections = data["collections"]
    if any(failure["phase"] == "collection" for failure in data["failures"]):
        raise ValueError("Native pytest collection failed")
    nodeids: list[str] = next(iter(collections.values()), [])
    if not nodeids and not allow_empty:
        raise ValueError("Native pytest collected no selected tests")
    cases = []
    for nodeid in nodeids:
        file, separator, _ = nodeid.partition("::")
        path = PurePosixPath(file)
        if not separator or not path.is_relative_to("tests") or ".." in path.parts or path.suffix != ".py":
            raise ValueError(f"Unexpected hermetic test in native collection: {nodeid!r}")
        cases.append(TestCase(file, nodeid))
    return cases


def native_worker_inputs(
    data: dict[str, Any], events: list[dict[str, Any]],
) -> set[str]:
    workers = data["workers"]
    observed = [event["worker"] for event in events]
    require_same_nodes(set(workers), observed, "Native pytest worker shutdown")
    plugins = set(data["checkout_plugins"])
    for event in events:
        worker = event["worker"]
        completion = workers[worker]
        if (event["pid"] != completion["pid"] or event["exit_code"] != completion["exit_code"]
                or type(event["exit_code"]) is not int or completion["process_returncode"] != 0):
            raise ValueError(f"Native pytest worker {worker} did not confirm normal shutdown")
        if (event["session_finish_completed"] is not True or event["exception"] is not None
            or event["session_finish_error"] is not None or event["errors"]):
            raise ValueError(f"Native pytest worker {worker} failed during execution or shutdown")
        plugins.update(event["checkout_plugins"])
    unverified = set(data["unverified_plugins"])
    for event in events:
        unverified.update(event["unverified_plugins"])
    if unverified:
        raise ValueError(f"Cannot verify native pytest plugin inputs: {', '.join(sorted(unverified))}")
    return plugins


def verify_skips(
    data: dict[str, Any], events: list[dict[str, Any]], capabilities: dict[str, bool], row: dict[str, Any],
) -> set[str]:
    """Reconcile per-worker collectors before xdist's lossy JUnit projection."""
    from _pytest.junitxml import bin_xml_escape, mangle_test_address

    expected = Counter((node, p["phase"], p["worker"], p["xfail"])
                       for node, phases in data["phases"].items() for p in phases if p["outcome"] == "skipped")
    reported: Counter = Counter()
    collectors: dict[str | None, Counter] = {worker: Counter() for worker in data["workers"]} or {None: Counter()}
    merged = []
    seen = set()
    gaps: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    row.update(coverage_gaps=gaps, platform_exclusions=exclusions)
    for item in data["skip_reports"]:
        node, phase, worker = item["nodeid"], item["phase"], item["worker"]
        file = node.partition("::")[0]
        if (item["file"] != file or worker not in collectors or not file.startswith("tests/")
                or not file.endswith(".py") or ".." in PurePosixPath(file).parts):
            raise ValueError(f"Invalid pytest skip identity: {node!r}")
        xfail = item["category"] == "xfail"
        if phase == "collection":
            if xfail:
                raise ValueError("Unexpected xfail in pytest collection")
            location = tuple(item["longrepr"])
            if len(location) != 3 or location[2].removeprefix("Skipped: ") != item["reason"]:
                raise ValueError(f"Invalid pytest collection reason: {node!r}")
            collectors[worker][node, location] += 1
            if worker is None or location not in seen:
                parts = mangle_test_address(node)
                merged.append([".".join(parts[:-1]), bin_xml_escape(parts[-1])])
                seen.add(location)
        else:
            reported[node, phase, worker, xfail] += 1
            if xfail:
                if item.get("code") != "xfail" or not isinstance(item.get("reason"), str):
                    raise ValueError(f"Invalid pytest xfail reason: {node!r}")
                continue
        category, code = classify(node, phase, item["reason"])
        if (category, code) != (item["category"], item["code"]):
            raise ValueError(f"Conflicting pytest skip classification: {node!r}")
        if category == "platform" and capabilities.get(code) is False:
            exclusions.append(item)
        elif category == "platform" or (category == "required" and capabilities.get(code)):
            gaps.append({**item, "category": "conflict"})
        else:
            gaps.append(item)
    if expected != reported:
        raise ValueError("Pytest skip reasons disagree with execution phases")
    common = next(iter(collectors.values()))
    if merged != data["collection_skips"] or any(value != common for value in collectors.values()):
        raise ValueError("Pytest worker collection skips disagree")
    for event in events:
        raw = Counter((node, tuple(location)) for node, location in event["skipped_collectors"])
        if raw != common:
            raise ValueError("Missing or inconsistent pytest worker collection skips")
    files = {node.partition("::")[0] for node, _ in common}
    observed = files | {node.partition("::")[0] for node in data["phases"]}
    for code, available in capabilities.items():
        rule = REQUIREMENTS[code]
        if available or rule.platform_tests:
            continue
        missing = rule.files & observed
        for file in sorted(missing.difference(item["file"] for item in gaps if item["code"] == code)):
            gaps.append({"file": file, "nodeid": None, "phase": "probe", "worker": None,
                         "category": "required", "code": code, "reason": reason(code)})
    return files
