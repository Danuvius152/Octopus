"""Worktree-local coverage from completed formal backend runs."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backend_inputs import BackendInputs

VERSION = 2


@dataclass(frozen=True)
class Failure:
    key: str
    nodes: list[str]
    report: str


@dataclass
class Ledger:
    head: str
    shared_key: str
    files: set[str]
    passed: dict[str, str] = field(default_factory=dict)
    failed: dict[str, Failure] = field(default_factory=dict)

    def matches_shared_inputs(self, inputs: BackendInputs, env_key: str) -> bool:
        return self.shared_key == inputs.shared_key(self.files, env_key)

    def pending(self, root: Path, inputs: BackendInputs) -> tuple[str, tuple[str, ...]]:
        if not self.files <= inputs.files.keys():
            return "test file set changed", ("tests/",)
        pending = tuple(sorted(name for name in self.files if self.passed.get(name) != inputs.files[name]))
        git = inputs.git
        if pending and self.head != git.head and not (git.staged or git.unstaged or git.untracked):
            # A clean revision switch forces full collection if it changed an
            # otherwise independently reusable file. Unrelated HEAD changes
            # can retain prior coverage and retry only unresolved files.
            if not self.head or not git.head or subprocess.run(
                ["git", "--literal-pathspecs", "diff", "--no-ext-diff", "--quiet", self.head, git.head, "--", *pending],
                cwd=root,
            ).returncode:
                return "backend test inputs changed across HEADs", ("tests/",)
        return ("changed or missing file coverage", pending) if pending else ("all backend files covered", ())

    def as_json(self) -> dict[str, Any]:
        return {"version": VERSION, "head": self.head, "shared_key": self.shared_key, "files": sorted(self.files),
                "passed": self.passed,
                "failed": {name: vars(failure) for name, failure in self.failed.items()}}


def read_ledger(path: Path) -> Ledger | None:
    try:
        data = json.loads(path.read_text())
        if type(data["version"]) is not int or data["version"] != VERSION or not isinstance(data["shared_key"], str):
            return None
        head = data["head"]
        if not isinstance(head, str) or head and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            return None
        files = set(data["files"])
        passed = data["passed"]
        failed = {name: Failure(**failure) for name, failure in data["failed"].items()}
        if (not files or not isinstance(data["files"], list)
            or any(not isinstance(name, str) for name in files)
            or not (passed.keys() | failed.keys()) <= files or not passed.keys().isdisjoint(failed)
            or any(not isinstance(key, str) for key in passed.values())
            or any(not isinstance(failure.key, str) or not isinstance(failure.report, str)
                   or not isinstance(failure.nodes, list) or not all(isinstance(node, str) for node in failure.nodes)
                   for failure in failed.values())):
            return None
        return Ledger(head, data["shared_key"], files, passed, failed)
    except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError):
        return None
