"""Build isolated Git checkouts for native gate tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import check_runner as runner
from scripts import vitest_project

PROJECT = Path(__file__).resolve().parents[1]

PYTEST_CHECKOUT_FILES = (
    ".gitignore", "lefthook.yml", "pyproject.toml", "scripts/check.sh",
    "scripts/check_runner.py", "scripts/check_evidence.py", "scripts/pytest_diagnostics.py", "scripts/pytest_evidence.py",
    "scripts/backend_pytest.py", "scripts/backend_inputs.py", "scripts/backend_ledger.py", "scripts/pytest_capabilities.py",
    "scripts/backend_staged.py", "scripts/backend_delivery.py", "scripts/check_temp.py", "scripts/staged_source.py",
    "scripts/vitest_project.py", "scripts/check_test_imports.py",
    "scripts/test-case-imports-baseline.json", "scripts/python_environment.py",
    "scripts/pytest_worker/octopus_pytest_worker.py", "scripts/pytest_worker/sitecustomize.py",
    "scripts/git-test-template/hooks/.gitkeep", "scripts/git-test-template/info/exclude",
    "scripts/toolchain-env.sh",
)

CONTRACTS_CHECKOUT_FILES = (
    ".gitignore", "lefthook.yml", "scripts/check-contracts.sh",
    "scripts/dump-openapi.py", "scripts/generate-contracts.sh", "scripts/snapshot-contract-source.py",
    "scripts/contract_inputs.py", "scripts/pytest_worker/sitecustomize.py",
    "scripts/staged_source.py", "scripts/toolchain-env.sh", "web/package.json",
)


def clean_hook_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith(("LEFTHOOK", "GIT_"))}


def git(root: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, env=env, check=True, timeout=15)


def commit_fixture(root: Path, env: dict[str, str]) -> None:
    git(root, env, "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
        "-c", "user.email=test@example.invalid", "commit", "--no-gpg-sign", "-qm", "Baseline")


def run_pre_commit(root: Path, env: dict[str, str], *args: str, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("lefthook")
    assert executable, "Install the required hook tool using scripts/setup-hooks.sh"
    try:
        return subprocess.run(
            [executable, "run", "pre-commit", "--no-auto-install", "--no-stage-fixed", "--no-tty", *args],
            cwd=root, env=env, text=True, capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        error.add_note(f"Hook command {args!r}; pytest worker {os.environ.get('PYTEST_XDIST_WORKER', 'serial')}")
        for label, data in (("stdout", error.stdout), ("stderr", error.stderr)):
            if data:
                error.add_note(f"Last 4096 bytes of {label}:\n{data[-4096:].decode(errors='replace')}")
        raise


def install_check_commit_hook(root: Path, env: dict[str, str], *gates: str) -> list[str]:
    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, capture_output=True, timeout=15)
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    assert gates and set(gates) <= commands.keys()
    env["LEFTHOOK_EXCLUDE"] = ",".join(name for name in commands if name not in gates)
    return [
        "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--no-gpg-sign", "-qm", f"Test installed {', '.join(gates)} hooks",
    ]


def commit_with_contracts(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    git(root, env, "config", "core.hooksPath", ".git/hooks")
    hook_env = dict(env)
    command = install_check_commit_hook(root, hook_env, "contracts")
    return subprocess.run(command, cwd=root, env=hook_env, text=True, capture_output=True, timeout=15)


def make_backend_gate(root: Path, *, dist: str = "loadfile") -> runner.Gate:
    python = str(root / ".venv/bin/python")
    return runner.Gate(
        "pytest", "backend unit (full hermetic selection)", (python, "-m", "pytest"),
        root, f"tests/; {runner.HERMETIC_PYTEST_SELECTION}", "pytest",
        pytest_context="required", pytest_selection="official", native_backend=dist,  # type: ignore[arg-type]
    )


def make_vitest_gates(root: Path, *projects: str) -> list[runner.Gate]:
    selected = projects or vitest_project.PROJECTS
    return [
        runner.Gate(
            f"vitest-{project}", f"Vitest {project} project",
            ("bun", "run", f"test:{project}", "--config", "vite.config.ts"),
            root / "web", f"complete {project} project", "vitest", vitest_project=project,
        )
        for project in selected
    ]


@pytest.fixture
def check_backend(pytest_checkout, tmp_path, monkeypatch):
    """Exercise native workers and real receipts with a fixed installation per distribution."""
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda root, distribution: distribution)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")

    def check(label, expected, *, release=False, fresh=False, staged=False, dist="loadfile"):
        output = tmp_path / label
        result = runner.run_checks(root, [make_backend_gate(root, dist=dist)], output,
                                   cold=release, publish_ledger=release, fresh=fresh, staged=staged)
        [row] = json.loads((output / "results.json").read_text())["gates"]
        assert result == expected, row
        return row

    return check


def backend_check(
    root: Path, env: dict[str, str], output: Path, *args: str, staged: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    selection = ("--staged-backend",) if staged else ("--gate", "pytest")
    result = subprocess.run(
        ["./scripts/check.sh", *selection, "--output", str(output), *args],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    return result, gate


def run_diagnostics(
    root: Path, env: dict[str, str], evidence: Path, *pytest_args: str,
    native_backend: bool = False, stderr=subprocess.PIPE,
) -> subprocess.CompletedProcess[str]:
    entry = ["--native-backend"] if native_backend else []
    return subprocess.run(
        [str(root / ".venv/bin/python"), str(root / "scripts/pytest_diagnostics.py"), str(evidence), *entry, *pytest_args],
        cwd=root, env=env, stdout=subprocess.PIPE, stderr=stderr, errors="surrogateescape", timeout=20,
    )


# ── Module-scoped fixture templates (avoid repeating git init / bun codegen) ─


@pytest.fixture(scope="module")
def hooks_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("hooks-template")
    env = clean_hook_env()
    git(root, env, "init", "-q")
    (root / "scripts").mkdir()
    shutil.copy2(PROJECT / "scripts/contract_inputs.py", root / "scripts")
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    config = yaml.safe_load((PROJECT / "lefthook.yml").read_text())
    config.pop("rc", None)
    for name, command in config["pre-commit"]["commands"].items():
        command["run"] = f"printf 'EXECUTED:{name}\\n'"
    (root / "lefthook.yml").write_text(yaml.safe_dump(config))
    return root


@pytest.fixture(scope="module")
def pytest_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("pytest-template") / "moved pytest checkout"
    root.mkdir()
    env = {key: value for key, value in clean_hook_env().items() if not key.startswith("PYTEST_")}
    git(root, env, "init", "-q")
    for path in PYTEST_CHECKOUT_FILES:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(PROJECT / path, target)
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "web").mkdir()
    (root / "web/package.json").write_text('{"name":"pytest-hook-fixture","private":true}\n')
    git(root, env, "add", "--", ".gitignore", "lefthook.yml", "pyproject.toml", "scripts", "web/package.json")
    commit_fixture(root, env)
    source = root / "tests/test_gate.py"
    source.parent.mkdir()
    source.write_text("def test_pass_only(): pass\ndef test_failure(): assert False, 'expected fixture failure'\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    return root


@pytest.fixture(scope="module")
def vitest_template(pytest_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("vitest-template") / "checkout"
    shutil.copytree(pytest_template, root, symlinks=True)
    web = root / "web"
    modules = web / "node_modules"
    modules.mkdir()
    (modules / "vitest").symlink_to(PROJECT / "web/node_modules/vitest", target_is_directory=True)
    command = "node node_modules/vitest/vitest.mjs run --maxWorkers=1"
    (web / "package.json").write_text(json.dumps({
        "name": "vitest-project-fixture", "type": "module",
        "scripts": {f"test:{project}": f"{command} --project={project}" for project in ("frontend", "tooling")},
    }))
    evidence = json.dumps(str(PROJECT / "web/tests/vitestEvidence.ts"))
    (web / "vite.config.ts").write_text(f"""
