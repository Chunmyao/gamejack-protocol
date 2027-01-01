# GameJack 核心协议规范（v2）

> 状态：v2 新构思统一草案（2027-01-01 由 Session / In / Out 三份文档合并，待 LIU 审）。线版本 `v: "2"`，只带主版本、同主版本 additive，功能差异走 `capabilities` 广告；取代过渡产物 [`RFC-1.0`](../spec/RFC-1.0.zh-CN.md)。目录名不等于已发布 v2，正式发布待协议闭环与实机验证。
> 定位：开发阶段原生接入的通用操控与观测总线。Session 负责连上游戏、认领 `Actor`、重连与能力发现；In 负责把操作安全、无歧义地送进游戏；Out 负责把局面、回执与事件无歧义地送回操作者。游戏自己的玩法规则（什么时候算暂停、推摇杆打不打断寻路、任务多久算超时、掉线后任务要不要继续跑）与状态字段、推帧节奏，全部留给游戏自己决定；协议只管消息语义与信封。
> 多人抢控同一个角色（人机共驾）见独立可选扩展：[`in-copilot-ext.zh-CN.md`](../spec/in-copilot-ext.zh-CN.md)（未来方向，暂缓实现，见附录 B）。

## 总览与边界

| 层 | 职责 | 本文章节 |
|---|---|---|
| Session | 握手、`actor` 注册/凭据、能力广告、`limits`、重连顶号、`leave` | 第 1 章 |
| In | 三原语 `act` / `signal` / `goal.*`、暴露门控、去重、`strict_seq`、断连归零 | 第 2 章 |
| Out | 帧信封（`exposed` name/deadline）、`ack`、`goal_event`、`warn`；槽位占用随 Co-Pilot ext | 第 3 章 |

阅读顺序即连接生命周期：先 Session 连上并拿到 `action_defs` 与接缝状态，再按 In 发操作、按 Out 收帧与回执。`ack` 归 Out，Session 不定义回执。

## 目录

- 第 1 章 Session 层（怎么连上、认领与重连）
  - 1.1 先记住 5 条最基本的约定
  - 1.2 核心消息（`join` / `joined` / `sync` / `leave` / `error`）
  - 1.3 `token` 规格与重连规则
  - 1.4 Session 错误码速查表
- 第 2 章 In 方向（怎么给游戏发操作）
  - 2.1 先记住 3 条最基本的约定
  - 2.2 三原语（`act` / `signal` / `goal.*`）
  - 2.3 内置的 4 道兜底保险
  - 2.4 速查表
- 第 3 章 Out 方向（游戏怎么把局面告诉你）
  - 3.1 先记住 3 条最基本的约定
  - 3.2 状态帧 `frame`
  - 3.3 回执 `ack`
  - 3.4 长任务事件 `goal_event`
  - 3.5 限频告警 `warn`
  - 3.6 槽位占用 `slot`（Co-Pilot 扩展，Core 不发）
  - 3.7 速查表
- 附录 A 来源与 `c848e6d` 差异
- 附录 B 实现状态与未来方向

---

## 1. Session 层（怎么连上、认领与重连）

负责“连上游戏、认领 `Actor`、一次性拿到动作字典、闪断重连顶号与能力发现”。

### 1.1 先记住 5 条最基本的约定

- **传输层零新增，安全要求自带**：控制面跑在标准 WebSocket（JSON 文本帧）上，天然保证消息边界与可靠有序。服务端**必须**默认只监听回环地址（`127.0.0.1`/`::1`），不得默认绑定 `0.0.0.0`；校验非回环 `Origin`；跨网暴露必须显式开启且使用 `wss://`。
- **原生 Ping/Pong 保活，给数字**：不造应用层 `ping`/`pong` JSON 消息。服务端每 **15 秒**发一次 WebSocket Ping，**10 秒**内未收到 Pong 即判定**真实掉线**，触发 §2.3.4 的“归零 `signal` + 通知游戏（不强杀 `goal`）”。连接正常关闭同理。
- **内部代次不上协议线**：`token` 是重连顶号的唯一钥匙；服务端收到有效 `token` 时在内部把对应 `Actor` 的连接代次号加一，客户端不需要感知或传递代次号。
- **静态字典只发一次，动态局面随帧走**：动作配置 `action_defs` 在握手成功时一次性下发；此刻能按什么由 §3.2 帧的 `exposed` 按 `Actor` 动态暴露。`joined` 同时带齐接缝三字段（`current_seq`、初始 `exposed`、运行中 `goal` 列表），加入即可动，不等首帧猜。
- **版本只带主版本**：`v` 是主版本字符串（如 `"2"`）。同主版本内只许 additive 演进（加可选字段、加新消息类型、加新错误码），未知字段一律忽略；未知 `type` 分方向——客户端忽略服务端未知消息，服务端对客户端未知 `type` 报 `malformed`；破坏性变更升主版本。功能差异不靠次版本号，靠 `capabilities` 广告发现（§1.2）。服务端不支持客户端主版本时报 `version_mismatch` 并关连接；`joined.v` 回服务端主版本，不存在“协商出次版本”。

---

### 1.2 核心消息（2 条握手 + 1 条按需同步 + 1 条主动离开）

#### 消息一：`join`（客 → 服：建连认领或重连顶号）

建立 WebSocket 连接后的第一条消息必须是 `join`（未完成握手前收到的其他消息一律拒收并关闭连接）。支持**单连简写**和**多路复用网关**两种写法：

