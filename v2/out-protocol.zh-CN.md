# GameJack 核心协议规范：Out 方向（游戏怎么把局面告诉你）

> 状态：v2 新构思草案（2027-01-01 起草并按评审修订，待 LIU 审）。三件套统一主版本，线版本 `v: "2"`。与 [`in-protocol.zh-CN.md`](in-protocol.zh-CN.md)、[`session-protocol.zh-CN.md`](session-protocol.zh-CN.md) 构成三件套。
> 定位：只管“局面、回执与事件怎么无歧义地送回操作者”。游戏状态里放什么字段、多久推一帧，由游戏自己决定；协议只管信封。

---

## 1. 先记住 3 条最基本的约定

- **帧是主干，事件只补帧答不了的**：状态帧（`frame`）告诉你“现在什么样”；`ack` 告诉你“我刚才那招怎么样了”；`goal_event` 告诉你“长任务为什么结束了”；`warn` 告诉你“你发的连续信号被丢了多少”。没有第五种消息——模态打断（弹窗、过场、回合切换）不靠专用事件，靠帧里暴露清单收缩并带局面名（见 §2），游戏有事找你时你自然停手，还知道为什么停。
- **按 `Actor` 分开推**：每个 `Actor` 有自己的暴露清单和视角，帧和事件都带 `actor`。单连单 `Actor` 的客户端可以忽略该字段；网关复用多 `Actor` 时靠它分发。
- **未知字段一律忽略，未知 `type` 分方向**：同主版本内只许 additive 演进（加可选字段、加新事件类型）。客户端收到服务端不认识的字段或 `type` 直接跳过，不报错、不断连；服务端收到客户端未知 `type` 报 `malformed`（见 In 规范 §4、Session 规范 §1）——客户端发错消息要让它知道，服务端加新事件不能打断旧客户端。

---

## 2. 状态帧 `frame`（主干）

游戏按自己的节奏向每个 `Actor` 推帧（每 tick、降频或按变化均可），决策局面变化时必须推（见下方推帧节奏）：

```json
{
  "type": "frame",
  "actor": "ai_1",
  "seq": 1043,
  "exposed": { "name": "dialog_choice", "actions": ["dialog.confirm", "dialog.cancel"], "deadline_ms": 8000 },
  "state": { "hp": 72, "pos": [12.5, 3.0], "scene": "tavern" },
  "goals": [ { "goal_id": "g_01", "action": "locomotion.move_to", "status": "running", "progress": 0.4 } ]
}
```

- **必填**：`type` (`"frame"`)、`actor`、`seq`（推帧时的 `current_seq`，单调不减、切关不归零；只在决策局面变化时推进，见 In 规范 §3.3，未推进时连续帧 `seq` 相同合法）、`exposed`、`state`。
- **`exposed`（当前暴露清单）**：
  - `name`（必填，游戏自定义小写 `snake_case`）：当前局面名，如 `combat`、`dialog_choice`、`loading`、`enemy_turn`。暴露收缩时靠它分清“弹窗要决策 / 加载要等 / 对方回合要等”，不需要额外的打断事件。
  - `actions`（必填，字符串数组）：此刻合法的动作名，必须是 `action_defs` 的子集。不在清单里的动作按 In 规范拒收（`not_controllable`）或丢弃；未发布前默认空集（fail-closed）。
  - `deadline_ms`（可选，正整数）：限时局面距截止的剩余毫秒（推帧时计算，客户端以收到时刻起算，仅供决策参考，不是硬保证）。无限时不带。
