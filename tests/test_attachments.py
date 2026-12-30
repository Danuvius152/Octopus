"""Tests for the file/image attachment feature.

Covers the on-disk storage module, the upload/download HTTP endpoints,
and the session_manager glue that resolves attachment ids → absolute
file paths and prepends an `<attachments>` header to the prompt.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import sys
from pathlib import Path

import pytest
from starlette.datastructures import UploadFile

from server import app_agent, deps
from server.applications import ApplicationManager
from server.attachments import (
    MAX_FILE_BYTES,
    AttachmentError,
    get_path,
    save_upload,
)
from server.database import Database
from server.harness import get_harness
from server.harness.claude_code import ClaudeDriver
from server.main import app
from server.routers import applications as app_routes
from server.session_manager import session_manager
from server.sessions import SessionManager
from server.users import UserManager
from server.workspace import paths_for
from tests.attachment_runtime import account_user_id as account_user_id
from tests.attachment_runtime import attachments_root as attachments_root
from tests.attachment_runtime import client as client
from tests.attachment_runtime import storage_user_id as storage_user_id
from tests.attachment_runtime import users_root as users_root
from tests.harness_profiles import process_profile


@pytest.fixture
def runtime_input(tmp_path, monkeypatch):
    """Capture the actual input frame delivered to an offline Python child."""
    received = tmp_path / "received-input.json"
    model = tmp_path / "attachment_model.py"
    model.write_text(
        "import json,sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text(sys.stdin.readline())\n"
        "print(json.dumps({'type':'thread.started','thread_id':'attachment-thread'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}}),flush=True)\n"
        "sys.stdin.read()\n"
    )
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, binary=sys.executable,
        new_driver=ClaudeDriver, can_steer=True, reusable=True,
        build_turn_argv=lambda context: (
            [sys.executable, "-u", str(model), str(received)], {"cwd": context.working_dir},
        ),
    ))
    return received


# ---------------------------------------------------------------------------
# Storage module — unit-level
# ---------------------------------------------------------------------------


def test_save_upload_writes_file_and_returns_metadata(attachments_root, storage_user_id):
    rec = save_upload("sess-abc", "hello.txt", b"hi there", declared_mime="text/plain",
                      user_id=storage_user_id)
    assert rec.size == 8
    assert rec.filename == "hello.txt"
    assert rec.mime_type == "text/plain"
    assert rec.path.is_file()
    assert rec.path.read_bytes() == b"hi there"
    # Layout is `<id>__<filename>` inside the session subdir
    assert rec.path.parent.name == "sess-abc"
    assert rec.path.name.endswith("__hello.txt")
    assert rec.path.name.startswith(rec.id + "__")


def test_save_upload_rejects_oversize(attachments_root, storage_user_id):
    big = b"x" * (MAX_FILE_BYTES + 1)
    with pytest.raises(AttachmentError):
        save_upload("s", "big.bin", big, user_id=storage_user_id)


def test_save_upload_rejects_empty(attachments_root, storage_user_id):
    with pytest.raises(AttachmentError):
        save_upload("s", "empty.txt", b"", user_id=storage_user_id)


def test_save_upload_sanitizes_filename(attachments_root, storage_user_id):
    rec = save_upload("s", "../../../etc/passwd", b"data", user_id=storage_user_id)
    # Path separators stripped; .. runs collapsed; file lands inside session dir
    assert "/" not in rec.path.name
    assert "\\" not in rec.path.name
    assert rec.path.parent.name == "s"
    assert ".." not in rec.filename


def test_save_upload_handles_blank_filename(attachments_root, storage_user_id):
    rec = save_upload("s", "", b"data", user_id=storage_user_id)
    assert rec.filename  # always non-empty fallback
    assert rec.path.is_file()


def test_get_path_roundtrip(attachments_root, storage_user_id, monkeypatch):
    from server.config import settings

    rec = save_upload("s", "hello.txt", b"data", user_id=storage_user_id)
    found = get_path("s", rec.id, user_id=storage_user_id)
    assert found == rec.path
    private = attachments_root / "metrics.db"
    private.hardlink_to(rec.path)
    monkeypatch.setattr(settings, "metrics_db_path", str(private))
    assert get_path("s", rec.id, user_id=storage_user_id) is None


def test_get_path_missing_returns_none(attachments_root, storage_user_id):
    assert get_path("nonexistent", "abcdef123456", user_id=storage_user_id) is None
    rec = save_upload("s", "hello.txt", b"data", user_id=storage_user_id)
    assert get_path("s", "wrongid000000", user_id=storage_user_id) is None
    # Real id still resolves
    assert get_path("s", rec.id, user_id=storage_user_id) == rec.path


def test_get_path_rejects_traversal(attachments_root, storage_user_id):
    save_upload("s", "ok.txt", b"data", user_id=storage_user_id)
    # Path separators in the id can't escape the session dir
    assert get_path("s", "../other", user_id=storage_user_id) is None
    assert get_path("s", "..\\other", user_id=storage_user_id) is None


def test_upload_does_not_follow_a_session_directory_symlink(attachments_root, storage_user_id):
    outside = attachments_root / "other-session"
    outside.mkdir()
    (attachments_root / "s").symlink_to(outside, target_is_directory=True)
    with pytest.raises(AttachmentError):
        save_upload("s", "evidence.txt", b"Do not write to the other session",
                    user_id=storage_user_id)
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------------------
# HTTP endpoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("length", [0, 1, 128, 129, 1024])
@pytest.mark.parametrize("declared_size", [None, 1, 1024])
async def test_upload_bounds_actual_materialization(client, account_user_id, monkeypatch, length, declared_size):
    from server import attachments as storage
    from server.routers import attachments

    agent = await session_manager.db.get_system_agent(account_user_id)
    created = await client.post("/api/sessions", json={"agent_id": agent["id"], "name": "Bounded upload"})
    assert created.status_code == 201
    sid = created.json()["id"]
    monkeypatch.setattr(attachments, "MAX_FILE_BYTES", 128)
    monkeypatch.setattr(storage, "MAX_FILE_BYTES", 128)
    read = UploadFile.read
    reads = []

    async def counted(upload, size=-1):
        upload.size = declared_size
        value = await read(upload, size)
        reads.append((size, len(value)))
        return value

    monkeypatch.setattr(UploadFile, "read", counted)
    content = b"x" * length
    uploaded = await client.post(f"/api/sessions/{sid}/attachments", files={"file": ("bounded.txt", content, "text/plain")})
    assert reads and all(0 <= size <= 129 for size, _ in reads)
    assert sum(count for _, count in reads) <= 129
    if 0 < length <= 128:
        assert uploaded.status_code == 201
        meta = uploaded.json()
        assert meta["size"] == length
        assert get_path(sid, meta["id"], user_id=account_user_id).read_bytes() == content
        downloaded = await client.get(f"/api/sessions/{sid}/attachments/{meta['id']}")
        assert downloaded.status_code == 200 and downloaded.content == content
    else:
        assert uploaded.status_code == (400 if length == 0 else 413)
        assert not (paths_for(account_user_id).attachments / sid).exists()


@pytest.mark.parametrize("failure", ["read", "save"])
async def test_failed_upload_leaves_no_partial_file(client, account_user_id, monkeypatch, failure):
    agent = await session_manager.db.get_system_agent(account_user_id)
    created = await client.post("/api/sessions", json={"agent_id": agent["id"], "name": "Failed upload"})
    sid = created.json()["id"]
    destination = paths_for(account_user_id).attachments / sid
    write_bytes = Path.write_bytes

    async def fail_read(upload, size=-1):
        raise OSError(errno.EIO, "Upload read failed")

    def partial_write(path, content):
        if path.parent == destination:
            assert session_manager.db.drain_blockers() == (), "file I/O inherits no SQL deadline"
            write_bytes(path, content[:3])
            raise OSError(errno.ENOSPC, "Upload write failed")
        return write_bytes(path, content)

    with monkeypatch.context() as faults:
        if failure == "read":
            faults.setattr(UploadFile, "read", fail_read)
        else:
            faults.setattr(Path, "write_bytes", partial_write)
        with pytest.raises(OSError, match=f"Upload {failure if failure == 'read' else 'write'} failed"):
            await client.post(f"/api/sessions/{sid}/attachments", files={"file": ("failed.txt", b"complete payload", "text/plain")})
    assert not destination.exists() or list(destination.iterdir()) == []

    retried = await client.post(f"/api/sessions/{sid}/attachments", files={"file": ("retry.txt", b"complete payload", "text/plain")})
    assert retried.status_code == 201
    stored = get_path(sid, retried.json()["id"], user_id=account_user_id)
    assert stored.read_bytes() == b"complete payload"
    assert list(destination.iterdir()) == [stored]


@pytest.mark.asyncio
async def test_attachment_download_stays_on_checked_file(client, account_user_id, tmp_path, monkeypatch):
    from fastapi.responses import FileResponse

    from server.config import settings

    agent = await session_manager.db.get_system_agent(account_user_id)
    create = await client.post("/api/sessions", json={"agent_id": agent["id"], "name": "U"})
    sid = create.json()["id"]
    record = save_upload(sid, "document.txt", b"ordinary", user_id=account_user_id)
    private = tmp_path / "metrics.db"
    private.write_bytes(b"personal")
    monkeypatch.setattr(settings, "metrics_db_path", str(private))
    deliver = FileResponse.__call__

    async def replace(response, *args, **kwargs):
        record.path.unlink()
        record.path.symlink_to(private)
        await deliver(response, *args, **kwargs)

    monkeypatch.setattr(FileResponse, "__call__", replace)
    url = f"/api/sessions/{sid}/attachments/{record.id}"
    response = await client.get(url)
    assert record.path.is_symlink()
    assert response.status_code == 200 and response.content == b"ordinary"
    assert (await client.get(url)).status_code == 404


@pytest.mark.asyncio
async def test_upload_and_download_roundtrip(client, account_user_id):
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "U"}
    )
    sid = create.json()["id"]

    files = {"file": ("hello.txt", b"world", "text/plain")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=client.headers, files=files
    )
    assert up.status_code == 201
    meta = up.json()
    assert meta["filename"] == "hello.txt"
    assert meta["size"] == 5
    assert meta["mime_type"] == "text/plain"
    aid = meta["id"]

    # Bearer-header download
    dn = await client.get(
        f"/api/sessions/{sid}/attachments/{aid}", headers=client.headers
    )
    assert dn.status_code == 200
    assert dn.content == b"world"

    # Explicit query-token downloads remain supported for external clients.
    dn_q = await client.get(
        f"/api/sessions/{sid}/attachments/{aid}",
        params={"token": client.headers["Authorization"].removeprefix("Bearer ")},
        headers={"Authorization": ""}
    )
    assert dn_q.status_code == 200
    assert dn_q.content == b"world"


@pytest.mark.asyncio
async def test_upload_requires_auth(client, account_user_id):
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "Auth"}
    )
    sid = create.json()["id"]
    files = {"file": ("x.txt", b"x", "text/plain")}
    resp = await client.post(f"/api/sessions/{sid}/attachments", files=files, headers={"Authorization": ""})
    assert resp.status_code in (401, 403)
    token = client.headers["Authorization"].removeprefix("Bearer ")
    resp = await client.post(
        f"/api/sessions/{sid}/attachments", files=files, params={"token": token},
        headers={"Authorization": "", "Cookie": f"octopus_app_token={token}"},
    )
    assert resp.status_code == 401


@pytest.fixture
async def attachment_app(client, account_user_id):
    db = session_manager.db
    agent = await db.get_system_agent(account_user_id)
    created = await client.post("/api/sessions", json={"agent_id": agent["id"], "backend": "codex"})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    started_at = created.json()["created_at"]
    session_url = f"/api/sessions/{sid}"
    app_id = "attachment-builder"
    app_dir = paths_for(account_user_id).applications / app_id
    app_dir.mkdir(parents=True)
    await db.save_application(
        app_id=app_id, name="Attachment builder", app_dir=str(app_dir), created_at=started_at,
        updated_at=started_at, user_id=account_user_id, agent_id=agent["id"], session_id=sid,
    )
    return session_url, f"/api/applications/{app_id}", paths_for(account_user_id).attachments / sid


async def _assert_reopened_attachment_input(client, session_url, destination, db):
    upload_url = f"{session_url}/attachments"
    contents = b"new bytes"
    fresh = await client.post(upload_url, files={"file": ("after.txt", contents, "text/plain")})
    assert fresh.status_code == 201, fresh.text
    metadata = fresh.json()
    downloaded = await client.get(f"{upload_url}/{metadata['id']}")
    assert downloaded.status_code == 200 and downloaded.content == contents
    [stored] = list(destination.iterdir())
    assert stored.name == f"{metadata['id']}__after.txt"

    observed = (await client.get(session_url)).json()
    client_id, content = "ordinary-input-after-app-delete", "Use the new attachment"
    response = await client.post(f"{session_url}/submissions", json={
        "expected_backend": observed["backend"], "client_request_id": client_id, "content": content, "attachment_ids": [metadata["id"]],
    })
    assert response.status_code == 200 and response.json()["accepted"], response.text
    receipt = await client.get(f"{session_url}/submissions/{client_id}")
    assert receipt.status_code == 200 and receipt.json()["request_id"] == response.json()["request_id"]
    assert receipt.json()["input"]["attachment_ids"] == [metadata["id"]]
    row = await db.get_client_submission(destination.name, client_id)
    assert row["request_id"] == response.json()["request_id"]
    assert row["payload"]["source"] == "human"
    assert row["payload"]["operation"]["content"] == content
    assert row["payload"]["operation"]["attachment_ids"] == [metadata["id"]]
    assert row["payload"]["attachments"] == [{**metadata, "sha256": hashlib.sha256(contents).hexdigest()}]


@pytest.mark.parametrize("archive", [False, True])
async def test_upload_rechecks_session_when_app_deletion_starts(
    client, attachment_app, runtime_input, monkeypatch, archive,
):
    session_url, app_url, destination = attachment_app
    upload_url = f"{session_url}/attachments"
    db = session_manager.db
    app_manager = ApplicationManager()
    app_manager.bind(session_manager, db)
    agent_manager = app_agent.AppAgentManager()
    agent_manager.bind(session_manager, db, app_manager)
    monkeypatch.setattr(app_agent, "app_agent_manager", agent_manager)
    monkeypatch.setattr(app_routes, "_manager", app_manager)

    read_finished, resume_read = asyncio.Event(), asyncio.Event()
    deletion_recorded, resume_delete = asyncio.Event(), asyncio.Event()
    read, set_deletion = UploadFile.read, db.set_application_deletion
    parsed_files = []

    async def hold_after_read(file, size=-1):
        data = await read(file, size)
        if file.filename == "before.txt":
            parsed_files.append(file.file)
            read_finished.set()
            await resume_read.wait()
        return data

    async def hold_after_deletion_marker(app_id, state):
        await set_deletion(app_id, state)
        if state["phase"] == "retiring":
            deletion_recorded.set()
            await resume_delete.wait()

    monkeypatch.setattr(UploadFile, "read", hold_after_read)
    monkeypatch.setattr(db, "set_application_deletion", hold_after_deletion_marker)
    upload = asyncio.create_task(client.post(upload_url, files={"file": ("before.txt", b"old bytes")}))
    deletion = None
    try:
        await asyncio.wait_for(read_finished.wait(), 3)
        deletion = asyncio.create_task(client.delete(app_url, params={"keep_files": "true"}))
        await asyncio.wait_for(deletion_recorded.wait(), 3)
        if archive:
            archived = await client.post(f"{session_url}/archive", params={"replace": "false"})
            assert archived.status_code == 204, archived.text
        resume_read.set()
        rejected = await asyncio.wait_for(upload, 3)
        assert rejected.status_code == (404 if archive else 409), rejected.text
        assert parsed_files and all(file.closed for file in parsed_files)
        assert list(destination.glob("*")) == []

        resume_delete.set()
        # Keep the HTTP waiter alive for teardown if this assertion times out.
        deleted = await asyncio.wait_for(asyncio.shield(deletion), 3)
        assert deleted.status_code == 204, deleted.text
        assert (await client.get(app_url)).status_code == 404

        if not archive:
            await _assert_reopened_attachment_input(client, session_url, destination, db)
    finally:
        resume_read.set()
        resume_delete.set()
        await asyncio.gather(*(task for task in (upload, deletion) if task is not None), return_exceptions=True)
        agent_manager.shutdown()
        app_manager.shutdown()


async def test_app_delete_retry_reopens_the_session_loaded_at_startup(
    client, attachment_app, runtime_input, monkeypatch,
):
    session_url, app_url, destination = attachment_app
    db = session_manager.db
    await db.set_application_deletion(app_url.rsplit("/", 1)[1], {"phase": "files", "keep_files": True, "error": None})
    await session_manager.close_session_owners()
    restarted = SessionManager()
    await restarted.initialize(db, previous_writers_retired=True)
    monkeypatch.setitem(app.dependency_overrides, deps.get_session_manager, lambda: restarted)
    app_manager = ApplicationManager()
    app_manager.bind(restarted, db)
    monkeypatch.setattr(app_routes, "_manager", app_manager)

    app_row_deleted, release_session = asyncio.Event(), asyncio.Event()
    delete_app = db.delete_application

    async def hold_after_deleting_row(app_id, **kwargs):
        result = await delete_app(app_id, **kwargs)
        app_row_deleted.set()
        await release_session.wait()
        return result

    monkeypatch.setattr(db, "delete_application", hold_after_deleting_row)
    deletion = asyncio.create_task(client.delete(app_url, params={"keep_files": "true"}))
    try:
        await asyncio.wait_for(app_row_deleted.wait(), 3)
        assert (await client.get(app_url)).status_code == 404
        rejected = await client.post(f"{session_url}/attachments", files={"file": ("closed.txt", b"still closed")})
        assert rejected.status_code == 409, rejected.text
        assert list(destination.glob("*")) == []
        release_session.set()
        deleted = await asyncio.wait_for(deletion, 3)
        assert deleted.status_code == 204, deleted.text
        await _assert_reopened_attachment_input(client, session_url, destination, db)
    finally:
        release_session.set()
        await asyncio.gather(deletion, return_exceptions=True)
        app_manager.shutdown()


@pytest.mark.parametrize(("filename", "stored"), [
    ("a" * 250 + ".txt", "a" * 196 + ".txt"),
    ("中" * 100 + ".txt", "中" * 65 + ".txt"),
    ("😀" * 100 + ".txt", "😀" * 49 + ".txt"),
    ("中" * 100 + "." + "界" * 16, "中" * 50 + "." + "界" * 16),
    ("n." + "扩" * 100, "n." + "扩" * 66),
    ("a" * 200, "a" * 200),
])
async def test_unicode_attachment_names_roundtrip_with_a_byte_budget(client, account_user_id, filename, stored):
    agent = await session_manager.db.get_system_agent(account_user_id)
    created = await client.post("/api/sessions", json={"agent_id": agent["id"], "name": "Names"})
    sid = created.json()["id"]
    uploaded = await client.post(
        f"/api/sessions/{sid}/attachments", files={"file": (filename, b"contents", "text/plain")}
    )
    assert uploaded.status_code == 201
    meta = uploaded.json()
    assert meta["filename"] == stored
    path = get_path(sid, meta["id"], user_id=account_user_id)
    assert path.name == meta["id"] + "__" + stored
    assert len(path.name.encode("utf-8")) <= 214
    downloaded = await client.get(f"/api/sessions/{sid}/attachments/{meta['id']}")
    assert downloaded.status_code == 200
    assert downloaded.content == b"contents"


@pytest.mark.asyncio
async def test_upload_unknown_session_404(client):
    files = {"file": ("x.txt", b"x", "text/plain")}
    resp = await client.post(
        "/api/sessions/nope/attachments", headers=client.headers, files=files
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_download_missing_404(client, account_user_id):
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "M"}
    )
    sid = create.json()["id"]
    resp = await client.get(
        f"/api/sessions/{sid}/attachments/doesnotexist", headers=client.headers
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_download_wrong_token_401(client, account_user_id):
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "WT"}
    )
    sid = create.json()["id"]
    files = {"file": ("x.txt", b"x", "text/plain")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=client.headers, files=files
    )
    aid = up.json()["id"]
    # Wrong query token
    resp = await client.get(
        f"/api/sessions/{sid}/attachments/{aid}?token=wrong", headers={"Authorization": ""}
    )
    assert resp.status_code == 401
    # No token at all
    resp = await client.get(f"/api/sessions/{sid}/attachments/{aid}", headers={"Authorization": ""})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_delete_session_closes_downloads_and_keeps_original_file_paths(client, account_user_id):
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "Cleanup"}
    )
    sid = create.json()["id"]
    files = {"file": ("a.txt", b"hi", "text/plain")}
    uploaded = await client.post(
        f"/api/sessions/{sid}/attachments", headers=client.headers, files=files
    )
    assert uploaded.status_code == 201
    session_dir = paths_for(account_user_id).attachments / sid
    assert session_dir.is_dir()

    deleted = await client.delete(f"/api/sessions/{sid}", headers=client.headers)
    assert deleted.status_code == 204
    retained = list(session_dir.iterdir())
    assert len(retained) == 1 and retained[0].read_bytes() == b"hi"
    assert (await client.get(f"/api/sessions/{sid}/attachments/{uploaded.json()['id']}")).status_code == 404


# ---------------------------------------------------------------------------
# session_manager glue — attachment_ids prepend a header to the prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_message_prepends_attachment_header(
    client, account_user_id, runtime_input,
):
    """An uploaded attachment's absolute path is injected into the prompt
    that hits the backend, so the agent can `Read` it.

    An offline Python child captures the actual input frame.
    """
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "P", "backend": "codex"}
    )
    sid = create.json()["id"]
    files = {"file": ("notes.txt", b"hello", "text/plain")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=client.headers, files=files
    )
    aid = up.json()["id"]

    receipt = await session_manager.start_message(
        sid, "what's in this file?", attachment_ids=[aid]
    )
    assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"

    prompt = json.loads(runtime_input.read_text())["message"]["content"]
    assert "<attachments>" in prompt
    assert "</attachments>" in prompt
    # Absolute path to the file we uploaded should be in the header
    expected_path = get_path(sid, aid, user_id=account_user_id)
    assert expected_path is not None
    assert str(expected_path) in prompt
    # Original user text still present, after the header
    assert "what's in this file?" in prompt
    assert prompt.index("</attachments>") < prompt.index("what's in this file?")


@pytest.mark.asyncio
async def test_send_message_no_attachments_unchanged(client, account_user_id, runtime_input):
    """No attachments → no `<attachments>` block, prompt is verbatim."""
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "Plain", "backend": "codex"}
    )
    sid = create.json()["id"]

    receipt = await session_manager.start_message(sid, "hello there")
    assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
    assert json.loads(runtime_input.read_text())["message"]["content"] == "hello there"


@pytest.mark.asyncio
async def test_send_message_missing_attachment_id_rejects_complete_input(
    client, account_user_id, runtime_input,
):
    """Execution rechecks the files and records a recoverable failure."""
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "Drop", "backend": "codex"}
    )
    sid = create.json()["id"]

    uploaded = await client.post(
        f"/api/sessions/{sid}/attachments", headers=client.headers,
        files={"file": ("vanishing.txt", b"Required original bytes", "text/plain")},
    )
    aid = uploaded.json()["id"]
    paused = asyncio.Event()

    async def pause_before_claim(event):
        if event.get("session_id") == sid and event.get("type") == "dequeued" and not paused.is_set():
            await session_manager.interrupt(sid)
            paused.set()

    session_manager.on_broadcast("pause-attachment-before-claim", pause_before_claim)
    try:
        receipt = await session_manager.start_message(sid, "still send", attachment_ids=[aid])
        assert receipt.accepted
        await asyncio.wait_for(paused.wait(), 5)
        await session_manager.await_session_execution(sid, timeout=5)
        get_path(sid, aid, user_id=account_user_id).unlink()
        await session_manager.resume_dispatch(sid)
        completed = await asyncio.wait_for(receipt.wait(), 5)
    finally:
        session_manager.remove_broadcast("pause-attachment-before-claim")
    assert not runtime_input.exists()
    assert completed.outcome.code == "attachment_unavailable"
    messages = await session_manager.db.load_messages(sid)
    result = next(row for row in messages if row["type"] == "result")
    assert result["tool_input"]["rejected_input"] == {"content": "still send", "attachment_ids": [aid]}
    assert not [row for row in messages if row["role"] == "user"]


@pytest.mark.asyncio
async def test_user_message_persists_attachments_metadata(
    client, account_user_id, runtime_input,
):
    """After a turn with attachments, the DB row for the user message
    carries the metadata so the chat history can re-render the chips on
    reload."""
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "Persist", "backend": "codex"}
    )
    sid = create.json()["id"]
    files = {"file": ("doc.md", b"x", "text/markdown")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=client.headers, files=files
    )
    aid = up.json()["id"]

    receipt = await session_manager.start_message(sid, "look", attachment_ids=[aid])
    assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
    assert "look" in json.loads(runtime_input.read_text())["message"]["content"]

    msgs = await session_manager.db.load_messages(sid)
    user_msgs = [m for m in msgs if m["role"] == "user"]
    assert user_msgs, "user message wasn't persisted"
    assert user_msgs[0]["attachments"]
    persisted = user_msgs[0]["attachments"][0]
    assert persisted["id"] == aid
    assert persisted["filename"] == "doc.md"


@pytest.mark.asyncio
async def test_start_message_caps_attachment_count(client, account_user_id):
    """Too many attachments → ValueError surfacing as a WS error."""
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    create = await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "Cap"}
    )
    sid = create.json()["id"]
    too_many = [f"id{i}" for i in range(50)]
    with pytest.raises(ValueError, match="too many"):
        await session_manager.start_message(sid, "x", attachment_ids=too_many)


# ---------------------------------------------------------------------------
# Current storage reopening — nullable attachments retain their original meaning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_current_reopen_preserves_messages_without_attachments(tmp_path):
    """A retained NULL attachment list stays empty without rewriting the body."""
    db_path = tmp_path / "legacy.db"
    seed = Database(str(db_path))
    await seed.initialize()
    users = UserManager(seed)
    owner = await users.create_user(username="attachment-upgrade", password="attachment-password")
    agent = await seed.get_system_agent(owner["id"])
    await seed.save_session("legacy", "L", str(tmp_path), "2024-01-01T00:00:00Z",
                            agent_id=agent["id"], user_id=owner["id"])
    await seed.append_message("legacy", 0, "user", "text", "hi")
    await seed.close()

    db = Database(str(db_path))
    await db.initialize()
    msgs = await db.load_messages("legacy")
    assert len(msgs) == 1
    assert msgs[0]["content"] == "hi"
    assert msgs[0]["attachments"] == []  # default for legacy rows
    assert (await db.get_session_binding("legacy"))["user_id"] == owner["id"]
    await db.close()


@pytest.mark.asyncio
async def test_download_sets_cache_control_no_store(client, account_user_id):
    agent = await session_manager.db.get_system_agent(account_user_id)
    assert agent is not None
    sid = (await client.post(
        "/api/sessions", headers=client.headers, json={"agent_id": agent["id"], "name": "Cache"}
    )).json()["id"]
    aid = (await client.post(
        f"/api/sessions/{sid}/attachments",
        headers=client.headers,
        files={"file": ("secret.txt", b"private-bytes", "text/plain")},
    )).json()["id"]
    download = await client.get(f"/api/sessions/{sid}/attachments/{aid}", headers=client.headers)
    assert download.status_code == 200
    assert download.content == b"private-bytes"
    assert download.headers.get("cache-control") == "no-store"
