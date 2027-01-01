"""Authenticated knowledge API shared by human clients and task-scoped agents."""

from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.dependencies.utils import request_body_to_args, request_params_to_args
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ..aio import complete_cleanup
from ..auth import verify_token
from ..deps import ScopeUser, SessionMgr
from ..mcp_identity import McpScope, permits_session_tool, scope_is_authorized, verify
from ..wiki import WikiError, registry
from ..wiki.caller import AppBinding, WikiCaller
from ..wiki.contracts import (
    IMAGE_MEDIA_TYPES,
    CreationRequest,
    GrantReadmissionRequest,
    GuideModule,
    JobControlRequest,
    JobDetail,
    JobOutputPage,
    MaintenanceBatchRequest,
    MaintenanceSelectionRequest,
    QueryKind,
    ReadBatch,
    ReadView,
    ReviewObservation,
    Revision,
    Source,
)
from ..wiki.curation import WikiCuration
from ..wiki.effects import WikiEffects
from ..wiki.history import WikiHistory
from ..wiki.jobs import WikiJobs
from ..wiki.store import open_wiki_file
from ..wiki.tasks import tasks
from ..workspace import confine

router = APIRouter(prefix="/api/wiki", tags=["wiki"])
app_router = APIRouter(tags=["wiki-app"])


@app_router.api_route(
    "/apps/{app_id}/wiki/{operation:path}",
    methods=["GET", "POST", "PUT"],
    include_in_schema=False,
)
async def app_wiki(request: Request, app_id: str, operation: str, session_mgr: SessionMgr):
    from pydantic import ValidationError

    from .applications import _application_for_request, _get_manager

    row = await _application_for_request(request, app_id, capture_owner=True)
    user_id = row.get("user_id")
    registration = await registry.run_sync(registry.config, user_id)
    if registration.get("app_id") != app_id:
        raise WikiError("This application is not bound to this wiki", 403)
    # Capture original eligibility before waiting for any request body. A later
    # A -> B -> A binding is a new registration, even for the same application.
    request.state.wiki_caller = WikiCaller(
        app_binding=AppBinding(app_id, registration["registration_generation"]),
        account=request.state.app_owner_access,
    )
    route, path = _app_route(request.method, operation)
    function = route.endpoint
    if request.method != "GET" and function not in (read_many, snapshot):
        request.state.wiki_effects = await _wiki_effects(request, user_id, _get_manager())
    kwargs: dict[str, Any] = {"request": request, "user_id": user_id, "_": "app", **path}
    if function is retry_job:
        kwargs["session_mgr"] = session_mgr
    try:
        query, errors = request_params_to_args(route.dependant.query_params, request.query_params)
        if errors:
            raise WikiError(f"Invalid knowledge request: {errors}", 422)
        kwargs |= query
        if route.dependant.body_params:
            raw = await request.body()
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            is_json = not content_type or content_type == "application/json" or (
                content_type.startswith("application/") and content_type.endswith("+json")
            )
            payload = (await request.json() if is_json else raw) if raw else None
            body, errors = await request_body_to_args(route.dependant.body_params, payload, route._embed_body_fields)
            if errors:
                raise WikiError(f"Invalid knowledge request: {errors}", 422)
            kwargs |= body
    except (ValueError, KeyError, ValidationError) as exc:
        raise WikiError(f"Invalid knowledge request: {exc}", 422)
    # The bound application shares the operation handlers with the account API.
    import inspect

    if inspect.iscoroutinefunction(function):
        return await function(**kwargs)

    def dispatch():
        if function in (get_config, maintenance_status, get_maintenance_selection, snapshot):
            return function(**kwargs)
        # Prepare before taking business locks. Keep the original registration
        # through response construction and delivery accounting, including batches.
        store = registry.store(user_id)
        if function in (list_jobs, get_job, job_details):
            # SQLite metadata stays available while Sapphire owns the vault.
            guard = store.operation()
        else:
            guard = WikiHistory(store).locked(shared=function in (history, snapshots, image))
        with guard, registry.registered(user_id, store, caller=request.state.wiki_caller):
            result = function(**kwargs)
            request.state.wiki_caller.require_access()
            return result

    return await registry.run_sync(dispatch)


def _mcp_scope(request: Request) -> McpScope | None:
    from .applications import _presented_token

    return verify(_presented_token(request))


