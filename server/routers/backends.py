"""Backend catalog and account-scoped discovery of model controls."""

import asyncio
from collections.abc import Coroutine
from dataclasses import replace
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from ..aio import drain_cancelled
from ..auth import verify_token
from ..backend_metadata import CredentialStyle
from ..credential_bindings import CredentialBindingError
from ..deps import HeaderAccountId, SessionMgr
from ..harness.events import HarnessOneshotError
from ..harness.managed_process import ProbeExitError
from ..harness.model_settings import (
    ModelAdmission,
    ModelSettings,
    model_settings_for,
)
from ..harness.profile import OneshotIsolation, ToolPolicySupport
from ..models import BackendKind, IdlePolicySource, ModelProbeUnavailable, SessionUpdate
from ..sessions.configuration import (
    SessionConfigurationError,
)
from ..workspace import WorkspaceError, confine

router = APIRouter(prefix="/api/backends", tags=["backends"])


class BackendIdlePolicy(BaseModel):
    hard_seconds: int = Field(description="Effective idle timeout. Zero disables both idle checks.")
    soft_seconds: int | None = Field(description="Effective soft warning threshold, or null when disabled.")
    profile_hard_seconds: int | None = Field(description="Idle limit supplied by the runtime profile, if any.")
    profile_soft_seconds: int | None = Field(description="Warning threshold before applying the effective idle limit.")
    source: IdlePolicySource
    global_below_profile: bool = Field(description="The global setting overrides a larger runtime profile limit.")


class BackendCatalog(BaseModel):
    supported: list[str] = Field(description="Registered runtime profiles, including uninstalled engines.")
    available: list[str] = Field(description="Registered engines whose conversation CLI resolves on this host.")
    models: dict[str, list[str]]
    default: str = Field(description="Deployment preference for new agents.")
    tool_policy: dict[str, ToolPolicySupport]
    credential_style: dict[str, CredentialStyle]
    can_oneshot: dict[str, bool]
    oneshot_isolation: dict[str, OneshotIsolation | None]
    display_name: dict[str, str]
    idle_policy: dict[str, BackendIdlePolicy]
    overall_limit_seconds: int = Field(description="Maximum logical turn duration across attempts. Zero disables the limit.")


class ConversationModelPreview(BaseModel):
    mode: Literal["saved", "update", "create"]
    settings: SessionUpdate


async def _observe_catalog(request: Request, read: Coroutine[Any, Any, ModelSettings]) -> ModelSettings:
    """A disconnected HTTP client withdraws just its own discovery waiter."""
    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    observer = asyncio.create_task(read)
    closed = asyncio.create_task(disconnected())
    try:
        await asyncio.wait((observer, closed), return_when=asyncio.FIRST_COMPLETED)
        if observer.done():
            return observer.result()
        closed.result()
        raise HTTPException(499, "Model lookup cancelled.")
    finally:
        try:
            await drain_cancelled(observer, "model lookup")
        finally:
            await drain_cancelled(closed, "model lookup disconnect")


@router.get("/{backend}/models", response_model=ModelSettings, responses={503: {"model": ModelProbeUnavailable}})
async def model_settings(
    request: Request, response: Response, session_manager: SessionMgr, backend: BackendKind,
    credential_id: str | None = None, user_id: HeaderAccountId = None,
    saved_model: Annotated[list[str] | None, Query(max_length=2)] = None,
    session_id: Annotated[str | None, Query(min_length=1)] = None,
    cwd: Annotated[str | None, Query(max_length=4096, pattern=r"^[^\x00]*$")] = None,
    model: Annotated[str | None, Query(max_length=512)] = None, refresh: bool = False,
    preview: Annotated[str | None, Query(max_length=4096)] = None,
    candidates_only: bool = False,
    bearer: str = Depends(verify_token),
):
    try:
        assert session_manager.db is not None
        if candidates_only and (backend != BackendKind.antigravity_cli or refresh):
            raise HTTPException(400, "Cached candidates require Antigravity without refresh.")
        scoped = session_id is not None or cwd is not None
        if scoped and user_id is None:
            raise HTTPException(403, "Model discovery requires an account")
        roots = await session_manager._owner_extra_roots(user_id) if scoped else []
        session = session_manager.get_session(session_id, user_id) if session_id else None
        if session_id and session is None:
            raise HTTPException(404, "Session not found")
        directory = confine(cwd, user_id=user_id, extra_roots=roots) if cwd is not None else None
        if session is not None:
            session_directory = confine(session.working_dir, user_id=user_id, extra_roots=roots)
            if directory is not None and directory != session_directory:
                raise HTTPException(400, "The directory differs from the conversation's working directory")
            if session_directory != session.working_dir:
                raise HTTPException(409, "The conversation's working directory changed")
            directory = session_directory

        if preview is not None:
            if backend != BackendKind.antigravity_cli or session is None:
                raise HTTPException(400, "Configuration preview requires an Antigravity conversation or draft.")
            if credential_id is not None or model is not None:
                raise HTTPException(400, "Provide model and sign-in in the configuration preview.")
            try:
                requested = ConversationModelPreview.model_validate_json(preview)
            except ValidationError as error:
                raise HTTPException(422, "Invalid configuration preview.") from error
            read = session_manager.preview_model_settings(
                session, backend.value, requested.mode, requested.settings, bearer=bearer, refresh=refresh,
                candidates_only=candidates_only,
            )
        else:
            admission = None
            if session is not None and backend == BackendKind.antigravity_cli:
                def check_session() -> None:
                    session_manager.require_independent_session_admission(session)
                    if session.working_dir != directory:
                        raise HTTPException(409, "The conversation's working directory changed.")

                admission = ModelAdmission(("Session", id(session)), check_session)
            read = model_settings_for(
                session_manager.db, backend.value, credential_id, user_id, working_dir=directory,
                model=model, refresh=refresh, account_bearer=bearer, require_live=admission,
                candidates_only=candidates_only,
            )
        catalog = await _observe_catalog(request, read) if backend == BackendKind.antigravity_cli else await read
        response.headers["Cache-Control"] = "no-store"
        if catalog.directory_revision is not None:
            response.headers["X-Model-Revision"] = catalog.directory_revision
        if catalog.remaining_ms is not None and catalog.observed_at is not None:
            response.headers["X-Model-Valid-Ms"] = str(catalog.remaining_ms())
            response.headers["X-Model-Observed"] = str(catalog.observed_at)
        return replace(catalog, saved_model_options=catalog.options_for_saved_models(saved_model or []))
    except SessionConfigurationError as error:
        detail = {"code": error.code, "message": str(error)} if error.code else str(error)
        raise HTTPException(error.status_code, detail) from error
    except CredentialBindingError as error:
        raise HTTPException(404 if str(error) == "Credential not found" else 400, str(error)) from error
    except WorkspaceError as error:
        raise HTTPException(403, "Check your working directory and account access before retrying.") from error
    except ProbeExitError as error:
        return JSONResponse({"detail": str(error), "code": error.code}, status_code=503, headers={"Cache-Control": "no-store"})
    except HarnessOneshotError as error:
        if error.code == "model_scope_changed":
            raise HTTPException(503, {"code": error.code, "message": str(error)}) from error
        raise HTTPException(403 if error.code == "unauthorized" else 503, str(error)) from error
