"""Codex admits ordinary conversations only through the App Server."""


import pytest

from server.harness import RunConfig, get_harness


def test_ordinary_codex_uses_native_host_without_transport_selection(tmp_path):
    run = get_harness("codex").create_run(RunConfig(mcp_servers=[]))
    argv, _ = run.build_argv("One original input", str(tmp_path))
    assert argv[1] == "app-server"
    assert run.can_steer and not run.reusable
    assert "One original input" not in argv


def test_explicit_exec_cannot_start_a_codex_request():
    with pytest.raises(ValueError, match="Unknown Codex transport"):
        get_harness("codex").create_run(RunConfig(transport="exec", mcp_servers=[]))
