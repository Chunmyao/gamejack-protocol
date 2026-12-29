# GameJack (GJ) v0.4 协议规范

> **定位**：面向回合制、步进演出与不完全信息博弈的**非视觉、语义原生（Semantic-Native）通用外设协议**。  
> **核心铁律**：**协议只管跨实现必须一致的语义与隔离边界，策略与部署不进规范。**  
> **规范性用语**：本文采用 **MUST**（必须）/ **SHOULD**（推荐）/ **MAY**（可选）三档约束。

---

## 1. 设计原则与职责边界

### 1.1 逻辑层直出

- 协议 **MUST** 从游戏逻辑层直接导出结构化状态与合法动作，避免截屏 OCR、音频识别或键鼠模拟。
- **接入路径**：
  - 开发期原生集成为主线，提供薄接入层让人类前端、AI 与非视觉外壳共享同一语义数据线（GJ **不**承担权威联机同步与大厅状态）。
  - 开源联机游戏优先在协议层桥接。
  - 闭源单机可采用运行时 Mod 注入；带内核反作弊的商业网游不在射程内。

### 1.2 三端合一

**“三端合一”指的是底层语义数据线合一，而不是画面合一。**

- **AI Agent**：消费 WebSocket 主动推送的 `semantic_frame`，零游戏特判即可按 `available_actions` 的 Schema 合法决策。
- **人类前端**：通用调试台（Protocol Inspector）依据 `label` / `desc` 自动渲染表单用于调试与原型；正式商业 UI 由开发者自由绘制，直接消费同一套语义帧。
- **非视觉 / 读屏外壳**：基于纯 JSON 控制面与 `urgency` 分级播报，支撑无像素依赖的策略、探索与回合制玩法。

### 1.3 职责切分

- **协议与参考客户端负责**：通信信封、隐私隔离槽位、动态动作表单、回执规范、最小错误码集与黑盒一致性测试；客户端 **SHOULD** 用单槽位覆盖当前 `self` / `world` 快照，仅按 `urgency` 追加增量 `events`。
- **游戏开发者负责**：将高频引擎状态提纯为语义事件、撰写 `rules_summary`、划定隐私分层与合法动作边界。

---

## 2. 两层字段模型：信封 vs. 信纸

| 层级 | 隐喻 | 归属与职责 |
| :--- | :--- | :--- |
| **协议层** | **信封** | 由 GJ 规范固定，跨实现含义 **MUST** 一致：消息类型、版本、鉴权凭证、帧号、幂等 ID、隐私槽位、动作表单结构、回执错误码、来源与紧急度标签。 |
| **游戏层** | **信纸** | 100% 由游戏规则决定：`self.private`、`self.public`、`world`、`events[].data` 与 `available_actions[].params` 内的业务字段，放入对应隔离槽位即可。 |

### 2.1 核心消息（5 条）

| 消息 | 方向 | 作用 |
| :--- | :--- | :--- |
| `join` / `joined` | 客户端 ↔ 服务端 | 入座握手、版本协商、令牌签发与断线重连 |
| `semantic_frame` | 服务端 → 客户端 | 主动推送当前座位视角的状态快照、增量事件与合法动作表 |
| `semantic_action` | 客户端 → 服务端 | 携带 `frame_id` 与幂等 `action_id` 提交合法动作 |
| `action_ack` | 服务端 → 客户端 | 确认受理或返回最小错误码（可选附结算帧与反馈） |
| `error` | 服务端 → 客户端 | 握手或协议级失败（与局内 `action_ack` 错误码严格区分） |

### 2.2 可选扩展消息（3 条）

| 消息 | 方向 | 作用 |
| :--- | :--- | :--- |
| `spectate` / `spectating` | 旁观者 ↔ 服务端 | 只读观战握手与视角分级（`public` / `omniscient`） |
| `get_state` | 客户端 → 服务端 | 按需拉取最新帧（支持可选 `full_grid: true`） |
| `get_asset` / `asset_data` | 客户端 ↔ 服务端 | 按需拉取帧内声明的可见多模态素材 |

