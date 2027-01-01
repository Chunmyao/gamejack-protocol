# GameJack 核心协议规范：Session 层（怎么连上、认领与重连）

> 状态：v2 新构思修订草案（2027-01-01 修订并按评审再修，待 LIU 审）。三件套统一主版本，线版本 `v: "2"`。在 `c848e6d` 草案基础上落实：`token` 规格（不轮换）、`limits`、能力广告、主版本模型、接缝字段（含已终态 goal 列表）、`leave`。
> 定位：负责“连上游戏、认领 `Actor`、一次性拿到动作字典、闪断重连顶号与能力发现”。操控见 [`in-protocol.zh-CN.md`](in-protocol.zh-CN.md)，帧与回执见 [`out-protocol.zh-CN.md`](out-protocol.zh-CN.md)；`ack` 归 Out，本文不定义回执。

---

## 1. 先记住 5 条最基本的约定

- **传输层零新增，安全要求自带**：控制面跑在标准 WebSocket（JSON 文本帧）上，天然保证消息边界与可靠有序。服务端**必须**默认只监听回环地址（`127.0.0.1`/`::1`），不得默认绑定 `0.0.0.0`；校验非回环 `Origin`；跨网暴露必须显式开启且使用 `wss://`。
- **原生 Ping/Pong 保活，给数字**：不造应用层 `ping`/`pong` JSON 消息。服务端每 **15 秒**发一次 WebSocket Ping，**10 秒**内未收到 Pong 即判定**真实掉线**，触发 In 规范的“归零 `signal` + 通知游戏（不强杀 `goal`）”。连接正常关闭同理。
- **内部代次不上协议线**：`token` 是重连顶号的唯一钥匙；服务端收到有效 `token` 时在内部把对应 `Actor` 的连接代次号加一，客户端不需要感知或传递代次号。
- **静态字典只发一次，动态局面随帧走**：动作配置 `action_defs` 在握手成功时一次性下发；此刻能按什么由 Out 帧的 `exposed` 按 `Actor` 动态暴露。`joined` 同时带齐接缝三字段（`current_seq`、初始 `exposed`、运行中 `goal` 列表），加入即可动，不等首帧猜。
- **版本只带主版本**：`v` 是主版本字符串（如 `"2"`）。同主版本内只许 additive 演进（加可选字段、加新消息类型、加新错误码），未知字段一律忽略；未知 `type` 分方向——客户端忽略服务端未知消息，服务端对客户端未知 `type` 报 `malformed`；破坏性变更升主版本。功能差异不靠次版本号，靠 `capabilities` 广告发现（§2）。服务端不支持客户端主版本时报 `version_mismatch` 并关连接；`joined.v` 回服务端主版本，不存在“协商出次版本”。

---

## 2. 核心消息（2 条握手 + 1 条按需同步 + 1 条主动离开）

### 消息一：`join`（客 → 服：建连认领或重连顶号）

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
- **未知字段忽略**；`malformed` 只管缺必填、类型错误与互斥混传。握手完成后再发 `join` 报 `malformed`（运行期错误，不关连接，见 §2 末）。

---

### 消息二：`joined`（服 → 客：认领成功 + 下发静态信息与接缝状态）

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
  - `actors`（非空数组，每项包含 `actor`、`token`、初始 `exposed`、运行中 `goals` 列表、去重窗口内已终态 `finished_goals` 列表；单连客户端数组长度为 1 时，后续 In 消息可省略 `actor` 字段）。`exposed` 格式同 Out 帧；`goals` 每项 `{goal_id, action, status: "running", progress?}`，无运行中任务时为空数组；`finished_goals` 每项 `{goal_id, action, status, reason?}`（`status` 为终态），无已终态任务时为空数组。闪断重连靠 `goals` 接管正在跑的任务、靠 `finished_goals` 判定断线期间结单的任务（判定规则见 Out 规范 §4），不靠口头承诺。
  - `action_defs`（动作字典，键为动作名，值字段见下方映射表）。
  - `capabilities`（**服务端广告**：扩展名 → 是否已为本会话启用。客户端查了再用；不在表里或为 `false` 即未启用，不得假设存在。当前仅 `copilot` 一个已定义扩展名，未定规范的扩展不预占名）。
  - `limits`：`max_message_size`（单条消息字节上限，超限报 `message_too_large` 并关连接）、`max_actors_per_join`（单次 `join` 申请 `Actor` 上限）。跨网 `wss` 时这是防批量占槽的闸，`count` 上限写在这里，不只靠 `room_full` 兜底。
