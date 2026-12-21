# Connector 完整结果与权限

> **Status:** proposed — 超长结果取回和写入权限政策的待决范围。

工具响应存在体积上限，超限会提示收窄查询，没有统一的完整结果 handle。外部写入结果 unknown 不自动重放。

待决范围是哪些操作需要完整取回结果，以及哪些写入权限需要调整。现有明确授权继续适用，旧方案不能增加重复审批。

当前行为见[连接器合同](../implemented/connectors.md)，包括 [GitHub 令牌轮换](../implemented/connectors.md#github-token-rotation)和[迟到的资源拒绝](../implemented/connectors.md#token-failures-and-delayed-rejection)。具体设计由活动任务规格维护，计划不授予实施、发布或外部写入权限。
