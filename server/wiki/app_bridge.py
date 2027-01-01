"""Observe existing Sapphire mutations under the same cross-process lock."""

import asyncio
import fcntl
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from starlette.datastructures import QueryParams

from ..aio import complete_cleanup
from ..app_proxy import own_response
from ..http_body import read_body
from . import app_trash, protocols, storage
from .history import WikiHistory, atomic, history_text
from .registry import registry
from .storage import file_effect
from .store import WikiError, read_document_bytes, require_document_bytes

_pending: dict[asyncio.Task, str | None] = {}
_preparations: dict[asyncio.Task, str | None] = {}
_active: set = set()
_stopping = False
_ALL = object()
_blocked_owners: set[str | None] = set()
logger = logging.getLogger(__name__)
MAX_RECEIPT_BYTES = 4 * 1024 * 1024


def active_blockers() -> tuple[str, ...]:
    if _pending or _preparations or _active:
        return ("preparation, file effect or unconfirmed journal cleanup",)
    return ()


def drain_blockers() -> tuple[str, ...]:
    if busy := active_blockers():
        return busy
    if any(protocols.external_pending(state) for _owner, state in registry.states(include_blocked=True)):
        return ("unconfirmed external-change journal",)
    return ()


def begin_shutdown() -> None:
    global _stopping
    _stopping = True


async def shutdown(*, timeout: float = 5.0, user_id=_ALL) -> None:
    """Join mutation owners while retaining any unconfirmed cleanup."""
    # The application supervisor has stopped its processes before this call.
    global _stopping
    if user_id is _ALL:
        _stopping = True
    else:
        _blocked_owners.add(user_id)
    tasks = tuple(task for task, owner in (_pending | _preparations).items()
                  if user_id is _ALL or owner == user_id)
    for task in tasks:
        if not task.done() and not task.cancelling():
            task.cancel("shutdown")
    done, pending = await asyncio.wait(tasks, timeout=max(0.0, timeout)) if tasks else (set(), set())
    if pending:
        names = ", ".join(sorted(task.get_name() for task in pending))
        raise RuntimeError(f"Wiki application writer teardown remains unconfirmed: {names}")
    failures = [
        error for task in done
        if not task.cancelled() and (error := task.exception()) is not None
    ]
    if failures:
        raise RuntimeError("Wiki application writer teardown remains unconfirmed") from failures[0]
    for task in tasks:
        _pending.pop(task, None)
    active = [mutation for mutation in _active if user_id is _ALL or mutation.user_id == user_id]
    if active:
        results = await asyncio.gather(*(mutation.finish() for mutation in active), return_exceptions=True)
        if any(isinstance(result, BaseException) for result in results):
            raise RuntimeError("Wiki application journal teardown remains unconfirmed")


def reopen(user_id=_ALL) -> None:
    global _stopping
    if user_id is not _ALL:
        if (any(mutation.user_id == user_id for mutation in _active)
                or user_id in _pending.values()
                or user_id in _preparations.values()):
            raise RuntimeError("Wiki application writers have not retired")
        _blocked_owners.discard(user_id)
        return
    if _active or _preparations or _pending:
        raise RuntimeError("Wiki application writers have not retired")
    _stopping = False
    _blocked_owners.clear()


