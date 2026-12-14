"""Every data route says whose data it is (multi-tenancy.md §5).

Ownership is enforced at ~130 routes, and the failure mode of "remember to
scope this lookup" is that one is forgotten, nothing goes red, and the bug is
found by somebody seeing another account's work. `test_tenant_isolation.py`
asks "can Vera reach Archer's?" of the surfaces it knows about; this asks a
structural question no new route can avoid: does it take a scope at all?

A route that legitimately has none is listed below **with the reason**. Adding
to that list is a deliberate act with a justification attached; forgetting to
scope a new route is not.
"""

from __future__ import annotations

import ast
import pathlib

from fastapi import APIRouter, Depends, FastAPI, routing
from fastapi.routing import APIRoute

from server import deps
from server.auth import verify_token
from server.main import app
from server.routers import files

ROUTERS = pathlib.Path(__file__).resolve().parent.parent / "server" / "routers"
_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "websocket"}

# The dependency aliases that answer "whose rows may this request see". Matched
# by name because `from __future__ import annotations` leaves annotations as
# strings in some routers and as objects in others, so both spellings appear.
SCOPE_MARKERS = (
    "ScopeUser",
    "scope_user_id",
    "CurrentUser",
    "current_user",
    "AuthenticatedAccount",
    "authenticated_account",
    "AdminUser",
    "require_admin",
    "ViewerUser",
    "viewer_user_id",
)

SCOPE_GUARDS = (
    deps.scope_user_id, deps.authenticated_account, deps.current_user, deps.require_admin,
    deps.viewer_user_id,
    # These resolve the original session and current file sources inside the worker.
    files._viewer_metadata, files._viewer_snapshot,
    files.viewer_sources, files.browse_viewer_source, files.find_viewer_files,
)

# (method, path) -> why this one carries no account scope.
UNSCOPED_BY_DESIGN: dict[tuple[str, str], str] = {
    ("GET", "/health"): "liveness; says nothing about anybody's data",
    ("GET", "/ready"): "installation readiness; exposes no account data",
    **{
        (method, "/api/sessions/{session_id}/submissions/{tail:submission_tail}"):
            "reject_ambiguous_submission_path always returns 404 without looking up a session or submission"
        for method in ("GET", "POST", "DELETE")
    },
    ("GET", "/api/backends"): (
        "which harnesses this box has installed — a property of the install"
    ),
    ("GET", "/api/auth/state"): (
        "whether this install has accounts yet; the sign-in screen cannot ask "
        "the right question without it, and it is answered before anyone is "
        "signed in"
    ),
    ("POST", "/api/auth/login"): "the request that establishes who you are",
    ("POST", "/api/auth/register"): "same, with an invite code",
    ("POST", "/api/auth/setup"): (
        "dedicated setup proof creates the first owned account on an empty install"
    ),
    ("GET", "/api/connectors/catalog"): (
        "what this install can connect to: the kinds and whether each has an "
        "OAuth client registered. Install-level and the same for everybody"
    ),
    ("GET", "/api/connectors/{kind}/oauth-client"): (
        "the same install-level config, per kind, minus the secret — you cannot "
        "decide whether to connect GitHub without being told this box has a "
        "GitHub app"
    ),
    ("GET", "/api/connectors/oauth/callback"): (
        "the provider's browser redirect. It carries no bearer of ours at all; "
        "`state` is the CSRF anchor and the account comes from the pending "
        "login the authenticated `oauth/start` created"
    ),
    # The application surface authorises through `_viewer`, which returns the
    # account to scope the row lookup with — or the sentinel for an app's own
    # scoped token, which already names one application. A `ScopeUser` here
    # would refuse the app's own credential.
    ("GET", "/apps/{app_id}"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/{path}"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("POST", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("PUT", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("PATCH", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("DELETE", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/agent/agents"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/agent/client.js"): (
        "scoped by `_application_for_request`: app token or account lookup, with current owner availability"
    ),
    ("GET", "/apps/{app_id}/wiki/{operation}"): "scoped by `_app_for_agent_api` and the registered wiki app binding",
    ("POST", "/apps/{app_id}/wiki/{operation}"): "scoped by `_app_for_agent_api` and the registered wiki app binding",
    ("PUT", "/apps/{app_id}/wiki/{operation}"): "scoped by `_app_for_agent_api` and the registered wiki app binding",
    ("GET", "/apps/{app_id}/agent/conversations"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/agent/conversations/{conversation_id}"): (
        "scoped by `_viewer`"
    ),
    ("GET", "/apps/{app_id}/agent/conversations/{conversation_id}/requests/{request_id}"): (
        "scoped by `_app_for_agent_api` and the conversation's app_id"
    ),
    ("DELETE", "/apps/{app_id}/agent/conversations/{conversation_id}"): (
        "scoped by `_viewer`"
    ),
    ("POST", "/apps/{app_id}/agent/ask"): "scoped by `_viewer`",
    ("POST", "/apps/{app_id}/agent/chat"): "scoped by `_viewer`",
}


