"""Keep formal pytest and its Python subprocesses on the selected checkout."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from importlib.machinery import ModuleSpec, PathFinder
from pathlib import Path


class CheckoutImports:
    def __init__(self, root: Path):
        self.root = root

    def find_spec(self, fullname: str, path: Sequence[str] | None = None, target: object = None) -> ModuleSpec | None:
        if fullname.partition(".")[0] not in {"server", "tests"}:
            return None
        search = [str(self.root)] if path is None else [entry for entry in path if Path(entry).resolve().is_relative_to(self.root)]
        spec = PathFinder.find_spec(fullname, search)
        if spec is None or (spec.origin and not Path(spec.origin).resolve().is_relative_to(self.root)):
            # Stop the editable finder from satisfying a missing child with
            # the other worktree's installed package.
            raise ModuleNotFoundError(f"No module named {fullname!r} in {self.root}", name=fullname)
        return spec


if checkout := os.environ.get("OCTOPUS_FORMAL_PYTEST_ROOT"):
    sys.meta_path.insert(0, CheckoutImports(Path(checkout).resolve()))