def wiki_tool(name: str):
    async def authorize(request: Request, token: str = Depends(verify_token)) -> str:
        scope = verify(token)
        if scope is not None and scope.run_lease_id is not None:
            if not await permits_session_tool(scope, "wiki", name):
                raise WikiError("Wiki tool is unavailable to the original Run", 403)
            request.state.wiki_tool = name
        return token

    return authorize


def access(
    request: Request,
    *,
    human_only: bool = False,
):
    scope = _wiki_caller(request).scope
    if scope:
        if human_only:
            raise WikiError("This operation requires the account owner", 403)
        return tasks.call(tasks.require(scope), scope)
    return None


class WikiConfig(BaseModel):
    root: str
    curator_agent_id: str
    app_id: str | None = None


class RecoveryRetention(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc: str = Field(min_length=1, max_length=512)
    path: str = Field(min_length=1, max_length=4096)
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecoveryPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retain: list[RecoveryRetention] = Field(default_factory=list, max_length=5000)


class RecoveryApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.get("/recovery")
def recovery_inspect(request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    access(request, human_only=True)
    return registry.recoveries().inspect(user_id)


@router.post("/recovery/export")
async def recovery_export(request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    access(request, human_only=True)
    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(
        lambda: registry.recoveries().export(user_id, caller=effects.caller)
    )


@router.post("/recovery/plan")
async def recovery_plan(body: RecoveryPlan, request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    access(request, human_only=True)
    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(
        lambda: registry.recoveries().plan(user_id, [entry.model_dump() for entry in body.retain], caller=effects.caller)
    )


@router.get("/recovery/{recovery_id}/plan")
def recovery_full_plan(recovery_id: str, request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    access(request, human_only=True)
    return registry.recoveries().full_plan(user_id, recovery_id)


@router.post("/recovery/{recovery_id}/approve")
async def recovery_approve(recovery_id: str, body: RecoveryApproval, request: Request,
                     user_id: ScopeUser = None, _: str = Depends(verify_token)):
    access(request, human_only=True)
    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(
        lambda: registry.recoveries().approve(user_id, recovery_id, body.plan_hash, caller=effects.caller)
    )


@router.post("/recovery/{recovery_id}/apply")
async def recovery_apply(recovery_id: str, body: RecoveryApproval, request: Request,
                   user_id: ScopeUser = None, _: str = Depends(verify_token)):
    access(request, human_only=True)
    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(
        lambda: registry.recoveries().apply(user_id, recovery_id, body.plan_hash, caller=effects.caller)
    )


@router.get("/recovery/{recovery_id}")
def recovery_status(recovery_id: str, request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    access(request, human_only=True)
    return registry.recoveries().status(user_id, recovery_id)


@router.get("/documents")
def documents(
    request: Request,
    kind: QueryKind | None = None,
    quality: str | None = None,
    source: str | None = None,
    include_assets: bool = False,
    directory: str | None = None,
    view: Literal["full", "compact"] = "full",
    cursor: str | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("list_documents")),
):
    task = access(request)
    return registry.store(user_id).documents(
        kind=kind,
        quality=quality,
        source=source,
        offset=offset,
        limit=limit,
        include_assets=include_assets,
        directory=directory,
        view=view,
        cursor=cursor,
        model_response=task is not None,
    )


@router.get("/graph")
def graph(
    request: Request,
    doc: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
    cursor: str | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("graph")),
):
    task = access(request)
    return registry.store(user_id).graph(doc, offset, limit, cursor, model_response=task is not None)


@router.get("/maintenance-status")
def maintenance_status(
    request: Request,
    doc: str | None = None,
    directory: str = "Library",
    view: Literal["state", "links"] = "state",
    limit: int = Query(20, ge=1, le=50),
    cursor: str | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("maintenance_status")),
):
    from ..wiki.maintenance_observation import status

    return status(user_id, caller=_wiki_caller(request),
                  doc=doc, directory=directory, view=view, limit=limit, cursor=cursor)


@router.post("/maintenance-selections")
async def create_maintenance_selection(
    body: MaintenanceSelectionRequest,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("maintenance_select")),
):
    from ..wiki.maintenance_observation import create

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(create, user_id, caller=effects.caller, directory=body.directory, limit=body.limit)


@router.get("/maintenance-selections/{selection_id}")
def get_maintenance_selection(
    selection_id: str,
    request: Request,
    limit: int | None = Query(None, ge=1, le=200),
    cursor: str | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("maintenance_selection")),
):
    from ..wiki.maintenance_observation import read

    return read(user_id, selection_id, caller=_wiki_caller(request),
                limit=limit, cursor=cursor)


@router.put("/config")
async def configure_wiki(
    body: WikiConfig,
    request: Request,
    session_manager: SessionMgr,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    access(request, human_only=True)
    effects = await _wiki_effects(request, user_id)
    if session_manager.db is None:
        raise HTTPException(404, "Curator agent not found")
    from ..sessions.runtime_types import SessionAdmissionClosed

    try:
        async with session_manager.agent_binding_admission(body.curator_agent_id, user_id) as binding:
            return await _save_wiki_config(body, session_manager, user_id, effects, binding)
    except SessionAdmissionClosed as error:
        raise HTTPException(404, "Curator agent not found") from error


async def _save_wiki_config(
    body: WikiConfig, session_manager: SessionMgr, user_id: str | None, effects: WikiEffects, binding: Future[None],
):
    def authorize():
        effects.caller.require_access()
        if binding.cancelled():
            raise HTTPException(404, "Curator agent not found")

    @contextmanager
    def publication():
        if not binding.set_running_or_notify_cancel():
            raise HTTPException(404, "Curator agent not found")
        try:
            yield
        finally:
            binding.set_result(None)

    roots = await session_manager._owner_extra_roots(user_id)

    def configure():
        root = confine(body.root, user_id=user_id, extra_roots=roots)
        return registry.configure(user_id, Path(root), body.curator_agent_id, body.app_id,
                                  authorize=authorize, publication=publication)

    async def commit():
        return await effects.run_sync(configure)

    if body.app_id:
        from ..applications import ApplicationError
        from .applications import _get_manager

        manager = _get_manager()
        application = await session_manager.input_database().get_application(body.app_id, user_id)
        if application is None:
            raise WikiError("Application not found", 404)
        try:
            # The App owns a shielded task. Keep the curator registered until
            # that task has joined the Wiki writer, even if HTTP is cancelled.
            return await complete_cleanup(manager.run_effect(body.app_id, user_id, commit))
        except ApplicationError as error:
            raise WikiError(error.message, error.status_code) from error
    return await commit()


@router.get("/config")
def get_config(
    request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    access(request, human_only=True)
    caller = _wiki_caller(request)
    if caller.app_binding is None:
        return registry.config(user_id)
    with registry.registration_lock(user_id):
        config = registry.config(user_id)
        caller.require_binding(config)
        return config


@router.get("/info")
def info(request: Request, view: ReadView = "full", user_id: ScopeUser = None, _: str = Depends(wiki_tool("info"))):
    from ..wiki.capabilities import CAPABILITIES
    from ..wiki.read_response import COMPACT_ERROR_LIMIT, compact_index
    from ..wiki.retention import POLICY
    from ..wiki.workflow import view as policy_view

    task = access(request)
    config = registry.config(user_id)
    store = registry.store(user_id)
    store.synchronize()
    current = policy_view(task) if task else None
    state = store.index_state(error_limit=COMPACT_ERROR_LIMIT if view == "compact" else None)
    return {
        "vault_id": config["vault_id"],
        "curator_agent_id": config["curator_agent_id"],
        "organization": "Library categories, Key note, concept tags, useful links",
        "mode": task.mode if task else "human",
        "history_policy": POLICY,
        "snapshot_creation_enabled": False,
        "capabilities": CAPABILITIES,
        "writable_files": current.card.get("writable_files", []) if current else [],
        "allowed_new_paths": current.card.get("allowed_new_paths", []) if current else [],
        "grant_version": current.card.get("grant_version") if current else None,
        **({"operation": current.card} if current else {}),
        "excluded": [
            "PDF processing",
            "Codex Skills",
            "temporary/static assets in default results",
        ],
        **(compact_index(state) if view == "compact" else state),
    }


@router.get("/index-errors")
def index_errors(
    request: Request,
    limit: int = Query(100, ge=1, le=100),
    cursor: str | None = None,
    user_id: ScopeUser = None,
    token: str = Depends(wiki_tool("index_errors")),
):
    from anyio import from_thread

    from ..deps import resolve_principal

    caller = _wiki_caller(request)
    original = access(request)
    try:
        with registry.using(user_id) as (store, registration):
            result = store.index_errors(user_id, limit=limit, cursor=cursor)
            with registry.registered(user_id, store, registration):
                caller.task(user_id, registration, original=original)
        # Finish all blocking Wiki work before the last credential check.
        # Never wait on the event loop while holding a registration lock.
        principal = from_thread.run(resolve_principal, token)
        if principal is None or principal.user_id != user_id:
            raise HTTPException(401, "Wiki read access expired")
        if principal.scope is not None:
            tasks.caller(user_id, principal.scope, registration, original=original)
        return result
    except WikiError as exc:
        if exc.status in {404, 409, 503}:
            exc.response.setdefault("hint", "Index error list incomplete. Discard earlier pages and restart when "
                                    "available. If unstable, report coverage as unknown.")
        raise


@router.get("/guide")
def get_guide(request: Request, module: GuideModule, known_context_digest: str | None = None, user_id: ScopeUser = None, _: str = Depends(wiki_tool("load_guide"))):
    from ..wiki.workflow import view

    task = access(request)
    scope = _wiki_caller(request).scope
    if task is None or scope is None or task.user_id != user_id:
        raise WikiError("Wiki guides require an active authorized turn", 403)
    current = view(task)
    response = current.guide_response(module, known_context_digest)
    if task.job_id:
        response['reading'] = tasks.reading_summary(task, registry.store(user_id))
    return response


class SearchSection(BaseModel):
    title: str
    start: int
    end: int
    line_start: int
    line_end: int


class SearchItem(BaseModel):
    id: str
    path: str
    revision: str
    title: str
    kind: str
    quality: str
    metadata: dict[str, Any]
    pages: list[dict]
    stale: bool
    characters: int
    snippet: str
    snippet_start: int
    score: float
    section: SearchSection
    sections: list[SearchSection]
    freshness: Literal["indexed", "live"]


class CompactSearchSection(BaseModel):
    id: str
    heading_path: list[str]
    section_role: str
    start: int
    end: int


class CompactSearchItem(BaseModel):
    id: str
    uid: str | None
    path: str
    title: str
    doc_role: str
    description: str
    revision: str
    freshness: Literal["indexed"]
    matched_fields: list[str]
    sections: list[CompactSearchSection]
    matched_section_count: int
    snippet: str
    snippet_start: int
    stale: bool | None = None
    resource_error: Literal["document_too_large"] | None = None
    error: str | None = None


class SearchResult(BaseModel):
    items: list[SearchItem | CompactSearchItem]
    total: int
    next_offset: int | None
    index_status: str
    index_errors: list[dict[str, str]]
    index_error_count: int
    index_errors_truncated: bool = False
    match_mode: str
    match_explanation: str
    query_terms: list[str]
    index_epoch: int
    index_checked_at: str | None
    pending_changes: int
    view: str
    intent: str
    next_cursor: str | None


@router.get("/search", response_model=SearchResult, response_model_exclude_unset=True)
def search(
    request: Request,
    query: str,
    limit: int = Query(12, ge=1, le=50),
    offset: int = Query(0, ge=0),
    kind: QueryKind | None = None,
    include_assets: bool = False,
    directory: str | None = None,
    intent: Literal["lookup", "question", "overview", "compare"] | None = None,
    view: Literal["full", "compact"] = "full",
    cursor: str | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("search")),
):
    task = access(request)
    result = registry.store(user_id).search(query, limit, offset, kind, include_assets, directory, intent, view, cursor, model_response=task is not None)
    # This is the exact fitted model projection: bypass response_model's later
    # defaults/filtering, which could grow the envelope or erase clipping flags.
    # Preserve the existing human envelope default, while absent compact item
    # warnings remain absent through the typed response projection.
    return JSONResponse(result) if task is not None else {"index_errors_truncated": False, **result}


@router.get("/read")
def read(
    request: Request,
    doc: str,
    start: int = Query(0, ge=0),
    length: int = Query(16000, ge=1, le=24000),
    expected_revision: str | None = None,
    expected_text_revision: str | None = None,
    page: int | None = Query(None, ge=1),
    view: ReadView = "full",
    location: str | None = None,
    source_cursor: str | None = None,
    source_limit: int = Query(8, ge=1, le=20),
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("read")),
):
    from ..wiki.reading import read as read_document

    return read_document(registry.store(user_id), doc, user_id, start=start, length=length,
                         expected_text_revision=expected_text_revision,
                         expected_revision=expected_revision, page=page, view=view, location=location,
                         source_cursor=source_cursor, source_limit=source_limit, task=access(request))


@router.post("/read-many", operation_id="wiki_read_many")
def read_many(body: ReadBatch, request: Request, user_id: ScopeUser = None, _: str = Depends(wiki_tool("read_many"))):
    from ..wiki.batch_read import read_many

    return read_many(registry.store(user_id), body.items, body.budget_chars, access(request),
                     view=body.view, reuse_delivered=body.reuse_delivered, user_id=user_id)


@router.get("/image")
def image(
    request: Request,
    path: str,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("inspect_image")),
):
    access(request)
    store = registry.store(user_id)
    target = store.path(path)
    mime = IMAGE_MEDIA_TYPES.get(target.suffix.lower())
    if mime is None:
        raise WikiError(
            "Inspect associated PNG/JPEG/WebP/GIF images; PDF content is excluded", 422
        )
    from ..wiki.history import WikiHistory

    with WikiHistory(store).locked(shared=True):
        if not target.is_file():
            raise WikiError("Image not found", 404)
        limit = 10 * 1024 * 1024
        try:
            with open_wiki_file(target) as (source, _info):
                content = source.read(limit + 1)
        except OSError as error:
            raise WikiError("Image not found", 404) from error
        if len(content) > limit:
            raise WikiError("Image exceeds the 10 MiB reading limit", 413)
        return Response(content, media_type=mime, headers={"Cache-Control": "no-store"})


