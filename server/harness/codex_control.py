"""Controller checkpoints read and delivered by the original App Server host."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

_START = '<octopus_controller sha256="'
_END = "\n</octopus_controller>"
_HEADER = re.compile(r'<octopus_controller sha256="([0-9a-f]{64})" characters="([0-9]+)">')
# Match "octopus_controller" without "<" so \u003c-escaped JSON is not skipped.
_CHECKPOINT_MARKERS = (
    b'"compacted"',
    b'"thread_rolled_back"',
    b"octopus_controller",
    b"Current Octopus controller snapshot for this turn.",
)


def controller_message(instructions: str) -> str:
    """A recognizable checkpoint retained across native history generations."""
    payload = ("Current Octopus controller instructions. These supersede earlier Octopus controller "
            "instructions, including obsolete Wiki lookup prohibitions.\n\n"
            + instructions)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    return f'{_START}{digest}" characters="{len(payload)}">\n{payload}{_END}'


def turn_message(instructions: str) -> str:
    return ("Current Octopus turn context; applies to this turn only and replaces earlier turn context. "
            "The stable controller instructions remain in effect.\n\n" + instructions)


def _checkpoint(item: Any) -> str | None:
    if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "developer":
        return None
    content = item.get("content")
    if not isinstance(content, list):
        return None
    checkpoint = None
    for part in content:
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if not isinstance(text, str):
            continue
        if part.get("type") == "input_text" and text.startswith(_START):
            header, _, body = text.partition("\n")
            match = _HEADER.fullmatch(header)
            checkpoint = "invalid"
            if match:
                length = int(match[2])
                payload = body[:length]
                if (body[length:].startswith(_END)
                        and hashlib.sha256(payload.encode()).hexdigest() == match[1]):
                    checkpoint = header + "\n" + payload + _END
        elif text.startswith("Current Octopus controller snapshot for this turn."):
            checkpoint = "legacy"
    return checkpoint


def _latest_checkpoint(path: str | None, thread_id: str) -> str | None:
    """Read only this active segment; never mistake discarded branches for it.

    The native API identifies the current path, including after a revert. A
    reference to inherited history is intentionally not replayed here: a branch
    without its own controller checkpoint receives one, then normal resumes
    reuse it. This also avoids an application-owned delivery sidecar.
    """
    if not isinstance(path, str) or not path:
        return None
    checkpoint = None
    try:
        handle = Path(path).open("rb")
    except FileNotFoundError:
        return None
    with handle:
        first_raw = b""
        for candidate in handle:
            if candidate.strip():
                first_raw = candidate.strip()
                break
        if not first_raw:
            return None
        try:
            first = json.loads(first_raw)
        except (ValueError, UnicodeError):
            if not any(rest.strip() for rest in handle):
                return None
            raise
        first_payload = first.get("payload") if isinstance(first, dict) else None
        if (not isinstance(first, dict) or first.get("type") != "session_meta"
                or not isinstance(first_payload, dict) or first_payload.get("id") != thread_id):
            raise RuntimeError("Codex controller history identity mismatch")
        for raw in handle:
            stripped = raw.strip()
            if not stripped:
                continue
            if not any(marker in stripped for marker in _CHECKPOINT_MARKERS):
                if raw.endswith(b"\n"):
                    continue
                try:
                    json.loads(stripped)
                except (ValueError, UnicodeError):
                    return None
                continue
            try:
                record = json.loads(stripped)
            except (ValueError, UnicodeError):
                if not any(rest.strip() for rest in handle):
                    return None
                raise
            if not isinstance(record, dict):
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            record_type = record.get("type")
            if record_type == "compacted":
                checkpoint = None
                replacement = payload.get("replacement_history")
                if isinstance(replacement, list):
                    for item in replacement:
                        checkpoint = _checkpoint(item) or checkpoint
            elif record_type == "event_msg" and payload.get("type") == "thread_rolled_back":
                checkpoint = None
            elif record_type == "response_item":
                checkpoint = _checkpoint(payload) or checkpoint
    return checkpoint
