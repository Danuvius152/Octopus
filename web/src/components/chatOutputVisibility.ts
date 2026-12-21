import { createContext } from "react";
import katex from "katex";
import { bgTaskOutputLine } from "../lib/bgTaskOutput";
import { isConfirmingBackgroundCompletion } from "../lib/hydrateSession";
import { backgroundResultMessage } from "../lib/injectedTurns";
import { isNativeChild, nativeAnswer, nativeCardId, nativeCardKey, nativeCardState, nativeChatMessages, nativeItemKey, nativeWorkKey, nativeWorkPreviews, parentHelperKey, unnamedReceipt } from "../lib/nativeOutput";
import { readAttemptIdentity, sameAttempt, toolReadKey } from "../lib/toolIdentity";
import { sameBlock } from "../lib/rootText";
import { streamingTranscriptSource, type BgTask, type Message, type SubagentRun, type useSessionStore } from "../stores/sessionStore";
import type { RuntimeMetadata } from "../api";
import { clippedMathmlSelector, formulaBodySelector, formulaProbeOptions, projectMarkdownOutput } from "./chatMarkdown";
import { bgTaskCardClass, bgTaskOutputClass, bgTaskSummaryClass, bgTaskSummaryDetails } from "./bgTaskSummary";
import {
  toolResultCardClass, toolResultHeaderClass, toolResultIconClass, toolResultLabelClass,
  collaborationLabel, toolResultPresentation, toolResultPreviewClass, usesSavedAcpOutput,
} from "./toolResultPresentation";

type SessionState = ReturnType<typeof useSessionStore.getState>;

export interface LiveOutputChange {
  previous: string;
  text: string;
}

export interface SavedOutputChange {
  previous: string;
  message: Message;
}

interface TranscriptTransfer extends SavedOutputChange { displayed: string }

interface TextSpan { start: number; end: number }

interface HelperOutputChange {
  text: string;
  previousByPart: Map<string, string>;
  spans: TextSpan[];
}

export interface PendingTranscriptOutput {
  live: Map<string, LiveOutputChange>;
  saved: Map<number, SavedOutputChange>;
  awaitingToolOutput: Set<number>;
  helpers: Map<string, HelperOutputChange>;
  background: Map<string, LiveOutputChange>;
}

export const TranscriptOutputLayout = createContext<(() => void) | undefined>(undefined);
export const helperAnswerCardWidthClass = "box-border border-[0.7px] px-3";
export const collapsedHelperAnswerClass = "subagent-summary mt-1.5 line-clamp-2 text-[12px] text-gray-800";

const EMPTY_ROWS: Message[] = [];
type SavedHelpers = Record<string, SubagentRun>;
const EMPTY_HELPERS: SavedHelpers = {};

interface ChatProjection {
  activeRequest: string | null | undefined;
  rows: Message[];
}
interface ChatProjectionIndex {
  positions: Map<Message, number>;
  helpers: Map<string, { row: Message; index: number; key: string }>;
  toolResults: Map<number, { index: number; result: Message }>;
}

// Rendering and paused-output tracking share the projection for the same
// saved inputs, including before React commits a newly saved row.
const projectedWindows = new WeakMap<Message[], WeakMap<SavedHelpers, ChatProjection>>();
const projectionIndexes = new WeakMap<Message[], ChatProjectionIndex>();

function isAssistantActivity(row: Message) {
  return (row.type === "tool_use" || row.type === "tool_result") && row.seq !== undefined &&
    !row.is_error && !row.identity_unavailable && (Boolean(collaborationLabel(row)) ||
      Boolean(row.helper_invocation && !row.tool_output_message?.is_error && row.helper_invocation.tool_input?.status !== "failed"));
}

