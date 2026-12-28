"""Conservative local evidence that a previous managed writer has exited."""

import os
from pathlib import Path
from typing import Literal


def boot_identity() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def process_group_exited(group: int | None, boot: str | None) -> bool:
    return process_group_status(group, boot) == "exited"


def process_group_status(group: int | None, boot: str | None) -> Literal["live", "unknown", "exited"]:
    """Only a known exit allows automatic recovery. A live group also vetoes manual recovery."""
    current = boot_identity()
    if current and boot and current != boot:
        return "exited"
    if type(group) is not int or group <= 1:
        return "unknown"
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return "exited" if current and current == boot else "unknown"
    except PermissionError:
        # EPERM on signal zero establishes existence, even without authority to signal.
        return "live"
    except (OSError, OverflowError):
        return "unknown"
    return "live"
