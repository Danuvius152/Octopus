import { create } from "zustand";
import { withBrowserLoginWrite } from "../lib/browserLoginWrite";
import { mergeCardSnapshot } from "../lib/cardSnapshots";
import { roundKey } from "../lib/delegationState";
import { agentOrderIsProtected, agentReadStatusIsCurrent, agentRequestIsCurrent, agentSnapshotCovers, beginAgentRequest, canApplyAgent, canApplyAgentObservation, endAgentRequest, finishAgentOrder, recordAgentChanges, recordAgentObservation, recordAgentOrder, recordAgentOrderReceipt, recordAgentSnapshot, type AgentRequest } from "../lib/agentUpdates";
import { withPinOrder } from "../lib/sidebarPins";
import { unreadList, type ListReadState } from "../lib/listState";
import type { ControlCommandStatus } from "../lib/submission";
import type { QuestionDraft } from "../lib/questionDrafts";
import type { AcpFormInfo } from "../lib/acpForms";
import { normalizeMessage, type MessageInput } from "../lib/turnOutcome";
import { readActiveAttempt, readDispatchState, type ActiveAttempt, type DispatchState } from "../lib/sessionDispatch";
import { boundChildTerminal, isNativeChild, nativeItemKey, subagentCacheKey, thinkingItemKey } from "../lib/nativeOutput";
import { readAttemptIdentity, sameAttempt, type AttemptIdentity } from "../lib/toolIdentity";
import { readContextState, type ContextState } from "../lib/sessionContext";
import { reconcileVersionedAnswers, validVersionedText } from "../lib/versionedAnswer";
import { extendRootPrefix, keepRootPrefix, sameBlock, validRootRow,
  type RootCommit, type RootPreview, type RootRange, type StreamingRoot } from "../lib/rootText";
import { addSavedToolContext, consistentVersionedTools, mergeSavedToolRows, validVersionedTool } from "../lib/versionedTool";
import type { ToolPatch, ToolPatchField } from "../lib/toolPatch";
import type { WsEvent } from "../lib/wsEvents";
import type {
  AgentRead as ApiAgentRead,
  ApplicationRead as ApiApplicationRead,
  AttachmentMetadata as ApiAttachmentMetadata,
  BackendCatalog,
  BackendKind as ApiBackendKind,
  BgTaskSummaryResponse as ApiBgTaskSummaryResponse,
  DelegationResponse as ApiDelegationResponse,
  ConnectorCatalogEntry as ApiConnectorCatalogEntry,
  ConnectorInstallationInfo as ApiConnectorInstallationInfo,
  CredentialInfo as ApiCredentialInfo,
  FilePosition,
  FileResourceDirectory,
  ScheduleInfo,
  SessionInfo as ApiSessionInfo,
  SubagentDefinition as ApiSubagentDefinition,
  SubagentRun as ApiSubagentRun,
  SessionStatus as ApiSessionStatus,
  RuntimeMetadata,
  WikiJobCard,
} from "../api";

export type BackendCatalogRead =
  | { status: "idle" | "loading" | "failed" }
  | { status: "ready"; catalog: BackendCatalog };

export interface FileViewerIntent {
  id: number;
  sessionId: string;
  path: string;
  mode?: "command" | "description" | "edit" | "unsupported" | "picker";
  description?: string;
  accountGeneration: number;
  foregroundSessionId: string | null;
  foregroundView: MainView;
  // Omitted uses the command's position. Null clears it on reload.
  position?: FilePosition | null;
  source?: string;
  sourceDirectory?: FileResourceDirectory;
}

export type FileViewerOptions = Pick<FileViewerIntent, "mode" | "description" | "position" | "source" | "sourceDirectory">;

let nextFileViewerId = 0;

export function isCurrentFileViewer(viewer: FileViewerIntent): boolean {
  const state = useSessionStore.getState();
  return state.viewer === viewer && state.accountGeneration === viewer.accountGeneration;
}

function viewerForForeground(state: SessionStore, view: MainView, sessionId = state.activeSessionId) {
  const { viewer } = state;
  return viewer?.foregroundView === view && viewer.foregroundSessionId === sessionId ? viewer : null;
}

const sessionForgottenListeners = new Set<(id: string) => void>();
export function onSessionForgotten(listener: (id: string) => void): () => void {
  sessionForgottenListeners.add(listener);
  return () => { sessionForgottenListeners.delete(listener); };
}

interface AcceptedTextConsumer { sessionId: string; account: number; notify: () => void }
// Only openings waiting for their one timeout recovery subscribe. The original
// acceptance paths notify without retaining a body or publishing another store.
const acceptedTextConsumers = new Set<AcceptedTextConsumer>();
const NO_TEXT_CONSUMERS: readonly AcceptedTextConsumer[] = [];
export function observeAcceptedText(sessionId: string, account: number, notify: () => void): () => void {
  const consumer = { sessionId, account, notify };
  acceptedTextConsumers.add(consumer);
  return () => { acceptedTextConsumers.delete(consumer); };
}
function textConsumers(sessionId: string, account: number): readonly AcceptedTextConsumer[] {
  if (!acceptedTextConsumers.size) return NO_TEXT_CONSUMERS;
  return [...acceptedTextConsumers].filter((consumer) => consumer.sessionId === sessionId && consumer.account === account);
}
function notifyAcceptedText(consumers: readonly AcceptedTextConsumer[]) {
  for (const consumer of consumers) {
    if (acceptedTextConsumers.has(consumer) && consumer.account === useSessionStore.getState().accountGeneration) consumer.notify();
  }
}

const utf8Encoder = new TextEncoder();
const streamingBytes = (value: unknown) => utf8Encoder.encode(JSON.stringify(value)).length;
const streamingEntryBytes = (key: string, value: unknown) => streamingBytes(key) + 1 + streamingBytes(value);
const streamingTotalBytes = (count: number, entrySum: number) => 2 + entrySum + Math.max(0, count - 1);
const streamingItemBudgets = new WeakMap<Record<string, StreamingItem>, { entries: Map<string, number>; entrySum: number }>();
// Private facts follow the lifetime of each displayed preview.
const streamingFacts = new WeakMap<{ content: string }, { truncated: boolean; arrival: symbol; historyHigh?: number }>();

export function streamingTranscriptSource(preview: { content: string }) {
  const facts = streamingFacts.get(preview);
  return { text: facts?.truncated ? preview.content.slice(0, -1) : preview.content, historyHigh: facts?.historyHigh };
}

function streamingPreview(previous: { content: string } | undefined, chunk: string, budget: number, omitted = false) {
  const truncated = previous && streamingFacts.get(previous)?.truncated;
  if (previous && (truncated || !chunk)) return { content: previous.content, truncated: truncated ?? false };
  const value = (previous?.content ?? "") + chunk;
  if (!omitted && streamingBytes(value) <= budget) return { content: value, truncated: false };
  let low = 0, high = Math.min(value.length, budget);
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (streamingBytes(value.slice(0, middle) + "…") <= budget) low = middle;
    else high = middle - 1;
  }
  if (low && /[\uD800-\uDBFF]/.test(value[low - 1])) low--;
  return { content: value.slice(0, low) + "…", truncated: true };
}

export interface StreamingReadBasis {
  root: symbol | undefined;
  native: Record<string, symbol | undefined>;
}

export function captureStreamingRead(sessionId: string): StreamingReadBasis {
  const { streamingText, streamingItems } = useSessionStore.getState();
  const root = streamingText[sessionId];
  return {
    root: root && streamingFacts.get(root)?.arrival,
    native: Object.fromEntries(Object.entries(streamingItems[sessionId] ?? {}).map(([key, item]) =>
      [key, streamingFacts.get(item)?.arrival])),
  };
}
const subagentUpdates = new WeakMap<SubagentRun, symbol>();
const delegationUpdates = new WeakMap<Delegation, symbol>();
const newestRoundFirst = (a: Delegation, b: Delegation) => b.created_at.localeCompare(a.created_at);

// Re-export contract types under the names the rest of the frontend
// already uses. Source of truth is `web/src/api/contracts.ts`, regenerated
// from FastAPI's openapi.json via `bun run generate:contracts`.
export type SessionStatus = ApiSessionStatus;
export type SessionInfo = ApiSessionInfo;
export type SubagentRun = ApiSubagentRun & { display_truncated?: boolean; acp_subagent_invocation?: true };
export type SubagentDefinition = ApiSubagentDefinition;
export type Agent = ApiAgentRead;
export type Application = ApiApplicationRead;
export type BackendKind = ApiBackendKind;
export type CredentialInfo = ApiCredentialInfo;
export type ConnectorCatalogEntry = ApiConnectorCatalogEntry;
export type ConnectorInstallationInfo = ApiConnectorInstallationInfo;
export type Schedule = ScheduleInfo;
export type AttachmentMetadata = ApiAttachmentMetadata;

// An ID-only archive establishes membership, but its row keeps the timestamp
// of the last complete Agent. Replacing the row with a complete one ends this state.
const agentsArchivedById = new WeakSet<Agent>();

function compareAgentVersion(agent: Agent, previous: Agent | undefined): -1 | 0 | 1 | undefined {
  if (!agent.updated_at || !previous?.updated_at) return;
  if (agent.updated_at === previous.updated_at) return 0;
  return agent.updated_at < previous.updated_at ? -1 : 1;
}

function mergeAgentObservation(agent: Agent, previous: Agent | undefined, request: AgentRequest,
  scope: AgentRequest["scope"]): Agent | undefined {
  if (scope === "live" && agent.archived) return;
  const version = compareAgentVersion(agent, previous);
  if (version === -1) return;
  // The timestamp can supersede request order only for two complete rows.
  const newer = version === 1 && previous && !agentsArchivedById.has(previous);
  if (!newer && (!canApplyAgentObservation(agent.id, request) || !agentSnapshotCovers(request, scope, agent.archived))) return;
  return previous && !agent.archived && agentOrderIsProtected(agent.id, request, true)
    ? { ...agent, pin_order: previous.pin_order } : agent;
}

// `Message` is a UI-only shape: it's how WS events are normalized for
// rendering, not 1-to-1 with `MessageContent` from the contract (which has
// `content: unknown` because tool_result can carry arbitrary JSON). Leave
// hand-rolled.
export interface Message {
  root_text?: RootRange | null;
  body_state?: "inline" | "preview";
  detail_ref?: string | null;
  identity_unavailable?: boolean;
  native_item_type?: "fileChange" | null;
  acp_subagent_invocation?: true | null;
  role: "user" | "assistant" | "system" | "tool";
  type: string;
  content?: string;
  compaction?: import("../lib/acpCompaction").AcpCompactionPatch;
  compactionView?: import("../lib/acpCompaction").AcpCompactionView;
  acpMessageParts?: Message[];
  outcome?: import("../lib/turnOutcome").TurnOutcome;
  recovery?: import("../lib/turnOutcome").TurnRecovery;
  tool_name?: string;
  tool_input?: Record<string, unknown>;
  tool_use_id?: string;
  tool_patch?: ToolPatch;
  tool_patch_omitted?: ToolPatchField[] | null;
  tool_preview_omitted?: ("content" | "tool_input")[] | null;
  tool_context?: MessageInput[] | null;
  tool_context_refs?: import("../api/contracts").components["schemas"]["BrowserToolContextRef"][] | null;
  tool_context_deferred?: boolean | null;
  tool_context_complete?: boolean;
  tool_context_reference?: boolean;
  tool_receipt_deferred?: boolean;
  tool_raw_input?: unknown;
  tool_raw_output?: unknown;
  tool_content?: unknown[];
  tool_output_capture?: Record<string, unknown>;
  tool_writers?: Partial<Record<ToolPatchField, Message>>;
  tool_call_complete?: boolean;
  tool_records?: Message[];
  tool_output_message?: Message;
  /** Within a mounted transcript, a paged opener can join an existing result reader. */
  tool_result_anchor?: number;
  /** Display projection of helper entries attached to a visible parent tool. */
  helper_cards?: Message[];
  /** Verified ACP invocation used to display an audit or a dispatched work. */
  helper_invocation?: Message;
  /** Original collaboration records grouped only for chat display. */
  helper_activity?: Message[];
  helper_activity_anchor?: number;
  /** Parent audit evidence for a work entry with its own transcript row. */
  helper_parent?: Message;
  helper_work?: string;
  helper_mount_key?: string;
  runtime_metadata?: RuntimeMetadata | null;
  is_error?: boolean;
  session_id?: string;
  cost?: number;
  // User-uploaded files attached to this message. Present on user
  // messages that the user attached files to (image, PDF, anything).
  // The chat UI renders thumbnails / file chips below the message text.
  attachments?: AttachmentMetadata[];
  // True for a message handed to a turn that was already running
  // (inline-steering.md §12) rather than queued behind it. Live-only: on a
  // reload it's an ordinary user message, which is what it is in the
  // transcript — the distinction only matters while you're watching.
  steered?: boolean;
  // Per-session sequence number, present on messages loaded from the
  // session detail snapshot. Used as the rewind target for "Fork from here"
  // (session-rewind.md §6.1). Absent on freshly-streamed messages until
  // the next detail reload.
  seq?: number;
  // When the row was written, ISO-8601. Revealed on hover (`MessageTime`).
  // Absent for messages written before the column existed and for anything
  // not persisted — both render no time rather than a made-up one.
  created_at?: string;
}

export interface StreamingItem {
  content: string;
  runtime_metadata: RuntimeMetadata;
  kind?: "thinking";
}

export interface MessagePageBasis {
  window: symbol | undefined;
  beforeSeq: number;
}

