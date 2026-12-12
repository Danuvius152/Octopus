"""Persisted delegation snapshots shared by restoration and offline verification."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

TerminalDisposition = Literal[
    "accepted", "duplicate", "steered", "closed", "unbound", "unavailable", "not_replayed", "stopped", "unknown",
]
LEGACY_RELAY_FIELDS = {"awaiting_sub_relay", "deferred_request_id"}


class PersistedRound(BaseModel):
    """The current round storage contract, validated before restoring identity."""

    model_config = ConfigDict(strict=True, extra="forbid")

    work_id: str = Field(min_length=1)
    parent_work_id: str | None
    target_agent_name: str
    request: str
    created_at: str
    state: Literal["running", "completed", "failed", "cancelled", "interrupted"]
    finished_at: str | None
    error: str | None
    child_work_ids: list[str] = Field(default_factory=list)
    candidate_request_id: str | None = None
    terminal_disposition: TerminalDisposition | None
    terminal_delivery_error: str | None
    knowledge_context: str | None = None
    human_caller: bool = False
    review_ticket_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="before")
    @classmethod
    def retire_legacy_relay_markers(cls, value):
        # Existing snapshots have these two markers. Read them only to retire
        # their representation; they never prove consumption or a final result.
        if isinstance(value, dict) and "candidate_request_id" not in value:
            return {key: field for key, field in value.items()
                    if key not in LEGACY_RELAY_FIELDS}
        return value
