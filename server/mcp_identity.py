"""Per-session identity for the HTTP-served MCP tool namespaces.

The stdio sidecars each received their identity as process environment at
spawn time. A single HTTP endpoint serving every session has no per-process
environment, so identity has to travel with the request instead.

It travels in the bearer, not in a custom header. Claude Code accepts
arbitrary per-server headers; Codex does not — its `--env` is documented
stdio-only and the sole per-server hook for an HTTP server names an env var
to read a bearer from. A header-based scheme would therefore work on one
backend and be impossible on the other, which is exactly the kind of
capability difference `server/harness/` exists to keep out of feature code.

The shape follows `applications.app_scope_token`: derived rather than stored,
and signed by the installation master key. Each call still verifies its current
session, account and run authority independently of account bearer changes.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import TYPE_CHECKING, Literal

from .crypto import is_sha256_hexdigest

if TYPE_CHECKING:
    from .database import Database
    from .db.tool_grants import ToolGrant
    from .models import ToolReceipt

# Set per request by the ASGI middleware below and read by the tool bodies.
# A ContextVar rather than a parameter because the MCP SDK owns the call path
# between the HTTP request and the tool function, so there is nowhere to thread
# an argument through; and a ContextVar is task-local, so concurrent turns from
# different sessions cannot observe each other's scope.
_current: ContextVar[McpScope | None] = ContextVar("octopus_mcp_scope", default=None)
_tool: ContextVar[tuple[str, str] | None] = ContextVar("octopus_mcp_tool", default=None)
_closed_works: set[str] = set()
_work_close_waiters: dict[str, set[asyncio.Event]] = {}
_run_leases: dict[str, _RunLease] = {}


@dataclass(frozen=True)
class McpInputBinding:
    field: str
    challenge: str = dataclass_field(repr=False)


@dataclass(frozen=True)
class McpInputAuthorization:
    owner_request_id: str
    attempt_id: str
    input_id: str
    purpose: Literal["opening", "steer"]


@dataclass
class McpCallEffect:
    """Domain facts from this call, shared with a synchronous tool worker."""

    outcome: Literal["rejected", "unknown"] | None = None
    entered_tool: bool = False
    authorization: McpInputAuthorization | None = None


@dataclass
class _PendingInputAuthorization:
    settled: asyncio.Future[None]
    calls: int = 0
    for_rejection: bool = False


_call_effect: ContextVar[McpCallEffect | None] = ContextVar("octopus_mcp_call_effect", default=None)


@contextmanager
def observe_call_effect(authorization: McpInputAuthorization | None = None) -> Iterator[McpCallEffect]:
    effect = McpCallEffect(authorization=authorization)
    token = _call_effect.set(effect)
    try:
        yield effect
    finally:
        _call_effect.reset(token)


def note_call_effect(outcome: Literal["rejected", "unknown"]) -> None:
    effect = _call_effect.get()
    if effect is not None and effect.outcome != "unknown":
        effect.outcome = outcome


async def _permitted_lease(scope: McpScope, namespace: str, path: str, name: str) -> _RunLease | None:
    lease_id = scope.run_lease_id
    if lease_id is None or (lease := _run_leases.get(lease_id)) is None or not lease.owns(scope):
        return None
    tools = lease.tools
    if tools is not None:
        if (path, scope.installation_id) not in lease.input_routes:
            return None
        if not await tools.db.permits_tool(tools, namespace, scope.installation_id, name):
            if tools.denied_at_capture(namespace, scope.installation_id, name):
                raise PermissionError("This tool is no longer available to the original input.")
            return None
    if _run_leases.get(lease_id) is not lease or not work_is_open(scope.work_id):
        return None
    return lease


async def permits_session_tool(scope: McpScope, namespace: str, name: str) -> bool:
    from .mcp_http import mount_path

    if scope.installation_id is not None:
        return False
    path = f"{mount_path(namespace)}/mcp"
    try:
        lease = await _permitted_lease(scope, namespace, path, name)
    except PermissionError:
        return False
    return lease is not None and (path, None) in lease.input_routes


def session_tool_is_current(scope: McpScope, namespace: str, name: str) -> bool:
    """Recheck a session operation while committing or initiating its effect."""
    from .mcp_http import mount_path

    lease = _run_leases.get(scope.run_lease_id or "")
    return (scope.installation_id is None and lease is not None
            and (f"{mount_path(namespace)}/mcp", None) in lease.input_routes
            and (lease.tools is None or lease.tools.permits_published(namespace, name))
            and _run_leases.get(scope.run_lease_id or "") is lease and scope_is_live(scope))


async def prepare_tool_entry(namespace: str, path: str, name: str) -> Callable[[], bool]:
    """Check on the owning loop. The actual caller accepts the decision at entry."""
    effect = _call_effect.get()
    scope = current_scope()
    lease = None
    if scope is not None and scope.run_lease_id is not None:
        lease = await _permitted_lease(scope, namespace, path, name)
        if lease is None:
            raise PermissionError("This tool is no longer available to the original input.")
    tools = lease.tools if lease is not None else None
    changed = tools.entry_changed if tools is not None else None

    def enter() -> bool:
        if lease is not None:
            assert scope is not None and scope.run_lease_id is not None
            gate = lease.input_gate
            if (_run_leases.get(scope.run_lease_id) is not lease or not work_is_open(scope.work_id)
                    or tools is not None and not tools.writer_current
                    or gate is not None and (effect is None or not gate.still_permits(effect.authorization))):
                raise PermissionError("This tool is no longer available to the original input.")
        # This is the worker's admission point. A conflicting change forces a
        # fresh check before SQLite can commit, even if it ultimately rolls back.
        if changed is not None and changed.is_set():
            return False
        if effect is not None:
            effect.entered_tool = True
        return True

    return enter


class McpInputGate:
    """The exact run's HTTP tool gate and already returned business receipts."""

    def __init__(self, binding: McpInputBinding, authorize: Callable[[], Awaitable[None]]) -> None:
        self.binding = binding
        self.authorize = authorize
        self._inputs: dict[bytes, McpInputAuthorization] = {}
        self._observed: set[str] = set()
        self._authorizing: dict[str, _PendingInputAuthorization] = {}
        self._interrupted: set[str] = set()
        self._observations: dict[str, Callable[[], None]] = {}
        self.sealed = False
        self._opening_id: str | None = None
        self._unsettled_calls = 0
        self._receipts: Counter[tuple[str, str]] = Counter()
        self._receipt_count = 0

    def _challenge_key(self, challenge: object) -> bytes | None:
        if (self.sealed or not isinstance(challenge, str)
                or len(challenge) != len(self.binding.challenge) or not challenge.isascii()):
            return None
        return hashlib.sha256(challenge.encode()).digest()

    def recognizes_challenge(self, challenge: object) -> bool:
        key = self._challenge_key(challenge)
        return key is not None and key in self._inputs

    async def permits(self, scope: McpScope, challenge: object, namespace: str, path: str,
                      name: str) -> McpInputAuthorization | None:
        key = self._challenge_key(challenge)
        if key is None:
            return None
        input_auth = self._inputs.get(key)
        if input_auth is None:
            return None
        input_id = input_auth.input_id
        pending = self._authorizing.get(input_id)
        if pending is None and not self.input_seen(input_id):
            pending = self._authorizing[input_id] = _PendingInputAuthorization(asyncio.get_running_loop().create_future())
        if pending is not None:
            pending.calls += 1
        settled = False
        try:
            await self.authorize()
            lease = await _permitted_lease(scope, namespace, path, name)
            if (self.sealed or lease is None or lease.input_gate is not self
                    or self._inputs.get(key) is not input_auth):
                return None
            self._observed.add(input_id)
            settled = True
            self._unsettled_calls += 1
            if notify := self._observations.pop(input_id, None):
                notify()
            return input_auth
        except PermissionError:
            settled = True
            return None
        except (RuntimeError, ValueError):
            return None
        finally:
            if pending is not None:
                # Lost authority, timeouts and cancellation cannot establish a denial.
                if not settled:
                    self._interrupted.add(input_id)
                pending.calls -= 1
                # Only a refusal waiter can finish on the first interruption.
                # Ordinary prompt replies can still gain acceptance evidence.
                if not pending.settled.done() and (
                    not pending.calls or self.input_seen(input_id) or pending.for_rejection and not settled
                ):
                    self._authorizing.pop(input_id)
                    pending.settled.set_result(None)

    def input_written(self, owner: str, attempt: str, input_id: str, challenge: str | None = None) -> None:
        if self.sealed:
            return
        purpose: Literal["opening", "steer"] = "opening" if challenge is None else "steer"
        if challenge is None:
            self._opening_id = input_id
            challenge = self.binding.challenge
        self._inputs[hashlib.sha256(challenge.encode()).digest()] = McpInputAuthorization(owner, attempt, input_id, purpose)

    def still_permits(self, authorization: McpInputAuthorization | None) -> bool:
        return any(value is authorization for value in tuple(self._inputs.values())) and not self.sealed

    def callback_input(self, attempt_id: str, input_id: str) -> McpInputAuthorization | None:
        if self.sealed:
            return None
        return next((authorization for authorization in self._inputs.values()
                     if authorization.attempt_id == attempt_id and authorization.input_id == input_id), None)

    @property
    def opening_input_seen(self) -> bool:
        return self._opening_id is not None and self.input_seen(self._opening_id)

    def input_seen(self, input_id: str) -> bool:
        return input_id in self._observed

    @property
    def input_seen_in_run(self) -> bool:
        return bool(self._observed)

    def _refusal_contested(self, input_id: str) -> bool:
        return input_id in self._interrupted or self.input_seen(input_id)

    def pending_authorization(self, input_id: str, *, for_rejection: bool = False) -> asyncio.Future[None] | None:
        if for_rejection and self._refusal_contested(input_id):
            return None
        pending = self._authorizing.get(input_id)
        if pending is None:
            return None
        pending.for_rejection = for_rejection
        return pending.settled

    def when_input_observed(self, input_id: str, notify: Callable[[], None]) -> None:
        if not self.sealed:
            self._observations[input_id] = notify

    def try_reject_input(self, input_id: str) -> bool:
        """Exclude only an uncontested dispatch, revoking its token in the same turn."""
        if input_id in self._authorizing or self._refusal_contested(input_id):
            return False
        self._inputs = {key: grant for key, grant in self._inputs.items() if grant.input_id != input_id}
        self._observations.pop(input_id, None)
        return True

    def seal(self) -> None:
        self.sealed = True
        self._inputs.clear()
        self._observations.clear()
        # A buffered response may arrive after the waiters have been released.
        self._interrupted.update(self._authorizing)
        for pending in self._authorizing.values():
            pending.settled.set_result(None)
        self._authorizing.clear()

    def remember_receipt(self, tool: str, receipt: ToolReceipt) -> None:
        if self._receipt_count < 256:
            self._receipts[tool, receipt.model_dump_json()] += 1
            self._receipt_count += 1

    def call_completed(self) -> None:
        self._unsettled_calls -= 1

    @property
    def effects_settled(self) -> bool:
        return self._unsettled_calls == 0

    def take_receipt(self, tool: str, receipt: ToolReceipt) -> bool:
        identity = (tool, receipt.model_dump_json())
        if identity not in self._receipts:
            return False
        self._receipts[identity] -= 1
        if not self._receipts[identity]:
            del self._receipts[identity]
        self._receipt_count -= 1
        self.call_completed()
        return True