- **`state`（游戏自定义对象）**：协议不规定字段。纪律只有一条——**只放决策需要的字段**。帧推得勤，肥一分就贵一分：曾有实机帧里一个装饰性列表占了 70% 体积。坐标、血量、敌人列表这类决策输入放；渲染细节、恒定不变的静态数据（已在 `action_defs` 下发）、能从已有字段推导的冗余量，不放。
- **`goals`（可选）**：该 `Actor` 运行中的长任务列表，每项 `{goal_id, action, status: "running", progress?}`。带不带由游戏决定；但终态事件（§4）无论如何必发，不靠帧兜底。
- **推帧节奏**：`current_seq` 只在决策局面变化时推进（In 规范 §3.3），**推进必须推帧**，客户端靠新帧的 `seq` 出下一招；局面不变时推帧可降频或按变化推，`seq` 不变或跳号均合法，客户端只比较大小、不假设连续。**暴露清单变化（`name`/`actions`/`deadline_ms` 任一变化）即决策局面变化：必须推进 `current_seq` 并立即推帧**，不受降频影响——否则客户端不知道控件已经下线，还按旧清单出招。慢思考客户端在局面不变期间出招不会 `seq_stale`，这正是 `strict_seq` 能用于回合制与 LLM 场景的前提。
- **首帧**：`joined` 之后服务端**必须立即推一帧**（当前 `seq`、当前 `exposed`、状态快照，不推进 `current_seq`），客户端加入即可决策，不等下一个 tick。`sync` 的响应也是这样一帧（见 Session 规范）。

---

## 3. 回执 `ack`（你那招怎么样了）

`act` 与 `goal.*` 每请求**恰好一条** `ack`，在 tick 消费该请求时产生：

```json
{ "type": "ack", "actor": "ai_1", "id": "r_01", "ok": true }
{ "type": "ack", "actor": "ai_1", "id": "r_02", "ok": false, "code": "not_enough_mana" }
{ "type": "ack", "actor": "ai_1", "id": "r_03", "ok": true, "goal_id": "g_01", "goal_status": "running" }
```

- **必填**：`type` (`"ack"`)、`actor`、`id`（原请求编号）、`ok`。
- **`ok: false` 时必带 `code`**（小写 `snake_case`）：协议层拒收用 In 规范的原因码（`malformed`、`actor_unauthorized`、`id_conflict`、`unknown_action`、`invalid_params`、`not_controllable`、`seq_stale`）；**业务失败由游戏在同一条 `ack` 里写回业务码**（如 `not_enough_mana`、技能冷却中）——不许先回 `ok: true` 再让客户端从帧里猜。游戏在 tick 内同步判定不了的异步结果不补发第二条 `ack`，走帧或 `goal_event`。
- **`goal.start` 与 `goal.cancel` 的 `ack` 另带 `goal_id` 与 `goal_status`**（`running` 或终态，终态时带 `reason`）；`goal.cancel` 取消已结束任务回其终态与 `reason`，取消不存在的任务回 `ok: true, code: "noop"`（幂等，不报错，此时无 `goal_status`）。
- **去重重放**：同 `id` 重发返回上次那条 `ack` 原样（包括业务失败的），不重复执行。**例外：`goal.start` 重发（同 `id` 且同 `goal_id`）一律返回任务最新状态**——运行中回 `running`，去重窗口内已终态回终态与 `reason`，不原样重放当初的 `running` 回执（否则断线期间结单的任务永远判断不出来）。协议层拒收与 `noop` 不入去重缓存，规则见 In 规范 §3.2。
- `signal` **没有 `ack`**（高频连续输入逐包回执既费带宽也无意义），被丢弃时走 `warn`（§5）。

---

## 4. 长任务事件 `goal_event`（为什么结束了）

```json
{ "type": "goal_event", "actor": "ai_1", "goal_id": "g_01", "status": "failed", "reason": "path_blocked" }
{ "type": "goal_event", "actor": "ai_1", "goal_id": "g_01", "status": "running", "progress": 0.4 }
```

- **终态必发**：任务进入 `succeeded` / `failed` / `cancelled` 任一终态时，服务端必须发一条 `goal_event`（`status` 为终态，失败或游戏主动取消时带 `reason` 业务码）。**进度条不能替代终态事件**：进度停滞或归零分不清是被打断、超时、被取消还是自己取消的，四种后续完全不同。
- **进度可选**：`status: "running"` 的进度事件游戏想发才发，`progress` 为 0–1 数字；也可以只在帧的 `goals` 里带进度。两者都不发也合法，客户端只等终态。
- 终态事件只发给任务所属 `actor` 的当前连接，不补发历史事件。**断线期间结单的任务靠 `joined` 判定**：`joined.actors[]` 同时带运行中 `goals` 与去重窗口内已终态 `finished_goals`（每项 `{goal_id, action, status, reason?}`，见 Session 规范 §2）。判定：`goal_id` 在 `finished_goals` 里即已终态（状态与原因俱全）；在 `goals` 里即仍在跑；两边都没有且 `session_id` 已变即随游戏重启作废；两边都没有且 `session_id` 未变即已超出保留窗口，按未知处理（需要确切结果的任务应在窗口内重连核对）。重发原 `goal.start` 亦返回最新状态（§3），两条路互为备份。

