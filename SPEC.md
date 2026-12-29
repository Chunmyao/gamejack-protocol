# GameJack (GJ) v0.4 Protocol Specification

> **定位**：面向回合制游戏、脚本演出与实时动态交互环境的**非视觉、语义原生（Semantic-Native）通用外设协议**（v0.4 为 v0.2 / v0.3 的严格向后兼容超集）。  
> **核心铁律**：**协议只管跨实现必须一致的语义，策略与部署不进规范。**

---

## 1. 核心设计原则与职责边界

### 1.1 技术红线：只认“逻辑层直出”

- 坚决不做截屏 OCR、音频识别或模拟键鼠等视觉层绕路，确保状态精确性与动作合法性。
- **接入路径**：
  - 以**开发期原生集成**为主线，提供极薄接入层，避免为人类前端、AI 和非视觉外壳重复定义通信协议；**GJ 语义帧不提供权威服务器与联机同步逻辑**。
  - 对开源联机游戏支持协议层桥接。
  - 对闭源单机保留运行时 Mod 注入的技术可行性；带内核反作弊的商业网游明确划出射程。

### 1.2 协议层 vs. 表现层（“三端合一”的真实含义）

**“三端合一”指的是底层语义数据线与服务端接口合一，而不是屏幕画面合一。**

- **AI Agent**：直接消费纯 WebSocket 主动推送的 `semantic_frame`，零游戏特判即可基于 `available_actions` 的 Schema 合法决策。
- **人类玩家**：
  - **通用调试端（Protocol Inspector）**：利用 `available_actions` 中的 `label` / `desc` 自动渲染表单，定位为**开发调试与零成本原型端**，不替代正式商业 UI。
  - **正式游戏前端**：由前端开发者按具体游戏自由绘制（React / Canvas / 游戏引擎），直接消费同一套 GJ 语义帧（依赖 `self` / `world` 与事件 `data` 驱动组件与动画）。
- **非视觉 / 读屏参考外壳**：基于纯 JSON 控制面与 `urgency` 语音打断分级，验证游戏在不依赖像素画面下的完整可玩性（最适用于单人策略、地牢探索及无严苛短倒计时的异步/回合制游戏；在获得真实视障用户深度实测前，定位为非视觉参考外壳）。

### 1.3 协议方 vs. 游戏开发者的职责切分

- **GJ 协议与参考客户端负责**：
  - 定义标准通信信封、隐私隔离槽位、动态动作表单、回执规范、最小错误码集与一致性测试套。
  - 在客户端侧落实消费铁律：
    - `self` / `world` 为**静默状态快照**（人类端按需查阅；AI 端采用“单槽位覆盖当前状态 + 仅追加增量 `events`”以防止上下文膨胀）。
    - `events` 为**增量事件流**（按 `urgency` 触发播报或唤醒）。
- **游戏开发者负责**：
  - 将高频物理状态或动画提纯为有意义的语义事件，撰写 `rules_summary`。
  - 决定自家游戏的隐私分层、合法动作边界以及业务载荷字段（**客户端零 `if` 特判 ≠ 零逐款工作量，语义提纯与字段命名仍是逐款成本**）。

---

## 2. 两层字段模型（信封 vs. 信纸）

为避免语义混杂与边界膨胀，GJ v0.x 严格只分两层：

| 层级 | 比喻 | 包含内容 | 归属与规则 |
| :--- | :--- | :--- | :--- |
| **协议层** | **信封** | `type`、`protocol`、`seat_token`、`spectator_token`、`spectator_view`、`seat_id`、`rules_summary`、`frame_id`、`action_id`、`self.private`、`self.public`、`world`（含可选 `assets`、`grid_diff`、`grid_diff_base_frame`）、`events`（含 `urgency`、`trust`、`from`）、`available_actions`（含 `action`、`label`、`desc`、`params` 表单定义）、`action_ack`（`ok`、`error`、`detail`、`duplicate`、`transitioning`、`settled_frame_id`、`feedback`）、`get_state`（含可选 `full_grid`）、`get_asset` / `asset_data`、`turn_timeout_sec`、`seed`（仅限赛后回放） | 由 **GJ 协议定死**（含必填与可选协议字段），跨实现必须含义一致。 |
| **游戏层** | **信纸** | `params` 里的具体参数；`self.private`、`self.public`、`world` 与 `events[].data` 里的具体业务字段 | **100% 由具体游戏规则决定**。命名、校验规则与推送对象由游戏自行决定，并放入对应的协议隔离槽位中。 |

