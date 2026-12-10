"""Exercise the installed hook scheduler against real verification inputs."""

from __future__ import annotations

import inspect
import json
import os
import py_compile
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts import check_runner as runner
from scripts import vitest_project
from scripts.backend_inputs import backend_inputs, backend_uses_path
from scripts.backend_ledger import read_ledger
from scripts.backend_pytest import (
    TestCase as PytestCase,
)
from scripts.backend_pytest import (
    failure_stream_path,
    native_cases,
    native_worker_inputs,
    validate_execution,
)
from scripts.contract_inputs import HOOK_PATHS, SNAPSHOT_PATHS
from scripts.pytest_evidence import failure_details

PROJECT = Path(__file__).resolve().parents[1]

PYTEST_CHECKOUT_FILES = (
    ".gitignore", "lefthook.yml", "pyproject.toml", "scripts/check.sh",
    "scripts/check_runner.py", "scripts/pytest_diagnostics.py", "scripts/pytest_evidence.py",
    "scripts/backend_pytest.py", "scripts/backend_inputs.py", "scripts/backend_ledger.py",
    "scripts/backend_staged.py", "scripts/check_temp.py", "scripts/staged_source.py",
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


def install_check_commit_hook(root: Path, env: dict[str, str], gate: str) -> list[str]:
    subprocess.run(["lefthook", "install", "--force"], cwd=root, env=env, check=True, capture_output=True, timeout=15)
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    env["LEFTHOOK_EXCLUDE"] = ",".join(name for name in commands if name != gate)
    return [
        "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--no-gpg-sign", "-qm", f"Test installed {gate} hook",
    ]


def commit_with_contracts(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    git(root, env, "config", "core.hooksPath", ".git/hooks")
    command = install_check_commit_hook(root, dict(env), "contracts")
    commands = yaml.safe_load((root / "lefthook.yml").read_text())["pre-commit"]["commands"]
    hook_env = {**env, "LEFTHOOK_EXCLUDE": ",".join(name for name in commands if name != "contracts")}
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


def backend_check(root: Path, env: dict[str, str], output: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], dict]:
    result = subprocess.run(
        ["./scripts/check.sh", "--gate", "pytest", "--output", str(output), *args],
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
export default defineConfig({{ test: {{ teardownTimeout: verifyPool ? 400 : 10000, projects: [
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
def vitest_checkout(vitest_template: Path, tmp_path: Path, hook_env: dict[str, str]) -> tuple[Path, dict[str, str]]:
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


def staged_checks(root: Path, env: dict[str, str], path: str) -> set[str]:
    changed = root / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.touch(exist_ok=True)
    git(root, env, "add", "--", path)
    try:
        result = run_pre_commit(root, env)
        assert result.returncode == 0, result.stdout + result.stderr
        return set(re.findall(r"EXECUTED:([a-z-]+)", result.stdout)) - {"backend-evidence", "vitest-evidence"}
    finally:
        git(root, env, "rm", "--cached", "-qf", "--", path)


# ── 1. Lefthook glob routing & contract trigger paths ────────────────────────


def test_unrelated_document_does_not_run_product_checks(hooks):
    root, env = hooks
    assert staged_checks(root, env, "docs/user-guide.md") == set()


def test_lefthook_routes_direct_nested_cross_directory_and_renamed_inputs(hooks):
    root, env = hooks
    cases = [
        ("web/src/components/ChatView.tsx", {"eslint", "tsc"}),
        ("web/vite.config.ts", {"eslint", "tsc"}),
        ("web/patches/pdfjs-dist@6.5.438.patch", {"eslint", "tsc"}),
        ("tests/fixtures/wiki-command-cases.json", {"eslint", "tsc"}),
        ("server/app_agent_client.js", {"eslint", "tsc", "contracts"}),
        ("server/models.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
        ("server/routers/nested/example.py", {"ruff", "mypy", "architecture-nag", "contracts"}),
        ("server/package-resource.json", {"contracts"}),
        ("tests/test_check_runner.py", {"ruff"}),
        ("scripts/check.sh", {"ruff"}),
        ("scripts/dump-openapi.py", {"ruff", "contracts"}),
        ("scripts/toolchain-env.sh", {"ruff", "eslint", "tsc", "contracts"}),
        ("lefthook.yml", {"ruff", "eslint", "tsc", "contracts"}),
        ("pyproject.toml", {"ruff", "mypy", "contracts"}),
        ("constraints-wiki.txt", {"contracts"}),
        ("web/bun.lock", {"eslint", "tsc", "contracts"}),
        ("web/src/api/contracts.ts", {"eslint", "tsc", "contracts"}),
        ("docs/implemented/memory.md", {"docs-index"}),
        ("docs/plans/example/plan.md", {"docs-index"}),
    ]
    for path, expected in cases:
        assert staged_checks(root, env, path) == expected, path

    # Renaming the generated contract out of its original path still triggers contracts.
    contract = root / "web/src/api/contracts.ts"
    contract.parent.mkdir(parents=True, exist_ok=True)
    contract.write_text("export type Payload = string;\n")
    git(root, env, "add", "--", "web/src/api/contracts.ts")
    commit_fixture(root, env)
    git(root, env, "mv", "--", "web/src/api/contracts.ts", "shifted-contract.md")
    result = run_pre_commit(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXECUTED:contracts" in result.stdout


def test_lefthook_and_contract_inputs_declare_expected_patterns():
    config = yaml.safe_load((PROJECT / "lefthook.yml").read_text())["pre-commit"]["commands"]
    assert set(config) >= {"ruff", "mypy", "eslint", "tsc", "vitest-evidence", "backend-evidence", "docs-index", "contracts"}
    assert config["eslint"]["glob"] == config["tsc"]["glob"]
    for required in (
        "web/release-entry-assets.mjs", "web/bun.lock", "web/patches/*.patch",
        "tests/fixtures/codex-file-change-result.json", "tests/fixtures/wiki-command-cases.json",
        "server/app_agent_client.js", "lefthook.yml", "scripts/toolchain-env.sh",
    ):
        assert required in config["eslint"]["glob"]
    assert set(SNAPSHOT_PATHS) <= set(HOOK_PATHS)
    for path in (
        "server", "scripts/dump-openapi.py", "scripts/generate-contracts.sh",
        "scripts/pytest_worker/sitecustomize.py", "scripts/check-contracts.sh",
        "scripts/contract_inputs.py", "scripts/snapshot-contract-source.py",
        "scripts/staged_source.py", "web/bunfig.toml", "web/src/api/contracts.ts",
    ):
        assert path in HOOK_PATHS


# ── 2. Backend input boundaries & staged checkout difference rules ───────────


@pytest.mark.parametrize(("path", "relevant"), [
    ("docs/guide.md", False),
    ("docs/reference/protocol.json", True),
    ("web/src/Chat.tsx", False),
    ("web/vite.config.ts", False),
    ("web/e2e/browser.spec.ts", False),
    ("web/src/lib/typedImportReplyReplay.json", True),
    ("web/src/lib/wsProducerFixtures.json", True),
    ("web/bun.lock", True),
    ("server/app_agent_client.js", True),
    ("tests/test_example_real.py", True),
    ("web/src/.gitattributes", True),
    (".env", False),
    ("unmapped.toml", True),
])
def test_backend_input_boundaries(path, relevant):
    assert backend_uses_path(path) is relevant


@pytest.mark.parametrize("difference", [
    "hidden", "ignored-deletion", "ignored-fixture", "ignored-link-target",
    "partial", "intent-to-add", "crlf", "symlink-chain",
])
def test_staged_differences_reject_checkout_mismatches_and_allow_managed_web_dist(pytest_checkout, tmp_path, difference):
    root, env = pytest_checkout
    output = tmp_path / "out"
    path = root / "tests/fixture.txt"
    path.write_text("present\n")
    (root / ".gitignore").write_text((root / ".gitignore").read_text() + "\ntests/fixture.txt\n")
    git(root, env, "add", "--", ".gitignore")
    if difference != "ignored-fixture":
        git(root, env, "add", "-f", "--", "tests/fixture.txt")
    if difference == "crlf":
        (root / ".gitattributes").write_text("tests/fixture.txt text eol=crlf\n")
        git(root, env, "add", "--", ".gitattributes")
    if difference == "symlink-chain":
        (root / "web/src").mkdir()
        path = root / "web/src/intermediate"
        path.symlink_to("../../tests/green.txt")
        (root / "tests/linked").symlink_to("../web/src/intermediate")
        (root / "tests/green.txt").write_text("green\n")
        (root / "tests/red.txt").write_text("red\n")
        git(root, env, "add", "--", "web/src/intermediate", "tests")
    commit_fixture(root, env)
    (root / "tests/test_gate.py").write_text("def test_staged(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")

    if difference == "hidden":
        git(root, env, "update-index", "--assume-unchanged", "tests/fixture.txt")
        path.write_text("hidden change\n")
    elif difference == "ignored-deletion":
        git(root, env, "rm", "--cached", "--", "tests/fixture.txt")
    elif difference == "ignored-link-target":
        path = root / "test-results/backend-fixture.txt"
        path.parent.mkdir()
        path.write_text("present\n")
        (root / ".git/info/exclude").write_text("test-results/\n")
        (root / "tests/linked.txt").symlink_to("../test-results/backend-fixture.txt")
        git(root, env, "add", "--", "tests/linked.txt")
    elif difference == "partial":
        path = root / "tests/test_gate.py"
        path.write_text(path.read_text() + "# unstaged\n")
    elif difference == "intent-to-add":
        path = root / "tests/test_added.py"
        path.write_text("def test_added(): pass\n")
        git(root, env, "add", "-N", "--", "tests/test_added.py")
    elif difference == "crlf":
        assert not subprocess.check_output(["git", "diff", "--name-only"], cwd=root, env=env)
    elif difference == "symlink-chain":
        path.unlink()
        path.symlink_to("../../tests/red.txt")
        git(root, env, "add", "--", "web/src/intermediate")
        path.unlink()
        path.symlink_to("../../tests/green.txt")

    def run_git(cwd, *args, input_bytes=None, env_override=None):
        return subprocess.check_output(["git", *args], cwd=cwd, input=input_bytes, env=env_override or env)

    snap = backend_inputs(root, output=output, run_filtered=lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env))
    mismatches = snap.staged_differences(root, lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env), generated_root="web/dist")
    expected_path = path.relative_to(root).as_posix()
    assert expected_path in mismatches

    # Managed web/dist assets stay fingerprinted without blocking staged commits once the mismatch is staged.
    if difference in {"ignored-fixture", "ignored-link-target"}:
        with (root / ".git/info/exclude").open("a") as exclude:
            exclude.write("\nweb/dist/\n")
        dist = root / "web/dist"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("<html></html>\n")
        git(root, env, "add", "-f", "--", expected_path)
        fixed = backend_inputs(root, output=output)
        assert "web/dist/index.html" in fixed.files
        assert fixed.staged_differences(root, lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env), generated_root="web/dist") == set()
    elif difference == "crlf":
        path.unlink()
        git(root, env, "checkout-index", "--", "tests/fixture.txt")
        assert path.read_bytes() == b"present\r\n"
        fixed = backend_inputs(root, output=output)
        assert fixed.staged_differences(root, lambda cwd, *a, input_bytes=None, env=None: run_git(cwd, *a, input_bytes=input_bytes, env_override=env), generated_root="web/dist") == set()


def test_index_link_resolution_decides_skip_versus_reject(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    fixtures = root / "web/src"
    fixtures.mkdir()
    original = fixtures / "index fixture.md"
    alternative = fixtures / "worktree fixture.md"
    original.write_text("green\n")
    alternative.write_text("green\n")
    link = root / "tests/fixture"
    link.symlink_to("../web/src/index fixture.md")
    git(root, env, "add", "--", "tests", "web/src")
    commit_fixture(root, env)
    link.unlink()
    link.symlink_to("../web/src/worktree fixture.md")

    (root / "CHANGELOG.md").write_text("Documentation only\n")
    git(root, env, "add", "--", "CHANGELOG.md")
    snap = backend_inputs(root, output=tmp_path / "out1")
    assert not snap.git.has_staged_backend(root, snap.dependencies)

    original.write_text("red\n")
    git(root, env, "add", "--", "web/src/index fixture.md")
    snap2 = backend_inputs(root, output=tmp_path / "out2")
    assert snap2.git.has_staged_backend(root, snap2.dependencies)
    assert "tests/fixture" in snap2.staged_differences(root, runner.git_bytes, generated_root="web/dist")


# ── 3. Backend ledger rules, validation seams & native pytest representatives ─


def test_backend_ledger_rules_and_invalidation_seams(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    (root / "tests/test_gate.py").write_text("def test_one(): pass\n")
    (root / "tests/test_other.py").write_text("def test_two(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)

    calls: list[tuple[str, ...]] = []
    outcomes: list[tuple[set[str], dict[str, list[str]]] | None] = []

    def fake_native(gate, output, row, snapshot, save, targets, caller):
        calls.append(targets)
        row.update(status="passed", returncode=0, counts={"total": 2, "passed": 2, "failed": 0, "errors": 0, "skipped": 0},
                   report=str(output / "pytest.xml"), execution_context=str(output / f"{gate.id}-execution.json"))
        if outcomes:
            return outcomes.pop(0)
        return ({"tests/test_gate.py", "tests/test_other.py"} if targets == ("tests/",) else set(targets)), {}

    monkeypatch.setattr(runner, "run_native_backend", fake_native)
    gate = make_backend_gate(root)
    ledger_path = root / ".git/octopus-check/backend.json"

    # Incompatible ledger version triggers a fresh full run.
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text('{"version": 99}')
    assert read_ledger(ledger_path) is None
    assert runner.run_checks(root, [gate], tmp_path / "incompat") == 0
    assert calls == [("tests/",)]

    # --fresh failure to unlink ledger fails before dispatching pytest.
    ledger_path.unlink()
    ledger_path.mkdir()
    assert runner.run_checks(root, [gate], tmp_path / "fresh-fail", fresh=True) == 1
    assert len(calls) == 1
    ledger_path.rmdir()
    assert runner.run_checks(root, [gate], tmp_path / "rebuild-clean") == 0
    assert len(calls) == 2

    # Clean HEAD switch changing a test file rebuilds; docs-only commit still reuses.
    (root / "tests/test_gate.py").write_text("def test_v2(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    commit_fixture(root, env)
    assert runner.run_checks(root, [gate], tmp_path / "head-test-change") == 0
    assert calls[-1] == ("tests/",)
    (root / "CHANGELOG.md").write_text("Docs only\n")
    git(root, env, "add", "--", "CHANGELOG.md")
    commit_fixture(root, env)
    assert runner.run_checks(root, [gate], tmp_path / "head-docs-only") == 0
    assert len(calls) == 3  # Reused without running pytest.

    # New test-case import is rejected before supplementing.
    (root / "tests/test_gate.py").write_text("from tests.test_other import test_two\ndef test_v2(): test_two()\n")
    assert runner.run_checks(root, [gate], tmp_path / "bad-import") == 1
    bad_gate = json.loads((tmp_path / "bad-import/results.json").read_text())["gates"][0]
    assert "tests.test_other:test_two" in bad_gate["reason"]
    assert len(calls) == 3

    # Incremental file losing its last selected test triggers pytest-rebuild.
    (root / "tests/test_gate.py").write_text("import pytest\n@pytest.mark.real\ndef test_live(): pass\n")
    outcomes.extend([(set(), {}), ({"tests/test_other.py"}, {})])
    assert runner.run_checks(root, [gate], tmp_path / "live-only") == 0
    assert calls[-2:] == [("tests/test_gate.py",), ("tests/",)]
    rebuilt = json.loads((tmp_path / "live-only/results.json").read_text())["gates"][0]
    assert rebuilt["reason"] == "an incremental file no longer has selected tests"
    # Subsequent edit to the unselected live file invalidates shared inputs.
    (root / "tests/test_gate.py").write_text("import pytest\n@pytest.mark.real\ndef test_live(): assert True\n")
    outcomes.append(({"tests/test_other.py"}, {}))
    assert runner.run_checks(root, [gate], tmp_path / "live-edit") == 0
    assert json.loads((tmp_path / "live-edit/results.json").read_text())["gates"][0]["reason"] == "shared backend inputs changed"

    # Ledger publication failure preserves pass with cache_warning; next run supplements.
    (root / "tests/test_other.py").write_text("def test_two_b(): pass\n")
    real_atomic = runner.atomic_json

    def fail_ledger_publish(path, value, **kwargs):
        if path.name == "backend.json" and "tests/test_other.py" in value["passed"]:
            raise OSError("unwritable ledger")
        return real_atomic(path, value, **kwargs)

    monkeypatch.setattr(runner, "atomic_json", fail_ledger_publish)
    assert runner.run_checks(root, [gate], tmp_path / "pub-fail") == 0
    pub_row = json.loads((tmp_path / "pub-fail/results.json").read_text())["gates"][0]
    assert pub_row["cache_warning"]
    monkeypatch.setattr(runner, "atomic_json", real_atomic)
    assert runner.run_checks(root, [gate], tmp_path / "pub-retry") == 0
    retry_row = json.loads((tmp_path / "pub-retry/results.json").read_text())["gates"][0]
    assert (retry_row["action"], retry_row["executed_files"]) == ("supplement", 1)

    # Cold --release and linked worktree never share or overwrite the primary worktree ledger.
    before_bytes = ledger_path.read_bytes()
    assert runner.run_checks(root, [gate], tmp_path / "cold", cold=True) == 0
    assert ledger_path.read_bytes() == before_bytes
    linked = tmp_path / "linked-wt"
    git(root, env, "worktree", "add", "--detach", str(linked))
    try:
        (linked / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        assert runner.run_checks(linked, [make_backend_gate(linked)], tmp_path / "linked-run") == 0
        linked_row = json.loads((tmp_path / "linked-run/results.json").read_text())["gates"][0]
        assert linked_row["reason"] == "no usable backend ledger"
    finally:
        git(root, env, "worktree", "remove", "--force", str(linked))

    # Edit during environment recheck or later joint gate fails the run without publishing.
    edited = False
    target_file = root / "tests/test_other.py"

    def mutating_env(*_):
        nonlocal edited
        if edited:
            target_file.write_text("def test_drift(): assert False\n")
        else:
            edited = True
        return "fixed-env"

    monkeypatch.setattr(runner, "formal_inputs", mutating_env)
    assert runner.run_checks(root, [gate], tmp_path / "env-drift", fresh=True) == 1
    drift_report = json.loads((tmp_path / "env-drift/results.json").read_text())
    assert drift_report["inputs_changed"] and drift_report["changed_paths"] == ["tests/test_other.py"]
    assert not ledger_path.exists()

    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    later_gate = runner.Gate(
        "docs-index", "later",
        (sys.executable, "-c", 'from pathlib import Path; Path("tests/test_other.py").write_text("def test_later(): pass\\n")'),
        root, "later",
    )
    assert runner.run_checks(root, [gate, later_gate], tmp_path / "joint-drift") == 1
    joint = json.loads((tmp_path / "joint-drift/results.json").read_text())
    assert joint["inputs_changed"] and joint["changed_paths"] == ["tests/test_other.py"]


@pytest.mark.parametrize(("mutation", "expected_error"), [
    ("empty", "collected no selected tests"),
    ("collection-failure", "Native pytest collection failed"),
    ("mismatched-collection", "Actual pytest collection"),
    ("missing-phases", "Actual pytest results: missing"),
    ("worker-crash", "workers did not finish normally"),
    ("worker-nonzero-proc", "process exited with status 9"),
    ("missing-worker-event", "Native pytest worker shutdown: missing"),
    ("swallowed-sessionfinish", "failed during execution or shutdown"),
    ("unverified-plugin", "Cannot verify native pytest plugin inputs"),
])
def test_native_backend_validation_seams_reject_incomplete_evidence(mutation, expected_error):
    nodeid = "tests/test_a.py::test_ok"
    data = {
        "pytest_main_completed": True,
        "session_finish_completed": True,
        "workers_started": 1,
        "worker_crashes": [],
        "collection_workers": ["gw0"],
        "collections": {"gw0": [nodeid]},
        "collection_skips": [],
        "workers": {"gw0": {"exit_code": 0, "stopped": False, "process_returncode": 0, "pid": 1234}},
        "phases": {nodeid: [
            {"phase": "setup", "outcome": "passed", "xfail": False, "worker": "gw0", "index": 0, "duration_seconds": 0.0, "teardown_error": None},
            {"phase": "call", "outcome": "passed", "xfail": False, "worker": "gw0", "index": 0, "duration_seconds": 0.0, "teardown_error": None},
            {"phase": "teardown", "outcome": "passed", "xfail": False, "worker": "gw0", "index": 0, "duration_seconds": 0.0, "teardown_error": False},
        ]},
        "failures": [],
        "exit_code": 0,
        "checkout_plugins": [],
        "unverified_plugins": [],
    }
    events = [{
        "worker": "gw0", "pid": 1234, "exit_code": 0, "session_finish_completed": True,
        "errors": [], "exception": None, "session_finish_error": None,
        "checkout_plugins": [], "unverified_plugins": [],
    }]
    junit = (
        b'<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0">'
        b'<testcase classname="tests.test_a" name="test_ok">'
        b'<properties><property name="octopus.pytest.nodeid" value="&quot;tests/test_a.py::test_ok&quot;"/></properties>'
        b'</testcase></testsuite></testsuites>'
    )
    if mutation == "empty":
        data["collections"] = {"gw0": []}
    elif mutation == "collection-failure":
        data["failures"].append({"nodeid": "tests/test_a.py", "phase": "collection", "worker": "gw0"})
    elif mutation == "mismatched-collection":
        data["collections"]["gw0"] = [nodeid, "tests/test_a.py::test_extra"]
    elif mutation == "missing-phases":
        data["phases"] = {}
    elif mutation == "worker-crash":
        data["worker_crashes"].append({"worker": "gw0", "error": "crashed"})
    elif mutation == "worker-nonzero-proc":
        data["workers"]["gw0"]["process_returncode"] = 9
    elif mutation == "missing-worker-event":
        events = []
    elif mutation == "swallowed-sessionfinish":
        events[0]["session_finish_completed"] = False
    elif mutation == "unverified-plugin":
        events[0]["unverified_plugins"] = ["/outside/plugin.py"]

    with pytest.raises(ValueError, match=expected_error):
        if mutation in {"empty", "collection-failure"}:
            native_cases(data)
        elif mutation in {"missing-worker-event", "swallowed-sessionfinish", "unverified-plugin"}:
            native_worker_inputs(data, events)
        else:
            cases = [PytestCase("tests/test_a.py", nodeid)]
            validate_execution(cases, data, 0, junit)


def test_local_backend_reuses_green_run_and_invalidates_on_shared_conftest(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text(
        "import os\ndef test_passes(): assert os.environ['OCTOPUS_ENV_FILE'] == '/dev/null'\n"
    )
    (root / ".env").symlink_to(tmp_path / "outside.env")
    controllers = tmp_path / "controllers"
    (root / "tests/conftest.py").write_text(f"""
from pathlib import Path
def pytest_sessionstart(session):
    if not hasattr(session.config, "workerinput"):
        with Path({str(controllers)!r}).open("a") as trace:
            trace.write("controller\\n")
""")
    result, first = backend_check(root, env, tmp_path / "first")
    assert result.returncode == 0 and first["action"] == "run", result.stdout + result.stderr

    # Unrelated docs/frontend edits keep warm reuse at 0 pytest controllers.
    (root / "docs").mkdir()
    (root / "docs/guide.md").write_text("Edited guide")
    (root / "web/src").mkdir()
    (root / "web/src/Chat.tsx").write_text("export const name = 'UI';\n")
    result, warm = backend_check(root, env, tmp_path / "unchanged")
    assert result.returncode == 0 and warm["action"] == "reuse", result.stdout + result.stderr
    assert controllers.read_text().splitlines() == ["controller"]

    # An ignored root conftest invalidates the shared key and triggers a full rebuild.
    with (root / ".git/info/exclude").open("a") as excludes:
        excludes.write("\n/conftest.py\n")
    (root / "conftest.py").write_text("raise RuntimeError('new root pytest config')\n")
    snap_after = backend_inputs(root, output=tmp_path / "invalidated")
    ledger = read_ledger(root / ".git/octopus-check/backend.json")
    assert ledger is not None and "conftest.py" in snap_after.files
    assert ledger.shared_key != snap_after.shared_key(ledger.files, "any-env")
    result, invalid = backend_check(root, env, tmp_path / "invalidated")
    assert result.returncode == 1 and invalid["action"] == "run"
    assert "new root pytest config" in Path(invalid["log"]).read_text()


def test_backend_partial_publish_supplement_and_flaky_retest(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    ready = tmp_path / "provider-ready"
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_flaky(): assert Path({str(ready)!r}).is_file()\n"
    )
    (root / "tests/test_other.py").write_text("def test_pass(): pass\n")
    gate = make_backend_gate(root)

    out_fail = tmp_path / "failed"
    assert runner.run_checks(root, [gate], out_fail) == 1
    [first] = json.loads((out_fail / "results.json").read_text())["gates"]
    assert first["counts"]["passed"] == 1 and first["failed_nodes"] == ["tests/test_gate.py::test_flaky"]

    ready.touch()
    out_pass = tmp_path / "retest"
    assert runner.run_checks(root, [gate], out_pass) == 0
    [second] = json.loads((out_pass / "results.json").read_text())["gates"]
    assert (second["action"], second["executed_files"], second["reused_files"]) == ("supplement", 1, 1)
    execution = json.loads(Path(second["execution_context"]).read_text())
    assert execution["targets"] == ["tests/test_gate.py"]
    assert list(execution["phases"]) == ["tests/test_gate.py::test_flaky"]
    original = json.loads(Path(second["retest_report"]).read_text())
    assert original["tests/test_gate.py"]["nodes"] == first["failed_nodes"]
    assert original["tests/test_gate.py"]["report"] == first["report"]


def test_timing_write_failure_keeps_pass_uncached(pytest_checkout, tmp_path, monkeypatch):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    ready = tmp_path / "ready"
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_pass(): assert Path({str(ready)!r}).exists()\n"
    )
    with (root / "scripts/pytest_worker/sitecustomize.py").open("a") as startup:
        startup.write("""
import os
if os.environ.get("FIXTURE_NO_TIMING"):
    original_open = Path.open
    def broken_timing(self, mode="r", *args, **kwargs):
        if self.name.endswith("-execution-timing.jsonl") and mode == "xb":
            raise OSError("fixture timing write failure")
        return original_open(self, mode, *args, **kwargs)
    Path.open = broken_timing
""")
    gate = make_backend_gate(root)
    assert runner.run_checks(root, [gate], tmp_path / "initial") == 1
    ready.touch()
    monkeypatch.setenv("FIXTURE_NO_TIMING", "1")
    assert runner.run_checks(root, [gate], tmp_path / "timing-fault") == 0
    [fault_gate] = json.loads((tmp_path / "timing-fault/results.json").read_text())["gates"]
    assert fault_gate["counts"]["passed"] == 1 and fault_gate["cache_warning"] and fault_gate["retest_report"]
    ledger = json.loads((root / ".git/octopus-check/backend.json").read_text())
    assert not ledger["passed"] and "tests/test_gate.py" in ledger["failed"]
    parsed = read_ledger(root / ".git/octopus-check/backend.json")
    assert parsed is not None
    assert parsed.pending(root, backend_inputs(root, output=tmp_path / "check-pending"))[1] == ("tests/test_gate.py",)


def test_cold_release_runs_one_controller_and_rejects_ignored_drift(pytest_checkout, tmp_path, monkeypatch):
    root, env = pytest_checkout
    tests = root / "tests"
    (tests / "test_gate.py").write_text("def test_core(): pass\n")
    (tests / "test_wiki_probe.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip\ndef test_skip(): pass\n"
        "@pytest.mark.xfail(reason='')\ndef test_xfail(): assert False\n"
        "@pytest.mark.xfail\ndef test_xpass(): pass\n"
    )
    controllers = tmp_path / "controllers.txt"
    (tests / "conftest.py").write_text(f"""
from pathlib import Path
def pytest_sessionstart(session):
    if not hasattr(session.config, 'workerinput'):
        with Path({str(controllers)!r}).open('a') as stream:
            print(session.config.args, file=stream)
""")
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    output = tmp_path / "release-cold"
    result = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert controllers.read_text().splitlines() == ["['tests/']"]
    evidence = json.loads((output / "results.json").read_text())
    assert evidence["success"] and evidence["inputs_changed"] is False
    assert {"head", "inputs_sha256", "env_sha256"} <= evidence.keys()
    assert {"inputs_before", "inputs_after"}.isdisjoint(evidence)
    [gate] = evidence["gates"]
    assert gate["counts"] == {"total": 4, "passed": 2, "failed": 0, "skipped": 2, "errors": 0}
    assert {"argv", "modules"}.isdisjoint(gate)
    assert len(ET.parse(gate["report"]).findall(".//testcase")) == 4
    diagnostics = json.loads((output / "pytest-execution.json").read_text())
    assert diagnostics["workers_started"] == 2 and diagnostics["distribution"] == "loadfile"

    # Cold --ci with worksteal detects ignored fixture drift after execution.
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    fixture = tests / "generated.json"
    fixture.write_text("1")
    (root / ".gitignore").write_text("tests/generated.json\n")
    (tests / "test_gate.py").write_text(
        f"from pathlib import Path\ndef test_edit(): Path({str(fixture)!r}).write_text('2')\n"
    )
    drift_out = tmp_path / "ci-drift"
    assert runner.run_checks(root, [make_backend_gate(root, dist="worksteal")], drift_out, cold=True) == 1
    drift = json.loads((drift_out / "results.json").read_text())
    assert drift["inputs_changed"] and not drift["success"]
    assert "tests/generated.json" in drift["evidence_errors"][0]
    assert json.loads((drift_out / "pytest-execution.json").read_text())["distribution"] == "worksteal"


def test_local_release_publishes_backend_ledger_for_commit_reuse_while_ci_and_failures_do_not(
    pytest_checkout, tmp_path,
):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    git(root, env, "add", "tests/test_gate.py")
    git(root, env, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline test")
    (root / "tests/test_gate.py").write_text("def test_ok(): assert 1 + 1 == 2\n")
    git(root, env, "add", "tests/test_gate.py")

    ledger_path = root / ".git/octopus-check/backend.json"
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"

    # --ci cold run never writes the local ledger.
    ci_out = tmp_path / "ci-run"
    ci_res = subprocess.run(
        ["./scripts/check.sh", "--ci", "--gate", "pytest", "--output", str(ci_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert ci_res.returncode == 0, ci_res.stdout + ci_res.stderr
    assert not ledger_path.exists()

    # Local --release runs cold, publishes the verified pass, and git commit reuses it with 0 pytest runs.
    rel_out = tmp_path / "release-run"
    rel_res = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(rel_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert rel_res.returncode == 0, rel_res.stdout + rel_res.stderr
    assert ledger_path.is_file()

    commit_out = tmp_path / "commit-reuse"
    commit_res = subprocess.run(
        ["./scripts/check.sh", "--staged-backend", "--output", str(commit_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert commit_res.returncode == 0, commit_res.stdout + commit_res.stderr
    [commit_gate] = json.loads((commit_out / "results.json").read_text())["gates"]
    assert commit_gate["action"] == "reuse" and commit_gate["executed_files"] == 0

    # A second --release still runs cold even when the ledger is warm.
    rel2_out = tmp_path / "release-still-cold"
    rel2_res = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(rel2_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert rel2_res.returncode == 0, rel2_res.stdout + rel2_res.stderr
    [rel2_gate] = json.loads((rel2_out / "results.json").read_text())["gates"]
    assert rel2_gate["action"] == "run" and rel2_gate["reused_files"] == 0

    # Unwritable ledger directory records cache_warning without failing --release.
    ledger_dir = root / ".git/octopus-check"
    ledger_path.unlink()
    ledger_dir.chmod(0o500)
    try:
        warn_out = tmp_path / "release-warn"
        warn_res = subprocess.run(
            ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(warn_out)],
            cwd=root, env=env, text=True, capture_output=True, timeout=30,
        )
        assert warn_res.returncode == 0, warn_res.stdout + warn_res.stderr
        [warn_gate] = json.loads((warn_out / "results.json").read_text())["gates"]
        assert warn_gate["cache_warning"]
    finally:
        ledger_dir.chmod(0o700)

    # A failing --release with all files failing revokes any prior pass and leaves no ledger.
    (root / "tests/test_gate.py").write_text("def test_fail(): assert False\n")
    fail_out = tmp_path / "release-fail"
    fail_res = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(fail_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert fail_res.returncode != 0
    assert not ledger_path.exists()

    # Ordinary assertion failure in one file preserves completed passing files in the local ledger
    # while keeping the failing file pending for local incremental retest (and --release stays failed).
    flake_flag = tmp_path / "pass-now"
    (root / "tests/test_pass.py").write_text("def test_other(): assert True\n")
    (root / "tests/test_gate.py").write_text(
        f"from pathlib import Path\ndef test_flaky(): assert Path({str(flake_flag)!r}).exists()\n"
    )
    git(root, env, "add", "tests/test_pass.py", "tests/test_gate.py")
    partial_out = tmp_path / "release-partial"
    partial_res = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "pytest", "--output", str(partial_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert partial_res.returncode != 0
    assert ledger_path.is_file()
    saved = json.loads(ledger_path.read_text())
    assert "tests/test_pass.py" in saved["passed"]
    assert "tests/test_gate.py" not in saved["passed"]
    assert "tests/test_gate.py" in saved["failed"]

    # Local --gate pytest runs only the failing file and records it as retest_passed_files on unchanged inputs.
    flake_flag.write_text("ok\n")
    retest_out = tmp_path / "local-retest"
    retest_res = subprocess.run(
        ["./scripts/check.sh", "--gate", "pytest", "--output", str(retest_out)],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    assert retest_res.returncode == 0, retest_res.stdout + retest_res.stderr
    [retest_gate] = json.loads((retest_out / "results.json").read_text())["gates"]
    assert retest_gate["executed_files"] == 1 and retest_gate["reused_files"] == 1
    assert retest_gate["retest_passed_files"] == ["tests/test_gate.py"]
    assert ledger_path.is_file()


@pytest.mark.parametrize(("scenario", "test", "hooks_code", "reason"), [
    ("collection", "def test_invalid(: pass", "", "collection"),
    ("crash", "def test_crash(): os._exit(7)", "", "workers did not finish normally"),
    ("late-zero-exit", "def test_ok(): pass", """
def pytest_unconfigure(config):
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw0':
        os._exit(0)
""", "worker shutdown: missing"),
    ("outer-wrapper-exception", "def test_ok(): pass", """
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    result = yield
    if getattr(config, 'workerinput', {}).get('workerid') == 'gw0':
        raise RuntimeError('outer worker wrapper failed')
    return result
""", "worker"),
    ("hidden-teardown", """
@pytest.fixture
def broken_finalizer():
    yield
    raise RuntimeError('unexpected finalizer error')

@pytest.mark.xfail
def test_xfail_teardown(broken_finalizer):
    assert False
""", "", "unexpected teardown exception"),
])
def test_native_backend_rejects_real_worker_collection_and_teardown_faults(
    pytest_checkout, tmp_path, monkeypatch, scenario, test, hooks_code, reason,
):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (root / "tests/test_gate.py").write_text(f"import os\nimport pytest\n{test}\n")
    (root / "tests/conftest.py").write_text(f"import os\nimport pytest\n{hooks_code}\n")
    output = tmp_path / "fault"
    assert runner.run_checks(root, [make_backend_gate(root)], output, cold=True) == 1
    summary = json.loads((output / "results.json").read_text())
    [gate] = summary["gates"]
    assert not summary["success"] and gate["status"] == "failed"
    assert reason in gate["reason"], gate
    if scenario == "collection":
        diagnostics = json.loads((output / "pytest-execution.json").read_text())
        [failure] = [item for item in diagnostics["failures"] if item["nodeid"] == "tests/test_gate.py"]
        assert failure["phase"] == "collection" and failure["worker"] in {"gw0", "gw1"} and "SyntaxError" in failure["error"]
    elif scenario == "outer-wrapper-exception":
        events = (output / "pytest-execution-worker-events.jsonl").read_text().splitlines()
        assert any("outer worker wrapper failed" in (json.loads(line)["exception"] or "") for line in events)
    elif scenario == "hidden-teardown":
        diagnostics = json.loads((output / "pytest-execution.json").read_text())
        [nodeid] = gate["failed_nodes"]
        assert nodeid == "tests/test_gate.py::test_xfail_teardown"
        assert "unexpected finalizer error" in diagnostics["raw_teardown_failures"][nodeid]


def test_phase_timing_fault_preserves_formal_failure_evidence(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    startup = root / "scripts/pytest_worker"
    evidence = tmp_path / "execution.json"
    timing_stream = tmp_path / "execution-timing.jsonl"
    junit = tmp_path / "report.xml"
    (root / "tests/test_neighbor.py").write_text("def test_neighbor(): pass\n")
    with (startup / "sitecustomize.py").open("a") as stream:
        stream.write(f"""
open_path = Path.open
def fail_timing_output(self, mode="r", *args, **kwargs):
    if self == Path({str(timing_stream)!r}) and mode == "xb":
        open_path(self, mode).close()
        return open_path(Path("/dev/full"), "wb", buffering=0)
    return open_path(self, mode, *args, **kwargs)
Path.open = fail_timing_output
""")
    env.update(PYTHONPATH=os.pathsep.join(map(str, (startup, root))), OCTOPUS_FORMAL_PYTEST_ROOT=str(root))
    with Path("/dev/full").open("wb", buffering=0) as full:
        process = run_diagnostics(
            root, env, evidence, "-m", "pytest", "-n", "2", "--dist=loadfile", "--max-worker-restart=0",
            f"--junitxml={junit}", "-q", "tests/test_gate.py", "tests/test_neighbor.py",
            native_backend=True, stderr=full,
        )
    assert process.returncode == 1, process.stdout
    execution = json.loads(evidence.read_text())
    assert execution["exit_code"] == 1 and execution["pytest_main_completed"] and len(execution["workers"]) == 2
    [failure] = execution["failures"]
    assert failure["phase"] == "call" and "expected fixture failure" in failure["error"]
    assert len(ET.parse(junit).findall(".//failure")) == 1
    assert json.loads((tmp_path / "execution-timing.json").read_text()) == {
        "exit_code": 1, "row_count": None, "stream_closed": True, "complete": False,
    }


# ── 4. Real git commit backend hook: reuse, supplement, rejection & cancel ───


def test_real_commit_backend_hook_reuses_supplements_and_rejects_partial_staging(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    (root / "tests/test_gate.py").write_text("def test_green(): pass\n")
    alternate_index = tmp_path / "alternate-index"
    shutil.copyfile(root / ".git/index", alternate_index)
    command = install_check_commit_hook(root, env, "backend-evidence")
    result, _ = backend_check(root, env, tmp_path / "local")
    assert result.returncode == 0, result.stdout + result.stderr

    # Unrelated unstaged frontend file is allowed; covered alternate index starts 0 pytest.
    (root / "web/src").mkdir()
    (root / "web/src/browser.ts").write_text("export const answer = 42;\n")
    active = {**env, "GIT_INDEX_FILE": str(alternate_index)}
    git(root, active, "add", "--", "tests/test_gate.py")
    out_reuse = tmp_path / "commit-reuse"
    result = subprocess.run(command, cwd=root, env={**active, "OCTOPUS_PYTEST_OUTPUT": str(out_reuse)},
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    [gate] = json.loads((out_reuse / "results.json").read_text())["gates"]
    assert (gate["action"], gate["executed_files"], gate["reused_files"]) == ("reuse", 0, 1)
    assert not (out_reuse / "pytest-execution.json").exists()

    # Related partial staging is rejected before pytest starts.
    (root / "tests/test_gate.py").write_text("def test_v2(): pass\n")
    git(root, env, "add", "--", "tests/test_gate.py")
    (root / "tests/test_gate.py").write_text("def test_v2(): pass\n# unstaged\n")
    out_partial = tmp_path / "commit-partial"
    rejected = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(out_partial)},
                              text=True, capture_output=True, timeout=30)
    assert rejected.returncode == 1
    [rejected_gate] = json.loads((out_partial / "results.json").read_text())["gates"]
    assert "tests/test_gate.py" in rejected_gate["reason"]
    assert not (out_partial / "pytest-execution.json").exists()

    # Staging the full edit supplements automatically and commits.
    git(root, env, "add", "--", "tests/test_gate.py")
    out_supp = tmp_path / "commit-supplement"
    committed = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(out_supp)},
                               text=True, capture_output=True, timeout=30)
    assert committed.returncode == 0, committed.stdout + committed.stderr
    [supp_gate] = json.loads((out_supp / "results.json").read_text())["gates"]
    assert (supp_gate["action"], supp_gate["executed_files"]) == ("supplement", 1)


def test_real_commit_retires_pytest_on_git_cancel_and_revokes_stale_passes(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    test = root / "tests/test_gate.py"
    original = "def test_initial(): pass\n"
    test.write_text(original)
    (root / "tests/test_other.py").write_text("def test_other(): pass\n")
    git(root, env, "add", "--", "tests")
    commit_fixture(root, env)
    command = install_check_commit_hook(root, env, "backend-evidence")
    result, _ = backend_check(root, env, tmp_path / "initial")
    assert result.returncode == 0, result.stdout + result.stderr

    ready = tmp_path / "ready"
    test.write_text(f"""
import json, os, subprocess, sys, time
from pathlib import Path
def test_in_progress():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"], start_new_session=True)
    state = json.dumps([os.getpid(), child.pid, os.environ["OCTOPUS_CHECK_RUNTIME"]])
    marker = Path({str(ready)!r})
    marker.with_suffix(".tmp").write_text(state)
    marker.with_suffix(".tmp").replace(marker)
    time.sleep(15)
""")
    git(root, env, "add", "--", "tests/test_gate.py")
    output = tmp_path / "in-flight"
    with subprocess.Popen(command, cwd=root, env={**env, "OCTOPUS_PYTEST_OUTPUT": str(output)},
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            worker, child, temporary = json.loads(ready.read_text())
            process.terminate()
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode, stdout + stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=20)
    assert all(not Path(f"/proc/{pid}").exists() for pid in (worker, child))
    assert not Path(temporary).exists()
    assert json.loads((output / "results.json").read_text())["state"] == "interrupted"

    # Reverting to the previously passing version still requires rerunning the revoked file.
    test.write_text(original)
    ledger = read_ledger(root / ".git/octopus-check/backend.json")
    assert ledger is not None
    assert "tests/test_gate.py" not in ledger.passed and "tests/test_other.py" in ledger.passed
    assert ledger.pending(root, backend_inputs(root, output=tmp_path / "after-revert"))[1] == ("tests/test_gate.py",)


@pytest.mark.parametrize("event", ["publish", "reuse", "final-publish", "final-reuse", "final-skip", "attributes"])
def test_staged_finalization_rejects_late_index_and_attribute_changes(pytest_checkout, tmp_path, monkeypatch, event):
    root, env = pytest_checkout
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    test = root / "tests/test_gate.py"
    if event == "attributes":
        (root / "tests/fixture.txt").write_bytes(b"present\n")
    test.write_text("def test_staged(): pass\n")
    git(root, env, "add", "--", "tests")
    if event == "final-skip":
        commit_fixture(root, env)
        (root / "CHANGELOG.md").write_text("Documentation only\n")
        git(root, env, "add", "--", "CHANGELOG.md")

    def fake_native(gate, output, row, snapshot, save, targets, caller):
        if event == "attributes":
            (root / ".git/info/attributes").write_text("tests/fixture.txt text eol=crlf\n")
        row.update(status="passed", returncode=0, counts={"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0},
                   report=str(output / "pytest.xml"))
        return {"tests/test_gate.py"}, {}

    monkeypatch.setattr(runner, "run_native_backend", fake_native)
    gate = make_backend_gate(root)
    ledger = root / ".git/octopus-check/backend.json"
    prior = None
    if event in ("reuse", "final-reuse"):
        assert runner.run_checks(root, [gate], tmp_path / "local") == 0
        prior = ledger.read_bytes()

    real_atomic = runner.atomic_json

    def stage_late_edit():
        test.write_text("def test_changed(): assert False\n")
        git(root, env, "add", "--", "tests/test_gate.py")

    def save_with_late_edit(path, value, **options):
        if (event in ("final-publish", "final-reuse", "final-skip") and path.name == "results.json"
                and value["state"] == "complete" and value["success"]):
            stage_late_edit()
        if event == "publish" and path.name == "backend.json" and value["passed"]:
            check = options["before_replace"]

            def before_replace():
                stage_late_edit()
                return check()

            options["before_replace"] = before_replace
        real_atomic(path, value, **options)
        if (event == "reuse" and path.name == "results.json" and value["state"] == "incomplete"
                and value["gates"][0].get("action") == "reuse" and not value["inputs_changed"]):
            stage_late_edit()

    monkeypatch.setattr(runner, "atomic_json", save_with_late_edit)
    out = tmp_path / "late"
    assert runner.run_checks(root, [gate], out, staged=True) == 1
    report = json.loads((out / "results.json").read_text())
    assert report["inputs_changed"] and not report["success"]
    assert report["changed_paths"] == ["tests/fixture.txt" if event == "attributes" else "tests/test_gate.py"]
    if event == "final-skip":
        assert report["gates"][0]["action"] == "skip" and not ledger.exists()
    elif prior is None:
        assert not ledger.exists()
    else:
        assert ledger.read_bytes() == prior


def test_real_commit_guards_final_git_filter_on_cancel(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    counts, ready, release = (tmp_path / name for name in ("filter-count", "filter-ready", "filter-release"))
    filtr = tmp_path / "filter.py"
    filtr.write_text(f"""
import os, sys, time
from pathlib import Path
contents = sys.stdin.buffer.read()
counts = Path({str(counts)!r})
number = int(counts.read_text()) + 1 if counts.is_file() else 1
counts.write_text(str(number))
if number == 2:
    marker = Path({str(ready)!r})
    marker.with_suffix(".tmp").write_text(str(os.getpid()))
    marker.with_suffix(".tmp").replace(marker)
    until = time.monotonic() + 25
    while not Path({str(release)!r}).exists() and time.monotonic() < until:
        time.sleep(0.02)
sys.stdout.buffer.write(contents)
""")
    (root / ".gitattributes").write_text("tests/fixture.txt filter=fixture\n")
    (root / "tests/fixture.txt").write_text("green\n")
    (root / "tests/test_gate.py").write_text("def test_pass(): pass\n")
    git(root, env, "config", "filter.fixture.smudge", shlex.join([sys.executable, str(filtr)]))
    git(root, env, "add", "--", ".gitattributes", "tests")
    command = install_check_commit_hook(root, env, "backend-evidence")
    output = tmp_path / "commit"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    hook_env = {**env, "OCTOPUS_PYTEST_OUTPUT": str(output), "TMPDIR": str(scratch)}
    with subprocess.Popen(command, cwd=root, env=hook_env, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as git_process:
        try:
            until = time.monotonic() + 15
            while not ready.exists() and git_process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert ready.exists(), git_process.poll()
            pid = int(ready.read_text())
            assert len(list(scratch.glob("octopus-converted-inputs-*"))) == 1
            git_process.terminate()
            stdout, stderr = git_process.communicate(timeout=10)
            assert git_process.returncode, stdout + stderr
        finally:
            release.touch()
            if git_process.poll() is None:
                git_process.kill()
            git_process.communicate(timeout=30)

    assert not Path(f"/proc/{pid}").exists()
    assert not list(scratch.glob("octopus-converted-inputs-*"))
    report = json.loads((output / "results.json").read_text())
    assert not report["success"] and report["state"] == "interrupted"
    assert not (root / ".git/octopus-check/backend.json").exists()


# ── 5. Focused pytest diagnostics & incremental failure persistence ──────────


class BrokenRenderer:
    def __str__(self):
        return "original failure text"

    def toterminal(self, writer):
        raise RuntimeError("renderer failure")


class TerminalOnly:
    def toterminal(self, writer):
        writer.line("original failure text")


class WithLocation(TerminalOnly):
    def __init__(self, path, line):
        self.reprcrash = SimpleNamespace(path=path, lineno=line, message="original failure text")


@pytest.mark.parametrize(("representation", "location"), [
    (BrokenRenderer(), {"file": "tests/test_gate.py", "line": 1}),
    (TerminalOnly(), {"file": "tests/test_gate.py", "line": 1}),
    (WithLocation(Path("tests/crash.py"), 2), {"file": "tests/crash.py", "line": 2}),
    (WithLocation(7, True), {"file": "tests/test_gate.py", "line": 1}),
], ids=["broken-renderer", "terminal-only", "structured-location", "invalid-location"])
def test_failure_details_keeps_original_text_and_resolves_location(representation, location):
    report = pytest.TestReport(
        nodeid="tests/test_gate.py::test_a", location=("tests/test_gate.py", 0, "test_a"),
        keywords={}, outcome="failed", longrepr=representation, when="call",
    )
    assert failure_details(report) == {"error": "original failure text", "location": location}


def test_focused_pytest_keeps_observed_failure_during_and_after_interruption(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "interrupted pytest evidence"
    target = "tests/test_gate.py"
    running = tmp_path / "second-test-pid"
    (root / target).write_text(f"""
import os, time
from pathlib import Path

def test_a():
    raise ValueError('failure before interruption')

def test_b():
    Path({str(running)!r}).write_text(str(os.getpid()))
    time.sleep(60)
""")
    command = ["./scripts/check.sh", "--pytest-target", target, "--output", str(output)]
    manifest = output / "results.json"
    execution = output / "pytest-focused-execution.json"
    failure_log = failure_stream_path(execution)
    with (tmp_path / "runner.log").open("w+") as log, subprocess.Popen(
        command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
    ) as process:
        try:
            deadline = time.monotonic() + 15
            while not (running.is_file() and running.stat().st_size and failure_log.is_file() and failure_log.stat().st_size):
                if process.poll() is not None or time.monotonic() >= deadline:
                    log.seek(0)
                    pytest.fail(f"Failure stream and running test did not overlap:\n{log.read()}")
                time.sleep(0.02)

            test_pid = int(running.read_text())
            os.kill(test_pid, 0)
            # Final summary is not written yet; the incremental failure stream is readable mid-run.
            assert not execution.exists()
            [failure] = [json.loads(line) for line in failure_log.read_text().splitlines()]
            assert failure["kind"] == "failure"
            assert failure["nodeid"] == f"{target}::test_a"
            assert failure["phase"] == "call" and failure["worker"] is None
            assert "ValueError: failure before interruption" in failure["error"]
            assert root / failure["location"]["file"] == root / target
            assert failure["location"]["line"] == 6

            report = json.loads(manifest.read_text())
            assert report["inputs_before"]["source"]["head"]
            [gate] = report["gates"]
            assert gate["status"] == "incomplete" and gate["failure_log"] == str(failure_log)
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=15)

    assert process.returncode == 128 + signal.SIGTERM
    assert not Path(f"/proc/{test_pid}").exists()
    assert [json.loads(line) for line in failure_log.read_text().splitlines()] == [failure]
    report = json.loads(manifest.read_text())
    assert report["state"] == "interrupted" and not report["success"]
    [gate] = report["gates"]
    assert gate["status"] == "interrupted" and gate["counts"] is None and not Path(gate["report"]).exists()


def test_focused_pytest_cli_certifies_explicit_target_and_console_imports(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    output = tmp_path / "focused"
    target = "tests/test_gate.py"
    (root / "httpx.py").write_text("raise RuntimeError('loaded shadow module')\n")
    (root / target).write_text("import httpx\ndef test_pass_only(): assert httpx.Client\ndef test_other(): assert False\n")
    result = subprocess.run(
        ["./scripts/check.sh", "--pytest-target", f"{target}::test_pass_only", "--output", str(output)],
        cwd=root, env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = json.loads((output / "results.json").read_text())
    [focused] = evidence["gates"]
    assert evidence["success"] and focused["id"] == "pytest-focused" and focused["counts"]["passed"] == 1
    assert Path(focused["execution_context"]).is_file()
    assert not failure_stream_path(Path(focused["execution_context"])).exists()


def test_focused_diagnostics_preserve_context_plugin_text_surrogates_and_reporters(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    target = "tests/test_gate.py"

    # Inherited xdist env vars and an unrelated plugin named dsession do not confuse focused diagnostics.
    (root / "dsession.py").write_text("def pytest_configure(config): config.fixture_plugin_loaded = True\n")
    (root / target).write_text(
        "import os\ndef test_ctx(pytestconfig):\n"
        "    assert pytestconfig.fixture_plugin_loaded\n"
        "    assert os.environ['PYTEST_XDIST_WORKER'] == 'gw-parent'\n"
    )
    ev1 = tmp_path / "ctx.json"
    r1 = run_diagnostics(
        root, {**env, "PYTEST_XDIST_WORKER": "gw-parent", "PYTEST_PLUGINS": "dsession", "PYTHONPATH": str(root)},
        ev1, str(root / ".venv/bin/pytest"), target, "-q",
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert json.loads(ev1.read_text())["workers_started"] == 0
    (root / "dsession.py").unlink()

    # Plugin custom longrepr with --tb=no and surrogate exceptions are both retained in final JSON and stream.
    (root / target).write_text("def test_a(): raise ValueError(chr(0xdcff))\ndef test_b(): pass\n")
    ev2 = tmp_path / "surrogate.json"
    r2 = run_diagnostics(root, env, ev2, str(root / ".venv/bin/pytest"), target, "-q")
    assert r2.returncode == 1
    [surrogate_fail] = json.loads(ev2.read_text())["failures"]
    assert f"ValueError: {chr(0xdcff)}" in surrogate_fail["error"]
    [streamed] = [json.loads(line) for line in failure_stream_path(ev2).read_text().splitlines()]
    assert streamed["error"] == surrogate_fail["error"]

    # Report consumer hook raising still preserves the original test failure ahead of the internal error.
    (root / target).write_text("def test_failure(): assert False, 'expected fixture failure'\n")
    (root / "tests/conftest.py").write_text(f"""from types import SimpleNamespace
import pytest
{inspect.getsource(TerminalOnly)}
{inspect.getsource(WithLocation)}
class BrokenReporter:
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_logreport(self, report):
        if report.failed:
            raise OSError('report consumer failed')
        return (yield)
@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item):
    report = yield
    if report.failed:
        report.longrepr = WithLocation(item.path, 1)
    return report
def pytest_configure(config):
    config.pluginmanager.register(BrokenReporter())
""")
    ev3 = tmp_path / "reporter.json"
    r3 = run_diagnostics(root, env, ev3, str(root / ".venv/bin/pytest"), "--tb=no", "-rN", target, "-q")
    assert r3.returncode == 3
    original, consumer = json.loads(ev3.read_text())["failures"]
    assert original["nodeid"] == f"{target}::test_failure" and original["error"] == "original failure text"
    assert root / original["location"]["file"] == root / target and original["location"]["line"] == 1
    assert consumer["phase"] == "internal" and "OSError: report consumer failed" in consumer["error"]


@pytest.mark.parametrize(("source", "expected_code", "expected_phase", "snippet"), [
    ("test-module", 2, "collection", "ImportError: intentional import failure"),
    ("conftest", 4, "collection", "ImportError: intentional import failure"),
    ("plugin-syntax", 1, "collection", "SyntaxError: invalid syntax"),
    ("environment-plugin", 1, "collection", "missing_octopus_environment_plugin"),
    ("configuration-usage", 4, "internal", "UsageError: cannot configure fixture plugin"),
    ("conftest-system-exit", 1, "collection", "SystemExit: primary conftest import abort"),
])
def test_focused_diagnostics_record_import_and_startup_errors(
    pytest_checkout, tmp_path, source, expected_code, expected_phase, snippet,
):
    root, env = pytest_checkout
    target = "tests/test_gate.py"
    conftest = root / "tests/conftest.py"
    if source == "test-module":
        (root / target).write_text("raise ImportError('intentional import failure')\n")
    elif source == "conftest":
        conftest.write_text("raise ImportError('intentional import failure')\n")
    elif source == "plugin-syntax":
        conftest.write_text("pytest_plugins = ['octopus_fixture_plugin']\n")
        (root / "tests/octopus_fixture_plugin.py").write_text("def :\n")
    elif source == "environment-plugin":
        env["PYTEST_PLUGINS"] = "missing_octopus_environment_plugin"
    elif source == "configuration-usage":
        conftest.write_text(
            "import pytest\ndef pytest_configure():\n    try:\n        import missing_cfg\n"
            "    except ImportError as err:\n        raise pytest.UsageError('cannot configure fixture plugin') from err\n"
        )
    elif source == "conftest-system-exit":
        conftest.write_text("raise SystemExit('primary conftest import abort')\n")

    ev = tmp_path / "startup.json"
    result = run_diagnostics(root, env, ev, str(root / ".venv/bin/pytest"), target, "-q")
    assert result.returncode == expected_code, result.stdout + result.stderr
    [failure] = json.loads(ev.read_text())["failures"]
    assert failure["phase"] == expected_phase and failure["worker"] is None and snippet in failure["error"]


@pytest.mark.parametrize(("hook", "phase", "exit_code"), [
    ("pytest_collection_modifyitems", "collection", 17),
    ("pytest_collection_modifyitems", "collection", 0),
    ("pytest_configure", "startup", 17),
    ("pytest_configure", "startup", 0),
])
def test_focused_diagnostics_record_only_failed_explicit_exits(pytest_checkout, tmp_path, hook, phase, exit_code):
    root, env = pytest_checkout
    conftest = root / "tests/conftest.py"
    statement = {
        17: "pytest.exit('execution rejected by validation plugin', returncode=17)",
        0: "pytest.exit('execution stopped successfully', returncode=0)",
        2: "raise KeyboardInterrupt",
    }[exit_code]
    conftest.write_text(f"import pytest\ndef {hook}():\n    {statement}\n")
    ev = tmp_path / "exit.json"
    result = run_diagnostics(root, env, ev, str(root / ".venv/bin/pytest"), "tests/test_gate.py", "-q")
    assert result.returncode == exit_code, result.stdout + result.stderr
    if exit_code == 17:
        [failure] = json.loads(ev.read_text())["failures"]
        assert failure["phase"] == phase and "execution rejected by validation plugin" in failure["error"]
        assert root / failure["location"]["file"] == conftest and failure["location"]["line"] == 3
    elif phase == "collection":
        assert json.loads(ev.read_text())["failures"] == []
    else:
        assert not ev.exists()


@pytest.mark.parametrize("mode", ["diagnostic", "release"])
def test_focused_pytest_reports_unwritable_execution_artifact(pytest_checkout, tmp_path, monkeypatch, mode):
    root, _ = pytest_checkout
    monkeypatch.setattr(runner, "capture_inputs", lambda *_: {"source": "fixed", "environment": "fixed"})
    output = tmp_path / f"unwritable-{mode}"
    execution = output / "pytest-focused-execution.json"
    (root / "tests/conftest.py").write_text(
        f"from pathlib import Path\ndef pytest_sessionstart(): Path({str(execution)!r}).mkdir()\n"
    )
    target = "tests/test_gate.py::test_pass_only"
    gate = runner.Gate(
        "pytest-focused", "focused",
        (str(root / ".venv/bin/python"), "-m", "pytest", "-c", "pyproject.toml", target, "-q"),
        root, target, "pytest", source_files=("tests/test_gate.py",),
        pytest_context="required" if mode == "release" else "diagnostic", pytest_selection="focused",
    )
    assert runner.run_checks(root, [gate], output) == int(mode == "release")
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["returncode"] == 0 and row["counts"]["passed"] == 1
    assert bool(row["evidence_error"]) == (mode == "release")
    assert "Cannot save pytest diagnostic evidence" in (output / "pytest-focused.log").read_text()


def test_focused_parallel_diagnostics_attribute_worker_collection_internal_and_crash_errors(pytest_checkout, tmp_path):
    root, env = pytest_checkout
    target = "tests/test_gate.py"

    # Worker collection error attributed via DSession observer.
    (root / target).write_text("raise ImportError('worker collection import failure')\n")
    ev1 = tmp_path / "collect.json"
    r1 = run_diagnostics(root, env, ev1, str(root / ".venv/bin/pytest"), "-n", "1", target, "-q")
    assert r1.returncode == 1
    data1 = json.loads(ev1.read_text())
    [f1] = data1["failures"]
    assert f1["nodeid"] == target and f1["phase"] == "collection" and f1["worker"] == "gw0"

    # Worker internal error during collection attributed to gw1.
    (root / target).write_text("def test_ok(): pass\n")
    (root / "tests/conftest.py").write_text(
        "def pytest_collection_modifyitems(config):\n"
        "    if getattr(config, 'workerinput', {}).get('workerid') == 'gw1':\n"
        "        raise RuntimeError('worker collection hook failure')\n"
    )
    ev2 = tmp_path / "internal.json"
    r2 = run_diagnostics(root, env, ev2, str(root / ".venv/bin/pytest"), "-n", "2", target, "-q")
    assert r2.returncode in (0, 1, 3)
    [f2] = [item for item in json.loads(ev2.read_text())["failures"] if "worker collection hook failure" in item["error"]]
    assert f2["phase"] == "internal" and f2["worker"] == "gw1"

    # Worker crash records both failure node and worker_crashes entry.
    (root / "tests/conftest.py").unlink()
    (root / target).write_text("import os\ndef test_crash(): os._exit(17)\n")
    ev3 = tmp_path / "crash.json"
    r3 = run_diagnostics(root, env, ev3, str(root / ".venv/bin/pytest"), "-n", "1", "--max-worker-restart=0", target, "-q")
    assert r3.returncode == 1
    data3 = json.loads(ev3.read_text())
    assert data3["failures"][0]["nodeid"] == f"{target}::test_crash" and data3["failures"][0]["worker"] == "gw0"
    assert data3["worker_crashes"][0]["worker"] == "gw0"


# ── 6. Vitest project gates & hooks ──────────────────────────────────────────


@pytest.mark.parametrize(("project", "path", "expected"), [
    ("frontend", "web/src/smoke.test.ts", True),
    ("tooling", "web/src/smoke.test.ts", False),
    ("frontend", "web/root.test.ts", True),
    ("tooling", "web/root.test.ts", False),
    ("frontend", "web/src/test-results/extra.test.ts", True),
    ("tooling", "web/src/test-results/extra.test.ts", False),
    ("frontend", "server/app_agent_client.js", False),
    ("tooling", "server/app_agent_client.js", True),
    ("frontend", "tests/fixtures/wiki-command-cases.json", True),
    ("tooling", "tests/fixtures/wiki-command-cases.json", True),
    ("frontend", "web/public/icon-192.png", False),
    ("tooling", "web/public/icon-192.png", True),
    ("frontend", "web/e2e/.cache/regression.spec.ts", False),
    ("tooling", "web/e2e/.cache/regression.spec.ts", True),
    ("frontend", "web/.cache/dep.js", False),
    ("tooling", "web/tests/smoke.test.ts", True),
])
def test_vitest_project_input_boundaries(project, path, expected):
    assert vitest_project.uses_path(project, path) is expected


def test_vitest_project_gates_reuse_ci_isolation_and_config_selection(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    web = root / "web"
    (web / "extra.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    # Separate vitest.config.ts must not override vite.config.ts used by formal gates.
    (web / "vitest.config.ts").write_text(
        (web / "vite.config.ts").read_text().replace("['*.test.ts', 'src/**/*.test.ts']", "['src/smoke.test.ts']")
    )
    smoke = web / "tests/smoke.test.ts"
    smoke.write_text(smoke.read_text() + """
test('fixture child does not inherit outer browser reservation', () => {
  expect(process.env.OCTOPUS_TARGETED_CHECK_DIR).toBeUndefined();
});
""")
    control = tmp_path / "outer-control"
    control.mkdir()
    monkeypatch.setenv("OCTOPUS_TARGETED_CHECK_DIR", str(control))
    gates = make_vitest_gates(root)

    # Cold --ci allows Vite to create .vite-temp without writing local ledgers.
    out_ci = tmp_path / "ci"
    assert runner.run_checks(root, gates, out_ci, cold=True) == 0
    assert (web / "node_modules/.vite-temp").is_dir()
    ci_report = json.loads((out_ci / "results.json").read_text())
    assert ci_report["success"] and ci_report["inputs_changed"] is False
    assert [(g["id"], g["executed_files"]) for g in ci_report["gates"]] == [("vitest-frontend", 2), ("vitest-tooling", 1)]
    assert not (root / ".git/octopus-check").exists()

    # Local run publishes passes; second run reuses both; frontend edit reruns only frontend.
    assert runner.run_checks(root, gates, tmp_path / "local-first") == 0
    assert runner.run_checks(root, gates, tmp_path / "local-warm") == 0
    warm_actions = {g["id"]: g["action"] for g in json.loads((tmp_path / "local-warm/results.json").read_text())["gates"]}
    assert warm_actions == {"vitest-frontend": "reuse", "vitest-tooling": "reuse"}

    (web / "src/smoke.test.ts").write_text((web / "src/smoke.test.ts").read_text() + "// edit\n")
    assert runner.run_checks(root, gates, tmp_path / "local-fe") == 0
    fe_actions = {g["id"]: g["action"] for g in json.loads((tmp_path / "local-fe/results.json").read_text())["gates"]}
    assert fe_actions == {"vitest-frontend": "run", "vitest-tooling": "reuse"}


def test_vitest_failure_attribution_stderr_safety_and_pass_revocation(vitest_checkout, tmp_path, monkeypatch):
    root, _ = vitest_checkout
    web = root / "web"
    tests = web / "tests"
    smoke = tests / "smoke.test.ts"
    original = smoke.read_text()
    gate = make_vitest_gates(root, "tooling")
    ledger = root / ".git/octopus-check/vitest-tooling.json"

    # Ordinary test stderr mentioning close diagnostics still passes and publishes a pass.
    smoke.write_text(original + "\ntest('stderr', () => { console.error('error during close is ordinary'); });\n")
    assert runner.run_checks(root, gate, tmp_path / "stderr-ok") == 0
    assert ledger.exists()

    # Global setup close failure fails the gate and revokes the previous pass.
    (tests / "close.ts").write_text(
        "export default function setup() { return () => { throw new Error('close fixture failure'); }; }\n"
    )
    monkeypatch.setenv("NODE_ENV", "verify-close")
    assert runner.run_checks(root, gate, tmp_path / "close-fail") == 1
    assert not ledger.exists()
    monkeypatch.delenv("NODE_ENV")

    # Suite, file, and assertion failures are attributed in diagnostics and leave no pass.
    (tests / "suite.test.ts").write_text(
        "import { beforeAll, describe, test } from 'vitest';\n"
        "describe('nested suite', () => { beforeAll(() => { throw new Error('suite init failed'); }); test('x', () => {}); });\n"
    )
    (tests / "file.test.ts").write_text("throw new Error('file init failed');\n")
    (tests / "assertion.test.ts").write_text("import { expect, test } from 'vitest';\ntest('assert case', () => expect(3).toBe(4));\n")
    assert runner.run_checks(root, gate, tmp_path / "failures") == 1
    [row] = json.loads((tmp_path / "failures/results.json").read_text())["gates"]
    assert any(node.endswith("assertion.test.ts::assert case") for node in row["failed_nodes"])
    diag = json.loads((Path(row["diagnostics"]) / "run.json").read_text())
    modules = {Path(m["file"]).name: m for m in diag["modules"]}
    assert modules["file.test.ts"]["errors"][0]["message"] == "file init failed"
    assert modules["suite.test.ts"]["suites"][0]["errors"][0]["message"] == "suite init failed"
    assert not ledger.exists()


def test_vitest_hook_reuses_staged_rejects_ignored_and_handles_drift(vitest_checkout, tmp_path):
    root, env = vitest_checkout
    web = root / "web"
    (web / "source.local.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    with (root / ".gitignore").open("a") as ignore:
        ignore.write("\n/web/source.local.test.ts\n")
    git(root, env, "add", "--", ".gitignore", "web")
    commit_fixture(root, env)
    command = install_check_commit_hook(root, env, "vitest-evidence")

    # Stage a frontend test; ignored source.local.test.ts blocks the hook before running Vitest.
    (web / "eslint.config.test.ts").write_text((web / "src/smoke.test.ts").read_text())
    git(root, env, "add", "--", "web/eslint.config.test.ts")
    out_ignored = tmp_path / "ignored"
    blocked = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_VITEST_OUTPUT": str(out_ignored)},
                             text=True, capture_output=True, timeout=25)
    assert blocked.returncode != 0
    frontend, tooling = json.loads((out_ignored / "results.json").read_text())["gates"]
    assert "web/source.local.test.ts" in frontend["reason"] and tooling["action"] == "skip"

    # Removing the ignored file lets --release publish and staged vitest reuse it with 0 Vitest runs.
    (web / "source.local.test.ts").unlink()
    warm_fe = subprocess.run(
        ["./scripts/check.sh", "--release", "--gate", "vitest-frontend", "--output", str(tmp_path / "warm-fe")],
        cwd=root, env=env, text=True, capture_output=True, timeout=25,
    )
    assert warm_fe.returncode == 0, warm_fe.stdout + warm_fe.stderr
    out_ok = tmp_path / "ok"
    ok = subprocess.run(command, cwd=root, env={**env, "OCTOPUS_VITEST_OUTPUT": str(out_ok)},
                        text=True, capture_output=True, timeout=25)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    frontend, tooling = json.loads((out_ok / "results.json").read_text())["gates"]
    assert (frontend["action"], tooling["action"]) == ("reuse", "skip")

    # Staged drift during an in-flight tooling hook fails the commit without publishing a pass.
    ready, release = tmp_path / "t-ready", tmp_path / "t-release"
    (web / "tests/smoke.test.ts").write_text(f"""
import {{ existsSync, writeFileSync }} from 'node:fs';
import {{ test }} from 'vitest';
test('hold', async () => {{
  writeFileSync({json.dumps(str(ready))}, '');
  while (!existsSync({json.dumps(str(release))})) await new Promise(r => setTimeout(r, 20));
}}, 10000);
""")
    git(root, env, "add", "--", "web/tests/smoke.test.ts")
    out_drift = tmp_path / "drift"
    with subprocess.Popen(command, cwd=root, env={**env, "OCTOPUS_VITEST_OUTPUT": str(out_drift)},
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            deadline = time.monotonic() + 12
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            (web / "src/smoke.test.ts").write_text((web / "src/smoke.test.ts").read_text() + "// mid-run\n")
            git(root, env, "add", "--", "web/src/smoke.test.ts")
        finally:
            release.touch()
            proc.communicate(timeout=20)
    drift_report = json.loads((out_drift / "results.json").read_text())
    assert proc.returncode != 0 and not drift_report["success"]
    assert "web/src/smoke.test.ts" in drift_report["changed_paths"]


# ── 7. OpenAPI contracts check (working-tree & staged pre-commit hook) ───────


def test_working_tree_contract_check_source_isolation_and_failure_paths(contracts_checkout, tmp_path):
    root, env, _ = contracts_checkout
    contract = root / "web/src/api/contracts.ts"
    before = contract.read_bytes()
    model = root / "server/submission_models.py"

    # Imports current working-tree source directly without copying.
    probe = tmp_path / "schema-source"
    with model.open("a") as stream:
        stream.write("\nfrom os import environ\nfrom pathlib import Path\n"
                     "if 'SCHEMA_SOURCE_PROBE' in environ: Path(environ['SCHEMA_SOURCE_PROBE']).write_text(__file__)\n")
    r_ok = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env={**env, "SCHEMA_SOURCE_PROBE": str(probe)},
                          text=True, capture_output=True, timeout=15)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert Path(probe.read_text()) == model and contract.read_bytes() == before

    # Timestamp-identical .pyc cannot mask modified schema source.
    original_stat = model.stat()
    py_compile.compile(str(model), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    model.write_bytes(model.read_bytes().replace(b"original: str", b"modified: str"))
    os.utime(model, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    r_stale = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env, text=True, capture_output=True, timeout=15)
    assert r_stale.returncode == 1 and "contracts.ts is STALE" in r_stale.stderr and "modified: string" in r_stale.stderr

    # Bytecode without source is rejected.
    py_compile.compile(str(model), cfile=str(model.with_suffix(".pyc")), doraise=True)
    model.unlink()
    r_nosrc = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env, text=True, capture_output=True, timeout=15)
    assert r_nosrc.returncode == 1 and "No source for 'server.submission_models'" in r_nosrc.stderr

    # Missing generate:contracts command fails clearly.
    manifest = root / "web/package.json"
    pkg = json.loads(manifest.read_text())
    del pkg["scripts"]["generate:contracts"]
    manifest.write_text(json.dumps(pkg))
    r_nocmd = subprocess.run(["./scripts/check-contracts.sh"], cwd=root, env=env, text=True, capture_output=True, timeout=15)
    assert r_nocmd.returncode == 1 and "generate:contracts" in r_nocmd.stderr


def test_staged_contract_hook_checks_alternate_index_links_and_protects_worktree(contracts_checkout):
    root, env, generate = contracts_checkout
    resource = "server/resources/field-name.txt"
    unrelated = ("docs/notes.md", "tests/unrelated.txt", "web/src/unrelated.ts")
    for path in unrelated:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("unrelated")
    (root / resource).parent.mkdir()
    (root / resource).write_text("original")
    (root / "server/field-name.txt").symlink_to("resources/field-name.txt")
    (root / "server/submission_models.py").write_text(
        "from importlib.resources import files\n"
        "from os import environ\n"
        "from pathlib import Path\n"
        "from pydantic import create_model\n"
        "root = Path(__file__).resolve().parents[1]\n"
        "if environ.get('EXPECT_STAGED_PROJECTION'):\n"
        f"    assert all(not (root / path).exists() for path in {unrelated!r})\n"
        "Reply = create_model('Reply', **{files('server').joinpath('field-name.txt').read_text(): (str, ...)})\n"
    )
    generate()
    git(root, env, "add", "--", "server", "web/src/api/contracts.ts", *unrelated)
    commit_fixture(root, env)

    # Unrelated commit skips contracts even with an unstaged broken extractor.
    (root / unrelated[0]).write_text("documentation only")
    git(root, env, "add", "--", unrelated[0])
    extractor = root / "scripts/staged_source.py"
    extractor_src = extractor.read_text()
    extractor.write_text("broken =\n")
    skip = commit_with_contracts(root, env)
    assert skip.returncode == 0 and "contracts.ts is in sync" not in skip.stdout + skip.stderr
    extractor.write_text(extractor_src)

    # Alternate GIT_INDEX_FILE uses staged resource bytes, ignoring unstaged edits.
    alternate = {**env, "GIT_INDEX_FILE": "alternate index", "EXPECT_STAGED_PROJECTION": "1"}
    git(root, alternate, "read-tree", "HEAD")
    (root / resource).write_text("staged_field")
    git(root, alternate, "add", "--", resource)
    generate()
    (root / resource).write_text("unstaged_field")
    blocked = commit_with_contracts(root, alternate)
    assert blocked.returncode == 1 and "staged_field: string" in blocked.stdout + blocked.stderr
    assert "unstaged_field" not in blocked.stdout + blocked.stderr
    git(root, alternate, "add", "--", "web/src/api/contracts.ts")
    accepted = commit_with_contracts(root, alternate)
    assert accepted.returncode == 0 and "contracts.ts is in sync" in accepted.stdout + accepted.stderr


def test_staged_contract_hook_rejects_escape_links_missing_inputs_and_intent_to_add(contracts_checkout):
    root, env, _ = contracts_checkout

    # Symlink escaping the snapshot is rejected.
    link = root / "server/field-name.txt"
    link.symlink_to("../../field-name.txt")
    git(root, env, "add", "--", "server/field-name.txt")
    r_esc = run_pre_commit(root, env, "--command", "contracts")
    assert r_esc.returncode == 1 and "links outside the snapshot: server/field-name.txt" in r_esc.stdout + r_esc.stderr
    git(root, env, "rm", "--cached", "-f", "--", "server/field-name.txt")
    link.unlink()

    # Intent-to-add files are excluded from the staged snapshot.
    dep = "server/future_dependency.py"
    (root / dep).write_text("# future\n")
    git(root, env, "add", "--intent-to-add", dep)
    with (root / "server/main.py").open("a") as stream:
        stream.write("\nimport server.future_dependency\n")
    git(root, env, "add", "server/main.py")
    r_ita = run_pre_commit(root, env, "--command", "contracts")
    assert r_ita.returncode == 1 and "No module named 'server.future_dependency'" in r_ita.stdout + r_ita.stderr
    git(root, env, "add", dep)
    r_ita_ok = run_pre_commit(root, env, "--command", "contracts")
    assert r_ita_ok.returncode == 0 and "contracts.ts is in sync" in r_ita_ok.stdout

    # Deleting a required staged input while keeping it on disk fails the hook.
    git(root, env, "rm", "--cached", "--", "web/package.json")
    r_del = run_pre_commit(root, {**env, "TMPDIR": str(root / "web")}, "--command", "contracts")
    assert r_del.returncode == 1 and "web/package.json is missing" in r_del.stdout + r_del.stderr


def test_contract_hook_preserves_worktree_under_formal_parent_and_local_git_settings(contracts_checkout):
    root, env, _ = contracts_checkout
    contract = root / "web/src/api/contracts.ts"
    original = contract.read_bytes()

    # Generator attempting to overwrite the working-tree contract cannot hide staleness.
    (root / "server/submission_models.py").write_text(
        "from pydantic import BaseModel\nclass Reply(BaseModel):\n    original: str\n    added_field: str\n"
    )
    with (root / "scripts/generate-contracts.sh").open("a") as stream:
        stream.write('\nif [[ "$output" != "$root/web/src/api/contracts.ts" ]]; then\n'
                     '  cp -- "$output" "$root/web/src/api/contracts.ts"\nfi\n')
    git(root, env, "add", "server/submission_models.py", "scripts/generate-contracts.sh")
    hook_env = {**env, "PYTHONPATH": str(PROJECT / "scripts/pytest_worker"),
                "OCTOPUS_FORMAL_PYTEST_ROOT": str(PROJECT), "TMPDIR": "."}
    git(root, env, "config", "core.autocrlf", "true")
    (root / ".gitattributes").write_text("scripts/generate-contracts.sh eol=crlf export-ignore\n")
    git(root, env, "add", ".gitattributes")
    blocked = run_pre_commit(root, hook_env, "--command", "contracts")
    assert blocked.returncode == 1 and "contracts.ts is STALE" in blocked.stdout + blocked.stderr
    assert "added_field" in blocked.stdout + blocked.stderr and contract.read_bytes() == original
