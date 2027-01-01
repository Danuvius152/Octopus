# Harness 凭据刷新与重新授权

> **Status:** implemented — 原 owner 负责主动刷新和拒绝处置，重新授权保留凭据身份。

<a id="2-scope"></a>
## Scope

In: detect an attributed auth-credential rejection, conditionally mark the
adopted authorization, surface it (chat error + sidebar badge), and let the user
re-authorize **in place** (same credential id, so all agent/session
bindings survive) which clears the flag.

### Model discovery and deletion

Discovery and Codex credential deletion observe the probe manager's original
process exit. HTTP 503 keeps a readable `detail` and distinguishes
`exit_pending` (retry when cleanup completes) from `exit_failed` (administrator
verification required). Failed or cancelled proof keeps the login directory,
bindings and retirement obligation intact. Only confirmed retirement permits
deletion to finish with 204. A cancelled observer cannot cancel cleanup.
Keep edits after a pre-save refusal. A server failure during save leaves
the outcome unknown.

### Explicit Claude credentials

For direct Claude/Anthropic-compatible CLI calls, an explicit credential fixes
the chosen API key or OAuth token in both the child environment and a per-process
settings overlay. Competing key/token variables, the API-key descriptor source,
`apiKeyHelper` and `ANTHROPIC_CUSTOM_HEADERS` are disabled for that invocation;
arbitrary custom headers can carry competing authentication. The endpoint,
model mapping, transcript home and other host settings remain in use. A call
without an explicit credential retains the complete host authentication setup.
Managed policy and outer cloud-provider selection retain their native authority.

Renderers return an in-memory private-settings specification without filesystem
effects. After authorization, the engine creates a private directory and a mode
0600 settings file; only its path enters argv. The streaming process owns it
across completed turns and releases it after confirmed process-group retirement.
One-shot retirement owns the same cleanup, including cancellation, late startup
handles and I/O failures. Partial writes and definite spawn failures roll back
their files. Host configuration and stored credential identity are never changed.