export type MessagePageResult = { state: "merged"; added: number; replaced?: true } | { state: "obsolete" } |
  { state: "failed"; error: string };

export interface QuestionOption {
  label: string;
  description?: string;
}

export interface QuestionItem {
  question: string;
  header?: string;
  multiSelect?: boolean;
  options?: QuestionOption[] | null;
}

export interface PendingQuestion {
  message_seq?: number | null;
  body_state?: "inline" | "preview";
  detail_ref?: string | null;
  question_id: string;
  questions: QuestionItem[];
  form?: AcpFormInfo;
  deadline?: string | null;
  request_id?: string | null;
  attempt_id?: string | null;
  interaction_policy?: "human" | "unattended" | null;
  wait_mode?: "blocking" | "optional" | "mcp" | null;
  snoozed?: boolean | null;
}

export function questionDraftKey(account: number, sessionId: string, question: PendingQuestion): string {
  return JSON.stringify([account, sessionId, question.request_id ?? null, question.attempt_id ?? null, question.question_id]);
}

type QuestionSnooze =
  | { state: "requested"; commandId: string; error?: string }
  | { state: "superseded"; commandId: string; error?: never }
  | { state: "not_sent"; error?: string };

/** Return `map` without `key`, or `map` itself when the key isn't there.
 * Returning the same object on a miss keeps zustand from waking subscribers
 * for a no-op clear. */
function dropKey<T>(
  map: Record<string, T>,
  key: string
): Record<string, T> {
  if (map[key] === undefined) return map;
  const next = { ...map };
  delete next[key];
  return next;
}

function filterStreamingItems(
  streamingItems: Record<string, Record<string, StreamingItem>>,
  sessionId: string,
  keep: (key: string, item: StreamingItem) => boolean,
): Record<string, Record<string, StreamingItem>> {
  const current = streamingItems[sessionId];
  if (!current) return streamingItems;
  const entries = Object.entries(current);
  const kept = entries.filter(([key, item]) => keep(key, item));
  if (kept.length === entries.length) return streamingItems;
  return { ...streamingItems, [sessionId]: Object.fromEntries(kept) };
}

/** The step trail with `description` appended, when it's actually new.
 * Progress repeats the current step while one tool call runs. */
function appendStep(steps: string[] | undefined, description?: string | null) {
  const trail = steps ?? [];
  if (!description || trail[trail.length - 1] === description) return trail;
  return [...trail, description].slice(-40);
}

/** Drop keys whose value is null/undefined/"" so a partial update merges
 * onto the previous one instead of blanking fields it simply didn't
 * restate — the shape every sub-agent progress event arrives in. */
function prune<T extends object>(value: T): Partial<T> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(value)) {
    if (v !== null && v !== undefined && v !== "") out[k] = v;
  }
  return out as Partial<T>;
}

/** What the main pane shows. Octopus has no URL router, so this is the
 * routing state. The manage views (schedules/connectors/harness) are full
 * pages in the main area rather than dialogs, and the create views are
 * full-page forms — both per the console design. */
export type MainView =
  | "chat"
  | "application"
  | "application-create"
  | "agent-form"
  | "schedules"
  | "connectors"
  | "harness"
  | "monitor"
  | "usage"
  | "account";

export type PageTab = "all" | "form";

export interface Identity {
  label: string;
  user_id: string | null;
  is_admin: boolean;
}

type DispatchReadStart = Pick<SessionStore, "accountGeneration" | "dispatchGeneration" | "dispatchStates" | "executionObservations">;

type WikiJobTarget = Pick<WikiJobCard, "job_id" | "vault_id" | "state_version">;
type WikiJobAcceptance = Pick<WikiJobCard, "attempt" | "state_version"> & { order: number };
type WikiJobConfirmations = Record<string, { accepted: WikiJobAcceptance; confirmedBy: ReadonlySet<string> }>;
type WikiJobReadStart = { generation: string | null; confirmations: WikiJobConfirmations };

export function wikiJobConfirmationKey(generation: string, card: WikiJobCard) {
  return JSON.stringify([generation, card.vault_id, card.job_id]);
}

export interface ToolHistoryReadScope {
  account: number;
  window: symbol | undefined;
  connected: boolean;
  service: string | null;
}

interface SessionStore {
  contextStates: Record<string, { generation: string; state: ContextState | null; pending: boolean }>;
  applyContextState: (sessionId: string, generation: string, value: unknown, start?: DispatchReadStart, pending?: boolean) => boolean;
  activeAttempts: Record<string, ActiveAttempt>;
  setActiveAttempt: (sessionId: string, attempt: ActiveAttempt | null) => void;
  // Live execution observations, including absent -> present -> absent.
  // HTTP snapshots use this baseline without claiming a new live observation.
  executionObservations: Record<string, number>;
  applyExecutionSnapshot: (sessionId: string, detail: Record<string, unknown>, start: DispatchReadStart, predecodedSnapshot?: DispatchState | null) => boolean;
  controlCommands: Record<string, ControlCommandStatus>;
  setControlCommand: (command: ControlCommandStatus) => void;
  dismissControlCommand: (id: string) => void;
  token: string;
  accountGeneration: number;
  setToken: (t: string) => void;

  /** Who this browser is signed in as (multi-tenancy.md §3), or null before
   * the answer arrives. Held here rather than fetched per component because
   * two of them need it — the account row shows the username, and the
   * sidebar hides the operator-only Monitor page from everybody else. */
  identity: Identity | null;
  setIdentity: (i: Identity | null) => void;

  // Agents own sessions and schedules (agent-refactor.md). The sidebar
  // is two-pane: pick an agent, then see its sessions. `activeAgentId`
  // drives the session/schedule filters.
  agents: Agent[];
  archivedAgents: Agent[];
  archivedAgentsRead: { loaded: boolean; loading: boolean; invalidated: boolean; error: string | null };
  beginAgentRequest: (scope?: AgentRequest["scope"]) => AgentRequest;
  endAgentRequest: (request: AgentRequest) => void;
  applyAgentSnapshot: (agents: Agent[], request: AgentRequest, scope?: AgentRequest["scope"]) => void;
  applyAgentOrder: (ids: string[], request: AgentRequest) => void;
  confirmAgentOrder: (ids: string[], request: AgentRequest) => void;
  finishAgentOrder: (request: AgentRequest) => void;
  upsertAgent: (a: Agent, request?: AgentRequest) => void;
  applyAgentObservation: (agent: Agent, request: AgentRequest) => void;
  archiveAgentFromId: (id: string) => boolean;
  removeAgent: (id: string, request?: AgentRequest) => void;
  activeAgentId: string | null;
  setActiveAgentId: (id: string | null) => void;

  // Applications (applications.md §7) — agent-built static web apps listed
  // in the sidebar and rendered in the main pane. WS `application_*` events
  // enter ApplicationList, which also owns snapshots and operation receipts.
  applications: Application[];
  archivedApplications: Application[];
  applicationReads: Record<"live" | "archived", ListReadState>;
  applicationPinOrder: string[] | null;
  applicationOrdering: boolean;

  // What the main pane shows. Octopus has no URL router, so this is the
  // routing state: "chat" (the session transcript), "application" (the
  // selected app's iframe), "application-create" (the new-app form).
  // `setActiveSessionId` flips it back to "chat" so every existing call site
  // that selects a session gets the behavior for free.
  mainView: MainView;
  usageGeneration: number;
  activeApplicationId: string | null;
  // Which agent the agent form is editing; null = the new-agent draft.
  editingAgentId: string | null;
  // Identifies a single opening, including reopening the same Agent in one batch.
  agentFormGeneration: number;
  // Which tab the Agents / Applications page is on (sidebar-pins.md §6):
  // "all" lists every agent or application, "form" creates or edits one.
  // Store state rather than the page's own, so whoever opens the page (the
  // sidebar's "+", the account menu's agent settings) decides the tab.
  pageTab: PageTab;
  setPageTab: (tab: PageTab) => void;
  openApplication: (id: string) => void;
  openApplicationCreate: () => void;
  openAgentForm: (agentId?: string | null) => void;
  // Unpinned applications whose build failed while nobody was looking at
  // them; the sidebar shows them until they're opened (sidebar-pins.md §5).
  unseenFailedApplications: string[];
  noteApplicationFailed: (id: string) => void;
  openManage: (
    view: "schedules" | "connectors" | "harness" | "monitor" | "usage" | "account"
  ) => void;
  showChat: () => void;

  backendCatalog: BackendCatalogRead;

  sessions: SessionInfo[];
  sessionRead: ListReadState;
  // Explicit, account-local archive relationships; SessionList owns updates.
  sessionSuccessors: Record<string, string>;
  setSessions: (s: SessionInfo[]) => void;
  updateSessionStatus: (id: string, status: SessionStatus) => void;

  // Mirror of `archived=true` rows from `GET /api/sessions?include_archived=true`.
  // SessionList fetches into this lazily when the user expands the
  // archived section; ChatView reads it so it can detect when the
  // active session is archived (show read-only banner, hide input).
  archivedSessions: SessionInfo[];
  setArchivedSessions: (s: SessionInfo[]) => void;

  activeSessionId: string | null;
  setActiveSessionId: (id: string | null) => void;
  forgetSession: (id: string) => void;

  messages: Record<string, Message[]>;
  addMessage: (sessionId: string, msg: MessageInput) => boolean;
  attachToolContext: (sessionId: string, body: MessageInput, scope: ToolHistoryReadScope) => void;
  setMessages: (sessionId: string, msgs: MessageInput[]) => void;
  installTranscript: (sessionId: string, snapshot: {
    messages: MessageInput[]; high: number; oldestSeq: number | null; hasMore: boolean;
    pendingRoot?: RootCommit;
  }, streamingBasis?: StreamingReadBasis) => boolean;
  rootTextPending: Record<string, RootCommit>;
  // The transcript arrives windowed to the most recent messages
  // (polish-2026-09.md §4 B2): `oldestSeq` is the lowest seq held for a
  // session and the cursor the next page asks from, `hasMoreMessages` whether
  // there is anything before it. Both come from the snapshot, so a session
  // whose whole transcript fits has `hasMoreMessages: false` and never asks.
  oldestSeq: Record<string, number | null>;
  hasMoreMessages: Record<string, boolean>;
  messageWindows: Record<string, symbol | undefined>;
  // Necessary history read failure, independent of execution/auxiliary reads.
  transcriptReadErrors: Record<string, string>;
  setTranscriptReadError: (sessionId: string, error: string | null, start: { accountGeneration: number }) => void;
  // Accept a page only into the window it extends, in one store update.
  prependMessages: (
    sessionId: string,
    msgs: MessageInput[],
    oldestSeq: number | null,
    hasMore: boolean,
    basis: MessagePageBasis,
    beforePublish?: (pageSize: number, cursor: number) => boolean,
  ) => MessagePageResult;

  // Installed snapshot coverage, never advanced by individual WS rows.
  // A live maximum cannot prove that an unseen lower seq was published.
  // The WS reducer also checks identities in the current message window.
  lastAppliedSeq: Record<string, number>;

  schedules: Schedule[];
  scheduleRead: ListReadState;

  credentials: CredentialInfo[];
  credentialGeneration: number;
  credentialRead: ListReadState;

  // Connector catalog and installations (connectors.md). AgentFormPage owns
  // its enablement draft, backed by the agent connector routes.
  connectorCatalog: ConnectorCatalogEntry[];
  connectorCatalogRead: ListReadState;
  connectorInstallations: ConnectorInstallationInfo[];
  connectorRead: ListReadState;

  // Text the model is streaming right now, per session, accumulated from
  // `assistant_delta` frames and dropped the moment the completed block
  // arrives. Never persisted, never part of `messages`.
  streamingText: Record<string, StreamingRoot>;
  // At most one displaced, already bounded ACP prefix per history window.
  // Only a saved row can consume it. It is never another live stream.
  displacedRoot: Record<string, RootPreview>;
  mergeRootText: (sessionId: string, fragment: RootPreview | undefined, recovered: boolean, commit?: RootCommit) => boolean;
  streamingItems: Record<string, Record<string, StreamingItem>>;
  appendStreamingText: (sessionId: string, chunk: string, metadata?: RuntimeMetadata, thinkingBlock?: string) => void;
  clearStreamingText: (sessionId: string, attempt?: AttemptIdentity) => void;

  // Sub-agents running inside the current turn, per session, keyed by the
  // tool call that spawned them (native-subagents.md §4). Live UI state, like
  // `streamingText`: the durable record is the Task / collab tool call in
  // `messages`. Kept after completion so the card can show the summary, and
  // re-seeded from the session snapshot on reconnect.
  subagents: Record<string, Record<string, SubagentRun>>;
  upsertSubagent: (sessionId: string, run: SubagentRun) => void;
  setSubagents: (sessionId: string, runs: SubagentRun[], baseline?: Record<string, SubagentRun>, advanceOnly?: boolean) => void;

  dispatchStates: Record<string, DispatchState>;
  dispatchUnavailable: Record<string, boolean>;
  setDispatchUnavailable: (sessionId: string, unavailable: boolean,
    start?: DispatchReadStart) => void;
  wikiJobs: Record<string, WikiJobCard[]>;
  wikiJobReadErrors: Record<string, string>;
  wikiJobDirty: Record<string, Record<string, WikiJobTarget>>;
  wikiJobConfirmations: WikiJobConfirmations;
  invalidateWikiJob: (sessionId: string, target: WikiJobTarget) => void;
  acceptWikiJob: (card: WikiJobCard, generation: string, order: number) => void;
  mergeWikiJobs: (sessionId: string, cards: WikiJobCard[], atStart?: WikiJobReadStart) => void;
  dispatchGeneration: string | null;
  retiredDispatchGenerations: string[];
  sessionMembership: Record<string, { generation: string; revision: number }>;
  applyDispatchState: (sessionId: string, state: unknown, start?: DispatchReadStart) => boolean;

