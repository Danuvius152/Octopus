"""The MCP namespaces, served in-process instead of spawned.

Each namespace used to be a subprocess per session: 7 per session at ~39 MB
PSS, ~85% of Octopus's own memory, ~247 ms of import cost each on the
session-start path (polish-2026-09.md §4 B1). Served over streamable-HTTP from
this app, nothing is spawned.

Two properties are load-bearing and easy to break, so they are pinned here:
the tool NAME must not move (both CLIs build `mcp__<key>__<tool>` from the
config key, so a key change silently invalidates every prompt that documents
them), and one session's bearer must not resolve as another's.
"""

from __future__ import annotations

import pytest

from server import mcp_http
from server.harness import assembly
from server.mcp_identity import McpScope, mint, verify


@pytest.fixture
async def tool_owner():
    from server.database import Database
    from server.deps import set_user_manager
    from server.users import UserManager

    database = Database(":memory:")
    await database.initialize()
    users = UserManager(database)
    owner = await users.create_user(username="tool-owner", password="test-password")
    set_user_manager(users)
    try:
        yield owner
    finally:
        await database.close()


class TestIdentity:
    def test_current_callback_cannot_be_redirected_by_ambient_stdio_settings(self, monkeypatch):
        from server.mcp_identity import reset_current_scope, set_current_scope
        from server.mcp_servers import _host

        monkeypatch.setenv("OCTOPUS_API_BASE", "http://previous.invalid")
        monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "previous-token")
        monkeypatch.setenv("OCTOPUS_SESSION_ID", "previous")
        monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "previous-installation")
        scope = McpScope("current", user_id="owner")
        token = set_current_scope(scope)
        try:
            assert _host.resolve("OCTOPUS_API_BASE") == _host.api_base()
            assert verify(_host.resolve("OCTOPUS_AUTH_TOKEN")) == scope
            assert _host.resolve("OCTOPUS_SESSION_ID") == "current"
            assert _host.resolve("OCTOPUS_INSTALLATION_ID") is None
        finally:
            reset_current_scope(token)
        assert _host.resolve("OCTOPUS_API_BASE") == "http://previous.invalid"
        assert _host.resolve("OCTOPUS_AUTH_TOKEN") == "previous-token"

    def test_a_bearer_round_trips_to_its_scope(self):
        assert verify(mint("sess-a")) == McpScope("sess-a", None)

    def test_an_installation_rides_along(self):
        assert verify(mint("sess-a", "inst-1")) == McpScope("sess-a", "inst-1")

    def test_one_sessions_bearer_is_not_anothers(self):
        a, b = mint("sess-a"), mint("sess-b")
        assert a != b
        assert verify(a).session_id == "sess-a"
        assert verify(b).session_id == "sess-b"

    def test_a_tampered_bearer_proves_nothing(self):
        good = mint("sess-a")
        flipped = good[:-1] + ("0" if good[-1] != "0" else "1")
        assert verify(flipped) is None

    def test_a_relabelled_bearer_proves_nothing(self):
        """Swapping the session in the clear part must not survive: the
        signature covers it, so the claim no longer verifies."""
        good = mint("sess-a")
        _, install, user, sig = good.split(".")
        assert verify(f"sess-b.{install}.{user}.{sig}") is None

    def test_the_owner_cannot_be_edited_either(self):
        """The bearer carries whose call this is (multi-tenancy.md §7), so the
        signature has to cover that too — otherwise a tool call could be
        relabelled as another account's and the scope would agree."""
        good = mint("sess-a", None, "user-1")
        session, install, _user, sig = good.split(".")
        assert verify(f"{session}.{install}.user-2.{sig}") is None
        # And the honest one still verifies, with the owner intact.
        scope = verify(good)
        assert scope is not None and scope.user_id == "user-1"

    @pytest.mark.parametrize("bad", [None, "", "nope", "a.b", "a.b.c", "a.b.c.d.e"])
    def test_malformed_bearers_are_refused(self, bad):
        assert verify(bad) is None

    @pytest.mark.parametrize("parts", [4, 5, 7])
    @pytest.mark.parametrize("signature", ["", "a" * 63, "a" * 65, "F" * 64, "g" * 64, "é" * 64, "０" * 64],
                             ids=["empty", "short", "long", "uppercase", "nonhex", "latin1", "fullwidth"])
    def test_only_canonical_ascii_signatures_reach_verification(self, parts, signature):
        bearer = mint("sess-a", user_id="owner", wiki_task_id="task" if parts >= 5 else None,
                      run_lease_id="lease" if parts == 7 else None, work_id="work" if parts == 7 else None)
        assert len(bearer.split(".")) == parts
        assert verify(bearer) is not None
        assert verify(bearer.rsplit(".", 1)[0] + "." + signature) is None

    def test_a_valid_signature_shape_does_not_hide_a_master_key_failure(self, monkeypatch):
        from server import crypto

        token = mint("session")

        def unavailable():
            raise OSError("master key unavailable")

        monkeypatch.setattr(crypto, "master_key", unavailable)
        with pytest.raises(OSError, match="master key unavailable"):
            verify(token)


