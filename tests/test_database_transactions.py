"""Public database operations share complete, isolated short transactions."""

import asyncio
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from server.application_resources import BuildDirectory, BuildRefused
from server.database import Database
from server.db.base import (
    ConfigurationGuard,
    DatabaseAdmissionExpired,
    DatabaseBusy,
    DatabaseLockAdmission,
    DatabaseLockAdmissionClosed,
)
from server.db.transaction import CommitReceipt
from server.service_health import ServiceHealth


@pytest.fixture
async def storage(tmp_path):
    def unexpected_exit(code):
        pytest.fail(f"Unexpected storage exit {code}: {database.health.cause!r}")

    database = Database(str(tmp_path / "transactions.db"), health=ServiceHealth(exit_process=unexpected_exit))
    await database.initialize()
    try:
        yield database
    finally:
        if database.health.cause is None:
            await database.close()
        else:
            await database.conn.close()


@pytest.mark.parametrize("budgets,queue", [
    ({"timeout": .15}, False),
    ({"timeout": .35}, True),
    ({"lock_timeout": .35}, True),
    ({"lock_admission": DatabaseLockAdmission(wait_budget=.35)}, True),
    ({}, False),
], ids=["short", "queued", "independent", "shared", "default"])
async def test_external_writer_refuses_transaction_without_poisoning_storage(storage, tmp_path, budgets, queue):
    program = """
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as connection:
    connection.execute("BEGIN IMMEDIATE")
    print("locked", flush=True)
    sys.stdin.read()
"""
    peer = await asyncio.create_subprocess_exec(
        sys.executable, "-c", program, str(tmp_path / "transactions.db"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )

    async def attempt():
        with pytest.raises(DatabaseBusy) as refused:
            async with storage.transaction(**budgets):
                pytest.fail("SQLite did not grant the writer")
        assert refused.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_BUSY

    try:
        assert await asyncio.wait_for(peer.stdout.readline(), 5) == b"locked\n"
        if queue:
            async with storage.transaction(write=False):
                pending = asyncio.create_task(attempt())
                await asyncio.sleep(.2)
                assert not pending.done()
            await asyncio.wait_for(pending, .28)
        else:
            await attempt()
    finally:
        peer.stdin.close()
        assert await asyncio.wait_for(peer.wait(), 5) == 0
    await storage.create_invite(code="after", created_by=None, created_at="2026-10-20")
    assert (await storage.get_invite("after"))["code"] == "after"


@pytest.mark.parametrize("expiry", ["backoff", "preparation"])
async def test_retry_deadline_preserves_last_sqlite_refusal(storage, tmp_path, monkeypatch, expiry):
    execute, prepare = storage.conn.execute, storage.conn.execute_fetchall
    sleep = asyncio.sleep
    refusals = []

    async def observe_begin(sql, parameters=()):
        try:
            return await execute(sql, parameters)
        except sqlite3.OperationalError as error:
            assert sql == "BEGIN IMMEDIATE" and error.sqlite_errorcode == sqlite3.SQLITE_BUSY
            refusals.append(error)
            raise

    async def delay_retry(seconds):
        await sleep(.25 if len(refusals) == 2 else seconds)

    async def delay_preparation(sql, parameters=()):
        result = await prepare(sql, parameters)
        if sql == "PRAGMA busy_timeout=0" and len(refusals) == 2:
            await sleep(.25)
        return result

    with closing(sqlite3.connect(tmp_path / "transactions.db")) as peer, monkeypatch.context() as patch:
        peer.execute("BEGIN IMMEDIATE")
        patch.setattr(storage.conn, "execute", observe_begin)
        if expiry == "backoff":
            patch.setattr(asyncio, "sleep", delay_retry)
        else:
            patch.setattr(storage.conn, "execute_fetchall", delay_preparation)
        with pytest.raises(DatabaseBusy) as refused:
            async with storage.transaction(lock_timeout=.2):
                pytest.fail("A competing writer retained ownership")
        assert len(refusals) == 2
        assert refused.value.__cause__ is refusals[-1]
    await storage.create_invite(code="retry", created_by=None, created_at="2026-10-20")


async def test_short_uncontended_transaction_still_acquires_storage(storage):
    with pytest.raises(DatabaseBusy):
        async with storage.transaction(timeout=.0001):
            pytest.fail("Not enough time to confirm the driver outcome")
    async with storage.transaction(timeout=.02) as tx:
        assert await tx.fetch_one("SELECT 1") == (1,)


@pytest.mark.parametrize("contended", [False, True])
async def test_slow_directory_refusal_is_not_a_lost_driver(storage, tmp_path, contended):
    directory = BuildDirectory(str(tmp_path / "missing"), tmp_path.stat())
    statements = []
    await storage.conn.set_trace_callback(statements.append)
    checks = 0

    def check_directory():
        nonlocal checks
        checks += 1
        if not contended or checks == 2:
            time.sleep(.15)
            directory.require_current(str(tmp_path))

    with closing(sqlite3.connect(tmp_path / "transactions.db")) as peer:
        if contended:
            peer.execute("BEGIN IMMEDIATE")
        with pytest.raises(BuildRefused):
            async with storage.transaction(timeout=.1, before_begin=check_directory):
                pytest.fail("Refused build started")
    assert statements.count("BEGIN IMMEDIATE") == int(contended)
    assert await storage.conn.execute_fetchall("PRAGMA busy_timeout") == [(5000,)]
    await storage.create_invite(code="healthy", created_by=None, created_at="2026-10-20")


async def test_seal_before_begin_prevents_dispatch(storage):
    admission = DatabaseLockAdmission()
    statements = []
    await storage.conn.set_trace_callback(statements.append)
    with pytest.raises(DatabaseLockAdmissionClosed):
        async with storage.transaction(lock_admission=admission, before_begin=admission.close):
            pytest.fail("Observer ran after seal")
    assert "BEGIN IMMEDIATE" not in statements


async def test_slow_guard_cannot_extend_admission_to_start_sql(storage):
    statements = []
    await storage.conn.set_trace_callback(statements.append)
    with pytest.raises(DatabaseBusy):
        async with storage.transaction(timeout=.1, before_begin=lambda: time.sleep(.15)):
            pytest.fail("Directory check consumed the entire admission budget")
    assert "BEGIN IMMEDIATE" not in statements
    assert await storage.conn.execute_fetchall("PRAGMA busy_timeout") == [(5000,)]
    await storage.create_invite(code="restored", created_by=None, created_at="2026-10-20")


@pytest.mark.parametrize("stop", ["cancel", "seal", "last-busy", "backoff", "release"])
async def test_busy_acknowledgment_rechecks_observer_before_retry(storage, tmp_path, monkeypatch, stop):
    admission = DatabaseLockAdmission()
    refused, resume = asyncio.Event(), asyncio.Event()
    execute = storage.conn.execute
    attempts = []

    async def hold_refusal(sql, parameters=()):
        if sql == "BEGIN IMMEDIATE":
            attempts.append(sql)
        try:
            return await execute(sql, parameters)
        except sqlite3.OperationalError as error:
            assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
            refused.set()
            await resume.wait()
            if stop == "backoff":
                asyncio.get_running_loop().call_soon(admission.close)
            raise

    async def writer():
        async with storage.transaction(lock_admission=admission) as tx:
            assert stop == "release"
            await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('retry','2026-10-20',1)")

    if stop == "last-busy":
        await storage.conn.execute_fetchall("PRAGMA busy_timeout=0")
    monkeypatch.setattr(storage.conn, "execute", hold_refusal)
    with closing(sqlite3.connect(tmp_path / "transactions.db")) as peer:
        peer.execute("BEGIN IMMEDIATE")
        task = asyncio.create_task(writer())
        await asyncio.wait_for(refused.wait(), 1)
        peer.rollback()
        if stop == "cancel":
            task.cancel()
        if stop in {"seal", "last-busy"}:
            admission.close()
        resume.set()
        if stop == "release":
            await task
        else:
            with pytest.raises(asyncio.CancelledError if stop == "cancel" else DatabaseLockAdmissionClosed):
                await task
    assert len(attempts) == (2 if stop == "release" else 1)
    assert (await storage.get_invite("retry") is not None) is (stop == "release")
    assert await storage.conn.execute_fetchall("PRAGMA busy_timeout") == [(0 if stop == "last-busy" else 5000,)]


async def test_serial_reader_keeps_snapshot_across_an_external_commit(storage, tmp_path):
    async with storage.transaction(write=False) as tx:
        assert await tx.fetch_one("SELECT code FROM invites") is None
        queued = asyncio.create_task(storage.get_invite("new"))
        await asyncio.sleep(0)
        with closing(sqlite3.connect(tmp_path / "transactions.db")) as peer:
            peer.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('new','2026-10-20',1)")
            peer.commit()
        assert await tx.fetch_one("SELECT code FROM invites") is None
        assert not queued.done()
    assert (await queued)["code"] == "new"


@pytest.mark.parametrize("shared", [False, True], ids=["independent", "shared"])
async def test_external_lock_wait_preserves_full_sql_deadline(storage, tmp_path, shared):
    options = ({"lock_admission": DatabaseLockAdmission(wait_budget=.5)}
               if shared else {"lock_timeout": .5})
    with closing(sqlite3.connect(tmp_path / "transactions.db")) as peer:
        peer.execute("BEGIN IMMEDIATE")
        release = asyncio.get_running_loop().call_later(.25, peer.rollback)
        try:
            async with storage.transaction(timeout=.15, **options) as tx:
                await asyncio.sleep(.09)
                await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('late','2026-10-20',1)")
        finally:
            release.cancel()
    assert (await storage.get_invite("late"))["code"] == "late"


async def test_success_near_admission_cutoff_preserves_sql_and_commit_time(storage, monkeypatch):
    execute = storage.conn.execute

    async def delayed(sql, parameters=()):
        cursor = await execute(sql, parameters)
        if sql == "BEGIN IMMEDIATE" or sql.startswith("INSERT INTO invites"):
            await asyncio.sleep(.14)
        return cursor

    monkeypatch.setattr(storage.conn, "execute", delayed)
    async with storage.transaction(timeout=.22, lock_timeout=.21) as tx:
        await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('full','2026-10-20',1)")
    assert (await storage.get_invite("full"))["code"] == "full"


@pytest.mark.parametrize("stop", ["cancel", "seal", "expire", "configuration"])
async def test_late_begin_acknowledgment_retires_ownership_before_reuse(storage, monkeypatch, stop):
    admission = DatabaseLockAdmission()
    entered, release = asyncio.Event(), asyncio.Event()
    execute = storage.conn.execute

    async def delayed(sql, parameters=()):
        cursor = await execute(sql, parameters)
        if sql == "BEGIN IMMEDIATE":
            entered.set()
            await release.wait()
        return cursor

    async def writer():
        if stop == "configuration":
            async def authorize(tx):
                pytest.fail("Expired configuration checked business authorization")
            guard = ConfigurationGuard(lambda: None, authorize, asyncio.get_running_loop().time() + .1)
            boundary = storage.configuration_write(guard)
        else:
            boundary = storage.transaction(lock_admission=admission, lock_timeout=.1)
        async with boundary:
            pytest.fail("Cancelled or expired observer started domain SQL")

    monkeypatch.setattr(storage.conn, "execute", delayed)
    owner = asyncio.create_task(writer())
    await asyncio.wait_for(entered.wait(), 1)
    if stop == "cancel":
        owner.cancel()
        expected = asyncio.CancelledError
    elif stop == "seal":
        admission.close()
        expected = DatabaseLockAdmissionClosed
    else:
        await asyncio.sleep(.12)
        expected = DatabaseAdmissionExpired
    reader = asyncio.create_task(storage.get_invite("after"))
    await asyncio.sleep(0)
    assert not reader.done()
    release.set()
    with pytest.raises(expected) as result:
        await owner
    assert not isinstance(result.value, DatabaseBusy)
    assert await reader is None
    assert not storage.conn.in_transaction


async def test_external_file_error_propagates_only_after_rollback(storage, tmp_path):
    with pytest.raises(FileNotFoundError):
        async with storage.transaction() as tx:
            await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('file','2026-10-20',1)")
            (tmp_path / "missing-input").read_bytes()
    assert await storage.get_invite("file") is None
    await storage.create_invite(code="file", created_by=None, created_at="2026-10-20")


@pytest.mark.parametrize("stage", [
    "driver", "begin", "begin-hung", "restore-hung", "rollback", "rollback-ack", "rollback-skipped", "transaction-lost",
])
def test_untrusted_driver_or_rollback_stops_service(tmp_path, stage):
    program = """
import asyncio, sqlite3, sys
from server.database import Database

async def main():
    db = Database(sys.argv[1])
    await db.initialize()
    stage = sys.argv[2]
    execute, rollback = db.conn.execute, db.conn.rollback
    async def failed_execute(sql, parameters=()):
        await execute(sql, parameters)
        if stage == "begin-hung":
            await asyncio.Event().wait()
        if stage == "begin":
            failure = sqlite3.OperationalError("busy with an active transaction")
            failure.sqlite_errorcode = sqlite3.SQLITE_BUSY
            print(sql, db.conn.in_transaction, failure.sqlite_errorcode, flush=True)
            raise failure
        raise OSError("driver acknowledgment lost")
    async def failed_rollback():
        if stage == "rollback-skipped":
            return
        if stage == "rollback-ack":
            await rollback()
        raise OSError("rollback unconfirmed")
    if stage.startswith("begin"):
        db.conn.execute = failed_execute
    if stage == "restore-hung":
        execute_all = db.conn.execute_fetchall
        async def lose_restoration(sql, parameters=()):
            result = await execute_all(sql, parameters)
            if sql == "PRAGMA busy_timeout=5000":
                print("restoration queued", flush=True)
                await asyncio.Event().wait()
            return result
        db.conn.execute_fetchall = lose_restoration
        def refuse():
            raise FileNotFoundError("guard refused")
        async with db.transaction(timeout=.2, before_begin=refuse):
            raise AssertionError("guard did not refuse")
    try:
        async with db.transaction(timeout=.4, lock_timeout=.1) as tx:
            if stage == "driver":
                db.conn.execute = failed_execute
            elif stage.startswith("rollback"):
                db.conn.rollback = failed_rollback
            await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('file','2026-10-20',1)")
            if stage == "transaction-lost":
                await db.conn.commit()
            raise FileNotFoundError("external input")
    except OSError:
        pass
    await db.close()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path / "untrusted.db"), stage],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    if stage == "begin":
        assert result.stdout.strip() == f"BEGIN IMMEDIATE True {sqlite3.SQLITE_BUSY}"
    if stage == "restore-hung":
        assert result.stdout.strip() == "restoration queued"


@pytest.mark.parametrize("refused", [False, True])
async def test_guarded_write_receipt_matches_committed_row(tmp_path, refused):
    database = Database(str(tmp_path / "guard.db"))
    receipt = CommitReceipt()

    def guard():
        assert not receipt.confirmed
        if refused:
            raise ValueError("admission closed")

    await database.initialize()
    try:
        try:
            async with database.transaction(write=True, before_commit=guard) as tx:
                await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('guarded','2026-10-20',1)")
                tx.receipt = receipt
        except ValueError as error:
            assert refused and str(error) == "admission closed"
        assert receipt.confirmed is (not refused)
        assert (await database.get_invite("guarded") is not None) is receipt.confirmed
    finally:
        await database.close()


async def test_every_acknowledged_message_and_token_touch_releases_the_writer(tmp_path):
    path = tmp_path / "acknowledged.db"
    database = Database(str(path))
    await database.initialize()
    try:
        await database.save_session("s", "transcript", str(tmp_path), "2026-10-20")
        for seq in range(3):
            await database.append_message("s", seq, "user", "text", f"message {seq}")
            await database.touch_token("missing-token", at="2026-10-20")
            with sqlite3.connect(path, timeout=.02, isolation_level=None) as reader:
                assert reader.execute("SELECT count(*) FROM messages").fetchone()[0] == seq + 1
                reader.execute("BEGIN IMMEDIATE")
                reader.rollback()
    finally:
        await database.close()


async def test_close_lock_timeout_keeps_the_transaction_owner_and_connection(tmp_path):
    database = Database(str(tmp_path / "close-wait.db"))
    await database.initialize()
    try:
        async with database.transaction() as tx:
            await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('owner','2026-10-20',1)")
            closer = asyncio.create_task(database.close(timeout=.01))
            with pytest.raises(TimeoutError):
                await closer
        assert (await database.get_invite("owner"))["code"] == "owner"
    finally:
        await database.close()


async def test_observer_seal_wins_when_the_transaction_lock_has_just_become_free(tmp_path):
    database = Database(str(tmp_path / "observer-seal.db"))
    await database.initialize()
    admission = DatabaseLockAdmission()
    waiting = asyncio.Event()

    async def observe():
        waiting.set()
        async with database.transaction(write=False, lock_admission=admission):
            pytest.fail("The observer started SQL after sealing")

    try:
        async with database.transaction():
            observer = asyncio.create_task(observe())
            await waiting.wait()
        # Release has woken the waiter, but sealing happens in this task
        # before the waiter gets its turn to take the lock.
        admission.close()
        with pytest.raises(DatabaseLockAdmissionClosed):
            await observer
        async with database.transaction(write=False) as tx:
            assert (await tx.fetch_one("SELECT 1"))[0] == 1
    finally:
        await database.close()


@pytest.mark.parametrize("driver_error", [False, True], ids=["slow-read", "unconfirmed-read"])
@pytest.mark.parametrize("shared_budget", [False, True], ids=["one-read", "shutdown-lock-budget"])
def test_terminal_read_short_lock_wait_preserves_the_storage_deadline(tmp_path, driver_error, shared_budget):
    program = """
import asyncio
import sqlite3
import sys
from server.database import Database
from server.db.base import DatabaseLockAdmission

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    try:
        await database.save_session("s", "transcript", ".", "2026-10-20")
        outcome = {"kind": "outcome", "request_id": "root", "status": "success"}
        await database.record_terminal(session_id="s", seq=0, role="system", type="result",
                                       content=outcome, request_id="root", created_at="2026-10-20")
        execute = database.conn.execute
        reads = 0

        async def slow_read(sql, parameters=()):
            nonlocal reads
            cursor = await execute(sql, parameters)
            if parameters == ("s", "root"):
                reads += 1
                await asyncio.sleep(.12)
                if sys.argv[2] == "error":
                    error = sqlite3.OperationalError("lost SQL acknowledgment")
                    error.sqlite_errorcode = sqlite3.SQLITE_IOERR
                    raise error
            return cursor

        database.conn.execute = slow_read
        entered = asyncio.Event()

        async def briefly_hold_lock():
            async with database.transaction(write=False):
                entered.set()
                await asyncio.sleep(.01)

        holder = asyncio.create_task(briefly_hold_lock())
        await entered.wait()
        if sys.argv[3] == "shared":
            async with database.transaction(write=False, lock_admission=DatabaseLockAdmission(wait_budget=.04)) as tx:
                row = await tx.fetch_one("SELECT content FROM messages WHERE session_id=? AND terminal_request_id=? "
                                         "AND type='result'", ("s", "root"))
                assert '"success"' in row[0]
        else:
            assert await database.get_committed_terminal("s", "root", lock_timeout=.04) == outcome
        await holder
        assert reads == 1
        database.health.require_healthy()
    finally:
        await database.close()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path / "terminal.db"), "error" if driver_error else "slow",
         "shared" if shared_budget else "single"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == (70 if driver_error else 0), result.stderr


