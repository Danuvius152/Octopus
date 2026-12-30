import os
import subprocess
import sys
from pathlib import Path


def test_pure_rules_run_without_a_test_installation(tmp_path):
    test = tmp_path / "test_pure_rules.py"
    test.write_text('''
import os
import sys
from pathlib import Path

import pytest

from server.config import settings
from server.models import CreateSessionRequest


def record_paths(*, prepared):
    root = Path.home().parent
    assert Path.home().is_dir()
    for path in (
        Path(os.environ["CODEX_HOME"]),
        Path(os.environ["CLAUDE_CONFIG_DIR"]),
        Path(settings.default_working_dir),
    ):
        assert path.parent == root
        assert path.is_dir() is prepared
    for path in (settings.db_path, settings.users_root, settings.wiki_dir):
        path = Path(path)
        assert path.parent == root
        assert not path.exists()
    record = Path(__file__).with_suffix(".roots")
    previous = record.read_text().splitlines() if record.exists() else []
    assert all(not Path(path).exists() for path in previous)
    with record.open("a") as output:
        print(root, file=output)


@pytest.mark.pure_rules
def test_model_defaults():
    assert CreateSessionRequest(agent_id="agent").agent_id == "agent"
    record_paths(prepared=False)
    assert {"server.deps", "server.wiki.registry", "tests.cli_gate"}.isdisjoint(sys.modules)


def test_installation():
    record_paths(prepared=True)
    assert {"server.deps", "server.wiki.registry"} <= sys.modules.keys()


@pytest.mark.pure_rules
def test_rule_failure():
    record_paths(prepared=False)
    assert False, "deliberate rule failure"
''')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", "pyproject.toml", "-p", "tests.conftest", "-q", str(test)],
        cwd=root, env={**os.environ, "PYTEST_ADDOPTS": ""}, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "1 failed, 2 passed" in result.stdout, result.stdout
    assert "AssertionError: deliberate rule failure" in result.stdout
    roots = test.with_suffix(".roots").read_text().splitlines()
    assert len(set(roots)) == 3
    assert all(not Path(path).exists() for path in roots)


def test_offline_pytest_rejects_provider_launches_even_when_caught(tmp_path):
    test = tmp_path / "test_provider_launch.py"
    test.write_text('''
import subprocess
import sys

import pytest

from server.config import settings
from server.harness import HarnessOneshotError, OneShotContext, get_harness


@pytest.fixture(params=[
    ("claude", None, False),
    ("claude", None, True),
    ("codex", None, False),
    ("agy", None, False),
    ("native-runtime", "codex_app_server_binary", True),
    ("acp-runtime", "antigravity_cli_binary", True),
])
def command(request, tmp_path, monkeypatch):
    name, setting, absolute = request.param
    executable = tmp_path / name
    executable.write_text("#!/bin/sh\\nprintf 'fixture executed'\\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    if setting:
        monkeypatch.setattr(settings, setting, str(executable))
    return executable, str(executable) if absolute else name


@pytest.mark.pure_rules
def test_unregistered(command):
    _, entry = command
    try:
        subprocess.run([entry], check=True, capture_output=True)
    except AssertionError:
        pass


def test_registered(command, _hermetic_execution_boundary):
    executable, entry = command
    _hermetic_execution_boundary.allow_fake_executable(executable)
    assert subprocess.check_output([entry]) == b"fixture executed"


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.asyncio
async def test_codex_text_worker(tmp_path, monkeypatch, _hermetic_execution_boundary, registered):
    executable = tmp_path / "codex"
    marker = tmp_path / "started"
    executable.write_text(f"#!{sys.executable}\\nimport sys\\nfrom pathlib import Path\\n"
                          f"Path({str(marker)!r}).write_text(sys.argv[1])\\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    if registered:
        _hermetic_execution_boundary.allow_fake_executable(executable)
    # Both spawn refusal and an early exit are sanitized at the one-shot
    # boundary. The guard still reports an unregistered launch at teardown.
    with pytest.raises(HarnessOneshotError):
        await get_harness("codex").run_oneshot(OneShotContext(prompt="fixture", working_dir=str(tmp_path)))
    if registered:
        assert marker.read_text() == "app-server"
    else:
        assert not marker.exists()
''')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", "pyproject.toml", "-p", "tests.conftest", "-q", str(test)],
        cwd=root, env={**os.environ, "PYTEST_ADDOPTS": ""}, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "14 passed, 7 errors" in result.stdout, result.stdout + result.stderr
    assert "Hermetic test attempted a real model CLI" in result.stdout
