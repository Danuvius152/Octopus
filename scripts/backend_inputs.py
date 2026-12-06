"""Capture backend inputs and decide which modules consume a changed path."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import site
import stat
import subprocess
import sysconfig
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.request import getproxies

from .backend_pytest import test_owner
from .staged_source import normalize_linux_root

AUTHENTICATOR = (
    "scripts/backend_inputs.py", "scripts/backend_pytest.py", "scripts/backend_reuse.py",
    "scripts/backend_staged.py", "scripts/staged_source.py", "lefthook.yml",
    "scripts/check_runner.py", "scripts/check.sh", "scripts/toolchain-env.sh",
    "scripts/pytest_diagnostics.py", "scripts/pytest_evidence.py",
    "scripts/pytest_worker/octopus_pytest_worker.py", "scripts/pytest_worker/sitecustomize.py", "scripts/python_environment.py",
    "scripts/check_test_imports.py",
    "scripts/git-test-template/hooks/.gitkeep", "scripts/git-test-template/info/exclude",
)
FRONTEND_INSTALLATION = Path("web/node_modules")
STAGED_FRONTEND_ORIGIN = "OCTOPUS_STAGED_FRONTEND_ORIGIN"
INSTALLED_DEPENDENCY_ROOTS = (".venv", FRONTEND_INSTALLATION.as_posix())
IGNORED_INPUT_ROOTS = (
    "server", "scripts", "tests", "deploy", "web/dist", "web/src", "web/public", "web/e2e", "web/tests",
)
IGNORED_PYTHON_INPUTS = (
    ":(glob)**/*.py", ":(exclude,glob)**/.venv/**", ":(exclude,glob)**/node_modules/**",
)
ROOT_CONFIGS = (
    ".env", ".env.example", ".gitignore", "pyproject.toml", "constraints-python.txt", "constraints-wiki.txt",
    "setup.cfg", "tox.ini", "mypy.ini", ".mypy.ini", "pytest.ini", ".pytest.ini", "lefthook.yml",
    "conftest.py", "sitecustomize.py", "usercustomize.py",
)
PRIVATE_INPUTS = {
    # The ACP child/compaction/message readers, driver and model probes use
    # this codec. Core also launches the driver and exercises its bad envelope
    # retirement path. Module initialization is shared by profile registration.
    "server/harness/_agy_acp_codec.py": frozenset({"native-agy", "core"}),
}
SHARED_ROOTS = ("server", "tests", "scripts", "deploy", "web", "docs")
REBUILDABLE = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def json_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_identity(path: Path, root: Path | None) -> list[Any] | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISREG(info.st_mode):
        return ["file", mode, file_digest(path)]
    if not stat.S_ISLNK(info.st_mode):
        raise ValueError("expected a regular file")
    target = path.resolve(strict=True)
    if root is not None and not target.is_relative_to(root):
        raise ValueError("symlink target is outside the checkout")
    target_info = target.stat()
    if not stat.S_ISREG(target_info.st_mode):
        raise ValueError("symlink target is not a regular file")
    identity = target.relative_to(root) if root is not None else target
    return ["link", mode, os.readlink(path), str(identity), stat.S_IMODE(target_info.st_mode), file_digest(target)]


def git_paths(root: Path, *args: str) -> set[str]:
    raw = subprocess.check_output(["git", "ls-files", "-z", *args], cwd=root)
    return {os.fsdecode(path) for path in raw.split(b"\0") if path}


def installed_dependency_path(name: str) -> bool:
    return any(name == base or name.startswith(f"{base}/") for base in INSTALLED_DEPENDENCY_ROOTS)


def ignored_source_path(name: str) -> bool:
    path = PurePosixPath(name)
    is_python = path.suffix == ".py"
    return (
        not installed_dependency_path(name)
        and REBUILDABLE.isdisjoint(path.parts)
        and ("test-results" not in path.parts or is_python)
        and (is_python or any(path.is_relative_to(directory) for directory in IGNORED_INPUT_ROOTS))
    )


@dataclass(frozen=True)
class FrontendSourcePaths:
    files: frozenset[Path]
    directories: frozenset[Path]


def frontend_source_paths(root: Path) -> FrontendSourcePaths:
    mount = FRONTEND_INSTALLATION.as_posix()
    previous = subprocess.check_output(["git", "ls-tree", "-rz", "--name-only", "HEAD", "--", mount], cwd=root)
    changes = subprocess.check_output(
        ["git", "diff", "--cached", "--ita-invisible-in-index", "--no-renames", "--diff-filter=AD",
         "--name-status", "-z", "HEAD", "--", mount],
        cwd=root,
    )
    staged = {Path(os.fsdecode(name)).relative_to(FRONTEND_INSTALLATION) for name in previous.split(b"\0") if name}
    deleted = set()
    fields = iter(changes.split(b"\0")[:-1])
    for status, name in zip(fields, fields, strict=True):
        path = Path(os.fsdecode(name)).relative_to(FRONTEND_INSTALLATION)
        if status == b"D":
            staged.remove(path)
            deleted.add(path)
        else:
            staged.add(path)
    directories = frozenset(parent for path in staged for parent in path.parents)
    # The current tree determines path types. Reserve an old leaf only when
    # the new tree leaves that path vacant, so stale copies stay out.
    vacated = {
        path for path in deleted
        if path not in directories and staged.isdisjoint(path.parents)
    }
    return FrontendSourcePaths(frozenset(staged | vacated), directories)


def module_initialization(path: Path) -> str:
    tree = ast.parse(path.read_bytes(), filename=str(path))
    # Keep imports, class bodies, signatures and module-level statements in
    # the shared identity. Only ordinary function bodies are deferred.
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and not statement.decorator_list:
            statement.body = []
    return json_digest(ast.dump(tree))


def input_snapshot(
    root: Path, *, output: Path | None = None, original_artifacts: frozenset[Path] = frozenset(),
) -> dict[str, Any]:
    # Backend dependencies have their own environment identity. Keep Git-owned
    # files here even when a staged deletion leaves an ignored copy on disk.
    frontend = frontend_source_paths(root)
    untracked = git_paths(root, "--others", "--exclude-standard")
    paths = git_paths(root, "--cached", "--", f":(exclude,literal){FRONTEND_INSTALLATION.as_posix()}")
    paths.update(name for name in untracked if not installed_dependency_path(name))
    paths.update((FRONTEND_INSTALLATION / path).as_posix() for path in frontend.files)
    # Pytest can collect inside an ignored results directory or register an
    # ignored checkout module from outside the usual source roots.
    ignored = git_paths(root, "--others", "--ignored", "--exclude-standard", "--",
                        *IGNORED_INPUT_ROOTS, *IGNORED_PYTHON_INPUTS)
    for name in ignored:
        path = root / name
        if (ignored_source_path(name)
            and (output is None or not path.is_relative_to(output))
            and path not in original_artifacts):
            paths.add(name)
    paths.update(ROOT_CONFIGS)
    files: dict[str, Any] = {}
    initialization = {}
    issues = [
        f"{FRONTEND_INSTALLATION / path}: a staged directory is a symlink in the working tree"
        for path in sorted(frontend.directories) if (root / FRONTEND_INSTALLATION / path).is_symlink()
    ]
    for name in sorted(paths):
        path = root / name
        try:
            if not path.resolve().is_relative_to(root):
                raise ValueError("path resolves outside the checkout")
            if (identity := file_identity(path, root)) is not None:
                files[name] = identity
                if name in PRIVATE_INPUTS:
                    initialization[name] = module_initialization(path)
        except (OSError, ValueError, RuntimeError, SyntaxError) as error:
            issues.append(f"{name}: {error}")
    # Settings reads this file at import time even when an autouse fixture
    # later assigns all of its temporary state directories.
    try:
        if (settings := settings_identity(root)) is not None:
            files["@settings-dotenv"] = settings
    except (OSError, ValueError, RuntimeError) as error:
        issues.append(f"settings dotenv ({settings_dotenv(root)}): {error}")
    missing = set(AUTHENTICATOR).difference(files)
    if missing:
        issues.append(f"Missing backend authenticator files: {', '.join(sorted(missing))}")
    return {"files": files, "initialization": initialization, "issues": issues,
            "authenticator": authenticator_digest(root, files)}


def git_file_identity(identity: list[Any], checkout: Path) -> list[Any]:
    """Project a checkout file onto the attributes represented in Git."""
    if identity[0] == "file":
        return ["file", bool(identity[1] & stat.S_IXUSR), identity[2]]
    _, _, link, target, mode, digest = identity
    return ["link", checkout_argument(checkout, normalize_linux_root(link)), target, bool(mode & stat.S_IXUSR), digest]


def authenticator_digest(root: Path, files: dict[str, Any]) -> str:
    return json_digest({
        name: git_file_identity(files[name], root) if name in files else None for name in AUTHENTICATOR
    })


def verify_collected_inputs(snapshot: dict[str, Any], collection: dict[str, Any]) -> None:
    browser_plugins = sorted(path for path in collection["checkout_plugins"] if playwright_spec_path(path))
    if browser_plugins:
        raise ValueError(f"Browser specs may not supply pytest plugins: {', '.join(browser_plugins)}")
    paths = {item["file"] for item in collection["collected_items"]} | set(collection["checkout_plugins"])
    if missing := paths.difference(snapshot["files"]):
        raise ValueError(f"Cannot verify collected pytest input identities: {', '.join(sorted(missing))}")


def checkout_argument(root: Path, value: str) -> str:
    prefix = f"{root}/"
    if value.startswith(prefix):
        return "$CHECKOUT/" + value[len(prefix):]
    return "$CHECKOUT" if value == str(root) else value


def metadata_identity(path: Path) -> list[int]:
    observed = path.stat()
    return [observed.st_dev, observed.st_ino, observed.st_mode, observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns]


def installed_tree_identity(base: Path) -> str | None:
    def cannot_scan(error: OSError) -> None:
        raise error

    if not base.is_dir():
        return None
    files: dict[str, Any] = {}
    for current, subdirectories, names in os.walk(base, onerror=cannot_scan):
        subdirectories[:] = sorted(set(subdirectories) - {"__pycache__"})
        for name in subdirectories:
            path = Path(current) / name
            if path.is_symlink():
                target = path.resolve(strict=True)
                if not target.is_relative_to(base):
                    raise ValueError(f"Installed dependency directory links outside its inventory: {path}")
                files[path.relative_to(base).as_posix()] = ["directory link", str(target)]
        for name in names:
            path = Path(current) / name
            value: list[Any] = metadata_identity(path)
            if path.is_symlink():
                value = [os.readlink(path), value]
            files[path.relative_to(base).as_posix()] = value
    return json_digest(files)


def frontend_installation_entries(base: Path, owned: FrontendSourcePaths) -> Iterator[tuple[Path, int]]:
    """Walk the installation after reserving the paths supplied by Git."""
    if Path(".") in owned.files or not base.is_dir():
        return
    pending = [base]
    while pending:
        for entry in pending.pop().iterdir():
            relative = entry.relative_to(base)
            if relative in owned.files:
                continue
            mode = entry.lstat().st_mode
            if stat.S_ISDIR(mode):
                pending.append(entry)
            if relative not in owned.directories:
                yield relative, mode


def frontend_installation_identity(root: Path, origin: Path | None) -> list[str] | None:
    base = (root / FRONTEND_INSTALLATION).resolve()
    owned = frontend_source_paths(root)
    if not owned.files:
        digest = installed_tree_identity(base)
        return [str(base), digest] if digest is not None else None
    if Path(".") in owned.files:
        return None
    # The staged checkout may contain a private copy of these files. Compare
    # its effective contents and links while retaining the actual install path.
    entries: dict[str, list[str | int]] = {}
    identity: list[str | int]
    for relative, mode in frontend_installation_entries(base, owned):
        path = base / relative
        if stat.S_ISDIR(mode):
            identity = ["directory"]
        elif stat.S_ISLNK(mode):
            link = os.readlink(path)
            if not Path(os.path.abspath(path.parent / link)).is_relative_to(base):
                raise ValueError(f"Installed frontend link escapes the staged installation: {path}")
            identity = ["link", checkout_argument(base, link)]
        elif stat.S_ISREG(mode):
            identity = ["file", stat.S_IMODE(mode), file_digest(path)]
        else:
            raise ValueError(f"Unsupported installed frontend entry: {path}")
        entries[relative.as_posix()] = identity
    return [str(origin or base), json_digest(entries)]


def python_package_directories() -> set[Path]:
    directories = {Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")}
    if site.ENABLE_USER_SITE:
        directories.add(Path(site.getusersitepackages()))
    return directories


def installed_python_identity() -> dict[str, str | None]:
    return {str(base): installed_tree_identity(base) for base in sorted({path.resolve() for path in python_package_directories()})}


def settings_dotenv(root: Path) -> Path:
    path = root / Path(os.environ.get("OCTOPUS_ENV_FILE") or ".env").expanduser()
    return Path(normalize_linux_root(str(path)))


def settings_path_identity(root: Path) -> str:
    return checkout_argument(root, os.path.abspath(settings_dotenv(root)))


def settings_identity(root: Path) -> list[Any] | None:
    from dotenv import dotenv_values

    dotenv = settings_dotenv(root)
    if dotenv.is_fifo():
        raise ValueError(f"Streaming dotenv cannot be fingerprinted: {dotenv}")
    if not dotenv.is_file():
        return None
    target = dotenv.resolve()
    identity = file_identity(dotenv, root if target.is_relative_to(root) else None)
    if identity is not None and identity[0] == "link":
        for name in INSTALLED_DEPENDENCY_ROOTS:
            mount = root / name
            origin = mount.resolve()
            if dotenv.is_relative_to(mount) and target.is_relative_to(origin):
                identity[3] = (Path(name) / target.relative_to(origin)).as_posix()
                link = Path(normalize_linux_root(identity[2]))
                if link.is_absolute() and link.is_relative_to(origin):
                    identity[2] = checkout_argument(root, str(mount / link.relative_to(origin)))
                break
    # Values can interpolate environment variables with any prefix.
    return [settings_path_identity(root), identity, json_digest(dotenv_values(dotenv))]


@cache
def git_local_variables() -> frozenset[str]:
    return frozenset(subprocess.check_output(["git", "rev-parse", "--local-env-vars"], text=True).splitlines())


def without_git_context() -> dict[str, str]:
    local = git_local_variables()
    return {name: value for name, value in os.environ.items()
            if name not in local and name not in {"GIT_EDITOR", "GIT_PAGER"}
            and not name.startswith(("GIT_CONFIG_", "GIT_AUTHOR_", "GIT_COMMITTER_"))}


def formal_git_environment() -> dict[str, str]:
    # Hermetic pytest uses each fixture's repository configuration. Host
    # config and template hooks must not affect fresh repositories.
    environment = without_git_context()
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_TEMPLATE_DIR=str(Path(__file__).resolve().with_name("git-test-template")))
    # Git exports its default exec path when invoking a hook. Capture the
    # effective path in standalone runs too, including explicit overrides.
    if "GIT_EXEC_PATH" not in environment:
        environment["GIT_EXEC_PATH"] = git_exec_path()
    return environment


@cache
def git_exec_path() -> str:
    return subprocess.check_output(["git", "--exec-path"], text=True).rstrip("\n")


def backend_environment(
    root: Path, environment: dict[str, Any], *, frontend_origin: Path | None = None, dotenv_path: Path | None = None,
) -> dict[str, Any]:
    python = environment["python"]
    executable = Path(python["executable"]).resolve(strict=True)
    child_environment = formal_git_environment()
    if dotenv_path is not None:
        child_environment["OCTOPUS_ENV_FILE"] = str(dotenv_path)
    configuration = subprocess.run(
        ["git", "config", "--null", "--includes", "--list"], cwd=root, env=child_environment,
        capture_output=True, timeout=10,
    )
    if configuration.returncode:
        raise ValueError("Cannot verify the checkout's effective Git configuration")
    # Raw values may contain credentials. Include their comparable identity only.
    dotenv = checkout_argument(root, str(dotenv_path)) if dotenv_path is not None else settings_path_identity(root)
    variables = {
        name: json_digest(dotenv if name == "OCTOPUS_ENV_FILE" else checkout_argument(root, value))
        for name, value in child_environment.items()
        if name not in {"OCTOPUS_TARGETED_CHECK_DIR", "OCTOPUS_PYTEST_OUTPUT", "OCTOPUS_PYTEST_CLAIM", "OCTOPUS_PYTEST_WORKER_EVIDENCE",
                        "OCTOPUS_FORMAL_PYTEST_ROOT", STAGED_FRONTEND_ORIGIN,
                        "PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE", "PYTEST_CURRENT_TEST"}
        and (name.lower().startswith("octopus_") or name.lower().endswith("_proxy")
             or name.startswith(("PYTHON", "PYTEST", "MYPY", "LC_", "XDG_", "LD_", "GIT_"))
             or name in {"PATH", "HOME", "TZ", "LANG", "CI", "TMPDIR", "TEMP", "TMP", "NODE_OPTIONS", "MCP_TIMEOUT"})
    }
    fixture_tools = {}
    for name in ("bash", "git", "node", "bun", "lefthook"):
        if path := shutil.which(name):
            resolved = Path(path).resolve(strict=True)
            fixture_tools[name] = [str(resolved), metadata_identity(resolved)]
    entrypoints = {}
    for name in ("pytest", "mypy"):
        entry = root / ".venv/bin" / name
        if entry.is_file():
            resolved = entry.resolve(strict=True)
            entrypoints[name] = [str(resolved), file_digest(resolved)]
    return {
        "python": {**python, "executable": [str(executable), file_digest(executable)],
                   "prefix": str(Path(python["prefix"]).resolve())},
        "entrypoints": entrypoints, "installed_python": installed_python_identity(),
        "installed_frontend": frontend_installation_identity(root, frontend_origin),
        "git_configuration": hashlib.sha256(configuration.stdout).hexdigest(),
        "cpu_affinity_count": environment["cpu_affinity_count"], "variables": variables, "tools": fixture_tools,
        # Settings lowercases keys and uses the last spelling; HTTPX uses
        # urllib's proxy resolution, including its NO_PROXY precedence.
        "settings_precedence": {name.lower(): name for name in variables if name.lower().startswith("octopus_")},
        "proxies": json_digest(getproxies()),
    }


def case_consumers(root: Path, files: dict[str, Any]) -> dict[str, list[str]]:
    from .check_test_imports import imports

    paths = (root / path for path in files if path.partition("/")[0] in {"server", "tests", "scripts"} and path.endswith(".py"))
    observed = imports(root, paths)
    dependents: defaultdict[str, set[str]] = defaultdict(set)
    for entry in observed:
        consumer, module, _ = entry.rsplit(":", 2)
        dependents[module.replace(".", "/") + ".py"].add(consumer)
    return {path: sorted(consumers) for path, consumers in dependents.items()}


def direct_consumers(path: str) -> frozenset[str] | None:
    if path in PRIVATE_INPUTS:
        return PRIVATE_INPUTS[path]
    filename = PurePosixPath(path)
    case = filename.stem.startswith("test_") or filename.stem.endswith("_test")
    if filename.is_relative_to("tests") and filename.suffix == ".py" and case:
        try:
            return frozenset({test_owner(path)})
        except ValueError:
            # An ambiguous file which never collected can still be a dependency.
            return None
    # Shared includes actual autouse setup/teardown and its registry/profile
    # and installation dependencies. Unknown inputs have the same reach.
    return None


def consumes(scope: str, path: str, dependents: dict[str, list[str]]) -> bool:
    unseen = [path]
    seen = set()
    while unseen:
        current = unseen.pop()
        if current in seen:
            continue
        seen.add(current)
        owners = direct_consumers(current)
        if owners is None or scope in owners:
            return True
        unseen.extend(dependents.get(current, ()))
    return False


def playwright_spec_path(path: str) -> bool:
    filename = PurePosixPath(path)
    return filename.parent == PurePosixPath("web/e2e") and filename.name.endswith(".spec.ts")


def backend_uses_path(path: str) -> bool:
    filename = PurePosixPath(path)
    # The hermetic suite consumes protocol fixtures under docs/reference.
    guide = filename.is_relative_to("docs") and not filename.is_relative_to("docs/reference")
    return not (path == "AGENTS.md" or (guide and filename.suffix == ".md") or playwright_spec_path(path))


def input_changes(
    scope: str, before: dict[str, Any], after: dict[str, Any], shared: set[str],
) -> list[str]:
    previous, current = before["files"], after["files"]
    changes = []
    for path in sorted(previous.keys() | current.keys()):
        if previous.get(path) == current.get(path):
            continue
        if path not in shared and not backend_uses_path(path):
            continue
        initialization_changed = before["initialization"].get(path) != after["initialization"].get(path)
        if (not initialization_changed and path not in shared and not consumes(scope, path, before["case_consumers"])
            and not consumes(scope, path, after["case_consumers"])):
            continue
        change = "added" if path not in previous else "deleted" if path not in current else "changed"
        if initialization_changed:
            changes.append(f"{change}: {path} (shared module initialization changed)")
        elif path in ROOT_CONFIGS or path.startswith("@") or PurePosixPath(path).parts[0] in SHARED_ROOTS:
            changes.append(f"{change}: {path}")
        else:
            changes.append(f"{change}: {path} (unmapped input; all modules affected)")
    return changes


def check_syntax(root: Path, snapshot: dict[str, Any]) -> None:
    for name in snapshot["files"]:
        if name.endswith(".py") and not name.startswith("@"):
            compile((root / name).read_bytes(), name, "exec")
