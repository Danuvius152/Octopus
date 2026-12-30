"""Deleting an ancestor does not invalidate a fork's owned attachment copy."""

import asyncio
import threading

import pytest

from server import attachments
from server.runtime_record_reads import RuntimeRecordError
from server.users import UserManager
from server.workspace import paths_for
from tests.test_account_file_layout import managed_files as managed_files
from tests.test_service_layout import account_installation as account_installation


async def _retained_fork_link(db, child, parent):
    # Simulate a damaged or dangling link in an otherwise valid v20 fork.
    async with db.transaction() as tx:
        await tx.execute("UPDATE sessions SET origin='fork', fork_status='ready', "
                         "fork_after_seq=-1, forked_from_session_id=? WHERE id=?", (parent, child))


@pytest.fixture
async def fork_chain(managed_files):
    _config, account, _profile, parent, client, manager = managed_files
    original = b"Exact bytes survive deleted and intermediate fork ancestors"
    uploaded = await client.post(f"/api/sessions/{parent.id}/attachments",
                                 files={"file": ("ancestry.txt", original, "text/plain")})
    assert uploaded.status_code == 201
    metadata = uploaded.json()
    await manager.db.append_message(parent.id, 0, "user", "text", "Original attachment", attachments=[metadata])
    for child, source in (("middlefork01", parent.id), ("lastfork0001", "middlefork01")):
        await manager.db.create_fork_session(
            fork_id=child, name=child, working_dir=parent.working_dir, created_at=parent.created_at,
            parent_id=source, backend=parent.backend, user_id=parent.user_id, agent_id=parent.agent_id,
            credential_id=None, resume_id=None, fork_after_seq=0,
        )
        async with manager.db.transaction() as tx:
            await tx.execute("UPDATE sessions SET fork_status='ready' WHERE id=?", (child,))
        await manager.db.update_session_field(child, archived=True)
    return parent, client, manager, account, metadata, original


@pytest.fixture
async def ancestry(fork_chain):
    parent, client, manager, account, metadata, original = fork_chain
    assert await manager.delete_session(parent.id)
    assert await manager.db.get_session_owner(parent.id) is None
    for child in ("middlefork01", "lastfork0001"):
        assert (account / "attachments" / child / f"{metadata['id']}__ancestry.txt").read_bytes() == original
    middle = await manager.unarchive_session("middlefork01", parent.user_id)
    return parent, middle, client, manager, account, metadata, original


async def test_new_fork_during_preservation_can_read_from_the_surviving_middle(fork_chain, monkeypatch):
    parent, client, manager, account, metadata, original = fork_chain
    middle = await manager.unarchive_session("middlefork01", parent.user_id)
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    copy = attachments.shutil.copy2

    def hold_copy(source, dest):
        if dest.parent.name == middle.id:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
        return copy(source, dest)

    monkeypatch.setattr(attachments.shutil, "copy2", hold_copy)
    deletion = asyncio.create_task(manager.delete_session(parent.id))
    try:
        await asyncio.wait_for(started.wait(), 3)
        response = await client.post(f"/api/sessions/{middle.id}/duplicate", json={})
        assert response.status_code == 201, response.text
        child = response.json()["id"]
    finally:
        release.set()
        assert await deletion
    assert not (account / "attachments" / child).exists()
    downloaded = await client.get(f"/api/sessions/{child}/attachments/{metadata['id']}")
    assert downloaded.status_code == 200 and downloaded.content == original


async def test_archived_fork_walks_are_ordered_and_ignore_unrelated_sessions(managed_files):
    _config, _account, _profile, root, _client, manager = managed_files
    db = manager.db
    for child, parent in (("right", root.id), ("left", root.id), ("leaf", "left"), ("first", "right")):
        await db.create_fork_session(
            fork_id=child, name=child, working_dir=root.working_dir, created_at=root.created_at,
            parent_id=parent, backend=root.backend, user_id=root.user_id, agent_id=root.agent_id,
            credential_id=None, resume_id=None, fork_after_seq=-1,
        )
        async with db.transaction() as tx:
            await tx.execute("UPDATE sessions SET fork_status='ready' WHERE id=?", (child,))
        await db.update_session_field(child, archived=True)
    await _retained_fork_link(db, root.id, "missing")
    await manager.create_session(root.agent_id)
    statements = []
    await db.conn.set_trace_callback(statements.append)
    try:
        assert await manager.fork_ancestor_ids("leaf") == ["left", root.id, "missing"]
        assert await manager.fork_descendant_ids(root.id) == ["right", "left", "first", "leaf"]
    finally:
        await db.conn.set_trace_callback(None)
    assert not any("working_dir" in query for query in statements)
    await _retained_fork_link(db, root.id, "leaf")
    assert await manager.fork_ancestor_ids("leaf") == ["left", root.id, "leaf"]
    assert await manager.fork_descendant_ids(root.id) == ["right", "left", "first", "leaf", root.id]


