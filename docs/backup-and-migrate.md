# Backing up and moving a deployment

Choose the operation by what must survive. Use the actual configured
installation and referenced files; a source checkout or a guessed
`~/.octopus/` subtree is not a complete inventory.

| Operation | Retained scope | Supported workflow |
| --- | --- | --- |
| In-place format upgrade | Recovery snapshot of the changed storage, paired with the compatible prior release | [Publication handoff](local-wsl.md#发布中的存储迁移) and current-format verifier |
| Session transcript export | Original message rows, metadata, terminal and answer references | The transcript HTTP export; no submission table, provider store, credentials or new session-import capability |
| Account export/import | One account's durable configuration, files, Wiki and applications; new conversations on the target | The same Octopus build, an archive, and empty target data locations under the selected home layout |
| Complete backup/restore | All required installation data, including chats, schedules, native transcripts and referenced work trees | A consistent backup plus explicit verification of configuration, keys, machine bindings and restored execution state |

Account export/import is the provided migration interface. Complete-backup
restoration is a broader operator procedure; the account importer does not
restore excluded history or arbitrary historical formats. Architecture decisions
live in [the architecture overview](architecture.md#ownership-and-failure-boundaries);
format and publication rules live in [the storage contract](implemented/current-storage-format.md).
Installation admission, drain and original handoff receipts are defined in the
[installation lifecycle](implemented/installation-lifecycle.md); this guide
owns the ordered operator steps, rather than a second lifecycle contract.

`tests/test_codex_app_server_preservation.py` verifies these boundaries separately
through transcript HTTP, real account archives and a reopened consistent SQLite
backup with referenced native artifacts. It preserves root answers, helper
partial details, Question resolutions, unknown input and accepted-but-processing-
unconfirmed steer. A database-only snapshot proves database compatibility; full
restoration also requires the referenced files and the target's closed execution
state. Account transfer success cannot stand in for chat or full-backup evidence.

<a id="7-selected-account-export-and-import"></a>

## Account export and import

### Contents and exclusions

Each export collects resources actually owned by the selected account at that
point in time, including subsequently added agents, files, registered Wiki
content and applications. It does not use a fixed instance-specific file list.
The source still has to pass the existing full-database structure and
relationship checks. Agent configuration fields are checked for the selected
account's exported rows. A configuration error identifies the Agent and field.

| Content | Account archive behavior |
| --- | --- |
| Instance metrics | Preserve the validated path setting only. Exclude the database, its `-wal`, `-shm` and `-journal` files, and in-memory quota readings. |
| Account and agents | Preserve account ID, username, password verifier, required keys/DEK, agent configuration, ownership and credential associations |
| Pending Agent deletion | Preserve the original archived Agent row and its pending status with any remaining private tree and retirement evidence. Verify the included paths before publication. An explicit retry under the same Agent ID completes cleanup. |
| Unfinished application deletion | Preserve its phase, original keep-files choice and failure, and collect the remaining code/data. Only `files` with `keep_files=false` permits an already removed code directory; other missing code remains an error. Runtime stays excluded. A retained build status does not resume a writer or block transfer once live writes are retired. Excluded session/BG/delegation history does not restore execution authority. The imported app remains closed; opening the account neither runs it nor resumes file removal. Explicit retry continues the remaining phase. |
| Account files | Preserve private agent memory and the same account's `agents/shared-memory/`, ordinary workspace files, attachments, research materials, application code/configuration and `.data`; reinstall rebuildable `.runtime` dependencies |
| Wiki | Preserve registered vault content, sources/proofs, content history, business identities, job payloads (including optional command notes), and the durable facts needed for query and maintenance, including a registered external vault within the supported home layout |
| API configuration | Preserve account-stored endpoints/keys and saved credential associations |
| Connector installations | Preserve the account's installation IDs, metadata, current encrypted grants and Agent enablement links, together with referenced custom definitions and associated database-stored OAuth clients. Reconnect updates those existing records. |
| Chats and native continuity | Exclude old sessions/messages, input receipts and native input evidence, native transcripts/resume state, BG/delegation execution history with diagnostics and BG summaries, and extra external/fork work trees collected solely for old conversations; ordinary files already inside the account's included roots remain included |
| Schedules and execution | Exclude recurring and one-shot definitions, enablement, pending triggers, active, completed and unconfirmed fire snapshots, original withdrawal evidence, and live process, PID, socket and lease state. Account import has no schedule activation step. |
| Login state | Exclude model CLI subscription tokens, refresh tokens and authentication caches wherever stored; target credentials require reauthorization. Octopus account password/key material remains included; sign in again on the target |
| Browser text drafts | Current-tab `sessionStorage` text is browser-local and excluded from account archives and server backups. Import does not collect or restore it; [draft recovery](implemented/input-reliability.md#browser-application-text-drafts) grants no submission or execution authority. |
| Browser restoration identities | Unresolved archived-session operation IDs and service generations in current-tab `sessionStorage` are excluded from account archives and server backups. They contain no token or text and are not collected or restored on import. Server restoration records last only for their service generation; [original-operation confirmation](implemented/frontend-session-observation.md#归档恢复的原操作确认) requires sealing or actual writer-retirement proof, not copying a browser record to a new installation. |
| Host network entry | Host-level tunnel binaries, systemd units and proxy settings outside account roots are not account resources. Reinstall them separately; importing an account does not open a public tunnel |

The archive manifest and generated import environment carry only the restore
paths and account runtime settings in `PATH_SETTINGS` and `_PORTABLE_SETTINGS`.
Import rejects other manifest configuration keys and validates the transferred
settings independently of the import process's environment. [Account migration allowlist](../server/portability.py)

Account export omits the source installation's selected dotenv files and managed
service environment even when they are stored within an included root. If a
selected dotenv was replaced after settings loaded, export excludes links to
both files. Ordinary account and application dotenv files still follow the
account file rules.
Keep the source database and master key file separate from installation dotenv
files so each can be collected under its own rules.

Configure installation settings on the target, including host and port, CORS,
the public URL and tunnel, CLI binaries, setup proof, and Gmail or GitHub OAuth
client environment values. For account decryption, use the restored key file.
Any target master key override must match that file.

Account export identifies managed entries under the account's `fork/` by
their creation marker. Conversation-only copies are excluded. Registered
business material, such as a Wiki vault, retains its subtree and the parent
directories needed for restoration. The owning importer rebinds that
material. If a retirement slot may contain unrelated files, the export
reports the unresolved slot and stops.

Knowledge history and source/effect evidence are not executable work and must
not be discarded as a cache. Exclusion from an archive does not delete or
reconfigure source chats, tasks, logins or files.

Antigravity Agent settings travel with the account. The archive excludes
`sessions`, `messages` and `client_submissions`, including their ACP and Ticket
facts. The import verifier rejects archives containing rows from these tables.
The host `~/.gemini` directory and its resolved location are excluded from
account collection, including links to that location. The managed service
keeps its registered paths and ownership files outside the Antigravity home.
Setup checks the derived lock, marker, profile, environment and unit paths,
including when the Antigravity home is a link to a location yet to be created.
The check retains the intermediate names visited while following links,
including a missing component traversed before `..`.
Setup, account transfer and managed Wiki reject a route that traverses an
existing non-directory component. Setup also rejects Claude or Codex provider
homes that contain the Antigravity home.
Setup and live Wiki registration check the resolved paths of both vault content
and ledger state before creating registration files or claiming ownership.
The managed Wiki rejects writable roots that overlap the login directory or
contain an intermediate component. Wiki opens the registration lock with symlink
following disabled so a redirected lock cannot create a file outside its state.
Export checks the archive destination and offline lock before pausing the source.
Import checks the archive inventory, rebound settings, workspace grants and
derived import control files against the target Antigravity home. It rejects
archive files or links that would obstruct or redirect a path to that home.
Ordinary parent directories on that path can be restored.
Workspace grants include external directories excluded from the archive. An
imported Agent uses the target service account's own `agy` login.

Pending Connector OAuth logins, including their original Reconnect target, are
process-local. Agent-binding reservations and receipts also live in the
original process. Restoring committed installation records preserves saved
relationships and grants. Provider access and new writes are established on
the target through the [Connector lifecycle](implemented/connectors.md#oauth-and-lifecycle).

Current archives contain main format 20 and Wiki format 17. GitHub
installations preserve their canonical numeric identity, display label, original
installation ID, encrypted grant and Agent links through export/import.
A pending [GitHub rotation](implemented/connectors.md#github-token-rotation)
remains blocked on the destination, including after restart. The
importer rejects an older main marker before creating the target; it does not
convert `login:id` keys or restore pending OAuth work. A historical installation
must first complete its authorized source-side publication handoff under the
[storage contract](implemented/current-storage-format.md#publication-boundary).

The Wiki archive preserves the registered reader protocol and per-occurrence
source confirmations. A vault with a saved maintenance command note requires a
reader supporting at least registration configuration version 3. Managed
source ownership requires version 4. Historical restores and ordinary
creations using file-effect receipts require version 5 from preparation.
Settled receipts remain in the transferred ledger with their original change,
intent and effect evidence. Prepared writes and unsettled application file
changes block transfer. Preserve the original application journal and use
the [offline procedure](local-wsl.md#review-wiki-delete).
Keep the original marker when
restoring or moving the vault. Import changes the registration generation, invalidating
old `text_revision` continuations. Confirmations retain their binding, original
revision and extraction rules across that change. See the
[reader requirements](implemented/current-storage-format.md#publication-boundary).

A full installation backup retains ACP input groups and their coverage
evidence. Account export excludes those execution records. Verify the
reader on a restored copy before rollback, including any saved
`configuration_covered` records.

Wiki source stability, archive byte integrity and restored local projections
are checked separately. A PDF with `revision_kind=stat` is an excluded body
whose source revision represents mtime and size; it is compared with those
source attributes, not a byte hash. It cannot detect an edit preserving both
attributes. Text revisions retain byte comparison, including the existing
exception for a reconciled oversized original with no accepted current revision.
Arbitrary stat metadata cannot exempt a text original from byte checks.

The manifest independently hashes every original, including large PDFs and
oversized text, using bounded streaming reads. Import verifies those bytes
before creating target data. It then preserves vault/document identities,
history and operation receipts, rebinds local file keys, and invalidates document
signatures and index checked time. First Store preparation rebuilds projections
against restored attributes before ordinary reads; new mtimes do not rewrite
historical revisions or receipts. Both `.pdf` and `.PDF` remain excluded from
body processing; Markdown remains searchable. The real account round-trips in
`tests/test_wiki_account_portability.py` cover those boundaries, original damage,
bounded read/readinto, oversized-text retention and receipt associations.

Legacy reports, evidence and failure files under the account tree travel
as ordinary files. Import restores no job, chat or execution authority.
A complete installation backup must also include any custom report root,
links and ownership markers outside the account tree. Keep these with the
matching source database and its [recovery point](implemented/current-storage-format.md#publication-boundary).

### Record and artifact restoration boundaries

The following facts belong to the existing records and roots above; none adds
a separate collection root. Account archives exclude chat/execution history.
A complete backup must preserve consistent records **and** their referenced
files after writers retire. Restoring facts never restores live callbacks,
leases, waiters, threads, writers or permission to replay an operation.

| Resource | Account transfer | Complete backup and restoration conditions |
| --- | --- | --- |
| Agent context revisions | Preserve settings; rebuild each target `context_settings_revision` as 0. Exclude session `context_state`. | Preserve both fields and original binding/revision relationships. See [context storage](implemented/current-storage-format.md#complete-record-projections). |
| Agent deletion responsibility | Preserve the pending Agent and its recorded private paths. | Keep the original row, remaining private directory and any retirement receipt together. An already absent directory can be settled by retry. See [Agent hard deletion](implemented/agent-refactor.md#creation-names-and-lifecycle). |
| Compact payload and native effect evidence | Exclude with chats, including ACP compaction observations. | Preserve Codex ACK/root evidence, Claude command UUID and local-command disposition, and Antigravity's matched request return and ordered compaction patches. Restore their original message and native source associations. Maintenance effects, request outcomes and observation summaries retain their separate meanings. Restored compact records grant no replay authority. |
| `messages.git_ignored_baseline` | Exclude with chats. | Retain raw nullable versioned JSON with original message, HEAD and clean observation. Missing evidence stays missing; restoration grants no file-revert permission. See [safe rewind](implemented/session-rewind.md). |
| Structured Question resolution | Exclude with chats. | Retain original form, question, source, answer and close-reason associations, including ACP schema, typed choice and separate reply evidence. Verification checks a retained ACP choice against its original schema when present. A restored transcript has no active native reply authority. |
| Original-work interaction policy | Exclude chat/execution and schedule context; retain existing Wiki ledger facts. | Preserve human/unattended policy, question wait mode/answer target/MCP call and `needs_input` closure with their records. Missing legacy policy stays unknown. Do not resume fires or missing-decision work. |
| Delegation round and return processing | Exclude with chats, including admission evidence on the original parent input and caller evidence on accepted child inputs. | Preserve the formal review's ticket binding, outstanding child `work_id` references, successful candidate request, submissions, carriers and terminals. Retain original parent admission evidence after child deletion and verify it against any surviving child input and same-round caller evidence, including conflicts preserved on the original child input when a follow-up replaces its snapshot. See [delegation storage](implemented/current-storage-format.md#json-facts-and-unknown-values). The latest request does not prove return consumption or seal an unfinished round. Derived credential/grant comparison evidence is not a persistent revision resource. |
| Device-login staging and publication | Exclude model subscription authorization; completed credential metadata follows the existing account rules. | Staging, reservations, commit/cleanup tasks and deletion proofs are process-local. Require retired writers and matching DB/provider-home files. Uncommitted staging or uncertain cross-file/DB publication cannot restore a login. See [credential publication](implemented/harness-credential-reauth.md#codex-device-operation-ownership). |
| Native work messages and result references | Exclude with chats. | Retain original request, attempt, provider and seq associations, work observations, command audit references, tool patches, final answer references and versioned ACP reply evidence in the original message rows. Full inspection checks ownership, references and reply dispositions before restore. Reply eligibility and the card cache are live resources. See [current storage format](implemented/current-storage-format.md#json-facts-and-unknown-values). |
| Message relations and schedule fires | Exclude message relations, input and terminal history, and rows for existing schedule execution. | Preserve original rows, the verified relation projection and each schedule's separate active and completed facts. Legacy trigger times and links stay unverified. Chat export carries message facts, and typed import and fork build their own projections from their installed rows. |
| Antigravity resume exit evidence | Exclude `tool_input.acp_resume_exit` and its original submission with chat history. | Retain the original terminal, its attempt context, the bound submissions and matching native history. Use the original execution to find the opening and its steers before verifying the saved write list and tail. A retirement observation can survive an incomplete input recording. A copied transcript can retain the exit without its original inputs. The installed native history still needs matching original input evidence for tool authorization. See [Antigravity history recovery](implemented/input-reliability.md#antigravity-history-recovery). |
| Antigravity group history installation | Verify the source records and exclude them with chats. | Retain `payload.acp_history_installation` with the original opening and members. Verify its attempt, root, connection, RPCs and position. Preserve the redacted user-message observation in copied history and typed chat export, and preserve the unverified request list in fork and handoff records. A missing installation observation leaves the member unknown. See [ACP group history installation](implemented/input-reliability.md#acp-group-history-installation). |
| Same-directory conversation handoff | Exclude the destination binding, prefill and client receipts with chats. | Keep the source revision, destination metadata and original submission or closure receipt together. Validate the binding and recheck the source, authority and writer retirement before an outstanding first write. See [conversation handoff](implemented/input-reliability.md#same-directory-conversation-handoff). |
| Native tool/image metadata | Exclude message metadata with chats; ordinary files follow included-root rules. | Retain `tool_input.native_item` status/failure/hook/image metadata and actual referenced image files. Inline image bytes are not stored; ID/hash/size cannot reconstruct an image. `savedPath` has no historical snapshot guarantee. See [native images](implemented/codex-backend.md#native-generated-images). |
| Antigravity file progress | Exclude `tool_progress` with chats. Ordinary files follow included-root rules. | Verify that the saved progress rows retain their tool, request and attempt identities and observed paths alongside the original tool calls. Restored progress supplies rewind disclosure only. See [ACP file evidence](implemented/session-rewind.md#the-one-revert-we-offer-file-edits-via-git). |
| App Server input evidence | Exclude `client_submissions` with chats. | Preserve original input/attempt/RPC/thread/turn associations and matching provider history. Unknown acceptance and preparation changes stay unknown; saved terminals do not establish consumption. Missing native history remains a resume failure. |
| Ticket handoff | Exclude with chats and task history. | Preserve batch registration and marked returns with the human input. Preserve original receipt, replay boundary, exact human scope, source task position and matching native history. For Antigravity also preserve `handoff_intent`, `handoff_start`, `ticket_instruction_intent`, `settled_ticket_limit_instruction_id` and the terminal's `ticket_supplement` status and `ticket_supplement_receipt`. Check the bound request and attempt, settlement and exact limit selection as described in the [storage contract](implemented/current-storage-format.md#json-facts-and-unknown-values). Verify `return_handoff_parent` against the successful, natively accepted opening. Preserve `ticket_batch_progress_only` with its confirmed adoption binding and legacy answered progress IDs with their steer records. An adopted update without the progress flag remains a supplement. Check pending or uncertain work under the [original ID](implemented/input-reliability.md#ticket-handoffs). |
| Fork creation and copied history | Exclude fork message/session records and work trees collected solely for excluded conversations. | Preserve `copied_input`, copied terminal keys, native creation checkpoints, selected native home and copied cwd while recovery depends on them. For a copied Antigravity supplement result, retain `ticket_supplement_receipt` with its terminal and verify the settlement against the fork's own terminal binding and copied carrier. Unknown creation stays unknown. Cleanup requires saved actual artifact identity and confirmed non-executing retirement; an ACK, preallocated hint or current transport cannot substitute. |
| Rewind file revert | Exclude with chats. | Preserve the [fork phase](implemented/current-storage-format.md#current-field-representations), copied history and all recorded evidence, including Git results, stash identity, worktree path and bindings, App directory and role, and original writer scope. Relocation cannot prove writer exit for `reverting`. Preserve confirmed retirement for `retired`. On restart, `pending` can only become `refused`. A refused fork stays hidden with its result and history intact. Never repeat Git file operations during [rewind recovery](implemented/session-rewind.md#crash-recovery). |
| Fork-owned copy directory | Same session-JSON exclusion. | Keep the initializing row, `fork_metadata.owned_copy_dir` receipt and referenced independent directory while recovery depends on them. Missing/mismatched proof preserves the directory; relocation does not grant cleanup rights. Restore does not recreate the copy thread. See [fork recovery](implemented/session-fork.md#crash-safety--limits). |

### Instance metrics and account transfer

Check the [metrics layout](implemented/current-storage-format.md#instance-metrics)
even if the running service has disabled collection. An older configuration
can still allow chat while preventing transfer. Resolve overlapping business
roots, aliases and uncertain ownership before exporting. Keep any old store
with the source installation. A configuration change does not copy or erase it.

Reserve all four metrics names on the destination. Import requires them to
be absent at preflight and again under the installation lock before publication.
It cannot reuse or clear an existing database or sidecar. Even when the account
ID is preserved, personal history begins at local enablement. The target
revalidates subscription sources against its own logins.

### Prepare and export

Wiki document resource refusal does not make the original file disposable.
Archives retain oversized originals, historical blobs and identity/source facts.
Verification may accept an explicitly marked `document_too_large` projection with
an old or empty revision; the archive manifest still verifies the actual file
bytes independently. Unmarked content mismatches, identity conflicts and pending
write evidence retain their existing checks. Import does not reinterpret a stale
index as current evidence or truncate a blob to meet the
[document policy](implemented/wiki-development-summary.md#文档字节支持与资源拒绝).

Use the **same Octopus build** for both commands and retain it with the archive.
The archive fingerprints the installed Python implementation; a different
implementation is refused. The interface supports configured paths under one
home, with an optional home-prefix change on import. It rejects required roots
or symlink targets outside the supported set instead of silently omitting them.
An empty target means the selected Octopus data locations do not exist; unrelated
files elsewhere in the target home are permitted.

Each retained application's stored `app_dir` determines its actual code and
`.data` siblings. Collection preserves their content and the required leaf or
parent symlink entries. Directories needed only to reach a resource are included
without collecting unrelated descendants. The manifest declares which code and
data are present and where each resolves. Runtime entries and their resolved
targets are excluded. If a runtime exclusion overlaps required code or data, or
removes a required link or traversal directory, export reports the conflicting
applications and paths and refuses to publish a partial archive.

Before snapshotting away session history, export checks the source account's
active inputs, delegated and background work and [writer exit evidence](implemented/installation-lifecycle.md#启动与就绪)
under the offline lock. Resolve uncertain writers on the source first. If the
installation holds a managed exit proof awaiting an application receipt, restart
the source under the matching service scope to finish recovery. Export does not
publish deferred receipts or carry source service scopes to the target. Ordinary
apps still marked `building` require source recovery even after writers stop.
Unfinished deletions require the same exit proof and retain their phase.

A self-contained local `.git/` travels with the code, index, uncommitted
files and executable modes. Unversioned projects can also move. External
worktree pointers, shared object stores and source-host absolute paths do
not guarantee a standalone restore. Transfer does not follow Git configuration
to collect extra objects, run hooks, check out files or initialize a repository.

Import binds the final address but checks the actual staged code target with
its restored permissions and the [static visibility rules](implemented/applications.md#serving-the-app).
Missing required code stops publication. For ordinary apps a visible entrypoint
gives `ready`, a missing one gives a repairable `failed`. Only the copy receives
updated entrypoint and icon diagnostics. Without build sessions the latest
request is unknown. The destination publishes local writer coverage with the
database and excludes source runtime handles. No application scripts run.

Collection, resource exclusion checks and deletion share the application
resource interpretation. Stored paths retain `..` until real symlink traversal;
runtime exclusion includes its own content and access chain while preserving
ancestors still required by code or data. Deletion's policy remains separate:
after original writers retire it removes exclusive contents and owned links
inside the managed root, preserving other applications' access paths.

An unfinished deletion retains its phase and original `keep_files` choice on
transfer and does not restart execution or cleanup at import. If contents have
already been removed but a final unlink failed, their dangling owned chain is
excluded from the archive. Live traversal links, remaining durable resources
and deletion responsibility are preserved. Explicit retry on the imported
account continues remaining effects.

Locate the active source configuration using [local configuration](local-wsl.md#配置和数据).
Do not infer its database or provider paths from the development checkout, and
do not print secret environment-file values. Resolve pending writes affecting
the selected data with their existing owners before exporting; historical tasks
need not all have succeeded. The archive does not carry unfinished execution to
the target or synchronize changes made after the snapshot.

For a running managed source, supply its administrator account bearer through
a private file. This bearer is distinct from installation setup proof. The
command waits for natural idle, closes admission through the service owner,
stops the unit, and copies stable data under the installation lock. It restores
the source and confirms readiness before compressing the copy.
Export checks for an unfinished publication before pausing writers and again
under the installation lock. If a startup receipt appears during the pause,
export leaves it intact, unwinds the pause and creates no archive.
Only an explicit successful receipt for the original request authorizes stopping
the source; a missing status, another request's marker or partially closed gates
does not. Lost responses are confirmed against that same receipt. See the
[handoff contract](implemented/installation-lifecycle.md#领域事实与封口收据).

```bash
octopus export-account ACCOUNT_ID /private/account.zip \
  --home /home/source --token-file /private/admin-bearer --wait 1800
```

For a standalone source, its process owner must stop the service first. External
editors, sync tools and application writers also need to stop. Paired
`--pause-command` and `--resume-command` options can manage those writers; each
is a program with arguments parsed without a shell. Pause runs before managed
handoff so Wiki can receive final filesystem events. Resume runs after service
restoration, including on copy failure. Pause must return only after its writers
stop, and resume must handle a partial pause. Without hooks, the caller owns this
external-writer boundary.

If a handoff response is lost, only the matching request receipt confirms
ownership. A current `ready` response does not prove that a delayed POST was
rejected. Unconfirmed cancellation reports `outcome is unknown`; inspect the
managed service before retrying. The exporter does not restart another request's
owner.

The archive contains the master key and account secrets. It is created with mode
0600 and needs protected storage and transfer; ZIP compression is not encryption.
Once a complete archive exists, import does not require the source to be online
or remain stopped.

### Import and verify

```bash
octopus import-account /private/account.zip --home /home/target
```

Import bounds the ZIP directory, manifest and expanded size and budgets space
for journal and rebinding writes. It checks the build and empty target paths, then
streams members into private staging, checking the actual end of each stream,
size and hash. Keep staging and destinations on one mount. Linux inotify must
have enough watches to verify the objects through publication. The importer
checks the key, rebinds defined account paths and current Wiki
registration/file identities (including validating and rebinding
`wiki_path_reservations.path_key` to the target vault root while preserving Wiki
format 17 and its immutability trigger), and verifies the entire staged primary
database before publishing under the installation lock. On export, held under
the offline lock, temporary Wiki locks (`observer.lock`, `vault.lock`,
`config.lock`) are always excluded; an unregistered account Wiki directory that
contains only lock files may be exported cleanly, while an unregistered ledger
(`index.sqlite3`) or SQLite sidecar (`-wal`, `-shm`, `-journal`) blocks export
without modifying source files so registration can be verified or completed
first. Manifest `wiki` may only be `null` or a non-empty object matching the
packaged `config.json`.

When walking the source, export skips application `.runtime` directories
and their resolved targets. They can stay in place. If a required resource
such as a declared Wiki vault lies inside an excluded directory, export
fails instead of omitting that resource. A vault under another account also
fails ownership checks. Both failures preserve the source and publish no archive.

Before compression, export checks the proposed archive against the same
ownership rules that import applies to incoming archives. Allowed publication
roots and entries come from the verified account, primary database, master
key, application code and data, required access links and traversal directories,
and any declared Wiki vault. The checks reject over-broad roots and unrelated
files in traversal-only parents. Application code, data and Wiki vaults
may use custom locations outside the users directory. They cannot claim
that directory, an ancestor of it or another account's subtree. Application
access paths may traverse shared ancestors but must stay out of other
accounts. Export checks intermediate links and directories crossed by
`..` before flattening aliases, even if the final target is external.
Archive entries and symlink targets must
exclude installation markers (`.octopus-installation`), per-account `codex`,
primary database control files (`<db_path>.service.env`, `<db_path>.import.env`,
`<db_path>.importing`, `<db_path>.owner`), and application runtimes and their
resolved targets. Allowed shared ancestor links remain valid.

Wiki registration and ledger files are only allowed in the account's
declared state directory. Ordinary content files remain valid in overlapping
directories such as a vault at the default `wiki_dir`. Even without a Wiki
declaration, the archive cannot contain Wiki lock files or Wiki SQLite
sidecars (`-wal`, `-shm`, `-journal`). Import checks for sidecars in staging
before and after rebinding, and in both the account and default Wiki target
directories during preflight and again under the installation lock without
scanning unrelated target directories. Only a missing path counts as absent.
Inspection errors stop publication. Completed historical `filesystem_recoveries`
records retain their source `root` provenance and remain readable and
exportable by matching `vault_id`; unfinished recoveries still require an exact
current `root` match. The database must contain only
the declared account, allowed account relationships and permitted archive rows.
All retained Agent configurations must pass verification. Account archives
carry a standalone primary SQLite file. Import rejects recovery sidecars in the
archive or at the target database path. Path rebinding updates known system
fields within the existing authorization roots. Path strings in prompts,
knowledge and application code retain their original values.

Application addresses keep their original traversal order under the new home
prefix. Before publication, import validates each link, directory and `..` step
against the private archive inventory and requires every declared code or data
target to be among the resources that will be published. Import derives `.data`
and `.runtime` from the address it writes to SQLite. After all staging writes,
import checks that intentionally absent application resources will remain absent.
Ordinary target directories may supply parents, while any undeclared link or
content at the resource's destination blocks publication.

`<db_path>.import.env` contains the allowlisted configuration with mode 0600.
Supply any target installation settings separately. Start a standalone target
with `OCTOPUS_ENV_FILE` pointing at that file, or use the configuration with the
existing managed-service setup procedure. Then verify:

1. Sign in with the original account password; check the expected account and
   unchanged agent settings, private and shared memory, their relative links
   and ordinary files. Arbitrary absolute links inside Markdown are not rebased;
   use the account's project-location note to resolve a changed checkout path.
2. Check Wiki contents, sources, identities/history and normal query/maintenance
   access through the restored account's scoped tools.
3. Reinstall application runtime dependencies; verify retained code and `.data`
   through the application's normal read/write behavior.
4. Reauthorize excluded model CLI subscription credentials. Start a new
   conversation under a restored agent using its expected credential and verify
   access to memory/Wiki. An unrelated default login or plausible answer alone
   does not prove restoration. Old native thread continuity is not required.
5. Check the restored connector installations and Agent enablement. If OAuth
   reports that the connector needs setup, have a target administrator supply
   the client ID and secret in the service configuration or the connector's
   setup screen. To reauthorize an existing grant, reconnect the restored
   installation so it keeps its ID and Agent links.

Keep the source intact until verification completes. Export/import does not
perform source cleanup or authorize a production migration by itself.

### Interrupted import

Publication checks the original parent directories and staged identities
under the installation lock. On failure, rollback removes only verified
objects from this attempt. If ownership cannot be established, preserve the
staging tree, guard and remaining roots for inspection.

An interrupted publication leaves `<db_path>.importing`, which blocks startup
before keys or databases initialize. Preserve its inventory and diagnostics.
Verify and remove only this attempt's published roots and staging, then remove
the guard and retry into empty target data locations; imports are not resumable.

If publication completed but final guard removal/sync failed, the complete data
remains intact. Verify it before deciding to finish activation or clear that
attempt. Do not clear an unexplained guard or delete ownership markers merely to
make startup succeed. Cross-file publication is not one global transaction.

## Complete backup and restore

### Locate the durable state

| Resource | What to locate and preserve |
| --- | --- |
| Runtime database | Effective `Settings.db_path` / `OCTOPUS_DB_PATH` from the active service; the default relative `octopus.db` resolves against that process's working directory. Include all current accounts, messages, inputs, completion evidence, schedules and durable relations |
| Master key and configuration | Effective `OCTOPUS_MASTER_KEY` or `master_key_file`, plus actual configuration sources. The key unwraps account DEKs; passwords do not replace it |
| Account trees | Actual `users_root/<id>/` workspace, memory, attachments, research and application code/`.data`; retain referenced older/global files and unknown ownership until classified |
| Referenced working copies | External projects, fork copies, untracked files and archived-session directories that must remain usable. Preserve copy creation markers (filesystem extended attributes) with the saved files and matching database receipts. A session row or transcript cannot regenerate later file edits |
| Provider state | The selected credential's effective Codex home or used Claude configuration, with transcripts/indexes and necessary login state; host defaults may be unrelated |
| Wiki | Every actual vault, registration/configuration, state directory, `index.sqlite3`, history/blobs and pending-effect evidence; roots may lie outside the Octopus directory |
| Service ownership | Active service profile and resource bindings as evidence for restoration; target bindings must be verified or explicitly reconstructed |
| Host network entry | Inventory separately managed tunnel units and private proxy settings outside the account tree. On this WSL installation, preserve or reconstruct `~/.config/systemd/user/octopus-tunnel.service` and `~/.config/octopus-tunnel/proxy.env` (0600); reinstall the verified `~/.local/bin/cloudflared` binary using [local instructions](local-wsl.md#手机公网入口). Live processes and temporary public URLs are not restored |

`index.sqlite3` includes durable identities, source bindings, grants, jobs and
filesystem-event records; its name does not make it disposable. Application
build history does not replace generated files. Archiving retains session data
and a directory reference, not a filesystem snapshot.

Classify dependencies, caches, metrics, transient prompts and diagnostics before
excluding them. Inventory real roots and integrity digests, deduplicate nested
roots, and identify symlinks with their required targets. Do not blindly follow
links outside the chosen set or treat a directory name as proof of disposability.

### Take a consistent copy

For a complete cold backup, stop the source service and relevant external
writers, confirm they exited, then copy the stable inventory. Preserve source
files and verify the resulting database and file inventory.

Never copy only a live SQLite main file. Either preserve a consistent stopped
DB/WAL set or use SQLite's backup API for a self-contained database snapshot.
Do not delete WAL because the main file exists. A database snapshot alone does
not synchronize Wiki, application state, work trees or provider files.

Verify the effective master key can unwrap saved DEKs **without creating a new
key**. `crypto.master_key()` may create one when absent and is not a read-only
backup check. Use the read-only publication verifier for retained current
storage; normal initialization can start writers or projection repair. It does
not convert historical formats. Keep keys out of logs and Git.

The existing complete Octopus backup preserves Antigravity chats, input
proof and Ticket facts in the primary database. Unconfirmed input stays
unconfirmed after restore. These records provide no authority to rerun a
prompt, execute a pending intent or reopen a previous process. Antigravity
resume depends on the target host's existing matching native history. If the
host cannot open the saved session ID, Octopus reports the resume error before
sending business input.

Retain the compatible release or the source revision, locked dependencies and
served assets needed to reconstruct it. Resolve the effective Antigravity
`.gemini` path when saved sessions depend on it. Verify archived Wiki ledgers
with their saved WAL and registration. An isolated restore with the compatible
release verifies history, message detail, provider artifacts and account
configuration.

### Resolve target bindings and restore

A changed username, home or filesystem can affect account `extra_roots`, native
provider path indexes, Wiki roots/event inboxes, device/inode identities and
service ownership. Identical path strings do not prove identical filesystem
identity. Renaming Claude project slugs or editing `sessions.working_dir` alone
is not a complete restore; current Wiki registration rejects changing an existing
root. Do not bypass checks by deleting markers or rebuilding the Wiki database.

A file-by-file restore can preserve bytes and extended attributes while
changing directory identities. Fork recovery treats a changed binding as
unconfirmed and preserves the available files and evidence. Review the
[full-copy recovery rules](implemented/session-fork.md#4-crash-safety--limits)
when verifying a restored installation.

1. Select compatible code and an empty target. Verify the inventory, required
   roots and master key before creating state. Prepare configuration and explicit
   machine bindings without admitting sessions, observers or schedulers.
2. Keep service, application and external writers stopped after binding. From
   the candidate revision, call `server.storage_verification.verify_storage`
   with the target's effective `server.config.Settings`, using the target
   service account, working directory and configuration sources. It checks the
   restored primary database and registered global and account Wiki ledgers,
   including their committed WAL. An absent registration is allowed. A damaged
   registration, missing ledger or incompatible binding stops verification. See
   [the storage publication contract](implemented/current-storage-format.md#publication-boundary).
3. Separately compare the restored file inventory and digests, verify that the
   retained key can unwrap account keys, and check external paths, symlink
   targets, extended attributes, directory identities and ownership bindings.
   Keep the target stopped while any required check fails. If the storage
   verifier reports a damaged Agent, preserve a consistent backup, correct the
   field under offline ownership, retain the Agent ID and references, and
   rerun the verifier on the repaired target.
4. Preserve unresolved input/effect evidence and let its current owners handle
   recovery. A stopped process does not establish business success. Do not replay
   completed inputs, delegation returns or one-shot schedules.
5. Establish an explicit activation rule for restored automatic producers. Source
   and target schedulers must not run the same restored work concurrently. An
   incomplete restore stays identifiable and closed to business. Preserve this
   installation's manual tunnel policy: no startup enablement or automatic
   restart; only an explicit user request authorizes opening its public entry.
6. Check accounts, permissions, memory, attachments, fork/external files,
   application state and Wiki identities/history. HTTP health or a loaded page
   is only readiness evidence.
7. Where native continuity is required, use an isolated validation installation
   to continue a known session with its expected credential, native identity and
   scoped data access. Reauthentication does not restore missing transcripts;
   expired credentials can independently need reauthorization. This local
   installation validates Codex; used Claude data still needs preservation.

Restoring a compatible complete backup is distinct from rolling an upgraded
installation back over subsequent user changes. Follow the current storage
contract for forward repair and release handoff. Source deletion remains a
separate decision after verified recovery.

## Maintaining the migration interface

Every feature adding persistent types, relationships, roots or formats must
maintain account selection, exclusions and restoration in the same change. The
owning modules and acceptance boundary are in
[the storage development contract](implemented/current-storage-format.md#账户搬迁的开发约定).
Verify new semantics with an isolated round trip, including growth between
exports when collection changes. This supports matching-version archives,
not arbitrary old-package upgrades, hot migration, multi-root mapping or
cross-machine execution recovery.
