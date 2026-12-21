# 原生运行时的能力边界

> **Status:** paused — AGY 子活动续时与独立取消等待新证据。任意 post-final 递归和额外实机核验未纳入当前承诺。

普通 Codex 按 attempt 绑定原生根，保留活动根内协作与有界尾部处理，不保证根终态后任意深度子树自动闭合。Claude 的条件宿主复用有独立边界。

AGY 1.5.31 新建和恢复会话的 ACP 样本只证实了[父会话的调用](../implemented/native-subagents.md#acp-session-trees)。要用子任务进展延长等待，需先确认进展属于哪次子任务。要独立取消，还需在当前连接上核实取消目标与能力。两项分别等待新证据。

[人工轮内引导](../implemented/inline-steering.md#current-capability-and-delivery)按当前连接协商。后台任务结果与委派终态仍按成功接纳顺序排队。

待决范围：只有实际目标需要更强执行语义时才制定规格。Claude 实机模型配置核验须单独选择环境与范围，未执行不能称为故障。

当前合同：[领域说明](../implemented/codex-backend.md)。本条记录需求边界，不预选实现方案，
也不构成开工、发布或数据操作授权。具体设计由获授权的活动任务规格维护。
