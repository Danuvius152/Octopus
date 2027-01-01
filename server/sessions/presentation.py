"""Pure session summaries shared by live and archived response readers."""

from __future__ import annotations

from typing import Any

from ..harness import RunConfig, get_harness
from ..models import SessionInfo, SessionStatus
from .base import Session, fork_info_fields


def session_info(
    source: Session | dict[str, Any], message_count: int | None = None,
    archived: bool = False, *, transcript_integrity: str | None = None, has_inputs: bool | None = None,
) -> SessionInfo:
    """Assemble fields only. Detail counts and integrity take precedence over
    cached live summaries. This never queries storage or mutates a session.
    """
    get = source.get if isinstance(source, dict) else lambda name, default=None: getattr(source, name, default)
    backend = get("backend") or "claude-code"
    count = message_count if message_count is not None else get("_message_count", 0)
    try:
        config = RunConfig()
        profile = get_harness(backend).runtime_profile(config)
        can_steer = profile.can_steer and not profile.session_scoped_steering
        can_observe_context, supports_compact = profile.can_observe_context, profile.can_compact
    except ValueError:
        can_steer = can_observe_context = supports_compact = False
    snapshot = get("_dispatch_projection") if not archived else None
    action = snapshot["input_action"] if snapshot else "send"
    if snapshot and (snapshot["active_request_id"] is not None or action != "send"):
        can_steer = action == "steer"
    held = getattr(get("_run"), "backend", None)
    unavailable_environment = held is not None and not getattr(held, "can_compact", True)
    compact_reason = ("This runtime does not support native compaction." if not supports_compact else
                      "Archived conversations are read-only." if archived else
                      "This native environment does not advertise compaction." if unavailable_environment else
                      None if get("_pending_input_history") else
                      "No resumable native history is available to compact." if not get("claude_session_id") or get("fork_needs_replay") else None)
    return SessionInfo.model_validate({
        "id": get("id"), "name": get("name"), "working_dir": get("working_dir"),
        "status": SessionStatus.idle if archived else get("status"), "created_at": get("created_at"),
        "message_count": count,
        "transcript_integrity": transcript_integrity if transcript_integrity is not None else get("_transcript_integrity", "ok"),
        "claude_session_id": get("claude_session_id"), "credential_id": get("credential_id"),
        "agent_id": get("agent_id"), "origin": get("origin") or "user", "backend": backend,
        "defaults_source": get("defaults_source", "agent"),
        "configuration_version": get("configuration_version"),
        "has_inputs": bool(count or get("claude_session_id") or get("has_inputs") or has_inputs),
        "model": get("model"), "reasoning_effort": get("reasoning_effort"), "service_tier": get("service_tier"),
        "parent_session_id": get("parent_session_id"), "delegation_request": get("delegation_request"),
        "app_id": get("app_id"), "archived": archived, "can_steer": can_steer, "input_action": action,
        "input_reason": snapshot.get("input_reason") if snapshot else None,
        "can_observe_context": can_observe_context, "can_compact": compact_reason is None,
        "compact_unavailable_reason": compact_reason,
        **fork_info_fields(
            backend=backend, forked_from_session_id=get("forked_from_session_id"),
            fork_after_seq=get("fork_after_seq"), fork_metadata=get("fork_metadata"),
            fork_revert_record=get("fork_revert_record"),
        ),
    })
