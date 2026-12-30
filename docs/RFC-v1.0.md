# RFC: GameJack (GJ) v1.0 Draft — 统一字段重构与双面分离

- **Status**: Draft（`v1` 分支字段定稿草案）
- **Target Version**: `1.0`（发包版本 `1.0.0-alpha.1`；面向 `v1.0` 的破坏性命名重构，不影响 `main` 分支上的 `v0.4`）
- **JSON Schema**: [`../schemas/gamejack-1.0.schema.json`](../schemas/gamejack-1.0.schema.json)
- **Static Fixtures**: [`../conformance/fixtures_v10/`](../conformance/fixtures_v10/)（校验入口：`python conformance/test_schema_v10.py`）
- **规范性用语**：**MUST**、**MUST NOT**、**SHOULD**、**SHOULD NOT**、**MAY** 按 RFC 2119 解释。

---

## 1. 重构动机与命名规则

本草案将 v0.4 演进过程中积累的同义词、双别名和前缀冗余一次收敛，目标是一套可直接冻结到 `v1.0` 的极简契约：

1. **一词一意**：信封座位统一 `seat`（游戏层轮到谁行动由游戏在 `state` 自定，如 `active_seat` / `turn_seat`），凭证统一 `token`，帧序号统一 `seq`（消除 `type:"frame"` 与键名自指）。
2. **去冗余前缀**：`semantic_frame` → `frame`，`semantic_action` → `action`，`available_actions` → `actions`。
3. **构词对称**：`join`/`joined`、`action`/`ack`；旁观并入 `join` + `role: "spectator"`。
4. **统一错误结构**：所有错误（含连接级 `error` 与动作级 `ack`）统一使用 `code` + `message`。
5. **单位与布尔统一**：时间统一 `_ms`，布尔统一去 `is_`（`realtime`、`step_gated`、`stale`）。
6. **高频缺省沉默**：默认可省略 `v`（推帧）、`role`、`private`、`public`、`events`、`urgency`、`trust`、`params`、`destructive`。
7. **消除双别名**：`object` 参数统一使用 JSON Schema 通用键名 `properties`（移除 `fields`）；移除旧 `transitioning` 与 `"turned"`。

### v0.4 → v1.0 字段对照表

| 类别 | v0.4 | v1.0 | 说明 |
| :--- | :--- | :--- | :--- |
| 版本键 | `protocol` | `v` | 1-Token 短词；`frame` 中可省略 |
| 握手旁观 | `spectate` / `spectating` | `join` / `joined` + `role: "spectator"` | 移除平行握手；旁观者 `joined` 无需 `seat`/`token` |
| 凭证 | `seat_token` / `spectator_token` | `token` | 全协议统一 |
| 信封座位 | `seat_id` / `self.id` | `seat` | 信封统一（`state` 内回合归属由游戏层自定） |
| 规则 | `rules_summary` | `rules` | 仅在 `joined` 中下发一次 |
| 推帧消息 | `semantic_frame` | `frame` | 极简帧 4 骨架：`type`/`seq`/`state`/`actions`（`phase`/`self` 可省） |
| 状态载荷 | `world` | `state` | 软件与联机行业通用词，纯游戏层空间 |
| 对局阶段 | `world.status` | `frame.phase`（可选） | 缺省 `"playing"`，避免 `status`/`state` 撞名；可玩性仅由 `actions` 决定 |
| 帧序号 | `frame_id` / `settled_frame_id` / `grid_diff_base_frame` | `seq` / `settled_seq` / `base_seq` | 行业通用，避免与 `type:"frame"` 自指 |
| 超时 | `turn_timeout_sec` | `turn_timeout_ms` | 时间单位统一毫秒 |
| 摘要 | `summary_text` | （移除，放游戏层） | 保持信封极简 |
| 动作表 | `available_actions[].action` | `actions[].name` | 避免外内层重复 `action` |
| 动作消息 | `semantic_action` + `action_id` + `action` | `action` + `id` + `name` | 调用侧 `name` 与 `actions[].name` 完全同名 |
| 回执消息 | `action_ack` + `action_id` | `ack` + `id` | 短词对齐 |
| 错误字段 | `error` + `detail` | `code` + `message` | 不再与 `type: "error"` 撞车 |
| 拉帧消息 | `get_state` | `sync` | 同步语义更清晰 |
| 布尔与枚举 | `is_realtime` / `triggered_cutscene` / `turned` | `realtime` / `transitioning` / `applied` | 移除 `is_` 与特化枚举 |
| Object 参数 | `fields` / `properties` | `properties` | 仅保留 JSON Schema 行业规范键 |

