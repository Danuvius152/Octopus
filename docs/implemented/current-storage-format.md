# 当前存储格式与发布交接

> **Status:** implemented — 当前格式准入、持久资源、完整记录与离线交接不变量。

The main database uses format **20** and Wiki uses format **17**. Each database
has one `PRAGMA user_version` marker. An existing database must match exactly
before a writer opens; a genuinely empty database creates the complete current
layout and marker in one transaction. Startup does not interpret older layouts,
select upgrade routes, scan retired requests or backfill historical business data.

The main writer serializes access to its connection. For write admission
it temporarily disables SQLite's busy wait around `BEGIN IMMEDIATE`, restores
the handler after each attempt and backs off within the remaining budget.
Only a proven failure to acquire ownership can return `DatabaseBusy` here.
External file errors permit continuation after confirmed rollback. Losing the
driver or certainty about commit still closes admission.

The declarations in `server/db/schema.py` and `server/wiki/schema_ddl.py` are the
current authorities. `server/storage_verification.py` verifies complete retained
layouts and current facts at publication. The marker is an admission check,
not evidence of content integrity. Current transaction failure handling, account
ownership, input recovery and Wiki filesystem/job recovery continue to apply.
An initialized database can reopen before its first account exists. The account
admission check recognizes the exact initial message relation metadata row
under the current relation declarations. Other retained rows still require an owner.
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

