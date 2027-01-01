"""Immutable request evidence, distinct from an operation's current permission."""

from dataclasses import dataclass

from ..db.base import AccountAccess
from ..mcp_identity import McpScope, scope_is_live, session_tool_is_current
from .store import WikiError
from .tasks import WikiTask, tasks


@dataclass(frozen=True)
class AppBinding:
    app_id: str
    registration_generation: str


@dataclass(frozen=True)
class WikiCaller:
    scope: McpScope | None = None
    app_binding: AppBinding | None = None
    tool: str | None = None
    account: AccountAccess | None = None
    original_task: WikiTask | None = None

    @property
    def app_id(self) -> str | None:
        return self.app_binding.app_id if self.app_binding else None

    @property
    def authenticated_app_id(self) -> str | None:
        # Account bearers also traverse bound routes. Only the App credential
        # captures owner access without an account token digest.
        if self.account is not None and self.account.token_hash is None:
            return self.app_id
        return None

    def require_binding(self, registration: dict) -> None:
        self.require_access()
        if self.app_binding is None:
            return
        if registration.get("app_id") != self.app_binding.app_id:
            raise WikiError("This application is not bound to this wiki", 403)
        if registration["registration_generation"] != self.app_binding.registration_generation:
            from .maintenance_selections import error

            raise error("registration_changed", "Wiki registration changed; retry with the current binding", 409)

    def require_access(self) -> None:
        if self.account is not None and not self.account.current():
            raise WikiError("The original Wiki credential is no longer authorized", 401 if self.app_binding else 403)
        if self.scope is not None and not scope_is_live(self.scope):
            raise WikiError("The original Wiki caller is no longer active", 403)
        if self.original_task is not None and tasks.resolve(self.scope) is not self.original_task:
            raise WikiError("The original Wiki task is no longer active", 403)
        if self.tool and self.scope is not None and not session_tool_is_current(self.scope, "wiki", self.tool):
            raise WikiError("Wiki tool is unavailable to the original Run", 403)

    def task(self, user_id, registration, **policy):
        self.require_binding(registration)
        return tasks.caller(user_id, self.scope, registration, app_id=self.app_id, **policy)