---

## 2. WebSocket 控制面

WebSocket 控制面固定为 **5 组核心消息 + 2 条可选扩展**，不再向控制面塞入资源拉取或复杂查表消息。

### 2.1 核心消息（5 组）

#### `join` / `joined`

```json
{ "type": "join", "v": "1.0", "name": "Agent-Alpha" }
```

旁观（`role: "spectator"`）与视角（`view: "public" | "seat" | "omniscient"`）均为**严格可选（MAY）**：
- 不开放观战的服务端收到 `role: "spectator"` 时，**MUST** 返回 `error`（`code: "spectator_disabled"`）。
- 跟看指定座位（`view: "seat"`）时，客户端 **MUST** 提供目标 `seat` 与有效 `token`（该座位的令牌或管理员观战令牌），服务端只读镜像推帧且**不得踢掉原在线玩家**。
- 全知视角（`view: "omniscient"`）默认关闭；未开启或未授权时，**MUST** 返回 `error`（`code: "spectator_view_denied"`）或安全降级为 `"public"` 并在 `joined.view` 中如实声明。

```json
{ "type": "join", "v": "1.0", "role": "spectator" }
{ "type": "join", "v": "1.0", "role": "spectator", "view": "seat", "seat": "player_1", "token": "tok_p1" }
```

```json
{ "type": "joined", "v": "1.0", "role": "spectator", "view": "public" }
```

玩家入座响应（`role` 为 `"player"` 或省略时 **MUST** 包含 `seat` 与 `token`；可选附 `game` 标识当前游戏）：

```json
{
  "type": "joined",
  "v": "1.0",
  "game": "guess-number",
  "seat": "player_1",
  "token": "tok_a1b2c3",
  "role": "player",
  "rules": "Guess an integer from 1 to 10.",
  "capabilities": {
    "error_recovery": "legal_list",
    "grid_diff": false,
    "reset": false,
    "http_data": false
  }
}
```

#### `frame`

极简合法帧仅需 4 个骨架字段（`phase` 省略默认 `"playing"`；`self` 可省略，座位沿用 `joined.seat`；`state` 保持纯游戏层空间）：

```json
{
  "type": "frame",
  "seq": 1,
  "state": { "steps": 0 },
  "actions": [{ "name": "pass" }]
}
```

完整帧示例（含可选字段与扩展）：

```json
{
  "type": "frame",
  "seq": 12,
  "phase": "playing",
  "turn_timeout_ms": 30000,
  "self": {
    "private": { "hand": [0, 2, 5] },
    "public": { "card_count": 3 }
  },
  "state": {
    "turn": 4,
    "active_seat": "player_1",
    "realtime": true,
    "step_gated": true,
    "step_duration_ms": 250,
    "game_time_ms": 1500,
    "base_seq": 11,
    "grid_diff": [{ "x": 3, "y": 4, "c": "d" }]
  },
  "events": [
    { "text": "Player 2 drew a card." },
    { "urgency": "interrupt", "trust": "player_speech", "from": "player_2", "text": "Watch out!" }
  ],
  "actions": [
    {
      "name": "play_cards",
      "label": "Play cards",
      "desc": "Pick 1 to 2 card indices.",
      "params": {
        "indices": { "type": "int[]", "min_items": 1, "max_items": 2, "item_min": 0, "item_max": 2 },
        "target": {
          "type": "object",
          "properties": {
            "x": { "type": "int", "min": 0 },
            "y": { "type": "int", "min": 0 }
          }
        }
      }
    }
  ]
}
```

- `frame.phase` 为开放字符串（缺省 `"playing"`；终局为 `"finished"`）；客户端 **MUST** 以 `actions` 是否为空判断能否操作，而非仅凭 `phase` 名称猜测（兼容假标题页等 Meta 游戏）。
- `frame` **MUST NOT** 在任意嵌套层级包含 `seed` 或 `thought`，也 **MUST NOT** 包含顶层 `rules`。
- `events[].trust` 为 `"player_speech"` 时 **MUST** 包含 `from`。

#### `action`

```json
{ "type": "action", "id": "act_001", "seq": 12, "name": "pass" }
```