> **关于 `thought`（旁白 / 内心独白）的明确边界**：  
> `thought` **不属于 GJ v0.2 核心协议**。核心协议不定义顶层 `thought` 字段，也不为其维护额外的隐私路由特例。  
> 若某款游戏需要“演播室旁白”“公开推理”或“读心术”玩法，应由游戏开发者自行将其放入游戏层 `params`（并在 `desc` 中明确说明该字段对谁可见），或放在独立的演示/直播扩展中。

---

## 3. 通信模型、版本协商与降级保证

- **传输模型**：纯 WebSocket（UTF-8 JSON 文本帧），服务端主动推送 `semantic_frame`，客户端回传 `semantic_action` 并接收 `action_ack` 回执，摆脱拉模式轮询。
- **版本格式**：`protocol` 采用 `"<major>.<minor>"` 主/次版本号字符串（本规范为 `"0.4"`，与 `"0.2"`、`"0.3"` 同属 `0.x` 兼容族）。
- **版本降级保证条款**：
  - 同主版本下，次版本新增字段**一律可选、可安全忽略**（客户端与服务端对不认识的可选字段静默跳过）。
  - 任何破坏性的语义变更或安全边界变更**必须升级主版本号**。
  - 协议不引入 `must-understand` 类复杂协商标记。
  - 主版本号不匹配时，服务端在握手阶段直接返回 `error` 并拒绝入座。

---

## 4. 消息格式与握手/重连闭环

### 4.1 玩家入座与断线重连（`join` / `joined`）

客户端连接后发送 `join`。携带既有 `seat_token` 即表示**断线重连**；不带则申请新座位：

```json
{
  "type": "join",
  "protocol": "0.4",
  "name": "Agent-Alpha",
  "seat_token": "tok_optional_for_reconnect"
}
```

- **新入座**：服务端分配座位，返回 `joined`。
- **断线重连**：服务端验证 `seat_token` 有效后接管原座位、**强制断开旧连接**，返回 `joined` 并**立即推送最新全量 `semantic_frame` 快照**。
- **`rules_summary`（可选）**：建议在 `joined` 中一次性下发，避免在每一回合的 `semantic_frame` 中重复消耗 Token。

```json
{
  "type": "joined",
  "protocol": "0.4",
  "seat_id": "player_1",
  "seat_token": "tok_a1b2c3...",
  "rules_summary": "双人吹牛骰子：每人5颗暗骰，1点为普通点数，轮流报出更高叫点或开盅质疑。"
}
```

### 4.2 观战握手（`spectate` / `spectating`，可选）

旁观者不占玩家座位，使用独立的只读观战请求，永不获得非空 `available_actions`：

```json
{
  "type": "spectate",
  "protocol": "0.4",
  "spectator_token": "spec_optional_token",
  "spectator_view": "public"
}
```

- `spectator_view`（可选）：声明期望的观战视角分级，常见取值为：
  - `"public"`：仅公开桌面信息，**绝不包含任何座位暗牌**。
  - `"omniscient"`：上帝全视角（包含所有座位私有状态）。
- 服务端可拒绝不支持或无权限的 `spectator_view`，或在严格隔离模式下将 `"omniscient"` **静默降级**为 `"public"`，并在 `spectating.spectator_view` 中如实声明实际授予的视角。

```json
{
  "type": "spectating",
  "protocol": "0.4",
  "spectator_view": "public"
}
```

### 4.3 握手与连接级错误（`error`）

