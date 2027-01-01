"""Match loopback sockets to a supervised Linux process group."""

from __future__ import annotations

import os
import socket
from enum import Enum, auto
from pathlib import Path
from typing import NamedTuple


class Ownership(Enum):
    OWNED = auto()
    PENDING = auto()
    CLOSED = auto()
    UNKNOWN = auto()
    CONFLICT = auto()


def _holds(pid: int, link: str) -> bool | None:
    complete = True
    try:
        with os.scandir(f"/proc/{pid}/fd") as entries:
            for entry in entries:
                try:
                    if os.readlink(entry.path) == link:
                        return True
                except OSError:
                    complete = False
    except OSError:
        return None
    return False if complete else None


def _group(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def _owner(pgid: int, inode: str) -> Ownership:
    if not inode.isdecimal() or int(inode) == 0:
        return Ownership.UNKNOWN
    link = f"socket:[{inode}]"
    # Check the leader first, but never infer group membership from its PID.
    if _group(pgid) != pgid:
        return Ownership.UNKNOWN
    leader = _holds(pgid, link)
    if leader:
        return Ownership.OWNED
    complete = leader is not None
    others: list[int] = []
    with os.scandir("/proc") as processes:
        for entry in processes:
            if not entry.name.isdecimal() or (pid := int(entry.name)) == pgid:
                continue
            group = _group(pid)
            if group is None:
                complete = False
                continue
            if group != pgid:
                others.append(pid)
                continue
            held = _holds(pid, link)
            if held and _group(pid) == pgid:
                return Ownership.OWNED
            if held is not False:
                complete = False
    # An inherited descriptor can be held in both groups. Only a complete
    # original-group scan and positive outside evidence prove a conflict.
    if complete:
        for pid in others:
            if _holds(pid, link) and _group(pid) not in (None, pgid):
                return Ownership.CONFLICT
    return Ownership.UNKNOWN


_LOOPBACK = f"{socket.ntohl(0x7F000001):08X}"
_MAPPED = "0" * 16 + f"{socket.ntohl(0xFFFF):08X}" + _LOOPBACK


class _Sockets(NamedTuple):
    listeners: set[str]
    candidates: set[str]
    state: str | None
    inode: str


def _snapshot(port: int, client_port: int | None) -> _Sockets:
    listeners: set[str] = set()
    candidates: set[str] = set()
    state = None
    inode = ""
    for name, address in (("tcp", _LOOPBACK), ("tcp6", _MAPPED)):
        family: set[str] = set()
        server = f"{address}:{port:04X}"
        wildcard = f"{'0' * len(address)}:{port:04X}"
        client = f"{address}:{client_port:04X}" if client_port is not None else None
        try:
            sockets = Path("/proc/net", name).open()
        except FileNotFoundError:
            # IPv4-only kernels need not expose an IPv6 socket table.
            if name == "tcp6":
                continue
            raise
        with sockets:
            for line in sockets:
                fields = line.split()
                if fields[3] == "0A" and fields[1] in (server, wildcard):
                    family.add(fields[9])
                if client is not None and fields[1] == server and fields[2] == client:
                    # Linux lists a deferred request in its listener's table,
                    # including IPv4-mapped requests on dual-stack sockets.
                    candidates = family
                    state, inode = fields[3], fields[9]
        listeners.update(family)
    return _Sockets(listeners, candidates, state, inode)


def socket_ownership(pgid: int, port: int, *, client_port: int | None = None) -> Ownership:
    """Check readiness or the exact server end of a new upstream connection."""
    try:
        view = _snapshot(port, client_port)
        if client_port is None:
            return (Ownership.OWNED if any(_owner(pgid, i) is Ownership.OWNED for i in view.listeners)
                    else Ownership.UNKNOWN)
        if view.state == "01":  # ESTABLISHED, possibly still queued for accept
            if view.inode == "0":
                return Ownership.PENDING
            accepted = _owner(pgid, view.inode)
            if accepted is not Ownership.CONFLICT:
                return accepted
        elif view.state != "03":
            return Ownership.CLOSED if view.state in {"04", "05", "06", "07", "08", "09", "0B"} else Ownership.UNKNOWN

        # TCP_DEFER_ACCEPT leaves the request in SYN_RECV until data arrives.
        # Mixed reuseport pools prove neither admission nor loss of the port.
        if not view.candidates:
            return Ownership.UNKNOWN
        owners = {inode: _owner(pgid, inode) for inode in view.listeners}
        if view.state == "03" and all(owners[i] is Ownership.OWNED for i in view.candidates):
            result = Ownership.OWNED
        elif all(owner is Ownership.CONFLICT for owner in owners.values()):
            result = Ownership.CONFLICT
        else:
            return Ownership.UNKNOWN
        return result if view == _snapshot(port, client_port) else Ownership.UNKNOWN
    except (OSError, IndexError, ValueError):
        return Ownership.UNKNOWN