// A parent can wait on several children, or none. Keep the audit on the
// parent turn and leave each work at its original transcript anchor.
export function groupAssistantActivity(rows: Message[], previous: Message[] = EMPTY_ROWS): Message[] {
  // Partition in transcript order. Splitting an already folded group would
  // pull later readers in front of any cards between the original receipts.
  const anchors = new Set<number>();
  const resultReaders = new Set<string>();
  for (const row of previous) {
    const result = row.tool_result_anchor !== undefined ? row.tool_output_message : row;
    if (result?.type === "tool_result" && !result.runtime_metadata?.record) {
      const key = toolReadKey(result);
      if (key) resultReaders.add(key);
    }
    if (row.seq !== undefined && (row.helper_activity || (!row.is_error && unnamedReceipt(row)))) {
      anchors.add(row.helper_activity_anchor ?? row.seq);
    }
  }
  let group: Message | undefined;
  const visible: Message[] = [];
  const openings = new Map<string, string | undefined>();
  for (const original of rows) {
    let row = original;
    if (resultReaders.size && row.tool_output_message && !row.tool_records) {
      const key = toolReadKey(row.tool_output_message);
      if (key && resultReaders.has(key)) row = { ...row, tool_result_anchor: row.tool_output_message.seq };
    }
    // Old exec settlements omitted the name. Recover only an unambiguous
    // preceding call in this attempt, never a provider's short tool ID.
    if ((row.type === "tool_use" || row.type === "tool_result") && !row.runtime_metadata?.native &&
        !row.runtime_metadata?.record && !row.identity_unavailable) {
      const key = parentHelperKey(row.runtime_metadata);
      if (key && row.type === "tool_use") {
        const name = collaborationLabel(row) ? row.tool_name : undefined;
        openings.set(key, !openings.has(key) || openings.get(key) === name ? name : undefined);
      } else if (key && !row.tool_name && openings.get(key)) {
        row = { ...row, tool_name: openings.get(key) };
      }
    }
    if (!isAssistantActivity(row)) {
      if (row.type !== "native_subagent") group = undefined;
      visible.push(row);
      continue;
    }
    const source = row.runtime_metadata?.native;
    const first = group?.runtime_metadata?.native;
    const anchor = row.seq !== undefined && anchors.has(row.seq) ? row.seq : undefined;
    const preservePosition = anchor !== undefined && (group?.helper_activity_anchor !== undefined || group !== visible.at(-1));
    if (!preservePosition && group?.helper_activity && !row.helper_cards?.length && sameAttempt(group.runtime_metadata ?? undefined,
      row.runtime_metadata ?? undefined) && source?.thread_id === first?.thread_id && source?.turn_id === first?.turn_id) {
      group.helper_activity.push(row);
      if (anchor !== undefined) group.helper_activity_anchor = anchor;
    } else {
      group = { ...row, helper_activity: [row], helper_activity_anchor: anchor };
      visible.push(group);
    }
  }
  return visible;
}

export function chatProjection(messages = EMPTY_ROWS, cards = EMPTY_HELPERS, activeRequest?: string | null): Message[] {
  let snapshots = projectedWindows.get(messages);
  if (!snapshots) projectedWindows.set(messages, snapshots = new WeakMap());
  const cached = snapshots.get(cards);
  if (cached && cached.activeRequest === activeRequest) return cached.rows;
  const projection = { activeRequest, rows: nativeChatMessages(messages, Object.values(cards), activeRequest) };
  snapshots.set(cards, projection);
  return projection.rows;
}

export function matchTranscriptTransfers(sid: string, state: SessionState, before: SessionState) {
  const transfers = new Map<string, TranscriptTransfer>();
  if (state.messages[sid] === before.messages[sid]) return transfers;
  const known = new Set(before.messages[sid]?.map((message) => message.seq));
  const oldest = before.oldestSeq[sid] ?? ((before.lastAppliedSeq[sid] ?? -1) + 1);
  for (const message of state.messages[sid] ?? []) {
    if (message.seq === undefined || message.seq < oldest || known.has(message.seq) || message.role !== "assistant" ||
      (message.type !== "text" && !message.root_text) || !message.content || isNativeChild(message.runtime_metadata)) continue;
    const key = nativeItemKey(message.runtime_metadata) ?? "";
    if (transfers.has(key)) continue;
    const remaining = key ? state.streamingItems[sid]?.[key] : state.streamingText[sid];
    if (remaining) continue;
    const attempt = readAttemptIdentity(message);
    const oldRoot = before.streamingText[sid];
    if (!key && oldRoot?.root_text && !sameBlock(message.root_text, oldRoot.root_text)) continue;
    const preview = key ? before.streamingItems[sid]?.[key] : oldRoot;
    if (!preview || (!key && attempt && !sameAttempt(attempt, oldRoot?.attempt))) continue;
    const { text, afterSeq } = streamingTranscriptSource(preview);
    if (!text || message.seq <= (afterSeq ?? -1) || !message.content.startsWith(text)) continue;
    // Rows arrive in sequence order. Only the first compatible completion
    // past the observed preview can consume it, even when another has equal text.
    transfers.set(key, { message, previous: text, displayed: preview.content });
  }
  return transfers;
}

