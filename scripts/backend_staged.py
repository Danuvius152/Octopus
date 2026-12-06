"""Execute or claim the backend gate for the index offered to pre-commit."""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .backend_inputs import (
    AUTHENTICATOR,
    FRONTEND_INSTALLATION,
    INSTALLED_DEPENDENCY_ROOTS,
    ROOT_CONFIGS,
    STAGED_FRONTEND_ORIGIN,
    FrontendSourcePaths,
    authenticator_digest,
    backend_environment,
    backend_uses_path,
    checkout_argument,
    file_digest,
    file_identity,
    frontend_installation_entries,
    frontend_source_paths,
    git_file_identity,
    ignored_source_path,
    input_snapshot,
    installed_dependency_path,
    json_digest,
    settings_dotenv,
    settings_identity,
    settings_path_identity,
    without_git_context,
)
from .backend_reuse import EVIDENCE_ERRORS, original_backend_artifacts
from .check_runner import (
    GateChildren,
    Interrupted,
    environment_identity,
    verified_backend_pass,
)
from .staged_source import (
    copy_commit_tree,
    normalize_linux_root,
    relocate_link,
    staged_tree,
    tree_entries,
)

GitEntry = tuple[bytes, str]
GitFiles = dict[str, GitEntry]


class OutsideCheckoutLink(ValueError):
    """The selected link leaves the staged checkout."""


def changed_paths(
    root: Path, before: str, after: str, settings_path: Path, plugins: frozenset[str] = frozenset(),
) -> list[str]:
    if before == after:
        return []
    settings_name = settings_path.relative_to(root).as_posix() if settings_path.is_relative_to(root) else None
    raw = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", before, after], cwd=root)
    names = [os.fsdecode(path) for path in raw.split(b"\0") if path]
    relevant = [name for name in names if name == settings_name or name in plugins or backend_uses_path(name)]
    if relevant or not names:
        return relevant
    inventory = subprocess.check_output(["git", "ls-tree", "-rz", after], cwd=root)
    links = [os.fsdecode(entry.split(b"\t", 1)[1]) for entry in inventory.split(b"\0") if entry.startswith(b"120000 ")]
    links = [name for name in links if name == settings_name or name in plugins or backend_uses_path(name)]
    local_link = settings_path.resolve() != settings_path
    if links or local_link:
        previous, current = git_files(root, before), git_files(root, after)
        if any(link_changed(root, previous, current, name) for name in links):
            return names
        owned = previous.keys() | current.keys()
        if local_link and uses_local_dotenv(root, owned, settings_name):
            source = resolved_git_dotenv(root, settings_path, owned)
            dependencies: set[str] = set()
            if source is not None:
                for files in (previous, current):
                    _, paths = source.project(root, files, owned)
                    dependencies.update(paths)
            if settings_name is not None and not installed_dependency_path(settings_name):
                expected = project_local_dotenv(root, current, owned, settings_name)
                original = project_local_dotenv(root, previous, owned, settings_name)
                dependencies |= original.git_paths | expected.git_paths
            return [name for name in names if name in dependencies]
    return []


def git_files(root: Path, tree: str) -> GitFiles:
    return {
        path: (mode, os.fsdecode(blob) if mode == b"120000" else hashlib.sha256(blob).hexdigest())
        for path, mode, blob in tree_entries(root, tree)
    }


def ignored_by_git(root: Path, name: str) -> bool:
    return subprocess.run(["git", "check-ignore", "-q", "--no-index", "--", name], cwd=root).returncode == 0


def uses_local_dotenv(root: Path, owned: set[str], name: str | None) -> bool:
    if name is None:
        return True
    if name in owned:
        return False
    if installed_dependency_path(name):
        return True
    return (name == ".env" or (name not in ROOT_CONFIGS and not ignored_source_path(name))) and ignored_by_git(root, name)


def git_identity(
    root: Path, files: GitFiles, name: str, *, entry: Callable[[str], GitEntry] | None = None,
) -> list[Any]:
    read_entry = entry if entry is not None else lambda path: files.get(path, (b"", ""))
    mode, data = read_entry(name)
    if not mode:
        raise KeyError(name)
    if mode in {b"100644", b"100755"}:
        return ["file", mode == b"100755", data]
    if mode != b"120000":
        raise ValueError("unsupported Git entry type")
    target, target_mode, content = resolve_git_file(root, files, name, read_entry)
    return ["link", checkout_argument(root, normalize_linux_root(data)), target, target_mode == b"100755", content]


