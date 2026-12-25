"""Read an exact Git index tree without changing the caller's index."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path


def staged_tree(root: Path, index_copy: Path, *, env: dict[str, str] | None = None) -> str:
    if env is None:
        env = dict(os.environ)
    index = Path(os.fsdecode(subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "index"], cwd=root, env=env,
    ).removesuffix(b"\n")))
    index_copy.unlink(missing_ok=True)
    if index.exists():
        shutil.copyfile(index, index_copy)
    return subprocess.check_output(
        ["git", "-c", "core.splitIndex=false", "write-tree"], cwd=root, env={**env, "GIT_INDEX_FILE": str(index_copy)},
    ).decode().strip()


def tree_entries(root: Path, tree: str, paths: tuple[str, ...] = ()) -> Iterator[tuple[str, bytes, bytes]]:
    entries = subprocess.check_output(["git", "ls-tree", "-rz", tree, "--", *paths], cwd=root).split(b"\0")
    # Use Git blobs directly, independently of checkout and archive filters.
    with subprocess.Popen(["git", "cat-file", "--batch"], cwd=root, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as reader:
        assert reader.stdin is not None and reader.stdout is not None
        try:
            for entry in filter(None, entries):
                metadata, name = entry.split(b"\t", 1)
                mode, kind, object_id = metadata.split()
                if kind == b"commit":
                    yield os.fsdecode(name), mode, b""
                    continue
                reader.stdin.write(object_id + b"\n")
                reader.stdin.flush()
                _, _, size = reader.stdout.readline().split()
                content = reader.stdout.read(int(size))
                if len(content) != int(size) or reader.stdout.read(1) != b"\n":
                    raise ValueError(f"Incomplete Git blob for {os.fsdecode(name)}")
                yield os.fsdecode(name), mode, content
        finally:
            reader.stdin.close()
            reader.stdout.close()
        if reader.wait() != 0:
            raise ValueError(f"Cannot read Git tree {tree}")