import {{ defineConfig }} from 'vitest/config';
import {{ ForksPoolWorker }} from 'vitest/node';
import {{ VitestEvidence }} from {evidence};
const reporter = new VitestEvidence(process.env.OCTOPUS_VITEST_EVIDENCE_DIR);
const verification = {{ name: 'report', configureVitest({{ vitest }}) {{
  if (!vitest.config.reporters.includes(reporter)) vitest.config.reporters.push(reporter);
}} }};
if (process.env.OCTOPUS_E2E_SCOPE === 'bogus') throw new Error('Unknown E2E state scope');
class FailingWorker extends ForksPoolWorker {{
  async stop() {{
    await super.stop();
    throw new Error('pool fixture stop failure');
  }}
}}
const pool = {{ name: 'verification-pool', createPoolWorker: options => new FailingWorker(options) }};
const verifyPool = process.env.NODE_ENV === 'verify-pool';
export default defineConfig({{ test: {{ includeTaskLocation: true, teardownTimeout: verifyPool ? 400 : 10000, projects: [
  {{ extends: true, plugins: [verification],
    test: {{ name: 'frontend', include: ['*.test.ts', 'src/**/*.test.ts'] }} }},
  {{ extends: true, plugins: [verification], test: {{
    name: 'tooling', include: ['tests/*.test.ts'],
    globalSetup: process.env.NODE_ENV === 'verify-close' ? './tests/close.ts' : undefined,
    pool: verifyPool ? pool : 'forks',
  }} }},
] }} }});
""")
    source = """
