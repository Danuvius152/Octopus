"""Hardening checks for auxiliary CLI scripts, toolchain env, CDPATH, and atomic live results."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("script", ["scripts/check-contracts.sh", "scripts/generate-contracts.sh"])
def test_contract_scripts_handle_help_and_bad_args_without_writing(tmp_path, script):
    output = tmp_path / "contracts.ts"
    original = "// untouched\n"
    output.write_text(original)
    env = {**os.environ, "OCTOPUS_CONTRACTS_OUTPUT": str(output)}

    help_run = subprocess.run(
        ["bash", str(ROOT / script), "--help"], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=15,
    )
    assert help_run.returncode == 0, help_run.stderr
    assert "Usage:" in help_run.stdout
    assert output.read_text() == original

    bad_arg = "--stagd" if "check-contracts" in script else "--bogus"
    bad_run = subprocess.run(
        ["bash", str(ROOT / script), bad_arg], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=15,
    )
    assert bad_run.returncode == 2
    assert bad_run.stderr.strip()
    assert output.read_text() == original


def test_toolchain_env_handles_empty_unreadable_and_valid_node_dirs(tmp_path):
    script = ROOT / "scripts/toolchain-env.sh"

    def run_source(home: Path) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        return subprocess.run(
            ["/bin/sh", "-c", f'set -eu; . "{script}"; printf "%s" "$PATH"'],
            env=env, capture_output=True, text=True, timeout=10,
        )

    # Empty node versions dir: warn clearly, do not emit broken //bin path.
    empty_home = tmp_path / "empty"
    (empty_home / ".nvm/versions/node").mkdir(parents=True)
    empty_res = run_source(empty_home)
    assert empty_res.returncode == 0, empty_res.stderr
    assert "//bin" not in empty_res.stdout
    assert ".nvm/versions/node" not in empty_res.stdout
    assert empty_res.stderr.strip()

    # Unreadable node versions dir: warn clearly, do not abort or emit broken path.
    unreadable_home = tmp_path / "unreadable"
    node_dir = unreadable_home / ".nvm/versions/node"
    node_dir.mkdir(parents=True)
    node_dir.chmod(0o000)
    try:
        if os.geteuid() != 0:
            unreadable_res = run_source(unreadable_home)
            assert unreadable_res.returncode == 0, unreadable_res.stderr
            assert "//bin" not in unreadable_res.stdout
            assert ".nvm/versions/node" not in unreadable_res.stdout
            assert unreadable_res.stderr.strip()
    finally:
        node_dir.chmod(stat.S_IRWXU)

    # Valid node versions dir: prepend latest bin cleanly with no warnings.
    valid_home = tmp_path / "valid"
    v_old = valid_home / ".nvm/versions/node/v18.0.0/bin"
    v_new = valid_home / ".nvm/versions/node/v22.1.0/bin"
    v_old.mkdir(parents=True)
    v_new.mkdir(parents=True)
    valid_res = run_source(valid_home)
    assert valid_res.returncode == 0, valid_res.stderr
    assert valid_res.stdout.startswith(f"{v_new}:")
    assert valid_res.stderr == ""


def test_cdpath_does_not_pollute_check_plan_json(tmp_path):
    target_dir = tmp_path / "cdpath_root"
    target_dir.mkdir()
    env = {**os.environ, "CDPATH": f".:{target_dir}"}
    result = subprocess.run(
        ["bash", "scripts/check.sh", "--gate", "pytest", "--plan"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, dict)
    assert parsed["gate"] == "pytest"


def test_codex_live_result_write_is_atomic(tmp_path, monkeypatch):
    from scripts import codex_live

    output = tmp_path / "live-out"
    output.mkdir()
    report = output / "result.json"
    report.write_text('{"previous": true}\n')

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text("{}")

    args = SimpleNamespace(
        codex_home=str(codex_home),
        suite="pytest",
        pytest_target=None,
        model=None,
        service_tier=None,
        upstream_proxy=None,
        max_bytes=None,
        release_child=False,
    )
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k fast_fail")
    monkeypatch.setattr(codex_live, "live_path", lambda: os.environ.get("PATH", ""))

    # Simulate an interrupted write inside atomic_json: prior result.json stays intact
    # and no temp file is left behind.
    def fail_replace(_src, _dst):
        raise OSError("simulated disk interruption")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated disk interruption"):
        codex_live.run(args, max_bytes=None, output=output)
    assert json.loads(report.read_text()) == {"previous": True}
    assert [p.name for p in output.iterdir() if p.name.startswith(".results-")] == []

    # Normal write commits complete JSON atomically with no leftover temp files.
    monkeypatch.undo()
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k fast_fail")
    monkeypatch.setattr(codex_live, "live_path", lambda: os.environ.get("PATH", ""))
    from scripts import check_runner

    written: list[Path] = []

    def track_atomic(path: Path, data: object, **kwargs):
        written.append(path)
        return check_runner.atomic_json(path, data, **kwargs)

    monkeypatch.setattr(codex_live, "atomic_json", track_atomic)
    code = codex_live.run(args, max_bytes=None, output=output)
    assert code in (0, 1)
    assert report in written
    payload = json.loads(report.read_text())
    assert "passed" in payload and "suites" in payload
    assert [p.name for p in output.iterdir() if p.name.startswith(".results-")] == []
