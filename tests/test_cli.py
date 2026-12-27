"""Tests for the CLI module."""

import json
from pathlib import Path

import pytest

from server.cli import (
    build_import_payload,
    build_parser,
    discover_sessions,
    do_pull,
    get_project_dir,
)


class TestGetProjectDir:
    def test_escapes_slashes(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        result = get_project_dir("/home/user/my-project")
        assert result == Path.home() / ".claude" / "projects" / "-home-user-my-project"

    def test_root_dir(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        result = get_project_dir("/")
        assert result == Path.home() / ".claude" / "projects" / "-"

    @pytest.mark.parametrize("cwd,slug", [
        ("/home/u/my_proj.空", "-home-u-my-proj--"),
        ("C:\\work\\a.b_c", "C--work-a-b-c"),
        ("/repo/" + "a" * 260, "-repo-" + "a" * 260),
    ])
    @pytest.mark.parametrize("configured", [False, True])
    def test_matches_existing_harness_path_rules(self, tmp_path, monkeypatch, cwd, slug, configured):
        from server.harness.claude_code import _claude_project_dir

        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
        if configured:
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom-config"))
        else:
            monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        base = tmp_path / "custom-config" if configured else tmp_path / "home" / ".claude"
        expected = base / "projects" / slug
        assert get_project_dir(cwd) == expected == _claude_project_dir(cwd)

    def test_omitted_cwd_uses_current_directory(self, tmp_path, monkeypatch):
        from server.harness.claude_code import _claude_project_dir

        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom-config"))
        monkeypatch.chdir(tmp_path)
        assert get_project_dir() == _claude_project_dir(str(tmp_path))


class TestDiscoverSessions:
    def test_empty_dir(self, tmp_path):
        sessions = discover_sessions(tmp_path)
        assert sessions == []

    def test_nonexistent_dir(self, tmp_path):
        sessions = discover_sessions(tmp_path / "nope")
        assert sessions == []

    def test_finds_jsonl_files(self, tmp_path):
        # Create a JSONL file with a user message
        data = {
            "type": "user",
            "sessionId": "abc-123",
            "cwd": "/test",
            "message": {"role": "user", "content": "hello world"},
        }
        (tmp_path / "abc-123.jsonl").write_text(
            '{"type":"summary"}\n'
            '{"type":"user","message":{"content":[{"type":"tool_result","content":"tool output"}]}}\n'
            + json.dumps(data) + "\n"
        )

        sessions = discover_sessions(tmp_path)
        assert len(sessions) == 1
        assert sessions[0]["session_id"] == "abc-123"
        assert sessions[0]["preview"] == "hello world"

    @pytest.mark.parametrize("role", ["assistant", "user"])
    def test_later_broken_text_block_invalidates_the_message_preview(self, tmp_path, role):
        blocks = [{"type": "text", "text": "first"}, {"type": "text", "text": 42}]
        (tmp_path / "broken.jsonl").write_text(
            json.dumps({"type": role, "message": {"role": role, "content": blocks}})
            + '\n{"type":"user","message":{"role":"user","content":"later"}}'
        )

        assert discover_sessions(tmp_path)[0]["preview"] == "(no preview)"

    def test_unusable_json_values_get_no_preview(self, tmp_path):
        (tmp_path / "empty.jsonl").write_text('{"type":"user","message":{"content":""}}')
        (tmp_path / "integer.jsonl").write_text("9" * 5000)
        (tmp_path / "surrogate.jsonl").write_text(r'{"type":"user","message":{"content":"\ud800"}}')

        assert [row["preview"] for row in discover_sessions(tmp_path)] == ["(no preview)"] * 3

    def test_ignores_non_jsonl(self, tmp_path):
        (tmp_path / "notes.txt").write_text("not a session")
        (tmp_path / "abc.jsonl").write_text(
            json.dumps({
                "type": "user",
                "sessionId": "abc",
                "message": {"role": "user", "content": "hi"},
            }) + "\n"
        )
        sessions = discover_sessions(tmp_path)
        assert len(sessions) == 1


class TestBuildImportPayload:
    def test_payload_structure(self, tmp_path):
        lines = [
            json.dumps({
                "type": "user",
                "sessionId": "sess-42",
                "cwd": "/home/user/proj",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "user", "content": "implement feature X"},
            }),
            json.dumps({
                "type": "assistant",
                "sessionId": "sess-42",
                "cwd": "/home/user/proj",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Sure!"}],
                },
            }),
        ]
        path = tmp_path / "sess-42.jsonl"
        path.write_text("\n".join(lines) + "\n")

        payload = build_import_payload(path)
        assert payload["claude_session_id"] == "sess-42"
        assert payload["working_dir"] == "/home/user/proj"
        assert "implement feature X" in payload["name"]
        assert len(payload["messages"]) == 2
        assert payload["messages"][0]["role"] == "user"
        assert payload["messages"][1]["role"] == "assistant"

    def test_custom_name(self, tmp_path):
        path = tmp_path / "s.jsonl"
        path.write_text(
            json.dumps({
                "type": "user",
                "sessionId": "s",
                "cwd": "/",
                "message": {"role": "user", "content": "yo"},
            }) + "\n"
        )
        payload = build_import_payload(path, name="My Custom Name")
        assert payload["name"] == "My Custom Name"