def resolve_git_file(
    root: Path, files: GitFiles, name: str, read_entry: Callable[[str], GitEntry],
) -> tuple[str, bytes, str]:
    directories = {path.as_posix() for entry in files for path in PurePosixPath(entry).parents}
    pending = deque(name.split("/"))
    prefix: list[str] = []
    followed = 0
    while pending:
        component = pending.popleft()
        if component in {"", "."}:
            continue
        if component == "..":
            if not prefix:
                raise OutsideCheckoutLink("staged symlink resolves outside the checkout")
            prefix.pop()
            continue
        target = "/".join([*prefix, component])
        if target in directories:
            prefix.append(component)
            continue
        target_mode, content = read_entry(target)
        if target_mode == b"040000":
            prefix.append(component)
            continue
        if target_mode in {b"100644", b"100755"} and not pending:
            return target, target_mode, content
        if target_mode != b"120000" or not content or followed == 40:
            break
        followed += 1
        if content.startswith("/"):
            content = normalize_linux_root(content)
            if not content.startswith(f"{root}/"):
                raise OutsideCheckoutLink("staged symlink resolves outside the checkout")
            content = content.removeprefix(f"{root}/")
            prefix.clear()
        pending.extendleft(reversed(content.split("/")))
    raise ValueError("staged symlink does not resolve to a staged regular file")


def link_changed(root: Path, before: GitFiles, after: GitFiles, name: str) -> bool:
    try:
        return git_identity(root, before, name) != git_identity(root, after, name)
    except (KeyError, ValueError):
        return True


def local_dotenv_entry(path: Path) -> GitEntry:
    if path.parent.resolve() != path.parent:
        raise FileNotFoundError(path)
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return b"120000", os.readlink(path)
    if stat.S_ISDIR(mode):
        return b"040000", ""
    if stat.S_ISREG(mode):
        return (b"100755" if mode & stat.S_IXUSR else b"100644"), file_digest(path)
    raise ValueError(f"Unsupported local dotenv input: {path}")


@dataclass(frozen=True)
class LocalDotenv:
    identity: list[Any] | None
    files: GitFiles
    git_paths: frozenset[str]
    outside: bool = False


def project_local_dotenv(root: Path, files: GitFiles, owned: set[str], name: str) -> LocalDotenv:
    local: GitFiles = {}
    git_paths: set[str] = set()

    def entry(path: str) -> GitEntry:
        if path in owned:
            git_paths.add(path)
            if path not in files:
                raise FileNotFoundError(path)
            return files[path]
        identity = local_dotenv_entry(root / path)
        if identity[0] != b"040000":
            if not ignored_by_git(root, path):
                raise FileNotFoundError(path)
            local[path] = identity
        return identity

    try:
        identity = git_identity(root, files, name, entry=entry)
    except FileNotFoundError:
        identity = None
    except OutsideCheckoutLink:
        return LocalDotenv(None, local, frozenset(git_paths), outside=True)
    return LocalDotenv(identity, local, frozenset(git_paths))


@dataclass(frozen=True)
class GitDotenvRoute:
    entry: str
    path: str

    def project(
        self, root: Path, files: GitFiles, owned: set[str],
    ) -> tuple[tuple[str, bytes, str] | None, frozenset[str]]:
        dependencies = {self.entry}

        def read_entry(name: str) -> GitEntry:
            if name in owned:
                dependencies.add(name)
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        try:
            return resolve_git_file(root, files, self.path, read_entry), frozenset(dependencies)
        except FileNotFoundError:
            return None, frozenset(dependencies)


def resolved_git_dotenv(root: Path, path: Path, owned: set[str]) -> GitDotenvRoute | None:
    # Observe only the ambient part of the route. The first Git-managed
    # entry, including a symlink or deletion, belongs to the staged tree.
    prefix = Path(normalize_linux_root(path.anchor))
    pending = deque(path.parts[1:])
    followed = 0
    while pending:
        component = pending.popleft()
        if component == "..":
            prefix = prefix.parent
            continue
        candidate = prefix / component
        if candidate.is_relative_to(root):
            name = candidate.relative_to(root).as_posix()
            if name in owned:
                return GitDotenvRoute(name, PurePosixPath(name, *pending).as_posix())
        try:
            mode = candidate.lstat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(mode):
            followed += 1
            if followed > 40:
                raise ValueError(f"Cannot resolve local dotenv symlink: {path}")
            link = Path(normalize_linux_root(os.readlink(candidate)))
            if link.is_absolute():
                prefix = Path(link.anchor)
            pending.extendleft(reversed(link.parts[1:] if link.is_absolute() else link.parts))
        elif stat.S_ISDIR(mode):
            prefix = candidate
        else:
            return None
    return None