export function chatProjectionIndex(rows: Message[]): ChatProjectionIndex {
  const cached = projectionIndexes.get(rows);
  if (cached) return cached;
  const positions = new Map<Message, number>();
  const helpers: ChatProjectionIndex["helpers"] = new Map();
  const toolResults: ChatProjectionIndex["toolResults"] = new Map();
  rows.forEach((row, index) => {
    if (!positions.has(row)) positions.set(row, index);
    const indexHelper = (card: Message) => {
      const key = nativeCardKey(card);
      if (!key || helpers.has(key)) return;
      const owner = { row: card, index, key };
      helpers.set(key, owner);
      const work = card.helper_work ?? nativeWorkKey(card.runtime_metadata, card.tool_input?.native_thread_id,
        card.tool_input?.native_turn_id);
      if (work && !helpers.has(work)) helpers.set(work, owner);
    };
    if (row.type === "native_subagent") indexHelper(row);
    row.helper_cards?.forEach(indexHelper);
    const result = row.tool_output_message;
    if (result?.seq !== undefined) toolResults.set(result.seq, { index, result });
  });
  const indexed = { positions, helpers, toolResults };
  projectionIndexes.set(rows, indexed);
  return indexed;
}

function backgroundOutputHasBody(change: LiveOutputChange) {
  const { start, end } = changedCharacters(change.text, change.previous);
  return Boolean(change.text.slice(start, end).trim());
}

export function backgroundOutputOutside(body: HTMLElement, change: LiveOutputChange, port?: ReturnType<typeof scrollportBounds>) {
  return singleLinePreviewOutside(body, change.text, changedCharacters(change.text, change.previous), port);
}

function singleLinePreviewOutside(body: HTMLElement, value: string, changed: TextSpan, port?: ReturnType<typeof scrollportBounds>,
  segmentHasText = (segment: string) => Boolean(segment.trim())) {
  const clip = body.getBoundingClientRect();
  if (!clip.width || (port && clip.top >= port.top - 1 && clip.bottom <= port.bottom + 1)) return false;
  const text = body.firstChild;
  if (!text || text.nodeType !== Node.TEXT_NODE) return false;
  const range = body.ownerDocument.createRange();
  range.selectNodeContents(text);
  const style = getComputedStyle(body);
  const rtl = style.direction === "rtl";
  const leadingEdge = (box: DOMRect) => rtl ? clip.right - box.right : box.left - clip.left;
  const trailingEdge = (box: DOMRect) => rtl ? clip.right - box.left : box.right - clip.left;
  const line = Array.from(range.getClientRects());
  if (style.textOverflow !== "ellipsis" || !line.some((box) => trailingEdge(box) > clip.width)) {
    return readableSpansOutside(body, [changed], port, clip);
  }

  // Ellipsed text retains its layout boxes. Measure the ellipsis with the
  // same font and scale, then count only changed graphemes that fit before it.
  const ellipsis = body.ownerDocument.createElement("span");
  ellipsis.textContent = "…";
  Object.assign(ellipsis.style, { position: "absolute", inset: "0 auto auto 0", visibility: "hidden" });
  body.append(ellipsis);
  let available: number;
  try {
    available = clip.width - ellipsis.getBoundingClientRect().width;
  } finally {
    ellipsis.remove();
  }
  const firstEdge = Math.min(...line.map(leadingEdge));
  for (const { index, segment } of new Intl.Segmenter().segment(value)) {
    if (index >= changed.end) break;
    const end = index + segment.length;
    if (end <= changed.start || !segmentHasText(segment)) continue;
    range.setStart(text, index);
    range.setEnd(text, end);
    const readable = Array.from(range.getClientRects()).some((box) => {
      // The browser retains the first visual grapheme even if the ellipsis
      // cannot fit beside it. It still needs to fit inside the card itself.
      const leading = leadingEdge(box), trailing = trailingEdge(box);
      if (box.width <= 0 || leading < 0 || trailing > clip.width ||
        (trailing > available && leading !== firstEdge)) return false;
      const top = Math.max(box.top, clip.top), bottom = Math.min(box.bottom, clip.bottom);
      return bottom - top > 1 && (!port || top < port.top - 1 || bottom > port.bottom + 1);
    });
    if (readable) return true;
  }
  return false;
}

