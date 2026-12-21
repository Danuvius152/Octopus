"""SessionOwner's single open ACP root block and last durable boundary."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..browser_messages import root_text_range, saved_root_block, text_preview
from ..models import (
    MessageContent,
    RootTextBlock,
    RootTextCommit,
    RootTextPreview,
    RootTextRange,
)

_PREFIX_BYTES = 64 * 1024


@dataclass
class RootTextStream:
    # The ordered reader awaits each commit before admitting the next block.
    # Keep only its watermark across retirement for concurrent history reads.
    committed: RootTextCommit | None = None
    block: RootTextBlock | None = None
    end: int = 0
    prefix: bytearray = field(default_factory=bytearray, repr=False)

    def open(self, request_id: str, attempt_id: str) -> RootTextBlock:
        if self.block is None or self.block.attempt_id != attempt_id or self.block.request_id != request_id:
            self.retire()
            last = self.committed
            number = last.block_seq + 1 if last and (last.request_id, last.attempt_id) == (request_id, attempt_id) else 0
            self.block = RootTextBlock(request_id=request_id, attempt_id=attempt_id, block_seq=number)
        return self.block

    def append(self, text: str, *, visible: bool) -> None:
        data = text.encode()
        self.end += len(data)
        if visible and len(self.prefix) < _PREFIX_BYTES:
            self.prefix.extend(data[:_PREFIX_BYTES - len(self.prefix)])

    def tag_delta(self, frame: dict[str, Any]) -> None:
        if self.block and (frame.get("runtime_metadata") or {}).get("attempt_id") == self.block.attempt_id:
            size = len(frame["content"].encode())
            frame["root_text"] = RootTextRange(**self.block.model_dump(), start=self.end - size, end=self.end,
                                                prefix_bytes=size, truncated=False).model_dump()

    def snapshot(self) -> RootTextPreview | None:
        if self.block is None or not self.prefix:
            return None
        # The byte cap can bisect only the last scalar. Apply the browser's
        # separate JSON budget once, on read, never on every token.
        prefix = self.prefix.decode(errors="ignore")
        omitted = self.end > len(self.prefix)
        visible = text_preview(prefix, _PREFIX_BYTES, omitted=omitted)
        return RootTextPreview(content=visible, root_text=root_text_range(
            self.block, visible, start=0, end=self.end, truncated=omitted or visible != prefix,
        ))

    def commit(self, block: RootTextBlock, seq: int) -> None:
        self.committed = RootTextCommit(**block.model_dump(), committed_seq=seq)
        self.retire()

    def missed_commit(self, before: tuple[RootTextBlock | None, RootTextCommit | None], rows: Sequence[MessageContent]) -> bool:
        opened, committed = before
        last = self.committed
        # An unchanged open slot proves that only its prefix could grow.
        # Retirement alone does not advance the commit watermark either.
        if (opened is not None and self.block is opened) or last is None or last is committed:
            return False
        # The original block can have retired or been followed by several
        # others. Only the newest commit must be in the newest-first window.
        expected = RootTextBlock.model_validate(last.model_dump())
        for row in reversed(rows):
            if row.seq == last.committed_seq:
                return saved_root_block(row) != expected
        return True

    def retire(self) -> None:
        self.block = None
        self.end = 0
        self.prefix.clear()
