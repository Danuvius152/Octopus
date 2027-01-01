"""Short-lived task grants. Content and resumed history never grant access."""

from __future__ import annotations

import re
import secrets
import threading
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from ..mcp_identity import McpScope
from .store import WikiError, read_status

if TYPE_CHECKING:
    from ..knowledge import KnowledgeContext

RUN_WIKI_SCOPE = "run-bound-wiki"


@dataclass(frozen=True)
class WikiTask:
    session_id: str
    user_id: str | None
    agent_id: str | None
    mode: str
    request: str = ""
    job_id: str | None = None
    document_ids: tuple[str, ...] = ()
    reservation_ids: tuple[str, ...] = ()
    registration: dict | None = field(default=None, compare=False)
    call_scope: McpScope | None = field(default=None, compare=False)
    active_task: WikiTask | None = field(default=None, compare=False, repr=False)
    reads: dict = field(default_factory=dict, compare=False)
    read_sizes: dict = field(default_factory=dict, compare=False)
    raw_reads: dict = field(default_factory=dict, compare=False)
    raw_read_sizes: dict = field(default_factory=dict, compare=False)
    request_id: str = ""
    origin: str = "user"
    app_id: str | None = None
    assigned_request_id: str | None = None
    assigned_attempt: int | None = None
    knowledge: KnowledgeContext | None = field(default=None, compare=False)


