"""Keep the backend hook alive long enough to retire pytest when Git exits."""

import os
from pathlib import Path


def git_caller() -> int | None:
    """Observe an invoking Git even when Lefthook puts its job in another group."""
    pid = os.getppid()
    while pid > 1:
        try:
            status = Path(f"/proc/{pid}/stat").read_text()
            if status.split("(", 1)[1].rsplit(")", 1)[0] == "git":
                return os.pidfd_open(pid)
            pid = int(status.rsplit(")", 1)[1].split()[1])
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            break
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