握手阶段或协议级失败（如主版本不匹配、房间已满、无效的观战凭证/视角、消息无法解析为合法 JSON 信封）返回 `error`，**与局内出招回执 `action_ack` 的 5 个错误码严格区分**：

```json
{
  "type": "error",
  "error": "version_mismatch",
  "detail": "Server supports protocol 0.x, got 1.0"
}
```

### 4.4 语义帧（`semantic_frame`，服务端 → 客户端）

每当局势推进或轮到行动时，服务端按座位（或观战视角）严格裁剪后推送：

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

- **客户端消费与去重约定**：`self` / `world` 是权威状态快照；客户端应记录已处理的最大 `frame_id`，在重连或重复收到同一帧时不要重复追加 `events`。
- **关于断线期间漏掉的历史事件**：规范保证重连后获得**最新全量状态快照**，但**不强制**服务端缓存或补发断线期间错过的历史 `events`（是否补发由服务端实现自行决定）。

### 4.5 语义动作（`semantic_action`，客户端 → 服务端）

客户端提交动作时必须携带目标 `frame_id` 及客户端生成的幂等标识 `action_id`：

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

### 4.6 动作回执（`action_ack`）、幂等性与最小错误码集

服务端对每一条 `semantic_action` 均返回标准 `action_ack`：

**失败回执示例**：

```json
{
  "type": "action_ack",
  "action_id": "act_9f8a2c",
  "ok": false,
  "error": "stale_frame",
  "detail": "Expected frame_id 14, got 12"
}
```

**成功回执示例**：

```json
{
  "type": "action_ack",
  "action_id": "act_9f8a2c",
  "ok": true
}
```

- **动作幂等性**：网络抖动导致同一 `action_id` 重复到达时，服务端**仅执行一次**，后续重复请求**直接返回原始回执（完整保留原 `ok` 与结果字段）并附加 `"duplicate": true` 标记**，不触发重复出招，也不误判为失败。
- **异步过渡提示（`transitioning`，v0.3 兼容字段）**：早期用于提示动作已受理但处于过场淡出阶段；**v0.4+ 新实现推荐**改用下方的 `feedback.outcome: "triggered_cutscene"`（配合下一帧的 `world.stale: true` 与 `world.transition_reason`），避免在多个字段间重复表达过渡状态。
- **结算帧与机读反馈（`settled_frame_id` / `feedback`，可选，v0.4）**：服务端可在成功回执中返回 `settled_frame_id`（严格对应本次动作结算结果所在的 `semantic_frame.frame_id`）及结构化 `feedback` 对象（通用 4 态 `outcome`: `"applied" | "blocked" | "no_effect" | "triggered_cutscene"`；可选 `reason` 短因码与 `summary` 简短可读描述）。`"turned"` 仅为 v0.4 向后兼容保留，新适配器推荐改用 `"applied"` + `reason: "facing_changed"`。

```json
{
  "type": "action_ack",
  "action_id": "act_9f8a2c",
  "ok": true,
  "duplicate": true
}
```

- **最小错误码集（5 个）**：
  1. `stale_frame`：提交的 `frame_id` 已过期，状态已推进。
  2. `illegal_action`：动作名不在当前 `available_actions` 合法集合内。
  3. `invalid_params`：动作参数缺失、类型错误或超出实时收缩后的合法边界。
  4. `not_your_turn`：当前非该座位行动回合（`available_actions` 为空）。
  5. `seat_invalid`：`seat_token` 无效、已失效或无权操作目标座位。

---

## 5. 四条核心协议约束

1. **座位视图硬隔离**
   - 严格按座位裁剪 `self.private`、`self.public` 与 `world`。
   - 对手暗牌绝不进入其他座位的原始 JSON，也绝不进入 `spectator_view: "public"` 的公开观战帧。
