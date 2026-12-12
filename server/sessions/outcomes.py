"""Turning a failed turn into something the user can act on.

One slice of `SessionManager`, which was a single 4,017-line class with 84
methods (docs/post-mortems/2026-09-25-polish-pass.md). Split by responsibility; the
methods are unchanged and still reached through one `session_manager` object,
so no call site moved.
"""

from __future__ import annotations

from typing import Any

from ..credential_use import CredentialUse
from ..harness import get_harness
from ..models import IdlePolicySource, TurnWatchdogTimeout, WatchdogReason
from .base import (
    Session,
    SessionManagerBase,
)


class OutcomesMixin(SessionManagerBase):


    async def _surface_turn_timeout(
        self, session: Session, *, reason: WatchdogReason, limit: int, backend: str, retries: int = 0,
        idle_policy_source: IdlePolicySource | None = None,
    ) -> dict[str, Any]:
        """Build the failure explanation for a watchdog-stopped turn
        (turn-safety.md §3)."""
        display = self._BACKEND_DISPLAY.get(backend, backend)
        if reason == "idle":
            source = f" ({idle_policy_source} policy)" if idle_policy_source else ""
            human = (
                f"This turn reached its idle limit after {limit}s without validated activity from {display}{source}."
            )
            if retries:
                human += f" Automatic recovery stopped after {retries} retries."
        else:
            human = f"This turn reached the {limit}s maximum duration."
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "turn_timeout",
            "watchdog": TurnWatchdogTimeout(reason=reason, limit_seconds=limit, idle_policy_source=idle_policy_source),
        }
        return event

    async def _surface_idle_retry(
        self, session: Session, *, limit: int, attempt: int, max_attempts: int
    ) -> dict[str, Any]:
        return await self._recovery_frame(
            session, code="turn_timeout_retry",
            message=f"No validated backend activity for {limit}s — automatically continuing",
            attempt=attempt, maximum=max_attempts,
        )

    async def _surface_auth_expiry(
        self, session: Session, *, cred_id: str | None, backend: str,
        use: CredentialUse | None = None,
    ) -> dict[str, Any]:
        """Flag the bound credential needs_reconnect (if any) and build the
        re-authorize chat event for a mid-turn 401 (harness-credential-reauth.md
        §4). The logical outcome includes this explanation and additionally
        carries `code`/`credential_id`/`backend` so the client can refresh the
        sidebar and light up the re-auth badge.
        """
        if get_harness(backend).profile.credential_style == "host_native":
            return {"type": "error", "session_id": session.id, "backend": backend, "code": "auth_error",
                    "message": "Sign in to Antigravity by running agy as the account that runs the Octopus service."}
        disposition = "unattributed"
        if (self.db is not None and use is not None and use.credential_id == cred_id
                and use.user_id == session.user_id and use.backend == backend):
            disposition = await self.db.reject_credential_use(use)
        display = self._BACKEND_DISPLAY.get(backend, backend)
        if disposition == "applied":
            human = (
                f"Authentication failed (401) for the {display} credential"
                ". The current sign-in was rejected — "
                "re-authorize it in the Harness section of the sidebar, then "
                "resend your message."
            )
        elif disposition == "obsolete":
            human = f"Authentication failed for the {display} authorization used by this request. The credential has since changed."
        elif disposition == "gone":
            human = f"Authentication failed for the {display} authorization used by this request. Its credential or account is no longer available."
        else:
            human = (
                f"Authentication failed for {display}. The authorization used by the CLI "
                "could not be identified; the current sign-in was left unchanged."
            )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "auth_expired" if disposition == "applied" else "auth_failed",
            "auth_disposition": disposition,
            "credential_id": cred_id,
            "backend": backend,
        }
        return event

    async def _surface_stale_session(
        self, session: Session, *, backend: str, replayed: int = 0, omitted: int = 0
    ) -> dict[str, Any]:
        """Persist + return the marker for a dropped resume id.

        Worth saying out loud rather than hiding: the engine lost its copy of
        the conversation, and what it sees this turn is a replay of ours —
        recent messages only, and tool results as summaries rather than live
        state. Silently continuing would leave the user guessing why the
        agent's recall suddenly got shallower."""
        if replayed:
            human = (
                f"({backend} lost this conversation's history — replaying the "
                f"last {replayed} message(s) from Octopus so it can continue"
            )
            human += f"; {omitted} earlier one(s) omitted)" if omitted else ")"
        else:
            human = (
                f"({backend} lost this conversation's history and there was "
                f"nothing to replay — starting a fresh engine session)"
            )
        return await self._recovery_frame(session, code="stale_session", message=human)

    async def _surface_transient_retry(
        self, session: Session, *, attempt: int, max_attempts: int, delay: float
    ) -> dict[str, Any]:
        """Persist + return a discreet marker that the turn hit a transient
        backend error and is being retried (harness-transient-retry.md §4), so
        the delay isn't a silent stall. Mirrors the premature-exit marker."""
        human = (
            f"(transient backend error — retrying in {delay:.0f}s, "
            f"attempt {attempt}/{max_attempts})"
        )
        return await self._recovery_frame(
            session, code="transient_retry", message=human,
            attempt=attempt, maximum=max_attempts, delay=delay,
        )

    async def _surface_transient_exhausted(
        self, session: Session, *, backend: str, attempts: int
    ) -> dict[str, Any]:
        """Build a clear failure explanation once transient retries are exhausted,
        so a provider-side blip doesn't read as a silent failure of the user's
        request (harness-transient-retry.md §4)."""
        display = self._BACKEND_DISPLAY.get(backend, backend)
        if attempts > 0:
            tail = (
                f"kept failing with a transient error after {attempts} "
                f"{'retry' if attempts == 1 else 'retries'}"
            )
        else:
            tail = "hit a transient error mid-turn and couldn't be safely resumed"
        human = (
            f"The {display} backend {tail}. This is a provider-side issue, not "
            "your request — please try again in a moment."
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "transient_exhausted",
        }
        return event