class WikiTasks:
    def __init__(self) -> None:
        # Only in-memory state is protected. Never hold this across Store I/O.
        self._lock = threading.RLock()
        self.active: dict[str, WikiTask] = {}
        self.assignments: dict[str, dict] = {}
        self.run_bindings: dict[str, str] = {}

    def bind_run(self, lease: str, task_id: str | None, session_id: str | None, user_id: str | None) -> None:
        with self._lock:
            self.run_bindings.pop(lease, None)
            if task_id is None:
                return
            task = self.active.get(task_id)
            if task is None or (task.session_id, task.user_id) != (session_id, user_id):
                raise WikiError("The run cannot bind another task's Wiki authority", 403)
            self.run_bindings[lease] = task_id

    def unbind_run(self, lease: str) -> None:
        with self._lock:
            self.run_bindings.pop(lease, None)

    def token_for_scope(self, scope) -> str | None:
        if scope is None:
            return None
        if scope.wiki_task_id != RUN_WIKI_SCOPE:
            return scope.wiki_task_id
        from ..mcp_identity import scope_is_live
        if not scope.run_lease_id or not scope_is_live(scope):
            return None
        with self._lock:
            return self.run_bindings.get(scope.run_lease_id)

    def resolve(self, scope) -> WikiTask | None:
        with self._lock:
            token = self.token_for_scope(scope)
            return self.active.get(token) if token is not None else None

    def assign(self, session_id, job_id, items, *, registration=None, request_id=None, attempt=None):
        """Capture the host-selected batch, independently of later path moves."""
        items = tuple(items)
        with self._lock:
            self.assignments[session_id] = {
                "job_id": job_id,
                "document_ids": tuple(dict.fromkeys(item["doc"] for item in items if item.get("doc"))),
                "reservation_ids": tuple(dict.fromkeys(item["reservation_id"] for item in items if item.get("reservation_id"))),
                "registration": dict(registration) if registration is not None else None,
                "assigned_request_id": request_id,
                "assigned_attempt": attempt,
            }

    def unassign(self, session_id):
        with self._lock:
            self.assignments.pop(session_id, None)

    def running(self):
        with self._lock:
            return tuple(self.active.values())

    def lookup(self, token):
        with self._lock:
            return self.active.get(token)

    def owns_job(self, job_id):
        with self._lock:
            return (any(item["job_id"] == job_id for item in self.assignments.values())
                    or any(task.job_id == job_id for task in self.active.values()))

    def amend(self, token, **changes):
        with self._lock:
            previous = self.active.get(token)
            if previous is None:
                return None
            current = self.active[token] = replace(previous, **changes)
            return previous, current

    def restore(self, token, installed, previous):
        with self._lock:
            if installed is not None and self.active.get(token) is installed:
                self.active[token] = previous

    def mode_for(self, session, requested: str | None, *, request_id=None) -> str | None:
        return self.entry_policy(session, requested, request_id=request_id)[0]

    def entry_policy(self, session, requested: str | None, *, request_id=None):
        """Capture mode and worker status from the same host assignment."""
        if requested not in {None, "auto", "read", "maintain"}:
            raise WikiError("Unknown wiki task mode")
        from .registry import registry

        explicit = requested in {"read", "maintain"}
        enabled = explicit or (session.user_id is not None and session.user_id not in registry._blocked
                               and (registry.state(session.user_id) / "config.json").is_file())
        with self._lock:
            assignment = self.assignments.get(session.id)
            worker = bool(assignment and assignment.get("assigned_request_id") in {None, request_id})
        if explicit:
            return requested, worker
        return ("maintain" if worker else "auto") if enabled else None, worker

    def open(self, session, mode: str, request: str = "", *, request_id: str = "",
             knowledge: KnowledgeContext | None = None) -> str:
        if mode not in {"auto", "read", "maintain"}:
            raise WikiError("Unknown wiki task mode")
        if knowledge is not None and knowledge.origin.user_id != session.user_id:
            raise WikiError("The knowledge request belongs to another account", 403)
        token = secrets.token_hex(24)
        with self._lock:
            assignment = self.assignments.get(session.id, {})
            if assignment.get("assigned_request_id") not in {None, request_id}:
                assignment = {}
            self.active[token] = WikiTask(
                session.id,
                session.user_id,
                session.agent_id,
                mode,
                request,
                request_id=request_id,
                origin=getattr(session, "origin", "user"),
                app_id=getattr(session, "app_id", None),
                knowledge=knowledge,
                **assignment,
            )
            return token

    def close(self, token: str | None) -> None:
        with self._lock:
            if token:
                self.active.pop(token, None)
                for lease, bound in list(self.run_bindings.items()):
                    if bound == token:
                        self.unbind_run(lease)

    def is_curator_worker(self, task):
        if task is None or task.mode != "maintain" or not task.job_id:
            return False
        try:
            self.current_grant(task, strict=True)
        except WikiError:
            return False
        return True

    def current_grant(self, task, *, store=None, strict=False, include_selection=False):
        if task is None or not task.job_id:
            return None
        from . import grants
        from .registry import registry

        try:
            store = store or registry.store(task.user_id)
            with store.connect() as db:
                db.execute("BEGIN")
                grants.active(db, task, store, require_scope=task.call_scope is not None)
                grant = grants.view(db, task.job_id, document_ids=task.document_ids, reservation_ids=task.reservation_ids)
                if grant is not None and include_selection:
                    selected = [row[0] for row in db.execute(
                        "SELECT DISTINCT selection_id FROM job_selection_evidence WHERE job_id=? ORDER BY selection_id LIMIT 9", (task.job_id,))]
                    grant |= {"selection_ids": selected[:8], "selection_ids_truncated": len(selected) > 8}
                return grant
        except WikiError:
            if strict:
                raise
            return None

    @staticmethod
    def call(task, scope):
        return replace(task, call_scope=scope, active_task=task) if task.job_id else task

    def caller(self, user_id, scope, registration, *, app_id=None, human_only=False, write=False, publish=False, original=None):
        """Resolve current authority against the operation's protected binding."""
        if app_id is not None and registration.get("app_id") != app_id:
            raise WikiError("This application is not bound to this wiki", 403)
        if scope is None:
            return None
        from ..mcp_identity import scope_is_live

        if not scope_is_live(scope):
            raise WikiError("The original Wiki caller is no longer active", 403)
        if human_only:
            raise WikiError("This operation requires the account owner", 403)
        if scope.user_id != user_id:
            raise WikiError("This Wiki call belongs to another account", 403)
        task = self.call(self.require(scope, write=write, publish=publish), scope)
        if original is not None and (task.active_task or task) is not (original.active_task or original):
            raise WikiError("The original Wiki caller has been replaced", 403)
        if publish and task.agent_id != registration["curator_agent_id"]:
            raise WikiError("Only this account's configured curator may publish", 403)
        return task

    def require(self, scope, *, write: bool = False, publish: bool = False) -> WikiTask:
        task = self.resolve(scope)
        if task is None or (task.session_id, task.user_id) != (
            scope.session_id,
            scope.user_id,
        ):
            raise WikiError("Wiki access is unavailable outside the active authorized turn", 403)
        if write and task.mode not in {"auto", "maintain"}:
            raise WikiError("This turn is limited to read-only Wiki access", 403)
        if publish and task.mode != "maintain":
            raise WikiError("An explicit maintenance task is required", 403)
        if (write or publish) and task.registration is not None:
            from .registry import registry
            if task.registration != registry.config(task.user_id):
                raise WikiError("This maintenance assignment's registration has changed", 403)
        return task

    @staticmethod
    def may_submit(task):
        return bool(task is None or (task.mode in {"auto", "maintain"} and not task.job_id
                    and (task.knowledge is None or task.knowledge.maintenance.may_submit)))

    def require_submitter(self, task, registration=None):
        if not self.may_submit(task):
            raise WikiError("This request cannot submit new Wiki maintenance", 403)
        if task is not None and task.knowledge is not None and registration is not None:
            expected = (registration["vault_id"], registration["registration_generation"])
            if task.knowledge.registration != expected:
                raise WikiError("The knowledge request's original Wiki registration is unavailable or changed", 403)

    def maintenance_note(self, task: WikiTask | None, material: str) -> str:
        """Only the original targeted command may supply worker context, never a grant."""
        if task is None or task.mode != "maintain" or not self.may_submit(task):
            return ""
        request = task.knowledge.visible_maintenance_selection() if task.knowledge is not None else task.request
        mode, body = wiki_command(request)
        if mode != "maintain" or not body:
            return ""
        note = "".join(body.splitlines(keepends=True)[1:])
        if not material.strip():
            return note
        # Match complete lines across CRLF, LF and Unicode separators, without
        # removing a substring of a constraint. Adjacent copies also match.
        block = "\n".join(material.strip().splitlines())
        normalized = "\n".join(note.splitlines())
        return re.sub(r"(?m)^" + re.escape(block) + r"$", "〔已提交的原文见任务目标〕", normalized)

    def require_submission(self, task, proposal, store, db, scope, registration, *, actual_paths=(), checked=False):
        """One final gate for the entire effective maintenance proposal."""
        from . import grants

        policy = grants.principal(task, scope, registration, proposal.get("actor", "human"))
        creation = proposal.get("creation") or {}
        material_target = (proposal["target"],) if proposal.get("material") and proposal.get("target") else ()
        effects = tuple(dict.fromkeys((*proposal.get("paths", ()), *(creation.get("paths") or ()),
                                     *material_target, *actual_paths)))
        self.require_selection(task, effects, store, checked=checked, db=db)
        return policy

    def require_path(self, task, store, path):
        if task is None:
            return
        if not task.job_id:
            raise WikiError("Enqueue an explicitly scoped maintenance job first", 403)
        from . import grants
        from .formats import require_markdown_maintenance

        target = store.path(path)
        require_markdown_maintenance(path)
        exists = target.is_file()
        if exists:
            store.read(path, length=1)
        with store.connect() as db:
            db.execute("BEGIN")
            grants.authorize(db, task, store, path, create=not exists)

    def require_selection(self, task, paths, store=None, *, checked=False, db=None):
        self.require_submitter(task)
        if task is None or not paths:
            return
        if task.knowledge is not None:
            selections = task.knowledge.maintenance.required_selections
        else:
            selections = (task.request,) if task.mode == "maintain" else ()
        if checked and not selections:
            self._require_library_changes(paths)
        for selection in selections:
            self._require_selection_basis(selection, paths, store, checked=checked, db=db)

    @staticmethod
    def _require_library_changes(paths):
        from .formats import is_markdown_maintenance

        if not all(path.startswith("Library/") and is_markdown_maintenance(path) for path in paths):
            raise WikiError("Daily maintenance is limited to current Library Markdown changes", 403)

    @staticmethod
    def _require_selection_basis(request, paths, store, *, checked, db):
        if checked and daily_command(request):
            WikiTasks._require_library_changes(paths)
            return  # Eligibility and the observation are checked under the admission lock.
        # Only the trusted request's first line selects existing files. Article
        # body, retrieved notes and model-supplied scope descriptions cannot.
        lines = _command_text(request).splitlines()
        mode, selection = wiki_command(lines[0] if lines else "")
        if mode != "maintain":
            # Explicit maintenance can also carry bare selectors. Keep their
            # original first line, including an empty one, across restoration.
            _, selection = wiki_command(next(iter(request.splitlines()), ""))
        selection = selection.strip()
        if store is None:
            words = _parse_targets(selection) or []
            if all(path in words for path in paths):
                return
        else:
            from .maintenance_state import exact_document, selected_document

            def permitted(db):
                # Quotes can belong to an existing filename, even after a space.
                words = _parse_targets(selection)
                if words is None and len(lines) > 1:
                    # The literal path admitted with a note cannot later
                    # fall back to another document's title or basename.
                    whole = exact_document(db, selection)
                else:
                    whole = selected_document(db, selection) if selection else None
                if whole is not None:
                    selected = {whole["id"]}
                else:
                    words = words or []
                    # Literal names still allow selected, not-yet-created outputs.
                    if all(path in words for path in paths):
                        return True
                    selected = {row["id"] for word in words if (row := selected_document(db, word)) is not None}
                return all((row := selected_document(db, path)) is not None and row["id"] in selected for path in paths)

            if db is not None:
                if permitted(db):
                    return
            else:
                with store.connect() as connection:
                    if permitted(connection):
                        return
        raise WikiError("Select an unambiguous current file explicitly, or use a checked daily maintenance observation", 403)

    @staticmethod
    def text_key(document):
        return (document["id"], document["path"], document["revision"], document["text_revision"])

    def record_read(self, task, document):
        if task is None or document.get("page") or read_status(document) != "ok":
            return
        key = self.text_key(document)
        with self._lock:
            task.reads.setdefault(key, []).append((document["start"], document["end"]))
            task.read_sizes[key] = document["characters"]

    def delivered(self, task, document):
        with self._lock:
            """Extracted coordinates, including raw delivery verified to be identical."""
            if not task or read_status(document) != "ok":
                return []
            ranges = task.reads.get(self.text_key(document), [])
            merged = []
            for first, last in sorted(ranges):
                if merged and first <= merged[-1][1]:
                    merged[-1] = merged[-1][0], max(merged[-1][1], last)
                else:
                    merged.append((first, last))
            return merged

    def reading_summary(self, task, store):
        documents = []
        with self._lock:
            identifiers = list(dict.fromkeys(key[0] for key in [*task.reads, *task.raw_reads]))
            recent = set(identifiers[-8:])
            task = replace(task,
                           reads={k: v.copy() for k, v in task.reads.items() if k[0] in recent},
                           raw_reads={k: v.copy() for k, v in task.raw_reads.items() if k[0] in recent},
                           read_sizes=task.read_sizes.copy(), raw_read_sizes=task.raw_read_sizes.copy())
        for identifier in identifiers[-8:]:
            try:
                document = store.read(identifier, length=1, index_error_limit=0)
            except WikiError as exc:
                if exc.status in (404, 409, 413):
                    continue
                raise
            if read_status(document) != "ok":
                continue
            key = self.text_key(document)
            ranges = self.delivered(task, document)
            raw = task.raw_reads.get(key[:3], [])
            if not ranges and not raw:
                continue
            documents.append({'doc': key[0], 'path': key[1], 'revision': key[2], 'text_revision': key[3],
                              'ranges': ranges[:8], 'ranges_complete': len(ranges) <= 8,
                              'raw_ranges': sorted(raw)[:8], 'raw_ranges_complete': len(raw) <= 8,
                              'full_raw_delivered': key[:3] in task.raw_read_sizes and self.coverage(raw, 0) >= task.raw_read_sizes[key[:3]],
                              'full_text_delivered': self.full_text(task, document, ranges)})
        return {'documents': documents, 'documents_complete': len(identifiers) <= 8,
                'scope': 'This task only. Delivery does not prove text remains in model context.'}

    def full_text(self, task, document, ranges):
        with self._lock:
            return (bool(ranges) and task.read_sizes.get(self.text_key(document)) == document["characters"]
                    and self.coverage(ranges, 0) >= document["characters"])

    def require_read(self, task, store, path, expected_revision):
        if task is None:
            return
        document = store.read(path, length=1, expected_revision=expected_revision)
        if not self.full_text(task, document, self.delivered(task, document)):
            raise WikiError("Read the full current note before organizing it", 422)

    @staticmethod
    def coverage(ranges, start):
        covered = start
        for first, last in sorted(ranges):
            if first > covered:
                break
            covered = max(covered, last)
        return covered

    def record_raw_read(self, task, document, start, end, size):
        with self._lock:
            if task is not None:
                key = (document["id"], document["path"], document["revision"])
                task.raw_reads.setdefault(key, []).append((start, end))
                task.raw_read_sizes[key] = size

    def require_raw_read(self, task, document, start, end):
        with self._lock:
            if task is None:
                return
            key = (document["id"], document["path"], document["revision"])
            if key not in task.raw_read_sizes or self.coverage(task.raw_reads.get(key, []), start) < end:
                raise WikiError("Read the current raw passage and context before revising it", 422)

    def require_source_read(self, task, store, source, *, confirming=False):
        from .links import source_span

        snapshot = store.read_snapshot(source["doc"], length=1, expected_revision=source["revision"],
                                       expected_text_revision=source.get("text_revision"))
        document = snapshot.document
        if read_status(document) != "ok":
            raise WikiError("Source text unavailable or excluded", 422)
        if confirming and snapshot.extraction and not source.get("text_revision"):
            raise WikiError("HTML confirmation requires current text_revision; restart at 0 and relocate", 409)
        if confirming and not source["location"].strip():
            raise WikiError("Source confirmation requires an explicit location", 422)
        span = source_span(snapshot.text, source["location"])
        if span is None:
            raise WikiError("A relation needs an existing line, heading or block locator", 422)
        if task is not None:
            delivered = self.delivered(task, document)
            if not delivered or self.coverage(delivered, span[0]) < span[1]:
                raise WikiError("Read the relation's cited current passage before adding its link", 422)
        return snapshot