  // Deferred /fork requests (session-fork.md). When `/fork` is typed
  // while a session is busy, we record the intent here instead of erroring;
  // a watcher fires the duplicate once the session goes idle + drained.
  // Keyed by the PARENT session id → the requested label (null = default
  // name). Tab-scoped (not persisted) — closing the tab drops it.
  pendingForks: Record<string, { label: string | null }>;
  setPendingFork: (sessionId: string, label: string | null) => void;
  clearPendingFork: (sessionId: string) => void;

  // Active AskUserQuestion prompts waiting for the user's answer.
  pendingQuestions: Record<string, PendingQuestion[]>;
  questionDrafts: Record<string, QuestionDraft>;
  questionSnoozes: Record<string, Record<string, QuestionSnooze>>;
  closedQuestionIds: Record<string, Record<string, true>>;
  setPendingQuestions: (sessionId: string, qs: PendingQuestion[]) => void;
  addPendingQuestion: (sessionId: string, q: PendingQuestion) => void;
  removePendingQuestion: (sessionId: string, questionId: string) => void;

  connected: boolean;
  setConnected: (c: boolean) => void;

  // The App-level viewer reads this slot. Each open owns its session, file
  // path, selected source, relative document directory and position.
  viewer: FileViewerIntent | null;
  openViewer: (sessionId: string, path: string, options?: FileViewerOptions) => void;
  closeViewer: () => void;

  // Cross-turn background tasks. Keyed by sessionId → list of tasks
  // (most-recent last as they arrive over WS / from snapshot fetch).
  // The BgTaskChip in chat looks each task up by id; it lives next
  // to the `mcp__bg__run` tool_use block that started it.
  bgTasks: Record<string, BgTask[]>;
  upsertBgTask: (sessionId: string, task: BgTask, baseline?: BgTask | null, advanceOnly?: boolean) => void;
  applyBgTaskEvent: (event: BgTaskEvent) => void;
  setBgTasks: (sessionId: string, tasks: BgTask[], baseline?: BgTask[], claim?: (id: string) => boolean) => void;
  bgTaskReadFailures: Record<string, ReadonlyMap<string, string>>;
  setAuxiliaryTaskFailure: (sessionId: string, taskId: string, message: string | undefined) => void;
  clearAuxiliaryTaskFailures: (sessionId: string) => void;
  sessionAuxiliaryErrors: Record<string, string>;
  setSessionAuxiliaryError: (sessionId: string, error: string | null) => void;

  // Agent-to-agent delegations spawned by a parent session.
  // Per-parent card snapshots include exact historical reads outside
  // the server window. Each card matches both delegation_id and work_id.
  delegations: Record<string, Delegation[]>;
  // Only an accepted collection sets membership and order. Details share the rows above.
  delegationWindow: Record<string, string[]>;
  setDelegations: (parentSessionId: string, ds: Delegation[], baseline?: Delegation[], advanceOnly?: boolean,
    windowKeys?: string[] | null) => void;
  upsertDelegation: (parentSessionId: string, round: Delegation) => void;

  // Sidebar visibility toggle for `origin === "delegation"` sessions.
  // Hidden by default so heavy fan-out doesn't flood the agent list;
  // toggle persists in localStorage so the user's preference sticks
  // across reloads.
  showDelegations: boolean;
  setShowDelegations: (v: boolean) => void;

  // Whether the sidebar is folded down to its icon rail. Persisted, unlike
  // the per-agent fold state: folding the whole sidebar is a statement about
  // how you want to work ("give the main pane the room"), not a transient
  // navigation step, so it should survive a reload.
  sidebarCollapsed: boolean;
  setSidebarCollapsed: (v: boolean) => void;

  // The mobile drawer. On a phone the sidebar is a slide-over, so *picking*
  // something has to put it away again — leaving it open means every
  // navigation ends with the thing you just chose hidden behind the menu you
  // chose it from. It lives here rather than in App's local state so the
  // close can happen inside the navigation actions themselves, where it
  // can't be forgotten (mobile.md §2).
  sidebarOpen: boolean;
  setSidebarOpen: (v: boolean) => void;

}

// Live events may omit summary fields the card has yet to observe.
type BgOptionalField = "exit_code" | "truncated" | "idle_timeout_seconds" | "timeout_seconds"
  | "stop_reason" | "delivery_disposition" | "delivery_error"
  | "output_preview" | "has_output" | "preview_truncated";
export type BgTask = Omit<ApiBgTaskSummaryResponse, BgOptionalField>
  & Partial<Pick<ApiBgTaskSummaryResponse, BgOptionalField>>;

export function bgTaskPreviewText(text: string, limit: number): string {
  let end = 0;
  for (const character of text) {
    if (limit === 0) return text.slice(0, end);
    end += character.length;
    limit--;
  }
  return text;
}

type BgTaskEvent = Extract<WsEvent, { type: "bg_started" | "bg_completed" | "bg_delivery" }>;
const bgCompletionFields = ["exit_code", "completed_at", "stop_reason", "truncated"] as const;
const bgDeliveryFields = ["delivery_disposition", "delivery_error"] as const;
const bgPreviewFields = ["output_preview", "has_output", "preview_truncated"] as const;
type BgEventField = (typeof bgCompletionFields | typeof bgDeliveryFields)[number];
// Only a WS event carrying a field advances its marker. Snapshots inherit the
// markers so an in-flight read cannot undo a newer observation of that field.
const bgFieldUpdates = new WeakMap<BgTask, Partial<Record<BgEventField, symbol>>>();

type BgTaskSource = { baseline?: BgTask | null; advanceOnly?: boolean } | { event: BgTaskEvent["type"] };

function mergeBgTask(previous: BgTask, patch: Partial<BgTask>, source: BgTaskSource): BgTask {
  const terminal = previous.status !== "running" && previous.status !== "pending";
  const replacesStatus = patch.status !== undefined && patch.status !== previous.status;
  const keepStatus = replacesStatus && (terminal || previous.status === "running" && patch.status === "pending");
  const markers = bgFieldUpdates.get(previous);
  const updated = { ...previous, ...patch };

  if ("event" in source) {
    if (keepStatus) return previous;
    const observed = { ...markers };
    const arrival = Symbol();
    const fields = source.event === "bg_completed" ? bgCompletionFields
      : source.event === "bg_delivery" ? bgDeliveryFields : [];
    for (const field of fields) {
      if (patch[field] !== undefined) observed[field] = arrival;
      else if (source.event === "bg_completed" && !terminal) {
        // Values from the running row provide no evidence about its outcome.
        Object.assign(updated, { [field]: undefined });
      }
    }
    if (source.event === "bg_completed" && !terminal) {
      for (const field of bgPreviewFields) delete updated[field];
    }
    bgFieldUpdates.set(updated, observed);
  } else {
    const basis = source.baseline ? bgFieldUpdates.get(source.baseline) : undefined;
    if (keepStatus) updated.status = previous.status;
    for (const field of bgCompletionFields) {
      if (keepStatus || terminal && previous[field] !== undefined &&
          (source.advanceOnly || markers?.[field] !== basis?.[field])) {
        Object.assign(updated, { [field]: previous[field] });
      }
    }
    for (const field of bgDeliveryFields) {
      if (source.advanceOnly || markers?.[field] !== basis?.[field]) {
        Object.assign(updated, { [field]: previous[field] });
      }
    }
    if (keepStatus || source.advanceOnly && previous.output_preview !== undefined && !replacesStatus) {
      for (const field of bgPreviewFields) {
        Object.assign(updated, { [field]: previous[field] });
      }
    } else if (replacesStatus && isTerminalBgStatus(patch.status) && patch.output_preview === undefined) {
      for (const field of bgPreviewFields) delete updated[field];
    }
    if (markers) bgFieldUpdates.set(updated, markers);
  }
  return updated;
}

function isTerminalBgStatus(status: BgTask["status"] | undefined): boolean {
  return status !== undefined && status !== "running" && status !== "pending";
}

function mergeBgTaskSnapshot(previous: BgTask, task: BgTask, baseline: BgTask | null | undefined, advanceOnly: boolean) {
  if (previous.started_at !== task.started_at) return advanceOnly ? previous : task;
  return mergeBgTask(previous, task, { baseline, advanceOnly });
}

// Live record of an agent-to-agent delegation, mirrored from
// `GET /api/sessions/{parent}/delegations`. Used by the delegation
// request/event cards in chat and by the sidebar inbound badge.
// (agent-collaboration.md §6)
export type Delegation = Omit<ApiDelegationResponse,
  "recording_state" | "work_id" | "terminal_disposition" | "terminal_delivery_error"
> & Partial<Pick<ApiDelegationResponse,
  "work_id" | "terminal_disposition" | "terminal_delivery_error"
>>;

function sameActivityAttempt(current: DispatchState | undefined, next: DispatchState) {
  return current?.generation === next.generation && current.active_request_id === next.active_request_id &&
    !!next.activity && current.activity?.attempt_id === next.activity.attempt_id;
}

function dispatchUpdate(s: SessionStore, sessionId: string, snapshot: DispatchState, start?: DispatchReadStart): Partial<SessionStore> | null {
  if (start && start.accountGeneration !== s.accountGeneration) return null;
  if (s.retiredDispatchGenerations.includes(snapshot.generation)) return null;
  if (start && start.dispatchGeneration !== s.dispatchGeneration && snapshot.generation !== s.dispatchGeneration) return null;
  const changed = s.dispatchGeneration !== null && s.dispatchGeneration !== snapshot.generation;
  const previous = changed ? undefined : s.dispatchStates[sessionId];
  if (previous && snapshot.revision < previous.revision) return null;
  const errors = { ...(changed ? {} : s.dispatchUnavailable) };
  delete errors[sessionId];
  return {
    dispatchGeneration: snapshot.generation,
    ...(s.dispatchGeneration !== snapshot.generation ? { bgTaskReadFailures: {} } : {}),
    ...(changed ? { activeAttempts: {}, executionObservations: {}, closedQuestionIds: {}, pendingQuestions: {}, questionSnoozes: {},
      sessionMembership: {}, sessionAuxiliaryErrors: {}, streamingText: {}, streamingItems: {}, displacedRoot: {}, rootTextPending: {}, contextStates: {} } : {}),
    retiredDispatchGenerations: changed ? [...s.retiredDispatchGenerations, s.dispatchGeneration!] : s.retiredDispatchGenerations,
    // Equal revision confirms content and invalidates earlier read failures.
    dispatchStates: { ...(changed ? {} : s.dispatchStates),
      [sessionId]: previous?.revision === snapshot.revision ? { ...previous } : snapshot },
    dispatchUnavailable: errors,
  };
}

function projectPendingQuestions(state: SessionStore, sessionId: string, pending: PendingQuestion[]): Partial<SessionStore> {
  const pendingQuestions = pending.length
    ? { ...state.pendingQuestions, [sessionId]: pending }
    : dropKey(state.pendingQuestions, sessionId);
  const previous = state.questionSnoozes[sessionId];
  if (!previous) return { pendingQuestions };
  const activeKeys = new Set(pending.map((question) => questionDraftKey(state.accountGeneration, sessionId, question)));
  const snoozes = Object.entries(previous);
  const retained = snoozes.filter(([key]) => activeKeys.has(key));
  if (retained.length === snoozes.length) return { pendingQuestions };
  return { pendingQuestions, questionSnoozes: retained.length
    ? { ...state.questionSnoozes, [sessionId]: Object.fromEntries(retained) }
    : dropKey(state.questionSnoozes, sessionId) };
}

function settledQuestions(state: SessionStore, sessionId: string, messages: MessageInput[]): Partial<SessionStore> {
  const ids = messages.filter((message) =>
    (message.type === "question_answer" || message.type === "question_closed") && message.tool_use_id
  ).map((message) => message.tool_use_id!);
  if (!ids.length) return {};
  const closed = { ...state.closedQuestionIds[sessionId], ...Object.fromEntries(ids.map((id) => [id, true as const])) };
  const pending = (state.pendingQuestions[sessionId] || []).filter((question) => !closed[question.question_id]);
  return {
    ...projectPendingQuestions(state, sessionId, pending),
    closedQuestionIds: { ...state.closedQuestionIds, [sessionId]: closed },
  };
}

function hasTerminalFor(messages: MessageInput[], identity: AttemptIdentity | undefined): boolean {
  return Boolean(identity && messages.some((message) =>
    message.type === "result" && sameAttempt(readAttemptIdentity(message), identity)));
}

interface StreamingAdmission {
  terminals: Set<string>;
  collectedItems: Set<string>;
}

// Saved windows are immutable. Admission facts can expire with the array that
// supplied them, independent of which sessions or attempts are still active.
const admissionsByHistory = new WeakMap<Message[], StreamingAdmission>();
const attemptKey = (identity: AttemptIdentity) => JSON.stringify([identity.request_id, identity.attempt_id]);

// A saved thinking block stays closed for its active attempt even when paging
// replaces the transcript. If the index fills, suppress previews for that attempt.
const thinkingSeals = new WeakMap<ActiveAttempt, { keys: Set<string>; size: number; saturated: boolean }>();
// ACP commits are ordered. A single maximum also seals blocks paged out of
// the current window, and expires with the original attempt.
const rootSeals = new WeakMap<ActiveAttempt, number>();

