# 原生子任务：观测、卡片与详情

> **Status:** implemented — 原生 helper 观测、App Server 工作卡片与只读已保存详情，含原资源寿命内晚事件。

The implemented scope is observation and presentation, including Claude
held-process late events and ordinary Codex App Server capture through bounded
retirement, as well as saved invocation observations from ordinary Antigravity
CLI sessions. A card does not prove that the parent consumed a child result or
that a delegation receives a later parent report. Codex root success may coexist
with an unfinished helper retired as interrupted. Arbitrary post-final recursive
continuation remains a separate, unfulfilled capability goal in
the [paused execution scope](../plans/runtime-execution-scope.md).

<a id="1-observation-sources"></a>
## Observation sources

The Claude Code parser normalizes `system/task_*` events. The Codex App Server
driver observes native thread,
turn and item events and collaboration tools. Ordinary Antigravity CLI observes
sub-agent invocations from ACP tool calls. The common event carries progress,
completion and names as reported by each runtime. The initial protocol probes
used Claude 2.1.274 and Codex 0.132.0. The profiles and regression cases below
define current parsing support.

<a id="2-a-sub-agent-is-not-a-delegation"></a>
## A sub-agent is not a delegation

Octopus already has agent-to-agent work: a **delegation** is a real session,
owned by another agent, that outlives the turn and can be reopened, answered
and continued (`agent-collaboration.md`). A native sub-agent is managed inside
the provider runtime and has its own native identity. Its lifetime need not end
with the parent's first turn; [asynchronous work](#work-that-outlives-its-turn) describes Claude's case. This
observation model does not itself determine the parent request's completion.

It remains an **observation**, without a separate runnable Octopus session.
Legacy cards attach to the originating tool call. App Server cards retain their
original request/attempt, child thread, actual work turn, creation parent and
triggering tool provenance where available.

<a id="3-one-shape-for-both-harnesses"></a>
<a id="one-shape-for-both-harnesses"></a>
## Shared observation schema

[`SubagentUpdate`](../../server/harness/events.py) is the current schema carried
by `HarnessEvent(type="subagent")`. It retains native task/tool identity,
canonical `tool_call_id`, status and stop reason, prompt/summary, optional usage
and accumulated progress steps. Partial updates merge with the prior observation
rather than clearing omitted fields. Status distinguishes running, completed,
failed, cancelled, interrupted and unknown.

For App Server, `card_id` distinguishes work rounds and multiple receivers of
one tool call. Resource creation can supply a pending observation before the
actual child turn is known; a subsequent actual turn binds that card. Later turns
of the same child have separate cards. A `started` tool item's completion proves
the start action was recorded, not that the child finished. `interacted` can
represent either a mailbox-only message or a triggering follow-up; it never
creates a work round without an actual child turn. A wait retains the original
work it observed, so its late response cannot complete a newer turn or rewrite
the child's creation parent. None of these facts proves parent consumption.

Binding updates that same pending work object in place: its card identity stays
stable while its actual turn and source provenance become known. A captured wait
therefore converges with direct child-terminal evidence on the original work,
including a wait that finished before binding. A second turn remains a distinct
work; neither a late old wait nor duplicate terminal evidence completes it. The
existing single output writer owns these updates, without a second completion
ledger or lock.

Historical Codex JSONL fixtures can represent a child in both stdout and the verified
rollout. A verified fresh child identity links the original tool call and card
in either arrival order. Both sources use the normal bounded stream. The
adapter's start and result pair together without consuming a pending stdout
call. If the raw IDs collide while a stdout start is pending, the synthesized
pair gets a distinct record ID. If rollout arrives first with the same raw ID,
the later stdout pair keeps its own record identity and any verified update
goes to the original card. A complete stdout pair with a confirmed child lets
the tracker omit the equivalent synthesized rollout pair. A receiver first
reported in a stdout update can bind the original card before rollout confirms
the running state. A lone stdout start still allows the rollout pair and its
verified work status. A stdout update that omits child status keeps the last
known status of the bound work and can still supply the prompt.
Rollout can supply an immediate tool anchor, with later stdout records carrying
their own prompt and result. The first tool row with the card's call ID in the
loaded transcript anchors the card. If the child is confirmed after the stdout
start is published, that tool pair keeps its existing identity. A verified
stdout spawn completion can refine the original card even if its start was
never observed or a follow-up has since opened. Conflicting receiver evidence
leaves the tool result readable and does not change the card's child. A result
received before any matching spawn evidence remains a standalone tool record.

