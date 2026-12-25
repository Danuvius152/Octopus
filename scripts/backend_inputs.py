"""Identify the actual inputs to the formal backend check."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import site
import stat
import subprocess
import sysconfig
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from graphlib import TopologicalSorter
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from .check_temp import formal_storage, probe_directory, probe_environment
from .staged_source import staged_tree

FRONTEND_INSTALLATION = Path("web/node_modules")
CROSS_DIRECTORY_INPUTS = frozenset({
    "web/bun.lock", "web/package.json", "web/bunfig.toml", "web/release-entry-assets.mjs",
    "web/tests/vitestEvidence.ts",
    "web/src/lib/agyAnswerOutcomeReplay.json", "web/src/lib/browserProjectionReplay.json",
    "web/src/lib/recordingReplay.json",
    "web/src/lib/steeringReplay.json", "web/src/lib/typedImportReplyReplay.json",
    "web/src/lib/versionedReplyReplay.json", "web/src/lib/wsProducerFixtures.json",
})
FRONTEND_ONLY_FILES = frozenset({
    "web/eslint.config.js", "web/index.html", "web/pdfjs-assets.ts", "web/playwright.config.ts",
    "web/tsconfig.app.json", "web/tsconfig.e2e.json", "web/tsconfig.json", "web/tsconfig.node.json",
    "web/vite.config.ts",
})
IGNORED_INPUTS = ("conftest.py", "server", "scripts", "tests", "docs/reference", "web/dist")
GENERATED_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
TEST_IMPORT_BASELINE = "scripts/test-case-imports-baseline.json"
# test_service_layout runs the account race by node ID in a separate pytest process.
SUBPROCESS_CASES = frozenset({"tests/test_account_setup.py"})
BACKEND_IGNORED_PATHS = (*IGNORED_INPUTS, *sorted(CROSS_DIRECTORY_INPUTS))
BACKEND_TOOLS = ("bash", "git", "node", "bun", "lefthook", "python3")
SYSTEM_PATH = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")


def backend_uses_path(name: str) -> bool:
    path = PurePosixPath(name)
    if name in CROSS_DIRECTORY_INPUTS or path.name == ".gitattributes":
        return True
    if path.suffix in {".py", ".pyi"} or path.is_relative_to("docs/reference"):
        return True
    if path.parts[0] == "web":
        return name not in FRONTEND_ONLY_FILES and not any(path.is_relative_to(f"web/{directory}") for directory in (
            "src", "e2e", "tests", "public",
        )) and path.suffix != ".md"
    if path.suffix == ".md" and (len(path.parts) == 1 or path.is_relative_to("docs")):
        return False
    return not personal_dotenv(name)


def git_bytes(root: Path, *args: str, input_bytes: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    return subprocess.check_output(["git", *args], cwd=root, input=input_bytes,
                                   env=probe_environment() if env is None else env)


class GitCommand(Protocol):
    def __call__(
        self, root: Path, /, *args: str, input_bytes: bytes | None = None, env: dict[str, str] | None = None,
    ) -> bytes: ...


def git_names(raw: bytes) -> set[str]:
    return {os.fsdecode(item) for item in raw.split(b"\0") if item}


def list_worktree_git_files(root: Path) -> set[str]:
    return git_names(git_bytes(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))


def worktree_git_path(root: Path, name: str) -> Path:
    raw = git_bytes(root, "rev-parse", "--path-format=absolute", "--git-path", name)
    return Path(os.fsdecode(raw.removesuffix(b"\n")))


@dataclass(frozen=True)
class GitIndex:
    head: str
    path: Path
    sha256: str
    entries: dict[str, tuple[str, str, str]]
    staged: set[str]
    conflicts: set[str]

    def indexed_inputs(self, root: Path, uses_path: Callable[[str], bool]) -> set[str]:
        if self.conflicts:
            raise ValueError("Unmerged index paths: " + ", ".join(sorted(self.conflicts)))
        paths = {name for name in self.entries.keys() | self.staged if uses_path(name)}

        # A worktree link may point away from a staged fixture.
        @cache
        def read_index_link(path: Path) -> str | None:
            name = path.relative_to(root).as_posix()
            # A deleted or replaced intermediate link no longer has mode 120000.
            if name in self.staged:
                paths.add(name)
            entry = self.entries.get(name)
            if entry is not None and entry[1] == "120000":
                return os.fsdecode(git_bytes(root, "cat-file", "blob", entry[2]))
            return None

        for name, (_, mode, _) in self.entries.items():
            if mode == "120000" and name in paths:
                target, links = link_dependencies(root, root / name, read_index_link)
                paths.update(links)
                paths.add(target.relative_to(root).as_posix())
        return paths

    def matches(self, after: GitIndex) -> bool:
        return (self.head, self.path, self.sha256) == (after.head, after.path, after.sha256)

    def index_changes(self, after: GitIndex) -> set[str]:
        changed = {name for name in self.entries.keys() | after.entries.keys()
                   if self.entries.get(name) != after.entries.get(name)}
        return changed | (self.staged ^ after.staged) | (self.conflicts ^ after.conflicts)


@dataclass(frozen=True)
class GitInputs(GitIndex):
    unstaged: set[str]
    untracked: set[str]
    ignored: set[str]


def read_git_index(root: Path) -> GitIndex:
    head = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=root, env=probe_environment(),
                          capture_output=True, check=False)
    if head.returncode not in (0, 1):
        raise ValueError("Cannot read the Git HEAD")
    entries = {}
    conflicts = set()
    path = worktree_git_path(root, "index")
    # Git emits ordered, NUL-delimited logical entries, independent of the
    # index's stat cache, storage version and cache-tree extension.
    records = git_bytes(root, "ls-files", "-v", "--stage", "-z")
    for record in records.split(b"\0")[:-1]:
        metadata, raw_name = record.split(b"\t", 1)
        flag, mode, oid, stage = metadata.decode("ascii").split()
        name = os.fsdecode(raw_name)
        if stage == "0":
            entries[name] = (flag, mode, oid)
        else:
            conflicts.add(name)
    staged = git_names(git_bytes(root, "diff", "--cached", "--no-ext-diff", "--name-only", "--no-renames",
                                 "--ita-invisible-in-index", "-z", "--"))
    digest = hashlib.sha256(records)
    digest.update(b"\0")
    for name in sorted(staged):
        digest.update(os.fsencode(name) + b"\0")
    return GitIndex(head.stdout.decode("ascii").strip(), path, digest.hexdigest(), entries, staged, conflicts)


def read_git_inputs(
    root: Path, run_filtered: GitCommand, ignored_paths: tuple[str, ...] | None = None,
    *, index: GitIndex | None = None, diff_paths: set[str] | None = None,
) -> GitInputs:
    if index is None:
        index = read_git_index(root)
    # Git can run clean filters even for --name-only. A staged check must
    # restrict this command itself, including links outside the usual scope.
    tracked = sorted(diff_paths.intersection(index.entries)) if diff_paths is not None else []
    unstaged: set[str] = set()
    if diff_paths is None or tracked:
        # Even with --no-optional-locks, git diff can refresh stat-only changes
        # in the index. Disabling autoRefreshIndex reports them as dirty instead.
        with probe_directory() as scratch:
            copy = scratch / "index"
            if index.path.exists():
                # Git rechecks same-size edits racing the index's mtime.
                shutil.copy2(index.path, copy)
            # A stat refresh of the copy must not create a shared index in the checkout.
            unstaged = git_names(run_filtered(
                root, "-c", "core.splitIndex=false", "--literal-pathspecs", "diff",
                "--no-ext-diff", "--name-only", "--no-renames", "-z", "--",
                *tracked, env={**probe_environment(), "GIT_INDEX_FILE": str(copy)},
            ))
    # A staged deletion can leave an ignored file behind on disk.
    unstaged.update(name for name in index.staged.difference(index.entries)
                    if (diff_paths is None or name in diff_paths) and os.path.lexists(root / name))
    untracked, ignored = read_worktree_paths(root, ignored_paths)
    return GitInputs(index.head, index.path, index.sha256, index.entries, index.staged, index.conflicts,
                     unstaged, untracked, ignored)


def read_worktree_paths(root: Path, ignored_paths: tuple[str, ...] | None = None) -> tuple[set[str], set[str]]:
    untracked = git_names(git_bytes(root, "ls-files", "--others", "--exclude-standard", "-z", "--",
                                    ":(exclude,literal).venv", f":(exclude,literal){FRONTEND_INSTALLATION}"))
    ignored = git_names(git_bytes(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--",
                                  *(BACKEND_IGNORED_PATHS if ignored_paths is None else ignored_paths)))
    if ignored_paths is None:
        ignored = {name for name in ignored if GENERATED_DIRS.isdisjoint(PurePosixPath(name).parts)
                   and ("test-results" not in PurePosixPath(name).parts or name.endswith(".py"))}
    return untracked, ignored


def conversion_attributes(root: Path, names: set[str], *, cached: bool = False) -> dict[str, list[bytes]]:
    if not names:
        return {}
    options = ("--cached",) if cached else ()
    raw = git_bytes(root, "check-attr", *options, "-z", "--stdin", "text", "crlf", "eol", "filter", "ident",
                    "working-tree-encoding", input_bytes=b"".join(os.fsencode(path) + b"\0" for path in sorted(names)))
    fields = iter(raw.split(b"\0")[:-1])
    attributes: dict[str, list[bytes]] = {}
    for name, _, value in zip(fields, fields, fields, strict=True):
        attributes.setdefault(os.fsdecode(name), []).append(value)
    return attributes


def converted_paths(root: Path, tracked: set[str], *, cached: bool = False) -> set[str]:
    autocrlf = subprocess.run(["git", "config", "--get", "core.autocrlf"],
                              cwd=root, env=probe_environment(), capture_output=True, check=False)
    if autocrlf.returncode not in (0, 1):
        raise ValueError("Cannot read Git's newline configuration")
    if autocrlf.stdout.strip().lower() not in (b"", b"false", b"no", b"off", b"0"):
        return tracked
    return {name for name, values in conversion_attributes(root, tracked, cached=cached).items()
            if any(value not in (b"unspecified", b"unset") for value in values)}


def filtered_index_blobs(root: Path, names: set[str], algorithm: str, run_filtered: GitCommand) -> dict[str, str]:
    if not names:
        return {}
    # Ask Git to use checkout conversions from the active index's attributes.
    # Export only inputs with conversion rules, including binary filters.
    with probe_directory() as temporary:
        index = temporary / "index"
        directory = temporary / "files"
        environment = probe_environment()
        tree = staged_tree(root, index, env=environment)
        run_filtered(root, "checkout-index", f"--prefix={directory}/", "--stdin", "-z",
                     input_bytes=b"".join(os.fsencode(name) + b"\0" for name in sorted(names)),
                     env={**environment, "GIT_INDEX_FILE": str(index), "GIT_ATTR_SOURCE": tree})
        blobs = {}
        for name in names:
            identity = worktree_blob(directory / name, algorithm)
            if identity is None:
                raise ValueError(f"Cannot read staged checkout bytes: {name}")
            blobs[name] = identity[1]
        return blobs


def worktree_blob(path: Path, algorithm: str) -> tuple[str, str] | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    digest = hashlib.new(algorithm, usedforsecurity=False)
    if stat.S_ISLNK(info.st_mode):
        data = os.fsencode(os.readlink(path))
        digest.update(f"blob {len(data)}\0".encode() + data)
        return "120000", digest.hexdigest()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular backend input or symlink: {path}")
    digest.update(f"blob {info.st_size}\0".encode())
    with path.open("rb") as stream:
        while chunk := stream.read(128 * 1024):
            digest.update(chunk)
    return "100755" if info.st_mode & stat.S_IXUSR else "100644", digest.hexdigest()


def link_dependencies(root: Path, path: Path, read_link: Callable[[Path], str | None]) -> tuple[Path, dict[str, str]]:
    links: dict[str, str] = {}

    def record(parent: Path, parts: tuple[str, ...], active: frozenset[Path]) -> Path:
        for part in parts:
            if part == "..":
                if parent == root:
                    raise ValueError(f"Backend input symlink leaves the checkout: {path}")
                parent = parent.parent
                continue
            parent /= part
            if (value := read_link(parent)) is not None:
                if parent in active:
                    raise ValueError(f"Backend input symlink loops: {path}")
                followed = active | {parent}
                reference = Path(value)
                links[parent.relative_to(root).as_posix()] = value
                if reference.is_absolute():
                    if not reference.is_relative_to(root):
                        raise ValueError(f"Backend input symlink leaves the checkout: {path}")
                    parent = record(root, reference.relative_to(root).parts, followed)
                else:
                    parent = record(parent.parent, reference.parts, followed)
        return parent

    return record(root, path.relative_to(root).parts, frozenset()), links


def worktree_links(root: Path, path: Path) -> tuple[Path, dict[str, str]]:
    try:
        target = path.resolve(strict=True)
    except RuntimeError as error:
        raise ValueError(f"Backend input symlink loops: {path}") from error
    if not target.is_relative_to(root):
        raise ValueError(f"Backend input symlink points outside the checkout: {path}")

    # Path.resolve supplies the destination. Record the links it traverses
    # so changes to those paths are also visible to Git's index checks.
    observed, links = link_dependencies(root, path, lambda entry: os.readlink(entry) if entry.is_symlink() else None)
    if observed != target:
        raise ValueError(f"Backend input symlink changed while reading it: {path}")
    return target, links


@dataclass(frozen=True)
class WorktreeInputs:
    git: GitInputs
    files: dict[str, str]
    links_by_file: dict[str, set[str]]
    uses_path: Callable[[str], bool]
    explicit_base_keys: dict[str, str]

    @property
    def dependencies(self) -> set[str]:
        return {name for links in self.links_by_file.values() for name in links}

    def staged_differences(
        self, root: Path, run_filtered: GitCommand, *, generated_root: str | None = None,
    ) -> set[str]:
        ignored_inputs = self.git.ignored.intersection(self.files.keys() | self.dependencies)
        if generated_root is not None:
            ignored_inputs = {name for name in ignored_inputs
                              if name in self.dependencies or not PurePosixPath(name).is_relative_to(generated_root)}
        changes = self.git.unstaged | self.git.untracked | ignored_inputs
        entries = self.git.entries
        mismatches = self.dependencies.difference(entries)
        mismatches.update(name for name in changes if self.uses_path(name) or name in self.dependencies)
        if mismatches:
            return mismatches
        tracked = (self.files.keys() | self.dependencies).intersection(entries)
        regular = {name for name in tracked if entries[name][1] in {"100644", "100755"}}
        transformed = converted_paths(root, regular, cached=True)
        checked = transformed | self.dependencies.intersection(tracked)
        if not checked:
            return set()
        algorithm = object_format(root)
        converted = filtered_index_blobs(root, transformed, algorithm, run_filtered)
        return {name for name in checked
                if worktree_blob(root / name, algorithm) != (entries[name][1], converted.get(name, entries[name][2]))}

    def changed_paths(self, after: WorktreeInputs) -> set[str]:
        return {name for name in self.files.keys() | after.files.keys() if self.files.get(name) != after.files.get(name)}


@dataclass(frozen=True)
class BackendInputs(WorktreeInputs):
    shared_cases: set[str]

    def for_ledger(self) -> BackendInputs:
        listed = self.git.entries.keys() | self.git.untracked | self.git.ignored
        files = {name: self.explicit_base_keys.get(name, key) for name, key in self.files.items()
                 if name in listed and backend_uses_path(name)}
        links = {name: paths for name, paths in self.links_by_file.items()
                 if name in files and name not in self.explicit_base_keys}
        return BackendInputs(self.git, files, links, backend_uses_path, {}, self.shared_cases)


def personal_dotenv(name: str) -> bool:
    return "/" not in name and (name == ".env" or name.startswith(".env.") and name != ".env.example")


def object_format(root: Path) -> str:
    return git_bytes(root, "rev-parse", "--show-object-format").decode("ascii").strip()


def relevant_input_paths(
    root: Path, listed: set[str], output: Path, uses_path: Callable[[str], bool],
) -> set[str]:
    return {name for name in listed if uses_path(name) and not (root / name).is_relative_to(output)}


@dataclass(frozen=True)
class StagedWorktree:
    metadata: dict[str, list[int] | None]
    attributes: dict[str, tuple[list[bytes], list[bytes]]]
    config_sha256: str

    def changed_paths(self, after: StagedWorktree) -> set[str]:
        return {name for name in self.metadata.keys() | after.metadata.keys()
                if name not in self.metadata or name not in after.metadata
                or self.metadata[name] != after.metadata[name]
                or self.attributes.get(name) != after.attributes.get(name)}


def staged_worktree(
    root: Path, index: GitIndex, indexed: set[str], output: Path,
    uses_path: Callable[[str], bool] = backend_uses_path, ignored_paths: tuple[str, ...] | None = None,
) -> StagedWorktree:
    """Observe Git conversion rules and file versions without running a filter."""
    untracked, ignored = read_worktree_paths(root, ignored_paths)
    paths = relevant_input_paths(root, untracked | ignored, output, uses_path) | indexed
    regular = {name for name in paths.intersection(index.entries)
               if index.entries[name][1] in {"100644", "100755"}}
    cached = conversion_attributes(root, regular, cached=True)
    current = conversion_attributes(root, regular)
    attributes = {name: (cached[name], current[name]) for name in regular}
    config = hashlib.sha256(git_bytes(root, "config", "--null", "--includes", "--list")).hexdigest()
    metadata: dict[str, list[int] | None] = {}
    for name in paths:
        try:
            metadata[name] = metadata_identity(root / name, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            metadata[name] = None
    return StagedWorktree(metadata, attributes, config)


def worktree_inputs(
    root: Path, git: GitInputs, output: Path, uses_path: Callable[[str], bool], run_filtered: GitCommand, *,
    extra_files: tuple[str, ...] = (),
) -> WorktreeInputs:
    listed = git.entries.keys() | git.untracked | git.ignored
    explicit = {name for name in extra_files if not (root / name).is_relative_to(output)}
    relevant = relevant_input_paths(root, listed, output, uses_path) | explicit
    tracked = relevant.intersection(git.entries)
    transformed = converted_paths(root, tracked)
    algorithm = object_format(root)
    file_mode = subprocess.run(["git", "config", "--bool", "--get", "core.filemode"],
                               cwd=root, env=probe_environment(), capture_output=True, check=False)
    if file_mode.returncode not in (0, 1):
        raise ValueError("Cannot read Git's file mode configuration")
    files: dict[str, str] = {}
    links_by_file: dict[str, set[str]] = {}
    explicit_base_keys: dict[str, str] = {}
    for name in sorted(relevant):
        entry = git.entries.get(name)
        path = root / name
        if name in explicit:
            try:
                resolved = path.resolve()
            except RuntimeError as error:
                raise ValueError(f"Backend input symlink loops: {path}") from error
            if not resolved.is_relative_to(root):
                raise ValueError(f"Backend input symlink points outside the checkout: {path}")
        if entry is not None:
            flag, mode, oid = entry
            if mode == "160000":
                raise ValueError(f"Cannot verify a backend input inside a Git submodule: {name}")
        # Git's index fast path omits content for dirty entries, filters and
        # entries that Git was explicitly told to leave unchecked.
        hidden = entry is not None and (flag.islower() or flag == "S")
        if entry is not None and mode != "120000" and file_mode.stdout == b"false\n":
            try:
                executable = bool(path.lstat().st_mode & stat.S_IXUSR)
            except (FileNotFoundError, NotADirectoryError):
                pass  # Git reports removed entries as dirty.
            else:
                if executable != (mode == "100755"):
                    git.unstaged.add(name)
        if entry is None or hidden or mode == "120000" or name in git.unstaged or name in transformed:
            same = worktree_blob(path, algorithm)
            if hidden:
                normalized = same[1] if same else None
                if same and same[0] == mode and mode != "120000":
                    normalized = run_filtered(root, "hash-object", f"--path={name}", "--", name).decode().strip()
                if same is None or same[0] != mode or normalized != oid:
                    git.unstaged.add(name)
            if same is None:
                continue
            mode, oid = same
        if mode == "120000" or (name in explicit and path.resolve(strict=True) != path):
            target, links = worktree_links(root, path)
            relative_target = target.relative_to(root).as_posix()
            target_identity = worktree_blob(target, algorithm)
            files[name] = json_digest([mode, oid, links, relative_target, target_identity])
            links_by_file[name] = {*links, relative_target}
            if mode != "120000":
                # Explicit inputs also fingerprint symlinks in parent directories.
                explicit_base_keys[name] = f"{mode}:{oid}"
        else:
            files[name] = f"{mode}:{oid}"
    return WorktreeInputs(git, files, links_by_file, uses_path, explicit_base_keys)


def backend_inputs(
    root: Path, *, output: Path, all_gates: bool = False, run_filtered: GitCommand = git_bytes,
    extra_files: tuple[str, ...] = (), index: GitIndex | None = None,
    on_snapshot: Callable[[WorktreeInputs], None] | None = None, diff_paths: set[str] | None = None,
) -> BackendInputs:
    def uses_path(name: str) -> bool:
        return backend_uses_path(name) or all_gates and not personal_dotenv(name)

    git = read_git_inputs(root, run_filtered, index=index, diff_paths=diff_paths)
    snapshot = worktree_inputs(root, git, output, uses_path, run_filtered, extra_files=extra_files)
    if on_snapshot is not None:
        # The file identities are usable even if the new baseline cannot be parsed.
        on_snapshot(snapshot)

    baseline = root / TEST_IMPORT_BASELINE
    imports = json.loads(baseline.read_text())
    if not isinstance(imports, list) or any(not isinstance(item, str) or item.count(":") != 2 for item in imports):
        raise ValueError(f"Invalid test-case import baseline: {TEST_IMPORT_BASELINE}")
    imported = {item.split(":")[1].replace(".", "/") + ".py" for item in imports}
    return BackendInputs(snapshot.git, snapshot.files, snapshot.links_by_file, backend_uses_path,
                         snapshot.explicit_base_keys, imported | SUBPROCESS_CASES)


def json_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checkout_argument(root: Path, value: str) -> str:
    prefix = f"{root}/"
    if value.startswith(prefix):
        return "$CHECKOUT/" + value[len(prefix):]
    return "$CHECKOUT" if value == str(root) else value


def metadata_identity(path: Path, *, follow_symlinks: bool = True) -> list[int]:
    observed = path.stat(follow_symlinks=follow_symlinks)
    return stat_identity(observed)


def stat_identity(observed: os.stat_result) -> list[int]:
    return [observed.st_dev, observed.st_ino, observed.st_mode, observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns]


def python_package_directories() -> set[Path]:
    directories = {Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")}
    if site.ENABLE_USER_SITE:
        directories.add(Path(site.getusersitepackages()))
    return directories


def backend_node_tools(base: Path) -> list[Path]:
    """The hook fixtures run Vitest and the contract generator, including their installed imports."""
    pending = {base / "vitest", base / "openapi-typescript", base / "parse5"}
    seen: set[Path] = set()
    paths = [base / ".bin/openapi-typescript", base / ".bin/vitest"]
    while pending:
        package = pending.pop()
        if package in seen or not package.exists():
            continue
        seen.add(package)
        if package.parent == base or package.parent.parent == base:
            paths.append(package)
        manifest = package / "package.json"
        if manifest.is_file():
            info = json.loads(manifest.read_bytes())
            # Nested packages are already scanned with their parent but
            # their own dependencies can be hoisted to the installation root.
            nested = package / "node_modules"
            for key in ("dependencies", "optionalDependencies", "peerDependencies"):
                pending.update(base / name for name in info.get(key, {}))
                if nested.is_dir():
                    pending.update(nested / name for name in info.get(key, {}))
    return sorted(path for path in paths if path.exists())


def frontend_installation_metadata(root: Path, *, backend: bool = False) -> dict[str, Any] | None:
    base = (root / FRONTEND_INSTALLATION).resolve()
    if not base.is_dir():
        return None
    info = base.stat()
    # An in-place edit of an installed module leaves its parent directory
    # unchanged. Observe the files themselves, including linked packages.
    digest = hashlib.sha256()
    visited = {(info.st_dev, info.st_ino)}

    def observe(entry: Path | os.DirEntry[str]) -> None:
        observed = entry.stat(follow_symlinks=False)
        digest.update(os.fsencode(entry.name) + b"\0")
        digest.update(str(stat_identity(observed)).encode())
        if stat.S_ISLNK(observed.st_mode):
            entry = Path(entry).resolve()
            digest.update(os.fsencode(entry) + b"\0")
            try:
                observed = entry.stat()
            except FileNotFoundError:
                return
            digest.update(str(stat_identity(observed)).encode())
        identity = observed.st_dev, observed.st_ino
        if stat.S_ISDIR(observed.st_mode) and identity not in visited:
            visited.add(identity)
            with os.scandir(entry) as children:
                for child in sorted(children, key=lambda item: item.name):
                    observe(child)
            digest.update(b"\0")

    for package in backend_node_tools(base) if backend else sorted(base.iterdir()):
        if package.name not in {".vite", ".vite-temp"}:
            digest.update(os.fsencode(package.relative_to(base)) + b"\0")
            observe(package)
    return {"path": str(base), "directory": [info.st_dev, info.st_ino, info.st_mode], "entries": digest.hexdigest()}


@cache
def git_local_variables() -> frozenset[str]:
    return frozenset(subprocess.check_output(["git", "rev-parse", "--local-env-vars"], text=True,
                                             env=probe_environment()).splitlines())


def without_git_context(environment: dict[str, str]) -> dict[str, str]:
    local = git_local_variables()
    return {name: value for name, value in environment.items()
            if name not in local and name not in {"GIT_EDITOR", "GIT_PAGER"}
            and not name.startswith(("GIT_CONFIG_", "GIT_AUTHOR_", "GIT_COMMITTER_"))}


def formal_backend_environment(root: Path) -> dict[str, str]:
    environment = without_git_context(probe_environment())
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    environment.update(PYTHONPATH=os.pathsep.join(map(str, (root / "scripts/pytest_worker", root))),
                       OCTOPUS_FORMAL_PYTEST_ROOT=str(root))
    search = os.get_exec_path(environment)
    environment["PATH"] = fixture_search_path(search)
    for name in tuple(environment):
        if (name.lower().endswith("_proxy") or name.startswith(("LC_", "OCTOPUS_MCP_BEARER_", "UVICORN_"))
                or name in {"LANGUAGE", "OCTOPUS_VITEST_OUTPUT", "OCTOPUS_VITEST_EVIDENCE_DIR",
                            "WEB_CONCURRENCY", "INVOCATION_ID"}):
            del environment[name]
    # Offline tests supply their own proxy fixtures. A live retry can change
    # the host route without changing the environment of any pytest child.
    environment.update(LANG="C.UTF-8", LC_ALL="C.UTF-8")
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_GLOBAL=os.devnull,
                       OCTOPUS_ENV_FILE=os.devnull,
                       GIT_TEMPLATE_DIR=str(Path(__file__).resolve().with_name("git-test-template")))
    # Git exports its default exec path when invoking a hook. Capture the
    # effective path in standalone runs too, including explicit overrides.
    if "GIT_EXEC_PATH" not in environment:
        environment["GIT_EXEC_PATH"] = git_exec_path()
    return environment


def fixture_search_path(search: list[str]) -> str:
    # Standard system paths may be aliases. Custom paths keep their launch
    # spelling because tools such as Python use it to locate their environment.
    aliases = {entry: str(Path(entry).resolve()) for entry in SYSTEM_PATH}
    system = tuple(dict.fromkeys(aliases.values()))
    absolute = (str(Path(entry).absolute()) for entry in search)
    caller = dict.fromkeys(aliases.get(entry, entry) for entry in absolute)
    retained = dict.fromkeys(
        entry for entry in caller if entry in system or any(shutil.which(name, path=entry) for name in BACKEND_TOOLS)
    ) | dict.fromkeys(system)
    custom = sorted(retained.keys() - set(system))
    precedence: dict[str, set[str]] = {directory: set() for directory in (*custom, *system)}
    locations: dict[str, list[str]] = {}
    try:
        for directory in retained:
            try:
                for name in os.listdir(directory):
                    locations.setdefault(name, []).append(directory)
            except (FileNotFoundError, NotADirectoryError):
                continue
    except PermissionError:
        # An execute-only directory can participate in lookup without being listable.
        return os.pathsep.join(retained)
    # Only collisions constrain PATH. A missing shebang interpreter can
    # make launch fall through to a later executable with the same name.
    for name, directories in locations.items():
        if len(directories) > 1:
            matches = (d for d in directories if shutil.which(name, path=d))
            for earlier, later in pairwise(matches):
                precedence[later].add(earlier)
    ordered = TopologicalSorter({directory: sorted(before) for directory, before in precedence.items()})
    return os.pathsep.join(ordered.static_order())


@cache
def git_exec_path() -> str:
    return subprocess.check_output(["git", "--exec-path"], text=True, env=probe_environment()).rstrip("\n")


@dataclass
class ToolSearch:
    """Resolve executable launches, shebangs, shell forwarding and venv config."""

    base: Path
    search: list[Path]
    verified: bool = True

    def candidates(self, name: str, chain: tuple[Path, ...] = ()) -> list[dict[str, Any]]:
        directories = [Path()] if "/" in name else self.search
        return [entry for directory in directories if (entry := self.launch(directory / name, chain))]

    def _shell_forwards(self, script: Path, chain: tuple[Path, ...]) -> list[dict[str, Any]]:
        forwards: list[dict[str, Any]] = []
        meta_chars = "$`*?[];|&~()<>"
        try:
            with script.open("rb") as stream:
                body = stream.read(8193)
        except OSError:
            self.verified = False
            return forwards
        if len(body) > 8192 or b"\0" in body:
            self.verified = False
            return forwards
        lines = body.decode("utf-8", errors="surrogateescape").splitlines()
        for raw_line in lines:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            has_exec_word = re.search(r"\bexec\b", stripped) is not None
            if not re.match(r"exec(?:\s|$)", stripped):
                if has_exec_word:
                    # Compound, env-prefixed, or quoted exec cannot be statically verified.
                    self.verified = False
                    return forwards
                continue
            if stripped.endswith("\\"):
                self.verified = False
                return forwards
            try:
                tokens = shlex.split(stripped, comments=True)
            except ValueError:
                self.verified = False
                return forwards
            if not tokens or tokens[0] != "exec":
                self.verified = False
                return forwards
            idx = 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-a":
                    idx += 2
                    continue
                if tok in {"-c", "-l"}:
                    idx += 1
                    continue
                break
            if idx >= len(tokens):
                continue
            cmd = tokens[idx]
            if any(ch in cmd for ch in meta_chars):
                self.verified = False
                return forwards
            resolved = self.candidates(cmd, chain)
            if Path(cmd).name == "env" or any(Path(item["target"][0]).name == "env" for item in resolved):
                self.verified = False
                return forwards
            record: dict[str, Any] = {"command": cmd, "targets": resolved}
            cmd_is_shell = Path(cmd).name in {"sh", "dash", "bash"} or any(
                Path(item["target"][0]).name in {"sh", "dash", "bash"} for item in resolved
            )
            sources: list[dict[str, Any]] = []
            args = tokens[idx + 1:]
            seen_script = False
            for arg in args:
                if arg.startswith("-") or arg == "$@":
                    continue
                if any(ch in arg for ch in meta_chars):
                    if cmd_is_shell and not seen_script:
                        self.verified = False
                        return forwards
                    continue
                arg_path = Path(arg)
                candidate = (
                    arg_path if arg_path.is_absolute()
                    else (self.base / arg_path if (self.base / arg_path).is_file() else script.parent / arg_path)
                )
                if candidate.is_file():
                    info = self.launch(candidate, chain, shell_input=True)
                    if info is not None:
                        sources.append(info)
                        target_path = Path(info["target"][0])
                        if cmd_is_shell and not seen_script:
                            seen_script = True
                            if target_path in chain or len(chain) >= 8:
                                self.verified = False
                                return forwards
                            record["forwards"] = self._shell_forwards(target_path, (*chain, target_path))
                elif cmd_is_shell and not seen_script:
                    self.verified = False
                    return forwards
            if cmd_is_shell and not seen_script:
                self.verified = False
                return forwards
            if sources:
                record["sources"] = sources
            forwards.append(record)
        return forwards

    def launch(self, command: Path, chain: tuple[Path, ...] = (), *, shell_input: bool = False) -> dict[str, Any] | None:
        path = command if command.is_absolute() else self.base / command
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            self.verified = False
            return None
        if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK if shell_input else os.X_OK):
            return None
        try:
            target = path.resolve(strict=True)
            entry: dict[str, Any] = {
                "launch": [str(path), metadata_identity(path, follow_symlinks=False)],
                "target": [str(target), metadata_identity(target)],
            }
            venv_cfg = {
                str(config): [metadata_identity(config), file_digest(config)]
                for parent in (path.parent, path.parent.parent)
                if (config := parent / "pyvenv.cfg").is_file()
            }
            if venv_cfg:
                entry["venv"] = venv_cfg
            if shell_input:
                return entry
            if target in chain or len(chain) >= 8:
                self.verified = False
                return entry
            with path.open("rb") as stream:
                header = stream.readline(256)
            if header.startswith(b"\x7fELF"):
                return entry
            if not header.startswith(b"#!") or len(header) == 256 or b"\0" in header:
                self.verified = False
                return entry
            fields = re.split(rb"[ \t]+", header[2:].rstrip(b"\n").strip(b" \t"), maxsplit=1)
            if not fields[0]:
                self.verified = False
                return entry
            interpreter = Path(os.fsdecode(fields[0]))
            next_chain = (*chain, target)
            target_info = self.launch(interpreter, next_chain)
            entry["interpreter"] = target_info
            if not target_info:
                return entry
            resolved = Path(target_info["target"][0])
            if interpreter.name == "env" or resolved.name == "env":
                if len(fields) == 2 and re.fullmatch(rb"[a-zA-Z0-9_./+][a-zA-Z0-9_./+-]*", fields[1]):
                    cmd_name = os.fsdecode(fields[1])
                    entry["command"] = self.candidates(cmd_name, next_chain)
                    if Path(cmd_name).name in {"sh", "dash", "bash"}:
                        entry["forwards"] = self._shell_forwards(target, next_chain)
                else:
                    self.verified = False
            elif len(fields) == 2:
                if resolved.name in {"sh", "dash", "bash"} and not fields[1].startswith((b"-", b"+")):
                    source_path = Path(os.fsdecode(fields[1]))
                    source_info = self.launch(source_path, shell_input=True)
                    entry["source"] = source_info
                    if source_info is None:
                        self.verified = False
                    else:
                        entry["forwards"] = self._shell_forwards(Path(source_info["target"][0]), next_chain)
                else:
                    self.verified = False
            elif resolved.name in {"sh", "dash", "bash"}:
                entry["forwards"] = self._shell_forwards(target, next_chain)
        except (OSError, RuntimeError, ValueError):
            self.verified = False
            return None
        return entry


def venv_installation_metadata(root: Path) -> dict[str, Any] | None:
    """Fingerprint pyvenv.cfg plus top-level site-packages entries, symlinks and dist-info METADATA."""
    venv = root / ".venv"
    if not venv.exists():
        return None
    resolved = venv.resolve()
    cfg = resolved / "pyvenv.cfg"
    cfg_info = [metadata_identity(cfg), file_digest(cfg)] if cfg.is_file() else None
    lib_dirs: list[Path] = []
    lib = resolved / "lib"
    if lib.is_dir():
        lib_dirs.append(lib)
    lib64 = resolved / "lib64"
    if lib64.is_dir() and not (lib.is_dir() and os.path.samefile(lib, lib64)):
        lib_dirs.append(lib64)
    # Keep scanning top-level (plus symlink targets and METADATA contents) so
    # formal_inputs() avoids walking tens of thousands of .py/.pyc files per check.
    site_packages: dict[str, str] = {}
    for base in lib_dirs:
        for directory in sorted(base.glob("python*/site-packages")):
            if not directory.is_dir():
                continue
            digest = hashlib.sha256()
            digest.update(str(metadata_identity(directory)).encode())
            with os.scandir(directory) as children:
                for child in sorted(children, key=lambda item: item.name):
                    observed = child.stat(follow_symlinks=False)
                    digest.update(os.fsencode(child.name) + b"\0")
                    digest.update(str(stat_identity(observed)).encode())
                    if stat.S_ISLNK(observed.st_mode):
                        digest.update(os.fsencode(os.readlink(child.path)) + b"\0")
                        try:
                            digest.update(str(metadata_identity(Path(child.path), follow_symlinks=True)).encode())
                        except OSError:
                            digest.update(b"dangling\0")
                    elif child.name.endswith(".dist-info") and stat.S_ISDIR(observed.st_mode):
                        meta = Path(child.path) / "METADATA"
                        if meta.is_file():
                            digest.update(file_digest(meta).encode())
            site_packages[str(directory.relative_to(resolved))] = digest.hexdigest()
    return {
        "path": str(resolved),
        "pyvenv_cfg": cfg_info,
        "site_packages": site_packages,
    }


def backend_environment(root: Path, child_environment: dict[str, str], python: dict[str, Any]) -> dict[str, Any]:
    executable = Path(python["executable"]).resolve(strict=True)
    configuration = subprocess.run(
        ["git", "config", "--null", "--includes", "--get-regexp", r"^(core|filter|extensions|index|splitindex)\."],
        cwd=root, env=child_environment,
        capture_output=True, timeout=10,
    )
    if configuration.returncode not in (0, 1):
        raise ValueError("Cannot verify the checkout's effective Git configuration")
    # Raw values may contain credentials. Include their comparable identity only.
    variables = {
        name: json_digest(checkout_argument(root, value))
        for name, value in child_environment.items()
        if name not in {"OCTOPUS_TARGETED_CHECK_DIR", "OCTOPUS_PYTEST_OUTPUT", "OCTOPUS_PYTEST_WORKER_EVIDENCE",
                        "OCTOPUS_PYTEST_WORKER_EVENTS", "PYTEST_CURRENT_TEST"}
        and (name.lower() != "octopus_env_file" or name == "OCTOPUS_ENV_FILE")
        and (name.lower().startswith("octopus_")
             or name.startswith(("PYTHON", "PYTEST", "MYPY", "LC_", "XDG_", "LD_", "GIT_"))
             or name in {"PATH", "HOME", "TZ", "LANG", "CI", "NODE_OPTIONS", "MCP_TIMEOUT"})
    }
    search = [root / directory for directory in os.get_exec_path(child_environment)]
    tool_search = ToolSearch(root, search)
    fixture_tools = {name: tool_search.candidates(name) for name in BACKEND_TOOLS}
    entrypoints = {}
    for name in ("pytest", "mypy"):
        entry = root / ".venv/bin" / name
        if entry.is_file():
            resolved = entry.resolve(strict=True)
            entrypoints[name] = {
                "resolved": [str(resolved), file_digest(resolved)],
                "launch": tool_search.launch(entry),
            }
    venv_python = root / ".venv/bin/python"
    python_launch = tool_search.launch(venv_python) if venv_python.is_file() else None
    if not tool_search.verified:
        raise ValueError("Cannot verify backend tool executable target")
    directories = (set(map(Path, python["package_directories"])) if "package_directories" in python
                   else python_package_directories())
    python_install = {str(base): metadata_identity(base) for base in sorted(directories)
                      if base.is_dir()}
    return {
        "python": {**python, "executable": [str(executable), file_digest(executable)],
                   "prefix": str(Path(python["prefix"]).resolve()),
                   "launch": python_launch},
        "entrypoints": entrypoints, "installed_python": python_install,
        "venv": venv_installation_metadata(root),
        "installed_frontend": frontend_installation_metadata(root, backend=True),
        "git_configuration": hashlib.sha256(configuration.stdout).hexdigest(),
        "storage": formal_storage(),
        # The outer interpreter imports the runner before pytest's checkout fence is installed.
        "runner_pythonpath": json_digest(os.environ.get("PYTHONPATH")),
        "cpu_affinity_count": len(os.sched_getaffinity(0)), "variables": variables, "tools": fixture_tools,
        # Settings lowercases keys and uses the last spelling.
        "settings_precedence": {name.lower(): name for name in variables if name.lower().startswith("octopus_")},
    }
