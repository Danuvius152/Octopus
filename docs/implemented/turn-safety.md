# 回合安全：超时与进程退休

> **Status:** implemented — 有界 idle 恢复、可选逻辑回合总期限及确认的进程组退休。

<a id="2-process-group-reaping-both-turns-and-run_oneshot"></a>
## Process-group reaping (both turns and `run_oneshot`)

- **Own process group:** use `start_new_session=True` in `prepare_spawn`
  ([run engine](../../server/harness/run.py)) — the single spawn seam shared by
  the streaming engine and `Harness.run_oneshot`. The child
  becomes a session/group leader, so its descendants share its pgid.
- **Reap the captured group:** the spawned PID is its group ID even after
  the leader exits. `HarnessRun.stop()` closes stdin first, then signals and
  waits for the whole group, escalating TERM to KILL when necessary. The
  application backend supervisor uses the same group-exit evidence. A direct
  child exit or pipe EOF cannot release ownership while redirected children
  can still write. After KILL, Linux procfs distinguishes inert orphan zombies
  from live members, including a zombie leader with live threads. Unconfirmed
  exit retains ownership and fails retirement. One-shot calls also confirm
  group retirement after success, failure, timeout and cancellation.

<a id="3-per-turn-watchdog-idle--overall"></a>
## Per-turn watchdog (idle + overall)

The SessionOwner captures the logical turn's start and overall deadline when a
request leaves the queue and starts processing. The same deadline wakes the
Owner during preparation, backend startup, active attempts and retry backoff.
The Owner checks it before starting the backend. The Harness checks it again
after authorization at the point of spawning or submitting input. A preparation
timeout records one outcome while the original preparation is still tracked.
Execution retires after the preparation exits and any returned backend retires.
The preparation task reads the request's saved history and fork replay input.
A replacement backend reads the committed resume ID after the preceding writer
retires.
The Owner can apply the turn deadline while waiting to acquire the configuration
lock. Native history refresh runs in tracked tasks, with the Owner applying
results that still match the original execution and its committed history.
For an overall timeout before input submission, confirmed backend retirement
allows the Owner to persist the outcome while a history read is still pending.
When a timed-out chat input has yet to be recorded in the transcript, the
original input can be restored manually using its saved text and attachment
references.

For native Codex, a valid `willRetry:true` notification from this connection and
attempt counts as activity only for its bound active root or associated running
child. Repeated reconnect wording can be a new notification; persistence, WS or
history replay cannot refresh the clock. Nonretry/ended-child diagnostics,
passive usage and post-closure observations do not renew activity. One retry
notice does not disable the watchdog, and no activity resets the overall start.

- Idle expiry compares the last validated activity with
  attempt's captured idle limit. Activity uses a validated source time when
  available and the local monotonic receive time for live protocol progress.
  Times older than the current idle baseline, future times and first progress
  at or after hard expiry cannot renew the window. ACP accepts current root
  and associated child progress independently of whether details are shown.
  Repeated metadata, empty output, history playback and retirement facts leave
  the baseline intact. Codex can report new reasoning with an empty body.
- Closing admission freezes the native attempt's idle baseline and question
  suspension before the Owner cleans up questions. The captured closing time
  determines whether it ended within the limit. ACP keeps the root scope open
  while foreground child work remains. Collecting and saving the original
  output remain subject to the existing retirement limits.
- For Claude stream-JSON, the validated root end establishes the native
  arrival time. A pending stdin write or history installation still has to
  finish by the overall deadline, when enabled, and within two seconds of
  the native end. The original I/O tasks capture their completion times so a
  delayed Owner applies the same deadlines. A timeout cancels the original
  inline task and joins it before execution retirement. When the root ends
  during inline preparation, the Owner returns the retained input's claim to
  pending in storage so it can be withdrawn or started as a separate request.
  The Owner can save collected output and confirm execution retirement while
  its notification is waiting for delivery.
