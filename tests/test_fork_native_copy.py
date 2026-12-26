"""Claude copy mechanics and cleanup of saved pre-native Codex fork artifacts.

Current Codex creation and cleanup use the native history saga, covered by
test_codex_app_server_fork.py and its real product-history counterpart.
"""

import asyncio
import json
import os
import threading
from pathlib import Path

import pytest

from server.harness import claude_code as cc
from server.harness import get_harness
from server.harness.events import HarnessCredential

# ----------------------------------------------------------------- Claude

def test_claude_project_slug_matches_cli(monkeypatch, tmp_path):
    # Pin the slug to the REAL CLI behavior (verified by the gated real test):
    # every non-alphanumeric char -> '-', case preserved, runs NOT collapsed.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    base = tmp_path / ".claude" / "projects"
    cases = {
        # underscores AND the trailing -re0 from pytest tmp dirs
        "/tmp/pytest-of-x/pytest-99/test_claude_native_copy_re0/src":
            "-tmp-pytest-of-x-pytest-99-test-claude-native-copy-re0-src",
        # dotfile dir -> double dash, case preserved, no collapse
        "/home/u/.octopus/fork/Octopus-a0434":
            "-home-u--octopus-fork-Octopus-a0434",
    }
    for wd, slug in cases.items():
        assert cc._claude_project_dir(wd) == base / slug


def _write_claude_transcript(base_home, working_dir, sid):
    """Seed a minimal real-shape Claude transcript under <home>/projects/<slug>."""
    d = cc._claude_project_dir(working_dir)
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    lines = [
        {"type": "operation", "sessionId": sid, "content": "x"},
        {"type": "user", "sessionId": sid, "cwd": working_dir, "message": "hi"},
        {"type": "assistant", "sessionId": sid, "cwd": working_dir, "message": "yo"},
    ]
    f.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return f


@pytest.mark.asyncio
async def test_claude_fork_copy_rewrites_and_resumes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    parent_wd, dest_wd = "/proj/parent", "/home/u/.octopus/fork/parent-abc"
    _write_claude_transcript(tmp_path, parent_wd, "pid-1")

    art = await cc._fork_copy(
        parent_working_dir=parent_wd, parent_resume_id="pid-1",
        dest_working_dir=dest_wd, new_resume_id="nid-2",
    )
    assert art.resume_id == "nid-2"
    assert art.needs_replay is False

    dest = cc._claude_project_dir(dest_wd) / "nid-2.jsonl"
    assert dest.is_file()
    rows = [json.loads(line) for line in dest.read_text().splitlines() if line]
    # Every sessionId rewritten; every cwd repointed to the copied dir.
    assert {r["sessionId"] for r in rows} == {"nid-2"}
    assert {r["cwd"] for r in rows if "cwd" in r} == {dest_wd}


@pytest.mark.asyncio
async def test_claude_fork_copy_fallback_when_no_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    # No parent resume id → replay fallback.
    art = await cc._fork_copy(
        parent_working_dir="/p", parent_resume_id=None,
        dest_working_dir="/d", new_resume_id="n",
    )
    assert art.resume_id is None and art.needs_replay is True
    # Resume id present but file missing → still fallback.
    art2 = await cc._fork_copy(
        parent_working_dir="/p", parent_resume_id="ghost",
        dest_working_dir="/d", new_resume_id="n",
    )
    assert art2.needs_replay is True


@pytest.mark.asyncio
async def test_claude_fork_cleanup_reraises_on_oserror(tmp_path, monkeypatch):
    # A real removal failure (not "already gone") must RE-RAISE so the saga
    # keeps the row for a retry instead of stranding the transcript (Vera).
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    dest_wd = "/x/y"
    d = cc._claude_project_dir(dest_wd)
    d.mkdir(parents=True, exist_ok=True)
    (d / "nid.jsonl").mkdir()  # a dir → unlink raises IsADirectoryError (OSError)
    with pytest.raises(OSError):
        await cc._fork_cleanup(dest_wd, "nid", "fork1")