class AppMutation:
    def __init__(self, history, handle, before, journal, actor, reason, body=None, borrow=None, lease=None, user_id=None):
        self.history, self.handle, self.before = history, handle, before
        self.journal, self.actor, self.reason = journal, actor, reason
        self.body = body or {}
        self.borrow, self.lease = borrow, lease
        self.user_id = user_id
        self.use = None
        self._finish_lock = asyncio.Lock()
        _active.add(self)

    async def forward(self, use: Any, request: Any) -> Any:
        """Own dispatch, receipt interpretation and the original client transfer."""
        self.use = use
        use.protected = True
        self._settled = False
        client: httpx.AsyncClient | None = None

        async def close_client() -> None:
            if client is not None:
                await client.aclose()

        # LIFO cleanup retires the effect before closing the client, even if
        # construction fails with the original lock and journal already owned.
        use.add_cleanup(close_client)
        use.add_cleanup(self._retire_effect)
        try:
            client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=300.0))
            await self._publish_phase("sending")
            response = await use.send(client, request)
            close_response = own_response(use, response)
            # Sapphire rejects input and revision conflicts before writing.
            # Persist that decision before awaiting the body. A server error
            # leaves the effect unknown, just like a missing response.
            if response.is_client_error:
                await self._publish_phase("rejected")
            elif response.is_success and (self.reason != "delete" or response.status_code != 200):
                await self.confirm_dispatch()
            content = await read_body(response, MAX_RECEIPT_BYTES)
            await use.release_cleanup(close_response)
            # Validators describe the original compressed representation.
            headers = httpx.Headers(response.headers)
            headers.pop("content-length", None)
            if headers.pop("content-encoding", None):
                for header in ("etag", "content-md5", "digest", "content-digest", "repr-digest"):
                    headers.pop(header, None)
            response = httpx.Response(response.status_code, headers=headers, content=content)
            receipt = None
            if response.status_code == 202 or self.reason == "delete" and response.is_success:
                try:
                    receipt = response.json()
                except ValueError as error:
                    raise WikiError("Application returned an invalid mutation receipt", 502) from error
                if not isinstance(receipt, dict):
                    raise WikiError("Application returned an invalid mutation receipt", 502)
            if self.reason == "save" and response.status_code == 409:
                await self.conflict(self.body)
            if self.reason == "delete" and response.status_code == 200:
                await self.receipt(receipt)
            if response.status_code == 202:
                job_id = receipt.get("id") if isinstance(receipt, dict) else None
                if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
                    raise WikiError("Application returned no valid async job receipt", 502)
                self.follow_job(client, str(request.url.copy_with(path="/", query=None)).rstrip("/"), job_id, use)
            else:
                self._settled = True
                await use.finish()
            return response
        except BaseException:
            await use.finish()
            raise

    async def confirm_dispatch(self):
        """Transfer an accepted operation to its durable recovery path."""
        await self._publish_phase("dispatched")

    async def _publish_phase(self, phase):
        """A send intent alone cannot prove dispatch after process loss."""
        async with self._finish_lock:
            if self.handle.closed:
                raise WikiError("Application mutation retired before dispatch", 409)
            if self.before is not None:
                def publish():
                    with self.history.under_existing_lock(self.handle, self.lease):
                        self._update_intent(phase=phase)

                await registry.run_locked(publish)

    def _update_intent(self, **fields):
        self._require_journal()
        updated = self.before | fields
        with file_effect(self.history.store.health):
            atomic(self.journal, json.dumps(updated).encode())
        self.before = updated

    async def _retire_effect(self):
        if self.use.dispatched and not self._settled:
            await self.abort(self.use)
        else:
            await self.finish()

    async def finish(self):
        async with self._finish_lock:
            await complete_cleanup(self._finish_owned())

    async def _finish_owned(self):
        if self.handle.closed:
            return

        def retire():
            try:
                self._finish()
            finally:
                try:
                    self.handle.close()
                finally:
                    if self.borrow is not None:
                        self.borrow.__exit__(None, None, None)

        try:
            await registry.run_locked(retire)
        finally:
            if self.handle.closed:
                _active.discard(self)

    async def abort(self, use):
        await use.abort()
        await self.finish()

    async def conflict(self, body):
        async with self._finish_lock:
            if self.handle.closed:
                return
            await self._conflict_owned(body)

    async def _conflict_owned(self, body):
        relative = body.get("path")
        content = body.get("content")
        if isinstance(relative, str) and isinstance(content, str):
            require_document_bytes(content.encode(), relative)

            def record_conflict():
                path = self.history.store.path(relative)
                with self.history.under_existing_lock(self.handle, self.lease):
                    if self.before is not None:
                        self._require_journal()
                        if self.before.get("phase") == "rejected" and relative not in self.before["before"]:
                            # The draft needs history ownership, but has no
                            # live document. Never borrow a later occupant.
                            return self.history.record(
                                relative, None, content.encode(), self.actor,
                                "Sapphire save revision conflict", "conflict",
                                document_id=uuid.uuid4().hex, management=None, before_management=None,
                            )
                    return self.history.record(
                        relative,
                        read_document_bytes(path, label=relative) if path.is_file() else None,
                        content.encode(),
                        self.actor,
                        "Sapphire save revision conflict",
                        "conflict",
                    )

            await registry.run_locked(record_conflict)

    def _finish(self):
        with self.history.under_existing_lock(self.handle, self.lease):
            if self.before is not None:
                if self.before.get("phase") == "sending":
                    if self.use.dispatched:
                        # The transport hook is an abort obligation only.
                        # No response reached us. Leave recovery evidence.
                        self._require_journal()
                        return
                    self._update_intent(phase="prepared")
                if self.before.get("phase") in {"prepared", "rejected"}:
                    self.history.withdraw_external(self.before)
                    return
                self._require_journal()
                self.history.settle_external(self.before)
            self.history.store.synchronize()

    def _require_journal(self):
        self.history.read_external(expected=self.before)

    async def receipt(self, payload):
        async with self._finish_lock:
            if self.handle.closed:
                return
            await self._receipt_owned(payload)

    async def _receipt_owned(self, payload):
        if self.before is None or self.reason != "delete":
            return

        def remember():
            with self.history.under_existing_lock(self.handle, self.lease):
                trash_id = payload.get("id")
                if app_trash.valid_id(trash_id) and self.before["before"]:
                    proof = app_trash.receipt(self.before, trash_id)
                    self._update_intent(phase="dispatched", delete_receipt=proof)
                else:
                    raise app_trash.conflict("terminal reply lacks an exact item or original document")

        await registry.run_locked(remember)

    def follow_job(self, client, base, job_id, use):
        async def wait():
            failures = 0
            try:
                while True:
                    try:
                        poll = client.build_request("GET", f"{base}/api/jobs/{job_id}")
                        response = await use.send(client, poll)
                        close_response = own_response(use, response)
                        try:
                            response.raise_for_status()
                            payload = json.loads(await read_body(response, MAX_RECEIPT_BYTES))
                        finally:
                            await use.release_cleanup(close_response)
                        if payload.get("id", job_id) != job_id:
                            raise ValueError("Sapphire returned another job's state")
                        state = payload.get("status")
                        if state in {"done", "error"}:
                            self._settled = True
                            break
                        if state != "running":
                            raise ValueError("Unrecognized Sapphire job status")
                        failures = 0
                    except Exception:
                        # Known original-target loss is decisive; no polling
                        # the old port or retrying the mutation against a new one.
                        use.require_running()
                        failures += 1
                        if failures >= 6:
                            logger.warning(
                                "Stopping app %s: Git job %s cannot be supervised",
                                use.state.app_id,
                                job_id,
                            )
                            break
                    await asyncio.sleep(0.5)
            finally:

                await use.finish()

        task = asyncio.create_task(wait(), name=f"wiki-app-{job_id}")
        use.owner = task
        _pending[task] = self.user_id

        def finished(task):
            if not task.cancelled() and (error := task.exception()) is not None:
                logger.error(
                    "Wiki application job observation failed" if use.retired else "Wiki application cleanup failed", exc_info=error
                )
                if not use.retired:
                    # Keep reporting this failed follower until active control
                    # proves exit and completes its original registration.
                    use.on_retired = lambda: _pending.pop(task, None)
                    return
            _pending.pop(task, None)

        task.add_done_callback(finished)


