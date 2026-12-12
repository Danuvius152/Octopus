"""Backend catalog and account-scoped discovery of model controls."""

from dataclasses import replace
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError

from ..auth import verify_token
from ..backend_metadata import CredentialStyle
from ..credential_bindings import CredentialBindingError
from ..deps import ScopeUser, SessionMgr
from ..harness.events import HarnessOneshotError
from ..harness.model_settings import (
    ModelSettings,
    model_settings_for,
)
from ..harness.profile import OneshotIsolation, ToolPolicySupport
from ..models import BackendKind, IdlePolicySource, SessionUpdate
from ..sessions.configuration import (
    SessionConfigurationError,
)
from ..workspace import WorkspaceError, confine

router = APIRouter(prefix="/api/backends", tags=["backends"])


class BackendIdlePolicy(BaseModel):
    hard_seconds: int = Field(description="Effective idle timeout. Zero disables both idle checks.")
    soft_seconds: int | None = Field(description="Effective soft warning threshold, or null when disabled.")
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


@router.get("/{backend}/models", response_model=ModelSettings)
async def model_settings(
    session_manager: SessionMgr, backend: BackendKind,
    credential_id: str | None = None, user_id: ScopeUser = None,
    saved_model: Annotated[list[str] | None, Query(max_length=2)] = None,
    session_id: Annotated[str | None, Query(min_length=1)] = None,
    cwd: Annotated[str | None, Query(max_length=4096, pattern=r"^[^\x00]*$")] = None,
    model: Annotated[str | None, Query(max_length=512)] = None, refresh: bool = False,
    preview: Annotated[str | None, Query(max_length=4096)] = None,
    bearer: str = Depends(verify_token),
):
    try:
        assert session_manager.db is not None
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
            catalog = await session_manager.preview_model_settings(
                session, backend.value, requested.mode, requested.settings, bearer=bearer, refresh=refresh,
            )
        else:
            catalog = await model_settings_for(
                session_manager.db, backend.value, credential_id, user_id, working_dir=directory,
                model=model, refresh=refresh, account_bearer=bearer,
            )
        return replace(catalog, saved_model_options=catalog.options_for_saved_models(saved_model or []))
    except SessionConfigurationError as error:
        detail = {"code": error.code, "message": str(error)} if error.code else str(error)
        raise HTTPException(error.status_code, detail) from error
    except CredentialBindingError as error:
        raise HTTPException(404 if str(error) == "Credential not found" else 400, str(error)) from error
    except WorkspaceError as error:
        raise HTTPException(403, str(error)) from error
    except HarnessOneshotError as error:
        raise HTTPException(403 if error.code == "unauthorized" else 503, str(error)) from error