function sealRoot(active: ActiveAttempt | undefined, block?: RootRange | RootCommit | null) {
  if (active && block && sameAttempt(active, block)) {
    rootSeals.set(active, Math.max(block.block_seq, rootSeals.get(active) ?? -1));
  }
}

function matchesCommit(commit: RootCommit | undefined, row?: MessageInput) {
  return !!commit && row?.seq === commit.committed_seq && sameBlock(commit, row.root_text);
}

function rememberSavedBlocks(attempt: ActiveAttempt | undefined, rows: MessageInput[]) {
  if (!attempt) return;
  rememberThinkingSeals(attempt, rows);
  for (const row of rows) sealRoot(attempt, row.root_text);
}

// History can precede either form of attempt confirmation (detail or WS).
// Seed the new owner from those rows once, retaining seals on re-confirmation.
function confirmedAttempt(attempt: ActiveAttempt, current?: ActiveAttempt, history?: Message[]) {
  if (current && sameAttempt(attempt, current)) return current;
  if (history) rememberSavedBlocks(attempt, history);
  return attempt;
}

function rememberThinkingSeals(attempt: ActiveAttempt | undefined, rows: MessageInput[]) {
  if (!attempt) return;
  const seals = thinkingSeals.get(attempt) ?? { keys: new Set<string>(), size: 0, saturated: false };
  if (seals.saturated) return;
  for (const row of rows) {
    if (row.type !== "thinking" || row.role !== "assistant" || typeof row.seq !== "number" ||
        !sameAttempt(attempt, readAttemptIdentity(row))) continue;
    const key = savedStreamingItem(row);
    if (!key || seals.keys.has(key)) continue;
    seals.size += key.length;
    if (seals.keys.size >= 1024 || seals.size > 64 * 1024) {
      seals.keys.clear();
      seals.saturated = true;
      break;
    }
    seals.keys.add(key);
  }
  if (seals.size) thinkingSeals.set(attempt, seals);
}

function streamingAdmission(messages: Message[]): StreamingAdmission {
  const cached = admissionsByHistory.get(messages);
  if (cached) return cached;
  const admission: StreamingAdmission = { terminals: new Set(), collectedItems: new Set() };
  for (const message of messages) {
    if (message.type === "result") {
      const attempt = readAttemptIdentity(message);
      if (attempt) admission.terminals.add(attemptKey(attempt));
    } else if (message.role === "assistant") {
      const key = savedStreamingItem(message);
      if (key) admission.collectedItems.add(key);
    }
  }
  admissionsByHistory.set(messages, admission);
  return admission;
}

function savedStreamingItem(message: MessageInput): string | undefined {
  if (message.type === "text") return nativeItemKey(message.runtime_metadata);
  if (message.type === "thinking") return thinkingItemKey(message.runtime_metadata, message.tool_input?.thinking_block_id);
}

// The ordered WS normally delivers the saved row before retiring its preview.
// Across a disconnect, a terminal, retry or later block can beat that row.
// Keep just the last unmatched prefix until the row or window is installed.
function updateRoot(state: SessionStore, sessionId: string, next: StreamingRoot | undefined,
  rows?: MessageInput[], windowChanged = false) {
  const live = state.streamingText[sessionId];
  const previous = state.displacedRoot[sessionId];
  const saved = (span: RootRange) => rows?.some(row => sameBlock(span, row.root_text));
  let pending: RootPreview | undefined = previous;
  if (windowChanged || previous && saved(previous.root_text)) pending = undefined;
  if (!windowChanged && live?.root_text?.prefix_bytes && !sameBlock(live.root_text, next?.root_text) && !saved(live.root_text)) {
    pending = { content: live.content, root_text: live.root_text };
  }
  return {
    streamingText: live === next ? state.streamingText : next
      ? { ...state.streamingText, [sessionId]: next } : dropKey(state.streamingText, sessionId),
    displacedRoot: previous === pending ? state.displacedRoot : pending
      ? { ...state.displacedRoot, [sessionId]: pending } : dropKey(state.displacedRoot, sessionId),
  };
}

function retainStreamingPreviews(state: SessionStore, sessionId: string, keep: (attempt: AttemptIdentity | undefined) => boolean) {
  const root = state.streamingText[sessionId];
  const items = Object.entries(state.streamingItems[sessionId] ?? {});
  const retained = items.filter(([, item]) => keep(item.runtime_metadata));
  return {
    ...updateRoot(state, sessionId, root && !keep(root.attempt) ? undefined : root),
    streamingItems: retained.length === items.length ? state.streamingItems : retained.length
      ? { ...state.streamingItems, [sessionId]: Object.fromEntries(retained) }
      : dropKey(state.streamingItems, sessionId),
  };
}

/** Snapshot coverage also rejects old WS. Installation validity additionally
 * needs cursor metadata, which a raw clear/quarantine withdraws independently. */
export function hasTranscriptBaseline(state: Pick<SessionStore, "lastAppliedSeq" | "oldestSeq" | "hasMoreMessages">, sessionId: string): boolean {
  return state.lastAppliedSeq[sessionId] !== undefined && state.oldestSeq[sessionId] !== undefined &&
    state.hasMoreMessages[sessionId] !== undefined;
}

export function hasEmptyTranscript(
  state: Pick<SessionStore, "lastAppliedSeq" | "oldestSeq" | "hasMoreMessages" | "messages" | "subagents">,
  session: SessionInfo,
): boolean {
  const id = session.id;
  return hasTranscriptBaseline(state, id) && !state.hasMoreMessages[id] && session.status !== "running" &&
    session.transcript_integrity !== "duplicate_seq" && !state.messages[id]?.length &&
    !Object.keys(state.subagents[id] ?? {}).length;
}

/** A live child position can anchor a card but still lacks its saved body. */
export function isHiddenPosition(row: MessageInput | undefined): boolean {
  return row?.body_state === "inline" && (row.type === "thinking" || row.type === "tool_progress") &&
    row.content == null && row.tool_input == null &&
    (row.runtime_metadata == null || row.type === "thinking" && isNativeChild(row.runtime_metadata));
}

function previewHistoryEnd(messages: Message[], snapshotHigh = -1): number {
  // Even a hidden position places any earlier gap before this preview.
  return messages.reduce((high, row) => Math.max(high, row.seq ?? -1), snapshotHigh);
}

function continuousTranscript(previous: Message[], messages: MessageInput[]): boolean {
  const persisted = previous.filter((message) => typeof message.seq === "number");
  const first = messages.find((message) => typeof message.seq === "number")?.seq;
  const seqs = new Set(messages.map((message) => message.seq));
  return first !== undefined && first === persisted[0]?.seq &&
    persisted.every((message) => seqs.has(message.seq));
}

/** Normalized JSON values treat missing optional fields as undefined. */
function sameJsonValue(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true;
  if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
  if (Array.isArray(left) || Array.isArray(right)) {
    return Array.isArray(left) && Array.isArray(right) && left.length === right.length
      && left.every((value, index) => sameJsonValue(value, right[index]));
  }
  const a = left as Record<string, unknown>, b = right as Record<string, unknown>;
  const keys = Object.keys(a).filter(key => a[key] !== undefined);
  return keys.length === Object.keys(b).filter(key => b[key] !== undefined).length
    && keys.every(key => Object.hasOwn(b, key) && sameJsonValue(a[key], b[key]));
}

function savedMessage(message: MessageInput, old?: Message, live?: StreamingRoot, displaced?: RootPreview) {
  const row = keepRootPrefix(normalizeMessage(message), old);
  return keepRootPrefix(row, sameBlock(row.root_text, live?.root_text) ? live : displaced);
}

function shareTranscript(previous: Message[], messages: MessageInput[], root?: StreamingRoot, displaced?: RootPreview): Message[] {
  const sequenced = new Map(previous.filter(row => typeof row.seq === "number").map(row => [row.seq, row]));
  const occurrences = new Set(previous);
  const rows = messages.map(message => {
    // A copied unsequenced notice does not identify the same occurrence,
    // even at the same index. Only its actual retained object can prove that.
    const old = typeof message.seq === "number" ? sequenced.get(message.seq)
      : occurrences.has(message as Message) ? message as Message : undefined;
    if (old && old === message) return old;
    if (old?.root_text && message.identity_unavailable) return old;
    const normalized = savedMessage(message, old, root, displaced);
    return old && sameJsonValue(old, normalized) ? old : normalized;
  });
  return rows.length === previous.length && rows.every((row, index) => row === previous[index]) ? previous : rows;
}

function replaceTranscript(state: SessionStore, sessionId: string, messages: MessageInput[], window: symbol | undefined,
  preserveStreaming: boolean, streamingBasis?: StreamingReadBasis): Partial<SessionStore> {
  rememberThinkingSeals(state.activeAttempts[sessionId], state.messages[sessionId] ?? []);
  const root = state.streamingText[sessionId];
  const active = state.activeAttempts[sessionId];
  rememberSavedBlocks(active, messages);
  const keepRoot = root && (root.root_text ? sameAttempt(root.root_text, active) &&
    root.root_text.block_seq > (active ? rootSeals.get(active) ?? -1 : -1) :
    preserveStreaming || (streamingBasis && streamingFacts.get(root)?.arrival !== streamingBasis.root)) &&
    !hasTerminalFor(messages, root.attempt);
  const items = state.streamingItems[sessionId];
  const retainedItems = items && (preserveStreaming || streamingBasis) ? Object.entries(items).filter(([key, item]) =>
    (preserveStreaming || streamingFacts.get(item)?.arrival !== streamingBasis?.native[key]) &&
    !hasTerminalFor(messages, item.runtime_metadata) &&
    !messages.some((message) => savedStreamingItem(message) === key)) : [];
  return {
    ...settledQuestions(state, sessionId, messages),
    messageWindows: { ...state.messageWindows, [sessionId]: window },
    messages: { ...state.messages, [sessionId]: shareTranscript(state.messages[sessionId] ?? [], messages,
      root, state.displacedRoot[sessionId]) },
    ...updateRoot(state, sessionId, keepRoot ? root : undefined, messages, window !== state.messageWindows[sessionId]),
    streamingItems: retainedItems.length
      ? { ...state.streamingItems, [sessionId]: Object.fromEntries(retainedItems) }
      : dropKey(state.streamingItems, sessionId),
  };
}

function insertMessage<T extends MessageInput>(rows: T[], message: T): void {
  const before = typeof message.seq === "number" ? rows.findIndex((row) =>
    typeof row.seq === "number" && row.seq > message.seq!) : -1;
  rows.splice(before < 0 ? rows.length : before, 0, message);
}

const BROWSER_TOKEN_KEY = "octopus_token";

// A missing entry is empty. An unreadable entry cannot authorize a login change.
function readBrowserValue(key: string): string | null {
  try {
    return window.localStorage.getItem(key) ?? "";
  } catch {
    return null;
  }
}

export function readBrowserToken(): string | null {
  return readBrowserValue(BROWSER_TOKEN_KEY);
}

function writeApplicationCookie(token: string): void {
  const secure = window.location.protocol === "https:" ? "; Secure" : "";
  const expiry = token ? "" : "; Max-Age=0";
  document.cookie = `octopus_app_token=${encodeURIComponent(token)}; Path=/apps; SameSite=Lax${secure}${expiry}`;
}