- `joined` 之后服务端立即推一帧 Out 首帧（状态快照，格式见 Out 规范 §2）。

#### `action_defs` 线格式 → 内核字段映射（写死）

线格式共 6 项，前 5 项与 In 规范速查表一致，第 6 项 `value_type` 为 `signal` 的校验提示：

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

### 消息三：`sync`（客 → 服，按需拉取当前快照）

刚连上、闪断重连，或客户端想主动核对当前画面时发送；服务端向对应 `Actor` 推一帧当前最新状态帧（Out `frame` 格式，**不推进 `current_seq`**，帧的 `seq` 即当前帧号）：

```json
{ "type": "sync" }
// 多路复用连接可指定单个 actor；省略则同步本连接下全部 actor
{ "type": "sync", "actor": "ai_1" }
```

指定了不属于本连接的 `actor` 时回运行期 `error`（`actor_unauthorized`），不关连接、不推帧。

---

### 消息四：`leave`（客 → 服，主动释放 `Actor`）

客户端不再需要某个 `Actor` 时主动释放槽位，避免只进不出占满房间：

```json
{ "type": "leave" }
// 多路复用连接指定要释放的 actor；省略则释放本连接下全部 actor
{ "type": "leave", "actor": "ai_1" }
```

- 服务端收到后：该 `actor` 的 `signal` 立刻归零、通知游戏（运行中 `goal` 继续/暂停/取消由游戏决定，同真实掉线语义）、释放槽位、对应 `token` 立即失效（之后带该 `token` 重连报 `actor_unauthorized`）。连接本身不断开，网关连接上其他 `actor` 不受影响。
- 指定不属于本连接的 `actor` 回运行期 `error`（`actor_unauthorized`），不关连接。
- `token` 不设过期（§3），槽位释放路径只有两条：`leave` 与游戏重启。丢了 `token` 又没 `leave` 的客户端会一直占槽至游戏重启，`room_full` 兜底保留——客户端应在正常退出时发 `leave`。

---

### 错误：`error`（服 → 客）

```json
{ "type": "error", "code": "version_mismatch", "message": "Server supports v2, got v1" }
```

- **握手期**（`join` 校验不通过）：返回一条 `error` 后直接关闭 WebSocket 连接。
- **运行期**（重复 `join`、`sync` 越权等）：返回 `error`，不关连接。
- **鉴权限频**：防在线枚举 `token`，但本机所有客户端来源都是 `127.0.0.1`，按来源拒连会误锁同机其他客户端。故分开：**回环来源只延迟不拒连**——握手鉴权失败（`actor_unauthorized`）时延迟 1 秒再回 `error` 关连接，不做来源级封禁；**非回环来源**同一来源 1 分钟内失败达 5 次后拒绝其新连接 60 秒。`token` ≥128 bit（§3）下在线枚举本不可行，限频只是纵深防御。

---

## 3. `token` 规格与重连的 4 条规则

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

## 4. 速查表：Session 错误码

统一小写 `snake_case`，通过 `error.code` 返回。错误码归属登记表见 Out 规范 §7。

| 错误码 | 含义 | 客户端建议动作 |
|---|---|---|
| `version_mismatch` | 客户端与服务端主版本不兼容 | 提示升级或切换协议版本 |
| `malformed` | 缺必填字段、首包不是 `join`、互斥参数混传、`tokens` 重复、客户端未知 `type` | 修正消息格式 |
| `actor_unauthorized` | 重连 `token` 无效/已失效（含已 `leave`），或 `sync`/`leave` 指定越权 `actor` | 丢弃旧 `token` 重新 `join`；`sync`/`leave` 时核对 `actor` |
| `room_full` | 无可用 `Actor` 槽位，或 `count` 超 `max_actors_per_join` | 稍后重试 |
| `message_too_large` | 单条消息超 `limits.max_message_size` | 缩小消息后重连 |
| `internal_error` | 服务端内部异常 | 记录日志并退避重试 |

> 已删除 `capability_unsupported`：能力改为服务端广告后没有触发条件——未启用的扩展客户端查 `capabilities` 即知，不需要错误码。客户端在 `join.extensions` 请求了未启用扩展，服务端不报错，以广告为准。