async def begin(app_row, method, endpoint, query, body=b""):
    task = asyncio.create_task(_begin(app_row, method, endpoint, query, body), name="wiki-app-prepare")
    _preparations[task] = app_row.get("user_id")
    try:
        return await complete_cleanup(_join_preparation(task))
    except asyncio.CancelledError:
        if task.done() and not task.cancelled() and task.exception() is None:
            mutation = task.result()
            if mutation is not None:
                await complete_cleanup(mutation.finish())
        raise
    finally:
        _preparations.pop(task, None)


async def forward(app_row, use, request):
    """Return a loaded managed receipt, or leave ordinary forwarding to proxy."""
    # Sapphire separates final-segment parameters but matches literal wire names.
    path = urlparse(request.url.raw_path.decode("ascii")).path
    mutation = await begin(app_row, request.method, path.removeprefix("/api/"),
                           QueryParams(request.url.query), request.content)
    if mutation is None:
        return None
    try:
        use.require_running()
    except BaseException:
        await complete_cleanup(mutation.finish())
        raise
    return await mutation.forward(use, request)


async def _join_preparation(task):
    return await task


def _bound_vault(app_row, query, ambiguous):
    user_id = app_row.get("user_id")
    state = registry.state(user_id)
    if not (state / "config.json").is_file():
        if protocols.external_pending(state):
            raise WikiError("Unconfirmed external change without a verifiable Wiki registration", 409)
        return None
    # An offline Wiki must not block unrelated apps or independent vaults.
    config = registry.config(user_id, require_root=False)
    if config.get("app_id") != app_row["id"]:
        return None
    # Sapphire's parse_qs drops blanks and selects the first remaining vault.
    # Missing/all-blank vaults are rejected downstream, without a default vault.
    vault = next((value for value in QueryParams(query).getlist("vault") if value), None)
    if vault is None:
        return None
    if vault in {".", ".."} or any(char in vault for char in "/\\\0"):
        raise WikiError("Invalid application vault name")
    root = Path(config["root"])
    try:
        data = Path(app_row["app_dir"] + ".data").resolve()
        expected = data / "vaults" / vault / "repo"
        if expected.resolve() != expected:
            raise WikiError("Application vault aliases are not allowed")
        if expected != root:
            # Only an independent vault may bypass interception.
            if expected.is_relative_to(root) or root.is_relative_to(expected):
                raise WikiError("Application vault does not match its registration")
            return None
        if not root.is_dir():
            raise WikiError("Wiki vault root is unavailable", 503)
        if ambiguous:
            raise WikiError("Ambiguous Wiki application write path")
        trash_root = root.parent.parent.parent / "trash" / root.parent.name
        if trash_root.resolve() != trash_root:
            raise WikiError("Application vault trash path is not trusted")
    except (OSError, RuntimeError, ValueError) as error:
        raise WikiError("Cannot verify application vault path") from error
    return WikiHistory(registry.store(user_id)), config, trash_root


