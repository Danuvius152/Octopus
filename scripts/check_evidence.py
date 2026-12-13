"""Original reports shared by formal gate passes in one worktree."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backend_inputs import json_digest, metadata_identity


def stable_bytes(path: Path, *, sync: bool = False) -> tuple[bytes, list[int]]:
    before = metadata_identity(path)
    if sync:
        with path.open("rb") as stream:
            data = stream.read()
            os.fsync(stream.fileno())
    else:
        data = path.read_bytes()
    if before != metadata_identity(path):
        raise ValueError(f"Report changed while reading: {path}")
    return data, before


def fingerprint(data: bytes) -> list[Any]:
    return [len(data), hashlib.sha256(data).hexdigest()]


@dataclass
class Evidence:
    report: str
    artifacts: dict[str, list[Any]] = field(default_factory=dict)
    settled: str = ""
    identities: dict[Path, list[int]] = field(default_factory=dict)

    def settled_digest(self, row: dict[str, Any]) -> str:
        # Other gates can finish later. Cache warnings follow settlement.
        fields = {k: v for k, v in row.items() if k != "cache_warning"}
        return json_digest([fields, self.artifacts])

    def read(self, path: Path, *, sync: bool = False) -> bytes:
        """Fingerprint exactly the bytes handed to the native parser."""
        data, self.identities[path] = stable_bytes(path, sync=sync)
        self.artifacts[str(path)] = fingerprint(data)
        return data

    def confirm(self, timing: tuple[Path, ...] = ()) -> str | None:
        # A repeated final probe only reads files whose metadata changed.
        warning = None
        for name, expected in self.artifacts.items():
            path = Path(name)
            try:
                if self.identities.get(path) == metadata_identity(path):
                    continue
                data, identity = stable_bytes(path)
                if fingerprint(data) != expected:
                    raise ValueError(f"Native report changed: {path}")
                self.identities[path] = identity
            except (OSError, ValueError):
                if path not in timing:
                    raise
                warning = f"Pytest phase timing is incomplete: {path}"
        if not self.settled:
            return warning
        receipt = Path(self.report).with_name("results.json")
        if self.identities.get(receipt) == metadata_identity(receipt):
            return warning
        data, identity = stable_bytes(receipt)
        result = json.loads(data)
        [row] = [gate for gate in result["gates"] if gate["report"] == self.report]
        if (result["format_version"] != 3 or not (row.get("settled") or result["state"] == "complete")
                or self.settled_digest(row) != self.settled):
            raise ValueError(f"Settled result changed: {receipt}")
        self.identities[receipt] = identity
        return warning

    def proof(self, row: dict[str, Any]) -> dict[str, Any]:
        self.settled = self.settled_digest(row)
        self.confirm()
        return {"artifacts": self.artifacts, "settled": self.settled}

    @classmethod
    def restore(cls, report: str, proof: dict[str, Any]) -> Evidence | None:
        try:
            source = cls(report, proof["artifacts"], proof["settled"])
            if not source.settled or report not in source.artifacts:
                return None
            source.confirm()
            return source
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None
