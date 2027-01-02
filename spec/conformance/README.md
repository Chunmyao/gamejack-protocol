# GameJack 一致性样本

本目录包含可由单条消息判定的合法与非法样本。消息结构定义见 [`../schema/protocol.schema.json`](../schema/protocol.schema.json)，规范性规则见 [`../protocol.zh-CN.md`](../protocol.zh-CN.md)。

依赖连接状态、暴露清单、动作模式或时序的规则不能仅由单条样本判定，不在本目录覆盖范围内。例如 `delta` 型 `signal` 不得携带 `ttl_ms`，判定需要对应的 `action_defs`。

## 合法样本

| 文件 | 对应规则 |
|---|---|
| `valid/001-join-new.json` | 首次加入，规范第 5.1 节 |
| `valid/002-join-reconnect.json` | 携带 `token` 重连，规范第 5.1 节 |
| `valid/003-join-gateway-count.json` | 网关申请多个 Actor，规范第 5.1 节 |
| `valid/004-joined.json` | 握手成功响应，含每 Actor `current_seq` 与带 `description`/`params`/`destructive` 的 `action_defs`，规范第 5.2、6.1 节 |
| `valid/005-sync.json` | 请求当前状态帧，规范第 5.3 节 |
| `valid/006-leave.json` | 主动释放 Actor，规范第 5.4 节 |
| `valid/007-act.json` | 离散动作，规范第 7.2 节 |
| `valid/008-signal-state.json` | 状态型连续信号，规范第 7.3.1 节 |
| `valid/009-signal-revoke.json` | 显式撤销连续信号，规范第 7.3.1 节 |
| `valid/010-signal-delta.json` | 增量型连续信号，规范第 7.3.2 节 |
| `valid/011-goal-start.json` | 启动长任务，规范第 7.4 节 |
| `valid/012-goal-cancel.json` | 取消长任务，规范第 7.5 节 |
| `valid/013-frame.json` | 状态帧，含 `state.untrusted` 不可信文本，规范第 8.1 节 |
| `valid/014-ack-ok.json` | 成功回执，规范第 8.2 节 |
| `valid/015-ack-business-failure.json` | 业务失败回执，规范第 8.2 节 |
| `valid/016-ack-goal-running.json` | 任务运行中回执，规范第 8.2 节 |
| `valid/017-goal-event-terminal.json` | 任务终态事件，规范第 8.3 节 |
| `valid/018-warn.json` | 连续信号丢弃汇总，`invalid_params` 带 `param_path`，规范第 8.4、9.4 节 |
| `valid/019-error.json` | 错误消息，规范第 5.5 节 |
| `valid/020-ack-goal-start-rejected.json` | 被拒 `goal.start` 的 `ack`，不带 `goal_status`，`not_controllable` 带恢复字段，规范第 8.2、9.4 节 |
| `valid/021-ack-seq-stale.json` | `seq_stale` 带该 Actor 的 `current_seq`，规范第 7.8、9.4 节 |
| `valid/022-ack-invalid-params.json` | `invalid_params` 带 `param_path`，规范第 6.3、9.4 节 |
| `valid/023-error-token-index.json` | 批量 `tokens` 失效带 `token_index`，规范第 5.1 节 |
| `valid/024-error-room-full.json` | `room_full` 带 `retry_after_ms`，规范第 5.1、9.4 节 |
| `valid/025-warn-not-controllable.json` | `warn` 的 `not_controllable` 带 `exposed_name` 与 `actions`，规范第 8.4、9.4 节 |
| `valid/026-join-auth.json` | `auth` 握手扩展携带 `scheme`/`credential`，规范第 11.6 节 |
| `valid/027-join-spectator-omniscient.json` | 鉴权申请全知观战扩展，规范第 11.7 节 |
| `valid/028-joined-spectator-omniscient.json` | 全知观战 `joined` 含 `spectator_view` 与 `max_thought_length`，规范第 11.7 节 |
| `valid/029-thought.json` | Actor 上行思考消息，规范第 11.7 节 |
| `valid/030-thought-event.json` | 全知观战下行思考流事件，规范第 11.7 节 |
| `valid/031-actions-updated.json` | 按 Actor 增量更新动作定义，规范第 11.8 节 |
| `valid/032-handoff.json` | 先建后断跨服移交指令，规范第 11.9 节 |
| `valid/033-error-auth-required.json` | 缺少鉴权或不支持方案返回 `auth_required` 与 `schemes`，规范第 11.6 节 |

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
| `invalid/013-joined-top-level-current-seq.json` | `joined` 顶层出现 `current_seq`，规范第 5.2 节 |
| `invalid/014-joined-actor-missing-current-seq.json` | `actors[]` 缺少 `current_seq`，规范第 5.2 节 |
| `invalid/015-ack-failure-with-goal-status.json` | 失败 `ack` 携带 `goal_status`，规范第 8.2 节 |
| `invalid/016-act-missing-params.json` | `act` 缺少必填字段 `params`，规范第 7.2 节 |
| `invalid/017-action-def-missing-description.json` | 动作定义缺少 `description`，规范第 6.1 节 |
| `invalid/018-action-def-act-missing-params.json` | `act` 动作定义缺少 `params`，规范第 6.1、6.3 节 |
| `invalid/019-action-def-state-signal-no-default-no-value-type.json` | `state` 型 `signal` 无 `default` 且无 `value_type`，规范第 6.1、6.4 节 |
| `invalid/020-ack-seq-stale-missing-current-seq.json` | `seq_stale` 缺少 `current_seq` 恢复字段，规范第 9.4 节 |
| `invalid/021-ack-not-controllable-missing-actions.json` | `not_controllable` 缺少 `actions` 恢复字段，规范第 9.4 节 |
| `invalid/022-join-spectator-with-count.json` | `role: "spectator"` 与 `count` 混传，规范第 11.5 节 |
| `invalid/023-signal-float-ttl.json` | `signal.ttl_ms` 为非整数浮点数，规范第 7.3 节 |
| `invalid/024-thought-empty-text.json` | `thought.text` 为空字符串，规范第 11.7 节 |
| `invalid/025-actions-updated-replace-with-remove.json` | `actions_updated` 中 `replace: true` 与 `remove` 混传，规范第 11.8 节 |
| `invalid/026-handoff-invalid-uri.json` | `handoff.target_uri` 非 `ws://`/`wss://` 地址，规范第 11.9 节 |
| `invalid/027-join-auth-missing-credential.json` | `join.auth` 缺少 `credential`，规范第 11.6 节 |
| `invalid/028-joined-reserved-actor-name.json` | `joined.actors[].actor` 使用保留名 `spectator`，规范第 10.1 节 |
| `invalid/029-spectator-view-delayed-zero.json` | `spectator_view` 中 `release_policy: "delayed"` 时 `delay_ms` 为 0，规范第 11.7.2 节 |
| `invalid/030-actions-updated-empty-upsert.json` | `actions_updated.upsert` 为空对象，规范第 11.8 节 |