Regression coverage checks both renderers and credential types, default host
behavior, subprocess file lifetime and failure cleanup. Live invalid-key checks
require authentication rejection; a timeout or generic transport failure is not
passing evidence. See [Claude authentication precedence](https://code.claude.com/docs/en/authentication#authentication-precedence)
and [settings environment precedence](https://code.claude.com/docs/en/env-vars#precedence).

### Proactive refresh ownership

Secret-backed OAuth bundles share one in-flight resolution per account and
credential in the SessionManager. Different credentials progress independently.
Cancelling a waiter leaves the provider operation and its database write owned
by the manager; database shutdown closes resolution admission and joins these
operations before retiring the connection. The provider has one bounded HTTP
request (20 seconds total, including a slow streaming response); subsequent
calls, rather than an added retry loop, retry temporary failures. The five-minute
refresh leeway triggers renewal at entry, while resolution after a provider
result accepts any currently valid token, including a shorter-lived renewal.

The database commits a refresh only while the captured account, backend,
authentication type, ciphertext and active execution authority still match.
Reauthorization and key updates replace the ciphertext, so late success or
failure cannot overwrite the new secret; deletion, revocation, account disable
and ownership changes also reject the old result. A rejected write resolves the
current authorized state, or reports that it is unavailable. It never returns
the old provider result as a new authorization.

The provider reports structured `OAuthRefreshError` classifications. A 400/401
OAuth `invalid_grant` requires reconnect; a missing refresh token also cannot
refresh. Network errors, timeouts, 5xx, other HTTP failures and unknown exceptions
fail the current call with their exception context while retaining retryable
credential state. Error text does not decide persistent invalidation. Directory
credentials and the reactive CLI rejection path retain their separate contracts.

Session errors identify the session override or Agent default. Only a current
binding marked for reconnect directs the user to Manage → Harness → Re-authorize.
An unavailable binding can be replaced. Temporary refresh failures retain the
binding and a sanitized cause. A committed rejection keeps its original cause
even though the new reconnect flag would now block normal use.

<a id="3-detection-lives-behind-the-harness-contract"></a>
## Detection lives behind the harness contract

The [attempt classification](harness-transient-retry.md#detection-behind-the-harness-contract)
determines whether a credential check is needed. The driver must establish
the source first, including for an attributable refusal before the first
write. A checked failure without evidence cannot be reclassified from its
display text.

| Backend/path | Attributed evidence | Credential update |
| --- | --- | --- |
| Claude | Failed terminal/preparation diagnostics using profile-specific phrases; parser-recognized fatal API retry rejection | Only when the adopted `CredentialUse` still matches the current owned row |
| Ordinary Codex App Server | Typed provider-auth failure from the exact bound root terminal | The current adapter cannot derive adoption from a home path; return `auth_failed` and preserve current login |
| Tool/child/RPC or unbound stderr | Diagnostic only for the main credential | No update |

Specific text phrases avoid treating a tool's returned 401 as provider rejection.
Native retry/error notifications do not accumulate as terminal auth evidence.
See [native error source](codex-backend.md#error-source-and-recovery).

<a id="4-run-loop-wiring-serversessionsturnspy"></a>
## Run-loop wiring (`server/sessions/turns.py`)

The original Owner checks the failed attempt's classification before deciding
whether an idle timeout permits recovery. App Server's
typed bound-root code is its auth evidence; native retry/child notifications
and arbitrary stderr cannot supply it. Resource retirement remains owned by
the original execution.

- A turn is *failed* when its terminal `result` is an error, or it ended with
  no `result`. Native diagnostic notifications do not select a failed result.
- On attributed rejection, stop recovery and compare the attempt's actual
  `CredentialUse` with the current owned row inside the original DB transaction.
  The resolver derives this non-secret evidence from the exact encrypted
  material, account, backend and auth type it decrypted. A held process keeps its
  adopted evidence; later attempts capture their own. Labels and status are not
  authorization material, and provenance is excluded from process reuse signatures.
- `applied` marks that current authorization `needs_reconnect` and emits
  `auth_expired`. Replacement or reauthorization yields `obsolete`; a missing,
  foreign or unavailable account/credential yields `gone`. Those outcomes emit
  `auth_failed` without changing the current login or asking it to reauthorize.
  Unproven adoption and host-default authentication use that same conservative
  failure. Trusted provider rejection remains actionable even if a later frame
  damages collection; collection damage never supplies authentication evidence.

A Codex home path cannot identify what the independent CLI loaded, cached,
reloaded or refreshed. Its filesystem publication and DB reauth update are
separate effects. The current adapter therefore does not manufacture adoption
evidence from that path or a post-failure read: a typed root unauthorized stops
with `auth_failed`, preserving the current login. This is a deliberate limit,
not a claim that the provider accepted the credential.

### Process diagnostics

Unidentified held-process stderr can arrive during idle or a later request.
Clearing a buffer, offsets and read time do not establish attempt ownership, so
that text cannot classify authentication, resume or transient failure. An exit
without a terminal reports a backend/process failure and points to server logs.
Current attributed structured errors and dedicated preparation failures retain
their existing classification.

Run reads stderr in bounded chunks with incremental UTF-8 decoding. Its masked
tail is at most 16,384 characters; the existing INFO logger receives the complete
stream in bounded pieces. Streaming masking retains secret-prefix, quoted-value
and URL-userinfo state across chunk boundaries, including arbitrary separating
whitespace. Supplementary activity parsing stays bounded and grants no business
authority. The checked installation uses the existing journal sink at INFO with
systemd rate limiting disabled; retention follows that journal's policy, not a
new diagnostic store. These facts do not promise indefinite log retention.

Detection reads the raw `HarnessEvent` stream directly (terminal event
`content`/`raw` captured in the loop), not the WS/persistence mappers — so
classification does not depend on frontend rendering or duplicate error bubbles.

<a id="4a-dont-wait-out-the-clis-own-401-retries"></a>
### Claude API retry rejection

`ClaudeEventParser` treats an attributed `api_retry` with `error_status: 401`
or, in the absence of a status, `error: authentication_failed` as fatal and
ends the stream. The original
Owner then classifies the failure and conditionally compares `CredentialUse`;
classification alone does not mark a replacement or unproven credential.
Other retry notifications remain subject to their source and transient rules.
Parser regressions cover fatal rejection and nonfatal retry separately.

<a id="5-re-authorize-in-place--clear-on-success"></a>
## Re-authorize in place + clear-on-success

The durable affordance mirrors connectors: the sidebar credential shows a
"needs reconnect" badge + "Re-authorize" button. Re-auth re-runs the same
login flow but targets the **existing** credential id, so bindings stay
valid and the flag clears.

- **Claude** (`POST /credentials/oauth/complete`): optional
  `credential_id`. On first completion, the target must belong to the login's
  account and use the Claude backend before the code is exchanged. Storage checks
  the target owner and current account availability under the same write lock as
  the in-place update. It atomically writes `auth_type=oauth`, returned material,
  expiry and cleared reconnect/status fields without changing the credential ID.
  Both old API-key and OAuth records can receive a minted key or token bundle;
  resolver and renderer interpret the committed OAuth representation. A
  target deleted or adopted before commit returns 404 without replacing its
  secret. First-time creation checks current account availability in its commit
  transaction too. Repeated matching completion reads the
  original operation result before revalidating mutable target existence:
  deletion after success does not erase that historical result or recreate a row.
- **Codex** (`POST /credentials/codex/start`): optional
  `reauth_credential_id`. The permanent `codex_home_for(reauth_credential_id)`
  path and credential ID stay unchanged. Both first login and reauthorization
  use isolated staging. The original operation publishes validated authorization
  and metadata independently of status polling; the complete boundary is below.
- **API key** (`PATCH /credentials/{id}` with a new secret): clears the
  flag too, so re-pasting a fresh key recovers an `api_key` credential.

A new login creates `status=active`.

### Codex device operation ownership

`CodexLoginManager` fixes account, login, credential, staging and permanent home
before spawning. It reserves the target before the first await; overlapping
reauthorization returns 409 without another CLI. Different targets progress
independently. The original task owns the CLI group, publication and cleanup;
page closure or cancelled status observation withdraws none of that work.
The scrape watchdog only governs authorizing; it cannot reclassify a publishing
operation whose valid material arrived without a complete displayed device code.
Every manager signal path respects the original confirmed group-exit proof.

After confirmed CLI/group exit and validation, the operation enters publishing
without an intervening await. Its only committer obtains the account key and uses
a short real write transaction to recheck the available account, target owner,
backend and eligibility. It saves the old auth, replaces only `auth.json` with
mode 0600, updates matching metadata, and waits for that original COMMIT receipt.
New credentials insert only here; reauthorization preserves current label edits
and existing configuration/native history. No provider or CLI wait, file-tree
cleanup or nested public DB transaction runs inside this publication transaction.

| Phase | Cancellation, failure and completion |
| --- | --- |
| Authorizing | Explicit cancel/shutdown revokes later publication, kills and joins the original CLI group, then removes only staging. |
| Publishing | Cancel/shutdown joins the only committer; cancelling an observer cannot cancel it. A current-account or target refusal publishes no new material. |
| Known rollback after replacement | Restore old auth only while the publication's file identity is still owned. Lost identity or an inability to check/restore it follows storage fail-stop. |
| Uncertain COMMIT | Fail-stop without rereading to guess commit, retrying publication or restoring old auth. |
| Committed, cleaning | Historical success remains success. Staging cleanup failure retains target ownership and drain blocking; explicit cancel/shutdown can retry cleanup alone, with a bounded wait and retained group-exit proof. |
| Retired | Release target only after the original task and cleanup have ended; TTL never discards unfinished responsibility. |

Credential deletion is one owned operation through the Harness login driver.
It reserves the target, retires login work or joins its committer, and waits
for credential readers before acquiring the configuration/write boundary.
A failed pre-write wait releases the deletion registration. Login and reader
retirement stay with their original owners. Disconnecting does not cancel the
delete. Shutdown joins the original task and rechecks its identity before
resuming cleanup. Only a fresh explicit DELETE may initiate another write.
The transaction checks current account and target ownership, then deletes
bindings. Only its confirmed
removed row authorizes permanent-home cleanup. Refusal leaves existing auth,
configuration and native history intact; an unpublished first login owns staging
only. A confirmed row deletion followed by failed home cleanup retains the
original deletion proof. HTTP retry or shutdown resumes that cleanup without
repeating the DB delete, even when the current row is gone. No slow login or
cleanup wait holds the configuration lock or DB transaction.
Directory inspection treats only explicit `FileNotFoundError` as already removed.
Permission/I/O errors preserve the original cleanup task, target or deletion proof
and blocker; a false `Path.exists()` result is not retirement evidence.

GET status only observes historical state and the currently available credential.
Deleting a credential never rewrites historical success or grants an old login
permission to create a row/home again. Actual route/SQLite, controlled CLI,
process-group, file, ordering and fail-stop regressions live in
`tests/test_codex_login.py`; the rendered UI consumer is in `HarnessPage.test.tsx`.
These operations and deletion proofs are process-local. They add no persistent
publication ledger, restart scan or recovery guarantee across SIGKILL, a crash
or storage fail-stop; cross-file/DB atomicity is not promised in that window.

### Claude OAuth operation ownership

The login driver accepts one immutable completion request containing account,
login ID, authorization code, label and optional reauth target. OAuthLoginManager
registers and strongly retains its only task before target validation can await.
That task owns exchange, API-key mint (or the scope-missing OAuth bundle), and
the narrow `OAuthCredentials` writer. One database transaction saves secret,
expiry and credential state. Success follows that commit; the router performs
no subsequent persistence. Matching repeated calls wait for the same task/result;
conflicting parameters return 409 and another account sees no such login.

| Observation or action | Result and retirement responsibility |
| --- | --- |
| HTTP completion waiter disconnects | Only that wait ends; the original task continues and blocks drain. |
| Explicit cancel before committing | Revoke subsequent stages first, cancel provider work once, then wait for actual retirement; a late exchange cannot mint or commit. |
| Explicit cancel after committing begins | Keep the only committer alive and wait for its actual result. A cancelled cancel-waiter does not withdraw it. |
| `POST /credentials/oauth/cancel` succeeds | HTTP 200 with `cancelled`, `already_completed` or `already_failed` according to the original task. For a failed login, **Wait again** reads the original diagnostic without repeating the write. |
| Retirement exceeds five seconds | Return 503 and retain the original task/blocker; repeated observation can confirm its later result. |

Cancellation does not undo provider effects already sent. The check and transition
into committing have no await between them. Task exceptions are observed; TTL
cleanup removes only retired records. Shutdown seals admission and joins the
original tasks before releasing storage. Login operations are process-local and
are not resumed across restart; completed credentials remain in the normal list.
Storage uncertainty follows the existing database health boundary, without replay.
`tests/test_oauth_operation.py` covers stage barriers, lost waiters, deduplication,
GC/shutdown and real route-to-SQLite commits; reauth ownership tests cover changed
targets and historical result reads. These are offline provider tests.
`tests/test_credential_rejection.py` drives actual controlled process adoption
and delayed single/concurrent rejection across replacement, OAuth commit, label
change, deletion and disable. `test_credential_reauth_ownership.py` covers all
old/new representation combinations through commit, resolver and renderer;
`test_claude_diagnostic_ownership.py` and `test_harness_diagnostics.py` cover
late process output and bounded, masked full logging.

<a id="6-frontend"></a>
## Frontend

- `HarnessPage.tsx`: per-credential `needs_reconnect` → amber/destructive
  "needs reauth" badge + a "Re-authorize" button that opens the existing
  dialog in re-auth mode, threading `credential_id` (Claude) /
  `reauth_credential_id` (Codex). On success, the shared credential module
  confirms the current list, including its current reconnect state.
  Claude's OAuth authorization action also supports an existing API-key record;
  the dialog explains that conversion retains its ID and bindings.
- Claude submission and recoverable errors retain the original completion request
  for explicit **Wait again**. **Close** ends observation; **Cancel sign-in**
  consumes the typed cancellation receipt. Late success, error and cancellation
  cannot update a retired account/view. Historical completion refetches the
  current credential list instead of upserting its old result, so deleting a
  credential is not undone by a late response. Codex stops status polling on
  historical success, including when its current credential is gone.
- Codex status observation gives each GET, including its complete validated
  JSON body, at most 30 seconds. Consecutive failures share a 30-second fault
  window starting at the first failed read's start, including time spent waiting
  and between polls. Only a complete valid pending response resets it; healthy
  pending has no overall browser authorization deadline. Hanging headers or body,
  invalid data and repeated transient failures end in an unconfirmed view rather
  than a new authorization POST.
- A status 404 stops observing that old ID. The view can refresh current
  credentials or explicitly start a new sign-in; 401/403 stops unauthorized
  observation. Unconfirmed state can continue querying the same ID. Refreshing
  credentials reports current facts without claiming the old login succeeded.
  No recovery action automatically repeats authorization. An explicit new login
  reached from Re-authorize retains the original `reauth_credential_id` through
  Continue, so success replaces that credential in place and preserves Agent
  bindings; ordinary new-credential sign-in still has no reauthorization target.
- Both backends retain **Sign-in completed; credential list is not synchronized**
  when confirmation fails. **Close** ends that result view; **Refresh credential
  list** only reads the list and cannot replay authorization or deletion. A
  confirmed list containing the original credential closes the still-current
  result view normally. If that credential is gone, the view explains current
  absence without restoring the historical row. Claude cancellation's
  `already_completed` receipt follows the same confirmation/failure behavior.
- Login body decoding rechecks the captured account/view before interpreting
  any branch. Subsequent list confirmation, errors and cleanup retain the same
  view qualification; closing/reopening, unmounting or account A→B→A permanently
  retires it. An old response cannot show a code/error, resume polling or close
  a new dialog. Ending observation does not undo server authorization.
- `modelCredentials` owns all shared credential publications, including Harness
  and Sidebar first reads, independent DELETE acknowledgments, login confirmation
  and both WS `auth_expired` event variants. The list's account/service lifetime,
  write/GET ordering and deadlines are owned by the
  [frontend list contract](frontend-list-reconciliation.md#模型凭据列表).

<a id="7-real-cli-verification-boundary"></a>
## Real-CLI verification boundary

Real-runtime test selection, signed-in credential checks, isolation and this
installation's provider scope are owned by [testing.md](../testing.md).
Hermetic protocol/refresh tests remain distinct from separately selected native
sign-in or model calls. This document does not keep another gate policy.
`tests/test_codex_login.py` places barriers at publication COMMIT (distinct
from key/read commits), covering observer cancellation, overlap, disable/delete,
labels, whole-group exit, compensation/reentry, drain blockers,
and `os.stat` errors through public entry points and real SQLite/files.
[`HarnessPage.test.tsx`](../../web/src/components/HarnessPage.test.tsx) checks
that late sign-in results cannot overwrite another account's credential list
or restore a deleted credential. These offline checks cover process-local ownership and UI
state. Provider authentication, crash recovery and deployment need separate
evidence. A `202`, UI label or cancelled waiter cannot prove completion or retirement.

<a id="8-what-this-defers"></a>
## Current behavior and limits

- No automatic *retry* of the failed turn after re-auth — the user re-runs
  their prompt. (Connectors don't auto-retry either.)
- Reactive detection complements the proactive refresh contract above; it does
  not add refresh retries or change directory-based login.
