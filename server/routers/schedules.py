from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..auth import verify_token
from ..db.base import DatabaseBusy
from ..db.schedules import (
    ScheduleCancellationBusy,
    ScheduleChangedError,
    ScheduleFire,
    ScheduleNotFound,
)
from ..deps import CurrentUser, ScopeUser, SessionMgr
from ..knowledge import (
    AdmittedRequest,
    KnowledgeContext,
    RequestingWorkClosedError,
    capture,
    decode_context,
    derive,
    encode,
    for_account,
    revise,
)
from ..models import (
    AgentScheduleRequest,
    CancelScheduleFireRequest,
    CreateScheduleRequest,
    ScheduleInfo,
    UpdateScheduleRequest,
)
from ..schedule_ai import (
    ScheduleParseError,
    build_explicit_schedule,
    recurrence_label_for,
)
from ..schedule_targets import ScheduleTargetError, resolve_schedule_target
from ..sessions import SessionManager

router = APIRouter(prefix="/api/schedules", tags=["schedules"])

# Session-scoped schedule routes (`/api/sessions/{sid}/schedules`), the
# surface the `schedule` MCP server calls from inside a turn
# (schedule-tool.md §4). Separate router, same module: the scoping rule —
# an agent sees and touches only its own schedules — is derived from the
# session, but everything below it is the same create/update/delete code
# the `/api/schedules` routes use.
session_router = APIRouter(prefix="/api/sessions", tags=["schedules"])

if TYPE_CHECKING:  # annotations only, so no import cycle at runtime
    from ..database import Database
    from ..scheduler import ScheduleRunner

# Injected at startup via app.state
_db: Database | None = None
_runner: ScheduleRunner | None = None


def _get_db():
    assert _db is not None
    return _db


def _get_runner():
    assert _runner is not None
    return _runner


def to_schedule_info(row: dict) -> ScheduleInfo:
    """Project the definition and the Runner's actual next fire separately."""
    next_run_at = None
    if _runner is not None:
        next_run_at = _runner.next_run_at(row["id"])
    return ScheduleInfo(
        **{
            **row,
            "recurrence_label": recurrence_label_for(row),
            "next_run_at": next_run_at,
            "active_reconciliation_pending": _runner is not None and _runner.fire_reconciliation_pending(row),
        }
    )


def schedule_edit(request: Request, session_manager: SessionManager, prompt: str, *,
                  user_id: str | None, selected: str | None = None,
                  session_id: str | None = None) -> tuple[AdmittedRequest, bool]:
    """Capture authentication before awaiting any plan/target lookup."""
    from ..mcp_identity import verify
    from .applications import _presented_token

    scope = verify(_presented_token(request))
    if scope is not None:
        session = session_manager.get_session(scope.session_id, user_id)
        if session is None:
            raise HTTPException(404, "Requesting session not found")
        try:
            return capture(session, scope, prompt=prompt, selected=selected), False
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
    context = for_account(session_id=session_id or f"definition:{uuid.uuid4().hex}",
                          request_id=uuid.uuid4().hex, user_id=user_id, prompt=prompt, selected=selected)
    return AdmittedRequest(context.origin, context), True


def revise_schedule(existing: dict, req: UpdateScheduleRequest, edit: AdmittedRequest, human: bool) -> dict:
    """Both PATCH adapters use the same update and knowledge contract."""
    updates = schedule_updates(existing, req)
    if not req.model_fields_set:
        return updates
    changes = {key: value for key, value in req.model_dump(exclude_unset=True).items()
               if value is not None or key == "wiki_mode"}
    context = revise(decode_context(existing.get("knowledge_context")), edit, changes,
                     human=human, definition_prompt=existing["prompt"])
    updates.update(wiki_mode=context.mode, knowledge_context=encode(context))
    return updates


