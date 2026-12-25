"""Serving the MCP tool namespaces from the main app instead of spawning them.

Each namespace used to be a subprocess the CLI launched over stdio: seven per
session, ~39 MB PSS each, ~85% of Octopus's own memory and ~247 ms of import
cost apiece on the session-start path (docs/post-mortems/2026-09-25-polish-pass.md;
`mcp_sidecar_count` on the monitor page is now the live version of that
measurement, and reads 0). The tool definitions are unchanged;
only the transport is. Both CLIs speak streamable-HTTP, and because each
namespace keeps its own mount, the config key — and therefore every
`mcp__<key>__<tool>` name — is preserved exactly.

Connector namespaces mount once per *kind*, not per installation: the config
key stays per-installation (`gmail_e255c1`, so the tool name does not move)
while the URL is shared, and which installation a call belongs to comes from
its verified scope. Key and URL are independent, which is what makes that work.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import weakref
from collections.abc import AsyncIterator
from typing import Any

import anyio.to_thread
from anyio import CapacityLimiter
from anyio.lowlevel import checkpoint_if_cancelled
from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

from .db.base import DatabaseBusy
from .mcp_identity import (
    current_scope,
    entered_tool,
    mcp_input_gate,
    observe_call_effect,
    prepare_tool_entry,
    reset_current_scope,
    scope_is_live,
    scope_rejection_reason,
    set_current_scope,
    verify,
)

logger = logging.getLogger(__name__)

# Namespace key -> module path. The keys match assembly's builtin set, because
# they are what the tool names are built from.
_BUILTIN_MODULES: dict[str, str] = {
    "wiki": "server.mcp_servers.wiki",
    "bg": "server.mcp_servers.bg",
    "ask": "server.mcp_servers.ask",
    "ask_agent": "server.mcp_servers.ask_agent",
    "schedule": "server.mcp_servers.schedule",
}

# Connector kind -> module path. One mount per kind; the installation comes
# from the request scope.
_CONNECTOR_MODULES: dict[str, str] = {
    "github": "server.mcp_servers.connectors.github",
    "gmail": "server.mcp_servers.connectors.gmail",
    "custom": "server.mcp_servers.connectors.custom",
}

# Where a namespace is served. Kept in one place because the harness profiles
# build the same URL when they render a turn's MCP config.
MOUNT_PREFIX = "/mcp"
_input_handlers_installed: weakref.WeakSet[Any] = weakref.WeakSet()


def mount_path(name: str) -> str:
    return f"{MOUNT_PREFIX}/{name}"


def connector_namespace(kind: str) -> str:
    """User-defined connector kinds share the generic mount."""
    return kind if kind in _CONNECTOR_MODULES else "custom"


def builtin_mount(name: str) -> bool:
    return name in _BUILTIN_MODULES


def _load(module_path: str, *, fresh: bool = False) -> Any:
    """The module's `FastMCP` instance. Importing is safe: every server module
    guards its `mcp.run()` behind `__main__`."""
    import importlib

    module = importlib.import_module(module_path)
    if fresh:
        module = importlib.reload(module)
    return module.mcp


def _threaded(fn: Any, limiter: CapacityLimiter) -> Any:
    """An async wrapper that runs `fn` in a worker thread, in this context."""

    @functools.wraps(fn)
    async def run(**kwargs: Any) -> Any:
        # The tool reads its session from a ContextVar the ASGI middleware set
        # (mcp_identity), so the calling context has to come along explicitly —
        # a thread does not inherit one.
        ctx = contextvars.copy_context()
        try:
            return await anyio.to_thread.run_sync(
                functools.partial(ctx.run, fn, **kwargs),
                limiter=limiter, abandon_on_cancel=False,
            )
        finally:
            # A shielded worker can return with cancellation still pending.
            # Deliver it before the SDK attempts a second response to a call
            # whose CancelledNotification already received an error reply.
            await checkpoint_if_cancelled()

    return run


def _offload_sync_tools(server: Any, limiter: CapacityLimiter) -> None:
    """Run `def` tool bodies in a worker thread instead of on the event loop.

    FastMCP calls a sync tool straight on the loop
    (`func_metadata.call_fn_with_arg_validation`). Synchronous tool bodies in
    `mcp_servers/` make a *blocking* HTTP call back into this same
    process, so on the loop it deadlocks: the loop cannot serve the loopback
    request until the tool returns, and the tool cannot return until the request
    is served. The result is one dead 15-second timeout per tool call, plus any
    MCP handshake that a second CLI happened to attempt in that window — which
    is how it presented: "failed to reach Octopus", and `CONNECT_TIMEOUT` on
    another session's namespace discovery.

    As stdio subprocesses the bodies were correct: a blocking call from another
    process cannot starve the server. Moving the transport in-process is what
    made them wrong, so the fix belongs here rather than in nine tool modules —
    and threading a sync handler is what FastAPI does for a `def` endpoint.

    All namespaces share the host's separate 40-worker capacity. The inner
    FastAPI sync routes keep AnyIO's default limiter, so outer tool workers
    cannot consume the capacity needed by their own HTTP callbacks. Async
    tools own their cancellation/retirement contract; ordinary synchronous
    side-effect tools retain their worker until the operation returns.
    """
    tools = getattr(getattr(server, "_tool_manager", None), "_tools", None)
    if not tools:  # pragma: no cover - a namespace with no tools
        return
    for tool in tools.values():
        if tool.is_async:
            continue
        tool.fn = _threaded(tool.fn, limiter)
        tool.is_async = True


async def mounted_tool_names(url: str) -> tuple[str, ...]:
    """Inventory for URLs rendered by assembly; external servers stay opaque."""
    from urllib.parse import urlsplit

    path = urlsplit(url).path
    for namespace, module in {**_BUILTIN_MODULES, **_CONNECTOR_MODULES}.items():
        if path == f"{mount_path(namespace)}/mcp":
            return tuple(tool.name for tool in await _load(module).list_tools())
    return ()


def _install_input_tool_handlers(server: Any, namespace: str, limiter: CapacityLimiter) -> None:
    from mcp.types import CallToolRequest, CallToolResult, ServerResult, TextContent

    from .harness.tool_identity import decode_receipt

    if server in _input_handlers_installed:
        return
    handlers = server._mcp_server.request_handlers
    original_call = handlers[CallToolRequest]

    path = f"{mount_path(namespace)}/mcp"

    def observe_entry(fn: Any, name: str, is_async: bool) -> Any:
        if is_async:
            @functools.wraps(fn)
            async def invoke_async(**kwargs: Any) -> Any:
                enter = await prepare_tool_entry(namespace, path, name)
                if not enter():
                    raise RuntimeError("Tool permission changed without yielding the event loop")
                with entered_tool(namespace, name):
                    return await fn(**kwargs)

            return invoke_async

        @functools.wraps(fn)
        def invoke(**kwargs: Any) -> Any:
            # Capacity has now been granted. Only the permission decision
            # returns to the loop that owns the lease and SQLite writer.
            while True:
                enter = anyio.from_thread.run(prepare_tool_entry, namespace, path, name)
                if enter():
                    with entered_tool(namespace, name):
                        return fn(**kwargs)

        return invoke

    for tool in server._tool_manager.list_tools():
        tool.fn = observe_entry(tool.fn, tool.name, tool.is_async)
    # The synchronous entry check must run inside the admitted worker,
    # including when mount_all receives a directly constructed server.
    _offload_sync_tools(server, limiter)

    @server._mcp_server.list_tools()
    async def list_tools():
        tools = await server.list_tools()
        gate = mcp_input_gate(current_scope())
        if gate is None:
            return tools
        field = gate.binding.field
        return [tool.model_copy(update={"inputSchema": {
            **tool.inputSchema,
            "properties": {**tool.inputSchema.get("properties", {}), field: {
                "type": "string", "description": "Copy the Octopus input token from the current request.",
            }},
            "required": [*tool.inputSchema.get("required", []), field],
        }}) for tool in tools]

    def tool_error(message: str) -> ServerResult:
        return ServerResult(CallToolResult(isError=True, content=[TextContent(type="text", text=message)]))

    async def call_tool(request: CallToolRequest) -> ServerResult:
        tool = server._tool_manager.get_tool(request.params.name)
        if tool is None:
            return tool_error("Unknown Octopus tool.")
        name = tool.name
        scope = current_scope()
        admission = mcp_input_gate(scope)
        if admission is None and (scope is None or scope_is_live(scope)):
            return await original_call(request)
        clean = dict(request.params.arguments or {})
        try:
            if admission is None or scope is None:
                return tool_error("This Octopus tool call does not belong to an active permitted input.")
            input_auth = await admission.permits(scope, clean.pop(admission.binding.field, None), namespace, path, name)
            if input_auth is None:
                return tool_error("This Octopus tool call does not belong to an active permitted input.")
        except DatabaseBusy as error:
            return tool_error(str(error))
        # Keep the registered SDK dispatch and namespace-specific result handling.
        forwarded = request.model_copy(update={"params": request.params.model_copy(update={"arguments": clean})})
        logger.info("mcp/%s: input authorization account=%s session=%s run=%s request=%s attempt=%s input=%s purpose=%s tool=%r",
                    namespace, scope.user_id, scope.session_id, scope.run_lease_id, input_auth.owner_request_id,
                    input_auth.attempt_id, input_auth.input_id, input_auth.purpose, name)
        with observe_call_effect(input_auth) as effect:
            result = await original_call(forwarded)
        rejected_before_entry = (
            effect.outcome is None and not effect.entered_tool
            and isinstance(result.root, CallToolResult) and result.root.isError
        )
        if effect.outcome == "rejected" or rejected_before_entry:
            admission.call_completed()
        elif effect.outcome is None and isinstance(result.root, CallToolResult) and not result.root.isError:
            if (namespace, name) in {("bg", "run"), ("ask_agent", "ask")}:
                tool = f"mcp__{namespace}__{name}"
                content = [item.model_dump() for item in result.root.content]
                receipt = decode_receipt(tool, content, False)
                if receipt is not None:
                    admission.remember_receipt(tool, receipt)
            else:
                admission.call_completed()
        return result

    handlers[CallToolRequest] = call_tool
    _input_handlers_installed.add(server)


def build_servers(*, fresh: bool = False) -> dict[str, Any]:
    """The `FastMCP` instance per namespace key.

    `fresh` reloads each module to get *new* instances, which only the tests
    need and which they genuinely cannot do without: a `StreamableHTTPSession-
    Manager` refuses to `run()` twice, the namespace objects are module-level
    singletons, and pytest-asyncio gives each test its own event loop — so a
    server started in one test's loop can neither serve nor be reused in the
    next one's. Production calls this once, at import, and mounts the
    singletons.
    """
    servers = {
        name: _load(path, fresh=fresh)
        for name, path in {**_BUILTIN_MODULES, **_CONNECTOR_MODULES}.items()
    }
    limiter = CapacityLimiter(40)
    for name, server in servers.items():
        _install_input_tool_handlers(server, name, limiter)
    return servers


class _ScopeMiddleware:
    """Bind the request's verified scope for the duration of the call.

    Pure ASGI rather than a FastAPI middleware because it wraps a *mounted*
    sub-application, which FastAPI's decorator-based middleware does not reach.
    Tool calls require live authority. A retired, correctly signed identity
    can only DELETE the exact transport that identity initialized; session
    ids never authorize another run or account to use or clean it up.
    """

    def __init__(self, app: Any, name: str, manager: Any = None, host: FastAPI | None = None) -> None:
        self.app = app
        self.name = name
        self.manager = manager
        self.host = host
        # Bind ownership to the actual transport, so idle expiry and manager
        # shutdown do not leave another unbounded session registry behind.
        self._owners: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        bearer: str | None = None
        headers = Headers(scope=scope)
        for header_name in ("mcp-session-id", "authorization", "x-octopus-agy-ask-relay"):
            if len(headers.getlist(header_name)) > 1:
                logger.warning("mcp/%s: %s rejected reason=duplicate_header header=%s",
                               self.name, scope.get("method"), header_name)
                await send({"type": "http.response.start", "status": 400, "headers": []})
                await send({"type": "http.response.body", "body": b"Duplicate control header"})
                return
        raw = headers.get("authorization", "")
        if raw.lower().startswith("bearer "):
            bearer = raw[7:].strip()
        resolved = verify(bearer, transport_only=True)
        transport_only = resolved is not None
        if resolved is None:
            resolved = verify(bearer)
        # Keep the signature purpose after revocation removes the run's input gate.
        owner = (resolved, transport_only)
        transport = None
        session_id = headers.get("mcp-session-id", "")
        if self.manager is not None and session_id:
            transport = self.manager._server_instances.get(session_id)
        owns_transport = transport is not None and self._owners.get(transport) == owner
        if resolved is not None:
            reason = await scope_rejection_reason(
                resolved, mcp_path=f"{mount_path(self.name)}/mcp", transport_only=transport_only,
            )
        else:
            reason = "invalid_signature" if bearer else "missing_bearer"
        authorized = reason is None
        cleanup = (scope.get("method") == "DELETE" and resolved is not None
                   and resolved.user_id is not None and owns_transport)
        if not authorized and not cleanup:
            logger.warning("mcp/%s: %s rejected reason=%s session=%s run=%s", self.name, scope.get("method"),
                           reason, resolved.session_id if resolved else "-", resolved.run_lease_id if resolved else "-")
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b"Model run is no longer active"})
            return
        if transport is not None and not owns_transport:
            logger.warning("mcp/%s: %s rejected reason=transport_owner_mismatch", self.name, scope.get("method"))
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b"Session not found"})
            return

        async def owned_send(message):
            if self.manager is not None and message["type"] == "http.response.start":
                response_headers = Headers(raw=list(message.get("headers") or ()))
                created = response_headers.get("mcp-session-id", "")
                current = self.manager._server_instances.get(created)
                if current is not None:
                    self._owners.setdefault(current, owner)
            await send(message)

        ask_response_done: asyncio.Future[None] | None = None
        if (self.name == "ask" and owns_transport and scope["method"] == "POST"
                and headers.get("x-octopus-agy-ask-relay") == "1"):
            # The private relay abandons this RPC when its unresumable POST
            # ends. Other MCP clients retain the standard disconnect behavior.
            ask_response_done = asyncio.get_running_loop().create_future()
            scope["octopus.ask_response_done"] = ask_response_done
        token = set_current_scope(resolved)
        try:
            if self.host is not None:
                from .deps import get_session_manager
                provider = self.host.dependency_overrides.get(get_session_manager, get_session_manager)
                scope["octopus.session_manager"] = provider()
            await self.app(scope, receive, self._log_bad_request(scope, headers, owned_send))
        finally:
            if ask_response_done is not None:
                ask_response_done.set_result(None)
            reset_current_scope(token)

    def _log_bad_request(self, scope: Scope, headers: Headers, send: Send) -> Send:
        """Log why the SDK answered 400, then pass the response through.

        Every CLI start draws one 400 per namespace immediately before a
        request that succeeds, and the Monitor records only the status; the
        SDK's reason lives in the body. Logging it with the two headers the
        SDK's 400 branches check is what tells those branches apart.
        """
        status = 0

        async def wrapped(message: Any) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and status == 400:
                logger.info(
                    "mcp/%s: %s -> 400 %s (mcp-session-id=%s, mcp-protocol-version=%s)",
                    self.name,
                    scope.get("method"),
                    message.get("body", b"")[:300].decode("utf-8", "replace"),
                    "present" if "mcp-session-id" in headers else "absent",
                    headers.get("mcp-protocol-version", "-"),
                )
            await send(message)

        return wrapped


@contextlib.asynccontextmanager
async def lifespan(
    app: FastAPI, servers: dict[str, Any] | None = None
) -> AsyncIterator[None]:
    """Run every mounted namespace's session manager.

    Each `FastMCP` owns a session manager that must be running before it will
    serve, and mounting alone does not start it — the sub-app's own lifespan is
    not run by the parent. An exit stack starts them together and unwinds them
    in reverse on shutdown.

    `servers` must be the very objects that were mounted: starting one set and
    serving another would leave every call hitting a manager that was never
    run. It defaults to the module singletons, which is what production mounts.
    """
    async with contextlib.AsyncExitStack() as stack:
        for name, server in (servers or build_servers()).items():
            await stack.enter_async_context(server.session_manager.run())
            logger.debug("mcp/%s session manager started", name)
        yield


def mount_all(app: FastAPI, servers: dict[str, Any] | None = None) -> list[str]:
    """Mount every namespace. Returns the paths, for logging and for tests."""
    mounted: list[str] = []
    limiter = CapacityLimiter(40)
    for name, server in (servers or build_servers()).items():
        _install_input_tool_handlers(server, name, limiter)
        transport_app = server.streamable_http_app()
        app.mount(mount_path(name), _ScopeMiddleware(transport_app, name, server.session_manager, app))
        mounted.append(mount_path(name))
    return mounted
