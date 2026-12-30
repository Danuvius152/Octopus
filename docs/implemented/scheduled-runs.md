# 计划触发：执行身份与重叠控制

> **Status:** implemented — 计划 fire 的独立身份、重叠保护、触发标记与原执行入口。

<a id="1-two-modes-unchanged"></a>
## Execution modes

A fire runs the schedule's prompt in one of two places under the
[Agent lifecycle](agent-refactor.md#creation-names-and-lifecycle):

* **the origin session**, when the schedule came from a `/schedule` chat
  command and that conversation is still live — the result lands where the
  user already is; or
* **a throwaway session** under the agent, auto-archived on idle, when there
  is no origin (continuity across fires comes from agent memory).

Temporary-session completion waits on the original submission receipt and
execution retirement before attempting automatic archive. Empty final text and
helper partials do not replace the root outcome. Failed notification leaves the
committed outcome intact. Stop pauses dispatch and keeps the conversation visible
under the archive policy.

### Fire snapshots

The active snapshot contains the accepted fire, original request, destination
conversation and trigger time. The last completed snapshot contains its own
fire, trigger time, completion time, conversation and outcome. A new fire
leaves the previous completion visible while it waits in the queue or runs.

The Runner records completion after it can verify the original request's
committed result and driver retirement. The completed time comes from that
request's saved terminal. One SQLite write clears the matching
`(schedule_id, active_fire_id, active_request_id)` and publishes the pair. A
later request in the same conversation can continue independently. A healthy
writer refusal retries settlement under the same identity.

After settlement, the live Session releases the matching delivery receipt.
If its original driver is still pending, including during preparation, release
waits for that driver to finish and checks that the same receipt still owns
the delivery. A later request cannot stand in for that driver.

The v17 periodic writer could leave a trigger time and a conversation link
from different fires. Their legacy records display the saved time and an
unverified conversation link separately with the outcome unknown. Later
triggers use the ordinary admission path and replace the legacy history on a
proven completion. Earlier inputs remain available under their own identities.

### Reconciliation and conversation deletion

After a lost admission acknowledgment, the Runner looks up the original
delivery, waits for any Owner command that can still admit it, and checks the
delivery again. An empty read during that window leaves the original command
responsible for its admission. Admission writes the slot, input and any new
temporary target atomically. An offer that never committed leaves all three
absent. Storage failure stops admission and reconciliation through the shared
[service health boundary](current-storage-format.md#事务与失信边界).

At startup the Runner checks saved active fires even on paused definitions.
A reconstructed receipt can read a committed result. Driver retirement comes
from the original observation, the lifecycle operation that joined the current
writer, or the verified startup boundary covering the input's earlier
generation. The Runner revisits unresolved slots under the same identity.
Pending and running inputs keep the slot. A retired, settled `unknown` input
releases the slot and publishes an unconfirmed fire alongside the last proven
completion. A later proven completion replaces that display. The original
input retains its unknown result and has no automatic replay.

An original `withdrawn` input with proof that it was never sent publishes a
withdrawal, including when preparation recorded a terminal. The completion
snapshot keeps the original withdrawal reason and the `withdrawn_at` evidence
written with that input's withdrawal. It can release the schedule's slot as
soon as withdrawal and unsent input are proven. Preparation or process cleanup
still belongs to the original session. Hiding the input can change `updated_at`.
When there is no withdrawal timestamp, the completion time is unknown. Ordinary archive,
automatic archive and Agent archive hand off settlement before releasing the
original session's observations. Hard deletion settles every matching schedule
after closing the original session's writes. Each committed handoff registers
its own account-scoped refresh. The shared SQLite deletion checks for remaining
active references before cascading to the inputs and messages. A deletion with
an unresolved reference leaves the original records available for a later retry.

### Definition controls and shutdown

Account controls span the account's Agents. Natural-language parsing requires
an account and rechecks its bearer before model launch. A runtime tool can only
manage definitions for its own Agent through the signing session's routes.
Check the selected tool, original work and lease at dispatch, then compare
ownership and the captured definition in the write
transaction. Losing authority or racing an edit must leave the scheduler
and saved definition unchanged. Only the account can cancel a specific fire.

The Runner owns each create, update and deletion before its first database
wait. The owned task commits the definition with permission, expected-definition and
[new once admission](schedule-tool.md#the-recurrence-is-stated-not-parsed)
checks, then reconciles the trigger under the registration
lock. Reconciliation rereads the current definition, so an overtaken edit cannot
restore a later deletion or re-enable a disabled schedule. Deletion commits
before removing its trigger. Cancelling the HTTP/MCP waiter does not cancel this
responsibility or its list-change notification.

Global and session controls capture the original work and target before the
first asynchronous read. Update and delete compare the observed definition,
excluding execution history. All writes recheck work eligibility after cursor
cleanup immediately before queuing commit, including edits without time fields.
Closure or a conflicting definition returns 409 without changing the trigger.
Out-of-scope targets remain invisible.

Target validation observes one captured definition. Startup and archive/restore
ask the Runner to reconcile the schedule ID. A suppressed fire can request this
check while its original registration still owns the schedule. Under the
registration lock the Runner rereads the current definition before deciding
whether to register, leave suspended or remove the trigger. A completed restore
owns its trigger even if an earlier callback is still waiting on a target read.

Temporary Agent archive keeps the enabled definition for restoration. Permanent
target or knowledge invalidity, including an invalid stored recurrence or one-shot time,
disables only the definition actually checked and records its reason. The
expected-definition comparison includes Agent and origin session as well as text,
timing and permission. A conflicting edit or deletion restarts reconciliation
from the current row instead of disabling or recreating the old definition.

A registration failure is observed with the original schedule ID and cause;
the saved definition remains authoritative. There is no automatic business replay
or compensating create. The [tool contract](schedule-tool.md#the-list-moves-while-you-watch)
defines whole-second, storage and actual first-fire validation for intervals.
New timing definitions and re-enabling are checked in the writer transaction;
registration uses the same constructed interval trigger. Known invalid stored
recurrences are disabled with `invalid_recurrence` through expected-definition
CAS, while invalid one-shot times keep `invalid_run_at`. Conflicts reread the
replacement instead of disabling it. Unknown add-job or storage errors remain
registration failures, not timing refusals. The list-change notification is attempted only after successful
reconciliation, so that failure can leave browsers unaware of the saved change.

The retry delays for one-shot admission recovery, recurring admission recovery
and settlement all wake on the same shutdown signal. Waking ends the delay
without starting a fresh retry budget or changing the original fire identity.
Shutdown closes new control and fire admission and pauses launches, while already
owned controls may still register their committed definitions. It joins these
controls before destroying APScheduler, then joins the original captured callback
owners within the same absolute deadline. An unconfirmed control timeout preserves
the scheduler and task references for another join; it does not allow storage
teardown underneath them. Callback failure and retirement evidence remain separate.
An expected-definition conflict, closure of the original requesting work or an
expired new once candidate is a typed, rolled-back domain refusal. The caller
keeps the original 409 for conflict/closure or 422 for invalid timing; the finished
control is neither an unexpected control error nor a cleanup failure. Existing
overdue definitions retain their catch-up behavior. Unexpected write failures,
registration failures and unfinished controls still fail shutdown.

Archive keeps origin repointing inside its original lifecycle operation. Each
fire rereads the database origin, so repointing preserves the original trigger
and cadence, including an archive that reaches this step after Runner admission
closed.

Regressions in `test_agents_api.py`, `test_schedules.py`, `test_scheduler.py`,
`test_knowledge_schedules.py` and `test_session_manager.py` cover cancelled waiters
after actual writes, competing definitions, HTTP/MCP registration failures,
shutdown timeout/rejoin and archive followed by a real successor fire. The
restored-Agent regression releases the old archived-target observation only
after restore completes, then checks the current trigger and a real later fire.

### Captured fire definitions

A timer carries its Runner registration, including the schedule ID and original
trigger parameters. Each date arm has a distinct APScheduler job ID. Periodic
registrations share the job ID across edits to preserve the executor's instance
limit. A callback checks the current registration, enabled definition and
trigger parameters before capturing the target, prompt and knowledge contract.
The Owner checks the captured definition and destination in the admission
transaction. Its commit guard checks that the registration and destination
still admit the original fire. After admission, the original input keeps its
captured prompt and knowledge permissions through definition changes, pause
and deletion. Pause keeps the definition and suspends future triggers.
Deletion removes the definition and future triggers.

<a id="2-a-schedule-never-has-two-runs-outstanding"></a>
## Overlap checks and one-shot admission

Each schedule has one active slot across both destination modes and recurrence
types. A scheduled input can queue behind unrelated work. A skipped periodic
tick retains its ordinary cadence. The active slot, original input and any
new temporary conversation commit together before dispatch. The durable
delivery identifies duplicate admissions across conversation destinations.
The Owner that creates a temporary target observes its original execution
and owns automatic archive.

For a one-shot, admission compares the original `run_at` with aware UTC.
Stored timestamps without an offset use UTC. The input and temporary
conversation, when needed, commit with consumption of the definition.
A committed control write revokes the old registration before reconciliation.
Schedule reads omit the next run time while revocation awaits reconciliation.
When an existing periodic fire still holds the slot after an edit to once,
the date callback rearms with the same `run_at` and delivery. It can consume
the definition after the original slot clears.

The durable source is `schedule:{id}:{run_at}`, using the original stored string.
Its receipt can be observed even when the target or Agent configuration has
changed, including after restart. A reconstructed receipt reports the saved
result and whether the original writer's retirement was confirmed separately.
A consumed definition stays deleted and its temporary session's archive belongs
to the original Owner. A new submission validates the selected Agent before
admission. An overdue unadmitted date is registered on startup.

A healthy transient failure, invalid Agent configuration or an early wake after
clock rollback leaves the definition enabled. After an unconfirmed response the
Runner observes the original receipt and joins any still-pending submission for
that source. Under its registration lock it verifies that the original
registration still owns the enabled date, the source is unconsumed, no successor
job is armed and scheduling remains open. It then registers the later of the
original time and a cooldown of 5, 10, 20, 40, 80, 160, then 300 seconds
for each subsequent retry. Restart or explicit registration rebuilds the
original date without carrying the delay. The next callback prepares from the
current definition. A confirmed missing definition ends the callback. Loss of
storage trust stops recovery through the service health boundary.
Admission checks the effective target configuration and credential binding
again before commit. Codex login file reads stay outside the transaction.
An OAuth credential entering its refresh window without refresh material
blocks the entire admission, including a new target, date consumption or
periodic slot. After commit, dispatch owns refresh and settlement follows the
original input. See [input reliability](input-reliability.md).

One-shot dates allow late admission. Periodic and maintenance jobs coalesce
missed times to the latest tick and allow one second of lateness. A missed
tick beyond that window is skipped. Reconciliation runs every five seconds.
A failed settlement can resume on that path without repeating the fire.
Overlapping daily metrics cleanup skips the busy run.

<a id="3-a-scheduled-turn-says-it-is-one"></a>
## A scheduled turn says it is one

Each scheduled input has a source marker:

```
[scheduled:<name> — <recurrence>]
This turn was started by a schedule, not by the user. Do the work and report
the result; nobody is waiting to answer questions.

<the schedule's prompt>
```

Every new fire captures `interaction_policy="unattended"` in its original work
context, even if a human authored the definition. A later human input in the same
session captures human policy; the session's origin does not classify all future
work. BG and delegation descendants/returns keep the fire's original
policy.

If a necessary decision has no authorized default, the original question closes
as `needs_input` immediately rather than leaving an unanswered human form.
The run reports completed independent work and the exact missing decision, and
stops dependent steps. A child may first seek a bounded answer from its actual
parent under the [delegation contract](agent-collaboration.md#unattended-questions).
The schedule's original admission and outcome rules do not change: no extra
fire, automatic replay or second consumption of a one-shot is created. A user
can supply a new explicit input, and recurring schedules retain their next
ordinary trigger. A model's successful final response is not proof of the
requested external effect.

<a id="4-last-run-opens-the-run"></a>
## Run snapshots and conversation links

The Schedules page shows active, completed and unconfirmed runs separately.
Each snapshot opens its own conversation when the API confirms it is available.
Temporary conversations remain readable after automatic archive. Scoped
list-change notifications refresh open pages after admission, settlement or
deletion of a linked conversation. A deleted conversation remains identified
in its snapshot with the link marked unavailable.

The owning account can cancel the displayed active fire from this page. The
public endpoint `POST /api/schedules/{schedule_id}/active-fire/cancel` takes
`fire_id` and `request_id` from that snapshot and requires an active account
credential. Runtime MCP credentials retain their existing schedule access.
The original SessionOwner rechecks the slot before withdrawing queued input or
stopping the matching current execution. A queued withdrawal leaves the
conversation's current work running and displays **Cancelled before starting**.
This also applies when preparation started and the original input is proven
unsent. Archiving or deleting the session preserves that lifecycle reason. A
fire that reached the native writer uses its original outcome and driver
retirement evidence. An outdated click returns HTTP 409 and the page reloads
the schedule list. Cancelling a fire preserves future triggers.

<a id="5-what-this-defers"></a>
## Current limits

* **Per-fire history.** The management page retains one active fire, the last
  proven completion and any later unconfirmed fire.
* **Unconfirmed retirement.** An active fire with a missing retirement proof
  continues to block later fires, including after a standalone restart that
  cannot verify its old generation.
* **Catch-up for recurring fires.** Recurring schedules wait for the next
  tick instead of replaying every tick missed during downtime. A backlog
  policy for recurring work remains a separate product choice; unaccepted
  one-time schedules retain their original fire as described above.
* **Skipped-fire visibility.** Skips are logged and have no dedicated UI signal.