export const useSessionStore = create<SessionStore>((set, get) => ({
  contextStates: {},
  applyContextState: (sessionId, generation, value, start, pending = false) => {
    const state = readContextState(value);
    if (state === undefined || typeof pending !== "boolean") return false;
    let applied = false;
    set((s) => {
      if (start && start.accountGeneration !== s.accountGeneration || s.retiredDispatchGenerations.includes(generation)
          || s.dispatchGeneration !== null && generation !== s.dispatchGeneration) return s;
      const previous = s.contextStates[sessionId];
      if (previous?.generation === generation) {
        const before = previous.state?.revision ?? 0;
        const incoming = state?.revision ?? 0;
        if (before > incoming || before === incoming && (!pending || previous.pending)) return s;
        if (before === incoming) {
          applied = true;
          return { contextStates: { ...s.contextStates, [sessionId]: { ...previous, pending: true } } };
        }
      }
      applied = true;
      return { contextStates: { ...s.contextStates, [sessionId]: { generation, state, pending } } };
    });
    return applied;
  },
  activeAttempts: {},
  executionObservations: {},
  setActiveAttempt: (sessionId, attempt) => set((s) => ({
    ...(attempt ? retainStreamingPreviews(s, sessionId, (owner) => sameAttempt(attempt, owner)) : {}),
    activeAttempts: attempt ? { ...s.activeAttempts,
      [sessionId]: confirmedAttempt(attempt, s.activeAttempts[sessionId], s.messages[sessionId]),
    } : dropKey(s.activeAttempts, sessionId),
    executionObservations: { ...s.executionObservations, [sessionId]: (s.executionObservations[sessionId] ?? 0) + 1 },
  })),
  applyExecutionSnapshot: (sessionId, detail, start, predecodedSnapshot) => {
    const snapshot = predecodedSnapshot !== undefined ? predecodedSnapshot : readDispatchState(detail.dispatch_state);
    const active = snapshot ? readActiveAttempt(detail.active_attempt, snapshot) : undefined;
    if (!snapshot || active === undefined) {
      const generation = detail.dispatch_state && typeof detail.dispatch_state === "object" && "generation" in detail.dispatch_state
        ? detail.dispatch_state.generation : null;
      if (typeof generation === "string" && get().retiredDispatchGenerations.includes(generation)) return false;
      get().setDispatchUnavailable(sessionId, true, start);
      return false;
    }
    let applied = false;
    set((s) => {
      if (snapshot.generation === s.dispatchGeneration) {
        const observed = start.dispatchGeneration === s.dispatchGeneration ? start.executionObservations[sessionId] ?? 0 : 0;
        if (observed !== (s.executionObservations[sessionId] ?? 0)) return s;
      }
      // A detail can confirm the same execution behind a newer live sample.
      // Keep its newer queue and timestamp together. Starts, ends and retries
      // still invalidate the read through executionObservations above.
      const current = s.dispatchStates[sessionId];
      const newer = sameActivityAttempt(current, snapshot) && current.revision > snapshot.revision;
      const patch = dispatchUpdate(s, sessionId, newer ? current : snapshot, start);
      if (!patch) return s;
      if (patch.dispatchStates?.[sessionId].active_request_id !== snapshot.active_request_id) return s;
      const attempts = patch.activeAttempts ?? s.activeAttempts;
      // Detail can see the replacement before attempt_started. Preserve
      // unidentified legacy text and retire confirmed older owners here.
      const previews = active && !patch.streamingText && !sameAttempt(attempts[sessionId], active)
        ? retainStreamingPreviews(s, sessionId, (owner) => !owner || sameAttempt(active, owner)) : {};
      applied = true;
      return { ...patch, ...previews, activeAttempts: active ? { ...attempts,
        [sessionId]: confirmedAttempt(active, attempts[sessionId], patch.streamingText ? undefined : s.messages[sessionId]),
      } : dropKey(attempts, sessionId) };
    });
    return applied;
  },
  controlCommands: {},
  setControlCommand: (command) => set((s) => ({ controlCommands: { ...s.controlCommands, [command.id]: command } })),
  dismissControlCommand: (id) => set((s) => ({ controlCommands: dropKey(s.controlCommands, id) })),
  identity: null,
  setIdentity: (identity) => {
    const current = get();
    if (identity && current.identity && identity.user_id !== current.identity.user_id) {
      set({ ...useSessionStore.getInitialState(), token: current.token, identity,
        accountGeneration: current.accountGeneration + 1,
        showDelegations: current.showDelegations, sidebarCollapsed: current.sidebarCollapsed });
    } else set({ identity });
  },

  token: readBrowserToken() ?? "",
  accountGeneration: 0,
  setToken: (token) => {
    void commitBrowserLogin(token).catch(() => console.error("Could not update browser login storage"));
  },

  agents: [],
  archivedAgents: [],
  archivedAgentsRead: { loaded: false, loading: false, invalidated: false, error: null },
  beginAgentRequest: (scope) => beginAgentRequest(get(), scope),
  endAgentRequest,
  finishAgentOrder,
  applyAgentSnapshot: (rows, request, scope = request.scope) => set((s) => {
    if (!agentRequestIsCurrent(request, s)) return s;
    const incoming = new Map(rows.map((agent) => [agent.id, agent]));
    const current = new Map([...s.agents, ...s.archivedAgents].map((agent) => [agent.id, agent]));
    const ids = new Set([...current.keys(), ...incoming.keys()]);
    const accepted: string[] = [];
    for (const id of ids) {
      const row = incoming.get(id);
      const previous = current.get(id);
      if (row) {
        const merged = mergeAgentObservation(row, previous, request, scope);
        if (!merged) continue;
        current.set(id, merged);
      } else {
        if (!previous || !canApplyAgentObservation(id, request) || !agentSnapshotCovers(request, scope, previous.archived)) continue;
        current.delete(id);
      }
      accepted.push(id);
    }
    // A live absence says nothing about the archived partition. Only complete
    // rows or full-range absences protect both partitions of older requests.
    recordAgentSnapshot(request, scope, accepted.filter((id) => incoming.has(id) || scope === "all"));
    const merged = [...current.values()];
    return { agents: merged.filter((agent) => !agent.archived), archivedAgents: merged.filter((agent) => agent.archived),
      ...(scope === "all" && agentReadStatusIsCurrent(request) ? { archivedAgentsRead: { loaded: true, loading: false, invalidated: false, error: null } }
        : scope === "live" && accepted.some((id) => !incoming.has(id)) ? { archivedAgentsRead: { ...s.archivedAgentsRead, invalidated: true } } : {}) };
  }),
  applyAgentOrder: (ids, request) => set((s) => {
    if (!agentRequestIsCurrent(request, s)) return s;
    const current = new Map(s.agents.map((agent) => [agent.id, agent]));
    const accepted = new Set(ids.filter((id) => current.has(id) && canApplyAgent(id, request) && !agentOrderIsProtected(id, request)));
    const ordered = withPinOrder(s.agents, ids);
    recordAgentOrder(accepted, request);
    return { agents: ordered.map((agent) => accepted.has(agent.id) ? agent : current.get(agent.id)!) };
  }),
  confirmAgentOrder: (ids, request) => set((s) => {
    if (!agentRequestIsCurrent(request, s)) return s;
    const accepted = new Set(s.agents.filter((agent) => ids.includes(agent.id) && agent.pinned !== false
      && canApplyAgent(agent.id, request) && !agentOrderIsProtected(agent.id, request)).map((agent) => agent.id));
    recordAgentOrderReceipt(accepted, request);
    const ordered = withPinOrder(s.agents, ids);
    return { agents: ordered.map((agent, index) => accepted.has(agent.id) ? agent : s.agents[index]) };
  }),
  upsertAgent: (agent, request) =>
    set((s) => {
      if (request && !agentRequestIsCurrent(request, s)) return s;
      const current = new Map([...s.agents, ...s.archivedAgents].map((row) => [row.id, row]));
      const previous = current.get(agent.id);
      const version = compareAgentVersion(agent, previous);
      if (version === -1 || (version === 0 && previous && agentsArchivedById.has(previous))) return s;
      // A queued WS row can precede a newer HTTP receipt. As for reads, only
      // two complete rows can supersede the protection of an overlapping change.
      const newer = version === 1 && previous && !agentsArchivedById.has(previous);
      if (!newer && !canApplyAgent(agent.id, request)) return s;
      recordAgentChanges([agent.id], request);
      current.set(agent.id, request && previous && !agent.archived && agentOrderIsProtected(agent.id, request)
        ? { ...agent, pin_order: previous.pin_order } : agent);
      const rows = [...current.values()];
      return { agents: rows.filter((row) => !row.archived), archivedAgents: rows.filter((row) => row.archived) };
    }),
  applyAgentObservation: (agent, request) => set((s) => {
    if (!agentRequestIsCurrent(request, s)) return s;
    const current = new Map([...s.agents, ...s.archivedAgents].map((row) => [row.id, row]));
    const merged = mergeAgentObservation(agent, current.get(agent.id), request, "all");
    if (!merged) return s;
    recordAgentObservation(agent.id, request);
    current.set(agent.id, merged);
    const rows = [...current.values()];
    return { agents: rows.filter((row) => !row.archived), archivedAgents: rows.filter((row) => row.archived) };
  }),
  archiveAgentFromId: (id) => {
    const state = get();
    const previous = state.agents.find((agent) => agent.id === id) ?? state.archivedAgents.find((agent) => agent.id === id);
    recordAgentChanges([id]);
    if (!previous) {
      set({ archivedAgentsRead: { ...state.archivedAgentsRead, invalidated: true } });
      return false;
    }
    const archived = { ...previous, archived: true };
    agentsArchivedById.add(archived);
    set({
      agents: state.agents.filter((agent) => agent.id !== id),
      archivedAgents: previous.archived
        ? state.archivedAgents.map((agent) => agent.id === id ? archived : agent)
        : [...state.archivedAgents, archived],
    });
    return true;
  },
  removeAgent: (id, request) =>
    set((s) => {
      if ((request && !agentRequestIsCurrent(request, s)) || !canApplyAgent(id, request)) return s;
      recordAgentChanges([id], request);
      return { agents: s.agents.filter((a) => a.id !== id), archivedAgents: s.archivedAgents.filter((a) => a.id !== id) };
    }),
  activeAgentId: null,
  setActiveAgentId: (activeAgentId) => set({ activeAgentId }),

  applications: [],
  archivedApplications: [],
  applicationReads: { live: unreadList(), archived: unreadList() },
  applicationPinOrder: null,
  applicationOrdering: false,

  mainView: "chat",
  usageGeneration: 0,
  activeApplicationId: null,
  editingAgentId: null,
  agentFormGeneration: 0,
  pageTab: "form",
  setPageTab: (pageTab) => set({ pageTab }),
  openApplication: (id) =>
    set((s) => ({
      activeApplicationId: id,
      mainView: "application",
      viewer: viewerForForeground(s, "application"),
      sidebarOpen: false,
      // Opening it is what "seen" means.
      unseenFailedApplications: s.unseenFailedApplications.filter(
        (a) => a !== id
      ),
    })),
  openApplicationCreate: () =>
    set((s) => ({
      activeApplicationId: null,
      mainView: "application-create",
      viewer: viewerForForeground(s, "application-create"),
      pageTab: "form",
      sidebarOpen: false,
    })),
  openAgentForm: (agentId = null) =>
    set((s) => ({
      mainView: "agent-form",
      viewer: viewerForForeground(s, "agent-form"),
      editingAgentId: agentId,
      agentFormGeneration: s.agentFormGeneration + 1,
      pageTab: "form",
      activeApplicationId: null,
      sidebarOpen: false,
    })),
  unseenFailedApplications: [],
  noteApplicationFailed: (id) =>
    set((s) =>
      s.unseenFailedApplications.includes(id)
        ? s
        : { unseenFailedApplications: [...s.unseenFailedApplications, id] }
    ),
  openManage: (view) =>
    set((s) => ({
      mainView: view, viewer: viewerForForeground(s, view), activeApplicationId: null, sidebarOpen: false,
      // Closing and reopening in one React batch need not unmount the previous page.
      usageGeneration: s.usageGeneration + (view === "usage" ? 1 : 0),
    })),
  showChat: () =>
    set((s) => ({ mainView: "chat", viewer: viewerForForeground(s, "chat"), activeApplicationId: null, sidebarOpen: false })),

  backendCatalog: { status: "idle" },

  sessions: [],
  sessionRead: unreadList(),
  sessionSuccessors: {},
  setSessions: (sessions) => set({ sessions }),
  archivedSessions: [],
  setArchivedSessions: (archivedSessions) => set({ archivedSessions }),
  updateSessionStatus: (id, status) =>
    set((s) => ({
      sessions: s.sessions.map((sess) =>
        sess.id === id ? { ...sess, status } : sess
      ),
    })),

  activeSessionId: null,
  // Selecting a session is also what leaves an application view — see
  // `mainView` above.
  setActiveSessionId: (id) =>
    set((s) => ({
      activeSessionId: id,
      mainView: "chat",
      viewer: viewerForForeground(s, "chat", id),
      activeApplicationId: null,
      sidebarOpen: false,
    })),
  forgetSession: (id) => {
    set((s) => {
      const commandEntries = Object.entries(s.controlCommands);
      const keptCommands = commandEntries.filter(([, command]) => command.sessionId !== id);
      const controlCommands = keptCommands.length === commandEntries.length
        ? s.controlCommands
        : Object.fromEntries(keptCommands);
      let wikiJobConfirmations = s.wikiJobConfirmations;
      for (const [key, entry] of Object.entries(s.wikiJobConfirmations)) {
        if (!entry.confirmedBy.has(id)) continue;
        if (wikiJobConfirmations === s.wikiJobConfirmations) wikiJobConfirmations = { ...s.wikiJobConfirmations };
        const confirmedBy = new Set(entry.confirmedBy);
        confirmedBy.delete(id);
        wikiJobConfirmations[key] = { accepted: entry.accepted, confirmedBy };
      }
      return {
        activeSessionId: s.activeSessionId === id ? null : s.activeSessionId,
        viewer: s.viewer?.sessionId === id || s.viewer?.foregroundSessionId === id ? null : s.viewer,
        activeAttempts: dropKey(s.activeAttempts, id),
        executionObservations: dropKey(s.executionObservations, id),
        controlCommands,
        wikiJobConfirmations,
        messages: dropKey(s.messages, id), pendingQuestions: dropKey(s.pendingQuestions, id), questionSnoozes: dropKey(s.questionSnoozes, id),
        closedQuestionIds: dropKey(s.closedQuestionIds, id), pendingForks: dropKey(s.pendingForks, id),
        questionDrafts: Object.fromEntries(Object.entries(s.questionDrafts).filter(([, draft]) => draft.sessionId !== id)),
        streamingText: dropKey(s.streamingText, id),
        displacedRoot: dropKey(s.displacedRoot, id),
        rootTextPending: dropKey(s.rootTextPending, id),
        streamingItems: dropKey(s.streamingItems, id),
        subagents: dropKey(s.subagents, id), dispatchStates: dropKey(s.dispatchStates, id),
        contextStates: dropKey(s.contextStates, id),
        dispatchUnavailable: dropKey(s.dispatchUnavailable, id), sessionMembership: dropKey(s.sessionMembership, id),
        oldestSeq: dropKey(s.oldestSeq, id), hasMoreMessages: dropKey(s.hasMoreMessages, id),
        messageWindows: dropKey(s.messageWindows, id), lastAppliedSeq: dropKey(s.lastAppliedSeq, id),
        transcriptReadErrors: dropKey(s.transcriptReadErrors, id),
        bgTasks: dropKey(s.bgTasks, id), bgTaskReadFailures: dropKey(s.bgTaskReadFailures, id),
        delegations: dropKey(s.delegations, id),
        delegationWindow: dropKey(s.delegationWindow, id),
        wikiJobs: dropKey(s.wikiJobs, id), wikiJobDirty: dropKey(s.wikiJobDirty, id),
        wikiJobReadErrors: dropKey(s.wikiJobReadErrors, id), sessionAuxiliaryErrors: dropKey(s.sessionAuxiliaryErrors, id),
      };
    });
    for (const listener of [...sessionForgottenListeners]) listener(id);
  },

  lastAppliedSeq: {},

  messages: {},
  rootTextPending: {},
  addMessage: (sessionId, msg) => {
    let consumers = NO_TEXT_CONSUMERS;
    let added = false;
    set((s) => {
      if (!validVersionedTool(msg) || !validRootRow(msg, sessionId)) return s;
      const current = s.messages[sessionId] || [];
      if (msg.runtime_metadata?.record && ["tool_use", "tool_result", "tool_patch"].includes(msg.type) &&
          !consistentVersionedTools(current, msg)) return s;
      const duplicate = typeof msg.seq === "number" ? current.findIndex((message) => message.seq === msg.seq) : -1;
      const old = current[duplicate];
      if (old && !isHiddenPosition(old) && !(msg.root_text && old.identity_unavailable && !msg.identity_unavailable &&
          (!old.root_text || sameBlock(old.root_text, msg.root_text)))) return s;
      const messages = [...current];
      if (duplicate >= 0) messages.splice(duplicate, 1);
      const root = s.streamingText[sessionId];
      const normalized = savedMessage(msg, old, root, s.displacedRoot[sessionId]);
      if (msg.type === "result" && !reconcileVersionedAnswers(messages, [normalized])) return s;
      insertMessage(messages, normalized);
      if (duplicate >= 0 && !reconcileVersionedAnswers(messages)) return s;
      rememberThinkingSeals(s.activeAttempts[sessionId], [msg]);
      sealRoot(s.activeAttempts[sessionId], msg.root_text);
      added = true;
      if ((!old || isHiddenPosition(old)) && msg.role === "assistant" && msg.type === "text" && typeof msg.content === "string" && msg.content.length > 0) {
        consumers = textConsumers(sessionId, s.accountGeneration);
      }
      const identity = readAttemptIdentity(msg);
      const itemKey = savedStreamingItem(msg);
      // A completed assistant text block supersedes whatever was streaming:
      // drop the buffer in the same update that appends the real message, so
      // the UI never paints both for a frame.
      const closesRoot =
        (!itemKey && (msg.type === "text" || msg.root_text) && msg.role === "assistant" && root &&
          (root.root_text ? !!msg.root_text && sameAttempt(msg.root_text, root.root_text) &&
            msg.root_text.block_seq >= root.root_text.block_seq : !identity || sameAttempt(identity, root.attempt))) ||
        (msg.type === "result" && sameAttempt(identity, root?.attempt));
      return {
        ...settledQuestions(s, sessionId, [msg]),
        messages: {
          ...s.messages,
          [sessionId]: messages,
        },
        ...updateRoot(s, sessionId, closesRoot ? undefined : root, [msg]),
        ...(matchesCommit(s.rootTextPending[sessionId], msg) &&
          { rootTextPending: dropKey(s.rootTextPending, sessionId) }),
        streamingItems: itemKey
          ? filterStreamingItems(s.streamingItems, sessionId, (key) => key !== itemKey)
          : msg.type === "result" && identity
            ? filterStreamingItems(s.streamingItems, sessionId, (_key, item) => !sameAttempt(item.runtime_metadata, identity))
            : s.streamingItems,
      };
    });
    // Capture receivers before publication, but deliver after the accepted text
    // is installed. Departure may cancel a receiver during that publication;
    // a newly registered successor must never receive its predecessor's output.
    notifyAcceptedText(consumers);
    return added;
  },
  attachToolContext: (sessionId, body, scope) => set((state) => {
    if (state.accountGeneration !== scope.account || state.messageWindows[sessionId] !== scope.window ||
        state.connected !== scope.connected || state.dispatchGeneration !== scope.service) return state;
    const rows = state.messages[sessionId];
    const index = rows?.findIndex((row) => row.seq === body.seq) ?? -1;
    if (index < 0) return state;
    const current = rows[index];
    const updated = addSavedToolContext(current, body);
    if (updated === current) return state;
    const messages = [...rows];
    messages[index] = updated;
    return { messages: { ...state.messages, [sessionId]: messages } };
  }),
  setMessages: (sessionId, msgs) =>
    set((s) => {
      const previous = s.messages[sessionId] || [];
      const continuous = continuousTranscript(previous, msgs);
      return {
        ...replaceTranscript(s, sessionId, msgs,
          continuous ? s.messageWindows[sessionId] ?? Symbol() : Symbol(), false),
        // Preserve the rejection watermark while withdrawing installation proof.
        ...(!continuous ? { oldestSeq: dropKey(s.oldestSeq, sessionId),
          rootTextPending: dropKey(s.rootTextPending, sessionId),
          hasMoreMessages: { ...s.hasMoreMessages, [sessionId]: false } } : {}),
      };
    }),
  installTranscript: (sessionId, snapshot, streamingBasis) => {
    let applied = false;
    set((s) => {
      if (snapshot.high < (s.lastAppliedSeq[sessionId] ?? -1) ||
          !snapshot.messages.every((row) => validVersionedText(row) && validVersionedTool(row) && validRootRow(row, sessionId))) return s;
      const previous = s.messages[sessionId] ?? [];
      const oldest = snapshot.oldestSeq;
      const currentOldest = s.oldestSeq[sessionId];
      // Retain a loaded prefix only when it reaches the snapshot without holes.
      const prefix = previous.filter((message) => typeof message.seq === "number" &&
        oldest !== null && message.seq < oldest).map((message) => message.seq!).sort((a, b) => a - b);
      const preservePrefix = oldest !== null && typeof currentOldest === "number" && currentOldest < oldest &&
        prefix[0] === currentOldest && prefix.length === oldest - currentOldest &&
        prefix.every((seq, index) => seq === currentOldest + index);
      const retained = previous.filter((message) => typeof message.seq === "number" &&
        (message.seq > snapshot.high || preservePrefix && message.seq < oldest!));
      const merged = [...retained, ...mergeSavedToolRows(previous, snapshot.messages)];
      const sequenced = new Map(merged.filter((message) => typeof message.seq === "number").map((message) => [message.seq!, message]));
      for (const row of previous) {
        if (row.seq !== undefined && isHiddenPosition(sequenced.get(row.seq)) && !isHiddenPosition(row)) {
          sequenced.set(row.seq, row);
        }
      }
      const rows = [...sequenced.values()].sort((a, b) => a.seq! - b.seq!);
      rows.push(...snapshot.messages.filter((message) => typeof message.seq !== "number"));
      if (!reconcileVersionedAnswers(rows) || !consistentVersionedTools(rows)) return s;
      const nextOldest = preservePrefix ? currentOldest : oldest;
      const hasMore = preservePrefix ? Boolean(s.hasMoreMessages[sessionId]) : snapshot.hasMore;
      const equivalentEmpty = !previous.some((message) => typeof message.seq === "number") &&
        !rows.some((message) => typeof message.seq === "number") && hasTranscriptBaseline(s, sessionId) &&
        s.lastAppliedSeq[sessionId] === snapshot.high && currentOldest === nextOldest && s.hasMoreMessages[sessionId] === hasMore;
      const continuous = equivalentEmpty || hasTranscriptBaseline(s, sessionId) && continuousTranscript(previous, rows);
      // An equal-watermark snapshot may have completed before the missed
      // commit. Only its own saved row proves that this gap was filled.
      const pending = continuous ? s.rootTextPending[sessionId] : undefined;
      const missing = snapshot.pendingRoot && (!pending || snapshot.pendingRoot.committed_seq > pending.committed_seq)
        ? snapshot.pendingRoot : pending;
      const liveHigh = Math.max(-1, ...previous.map((message) => message.seq ?? -1));
      applied = true;
      return {
        ...replaceTranscript(s, sessionId, rows,
          continuous ? s.messageWindows[sessionId] ?? Symbol() : Symbol(), liveHigh >= snapshot.high, streamingBasis),
        oldestSeq: { ...s.oldestSeq, [sessionId]: nextOldest },
        hasMoreMessages: { ...s.hasMoreMessages, [sessionId]: hasMore },
        lastAppliedSeq: { ...s.lastAppliedSeq, [sessionId]: snapshot.high },
        rootTextPending: missing && !matchesCommit(missing, sequenced.get(missing.committed_seq))
          ? { ...s.rootTextPending, [sessionId]: missing } : dropKey(s.rootTextPending, sessionId),
        transcriptReadErrors: dropKey(s.transcriptReadErrors, sessionId),
      };
    });
    return applied;
  },

  oldestSeq: {},
  hasMoreMessages: {},
  messageWindows: {},
  transcriptReadErrors: {},
  setTranscriptReadError: (sessionId, error, start) => set((s) => {
    if (start.accountGeneration !== s.accountGeneration || s.transcriptReadErrors[sessionId] === (error ?? undefined)) return s;
    return { transcriptReadErrors: error ? { ...s.transcriptReadErrors, [sessionId]: error } : dropKey(s.transcriptReadErrors, sessionId) };
  }),
  prependMessages: (sessionId, msgs, oldestSeq, hasMore, basis, beforePublish) => {
    let result: MessagePageResult = { state: "obsolete" };
    set((cur) => {
      if (cur.messageWindows[sessionId] !== basis.window || cur.oldestSeq[sessionId] !== basis.beforeSeq) return cur;
      if (msgs.some((message) => !Number.isInteger(message.seq) || message.seq! < 0) ||
          new Set(msgs.map((message) => message.seq)).size !== msgs.length) {
        result = { state: "failed", error: "Invalid history page sequence." }; return cur;
      }
      if (!msgs.every((row) => validVersionedText(row) && validVersionedTool(row) && validRootRow(row, sessionId))) {
        result = { state: "failed", error: "Invalid versioned record in history page." }; return cur;
      }
      const page = msgs.filter((message) => message.seq! < basis.beforeSeq).sort((a, b) => a.seq! - b.seq!);
      // Filtering can remove an entirely overlapping final page. Its
      // declared cursor must still describe the rows we received.
      const firstSeq = page[0]?.seq ?? (msgs.length ? Math.min(...msgs.map(row => row.seq!)) : basis.beforeSeq);
      if (oldestSeq !== null && oldestSeq !== firstSeq) {
        result = { state: "failed", error: "History page cursor does not match its rows." }; return cur;
      }
      if (hasMore && (!page.length || page[0].seq === 0)) {
        result = { state: "failed", error: "History page did not extend the window." }; return cur;
      }
      const previous = cur.messages[sessionId] || [];
      const known = new Map(previous.map(row => [row.seq, row]));
      // An overlapping response can supply a body even at the cursor.
      // Only positions strictly before it can extend the page.
      const replacements = msgs.filter(row => isHiddenPosition(known.get(row.seq)) && !isHiddenPosition(row));
      const replaced = new Set(replacements.map(row => row.seq));
      const additions = page.filter(row => !known.has(row.seq));
      const fresh = [...additions, ...replacements];
      let messages = previous;
      if (fresh.length) {
        const merged: MessageInput[] = previous.filter(row => !replaced.has(row.seq));
        mergeSavedToolRows(previous, fresh).forEach((message) => insertMessage(merged, message));
        if (!reconcileVersionedAnswers(merged)) {
          result = { state: "failed", error: "History page contradicts a saved answer." }; return cur;
        }
        if (!consistentVersionedTools(merged)) {
          result = { state: "failed", error: "History page contradicts a saved tool call." }; return cur;
        }
        messages = shareTranscript(previous, merged, cur.streamingText[sessionId], cur.displacedRoot[sessionId]);
      }
      const root = cur.streamingText[sessionId];
      const closed = hasTerminalFor(page, root?.attempt) || fresh.some(row => sameBlock(row.root_text, root?.root_text));
      // The old DOM is still authoritative here. Only a validated page may
      // arm its viewport correction. The callback must not write to the store.
      if (beforePublish && !beforePublish(msgs.length, page[0]?.seq ?? basis.beforeSeq)) return cur;
      rememberSavedBlocks(cur.activeAttempts[sessionId], fresh);
      result = { state: "merged", added: additions.length, ...(replaced.size && { replaced: true as const }) };
      return {
      ...settledQuestions(cur, sessionId, fresh),
      messages: {
        ...cur.messages,
        [sessionId]: messages,
      },
      oldestSeq: {
        ...cur.oldestSeq,
        [sessionId]: page[0]?.seq ?? cur.oldestSeq[sessionId],
      },
      ...updateRoot(cur, sessionId, closed ? undefined : root, fresh),
      streamingItems: filterStreamingItems(cur.streamingItems, sessionId, (key, item) =>
        !hasTerminalFor(page, item.runtime_metadata) && !page.some((message) =>
          message.role === "assistant" && savedStreamingItem(message) === key)),
      hasMoreMessages: { ...cur.hasMoreMessages, [sessionId]: hasMore },
    }; });
    return result;
  },

  // Text the model is producing right now, accumulated from `assistant_delta`
  // frames. Deliberately never persisted and never part of `messages`: the
  // completed block that follows is the real message, and this is only what
  // lets the UI paint before it arrives.
  streamingText: {},
  displacedRoot: {},
  streamingItems: {},
  mergeRootText: (sessionId, fragment, recovered, commit) => {
    let requestGap = false;
    let consumers = NO_TEXT_CONSUMERS;
    set((s) => {
      const active = s.activeAttempts[sessionId];
      if (!active) return s;
      sealRoot(active, commit);
      const sealed = rootSeals.get(active) ?? -1;
      const root = s.streamingText[sessionId];
      const previous = sameAttempt(active, root?.root_text) ? root : undefined;
      const current = previous?.root_text;
      const messages = s.messages[sessionId] ?? [];
      if (!fragment || !sameAttempt(active, fragment.root_text) || fragment.root_text.block_seq <= sealed ||
          (current && current.block_seq > fragment.root_text.block_seq) ||
          streamingAdmission(messages).terminals.has(attemptKey(active))) {
        return current && current.block_seq <= sealed ? updateRoot(s, sessionId, undefined) : s;
      }
      const span = fragment.root_text;
      const old = sameBlock(current, span) ? previous : undefined;
      // Once the browser's own JSON limit wins, another preview read cannot
      // recover more. Keep tracking the source boundary without re-encoding.
      if (old?.capped && old.root_text) {
        if (span.end <= old.root_text.end) return s;
        const preview = { ...old, root_text: { ...old.root_text, end: span.end } };
        streamingFacts.set(preview, { truncated: true, arrival: Symbol(), historyHigh: streamingFacts.get(old)?.historyHigh });
        return updateRoot(s, sessionId, preview);
      }
      const received = old?.root_text?.prefix_bytes ?? 0;
      const prefix = old ? streamingTranscriptSource(old).text : "";
      const next = extendRootPrefix(prefix, received, fragment);
      const end = Math.max(old?.root_text?.end ?? 0, span.end);
      if (next === prefix && end === old?.root_text?.end) return s;
      const size = next === prefix ? received : utf8Encoder.encode(next).length;
      const { content, truncated } = streamingPreview(undefined, next, 64 * 1024, size < end);
      const kept = truncated ? utf8Encoder.encode(content.slice(0, -1)).length : size;
      requestGap = !recovered && size < end && !old?.requestedGap && s.activeSessionId === sessionId;
      const preview = { content, attempt: active, recovered, capped: kept < size,
        requestedGap: truncated && (requestGap || old?.requestedGap),
        root_text: { ...span, start: 0, end, prefix_bytes: kept, truncated } };
      const historyHigh = old ? streamingFacts.get(old)?.historyHigh :
        previewHistoryEnd(messages, s.lastAppliedSeq[sessionId]);
      streamingFacts.set(preview, { truncated, arrival: Symbol(), historyHigh });
      if (!recovered && kept > received) consumers = textConsumers(sessionId, s.accountGeneration);
      return updateRoot(s, sessionId, preview);
    });
    notifyAcceptedText(consumers);
    return requestGap;
  },
  appendStreamingText: (sessionId, chunk, metadata, thinkingBlock) => {
    let consumers = NO_TEXT_CONSUMERS;
    set((s) => {
      const key = thinkingBlock === undefined ? nativeItemKey(metadata) : thinkingItemKey(metadata, thinkingBlock);
      if (thinkingBlock !== undefined && !key) return s;
      const identity = readAttemptIdentity(metadata);
      const active = s.activeAttempts[sessionId];
      if (identity && !sameAttempt(identity, active)) return s;
      if (thinkingBlock !== undefined && key && active) {
        const seals = thinkingSeals.get(active);
        if (seals?.saturated || seals?.keys.has(key)) return s;
      }
      const messages = s.messages[sessionId] ?? [];
      if (messages.length && identity) {
        const admission = streamingAdmission(messages);
        if (admission.terminals.has(attemptKey(identity)) || key && admission.collectedItems.has(key)) return s;
      }
      if (chunk.length > 0 && thinkingBlock === undefined) consumers = textConsumers(sessionId, s.accountGeneration);
      if (key && metadata) {
        const previous = s.streamingItems[sessionId]?.[key];
        if (thinkingBlock !== undefined && previous && !chunk.startsWith(previous.content)) return s;
        const { content, truncated } = streamingPreview(thinkingBlock === undefined ? previous : undefined, chunk, 16 * 1024);
        const item = previous && content === previous.content && sameJsonValue(previous.runtime_metadata, metadata)
          ? previous : { content, runtime_metadata: metadata, ...(thinkingBlock !== undefined && { kind: "thinking" as const }) };
        if (!chunk && item === previous) return s;
        streamingFacts.set(item, { truncated, arrival: Symbol() });
        if (item === previous) return s;
        const existing = s.streamingItems[sessionId];
        const items = { ...existing, [key]: item };
        const cached = existing ? streamingItemBudgets.get(existing) : undefined;
        let entries: Map<string, number>;
        let entrySum: number;
        if (cached) {
          entries = new Map(cached.entries);
          entrySum = cached.entrySum;
        } else {
          entries = new Map<string, number>();
          entrySum = 0;
          if (existing) {
            for (const [existingKey, existingValue] of Object.entries(existing)) {
              const size = streamingEntryBytes(existingKey, existingValue);
              entries.set(existingKey, size);
              entrySum += size;
            }
          }
        }
        const nextSize = streamingEntryBytes(key, item);
        entrySum += nextSize - (entries.get(key) ?? 0);
        entries.set(key, nextSize);
        while (entries.size > 32 || streamingTotalBytes(entries.size, entrySum) > 256 * 1024) {
          const oldest = Object.keys(items)[0];
          entrySum -= entries.get(oldest) ?? 0;
          entries.delete(oldest);
          delete items[oldest];
        }
        streamingItemBudgets.set(items, { entries, entrySum });
        return { streamingItems: { ...s.streamingItems, [sessionId]: items } };
      }
      const root = s.streamingText[sessionId];
      const attempt = identity ?? s.activeAttempts[sessionId] ?? root?.attempt;
      const previous = !attempt || sameAttempt(attempt, root?.attempt) ? root : undefined;
      if (!chunk && previous === root) return s;
      const { content, truncated } = streamingPreview(previous, chunk, 64 * 1024);
      const preview = previous && content === previous.content ? previous : { content, attempt };
      const historyHigh = previous ? streamingFacts.get(previous)?.historyHigh
        : previewHistoryEnd(messages, s.lastAppliedSeq[sessionId]);
      streamingFacts.set(preview, { truncated, arrival: Symbol(), historyHigh });
      if (preview === previous) return s;
      return updateRoot(s, sessionId, preview);
    });
    notifyAcceptedText(consumers);
  },
  clearStreamingText: (sessionId, attempt) => set((s) => {
    const previews = attempt ? retainStreamingPreviews(s, sessionId, (owner) => !sameAttempt(attempt, owner)) : {
      ...updateRoot(s, sessionId, undefined),
      streamingItems: dropKey(s.streamingItems, sessionId),
    };
    return previews.streamingText === s.streamingText && previews.streamingItems === s.streamingItems ? s : previews;
  }),

  subagents: {},
  upsertSubagent: (sessionId, run) =>
    set((s) => {
      const key = subagentCacheKey(run);
      if (!key) return s;
      const forSession = s.subagents[sessionId] || {};
      const prev = forSession[key];
      if (prev?.status_seq != null && run.status_seq != null && prev.status_seq > run.status_seq) return s;
      // Each update is partial by design — a status patch carries no name, a
      // summary carries no counters — so the merge keeps whatever this one
      // doesn't restate. Only Claude describes a current step in text.
      // App Server already counted distinct items of the bound turn.
      const steps = run.acp_subagent_invocation || run.runtime_metadata?.record?.source.kind === "acp" ? [] : run.steps?.length
        ? run.steps
        : run.runtime_metadata?.native || run.native_thread_id ? prev?.steps ?? [] : appendStep(prev?.steps, run.description);
      const updated = { ...prev, ...prune(run), steps };
      const record = run.runtime_metadata?.record;
      if (record?.observation) {
        updated.status = record.observation.status;
        updated.stop_reason = record.observation.stop_reason ?? null;
        Object.assign(updated, record.observation.presentation);
      } else if (boundChildTerminal(run)) {
        updated.stop_reason = run.stop_reason ?? null;
      } else if (run.card_id && prev && ["completed", "failed", "cancelled", "interrupted"].includes(prev.status)) {
        updated.status = prev.status;
      }
      subagentUpdates.set(updated, Symbol());
      return {
        subagents: {
          ...s.subagents,
          [sessionId]: Object.fromEntries(Object.entries({ ...forSession, [key]: updated }).slice(-64)),
        },
      };
    }),
  setSubagents: (sessionId, runs, baseline, advanceOnly) =>
    set((s) => {
      const current = s.subagents[sessionId];
      const merged = mergeCardSnapshot(runs.filter((r) => subagentCacheKey(r)), Object.values(current ?? {}),
        baseline === undefined ? undefined : Object.values(baseline), (r) => subagentCacheKey(r)!,
        subagentUpdates, (r) => r.status === "running", advanceOnly, (r) => r.runtime_metadata?.native ? r.status_seq : undefined);
      const next = Object.fromEntries(merged.slice(-64).map((r) => [subagentCacheKey(r)!, r]));
      // Compare after merging event provenance. Keep the observed rows when
      // an equivalent snapshot only inherits their existing markers.
      if (current && sameJsonValue(Object.entries(current), Object.entries(next))) return s;
      return { subagents: { ...s.subagents, [sessionId]: next } };
    }),

  schedules: [],
  scheduleRead: unreadList(),

  credentials: [],
  credentialGeneration: 0,
  credentialRead: unreadList(),

  connectorCatalog: [],
  connectorCatalogRead: unreadList(),
  connectorInstallations: [],
  connectorRead: unreadList(),

  wikiJobs: {},
  wikiJobReadErrors: {},
  wikiJobDirty: {},
  wikiJobConfirmations: {},
  acceptWikiJob: (card, generation, order) => set((state) => {
    // A detail can be newer than its session's card. Keep the latest acceptance
    // for the task, and require each subscriber to refresh its own projection.
    const key = wikiJobConfirmationKey(generation, card);
    const prior = state.wikiJobConfirmations[key]?.accepted;
    // An earlier POST can arrive during the newer operation's confirming GET.
    // Preserve its start snapshot, including when both scopes saw the same version.
    if (prior && (prior.attempt > card.attempt || (prior.attempt === card.attempt && prior.order >= order))) return state;
    const accepted = { attempt: card.attempt, state_version: Math.max(card.state_version, prior?.state_version ?? 0), order };
    return { wikiJobConfirmations: { ...state.wikiJobConfirmations, [key]: { accepted, confirmedBy: new Set<string>() } } };
  }),
  invalidateWikiJob: (sessionId, target) => set((state) => {
    const key = `${target.vault_id}/${target.job_id}`;
    const dirty = state.wikiJobDirty[sessionId] || {};
    const prior = dirty[key];
    if (prior && prior.state_version >= target.state_version) return state;
    const next = { job_id: target.job_id, vault_id: target.vault_id, state_version: target.state_version };
    return { wikiJobDirty: { ...state.wikiJobDirty, [sessionId]: { ...dirty, [key]: next } } };
  }),
  mergeWikiJobs: (sessionId, cards, atStart) => set((state) => {
    const current = state.wikiJobs[sessionId] || [];
    const values = new Map(current.map((card) => [`${card.vault_id}/${card.job_id}`, card]));
    let changed = false;
    const dirty = { ...state.wikiJobDirty[sessionId] };
    let confirmations = state.wikiJobConfirmations;
    let refreshed = false;
    for (const card of cards) {
      const key = `${card.vault_id}/${card.job_id}`;
      const previous = values.get(key);
      const task = atStart?.generation && wikiJobConfirmationKey(atStart.generation, card);
      const confirmation = task ? confirmations[task] : undefined;
      // A page requested before acceptance cannot change a retained card's
      // availability, even if it returns the same version as a later read.
      const predatesAcceptance = task && confirmation && confirmation.accepted !== atStart?.confirmations[task]?.accepted;
      if (previous && predatesAcceptance) continue;
      if (!previous || card.state_version > previous.state_version) {
        values.set(key, card);
        changed = true;
      } else if (card.current_state !== undefined && card.current_state !== previous.current_state
          && (card.current_state === "unavailable" || card.state_version === previous.state_version)) {
        // Permissions/registration can change without changing the job. A
        // retained summary may be older than facts this browser already read.
        values.set(key, { ...previous, current_state: card.current_state,
          current_index_pending: card.current_state === "available" ? card.current_index_pending : null });
        changed = true;
      }
      if (dirty[key] && card.state_version >= dirty[key].state_version) {
        delete dirty[key];
        refreshed = true;
      }
      // A successful GET may return only the subscriber's historical summary.
      if (!task || !confirmation || predatesAcceptance || confirmation.confirmedBy.has(sessionId)) continue;
      const { accepted, confirmedBy } = confirmation;
      if (card.current_state === "available" && card.attempt >= accepted.attempt
          && card.state_version >= accepted.state_version && !dirty[key]) {
        if (confirmations === state.wikiJobConfirmations) confirmations = { ...confirmations };
        confirmations[task] = { accepted, confirmedBy: new Set(confirmedBy).add(sessionId) };
      }
    }
    if (!changed && !refreshed && confirmations === state.wikiJobConfirmations) return state;
    return { wikiJobs: { ...state.wikiJobs, [sessionId]: [...values.values()]
      .sort((a, b) => b.received_at.localeCompare(a.received_at)) },
      wikiJobDirty: { ...state.wikiJobDirty, [sessionId]: dirty }, wikiJobConfirmations: confirmations };
  }),
  dispatchStates: {},
  dispatchUnavailable: {},
  setDispatchUnavailable: (sessionId, unavailable, start) => set((s) => {
    if (start && (start.accountGeneration !== s.accountGeneration ||
        start.dispatchGeneration !== s.dispatchGeneration ||
        start.dispatchStates[sessionId] !== s.dispatchStates[sessionId] ||
        start.executionObservations[sessionId] !== s.executionObservations[sessionId])) return s;
    const errors = { ...s.dispatchUnavailable };
    if (unavailable) errors[sessionId] = true;
    else delete errors[sessionId];
    return { dispatchUnavailable: errors };
  }),
  dispatchGeneration: null,
  retiredDispatchGenerations: [],
  sessionMembership: {},
  applyDispatchState: (sessionId, value, start) => {
    const snapshot = readDispatchState(value);
    if (!snapshot) {
      const generation = value && typeof value === "object" && "generation" in value ? value.generation : null;
      if (typeof generation === "string" && get().retiredDispatchGenerations.includes(generation)) return false;
      get().setDispatchUnavailable(sessionId, true, start);
      return false;
    }
    let applied = false;
    set((s) => {
      const patch = dispatchUpdate(s, sessionId, snapshot, start);
      if (!patch) return s;
      applied = true;
      if (sameActivityAttempt(s.dispatchStates[sessionId], snapshot)) return patch;
      const observations = patch.executionObservations ?? s.executionObservations;
      return { ...patch, executionObservations: { ...observations, [sessionId]: (observations[sessionId] ?? 0) + 1 } };
    });
    return applied;
  },

  pendingForks: {},
  setPendingFork: (sessionId, label) =>
    set((s) => ({
      pendingForks: { ...s.pendingForks, [sessionId]: { label } },
    })),
  clearPendingFork: (sessionId) =>
    set((s) => {
      if (!s.pendingForks[sessionId]) return s;
      const next = { ...s.pendingForks };
      delete next[sessionId];
      return { pendingForks: next };
    }),

  pendingQuestions: {},
  questionDrafts: {},
  questionSnoozes: {},
  closedQuestionIds: {},
  setPendingQuestions: (sessionId, qs) =>
    set((s) => projectPendingQuestions(s, sessionId, qs.filter((q) => !s.closedQuestionIds[sessionId]?.[q.question_id]))),
  addPendingQuestion: (sessionId, q) =>
    set((s) => {
      if (s.closedQuestionIds[sessionId]?.[q.question_id]) return s;
      const pending = (s.pendingQuestions[sessionId] || []).filter((current) => current.question_id !== q.question_id);
      return projectPendingQuestions(s, sessionId, [...pending, q]);
    }),
  removePendingQuestion: (sessionId, questionId) =>
    set((s) => {
      const cur = s.pendingQuestions[sessionId] || [];
      const filtered = cur.filter((q) => q.question_id !== questionId);
      return {
        ...projectPendingQuestions(s, sessionId, filtered),
        closedQuestionIds: {
          ...s.closedQuestionIds,
          [sessionId]: { ...s.closedQuestionIds[sessionId], [questionId]: true },
        },
      };
    }),

  connected: false,
  setConnected: (c) => set({ connected: c }),

  viewer: null,
  openViewer: (sessionId, path, options) => set((state) => ({
    sidebarOpen: false,
    viewer: {
      id: ++nextFileViewerId, sessionId, path, ...options,
      accountGeneration: state.accountGeneration,
      foregroundSessionId: state.activeSessionId,
      foregroundView: state.mainView,
    },
  })),
  closeViewer: () => set({ viewer: null }),

  bgTasks: {},
  bgTaskReadFailures: {},
  setAuxiliaryTaskFailure: (sessionId, taskId, message) => set((s) => {
    const failures = s.bgTaskReadFailures;
    if (failures[sessionId]?.get(taskId) === message) return s;
    const remaining = new Map(failures[sessionId]);
    if (message === undefined) remaining.delete(taskId);
    else remaining.set(taskId, message);
    return { bgTaskReadFailures: remaining.size ? { ...failures, [sessionId]: remaining } : dropKey(failures, sessionId) };
  }),
  clearAuxiliaryTaskFailures: (sessionId) => set((s) => s.bgTaskReadFailures[sessionId]
    ? { bgTaskReadFailures: dropKey(s.bgTaskReadFailures, sessionId) } : s),
  sessionAuxiliaryErrors: {},
  setSessionAuxiliaryError: (sessionId, error) => set((s) => {
    const errors = s.sessionAuxiliaryErrors;
    if ((errors[sessionId] ?? null) === error) return s;
    return { sessionAuxiliaryErrors: error ? { ...errors, [sessionId]: error } : dropKey(errors, sessionId) };
  }),
  upsertBgTask: (sessionId, task, baseline, advanceOnly = false) =>
    set((s) => {
      const current = s.bgTasks[sessionId] || [];
      const idx = current.findIndex((t) => t.id === task.id);
      const updated = idx >= 0 ? mergeBgTaskSnapshot(current[idx], task, baseline, advanceOnly) : task;
      const next = idx >= 0
        ? [...current.slice(0, idx), updated, ...current.slice(idx + 1)]
        : [...current, updated];
      return { bgTasks: { ...s.bgTasks, [sessionId]: next } };
    }),
  applyBgTaskEvent: (event) =>
    set((s) => {
      const sessionId = event.session_id;
      const current = s.bgTasks[sessionId] || [];
      const idx = current.findIndex((task) => task.id === event.task_id);
      const previous = current[idx];
      let updated: BgTask;

      if (event.type === "bg_started") {
        if (previous && previous.status !== "pending") return s;
        const started = {
          status: "running" as const,
          command: bgTaskPreviewText(event.command, 120),
          started_at: event.started_at,
          ...(event.description !== undefined && { description: event.description == null ? null : bgTaskPreviewText(event.description, 120) }),
          ...(event.idle_timeout_seconds !== undefined && { idle_timeout_seconds: event.idle_timeout_seconds }),
          ...(event.timeout_seconds !== undefined && { timeout_seconds: event.timeout_seconds }),
        };
        updated = previous ? mergeBgTask(previous, started, { event: event.type }) : {
          id: event.task_id, session_id: sessionId, description: null, completed_at: null,
          ...started,
        };
      } else {
        if (!previous) return s; // The observation layer reads missing tasks by id.
        if (event.type === "bg_completed") {
          updated = mergeBgTask(previous, {
            status: event.status,
            completed_at: event.completed_at,
            ...(event.exit_code !== undefined && { exit_code: event.exit_code }),
            ...(event.truncated !== undefined && { truncated: event.truncated }),
            ...(event.stop_reason !== undefined && { stop_reason: event.stop_reason == null ? null : bgTaskPreviewText(event.stop_reason, 120) }),
            ...(event.idle_timeout_seconds !== undefined && { idle_timeout_seconds: event.idle_timeout_seconds }),
            ...(event.timeout_seconds !== undefined && { timeout_seconds: event.timeout_seconds }),
          }, { event: event.type });
        } else {
          updated = mergeBgTask(previous, {
            ...(event.delivery_disposition !== undefined && { delivery_disposition: event.delivery_disposition }),
            ...(event.delivery_error !== undefined && { delivery_error: event.delivery_error == null ? null : bgTaskPreviewText(event.delivery_error, 160) }),
          }, { event: event.type });
        }
      }
      if (updated === previous) return s;
      const rows = idx < 0 ? [...current, updated] : current.map((task, i) => i === idx ? updated : task);
      return { bgTasks: { ...s.bgTasks, [sessionId]: rows } };
    }),
  setBgTasks: (sessionId, tasks, baseline, claim) =>
    set((s) => {
      const current = s.bgTasks[sessionId] || [];
      const previous = new Map(current.map((task) => [task.id, task]));
      const start = baseline && new Map(baseline.map((task) => [task.id, task]));
      const rows = tasks.map((task) => {
        const existing = previous.get(task.id);
        const advanceOnly = claim ? !claim(task.id) : false;
        return existing ? mergeBgTaskSnapshot(existing, task, start?.get(task.id), advanceOnly) : task;
      });
      const incoming = new Set(tasks.map((task) => task.id));
      // The server only returns its most recent window. Omission does not
      // retire a task that a card may already be observing.
      for (const task of current) if (!incoming.has(task.id)) rows.push(task);
      return { bgTasks: { ...s.bgTasks, [sessionId]: rows } };
    }),

  delegations: {},
  delegationWindow: {},
  setDelegations: (parentSessionId, ds, baseline, advanceOnly, windowKeys = ds.map(roundKey)) =>
    set((s) => ({
      ...(!advanceOnly && windowKeys && { delegationWindow: { ...s.delegationWindow, [parentSessionId]: windowKeys } }),
      delegations: { ...s.delegations, [parentSessionId]: mergeCardSnapshot(
        baseline ? ds : [...ds], s.delegations[parentSessionId] || [], baseline, roundKey,
        delegationUpdates, (round) => round.state === "running", advanceOnly,
      ).sort(newestRoundFirst) },
    })),
  upsertDelegation: (parentSessionId, round) => set((s) => {
    const updated = { ...round };
    delegationUpdates.set(updated, Symbol());
    const current = s.delegations[parentSessionId] || [];
    const found = current.find((item) => item.delegation_id === round.delegation_id && item.work_id === round.work_id);
    if (found && found.state !== "running" && round.state === "running") return s;
    return { delegations: { ...s.delegations, [parentSessionId]: found ? current.map((item) =>
      item.delegation_id === round.delegation_id && item.work_id === round.work_id ? updated : item)
      : [updated, ...current].sort(newestRoundFirst) } };
  }),

  showDelegations: readBrowserValue("octopus_show_delegations") === "true",
  setShowDelegations: (v) => {
    try {
      if (v) localStorage.setItem("octopus_show_delegations", "true");
      else localStorage.removeItem("octopus_show_delegations");
    } catch {
      // Ignore storage failures so in-memory preference still updates.
    }
    set({ showDelegations: v });
  },

  sidebarCollapsed: readBrowserValue("octopus_sidebar_collapsed") === "true",
  setSidebarCollapsed: (v) => {
    try {
      if (v) localStorage.setItem("octopus_sidebar_collapsed", "true");
      else localStorage.removeItem("octopus_sidebar_collapsed");
    } catch {
      // Ignore storage failures so in-memory preference still updates.
    }
    set({ sidebarCollapsed: v });
  },

  // Never persisted: a drawer that reopened itself on load would be a
  // wall between you and the app every time you launch it.
  sidebarOpen: false,
  setSidebarOpen: (v) => set({ sidebarOpen: v }),
}));

