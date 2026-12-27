import type { Message, useSessionStore } from "../stores/sessionStore";
import { effectiveToolInput } from "../lib/messagePresentation";
import { isAcpReadOrSearch } from "../lib/ordinarySteps";
import { nativeToolItem, projectToolCall, readRuntimeMetadata } from "../lib/toolIdentity";

export const toolResultCardClass = "msg msg-tool-result rounded-lg border overflow-hidden";
export const toolResultHeaderClass = "tool-header w-full flex items-center gap-2 px-3 py-2 pr-12 text-left text-sm";
export const toolResultIconClass = "tool-icon text-muted-foreground size-[14px] shrink-0";
export const toolResultLabelClass = "tool-result-label text-xs font-semibold uppercase tracking-wider shrink-0 max-w-[calc(100%_-_2rem)] [overflow-wrap:anywhere]";
export const toolResultPreviewClass = "tool-preview truncate text-xs text-muted-foreground font-mono";
export const toolDetailClass = "tool-detail border-t px-4 py-2.5 text-xs font-mono whitespace-pre-wrap break-words max-h-80 overflow-y-auto";
const previewLength = 120;
const nativeResultPreviews = new WeakMap<Message, string>();

/** Legacy cards require a matching opener. Versioned receipts stand on their own. */
export function taskReceipt(message: Message, messages?: Message[]) {
  const versioned = !!message.runtime_metadata?.record;
  const name = message.type === "tool_use" ? message.tool_name : undefined;
  if (!versioned && name !== "mcp__bg__run" && name !== "mcp__ask_agent__ask") return;
  const { receipt } = projectToolCall(message, messages);
  if (versioned || (receipt?.kind === "bg" && name === "mcp__bg__run") ||
      (receipt?.kind === "delegation" && name === "mcp__ask_agent__ask")) return receipt;
}

/** Receipt identity owns the reader. A missing summary only changes the heading. */
export function taskRecordMode(message: Message, sid: string, state: ReturnType<typeof useSessionStore.getState>) {
  const receipt = taskReceipt(message, state.messages[sid]);
  if (receipt?.kind === "bg") {
    return !state.bgTaskReadFailures[sid]?.has(receipt.task_id) &&
      state.bgTasks[sid]?.some(task => task.id === receipt.task_id) ? "receipt" : "task-start";
  }
  if (receipt?.kind === "delegation") {
    return state.delegations[sid]?.some(round => round.delegation_id === receipt.delegation_id &&
      round.work_id === receipt.work_id) ? "receipt" : "task-start";
  }
  return "original";
}

function record(value: unknown): Record<string, unknown> | undefined {
  if (value && typeof value === "object" && !Array.isArray(value)) return value as Record<string, unknown>;
}

function commandExitCode(value: unknown) {
  return typeof value === "number" && Number.isSafeInteger(value) ? value : undefined;
}

function acpCommand(message: Message, kind: ReturnType<typeof acpToolKind>) {
  const fields = kind === "command" ? record(message.tool_raw_output) : undefined;
  return fields && ("output" in fields || "exit_code" in fields) ? fields : undefined;
}

/** Compact labels use producer names and settlement facts, never raw arguments. */
export function shortToolAction(call: Message) {
  const result = call.tool_output_message ?? (call.type === "tool_result" ? call : undefined);
  const item = result && nativeToolItem(result);
  const current = result ?? call;
  const acp = current.runtime_metadata?.record?.source.kind === "acp" ? record(current.tool_input?._acp) : undefined;
  const status = (result ? item : nativeToolItem(call))?.status ?? acp?.status;
  const code = commandExitCode(item?.type === "commandExecution" ? item.exitCode :
    result && usesSavedAcpOutput(result) ? acpCommand(result, acpToolKind(result))?.exit_code : undefined);
  const error = status === "cancelled" ? "Cancelled" : status === "interrupted" ? "Interrupted" :
    status === "failed" || status === "declined" || result?.is_error || code != null && code !== 0 ? "Failed" : undefined;
  const name = call.tool_name || result?.tool_name;
  const action = name && /^[\w.:-]{1,80}$/.test(name) ? name : "Tool";
  const outcome = error && code !== undefined ? `${error} · Exit ${code}` : error;
  return { action, outcome, result, status, code, label: outcome ? `${action} · ${outcome}` : action };
}

