> 注记（2027-01-01）：本文件为 `c848e6d` 新增 `spec/session-protocol.zh-CN.md` 草案现文，移入 v2/ 作为新构思三件套之一。`spec/` 下原件暂保留，清理另行决定。

# GameJack 核心协议规范：Session 层（怎么连上、认领与重连）

> 状态：v1.5 极简核心草案  
> 定位：负责“连上游戏、认领 `Actor`、一次性拿到动作字典、闪断重连顶号与能力协商”。  
> 传输层直接沿用 [`RFC-1.0`](RFC-1.0.zh-CN.md) 的 **WebSocket + JSON**（及可选同端口 HTTP 数据面）；操控规范见 [`in-protocol.zh-CN.md`](in-protocol.zh-CN.md)。

---

## 1. 先记住 4 条最基本的约定

- **传输层零新增**：控制面跑在标准 WebSocket（JSON 文本帧）上，天然保证消息边界与可靠有序；默认仅监听回环地址、校验非回环 `Origin`，跨网暴露必须使用 `wss://`。
- **原生 Ping/Pong 保活**：不造应用层 `ping`/`pong` JSON 消息。保活与断连检测直接用 WebSocket 原生 Ping/Pong 帧；超时或连接关闭即判定为**真实掉线**，自动触发 In 规范里的“归零 `signal` + 通知游戏（不强杀 `goal`）”。
- **内部代次不上协议线**：`token` 是重连顶号的唯一钥匙；服务端收到有效 `token` 时在内部把对应 `Actor` 的连接代次号（connection generation）加一，客户端完全不需要感知或传递代次号。
- **静态字典只发一次**：动作配置 `action_defs` 在握手成功时一次性下发；游戏运行中哪些动作此刻能按，由 Out 方向按 `Actor` 动态暴露（Exposed Controls）。

---

## 2. 核心消息（2 条握手 + 1 条按需同步）

### 消息一：`join`（客 → 服：建连认领或重连顶号）

建立 WebSocket 连接后的第一条消息必须是 `join`（未完成握手前收到的其他消息一律拒收并关闭连接）。支持**单连简写**和**多路复用网关**两种写法：

```json
// 1. 首次加入（单 AI / 单手柄，极简 2~3 个字段）
{ "type": "join", "v": "1.5", "name": "Agent-Alpha" }

// 2. 闪断重连顶号（带上上次拿到的 token）
{ "type": "join", "v": "1.5", "token": "tok_a1b2c3" }

// 3. 多路复用网关（一次申请 2 个新 Actor，或带多个 token 批量重连）
{ "type": "join", "v": "1.5", "count": 2, "capabilities": { "copilot": false } }
{ "type": "join", "v": "1.5", "tokens": ["tok_a1b2c3", "tok_d4e5f6"] }
```

- **必填**：`type` (`"join"`)、`v`（协议主次版本号，如 `"1.5"`）。
- **可选**：
  - `name`（字符串，人类可读的客户端名称，仅用于日志/界面展示）。
  - `token`（字符串，单 `Actor` 重连顶号凭证）。
  - `tokens`（非空字符串数组，网关批量重连顶号凭证）。
  - `count`（正整数，默认 `1`，网关一次申请多个新 `Actor`）。
  - `capabilities`（对象，客户端希望开启的未来方向/实验开关，当前版本默认关闭）。
- **互斥约束**：`token`、`tokens`、`count` 三者不可同时混传，否则报 `malformed`；都不传等价于新申请 1 个 `Actor`。

---

### 消息二：`joined`（服 → 客：认领成功 + 下发静态信息）

无论客户端申请了 1 个还是多个 `Actor`，服务端统一通过 **`actors` 数组**返回，避免客户端写两套解析逻辑：