def _dependency_has_scope(dependency) -> bool:
    """A scoped service dependency carries its account guard to the route.

    Inspect actual dependency calls recursively, not an arbitrary alias name.
    Authentication alone does not qualify as an ownership scope.
    """
    return any(dependency.call is guard for guard in SCOPE_GUARDS) or any(
        _dependency_has_scope(child) for child in dependency.dependencies
    )


def _routes(application: FastAPI = app) -> list[tuple[str, str, bool]]:
    out: list[tuple[str, str, bool]] = []
    # Newer FastAPI keeps included routers lazy. Its contexts expose the
    # effective path and dependencies, including guards added by include_router.
    iter_contexts = getattr(routing, "iter_route_contexts", iter)
    for route in iter_contexts(application.routes):
        if not isinstance(getattr(route, "original_route", route), APIRoute):
            continue
        scoped = _dependency_has_scope(route.dependant)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            out.append((method, route.path, scoped))
    return out


def test_nested_router_paths_and_inherited_guards_are_inspected():
    async def endpoint():
        return {}

    child = APIRouter()
    child.add_api_route("/data", endpoint, methods=["GET", "POST"])
    parent = APIRouter()
    parent.include_router(child, prefix="/inner")
    application = FastAPI()
    application.include_router(parent, prefix="/public")
    application.include_router(
        parent, prefix="/private", dependencies=[Depends(deps.scope_user_id)]
    )
    assert set(_routes(application)) == {
        ("GET", "/public/inner/data", False),
        ("POST", "/public/inner/data", False),
        ("GET", "/private/inner/data", True),
        ("POST", "/private/inner/data", True),
    }


def test_a_scope_named_endpoint_without_authorization_is_not_scoped():
    async def current_user():
        return {"user_id": "unverified"}

    route = APIRoute("/fake", current_user)
    assert not _dependency_has_scope(route.dependant)


def test_a_scope_named_nested_dependency_without_authorization_is_not_scoped():
    async def scope_user_id():
        return "unverified"

    unverified = Depends(scope_user_id)

    async def endpoint(user_id=unverified):
        return {"user_id": user_id}

    route = APIRoute("/fake", endpoint)
    assert not _dependency_has_scope(route.dependant)


def test_a_nested_real_scope_dependency_is_scoped():
    async def access(user_id: deps.ScopeUser = None):
        return user_id

    authorized = Depends(access)

    async def endpoint(user_id=authorized):
        return {"user_id": user_id}

    scoped_app = FastAPI()
    scoped_app.add_api_route("/real", endpoint)
    route = next(r for r in scoped_app.routes if isinstance(r, APIRoute))
    assert _dependency_has_scope(route.dependant)


