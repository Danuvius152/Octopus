# 输入接纳、原请求完成与恢复

> **Status:** implemented — 持久输入、原请求完成与问题结算、公共返回接管及显式恢复。

| 任务 | 首读范围 | 扩读条件 |
| --- | --- | --- |
| 接纳、重复提交或显式恢复 | [回执](#receipts-and-results)、[HTTP/WS](#http-and-websocket)、[保存的输入](#saved-inputs) | Codex 写入证据见[首输入](#codex-native-input-evidence) |
| 完成消费者或 Owner 失败接管 | [原请求完成](#原请求完成与失败交接) | 需要退出证明再读[原执行观察](#原执行的观察)及[Harness](harness-layer.md#execution-and-resources) |
| 读取 App/委派回复正文 | [原请求结果](#原请求结果读取) | 按需查[App 答复与刷新](app-agent-access.md#reply-selection-and-conversation-refresh)、[Codex 最终正文](codex-backend.md#root-completion-and-selected-answer)或[AGY 输入组](inline-steering.md#antigravity-acp-input-groups) |
| 问题回答、到期或无人值守等待 | [问题结算](#问题结算)、[交互策略](#原工作交互策略与等待) | MCP 清理归[Harness](harness-layer.md#mcp-question-retirement)，原生写帧归[Codex](codex-backend.md#native-question-control) |
| BG/委派返回 | [公共返回接管](#公共返回接管) | 改来源材料、重试或恢复才读对应领域合同 |
| compact | [原生维护输入与 AGY 命令检查](#native-compaction-requests) | 其余协议及效果证据见[Codex](codex-backend.md#native-compaction)或[Claude](harness-layer.md#claude-native-compaction) |
| 逐票清理模型历史、核对交接 | [票间交接](#ticket-handoffs) | 结票、独立 Vera 和批次验收归[逐票规程](../agents/issue-tracker.md#implement-tickets) |
| 聊天或应用修改框刷新恢复 | [浏览器文本草稿](#browser-text-drafts) | App 回执及弹层寿命归[列表与视图合同](frontend-interaction-state.md#应用修改草稿与视图寿命)，聊天归[共享聊天稿](frontend-interaction-state.md#共享聊天文字与操作寿命) |

The database owns the complete accepted input and its execution status.
SessionOwner decides when it can run. Acceptance commits the text,
attachment identities and byte hashes, request context, source, order and
stable identity together. The dispatch queue holds an identity and display
projection; execution reads the saved input. Model and tool effects begin
only after the claim commits.

Manager construction, listeners and in-memory inspection need no database.
Execution admission opens only after initialization, input recovery, session
loading and incomplete-fork recovery all succeed. An assigned database pointer
alone proves no readiness. Uninitialized, initializing or failed recovery returns
an explicit `service_not_ready` refusal without saving, queueing or spawning the
input; its identity may be submitted explicitly after the condition clears.
Status queries in that phase are unavailable, rather than proof that an input
does not exist. Shutdown remains a separate admission condition and existing
accepted identities retain their original receipts and content-conflict checks.

All input sources use this boundary, including internal messages, inline steer,
one-shot schedules and their new sessions, application turns/builds, independent
task returns and explicit input recovery. Both queues hold only pending identity
and display/scheduling projections; execution and steer preparation reload the
saved content and attachment evidence. A retained unstarted claim may continue
only in its original process generation before frame delivery. Restart unknown
and uncertain steer inputs never acquire that permission. Required attachments
are rechecked at claim; a changed file rejects execution as a whole. Once an
input is accepted, missing or untrustworthy storage fails its original owner;
there is no in-memory execution or successful-completion fallback. Resource
retirement and empty-manager shutdown still run under their own lifecycle.

## Receipts and results

Supply one `client_request_id` for an input, and retain it when confirming a
lost response. Repeating the same identity and content returns the original
fact; different content conflicts. An explicit refusal creates no input row,
so the user can retry that identity after fixing the cause. A response or
execution whose result is unknown must be checked under its original identity.
The browser uses cryptographic randomness and preserves the draft if none is
available.

| State | Meaning |
| --- | --- |
| `pending` | Accepted and not yet claimed. |
| `running` | Its execution claim committed; this alone does not prove model delivery. |
| `done` | Settled. Read `outcome.status` for the business result. |
| `withdrawn` | Withdrawn before execution; eligible inputs can be restored for review. |
| `unknown` | Execution or delivery cannot be confirmed; no automatic replay. |

Ordinary messages, compact and continuation share the browser receipt classifier.
Ordinary and continuation sends receive their direct receipts over WebSocket.
The shared HTTP reader handles compact POST and confirmation GET by original
session and client ID. Accepted POST receipts and all GET receipts require the
original wire operation. An explicit pre-admission POST refusal may omit it.
Continuation confirms by message operation with a ten-second GET deadline.
A mismatched or unreadable response leaves the original submission unknown.

After explicit refusal, ordinary messages and continuation keep the original
submission for user-directed recovery. Compact restores editing only while the
original draft version matches. A withdrawal is eligible for recovery when
`recoverable_input` is present. Recovery uses the original submitted text and
attachments. Withdrawn compact or an input without that evidence remains
read-only. Pending, running and done retain the original execution and outcome
fields. Unknown results retain their draft, attachments and original ID for GET
confirmation.

Delivery evidence has its own `delivery_state`. An uncertain steer remains
unknown even when the carrying request has a successful result. A completed
ACP group answer can be read under its original opening even when the
opening's delivery state is unknown. The result reader requires the saved
opening response, the same attempt, root, connection and RPC, and the
committed result and body references. Each steer still needs its own delivery
evidence, and history installation and managed work consumption continue
to use original input evidence. See [ACP input groups](inline-steering.md#antigravity-acp-input-groups).
For ordinary single-input execution, the exact terminal and input settlement commit in one
transaction. Notification failure cannot reverse a committed outcome.
For ordinary Codex App Server, `native_inputs` separates accepted native steer
from its carrier's business result. Accepted does not prove model processing,
even when the carrier succeeds. Only a proven unaccepted steer may return to
the ordinary queue under its original identity and order; unknown inputs stay
out of automatic dispatch. Details and target qualification follow
[the native input contract](#codex-native-input-evidence).

First-input [history replay](session-rewind.md#history-replay-and-first-turn-state)
has a separate installation fact. The original input recorder commits matching
resumable identity, delivery and replay consumption in one transaction, preserving
its business outcome and durable fork evidence. Native acceptance alone does not
establish that fact. The Owner re-reads continuation/replay/metadata before prompt
construction and recovery classification, so a lost notification cannot wrap
history again. Possibly sent but unconfirmed replay prevents automatic next input
or internal continuation, including restart; definitely unsent replay is retained.

On restart, unclaimed inputs become withdrawn and claimed inputs become
unknown. Missing legacy payloads and completed legacy rows without an exact
terminal remain review-only. Historical refusal receipts stay read-only.
Managed startup retirement and current-generation retirement keep their
existing authority; hiding a saved input proves neither execution exit nor
permission to dispatch.

## Same-directory conversation handoff

`GET /api/sessions/{session_id}/handoff-draft` builds an editable draft from
saved evidence. A recovery notice can select the blocking request and attempt.
The draft identifies the original goal, directory, evidence, changes, unresolved
inputs and effects, next steps and gaps in the bounded read. Both session
creation routes keep the reviewed source revision separate from the draft.
The preview is read-only. A separate bounded lookup locates the selected
goal and message even outside the latest 64 records. The draft labels nearby
human context and marks excerpts and omitted entries, including unresolved
inputs beyond the first 16. A later successful attempt cannot settle an
earlier one. Copies carry only observations in their retained prefix, keyed
by source session, opening, attempt and member. They convey no execution
rights.

During creation the source Owner can verify missing installation evidence
under exclusive observation. Its transaction checks the old revision and
advances the affected submission version only for a changed fact. Creation
rebuilds the draft against the returned revision and checks it again when
binding the destination. This revision includes the physical directory's
device and inode. Editing the draft leaves the binding intact. Creating
the new chat sends nothing to a model.

Admission checks the human opening against the original source and destination.
The original writer checks again in the transaction covering the first business
write. It verifies current authorization, directory, the selected source revision
and retirement of the original managed writers. A new attempt in the original
conversation changes the revision even when the selected request is older.
For ACP groups the revision also binds the selected terminal's content,
runtime metadata and tool input, including its exit and effect evidence,
along with the verified text and the results of the group and body checks.
For an original group the revision also binds the selected attempt's
installation check and unverified members, even without a final answer.
If the wider history scan reaches its budget, the draft and new session
keep the unverified members already identified for that attempt. The
draft also reports that the scan was incomplete.
An in-place change that invalidates a confirmed installation requires
the user to review a new draft before the first business write.
Revalidation uses the draft's 64-row window and 16 KiB per-row limit for
recent context. The separate selected-message read limits the content and
tool input to 1 MiB each. A missing or ambiguous binding cannot be repaired
by substituting a nearby message.
A receipt can establish the selected goal independently of a different
attempt's terminal.
If a correction conflicts with a verified opening, the draft keeps the
independent outcome and flags the answer and group history as unverified.
The user can review the updated draft and send it under the new revision.
Managed startup can establish retirement of an earlier generation. Without
that proof, the check needs evidence of the relevant process groups' exits.
An active or retiring writer, a changed source or an incomplete check stops
the write and leaves the draft recoverable. The check cannot establish the
state of external writers or settle the original input's effects.
An incomplete history scan still allows draft review and creation of an
empty destination. Both admission and the first business write require a
complete history scan, including when the destination already holds the
reviewed source revision.

After a lost admission receipt the browser checks the same client ID.
Once account identity is known, the current tab merges outstanding openings
by destination and client ID independently of text edits. A response can
consume only the matching version. Confirmed deletion clears that session's
text, attachment references and pending IDs even with the editor unmounted.
Archiving or a failed deletion preserves them.

Closing an unused ID and admitting a late submission compete in one transaction.
An existing ID returns its own facts. Otherwise closure requires the
[opening binding](current-storage-format.md#json-facts-and-unknown-values)
or a confirmed human handoff opening in the same destination, even when
another tab already consumed the binding. A missing lookup alone keeps
recovery available.

## Ticket handoffs

Octo 开始批次前调用 `mcp__ask_agent__begin_ticket_batch`。SessionOwner 把登记存在当前已授权的人类输入中，重复登记返回同一个原请求 ID。按逐票规程结票后，在同一聊天调用 `mcp__ask_agent__handoff`。首次传入票据中已记录的 `handoff_id`，以及含 `spec`、`accepted_ticket`、`candidate` 和 `next_work` 的 `pointers`。接到 `registered` 后结束原轮。新一轮只传原 ID 核对回执，收到 `started` 后按 ID 定位票中对应条目，记录确认，再从下一项工作、对应规格和固定候选开始。遇到依赖核对、检查证据复用、恢复或批次验收时读取相关前票证据。相同 ID 和登记材料对应同一输入，提示文字不参与新登记的身份比较。旧登记按保存的四个指针核对带参重试。浏览器的提交状态接口也可用 `handoff:<id>` 查询。

原批次的人类请求是续办的授权依据。人工补充默认适用于当前票，范围不明时沿用这个默认。Octo 通过可选的 `pointers.human_scope` 带走明确跨票的要求，传入完整 `message` 原文和 `carry` 中的原文条款。适用于批次的要求用 `batch`，只适用于下一票的要求用 `next`。Owner 从已确认的人工输入校验精确、不重叠的引用。重复文本用 `start` 给出从零开始的 Unicode 字符位置。

Octo 根据完整消息判断哪些要求及限定语一起适用、哪些可以单独引用，并选择每项的有效期。引用须保留相关的条件、否定、例外和跨句限定语。发现遗漏或校验失败时，在当前票修正并用同一个未登记 ID 重试。原有 `answered_progress_questions` 仍可标记整条只询问进度的已答消息。

明确适用的限制若无法独立摘录，Octo 用 `hold: true` 引用能辨认操作的原文。接收票获得原消息序号和须暂缓的操作，其余已授权工作继续。首输入、恢复回放和自动回执采用适用的要求，只给下一票的要求在再交接时到期。混合消息的知识来源要求随适用的前导命令一同保留，单独一行的 `/wiki` 命令可随适用要求摘录。完整人工原文保存在聊天与授权证据中，运行时权限仍依据已确认的原请求和控制核验。

旧 ID 的登记材料和已发送快照仍可核对。缺少已验证位置的旧摘录在当前回传和历史回放里指向原消息，提醒暂缓相关操作并继续其余授权工作。下一次登记会返回已确认原文、输入 ID 和先前的摘录，由 Octo 重选适用于接收票的所有条款，包含空选结果。修正从接收票的启动回执生效起适用，原回执仍按原边界查询。复制历史中，旧展示如果与其来源身份绑定的批次原请求一致，可直接回放该请求。失去摘录依据时，回放保留交接位置和票据入口，相关操作须核对原限制。

SessionOwner 等原轮成功、旧 Harness 和读写资源退出，复核原人类请求及已确认的修改，再保存续办输入和清理边界。原聊天、工作目录和可见记录保留。Codex 新建原生线程，以该首输入的接纳凭证确认。Claude 新开进程，以新历史中匹配的消息 UUID 和正文确认。该执行查自己的原 ID 时，会短暂等待首输入证据落盘，超时保持 `unknown`。回放和历史失联恢复从所选范围内最后一次交接开始，其中保留当时的人类约束。

Antigravity 的 ACP 原生接纳使用对应 `session/prompt` 响应。重叠输入还需要该输入的独立接纳证据，历史安装沿原输入核验。响应仍在途时，源端可以登记精确绑定到原执行和输入的 `handoff_intent`，工具返回 `registered` 和 `pending_validation`。原轮成功、依赖输入逐条获得原生接纳且旧写者退休后，Owner 复核当前授权和原文条款，再激活交接。Stop、失败、拒收、投递未知或授权变化会使待核验提案失效，保留原编号和原因。`begin_ticket_batch` 与 `finish_ticket_batch` 遇到仍在途的人工 steer 时提示等待。

AGY 写点复核该次运行的资格修订。资格失效后，已证明未发的输入按原身份和顺序返回普通队列。Owner 保留同目录和仓库的已捕获 Git anchor，普通派发重新核对目录授权。可能已写或已关联原生响应的输入沿原 RPC、写序与授权证据结算。当前连接的资格独立于原组证据，详见[轮内引导合同](inline-steering.md#current-capability-and-delivery)。

离线核验分别检查领域回执、在途意图及正式采纳记录。正式采纳仍须满足原
输入、原执行和终态的证据条件。完整恢复保留原聊天中的证明、启动回执和
未知状态，启动后的 Owner 依据当前执行授权决定是否接纳新工作。

接收票在新原生会话已进入首输入路径后可以记录 `handoff_start`。`started` 允许接收轮开始本票工作、登记正式评审，或在最终验收阶段关批。工具和浏览器仍分别展示原生投递状态，成功的原生接纳才设置 `fresh_native_id`。已经启动但缺少接纳证明的 opening 仍形成历史边界。正式评审等自动回传只有在原 opening 已获原生接纳且原接收轮成功结束后才能启动新模型轮，否则结果保留在原任务。

边界前的 BG、委派和 Wiki 结果留在原任务中供查阅。已登记批次的自动回执等当前输入结算，Owner 接纳时复核原人类请求和所有已确认的修改。交接登记期间的暂时忙碌沿用各来源的重试规则，边界提交后关闭旧票的自动返回。Stop 和另发独立人工消息可中止待交接工作及旧批次的自动回执。Owner 在启动和解除归档时根据最新独立人工消息恢复有效登记。未发送的 steer 成为独立消息时，领取事务同时更新原回执与执行归属。Owner 收到提交确认便撤下旧批次引用，附件和 Git 准备继续异步执行。处理 Stop 时先对当前执行发起停止并关闭写入，再于返回回执前更新有效登记。SQLite 只允许更新仍属最新独立消息的登记，覆盖领取已提交但回执未到的情形。旧批次回执解除归档前也复核原授权，已停止或被替代的批次结果仍可在原任务查阅。普通独立委派沿用原请求返回合同。

最后一票交接的 `pointers.next_phase="final_acceptance"` 在接收票达到 `started` 后生效，省略该字段表示接收方是实施票。正常关批要求该批次仍有效且已确认进入最终验收。遇到待处理的人工输入，先判定其范围并处理。独立发出的同批补充通过 `mcp__ask_agent__adopt_ticket_batch_update` 绑定到原批次，Owner 核对原文与当前输入。Octo 记录最终检查及已授权交付的结果后调用 `mcp__ask_agent__finish_ticket_batch`。Owner 持久关闭该批次的自动续办，同一关闭请求可重试。尚未写入主聊天和关批后才到达的结果保留在原任务，重启后仍按关闭状态判定。

排成独立轮的纯进度询问使用 `mcp__ask_agent__adopt_ticket_batch_update`，传入完整原文及 `progress_only: true`，随后在该轮答复。含有要求、限制、命令或附件的消息按实际范围处理。Owner 在确认投递后持久保存分类。同类确认可以重试，分类一经保存即固定。询问保留原聊天记录、执行授权和接纳 steer 的原有条件。原批次重建授权时跳过询问正文，仍核对同轮内所有已确认的 steer。限批可以引用同轮已确认的限批 steer，进度询问继续按自己的执行授权答复。后台结果在当前输入结算后沿原授权回传。重启时，已保存的分类可作为回传证据，答复执行仍按自身的投递和终态判定。Stop 仍可持久关闭原批次。

用户要求验收当票后停止时，Octo 在该人工轮或已确认的 steer 中用原文调用 `mcp__ask_agent__limit_ticket_batch`。在范围判定期间，尚未写入对话的旧复审等当前人工输入结算，已接纳的输入沿原回执等待。Owner 检查当前作用域和精确的人类输入，在同一事务把当前批次限制在当票验收，并登记采纳的输入归属。它撤回待启动的交接，关闭该批次的新交接，保留当票验收所需的自动返回。独立任务结算后旧回传失效，显式 Stop 也能在范围判定期间关闭旧批次。已越过交接边界的回执保留在原任务。Octo 记录当票验收后调用 `mcp__ask_agent__finish_ticket_batch`，关闭该批次的后续回执并报告结果。重启和解除归档按保存的原请求及范围恢复这项限制。

ACP 在途的 `limit` 或 `adopt` 先记录 `ticket_instruction_intent`。文本匹配多个输入时，工具列出候选 ID，调用者传 `input_id` 指定确切输入。已生效的限批可用同一指令重试，选用更早的指令会被拒绝。待确认的 `limit` 立即阻止新交接。纯进度问题可同轮答复，其他补充提示「已登记，等待本轮确认」，随后结束本轮。Owner 在原输入获确认并选择成功终态后，复核批次、指令和授权，将终态、载体、意图和正式范围同次提交。结果条从已提交的终态显示「已纳入后续批次范围」或「补充未纳入」，历史重读沿用同一结果。已处理的提交可重读，重启仅对账原有证据。

手动 compact 沿用当前批次授权，等待正在执行的工作及其资源结束。已排队的 compact 按原队列优先级先维护旧原生历史，Owner 再复核待启动的交接。交接已占用执行位时，compact 等有新原生历史的确认才能登记。inline steer 会撤回待启动交接，让原轮处理新约束。补充已确认且原授权仍有效时，原轮可用新 ID 重申同一边界。旧 ID 保留 `withdrawn`。重申要求旧交接明确未发送且无首输入或可能发送的证据，其他冲突返回原编号。

重启时尚未领取的登记，以及 Claude 已领取但尚未越过首输入写前记录的交接，查为 `withdrawn`。后端准备失败且明确未发送时，回执为 `failed` 或 `withdrawn`，保留原失败，新的人工授权仍可继续。可能已发出而缺少确证的输入保留 `unknown`，继续阻止本批次内的交接。重启后沿原 ID 查询已提交的证据。若 Claude 在写前记录之后、首输入证据提交之前退出，原进程的消息 UUID 与正文绑定已失去，回执保持未知。

独立人工消息登记的新批次可以申请自己的交接。遇到旧批次的 `unknown` 时，Owner 要求旧交接有持久终态、原写入方已退出，且当前原生历史与旧交接的前一段历史及所有已知目标线程独立。历史回执保留 `unknown`。重启时没有持久终态的交接继续阻断。聊天中单列交接消息，便于回查编号与材料。双后端的首输入、停止、重启、重放和迟到返回由 [ticket handoff 回归测试](../../tests/test_ticket_handoff.py)覆盖。

<a id="browser-application-text-drafts"></a>

## Browser text drafts

Validate each stored key independently. A read failure can be retried and a
write failure has its own warning. Let the user copy damaged fragments before
discarding them. Confirm the account, original bytes and current draft again
at discard. Preserve valid receipts and newer edits before retiring an old
key. Discard sends no message, withdrawal or upload. Check recognizable
pending receipts only under the original session and request.

Attachment recovery checks rejected files, existing bindings and in-flight
uploads before transferring files to the destination session. A rejected
file alone can still block the transfer. Re-upload available files only to
that destination and request missing files again. Late responses must still
match the account, session, request and draft. Recovery never submits the
message.

`textDrafts` saves application-change and ordinary chat text in the current tab's `sessionStorage`.
Its versioned namespace keys contain the confirmed stable `identity.user_id`,
draft kind and object identity: `application` with App ID, or `chat` with `shared`.
Chat keeps one shared text across session switches and view remounts, rather than
one draft per conversation. App drafts contain text only. Chat also keeps
opening receipts and recovery metadata when present. Runtime draft
versions and record identities prevent an old acknowledgment from clearing a
new edit, but are not persisted or interpreted as server receipts.
`accountGeneration` retires runtime ownership and is never the cross-refresh
account key.

Restore waits for confirmed account identity. A null identity during startup
does not mean logout. If the user edits before identity arrives, the new version
wins over stored text and is saved once identity is known. Edits and clearing
write synchronously rather than waiting for an effect or unload callback.
Restoring saved text can change the text without incrementing its runtime
version. Async draft consumers must observe both changes; a version-only guard
cannot protect a just-restored draft. History's full-body read and saved pre-walk
draft follow the [composer contract](composer-and-time.md#composer-history).
Token/account changes clear the previous draft namespace, including entries for
Apps not opened in this page lifetime; identity confirmation removes entries
belonging to other accounts. Confirmed App deletion also clears an unopened
App's saved text, including when identity has not arrived yet.
Confirmed deletion removes that session's opening receipts and clears a
draft bound to it even while ChatView is unmounted. Unbound shared text
clears on deletion of the active session. Navigation and same-session edits
retain a recovery binding. Explicit discard or independent editing in
another session releases it.

Recovery binds the target session, original submission when present, required
file count and matching draft. The tab keeps no file contents. Reattach all
required files before manually resending, including for a file-only opening.
Pending identity or receipt reconciliation blocks recovery and upload. Submit
a new ID with the original recovery source. Check that new ID if admission
is unknown. Refusal preserves the editable draft and acceptance consumes only
the matching version. Old `source=research` receipts can be queried or
dismissed but never recovered. The admission transaction rejects stale
recovery clients before linking or queuing a successor.

At App submission, the captured version immediately leaves unsent-text recovery.
Its in-memory text remains available while the result is pending or unknown;
later edits are saved as a new unsent version. A matching success clears only
its own version. Refresh never restores busy/error or an old operation's rights,
and never sends or replays work. This browser text copy is separate from saved
accepted inputs, unknown submission observation and explicit input recovery;
it cannot establish whether a build was accepted or completed. App submission
and view ownership follow the [App draft contract](frontend-interaction-state.md#应用修改草稿与视图寿命).

Ordinary message sending records an isolated local receipt (`kind: "message"`,
`ordinary: true`, `originalDraft: false`) in `chat-lookups` before emitting the
WebSocket frame and clears the composer and saved text synchronously; storage
write failures show a non-blocking warning. While the live send waits on a
healthy connection its confirmation banner stays hidden. Live admission settles
silently without touching newer edits; live refusal clears the duplicate block
and shows one retrievable card; unknown or dropped responses keep one
confirmation card; withdrawn inputs produce one recoverable or read-only card
(noting original attachment counts when file bytes are absent after refresh).
Submitting an identical `(session, text, ordered readyAttachmentIds)` while an
unconfirmed ordinary receipt exists raises an explicit error requiring review
first, while distinct messages send independently.

After a page refresh, once identity, connection and the target session are
ready, each unconfirmed ordinary receipt triggers at most one read-only `GET`
admission check per load (`[accountGeneration, sessionId, clientId]`, never
replaying WebSocket frames or POSTs). Overlapping automatic and manual checks
share the same in-flight `GET` (`[accountGeneration, token, sessionId,
clientId]`). Settled replies clear silently; `404`, withdrawn, unknown or
failed checks stop automatic retries and keep the card with manual recheck,
copyable message text, attachment-count notice and an explicit "Discard local
tracking" action (which removes only that local tab record without proving
server non-receipt or cancelling submitted work, and warns on storage write
failure). Handoff, AGY, Wiki and salvaged `lookupOnly` receipts retain their
existing rules and never offer local tracking discard. `/compact` immediately
consumes the submitted version for refresh recovery,
while retaining its in-memory command during observation or unknown admission.
Acceptance clears only the matching original version; later edits, even identical
characters, remain unsent text. When its composer retires, a still-consumed command
is cleared so remount cannot present it without the original confirmation context.
New edits survive that cleanup. Refresh cannot restore compact confirmation
rights or submit automatically. Message and compact remain
distinct in receipt observation and explicit recovery.

Fork prefill waits for identity restoration. It fills only an empty draft whose
version has not changed since selecting that conversation. Stored text, typing
and deliberate clearing during identity/metadata waits take precedence. Historical
editing in another conversation does not disable a newly selected fork's prefill.
The one current prefill target survives view remounts, without persisting a task
or building a per-session draft map. Details follow the
[chat view contract](frontend-interaction-state.md#共享聊天文字与操作寿命).

For ordinary text, denied reads, quota failures or failed writes/removals
leave editing and sending available and show a visible save warning. When storage refuses access, recovery
and cleanup cannot be guaranteed; the in-memory text remains usable. This is a
current-tab text convenience, without attachment, closed-tab or cross-device
recovery guarantees. No server draft table or storage root is added, and
browser drafts are outside [account archives](../backup-and-migrate.md#account-export-and-import).

Unresolved archived-session restoration identities are a separate tab-local
record, not text drafts or input receipts. Unlike draft namespaces, they survive
local sign-out/reload so a late restore POST cannot be forgotten. Their sealing,
current-account adoption and retirement rules belong to
[session restoration](frontend-session-observation.md#归档恢复的原操作确认).

## 原请求完成与失败交接

Owner 串行修改活动状态；慢准备、spawn、stdin、reader 和退休由受管 I/O task
携带原 request/attempt/work/backend 身份回报，Owner 不等待另一 Owner。

新消息接纳先按原客户端标识查回执。需要读取 Wiki 注册或校验选择时，Owner 保留
这条正在处理的消息，继续处理 Stop、CloseWork 等控制。后来的普通输入按原顺序等待，
队列容量仍按等待中的命令计算。查询结束后，原 Owner 重新核对回执、会话、引擎、
账户和工作状态，再决定是否接纳。Owner 异常退出时，原资源清理任务负责等待查询退出。

自动恢复沿用原请求。每次尝试先按[恢复顺序](harness-transient-retry.md#recovery-evidence-in-the-original-owner)
核对原生归属、拒绝和记录缺口，再决定能否继续。恢复通知不结束原请求。
中断后人工另发的纠偏有独立请求身份，旧尝试的迟到回调不能接管新输入。

正常结算等待必要前缀与原资源退出；Stop 或 start 等待失败可先唯一选定业务状态，
在有限采集后定稿原引用与 terminal。关闭准入、原生终态及迟到采集规则归
[Harness](harness-layer.md#execution-and-resources)与[Codex 完成合同](codex-backend.md#root-completion-and-selected-answer)。

归档 reservation 关闭新工作接纳，已接纳的消息和 compact 仍由捕获的同一原 Owner
完成有限收尾，保存适用的 context、原生效果证据和原请求终态。提交后的内部通知
沿原 writer 引用完成，不重新申请接纳或创建替代 Owner；归档本身不撤销这一资格。
写入校验、配置适用性和存储失败边界见[上下文绑定](model-reasoning.md#上下文样本与配置绑定)。

单轮结算由原 Owner 的 `OwnerRuntime.settle(execution)` 使用原 Execution、
settlement 和发布上下文完成。Manager 负责入口、注册、跨会话配额、闲置外部通知协调和故障接管；
原结果由其 Execution 与 settlement 解释。重复结算返回原选定事件；
不把旧终态重新选择给后来的请求。Database 仍拥有输入和 terminal 的短事务，
原 publisher 仍拥有有序交付；慢通知和资源退出不阻塞命令处理。

Owner 在选定失败结论前组装正文。同一执行尝试的准备失败说明已完整包含规范化的
诊断时，该诊断在正文中只出现一次。登录指引等独立说明和补充诊断一并保留。
实时通知、原请求结果读取、会话历史和消息导出使用同一份已选轮次结论的正文。

原轮次定稿后，Owner 的下一次 dispatch 仍等待原资源确认及 held-cap 处理，
不等待闲置 Webhook 等外部通知。Manager 在同步交接阶段登记协调任务，随后等待
原 cap 工作，再用该轮捕获的会话信息发送通知；后续轮次不改写旧通知的材料。
通知失败或关停取消不改变 committed outcome。关闭准入时取消并 join 外部通知
子任务，原 cap、已启动的归档和生命周期效果继续由受管任务收束；不能统一取消
全部 Manager 任务，也不能在 drain 已结束后才登记通知责任。

Owner 先公布自动归档预留，再捕获派发修订。原进程正常退出期间保持
`retiring`，避免自身退役使预留失效。Stop 会推进修订并切至 `paused`。
随后接纳的排队请求保留原号和队列位置，并阻止旧预留完成归档。
通知后的自动归档携带原 Session 对象身份，继续经过原 identity、reservation、
revision、活动及 pending 输入门槛。通知期间有新输入、归档／恢复或同 ID 后继时，
旧通知不能归档当前活动对象或丢弃待处理输入。`tests/test_session_dispatch.py`
覆盖阻塞通知时下一轮实际进入 Harness、逆序通知及关闭／恢复交错。

订阅注册明确区分必需业务消费者与尽力观察者。App 正文及委派问题转发为必需；
WS、应用构建进展为观察者。受众过滤保持原账户归属。
必需回调的普通异常或自行抛出的取消进入原 publication 的失败事实，并立即停止
本次有序前缀，不能越过失败继续转发业务问题。观察者故障记录后继续，不改变
业务结果或必需交付；日志沿原 publication marker 捕获的执行／后端上下文脱敏，
不能使用后来会话的凭据解释旧异常。调用广播的原任务实际收到的新取消仍立即
传播，不能当成观察者自行取消而吞掉关闭责任。

terminal 确认提交后先保留原 outcome、seq 与 `committed`，再刷新投影并交给
publisher。后两者失败不会清掉提交事实、补选另一结果或重跑模型；Owner 失败时
Manager 接管原对象的完成与资源责任。`done` 表示已结算，可以是 `done + failed`；
重启未结算 claim 及未确认 steer 仍为 unknown，主成功不能替它们确认送达。

故障接管核对原队列的提交结论后，归档才取得最终派发修订。归档等待原资源和写入
事实，订阅者排空由原发布器继续负责。无来源会话的一次性调度若已提交接纳和消费，
故障接管会在原会话登记暂停的队列，用户可按原请求查阅或归档。原 Agent 操作
保留该会话的登记责任，直到故障接管确认提交结果。调度重查沿用原会话和回执，
执行准入保持关闭。

Claude steer 在 stdin 写前先保留可能送达的标记。原写任务证明尚未到达写入边界时，
Owner 将输入撤回并在同一事务清除标记。已保存的聊天内容仍可读取，撤回不会自动再发送。
如果本地写入及 `drain` 的送达确认已提交，取消原写任务后仍沿该确认结算。
模型处理与根请求终态各有自己的证据。
Owner 故障时，Manager 等待原写任务及资源收束，通过原输入和载体确认上述持久事实，
提交结算后再结束原 steer 回执。尚在准备且未创建写任务的 steer 先收束原准备，
再持久撤回并移除对应队列项。Owner 在保存 steer 正文时收到取消会将认领交给 Manager。
正文已提交时仍保留原行。根终态提交回执丢失时，Manager 按原根身份查询已提交终态。
快速查询的短预算仅适用于事务锁等待，SQL 启动后沿用存储期限。若锁等待到期，
Manager 在原资源收束后限时取得锁并读回原根终态，再逐条结算原关联输入。每条输入在自己的事务
提交后完成回执。锁等待耗尽时保留待核实输入，应用在投影 Owner 故障前按原根请求查证已提交结果，
并在健康锁竞争期间保留原投影任务。
根回执和已确认送达的 steer 回执沿用已查证的同一终态，通知状态沿原发布证据判定。
直接经 stdin 写入的 steer 若仍在准备阶段，可退回 `pending` 并清除原轮认领。原 `steered`
回执保留到它被独立认领，此前 Stop 仍可关闭原批次。

Owner 故障时立即用已确认的派发快照发布暂停。原资源收束后，Manager 按原队列和
接纳中断点保留的请求 ID 核对已提交状态，再发布修正的队列。提交期间的取消可能
先完成 SQLite COMMIT 再回到调用方。核对可移除已提交撤回的项，也可补入已提交
接纳的项。锁竞争时原接管任务继续核对同一组 ID，其间保留最后确认的快照。
核对成功后，原发布器交付修订，条件归档以该队列为准。该交接不重放请求。

Owner 故障交接在首次移除完成注册前，一次捕获全部原回执 ID 为不可变 tuple，
同次交接的每个 `RequestCompletion.ended_owner_inputs` 共用它。它只表达已结束
Owner 的交接成员，不是持久执行状态或资源退出证明。App 投影用其中精确 ID 排除
遗留 pending/running，覆盖已查证的终态和不可用诊断。集合外输入仍受原事务门禁，
应用仍需独立的已提交终态证据才能更新构建时间。写入资格延续至原执行及其
写入子任务实际退出，按[后端交接](application-backends.md#lifecycle)恢复准入。
启动、归档会话删除和离线导出沿用[同一退出证据](installation-lifecycle.md#启动与就绪)。
无快照的旧完成路径保留自身／已确认 carrier 关联规则。其消费者边界见
[应用构建投影](applications.md#lifecycle)。

| 接口事实 | 保证与限制 |
| --- | --- |
| `SubmissionReceipt.disposition` | 表达是否接纳；取消等待者不撤销已接管工作，重复 delivery 返回原 receipt |
| `RequestCompletion.input_request_id` / `request_id` | 区分原输入与携带请求；未确认发送的 steer 不能套用主请求成功 |
| `recording_state` / 业务 outcome | terminal 事务确认后保留 committed；缺少确认时返回 unavailable，不伪造成功或失败 terminal |
| `notification_state` | delivered、failed、unavailable 独立于业务结果；通知失败不抹掉已提交结果 |
| 原 execution/preparation/reader/retirement 引用 | CloseWork、归档与撤权等待真实资源；外部关闭另行排空 publisher，不能反向等待正在调用自己的 subscriber |

会话删除、应用删除与 Agent 归档共用原 Owner 的执行关闭边界。关闭前或等待命令
期间原 Owner 失败时，Manager 只接收原回调注册的 resource_cleanup，并在原期限
内 shield 等待实际退出；获取 handle 本身不构成退休。缺失、失败、超时或存储失信
均保留会话，不能继续删行或移除归属。fork/archive reservation 的冲突及释放仍沿
原 Manager 接管。已确认资源退出后，应用历史退休与后代附件物化先于数据库删除；
发布订阅者可以发起删除，原 publisher 继续由外部排空，不形成自身等待。

Agent 归档先预检全部目标，再在各自生命周期保护下复核写者、应用历史退役、
定时与派发状态。尚未生效的拒绝先恢复计划再开放准入。部分生效后保留原预约，
按已完成的效果续办。归档仍保留退出核验需要的失败证据。永久删除后等原任务与
清理全部结束，才释放该会话的失败 Owner。

公开永久删除默认以验权时捕获的 live 对象为准。`DELETE /api/sessions/{id}`
带 `archived_only=true` 时要求账户凭据，Manager 在同一会话生命周期锁下核对
归档绑定及账户。若恢复已先完成，包括由合法返回触发的恢复，归档删除跳过该目标。
委派子会话的旧归属证据发生冲突时，永久删除在登记和退役前返回 `409`，原因为
`delegation_admission_conflict`。已接纳的证据与原会话仍可检查，后续授权续轮可继续。
预检返回后，Manager 在登记删除前再次核对原会话及 fork／归档预留。
Manager 核对归属后，在同一生命周期锁内登记永久删除预检。已登记的 BG 在创建进程前
按原会话 ID 等待该预检，归档与恢复后沿用同一 ID。删除获准时先封闭原会话的 BG
启动，再释放等待者。预检拒绝时，剩余预算和启动资格仍有效的 BG 可继续启动。
通过检查的删除在 SQLite 删行事务中再次核对归属并保全证据。
[委派接纳存储](current-storage-format.md#json-facts-and-unknown-values)
删除先登记时即封闭新工作、恢复和新返回接管。在登记有效期间，原账户可加入
在途的归档删除，或在收尾失败后接续原操作。
BG 和委派的负责人在锁外确认执行退出并结算持久记录及原回执。观察者
断开时，原删除继续；原返回接管继续优先核对已确认回执。普通归档保留独立工作及其结果。

每个 BG 原任务和委派原轮次各自持有通知交接状态。一次交接
释放该来源的通知等待，覆盖当前及以后登记的通知，即使当时尚无发送或发送链已清空。
发布器按来源顺序执行实际发送，其他来源可以独立发送。交接前已发生的必需通知失败
仍由原调用者观察。交接前取消等待可撤回尚未发送的通知，或取消并等已开始的发送
退出。交接后发布器继续发送、记录失败，由服务排空等待实际发送结束。

独立任务回传恢复会话后，Manager 接手 `session_unarchived` 通知。委派启动期间
的子会话归档和恢复也由 Manager 发布。父工作退役时，启动命令可以在状态提交和
通知交接后继续清理。浏览器恢复仍等待本次通知处理结束，服务关停会排空已交接的通知。

资源结算和后代附件物化后，Manager 封闭新增委派问题的父回执观察，并等已登记的
父阶段。SQLite 确认删行后同步通知删除钩子，随后移除 registry 中的原对象并向捕获的
账户广播最小 `session_deleted`。存活子会话的提示和回执绑定由委派继续跟进。
会话删除保留工作目录和仍可由原生转录或已授权下载引用的原始附件与溢出文件。
来源通知订阅者可以等待永久删除。[委派问题结算](agent-collaboration.md#reply-delivery-the-original-request-completion)

行删除、收尾和通知分别结算。收尾失败可在 SQLite 行已删除后接续，归属来自 Manager
的原登记。收尾完成即清除登记，随后发送广播。因此原 DELETE 仍在等待广播时，
同账户再次 DELETE 也可能收到 `404`。按 ID 的账户存在性查询分别返回归档状态与
收尾是否待完成。确认行缺席且无待完成收尾后，客户端可结束对该目标的确认。
失败不生产成功通知；通知不从已删行反查归属，也不提供持久重放或 exactly-once。
发送侧的逐帧资格与删除后页面清理分别归
[账户与 WebSocket](multi-tenancy.md#websocket-delivery)和
[会话列表](frontend-list-reconciliation.md#会话列表与跨重连写入确认)。

归档和 rewind 共用原 reservation、退休期限及失败释放。Owner 退出由 Manager
接管原对象与预留；关系冲突不免除已捕获 work 的清理。资源确认后仍需 seal/join
原 publisher；不能确认退休时保留原引用并进入真实故障出口。回复正文丢失的来源处置见[委派合同](agent-collaboration.md#reply-delivery-the-original-request-completion)。

mailbox、控制入口及顺序 publisher 按实际内容计预算，背压到达 producer。
合法大命令可独占空控制通道；未接纳的容量等待者取消后不执行，Owner 失败释放
等待者。超时只结束等待，不丢弃原命令、句柄或数据库责任。
Claude 复用宿主时，Owner 继续保存当前轮的必要输出和终态，并按提交顺序暂存有限的
通知前缀。暂存超额沿原回执报告通知失败，已提交的结果仍可读取。

每个原 receipt 只有一个 completion Future；构建、App ask/SSE、委派、
Wiki 与 scheduler 都消费该原请求事实。App 的成功 done 另需原正文通知前缀已送达，
响应结束不释放原 driver 槽。App build 核验 entrypoint，scheduler 核验原完成与退休，
Wiki 核验原 grant 和 applied/indexed 效果；这些领域条件由各自合同维护，不查询
或猜测最终答案字符串来代替产物证明。

回归入口为 `test_terminal_recording.py`、`test_session_owner_failure.py` 和
`test_submission_recovery.py`：真实 SQLite 覆盖提交后投影/通知失败、重复迟到
terminal 及原 Owner 接管。它们不证明生产已经部署。

## HTTP and WebSocket

`POST /api/sessions/{session_id}/submissions` and WebSocket `send_message`
share the same authenticated admission path. New submissions carry
`client_request_id`, the engine shown by the client in `expected_backend`,
and the operation or message data. A refusal has `accepted: false`.
An uncertain acknowledgment also has `state: "unknown"`.

The original receipt takes precedence over the engine precondition. A first
submission with a missing or stale engine returns `engine_changed` before
admission. The browser refreshes the conversation and retains the rejected
text and files for explicit restoration. The engine precondition does not
participate in the input digest.

The browser uses a single `client_id` query parameter on
`GET /api/sessions/{session_id}/submission` and its action routes for
lookup, closing an unused opening, hiding a notice and reading attachments.
The entire 1–128 character identifier survives percent signs, slashes and
Unicode. Legacy unambiguous single-segment paths remain available. Ambiguous
paths fail before redirection. Each operation checks the original account,
session and applicable permissions. The collection GET returns
saved-input notices with a stable `before` cursor. It associates exact
terminals, filters and sorts before applying the page limit in SQL.
Committed native input changes trigger the original Owner's dispatch revision,
so this collection refreshes while a root is still active. A delayed acceptance
can replace a pending/unknown notice without waiting for another submission or
root completion; it does not resume execution or change an existing outcome.

可提前退休的关联 Stop 先按原 Owner 的首个在途命令信封核对 command ID
及内容，再沿同一控制判定执行；最终被拒绝为 command_conflict 的命令不能
先对宿主产生副作用。Stop 后首输入的迟到拒绝、EOF 等只补原事实，保留
已选 interrupted outcome 与有限采集 reader。未进入 steer writer 的取消可
证明没有 I/O；已进入 writer 则继续依原持久发送证据判断，不能猜测回队。

## Session history import

`POST /api/sessions/import` installs a new session from an authenticated
history request. The CLI previews each file independently. It stops at the
first user text and shows up to 100 characters. A read error or malformed
record encountered before obtaining that preview leaves the file listed
with `(no preview)`. The preview does not validate later records. Selecting
the file invokes the full importer and its validation.
CLI handoff uses the same installation path and defaults to
Claude when the engine is omitted. Import prepares and checks the history
before taking the [configuration lock](model-reasoning.md#persistence-and-precedence).
The configuration candidate, native resume ID, message order, timestamps
and attachment references are installed in one SQLite write transaction.
The importer registers the session for execution and returns success after
the transaction acknowledges the commit.

The original operation continues if the HTTP waiter disconnects. A rollback
leaves no installed session or partial history. If the commit acknowledgment
is lost, the current database generation stops before registration or a
`201` response. A subsequent generation observes either the complete session
or its absence. Import does not automatically replay the operation.

Imported dialogue text cannot claim a live request, handoff, withdrawal or
copied-input boundary. Import removes those reserved fields from dialogue
rows where replay interprets them and preserves ordinary tool arguments.
Fork and missing-history recovery consume the installed dialogue using the
existing replay rules. Regression entry points include
`tests/test_import_api.py`, `tests/test_request_configuration.py` and
`tests/test_cli_message_export.py`.

An import with `typed_transcript: true` uses the original backend and the
complete ordered records from
`message-export`. It keeps sparse sequences and matching historical terminal
IDs, then resumes message numbering at the highest sequence plus one.
Export carries `terminal_request_id` on bound result rows for restoration.
The message detail endpoint keeps its display payload. Import checks
references, relation anchors, sequence order and unique request identities
before installation. A legacy Codex reference requires its original backend,
terminal request and nonempty attempt ID, an explicit list of integer
sequences, and a unique original item for each body row.
Imported terminal records support historical
lookup. They create no client submission or live native-input proof.

## 原执行的观察

原接纳回执的 `execution` 持有 `RequestObservation`：原 input request/work、
驱动完成 Future，以及按尝试捕获的 request/attempt/work/run lease 和只读资源观察。
原 OwnerRuntime 在原 Execution 的完成或故障接管中绑定这些事实；Manager 不回读
当前执行解释旧回执。重建回执没有进程内资源证明时保持 `execution=None`，不因
会话 idle、删除或对象缺失推导成功。

普通来源投递的原回执随 live Session 保留，不按完成顺序或数量淘汰。SQLite
按投递身份确认重复后，仍可取到同一个完成结果、驱动和资源观察。长期活跃的
Session 会随投递数增长。归档后若只能从数据库重建，仍可读取已提交结果，但
不能还原原进程的资源证明。定时投递的释放由[调度结算](scheduled-runs.md#fire-snapshots)负责。

`driver_state` / `wait_driver()` 只观察原输入的驱动收束。Stop 将未启动输入保留
队列时，该输入仍 pending；未知 steer 即使先返回 unavailable，其观察仍跟随原
承载 driver。`attempts` 中每个资源引用都持有原 Run 的退出观察。
`wait_resources()` 先等原 driver 结束，再等这些原资源实际退出。原退出任务
尚未完成、完成成功或失败时，观察分别为 pending、proven 和 failed。等待失败
会传播原异常。

请求驱动结束允许 Claude 宿主供 B 复用，不能据此把 A 捕获的宿主报为已退出。
观察 A 或取消其等待不调用 stop，也不停止 B；资源引用由原消费者持有至观察责任
结束。普通 App 槽只等待原 driver，保留复用政策。安装交接另按
[领域事实与封口收据](installation-lifecycle.md#领域事实与封口收据)执行，不替代指定资源证明。

资源观察共享原 Harness 的退休 Task/Event，不持有完整 Run 或复制第二份终态。
提前捕获及多个回执共享的句柄继续观察同一原任务；取消等待不取消该任务，失败
仍传播原异常。输入、history recorder 与时钟闭包只捕获原身份和必要依赖，避免
已退休回执间接保留 Execution 和大输入。请求完成或 Owner 失败不能无条件清除
recorder：Claude held result 后迟到的历史仍须沿原提交点记录输入及 fork replay
消费事实。原资源和最后协议责任结束后，保留多个回执不再线性保留这些重对象；
最后当前或 held 对象可有界保留，轻量历史身份与原接纳、完成事实仍可增长。
双后端真实协议进程的 GC、retry、steer、held、Stop、归档及 Owner 失败回归
分别验证观察寿命与原责任收束，不以 TTL/LRU 或 driver 完成替代退出证明。

## 原请求结果读取

`Database.read_session_result` 在同一已提交快照解释 input/carrier、terminal、
attempt、有序正文、成本和可识别缺失。确认的 inline 输入沿真实承载关系读取；
unknown 输入不借用主请求的成功。旧 terminal 无 attempt 时只回退同 request
已关联文本，不按时间、文字含义或“最佳答案”猜关联，也不建答案引用表。

fork 复制原 terminal request key、seq 和原生来源，不重映射历史 ID；最终引用
只在分支内校验。用户行的只读 `copied_input` 保存原 delivery/native 事实，
不复制执行提交或恢复权；原输入 unknown、已接纳未消费的事实不会因分支而消失。
截断或损坏的引用不向父会话或其他请求补正文，删除源会话不影响已复制的完整记录。

新 App Server terminal 的 `final_answer` 保存 `version: 1`、原 attempt、绑定的
Codex 根来源，以及有序原消息 `seq`。根来源包含 thread 和 turn。每条正文记录
分别证明其 item，一个 terminal 可以引用多个已确认的 item。
Owner 只在完整根 `final_answer` item 已提交后纳入引用。commentary、child、
工具文本和其他根均不属于答案，不追加总结轮。`SessionResult` 与 `LiveReply`
共同校验原 request/attempt、根身份、阶段、消息类型、顺序和 terminal 之前的
范围。引用为空表示合法空答；坏引用返回 `answer_reference_invalid`，不借用其他
行。完整空文本 item 仍保留原记录和引用。读取历史时支持旧式根 thread/turn
引用，既有无引用记录沿原关联读取。旧空值缺少新格式的完整性证明。

| 消费者 | 保留的正文及完成语义 |
| --- | --- |
| 委派完成返回 | 新原生答案使用共同正文格式；旧 terminal attempt 正文仍连续拼接后 strip。成功空正文用既有占位；坏引用走 reply_unavailable，失败走 agent-error。 |
| App 历史状态与刷新 | 新原生答案使用共同正文格式，历史消息只投影被选中的原生正文行；旧正文仍双换行拼接、不整体 strip。失败可带已保存正文；无 terminal 区分 running/queued/unknown。 |
| App 实时 ask/SSE | `LiveReply` 依原 request/attempt 接收，新 attempt/retry 清旧正文；原生进展使用 progress，根 final item 使用 message。terminal 固定共同选择，成功另需原通知前缀送达。 |

委派初始与显式 follow-up 的实际送模协议沿上述条件说明正文选择，不承诺全部
commentary 都会回传，也不改变本节的关联与校验规则。原工作可能经必要后代
返回触发多次执行，不能把首次输出结束当成整轮完成。自足回复、结果收集及
会话与轮次的区别归[委派合同](agent-collaboration.md#invocation-and-identity)。

实时消费保留事件流，不强制改为事后 DB 查询；重建 receipt 不虚构 delivered。
原生正文忽略空片段，按双换行连接后整体 strip。版本化 ACP 正文沿原输出顺序
连接，同一段内因工具更新或大小上限产生的切片不插入换行。完整记录保留
原始空白。旧格式的合法空答和正文行后来丢失不能普遍区分；可识别的 terminal、
会话或输入关联缺失仍显式保留。Claude idle 迟到文本在来源可证时可以保存展示，
其覆盖范围按原观察记录。

版本化答复由 Driver 提供正文归属，原 writer 确认保存的 `seq` 后纳入引用。
Codex 复核根 thread、turn、item、`final_answer` 和摘要约束，有限收尾内收到的
完整 item 仍可纳入。Claude 用已绑定结果核对当前根正文摘要。正文帧省略输入
UUID 时，另需相同原生消息 ID 的完整起止事件。已确认的消息 ID 仍归原 attempt。
AGY 普通单输入范围按匹配的根 session 和 prompt 分组。新工具调用划分进展和
后续正文，原响应原因独立保存。

正文若先以进展保存，原请求的终态事务确认其答复用途。提交回执和通知仍遵循
原发布顺序。WebSocket 终态携带已确认提升的序号，浏览器接收终态时更新同一
attempt 的已加载正文行。实时、重载和委派按相同的请求、attempt、来源和有序引用检查，
显式空引用得到空正文。坏引用、成功终态缺引用以及已声明最终正文未能保存均使
答复不可用。版本化 Claude 的临时文字通过 App 进展事件投递。无原生范围证据的
完整文字不进入正文或重放记录。成功终态缺少答复来源时原 writer 保存
`native_answer_source_missing`，实时与重载据此返回 `answer_reference_missing`。
正常拒绝等原生失败可无正文引用，App 按原失败原因结束该轮。刷新保留其他轮
的已证正文，请求状态保留单轮的答复不可用原因。
Codex 已确认接纳的轮次断连时，Driver 保留原根来源供 Owner 引用已保存的
完整最终正文。缺少匹配正文时不生成空答复证明，原失败结论保留。
原请求结论、原生接纳和历史安装分别使用各自的证据。

用户 Stop 后优先采用原执行提交的历史安装回执。执行退役后缺少回执时有界补读，
只有服务关停才抑制补读。持续遇忙允许先结束 Stop，会话保留待核对身份。
下一输入、压缩、复制或回退在使用历史前核对原执行和持久结果；仍不确定时阻止
依赖旧状态的操作，不重发原输入，也不改写已封存的超时结论。

会话 Owner 失效后，接管方等原命令退出并核对队列。与活跃路径一样，先检查关闭
是否仍针对原请求，再调用同步许可检查，即使没有请求过滤也要验权。后继输入保留。
普通与 App 归档都在写入和提交前复验许可。

审计新执行按非空 `terminal_request_id` 及唯一性关联，不按时间或
`request.content_id` 计数；复制的历史身份不表示新执行。

## 问题结算

HTTP、WS 和父代理代答将输入及可信来源送到原 Question Owner。Owner 找原
pending/attempt，先纯校验原表单，再不让出地检查 current/到期并 claim，保存后
发布和唤醒。读视图与 Owner 共用 `PendingQuestion.is_current`，即时核对原 attempt、
宿主准入与原生问题资格；状态和过期过滤仍归读方，到期回答与关闭仍归 Owner。
每题有且仅有合法、不重复的单/多选，或非空自定义文字；缺答、非法
选项、单选多选、有效选择与非空文字并存均整份拒绝，不消费问题且不使 Owner 失败。
未用字段的空列表/空文字合法；trim 只判断文字是否为空，保留原正文，委派入口
延续已有的文字 strip 转换。父代理入口只做题目 ID/位置转换，不再持另一份校验规则。

原消息 `tool_input.question_resolution` 保存 version 1、question/request/attempt/
work、处置、来源及答案；客户端提交还保存原 `client_command_id`。认证只读入口
`GET /api/sessions/{sid}/questions/{qid}/result` 可读取已退休问题的原持久结算，
不触发到期或恢复回答权。客户端只按完整问题身份和原命令关联自己的提交；
缺记录、旧记录缺关联、认证失败或不可达均不能证明答案未被接纳。
答案沿原 `question_index`、标签与可辨明的 `option_index`
关联表单，保留多选顺序与自定义文字，不生成 provider ID。处置区分 answered、
expired、closed；显式关闭保留 `question_closed` 和 reason，系统到期指导不伪装
成表单答案。旧结构和来源缺失保持未知，content 仍是旧 MCP/展示使用的文本投影。

来源沿认证 principal 表达 account 或 agent；父代理路径另带真实委派/父会话关系。
账户认证不证明自然人亲答，HTTP URL 与客户端自报 source 也不证明来源。内部缺少
可信调用来源时保持 unknown，系统到期和内部关闭记录 system。历史和实时消息携带
同一结构，HTTP/WS 入口按该合同校验输入，正常 Question UI 不加步骤。

回答、到期和关闭只处置一次，晚答不能消费新 attempt。claim 后保存失败走原 Owner/
存储故障边界，不发布或返回未保存的成功答案，不用撤回 claim 处理普通校验错误。
这些事实沿现有消息 JSON 保存，不新增活回调、持久问题队列或存储根。

ACP 原生表单共用原 Question Owner。开启表单的配方从 `elicitation/create` 的原连接和已验证范围提问。
浏览器保留原 schema 和独立草稿，REST 与 WS 通过 `answers` 提交 `version=1`、`kind=acp_form`
和 `action`。仅 `accept` 带 `content`，保留原枚举值、布尔、数字、数组及可选字段省略。
数字须能在通常的 JSON 数字编码中保留同一十进制值。浏览器在提交前检查草稿，REST／WS 在交给
Owner 前核对原始 JSON，避免整数性和范围判定使用舍入后的值。失去精度的 schema 数字以
`unsupported_schema` 原路取消，失去精度的答复保留原问题可答。
Owner 以原 schema 校验后 claim，使用原 `client_command_id` 保存已选动作，重复或失效的提交不能再结算。
人工表单只接受原会话账户凭据提交或关闭。系统到期、Stop 和原运行时收尾仍由原 Owner 处理。
人工表单阻塞期间暂停 idle，已捕获的 overall 和显式答题截止继续生效。
当前父代理的答复入口接收标签和文本。无人值守的原生表单由原 Owner 以 `needs_input` 关闭。

ACP 驱动将可用表单关联到根、已证活跃 child 或同一连接的原出站请求。所有回复指向入站 RPC ID。
出站 RPC 返回时撤销其 request-scoped 表单。已绑定工具进入终态时关闭该次工具的表单。根会话
表单仍可在同一执行处理子结果时受理，在执行完成前缀确认后撤销尚未结算的问题。
Harness 在接收时登记取消义务，最终写锁内才选实际协议动作。原生范围结束、取消与 Stop 可在
写出前选 `cancel`。写出已开始时保留原动作和写出证据。产品保存的选择可先于实际协议动作，
重载通过原问题及其结算读取结果。终态界面通过问题身份展示原选择、实际协议动作和写出证据，
拒收时显示原因。终态保留在预览中，超出预览预算的处置记录按原消息详情读取。明显索取认证挑战、付款凭据
或政府身份号码的表单按 `sensitive_input` 原路取消。检查覆盖提示、字段名称和说明，也使用当前运行时
的脱敏判定过滤已知敏感值。文本检查只能识别已知提示，配方开放仍需验证非敏感用途。URL mode
和无法无损呈现的 schema 不进入问答界面。无法保留原换行的文本默认值和浏览器无法区分的枚举标签
以 `unsupported_schema` 取消。普通 AGY 配方的表单声明保持关闭，开放需要同一握手下
可验证的子工作与 workflow 归属及实机结算证据。见 [ACP Elicitation](https://agentclientprotocol.com/protocol/v1/elicitation)。

## 原工作交互策略与等待

原输入准入在既有 `KnowledgeContext.interaction_policy` 捕获 human 或 unattended。
人工输入及其 child、BG/委派/Wiki 返回继承原工作策略；新的 schedule fire
与 Wiki worker 根工作使用 unattended。相同 session 可先执行 schedule 再接纳
human，不以 `session.origin`、机器消息来源或浏览器在线状态改写已有策略。
旧 JSON 缺失字段保持未知，继续原兼容等待规则，不回填人工或无人值守身份。

human 的原生 blocking 问题不设问题期限，并暂停对应 idle 等待；Stop、原调用
resolved、执行结束、真实故障及包含等待时间的整体上限仍生效。MCP 保留默认
1800 秒、配置 0 禁用问题期限。human 原生 optional 问题由原 Owner 在建题时设定
120 秒绝对期限；页面前 60 秒不显示倒计时，后 60 秒显示剩余时间。浏览器不执行
自动回答。旧未知策略保留兼容期限。

用户在表单内主动操作可发送原 `SnoozeQuestion`；原 Owner 先裁定是否已经到期，
成功时清除有效期限及 timer，并将原题加入 idle 等待暂停范围。该操作幂等，
不换题、不延长整体上限，也不屏蔽 Stop、resolved 或真实故障。原记录以有界
独立暂停通知槽保留交付责任，持久 `question_snoozed` 事件的 seq 保护较新投影
不被旧 snapshot 覆盖。Web/App、两种 session detail、实时事件及历史共用原问题
的策略、wait_mode 和暂停投影。

unattended 不创建长期人工表单：根问题立即以 `needs_input` 关闭，保存原问题及
缺失决定，不生成用户选择或授权。子工作可先将题目交给真实父关系；一次实际
父准入受忙碌、容量和生命周期冲突约束，不等待恢复锁或无限重试。实际接纳后
由原父 receipt 的完成唤醒 child Owner；父未答就关闭原问题，Owner 内不等待
父执行、MCP runner 或 REST waiter。独立已授权步骤可保留，依赖决定的步骤停止；
父会话已暂停时拒绝新的无人值守求解输入；接纳后 Stop 则由父 Owner 将尚未执行
的这类原输入结算为 expired，原 receipt 随即结束 child 的求解机会。普通输入
队列仍保留暂停，Resume 不重放已过期的求解输入。
用户补充通过新输入续接，不重开旧题或重放原工作。各领域仍以自身效果 receipt
裁定结果，完整父子交接归[委派合同](agent-collaboration.md#unattended-questions)。

<a id="mcp-question-retirement"></a>

## Independent returns and one-shot schedules

BG and delegation use the [complete return operation](#公共返回接管).
Each original delivery has its own admission, native delivery and parent
settlement evidence. Shutdown ends live delivery observations while preserving
source results and input facts; restart does not replay uncertain returns.
Native idle output only appends to its original conversation.

A one-shot's target session, input and schedule consumption commit together.
Human backlog does not consume an unaccepted fire. Startup catches up an
overdue, unconsumed one-shot; a transient refusal retries the same source.
An accepted fire is not recreated after restart, including when its execution
is unknown. Confirming the original fire returns its original session and
receipt, including after automatic archive. Recurring schedules retain their
current active slot until settlement and share the [one-shot overlap boundary](scheduled-runs.md#overlap-checks-and-one-shot-admission).

## 公共返回接管

[`SessionManager.admit_return`](../../server/sessions/turns.py) 拥有 BG、
委派终态和问题的一次完整返回接管。来源提供原身份和按需正文准备函数，不再自行
组合回执查询、会话唤醒和输入提交。采用回调是为了让材料读取仍归来源，同时把
调用顺序交给会话模块；拆成两个公开阶段会把顺序责任留给调用方，正文引用联合
类型则会让会话模块认识各来源的存储方式。

### 身份、材料与责任

[`ReturnTarget`、`ReturnBody` 和结果类型](../../server/sessions/submission.py)
只在本次调用内使用，不新增持久事实。`ReturnTarget` 由可信来源按原记录构造，
不能直接承接外部请求字段；目标 session、work 和捕获的 owned binding 必须相符。
缺失 binding 仍可确认已有 receipt，但不能创建新输入。delivery 身份保持
`bg:{task_id}`、`agent-terminal:{work_id}` 和
`agent-question:{work_id}:{question_id}`。

有作用域的调用在返回绑定保存原执行尝试身份。只含请求及 work 身份的历史记录
仍按原合同独立派发。接纳为轮内输入时，输入行另记已核验的返回尝试，供恢复、
证据读取和票务的人工输入重建使用。

`prepare` 每次调用至多一次；已有回执或确定不能新接管时可以不调用。它只读取、
构造 `ReturnBody`，或用 `ReturnSkipped(reason)` 表达来源不再需要新投递。空正文
不表示跳过。问题关联的 child session/question 字段必须成对提供，Owner 在实际
执行前再检查问题有效性。准备不得结算来源、启动执行、发送通知或修改授权；
并发调用和容量重试可以重复纯准备，不为准备绝对一次增加锁表或账本。

| 责任 | 所有者与提交事实 |
| --- | --- |
| 原回执、资格、准备顺序、合法唤醒及交接 | 会话模块的公共返回操作 |
| 正文、是否仍需返回、重试节奏与放弃、业务结果 | BG / 委派各来源 |
| 归档成员关系与暂停恢复 | 原 lifecycle；合法恢复保留 Stop，不重放已取消输入 |
| 输入接管、digest 冲突与去重 | 原 SessionOwner 和输入事务；完整输入与接纳事实提交后确认 |
| 父处理、结果、通知与资源退休 | 原 `SubmissionReceipt` 的 completion 及各自原 owner；不新增完成 Future |

### 顺序与失败边界

先查原 session/source/delivery 的 receipt。已确认接管优先于材料删除、Owner
失败、来源或当前准入关闭；快路径不准备、不唤醒、不重开输入。已经撤销的输入
也只观察原回执，不能重新入队。

没有回执才检查原归属与当前资格。准备前的检查不授予跨 `await` 的许可；准备
期间不持 mailbox、生命周期锁或事务，也不预留执行资源。准备完成后先再查原
receipt，覆盖另一调用已经接纳的情况，再处理来源跳过或重验资格、恢复原会话。
普通委派问题、委派终态及 BG 结果使用 `wait_for_lifecycle=False`。Agent 或父会话
生命周期锁忙时立即交还来源，归档冲突可重试。每次尝试及交给 Owner 前复核原票、
资格和剩余时间。允许等待的调用在锁可用后重验，最终由原 Owner 和输入事务裁定。
session 的 reservation、fork 和 closed 由原生命周期锁内及实际 Owner 判断。

唤醒与输入提交仍是两个提交点；本次没有新输入不证明此前没有合法唤醒，接纳
拒绝不自动回滚归档成员关系。并发唯一性与实际提交的 digest 冲突仍由原事务及
Owner 保证，不新增每 delivery 的锁、队列或注册表。普通重复观察无需生成正文；
实际提交的 `SubmissionConflict` 原样传播，不能补查回执后把冲突当成 duplicate。

| 返回或异常 | 调用者合同 |
| --- | --- |
| `SubmissionReceipt` | 已确认接纳的原输入；不证明执行成功，继续观察原 completion |
| `ReturnRefused(reason)` | 本次没有新接纳；原因限于 `source_withdrawn`、`binding_unavailable`、`destination_unavailable`、`admission_closed`、`capacity`、`busy` |
| `ReturnUnconfirmed(cause)` | 原回执暂时无法可靠观察，或提交交接后未获确认；保留原身份与原因，不推断没有接纳 |
| 准备错误、实际正文冲突、未分类错误或取消 | 保留并传播原错误；取消等待不撤销已经交给 Owner 的 Submit |
| 存储失信 / `ServiceUnavailable` | 沿原 fail-stop，不在同代补查猜测，也不转为普通 unknown 重试 |

分类取决于阶段：回执读取的临时容量或期限失败是无法确认，提交处已知的
`SessionMailboxFull` / quota 拒绝才是容量拒绝。归档/fork busy 与生命周期关闭
使用其明确业务分类，不匹配错误文案、不把任意 `ValueError` 当拒绝。拒绝、来源
跳过及可确认的交接异常出口，在存储可信时核实原 receipt；当前没查到不证明另一个
在途提交不会成功，也不构成新接管许可。其他未分类异常不被转换为成功或普通拒绝。

丢确认后公共入口核实一次原回执。来源收到未确认时先记住原诊断，再完成自己的
必要写入并结束本次观察，不在外部重复核实。仅既有结算/恢复重入可观察原身份；
unknown 的准备函数只返回跳过，后来的拒绝不能覆盖原原因。只有无 unknown 前史
的明确容量或 busy 拒绝可按来源策略重试。用户可持续看到“返回未确认”；停止观察保留原材料与业务结果，不更换
delivery、不重新执行来源；接管未确认也不等于 `RequestCompletion` 的执行结果未知。

普通自动返回从第一次明确的容量、配额、生命周期冲突或写前忙拒收起，用单调时钟
累计 300 秒。其间同票等待当前输入或交接结算会暂停计时，按 Owner 实际结算时刻
恢复余额。派发信号只触发重查。换票、删除封口、撤权、关停或问题结束会唤醒等待者，
终止不再适用的投递。无人值守的问题转发仍只有一次机会。

到期停止新提交。已经交给 Owner 的输入继续确认，接纳后的派发暂停、浏览器离线和
等待模型处理都不消耗拒收预算。必要的诊断落库和资源退休继续进行。来源保留原结果
与停止原因，重启不重放自动返回。

### 来源接入与验证

BG 的 `deliver_bg_result` 转换原身份、材料及辅助说明，manager 保有命令结果、
诊断与业务重试。
委派 `_inject_terminal` / `_inject_question` 保留原轮次和问题的重入保护、round
CAS / child notice 诊断写入及原 completion 观察，只消费公共接管的三类结果。
其精确正文、问题关闭及材料删除语义见[委派合同](agent-collaboration.md#reply-delivery-the-original-request-completion)。

BG/委派来源通过公共返回操作解释一次接管；生命周期恢复使用
会话模块内部 `_restore_task_return`。Wiki/schedule
仍可使用 `source_receipt` 和通用 `start_message`；Wiki outbox、schedule 首次
触发、App、人工输入保持各自入口。本操作不引入通用任务框架、执行表、持久队列、
恢复机制或 provider 迁移。回传按成功接纳顺序派发，来源完成时间不决定队列位置。
Stop 暂停队列并保留确定未写的输入，人工纠偏后仍由显式 Resume 恢复积压。

BG 与命名委派终态在原请求、work、执行尝试、队列和配置均适用时可以轮内派发。
Codex 使用指定活动轮的保证。AGY 的
[本次连接协商](inline-steering.md#current-capability-and-delivery)仅开放人工轮内引导。
BG 与命名委派的托管回传仍走普通队列。

机器正文供模型参考，沿已经绑定的运行及 Wiki 权限处理。原限制与活跃上下文相容时，
两者保留原有可信人工正文和授权。需不同权限时，保存原身份并走独立输入。已登记批次
的回传等待输入和队列结算，并复核原人工授权和确认变更。发生 AGY 交接时还须有原生
首输入接纳与接收轮成功的证据。

浏览器队列显示待派发返回，回传卡按原提交身份读接纳、原生投递及父轮结算。
发布核验要求托管 steer 的来源和 `delivery_id` 与原回执的客户端键一致。
ACP 的原输入与轮内回传可各自保留写后未知，核验根据原请求、尝试、连接、根 session
和同组各自唯一的 RPC 确认归属。已证明未写的有效输入可用同一身份退回原队列。
可能写出时保留未知，已收到 ACP 响应的回传仍归原载体，迟到的明确拒绝进入原输入的
人工恢复入口。父轮结算与原生接纳或模型处理各有独立证据。

回归通过真实隔离 SQLite/Owner 和可控本地后端观察原输入、receipt、启动与来源
记录，不替换最终接纳事务：`test_return_admission.py` 覆盖原回执、并发纯准备、
跳过、错误分类、冲突、取消与失信。`test_bg_session_return.py` 保留实际返回、资格与暂停覆盖。
`test_return_admission_lifecycle.py` 验证真实归档等待及单次委派接纳；
`test_delegation_return_admission.py` 验证准备前不唤醒、准备/恢复期间 work 或问题
关闭，以及 unknown 后材料丢失、Owner 失败仍得到原输入。
`test_antigravity_acp_tickets.py` 和 `test_antigravity_acp_input.py` 通过产品入口和
ACP 夹具验证回传资格、写前复核、未知回传
与持久核验，以及 AGY 委派子工作详情和父端根答复的归属。
委派重试、诊断
失败重入和删除材料的边界由 `test_delegation_return_retry.py`、
`test_delegation_text_deletion.py` 保持。

## Saved inputs

New durable payloads retain an explicit `message | compact` under `operation`.
Messages contain submitted content, attachment IDs and Wiki mode; compact has
only its kind and separately captures the original native history. The original
MessageOperation is distinct from the effective execution KnowledgeContext.
Pending items, admission/status, dispatch, outcomes and completion readers carry
the operation kind. App answers, managed
work and notifications consume message completions under their existing scope.
Compact completes its own original receipt; ordinary answer publication and fork
replay installation apply only to message operations. It creates no final
answer, assistant summary or replay instruction.
An explicit malformed/unknown operation is rejected rather than decoded as text.

Legacy flat messages normalize only when read from retained-input storage;
their rows and original three-field input digest are unchanged. Existing IDs
therefore retain their deduplication and recovery relationships. Execution reads
the durable operation, not a second queued copy of its body. Public ordinary
message submission fields keep their existing HTTP shape.

HTTP and WebSocket retries check the original submission ID before applying
first-line Wiki command rejection. When trimming a boundary BOM changes command
classification, receipt lookup also recognizes the prior Wiki mode digest over
the same raw text, attachment order and recovery or handoff identity. This
compatibility check only returns an existing receipt. New work always goes
through current knowledge admission.

Review shows the saved text, attachment metadata and the reason an outcome
is unknown. Restore only fills the composer. The user's send creates a new
input whose single `recovery_of` link identifies its source; source eligibility
and the unique direct successor are checked in the admission transaction.
Legacy forward links are read during migration and have no runtime writer.
An unknown input has no one-click restore-and-run action.
An active steer with an unsent reservation or a possible-send marker displays
acceptance pending. After the owning execution ends, an unconfirmed ACP steer
retains its unknown delivery fact. The reader can suppress a delivery-only
notice for an overlapping opening or correction without HTTP MCP when
the covered group's successful opening, matching member and effective tail
responses, installation, observations, retirement and effects establish
safe continuation. The filter runs before pagination. It does not rewrite
delivery, hidden state or permission to recover, or suppress other risks.
Only acceptance allows it to inherit the owning request's outcome. An explicit
refusal settles the original input as withdrawn, including when the proof
arrives after the owning terminal commit. The saved input can then be restored
to the composer. If the Owner fails, Manager refreshes the saved status of its
original native steers after the writer retires. This includes the original
preparation claim when its writer never started. A withdrawn preparation claim
leaves the dispatch queues after its storage commit. If the native writer had
started, its receipt waits for retirement to confirm whether the send began.
The original publisher delivers the final revision after its accepted
notification prefix.
Accepted native steer keeps its original input and acceptance evidence without
a success notice. Separate execution or delivery uncertainty remains reviewable,
with no restore-and-run action. An old unsent/rejected steer that subsequently
executes as an ordinary request does not leave a stale notice.

Saved inputs **Dismiss notice** commits only a persistent visibility edit,
then best-effort notifies the original Owner. An unavailable or retired Owner
does not veto the edit or get recreated. After the server confirms Dismiss,
the browser removes the notice and retires earlier refresh and pagination
responses. If a first-page refresh was in flight, the browser replaces it
with a fresh read. Paging can use the retained cursor while that read is
pending. When a fresh first page arrives, pages read during that refresh
remain visible if their cursors still connect to it. Incompatible in-flight
page reads are canceled and release the pagination control.
A failed write keeps the target notice and its error visible even if a
concurrent first page has no room for the notice. Explicit reload or
another item action, including text-only restore, clears that protection.
Leaving the account or conversation, or unmounting the view, retires its
pending requests.

**Stop** targets the displayed request or [remaining Claude host work](native-subagents.md#work-that-outlives-its-turn).
SessionOwner checks the live target and admits it once before pausing dispatch,
sealing input or revoking authority. A legacy command without a target can
stop only a matching request. A repeated null-attempt interval during retry
also requires a revision from that interval. **Resume processing** explicitly
resumes the backlog.
An unstarted unattended question-solving return instead expires on Stop and
completes its original receipt, ending that child's bounded opportunity; it
cannot run on Resume. Ordinary inputs retain the paused-backlog contract.
See [unattended questions](agent-collaboration.md#unattended-questions).
Stop and question-answer confirmations clear their pending frontend notice on
success. Failed or unconfirmed commands remain visible; their **Dismiss** only
hides that frontend prompt. Question answers remain in the conversation history.

## Antigravity history recovery

During execution, a busy history read on healthy storage defers the refresh.
The original execution coalesces pending reads, accounts for late evidence
after a terminal and discards snapshots superseded by cancellation or a new run.

Cold resume reads the bound native history and its original input evidence in
one snapshot after the preceding local writer retires. The ACP adapter checks
each possible send against its own request, attempt, native session, connection
and RPC. The Owner uses the resulting assessment for the next use of that
history. The current connection still has to confirm the native session.

A definite non-send adds no replay risk. A matching terminal can clear the
risk with a proven exit, complete observations and recording, and settled
effects. The protocol accepts `end_turn`, `max_tokens`, `max_turn_requests`,
`refusal` and `cancelled`. Both budget limits and a refusal are native failures.
The exit reader checks that any saved native status agrees with the
disposition. Only `end_turn` can carry a final answer. Collection or
installation can still fail after `end_turn`.
A correlated refusal can acknowledge the sole opening. Overlapping inputs
require independent evidence of acceptance, and fork, rewind and handoff
require their own installation proof.

### ACP group history installation

The original input ledger records versioned digests of a qualified ACP prompt's
exact text blocks and of its private input marker. Each commitment
belongs to the original request, attempt, root, connection, opening RPC and
write position. The ledger keeps the digest and the installation observation.
Raw replay blocks and private markers stay out of diagnostics and copied input
metadata.

The first history replay can verify the opening and overlapping inputs in one
`session/load`. The opening check still requires the original start of history.
Each group member requires a complete, uniquely attributable replay in its
original order and a correlated native response. The opening and preceding
members must be consecutive among the user messages in that load. An unrelated
or unaccounted user message ends the group's range. A recognizable member out
of the original write order rules out group installation. The marker digest
identifies those sightings even if an uncertain message boundary prevents
reconstructing the complete input. A run of adjacent user
chunks must use stable IDs throughout or consist entirely of exact prompt and
marker pairs from original writes. A stable user message ID joins contiguous
chunks. A repeated private marker invalidates uniqueness even when it appears
in a run with uncertain boundaries. A marker can span chunks that may belong
to the same message. Compaction limits independent opening
proof to an opening completed before the first compaction observation.
An observed order contradiction still rules out writing a group installation
fact for that opening.
An incomplete load or exhausted collection budgets leave affected members unknown.

A confirmed fork, rewind or handoff can reuse saved observations or check
unknown members of a completed original group on demand. Both candidate
selection and confirmation check the original member links even when the
group has no saved exit or answer. The original ledger must assign the
opening to itself. A conflicting opening blocks handoff even if a member
also has an invalid write order. Offline publication checks the same opening, member
links and competing ownership claims. A possible write attributed to the same
attempt by either the ledger or the native receipt must agree with both
owners and the original roster. Once the opening is verified, a member
conflict keeps the whole group in the handoff's unverified list and
prevents installation confirmation.

History observation has a 4,096-frame and 8 MiB budget per load. Groups
checked together share the eight-second observation deadline. The original
owner rechecks authorization, history and directory ownership, the reservation
and Stop before control writes and confirmation. An exhausted budget leaves
installation unknown. A required proof blocks dependent work, while an
optional check preserves an independently established business outcome.

A new check requires writer retirement and current authority over the original history and
directory. The original requests and retained messages select the roots.
Each root uses one close/load with an empty MCP server list under the
operation's observation deadline. The source Owner retains each observer
through retirement and evidence commit. Stop revokes observation for the
rest of the reservation. Copying retains observations for the selected
message prefix, including when the cut precedes the carrier terminal.
Before carrying a confirmation into a copy or typed export, the source
checks the original group against its messages and ledger, including
competing writes without a message. A conflict leaves the retained group
members unverified. The original installation records remain unchanged.
Fork and handoff results report the requests whose installation remains
unverified.
Fork preview and draft reads use saved facts without loading native history.
Installation observations carry no authority to repeat the original input.
Ticket handoff continues to require independently accepted native inputs.

An owner Stop or turn timeout can clear the risk of a sole opening with a
matching cancellation response and no written steer. The original delivery
stays unknown. Old manual Stop records can carry the cancellation only on
the terminal. A timeout requires the matching response on the original input
record. If the peer advertised `session/close`, a cancellation also needs
its close acknowledgement to prove the observation boundary. Otherwise,
the original reader must reach complete stdout EOF and the peer must exit
with status zero. An incomplete observation, unsettled effect or incomplete
recording leaves the risk open.
An unconfirmed compaction can qualify when its own command returned and the
saved evidence rules out unsettled effects. Later successes and fresh input
tokens carry authority only for their own input.

An older ordinary success can qualify from its original `end_turn` and
matching terminal. When versioned, its terminal source must match the native
opening. Cold resume reads the original command calls and card observations
from the same snapshot as input and terminal evidence. The audit checks the
original tool settlement, command identity, launch and query order, and exit
evidence. A status query contributes only the exit proof that still belongs
to the command when recording closes. An incomplete tool or a launch without its own settled disposition
keeps the original attempt restricted. A rename preserves the observed launch
for this decision. A generic tool exit or a conflicting command ID leaves
the launch unresolved, including when the saved command card displays an exit
value under its original attribution rules. Standard native child
observations use the original input scope and require a confirmed disposition
without truncated observation. A confirmed child stop for either budget limit
counts as failed. A saved legacy unknown disposition remains unresolved.
Child command launches still need exit evidence when the provider omits a work
segment.
When a background start was committed under the original turn, its scoped ACP
receipt must match the persisted task identity. A malformed or mismatched return binding
leaves the effect uncertain when the saved execution origin still points to
the selected request. A model delegate's accepted input leaves its round
identity on the parent request. A surviving caller for the same child round
must agree with the parent evidence. A later round or deletion of the child
leaves the parent's evidence available to cold resume. An independently
authenticated human delegation records its source on the child input across
later rounds and needs no ACP tool receipt. When an older admission has lost
its direct caller, the audit checks any possibly relevant work against the
recorded ACP receipt. The installed handoff and a verified earlier receipt
can place that work in a prior native history. The receipt applies only to
the exact delegation and work IDs.

An authenticated HTTP MCP call that the SDK rejects before entering its
registered tool settles without effects. Errors after the tool starts require
the original tool or domain's disposition.

The compatibility audit resolves eligible attempts in one scan. Its row,
payload and time budgets cover input selection, audit reads and validation,
leaving room for the shared SQLite transaction to finish. The read selects the
currently installed native history before projecting terminal bodies. Valid
tool and child metadata outside the selected request and attempt is excluded
before decoding the audit.
An exhausted read budget leaves the audit incomplete. The diagnostic reports
the missing evidence and, when known, the blocking request and attempt.
It does not establish a new unresolved effect.

When a history carries unresolved risk, the Owner seals Octopus HTTP MCP
admission for that attempt. The saved diagnostic and model instructions give
the same scope, reason and recovery path. The chat remains available if the
native session resumes. Native files and terminal operations keep their own
authorization. The diagnostic opens a [same-directory handoff](#same-directory-conversation-handoff)
with the same agent. A new human input can run while dispatch
is paused, leaving earlier unknown delivery and paused automatic work in place.

The earliest revision verified against the Antigravity 1.5.28 and 1.5.29
steering group samples is `925ec271116ccc7cb88b843b0a6c5352382d2e85`.
Its Reader and both Verifiers (offline and account layout) also handle the
controlled group whose answer spans the opening response. The initial
version 18 Verifiers reject the recorded steering contracts and the Reader reports
`input_unconfirmed`. Before [publication or rollback](current-storage-format.md#publication-boundary),
check the target against all retained facts, including history installation
evidence and any same-directory handoff bindings awaiting their first write.

## Native compaction requests

Codex App Server, Claude stream-JSON and Antigravity ACP admit compact for resumable native
history, both idle and busy. The original Owner applies ownership, readiness,
reservations, capacity, quota and retired-writer gates, then execution reloads
its durable payload. Unsupported runtimes/environments and absent history are
refused. No prompt, attachments, Wiki task, history replay or continuation/retry
is manufactured.

Antigravity cold-resumes the captured history on a new connection and checks
the bound root's latest command advertisement again under the business write
lock. It sends one `/compact` text block with the original prompt RPC and no
input challenge or attachments. The matched resume adopts the known root's
latest complete advertisement on that connection, including one received before
the response. A missing, withdrawn or malformed root advertisement leaves the
input unwritten until a usable snapshot is available again.
A matched `end_turn` records `compact.request_returned` once its input ACK commits.
When the return is clean and the saved evidence is complete, the browser
reports that the request returned with its effect unconfirmed. Tool activity
observed before the matching response qualifies the result, including a
permission request without a displayed tool row. A tool update with missing
invocation context leaves observations and effects unconfirmed. Cold resume
checks the original input, retirement and effects independently of the
command result, preserving any other unresolved MCP restriction.

In AGY 1.5.22 the command path has live evidence. ACP compaction observations
carry a session and compaction ID, and a same-root automatic compaction can
report completion while a manual request is active. This profile keeps manual
completion unconfirmed pending a causal association. Current root-window
observation has its own evidence requirement. See [ACP session compaction](https://agentclientprotocol.com/protocol/v1/prompt-turn#session-compaction).

The existing pending queue retains its ordinary order. Its sole selection point
first applies paused/priority eligibility, then chooses an eligible compact ahead
of ordinary inputs. Current work, its original human question and its owned
resources finish before native compact starts; independent BG/delegation
jobs are not a barrier. New inputs after compact admission queue rather than
steer. Previously admitted steer keeps its delivery eligibility; one proven
unaccepted and returned to the ordinary queue follows compact in its original
order. Automatic compaction updates observations without completing a pending
manual request. Compact does not implicitly Resume paused backlog or take an
extra execution slot while pending.

HTTP and WS accept `operation: {kind: "compact"}` with `client_request_id`.
Same ID/payload returns the original fact; different content/kind conflicts.
A new ID during an active compact is refused with `compact_in_progress` and
canonical request/client IDs, without an alias row or false acceptance. Lost
receipts permit GET confirmation of the original ID, never automatic POST/resend.
Each HTTP observation, including its response body, has a 30-second limit. POST
expiry only permits the original-ID GET; GET expiry retains the identity and
draft for confirmation. Leaving the view cancels observation and releases its
local request slot, without stopping the admitted native operation. Account
changes discard transient notices rather than transferring them to a new owner.

Claim commits before business I/O. Codex additionally persists possible-send,
ACK and exact root proof as independent facts; none means completion. Committed
root evidence can end startup without ACK, so the RPC timeout does not interrupt
an already proven execution. Claude uses the original pipe write and command
identity, without manufacturing RPC evidence. Original turn deadlines, finite
collection and Run retirement apply.
The terminal's native admission-close time is checked against overall/idle
budgets even after Owner storage waits; expiry preserves its original timeout
reason without granting compact a message continuation or retry.

Maintenance outcomes have no final answer. `compact.effect` is applied,
not_applied or unknown independently of success, failed or interrupted.
When the effect is unknown, a successful terminal requires affirmative
`compact.command_completed` evidence from the native driver. The optional
`compact.command_source` identifies that evidence. A terminal without either
effect or command confirmation is unconfirmed. Native failure, timeout and Stop
retain their business outcomes even when command completion or effect is known.
An unknown effect invalidates the old context sample with
`operation_unconfirmed`. The Owner publishes the committed invalidation ahead
of the compact terminal. A reliable post sample installed with its boundary
stays valid. An affirmative native report is required for a successful no-op.

Stop withdraws pending/dequeued-unstarted compact; Resume cannot revive it.
Ordinary messages during compact queue instead of steering. Startup withdraws
pending/proven-unsent work, preserves unknown or terminal facts and never replays.
Admission and the recovery transaction reject compact as a `recovery_of` source.
Saved maintenance records remain read-only.

`cancel_compact` uses the existing correlated WS command/receipt path with its
client command ID, session, request and service generation. It removes only the
matching pending compact. After claim it returns `already_started` and directs
the user to Stop; neither mailbox admission nor the handler retires the current
run. A stale, foreign or wrong-operation target cannot cancel another input.
Queue UI reads the authoritative dispatch snapshot, retaining the item until a
server replacement arrives. Refresh and other tabs observe the same claim;
local cancellation progress is not another queue authority.

The composer recognizes exact argument-free `/compact`, allowing surrounding
whitespace. Arguments show usage; prose mentions stay normal messages. Confirmed
acceptance clears only matching original account/session/draft command text;
attachments, uploads and later drafts remain. Status uses existing dispatch,
result and saved-input surfaces, without a separate retry workflow.
Claude's native failure reason and command outcome remain visible in live and
historical results, including EOF/Stop and an applied effect. An unassociated
terminal supplies a separate diagnostic and cannot change native history.

<a id="codex-native-input-evidence"></a>
## Codex 首输入证据与准备边界

普通 Codex App Server 的首输入和人工 steer 继续使用原 `client_submissions`，不另建投递或结果账本。
Owner 在标记请求 started、启动异步 claim/附件/凭据/配置准备之前，以短事务记录
初始 `not_sent` 并保留首 attempt 身份；真正执行沿用该身份。pending 行只允许初始
未发送证据，不能写发送事实；已证明未接纳的 steer 回队后，原输入可记录后续
普通执行的新 attempt。准备失败与早期 Stop 由此保留恢复
入口；driver 的直接 Harness 调用仍自行初始化同类事实。

| 原生证据 | 含义与后续行为 |
| --- | --- |
| `not_sent` | 未记录业务帧可能发送；spawn、握手、只读查询不算首输入执行。controller 修改的不确定性独立保留。 |
| `unknown` | 原 submission 已先提交可能发送边界及 RPC 身份，随后才能写业务帧。写前存储失败不发送，写后 ACK 丢失不自动重放。 |
| `accepted` | 原 start/steer 响应或匹配的完整 user-message client ID 证明接纳并关联原根 turn；不证明模型消费。 |
| `rejected` | 原生协议明确未接纳。当前 Owner 的未接纳 steer 可按原身份和顺序回普通队列；首输入或迟到拒绝按原恢复合同处理。通用内部错误不证明拒绝。 |

产品 input、attempt、RPC、native thread 与 turn 身份分别解释；细化不能覆盖已知
身份或倒退证据。thread 与输入证据一起提交，后续 writer 在原资源退休后读取
持久事实，不依赖一次实时事件被消费。driver 报告协议事实，原 Owner 唯一结算。
steer 另保留 `kind`、连接 generation 与预期 target turn；接受证明的 turn 必须与
该 target 相同。连接代次与原生身份共同隔离编号复用，原输入不能迁往下一轮。
写前 marker 与最终 target/lease 校验分别拥有持久不确定性和实际写入资格；原事务
仅在没有 marker 或证据均为 `not_sent/rejected` 时允许当前 steer 回队。

检查原生历史中的输入落盘证据时，先核对首条 `session_meta` 的 thread，再对
每条限长、换行完整的 JSONL 记录解码，按解码后的 turn、user 角色与完整
`input_text` 比对，允许等价的 JSON 转义。压缩或回滚清除先前命中。中途停止、
截断、超长或解码失败（含嵌套过深）都不能证明落盘，仍按原资源退役流程收尾。
该行长限制不适用于[控制器检查点](codex-backend.md#controller-history-cost)。

terminal 事务与查询保留未澄清的 unknown；成功根 terminal 不能替输入确认。
Stop 后仅允许细化原来已可能发送的输入的接受/拒绝证明，不能登记新 attempt、
重新发送或改写已提交的 interrupted outcome。已观察的接受/拒绝记录复用现有
取消保护和数据库总时限，不能因 reader 退休取消而丢失，亦不阻断进程取消启动。
除当前 Owner 尚未交付的已证明未接纳 steer 按原序回队外，明确未发送/拒绝者
进入既有恢复列表，用户检查原文和附件后，以带 `recovery_of` 的新身份明确提交。重启按已有
证据区分未发送与未知；旧行的空证据不回填为原生接纳或模型消费。重复浏览器
身份仍返回原回执，界面分别说明原生确认未知与准备变更未知。
原生证据提交只唤醒原 Owner 的合并通知信号；Owner 推进现有 dispatch revision，
使活动中的 Saved inputs 随接受证明刷新。已接收的 steer 保留原输入与接受证据，
不单独显示成功提示；独立的执行或送达未知仍保留检查入口，没有自动恢复执行按钮。
接受证明不提升为模型消费保证。回队后已作为普通请求执行的
输入不因旧 steer 证据留下错误通知。资格、顺序和容量见[steer 合同](inline-steering.md)。

## 实际输入来源与成本边界

输入分析沿原请求身份、生产路径、阶段和通道归属：已保存的可信原约束、当前
子任务、附件／fork 历史与异步返回材料分别解释。同文的不同请求仍有各自身份；
子工作需要的祖先约束不能用消费者不可读的宿主引用替代，返回材料也不增加授权。

逐层限制与派发消息各保留全文：前者属于跨层执行及返回合同，后者是独立保存的
消息正文。限制列表的位置不表示本次任务身份；返回回合也不能把上一轮末项当作
当前材料中的重复。精简须证明具体限制与本次正文同源，并保持保存、回放及两种
后端消费者的可读性。只有字节差异而没有这些关系及质量证据时，保留原展开。

Codex 的稳定 controller 参数、历史 checkpoint、动态 turn policy 与实际
`turn/start` 是不同阶段。resume 参数重复不证明模型历史重复消费；当前来源清空
及 human／unattended 策略由本次上下文解释。成本分别记录各实际 UTF-8 RPC 帧，
不将多个 RPC 相加为一帧，也不把接受、成功或历史安装证据当作语义质量结论。
工具成本取最终 CallToolResult 与 JSON-RPC／SSE 交付边界，并分别标明包络；
中间 shim 返回全文不证明最终交付或阅读。方法与复测条件见
[可选输入测量](../testing.md#optional-resource-experiments)。
