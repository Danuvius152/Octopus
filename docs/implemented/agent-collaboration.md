# 命名 Agent 委派：会话与工作轮次

> **Status:** implemented — 同账户异步协作、原回执完成、独立返回诊断与精确轮次取消。

## Identity and completion points

| Fact | Identity and authority |
| --- | --- |
| Conversation | `delegation_id` names the retained child session. |
| Work round | `work_id` names one initial/follow-up round. |
| Accepted input | The original submission/request and its receipt prove admission. |
| Execution | The actual carrier request and attempt prove which execution processed that input. |
| Child completion | The original committed terminal/outcome closes that execution. |
| Return admission | The stable terminal delivery input proves handoff to the parent. |
| Parent processing | That input's carrier, original completion and acceptance evidence close the parent's owned-return obligation. |

These facts do not prove the model understood or used every returned detail.

<a id="1-invocation-and-identity"></a>
## Invocation and identity

`mcp__ask_agent__ask` accepts exactly one of `name` (new child conversation) and
`delegation_id` (new round in the retained child). It returns immediately; results,
questions and errors return to the caller in later inputs. `answer`, `cancel`
and `list` operate through the parent-scoped delegation API.

Dispatch independent requests together and continue work that needs no reply.
Yield if further work depends on a reply. Read each required answer before
delivery. A dispatch receipt only identifies the accepted round.
Octo opens a fresh Vera delegation with `purpose="ticket_review"` for each ticket
and uses [ticket handoff](input-reliability.md#ticket-handoffs) to continue in
the original chat. New delegations default to consultation. Follow-up inherits
the purpose chosen at creation, including when the argument is omitted.
Consultations and older delegations without a recorded ticket binding follow
the ordinary rules and remain available in the delegation history.

The target is a non-archived agent in the same account. Missing/ambiguous names,
self-delegation, an ancestor-agent cycle or depth beyond three are refused.
The ancestor walk uses live relations first and reads missing IDs through the
[relation snapshot](current-storage-format.md#narrow-session-bindings). Missing or cyclic
ancestry and owner mismatches are refused. The child inherits the parent's cwd
and receives the request plus optional resolved file paths. It does not receive
the parent's transcript. Its persona, credential and memory belong to the target
agent. MCP defaults apply only when creating agents; saved tool selections remain.

Conversation identity and round identity are different: the child session is the
`delegation_id`; every round has a new stable `work_id`. Follow-up requires a
terminal preceding round. It can explicitly restore archived history but cannot
reuse a hard-deleted child. Concurrent independent requests use separate children.
The two modes share one tool to avoid a redundant model-facing interface.

For an MCP ask, the trusted loopback endpoint echoes a distinct call ID.
The client checks that ID and the typed receipt's parent, child, work ID
and original request. A follow-up must name the same delegation. Even
identical briefs in one turn have independent receipts.

HTTP 400, 401, 403, 422 and 429 prove pre-admission rejection on this path.
For 404 and 409 a new delegation can use the status alone. A follow-up also
requires `X-Octopus-Delegation-Admission: rejected`. The server withholds
that header on uncertain admission and maps ambiguous errors that would
otherwise prove rejection to 503. An explicit refusal settles the original
MCP call once. A timeout, redirect, server error, unmarked follow-up conflict
or invalid success receipt leaves admission unconfirmed. The original saved
admission or effect evidence remains authoritative.

Formal review belongs to an active, confirmed implementation ticket. The
binding is the original human request ID for the first ticket and the accepted
handoff's opening request ID for subsequent tickets. Registration leaves the
old ticket in effect. The receiving ticket uses the verified opening receipt
described in [Ticket handoffs](input-reliability.md#ticket-handoffs). For
Antigravity, the Owner's start receipt can establish that phase while ACP
delivery is still unconfirmed. A possibly sent opening without a start receipt
or native proof pauses formal review. A confirmed unsent handoff keeps the
original ticket. In an ACP turn, a claimed steer pauses formal review until its
delivery is confirmed or the input returns to the queue. This includes the
interval before the steer is marked for sending. Review checks the binding at
admission and again in the transaction that commits the round, before any child model turn begins.
A batch closure that commits first blocks that admission. Each accepted review
keeps the caller's return binding. Automatic returns from the opening require
its native acceptance and successful completion.

The MCP tool captures the logical request ID before calling REST. Both formal
review operations require that ID to match the verified caller's active request,
including follow-ups that inherit the formal purpose. Claude can keep the same
process and bearer across requests. Ordinary consultation accepts an optional
caller request ID.

Initial work and follow-ups capture the original parent Session under the caller's
account. The manager rechecks that instance's independent-work admission, the
captured tool scope and the original work before the round CAS, including after
waiting for the parent save lock. The CAS commits the candidate round, applicable
parent responsibility and any formal review binding. Initial prompt preparation
resolves file references before creating the child or publishing its round.
`resolve` and `stat` distinguish missing files from resolution failures such as
symlink loops or permission errors. The prompt annotates each accordingly.

After file preparation, the final parent check runs synchronously with the child
`Submit` enqueue. A missing or replaced parent returns 404, an admission conflict
returns 409, and an archive reservation or unavailable parent Owner returns 503.
A confirmed parent refusal before enqueue withdraws the initial candidate and its
parent responsibility or restores the previous follow-up round. Cleanup can retire
the original empty child or the instance reopened for that follow-up. An enqueue
that wins the race fixes parent permission for that input. The child Owner then
settles its own admission and receipt, and eligible return delivery uses the
original work binding.

After setup publication, a typed `SessionAdmissionClosed`,
`SessionAdmissionBusy`, `SessionMailboxFull` or `AdmissionIntegrityError` proves
input was refused and allows setup withdrawal and empty child cleanup. A
structured receipt of nonacceptance retains its original terminal-return rules.
A plain ValueError, connection failure or lost receipt remains
unknown even with an empty in-memory queue; a durable input may already exist.
It retains the original round, command and child responsibility instead of
claiming no execution, injecting a false failure or replaying. Follow-up keeps
its separate original CAS and rollback rules. The follow-up endpoint marks a
confirmed admission refusal explicitly. The HTTP MCP caller retains unresolved
effect evidence when a conflict response carries no confirmed refusal. Real
filesystem and durable admission interleavings are covered by `test_delegation_restart_admission.py`
alongside the existing command and nested-parent withdrawal tests.

Initial and explicit follow-up inputs carry the same runtime delegation protocol
from `server/delegations.py`. It asks for core evidence and a self-contained final
reply when the original work completes, including necessary owned-descendant
results. A round can span multiple executions; the first model output is not a
deadline that permits ignoring those returns. Return admission proves handoff,
not the receiving model's semantic understanding.

The protocol describes the conditional [reply selection](#reply-delivery-the-original-request-completion):
valid final-answer references select only that answer; records without a reference
retain their associated-fragment policy. It promises neither all commentary nor
tool output. Tools and background work can contribute, but necessary results must
arrive and be included before the round completes. Independent late results do
not resend an old reply; work that cannot be returned within the round must be
reported as a limitation with a concrete follow-up request. Editing a saved
persona or a documentation snapshot does not change this runtime protocol text.

<a id="52-sub-session-lifecycle"></a>
### Sub-session lifecycle

A delegation child session keeps the ordinary session retention policy:

- **A terminal round leaves the conversation open.** Success, failure,
  cancellation and reply delivery do not archive the child. Restart restores
  the conversation and classifies its old round without replaying its reply
  or running the child. Humans can open it from the delegation card and submit
  a new ordinary request; that request does not resend the old caller's reply.
  An explicit parent follow-up creates a new round/work in the same conversation.
  Explicit Archive and the schedule-only idle policy still retire resources
  through SessionOwner. Setup failures before admission retain their cleanup
  policy. Already archived history stays read-only until explicitly continued;
  startup does not mass-unarchive it. Sidebar delegation filters still apply.
- **Every owned child reply must finish its exact parent input.** A child's
  terminal, a registry with no running children or an arbitrary successful parent
  request does not prove a queued return was processed. The parent round keeps
  only outstanding child `work_id` references and its successful candidate
  request. Fast follow-up replaces the child's current round without erasing an
  older responsibility. Original submissions bind each stable terminal delivery
  to an input, actual execution carrier and committed terminal; steered/native
  inputs also require their original delivery/acceptance proof. One execution
  may process several returns; one success cannot consume unrelated queued input.

  Initial child creation and follow-up register responsibility before child
  admission, under the parent round's save lock. The original CAS transaction
  writes child round and parent responsibility together. Final sealing uses that
  same ordering point and rechecks consumption inside its commit transaction.
  New related input invalidates final eligibility through the latest carrier
  check. New responsibility blocks sealing without deleting the successful
  candidate: concurrent setups may all be refused before admission. Withdrawing
  the last such responsibility rechecks that candidate and can seal directly.
  Initial setup that proved nonacceptance and owns no execution resources first
  records `cancelled` through the original round CAS. If that write misses and
  the narrow read proves the original relation was deleted, only the captured
  in-memory work is retired. Both paths withdraw the exact parent responsibility
  and recheck sealing after any required terminal-return observation. An unknown
  original terminal handoff retains that responsibility. With no return to admit,
  the withdrawal precedes archival, so an archive fault cannot block a parent
  whose work is settled. After a structured nonacceptance receipt, a confirmed
  archive rollback or a failed post-commit archive notification leaves the
  committed terminal eligible for its original return. For automatic archive
  and terminal delivery notifications, a required subscriber's own cancellation
  is a notification failure with the original cause. Cancellation of the task
  itself propagates. The original cleanup command retains the archive failure
  together with any ordinary failure during terminal observation. Authoritative
  storage failure still stops processing. Setup cleanup archives only the
  original Session instance. If follow-up setup reopened an archived
  conversation, rollback can retire that same instance with its history intact.
  A file check that outlives the Session finishes before admission and rejects
  the retired instance.

  Follow-up setup keeps its own admission phase. Typed SessionOwner refusals
  prove no input was accepted. Setup can restore the previous round if it
  wins rollback before cancellation commits. A plain exception or lost
  receipt remains unknown even if the session is later removed.
  If the original parent/child deletion is confirmed and this setup never
  submitted input (or received an explicit refusal) and owns no resources, it
  closes only its captured in-memory round/work without writing a nonexistent
  previous snapshot. It also withdraws that exact parent-work responsibility.
  A CAS miss checks the original parent and child in the
  [relation snapshot](current-storage-format.md#narrow-session-bindings).
  Only a successful read proving original deletion allows local settlement.
  A changed owner or relationship, a recording-closed marker and a failed read
  leave deletion unconfirmed. Accepted or unknown input keeps its original owner
  and drain responsibility.
  `tests/test_delegation_restart_deletion.py` covers parent/child deletion around
  CAS, before input, after acceptance and with a lost receipt, nested withdrawal
  and relationship replacement. Existing refusal/question-writer tests retain
  previous-round ownership when continuation is refused.

  When a child refuses a follow-up, setup joins any selected cancellation
  before attempting rollback. A committed cancellation keeps its reason,
  timestamp and work ID. The child conversation stays open. The original
  round settles its terminal return, joining a concurrent observer if needed.
  A confirmed disposition permits withdrawing that child work from the
  original parent's outstanding responsibilities and rechecking its
  successful candidate. An unknown handoff keeps the responsibility.
  Writer contention retries the outstanding step under the same identity.
  Explicit cancellation and parent deletion can resume a failed receipt
  write without submitting a second return.

  Once every owned reply and related input is processed, the last successful
  carrier can be the final candidate without an extra synthesis call. The seal
  rejects further delegated responsibility/input for that work. Parent failure
  or cancellation retains its original policy; a failed child may still be a
  complete return processed successfully by its parent. Normal sealing does not
  cancel independent BG tasks or resend an old upstream reply. Ordinary human
  backlog is not an owned-return obligation, and consumption makes no claim about
  the model's semantic use of the reply.

Otherwise: same harness, same MCP set, same credentials, same memory
dir as the target Agent's other sessions. Memory writes from concurrent
delegations to the same agent share the agent's memory dir — see
[concurrency and rationale](#concurrency-rationale-and-verification).
The split is reflected in `SessionManager`:
`_AUTO_ARCHIVE_ORIGINS` is only `("schedule",)`, while
`_AUTO_ARCHIVE_ELIGIBLE` includes `"delegation"` for explicit cleanup before
admission (declared in [session base](../../server/sessions/base.py)).

A persisted running round alone must not be read as proof of child execution.
It can precede input admission, whose confirmed refusal and unknown outcome
follow the [invocation rules](#invocation-and-identity).

<a id="53-reply-delivery-the-original-request-completion"></a>
### Reply delivery: the original request completion

Each delegation round is a `DelegationRunState` with a stable `work_id`,
parent/target identities and a confirmed round state. A follow-up creates a
new round record in the same conversation; an old cancellation or completion
continues to refer to its captured original record.

`_watch_completion()` observes the exact `SubmissionReceipt` for initial,
follow-up, question and terminal-relay inputs. `_complete_request()` consumes
its one completion through the existing round CAS/coordination path. Nested
classification happens before any awaited reply-text SELECT, so a slow
initial read cannot let a later relay redefine the initial turn as a reply.
The callback-to-command handoff is owned by `confirm_recording()` without
making it wait for unrelated requests still running.

A confirmed success selects text from the exact committed request and its
final attempt, then submits `[agent-reply:<name> delegation=<id>]` to the
parent. No second `captured_text` copy is maintained. Failure, cancellation
or interrupted classification produces the corresponding `[agent-error:…]`.
Stable `agent-terminal:{work_id}` admission identity, persisted
`_terminal_disposition` and the in-flight guard prevent duplicate delivery.

Terminal and question returns use the session's complete
[`admit_return` operation](input-reliability.md#公共返回接管). The source keeps
its original work/delivery identity, reentry guard, round CAS or child notice
writer, retry policy and completion observation. Pure preparation reads the
exact request/final-attempt reply or revalidates the original round and pending
question; it neither restores the parent nor writes diagnostics or starts work.
An existing receipt bypasses material reads even after the child is deleted or
the parent Owner fails. Without a receipt, a deleted child produces the existing
`reply_unavailable` error while keeping the child's successful outcome; a retained
child missing its exact terminal remains an integrity error. A confirmed empty
reply retains the existing empty-text placeholder.

Request/carrier/terminal/attempt association and committed body selection belong
to the shared [session result reader](input-reliability.md#原请求结果读取).
Delegation alone owns legacy continuous concatenation/strip, its empty-answer
text and agent-error delivery meaning; it does not maintain another association
rule. A selected empty final retains the empty-text placeholder; an invalid final
reference follows `reply_unavailable` without borrowing commentary. Non-message
terminals are not replies.

Permanent integrity refusal records `stopped`. After a lost acknowledgment,
timeout or unavailable channel, the common operation checks the original receipt
once. If admission remains unconfirmed, the source records `unknown` on its
captured control before awaiting the diagnostic write, then ends this observation.
`terminal_delivery_error` stays independent of the child's business `error`.
Only existing settlement reentry can observe again through the same operation,
with preparation returning a skip; a later refusal cannot erase the original
uncertainty. There is no extra source-side lookup, polling task, return
resubmission or child rerun. Only proven pre-effect busy/capacity/quota refusals
without an unknown history retry, under the original identity and the
[shared refusal budget](input-reliability.md#公共返回接管). Cancelling the child
ends question forwarding while leaving its cancellation result eligible for
delivery. A still-open question remains answerable in the child session.

A conflicting initial or follow-up submission requires checking the original
request, session, work, submission key and digest. Resume observation of an
accepted input, compensate a confirmed refusal and keep responsibility for an
uncertain outcome. Release the live round only after delivery, child work and
required writes settle. Retained identities still support exact lookup and
cancellation.

An observed disposition remains in the original control object if recording
fails, so reentry can finish that recording without submitting again. Conflicts
and programming errors retain their original exceptions; cancellation propagates,
and authoritative storage uncertainty uses the existing fail-stop boundary.
Source business success, return admission and parent completion remain distinct.
REST/MCP list results, `delegation_delivery` events and the exact-round card
expose disposition/error separately; the card calls the business state
`completed`, without claiming that the parent has processed the reply. A late
list snapshot cannot overwrite a delivery event received after its fetch began.
Restart retains diagnostics but never replays old replies; old empty dispositions
still recover as `not_replayed`. A follow-up owns a new work identity and fresh
question delivery controls.
The committed completed-round snapshot is its durable seal. Unsealed running
rounds recover as interrupted, even when a request succeeded before restart;
neither the latest transcript/request nor retired boolean markers can reconstruct
the missing ordering. The existing JSON retains only outstanding child-work
references and candidate identity, without copying result bodies, completions,
historical rounds or a second input queue.

The existing command registry retains explicit checks for those diagnostic
writes. Neither a domain-error type nor a finished coroutine proves that its
write is complete. An already occurring relay/settlement reentry registers its
new command before taking over the same original write; the old failed command
can then retire, while the new owner still blocks drain until the write is
confirmed. Round CAS and child question notices have separate recording
targets: losing the parent relationship closes only the round CAS writer.
Deleting the original child closes both writers through the verified deletion
path. A follow-up closes the preceding
writer only when its own command has not confirmed rollback; its staging CAS
alone is reversible. A confirmed refusal that restores the preceding round
preserves its unfinished diagnostic responsibility even if another command
temporarily stages a new round during cleanup. No new return ledger,
polling task or alternate writer is introduced. Full masked exception chains
remain in the existing logs even if a later receipt clears the UI observation.

Business outcome and notification delivery are independent. A failed child
notification prefix cannot erase its acknowledged success or leave its
delegation permanently running. A writer ending without an acknowledged
terminal yields unavailable; it does not fabricate a success/failure terminal
or replay the input. Public deletion between classification and reply reading
retains the original successful result. The same stable relay delivers an
explicit `reply_unavailable` error to the still-open caller, so a nested parent
can finish without invented reply text or child replay. Normal deletion does
not turn command/database drain into an invariant failure. The database's
session-deletion entry notifies the round owner synchronously after confirmed
commit. The original question tracks its parent receipt, selected disposition,
and child writes under a stable delivery identity. Reentry observes the original
receipt and retains an unknown disposition until the receipt provides new evidence.

Each parent observation registers a handoff before its first await. Permanent
parent deletion joins the round's original work, then seals new parent receipt
observations after materializing descendant attachments. The seal holds through
SQLite deletion and waits for observations already registered. Failure before
entering the write releases the seal acquired by that attempt. Once the write
starts, confirmed deletion closes the relationship, and healthy storage can
reopen observations by confirming that the original row survived. An unconfirmed
write retains the seal pending authoritative evidence.

The surviving child owns notice storage and receipt binding after parent handoff.
A valid human-answerable question first raised during the seal or after confirmed
deletion retains one stopped-return notice and remains answerable. An already
selected unknown disposition or accepted receipt can still finish its original
child write. The question broadcast waits for child settlement, so an unattended
question remains pending while its receipt binding is in progress. Delegation
drain tracks the full command and its unsettled writes until they are recorded
or the original writing target retires.

The broadcast listener only forwards `question_request` for the captured
work and retires that question's relay observation on answer/close once its
required diagnostic recording is settled.
`assistant_text`, `result` and `error` do not write delegation completion.
Progress and history remain visible through the normal
session surfaces.

<a id="55-mcp__ask_agent__answer--closing-the-loop"></a>
### `mcp__ask_agent__answer` — closing the loop

The answer tool on the `ask_agent` server posts to
`POST /api/sessions/{parent_sid}/delegations/{child_sid}/answer` with
`question_id` and complete `answers`: an ordered list, or a mapping keyed by
question ID or zero-based index. Each entry contains `selected` labels (all
choices for a multi-select question) or `text` for a free-text answer. The
legacy `choice` argument remains supported for a single-question batch.

Server-side: `DelegationManager.answer_pending_question` drains the
oldest pending entry on the child by calling the same
`SessionManager.answer_question` path used by the UI. The model is the
parent agent; the websocket UI is unaware. Both producers (human
click, parent tool call) compete to drain the same queue; first one
wins. If both happen, the second one 409s. An incomplete batch is rejected
without closing the pending questions; other questions are never padded with
empty answers. Passing the batch identity prevents a delayed answer from
consuming a later question.

The original Question Owner owns the shared
[validation and resolution contract](input-reliability.md#问题结算).
This entry converts question IDs/positions and retains its historical text strip;
it does not clear malformed selection types before validation. Authentication
supplies account/agent provenance, and the actual delegation supplies the parent
relationship. Saved answer structure and the live event agree; a parent agent's
answer is not labelled as a human answer.

For human-policy work, if the parent's model decides it can't answer, it has three options
expressible in its normal language/tool loop:

- Call its **own** `ask` tool to ask its caller (recursing one hop
  up). When the answer comes back, call `mcp__ask_agent__answer` with
  it. This is the "I don't know — let me ask the user" path.
- Call `mcp__ask_agent__cancel(delegation_id, reason="…")`. The child gets
  an exception in its `ask` call and finalises via the error path.
- The user can open the child session and answer through the ordinary
  question UI; the same question identity and timeout rules apply.

Each original work/question owns a live relay control, with an in-flight guard
and independent stopped/unknown observation before any diagnostic await. A
duplicate event cannot submit during that await or after an unconfirmed return.
The original receipt takes priority; for human-policy work, only a definite pre-effect capacity refusal
permits another submission, with the question revalidated before it. Permanent
refusal or unknown is explained in the original child's existing delivery notice,
identified by work/question, so it does not depend on the refused parent
transcript. The human-policy question remains answerable while pending. A child
notice failure remains a failure with its original owner/exception; it neither
recreates the question nor reopens return submission. Ending a question discards
its live relay control only after required diagnostic recording has settled;
an unfinished original write keeps its owner reference. Restart does not resurrect callbacks or a question
queue. Closing a question after a lost ACK cannot undo any already admitted
parent input; delayed answers still name that original batch.
If the question closes during parent restoration or while queued, the admitted
input retains that batch identity. The original Owner expires it before starting
an answer model turn. Parent Stop remains paused through restoration and new
returns; human correction does not resume the backlog, and explicit Resume
continues the successful admission order.

<a id="unattended-questions"></a>
#### Unattended questions

The child inherits its original requesting work's policy, including across
follow-ups and BG returns. An unattended child can offer the original
question to its actual parent for an answer within existing facts and authority.
This is one opportunistic admission: busy/capacity or lifecycle-lock refusal
records the existing stopped-delivery notice and closes the question as
`needs_input`, without sleeping, restoring through a held lock or repeatedly
submitting. Ordinary human-policy return restoration retains its existing rules.

After actual parent admission, the child's Owner captures that exact receipt.
Its completion only wakes Owner; if no answer was accepted, Owner closes the
question with the missing decision. Owner does not wait for parent execution,
MCP cleanup or waiter release. Answers still require the trusted agent source
and real parent/delegation relationship; an unattended question cannot be
answered through a human form or expanded into an indefinite escalation chain.
The parent cannot invent a user choice or new permission. Independent authorized
effects remain valid; dependent steps stop, and user-supplied continuation is a
new input rather than an automatic replay. `test_unattended_parent_questions.py`
exercises actual admission, parent REST answer/no-answer and a held archive lock.

A stopped parent refuses a new unattended question return. If Stop follows
admission, its original Owner expires the unstarted solver input and completes
that exact receipt, including a retained unstarted claim. The child then closes
as `needs_input`. Ordinary queued work remains paused; Resume cannot replay the
expired solver. Stop during an already running solver uses the ordinary
interruption/receipt path. No cross-Owner join or second cleanup task is added.

<a id="56-mcp__ask_agent__cancel-and-mcp__ask_agent__list"></a>
### `mcp__ask_agent__cancel` and `mcp__ask_agent__list`

`mcp__ask_agent__cancel(delegation_id, reason?, work_id?)` →
`POST /api/sessions/{parent_sid}/delegations/{child_sid}/cancel`.
The owned cancel command captures the selected round and its original work
branch and synchronously closes every captured work and run lease before the
first await. Saving an ancestor therefore cannot leave a middle descendant
authorized to create more work. It then CAS-updates running rounds to cancelled
and retires their captured session and BG
resources before reporting cancellation. A completed answer stays completed
while its residual work retires; a later follow-up's independent work is not
cancelled. Cancelling the HTTP waiter does not withdraw this owned command.
Parent deletion and independent cancellation share one retirement command
per captured round. Each command retires that round's resources and joins
its nested cancellations before relaying to its caller.
Permanent deletion closes every existing child and descendant work ID before
waiting for the parent Owner. A round that commits during closure inherits its
parent's closed lease at registration. Deletion joins those startup commands
and captures their committed rounds before retiring execution. After a proven
initial refusal and archival, the round owns its original terminal receipt.
A cancellation retains its selected reason and timestamp. A lost acknowledgement
for either that cancellation or a terminal receipt can be confirmed against
the exact persisted snapshot for the same relationship.
Each round owns its notification handoff through its setup, result and
cancellation. Snapshots of one round use the same handoff, and a follow-up
owns its own. Parent deletion or closure of the original parent work releases
notification waits, including notifications destined for surviving conversations.
Ordinary root cancellation still observes required notifications to an open
original parent work. The publisher remains part of service drain.
An ordinary relationship/CAS refusal is reported after all captured resources
are cleaned; physical storage uncertainty retains the fail-stop boundary.
Stable work identity and terminal disposition protect one parent injection.

Setup already in flight rechecks its original caller after session creation and
round registration, retiring or rolling back unadmitted work when revoked.
Closed authority never short-circuits original resource lookup. If revocation
aborts an original Harness spawn before CloseWork reaches its SessionOwner,
that Owner uses its existing interruption and retirement path; an expected
cancelled child start does not cancel the Owner itself. Deterministic save/spawn
barriers in `tests/test_delegation_cancel_conflict.py` and the work/command
regressions retain real subprocess exit, CAS refusal and cancelled-waiter evidence.

The parent gets an injected
`[agent-error:vera delegation=… reason=cancelled]`. Descendant
terminal turns are delivered to their immediate parents before the
root cancellation is injected upward, so the one-hop invariant remains
true while the chain unwinds.

`mcp__ask_agent__list()` → `GET /api/sessions/{parent_sid}/delegations`,
returns all active rounds and the latest 25 terminal rounds for this parent,
newest first. Reconcile this window after acceptance of the initial round
and each follow-up, including recovered acceptance and a terminal arriving
first. Reading an older round individually does not extend the window.
The browser and MCP list apply no second limit. Use the same
parent and `GET …/delegations/{delegation_id}/rounds/{work_id}` to resolve
a missing round. An omitted row carries no terminal evidence. Cancellation
from the card targets that exact work.

The list limit only controls presentation. The manager keeps registered
rounds by work ID across follow-ups for the life of the process. Memory
grows with those rounds. Registering a round does not serialize or evict
older rounds to maintain the display window. An omitted round remains
queryable and cancellable under the original account, parent session
and applicable parent work. A mismatched identity
returns 404. Cancellation without a work ID captures the selected round
before waiting for permission checks.

Restart validates saved snapshots before registering them. Each child
stores its latest snapshot, so this cannot reconstruct every earlier round.
Restored work is closed. Only a saved running round becomes interrupted.
Terminal outcomes and recorded delivery dispositions survive without
replaying replies or resuming work. A missing disposition defaults to
`not_replayed`, which does not prove delivery. A retained receipt can outlive the
in-memory round. Show only its known facts when live details are unavailable.
Progress requires a matching child request and dispatch observation. Other
work in the same child session cannot supply the phase or answer.

## Concurrency, rationale and verification

Delegation uses ordinary sessions for transcript, native resume and target-agent
configuration, with a separately persisted round outcome and exact original-work
retirement. No automatic transcript copying or implicit per-agent serialization
is added. Concurrent sessions share that agent's Markdown memory and upstream
credential; file edits must coordinate, and upstream limits are not multiplied.

Question answers must name the original batch and supply complete answers. Child
questions travel one hop to the caller, which can answer or ask its own caller.
Legacy tool-approval records are history, not a second approval channel.

Source: [DelegationManager](../../server/delegations.py),
[routes](../../server/routers/delegations.py), [tool](../../server/mcp_servers/ask_agent.py).
Regression entry points: `tests/test_delegations.py` and the shared
[completion/retirement checks](../testing.md).
`tests/test_delegation_consumption.py` covers fast two/three-child replies,
reused-child follow-up, seal/admission races and concurrent setup withdrawal;
`test_delegation_state.py` covers one carrier processing multiple confirmed inputs.
`test_delegation_restart_deletion.py` retains accepted/unknown input
responsibility, typed-refusal rollback and previous question writers through
public entry points, controlled peers and real SQLite/files; only confirmed
resource-free unadmitted setup retires on deletion. These prove process-local
offline ownership, not provider auth, crash recovery or deployment; a `202`, UI
label or cancelled waiter is never a substitute for an effect/retirement receipt.
Native subagents have a separate [observation contract](native-subagents.md).
There is no per-agent delegation allowlist or automatic memory-write lock.
