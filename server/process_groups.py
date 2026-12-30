"""Exit evidence for process groups owned by this installation.

The spawning caller captures the group ID (the child PID with
start_new_session=True) and retains ownership until these waits succeed.
Only ESRCH proves absence while members can fork. After SIGKILL, procfs can
also distinguish inert orphan zombies from processes that can still write.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

BACKEND_RETIRE_TIMEOUT = 8.0
PIPE_DRAIN_TIMEOUT = 1.0


async def confirm_group_and_drain(proof: Awaitable[None], drain: Awaitable[None]) -> None:
    """Keep the original group failure when it also prevents pipe EOF.

    Owners supply both the signal policy and the handover from their reader.
    Both stages must succeed for a positive retirement receipt.
    """
    failure = None
    try:
        await proof
    except (Exception, asyncio.CancelledError) as error:
        failure = error
    finally:
        try:
            await drain
        finally:
            if failure is not None:
                raise failure


CLAUDE_TOKENS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
CLAUDE_AUTH = (*CLAUDE_TOKENS, "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "ANTHROPIC_CUSTOM_HEADERS")
CODEX_TOKENS = ("CODEX_ACCESS_TOKEN", "OPENAI_ACCESS_TOKEN", "CODEX_API_KEY", "OPENAI_API_KEY")
AGY_TOKENS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
_MODEL_AUTH = {
    "claude-code": CLAUDE_AUTH,
    "codex": CODEX_TOKENS,
    "antigravity-cli": (*AGY_TOKENS, "GOOGLE_APPLICATION_CREDENTIALS"),
}
_MODEL_KEYS = frozenset(key for keys in _MODEL_AUTH.values() for key in keys)


def stdio_mcp_command(command: str, args: list[str]) -> tuple[str, list[str]]:
    """Native CLIs can merge stdio settings into their own model environment.

    Remove model grants at exec even when the CLI inherits its whole environment.
    Keep the configured connection metadata and the private relay file arguments.
    """
    unset = [arg for key in sorted(_MODEL_KEYS) for arg in ("-u", key)]
    # Settings would otherwise reload the install proof from the host's
    # dotenv path or, when unset, from .env in the session directory.
    return "/usr/bin/env", [*unset, f"OCTOPUS_ENV_FILE={os.devnull}", command, *args]


class ChildEnvironment(dict[str, str]):
    """A filtered base to which the adapter can add invocation-specific grants."""


def child_environment(source: Mapping[str, str], *, backend: str | None = None) -> ChildEnvironment:
    """Remove service secrets and prior call grants before binding a child."""
    allowed = _MODEL_AUTH.get(backend or "", ())

    def inherited(key: str) -> bool:
        name = key.upper()
        return not (
            (name in _MODEL_KEYS and backend != "background" and key not in allowed)
            or name in {"OCTOPUS_MASTER_KEY", "OCTOPUS_AUTH_TOKEN", "OCTOPUS_APP_TOKEN"}
            or name in {"OCTOPUS_API_BASE", "OCTOPUS_SESSION_ID", "OCTOPUS_INSTALLATION_ID"}
            or name.startswith("OCTOPUS_MCP_BEARER_")
            or (name.startswith("OCTOPUS_") and name.endswith("_OAUTH_CLIENT_SECRET"))
        )

    return ChildEnvironment((k, v) for k, v in source.items() if inherited(k))


async def drain_process_pipes(
    proc: asyncio.subprocess.Process, *, exclude: tuple[asyncio.StreamReader | None, ...] = (),
) -> None:
    """Join captured pipes and the original wait after normal readers retire.

    Callers retain process-group ownership and signal policy. Each pipe must
    have no other reader; exclude any pipe still owned by a pending reader.
    Bounded discard tasks run concurrently and finish
    before this function returns or raises.
    """
    async def discard(pipe: asyncio.StreamReader) -> None:
        while await pipe.read(64 * 1024):
            pass

    # A failed wait receipt must not cancel otherwise healthy discarders.
    readers = [discard(pipe) for pipe in (proc.stdout, proc.stderr) if pipe is not None and pipe not in exclude]
    for result in await asyncio.gather(proc.wait(), *readers, return_exceptions=True):
        if isinstance(result, BaseException):
            raise result


def signal_process_group(proc: asyncio.subprocess.Process, sig: int) -> bool:
    """Signal the captured group even after leader exit. Success does not prove exit."""
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return False
    return True


@asynccontextmanager
async def observe_signal_failure(pgid: int) -> AsyncIterator[None]:
    """Still observe exit after a refused signal, without assuming a kill.

    A refusal remains a failed receipt even if the group exits concurrently.
    Keep the observation short to leave time for the owner's pipe cleanup.
    """
    try:
        yield
    except OSError as refused:
        try:
            await wait_group_exit(pgid, timeout=.2)
        finally:
            raise refused


def group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def group_has_live_members_after_kill(pgid: int) -> bool:
    if not group_exists(pgid):
        return False
    proc = Path("/proc")
    if not proc.is_dir():
        return True
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if os.getpgid(int(entry.name)) != pgid:
                continue
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            group, state, threads = int(fields[2]), fields[0], int(fields[17])
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, IndexError, ValueError):
            return True
        if group == pgid and (state not in {"Z", "X"} or threads != 1):
            return True
    return False


async def wait_group_exit(pgid: int, *, timeout: float, after_kill: bool = False) -> None:
    """Raise on unconfirmed retirement; a caller must retain its owner then."""
    exists = group_has_live_members_after_kill if after_kill else group_exists
    async with asyncio.timeout(timeout):
        while await asyncio.to_thread(exists, pgid):
            await asyncio.sleep(0.01)
