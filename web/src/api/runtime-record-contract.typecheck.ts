import legacyExtension from "../../../tests/fixtures/legacy-message-extension.json";
import { isLegacyNonterminalMessageKind } from "./index";
import type { components, paths } from "./contracts";

// Exercise the endpoint union that clients receive.
type Detail = paths["/api/sessions/{session_id}/messages/{seq}"]["get"]["responses"][200]["content"]["application/json"];
type Export = paths["/api/sessions/{session_id}/message-export"]["get"]["responses"][200]["content"]["application/json"];
type ExportedRow = Export["messages"][number];
type Patch = components["schemas"]["ToolPatchMessage"];
type ToolUse = components["schemas"]["RuntimeToolUseMessage"];
type ToolResult = components["schemas"]["RuntimeToolResultMessage"];
type RuntimeText = components["schemas"]["RuntimeTextMessage"];
type Work = components["schemas"]["RuntimeWorkMessage"];
type PendingWork = components["schemas"]["RuntimePendingWorkMessage"];
type Terminal = components["schemas"]["RuntimeTerminalMessage"];
type AcpAnswer = components["schemas"]["AcpAnswerSource"];
type AgyAnswer = components["schemas"]["AgyTranscriptAnswerSource"];
type Expect<Condition extends true> = Condition;
type AcceptedByBoth<Row> = Row extends Detail & ExportedRow ? true : false;
type RejectedByBoth<Row> = Row extends Detail | ExportedRow ? false : true;

type Snapshot = Omit<Patch, "content"> & { content: { mode: "snapshot"; name: "tool" } };
type NamelessSnapshot = Omit<Patch, "content"> & { content: { mode: "snapshot"; raw_output: false } };
type EmptyUpdate = Omit<Patch, "content"> & { content: { mode: "update" } };
type ClearingUpdate = Omit<Patch, "content"> & { content: { mode: "update"; raw_output: null } };
type UserToolResult = Omit<ToolResult, "role"> & { role: "user" };
type ToolRoleUse = Omit<ToolUse, "role"> & { role: "tool" };
type ToolResultWithoutCall = Omit<ToolResult, "runtime_metadata"> & {
  runtime_metadata: Omit<ToolResult["runtime_metadata"], "tool_call_id">;
};
type ToolResultWithNullCall = Omit<ToolResult, "runtime_metadata"> & {
  runtime_metadata: ToolResultWithoutCall["runtime_metadata"] & { tool_call_id: null };
};
type CodexPatch<Source> = Omit<Snapshot, "runtime_metadata"> & {
  runtime_metadata: Omit<Patch["runtime_metadata"], "record"> & {
    record: Omit<Patch["runtime_metadata"]["record"], "source"> & { source: Source };
  };
};
type CodexToolWithoutItem = Omit<components["schemas"]["CodexRecordSource"], "item_id">;
type WithRecordFields<Row extends { runtime_metadata: { record: object } }, Fields> =
  Omit<Row, "runtime_metadata"> & {
    runtime_metadata: Omit<Row["runtime_metadata"], "record"> & {
      record: Omit<Row["runtime_metadata"]["record"], keyof Fields> & Fields;
    };
  };