class TestMountedNamespaces:
    def test_retired_routes_and_tool_are_unavailable(self):
        from server.main import _mcp_mounts, app

        assert not any("/research" in path for path in app.openapi()["paths"])
        assert mcp_http.mount_path("research") not in _mcp_mounts
        for session_id in (None, "session"):
            entries = assembly.select_mcp_servers(["research", "ask"], [], {}, session_id=session_id).entries
            assert [entry.key for entry in entries] == ["ask"]

    def test_every_namespace_is_mounted(self):
        from server.main import _mcp_mounts

        for name in (
            "bg",
            "ask",
            "ask_agent",
            "schedule",
            "github",
            "gmail",
            "custom",
        ):
            assert mcp_http.mount_path(name) in _mcp_mounts

    def test_connectors_share_a_mount_per_kind(self):
        """One module serves every installation of a kind, so the URL is
        per-kind while the config key stays per-installation."""
        assert mcp_http.mount_path("gmail") == "/mcp/gmail"


class TestAssemblyEmitsHttpEntries:
    def test_gated_transport_covers_private_ask_and_connector_installation(self):
        from types import SimpleNamespace

        from server.harness.antigravity_acp import _session_params
        from server.harness.profile import McpServerEntry, TurnContext

        connector = SimpleNamespace(kind="custom", mcp_key=lambda row: f"demo_{row['id'][:6]}")
        entries = assembly.select_mcp_servers(
            ["ask"], [(connector, {"id": key}) for key in ("abcdef-1", "123456-2")], {},
            session_id="session", user_id="owner",
            wiki_task_id="wiki", run_lease_id="lease", work_id="work", transport_only=True,
        ).entries
        assert [e.key for e in entries] == ["ask", "wiki", "demo_abcdef", "demo_123456"]
        assert entries[2].url == entries[3].url
        for entry, installation in zip(entries, [None, None, "abcdef-1", "123456-2"], strict=True):
            assert verify(entry.credential) is None
            assert verify(entry.credential, transport_only=True) == McpScope(
                "session", installation, "owner", "wiki", "lease", "work",
            )
        context = TurnContext("", "/tmp", None, "synthetic", None, None, None,
                              [*entries, McpServerEntry("local", command="/usr/bin/false")], None)
        params = _session_params(context, "/tmp", native_mcp=entries[0], eager_builtins=True)
        assert [item["name"] for item in params["mcpServers"]] == ["wiki", "demo_abcdef", "demo_123456", "local"]
        assert params["_meta"]["antigravity"]["eagerMcpServers"] == ["wiki"]

    def test_a_session_gets_http_entries(self):
        entries = assembly.select_mcp_servers(None, [], {}, session_id="s-1").entries
        assert entries, "expected the builtin namespaces"
        assert all(e.is_http for e in entries)
        assert all(e.url.endswith("/mcp") for e in entries)
        assert all(not e.command for e in entries), "nothing should be spawned"

    def test_the_key_is_unchanged_so_tool_names_do_not_move(self):
        """`mcp__bg__run` must stay `mcp__bg__run`. The key is what both CLIs
        build the tool name from."""
        entries = assembly.select_mcp_servers(["bg", "ask"], [], {}, session_id="s-1").entries
        assert {e.key for e in entries} == {"bg", "ask"}

    def test_each_entry_carries_its_own_session_scope(self):
        entries = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-9").entries
        assert verify(entries[0].credential) == McpScope("s-9", None)

    def test_two_sessions_get_distinguishable_entries(self):
        a = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-a").entries[0]
        b = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-b").entries[0]
        assert a.url == b.url, "same mount"
        assert a.credential != b.credential, "different scope"

    def test_an_agents_selection_is_respected(self):
        entries = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-1").entries
        assert [e.key for e in entries] == ["bg"]

    def test_without_a_session_it_falls_back_to_stdio(self):
        """`build_argv` inspects argv without a session; there is nothing to
        scope a bearer to, so those entries stay spawnable."""
        entries = assembly.select_mcp_servers(["bg"], [], {"X": "1"}).entries
        assert entries and not entries[0].is_http
        assert entries[0].command


