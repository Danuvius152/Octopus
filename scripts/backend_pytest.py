"""Plan and verify the formal hermetic pytest modules."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

MODULE_PATTERNS = {
    "wiki": ("test_wiki_*.py", "test_knowledge_*.py", "test_*_wiki_*.py"),
    "native-agy": ("test_antigravity*.py", "test_agy_*.py", "test_acp_*.py"),
    "native-codex": ("test_codex_*.py", "test_harness_codex.py", "test_backend_codex_*.py"),
    "native-claude": ("test_claude_*.py", "test_harness_claude.py", "test_backend_claude_*.py"),
    "extensions": (
        "test_app_*.py", "test_application*.py", "test_connector*.py", "test_*_connectors.py",
        "test_oauth_*.py", "test_research_*.py", "test_schedule*.py", "test_durable_schedule_*.py",
        "test_bg_task*.py",
    ),
    "core": (),
}
FILE_OWNERS = {
    # This file covers a Wiki target through the application proxy entry.
    "tests/test_app_proxy_wiki_target.py": "wiki",
}
NODE_ID_PROPERTY = "octopus.pytest.nodeid"
OUTCOMES = {"passed", "failed", "skipped"}


@dataclass(frozen=True)
class TestCase:
    file: str
    nodeid: str


def phase_timing_paths(execution: Path) -> tuple[Path, Path]:
    summary = execution.with_name(f"{execution.stem}-timing.json")
    return summary, summary.with_suffix(".jsonl")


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


def test_owner(filename: str) -> str:
    path = PurePosixPath(filename)
    owners = [scope for scope, patterns in MODULE_PATTERNS.items()
              if any(fnmatchcase(path.name, pattern) for pattern in patterns)]
    if filename in FILE_OWNERS:
        return FILE_OWNERS[filename]
    if len(owners) > 1:
        raise ValueError(f"Multiple pytest modules own {filename}: {owners}")
    return owners[0] if owners else "core"


def plan_modules(data: dict[str, Any], returncode: int | None) -> dict[str, list[TestCase]]:
    if (returncode != 0 or data["exit_code"] != 0 or data["failures"] or data["workers_started"]
        or data["pytest_main_completed"] is not True or data["session_finish_completed"] is not True):
        raise ValueError("Native full pytest collection did not finish successfully")
    cases = [TestCase(**item) for item in data["collected_items"]]
    nodeids = [case.nodeid for case in cases]
    require_same_nodes(set(nodeids), data["collections"]["serial"], "Full collection identity")
    require_same_nodes(set(nodeids), nodeids, "Full collection identity")
    modules: dict[str, list[TestCase]] = {scope: [] for scope in MODULE_PATTERNS}
    for case in cases:
        path = PurePosixPath(case.file)
        if (not path.is_relative_to("tests") or ".." in path.parts or path.suffix != ".py"
            or not case.nodeid.startswith(f"{case.file}::")):
            raise ValueError(f"Unexpected hermetic test in native collection: {case}")
        modules[test_owner(case.file)].append(case)
    empty = [scope for scope, tests in modules.items() if not tests]
    if empty:
        raise ValueError(f"Required pytest modules have no matching tests: {', '.join(empty)}")
    return modules


def validate_junit(
    xml: bytes, expected: Counter, passed_calls: int, combined_teardown_errors: int,
) -> dict[str, int]:
    # Use the pinned pytest reporter's projection in addition to our raw ID.
    from _pytest.junitxml import bin_xml_escape, mangle_test_address

    suites = ET.fromstring(xml)
    if suites.tag != "testsuites" or len(suites) != 1 or suites[0].tag != "testsuite":
        raise ValueError("Expected one native pytest JUnit suite")
    suite = suites[0]
    rows: Counter = Counter()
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
        rows[identity, tuple(labels)] += 1
    if rows != expected:
        missing = list((expected - rows).elements())[:5]
        extra = list((rows - expected).elements())[:5]
        raise ValueError(f"Native JUnit results disagree with pytest phases: missing {missing!r}, unexpected {extra!r}")
    native_total = sum(native.values()) + passed_calls - combined_teardown_errors
    attributes = {"tests": native_total, "failures": native["failed"], "errors": native["errors"], "skipped": native["skipped"]}
    if any(suite.get(key) != str(value) for key, value in attributes.items()):
        raise ValueError("Native JUnit suite counts disagree with pytest phases")
    return {"total": native_total, "passed_calls": passed_calls, **native}


def validate_execution(
    cases: list[TestCase], data: dict[str, Any], returncode: int | None, junit: bytes,
) -> tuple[dict[str, int], dict[str, int], bool]:
    if data["pytest_main_completed"] is not True:
        raise ValueError("Pytest execution did not confirm controller cleanup")
    if data["session_finish_completed"] is not True:
        raise ValueError("Pytest execution did not finish pytest_sessionfinish")
    expected = {case.nodeid for case in cases}
    workers = data["workers"]
    collections = data["collections"]
    if data["worker_crashes"] or len(workers) != data["workers_started"]:
        raise ValueError("Pytest workers did not finish normally")
    if workers:
        if workers.keys() != collections.keys():
            raise ValueError("Missing actual pytest worker collection")
    elif collections.keys() != {"serial"}:
        raise ValueError("Missing actual serial pytest collection")
    for worker, collected in collections.items():
        require_same_nodes(expected, collected, f"Actual pytest collection ({worker})")

    results = data["phases"]
    require_same_nodes(expected, list(results), "Actual pytest results")
    counts = {"total": len(cases), "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    case_failures: Counter = Counter()
    worker_failures: set[str] = set()
    xml_rows: Counter = Counter()
    passed_calls = combined_teardown_errors = 0
    teardown_failed = False
    for nodeid, phases in results.items():
        first = phases[0]
        names = [phase["phase"] for phase in phases]
        expected_names = ["setup", "call", "teardown"] if first["outcome"] == "passed" else ["setup", "teardown"]
        if names != expected_names:
            raise ValueError(f"Incomplete pytest phase chain for {nodeid!r}: {names}")
        worker, index = first["worker"], first["index"]
        if workers:
            if (worker not in workers or type(index) is not int or not 0 <= index < len(collections[worker])
                or collections[worker][index] != nodeid):
                raise ValueError(f"Pytest phase has no matching worker and collection index: {nodeid!r}")
        elif worker is not None or index is not None:
            raise ValueError(f"Serial pytest phase carries a worker identity: {nodeid!r}")
        tags: list[str] = []
        summary = "passed"
        call_failed = False
        for phase in phases:
            name, outcome = phase["phase"], phase["outcome"]
            if (phase["worker"], phase["index"]) != (worker, index) or outcome not in OUTCOMES:
                raise ValueError(f"Inconsistent pytest phases for {nodeid!r}")
            if name == "teardown":
                if type(phase["teardown_error"]) is not bool:
                    raise ValueError(f"Missing pytest teardown observation for {nodeid!r}")
                teardown_failed |= phase["teardown_error"] or outcome == "failed"
            if outcome == "failed":
                case_failures[nodeid, name, worker] += 1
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
        if (completion["loop_completed"] is not True or type(status) is not int
            or status != int(worker in worker_failures)):
            raise ValueError(f"Pytest worker {worker} exited with unexpected status {status}")
        process_status = completion["process_returncode"]
        if process_status is None:
            raise ValueError(f"Pytest worker {worker} process exit unconfirmed")
        if process_status != 0:
            raise ValueError(f"Pytest worker {worker} process exited with status {process_status}")
        if completion["cleanup_confirmed"] is not True:
            raise ValueError(f"Pytest worker {worker} did not confirm cleanup")
    failures = Counter((failure["nodeid"], failure["phase"], failure["worker"]) for failure in data["failures"])
    if failures != case_failures:
        raise ValueError("Pytest failure diagnostics disagree with completed test phases")
    if data["exit_code"] != returncode or returncode != int(bool(case_failures)):
        raise ValueError(f"Unexpected pytest exit status {returncode}, diagnostics {data['exit_code']}")
    for classname, name in data["collection_skips"]:
        xml_rows[(classname, name), ("collection-skip",)] += 1
    native = validate_junit(junit, xml_rows, passed_calls, combined_teardown_errors)
    return counts, native, teardown_failed
