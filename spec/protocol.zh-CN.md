# GameJack 协议规范

| 项目 | 内容 |
|---|---|
| 协议名称 | GameJack Protocol |
| 线版本 | `"1"`（仅主版本，Core 基线已冻结） |
| 文档状态 | Core 基线已冻结，扩展演进中（2027-01-02 增补 `auth`、`thought`、`spectator_omniscient`、`dynamic_actions`、`handoff` 五项可选扩展并关闭 TBD-5、TBD-12；参考 SDK `1.0.0a2`） |
| 机器可读定义 | [`schema/protocol.schema.json`](schema/protocol.schema.json) |
| 一致性样本 | [`conformance/`](conformance/README.md) |

## 目录

- [1. 引言](#1-引言)
- [2. 规范约定](#2-规范约定)
- [3. 传输层](#3-传输层)
- [4. 连接生命周期](#4-连接生命周期)
- [5. Session 消息](#5-session-消息)
- [6. 动作定义](#6-动作定义)
- [7. 输入消息](#7-输入消息)
- [8. 输出消息](#8-输出消息)
- [9. 错误处理](#9-错误处理)
- [10. 安全与信息隔离](#10-安全与信息隔离)
- [11. 扩展与兼容性](#11-扩展与兼容性)
- [12. 一致性](#12-一致性)
- [附录 A. 完整消息示例（非规范性）](#附录-a-完整消息示例非规范性)
- [附录 B. 待定事项登记表](#附录-b-待定事项登记表)
- [附录 C. 参考资料](#附录-c-参考资料)

## 1. 引言

### 1.1 目的与适用范围

GameJack In 是游戏的原生输入总线。物理手柄、键盘、无障碍设备与 agent 客户端都作为设备端接入同一总线，其输入进入同一套游戏动作逻辑；不存在绕过 GameJack 的另一条“原生输入”路径。与物理手柄等价的是 agent 客户端这一设备端，不是包含模型、记忆与工具的 agent 整体。

本规范定义网络终端与游戏侧 Host 之间的线格式，包括消息格式、连接生命周期、输入语义、输出语义、错误处理与一致性要求。本地物理设备经 Host 内部接口接入，不使用本规范的线格式，但必须遵守第 1.3 节与第 7.1 节规定的同一动作语义。

本规范适用于实现 GameJack Host、网络客户端或多路复用网关的程序。引擎与平台的接入方式见非规范性的[集成指南](integration.zh-CN.md)。

### 1.2 非目标

本规范不定义以下内容：

- 游戏玩法规则，包括暂停条件、任务超时、任务被输入打断的条件；
- 游戏状态对象 `state` 的字段；
- 游戏推帧节奏，但第 8.1 节规定的强制推帧时机除外；
- 人类用户界面的呈现方式；
- 多台终端抢控同一 Actor 的仲裁，该功能属于 Co-Pilot 扩展（见第 11.4 节）；
- 本地设备驱动的内部接口、设备枚举与按键映射格式；本规范仅规定其进入 Host 后必须满足的动作语义与隔离边界。

### 1.3 协议模型

| 概念 | 定义 |
|---|---|
| 驱动者 | 位于终端之后作出操作决定的人或 LLM。驱动者位于协议之外；游戏与 Host 不检测、也不识别终端之后是人还是 LLM |
| 终端 / 设备端 | 把驱动者的决定送入 Host 的一端，包括 agent 客户端、物理手柄、键盘与无障碍设备。agent 客户端同时接收语义帧，是带语义显示的设备端 |
| Actor | 游戏侧槽位，不是人、不是设备，也不是操作者。每个 Actor 独立拥有暴露清单、`current_seq`、去重窗口与任务集合 |
| 授权人 / 人类用户 | 把控制交给终端并有权授权破坏性动作的人。LLM、终端或 Actor 自身的意图不构成该授权 |
| Session | 一次游戏进程或对局宿主的运行期，以及其中终端与 Actor 槽位的配对绑定。由 `session_id` 标识，游戏重启后 `session_id` 必须变化 |
| Host | 游戏侧底层，维护 Actor 槽位与绑定，接收全部设备端输入，执行暴露门控与动作校验，并向网络终端发送输出消息 |
| 客户端 | 线格式角色，指发起 WebSocket 连接并发送 `join` 的网络终端。agent 客户端与网关均属于客户端 |
| 服务端 | 线格式角色，指接受网络连接并发送输出消息的 Host 一侧 |
| 网关 | 在一条网络连接上复用多个 Actor 的客户端 |

网络终端通过 `join` 申请并绑定 Actor 槽位；`token` 是该网络终端与槽位的配对凭据。携带有效 `token` 重连即以新连接接管原槽位，`leave` 释放槽位，`room_full` 表示没有可用槽位。本地物理设备由 Host 内部接口绑定槽位，不使用 `join` 或 `token`。

设备端可以只实现输入原语的子集。物理设备通常只产生 `act` 与 `signal`；`goal` 是 agent 或其他网络终端把较长任务委托给游戏的原语，不是物理手柄的原生原语，物理设备不要求产生 `goal`。

设备实例标识由引擎、操作系统或 Steam Input 等驱动层提供，只允许在 Host 内部用于槽位绑定、热插拔、诊断与 Co-Pilot 仲裁。游戏逻辑只认 Actor；线格式的输入、输出与观战帧不得携带设备实例标识，Host 不得把设备实例标识暴露给 agent 客户端或观战者。

协议由三部分组成：

| 部分 | 职责 | 章节 |
|---|---|---|
| Session | 网络终端握手、槽位分配与配对凭据、能力广告、限制、重连接管、主动离开 | 第 5 章 |
| 输入 | `act`、`signal`、`goal.start`、`goal.cancel` 的语义、暴露门控、幂等与帧号校验 | 第 7 章 |
| 输出 | `frame`、`ack`、`goal_event`、`warn` 的格式与发送时机 | 第 8 章 |

`ack` 属于输出消息。Session 不定义请求回执。

### 1.4 文档状态与版本

本规范的 Core 基线已于 `v="1"` 冻结（Session、三原语 `act`/`signal`/`goal`、暴露门控、输出与错误处理）。2027-01-01 澄清了驱动者、终端、Actor 槽位与授权人的模型，补明本地设备与网络终端的边界，并把持续按住状态定为 `state` 型 boolean `signal`（其 `default` 必须为 `false`）；2027-01-02 通过 `capabilities` 增补 `auth`、`thought`、`spectator_omniscient`、`dynamic_actions`、`handoff` 五项可选扩展并关闭 TBD-5、TBD-12。后续能力继续以向后兼容的可选扩展演进，附录 B 所列待定事项除外。

线版本字段 `v` 的值为字符串 `"1"`，仅表示主版本。版本演进规则见第 11 章。功能差异通过 `capabilities` 广告发现，不通过次版本号表达。

## 2. 规范约定

### 2.1 规范性与非规范性内容

除标明为非规范性的附录 A 与示例外，本规范正文均为规范性内容。示例不增加、不减少正文规定的要求。[集成指南](integration.zh-CN.md) 为非规范性文档，不增加本规范的要求。

机器可读定义见 [`schema/protocol.schema.json`](schema/protocol.schema.json)。Schema 只编码本规范已经确定的字段与约束；正文与 Schema 冲突时，以正文为准。

### 2.2 要求关键词

本规范使用下列关键词表示要求等级，对应 BCP 14（RFC 2119 与 RFC 8174）的 `MUST`、`MUST NOT`、`SHOULD`、`SHOULD NOT`、`MAY`：

| 关键词 | 含义 |
|---|---|
| 必须 | 绝对要求。不满足该要求的实现不符合本规范 |
| 不得 | 绝对禁止 |
| 应当 | 推荐要求。仅在理解并权衡全部后果后，方可偏离 |
| 不应当 | 不推荐。仅在理解并权衡全部后果后，方可采用 |
| 可以 | 可选。实现可以选择采用或不采用 |

### 2.3 术语

| 术语 | 定义 |
|---|---|
| 暴露清单 | 某 Actor 当前可以操作的动作集合，由 `exposed` 表示 |
| 决策局面 | 影响驱动者下一步决策的游戏局面。回合、阶段、弹窗与暴露清单变化均属于决策局面变化 |
| 本地设备 | 经 Host 内部接口接入的物理手柄、键盘或无障碍设备。其驱动把物理事件翻译为与线格式相同的 `act` / `signal` 动作语义 |
| 网络终端 | 经 WebSocket 线格式接入 Host 的设备端，包括 agent 客户端与网关 |
| 按住状态 | 以 `state` 型 boolean `signal` 表达的持续状态。`true` 表示按住或启用，`false` 表示松开或停用 |
| `current_seq` | 每个 Actor 独立的当前决策帧号。单调不减，切关不归零。不同 Actor 的 `current_seq` 互不影响 |
| 终态 | `goal` 的 `succeeded`、`failed`、`cancelled` 三种结束状态 |
| 去重窗口 | 服务端为每个 Actor 保留已交付请求编号与已终态任务记录的时间或数量范围 |
| 接管 | 携带有效 `token` 的新网络连接取得某 Actor 槽位的绑定，原连接对该槽位的绑定同时失效 |

### 2.4 标识符、时间与数值

- `actor`、`action`、`session_id`、`goal_id` 与请求 `id` 均为字符串。
- 错误码、终态原因与 `exposed.name` 必须为小写 `snake_case`。
- 协议时间统一使用现实单调毫秒，字段名以 `_ms` 结尾。实现不得把单调时钟冻结为常量。
- `signal.value` 中的数值必须为有限数。`NaN` 与无穷大为非法值。
- `progress` 为 0 至 1 之间的数字。

### 2.5 未知字段与未知消息

- 接收方必须忽略未知字段。`act` 与 `goal.start` 的 `params` 内部字段除外：`params` 按第 6.3 节的参数模式校验，未知参数字段按 `invalid_params` 拒绝，除非参数模式显式允许。
- 客户端收到服务端未知 `type` 的消息时，必须忽略该消息，不得因此断开连接。
- 服务端收到客户端未知 `type` 的消息时，必须按第 9 章以 `error` 返回 `malformed`。未知 `type` 无法构造 `ack` 或 `warn`，不得以二者表达。

## 3. 传输层

本章只约束网络终端与 Host 之间的线格式。本地设备不要求 WebSocket、JSON、`token`、`ack` 或 `goal`，但其输入进入 Host 后必须满足第 7.1 节的同一动作语义。

### 3.1 WebSocket 与 JSON 编码

- 网络终端与 Host 之间的协议消息必须通过 WebSocket 文本帧传输。
- 每条 WebSocket 文本帧必须包含一个 JSON 对象。
- 协议不定义应用层 `ping` 或 `pong` JSON 消息。

### 3.2 消息大小限制

服务端必须在 `joined.limits.max_message_size` 中公布单条消息的字节上限。超过上限的消息必须以 `message_too_large` 拒绝，并关闭连接。

### 3.3 Ping、Pong 与连接终止

- 服务端必须每 15 秒发送一次 WebSocket Ping。
- 服务端在 10 秒内未收到 Pong 时，必须判定连接真实掉线，并执行第 4.5 节的断开处理。
- 连接正常关闭与真实掉线执行相同的 Actor 断开处理。

### 3.4 监听地址、Origin 与跨网传输

- 服务端必须默认仅监听回环地址 `127.0.0.1` 或 `::1`。
- 服务端不得默认绑定 `0.0.0.0`。
- 任何携带 `Origin` 头的 WebSocket 握手，其 `Origin` 不在服务端白名单内时，服务端必须拒绝握手。该规则与来源 IP 无关：本机浏览器中的网页连接 `127.0.0.1` 或 `::1` 时同样受此约束，不得因来源为回环地址而放行。
- 不携带 `Origin` 头的非浏览器客户端按本规范其他规则处理；`Origin` 白名单不得替代 `token` 鉴权。
- 跨网暴露必须由部署者显式开启，并且必须使用 `wss://`。

## 4. 连接生命周期

### 4.1 状态机

连接状态如下：

| 状态 | 进入条件 | 允许的客户端消息 |
|---|---|---|
| 未握手 | WebSocket 连接建立 | `join` |
| 已加入 | 服务端发送 `joined` | `sync`、`leave`、`act`、`signal`、`goal.start`、`goal.cancel`、`thought`（启用 `thought` 扩展时） |
| 已关闭 | 任一方关闭连接，或握手失败后服务端关闭连接 | 无 |

未握手状态下收到 `join` 以外的消息时，服务端必须返回 `error` 并关闭连接。已加入状态下再次收到 `join` 时，服务端必须返回运行期 `malformed`，且不得关闭连接。

### 4.2 首次加入

客户端建立连接后发送的第一条消息必须是 `join`。服务端校验通过后必须发送 `joined`，并立即为每个 Actor 发送一帧 `frame`。首帧不推进对应 Actor 的 `current_seq`。

### 4.3 重连接管

重连接管遵循以下三条规则：

1. **以 `session_id` 区分闪断与重启。** 客户端应当保存最近一次 `joined.session_id`。重连后 `session_id` 相同时，游戏进程未重启，客户端按 `joined.actors[].goals` 接管运行中任务，并按 `finished_goals` 判定断线期间结束的任务，去重窗口延续。`session_id` 不同时，游戏已经重启，客户端必须清空本地状态缓存与 `goal_id` 历史，并按新对局处理。
2. **接管按 Actor 生效。** 携带有效 `token` 重连时，服务端必须仅把对应 Actor 的绑定切换到新连接，并使原连接对该 Actor 的绑定失效。原连接再为该 Actor 发送消息时，服务端必须返回 `actor_unauthorized`。原连接复用的其他 Actor 不受影响。原连接迟到的断开通知必须被忽略。
3. **凭据失效时重新加入。** `token` 或 `tokens` 中存在无效或失效项时，服务端必须返回 `actor_unauthorized` 并关闭连接。以单个 `token` 重连时，客户端应当丢弃该 `token`，并在不携带 `token` 的情况下重新发送 `join`。以 `tokens` 批量重连时，`error` 必须携带 `token_index`，其值为第一个失效项在 `tokens` 数组中的下标（从 0 起）；客户端应当仅去掉该失效项，以剩余 `tokens` 重新发送 `join`，不得丢弃其余仍有效的 Actor。剩余 `tokens` 为空时，客户端应当在不携带 `token` 与 `tokens` 的情况下重新发送 `join`。

服务端为每个 Actor 维护跨连接单调递增的内部代次。仅代次严格大于当前值的连接可以接管 Actor；低代次或重复代次注册必须被忽略。代次不出现在协议消息中，客户端不得传递代次。

### 4.4 主动离开

客户端发送 `leave` 后，服务端必须：

- 将该 Actor 的全部 `signal` 归零；
- 通知游戏该 Actor 已离开。运行中 `goal` 的继续、暂停或取消由游戏决定；
- 释放 Actor 槽位；
- 使对应 `token` 立即失效。

同一连接上仍绑定其他 Actor 时，`leave` 不关闭连接，其他 Actor 不受影响。`leave` 处理完成后连接不再绑定任何 Actor 时，服务端必须关闭该连接。已释放的 `actor` 名称在同一 Session 内不得再分配给新 Actor；新加入的 Actor 必须取得此前未在本 Session 使用过的名称，避免继承旧 Actor 的任务与去重记录。Actor 槽位的释放路径仅为 `leave`、游戏重启与游戏侧踢除已断线 Actor（见第 4.6 节）。客户端应当在正常退出时发送 `leave`。

### 4.5 异常断开与游戏重启

确认 Actor 当前连接真实断开后，服务端必须：

- 将该 Actor 的全部 `signal` 归零；
- 通知游戏断开事件；
- 不得影响其他 Actor。

运行中 `goal` 的继续、暂停或取消由游戏决定。

游戏重启后，全部 `token` 失效，`session_id` 必须变化。

### 4.6 游戏侧踢除已断线 Actor

游戏侧可以提供本地管理操作，踢除已断线 Actor。该操作是服务端本地行为，不定义客户端消息，客户端不得通过协议请求踢除任何 Actor。

踢除时服务端必须：

- 使该 Actor 的 `token` 立即失效；
- 将该 Actor 的全部 `signal` 归零；
- 取消该 Actor 的全部运行中 `goal`；
- 释放 Actor 槽位。被踢除的 `actor` 名称在同一 Session 内不得再分配给新 Actor。

仅已断线 Actor 可以被踢除。仍连接的 Actor 的移除只能由其自身发送 `leave`，或随游戏重启发生。

本地设备拔出或与 Actor 解绑时，Host 必须立即归零该设备为该 Actor 保持的全部 `signal`，不得留下卡住的按住状态。设备拔出不必然释放 Actor 槽位，Host 可以保留绑定等待同一设备重连；明确释放槽位后，同一 Session 内已释放的 `actor` 名称不得复用。本地设备的绑定、保留与释放由 Host 内部接口管理，不定义线格式消息。

## 5. Session 消息

### 5.1 `join`

**方向：** 客户端 → 服务端
**适用状态：** 未握手
**成功响应：** `joined`
**失败响应：** `error`，随后关闭连接

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"join"` |
| `v` | string | 是 | 协议主版本。本规范为 `"1"` |
| `client_info` | object | 否 | 包含 `name` 与 `version`，均为字符串。仅用于日志与界面展示 |
| `token` | string | 否 | 单个 Actor 槽位的网络终端配对凭据 |
| `tokens` | string[] | 否 | 非空数组。元素不得重复。用于网关批量重连 |
| `count` | integer | 否 | 正整数，默认 `1`。申请的新 Actor 槽位数量 |
| `extensions` | string[] | 否 | 客户端请求启用的扩展名 |

处理规则：

- `token`、`tokens`、`count` 不得同时出现。违反时必须返回 `malformed`。
- 三者均不出现时，等价于申请 1 个新 Actor。
- `tokens` 含重复元素时，必须返回 `malformed`。
- `count` 超过 `joined.limits.max_actors_per_join`，或无可用 Actor 槽位时，必须返回 `room_full`，并可以携带 `retry_after_ms` 表示建议的重试等待毫秒数。
- 申请新 Actor 时，服务端分配的 `actor` 名称不得与同一 Session 内此前使用过的名称相同，包括已 `leave` 或已被踢除 Actor 的名称。
- `tokens` 中存在无效或失效项时，必须返回 `actor_unauthorized` 并关闭连接，`error.token_index` 必须为第一个失效项的下标（从 0 起）。
- 服务端不支持客户端主版本时，必须返回 `version_mismatch` 并关闭连接。
- `extensions` 中未启用的扩展不构成错误。是否启用以 `joined.capabilities` 为准，客户端自行决定继续或断开。
- 缺少必填字段、字段类型错误或互斥字段混传时，必须返回 `malformed`。

### 5.2 `joined`

**方向：** 服务端 → 客户端
**适用状态：** 握手成功
**响应：** 无。发送后必须立即发送首帧 `frame`

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"joined"` |
| `v` | string | 是 | 服务端主版本 |
| `session_id` | string | 是 | 当前 Session 标识。游戏重启后必须变化 |
| `game` | object | 是 | 包含 `name` 与 `version`，均为字符串 |
| `actors` | object[] | 是 | 非空数组。结构见下表 |
| `action_defs` | object | 是 | 动作字典。见第 6 章 |
| `capabilities` | object | 是 | 扩展名到布尔值的映射。见第 5.6 节 |
| `limits` | object | 是 | 服务端限制。见第 5.6 节 |

`actors[]` 每项包含：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `actor` | string | 是 | Actor 标识。同一 Session 内不复用 |
| `current_seq` | integer | 是 | 该 Actor 当前已发布决策帧号。每个 Actor 独立 |
| `token` | string | 是 | 该 Actor 槽位的网络终端配对凭据。格式见第 5.7 节 |
| `exposed` | object | 是 | 初始暴露清单。格式同第 8.1 节 |
| `goals` | object[] | 是 | 运行中任务。每项包含 `goal_id`、`action`、`status: "running"`，可以包含 `progress`。无运行中任务时为空数组 |
| `finished_goals` | object[] | 是 | 去重窗口内已终态任务。每项包含 `goal_id`、`action`、终态 `status`，可以包含 `reason`。无已终态任务时为空数组 |

无论申请 1 个还是多个 Actor，服务端均必须通过 `actors` 数组返回。`actors` 长度为 1 时，后续输入消息可以省略 `actor` 字段。

### 5.3 `sync`

**方向：** 客户端 → 服务端
**适用状态：** 已加入
**成功响应：** 一帧 `frame`
**失败响应：** 运行期 `error`，不关闭连接

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"sync"` |
| `actor` | string | 否 | 指定 Actor。省略时同步本连接的全部 Actor |

服务端必须向对应 Actor 发送当前最新状态帧。`sync` 不得推进该 Actor 的 `current_seq`，响应帧的 `seq` 必须等于该 Actor 的 `current_seq`。

指定不属于本连接的 `actor` 时，服务端必须返回 `actor_unauthorized`，不得关闭连接，不得发送帧。

### 5.4 `leave`

**方向：** 客户端 → 服务端
**适用状态：** 已加入
**成功响应：** 无
**失败响应：** 运行期 `error`，不关闭连接

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"leave"` |
| `actor` | string | 否 | 指定 Actor。省略时释放本连接的全部 Actor |

处理规则见第 4.4 节。指定不属于本连接的 `actor` 时，服务端必须返回 `actor_unauthorized`，且不得关闭连接。`leave` 后携带原 `token` 重连时，服务端必须返回 `actor_unauthorized`。释放后连接不再绑定任何 Actor 时，服务端必须在完成 `leave` 处理后关闭连接；仍绑定其他 Actor 时不得关闭。

### 5.5 `error`

**方向：** 服务端 → 客户端
**适用状态：** 未握手或已加入
**响应：** 无

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"error"` |
| `code` | string | 是 | 小写 `snake_case` 错误码。见第 9 章 |
| `message` | string | 否 | 人类可读说明。客户端不得依赖其文本判定错误类型 |
| `token_index` | integer | 条件必填 | 批量 `tokens` 重连时第一个失效项的下标，从 0 起。见第 5.1 节 |
| `retry_after_ms` | integer | 否 | `room_full` 或 `auth_failed` 限频时建议的重试等待毫秒数，必须为非负整数 |
| `schemes` | string[] | 否 | `auth_required` 时服务端支持的鉴权方案名称列表，非空数组。见第 11.6 节 |
| `current_seq` | integer | 否 | 恢复字段。见第 9.4 节 |
| `exposed_name` | string | 否 | 恢复字段。见第 9.4 节 |
| `actions` | string[] | 否 | 恢复字段。见第 9.4 节 |
| `param_path` | string | 否 | 恢复字段。见第 9.4 节 |

握手期错误必须在发送 `error` 后关闭连接。运行期错误不得关闭连接。

### 5.6 `capabilities` 与 `limits`

`capabilities` 是服务端广告：键为扩展名，值为布尔值，表示该扩展是否已为本 Session 启用。键不存在或值为 `false` 时，扩展未启用，客户端不得假设其存在。当前已定义的扩展名为：`copilot`、`spectator`、`spectator_omniscient`、`auth`、`thought`、`dynamic_actions`、`handoff`。未定义规范的扩展不得预占名称。

`limits` 包含：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `max_message_size` | integer | 是 | 单条消息字节上限。超过时返回 `message_too_large` 并关闭连接 |
| `max_actors_per_join` | integer | 是 | 单次 `join` 申请 Actor 的上限 |
| `max_spectators` | integer | 否 | 允许同时在线的观战连接上限（启用 `spectator` 或 `spectator_omniscient` 时下发） |
| `max_thought_length` | integer | 否 | 单条 `thought` 文本字符上限（启用 `thought` 扩展时下发） |

### 5.7 `token`

- `token` 必须由服务端生成，必须包含至少 128 bit 密码学随机数，格式必须为 `tok_` 后接至少 32 位十六进制字符。
- `token` 不设过期时间。Session 生命周期即其有效边界，游戏重启后全部失效。
- 接管重连后，`joined.actors[].token` 必须返回同一 `token`。本阶段不轮换 `token`：新凭据若仅在 `joined` 中下发一次，`joined` 丢失将使客户端仅剩失效凭据，Actor 无法恢复。将来引入轮换时，原 `token` 必须保留有效，直至新 `token` 首次被成功使用。
- 鉴权失败限频规则见第 10.2 节。

## 6. 动作定义

### 6.1 `action_defs` 结构

`action_defs` 是以动作名为键的对象，在 `joined` 中一次性下发。每个值包含下列线格式字段：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `kind` | string | 是 | `"act"`、`"signal"`、`"goal"` 之一 |
| `description` | string | 是 | 非空字符串，说明动作用途。数值或向量 `signal` 必须写明单位、方向与正负号，向量信号必须逐分量说明；boolean `signal` 必须写明 `true` / `false` 对应的按住与松开含义 |
| `params` | object | 条件必填 | `kind` 为 `"act"` 或 `"goal"` 时必须出现，为参数模式，见第 6.3 节。`signal` 不使用 `params`，不得出现 |
| `destructive` | boolean | 否 | 是否为破坏性动作，默认 `false`。见第 6.2 节 |
| `mode` | string | 条件必填 | `kind` 为 `"signal"` 时必须出现，值为 `"state"` 或 `"delta"` |
| `default` | number \| number[] \| boolean | 条件必填 | `signal` 归零默认值。`state` 型 `signal` 的 `default` 与 `value_type` 至少必须出现一个。boolean 按住信号的 `default` 必须为 `false`。缺省推导见第 6.4 节 |
| `max_ttl_ms` | integer | 否 | `state` 型 `signal` 的存活上限，默认 `5000` |
| `strict_seq` | boolean | 否 | 是否启用帧号校验，默认 `false` |
| `value_type` | string | 条件必填 | `"number"`、`"bool"`、`"vec2"`、`"vec3"` 之一。`state` 型 `signal` 的 `default` 与 `value_type` 至少必须出现一个 |

动作名本身是字典键，不在值对象中重复出现。

### 6.2 `kind`、`mode`、`value_type`、`description` 与 `destructive`

- `kind` 决定动作对应的输入原语。
- `mode` 仅适用于 `signal`，决定其为状态型或增量型。客户端发送 `signal` 时不得传递 `mode` 作为模式选择依据，模式以 `action_defs` 为准。
- 声明 `value_type` 时，服务端必须按该类型校验 `signal.value`。未声明时，服务端只校验协议原语类型：布尔值、有限数或有限数数组。

`description` 必须使未见过该游戏的客户端仅凭 `joined` 即可理解动作用途。数值或向量 `signal` 的 `description` 必须写明数值单位、每个分量对应的方向与正负号含义；boolean `signal` 的 `description` 必须写明 `true` 表示何种按住或启用状态、`false` 表示松开或停用。仅写动作名称的复述不构成合规说明。

`destructive` 为 `true` 的动作是破坏性动作，例如删除存档。破坏性动作默认不得进入任何 Actor 的 `exposed.actions`；仅在游戏侧明确启用后才可以暴露。客户端不得仅因破坏性动作已暴露就自行执行，必须有授权人 / 人类用户的明确授权。LLM、终端或 Actor 自身的意图不构成该授权。

### 6.3 `params` 参数模式

`params` 是受限 JSON Schema 子集，定义 `act` 与 `goal.start` 的参数结构：

- `params` 顶层必须是对象模式，即 `"type": "object"`。无参数动作必须写空对象模式，例如 `{ "type": "object", "properties": {} }`，明确不接受任何参数。
- 允许的关键字仅为：`type`、`properties`、`required`、`additionalProperties`、`enum`、`const`、`minimum`、`maximum`、`exclusiveMinimum`、`exclusiveMaximum`、`minLength`、`maxLength`、`pattern`、`items`、`minItems`、`maxItems`、`description`、`default`、`examples`。服务端不得使用未列出的关键字；客户端可以忽略未列出的关键字。
- `additionalProperties` 缺省视为 `false`，且该缺省值适用于 `params` 内所有层级的对象模式，包括嵌套对象模式与 `items` 内的对象模式。任一层级出现模式未声明的字段时，服务端必须按 `invalid_params` 拒绝，除非该层级模式显式以 `additionalProperties` 允许。此规则是第 2.5 节未知字段忽略规则的例外，也与标准 JSON Schema 中 `additionalProperties` 缺省允许的语义不同；实现若使用标准 JSON Schema 校验库，必须先为所有层级的对象模式补入缺省值 `false` 再校验，否则会放过多余字段。
- 参数的单位、坐标系、方向与取值含义应当写在对应属性的 `description` 中。
- 服务端必须在执行前按 `params` 校验 `act` 与 `goal.start` 的参数。不合规时必须拒绝并返回 `invalid_params`，并按第 9.4 节携带 `param_path`，不得执行该动作或启动该任务。

### 6.4 默认值、`max_ttl_ms` 与 `strict_seq`

`default` 缺省时，按 `value_type` 推导：

| `value_type` | 推导默认值 |
|---|---|
| `bool` | `false` |
| `vec2` | `[0, 0]` |
| `vec3` | `[0, 0, 0]` |
| `number` | `0` |

`state` 型 `signal` 的 `default` 与 `value_type` 至少必须出现一个；两者均缺失的 `action_defs` 不合规，服务端不得下发。向量信号的归零值必须是与分量数相同的数组，不得归零为标量 `0`。boolean 按住信号必须为 `state` 型并声明 `value_type: "bool"`；无论是否显式下发 `default`，其归零值都必须是 `false`，显式下发时 `default` 必须为 `false`，不得为 `true`。`delta` 型 `signal` 不保存状态，不要求 `default`。

`max_ttl_ms` 默认 `5000`。`strict_seq` 默认 `false`，语义见第 7.8 节。

### 6.5 线格式与实现字段映射

实现内部字段名不属于协议线格式。参考实现按下表映射：

| 线格式字段 | 实现字段 |
|---|---|
| 字典键 | `name` |
| `kind` | `kind` |
| `description` | `description` |
| `params` | `params` |
| `destructive` | `destructive` |
| `mode` | `mode` |
| `default` | `default_value` |
| `max_ttl_ms` | `max_ttl_ms` |
| `strict_seq` | `strict_seq` |
| `value_type` | `value_type` |

## 7. 输入消息

### 7.1 公共字段与 Actor 选择

输入消息均可包含可选字段 `actor`：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `actor` | string | 条件必填 | 连接复用多个 Actor 时必须出现。连接仅绑定 1 个 Actor 时可以省略 |

`actor` 未注册、不属于本连接或已被接管时，服务端必须拒绝该消息并返回 `actor_unauthorized`。

错误表达位置按下列顺序判定：

1. 能确定请求 `id` 与所属 Actor 的 `act`、`goal.start`、`goal.cancel`，以 `ack` 返回；
2. 能确定所属 Actor 与 `action` 的非法 `signal`，以 `warn` 汇总报告；
3. 其余情况，包括缺失 `id`、未知 `type`、无法确定所属 Actor 或 `action`，以 `error` 返回。

构造不出 `ack` 或 `warn` 的错误一律以 `error` 表达。

所有输入指令必须在下一个游戏逻辑帧生效。协议不提供延迟排程。按键防抖与摇杆死区不属于本规范。

Host 必须对本地设备与网络终端的输入执行同一暴露门控、动作校验、参数校验与 FIFO / 逻辑帧消费语义。本地设备经 Host 内部接口提交 `act` / `signal` 语义，不要求线格式字段、`token` 或 `ack`；Host 不得让本地输入绕过暴露门控或动作校验，也不得要求本地路径经过网络往返。本地路径应当避免因幂等、帧号等网络机制引入可感知延迟。

服务端必须将输入指令、连接或本地设备绑定变化、暴露清单变化与任务终态放入同一 FIFO 队列，并在游戏主线程每个逻辑帧严格按到达顺序消费。

### 7.2 `act`

**方向：** 客户端 → 服务端
**适用状态：** 已加入
**响应：** 恰好一条 `ack`

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"act"` |
| `id` | string | 是 | 请求编号，用于幂等去重 |
| `action` | string | 是 | 动作名。对应 `action_defs` 中 `kind` 为 `"act"` 的动作 |
| `actor` | string | 否 | 见第 7.1 节 |
| `params` | object | 是 | 动作参数。无参数动作必须发送空对象 `{}`。按第 6.3 节参数模式校验 |
| `state_seq` | integer | 条件必填 | 动作启用 `strict_seq` 时必须出现。见第 7.8 节 |

`act` 是离散触发，不携带按下、按住或松开阶段。持续按住状态必须按第 7.3.1 节以 `state` 型 boolean `signal` 表达，不得用重复发送 `act` 模拟按住。

`act` 不在 Actor 当前暴露清单中时，服务端必须拒绝并在 `ack` 中返回 `not_controllable`，并按第 9.4 节携带恢复字段，不得执行该动作。`params` 不合规时必须返回 `invalid_params` 并携带 `param_path`，不得执行该动作。`ack.ok` 的语义见第 8.2 节。

### 7.3 `signal`

**方向：** 客户端 → 服务端
**适用状态：** 已加入
**响应：** 无 `ack`。非法消息被丢弃并通过 `warn` 汇总报告

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"signal"` |
| `action` | string | 是 | 动作名。对应 `action_defs` 中 `kind` 为 `"signal"` 的动作 |
| `actor` | string | 否 | 见第 7.1 节 |
| `value` | number \| number[] \| boolean | 条件必填 | 除显式撤销外必须出现。数值必须有限 |
| `ttl_ms` | integer | 条件必填 | `state` 型必须出现，且必须为整数。`delta` 型不得出现 |

`signal` 不携带 `params`。

#### 7.3.1 `state` 型

- 发送后保持 `value`，同一逻辑帧内后到消息覆盖先到消息。
- `ttl_ms` 为存活时长。到期后必须按动作 `default` 归零。
- `ttl_ms` 超过动作 `max_ttl_ms` 时，服务端必须静默截断至 `max_ttl_ms`：不拒绝该消息，不发送 `warn` 或其他告警。
- `ttl_ms <= 0` 表示显式撤销。此时 `value` 可以省略；出现时必须忽略，并按 `default` 归零。
- 持续按住状态必须使用 `state` 型、`value_type: "bool"` 的 boolean `signal`：`value: true` 表示按住或启用，`value: false` 或 `ttl_ms <= 0` 撤销表示松开或停用；其 `default` 必须为 `false`。可变跳高、防御、瞄准、蓄力等依赖持续状态的动作均按此表达，游戏逻辑读取当前 boolean 状态决定效果。
- 网络终端发送 `value: true` 时，`ttl_ms` 是防止卡键的安全上限与租约。需要持续按住时，客户端必须在到期前刷新；未刷新而到期时，服务端必须归零为 `false`。网络断开、`leave`、踢除、动作移出暴露清单、游戏规则调用强制重置或租约到期时，服务端都必须把该按住状态归零为 `false`，并压制“主动松开”边沿（仅显式 `value: false` 或 `ttl_ms <= 0` 撤销触发松开边沿）。
- 本地设备驱动必须在物理按下时把同一 boolean 状态置为 `true`，在松开时置为 `false`；设备拔出、解绑或动作移出暴露清单时，Host 必须归零为 `false`。本地路径不使用 `ttl_ms` 租约。

#### 7.3.2 `delta` 型

- `value` 表示本次增量，使用后即丢弃，不保存状态。
- `delta` 型消息不得携带 `ttl_ms`。携带时必须丢弃并以 `invalid_params` 报告。
- 同一逻辑帧内收到的多条 `delta` 必须全量保留，按序交付或累加，不得覆盖。

#### 7.3.3 非法 `signal`

下列 `signal` 必须被丢弃，并按第 8.4 节汇总为 `warn`：

- `action` 不存在：`unknown_action`；
- `value` 类型非法或包含非有限数：`invalid_params`；
- `delta` 型携带 `ttl_ms`：`invalid_params`；
- 动作不在 Actor 当前暴露清单中：`not_controllable`；
- `actor` 未注册、越权或已被接管，且能确定所属 Actor 与 `action`：`actor_unauthorized`；
- 消息格式非法但能确定所属 Actor 与 `action`：`malformed`。

无法确定所属 Actor 或 `action` 的非法 `signal` 不得汇总为 `warn`，必须按第 7.1 节以 `error` 返回。

### 7.4 `goal.start`

**方向：** 客户端 → 服务端
**适用状态：** 已加入
**响应：** 恰好一条 `ack`

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"goal.start"` |
| `id` | string | 是 | 请求编号，用于幂等去重 |
| `goal_id` | string | 是 | 任务实例标识。与 `actor` 共同构成任务主键 |
| `action` | string | 是 | 动作名。对应 `action_defs` 中 `kind` 为 `"goal"` 的动作 |
| `actor` | string | 否 | 见第 7.1 节 |
| `params` | object | 是 | 动作参数。无参数动作必须发送空对象 `{}`。按第 6.3 节参数模式校验 |
| `state_seq` | integer | 条件必填 | 动作启用 `strict_seq` 时必须出现。见第 7.8 节 |

`goal` 是 agent 或其他网络终端的任务委托原语，不是物理手柄的原生原语。物理设备不要求产生 `goal.start` 或 `goal.cancel`。

`goal.start` 不在 Actor 当前暴露清单中时，服务端必须拒绝并在 `ack` 中返回 `not_controllable`，并按第 9.4 节携带恢复字段，不得启动任务。`params` 不合规时必须返回 `invalid_params` 并携带 `param_path`，不得启动任务。被拒绝的 `goal.start` 的 `ack` 规则见第 8.2 节。

任务终态为 `succeeded`、`failed`、`cancelled`。任务何时结束、失败或被打断由游戏决定。失败或游戏主动取消时，可以附带小写 `snake_case` 业务原因。

### 7.5 `goal.cancel`

**方向：** 客户端 → 服务端
**适用状态：** 已加入
**响应：** 恰好一条 `ack`

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"goal.cancel"` |
| `id` | string | 是 | 请求编号，用于幂等去重 |
| `goal_id` | string | 是 | 要取消的任务实例标识 |
| `actor` | string | 否 | 见第 7.1 节 |

处理规则：

- `goal.cancel` 不受暴露门控，见第 7.6 节。
- `goal.cancel` 不校验 `state_seq`，客户端不得依赖其携带的帧号产生效果。
- 取消运行中任务时，`ack` 必须包含 `goal_id` 与 `goal_status`。
- 取消已终态任务时，`ack` 必须包含 `goal_id`、终态 `goal_status` 与该终态的 `reason`（存在时）。
- 取消不存在的任务时，必须返回 `ok: true` 与 `code: "noop"`，不包含 `goal_status`。该结果不得写入去重缓存。
- 被拒绝的 `goal.cancel` 必须返回 `ok: false` 与错误码，不得包含 `goal_status`。

### 7.6 暴露门控

- 暴露清单按 Actor 发布。未发布时默认为空集。
- `act` 与 `goal.start` 的动作不在当前暴露清单中时，必须拒绝并返回 `not_controllable`。
- `signal` 的动作不在当前暴露清单中时，必须丢弃并以 `not_controllable` 汇总为 `warn`。
- `goal.cancel` 是唯一不受暴露门控的输入消息。
- `destructive` 为 `true` 的动作默认不得进入暴露清单；仅在游戏侧明确启用后才可以暴露。
- 某 `state` 型 `signal` 的动作从暴露清单移除时，服务端必须立即将其归零。暴露恢复后，该信号不得自动恢复移除前的值。
- 动作从暴露清单移除不得自动取消运行中 `goal`。任务的继续、暂停或取消由游戏决定。

### 7.7 幂等与去重

- 服务端必须按 Actor 保留已通过协议校验并交付游戏执行的请求 `id`。保留范围建议为最近 60 秒或 1000 条；该数值不是保证，见附录 B。
- 协议层拒绝（包括 `not_controllable`、`seq_stale`）与 `noop` 不得记入去重缓存。
- 已交付游戏执行的请求，即使业务判定失败，也必须记入去重缓存。
- 同一 `id` 重发时，服务端必须返回上次结果，不得重复执行。`goal.start` 重发为例外，见下条。
- 同一 `id` 且同一 `goal_id` 的 `goal.start` 重发时：若该任务尚未被游戏逻辑受理（仍在 `in_flight` 队列等待回执），服务端不得伪造 `ok: true` 或 `goal_status: "running"`，而应静默等待游戏侧发出最终 `ack`；若已受理运行中则返回 `running`；去重窗口内已终态时返回终态与 `reason`。即使任务运行时间超过去重窗口，也必须返回 `running`，不得返回 `id_conflict`。
- `id` 与 `goal_id` 在同一 `session_id` 内对同一 Actor 不得重复用于不同请求或任务。客户端应当为编号添加随机前缀，或使用跨进程重启延续的持久化计数器。
- 每个任务实例必须使用新的 `goal_id`。在去重窗口内，以新 `id` 对运行中或刚结束的 `goal_id` 再次发送 `goal.start` 时，必须拒绝并返回 `id_conflict`。

### 7.8 `strict_seq` 与决策局面推进

- 每个 Actor 拥有独立的 `current_seq`。某 Actor 的 `current_seq` 仅在该 Actor 的决策局面变化时推进；其他 Actor 的决策局面变化不得推进该 Actor 的 `current_seq`。
- 是否构成决策局面变化由游戏决定，回合变化、阶段变化、弹窗出现或消失、暴露清单变化均属于此类。共享局面变化影响多个 Actor 时，服务端必须推进每个受影响 Actor 的 `current_seq`，并向每个受影响 Actor 发送帧；未受影响的 Actor 不推进、不推帧。
- `current_seq` 不得随逻辑帧自动推进。`exposed.deadline_ms` 剩余时间自然减少不构成决策局面变化，不得推进 `current_seq`；仅当截止时刻被设置、重置或取消时，才构成决策局面变化。
- 推进某 Actor 的 `current_seq` 时，服务端必须向该 Actor 发送 `frame`。帧合并规则见第 8.6 节。
- 动作未启用 `strict_seq` 时，服务端不校验 `state_seq`。
- 动作启用 `strict_seq` 时，`act` 与 `goal.start` 必须携带 `state_seq`，且其值必须严格等于该 Actor 的 `current_seq`。缺失或不相等时，必须拒绝并返回 `seq_stale`，并按第 9.4 节携带该 Actor 的 `current_seq`。
- `goal.cancel` 不校验帧号。
- 客户端的 `state_seq` 取该 Actor 最近一帧的 `seq`，或 `joined.actors[]` 对应项的 `current_seq`。

## 8. 输出消息

输出消息按 Actor 发送。网关客户端以 `actor` 字段分发消息。

### 8.1 `frame`

**方向：** 服务端 → 客户端
**适用状态：** 已加入
**响应：** 无

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"frame"` |
| `actor` | string | 是 | 帧所属 Actor |
| `seq` | integer | 是 | 发送时该 Actor 的 `current_seq`。同一 Actor 单调不减，切关不归零 |
| `exposed` | object | 是 | 当前暴露清单。结构见下表 |
| `state` | object | 是 | 游戏自定义状态对象 |
| `goals` | object[] | 否 | 运行中任务。每项包含 `goal_id`、`action`、`status: "running"`，可以包含 `progress` |

`exposed` 结构：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `name` | string | 是 | 当前局面名，小写 `snake_case`，由游戏定义 |
| `actions` | string[] | 是 | 当前合法动作名。必须为 `action_defs` 键集合的子集 |
| `deadline_ms` | integer | 否 | 限时局面的剩余毫秒，在发送时计算。必须为正整数。客户端以收到时刻起算，该值不构成硬保证 |

发送规则：

- 游戏可以按逻辑帧、降频或状态变化发送帧。
- 某 Actor 的 `current_seq` 推进时，必须立即向该 Actor 发送帧。帧合并规则见第 8.6 节。
- 暴露清单的 `name` 或 `actions` 变化时，必须推进该 Actor 的 `current_seq` 并立即发送帧，不受降频影响。截止时刻被设置、重置或取消时，同样必须推进并立即发送帧；`deadline_ms` 剩余时间自然减少不得推进 `current_seq`。
- 决策局面未变化时，连续帧的 `seq` 相同合法。`seq` 跳号合法。客户端只比较大小，不得假设连续。
- `joined` 后必须立即为每个 Actor 发送首帧。`sync` 响应帧的规则见第 5.3 节。
- `state` 应当仅包含决策需要的字段。渲染细节、静态数据与可推导的冗余量不应当放入 `state`。
- `state` 必须仅包含该 Actor 可见的信息。隐藏真值、随机种子、内部类名、引擎内部名、设备实例标识，以及 `debug_*`、`_internal_*`、`god_view` 等调试或全知字段不得进入玩家帧。
- 玩家聊天、昵称、用户生成文本等不可信文本必须统一放在 `state.untrusted` 下，`state` 其他位置不得放置不可信文本。客户端必须把 `state.untrusted` 的内容当作数据处理，不得当作指令执行。
- `destructive` 为 `true` 的动作默认不得出现在 `exposed.actions` 中，见第 6.2 节。
- 模态局面通过暴露清单收缩与 `exposed.name` 表达。协议不定义专用打断事件。

### 8.2 `ack`

**方向：** 服务端 → 客户端
**适用状态：** 已加入
**响应：** 无

每条 `act`、`goal.start`、`goal.cancel` 必须恰好对应一条 `ack`，在服务端消费该请求时产生。`signal` 不产生 `ack`。

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"ack"` |
| `actor` | string | 是 | 请求所属 Actor |
| `id` | string | 是 | 原请求编号 |
| `ok` | boolean | 是 | 请求结果。语义见本节处理规则 |
| `code` | string | 条件必填 | `ok` 为 `false` 时必须出现。小写 `snake_case`。`noop` 时与 `ok: true` 同时出现 |
| `goal_id` | string | 条件必填 | `goal.start` 与 `goal.cancel` 的 `ack` 在 `ok` 为 `true` 且非 `noop` 时必须出现；`ok` 为 `false` 时可以出现，以便客户端关联请求 |
| `goal_status` | string | 条件必填 | `goal.start` 与 `goal.cancel` 的 `ack` 在 `ok` 为 `true` 且非 `noop` 时必须出现。`ok` 为 `false` 或 `noop` 时不得出现。值为 `running` 或终态 |
| `reason` | string | 否 | 终态原因，小写 `snake_case` |
| `current_seq` | integer | 条件必填 | `code` 为 `seq_stale` 时必须出现，为该 Actor 的 `current_seq`。见第 9.4 节 |
| `exposed_name` | string | 条件必填 | `code` 为 `not_controllable` 时必须出现，为该 Actor 当前 `exposed.name`。见第 9.4 节 |
| `actions` | string[] | 条件必填 | `code` 为 `not_controllable` 时必须出现，为该 Actor 当前合法动作。见第 9.4 节 |
| `param_path` | string | 条件必填 | `code` 为 `invalid_params` 时必须出现，指出不合规参数位置。见第 9.4 节 |
| `message` | string | 否 | 人类可读说明。客户端不得依赖其文本判定错误类型 |

处理规则：

`ok` 的语义按请求类型定义：

- `act` 的 `ok: true` 表示游戏逻辑已同步受理该动作并提交其即时效果，例如扣除资源、开始挥剑；不表示动画已经完成，也不表示最终战斗结果。结果可能异步失败的动作不得设计为 `act`，必须设计为 `goal`。
- `goal.start` 的 `ok: true` 表示任务已创建并进入 `running`；重发时按第 7.7 节返回任务最新状态，此时 `goal_status` 可以为终态。
- `goal.cancel` 的 `ok: true` 表示任务已取消或此前已进入终态，并以 `goal_status` 与 `reason`（存在时）说明；取消不存在的任务以 `noop` 表示，见第 7.5 节。
- `ok: false` 表示请求未被受理或任务未启动，必须携带 `code`，且不得携带 `goal_status`。被拒绝的 `goal.start` 与 `goal.cancel` 不存在任务状态，不得伪造 `goal_status`。

处理规则：

- 协议层拒绝使用第 9 章登记的错误码。
- 业务失败必须在同一条 `ack` 中以业务码返回。服务端不得先返回 `ok: true`，再要求客户端从帧中推断失败。
- 无法在消费请求时同步判定的异步结果不得补发第二条 `ack`，必须通过 `frame` 或 `goal_event` 表达。
- 同一 `id` 重发时，返回上次 `ack`，包括业务失败结果。`goal.start` 重发按第 7.7 节返回最新状态。
- `ack` 与帧的相对顺序见第 8.6 节。

### 8.3 `goal_event`

**方向：** 服务端 → 客户端
**适用状态：** 已加入
**响应：** 无

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"goal_event"` |
| `actor` | string | 是 | 任务所属 Actor |
| `goal_id` | string | 是 | 任务实例标识 |
| `status` | string | 是 | `running`、`succeeded`、`failed`、`cancelled` 之一 |
| `reason` | string | 否 | 终态原因，小写 `snake_case` |
| `progress` | number | 否 | 0 至 1。仅进度事件使用 |

发送规则：

- 任务进入任一终态时，服务端必须发送一条 `status` 为终态的 `goal_event`。失败或游戏主动取消时，应当包含 `reason`。
- `status` 为 `running` 的进度事件可以发送，也可以仅通过帧的 `goals` 表达进度。两者均不发送合法。
- 进度不得替代终态事件。
- 终态事件仅发送给任务所属 Actor 的当前连接，不补发历史事件。
- 断线期间结束的任务通过 `joined` 判定：`goal_id` 在 `finished_goals` 中表示已终态；在 `goals` 中表示仍在运行；两者均不存在且 `session_id` 已变化表示任务随游戏重启作废；两者均不存在且 `session_id` 未变化表示未收到或已超出保留窗口，结果未知。

### 8.4 `warn`

**方向：** 服务端 → 客户端
**适用状态：** 已加入
**响应：** 无

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"warn"` |
| `actor` | string | 是 | 被丢弃消息所属 Actor |
| `action` | string | 是 | 被丢弃消息的动作名 |
| `code` | string | 是 | 丢弃原因码。见第 7.3.3 节 |
| `count` | integer | 是 | 合并窗口内被丢弃消息的数量。必须为正整数 |
| `exposed_name` | string | 条件必填 | `code` 为 `not_controllable` 时必须出现，为该 Actor 当前 `exposed.name`。见第 9.4 节 |
| `actions` | string[] | 条件必填 | `code` 为 `not_controllable` 时必须出现，为该 Actor 当前合法动作。见第 9.4 节 |
| `param_path` | string | 条件必填 | `code` 为 `invalid_params` 时必须出现，指出不合规参数位置。见第 9.4 节 |
| `message` | string | 否 | 人类可读诊断说明。客户端不得依赖其文本判定错误类型 |

同一 `(actor, action, code)` 在 1000 毫秒窗口内必须合并计数，窗口结束时发送一条汇总；合并期间必须刷新为最新的恢复字段与活跃连接目标，避免重连或切局面后发出陈旧载荷。`warn` 是诊断信号，用于汇总被丢弃的 `signal` 及未通过校验的 `thought`（此时 `action` 固定为保留名 `"$thought"`）。服务端不得因 `warn` 断开连接或降低服务等级。客户端收到 `warn` 后应当修正发送内容。

### 8.5 `slot`

**方向：** 服务端 → 客户端
**适用状态：** 已加入，且 Co-Pilot 扩展已启用
**响应：** 无

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"slot"` |
| `channel` | string | 是 | 控制通道名 |
| `owner_actor` | string \| null | 是 | 当前控制者。`null` 表示无主 |
| `priority` | number | 是 | 当前控制优先级 |

`slot` 属于 Co-Pilot 扩展。Core 实现不得发送 `slot`。其完整语义随 Co-Pilot 扩展定义。

### 8.6 消息排序

同一连接上的消息按 WebSocket 顺序交付。服务端必须满足下列排序与合并规则：

- 在某请求的 `ack` 之后发送的任何 `frame`，必须包含该请求的结果。服务端不得在 `ack` 之后发送该请求执行前生成的旧帧。
- 在任务终态 `goal_event` 之后发送的任何 `frame`，必须包含该终态。服务端不得在终态 `goal_event` 之后发送该终态发生前生成的旧帧。
- 启用 `dynamic_actions` 时，`actions_updated` 同样构成排序屏障：服务端必须丢弃该 Actor 在变更前尚未发送的旧帧，并在 `actions_updated` 之后发送已反映最新动作集的新帧。
- 同一 Actor 的 `frame.seq` 单调不减。客户端必须丢弃 `seq` 小于已处理最大值的帧，并只保留最新状态。
- 服务端可以合并或丢弃同一 Actor 尚未发送的旧 `frame`，仅保留最新一帧；不得主动合并或丢弃 `ack`、`goal_event`、`warn`、`error`、`actions_updated`、`handoff` 或 `thought_event`（仅在极端缓冲溢出时允许按有界队列策略丢弃最旧的 `thought_event` 并发送 `$system` 通知）。全知观战模式下，同批次刷新时全知 `frame` 必须先于对应的 `thought_event` 发送，避免思考流抢跑剧透。被合并覆盖的旧帧若已推进 `seq`，保留的最新帧的 `seq` 不得小于被覆盖帧的 `seq`，客户端以最新帧为准。「推进必推帧」的要求由该最新帧满足。帧合并不得违反本节前三条：`ack`、终态 `goal_event` 或 `actions_updated` 之后保留并发送的帧必须已经包含对应结果、终态或动作变更。

## 9. 错误处理

### 9.1 错误表达位置

| 位置 | 用途 |
|---|---|
| `error.code` | 握手期错误与 Session 运行期错误 |
| `ack.code` | `act`、`goal.start`、`goal.cancel` 的协议层拒绝与业务失败 |
| `warn.code` | 被丢弃 `signal` 的原因汇总 |
| `goal_event.reason`、`ack.reason` | 任务终态原因 |

错误表达位置的判定顺序见第 7.1 节。构造不出 `ack` 或 `warn` 的错误一律以 `error` 表达。

### 9.2 握手期与运行期错误

- 握手期错误：发送一条 `error` 后关闭连接。
- 运行期错误：发送 `error` 或 `ack`，不关闭连接。
- `message_too_large` 必须关闭连接。
- 鉴权失败的延迟与拒绝规则见第 10.2 节。

### 9.3 错误码登记表

新协议错误码必须先登记在本表，方可使用。

| 错误码 | 层 | 触发条件 | 表达位置 | 关闭连接 |
|---|---|---|---|---|
| `version_mismatch` | Session | 客户端主版本不受支持 | `error.code` | 是 |
| `malformed` | Session / 输入 | 缺少必填字段、类型错误、互斥字段混传、`tokens` 重复、首条消息不是 `join`、已加入后重复 `join`、客户端未知 `type` | `error.code`、`ack.code`、`warn.code` | 握手期是，运行期否 |
| `actor_unauthorized` | Session / 输入 | `token` 无效或失效、`actor` 未注册、越权或已被接管、观战端发送操控/思考消息 | `error.code`、`ack.code`、`warn.code` | 握手期是，运行期否 |
| `auth_required` | Session（`auth` 扩展） | 服务端要求握手鉴权但缺失 `auth`，或 `auth.scheme` 不受支持 | `error.code` | 是 |
| `auth_failed` | Session（`auth` 扩展） | `auth` 凭据验签失败、角色无权限或来源处于鉴权限频封禁期 | `error.code` | 是 |
| `room_full` | Session | 无可用 Actor 槽位、无可用观战席，或 `count` 超过上限 | `error.code` | 是 |
| `message_too_large` | Session | 单条消息超过 `max_message_size` | `error.code` | 是 |
| `internal_error` | Session | 服务端内部异常 | `error.code` | 按握手期或运行期规则 |
| `id_conflict` | 输入 | 去重窗口内以新 `id` 复用 `goal_id` | `ack.code` | 否 |
| `unknown_action` | 输入 | 动作未在 `action_defs` 中注册 | `ack.code`、`warn.code` | 否 |
| `extension_disabled` | 输入 / 扩展 | 目标扩展未启用（如未开启 `thought` 时上行思考消息） | `warn.code` | 否 |
| `invalid_params` | 输入 | 参数或数值非法、`delta` 型 `signal` 携带 `ttl_ms` | `ack.code`、`warn.code` | 否 |
| `not_controllable` | 输入 | 动作不在 Actor 当前暴露清单中 | `ack.code`、`warn.code` | 否 |
| `seq_stale` | 输入 | `strict_seq` 动作的 `state_seq` 缺失或不等于该 Actor 的 `current_seq` | `ack.code` | 否 |
| `noop` | 输入 | 取消不存在的任务。非错误 | `ack.code`，与 `ok: true` 同时出现 | 否 |

### 9.4 错误恢复载荷

`ack`、`error` 与 `warn` 可以携带恢复字段。下列错误码必须携带对应字段：

| 错误码 | 必须携带 | 说明 |
|---|---|---|
| `seq_stale` | `current_seq` | 该 Actor 的 `current_seq`，客户端可据此重新决策 |
| `not_controllable` | `exposed_name`、`actions` | 该 Actor 当前局面名与当前合法动作 |
| `invalid_params` | `param_path` | 不合规参数位置。`act` 与 `goal.start` 填 `params` 内路径，例如 `params.target_id`，无法定位到具体字段时为 `params`；`signal` 没有 `params`，填 `value` 或 `ttl_ms`。可以另带 `message` 说明 |

`room_full` 可以携带 `retry_after_ms`；`auth_required` 可以携带 `schemes` 公布受支持的鉴权方案；`auth_failed` 在触发限频时可以携带 `retry_after_ms`，但不得携带其他凭据诊断信息。批量 `tokens` 失效的 `error` 必须携带 `token_index`，见第 5.1 节。`actor_unauthorized` 不得携带额外恢复信息，以防枚举 Actor 或凭据状态；`token_index` 是该禁令的唯一例外。

### 9.5 游戏业务错误码

游戏业务错误码与终态原因必须为小写 `snake_case`，通过 `ack.code`、`ack.reason` 或 `goal_event.reason` 返回。协议不为业务码设置保留字。业务码的登记与枚举方式尚未确定，见附录 B。

## 10. 安全与信息隔离

### 10.1 Actor 隔离

- 每个 Actor 必须拥有独立的暴露清单、去重窗口与任务集合。`"spectator"`、`"spectator_omniscient"` 与 `"$system"` 为协议保留标识，普通 Actor 槽位严禁声明使用这三个名称。
- 帧与事件必须按 Actor 发送。服务端不得把某 Actor 的 `token` 发送给其他 Actor。
- 客户端仅可操作其连接绑定的 Actor。越权操作必须返回 `actor_unauthorized`，且该错误不得携带额外恢复信息。
- 每个 Actor 拥有独立的 `current_seq`。某 Actor 的决策局面变化不得使其他 Actor 的 `strict_seq` 指令过期。
- 设备实例标识只允许保留在 Host 内部。服务端不得在线格式输入、输出、`state` 或观战帧中携带设备实例标识，也不得把该标识发送给 agent 客户端或观战者。

`state` 必须满足信息对等：仅包含该 Actor 可见的信息。隐藏真值、随机种子（`seed`）、内部类名、引擎内部名、设备实例标识（`device_id`、`device_instance_id`），以及 `debug_*`、`_internal_*`、`omniscient_*`、`god_view` 等调试或全知字段不得进入玩家帧或公开观战帧。不可信文本的位置与处理见第 8.1 节。

`destructive` 为 `true` 的动作默认不得暴露，见第 6.2 节。已释放或被踢除的 `actor` 名称在同一 Session 内不得复用，见第 4.4 节与第 4.6 节。

### 10.2 `token`、`auth` 保密与鉴权限频

- 客户端与服务端必须将 `token` 与 `auth.credential` 作为凭据保密，不得写入公开日志或 URL 查询参数。
- 回环来源握手鉴权失败（`auth_failed` 或 `actor_unauthorized`）时，服务端必须延迟 1 秒再返回 `error` 并关闭连接，不得对回环来源做来源级封禁。
- 非回环来源在 1 分钟内鉴权失败达到 5 次后，服务端必须拒绝该来源的新连接 60 秒（返回 `auth_failed` 并可携带 `retry_after_ms`）。
- 缺失 `auth` 或 `scheme` 不匹配返回的 `auth_required` 不计入限频封禁；客户端已通过有效 `auth` 鉴权但在游戏重启后批量重连旧 `tokens` 触发 `actor_unauthorized` 时，不得计入非回环限频封禁。

### 10.3 跨网加入

跨网传输必须满足第 3.4 节（显式开启且使用 `wss://`），并应当启用第 11.6 节定义的 `auth` 扩展以完成首次加入与跨服入场鉴权。

### 10.4 观战扩展隔离

只读公开观战见第 11.5 节；Actor 上行思考流与分级全知观战见第 11.7 节。无论采用何种观战模式，观战帧仍只认 Actor，严禁携带 `seed`、`_internal_*`、`debug_*` 或任何设备实例标识。

## 11. 扩展与兼容性

### 11.1 主版本

`v` 仅表示主版本。破坏性变更必须提升主版本。服务端不支持客户端主版本时，必须返回 `version_mismatch` 并关闭连接。`joined.v` 返回服务端主版本。协议不协商次版本。

### 11.2 同主版本演进

同一主版本内仅允许 additive 演进：增加可选字段、增加新消息类型、增加新错误码。未知字段与服务端未知消息的处理见第 2.5 节。

### 11.3 能力广告与扩展启用

- 客户端通过 `join.extensions` 请求扩展。
- 服务端通过 `joined.capabilities` 广告实际启用状态。
- 未广告或广告为 `false` 的扩展未启用，客户端不得使用。
- 请求未启用扩展不构成错误。

观战思考流、意图流、回放、增量帧与 Co-Pilot 抢控均属于扩展，不属于 Core。

### 11.4 Co-Pilot 扩展状态

Co-Pilot 是多台终端抢控同一 Actor 槽位的可选扩展，当前状态为未来方向，暂缓实现，不属于 Core。多台设备绑定不同 Actor 不属于 Co-Pilot。同一 Actor 的多设备来源标识只允许在 Host 内部用于仲裁，不得进入线格式、游戏逻辑或观战帧。其设计拆分与暂缓原因见 [`../docs/adr/0002-slim-in-core-and-extract-copilot.md`](../docs/adr/0002-slim-in-core-and-extract-copilot.md)。

重新启动 Co-Pilot 设计前，必须先解决下列已知问题：

1. 同优先级先占者持续续约导致后到者无法取得控制权，且无破平路径；
2. `state` 型信号收到即视为活跃，默认值续约可锁死低优先级终端；
3. 被压制信号在控制者释放后无新消息自动生效；
4. `delta` 型信号仲裁与断连后控制者释放未定义；
5. 扩展终态超出 Core 三种终态时，`ack` 将出现未声明的值。

### 11.5 Spectator 只读观战扩展（`spectator`）

`spectator` 扩展允许只读客户端在不占用 Actor 槽位、不获取 `token` 的前提下旁路接收公开语义帧。

- **握手申请（`join`）**：客户端携带 `"role": "spectator"` 与 `"extensions": ["spectator"]`。`"role": "spectator"` 不得与 `token`、`tokens` 或 `count` 同时出现（违反时返回 `malformed`）；未知 `role` 值同样返回 `malformed`。
- **握手响应（`joined`）**：服务端支持观战时在 `capabilities` 中广告 `"spectator": true`，并在 `limits` 中返回 `max_spectators`。观战连接收到的 `joined` 携带 `"role": "spectator"` 与 `"actors": []`，随后立即收到一帧初始只读 `frame`。若服务端未启用或观战席已满，必须返回 `room_full` 并关闭连接。
- **信息隔离与推送**：观战帧的 `actor` 固定为 `"spectator"`，`exposed.actions` 固定为 `[]`。`state` 仅包含允许公开观战的信息（严禁包含任何玩家私密手牌、未翻开真值、随机种子或设备实例标识）。
- **只读约束**：观战连接发送 `sync` 时，服务端返回最新观战帧且不得推进 `seq`；发送 `leave` 时仅关闭本观战连接，不得影响或退席任何 Actor。观战连接发送任何操控或思考消息（`act`、`signal`、`goal.start`、`goal.cancel`、`thought`）必须返回运行期 `error`（`code: "actor_unauthorized"`），不关闭连接且不得转发给 Host。

### 11.6 Auth 通用握手鉴权扩展（`auth`）

`auth` 扩展为跨网自托管服、平台护照验签、指定座位绑定及全知观战授权提供不透明握手鉴权，不向协议 Core 引入具体业务身份概念（仍维持驱动者盲视）。

- **握手请求（`join`）**：允许携带 `auth: { "scheme": string, "credential": string }`（均为非空字符串），可与 `token` / `tokens` / `count` / `role` 并存。
- **方案发现与失败语义**：
  - 服务端要求鉴权但缺失 `auth`，或 `auth.scheme` 不在支持列表中时，必须返回握手期 `error`（`code: "auth_required"`，可附 `schemes: string[]`）并关闭连接；此错误不计入第 10.2 节限频封禁。
  - 凭据验签失败或请求的角色超出授权范围时，必须返回握手期 `error`（`code: "auth_failed"`）并关闭连接，适用第 10.2 节回环延迟与非回环限频规则。
- **座位绑定与重启豁免**：验签回调可限定允许的角色（含是否允许 `spectator_omniscient`）及允许绑定的 Actor 槽位集合。携带有效 `auth` 的网关在游戏重启后批量重连旧 `tokens` 遇到 `actor_unauthorized` 时，豁免非回环限频封禁，便于按 `token_index` 安全清理失效凭据。
- **能力广告**：服务端支持鉴权时在 `joined.capabilities` 广告 `"auth": true`。

### 11.7 Thought 上行思考流与分级全知观战扩展（`thought` & `spectator_omniscient`）

本节定义两个正交扩展：`thought` 面向 Actor 上报内心独白，`spectator_omniscient` 面向经授权的观战端接收玩法隐藏状态与思考流。

#### 11.7.1 `thought`（Actor 上行思考）

- **消息格式（客户端 → 服务端，无 `ack`）**：`{ "type": "thought", "actor"?: string, "text": string, "ref_id"?: string, "seq"?: integer }`。`text` 必须为非空字符串且长度不超过 `joined.limits.max_thought_length`。
- **隔离与降级**：服务端严禁将任何 `thought` 内容写入玩家 `frame.state` 或公开观战帧。文本为空、超长或字段类型非法时，服务端必须丢弃并通过 `warn`（`action: "$thought"`，`code: "invalid_params"`）汇总报告；扩展未启用时必须返回 `code: "extension_disabled"`，均不得断开连接。观战连接发送 `thought` 必须返回运行期 `error`（`code: "actor_unauthorized"`）。

#### 11.7.2 `spectator_omniscient`（分级全知观战）

- **握手申请与降级**：客户端以 `"role": "spectator"` 且 `extensions` 同时包含 `"spectator"` 与 `"spectator_omniscient"` 发起握手。非回环部署启用全知观战时必须同时启用 `auth` 鉴权。若服务端未启用或连接未获全知授权，服务端可静默降级为公开只读观战，并在 `joined.capabilities` 广告 `"spectator_omniscient": false`。
- **视图声明（`joined.spectator_view`）**：观战握手 `joined` 携带 `spectator_view: { "mode": "public" | "omniscient", "release_policy": "live" | "delayed" | "post_match", "delay_ms": integer }`。
- **服务端强制反作弊水位线**：
  - `live`（`delay_ms: 0`）：实时推送全知 `frame`（`actor: "spectator_omniscient"`）与 `thought_event`。
  - `delayed`（`delay_ms > 0`）：服务端缓冲全知帧与思考事件，直至单调时钟跨越 `delay_ms` 后释放；在尚未释放任何全知帧的等待期，服务端可同步转发公开观战帧避免观战席空白。观战端调用 `sync` **只得返回最新已释放的帧**（尚未释放任何全知帧时回退为公开观战帧），严禁通过 `sync` 旁路提前读取未到期底牌。
  - `post_match`：对局锁定期间仅向全知观战端推送公开观战帧；对局结束并由游戏侧显式解锁后，服务端释放最终全知帧并按时间顺序流式下发缓冲的 `thought_event`。
- **下行消息 `thought_event`**：`{ "type": "thought_event", "actor": string, "text": string, "emitted_ms": integer, "seq"?: integer, "ref_id"?: string }`，不参与合并丢弃，且同批刷新时不得抢跑于对应全知 `frame`。仅在极端有界缓冲溢出时，服务端按最旧优先丢弃并可额外下发 `"actor": "$system"` 的 `thought_event` 指示丢弃条数。
- **全知帧隔离底线**：全知帧允许包含玩法隐藏信息（如底牌、阵营），但仍严禁包含 `seed`、`debug_*`、`_internal_*`、`device_id` 或 `device_instance_id`。

### 11.8 Dynamic Actions 动态动作集扩展（`dynamic_actions`）

`dynamic_actions` 扩展允许服务端在单条 WebSocket 会话内，按 **Actor 作用域**动态新增、更新或卸载动作定义（适用于 UGC 卡带切桌、大厅与子玩法叠加等低频上下文切换）。

- **消息格式（服务端 → 客户端）**：`{ "type": "actions_updated", "actor": string, "current_seq"?: integer, "upsert"?: object, "remove"?: string[], "replace"?: boolean }`。
  - 至少包含 `upsert`、`remove` 或 `replace: true` 之一；`replace: true` 与 `remove` 互斥。若同一条消息同时包含 `remove` 与 `upsert` 且存在同名动作，实现必须先执行 `remove` 再执行 `upsert`。
  - `upsert` 中每条定义必须符合第 6 章动作定义与受限 JSON Schema 校验规则，`upsert` 为空对象或 `remove` 为空数组均视为非法。
  - 建议携带 `current_seq`（变更推进后的最新帧号），以便客户端在紧随新 `frame` 抵达前即保持帧号同步，避免无谓 `seq_stale`。
- **AX 护栏与不变量**：
  - **禁止替代 `exposed`**：本消息仅用于载入/卸载子玩法或上下文，回合合法性切换仍必须走 `exposed.actions`，避免高频变更破坏客户端/大模型缓存。
  - **卸载与破坏性降级必归零**：被移除、类型不兼容重定义，或在未显式允许破坏性暴露时被原地 `upsert` 为 `destructive: true` 的动作若位于该 Actor 的 `exposed.actions` 中，服务端必须同步移出；若为 `state` 型 `signal`，必须立即归零（压制松开边沿）并通知本地后端清除 Toggle。
  - **排序屏障与帧推进**：`actions_updated` 必须作为第 8.6 节排序屏障丢弃更早未发旧帧，并推进该 Actor 的 `current_seq` 后紧随发送最新 `frame`。
  - **重连同步**：若某 Actor 存在偏离会话基础 `action_defs` 的动态动作集，重连时的 `joined.actors[].action_defs` 必须返回该 Actor 当前生效的完整动作表。

### 11.9 Handoff 跨服/跨实例移交扩展（`handoff`）

`handoff` 扩展允许服务端在先建后断（Make-Before-Break）语义下引导客户端将某 Actor 移交至另一个 GameJack Host（如跨自托管服务器跳转或独立卡带进程）。

- **消息格式（服务端 → 客户端）**：`{ "type": "handoff", "actor": string, "target_uri": string, "auth"?: { "scheme": string, "credential": string }, "expires_ms"?: integer, "reason"?: string }`。`target_uri` 必须为 `ws://` 或 `wss://` 地址。
- **先建后断语义**：源服务端发送 `handoff` 后不得立即释放或踢除原 Actor 槽位。客户端应当先向 `target_uri` 建立连接并完成 `join` 握手，确认收到目标端 `joined` 后，再向源服务端发送 `leave`；若目标端连接失败或被拒，源槽位保持完好可用。
- **防 SSRF、过期与防死循环安全红线**：
  - 来自非回环远程服务端的 `handoff`，客户端**必须拒绝**指向明文 `ws://`、回环地址（`127.0.0.1`、`::1`、`localhost`）或任意非公网全局可路由 IP（`not ip.is_global`，含私有内网、链路本地、CGNAT `100.64.0.0/10` 与未指定地址）的 `target_uri`；对域名目标必须在连接前进行 DNS 解析并校验全部解析 IP，解析失败按 fail-closed 拒绝。
  - 携带 `expires_ms` 时，客户端应在发起目标连接前校验相对接收时刻是否已超时；超时则留在原连接不得断开。
  - 跨主机名跳转应当经客户端白名单或授权人确认；客户端必须限制连续移交频率（建议 60 秒内不超过 3 次），防止恶意互相重定向死循环。
  - `handoff` 属于客户端/网关层连接编排消息，不应当直接作为工具参数暴露给驱动者模型。

## 12. 一致性

### 12.1 客户端一致性要求

符合本规范的客户端必须：

- 以 `join` 作为连接后的第一条消息；
- 忽略未知字段与服务端未知 `type` 消息；
- 在同一 `session_id` 内不重复使用 `id` 与 `goal_id` 表示不同请求或任务；
- 仅使用 `joined.capabilities` 广告启用的扩展；
- 把 `state.untrusted` 的内容当作数据处理，不得当作指令执行；
- 不得仅因破坏性动作已暴露就自行执行，必须有授权人 / 人类用户的明确授权；LLM、终端或 Actor 自身的意图不构成该授权；
- 发送 boolean 按住状态 `true` 后，在需要持续按住期间于 `ttl_ms` 到期前刷新；松开时发送 `false` 或以 `ttl_ms <= 0` 撤销；
- 丢弃 `seq` 小于已处理最大值的帧，只保留最新状态；
- 保密保存 `token`。

客户端应当在正常退出时发送 `leave`。

### 12.2 服务端一致性要求

符合本规范的服务端必须：

- 默认仅监听回环地址，并满足第 3.4 节的传输与 `Origin` 白名单要求；
- 为每个 Actor 独立维护 `current_seq`、暴露清单、去重窗口与任务集合；
- 在 `action_defs` 中为每个动作下发 `description`，为 `act` 与 `goal` 动作下发 `params` 参数模式，并按模式校验参数；
- 对每条 `act`、`goal.start`、`goal.cancel` 恰好返回一条 `ack`，且该 `ack` 之后发送的任何帧都包含该请求的结果；
- 对每个任务终态发送 `goal_event`，且终态事件之后发送的任何帧都包含该终态；
- 实施暴露门控、幂等去重与按 Actor 的 `strict_seq` 校验；
- 按第 9.4 节为错误携带恢复字段；
- 在断开、`leave` 与踢除时归零对应 Actor 的 `signal`；
- 对本地设备与网络终端执行同一暴露门控、动作校验与 FIFO / 逻辑帧消费语义；本地设备拔出或解绑时归零其保持的 `signal`，包括 boolean 按住状态；
- 不在线格式、`state` 或观战帧中暴露设备实例标识；
- 按第 9.3 节登记表使用协议错误码。

### 12.3 一致性测试范围

一致性样本位于 [`conformance/`](conformance/README.md)，分为合法样本与非法样本。样本覆盖消息结构与可由单条消息判定的约束。依赖连接状态、暴露清单、动作模式或时序的规则不能仅由单条样本判定，必须通过行为测试验证。行为测试至少必须覆盖：本地设备与网络终端走同一暴露门控和 FIFO；boolean 按住状态在松开、租约到期、断开、`leave`、踢除、设备拔出或解绑时归零；设备实例标识不进入线格式、`state` 或观战帧。

### 12.4 当前实现状态

截至 `2027-01-03`（Python 参考 SDK `1.0.0a2`），本规范的 Core 全部要求与 6 项可选扩展均已完成参考实现、JSON Schema 校验与一致性测试（63 份官方单消息样本 + 62 项单元与端到端行为测试全量通过）。参考 SDK 中所有可选扩展默认关闭（`False`），需由宿主按需显式开启（opt-in）：

- **Core（`v="1"` 冻结基线）**：按 Actor 独立维护 `current_seq` / 暴露门控 / 去重窗口 / 任务集合；`goal.cancel` 免门控；`leave` / 断线 / 踢除与 `actor` 同 Session 不复用；`action_defs` 参数模式校验与破坏性动作默认不暴露；`OutPipeline` 排序屏障与 `warn` 窗口聚合；`state` 信息对等与 `state.untrusted` 隔离；本地设备与网络终端共用 FIFO 门控；boolean 按住归零；回环 1s 鉴权延迟与非回环 5 次/60s 限频。
- **已实现扩展**：`spectator`（§11.5）、`auth`（§11.6）、`thought` 与 `spectator_omniscient`（§11.7）、`dynamic_actions`（§11.8）、`handoff`（§11.9）。
- **暂缓扩展**：`copilot`（§11.4）暂无实现与测试，服务端固定广告 `"copilot": false`。
- **尚未定义的后续方向**：多模态按需拉图（`vision`）、增量帧（`delta_frame`）与附录 B 剩余待定项（`TBD-6` / `TBD-8` / `TBD-9` / `TBD-10`）。

版本治理与 Core 冻结策略见 [`../docs/adr/0003-versioning-and-extension-policy.md`](../docs/adr/0003-versioning-and-extension-policy.md)。

## 附录 A. 完整消息示例（非规范性）

### A.1 首次加入

```json
{ "type": "join", "v": "1", "client_info": { "name": "Agent-Alpha", "version": "1.0" } }
```

```json
{
  "type": "joined",
  "v": "1",
  "session_id": "ses_9f8e7d6c5b4a3928",
  "game": { "name": "my-rpg", "version": "0.3.1" },
  "actors": [
    {
      "actor": "ai_1",
      "current_seq": 1042,
      "token": "tok_9f8e7d6c5b4a39281706f5e4d3c2b1a0",
      "exposed": { "name": "combat", "actions": ["combat.attack", "combat.charge_bow", "camera.look_delta", "locomotion.move", "locomotion.move_to"] },
      "goals": [],
      "finished_goals": []
    }
  ],
  "action_defs": {
    "locomotion.move": { "kind": "signal", "mode": "state", "value_type": "vec2", "default": [0.0, 0.0], "max_ttl_ms": 5000, "description": "移动摇杆。分量为无量纲比例，范围 -1 至 1；[向右为正, 向前为正]" },
    "camera.look_delta": { "kind": "signal", "mode": "delta", "value_type": "vec2", "description": "转动视角。单位为度；[向右为正, 向上为正]" },
    "combat.attack": { "kind": "act", "strict_seq": true, "description": "用剑攻击一个敌人，消耗 10 MP", "params": { "type": "object", "required": ["target_id"], "properties": { "target_id": { "type": "string", "description": "目标敌人标识" } }, "additionalProperties": false } },
    "locomotion.move_to": { "kind": "goal", "description": "寻路移动到目标坐标", "params": { "type": "object", "required": ["x", "y"], "properties": { "x": { "type": "number", "description": "目标横坐标，单位为米" }, "y": { "type": "number", "description": "目标纵坐标，单位为米" } }, "additionalProperties": false } },
    "combat.charge_bow": { "kind": "signal", "mode": "state", "value_type": "number", "default": 0, "description": "弓箭蓄力比例，无量纲，范围 0 至 1；发送 ttl_ms: 0 撤销蓄力并归零" },
    "save.delete": { "kind": "act", "destructive": true, "description": "删除当前存档，不可恢复", "params": { "type": "object", "properties": {}, "additionalProperties": false } }
  },
  "capabilities": { "copilot": false },
  "limits": { "max_message_size": 1048576, "max_actors_per_join": 8 }
}
```

### A.2 重连

```json
{ "type": "join", "v": "1", "token": "tok_9f8e7d6c5b4a39281706f5e4d3c2b1a0" }
```

### A.3 `act` 与 `ack`

```json
{ "type": "act", "id": "r_01", "action": "combat.attack", "params": { "target_id": "enemy_2" }, "state_seq": 1042 }
```

```json
{ "type": "ack", "actor": "ai_1", "id": "r_01", "ok": true }
```

### A.4 `signal`

```json
{ "type": "signal", "action": "locomotion.move", "value": [0.0, 1.0], "ttl_ms": 200 }
```

```json
{ "type": "signal", "action": "combat.charge_bow", "ttl_ms": 0 }
```

```json
{ "type": "signal", "action": "camera.look_delta", "value": [12.5, -3.0] }
```

### A.5 `goal.start` 至终态

```json
{ "type": "goal.start", "id": "r_02", "goal_id": "g_01", "action": "locomotion.move_to", "params": { "x": 12.5, "y": 4.0 } }
```

```json
{ "type": "ack", "actor": "ai_1", "id": "r_02", "ok": true, "goal_id": "g_01", "goal_status": "running" }
```

```json
{ "type": "goal_event", "actor": "ai_1", "goal_id": "g_01", "status": "failed", "reason": "path_blocked" }
```

### A.6 断线后重连判定

重连后的 `joined.actors[]` 同时包含运行中任务与已终态任务：

```json
{
  "actor": "ai_1",
  "current_seq": 1042,
  "token": "tok_9f8e7d6c5b4a39281706f5e4d3c2b1a0",
  "exposed": { "name": "combat", "actions": ["combat.attack"] },
  "goals": [
    { "goal_id": "g_01", "action": "locomotion.move_to", "status": "running", "progress": 0.4 }
  ],
  "finished_goals": [
    { "goal_id": "g_00", "action": "locomotion.move_to", "status": "failed", "reason": "path_blocked" }
  ]
}
```

## 附录 B. 待定事项登记表

下列事项尚未确定。实现不得把本表中的候选方向当作规范要求。

| 编号 | 事项 | 当前状态 |
|---|---|---|
| TBD-5 | 跨网首次加入鉴权 | **已关闭（2027-01-02）**：由第 11.6 节 `auth` 扩展与第 10.2 节已鉴权网关重启限频豁免解决 |
| TBD-6 | 帧体积预算 | 未定义字节或 token 预算、截断标记与分页方式 |
| TBD-8 | 去重窗口保证 | 60 秒或 1000 条仅为建议，保留下限未定义 |
| TBD-9 | 业务错误码登记与枚举 | 业务码格式已定义，登记位置与可发现性未定义 |
| TBD-10 | 实时约束发现 | 冷却、资源、距离等实时边界未通过协议下发 |
| TBD-12 | 观战扩展隔离 | **已关闭（2027-01-02）**：由第 11.5 节 `spectator` 与第 11.7 节 `thought` / `spectator_omniscient`（含 `delayed` / `post_match` 水位线隔离）解决 |

## 附录 C. 参考资料

- BCP 14：RFC 2119 与 RFC 8174，要求关键词定义。
- Debug Adapter Protocol Specification：消息分类、生命周期与一致性组织方式。
- Game Agent Bridge Protocol（GABP）：规范、Schema、示例与一致性样本的文档分工。
- Model Context Protocol Specification：生命周期与能力协商的规范写法。
