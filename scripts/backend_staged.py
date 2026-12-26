"""Keep staged hooks alive long enough to retire checks when Git exits."""

import os
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO


def _watch_git(pid: int, stat: BinaryIO) -> int:
    caller = None
    try:
        caller = os.pidfd_open(pid)
        # The open proc file still refers to the identified Git even if its
        # numeric PID was reused before pidfd_open. Recheck through that file.
        stat.seek(0)
        if not stat.read(1):
            raise ProcessLookupError
        return caller
    except (AttributeError, OSError) as error:
        if caller is not None:
            os.close(caller)
        if isinstance(error, ProcessLookupError):
            raise OSError(f"Git caller {pid} exited before monitoring started") from error
        raise OSError(f"Cannot monitor Git caller {pid}: {error}") from error


def git_caller() -> int | None:
    """Observe an invoking Git even when Lefthook puts its job in another group."""
    pid = os.getppid()
    while pid > 1:
        with ExitStack() as stack:
            try:
                stat = stack.enter_context(Path(f"/proc/{pid}/stat").open("rb"))
                status = stat.read()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                break
            command, fields = status.rsplit(b")", 1)
            if command.split(b"(", 1)[1] == b"git":
                return _watch_git(pid, stat)
            pid = int(fields.split()[1])
    return None


def detach_hook_runner() -> int | None:
    """Keep the runner alive if Lefthook kills its job on Ctrl-C.

    The launcher waits for the normal hook status. If killed, its detached
    child still observes the invoking Git through the already open pidfd.
    """
    pid = os.fork()
    if pid == 0:
        os.setsid()
        return None
    _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 - code
