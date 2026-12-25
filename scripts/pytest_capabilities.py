"""Shared declarations for pytest skips and file-scoped offline capability probes."""

from __future__ import annotations

import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


def pidfd_available() -> bool:
    if not hasattr(os, "pidfd_open"):
        return False
    try:
        descriptor = os.pidfd_open(os.getpid())
    except OSError:
        return False
    os.close(descriptor)
    return True


def high_fd_available() -> bool:
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    return hard == resource.RLIM_INFINITY or hard >= 1026


def command_available(argv: list[str], cwd: str | None = None) -> bool:
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def mount_available() -> bool:
    wrapper = shutil.which("bwrap", path=os.defpath)
    return bool(wrapper and command_available(
        [wrapper, "--ro-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "/bin/true"],
    ))


def tmpfs_available() -> bool:
    from .check_temp import CheckTemp, require_tmpfs_capacity

    mount = Path("/dev/shm")
    # Direct pytest creates a directory on the mount. The focused runner
    # also needs the private per-user base and its lease to work. Only
    # acquisition failures mean unavailable. Both cleanups must succeed.
    try:
        require_tmpfs_capacity(mount)
        directory = tempfile.TemporaryDirectory(dir=mount)
    except (OSError, ValueError):
        return False
    with directory:
        try:
            run = CheckTemp(mount)
        except (OSError, ValueError):
            return False
        run.close(retired=True)
    return True


def reftable_available() -> bool:
    with tempfile.TemporaryDirectory() as root:
        return command_available(["git", "init", "-q", "--ref-format=reftable"], cwd=root)


def denies(mode: int, access: int) -> bool:
    with tempfile.TemporaryDirectory() as root:
        os.chmod(root, mode)
        try:
            return not os.access(root, access)
        finally:
            os.chmod(root, 0o700)


@dataclass(frozen=True)
class Requirement:
    files: frozenset[str]
    description: str
    available: Callable[[], bool]
    # Only explicit platform restrictions may excuse a skipped test.
    platform_tests: frozenset[tuple[str, str]] = frozenset()


AGY_MOUNT = frozenset({"tests/test_antigravity_acp_questions.py", "tests/test_ask_mcp.py"})
FORK = frozenset({"tests/test_fork_helpers.py"})
PIDFD = {
    "tests/test_agents_api.py", "tests/test_bg_tasks.py", "tests/test_delegation_restart_recording.py",
    "tests/test_delegation_restart_startup.py", "tests/test_harness_core.py", "tests/test_session_owner_failure.py",
    "tests/test_session_owner_review_fixes.py", "tests/test_session_retirement.py",
}
REQUIREMENTS = {
    "mount": Requirement(AGY_MOUNT, "bubblewrap with private mount and PID namespaces", mount_available),
    "pidfd": Requirement(PIDFD, "usable pidfds", pidfd_available),
    "high-fd": Requirement(frozenset({"tests/test_antigravity_steering.py"}), "hard descriptor limit of at least 1026",
                           high_fd_available),
    "tmpfs": Requirement(frozenset({"tests/test_check_runner.py"}), "writable /dev/shm with 128 MiB free", tmpfs_available),
    "reftable": Requirement(FORK, "Git reftable initialization", reftable_available),
    "search-only": Requirement(FORK, "search-only helper directory", lambda: denies(0o111, os.R_OK)),
    "no-search": Requirement(FORK, "hook directory without search permission", lambda: denies(0o600, os.X_OK)),
    "linux-procfs": Requirement(
        frozenset({
            "tests/test_foundation_review_boundaries.py",
            "tests/test_harness_start_retirement.py",
        }),
        "Linux procfs thread state",
        lambda: sys.platform == "linux",
        frozenset({
            ("tests/test_foundation_review_boundaries.py", "test_zombie_leader_with_a_live_thread_is_not_a_retired_group"),
            ("tests/test_harness_start_retirement.py", "test_group_exit_accepts_only_exited_members_then_an_empty_group"),
        }),
    ),
    "unprivileged-viewer": Requirement(
        frozenset({"tests/test_file_viewer.py"}), "root can traverse a directory without execute bits",
        lambda: os.geteuid() != 0 or denies(0o600, os.X_OK),
        frozenset({
            ("tests/test_file_viewer.py", "test_viewer_keeps_reading_cwd_when_another_source_is_not_traversable"),
        }),
    ),
}


def reason(code: str) -> str:
    return f"[{code}] {REQUIREMENTS[code].description}"


def require(code: str) -> None:
    import pytest

    if not REQUIREMENTS[code].available():
        pytest.skip(reason(code))


LIVE_CODES = {"real_claude", "real_codex", "claude_bin", "codex_bin",
              "history-seeder", "provider-limit", "wiki-question"}


def live_reason(code: str, detail: str) -> str:
    if code not in LIVE_CODES:
        raise ValueError(code)
    return f"[{code}] {detail}"


def classify(nodeid: str, phase: str, message: str) -> tuple[str, str]:
    code = message.partition("]")[0].removeprefix("[")
    if code in LIVE_CODES and message.startswith(f"[{code}] "):
        return "required", code
    rule = REQUIREMENTS.get(code)
    if rule is None or message != reason(code):
        return "unknown", "unknown"
    file, _, test = nodeid.partition("::")
    if file not in rule.files or phase == "teardown":
        return "conflict", code
    if rule.platform_tests:
        if phase != "setup" or (file, test.partition("[")[0]) not in rule.platform_tests:
            return "conflict", code
        return "platform", code
    return "required", code


if __name__ == "__main__":
    files = set(sys.argv[1:])
    print(json.dumps({code: rule.available() for code, rule in REQUIREMENTS.items() if rule.files & files}))