---

## 5. 限频告警 `warn`（你的连续信号被丢了）

`signal` 非法（不存在的 `action`、数值类型不对、`NaN`/`Infinity`、未暴露）时静默丢弃，但不能让操作者永远蒙在鼓里：

```json
{ "type": "warn", "actor": "ai_1", "action": "locomotion.move", "code": "invalid_params", "count": 37 }
```

- 同 `(actor, action, code)` 在 **1000ms 窗口内合并计数**，窗口结束发一条汇总，`count` 为窗口内丢弃条数。`code` 用 In 规范原因码（`unknown_action`、`invalid_params`、`not_controllable`、`actor_unauthorized`、`malformed`）。
- `warn` 是诊断信号不是控制信号：客户端收到后应修正发包（查 `action_defs` 与当前 `exposed`），服务端不因 `warn` 断连或降级。

---

## 6. 槽位占用 `slot`（Co-Pilot 扩展，Core 不发）

多人抢控同一角色时，channel 的控制权易主才发一条，不逐 tick 广播：

```json
{ "type": "slot", "channel": "vehicle.steer", "owner_actor": "human_1", "priority": 10 }
```

- `owner_actor: null` 表示无主。Core 单 `Actor` 场景永不发送本消息，字段先占位，语义随 Co-Pilot 扩展（未来方向）一并定义。

---

## 7. 速查表

### 消息一览（服 → 客）

| `type` | 何时发 | 必填字段 |
|---|---|---|
| `frame` | 按游戏节奏；`current_seq` 推进（含暴露清单变化）时必须立即一帧；`joined` 后与 `sync` 时立即一帧 | `actor`、`seq`、`exposed{name,actions}`、`state` |
| `ack` | 每条 `act`/`goal.*` 恰一条，tick 消费时 | `actor`、`id`、`ok`（失败带 `code`） |
| `goal_event` | 终态必发；进度可选 | `actor`、`goal_id`、`status` |
| `warn` | 非法 `signal` 丢弃的 1000ms 汇总 | `actor`、`action`、`code`、`count` |
| `slot` | 仅 Co-Pilot 扩展，控制权易主时 | `channel`、`owner_actor`、`priority` |
| `joined` / `error` | 握手与错误，见 Session 规范 | — |

### 错误码归属（登记表，新码先登记再使用）

| 层 | 错误码 | 出现位置 |
|---|---|---|
| Session | `version_mismatch`、`room_full`、`message_too_large`、`internal_error` | `error.code` |
| Session / In 共用 | `malformed`、`actor_unauthorized` | `error.code`（握手/运行期）或 `ack.code`/`warn.code` |
| In | `id_conflict`、`unknown_action`、`invalid_params`、`not_controllable`、`seq_stale`、`noop` | `ack.code` / `warn.code` |
| 游戏业务 | 任意小写 `snake_case`（如 `not_enough_mana`、`path_blocked`） | `ack.code` / `goal_event.reason` |

### 边界

- **In**：消息语义——三原语、门控、去重、`strict_seq`。
- **Out**（本文）：帧信封、`ack`/`goal_event`/`warn`/`slot` 的封装与发送时机。`ack` 归 Out，Session 不定义回执。
- **Session**：握手、`actor` 注册/凭据、能力广告、`limits`。

### ext（可选扩展，Core 不含）

观战 `thought`/`intent` 流、回放、增量帧（delta frame）、Co-Pilot 抢控（含 `slot` 语义）。扩展经 Session 的 `capabilities` 广告发现，未广告即未启用，客户端不得假设存在。