async def test_damaged_descendant_history_prevents_deletion_even_without_attachments(ancestry):
    _parent, middle, _client, manager, account, metadata, original = ancestry
    db = manager.db
    source = account / "attachments" / middle.id / f"{metadata['id']}__ancestry.txt"
    async with db.transaction() as tx:
        await tx.execute("UPDATE messages SET attachments=NULL, runtime_metadata='{' WHERE session_id='lastfork0001'")
    with pytest.raises(RuntimeRecordError):
        await manager.delete_session(middle.id)
    assert await db.get_session_owner(middle.id) == middle.user_id
    assert source.read_bytes() == original
    async with db.transaction() as tx:
        await tx.execute("UPDATE messages SET runtime_metadata=NULL WHERE session_id='lastfork0001'")
    assert await manager.delete_session(middle.id)


async def test_dangling_ancestor_and_same_name_cannot_replace_a_missing_source(ancestry):
    parent, middle, client, manager, account, metadata, original = ancestry
    files = account / "attachments"
    name = f"{metadata['id']}__ancestry.txt"
    for sid in (middle.id, "lastfork0001"):
        (files / sid / name).unlink()
    assert (files / parent.id / name).read_bytes() == original
    replacement = await client.post(f"/api/sessions/{middle.id}/attachments",
                                    files={"file": ("ancestry.txt", b"Later bytes", "text/plain")})
    assert replacement.status_code == 201 and replacement.json()["id"] != metadata["id"]
    url = f"/api/sessions/lastfork0001/attachments/{metadata['id']}"
    assert (await client.get(url)).status_code == 404
    with pytest.raises(ValueError, match="no retained source"):
        await manager.delete_session(middle.id)
    assert await manager.db.get_session_owner(middle.id) == middle.user_id
    (files / middle.id / name).write_bytes(original)
    assert await manager.delete_session(middle.id)
    assert (await client.get(url)).content == original


async def test_deleting_an_intermediate_fork_uses_the_descendants_own_copy(ancestry):
    parent, middle, client, manager, account, metadata, original = ancestry
    messages = await manager.db.load_messages("lastfork0001")
    assert await manager.delete_session(middle.id)
    assert await manager.db.get_session_owner(middle.id) is None
    assert await manager.db.load_messages("lastfork0001") == messages
    downloaded = await client.get(f"/api/sessions/lastfork0001/attachments/{metadata['id']}")
    assert downloaded.status_code == 200 and downloaded.content == original
    for session_id in (parent.id, middle.id, "lastfork0001"):
        assert (account / "attachments" / session_id / f"{metadata['id']}__ancestry.txt").read_bytes() == original


async def test_a_new_fork_reads_the_nearest_owned_copy_before_a_deleted_ancestor(ancestry):
    _parent, middle, client, _manager, account, metadata, original = ancestry
    duplicate = await client.post(f"/api/sessions/{middle.id}/duplicate", json={})
    assert duplicate.status_code == 201, duplicate.text
    child = duplicate.json()["id"]
    assert not (account / "attachments" / child).exists()
    downloaded = await client.get(f"/api/sessions/{child}/attachments/{metadata['id']}")
    assert downloaded.status_code == 200 and downloaded.content == original
    assert not (account / "attachments" / child).exists()


async def test_attachment_authorizes_only_the_prefix_through_the_nearest_copy(fork_chain):
    parent, client, manager, _account, metadata, original = fork_chain
    foreign = await UserManager(manager.db).create_user(username="other-root", password="other-root-password")
    agent = await manager.db.get_system_agent(foreign["id"])
    other = await manager.create_session(agent["id"], name="Unrelated root")
    await _retained_fork_link(manager.db, parent.id, other.id)
    url = f"/api/sessions/lastfork0001/attachments/{metadata['id']}"
    statements = []
    await manager.db.conn.set_trace_callback(statements.append)
    try:
        downloaded = await client.get(url)
    finally:
        await manager.db.conn.set_trace_callback(None)
    assert downloaded.status_code == 200 and downloaded.content == original
    # Account lookup at the endpoint remains independent of ancestor depth.
    assert not any("SELECT user_id FROM sessions WHERE id =" in sql and "middlefork01" in sql for sql in statements)


async def test_a_foreign_ancestor_never_authorizes_an_attachment_source(managed_files):
    _config, account, _profile, session, client, manager = managed_files
    users = UserManager(manager.db)
    foreign = await users.create_user(username="foreign-files", password="owned-foreign-password")
    agent = await manager.db.get_system_agent(foreign["id"])
    parent = await manager.create_session(agent["id"], name="Foreign parent")
    headers = {"Authorization": "Bearer " + await users.issue_token(foreign["id"])}
    uploaded = await client.post(f"/api/sessions/{parent.id}/attachments", headers=headers,
                                 files={"file": ("private.txt", b"Other account bytes", "text/plain")})
    assert uploaded.status_code == 201
    metadata = uploaded.json()
    # A retained contradictory relation is not new file-reading authority.
    await _retained_fork_link(manager.db, session.id, parent.id)
    forbidden = await client.get(f"/api/sessions/{session.id}/attachments/{metadata['id']}")
    assert forbidden.status_code == 404
    assert not (account / "attachments" / session.id).exists()
    source = paths_for(foreign["id"]).attachments / parent.id / f"{metadata['id']}__private.txt"
    assert source.read_bytes() == b"Other account bytes"
    await manager.db.append_message(session.id, 0, "user", "text", "Invalid link", attachments=[metadata])
    with pytest.raises(ValueError, match="different owner"):
        await manager.delete_session(parent.id)
    assert await manager.db.get_session_owner(parent.id) == foreign["id"]
    assert not (account / "attachments" / session.id).exists()
