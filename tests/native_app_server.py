"""Controlled native stdio runtime and frames; no test-case module dependencies."""

import asyncio
import json
import os
import sys
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

import pytest

from server.database import Database
from server.harness import codex_app_server, get_harness
from server.harness.profile import TurnContext
from server.sessions import Session, SessionManager
from server.sessions.client_submissions import submit_client_message
from tests._fixtures.jsonl_frames import read_frames
from tests.accounts import create_account
from tests.harness_profiles import PrivateModel

PEER = Path(__file__).parent / "_fixtures" / "fake_app_server.py"
ROOT = "exact-native-thread"


def fail_deep_history_decode(monkeypatch):
    """Exercise decoder stack exhaustion independently of the reader thread's stack size."""
    loads = json.loads

    def decode(value, *args, **kwargs):
        if isinstance(value, bytes) and value.strip() == b'["deep-history"]':
            raise RecursionError("history nesting exceeds decoder limit")
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", decode)


class NativeRuntime(NamedTuple):
    manager: SessionManager
    database: Database
    session: Session
    mode: list[str]
    starts: list[TurnContext]
    events: list[dict]


@pytest.fixture
def codex_catalog_peer(tmp_path, monkeypatch, _hermetic_execution_boundary):
    from server.codex_login import codex_home_for
    from server.config import settings

    peer = tmp_path / "catalog-peer"
    peer.write_text(f"#!{sys.executable}\n" + """
import json, os, sys, time
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
assert sys.argv[1] == "app-server"
for line in sys.stdin:
    frame = json.loads(line)
    method = frame["method"]
    with (home / "requests").open("a") as output:
        print(method, file=output)
    if method == "initialized":
        continue
    if method == "initialize":
        if (home / "noisy-catalog").exists():
            (home / "pid").write_text(str(os.getpid()))
            for _ in range(256):
                sys.stderr.buffer.write(b"x" * 65536)
            sys.stderr.flush()
            (home / "diagnostics-finished").touch()
        result = {"userAgent":"codex-cli/test"}
    else:
        assert method == "model/list" and frame["params"]["includeHidden"]
        if (home / "refresh").exists():
            (home / "refresh").replace(home / "auth.json")
        if (home / "hold").exists():
            (home / "pid").write_text(str(os.getpid()))
            while (home / "hold").exists():
                time.sleep(.01)
            (home / "models_cache.json").write_text(json.dumps({"models": [
                {"slug": "selected", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]}
            ]}))
        cursor = frame["params"].get("cursor")
        assert cursor in (None, "more")
        name = "private" if cursor is None else "selected"
        if os.environ.get("CODEX_ACCESS_TOKEN") == "ambient-test-login":
            name = "host"
        result = {"nextCursor": "more" if cursor is None else None, "data": [{
            "id": name, "model": name, "displayName": name.title(), "description": "DO_NOT_EXPOSE",
            "hidden": cursor is None, "isDefault": cursor is not None,
            "supportedReasoningEfforts": [{"reasoningEffort":"low", "description":"Low"}],
            "defaultReasoningEffort": "low", "serviceTiers": [{"id":"priority","name":"Fast"}],
        }]}
        if (home / "cycle").exists():
            result["nextCursor"] = "more"
    print(json.dumps({"id": frame["id"], "result": result}), flush=True)
""")
    peer.chmod(0o700)
    _hermetic_execution_boundary.allow_fake_executable(peer)
    monkeypatch.setattr(settings, "codex_app_server_binary", str(peer))

    async def sign_in(db, owner, credential_id):
        await db.save_credential(credential_id, "codex", "Test sign-in", "oauth", "", "2026-01-01", user_id=owner)
        home = Path(codex_home_for(credential_id))
        home.mkdir(parents=True)
        (home / "auth.json").write_text("{}")
        return home

    return sign_in


class NativePeer(PrivateModel):
    # Only these message/compact modes have bounded outputs and no child.
    modes = {
        "normal", "control_output", "compact_ack_first", "compact_ack_last",
        "control_interrupt_rejected", "control_interrupt_unacknowledged",
    }

    def __init__(self, root, monkeypatch, request):
        super().__init__(PEER, monkeypatch, workspace=root)
        self.receipts: dict[int, list[str]] = {}
        self.descriptors = ExitStack()
        request.addfinalizer(self.descriptors.close)

    def prepare(self, command, options):
        # Bind only the final AppServerDriver render. Static renders, history
        # operations and peers redirected to another root receive no descriptor.
        if (not command or command[-1] not in self.modes
                or command != [sys.executable, "-u", str(PEER), str(self.workspace), command[-1]]
                or "pass_fds" in options):
            return
        fd = os.memfd_create("native-peer")
        self.descriptors.callback(os.close, fd)
        self.receipts[fd] = command.copy()
        options["pass_fds"] = (fd,)
        options["env"] = {**options["env"], "OCTOPUS_PEER_RECEIPT": str(fd), "PYTHONDONTWRITEBYTECODE": "1"}
        super().prepare(command, options)

    def confirmed(self) -> bool:
        if not super().confirmed() or any(p.returncode != 0 for p in self.processes):
            return False
        remaining = {p.pid for p in self.processes}
        for fd, command in self.receipts.items():
            try:
                pid, actual = json.loads(os.pread(fd, 8192, 0))
                if actual != command or pid not in remaining:
                    return False
                remaining.remove(pid)
            except (OSError, ValueError, TypeError):
                return False
        return not remaining


