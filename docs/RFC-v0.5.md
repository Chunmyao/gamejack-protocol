# RFC: GameJack (GJ) v0.5 — 频道与感知黑雾、动作风险标签、统一能力声明与按需拉取

- **Status**: Draft（2026-12-29，经 `ax-design-review` 收敛版）
- **Target Version**: `0.5`（同主版本 `0.x` 严格向后兼容可选扩展；不破坏 `0.2` / `0.3` / `0.4` 客户端与服务端）
- **Formal Schema**: [`../schemas/gamejack-0.5.schema.json`](../schemas/gamejack-0.5.schema.json)
- **Supersedes (for channels & fog)**: 从 [`RFC-v0.4-input-channels.md`](RFC-v0.4-input-channels.md) 拆出已定型的频道与感知黑雾部分，避免与尚在观望区的 `event_stream` / `put_asset` / `device_output` 混杂。

> **核心铁律**：协议只管跨实现必须一致的语义与隔离边界，策略与部署不进规范；简单游戏（如《2048》）零额外必填字段、零额外 Token 开销。

---

## 1. 设计目标与 AX 收敛边界

本 RFC 严格按 AX 四大支柱筛选，只纳入**同时降低幻觉/泄密风险、且可被跨游戏复用的最小协议原语**：

| 纳入 v0.5 | 对应 AX 支柱 | 解决的真实痛点 |
| :--- | :--- | :--- |
| **频道拓扑 + 感知黑雾 + 距离二值** | Access & Isolation | 支撑多人博弈、外交密谈、TRPG 与 OKAME《暗巷出货》，防止跨频道/远距离信息泄漏 |
| **动作风险与代价标签**（`destructive` / `ends_turn` / `visibility`） | Tools & Boundaries | 避免弱模型与人类误触发不可逆动作，让 AI、调试端、读屏端共享统一护栏 |
| **`joined.capabilities` 统一声明** | Tools & Orchestration | 一次握手告知扩展能力与节奏类型（`pacing`），消除靠自然语言 `rules_summary` 猜接口 |
| **大列表按需拉取**（`get_state.sections`） | Context & Token Signal | 解决背包/商店/任务/日志等非网格大表每帧全量重发造成的上下文膨胀 |

### 明确不纳入 v0.5 核心

- **UI 骨架提示（`grid` / `card_hand` / `dialogue`）**：属人类 UI / 读屏表现层，不进 AI 必需的 `semantic_frame`（避免浪费 Token 与混淆 UX/AX）。
- **大小模型混合路由提示**：服务端只提供客观事实（合法动作数、`destructive`、`transitioning`），路由策略归客户端 / `gamejack-hub`。
- **快照分叉 / 反事实回放**：属评测与回归工具层，待需要时独立扩展，不污染主信封。
- **事件流输入 / 双向 `put_asset` / 外设输出**：继续留在 [`roadmap.md`](roadmap.md) 观望区或 Non-Goals。

---

## 2. 统一能力声明：`joined.capabilities`（可选）

服务端可在握手响应 `joined` 中一次性声明真实启用的能力与隔离级别。**原则：只声明运行时真实生效的字段，严禁与实际行为矛盾。**

```json
{
  "type": "joined",
  "protocol": "0.5",
  "seat_id": "player_1",
  "seat_token": "tok_a1b2c3",
  "capabilities": {
    "error_recovery": "legal_list",
    "pacing": "step_gated",
    "isolation": "full",
    "voice_channels": true,
    "grid_diff": true,
    "section_fetch": true,
    "assets": false,
    "encoding": ["json"]
  }
}
```

字段语义：

- `error_recovery`：沿用 [`RFC-v0.4-error-recovery.md`](RFC-v0.4-error-recovery.md) 已定稿取值 `"legal_list" | "stop" | "silent"`。
- `pacing`：`"turn_based" | "step_gated" | "realtime_async"`，用于让客户端与 `check_server.py` 自动选择超时与等待策略。
- `isolation`：`"full" | "semantic_only" | "none"`。若启用画面截图等非字段过滤通道，至多声明 `"semantic_only"`。
- `voice_channels` / `grid_diff` / `section_fetch` / `assets`：布尔值，标识对应可选扩展是否启用。
- `encoding`：字符串数组，预留 `"json" | "msgpack"`；v0.5 仅要求 `"json"`，不引入二进制实现义务。

> **兼容性**：MCP 桥接层必须完整透传 `joined.capabilities`，不得只透传子集。旧客户端忽略该字段即可正常运行。

---

## 3. 动作风险与代价标签（`available_actions[]` 可选字段）

在保持 `action` / `label` / `desc` / `params` 不变的前提下，为单个动作增加紧凑、机读的可选标签：

```json
{
  "action": "delete_save",
  "label": "删除存档",
  "desc": "永久移除当前槽位存档",
  "destructive": true,
  "ends_turn": false,
  "visibility": "private",
  "params": {}
}
```

- `destructive`（`boolean`，默认 `false`）：是否为不可逆或高风险破坏性操作（如删档、弃牌出局、不可撤回提交）。服务端应默认屏蔽或要求显式开启；客户端（AI 护栏 / 读屏端 / 调试台）可据此触发二次确认或警告，**无需把警告重复写进自由文本 `desc`**。
- `ends_turn`（`boolean`）：执行后是否立即交出当前行动权。
- `visibility`（`"private" | "public" | "channel"`）：动作及其附带文本的可见范围；为 `"channel"` 时，以当前帧 `voice.heard_by` 为准。

---

## 4. 通讯频道拓扑、感知黑雾与距离二值

### 4.1 频道定义（`joined.channels`，可选）