// When shared cleanup failed, focus or a delayed storage event may read
// the very bearer that was rejected. Remember it only until login syncs.
let rejectedToken: string | undefined;

export function browserLoginCleanupFailed(): boolean {
  return rejectedToken !== undefined;
}

function applyBrowserToken(token: string, rejected?: string): void {
  rejectedToken = rejected;
  window.removeEventListener("focus", syncBrowserLogin);
  const current = useSessionStore.getState();
  if (token === current.token) return;
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token,
    accountGeneration: current.accountGeneration + 1,
    showDelegations: current.showDelegations, sidebarCollapsed: current.sidebarCollapsed,
  });
}

export async function commitBrowserLogin(token: string, canCommit?: () => boolean, sharedAtSubmission?: string): Promise<boolean> {
  const expected = useSessionStore.getState();
  const expectedShared = sharedAtSubmission ?? (token ? readBrowserToken() : expected.token);
  return withBrowserLoginWrite(() => {
    // Synchronous storage access can outlast the caller's remaining deadline.
    const shared = readBrowserToken();
    const current = useSessionStore.getState();
    if (current.accountGeneration !== expected.accountGeneration || current.token !== expected.token
        || canCommit?.() === false) return false;
    if (shared === null || expectedShared === null) throw new Error("Browser sign-in storage unavailable");
    if (shared !== expectedShared) {
      // A new login may have committed while its storage event is still pending.
      applyBrowserToken(shared);
      return false;
    }
    // Write the cookie before notifying other tabs through storage.
    writeApplicationCookie(token);
    try {
      localStorage.setItem(BROWSER_TOKEN_KEY, token);
    } catch (error) {
      writeApplicationCookie(shared);
      throw error;
    }
    applyBrowserToken(token);
    return true;
  });
}

