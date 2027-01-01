# GameJack 一致性样本

本目录包含可由单条消息判定的合法与非法样本。消息结构定义见 [`../schema/protocol.schema.json`](../schema/protocol.schema.json)，规范性规则见 [`../protocol.zh-CN.md`](../protocol.zh-CN.md)。

依赖连接状态、暴露清单、动作模式或时序的规则不能仅由单条样本判定，不在本目录覆盖范围内。例如 `delta` 型 `signal` 不得携带 `ttl_ms`，判定需要对应的 `action_defs`。

## 合法样本

| 文件 | 对应规则 |
|---|---|
| `valid/001-join-new.json` | 首次加入，规范第 5.1 节 |
| `valid/002-join-reconnect.json` | 携带 `token` 重连，规范第 5.1 节 |
| `valid/003-join-gateway-count.json` | 网关申请多个 Actor，规范第 5.1 节 |
| `valid/004-joined.json` | 握手成功响应，规范第 5.2 节 |
| `valid/005-sync.json` | 请求当前状态帧，规范第 5.3 节 |
| `valid/006-leave.json` | 主动释放 Actor，规范第 5.4 节 |
| `valid/007-act.json` | 离散动作，规范第 7.2 节 |
| `valid/008-signal-state.json` | 状态型连续信号，规范第 7.3.1 节 |
| `valid/009-signal-revoke.json` | 显式撤销连续信号，规范第 7.3.1 节 |
| `valid/010-signal-delta.json` | 增量型连续信号，规范第 7.3.2 节 |
| `valid/011-goal-start.json` | 启动长任务，规范第 7.4 节 |
| `valid/012-goal-cancel.json` | 取消长任务，规范第 7.5 节 |
| `valid/013-frame.json` | 状态帧，规范第 8.1 节 |
| `valid/014-ack-ok.json` | 成功回执，规范第 8.2 节 |
| `valid/015-ack-business-failure.json` | 业务失败回执，规范第 8.2 节 |
| `valid/016-ack-goal-running.json` | 任务运行中回执，规范第 8.2 节 |
| `valid/017-goal-event-terminal.json` | 任务终态事件，规范第 8.3 节 |
| `valid/018-warn.json` | 连续信号丢弃汇总，规范第 8.4 节 |
| `valid/019-error.json` | 错误消息，规范第 5.5 节 |

## 非法样本

| 文件 | 违反规则 |
|---|---|
| `invalid/001-join-missing-v.json` | `join` 缺少必填字段 `v`，规范第 5.1 节 |
| `invalid/002-join-mutual-exclusion.json` | `token` 与 `count` 同时出现，规范第 5.1 节 |
| `invalid/003-join-duplicate-tokens.json` | `tokens` 含重复元素，规范第 5.1 节 |
| `invalid/004-joined-missing-finished-goals.json` | `actors[]` 缺少 `finished_goals`，规范第 5.2 节 |
| `invalid/005-act-missing-id.json` | `act` 缺少必填字段 `id`，规范第 7.2 节 |
| `invalid/006-frame-exposed-missing-name.json` | `exposed` 缺少必填字段 `name`，规范第 8.1 节 |
| `invalid/007-ack-failure-without-code.json` | `ok` 为 `false` 时缺少 `code`，规范第 8.2 节 |
| `invalid/008-goal-event-unknown-status.json` | 任务状态不在已定义集合内，规范第 8.3 节 |
| `invalid/009-warn-count-zero.json` | `count` 不是正整数，规范第 8.4 节 |
| `invalid/010-signal-value-string.json` | `signal.value` 类型非法，规范第 7.3 节 |
| `invalid/011-error-code-not-snake-case.json` | 错误码不是小写 `snake_case`，规范第 2.4 节 |
| `invalid/012-unknown-message-type.json` | 客户端未知消息类型，规范第 2.5 节 |