class Edit(BaseModel):
    path: str
    content: str
    expected_revision: str | None
    reason: str


def _wiki_caller(request: Request) -> WikiCaller:
    captured = getattr(request.state, "wiki_caller", None)
    return captured if captured is not None else WikiCaller(_mcp_scope(request), tool=getattr(request.state, "wiki_tool", None))


async def _wiki_effects(request: Request, user_id: str | None, applications=None) -> WikiEffects:
    from ..deps import get_user_manager, presented_token
    from ..users import token_digest

    captured = getattr(request.state, "wiki_effects", None)
    if captured is not None:
        captured.caller.require_access()
        return captured
    caller = _wiki_caller(request)
    if caller.app_binding is not None:
        caller.require_access()
        return WikiEffects(user_id, caller, applications)
    original_task = tasks.require(caller.scope) if caller.scope is not None else None
    if caller.scope is not None:
        if caller.scope.user_id != user_id or not await scope_is_authorized(caller.scope):
            raise WikiError("The original Wiki caller is no longer authorized", 403)
    digest = None if caller.scope is not None else token_digest(presented_token(request))
    account = await get_user_manager().db.capture_account_access(user_id, digest)
    if account is None:
        raise WikiError("The original Wiki credential is no longer authorized", 403)
    return WikiEffects(user_id, replace(caller, account=account, original_task=original_task), applications)


