#!/usr/bin/env python3
"""Compare chapter retrieval against the frozen v3 substring baseline, privately."""

import argparse
import fcntl
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from statistics import median
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.wiki_eval_corpus import CASES, populate
from server.wiki import protocols
from server.wiki.store import WikiError, WikiStore


@contextmanager
def capture_limit(row: dict[str, Any]) -> Iterator[None]:
    """Keep the rejected sample and continue the evaluation. Other failures propagate."""
    started = time.monotonic()
    try:
        yield
    except WikiError as error:
        if error.status not in (413, 422):
            raise
        row.update(
            status="failed",
            elapsed_seconds=time.monotonic() - started,
            failure={"status": error.status, "message": str(error), "response": error.response},
        )


@contextmanager
def observe_file_reads(tracked: Callable[[Path], bool], record: Callable[[Path, int], None]) -> Iterator[None]:
    """Observe binary read() calls on Path.open handles without pytest."""
    opened = Path.open

    class ObservedFile:
        def __init__(self, path: Path, stream: Any) -> None:
            self.path, self.stream = path, stream

        def __enter__(self) -> Any:
            self.stream.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self.stream.__exit__(*args)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.stream, name)

        def __iter__(self) -> Any:
            return iter(self.stream)

        def read(self, size: int = -1) -> bytes:
            raw = self.stream.read(size)
            if tracked(self.path):
                record(self.path, len(raw))
            return raw

    def open_file(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        stream = opened(path, mode, *args, **kwargs)
        return ObservedFile(path, stream) if mode == "rb" else stream

    Path.open = open_file
    try:
        yield
    finally:
        Path.open = opened


def baseline(rows, query):
    terms = query.lower().split()
    expanded = set(terms)
    for chunk in re.findall(r"[\u3400-\u9fff]+", query):
        for width in (2, 3, 4):
            expanded.update(chunk[i : i + width] for i in range(len(chunk) - width + 1))
    ranked = []
    for row in rows:
        if row["kind"] == "asset":
            continue
        text = row["text"].lower()
        score = sum(
            20 * (term in row["title"].lower())
            + 8 * (term in row["path"].lower())
            + min(text.count(term), 8)
            for term in terms
        )
        score = score * 20 + sum(
            (5 if term in row["title"].lower() else 1)
            for term in expanded
            if term in text
        )
        if score:
            ranked.append((score, row["path"]))
    return [path for _, path in sorted(ranked, key=lambda item: (-item[0], item[1]))]


def baseline_search(store, query):
    """Same operation boundary as search: refresh, rank, page, current metadata."""
    store.refresh()
    with store.connect() as db:
        rows = db.execute("SELECT * FROM documents").fetchall()
    paths = baseline(rows, query)
    by_path = {row["path"]: row for row in rows}
    return {"items": [store.public(by_path[path]) for path in paths[:3]], "paths": paths}


def measure(store, operation, prefix=""):
    reads = []
    metrics = {prefix + "file_reads": reads, prefix + "file_bytes": 0}

    def record(path, size):
        reads.append(path.relative_to(store.root).as_posix())
        metrics[prefix + "file_bytes"] += size

    with observe_file_reads(lambda path: path.is_relative_to(store.root), record):
        began = time.perf_counter()
        result = None
        with capture_limit(metrics):
            result = operation()
        elapsed = (time.perf_counter() - began) * 1000
    return result, elapsed, metrics


def read_sample(store, item, start, length):
    version = None
    if Path(item["path"]).suffix.lower() in {".htm", ".html"}:
        with store.connect() as db:
            row = db.execute("SELECT * FROM documents WHERE id=?", (item["id"],)).fetchone()
            version = store.text_version(row, json.loads(row["metadata"])).get("text_revision")
    read, elapsed, metrics = measure(store, lambda: store.read(
        item["id"], start=start, length=length, expected_revision=item["revision"],
        expected_text_revision=version,
    ))
    metrics.update(path=item["path"], start=start, revision=item["revision"], read_ms=round(elapsed, 3))
    if read is not None:
        metrics["characters"] = len(read["content"])
    return read, metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    corpus_group = parser.add_mutually_exclusive_group()
    corpus_group.add_argument("--vault", type=Path, help="Read a real vault; derived state stays temporary")
    corpus_group.add_argument("--corpus-root", type=Path, help="Read an explicit evaluation corpus directory; derived state stays temporary")
    parser.add_argument("--private-output", type=Path, help="Save real paths/metrics privately with mode 0600")
    parser.add_argument("--cases", type=Path, help="Private JSON list of [query, expected path or null]; diagnostic expectations stay outside Git")
    parser.add_argument("--metadata-state", type=Path, help="Read-only live state used to copy durable identities and managed aliases into temporary evaluation state")
    options = parser.parse_args()
    if options.vault and not options.private_output:
        parser.error("Real-vault evaluation requires --private-output")
    if options.corpus_root and not options.corpus_root.is_dir():
        parser.error(f"--corpus-root is not a directory: {options.corpus_root}")
    with tempfile.TemporaryDirectory(prefix="wiki-search-evaluation-") as temporary, ExitStack() as resources:
        folder = Path(temporary)
        external_root = options.vault or options.corpus_root
        root = external_root.resolve() if external_root else folder / "vault"
        if not external_root:
            root.mkdir()
            populate(root)
        began = time.perf_counter()
        # This ledger is new. Import durable navigation before the first index
        # assigns identities or extracts managed aliases from the current files.
        store = WikiStore(root, folder / "state", str(uuid.uuid4()), create=True, defer_recovery=True)
        resources.callback(store.close)
        metadata_counts = {}
        if options.metadata_state:
            with (options.metadata_state / "vault.lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                source = sqlite3.connect((options.metadata_state / "index.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
                try:
                    if source.execute("SELECT 1 FROM changes WHERE status='prepared' LIMIT 1").fetchone() or protocols.external_pending(options.metadata_state):
                        raise RuntimeError("Evaluation requires a quiescent journal; no live recovery was attempted")
                    with store.connect() as destination:
                        for table, columns in (("document_identities", "id,path,file_key"), ("managed_notes", "path,base_hash,rendered_revision,regions,metadata")):
                            records = source.execute(f"SELECT {columns} FROM {table}").fetchall()
                            destination.executemany(f"INSERT OR REPLACE INTO {table} VALUES({','.join('?' for _ in columns.split(','))})", records)
                            metadata_counts[table] = len(records)
                finally:
                    source.close()
        store.refresh()
        build_ms = (time.perf_counter() - began) * 1000
        target = "Library/Research/vidu_realtime_report/技术报告.md"
        cases = [("数字人研究有哪些结论", target), ("数字人", target), ("Avatar", target), ("实时 Avatar", target), ("Vidu", target), ("那篇 Vidu 论文", target), ("vidu实时报告", target), ("Vidu 技术报告", target), (target, target)] if options.vault else [*CASES, ("超弦拓扑", None)]
        if options.cases:
            cases = json.loads(options.cases.read_text())
            if not isinstance(cases, list) or any(not isinstance(case, list) or len(case) != 2 or not isinstance(case[0], str) or (case[1] is not None and not isinstance(case[1], str)) for case in cases):
                parser.error("--cases must contain [query, expected path or null] pairs")
        results = []
        for query, expected in cases:
            old_times, new_times = [], []
            samples = []
            for iteration in range(5):
                operations = [lambda query=query: baseline_search(store, query), lambda query=query: store.search(query, limit=3)]
                measured = {}
                for index in ((0, 1) if iteration % 2 == 0 else (1, 0)):
                    measured[index] = measure(store, operations[index], ("baseline_", "chapter_")[index])
                    if "failure" in measured[index][2]:
                        break
                if "failure" in measured[index][2]:
                    results.append({"query": query, "expected": expected, "samples": samples,
                                    "failed_sample_ms": measured[index][1],
                                    "operation": ("baseline", "chapter")[index], **measured[index][2]})
                    break
                previous, old_ms, old_reads = measured[0]
                found, new_ms, new_reads = measured[1]
                old_times.append(old_ms)
                new_times.append(new_ms)
                samples.append({
                    "first": "baseline" if iteration % 2 == 0 else "chapter",
                    "baseline_ms": old_ms, "chapter_ms": new_ms,
                    **old_reads, **new_reads,
                })
            if len(samples) < 5:
                continue
            old = previous["paths"]
            paths = [item["path"] for item in found["items"]]
            evidence = []
            for item in found["items"]:
                if item["path"] != expected:
                    continue
                for part in item["sections"]:
                    read, sample = read_sample(store, item, part["start"], part["end"] - part["start"])
                    if read is not None:
                        sample["contains_query"] = query.casefold() in read["content"].casefold()
                    evidence.append({"section": part, **sample})
            results.append(
                {
                    "query": query,
                    "expected": expected,
                    "baseline_top3": old[:3],
                    "chapter_top3": paths,
                    "baseline_rank": old.index(expected) + 1
                    if expected in old
                    else None,
                    "chapter_rank": paths.index(expected) + 1
                    if expected in paths
                    else None,
                    "baseline_ms": round(median(old_times), 3),
                    "chapter_ms": round(median(new_times), 3),
                    **old_reads, **new_reads,
                    "samples": samples,
                    "evidence": evidence,
                    "read_characters": sum(part["characters"] for part in evidence if "characters" in part),
                    "match_mode": found["match_mode"],
                }
            )
        personal = []
        if options.vault:
            offset = 0
            while True:
                page, page_ms, page_reads = measure(store, lambda offset=offset: store.documents(directory="Library/Me", limit=1, offset=offset), "list_")
                if page is None:
                    personal.append({"offset": offset, "list_ms": page_ms, **page_reads})
                    break
                entries = []
                for item in page["items"]:
                    start = 0
                    while start < item["characters"]:
                        read, sample = read_sample(store, item, start, 24000)
                        entries.append(sample)
                        if read is None:
                            break
                        start += len(read["content"])
                        if not read["content"]:
                            raise RuntimeError("Personal evidence read did not advance")
                personal.append({"offset": offset, "total": page["total"], "next_offset": page["next_offset"], "list_ms": round(page_ms, 3), **page_reads, "reads": entries})
                if page["next_offset"] is None:
                    break
                offset = page["next_offset"]
        with store.connect() as db:
            corpus_revisions = {row["path"]: row["revision"] for row in db.execute("SELECT path,revision FROM documents ORDER BY path")}
        corpus_label = (
            "private real vault; temporary derived index"
            if options.vault
            else f"explicit corpus root ({root.name}); temporary derived index"
            if options.corpus_root
            else "synthetic; 8 documents including assets and a long article"
        )
        report = json.dumps(
                {
                    "corpus": corpus_label,
                    "build_ms": round(build_ms, 3),
                    "build_scope": "temporary ledger and observer creation, optional navigation metadata import, and initial indexing; fixture generation excluded",
                    "copied_navigation_metadata": metadata_counts,
                    "corpus_revisions": corpus_revisions,
                    "timing_scope": "median of 5 alternating warm indexed operations: refresh, cached-row query/ranking, pagination and current metadata; per-sample times and file reads retained; top-level file reads are the final sample; evidence read measured separately",
                    "queries": results,
                    "personal_directory": personal,
                    "real_model_behavior_verified": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        if options.private_output:
            target = options.private_output
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
            temp_path = Path(temp_name)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    output.write(report + "\n")
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temp_path, target)
            except BaseException:
                temp_path.unlink(missing_ok=True)
                raise
            print(json.dumps({"saved": str(target), "queries": len(results), "real_model_behavior_verified": False}))
        else:
            print(report)


if __name__ == "__main__":
    main()
