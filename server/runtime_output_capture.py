"""Capture a safe display string within an ASCII JSON byte budget."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

COMMAND_OUTPUT_BYTES = 8192
COMMAND_OUTPUT_NOTICE = "[输出已缩短：仅保存收到输出的头尾，中间未归档；以下不是完整日志。]\n"
COMMAND_OUTPUT_SEPARATOR = "\n[... 中段已省略 ...]\n"


def is_tool_patch_capture(value: Any) -> bool:
    if not isinstance(value, dict) or not value or value.keys() - {"raw_output", "content"}:
        return False
    for entry in value.values():
        if not isinstance(entry, dict):
            return False
        state = entry.get("state")
        if state in ("absent", "null") and entry.keys() == {"state"}:
            continue
        if entry.keys() != {"state", "received_chars", "omitted_chars"}:
            return False
        received, omitted = entry["received_chars"], entry["omitted_chars"]
        if type(received) is not int or type(omitted) is not int or not 0 <= omitted <= received < 2**53:
            return False
        if state != ("head_tail" if omitted else "inline"):
            return False
    return True


def _output_edge(text: str, budget: int, *, tail: bool = False) -> str:
    """Longest character-boundary edge within an ASCII JSON payload budget."""
    low, high = 0, min(len(text), budget)
    while low < high:
        count = (low + high + 1) // 2
        part = text[-count:] if tail else text[:count]
        if len(json.dumps(part, ensure_ascii=True)) - 2 <= budget:
            low = count
        else:
            high = count - 1
    return (text[-low:] if tail else text[:low]) if low else ""


@dataclass(frozen=True)
class CapturedText:
    body: str
    received: int
    omitted: int = 0
    head_start: int = 0
    head_length: int = 0

    @property
    def metadata(self) -> dict[str, Any]:
        return {"state": "head_tail" if self.omitted else "inline",
                "received_chars": self.received, "omitted_chars": self.omitted}

    def fit(self, budget: int, *, inline_notice: bool = True) -> CapturedText:
        # A decoded character costs at least one byte. Only serialize it
        # whole if it can fit; each later search is budget-bounded.
        if not self.omitted and self.received <= budget - 2 and len(json.dumps(self.body)) <= budget:
            return self
        notice, separator = (COMMAND_OUTPUT_NOTICE, COMMAND_OUTPUT_SEPARATOR) if inline_notice else ("", "…")
        payload = budget - len(json.dumps(notice + separator))
        if payload < 0:
            if inline_notice:
                raise ValueError("Output capture budget cannot fit its notice")
            return CapturedText("", self.received, self.received)
        # A new field can borrow a captured value with a smaller allowance.
        # Only the original text edges count toward its retained characters.
        if self.omitted:
            tail_length = self.received - self.omitted - self.head_length
            first = self.body[self.head_start:self.head_start + self.head_length]
            last = self.body[-tail_length:] if tail_length else ""
        else:
            first = last = self.body
        head = _output_edge(first, payload // 2)
        tail = _output_edge(last, payload - payload // 2, tail=True)
        return CapturedText(notice + head + separator + tail, self.received, self.received - len(head) - len(tail),
                            len(notice), len(head))


def capture_bounded_text(
    fields: Mapping[str, Any], field: str, *, budget: int = COMMAND_OUTPUT_BYTES,
) -> tuple[str, dict[str, Any]]:
    if field not in fields:
        return "", {"state": "absent"}
    text = fields[field]
    if text is None:
        return "", {"state": "null"}
    captured = CapturedText(text, len(text)).fit(budget)
    return captured.body, captured.metadata