@pytest.fixture
async def native_runtime(tmp_path, monkeypatch, request):
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 0.5)
    mode, starts, events = ["normal"], [], []

    def argv(context):
        return [sys.executable, "-u", str(PEER), str(tmp_path), mode[0]], {
            "cwd": context.working_dir, "env": {**os.environ, "CODEX_HOME": str(tmp_path / "codex-home")},
        }

    peer = NativePeer(tmp_path, monkeypatch, request)
    bind = codex_app_server.AppServerDriver.bind_launch

    def capture_launch(driver, context, env):
        starts.append(context)
        return bind(driver, context, env)

    monkeypatch.setattr(codex_app_server, "build_argv", argv)
    peer.track_driver(monkeypatch, codex_app_server.AppServerDriver)
    monkeypatch.setattr(codex_app_server.AppServerDriver, "bind_launch", capture_launch)
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", replace(codex_app_server.profile(),
        build_turn_argv=lambda context: codex_app_server.build_argv(context)))
    database = Database(str(tmp_path / "product.db"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    await database.update_agent(agent["id"], backend="codex")
    session = await manager.create_session(agent["id"], "Native input", str(tmp_path), backend="codex")

    async def observe(event):
        events.append(event)

    manager.on_broadcast("native-input-tests", observe)
    try:
        yield NativeRuntime(manager, database, session, mode, starts, events)
    finally:
        owner = manager._session_owners.get(id(session))
        if owner is None or not owner.failed:
            await manager.interrupt(session.id)
            await manager.await_session_execution(session.id, timeout=5)
        # Failed owners reject new commands; close joins their original
        # registered resource cleanup instead of submitting another interrupt.
        await manager.close_session_owners()
        await database.close()
        await peer.retire()


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


def wire_frames(root, *, finished=False):
    return read_frames(root / "native-frames.jsonl", finished=finished)


def inject(root, *frames):
    with (root / "native-injections.jsonl").open("a") as handle:
        for frame in frames:
            handle.write(json.dumps(frame) + "\n")


def terminal(status="completed"):
    return {"method": "turn/completed", "params": {"threadId": "exact-native-thread",
        "turn": {"id": "turn-1", "status": status}}}


def question_request(identifier):
    return {"id": identifier, "method": "item/tool/requestUserInput", "params": {
        "threadId": "exact-native-thread", "turnId": "turn-1", "itemId": f"ask-{identifier}", "isBlocking": True,
        "questions": [{"id": "q", "header": "Choice", "question": "Choose"}]}}


def item(thread, turn, identifier, text):
    return {"method": "item/completed", "params": {"threadId": thread, "turnId": turn,
        "item": {"id": identifier, "type": "agentMessage", "text": text, "phase": "final_answer"}}}


def child_start(thread="child", turn="child-turn"):
    return {"method": "turn/started", "params": {"threadId": thread,
        "turn": {"id": turn, "rootTurnId": "turn-1", "status": "inProgress"}}}


def child_end(thread="child", turn="child-turn"):
    return {"method": "turn/completed", "params": {"threadId": thread,
        "turn": {"id": turn, "rootTurnId": "turn-1", "status": "completed"}}}


async def start_output(runtime):
    manager, _, session, mode, _, _ = runtime
    mode[0] = "control_output"
    receipt = await submit_client_message(manager, session.id, "Native output", [], "output", wiki_mode=None)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    return receipt


async def arm_idle_timeout(runtime, seconds):
    """Start the short activity window after root preparation and admission."""
    manager, _, session, *_ = runtime
    owner = manager._session_owners[id(session)]
    await until(lambda: owner.runtime.current is not None and owner.runtime.current.start_ended)
    attempt = owner.runtime.current.attempt
    assert attempt.backend.active_turn is not None
    clock = attempt.clock
    clock.policy = replace(clock.policy, hard=seconds, soft=None)
    clock.baseline = time.monotonic()
    owner.wake()


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not await predicate():
            await asyncio.sleep(.005)


async def active_root(runtime, tmp_path):
    manager, database, session, mode, starts, events = runtime
    if mode[0] == "normal":
        mode[0] = "steer_wait"
    first = await submit_client_message(manager, session.id, "Wait for the helper", [], "root", wiki_mode=None)

    async def waiting():
        return any(event.get("type") == "tool_use" for event in events)

    await wait_until(waiting)
    return first
