import type { components } from "../api/contracts";
import type { Message } from "../stores/sessionStore";
import type { MessageInput } from "./turnOutcome";
import { sameAttempt, type AttemptIdentity } from "./toolIdentity";

export type RootRange = components["schemas"]["RootTextRange"];
export type RootPreview = components["schemas"]["RootTextPreview"];
export type RootCommit = components["schemas"]["RootTextCommit"];
type Block = Pick<RootRange, "request_id" | "attempt_id" | "block_seq">;

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { ignoreBOM: true, fatal: true });
const count = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
const id = (v: unknown) => typeof v === "string" && v.length > 0;
function isBlock(value: unknown): value is Block {
  const block = value as Partial<Block> | null;
  return !!block && id(block.request_id) && id(block.attempt_id) && count(block.block_seq);
}

export function isRootCommit(value: unknown): value is RootCommit {
  return isBlock(value) && "committed_seq" in value && count(value.committed_seq);
}

export function isRootRange(value: unknown): value is RootRange {
  const span = value as Partial<RootRange>;
  return isBlock(value) && count(span.start) && count(span.end) && count(span.prefix_bytes) &&
    span.end > span.start && span.prefix_bytes <= span.end - span.start &&
    span.truncated === (span.prefix_bytes < span.end - span.start);
}

export function validRootContent(content: unknown, span: RootRange): content is string {
  return typeof content === "string" && (!span.truncated || content.endsWith("…")) &&
    encoder.encode(content).length === span.prefix_bytes + (span.truncated ? 3 : 0);
}

export function isRootPreview(value: unknown): value is RootPreview {
  const preview = value as Partial<RootPreview> | null;
  return isRootRange(preview?.root_text) && preview.root_text.start === 0 &&
    validRootContent(preview.content, preview.root_text);
}

export function sameBlock(a?: Block | null, b?: Block | null) {
  return !!a && !!b && a.block_seq === b.block_seq && sameAttempt(a, b);
}

export function rootSourceMatches(metadata: Message["runtime_metadata"], block: Block) {
  const record = metadata?.record;
  const source = record?.source;
  return sameAttempt(metadata ?? undefined, block) && record?.version === 1 && !record.work && !record.observation &&
    metadata?.native == null && metadata?.tool_call_id == null && metadata?.receipt == null &&
    source?.kind === "acp" && id(source.session_id) && source.session_id === source.root_session_id &&
    id(source.input_group_id) && source.parent_session_id == null;
}

export function validRootPlaceholder(sessionId: string | undefined, seq: unknown, ref: unknown, span: RootRange) {
  return !!sessionId && count(seq) && ref === `/api/sessions/${encodeURIComponent(sessionId)}/messages/${seq}` &&
    isRootRange(span) && span.start === 0 && span.prefix_bytes === 0;
}

export function validRootRow(row: MessageInput, sessionId: string) {
  const span = row.root_text;
  if (span && row.identity_unavailable) {
    return row.type === "notice" && row.role === "assistant" && row.body_state === "preview" &&
      row.runtime_metadata == null && validRootPlaceholder(sessionId, row.seq, row.detail_ref, span);
  }
  return span == null || isRootRange(span) && span.start === 0 && count(row.seq) &&
    row.type === "text" && row.role === "assistant" && rootSourceMatches(row.runtime_metadata, span) &&
    (row.runtime_metadata?.record?.text_purpose === "progress" || row.runtime_metadata?.record?.text_purpose === "final_answer") &&
    row.tool_input?.root_block_seq === span.block_seq && !row.tool_input.acp_session_message &&
    validRootContent(row.content, span) && (!span.truncated || row.body_state === "preview");
}

/** Only a continuous, byte-aligned extension may advance the prefix. */
export function extendRootPrefix(prefix: string, received: number, { root_text: span, content }: RootPreview) {
  if (span.start > received || span.start + span.prefix_bytes <= received) return prefix;
  const incoming = span.truncated ? content.slice(0, -1) : content;
  if (span.start === received) return prefix + incoming;
  if (!span.start) return incoming.startsWith(prefix) ? incoming : prefix;
  const bytes = encoder.encode(incoming);
  const overlap = received - span.start;
  // The overlap must end on a scalar boundary on both sides.
  if ((bytes[overlap] & 0xc0) === 0x80 || !prefix.endsWith(decoder.decode(bytes.subarray(0, overlap)))) return prefix;
  return prefix + decoder.decode(bytes.subarray(overlap));
}

export interface StreamingRoot {
  content: string;
  attempt?: AttemptIdentity;
  root_text?: RootRange;
  recovered?: boolean;
  requestedGap?: boolean;
  capped?: boolean;
}

/** A commit closes the live block, but its projection can be shorter than
 * the verified text already in this view. Keep the row's own detail link. */
export function keepRootPrefix(row: Message, previous?: Message | StreamingRoot): Message {
  const span = row.root_text;
  // A delivery notice carries no original bytes. Never use its explanation
  // as the prefix of the saved text, including on a cold open.
  if (row.identity_unavailable && span?.prefix_bytes === 0) row = { ...row, content: "…" };
  const old = previous?.root_text;
  if (!span || !old || !previous?.content || !sameBlock(span, old) || old.end > span.end ||
      !span.truncated || old.prefix_bytes <= span.prefix_bytes || old.prefix_bytes > span.end) return row;
  const prefix = old.truncated ? previous.content.slice(0, -1) : previous.content;
  if (!prefix.startsWith(row.content!.slice(0, -1))) return row;
  const truncated = old.prefix_bytes < span.end;
  return { ...row, content: prefix + (truncated ? "…" : ""),
    root_text: { ...span, prefix_bytes: old.prefix_bytes, truncated } };
}