/** Only the verified spawn for this receiver can restore a missing brief. */
export function helperBrief(message: Message | undefined, thread?: string | null) {
  if (!message || !thread) return;
  const item = nativeToolItem(message);
  if (item?.type === "collabAgentToolCall" && item.tool === "spawnAgent" &&
      item.senderThreadId === message.runtime_metadata?.native?.thread_id &&
      Array.isArray(item.receiverThreadIds) && item.receiverThreadIds.includes(thread) &&
      typeof item.prompt === "string") return item.prompt;
}

/** A native action describes the caller. Its return is not a child answer. */
export function collaborationLabel(message: Message): string | undefined {
  const name = message.tool_name;
  const source = readRuntimeMetadata(message.runtime_metadata)?.native;
  let action: unknown;
  if (source?.item_id) {
    const item = nativeToolItem(message);
    if (!item) return;
    if (item.type === "subAgentActivity") {
      switch (item.kind) {
        case "started": return "Start assistant";
        case "interacted": return "Assistant interaction";
        case "completed": return "Assistant completion reported";
        case "interrupted": return "Assistant interruption reported";
      }
    }
    if (item.type !== "collabAgentToolCall" || name && item.tool !== name) return;
    action = item.tool;
  } else if (name?.startsWith("subagent:") && !message.runtime_metadata?.record) {
    action = name.slice("subagent:".length);
  }
  switch (action) {
    case "spawnAgent": case "spawn_agent": return "Create assistant";
    case "sendInput": case "send_input": return "Send input";
    case "sendMessage": case "send_message": return "Send message";
    case "followupTask": case "followup_task": return "Continue task";
    case "interruptAgent": case "interrupt_agent": return "Interrupt assistant";
    case "wait": case "wait_agent": return "Wait for assistants";
    case "resumeAgent": case "resume_agent": return "Resume assistant";
    case "closeAgent": case "close_agent": return "Close assistant";
    case "listAgents": case "list_agents": return "List assistants";
  }
}

function nativeFileChange(message: Message, content: string) {
  if (message.tool_name != null && message.tool_name !== "fileChange") return;
  const source = readRuntimeMetadata(message.runtime_metadata)?.native;
  if (!source?.item_id) return;

  const nativeItem = record(message.tool_input?.native_item);
  if (nativeItem) {
    if (nativeItem.id !== source.item_id || nativeItem.type !== "fileChange") return;
    if (Array.isArray(nativeItem.changes)) return nativeItem;
  }

  // A verified browser type or a saved producer name can identify the
  // complete body after the duplicate item is elided.
  if (!nativeItem && message.native_item_type !== "fileChange" && message.tool_name !== "fileChange") return;
  let payload: Record<string, unknown> | undefined;
  try {
    payload = record(JSON.parse(content));
  } catch {
    return;
  }
  const item = record(payload?.item);
  if (payload?.threadId === source.thread_id && payload.turnId === source.turn_id &&
      item?.id === source.item_id && item.type === "fileChange") return item;
}

export function fileChangePath(message: Message) {
  if (message.tool_name !== "fileChange") return;
  const item = nativeToolItem(message);
  if (item?.type === "fileChange" && Array.isArray(item.changes)) return record(item.changes[0])?.path;
}

function fileChangeEntry(entry: unknown) {
  const change = record(entry);
  const kind = record(change?.kind);
  if (typeof change?.path !== "string" || typeof change.diff !== "string" || typeof kind?.type !== "string") return;
  return { path: change.path, diff: change.diff, kind: kind.type,
    move_path: typeof kind.move_path === "string" ? kind.move_path : undefined };
}

function jsonStringPreview(value: string, budget: number) {
  const quoted = JSON.stringify(value.slice(0, budget));
  if (quoted.length <= budget) return quoted;

  let prefix = "";
  let length = '"…"'.length;
  for (const character of value) {
    length += JSON.stringify(character).length - 2;
    if (length > budget) break;
    prefix += character;
  }
  return JSON.stringify(prefix + "…");
}