@pytest.mark.asyncio
async def test_claude_fork_cleanup_removes_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    dest_wd = "/home/u/.octopus/fork/x-1"
    d = cc._claude_project_dir(dest_wd)
    d.mkdir(parents=True, exist_ok=True)
    (d / "nid.jsonl").write_text("{}\n")
    await cc._fork_cleanup(dest_wd, "nid", "fork1")
    assert not (d / "nid.jsonl").exists()
    # Idempotent + no-op for replay (resume id None).
    await cc._fork_cleanup(dest_wd, "nid", "fork1")
    await cc._fork_cleanup(dest_wd, None, "fork1")


async def test_claude_rejects_native_checkpoint_before_removing_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    transcript = _write_claude_transcript(tmp_path, "/fork", "native-id")
    cleanup = get_harness("claude-code").profile.fork_cleanup
    assert cleanup is not None
    with pytest.raises(ValueError, match="native fork checkpoint"):
        await cleanup("/fork", "native-id", "fork", artifact={
            "transport": "app-server", "phase": "created", "cleanup_allowed": True,
            "home": str(tmp_path), "source_thread_id": "source", "thread_id": "native-id",
        })
    assert transcript.exists()


# ----------------------------------------------------------------- Codex

def _write_codex_rollout(home_dir, rid):
    sess = Path(home_dir) / "sessions" / "2026" / "06" / "15"
    sess.mkdir(parents=True, exist_ok=True)
    f = sess / f"rollout-2026-06-15T00-00-00-{rid}.jsonl"
    lines = [
        {"type": "session_meta", "payload": {"id": rid, "cwd": "/whatever"}},
        {"type": "response_item", "payload": {"text": "hello"}},
    ]
    f.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return f


@pytest.mark.asyncio
async def test_codex_fork_cleanup_reraises_on_oserror(tmp_path, monkeypatch):
    home = tmp_path / "codexhome"
    home.mkdir()
    _write_codex_rollout(home, "rid-1")
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))
    _write_codex_rollout(home, "rid-2")  # Already saved by the retired strategy.

    def _boom(self, *a, **k):
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "unlink", _boom)
    with pytest.raises(OSError):
        await get_harness("codex").cleanup_incomplete_fork_artifacts("/y", "rid-2", "fork1", credential=cred)


@pytest.mark.asyncio
async def test_codex_fork_cleanup_removes_copy(tmp_path):
    home = tmp_path / "codexhome"
    home.mkdir()
    original = _write_codex_rollout(home, "rid-1")
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))
    copied = _write_codex_rollout(home, "rid-2")
    await get_harness("codex").cleanup_incomplete_fork_artifacts("/y", "rid-2", "fork1", credential=cred)
    assert not copied.exists()
    # The ORIGINAL rollout is untouched.
    assert original.exists()


@pytest.mark.asyncio
async def test_codex_fork_cleanup_removes_unreadable_and_legacy_copies(
    tmp_path, monkeypatch
):
    home = tmp_path / "codexhome"
    original = _write_codex_rollout(home, "rid-1")
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))
    copied = _write_codex_rollout(home, "rid-2")
    legacy = original.parent / "rollout-fork-rid-2.jsonl"
    legacy.write_text('{"type":"session_meta","payload":{"id":"rid-2"}}\n')

    def unreadable(self, *args, **kwargs):
        raise PermissionError("cannot read transcript")

    monkeypatch.setattr(Path, "open", unreadable)
    await get_harness("codex").cleanup_incomplete_fork_artifacts("/y", "rid-2", "fork1", credential=cred)
    assert not copied.exists()
    assert not legacy.exists()
    assert original.exists()
@pytest.mark.parametrize("authenticated", [False, True])
def test_codex_native_copy_auth_uses_the_selected_isolated_home(tmp_path, monkeypatch, authenticated):
    from tests.cli_gate import codex_home_with_auth

    selected = tmp_path / "selected-codex"
    selected.mkdir()
    if authenticated:
        (selected / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(selected))
    assert codex_home_with_auth() == (str(selected) if authenticated else None)


