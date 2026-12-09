#!/usr/bin/env python3
"""Prepare the OpenAPI inputs from the active Git index."""

import os
import subprocess
import sys
from pathlib import Path

from contract_inputs import SNAPSHOT_PATHS
from staged_source import staged_tree, tree_entries


def snapshot(root: Path, output: Path) -> None:
    tree = staged_tree(root, output.parent / "index")
    output.mkdir()
    links = []
    for name, mode, content in tree_entries(root, tree, SNAPSHOT_PATHS):
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode in (b"100644", b"100755"):
            target.write_bytes(content)
            if mode == b"100755":
                target.chmod(target.stat().st_mode | 0o100)
        elif mode == b"120000":
            link = os.fsdecode(content)
            if os.path.isabs(link):
                raise ValueError(f"OpenAPI index input is an absolute symbolic link: {name}")
            target.symlink_to(link)
            links.append(target)
        else:
            raise ValueError(f"OpenAPI index input is not a file: {name}")

    # Check chains only after their other staged targets have been extracted.
    output_root = output.resolve()
    for link_path in links:
        if not link_path.resolve().is_relative_to(output_root):
            raise ValueError(f"OpenAPI index input links outside the snapshot: {link_path.relative_to(output)}")


if __name__ == "__main__":
    try:
        snapshot(Path.cwd(), Path(sys.argv[1]))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Cannot prepare staged OpenAPI inputs: {error}")
