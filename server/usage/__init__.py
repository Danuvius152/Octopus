"""Personal model usage from bound, incremental observations."""
from dataclasses import dataclass
from typing import Literal

type ObservationUnit = Literal["response", "result", "prompt", "turn", "gap"]

# Closed vocabulary for non-billable observations. Never expose provider
# messages or protocol values as explanations in the personal report.
COLLECTION_ISSUES = {
    "unverified_version": "Prompt usage is unverified for this AGY version.",
    "missing_usage": "AGY did not report prompt usage.",
    "invalid_usage": "AGY returned invalid or conflicting prompt counts.",
    "incomplete_prompt": "AGY prompt collection ended without complete evidence.",
    "ambiguous_prompt": "AGY prompt usage could not be isolated after compaction.",
}


@dataclass(frozen=True)
class UsageGroup[T]:
    """One result, admitted as a whole. Item identities are local to this group."""
    identity: tuple[str, ...]
    items: tuple[T, ...]


def count(value: object) -> int | None:
    """Only non-negative integers that fit SQLite INTEGER can enter a batch."""
    return value if type(value) is int and 0 <= value < 2**63 else None


def cache_conflict(inputs: int | None, reads: int | None, writes: int | None) -> bool:
    """Known disjoint cache counts give a lower bound even if one is missing."""
    return inputs is not None and (reads or 0) + (writes or 0) > inputs
