"""Short-lived Linux watches for changes to selected paths and their contents."""

import ctypes
import os
import stat
import struct
from collections import deque
from pathlib import Path

# Linux inotify watches both the settings files and their directory entries.
_ENTRY_EVENTS = 0x00000FC4  # attrib, rename, create, delete, move-self, delete-self
CONFIG_EVENTS = _ENTRY_EVENTS | 0xA  # modify, close-write
ONLY_DIR = 0x01000000
_DONT_FOLLOW = 0x02000000
_EVENT_HEADER = struct.Struct("iIII")
_EVENT_BUFFER = 65536
_MAX_EVENT_BYTES = _EVENT_HEADER.size + 256  # Linux NAME_MAX plus terminator and padding
type Entries = dict[int, set[bytes]]


def unchanged(selected: Entries, changes: Entries | None) -> bool:
    """An unnamed event affects every selection watching that inode."""
    if not changes:
        return changes is not None
    return all(
        b"" not in events and names.isdisjoint(events)
        for descriptor, names in selected.items() if (events := changes.get(descriptor))
    )


class PathObservation:
    """Subscribe before lookup and check nonblocking events at the point of use."""

    def __init__(self) -> None:
        self.directories: dict[Path, int] = {}
        libc = ctypes.CDLL(None, use_errno=True)
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_init1.restype = ctypes.c_int
        self.add_watch = libc.inotify_add_watch
        self.add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self.add_watch.restype = ctypes.c_int
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "Cannot observe file changes")
        self.fd = fd
        self.entries: Entries = {}

    def _watch_entries(self, location: Path, names: set[bytes], mask: int) -> int:
        descriptor = self.add_watch(self.fd, os.fsencode(location), mask | _DONT_FOLLOW)
        if descriptor < 0:
            raise OSError(ctypes.get_errno(), "Cannot observe file path")
        self.entries.setdefault(descriptor, set()).update(names)
        return descriptor

    def take_selection(self) -> Entries:
        """Keep the kernel subscriptions but resolve the next source afresh."""
        selected, self.entries = self.entries, {}
        self.directories.clear()
        return selected

    def changes(self) -> Entries | None:
        """Drain once for every selection on this instance. None means evidence was lost."""
        if self.fd < 0:
            return None
        # Fail closed if a burst leaves unexamined events in the kernel queue.
        try:
            events = os.read(self.fd, _EVENT_BUFFER)
            if not 0 < len(events) <= _EVENT_BUFFER - _MAX_EVENT_BYTES:
                return None
            changes: Entries = {}
            offset = 0
            while offset < len(events):
                descriptor, _, _, length = _EVENT_HEADER.unpack_from(events, offset)
                offset += _EVENT_HEADER.size
                if descriptor < 0 or offset + length > len(events):
                    return None
                name = events[offset:offset + length].split(b"\0", 1)[0]
                offset += length
                changes.setdefault(descriptor, set()).add(name)
            return changes
        except BlockingIOError:
            return {}
        except (OSError, struct.error):
            return None

    def unchanged(self) -> bool:
        changes = self.changes()
        return changes is not None and changes.keys() <= self.entries.keys() and unchanged(self.entries, changes)

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass  # A lost descriptor invalidates this attempt as well.
            self.fd = -1

    def _directory(self, path: Path) -> int:
        if path not in self.directories:
            self.directories[path] = self._watch_entries(path, set(), _ENTRY_EVENTS | ONLY_DIR)
        return self.directories[path]

    def _resolve(self, path: Path) -> Path | None:
        # Subscribe before looking up each component, including the intermediate
        # targets of chains such as a -> b/../file where b is itself a link.
        if path.anchor != "/":
            raise ValueError
        directory = Path("/")
        pending = deque(path.parts[1:])
        links = 0
        while pending:
            part = pending.popleft()
            if part == "..":
                directory = directory.parent
                continue
            self.entries[self._directory(directory)].add(os.fsencode(part))
            entry = directory / part
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(mode):
                links += 1
                if links > 40:
                    raise ValueError
                target = entry.readlink()
                if target.is_absolute():
                    directory = Path("/")
                    target = target.relative_to("/")
                pending.extendleft(reversed(target.parts))
            else:
                directory = entry
        return directory

    def watch(self, path: Path) -> None:
        source = self._resolve(path)
        if source is None:
            return
        info = source.lstat()
        if stat.S_ISDIR(info.st_mode):
            self._directory(source)
        elif stat.S_ISREG(info.st_mode):
            self._watch_entries(source, {b""}, CONFIG_EVENTS)
        else:
            raise ValueError("Unsupported file source")
