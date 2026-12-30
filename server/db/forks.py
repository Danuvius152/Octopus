"""Session publication gates for readers sharing the main database."""


from __future__ import annotations

from dataclasses import astuple, dataclass, fields
from typing import Any


@dataclass(frozen=True)
class RewindBinding:
    """Directory evidence retained through the first replay, independent of Git retirement."""

    worktree: tuple[int, int] | None
    application: tuple[int, int] | None

    def parameters(self) -> tuple[int | None, ...]:
        return (*(self.worktree or (None, None)), *(self.application or (None, None)))

    @classmethod
    def read(cls, device: int | None, inode: int | None, app_device: int | None,
             app_inode: int | None) -> RewindBinding | None:
        if device is None and app_device is None:
            return None
        return cls((device, inode) if device is not None and inode is not None else None,
                   (app_device, app_inode) if app_device is not None and app_inode is not None else None)


@dataclass(frozen=True)
class RevertState:
    """Exact precondition of a single fork transition. Configuration and archive can change."""

    id: str
    user_id: str | None
    agent_id: str | None
    backend: str
    working_dir: str
    forked_from_session_id: str
    fork_after_seq: int
    app_id: str | None
    app_role: str | None
    fork_status: str
    fork_metadata: str | None
    fork_revert_record: str | None
    rewind_device: int | None
    rewind_inode: int | None
    app_device: int | None = None
    app_inode: int | None = None
    revert_root: str | None = None
    revert_installation: str | None = None
    revert_invocation: str | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> RevertState:
        return cls(**{field.name: row[field.name] for field in fields(cls)})

    def parameters(self) -> tuple[Any, ...]:
        return astuple(self)

    @property
    def binding(self) -> RewindBinding | None:
        return RewindBinding.read(self.rewind_device, self.rewind_inode, self.app_device, self.app_inode)


REWIND_MATCH = "rewind_device IS ? AND rewind_inode IS ? AND app_device IS ? AND app_inode IS ?"


# IS compares NULL and the original JSON bytes as well as each binding.
# Only the typed phase determines which transition may be attempted.
REVERT_MATCH = "origin='fork' AND " + " AND ".join(f"{field.name} IS ?" for field in fields(RevertState))


@dataclass(frozen=True)
class RevertAdmission:
    """Process-local decision. Boot can only refuse the corresponding pending row."""

    pending: RevertState


def published_session(alias: str = "") -> str:
    """SQL for ordinary sessions and published forks, including archives."""
    column = f"{alias}.fork_status" if alias else "fork_status"
    return f"({column} IS NULL OR {column}='ready')"