@dataclass(frozen=True)
class _RunLease:
    session_id: str
    user_id: str | None
    work_id: str | None
    input_gate: McpInputGate | None
    input_routes: frozenset[tuple[str, str | None]]
    tools: ToolGrant | None

    def owns(self, scope: McpScope) -> bool:
        return (self.session_id, self.user_id, self.work_id) == (scope.session_id, scope.user_id, scope.work_id)


def mcp_input_gate(scope: McpScope | None) -> McpInputGate | None:
    if scope is None or scope.run_lease_id is None:
        return None
    lease = _run_leases.get(scope.run_lease_id)
    return lease.input_gate if lease is not None and lease.owns(scope) else None


def work_is_open(work_id: str | None) -> bool:
    """Work closure is monotonic for this server process's lifetime."""
    return work_id is None or work_id not in _closed_works


@contextmanager
def watch_work_closure(work_id: str | None, wake: asyncio.Event) -> Iterator[None]:
    """Subscribe only for the lifetime of a wait on an open work."""
    if work_id is None or not work_is_open(work_id):
        if work_id is not None:
            wake.set()
        yield
        return
    waiting = _work_close_waiters.setdefault(work_id, set())
    waiting.add(wake)
    try:
        yield
    finally:
        waiting.discard(wake)
        if not waiting:
            _work_close_waiters.pop(work_id, None)