async def create_schedule_for_agent(
    agent_id: str,
    name: str | None,
    prompt: str,
    *,
    interval_seconds: int | None = None,
    cron: str | None = None,
    tz: str | None = None,
    origin_session_id: str | None = None,
    run_at: str | None = None,
    wiki_mode: str | None = None,
    knowledge_context: KnowledgeContext | None = None,
    requesting: AdmittedRequest | None = None,
) -> dict:
    """Persist a schedule owned by `agent_id` and register its job. Recurrence
    is one of `interval_seconds`, `cron` (+`timezone`), or `run_at` (ISO
    datetime, fires once and auto-deletes). Shared by the standalone
    `/api/schedules` route, the agent-scoped `/api/agents/{id}/schedules`
    route, and the natural-language `from_text` route. `origin_session_id` (the
    session the command was issued from) makes each fire append into that
    conversation instead of a throwaway session."""
    agent = await validate_schedule_target(agent_id, origin_session_id)
    try:
        parsed = build_explicit_schedule(
            prompt=prompt, name=name, interval_seconds=interval_seconds,
            cron=cron, run_at=run_at, tz=tz,
        )
    except ScheduleParseError as exc:
        raise HTTPException(422, str(exc)) from exc
    name, prompt = parsed.name, parsed.prompt
    interval_seconds, cron, run_at, tz = parsed.interval_seconds, parsed.cron, parsed.run_at, parsed.timezone
    schedule_id = uuid.uuid4().hex[:12]
    if knowledge_context is None:
        # Internal creation is a separately trusted entry, never a lookup of
        # the latest turn in origin_session_id.
        knowledge_context = for_account(
            session_id=origin_session_id or f"definition:{schedule_id}", request_id=uuid.uuid4().hex,
            user_id=agent["user_id"], prompt=prompt, selected=wiki_mode,
        )
    if knowledge_context.origin.user_id != agent["user_id"]:
        raise HTTPException(403, "Schedule knowledge belongs to another account")
    wiki_mode = knowledge_context.mode
    now = datetime.now(UTC).isoformat()
    row = {
        "id": schedule_id,
        "agent_id": agent_id,
        "origin_session_id": origin_session_id,
        "name": name,
        "prompt": prompt,
        "interval_seconds": interval_seconds,
        "cron": cron,
        "timezone": tz,
        "recurrence_label": parsed.recurrence_label,
        "enabled": True,
        "created_at": now,
        "run_at": run_at,
        "wiki_mode": wiki_mode,
        "knowledge_context": encode(knowledge_context),
    }
    try:
        await _get_runner().create(
            schedule_id=schedule_id,
            agent_id=agent_id,
            name=name,
            prompt=prompt,
            created_at=now,
            interval_seconds=interval_seconds,
            cron=cron,
            timezone=tz,
            recurrence_label=parsed.recurrence_label,
            origin_session_id=origin_session_id,
            run_at=run_at,
            wiki_mode=wiki_mode,
            knowledge_context=encode(knowledge_context),
            request=requesting,
        )
    except ScheduleParseError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return row