async def _begin(app_row, method, endpoint, query, body=b""):
    # Recognize encoded separators only for rejecting ambiguous write paths.
    operation = re.sub("%2[fF]", "/", endpoint).strip("/")
    if method in {"GET", "HEAD", "OPTIONS"} or operation not in {
        "save", "upload", "rename", "delete", "restore", "git",
    }:
        return None
    user_id = app_row.get("user_id")
    binding = await registry.run_sync(_bound_vault, app_row, query, endpoint != operation)
    if binding is None:
        return None
    if _stopping or user_id in _blocked_owners:
        raise WikiError("Wiki application writes are stopped during service transition", 503)
    history, config, trash_root = binding
    state = history.state
    borrow = history.store.borrow()
    lease = None
    handle = None
    mutation = None
    try:
        def open_lock():
            nonlocal handle, lease
            lease = borrow.__enter__()
            handle = storage.open_lock_file(state / "vault.lock")

        try:
            await registry.run_sync(open_lock)
        except OSError as exc:
            raise WikiError("Wiki vault lock unavailable; state retained", 503) from exc
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        journal = state / "external-change.json"
        if _stopping or user_id in _blocked_owners:
            raise WikiError("Wiki application writes are stopped during service transition", 503)

        def prepare():
            with history.under_existing_lock(handle, lease), registry.registered(user_id, history.store, config):
                history.require_settled()
                try:
                    payload = json.loads(body)
                    if not isinstance(payload, dict):
                        payload = {}
                except (ValueError, UnicodeError):
                    payload = {}
                paths = []
                restored = None
                restore_input = None
                trash_id = payload.get("id") if endpoint == "restore" else None
                if endpoint == "git":
                    paths = None if payload.get("action") in {"pull", "sync"} else []
                elif endpoint == "restore":
                    if app_trash.valid_id(trash_id):
                        info = trash_root / trash_id / "info.json"
                        if info.is_file():
                            restore_input = app_trash.snapshot(trash_root, trash_id)
                            relative = restore_input["path"]
                            if history_text(relative):
                                history.store.path(relative)
                                paths.append(relative)
                                with history.store.connect() as db:
                                    row = db.execute(
                                        "SELECT * FROM app_trash WHERE trash_id=?",
                                        (trash_id,),
                                    ).fetchone()
                                    restored = dict(row) if row else None
                                    app_trash.check_binding(restored, restore_input)
                else:
                    for key in ("path", "to") if endpoint == "rename" else ("path",):
                        relative = payload.get(key)
                        if isinstance(relative, str) and history_text(relative):
                            history.store.path(relative)
                            paths.append(relative)
                if paths == []:
                    return None, payload
                if endpoint == "save" and isinstance(payload.get("content"), str):
                    require_document_bytes(payload["content"].encode(), payload["path"])
                entry = {
                    "id": uuid.uuid4().hex,
                    "version": 3,
                    "phase": "prepared",
                    "source_binding_protocol": 1,
                    "paths": paths,
                    "before": history.capture_external(paths),
                    "actor": f"app:{app_row['id']}",
                    "reason": endpoint,
                    "restored": restored,
                    "restore_input": restore_input,
                    "trash_id": trash_id,
                    "trash_root": str(trash_root),
                }
                with file_effect(history.store.health):
                    atomic(journal, json.dumps(entry).encode())
                return entry, payload

        # Cancelling an await does not stop a worker thread. Join preparation
        # before releasing its lock, including its final journal rename.
        async def take_ownership():
            nonlocal mutation
            before, payload = await registry.run_locked(prepare)
            mutation = AppMutation(
                history, handle, before, journal, f"app:{app_row['id']}", endpoint, payload, borrow, lease, user_id
            )

        try:
            await complete_cleanup(take_ownership())
        except asyncio.CancelledError:
            if mutation is not None:
                await complete_cleanup(mutation.finish())
            raise
        return mutation
    except BaseException:
        if mutation is not None:
            raise  # The mutation already released its lock and borrow.
        if lease is not None:
            def release():
                try:
                    if handle is not None:
                        handle.close()
                finally:
                    borrow.__exit__(None, None, None)

            await registry.run_locked(release)
        raise