```json
{
  "type": "joined",
  "v": "1.5",
  "session_id": "ses_9f8e7d6c",
  "game": "my-rpg",
  "actors": [
    { "actor": "ai_1", "token": "tok_a1b2c3" }
  ],
  "action_defs": {
    "locomotion.move":    { "kind": "signal", "mode": "state", "default": [0.0, 0.0], "max_ttl_ms": 5000 },
    "camera.look_delta":  { "kind": "signal", "mode": "delta" },
    "combat.attack":      { "kind": "act" },
    "locomotion.move_to": { "kind": "goal" }
  },
  "capabilities": {
    "copilot": false,
    "http_data": false,
    "spectator": false
  }
}
```

- **必填**：
  - `type` (`"joined"`)、`v`（服务端协商后的协议版本）。
  - `session_id`（字符串，服务端本次游戏进程/对局宿主的唯一标识，**游戏重启后必变**）。
  - `actors`（非空数组，每项包含 `actor` 与 `token`；单连客户端只发 1 条连接且数组长度为 1 时，后续 In 消息可省略 `actor` 字段）。
  - `action_defs`（动作字典，键为动作名，值与 In 规范的 5 项配置字段完全一致：`kind`、`mode`、`default`、`max_ttl_ms`、`strict_seq`）。
- **可选**：
  - `game`（游戏标识名）。
  - `capabilities`（服务端最终确认开启的可选扩展开关；客户端请求了但服务端未开启的扩展，以服务端返回值为准）。

---

### 消息三：`sync`（客 → 服，按需拉取当前快照）

刚连上、闪断重连，或客户端想主动核对当前画面时发送；服务端向对应 `Actor` 推送一份当前最新状态帧（**不推进 `current_seq`**）：

```json
{ "type": "sync" }
// 多路复用连接可指定单个 actor；省略则同步本连接下全部 actor
{ "type": "sync", "actor": "ai_1" }
```

---

### 握手失败：`error`（服 → 客）

握手校验不通过时，服务端返回一条 `error` 后直接关闭 WebSocket 连接：

```json
{ "type": "error", "code": "version_mismatch", "message": "Server supports 1.5, got 2.0" }
```

---

## 3. 重连与生命周期的 3 条规则

1. **用 `session_id` 一眼区分“闪断重连”还是“游戏重启”**
   - 客户端记住上次 `joined.session_id`。
   - 重连成功后如果 **`session_id` 相同**：说明游戏进程没重启，只是网络闪断，直接无缝接管当前正在跑的 `goal` 与去重窗口。
   - 如果 **`session_id` 变了**：说明游戏已经重启过，客户端应清空本地旧的状态缓存与 `goal_id` 历史，按全新对局重新开始。
2. **顶号按单个 `Actor` 生效，不误伤同连接队友**
   - 携带有效 `token` 重连时，服务端仅将对应 `actor` 的绑定切到新连接，并立即使旧连接上该 `actor` 失效（旧连接再为该 `actor` 发包报 `actor_unauthorized`，旧连接迟到的断连通知直接忽略）。
   - 如果旧连接是一条复用多个 `Actor` 的网关连接，上面其他未被顶号的 `Actor` 继续正常工作，不受影响。
3. **重连令牌失效的降级处理**
   - 若游戏重启导致旧 `token` 已失效，服务端对带旧 `token` 的 `join` 返回 `error`（`code: "actor_unauthorized"`）；客户端收到后丢弃旧 `token`，不带 `token` 重新发一次 `join` 申请新 `Actor` 即可。

---

## 4. 速查表：Session 错误码

统一小写 `snake_case`，通过 `error.code` 返回：

| 错误码 | 含义 | 客户端建议动作 |
|---|---|---|
| `version_mismatch` | 客户端与服务端协议主版本不兼容 | 提示升级或切换协议版本 |
| `malformed` | 缺必填字段、首包不是 `join`、或互斥参数混传 | 修正消息格式 |
| `actor_unauthorized` | 重连 `token` 无效或已随游戏重启过期 | 丢弃旧 `token`，重新以新身份 `join` |
| `room_full` | 服务端已无可用 `Actor` 槽位（或请求 `count` 超限） | 稍后重试或以观战扩展接入 |
| `capability_unsupported` | 客户端强制要求的扩展服务端不支持 | 关闭对应扩展后重连 |
| `internal_error` | 服务端内部异常 | 记录日志并退避重试 |
