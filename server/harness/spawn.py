"""CLI lookup and launch preparation for Harness runs and short commands."""

import glob
import os
import shutil
from typing import Any

from ..process_groups import child_environment
from .launch_limits import validate_launch


def fallback_path_dirs() -> list[str]:
    """Per-user install dirs a systemd-style service PATH typically strips:
    ~/.local/bin, npm-global, Homebrew, and every nvm node version's bin."""
    home = os.path.expanduser("~")
    extras = [
        os.path.join(home, ".local/bin"),
        os.path.join(home, ".npm-global/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
    ]
    extras += sorted(glob.glob(os.path.join(home, ".nvm/versions/node/*/bin")))
    return extras


def which_with_fallback(binary: str) -> str | None:
    """shutil.which, then retry against PATH + common per-user install dirs.

    systemd's default PATH excludes ~/.local/bin and node/npm global bins,
    so a CLI installed for the invoking user is invisible to the service
    unless we add those dirs ourselves."""
    found = shutil.which(binary)
    if found is None:
        extra_path = os.pathsep.join(fallback_path_dirs())
        full_path = os.pathsep.join(p for p in (os.environ.get("PATH", ""), extra_path) if p)
        found = shutil.which(binary, path=full_path)
    # Let the OS resolve symlinks before processing any subsequent "..".
    if found is None or os.path.isabs(found):
        return found
    return os.path.join(os.getcwd(), found)


def augmented_path(base: str | None = None, extra_dir: str | None = None) -> str:
    """A PATH that includes the per-user install dirs (and optionally the
    resolved CLI's own dir) ahead of the base PATH. Critical for node-based
    CLIs: `claude`/`codex` are `#!/usr/bin/env node` scripts, so the child
    must find `node` at exec time; the service PATH usually omits the nvm
    bin where node lives (else: exit 127)."""
    if base is None:
        base = os.environ.get("PATH", "")
    dirs = ([extra_dir] if extra_dir else []) + fallback_path_dirs()
    return os.pathsep.join([d for d in dirs if d] + ([base] if base else []))


def prepare_spawn(
    argv: list[str], kwargs: dict[str, Any], *, create_cwd: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    """Resolve a bare binary name to an absolute path (PATH + per-user
    fallback dirs) and augment the child's PATH so its node shebang resolves.
    Shared by the streaming engine and `Harness.run_oneshot`."""
    if argv and not os.path.isabs(argv[0]):
        resolved = which_with_fallback(argv[0])
        if resolved is None:
            raise FileNotFoundError(
                f"{argv[0]} not found on PATH — install the CLI first"
            )
        argv = [resolved, *argv[1:]]
    # The working directory must exist, or `create_subprocess_exec` raises
    # FileNotFoundError on the *cwd* — a failure that reads like "the CLI is
    # missing" but is not. An account is provisioned with its workspace when it
    # is created (users._insert), so in normal operation it already exists; this
    # is the safety net for every other way it could be absent (a dir removed
    # under a live session, an older account created before provisioning), so a
    # turn never dies on a missing directory. Confinement has already vetted the
    # path by the time it reaches here.
    cwd = kwargs.get("cwd")
    if create_cwd and cwd:
        os.makedirs(cwd, exist_ok=True)
    env = child_environment(kwargs.get("env") or os.environ)
    cli_dir = os.path.dirname(argv[0]) if argv and os.path.isabs(argv[0]) else None
    env["PATH"] = augmented_path(env.get("PATH"), cli_dir)
    validate_launch(argv, env)
    # The session leader's PID identifies the group even after the leader exits.
    return argv, {**kwargs, "env": env, "start_new_session": True}


def require_process_working_directory(process_id: int, path: str, expected: os.stat_result) -> None:
    """Check the native process and the physical request path against one directory object."""
    proc_cwd = f"/proc/{process_id}/cwd"
    if (not os.path.samestat(os.stat(proc_cwd), expected) or os.path.realpath(path, strict=True) != path
            or not os.path.samestat(os.stat(path, follow_symlinks=False), expected)):
        raise OSError("The runtime working directory changed")