export function collapsedBackgroundHasChangedText(task: BgTask, change: LiveOutputChange, row: HTMLElement) {
  if (!row.clientWidth || bgTaskOutputLine(task.output_preview) !== change.text) return false;
  const doc = row.ownerDocument;
  const card = doc.createElement("div");
  card.className = bgTaskCardClass;
  const { fontFamily, direction } = getComputedStyle(row);
  Object.assign(card.style, { position: "fixed", inset: "0 auto auto -10000px", width: `${row.clientWidth}px`,
    visibility: "hidden", fontFamily, direction });
  const summary = doc.createElement("div");
  summary.className = bgTaskSummaryClass;
  const output = doc.createElement("span");
  output.className = bgTaskOutputClass;
  output.textContent = change.text;
  summary.append(output);
  for (const { text, className } of bgTaskSummaryDetails(task, false)) {
    const detail = doc.createElement("span");
    detail.className = className;
    detail.textContent = text;
    summary.append(detail);
  }
  card.append(summary);
  doc.body.append(card);
  try {
    return backgroundOutputOutside(output, change);
  } finally {
    card.remove();
  }
}

function recordBackgroundOutput(pending: PendingTranscriptOutput["background"], sid: string, state: SessionState, before: SessionState) {
  const oldTasks = before.bgTasks[sid];
  const tasks = state.bgTasks[sid];
  if (oldTasks === tasks) return false;
  const previous = new Map(oldTasks?.map((task) => [task.id, task]));
  let changed = false;
  for (const task of tasks ?? []) {
    const old = previous.get(task.id);
    previous.delete(task.id);
    if (old === task) continue;
    if (old ? old.started_at !== task.started_at :
      task.status === "running" || task.status === "pending" || !isConfirmingBackgroundCompletion(sid, task.id)) {
      pending.delete(task.id);
      continue;
    }
    const text = bgTaskOutputLine(task.output_preview);
    const last = bgTaskOutputLine(old?.output_preview);
    if (text === last) continue;
    const change = { text, previous: pending.get(task.id)?.previous ?? last };
    if (backgroundOutputHasBody(change)) {
      pending.set(task.id, change);
      changed = true;
    } else pending.delete(task.id);
  }
  for (const id of previous.keys()) pending.delete(id);
  return changed;
}

