"""Match loopback sockets to a supervised Linux process group."""

from __future__ import annotations

import os
import socket
from pathlib import Path


def _holds(pid: int, link: str) -> bool:
    try:
        with os.scandir(f"/proc/{pid}/fd") as entries:
            for entry in entries:
                try:
                    if os.readlink(entry.path) == link:
                        return True
                except FileNotFoundError:
                    continue
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        pass
    return False


def _group_holds(pgid: int, inode: str) -> bool:
    link = f"socket:[{inode}]"
    if _holds(pgid, link):
        return True
    # A foreground shell can have a child server or a pool of workers.
    with os.scandir("/proc") as processes:
        for entry in processes:
            if not entry.name.isdecimal():
                continue
            pid = int(entry.name)
            if pid == pgid:
                continue
            try:
                group = os.getpgid(pid)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if group == pgid and _holds(pid, link):
                return True
    return False


_LOOPBACK = f"{socket.ntohl(0x7F000001):08X}"
_MAPPED = "0" * 16 + f"{socket.ntohl(0xFFFF):08X}" + _LOOPBACK


def owns_socket(pgid: int, port: int, *, client_port: int | None = None) -> bool | None:
    """Match the listener at readiness, or the accepted end of one TCP connection.

    For normal connections wait for the accepted descriptor. With
    TCP_DEFER_ACCEPT the server keeps the exact request in SYN_RECV on
    its listener until the client sends data.
    """
    try:
        for name, address in (("tcp", _LOOPBACK), ("tcp6", _MAPPED)):
            server = f"{address}:{port:04X}"
            wildcard = f"{'0' * len(address)}:{port:04X}"
            client = f"{address}:{client_port:04X}" if client_port is not None else None
            listeners: set[str] = set()
            with Path("/proc/net", name).open() as sockets:
                for line in sockets:
                    fields = line.split()
                    if fields[3] == "0A" and fields[1] in (server, wildcard):
                        if client is None and _group_holds(pgid, fields[9]):
                            return True
                        listeners.add(fields[9])
                    if client is None or fields[1] != server or fields[2] != client:
                        continue
                    if fields[3] == "01":
                        return None if fields[9] == "0" else _group_holds(pgid, fields[9])
                    if fields[3] == "03":
                        # Linux lists listeners before requests. A reuseport
                        # pool is unambiguous only if all belong to the group.
                        return bool(listeners) and all(_group_holds(pgid, inode) for inode in listeners)
    except (OSError, IndexError):
        return False
    return False