def close_work(work_id: str) -> None:
    _closed_works.add(work_id)
    for wake in _work_close_waiters.get(work_id, ()):
        wake.set()
    for lease_id, lease in list(_run_leases.items()):
        if lease.work_id == work_id:
            revoke_run(lease_id)


def register_run(run_lease_id: str, session_id: str, user_id: str | None, work_id: str | None, *,
                 input_gate: McpInputGate | None = None,
                 tools: ToolGrant | None = None,
                 input_routes: frozenset[tuple[str, str | None]] = frozenset()) -> None:
    if work_is_open(work_id):
        _run_leases[run_lease_id] = _RunLease(session_id, user_id, work_id, input_gate, input_routes, tools)


def revoke_run(run_lease_id: str | None) -> None:
    if run_lease_id:
        lease = _run_leases.pop(run_lease_id, None)
        if lease is not None and lease.input_gate is not None:
            lease.input_gate.seal()


@dataclass(frozen=True)
class McpScope:
    """Who a tool call belongs to: always a session, plus a connector
    installation when the namespace is a connector's."""

    session_id: str
    installation_id: str | None = None
    # Whose call this is (multi-tenancy.md §7). Carried alongside the session
    # rather than looked up from it, so a tool body that needs an owner has one
    # without a round trip — and so the signature covers it, which is what
    # stops a bearer being edited into somebody else's.
    user_id: str | None = None
    wiki_task_id: str | None = None
    run_lease_id: str | None = None
    work_id: str | None = None