@dataclass(frozen=True)
class CommitSettings:
    path: Path
    name: str | None
    local: bool
    expected: list[Any] | None
    local_before: list[Any] | None = None
    local_files: GitFiles = field(default_factory=dict)
    git_paths: frozenset[str] = frozenset()
    target: str | None = None
    staged_selector: str | None = None
    git_route: GitDotenvRoute | None = None

    @classmethod
    def read(cls, root: Path, tree: str, files: GitFiles, head: str, name: str | None) -> CommitSettings:
        path = Path(os.path.abspath(settings_dotenv(root)))
        expected: list[Any] | None
        if name is not None and name in files:
            identity = git_identity(root, files, name)
            target = identity[2] if identity[0] == "link" else name
            expected = cls.resolved_identity(root, tree, files, target, identity)
            return cls(path, name, False, expected)
        previous = subprocess.check_output(["git", "ls-tree", "-rz", "--name-only", head], cwd=root)
        owned = files.keys() | {os.fsdecode(entry) for entry in previous.split(b"\0") if entry}
        if not uses_local_dotenv(root, owned, name):
            return cls(path, name, False, None)

        observed = cls.local_identity(root, settings_identity(root))
        link = (project_local_dotenv(root, files, owned, name)
                if name is not None and not installed_dependency_path(name) else LocalDotenv(None, {}, frozenset(), outside=True))
        if link.outside:
            source = resolved_git_dotenv(root, path, owned)
            if source is not None:
                projected, paths = source.project(root, files, owned)
                expected = None
                selector = source.path
                if projected is not None:
                    selector, mode, digest = projected
                    expected = cls.resolved_identity(root, tree, files, selector, ["file", mode == b"100755", digest])
                    expected[0] = checkout_argument(root, str(root / selector))
                return cls(path, name, True, expected, observed, link.files,
                           link.git_paths | paths, staged_selector=selector, git_route=source)
            return cls(path, name, True, cls.git_settings_identity(root, observed), observed, link.files, link.git_paths)
        assert name is not None
        target = link.identity[2] if link.identity and link.identity[0] == "link" else name
        staged_settings = cls.resolved_identity(root, tree, files, target, link.identity) if link.identity else None
        return cls(path, name, True, staged_settings, observed, link.files, link.git_paths, target)

    @staticmethod
    def resolved_identity(root: Path, tree: str, files: GitFiles, target: str, identity: list[Any]) -> list[Any]:
        from dotenv import dotenv_values

        if target in files:
            blob = subprocess.check_output(["git", "cat-file", "blob", f"{tree}:{target}"], cwd=root)
        else:
            blob = (root / target).read_bytes()
        values = dotenv_values(stream=io.StringIO(blob.decode("utf-8"), newline=None))
        return [settings_path_identity(root), identity, json_digest(values)]

    @staticmethod
    def local_identity(checkout: Path, observed: list[Any] | None) -> list[Any] | None:
        if observed is None or observed[1][0] != "link":
            return observed
        path, identity, values = observed
        kind, mode, link, *target = identity
        return [path, [kind, mode, checkout_argument(checkout, normalize_linux_root(link)), *target], values]

    @staticmethod
    def git_settings_identity(checkout: Path, observed: list[Any] | None) -> list[Any] | None:
        if observed is None:
            return None
        path, identity, values = observed
        return [path, git_file_identity(identity, checkout), values]

    def differences(self, checkout: Path, files: dict[str, Any]) -> dict[str, str]:
        observed = self.git_settings_identity(checkout, files.get("@settings-dotenv"))
        expected = self.expected
        if (self.local and self.name is not None and self.staged_selector is None and not installed_dependency_path(self.name)
                and observed is not None and expected is not None):
            path, identity, values = observed
            expected_path, expected_identity, expected_values = expected
            if self.target is not None:
                if self.target in self.git_paths or installed_dependency_path(self.target):
                    relative = os.path.relpath(self.target, Path(self.name).parent)
                    allowed = {relative, f"$CHECKOUT/{self.target}"}
                    if identity[0] != "link" or identity[2] != self.target or os.path.normpath(identity[1]) not in allowed:
                        return {self.name: "selected dotenv target differs from the checked candidate"}
                elif identity[0] != "file":
                    return {self.name: "local dotenv values were not isolated at the selected path"}
            elif expected_identity[0] == "link" and (identity[0] != "link" or identity[2] != expected_identity[2]):
                return {self.name: "selected dotenv target differs from the checked candidate"}
            # The checkout aliases repository and installed destinations. A
            # purely local config is copied at the selected name only.
            observed = [path, identity[-2:], values]
            expected = [expected_path, expected_identity[-2:], expected_values]
        if observed == expected:
            return {}
        reason = "local settings differ from the checked candidate" if self.local else "staged settings differ from the checked candidate"
        return {self.name or str(self.path): reason}

    def verify_local(self, root: Path) -> None:
        if self.local and self.local_identity(root, settings_identity(root)) != self.local_before:
            raise ValueError(f"Local settings input {self.path} changed during backend verification")
        if self.git_route is not None and resolved_git_dotenv(root, self.path, set(self.git_paths)) != self.git_route:
            raise ValueError(f"Local settings target {self.path} changed during backend verification")
        for name, identity in self.local_files.items():
            if local_dotenv_entry(root / name) != identity:
                raise ValueError(f"Local settings input {name} changed during backend verification")

    def materialize(self, root: Path, snapshot: Path) -> None:
        if (not self.local or self.name is None or self.expected is None or self.staged_selector is not None
                or installed_dependency_path(self.name)):
            return
        self.verify_local(root)
        destination = snapshot / self.name
        if destination.exists() or destination.is_symlink() or not destination.parent.resolve().is_relative_to(snapshot):
            raise ValueError(f"Local settings input {self.name} conflicts with the staged checkout")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if self.target is None:
            destination.symlink_to(self.path.resolve(strict=True))
        elif self.target in self.git_paths or installed_dependency_path(self.target):
            destination.symlink_to(os.path.relpath(snapshot / self.target, destination.parent))
        else:
            shutil.copy2(root / self.target, destination)


