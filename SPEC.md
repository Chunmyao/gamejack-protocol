# GameJack (GJ) v0.4 Specification

> **范围**：面向回合制、步进演出与不完全信息博弈的非视觉、语义原生外设协议。  
> **规范性用语**：本文中的 **MUST**、**MUST NOT**、**SHOULD**、**SHOULD NOT** 与 **MAY** 按 RFC 2119 语义解释。  
> **机器可读定义**：[`schemas/gamejack-0.4.schema.json`](schemas/gamejack-0.4.schema.json)；静态样本集见 [`conformance/fixtures/`](conformance/fixtures/)；动态黑盒验收工具为 `gj check`（[`conformance/check_server.py`](conformance/check_server.py)）。

---

## 1. 概述与职责边界

### 1.1 逻辑层直出

- 实现 **MUST** 从游戏逻辑层直接生成状态与合法动作，避免以像素识别、音频识别或键鼠模拟作为协议主通道。
- **接入方式**：
  - 开发期原生集成：提供薄接入层，使人类前端、AI Agent 与非视觉外壳共享同一语义数据线（本协议不承担权威联机同步与大厅状态）。
  - 开源联机游戏：可在协议层桥接。
  - 闭源单机游戏：可通过运行时 Mod 注入适配；带内核反作弊的商业网游不在本规范范围内。

### 1.2 三端合一

三端合一指底层语义数据线合一，而非表现层画面合一：

- **AI Agent**：消费 WebSocket 推送的 `semantic_frame`，依据 `available_actions` 的 Schema 提交动作。
- **人类前端**：通用调试台依据 `label` / `desc` 自动渲染表单用于调试与原型；正式前端由开发者按产品需要绘制。
- **非视觉 / 读屏外壳**：依据纯 JSON 控制面与 `urgency` 分级播报运行。

### 1.3 职责切分

- **协议与参考客户端**：定义消息信封、隔离槽位、动作表单结构、回执错误码与一致性测试；客户端 **SHOULD** 用单槽位覆盖当前 `self` / `world` 快照，仅按 `urgency` 追加增量 `events`。
- **游戏实现**：将引擎状态提纯为语义事件、提供 `rules_summary`、划分隐私边界并维护合法动作集合。

---

## 2. 两层字段模型

| 层级 | 定义 | 归属与约束 |
| :--- | :--- | :--- |
| **协议层（信封）** | 消息类型、版本、鉴权凭证、帧号、幂等 ID、隐私槽位、动作表单结构、回执错误码、来源与紧急度标签 | 由本规范固定，跨实现语义 **MUST** 一致 |
| **游戏层（信纸）** | `self.private`、`self.public`、`world`、`events[].data` 与 `available_actions[].params` 内的业务字段 | 由具体游戏规则定义，并置于对应隔离槽位 |

### 2.1 核心消息（5 条）

| 消息 | 方向 | 用途 |
| :--- | :--- | :--- |
| `join` / `joined` | 客户端 ↔ 服务端 | 入座握手、版本协商、令牌签发与断线重连 |
| `semantic_frame` | 服务端 → 客户端 | 主动推送当前座位视角的状态快照、增量事件与合法动作表 |
| `semantic_action` | 客户端 → 服务端 | 携带 `frame_id` 与幂等 `action_id` 提交动作 |
| `action_ack` | 服务端 → 客户端 | 返回动作受理结果或最小错误码（可选附结算帧与反馈） |
| `error` | 服务端 → 客户端 | 连接或握手级错误（与局内 `action_ack` 错误码区分） |

### 2.2 可选扩展消息（3 条）

| 消息 | 方向 | 用途 |
| :--- | :--- | :--- |
| `spectate` / `spectating` | 旁观者 ↔ 服务端 | 只读观战握手与视角分级（`public` / `omniscient`） |
| `get_state` | 客户端 → 服务端 | 按需拉取最新帧（支持可选 `full_grid: true`） |
| `get_asset` / `asset_data` | 客户端 ↔ 服务端 | 按需拉取帧内声明的可见多模态素材 |