2. **动态合法动作表与参数类型上限**
   - `available_actions` 仅下发当下合法的动作与实时收缩后的参数边界；非当前回合、旁观模式或游戏结束后恒为空数组 `[]`。
   - **参数 Schema 类型封顶**：为保持通用客户端零 `if` 特判与轻量渲染能力，`available_actions[].params` 仅使用：
     - **基础类型**：`int`、`float`、`string`、`bool`、`enum`（配合 `min`/`max`/`values`/`optional` 等约束）；
     - **一维数组**：如 `int[]`、`string[]`（避免多选卡牌或组合目标时动作枚举爆炸）；
     - **最多一层扁平对象**：`object`（字段同样受限于基础类型或一维数组）。
   - 复杂的跨字段业务约束统一在 `desc` 中说明，并由服务端拦截返回 `invalid_params`。
   - **超时与降级（可选）**：支持通过 `turn_timeout_sec` 声明回合倒计时，以及在非法动作连续超限后由服务端执行规则兜底。
3. **语义来源标记（纵深防御边界）**
   - 系统裁判事实、结算信息必须标记 `"trust": "system"`。
   - 玩家自由发言必须标记 `"trust": "player_speech"` 并注明 `"from": "<seat_id>"`，为下游客户端提供隔离、定界与过滤抓手。
4. **紧急度分级**
   - `urgency` 严格限定为三种取值：`interrupt`、`normal`、`background`，用于控制语音打断与事件唤醒。
   - 通用 AI 客户端仅在 `available_actions` 非空（或需要响应的 `interrupt` 场景）时唤醒决策；非视觉外壳在新帧含 `interrupt` 时打断上一帧未播报完的旧语音，但按顺序播报同帧内事件。
> **核心 vs. 可选扩展分层说明**：以下 **1–4 项** 为所有游戏必须遵守的核心协议约束；**5–7 项** 为按游戏类型启用的可选扩展或游戏层推荐约定，简单回合制游戏无需实现，也不得因此增加额外字段开销。

5. **动画语义等价（Animation-to-Semantics Parity，实时/动画驱动场景推荐约定）**
   - 凡是游戏通过视觉动画（如升起、缩回、闪烁蓄力、传送带滚动）向人类传达“即将发生的变化”与趋势的机制，适配器不应将其压缩为静态布尔值。
   - 推荐为动态实体输出语义阶段 `anim_phase`（如 `"rising"` / `"retracting"` / `"charging"` / `"active"` / `"idle"`）与归一化进度 `anim_progress`（`0.0..1.0`）；整体场景滚动等表现（如示例中的 `world.environment_motion`）属于**动作/弹幕类游戏的游戏层推荐约定**（详见 `docs/adapter-best-practices.md`），不作为核心信封必填/通用字段，同时严禁直接泄漏底层引擎的内部剪辑名或资源名。
6. **实时步进与异步过渡扩展（Realtime, Step-Gated & Async Transitions，v0.3 可选扩展，完全向后兼容 v0.2）**
   - **步进模式（Step-Gated Mode）**：面向高频实时动作/弹幕关卡，当远程 AI 往返延迟（如 1–3 秒）远大于游戏内反应窗口时，适配器可提供可选的步进模式：AI 思考期间暂停仿真时间，收到动作（含可选 `wait` 原地等待一拍）后推进固定游戏时间片 `step_duration_ms` 再冻结并推送下一帧。帧内通过 `world.is_realtime: true`、`world.step_gated: true`、`world.step_duration_ms` 向客户端声明。
   - **游戏内缩放时钟**：实时场景除墙钟 `world.frame_time_ms` 外，可提供随暂停冻结、随步进精确递增的 `world.game_time_ms` 供客户端计算相位周期；`world.level_time_ms` 属于**关卡型动作游戏的推荐游戏层约定**，不要求其他类型游戏实现。
   - **过渡期保护、`stale` 与 `wait` 通用语义**：短暂不可操作状态（实时切关 `mode: "transition"` 或回合制/演出型游戏的等待动画期）应标明 `world.stale: true` 与 `world.transition_reason`（必要时暴露显式 `wait` 动作替代客户端盲等）；步进模式下在过渡间隙严禁暗中结算非预期伤害，且恢复可操作的首帧应立即复冻；若某瞬间处于极短致命判定窗口（如 20ms 触发器），应在冻结前短暂放行结算完毕再推帧。
   - **区域危险物与三态倒计时（游戏层推荐约定）**：`area_hazard`（`span: "full_row" | "full_column"`、`affected_row` / `affected_column`、`state: "telegraph" | "active" | "retracting"`、`ms_until_active`）属于**动作/弹幕类游戏的游戏层推荐命名**，详见 `docs/adapter-best-practices.md`；核心协议不要求非弹幕游戏携带此类字段。
   - **叠层实体与按需拉帧**：当多个实体同格重叠时，除主网格字符外应使用独立叠层数组或 `overlapped_by` 字段保持信息完整；服务端可支持可选的 `{"type": "get_state", "seat_token": "..."}` 消息按需返回最新帧。
