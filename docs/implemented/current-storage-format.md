# 当前存储格式与发布交接

> **Status:** implemented — 当前格式准入、持久资源、完整记录与离线交接不变量。

The main database uses format **16**, and Wiki uses format **17**. Each database
has one `PRAGMA user_version` marker. An existing database must match exactly
before a writer opens; a genuinely empty database creates the complete current
layout and marker in one transaction. Startup does not interpret older layouts,
select upgrade routes, scan retired requests or backfill historical business data.

The declarations in `server/db/schema.py` and `server/wiki/schema_ddl.py` are the
current authorities. `server/storage_verification.py` verifies complete retained
layouts and current facts at publication. The marker is an admission check,
not evidence of content integrity. Current transaction failure handling, account
ownership, input recovery and Wiki filesystem/job recovery continue to apply.
Search, catalog, material hashes and maintenance projections remain rebuildable
under their existing owners; durable jobs, receipts, sources and event ledgers
are never recreated as caches.

Empty Wiki creation prepares jobs before their dependent grants, selection and
event guards, then installs maintenance projections once. All steps share the
creation transaction; the Registry publishes only the completed ledger. The Registry does not publish a partial no-jobs layout.

## 事务与失信边界

主库使用一个写连接和明确的短事务。`Database.transaction()` 统一连接锁、驱动与
游标结束、总期限及 COMMIT/ROLLBACK；SQL helper 接收事务，不重入公共事务或
跨调用留下未提交 SQL。接纳、claim、终态结算各自完整提交后才发布成功或外部动作。
取消等待者与取消已接管命令不同；取消不能丢失仍在运行的驱动操作。

主库使用 FULL，Wiki 权威连接使用 EXTRA。正常 COMMIT 返回确认提交；存储或
提交结束失信进入统一 fail-stop，不在同代独立回读猜结果、补写或重放业务。
`RETURNING` 只返回事务内的 SQL 结果，提交前不能当作对外成功证据。
接受一个权威存储故障中断本代全部会话的代价，以减少失信后多处在线恢复。
业务冲突、正常取消、认证失败和通知断线仍按各自语义处理，不泛化为 fatal。

## 格式演进与资料保全

演进以实际可用的完整资料为基线，保全账户、知识、文件、密钥、归属和仍有效的
状态/效果；退出旧 API 或不搬聊天不授予删除源资料的权利。旧格式任务的限定
清理同时要求已结束、原责任已收束；终态标签和日期不足以证明，不删除仍需的
receipt、正文、来源、当前任务或未决效果。实际清理另受当前操作授权约束。

长期维护一种当前表示。只在结构或语义改变时推进 marker；纯代码优化不改。
跨库与文件不是全局事务，部分完成或提交未知保持业务关闭，按持久事实前向恢复；
不用旧库覆盖新文件，不创建第二份正式知识库。有限转换及专属夹具在交接、验收
与恢复责任完成后退出，不承诺任意旧库或旧包可以由最新代码直接打开。

`credential_secrets` 唯一保存秘密正文，`recovery_of` 唯一保存恢复后继关系。
删除物理列或接口要同步真实生产者、消费者与测试，不按同名字段全局删除，
不把旧 rejected/unknown 改成可执行或已成功事实。

## Persistent resources and their owners

| Resource | Authority | Preservation and reconstruction |
| --- | --- | --- |
| Main SQLite | `server/db/schema.py`, domain DB modules | Full backup preserves all rows; account transfer selects stable account-owned data |
| Registered Wiki originals and ledger | `server/wiki/schema_ddl.py`, Wiki registry/store | Originals, jobs, receipts, sources and identity history are durable; only declared projections are rebuildable |
| Private/shared memory, owned keys and credentials | `agent_memory.py`, `crypto.py`, credential stores | Account transfer preserves supported stable relationships and rewraps owned secrets |
| App code / `.data` / `.runtime` | `applications.py`, `app_backends.py` | Code and data have distinct lifetimes; dependencies are rebuildable, runtime logs are diagnostic |
| Chats, input receipts, BG/Research/delegation history and provider transcripts | Their domain owners and provider homes | Complete backup includes configured roots; account transfer excludes execution history |
| Monitor metrics | `server/monitor/` | Separate bounded store, not input or execution authority |
| Process handles, callbacks, capacity claims and browser drafts | Original process or browser lifetime | Not restored as pending execution or permission |

