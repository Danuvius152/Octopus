"""Validate independent backend records and choose from explicit evidence directories."""

from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backend_inputs import (
    checkout_argument,
    file_digest,
    input_changes,
    verify_collected_inputs,
)
from .backend_pytest import (
    MODULE_PATTERNS,
    TestCase,
    phase_timing_paths,
    plan_modules,
    validate_execution,
)

FORMAT = 3
EVIDENCE_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ET.ParseError)


def evidence_bytes(path: Path, digest: str | None = None) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Evidence unavailable or not a regular file: {path}")
    data = path.read_bytes()
    if digest is not None and hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Evidence changed after validation: {path}")
    return data


def verify_artifacts(artifacts: dict[str, str]) -> None:
    for name, expected in artifacts.items():
        path = Path(name)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Evidence unavailable or not a regular file: {path}")
        if file_digest(path) != expected:
            raise ValueError(f"Evidence changed after validation: {path}")


def require_artifacts(artifacts: dict[str, str], paths: set[Path]) -> None:
    if set(artifacts) != {str(path) for path in paths}:
        directory = next(iter(paths)).parent
        raise ValueError(f"Mandatory native evidence files do not match the selected execution in {directory}")


def observed_command(
    row: dict[str, Any], command: dict[str, Any], context: Path, junit: Path | None = None,
) -> None:
    root = Path(row["cwd"])
    python, launcher, evidence, observe, *entry = row["argv"]
    if (checkout_argument(root, python) != "$CHECKOUT/.venv/bin/python"
        or checkout_argument(root, launcher) != "$CHECKOUT/scripts/pytest_diagnostics.py"
        or evidence != str(context) or observe != "--observe-selection"):
        raise ValueError(f"Unexpected pytest diagnostics launcher for {context}")
    actual = [checkout_argument(root, arg) for arg in entry]
    if entry[:2] == ["-m", "pytest"]:
        actual.insert(0, checkout_argument(root, python))
    expected = command["argv"]
    if junit is not None:
        expected = [*expected, f"--junitxml={junit}"]
    if actual != expected:
        raise ValueError(f"Actual pytest command disagrees with the planned command: {context}")


def observed_selection(execution: dict[str, Any], command: dict[str, Any], context: Path) -> None:
    for key in ("distribution", "workers_started", "worker_limit", "marker", "targets"):
        if execution[key] != command[key]:
            raise ValueError(f"Actual pytest {key} disagrees with the planned selection: {context}")
    if execution["keyword"]:
        raise ValueError(f"Unexpected pytest keyword selection: {context}")