type ClaudeRoot = { kind: "claude"; session_id: "native-root" };
type ClaudeChild = ClaudeRoot & { agent_id: "worker" };
type ClaudeWork<Source> = { source: Source; work: { card_id: "worker-card" } };
type PendingWorkInput = PendingWork["tool_input"];
type PendingThread = Pick<PendingWorkInput, "native_thread_id">;
type ParentThread = Pick<PendingWorkInput, "parent_thread_id">;
type TerminalInput = Terminal["tool_input"];
type AttemptContext = TerminalInput["attempt_context"];
type WithInput<Row, Input> = Omit<Row, "tool_input"> & { tool_input: Input };
type UserAnswer = Omit<RuntimeText, "role"> & { role: "user" };
type StructuredAnswer = Omit<RuntimeText, "content"> & { content: { text: "answer" } };
type BothSources = Omit<RuntimeText, "runtime_metadata"> & {
  runtime_metadata: Omit<RuntimeText["runtime_metadata"], "native"> & { native: components["schemas"]["NativeSource"] };
};
type WorkWithoutCard = Omit<Work, "runtime_metadata"> & {
  runtime_metadata: Omit<Work["runtime_metadata"], "record"> & {
    record: Omit<Work["runtime_metadata"]["record"], "work" | "observation"> & {
      observation: components["schemas"]["NativeWorkObservation"];
    };
  };
};
type FinalText = components["schemas"]["RuntimeFinalTextRecord"];
type UngroupedAnswer = Omit<RuntimeText, "runtime_metadata"> & {
  runtime_metadata: Omit<RuntimeText["runtime_metadata"], "record"> & {
    record: Omit<FinalText, "source"> & { source: Omit<AcpAnswer, "input_group_id"> };
  };
};
type VersionedTerminal<Source> = Omit<Terminal, "content"> & {
  content: {
    kind: "outcome"; request_id: "request"; status: "success";
    final_answer: { version: 1; source: Source; attempt_id: "saved"; message_seqs: [] };
  };
};
type WithObservation<Observation> = Omit<Work, "runtime_metadata"> & {
  runtime_metadata: Omit<Work["runtime_metadata"], "record"> & {
    record: Omit<Work["runtime_metadata"]["record"], "observation"> & { observation: Observation };
  };
};
type ClosedUnknown = { observation_status: "closed"; status: "unknown"; coverage: "complete"; truncated: false };
if (legacyExtension.role !== "system" || !isLegacyNonterminalMessageKind(legacyExtension.type)) {
  throw new Error("Expected the shared legacy fixture to be a nonterminal system message");
}
export const legacyExtensionResponse = {
  ...legacyExtension,
  role: legacyExtension.role,
  type: legacyExtension.type,
} satisfies Detail & ExportedRow;
type OldMessage = { role: "system"; type: "delivery_notice"; content: { info: "saved" }; attachments: [] };
type OldBody = Omit<OldMessage, "content"> & { content: { final_answer: "legacy text" } };
type OldToolBody = Omit<OldMessage, "type" | "content" | "role"> & {
  role: "tool"; type: "tool_result"; content: { final_answer: { version: "opaque" } };
};
type OldTerminal = Omit<OldMessage, "type" | "content"> & {
  type: "result";
  content: { status: "interrupted"; final_answer: { thread_id: "thread"; turn_id: "turn"; message_seqs: [] } };
  runtime_metadata: { request_id: "request"; attempt_id: "saved" };
};
type TerminalWithoutMetadata = Omit<VersionedTerminal<AcpAnswer>, "runtime_metadata">;
type PatchWithoutMetadata = Omit<Snapshot, "runtime_metadata">;
type NullSourceOnOldTerminal = Omit<OldTerminal, "runtime_metadata"> & {
  runtime_metadata: OldTerminal["runtime_metadata"] & { record: null };
};

