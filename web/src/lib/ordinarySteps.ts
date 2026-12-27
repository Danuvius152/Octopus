import type { Message } from "../stores/sessionStore";
import { nativeToolItem, readRuntimeMetadata } from "./toolIdentity";
import { consistentVersionedTools, isVersionedToolOpening, validVersionedTool, versionedToolOrigin } from "./versionedTool";

type Action = "Read" | "Searched" | "Listed" | "Explored" | "Ran";
interface StepGroup {
  id: string;
  summary: string;
  members: Message[];
}
export type TranscriptRow = Message & { group?: StepGroup };
interface GroupedSteps {
  rows: TranscriptRow[];
  positions: Map<number, { group: StepGroup; offset: number }>;
}

function fields(value: unknown) {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

const separateAcp = new Set(["ACP tool", "call_mcp_tool", "run_command", "command_status",
  "edit_file", "write_file", "update_steps", "run_subagent", "invoke_subagent"]);

function hasDiff(value: unknown) {
  return Array.isArray(value) && value.some(block => fields(block)?.type === "diff");
}

function acpAction(call: Message, result: Message): Action | undefined {
  const name = call.tool_name;
  const end = fields(result.tool_input?._acp);
  if (!name?.trim() || separateAcp.has(name) || name.startsWith("mcp__") || name.endsWith("…") ||
      result.tool_patch_omitted?.includes("name") || result.tool_preview_omitted?.includes("tool_input") ||
      end?.version !== 1 || end.status !== "completed" || hasDiff(result.tool_content)) return;
  for (const row of call.tool_records ?? []) {
    const meta = fields(row.tool_input?._acp);
    // The browser may drop a whole oversized _acp descriptor independently
    // of the patch body. A content omission can then conceal a late diff.
    if (row.type === "tool_patch" && row.body_state === "preview" &&
        (meta?.version !== 1 || meta.kind !== "read" && meta.kind !== "search")) return;
    if (row.runtime_metadata?.record?.source.kind !== "acp" || row.tool_preview_omitted?.includes("tool_input") ||
        row.tool_patch_omitted?.includes("name") ||
        row.tool_name && row.tool_name !== "ACP tool" && row.tool_name !== name ||
        row.tool_patch?.name !== undefined && row.tool_patch.name !== name ||
        meta && (meta.kind != null && meta.kind !== "read" && meta.kind !== "search" ||
        hasDiff(meta.content) || meta.status === "failed" || meta.status === "cancelled" || meta.status === "interrupted") ||
        hasDiff(row.tool_patch?.content)) return;
  }
  return end.kind === "read" ? "Read" : end.kind === "search" ? "Searched" : undefined;
}

function uncertain(row: Message) {
  return row.identity_unavailable || row.is_error || row.tool_context_deferred || row.tool_receipt_deferred ||
    row.runtime_metadata?.receipt || row.acp_subagent_invocation || row.attachments?.length;
}

const claudeActions = new Map<string, Action>([["Read", "Read"], ["Glob", "Listed"], ["Grep", "Searched"]]);

/** Recognize the same action on a projected opening and its saved output. */
export function isAcpReadOrSearch(message: Message) {
  const kind = fields((message.tool_output_message ?? message).tool_input?._acp)?.kind;
  const name = message.tool_name;
  return message.runtime_metadata?.record?.source.kind === "acp" && (kind === "read" || kind === "search") &&
    !!name && !separateAcp.has(name) && !name.startsWith("mcp__") && !hasDiff(message.tool_content);
}

export function ordinaryEngine(call: Message) {
  if (call.type !== "tool_use" && call.type !== "tool_result" || call.helper_activity || call.helper_cards?.length ||
      call.acp_subagent_invocation || call.identity_unavailable || call.runtime_metadata?.receipt ||
      call.tool_output_message?.runtime_metadata?.receipt || call.tool_output_message?.tool_receipt_deferred) return;
  const meta = readRuntimeMetadata(call.runtime_metadata);
  const source = meta?.record?.source;
  if (!meta?.tool_call_id || meta.record?.work) return;
  if (source?.kind === "acp") {
    if (isAcpReadOrSearch(call)) return "acp";
  } else if (meta.native || source?.kind === "codex") {
    const kind = fields((call.tool_output_message ?? call).tool_input?.native_item)?.type;
    if ((call.tool_name === "Bash" || call.type === "tool_result" && kind === "commandExecution") &&
        (kind == null || kind === "commandExecution")) return "codex";
  } else if (source?.kind === "claude" &&
      (claudeActions.has(call.tool_name ?? "") || call.tool_name === "Bash" ||
       call.type === "tool_result" && call.tool_name === "ACP tool")) return "claude";
}

// Legacy pairs keep the original receipt mount if the opener arrived later.
export function stepKey(message: Message) {
  const call = versionedToolOrigin(message.runtime_metadata);
  return call ? `tool:${call}` : `message:${message.tool_result_anchor ?? message.seq}`;
}

function commandAction(actions: unknown): Action {
  if (!Array.isArray(actions) || !actions.length) return "Ran";
  const kinds = new Set(actions.map(action => fields(action)?.type));
  for (const kind of kinds) if (kind !== "read" && kind !== "search" && kind !== "listFiles") return "Ran";
  if (kinds.size > 1) return "Explored";
  return kinds.has("read") ? "Read" : kinds.has("search") ? "Searched" : "Listed";
}

function classify(call: Message): { scope: string; action: Action } | undefined {
  const result = call.tool_output_message;
  const meta = readRuntimeMetadata(call.runtime_metadata);
  const engine = ordinaryEngine(call);
  if (!engine || !meta || !result || result.is_error !== false || call.role !== "assistant" || result.role !== "tool" ||
      uncertain(call) || uncertain(result) || call.session_id && result.session_id && call.session_id !== result.session_id) return;
  const records = call.tool_records;
  if (meta.record && (!records || !records.some(isVersionedToolOpening) ||
      records.some(row => uncertain(row) || !validVersionedTool(row) ||
        row.tool_context_reference && (isVersionedToolOpening(row) || row.type === "tool_result")) ||
      !consistentVersionedTools(records))) return;
  const source = meta.record?.source;
  const scope = [call.session_id, meta.request_id, meta.attempt_id, source?.kind ?? engine];
  if (source?.kind === "acp") {
    const action = acpAction(call, result);
    if (action) return { action, scope: JSON.stringify([...scope, source.root_session_id, source.session_id,
      source.input_group_id, source.connection_generation, source.child_work_segment]) };
  } else if (result.tool_name && result.tool_name !== call.tool_name) return;
  else if (source?.kind === "claude") {
    const action = claudeActions.get(call.tool_name!);
    if (action && !call.tool_input?._acp && !result.tool_input?._acp) return {
      action, scope: JSON.stringify([...scope, source.session_id]),
    };
  } else if (engine === "codex") {
    const origin = meta.native ?? (source?.kind === "codex" ? source : undefined);
    const item = fields(result.tool_input?.native_item);
    const opening = nativeToolItem(call);
    if (!origin?.item_id || origin.thread_id !== origin.root_thread_id || origin.turn_id !== origin.root_turn_id ||
        origin.parent_thread_id || call.tool_input?.native_item && opening?.type !== "commandExecution" ||
        opening?.source === "userShell" || item?.type !== "commandExecution" || item.id !== origin.item_id ||
        item.source != null && item.source !== "agent" && item.source !== "unifiedExecStartup" && item.source !== "unifiedExecInteraction" ||
        item.status !== "completed" || item.exitCode !== 0 || item.error != null || item.savedPath || item.changes) return;
    return { action: commandAction(item.commandActions),
      scope: JSON.stringify([...scope, origin.thread_id, origin.turn_id]) };
  }
}

function summarize(counts: Map<Action, number>, size: number) {
  if (counts.size > 3) return `${size} tool calls`;
  return Array.from(counts, ([action, n]) => action === "Ran" ? `Ran ${n} command${n === 1 ? "" : "s"}` :
    `${action} ${n}`).join(" · ");
}

/** Only the saved window proves adjacency. Attached context may supply a missing
 * opener for display, but cannot rule out intervening text or questions. */
export function groupOrdinarySteps(projected: Message[], saved: Message[], prior?: GroupedSteps): GroupedSteps {
  // A visible append can move back to its message anchor during ACP projection.
  const boundaries = new Set<number>();
  for (const row of projected) {
    for (const part of row.acpMessageParts ?? []) if (part.seq !== undefined) boundaries.add(part.seq);
  }
  const coverage = new Map<number, number>();
  let previous: number | undefined;
  let segment = 0;
  for (const { seq } of saved) {
    if (previous === undefined || seq !== previous + 1 || boundaries.has(seq)) segment++;
    if (seq !== undefined) coverage.set(seq, segment);
    previous = seq;
  }
  const rows: TranscriptRow[] = [];
  const positions: GroupedSteps["positions"] = new Map();
  let scope: string | undefined;
  let run: Message[] = [];
  const counts = new Map<Action, number>();
  function flush() {
    if (run.length < 2) rows.push(...run);
    else {
      // A prepended page can extend the front of the run. Only the fragment
      // still containing the original anchor may inherit that header mount.
      const anchor = prior && run.find(member => prior.positions.get(member.seq!)?.group.id === stepKey(member));
      const group = { id: stepKey(anchor ?? run[0]),
        members: run, summary: summarize(counts, run.length) };
      rows.push({ role: "system", type: "step_group", group });
      run.forEach((member, offset) => {
        const position = { group, offset };
        for (const row of member.tool_records ?? [member, member.tool_output_message!]) positions.set(row.seq!, position);
      });
    }
    run = [];
    counts.clear();
  }
  for (const row of projected) {
    const part = row.seq !== undefined ? coverage.get(row.seq) : undefined;
    const step = part !== undefined && row.tool_output_message?.seq !== undefined &&
      coverage.get(row.tool_output_message.seq) === part &&
      !row.tool_records?.some(record => record.seq === undefined || coverage.get(record.seq) !== part)
      ? classify(row) : undefined;
    const next = step && part + step.scope;
    if (next !== scope) flush();
    scope = next;
    if (!step) rows.push(row);
    else {
      run.push(row);
      counts.set(step.action, (counts.get(step.action) ?? 0) + 1);
    }
  }
  flush();
  return { rows, positions };
}

export function flattenTranscriptRows(grouped: GroupedSteps, expanded: ReadonlySet<string>): TranscriptRow[] {
  if (!expanded.size) return grouped.rows;
  return grouped.rows.flatMap(row => row.group && expanded.has(row.group.id) ? [row, ...row.group.members] : [row]);
}
