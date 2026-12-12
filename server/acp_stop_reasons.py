"""ACP prompt dispositions shared by live I/O and saved evidence readers."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class AcpPromptStop:
    status: Literal["completed", "failed", "interrupted"]
    accepts_uncontested_input: bool

    @property
    def can_produce_answer(self) -> bool:
        return self.status == "completed"

    def allows_saved_native_status(self, status: str | None) -> bool:
        # Older records may omit the status. Collection or installation can
        # fail after the provider finishes responding.
        return status in (None, self.status) or (self.can_produce_answer and status == "failed")


# Each legal prompt result can enter retirement audit. Association, observation
# and settled effects are proved separately. A refusal can acknowledge a sole
# opening, but overlap and history installation need independent evidence.
_PROMPT_STOPS: dict[str, AcpPromptStop] = {
    "end_turn": AcpPromptStop("completed", True),
    "max_tokens": AcpPromptStop("failed", True),
    "max_turn_requests": AcpPromptStop("failed", True),
    "refusal": AcpPromptStop("failed", True),
    "cancelled": AcpPromptStop("interrupted", False),
}
PROMPT_STOP_REASONS = tuple(_PROMPT_STOPS)


def acp_prompt_stop(reason: object) -> AcpPromptStop | None:
    return _PROMPT_STOPS.get(reason) if isinstance(reason, str) else None


# Child status additionally requires a matching observation of that work.
# "error" is a child extension, not an ACP prompt stop reason.
ACP_CHILD_STOP_STATUS: dict[str, Literal["completed", "cancelled", "failed"]] = {
    "end_turn": "completed",
    "cancelled": "cancelled",
    "error": "failed",
    **{reason: "failed" for reason, stop in _PROMPT_STOPS.items() if stop.status == "failed"},
}
