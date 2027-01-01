# Harness：当前运行时边界

> **Status:** implemented — 统一公共 Harness、运行时 profile、执行资源所有权与显式能力。

## Responsibility and rationale

Feature code expresses intent through `Harness`: streaming turns, one-shot text,
login, transcript operations and capability queries. `RuntimeProfile` supplies
backend-specific drivers, login and transcript collaborators. Each run gets its
own driver for argv rendering, preparation, input encoding and event parsing.
The registry contains Claude Code (`claude-code`), Codex (`codex`), and
Antigravity CLI (`antigravity-cli`). Unknown kinds fail explicitly. Availability
reports whether the native executable resolves. Authentication and model
capabilities are verified separately.

One public boundary keeps schedules and sessions from each choosing
binaries, constructing credentials or interpreting native protocol events.
Profiles compose the real differences without a hierarchy of backend-specific
SessionManagers or public Harness subclasses. Fork/transcript capabilities derive
from their collaborators; steering, process reuse and tool-policy support are
independent adapter declarations. Unsupported operations fail rather than
silently changing backend or dropping a requested tool restriction.

The wire and database field remains `backend`, and the shared resume field is
still named `claude_session_id`. It stores the selected backend's native
conversation identity. On import and when saving a turn's resume ID, the
session asks `Harness.validate_resume_id` to check the value before writing.
The selected profile owns any restrictions. Claude requires an ID safe for
both a path segment and a CLI argument. Profiles without a validator keep
the ID opaque. Clearing a binding supplies no new ID to validate.