function formatFileChange(item: Record<string, unknown> | undefined, preview = false) {
  if (!item || !Array.isArray(item.changes) || typeof item.status !== "string") return;
  if (preview && item.changes.length) {
    const first = fileChangeEntry(item.changes[0]);
    if (!first) return;
    const start = '{\n  "path": ';
    const separator = ',\n  "diff": ';
    const end = "\n}";
    const valueBudget = previewLength - start.length - separator.length - end.length;
    const path = jsonStringPreview(first.path, Math.floor(valueBudget / 2));
    const diff = jsonStringPreview(first.diff, valueBudget - path.length);
    return start + path + separator + diff + end;
  }
  const changes = [];
  for (const entry of item.changes) {
    const change = fileChangeEntry(entry);
    if (!change) return;
    changes.push(change);
  }
  return JSON.stringify({ changes, status: item.status }, null, 2);
}

export function usesSavedAcpOutput(message: Message) {
  const field = message.tool_input?.acp_output;
  return message.runtime_metadata?.record?.source.kind === "acp" && message.content === "" &&
    (field === "raw_output" || field === "content");
}

export type SavedChange = { type: "diff"; path: string; oldText?: string | null; newText: string };
function savedChange(value: unknown): value is SavedChange {
  const block = record(value);
  return block?.type === "diff" && typeof block.path === "string" && !!block.path &&
    (block.oldText == null || typeof block.oldText === "string") && typeof block.newText === "string";
}

function fileEvidence(message: Message) {
  return [message.tool_writers?.content, message].map(row => record(row?.tool_input?._acp));
}

export function pendingToolName(result?: Message) {
  return result?.tool_patch_omitted?.includes("name") ? result.tool_writers?.name : undefined;
}

export function acpToolKind(message: Message) {
  if (message.runtime_metadata?.record?.source.kind !== "acp") return;
  // The generic heading can also stand for an unread name patch. In that
  // case a connector could still own the apparent file operation.
  if ((message.tool_output_message ?? message).tool_patch_omitted?.includes("name")) return;
  switch (message.tool_name) {
    case "edit_file": case "write_file": return "file";
    case "run_command": case "command_status": return "command";
    case "update_steps": return "progress";
    case "call_mcp_tool": return;
  }
  // Native ACP file operations have provider-defined names. The adapter
  // normalizes resolved connector names before saving their records.
  if (!message.tool_name?.startsWith("mcp__") && fileEvidence(message).some(meta => meta?.version === 1 &&
      (meta.kind === "edit" || meta.kind === "move" || meta.kind === "delete"))) return "file";
}

export function foldedSuccess(result?: Message) {
  if (!result?.tool_call_complete || !usesSavedAcpOutput(result) || !acpToolKind(result)) return false;
  return result.is_error === false && record(result.tool_input?._acp)?.status === "completed" &&
    !result.runtime_metadata?.receipt && (result.tool_raw_output == null || result.tool_raw_output === "") &&
    !result.tool_content?.length && !omission(result.tool_output_capture?.raw_output) && !omission(result.tool_output_capture?.content);
}

const notice = "[输出已缩短：仅保存收到输出的头尾，中间未归档；以下不是完整日志。]\n";
const separator = "\n[... 中段已省略 ...]\n";

function omission(value: unknown) {
  const capture = record(value);
  const received = capture?.received_chars;
  const omitted = capture?.omitted_chars;
  if (capture?.state === "head_tail" && typeof received === "number" && Number.isSafeInteger(received) &&
      typeof omitted === "number" && Number.isSafeInteger(omitted) && omitted > 0 && omitted <= received) {
    return { received, omitted };
  }
}

function savedOutput(text: string, capture: ReturnType<typeof omission>) {
  if (capture && text.startsWith(notice) && text.includes(separator, notice.length) &&
      Array.from(text).length - notice.length - separator.length === capture.received - capture.omitted) {
    return text.slice(notice.length);
  }
  return text;
}

export function conflictingPaths(message: Message, input: unknown, changes: SavedChange[]) {
  const path = record(input)?.Path;
  const paths = new Set(changes.map(change => change.path));
  return paths.size < changes.length || typeof path === "string" && !!path && !paths.has(path) ||
    fileEvidence(message).some(meta => meta?.ambiguous_paths === true ||
      Array.isArray(meta?.locations) && meta.locations.some(item => !paths.has(String(record(item)?.path))));
}

