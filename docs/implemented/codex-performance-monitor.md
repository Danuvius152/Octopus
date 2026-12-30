# Usage 个人用量与 Monitor 实例健康

> **Status:** implemented — 个人用量与标价折算、响应级有效 TPS、订阅额度、实例健康和原生诊断。

<a id="1-decision"></a>
## Passive observation

**Usage** shows the signed-in account's measured consumption and current
subscription windows. Administrators see their own history here too.
**Monitor** shows instance health to administrators. Dedicated operator
reports retain the detailed Codex diagnostics. The composer's
[context sample](model-reasoning.md#上下文样本与配置绑定) describes the current
root context independently of all three views.

During preparation, each attempt binds measurements to its account, Agent,
backend, session, original request and attempt ID. HarnessRun routes sanitized
measurements with that binding, including late output from a reused process. A native child belongs
to its accepted execution. A delegated session accounts for its own work.
Handling the return can incur new usage in the parent. Failed or interrupted
work retains confirmed consumption. Retries can add new measurements, while
replay, receipt reads, history copies and session deletion leave existing
measurements intact. Metering cannot accept an input, extend an activity
clock or decide a request result.

<a id="2-formula"></a>
## Formula

```text
response effective TPS = output tokens / client response window seconds
window weighted TPS   = Σ timed response output tokens / Σ matching response seconds
```

Provider output includes reasoning, answer and tool-call tokens. Count reasoning
once and exclude input tokens, including cached input. Response windows include
input processing, queue and network delay, and the wait for the first token.
They exclude tool execution, background work and human pauses. Each concurrent
response contributes its own duration to the denominator. Only Codex currently
provides the response-level evidence needed for this calculation.

<a id="4-collection-boundary"></a>
## Collection boundary

### Codex

Ordinary App Server attempts use the verified rollout observer in metadata-only
mode for response accounting. It checks native thread identity, file header,
secure opening, inode continuity and freshness. Bounded incremental reads start
at the existing file's EOF. A new thread's file may appear later. Disappearance
after verification invalidates the source. HTTP requests never scan private
logs or backfill historical sessions. The parser extracts timestamps, record
types, model settings, usage and response identity. It skips prompts, reasoning
text, arguments and tool outputs.

Only `token_usage_record` with a response identity supplies ordinary native response usage. Accounting uses the verified rollout records even when `rawResponse/completed` events are available, so cold resume does not depend on those events. `thread/tokenUsage/updated` separately retains selected counters from the provider's cumulative `total`, including history replay. It excludes `last` and the model context window. Snapshots are never summed into response usage or used to infer model-request counts. The [text worker](codex-backend.md#single-call-text-contract) runs outside ordinary App Server turns.

The latest input or tool-result boundary starts a response window. The last generated reasoning, answer or tool-call item ends it. A late usage timestamp never extends a response across tool execution. Response IDs are deduplicated. Usage preceding generated items is retained until a boundary can close it. Invalid or zero-length windows and oversized records leave timing unavailable.
A malformed timestamp clears the pending clock boundary while preserving
valid usage. A subsequent valid input can start a new timing window. Known usage with missing timing differs from an unavailable usage source.

Scope includes the accepted root and actual accepted `(child thread, turn)` work rounds, including later followups on the same child. A known parent/thread alone cannot accept a foreign-root child turn. Up to 128 original native thread observers share the attempt's finite lifetime. Child model/settings remain unknown without native evidence; root settings are not copied onto them. Failed/cancelled attempts and the root's finite shutdown tail retain completed response observations already received; no partial-turn token count is divided by full attempt time.

Rollout persistence can precede typed root/child acceptance. The Driver temporarily retains sanitized, unassociated measurements within 256 records and 1 MiB serialized metadata. Original root/turn association releases them once; metering never creates work or acceptance. Known unexpected roots are diagnostic, and observations still unknown when finite collection closes become `unbound`. Both scopes are excluded from normal usage, TPS and turn-TTFT aggregates. Capacity loss increments the existing coverage counter without affecting business output, input authority or activity.

Coverage means timed samples / observed response usage records, not every provider request on the host. Source availability, collection completeness and capacity loss are also reported, so missing observations are not presented as zero consumption. Observation drain and close share a one-second deadline; a late file worker closes its descriptor but cannot publish after invalidation. Optional read/close/finish failures cannot change the confirmed process-retirement result.

### Claude Code

For a result bound to an original input, the driver checks the native session,
process generation, result UUID and result sequence. Use verified
`model_usage_since_last_result` items once per result. Process-cumulative
`modelUsage` and stream previews contribute no additional tokens. Only an item
whose counts match the entire main loop can take
the root's tier or cache creation split by lifetime. If increments
cannot be established, retain the ordinary bound root result as **Main loop
only**. A background notification requires a uniquely linked native task and
an attributable increment. Local commands and zero-turn results are excluded.

Total input includes uncached input, cache reads and cache creation. A result
may supply whole-turn and first-output clocks separately. They cannot time an
individual model response.

### Antigravity CLI

The ACP peer must report exactly `1.6.4` in `initialize.result.agentInfo.version`.
Only that version has verified per-prompt increments across consecutive
inputs. Other peers may report a context snapshot. A missing or different
version records `unverified_version` even when the total looks valid. A row
with only that issue and no measurements reports `unsupported`.

For a verified peer, only the matching root `session/prompt` RPC result on
the originating connection can supply usage. The driver waits within the
normal closing interval to exclude conflicting replies, compaction and
multi-input groups.
Identical replay counts once. A resumed session can emit the previous
`usage_update` before a new prompt. Such notifications, context size and child
sessions supply no prompt increments. If this prompt's `usage.totalTokens`
is valid and consistent with an incomplete breakdown, retain only the total.
Add ordinary input and separate cache reads and writes only when
disjoint. Thinking tokens already included in output contribute once. This
unit has no response clock.

<a id="5-persistence-and-queries"></a>
## Persistence and queries

The [metrics store](current-storage-format.md#instance-metrics) commits
idempotent observations asynchronously. Raw frames, credentials, prompts and
tool content stay out of this store. The internal `model_measurement` path
bypasses transcripts, WebSocket messages and business output queues. Optional
measurement failures can reduce coverage without changing a request.

### Personal usage

`GET /api/usage/summary` takes an IANA time zone (`tz`), window, grouping and
optional backend filter. Account identity comes from the bearer token. The
routes reject extra or repeated query parameters and return `no-store`.
Today, the default seven days and 30 days use local calendar boundaries
including the current day. The rolling 24 hours use elapsed time. Intervals
include the start and exclude the end. The effective start reflects enablement
and retention. Hourly buckets for today and 24 hours preserve offset changes.
Longer windows use local days.

The overview includes all three backends. The filter affects trend and
breakdown. Models group within backend. Stable Agent identities stay separate
even with identical names. A complete current account lookup distinguishes
deleted from unknown Agents. Turn-only clocks have no response model. Trend
buckets sum tokens and priced amounts. Mixed-backend rows keep separate speeds.
The latest valid response uses completion time and stable source order for ties.
Cache read share divides summed read tokens by summed total input over the same
paired records. A missing or zero denominator leaves the ratio unknown.
Conflicting cache counts exclude the affected read, write, lifetime and
both share components. Keep total usage and the originally recorded price.
A historical conflict marker alone cannot reconstruct missing counts.

Price each eligible observation once using the recorded model, actual tier,
context band and applicable cache creation lifetimes. A requested Codex tier
cannot establish a response tier. Where a standard rate applies without tier
evidence, flag that portion as an estimate. The versioned catalog in
`server/usage/pricing.py` records source and version at collection. Missing
rates, conflicting counts and unresolved price bands or write splits leave the
affected observations unpriced. Sum integer nanodollars before formatting.
The API returns decimal strings. The UI rounds to at most six fractional
digits and distinguishes estimates, incomplete coverage and unknown amounts.
Public API equivalents exclude external tools and do not measure subscription
charges or actual bills.

Catalog `2026-12-28.1` matches `gpt-6.3-astra` exactly. The higher band
starts above 272,000 input tokens, including cache reads. Use the returned
`default` tier for standard prices and `priority` or `fast` for a single Fast
rate. An explicit unsupported tier stays unpriced. Zero cache writes and a
missing count differ. Positive writes without the required lifetime split
stay unpriced. The [local tariff table](../../server/usage/pricing.py) owns
the rates and their sources. Queries sum stored amounts across catalog
versions without repricing. A missing model ID, a local catalog miss and an
unsupported tier have separate explanations.

Trend labels use `partial hour` or `partial day` for a shortened time span.
Selected points and accessible names report token-total coverage separately
for each observation unit. A bucket with one known total of 100 across two
responses shows 100 and `1/2 responses`. Missing totals remain unknown and
measured zeros remain zero. USD coverage uses priced observations. Standard
price estimates for missing tier evidence are already included in the sum.
The collapsed row identifies the estimate and the expanded row gives its amount.

### Operator diagnostics

For reports with a free-form window, an invalid, nonpositive or overflowing
duration falls back to 24 hours. HTTP and CLI report the effective window.
Fixed health choices and the configured retention bound remain independent.

`GET /api/monitor/codex` groups only by recorded model. It exposes weighted TPS, latest valid completed response TPS/time, observed and timed sample counts, timing coverage, output/reasoning usage and average **turn** TTFT. Unknown values remain null. The same window governs both weighted and latest values. The reports support 1h, 24h, 7d and 30d windows.

`GET /api/monitor/codex_turns` exposes the latest 20 logical requests within the selected window, grouped by session/request/model, with matching weighted TPS, usage and recorded effort/tier. Retries sharing a request are combined without summing concurrent rates. `/overview` includes both reports. CLI supports `octopus monitor codex --since 24h` and `codex_turns`. All routes retain operator-only access and the configured retention bound.

`codex_runs`, `codex_native_usage`, `codex_steers` and `codex_retirement` remain available through their dedicated API/CLI reports. Default `/overview` neither computes nor returns those four reports; `codex_anomalies` remains in overview. Product attempts, accepted root/child turns, model responses and provider cumulative counters are distinct counts. Run facts retain preparation start/resume, spawn, start ACK, first output, root activity and retirement durations. Steer ACK proves acceptance, not processing. HarnessRun records only entered retirement phases with their original grace and actual elapsed time; cleanup is never labelled generation or parent continuation. Owner supplies its existing overall/idle elapsed values, limits and suspension state read-only. Monitor creates no clock, extends no budget and grants no idle exemption for polling, ACKs, detail reads, duplicate events or native wait.

Resource sampling recognizes descendant Codex app-server/exec, Claude print
and AGY ACP or worker processes, including configured binaries and supported
interpreter/script entry points. It checks command positions and resolved entry
paths; a matching name or path in an unrelated argument is insufficient.
Sampling does not acquire process-lifecycle responsibility.
A wait timeout leaves the original collection in flight. The next sampling
cycle consumes its result or exception once before starting another collection.
A collector timeout itself counts as a failure. Shutdown stops new sampling,
observes late exceptions and suppresses publication after stop.

An engine PSS observation is unavailable if any included process is unreadable.
`available=false` in sample labels encodes that observation with a placeholder
value required by storage; the placeholder is not a measured zero. Resource
queries project it to NULL before AVG/MAX and valid `n`; `missing` counts only
explicit unavailable observations, not dropped or uncollected samples. Latest
means the latest observation inside the requested window, including unavailable.
All-unavailable metrics still return `n=0`, positive missing and null readings;
legacy samples without labels remain valid. A confirmed absence of engines is
valid zero. Latency percentiles use nearest rank, `ceil(n*p)-1` bounded to the
sample range, with null for no valid samples.

<a id="6-ui"></a>
## UI

### Usage and subscription quotas

Usage opens with a seven-day overview. Changing the window, time zone,
backend or grouping reads history again. **Refresh usage** updates history.
Only observed values contribute. Expand a row to inspect token components,
coverage by unit, latest whole-turn and first-output timing, pricing gaps
and the portion estimated at standard rates. A dash means no valid reading.

Each report uses a fresh account and window snapshot. Query projections omit
unused collection fields. Health percentiles share one ordered partition
with its full count. No report result survives into a later poll.

Subscription cards use a separate process-local snapshot. A host pool can
include consumption by other accounts and clients. Explicit Codex subscriptions
are private to their current owner. API keys have no subscription reading.
Claude Code supplies no quota source. Provider pool names can mention other
models without granting access to another login.

- `GET /api/usage/quotas` rechecks access and login continuity, reads local
  state without touching token activity and never starts a CLI. A visible page
  polls every five seconds with a five-second read deadline. A failed read,
  hidden page or changed identity clears the cards. Returning starts a fresh GET.
- On opening Usage, the initial GET triggers `POST /api/usage/quotas/refresh`
  in mode `open` if any source has `can_refresh && needs_refresh`. A transient
  probe failure can leave the same login's reading marked `stale` with
  `needs_refresh` set. Reopening after cooldown can retry even before five
  minutes have elapsed or any window resets. Polling, returning to a visible
  tab and history controls cannot start probes.
- **Refresh quotas** uses mode `manual`, which can refresh a fresh source.
  The service rechecks target eligibility and cooldown on each POST. The
  POST reports operation status. A confirming GET replaces the entire view.
- Concurrent authorized refreshes of the same binding share one probe. The
  service permits two probes at once, with a 15-second cooldown per target
  from admission. A busy target has no waiting queue. Each probe has a
  ten-second start and read budget. Harness owns process-group retirement
  and drain. Unconfirmed exit holds capacity. No probe requests a model
  turn or writes to an active conversation.
- Codex uses the selected file login on a short-lived App Server. On the
  same connection it reads `account/read` with `refreshToken=false`, then
  `account/rateLimits/read`. ChatGPT user, account, plan, available routing
  and local owner must agree. An explicit login also requires its current
  credential publication. Full responses supply remaining percentages by
  pool and window. Push notifications have no reliable freshness ordering.
- AGY runs `agy --no-server usage --json` with an isolated embedded server
  and a restricted environment. The executable and host login file revision
  must remain verified. The usage command supplies remaining fractions by
  group, bucket and window. A full bucket may omit its reset time.
- Successful reads age from complete receipt. Mark readings stale after five
  minutes or a transient failure while authority and identity remain verified.
  Remove each window at reset without assuming a refill. Lost authority,
  or a conflicting login clears readings and retry hints. A temporary identity
  read failure hides the values until the same subscription is verified.
  Login file inspection and process preparation run off the event loop.
  Closing admission prevents new probes and new joins. Existing probes keep
  their slots until actual process retirement. Restart clears snapshots and
  cooldowns.

### Monitor health

The administrator page reads `GET /api/monitor/health`. Members receive 403.
The default window is 24 hours. The other elapsed windows are 1h, 7d and 30d.
Failures, [logical connector requests](connectors.md#logical-resource-monitoring)
and extra resource gauges load on expansion. The endpoint does not compute
the detailed operator reports. It refreshes every five seconds while visible,
resumes immediately and serializes manual and timed refresh. On HTTP 503 the
page can confirm admission via `/ready` alone. Failed confirmation leaves it
unknown. Account or permission changes invalidate previous responses.

- Admission and dispatch are current service facts. Count one active message
  per occupied session including preparation, waits and active retirement.
  Count eligible waiting messages separately from paused sessions with
  ordinary backlog. Eligible priority messages still count while paused.
  After Owner failure, review-only inputs leave both queues. Confirmed
  retirement ends activity even if an old snapshot retains the request ID.
- The Owner and its takeover path offer one observation per accepted
  independent message after commit confirmation or final reconciliation.
  A merged steer adds no request. A returned steer executed independently
  counts once. Standalone compaction, retries and receipt reads add none.
  Committed success and failure form the failure-rate denominator. Show
  interruption, verified non-execution, failed recording and unconfirmed
  outcome separately. Unknown backend stays unassigned.
- Use the selected outcome time when available. Mark observation time when
  only the final determination is known. Success P50 and P95 use nearest rank
  over confirmed durations from preparation through selection, including
  retries, tools and waits. Queue time and later notification or cleanup
  fall outside. A recovered outcome alone provides no elapsed time.
- Current gauges are independent of the history window. Sample every minute
  and flag ages over two periods. Before the first sample, persisted readings
  can supply their actual timestamps. A new sample replaces the entire set.
  Incomplete enumeration limits coverage. Dispatch, admission and process
  collection counters can survive an unreadable metrics store. Drops, failed
  batches, uncertain commits and sampling timeouts describe this process.
  They cannot quantify a particular user's loss.

<a id="7-interpretation-limits"></a>
## Interpretation limits

A client log window estimates response latency. Millisecond batching, transport
and CLI versions affect it. First-token delay belongs to the native turn and
is labelled accordingly. Missing usage cannot be reconstructed from text.
Unknown models and settings stay unknown even if the current configuration
names a default.

<a id="3-evidence-and-precedents"></a>
<a id="8-accepted-test-seams-and-review-baseline"></a>
## Verification

Provider adapters, attribution, pricing, summary and quota tests live in
`tests/test_*usage*.py`. The Codex native observation and App Server Monitor
tests cover verified rollout identity and collection. `tests/test_monitor.py`,
`web/e2e/monitor.spec.ts` and `web/e2e/usage.spec.ts` exercise diagnostics,
health and account boundaries. See [live verification](#usage-live-verification)
for the separate provider workflows.

### Usage live verification

The routine Codex browser case uses its two ordinary turns for Usage,
administrator health and dedicated diagnostics. Keep the [login and network
controls](../local-wsl.md#live-凭据与网络) in force. The following selections are
separate live checks in isolated accounts. They require an authorized CLI and
a private environment exposing only that provider's selected login.

| Provider | Entry point from the checkout root | What to verify |
| --- | --- | --- |
| `codex` | Select a file-backed ChatGPT login and prefix the [Codex browser E2E command](../testing.md#test-coverage) with `OCTOPUS_E2E_USAGE_PROVIDER=codex` | Response usage, TPS, tier evidence and full subscription reads |
| `claude-code` | Set `CLAUDE_CONFIG_DIR` and run `.venv/bin/python -m scripts.usage_live claude-code --output <new-directory>` | Two consecutive results, process totals, cache reads and writes, no Claude quota source |
| `antigravity-cli` | Run `.venv/bin/python -m scripts.usage_live antigravity-cli --output <new-directory>` | Two different inputs with cold resume, `gemini-4-hydrogen` at `low`, shared quota windows |

These commands require Linux and `bwrap`. Each launcher selects the spec,
prepares the audit proxy and arranges a read-only login mount. Setting the
provider alone permits Playwright collection only. Both the runner and the
Playwright configuration check execution prerequisites before service startup.
For direct runs the launcher owns the browser databases, account state and CLI
homes under its private runtime until service descendants retire. A surrounding
targeted check retains ownership of its own Playwright runtime. The global
teardown hook runs before service shutdown and leaves both to their owners.
The offline suite excludes all live cases. Its account switch test uses a
controlled private quota and checks that the next account retains only shared
sources in the API and on screen.

#### Capture native evidence before cleanup

The launchers keep `result.json`, the proxy audit (`network.jsonl`), the
browser log and the Playwright report (`browser.json`) for completed runs.
The report's JSON attachments contain API and screen observations. Direct
runs discard the browser runtime after retirement, including Codex rollouts.
For an independent field comparison, prepare the following **before launch**.

1. Use a private workspace outside the checkout and runtime. Record the fixed
   tree, CLI version, effective settings, login type and time range. Prepare
   a per-run wrapper that invokes the selected launcher and then exports
   evidence. Keep the proxy, read-only mounts and retirement checks intact.
2. Arrange an observer at the test service's CLI boundary. Verify it runs
   inside the isolated service environment. The launchers restrict inherited
   variables. Save only allowlisted fields as frames arrive, using run-local
   ordinals for process, connection, session, input and reply identities.
   Exclude message content, credentials and raw identifiers.
   - For Codex, match the account and full rate-limit replies on one
     connection. Save identity and routing match results, window values
     and receipt time.
   - For Claude, bind each result to its input. Keep `usage` including
     cache creation lifetimes, `model_usage_since_last_result` and cumulative
     `modelUsage` separately.
   - For AGY, capture the ACP peer version, resume and root prompt matches,
     `result.usage` and separate `usage_update` notifications. Record quota
     `command.data` windows, receipt time and turn counts. Start the reachable
     control server and process tracing before the first quota read.
3. Run the wrapper under the [coordinator](check-runner.md#retiring-a-candidates-checks)
   with `.venv/bin/python -m scripts.targeted_check run "$control" -- "$wrapper"`.
   Inside the wrapper, wait for the launcher and check that
   `execution.browser.retired` is true in `result.json`. **Before the wrapper
   exits**, read the runtime path from
   `$OCTOPUS_TARGETED_CHECK_DIR/playwright-runtime.json`. Open the partition's
   `metrics.db` read-only and export the matching `usage_observations` counts,
   timing and pricing fields with request ordinals.
   For Codex, also extract turn and response ordinals, timestamps, counts
   and actual `token_usage_record.service_tier` when present from
   `.codex/sessions/**/rollout-*.jsonl`. Keep the sanitized exports in the
   workspace. Preserve the launcher's failure status and leave runtime
   cleanup to the coordinator. Check `$control/retirement.json` after it exits.

#### Reconcile the readings

Decode the JSON attachment bodies from base64, starting with the initial
readings. Compare sanitized native evidence to per-turn account
summaries and visible backend, model and Agent rows. Recompute cache share and
weighted speed over their respective valid pairs. Check latest time and price
coverage. Confirm no double count on resume or reread, no new model turns on
open or refresh, empty personal history after switching to the fresh admin,
member 403 and the correct admin request counts.

Compare quota windows against the same complete native reply, including
remaining percentage, reset and receipt time. Check login continuity without
saving credentials or provider identifiers. For AGY, verify control server
reachability before and after the probe. Check process launches, connections
and exits through the last descendant to exclude shared server use.
Keep the browser verdict separate from this independent process evidence.
Record unavailable branches and missing evidence explicitly. A skip or fixture
cannot establish a live result.

<a id="9-what-this-defers"></a>
## Metric boundaries

- Server decoder TPS and isolated hidden-reasoning TPS need a separately proven clock covering those tokens; client log timing does not supply it.
- Controlled benchmark rankings and extra paid probes are outside this passive-observation feature.
- Unobserved or unsupported native records remain outside coverage; this view does not assert host-wide accounting.
