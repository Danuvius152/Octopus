import type { components } from "../api/contracts";
import type { Message } from "../stores/sessionStore";
import { normalizeMessage, type MessageInput } from "./turnOutcome";
import { isPatchField, isToolPatchShape, toolPatchFields, type ToolPatch, type ToolPatchField } from "./toolPatch";

type Metadata = components["schemas"]["RuntimeMetadata"];
const object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const id = (value: unknown): value is string => typeof value === "string" && value.length > 0;
const optionalId = (value: unknown): boolean => value == null || id(value);
const sequence = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
/** The call's durable provenance, with the same source distinctions as the saved relation reader. */
export function versionedToolOrigin(metadata: Metadata | null | undefined): string | undefined {
  const record = metadata?.record;
  if (record?.version !== 1 || metadata?.native != null || record.text_purpose != null || record.observation != null ||
    !id(metadata?.request_id) || !id(metadata?.attempt_id) || !id(metadata?.tool_call_id) ||
    record.work != null && (!id(record.work.card_id) ||
      !optionalId(record.work.parent_card_id) || !optionalId(record.work.trigger_tool_call_id))) return;
  const source = record.source;
  if (!object(source)) return;
  const scope = [metadata.request_id, metadata.attempt_id, metadata.tool_call_id, record.work?.card_id ?? null];
  switch (source.kind) {
    case "codex":
      if (![source.thread_id, source.turn_id, source.root_thread_id, source.root_turn_id, source.item_id].every(id) ||
        !optionalId(source.parent_thread_id) || source.parent_thread_id === source.thread_id ||
        source.thread_id === source.root_thread_id &&
        (source.turn_id !== source.root_turn_id || source.parent_thread_id != null) ||
        (source.thread_id !== source.root_thread_id) !== Boolean(record.work)) return;
      return JSON.stringify([...scope, "codex", source.root_thread_id, source.root_turn_id,
        source.thread_id, source.turn_id, source.item_id]);
    case "claude":
      if (!id(source.session_id) || !optionalId(source.agent_id) || !optionalId(source.parent_agent_id) ||
        source.parent_agent_id != null && (source.agent_id == null || source.parent_agent_id === source.agent_id) ||
        Boolean(source.agent_id) !== Boolean(record.work)) return;
      return JSON.stringify([...scope, "claude", source.session_id, source.agent_id ?? null]);
    case "acp":
    case "agy_transcript": {
      const parent = (source as Record<string, unknown>).parent_session_id;
      if (!id(source.session_id) || !id(source.root_session_id) || !optionalId(source.input_group_id) ||
        !optionalId(parent) || parent != null &&
        (source.kind !== "acp" || source.session_id === source.root_session_id || parent === source.session_id) ||
        Object.hasOwn(source, "turn_id") || source.kind === "agy_transcript" && !id(source.record_id) ||
        (source.session_id !== source.root_session_id) !== Boolean(record.work)) return;
      const connection = source.kind === "acp" ? source.connection_generation : undefined;
      const segment = source.kind === "acp" ? source.child_work_segment : undefined;
      if (!optionalId(connection) || segment != null && (!sequence(segment) || !connection || !record.work)) return;
      const identity = [...scope, "acp", source.root_session_id, source.session_id, source.input_group_id ?? null];
      return JSON.stringify(connection ? [...identity, connection, segment ?? null] : identity);
    }
  }
}

export function validVersionedTool(row: MessageInput): boolean {
  const patch = row.type === "tool_patch";
  if (!patch && ((row.type !== "tool_use" && row.type !== "tool_result") || row.runtime_metadata?.record === undefined)) return true;
  if (!sequence(row.seq) || row.role !== (row.type === "tool_use" ? "assistant" : "tool") ||
      !versionedToolOrigin(row.runtime_metadata)) return false;
  if (!patch) return true;
  const body = row.tool_patch ?? row.content;
  const omitted = row.tool_patch_omitted;
  const preview = row.body_state === "preview" && id(row.detail_ref);
  if (row.runtime_metadata?.receipt != null || !isToolPatchShape(body) ||
      omitted != null && (!preview || !Array.isArray(omitted) ||
        omitted.some((field) => !isPatchField(field) || Object.hasOwn(body, field)))) return false;
  if (body.mode === "snapshot") return id(body.name) || !Object.hasOwn(body, "name") && omitted?.includes("name") === true;
  return toolPatchFields.some((key) => Object.hasOwn(body, key)) || !!omitted?.length;
}

