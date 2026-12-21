from dataclasses import asdict
from typing import Annotated, Literal
from urllib.parse import unquote_to_bytes

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError
from starlette.convertors import PathConvertor, register_url_convertor

from ..agent_configuration import AgentConfigurationError
from ..auth import verify_token
from ..browser_messages import (
    native_view,
    page_view,
    record_view,
    saved_root_block,
    session_view,
    tool_history_view,
)
from ..conversation_handoff import (
    ConversationHandoffAuthorityChanged,
    ConversationHandoffChanged,
    ConversationHandoffNotRetired,
    ConversationHandoffReadIncomplete,
    build_handoff_draft,
    handoff_snapshot,
)
from ..credential_bindings import CredentialBindingError
from ..db.base import DatabaseBusy
from ..db.delegation_evidence import DelegationAdmissionConflict
from ..db.native_details import NativeDetailError
from ..db.sessions import MessageExportError, SessionImportContentError
from ..deps import CurrentUser, ScopeUser, SessionMgr, resolve_principal
from ..harness import BackendForkNotSupported
from ..models import (
    BrowserMessagePage,
    BrowserNativeDetailPage,
    BrowserSessionDetail,
    BrowserToolHistory,
    ConversationHandoffDraft,
    CreateAgentSessionRequest,
    CreateSessionRequest,
    DispatchState,
    DuplicateSessionRequest,
    ForkSessionRequest,
    ImportSessionRequest,
    MessageExportPage,
    MessageExportSnapshot,
    MessagePage,
    MessageRead,
    NativeDetailPage,
    PendingQuestionInfo,
    SessionArchiveResult,
    SessionDetail,
    SessionInfo,
    SessionPresence,
    SessionRestoreRequest,
    SessionRestoreStatus,
    SessionUpdate,
    SubagentRun,
)
from ..runtime_record_reads import (
    MessageRelationsUnconfirmed,
    RuntimeRecordError,
    SavedToolContext,
    history_message,
    validate_typed_transcript_json,
)
from ..session_manager import ForkError
from ..sessions import Session, SessionManager
from ..sessions.configuration import CONFIGURATION_FIELDS, SessionConfigurationError
from ..sessions.lifecycle import SessionArchiveFailed
from ..sessions.presentation import session_info
from ..sessions.restoration import RestoreRefused
from ..sessions.runtime_types import QuotaExceeded
from ..submission_models import (
    ClientSubmissionRefusal,
    ClientSubmissionRequest,
    ClientSubmissionStatus,
    SubmissionRecoveryPage,
)
from ..wiki.contracts import JobCard
from .request_validation import SafeInputValidationRoute

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

# How much transcript an open returns. 46,448 messages live in this database
# across 66 sessions, and the largest single session holds 4,873 — which the
# client was handed in full every time it opened one (polish-2026-09.md §4 B2).
# 200 covers the great majority of sessions whole; the rest arrive by cursor.
MESSAGE_WINDOW = 200


@router.get("", response_model=list[SessionInfo])
async def list_sessions(
    session_manager: SessionMgr,
    user_id: ScopeUser = None,
    include_archived: bool = Query(False),
    _: str = Depends(verify_token),
):
    live = await session_manager.list_live_session_infos(user_id)
    if not include_archived:
        return live
    archived = await session_manager.list_archived_sessions(user_id)
    return live + archived


