# 安装生命周期：准入、自然排空与交接

> **Status:** implemented — 安装资源归属、领域排空事实、原请求交接收据与正常退出边界。

`InstallationOwner` 持有当前安装的独占存储锁，受管配置额外绑定实际服务 owner、
资源根、host 与 port。资源 marker 证明安装归属，不能靠改 marker 接管别人的
数据。standalone 仍须通过安装锁及归属检查，但没有受管 supervisor 的原代退休
证明，不能承诺清理未知历史进程。离线操作取得同一所有权前，受管服务必须实际
退出且没有未结束 Job。

## 启动与就绪

受管启动先核验实际服务身份和旧代退出。受管和独立服务都在安装锁内只读检查
主库格式（含已提交 WAL），通过后才能新建写入者运行目录。随后完成输入、会话、
fork 与 Wiki 恢复。恢复失败不开放 producer 和执行输入；数据库对象存在不表示
ready。`/health` 是存活信息；`/ready` 反映 `ServiceHealth` 的 starting／ready／
stopping／故障事实，不能用 health 200 替代业务准入。

应用恢复在安装锁内、恢复投递和开放输入前，先保留原执行身份。按同账户当前绑定、
历史关联和共享目录后继追踪委派、后台任务及 Git 写入。后端和安装脚本在应用
`.runtime/writers/` 登记，关联后台任务在安装的运行时目录登记。子进程等待
进程组身份完整落盘并排他发布后才执行命令。放行失败时先回收进程，再按本次
发布的文件身份清理。恢复和只读导出遇到扫描不全时保留原退出凭据。同名替换
不能继承旧文件的退出证明。输入中断、任务归档、脚本消失
或取得安装锁都不能证明原进程组退出。首次升级没有句柄覆盖记录时，只有旧配置
已绑定这些资源且本次启动核实了原服务组为空，才可认定该组中未登记的旧进程
已退出。新配置的服务不能为此前独立运行的进程作证。已知进程组、句柄、Git
写入和既有阻断仍逐项核实。核验受管范围时，结合本次启动身份、单元任务数与
服务进程的线程清单，区分进程自身线程和额外写者。

单个应用的阻断或退出记录读取或保存失败时，保留原有证据，只阻断该应用的冲突操作，
拒绝无法持久化的人工确认。所属账户导出时仍须核实退出。若首次升级尚未证明旧进程
退出且无法读取或保存应用标记，安装的 `coverage.json` 保留本次宿主启动期内待核实的
应用 ID。启动和只读导出共用该范围，直到能由应用自身的标记接管或宿主重启。

受管旧代退出已核实但应用退役记录无法读写时，安装在更新本代身份前把原服务范围
按应用和原执行身份保留在同一份 `coverage.json` 中。后续启动须再次核验服务范围、
会话、请求、代次、宿主启动标识和进程组，已知存活的进程组仍会阻断。应用退役记录
保存成功后移除该项。其他请求不能继承证明，离线导出不能代为补写。

核验依据包括宿主启动标识、原进程组、覆盖该资源的旧代退出证明及 Git 退出检查。
跨宿主重启或进程组已退出时自动清理过期句柄。同次启动仍无法核实时保留阻断记录，
管理行显示 `writer_exit_unconfirmed`，允许查询和停止，禁止冲突执行、换绑、
启动后端和销毁证据。停止并核实原进程后重启服务即可重查。