export function consistentVersionedTools(rows: MessageInput[], added?: MessageInput): boolean {
  const byCall = new Map<string, { origin: string; opening?: number; result?: number; firstUpdate?: number }>();
  function check(row: MessageInput): boolean {
    const metadata = row.runtime_metadata;
    if (!metadata?.record || !["tool_use", "tool_result", "tool_patch"].includes(row.type)) return true;
    const origin = versionedToolOrigin(metadata);
    if (!origin) return false;
    const key = JSON.stringify([metadata.request_id, metadata.attempt_id, metadata.tool_call_id]);
    const call = byCall.get(key) ?? { origin };
    if (call.origin !== origin) return false;
    byCall.set(key, call);
    const patch = row.type === "tool_patch" ? row.tool_patch ?? (isToolPatchShape(row.content) ? row.content : undefined) : undefined;
    if (row.type === "tool_use" || patch?.mode === "snapshot") {
      if (call.opening !== undefined && call.opening !== row.seq) return false;
      call.opening = row.seq;
    } else if (row.type === "tool_result") {
      if (call.result !== undefined && call.result !== row.seq) return false;
      call.result = row.seq;
    } else if (row.seq !== undefined && patch) {
      call.firstUpdate = Math.min(row.seq, call.firstUpdate ?? row.seq);
    }
    return call.opening === undefined ||
      (call.result === undefined || call.opening < call.result) &&
      (call.firstUpdate === undefined || call.opening < call.firstUpdate);
  }
  return rows.every(check) && (added === undefined || check(added));
}

function contextRecords(message: MessageInput, origin: string): Message[] {
  const rows = message.tool_context ?? [];
  const refs = message.tool_context_refs ?? [];
  if (!Array.isArray(rows) || !Array.isArray(refs) || rows.length + refs.length > 6) return [];
  if (!rows.every((row) => row && !row.tool_context && !row.tool_context_refs && sequence(row.seq) && sequence(message.seq) && row.seq < message.seq &&
    ["tool_use", "tool_result", "tool_patch"].includes(row.type) &&
    versionedToolOrigin(row.runtime_metadata) === origin && validVersionedTool(row))) return [];
  const metadata = message.runtime_metadata;
  const checked = rows.map(normalizeMessage);
  for (const ref of refs) {
    if (!metadata || !object(ref) || !sequence(ref.seq) || !sequence(message.seq) || ref.seq >= message.seq ||
        !id(ref.detail_ref) || !ref.detail_ref.endsWith(`/messages/${ref.seq}`) ||
        ref.type !== "tool_use" && ref.type !== "tool_result" && ref.type !== "tool_patch") return [];
    const row: MessageInput = {
      role: ref.type === "tool_use" ? "assistant" : "tool", type: ref.type, seq: ref.seq,
      body_state: "preview", detail_ref: ref.detail_ref, tool_context_reference: true,
      runtime_metadata: { ...metadata, receipt: ref.type === "tool_result" ? ref.receipt : undefined },
      ...(ref.type === "tool_result" && {
        is_error: ref.is_error ?? undefined,
        tool_receipt_deferred: ref.receipt_deferred === true,
      }),
      ...(ref.type === "tool_patch" && {
        content: { mode: ref.patch_mode }, tool_patch_omitted: ref.tool_patch_omitted,
      }),
    };
    if (!validVersionedTool(row)) return [];
    checked.push(normalizeMessage(row));
  }
  return new Set(checked.map((row) => row.seq)).size === checked.length ? checked : [];
}

export function isVersionedToolOpening(row: Message): boolean {
  return row.type === "tool_use" || row.tool_patch?.mode === "snapshot";
}

export function hasVerifiedToolOpening(row: MessageInput, origin: string): boolean {
  if (versionedToolOrigin(row.runtime_metadata) !== origin || !validVersionedTool(row)) return false;
  const context = contextRecords(row, origin);
  return context.some(isVersionedToolOpening) && consistentVersionedTools(context, row);
}