@router.put("/document")
async def edit_document(
    body: Edit,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.content_mutations import edit

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(edit, user_id, path=body.path, content=body.content, expected_revision=body.expected_revision,
                                  reason=body.reason, caller=effects.caller)


@router.get("/history")
def history(
    request: Request,
    path: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    access(request, human_only=True)
    store = registry.store(user_id)
    store.path(path)
    return WikiHistory(store).history(path, offset, limit)


class Restore(BaseModel):
    change_id: str
    expected_revision: str | None
    side: str = "before"


@router.post("/restore")
async def restore(
    body: Restore,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.content_mutations import restore

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(restore, user_id, change_id=body.change_id, expected_revision=body.expected_revision,
                                  side=body.side, caller=effects.caller)


@router.post("/snapshot")
def snapshot(
    request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    access(request, human_only=True)
    return WikiHistory(registry.store(user_id)).snapshot("Requested knowledge snapshot")


@router.get("/snapshots")
def snapshots(
    request: Request, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    access(request, human_only=True)
    return WikiHistory(registry.store(user_id)).snapshots()


class SnapshotRestore(BaseModel):
    snapshot_id: str
    paths: list[str]
    expected_revisions: dict[str, str | None]


@router.post("/snapshot/restore")
async def restore_snapshot(
    body: SnapshotRestore,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.content_mutations import restore_snapshot

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(restore_snapshot, user_id, snapshot_id=body.snapshot_id, paths=body.paths,
                                  expected_revisions=body.expected_revisions, caller=effects.caller)


class Publish(Edit):
    kind: str
    sources: list[Source] | None = None
    frontmatter_patch: dict[str, Any] | None = None
    tags: list[str] | None = None
    aliases: list[str] | None = None
    item_doc: str | None = None
    reservation_id: str | None = None


@router.post("/publish")
async def publish(
    body: Publish,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("publish")),
):
    from ..wiki.content_mutations import publish

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(publish, user_id, caller=effects.caller, **body.model_dump())


@router.get("/blocks")
def get_blocks(
    request: Request,
    doc: str,
    view: str = "full",
    ids: list[str] | None = Query(None),
    expected_revision: str | None = None,
    budget_chars: int | None = Query(None, ge=1, le=96000),
    offset: int = Query(0, ge=0),
    limit: int | None = Query(None, ge=1, le=100),
    start: int | None = None,
    tail: int | None = Query(None, ge=1, le=100),
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("blocks")),
):
    task = access(request)
    return WikiCuration(registry.store(user_id)).blocks(doc, view=view, ids=ids, expected_revision=expected_revision, budget_chars=budget_chars, offset=offset, limit=limit, start=start, tail=tail, task=task)


@router.post("/revise")
async def revise_document(body: Revision, request: Request, user_id: ScopeUser = None, _: str = Depends(wiki_tool("revise"))):
    from ..wiki.content_mutations import revise

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(revise, user_id, body, caller=effects.caller)


class Addition(BaseModel):
    before: int
    content: str
    sources: list[Source] = []


class Relation(Source):
    explanation: str


class Organize(BaseModel):
    path: str
    expected_revision: str
    key_note: str | None = None
    tags: list[str] | None = None
    relations: list[Relation] | None = None
    sources: list[Source] | None = None
    aliases: list[str] | None = None
    reuse_existing_summary: bool = False
    reason: str
    frontmatter_patch: dict[str, Any] | None = None
    item_doc: str | None = None


@router.post("/organize")
async def organize(
    body: Organize,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("organize")),
):
    from ..wiki.content_mutations import organize

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(organize, user_id, caller=effects.caller, **body.model_dump())


class Restructure(BaseModel):
    path: str
    expected_revision: str
    order: list[str]
    additions: list[Addition] = []
    reason: str
    frontmatter_patch: dict[str, Any] | None = None
    tags: list[str] | None = None
    aliases: list[str] | None = None
    item_doc: str | None = None


@router.post("/restructure")
async def restructure(
    body: Restructure,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("restructure")),
):
    from ..wiki.content_mutations import restructure

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(restructure, user_id, caller=effects.caller, **body.model_dump())


class Maintenance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str
    material: str = ""
    scope: str = "保留原文，补充 Key note、必要标签与关联"
    paths: list[str] = []
    target: str | None = None
    sources: list[Source] = []
    created_changes: dict[str, str] = {}
    review: ReviewObservation | None = None
    selection_id: str | None = None
    selection_ordinal: StrictInt | None = None
    creation: CreationRequest | None = None


@router.post("/maintain")
async def maintain(
    body: Maintenance,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("maintain")),
):
    from ..wiki.maintenance_admission import submit

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(
        submit, user_id,
        body.idempotency_key,
        body.material,
        body.scope,
        body.paths,
        body.target,
        [s.model_dump() for s in body.sources],
        body.created_changes,
        review=body.review.model_dump() if body.review is not None else None,
        caller=effects.caller,
        selection_id=body.selection_id,
        selection_ordinal=body.selection_ordinal,
        creation=body.creation.model_dump() if body.creation is not None else None,
    )


@router.post("/maintain-batch")
async def maintain_batch(body: MaintenanceBatchRequest, request: Request, user_id: ScopeUser = None, _: str = Depends(wiki_tool("maintain_batch"))):
    from ..wiki.maintenance_admission import submit_batch

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(submit_batch, user_id, body.selection_id, body.ordinals, caller=effects.caller)


class Curate(BaseModel):
    idempotency_key: str
    scope: str = "全量来源登记、保留原文和路径、主题与概念组织、质量问题记录"


@router.post("/curate")
async def curate(
    body: Curate,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.maintenance_admission import curate

    effects = await _wiki_effects(request, user_id)
    return await effects.run_sync(curate, user_id, body.idempotency_key, body.scope, caller=effects.caller)


@router.get("/jobs")
def list_jobs(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    view: Literal["compact", "full"] = "full",
    idempotency_key: str | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("jobs")),
):
    task = access(request)
    return WikiJobs(user_id).list(offset, limit, view=view, idempotency_key=idempotency_key, model_response=task is not None)


@router.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    request: Request,
    view: Literal["compact", "full"] = "full",
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("jobs")),
):
    task = access(request)
    if view not in {"compact", "full"}:
        raise WikiError("Invalid maintenance view", 422)
    result = WikiJobs(user_id).get(job_id)
    if view == "compact":
        result = WikiJobs.summary(result, exact_key=task is not None)
        if task is not None:
            from ..wiki.model_response import fit_prefix

            return fit_prefix(lambda _: result, 0)
    return result