可选读取的预算耗尽只中断当前读取。事务移除本次 SQLite 进度回调后，连接
可继续服务后续查询和写入。历史读取、浏览器投影、消息关系和离线核验共享
记录解码及静态后端元数据，不需要初始化原生运行时。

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
| Chats, input receipts, BG/delegation history and provider transcripts | Their domain owners and provider homes | Complete backup includes configured roots; account transfer excludes execution history |
| [Instance metrics](#instance-metrics) | `server/monitor/`, `server/usage/` | Bounded observations with independent retention and no execution authority |
| Process handles, callbacks, capacity claims and browser drafts | Original process or browser lifetime | Not restored as pending execution or permission |

The exact collection and exclusions are maintained in
[backup and account transfer](../backup-and-migrate.md#account-export-and-import).
Archive affects visibility; it is not a uniform age-based data deletion policy.

## Instance metrics

Keep `OCTOPUS_METRICS_DB_PATH` (default `octopus-metrics.db`) directly in
the main database's physical parent directory. The database, `-wal`, `-shm`
and `-journal` must each be absent or regular files with a single link. Even
a dangling symlink occupies its name. Keep these paths separate from the
primary SQLite family, keys, environment and control files, ownership markers,
account and application data and registered Wiki vaults. Custom application
storage also counts. The default working directory may be the installation
directory itself. Public file readers check the opened object and reject
metrics aliases. See [account migration](../backup-and-migrate.md#contents-and-exclusions).

The installation and main database checks still govern startup. Once they
pass, an unsafe metrics layout disables collection and file-backed reports.
The service logs the cause and leaves the files in place. Failed metrics
initialization, upgrade or startup pruning also disables collection without
blocking login or chat. Independently readable diagnostic history can remain
available. The health endpoint can still report current service state.

The separate WAL database keeps diagnostic `events` and `samples`. Three
SQLite STRICT tables support [personal usage and instance health](codex-performance-monitor.md).

| Table | Identity and retained facts |
| --- | --- |
| `store_meta` | Singleton schema version, first successful enablement time (`enabled_at`) and monotonic pruning cutoff (`pruned_before`) |
| `usage_observations` | Unique `source_identity`, original attribution, completion time, unit, counts, clocks and frozen price evidence. Indexed by account and completion time. `cost_nanousd` stores integer billionths of a dollar. |
| `request_outcomes` | Unique session and request pair, backend if known, outcome, failure category, completion time, time basis and valid duration if known |

Schema setup, first enablement and startup pruning commit together. Existing
diagnostic records retain their meaning. No old rows acquire personal ownership
by looking up current sessions. An ordinary restart preserves enablement.
A fresh store establishes its own start even before its first measurement.
Quota snapshots live only in the service process.

A single connection lock serializes startup, batch writes, pruning and final
drain through transaction settlement. Producers enqueue without waiting.
A batch commits events, samples and typed observations together. A duplicate
identity keeps its original attribution and price. A replayed result cannot
add new model items to a stored group. Roll back failed writes before reuse.
An uncertain commit or untrusted connection requires isolation. Process loss
or queue overflow can leave gaps. Metrics never replay business work.

A read-only transaction gives each report one committed snapshot. Queries
apply `OCTOPUS_METRICS_RETENTION_DAYS` immediately (default 30 days) and
respect the last committed pruning cutoff. Startup and periodic sweeps remove
expired observations and their pricing together. Increasing retention cannot
recover a pruned interval. Usage and request summaries also respect enablement.
Retention must be positive. A nonfinite or future enablement or pruning time
blocks reports and pruning while collection may continue. Preserve the database
and recheck the boundaries when the clock recovers. Affected Monitor requests
return 503 and the CLI exits with status 1. The metrics initializer maintains
a partial index on `request_outcomes(completed_at)` for failures only.

## Current field representations

`message_runtime_relations` and its companion indexes narrow history and native
detail reads by the recorded session, request, attempt and related identities.
`messages` remains authoritative. The projection retains competing claims and
marks unindexable records for bounded inspection. Readers verify selected
original rows and report unavailable evidence when the projection is unconfirmed.
Message writes update the projection in the same transaction. Transcript import
projects the installed rows together before commit. Forks bind the source
snapshot's claims to their own copied rows, preserving history without
transferring execution permission. The offline verifier compares the projection
against its originals.

The live owned-task return binding can identify its original native attempt.
The saved task binding retains its existing shape and an independent return
can use it after restart. A submission admitted for managed inline delivery
records the target attempt with its source, work and delivery identity. The
attempt is checked against any retained native steer and its carrier.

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

The existing GitHub installation field `last_refresh_error_code` reserves
`github_rotation_unconfirmed` for an outstanding exchange against the stored
encrypted grant. Account transfer and full backups retain both fields. See
[GitHub token rotation](connectors.md#github-token-rotation) for recovery.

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
completion. Ordinary imports preserve opaque result fields without attaching a
terminal request ID. Typed imports retain a verified historical terminal ID.
For Compact terminals, the typed import writer strips external copy proof and
sets `tool_input.imported_compact` to `true`. The storage verifier interprets
this marker only on a bound result and requires a valid Compact outcome
without an original submission or fork copy fields. The transcript reader
hides the marker on bound results. A fork of this history preserves its
historical origin. The fork writer creates the private metadata marker only
when copying an original Compact submission. Account transfer excludes these
results with chats.

An Antigravity terminal may include `tool_input.acp_resume_exit`. Version 1
binds an original writer's proven retirement to its terminal attempt context,
native root, connection and RPC. New records also name the original Octopus
session in `owner_session_id`. The field can be absent in older records.
The record contains the matched stop reason, coverage
of the relevant observations, whether the host dispatched a tool call and
whether the captured effects were settled. `steer_writes` identifies the
inputs that crossed the write boundary and their positions. When one supplies
the terminal result, `steer_tail` names that input, RPC and position and
retains the opening's own stop reason. Cold resume and full verification
collect steer rows by their original execution binding and read the opening
by its submission key. They check those records against the exit, then select
the last input that could have joined. An omitted write list cannot hide a
surviving steer response.
A missing opening response is compatible with a correlated legacy Stop whose
exit predates `owner_session_id` and group writes. Full verification also
retains explicitly recorded input proof write failures. Those failures
do not clear the cold resume restriction. New Stop records and complete
successful exits require the matching opening response. The Owner saves the
exit evidence with the original terminal after proving retirement. An early terminal can
therefore have no exit proof. Each retained exit for the current native history
requires a matching opening for cold resume, including when no submission
survives. Full verification checks original exits using the owner session,
the retained submissions or the original message carrier on older records.
Historical transcript copies can retain the observation without the original
submissions. Evidence belongs to terminal rows.
Ordinary tool arguments and unbound result extensions may use the same field
name. An unbound result claiming version 1 with populated native and attempt
identities is invalid. Readers detect those claims before folding duplicate
JSON members. Older terminals remain readable after main storage is converted.

Complete-record SELECTs for agents, applications, background tasks,
connector installations, custom connectors and credentials use explicit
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

A v20 bound rewind may have NULL `fork_metadata`. Restore matches that exact
value with `IS`, initializing an object only to install the restore marker.
Settlement preserves unrelated fields. An empty object is valid, while a
missing match gives no authority to publish or compensate. Registration failure
can rearchive only the settled binding and metadata. If the original cleanup
App has been deleted and all four binding fields cleared, settlement can
rearchive and remove the marker together. A surviving parent directory alone
does not prove the original binding.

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

For a [same-directory handoff](input-reliability.md#same-directory-conversation-handoff),
`sessions.fork_metadata.handoff_source` binds the original session, optional
request and attempt IDs and a SHA-256 revision. Full inspection rejects
malformed or self-referential bindings. The reviewed source travels in the
human opening's `client_submissions.payload.handoff_source`. Terminal settlement
and startup recovery clear the destination binding only for its own confirmed
human opening with the same source session and revision. Closing an unused
client ID writes a withdrawn `handoff_admission_closed` receipt without an
input payload or execution.

Main format 20 keeps the fork boundary and phase on `sessions`. A null
`fork_status` represents a session without a fork boundary, even for an archive
successor that inherited its origin. Only those sessions and `ready` forks can
enter public history, transcript export and registration. Ordinary account,
archive and application checks still apply.

`rewind_device` and `rewind_inode` bind the reserved worktree. The optional
`app_device` and `app_inode` bind the application directory. First use releases
these identities with the preparation state. An application fork or delegation
retains its `app_role` (`code` or `data`) independently of that state.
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

`revert_root` records the Git root. The optional `revert_installation` and
`revert_invocation` pair identifies the original writer. `reverting` and
`pending` fence the worktree. A retained `retired` row already has retirement
evidence. The private `fork_revert_record.git_result` preserves available Git
output, exit, deadline and retirement evidence. The result can survive a
refusal to publish. The schema checks paired identities and phase-specific
records and rejects duplicate representations in `fork_metadata`. See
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

An ACP form request keeps `tool_input.form.version=1` with the original schema
and reported source, plus a `native_question` association with the original
connection, request, displayed server RPC ID, opaque RPC key and attempt. A user's saved resolution can carry
`question_resolution.form_answer` with its chosen action and typed content.
The original terminal's `native_response_evidence` carries the matching question
ID, local reason, protocol action and write evidence. Message export and typed
transcript import retain those values. Typed import and full verification check
form identity and validate selections against their original schema when that
request is retained. A form has one opener per question ID, including in mixed
history. A tagged ACP reference or a versioned form with its requested schema
identifies an opener. A choice identifies itself with `kind=acp_form`, and
closures also bind by the retained opener. Ordinary question extensions remain
opaque. Typed import and full verification require the Antigravity backend,
including truncated history, and reject numbers that would change in the JSON
number representation. Versioned ACP form records require typed import.
The same safe number domain applies when the original schema is absent.
Account answers carry a typed `accept`. Explicit account decline and cancel
retain their typed actions. System closure and account DELETE can omit the action. Account DELETE
records `cancelled` or `communication_failure`. Each retained original question
precedes at most one saved resolution, including closure, which must match its
request, attempt and work. Reply evidence independently matches the original request, attempt,
connection and RPC. The main storage conversion preserves this message JSON.
A restored conversation has no active form handles.

Antigravity stores `native_compaction` as ordered system message patches with
versioned ACP source metadata. The native session and compaction ID identify
the timeline entity. A state update can replace or clear its summary in one
record, and a summary chunk appends one block. Omitted patch fields preserve
the preceding value. An uncollected replacement clears the old summary and
records `summary_incomplete: true`. Browser snapshots, live events and typed
export use the same committed sequences. Each clipped browser patch retains
its own sequence for opening its saved body and applying later patches in order.
`during_resume` records the receive phase known to the driver. The original
Rewind close prefix remains eligible for recording. The subsequent private
installation load and its tail produce no compaction records. The compaction
request's terminal stores its durably acknowledged return independently of
these observations. Typed import, retained history and full verification
require the record's ACP source and validate the patch and applicable original
terminal evidence. The main storage conversion preserves these records.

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

ACP prompt installation evidence uses `client_submissions.payload.acp_history_installation`.
Its versioned record binds the content digest, private marker digest and observation to the original
opening and member RPCs, native root, connection, attempt and write position.
The installer and offline verifier require matching original native records.
An absent observation leaves installation unknown. The submission and archive
readers reject ambiguous duplicate installation declarations as evidence.
The additive payload leaves the physical format and native delivery facts
unchanged.

User history in a fork or typed transcript carries
`tool_input.acp_history_observation` with kind `antigravity_history_installation`,
version, original session, request, attempt and observed installation state.
Readers recognize the kind before requiring unambiguous JSON. Ordinary legacy
fields of the same name retain their original meaning. Full backup and account
export read the original bytes and strictly check recognizable declarations,
including declarations in UTF-8, UTF-16 and UTF-32 objects preceded by damaged
bytes. Wide encoding recovery compares alignments of the same outer delimiter.
When the container is damaged, the parsed JSON prefix and intact field names
help select the alignment, even if the first value is damaged.
A byte-order mark in a field value, open array or nested container preserves
the original scope, including after damaged separators. A matching delimiter
closes its nearest open container and any unclosed children. An unmatched
closing delimiter leaves the open containers and pending field intact.
A byte-order mark on a distinct encoding or alignment
can frame another object after a damaged prefix. Recovery scans from the start
of that byte alignment to preserve any earlier container in the same encoding.
For a damaged quote outside those scopes, BOM-framed JSON syntax
that extends beyond the quote can establish a new document boundary.
Legacy fields
without a recognizable declaration stay outside this observation check.
Versioned observations are valid only for Antigravity history. Fork validates the stored observation
before deriving its copy from the original group ledger. During paginated export,
the carrier terminal must be within the captured message watermark.
The projection contains neither the
digest nor the private marker. It remains readable after source deletion and
does not participate in execution admission. Fork and Portal summaries keep
the request IDs still unverified in `fork_metadata.acp_history_unverified`.
The receiving ticket keeps its source report in the handoff input payload
under the same key. [History installation contract](input-reliability.md#acp-group-history-installation)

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

Complete history reads and full storage inspection understand version 1 of
`messages.runtime_metadata.record`. Its source distinguishes Codex thread and
turn, Claude session and observed agent, ACP session and observed input group,
and a retained AGY transcript record. Work observations retain the card,
parent and triggering call along with task disposition, observation lifetime
and coverage. A Codex spawn can identify the child thread before its turn
binds. The retained observation still identifies the original parent turn
and item used to verify any declared parent card and triggering call. Within
the same request, attempt and native root, a bound Codex child thread and turn
identify one card.
An Antigravity command card records its first call and subsequent audit
references in the original request and attempt. The writer links each
observation to the sequence of the committed audit row from which it derives.
History reads and storage inspection fold the original tool name, arguments,
structured output and settlement through that sequence. They verify the
opening or complete snapshot, observation order, ACP root, session, connection
generation, input group and child work segment. Closure retains the outcome
and presentation derived from the committed prefix. Independent tool records
retain their original identity and settlement.
A query attached after the command ID is proved keeps its own evidence
sequence. A launch-linked query must have opened after its launch. The
writer and history check the original openings and the evidence available
when the association was saved. A newer possible launch in the same scope
that opened before the query can block association. History pages select
that scope and sequence window from the original identity claims. The
reader then validates each matching launch candidate, including damaged
rows with recognizable scope or tool name claims. A possible opening in
the window stays a candidate. Named continuations through association
require a proved original opening before they can be excluded as outside
the window. This includes a continuation saved after the query opened.
History reuses an opening's verification across windows in one read.
Complete storage inspection validates each original row. Off-page evidence
uses the full audit row validator before projecting compact fields.
Observations for each linked call advance in that call's own order.
A `tool_patch` retains a structured message body, with omitted
fields unchanged, explicit null clearing scalar fields, and arrays replacing
content. Its original call and the row's `seq` determine where it applies.
A call begins with exactly one tool-use row or complete typed snapshot. At most
one result can settle that call. History and full storage inspection check the
same opening, settlement and source relationships.
ACP omission retains the latest name, raw input and raw output. Native null
retains an earlier value, and the first explicit raw output null can record
that no body was supplied. A provided content array replaces the previous
array, including an empty array. Patches and file observations retain the
original invocation after completion. The session writer assigns the
sequence before sending the committed observation to browsers.
The ACP adapter saves the display body in typed patches after redaction.
Plain read, search and edit output uses a 64 KiB ASCII JSON budget per output
field, and command log text uses 8 KiB per output field. Structured command
evidence, diff paths and resource links keep their fields and are subject to
the whole event budget. An unnamed invocation with a native command output
envelope can show a bounded provisional log. For a shortened preview, the
call index retains and charges the exact redacted observation until tool
identification or call retirement. A confirmed connector publishes that
observation. A confirmed native command uses the bounded log. Exhausting
index capacity reports the existing collection limit.
Equivalent raw output and content blocks share the same body. If later raw
output replaces it, the still-current content keeps its original block order
and budget from its own observation. First classification also applies its
budget to the current raw output and content, and the patch records that new
projection. The patch's `tool_input.output_capture` records the state and
the received and omitted character counts for captured text. A change in
these counts advances the field even when the saved text is identical.
The browser folds this information with the field that supplied the body,
including openings that have an output patch when a turn is stopped.
An ACP settlement records the status, the body source and any independently
verified MCP receipt. The corresponding patches supply its folded display
body. Older settlements with their own bodies remain readable.
Receipt candidates come from the separate, redacted raw and content
observations before display folding. A replacement changes its field's
receipt evidence. Updates to the tool's kind alone preserve both fields'
evidence. Incomplete inspection, conflicting receipts and oversized receipt
IDs can leave verification unresolved while the body follows the normal
display projection. A successful call with unresolved identity can defer
settlement while it has evidence of an MCP invocation or a representable
receipt candidate. Once deferred, it waits until identity resolution or
the original collection cutoff. Field replacements still update the
evidence that the single settlement presents to the HTTP gate. The cutoff
settles any remaining status without a receipt. A capacity rejection retains
the previous accepted observation and any pending settlement.
Versioned record JSON requires unique object keys, finite numbers and complete
original input for an anchor. History and storage inspection use the same
JSON version markers and compare member names in full.
An ACP result may carry `tool_input.native_response_evidence.version` even
when there is no proven native root answer. The version selects strict JSON
for the terminal and its inputs. The evidence separates the terminal attempt
from prior attempts and binds each disposition to the original connection and
an opaque RPC key derived before masking the display ID. Within each connection
each RPC key and each unchanged numeric RPC ID can appear once. The local
choice, actual protocol action and pipe write evidence remain separate. Older
opaque extensions keep their legacy interpretation.
An Owner terminal can reference earlier, ordered, same-session root text.
Even an empty selection requires the original terminal, native root and
attempt evidence, including the original input group for ACP and AGY
transcript sources. New Claude answers also retain the native message ID when
the result verified that message. A retained message ID must match the selected
body, and historical session-only Claude references retain their original scope.
A missing reference makes a successful versioned message answer unavailable.
When a successful Claude message request has no provable native answer
source, its original outcome records `native_answer_source_missing` in
`recording_issues`. Readers report
the answer as unavailable, including when a declared native final answer
could not be saved. When a provider rejects a request without declaring an
answer, the original failure is reported. History selects tool call and work
card associations before loading matched snapshot bodies. History and the committed result reader
retrieve answer bodies by their referenced sequences. Full inspection validates
every retained versioned row. History validates those relations within the
same read snapshot. The committed result reader decodes the saved terminal
outside the database transaction. When an answer needs message bodies, it
reconfirms the original carrier, backend and terminal row in the snapshot
that supplies those bodies. A damaged reference or selected body leaves a
proven outcome readable and the answer unavailable. A history page whose
relation lookup exceeds the decoder's fallback budget returns
`runtime_record_read_budget_exceeded`.
The detail and export contracts retain opaque legacy message kinds and their
payloads. Only `result` uses `final_answer.version` to select the versioned
branch. The committed result reader ignores fields outside the original legacy
outcome and reference models. Versioned `tool_use`, `tool_result` and
`tool_patch` require the original tool-call ID and the appropriate message
role. Codex tool records also require the original item ID. `tool_patch`
always requires versioned metadata. An activity attached to a Claude work
card requires its original agent ID. A versioned terminal belongs to its
native root and requires the original request and attempt IDs in
`tool_input.attempt_context`. A pending Codex work card sourced from the
parent item requires the target and parent thread IDs in `tool_input`, with
the child turn absent or null until it binds. When constructing a typed
response row from a raw kind string,
clients can call
`isLegacyNonterminalMessageKind` to check that the string belongs to the legacy
nonterminal branch. The guard preserves the string and checks the kind alone.
SQLite stores runtime metadata before the message payload. The full verifier
checks that physical column order. Tool-context reads can match a call without
traversing the body overflow pages of unrelated messages.
The writer records scoped Codex, Claude and ACP root answers in the versioned
representation and binds selected text sequences after their append acknowledgments.
When the terminal selects text that was initially observed as progress, the
terminal transaction checks those original rows and changes their purpose.
The acknowledgment publishes the selected references and original outcome.
Reconfirming a terminal checks the saved runtime source alongside its body and
original input context. ACP group answers use the same versioned reference
with the root connection and opening RPC retained in the source. The terminal
identifies the possible writes and effective tail for verification against
the independent set of writes from the retained submissions or their copied
evidence for that attempt. Native receipts and linked correction rows
identify the original request and attempt. Correction rows also identify
the opening RPC. Readers and verification check carrier ownership and the
complete set of copied receipts. A failed group
terminal that declares an opening source also records the original application
session. An Owner-bound versioned declaration still requires its source
metadata when other fields are lost. A copy can validate its opening RPC
and source after the original session has been removed.
Full database backup retains the answer and receipts. Forks verify
their copied receipts. The typed transcript importer marks a scoped terminal
after checking its full opening identity against the sources retained for that
request and attempt. Readers locate correction rows by their opening RPC or
retained member identity as well as by request and attempt, and check the
complete link. A saved opening terminal bounds later reuse of its RPC. The
typed importer checks retained member IDs against the terminal's member list,
then keeps those IDs in the historical correction link while removing execution
fields. Each known member ID identifies one correction row within its group,
including a group whose terminal records a failure without an answer list.
Historical typed transcripts may lack these IDs. A recorded ID must be a
nonempty string. Readers check the same member list and index recoverable identity
claims under every applicable owner, including when an unrelated value exceeds
the decoder's limits. A terminal selecting the damaged evidence must reject
it. Cold reads retain an independently proved failed outcome and report
an invalid reference when member validation fails. Cold reads, history, typed
export pages and verification check the same retained sources. A page indexes
evidence for its terminals once, then
checks each terminal against its own prefix inside the snapshot. Import
provenance follows a later history copy. Account archives exclude both the
chat records and their input receipts. Retained legacy records keep their original
source shape. Codex native tools and work observations keep their native source
fields. Fork and lost-history replay project the final saved tool fields at
the original opening sequence within their selected history boundary. When
the opening falls outside the lost-history window, a visible settlement can
project those fields if its saved output binding selects one of them and the
opening belongs to the same handoff segment. Settlements with independent
bodies retain their saved text.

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
interrupted, while a committed completed snapshot retains its seal. Updates
within one round preserve its stored identity and caller context, including
any conflicting declarations that history recovery and verification must
recognize. Explicit follow-up records the new round's own identity. Legacy
boolean markers are accepted only for reading and never infer completion or get
written again. There is no DDL, format-marker change, startup backfill or new root.
Complete backup retains these session facts; account archives exclude them under
their existing chat/execution-history boundary.

The parent ACP submission retains accepted delegation work in the optional
`client_submissions.payload.delegation_admissions` array. Each entry contains
the child session ID, work ID and whether the parent request is verified as
the direct caller. The direct entry commits with the accepted original child
input after checking the active round and account. Later rounds and child
deletion leave that entry with the parent. A verified original ACP tool receipt
settles the work for history recovery.

An independently authenticated human delegation marks the selected round
snapshot with `human_caller` and its accepted initial or follow-up child input
with `client_submissions.payload.delegation_human`. The child input retains the
source across later rounds. Such an input has no ACP dispatch to settle.

Older accepted child inputs can use the matching round snapshot. A round
replacement preserves an ambiguous caller reference or a conflict with a
parent declaration as `client_submissions.payload.delegation_caller_conflict`
on the matching accepted child input. The boolean true marker commits with
the replacement. Cold resume and complete verification read it even when
a later work round is active.
Before deleting a child, storage checks its original work and caller identities.
When they agree, the deletion transaction preserves remaining admission
evidence with the parent using the same check.
An entry with unknown caller uses the last preceding parent submission only
as an ordering bound. Complete verification rejects duplicate declarations,
multiple owners for one round and conflicts with surviving child records,
including a different request or repeated identity members in the matching
round's caller reference. For cold resume, ambiguous caller evidence keeps
HTTP MCP restricted while chat can continue.
Complete backup retains the entries with the parent input. Account archives
exclude them with the rest of the conversation. A child deleted by an older
writer can leave too little evidence to reconstruct a historical admission.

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
Target reservations, cleanup tasks, confirmed row deletion and process-group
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
entry carries its own prompt response stop reason. An optional
`response_error_code` or stop reason can also preserve a matched response
while acceptance is unknown. The optional `write_order` preserves the steer's
position behind the opening. The values run from 1 through 255 and are unique
within the original execution attempt. Older entries may omit these fields.

The verifier checks typed entries, input association, attempt uniqueness and
transport ownership against the joined session's backend. A rejected or unsent
steer returned to ordinary dispatch retains its original proof beside the later
attempt. Its current receipt and execution owner govern any recovery notice.
Empty legacy evidence stays empty, and a local write or old receipt still
provides no new native acceptance proof. See
[native input reliability](input-reliability.md#saved-inputs).

The [Compact result contract](#retained-compact-results) describes inspection of
retained native maintenance outcomes.

App Server outcomes contain nullable `final_answer` and `native_status` within
existing result-message JSON. A versioned `final_answer` contains the original
attempt, the bound root thread/turn source and ordered original message seqs.
Each referenced body row supplies its own item identity, and a terminal can
reference several items. The retained legacy reference has root thread/turn
and ordered message seqs. Both shapes refer to the original bodies. `native_status`
retains completed/failed/interrupted provider evidence independently of the
Owner's business outcome. This adds no column, storage root or format transition.
Missing fields remain legacy records. Result readers validate referenced rows in
the same session/request/attempt and report invalid or required-but-missing
refs explicitly. Typed transcript import validates explicit legacy and
versioned references before installing history. An empty reference list is a
legal empty answer. They never repair a bad reference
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
session to reconstruct text. Each rewind keeps copied native delivery evidence
and shows carrier settlement only if its terminal is inside the copied boundary.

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
No historical relationship is inferred from working directories.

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

Wiki format 17 records the HTML extraction rule digest as `extraction` in each
applicable `source_confirmation.checks[]` entry of the operation receipt.
It binds the pipeline, format parser and HTML body versions. Online readers,
recovery and offline verification accept historical entries without this
field and require 64 lowercase hexadecimal digits whenever it is present.
They validate each confirmation against its recorded article observation.
Each checked ordinal must occur only once and identify the recorded occurrence,
binding and target document. Keep the checked revision and location even if
the article or target has since changed.

Before extraction digests, writers could store an empty expected revision or
match a blank locator to an empty heading slug. Retain those strings verbatim
even after a newer check upgrades the ledger. Such checks report
`version_unknown` and require review. New confirmations require the actual
source revision and a nonblank location.

The first receipt with an extraction digest raises the `registration_config`
protocol to at least 2 in the same transaction. Registered Store admission,
recovery and offline verification accept 1 only without extraction digests.
A reader restricted to 1 must refuse the
ledger once 2 is recorded. Preserve the marker and recover forward. Older
receipts retain their original occurrence, location and outcome. Missing or
changed extraction evidence requires rechecking the current HTML passage.

The first job with a `command_note` raises the same reader requirement to 3
in its admission transaction. Both direct and checked submissions follow this
rule. A rollback also rolls back the marker. Later source confirmations keep
the higher requirement. Registration, recovery and offline inspection refuse
a lower marker with a retained note. A reader limited to 1 or 2 must refuse
the vault because it would omit the human constraint on resuming the job.
Preserve the marker during account transfer and recover forward with a reader
that understands the note, even after the original job has settled.

The first managed source ownership record raises `registration_config` to 4
in the same transaction. Preserve the requirement for retained history,
recovery inputs, trash and account moves. Later writes cannot lower it.

A historical restore with a file effect raises `registration_config` to 5
with its prepared operation receipt. Recovery of an ambiguous legacy restore
also raises the requirement when converting the original receipt. The reader
requires and validates the original change, document identity and selected side
before consuming its retained effect. The change and receipt both retain the
canonical reason `Restore <change_id> <side> as a new revision`. It must agree
with the structured selection even when separate proposals have identical
content. A restore with an observed file effect
retains the original parent directory identity for namespace sync during
recovery. Identified legacy restores retain their original selection as pending
when the ledger lacks an effect record.
Keep this reader requirement and the original receipt through recovery and
ledger transfer. An unresolved prepared restore remains a pending write for
account export.

While creation of a previously absent file awaits settlement, the recorded
file stamp reserves its first binding for that restore transaction. Ordinary
indexing and reads defer publication of that file. Independent files at the
path can still be indexed. An applied receipt and its bound ID allow indexing
to finish after the file event has been consumed or after a restart. At
startup, retire empty-key placeholders without a published projection.
An older creation receipt can survive a deleted binding, even when the file
was never indexed. Keep the history and original ID as a tombstone. For a
current ordinary creation, preparation raises `registration_config` to 5
and retains an unbound document ID. The `creation_effect` field starts as
null. After directory sync, the writer verifies the installed file against
its staging handle and records the file stamp together with the first path
binding in one transaction. Indexing cannot establish or update that receipt
evidence. Recovery requires the original receipt, binding, stamp and revision
to agree before applying the creation. A preparation with missing or unproven
effect remains interrupted during recovery. Account transfer retains the
settled receipt and its original observation.

Recovery classifies current receipts by their structured operation and
effect fields, including a creation effect whose value is still null.
When a current save uses a reason formatted like an old restore selection,
the writer records `ordinary_save` and raises the reader requirement to 5
with the receipt. Interpret the reason as a restore selection only for
eligible legacy records without a current operation discriminator.

Application changes use `external-change.json` v3. When a verified trash
restore has no retained document ID, assign one to the confirmed file in the
transaction that writes the history, indexes the file and consumes the trash
record. On replay, the original committed history determines the document ID,
including when the archive started without a binding row. Recheck that
binding after applying filesystem observations and retain the journal if the
binding has ended or changed.

During withdrawal of a verified unchanged intent, `external-withdrawal.json` is a second hard link
to that journal. Before unlinking the primary name, commit `registration=2`
with `external_withdrawal=1` to exclude older readers. Recheck the filesystem
and restore the primary link on disagreement. After a crash, recover the
primary name from the same inode, rejecting conflicting identities. Remove
and sync the guard before restoring `registration=1` and dropping the
temporary marker. This never changes `registration_config`. Preserve pending
evidence for [offline review](../local-wsl.md#review-wiki-delete).

Retire original writers and block starts before taking offline installation
ownership. Inspect committed data, including WAL, against the complete admitted
source and candidate declarations. The candidate's read-only verifier checks
structure, integrity, foreign keys and typed retained facts; a matching marker
alone is insufficient.

The main database stores the optional `tool_input.root_block_seq` on committed
ACP root text for [browser reconciliation](frontend-transcript-view.md#浏览器有界预览与按需全文).
The open preview exists only in memory. The ACP group reader checks original
opening and member identities under the [recorded contract](inline-steering.md#antigravity-acp-input-groups),
including `agy-negotiated-v1` and `agy-configuration-v2`. Run complete offline
verification before rollback. Ordinary startup alone can miss incompatible
coverage values. An installation
observation establishes history membership independently of delivery.
A destination still awaiting its human opening requires a fresh review
when the target computes a different source revision or the physical
directory changes. Account exports omit these chat and execution records.
Use a complete backup and isolated restore to verify their readers.

A rollback target must also understand the retained records' semantics.
Check group answer references, history installation evidence and any
pending conversation handoff bindings with that target's readers and
offline verifier. An older reader can accept a layout while selecting the
wrong result or omitting a first-write check. Preserve the current data
and recover forward when the target cannot honor those facts.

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

The publication recovery point covers the durable resources changed by the
conversion. A main-only conversion needs a detached main database snapshot
with committed WAL contents, the compatible prior release, and the existing
configuration and master-key bindings. Wiki, application, workspace and native
provider data keep their existing bindings. Writers of those resources enter
the conversion's stop scope when the conversion touches their data. Complete
installation recovery follows the separate
[backup and restore guide](../backup-and-migrate.md#complete-backup-and-restore).

The current reader accepts main format 20 and Wiki format 17. Startup and
account import cannot upgrade a previous format. A 19 to 20 handoff requires
a separate offline publisher that verifies the source with its original reader
and the replacement with the target reader. After taking the
installation lock, service startup, offline ownership and managed setup check
for `<resolved-db-path>.publication-start` before using the installation.
Any entry, including a dangling symlink, or an error checking it blocks access.
Leave the receipt and recovery files intact. Only the original frozen release
can complete the [reserved handoff](../local-wsl.md#发布中的存储迁移).

Publication checks current storage and saved application resource bindings
before switching releases. Preserve report files, evidence, custom directories,
ownership markers, links and historical messages. Legacy report submissions
remain readable and dismissible by their original identities, including after
unarchiving a session. Recovery cannot enqueue them again.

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

失败任务在终态事务中用条目 `worker_request.pending_archive_dispatch` 保留待归档的派发代次。
恢复核对原任务、尝试、代次及会话，归档收尾按原派发清除标记。完整任务的条目与
详情的 `execution` 可带该字段，核验输入的比较排除整个执行引用。账户导出与导入
保留原 Wiki 台账和待办标记，迁入后仍可查回原派发。

对已有文档，只有仍持有写入权的 History 在替换前核对目标或辅助导航引用源失败时，
才可把本次准备记录的 `changes.status` 写为 `rejected`。保留原收据、提案和人工版本。
拒绝记录与冲突记录使用相同的正文保留规则。未解决时两侧正文保护 90 天，
未落地的提案不占普通历史版本名额。人工恢复成功后结清原记录，结束提案的特别保护。
重启不能从文件差异推断未写入。旧 `conflict`、`interrupted` 和未结清的
`prepared` 发布仍须按未知效果处理。预留新页另受原创建绑定约束。
备份和账户搬迁原样保留变更与收据，旧读者按未应用记录保守阻断。

任务 items 使用原 JSON 列的版本1与当前状态/执行阶段；业务 Python/SQL 不解释
历史编码。每批 ExecutionRef 固定原 attempt/session/request，同一 attempt 的多批
不能混结算。收据精确匹配保留原入队序号，job_id 只作来源坐标；普通删除、替换
和语义改写仍撤销失效证明。bound 创建证明、applied/indexed、正文及仍需的来源
和 receipt 独立保全。任务实体缺失时原聊天只保留已提交摘要，不另存请求档案；
旧 attempt 控制冲突为409。

任务首次接纳时，定点维护的可见附言随原任务保存在 `jobs.payload.command_note`。
它是可选字符串，旧任务缺省无附言。待处理材料合并时核对附言，恢复沿用原值，
不从新请求重建、不作为写入授权。在线读取、离线存储核验与账户搬迁使用同一解码，
类型异常时保留原证据并拒绝使用。搬迁随任务原样保留，不重写附言中的路径。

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
| Raw session bindings and Agent field checks | `tests/test_storage_publication.py` |
| Account transfer scope and service path ownership | `tests/test_storage_publication_account_transfer.py`, `tests/test_storage_publication_service_paths.py`, `tests/test_application_portability.py` |
| Saved runtime evidence, history lookups and projection recovery | `tests/test_storage_publication_runtime_records.py`, `tests/test_storage_publication_history_reads.py`, `tests/test_storage_publication_history_projection.py` |
| Current messages, native evidence and committed outcome references | `tests/test_native_input_evidence.py`, `tests/test_session_results.py` |
| Archived projections and range reads | `tests/test_archive_reads.py`, `server/db/sessions.py` |
| Collection, exclusions and restoration | `server/portability.py`, `server/db/portability.py`, `server/wiki/portability.py` |

Verification policy lives in [testing](../testing.md). An isolated storage check
does not establish that a running installation was converted or released.