> **关于 `thought`**：核心协议不定义顶层 `thought` 字段。`semantic_frame` **MUST NOT** 包含顶层 `thought`。若游戏自身存在公开推理或读心术规则，相关字段 **SHOULD** 置于游戏层 `params`，并在 `desc` 中注明可见范围。

---

## 3. 通信模型与版本协商

- **传输**：UTF-8 JSON 文本帧 over WebSocket，由服务端主动推送 `semantic_frame`。
- **版本格式**：`"major.minor"` 字符串（本规范为 `"0.4"`，与 `"0.2"` / `"0.3"` 同属 `0.x` 兼容族）。
- **兼容性规则**：
  - 同主版本内新增字段 **MUST** 可选且可被对端安全忽略；协议不定义 `must-understand` 标记。
  - 破坏性语义或安全边界变更 **MUST** 升级主版本号。
  - 主版本号不匹配时，服务端 **MUST** 在握手阶段返回 `error`（`error: "version_mismatch"`）并拒绝入座。

---

## 4. 消息格式与字段约束

### 4.1 `join` / `joined`

携带既有 `seat_token` 表示重连；省略表示申请新座位：

```json
{
  "type": "join",
  "protocol": "0.4",
  "name": "Agent-Alpha",
  "seat_token": "tok_optional_for_reconnect"
}
```

- **新入座**：分配座位并返回 `joined`；对局开始后推送初始 `semantic_frame`。
- **断线重连**：校验 `seat_token` 后接管原座位、**MUST** 断开旧连接，返回 `joined` 并推送最新全量 `semantic_frame`（**MUST NOT** 递增 `frame_id`）。
- **字段约束**：`join` **MUST NOT** 包含未知字段（`additionalProperties: false`）；`rules_summary` **SHOULD** 仅在 `joined` 中下发一次，**MUST NOT** 在 `semantic_frame` 中重复出现。
- **帧号与幂等作用域**：`frame_id` 为**按座位**单调递增的非负整数（初始游戏帧从 `1` 起算，重连快照保持不变）；`action_id` 的幂等去重作用域 **MUST** 至少覆盖当前对局/会话周期（允许服务端维护有界缓存）。

```json
{
  "type": "joined",
  "protocol": "0.4",
  "seat_id": "player_1",
  "seat_token": "tok_a1b2c3...",
  "rules_summary": "双人吹牛骰子：每人5颗暗骰，1点为普通点数，轮流报出更高叫点或开盅质疑。",
  "capabilities": {
    "error_recovery": "legal_list"
  }
}
```

### 4.2 `spectate` / `spectating`（MAY）

旁观者不占玩家座位，**MUST NOT** 获得非空 `available_actions`：

```json
{
  "type": "spectate",
  "protocol": "0.4",
  "spectator_token": "spec_optional_token",
  "spectator_view": "public"
}
```

- `spectator_view` 取值限定为 `"public"` 或 `"omniscient"`；未授权或不支持 `"omniscient"` 时，服务端 **MUST** 拒绝该请求或降级为 `"public"`，并在 `spectating.spectator_view` 中如实声明实际授予视角。

```json
{
  "type": "spectating",
  "protocol": "0.4",
  "spectator_view": "public"
}
```

### 4.3 `error`

握手失败、主版本不匹配、房间已满、未鉴权占座请求或非法 JSON 信封返回 `error`：

```json
{
  "type": "error",
  "error": "version_mismatch",
  "detail": "Server supports protocol 0.x, got 1.0"
}
```

### 4.4 `semantic_frame`

```json
{
  "type": "semantic_frame",
  "protocol": "0.4",
  "frame_id": 12,
  "turn_timeout_sec": 30,
  "self": {
    "id": "player_1",
    "private": { "hand": [0, 2, 5] },
    "public": { "card_count": 3 }
  },
  "world": {
    "status": "playing",
    "turn": 4,
    "active_seat": "player_1",
    "opponents": [
      { "id": "player_2", "name": "Agent-Beta", "card_count": 3 }
    ]
  },
  "events": [
    {
      "urgency": "normal",
      "trust": "player_speech",
      "from": "player_2",
      "text": "这轮你最好小心点！"
    },
    {
      "urgency": "interrupt",
      "trust": "system",
      "text": "轮到你行动。",
      "data": { "phase": "play" }
    }
  ],
  "available_actions": [
    {
      "action": "play_cards",
      "label": "打出卡牌",
      "desc": "选择 1 到 2 张手牌下标打出，可附带一句公开喊话",
      "params": {
        "card_indices": {
          "type": "int[]",
          "min_items": 1,
          "max_items": 2,
          "item_min": 0,
          "item_max": 2
        },
        "speech": { "type": "string", "optional": true }
      }
    },
    {
      "action": "pass",
      "label": "跳过",
      "desc": "放弃本回合出牌",
      "params": {}
    }
  ]
}
```