def _own_session(
    session_manager: SessionManager, session_id: str, user_id: str | None
) -> Session:
    """404 unless this account owns `session_id` (multi-tenancy.md §5).

    For the routes that act on a session without reading it back — fork,
    duplicate, reset, archive, delete. They pass the id straight to a manager
    method that has no idea who is asking, so the check has to happen here, in
    one named place, rather than as an `if` each of them might be written
    without.
    """
    session = session_manager.get_session(session_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return session


async def _require_session_account(bearer: str) -> str:
    principal = await resolve_principal(bearer)
    if principal is None or principal.credential_kind != "account" or principal.user_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Account credentials required")
    return principal.user_id


@router.patch("/{session_id}", response_model=SessionInfo)
async def update_session(
    session_manager: SessionMgr,
    session_id: str, req: SessionUpdate, user_id: ScopeUser = None,
    bearer: str = Depends(verify_token)
):
    """Save settings under the engine and configuration the client observed."""
    fields = req.model_dump(exclude_unset=True, mode="json")
    if (req.expected_backend is None or req.expected_configuration_version is None) and (
        CONFIGURATION_FIELDS & fields.keys()
    ):
        _own_session(session_manager, session_id, user_id)
        raise HTTPException(428, "Reload the conversation before changing its settings.")
    try:
        return await session_manager.update_session_configuration(
            session_id, fields, user_id, bearer=bearer,
        )
    except SessionConfigurationError as error:
        detail = {"code": error.code, "message": str(error)} if error.code else str(error)
        raise HTTPException(error.status_code, detail) from error
    except CredentialBindingError as error:
        raise HTTPException(404 if str(error) == "Credential not found" else 400, str(error)) from error


@router.post("", response_model=SessionInfo, status_code=status.HTTP_201_CREATED)
async def create_session(
    session_manager: SessionMgr,
    req: CreateSessionRequest,
    user_id: ScopeUser = None,
    bearer: str = Depends(verify_token),
):
    return await create_owned_session(session_manager, req.agent_id, user_id, req, bearer=bearer)


async def create_owned_session(
    session_manager: SessionManager, agent_id: str, user_id: str | None, req: CreateAgentSessionRequest,
    *, bearer: str,
) -> SessionInfo:
    assert session_manager.db is not None
    if await session_manager.db.get_agent_identity(agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    try:
        s = await session_manager.create_session(
            agent_id,
            req.name,
            req.working_dir,
            credential_id=req.credential_id,
            backend=req.backend.value if req.backend is not None else None,
            defaults_source=req.defaults_source,
            model=req.model,
            reasoning_effort=req.reasoning_effort,
            service_tier=req.service_tier,
            validate_models=bool(req.model_fields_set & {"model", "reasoning_effort", "service_tier"}),
            bearer=bearer,
            handoff_source=req.handoff_source,
        )
    except AgentConfigurationError:
        raise
    except (ConversationHandoffChanged, ConversationHandoffReadIncomplete, ConversationHandoffAuthorityChanged,
            ConversationHandoffNotRetired) as error:
        raise HTTPException(409, {"code": error.code, "message": str(error)}) from error
    except RuntimeRecordError as error:
        raise HTTPException(409, {"code": "invalid_runtime_record", "message": str(error)}) from error
    except SessionConfigurationError as error:
        detail = {"code": error.code, "message": str(error)} if error.code else str(error)
        raise HTTPException(error.status_code, detail) from error
    except CredentialBindingError as error:
        code = 404 if req.credential_id and str(error) == "Credential not found" else 400
        raise HTTPException(code, str(error)) from error
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return session_info(s, message_count=0)


@router.get("/{session_id}/handoff-draft", response_model=ConversationHandoffDraft)
async def get_handoff_draft(
    session_manager: SessionMgr, session_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token),
    request_id: str | None = Query(None, min_length=1, max_length=256),
    attempt_id: str | None = Query(None, min_length=1, max_length=256),
) -> ConversationHandoffDraft:
    if attempt_id is not None and request_id is None:
        raise HTTPException(422, "A selected attempt requires its original request")
    try:
        async with session_manager.input_database().transaction(write=False) as tx:
            snapshot = await handoff_snapshot(tx, session_id, user_id, request_id=request_id, attempt_id=attempt_id)
            if snapshot is None:
                raise HTTPException(404, "Session not found")
            return await build_handoff_draft(tx, session_manager, snapshot)
    except (ConversationHandoffChanged, ConversationHandoffReadIncomplete, ConversationHandoffAuthorityChanged) as error:
        raise HTTPException(409, {"code": error.code, "message": str(error)}) from error
    except RuntimeRecordError as error:
        raise HTTPException(409, {"code": "invalid_runtime_record", "message": str(error)}) from error


@router.post("/{session_id}/dispatch/resume", response_model=DispatchState)
async def resume_dispatch(
    session_manager: SessionMgr,
    session_id: str,
    resume_queue: bool = True,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> DispatchState:
    session = session_manager.get_session(session_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    try:
        if not await session_manager.resume_dispatch(session_id, resume_queue=resume_queue):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    except QuotaExceeded as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc)) from exc
    if session_manager.get_session(session_id, user_id) is not session:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return DispatchState(**session_manager.dispatch_snapshot(session_id))


@router.post("/import", response_model=SessionDetail, status_code=status.HTTP_201_CREATED)
async def import_session(
    session_manager: SessionMgr,
    req: ImportSessionRequest,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    assert session_manager.db is not None
    try:
        if req.typed_transcript:
            validate_typed_transcript_json(await request.body())
        agent_id = req.agent_id
        if agent_id is None:
            sys_agent = await session_manager.db.get_system_agent(user_id)
            agent_id = sys_agent["id"] if sys_agent else None
        elif await session_manager.db.get_agent(agent_id, user_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        return await session_manager.import_session(
            name=req.name,
            working_dir=req.working_dir,
            claude_session_id=req.claude_session_id,
            credential_id=req.credential_id,
            messages=req.messages,
            agent_id=agent_id,
            backend=req.backend.value,
            typed_transcript=req.typed_transcript,
        )
    except DatabaseBusy as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Session storage is busy") from exc
    except (PydanticSerializationError, SessionImportContentError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Imported history cannot be represented as JSON") from exc
    except CredentialBindingError as exc:
        code = status.HTTP_404_NOT_FOUND if "not found" in str(exc).lower() else status.HTTP_400_BAD_REQUEST
        raise HTTPException(code, str(exc)) from exc
    except MessageRelationsUnconfirmed:
        raise
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.get("/{session_id}/wiki-jobs", response_model=list[JobCard])
async def wiki_jobs(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    job_id: str | None = Query(None, min_length=1),
    vault_id: str | None = Query(None, min_length=1),
    _: str = Depends(verify_token),
):
    assert session_manager.db is not None
    binding = await session_manager.db.get_session_binding(session_id)
    if binding is None or binding["user_id"] != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    if (job_id is None) != (vault_id is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Supply both Wiki job and vault identities")
    from ..mcp_identity import verify
    from ..wiki.job_observation import current_cards

    cards = await session_manager.db.wiki_job_cards(session_id, user_id, offset=offset, limit=limit,
                                                    job_id=job_id, vault_id=vault_id)
    return await current_cards(user_id, cards, verify(_))


async def submit_input(session_manager: SessionMgr, session_id: str, request: ClientSubmissionRequest,
                       user_id: ScopeUser = None, _: str = Depends(verify_token)):
    from ..sessions.client_submissions import submit_client_operation

    _own_session(session_manager, session_id, user_id)
    return await submit_client_operation(session_manager, session_id, request)


router.add_api_route("/{session_id}/submissions", submit_input, methods=["POST"],
                     response_model=ClientSubmissionStatus | ClientSubmissionRefusal,
                     response_model_exclude_none=True, route_class_override=SafeInputValidationRoute)


@router.get("/{session_id}/submissions", response_model=SubmissionRecoveryPage)
async def get_recoverable_inputs(session_manager: SessionMgr, session_id: str,
                                before: int | None = Query(None, gt=0), limit: int = Query(20, ge=1, le=100),
                                user_id: ScopeUser = None, _: str = Depends(verify_token)):
    from ..sessions.client_submissions import status_from_row
    database = session_manager.input_database()
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(404, "Session not found")
    rows, cursor = await database.list_recoverable_submissions(session_id, before=before, limit=limit)
    items = []
    for row in rows:
        status = status_from_row(session_id, row, include_input=False)
        items.append({"client_request_id": row["client_id"], "request_id": row["request_id"],
                      "operation": status["operation"],
                      "execution": status["execution"], "preview": row["payload"]["operation"].get("content", "/compact")[:200],
                      "attachment_count": len(row["payload"]["operation"].get("attachment_ids", []))})
    return {"items": items, "next_cursor": cursor}


async def _submission_id(request: Request, client_id: str) -> str:
    # Routing sees decoded segments. An escaped slash can select another
    # operation, and lossy UTF-8 decoding can alias a real U+FFFD identity.
    path = request.scope.get("raw_path") or b""
    legacy = "client_id" in request.path_params
    try:
        unquote_to_bytes(path).decode("utf-8")
        if not legacy:
            unquote_to_bytes(request.scope["query_string"].decode("ascii")).decode("utf-8")
    except UnicodeDecodeError as error:
        raise HTTPException(422, "Invalid client request identity") from error
    if (b"%2f" in path.lower() or not 1 <= len(client_id) <= 128
            or len(request.query_params.getlist("client_id")) != (0 if legacy else 1)):
        raise HTTPException(422, "Invalid client request identity")
    return client_id


SubmissionId = Annotated[str, Depends(_submission_id)]


@router.get("/{session_id}/submissions/{client_id}", response_model=ClientSubmissionStatus)
@router.get("/{session_id}/submission", response_model=ClientSubmissionStatus)
async def get_submission_status(session_manager: SessionMgr, session_id: str, client_id: SubmissionId,
                                user_id: ScopeUser = None, _: str = Depends(verify_token)):
    from ..sessions.client_submissions import submission_status
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(404, "Session not found")
    receipt = await submission_status(session_manager, session_id, client_id)
    if receipt is None:
        raise HTTPException(404, "Submission not found")
    return receipt


@router.post("/{session_id}/submissions/{client_id}/close-handoff", response_model=ClientSubmissionStatus)
@router.post("/{session_id}/submission/close-handoff", response_model=ClientSubmissionStatus)
async def close_handoff_submission(session_manager: SessionMgr, session_id: str, client_id: SubmissionId,
                                   user_id: ScopeUser = None, _: str = Depends(verify_token)):
    from ..sessions.client_submissions import status_from_row

    row = await session_manager.input_database().close_handoff_admission(session_id, user_id, client_id)
    if row is None:
        raise HTTPException(404, "Handoff submission not found")
    return status_from_row(session_id, row)


@router.delete("/{session_id}/submissions/{client_id}/recovery", status_code=204)
@router.delete("/{session_id}/submission/recovery", status_code=204)
async def dismiss_recoverable_input(session_manager: SessionMgr, session_id: str, client_id: SubmissionId,
                                    user_id: ScopeUser = None, _: str = Depends(verify_token)):
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(404, "Session not found")
    if not await session_manager.dismiss_recoverable_input(session_id, client_id):
        raise HTTPException(404, "Recoverable input not found")


@router.get("/{session_id}/submissions/{client_id}/attachments/{attachment_id}")
@router.get("/{session_id}/submission/attachments/{attachment_id}")
async def recover_submission_attachment(session_manager: SessionMgr, session_id: str, client_id: SubmissionId,
                                         attachment_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    import asyncio
    import hashlib
    from urllib.parse import quote

    from ..attachments import AttachmentError, get_path
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(404, "Session not found")
    assert session_manager.db is not None
    row = await session_manager.db.get_client_submission(session_id, client_id)
    files = (row or {}).get("payload") or {}
    saved = next((file for file in files.get("attachments", []) if file["id"] == attachment_id), None)
    owner_id = await session_manager.db.get_session_owner(session_id)
    if owner_id is None or user_id is not None and owner_id != user_id:
        raise HTTPException(404, "Session not found")
    try:
        path = get_path(session_id, attachment_id, user_id=owner_id) if saved else None
    except AttachmentError:
        raise HTTPException(409, "A required attachment is unavailable. Re-upload the complete files.")
    if path is None:
        raise HTTPException(409, "A required attachment is unavailable. Re-upload the complete files.")
    assert saved is not None

    def read():
        if path.stat().st_size != saved["size"]:
            raise ValueError("Attachment size changed")
        with path.open("rb") as stream:
            data = stream.read(saved["size"] + 1)
        if len(data) != saved["size"] or hashlib.sha256(data).hexdigest() != saved["sha256"]:
            raise ValueError("Attachment content changed")
        return data

    try:
        content = await asyncio.to_thread(read)
    except (ValueError, OSError) as error:
        raise HTTPException(409, "A required attachment is unavailable or changed. Re-upload the complete files.") from error
    return Response(content, media_type=saved["mime_type"], headers={
        "Cache-Control": "no-store", "Content-Disposition": f"attachment; filename*=utf-8''{quote(saved['filename'])}",
    })


class _SubmissionTail(PathConvertor):
    # A single-segment ID can contain newlines, unlike Starlette's path
    # converter. Match every remaining multi-segment path, including those.
    regex = r"(?s:.*/.*)"


# Keep this after all valid legacy routes. A slash redirect in either direction
# would rebuild the URL from decoded text before _submission_id can check it.
register_url_convertor("submission_tail", _SubmissionTail())


@router.api_route("/{session_id}/submissions/{tail:submission_tail}", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def reject_ambiguous_submission_path():
    raise HTTPException(404, "Submission not found")


@router.get("/{session_id}/info", response_model=SessionInfo)
async def get_session_info(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Resolve navigation metadata without loading the conversation."""
    live = session_manager.get_session(session_id, user_id)
    if live is not None:
        assert session_manager.db is not None
        return session_info(live, has_inputs=await session_manager.db.session_has_inputs(session_id))
    match = await session_manager.load_archived_session_info(session_id, user_id)
    if match is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return match


@router.get("/{session_id}", response_model=SessionDetail | BrowserSessionDetail)
async def get_session(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    view: Literal["full", "browser"] = Query("full"),
    _: str = Depends(verify_token),
):
    tool_context: SavedToolContext | None = {} if view == "browser" else None
    acp_invocations: set[int] | None = set() if view == "browser" else None
    # Live session: read straight from the in-memory state (includes
    # pending queue / pending questions / live status).
    s = session_manager.get_session(session_id, user_id)
    if s is not None:
        assert session_manager.db is not None
        stream = s._run.root_text if view == "browser" else None
        # Owner updates the immutable commit boundary synchronously after
        # append. No lock spans a history read or waits for an in-flight write.
        for read in range(2):
            before = (stream.block, stream.committed) if stream else (None, None)
            messages_raw = await session_manager.db.load_messages(
                s.id, limit=MESSAGE_WINDOW, newest_first=True, tool_context=tool_context, acp_invocations=acp_invocations,
                include_terminal_identity=view == "browser",
            )
            if session_manager.get_session(session_id, user_id) is not s:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
            message_count, _next_sequence, duplicates = await session_manager.db.message_sequence_state(s.id)
            # Ambiguous sequences remain available only through the export.
            messages = [] if duplicates else [history_message(row) for row in messages_raw]
            oldest = messages[0].seq if messages else None
            context_state, context_pending = await session_manager.context_snapshot(s)
            has_inputs = bool(message_count or await session_manager.db.session_has_inputs(s.id))
            has_more = await session_manager.db.has_messages_before(s.id, oldest)
            if session_manager.get_session(session_id, user_id) is not s:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
            recheck = stream is not None and not duplicates and stream.missed_commit(before, messages)
            if not recheck or read:
                break
            if tool_context is not None:
                tool_context.clear()
            if acp_invocations is not None:
                acp_invocations.clear()
        thinking = [preview for preview in s._run.thinking_previews.values() if s._run.request is not None
                    and preview.runtime_metadata.request_id == s._run.request.request_id
                    and preview.runtime_metadata.attempt_id == s._run.question_attempt_id]
        detail = SessionDetail(
            **session_info(s, message_count, transcript_integrity="duplicate_seq" if duplicates else "ok",
                           has_inputs=has_inputs).model_dump(),
            context_state=context_state,
            context_generation=session_manager._dispatch_generation,
            context_pending=context_pending,
            messages=messages,
            active_attempt={"request_id": s._run.request.request_id, "attempt_id": s._run.question_attempt_id}
            if s._run.request and s._run.question_attempt_id else None,
            thinking_previews=thinking,
            dispatch_state=DispatchState(**session_manager.dispatch_snapshot(s.id)),
            pending_questions=[
                PendingQuestionInfo(
                    question_id=q.question_id, questions=q.questions, deadline=q.deadline,
                    form=q.form,
                    message_seq=q.message_seq,
                    request_id=q.request_id, attempt_id=q.attempt_id,
                    interaction_policy=q.interaction_policy, wait_mode=q.wait_mode, snoozed=q.snoozed,
                )
                for q in session_manager.get_pending_questions(s.id)
                if q.answer_target == "human"
            ],
            subagents=[SubagentRun(**asdict(u)) for u in s._subagents.values()],
            oldest_loaded_seq=oldest,
            has_more_messages=has_more,
            # The allocator may include an unsaved terminal reservation, or
            # advance while this snapshot is loading. A dedup watermark must
            # describe these exact rows, never the in-memory allocator.
            next_message_seq=max((m.seq for m in messages if m.seq is not None), default=-1) + 1,
        )
        if stream is None:
            return detail
        # A reader can already see SQLite's row while its writer still awaits
        # the return from append_message. Only the same block seals a preview.
        block = stream.block
        preview_open = (block is not None and s._run.request is not None
                        and block.request_id == s._run.request.request_id and block.attempt_id == s._run.question_attempt_id
                        and not any(saved_root_block(row) == block for row in messages))
        return session_view(detail, tool_context, acp_invocations=acp_invocations,
                            root_text_preview=stream.snapshot() if preview_open else None,
                            root_text_commit=stream.committed, root_text_recheck=recheck)

    # Archived session: not in memory; read history straight from DB.
    archived_detail = await session_manager.load_archived_session_detail(
        session_id, user_id, tool_context=tool_context, acp_invocations=acp_invocations,
        include_terminal_identity=view == "browser",
    )
    if archived_detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return session_view(archived_detail, tool_context, acp_invocations=acp_invocations) if view == "browser" else archived_detail


@router.get("/{session_id}/messages/{seq}", response_model=MessageRead)
async def message_detail(
    session_manager: SessionMgr, session_id: str, seq: int, user_id: ScopeUser = None,
    view: Literal["full", "browser"] = Query("full"),
    _: str = Depends(verify_token),
):
    assert session_manager.db is not None
    if seq < 0:
        raise HTTPException(404, "Message not found", headers={"Cache-Control": "private, no-store"})
    try:
        message = await session_manager.db.read_message_detail(session_id, user_id, seq, include_terminal_identity=view == "browser")
    except MessageExportError as error:
        code = str(error)
        raise HTTPException(404 if code == "not_found" else 409, {"code": code}, headers={"Cache-Control": "private, no-store"}) from error
    if view == "browser":
        message = record_view(message)
    return Response(message.model_dump_json(), media_type="application/json", headers={"Cache-Control": "private, no-store"})


@router.get("/{session_id}/messages/{seq}/tool-context", response_model=BrowserToolHistory)
async def message_tool_context(
    session_manager: SessionMgr, session_id: str, seq: int, response: Response, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Resolve the original tool's predecessors outside the preview row budget."""
    assert session_manager.db is not None
    context: SavedToolContext = {}
    headers = {"Cache-Control": "private, no-store"}
    try:
        message = await session_manager.db.read_message_detail(
            session_id, user_id, seq, tool_context=context, include_terminal_identity=True,
        )
    except MessageExportError as error:
        code = str(error)
        raise HTTPException(404 if code == "not_found" else 409, {"code": code}, headers=headers) from error
    response.headers.update(headers)
    return tool_history_view(session_id, message, context)


@router.get("/{session_id}/message-export", response_model=MessageExportPage)
async def export_messages(
    session_manager: SessionMgr, session_id: str, user_id: ScopeUser = None,
    snapshot: str | None = Query(None), after_seq: int | None = Query(None, ge=0),
    limit: int = Query(MESSAGE_WINDOW, ge=1, le=500), _: str = Depends(verify_token),
):
    """Full typed records for a restoring codec; separate from UI and audit."""
    assert session_manager.db is not None
    try:
        captured = MessageExportSnapshot.model_validate_json(snapshot) if snapshot is not None else None
    except ValidationError as error:
        raise HTTPException(422, "Invalid message export snapshot") from error
    try:
        return await session_manager.db.read_message_export(
            session_id, user_id, snapshot=captured, after_seq=after_seq, limit=limit,
        )
    except RuntimeRecordError as error:
        raise HTTPException(409, {"code": "invalid_runtime_record", "message": str(error)}) from error
    except MessageExportError as error:
        code = str(error)
        raise HTTPException(404 if code == "not_found" else 409, {"code": code}) from error


@router.get("/{session_id}/transcript-export")
async def export_transcript(
    session_manager: SessionMgr, session_id: str, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    assert session_manager.db is not None
    binding = await session_manager.db.get_session_binding(session_id)
    if binding is None or binding["user_id"] != user_id:
        raise HTTPException(404, "Session not found")
    return StreamingResponse(
        session_manager.db.raw_message_rows(session_id, user_id),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="transcript.jsonl"'},
    )


@router.get("/{session_id}/native-details/{anchor_seq}", response_model=NativeDetailPage | BrowserNativeDetailPage)
async def native_child_details(
    session_manager: SessionMgr, session_id: str, anchor_seq: int,
    user_id: ScopeUser = None, after_seq: int | None = Query(None, ge=0),
    audit_through_seq: int | None = Query(None, ge=0),
    view: Literal["full", "browser"] = Query("full"),
    limit: int = Query(50, ge=1, le=100), _: str = Depends(verify_token),
):
    """Read only saved items; the original host and its lease are untouched."""
    assert session_manager.db is not None
    try:
        tool_context: SavedToolContext | None = {} if view == "browser" else None
        page = await session_manager.db.read_native_details(session_id, user_id, anchor_seq,
            after_seq=after_seq, audit_through_seq=audit_through_seq, limit=limit, tool_context=tool_context)
        return native_view(session_id, page, tool_context) if view == "browser" else page
    except (NativeDetailError, RuntimeRecordError) as error:
        code = str(error)
        raise HTTPException(404 if code == "not_found" else 409, {"code": code}) from error


@router.get("/{session_id}/messages", response_model=MessagePage | BrowserMessagePage)
async def older_messages(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    before_seq: int = Query(..., ge=0, description="Return messages with seq < this"),
    view: Literal["full", "browser"] = Query("full"),
    limit: int = Query(MESSAGE_WINDOW, ge=1, le=500),
    _: str = Depends(verify_token),
):
    """The page of transcript immediately before `before_seq`, oldest-first.

    Scroll-back for the windowed open above. Live and archived sessions read the
    same rows — the transcript lives in the database either way — so this does
    not care which the id refers to; it only refuses an id with no rows at all,
    which is the same 404 as opening it.

    The archived fallback has to carry the scope too. It reads the database
    rather than the in-memory map, so a bare "does a row with this id exist"
    answered *yes* for another account's session and handed over the transcript
    — the live lookup above was scoped and this one silently was not. It is the
    exact shape of leak that makes per-route scoping a bad idea, and the
    cross-tenant test is what found it.
    """
    if session_manager.db is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no database")
    if session_manager.get_session(session_id, user_id) is None:
        binding = await session_manager.db.get_session_binding(session_id)
        if binding is None or (user_id is not None and binding["user_id"] != user_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    if before_seq == 0:
        return MessagePage(messages=[], oldest_loaded_seq=None, has_more_messages=False)
    tool_context: SavedToolContext | None = {} if view == "browser" else None
    acp_invocations: set[int] | None = set() if view == "browser" else None
    try:
        raw = await session_manager.db.load_messages(
            session_id, limit=limit, max_seq=before_seq - 1, newest_first=True, tool_context=tool_context,
            acp_invocations=acp_invocations, require_unique_sequences=True,
            include_terminal_identity=view == "browser",
        )
    except MessageExportError as error:
        raise HTTPException(409, {"code": str(error), "message": "Export and review the original transcript rows before paging"}) from error
    messages = [history_message(row) for row in raw]
    oldest = messages[0].seq if messages else None
    page = MessagePage(
        messages=messages,
        oldest_loaded_seq=oldest,
        has_more_messages=await session_manager.db.has_messages_before(session_id, oldest),
    )
    return page_view(session_id, page, tool_context, acp_invocations=acp_invocations) if view == "browser" else page


@router.get("/{session_id}/presence", response_model=SessionPresence)
async def get_session_presence(
    session_manager: SessionMgr,
    session_id: str,
    response: Response,
    account: CurrentUser,
):
    """Check the account's persisted membership and outstanding deletion by ID."""
    response.headers["Cache-Control"] = "private, no-store"
    return await session_manager.session_presence(session_id, account["id"])


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    archived_only: bool = Query(False),
    bearer: str = Depends(verify_token),
):
    try:
        if archived_only:
            account_id = await _require_session_account(bearer)
            deleted = await session_manager.delete_session(session_id, archived_user_id=account_id)
        else:
            session = _own_session(session_manager, session_id, user_id)
            deleted = await session_manager.delete_session(session_id, expected_session=session)
    except DelegationAdmissionConflict as error:
        raise HTTPException(status.HTTP_409_CONFLICT, detail={
            "reason": "delegation_admission_conflict",
            "message": "The session has unresolved delegation caller evidence and cannot be deleted.",
        }) from error
    except ForkError as error:
        raise HTTPException(error.status_code, detail={"reason": error.reason, "message": str(error)})
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")


@router.get("/{session_id}/fork-preview")
async def fork_preview(
    session_manager: SessionMgr,
    session_id: str,
    rewind_to_msg_seq: int = Query(...),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Side-effect classification + revert preflight for the fork-confirm
    popover (session-rewind.md §5.6.2). Commits nothing."""
    try:
        return await session_manager.fork_preview(
            session_id, rewind_to_msg_seq, user_id
        )
    except ForkError as e:
        raise HTTPException(
            e.status_code, detail={"reason": e.reason, "message": str(e)}
        )


@router.post(
    "/{session_id}/fork",
    response_model=SessionInfo,
    status_code=status.HTTP_201_CREATED,
)
async def fork_session(
    session_manager: SessionMgr,
    session_id: str,
    req: ForkSessionRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Fork a session at a chosen user message (session-rewind.md §5.1).
    409 responses carry a structured `{reason, backend}` body."""
    try:
        fork = await session_manager.fork_session(
            session_id,
            req.rewind_to_msg_seq,
            revert_files=req.revert_files,
            label=req.label,
            user_id=user_id,
        )
    except ForkError as e:
        raise HTTPException(
            e.status_code, detail={"reason": e.reason, "message": str(e)}
        )
    except BackendForkNotSupported as e:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "reason": "fork_not_supported_on_backend",
                "backend": e.backend,
            },
        )
    return session_info(fork)


@router.post(
    "/{session_id}/duplicate",
    response_model=SessionInfo,
    status_code=status.HTTP_201_CREATED,
)
async def duplicate_session(
    session_manager: SessionMgr,
    session_id: str,
    req: DuplicateSessionRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """`/fork`: duplicate a session onto an independent full copy of its working
    directory (session-fork.md). The parent is left untouched. 409
    responses carry a structured `{reason}` / `{reason, backend}` body."""
    try:
        fork = await session_manager.duplicate_session(
            session_id, label=req.label, user_id=user_id
        )
    except ForkError as e:
        raise HTTPException(
            e.status_code, detail={"reason": e.reason, "message": str(e)}
        )
    except BackendForkNotSupported as e:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "reason": "fork_not_supported_on_backend",
                "backend": e.backend,
            },
        )
    return session_info(fork)


@router.post("/{session_id}/reset")
async def reset_session(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    _own_session(session_manager, session_id, user_id)
    try:
        await session_manager.reset_session(session_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return {"status": "ok"}


@router.post(
    "/{session_id}/archive",
    response_model=SessionInfo,
    status_code=status.HTTP_201_CREATED,
    responses={500: {"model": SessionArchiveResult}},
)
async def archive_session(
    session_manager: SessionMgr,
    session_id: str,
    replace: bool = Query(True),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Archive the current session and return a fresh one.

    Same name / working_dir / credential_id as the archived session,
    but a brand-new id and no message history. Schedules
    mappings repoint from old to new so user-facing automation
    continues uninterrupted.

    `?replace=false` archives without a successor — the sidebar's archive
    button, which puts a conversation away rather than restarting it — and
    answers 204. Either way the history stays and `/unarchive` brings it back.
    """
    _own_session(session_manager, session_id, user_id)
    try:
        new = await session_manager.archive_session(session_id, replace=replace)
    except SessionArchiveFailed as error:
        return JSONResponse(error.result.model_dump(), status_code=500)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    if new is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return session_info(new)


@router.get("/{session_id}/restoration", response_model=SessionRestoreStatus)
async def restoration_status(
    session_manager: SessionMgr, session_id: str,
    operation_id: str | None = Query(None, min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$"),
    service_generation: str | None = Query(None, min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$"),
    user_id: ScopeUser = None, _: str = Depends(verify_token),
):
    if (operation_id is None) != (service_generation is None):
        raise HTTPException(422, "Both restore identity fields are required")
    request = SessionRestoreRequest(operation_id=operation_id, service_generation=service_generation) if operation_id and service_generation else None
    try:
        return await session_manager.browser_restore_status(session_id, user_id, request)
    except RestoreRefused as error:
        raise HTTPException(error.status_code, str(error))


@router.post("/{session_id}/restoration/seal", response_model=SessionRestoreStatus)
async def seal_restoration(
    session_manager: SessionMgr, session_id: str, request: SessionRestoreRequest,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
):
    try:
        return await session_manager.browser_restore_status(session_id, user_id, request, seal=True)
    except RestoreRefused as error:
        raise HTTPException(error.status_code, str(error))


@router.post("/{session_id}/unarchive", response_model=SessionRestoreStatus)
async def unarchive_session(
    session_manager: SessionMgr,
    session_id: str,
    request: SessionRestoreRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Restore once under an original identity; lost replies are queried or sealed."""
    try:
        result = await session_manager.browser_restore(session_id, user_id, request)
    except RestoreRefused as error:
        raise HTTPException(error.status_code, str(error))
    if result.state == "sealed":
        return JSONResponse(result.model_dump(), status_code=409)
    return result