/** Fold after window assembly. Keep saved rows and sequence cursors intact. */
export function projectVersionedToolRows(rows: Message[]): Message[] {
  const calls = new Map<string, Message[]>();
  const hidden = new Set<Message>();
  for (const row of rows) {
    if (row.type !== "tool_use" && row.type !== "tool_result" && row.type !== "tool_patch") continue;
    const origin = versionedToolOrigin(row.runtime_metadata);
    if (!origin) continue;
    const members = calls.get(origin);
    if (members) members.push(row);
    else calls.set(origin, [row]);
  }
  const projected = new Map<Message, Message>();
  const moved: Message[] = [];
  for (const [origin, members] of calls) {
    const context = members.flatMap((row) => contextRecords(row, origin));
    let records = members;
    if (context.length) {
      const merged = mergeToolRecords([...context, ...members]);
      if (consistentVersionedTools(merged)) records = merged;
    }
    const opening = records.find(isVersionedToolOpening);
    const result = records.find((row) => row.type === "tool_result");
    // An exact read names the last writers at its anchor. Older page gaps
    // cannot invalidate that basis, even when those reads are still pending.
    const basis = records !== members
      ? members.filter((row) => row.tool_context_complete && hasVerifiedToolOpening(row, origin)).at(-1)
      : undefined;
    const lastWriters = basis && new Set(contextRecords(basis, origin).map((row) => row.seq));
    let patch: Partial<ToolPatch> = {};
    const captures: Record<string, unknown> = {};
    const writers: NonNullable<Message["tool_writers"]> = {};
    const omitted = new Set<ToolPatchField>();
    for (const row of records) {
      const beforeBasis = basis !== undefined && row.seq! < basis.seq!;
      if (beforeBasis && !lastWriters?.has(row.seq)) continue;
      // This page has no earlier field baseline until its own context arrives.
      for (const field of row.tool_context_deferred && !beforeBasis ? toolPatchFields : row.tool_patch_omitted ?? []) {
        delete patch[field];
        delete captures[field];
        if (row.tool_patch_omitted?.includes(field)) writers[field] = row;
        else delete writers[field];
        omitted.add(field);
      }
      const capture = row.tool_input?.output_capture;
      if (row.tool_patch) {
        patch = { ...patch, ...row.tool_patch };
        for (const field of toolPatchFields) {
          if (!Object.hasOwn(row.tool_patch, field)) continue;
          writers[field] = row;
          omitted.delete(field);
          delete captures[field];
        }
      }
      if (object(capture)) {
        for (const field of ["raw_output", "content"] as const) {
          if (object(capture[field]) && (Object.hasOwn(row.tool_patch ?? {}, field) || row.tool_patch_omitted?.includes(field))) {
            captures[field] = capture[field];
          }
        }
      }
    }
    const anchor = opening ?? records[0];
    const hasPatch = records.some((row) => row.type === "tool_patch");
    if (!anchor) continue;
    const showCall = anchor.type === "tool_patch" || anchor.type === "tool_result" && hasPatch;
    const position = members.includes(anchor) ? anchor : members[0];
    for (const row of members) if (row !== position) hidden.add(row);
    const sealed = opening || showCall ? result : undefined;
    const output = {
      ...(Object.hasOwn(patch, "raw_output") && { tool_raw_output: patch.raw_output }),
      ...(Object.hasOwn(patch, "content") && { tool_content: patch.content }),
    };
    const captured = Object.keys(captures).length ? { tool_output_capture: captures } : {};
    const name = omitted.has("name") || patch.name === null ? "ACP tool"
      : patch.name ?? anchor.tool_name ?? records.at(-1)?.tool_name ?? "ACP tool";
    const view: Message = {
      ...anchor,
      ...(showCall && { type: "tool_use", role: "assistant", content: undefined, tool_input: undefined, is_error: undefined }),
      tool_name: name,
      ...(omitted.has("raw_input") || patch.raw_input === null ? { tool_input: undefined } : {}),
      ...(Object.hasOwn(patch, "raw_input") && patch.raw_input !== null && { tool_raw_input: patch.raw_input }),
      ...output,
      ...(!sealed && captured),
      ...(!sealed && omitted.size > 0 && { tool_patch_omitted: [...omitted] }),
      ...(sealed && { tool_output_message: {
        ...sealed,
        ...(opening && sealed.runtime_metadata?.record?.source.kind === "acp" && {
          tool_name: name,
          tool_writers: writers,
          tool_call_complete: !omitted.size && !sealed.tool_receipt_deferred &&
            records.every(row => !row.tool_context_reference && !row.tool_context_deferred &&
              row.body_state !== "preview" && validVersionedTool(row)) && consistentVersionedTools(records),
        }),
        ...output,
        ...captured,
        tool_patch_omitted: [...omitted],
      } }),
      tool_records: records,
      tool_writers: writers,
    };
    if (position !== anchor && anchor.seq !== undefined) {
      moved.push(view);
      hidden.add(position);
    } else {
      projected.set(position, view);
    }
  }
  if (!calls.size) return rows;
  const visible = rows.flatMap((row) => {
    const projectedRow = projected.get(row);
    return projectedRow ? [projectedRow] : row.type === "tool_patch" || hidden.has(row) ? [] : [row];
  });
  if (!moved.length) return visible;
  moved.sort((a, b) => a.seq! - b.seq!);
  const ordered: Message[] = [];
  let next = 0;
  for (const row of visible) {
    while (next < moved.length && row.seq !== undefined && moved[next].seq! < row.seq) ordered.push(moved[next++]);
    ordered.push(row);
  }
  return ordered.concat(moved.slice(next));
}

