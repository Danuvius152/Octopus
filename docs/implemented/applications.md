# 应用：托管、构建与删除

> **Status:** implemented — 账户所属应用的独立构建、后端运行和分阶段删除。

<a id="1-product-and-ownership"></a>
## Product and ownership

An application is an account-owned web app built by an agent, hosted from its
managed directory and opened in an iframe. Static files work directly; an
executable `start.sh` enables a supervised backend under the
[backend contract](application-backends.md). A running app can use the separate
[agent conversation API](app-agent-access.md).

<a id="2-stored-identity-and-directories"></a>
## Stored identity and directories

The builder uses an ordinary session (`origin='application'`). A new application
gets its immutable `app_id` before allocating
`workspace.paths_for(owner).applications/<slug>--<full app_id>`. The slug is
readable context; the complete stored ID separates applications with the same
display name. Renaming does not move resources, and existing rows retain their
stored `app_dir`.

The active-name SQLite index enforces case-insensitive uniqueness
(`COLLATE NOCASE`) within each account. Archived rows release the name while
retaining their resource claim. Creation, rename and restoration translate a
rejection from that index to HTTP 409. If restoration loses a concurrent
claim, the original app stays archived and can be renamed before retrying.

Code, durable `.data` and rebuildable `.runtime` are separate siblings of that
stored address, including when code uses an alias. The siblings are not derived
from the code alias's final target. Application status, backend status and
deletion progress describe independent facts.

Existing application rows retain resource claims, including archived rows,
unfinished deletion and missing code directories. Allocation checks the whole
canonical code/data/runtime family against every retained row in the account
and refuses existing candidate entries, including dangling links. Kept files or
partially removed code do not make the original family available for reuse.
Allocation holds resource coordination until its row is saved; completed
deletion releases that claim only after its remaining effects and row removal.
The rows remain the persistent authority; there is no second resource registry.

<a id="3-serving-the-app"></a>
## Serving the app

`GET /apps/{app_id}/{path}` streams a file out of `app_dir`:

* the path is resolved and checked to be inside `app_dir` (`..`, absolute
  paths and symlinks that escape are 404s, not 403s — we don't confirm what
  exists outside);
* a real directory resolves to `entrypoint`. Once access and the entrypoint
  are confirmed, a directory URL missing the trailing slash redirects with
  `307`, preserving the encoded path, deployment prefix and query so relative
  resources resolve from that directory. The bare application entrypoint alias
  uses the application root as its relative base. Within the app, bare `api`
  and `wiki` can still serve static aliases. With a trailing slash they enter
  their dedicated routes. Direct files retain their own handling;
* `Cache-Control: no-store` applies to every static file, including discovered
  file icons. A fresh read rechecks account access even after the browser has
  displayed the same URL. Builds keep changing the icon URL through
  `last_built_at`. Responses cached by an earlier release can still be used
  until their original cache lifetime expires;