@dataclass(frozen=True)
class SourcePlan:
    path: Path
    sha256: str
    data: dict[str, Any]
    cases: dict[str, list[TestCase]]

    @classmethod
    def read(cls, directory: Path, authenticator: str) -> SourcePlan:
        path = directory / "pytest-plan.json"
        raw = evidence_bytes(path)
        data = json.loads(raw)
        if data["format_version"] != FORMAT:
            raise ValueError(f"Incompatible pytest plan format in {path}")
        if data["authenticator"] != authenticator:
            raise ValueError(f"Backend authenticator changed since {path}")
        collection = data["collection"]
        context = directory / "pytest-collection-execution.json"
        log = directory / "pytest-collection.log"
        artifacts = data["artifacts_sha256"]
        require_artifacts(artifacts, {context, log})
        if (collection["status"] != "passed" or collection["returncode"] != 0
            or collection["retired"] is not True or collection["execution_context"] != str(context)
            or collection["log"] != str(log) or collection["evidence_error"] or collection["execution_error"]):
            raise ValueError(f"Native collection did not complete and retire in {path}")
        observed_command(collection, data["collection_command"], context)
        execution = json.loads(evidence_bytes(context, artifacts[str(context)]))
        evidence_bytes(log, artifacts[str(log)])
        observed_selection(execution, data["collection_command"], context)
        cases = plan_modules(execution, collection["returncode"])
        if data["modules"] != {scope: [case.nodeid for case in module] for scope, module in cases.items()}:
            raise ValueError(f"Native collection disagrees with module plan: {path}")
        if any(data[key] != execution[key] for key in ("checkout_plugins", "unverified_plugins")):
            raise ValueError(f"Native collection disagrees with pytest plugin inputs: {path}")
        verify_collected_inputs(data["inputs"]["backend"], execution)
        if data["authenticator"] != data["inputs"]["backend"]["authenticator"]:
            raise ValueError(f"Authenticator does not match the plan inputs: {path}")
        return cls(path, hashlib.sha256(raw).hexdigest(), data, cases)

    def read_module(self, scope: str) -> tuple[dict[str, Any], str]:
        directory = self.path.parent
        path = directory / f"pytest-{scope}-result.json"
        raw = evidence_bytes(path)
        record = json.loads(raw)
        if (record["format_version"] != FORMAT or record["state"] != "complete" or record["id"] != scope
            or record["plan"] != str(self.path) or record["plan_sha256"] != self.sha256
            or record["inputs_before"] != self.data["inputs"] or record["inputs_after"] != self.data["inputs"]
            or record["retired"] is not True or record["teardown_failed"] or record["evidence_error"]
            or record["execution_error"] or type(record["returncode"]) is not int
            or record["status"] != ("passed" if record["returncode"] == 0 else "failed")):
            raise ValueError(f"Pytest completion record does not match its execution: {path}")
        context = directory / f"pytest-{scope}-execution.json"
        junit = directory / f"pytest-{scope}.xml"
        log = directory / f"pytest-{scope}.log"
        if (record["execution_context"], record["report"], record["log"]) != (str(context), str(junit), str(log)):
            raise ValueError(f"Pytest completion record does not reference its original evidence: {path}")
        artifacts = record["artifacts_sha256"]
        execution = json.loads(evidence_bytes(context, artifacts[str(context)]))
        observed_command(record, self.data["commands"][scope], context, junit)
        observed_selection(execution, self.data["commands"][scope], context)
        receipts: dict[str, str] = {}
        for worker, completion in execution["workers"].items():
            receipt = context.with_name(f"{context.name}.{worker}.cleanup")
            if receipt.parent != directory or not worker.startswith("gw") or not worker[2:].isdigit():
                raise ValueError(f"Unexpected pytest worker identity in {context}")
            checksums = completion["cleanup_artifacts_sha256"]
            require_artifacts(checksums, {receipt})
            cleanup = json.loads(evidence_bytes(receipt, checksums[str(receipt)]))
            if cleanup["exit_code"] != completion["exit_code"] or cleanup["plugins"] != completion["plugins"]:
                raise ValueError(f"Worker retirement receipt disagrees with native execution evidence: {receipt}")
            receipts.update(checksums)
        require_artifacts(artifacts, {context, junit, log, *map(Path, receipts)})
        if any(artifacts[name] != digest for name, digest in receipts.items()):
            raise ValueError(f"Worker retirement proof disagrees with the completion record: {path}")
        verify_artifacts({str(log): artifacts[str(log)]})
        counts, native, teardown = validate_execution(
            self.cases[scope], execution, record["returncode"], evidence_bytes(junit, artifacts[str(junit)]),
        )
        if (teardown or counts != record["counts"] or native != record["junit_counts"]
            or execution["workers_started"] != record["workers_started"]):
            raise ValueError(f"Pytest completion record disagrees with native execution evidence: {path}")
        known = set(self.data["checkout_plugins"])
        registries = [execution, *(worker["plugins"] for worker in execution["workers"].values())]
        unverified = set()
        for registry in registries:
            unverified.update(registry["unverified_plugins"])
            unverified.update(set(registry["checkout_plugins"]) - known)
        if unverified:
            raise ValueError(f"Cannot verify pytest execution plugins: {', '.join(sorted(unverified))}")
        return record, hashlib.sha256(raw).hexdigest()


def original_backend_artifacts(directory: Path) -> set[Path]:
    """Identify the runner's files in an explicit in-checkout evidence directory."""
    plan = directory / "pytest-plan.json"
    context = directory / "pytest-collection-execution.json"
    log = directory / "pytest-collection.log"
    try:
        data = json.loads(evidence_bytes(plan))
        if (data["format_version"] != FORMAT
            or data["collection"]["execution_context"] != str(context) or data["collection"]["log"] != str(log)):
            return set()
    except EVIDENCE_ERRORS:
        return set()
    paths = {plan, context, log, directory / "results.json", directory / "python-syntax.log", directory / "mypy.log"}
    paths.update(phase_timing_paths(context))
    for scope in MODULE_PATTERNS:
        prefix = f"pytest-{scope}"
        execution = directory / f"{prefix}-execution.json"
        paths.update((execution, *phase_timing_paths(execution)))
        paths.update(directory / f"{prefix}{suffix}" for suffix in ("-result.json", ".xml", ".log"))
        paths.update(directory.glob(f"{execution.name}.gw[0-9]*.cleanup"))
    cache = directory / ".backend-bytecode"
    if cache.is_dir() and not cache.is_symlink():
        paths.update(path for path in cache.rglob("*.pyc") if not path.is_symlink())
    return paths


