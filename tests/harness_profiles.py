"""Scoped session CLI stand-ins retain the pure native configuration renderer."""

import asyncio
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from server.harness.claude_code import ClaudeDriver
from server.harness.profile import OneshotAdapter, RuntimeProfile, TurnContext
from server.process_groups import group_exists
from server.submission_models import NativeInputEvidence
from tests.codex_jsonl import CODEX_JSONL, CodexEventParser, JsonlDriver


class JsonlProcessDriver(ClaudeDriver):
    """Borrow JSONL input/parsing without claiming native history observations."""

    retains_retirement_output = False


class PrivateModel:
    """A Python peer whose script writes only to the test's private paths."""

    def __init__(self, script: Path, monkeypatch, consumers, *, workspace: Path | None = None):
        from server import fork_helpers
        from server.harness import run

        self.script = str(script)
        work = self.workspace = (workspace or script.parent).resolve(strict=True)
        self.processes: list[asyncio.subprocess.Process] = []
        self._launches: Counter[tuple[str, ...]] = Counter()
        self._consumers = consumers
        self._pending: dict[int, tuple[dict[str, str], tuple[str, ...]]] = {}
        prepare = run.prepare_spawn
        spawn = asyncio.create_subprocess_exec

        def prepare_launch(argv, options, **kwargs):
            argv, options = prepare(argv, options, **kwargs)
            declared = options.get("_private_peer")
            if declared and declared[0] is self:
                del options["_private_peer"]
                if tuple(argv) == declared[1]:
                    self.prepare(argv, options)
            return argv, options

        async def observe(*args, **kwargs):
            # Harness forwards the fresh environment from prepare_spawn through
            # final authorization. Equal values from a different call do not
            # identify that launch. Keep the object alive until consumption.
            pending = self._pending.pop(id(kwargs.get("env")), None)
            private = (pending is not None and args == pending[1] and kwargs.get("start_new_session") is True
                       and Path(kwargs.get("cwd") or ".").resolve(strict=True) == work)
            process = await spawn(*args, **kwargs)
            if pending is not None:
                self.processes.append(process)
                if private:
                    self._launches[args] += 1
            return process

        # Only the fixture's fresh non-repository directory skips Git.
        lookup = fork_helpers._git_toplevel

        async def toplevel(directory, git):
            if Path(directory) == work and not (work / ".git").exists():
                return None
            return await lookup(directory, git)

        monkeypatch.setattr(fork_helpers, "_git_toplevel", toplevel)
        monkeypatch.setattr(run, "prepare_spawn", prepare_launch)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)

    def render(self, *args: str, cwd: str):
        command = [sys.executable, "-u", self.script, *args]
        return command, {"cwd": cwd, "_private_peer": (self, tuple(command))}

    def track_driver(self, monkeypatch, driver_type, *, expected: tuple[str, ...] | None = None):
        build = driver_type.build_argv

        def render(driver, context):
            # Validation may discard this render. Only prepare_spawn consumes
            # the declaration and allocates per-invocation evidence.
            command, options = build(driver, context)
            return command, {**options, "_private_peer": (self, expected or tuple(command))}

        monkeypatch.setattr(driver_type, "build_argv", render)

    def prepare(self, command, options):
        env = options["env"]
        self._pending[id(env)] = env, tuple(command)

    def confirmed(self) -> bool:
        return not self._pending and len(self.processes) == self._launches.total()

    async def retire(self) -> None:
        forced = False
        for process in self.processes:
            if process.returncode is None:
                forced = True
                process.kill()
            await asyncio.wait_for(process.wait(), 3)
            assert not Path(f"/proc/{process.pid}").exists()
            assert not group_exists(process.pid)
        # Publish only after every observed process and its group have exited.
        if not forced and self.confirmed():
            for command, count in self._launches.items():
                self._consumers[str(self.workspace), *command] = count


def oneshot_with_builder(profile: RuntimeProfile, build: Callable) -> OneshotAdapter:
    assert profile.oneshot is not None
    return OneshotAdapter.strict(build, profile.oneshot.parse_stdout)


def process_profile(profile: RuntimeProfile, **changes: Any) -> RuntimeProfile:
    """A declared synthetic process boundary for shared Owner assertions.

    These Python peers do not implement native RPC or provider input proofs.
    Real App Server wire, uncertainty and retirement use its controlled peer.
    """
    selected: dict[str, Any] = {
        "select_transport": None, "native_input_transport": None,
        "resume_input_proof": None, "requires_native_answer_source": False,
    }
    if profile.backend == "codex":
        selected.update(new_driver=JsonlDriver, can_steer=False, can_continue=True, discover_model_settings=None,
            inline_large_inputs=False, fork_copy=None,
            auth_error_patterns=CODEX_JSONL.auth_error_patterns,
            transient_error_patterns=CODEX_JSONL.transient_error_patterns,
            transient_error_codes=CODEX_JSONL.transient_error_codes,
            stale_session_patterns=CODEX_JSONL.stale_session_patterns)
    selected.update(changes)
    if selected.get("new_driver", profile.new_driver) is ClaudeDriver:
        selected["new_driver"] = (
            (lambda runtime: JsonlProcessDriver(runtime, CodexEventParser()))
            if profile.backend == "codex" else JsonlProcessDriver
        )
    return replace(profile, **selected)


def native_submission(run, request_id: str, attempt_id: str) -> list[NativeInputEvidence]:
    """Original in-memory submission recorder for direct Harness seam checks."""
    evidence: list[NativeInputEvidence] = []

    async def record(value: NativeInputEvidence) -> None:
        evidence.append(value)

    run.bind_tool_context(request_id, attempt_id)
    run.bind_input_recorder(record)
    return evidence


def session_turn_argv(
    profile: RuntimeProfile,
    render: Callable[[TurnContext], tuple[list[str], dict[str, Any]]],
) -> Callable[[TurnContext], tuple[list[str], dict[str, Any]]]:
    def build(context: TurnContext) -> tuple[list[str], dict[str, Any]]:
        # These session fixtures execute with HTTP MCP bearers. A static save
        # has none; its native render must not publish an execution to waiters.
        if not any(entry.credential for entry in context.mcp_servers):
            return profile.build_turn_argv(context)
        return render(context)

    return build
