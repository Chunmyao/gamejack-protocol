[English](RFC-1.0.md) | 简体中文

# RFC: GameJack (GJ) v1.0 Draft — 一页纸极简核心与双面分离

- **状态**：Draft（`v1` 分支草案，未定稿）
- **目标版本**：`1.0`（发包版本 `1.0.0-alpha.1`；破坏性命名重构，不影响 `main` 分支的 `v0.4`）
- **JSON Schema**：[`gamejack-1.0.schema.json`](gamejack-1.0.schema.json)
- **静态样本**：[`../conformance/fixtures/`](../conformance/fixtures/)（校验：`python conformance/test_schema.py`）
- **通信模型**：基于 WebSocket 的状态推帧与指令回执协议（Push-Frame + Command/Ack），辅以可选同端口 HTTP 数据面。
- **规范性用语**：本规范中的 **MUST**、**MUST NOT**、**SHOULD**、**SHOULD NOT**、**MAY** 按 RFC 2119 解释。

---

## 1. WebSocket 控制面（6 条核心消息）

| 消息 | 方向 | 必填字段 | 可选字段（缺省即不传） |
| :--- | :--- | :--- | :--- |
| **`join`** | 客 → 服 | `type`, `v` | `name`, `token`, `role` (`player`\|`spectator`), `view` (`public`\|`seat`\|`omniscient`), `seat` |
| **`joined`** | 服 → 客 | `type`, `v`（玩家另必填 `seat`, `token`） | `game`, `role`, `view`, `rules`（只发一次）, `capabilities` (`error_recovery`, `reset`, `http_data`) |
| **`frame`** | 服 → 客 | `type`, `seq`, `state`, `actions` | `v`, `phase`（默认 `"playing"`）, `self` (`private`, `public`, `seat`), `events`, `role`, `view` |
| **`action`** | 客 → 服 | `type`, `id`, `name` | `seq`（`strict` 动作必填，`immediate` 动作可省）, `params`（默认 `{}`）, `token`（已认证 WS 可省） |
| **`ack`** | 服 → 客 | `type`, `id`, `ok`（`ok=false` 必填 `code`） | `seq`（结算帧号）, `message`, `duplicate`, `actions`（`legal_list` 纠错） |
| **`error`** | 服 → 客 | `type`, `code` | `message` |

### 1.1 `join` / `joined`

```json
{ "type": "join", "v": "1.0", "name": "Agent-Alpha" }
```

```json
{
  "type": "joined",
  "v": "1.0",
  "game": "guess-number",
  "seat": "player_1",
  "token": "tok_a1b2c3",
  "rules": "Guess an integer from 1 to 10.",
  "capabilities": { "error_recovery": "legal_list", "reset": true, "http_data": false }
}
```

- `role: "player"` **MUST NOT** 携带 `view` 或 `seat`。
- 旁观（`role: "spectator"`）与视角（`view: "public" | "seat" | "omniscient"`）均为 **MAY**：
  - 不开放观战时，服务端 **MUST** 返回 `error`（`code: "spectator_disabled"`）。
  - 跟看指定座位（`view: "seat"`）与全知视角（`view: "omniscient"`）**MUST** 将带外配置的独立只读凭据（`spectator_token`）填入线上字段 **`join.token`** 鉴权，**MUST NOT** 接受玩家写入 `token`。
  - 跟看指定座位还 **MUST** 指定 `seat`，以只读镜像推帧（`actions: []`），且 **MUST NOT** 踢掉原在线玩家。
  - 全知视角（`view: "omniscient"`）**MUST** 默认关闭；未授权请求 **MUST** 返回 `spectator_view_denied` 或降级为 `"public"`。

### 1.2 `frame`

极简合法帧仅需 4 个字段：

```json
{
  "type": "frame",
  "seq": 1,
  "state": { "steps": 0 },
  "actions": [{ "name": "pass" }]
}
```

- `seq` 为单调递增的非负整数，在 `reset` 时 **MUST NOT** 归零（防止上一局在途指令误结算进新局）。
- `phase` 为开放字符串（缺省 `"playing"`；终局为 `"finished"`）；客户端 **MUST** 仅以 `actions` 是否为空判断可否操作（兼容假标题页等 Meta 游戏）。
- `state` 为开放的游戏层对象（除禁止的 `state.seed`、`state.thought` 外不设协议保留键）。
- `events[]` 每项必填 `text`；可选 `urgency`（`"interrupt" | "normal" | "background"`，默认 `"normal"`）、`trust`（`"system" | "player"`，默认 `"system"`；为 `"player"` 时 **MUST** 附 `from`）、`data`。
- `actions[]` 每项必填 `name`；可选 `params`（默认 `{}`，`object` 与单层扁平 `object[]` **MUST** 仅用 `properties` 且子字段仅限基础类型，`enum` **MUST** 提供非空去重标量 `values`）、`label`、`description`、`destructive`（默认 `false`）、`sync`（`"strict" | "immediate"`，默认 `"strict"`）。
- 实时玩家帧（`role` 省略或为 `"player"`）**MUST NOT** 包含 `frame.seed`、`state.seed`、`thought`、`thoughts`、顶层 `intent`、顶层 `intents`、`token` 或顶层 `rules`。（深层业务键如 `state.inventory[0].seed`、`state.enemy.intent` 允许存在。）
- 观战帧（`role: "spectator"`）在服务端开启时（`capabilities.thoughts: true`）**MAY** 携带可选 `thoughts` 与 `intents`（`seat -> string` 映射）。

### 1.3 `action` / `ack` / `error`