```json
// 1. 首次加入（单 AI / 单手柄）
{ "type": "join", "v": "2", "client_info": { "name": "Agent-Alpha", "version": "1.0" } }

// 2. 闪断重连顶号（带上上次拿到的 token）
{ "type": "join", "v": "2", "token": "tok_9f8e7d6c5b4a39281706f5e4d3c2b1a0" }

// 3. 多路复用网关（一次申请 2 个新 Actor，或带多个 token 批量重连）
{ "type": "join", "v": "2", "count": 2 }
{ "type": "join", "v": "2", "tokens": ["tok_9f8e7d6c5b4a39281706f5e4d3c2b1a0", "tok_0123456789abcdeffedcba9876543210"] }
```

- **必填**：`type` (`"join"`)、`v`（主版本字符串）。
- **可选**：
  - `client_info`（`{name, version}`，人类可读的客户端标识，仅用于日志/界面展示）。
  - `token`（字符串，单 `Actor` 重连顶号凭证）。
  - `tokens`（非空字符串数组，网关批量重连顶号凭证；数组内重复 `token` 报 `malformed`）。
  - `count`（正整数，默认 `1`，网关一次申请多个新 `Actor`；上限见 `joined.limits.max_actors_per_join`，超限报 `room_full`）。
  - `extensions`（字符串数组，客户端希望启用的扩展名，如 `["copilot"]`；服务端是否启用以 `joined.capabilities` 广告为准，未启用不报错，客户端自行决定继续还是断开）。
- **互斥约束**：`token`、`tokens`、`count` 三者不可同时混传，否则报 `malformed`；都不传等价于新申请 1 个 `Actor`。
- **未知字段忽略**；`malformed` 只管缺必填、类型错误与互斥混传。握手完成后再发 `join` 报 `malformed`（运行期错误，不关连接，见 §1.2 末）。

---

#### 消息二：`joined`（服 → 客：认领成功 + 下发静态信息与接缝状态）

无论客户端申请了 1 个还是多个 `Actor`，服务端统一通过 **`actors` 数组**返回，避免客户端写两套解析逻辑：

```json
{
  "type": "joined",
  "v": "2",
  "session_id": "ses_9f8e7d6c5b4a3928",
  "game": { "name": "my-rpg", "version": "0.3.1" },
  "current_seq": 1042,
  "actors": [
    {
      "actor": "ai_1",
      "token": "tok_9f8e7d6c5b4a39281706f5e4d3c2b1a0",
      "exposed": { "name": "combat", "actions": ["combat.attack", "locomotion.move"] },
      "goals": [ { "goal_id": "g_01", "action": "locomotion.move_to", "status": "running", "progress": 0.4 } ],
      "finished_goals": [ { "goal_id": "g_00", "action": "locomotion.move_to", "status": "failed", "reason": "path_blocked" } ]
    }
  ],
  "action_defs": {
    "locomotion.move":    { "kind": "signal", "mode": "state", "value_type": "vec2", "default": [0.0, 0.0], "max_ttl_ms": 5000 },
    "camera.look_delta":  { "kind": "signal", "mode": "delta", "value_type": "vec2" },
    "combat.attack":      { "kind": "act" },
    "locomotion.move_to": { "kind": "goal" }
  },
  "capabilities": { "copilot": false },
  "limits": { "max_message_size": 1048576, "max_actors_per_join": 8 }
}
```

- **必填**：
  - `type` (`"joined"`)、`v`（服务端主版本）。
  - `session_id`（字符串，服务端本次游戏进程/对局宿主的唯一标识，**游戏重启后必变**）。
  - `game`（`{name, version}`，服务端游戏标识，日志与兼容判断用）。
  - `current_seq`（整数，当前已发布帧号）：`strict_seq` 客户端第一招的 `state_seq` 就填它，不用猜、不用等首帧。
  - `actors`（非空数组，每项包含 `actor`、`token`、初始 `exposed`、运行中 `goals` 列表、去重窗口内已终态 `finished_goals` 列表；单连客户端数组长度为 1 时，后续 In 消息可省略 `actor` 字段）。`exposed` 格式同 §3.2 帧；`goals` 每项 `{goal_id, action, status: "running", progress?}`，无运行中任务时为空数组；`finished_goals` 每项 `{goal_id, action, status, reason?}`（`status` 为终态），无已终态任务时为空数组。闪断重连靠 `goals` 接管正在跑的任务、靠 `finished_goals` 判定断线期间结单的任务（判定规则见 §3.4），不靠口头承诺。
  - `action_defs`（动作字典，键为动作名，值字段见下方映射表）。
  - `capabilities`（**服务端广告**：扩展名 → 是否已为本会话启用。客户端查了再用；不在表里或为 `false` 即未启用，不得假设存在。当前仅 `copilot` 一个已定义扩展名，未定规范的扩展不预占名）。
  - `limits`：`max_message_size`（单条消息字节上限，超限报 `message_too_large` 并关连接）、`max_actors_per_join`（单次 `join` 申请 `Actor` 上限）。跨网 `wss` 时这是防批量占槽的闸，`count` 上限写在这里，不只靠 `room_full` 兜底。
- `joined` 之后服务端立即推一帧 Out 首帧（状态快照，格式见 §3.2）。

##### `action_defs` 线格式 → 内核字段映射（写死）

线格式共 6 项，前 5 项与 §2.4 速查表一致，第 6 项 `value_type` 为 `signal` 的校验提示：