_UNSAFE_IDS = [
    "../escape",
    "a/b",
    "a\\b",
    ".hidden",
    "a..b",
    "a\x00b",
    "id*",
    "id?",
    "id[1]",
    "id\n",
]


@pytest.mark.asyncio
async def test_claude_fork_copy_runs_in_worker_thread_and_uses_utf8(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    parent_wd, dest_wd = "/proj/parent", "/home/u/.octopus/fork/parent-utf8"
    d = cc._claude_project_dir(parent_wd)
    d.mkdir(parents=True, exist_ok=True)
    src = d / "pid-utf8.jsonl"
    non_ascii = "你好世界 — café"
    src.write_text(
        json.dumps({"type": "user", "sessionId": "pid-utf8", "cwd": parent_wd, "message": non_ascii}, ensure_ascii=False)
        + "\n"
        + f"raw fallback {non_ascii}\n",
        encoding="utf-8",
    )

    event_loop_thread = threading.get_ident()
    open_calls: list[tuple[str, int, str | None]] = []
    real_open = Path.open

    def tracking_open(self, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if self.name.startswith(("pid-utf8", "nid-utf8")):
            open_calls.append((self.name, threading.get_ident(), encoding))
        return real_open(self, mode, buffering, encoding, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)

    art = await cc._fork_copy(
        parent_working_dir=parent_wd, parent_resume_id="pid-utf8",
        dest_working_dir=dest_wd, new_resume_id="nid-utf8",
    )
    assert art.resume_id == "nid-utf8" and art.needs_replay is False
    assert open_calls, "Expected Path.open to be invoked for transcript copy"
    assert all(tid != event_loop_thread for _, tid, _ in open_calls)
    assert all(enc == "utf-8" for _, _, enc in open_calls)

    dest = cc._claude_project_dir(dest_wd) / "nid-utf8.jsonl"
    lines = dest.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["message"] == non_ascii
    assert json.loads(lines[0])["sessionId"] == "nid-utf8"
    assert json.loads(lines[0])["cwd"] == dest_wd
    assert lines[1] == f"raw fallback {non_ascii}"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", _UNSAFE_IDS)
async def test_claude_fork_copy_rejects_unsafe_parent_resume_id(tmp_path, monkeypatch, bad_id):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    parent_wd, dest_wd = "/proj/parent", "/proj/dest"
    proj = cc._claude_project_dir(parent_wd)
    proj.mkdir(parents=True, exist_ok=True)
    # Place decoy file at parent level in case traversal escapes.
    decoy = proj.parent / "escape.jsonl"
    decoy.write_text('{"sessionId":"../escape"}\n', encoding="utf-8")

    with pytest.raises(ValueError, match="Unsafe"):
        await cc._fork_copy(
            parent_working_dir=parent_wd, parent_resume_id=bad_id,
            dest_working_dir=dest_wd, new_resume_id="safe-new",
        )
    assert not (cc._claude_project_dir(dest_wd) / "safe-new.jsonl").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [*_UNSAFE_IDS, ""])
async def test_claude_fork_copy_rejects_unsafe_new_resume_id(tmp_path, monkeypatch, bad_id):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    parent_wd, dest_wd = "/proj/parent", "/proj/dest"
    _write_claude_transcript(tmp_path, parent_wd, "pid-1")
    with pytest.raises(ValueError, match="Unsafe"):
        await cc._fork_copy(
            parent_working_dir=parent_wd, parent_resume_id="pid-1",
            dest_working_dir=dest_wd, new_resume_id=bad_id,
        )
    assert not cc._claude_project_dir(dest_wd).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", _UNSAFE_IDS)
async def test_claude_fork_cleanup_rejects_unsafe_resume_id_hint(tmp_path, monkeypatch, bad_id):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    dest_wd = "/x/y"
    d = cc._claude_project_dir(dest_wd)
    d.mkdir(parents=True, exist_ok=True)
    decoy = d.parent / "escape.jsonl"
    decoy.write_text("{}\n", encoding="utf-8")
    sibling = d / "safe.jsonl"
    sibling.write_text("{}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Unsafe"):
        await cc._fork_cleanup(dest_wd, bad_id, "fork-unsafe")
    assert decoy.exists()
    assert sibling.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["*", "rid-*", "rid-?", "[r]id-1", *_UNSAFE_IDS])
