"""Protocol operations use the same owned process without shared wire assumptions."""

import ast
import asyncio
import inspect
import json
import sys
from dataclasses import replace
from importlib.util import resolve_name
from pathlib import Path

import pytest

from server.harness import Harness
from server.harness.codex import CODEX, CODEX_WEB_LEAF, CodexExecDriver
from server.harness.codex_history_driver import HistoryDriver
from server.harness.driver import RunDriver, SteerNotAccepted
from server.harness.driver_host import DriverHost
from server.harness.profile import RuntimeProfile
from server.harness.registry import all_harnesses
from server.harness.run import HarnessRun
from server.submission_models import CodexNativeInputEvidence
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.session_runtime import wait_dispatch_idle


def _assert_driver_ports(driver):
    for name, contract in inspect.getmembers(RunDriver, inspect.isfunction):
        for position, parameter in enumerate(inspect.signature(contract).parameters.values()):
            if parameter.annotation not in ("DriverHost", DriverHost):
                continue
            actual = tuple(inspect.signature(getattr(driver, name)).parameters.values())
            assert position < len(actual) and actual[position].annotation in ("DriverHost", DriverHost), (
                f"{driver.__name__}.{name}: the Host port must be DriverHost"
            )


def _assert_driver_dependencies(source, module_name):
    tree = ast.parse(source)
    forbidden = ("server.db", "server.database", "server.sessions", "server.session_manager", "server.harness.run",
                 "server.harness.HarnessRun")
    allowed = ({"server.harness.run._which_with_fallback", "server.harness.run.augmented_path"}
               if module_name == "server.harness.codex" else set())
    package = module_name.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            parent = resolve_name(module, package)
            imports = [f"{parent}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in imports:
            assert name in allowed or not any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden), name

    def is_host(annotation):
        return annotation is not None and any(
            isinstance(part, ast.Name) and part.id == "DriverHost"
            or isinstance(part, ast.Attribute) and part.attr == "DriverHost"
            for part in ast.walk(annotation)
        )

    scopes = [tree, *(node for node in tree.body if isinstance(node, ast.ClassDef))]
    for scope in scopes:
        hosts = ({ast.unparse(node.target) for node in ast.walk(scope)
                  if isinstance(node, ast.AnnAssign) and is_host(node.annotation)}
                 if isinstance(scope, ast.ClassDef) else set())
        for method in (node for node in scope.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            ports = hosts | {node.arg for node in ast.walk(method) if isinstance(node, ast.arg) and is_host(node.annotation)}
            for node in ast.walk(method):
                if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
                    assert ast.unparse(node.value) not in ports, ast.unparse(node)


def test_driver_write_interface_requires_a_scoped_host():
    profiles = [harness.profile for harness in all_harnesses()] + [CODEX_WEB_LEAF]
    drivers = {type(profile.new_driver(profile)) for profile in profiles}
    drivers.add(HistoryDriver)  # History builds its driver for each short RPC operation.
    for driver in drivers:
        _assert_driver_ports(driver)
    modules = {inspect.getmodule(base) for driver in drivers for base in driver.__mro__ if issubclass(base, RunDriver)}
    for module in modules:
        _assert_driver_dependencies(inspect.getsource(module), module.__name__)
    assert not hasattr(HarnessRun, "write_input")
    assert not hasattr(HarnessRun, "write_authorized_control")
    assert "new_event_parser" not in RuntimeProfile.__dataclass_fields__


def _assert_shared_execution_does_not_interpret_wire(source, path):
    wire_fields = {"receiver_thread_ids", "agents_states", "session/prompt", "turn/steer", "sessionUpdate",
                   "threadId", "turnId", "native_child_turn_id", "x-codex-turn-metadata", "callId"}
    wire_sql_paths = {"$.thread_id", "$.stop_reason"}
    backends = {"codex", "claude-code", "antigravity-cli", "antigravity-acp"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value not in wire_fields, f"{path}:{node.lineno}: {node.value}"
            assert not any(field in node.value for field in wire_sql_paths), f"{path}:{node.lineno}"
        if isinstance(node, ast.Compare):
            operands = {operand.value for operand in ast.walk(node)
                        if isinstance(operand, ast.Constant) and isinstance(operand.value, str)}
            assert not operands & backends, f"{path}:{node.lineno}"


def test_shared_execution_does_not_interpret_native_wire_fields():
    server = Path(__file__).resolve().parents[1] / "server"
    paths = ("harness/driver.py", "harness/run.py", "harness/tool_identity.py", "sessions/owner_runtime.py",
             "sessions/turns.py", "sessions/questions.py", "sessions/owner_questions.py",
             "sessions/mcp_questions.py", "db/sessions.py")
    for path in paths:
        _assert_shared_execution_does_not_interpret_wire((server / path).read_text(), path)


def test_dependency_guard_rejects_an_inherited_wider_host_port():
    class UnsafeInheritedDriver(CodexExecDriver):
        async def start_input(self, host: HarnessRun, context):
            pass

    class ConcreteExec(UnsafeInheritedDriver):
        pass

    with pytest.raises(AssertionError, match="ConcreteExec.start_input"):
        _assert_driver_ports(ConcreteExec)


@pytest.mark.parametrize("source", [
    "import server.harness.run as host",
    "from . import run as host",
    "from server.harness import HarnessRun",
    "from .. import sessions as owners",
    "class Driver:\n    def __init__(self):\n        self._compact_host: DriverHost | None = None\n"
    "    def close(self):\n        self._compact_host._connection.close()\n",
    "async def initialize_connection(io: DriverHost):\n    return io._connection\n",
])
def test_dependency_guard_rejects_concrete_host_access(source):
    with pytest.raises(AssertionError):
        _assert_driver_dependencies(source, "server.harness.codex")


@pytest.mark.parametrize("field", ["x-codex-turn-metadata", "threadId", "callId"])
def test_wire_guard_rejects_native_mcp_question_metadata(field):
    with pytest.raises(AssertionError, match=field):
        _assert_shared_execution_does_not_interpret_wire(f"metadata.get({field!r})", "sessions/mcp_questions.py")


def test_wire_guard_rejects_native_resume_json_paths_in_shared_sql():
    with pytest.raises(AssertionError, match="db/sessions.py"):
        _assert_shared_execution_does_not_interpret_wire('sql = "json_extract(n.value,\'$.stop_reason\')"', "db/sessions.py")


async def test_driver_prepares_then_sends_its_own_input_protocol(tmp_path):
    class LineDriver(CodexExecDriver):
        input_in_argv = False

        async def start_input(self, io: DriverHost, context):
            assert io.input_may_have_run is False
            await io.write_business_input(io.capture_business_input(), (context.prompt + "\n").encode())

    script = (
        "import json,sys\n"
        "text=sys.stdin.readline().rstrip('\\n')\n"
        "print(json.dumps({'type':'item.completed','item':"
        "{'type':'agent_message','text':text}}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
    )
    profile = replace(
        CODEX, new_driver=LineDriver, activity_observer=None,
        build_turn_argv=lambda context: ([sys.executable, "-c", script], {"cwd": context.working_dir}),
    )
    run = Harness(profile).create_run()
    try:
        await run.start("protocol-owned input", str(tmp_path))
        async with asyncio.timeout(3):
            events = [event async for event in run.stream()]
        assert [event.content for event in events if event.type == "text"] == ["protocol-owned input"]
        assert run.input_may_have_run is True
        assert events[-1].type == "result"
    finally:
        await run.stop()
    assert run.retirement_state == "proven"


async def test_held_connection_rejects_old_input_without_touching_the_next_recorder(claude_runtime, tmp_path, monkeypatch):
    manager, _, session, starts, _ = claude_runtime
    next_write, release = asyncio.Event(), asyncio.Event()
    scopes = []
    write = HarnessRun.write_business_input

    async def hold_next(run, scope, data, **kwargs):
        scopes.append(scope)
        if len(scopes) == 2:
            next_write.set()
            await release.wait()
        await write(run, scope, data, **kwargs)

    monkeypatch.setattr(HarnessRun, "write_business_input", hold_next)
    first = await manager.start_message(session.id, "First input on the held connection")
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    run = session._run.backend
    assert run is not None
    old_records, next_history = [], []

    async def record_original(evidence):
        old_records.append(evidence)

    async def record_next_history(identity, may_have_run):
        next_history.append((identity, may_have_run))

    run.bind_input_recorder(record_original)
    original_record = run.capture_input_recorder()
    second = await manager.start_message(session.id, "Second input on the held connection")
    try:
        await asyncio.wait_for(next_write.wait(), 3)
        old, current = scopes
        assert old.connection is current.connection and old.identity != current.identity
        run.bind_input_history_recorder(record_next_history)
        with pytest.raises(SteerNotAccepted):
            await write(run, old, b"old input must not reach the pipe\n")
        assert not next_history and not run.input_may_have_run
        observed = CodexNativeInputEvidence(input_id=first.request_id, attempt_id=old.identity[1],
                                            connection_generation="observed-original")
        await original_record(observed)
        assert old_records == [observed]
    finally:
        release.set()
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    records = await inputs(tmp_path, 2)
    assert len(starts) == 1 and records[0]["pid"] == records[1]["pid"]
    assert [record["input"]["message"]["content"] for record in records] == [
        "First input on the held connection", "Second input on the held connection",
    ]
    assert next_history == [(None, True)]


async def test_direct_held_driver_reports_bound_observations_to_its_idle_reader(claude_runtime, tmp_path):
    from server.harness import get_harness

    run = get_harness("claude-code").create_run()
    idle = []
    done = asyncio.Event()

    async def receive(event):
        idle.append(event)
        if event.type == "result":
            done.set()

    run.set_idle_handler(receive)
    try:
        await run.start("Open original input", str(tmp_path))
        async with asyncio.timeout(3):
            assert [event.type async for event in run.stream()][-1] == "result"
        original = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        inject(tmp_path, {"type": "assistant", "session_id": SID, "user_message_uuid": original,
                         "message": {"content": [{"type": "text", "text": "Original held text"}]}},
            {"type": "result", "session_id": SID, "origin": {"kind": "task-notification"}})
        await asyncio.wait_for(done.wait(), 3)
        assert [(event.type, event.content) for event in idle] == [("text", "Original held text"), ("result", None)]
    finally:
        await run.stop()
    assert run.retirement_state == "proven"


async def test_retirement_keeps_the_original_terminal_reply_after_business_write(tmp_path, monkeypatch):
    class LineDriver(CodexExecDriver):
        input_in_argv = False
        multiplexed = True

        async def start_input(self, io: DriverHost, context):
            pass

        async def interrupt(self, io: DriverHost):
            connection = io.connection
            if connection is not None:
                await io.write_retirement_control(connection, b"retirement control\n")

    frames = tmp_path / "frames.jsonl"
    script = (
        "import json,sys\n"
        "with open(sys.argv[1], 'w') as record:\n"
        " for line in sys.stdin:\n"
        "  record.write(json.dumps(line.strip()) + '\\n')\n"
        "  record.flush()\n"
    )
    profile = replace(CODEX, new_driver=LineDriver, activity_observer=None,
        build_turn_argv=lambda context: ([sys.executable, "-u", "-c", script, str(frames)], {"cwd": context.working_dir}))
    run = Harness(profile).create_run()
    draining, release = asyncio.Event(), asyncio.Event()
    drain = asyncio.StreamWriter.drain
    entered = False

    async def hold_first_drain(writer):
        nonlocal entered
        if not entered:
            entered = True
            draining.set()
            await release.wait()
        await drain(writer)

    monkeypatch.setattr(asyncio.StreamWriter, "drain", hold_first_drain)
    writer = None
    try:
        await run.start("prompt", str(tmp_path))
        scope = run.capture_business_input()
        writer = asyncio.create_task(run.write_business_input(scope, b"possibly written input\n"))
        await asyncio.wait_for(draining.wait(), 3)
        active = run.register_native_request(scope.connection, 1)
        terminal = run.register_native_request(scope.connection, 2)
        assert active is not None and terminal is not None
        assert run.queue_native_reply(active, b"ordinary reply\n", terminal=False)
        assert run.queue_native_reply(terminal, b"terminal reply\n", terminal=True)
        assert run.register_native_request(scope.connection, 2) is None
        assert not run.queue_native_reply(terminal, b"duplicate reply\n", terminal=True)
        run.retire("user_stop")
        assert run.admission_closed_at is not None and run.input_may_have_run
        writer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writer
        with pytest.raises(SteerNotAccepted):
            await run.write_business_input(scope, b"unwritten input\n")
        await asyncio.wait_for(run.wait_retirement(), 3)
        assert not active.may_have_written and terminal.may_have_written
        assert not run.queue_native_reply(active, b"expired reply\n", terminal=True)
        assert run.register_native_request(scope.connection, 3) is None
        assert [json.loads(line) for line in frames.read_text().splitlines()] == [
            "possibly written input", "terminal reply", "retirement control",
        ]
    finally:
        release.set()
        if writer is not None:
            await asyncio.gather(writer, return_exceptions=True)
        await run.stop()