export function recordTranscriptOutput(pending: PendingTranscriptOutput, sid: string, state: SessionState, before: SessionState,
  transfers: ReturnType<typeof matchTranscriptTransfers>): boolean {
  const oldRows = before.messages[sid];
  const rows = state.messages[sid];
  const oldRoot = before.streamingText[sid];
  const root = state.streamingText[sid];
  const oldItems = before.streamingItems[sid];
  const items = state.streamingItems[sid];
  const oldCards = before.subagents[sid];
  const cards = state.subagents[sid];
  const backgroundChanged = recordBackgroundOutput(pending.background, sid, state, before);
  if (oldRows === rows && oldRoot === root && oldItems === items && oldCards === cards) return backgroundChanged;
  const affectedHelpers = new Set(oldRows !== rows || oldCards !== cards ? pending.helpers.keys() : undefined);
  const newHelperRows = new Set<number>();
  const noteHelper = (metadata: RuntimeMetadata | null | undefined) => {
    const work = nativeWorkKey(metadata, metadata?.native?.thread_id, metadata?.native?.turn_id);
    if (work) affectedHelpers.add(work);
  };
  if (cards !== oldCards) for (const [id, card] of Object.entries(cards ?? {})) {
    if (!card.summary || card.summary === oldCards?.[id]?.summary) continue;
    affectedHelpers.add(id);
  }
  if (oldRows !== rows && rows) {
    const known = new Set(oldRows?.map((message) => message.seq));
    const oldest = before.oldestSeq[sid] ?? ((before.lastAppliedSeq[sid] ?? -1) + 1);
    let projection: ChatProjectionIndex | undefined;
    const awaiting = new Set<number>();
    for (const message of rows) {
      const seq = message.seq;
      if (seq === undefined || seq < oldest) continue;
      const queuedTool = message.type === "tool_result" && pending.saved.has(seq) && usesSavedAcpOutput(message);
      if (known.has(seq) && !pending.awaitingToolOutput.has(seq) && !queuedTool) continue;
      if (message.type === "tool_result") {
        if (isNativeChild(message.runtime_metadata) || isAssistantActivity(message)) continue;
        const patchBacked = usesSavedAcpOutput(message);
        if (patchBacked && !known.has(seq) && seq <= (before.lastAppliedSeq[sid] ?? -1)) continue;
        const result = patchBacked ? (projection ??= chatProjectionIndex(
          chatProjection(rows, cards, state.dispatchStates[sid]?.active_request_id),
        )).toolResults.get(seq)?.result ?? message : message;
        const { preview, unavailable, errored, savedPath, visibleExit } = toolResultPresentation(result);
        if ((!unavailable && toolPreviewHasText(preview)) || errored || visibleExit !== undefined || savedPath?.trim()) {
          pending.saved.set(seq, { message: result, previous: "" });
        } else if (patchBacked) {
          pending.saved.delete(seq);
          // This settlement arrived during the pause. Its first readable
          // output may arrive at the same sequence through saved context.
          awaiting.add(seq);
        }
        continue;
      }
      if (!message.content?.trim()) continue;
      if (message.role === "user" && message.type === "text" && backgroundResultMessage(message)?.summary.trim()) {
        pending.saved.set(seq, { message, previous: "" });
        continue;
      }
      if (message.role !== "assistant" || message.type !== "text") continue;
      if (message.root_text && seq <= (state.lastAppliedSeq[sid] ?? -1)) continue;
      if (isNativeChild(message.runtime_metadata)) {
        newHelperRows.add(seq);
        noteHelper(message.runtime_metadata);
        continue;
      }
      const key = nativeItemKey(message.runtime_metadata) ?? "";
      const transfer = transfers.get(key);
      const previous = transfer?.message === message ? pending.live.get(key)?.previous ?? transfer.previous : "";
      if (message.content !== previous) pending.saved.set(seq, { message, previous });
    }
    pending.awaitingToolOutput = awaiting;
  }
  const live = (key: string, previous: string | undefined, text: string | undefined) => {
    if (text === previous) return;
    if (text?.trim()) pending.live.set(key, { previous: pending.live.get(key)?.previous ?? previous ?? "", text });
    else pending.live.delete(key);
  };
  if (!root?.recovered) live("", oldRoot?.content, root?.content);
  if (items !== oldItems) {
    for (const [key, item] of Object.entries(items ?? {})) {
      if (!isNativeChild(item.runtime_metadata)) live(key, oldItems?.[key]?.content, item.content);
      else if (oldItems?.[key]?.content !== item.content) noteHelper(item.runtime_metadata);
    }
    for (const [key, item] of Object.entries(oldItems ?? {})) if (!items?.[key]) {
      if (isNativeChild(item.runtime_metadata)) noteHelper(item.runtime_metadata);
      else pending.live.delete(key);
    }
  }
  if (!affectedHelpers.size) return backgroundChanged;
  const { helpers } = chatProjectionIndex(chatProjection(rows, cards, state.dispatchStates[sid]?.active_request_id));
  const changedOwners: ChatProjectionIndex["helpers"] = new Map();
  for (const identity of affectedHelpers) {
    const owner = helpers.get(identity);
    if (owner) changedOwners.set(owner.key, owner);
    else pending.helpers.delete(identity);
  }
  let helperOutputChanged = false;
  for (const [work, owner] of changedOwners) {
    const id = nativeCardId(owner.row);
    const card = id ? nativeCardState(rows ?? EMPTY_ROWS, id, cards?.[work], work) : cards?.[work];
    const answer = card && nativeAnswer(card, nativeWorkPreviews(items,
      nativeWorkKey(card.runtime_metadata, card.native_thread_id, card.native_turn_id)), rows ?? EMPTY_ROWS);
    const awaiting = pending.helpers.get(work)?.previousByPart;
    const previousByPart = new Map<string, string>();
    const spans: TextSpan[] = [];
    for (const part of answer?.parts ?? []) {
      let key: string | undefined;
      let previous: string | undefined;
      if (part.source === "preview") {
        key = `preview:${part.key}`;
        previous = awaiting?.get(key) ?? oldItems?.[part.key]?.content ?? "";
      } else if (part.source === "saved" && part.message.seq !== undefined) {
        key = `saved:${part.message.seq}`;
        previous = awaiting?.get(key);
        if (newHelperRows.has(part.message.seq)) {
          const item = nativeItemKey(part.message.runtime_metadata);
          const preview = item && oldItems?.[item];
          previous ??= item ? awaiting?.get(`preview:${item}`) ?? (preview ? streamingTranscriptSource(preview).text : "") : "";
        }
      } else if (part.source === "summary") {
        key = "summary";
        previous = awaiting?.get(key) ?? oldCards?.[work]?.summary ?? "";
      }
      if (key && previous !== undefined) {
        const { start, end } = changedCharacters(part.text, previous);
        if (part.text.slice(start, end).trim()) {
          previousByPart.set(key, previous);
          spans.push({ start: part.start + start, end: part.start + end });
        }
      }
    }
    if (answer && spans.length) {
      pending.helpers.set(work, { previousByPart, spans, text: answer.text });
      helperOutputChanged = true;
    } else pending.helpers.delete(work);
  }
  return helperOutputChanged || backgroundChanged;
}