class SplitWikiCommand(ValueError):
    def __init__(self) -> None:
        super().__init__("Put the Wiki maintenance command and its target together on the first line.")


def _command_text(message: str) -> str:
    """Only a BOM at an outer edge participates in composer trimming."""
    start, end = 0, len(message)
    while start < end and (message[start].isspace() or message[start] == "\ufeff"):
        start += 1
    while end > start and (message[end - 1].isspace() or message[end - 1] == "\ufeff"):
        end -= 1
    return message[start:end]


def _parse_targets(selection: str) -> list[str] | None:
    """Split individual selectors without deciding whether a whole path exists.

    Only a token's opening quote is a delimiter. Never authorize a partial
    list if the line ends inside a quoted path or an escape.
    """
    words: list[str] = []
    word: list[str] = []
    quote = ""
    escaped = False
    boundary = True
    for char in selection:
        if escaped:
            if quote == '"' and char not in {'"', "\\"}:
                word.append("\\")
            word.append(char)
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char == quote:
            quote = ""
        elif not quote and boundary and char in {"'", '"'}:
            quote = char
        elif not quote and char.isspace():
            if not boundary:
                words.append("".join(word))
                word.clear()
            boundary = True
            continue
        else:
            word.append(char)
        boundary = False
    if quote or escaped:
        return None
    if not boundary:
        words.append("".join(word))
    return words