@pytest.mark.parametrize("stage", ["before", "after", "hung"])
def test_unconfirmed_database_close_exits_without_retrying_the_connection(tmp_path, stage):
    program = """
import asyncio
import sys
from pathlib import Path
from server.database import Database

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    await database.create_invite(code="durable", created_by=None, created_at="2026-10-20")
    close = database.conn.close
    async def unconfirmed_close():
        if sys.argv[2] == "after":
            await close()
        if sys.argv[2] == "hung":
            await asyncio.Event().wait()
        raise OSError("close acknowledgment unavailable")
    database.conn.close = unconfirmed_close
    await database.close(**({"timeout": .05} if sys.argv[2] == "hung" else {}))
    Path(sys.argv[3]).touch()

asyncio.run(main())
"""
    path, success = tmp_path / "close.db", tmp_path / "closed-successfully"
    result = subprocess.run(
        [sys.executable, "-c", program, str(path), stage, str(success)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    assert not success.exists()
    with sqlite3.connect(path) as reader:
        assert reader.execute("SELECT code FROM invites").fetchall() == [("durable",)]


async def test_concurrent_reads_and_writes_cannot_observe_or_commit_an_aborted_operation(tmp_path):
    database = Database(str(tmp_path / "transactions.db"))
    await database.initialize()
    reader = writer = None
    try:
        with pytest.raises(ValueError, match="abort this operation"):
            async with database.transaction() as tx:
                await tx.execute(
                    "INSERT INTO invites(code,created_at,max_uses) VALUES(?,?,?)",
                    ("aborted", "2026-10-20", 1),
                )
                reader = asyncio.create_task(database.get_invite("aborted"))
                writer = asyncio.create_task(database.create_invite(
                    code="survives", created_by=None, created_at="2026-10-20",
                ))
                await asyncio.sleep(0)
                assert not reader.done(), "a public read observed another operation's intermediate state"
                assert not writer.done(), "another writer could commit the incomplete operation"
                raise ValueError("abort this operation")
        assert await reader is None
        assert (await writer)["code"] == "survives"
        assert await database.get_invite("aborted") is None
    finally:
        if reader is not None and writer is not None:
            await asyncio.gather(reader, writer, return_exceptions=True)
        await database.close()


async def test_cancelling_a_lock_waiter_does_not_cancel_the_transaction_owner(tmp_path):
    database = Database(str(tmp_path / "lock-wait.db"))
    await database.initialize()
    try:
        async with database.transaction() as tx:
            await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('owner','2026-10-20',1)")
            reader = asyncio.create_task(database.get_invite("owner"))
            await asyncio.sleep(0)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
        assert (await database.get_invite("owner"))["code"] == "owner"
    finally:
        await database.close()


@pytest.mark.parametrize("operation", ["statements", "pins", "bindings"])
@pytest.mark.parametrize("phase", ["worker", "commit"])
async def test_cancellation_in_sqlite_worker_waits_for_the_complete_batch(storage, tmp_path, monkeypatch, operation, phase):
    from threading import Event

    db = storage
    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()

    def pause():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        return 1

    await db.conn.create_function("pause_batch", 0, pause if phase == "worker" else lambda: 1)
    await db.create_user(user_id="u", username="owner", password_hash="unused", created_at="now")
    for key in ("a", "b"):
        await db.save_agent(agent_id=key, name=key, user_id="u", created_at="now", updated_at="now")
        await db.save_connector_installation(installation_id=key, kind="test", label=key, auth_type="oauth",
                                             secret_encrypted="unused", created_at="now", user_id="u")
    async with db.transaction() as tx:
        await tx.execute("CREATE TEMP TRIGGER hold_pin AFTER UPDATE OF pin_order ON agents "
                         "WHEN NEW.id='b' BEGIN SELECT pause_batch(); END")
        await tx.execute("CREATE TEMP TRIGGER hold_binding AFTER INSERT ON agent_connectors "
                         "WHEN NEW.installation_id='a' BEGIN SELECT pause_batch(); END")

    async def write():
        if operation == "statements":
            async with db.transaction() as tx:
                await tx.execute_statements([
                    "UPDATE agents SET name='first' WHERE id='a'", "SELECT pause_batch()",
                    "UPDATE agents SET name='last' WHERE id='b'",
                ])
        elif operation == "pins":
            await db.reorder_agent_pins(["b", "a"], user_id="u")
        else:
            await db.replace_agent_connectors("a", ["a", "b"], "u")

    if phase == "commit":
        commit = db.conn.commit

        async def delay_confirmation():
            await commit()
            entered.set()
            await asyncio.to_thread(release.wait, 3)

        monkeypatch.setattr(db.conn, "commit", delay_confirmation)
    pending = asyncio.create_task(write())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    with closing(sqlite3.connect(tmp_path / "transactions.db")) as reader:
        if operation == "statements":
            assert reader.execute("SELECT name FROM agents WHERE id IN ('a','b') ORDER BY id").fetchall() == [
                ("first",), ("last",),
            ]
        elif operation == "pins":
            assert reader.execute("SELECT pin_order FROM agents WHERE id IN ('a','b') ORDER BY id").fetchall() == [(2,), (1,)]
        else:
            assert reader.execute("SELECT installation_id FROM agent_connectors ORDER BY installation_id").fetchall() == [
                ("a",), ("b",),
            ]
    await db.update_agent("a", name="subsequent")
    assert (await db.get_agent("a"))["name"] == "subsequent"


@pytest.mark.parametrize("stage", ["sql", "cursor", "commit"])
@pytest.mark.parametrize("cancellations", [1, 2])
def test_cancellation_during_a_short_operation_waits_for_its_known_outcome(tmp_path, stage, cancellations):
    program = """
import asyncio
import sys
from server.database import Database

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    entered = asyncio.Event()
    if sys.argv[2] == "commit":
        commit = database.conn.commit
        async def completing_commit():
            entered.set()
            await asyncio.sleep(.02)
            await commit()
        database.conn.commit = completing_commit
    else:
        execute = database.conn.execute
        async def completing_execute(sql, parameters=()):
            cursor = await execute(sql, parameters)
            if sql.startswith("INSERT INTO invites"):
                if sys.argv[2] == "sql":
                    entered.set()
                    await asyncio.sleep(.02)
                else:
                    fetchall = cursor.fetchall
                    async def completing_cursor():
                        entered.set()
                        await asyncio.sleep(.02)
                        return await fetchall()
                    cursor.fetchall = completing_cursor
            return cursor
        database.conn.execute = completing_execute
    owner = asyncio.create_task(database.create_invite(code="completed",created_by=None,created_at="2026-10-20"))
    await entered.wait()
    for _ in range(int(sys.argv[3])):
        owner.cancel("normal service shutdown")
        await asyncio.sleep(.005)
    try:
        await owner
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the waiter must still observe cancellation")
    assert (await database.get_invite("completed"))["code"] == "completed"
    await database.close()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path / "cancelled-operation.db"), stage, str(cancellations)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("committed", [False, True])
async def test_failed_commit_exits_without_publishing_success_and_restart_reads_the_actual_fact(tmp_path, committed):
    path = tmp_path / "commit.db"
    program = """
import asyncio
import sys
from pathlib import Path
from server.database import Database
from server.users import UserManager

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    await UserManager(database).create_user(username="transaction-owner", password="transaction-password")
    commit = database.conn.commit
    async def failed_commit():
        if sys.argv[2] == "True":
            await commit()
        raise OSError("commit outcome cannot be acknowledged")
    database.conn.commit = failed_commit
    async with database.transaction() as tx:
        row = await tx.fetch_one("INSERT INTO invites(code,created_at,max_uses) VALUES('once','2026-10-20',1) RETURNING code")
        assert row[0] == "once"
    Path(sys.argv[3]).touch()

asyncio.run(main())
"""
    marker = tmp_path / "success-was-published"
    result = subprocess.run(
        [sys.executable, "-c", program, str(path), str(committed), str(marker)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    assert not marker.exists()
    database = Database(str(path))
    await database.initialize()
    try:
        assert (await database.get_invite("once") is not None) is committed
    finally:
        await database.close()


@pytest.mark.parametrize("operation", ["commit", "rollback"])
@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize("cancellations", [0, 2])
async def test_hung_commit_or_rollback_still_exits_within_the_original_deadline(tmp_path, operation, applied, cancellations):
    path = tmp_path / "hung-transaction.db"
    marker = tmp_path / "success"
    program = """
import asyncio,sys,threading,time
from pathlib import Path
from server.database import Database
from server.users import UserManager
async def main():
    database=Database(sys.argv[1])
    await database.initialize()
    await UserManager(database).create_user(username="transaction-owner", password="transaction-password")
    operation=sys.argv[2]
    driver=getattr(database.conn._conn,operation)
    entered=threading.Event()
    def hung_driver():
        if sys.argv[3]=='True': driver()
        entered.set()
        time.sleep(60)
        if sys.argv[3]!='True': driver()
    async def unconfirmed():
        await database.conn._execute(hung_driver)
    setattr(database.conn,operation,unconfirmed)
    async def work():
        async with database.transaction(timeout=.15) as tx:
            await tx.execute("INSERT INTO invites(code,created_at,max_uses) VALUES('uncertain','2026-10-20',1)")
            if operation=='rollback': raise ValueError('ordinary conflict')
        Path(sys.argv[5]).touch()
    owner=asyncio.create_task(work())
    while not entered.is_set(): await asyncio.sleep(.005)
    for _ in range(int(sys.argv[4])):
        owner.cancel()
        await asyncio.sleep(.02)
    await owner
asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(path), operation, str(applied), str(cancellations), str(marker)],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    assert not marker.exists()
    database = Database(str(path))
    await database.initialize()
    try:
        assert (await database.get_invite("uncertain") is not None) is (operation == "commit" and applied)
    finally:
        await database.close()


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_sql_already_running_cannot_leave_a_live_connection_after_waiter_stops(tmp_path, stop):
    program = """
import asyncio
import sys
import time
from server.database import Database

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    await database.conn.create_function("blocked_storage", 0, lambda: time.sleep(60))
    if sys.argv[2] == "cancel":
        asyncio.get_running_loop().call_later(.05, asyncio.current_task().cancel)
    try:
        async with database.transaction(timeout=.1) as tx:
            await tx.fetch_one("SELECT blocked_storage()")
    finally:
        # Ordinary close would hang behind the worker's outstanding SQL.
        await database.close()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path / "blocked.db"), stop],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