- **必填与可选信封字段**：`type`、`protocol`、`frame_id`、`self`（含 `id`、`private`、`public`）、`world`（至少含 `status`）、`events`、`available_actions` 为必填；`turn_timeout_sec`、`summary_text`、`spectator`、`spectator_view` 为可选。`world.status` 常见取值为 `"waiting" | "playing" | "finished"`。
- `semantic_frame` **MUST NOT** 在任意嵌套层级包含 `seed` 或 `thought` 键，也 **MUST NOT** 包含顶层 `rules_summary`。
- 当 `events[].trust` 为 `"player_speech"` 时，**MUST** 包含 `from`。
- 客户端 **SHOULD** 记录已处理的最大 `frame_id`，收到重复帧时 **SHOULD NOT** 重复追加 `events`。
- 规范不要求服务端在重连时补发断线期间遗漏的历史 `events`。

### 4.5 `semantic_action`

```json
{
  "type": "semantic_action",
  "seat_token": "tok_a1b2c3...",
  "action_id": "act_9f8a2c",
  "frame_id": 12,
  "action": "play_cards",
  "params": {
    "card_indices": [0, 2],
    "speech": "接招！"
  }
}
```

- 参数对象键名 **MUST** 为 `params`（`parameters` 不是规范字段）。
- `semantic_action` **MUST NOT** 包含未定义的信封字段（`additionalProperties: false`）。

### 4.6 `action_ack` 与最小错误码集

每条 `semantic_action` **MUST** 对应返回一条 `action_ack`；产生新帧时，服务端 **SHOULD** 先发送 `action_ack`，再推送对应的 `semantic_frame`。

```json
{
  "type": "action_ack",
  "action_id": "act_9f8a2c",
  "ok": true,
  "settled_frame_id": 13,
  "feedback": {
    "outcome": "applied",
    "reason": "cards_played",
    "summary": "Played 2 card(s)."
  }
}
```

```json
{
  "type": "action_ack",
  "action_id": "act_9f8a2c",
  "ok": false,
  "error": "stale_frame",
  "detail": "Expected frame_id 14, got 12"
}
```

- 当 `ok` 为 `false` 时，`action_ack` **MUST** 包含 `error`。
- **幂等性**：同一 `action_id` 重复到达时，服务端 **MUST** 仅执行一次，返回原始回执并附加 `"duplicate": true`，且 **MUST NOT** 重复推帧。
- **最小错误码集（5 个）**：
  1. `stale_frame`：`frame_id` 已过期或超前。
  2. `illegal_action`：动作名不在当前 `available_actions` 集合内。
  3. `invalid_params`：参数缺失、类型错误、越界，或 `frame_id` 缺失/非整数。
  4. `not_your_turn`：非该座位行动回合（`available_actions` 为空）。
  5. `seat_invalid`：`seat_token` 无效或无权操作目标座位。
- **向后兼容说明**（见 `CHANGELOG.md`）：
  - `action_ack.transitioning` 为旧版兼容字段；新实现 **SHOULD** 使用 `feedback.outcome: "triggered_cutscene"`（配合 `world.stale: true` 与 `world.transition_reason`）。
  - `feedback.outcome` 的通用取值为 `"applied" | "blocked" | "no_effect" | "triggered_cutscene"`；`"turned"` 仅作兼容保留，新实现 **SHOULD** 改用 `"applied"` + `reason: "facing_changed"`。

---

## 5. 四条核心约束（MUST）