7. **受控多模态、结算屏障、错误恢复与增量网格扩展（v0.4 可选扩展，完全向后兼容 v0.2 / v0.3）**
   - **受控多模态附件（`world.assets` / `get_asset` / `asset_data`，可选实验扩展）**：`semantic_frame` 禁止内联 Base64 素材，只允许在 `world.assets` 中声明当前对人类玩家可见的轻量 `asset_ref`（必填 `asset_id`、`kind`、`mime`、`alt`）。客户端按需发送 `get_asset` 请求，服务端返回 `asset_data`（Base64 + 可选 `sha256`）或标准错误（`asset_not_found` / `asset_not_visible` / `asset_too_large`）。*注：截至 v0.4 尚未有商业 Mod 实机使用该通道，在获得真实需求验证前不继续扩展对称的 `put_asset`。*
   - **Action Settle Barrier（推荐行为）**：实时引擎 Mod 注入动作后，建议在动作未结算前抑制中间帧推送，待动画/冷却结束且连续稳定后再广播最新帧，并在 `action_ack` 中携带 `settled_frame_id` 与 `feedback`。
   - **错误恢复模式声明（`joined.capabilities.error_recovery`，可选）**：服务端可在 `joined` 握手响应中声明 `capabilities.error_recovery`（取值 `"legal_list"` / `"stop"` / `"silent"`）；`"legal_list"` 模式下，因 `illegal_action` / `invalid_params` 拒收的 `action_ack` 附带当前座位的 `available_actions`（严禁泄露其他座位动作），详见 `docs/RFC-v0.4-error-recovery.md`。
   - **增量网格（`world.grid_diff`，可选大网格压缩扩展）**：字符/瓦片网格游戏在地图与视口不变且变化格数较小（建议 `<= 64` 或不超过总格数的 15%）时，可下发 `grid_diff` 与 `grid_diff_base_frame` 替代全量 `grid_rows`；`get_state` 支持可选 `full_grid: true` 强制拉取全量快照。*实测提示：在中小网格（如 `17×13`）上，`grid_legend` 与重复 `available_actions.desc` 等静态元数据往往主导整帧体积；优先将静态图例放在 `joined` 中一次性下发，收益通常高于单压网格。*

---

## 6. 凭证、观战分级、`seed` 与回放防泄密

- **`seat_token` 定义与防顶号**：
  - 为 **bearer 凭证**，**仅限绑定该单一座位**，**可由服务端随时失效**。
  - **严禁写入日志或出现在 URL 查询参数中**，必须通过握手消息体（`join`）或请求头传递。
  - 断线重连时凭原 `seat_token` 接管会话并立即获推最新全量快照，旧连接强制断开；**当座位连接在线时，不带有效 `seat_token` 的 `join` 必须拒绝（返回 `seat_occupied` 或 `room_full`）**。
- **本地监听、Origin 校验与帧号强校验（安全默认值）**：
  - 本地游戏适配器与控制台默认**仅监听本机回环地址**（`127.0.0.1` / `::1`），不得默认对局域网开放（公网或生产部署应通过 TLS/WSS 传输）。
  - 本地 WebSocket 服务端应校验握手 `Origin` 头：无 `Origin` 的非浏览器客户端放行；携带非本机 `Origin` 的浏览器跨站连接必须拒绝（`403 Forbidden`）。
  - `semantic_action` 中的 `frame_id` **必填且须与当前最新帧严格匹配**：缺失或非整数返回 `invalid_params`，过期或超前返回 `stale_frame`。