```json
{ "type": "action", "id": "a1", "seq": 1, "name": "pass" }
{ "type": "ack", "id": "a1", "ok": true, "seq": 2, "message": "Turn passed." }
{ "type": "ack", "id": "a2", "ok": false, "code": "stale_frame", "message": "Expected seq 2, got 1" }
{ "type": "error", "code": "version_mismatch", "message": "Server supports 1.0, got 99.0" }
```

- `action` **MUST NOT** 包含未知字段；已认证 WS 连接 **MAY** 省略 `token`（显式传错 **MUST** 返回 `seat_invalid`）。
- 对于 `sync: "strict"`（默认）动作，`action.seq` **MUST** 显式提供并与该座位最新帧号一致（缺失返回 `invalid_params`，不匹配返回 `stale_frame`）；对于 `sync: "immediate"` 动作，客户端 **MAY** 省略 `seq` 以按最新状态即时生效（若显式传入 `seq` 则仍按最新帧号校验）。回放（`/replay`）**SHOULD** 记录 `immediate` 动作实际落地生效时的 `seq`。
- `action` **MAY** 携带可选 `thought`（`string`）与可选 `intent`（`string`），供观战席与回放展示推理过程与短意图标签。服务端 **MAY** 实施可配置的长度上限（超限返回 `invalid_params`），按策略决定是否开放展示（默认关闭；开启时 **SHOULD** 在 `joined` 中声明 `capabilities.thoughts: true`），且 **MUST NOT** 将 `thought`、`thoughts`、顶层 `intent` 或 `intents` 下发至任何玩家帧。
- 服务端 **SHOULD** 先发 `ack`，再广播新 `frame`。
- **幂等语义**：在当前对局每座位的有界保留窗口内（`reset` 时清空），服务端 **MUST** 缓存绑定 `(seq, name, params)` 摘要的成功回执（`ok: true`；`immediate` 动作省略 `seq` 时记为 `seq = null`）。窗口内同 `(id, seq, name, params)` 重试 **MUST** 返回 `duplicate: true` 且不重复执行、不推新帧；同 `id` 换载荷 **MUST** 返回 `invalid_params`。失败回执 **SHOULD NOT** 缓存，以允许 `stale_frame` 等瞬态错误原 `id` 重试。
- 局内 `ack.code` **MUST** 严格限定为 5 个：`stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`。
- 标准控制面 `error.code`：`version_mismatch`、`invalid_message`、`seat_taken`、`seat_invalid`、`spectator_disabled`、`spectator_view_denied`、`spectator_limit`、`reset_disabled`、`internal_error`。
- `capabilities.error_recovery`：`"legal_list"` 在 `illegal_action` / `invalid_params` 回执中附带当前 `actions`；`"stop"` 与 `"silent"` 不附带。

---

## 2. 可选控制消息（2 条，MAY）

- **`sync`**：`{ "type": "sync" }`（按需拉取最新帧，不涨 `seq`；可选 `token`；只读观战者 **MAY** 发送 `sync` 拉取当前视角快照）
- **`reset`**：`{ "type": "reset", "seed": 42 }`（重开/读档并保持 `seq` 单调递增，默认关闭；可选 `token` 及 `int | string` 类型 `seed`）

---

## 3. 同端口 HTTP 数据面（可选，MAY）

冷数据查询、多模态素材、赛后回放与可选本地调试后门走同端口标准 HTTP，不扩大 WS 控制面：

- `GET /health`：轻量存活探针（仍强制校验回环 `Host`）。
- `GET /assets/<id>`：当前座位可见二进制素材（`frame` 内仅放相对路径与 `alt`，**MUST NOT** 内联 Base64）。
- `GET /query/<topic>`：按需查询大对象（科技树、背包详情等）。
- `GET /replay`：赛后回放 JSON（`type: "replay"`），仅在 `phase == "finished"` 且显式启用时返回。
- `POST /debug/state`（默认关闭，**MAY**）：本地自动化测试 / 复现场景专用的状态注入接口；成功后服务端推进 `seq` 并广播最新帧。**MUST** 使用独立 `debug_token`（`Authorization: Bearer <debug_token>`），普通玩家/观战 `token` **MUST** 返回 HTTP `403`，且 **MUST NOT** 暴露在 WS 控制面中。

**强制安全不变量**：
- **WebSocket 控制面**：**MUST** 默认仅监听回环地址，**MUST** 在回环上拒绝非回环 `Origin`，对外暴露时 **MUST** 使用 `wss://`。
- **HTTP 数据面**：**MUST** 校验回环 `Host`，**MUST** 仅接受 `Authorization: Bearer <token>` 鉴权，**MUST NOT** 接受 URL 查询令牌（遇 `?token=` 返回 HTTP `403`），**MUST NOT** 默认输出 `Access-Control-Allow-Origin`，私有响应 **MUST** 返回 `Cache-Control: private, no-store`，且 **MUST** 与 WS 共享座位可见性白名单。
- **标准 HTTP 状态码**：`401` 缺失/空 Bearer、`403` 令牌无效/Host 非法/查询参数传令牌/越权/接口关闭、`404` 资源不存在、`405` HTTP 方法不允许、`413` 载荷超限。

---

## 4. Non-Goals

- 特定游戏品类扩展（步进时钟、过场原因、瓦片网格差分、危险区域等）全部留在开放 `state` 与 [`adapter-guide.zh-CN.md`](adapter-guide.zh-CN.md)，不进核心 Schema。
- 不在控制面引入 `register/unregister` 增量动作增删；`frame.actions` 保持每帧整表自洽。