1. **座位视图硬隔离**：服务端 **MUST** 按座位裁剪 `self.private`、`self.public` 与 `world`。对手私有状态 **MUST NOT** 出现在其他座位或 `spectator_view: "public"` 的消息中。
2. **动态合法动作表与参数封顶**：`available_actions` **MUST** 仅包含当前合法动作与实时参数边界；非行动回合、旁观或对局结束后 **MUST** 为 `[]`。`params` 类型封顶为：
   - 基础类型：`int`、`float`、`string`、`bool`、`enum`（支持 `min` / `max` / `values` / `optional`）；
   - 一维数组：`int[]`、`string[]`（支持 `min_items` / `max_items` / `item_min` / `item_max` / `unique_items`）；
   - 最多一层扁平对象：`object`（使用 `fields` 或 `properties` 声明子字段，子字段同样限于基础类型或一维数组）。
   跨字段约束置于 `desc`，由服务端校验并返回 `invalid_params`。

   ```json
   {
     "mode": { "type": "enum", "values": ["safe", "risky"] },
     "ratio": { "type": "float", "min": 0.0, "max": 1.0 },
     "confirm": { "type": "bool", "optional": true },
     "target": {
       "type": "object",
       "fields": {
         "x": { "type": "int", "min": 0 },
         "y": { "type": "int", "min": 0 }
       }
     }
   }
   ```
3. **语义来源标记（`trust`）**：系统事实与结算信息 **MUST** 标记 `"trust": "system"`；玩家自由发言 **MUST** 标记 `"trust": "player_speech"` 并携带 `"from": "<seat_id>"`。
4. **紧急度分级（`urgency`）**：取值限定为 `"interrupt" | "normal" | "background"`，分别表示需要立即关注/响应的状态变更、常规事件与可忽略的背景信息。

> **客户端参考行为（非规范性）**：参考 AI 客户端通常在 `available_actions` 非空或出现 `interrupt` 时触发推理；非视觉参考外壳通常在收到 `interrupt` 时中断尚未播完的上一帧语音。

---

## 6. 可选扩展（MAY）

> 简单回合制游戏无需实现以下扩展，也不应引入无关字段开销。

### 6.1 实时步进与过渡保护

- **步进门控（Step-Gated Mode）**：AI 思考期间暂停仿真，收到动作（含可选 `wait`）后推进 `step_duration_ms` 再冻结推帧。帧内设置 `world.step_gated: true` 时，**MUST** 同时提供 `world.is_realtime: true` 与 `world.step_duration_ms`（正整数），并 **SHOULD** 提供随暂停冻结的 `world.game_time_ms`。
- **过渡期保护**：不可操作的过场期 **SHOULD** 标明 `world.stale: true`（及可选 `world.mode: "transition"`、`world.transition_reason`）。
- **按需拉帧**：服务端 **MAY** 支持 `{"type": "get_state", "seat_token": "..."}` 返回最新帧。

### 6.2 动作结算屏障与错误恢复

- **Action Settle Barrier**：实时引擎注入动作后 **SHOULD** 抑制中间帧，待动画/冷却稳定后再广播最新帧，并在 `action_ack` 携带 `settled_frame_id` 与 `feedback`。
- **错误恢复声明（`joined.capabilities.error_recovery`）**：取值 `"legal_list" | "stop" | "silent"`。`"legal_list"` 模式下，`illegal_action` / `invalid_params` 失败回执附带当前座位的 `available_actions`（**MUST NOT** 泄露其他座位动作）；详见 [docs/RFC-v0.4-error-recovery.md](docs/RFC-v0.4-error-recovery.md)。

### 6.3 增量网格（大网格压缩）

- 瓦片/字符网格游戏可使用 `world.grid_rows`（`string[]`，自左上角 `(0, 0)` 按行主序排列，每个字符代表一格，`x` 为列号、`y` 为行号）表达局部或全局地图。
- 在地图、视口与尺寸不变且变化格数较小（建议 `<= 64` 且 `<= 15%`）时，服务端 **MAY** 下发 `world.grid_diff`（元素为 `{ "x": int, "y": int, "c": string }`）与 `world.grid_diff_base_frame` 替代全量 `grid_rows`。
- 支持此扩展的服务端 **SHOULD** 支持 `get_state` 携带 `full_grid: true` 强制返回全量快照。