export function scrollportBounds(viewport: HTMLElement) {
  const zoom = viewport.currentCSSZoom ?? 1;
  const top = viewport.getBoundingClientRect().top + viewport.clientTop * zoom;
  return { top, bottom: top + viewport.clientHeight * zoom };
}

function changedCharacters(text: string, previous: string): TextSpan {
  let start = 0;
  while (start < text.length && text[start] === previous[start]) start++;
  let end = text.length;
  let oldEnd = previous.length;
  while (end > start && oldEnd > start && text[end - 1] === previous[oldEnd - 1]) { end--; oldEnd--; }
  return { start, end };
}

function hasVisibleColor(value: string) {
  return !!value && value !== "none" && value !== "transparent" && !/^rgba\(.*,\s*0(?:\.0+)?\)$/.test(value);
}

function paintsMathGraphic(element: Element, style: CSSStyleDeclaration) {
  if (element.localName === "svg") {
    return (hasVisibleColor(style.fill) && Number(style.fillOpacity) > 0) ||
      (hasVisibleColor(style.stroke) && Number(style.strokeOpacity) > 0 && Number.parseFloat(style.strokeWidth) > 0);
  }
  return hasVisibleColor(style.backgroundColor) || ["top", "right", "bottom", "left"].some((side) =>
    Number.parseFloat(style.getPropertyValue(`border-${side}-width`)) > 0 &&
    hasVisibleColor(style.getPropertyValue(`border-${side}-color`)));
}

function formulaPaintOutside(formula: Element, port?: ReturnType<typeof scrollportBounds>) {
  const outside = (box: DOMRect) => box.width > 0 && box.height > 0 &&
    (!port || box.top < port.top - 1 || box.bottom > port.bottom + 1);
  const range = formula.ownerDocument.createRange();
  // Look at computed styles here so a class-based border and an inline
  // border are measured the same way. MathML is outside this visual subtree.
  for (const element of [formula, ...formula.querySelectorAll("*")]) {
    const style = getComputedStyle(element);
    if (style.visibility !== "visible" || Number(style.opacity) === 0) continue;
    if (paintsMathGraphic(element, style) && outside(element.getBoundingClientRect())) return true;
    if (!hasVisibleColor(style.color)) continue;
    for (const node of element.childNodes) {
      if (node.nodeType !== Node.TEXT_NODE || !/[^\s\u200b]/.test(node.textContent ?? "")) continue;
      range.selectNodeContents(node);
      if (Array.from(range.getClientRects()).some(outside)) return true;
    }
  }
  return false;
}

/** Measure the changed characters themselves. Row spacing, an unchanged
 * portion of a preview and text clipped by a closed card cannot signal output. */
