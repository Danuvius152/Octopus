"""Inputs and reports for the Vitest projects selected by the check runner."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .backend_inputs import (
    ToolSearch,
    frontend_installation_metadata,
    json_digest,
    venv_installation_metadata,
    without_git_context,
)
from .check_evidence import Evidence
from .check_temp import formal_storage

PROJECTS = ("frontend", "tooling")
LEDGER_VERSION = 3
GENERATED_WEB = (".cache", "node_modules", "dist", "coverage", "test-results", "playwright-report")
IGNORED_PATHS = (
    "web", "tests/fixtures", "server/app_agent_client.js", "scripts",
    "playwright.config.ts", "lefthook.yml", ".gitignore", ".gitattributes",
    *(f":(exclude,literal)web/{name}" for name in GENERATED_WEB),
    ":(exclude,glob)web/**/node_modules/**",
)
SHARED_FIXTURES = {
    "tests/fixtures/codex-file-change-result.json",
    "tests/fixtures/wiki-command-cases.json",
    "web/src/lib/wsProducerFixtures.json",
}
SHARED_CHECK_INPUTS = {"lefthook.yml", "scripts/check.sh", "scripts/toolchain-env.sh", "scripts/check_runner.py", "scripts/check_evidence.py",
                       "scripts/backend_inputs.py", "scripts/check_temp.py", "scripts/staged_source.py", "scripts/vitest_project.py"}


def uses_path(project: str, name: str) -> bool:
    path = PurePosixPath(name)
    if name in SHARED_FIXTURES or name in SHARED_CHECK_INPUTS or path.name == ".gitattributes":
        return True
    if path.name == ".gitignore" and (name == ".gitignore" or path.is_relative_to("web")):
        return True
    if name in {"server/app_agent_client.js", "playwright.config.ts", "web/public/icon-192.png"} or path.is_relative_to("tests/fixtures"):
        return project == "tooling"
    if path.is_relative_to("scripts"):
        # E2E evidence imports the Python check runner and its dependencies.
        return project == "tooling" and path.suffix == ".py"
    if not path.is_relative_to("web") or len(path.parts) == 1:
        return False
    if (path.parts[1] in GENERATED_WEB or "node_modules" in path.parts
        or ".cache" in path.parts and path.parts[1] != "e2e"):
        return False
    if name in {"web/tests/vitestEvidence.ts", "web/tests/vitestSelection.ts", "web/e2e/vite-hmr.ts"}:
        return True
    if path.parts[1] in {"tests", "e2e"} or name in {"web/eslint.config.js", "web/playwright.config.ts"}:
        return project == "tooling"
    if path.parts[1] == "src":
        # Playwright's real --list loads runtime imports from source fixtures.
        return project == "frontend" or path.is_relative_to("web/src/test-support") or ".fixture." in path.name
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", path.name):
        return project == "frontend"
    # Vitest's default discovery also includes web-root tests. Root build
    # configuration and public data can be consumed by either project.
    return True


def environment() -> dict[str, str]:
    env = without_git_context(dict(os.environ))
    env.pop("OCTOPUS_VITEST_OUTPUT", None)
    env.pop("OCTOPUS_VITEST_EVIDENCE_DIR", None)
    env.setdefault("NODE_ENV", "test")
    env.setdefault("VITEST_MAX_WORKERS", "4")
    return env


SHARED_VARIABLES = {
    "CI", "TZ", "LANG", "LANGUAGE", "HOME", "PATH", "GIT_EXEC_PATH", "NODE_ENV", "NODE_OPTIONS", "NODE_PATH",
    "OCTOPUS_API_PORT", "OCTOPUS_E2E_MODE", "OCTOPUS_E2E_SCOPE",
}
# Prefixes select inputs, never names for disclosure. A changed private key
# affects the variables dimension without appearing in the ledger or report.
PUBLIC_KEYS = SHARED_VARIABLES | {
    "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "VITEST_MAX_WORKERS", "BUN_INSTALL", "PLAYWRIGHT_BROWSERS_PATH",
    "PYTHONPATH", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX",
}
DIMENSIONS = {"argv", "tools", "dependencies", "cpu", "storage", "variables"}


@dataclass(frozen=True)
class ProjectEnvironment:
    launch: dict[str, str] = field(repr=False, compare=False)
    parts: dict[str, str]
    cacheable: bool = True

    @property
    def unverified(self) -> str | None:
        missing = []
        if "tools" not in self.parts:
            missing.append("tool interpreter")
        if "GIT_EXEC_PATH" not in self.parts:
            missing.append("GIT_EXEC_PATH")
        return ", ".join(missing) or None

    @property
    def key(self) -> str:
        return json_digest(self.parts)


def environment_changes(previous: object, current: dict[str, str]) -> dict[str, list[str]] | None:
    if not isinstance(previous, dict) or not previous:
        return None
    # Only compare known, well-formed fields. Never echo keys from the ledger.
    expected = DIMENSIONS | PUBLIC_KEYS
    comparable = {k for k in expected & current.keys() if isinstance(previous.get(k), str)
                  and re.fullmatch("[0-9a-f]{64}", previous[k])}
    changed = {k for k in comparable if current[k] != previous[k]}
    if changed & PUBLIC_KEYS:
        changed.add("variables")
    result = {"dimensions": sorted(changed & DIMENSIONS), "keys": sorted(changed & PUBLIC_KEYS)}
    if expected - comparable:
        result["unknown"] = sorted(expected - comparable)
    return result


def project_environment(root: Path, project: str, argv: tuple[str, ...]) -> ProjectEnvironment:
    try:
        return observe_environment(root, project, argv)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        # OS errors may contain paths from the process environment.
        raise ValueError(f"Cannot inspect Vitest environment ({type(error).__name__})") from None


def observe_environment(root: Path, project: str, argv: tuple[str, ...]) -> ProjectEnvironment:
    env = environment()
    web = root / "web"
    # Git exports its effective helper directory to hooks. Resolve the
    # standalone default using the same cwd and search path as the project.
    if "GIT_EXEC_PATH" not in env:
        try:
            default = subprocess.check_output(
                ["git", "--exec-path"], cwd=web, env=env, stderr=subprocess.PIPE, timeout=10, text=True,
            ).rstrip("\n")
            if os.path.isabs(default) and "\0" not in default and "\n" not in default:
                env["GIT_EXEC_PATH"] = default
        except (OSError, ValueError, subprocess.SubprocessError):
            # Keep the caller's unset value for the cold run. No helper
            # directory was confirmed, so this observation cannot certify it.
            pass
    search = [Path(directory) for directory in os.get_exec_path(env)]
    storage = formal_storage()
    # Bun runs the package script with local and ancestor bins ahead of PATH.
    script_bins = [path / "node_modules/.bin" for path in (web, *web.parents)]
    direct = ToolSearch(web, search)
    script = ToolSearch(web, script_bins + search)
    binaries: dict[str, Any] = {
        "bun": direct.candidates("bun"),
        "node": script.candidates("node"),
        "vitest": script.candidates("vitest"),
        "git": script.candidates("git"),
    }
    searches = [direct, script]
    dependencies: dict[str, Any] = {"frontend": frontend_installation_metadata(root)}
    cacheable = True
    if project == "tooling":
        binaries["child_bun"] = script.candidates("bun")
        python = root / ".venv/bin/python"
        binaries["python"] = script.launch(python)
        dependencies["venv"] = venv_installation_metadata(root)
        # Relative PATH entries can resolve differently inside nested fixture cwds.
        # Fail closed to cold runs instead of simulating internal web/tests topologies.
        cacheable = not any(not os.path.isabs(entry) for entry in os.get_exec_path(env))
    variables = {name: value for name, value in env.items()
                 if name in SHARED_VARIABLES
                 or name.startswith(("LC_", "VITE_", "VITEST_", "BUN_", "PLAYWRIGHT_", "PW_"))
                 or project == "tooling" and name.startswith(("PYTHON", "OCTOPUS_E2E_"))}
    verified = all(scope.verified for scope in searches)
    parts = {
        "argv": json_digest(argv),
        "dependencies": json_digest(dependencies),
        "cpu": json_digest(sorted(os.sched_getaffinity(0))),
        "storage": json_digest(storage),
        "variables": json_digest({k: v for k, v in variables.items() if k not in PUBLIC_KEYS}),
    }
    if verified:
        parts["tools"] = json_digest(binaries)
    parts.update({name: json_digest([name, variables.get(name)]) for name in PUBLIC_KEYS})
    if "GIT_EXEC_PATH" not in env:
        del parts["GIT_EXEC_PATH"]
    return ProjectEnvironment(env, parts, cacheable=cacheable)


def valid_pass(files: object, counts: object) -> bool:
    return (type(files) is int and files > 0
            and isinstance(counts, dict) and set(counts) == {"total", "passed", "failed", "skipped", "todo"}
            and all(type(count) is int and count >= 0 for count in counts.values())
            and counts["failed"] == 0 and counts["total"] > 0
            and counts["total"] == counts["passed"] + counts["skipped"] + counts["todo"])


def read_ledger(path: Path) -> dict[str, Any]:
    """One replaceable pass, with outstanding failures independent of its input."""
    try:
        record = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("version") != LEDGER_VERSION or not isinstance(record.get("failures"), dict):
        return {}
    key = record.get("key")
    if (isinstance(key, str) and key not in record["failures"]
            and valid_pass(record.get("files"), record.get("counts"))):
        return record
    return {"version": LEDGER_VERSION, "failures": record["failures"]}


def pass_record(key: str, row: dict[str, Any]) -> dict[str, Any]:
    if not valid_pass(row["executed_files"], row["counts"]):
        raise ValueError("Invalid Vitest project pass counts")
    report = row["report"]
    coverage = json_digest([key, report, row["executed_files"], row["counts"]])
    return {"version": LEDGER_VERSION, "failures": {}, "key": key, "files": row["executed_files"], "counts": row["counts"],
            "sources": {report: {"coverage": coverage}}}


def pass_evidence(record: dict[str, Any]) -> Evidence | None:
    sources = record.get("sources")
    if not isinstance(sources, dict) or len(sources) != 1:
        return None
    [(report, source)] = sources.items()
    coverage = json_digest([record["key"], report, record["files"], record["counts"]])
    if not isinstance(source, dict) or source.get("coverage") != coverage:
        return None
    return Evidence.restore(report, source.get("proof", {}))


type Scope = tuple[str, str, tuple[str, ...], str]


def position(task: dict[str, Any]) -> str:
    if location := task.get("location"):
        return f"{location['line']}:{location['column']}"
    return ""


def scope_of(item: dict[str, Any]) -> Scope:
    return item["file"], item["kind"], tuple(item["path"]), item["position"]


def merge_failures(known: list[dict[str, Any]], row: dict[str, Any]) -> list[dict[str, Any]]:
    pending = {scope_of(item): item for item in known}
    first = len(pending)
    for scope, required in sorted(row["vitest_failed"].items()):
        file, kind, path, location = scope
        item = pending.setdefault(scope, {"file": file, "kind": kind, "path": list(path),
                                          "position": location, "first": row["report"]})
        item["required"] = max(item.get("required", 0), required)
        item["latest"] = row["report"]
    row["keep_failure"] = len(pending) > first
    return list(pending.values())


def confirm_retest(known: list[dict[str, Any]], passed: Counter[Scope]) -> None:
    missing = [scope_of(item) for item in known if passed[scope_of(item)] < item["required"]]
    if missing:
        raise ValueError(f"Vitest did not pass previously failing scopes: {missing[:20]}")


def project_evidence(native: dict[str, Any], receipts: dict[str, Any], project: str, row: dict[str, Any]) -> None:
    selected = {(entry["project"], entry["file"]) for entry in receipts["selected"]}
    completed = {(entry["project"], entry["file"]) for entry in receipts["modules"]}
    reported = {entry["name"]: entry for entry in native["testResults"]}
    row["executed_files"] = len(completed)
    failures = [(entry["name"], case["fullName"]) for entry in native["testResults"]
                for case in entry["assertionResults"] if case["status"] == "failed"]
    row["failed_nodes"] = sorted(f"{file}::{name}" for file, name in failures)
    exit_code = row["returncode"]
    reason = receipts["reason"]
    unhandled = receipts["unhandled_errors"]
    if not isinstance(unhandled, list):
        raise ValueError("Invalid Vitest unhandled error report")
    if unhandled:
        message = f"Vitest reported {len(unhandled)} unhandled error(s)"
        row["execution_error"] = "; ".join(filter(None, (row.get("execution_error"), message)))
    if (reason not in {"passed", "failed"} or native["success"] is not (reason == "passed")
        or not selected or completed != selected
        or len(selected) != len(receipts["selected"]) or len(completed) != len(receipts["modules"])
        or any(name != project for name, _ in selected) or reported.keys() != {file for _, file in completed}
        or len(reported) != len(native["testResults"])):
        raise ValueError("Vitest reports do not agree on the complete project")

    totals: Counter[str] = Counter()
    suites: Counter[str] = Counter()
    passed: Counter[Scope] = Counter()
    collected: Counter[Scope] = Counter()
    failed_scopes: set[Scope] = set()
    for module in receipts["modules"]:
        file = module["file"]
        entry = reported[file]
        cases = entry["assertionResults"]
        counts = Counter(case["status"] for case in cases)
        if (counts.keys() - {"passed", "failed", "skipped", "todo"}
                or dict(counts) != module["counts"]
                or any(type(n) is not int for n in module["counts"].values())):
            raise ValueError(f"Vitest assertion counts disagree for {file}")
        totals.update(counts)
        for case in cases:
            identity: Scope = (file, "case", (*case["ancestorTitles"], case["title"]), position(case))
            collected[identity] += 1
            if case["status"] == "passed":
                passed[identity] += 1
            elif case["status"] == "failed":
                failed_scopes.add(identity)
        if entry["status"] != ("failed" if module["state"] == "failed" else "passed"):
            raise ValueError(f"Vitest file status disagrees for {file}")
        for scope in [module, *module["suites"]]:
            path = scope.get("path", [])
            state = scope["state"]
            if scope is module:
                child_failed = counts["failed"] or any(s["errors"] for s in module["suites"])
                child_passed = counts["passed"]
            else:
                child_failed = "failed" in scope["children"]
                child_passed = "passed" in scope["children"]
            failed = bool(scope["errors"] or child_failed)
            if (state not in {"passed", "skipped", "failed"} or not isinstance(scope["errors"], list)
                    or failed != (state == "failed") or scope.get("todo") and state != "skipped"
                    or state == "skipped" and child_passed):
                raise ValueError(f"Vitest reports disagree on completed scope {file} {path}")
            # Vitest includes modules and counts ordinary skipped suites as passed.
            suites["Failed" if failed else "Pending" if scope.get("todo") else "Passed"] += 1
            identity = (file, "suite" if path else "module", tuple(path), position(scope))
            collected[identity] += 1
            if state == "passed":
                passed[identity] += 1
            if scope["errors"]:
                failed_scopes.add(identity)
                for item in scope["affected"]:
                    affected = (file, "case", tuple(item["path"]), position(item))
                    if affected not in collected:
                        raise ValueError(f"Vitest did not report affected case {affected}")
                    failed_scopes.add(affected)

    expected = {"numTotalTests": totals.total(), "numPassedTests": totals["passed"],
                "numFailedTests": totals["failed"], "numPendingTests": totals["skipped"],
                "numTodoTests": totals["todo"], "numTotalTestSuites": suites.total()}
    expected.update({f"num{state}TestSuites": suites[state] for state in ("Passed", "Failed", "Pending")})
    if any(type(native[field]) is not int or native[field] != value for field, value in expected.items()):
        raise ValueError("Vitest project totals disagree with completed results")
    expected_exit = int(reason == "failed" or bool(row.get("execution_error")))
    if bool(suites["Failed"]) != (reason == "failed") or exit_code != expected_exit:
        raise ValueError("Vitest reports do not confirm the project exit")
    if reason == "passed" and not valid_pass(len(completed), row["counts"]):
        raise ValueError("Invalid Vitest project pass counts")
    # When even the source location is identical, a skipped sibling can swap
    # places with a failure. Require the entire original group on retest.
    row.update(vitest_failed={scope: collected[scope] for scope in failed_scopes}, vitest_passed=passed)