| 线格式字段 | 内核 `ActionDef` 字段 | 说明 |
|---|---|---|
| （字典键） | `name` | 动作名 |
| `kind` | `kind` | `"act"` \| `"signal"` \| `"goal"`，必填 |
| `mode` | `mode` | 仅 `signal` 必填 |
| `default` | `default_value` | `signal` 归零默认值；缺省时按 `value_type` 推导（`bool`→`false`、`vec2`→`[0,0]`、`vec3`→`[0,0,0]`、`number` 或未声明→`0`） |
| `max_ttl_ms` | `max_ttl_ms` | 默认 `5000` |
| `strict_seq` | `strict_seq` | 默认 `false` |
| `value_type` | `value_type` | 可选，`"number"` \| `"bool"` \| `"vec2"` \| `"vec3"`；声明后服务端按类型校验 `signal.value`，未声明时只校验协议原语类型（布尔/有限数/有限数数组） |

---

#### 消息三：`sync`（客 → 服，按需拉取当前快照）

刚连上、闪断重连，或客户端想主动核对当前画面时发送；服务端向对应 `Actor` 推一帧当前最新状态帧（§3.2 `frame` 格式，**不推进 `current_seq`**，帧的 `seq` 即当前帧号）：

```json
{ "type": "sync" }
// 多路复用连接可指定单个 actor；省略则同步本连接下全部 actor
{ "type": "sync", "actor": "ai_1" }
```

指定了不属于本连接的 `actor` 时回运行期 `error`（`actor_unauthorized`），不关连接、不推帧。

---

#### 消息四：`leave`（客 → 服，主动释放 `Actor`）

客户端不再需要某个 `Actor` 时主动释放槽位，避免只进不出占满房间：

```json
{ "type": "leave" }
// 多路复用连接指定要释放的 actor；省略则释放本连接下全部 actor
{ "type": "leave", "actor": "ai_1" }
```

- 服务端收到后：该 `actor` 的 `signal` 立刻归零、通知游戏（运行中 `goal` 继续/暂停/取消由游戏决定，同真实掉线语义）、释放槽位、对应 `token` 立即失效（之后带该 `token` 重连报 `actor_unauthorized`）。连接本身不断开，网关连接上其他 `actor` 不受影响。
- 指定不属于本连接的 `actor` 回运行期 `error`（`actor_unauthorized`），不关连接。
- `token` 不设过期（§1.3），槽位释放路径只有两条：`leave` 与游戏重启。丢了 `token` 又没 `leave` 的客户端会一直占槽至游戏重启，`room_full` 兜底保留——客户端应在正常退出时发 `leave`。

---

#### 错误：`error`（服 → 客）

```json
{ "type": "error", "code": "version_mismatch", "message": "Server supports v2, got v1" }
```

- **握手期**（`join` 校验不通过）：返回一条 `error` 后直接关闭 WebSocket 连接。
- **运行期**（重复 `join`、`sync` 越权等）：返回 `error`，不关连接。
- **鉴权限频**：防在线枚举 `token`，但本机所有客户端来源都是 `127.0.0.1`，按来源拒连会误锁同机其他客户端。故分开：**回环来源只延迟不拒连**——握手鉴权失败（`actor_unauthorized`）时延迟 1 秒再回 `error` 关连接，不做来源级封禁；**非回环来源**同一来源 1 分钟内失败达 5 次后拒绝其新连接 60 秒。`token` ≥128 bit（§1.3）下在线枚举本不可行，限频只是纵深防御。

---

### 1.3 `token` 规格与重连的 4 条规则

- **规格**：服务端生成，**≥128 bit 密码学随机**，格式 `tok_` + 至少 32 位十六进制。短示例（如 6 位十六进制）可枚举顶号，禁止照抄实现。`token` 不设过期时间，对局生命周期即边界；游戏重启后全部失效。
- **不轮换（第一阶段）**：顶号重连后 `joined.actors[].token` 返回同一 `token`，旧凭证持续有效。理由：轮换时新 `token` 只在 `joined` 里下发一次，`joined` 在路上丢失客户端就只剩失效的旧凭证，`Actor` 永久丢失且无恢复路径；被截获凭证反复顶号的风险在回环默认 + `wss` 跨网下可接受。将来若要轮换，前置条件是旧 `token` 保留有效至新 `token` 首次被成功使用，之后才失效。
1. **用 `session_id` 一眼区分“闪断重连”还是“游戏重启”**
   - 客户端记住上次 `joined.session_id`。
   - 重连成功后如果 **`session_id` 相同**：游戏进程没重启，只是网络闪断；按 `joined.actors[].goals` 接管运行中任务，按 `finished_goals` 判定断线期间结单的任务，去重窗口延续。
   - 如果 **`session_id` 变了**：游戏已重启，客户端清空本地旧状态缓存与 `goal_id` 历史，按全新对局重新开始。
2. **顶号按单个 `Actor` 生效，不误伤同连接队友**
   - 携带有效 `token` 重连时，服务端仅将对应 `actor` 的绑定切到新连接，并立即使旧连接上该 `actor` 失效（旧连接再为该 `actor` 发包报 `actor_unauthorized`，旧连接迟到的断连通知直接忽略）。
   - 旧连接是复用多个 `Actor` 的网关连接时，其他未被顶号的 `Actor` 继续正常工作。
3. **重连令牌失效的降级处理**
   - 游戏重启导致旧 `token` 失效时，服务端对带旧 `token` 的 `join` 返回 `error`（`code: "actor_unauthorized"`）并关连接；客户端丢弃旧 `token`，不带 `token` 重新 `join` 申请新 `Actor`。

---

### 1.4 速查表：Session 错误码

统一小写 `snake_case`，通过 `error.code` 返回。错误码归属登记表见 §3.7。