class TestRendering:
    @pytest.mark.parametrize("question_timeout, expected", [(1800, 1860), (4000, 4060), (0, 2147483647)])
    def test_codex_question_transport_outlives_the_host_deadline(self, monkeypatch, question_timeout, expected):
        from server.config import settings
        from server.harness import RunConfig, get_harness

        monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", question_timeout)
        run = get_harness("codex").create_run(RunConfig(session_id="question-transport", mcp_servers=["ask", "bg"]))
        argv, _ = run.build_argv("Ask a question", "/tmp", None)
        assert f"mcp_servers.ask.tool_timeout_sec={expected}" in argv
        assert not any("mcp_servers.bg.tool_timeout_sec=" in arg for arg in argv)
        assert argv[:2] == ["codex", "app-server"]

    def test_claude_renders_http_with_the_bearer_only_in_the_private_file(self):
        from server.harness import RunConfig, get_harness
        from tests.harness_profiles import claude_config

        run = get_harness("claude-code").create_run(RunConfig(session_id="s-1", mcp_servers=["bg"]))
        argv, options = run.build_argv("hello", "/tmp")
        rendered = claude_config(argv, options)["mcpServers"]["bg"]
        assert rendered["type"] == "http"
        assert rendered["url"].endswith("/mcp/bg/mcp")
        bearer = rendered["headers"]["Authorization"].removeprefix("Bearer ")
        assert verify(bearer).session_id == "s-1"
        assert bearer not in str(argv) and bearer not in repr(options["private_settings"])
        assert "command" not in rendered

    def test_codex_renders_a_url_and_an_env_var_name(self):
        """Codex cannot take an arbitrary header — `--env` is stdio-only there —
        so it gets the URL plus the NAME of a var to read the bearer from."""
        from server.harness import codex

        e = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-1").entries[0]
        ctx = type("Ctx", (), {"mcp_servers": [e]})()
        args = codex._mcp_config_args(ctx)
        flat = " ".join(args)
        assert "mcp_servers.bg.url=" in flat
        assert "mcp_servers.bg.bearer_token_env_var=" in flat
        assert "OCTOPUS_MCP_BEARER_BG" in flat
        assert "mcp_servers.bg.command=" not in flat, "nothing is spawned"

    def test_codex_puts_the_bearer_in_the_turn_env(self):
        from server.harness import codex

        e = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-1").entries[0]
        ctx = type("Ctx", (), {"mcp_servers": [e]})()
        env: dict[str, str] = {}
        codex._apply_mcp_bearers(env, ctx)
        assert env["OCTOPUS_MCP_BEARER_BG"] == e.credential