Login drivers also identify their original unpublished credential or unfinished
deletion cleanup, and own deletion through binding removal and local cleanup.
Configuration code resolves that declared owner even after the current row is
gone; it does not infer a backend from a directory or inspect a login manager's
private registry. Device publication, target exclusion and the original COMMIT
boundary are maintained in the [credential contract](harness-credential-reauth.md#codex-device-operation-ownership).

## Assembly, execution and retirement

<a id="instruction-assembly"></a>
### Instruction assembly

`assembly.py` prepares a neutral `TurnContext`: absolute cwd, persona and trusted
turn instructions, selected MCP entries, credential, memory location and model
settings. A profile renders that context into its protocol. MCP entries retain
namespace, transport and identity; changing a namespace changes model-visible
tool names. Connector and built-in tools share this assembly path.

Each call to `assemble_turn` selects built-ins, task-scoped Wiki and connector
installations once. The default includes all built-ins. An explicit empty
list selects none, and unknown legacy keys are ignored. Duplicate mount
names fail before credential issuance. Backend encoding can introduce
additional collisions, checked separately during preparation.

Mounts, framework guidance and reuse checks share that selection. Guidance
respects the backend's operation policy and the dependencies of each action.
For example, delegation requires a request and either a target name or an
existing delegation ID. A parent answering a question cannot provide human
send confirmation. Without that channel, Gmail guidance permits only available
draft operations for outgoing mail. Restricted resume can retain transport
routes for rejecting calls without recommending those tools. Preflight,
launch and execution each check their own authority.

MCP configuration is specific to each execution mode:

| Mode | Configuration boundary |
| --- | --- |
| Claude ordinary interaction | Selected invocation config with `--strict-mcp-config`; native extra MCP entries are not inherited. |
| Codex ordinary App Server | Per-invocation field overrides; native home/project entries can remain visible. Detected selected-namespace conflicts fail preparation before business input. |
| Antigravity CLI ordinary ACP | Selected entries in `session/new` or `session/resume` `mcpServers`. A materialized [native ask bridge](#antigravity-的长-ask) supplies its entry through run-private settings and removes it from `mcpServers`. |
| Text worker | API request uses `tools=[]` and `tool_choice="none"`; it does not launch an ordinary CLI host. |

The [Codex contract](codex-backend.md#native-mcp-configuration) owns merge and
conflict details. Effective configuration and actual thread tool discovery
are separate observations. Tool visibility
does not grant an Octopus effect: each endpoint still verifies its current scope.

`compose_system_prompt` combines framework tool guidance, saved Agent persona,
connector instructions and the profile-selected memory blurb. Framework guidance
describes Octopus tool/runtime behavior; persona describes the role; project
AGENTS/CLAUDE files own project rules; canonical memory owns durable preferences
and pointers. They do not become four copies of the same engineering contract.
Request-specific trusted knowledge restrictions stay associated with that request.

The same original request context carries its interaction policy through child
work and asynchronous returns; a machine return does not turn human work into
an unattended root. Policy controls waiting, without creating permission or a
new Harness execution state. Human native blocking pauses question/idle expiry;
Stop, execution termination and the whole-turn cap still close the original
attempt. See [question ownership](input-reliability.md#原工作交互策略与等待)
and [watchdogs](turn-safety.md#per-turn-watchdog-idle--overall).

Claude Code renders the composed instructions into its native invocation and
can retain a compatible host. Ordinary Codex applies controller instructions at
thread start/resume and may update a resumed thread. Antigravity CLI appends the
instructions in ACP session creation or resume. Their Agent memory inputs are
defined in [memory wiring](memory.md#per-harness-wiring). The tool-free text worker
assembles a separate one-shot request.

### Execution and resources

Text helpers and model probes check for caller cancellation even when a
deadline fires concurrently. An unconfirmed exit keeps the process and private
configuration with the original owner and blocks installation handoff. Final
shutdown reports unresolved exit or cleanup. Schedule parsing returns 422
without creating a definition. File description lookup returns 502 and keeps
the description for retry. An explicit file path bypasses model lookup.

[Spawn preparation](../../server/harness/spawn.py) centralizes executable
lookup, child environment and working-directory identity checks. Each caller
retains the original process, readers, cancellation and retirement obligations.
App Server owns its direct observation stream. The shared Run handles bounded
delivery and backpressure without an auxiliary observer queue.

Child launch removes service secrets and unrelated model credentials before
binding the selected login and invocation permissions. Background scripts
retain model login access. Claude passes file paths for MCP and optional
login settings. Both files use mode 0600 in the same private 0700 directory.
The launch owner retains cleanup responsibility through confirmed exit.
A failed signal does not skip group verification, reader cleanup or private
file retirement.

Protocol readers check frame structure and typed request IDs before matching.
Preserve identity and byte accounting before replacing malformed text for
display. A lossy path cannot identify a file for replay, rewind or transfer.
Codex uses one deadline across write-lock admission, writing, drain and
reply. Expiry before writing leaves the frame unsent. A drain timeout after
writing closes further writes under the lock and retires the connection.
The original Run still checks received acknowledgments.
Codex bounds one-shot output to 4 MiB per stream and validates the complete
terminal before publishing text. Claude history isolates malformed blocks
and keeps tool matching within the original user boundary.

SessionOwner retains credential context during preparation. Each producer
protects values until the Run takes ownership. Register launch secrets and
the initial input challenge before use, actual MCP secrets on assembly and
later challenges with active stream readers. Use original errors in memory
for classification and attribution to that attempt. Apply [diagnostic
filtering](../../server/diagnostics.py) before logging, publishing or saving
results, including nested provider data, late failures and cleanup errors.
Match known credentials and their serialized forms before exposing run output.
Structured diagnostics use field and header names. Free text uses common
header, key/value, token and URL forms. Stderr and ACP share these rules
while retaining their own buffering limits and event boundaries. Filter
protocol errors after adding context and Compact reasons before publication.
Keep useful context within the existing size limits and discard private protocol material.

MCP ask retains the original SDK Request, accepted creation command and waiter
through [confirmed original-call cleanup](#mcp-question-retirement).

Discovery checks the executable selected for ordinary interaction, using the
same profile selector as invocation construction. Codex reads
`OCTOPUS_CODEX_APP_SERVER_BINARY` at the operation boundary; an invalid explicit
path does not fall back to another PATH entry. Preparation validates the
native protocol and required effective configuration, not an exact version or
binary digest. Availability proves resolvability/executability, not
authentication, model access or readiness of the
tool-free worker and device-login commands.

Codex control sessions select the executable on the service PATH before
adding fallback directories for script interpreters. Shared spawn preparation
checks argument size and establishes the process group. Credential filtering
and the supplied CODEX_HOME apply to the child only. The control session owns
its temporary working directory through process retirement.

SessionOwner owns mutable execution state. For each attempt it binds the
deadline, input recorders and question wakeup to its HarnessRun. Managed
preparation, spawn, stdin, reader and retirement operations report their
original results to the Owner. HarnessRun retains native resources and bounded
event delivery through confirmed retirement. Input delivery, committed business
outcome, notification and resource exit are separate facts under the
[execution contract](input-reliability.md#原请求完成与失败交接).

Cancelling a start waiter leaves the original spawn owned by the original
retirement task. Only that spawn's completed result can establish a definite
launch failure without a child; a pending or cancelled spawn is not such proof.
A late handle can arrive after its leader has exited while descendants or
buffered output still retain the pipes. Retirement therefore confirms the
captured group's exit, both pipe EOFs and the original process wait. Original
protocol readers finish before the shared raw drain takes over each pipe;
that drain consumes stdout/stderr concurrently in 64 KiB chunks without
accumulating their discarded output. Business output and diagnostic collection
remain with the original readers. Missing input-history or private-settings
cleanup still fails retirement even when process resources are proven absent.

One-shot calls are owned by their original registry Harness. Before the first
possible suspension it registers the caller and resource operation, retaining
the original spawn, process-group retirement and private-settings cleanup.
A public timeout, repeated cancellation or a finished waiter does not prove
retirement. A late spawn is joined by that same operation; only confirmed group
exit, pipe/wait completion and private-settings cleanup release its installation
drain blocker.
Confirmed launch failure without a child still closes private settings. Failed
exit or cleanup proof retains the blocker and causes shutdown to report failure.
Installation quiesce closes admission synchronously; shutdown joins the original
retirement futures. Reopening cannot discard unresolved resources.

`RunDriver` owns protocol state. The profile selects a driver for each recipe.
Claude Code's driver parses stream-JSON and encodes native input. The ordinary
Codex App Server and Antigravity CLI drivers handle their own RPC requests,
responses and notifications. Native history reads have separate entry points. `DriverHost` exposes scoped input, control and
recording operations. The shared run checks authority immediately before spawn
and business writes, and owns readers, backpressure, process groups and
retirement. The session Owner decides and commits the product outcome.

For pending [fork replay](session-rewind.md#history-replay-and-first-turn-state),
the original run records possible delivery before business I/O and asks its
driver for saved opening-input evidence at result, EOF and retirement boundaries.
The original recorder commits the native continuation and replay consumption
with input delivery facts. Antigravity collects replay inside the live run
before delivering its terminal and uses that run's lease and deadline at the
proof commit boundary. A definitely
unsent retirement preserves replay. Missing saved-history proof after possible
delivery stays uncertain. Claude supplies its own session/opening-UUID/storage
observation and keeps stream-JSON, held processes and spill handling.
Cold continuation reads the committed history ID and any required input safety
evidence from the same database snapshot after the preceding writer retires.
Ticket handoff receipts and file-path disclosure read their own saved evidence
according to the recorded format.

`can_observe_context` and `can_compact` are independent profile declarations.
Ordinary Codex and Claude declare both. Antigravity declares compaction and
checks the current session's command advertisement before writing. One-shot calls
use their own profiles. `HarnessRun.start_compact` requires exact
resumable history, reusing preparation, authorization, readers and retirement.
Unsupported drivers refuse it. Compact skips message/attachment/Wiki/replay and
automatic continuation paths. Driver history effects remain distinct from the
Owner's outcome; see [input reliability](input-reliability.md#native-compaction-requests).

`HarnessRun.close_admission()` synchronously closes new input/tool admission and
revokes its run lease and Wiki binding. It leaves the original proof readers and
resources owned. Starting retirement reuses that closure before starting the
original cleanup task. Stop can therefore close admission before storage waits
without losing late native input proof; closure alone is not an exit proof.
An unambiguous ACP prompt response starts saving acceptance when it matches the
original input. The Owner still selects the execution result. If the original
retirement fails, Harness freezes observations and gives an already registered
acceptance write a bounded join before transferring the failed resource.
Claude's `retains_retirement_output` is independent of multiplexed RPC support.
For a possibly sent input, collection remains owned until the original consumer
finishes the ordered prefix, including context observations and terminal/EOF
closure. Parser EOF alone cannot release this obligation. Admission closure
captures it once through retirement; an unstarted spawn or fully consumed held
stream has no such prefix. The original Owner commits finite late context facts
under their captured request/attempt, even after its reusable-host pointer is
detached. Successful retirement and consumption of both accepted prefixes
(the active stream and the observation mailbox) are required to interrupt
remaining legacy task cards. Native completion stays on the original card.
Separate mailbox quotas reserve space for task updates, tool results, task
endings and an original-attempt truncation notice. One legal bounded native
record can occupy an empty quota on its own. Truncation leaves the active
request's input, result and recording integrity unaffected.
Generic JSONL process fixtures do not inherit native history evidence merely by
borrowing its parser.
The [execution contract](input-reliability.md#原请求完成与失败交接) owns settlement
and cancellation timing.

Claude declares `can_steer=True`, `reusable=True` and `can_continue=True`;
this permits a new continuation input, not replay or exactly-once effects.
`new_driver` selects protocol operations instead of a shared stdin enum. Owner dispatch, API
capabilities and `HarnessRun.steer()` consume the explicit steering declaration;
held-process policy consumes reuse. Tool allow/deny support remains independent.
The Driver binds the first tagged Claude `init` to the possible stdin write of
its opening UUID, then matches later labels within that native session. It
routes each tool result block using the block's own tool association. It retains
recent root result UUIDs for the lifetime of their held connection, within a
fixed limit. That includes root frames seen while held or waiting for the next
write, so their replay cannot end the next input. Assistant and preview frame
UUIDs have separate bounded windows within their native session on that
connection. First-seen unlabelled frames and distinct frames with the same
message ID retain their stream semantics. A native task run ID identifies
its observations across reuse of short task and tool aliases. A later run ID
can complete the already established task card. Conflicting tool results can be
saved through the original connection from held idle through the next write.
These records do not carry attempt identity or count as live activity.

For an ordinary Claude root failure accepted for the current attempt, the driver
keeps readable strings from `errors` in order, falling back to a string `result`.
The run masks its captured credentials in each field and checks the cleaned,
joined text again before limiting the diagnostic to 2,000 characters plus an
ellipsis for truncated text. An accepted `api_retry` authentication error gets
the same protection even before the first input write.
The driver supplies the [failure classification](harness-transient-retry.md#detection-behind-the-harness-contract)
from attributed provider fields before formatting the diagnostic.
Display cleanup cannot trigger credential rejection or a retry. A retry records
the safe attempt diagnostic. At settlement the Owner combines any recovery
guidance with that attempt's diagnostic once, using the generic failure message
when both are absent. Completion, the WebSocket terminal and saved history share
the resulting `TurnOutcome.message`. Late results on a held connection or before
the next write cannot supply it. Successful results identify already saved
answers, and [manual compaction](#claude-native-compaction) has its own rules.

The host timestamps a validated attempt end before formatting or publishing
diagnostics. The Owner checks actual write and collection times against the overall
deadline and the finite collection deadline. A history proof scans at most
the final 96 MiB of the captured regular JSONL file. It still needs an exact
session, opening UUID and saved message match. The Run signals a cancelled
scan to stop between reads and joins the original worker during retirement.
When EOF or Stop occurs without a root result, an exhausted scan leaves
installation unknown and retirement confirms the worker's actual exit.

The Owner saves current output and the terminal while an older observation
waits for publication. Its notification queue retains storage order with
captured late observations, including observations pending after the original
request finishes. Execution retirement can be confirmed before notification
delivery. If the 256-frame or 8 MiB deferred stream budget is exhausted,
the original receipt reports failed notification delivery and the committed
reply remains readable. A single legal large frame can occupy an empty budget.

The ordinary Codex App Server profile declares steering/continuation true and
reuse false: it steers its captured active root and creates a fresh host for
an evidence-qualified later attempt after the original writer retires. The Owner
retains recovery budgets and settlement; continuation does not replay unknown
input or reopen success. Driver-resolved controls carry across attempts within
the original request's configuration. Explicit subsequent requests can still
resume the same native history under the
[native recovery contract](codex-backend.md#error-source-and-recovery).
Runtime profiles also
declare `native_input_evidence`: Owner uses that actual driver contract for
pre-recording input facts. Synthetic process peers declare their own capabilities;
backend spelling or a stdin pipe cannot grant native evidence.

<a id="claude-native-compaction"></a>

**Claude native compaction.**

Manual compact retires any previous held writer, then cold resumes the exact
captured session ID and sends one `/compact` frame with its own input UUID.
Ordinary messages may still reuse a compatible held host. The separate compact
operation avoids depending on a prior message's Wiki/instruction spawn signature.
Known `init.slash_commands` unavailability refuses the command before writing;
first init may follow the initial input, so it cannot be a universal pre-write
handshake. A contradictory resumed ID rejects the stream without rebinding the
product session. Command lifecycle, result and explicitly identified observations
must match the original UUID/session; a background notification or older input
cannot end its observation interval.

An original manual `compact_boundary` proves applied history. Automatic
boundaries update the meter without satisfying a manual request. Neither
`status=null`, command synthetic usage, boundary pre/post token metadata nor an
outer success envelope proves a new request sample or a successful no-op.
`local_command_run`, `local_command_outcome` and native failure text are retained;
a native local failure vetoes an outer success. An unassociated terminal cannot
write a new native session ID or replace a previously observed failure reason.
An associated terminal without result text retains its valid string-list
`errors`; an already observed local failure reason keeps precedence.

No-op requires the advertised command, matching start/input/session, a complete
protocol stream, successful native command terminal, no local failure/boundary
and the affirmative reason `Not enough messages to compact.` It preserves the
prior sample and clears activity. The raw 2.1.319 fixture
`claude-context-compact-2.1.319.json` contains an empty-history failure,
not evidence of a successful no-op. EOF/Stop without confirmed
boundary/no-op keeps unknown effects and invalidates the old sample. The Owner's
business outcome stays independent of effect. See the
[Claude protocol fields](../reference/claude-cli-protocol.md) and
[sample contract](model-reasoning.md#上下文样本与配置绑定).

For a reusable host, Wiki scopes bind through its original live run lease so
compatible later requests can install their own task. A non-reusable run uses
its original task scope directly, including when its initial input uses stdin.
Both paths preserve current Wiki authorization.

The possible-send boundary follows the actual transport: argv can contain the
business input when spawn is submitted; stream input becomes possibly sent at
its write. `send_input` delegates encoding through the driver. Local write/drain
confirmation does not prove native acceptance or model consumption.
For App Server, spawn and handshake carry no business input. Owner records
initial `not_sent` before starting preparation; the driver commits possible-send
evidence before the business frame. The original submission retains these facts
through Stop and late observations; see
[native input evidence](input-reliability.md#codex-native-input-evidence).
Native accepted/rejected proof uses the existing cancellation-protected recorder
and database deadline, so cancelling its reader cannot discard a proof already
observed. The recorder reports a committed-change signal to the original Owner;
only Owner advances notification revisions. The serial writer validates an
App Server target after authorization and immediately before its write.

Antigravity ACP reserves the original RPC and native session identity in
SQLite before the locked prompt write. If cancellation or a final check
prevents that write, the original writer records local rejection for a committed
reservation. An existing `not_sent` record already establishes that the input
was unsent. During retirement, the run captures original HTTP dispatch,
correlated managed tool receipts, and unsettled native observations. The
Owner uses the original terminal transaction to save this evidence after exit
is proven. The [history recovery assessment](input-reliability.md#antigravity-history-recovery)
uses the original submission and terminal for the next admission.

The Antigravity execution binding captures the directory identity, executable,
effective user, project settings, host settings and login material. Each
supported configuration file is limited to 1 MiB. A metadata change triggers
a bounded check of the file. An atomic rewrite can pass with the same path,
mode, ownership and bytes. A changed executable or a change in which settings
files exist invalidates the prepared input. On first launch, AGY 1.5.31 can
create its built-in default configuration. The Run accepts only the recognized
initial contents at the expected path and binds subsequent checks to that file.

Ordinary startup executes the selected program directly. For
[steering](inline-steering.md#current-capability-and-delivery), the Run uses
targeted inotify watches on effective configuration sources and native MCP
routes. It does not scan every plugin or skill file. If the Run cannot verify
the assembly or loses observation, steering closes for this attempt. Ordinary
chat can proceed while its own binding, authority and deadline remain valid.

The [private ask bridge](#antigravity-的长-ask) requires a verified mount.
The Run checks the executable, working directory, authority and deadline
before granting a single launch permit. A failed check ends the attempt
without retrying or falling back to ordinary startup.

After asynchronous preparation, the Owner holds a SQLite write transaction
from the account, credential and application checks through the synchronous
stdin write for every Antigravity prompt. Claude and Codex also use this
guard for steering writes and handoff openings. Only the opening
checks a pending conversation handoff. The transaction can defer cancellation
while waiting for SQLite. The Owner checks for that cancellation immediately
before issuing a private launch permit or writing a business frame, even
during failure takeover while the original Run is still live.

The original writer checks the directory, execution binding, current options
and target at the write boundary. It marks possible delivery and calls stdin
without yielding between those operations. The transaction ends before drain.
Cancellation during commit comes after the write. If the pipe write
failed and cancellation arrived during transaction cleanup, cancellation
propagates with the original failure as its cause. As with a partial write or
lost settlement, delivery stays uncertain until independent evidence settles
it. A `pre_send` refusal names the failed check. The Owner offers a safe retry
only after closing admission and reading durable proof that the original
attempt never sent the input.

Domain wrappers report a pre-write rejection or an unconfirmed effect inside
the original HTTP call. Connector write failures and lost local write responses
can leave an effect unknown even when the SDK returns a result. Managed launch
receipts still require their original ACP observation.
Control requests that require active execution authority, including configuration
writes and fork history verification, recheck it under the original connection's
write lock after any lock wait. They do not record an input submission. Protocol
replies and retirement frames can still use that connection during cleanup.

For an ordinary Antigravity run, a matched root response becomes a completion
candidate after the original input group settles at the protocol boundary. The
Session Owner checks the saved output prefix, original questions and deadline.
The Harness rechecks buffered complete frames and registered replies before
closing admission. A daemon recipe keeps its own completion boundary. A private
close and load for installation proof starts after Owner approval and uses the
original live control and commit checks. The close write marks the original
subtree for terminal replies before the peer can acknowledge it. The finite
root tail can update saved tools, communication and progress after answer
selection. Incoming root text is bound to its answer group before streaming
redaction. The same matcher spans the answer boundary and the finite tail.
A clean stdout EOF can resolve text already held at the answer boundary even
with no close capability. The matcher checks all observed text for credentials
that cross this boundary. Additional ambiguous text in an incomplete tail stays
masked. At the collection cutoff the Harness saves the rest of its parsed
batch, then the driver's bounded redacted suffix, before closing child cards
or reporting a failure.

When ACP business admission closes, the original write lock selects each
required RPC's final protocol action. A response already at the write point
keeps that action. The terminal's versioned response facts bind the local
choice, actual action and pipe evidence to the original attempt and connection.
Prior attempts keep their own scope. History, typed import and storage
verification validate the relationship between disposition and write evidence.
The same retirement deadline bounds reply and close traffic.
A parent close uses the capability advertised on that conversation connection.

For multiplexed App Server I/O, stdout never waits for display capacity or an
input-proof database commit. `RunDriver.receive` synchronously separates responses,
native requests and notifications; both RPC directions have independent IDs. Existing run-owned
proof tasks preserve observed input acceptance/refusal in order and are joined
before collection closes. One write lock serializes complete control and
business frames. Native question replies use that lock's final eligibility
check, after all prior awaits; see [question ownership](codex-backend.md#native-question-control).

The native event handoff uses one deque with a 256-event / 1 MiB serialized
payload allowance for root and general observations. Streaming ASCII JSON accounting includes every final event field,
including content and any retained raw data. Identity normalization precedes
admission; queued fields do not change, and reclamation/dequeue subtract the
original charged size. This is a payload budget rather than an RSS bound.

Multiplexed `text_delta` and `thinking_delta` previews share the same admission
rules. Run omits either preview when it would exceed the count or byte limit,
even for a single oversized preview in an empty queue. A necessary event that
fits leaves queued previews alone. Under pressure, Run removes both kinds of
preview from the affected allowance in one stable pass and rechecks capacity.
It preserves the order and source of every necessary event, including
persistent text and thinking records, final answers, tools, questions, control
and structured receipts. There is no tail concatenation or incremental
string-growth accounting. One legal oversized necessary event may occupy an
empty queue under the native line limit only for a driver without a strict
event budget.

ACP tool snapshots retain both `args` and `rawInput` identities. Equal original
values can share one masked body. Comparison preserves nested scalar types
and array order. Equal masked output alone cannot establish equality.
A one-sided change that separates the values retains the other side and
charges both independently for the rest of the call. The input fingerprint,
preview, pending settlement and receipts count against the existing limits.
Admission checks the entire replacement before publishing it. An oversized
update leaves the previous snapshot intact and cannot evict in-flight work.

Child invocation previews remember the last nonempty change to `Role`,
`TypeName` and `Prompt` per source. When both sources change a field together,
`args` wins for that field. Repeating an unchanged value cannot undo a newer
correction from the other source, including when dispatch arrives late.
Execution still prefers `rawInput` when present. Preview changes confer no
authority over receipts, patches or cancellation.

The ACP driver admits up to 32 work cards per run using the serialized shapes
of their required observations. When presentation reaches that allowance, the
driver retains the control association and reports a coverage gap. Confirmed
foreground transitions and valid nonempty text count as live progress for an
associated child. The bounded tool identity index retains each call's first
source, execution status, output changes and new verified file paths by original
session and call ID. File-path activity requires a stable tool kind, agreement
between path declarations in the update and the original directory check.
Tool session references and output annotations stay in the display patch.
Session-directed messages track nonempty body evidence by transcript and
message ID. The bounded activity index stores typed content digests and
keeps the first source. Valid new bodies and appends count as progress.
Participant updates use only the separate detail budget. Clears and identical
replacements leave the clock alone. Only a content block with the standard
required fields and valid body can update the body digest or reset its
redactor. Invalid content leaves both intact.
Resume stages tool and message activity independently of optional detail.
For root communications with missing body fragments, matching resume success
masks any undecided staged suffix. Later appends stay out of the transcript
until a valid whole-message replacement establishes that message's redaction
context. Before writing a new input challenge, the Driver registers it with
the open root and child message redactors in place so they keep their
undecided suffixes. New message streams and whole-message replacements inherit
the current secrets. If the bounded index of root message gaps overflows, this condition
applies to all root communications. Empty ordinary text and empty text appends
use no staging allowance. Loss during staging or projection updates coverage
on the original card through a required observation. The accepted prefix stays
available. Exhausted collection stops new optional details and labels for that
child, including label changes arriving after a known staging gap and before
resume succeeds. A clipped text frame marks coverage and leaves later frames
eligible for collection. The activity index continues to recognize valid
progress, including complete replacements, for its indexed messages. At
retirement and at the private close before Rewind load, each child's text and
communication streams use current coverage to decide whether to mask an
undecided tail. Each stream's released records are charged to the original
child before the next stream is closed. Admission retains only the contiguous
prefix of each message, including during live delivery and resume. A rejected
patch discards its queued dependent appends. Other messages retain their own
prefix and tail. Compaction summary replacements and later chunks share a
bounded matcher for the same native session and compaction ID. A replacement
masks its undecided tail in the saved snapshot while the matcher retains its
context. Status-only updates preserve the pending summary. Completion releases
an ordinary tail when that stream has complete coverage. Cancellation, failure
or a broken stream masks uncertain text. A missing fragment or a replacement
with an invalid status pauses appends until the next valid replacement.
Each gap is reported once for the affected prefix. A notice without an ID
can affect prior streams in that session. A new live ID starts independently.
Status and identity still publish when optional metadata exceeds the budget.
The compaction matcher remains active across prompt settlement. It closes
with the original observation stream, including the matching Rewind close
before its private load. During ordinary retirement, a matched close response
ends compaction admission. The reader's final delivery or the Harness prefix
freeze drains queued output before the remaining summary tails.
The private close records the
original card's final coverage once. The old binding accepts no further
observations until load is written, including when Stop cancels a pending load.
After load is written, history remains private until a verified response.
Omitted ordinary root text advances one bounded matcher in slices on either
side of the resume response. On resume success the accepted prefix closes with a masked
undecided tail. The continued matcher checks the pre-prompt suffix and remains
in use when the first original prompt write restores root text collection.
Matcher exhaustion reports a collection failure rather than losing its context.
An original call with no prior projection can still supply its first complete
snapshot under its original source. A child cancellation before the resume
response captures the affected pending request handles. On matched success the Host applies
cancellation only to those still eligible for their original write.
Resume failure discards the staged facts and cancellation handles.
Clearing the displayed state leaves a confirmed foreground execution pending
until `idle` or retirement. A clean EOF with foreground work still pending
preserves the matched root response and answer but reports incomplete
collection. The affected work closes without a confirmed child outcome, and
its undecided tail is masked. Closure preserves an established outcome and stop reason through
unknown snapshots until a new foreground execution or connection binding. The
handoff reserves separate capacity for coverage notices and for
each anchor, its private close record, its last known open outcome and its
current state. These required card records have a 96 KiB serialized limit.
When the card reserve fills, it folds older pending open state snapshots and
keeps the remaining observations in source order. Labels and other optional details use
the driver's detail budget, including labels included in an anchor or changed
after a rebind. The driver validates the required state before admitting labels
from the same announcement. The handoff reserves their capacity separately. Optional work
detail pressure leaves room for work states, root records and original protocol
replies when the consumer is stalled.

Antigravity ACP enforces the 1 MiB limit even for a single necessary event
in an empty queue. Large root answers and thinking pass through a continuous
matcher in Unicode slices. The driver counts JSON escapes and envelope fields
as it frames previews and saved text. The ordered answer references include
every saved fragment. Structured objects and arrays retain replacement
semantics. An exhausted event, queue, tool or redaction budget preserves
the accepted prefix, marks recording incomplete and reports
`native_output_overflow` with the capacity, measurements and terminal order.

Antigravity ACP checks normalized frame size before holding observations
behind undecided text. The driver stages at most 256 events and 1 MiB while
recognizing credentials across frames. A complete `end_turn` resolves ordinary
pending text in its original event. Interrupted or truncated output masks
undecided text. The reader closes input and tool admission at stdout EOF before
handing off final observations. Those observations retain their original context
and pass the regular identity and size checks. A collection deadline fixes the
active parsed batch and safe decoder tail before the reader is cancelled.
The same single-event size check applies to this prefix. The ordered consumer
receives the prefix, card closures and the recording failure before the provider
terminal, when present.

Each multiplexed admission decision yields only after its queue/count changes
are complete, including omitted previews, failed admission and the independent
root-result slot. The stdout reader also yields after each frame's processing or
error handling, so RPC/control responses, ignored/duplicate notifications,
pre-bind buffering and diagnostics with no display event cannot starve ready
tasks. Neither point waits for display capacity; event-level yielding also covers
one bind releasing a whole buffered batch. A yield proves no database commit,
publication or process exit and does not revoke the captured finite prefix.

Necessary capacity exhaustion still freezes admission and starts the original
retirement task immediately. A failure slot outside the saturated queue preserves
the accepted prefix and prevents a successful result from hiding output loss;
ordinary command retention and omitted previews create no recording issue.
Provider terminal facts remain separate. After confirmed retirement, stream
delivery reconciles final helper observations from the same bounded projection;
no extra output/completion ledger, replacement attempt or automatic rerun is
created. Claude keeps the ordered stream for active output and
offers observations tied to a previous attempt to the original session writer's
bounded mailbox. The writer can save this prefix while publication is blocked,
and Stop can retire the process independently. Unattributed legacy output
retains the existing stream and idle handling.

Question/control handoffs have their own finite count and byte limits. A blocked
presentation publisher cannot hide original question admission or delay terminal
closure. The Run checks the original connection and the applicable deadline
under the write lock. Once a registered request is offered a required reply,
loss of control scope at admission or before writing is recorded as a reply
failure. Capacity rejection records the eligible reply as unwritten even when
the overflow immediately revokes its scope. The first stream failure remains
primary. Recording diagnostics count
`native_response_failed_not_written` and `native_response_failed_may_have_written`
alongside the total `native_response_failed`, even once location samples fill.
At retirement the Run closes control admission and joins
unfinished reply tasks before delivering the original terminal. A request
resolved or revoked before writing can finish without a wire response. Local
driver cancellation still runs when the wire-control deadline has expired.
Native collection identity remains after execution admission closes, until the
original reader/proof cleanup ends. Raw pipe drain is not a saved complete-item
prefix.

ACP retirement cancels and joins response tasks waiting on MCP input
authorization before waiting for input proofs. EOF before the collection cutoff
can settle an observed prompt response on the original attempt. At the cutoff,
the Driver synchronously seals unresolved steer responses and requests task
cancellation. A late EOF or a task waiting on the output lock leaves the input
at its last recorded state. Process exit and collection completeness have
separate proofs.

App Server root terminal leaves the product stream open for the same reader's
bounded shutdown prefix. Execution authority closes immediately; original
observation identity is retained through collection and released afterwards.
`observed_root` supplies recording identity without execution eligibility. The
first retirement reason and admission-closure time belong to the original Run;
late events cannot change that cause or renew active time. Collection failure
keeps a reliable error after the accepted prefix. Failed retirement closes
collection without claiming exit and wakes the original Owner for existing
failure takeover. Synthetic helper interruptions require proven retirement.

Passive measurements bypass the necessary output queue and never refresh
activity. The Driver interprets native response/turn facts; Owner attaches product
identity and exposes its existing overall/idle clock read-only; Monitor uses its
bounded disposable sink. HarnessRun records entered retirement phases with their
actual grace and elapsed time, without adding a timer or changing those limits.
Optional observation drain and close share one finite deadline, and their errors
cannot replace process-exit proof with a retirement failure. See the
[Monitor contract](codex-performance-monitor.md) for source and coverage limits.

The optional `ActivityObserverFactory` accepts captured environment, activity
notification and optional resume identity, and returns the existing complete
`ActivityObserver` protocol. HarnessRun owns creation, handler attachment, start,
generation invalidation and retirement; consumers call declared methods rather
than discovering extensions with `getattr`. `close(*, deadline=None) -> bool`
reports whether observation completed within the shared deadline. A false result
keeps metrics incomplete; it is not evidence of process retirement. App Server's
native metrics can confirm a thread before a turn exists. Startup failure/cancellation, old
generations, observations after close and native lazy-turn regressions retain
these lifecycle boundaries.

Drivers normalize structured provider failures as `HarnessEvent.error_details`.
The existing recovery-message path retains that payload and original runtime
source, including after business status selection. A late failure therefore
remains readable without rewriting the selected outcome or adding a result ledger.

The run also owns local input-submission evidence and its captured cleanup task.
Its shared read-only `retirement_observation`, `retirement_state` and
`wait_retirement()` observe that task without starting
retirement or changing its original process. A live held host remains pending
even after a request driver ends; cancellation of the waiter leaves resource
ownership intact. The [execution observation contract](input-reliability.md#原执行的观察)
defines the receipt's request/attempt/work scope and consumer lifetime.

Claude classifies the original stream-JSON frame before formatting its
diagnostic. Once bound, the reader rejects frames naming another session
before they can change the answer, outcome or resume identity. Result UUIDs
seen before binding still participate in deduplication. Diagnostics combine
the launch environment and actual MCP values with generic redaction rules,
check joined fragments again and then limit the exposed text.

Claude uses stream-JSON input. A clean root result lets its driver request that
the Host retain a compatible, live process. The Owner applies the current
request's deadline, Stop and configuration decisions. Reuse opens a new input
scope and activity clock. Previously bound input UUIDs, messages and tasks
remain observational for their original attempt. Late text stays readable in
session history and is excluded from live and reopened request replies.
Ordinary Codex steers only its bound active root and retires its host
after that root. When a request needs a new host, the Owner waits for the
preceding writer's successful retirement before reading the committed native
resume identity. See [steering](inline-steering.md), [model settings](model-reasoning.md)
and [turn safety](turn-safety.md).

The manager calculates excess capacity from the full held set. A request to keep
the just-finished session protects it only if it belongs to that set. The cap
and idle reaper each select candidates from their own snapshot, capturing the
backend and held timestamp. The manager checks that the original session is
still registered. Its Owner rechecks activity, backend identity and held
timestamp before starting retirement.

Steer configuration compatibility reuses the same assembled spawn signature,
including current connector selection, while retaining the active request's
instructions. The Claude driver registers each possibly written input UUID at
the authorized stdin write. A successful drain supplies local delivery
evidence. Native results and saved opening-input proof use their own evidence.

Configuration saves and execution share transport/profile selection and driver
rendering. Static validation checks the known payload without launching a CLI;
actual preparation validates dynamic instructions, MCP and environment again.
Each driver validates its own input boundary, so an RPC text frame is not
mistaken for an exec argv value. Model-control validation is also shared.
Explicit effort, speed and tool restrictions must be supported by the actual
backend and model; an empty capability list is not an exemption. Execution uses
the logical request's captured configuration and checks current credential
authorization before spawn. A legal Agent default save does not certify every
older session's inherited combination; repair and timing follow the model
settings contract above.

Rewind uses `Harness.validate_replay` to assemble its retained transcript,
known first-turn configuration and caller-supplied new-input reserve through
the same rendering boundary. It checks the selected credential's argv/env
representation and delegates input capacity to the actual driver, without
registering an execution, refreshing authentication, starting a CLI or writing
spill files. Native defaults not yet resolved for the cwd remain unknown;
real execution still resolves them and checks current authority and actual
bytes. The session saga owns the snapshot, refusal timing and conditional
[ready guarantee](session-rewind.md#history-replay-and-first-turn-state).

退休责任覆盖启动时捕获的整个进程组；直接 child 退出或管道 EOF 不证明重定向
输出的后代 writer 已停止。未确认退出仍保留原 backend owner 和配额；请求、
assignment 或 executing 登记结束不放行 Wiki 重试。正常退出与忽略 SIGTERM 的
后代分别核验，不能靠丢弃 done task 取得退出证明。

<a id="mcp-question-retirement"></a>
## MCP 原调用退休

每个服务实例的 builtin 与 connector 同步 MCP 工具共用独立的 40 容量；内层
FastAPI 同步 API 继续使用默认线程池。等待本机 HTTP 的 MCP worker 因而不会
占满回调自身所需的容量，也不会按 namespace 各自扩大并发。调用沿原 ContextVar
传递身份；排队取消不启动 worker，已开始的调用则先等待原 worker 完成，再传播
取消。成功和抛错路径都在退出原 worker 后检查待处理取消，避免 SDK 为已经取消的
调用重复响应。真实 MCP→HTTP→同步路由回归覆盖满容量回环、普通 API 推进、
跨 namespace 上限和两种取消窗口。

Antigravity ACP 的 Run 在启动前把实际装配的 HTTP 路径及连接器安装 ID 成对绑定到
输入门所在的租约，包含通过私有中继提供的 ask。每次请求由服务端按挂载点和签名
中的安装 ID 核对，未装配的组合在 MCP 初始化或工具派发前被拒。空清单不授予
任何路由。发给 ACP 的凭据只用于 MCP 传输。服务端工具用相同身份另签 REST
回调凭据，不能用它初始化或清理该传输。输入门封闭后继续区分签名用途。
退役后只有原签名用途和身份匹配的凭据能删除自己建立的传输连接。

Harness 与后台任务在启动子进程前移除环境中的 `OCTOPUS_MASTER_KEY`。
此限制防止签名密钥随环境传递，同一主机账号对文件和进程的访问边界保持不变。

`tools/list` 在可见工具的 schema 中将本轮输入令牌声明为必填。
`tools/call` 先核验令牌和本轮授权，再移除令牌，由原 namespace 的 SDK handler
派发。输入授权遇到可恢复的数据库锁超时时返回工具错误，工具体不会执行。
工具返回值仍经过原有的结果处理，例如 Wiki 的文本字节上限。
背景任务与具名委派的回执从原 handler 返回的 MCP 结果中关联到本轮输入。

只有 ask 的长等待使用 async。实际 SDK Request 绑定原宿主，原 QuestionOwner
持有 `McpQuestionCall`，从建题开始保留已认证 scope、原 MCP RPC/session、
server/tool、实际提供的 metadata 及原 CreateQuestion envelope 回执。metadata
只作关联，不能授予权限；缺失 callId/native 身份不按名字或顺序补造。
HTTP POST 结束不证明 envelope 未创建题目；取消标记也由 `_create` 核验，
已接纳命令最终生成的准确 pending 必须观察并结算。

SDK 可先回复 Request cancelled；handler 在 AnyIO 取消屏蔽内等待原 runner，
runner 在 Owner 外观察创建结果、通过捕获的原 owner 关闭准确题目，再等待实际
REST waiter 的 finally 释放，随后传播取消。`ready` 只证明唤醒，不替代 waiter
退出。run bearer 已退休时也不恢复旧权限或把清理 401 当作完成证明。
封口 Owner 仍保留未退休 call；失败记录同时阻止自然排空和实际 shutdown，沿
既有 owner/writer failure 出口传播，不能因 task 回调移除而假成功。
runner 一旦进入取消或通信失败清理，既有 cancelled 标记阻止后到取消再次打断
创建回执、关闭持久化或 waiter 释放；真正清理失败仍保留原故障事实。

runner 完成不自行删除登记。原 Owner 在确认实际 task done 和清理成功后消费该
call，留下原 attempt 内有界的精确清理凭证并确认 consumed；shutdown join 同时
等待这两个事实。公共退休边界也检查仍登记的 call，包含 Stop 和已选故障路径，
不能提前确认 execution retired 或释放 App 槽位。

精确清理凭证匹配原 scope 和 request/attempt。Codex Driver 在原调用注册时把
原生 metadata 关联到当时的根 thread/turn 与确切工具项，再把原请求的缺项诊断
投影到同一身份。Owner 凭已结算的题目、已释放的 waiter 和已退休的 runner 核验
本地清理，provider 消费仍为未知。纯 ask 输入缺项的有限成功条件见
[Codex 完成合同](codex-backend.md#root-completion-and-selected-answer)。
领域消费者继续核验自己的产物、发布或父子交接凭证。

结构化 GET 兼容提供原已保存 resolution 和可读文本；普通 GET 的关闭 404 语义
保留。单次 408、一个 poll 取消或浏览器断线不取消原工具调用。未知 qid、认证
失败、不可达或无效响应仍为工具错误；只有准确原记录的已保存结算可证明关闭。
本地接纳回答、模型实际收到回答和本地资源退出保持不同事实。

### Antigravity 的长 ask

`OCTOPUS_ANTIGRAVITY_MCP_BWRAP_BINARY` 由安装选择。生效值为空时使用标准 ACP MCP
描述。环境文件写入的显式空值可清除优先级更低的继承值。启用原生 ask 配方需要支持
`--tmp-overlay` 的 bubblewrap、可用的 Linux 挂载命名空间，以及已完成原生配置迁移
的服务账号。`~/.gemini/config`
须有原生 AGY 创建的 `.migrated` 标记，`mcp_config.json` 可以缺失。若尚未迁移，
先以服务账号用 AGY 默认入口完成原配置迁移，再启用私有配方。准备阶段有界读取
原 MCP 设置，核对文件版本与物理工作目录。读取超时后原 Run 仍跟踪未退出的工作。
子进程在挂载视图内验证实际配置，打开原可执行文件，将进程和文件描述符交给
Run 核对。Run 最后复查授权、绑定、版本和期限，只放行一次。子进程复验挂载与
可执行文件，通过同一文件描述符执行。许可前失效时不写任何 ACP 帧。
挂载或身份核验失败时停止启动，不回退到普通启动。退出未确认时原 Run 保留
进程组、管道和私有目录的清理责任。
AGY 以 `--gemini-dir` 选择原 Run 的私有 Gemini 目录。写时复制挂载限于该目录
的 `config/`。已有的用户说明、插件、技能、安装标识与旧版历史迁移目录仍通过原路径访问。
`--app-data-dir` 显式指回原生应用状态目录，HOME 和物理工作目录沿用原值。
准备与启动确认共用 15 秒和原整体期限中先到的边界。私有视图与启动辅助资源随原 Run 收回。
AGY 在本 Run 的挂载视图读取合并后的 `mcp_config.json`，私有副本先移除与本次
ACP 装配同名的宿主条目，再写入私有 ask。其余全局条目保留，宿主文件不变。
普通启动和私有启动都检查未合并的配置来源。无法排除挂载名冲突时关闭引导。
配置内相对软链接随视图移动，指向原配置内部的绝对链接
映射到私有视图。启动准备逐段检查配置内路径，跟随中间软链接处理 `..`。
路径首次越出配置目录后，从原宿主位置查找剩余部分，宿主别名仍按访问时的
目标解析。配置视图中的普通文件写入留在该视图。登录、会话
历史和物理工作目录使用原路径。Run 完成实际进程组退休后清除私有设置。

原生配方通过原 Run bearer 和输入令牌使用同一个已挂载的 Octopus ask。逻辑
工具清单保留 `ask`，已迁入的条目从 ACP `mcpServers` 移除。有限人工期限和
原请求 overall 采用较近的已启用截止，加公共 60 秒答复余量，同时至少保留
300 秒原生连接预算。整体截止和人工期限仍由原 Owner 结算。

两项期限均关闭时，AGY 原生 `timeoutSeconds: -1` 配合 Run 内的 stdio 转发器。
转发器把原 RPC 发给已挂载的 ask，限制 HTTP 响应头、初始化应答和工具发现应答
的等待。工具流建立后沿同一 RPC 等待原答复。工具流在原 RPC 取得终态前
断开时，转发器结束原连接。私有转发器标记该 POST 使用断线收尾约定，服务端在
核验原 Run 和 HTTP session 后，只通知该 POST 对应的原调用。原 Owner 持久结算
并等待原 waiter 和 runner 退出。同一 HTTP session 的其他 RPC 和普通 MCP
客户端继续使用标准断线行为。转发器的 DELETE 回收 HTTP session。Stop、连接退出
和服务重启同样关闭原题并回收资源。
浏览器断线和一次 REST 长轮询的 408 不修改原题期限。
[AGY MCP 配置与期限](https://antigravity.google/docs/mcp?tab=cli#mcp-server-timeouts)

## One-shot, login and transcripts

`run_oneshot` is a bounded text operation with a caller-selected isolation
policy. Its default `strict_tool_free` requires an empty tool surface. Schedule
parsing and file reference resolution also accept `permission_denied_headless`
when a provider supplies a verified recipe that blocks external actions,
including launch extensions. The current Codex implementation uses a dedicated
text worker; its authentication, failure and protocol boundaries are in
[the Codex contract](codex-backend.md#single-call-text-contract). Claude uses
safe mode and an empty tool list. Normal login handling remains available
while project hooks and MCP discovery stay disabled. A caller that owns
process admission can supply an authorization callback with a checked working
directory handle. The spawn uses that handle and does not create the directory.
An adapter with asynchronous preparation admits one Harness operation. Its
probes and model execution share a deadline, use the caller's directory
authorization at each launch and retire before the result or failure returns.
Preparation supplies the verified launch inputs. Setup failure, cancellation and
deadline expiry release those resources under the same operation owner.

Antigravity ordinary sessions use host-native sign-in under the service OS
account. Each attempt owns its ACP process and resumes using the saved provider
session ID. Antigravity's headless settings leave project hooks and MCP
discovery reachable, so Schedule and Showme report `isolation_unavailable` for
model-assisted parsing. Explicit schedule syntax and direct file paths remain
available.

Login is exposed through profile login drivers rather than routed independently
by every feature. Claude OAuth and Codex native device login keep their actual
differences. Credential refresh and reauthorization have their own
[ownership contract](harness-credential-reauth.md).
The OAuth-specific `complete_oauth` driver entry carries the fixed request and
narrow credential writer into the original login task, through its database
commit. Codex's device flow keeps its separate start/status/cancel semantics.
Its scrape budget ends only when both verification URL and user code are
available. The wakeup event also signals errors/exit and is not success proof.
Missing either field times out and joins the original process/drive; a selected
error or cancellation cannot be replaced by a late successful exit. A complete
device code retains the separate user-authorization window. Reauthorization
failure removes only its staging home and preserves the existing credential
and native history. Controlled CLI regressions in `test_codex_login.py` verify
partial output, the deadline boundary, late exit and actual retirement.

Transcript import/export and fork are separate capabilities. Claude's transcript
codec supports handoff/pull. Codex and Antigravity return an explicit unsupported
result for that native transcript interface. Claude, Codex and Antigravity support [rewind replay](session-rewind.md),
whose policy belongs to the session saga. Claude and Codex provide
[full native-copy fork](session-fork.md) and artifact cleanup. Antigravity
uses product replay for full copies. Fork support and public export codecs
are independent. `ForkCopy` and `ForkCleanup` express the exact
profile signatures using `ForkArtifact`, `ForkHooks` and credential types.
Adapters reject unsupported native artifacts explicitly. The original session
saga still owns reservation, saved identity and compensation ordering; moving it
into another manager would not reduce a caller's responsibility.

### Complete typed transcript export and local pull

| Operation | Current support |
| --- | --- |
| Product complete message export / raw transcript audit export | Claude Code, Codex and Antigravity CLI, using saved Octopus records |
| CLI `handoff` import | Claude Code transcript codec |
| CLI `pull` reconstructs native transcript | Claude Code. Codex and Antigravity CLI have no transcript codec. |

Product export does not establish native pull capability. The selectors live in
[`server/cli.py`](../../server/cli.py) and the backend profiles.

`GET /api/sessions/{id}/message-export` supplies complete `MessageContent`
records to a restoring codec. It is separate from browser message windows and
the `transcript-export` audit stream, which preserves storage IDs and
duplicate sequences. Both exports, history reads and submission receipts mask
recognized diagnostic values in the returned copy. They leave saved recovery
data, user input and answers unchanged. Each export page checks the current
account/session binding in the same short SQLite transaction as its read,
for live and archived sessions.
Missing and foreign sessions both return 404.

An exported terminal includes its saved `terminal_request_id`. The typed
product import uses that ID and the original sequences to restore saved
references. A restored Compact result retains its historical outcome and
request identity. Import validates the outcome and creates a history record
without any native acceptance proof, client submission, or execution rights.
The locally reconstructed native file follows its provider's
transcript capabilities. [Session history import](input-reliability.md#session-history-import)

Complete means the actual saved record. Both exports preserve command
`tool_input.output_capture`, content and provenance; a `head_tail` record does not
contain an archived middle to restore. Older records without capture keep their
saved bodies and metadata, with no inferred completeness or backfill. See
[command retention](codex-backend.md#saved-command-output).

The first transaction captures the backend, native resume ID and working directory,
the maximum committed `messages.id` (`through_id`), `expected_count`, `max_seq`
and the oldest page. Later requests echo this `snapshot` as JSON and advance
`after_seq`; the echo is reading context, never authorization. Rows always satisfy
`id <= through_id` and arrive in ascending seq order. `next_after_seq` refers to
the last returned record, including seq zero, rather than the extra row used to
detect another page. A page defaults to 200 records and accepts at most 500.
New appends and reserved low sequences committed later are outside the captured
membership, including their use as evidence for a retained versioned runtime
record. No transaction or persistent export task spans HTTP requests; this
is a fixed-member read, not a full byte snapshot across those requests.

`octopus pull` uses this endpoint and the captured backend's existing codec,
refusing a backend without one before creating output. The first resume ID and
working directory remain its codec inputs across pages; `--cwd` and
`--project-dir` retain their overrides, and a missing resume ID generates one
local UUID for the whole export. The native ID must be a safe single filename.
For Claude history, CLI destination selection, discovery and handoff reuse the
Harness project-directory rule: the configured `CLAUDE_CONFIG_DIR` (otherwise
`~/.claude`) owns `projects/`, and every character outside `[A-Za-z0-9]` in
the working directory becomes `-`. An explicit `--project-dir` takes priority;
otherwise `--cwd`, then the current directory supplies that rule. No extra slug,
hash, truncation or search fallback is added. Offline export, pull, discovery,
handoff and authenticated import tests cover special and long directory names;
they do not establish compatibility with every external Claude CLI version.
One iterator feeds one codec invocation, retaining its UUID/parent chain across
page boundaries. Strict sequence order, snapshot identity, cursor progress,
final source count and highest seq are checked before publication; legal gaps
and empty sessions are supported. Initial duplicates refuse export, and deleted
unread members or damaged pages cannot publish a partial file. The success count
is the confirmed source count: the codec may omit events its native format does
not represent.

The CLI owns a temporary file and descriptor in the destination directory.
Download, parsing, complete iterator consumption, codec output, flush, file fsync
and close all finish before atomic replacement, followed by directory fsync.
Earlier failures preserve the existing target and remove this attempt's temporary
file; a cleanup refusal identifies the remaining temporary path. A failure after
replacement reports that the new file may already be active and does not claim
rollback. Success is printed only after the required synchronization completes.

## Source and verification

The owning code is [Harness](../../server/harness/harness.py),
[profiles](../../server/harness/profile.py), [assembly](../../server/harness/assembly.py),
[run engine](../../server/harness/run.py) and [registry](../../server/harness/registry.py).
The narrow protocol seam is [driver.py](../../server/harness/driver.py), covered
by `tests/test_harness_driver.py` through a real subprocess with a distinct input
protocol. Existing backend, held-host, helper-retirement and auxiliary-entry tests
remain the behavior checks; the seam does not replace them.
`tests/test_harness_core.py`, `tests/test_harness_claude.py`,
`tests/test_harness_codex.py`, `tests/test_harness_flow_control.py` and
`tests/test_harness_authorization_stop.py` exercise these boundaries.
`tests/test_claude_diagnostic_ownership.py` checks failure classification,
credential masking and the original outcome through a controlled process,
the browser socket and SQLite history.
`tests/test_installation_drain.py` follows a timed-out or twice-cancelled one-shot
through a refused quiesce, its late real process exit and successful quiesce;
failed private-settings or exit proof remains a blocker.
`tests/test_session_capability_projection.py` checks all four steering/reuse
combinations through real subprocess input, API projection and Wiki tool visibility.

Ordinary App Server start and precise resume are described in
[the Codex contract](codex-backend.md#opt-in-app-server-start-and-precise-resume).
The [paused execution scope](../plans/runtime-execution-scope.md) retains the
stronger post-final capability goal; the
[DeepSeek plan](../plans/deepseek-harness-backend.md) owns its unimplemented backend.
The [original implementation](https://github.com/Danuvius152/Octopus/blob/a8abac5ae0a9e3b98b7e71df003cfcd88c211571/docs/plans/harness-layer.md)
contains old API sketches and rollout evidence; current verification follows
[testing.md](../testing.md).

### Existing tests when adding a transport

Fixtures preserve the business assertion and the boundary that owns it. Fault injection must reach that boundary; refusal during unrelated setup is not evidence for rollback or retirement. Isolated installation tests bind the real producer identity and restore only their own copies.

The transport matrix covers Claude stream-JSON, Codex App Server, the Codex text worker, and Antigravity ACP. Choose each test's fixture from what it proves:

| Test intent | Adaptation and evidence |
|---|---|
| Shared request, Owner, persistence, notification or retirement | Keep original public assertions. Synthetic profiles isolate capability/ownership combinations but do not establish wire behavior; App Server adds controlled-stdio cases through the original Run, Owner and SQLite. |
| Claude wire behavior | Keep original wire fixtures; replace retired Harness setup (`StdinMode`, old helper names) with the actual driver and public operation. Preserve acceptance, UUID, no-send and cleanup assertions ([Harness core](../../tests/test_harness_core.py), [Claude](../../tests/test_harness_claude.py), [Codex](../../tests/test_harness_codex.py)). |
| Native App Server RPC and races | Use [native submission](../../tests/test_codex_app_server_submission.py), steering, questions, output and completion peers covering acceptance vs processing, original target/generation, late proof/items, blocked storage, budgets, complete-item integrity and process-group cleanup. Never substitute an exec event parser. |
| Stored/wire shape | Update additive fields or declared format only with validity and old-record coverage. Keep byte/association/integrity checks; [recording replay](../../web/src/lib/recordingReplay.json) checks backend snapshots against frontend replay. |
| Reply consumers and UI | Preserve legacy rendering, then check root/child interleaving, commentary vs final, empty/bad references and reload. [Native result consumers](../../tests/test_codex_app_server_results.py) hit actual App and named-delegation entry points. |

Move timing barriers with their owning boundary without skipping or globally converting old tests to App Server; keep text worker coverage. Synthetic peers declare real driver/capabilities via `tests/harness_profiles.py::process_profile` (replacing argv alone cannot turn a native profile into an argv peer).

Manual compact regressions (`tests/test_codex_compact.py`, `tests/test_claude_compact.py`, `tests/test_queued_compact.py`) use public session/admission/control APIs, authenticated HTTP/WS and the original Owner, SQLite and Harness with controlled stdio peers. They distinguish ACK/root/effect/terminal (including a Codex root outliving lost-ACK RPC deadline, pre-write proof, late Stop effects, recording failure and non-replay after restart) as offline protocol checks, not live-provider evidence. Composer/result tests verify original-ID GET confirmation, account/session/draft protection and attachments without duplicating server state. Claude fixtures consume saved 2.1.319 frame shapes (documented successful no-op is conditional synthetic evidence); `tests/claude_runtime.py` keeps the real `ClaudeDriver`. Terminal/EOF-before-Owner barriers verify Stop saves the finite boundary, invalidation and effect under the original input. Shared queue cases cover steer, native rejection, human questions, process retirement, independent BG returns, claim/cancel and paused quota. `queued-compaction.spec.ts` checks browser reconciliation against a mocked authoritative server, not provider I/O.
