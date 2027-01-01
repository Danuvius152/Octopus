"""Binary read instrumentation shared by Wiki evaluation and test probes."""

import os
import stat
from pathlib import Path

from server.wiki import store


def _descriptor_path(fd: int) -> Path | None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        return None
    target = os.readlink(f"/proc/self/fd/{fd}")
    if not os.path.isabs(target):
        raise OSError("missing absolute file path")
    # Linux appends one marker to an unlinked name, even if the name
    # already ended in that marker. A new occupant cannot identify this fd.
    marker = " (deleted)"
    if target.endswith(marker):
        if info.st_nlink == 0:
            target = target.removesuffix(marker)
        elif not os.path.samestat(info, os.lstat(target)):
            raise OSError("ambiguous deleted file name")
    return Path(target)


def byte_read_hooks(*, before=None, after=None):
    """Wrap the current openers so nested probes see the same read and bytes."""
    opened = Path.open
    fdopen = os.fdopen
    check = store.check_public_file
    verified = {}

    def check_file(path, fd):
        info = check(path, fd)
        # open_wiki_file hands this fd straight to fdopen. Only the validated
        # path distinguishes an unlinked name from a hard link ending in " (deleted)".
        verified[fd] = path
        return info

    class ObservedFile:
        def __init__(self, path, stream):
            self.path, self.stream = path, stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __iter__(self):
            return iter(self.stream)

        def read(self, size=-1):
            if before:
                before(self.path)
            raw = self.stream.read(size)
            if after:
                after(self.path, raw)
            return raw

    def open_file(path, mode="r", *args, **kwargs):
        stream = opened(path, mode, *args, **kwargs)
        return ObservedFile(path, stream) if mode == "rb" else stream

    def open_descriptor(fd, mode="r", *args, **kwargs):
        path = verified.pop(fd, None)
        stream = fdopen(fd, mode, *args, **kwargs)
        if mode == "rb":
            try:
                if path is None:
                    path = _descriptor_path(fd)
            except BaseException as error:
                stream.close()
                if not isinstance(error, Exception):
                    raise
                raise RuntimeError("Wiki read evidence incomplete: cannot identify descriptor") from error
            if path is not None:
                return ObservedFile(path, stream)
        return stream

    return open_file, open_descriptor, check_file
