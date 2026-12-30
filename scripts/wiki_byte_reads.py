"""Binary read instrumentation shared by Wiki evaluation and test probes."""

import os
from pathlib import Path


def byte_read_hooks(*, before=None, after=None):
    """Wrap the current openers so nested probes see the same read and bytes."""
    opened = Path.open
    fdopen = os.fdopen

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
        stream = fdopen(fd, mode, *args, **kwargs)
        if mode == "rb":
            # Wiki validates the descriptor before wrapping it. Observe that
            # same stream, keeping its name even if a callback replaces it.
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            if path.is_absolute():
                return ObservedFile(path, stream)
        return stream

    return open_file, open_descriptor