def test_an_authenticated_account_dependency_is_scoped():
    async def endpoint(authentication: deps.AuthenticatedAccount):
        return {"user_id": authentication.user["id"]}

    route = APIRoute("/account", endpoint)
    assert _dependency_has_scope(route.dependant)


def test_authentication_alone_is_not_an_account_scope():
    authentication = Depends(verify_token)

    async def endpoint(token=authentication):
        return {"authenticated": bool(token)}

    route = APIRoute("/authentication", endpoint)
    assert not _dependency_has_scope(route.dependant)


def test_viewer_credential_extraction_alone_is_not_an_account_scope():
    async def endpoint(token: deps.ViewerToken):
        return {"credential_present": bool(token)}

    route = APIRoute("/viewer-credential", endpoint)
    assert not _dependency_has_scope(route.dependant)


def test_every_route_is_scoped_or_listed_with_a_reason():
    missing = [
        f"{method} {path}"
        for method, path, scoped in _routes()
        if not scoped and (method, _normalise(path)) not in UNSCOPED_BY_DESIGN
    ]
    assert not missing, (
        "these routes take no account scope and are not in "
        "UNSCOPED_BY_DESIGN:\n  " + "\n  ".join(sorted(missing)) + "\n\n"
        "Add `user_id: ScopeUser = None` and pass it to the lookup, or list the "
        "route above with the reason it needs none."
    )


def test_the_exemption_list_has_no_stale_entries():
    """A route that has since been scoped, renamed or removed must leave the
    list, or the list stops meaning anything."""
    live = {(method, _normalise(path)) for method, path, scoped in _routes() if not scoped}
    stale = sorted(f"{m} {p}" for (m, p) in UNSCOPED_BY_DESIGN if (m, p) not in live)
    assert not stale, (
        "UNSCOPED_BY_DESIGN lists routes that are now scoped or gone:\n  "
        + "\n  ".join(stale)
    )


def _normalise(path: str) -> str:
    """`{path:path}` and `{path}` are the same route to a reader."""
    return path.replace(":path}", "}")


def test_the_scope_markers_are_real_dependencies():
    """The names above are matched textually, so a typo would silently exempt
    everything. Each one has to exist in `server.deps`."""
    from server import deps

    for name in SCOPE_MARKERS:
        assert hasattr(deps, name), f"{name} is not in server.deps"


def _endpoints_declaring_a_scope():
    """`(where, name, body)` for every route function that takes a `ScopeUser`."""
    for path in sorted(ROUTERS.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            decorated = any(
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and d.func.attr in _HTTP_METHODS
                for d in node.decorator_list
            )
            if not decorated:
                continue
            args = node.args.args + node.args.kwonlyargs
            declares = any(
                a.arg == "user_id"
                and a.annotation is not None
                and "ScopeUser" in ast.unparse(a.annotation)
                for a in args
            )
            if declares:
                body = ast.unparse(ast.Module(body=node.body, type_ignores=[]))
                yield f"{path.name}:{node.lineno}", node.name, body


def test_a_route_that_takes_a_scope_actually_uses_it():
    """Declaring `user_id: ScopeUser` and then ignoring it is worse than not
    declaring it: the route reads as scoped, the test above passes, and every
    row it writes is unowned or somebody else's.

    Six routes were exactly that — the whole of `agents.py`'s write half. A
    second account could create an agent it then could not open a session
    under (the row had no owner), and could rename, pin, unpin and unarchive
    *anybody's* agent by id. Found by registering a second account on a
    running deployment and watching it fail to use what it had just made.
    """
    ignored = [
        f"{where} {name}"
        for where, name, body in _endpoints_declaring_a_scope()
        if "user_id" not in body
    ]
    assert not ignored, (
        "these routes declare an account scope and never use it:\n  "
        + "\n  ".join(ignored)
        + "\n\nPass `user_id` to the lookup, or drop the parameter so the "
        "route stops claiming to be scoped."
    )