def scope_is_live(scope: McpScope) -> bool:
    """Check the signed owner against the actual selected run, never a session's
    current request. Legacy diagnostic scopes carry no work authority.
    """
    if not work_is_open(scope.work_id):
        return False
    if scope.run_lease_id is None:
        return scope.work_id is None
    lease = _run_leases.get(scope.run_lease_id)
    return lease is not None and lease.owns(scope)


async def scope_is_authorized(scope: McpScope) -> bool:
    """A live claim also has to belong to the install's current identity era."""
    return await scope_rejection_reason(scope) is None


async def scope_rejection_reason(
    scope: McpScope, *, mcp_path: str | None = None, transport_only: bool = False,
) -> str | None:
    """Only call with a verified signature; never diagnose untrusted claims."""
    from .deps import owner_is_available

    if not work_is_open(scope.work_id):
        return "closed_work"
    if scope.run_lease_id is None:
        if scope.work_id is not None:
            return "missing_run_lease"
    else:
        lease = _run_leases.get(scope.run_lease_id)
        if lease is None:
            return "retired_run_lease"
        if not lease.owns(scope):
            return "mismatched_run_lease"
        if mcp_path is not None:
            if transport_only != (lease.input_gate is not None):
                return "wrong_credential_purpose"
            if (transport_only or lease.tools is not None) and (mcp_path, scope.installation_id) not in lease.input_routes:
                return "unselected_mcp_route"
    if not await owner_is_available(scope.user_id):
        return "owner_unavailable"
    return None


def require_live_scope(scope: McpScope | None, session_id: str) -> None:
    if scope is not None and (
        scope.run_lease_id is None or scope.session_id != session_id or not scope_is_live(scope)
    ):
        raise ValueError("Model run is no longer active")