若缺少可自动核实的证据，进程所有者须先确认全部相关写入已停止，持续停写至
交接完成。在受管单元外使用一次 `octopus serve --confirm-app-writers-exited APP_ID`，
多个应用分别传参。日志记录范围、操作者和时间。不能越过已知存活组、证据目录
不可访问或 Git 限制。受管启动在安装锁内建立一次性监听，释放锁后只向同一
用户且 PID 与该单元 MainPID 一致的服务交付。启动、交付和就绪确认共用 90 秒。
超时或连接丢失时结果未知，先查本次服务和启动日志，再决定是否重试。
保留已收束执行的退出依据，后续启动无需重复确认。
恢复按当前绑定复核入口及遗留构建，保留已提交结果和未知结果的区别，不重发输入。
删除中的应用保持关闭，仅显式重试继续删除。详见[应用状态](applications.md#lifecycle)。

`previous_writers_retired` 只用于原代输入／Wiki 引用恢复，不把历史 unknown 改为
未执行，也不伪造通知 ACK。Fork 恢复另核验实际空 cgroup 和本次 systemd
invocation，在已保存的写者属于同一主机、安装及受管范围且来自不同 invocation
时采纳退出证明。原代 PID 数字、managed 标志或 session idle 均不能代替真实
退出。正常发布等自然排空；fatal 强制退出属于既有故障边界。

## 领域事实与封口收据

各原 owner 的 `drain_blockers()` 即时解释自己的接纳、执行、交付与清理责任。
安装层显式组合 HTTP/WS、会话、BG、委派、Wiki worker/Registry/通知、
AppAgent/backend/bridge、各 Harness 的 one-shot、登录、scheduler 与主库事实，
不读取其私有队列、锁或第三方 executor 字段；不另建活动账本、持久 idle 状态
或通用关闭事务。
观察只说明本次阻塞，不能跨 await 当作交接许可，也不启动、取消或重绑业务。

会话包括 Owner 命令、准备与迟到 spawn、输入队列、问题、发布、退休和失败接管，
以及短锁外仍被原 owner 持有的配置/lifecycle 操作。BG/委派继续保有原
启动、终态回流和保存责任，已结束但清理未确认的任务仍阻塞。失败 Owner 只有原
清理成功、原通知退出且没有保留输入时才能解除阻塞。自动归档明确在写前被拒时，
调用方收到原错，Manager 保留诊断，失败 Owner 仍关闭准入。若已证明没有遗留写入
或资源责任，首次关停即可关库。已提交的归档只续办通知。会话、发布者和委派在
同一截止时间内等待收尾，超时保留原任务和未确认项以便续等。
空闲 held 模型宿主及 App
server 可留到正常 shutdown 退休，不能仅因进程存活永久等待。
准备失败的收束遵守原领域规则：[委派](agent-collaboration.md#invocation-and-identity)
先完成引用准备再创建 child。
尚未确认的输入、提交或资源清理仍保留 blocker；它不是活模型或子进程的证明，
也不能因数据库已有 failed 就绕过原 owner。

排空同步关闭[额度探测](codex-performance-monitor.md#usage-and-subscription-quotas)
的新建与加入入口。已接纳探测由原进程负责人等待退出。

one-shot 在首次可能挂起前由原 Harness 登记，公共调用超时或二次取消后仍持有
迟到 spawn、原进程组和私有配置清理。只有真实退出与清理都确认才解除 blocker；
task.done() 不能代替退休成功，失败证据继续阻塞。quiesce 同步关闭各 Harness
准入，shutdown 等待原退休 future；详细责任归[Harness 合同](harness-layer.md)。

连接器登录的未领取链接不阻塞排空，空闲检查不消耗链接。最终检查和关闭准入之间
不让出执行权。封口后拒绝新链接和未领取的回调，需重新发起。已领取的回调即使
显示取消也保留排空责任，关库前须等待原任务；未确认写入时保留数据库和阻塞原因。

Harness OAuth 登录从首次完成请求接管到完整凭据提交持有同一 task。等待者离开或登录
显示 cancelled 都不能释放仍在执行的 provider/提交责任；GC 不移除活 task。
quiesce 同步关闭 OAuth 登录准入，正常 shutdown 在关闭数据库之前加入原 task。
未确认退休仍保留 blocker，关闭失败按 writer 失败保留数据库，而不是清空登录表。
具体取消回执与有界等待归[凭据合同](harness-credential-reauth.md#claude-oauth-operation-ownership)。

Registry 在排出同步线程前登记原操作，覆盖尚未借用 Store 的空隙；取消等待不
释放仍在运行的线程责任。最终交接以非阻塞短 guard 保护 Registry 与 Store 借用
准入，无法取得或仍有活操作就拒绝，不在事件循环等线程退出。普通调度/借用封口
后，原 shutdown 仍拥有最后同步和资源关闭；同步结束后先观察停止意图，再决定
是否进入下一普通 reconcile 阶段，不能因新准入已关而跳过最终清理。

Wiki 通知从 outbox 读取、主库 receive、会话返回到原 ACK 全程持责。轮询 sleep、
临时失败或业务已终态不能消除未 ACK 责任；事实直接查询原通知账本，不缓存第二
份待投递状态。排空检查覆盖所有已登记账户，包括受阻账户。统一只读入口采用
零锁等待。打开、PRAGMA 或查询时可证明无事务和副作用的 BUSY/LOCKED 拒绝交接。
权威存储 IOERR、损坏或事务结束失信仍以 70 退出。无待交付责任的常驻接收循环不阻塞。
App bridge 的准备、文件效果、保留的失败清理及未确认 journal 同样阻塞；durable
证据存在不等于清理完成。AppAgent 响应/原执行与 backend 启停由各原 owner 报告。

HTTP 责任直到原 ASGI app 完成，发出 headers 不是完成点；被动 MCP 接收沿既有
规则处理。WS 只计正在处理输入的区间，空闲连接不阻塞。scheduler 自己观察已排出
回调及注册操作；DB 自己观察 writer 和已有独占操作，shutdown 收尾仍可使用原库。

管理员 `POST /api/installation/quiesce` 先让委派恢复合资格的原问题回执观察。
委派登记只读恢复，沿原 delivery 核对已有回执。在途恢复仍是阻塞项，本次请求
返回 409，之后可重试。该步骤在最终事实检查之前，交接仍依据当次同步检查。

quiesce 在同一事件循环同步段完成最终事实检查、
必要 producer 封口和成功收据发布，跨线程准入由上述 guard 保证。封口前 busy
返回 409，producer 保持开放，等待自然完成；不为发布取消真实工作。第 N 个 gate
失败时没有成功 marker，已经关闭的 owner 保持真实状态并负责可重复收尾，服务
不伪装普通 busy 重开。全部封口成功才设置原 `offline_request` 并返回明确的
`status=stopping` 和原 `request_id`。

同 ID 重试返回同一成功事实；不同 ID 不得冒领。`/ready` 只在成功后带原 marker；
导出的 `managed_source` 同时检查 HTTP 状态、明确 stopping 和原 ID，缺 status、
部分失败或错误 ID 都不是成功。丢响应可按原 ID 找回收据；无法确认就保持未知，
不据此停服务。收据证明安全交接资格，进程及 writer 的实际退出仍由随后正常
shutdown 与外部服务 owner 证明，不把逐域封口称为全安装原子事务。

ASGI lifespan 退出时，在第一次异步等待前同步关闭已启动的 AppAgent 准入。
等待中的请求和新请求均不能再登记执行，准入关闭返回 503。已接纳工作仍由原
owner 收尾。部分启动失败同样只封闭已启动的组件，重复关闭不重开准入。

隔离安装/HTTP/ready/导出、真实同步线程、持久通知、桥接文件及子进程故障注入
回归验证拒绝与放行；实际生产服务不作为故障注入对象。未来新增内部资源在原
owner 纳入事实与退休，新增业务域才扩展安装层的显式组合。

## 源码、使用者与验证

安装身份及锁见[service_installation.py](../../server/service_installation.py)，
准入与交接见[main.py](../../server/main.py)、
[installation_admission.py](../../server/installation_admission.py)和
[service_health.py](../../server/service_health.py)。
`tests/test_installation_drain.py`、`tests/test_installation_admission.py`、
`tests/test_installation_storage_failure.py`覆盖领域阻塞、失败封口、原请求收据、
存储失信和真实资源责任。

离线账户导出与发布都消费同一原请求交接结果，不各自猜测安全 idle。
操作步骤分别归[账户搬迁](../backup-and-migrate.md#account-export-and-import)和
[本机发布](../local-wsl.md#自动发布)，存量布局与有限转换归
[存储合同](current-storage-format.md)。本文不维护第二套 systemd 命令或升级脚本。