export type RuntimeRecordResponseAssertions = [
  Expect<AcceptedByBoth<Snapshot>>,
  Expect<AcceptedByBoth<ToolUse>>,
  Expect<AcceptedByBoth<ToolResult>>,
  Expect<AcceptedByBoth<CodexPatch<CodexToolWithoutItem & { item_id: "original" }>>>,
  Expect<AcceptedByBoth<WithRecordFields<ToolUse, ClaudeWork<ClaudeChild>>>>,
  Expect<AcceptedByBoth<WithRecordFields<Terminal, { source: ClaudeRoot }>>>,
  Expect<AcceptedByBoth<RuntimeText>>,
  Expect<AcceptedByBoth<Work>>,
  Expect<AcceptedByBoth<PendingWork>>,
  Expect<AcceptedByBoth<WithInput<PendingWork, PendingThread & ParentThread>>>,
  Expect<AcceptedByBoth<VersionedTerminal<AgyAnswer>>>,
  Expect<AcceptedByBoth<VersionedTerminal<AcpAnswer>>>,
  Expect<AcceptedByBoth<WithObservation<ClosedUnknown>>>,
  Expect<AcceptedByBoth<ClearingUpdate>>,
  Expect<AcceptedByBoth<OldMessage>>,
  Expect<AcceptedByBoth<OldTerminal>>,
  Expect<AcceptedByBoth<Omit<OldTerminal, "runtime_metadata">>>,
  Expect<AcceptedByBoth<OldBody>>,
  Expect<AcceptedByBoth<OldToolBody>>,
  Expect<RejectedByBoth<NamelessSnapshot>>,
  Expect<RejectedByBoth<UserToolResult>>,
  Expect<RejectedByBoth<ToolRoleUse>>,
  Expect<RejectedByBoth<ToolResultWithoutCall>>,
  Expect<RejectedByBoth<ToolResultWithNullCall>>,
  Expect<RejectedByBoth<CodexPatch<CodexToolWithoutItem>>>,
  Expect<RejectedByBoth<WithRecordFields<ToolUse, ClaudeWork<ClaudeRoot>>>>,
  Expect<RejectedByBoth<WithRecordFields<ToolUse, ClaudeWork<ClaudeRoot & { agent_id: null }>>>>,
  Expect<RejectedByBoth<WithRecordFields<RuntimeText, ClaudeWork<ClaudeRoot> & { text_purpose: "progress" }>>>,
  Expect<RejectedByBoth<WithRecordFields<Terminal, { source: ClaudeChild }>>>,
  Expect<RejectedByBoth<UserAnswer>>,
  Expect<RejectedByBoth<StructuredAnswer>>,
  Expect<RejectedByBoth<EmptyUpdate>>,
  Expect<RejectedByBoth<BothSources>>,
  Expect<RejectedByBoth<WorkWithoutCard>>,
  Expect<RejectedByBoth<Omit<PendingWork, "tool_input">>>,
  Expect<RejectedByBoth<WithInput<PendingWork, null>>>,
  Expect<RejectedByBoth<WithInput<PendingWork, ParentThread>>>,
  Expect<RejectedByBoth<WithInput<PendingWork, PendingThread>>>,
  Expect<RejectedByBoth<WithInput<PendingWork, PendingThread & ParentThread & { native_turn_id: "turn" }>>>,
  Expect<RejectedByBoth<Omit<Terminal, "tool_input">>>,
  Expect<RejectedByBoth<WithInput<Terminal, null>>>,
  Expect<RejectedByBoth<WithInput<Terminal, { rejected_input: null }>>>,
  Expect<RejectedByBoth<WithInput<Terminal, { attempt_context: Pick<AttemptContext, "attempt_id"> }>>>,
  Expect<RejectedByBoth<WithInput<Terminal, { attempt_context: Pick<AttemptContext, "request_id"> }>>>,
  Expect<RejectedByBoth<UngroupedAnswer>>,
  Expect<RejectedByBoth<TerminalWithoutMetadata>>,
  Expect<RejectedByBoth<TerminalWithoutMetadata & { runtime_metadata: null }>>,
  Expect<RejectedByBoth<PatchWithoutMetadata>>,
  Expect<RejectedByBoth<PatchWithoutMetadata & { runtime_metadata: null }>>,
  Expect<RejectedByBoth<NullSourceOnOldTerminal>>,
  Expect<RejectedByBoth<VersionedTerminal<Omit<AgyAnswer, "turn_id"> & { turn_id: "synthetic" }>>>,
  Expect<RejectedByBoth<VersionedTerminal<Omit<AcpAnswer, "turn_id"> & { turn_id: "synthetic" }>>>,
  Expect<RejectedByBoth<WithObservation<Omit<ClosedUnknown, "status"> & { status: "running" }>>>,
  Expect<RejectedByBoth<WithObservation<Omit<ClosedUnknown, "truncated"> & { truncated: true }>>>,
];