def _sign(payload: str) -> str:
    """Signed with the **master key**, not the access token.

    It was the access token, from the era when that string was also the
    encryption key and the client credential. Now that a password can change
    and a bearer can be revoked, signing with either would invalidate every
    tool call in a turn that is currently running the moment somebody changed
    their password (multi-tenancy.md §7). The master key belongs to the
    server, changes only when an operator rotates it, and is exactly the right
    lifetime for this.
    """
    from .crypto import master_key

    return hmac.new(
        master_key().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _payload(scope: McpScope, *, transport_only: bool = False, callback: str = "") -> str:
    # The client and the host callback share claims but sign different purposes.
    purpose = callback or ("mcp-transport" if transport_only else "mcp")
    payload = (
        f"{purpose}:{scope.session_id}:{scope.installation_id or ''}:{scope.user_id or ''}"
    )
    payload += f":wiki:{scope.wiki_task_id}" if scope.wiki_task_id else ""
    if scope.run_lease_id or scope.work_id:
        payload += f":run:{scope.run_lease_id or ''}:{scope.work_id or ''}"
    return payload


def mint(
    session_id: str,
    installation_id: str | None = None,
    user_id: str | None = None,
    wiki_task_id: str | None = None,
    run_lease_id: str | None = None,
    work_id: str | None = None,
    *,
    transport_only: bool = False,
) -> str:
    """The bearer for one session (and one connector installation, if any).

    The scope is carried in the clear alongside its signature so the server can
    tell *which* session is calling without a lookup table, while the signature
    is what makes the claim trustworthy. Nothing here is stored.
    """
    if transport_only and not run_lease_id:
        raise ValueError("MCP transport credentials require a run lease")
    scope = McpScope(session_id, installation_id, user_id, wiki_task_id, run_lease_id, work_id)
    if run_lease_id or work_id:
        return _run_bearer(scope, _sign(_payload(scope, transport_only=transport_only)))
    return (
        f"{scope.session_id}.{scope.installation_id or ''}."
        f"{scope.user_id or ''}."
        f"{scope.wiki_task_id + '.' if scope.wiki_task_id else ''}{_sign(_payload(scope))}"
    )


def _run_bearer(scope: McpScope, signature: str) -> str:
    return ".".join((
        scope.session_id, scope.installation_id or "", scope.user_id or "", scope.wiki_task_id or "",
        scope.run_lease_id or "", scope.work_id or "", signature,
    ))


def verify(bearer: str | None, *, transport_only: bool = False, callback: str = "") -> McpScope | None:
    """Verify one signature purpose. Only MCP mounts accept transport-only signatures.

    Returns None rather than raising: an unverifiable bearer is an ordinary
    "not authorised" outcome on a public HTTP surface, not an exception.
    """
    if not bearer:
        return None
    parts = bearer.split(".")
    if len(parts) not in (4, 5, 7):
        return None
    session_id, installation_id, user_id = parts[:3]
    signature = parts[-1]
    wiki_task_id = (parts[3] or None) if len(parts) in (5, 7) else None
    if not session_id or not is_sha256_hexdigest(signature):
        return None
    scope = McpScope(
        session_id, installation_id or None, user_id or None, wiki_task_id,
        (parts[4] or None) if len(parts) == 7 else None,
        (parts[5] or None) if len(parts) == 7 else None,
    )
    if transport_only and not scope.run_lease_id:
        return None
    if not hmac.compare_digest(signature, _sign(_payload(scope, transport_only=transport_only, callback=callback))):
        return None
    return scope


@contextmanager
def entered_tool(namespace: str, name: str) -> Iterator[None]:
    """The host adapter may sign callbacks for the tool that passed entry."""
    token = _tool.set((namespace, name))
    try:
        yield
    finally:
        _tool.reset(token)


def connector_bearer(method: str) -> str | None:
    scope, tool = current_scope(), _tool.get()
    if not scope or not scope.run_lease_id or not scope.installation_id or not tool:
        return None
    namespace, name = tool
    effect = _call_effect.get()
    authorization = effect.authorization if effect is not None else None
    attempt_id = authorization.attempt_id if authorization is not None else ""
    input_id = authorization.input_id if authorization is not None else ""
    purpose = f"connector:{method}:{namespace}:{name}:{attempt_id}:{input_id}"
    return ".".join((namespace, name, attempt_id, input_id, _run_bearer(scope, _sign(_payload(scope, callback=purpose)))))


@dataclass(frozen=True)
class ConnectorCallback:
    scope: McpScope
    namespace: str
    name: str
    tools: ToolGrant
    rejection_receipt: bool
    authorization: McpInputAuthorization | None

    def _live(self) -> bool:
        lease = _run_leases.get(self.scope.run_lease_id or "")
        return (lease is not None and lease.tools is self.tools and scope_is_live(self.scope)
                and (lease.input_gate is None or lease.input_gate.still_permits(self.authorization)))

    def check(self) -> None:
        """Recheck under the grant writer lock, including before a rejection commits."""
        if not self._live() or not self.tools.permits(
            self.namespace, self.scope.installation_id, self.name, rejection_receipt=self.rejection_receipt,
        ):
            raise PermissionError("Connector callback is no longer authorized")

    async def authorized(self) -> bool:
        return (await self.tools.db.permits_tool(
                    self.tools, self.namespace, self.scope.installation_id, self.name, rejection_receipt=self.rejection_receipt,
                )
                and self._live())


def verify_connector(bearer: str, method: str, installation_id: str, db: Database) -> ConnectorCallback | None:
    from .mcp_http import mount_path

    parts = bearer.split(".", 4)
    if len(parts) != 5:
        return None
    namespace, name, attempt_id, input_id, signed = parts
    scope = verify(signed, callback=f"connector:{method}:{namespace}:{name}:{attempt_id}:{input_id}")
    if not scope or not scope.user_id or scope.installation_id != installation_id or not scope.run_lease_id:
        return None
    lease = _run_leases.get(scope.run_lease_id)
    if (not lease or not lease.owns(scope) or not lease.tools or lease.tools.db is not db
            or lease.tools.user_id != scope.user_id
            or (f"{mount_path(namespace)}/mcp", installation_id) not in lease.input_routes):
        return None
    authorization = None
    if lease.input_gate is not None:
        authorization = lease.input_gate.callback_input(attempt_id, input_id)
        if authorization is None:
            return None
    return ConnectorCallback(scope, namespace, name, lease.tools, method == "POST", authorization)


def current_scope() -> McpScope | None:
    """The scope of the request being served, or None outside one."""
    return _current.get()


def set_current_scope(scope: McpScope | None):
    """Bind the scope for this task. Returns the ContextVar token so the caller
    can restore the previous value."""
    return _current.set(scope)


def reset_current_scope(token) -> None:  # type: ignore[no-untyped-def]
    _current.reset(token)