> **`thought`（旁白 / 内心独白）边界**：核心协议不定义顶层 `thought` 字段。演播室旁白属表现层扩展；若某游戏需要公开推理或读心术机制，开发者 **SHOULD** 将其放入游戏层 `params` 并在 `desc` 中声明可见范围。

---

## 3. 通信模型与版本协商

- **传输**：UTF-8 JSON 文本帧 over WebSocket，服务端主动推送 `semantic_frame`。
- **版本号**：`"major.minor"` 字符串（本规范为 `"0.4"`，与 `"0.2"` / `"0.3"` 同属 `0.x` 兼容族）。
- **兼容性保证**：
  - 同主版本下，新增字段 **MUST** 可选且可安全忽略；不引入 `must-understand` 协商标记。
  - 破坏性语义或安全边界变更 **MUST** 升级主版本号。
  - 主版本号不匹配时，服务端 **MUST** 在握手阶段返回 `error`（`version_mismatch`）并拒绝入座。

---

## 4. 消息格式与握手闭环

### 4.1 入座与断线重连（`join` / `joined`）

客户端连接后发送 `join`。携带既有 `seat_token` 表示重连；不带则申请新座位：

```json
{
  "type": "join",
  "protocol": "0.4",
  "name": "Agent-Alpha",
  "seat_token": "tok_optional_for_reconnect"
}
```

- **新入座**：分配座位并返回 `joined`；对局开始后推送初始 `semantic_frame`。
- **断线重连**：校验 `seat_token` 有效后接管原座位、**MUST** 断开旧连接，返回 `joined` 并立即推送最新全量 `semantic_frame`（**MUST NOT** 递增 `frame_id`）。
- `rules_summary` **SHOULD** 在 `joined` 中一次性下发，避免在每帧重复消耗 Token。

```json
{
  "type": "joined",
  "protocol": "0.4",
  "seat_id": "player_1",
  "seat_token": "tok_a1b2c3...",
  "rules_summary": "双人吹牛骰子：每人5颗暗骰，1点为普通点数，轮流报出更高叫点或开盅质疑。"
}
```

### 4.2 观战握手（`spectate` / `spectating`，MAY）

旁观者不占玩家座位，**MUST** 永不获得非空 `available_actions`：

```json
{
  "type": "spectate",
  "protocol": "0.4",
  "spectator_token": "spec_optional_token",
  "spectator_view": "public"
}
```

- `spectator_view` 取值：`"public"`（仅公开桌面，不含任何暗牌）或 `"omniscient"`（全视角，须显式开启并鉴权）。
- 服务端 **MAY** 拒绝不支持或未授权的 `spectator_view`，或将其降级为 `"public"`，并在 `spectating.spectator_view` 如实声明实际授予的视角。

```json
{
  "type": "spectating",
  "protocol": "0.4",
  "spectator_view": "public"
}
```

### 4.3 连接级错误（`error`）

握手失败、主版本不匹配、房间已满、无凭证顶号或非法 JSON 信封返回 `error`：

```json
{
  "type": "error",
  "error": "version_mismatch",
  "detail": "Server supports protocol 0.x, got 1.0"
}
```

### 4.4 语义帧（`semantic_frame`）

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

- 客户端 **SHOULD** 记录已处理的最大 `frame_id`，在重连或收到重复帧时不重复追加 `events`。
- 规范保证重连后获得最新全量状态快照，但不强制服务端补发断线期间的历史 `events`。

### 4.5 语义动作（`semantic_action`）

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

### 4.6 动作回执（`action_ack`）与最小错误码集

每条 `semantic_action` **MUST** 返回一条 `action_ack`；产生新帧时，服务端 **SHOULD** 先发送 `action_ack`，再推送对应的 `semantic_frame`。

**成功回执**：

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

**失败回执**：

```json
{
  "type": "action_ack",
  "action_id": "act_9f8a2c",
  "ok": false,
  "error": "stale_frame",
  "detail": "Expected frame_id 14, got 12"
}
```