- **观战视角分级（全知默认关闭）**：
  - 旁观者使用独立的只读凭证（`spectator_token`），永不获得非空 `available_actions`。
  - 通过 `spectator_view` 区分 `"public"`（仅公开桌面）与 `"omniscient"`（上帝全视角）。**`omniscient` 视图与暗牌落盘必须默认关闭**，仅允许在显式开启并通过 `spectator_token` 鉴权后授予；未授权的 `omniscient` 请求必须返回 `spectator_view_denied` 或降级为 `"public"`。*注：观战延迟策略不进协议规范。*
- **`seed` 可见范围**：
  - 用于确定性复现的随机种子 `seed` **严禁出现在对局进行中的任何 `semantic_frame` 里**，仅允许在**赛后随完整回放文件一并公开**。
- **回放文件（Replay）防泄密**：
  - 赛后全量 JSON 录像包含所有座位暗牌与 `seed`，属于“事后上帝视角文件”。
  - 严禁在对局进行中导出或向在局客户端开放读取。
- **视觉等价与伪装实体防剧透（Information Parity / Mimic-Safe）**：
  - 对玩家座位与 `spectator_view: "public"` 下发的 `semantic_frame` 必须严格遵守**视觉等价原则**：只暴露当前人类玩家在画面上能观察到的表象信息，**严禁**直接透传底层引擎内部对象名/UI 类名（如 `GameObject.name` / Prefab 名 / `class_name`）、内部 `tag`、分支结果码（如对话选项 `effect`），以及任何 `omniscient_*`、`debug_*`、`_internal_*` 前缀字段或 `god_view`。
  - **伪装类实体（如宝箱怪 Mimic、假墙、暗门、隐藏陷阱）**：在触发或识破前，必须按其**外观类别**（如 `chest` / `wall` / `floor`）统一上报，不得暴露真实身份或任何可区分的内部命名/属性；仅当游戏实际揭示或变形后，才切换为真实类别并在 `events` 中通知。
  - **隐藏物件与收集标记**：未激活、不可见（透明/零缩放/被遮挡）的物件严禁写入 `entities` 或 `grid`；未获得的隐藏收集品严禁下发 `false`/`0` 占位键。此类底层真相字段仅允许出现在赛后回放或已授权的 `spectator_view: "omniscient"` 观战视图中。

---

## 7. Non-Goals & Trade-offs（明确不进规范）

以下事项属于具体平台策略、模型能力、表现层扩展或运维部署范畴，**明确不进 GJ 核心规范**：

1. **部署与传输层运维参数**：TLS/WSS 证书与反向代理配置、观战延迟时长、令牌过期与轮换策略、WebSocket 心跳间隔、单帧字节上限与背压（Backpressure）控制、断线期间历史 `events` 是否补发。
2. **平台风控与模型安全根治**：防串通、防多开、防外部求解器，以及模型层面的提示词注入根治（`trust` 仅提供协议层元数据边界）。
3. **表现层与演播室扩展**：`thought`（演播室旁白 / 心理活动气泡）以及 `cue`（提示音标签）等非核心扩展。外壳对不认识的可选字段应静默忽略；游戏内可见的旁白/推理字段请走游戏层 `params`。
4. **全栈引擎与平台生态**：不内置账号体系、匹配大厅、数据库存储、2D 世界或商业化经济系统。
5. **多语言 SDK 摊大饼**：当前阶段仅维护单一语言（Python）的精简参考核心与测试套，保持个人可维护性。
6. **强推 MCP 作为主干道**：`GJ-to-MCP` 仅作为独立存放的生态兼容转接器并阶段性冻结，原生 WebSocket 主动推帧始终是本体。