function plainBlockText(value: unknown) {
  if (typeof value === "string") return value;
  const block = record(value);
  const content = block?.type === "content" ? record(block.content) : block;
  if (content?.type === "text" && typeof content.text === "string" && Object.keys(content).length === 2 &&
      (block === content || block && Object.keys(block).length === 2)) return content.text;
}

function blockText(value: unknown) {
  return plainBlockText(value) ?? JSON.stringify(value, null, 2);
}

/** Select diagnostic text before the detail renderer serializes structured blocks. */
function toolFailureLine(result: Message) {
  let text = result.content;
  if (usesSavedAcpOutput(result)) {
    if (typeof result.tool_raw_output === "string") text = result.tool_raw_output;
    if (!text?.trim()) {
      for (const block of result.tool_content ?? []) {
        text = plainBlockText(block);
        if (text?.trim()) break;
      }
    }
  }
  return text?.trimStart().split(/[\r\n]/, 1)[0].trimEnd();
}

const sensitive = /secret|password|token|credential|\.env|key|bearer|[a-z0-9_-]{32}/i;

export function shortTaskTitle(task?: string | null) {
  const text = task?.trim();
  if (!text || text.startsWith("/") || /[\r\n|`;&<>]|\$\(/.test(text)) return;
  // Omit command switches, assignments and user:password pairs without guessing flag names.
  if (/(?:^|\s)--?[a-z]|\S[:=]\S/i.test(text)) return;
  // A task like "Find token" names the subject without supplying a value.
  if (/(?:secret|password|token|credential|key|bearer)["']?[\s:=]+\S|\.env|[a-z0-9_-]{32}/i.test(text)) return;
  return text.slice(0, 120);
}

export function shortFailure(result: Message) {
  const text = toolFailureLine(result);
  if (text && !sensitive.test(text) && /^[\p{L}\p{N} .,:_()/-]+$/u.test(text)) return text.slice(0, 120);
}

export function shortTarget(message: Message) {
  const input = effectiveToolInput(message) as Record<string, unknown> | undefined;
  const path = input?.file_path ?? input?.Path ?? input?.path ?? input?.AbsolutePath;
  if (typeof path !== "string" || !/^[\w./@ -]+$/u.test(path) || sensitive.test(path)) return;
  return path.length > 48 ? path.slice(0, 16) + "…" + path.slice(-30) : path;
}

export function stepOutput(message: Message) {
  return message.tool_output_message ?? (message.type === "tool_result" || message.tool_content ||
    message.tool_raw_output != null ? message : undefined);
}

export interface ToolOutputPart {
  field?: "raw_output" | "content" | "message";
  text: string;
}

export function toolResultPresentation(message: Message) {
  const raw = message.tool_raw_output;
  const omitted = message.tool_patch_omitted ?? [];
  const kind = usesSavedAcpOutput(message) || message.type === "tool_use" ? acpToolKind(message) : undefined;
  const file = kind === "file";
  const command = acpCommand(message, kind);
  const exit = commandExitCode(command?.exit_code);
  const output = command && (command.output == null || typeof command.output === "string") ? command.output : raw;
  const extra = command && output !== raw ? Object.fromEntries(Object.entries(command).filter(([key]) =>
    key !== "output" && (key !== "exit_code" || exit === undefined))) : undefined;
  const changes = file ? message.tool_content?.filter(savedChange) ?? [] : [];
  const blocks = changes.length ? message.tool_content?.filter(block => !savedChange(block)) : message.tool_content;
  const envelope = file && (message.tool_content?.length || omitted.includes("content")) ? record(raw) : undefined;
  const wrapper = envelope && !Object.keys(envelope).length;
  const useRaw = !wrapper && output != null && !(kind && output === "" && blocks?.length);
  const acp = message.runtime_metadata?.record?.source.kind === "acp";
  const outputField = message.tool_input?.acp_output;
  const acpRaw = acp && outputField === "raw_output";
  const patchBacked = usesSavedAcpOutput(message) || message.type === "tool_use" && acp &&
    (!!message.tool_output_capture || isAcpReadOrSearch(message));
  const useContent = !!kind || raw === null || !acpRaw || patchBacked && omitted.includes("raw_output");
  const showBlocks = (items: unknown[]) => {
    if (kind || isAcpReadOrSearch(message) && items.some(item => plainBlockText(item) !== undefined)) {
      return items.map(blockText).join("\n\n");
    }
    return JSON.stringify(items, null, 2);
  };
  const pending = omitted.includes("raw_output") || omitted.includes("content") && (patchBacked || !useRaw && useContent);
  const placeholder = "Tool output is available in the saved update.";
  const unavailable = pending && !changes.length && !(useRaw && output !== "") && !(useContent && blocks?.length);
  const original = unavailable ? placeholder : useRaw
    ? typeof output === "string" ? savedOutput(output, kind ? omission(message.tool_output_capture?.raw_output) : undefined) : JSON.stringify(output, null, 2) ?? ""
    : blocks !== undefined && useContent && (!patchBacked || blocks.length > 0)
      ? showBlocks(blocks) : output === null ? "" : message.content || "";
  let preview = nativeResultPreviews.get(message);
  if (preview === undefined) {
    preview = (changes[0]?.path ?? formatFileChange(nativeFileChange(message, original), true) ?? original).slice(0, previewLength);
    if (message.runtime_metadata?.native) nativeResultPreviews.set(message, preview);
  }
  const terminal = usesSavedAcpOutput(message) ? record(message.tool_input?._acp)?.status : undefined;
  const outcome = terminal === "failed" ? "Failed" : terminal === "cancelled" ? "Cancelled" : undefined;
  const errored = !!message.is_error || !!outcome;
  const nativeItem = message.runtime_metadata?.native && message.tool_input?.native_item;
  const native = nativeItem && typeof nativeItem === "object" ? nativeItem as Record<string, unknown> : undefined;
  const savedPath = native?.type === "imageGeneration" && native.status === "completed" && !errored
    && typeof native.savedPath === "string" ? native.savedPath : undefined;
  const action = collaborationLabel(message);
  const status = action ? `${action} · ${errored ? "Failed" : "Returned"}` :
    outcome ? `Error · ${outcome}` : terminal === "unknown" ? `${errored ? "Error" : "Result"} · Unknown` :
      native?.type === "hookPrompt" ? "Hook prompt" : errored ? "Error" : "Result";
  const visibleExit = exit === 0 && terminal === "completed" && message.is_error === false ? undefined : exit;
  const label = visibleExit === undefined ? status : `${status} · Exit ${visibleExit}`;
  const abnormal = errored || exit !== undefined && exit !== 0;
  // A local read can put an earlier field before a newly delivered one.
  // Keep their identities even when both fields have identical text.
  const parts = () => {
    const sections: ToolOutputPart[] = [];
    if (unavailable) {
      sections.push({ text: placeholder });
      return sections;
    }
    if (!patchBacked) {
      const text = formatFileChange(nativeFileChange(message, original)) ?? original;
      if (text) sections.push({ field: "message", text });
      return sections;
    }
    if (original) sections.push({ field: useRaw ? "raw_output" : "content", text: original });
    if (useRaw && blocks?.length) {
      const text = showBlocks(blocks);
      if (text) sections.push({ field: "content", text });
    }
    if (command && blocks?.length && (output === null || output === "")) {
      sections.push({ text: output === null ? "Tool reported null output." : "Tool reported empty output." });
    }
    if (pending) sections.push({ text: placeholder });
    const captures = message.tool_output_capture;
    for (const field of ["raw_output", "content"]) {
      if (kind === "command" && field !== "raw_output") continue;
      const capture = omission(captures?.[field]);
      if (capture) {
        sections.push({ text: `${capture.omitted} of ${capture.received} characters omitted from saved ${field === "content" ? "content" : "output"}.` });
      }
    }
    if (!sections.length && !changes.length) {
      sections.push({ text: output === null ? "Tool reported null output." :
        output === "" || message.tool_content?.length === 0 ? "Tool reported empty output." : "Tool did not report output." });
    }
    return sections;
  };
  const detail = () => parts().map(part => part.text).join("\n\n");
  return { parts, detail, preview, unavailable, errored: abnormal, savedPath, label, changes, extra, outcome, exit, visibleExit };
}
