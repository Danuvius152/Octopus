#!/usr/bin/env python3
"""Copy the OpenAPI generator's source from a Git tree or the working tree."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from staged_source import copy_commit_tree


def copy_working_tree(destination: Path) -> None:
    paths = subprocess.check_output([
        "git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--deduplicate",
        "--", ".", ":(exclude).venv", ":(exclude)web/node_modules",
    ]).split(b"\0")
    for name in filter(None, paths):
        source = Path(os.fsdecode(name))
        if source.is_file() or source.is_symlink():
            target = destination / source
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)


if __name__ == "__main__":
    output, commit_tree = Path(sys.argv[1]), sys.argv[2]
    output.mkdir()
    if commit_tree:
        copy_commit_tree(Path.cwd(), output, commit_tree)
    else:
        copy_working_tree(output)