def source_mismatches(scope: str, source: SourcePlan, current: dict[str, Any]) -> list[str]:
    prior = source.data
    previous, candidate = prior["inputs"]["backend"], current["inputs"]["backend"]
    if old_issues := previous["issues"]:
        return ["original inputs could not be verified", *old_issues]
    if new_issues := candidate["issues"]:
        return ["current inputs could not be verified", *new_issues]
    if unverified := set(prior["unverified_plugins"]) | set(current["unverified_plugins"]):
        return [f"Cannot verify pytest plugin source: {path}" for path in sorted(unverified)]
    reasons = []
    if previous["environment"] != candidate["environment"]:
        reasons.append("backend execution environment changed")
    if prior["commands"][scope] != current["commands"][scope]:
        reasons.append("module command or worker execution mode changed")
    if set(prior["modules"][scope]) != set(current["modules"][scope]):
        reasons.append("parameterized collection changed")
    old_plugins, new_plugins = set(prior["checkout_plugins"]), set(current["checkout_plugins"])
    if old_plugins != new_plugins:
        reasons.append("installed checkout pytest plugins changed")
    reasons.extend(input_changes(scope, previous, candidate, old_plugins | new_plugins))
    return reasons


def plan_reuse(
    current: dict[str, Any], directories: tuple[Path, ...], scopes: Iterable[str],
) -> dict[str, dict[str, Any]]:
    plans: list[tuple[Path, SourcePlan | None, str | None]] = []
    directory_unavailable = False
    for directory in directories:
        try:
            if not directory.is_dir():
                directory_unavailable = True
                raise ValueError(f"Reuse source directory is unavailable: {directory}")
            plans.append((directory, SourcePlan.read(directory, current["authenticator"]), None))
        except EVIDENCE_ERRORS as error:
            plans.append((directory, None, f"original plan unavailable or invalid: {error}"))
    decisions = {}
    for scope in scopes:
        sources = []
        passed = []
        blocked = False
        for directory, source, plan_error in plans:
            path = directory / f"pytest-{scope}-result.json"
            row: dict[str, Any] = {"directory": str(directory), "record": str(path), "reasons": []}
            sources.append(row)
            if plan_error is not None:
                row.update(status="invalid", reasons=[plan_error])
            else:
                assert source is not None
                has_record = path.exists() or path.is_symlink()
                log = directory / f"pytest-{scope}.log"
                if not has_record and not log.exists():
                    row.update(status="missing", reasons=["module completion record missing"])
                    continue
                try:
                    if reasons := source_mismatches(scope, source, current):
                        row.update(status="invalid", reasons=reasons)
                        continue
                    if not has_record:
                        row.update(status="incomplete", reasons=["original module attempt has no completion record"])
                        blocked = True
                        continue
                    record, digest = source.read_module(scope)
                except EVIDENCE_ERRORS as failure:
                    row.update(status="invalid", reasons=[f"module evidence invalid: {failure}"])
                    blocked = True
                    continue
                row["record_sha256"] = digest
                if record["returncode"] != 0:
                    row.update(status="failed", reasons=["applicable recorded failure requires a formal module rerun"])
                    blocked = True
                else:
                    row["status"] = "applicable"
                    passed.append((row, record, digest))
        decision: dict[str, Any] = {"action": "run", "sources": sources, "reason": "no applicable passing evidence"}
        if directory_unavailable:
            decision["reason"] = "an explicit evidence directory is unavailable"
        elif blocked:
            decision["reason"] = "an applicable failure or invalid completion record requires execution"
        elif passed:
            # Prefer a current-candidate execution if several sources apply.
            row, record, digest = min(passed, key=lambda item: item[1]["inputs_before"] != current["inputs"])
            decision.update(action="reuse", reason="applicable completed passing execution", record=row["record"],
                            record_sha256=digest, cross_candidate=record["inputs_before"] != current["inputs"],
                            counts=record["counts"])
        elif not directories:
            decision["reason"] = "no evidence directory explicitly selected"
        decisions[scope] = decision
    return decisions


def verify_reuse_sources(row: dict[str, Any], directories: tuple[Path, ...]) -> None:
    reused = [module for module in row["modules"] if module["action"] == "reuse"]
    if not reused:
        return
    try:
        current = json.loads(evidence_bytes(Path(row["plan"]), row["plan_sha256"]))
    except EVIDENCE_ERRORS as error:
        raise ValueError(f"Current pytest plan could not be rechecked: {error}") from error
    decisions = plan_reuse(current, directories, (module["id"] for module in reused))
    errors = []
    for module in reused:
        decision = decisions[module["id"]]
        module["sources"] = decision["sources"]
        selected_still_applies = any(
            source["status"] == "applicable" and source["record"] == module["record"]
            and source["record_sha256"] == module["record_sha256"] for source in decision["sources"]
        )
        if decision["action"] == "reuse" and selected_still_applies:
            continue
        conflicts = [
            f"{source['record']} ({', '.join(source['reasons'])})"
            for source in decision["sources"] if source["status"] not in {"applicable", "missing"}
        ]
        if not selected_still_applies:
            conflicts.append(f"original completion changed: {module['record']}")
        message = f"Pytest module {module['id']} requires execution before certification: {', '.join(conflicts)}"
        module.update(status="failed", reason="reuse sources changed before certification", evidence_error=message)
        errors.append(message)
    if errors:
        raise ValueError("\n".join(errors))