def index_mismatches(
    root: Path, staged: GitFiles, candidate: dict[str, Any], settings: CommitSettings, checkout: Path,
    plugins: frozenset[str] = frozenset(),
) -> dict[str, str]:
    differences = settings.differences(checkout, candidate)
    for name in sorted(staged.keys() | candidate.keys()):
        if name == "@settings-dotenv" or (name == settings.name and settings.local and name not in plugins):
            continue
        if (name not in settings.git_paths and name not in settings.local_files
                and name != settings.name and name not in plugins and not backend_uses_path(name)):
            continue
        if name not in staged:
            differences[name] = "missing from the index"
        elif name not in candidate:
            differences[name] = "missing from the checked candidate"
        else:
            try:
                if git_identity(root, staged, name) != git_file_identity(candidate[name], checkout):
                    differences[name] = "staged contents, executable mode or symlink target differ"
            except ValueError as error:
                differences[name] = str(error)
    return differences


def reject_differences(differences: dict[str, str]) -> None:
    if differences:
        detail = "\n".join(f"  {name}: {reason}" for name, reason in differences.items())
        raise ValueError(f"Backend candidate does not match the Git index:\n{detail}")


def materialize_staged_checkout(root: Path, snapshot: Path, tree: str, settings: CommitSettings) -> Path | None:
    # Use an independent index with the same repository and installed
    # toolchain. Unlike a checkout, copying the blobs applies no Git filters.
    environment = without_git_context()
    subprocess.run(["git", "worktree", "add", "--detach", "--no-checkout", str(snapshot), "HEAD"],
                   cwd=root, env=environment, check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["git", "read-tree", tree], cwd=snapshot, env=environment, check=True, stdout=subprocess.DEVNULL)
    copy_commit_tree(root, snapshot, tree, relocate_links=True)
    frontend_origin = None
    for name in INSTALLED_DEPENDENCY_ROOTS:
        target = root / name
        mount = snapshot / name
        if Path(name) == FRONTEND_INSTALLATION and (owned := frontend_source_paths(snapshot)).files:
            if not mount.is_symlink() and mount.parent.is_dir() and not mount.parent.is_symlink():
                frontend_origin = target.resolve()
                copy_frontend_installation(frontend_origin, mount, owned)
            continue
        if target.is_dir() and not mount.exists() and not mount.is_symlink():
            mount.symlink_to(target.resolve(strict=True), target_is_directory=True)
    settings.materialize(root, snapshot)
    return frontend_origin


