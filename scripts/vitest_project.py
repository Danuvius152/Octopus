"""Inputs and reports for the Vitest projects selected by the check runner."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath
from typing import Any

from .backend_inputs import (
    frontend_installation_metadata,
    json_digest,
    metadata_identity,
    without_git_context,
)

PROJECTS = ("frontend", "tooling")
GENERATED_WEB = (".cache", "node_modules", "dist", "coverage", "test-results", "playwright-report")
IGNORED_PATHS = (
    "web", "tests/fixtures", "server/app_agent_client.js", "scripts",
    "playwright.config.ts", "lefthook.yml", ".gitignore", ".gitattributes",
    *(f":(exclude,literal)web/{name}" for name in GENERATED_WEB),
    ":(exclude,glob)web/**/node_modules/**",
)
SHARED_FIXTURES = {"tests/fixtures/codex-file-change-result.json", "tests/fixtures/wiki-command-cases.json"}
SHARED_CHECK_INPUTS = {"lefthook.yml", "scripts/check.sh", "scripts/toolchain-env.sh", "scripts/check_runner.py",
                       "scripts/backend_inputs.py", "scripts/vitest_project.py"}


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
    env = without_git_context()
    env.pop("OCTOPUS_VITEST_OUTPUT", None)
    env.pop("OCTOPUS_VITEST_EVIDENCE_DIR", None)
    env.setdefault("NODE_ENV", "test")
    env.setdefault("VITEST_MAX_WORKERS", "4")
    return env


def environment_key(root: Path, project: str, argv: tuple[str, ...]) -> str:
    env = environment()
    tools = {"bun": shutil.which("bun"), "node": shutil.which("node")}
    if project == "tooling":
        python = root / ".venv/bin/python"
        tools["python"] = str(python) if python.is_file() else None
    binaries = {name: (path, str(Path(path).resolve()), metadata_identity(Path(path))) if path else None
                for name, path in tools.items()}
    variables = {name: value for name, value in env.items()
                 if name in {"CI", "TZ", "LANG", "LANGUAGE", "HOME", "PATH", "NODE_ENV", "NODE_OPTIONS", "NODE_PATH"}
                 or name.startswith(("LC_", "VITE_", "VITEST_", "BUN_", "PLAYWRIGHT_", "PW_"))
                 or name in {"OCTOPUS_API_PORT", "OCTOPUS_E2E_MODE"}
                 or project == "tooling" and name.startswith(("PYTHON", "OCTOPUS_E2E_"))}
    return json_digest([argv, binaries, frontend_installation_metadata(root), sorted(os.sched_getaffinity(0)), variables])


def read_pass(path: Path, key: str) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text())
        counts = record["counts"]
        if (record["version"] == 1 and record["key"] == key and type(record["files"]) is int and record["files"] > 0
            and isinstance(counts, dict) and set(counts) == {"total", "passed", "failed", "skipped", "todo"}
            and all(type(count) is int and count >= 0 for count in counts.values())):
            return record
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def project_evidence(report: Path, run: Path, project: str, row: dict[str, Any]) -> None:
    native = json.loads(report.read_text())
    receipts = json.loads(run.read_text())
    selected = {(entry["project"], entry["file"]) for entry in receipts["selected"]}
    completed = {(entry["project"], entry["file"]) for entry in receipts["modules"]}
    reported = {entry["name"]: entry for entry in native["testResults"]}
    row["executed_files"] = len(completed)
    failures = [(entry["name"], case["fullName"]) for entry in native["testResults"]
                for case in entry["assertionResults"] if case["status"] == "failed"]
    row["failed_nodes"] = sorted(f"{file}::{name}" for file, name in failures)
    exit_code = row["returncode"]
    reason = receipts["reason"]
    if exit_code not in (0, 1) or (exit_code == 1 and reason == "interrupted"):
        return
    if (reason not in {"passed", "failed"} or native["success"] is not (reason == "passed")
        or receipts["unhandled_errors"] != [] or not selected or completed != selected
        or len(selected) != len(receipts["selected"]) or len(completed) != len(receipts["modules"])
        or any(name != project for name, _ in selected) or reported.keys() != {file for _, file in completed}
        or len(reported) != len(native["testResults"])):
        raise ValueError("Vitest reports do not agree on the complete project")

    failed_files = {file for file, _ in failures}
    failed_modules = set()
    for module in receipts["modules"]:
        file = module["file"]
        state = module["state"]
        entry = reported[file]
        failed = state == "failed"
        if (state not in {"passed", "skipped", "failed"}
            or entry["status"] != ("failed" if failed else "passed")
            or not isinstance(module["errors"], list) or not isinstance(module["suites"], list)
            or failed != (file in failed_files or bool(module["errors"] or module["suites"]))
            or any(case["status"] not in {"passed", "failed", "skipped", "todo"} for case in entry["assertionResults"])):
            raise ValueError(f"Vitest reports do not agree on a completed result for {file}")
        if failed:
            failed_modules.add(file)

    counts = row["counts"]
    if reason == "passed":
        if (failed_modules or not counts["total"] or counts["total"] != sum(
            counts[key] for key in ("passed", "failed", "skipped", "todo")
        )):
            raise ValueError("Vitest reports do not confirm the complete passing project")
    elif exit_code != 1 or not failed_modules or counts["failed"] != len(failures):
        raise ValueError("Vitest reports do not confirm the complete failed project")
    else:
        row["confirmed_test_failure"] = True