握手时一次性下发静态拓扑，避免每帧重复消耗 Token：

```json
"channels": [
  {
    "id": "alive",
    "members": "alive_players",
    "can_speak": true,
    "heard_by": ["alive", "dead", "spectator"],
    "spatial": { "radius_m": 15 }
  },
  {
    "id": "dead",
    "members": "dead_players",
    "can_speak": true,
    "heard_by": ["dead"],
    "hears": ["alive", "dead"]
  },
  {
    "id": "lobby",
    "members": "all",
    "active_when": "phase == lobby",
    "heard_by": ["lobby"]
  }
]
```

- `heard_by`：我在此频道发言时谁能听见（防泄密核心）。
- `hears`：我能听见哪些频道。与 `heard_by` 不对称时显式表达单向渗透（如死亡组听活人、活人听不到死亡组）。
- `active_when`：可选生效阶段说明。
- `spatial.radius_m`：可选距离半径。**v0.5 首版只做二值判定（听见 / 听不见）**，不做清晰度档位与方向角。

### 4.2 每帧当前视角（`semantic_frame.voice`，可选）

服务端算好当前座位自己的听觉视角，AI 无需接触世界坐标：

```json
"voice": {
  "channel": "alive",
  "can_hear": ["p2", "p3"],
  "heard_by": ["p2", "p3"]
}
```

### 4.3 感知黑雾与事件隔离

- **默认不暴露存在**：可听但不可见区域内的沉默玩家**不得**出现在 `can_hear` 名单或任何计数/状态字段中。沉默 = 不存在于帧中。
- **出声才产生事件**，且**必须保留 `trust` 隔离边界**，防止对手/NPC 语音冒充系统事实（提示词注入）：

```json
{
  "urgency": "normal",
  "trust": "player_speech",
  "from": "p7",
  "channel": "alive",
  "zone": "audible_only",
  "text": "在的"
}
```

- 若游戏不暴露说话者身份，可将 `from` 设为空字符串 `""` 或使用 `speaker: null`（优先保留 `from` 以兼容 v0.4 `player_speech` 校验规则，或用 `speaker` 显式表达可空身份）。
- `zone`：`"visible" | "audible_only"`。听不清的内容**禁止**以完整文本进帧。
- 进出可听范围（仅针对已暴露存在/可见或已允许感知的对象）可推送 `entered_earshot` / `left_earshot` 系统事件（`trust: "system"`），减少客户端逐帧对比名单的开销。

---

## 5. 大列表摘要与按需拉取（`get_state.sections`）

延续 v0.4 `get_state.full_grid` 的思路，为非网格大对象（背包、商店库存、箱子、任务日志、NPC 关系表等）提供标准按需拉取通道：

- 主帧 `world` 可只放轻量摘要或索引（可选 `section_index`）：

```json
"section_index": {
  "shop_stock": { "count": 42, "loaded": false },
  "chest_items": { "count": 18, "loaded": false }
}
```

- 客户端需要查看明细时，发送 `get_state` 并携带 `sections` 数组：

```json
{
  "type": "get_state",
  "seat_token": "tok_a1b2c3",
  "sections": ["shop_stock"]
}
```

- 服务端回推包含所请求明细的最新 `semantic_frame`（未请求的未加载大表保持省略），不破坏现有 `get_state` 无参拉取全量行为。

---

## 6. 一致性测试草案（`conformance/`）

后续 `check_server.py` 应根据 `joined.capabilities` 自动触发对应检查（不依赖手动传参）：

1. **频道隔离**：声明 `voice_channels: true` 时，`dead` 频道发言绝不得出现在 `alive` 座位帧的 `events` 或任何字段中；单向渗透方向与 `hears` / `heard_by` 一致。
2. **感知黑雾**：可听圈内的沉默玩家不得出现在任何帧字段中；出声后才出现 `player_speech` 事件，`zone` 值为 `"visible"` 或 `"audible_only"`。
3. **信任标签**：所有由玩家/对手发言生成的语音事件均带 `trust: "player_speech"`，不得伪造 `trust: "system"`。
4. **破坏性护栏**：若存在 `destructive: true` 的动作，校验其字段为布尔值且未破坏 `available_actions` 原有结构。
5. **按需拉取**：声明 `section_fetch: true` 时，携带 `sections: [...]` 的 `get_state` 返回合法 `semantic_frame` 且仅按请求展开对应明细。
6. **向后兼容**：不声明任何 v0.5 扩展字段的 v0.2–v0.4 服务端，继续 100% 通过既有测试套。

---

## 7. AX 盲测量化验收基线

在将本 RFC 由 Draft 升格为 Final 前，至少在 **1 个原生多人社交场景**（最小参考卡带或 OKAME《暗巷出货》）及 **1 个现有商业游戏 Mod**（如 `stardew-gj-mod`）上用盲测 Agent 实跑对比三项基线指标：

- **首次合法命中率**（First-try legal hit rate）
- **无效重试 / 空转步数**（Wasted retry / idle steps）
- **单步平均 Token**（Average tokens per step，重点评估 `sections` 按需拉取与静态 `channels` 移入握手期的节省比例）

---

## 8. 待讨论 / 未决项

- `player_speech` 在匿名出声时：`from` 用 `""` 还是扩展为可空 + `speaker: null`（需兼顾既有 v0.4 Schema `required: ["from"]` 校验）。
- 频道内 `spatial` 二值判定是否需要预留 `zone_id`（房间/楼层隔离）作为 `radius_m` 的平级离散选项。
- `section_index` 中各段 `loaded` 与 `version` / `updated_frame` 标记是否值得纳入，以帮助客户端做本地缓存复用。