async def apply_schedule_edit(existing: dict, req: UpdateScheduleRequest,
                              edit: AdmittedRequest, human: bool) -> dict:
    """Prepare once, then compare and publish through the shared write fence."""
    try:
        updates = revise_schedule(existing, req, edit, human)
    except (ScheduleParseError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    if not updates:
        return existing
    await validate_schedule_enabling(existing, updates)
    try:
        return await _get_runner().update(existing, updates, request=edit,
                                          require_future=req.run_at is not None)
    except ScheduleParseError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


async def validate_schedule_target(agent_id: str | None, origin_session_id: str | None, *, allow_missing_origin: bool = False) -> dict:
    """Use the same domain check for all HTTP/internal creation paths."""
    try:
        return await resolve_schedule_target(_get_db(), agent_id, origin_session_id, allow_missing_origin=allow_missing_origin)
    except ScheduleTargetError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


async def validate_schedule_enabling(existing: dict, updates: dict) -> None:
    if updates.get("enabled") or (
        existing.get("invalid_reason") == "knowledge_contract_missing" and "knowledge_context" in updates
    ):
        await validate_schedule_target(existing["agent_id"], existing.get("origin_session_id"), allow_missing_origin=True)
        updates["invalid_reason"] = None


def schedule_updates(existing: dict, req: UpdateScheduleRequest) -> dict:
    """The column changes a PATCH implies, recurrence included.

    Name/prompt/enabled are taken as given. Recurrence is not a column but a
    choice between three: setting one has to clear the other two, or a
    schedule that used to run every 30m and now runs at 9am would still carry
    its old interval and fire on whichever the runner reads first. So any
    recurrence field (or a bare `timezone`, which re-reads the existing cron
    in a new zone) revalidates the whole thing. Enabling also validates the
    saved timing but does not rewrite it. A stored one-time string is part of
    the delivery ID, so a zone change must preserve its exact spelling.
    """
    fields = req.model_dump(exclude_none=True)
    updates = {k: v for k, v in fields.items() if k in ("name", "prompt", "enabled")}

    given = {
        k: fields[k]
        for k in ("cron", "interval_seconds", "run_at")
        if fields.get(k) is not None
    }
    if len(given) > 1:
        raise ScheduleParseError(
            "Pass exactly one of `cron`, `interval_seconds` or `run_at` "
            f"(got: {', '.join(sorted(given))})."
        )
    if not given and "timezone" not in fields and not updates.get("enabled"):
        return updates

    reused = not given
    if reused:
        given = {
            k: existing.get(k)
            for k in ("cron", "interval_seconds", "run_at")
            if existing.get(k) is not None
        }
    parsed = build_explicit_schedule(
        prompt=updates.get("prompt") or existing["prompt"],
        name=updates.get("name") or existing.get("name"),
        cron=given.get("cron"),
        interval_seconds=given.get("interval_seconds"),
        run_at=given.get("run_at"),
        tz=fields.get("timezone") or existing.get("timezone"),
        # Re-reading a one-time schedule that is already due (a timezone
        # change, say) must not fail on its own stored value.
        require_future=not reused,
    )
    if reused and "timezone" not in fields:
        return updates
    # Paused schedules skip registration. Retire the timing error with the
    # validated replacement, without lifting unrelated restrictions.
    reason = (existing.get("invalid_reason") or "").partition(":")[0]
    if reason in {"invalid_recurrence", "invalid_run_at"}:
        updates["invalid_reason"] = None
    updates.update(
        cron=parsed.cron,
        interval_seconds=parsed.interval_seconds,
        run_at=parsed.run_at,
        timezone=parsed.timezone,
        recurrence_label=parsed.recurrence_label,
    )
    return updates


@router.get("", response_model=list[ScheduleInfo])
async def list_schedules(user_id: ScopeUser = None, _: str = Depends(verify_token)):
    rows = await _get_db().load_schedules(user_id)
    return [to_schedule_info(row) for row in rows]


@router.post("", response_model=ScheduleInfo, status_code=status.HTTP_201_CREATED)
async def create_schedule(
    request: Request,
    session_manager: SessionMgr,
    req: CreateScheduleRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Create for an explicit agent, with an optional execution target."""
    edit, human = schedule_edit(request, session_manager, req.prompt, user_id=user_id,
                            selected=req.wiki_mode, session_id=req.session_id)
    context = derive(edit, req.prompt, selected=req.wiki_mode).execution

    agent_id = req.agent_id
    assert session_manager.db is not None
    if await session_manager.db.get_agent_identity(agent_id, user_id) is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    row = await create_schedule_for_agent(
        agent_id,
        req.name,
        req.prompt,
        interval_seconds=req.interval_seconds,
        origin_session_id=req.session_id,
        knowledge_context=context,
        requesting=edit,
    )
    return to_schedule_info(row)


@router.patch("/{schedule_id}", response_model=ScheduleInfo)
async def update_schedule(
    request: Request,
    session_manager: SessionMgr,
    schedule_id: str,
    req: UpdateScheduleRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    edit, human = schedule_edit(request, session_manager, req.prompt or "", user_id=user_id,
                                selected=req.wiki_mode)
    existing = await _owned_row(schedule_id, user_id)
    return to_schedule_info(await apply_schedule_edit(existing, req, edit, human))


async def _delete_visible(schedule_id: str, edit: AdmittedRequest, agent_id: str | None = None) -> None:
    try:
        await _get_runner().delete(schedule_id, request=edit, agent_id=agent_id)
    except ScheduleNotFound as exc:
        raise HTTPException(404, "Schedule not found") from exc
    except (ScheduleChangedError, RequestingWorkClosedError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_schedule(
    request: Request, session_manager: SessionMgr,
    schedule_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    edit, _human = schedule_edit(request, session_manager, "", user_id=user_id)
    await _delete_visible(schedule_id, edit)


@router.post("/{schedule_id}/active-fire/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_schedule_fire(
    session_manager: SessionMgr, user: CurrentUser, schedule_id: str, req: CancelScheduleFireRequest,
) -> None:
    try:
        row = await _get_db().get_schedule_definition(schedule_id, user_id=user["id"])
        if row is None:
            raise HTTPException(404, "Schedule not found")
        fire = ScheduleFire.from_active(row)
        if (fire is not None and (fire.fire_id, fire.request_id) == (req.fire_id, req.request_id)
                and session_manager.get_session(row["active_session_id"], user["id"]) is not None
                and await session_manager.cancel_request(row["active_session_id"], fire.request_id, schedule_fire=fire)):
            return
    except (DatabaseBusy, ScheduleCancellationBusy) as exc:
        raise HTTPException(503, "Storage is busy. Try cancelling the fire again.") from exc
    raise HTTPException(409, "This fire is no longer active.")


# --------------------------------------------------------------------------- #
# Session-scoped: an agent's own schedules (schedule-tool.md §4)
# --------------------------------------------------------------------------- #


def _session_agent_id(
    session_manager: SessionManager, session_id: str, user_id: str | None, bearer: str
) -> str:
    """The agent that owns this session — the only agent these routes act for.

    Scoping is derived, never passed: the caller is an MCP shim running inside
    the turn, and the one thing it can be trusted with is which session it was
    spawned for. An agent can therefore neither read nor rewrite another
    agent's schedules through this surface.
    """

    from ..mcp_identity import verify

    scope = verify(bearer)
    session = session_manager.get_session(session_id, user_id)
    if session is None or (scope is not None and scope.session_id != session_id):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"Session {session_id} not found"
        )
    if session.agent_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Session {session_id} is not bound to an agent",
        )
    return session.agent_id


async def _owned_row(schedule_id: str, user_id: str | None, agent_id: str | None = None) -> dict:
    row = await _get_db().get_schedule_definition(schedule_id, user_id=user_id, agent_id=agent_id)
    if row is None:
        # Another agent's schedule is reported as missing rather than
        # forbidden: from inside this session it may as well not exist.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")
    return row


@session_router.get("/{session_id}/schedules", response_model=list[ScheduleInfo])
async def list_session_schedules(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    bearer: str = Depends(verify_token),
):
    agent_id = _session_agent_id(session_manager, session_id, user_id, bearer)
    rows = await _get_db().load_schedules(user_id, agent_id=agent_id)
    return [to_schedule_info(r) for r in rows]


@session_router.post(
    "/{session_id}/schedules",
    response_model=ScheduleInfo,
    status_code=status.HTTP_201_CREATED,
)
async def create_session_schedule(
    request: Request,
    session_manager: SessionMgr,
    session_id: str,
    req: AgentScheduleRequest,
    user_id: ScopeUser = None,
    bearer: str = Depends(verify_token),
):
    """Create a schedule for this session's agent, with the recurrence stated
    outright (no AI parse). `in_session` decides where the fires land: this
    conversation, or a throwaway session per fire."""
    agent_id = _session_agent_id(session_manager, session_id, user_id, bearer)
    edit, human = schedule_edit(request, session_manager, req.prompt, user_id=user_id,
                            selected=req.wiki_mode, session_id=session_id)
    context = derive(edit, req.prompt, selected=req.wiki_mode).execution
    row = await create_schedule_for_agent(
        agent_id,
        req.name,
        req.prompt,
        interval_seconds=req.interval_seconds,
        cron=req.cron,
        tz=req.timezone,
        run_at=req.run_at,
        origin_session_id=session_id if req.in_session else None,
        knowledge_context=context,
        requesting=edit,
    )
    return to_schedule_info(row)


@session_router.patch(
    "/{session_id}/schedules/{schedule_id}", response_model=ScheduleInfo
)
async def update_session_schedule(
    request: Request,
    session_manager: SessionMgr,
    session_id: str,
    schedule_id: str,
    req: UpdateScheduleRequest,
    user_id: ScopeUser = None,
    bearer: str = Depends(verify_token),
):
    agent_id = _session_agent_id(session_manager, session_id, user_id, bearer)
    edit, human = schedule_edit(request, session_manager, req.prompt or "", user_id=user_id,
                                selected=req.wiki_mode, session_id=session_id)
    existing = await _owned_row(schedule_id, user_id, agent_id)
    return to_schedule_info(await apply_schedule_edit(existing, req, edit, human))


@session_router.delete(
    "/{session_id}/schedules/{schedule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_session_schedule(
    request: Request,
    session_manager: SessionMgr,
    session_id: str,
    schedule_id: str,
    user_id: ScopeUser = None,
    bearer: str = Depends(verify_token),
):
    agent_id = _session_agent_id(session_manager, session_id, user_id, bearer)
    edit, _human = schedule_edit(request, session_manager, "", user_id=user_id, session_id=session_id)
    await _delete_visible(schedule_id, edit, agent_id)