- **幂等性**：同一 `action_id` 重复到达时，服务端 **MUST** 仅执行一次，直接返回原始回执并附加 `"duplicate": true`，且不重复推帧。
- **最小错误码集（5 个）**：
  1. `stale_frame`：提交的 `frame_id` 已过期或超前。
  2. `illegal_action`：动作名不在当前 `available_actions` 内。
  3. `invalid_params`：参数缺失、类型错误、越界，或 `frame_id` 缺失/非整数。
  4. `not_your_turn`：当前非该座位行动回合（`available_actions` 为空）。
  5. `seat_invalid`：`seat_token` 无效或无权操作目标座位。
- **向后兼容说明**（详见 `CHANGELOG.md`）：
  - `action_ack.transitioning` 为旧版兼容字段；新实现 **SHOULD** 使用 `feedback.outcome: "triggered_cutscene"`（配合帧内 `world.stale: true` 与 `world.transition_reason`）。
  - `feedback.outcome` 的通用取值为 `"applied" | "blocked" | "no_effect" | "triggered_cutscene"`；`"turned"` 仅作兼容保留，新实现 **SHOULD** 改用 `"applied"` + `reason: "facing_changed"`。

---

## 5. 四条核心约束（所有实现 MUST 遵守）

1. **座位视图硬隔离**：服务端 **MUST** 按座位裁剪 `self.private`、`self.public` 与 `world`。对手暗牌绝不进入其他座位的原始 JSON，也绝不进入 `spectator_view: "public"` 的帧。
2. **动态合法动作表与参数封顶**：`available_actions` **MUST** 仅包含当下合法的动作与实时收缩后的参数边界；非当前回合、旁观或对局结束后恒为 `[]`。`params` 类型封顶为：
   - 基础类型：`int`、`float`、`string`、`bool`、`enum`（支持 `min` / `max` / `values` / `optional`）；
   - 一维数组：`int[]`、`string[]`（支持 `min_items` / `max_items` / `item_min` / `item_max` / `unique_items`）；
   - 最多一层扁平对象：`object`（字段同样限于基础类型或一维数组）。
   跨字段复杂约束写入 `desc`，由服务端拦截并返回 `invalid_params`。
3. **语义来源标记（`trust`）**：系统裁判事实与结算信息 **MUST** 标记 `"trust": "system"`；玩家自由发言 **MUST** 标记 `"trust": "player_speech"` 并携带 `"from": "<seat_id>"`。
4. **紧急度分级（`urgency`）**：取值严格限定为 `"interrupt" | "normal" | "background"`。通用 AI 客户端在 `available_actions` 非空或出现需响应的 `interrupt` 时唤醒；非视觉外壳在新帧含 `interrupt` 时打断未播完旧语音。

---

## 6. 可选扩展（MAY 按场景启用）

> 简单回合制游戏无需实现以下任何扩展，也不得因此增加额外必填字段开销。

### 6.1 实时步进与过渡保护

- **步进门控（Step-Gated Mode）**：AI 思考期间暂停仿真时间，收到动作（含可选 `wait`）后推进 `step_duration_ms` 再冻结推帧。帧内声明 `world.is_realtime: true`、`world.step_gated: true`、`world.step_duration_ms` 及随暂停冻结的 `world.game_time_ms`（墙钟可用 `world.frame_time_ms`）。
- **过渡期保护**：不可操作的过场/淡出期 **SHOULD** 标明 `world.stale: true`（及可选 `world.mode: "transition"`、`world.transition_reason`），避免暗中结算非预期伤害。
- **按需拉帧**：服务端 **MAY** 支持 `{"type": "get_state", "seat_token": "..."}` 返回最新帧。

### 6.2 动作结算屏障与错误恢复

- **Action Settle Barrier**：实时引擎 Mod 注入动作后 **SHOULD** 抑制中间帧，待动画/冷却稳定后再广播最新帧，并在 `action_ack` 携带 `settled_frame_id` 与 `feedback`。
- **错误恢复声明（`joined.capabilities.error_recovery`）**：可选取值 `"legal_list" | "stop" | "silent"`。`"legal_list"` 模式下，`illegal_action` / `invalid_params` 失败回执附带当前座位的 `available_actions`（严禁泄露其他座位动作）；详见 [docs/RFC-v0.4-error-recovery.md](docs/RFC-v0.4-error-recovery.md)。

