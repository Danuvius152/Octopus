"""Durable source identity proofs, independent of the disposable graph index."""

import json
import uuid
from dataclasses import replace
from pathlib import PurePosixPath

from . import format as document_format
from . import portable_metadata, resolver
from .extract import extract, transient_failure
from .references import ParsedReference, candidate_keys, source_reference

TABLES = {
    "source_bindings": ("id", "source_doc", "selector", "reference", "base", "policy", "target_doc", "proof"),
    "source_binding_observations": ("id", "source_doc", "revision", "context", "path", "occurrences"),
    "source_binding_head": ("source_doc", "observation_id", "pending_plan"),
    "change_source_bindings": ("change_id", "before_plan", "after_plan"),
}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def unavailable(message):
    from .store import WikiError

    return WikiError("Source-binding ledger " + message + "; durable state retained", 503)


def initialize(db):
    db.execute("""CREATE TABLE source_bindings(
        id TEXT PRIMARY KEY,source_doc TEXT NOT NULL,selector TEXT NOT NULL,
        reference TEXT NOT NULL,base TEXT NOT NULL,policy TEXT NOT NULL
        CHECK(policy IN ('bound','unresolved','unknown','external')),
        target_doc TEXT,proof TEXT NOT NULL,
        CHECK((policy='bound')=(target_doc IS NOT NULL)))""")
    db.execute("CREATE INDEX source_binding_selector ON source_bindings(source_doc,selector)")
    db.execute("""CREATE TABLE source_binding_observations(
        id TEXT PRIMARY KEY,source_doc TEXT NOT NULL,revision TEXT,context TEXT NOT NULL,
        path TEXT NOT NULL,occurrences TEXT NOT NULL,UNIQUE(source_doc,context))""")
    db.execute("""CREATE TABLE source_binding_head(
        source_doc TEXT PRIMARY KEY,observation_id TEXT,pending_plan TEXT)""")
    db.execute("""CREATE TABLE change_source_bindings(
        change_id TEXT PRIMARY KEY,before_plan TEXT NOT NULL,after_plan TEXT NOT NULL)""")
    db.execute("""CREATE TRIGGER source_binding_immutable BEFORE UPDATE ON source_bindings
        WHEN old.policy IN ('bound','unknown','external') OR new.id<>old.id
          OR new.source_doc<>old.source_doc OR new.selector<>old.selector
          OR new.reference<>old.reference OR new.base<>old.base
        BEGIN SELECT RAISE(ABORT,'source identity proof is immutable'); END""")
    for action in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER source_observation_no_{action.lower()}
            BEFORE {action} ON source_binding_observations
            BEGIN SELECT RAISE(ABORT,'source observation is immutable'); END""")


def validate(db):
    for table, expected in TABLES.items():
        if tuple(row[1] for row in db.execute(f"PRAGMA table_xinfo({table})")) != expected:
            raise unavailable("is missing or incompatible")


def entries(metadata):
    result = []
    for source in metadata.get("sources", []):
        if isinstance(source, dict):
            result.append({"reference": source_reference(source).record(),
                           "recorded_revision": source.get("revision") if isinstance(source.get("revision"), str) else None,
                           "label": source.get("id") if isinstance(source.get("id"), str) else None,
                           "source": source})
    representation = metadata.get("x_wiki", {}).get("representation_of")
    if isinstance(representation, str):
        result.append({"reference": source_reference({"resource": representation}, "representation_of").record(),
                       "recorded_revision": None, "label": None, "source": {"resource": representation}})
    return result


def _source_text(path, raw):
    # Settlement can archive an oversized external write. Source evidence
    # needs the original text projection, never the HTML navigation tree.
    return extract(raw, PurePosixPath(path).suffix.lower(), include_anchors=False)


def metadata(db, doc_id, path, raw, management):
    if raw is None:
        return {}
    extracted = _source_text(path, raw)
    return projected_metadata(db, doc_id, extracted, document_format.parse(extracted["text"]), management)


def projected_metadata(db, doc_id, extracted, parsed, management):
    """Keep source projection separate from the extractor's own metadata."""
    retained = {}
    if parsed.error:
        previous = db.execute("SELECT metadata FROM documents WHERE id=?", (doc_id,)).fetchone()
        if previous:
            old = json.loads(previous[0])
            if not old.get("frontmatter_error") or old.get("frontmatter_retained_from"):
                retained = {key: old[key] for key in ("sources", "x_wiki") if key in old}
    return _metadata(parsed, extracted["metadata"].copy(), management, retained)