class TestServedToolCalls:
    """A tool call over the real transport, which is where B1's one defect was.

    Nothing else in the suite drives a mounted namespace end to end: the tool
    bodies are unit-tested by calling them directly, and the argv tests stop at
    the config. Both pass while every actual call fails, which is exactly what
    happened — FastMCP runs a `def` tool on the event loop, and every body here
    makes a blocking HTTP call back into this same process, so each call
    deadlocked for its own 15-second timeout and answered "failed to reach
    Octopus". These tests are the missing middle.
    """

    @pytest.mark.asyncio
    async def test_a_sync_tool_answers_over_http(self, tool_owner):
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        from server.config import settings
        from server.routers import schedules as schedules_routes
        from tests.callback_api import start_callback_api

        api = await start_callback_api(schedules_routes.session_router, readiness_token=mint("readiness", user_id=tool_owner["id"]))
        original_port = settings.port
        settings.port = api.port
        try:
            url = f"http://127.0.0.1:{api.port}/mcp/schedule/mcp"
            # The bearer is how a call says which session it belongs to
            # (mcp_identity); the timeout is what makes a regression fail here
            # rather than hang the suite — a tool that deadlocks the loop cannot
            # finish inside it.
            client = httpx.AsyncClient(
                headers={"Authorization": f"Bearer {mint('no-such-session', user_id=tool_owner['id'])}"},
                timeout=15,
            )
            async with streamable_http_client(url, http_client=client) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    assert {t.name for t in listed.tools} == {
                        "create",
                        "list",
                        "update",
                        "delete",
                    }
                    result = await session.call_tool("list", {})
            answer = result.content[0].text  # type: ignore[union-attr]
        finally:
            settings.port = original_port
            await api.stop()

        # The tool reached the REST route and relayed its answer. "failed to
        # reach Octopus … timed out" here means the loop was starved by the
        # tool's own blocking call — the bug this pins.
        assert "Invalid token" in answer
        assert "failed to reach Octopus" not in answer

    @pytest.mark.asyncio
    async def test_every_namespace_serves_its_tools_off_the_loop(self):
        """No `def` body is left dispatching on the event loop.

        Checked per namespace rather than for one, because a new tool module
        would otherwise reintroduce the deadlock for its own namespace only.
        """
        for name, server in mcp_http.build_servers(fresh=True).items():
            tools = server._tool_manager._tools
            assert tools, f"{name} registered no tools"
            for tool_name, tool in tools.items():
                assert tool.is_async, f"mcp__{name}__{tool_name} runs on the loop"

    @pytest.mark.asyncio
    async def test_a_second_host_in_the_process_still_serves(self, tool_owner):
        """Stopping one host must not take the transport down with it.

        `sse_starlette` decides whether to cut an SSE stream short from a
        process-global class attribute that latches on the first uvicorn server
        to stop, and every MCP response is an SSE stream — so a suite that
        stands hosts up and tears them down used to poison itself: the second
        host answered HTTP 200 and then a truncated body, on every namespace,
        for the rest of the process. Under a real CLI that reads as a turn in
        which the model had no tools, which is a long way from the cause.

        Two hosts in sequence, both asked for a complete answer, with the
        latch set between them by hand. Setting it is not cheating: it is
        precisely what sse_starlette's own watcher does within half a second of
        the first host stopping. Doing it here rather than waiting for the tick
        is what makes this test fail on a regression every time instead of
        whenever the timing lines up.
        """
        import httpx
        from sse_starlette.sse import AppStatus

        from server.routers import schedules as schedules_routes
        from tests.callback_api import start_callback_api

        for round_ in range(2):
            if round_:
                AppStatus.should_exit = True
            api = await start_callback_api(schedules_routes.session_router, readiness_token=mint("readiness", user_id=tool_owner["id"]))
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    reply = await client.post(
                        f"http://127.0.0.1:{api.port}/mcp/bg/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {"name": "t", "version": "1"},
                            },
                        },
                        headers={
                            "Authorization": f"Bearer {mint('s-1', user_id=tool_owner['id'])}",
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                    )
                assert reply.status_code == 200, (round_, reply.status_code)
                assert b"serverInfo" in reply.content, (round_, reply.content)
            finally:
                await api.stop()
            # And a stopped host leaves the process able to serve, which is the
            # contract the rest of the real-CLI tier rests on.
            assert AppStatus.should_exit is False

    @pytest.mark.asyncio
    async def test_a_400_is_logged_with_the_sdks_reason(self, caplog, tool_owner):
        """The Monitor only records the status; the reason is in the body.

        Every CLI start draws one 400 per namespace, and without the SDK's
        message and the headers its 400 branches check, the cause can't be
        told apart from the next request, which succeeds.
        """
        import logging

        import httpx

        from server.routers import schedules as schedules_routes
        from tests.callback_api import start_callback_api

        api = await start_callback_api(schedules_routes.session_router, readiness_token=mint("readiness", user_id=tool_owner["id"]))
        try:
            with caplog.at_level(logging.INFO, logger="server.mcp_http"):
                async with httpx.AsyncClient(timeout=10) as client:
                    reply = await client.post(
                        f"http://127.0.0.1:{api.port}/mcp/bg/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={
                            "Authorization": f"Bearer {mint('s-1', user_id=tool_owner['id'])}",
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                    )
        finally:
            await api.stop()
        assert reply.status_code == 400
        logged = [r.getMessage() for r in caplog.records if "-> 400" in r.getMessage()]
        assert len(logged) == 1
        assert "mcp/bg: POST -> 400" in logged[0]
        assert "Missing session ID" in logged[0]
        assert "mcp-session-id=absent" in logged[0]