def _parse_command(message: str) -> tuple[str | None, str, str | None]:
    """Return syntax, original body and any literal path needing confirmation."""
    text = _command_text(message)
    words = text.split(maxsplit=2)
    if not words or words[0] not in {"/wiki", "/wiki维护"}:
        return None, message, None
    if words[0] == "/wiki" and (len(words) == 1 or words[1] not in {"maintain", "维护"}):
        return "auto", text.split(maxsplit=1)[1] if len(words) > 1 else "", None
    # Inspect only the leading tokens. Once the first line selects a target,
    # subsequent lines remain supporting material, never additional selectors.
    prefix = 1 if words[0] == "/wiki维护" else 2
    lines = text.splitlines()
    line = _command_text(lines[0])
    first = line.split(maxsplit=prefix)
    body = text.split(maxsplit=prefix)[-1] if len(words) > prefix else ""
    if len(first) < prefix or (body and len(first) == prefix):
        return "rewrite", body, None
    if body and len(lines) > 1 and _parse_targets(first[prefix]) is None:
        selection = first[prefix]
        if selection.startswith(("'", '"')) or not selection.lower().endswith((".md", ".markdown")):
            return "rewrite", body, None
        return "maintain", body, selection
    return "maintain", body, None


def wiki_command(message: str) -> tuple[str | None, str]:
    """Classify text for display and receipt identity, without reading a live vault."""
    mode, body, _ = _parse_command(message)
    return mode, body