/** Complete a single saved body and replay the same call's later facts. */
export function withFullToolRecord(message: Message, body: Message): Message {
  if (message.tool_records) return withFullToolRecords(message, [body]);
  if (message.tool_output_message) return body.type === "tool_result"
    ? { ...message, tool_output_message: body } : { ...body, tool_output_message: message.tool_output_message };
  return body;
}

export function savedToolRowKey(row: MessageInput): string | undefined {
  if (row.type !== "tool_use" && row.type !== "tool_result" && row.type !== "tool_patch") return;
  const origin = versionedToolOrigin(row.runtime_metadata);
  if (!origin || !validVersionedTool(row)) return;
  const patch = row.tool_patch ?? (isToolPatchShape(row.content) ? row.content : undefined);
  return JSON.stringify([row.seq, row.role, row.type, row.type === "tool_patch" ? patch?.mode : null, origin]);
}

export function matchingToolRow(original: Message, body: MessageInput): boolean {
  const expected = savedToolRowKey(original);
  return expected !== undefined && expected === savedToolRowKey(body);
}

/** The byte budget can replace one escaped character with an ellipsis. */
function widerPrefix(previous?: string, incoming?: string): string | undefined {
  return incoming?.endsWith("…") && previous?.startsWith(incoming.slice(0, -1)) && previous.length >= incoming.length
    ? previous : incoming;
}

function mergeToolDisplay(previous: Message, incoming: Message): Message {
  if (incoming.tool_context_reference) return previous.tool_context_reference ? incoming : previous;
  if (previous.tool_context_reference) return incoming;
  if (!previous.tool_patch || !incoming.tool_patch || previous.tool_patch.mode !== incoming.tool_patch.mode) {
    if (incoming.body_state !== "preview") return incoming;
    if (previous.body_state !== "preview") return previous;
    const omitted = new Set(incoming.tool_preview_omitted);
    const known = previous.tool_preview_omitted ?? [];
    const richer = { ...incoming, tool_name: widerPrefix(previous.tool_name, incoming.tool_name) };
    if (omitted.has("content") && !known.includes("content")) {
      richer.content = previous.content;
      omitted.delete("content");
    } else {
      richer.content = widerPrefix(previous.content, incoming.content);
    }
    if (omitted.has("tool_input")) {
      if (known.includes("tool_input")) richer.tool_input = { ...incoming.tool_input, ...previous.tool_input };
      else {
        richer.tool_input = previous.tool_input;
        omitted.delete("tool_input");
      }
    }
    return { ...richer, tool_preview_omitted: omitted.size ? [...omitted] : undefined };
  }
  const patch = { ...incoming.tool_patch };
  const omitted = (incoming.tool_patch_omitted ?? []).filter((field) => {
    if (!Object.hasOwn(previous.tool_patch!, field)) return true;
    Object.assign(patch, { [field]: previous.tool_patch![field] });
    return false;
  });
  return { ...incoming, tool_patch: patch, tool_patch_omitted: omitted.length ? omitted : undefined,
    ...(previous.body_state !== "preview" && incoming.body_state === "preview" && !omitted.length && {
      body_state: previous.body_state, detail_ref: previous.detail_ref, tool_name: previous.tool_name ?? incoming.tool_name,
      tool_input: previous.tool_input ?? incoming.tool_input,
    }) };
}

/** References and previews can each supply different facts of the same saved row. */
function mergeToolBody(previous: Message, incoming: Message): Message {
  if (!matchingToolRow(previous, incoming)) return incoming;
  const body = mergeToolDisplay(previous, incoming);
  if (body.type !== "tool_result" || !body.tool_receipt_deferred || !body.runtime_metadata) return body;
  const receipt = incoming.runtime_metadata?.receipt ?? previous.runtime_metadata?.receipt;
  return receipt ? { ...body, runtime_metadata: { ...body.runtime_metadata, receipt }, tool_receipt_deferred: undefined } : body;
}