| 错误码 | 含义 | 客户端建议动作 |
|---|---|---|
| `version_mismatch` | 客户端与服务端主版本不兼容 | 提示升级或切换协议版本 |
| `malformed` | 缺必填字段、首包不是 `join`、互斥参数混传、`tokens` 重复、客户端未知 `type` | 修正消息格式 |
| `actor_unauthorized` | 重连 `token` 无效/已失效（含已 `leave`），或 `sync`/`leave` 指定越权 `actor` | 丢弃旧 `token` 重新 `join`；`sync`/`leave` 时核对 `actor` |
| `room_full` | 无可用 `Actor` 槽位，或 `count` 超 `max_actors_per_join` | 稍后重试 |
| `message_too_large` | 单条消息超 `limits.max_message_size` | 缩小消息后重连 |
| `internal_error` | 服务端内部异常 | 记录日志并退避重试 |

> 已删除 `capability_unsupported`：能力改为服务端广告后没有触发条件——未启用的扩展客户端查 `capabilities` 即知，不需要错误码。客户端在 `join.extensions` 请求了未启用扩展，服务端不报错，以广告为准。

---

## 2. In 方向（怎么给游戏发操作）

只管“怎么把操作安全、无歧义地送进游戏”。

### 2.1 先记住 3 条最基本的约定

- **只以 `Actor`（操作者）为唯一主体**：核心版里，每个 `Actor`（AI、手柄或无障碍设备）独立发操作、独立拥有自己的暴露控件清单和去重窗口。单人单角色直接用；RTS/小队这类一人控多单位的游戏，点控（`act`）和长任务（`goal`）直接把单位编号放进 `params` 即可，`signal` 面向高频连续轴/全局状态而不带 `params`（如需按单位区分连续控制，拆成独立 `action` 或走 `goal`；多人抢控同一对象见 `Co-Pilot` 扩展）。
- **收到就立刻生效**：所有指令在下一个游戏逻辑帧（tick）直接生效，不做延迟排程。按键防抖、摇杆死区这些外设细节，留在手柄适配层或游戏原生输入层处理。
- **只用一种时间（现实单调毫秒 `_ms`）**：协议里没有复杂的仿真时钟，时间只用来算两件事——“按住的操作多久没续命就自动松手”和“最近处理过的请求编号与任务编号保留多久”（实现层默认取系统单调时钟，绝不冻结为常量）。

---

### 2.2 你能给游戏发哪 3 种操作？（三原语）

所有消息都可以带上可选的 **`actor`** 字段：如果一条连接只控 1 个操作者，可以省略不写；如果一条网关连接复用了多个操作者，必须写明 `actor`（未注册、越权或该 `actor` 已被顶号，一律拒收并报 `actor_unauthorized`）。

#### 原语一：`act`（按一下）
适合点一次就完事的操作，比如跳跃、开火、吃药、回合制走一格。

```json
{ "type": "act", "id": "r_01", "action": "combat.attack", "params": { "target_id": "enemy_2" }, "state_seq": 1042 }
```

- 必填：`type` (`"act"`)、`id`（请求编号，用于防重发）、`action`（动作名）。
- 可选：`params`（参数对象，无参可省）、`state_seq`（发指令时看到的画面帧号）。

#### 原语二：`signal`（按着不放 / 推摇杆 / 甩鼠标）
适合高频、连续的输入，**不需要每发一个包都回执**，也不带 `params`。它在动作配置里固定分两种模式（发消息时不用传 `mode`）：

1. **`state`（状态型：按着不放 / 推摇杆）**  
   发一次就保持这个值，同一 tick 内后发覆盖先发；直到倒计时 **`ttl_ms`** 到点，或者显式发 **`ttl_ms <= 0`** 撤销。到点或撤销后自动归零复位（按配置里的 `default` 归零），防止卡顿或程序崩溃导致角色一直撞墙。超过 `max_ttl_ms` 会被静默截断到上限；显式撤销（`ttl_ms <= 0`）时 **`value` 可省略**（填了也忽略，统一按 `default` 归零）。
2. **`delta`（增量型：甩鼠标转视角）**  
   表示“这次多转了多少”，用完即丢、不存状态，必须走可靠有序通道；**禁止携带 `ttl_ms`**（带了报 `invalid_params`）。同一 tick 内收到的多条 `delta` **必须全量保留（按序交付或累加），严禁覆盖**。

```json
// 推着摇杆往前走（0.2 秒内没续发就自动停下）
{ "type": "signal", "action": "locomotion.move", "value": [0.0, 1.0], "ttl_ms": 200 }

// 显式松手（value 可省略，直接按 default 归零）
{ "type": "signal", "action": "combat.charge_bow", "ttl_ms": 0 }

// 甩一下鼠标转视角（用完即丢，同 tick 多条全量保留）
{ "type": "signal", "action": "camera.look_delta", "value": [12.5, -3.0] }
```

- 必填：`type` (`"signal"`)、`action`；`state` 模式另必填 `ttl_ms`；除 `ttl_ms <= 0` 显式松手外必填 `value`（数字、数字数组或布尔值）。
- 如果发了不存在的 `action`、数值类型不对、或者传了 `NaN`/`Infinity`，直接丢弃并通过 §3.5 限频告警。

#### 原语三：`goal.*`（派一个要跑一阵子的长活）
适合一帧干不完、需要持续跑并观察进度的任务，比如“自动寻路去门口”“持续采集”。只保留两个指令：**开始（`goal.start`）** 和 **取消（`goal.cancel`）**。