### 6.3 增量网格（大网格压缩）

- 瓦片/字符网格游戏在地图、视口与尺寸不变且变化格数较小（建议 `<= 64` 且 `<= 15%`）时，**MAY** 下发 `world.grid_diff`（元素为 `{ "x": int, "y": int, "c": string }`）与 `world.grid_diff_base_frame` 替代全量 `grid_rows`。
- 支持此扩展的服务端 **SHOULD** 支持 `get_state` 携带 `full_grid: true` 强制拉取全量快照。

### 6.4 受控多模态附件（实验）

- `semantic_frame` **MUST NOT** 内联 Base64 素材，仅可在 `world.assets` 声明当前对玩家可见的轻量 `asset_ref`（必填 `asset_id`、`kind`、`mime`、`alt`）。
- 客户端 **MAY** 发送 `get_asset` 按需拉取，服务端返回 `asset_data`（Base64 + 可选 `sha256`）或错误（`asset_not_found` / `asset_not_visible` / `asset_too_large`）。

> **游戏层推荐命名（不进核心信封）**：动画阶段提示（`anim_phase` / `anim_progress`）、区域危险物三态倒计时（`area_hazard`）、场景整体运动（`world.environment_motion`）、关卡相对时钟（`world.level_time_ms`）以及静态元数据去重经验，统一沉淀在 [docs/adapter-best-practices.md](docs/adapter-best-practices.md)。

---

## 7. 安全默认值与防泄密约束

- **`seat_token`**：bearer 凭证，仅绑定单一座位，**MUST NOT** 写入日志或 URL 查询参数。活跃连接占座期间，服务端 **MUST** 拒绝未携带有效 `seat_token` 的 `join`（返回 `seat_taken` / `seat_occupied` / `room_full`）。
- **回环监听与 Origin 校验**：本地服务端默认 **MUST** 仅监听回环地址（`127.0.0.1` / `::1`）。携带非本机 `Origin` 的浏览器跨站 WebSocket 握手 **MUST** 拒绝（`403 Forbidden`）；无 `Origin` 的非浏览器客户端放行。
- **帧号强校验**：`semantic_action.frame_id` **MUST** 与当前最新帧严格匹配（缺失或非整数回 `invalid_params`，过期或超前回 `stale_frame`）。
- **观战与 `seed` 默认关闭**：`omniscient` 观战与暗牌落盘 **MUST** 默认关闭，仅在显式开启并鉴权后授予。`seed` **MUST NOT** 出现在对局进行中的任何 `semantic_frame`，仅允许随赛后完整回放文件导出；对局中 **MUST NOT** 开放读取全量回放。
- **视觉等价与伪装实体防剧透（Information Parity / Mimic-Safe）**：玩家与 `public` 观战帧只暴露人类可见表象，**MUST NOT** 透传引擎内部对象名/类名、未揭示分支结果码，或任何 `omniscient_*` / `debug_*` / `_internal_*` / `god_view` 字段。宝箱怪、假墙等伪装实体在触发前 **MUST** 按外观类别统一上报；未激活/不可见物件不得占位。

---

## 8. Non-Goals（明确不进规范）

1. **运维与部署参数**：TLS/WSS 证书、观战延迟时长、令牌过期/轮换周期、心跳间隔、帧大小上限与背压策略、断线历史 `events` 是否补发。
2. **平台风控与模型安全根治**：防串通、防多开、防外部求解器、提示词注入根治（`trust` 仅提供协议层边界）。
3. **表现层扩展**：演播室旁白 `thought`、提示音标签 `cue`、UI 布局提示。
4. **全栈平台能力**：账号体系、匹配大厅、数据库存储、权威联机同步。
5. **强绑 MCP 主干道**：`GJ-to-MCP` 仅为独立生态兼容转接器；原生 WebSocket 主动推帧始终是本体。