/** A current 401 or 4001 ends this view even if browser storage is denied. */
export async function invalidateBrowserLogin(canCommit?: () => boolean): Promise<void> {
  const { token, accountGeneration } = useSessionStore.getState();
  try {
    await commitBrowserLogin("", canCommit);
  } catch {
    const current = useSessionStore.getState();
    if (token && current.token === token && current.accountGeneration === accountGeneration && canCommit?.() !== false) {
      suspendBrowserLogin(token);
    }
  }
}

export async function initializeBrowserLogin(): Promise<void> {
  // A site storage denial can also block IndexedDB. Keep the sign-in form
  // reachable without publishing an empty application cookie.
  if (readBrowserToken() === null) return applyBrowserToken("");
  return withBrowserLoginWrite(() => {
    const token = readBrowserToken();
    if (token === null) return applyBrowserToken("");
    writeApplicationCookie(token);
    applyBrowserToken(token);
  });
}

function suspendBrowserLogin(rejected = rejectedToken) {
  // Another document may already have changed the application cookie.
  // Retire only this view and retry the shared read when the tab returns.
  applyBrowserToken("", rejected);
  window.addEventListener("focus", syncBrowserLogin);
}

function syncBrowserLogin() {
  const token = readBrowserToken();
  if (token === null) return suspendBrowserLogin();
  if (token !== rejectedToken) applyBrowserToken(token);
}

window.addEventListener("storage", (event) => {
  if (event.key !== BROWSER_TOKEN_KEY && event.key !== null) return;
  try {
    if (event.storageArea !== window.localStorage) return;
  } catch {
    return suspendBrowserLogin();
  }
  // The event can describe an earlier login. Project the shared value now.
  syncBrowserLogin();
});
