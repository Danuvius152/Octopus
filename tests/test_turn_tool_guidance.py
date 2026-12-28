"""Selected tool instructions at each native launch boundary."""

import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from server.connectors.base import ConnectorInstallation
from server.connectors.custom import CustomConnector
from server.connectors.gmail import GmailConnector
from server.harness import RunConfig, assembly, get_harness
from server.harness.antigravity_acp import _session_params
from server.harness.codex_app_server import thread_start_params
from server.mcp_identity import permits_session_tool, verify
from server.sessions.base import ForkError
from server.wiki.tasks import tasks
from tests.agy_acp_support import _conversation, _turn, _wire
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.claude_runtime import inputs
from tests.native_app_server import native_runtime as native_runtime
from tests.native_app_server import wire_frames
from tests.session_runtime import wait_dispatch_idle

BACKENDS = ("claude-code", "codex", "antigravity-cli")
BUILTINS = ("bg", "ask", "ask_agent", "schedule")
SUBSETS = [[key for i, key in enumerate(BUILTINS) if mask & (1 << i)] for mask in range(16)]


def render(backend, ctx):
    if backend == "antigravity-cli":
        params = _session_params(ctx, ctx.working_dir)
        return [s["name"] for s in params["mcpServers"]], params["_meta"]["antigravity"]["systemPrompt"]["append"]
    argv, _ = get_harness(backend).profile.build_turn_argv(ctx)
    if backend == "codex":
        mounts = [a.split(".")[1] for a in argv if a.startswith("mcp_servers.") and ".url=" in a]
        return mounts, thread_start_params(ctx, None, None, "default")["developerInstructions"]
    mounts = list(json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"])
    return mounts, argv[argv.index("--append-system-prompt") + 1]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("selection", [None, *SUBSETS], ids=["default", *["-".join(s) or "empty" for s in SUBSETS]])
def test_selected_tools_reach_native_mounts_and_instructions_once(backend, selection, tmp_path):
    issued = []
    config = RunConfig(session_id="session", mcp_servers=selection, system_prompt="Agent persona")
    ctx = assembly.assemble_turn(get_harness(backend).profile, config, "hi", str(tmp_path), protect_bearer=issued.append)
    expected = list(BUILTINS) if selection is None else selection
    mounts, instructions = render(backend, ctx)
    assert mounts == [entry.key for entry in ctx.mcp_servers] == expected
    assert issued == [entry.credential for entry in ctx.mcp_servers]
    assert "Agent persona" in instructions
    if backend == "antigravity-cli":
        assert set(re.findall(r"mcp_(ask_agent|ask|bg|schedule)_", instructions)) == set(expected)
        assert "mcp__" not in instructions
    else:
        assert set(re.findall(r"mcp__(\w+?)__", instructions)) == set(expected)
    if "ask_agent" in expected:
        assert "`request` is required" in instructions
        assert "exactly one of `name` and `delegation_id`" in instructions


def test_claude_denials_apply_to_individual_operations_and_dependent_advice(tmp_path):
    denied = ["mcp__bg", "mcp__ask__*", "mcp__ask_agent__answer", "mcp__schedule__*te"]
    config = RunConfig(session_id="session", tool_deny=denied)
    ctx = assembly.assemble_turn(get_harness("claude-code").profile, config, "hi", str(tmp_path))
    mounts, instructions = render("claude-code", ctx)
    assert mounts == list(BUILTINS)
    assert set(re.findall(r"mcp__\w+", instructions)) == {
        "mcp__ask_agent__ask", "mcp__ask_agent__list", "mcp__ask_agent__cancel", "mcp__ask_agent__handoff",
        "mcp__schedule__list",
    }
    assert "bg_run" not in instructions and "AskUserQuestion" not in instructions
    assert "cron" not in instructions


@pytest.mark.parametrize("rule", ["Bash", "Write,Bash", "Bash(*)"])
def test_claude_background_guidance_respects_native_bash_denial(rule):
    config = RunConfig(session_id="session", mcp_servers=["bg"], tool_deny=[rule])
    argv, _ = get_harness("claude-code").create_run(config).build_argv("hi", ".")
    assert rule in argv[argv.index("--disallowedTools") + 1]
    prompt = argv[argv.index("--append-system-prompt") + 1]
    assert "mcp__bg__run" in prompt and "Bash" not in prompt and "bg_run" not in prompt


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("session_id", [None, "session"])
def test_duplicate_mount_fails_before_credentials_or_rendering(backend, session_id):
    pairs = [(GmailConnector(), ConnectorInstallation(f"abcdef-secret-{i}", "gmail", "private-account"))
             for i in (1, 2)]
    issued = []
    config = RunConfig(session_id=session_id, connectors=pairs)
    with pytest.raises(ValueError, match="gmail_abcdef") as error:
        assembly.assemble_turn(get_harness(backend).profile, config, "hi", ".", protect_bearer=issued.append)
    assert not issued
    assert "secret" not in str(error.value) and "private-account" not in str(error.value)


async def install_mail(db, session, identifier):
    await db.save_connector_installation(
        installation_id=identifier, user_id=session.user_id, kind="gmail", label="private-account",
        auth_type="oauth", secret_encrypted="fixture", created_at="2026-01-01", external_account_id=identifier,
    )
    await db.set_owned_agent_connector(session.agent_id, identifier, True, session.user_id)


async def test_held_claude_refuses_conflict_and_session_recovers(claude_runtime, tmp_path, caplog):
    manager, db, session, starts, events = claude_runtime

    async def send(prompt):
        ticket = await manager.start_message(session.id, prompt)
        return (await asyncio.wait_for(ticket.wait(), 5)).outcome.status

    await install_mail(db, session, "abcdef-first")
    assert await send("First") == "success"
    await install_mail(db, session, "abcdef-second")
    assert await send("Conflict") == "failed"
    assert len(starts) == len(await inputs(tmp_path, 1)) == 1
    assert "gmail_abcdef" in str(events)
    for private in ("private-account", "abcdef-first", "abcdef-second"):
        assert private not in str(events) + caplog.text
    with pytest.raises(ForkError) as refused:
        await manager.fork_session(session.id, 0, revert_files=True)
    assert refused.value.reason == "mcp_mount_conflict"
    await db.set_owned_agent_connector(session.agent_id, "abcdef-second", False, session.user_id)
    assert await send("Recovered") == "success"
    assert len(await inputs(tmp_path, 2)) == 2


def test_codex_rejects_distinct_mounts_sharing_a_bearer_environment_variable():
    pairs = []
    for kind in ("team-mail", "team_mail"):
        connector = CustomConnector(dict(kind=kind, display_name="private-account", api_base="https://private.invalid/",
                                         authorize_url="https://example.org/auth", token_url="https://example.org/token"))
        pairs.append((connector, ConnectorInstallation("abcdef-" + kind, kind, "private-account")))
    config = RunConfig(session_id="session", connectors=pairs)
    with pytest.raises(ValueError, match="team-mail_abcdef.*team_mail_abcdef") as error:
        get_harness("codex").create_run(config).build_argv("hi", ".")
    assert "private-account" not in str(error.value) and "private.invalid" not in str(error.value)
    get_harness("claude-code").create_run(config).build_argv("hi", ".")
    pairs[1][1].id = "123456-second"
    _, options = get_harness("codex").create_run(config).build_argv("hi", ".")
    env = options["env"]
    assert env["OCTOPUS_MCP_BEARER_TEAM_MAIL_ABCDEF"] != env["OCTOPUS_MCP_BEARER_TEAM_MAIL_123456"]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("questions", ["enabled", "disabled", "unattended"])
def test_gmail_requires_a_human_confirmation_channel(backend, questions):
    config = RunConfig(session_id="session", mcp_servers=[] if questions == "disabled" else ["ask"],
                       connectors=[(GmailConnector(), ConnectorInstallation("123456-user", "gmail", "account"))])
    if questions == "unattended":
        config.question_target = "none"
    ctx = assembly.assemble_turn(get_harness(backend).profile, config, "hi", ".")
    mounts, instructions = render(backend, ctx)
    assert mounts == [*config.mcp_servers, "gmail_123456"]
    prefix = "mcp_gmail_123456_" if backend == "antigravity-cli" else "mcp__gmail_123456__"
    assert prefix + "create_draft" in instructions
    if questions == "enabled":
        assert prefix + "send_draft" in instructions and "explicit yes" in instructions
        assert ("mcp_ask_user" if backend == "antigravity-cli" else "mcp__ask__user") in instructions
    else:
        assert "send_draft" not in instructions and "ask__user" not in instructions and "ask_user" not in instructions
        assert set(re.findall(re.escape(prefix) + r"(\w+)", instructions)) == {"create_draft"}
        assert "Do not send" in instructions


def test_gmail_without_confirmation_or_draft_permission_recommends_no_operation():
    config = RunConfig(session_id="session", mcp_servers=[], tool_deny=["mcp__gmail_123456__create_draft"],
                       connectors=[(GmailConnector(), ConnectorInstallation("123456-test", "gmail", "account"))])
    ctx = assembly.assemble_turn(get_harness("claude-code").profile, config, "hi", ".")
    assert "mcp__gmail" not in ctx.system_prompt
    assert "Do not send" in ctx.system_prompt


@pytest.mark.parametrize("rule", [
    "mcp__ask__user", "mcp__gmail_123456__send_draft",
    "Write,mcp__gmail_123456__send_draft",
    "mcp__ask__use[r,x]",  # Only the intact host glob matches user.
])
def test_gmail_denied_operation_is_absent_from_intro_and_tool_list(rule):
    config = RunConfig(session_id="session", tool_deny=[rule, "mcp__gmail_123456__get"],
                       connectors=[(GmailConnector(), ConnectorInstallation("123456-test", "gmail", "account"))])
    ctx = assembly.assemble_turn(get_harness("claude-code").profile, config, "hi", ".")
    assert "create_draft" in ctx.system_prompt
    assert "send_draft" not in ctx.system_prompt and "search/get" not in ctx.system_prompt
    assert "mcp__gmail_123456__get" not in ctx.system_prompt


@pytest.mark.parametrize("denied", [None, "load_guide", "info", "read_many", "search", "*"])
def test_task_wiki_is_independent_of_builtins_but_respects_operation_policy(denied):
    session = SimpleNamespace(id="wiki-test", user_id=None, agent_id=None)
    task_id = tasks.open(session, "read", request_id="wiki-test-request")
    try:
        config = RunConfig(session_id=session.id, mcp_servers=[], wiki_mode="read", wiki_task_id=task_id,
                           tool_deny=[f"mcp__wiki__{denied}"] if denied else [])
        ctx = assembly.assemble_turn(get_harness("claude-code").profile, config, "hi", ".")
        mounts, instructions = render("claude-code", ctx)
        assert mounts == ["wiki"]
        assert ("load_guide" in instructions) == (denied not in {"load_guide", "*"})
        if denied:
            assert denied not in instructions
        else:
            assert "read_many" in instructions and "仅查询" in instructions
    finally:
        tasks.close(task_id)


@pytest.mark.parametrize("denied", [{"retry_job"}, {"maintain", "maintain_batch", "retry_job"},
                                    {"maintain", "maintain_batch", "retry_job", "cancel_job"}])
def test_wiki_submitter_guides_only_permitted_actions(denied):
    actions = {"maintain", "maintain_batch", "retry_job", "cancel_job"}
    session = SimpleNamespace(id="wiki-test", user_id=None, agent_id=None)
    task_id = tasks.open(session, "auto", request_id="wiki-test-request")
    try:
        config = RunConfig(session_id=session.id, mcp_servers=[], wiki_mode="auto", wiki_task_id=task_id,
                           tool_deny=[f"mcp__wiki__{name}" for name in denied])
        ctx = assembly.assemble_turn(get_harness("claude-code").profile, config, "hi", ".")
        _, prompt = render("claude-code", ctx)
        assert "load_guide" in prompt and "重试" not in prompt
        assert ("仅查询" in prompt) == (actions == denied)
        assert actions.intersection(re.findall(r"\w+", prompt)) == actions - denied
    finally:
        tasks.close(task_id)


async def test_claude_equivalent_saved_denials_give_same_draft_only_guidance(claude_runtime, tmp_path):
    manager, db, session, _, _ = claude_runtime
    await install_mail(db, session, "123456-test")
    prompts = []
    for index, deny in enumerate(("Write\nmcp__ask__user", "Write,mcp__ask__user"), 1):
        await db.update_agent(session.agent_id, mcp_servers=["ask"], tool_deny=deny)
        ticket = await manager.start_message(session.id, "Prepare a reply")
        assert (await asyncio.wait_for(ticket.wait(), 5)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
        argv = (await inputs(tmp_path, index))[-1]["argv"]
        assert argv[argv.index("--disallowedTools") + 1] == "AskUserQuestion,Write,mcp__ask__user"
        prompt = argv[argv.index("--append-system-prompt") + 1]
        assert "mcp__ask__user" not in prompt and "Do not send" in prompt
        assert set(re.findall(r"mcp__gmail_123456__(\w+)", prompt)) == {"create_draft"}
        prompts.append(prompt)
    assert prompts[0] == prompts[1]


async def test_claude_rechecks_policy_and_revokes_previous_route(claude_runtime, tmp_path):
    manager, db, session, _, _ = claude_runtime
    previous = scope = None
    for index, (keys, deny) in enumerate([
        (list(BUILTINS), ""), (["ask_agent"], ""), ([], ""), (["ask"], "mcp__ask__user"), (["ask"], ""),
    ], 1):
        if index == 4:
            await install_mail(db, session, "123456-test")
        await db.update_agent(session.agent_id, mcp_servers=keys, tool_deny=deny)
        ticket = await manager.start_message(session.id, f"Turn {index}")
        assert (await asyncio.wait_for(ticket.wait(), 5)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
        frame = (await inputs(tmp_path, index))[-1]
        argv = frame["argv"]
        mounts = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]
        prompt = argv[argv.index("--append-system-prompt") + 1]
        assert list(mounts) == (keys if index < 4 else [*keys, "gmail_123456"])
        assert ("send_draft" in prompt) == (index == 5)
        assert ("mcp__ask__user" in prompt) == ("ask" in keys and not deny)
        assert ("mcp__ask_agent__ask" in prompt) == ("ask_agent" in keys)
        if previous and scope:
            assert previous["pid"] != frame["pid"]
            assert not await permits_session_tool(scope, "ask", "user")
        else:
            scope = verify(mounts["ask"]["headers"]["Authorization"].removeprefix("Bearer "))
            assert scope is not None
        previous = frame


async def test_codex_refreshes_controller_before_business_input(native_runtime, tmp_path):
    manager, db, session, _, starts, events = native_runtime
    for index, keys in enumerate([list(BUILTINS), ["ask_agent"], [], ["ask"], ["ask"]]):
        if index == 3:
            await install_mail(db, session, "123456-first")
        offset = len(wire_frames(tmp_path))
        await db.update_agent(session.agent_id, mcp_servers=keys)
        ticket = await manager.start_message(session.id, f"Turn {index}", source="schedule" if index == 4 else "human")
        assert (await asyncio.wait_for(ticket.wait(), 5)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
        frames = wire_frames(tmp_path)[offset:]
        business = next(i for i, frame in enumerate(frames) if frame.get("method") == "turn/start")
        if index:
            assert any(f.get("method") == "thread/resume" for f in frames[:business])
            prompt, = [part["text"] for frame in frames[:business] if frame.get("method") == "thread/inject_items"
                       for item in frame["params"]["items"] for part in item["content"]
                       if part["text"].startswith("<octopus_controller")]
        else:
            prompt = next(f["params"]["developerInstructions"] for f in frames if f.get("method") == "thread/start")
        assert [entry.key for entry in starts[-1].mcp_servers] == (keys if index < 3 else [*keys, "gmail_123456"])
        assert ("send_draft" in prompt) == (index == 3)
        assert ("mcp__ask__user" in prompt) == ("ask" in keys and index != 4)
        assert ("mcp__ask_agent__ask" in prompt) == ("ask_agent" in keys)
    await install_mail(db, session, "123456-second")
    ticket = await manager.start_message(session.id, "Conflict")
    assert (await asyncio.wait_for(ticket.wait(), 5)).outcome.status == "failed"
    assert len(starts) == 5 and "gmail_123456" in str(events)


async def test_agy_refreshes_routes_and_native_tool_names(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "trace-tool-guidance").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        agent = await db.get_agent(agent_id)
        session = SimpleNamespace(user_id=agent["user_id"], agent_id=agent_id)
        for index, keys in enumerate([list(BUILTINS), ["ask_agent"], [], [], ["ask"]]):
            if index == 3:
                await install_mail(db, session, "123456-first")
            await db.update_agent(agent_id, mcp_servers=keys)
            offset = len(_wire(work))
            events = await _turn(address, sid, f"selection-{index}", "Hello")
            assert events[-1]["content"]["status"] == "success"
            frames = _wire(work)[offset:]
            opening, = [f for f in frames if "prompt" in f]
            launch, = [f for f in frames if "guidance" in f and f["pid"] == opening["pid"]]
            assert launch["names"] == (keys if index < 3 else [*keys, "gmail_123456"])
            assert ("mcp_gmail_123456_send_draft" in launch["guidance"]) == (index == 4)
            assert ("mcp_ask_user" in launch["guidance"]) == ("ask" in keys)
            assert ("mcp_ask_agent_ask" in launch["guidance"]) == ("ask_agent" in keys)
        await install_mail(db, session, "123456-second")
        offset = len(_wire(work))
        events = await _turn(address, sid, "conflict", "Hello")
        assert events[-1]["content"]["status"] == "failed" and "gmail_123456" in str(events)
        assert not _wire(work)[offset:]