class TestScopeMiddlewareDuplicateHeaders:
    @pytest.fixture
    async def mounted(self, tool_owner):
        import asyncio

        from fastapi import FastAPI
        from mcp.server.fastmcp import FastMCP

        from tests.callback_api import _own_namespaces

        app = FastAPI()
        servers = {"cleanup": FastMCP("Duplicate header check")}
        mcp_http.mount_all(app, servers)
        ready, release = asyncio.Event(), asyncio.Event()
        owner_task = asyncio.create_task(_own_namespaces(app, servers, ready, release))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            yield app, servers["cleanup"].session_manager, tool_owner["id"]
        finally:
            release.set()
            await asyncio.wait_for(owner_task, 3)

    @staticmethod
    async def _send_raw(app, method: str, path: str, headers: list[tuple[bytes, bytes]], body: bytes = b""):
        messages: list[dict] = []
        sent_request = False

        async def receive():
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"127.0.0.1:8000"), *headers],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }
        await app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        payload = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return start["status"], dict(start.get("headers") or []), payload

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
    @pytest.mark.parametrize("order", ["victim_first", "unknown_first"])
    async def test_duplicate_mcp_session_id_is_rejected_and_preserves_transport(self, mounted, method, order):
        import json

        app, manager, owner_id = mounted
        victim_bearer = f"Bearer {mint('victim', user_id=owner_id)}".encode()
        attacker_bearer = f"Bearer {mint('attacker', user_id=owner_id)}".encode()
        init_body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "victim", "version": "1"}},
        }).encode()
        status, resp_headers, _ = await self._send_raw(
            app, "POST", "/mcp/cleanup/mcp",
            [
                (b"authorization", victim_bearer),
                (b"accept", b"application/json, text/event-stream"),
                (b"content-type", b"application/json"),
            ],
            init_body,
        )
        assert status == 200
        victim_sid = resp_headers[b"mcp-session-id"]
        assert victim_sid.decode() in manager._server_instances

        pair = (
            [(b"mcp-session-id", victim_sid), (b"mcp-session-id", b"unknown-id")]
            if order == "victim_first"
            else [(b"mcp-session-id", b"unknown-id"), (b"mcp-session-id", victim_sid)]
        )
        status, _, body = await self._send_raw(
            app, method, "/mcp/cleanup/mcp",
            [
                (b"authorization", attacker_bearer),
                (b"accept", b"application/json, text/event-stream"),
                (b"content-type", b"application/json"),
                *pair,
            ],
        )
        assert status == 400
        assert b"Duplicate" in body
        assert victim_sid.decode() in manager._server_instances

        # Single foreign session ID remains rejected with 404.
        status, _, _ = await self._send_raw(
            app, "DELETE", "/mcp/cleanup/mcp",
            [(b"authorization", attacker_bearer), (b"mcp-session-id", victim_sid)],
        )
        assert status == 404
        assert victim_sid.decode() in manager._server_instances

        # Single owner DELETE retires the transport normally.
        status, _, _ = await self._send_raw(
            app, "DELETE", "/mcp/cleanup/mcp",
            [(b"authorization", victim_bearer), (b"mcp-session-id", victim_sid)],
        )
        assert status == 200
        assert victim_sid.decode() not in manager._server_instances

    @pytest.mark.asyncio
    @pytest.mark.parametrize("header_name,first,second", [
        (b"authorization", b"Bearer a", b"Bearer b"),
        (b"x-octopus-agy-ask-relay", b"1", b"0"),
    ])
    async def test_duplicate_auth_or_relay_header_is_rejected(self, mounted, header_name, first, second):
        app, _, owner_id = mounted
        headers = [(header_name, first), (header_name, second)]
        if header_name != b"authorization":
            headers.append((b"authorization", f"Bearer {mint('s', user_id=owner_id)}".encode()))
        status, _, body = await self._send_raw(app, "POST", "/mcp/cleanup/mcp", headers)
        assert status == 400
        assert b"Duplicate" in body
