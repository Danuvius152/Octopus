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
    tcp_loopback: set[str]
    tcp_wildcard: set[str]
    tcp6_mapped: set[str]
    tcp6_wildcard: set[str]
    candidates: set[str]
    state: str | None
    inode: str


def _snapshot(port: int, client_port: int | None) -> _Sockets:
    tcp_loopback: set[str] = set()
    tcp_wildcard: set[str] = set()
    tcp6_mapped: set[str] = set()
    tcp6_wildcard: set[str] = set()
    matched_family: str | None = None
    state = None
    inode = ""
    for name, address in (("tcp", _LOOPBACK), ("tcp6", _MAPPED)):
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
                if fields[3] == "0A":
                    if fields[1] == server:
                        if name == "tcp":
                            tcp_loopback.add(fields[9])
                        else:
                            tcp6_mapped.add(fields[9])
                    elif fields[1] == wildcard:
                        if name == "tcp":
                            tcp_wildcard.add(fields[9])
                        else:
                            tcp6_wildcard.add(fields[9])
                if client is not None and fields[1] == server and fields[2] == client:
                    # Linux lists a deferred request in its listener's table,
                    # including IPv4-mapped requests on dual-stack sockets.
                    matched_family = name
                    state, inode = fields[3], fields[9]
    if matched_family == "tcp":
        candidates = tcp_loopback or tcp_wildcard
    elif matched_family == "tcp6":
        candidates = tcp6_mapped or tcp6_wildcard
    else:
        candidates = set()
    return _Sockets(tcp_loopback, tcp_wildcard, tcp6_mapped, tcp6_wildcard, candidates, state, inode)


def _ipv4_listeners(view: _Sockets) -> set[str]:
    return view.tcp_loopback or view.tcp6_mapped or view.tcp_wildcard


def _aggregate_listener_ownership(pgid: int, inodes: set[str]) -> Ownership:
    if not inodes:
        return Ownership.UNKNOWN
    owners = {_owner(pgid, inode) for inode in inodes}
    if owners == {Ownership.OWNED}:
        return Ownership.OWNED
    if owners == {Ownership.CONFLICT}:
        return Ownership.CONFLICT
    return Ownership.UNKNOWN


def socket_ownership(pgid: int, port: int, *, client_port: int | None = None) -> Ownership:
    """Check readiness or the exact server end of a new upstream connection."""
    try:
        view = _snapshot(port, client_port)
        if client_port is None:
            return _aggregate_listener_ownership(pgid, _ipv4_listeners(view))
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
        result = _aggregate_listener_ownership(pgid, view.candidates)
        if result is Ownership.UNKNOWN:
            return Ownership.UNKNOWN
        return result if view == _snapshot(port, client_port) else Ownership.UNKNOWN
    except (OSError, IndexError, ValueError):
        return Ownership.UNKNOWN


def _listener_sets(view: _Sockets) -> tuple[set[str], set[str], set[str], set[str]]:
    return (view.tcp_loopback, view.tcp_wildcard, view.tcp6_mapped, view.tcp6_wildcard)


def probe_ipv4_ownership(pgid: int, port: int) -> Ownership | None:
    """Connect an IPv4 loopback probe and verify ownership while it stays open."""
    try:
        probe = socket.create_connection(("127.0.0.1", port), timeout=0.5)
    except OSError:
        return None
    with probe:
        try:
            local_port = probe.getsockname()[1]
            ownership = socket_ownership(pgid, port, client_port=local_port)
            if ownership in (Ownership.OWNED, Ownership.CONFLICT):
                return ownership
            view = _snapshot(port, local_port)
            if view.candidates:
                agg = _aggregate_listener_ownership(pgid, view.candidates)
                if agg in (Ownership.OWNED, Ownership.CONFLICT) and _listener_sets(view) == _listener_sets(_snapshot(port, local_port)):
                    return agg
                return Ownership.UNKNOWN
            if view.state is None:
                # Without a matched probe entry in /proc/net/tcp6, a bare
                # tcp6 wildcard does not prove IPV6_V6ONLY=0. Only evaluate
                # explicit IPv4 listeners; otherwise return UNKNOWN to re-probe.
                ipv4 = _ipv4_listeners(view)
                if ipv4 and _listener_sets(view) == _listener_sets(_snapshot(port, local_port)):
                    return _aggregate_listener_ownership(pgid, ipv4)
            return Ownership.UNKNOWN
        except (OSError, IndexError, ValueError):
            return Ownership.UNKNOWN