An accepted follow-up can open its own card once the preceding work stops.
An accepted stdout continuation without evidence of preceding work starts
with an unknown status. Previously unobserved original work can be verified
between the start and completion of the continuation. A stdout successor is
settled by evidence tied to its round, such as a wait captured against it.
For a successor opened by rollout, rollout can settle it when the preceding
child turn's completion was already observed before the follow-up. An
interrupt identifies the child and the interrupt call. After an interrupt
without a confirmed child-turn boundary, settlement needs evidence tied to
the successor. A wait can update matching targets in their original
work rounds even if it reports other targets in the same result. A replay
keeps the first capture. A completion-only observation that a child is
unavailable or has stopped can update its original card while it is current.
The tracker checks each child tool frame against the captured call before
applying its child state or opening work. Conflicting frames keep their tool
output readable without updating a card. A result from a different tool or
with wholly disjoint targets in its recipients or reported states leaves the
captured call open. Only the recipient list supplies targets for card updates.
A matching completion closes the observation scope, including an empty
result. A completed ordinary tool occupies its ID for the attempt, including
when only its result was observed. Later copies keep their tool output.
Streams without a tool context preserve the first reported status and
deduplicate repeated completions. The tracker owns accepted child state and
verifies the original targets and work rounds.

The Claude parser keeps a bounded connection-local map scoped by the original
attempt binding, task ID and native run ID when available. A `task_updated`
with only a short task ID can refine an already identified task. If a later
frame first supplies its run ID, the parser binds it to the existing task
identity and keeps its spawning tool card. Reused short IDs need independent
evidence such as the parent tool or the native run ID.

<a id="4-progress-is-broadcast-state-is-remembered"></a>
## Progress is broadcast, state is remembered

Legacy progress without a saved `card_id` is broadcast over WebSocket and merged
into the in-memory snapshot when a tool-call identity is available. Its tool
call and result have their own transcript rows.

