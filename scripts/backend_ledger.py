"""Worktree-local coverage from completed formal backend runs."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backend_inputs import BackendInputs, json_digest
from .backend_pytest import require_same_nodes
from .check_evidence import Evidence
from .check_temp import probe_environment

VERSION = 4


@dataclass(frozen=True)
class FileSelection:
    key: str
    # None is an unobserved collection, distinct from a verified empty file.
    nodes: list[str] | None


@dataclass(frozen=True)
class Failure:
    key: str
    nodes: list[str]
    report: str
    phase_reports: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    workers: int = 0
    # A failure can outlive the active selection or prevent its publication.
    collected: list[str] | None = None

    @classmethod
    def record(cls, key: str, failed: dict[str, list[str]], report: str, previous: Failure | None,
               workers: int, collected: list[str] | None) -> Failure:
        previous = previous or cls(key, [], report)
        # A node can fail independently in call and teardown. Keep the first
        # and latest report at that level only.
        phases = previous.phase_reports.copy()
        for node, outcomes in failed.items():
            records = phases[node] = phases.get(node, {}).copy()
            for phase in outcomes:
                records[phase] = records.get(phase, [])[:1] + [report]
        return cls(key, sorted(set(previous.nodes) | failed.keys()), previous.report, phases, workers,
                   previous.collected or collected)

    def matches_workers(self, workers: int) -> bool:
        return self.workers <= 1 or self.workers == workers


KnownFailures = list[tuple[str, str, Failure]]


@dataclass
class FailureScope:
    # Reconstruct the original shared key even after another collection
    # replaces the active pass set. Each file can have several input versions.
    files: set[str]
    # A later failure of the same version with a different worker count
    # must not replace the earlier parallel condition.
    entries: dict[tuple[str, str, int], Failure] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {"files": sorted(self.files),
                "entries": [dict(name=name, **vars(item)) for (name, _, _), item in self.entries.items()]}


@dataclass
class Ledger:
    head: str
    shared_key: str
    files: set[str]
    passed: dict[str, str] = field(default_factory=dict)
    failed: dict[str, FailureScope] = field(default_factory=dict)
    rebuild_reason: str | None = None
    selection: dict[str, FileSelection] = field(default_factory=dict)
    env_key: str = ""
    excluded: set[str] = field(default_factory=set)
    sources: dict[str, Any] = field(default_factory=dict)

    def coverage_key(self, name: str, report: str) -> str:
        return json_digest([report, self.shared_key, name, self.passed[name], self.selection[name].nodes])

    def matching_passes(self, inputs: BackendInputs, scope: set[str]) -> set[str]:
        return {name for name in scope & self.passed.keys() if self.passed[name] == inputs.files.get(name)}

    def revoke(self, names: Iterable[str]) -> None:
        for name in names:
            self.passed.pop(name, None)
        for report, source in list(self.sources.items()):
            source["files"] = {name: key for name, key in source["files"].items() if name in self.passed}
            if not source["files"]:
                del self.sources[report]

    def verify_sources(self, needed: set[str], row: dict[str, Any]) -> set[str]:
        """Check each original attempt once and return just the files without evidence."""
        missing = needed.copy()
        reused = {}
        for report, source in self.sources.items():
            names = {name for name in needed.intersection(source["files"])
                     if source["files"][name] == self.coverage_key(name, report)}
            if names and (evidence := Evidence.restore(report, source.get("proof", {}))):
                reused[report] = evidence
                missing.difference_update(names)
        if reused:
            row.update(sources=sorted(reused), reused_evidence=list(reused.values()))
        return missing

    def applicable_failures(self, inputs: BackendInputs, env_key: str, collected_key: str | None = None) -> KnownFailures:
        return [(scope, name, item) for scope, group in self.failed.items()
                if scope == collected_key or scope == inputs.shared_key(group.files, env_key)
                for (name, key, _), item in group.entries.items() if inputs.files.get(name) == key]

    def record_failures(
        self, collection: Ledger, failures: dict[str, dict[str, list[str]]], report: str, workers: int,
    ) -> bool:
        group = self.failed.setdefault(collection.shared_key, FailureScope(set()))
        group.files.update(collection.files)
        first = False
        for name, nodes in failures.items():
            selection = collection.selection[name]
            key = selection.key
            previous = group.entries.get((name, key, workers))
            first |= previous is None or any(
                phase not in previous.phase_reports.get(node, {}) for node in nodes for phase in nodes[node]
            )
            group.entries[name, key, workers] = Failure.record(key, nodes, report, previous, workers, selection.nodes)
        return first

    def referenced_reports(self) -> set[str]:
        if self.passed.keys() != {name for source in self.sources.values() for name in source["files"]}:
            raise ValueError("Cannot identify backend pass sources")
        reports = set(self.sources)
        for group in self.failed.values():
            for item in group.entries.values():
                reports.add(item.report)
                for phases in item.phase_reports.values():
                    for attempts in phases.values():
                        reports.update(attempts)
        return reports

    def close_failure(self, scope: str, name: str, failure: Failure) -> None:
        group = self.failed[scope]
        del group.entries[name, failure.key, failure.workers]
        if not group.entries:
            del self.failed[scope]

    def remember_selection(self, observed: dict[str, FileSelection]) -> None:
        # Verified collection survives execution failures. Missing collectors
        # cannot retire a member or establish its selection for new inputs.
        for name in self.files.intersection(observed):
            if observed[name].nodes:
                self.selection[name] = observed[name]

    def verify_selection(
        self, inputs: BackendInputs, actual: dict[str, FileSelection], targets: tuple[str, ...],
    ) -> None:
        for name in self.files if targets == ("tests/",) else self.files.intersection(targets):
            previous = self.selection[name]
            nodes = actual[name].nodes if name in actual else []
            if previous.key == inputs.files.get(name) and previous.nodes is not None and nodes is not None:
                require_same_nodes(set(previous.nodes), nodes,
                                   f"Pytest selection changed for unchanged {name}")

    def matches_shared_inputs(self, inputs: BackendInputs, env_key: str) -> bool:
        return self.shared_key == inputs.shared_key(self.files, env_key)

    def pending(self, root: Path, inputs: BackendInputs) -> tuple[str, tuple[str, ...]]:
        if self.rebuild_reason:
            return self.rebuild_reason, ("tests/",)
        if not self.files <= inputs.files.keys():
            return "test file set changed", ("tests/",)
        pending = tuple(sorted(name for name in self.files if self.passed.get(name) != inputs.files[name]))
        if self.head != inputs.git.head and self.selection_changed(root, inputs):
            return "backend test inputs changed across HEADs", ("tests/",)
        return ("changed or missing file coverage", pending) if pending else ("all backend files covered", ())

    def selection_changed(self, root: Path, inputs: BackendInputs) -> bool:
        # Local edits can mask a revision change even on a currently covered file.
        head = inputs.git.head
        if not self.head or not head:
            return True
        diff = subprocess.run(
            ["git", "diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames", "-z", self.head, head, "--"],
            cwd=root, env=probe_environment(), stdout=subprocess.PIPE,
        )
        if diff.returncode:
            return True
        dependencies = inputs.dependencies
        records = iter(diff.stdout.split(b"\0")[:-1])
        for metadata, path in zip(records, records, strict=True):
            name = os.fsdecode(path)
            _, mode, _, oid, _ = metadata.decode("ascii").split()
            # The matching selection and shared key already exclude a verified
            # removal. A local restoration or a surviving link still counts.
            if mode == "000000" and name not in inputs.files and name not in dependencies:
                continue
            if name in self.files:
                covered = self.passed.get(name)
            elif inputs.uses_path(name) or name in dependencies:
                # The caller already matched the shared key against this snapshot.
                covered = inputs.files.get(name)
            else:
                continue
            # Committing an already verified regular file retains its selection.
            # Links and non-identical checkout conversions require recollection.
            if mode not in {"100644", "100755"} or covered != f"{mode}:{oid}":
                return True
        return False

    def as_json(self) -> dict[str, Any]:
        return {"version": VERSION, "head": self.head, "shared_key": self.shared_key, "files": sorted(self.files),
                "env_key": self.env_key, "passed": self.passed, "rebuild_reason": self.rebuild_reason,
                "excluded": sorted(self.excluded), "sources": self.sources,
                "selection": {name: vars(value) for name, value in self.selection.items()},
                "failed": {scope: group.as_json() for scope, group in self.failed.items()}}


def read_ledger(path: Path, *, selection_only: bool = False) -> Ledger | None:
    try:
        data = json.loads(path.read_text())
        if (type(data["version"]) is not int or data["version"] not in (3, VERSION)
                or not isinstance(data["shared_key"], str)):
            return None
        head = data["head"]
        if not isinstance(head, str) or head and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            return None
        files = set(data["files"])
        passed = data["passed"]
        if data["version"] == 3:
            # Keep the verified collection and pending failures, never old passes.
            if selection_only and passed:
                return None
            passed = {}
            if data["failed"]:
                entries = [dict(name=name, **item) for name, item in data["failed"].items()]
                data["failed"] = {data["shared_key"]: {"files": data["files"], "entries": entries}}
        failed = {}
        for scope, record in data["failed"].items():
            group = failed[scope] = FailureScope(set(record["files"]))
            for entry in record["entries"]:
                name = entry.pop("name")
                entry.pop("node_reports", None)
                entry.pop("latest_reports", None)
                failure = Failure(**entry)
                identity = (name, failure.key, failure.workers)
                if (name not in group.files or identity in group.entries
                        or failure.collected is not None and (
                            not isinstance(failure.collected, list) or not failure.collected
                            or any(not node.startswith(name + "::") for node in failure.collected))):
                    return None
                group.entries[identity] = failure
            if not group.entries or not all(isinstance(name, str) for name in group.files):
                return None
        active = failed.get(data["shared_key"])
        rebuild = data["rebuild_reason"]
        # A displaced collection can include a confirmed empty file from a
        # cancelled rebuild. Its coverage and rebuild state stay in the ledger.
        if selection_only and (passed or failed or rebuild is not None):
            return None
        selection = {name: FileSelection(**entry) for name, entry in data["selection"].items()}
        excluded = data.get("excluded", [])
        sources = data.get("sources", {}) if data["version"] == VERSION else {}
        if (not files or not isinstance(data["files"], list) or not isinstance(data["env_key"], str)
            or not isinstance(excluded, list) or not all(isinstance(code, str) for code in excluded)
            or rebuild is not None and (not isinstance(rebuild, str) or not rebuild)
            or any(not isinstance(name, str) for name in files)
            or selection.keys() != files
            or any(not isinstance(entry.key, str) or entry.nodes is not None and (
                       not isinstance(entry.nodes, list) or not entry.nodes and not (selection_only or rebuild)
                       or any(not isinstance(node, str) or not node.startswith(name + "::") for node in entry.nodes)
                       or len(set(entry.nodes)) != len(entry.nodes))
                   or name in passed and (entry.key != passed[name] or not entry.nodes)
                   for name, entry in selection.items())
            or not passed.keys() <= files
            or any(not isinstance(source.get("files"), dict) for source in sources.values())
            or active and any(passed.get(name) == key for name, key, _ in active.entries)
            or any(not isinstance(key, str) for key in passed.values())
            or any(not isinstance(failure.key, str) or not isinstance(failure.report, str)
                   or type(failure.workers) is not int or failure.workers < 0
                   or not failure.phase_reports.keys() <= set(failure.nodes)
                   or any(phase not in {"setup", "call", "teardown"} or not isinstance(attempts, list)
                          or not 1 <= len(attempts) <= 2 or not all(isinstance(path, str) for path in attempts)
                          for phases in failure.phase_reports.values() for phase, attempts in phases.items())
                   or not isinstance(failure.nodes, list) or not all(isinstance(node, str) for node in failure.nodes)
                   for group in failed.values() for failure in group.entries.values())):
            return None
        return Ledger(head, data["shared_key"], files, passed, failed, rebuild, selection, data["env_key"],
                      set(excluded), sources)
    except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError):
        return None


def selection_path(directory: Path, record: Ledger) -> Path:
    # Displacing an older ledger must never overwrite a different collection,
    # even if the replacement is subsequently cancelled.
    identity = json_digest([record.shared_key, {name: vars(item) for name, item in record.selection.items()}])
    return directory / f"backend-selection-{json_digest(record.env_key)}-{identity}.json"


def selection_references(directory: Path, env_key: str, active: Ledger | None) -> Iterator[Ledger]:
    """A shared key can match several file versions. Verify each applicable file independently."""
    if active is not None and active.env_key == env_key:
        yield active
    if active is None:
        # A first release can precede creation of the worktree ledger directory.
        try:
            directory.stat()
        except FileNotFoundError:
            return
    prefix = f"backend-selection-{json_digest(env_key)}-"
    # glob suppresses scan errors, which would silently discard required evidence.
    for path in directory.iterdir():
        if not path.name.startswith(prefix) or not path.name.endswith(".json"):
            continue
        observed = read_ledger(path, selection_only=True)
        if observed is None or observed.env_key != env_key or path != selection_path(directory, observed):
            raise ValueError(f"Cannot verify pytest selection snapshot: {path}")
        yield observed