```json
{ "type": "goal.start", "id": "r_02", "goal_id": "g_01", "action": "locomotion.move_to", "params": { "x": 12.5 } }
{ "type": "goal.cancel", "id": "r_03", "goal_id": "g_01" }
```

- `goal.start`：必填 `id`、`goal_id`（任务实例名，与 `actor` 组成主键）、`action`；可选 `params`、`state_seq`。
- `goal.cancel`：必填 `id`、`goal_id`（不带也不检查 `state_seq`）。对不存在或已结束的任务重复发取消，直接幂等返回 `noop` 或当前终态（含 `reason`），不报错；取消的 `ack` 带 `goal_id` 与 `goal_status`（终态带 `reason`，格式见 §2.3.3）；`goal.cancel` 不受暴露门控（见 §2.3.1 例外）；其中 **`noop` 不写入去重缓存**，避免乱序或重试毒化后续真正的取消。
- **谁决定任务何时结束或被打断？游戏自己。**  
  任务共有 3 种终态：**`succeeded`**（完成）、**`failed`**（失败）、**`cancelled`**（取消）。寻路走到了、路被堵死了、卡墙角超时了、角色死亡、玩家推摇杆打断了寻路、或者掉线后要不要停下——全部由游戏自己的逻辑决定并给任务结单（失败或游戏主动取消时，可附带任意小写 `snake_case` 业务原因，如 `path_blocked`、`timeout`、`interrupted_by_move`）。

---

### 2.3 内置的 4 道兜底保险（Core 全部自带）

游戏端把收到的指令、连接变化、控件列表变化和任务结单放入**同一个统一 FIFO 队列**，在游戏主线程每个 tick 里**严格按到达顺序**消费（`strict_seq` 校验用当前 `current_seq`；`current_seq` 不随 tick 自动推进，只在决策局面变化时由游戏推进，见 §2.3.3），遵守以下 4 条规则：

1. **只认当前暴露的控件（默认 fail-closed，唯一例外 `goal.cancel`）**
   - 游戏（§3）按 **`Actor`** 维度暴露当前可操作的语义动作清单（前端如何画给人类 UX 或折叠省 Token 给 AI AX 完全解耦）；**未发布前默认空集（fail-closed）**，不在该 `Actor` 当前清单里的动作，一律拒收（`not_controllable`）或静默丢弃。**唯一例外：`goal.cancel` 不受暴露门控**——暂停、对话等模态局面收缩暴露清单时，操作者仍能取消自己运行中的任务，停止权不该被模态夺走（`signal` 归零另有 `ttl_ms` 到点与断连兜底，不在此例外内）。
   - 一旦某个 `state` 信号的控件下线了（比如进了暂停菜单或过场动画），内核**自动把它归零复位**，恢复操作时绝不会突然自己接着跑；但控件下线**绝不自动取消**正在运行的 `goal`（继续、暂停或取消由游戏自己决定）。
2. **网卡重发不会执行两遍（纯 ID 去重）**
   - 按 `actor` 记住最近通过协议校验并交付游戏执行的请求 `id`（建议保留最近 60 秒或 1000 条）。**协议层拒收**（如 `not_controllable`、`seq_stale`）和无副作用的 **`noop`** 不记入缓存；**已交付游戏执行**的请求即使游戏业务层判定失败（如蓝量不够、技能冷却中），也记入去重缓存，防止网卡重发在片刻后意外补发。
   - 同一个 `id` 重发进来，直接返回上次的结果、不再重复执行；**例外是 `goal.start` 重发（同 `id` 且同 `goal_id`）：一律返回该任务最新状态**——运行中即使已超过 60 秒去重窗口也返回 `running`（绝不误报 `id_conflict`），去重窗口内已终态则返回终态与 `reason`，不原样重放当初的 `running` 回执（断线期间结单的任务靠这条与 `joined` 的已终态列表判定，见 §2.3.3、§3.4 与 §1.2）。
   - **`id` 与 `goal_id` 在同一 `session_id` 内对该 `actor` 不得重复用于不同请求/任务**：去重只认编号，客户端进程重启后若编号从头开始（如又从 `r_01` 发起），新指令会被判为重发、返回旧结果而静默不执行。建议编号带随机前缀（如进程启动时生成的随机段 `r_a3f9_01`、`g_a3f9_01`），或持久化计数器跨重启延续。
   - 每个任务实例必须使用新的 `goal_id`：在同一 `actor` 的去重窗口内，对运行中或刚结束的 `goal_id` 换新 `id` 再次 `goal.start` 一律拒收报 `id_conflict`，防止迟到的取消包误杀新任务。
3. **回合制防出“过时招”（`strict_seq` 开关）**
   - 游戏维护单调递增、切关不归零的决策帧号 `current_seq`。**`current_seq` 只在决策局面变化时推进**（换回合、换阶段、弹窗出现/消失、暴露清单变化等，由游戏决定何时推进），不随 tick 自动加一；推进时必须推帧（见 §2.3.2）。这样慢思考（LLM 思考数秒）不会因 tick 流逝必然 `seq_stale`——局面没变，旧决策仍然有效；局面变了，旧招才作废。
   - 动作默认不查帧号（适合实时动作游戏）；如果某个动作开启了 `strict_seq: true`（适合回合制、棋牌、慢思考决策），`act` 和 `goal.start` 必须携带 `state_seq` 且严格等于当前 `current_seq`，否则拒收报 `seq_stale`（`goal.cancel` 不查帧号）。客户端的 `state_seq` 取最近一帧的 `seq` 或 `joined.current_seq`。
   - 实现注记：参考内核现为每 tick 自动推进 `current_seq`，须随本条改——tick 不再自动 `+= 1`，改由游戏显式推进（如 `advance_seq` 或等价接口，推进与推帧联动）。代码另行，本文先行。