class TestBuildParser:
    def test_serve_default(self):
        parser = build_parser()
        args = parser.parse_args([])
        assert args.command is None

    def test_serve_explicit(self):
        parser = build_parser()
        args = parser.parse_args(["serve"])
        assert args.command == "serve"

    def test_handoff_with_args(self):
        parser = build_parser()
        args = parser.parse_args([
            "handoff",
            "--session-id", "abc-123",
            "--server", "http://remote:9000",
            "--token", "secret",
            "--name", "My Session",
        ])
        assert args.command == "handoff"
        assert args.session_id == "abc-123"
        assert args.server == "http://remote:9000"
        assert args.token == "secret"
        assert args.name == "My Session"

    def test_pull_with_args(self):
        parser = build_parser()
        args = parser.parse_args([
            "pull",
            "session-42",
            "--server", "http://remote:9000",
            "--token", "secret",
            "--cwd", "/home/user/proj",
        ])
        assert args.command == "pull"
        assert args.session_id == "session-42"
        assert args.server == "http://remote:9000"
        assert args.token == "secret"
        assert args.cwd == "/home/user/proj"

    def test_pull_defaults(self):
        parser = build_parser()
        args = parser.parse_args(["pull", "sess-1"])
        assert args.command == "pull"
        assert args.session_id == "sess-1"
        assert args.server == "http://localhost:8000"
        assert args.token == "changeme"
        assert args.cwd is None
        assert args.project_dir is None

    def test_pull_project_dir_override(self):
        parser = build_parser()
        args = parser.parse_args([
            "pull", "sess-1",
            "--project-dir", "/custom/path",
        ])
        assert args.project_dir == "/custom/path"


class TestDoPull:
    def test_generates_uuid_when_no_claude_session_id(self, monkeypatch, capsys, tmp_path):
        """do_pull should generate a UUID and write JSONL when claude_session_id is missing."""

        # The typed export captures the codec inputs without a native ID.
        response_data = json.dumps({
            "snapshot": {"session_id": "oct-123", "user_id": "owner", "through_id": 1,
                         "expected_count": 1, "max_seq": 0, "backend": "claude-code",
                         "claude_session_id": None, "working_dir": "/proj"},
            "messages": [{"role": "user", "content": "hello", "type": "text", "seq": 0}],
            "has_more": False, "next_after_seq": None,
        }).encode("utf-8")

        class FakeResponse:
            def __init__(self):
                self._data = response_data
            def read(self):
                return self._data
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass

        monkeypatch.setattr("urllib.request.urlopen", lambda req, **kwargs: FakeResponse())

        parser = build_parser()
        args = parser.parse_args(["pull", "oct-123", "--project-dir", str(tmp_path)])

        do_pull(args)

        captured = capsys.readouterr()
        assert "No claude_session_id on server" in captured.out
        assert "generated" in captured.out

        # Verify a JSONL file was written
        jsonl_files = list(tmp_path.glob("*.jsonl"))
        assert len(jsonl_files) == 1


class TestDoMonitor:
    def test_refuses_metrics_outside_installation(self, tmp_path, monkeypatch, capsys):
        from server.cli import do_monitor
        from server.config import settings

        path = tmp_path / "private.db"
        path.write_bytes(b"unrelated")
        monkeypatch.setattr(settings, "metrics_db_path", str(path))
        with pytest.raises(SystemExit) as exc:
            do_monitor(build_parser().parse_args(["monitor"]))
        assert exc.value.code == 1
        assert "installation" in capsys.readouterr().out

    def test_opens_metrics_db_path_containing_uri_special_chars(self, tmp_path, monkeypatch, capsys):
        import sqlite3

        from server.cli import do_monitor
        from server.config import settings
        from server.monitor.store import _SCHEMA

        special_dir = tmp_path / "metrics?dir#1"
        special_dir.mkdir()
        db_path = special_dir / "metrics?v1#a.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()

        monkeypatch.setattr(settings, "metrics_db_path", str(db_path))
        monkeypatch.setattr(settings, "db_path", str(special_dir / "main.db"))
        args = build_parser().parse_args(["monitor", "overview"])
        with pytest.raises(SystemExit) as exc:
            do_monitor(args)
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "Octopus — last" in out