function mergeToolRecords(rows: Message[]): Message[] {
  const bySeq = new Map<number, Message>();
  for (const row of rows) {
    if (row.seq === undefined) continue;
    const previous = bySeq.get(row.seq);
    bySeq.set(row.seq, previous ? withToolContextFrom(mergeToolBody(previous, row), row) : row);
  }
  return [...bySeq.values()].sort((first, second) => first.seq! - second.seq!);
}

export function mergeSavedToolRows(previous: Message[], incoming: MessageInput[]): MessageInput[] {
  const known = new Map<string, Message>();
  const remember = (row: Message) => {
    const key = savedToolRowKey(row);
    if (!key) return;
    const earlier = known.get(key);
    known.set(key, earlier ? mergeToolBody(earlier, row) : row);
  };
  for (const row of previous) {
    const origin = versionedToolOrigin(row.runtime_metadata);
    if (origin) contextRecords(row, origin).forEach(remember);
    remember(row);
  }
  return incoming.map((row) => {
    const key = savedToolRowKey(row);
    if (!key) return row;
    const earlier = known.get(key);
    // The incoming page selects members. Old observations can only fill
    // fields of a record that the incoming page still identifies.
    const current = earlier ? withToolContextFrom(mergeToolBody(earlier, normalizeMessage(row)), row) : row;
    const origin = versionedToolOrigin(row.runtime_metadata)!;
    const dependencies = contextRecords(row, origin);
    if (!dependencies.length) return current;
    const loaded: Message[] = [];
    const refs = new Map(row.tool_context_refs?.map((ref) => [ref.seq, ref]));
    let enriched = false;
    for (const dependency of dependencies) {
      const earlier = known.get(savedToolRowKey(dependency)!);
      const body = earlier ? mergeToolBody(earlier, dependency) : dependency;
      if (body !== dependency) enriched = true;
      if (body.tool_context_reference) {
        const ref = refs.get(body.seq!);
        const receipt = body.runtime_metadata?.receipt;
        if (ref && ref.receipt_deferred && receipt) refs.set(ref.seq, { ...ref, receipt, receipt_deferred: undefined });
      } else {
        loaded.push(body === dependency ? body : withToolContextFrom(body, {}));
        refs.delete(body.seq!);
      }
    }
    return enriched ? { ...current, tool_context: loaded.length ? loaded : undefined,
      tool_context_refs: refs.size ? [...refs.values()] : undefined } : current;
  });
}

function withToolContextFrom(row: Message, source: Pick<Message, "tool_context" | "tool_context_refs" | "tool_context_deferred" | "tool_context_complete">): Message {
  return { ...row, tool_context: source.tool_context, tool_context_refs: source.tool_context_refs,
    tool_context_deferred: source.tool_context_deferred, tool_context_complete: source.tool_context_complete };
}

/** Resolve exact saved contexts in this view, keeping the actual page rows intact. */
export function withSavedToolContexts(message: Message, contexts: ReadonlyMap<number, MessageInput>): Message {
  if (!contexts.size || !message.tool_records) return message;
  const records = message.tool_records.map((row) => {
    const body = row.seq === undefined ? undefined : contexts.get(row.seq);
    return body ? addSavedToolContext(row, body) : row;
  });
  if (records.every((row, index) => row === message.tool_records![index])) return message;
  const [projected] = projectVersionedToolRows(records);
  return projected ?? message;
}

export function addSavedToolContext(row: Message, body: MessageInput): Message {
  if (!row.tool_context_deferred && (row.tool_context?.length || row.tool_context_refs?.length) || !matchingToolRow(row, body)) return row;
  const origin = versionedToolOrigin(row.runtime_metadata);
  const next = { ...row, tool_context: body.tool_context, tool_context_refs: body.tool_context_refs,
    tool_context_deferred: false, tool_context_complete: true };
  return origin && hasVerifiedToolOpening(next, origin) ? next : row;
}

export function withFullToolRecords(message: Message, bodies: Iterable<Message>): Message {
  const records = message.tool_records;
  if (!records) return message;
  const replacements = new Map<number, Message>();
  for (const body of bodies) {
    if (body.seq !== undefined && records.some((row) => matchingToolRow(row, body))) replacements.set(body.seq, body);
  }
  if (!replacements.size) return message;
  const [projected] = projectVersionedToolRows(records.map((row) => {
    const replacement = replacements.get(row.seq!);
    // The exact body only fills in its own row. Page dependencies still
    // belong to the reader that assembled this view.
    return replacement ? withToolContextFrom(mergeToolBody(row, replacement), row) : row;
  }));
  return projected ?? message;
}
