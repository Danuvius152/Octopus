import { useMemo, useState, type ReactNode } from "react";
import type { SavedChange } from "./toolResultPresentation";

const pageSize = 60;
const lineLimit = 4096;
const textLimit = 256 * 1024;

function Pages({ count, size, children }: {
  count: number; size: number; children: (start: number, end: number) => ReactNode;
}) {
  const [offset, setOffset] = useState(0);
  const start = offset >= count ? 0 : offset;
  const end = Math.min(count, start + size);
  return <>
    {children(start, end)}
    {count > size && <div className="flex gap-3 p-1">
      <button type="button" disabled={!start} onClick={() => setOffset(start - size)}>Previous section</button>
      <span>{start + 1}–{end} of {count}</span>
      <button type="button" disabled={end >= count} onClick={() => setOffset(end)}>Next section</button>
    </div>}
  </>;
}

function SavedText({ text }: { text: string }) {
  // Bound even one very long line and runs of empty lines.
  const boundary = (offset: number) => (text.codePointAt(offset - 1) ?? 0) > 0xffff ? offset - 1 : offset;
  return <Pages count={text.length} size={lineLimit}>{(start, end) => {
    const lines = text.slice(boundary(start), boundary(end)).split("\n");
    return <Pages key={start} count={lines.length} size={pageSize}>{(a, b) =>
      <pre className="whitespace-pre-wrap break-words">{lines.slice(a, b).join("\n")}</pre>}</Pages>;
  }}</Pages>;
}

type Line = { kind: "-" | "+" | " " | "…"; text: string };

function compare(oldText: string, newText: string): Line[] | undefined {
  if (oldText.length + newText.length > textLimit) return;
  const before = oldText ? oldText.split("\n") : [];
  const after = newText ? newText.split("\n") : [];
  if (before.length + after.length > 20000 ||
      before.some(line => line.length > lineLimit) || after.some(line => line.length > lineLimit)) return;
  let first = 0, m = before.length, n = after.length;
  while (first < m && first < n && before[first] === after[first]) first++;
  while (m > first && n > first && before[m - 1] === after[n - 1]) { m--; n--; }
  // Only the unmatched interior needs a longest common subsequence table.
  const width = n - first + 1;
  const cells = (m - first + 1) * width;
  if (cells > 250000) return;
  const lengths = new Uint16Array(cells);
  const at = (i: number, j: number) => (i - first) * width + j - first;
  for (let i = m - 1; i >= first; i--) for (let j = n - 1; j >= first; j--) {
    lengths[at(i, j)] = before[i] === after[j] ? lengths[at(i + 1, j + 1)] + 1
      : Math.max(lengths[at(i + 1, j)], lengths[at(i, j + 1)]);
  }
  const lines: Line[] = [];
  function context(start: number, end: number) {
    for (let i = start; i < end; i++) {
      if (i === start + 3 && end - i > 3) {
        lines.push({ kind: "…", text: (end - i - 3) + " unchanged lines" });
        i = end - 3;
      }
      lines.push({ kind: " ", text: before[i] });
    }
  }
  context(0, first);
  let i = first, j = first;
  while (i < m || j < n) {
    if (i < m && j < n && before[i] === after[j]) {
      const start = i;
      while (i < m && j < n && before[i] === after[j]) { i++; j++; }
      context(start, i);
    } else if (j === n || i < m && lengths[at(i + 1, j)] >= lengths[at(i, j + 1)]) {
      lines.push({ kind: "-", text: before[i++] });
    } else lines.push({ kind: "+", text: after[j++] });
  }
  context(m, before.length);
  return lines;
}

function FileChange({ change: { path, oldText, newText } }: { change: SavedChange }) {
  const lines = useMemo(() => typeof oldText === "string" ? compare(oldText, newText) : undefined, [oldText, newText]);
  return <section className="border-t py-2">
    <h4 className="font-semibold break-all">{path}</h4>
    {lines ? <Pages count={lines.length} size={pageSize}>{(a, b) =>
      lines.slice(a, b).map(({ kind, text }, i) => <pre key={i} className={`whitespace-pre-wrap break-words ${
        kind === "-" ? "bg-red-50 text-red-900" : kind === "+" ? "bg-green-50 text-green-900" : "text-muted-foreground"
      }`}>{kind} {text}</pre>)}</Pages> : <>
      {typeof oldText !== "string" ? <p>Original unavailable · saved new text</p> : <>
        <p>Large change · saved original</p><SavedText text={oldText} /><p>Saved new text</p>
      </>}
      <SavedText text={newText} />
    </>}
  </section>;
}

export function SavedChanges({ changes, conflict }: { changes: SavedChange[]; conflict: boolean }) {
  return <div className="tool-detail px-4 py-2 text-xs font-mono max-h-96 overflow-auto">
    {conflict && <p className="text-amber-800">Conflicting paths reported. Check the saved file names.</p>}
    <Pages count={changes.length} size={4}>{(a, b) =>
      changes.slice(a, b).map((change, i) => <FileChange key={a + i} change={change} />)}</Pages>
  </div>;
}
