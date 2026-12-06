"""Read an exact Git index tree without changing the caller's index."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path


def staged_tree(root: Path, index_copy: Path) -> str:
    index = Path(os.fsdecode(subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "index"], cwd=root,
    ).removesuffix(b"\n")))
    index_copy.unlink(missing_ok=True)
    if index.exists():
        shutil.copyfile(index, index_copy)
    return subprocess.check_output(
        ["git", "write-tree"], cwd=root, env={**os.environ, "GIT_INDEX_FILE": str(index_copy)},
    ).decode().strip()


def tree_entries(root: Path, tree: str) -> Iterator[tuple[str, bytes, bytes]]:
    entries = subprocess.check_output(["git", "ls-tree", "-rz", tree], cwd=root).split(b"\0")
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


def normalize_linux_root(path: str) -> str:
    """Collapse repeated leading slashes without resolving path components."""
    return "/" + path.lstrip("/") if path.startswith("//") else path


def relocate_link(root: Path, destination: Path, link: str) -> str:
    path = normalize_linux_root(link)
    return f"{destination}/{path.removeprefix(f'{root}/')}" if path.startswith(f"{root}/") else link


def copy_commit_tree(root: Path, destination: Path, tree: str, *, relocate_links: bool = False) -> None:
    for name, mode, content in tree_entries(root, tree):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == b"160000":
            target.mkdir()
        elif mode == b"120000":
            link = os.fsdecode(content)
            target.symlink_to(relocate_link(root, destination, link) if relocate_links else link)
        else:
            target.write_bytes(content)
            if mode == b"100755":
                target.chmod(target.stat().st_mode | 0o100)
