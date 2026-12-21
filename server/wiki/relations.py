"""Plan managed citations and body links separately for both article writers."""

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from . import format, portable_metadata, resolver
from .links import source_span
from .maintenance_contract import digest
from .references import path_uri, uri_reference
from .sections import region
from .store import WikiError


@dataclass
class Plan:
    sources: list
    metadata: dict
    yaml_sources: list | None
    additions: list
    warnings: dict


def ownership(metadata):
    if "source_ownership" not in metadata:
        return None
    proof = metadata["source_ownership"]
    if (not isinstance(proof, dict) or not isinstance(proof.get("digest"), str)
            or not re.fullmatch("[a-f0-9]{64}", proof["digest"])
            or not isinstance(proof.get("roles"), list)
            or any(role not in ("sources", "relations", "relations+sources", "retained") for role in proof["roles"])):
        raise WikiError("Invalid Wiki source ownership evidence. Original retained", 503)
    return proof


def _key(ref):
    return ref.get("doc"), ref.get("revision"), ref.get("location")


def _merge(previous, bindings, roles, requested):
    """Only new inputs coalesce. Preserve historical duplicates and their order."""
    refs, owners, seen = [], [], {}
    for index, (ref, role) in enumerate(zip(previous, roles, strict=True)):
        if role != "retained":
            remaining = set(role.split("+")) - requested.keys()
            if not remaining:
                continue
            role = "+".join(sorted(remaining))
        if index < len(bindings) and bindings[index].get("doc"):
            seen[_key(bindings[index])] = len(refs)
        refs.append(ref)
        owners.append(role)
    for field, entries in requested.items():
        for ref in entries:
            key = _key(ref)
            if key not in seen:
                seen[key] = len(refs)
                refs.append(ref)
                owners.append(field)
            else:
                index = seen[key]
                if owners[index] != "retained":
                    owners[index] = "+".join(sorted({*owners[index].split("+"), field}))
    return refs, owners


def _body(store, document, text, prior, linked, relations, modern, limitations):
    for part in prior:
        if text.count(part["raw"]) != 1:
            raise WikiError("Cannot verify ownership of the edited relation section. Original preserved", 409)
        text = text.replace(part["raw"], "", 1)
    body = format.parse(text)
    if any(part["title"] in {"关联", "相关笔记"} for part in body.sections):
        limitations.append("Unmanaged related-note sections were preserved.")
    parent = PurePosixPath(document["path"]).parent.as_posix()
    existing = set()
    lines = {}
    with store.connect() as db:
        for token in body.tokens:
            inputs = token.meta.get("local_reference_inputs", [])
            if token.type != "inline" or not inputs:
                continue
            match = re.fullmatch(r"(?:\[\[[^\n]+?\]\]|\[[^\n]*?\]\([^\n]+?\))\s*[:：]\s*(.+)", token.content.strip())
            if not match:
                continue
            kind, value = inputs[0]
            reference = uri_reference(value, kind, wiki=kind == "wikilink")
            resolved = resolver.resolve(db, reference, parent, source_doc=document["id"])
            if resolved.status == "resolved":
                existing.add((resolved.target, match[1].strip()))
        for ref, relation in zip(linked, relations, strict=True):
            target = db.execute("SELECT text FROM documents WHERE id=?", (ref["doc"],)).fetchone()
            if not target or source_span(target["text"], ref["location"]) is None:
                raise WikiError("A relation needs an existing line, heading or block locator", 422)
            explanation = relation["explanation"].strip()
            if not explanation:
                raise WikiError("A relation needs a concrete explanation", 422)
            line = f"[[{path_uri(ref['path'])}]]：{explanation}"
            if (ref["doc"], explanation) not in existing:
                lines[ref["doc"], explanation] = "- " + line
    if not lines:
        return []
    header = "## 相关笔记" if modern else "## 关联"
    part = region("relations", header + "\n\n" + "\n".join(lines.values()), {})
    if "\r\n" in text:
        part["raw"] = part["raw"].replace("\n", "\r\n")
    return [part]


def plan(curation, document, text, owned, sources, relations, task, *, modern):
    from .tasks import tasks

    stored = json.loads(owned["metadata"]) if owned else {}
    metadata = {name: stored[name] for name in ("sources", "source_ownership") if name in stored}
    prior = [part for part in json.loads(owned["regions"]) if part["role"] == "relations"] if owned else []
    if sources is None and relations is None:
        return Plan(document["metadata"].get("sources", []), metadata, None, prior, {})
    for ref in (sources or []) + (relations or []):
        tasks.require_source_read(task, curation.store, ref)
    requested = {}
    if sources is not None:
        requested["sources"] = curation.sources(sources)
    if relations is not None:
        requested["relations"] = curation.sources(relations)
    parsed = format.parse(text)
    try:
        portable = portable_metadata.from_document(parsed)
    except (ValueError, TypeError, RecursionError) as error:
        raise WikiError("Review invalid portable metadata before replacing sources", 422) from error
    native = parsed.metadata(portable).get("sources", portable.get("sources", []))
    if "sources" in parsed.fields and parsed.fields["sources"] != native:
        raise WikiError("Cannot isolate the original source list. Review the frontmatter before replacing sources", 422)
    previous = metadata.get("sources", native)
    proof = ownership(metadata)
    roles = ["retained"] * len(previous)
    if proof and len(proof["roles"]) == len(previous) and proof["digest"] == digest([native, previous, proof["roles"]]):
        roles = proof["roles"]
    elif "sources" in metadata and any(ref not in previous for ref in native):
        raise WikiError("Native and managed sources diverged. Review both lists before replacing sources", 409)
    # Self-links may explain the note but cannot pin its own previous revision.
    external = {field: [ref for ref in entries if ref["doc"] != document["id"]]
                for field, entries in requested.items()}
    refs, owners = _merge(previous, document["metadata"].get("source_refs", []), roles, external)
    limitations = []
    if "retained" in roles:
        limitations.append("Unattributed source entries were preserved, including any historical duplicates.")
    additions = prior if relations is None else _body(
        curation.store, document, text, prior, requested["relations"], relations, modern, limitations)
    warnings = {"limitations": limitations} if limitations else {}
    if refs == previous and roles == owners:
        # Do not re-emit a native list or mask it with a managed copy merely
        # because a body link happens to cite the same evidence.
        return Plan(refs, metadata, None, additions, warnings)
    # Continue editing a framework-written YAML list across writer switches.
    # Legacy notes keep their original frontmatter.
    yaml = modern or bool(proof and "sources" not in metadata)
    metadata = {} if yaml else {"sources": refs}
    if any(role != "retained" for role in owners):
        metadata["source_ownership"] = {"roles": owners, "digest": digest([refs if yaml else native, refs, owners])}
    return Plan(refs, metadata, refs if yaml else None, additions, warnings)