import { expect, test } from 'vitest';
test('example', () => expect(2 + 2).toBe(4));
test.skip('intentional skip', () => {});
test.todo('future case');
"""
    for folder in ("src", "tests"):
        (web / folder).mkdir()
        (web / folder / "smoke.test.ts").write_text(source)
    return root


@pytest.fixture(scope="module")
def contracts_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("contracts-template") / "moved checkout"
    root.mkdir()
    env = clean_hook_env()
    env["OCTOPUS_ENV_FILE"] = os.devnull
    git(root, env, "init", "-q")
    for path in CONTRACTS_CHECKOUT_FILES:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(PROJECT / path, target)
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "web/node_modules").symlink_to(PROJECT / "web/node_modules", target_is_directory=True)

    model = root / "server/submission_models.py"
    model.parent.mkdir()
    (model.parent / "__init__.py").touch()
    (model.parent / "models.py").write_text(
        "from typing import Literal\n"
        "from pydantic import BaseModel\n"
        "RuntimeMessageKind = Literal['text', 'result', 'tool_patch']\n"
        "class LegacyMessageContent(BaseModel):\n"
        "    type: str\n"
        "    content: object\n"
    )
    (model.parent / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from server.models import LegacyMessageContent\n"
        "from server.submission_models import Reply\n"
        "app = FastAPI()\n"
        "@app.get('/message')\n"
        "def get_message() -> LegacyMessageContent:\n"
        "    return LegacyMessageContent(type='text', content='hello')\n"
        "@app.post('/items')\n"
        "def create_item(item: Reply) -> Reply:\n"
        "    return item\n"
    )
    model.write_text("from pydantic import BaseModel\nclass Reply(BaseModel):\n    original: str\n")
    contract = root / "web/src/api/contracts.ts"
    contract.parent.mkdir(parents=True)
    result = subprocess.run(["bun", "run", "generate:contracts"], cwd=root / "web",
                            env=env, text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    git(root, env, "add", "--", ".gitignore", "lefthook.yml", "scripts", "server",
        "web/package.json", str(contract.relative_to(root)))
    commit_fixture(root, env)
    return root


@pytest.fixture
def hook_env() -> dict[str, str]:
    return clean_hook_env()


@pytest.fixture
def hooks(hooks_template: Path, tmp_path: Path, hook_env: dict[str, str]) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "hooks"
    shutil.copytree(hooks_template, root, symlinks=True)
    return root, hook_env


@pytest.fixture
def pytest_checkout(pytest_template: Path, tmp_path: Path, hook_env: dict[str, str]) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "moved pytest checkout"
    shutil.copytree(pytest_template, root, symlinks=True)
    env = {key: value for key, value in hook_env.items() if not key.startswith("PYTEST_")}
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "1"
    return root, env


@pytest.fixture
def vitest_checkout(vitest_template: Path, tmp_path: Path, hook_env: dict[str, str], monkeypatch) -> tuple[Path, dict[str, str]]:
    # Only the fixture's fault cases may select a failing worker or teardown.
    monkeypatch.delenv("NODE_ENV", raising=False)
    hook_env.pop("NODE_ENV", None)
    root = tmp_path / "vitest-checkout"
    shutil.copytree(vitest_template, root, symlinks=True)
    env = {key: value for key, value in hook_env.items() if not key.startswith("PYTEST_")}
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "1"
    return root, env


@pytest.fixture
def contracts_checkout(contracts_template: Path, tmp_path: Path, hook_env: dict[str, str]):
    root = tmp_path / "moved checkout"
    shutil.copytree(contracts_template, root, symlinks=True)
    env = {**hook_env, "OCTOPUS_ENV_FILE": os.devnull}

    def generate() -> None:
        result = subprocess.run(["bun", "run", "generate:contracts"], cwd=root / "web",
                                env=env, text=True, capture_output=True, timeout=20)
        assert result.returncode == 0, result.stdout + result.stderr

    return root, env, generate


def active_failures(data):
    entries = data["failed"][data["shared_key"]]["entries"]
    return {item["name"]: {k: v for k, v in item.items() if k != "name"} for item in entries}


def assert_only_failure_added(ledger, before, row):
    expected = json.loads(before)
    current = json.loads(ledger.read_bytes())
    [scope] = current["failed"].keys() - expected["failed"].keys()
    [failure] = current["failed"].pop(scope)["entries"]
    assert failure["report"] == row["report"] and failure["nodes"] == row["failed_nodes"]
    if link := row.get("delivery"):
        assert link["review_only"] and not link["covered"]
        expected["receipts"].append(vars(runner.DeliveryReference.from_failure(row)))
        expected["history_sha256"] = runner.json_digest([expected["head"], expected["receipt_head"], expected["receipts"]])
    assert current == expected


def vitest_environment_keys(root: Path) -> tuple[str, ...]:
    return tuple(
        vitest_project.project_environment(root, project, gate.argv).key
        for project, gate in zip(vitest_project.PROJECTS, make_vitest_gates(root), strict=True)
    )


def observe_results(monkeypatch, output, on_write):
    replace = os.replace

    def observe(source, destination):
        replace(source, destination)
        if destination == output / "results.json":
            report = json.loads(destination.read_text())
            assert report["format_version"] == 3 and report["started_at"]
            assert {"inputs_before", "inputs_after"}.isdisjoint(report)
            if report["state"] == "incomplete":
                assert report["exit_code"] is None and not report["success"]
            else:
                assert report["finished_at"] and report["exit_code"] is not None
            on_write(report)

    monkeypatch.setattr(os, "replace", observe)
