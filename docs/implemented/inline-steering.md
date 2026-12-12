# 轮内输入、流式交互与宿主复用

> **Status:** implemented — Claude stream-JSON 引导及条件复用、普通 Codex 活动根引导和符合配方的 AGY 新建会话人工引导。

## Current capability and delivery

Claude declares steering and process reuse. Codex App Server declares
steering, and the independent Research exec leaf declares neither capability.
Antigravity ACP uses the current Run's release qualification. The
[catalog](../../server/harness/antigravity_steering.py) qualifies one Linux
x86_64 AGY 1.5.29 executable by SHA-256 for human steering on `session/new`.
It requires a sealed login view, all nine configuration slots absent, automatic
updates disabled, a root in default mode with `gemini-4-hydrogen` and `low`
effort, and only eager `bg` with `cancel`, `list` and `run`. A resumed session,
a connector or a different tool selection keeps follow-up inputs on the
ordinary queue. Managed returns also stay on the queue. Reading a
covered group from history does not qualify the next Run for steering.
AGY HTTP and session handshake capabilities describe interfaces.
A catalog entry requires near-boundary prompt traces, settlement and MCP
authorization evidence, including applicable native child checks.

The AGY Driver compares the running executable's digest, direct launch
arguments, settings observed from before launch, negotiated capabilities,
session method, effective model options and the MCP entries sent on that connection. Approved
built-ins load eagerly and approved connectors load lazily. The Owner publishes
capability changes over WebSocket and uses the same lease and active target
for dispatch. The final write checks the target and its qualification revision.
For every AGY prompt the Owner rechecks account, credential, directory and
application authority inside the [write transaction](harness-layer.md#execution-and-resources).
If application deletion commits after admission but before this check, the
writer withholds the steer and closes steering for this attempt. Once durable
evidence confirms no write, the original input returns to the queue with its ID
and position intact.
Local settings observation starts before spawning ACP and ends when the Run
closes admission. The recipe requires agent and plugin directories, their
discovery manifests and `hooks.json` to be absent in the workspace and each
ancestor's `.agents/` directory and in `~/.gemini/config/`. It also requires
workspace `mcp_config.json` in those `.agents/` directories, the alternate
project customization folders (`.agent/`, `_agents/`, `_agent/`), project
`.gemini/config.json` redirects and ancestor `.agents/settings.json` files
to be absent. Checking every ancestor covers repository
discovery when a run starts in a subdirectory. Creating one of these entries
closes steering for the run even if the entry is immediately removed.
The root session should call Octopus HTTP MCP tools directly. Native
subagents use AGY's default model and effort settings for their own work.
They can inherit the tool list while starting with a clean conversation.
Keep private input tokens out of delegation requests.

A sealed launch recipe first matches the executable, MCP
routes and observed configuration while MCP input still has authorization.
Its Run owns the sealed login, binds the
current history directories and provides private command and MCP caches.
The Run verifies that view at the active session control and business writes.
Replacing a bound history directory invalidates it even if the original
directory returns before the next write. The Run detects wrapper exit even
when unread output pauses the pipes. If the wrapper exited before receiving
login material, the Run can use ordinary launch after joining the process
group and pipes and checking launch authority again. A cold resume with
restricted MCP input uses ordinary launch.

Configuration files and the login material seen by a qualified process must
have kernel seals that prevent content and size changes. Login material stays
outside the release digest. Changes to the settings, login, history binding
or chosen executable revoke the same qualification used by WebSocket and the
final write. Restoration does not reopen admission. Mutable configuration or
unavailable observation leaves the attempt on ordinary dispatch. Material
ACP configuration changes also close steering for the rest of the attempt.
The Owner captures an ACP input target in one read. If qualification closes
before a target can be captured, queued inputs retain their original identity
and order for ordinary dispatch.
A matched dispatcher refusal closes future writes while its own MCP
authorization settles. The selected recipe binds
root answer text to the original connection for the duration of the attempt.
At the matched group end, the Driver checks the live executable and tool
grant and records the original interval's conclusion before retirement.
Cold resume uses that coverage together with independently saved replies,
output and effect settlement.

| Evidence | Current guarantee |
| --- | --- |
| Committed input claim | The original input has an execution identity; delivery is not proven. |
| Steer `confirmed` | The complete local frame write/drain returned; provider acceptance or processing is not proven. |
| App Server `accepted` | The original steer response or complete user-message client ID proves native acceptance; model processing is unconfirmed. |
| App Server root terminal | The bound root ended and admission closed; child consumption and process exit are separate facts. |

A failed or cancelled frame write may have sent part or all of its input.
The original input keeps its unknown delivery fact; a successful root does not
upgrade that fact. Claude retains its local delivery evidence; App Server adds
native evidence to the same original submission.

All user input first follows the durable [input contract](input-reliability.md).
SessionOwner owns dispatch eligibility and ordering. A supported steer is sent by
the managed stdin writer, retaining its input/request/execution identity across
awaits. Echoes are correlated by identity, not matching prompt text. A completed
primary request cannot silently prove successful delivery of another input.

Ordinary Stop pauses dispatch and preserves its backlog. New human correction can
run while that backlog remains paused; explicit resume restores queued dispatch.
Each managed return retains its own receipt in successful-admission order.
The return admission policy determines when BG and delegation results can
enter their original running attempt or wait for independent dispatch.
An unconfirmed write keeps its own delivery state while the original carrier
finishes. A committed late native rejection withdraws a timed-out return
through the retained-input recovery path.
Forked transcripts display the evidence included at each copied boundary. See the
[return admission contract](input-reliability.md#公共返回接管).

## Bound Codex root and queue qualification

An App Server attempt owns one accepted root. The driver supplies an immutable
`ActiveTurnRef` with connection generation, original attempt, thread and turn.
Owner captures it when taking over a steer; the RPC sends that thread and
`expectedTurnId`, never a native child or a replacement root. Native wait and
its return leave the target eligible while that same root remains active.
Validated root terminal and Stop close eligibility immediately, before resource
retirement or receipt publication.

Human text can steer without attachments when automatic Wiki constraints
and configuration are compatible. Explicit read/maintenance inputs, attachments,
preparation, no target and retirement use ordinary queue dispatch. Compatibility
uses the actual run configuration, connector assembly and existing spawn
signature; request instructions retain their separate steering semantics. Free
text is not parsed for model or setting changes, and steering cannot replace
spawn-time configuration or extend authorization.

The pending budget is eight inputs including the current write. Overflow enters
the ordinary queue. While a Codex target is eligible, queued human work and
managed results retain their relative admission order. While a backlog is
paused, a new human request and corrections to that request can still run.

The writer runs from input admission, independently of stdout and subscriber
progress. Complete business and control frames share a write lock. After the
last authorization await, target/lease validation and the business write have no
intervening await; terminal/Stop closure uses the same event-loop ordering.
Before writing, the original submission commits its possible-send marker.
The native protocol's explicit rejection, or proof that no send marker exists,
permits Owner to return the original input and order to ordinary dispatch.
Generic internal errors and missing acknowledgments remain unknown. They cannot
trigger replay, a different target or automatic resumption after Stop.

The current steer owns its message and persisted sequence. Its completed
preparation task retains the original immutable Git anchor across the write;
delayed acceptance or uncertain delivery never recaptures the working tree.
There is no second input-record snapshot on the queued request. Requeued inputs
are reconstructed from their original durable identity.

Observed acceptance/rejection commits survive reader cancellation through the
existing cleanup protection and database deadline. Resource cancellation starts
independently; a late proof updates only its original input. Owner coalesces
committed evidence notifications into its existing dispatch revision so Saved
inputs refreshes during an active root, including an unknown-to-accepted change.
Accepted steer keeps its input and evidence without a success notice, during
the active root or after completion. Separate execution uncertainty, including
an earlier RPC timeout awaiting root completion, remains reviewable without a
restore-and-run action. Requeued input that later runs normally does not retain
a stale steer notice. Full identity, evidence and
recovery rules belong to the
[input contract](input-reliability.md#codex-native-input-evidence).

## Live transcript ordering

On Claude, the input row commits before its asynchronous stdin write, while
`steered` is published only after that write finishes. Output persisted meanwhile
can therefore be broadcast first. The browser accepts an unseen lower seq and
merges durable rows by seq, including an unseen N arriving after N+1. Snapshot coverage
and current-window duplicate detection are separate facts. Full merge, streaming
identity, settled-question and older-page rules belong to the
[frontend contract](frontend-transcript-view.md#实时历史身份与流缓冲).

The original writer and stdout reader remain independent. `steered` is
published only after write confirmation; stdout continues independently. A visible
row proves neither provider receipt nor semantic consumption. Unknown delivery
does not authorize repeating input. Controlled driver and browser regressions use
`steeringReplay.json` to check durable lower-seq input, later output, write
confirmation and lost drain acknowledgment through real consumers.

## Output and process lifetime

Incremental text improves perceived responsiveness without making a partial delta
a persisted final message. The event pipeline coalesces display updates and keeps
completed message identity separate from in-progress text.

Claude can retain a process after a turn, avoiding a spawn for the next compatible
turn. The process's configuration signature controls reuse; changed settings,
credential, cwd or controller requirements can require replacement. Native resume
identity survives an eligible replacement. Idle reaping and capacity limits bound
held resources; original process group and reader retirement still require proof.
Codex exec does not acquire held-process steering by sharing this public Harness.

Process reuse, within-turn steering, business completion and native descendant
completion are separate capabilities. In particular, the first parent result does
not prove its native tail is complete. Codex collects a finite original prefix
through retirement; unfinished helpers can remain partial after root success.
The [native output contract](native-subagents.md) owns that observation boundary.

## Rationale and verification

Streamed input can wait for a runtime consumption boundary; the delivery
protocol does not guarantee instantaneous interruption.

Code: [Owner runtime](../../server/sessions/owner_runtime.py),
[presentation](../../server/sessions/presentation.py),
[HarnessRun](../../server/harness/run.py),
[Claude profile](../../server/harness/claude_code.py).
Verification entry points include `tests/test_session_dispatch.py`,
`tests/test_harness_claude.py`, `tests/test_harness_flow_control.py` and
`tests/test_session_capability_projection.py`. App Server regressions in
`tests/test_codex_app_server_steering.py` cover active wait, overflow and order,
configuration/connector changes, rejection, write/Stop/terminal races, lost and
late proof, and quiet stdout under subscriber pressure. Saved-input frontend
tests cover the normal WebSocket dispatch revision clearing pending or unknown
acceptance notices while the root stays active; separate unknown execution
still renders its recovery notice.
The delayed-ACK cases also verify that both timely and late acceptance preserve
the Git anchor captured before the write.

## Antigravity ACP input groups

The controlled ACP peer in `tests/test_antigravity_acp_input.py` exercises concurrent
prompts with a test profile. The target is scoped to the original connection,
session and attempt. A written steer awaiting its response keeps the target
eligible after the opening response. A reservation keeps settlement pending
while its writer completes the final target and lease checks. A correction
proved unsent can return to its original queue position and Git anchor.
Unresolved steer RPCs and pre-write reservations share an eight-input budget.
Each execution retains at most 256 inputs including the opening. At the
retention limit the adapter refuses further inline writes before reaching stdin.
Both limits move the affected unsent inputs to ordinary dispatch under their
original request IDs and in queue order. Each pending submission and queue
entry exposes `steer_pending_limit` or `steer_retention_limit` until the next
execution claims that input.
If the Owner ends during the queue transaction, takeover confirms those original
submissions before settling the remaining steering inputs, retrying the
confirmation if the database is busy. Committed entries retain their order
and reason in the paused queue. Waiting steers whose transfer did not commit
are withdrawn under their original IDs when storage confirms they were
unclaimed and unsent. They appear in saved inputs, including after archive
and restore. An already committed withdrawal keeps its original reason when
takeover finishes the receipt and removes the queue entry.

The adapter retains the last possible write order and the matching response
on each original submission. The last eligible write supplies the root's
native result, including on clean EOF if no later possible write remains
unanswered. Evidence gaps elsewhere in the group can leave a matched
native result without a proved group answer. A dispatcher method rejection
with no conflicting evidence excludes that input from the tail and withdraws
the original submission for recovery in Saved Inputs. A generic RPC error
at the effective tail supplies a failed result. A newer possible write
with no response leaves the native outcome unknown and records a gap.
A matched cancellation still governs the outcome if an earlier response is
missing. A correlated refusal settles its RPC and can retain independently
proved retirement evidence. Stop and the original deadline govern product
settlement through SessionOwner.

When all effective members return correlated `end_turn` responses and the
original execution retains their evidence, the controlled profile can save
the root text after the last applicable tool boundary through the effective
tail's response. An early opening response settles that RPC and can fall
inside the selected text. When every steer is definitively rejected, the
opening response still bounds its single-input answer. Evidence gaps keep
the readable transcript prefix and mark the result record incomplete.
The original opening terminal owns the ordered references. For the tested AGY
1.5.28 and 1.5.29 groups, `925ec271` is the earliest verified revision of the
[Reader and Verifiers](input-reliability.md#antigravity-history-recovery).
A visible correction retains that opening and group identity with its own submission
receipt. The strict reader also exposes a saved failure after selection of a
group answer when the original opening has a valid receipt for its RPC and
attempt.
With that proof, the result retains the saved failure and reports damaged
member associations separately. The opening ID and known correction IDs
must be distinct for both successful and failed groups.
The original session and opening proof travel with a copy. The result reader
checks identity claims from the copied receipt, user message and correction
link, then requires exactly one valid opening proof. A fork can retain a
user message's identity claim after losing that message's copied receipt.
A conflicting identity on a correction is reported as a member problem
if its request and attempt or its own steer receipt tie it to the execution.
A shared RPC alone leaves the conflict unresolved. A steer lookup uses its
own binding and retained user-message association to keep its result
independent when either receipt is missing.

The ACP run lease binds the assembled HTTP mounts and installation IDs.
The server checks each pair before passing a request to the MCP transport.
The credential sent to ACP has a transport-only signature. It cannot access
an unmounted route or invoke a REST callback. An authorized tool makes its
REST callback with a separate signature for the same scope.
The HTTP gate registers one challenge per authorized input after the final
admission checks and before writing to the pipe. The exact account and run
lease authorize calls, including before an ACP response. An earlier input's
challenge stays available while the original scope permits it, including
after its RPC returns. Known active foreground child work can keep that scope
open after all root prompt RPCs return.
A steer classified as definitively rejected has its own challenge revoked.
Stop revokes all of the original run's challenges before awaiting the writer.
Runtime output and diagnostics redact all registered challenges, including
split chunks. The HTTP audit identifies the input whose challenge authorized
a call. Establishing native child origin requires independent evidence.
The controlled fixture exercises a separately scoped caller and a caller
inheriting the root bearer. Their outcomes establish the HTTP gate's behavior
under those two configurations. Child capabilities in ACP negotiation control
observation and supply no MCP isolation guarantee.

Steered and queued AGY runs enforce the same input authorization.
`McpInputGate` rejects a missing or invalid `octopus_input_token` before
tool entry, even when the account, session, lease and transport match.
The server has no separate live child identity. If the root includes an
active input token in a delegation, a caller sharing the transport can
exercise that input's authority on mounted routes until revocation or Stop.

On the released AGY 1.5.29 recipe, the root completed an authorized
`bg list` and two overlapping appends. A separate default `self` invocation
reached the same route with an invalid input value. The gate denied the
request with zero tool executions. Live ACP reported one session ID and
zero `subagent_update` events. On replay with MCP disabled, the root showed
only the delegation. The unique new non-root history contained the marker
added to the failed `bg list` response after the gate decision. The marker
was absent from the tool input. This identifies the denied call. It leaves
`research` access and isolation unverified.

The [original experiments and rationale](https://github.com/Danuvius152/Octopus/blob/a8abac5ae0a9e3b98b7e71df003cfcd88c211571/docs/plans/inline-steering.md)
retain their tested CLI version and conditions. Current test policy is in
[testing.md](../testing.md).
