"""REST endpoints for agent-to-agent delegations (agent-collaboration.md).

The session in /api/sessions/{sid}/delegations is the parent. The
ask_agent MCP tool posts a target name to start a child or uses the
delegation ID (the child session ID) to request a follow-up round.
With an MCP scope it pins the caller's request ID before the HTTP call.

REST authenticates the bearer and resolves the account. DelegationManager
checks the live parent, caller scope and round eligibility on admission.
Formal ticket review requires a matching original caller request ID.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel

from ..auth import session_tool, verify_token
from ..delegations import (
    DELEGATION_ADMISSION_HEADER,
    DELEGATION_CALL_ID_HEADER,
    DELEGATION_PRE_ADMISSION_STATUSES,
    DelegationError,
    DelegationPurpose,
    DelegationResponse,
    DelegationRunState,
    delegation_manager,
)
from ..deps import AccountId, ScopeUser, SessionMgr, resolve_principal
from ..mcp_identity import permits_session_tool, verify

router = APIRouter(prefix="/api/sessions", tags=["delegations"])


class StartDelegationRequest(BaseModel):
    agent_name: str
    request: str
    # Optional list of file paths the parent agent thinks the child
    # should look at. Rendered into the child's first user message
    # verbatim; we don't validate existence here (the child's tools
    # will report missing files naturally).
    files: list[str] | None = None
    purpose: DelegationPurpose = "consultation"
    caller_request_id: str | None = None


class CancelDelegationRequest(BaseModel):
    reason: str | None = None
    work_id: str | None = None


class AnswerDelegationQuestionRequest(BaseModel):
    """Complete ordered/ID-indexed answers; choice retains single-question compatibility."""
    choice: str | None = None
    answers: list[dict[str, Any]] | dict[str, dict[str, Any]] | None = None
    question_id: str | None = None


class FollowUpDelegationRequest(BaseModel):
    """Body for the continuation mode of `mcp__ask_agent__ask`
    (delegation_id passed in place of name): continue a prior
    delegation with a new request in the SAME child session, so the
    target agent keeps her in-session transcript across rounds.

    The original brief lives in the child's transcript; we don't
    repeat it — only the new request is needed."""
    request: str
    purpose: DelegationPurpose | None = None
    caller_request_id: str | None = None


def _admission_error(error: DelegationError, *, follow_up: bool = False) -> HTTPException:
    code = error.status_code
    headers = None
    if error.admission_uncertain:
        if code in DELEGATION_PRE_ADMISSION_STATUSES or (not follow_up and code in (404, 409)):
            code = status.HTTP_503_SERVICE_UNAVAILABLE
    elif follow_up and code in (404, 409):
        headers = {DELEGATION_ADMISSION_HEADER: "rejected"}
    return HTTPException(code, str(error), headers=headers)


def _bind_admission_response(request: Request, response: Response) -> None:
    call_id = request.headers.get(DELEGATION_CALL_ID_HEADER)
    if call_id and re.fullmatch(r"[0-9a-f]{32}", call_id):
        response.headers[DELEGATION_CALL_ID_HEADER] = call_id


@router.post(
    "/{session_id}/delegations",
    status_code=status.HTTP_201_CREATED,
    response_model=DelegationResponse,
)
async def start_delegation(
    session_id: str,
    req: StartDelegationRequest,
    request: Request,
    response: Response,
    user_id: ScopeUser = None,
    _: str = Depends(session_tool("ask_agent", "ask")),
) -> dict[str, Any]:
    """Spawn a child session under the named agent and start its first
    turn. Returns immediately — the reply arrives later as a turn
    injected into the parent session.

    Status codes:
    - 201 Created with the delegation record on success
    - 404 if the parent session is gone or the target agent name
      doesn't resolve
    - 409 on cycle, depth, self-delegation, or ambiguous name
    """
    try:
        rec = await delegation_manager.start_delegation(
            parent_session_id=session_id,
            agent_name=req.agent_name,
            request=req.request,
            files=req.files,
            scope=verify(_),
            purpose=req.purpose,
            caller_request_id=req.caller_request_id,
            user_id=user_id,
        )
    except DelegationError as e:
        raise _admission_error(e) from e
    _bind_admission_response(request, response)
    return delegation_manager.public_round(rec)


@router.get("/{session_id}/delegations", response_model=list[DelegationResponse])
async def list_delegations(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(session_tool("ask_agent", "list")),
) -> list[dict[str, Any]]:
    """All running rounds and the most recent 25 terminal rounds, newest first."""
    # Not `_require_session`: a parent session may have been archived while a
    # delegation is still in our in-memory registry, and we still want list to
    # work for inspection. Ownership is checked either way —
    # `session_belongs_to` answers for the archived case too.
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    scope = verify(_)
    if scope is not None and not await permits_session_tool(scope, "ask_agent", "list"):
        raise HTTPException(401, "Invalid token")
    rows = delegation_manager.list_delegations(session_id, scope=scope)
    return [delegation_manager.public_round(r) for r in rows]


async def _owned_round(
    manager: SessionMgr, session_id: str, user_id: ScopeUser, delegation_id: str, work_id: str | None,
) -> DelegationRunState:
    # Capture the legacy caller's current round before ownership lookup can yield.
    rec = delegation_manager.get_delegation(delegation_id, work_id=work_id)
    if (rec is None or rec.parent_session_id != session_id
            or not await manager.session_belongs_to(session_id, user_id)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Delegation not found")
    return rec


@router.get("/{session_id}/delegations/{delegation_id}/rounds/{work_id}", response_model=DelegationResponse)
async def get_delegation_round(
    session_manager: SessionMgr, session_id: str, delegation_id: str, work_id: str,
    user_id: AccountId = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    rec = await _owned_round(session_manager, session_id, user_id, delegation_id, work_id)
    return delegation_manager.public_round(rec)


@router.post("/{session_id}/delegations/{delegation_id}/cancel", response_model=DelegationResponse)
async def cancel_delegation(
    session_manager: SessionMgr,
    session_id: str,
    delegation_id: str,
    req: CancelDelegationRequest | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(session_tool("ask_agent", "cancel")),
) -> dict[str, Any]:
    """Best-effort cancel. Idempotent — cancelling a finished
    delegation preserves its terminal record and parent reply while cleaning
    up that round's remaining background work and descendants. The parent
    gets an `[agent-error:…]` injection on the
    transition from running → cancelled."""
    if req and "work_id" in req.model_fields_set and req.work_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Delegation not found")
    rec = await _owned_round(session_manager, session_id, user_id, delegation_id, req.work_id if req else None)
    scope = verify(_)
    if scope is not None and not await permits_session_tool(scope, "ask_agent", "cancel"):
        raise HTTPException(401, "Invalid token")
    try:
        updated = await delegation_manager.cancel_delegation(
            delegation_id, reason=(req.reason if req else None),
            work_id=rec.work_id, scope=scope,
        )
    except DelegationError as e:
        raise HTTPException(e.status_code, str(e))
    return delegation_manager.public_round(updated)


@router.post("/{session_id}/delegations/{delegation_id}/follow-up", response_model=DelegationResponse)
async def follow_up_delegation(
    session_id: str,
    delegation_id: str,
    req: FollowUpDelegationRequest,
    request: Request,
    response: Response,
    user_id: ScopeUser = None,
    _: str = Depends(session_tool("ask_agent", "ask")),
) -> dict[str, Any]:
    """Continue a prior delegation with a new request in the SAME
    child session. The target agent keeps her in-session transcript,
    so review/iteration rounds don't make her re-read everything
    (agent-collaboration.md §5.x).

    Status codes:
    - 200 OK with the registered round, which may already be terminal
    - 404 if the parent session is no longer live (archived /
      deleted between rounds; the model must be invoked from a
      live session for the reply to land somewhere visible) or if
      the delegation doesn't belong to this parent
    - 409 if the delegation is still running (wait for its terminal
      first), or if the child session is hard-deleted (start a
      fresh `ask` instead)
    """
    try:
        rec = await delegation_manager.follow_up_delegation(
            parent_session_id=session_id,
            delegation_id=delegation_id,
            request=req.request,
            scope=verify(_),
            purpose=req.purpose,
            caller_request_id=req.caller_request_id,
            user_id=user_id,
        )
    except DelegationError as e:
        raise _admission_error(e, follow_up=True) from e
    _bind_admission_response(request, response)
    return delegation_manager.public_round(rec)


@router.post("/{session_id}/delegations/{delegation_id}/answer")
async def answer_delegation_question(
    session_manager: SessionMgr,
    session_id: str,
    delegation_id: str,
    req: AnswerDelegationQuestionRequest,
    user_id: ScopeUser = None,
    _: str = Depends(session_tool("ask_agent", "answer")),
) -> dict[str, Any]:
    """Parent-side answer to a question the child agent raised via
    its own `ask` MCP tool. The child's pending question is drained
    with the parent's chosen label, the child's long-poll wakes, and
    the child resumes (agent-collaboration.md §5.5).

    Status codes:
    - 200 OK on successful answer
    - 404 if the delegation isn't ours
    - 409 if there's no pending question, or the human UI raced us
    """
    rec = delegation_manager.get_delegation(delegation_id)
    if (
        rec is None
        or rec.parent_session_id != session_id
        or not await session_manager.session_belongs_to(session_id, user_id)
    ):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "Delegation not found"
        )
    principal = await resolve_principal(_)
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    try:
        return await delegation_manager.answer_pending_question(
            delegation_id, req.choice, answers=req.answers, question_id=req.question_id,
            source=principal.answer_source(),
        )
    except DelegationError as e:
        raise HTTPException(e.status_code, str(e))