The session snapshot (`GET /api/sessions/{id}`) carries the latest observations
from a 64-entry, oldest-first cache. Entries belong to the original request
and attempt. The cache uses the supplied work card ID or, for legacy live
observations, the canonical tool call plus the receiver's task ID.
A server restart loses this live cache. A missing card or server restart does not
prove native success; request completion and resource retirement have their own
[contract](input-reliability.md#原请求完成与失败交接).

App Server status observations are durable `native_subagent` messages. Complete
child text and tools retain their original transcript rows, with the body stored
once. Status rows do not copy prompt/summary bodies. Typed `runtime_metadata`
carries request/attempt plus native thread/turn/item, root association, known
parent and phase; turn observations have no invented item ID. A tool's optional
`tool_call_id` remains independent provenance: plain native text does not acquire
one. App Server gives a spawn item and the work it opens the same canonical
call ID. The work card has its own identity and keeps it when the provider
identifies the child turn. The child's bound thread and turn select collected
text and details. A failed or interrupted spawn leaves an unbound receiver
unconfirmed through retirement. An independently observed child turn can
still bind the card and supply its own state. When child events arrive first,
only a unique first work match can acquire the parent call ID later. A
subsequent turn on the same thread gets its own identity. An early wait
remains on the original work through failed or interrupted creation and
can merge with the observed turn. Parent tool settlement, child outcome,
detail coverage and evidence of parent consumption remain independent.

In ordinary Antigravity CLI sessions, an ACP sub-agent invocation without a
bound child has a saved `native_subagent` observation. The card uses the
canonical tool-call ID. Its `runtime_metadata` stores the original request and
execution attempt, and the browser projection checks the matching ACP tool
call in that scope. A completed tool call can leave the child outcome unknown.
The call observation alone supplies no child identity or saved child detail.
[ACP driver](../../server/harness/antigravity_acp.py) · [Saved invocation lookup](../../server/runtime_record_reads.py)

Backend coalescing, tool indexing, WS and browser partials use the same scoped
item identity. A complete item clears only its own partial. Snapshot reconciliation
preserves native partials updated after the read began; an old snapshot cannot
erase them merely because no complete row has advanced seq yet. Service-generation
changes clear the previous connection's partials. Legacy records without native
metadata retain their old interpretation; no ancestry is inferred from text.

<a id="5-the-card"></a>
## The card

ACP compares redacted display fields within the attempt and call. Repeated
notifications add no card or tool result. Corrections and distinct calls
remain visible. Codex displays path, role and task separately. The launch
description adds zero steps. Count a progress item once in its bound turn.
A shortened path keeps both ends within 512 ASCII JSON bytes. The creation
item retains the original. Detail reads reconcile on reconnect and support
manual retry. A superseded read cannot replace current details.

The compact header keeps the role (`Sub-agent` when absent), available short
task description and status through completion. It omits multiline prompts,
compound commands and suspected credentials from the title and tooltip.
A parent invocation alone
reports dispatch status. It cannot establish a child result or open a child
log. Running work shows its latest available activity. Completed work shows
up to two lines of confirmed answer or `Completed · No confirmed answer yet`.
Failure, interruption and uncertainty remain visible. Claude uses the launch
description when available. Codex can recover a short task title from the
verified prompt for that work. A legacy rollout description supplies
activity, even when only the current progress event survives in a snapshot.
Later turns inherit only role and path.

Expanding a helper uses loaded observations only. It shows the answer once,
separates `Observed output`, and lists up to three recent activities in order.
Loaded tool calls take precedence over category hints. Earlier recorded
failures remain accessible through `View error`, which shows the original
tool record and its on-demand body reader. A tool failure does not settle
the work. Partial evidence can show `Limited recorded history`. The original
task, path and usage are secondary details. Routine collaboration actions
keep their raw names, arguments and receipts in the audit view.

- Claude uses the completed task summary from its live observation.
- Codex combines saved `final_answer` fragments of the bound child turn in
  transcript order. Progress, live text previews and legacy summary text
  are observed output. A wait, close or parent answer cannot supply a final.
- ACP applies replacements, appends and participant changes to the original
  message before checking direction. The message keeps its identity across
  pagination. Its last effective body fragment determines recency.
  Only attributable child output is shown.
  Even complete child session text followed by completion remains observed
  output without independent final-answer evidence.

The card and new-output indicator share fragment identities and positions
for the current display. Saving live text preserves selection in unchanged
fragments. Content hidden by the current card view does not signal new output.
In the saved log, measure only new text that the reader actually joined to
the displayed history beyond its page cursor. For ACP, resolve direction
and changed text from the reader's merged message. Its sender may be on
a saved page outside the chat window. Opening a page, loading older
records or receiving a preview hidden by that view stays silent.

The visible transcript has one entry per observed child work. A parent call is
scoped to the session, original request and attempt, and canonical tool call
ID. Each bound child keeps its own state and cache identity. Where a call
opens multiple children, each child has its own card. Versioned work uses
the original card reference. Legacy child transcripts use their complete root
and child thread/turn association. Older observations with insufficient
identity remain readable at their original location and can show their own
summary.

Visible parent tool rows retain their audit controls. Legacy live helpers and
verified ACP invocations can share the parent tool row. App Server work has its
own transcript row, keyed by the work, with parent call evidence supplied from
the verified tool row. That keeps the card mounted as audit rows arrive or a
snapshot replaces live events. A live snapshot can supply a work entry before
the saved card is loaded. Paging in the saved card keeps the entry's expansion
and the user's selection in unchanged text. A window with only child output
keeps its mounted row when the saved card or snapshot observation for that
child turn arrives or the snapshot observation is evicted. During pagination
the conversation view keeps expanded native work mounted until its reading
position settles. The underlying transcript retains its original sequence
and tool records.

Cards display the parent call's recorded return, the child's observed state
and the coverage of any saved details. A return settles the tool call. Child
completion needs an observation of the associated work. Ordinary AGY invocation
cards with no bound child display unconfirmed work. A detail read anchors to
a saved sequence and checks the returned work identity before displaying it.
Collected child text and live previews use the same work association. Command
cards continue to show their own exit and observation evidence.

### Saved App Server details

Opening a helper shows its summary. `View saved log` opens collected history
for a verified reference to the current work. `Back to summary` retires the
read and restores focus and reading position in the expanded card. Returning
to a virtualized log restores its verified pages without moving focus.
After eviction, `Reload saved log` starts again at the first page. The
[transcript view](frontend-transcript-view.md#普通步骤与子历史的视图级复用)
owns the shared limits, read intent and invalidation rules.
Independent ACP command cards open their audit on expansion.

Both readers use `GET /api/sessions/{session_id}/native-details/{anchor_seq}`. The client sends
an original product message sequence, never an arbitrary native thread ID.
Browser reads explicitly select `view=browser`; message previews and full-item
GETs follow the [browser representation contract](frontend-transcript-view.md#浏览器有界预览与按需全文).
The byte-limited page retains the earliest contiguous matching items and uses
the last actually returned seq as its forward cursor. An individual saved item
can be expanded separately; these bodies stay local to that detail view.
If an item's original association could not fit the preview, expansion displays
the full readonly saved record, including runtime metadata, without changing the
live helper or restoring an input form.
Within one read transaction, the server checks the exact account/session,
resolves the saved work, and reads matching rows. Versioned records use the
original request, attempt, product card and verified native source. ACP work
uses its native session identity. Older App Server records use their saved
root and child threads and turns. A spawn observation can precede its child
turn. The detail follows the binding saved for that work. Conflicting
identities or duplicate sequences fail the query. A child body or tool row
can supply its own saved reference. An open reader keeps a verified reference
while it remains in the same window and identifies the same child work.
When a snapshot withdraws the active reference, even during the first read,
the reader retires its controls and outstanding reads. A surviving helper
returns to the summary. Refresh can select a newly available
reference. Archived sessions use the same reader.

### ACP session trees

Production uses an ordinary ACP connection. New and resumed AGY 1.5.31
sessions provide parent invocation evidence without a verified child target.
Keep root activity coverage, show an unconfirmed child when only the call is
known and hide individual cancellation. A matching title, session reference
or common parent cannot bind a work round. Retain the tool audit even when
a verified invocation and a child observation share a card. The following
session-tree behavior is exercised with controlled peers.

An ACP announcement binds a child to its original parent on that connection.
A tool belongs to the outer session and its call ID. A tool's session reference
stays with the tool record. Inter-session messages follow their own transcript
identity and can replace or append content at the original display position.
The shared browser preview budgets text and large blocks after preserving the
message ID, mode, replacement flag, and sender and recipient identities.
Explicit null clears a participant field. Invalid or oversized controls yield
an unavailable preview with the saved reference when one exists.
An open detail reader waits for the remaining saved pages before attaching a
live append. Other live details can appear while those pages are unread.

Announcements during load can identify the owners of new requests. Load starts
with unconfirmed current state and capabilities. The original closing observation
keeps its saved disposition. Resume publishes its bounded prefix when the
matching response succeeds, including current frames before the first prompt.
Tools and communications retain the observation scope of their first record.
A newly current detail after load first records any missing ancestor card.
Child cancellation requires
the current connection's declaration at the write point. Parent cancellation
leaves an independent child's original request eligible for its own disposition.

Collection and control have separate bounded capacity. Child tool details draw
from their own allowance. When collection closes, the original writer retains
known dispositions and records unfinished work as closed and unknown. The
cutoff freezes the card observations even if the original pipe is still open.
The writer commits the accepted prefix before handing a failed retirement to the
Manager, even when a subscriber is blocked. Controlled ACP fixtures cover this
receiver. Production
advertisement and child cancellation require evidence from the target runtime.

### Antigravity native commands

Antigravity assigns a saved work card to an observed structured command ID
within one ACP connection, native root, outer session and input group. A
child's observed foreground work segment further scopes its commands.
Calls opened while a child is idle or before an input group binds stay in
the original tool audit. Late patches keep the opening's scope. A reopened
connection keeps its own command cards. Each launch and status query keeps
its original tool call, patches and result. A completed query with a
structured target can link once a launch or another query reports the
same structured ID in the same scope. This includes queries saved before
the ID was reported. The writer checks whether a newer launch opened
before the query. An unconfirmed launch leaves the query in its original audit
until its name or ID establishes which command can own the query. Queries
opened before a later launch stay outside that launch's card. The writer's
bounded association index keeps accepting updates for tracked calls after
reaching capacity. Further calls retain their independent audit.

Command disposition comes from a structured exit code on a completed,
associated invocation. A completed query alone leaves the result unknown.
Stop, EOF and ordinary retirement close observation. Closure retains a
verified exit code and leaves the disposition unknown when no exit was
observed. Commands run by Antigravity have a command label and read-only
saved calls. Octopus background task and delegation controls require their
own typed tool receipts.

### Paging and collection

Each page rechecks ownership and its original target. `after_seq` must belong
to that precise work. Command details hold the linked-call membership fixed
for one paging pass. A new committed link refreshes through the user's current
cursor while the existing rows and expanded details stay visible. Detail reads
preserve the chat high water, display cache, usage and saved messages. The
browser's paging and read lifetime are defined in
[the transcript contract](frontend-transcript-view.md).

Available items, uncollected history and query errors are distinct. Saved
partial output remains readable with the helper's actual status and stop
reason; neither helper completion nor a readable body proves parent consumption.
Closed ACP observations with partial coverage show the saved ACP items and
report that local transcript supplementation is unavailable, including when
no child items were collected. For an unbound ACP subagent call, the browser
card reports the missing child relation when the message budget allows.
Its invocation provenance follows the validated original tool call across
transcript pages. Each status row
uses the scoped call opening and tool name established before its own sequence.
Tool bodies and attachments are outside that lookup. The provenance
is a display projection and does not grant any child operation or file access.
When a work observation records truncation, the detail view shows it alongside
any collected items. The open reader applies live observations for the same
work. A scope-matched closure can advance an open saved detail, and a live
open observation cannot replace the state already returned by the detail read.
Refresh reads the persisted coverage from the original card.
Large live prompt/summary hints are marked as truncated. They are not saved in
the native card row, so its seq must not promise a full-message read of those
omitted hints. Only collected child items have saved body references; an
uncollected helper remains explicitly unavailable without starting a host.
Malformed saved content is a query failure, not uncollected history. Necessary
complete-item recording failures still follow the original execution failure
contract, rather than being excused as unavailable optional details.

The endpoint only reads the original messages; there is no second body store,
native history host or optional live-host supplement. Opening, refreshing or
paging the panel cannot execute a model, send child input, extend a lease or
idle budget, or hold retirement. It does not recover uncaptured history.

<a id="6-agents-that-bring-their-own-sub-agents"></a>
## Agents that bring their own sub-agents

`--agents '<json>'` registers session-scoped sub-agents on the Claude CLI:
`{"reviewer": {"description": "…", "prompt": "…", "tools": […], "model": "…"}}`.
The saved agent `subagents` configuration is rendered by the Claude profile.
An empty configuration leaves the CLI built-ins available; saved user definitions
are not rewritten by startup.

The current Octopus Codex profile does not render these saved custom
definitions. This describes the integration, not every available native feature.
The remaining mapping and policy guarantees belong to the
[custom-role plan](../plans/codex-native-roles.md).

<a id="7-work-that-outlives-its-turn"></a>
## Work that outlives its turn

After a successful Claude answer, the original held process can expose a
`claude_host` Stop target while it still owns active child work. Stop and
Esc address that host together. Preserve the root answer, completed children
and queued inputs. Mark remaining active children interrupted only after
process exit and handling of accepted tail events. Missing exit proof leaves
the stop unconfirmed. BG jobs and named delegations keep their own controls.

| Backend | Work after the parent result | Status and cleanup |
| --- | --- | --- |
| Claude held process | Its idle handler persists complete late messages and broadcasts observations while the original host remains owned | Session stays idle without an active product task; late token deltas are omitted. Releasing the host interrupts remaining running/unknown cards, preserving completed states |
| Codex App Server | No held-process idle execution; only the original finite retirement interval collects accepted late facts | Root terminal closes new execution; it does not prove all helper work completed or was consumed |

The card observes backend-reported identity, state and saved messages; it has no
independent product execution authority. Root outcome, child outcome and parent
processing remain separate facts.

<a id="opt-in-app-server-capture"></a>
### App Server capture

App Server has no held-process idle execution path. Root terminal or Stop revokes
execution and question admission immediately, while the original attempt keeps
its collection identity through finite reader/proof cleanup. Late complete items,
tool results and denied approvals remain associated with that attempt. This
does not renew tool grants or permit another root input.

After the original process group and readers have retired, unfinished observed
helpers receive interrupted with the recorded reason, including parent_done or
user_stop. Confirmed completed children retain their actual outcome. EOF or an
interrupt ACK alone cannot produce this synthetic ending. The observation map is
bounded independently of the 64-card display cache; evicting card 65 cannot erase
items or resource responsibility.

On output failure, the stream retains its accepted prefix and then reconciles
known final observations from that same bounded map before its reliable error.
This includes real child terminals withheld by a full queue; only unfinished
work becomes interrupted after proven retirement. Missing exit proof instead
retains the original failure/resource responsibility and does not manufacture
helper interruption. A card cannot remain running merely because its final
event encountered output pressure. Root success remains a separate fact and is
not presented as proof that all child work was understood or summarized.

Repeated child started/completed notifications do not refresh the active root's
idle budget. Once execution admission closes, late child items and states retain
their original association without extending cleanup. The first cancellation
cause, including parent_timeout, survives a later native interrupted terminal.
Child bodies and helper status remain separate from the root's selected reply;
the [result contract](input-reliability.md#原请求结果读取) owns that selection.

<a id="8-cost"></a>
## Cost

The card displays the usage reported by the native subagent events. It does not
create a second billing record or add those counters to a parent result again.
Usage interpretation depends on the actual provider event; Codex timing and
aggregation follow the [Monitor contract](codex-performance-monitor.md).

<a id="9-testing"></a>
## Testing

Source owners: [native event schema](../../server/harness/events.py),
[session observations](../../server/sessions/events.py),
[resource retirement](../../server/sessions/processes.py), the Claude/Codex
profiles and `SubagentCard`. Current regression entry points are
`tests/test_subagents.py`, `tests/test_subagents_real.py` and the UI card tests.
Live provider selection follows [testing.md](../testing.md); the presence of a
Claude test is not evidence of current local Claude validation.

[Historical JSONL stream regressions](../../tests/test_native_subagent_stream.py)
exercise mixed stdout and rollout arrival, call provenance, and readable tool
output through Harness and the session surfaces. The [chat projection tests](../../web/src/components/ChatView.projection.test.tsx)
exercise one visible card for two source records with the same call identity
in live and reloaded transcripts.

App Server regressions in `tests/test_codex_app_server_output.py` and
`tests/test_codex_app_server_questions.py` cover multi-receiver/multi-turn
identities, stale waits, mailbox-only interaction, late items, real process-group
retirement, cache eviction and output overflow before/after child terminal.
The pending → wait-start → child-bind → wait-complete regression uses complete
framed stdio through Run, Owner and SQLite, without a direct child terminal; it
checks the same saved card, child provenance and the unchanged selected root
answer. `tests/test_native_work_identity.py` adds old-wait/new-turn isolation and
duplicate-evidence boundaries. These controlled cases prove the internal identity
invariant, not live-provider reachability. The nested fixture
`tests/fixtures/codex-app-server-0.166-nested.json` replays selected original
0.166.0 frames and retains its source metadata; replay is not a new model run.
Frontend source-adjacent tests and
`web/e2e/native-output.spec.ts` cover partial interleaving, sparse windows,
reconnect and refresh; the browser fixture does not establish native I/O semantics.
[History pagination](../../web/e2e/history-pagination.spec.ts) covers the
card order, collected body and saved detail reference when an older page adds
the original status row, as well as opening a snapshot without a saved anchor.

`tests/test_native_child_details.py` covers delayed spawn binding, distinct
rounds, tools and paging, account/refusal/integrity boundaries, archived reads,
and pending detail delivery across actual Stop retirement. Component tests
exercise stale initial/next pages on refresh, target changes and same-service
reconnect. The browser case opens saved details after completion and reload,
with an execution audit proving that viewing makes no model request.


Claude Code and Codex parser snapshots (including the anonymous
`task_updated`), the session-manager path (broadcast-only, snapshot-carried,
bounded), the out-of-turn path (post-turn events persisted and broadcast,
runs closed out when the process goes, an event for a deleted session
ignored), `--agents` argv rendering, the card's states in the UI, and
real-CLI tests that drive an actual `Task` through the harness, register a
sub-agent an Octopus agent defined, and
let an **asynchronous** sub-agent finish after its turn has ended, asserting
both its completion and the agent's follow-up report survive.

<a id="10-limits"></a>
## Limits

* **Custom sub-agent definitions for Codex** are not rendered by the current
  profile. A transport change must verify its own supported native surface.
* **Opening a sub-agent's full native transcript.** Collected App Server child
  body and tools are readable in its saved details. Uncollected transcript
  history remains unavailable through this interface.
  The product does not expose arbitrary native history beyond its captured rows.
* **Steering a running sub-agent.** Provider-supported model tools may address
  children inside a turn. The product UI has no general human child-steering control.