def copy_frontend_installation(origin: Path, mount: Path, owned: FrontendSourcePaths) -> None:
    # Copy the effective package tree so Node resolves imports from there,
    # including imports from installed packages into files supplied by Git.
    for relative, mode in frontend_installation_entries(origin, owned):
        source = origin / relative
        target = mount / relative
        if stat.S_ISDIR(mode):
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(mode):
                target.symlink_to(relocate_link(origin, mount, os.readlink(source)))
            elif stat.S_ISREG(mode):
                shutil.copy2(source, target)
            else:
                raise ValueError(f"Unsupported installed frontend entry: {source}")


def remove_staged_checkout(root: Path, snapshot: Path) -> None:
    if (snapshot / ".git").is_file():
        subprocess.run(["git", "worktree", "remove", "--force", str(snapshot)], cwd=root,
                       env=without_git_context(), check=True, stdout=subprocess.DEVNULL)


def execution_environment(
    root: Path, checkout: Path, frontend_origin: Path | None, settings: CommitSettings,
) -> dict[str, str]:
    environment = without_git_context()
    environment.pop(STAGED_FRONTEND_ORIGIN, None)
    if frontend_origin is not None:
        environment[STAGED_FRONTEND_ORIGIN] = str(frontend_origin)
    if root != checkout and settings.staged_selector is not None:
        environment["OCTOPUS_ENV_FILE"] = str(checkout / settings.staged_selector)
    elif root != checkout and (configured := environment.get("OCTOPUS_ENV_FILE")):
        path = Path(configured).expanduser()
        dotenv = Path(normalize_linux_root(os.path.abspath(root / path)))
        if path.is_absolute() and dotenv.is_relative_to(root):
            environment["OCTOPUS_ENV_FILE"] = str(checkout / dotenv.relative_to(root))
        elif not dotenv.is_relative_to(root):
            environment["OCTOPUS_ENV_FILE"] = str(dotenv)
    return environment


def claim_backend(
    root: Path, directory: Path, staged: GitFiles, settings: CommitSettings,
    confirm_index: Callable[[frozenset[str]], None],
) -> None:
    artifacts = frozenset(original_backend_artifacts(directory)) if directory.is_relative_to(root) else frozenset()
    working = input_snapshot(root, original_artifacts=artifacts)
    reject_differences({name: reason for name, reason in index_mismatches(root, staged, working["files"], settings, root).items()
                        if name in AUTHENTICATOR})
    verify_staged_pass(root, directory, staged, settings, working["authenticator"], confirm_index)


def verify_staged_pass(
    root: Path, directory: Path, staged: GitFiles, settings: CommitSettings, authenticator: str,
    confirm_index: Callable[[frozenset[str]], None], *, temporary_checkout: Path | None = None,
) -> None:
    with verified_backend_pass(root, directory, authenticator) as plan:
        candidate = plan.data["inputs"]["backend"]
        plugins = frozenset(plan.data["checkout_plugins"])
        checkout = Path(plan.data["collection"]["cwd"])
        reject_differences(index_mismatches(root, staged, candidate["files"], settings, checkout, plugins))
        if temporary_checkout is not None:
            remove_staged_checkout(root, temporary_checkout)
        dotenv_path = root / settings.staged_selector if settings.staged_selector is not None else None
        observed = backend_environment(root, environment_identity(root), dotenv_path=dotenv_path)
        expected = candidate["environment"]
        changed = sorted(name for name in observed.keys() | expected.keys() if observed.get(name) != expected.get(name))
        if changed:
            raise ValueError(f"Backend execution environment differs from the collected backend candidate: {', '.join(changed)}")
        confirm_index(plugins)
        settings.verify_local(root)
        current = {name: identity for name in AUTHENTICATOR if (identity := file_identity(root / name, root)) is not None}
        if authenticator_digest(root, current) != authenticator:
            raise ValueError("Backend authenticator changed during verification")