export function readableSpansOutside(body: HTMLElement, spans: TextSpan[], port?: ReturnType<typeof scrollportBounds>,
  clip?: DOMRect, images?: true | number[]) {
  const outside = (box: DOMRect) => {
    const top = Math.max(box.top, clip?.top ?? -Infinity);
    const bottom = Math.min(box.bottom, clip?.bottom ?? Infinity);
    const width = clip ? Math.min(box.right, clip.right) - Math.max(box.left, clip.left) : box.width;
    return width > 0 && bottom - top > 1 && (!port || top < port.top - 1 || bottom > port.bottom + 1);
  };
  const range = document.createRange();
  for (const { start, end } of spans) {
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    let offset = 0;
    for (let node = walker.nextNode(); node && offset < end; node = walker.nextNode()) {
      if (node.parentElement?.closest("[data-output-heading]")) continue;
      const value = node.textContent ?? "";
      const first = Math.max(0, start - offset);
      const changed = value.slice(first, Math.max(0, end - offset));
      offset += value.length;
      if (!changed.trim() || node.parentElement?.closest(clippedMathmlSelector)) continue;
      range.setStart(node, first + changed.length - changed.trimStart().length);
      range.setEnd(node, first + changed.trimEnd().length);
      if (Array.from(range.getClientRects()).some(outside)) return true;
    }
  }
  return !!images && Array.from(body.querySelectorAll("img")).some((img, index) =>
    (images === true || images.includes(index)) && outside(img.getBoundingClientRect()));
}

export function collapsedHelperHasChangedText(change: HelperOutputChange, row: HTMLElement) {
  if (!row.clientWidth) return false;
  const probe = document.createElement("div");
  probe.className = helperAnswerCardWidthClass;
  // Measure wrapping under the same width and CSS used by a newly mounted
  // collapsed card. A clipped suffix cannot certify any offscreen text.
  Object.assign(probe.style, { position: "fixed", inset: "0 auto auto -10000px", visibility: "hidden",
    width: `${row.clientWidth}px`, fontFamily: getComputedStyle(row).fontFamily });
  const summary = document.createElement("p");
  summary.className = collapsedHelperAnswerClass;
  summary.textContent = change.text;
  probe.append(summary);
  row.ownerDocument.body.append(probe);
  try {
    return readableSpansOutside(summary, change.spans, undefined, summary.getBoundingClientRect());
  } finally {
    probe.remove();
  }
}

export function readableChangeOutside(body: HTMLElement, previous: string, port: ReturnType<typeof scrollportBounds>) {
  return readableSpansOutside(body, [changedCharacters(body.textContent ?? "", previous)], port, undefined, previous ? undefined : true);
}

function savedMarkdownChange(change: SavedOutputChange) {
  const source = change.message.content ?? "";
  return projectMarkdownOutput(source, change.previous ? changedCharacters(source, change.previous) : undefined);
}

function toolPreviewHasText(text: string) {
  // A whole preview made of whitespace, format controls or Braille blanks has no visible text.
  return /[^\s\p{Default_Ignorable_Code_Point}\u2800]/u.test(text);
}

function toolPreviewOutside(body: HTMLElement, port?: ReturnType<typeof scrollportBounds>) {
  const text = body.textContent ?? "";
  return toolPreviewHasText(text) && singleLinePreviewOutside(body, text, { start: 0, end: text.length }, port, toolPreviewHasText);
}

function collapsedToolResultHasBody(message: Message, row: HTMLElement) {
  const { preview, errored, savedPath, label, unavailable, visibleExit } = toolResultPresentation(message);
  if (errored || visibleExit !== undefined || savedPath?.trim()) return true;
  if (unavailable || !row.clientWidth || !toolPreviewHasText(preview)) return false;

  const doc = row.ownerDocument;
  const card = doc.createElement("div");
  card.className = toolResultCardClass;
  card.setAttribute("aria-hidden", "true");
  // A probe outside the transcript cannot publish a layout mutation to its scroll observer.
  const { fontFamily, direction } = getComputedStyle(row);
  const zoom = row.currentCSSZoom ?? 1;
  Object.assign(card.style, { position: "fixed", inset: "0 auto auto -10000px", visibility: "hidden",
    width: `${row.getBoundingClientRect().width / zoom}px`, fontFamily, direction,
    zoom: String(zoom / (doc.body.currentCSSZoom ?? 1)) });
  const header = doc.createElement("button");
  header.type = "button";
  header.className = toolResultHeaderClass;
  const icon = doc.createElement("span");
  icon.className = toolResultIconClass;
  const caption = doc.createElement("span");
  caption.className = toolResultLabelClass;
  caption.textContent = label;
  const body = doc.createElement("code");
  body.className = toolResultPreviewClass;
  body.textContent = preview;
  header.append(icon, caption, body);
  card.append(header);
  doc.body.append(card);
  try {
    return toolPreviewOutside(body);
  } finally {
    card.remove();
  }
}