- After an idle stop, recover automatically up to `turn_idle_max_retries`
  times only when the [recovery evidence](harness-transient-retry.md#recovery-evidence-in-the-original-owner)
  permits preparation or native continuation. Missing output never authorizes
  replay. Continuation tells the model to inspect existing effects and retain
  existing jobs/delegations; it does not guarantee exactly-once effects.
- Persist and broadcast `code:"turn_timeout_retry"` for each recovery. Failed
  attempt results are held for classification and retained as nonterminal
  recovery observations. Delegations, app conversations and application builds
  keep waiting through these events; only the unique final outcome ends them.
- Exhausted/unsafe idle recovery or the overall cap surfaces a durable
  `code:"turn_timeout"` error when the watchdog determines the outcome.
  [Attempt settlement](harness-transient-retry.md#recovery-evidence-in-the-original-owner)
  checks protocol ownership, attributed rejection and recording constraints
  before using the idle budget. A coincident idle deadline cannot turn a
  provider refusal into a continuation.

Idle limit precedence is an explicit backend setting
(`OCTOPUS_TURN_IDLE_TIMEOUT_BY_BACKEND`, a JSON object such as
`{"antigravity-cli":1200}`), an explicit global
`OCTOPUS_TURN_IDLE_TIMEOUT_SECONDS`, the runtime profile, then the code default
of 300 seconds. An omitted global setting inherits the profile. An explicit
300 overrides the profile. The Antigravity profile uses a 1,800-second hard
limit and a 300-second soft threshold. A hard limit of 0 disables both
idle checks. The warning applies only when its threshold is positive and
strictly below the effective hard limit.

Startup logs and `GET /api/backends` expose the effective limits, the winning
source (`backend`, `global`, `profile` or `default`) and the independent overall
limit. A lower global value triggers a startup warning and sets
`idle_policy[backend].global_below_profile` only when the global setting wins. The settings view reads the catalog’s
nullable profile limits and thresholds. At zero it shows both checks disabled
and preserves the policy source and comparison values. The running view uses
the attempt’s captured policy, last activity, coverage and unconfirmed call
count. Root-only coverage cannot establish how many children are active.
Missing historical fields stay unknown. Card changes do not renew the clock.
Check a new attempt's captured policy after changing the deployment settings.
An existing attempt keeps its original limits and source.
The Owner checks the original close time before
holding a reusable process. A late terminal that crossed the idle deadline
requires retirement before any retry or subsequent input.

Antigravity shows the soft warning once per quiet interval in the running
status, with elapsed quiet time, the effective limit, policy source and a
bounded label for known in-flight work. Valid progress, human
blocking or closure clears the warning at admission. Warning changes revise
the last committed dispatch snapshot and go through the session publisher
during an Owner storage wait. Reconnecting clients read the same projection.
The publisher retains the latest clearance alongside the latest observation.
The clearance reaches the browser before a newer warning, including when a
reconnect read the prior warning over HTTP. After authorization the socket
writer replaces a buffered warning's snapshot with the original publisher's
committed clearance when that warning has already expired. The frame retains
that source across archive and restore, and carries its original input or
transition identity.
Each queued withdrawal revises the snapshot after that input's settlement.
Owner failure publishes a paused snapshot at admission closure.
Antigravity Monitor records the
captured limits, activity and observation evidence with the attempt's selected
end reason, including attempts without a native result or confirmed retirement.
The operator report `octopus monitor antigravity_attempts` distinguishes
protocol issues, capacity limits on activity evidence, and Owner failure.
It records whether resource retirement was proven, failed, or unconfirmed at
the cleanup deadline. The native stop reason is recorded
alongside the Owner's selected end reason when available. If the input group
has no selected native stop reason, the report can still use the matched
opening RPC's stop reason. If retirement forces
the service to exit, the existing nonblocking systemd journal diagnostic
carries the attempt identity and both reasons with the retirement status.
The Owner and Manager failure handoff classify deadlines from the original
admission seal. When both limits have expired by that seal, the overall cap
determines the recorded reason. Time spent retiring the process affects the
budget for a retry.
Revoking progress leaves the first close notification attached until the
backend seals. A Stop that seals first preserves any watchdog decision already
selected. An earlier backend seal still supplies the deadline evidence when
Stop follows it.
The stdout reader records the seal when it revokes the original connection,
before it drains the final observations and joins process retirement.
The seal ends the live watchdog window and supplies the deadline evidence
when the Owner settles the attempt. Native terminal collection still uses
its existing I/O budget.
When the disconnected reader finishes its prefix with input still pending,
the Owner retires the process and cancels the original I/O. Settlement
retains the deadline evidence from the disconnect and joins that I/O
before releasing or reusing the execution slot.
An overlong field is reported as `oversized` within the same record.
Operators can query this record with `journalctl -o json SYSLOG_IDENTIFIER=octopus`
and read `OCTOPUS_AGY_ATTEMPT`. This record depends on the journal receiver.
Provider result events continue to supply the turn-latency aggregates. Schedules use the
original completion and saved result with its timeout reason.

The overall limit is `turn_max_seconds` (`OCTOPUS_TURN_MAX_SECONDS`). It defaults
to 0, which disables it. An enabled cap includes retry, steering and human
waiting, and takes precedence when both limits expire. Settings changes apply
at the next capture boundary.
`turn_idle_max_retries` defaults to 2. Set it to 0 to disable automatic idle recovery.
The environment override is `OCTOPUS_TURN_IDLE_MAX_RETRIES`.

Human native blocking questions have no question-expiry deadline. The original
QuestionOwner pauses idle from the first admitted human blocking question
through the last. Closing the last wait gives the current attempt a fresh idle
window. Stop, native
resolved/terminal, attempt retirement and real failure can still end the wait.
The UI and history explain this distinction using the captured policy/mode.
MCP questions retain their default 1800-second question limit and 0-disabled
setting; legacy unknown-policy and nonblocking native questions keep compatible
expiry. Unattended work instead records `needs_input` without a long human wait.
The [original-work policy](input-reliability.md#原工作交互策略与等待) owns
classification and inheritance; browser presence is not an input to it.

<a id="4-interaction-with-existing-paths"></a>
## Interaction with existing paths

- Auth-expiry / transient-retry classification and premature-exit recovery
  retain their own budgets. Captured conversation evidence survives attempts;
  a later silent failure cannot restore the original prompt over earlier work.
- A manual interrupt cancels the logical turn, including recovery. It does not
  trigger another automatic attempt and still reaps the process group.
- A retry cannot start until the original writer is proven retired. Stop or
  authorization revocation during backoff/retirement prevents another execution;
  independent background work keeps its own owner and queue rules.
<a id="5-testing"></a>
## Testing

- Reaping: a fake/scripted child that spawns a grandchild; assert the group is
  signalled (monkeypatch `os.killpg` to record, or spawn a real `sh -c 'sleep'`
  tree and assert it dies). `prepare_spawn` sets `start_new_session=True`.
- Watchdog: idle recovery with and without output on both backends, recovery
  budget exhaustion, unsafe resume rejection, a whole-turn cap across retries,
  manual interrupt during recovery, and the original disabled-retry behavior.
- Delivery: a child that recovers emits one final delegation reply, and app
  callers/builds stay running through nonterminal errors and failed results.
- Applicable affected checks and commit/release gates follow
  [testing.md](../testing.md); this document does not maintain another suite policy.

<a id="6-what-this-defers"></a>
## Watchdog scope and ownership

Owner coordinates the activity clock, timer wakeup, question suspension, observed
budget fields and execution retirement. Display updates and progress polling do
not renew the watchdog without original valid activity. BG has its own task limit.
Turn limits are independent of tool and MCP deadlines.
Question waiting follows [the input contract](input-reliability.md#原工作交互策略与等待).