* auth accepts a bearer header, `?token=`, **or** the `octopus_app_token`
  cookie. The cookie exists because an `<iframe>` cannot send an
  `Authorization` header, and the app's own sub-resource requests
  (`<script src>`, `<link href>`, `fetch`) have to authenticate too. The
  [browser login lifecycle](frontend-interaction-state.md#账户注销) maintains
  the same-origin cookie with `Path=/apps` before the browser loads views or
  file icons. A background script uses the
  [credential scoped to its application](app-agent-access.md#two-credentials-because-two-callers).

Static reads return `404` for a path containing a NUL byte, including an
existing entrypoint with that value. The [shared visibility check](../../server/application_static.py)
rejects a `.git` component in either the requested or resolved relative path,
including directory defaults, icons and aliases. Entrypoint checks and staged
imports use the same containment and readability rules. PATCH can repair a
broken entrypoint. Keep private material outside the served tree.

The iframe is sandboxed with `allow-scripts allow-same-origin allow-forms
allow-popups allow-modals allow-downloads`. `allow-same-origin` is deliberate:
without it the app gets an opaque origin and `localStorage` throws, which
breaks the most common kind of small web app there is. What we withhold is
`allow-top-navigation`, so a buggy app can't navigate the Octopus tab away
from under the user. The user's agent already has shell access to the host.
Application scripts run on the trusted Octopus origin and share its browser
storage and login. The iframe restrictions limit accidental navigation.

<a id="4-lifecycle"></a>
## Lifecycle

Management reads separate the static entrypoint, the latest request and
permission to reopen. Unfinished deletion keeps the app closed.
`writer_exit_unconfirmed` blocks mounting a new page, conflicting writes and
backend startup even for a ready app. See [startup recovery](installation-lifecycle.md#启动与就绪).

| Boundary | App status | Latest independent request |
| --- | --- | --- |
| Preparing without an admitted message | `building` | `unknown` |
| Admitted, queued or running | `building` | `building` |
| Root outcome committed while finishing | `building` until projection | Recorded outcome |
| Safe to evaluate | `ready` for a visible entrypoint, otherwise `failed` | `succeeded`, `failed`, `interrupted` or `unconfirmed` |
| No attributable request, including after detachment | Entry availability or preparation failure | `unknown` |

`latest_build` belongs to the account's current builder binding. Select the
latest accepted independent message in admission order, including direct chat.
Exclude refused inputs, compact and carried steers. A steer later accepted
independently participates under its own ID. Ambiguous admission returns
`unknown` with no request ID or error, without borrowing an earlier result.
Only the matching root terminal and delivery evidence establish the outcome.
A confirmed withdrawal can establish interruption. Missing proof after an
accepted request ends yields `unconfirmed`. Files may have changed in either
case. The view shows the entrypoint diagnostic first and a distinct request
error second. An unavailable page can follow a successful request, for example
after an entrypoint change. A usable page proves neither functional correctness
nor backend health.

Detail, live and archived lists and management receipts read the app and
request evidence in one snapshot. Lists batch the lookups. Static, icon and
proxy authorization omit build history. HTTP adds current backend information
separately. Reads never repair persistent state.

Creation is one Manager-owned task shielded from its HTTP waiter. Before any
resource effect, the existing agent lifecycle owner checks active admission and
registers preparation. It exclusively creates the code directory, saves the App
row and prepares its build session. The existing App projection coordination
covers row → session → binding, so a concurrent build or delete cannot replace
an unfinished first binding. A preexisting directory is never claimed for cleanup.

Preparation hands its stable App/session to the same original task before
releasing that registration. `application_created` is delivered outside agent
registration and App coordination, before submitting the initial input. This
permits a subscriber to archive the builder without waiting for itself and
prevents an old building announcement following the completed build. The input
phase takes fresh agent admission; archive closes new admission and drains work
already registered. Nested session/input operations keep their own gates. Caller
cancellation does not cancel either phase. Notification failure does not roll
back resources or start another build. This includes a creation subscriber
cancelling its notification: the same owned operation continues input handoff.

Failure handling follows the confirmed effect. Before the App commits, only the
directory this operation exclusively created is cleaned; cleanup errors retain
the exact path and reason. After commit, the stable App ID and known session
relationship are retained with a failed diagnostic. A known unaccepted input
permits conditional cleanup of a dedicated empty session: its original Owner
checks both admitted inputs and retained messages, then closes new admission
before deletion. A failed or retired Owner cannot certify emptiness. Conditional
refusal cannot replace an explicit delete; successful proof joins the existing
shared deletion task. That task alone retires resources and deletes rows. Only
confirmed deletion clears the App's session reference; cleanup failure retains
the relationship and explanation. A conditional refusal without an error needs
no projection write. After waiting for cleanup, an error can be appended only
while the status, error and update stamp still identify the original failure;
it cannot contaminate a newer build's completion.

Initial submission uses one preallocated request/delivery identity. A positive
receipt from that exact SQLite input proves admission. A pending original
completion retains projection authority. If the observed completion is already
unavailable, including an Owner ending between admission commit and in-memory
receipt registration, creation instead saves failed with the accepted input's
original request ID and an explicit unavailable diagnostic. It retains the
resources and does not replay the input. Missing input is not proof that Submit
was never handed off. Unconfirmed admission
keeps App/session/request identity in a failed diagnostic without replay or
deleting possible execution resources. An admitted input with a live completion
keeps projection authority instead of taking this diagnostic path. Failure
projection rechecks the App/session and current input in the writer transaction.
Known unaccepted preparation failure can project only before any message input
has been admitted, including an input whose terminal committed but whose App
observer is delayed. Cleanup diagnostics must still match the original status,
error and update stamp. They cannot overwrite another admitted build.
Authoritative storage distrust retains the shared fail-stop boundary.

`ApplicationManager` observes each original request
completion through `SessionManager.on_request_complete`, including direct
chat in the build session. An acknowledged business outcome triggers the
existing entrypoint check: present means ready, absent means failed with the
entrypoint diagnostic. A turn can fail after writing a usable app.
Once writing stops the same entrypoint check applies to an unconfirmed result.
The build observer can recover the exact
committed root outcome after Owner failure even when the original receipt
remains unavailable. The shared ownership and completion
rules are in the [original completion contract](input-reliability.md#原请求完成与失败交接);
deployment is verified separately.

New message admission into the exact current builder sets `building` and clears
the previous error in the same SQLite transaction as the input. Direct chat and
paused queued input use that boundary too. Duplicate input, compact, another
builder or a rolled-back admission does not manufacture a new build. Creation
still has its distinct preparation phase; request_build has no pre-admission
status write or stale-status restore.

Metadata PATCH uses the App's existing effect owner and rechecks account,
deletion and builder binding. Changing `entrypoint` while work is admitted may
save metadata, but cannot project a terminal state or advance `last_built_at`.
The original build retains projection ownership until it has applied its outcome
to the saved entrypoint. An eligible metadata change updates static status and
icon discovery while preserving `last_built_at`. The running backend keeps
its installation state and serves requests already in flight. An open frame
keeps running across an entrypoint update. If the new entrypoint is unavailable,
the view displays the diagnostic while the original document remains open.
Reload uses the saved entrypoint and shows its failure if it is still unavailable.
Every confirmed build result advances `last_built_at`, including when the
entrypoint is missing. After reconnecting, the browser can retire a frame
from an earlier build using the final row alone. Observing the end of building
also reopens the page. If both the transition and a time change are absent,
manual reload remains available.
If an earlier request retires last, its completion wakes the observer to
read the latest accepted independent request again. That request's terminal
determines the outcome even when it finished first. A newer admission or
binding change during a writer wait requires another read outside the wait.
The narrow terminal transaction checks the same owner/binding/entrypoint, latest
independent message and pending/running inputs against their actual committed
terminal associations. The transaction verifies the committed outcome by
session and original root request. A steer becomes an independent build
input when it is independently claimed or returned to the ordinary queue
with the accepted disposition. This includes an RPC rejection and Stop
after the Codex steer writer is scheduled and before it enters. Stop during
steer preparation can preserve the original steered disposition. An unsent
steer can still block projection as active work. Once its withdrawal
commits, including during shutdown, the observer rechecks the latest
independent build's committed terminal if the application is still building
and the root execution has retired. If the root is still retiring, its own
completion drives the evaluation. Carried steer completions do not evaluate again.
The timestamp remains a build projection, not backend health or deployment proof.

Unconfirmed outcomes, entrypoint corrections, detachment and duplicate
notifications do not advance build time. The build observer
reads the current application and any recoverable root terminal together.
Healthy SQLite lock contention keeps the original observer pending and it
rechecks current eligibility on retry. Session admission can close while
accepted completions still project. The session drain ends pending observer
lock waits. An acquired transaction keeps its normal storage deadline.
The application manager retains interrupted completion
observations through service shutdown. After the original writers and
application backends retire, it rechecks those original completions before
closing SQLite. Its budget counts time spent acquiring the process-local
transaction lock. Each transaction attempt has the normal SQL deadline.
If the lock wait is exhausted or SQLite refuses to start a transaction,
shutdown retains the connection and the outstanding completion, and reports
the unsettled recording. The final write uses the same binding and latest
request checks after the filesystem evaluation.

After Owner failure, both a verified completion and a failure diagnostic use
the shared immutable `ended_owner_inputs` snapshot to ignore exactly those
leftover inputs in the same session, including queued and carried members.
Newer independent requests and active work outside the snapshot still block an
old projection. Carrier links do not expand the set. The snapshot itself does
not supply an outcome or change persistent input state.

For App Server, completion follows the bound root and its original resource
retirement. A remaining helper partial neither proves a valid app nor forces a
build failure. The entrypoint check still decides the artifact status, including
a usable artifact written before root failure or Stop. This consumer reads no
final-answer string.

Queued, dispatch and message-running notifications read the current committed
App projection; they do not write `building` from delayed progress. Dispatch
also announces idle preparation before attachment/Git waits; empty dispatch
changes do not create build notices. Each App's notification owner serializes
updated/deleted delivery and rereads the current row after awaited subscribers.
It holds no App projection lock across subscribers, so reentrant new input or
delete can complete and the final notification reflects their newer fact.
Healthy contention during the publisher's reread retains the pending notice
until it can read the current row or observer admission closes.
Admission queues input without waiting for shutdown. Before writable execution,
the App manager serializes independent writers by persistent App ownership,
including direct chat, shared-directory successors and file-changing Rewind.
Delegated and background writes can outlive their parent and retain the same
turn's claim. Independent copies and other apps proceed separately.
See [backend handoff](application-backends.md#lifecycle).

Deleting a builder session first retires related work, including archived
writers. Missing exit proof preserves the session and evidence. Under App
coordination the manager checks the entrypoint outside SQLite. A short
transaction rechecks the account, binding, directory, entrypoint, deletion and
status before deleting the session, clearing the current binding and settling
any eligible leftover build together. A replacement binding survives. Only
after commit and lock release can a notification publish the new state.
Session deletion leaves source, local Git history and data intact.

Each transition broadcasts `application_created` / `application_updated` /
`application_deleted` over the same WS bus every client already listens to, so
the sidebar and the app view update live.

`test_application_creation_owner.py` uses controlled native stdio, the real
SessionOwner and SQLite to cover lost acceptance responses before/after commit,
completion with/without an entrypoint, preparation versus followup build,
subscriber archive/cancellation, archive/caller cancellation at effects, and
conditional versus explicit deletion in both directions. It distinguishes an
accepted input with a live pending completion from an Owner ending just after
admission commits, and completes another build while the original empty-session
cleanup waits. Existing projection-only model
fixtures do not stand in for input-admission proof.
The same tests cover direct-chat commit before receipt registration, metadata
during building, rejected/duplicate/compact input, primary plus delivered steer,
failed Owner with queued input and steer, snapshot-external admissions, blocked
writers and reentrant/slow subscribers. They assert final consumer state as well
as database state; a correct row alone does not prove notification ordering.

<a id="5-rest-surface"></a>
## REST surface

| route | purpose |
|---|---|
| `GET /api/applications` | list (sidebar) |
| `POST /api/applications` | create + kick off the build |
| `GET /api/applications/{id}` | one row |
| `PATCH /api/applications/{id}` | rename / re-icon / change entrypoint |
| `POST /api/applications/{id}/unarchive` | restore the archived app or report a conflicting active name |
| `POST /api/applications/{id}/build` | another build turn (`{prompt}`) |
| `DELETE /api/applications/{id}` | close admission, retire original work, process files, then remove the row; `keep_files=true` skips only file removal |
| `GET /apps/{id}/{path}` | the app itself (cookie/bearer/query auth) |

Create and update validate the entrypoint as a relative path before writing
the application or starting build work. A malformed value, including an
embedded NUL byte, returns `400`.

Creation returns the stored row at its final read, including any deletion
marker. If the created row has already been removed, the POST returns
`409` with `detail.code = "application_deleted_during_creation"` and
`detail.application_id`. A live `201` can still arrive after a later removal.
The browser settles this race through the [ApplicationList contract](frontend-list-reconciliation.md#当前接口及调用责任).

## Deletion and retry

`DELETE` is a server-owned operation. Concurrent requests share cleanup; a
cancelled HTTP waiter does not cancel it, and conflicting `keep_files` choices
are refused. The row's independent `deletion` fact records `retiring` or `files`,
the original file-retention choice and any failure. Build status does not stand
in for deletion progress.

New App Wiki effects share the application's update/deletion coordination in
`ApplicationManager.run_effect`. Each finite effect rechecks the owned row,
unfinished deletion and account availability under that App's lock. Deletion
that closes admission first refuses the old request; an effect admitted first
keeps the lock until its actual exit, and deletion waits. This applies to both
ordinary deletion and `keep_files=true`, including unfinished deletion phases.
Unrelated applications have separate locks.

The App bridge captures its original Wiki caller and ApplicationManager before
waiting for the request body, but body parsing holds no effect lock. Synchronous
file work retains the owned task and real thread exit through HTTP cancellation.
Maintenance submission protects commit and worker handoff rather than the later
model run; cancel, retry and verify retain their own finite completion boundaries.
The [Wiki operation contract](wiki-development-summary.md#受保护操作与入口) owns
those phases and the independent registration-generation checks. Deleting an App
does not delete Wiki content, History or registration, or revoke a previously
admitted independent Wiki job.

After closing admission, deletion checks resource ownership before retirement
advances its phase, then checks again under resource coordination before file
cleanup and row removal. Canonical families must not overlap within one
application or with another retained application. Allocation reserves missing
resource addresses too; deletion checks existing content trees that it can
actually remove, treating absent contents as completed effects. Required symlink entries at
their physical parents, including chained links, are also protected: removing
one application's tree cannot break another's stored access path. Independent
applications may share a parent link without claiming its whole target tree.
Conflicts or unresolvable ownership report application IDs and paths and retain
the row, current phase and retry responsibility; cleanup does not guess an owner
or move legacy directories.

The operation first closes input/start admission, then joins the original
development executions, exact delegated rounds and independent BG, application
conversations, and backend process group/readers. Once a captured execution
retires, deletion can release its write holder without waiting for terminal
delivery. A subscriber may itself be awaiting deletion. The same release
remains idempotent when publication completes. Session archive or deletion
retires a builder's independent work before its association can disappear.
Git executions from associated rewind, preview and anchor calls must retire
before file cleanup, including executions whose waiters have already left.
Deletion admission closes Git for those sessions in both deletion phases.
Each Git execution captures its application before launch so deleting the
originating session still leaves the application retirement obligation visible.
New builders and archive successors retain `sessions.app_id`; before archiving,
deleting or replacing the application's reference to a legacy builder, its exact
ownership is retained in that field. This includes builders archived before the
format handoff and a restore that races the replacement. All captured sessions
receive close commands even when another session refuses retirement; no such
failure permits file cleanup. No cwd or empty-work-ID
guess identifies ownership, and no deleted history is reconstructed. A completed
delegation may still own BG; an unrelated later human task in its child survives.

Shared-directory rewind successors inherit the exact application relationship
in the same SQLite transaction that admits the derived session. That transaction
also retains a legacy current builder's known relationship and checks deletion
admission; matching working directories never establish ownership. The returned
identity constructs the in-memory successor before publication. A committed
successor enters deletion's enumeration; a deletion that commits first refuses
new derivation. The parent's fork reservation protects preparation until the
successor is installed, and each operation releases only the reservation it
still holds. Archive, session deletion and successful application release use
this relationship regardless of the session's origin label. Full copies own
independent resources. The current builder pointer and Iterate's active-session
reuse policy do not follow rewind successors.

Only confirmed retirement allows file cleanup. All code, `.data` and `.runtime`
targets must be inside the account's managed root before the first removal.
Missing targets are complete; other filesystem errors preserve the application
row, remaining files and retry responsibility. Cleanup is not a filesystem
transaction. Only completed cleanup permits row deletion and its success event.

`application_resources` owns the common interpretation used by exclusion checks,
cleanup and account transfer: stored address, code/data/runtime role, actual
content tree and required link entries. Siblings derive from the stored code
address; `..` is retained until symlinks resolve. After writer retirement,
cleanup obtains a fresh observation under resource coordination. It removes
exclusive real contents and application-owned links inside the managed tree,
retaining other applications' required links and account-level access aliases.
An ancestor alias never grants ownership of its entire target tree.

Removal order keeps unfinished resources discoverable from their stored paths.
Contents precede their access links; an inner link precedes its outer aliases;
a tree containing another resource's required link follows that resource.
Completed access chains are removed before unrelated content cleanup proceeds.
Unsafe cyclic dependencies are refused before file effects. A failed removal
retains the original files phase; retry reobserves what remains and continues
without replaying confirmed retirement or persisting another resource ledger.

`keep_files=true` skips file removal, with the same retirement and resource
conflict requirements. An external legacy address alone does not prevent that
choice from completing; managed-root restrictions protect allocation and actual
file removal.

An unfinished deletion remains closed after restart; startup neither runs the
app nor resumes file deletion. Explicit retry continues its unconfirmed phase.
The app view displays the reason and a retry action. Account transfer preserves
this lifecycle fact without restoring execution authority; see
[storage handoff](current-storage-format.md) and [account transfer](../backup-and-migrate.md#account-export-and-import).
Build histories remain readable and retain their ordinary archive/restore/input
behavior after successful deletion. A later new instruction may recreate their
working directory. Confirmed directory removal releases any unused rewind
directory binding in the same commit as application deletion. Keeping files
preserves that binding.
When a previous file removal left a history unavailable at startup, completing
the removal retry restores the eligible active history in the current service.
It joins the owning Agent's lifecycle before registration and announces the
restored session to its account.

<a id="6-build-brief-and-ui"></a>
## Build brief and UI

Only a first build of an untouched, empty project can receive initialization
instructions. Iterate reuses the available builder or binds a new session of
the original Agent to the existing project. It checks account and agent
availability, exclusive resources, directory identity and the session binding
before admission. Missing code or conflicting ownership stops the request.
An absent entrypoint can be repaired in place.

Each Iterate prompt supplies the current request and host conventions.
The agent checks source and optional non-sensitive project notes even when
all previous build sessions have been removed. Preserve existing data,
bindings and unrelated work. Use only a working tree rooted at the actual
project. Existing unversioned projects need explicit permission to initialize.
Commit only verified, separable changes locally. A Git failure preserves the
work and index and does not repeat the build. Report checks, omissions and the
commit or reason for skipping it. These are instructions to the builder.
The host never reconstructs a project from conversation history.

The brief directs new App clients to the authenticated host-provided
`agent/client.js` module and its original-request recovery contract. It supplies
the client entry points so each App can avoid implementing its own SSE or
retry logic; installed applications are not rewritten. The API, timeout receipt
and client behavior live in [App Agent access](app-agent-access.md).

The application view provides reload/open/archive controls, backend status,
application conversations and an Iterate popover with the development-session
link. The iframe does not replace ordinary chat state; chat remains mounted
while another main view is selected. Application and session list updates use
the [shared business reconciliation contract](frontend-list-reconciliation.md).
Application creation freezes the complete editing form through the POST and
its confirmation. If the status of a known ID remains unconfirmed, the form
offers a read of that ID. When the POST outcome is unknown and no ID is
available, the form asks the user to check the Applications list before
trying again. Cancel and navigation remain available. Iterate Enter
respects native IME composition before submission, draft clearing or closing.
The shared [keyboard and view ownership](frontend-interaction-state.md#前台键盘归属)
contract also keeps its Escape from interrupting a hidden chat.

<a id="8-verification-and-limits"></a>
## Verification and limits

Code: [ApplicationManager](../../server/applications.py),
[routes](../../server/routers/applications.py),
[ApplicationView](../../web/src/components/ApplicationView.tsx).
Regression entry points include `tests/test_applications.py`,
`tests/test_app_backend_capacity.py`, `tests/test_app_agent.py` and
`web/e2e/applications.spec.ts`. App/Wiki request-lifetime tests cover target
loss, capacity, effects, `202` handoff, failed cleanup, retirement before
replacement and weakref non-accumulation through public entry points,
controlled peers and real SQLite/files. These prove process-local offline
ownership, not provider auth, crash recovery or deployment; a `202`, UI label
or cancelled waiter is never a substitute for an effect/retirement receipt.

Public publishing, application version rollback and permanent closure of retained
development conversations are not part of this contract. Successful deletion
retires the original writers; a later human instruction in retained history can
create new work and recreate its directory.