### 6.4 受控多模态附件（实验）

- `semantic_frame` **MUST NOT** 内联 Base64 素材，仅可在 `world.assets` 声明当前可见的轻量 `asset_ref`（必填 `asset_id`、`kind`、`mime`、`alt`）。
- 客户端 **MAY** 发送 `get_asset` 按需拉取，服务端返回 `asset_data`（Base64 + 可选 `sha256`）或错误（`asset_not_found` / `asset_not_visible` / `asset_too_large`）。

```json
{
  "type": "get_asset",
  "seat_token": "tok_a1b2c3...",
  "asset_id": "map_crop_01",
  "max_bytes": 65536
}
```

```json
{
  "type": "asset_data",
  "asset_id": "map_crop_01",
  "mime": "image/png",
  "encoding": "base64",
  "data": "iVBORw0KGgo=",
  "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
}
```

> **游戏层推荐命名（不进核心信封）**：动画阶段（`anim_phase` / `anim_progress`）、区域危险物三态倒计时（`area_hazard`）、场景滚动（`world.environment_motion`）、关卡相对时钟（`world.level_time_ms`）与静态元数据去重经验，统一记录在 [docs/adapter-best-practices.md](docs/adapter-best-practices.md)。

---

## 7. 安全默认值与防信息泄露

- **`seat_token`**：bearer 凭证，仅绑定单一座位，**MUST NOT** 写入日志或 URL 查询参数。活跃连接占座期间，服务端 **MUST** 拒绝未鉴权占座请求（主错误码推荐 `seat_taken`；`seat_occupied` 与 `room_full` 为兼容别名）。
- **回环监听与 Origin 校验**：本地服务端默认 **MUST** 仅监听回环地址（`127.0.0.1` / `::1`）。携带非本机 `Origin` 的浏览器跨站 WebSocket 握手 **MUST** 拒绝（`403 Forbidden`）；无 `Origin` 的非浏览器客户端放行。
- **帧号强校验**：`semantic_action.frame_id` **MUST** 与当前最新帧严格匹配（缺失或非整数回 `invalid_params`，过期或超前回 `stale_frame`）。
- **观战与 `seed` 默认关闭**：`omniscient` 观战与明文持久化私密状态 **MUST** 默认关闭，仅在显式开启并鉴权后授予。`seed` **MUST NOT** 出现在对局进行中的任何 `semantic_frame` 中；对局中 **MUST NOT** 开放读取全量回放。
- **视觉等价与伪装实体防信息泄露**：玩家与 `public` 观战帧 **MUST NOT** 透传引擎内部对象名/类名、未揭示分支结果码，或 `omniscient_*` / `debug_*` / `_internal_*` / `god_view` 字段。宝箱怪、假墙等伪装实体在触发前 **MUST** 按外观类别上报；未激活/不可见物件 **MUST NOT** 占位。

---

## 8. Non-Goals

1. **运维与部署参数**：TLS/WSS 证书、观战延迟时长、令牌过期/轮换周期、心跳间隔、帧大小上限与背压策略、断线历史 `events` 补发策略。
2. **平台风控与模型安全根治**：防串通、防多开、防外部求解器与提示词注入根治（`trust` 仅提供协议层边界）。
3. **表现层扩展**：推理旁白 `thought`、提示音标签 `cue`、UI 布局提示。
4. **全栈平台能力**：账号体系、匹配大厅、数据库存储与权威联机同步。
5. **强绑 MCP 主干道**：`GJ-to-MCP` 仅为独立生态兼容转接器；原生 WebSocket 主动推帧为协议本体。

---

## 9. 一致性验证

- **静态 Schema 样本**：`python conformance/test_schema_fixtures.py`（校验 `conformance/fixtures/valid/` 与 `invalid/`）。
- **动态黑盒体检**：`gj check --uri ws://127.0.0.1:8765 --players <N>`（覆盖版本协商、隐私隔离、最小错误码、幂等防重、重连顶号与安全默认值）。
