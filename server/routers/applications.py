"""REST + static-file routes for applications (docs/implemented/applications.md §3/§5).

Two routers live here:

  * ``router`` — ``/api/applications``: the CRUD the sidebar and the create
    pane talk to. Bearer auth like every other API route.
  * ``static_router`` — ``/apps/{app_id}/{path}``: the application itself,
    streamed out of its directory. This one can't use plain bearer auth: an
    ``<iframe>`` sends no ``Authorization`` header, and neither do the app's
    own ``<script src>`` / ``fetch`` sub-requests. It accepts the bearer
    header, a ``?token=`` query param, or the ``octopus_app_token`` cookie the
    SPA sets (same-origin, ``path=/apps``) right before mounting the frame.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from collections.abc import AsyncGenerator, Callable
from importlib.resources import files
from urllib.parse import quote, unquote_to_bytes, urlencode

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import (
    Response,
    StreamingResponse,
)
from starlette.convertors import PathConvertor, register_url_convertor
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from .. import deps
from ..app_agent import APP_REQUEST_STATUS_PATH, AppAgentError, app_agent_manager
from ..app_backends import (
    BackendAbsentError,
    BackendCapacityError,
    BackendExitUnconfirmed,
    BackendUse,
    backend_supervisor,
)
from ..app_proxy import own_response
from ..applications import (
    ApplicationDeletedDuringCreation,
    ApplicationError,
    ApplicationManager,
    is_app_scope_token,
    resolve_static_path,
)
from ..deps import APP_TOKEN_COOKIE as APP_TOKEN_COOKIE
from ..deps import HeaderAccountId, SessionMgr
from ..models import (
    AppAgentInfo,
    AppAgentReply,
    AppAgentTurnRequest,
    AppConversation,
    AppConversationDetail,
    ApplicationBackend,
    ApplicationBuildRequest,
    ApplicationCreate,
    ApplicationRead,
    ApplicationUpdate,
    PinOrderRequest,
)
from ..users import owner_is_available
from .file_response import CheckedFileResponse

router = APIRouter(prefix="/api/applications", tags=["applications"])
static_router = APIRouter(tags=["applications"])


class _ProxyPath(PathConvertor):
    # Capture even a decoded newline so validation sees the entire suffix.
    regex = r"(?s:.*)"


register_url_convertor("app_proxy_path", _ProxyPath())
APP_AGENT_CHAT_PATH = "/apps/{app_id}/agent/chat"
APP_BACKEND_PROXY_PATH = "/apps/{app_id}/api/{path:app_proxy_path}"
APP_BACKEND_RESPONSE_STATE = "app_backend_response"

# Injected at startup (mirrors the agents/connectors routers).
_manager: ApplicationManager | None = None


def set_manager(mgr: ApplicationManager) -> None:
    global _manager
    _manager = mgr


def _get_manager() -> ApplicationManager:
    if _manager is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "applications not available"
        )
    return _manager


async def _read_rows(rows: list[dict]) -> list[ApplicationRead]:
    """Inspect files in one worker, then merge the live state on the loop."""
    manager = _get_manager()
    unstarted = {row["id"] for row in rows if backend_supervisor.get(row["id"]) is None}

    def inspect_files() -> list[tuple[dict, dict | None]]:
        return [
            (manager.presentation(row),
             backend_supervisor.describe_unstarted(row["id"], row["app_dir"]) if row["id"] in unstarted else None)
            for row in rows
        ]

    result = []
    for row, fallback in await asyncio.to_thread(inspect_files):
        live = backend_supervisor.get(row["id"])
        backend = live.public() if live is not None else fallback
        assert backend is not None
        result.append(ApplicationRead(**row, backend=ApplicationBackend(**backend)))
    return result


async def _read(row: dict) -> ApplicationRead:
    return (await _read_rows([row]))[0]


def _http_error(e: ApplicationError) -> HTTPException:
    return HTTPException(e.status_code, e.message)


# --------------------------------------------------------------------- API


@router.get("", response_model=list[ApplicationRead])
async def list_applications(
    archived: bool = False,
    user_id: HeaderAccountId = None,
):
    """Live applications by default; `?archived=true` returns only the
    archived ones (the Applications page's Archived section)."""
    rows = await _get_manager().list_applications(
        only_archived=archived, user_id=user_id, include_latest_build=True,
    )
    return await _read_rows(rows)


@router.post("", response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
async def create_application(
    req: ApplicationCreate,
    session_manager: SessionMgr,
    user_id: HeaderAccountId = None,
):
    # The owner comes from the agent, so the agent has to be the caller's — the
    # same rule a session follows, and for the same reason.
    assert session_manager.db is not None
    if await session_manager.db.get_agent_identity(req.agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    try:
        app_row = await _get_manager().create_application(**req.model_dump())
    except ApplicationDeletedDuringCreation as e:
        raise HTTPException(e.status_code, {
            "code": "application_deleted_during_creation", "application_id": e.app_id, "message": e.message,
        }) from e
    except ApplicationError as e:
        raise _http_error(e)
    return await _read(app_row)


@router.put("/pin-order", response_model=list[ApplicationRead])
async def reorder_application_pins(
    req: PinOrderRequest, user_id: HeaderAccountId = None
):
    """The sidebar order of the pinned applications (sidebar-pins.md).
    Returns every live application, so the caller replaces its list."""
    try:
        rows = await _get_manager().reorder_pins(req.ids, user_id)
    except ApplicationError as e:
        raise _http_error(e)
    return await _read_rows(rows)


@router.get("/{app_id}", response_model=ApplicationRead)
async def get_application(
    app_id: str, user_id: HeaderAccountId = None
):
    try:
        return await _read(await _get_manager().get_application(app_id, user_id, include_latest_build=True))
    except ApplicationError as e:
        raise _http_error(e)


@router.patch("/{app_id}", response_model=ApplicationRead)
async def update_application(
    app_id: str,
    req: ApplicationUpdate,
    user_id: HeaderAccountId = None,
):
    # exclude_unset so omitting a field leaves it untouched while explicitly
    # passing null clears a nullable one (icon).
    try:
        row = await _get_manager().update_application(
            app_id, user_id, **req.model_dump(exclude_unset=True)
        )
    except ApplicationError as e:
        raise _http_error(e)
    return await _read(row)


@router.post("/{app_id}/build", response_model=ApplicationRead)
async def build_application(
    app_id: str,
    req: ApplicationBuildRequest,
    user_id: HeaderAccountId = None,
):
    """Run another build turn in the application's build session."""
    try:
        row = await _get_manager().request_build(app_id, req.prompt, user_id)
    except ApplicationError as e:
        raise _http_error(e)
    return await _read(row)


@router.post("/{app_id}/archive", response_model=ApplicationRead)
async def archive_application(
    app_id: str, user_id: HeaderAccountId = None
):
    try:
        return await _read(await _get_manager().set_archived(app_id, True, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.post("/{app_id}/unarchive", response_model=ApplicationRead)
async def unarchive_application(
    app_id: str, user_id: HeaderAccountId = None
):
    try:
        return await _read(await _get_manager().set_archived(app_id, False, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.post("/{app_id}/pin", response_model=ApplicationRead)
async def pin_application(
    app_id: str, user_id: HeaderAccountId = None
):
    """Put the application in the sidebar, at the bottom of the pinned ones."""
    try:
        return await _read(await _get_manager().set_pinned(app_id, True, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.post("/{app_id}/unpin", response_model=ApplicationRead)
async def unpin_application(
    app_id: str, user_id: HeaderAccountId = None
):
    """Take the application out of the sidebar. It keeps serving."""
    try:
        return await _read(await _get_manager().set_pinned(app_id, False, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.delete("/{app_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_application(
    app_id: str,
    keep_files: bool = False,
    user_id: HeaderAccountId = None,
):
    try:
        await _get_manager().delete_application(
            app_id, keep_files=keep_files, user_id=user_id
        )
    except ApplicationError as e:
        raise _http_error(e)


# ------------------------------------------------------------ static serving


def _presented_token(request: Request) -> str:
    """The bearer this request carries on `/apps/*`."""
    return deps.presented_token(request)


async def _application_for_request(request: Request, app_id: str, *, query: bool = False, capture_owner: bool = False) -> dict:
    """The authorized application, after checking its owner's current state.

    Resolve the application's own capability or an account bearer.

    * the application's own **scoped token** (`X-Octopus-App-Token`, or as the
      bearer) — the credential a backend script is given so it can reach the
      agent API without ever holding a user's (app-agent-access.md §4). It is
      checked against `app_id`, so app A's token opens nothing of app B's, and
      it needs no owner filter because it already names one application;
    * an account's bearer limits lookup to the account's applications.
    """
    scoped = request.headers.get("x-octopus-app-token") or _presented_token(request)
    user_id = None
    app_token = is_app_scope_token(app_id, scoped)
    if not app_token:
        allowed, user_id = await deps.scope_user_id_for(_presented_token(request))
        if not allowed:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    manager = _get_manager()
    try:
        row = await manager.get_application(app_id, user_id)
    except ApplicationError as error:
        raise _http_error(error)
    if capture_owner:
        from ..users import token_digest

        digest = None if app_token else token_digest(_presented_token(request))
        request.state.app_owner_access = await manager._require_db().capture_account_access(row.get("user_id"), digest)
        available = request.state.app_owner_access is not None
    else:
        available = await owner_is_available(manager._require_db(), row.get("user_id"))
    if not available:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    if row.get("deletion") is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Application deletion is unfinished; retry deletion")
    if not query:
        try:
            manager.require_writer_exit(app_id)
        except ApplicationError as error:
            raise _http_error(error)
    return row


def _directory_redirect(request: Request) -> Response | None:
    scope = request.scope
    decoded_path = scope["path"]
    raw_path = scope.get("raw_path")
    safe_path_chars = "/:@!$&'()*+,;="
    path = quote(decoded_path, safe=safe_path_chars) if raw_path is None else raw_path.decode("latin-1")
    if path.endswith("/"):
        return None

    root_path = scope.get("root_path", "")
    if root_path and not decoded_path.startswith(f"{root_path}/"):
        path = quote(root_path.rstrip("/"), safe=safe_path_chars) + path
    elif server_root := scope.get("app_root_path", root_path):
        # Starlette adds child mounts to root_path. Uvicorn only prepends the
        # original server root; child mounts remain part of the request bytes.
        if raw_path is None:
            path = quote(server_root.rstrip("/") + decoded_path[len(server_root):], safe=safe_path_chars)
        else:
            literal_root = server_root.encode("utf-8")
            if raw_path.startswith(literal_root + b"/"):
                path = quote(server_root.rstrip("/"), safe=safe_path_chars) + path[len(literal_root):]
    query = scope["query_string"].decode("latin-1")
    location = f"{path}/?{query}" if query else f"{path}/"
    return Response(
        status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        headers={"Location": location, "Cache-Control": "no-store"},
    )


async def _serve(request: Request, app_id: str, path: str) -> Response:
    row = await _application_for_request(request, app_id)

    target = resolve_static_path(row["app_dir"], path or "")
    # A traversal attempt is a 404, not a 403: refusing differently would
    # confirm what exists outside the application directory.
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    is_directory = os.path.isdir(target)
    if is_directory:
        target = resolve_static_path(target, row["entrypoint"])
        if target is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    if not os.path.isfile(target):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    # A slash after either static alias enters a dedicated API route.
    if is_directory and path not in {"api", "wiki"}:
        redirect = _directory_redirect(request)
        if redirect is not None:
            return redirect

    media_type = mimetypes.guess_type(target)[0] or "application/octet-stream"
    return CheckedFileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": "no-store"},
    )


# Methods a backend may see. Everything a web app needs; nothing that would
# let a request method itself be a surprise.
_PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
MAX_PROXY_REQUEST_BYTES = 32 * 1024 * 1024


async def _proxy_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_PROXY_REQUEST_BYTES:
            raise HTTPException(413, "Application request body too large")
        body.extend(chunk)
    return bytes(body)


# Hop-by-hop headers belong to one connection and must not be forwarded, plus
# the ones we set ourselves.
_HOP_HEADERS = {
    b"connection", b"keep-alive", b"transfer-encoding", b"upgrade", b"trailer",
    b"proxy-authenticate", b"proxy-authorization", b"proxy-connection", b"te", b"content-length",
}


def _proxy_headers(raw: list[tuple[bytes, bytes]], *, inbound: bool) -> list[tuple[bytes, bytes]]:
    skip = _HOP_HEADERS | {
        field.strip().lower() for name, value in raw if name.lower() == b"connection"
        for field in value.split(b",")
    }
    if inbound:
        skip.update({b"host", b"cookie", b"authorization", b"x-octopus-app-token"})
    headers = []
    for name, value in raw:
        name = name.lower()
        if name in skip:
            continue
        if not inbound and name == b"set-cookie":
            cookie = value.partition(b"=")[0].strip(b" \t").lower()
            if cookie == APP_TOKEN_COOKIE.encode("ascii").lower():
                continue
        headers.append((name, value))
    return headers


def _prepare_proxy_response(request: Request, upstream: httpx.Response, response: Response) -> None:
    response.raw_headers[:0] = _proxy_headers(upstream.headers.raw, inbound=False)
    request.scope.setdefault("state", {})[APP_BACKEND_RESPONSE_STATE] = True


_MAX_PROXY_PATH_DECODE_PASSES = 8


def _backend_raw_path(request: Request, path: str) -> bytes:
    suffix = _raw_proxy_suffix(request, path)
    # Check each interpretation before HTTPX can remove dot segments. Preserve
    # the original encoding for the backend, including literal percent signs.
    current = suffix
    for _ in range(_MAX_PROXY_PATH_DECODE_PASSES + 1):
        if (re.search(r"[\\\x00-\x1f\x7f-\x9f]", current.decode("utf-8", "replace"))
                or any(segment in (b".", b"..") for segment in current.split(b"/"))):
            raise HTTPException(400, "Invalid application API path")
        decoded = unquote_to_bytes(current)
        if decoded == current:
            return b"/api/" + suffix
        current = decoded
    raise HTTPException(400, "Invalid application API path")


def _raw_proxy_suffix(request: Request, path: str) -> bytes:
    raw = request.scope.get("raw_path")
    if raw is None:
        # ASGI permits servers to omit raw_path. Encode literal path data once.
        return quote(path, safe="/").encode("ascii")
    # Routing already selected this suffix from the decoded path. Everything
    # before it includes any mount/root prefix, whether stripped by the server
    # or present in both ASGI paths. Count decoded bytes to find its raw end.
    prefix = request.scope["path"][:len(request.scope["path"]) - len(path)].encode("utf-8")
    offset = 0
    for _ in prefix:
        token = raw[offset:offset + 3]
        offset += 3 if token.startswith(b"%") and len(unquote_to_bytes(token)) == 1 else 1
    if unquote_to_bytes(raw[:offset]) != prefix:
        raise HTTPException(400, "raw path does not match the routed prefix")
    return raw[offset:]


@static_router.api_route(
    APP_BACKEND_PROXY_PATH,
    methods=_PROXY_METHODS,
    # Not part of the typed client API: the only caller is an application's own
    # page, calling `api/…` relative to itself. Keeping it out of the schema
    # also avoids FastAPI giving all seven methods of a multi-method route the
    # same operationId, which makes the generated TypeScript uncompilable.
    include_in_schema=False,
)
async def proxy_application_api(request: Request, app_id: str, path: str):
    """`/apps/{id}/api/…` → the application's own backend
    (application-backends.md §7).

    A fixed prefix rather than "serve a static file if one exists, else proxy":
    fallback routing makes whether a request reaches your backend depend on
    whether a file happens to share its path, so renaming a file silently
    changes routing.
    """
    row = await _application_for_request(request, app_id)
    raw_path = _backend_raw_path(request, path)

    try:
        use = await backend_supervisor.acquire(app_id, row["app_dir"])
    except BackendAbsentError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except BackendCapacityError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    # A long read timeout because a backend may legitimately be slow (a clone,
    # a build); a short connect timeout because a backend we just confirmed is
    # listening should answer the socket immediately.
    from ..wiki.app_bridge import forward

    try:
        url = httpx.URL(scheme="http", host="127.0.0.1", port=use.target.port, raw_path=raw_path)
        headers = _proxy_headers(request.headers.raw, inbound=True)
        request_body = await _proxy_body(request)
        # Preserve pair order; the query token belongs only to Octopus.
        query = urlencode([(key, value) for key, value in request.query_params.multi_items() if key != "token"]).encode("ascii")
        upstream = httpx.Request(request.method, url.copy_with(query=query or None), headers=headers, content=request_body)
        if not upstream.url.path.startswith("/api/"):
            raise HTTPException(400, "Invalid application API path")
        use.require_running()
        managed = await forward(row, use, upstream)
        if managed is not None:
            response = Response(managed.content, status_code=managed.status_code)
            _prepare_proxy_response(request, managed, response)
            return response

        client = httpx.AsyncClient(
            transport=_BorrowedTransport(use.proxy_transport()),
            timeout=httpx.Timeout(30.0, read=300.0),
        )
        use.add_cleanup(client.aclose)
        resp = await use.send(client, upstream)
        own_response(use, resp)
        response = BackendStreamingResponse(resp.aiter_raw(), use=use, status_code=resp.status_code)
        _prepare_proxy_response(request, resp, response)
        use.detach()
        return response
    except BackendExitUnconfirmed as exc:
        # The managed writer already joined its cleanup. A subsequent stop
        # can resume it, but cannot change this request's original result.
        raise HTTPException(503, "Application backend retirement unconfirmed") from exc
    except BaseException as exc:
        if use.owner is asyncio.current_task() or use.owner is None:
            try:
                await use.finish()
            except Exception as cleanup:
                if use.retiring and isinstance(exc, Exception):
                    raise HTTPException(503, "Application backend retirement unconfirmed") from cleanup
                raise
        if isinstance(exc, BackendCapacityError):
            raise HTTPException(503, str(exc)) from exc
        if isinstance(exc, httpx.HTTPError):
            raise HTTPException(502, f"backend did not answer: {exc}") from exc
        raise


class _BorrowedTransport(httpx.AsyncBaseTransport):
    """Use an instance-owned connection pool without letting one request close it."""

    def __init__(self, transport: httpx.AsyncHTTPTransport) -> None:
        self._transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._transport.handle_async_request(request)

    async def aclose(self) -> None:
        return None


class BackendStreamingResponse(StreamingResponse):
    """The actual ASGI invocation owns cleanup, including header-send failure."""

    def __init__(self, content, *, use: BackendUse, **kwargs):
        super().__init__(content, **kwargs)
        self.use = use

    async def __call__(self, scope, receive, send):
        try:
            self.use.attach()
            await super().__call__(scope, receive, send)
        finally:
            await self.use.finish()


# ------------------------------------------------------------- agent access
#
# An application talking to one of the user's agents (app-agent-access.md §2).
# Mounted under the app's own path so the page reaches it at `agent/…`
# relative to itself — no base URL to configure, no CORS — and reachable from
# the app's backend with the scoped token in `OCTOPUS_APP_TOKEN`.
#
# These MUST stay above the `/apps/{app_id}/{path:path}` catch-all: FastAPI
# matches in registration order, and the catch-all would otherwise swallow
# them. `agent/` and `api/` are therefore reserved prefixes inside an app.


def _agent_error(e: AppAgentError) -> HTTPException:
    return HTTPException(e.status_code, {"message": e.message, **e.recovery} if e.recovery else e.message)


def _app_status_url_prefix(request: Request) -> str:
    return quote(request.scope.get("root_path", "").rstrip("/"), safe="/")


@static_router.get("/apps/{app_id}/agent/client.js", include_in_schema=False)
async def app_agent_client(request: Request, app_id: str):
    await _application_for_request(request, app_id)
    return Response(files("server").joinpath("app_agent_client.js").read_text(encoding="utf-8"),
                    media_type="text/javascript", headers={"Cache-Control": "no-store"})


@static_router.get(APP_REQUEST_STATUS_PATH)
async def get_app_request_status(request: Request, app_id: str, conversation_id: str, request_id: str):
    await _application_for_request(request, app_id, query=True)
    try:
        return await app_agent_manager.get_request_status(app_id, conversation_id, request_id)
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.get(
    "/apps/{app_id}/agent/agents", response_model=list[AppAgentInfo]
)
async def list_app_agents(request: Request, app_id: str):
    """Who this app can address. Name is the address."""
    row = await _application_for_request(request, app_id, query=True)
    try:
        return await app_agent_manager.list_agents(row.get("user_id"))
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.get(
    "/apps/{app_id}/agent/conversations", response_model=list[AppConversation]
)
async def list_app_conversations(request: Request, app_id: str):
    await _application_for_request(request, app_id, query=True)
    try:
        return app_agent_manager.list_conversations(app_id)
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.get(
    "/apps/{app_id}/agent/conversations/{conversation_id}",
    response_model=AppConversationDetail,
)
async def get_app_conversation(
    request: Request, app_id: str, conversation_id: str
):
    """One thread with its messages — what an app renders after a reload."""
    await _application_for_request(request, app_id, query=True)
    try:
        return await app_agent_manager.get_conversation(app_id, conversation_id)
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.delete(
    "/apps/{app_id}/agent/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_app_conversation(
    request: Request, app_id: str, conversation_id: str
):
    await _application_for_request(request, app_id)
    try:
        await app_agent_manager.delete_conversation(app_id, conversation_id)
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.post("/apps/{app_id}/agent/ask", response_model=AppAgentReply)
async def app_agent_ask(
    request: Request, app_id: str, body: AppAgentTurnRequest
):
    """One question, one answer. The shape a backend script wants."""
    row = await _application_for_request(request, app_id)
    try:
        return await app_agent_manager.ask(row, status_url_prefix=_app_status_url_prefix(request), **body.model_dump())
    except AppAgentError as e:
        raise _agent_error(e)


_APP_SSE_SEND_TIMEOUT_SECONDS = 10.0


class _AppSSESendTimeout(Exception):
    pass


class AppAgentStreamingResponse(StreamingResponse):
    """The accepted turn's HTTP consumer ends with the full ASGI invocation."""

    def __init__(self, content: AsyncGenerator[bytes], *, detach: Callable[[], None], **kwargs):
        super().__init__(content, **kwargs)
        self._content = content
        self._detach = detach

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def bounded_send(message: Message) -> None:
            try:
                with anyio.fail_after(_APP_SSE_SEND_TIMEOUT_SECONDS):
                    await send(message)
            except TimeoutError as error:
                raise _AppSSESendTimeout from error

        send_failure = None
        try:
            async with anyio.create_task_group() as tasks:
                async def watch_disconnect() -> None:
                    await self.listen_for_disconnect(receive)
                    tasks.cancel_scope.cancel()

                # Also watch on ASGI 2.4+, since there may be no write that
                # detects a disconnect while the response awaits its next frame.
                tasks.start_soon(watch_disconnect)
                try:
                    await self.stream_response(bounded_send)
                except _AppSSESendTimeout:
                    pass
                except OSError as error:
                    send_failure = error
                finally:
                    tasks.cancel_scope.cancel()
            if send_failure is not None:
                spec_version = tuple(map(int, scope.get("asgi", {}).get("spec_version", "2.0").split(".")))
                if spec_version >= (2, 4):
                    raise ClientDisconnect() from send_failure
                raise send_failure
        finally:
            self._detach()
            await self._content.aclose()


@static_router.post(APP_AGENT_CHAT_PATH, include_in_schema=False)
async def app_agent_chat(
    request: Request, app_id: str, body: AppAgentTurnRequest
):
    """The same turn as `ask`, streamed (`text/event-stream`).

    Not in the schema: the response is a stream of events, which an OpenAPI
    response model can't describe, and a lie in the spec is worse than a gap.
    The event vocabulary is documented in app-agent-access.md §2 and in the
    build prompt every application's agent reads.
    """
    row = await _application_for_request(request, app_id)
    manager = app_agent_manager
    try:
        turn = await manager.begin_turn(
            row, observe_stream=True, status_url_prefix=_app_status_url_prefix(request), **body.model_dump(),
        )
    except AppAgentError as e:
        raise _agent_error(e)
    return AppAgentStreamingResponse(
        manager.stream_turn(turn),
        detach=turn.close_stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Octopus-Conversation-Id": turn.session_id,
            "X-Octopus-Request-Id": turn.request_id,
            # Nginx and friends buffer proxied responses by default, which
            # turns a stream into one lump at the end.
            "X-Accel-Buffering": "no",
        },
    )


@static_router.get("/apps/{app_id}")
async def serve_application_root(request: Request, app_id: str):
    return await _serve(request, app_id, "")


@static_router.get("/apps/{app_id}/{path:path}")
async def serve_application_file(request: Request, app_id: str, path: str):
    return await _serve(request, app_id, path)