export function savedOutputHasBody(change: SavedOutputChange, viewport: HTMLElement, row: HTMLElement) {
  if (change.message.type === "tool_result") return collapsedToolResultHasBody(change.message, row);
  if (change.message.role === "user") return !!backgroundResultMessage(change.message)?.summary.trim();
  const { spans, images, mathOutput } = savedMarkdownChange(change);
  if (spans.length || images.length) return true;
  if (!mathOutput.length) return false;
  // The virtual range proves the row is offscreen. Render its formulas
  // outside the transcript to check whether they occupy any painted area.
  const doc = viewport.ownerDocument;
  const probe = doc.createElement("div");
  probe.className = "msg-content markdown text-[14px] text-gray-900";
  probe.setAttribute("aria-hidden", "true");
  Object.assign(probe.style, { position: "fixed", inset: "0 auto auto -10000px", opacity: "0", pointerEvents: "none",
    width: `${viewport.clientWidth}px` });
  doc.body.append(probe);
  try {
    return mathOutput.some(({ source, displayMode }) => {
      katex.render(source, probe, { ...formulaProbeOptions, displayMode });
      const formula = probe.querySelector(formulaBodySelector);
      return !!formula && formulaPaintOutside(formula);
    });
  } finally {
    probe.remove();
  }
}

export function savedOutputOutside(row: HTMLElement, change: SavedOutputChange, port: ReturnType<typeof scrollportBounds>) {
  if (change.message.type === "tool_result") {
    const card = row.querySelector<HTMLElement>(".msg-tool-result");
    if (!card) return false;
    const { preview, unavailable, parts, changes, errored, visibleExit, savedPath } = toolResultPresentation(change.message);
    if (!unavailable && toolPreviewHasText(preview)) {
      const collapsed = card.querySelector<HTMLElement>(".tool-preview");
      if (collapsed && toolPreviewOutside(collapsed, port)) return true;
      const text = card.querySelector<HTMLElement>("pre.tool-detail");
      if (text) {
        const clip = text.getBoundingClientRect();
        for (const part of parts()) {
          if (!part.field) continue;
          const field = text.querySelector<HTMLElement>(`[data-tool-field="${part.field}"]`);
          if (field?.textContent === part.text &&
              readableSpansOutside(field, [{ start: 0, end: part.text.length }], port, clip)) return true;
        }
      }
      const files = changes.length && card.querySelector<HTMLElement>("div.tool-detail");
      if (files) {
        const clip = files.getBoundingClientRect();
        for (const part of files.querySelectorAll<HTMLElement>("h4, pre")) {
          if (readableSpansOutside(part, [{ start: 0, end: part.textContent?.length ?? 0 }], port, clip)) return true;
        }
      }
    }
    const clip = card.getBoundingClientRect();
    const outside = (selector: string) => {
      const body = card.querySelector<HTMLElement>(selector);
      return !!body && readableSpansOutside(body, [{ start: 0, end: body.textContent?.length ?? 0 }], port, clip);
    };
    return errored && outside("[data-tool-result-error]") || visibleExit !== undefined && outside("[data-tool-result-exit]") ||
      !!savedPath && outside("[data-tool-result-path]");
  }
  const body = row.querySelector<HTMLElement>(".msg-content");
  if (!body) return false;
  if (!change.previous && !body.querySelector(formulaBodySelector)) return readableChangeOutside(body, "", port);
  const projected = savedMarkdownChange(change);
  const text = body.textContent ?? "";
  if (!text.endsWith(projected.text)) return false;
  const offset = text.length - projected.text.length;
  if (readableSpansOutside(body, projected.spans.map(({ start, end }) => ({ start: start + offset, end: end + offset })),
    port, undefined, projected.images)) return true;
  const formulas = body.querySelectorAll(formulaBodySelector);
  return projected.mathOutput.some(({ index }) => !!formulas[index] && formulaPaintOutside(formulas[index], port));
}