async def test_codex_legacy_fork_cleanup_rejects_unsafe_resume_id_hint(tmp_path, bad_id):
    home = tmp_path / "codexhome"
    original = _write_codex_rollout(home, "rid-1")
    legacy = original.parent / "rollout-fork-rid-1.jsonl"
    legacy.write_text('{"type":"session_meta","payload":{"id":"rid-1"}}\n', encoding="utf-8")
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))

    with pytest.raises(ValueError, match="Unsafe"):
        await get_harness("codex").cleanup_incomplete_fork_artifacts("/y", bad_id, "fork-unsafe", credential=cred)
    assert original.exists()
    assert legacy.exists()


@pytest.mark.asyncio
async def test_codex_legacy_fork_cleanup_exact_match_preserves_other_rollouts(tmp_path):
    home = tmp_path / "codexhome"
    original = _write_codex_rollout(home, "rid-1")
    copied = _write_codex_rollout(home, "rid-2")
    legacy = original.parent / "rollout-fork-rid-2.jsonl"
    legacy.write_text('{"type":"session_meta","payload":{"id":"rid-2"}}\n', encoding="utf-8")
    other_suffix = original.parent / "rollout-2026-06-15T00-00-00-other-rid-2.jsonl"
    other_suffix.write_text('{"type":"session_meta","payload":{"id":"other-rid-2"}}\n', encoding="utf-8")
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))

    await get_harness("codex").cleanup_incomplete_fork_artifacts("/y", "rid-2", "fork-ok", credential=cred)
    assert not copied.exists()
    assert not legacy.exists()
    assert original.exists()
    assert other_suffix.exists()


# ----------------------------------------------------------------- B2 / B10 / B12


@pytest.mark.asyncio
async def test_claude_fork_copy_waits_for_writer_thread_across_repeated_cancellation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    parent_wd, dest_wd = "/proj/parent", "/proj/dest-cancel"
    _write_claude_transcript(tmp_path, parent_wd, "pid-1")

    started = asyncio.Event()
    release = threading.Event()
    exited = threading.Event()
    loop = asyncio.get_running_loop()
    real_copy = cc._copy_claude_transcript

    def blocked_copy(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            if not release.wait(5):
                raise TimeoutError("copy barrier was not released")
            return real_copy(*args, **kwargs)
        finally:
            exited.set()

    monkeypatch.setattr(cc, "_copy_claude_transcript", blocked_copy)
    task = asyncio.create_task(
        cc._fork_copy(
            parent_working_dir=parent_wd,
            parent_resume_id="pid-1",
            dest_working_dir=dest_wd,
            new_resume_id="nid-cancel",
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done(), "fork_copy returned before writer thread exited on first cancel"
        assert not exited.is_set()
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done(), "fork_copy returned before writer thread exited on repeat cancel"
        assert not exited.is_set()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert exited.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable_target", ["home", "sessions", "day"])
async def test_codex_legacy_fork_cleanup_propagates_unreadable_directory(tmp_path, unreadable_target):
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX directory permission checks")
    home = tmp_path / "codexhome"
    copied = _write_codex_rollout(home, "rid-unreadable")
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))
    target = {
        "home": home,
        "sessions": home / "sessions",
        "day": copied.parent,
    }[unreadable_target]
    old_mode = target.stat().st_mode
    target.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            await get_harness("codex").cleanup_incomplete_fork_artifacts(
                "/y", "rid-unreadable", "fork-perm", credential=cred
            )
    finally:
        target.chmod(old_mode)
    assert copied.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_kind", ["file", "dangling_symlink"])
async def test_codex_legacy_fork_cleanup_rejects_unverifiable_sessions_root(tmp_path, root_kind):
    home = tmp_path / "codexhome"
    home.mkdir()
    sessions = home / "sessions"
    if root_kind == "file":
        sessions.write_text("not a dir", encoding="utf-8")
        expected = NotADirectoryError
    else:
        sessions.symlink_to(tmp_path / "missing-target")
        expected = FileNotFoundError
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))
    with pytest.raises(expected):
        await get_harness("codex").cleanup_incomplete_fork_artifacts(
            "/y", "rid-root", "fork-root", credential=cred
        )


