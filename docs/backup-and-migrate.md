# Backing up and moving a deployment

| What must survive? | Use |
| --- | --- |
| One account's settings, files, Wiki and apps, with fresh conversations | [Account export and import](#account-export-and-import) |
| Chats, schedules, native history or the entire installation | [Complete backup and restore](#complete-backup-and-restore) |
| Message rows, metadata and answer references for inspection | `GET /api/sessions/{session_id}/transcript-export` returns JSONL. It omits the submission table, credentials and provider files. |
| An in-place format change | [Publication handoff](local-wsl.md#发布中的存储迁移). Pair the affected storage snapshot with its compatible release. |

**Protect the copy.** Both an account ZIP and a complete backup contain secrets,
including the master key. ZIP compression provides no encryption. Use private
storage and secure transfer. Keep secrets out of logs and Git. Keep the source
intact until recovery is verified. Deleting it requires a separate decision.

<a id="7-selected-account-export-and-import"></a>

## Account export and import

Use the **same Octopus build** at both ends and keep it with the archive.
Import checks the installed Python code fingerprint. It supports one home layout
with an optional change of home prefix. It cannot merge accounts into an existing
database, upgrade old formats or synchronize later edits. Check the
[archive contents](#contents-and-exclusions) before choosing this route.

### Prepare and export

1. Use the active installation's [configuration](local-wsl.md#配置和数据),
   original account ID and a **new** archive path outside all exported roots.
   The configuration selects the database. All workspace grants (`extra_roots`)
   must fall under `--home`. A grant alone does not include the project's files.
   Keep the database and master key separate from installation dotenv files.
2. Settle pending writes to the selected data on the source, including inputs,
   delegated and background work, [Wiki changes](#contents-and-exclusions) and
   [application writers](implemented/installation-lifecycle.md#启动与就绪).
   An ordinary app still marked `building` needs recovery even after exit.
   If an app receipt is pending after managed exit, let the matching source
   service finish recovery. Preserve any unfinished publication receipt.
3. Stop external writers such as editors, sync tools and app processes. Alternatively,
   pass both `--pause-command` and `--resume-command`. The CLI runs each without a
   shell. Pause must finish draining before service handoff. Resume runs on
   failure too and must tolerate a partial pause.
4. Stop a standalone service yourself. For a running managed service, supply its
   administrator bearer in a private file, separate from installation setup proof.
   Omit `--token-file` for a stopped source.

```bash
octopus export-account ACCOUNT_ID /private/account.zip \
  --home /home/source --token-file /private/admin-bearer --wait 1800
```

For a running managed source, export waits for idle and a successful
[handoff receipt](implemented/installation-lifecycle.md#领域事实与封口收据) for this
request before stopping the unit. It copies under the installation lock and
restores service before compression. If handoff is uncertain or restart fails,
inspect the original request and service before retrying. A ready response
cannot rule out a delayed handoff.

Transfer the completed ZIP (mode `0600`). Import works independently of the source.

### Import and verify

- **Empty destinations.** Selected data paths must be absent. Even an empty
  directory counts as occupied. The home can contain unrelated files. Use
  real directories for the home and existing destination parents.
- **Leftover files.** Check [metrics paths](#instance-metrics-and-account-transfer)
  and SQLite sidecars at the main, account Wiki and default Wiki destinations.
  Resolve conflicts before proceeding.
- **Staging.** Use one mount for staging and destinations. Allow space for
  extraction, journals and rebinding, plus enough Linux inotify watches.

```bash
octopus import-account /private/account.zip --home /home/target
```

Import checks the inventory, file sizes and hashes, account ownership, keys,
databases and resource paths in private staging. It rechecks destinations under
the installation lock before publishing. If interrupted, [inspect the guard](#interrupted-import).

1. Use the returned `<db_path>.import.env` (mode `0600`) as `OCTOPUS_ENV_FILE`
   for standalone startup or apply it through [managed setup](local-wsl.md#服务管理).
   Configure host, port, CORS, public URL, CLI paths, setup proof and provider
   client settings locally. Any master key override must match the imported file.
2. Sign in with the original password. Check the account, Agent settings,
   private and shared memory, links, workspace and attachments. Import rebinds
   known system paths only. Review absolute paths in prompts, notes and code,
   and supply any external projects referenced by workspace grants.
3. Check Wiki documents, sources, identities, history and scoped access.
   Reinstall app runtime dependencies and check normal reads and writes to
   `.data`. Import runs no app scripts. Missing required code blocks import.
   An ordinary app with code but no visible entrypoint is marked `failed`
   and can be repaired.
4. Reauthorize model CLI subscriptions. Start a new conversation with the
   expected Agent and credential and check its actual memory and Wiki access.
   Verify connector IDs and Agent links. Supply missing OAuth client settings
   and [reconnect the existing installation](implemented/connectors.md#oauth-and-lifecycle)
   if needed.

### Interrupted import

`<db_path>.importing` blocks startup. Keep the guard, staging tree, inventory
and diagnostics until you establish which objects belong to this attempt.

- **Partial publication.** Rollback can remove only verified objects. If cleanup
  was incomplete, verify ownership before removing this attempt's published
  roots, environment file and staging. Remove the guard last and retry with
  empty destinations. Import cannot resume.
- **Publication finished but cleanup or sync failed.** Preserve the complete
  data. Verify it before deciding whether to finish activation or clear this attempt.
- **Uncertain ownership or completion.** Keep the target stopped. Never delete
  unexplained guards or ownership markers to force startup.

### Contents and exclusions

Export selects resources owned at snapshot time. It checks the full source
database's structure and relationships and the selected account's Agent settings.
Import validates the entire staged database against the [account rules](../server/db/portability.py).

| Resource | Included | Excluded or reset |
| --- | --- | --- |
| Account and Agents | ID, username, password verifier, wrapped account key, Agent settings, credential links, API endpoints and keys, notifier settings | Login sessions, invites and model CLI subscription tokens or caches. Agent context revisions restart at zero. Antigravity uses the target service account's login. |
| Connectors | Installation IDs, encrypted grants, linked Agents, referenced definitions and database OAuth clients | Pending logins and reservations. A [pending GitHub rotation](implemented/connectors.md#github-token-rotation) stays blocked. |
| Files and apps | Private and shared memory, workspace, attachments, research, app code, configuration, `.data`, self-contained `.git/` and uncommitted edits | Rebuildable `.runtime`, external Git objects and conversation-only managed fork copies. Registered resources within those copies still travel. |
| Wiki | Registered vault, ledger, sources, proofs, history, blobs, job records and receipts | Temporary locks and delivery to excluded conversations. Local file identities and indexes are refreshed. |
| Chat and automation | Ordinary files in included roots only | Sessions, messages, receipts, provider transcripts, BG and delegation history, schedules, triggers and execution state |
| Installation | Restored key file and [allowlisted paths and runtime settings](../server/portability.py) | Installation dotenv and service environment, host network setup and provider homes. Ordinary app and account dotenv files can contain secrets and travel with their files. |

**Paths.** Custom app and vault roots may lie outside the account directory
within the supported home. They cannot claim the users directory or its
ancestors. Required links and intermediate directories must
resolve without crossing another account or an excluded resource, even through
`..`. Keep the host `~/.gemini`, its resolved location and access path clear.
An unresolved fork retirement slot or a runtime overlapping required data
blocks export. Back up external Git worktrees and shared object stores separately.

**Excluded archive paths.** Import checks each entry's path and, for a
symlink, its target too. It rejects either path if any component is
`.octopus-installation` or if the path falls at or below the account's
`codex/` directory, an app runtime, the installation writer runtime or the
[metrics files](#instance-metrics-and-account-transfer). The same exclusion
applies to the main database's SQLite sidecars and control files
(`<db_path>.service.env`, `<db_path>.import.env`, `<db_path>.importing`
and `<db_path>.owner`).

**Pending deletion.** The original [Agent](implemented/agent-refactor.md#creation-names-and-lifecycle)
or [app](implemented/applications.md#deletion-and-retry), remaining files and
deletion responsibility travel together. Cleanup requires explicit retry.
Only an app in the `files` phase with `keep_files=false` may already lack its
code directory. Pending apps stay closed and retain the original choice.

**Wiki.** Settle pending jobs, file events, prepared writes and recovery on
the source. Preserve the [application journal](local-wsl.md#review-wiki-delete).
An unregistered ledger or sidecar blocks export. Verify registration instead
of deleting it. Keep the [reader marker](implemented/current-storage-format.md#publication-boundary).
Rebinding invalidates old `text_revision` continuations but preserves historical
confirmations and receipts.

Import checks Wiki state directories in both the archive and staging, even
without a Wiki declaration. It rejects `observer.lock`, `vault.lock`,
`config.lock` and `index.sqlite3` sidecars (`-wal`, `-shm`, `-journal`).
Of these directories, only the declared account Wiki state directory may
contain `config.json` or `index.sqlite3`.
With a declared Wiki, import repeats the staging checks after Wiki rebinding.
At the destination, import checks for sidecars beside the main database and
both the account and default Wiki databases during preflight and again under
the installation lock before publication.

The manifest hashes every original, including PDFs and [oversized documents](implemented/wiki-development-summary.md#文档字节支持与资源拒绝).
PDFs stay outside body indexing. A source revision based on size and mtime
cannot detect edits preserving both. Text uses byte checks except for a
reconciled `document_too_large` projection without an accepted current revision.

### Instance metrics and account transfer

Only the [metrics path setting](implemented/current-storage-format.md#instance-metrics)
travels. Check for overlaps even if collection is disabled. Leave source history
in place. The target metrics database and its `-wal`, `-shm` and `-journal`
names must all be free. Personal history starts at local enablement.

## Complete backup and restore

Use a consistent installation-wide copy for chat history or native continuity.
This is an operator procedure. `import-account` accepts only account archives.

### Locate the durable state

Inventory actual paths from the running service's configuration and working
directory. Record required link targets and ownership, deduplicate nested roots
and retain unclassified data until you know it is disposable.

| Preserve | Where to look |
| --- | --- |
| Database and keys | Effective `OCTOPUS_DB_PATH` (relative paths use the service cwd), `OCTOPUS_MASTER_KEY` or `master_key_file`, configuration sources and service profile. Passwords cannot replace the key. |
| Usage and diagnostics | To retain this history, include the separate database at `OCTOPUS_METRICS_DB_PATH` in the consistent copy. Verify it separately because `verify_storage` skips it. |
| Account and app files | All `users_root/<id>/` trees, custom app code and data, legacy or external roots, report directories, linked files and ownership markers |
| Working copies | External projects, archived-session paths, forks, untracked files and Git state. Preserve extended attributes including copy creation markers. |
| Wiki | Each actual vault, registration, state directory, `index.sqlite3`, blobs, history and pending effects. The ledger contains durable identities, grants and jobs. |
| Native sessions | Effective Codex homes, Claude configuration and resolved Antigravity `.gemini` as used. Include transcripts, indexes and required credential files. |
| Deployment | Compatible release or revision, locked dependencies and served assets. Record service bindings and separately managed [tunnel and proxy settings](local-wsl.md#手机公网入口). |

### Take a consistent copy

1. Stop the service and external writers, prevent restarts and confirm exit.
2. Copy the stable inventory with permissions, links and extended attributes.
   Preserve each stopped SQLite database with its matching WAL or use SQLite's
   backup API for a self-contained snapshot. Never copy just a live main file
   or discard its WAL. A database snapshot cannot synchronize the other files.
   Record and compare file digests.
3. Verify the saved key unwraps the account data keys without generating a
   replacement. Avoid `crypto.master_key()` during inspection because it can
   create a key. Use read-only inspection before normal startup can change data.

### Record and artifact restoration boundaries

Keep [stored records](implemented/current-storage-format.md#json-facts-and-unknown-values)
with their original relationships and files. A transcript, session path or
image hash cannot reconstruct later edits, native history or image bytes.
Browser-tab drafts and pending restore IDs are outside both backup methods.

- Preserve requests, attempts, input and handoff receipts, Question answers,
  native observations, terminals, delegation returns and schedule fires.
  Unknown outcomes stay unknown. Use the [original request](implemented/input-reliability.md#原请求完成与失败交接)
  for recovery. Never replay inputs, returns or one-shot schedules from a copy.
- Preserve fork receipts, Git baselines, stash identities, working directories
  and writer evidence. Changed directory identities leave [fork recovery](implemented/session-fork.md#4-crash-safety--limits)
  unconfirmed. Keep the files and never repeat [rewind operations](implemented/session-rewind.md#crash-recovery).
- Live processes, callbacks, leases, reply permissions and login staging cannot
  be restored. Check [committed credentials](implemented/harness-credential-reauth.md#codex-device-operation-ownership)
  against the matching database and provider files.

### Resolve target bindings and restore

1. Choose an empty, isolated target where each registered Wiki vault can
   retain its original absolute path. Editing `config.json` alone breaks the
   ledger binding. Restore with compatible code and keep writers, schedulers
   and observers stopped. Verify file digests, keys, service ownership, grants,
   provider paths, link targets and filesystem identities. Identical paths
   can hide changed devices or inodes. Never bypass a mismatch by editing
   session paths alone, deleting markers or rebuilding a Wiki ledger.
2. Under the target service account, working directory and configuration,
   call [`server.storage_verification.verify_storage`](../server/storage_verification.py)
   with the target `server.config.Settings`. It checks the main database and
   registered global and account Wiki ledgers, including committed WAL. Compare
   registrations with your inventory because a missing registration is skipped.
   Keep the target stopped on any discrepancy. Before repairing an Agent,
   preserve a consistent backup. Correct the field offline, retain the Agent ID
   and references, then rerun verification.
3. Decide which installation may run automatic work before starting services.
   Never run both schedulers on the same restored work. Keep this installation's
   public tunnel off unless explicitly requested.
4. Check account access, permissions, memory, attachments, apps, external
   projects, forks and Wiki history. For native continuity, resume a known
   session in isolation with its expected identity, credential and scoped data.
   Reauthorization cannot recreate missing native history. Local live checks
   use Codex. Preserve other providers' data when used.

Keep newer user changes. For incompatible data or rollback, follow the
[storage handoff and recovery rules](implemented/current-storage-format.md#publication-boundary).

## Maintaining the migration interface

When adding persistent fields, relationships, roots or formats, update
[selection, exclusions and restoration](implemented/current-storage-format.md#账户搬迁的开发约定)
in the same change. Verify an isolated round trip, including growth between
exports when collection changes.