- `action` **MUST NOT** 包含未知字段（`additionalProperties: false`）。
- 在已通过 `join` 认证的 WebSocket 连接上，`token` **MAY** 省略（服务端沿用当前连接绑定的座位）；若显式携带 `token` 且与当前座位不匹配，服务端 **MUST** 拒绝并返回 `ack`（`ok: false`, `code: "seat_invalid"`）。无状态代理/HTTP 网关场景可显式携带 `token`。

#### `ack`

成功回执：

```json
{
  "type": "ack",
  "id": "act_001",
  "ok": true,
  "settled_seq": 13,
  "feedback": { "outcome": "applied", "reason": "passed", "summary": "Turn passed." }
}
```

失败回执（`ok: false` 时 **MUST** 包含 `code`；`error_recovery="legal_list"` 时可附本座位 `actions`）：

```json
{
  "type": "ack",
  "id": "act_002",
  "ok": false,
  "code": "stale_frame",
  "message": "Expected seq 13, got 12"
}
```

- 局内 `code` 严格限定为 5 个：`stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`。
- 服务端 **SHOULD** 先发送 `ack`，再广播对应的新 `frame`。

#### `error`（连接 / 握手级错误）

```json
{ "type": "error", "code": "version_mismatch", "message": "Server supports 1.0, got 99.0" }
```

### 2.2 可选扩展消息（2 条，MAY）

- **`sync`**：按需拉取最新帧（支持可选 `full_grid: true` 强制返回全量网格；`token` 在已认证 WS 连接上可省略）。
  ```json
  { "type": "sync", "full_grid": true }
  ```
- **`reset`**：请求开新局 / 读档（多局评测与回归使用；正式对局默认关闭并拒绝；`token` 在已认证 WS 连接上可省略）。
  ```json
  { "type": "reset", "seed": 42 }
  ```

### 2.3 缺省值表

| 字段 | 省略时默认 |
| :--- | :--- |
| `join.role` / `joined.role` | `"player"` |
| `join.view` | `"public"` |
| `frame.v` | 沿用 `joined.v` |
| `frame.phase` | `"playing"` |
| `frame.self` / `self.private` / `self.public` | `{}`（`self.seat` 沿用 `joined.seat`） |
| `events` | `[]` |
| `events[].urgency` | `"normal"` |
| `events[].trust` | `"system"` |
| `actions[].destructive` | `false` |
| `actions[].params` / `action.params` | `{}` |
| `action.token` / `sync.token` / `reset.token` | 沿用当前已认证 WS 连接绑定的座位（显式传错回 `seat_invalid`） |

---

## 3. 同端口 HTTP 数据面（可选，MAY）

需要冷数据查询、多模态素材或赛后回放的游戏 **MAY** 在同一回环端口提供标准 HTTP `GET` 接口，避免扩大 WebSocket 控制面：

- `GET /assets/<id>`：返回当前帧中已声明且对该座位可见的二进制素材（如 `image/png`、`audio/wav`）。`frame` 内仅放轻量相对路径与 `alt` 文本，**MUST NOT** 内联 Base64。
- `GET /query/<topic>`：按需拉取静态/冷门大对象（如科技树、背包详情、历史日志）。
- `GET /replay`：仅在 `frame.phase == "finished"` 且显式启用时返回赛后全知回放 JSON。

### 强制安全不变量（MUST）

1. **回环监听**：默认仅绑定 `127.0.0.1` / `::1`。
2. **仅认 `Bearer` 请求头**：鉴权复用 WS 签发的 `token`，通过 `Authorization: Bearer <token>` 传递；服务端 **MUST** 拒绝 URL 查询参数中的 `token`。
3. **默认无 CORS + `Host` 校验**：默认不返回 `Access-Control-Allow-Origin`；校验 `Host` 仅限回环主机名（防 DNS Rebinding）。
4. **复用座位可见性白名单**：HTTP 与 WS 共享同一套可见性判定，只放行当前座位可见的 `<id>`；越权返回 `403 Forbidden`，超出字节上限返回 `413 Payload Too Large`。资源 ID 应使用不可预测短随机串，服务端严禁将 URL 路径直接拼接到本地文件系统。

---

## 4. Non-Goals

- 特定游戏品类字段（危险区域、动画进度、场景滚动等）继续留在开放 `state` 与 [`docs/adapter-best-practices.md`](adapter-best-practices.md)，不进入正式 Schema。
- 不在控制面引入 `register/unregister` 增量动作增删；`frame.actions` 保持每帧整表自洽。
- 不将 JSON-RPC 2.0 设为线缆层。