4. **掉线自动松手，闪断重连按 `Actor` 单调代次接管**
   - 每个 **`Actor`** 维护一个**跨连接单调递增的代次号**（`actor_gen`，由服务端握手层在有效 `token` 重连时严格递增，不上协议线）。
   - **闪断重连顶号**：只有代次严格大于当前值（`new_gen > current_gen`）的连接才能接管该 `actor`（低代次或重复代次注册直接忽略）；接管后无缝延续当前任务和信号，旧连接上该 `actor` 的绑定立刻失效（再发包报 `actor_unauthorized`），但不误伤同一条复用连接上的其他 `actor`；旧连接迟到的断连通知直接忽略。
   - **真实掉线**：确认该 `actor` 的当前连接真实断开了，立刻把它按住的所有 `signal` 归零（绝不影响其他在线角色），并将断连事件通知游戏——正在跑的 `goal` 是继续跑完、暂停还是取消，由游戏自己决定。

---

### 2.4 速查表

#### 动作配置（`action_defs`）—— 只要配这 5 项

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `kind` | `"act"` \| `"signal"` \| `"goal"` | *(必填)* | 对应三原语 |
| `mode` | `"state"` \| `"delta"` | *(仅 `signal` 必填)* | 状态型（带倒计时）或增量型（用完即丢） |
| `default` | `num \| num[] \| bool` | `0` / `false` / 全零 | `signal` 归零复位时的默认值 |
| `max_ttl_ms` | `int` | `5000` | `state` 信号倒计时上限（毫秒），超限静默截断 |
| `strict_seq` | `bool` | `false` | 是否强制要求 `act`/`goal.start` 满足 `state_seq == current_seq`（回合制开启） |

#### 原因码（统一小写 `snake_case`，由 §3 封装返回）

- **请求拒绝 / 幂等码**：`malformed`（缺必填，或客户端发来未知 `type`——服务端报 `malformed`；反方向客户端收到服务端未知 `type` 一律忽略，见 §2.3.1 与 §1.1）· `actor_unauthorized`（未注册/越权/已被顶号）· `id_conflict`（去重窗口内复用 `goal_id`）· `unknown_action`（未注册动作）· `invalid_params`（参数或数值非法、`delta` 带了 `ttl_ms`）· `not_controllable`（当前未暴露该控件）· `seq_stale`（开启 `strict_seq` 时帧号缺失或过期）· `noop`（取消不存在的任务）。
- **`Goal` 终态原因**：协议不设保留字；自然完成可省略 `reason`，游戏侧主动取消或判失败时可填任意小写 `snake_case` 业务原因。

---

## 3. Out 方向（游戏怎么把局面告诉你）

只管“局面、回执与事件怎么无歧义地送回操作者”；游戏状态里放什么字段、多久推一帧，由游戏自己决定，协议只管信封。

### 3.1 先记住 3 条最基本的约定

- **帧是主干，事件只补帧答不了的**：状态帧（`frame`）告诉你“现在什么样”；`ack` 告诉你“我刚才那招怎么样了”；`goal_event` 告诉你“长任务为什么结束了”；`warn` 告诉你“你发的连续信号被丢了多少”。没有第五种消息——模态打断（弹窗、过场、回合切换）不靠专用事件，靠帧里暴露清单收缩并带局面名（见 §3.2），游戏有事找你时你自然停手，还知道为什么停。
- **按 `Actor` 分开推**：每个 `Actor` 有自己的暴露清单和视角，帧和事件都带 `actor`。单连单 `Actor` 的客户端可以忽略该字段；网关复用多 `Actor` 时靠它分发。
- **未知字段一律忽略，未知 `type` 分方向**：同主版本内只许 additive 演进（加可选字段、加新事件类型）。客户端收到服务端不认识的字段或 `type` 直接跳过，不报错、不断连；服务端收到客户端未知 `type` 报 `malformed`（见 §2.4、§1.1）——客户端发错消息要让它知道，服务端加新事件不能打断旧客户端。

---

### 3.2 状态帧 `frame`（主干）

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

- **必填**：`type` (`"frame"`)、`actor`、`seq`（推帧时的 `current_seq`，单调不减、切关不归零；只在决策局面变化时推进，见 §2.3.3，未推进时连续帧 `seq` 相同合法）、`exposed`、`state`。
- **`exposed`（当前暴露清单）**：
  - `name`（必填，游戏自定义小写 `snake_case`）：当前局面名，如 `combat`、`dialog_choice`、`loading`、`enemy_turn`。暴露收缩时靠它分清“弹窗要决策 / 加载要等 / 对方回合要等”，不需要额外的打断事件。
  - `actions`（必填，字符串数组）：此刻合法的动作名，必须是 `action_defs` 的子集。不在清单里的动作按 §2.3.1 拒收（`not_controllable`）或丢弃；未发布前默认空集（fail-closed）。
  - `deadline_ms`（可选，正整数）：限时局面距截止的剩余毫秒（推帧时计算，客户端以收到时刻起算，仅供决策参考，不是硬保证）。无限时不带。
