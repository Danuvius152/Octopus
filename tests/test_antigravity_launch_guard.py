"""Hermetic coverage for direct and mounted Antigravity launches."""

import subprocess
import sys
from pathlib import Path

import pytest

from server.harness.antigravity_models import ACP_ARGS
from tests.hermetic_guard import install


@pytest.mark.parametrize("options", [
    ("-I", "-W", "ignore"), ("-I", "-B", "--"), ("--",),
    ("-IBX", "dev", "--check-hash-based-pycs", "default"),
])
def test_offline_login_rejects_unregistered_python_script_after_options(tmp_path, monkeypatch, options):
    marker = tmp_path / "started"
    script = tmp_path / "peer.py"
    script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    with monkeypatch.context() as patch:
        guard = install(patch)
        with pytest.raises(AssertionError, match="model CLI"):
            subprocess.run([sys.executable, *options, script, *ACP_ARGS], check=True, timeout=3)
        assert guard.pop() and not marker.exists()


@pytest.mark.parametrize("arguments", [ACP_ARGS, ("--label", *ACP_ARGS)])
def test_offline_login_allows_python_diagnostic_arguments(arguments):
    command = [sys.executable, "-c", "import sys; print(*sys.argv[1:])", *arguments]
    assert subprocess.check_output(command, timeout=3, text=True).strip() == " ".join(arguments)


def test_offline_mount_checks_the_final_command_before_spawn(tmp_path, monkeypatch, _hermetic_execution_boundary):
    launcher = Path(__file__).resolve().parents[1] / "server/harness/_agy_mcp_config.py"
    marker = tmp_path / "started"
    wrapper = tmp_path / "wrapper"
    wrapper.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    wrapper.chmod(0o700)
    prefix = [str(wrapper), "--dev-bind", "/", "/", "--", sys.executable, "-I", str(launcher), "--observed"]
    direct = [sys.executable, "-I", str(tmp_path / "unregistered"), *ACP_ARGS]
    fake = tmp_path / "registered"
    fake.touch()
    _hermetic_execution_boundary.allow_fake_executable(fake)
    with monkeypatch.context() as patch:
        guard = install(patch)
        guard.allow_fake_executable(fake)
        for command in (direct, [*prefix, *direct], [*prefix, str(tmp_path / "cat"), *ACP_ARGS],
                        [*direct, "--", str(fake)], [*prefix, sys.executable, "-I", fake.name, *ACP_ARGS]):
            with pytest.raises(AssertionError, match="model CLI"):
                subprocess.run(command, cwd=tmp_path, timeout=3)
            assert guard.pop() and not marker.exists()
        subprocess.run([*prefix, str(fake), *ACP_ARGS], check=True, timeout=3)
        assert marker.exists()
