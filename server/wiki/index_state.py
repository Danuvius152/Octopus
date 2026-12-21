"""One transaction-local readiness predicate for reads and maintenance."""

DOCUMENT_ERROR = "quality='error' OR json_extract(metadata, '$.frontmatter_error') IS NOT NULL"


def maintenance_blockers(db, identifiers):
    """Only current source occurrences extend a target's health boundary."""
    if not identifiers:
        return set()
    requested = ",".join("(?)" for _ in identifiers)
    return {row[0] for row in db.execute(f"""WITH RECURSIVE
        requested(doc) AS (VALUES {requested}),
        dependencies(root,doc) AS (
            SELECT doc,doc FROM requested UNION
            SELECT prior.root,b.target_doc FROM dependencies prior
            JOIN source_binding_head h ON h.source_doc=prior.doc
            JOIN source_binding_observations o ON o.id=h.observation_id
            JOIN json_each(o.occurrences) occurrence
            JOIN source_bindings b ON b.id=json_extract(occurrence.value,'$.binding_id')
            WHERE b.policy='bound')
        SELECT DISTINCT dependency.root FROM dependencies dependency
        LEFT JOIN documents d ON d.id=dependency.doc
        WHERE d.id IS NULL OR d.quality='error' OR length(d.text)=0
          OR json_extract(d.metadata,'$.frontmatter_error') IS NOT NULL""", tuple(identifiers))}


def summary(db, observed_pending):
    index = db.execute("SELECT * FROM index_state WHERE singleton=1").fetchone()
    stream = db.execute("SELECT * FROM filesystem_state WHERE singleton=1").fetchone()
    diagnostics = {"vault:index": index["error"]} if index["error"] else {}
    durable_error = None
    if stream:
        durable_error = stream["uncertain"] or (
            "Filesystem reception is incomplete; durable receipt required" if stream["armed_epoch"] else None
        )
    from . import recovery_state

    recovery = recovery_state.active(db)
    if recovery is not None:
        durable_error = "Filesystem recovery is unfinished: " + recovery["phase"]
    if durable_error:
        diagnostics["vault:recovery" if recovery is not None else "vault:filesystem"] = durable_error
    pending = max(int(observed_pending), stream["received_seq"] - stream["applied_seq"] if stream else 0,
                  int(bool(durable_error)))
    catalog = db.execute("SELECT pending FROM catalog_state WHERE singleton=1").fetchone()
    pending = max(pending, catalog[0] if catalog else 0)
    errors = db.execute(f"SELECT count(*) FROM documents WHERE {DOCUMENT_ERROR}").fetchone()[0]
    return {
        "index_epoch": index["epoch"], "index_checked_at": index["checked_at"],
        "pending_changes": pending, "index_error_count": errors + len(diagnostics),
        "index_status": "unavailable" if diagnostics else "updating" if pending else "partial" if errors else "ready",
        "index_diagnostics": diagnostics,
    }


def document_error(metadata):
    # Resource failures retain the last indexed metadata. Its YAML warning
    # describes the previous bytes, not the current oversized original.
    if metadata.get("resource_error"):
        return metadata["error"]
    return metadata.get("frontmatter_error") or metadata.get("error", "Extraction failed")


def error_page(store, user_id, limit, cursor):
    """Read the error count, cursor inputs and requested rows from one snapshot."""
    import json

    from ..mcp_result import too_large
    from .model_response import ResponseTooLarge, page
    from .retrieval import continuation, pagination
    from .store import WikiError

    if type(limit) is not int or not 1 <= limit <= 100:
        raise WikiError("Invalid index error page size", 422)
    with store.connect() as db:
        db.execute("BEGIN")
        state = summary(db, store.events.needs_reconciliation)
        diagnostics = state.pop("index_diagnostics")
        total = state["index_error_count"]
        filters = {"query": "index-errors", "account": user_id, "vault": store.vault_id,
                   "registration": store.registration_generation, "diagnostics": diagnostics}
        try:
            offset, epoch, fingerprint = pagination(store, cursor, 0, filters, db=db)
            if cursor is not None and not 0 < offset < total:
                raise WikiError("Invalid index error offset", 422)
        except WikiError as exc:
            raise WikiError("Invalid or stale index error cursor. Restart from the first page.", 409) from exc

        # Vault errors have an empty path and precede all document paths.
        items = [{"id": key, "path": "", "error": diagnostics[key]}
                 for key in sorted(diagnostics)[offset:offset + limit]]
        if len(items) < limit and total > len(diagnostics):
            rows = db.execute(f"""SELECT id,path,metadata FROM documents WHERE {DOCUMENT_ERROR}
                                  ORDER BY path,id LIMIT ? OFFSET ?""",
                              (limit - len(items), max(0, offset - len(diagnostics))))
            for row in rows:
                metadata = json.loads(row["metadata"])
                item = {"id": row["id"], "path": row["path"], "error": document_error(metadata)}
                if metadata.get("resource_error"):
                    item["resource_error"] = metadata["resource_error"]
                items.append(item)

    state.update(vault_id=store.vault_id, registration_generation=store.registration_generation,
                 coverage_unknown=bool(diagnostics or state["pending_changes"]))

    def next_cursor(following):
        return continuation(following, epoch, fingerprint)

    try:
        return page(items, state, offset, total, next_cursor)
    except ResponseTooLarge:
        # Never advance over an oversized row. Keep the exact locator even
        # when the explanation must be shortened or omitted entirely.
        if items:
            first = items[0]
            for length in (160, 0):
                if len(first["error"]) <= length:
                    continue
                sample = first | {"error": first["error"][:length], "error_truncated": True}
                try:
                    return page([sample], state, offset, total, next_cursor)
                except ResponseTooLarge:
                    continue
        refusal = too_large(hint="Index error list incomplete. Report unknown coverage. Do not retry this page.")
        raise WikiError("Minimum index error locator exceeds the model response limit", 413, response=refusal) from None