async def confirm_selection(message: str, context: KnowledgeContext) -> None:
    """Reject split commands before dispatch and bind literal paths to the captured registration."""
    if not context.maintenance.may_submit:
        return
    command, _, path = _parse_command(message)
    if command == "rewrite":
        raise SplitWikiCommand()
    if path is not None:
        if context.registration is None:
            raise SplitWikiCommand()
        from .registry import registry
        await registry.run_sync(_check_path, context.origin.user_id, path, context.registration)


async def confirm_app_selection(message: str, user_id: str | None) -> tuple[str, str] | None:
    """An App has an account but no session or request yet."""
    _, _, path = _parse_command(message)
    if path is not None:
        from .registry import registry
        return await registry.run_sync(_check_path, user_id, path, None)
    return None


def _check_path(user_id: str | None, path: str, registration: tuple[str, str] | None) -> tuple[str, str]:
    from .maintenance_state import exact_document
    from .registry import registry

    try:
        with registry.using(user_id) as (store, current):
            binding = (current["vault_id"], current["registration_generation"])
            if registration is not None and registration != binding:
                raise SplitWikiCommand()
            with store.connect() as db:
                if exact_document(db, path) is None or not store.path(path).is_file():
                    raise SplitWikiCommand()
            with registry.registered(user_id, store, current):
                return binding
    except (OSError, WikiError) as exc:
        raise SplitWikiCommand() from exc


def daily_command(message: str) -> bool:
    mode, body = wiki_command(message)
    return mode == "maintain" and not body.strip()


def command_prompt(message: str, mode: str | None) -> str:
    command, body = wiki_command(message)
    if command is None or mode not in {"auto", "read", "maintain"}:
        return message
    if body:
        return message if command == mode == "maintain" else body
    return "执行日常 Wiki 增量维护。" if command == mode == "maintain" else "说明当前 Wiki 查询范围。"


def explicit_mode(message: str, selected: str | None = None) -> str | None:
    """Only call at trusted input boundaries, never on app context/reports."""
    if selected is not None and selected not in ("auto", "read", "maintain"):
        raise ValueError("Unknown knowledge request mode")
    # Read-only control wins over command text. A source selector leaves the
    # action to the agent; only the formal maintenance command selects a mode.
    if selected == "read":
        return "read"
    mode, _ = wiki_command(message)
    if mode == "rewrite":
        raise SplitWikiCommand()
    if mode == "maintain":
        return mode
    if selected == "maintain":
        return selected
    if mode == "auto":
        return "auto"
    return None


tasks = WikiTasks()