def _metadata(parsed, result, management, retained):
    try:
        result |= portable_metadata.from_document(parsed)
    except (ValueError, TypeError, RecursionError):
        pass
    result |= retained
    result |= parsed.metadata(result)
    managed = (management or {}).get("metadata", {})
    return result | (json.loads(managed) if isinstance(managed, str) else managed)


def selector(reference):
    # Unknown legacy tokens must not all collapse to the same empty value.
    return encoded(reference.selection + ((reference.raw_resource, reference.diagnostic)
                   if reference.namespace in {"unknown", "invalid"} else ()))


def observation(db, identifier):
    row = db.execute("SELECT * FROM source_binding_observations WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise unavailable("observation is missing")
    return {key: row[key] for key in row.keys() if key != "occurrences"} | {
        "entries": json.loads(row["occurrences"]), "confirmed": True}


def current(db, doc_id):
    head = db.execute("SELECT * FROM source_binding_head WHERE source_doc=?", (doc_id,)).fetchone()
    return observation(db, head["observation_id"]) if head and head["observation_id"] else None


def capture(db, doc_id, path, raw, management):
    from .store import revision

    digest = revision(raw)
    wanted = entries(metadata(db, doc_id, path, raw, management))
    saved = current(db, doc_id)
    if saved and saved["revision"] == digest and same_entries(saved["entries"], wanted):
        return saved
    return seal(db, plan(db, doc_id, path, digest, wanted,
                         "capture:" + uuid.uuid4().hex, prior=saved, historical=True), resolve_new=False)


def same_entries(left, right):
    fields = ("reference", "recorded_revision", "label", "source")
    return encoded([{key: item.get(key) for key in fields} for item in left]) == encoded(
        [{key: item.get(key) for key in fields} for item in right])


def _by_selector(items):
    previous = {}
    for entry in items:
        previous.setdefault(selector(ParsedReference.restore(entry["reference"])), []).append(entry)
    return previous


def _binding_choice(bindings):
    signatures = {(binding["policy"], binding["target_doc"], binding["base"]) for binding in bindings}
    return bindings[0] if len(signatures) == 1 else None


def plan(db, doc_id, path, revision, source_entries, context, *, prior=None, historical=False):
    """Reserve proof/occurrence IDs without confirming any proposed after facts."""
    prior = current(db, doc_id) if prior is None else prior
    previous = _by_selector(prior["entries"]) if prior else {}
    planned = []
    for ordinal, source in enumerate(source_entries):
        reference = ParsedReference.restore(source["reference"])
        key = selector(reference)
        candidates = previous.get(key, [])
        # Exact selected observations take precedence, including a historical
        # unknown policy with the same bytes as a separately proved version.
        bindings = [db.execute("SELECT * FROM source_bindings WHERE id=? AND source_doc=?",
                              (entry["binding_id"], doc_id)).fetchone() for entry in candidates]
        if any(binding is None for binding in bindings):
            raise unavailable("proof is missing")
        if not bindings and not historical:
            bindings = db.execute("SELECT * FROM source_bindings WHERE source_doc=? AND selector=? ORDER BY rowid",
                                  (doc_id, key)).fetchall()
        binding = _binding_choice(bindings)
        if binding is None and bindings:
            policy = "unknown"
        elif binding is not None:
            policy = binding["policy"]
        else:
            policy = "external" if reference.namespace == "external" else "unknown" if historical or reference.namespace in {"unknown", "invalid"} else "unresolved"
        planned.append(source | {
            "ordinal": ordinal, "occurrence_id": uuid.uuid4().hex,
            "binding_id": binding["id"] if binding else uuid.uuid4().hex,
            "selector": key, "base": binding["base"] if binding else PurePosixPath(path).parent.as_posix(),
            "policy": policy, "target_doc": binding["target_doc"] if binding else None,
            "proof": json.loads(binding["proof"]) if binding else {"context": context, "policy": policy},
        })
    return {"version": 1, "id": uuid.uuid4().hex, "source_doc": doc_id, "path": path,
            "revision": revision, "context": context, "entries": planned, "confirmed": False}


def _check_observed_bindings(db, owner, items):
    for item in items:
        key = selector(ParsedReference.restore(item["reference"]))
        binding = db.execute("SELECT base,policy,target_doc FROM source_bindings WHERE id=? AND source_doc=? AND selector=?",
                             (item["binding_id"], owner, key)).fetchone()
        if not binding or item["selector"] != key or binding["base"] != item["base"]:
            raise unavailable("historical proof is missing or mismatched")
        # Only a previously unresolved binding can gain a target later.
        if not (item["policy"] == "unresolved" and binding["policy"] == "bound"):
            if binding["policy"] != item["policy"] or binding["target_doc"] != item["target_doc"]:
                raise unavailable("historical binding changed")


def _move_destination(db, empty):
    """An absent destination path need not interrupt the document's history."""
    if not empty["context"].endswith(":before"):
        return False
    change_id = empty["context"].removesuffix(":before")
    change = db.execute("""
        SELECT c.after_hash, s.before_plan, s.after_plan FROM changes c
        JOIN change_retention r ON r.change_id=c.id
        JOIN change_source_bindings s ON s.change_id=c.id
        WHERE c.id=? AND c.status='applied' AND c.path=? AND r.document_id=?
          AND c.before_hash IS NULL AND c.after_hash IS NOT NULL
        """, (change_id, empty["path"], empty["source_doc"])).fetchone()
    if not change:
        return False
    try:
        before, after = json.loads(change["before_plan"]), json.loads(change["after_plan"])
    except (ValueError, TypeError, RecursionError):
        return False
    if before != observation(db, empty["id"]) or before["entries"] or not isinstance(after, dict):
        return False
    # A verified same-byte move reuses the earlier observation verbatim.
    # Creation and restore instead seal a new observation after the empty side.
    if not isinstance(after.get("id"), str) or not db.execute("""
        SELECT 1 FROM source_binding_observations
        WHERE id=? AND source_doc=? AND revision=? AND rowid<?
        """, (after.get("id"), empty["source_doc"], change["after_hash"], empty["rowid"])).fetchone():
        return False
    return after == (observation(db, after["id"]) | {"change_id": change_id})


def _preceding_entries(db, selected):
    # Filesystem edits and interrupted external saves may have no change
    # row. Skip repeated captures of this revision, stopping at a deletion.
    rows = db.execute("""
        SELECT prior.rowid, prior.id, prior.source_doc, prior.context, prior.revision, prior.path
        FROM source_binding_observations prior
        JOIN source_binding_observations chosen ON chosen.source_doc=prior.source_doc
        WHERE chosen.id=? AND prior.rowid<chosen.rowid AND prior.revision IS NOT chosen.revision
        ORDER BY prior.rowid DESC
        """, (selected["id"],))
    for previous in rows:
        if previous["revision"] is not None:
            return observation(db, previous["id"])["entries"]
        if not _move_destination(db, previous):
            break
    return None


def _retained_sources(db, selected, parsed, extracted, management):
    """Check the preceding version in the append-only observation ledger."""
    old = _preceding_entries(db, selected)
    if old is None:
        return False
    # v12 retained entire fields independently, after reading portable
    # comments and before applying the selected side's managed metadata.
    retained = {}
    for item in old:
        if item["reference"]["relation"] == "representation_of":
            retained["x_wiki"] = {"representation_of": item["source"]["resource"]}
        else:
            retained.setdefault("sources", []).append(item["source"])
    # An empty list and an x_wiki without representation_of leave no
    # occurrences. Only suppress a portable field absent on both sides.
    relations = {item["reference"]["relation"] for item in selected["entries"]}
    if "derived_from" not in relations:
        retained.setdefault("sources", [])
    if "representation_of" not in relations:
        retained.setdefault("x_wiki", {})
    merged = entries(_metadata(parsed, extracted, management, retained))
    if not same_entries(merged, selected["entries"]):
        return False

    # Replay the writer's choice using the signatures recorded at that time.
    # Two labels may share a selector and both reuse its first binding.
    groups = _by_selector(old)
    for key, items in _by_selector(selected["entries"]).items():
        candidates = groups.get(key)
        if not candidates:
            continue
        _check_observed_bindings(db, selected["source_doc"], candidates)
        binding = _binding_choice(candidates)
        if binding is None:
            if any(item["policy"] != "unknown" for item in items):
                return False
        elif any(binding["binding_id"] != item["binding_id"] for item in items):
            return False
    return True


def _legacy_selection(db, selected, path, raw, management):
    """Prove the discrepancy from retained bytes without editing the old observation."""
    if raw is None:
        return False
    extracted = _source_text(path, raw)
    parsed = document_format.legacy_empty_header(extracted["text"])
    if parsed is None:
        return False
    owner = selected["source_doc"]
    # A v12 YAML error may have yielded an empty observation. The current
    # document is not evidence of any metadata retained at that time.
    old = entries(_metadata(parsed, extracted["metadata"].copy(), management, {}))
    if not same_entries(selected["entries"], old):
        if not parsed.error or not _retained_sources(db, selected, parsed, extracted["metadata"], management):
            return False
    _check_observed_bindings(db, owner, selected["entries"])
    return True


def selected_plan(db, doc_id, path, revision, source_entries, context, selected, *, raw=None, management=None):
    """Restore an exact side, reowning proved targets when restoration is a copy."""
    if selected is None or not selected.get("confirmed"):
        return plan(db, doc_id, path, revision, source_entries, context, prior={"entries": []}, historical=True)
    # A same-byte save can attach its change_id to an existing observation.
    # Compare every fact owned by the observation, not the change envelope.
    saved = observation(db, selected.get("id"))
    if saved["revision"] != revision or any(selected.get(key) != value for key, value in saved.items()):
        raise unavailable("restore proof does not match the saved observation")
    if not same_entries(selected["entries"], source_entries):
        if not _legacy_selection(db, selected, path, raw, management):
            raise unavailable("restore evidence does not match the selected side")
        # Current declarations must stand on their own. Never resolve prose
        # against today's targets or transfer an old confirmation to it.
        return plan(db, doc_id, path, revision, source_entries, context, prior={"entries": []}, historical=True)
    if selected["source_doc"] == doc_id:
        return plan(db, doc_id, path, revision, source_entries, context, prior=selected, historical=True)
    copied = plan(db, doc_id, path, revision, source_entries, context, prior={"entries": []}, historical=True)
    for target, old in zip(copied["entries"], selected["entries"], strict=True):
        # An unresolved occurrence may have gained a durable target since this
        # observation. Copy that proof by value, retaining the selected raw
        # evidence without attaching another source document's binding.
        binding = db.execute("SELECT base,policy,target_doc,proof FROM source_bindings WHERE id=? AND source_doc=? AND selector=?",
                             (old["binding_id"], selected["source_doc"], target["selector"])).fetchone()
        if binding is None:
            raise unavailable("proof is missing or belongs to a different source or selector")
        target.update({key: binding[key] for key in ("base", "policy", "target_doc")})
        target["proof"] = json.loads(binding["proof"])
    return copied


def incoming(db, doc_id, path, revision, source_entries, policy, *, raw=None, management=None):
    context = policy["context"]
    previous = policy.get("prior")
    mode = policy["mode"]
    if raw is not None:
        # External recovery may have committed an observation under v12
        # before reattaching the trash identity. Keep that observation and
        # give the corrected projection its own deterministic replay key.
        existing = db.execute("SELECT id FROM source_binding_observations WHERE source_doc=? AND context=?",
                              (doc_id, context)).fetchone()
        if existing:
            saved = observation(db, existing[0])
            if (saved["revision"] == revision and saved["path"] == path
                    and not same_entries(saved["entries"], source_entries)
                    and _legacy_selection(db, saved, path, raw, management)):
                context += ":" + document_format.VERSION
    if mode == "selected":
        return selected_plan(db, doc_id, path, revision, source_entries, context, previous,
                             raw=raw, management=management)
    if mode == "fresh":
        return plan(db, doc_id, path, revision, source_entries, context, prior={"entries": []})
    if mode != "continuation" or not previous or not previous.get("confirmed"):
        return plan(db, doc_id, path, revision, source_entries, context, prior={"entries": []}, historical=True)
    if previous["source_doc"] != doc_id:
        copied = selected_plan(db, doc_id, previous["path"], previous["revision"],
                               previous["entries"], context + ":captured", previous)
        previous = seal(db, copied, resolve_new=False)
    elif previous["revision"] == revision and same_entries(previous["entries"], source_entries):
        # A verified continuation with no content change keeps its checks.
        # Selected restore/copy evidence takes the separate branches above.
        return dict(previous)
    return plan(db, doc_id, path, revision, source_entries, context, prior=previous)


def resolution(db, entry):
    reference = ParsedReference.restore(entry["reference"])
    binding = db.execute("SELECT * FROM source_bindings WHERE id=?", (entry["binding_id"],)).fetchone()
    if binding is None:
        raise unavailable("proof is missing")
    keys = candidate_keys(reference, binding["base"], binding["source_doc"])
    if binding["policy"] in {"unknown", "external"}:
        return resolver.Resolution(None, binding["policy"], keys)
    if binding["target_doc"]:
        target = binding["target_doc"]
        exact = replace(reference, namespace="doc", value=target, identities=(("doc", target),))
        resolved = resolver.resolve(db, exact, binding["base"], source_doc=binding["source_doc"])
        return resolver.Resolution(target, resolved.status, tuple(dict.fromkeys((*keys, ("doc", target)))))
    resolved = resolver.resolve(db, reference, binding["base"], source_doc=binding["source_doc"])
    if resolved.target:
        db.execute("UPDATE source_bindings SET policy='bound',target_doc=?,proof=? WHERE id=? AND policy='unresolved' AND target_doc IS NULL",
                   (resolved.target, encoded({"context": entry.get("proof", {}).get("context"), "target_doc": resolved.target}), binding["id"]))
    return resolved


def seal(db, draft, *, resolve_new=True):
    existing = db.execute("SELECT id FROM source_binding_observations WHERE source_doc=? AND context=?",
                          (draft["source_doc"], draft["context"])).fetchone()
    if existing:
        saved = observation(db, existing[0])
        if saved["revision"] != draft["revision"] or not same_entries(saved["entries"], draft["entries"]):
            raise unavailable("observation context was reused for different evidence")
        return saved
    for item in draft["entries"]:
        binding = db.execute("SELECT source_doc,selector FROM source_bindings WHERE id=?", (item["binding_id"],)).fetchone()
        if binding and (binding["source_doc"], binding["selector"]) != (draft["source_doc"], item["selector"]):
            raise unavailable("proof belongs to a different source or selector")
        if not binding:
            policy = item["policy"]
            if policy == "unresolved" and not resolve_new:
                policy = "unknown"
            db.execute("INSERT INTO source_bindings VALUES(?,?,?,?,?,?,?,?)", (
                item["binding_id"], draft["source_doc"], item["selector"], encoded(item["reference"]),
                item["base"], policy, item["target_doc"], encoded(item["proof"])))
        if resolve_new:
            resolution(db, item)
        binding = db.execute("SELECT policy,target_doc,proof FROM source_bindings WHERE id=?", (item["binding_id"],)).fetchone()
        item = item | {"policy": binding["policy"], "target_doc": binding["target_doc"], "proof": json.loads(binding["proof"])}
        draft["entries"][item["ordinal"]] = item
    db.execute("INSERT INTO source_binding_observations VALUES(?,?,?,?,?,?)", (
        draft["id"], draft["source_doc"], draft["revision"], draft["context"], draft["path"], encoded(draft["entries"])))
    saved = observation(db, draft["id"])
    change_id = draft.get("change_id")
    if change_id:
        db.execute("UPDATE change_source_bindings SET after_plan=? WHERE change_id=?", (encoded(saved), change_id))
    return saved


def stage(db, draft):
    db.execute("""INSERT INTO source_binding_head VALUES(?,NULL,?)
        ON CONFLICT(source_doc) DO UPDATE SET pending_plan=excluded.pending_plan""",
               (draft["source_doc"], encoded(draft)))
    db.execute("INSERT OR IGNORE INTO catalog_dirty VALUES(?)", (draft["source_doc"],))
    db.execute("UPDATE catalog_state SET pending=1 WHERE singleton=1")
    db.execute("UPDATE documents SET signature='' WHERE id=?", (draft["source_doc"],))


def index(db, row, metadata):
    wanted = entries(metadata)
    head = db.execute("SELECT * FROM source_binding_head WHERE source_doc=?", (row["id"],)).fetchone()
    active = observation(db, head["observation_id"]) if head and head["observation_id"] else None
    pending = json.loads(head["pending_plan"]) if head and head["pending_plan"] else None
    # A failed extraction cannot disprove the declarations for these exact
    # bytes. A staged write or restore owns its own evidence before the head.
    proof = pending if pending is not None else active
    if transient_failure(row["quality"], metadata):
        if pending and pending.get("unknown_current"):
            # This placeholder has no declarations yet. Sealing an empty list
            # would let a retry resolve historical paths against today's vault.
            return []
        if proof and proof["source_doc"] == row["id"] and proof["revision"] == row["revision"]:
            wanted = proof["entries"]
    if pending is not None:
        if pending.get("unknown_current"):
            pending = plan(db, row["id"], row["path"], row["revision"], wanted,
                           pending["context"], prior={"entries": []}, historical=True)
        if pending["revision"] == row["revision"] and same_entries(pending["entries"], wanted):
            active = seal(db, pending)
        else:
            # The applied version was edited again before indexing. Keep its
            # exact evidence, without resolving old unconfirmed names today.
            active = seal(db, pending, resolve_new=False)
    # The observation records its original path. A pure move keeps this exact
    # evidence; restore/copy plans above still create their own occurrences.
    if active is None or active["revision"] != row["revision"] or not same_entries(active["entries"], wanted):
        active = seal(db, plan(db, row["id"], row["path"], row["revision"], wanted,
                               "filesystem:" + uuid.uuid4().hex, prior=active))
    db.execute("""INSERT INTO source_binding_head VALUES(?,?,NULL)
        ON CONFLICT(source_doc) DO UPDATE SET observation_id=excluded.observation_id,pending_plan=NULL""",
               (row["id"], active["id"]))
    return [(entry, resolution(db, entry)) for entry in active["entries"]]


def retire(db, doc_id):
    head = db.execute("SELECT pending_plan FROM source_binding_head WHERE source_doc=?", (doc_id,)).fetchone()
    if head and head[0]:
        draft = json.loads(head[0])
        if draft["revision"] is None:
            saved = seal(db, draft, resolve_new=False)
            db.execute("UPDATE source_binding_head SET observation_id=?,pending_plan=NULL WHERE source_doc=?",
                       (saved["id"], doc_id))


def record(db, change_id, doc_id, path, before, after, before_management, after_management,
           *, selected=None, before_selected=None, transition=None):
    from .store import revision

    before_revision = revision(before) if before is not None else None
    before_entries = entries(metadata(db, doc_id, path, before, before_management))
    if before_selected is not None:
        if before_selected.get("plan") and before_selected["plan"]["source_doc"] != doc_id:
            raise unavailable("captured proof belongs to another document")
        before_draft = selected_plan(db, doc_id, path, before_revision, before_entries,
                                     change_id + ":before", before_selected.get("plan"),
                                     raw=before, management=before_management)
    else:
        before_draft = plan(db, doc_id, path, before_revision, before_entries,
                            change_id + ":before", historical=True)
    before_plan = seal(db, before_draft, resolve_new=False)
    after_revision = revision(after) if after is not None else None
    after_entries = entries(metadata(db, doc_id, path, after, after_management))
    if selected is not None:
        after_plan = selected_plan(db, doc_id, path, after_revision, after_entries, change_id + ":after",
                                   selected.get("plan"), raw=after, management=after_management)
    elif transition is not None:
        after_plan = incoming(db, doc_id, path, after_revision, after_entries, transition | {"context": change_id + ":after"},
                              raw=after, management=after_management)
    else:
        prior = current(db, doc_id) if before_revision == after_revision else before_plan
        after_plan = incoming(db, doc_id, path, after_revision, after_entries,
                              {"mode": "continuation", "context": change_id + ":after", "prior": prior})
    after_plan["change_id"] = change_id
    db.execute("INSERT INTO change_source_bindings VALUES(?,?,?)", (change_id, encoded(before_plan), encoded(after_plan)))


def change_plan(db, change_id, side):
    if side not in {"before", "after"}:
        raise ValueError("Invalid source observation side")
    row = db.execute(f"SELECT {side}_plan FROM change_source_bindings WHERE change_id=?", (change_id,)).fetchone()
    return json.loads(row[0]) if row else None


def apply(db, change_id):
    draft = change_plan(db, change_id, "after")
    if draft is None:
        # Prepared journals from schema 9 have bytes but no exact proof.
        row = db.execute("""SELECT c.*,r.document_id,m.after_state FROM changes c
            JOIN change_retention r ON r.change_id=c.id
            LEFT JOIN change_management m ON m.change_id=c.id WHERE c.id=?""", (change_id,)).fetchone()
        if row is None:
            raise unavailable("applied change is missing")
        # The index must receive unknown policy before looking at old bytes.
        draft = {"version": 1, "id": uuid.uuid4().hex, "source_doc": row["document_id"],
                 "path": row["path"], "revision": row["after_hash"], "context": change_id + ":legacy-after",
                 "entries": [], "confirmed": False, "unknown_current": True}
    identity = db.execute("SELECT path FROM document_identities WHERE id=?", (draft["source_doc"],)).fetchone()
    if draft["revision"] is None and identity and identity["path"] not in {None, draft["path"]}:
        # A rename journals both paths. Its old-path deletion is historical,
        # and cannot replace the source observation of the still-live document.
        return
    stage(db, draft)