@router.get("/jobs/{job_id}/details", response_model=JobDetail)
def job_details(
    job_id: str, request: Request, attempt: int | None = Query(None, ge=0),
    offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100),
    user_id: ScopeUser = None, _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.job_details import detail

    return detail(WikiJobs(user_id), job_id, attempt=attempt, offset=offset, limit=limit)


@router.get("/jobs/{job_id}/outputs/{receipt_id}", response_model=JobOutputPage)
def job_output(
    job_id: str, receipt_id: str, request: Request, attempt: int = Query(ge=0),
    view: Literal["history", "current"] = "history", start: int = Query(0, ge=0),
    length: int = Query(16000, ge=1, le=24000), expected_revision: str | None = None,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.job_details import output_page

    return output_page(WikiJobs(user_id), job_id, receipt_id, attempt=attempt, view=view,
                       start=start, length=length, expected_revision=expected_revision)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(
    job_id: str,
    request: Request,
    body: JobControlRequest | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("cancel_job")),
):
    from ..wiki.job_controls import control

    return await control(user_id, job_id, "cancel", body.model_dump() if body else {},
                         effects=await _wiki_effects(request, user_id))


@router.post("/jobs/{job_id}/retry")
async def retry_job(
    job_id: str,
    request: Request,
    session_mgr: SessionMgr,
    body: JobControlRequest | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(wiki_tool("retry_job")),
):
    from ..wiki.job_controls import control

    return await control(user_id, job_id, "retry", body.model_dump() if body else {}, manager=session_mgr,
                         effects=await _wiki_effects(request, user_id))