- **`state`（游戏自定义对象）**：协议不规定字段。纪律只有一条——**只放决策需要的字段**。帧推得勤，肥一分就贵一分：曾有实机帧里一个装饰性列表占了 70% 体积。坐标、血量、敌人列表这类决策输入放；渲染细节、恒定不变的静态数据（已在 `action_defs` 下发）、能从已有字段推导的冗余量，不放。
- **`goals`（可选）**：该 `Actor` 运行中的长任务列表，每项 `{goal_id, action, status: "running", progress?}`。带不带由游戏决定；但终态事件（§3.4）无论如何必发，不靠帧兜底。
- **推帧节奏**：`current_seq` 只在决策局面变化时推进（§2.3.3），**推进必须推帧**，客户端靠新帧的 `seq` 出下一招；局面不变时推帧可降频或按变化推，`seq` 不变或跳号均合法，客户端只比较大小、不假设连续。**暴露清单变化（`name`/`actions`/`deadline_ms` 任一变化）即决策局面变化：必须推进 `current_seq` 并立即推帧**，不受降频影响——否则客户端不知道控件已经下线，还按旧清单出招。慢思考客户端在局面不变期间出招不会 `seq_stale`，这正是 `strict_seq` 能用于回合制与 LLM 场景的前提。
- **首帧**：`joined` 之后服务端**必须立即推一帧**（当前 `seq`、当前 `exposed`、状态快照，不推进 `current_seq`），客户端加入即可决策，不等下一个 tick。`sync` 的响应也是这样一帧（见 §1.2）。

---

### 3.3 回执 `ack`（你那招怎么样了）

`act` 与 `goal.*` 每请求**恰好一条** `ack`，在 tick 消费该请求时产生：

```json
{ "type": "ack", "actor": "ai_1", "id": "r_01", "ok": true }
{ "type": "ack", "actor": "ai_1", "id": "r_02", "ok": false, "code": "not_enough_mana" }
{ "type": "ack", "actor": "ai_1", "id": "r_03", "ok": true, "goal_id": "g_01", "goal_status": "running" }
```

- **必填**：`type` (`"ack"`)、`actor`、`id`（原请求编号）、`ok`。
- **`ok: false` 时必带 `code`**（小写 `snake_case`）：协议层拒收用 §2.4 的原因码（`malformed`、`actor_unauthorized`、`id_conflict`、`unknown_action`、`invalid_params`、`not_controllable`、`seq_stale`）；**业务失败由游戏在同一条 `ack` 里写回业务码**（如 `not_enough_mana`、技能冷却中）——不许先回 `ok: true` 再让客户端从帧里猜。游戏在 tick 内同步判定不了的异步结果不补发第二条 `ack`，走帧或 `goal_event`。
- **`goal.start` 与 `goal.cancel` 的 `ack` 另带 `goal_id` 与 `goal_status`**（`running` 或终态，终态时带 `reason`）；`goal.cancel` 取消已结束任务回其终态与 `reason`，取消不存在的任务回 `ok: true, code: "noop"`（幂等，不报错，此时无 `goal_status`）。
- **去重重放**：同 `id` 重发返回上次那条 `ack` 原样（包括业务失败的），不重复执行。**例外：`goal.start` 重发（同 `id` 且同 `goal_id`）一律返回任务最新状态**——运行中回 `running`，去重窗口内已终态回终态与 `reason`，不原样重放当初的 `running` 回执（否则断线期间结单的任务永远判断不出来）。协议层拒收与 `noop` 不入去重缓存，规则见 §2.3.2。
- `signal` **没有 `ack`**（高频连续输入逐包回执既费带宽也无意义），被丢弃时走 `warn`（§3.5）。

---

### 3.4 长任务事件 `goal_event`（为什么结束了）

```json
{ "type": "goal_event", "actor": "ai_1", "goal_id": "g_01", "status": "failed", "reason": "path_blocked" }
{ "type": "goal_event", "actor": "ai_1", "goal_id": "g_01", "status": "running", "progress": 0.4 }
```

- **终态必发**：任务进入 `succeeded` / `failed` / `cancelled` 任一终态时，服务端必须发一条 `goal_event`（`status` 为终态，失败或游戏主动取消时带 `reason` 业务码）。**进度条不能替代终态事件**：进度停滞或归零分不清是被打断、超时、被取消还是自己取消的，四种后续完全不同。
- **进度可选**：`status: "running"` 的进度事件游戏想发才发，`progress` 为 0–1 数字；也可以只在帧的 `goals` 里带进度。两者都不发也合法，客户端只等终态。
- 终态事件只发给任务所属 `actor` 的当前连接，不补发历史事件。**断线期间结单的任务靠 `joined` 判定**：`joined.actors[]` 同时带运行中 `goals` 与去重窗口内已终态 `finished_goals`（每项 `{goal_id, action, status, reason?}`，见 §1.2）。判定：`goal_id` 在 `finished_goals` 里即已终态（状态与原因俱全）；在 `goals` 里即仍在跑；两边都没有且 `session_id` 已变即随游戏重启作废；两边都没有且 `session_id` 未变即已超出保留窗口，按未知处理（需要确切结果的任务应在窗口内重连核对）。重发原 `goal.start` 亦返回最新状态（§3.3），两条路互为备份。

---

### 3.5 限频告警 `warn`（你的连续信号被丢了）

`signal` 非法（不存在的 `action`、数值类型不对、`NaN`/`Infinity`、未暴露）时静默丢弃，但不能让操作者永远蒙在鼓里：

```json
{ "type": "warn", "actor": "ai_1", "action": "locomotion.move", "code": "invalid_params", "count": 37 }
```

