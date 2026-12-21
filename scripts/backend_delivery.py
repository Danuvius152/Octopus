"""Verify a release receipt and its ordered plan/supplement pairs, without dispatching tests."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from functools import partial
from pathlib import Path
from typing import Any

from . import check_runner as runner
from .backend_inputs import (
    BackendInputs,
    backend_inputs,
    json_digest,
    worktree_git_path,
)
from .backend_ledger import Ledger, check_history, read_ledger
from .backend_pytest import (
    failure_stream_path,
    native_cases,
    parse_worker_events,
    phase_timing_paths,
    validate_crash_failures,
    validate_execution,
    worker_events_path,
    worker_impact,
)
from .check_evidence import Evidence, stable_bytes


def load(path: Path) -> dict[str, Any]:
    return json.loads(stable_bytes(path)[0])


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_execution(row: dict[str, Any], *, historical: bool) -> dict[str, Any]:
    report = row["report"]
    link = row["delivery"]
    require(row["retired"] is True and not any(row.get(field) for field in (
                "evidence_error", "execution_error"))
            and (historical or not row.get("cache_warning"))
            and row["action"] == ("supplement" if link["parent"] else "run"),
            f"Not a committed release or explicit backend supplement: {report}")
    # Replay the native parser against the same bytes the runner fingerprinted.
    evidence = Evidence(report)
    execution = Path(row["execution_context"])
    detail = json.loads(evidence.read(execution))
    junit = evidence.read(Path(report))
    if link.get("worker_crash"):
        require(historical and link["review_only"] and not link["covered"], "Invalid crash coverage")
        validate_crash_failures(detail, row["returncode"], junit, evidence.read(failure_stream_path(execution)),
                                parse_worker_events(evidence.read(worker_events_path(execution))))
    else:
        counts, _, hidden = validate_execution(native_cases(detail), detail, row["returncode"], junit)
        require((not hidden or historical and link["review_only"]) and counts == row["counts"],
                f"Changed pytest execution: {report}")
    require(evidence.artifacts.items() <= link["artifacts"].items(), f"Changed pytest execution: {report}")
    evidence.artifacts = link["artifacts"]
    evidence.confirm()
    require(detail["workers_started"] == link["workers"]
            and detail["distribution"] == (link["requested_distribution"] if link["workers"] else "no"),
            f"Worker configuration changed: {report}")
    return detail


def verify_attempt(row: dict[str, Any], detail: dict[str, Any], parent: str | None, inputs: BackendInputs,
                   ledger: Ledger, versions: dict[str, str], sources: dict[str, str]) -> None:
    link = row["delivery"]
    report = row["report"]
    path = Path(report).with_name("results.json")
    require(link["parent"] == parent and link["shared_key"] == ledger.shared_key, f"Broken delivery chain: {path}")
    files = link["files"]
    versions.update(files)
    require(versions.keys() == ledger.files and row["inputs"]["env_sha256"] == ledger.env_key
            and row["inputs"]["head"] == inputs.git.head
            and row["inputs"]["inputs_sha256"] == json_digest(inputs.files | versions),
            f"Backend input mismatch: {path}")
    nodes: dict[str, list[str]] = {}
    for case in native_cases(detail):
        nodes.setdefault(case.file, []).append(case.nodeid)
    require(detail["targets"] == (sorted(files) if parent else ["tests/"])
            and nodes.keys() == files.keys()
            and row["executed_files"] == len(files), f"Wrong pytest selection: {path}")
    if report in ledger.sources:
        for name in ledger.sources[report]["files"]:
            require(ledger.selection[name].nodes == nodes[name], f"Changed collection for {name}")
    blocker, effects = runner.backend_failure_scope(detail, inputs)
    require(not blocker, f"Unknown failure scope: {path}")
    affected = worker_impact(detail)
    for effect in effects.values():
        affected.update(effect["consumers"])
    failed = {failure["nodeid"].partition("::")[0] for failure in detail["failures"]}
    require(set(link["covered"]) == files.keys() - failed - affected, f"Unverified coverage: {path}")
    for name in files.keys() | affected:
        sources.pop(name, None)
    require(row["reused_files"] == len(sources) and set(row.get("sources", [])) == set(sources.values()),
            f"Unexpected reuse: {path}")
    sources.update(dict.fromkeys(link["covered"], report))


def verify_chain(paths: list[Path], ledger: Ledger, inputs: BackendInputs) -> dict[str, Any]:
    versions: dict[str, str] = {}
    sources: dict[str, str] = {}
    failures: dict[str, list[dict[str, Any]]] = {}
    passed: dict[str, set[str]] = {}
    attempts = []
    parent = None
    workers = None
    rows = list(ledger.delivery_rows(Path.cwd()))
    start = max(i for i, (_, row) in enumerate(rows) if row["action"] == "run")
    require(len(paths) == 2 * (len(rows) - start) - 1, "Missing or unrelated backend preview or receipt")
    for position, (digest, row) in enumerate(rows):
        detail = read_execution(row, historical=position < start)
        link = row["delivery"]
        topology = {"workers": detail["workers_started"], "distribution": detail["distribution"],
                    "requested_distribution": link["requested_distribution"]}
        for failure in detail["failures"]:
            node = failure["nodeid"]
            failures.setdefault(node, []).append({"receipt": digest, "report": row["report"],
                                                  "phase": failure["phase"], "worker": failure["worker"],
                                                  "topology": topology,
                                                  "file": link["files"][node.partition("::")[0]]})
        if position < start:
            # Older releases contribute review obligations, never coverage.
            continue
        require(not digest.startswith("failure:") and not link["review_only"]
                and not row.get("coverage_gaps") and not row.get("reuse_blocker"),
                "Unverified release coverage")
        index = 2 * (position - start)
        require(paths[index].resolve() == Path(row["report"]).with_name("results.json"),
                "Missing or unrelated release receipt")
        preview = None
        if index:
            plan = load(paths[index - 1])
            targets = set(plan["targets"])
            require(plan.get("delivery_parent") == parent and plan["status"] == "planned"
                    and plan["gate"] == "pytest" and plan["inputs"]["env_sha256"] == ledger.env_key
                    and plan["inputs"]["head"] == inputs.git.head and plan["shared_inputs_match"] is True
                    and targets and targets < ledger.files and set(plan["reused_files"]) == ledger.files - targets
                    and set(plan["sources"]) == {sources[name] for name in plan["reused_files"]},
                    "Missing or unrelated backend preview")
            preview = {"sha256": json_digest(plan), "inputs_sha256": plan["inputs"]["inputs_sha256"],
                       "targets": plan["targets"]}
        verify_attempt(row, detail, parent, inputs, ledger, versions, sources)
        parent = digest
        attempts.append({"receipt": parent, "report": row["report"],
                         "preview": preview, "inputs_sha256": row["inputs"]["inputs_sha256"],
                         "targets": detail["targets"]})
        if not index:
            workers = topology
        require(workers == topology, "Worker configuration changed")
        passed[row["report"]] = {node for node, phases in detail["phases"].items()
                                 if all(phase["outcome"] == "passed" and not phase.get("xfail") for phase in phases)}

    require(parent == ledger.delivery and row["status"] == "passed" and row["returncode"] == 0
            and versions == ledger.passed == {name: inputs.files[name] for name in ledger.files},
            "No committed final backend coverage for this batch")
    actual = {name: report for report, source in ledger.sources.items() for name in source["files"]}
    require(actual == sources and set(actual.values()) == ledger.sources.keys()
            and sum(len(s["files"]) for s in ledger.sources.values()) == len(versions),
            "Backend pass sources do not match the batch")
    missing = [node for node in failures if node.partition("::")[0] not in sources
               or node not in passed[sources[node.partition("::")[0]]]]
    require(not missing, f"Original failures without a final pass: {missing}")
    reports = {entry["report"]: (digest, entry) for digest, entry in rows[start:]}
    regression = {}
    for node, occurrences in failures.items():
        # All final pass sources share the latest release's verified topology.
        require(all(item["topology"] == workers for item in occurrences),
                f"Original worker configuration not reproduced: {node}")
        name = node.partition("::")[0]
        digest, entry = reports[sources[name]]
        _, timing = phase_timing_paths(Path(entry["execution_context"]))
        regression[node] = {"report": sources[name], "receipt": digest, "node": node,
                            "timing": str(timing), "timing_sha256": entry["delivery"]["artifacts"][str(timing)][1],
                            "file": versions[name], "candidate": row["inputs"]["inputs_sha256"]}
    return {"origin": rows[0][0], "attempts": attempts, "inputs": row["inputs"], "failures": failures,
            "requested_distribution": link["requested_distribution"],
            "regression": regression, "distribution": detail["distribution"], "workers": detail["workers_started"]}


def review_scenarios(review: dict[str, Any], context: dict[str, Any]) -> None:
    def described(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip())

    require(review["context"] == context, "Review references a different candidate or evidence")
    require(review["verdict"] == "preserved" and described(review["reviewer"]),
            "Scenario review did not confirm preservation")
    require(review["scenarios"].keys() == context["failures"].keys(), "Incomplete failure review")
    for node, scenario in review["scenarios"].items():
        require(all(described(scenario[key]) for key in ("trigger", "assertion", "observation")),
                f"Missing scenario assessment: {node}")
        reference = context["regression"][node]
        require(scenario.get("regression") == reference, f"Wrong regression evidence: {node}")
        ordering = scenario["ordering"]
        if ordering != "serial":
            require(ordering in ("controlled", "overlap") and described(scenario.get("sequence"))
                    and scenario.get("evidence") == reference, f"Wrong order or overlap evidence: {node}")


def verify(paths: list[Path], review: Path | None) -> dict[str, Any]:
    root = Path.cwd()
    directory = worktree_git_path(root, "octopus-check")
    with (directory / "backend.lock").open("rb") as lock, runner.preview_index(root):
        fcntl.flock(lock, fcntl.LOCK_SH)
        ledger = read_ledger(directory / "backend.json")
        if not ledger or not ledger.delivery or os.fstat(lock.fileno()).st_size:
            raise ValueError("Missing delivery evidence, run a cold release")
        sample = partial(backend_inputs, root, output=directory, run_filtered=partial(runner.run_filtered_git, None))
        inputs = sample()
        check_history(directory / "backend.json", ledger, inputs.git.head)
        context = verify_chain(paths, ledger, inputs)
        if review:
            record = load(review)
            review_scenarios(record, context)
        # Probes can leave adopted descendants (e.g. bwrap). Retire them
        # before the final Git sample takes exclusive ownership of its children.
        with runner.GateChildren() as probes:
            probes.deferred = False
            env_key = runner.formal_inputs(root, context["requested_distribution"])
            capabilities = runner.capability_inputs(root, inputs)
        plan = runner.select_backend(root, ledger, inputs, env_key, capabilities, {})
        require(not plan.targets, f"Unverified final inputs: {plan.reason}")
        current = sample()
        require(current.git.head == inputs.git.head and current.files == inputs.files, "Backend changed during review")
        return {"verified": True, "context": context, "review_sha256": json_digest(record)} if review else context


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", nargs="+", type=Path, metavar="PATH")
    parser.add_argument("--review", type=Path, help="Independent scenario assessment bound to the emitted context")
    args = parser.parse_args()
    if len(args.receipts) % 2 == 0:
        parser.error("Expected release results.json followed by zero or more plan.json / results.json pairs")
    os.environ["PYTHONUNBUFFERED"] = "1"  # Same environment as scripts/check.sh.
    try:
        with runner.GateChildren() as owner:
            owner.deferred = False
            result = verify(args.receipts, args.review)
        print(json.dumps(result, indent=2))
        if not args.review:
            raise ValueError("Scenario review required")
        return 0
    except runner.Interrupted as error:
        return 128 + error.signum
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            subprocess.SubprocessError, ET.ParseError) as error:
        print(f"Backend delivery rejected: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
