# 微博与雪球投递可靠性

## 不变量

1. 新内容先原子写入账号目录的 `delivery_outbox.json`，成功后才能推进抓取检查点。
2. Outbox 是投递状态的唯一事实源；`auto_feishu_sent.json` 和 `pending_feishu_posts.json` 仅作为兼容视图。
3. 每条消息独立处理并立即落盘，单条失败不得中断同账号后续消息或其他账号。
4. 不通过“历史归档中未出现在旧账本的全部帖子”推断补发范围。迁移时只导入旧账本明确记录的成功、过滤、失败项和旧待发送队列。

## 状态机

- `pending`：已持久化，尚未尝试。
- `sending`：发送调用正在进行；记录当前进程 PID，防止并发重复领取。
- `sent`：飞书明确返回成功；若返回消息 ID，则一并保存。
- `filtered`：相关性判断明确不推送。
- `retryable_failed`：确定未完成的失败，按 5 分钟起步指数退避，最长 6 小时。
- `delivery_unknown`：请求发出后超时、响应不可解析或进程在确认落盘前退出；服务端可能已经收到。延迟 6 小时受控重试，最多尝试 3 次，并保留潜在重复风险标记。

Outbox 损坏时采用 fail-closed：停止推进检查点并显式报错，不把损坏文件当成空队列。

## 健康字段

账号状态分别报告 `fetch_ok` 与 `delivery_ok`，并包含 `pending_count`、`failed_count`、`delivery_unknown_count`、`oldest_pending_at`、`last_delivery_at`。总状态不再用“抓取成功”掩盖投递失败。

## 验证范围

故障注入测试覆盖：第 N 条发送超时、不同异常类型、发送中进程退出后恢复、队列落盘后重启、相关性判断失败、飞书不可用、Outbox 损坏、Outbox 写入失败时不推进检查点，以及单账号失败时其他账号继续运行。
