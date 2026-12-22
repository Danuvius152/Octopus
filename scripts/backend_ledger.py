"""Worktree-local whole-gate coverage index for formal offline backend runs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backend_inputs import BackendInputs, json_digest
from .check_evidence import Evidence

WHOLE_GATE_VERSION = 5


@dataclass(frozen=True)
class WholeGatePass:
    """Single latest complete, all-green offline backend pytest run."""

    head: str
    inputs_sha256: str
    env_key: str
    capabilities: dict[str, bool]
    files: tuple[str, ...]
    nodes: int
    report: str
    proof: dict[str, Any]
    counts: dict[str, int] | None = None

    def matches(self, inputs: BackendInputs, env_key: str, capabilities: dict[str, bool]) -> tuple[bool, str]:
        if self.env_key != env_key:
            return False, "backend environment changed"
        if self.capabilities != capabilities:
            return False, "pytest capabilities changed"
        if self.inputs_sha256 != json_digest(inputs.files):
            return False, "backend inputs changed"
        return True, "all backend inputs covered"

    def restore_evidence(self) -> Evidence | None:
        return Evidence.restore(self.report, self.proof)

    def as_json(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "version": WHOLE_GATE_VERSION,
            "head": self.head,
            "inputs_sha256": self.inputs_sha256,
            "env_key": self.env_key,
            "capabilities": dict(sorted(self.capabilities.items())),
            "files": list(self.files),
            "nodes": self.nodes,
            "report": self.report,
            "proof": self.proof,
        }
        if self.counts is not None:
            record["counts"] = dict(self.counts)
        return record


def parse_whole_gate_pass(data: object) -> WholeGatePass | None:
    """Validate a decoded whole-gate pass record."""
    try:
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != WHOLE_GATE_VERSION:
            return None
        head = data["head"]
        inputs_sha256 = data["inputs_sha256"]
        env_key = data["env_key"]
        capabilities = data["capabilities"]
        files = data["files"]
        nodes = data["nodes"]
        report = data["report"]
        proof = data["proof"]
        counts = data.get("counts")
        if (not isinstance(head, str) or head and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head)
                or not isinstance(inputs_sha256, str) or not inputs_sha256
                or not isinstance(env_key, str) or not env_key
                or not isinstance(report, str) or not report
                or not isinstance(capabilities, dict)
                or any(not isinstance(k, str) or type(v) is not bool for k, v in capabilities.items())
                or not isinstance(files, list) or not files
                or any(not isinstance(name, str) or not name for name in files)
                or len(set(files)) != len(files)
                or type(nodes) is not int or nodes <= 0
                or not isinstance(proof, dict)):
            return None
        parsed_counts: dict[str, int] | None = None
        if counts is not None:
            if (not isinstance(counts, dict)
                    or any(not isinstance(k, str) or type(v) is not int or v < 0 for k, v in counts.items())):
                return None
            parsed_counts = dict(counts)
        return WholeGatePass(
            head=head,
            inputs_sha256=inputs_sha256,
            env_key=env_key,
            capabilities=dict(capabilities),
            files=tuple(files),
            nodes=nodes,
            report=report,
            proof=proof,
            counts=parsed_counts,
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def read_whole_gate_pass(path: Path) -> WholeGatePass | None:
    """Read the whole-gate pass index. Missing, legacy or corrupt files return None."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return parse_whole_gate_pass(data)