@pytest.mark.asyncio
async def test_codex_legacy_fork_cleanup_allows_absent_sessions_root(tmp_path):
    home = tmp_path / "codexhome"
    home.mkdir()
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))
    await get_harness("codex").cleanup_incomplete_fork_artifacts(
        "/y", "rid-absent", "fork-absent", credential=cred
    )


_LEADING_HYPHEN_IDS = ["-p", "--resume", "--dangerously-skip-permissions", "-abc", "-"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", _LEADING_HYPHEN_IDS)
async def test_claude_fork_copy_rejects_leading_hyphen_ids(tmp_path, monkeypatch, bad_id):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    parent_wd, dest_wd = "/proj/parent", "/proj/dest-hyphen"
    _write_claude_transcript(tmp_path, parent_wd, "pid-1")
    with pytest.raises(ValueError, match="Unsafe"):
        await cc._fork_copy(
            parent_working_dir=parent_wd,
            parent_resume_id=bad_id,
            dest_working_dir=dest_wd,
            new_resume_id="safe-new",
        )
    with pytest.raises(ValueError, match="Unsafe"):
        await cc._fork_copy(
            parent_working_dir=parent_wd,
            parent_resume_id="pid-1",
            dest_working_dir=dest_wd,
            new_resume_id=bad_id,
        )
    assert not cc._claude_project_dir(dest_wd).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("good_id", ["_valid_id", "valid_id_123"])
async def test_claude_fork_copy_accepts_underscore_ids(tmp_path, monkeypatch, good_id):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    parent_wd, dest_wd = "/proj/parent", f"/proj/dest-{good_id}"
    _write_claude_transcript(tmp_path, parent_wd, good_id)
    art = await cc._fork_copy(
        parent_working_dir=parent_wd,
        parent_resume_id=good_id,
        dest_working_dir=dest_wd,
        new_resume_id=f"{good_id}_copy",
    )
    assert art.resume_id == f"{good_id}_copy"
    assert art.needs_replay is False


@pytest.mark.asyncio
async def test_legacy_cleanup_still_removes_leading_hyphen_artifacts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    dest_wd = "/proj/legacy-hyphen"
    claude_dir = cc._claude_project_dir(dest_wd)
    claude_dir.mkdir(parents=True, exist_ok=True)
    claude_file = claude_dir / "-legacy-id.jsonl"
    claude_file.write_text("{}\n", encoding="utf-8")
    await cc._fork_cleanup(dest_wd, "-legacy-id", "fork-claude-legacy")
    assert not claude_file.exists()

    home = tmp_path / "codexhome"
    rollout = _write_codex_rollout(home, "-legacy-id")
    legacy = rollout.parent / "rollout-fork--legacy-id.jsonl"
    legacy.write_text('{"type":"session_meta","payload":{"id":"-legacy-id"}}\n', encoding="utf-8")
    cred = HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home))
    await get_harness("codex").cleanup_incomplete_fork_artifacts(
        "/y", "-legacy-id", "fork-codex-legacy", credential=cred
    )
    assert not rollout.exists()
    assert not legacy.exists()