- 同 `(actor, action, code)` 在 **1000ms 窗口内合并计数**，窗口结束发一条汇总，`count` 为窗口内丢弃条数。`code` 用 §2.4 原因码（`unknown_action`、`invalid_params`、`not_controllable`、`actor_unauthorized`、`malformed`）。
- `warn` 是诊断信号不是控制信号：客户端收到后应修正发包（查 `action_defs` 与当前 `exposed`），服务端不因 `warn` 断连或降级。

---

### 3.6 槽位占用 `slot`（Co-Pilot 扩展，Core 不发）

多人抢控同一角色时，channel 的控制权易主才发一条，不逐 tick 广播：

```json
{ "type": "slot", "channel": "vehicle.steer", "owner_actor": "human_1", "priority": 10 }
```

- `owner_actor: null` 表示无主。Core 单 `Actor` 场景永不发送本消息，字段先占位，语义随 Co-Pilot 扩展（未来方向）一并定义。

---

### 3.7 速查表

#### 消息一览（服 → 客）

| `type` | 何时发 | 必填字段 |
|---|---|---|
| `frame` | 按游戏节奏；`current_seq` 推进（含暴露清单变化）时必须立即一帧；`joined` 后与 `sync` 时立即一帧 | `actor`、`seq`、`exposed{name,actions}`、`state` |
| `ack` | 每条 `act`/`goal.*` 恰一条，tick 消费时 | `actor`、`id`、`ok`（失败带 `code`） |
| `goal_event` | 终态必发；进度可选 | `actor`、`goal_id`、`status` |
| `warn` | 非法 `signal` 丢弃的 1000ms 汇总 | `actor`、`action`、`code`、`count` |
| `slot` | 仅 Co-Pilot 扩展，控制权易主时 | `channel`、`owner_actor`、`priority` |
| `joined` / `error` | 握手与错误，见 §1.2 | — |

#### 错误码归属（登记表，新码先登记再使用）

| 层 | 错误码 | 出现位置 |
|---|---|---|
| Session | `version_mismatch`、`room_full`、`message_too_large`、`internal_error` | `error.code` |
| Session / In 共用 | `malformed`、`actor_unauthorized` | `error.code`（握手/运行期）或 `ack.code`/`warn.code` |
| In | `id_conflict`、`unknown_action`、`invalid_params`、`not_controllable`、`seq_stale`、`noop` | `ack.code` / `warn.code` |
| 游戏业务 | 任意小写 `snake_case`（如 `not_enough_mana`、`path_blocked`） | `ack.code` / `goal_event.reason` |

#### 边界

- **In（第 2 章）**：消息语义——三原语、门控、去重、`strict_seq`。
- **Out（第 3 章）**：帧信封、`ack`/`goal_event`/`warn`/`slot` 的封装与发送时机。`ack` 归 Out，Session 不定义回执。
- **Session（第 1 章）**：握手、`actor` 注册/凭据、能力广告、`limits`。

#### ext（可选扩展，Core 不含）

观战 `thought`/`intent` 流、回放、增量帧（delta frame）、Co-Pilot 抢控（含 `slot` 语义）。扩展经 §1.2 的 `capabilities` 广告发现，未广告即未启用，客户端不得假设存在。

---

## 附录 A 来源与 `c848e6d` 差异

- In 部分以 `c848e6d` 版 `spec/in-protocol.zh-CN.md` 为底；Session 部分在 `c848e6d` 草案基础上落实 `token` 规格（不轮换）、`limits`、能力广告、主版本模型、接缝字段（含已终态 goal 列表）与 `leave`；Out 部分为 2027-01-01 起草并按评审修订的草案。`spec/` 下原件暂保留，清理另行决定。
- 与 `c848e6d` 的差异（2027-01-01 评审修订）：①版本号统一为主版本 `"2"`；②`current_seq` 改为只在决策局面变化时推进（§2.3.3），内核 tick 自动推进须随之改；③`goal.cancel` 不受暴露门控（§2.3.1 唯一例外）；④`id`/`goal_id` 同一 `session_id` 内不得重复（§2.3.2）；⑤未知 `type` 分工（服务端报 `malformed`，客户端忽略服务端未知消息）；⑥指向 `spec/` 的相对链接修正。

## 附录 B 实现状态与未来方向

### 内核待改（文档已先行，代码另行）

参考内核（`in_processor.py` 等）与现行统一文档不一致处，改代码时逐条清：

1. `current_seq` 改为只在决策局面变化时由游戏显式推进（tick 不再自动 `+= 1`），推进与推帧联动；暴露清单变化即推进并立即推帧。
2. `goal.cancel` 不受暴露门控（唯一例外）。
3. `joined.actors[]` 附带去重窗口内已终态 `finished_goals` 列表。
4. `leave` 消息：释放 actor 槽位、token 失效、signal 归零并通知游戏。
5. `goal.cancel` 的 ack 带 `goal_status`/`reason`；`goal.start` 重发返回最新状态（c848e6d 内核已是此行为，Out 封装时对齐）。

### Co-Pilot（未来方向，暂缓实现）

多人抢控同一角色的仲裁扩展，现 [`spec/in-copilot-ext.zh-CN.md`](../spec/in-copilot-ext.zh-CN.md)。已标未来方向：不进当前 Core、无实现无测试。重开时先清已知问题：

1. 同级锁死：同优先级先占者持续续约，后者 act 永远 `slot_busy`，无破平路径。
2. `state` 收到即 active：值等于默认值也续 hold，空闲发 0 锁死低优先级。
3. 存量复活：被压制信号写存量 + 无主补选，owner 松手后旧值无新包自动生效。
4. `delta` 仲裁与断连 owner 释放未定义。
5. `interrupted` 是 Core 三终态外的第四终态，Core ack 会出现未声明的值。