The exact collection and exclusions are maintained in
[backup and account transfer](../backup-and-migrate.md#account-export-and-import).
Archive affects visibility; it is not a uniform age-based data deletion policy.

## Current field representations

`sessions.configuration_version` is a nonnegative integer bounded by the largest
JavaScript safe integer. It starts at zero, remains with the original session on
archive restore, and advances with explicit settings saves and credential
unbinding. Full backups preserve it with the session row. Account transfer
excludes sessions and chat history, and history import initializes its own
session version. The [settings contract](model-reasoning.md#persistence-and-precedence)
owns the version's write scope and the browser precondition.

The main database stores `agents.deletion_pending` on the original account-owned
Agent row. A pending Agent is archived, belongs to an account and has no
associated sessions. A complete backup or account transfer preserves that
row together with any remaining private tree and retirement evidence.
An explicit retry settles the cleanup under the original identity.
[Agent lifecycle](agent-refactor.md#creation-names-and-lifecycle) owns the
admission and deletion behavior.

Every GitHub installation's `external_account_id` must be the
provider's positive numeric ID in canonical ASCII decimal text. Login is a
display label. The current table CHECK and complete verifier reject NULL,
`login:id` and other noncanonical keys; other connector kinds retain their
existing identity rules. Per-account/kind uniqueness is unchanged, including
the existing shared uniqueness scope for NULL and empty account IDs. Online behavior belongs to the
[Connector contract](connectors.md#github-identity).

## Complete record projections

The private nullable `messages.git_ignored_baseline TEXT` stores version-1
JSON contains the complete then-existing ignored path coverage from the original
turn-start observation; the full UTF-8 JSON budget is 262144 bytes. NULL means
unknown. An empty collection
is distinct complete evidence. Complete reads, saved-message copies, rewind
history and consistent full backups preserve the raw value; ordinary browser
messages omit it. The current verifier rejects malformed, oversized or
unsupported evidence without repairing it. Account transfer excludes it with
chats; there is no new collection root. Permissions and failure semantics belong
to [safe rewind](session-rewind.md#the-one-revert-we-offer-file-edits-via-git).

App Server command `tool_input.output_capture` uses existing message JSON.
Completed content stores the actual retained output, with command retention
semantics owned by [Codex](codex-backend.md#saved-command-output). This adds no DDL,
format marker, startup conversion, backfill, body store or storage root. Complete
reads, both message exports, message copies and consistent full backups preserve
the saved JSON and provenance. Old records without capture remain unchanged;
missing metadata establishes no full-log guarantee, and historical body copies
are not removed. Account archives continue to exclude chats under the existing
[portability scope](../backup-and-migrate.md#account-export-and-import).

The schema includes nullable `sessions.context_state` JSON and
`agents.context_settings_revision INTEGER NOT NULL DEFAULT 0`. The typed
ContextState verifier checks complete retained facts; Agent revisions must be
nonnegative integers. Session positional reads and Agent record projections
include their appended columns. No context history, native transcript or
additional storage root is created. Observation and binding semantics belong to
[the context contract](model-reasoning.md#上下文样本与配置绑定).

<a id="retained-compact-results"></a>

Typed compact payloads/native evidence and maintenance outcomes use existing
client-submission/message JSON, adding no DDL, format marker or storage root.
Inspection validates operation/evidence kinds and independent ACK/root facts;
withdrawn compact with possible or confirmed execution fails verification.
Legacy message digests and flat decoding stay unchanged. Restore grants no
execution authority; see [input reliability](input-reliability.md#native-compaction-requests).
Claude's additive `compact.native_command` retains the original input UUID and
raw local-command run/outcome JSON alongside its native reason. Full backup and
history reads preserve those facts, including failed/interrupted + applied.
The existing `compact` object reserves `command_completed` and `command_source`
for a proven native command source. None of the enabled runtimes writes that
proof. Full inspection checks the terminal's request, attempt and reported
native target against the stored compact operation and available native input
facts. When a Codex terminal has its original submission or a trusted fork copy,
success requires an applied effect, acceptance of the original root turn and
at least one completed compaction item ID. Claude's confirmed native no-op
remains a valid success. New forks retain the compact submission's proof in
`tool_input.copied_compact`. A private marker in the result's stored
`runtime_metadata` identifies the request whose proof must
survive deletion of the source chat. A fork terminal with either copy field
must retain both. Earlier fork prefixes without either copy field remain readable.
Inspection checks their terminal identity, outcome and any saved attempt context.
When terminal tool input or runtime metadata is present, it must be readable
by the transcript API.
Those prefixes carry no proof that the original native attempt was accepted.
An unknown effect cannot support a successful terminal without proven command
completion. Imported transcripts retain external result bodies and tool input.
Only the fork writer creates the private marker, so same-named external tool
input carries no copy authority. Account transfer excludes these results with
chats.

Complete-record SELECTs for agents, applications, background tasks, research
jobs, connector installations, custom connectors and credentials use explicit
`RecordProjection` declarations in `server/db/base.py`. Each declaration supplies
both SQL expressions and output field names; readers require the exact declared
length before applying their existing domain conversions. Agent active-session
counts are an explicit derived field, and credential JOIN expressions name the
metadata owner and separate secret source. Reordering a declaration does not
require editing a second positional map. These internal records do not widen
public response schemas. Partial/aggregate queries retain their own projections;
there is no global row factory or storage format change.

Complete archived-session reads share one explicit column declaration and
decoder. The collection filters account and archived status before joining messages, then
aggregates physical message count and the next sequence floor in one query,
retaining empty archives and original order without a silent row cap. Physical
count is not DISTINCT seq: duplicate history remains detectable rather than
being hidden by aggregation. Detail, info and restore select only the account's
target instead of loading its archive collection; absent and foreign targets
remain indistinguishable. Restore retains the original lifecycle locks,
eligibility, reservation and publication boundaries. `tests/test_archive_reads.py`
checks real public consumers, query growth, empty/gapped/duplicate histories and
account isolation.

### Narrow session bindings

File metadata and byte requests use the live session directory when available.
For archived sessions, the lookup selects only `working_dir` by session ID,
account and the archived flag. Absent and foreign rows both yield 404. File
resolution and authorization remain with the [file viewer](frontend-interaction-state.md#文件查看意图).

Delegation relation reads project only session ID, owner, agent, origin and
parent ID, including archived rows. An ancestor walk opens a read snapshot at
the first live miss and reuses it for subsequent missing IDs. A failed relation
CAS checks the original parent and child together in one read snapshot. The
caller compares exact owners and bindings, using present rows to distinguish
changed relations from deletion. The snapshot ends with the walk or CAS check.
Admission and cleanup are owned by [delegation](agent-collaboration.md#invocation-and-identity).

### Active-session index

Agent active-session counts come from `sessions` rows with `archived = 0`.
The partial index `idx_sessions_active_agent` serves that predicate by `agent_id`.
Archiving and restoring a session changes its index membership in the same
transaction as the session row. Account exports still exclude session rows.

### Message range index

`messages_unique_sequence(session_id,seq)` retains uniqueness and serves both
forward and reverse range reads, offsets and previous-page existence queries;
terminal indexes remain. There is no separate nonunique `idx_messages_session` index.
Startup and account import require the complete current format.

## JSON facts and unknown values

`ForkRevertRecord.stash_ref` keeps its existing nullable string representation.
New recovery snapshots store a verified full commit OID; legacy `stash@{n}`
selectors remain unchanged and must not be reinterpreted as stable identities.
The OID is stable across later stash pushes, but does not guarantee retention
after object deletion or garbage collection. There is no schema conversion,
new backup root or historical backfill. Existing session JSON, API projection
and complete backup retain the original value. Creation, verification and
uncertain effects belong to [safe rewind](session-rewind.md#the-one-revert-we-offer-file-edits-via-git).

The private `fork_metadata.rewind_worktree_id` holds the reserved directory's
device and inode until the first input consumes the preparation metadata.
Confirmed application file removal can also release the binding of retained
ready build histories in the same commit that removes the application row.
`rewind_restore_pending` identifies an unarchive awaiting directory verification.
The marker survives the initial commit. The final transaction verifies the
current binding before consuming it and preserves any binding release from
application cleanup. The live operation checks the acknowledged binding again
before registration and conditionally rearchives a failed installation. Startup
settles a marked restore with a mismatched directory back to the archive. When
the marker is already cleared, a bound history with an unavailable directory is
readable and retryable through the archive views without changing its stored
archive status. An application deletion in progress defers settlement until
the deletion commits.
During `reverting`, `revert_worktree` records the path for rows without a
directory identity, and `revert_writer` can identify the managed installation
and invocation. If the path changes after confirmed retirement,
`revert_git_retired` lets recovery retain the unavailable candidate without
continuing to fence other rewinds. These revert-specific fields leave metadata
at `ready`. The private `fork_revert_record.git_result` retains available Git
output and exit, deadline and retirement facts. A historical candidate without writer identity stays pending
unless the original execution has an applicable retirement proof. See
[rewind recovery](session-rewind.md#crash-recovery).

Question resolution uses the existing nullable message `tool_input` JSON:
`question_resolution.version=1` carries original form/execution association,
disposition, structured answers and trusted provenance. This additive message
fact changes no DDL, format marker or storage root and needs no startup
conversion. Legacy messages without it retain unknown structure/source; no text
parsing or provenance backfill is performed. Text and `question_closed.reason`
remain compatible projections. Older consumers can ignore the nested facts;
retaining original message JSON retains them, while stripped/legacy text cannot
reconstruct them. Live question callbacks and reply authority are not
persisted or restored. Backup and transfer scope remains with
[account portability](../backup-and-migrate.md#account-export-and-import).

The same resolution may include the submitting `client_command_id`; missing
legacy correlation stays unknown. Human native optional snooze uses an ordinary
persisted `question_snoozed` event and its seq, with the pending-question JSON
projection retaining the cleared deadline and snoozed flag. Bounded original
attempt input-cleanup facts can appear in outcome diagnostics; they do not
restore a callable MCP request or prove provider consumption. Page question
drafts remain volatile. These additions use existing message/outcome JSON, add
no import object, storage root, DDL or marker, and require no historical backfill.

Original input/work `KnowledgeContext` JSON also carries nullable
`interaction_policy` (`human` or `unattended`), inherited through existing child
and return bindings. Missing legacy fields remain `None`; there is no origin-
based backfill. Existing question-request `tool_input` retains policy, wait mode,
answer target and, for MCP ask, authenticated original scope plus actual SDK
RPC/session/server/tool and supplied metadata. The metadata is association
evidence, not invocation authority, and missing native/call identities remain
unknown. `needs_input` uses the existing question-closure reason and resolution;
Wiki reads that original request's saved closure without a new domain status.

A [ticket batch](input-reliability.md#ticket-handoffs) records its state on the
original human input and marks its adopted automatic returns in their input
payloads. A separate human input can record `ticket_batch_candidate_for`.
Adopting that input as a same-batch supplement stores the original request ID
in `ticket_batch_update_for`. A pure progress question stores the same binding
with `ticket_batch_progress_only: true` after its delivery is confirmed. Without
that flag, a `ticket_batch_update_for` record represents a supplement. The flag
excludes the question from the batch's authorization text and from acceptance
limit evidence. Confirmed steer messages keep their own evidence. These fields
stay in the existing `client_submissions` backup scope. The same transaction
that limits the batch records the confirmed human input ID
on the batch and, when adopting the separate input, sets `finish_ticket_batch_for`
on that input. A handoff stores its stable ID, parent request, previous native
history and confirmed new native ID in its input payload. `handoff_phase`
records `final_acceptance` when requested. Older handoffs and ticket handoffs
without that field use the ticket phase. The phase takes effect when the receiving
ticket starts. Closing records `stopped` in a transaction that
checks the original input still owns the batch. `handoff_human_scope` records
exact clauses and their scopes by confirmed input ID. New selections
store each original Unicode character offset. A hold stores a quote naming the
operation to defer and uses the same scope. An empty selection closes an update
with no applicable cross-ticket clause. Later phases inherit these selections
after the receiving ticket starts. Older entries can omit the offset.
The Owner checks ownership and exact offsets against the confirmed input and
applies the selected scope at the receiving boundary. Earlier selections
without validated offsets are returned for reselection from the full original.

Antigravity stores `handoff_intent`, `handoff_start` and `ticket_instruction_intent`
in existing `client_submissions.payload` JSON. The intent identifies the source
request, ACP attempt, session and dependent inputs. The start receipt identifies
the receiving opening and RPC. The verified prompt response still owns
`fresh_native_id` and native delivery. The instruction binds the exact human input
and original scope and settles with the terminal and any `ticket_supplement`
display status. Startup discards proposals that lost their original execution.
The offline verifier compares the intent's batch with the saved originating
request, session and account.
The verifier requires a result row with an explicit message outcome. It
checks the terminal key and result request ID against the instruction's
request, and the terminal attempt context against the settled attempt. Each
applied deferred limit retains its selected input ID in the
carrier's `settled_ticket_limit_instruction_id` so it can be checked after a
later carrier advances the batch's latest limit. A terminal that displays a
supplement status records its settlement state and attempt in
`tool_input.ticket_supplement_receipt`. Forks retain the receipt with the
terminal and copied carrier. The verifier uses the copied carrier and
attempt context to find a copied result even if its terminal key is missing.
It applies the same terminal checks and compares the visible status with the
receipt. An adopted result also requires a copied ACP
acceptance proof for that attempt with explicit transport and input kind.
The source session can be deleted independently. An imported result has no
Owner terminal binding and cannot provide a supplement status.
Corrections take effect on confirmation of the new handoff. The legacy
`answered_progress_request_ids` array represents whole-message omissions.
An optional `presented_request` in `KnowledgeContext` carries the resulting
prompt text. `trusted_request` retains the verified text. Older records without
that field use their saved `trusted_request` for the prompt. The handoff's
user-role message carries its source and context in `tool_input.request_context`.
New handoffs mark the checked scope snapshot with `handoff_scope_verified`.
Replay checks older selections using confirmed inputs and decisions through that
handoff. Copies preserve the boundary and its snapshot. A copy can identify a
root-only legacy presentation by matching the original input's stored identity
and exact request. Independent
task return bindings record the message sequence at capture. Older bindings
use their original request's message when a boundary exists. These fields use
the existing input, message and task backup scope.

These additions change no tables, format markers or collection roots. Complete
JSON preservation retains them; text-only projections cannot reconstruct them.
The original MCP call record, accepted command Future, runner, waiter-release
evidence and parent receipt callbacks remain process-local and cannot be restored
as permission or pending execution. Existing input, message, task and schedule
backup/exclusion rules apply without a new import object or startup replay.

Ordinary App Server adds typed native source to the existing nullable
`messages.runtime_metadata` JSON: original request/attempt plus native
thread/turn/item, root thread/turn, known parent and phase. `tool_call_id` is
independent optional tool provenance; text does not fabricate it. Turn facts
may omit item identity. Complete child text/tool messages keep their original
rows; `native_subagent` status messages retain card/work association in existing
`tool_input` and native source at the message level, without copying body text.
Native question requests retain their immutable original binding in the
existing request message's `tool_input.native_question`; the original resolution
keeps structured answers and provenance. These are additive JSON facts: no DDL,
format-marker increment, startup conversion or additional collection root.

Native item observations use the existing message `tool_input.native_item` JSON
for original status, failure and item-specific fields. Text bodies keep their
existing content field and native source/phase. Complete empty items stay valid.
Generated images retain the native file ID, or an `inlineImage` byte count and
SHA-256 after bounded wire decoding; inline base64 is not stored. `savedPath`
remains the original absolute path. Image-view actions retain a path without a
snapshot; hook fragments retain hook-run source; dynamic-tool rejection remains
an observation rather than a second execution or input record.

Antigravity saves newly observed file paths from nonterminal ACP tool updates
as `tool_progress` messages. The row carries the original tool identity and
request and attempt in `runtime_metadata`, with the file kind and paths in
`tool_input._acp`. Rewind uses these paths for disclosure. Browser transcript
windows retain the sequence and type so paging and chat filtering can keep the
row hidden. Pairing and replay continue to use tool starts and results.

These facts are additive inside existing JSON and require no schema change or
backfill. History, fork, transcript export and consistent complete backup retain
the original JSON; account archives still exclude chats and their native facts.
No new media root enters collection or restoration: current file access still
depends on the original file and viewer policy. A saved path does not promise
that file exists after restoration. Existing workspace/attachment backup scope
is unchanged; see
[account portability](../backup-and-migrate.md#account-export-and-import).

Legacy metadata remains readable without inventing native ancestry. History,
fork/message copying and a complete backup preserve the original JSON, seq and
associations; a stripped text projection cannot reconstruct them. Runtime
callbacks, reply eligibility and the bounded card cache are not restored as
execution authority. A reloaded card derives its body/status from collected
messages; the live snapshot is only an additional bounded view. Main-chat
filtering does not delete child rows or change the global high water.

Background-task rows retain nullable `delivery_disposition` (`stopped`/`unknown`)
and the original `delivery_error`. SQLite stores bounded generated summary
fields before the original variable-length command, stdout/stderr and other
body fields. This order lets summary queries avoid reading body overflow
pages. Publication verifies the physical column order as well as the full
declaration. Delegation round JSON requires
an independent nullable `terminal_delivery_error` and validates the finite
terminal-disposition vocabulary, including `stopped` and `unknown`. These are
source-side delivery observations; they do not change command/child business
results, duplicate input receipts or prove parent processing. Empty diagnostics
do not authorize replay. Live question delivery controls stay with the original
round/question and are not a new persistent queue.

The same `sessions.delegation_state` JSON retains `child_work_ids` and an
optional successful `candidate_request_id`. These are the outstanding parent-work
responsibilities and final-candidate identity that cannot be reconstructed from
the child's current round after follow-up. Original `client_submissions` payload,
execution owner, delivery/native proof and terminal derive consumption; result
bodies and historical rounds are not copied. Parent responsibility and child
round admission share the original CAS transaction; final sealing rechecks those
inputs in its own CAS transaction. Unsealed running snapshots restore as
interrupted, while a committed completed snapshot retains its seal. Legacy
boolean markers are accepted only for reading and never infer completion or get
written again. There is no DDL, format-marker change, startup backfill or new root.
Complete backup retains these session facts; account archives exclude them under
their existing chat/execution-history boundary.

A formal review also records its immutable `review_ticket_id` in
`sessions.delegation_state`. It is the original batch request ID or the
confirmed handoff opening request ID, scoped to the parent chat. The round
admission transaction checks the binding alongside the batch and the active
execution. Ordinary and legacy snapshots may omit the field. Complete backups
retain it with the matching input evidence.

Model `CredentialUse` and Connector `grant_stamp` are derived comparison evidence,
not new persistent revisions. The original credential/installation transaction
compares current encrypted material and ownership before applying rejection.
OAuth reauthorization atomically updates the existing `auth_type` and secret fields.

Codex device login's original committer coordinates its staged `auth.json` and
credential metadata under the short write transaction, with historical success
only after that original COMMIT acknowledgment. Status reads perform no writes.
Target reservations, cleanup tasks, deletion phase/proof and confirmed process-group
exit are process-local ownership facts, not persistent revisions or new storage
roots. Explicit deletion retries use the original confirmed row deletion to
finish local cleanup; they do not repeat a DB write. No publication ledger,
startup recovery, format bump or guarantee across crash/fail-stop is introduced.
The complete failure and compensation rules belong to the
[credential contract](harness-credential-reauth.md#codex-device-operation-ownership).

The current main declaration includes `client_submissions.native_inputs`, a
checked JSON array with default `[]`. Each version-1 entry belongs to the
original product input and one attempt. For `codex-app-server`, the entry
retains actual RPC, native thread and turn identities, acceptance proof and
controller uncertainty. Version-1 Codex entries without a transport or input
kind remain readable as Codex start evidence. An `antigravity-acp` entry
retains the ACP session, connection generation and RPC ID. An accepted ACP
entry carries its own prompt response stop reason. The ACP variant has no
Codex turn or controller fields.

The verifier checks typed entries, input association, attempt uniqueness and
transport ownership against the joined session's backend. A rejected or unsent
steer returned to ordinary dispatch retains its original proof beside the later
attempt. Its current receipt and execution owner govern any recovery notice.
Empty legacy evidence stays empty, and a local write or old receipt still
provides no new native acceptance proof. See
[native input reliability](input-reliability.md#saved-inputs).

The [Compact result contract](#retained-compact-results) describes inspection of
retained native maintenance outcomes.

Passive Monitor records use the existing separate bounded metrics store and its
JSON detail fields. Native phases, response scope, provider snapshots and Owner
clock projections do not add a main-database column or alter the main format. They do
not restore input or execution authority. Their collection and deduplication
contract belongs to [Monitor](codex-performance-monitor.md).

App Server outcomes contain nullable `final_answer` and `native_status` within
existing result-message JSON. `final_answer` contains the bound root thread/turn
and ordered original message seqs; it stores no copied body. `native_status`
retains completed/failed/interrupted provider evidence independently of the
Owner's business outcome. This adds no column, storage root or format transition.
Missing fields remain legacy records. Result readers validate referenced rows in
the same session/request/attempt and report invalid/missing refs explicitly;
an empty reference list is a legal empty answer. They never repair a bad reference
from another request, child, turn or session. Typed metadata on ordinary text does
not require tool provenance. Timing and consumers belong to the
[execution/result contract](input-reliability.md#原请求结果读取).

Provider failure diagnostics use the existing recovery-message JSON. Its typed
runtime metadata retains original request/attempt/native source, and
`tool_input.provider_error` retains the driver's structured error payload. The
diagnostic remains independent of the selected business status and answer refs.

Fork history copies terminal request keys, original seqs, native metadata and
final refs without remapping historical identities. Existing user-message
`tool_input.copied_input` captures immutable source-session/request, carrier,
delivery state and native input evidence. It is a historical observation, with
no copied submission, process identity or recovery permission. Result reads use
that observation to retain input uncertainty; malformed refs never read a parent
session to reconstruct text.

An initializing full-copy fork commits its row before directory allocation.
`fork_metadata.copy_layout` identifies the account or global layout, and
`copy_creation` identifies the attempted creation. After exclusive allocation,
`owned_copy_dir` records `path`, `parent`, `staging`, `target` and `creation`.
The identities and filesystem creation marker bind the receipt to the actual
objects within the saved layout. Cleanup requires the initializing full-copy
row, matching directory ownership, native artifact cleanup and writer
retirement. Legacy paths alone give no cleanup authority.

`copy_delivery_pending` marks a prepared `ready` row that may still need
admission confirmation. The online acknowledgement removes just that field.
On startup, the pending row's own admitted input or a matching directory
binding establishes admission. An unresolved binding leaves the row and
artifacts available for inspection. First-input processing can consume the
creation receipt. See the [full-copy lifecycle](session-fork.md#4-crash-safety--limits)
for the admission and recovery sequence. These JSON facts use the existing
session columns and require no format transition or startup backfill.

The existing `fork_metadata.native_fork` records a
native creation's unknown/created phase, selected home/strategy, RPC connection
and actual returned ID/path for its original initializing saga. Its
`cleanup_allowed` qualification is closed through ACK and while a management
host remains unconfirmed; only trusted, confirmed retirement can open it.
Starting another management operation first persists it closed. Missing or false
qualification retains the recovery material instead of authorizing deletion.
Ready history does not restore management hosts or execution authority from that metadata.
For a directory-backed credential, `fork_metadata.cleanup_credential_id`
records the effective binding at full-copy creation. An explicit JSON `null`
records host login. A missing key in older records leaves the original binding
unpinned. The [fork recovery](session-fork.md) contract defines how that record
can qualify for cleanup.
These facts add no DDL or storage root and require no format transition.

Native `fileChange` result records retain their producer's tool name in the
existing message field. The original JSON body remains the patch payload;
the Harness decoder checks that producer kind and item identity before exposing
paths to rewind. Ordinary tool/model text is not promoted to file-effect evidence.

The nullable, checked `applications.deletion` JSON column records only
unfinished deletion (`retiring`/`files`,
`keep_files`, optional error); successful deletion removes the owning app row.
Existing `sessions.app_id` records new development sessions and their archive
successors; the current app-session reference remains valid for existing rows.
No historical relationship is inferred from working directories. Research
additionally retains an `unknown` admission observation in its existing status
field, without converting it into permission to replay an input.

Account snapshots retain unfinished deletion and its original file choice/error
while excluding sessions, BG and delegation execution history, including the
new return diagnostics. A complete installation backup retains those fields
with the original results and input receipts. Clearing the
exported `session_id` does not reopen the app or restore an in-flight grant.
Cold opening keeps it closed and does not delete files; an explicit retry owns
the remaining phase. Application HTTP, process, cold-open and account-snapshot
regressions cover these facts in `tests/test_applications.py` and
`tests/test_delegation_work.py`.

## Publication boundary

Retire original writers and block starts before taking offline installation
ownership. Inspect committed data, including WAL, against the complete admitted
source and candidate declarations. The candidate's read-only verifier checks
structure, integrity, foreign keys and typed retained facts; a matching marker
alone is insufficient.

Candidate publication and complete restore validate every retained Agent using
the persisted configuration rules shared by Agent writes and reads. The
verifier checks raw session `backend` and `origin` values before any read
projection can supply defaults. Registered backend kinds are valid regardless
of CLI discovery. The verifier rejects stored credential rows and non-null
Agent or session credential bindings for any host-native backend. Backend
ownership is checked against registered profiles. Configuration errors identify
the affected record or table. The
result applies to the inspected database snapshot, including its committed WAL.
Ordinary startup retains the format and account baseline checks. It can open
current-format data that has yet to pass this offline inspection.

An authorized finite conversion commits its intended values, constraints and
marker together and compares all other retained facts. Unknown COMMIT/ROLLBACK
keeps business closed. Reentry inspects actual committed facts under the same
candidate and frozen inputs; it must not overwrite newer files/databases or
replay model/tool effects. Runtime callbacks cannot be restored from JSON.

The [main-format 15 to 16 converter](../../scripts/upgrade-main-15-to-16.py)
runs under offline installation ownership after writer retirement. It uses
the pinned format-15 source verifier and syncs a baseline bound to the
database, source, candidate, converter and configuration before changing
storage. One transaction adds the constrained `sessions.configuration_version`
column at zero for existing sessions and advances `user_version`. Verification
compares the complete current layout and the original tables, values, row IDs
and sequences against the baseline. Reentry with committed format 16 requires
the same baseline and verifies the result read-only before first start.

Only verified current storage permits candidate start and credential writes.
Do not rotate or clean credentials by opening an uncertain store. A running
candidate is verified without repeating a conversion. Finite helpers and their
exclusive fixtures retire only when publication, acceptance and recovery duties
have ended. There is no permanent ladder of old-format startup migrations.
Operator commands belong to [local publication](../local-wsl.md#自动发布).

Wiki dispatch generation, return admission and effect recovery belong to the
[Wiki contract](wiki-development-summary.md); storage preserves their original
identities without creating a second execution authority.

## Wiki 任务表示与恢复资料

任务 items 使用原 JSON 列的版本1与当前状态/执行阶段；业务 Python/SQL 不解释
历史编码。每批 ExecutionRef 固定原 attempt/session/request，同一 attempt 的多批
不能混结算。收据精确匹配保留原入队序号，job_id 只作来源坐标；普通删除、替换
和语义改写仍撤销失效证明。bound 创建证明、applied/indexed、正文及仍需的来源
和 receipt 独立保全。任务实体缺失时原聊天只保留已提交摘要，不另存请求档案；
旧 attempt 控制冲突为409。

## 账户搬迁的开发约定

`server.portability` 提供一个公共离线导出/导入实现，CLI 是薄入口，各领域维护自己
的选择、排除和恢复规则。同版空数据目标、当前 home 布局及可变 home 前缀是支持
边界；用户侧范围和操作步骤只维护在
[账户导出与导入](../backup-and-migrate.md#account-export-and-import)。

每次按真实账户归属、资源注册和目录收集，不能写死今天的应用名、vault 位置或数量。
普通内容增长自动纳入。新增持久类型、字段/关系、根或格式时，同次变更更新
`server/db/portability.py`、`server/portability.py` 或 `server/wiki/portability.py`
的相关规则，明确排除项并验证往返；不预造迁移插件框架。

源端只导出稳定资料：未决写入交原 owner 收束；稳定副本完成后恢复源端，再压缩。
导出保留既有全库结构、事实和关系检查，Agent 配置字段按本次选中的账户行核验。
导入先核验归档，再私有暂存并重绑明确的系统路径和本机身份。发布前用同一套账户
归档筛选规则核对整个暂存库，拒绝额外账户、越界关联和排除表中的行，对即将发布的
全部 Agent 检查持久配置。归档主库是独立 SQLite 文件，安装锁内复查目标无恢复旁文件。
每次核验只证明实际检查过的资料。

## Verification

| Boundary | Current source or regression entry |
| --- | --- |
| Exact current marker, empty initialization and incompatible-format refusal | `server/db/schema.py`, `server/wiki/schema.py`, `tests/test_database_format.py` |
| Full retained catalog, constraints and typed facts | `server/storage_verification.py`, `server/wiki/storage_verification.py` |
| Raw session bindings, Agent field checks and account transfer scope | `tests/test_storage_publication.py`, `tests/test_application_portability.py` |
| Current messages, native evidence and committed outcome references | `tests/test_native_input_evidence.py`, `tests/test_session_results.py` |
| Archived projections and range reads | `tests/test_archive_reads.py`, `server/db/sessions.py` |
| Collection, exclusions and restoration | `server/portability.py`, `server/db/portability.py`, `server/wiki/portability.py` |

Verification policy lives in [testing](../testing.md). An isolated storage check
does not establish that a running installation was converted or released.
