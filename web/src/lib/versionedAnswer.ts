import type { components } from "../api/contracts";
import type { MessageInput } from "./turnOutcome";
import { sameAttempt } from "./toolIdentity";

type Answer = components["schemas"]["VersionedFinalAnswerRef"];
type Metadata = components["schemas"]["RuntimeMetadata"];
type Source = NonNullable<Metadata["record"]>["source"];

const object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const id = (value: unknown): value is string => typeof value === "string" && value.length > 0;
const sequence = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;

export function orderedAnswerSequences(value: unknown): value is number[] {
  return Array.isArray(value) && value.every(sequence) && value.every((seq, i) => i === 0 || value[i - 1] < seq);
}

function rootSource(source: unknown): source is Source {
  if (!object(source)) return false;
  switch (source.kind) {
    case "codex":
      return id(source.thread_id) && source.thread_id === source.root_thread_id &&
        id(source.turn_id) && source.turn_id === source.root_turn_id && source.parent_thread_id == null &&
        (source.item_id == null || id(source.item_id)) && (source.phase == null || id(source.phase));
    case "claude":
      return id(source.session_id) && (source.message_id == null || id(source.message_id)) &&
        source.agent_id == null && source.parent_agent_id == null;
    case "acp":
    case "agy_transcript":
      return id(source.session_id) && source.session_id === source.root_session_id &&
        (source.input_group_id == null || id(source.input_group_id)) &&
        source.parent_session_id == null && !("turn_id" in source) &&
        (source.kind !== "agy_transcript" || id(source.record_id));
    default:
      return false;
  }
}

export function isVersionedAnswer(value: unknown): value is Answer {
  return object(value) && value.version === 1 && id(value.attempt_id) &&
    rootSource(value.source) && orderedAnswerSequences(value.message_seqs) &&
    ((value.source.kind !== "acp" && value.source.kind !== "agy_transcript") || id(value.source.input_group_id));
}

// Mirror the saved root selection. A retained Claude message ID narrows the
// session, while ACP and its transcript use the same original input group.
function matchesSource(source: Source, expected: Source): boolean {
  switch (expected.kind) {
    case "codex":
      return source.kind === "codex" && source.thread_id === expected.thread_id && source.turn_id === expected.turn_id;
    case "claude":
      return source.kind === "claude" && source.session_id === expected.session_id &&
        (expected.message_id == null || source.message_id === expected.message_id);
    default:
      return (source.kind === "acp" || source.kind === "agy_transcript") &&
        source.session_id === expected.session_id && source.input_group_id === expected.input_group_id;
  }
}

export function versionedTerminalBinds(outcome: unknown, seq: unknown,
  metadata: Metadata | null | undefined, input: unknown): boolean {
  if (!object(outcome) || !id(outcome.request_id) || !sequence(seq)) return false;
  // Saved HTTP outcomes can omit the operation. WS validates it on the wire.
  const operation = outcome.operation === undefined ? "message" : outcome.operation;
  if ((operation !== "message" && operation !== "compact") ||
      (outcome.status !== "success" && outcome.status !== "failed" && outcome.status !== "interrupted")) return false;
  const context = object(input) ? input.attempt_context : undefined;
  const record = metadata?.record;
  if (record?.version !== 1 || metadata?.native != null || record.work != null || record.observation != null ||
      record.text_purpose != null || metadata?.request_id !== outcome.request_id || !id(metadata.attempt_id) ||
      !object(context) || context.request_id !== metadata.request_id || context.attempt_id !== metadata.attempt_id ||
      !rootSource(record.source)) return false;
  const answer = outcome.final_answer;
  return answer == null || operation === "message" && isVersionedAnswer(answer) &&
    answer.attempt_id === metadata.attempt_id && matchesSource(answer.source, record.source) &&
    answer.message_seqs.every((bodySeq) => bodySeq < seq);
}

export function usesAnswerPromotions(answer: Answer): boolean {
  return answer.message_seqs.length > 0 && (answer.source.kind === "claude" || answer.source.kind === "acp");
}

function isAssistantText(row: MessageInput): boolean {
  return row.role === "assistant" && row.type === "text" && typeof row.content === "string";
}

/** Check a declared text purpose before the display layer can stringify its body. */
export function validVersionedText(row: MessageInput): boolean {
  const record = row.runtime_metadata?.record;
  const purpose = record?.text_purpose;
  return purpose == null || record?.version === 1 &&
    (purpose === "progress" || purpose === "final_answer") && isAssistantText(row);
}

/** Apply proven purposes to the merged window. A body can arrive separately
 * from its terminal, including in a snapshot taken before the original commit. */
export function reconcileVersionedAnswers(rows: MessageInput[], terminals: MessageInput[] = rows): boolean {
  let bySeq: Map<number | undefined, number> | undefined;
  for (const terminal of terminals) {
    if (terminal.type !== "result") continue;
    const outcome = terminal.outcome ?? terminal.content;
    const answer = object(outcome) ? outcome.final_answer : undefined;
    const metadata = terminal.runtime_metadata;
    if (metadata?.record === undefined && !(object(answer) && "version" in answer)) continue;
    if (terminal.role !== "system" || (terminal.outcome === undefined && (!object(outcome) || outcome.kind !== "outcome")) ||
        !versionedTerminalBinds(outcome, terminal.seq, metadata, terminal.tool_input)) return false;
    if (!isVersionedAnswer(answer) || !answer.message_seqs.length) continue;
    const items = new Set<string>();
    bySeq ??= new Map(rows.map((row, index) => [row.seq, index]));
    const canPromote = usesAnswerPromotions(answer);
    for (const seq of answer.message_seqs) {
      const index = bySeq.get(seq);
      if (index === undefined) continue;
      const body = rows[index];
      // An oversized browser placeholder has no usable identity or body.
      if (body.identity_unavailable === true && body.type === "notice" && body.runtime_metadata == null) continue;
      const meta = body.runtime_metadata;
      const record = meta?.record;
      if (!isAssistantText(body) ||
          !meta || meta.native != null || record?.version !== 1 || record.work != null || record.observation != null ||
          !sameAttempt(meta, metadata ?? undefined) || !rootSource(record.source) || !matchesSource(record.source, answer.source) ||
          (record.text_purpose !== "final_answer" && !(canPromote && record.text_purpose === "progress"))) return false;
      if (record.source.kind === "codex") {
        const { item_id, phase } = record.source;
        if (!item_id || phase !== "final_answer" || items.has(item_id)) return false;
        items.add(item_id);
      }
      if (record.text_purpose === "progress") {
        rows[index] = { ...body, runtime_metadata: { ...meta, record: { ...record, text_purpose: "final_answer" } } };
      }
    }
  }
  return true;
}