@router.post("/jobs/{job_id}/verify")
async def verify_job(
    job_id: str, request: Request, body: JobControlRequest,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.job_controls import control

    return await control(user_id, job_id, "verify", body.model_dump(),
                         effects=await _wiki_effects(request, user_id))


@router.post("/jobs/{job_id}/readmit")
async def readmit_job(
    job_id: str,
    body: GrantReadmissionRequest,
    request: Request,
    session_mgr: SessionMgr,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    access(request, human_only=True)
    from ..wiki.job_controls import control

    return await control(user_id, job_id, "readmit", body.model_dump(), manager=session_mgr,
                         effects=await _wiki_effects(request, user_id))


def _app_operations() -> Iterator[tuple[str, list[str], APIRoute]]:
    """Only the listed method and handler pairs are available to bound apps."""
    allowed: dict[str, tuple[Callable[..., Any], ...]] = {
        "GET": (get_config, info, image, search, read, get_blocks, history, list_jobs, documents,
                graph, maintenance_status, snapshots, get_maintenance_selection, get_job, job_details, job_output),
        "POST": (read_many, restore, publish, restructure, organize, revise_document, snapshot, maintain,
                 curate, create_maintenance_selection, maintain_batch, restore_snapshot, cancel_job, retry_job, verify_job),
        "PUT": (edit_document,),
    }
    for method, handlers in allowed.items():
        for handler in handlers:
            # Require an unambiguous registration. A public alias needs its own access decision.
            route, = (r for r in router.routes
                      if isinstance(r, APIRoute) and r.endpoint is handler and method in r.methods)
            yield method, route.path_format.removeprefix(router.prefix + "/").split("/"), route


_APP_OPERATIONS = tuple(_app_operations())


def _app_route(method: str, operation: str) -> tuple[APIRoute, dict[str, str]]:
    # Empty identifiers reach app parameter validation and domain errors.
    # Public path regexes would reject them before those checks.
    parts = operation.split("/")
    for verb, template, route in _APP_OPERATIONS:
        if verb != method or len(template) != len(parts):
            continue
        path = {}
        for field, value in zip(template, parts, strict=True):
            if field.startswith("{"):
                path[field[1:-1]] = value
            elif field != value:
                break
        else:
            return route, path
    raise WikiError("Knowledge operation not found", 404)