def execute_backend(
    root: Path, checkout: Path, output: Path, staged: GitFiles, settings: CommitSettings, authenticator: str,
    confirm_index: Callable[[frozenset[str]], None], owner: GateChildren, *, frontend_origin: Path | None = None,
) -> int:
    print("Verifying the staged backend candidate." if root != checkout else "Verifying the backend candidate.", flush=True)
    argv = [str(checkout / ".venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null",
            "-m", "scripts.check_runner", "--gate", "pytest", "--output", str(output)]
    result = owner.run_until_retired(argv, cwd=checkout, env=execution_environment(root, checkout, frontend_origin, settings))
    if result:
        return result
    verify_staged_pass(root, output, staged, settings, authenticator, confirm_index,
                       temporary_checkout=checkout if checkout != root else None)
    return 0


def staged_backend(root: Path, scratch: Path, output: Path | None, owner: GateChildren) -> int:
    index_copy = scratch / "index"
    tree = staged_tree(root, index_copy)
    head = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=root).decode().strip()
    path = Path(os.path.abspath(settings_dotenv(root)))
    settings_name = path.relative_to(root).as_posix() if path.is_relative_to(root) else None

    def confirm_index(plugins: frozenset[str] = frozenset(), *, reference: str = tree) -> None:
        if owner.pending:
            raise Interrupted(owner.pending)
        current = staged_tree(root, index_copy)
        if drift := changed_paths(root, reference, current, path, plugins):
            raise ValueError(f"Backend inputs changed in the index during verification: {', '.join(drift)}")

    if not changed_paths(root, head, tree, path):
        confirm_index(reference=head)
        print("No staged backend inputs.", flush=True)
        return 0
    staged = git_files(root, tree)
    settings = CommitSettings.read(root, tree, staged, head, settings_name)
    excluded = os.environ.get("LEFTHOOK_EXCLUDE", "").replace(",", " ").split()
    if "pytest" in excluded:
        evidence = os.environ.get("OCTOPUS_PYTEST_CLAIM")
        if not evidence:
            raise ValueError("Set OCTOPUS_PYTEST_CLAIM to a completed full backend evidence directory when excluding pytest")
        directory = Path(evidence).resolve()
        claim_backend(root, directory, staged, settings, confirm_index)
        print(f"Claimed the full backend pass from {directory}.", flush=True)
        return 0
    working = input_snapshot(root)
    differences = index_mismatches(root, staged, working["files"], settings, root)
    reject_differences({name: reason for name, reason in differences.items() if name in AUTHENTICATOR})
    if output is None:
        output = Path(tempfile.mkdtemp(prefix="octopus-check-")).resolve()
        output.rmdir()  # The runner creates and owns the new evidence directory.
    checkout = root
    frontend_origin = None
    if differences or working["issues"] or settings.staged_selector is not None:
        checkout = scratch / "source"
        frontend_origin = materialize_staged_checkout(root, checkout, tree, settings)
    return execute_backend(root, checkout, output, staged, settings, working["authenticator"], confirm_index, owner,
                           frontend_origin=frontend_origin)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    hook_output = os.environ.get("OCTOPUS_PYTEST_OUTPUT")
    parser.add_argument("--output", type=Path, default=Path(hook_output) if hook_output else None)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    try:
        output = args.output.resolve() if args.output else None
        if output is not None and output.is_relative_to(root):
            ignored = subprocess.run(["git", "check-ignore", "-q", str(output)], cwd=root).returncode
            if ignored:
                raise ValueError("Evidence must be outside the checkout or in a Git-ignored directory")
        scratch = Path(tempfile.mkdtemp(prefix="octopus-staged-")).resolve()
        snapshot = scratch / "source"
        owner = GateChildren(term_grace=12)
        try:
            with owner:
                return staged_backend(root, scratch, output, owner)
        finally:
            if owner.retirement_confirmed or not snapshot.exists():
                remove_staged_checkout(root, snapshot)
                shutil.rmtree(scratch)
            else:
                print(f"Retained the staged checkout pending backend retirement: {snapshot}", file=sys.stderr)
    except Interrupted as error:
        print("Backend verification interrupted.", file=sys.stderr)
        return 128 + error.signum
    except (*EVIDENCE_ERRORS, subprocess.SubprocessError) as error:
        print(f"Backend gate: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
