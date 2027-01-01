# GameJack 协议规范

| 项目 | 内容 |
|---|---|
| 协议名称 | GameJack |
| 线版本 | `"2"`（仅主版本） |
| 文档状态 | 草案 |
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

本规范定义 GameJack 客户端与服务端之间的消息格式、连接生命周期、输入语义、输出语义、错误处理与一致性要求。GameJack 是开发阶段原生接入的通用操控与观测总线，面向 AI、手柄与无障碍设备等操作者。

本规范适用于实现 GameJack 客户端、服务端或多路复用网关的程序。

### 1.2 非目标

本规范不定义以下内容：

- 游戏玩法规则，包括暂停条件、任务超时、任务被输入打断的条件；
- 游戏状态对象 `state` 的字段；
- 游戏推帧节奏，但第 8.1 节规定的强制推帧时机除外；
- 人类用户界面的呈现方式；
- 多个操作者抢控同一对象的仲裁，该功能属于 Co-Pilot 扩展（见第 11.4 节）。

### 1.3 协议模型

| 角色 | 定义 |
|---|---|
| 客户端 | 发起 WebSocket 连接并发送 `join` 的程序 |
| 服务端 | 接受连接、维护 Actor 与游戏状态并发送输出消息的程序 |
| Actor | 一个独立操作者。每个 Actor 独立拥有暴露清单、去重窗口与任务集合 |
| Session | 服务端一次游戏进程或对局宿主的运行期。由 `session_id` 标识，游戏重启后 `session_id` 必须变化 |
| 网关 | 在一条连接上复用多个 Actor 的客户端 |

协议由三部分组成：

| 部分 | 职责 | 章节 |
|---|---|---|
| Session | 握手、Actor 注册与凭据、能力广告、限制、重连接管、主动离开 | 第 5 章 |
| 输入 | `act`、`signal`、`goal.start`、`goal.cancel` 的语义、暴露门控、幂等与帧号校验 | 第 7 章 |
| 输出 | `frame`、`ack`、`goal_event`、`warn` 的格式与发送时机 | 第 8 章 |

`ack` 属于输出消息。Session 不定义请求回执。

### 1.4 文档状态与版本

线版本字段 `v` 的值为字符串 `"2"`，仅表示主版本。版本演进规则见第 11 章。功能差异通过 `capabilities` 广告发现，不通过次版本号表达。

## 2. 规范约定

### 2.1 规范性与非规范性内容

除标明为非规范性的附录 A 与示例外，本规范正文均为规范性内容。示例不增加、不减少正文规定的要求。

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
| 决策局面 | 影响操作者下一步决策的游戏局面。回合、阶段、弹窗与暴露清单变化均属于决策局面变化 |
| `current_seq` | 服务端当前决策帧号。单调不减，切关不归零 |
| 终态 | `goal` 的 `succeeded`、`failed`、`cancelled` 三种结束状态 |
| 去重窗口 | 服务端为每个 Actor 保留已交付请求编号与已终态任务记录的时间或数量范围 |
| 接管 | 携带有效 `token` 的新连接取得某 Actor 的绑定，原连接对该 Actor 的绑定同时失效 |

### 2.4 标识符、时间与数值

- `actor`、`action`、`session_id`、`goal_id` 与请求 `id` 均为字符串。
- 错误码、终态原因与 `exposed.name` 必须为小写 `snake_case`。
- 协议时间统一使用现实单调毫秒，字段名以 `_ms` 结尾。实现不得把单调时钟冻结为常量。
- `signal.value` 中的数值必须为有限数。`NaN` 与无穷大为非法值。
- `progress` 为 0 至 1 之间的数字。

### 2.5 未知字段与未知消息

- 接收方必须忽略未知字段。
- 客户端收到服务端未知 `type` 的消息时，必须忽略该消息，不得因此断开连接。
- 服务端收到客户端未知 `type` 的消息时，必须按第 9 章返回 `malformed`。

## 3. 传输层

### 3.1 WebSocket 与 JSON 编码

- 协议消息必须通过 WebSocket 文本帧传输。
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
- 服务端必须校验非回环来源的 `Origin`。
- 跨网暴露必须由部署者显式开启，并且必须使用 `wss://`。

## 4. 连接生命周期

### 4.1 状态机

连接状态如下：

| 状态 | 进入条件 | 允许的客户端消息 |
|---|---|---|
| 未握手 | WebSocket 连接建立 | `join` |
| 已加入 | 服务端发送 `joined` | `sync`、`leave`、`act`、`signal`、`goal.start`、`goal.cancel` |
| 已关闭 | 任一方关闭连接，或握手失败后服务端关闭连接 | 无 |

未握手状态下收到 `join` 以外的消息时，服务端必须返回 `error` 并关闭连接。已加入状态下再次收到 `join` 时，服务端必须返回运行期 `malformed`，且不得关闭连接。

### 4.2 首次加入

客户端建立连接后发送的第一条消息必须是 `join`。服务端校验通过后必须发送 `joined`，并立即发送一帧 `frame`。首帧不推进 `current_seq`。

### 4.3 重连接管

重连接管遵循以下三条规则：

1. **以 `session_id` 区分闪断与重启。** 客户端应当保存最近一次 `joined.session_id`。重连后 `session_id` 相同时，游戏进程未重启，客户端按 `joined.actors[].goals` 接管运行中任务，并按 `finished_goals` 判定断线期间结束的任务，去重窗口延续。`session_id` 不同时，游戏已经重启，客户端必须清空本地状态缓存与 `goal_id` 历史，并按新对局处理。
2. **接管按 Actor 生效。** 携带有效 `token` 重连时，服务端必须仅把对应 Actor 的绑定切换到新连接，并使原连接对该 Actor 的绑定失效。原连接再为该 Actor 发送消息时，服务端必须返回 `actor_unauthorized`。原连接复用的其他 Actor 不受影响。原连接迟到的断开通知必须被忽略。
3. **凭据失效时重新加入。** `token` 无效或已经失效时，服务端必须返回 `actor_unauthorized` 并关闭连接。客户端应当丢弃该 `token`，并在不携带 `token` 的情况下重新发送 `join`。

服务端为每个 Actor 维护跨连接单调递增的内部代次。仅代次严格大于当前值的连接可以接管 Actor；低代次或重复代次注册必须被忽略。代次不出现在协议消息中，客户端不得传递代次。

### 4.4 主动离开

客户端发送 `leave` 后，服务端必须：

- 将该 Actor 的全部 `signal` 归零；
- 通知游戏该 Actor 已离开。运行中 `goal` 的继续、暂停或取消由游戏决定；
- 释放 Actor 槽位；
- 使对应 `token` 立即失效。

`leave` 不关闭连接。同一连接上的其他 Actor 不受影响。Actor 槽位的释放路径仅为 `leave` 与游戏重启。客户端应当在正常退出时发送 `leave`。

### 4.5 异常断开与游戏重启

确认 Actor 当前连接真实断开后，服务端必须：

- 将该 Actor 的全部 `signal` 归零；
- 通知游戏断开事件；
- 不得影响其他 Actor。

运行中 `goal` 的继续、暂停或取消由游戏决定。

游戏重启后，全部 `token` 失效，`session_id` 必须变化。

## 5. Session 消息

### 5.1 `join`

**方向：** 客户端 → 服务端
**适用状态：** 未握手
**成功响应：** `joined`
**失败响应：** `error`，随后关闭连接

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"join"` |
| `v` | string | 是 | 协议主版本。本规范为 `"2"` |
| `client_info` | object | 否 | 包含 `name` 与 `version`，均为字符串。仅用于日志与界面展示 |
| `token` | string | 否 | 单个 Actor 的重连凭据 |
| `tokens` | string[] | 否 | 非空数组。元素不得重复。用于网关批量重连 |
| `count` | integer | 否 | 正整数，默认 `1`。申请的新 Actor 数量 |
| `extensions` | string[] | 否 | 客户端请求启用的扩展名 |

处理规则：

- `token`、`tokens`、`count` 不得同时出现。违反时必须返回 `malformed`。
- 三者均不出现时，等价于申请 1 个新 Actor。
- `tokens` 含重复元素时，必须返回 `malformed`。
- `count` 超过 `joined.limits.max_actors_per_join`，或无可用 Actor 槽位时，必须返回 `room_full`。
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
| `current_seq` | integer | 是 | 当前已发布决策帧号 |
| `actors` | object[] | 是 | 非空数组。结构见下表 |
| `action_defs` | object | 是 | 动作字典。见第 6 章 |
| `capabilities` | object | 是 | 扩展名到布尔值的映射。见第 5.6 节 |
| `limits` | object | 是 | 服务端限制。见第 5.6 节 |

`actors[]` 每项包含：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `actor` | string | 是 | Actor 标识 |
| `token` | string | 是 | 该 Actor 的重连凭据。格式见第 5.7 节 |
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

服务端必须向对应 Actor 发送当前最新状态帧。`sync` 不得推进 `current_seq`，响应帧的 `seq` 必须等于当前 `current_seq`。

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

处理规则见第 4.4 节。指定不属于本连接的 `actor` 时，服务端必须返回 `actor_unauthorized`，且不得关闭连接。`leave` 后携带原 `token` 重连时，服务端必须返回 `actor_unauthorized`。

### 5.5 `error`

**方向：** 服务端 → 客户端
**适用状态：** 未握手或已加入
**响应：** 无

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `type` | string | 是 | 必须为 `"error"` |
| `code` | string | 是 | 小写 `snake_case` 错误码。见第 9 章 |
| `message` | string | 否 | 人类可读说明。客户端不得依赖其文本判定错误类型 |

握手期错误必须在发送 `error` 后关闭连接。运行期错误不得关闭连接。

### 5.6 `capabilities` 与 `limits`

`capabilities` 是服务端广告：键为扩展名，值为布尔值，表示该扩展是否已为本 Session 启用。键不存在或值为 `false` 时，扩展未启用，客户端不得假设其存在。当前已定义的扩展名仅为 `copilot`。未定义规范的扩展不得预占名称。

`limits` 包含：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `max_message_size` | integer | 是 | 单条消息字节上限。超过时返回 `message_too_large` 并关闭连接 |
| `max_actors_per_join` | integer | 是 | 单次 `join` 申请 Actor 的上限 |

### 5.7 `token`

- `token` 必须由服务端生成，必须包含至少 128 bit 密码学随机数，格式必须为 `tok_` 后接至少 32 位十六进制字符。
- `token` 不设过期时间。Session 生命周期即其有效边界，游戏重启后全部失效。
- 接管重连后，`joined.actors[].token` 必须返回同一 `token`。本阶段不轮换 `token`：新凭据若仅在 `joined` 中下发一次，`joined` 丢失将使客户端仅剩失效凭据，Actor 无法恢复。将来引入轮换时，原 `token` 必须保留有效，直至新 `token` 首次被成功使用。
- 鉴权失败限频规则见第 10.2 节。

## 6. 动作定义

### 6.1 `action_defs` 结构

`action_defs` 是以动作名为键的对象，在 `joined` 中一次性下发。每个值包含下列 6 个线格式字段：

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| `kind` | string | 是 | `"act"`、`"signal"`、`"goal"` 之一 |
| `mode` | string | 条件必填 | `kind` 为 `"signal"` 时必须出现，值为 `"state"` 或 `"delta"` |
| `default` | number \| number[] \| boolean | 否 | `signal` 归零默认值。缺省推导见第 6.3 节 |
| `max_ttl_ms` | integer | 否 | `state` 型 `signal` 的存活上限，默认 `5000` |
| `strict_seq` | boolean | 否 | 是否启用帧号校验，默认 `false` |
| `value_type` | string | 否 | `"number"`、`"bool"`、`"vec2"`、`"vec3"` 之一 |

动作名本身是字典键，不在值对象中重复出现。

### 6.2 `kind`、`mode` 与 `value_type`

- `kind` 决定动作对应的输入原语。
- `mode` 仅适用于 `signal`，决定其为状态型或增量型。客户端发送 `signal` 时不得传递 `mode` 作为模式选择依据，模式以 `action_defs` 为准。
- 声明 `value_type` 时，服务端必须按该类型校验 `signal.value`。未声明时，服务端只校验协议原语类型：布尔值、有限数或有限数数组。

`act` 与 `goal.start` 的 `params` 参数结构定义方式尚未确定，见附录 B。

### 6.3 默认值、`max_ttl_ms` 与 `strict_seq`

`default` 缺省时，按 `value_type` 推导：

| `value_type` | 推导默认值 |
|---|---|
| `bool` | `false` |
| `vec2` | `[0, 0]` |
| `vec3` | `[0, 0, 0]` |
| `number` 或未声明 | `0` |

`max_ttl_ms` 默认 `5000`。`strict_seq` 默认 `false`，语义见第 7.8 节。

### 6.4 线格式与实现字段映射

实现内部字段名不属于协议线格式。参考实现按下表映射：

| 线格式字段 | 实现字段 |
|---|---|
| 字典键 | `name` |
| `kind` | `kind` |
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

`actor` 未注册、不属于本连接或已被接管时，服务端必须拒绝该消息并返回 `actor_unauthorized`。`act` 与 `goal.*` 通过 `ack` 返回，`signal` 通过 `warn` 报告。

所有输入指令必须在下一个游戏逻辑帧生效。协议不提供延迟排程。按键防抖与摇杆死区不属于本规范。

服务端必须将输入指令、连接变化、暴露清单变化与任务终态放入同一 FIFO 队列，并在游戏主线程每个逻辑帧严格按到达顺序消费。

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
| `params` | object | 否 | 动作参数。无参数时可以省略 |
| `state_seq` | integer | 条件必填 | 动作启用 `strict_seq` 时必须出现。见第 7.8 节 |

`act` 不在 Actor 当前暴露清单中时，服务端必须拒绝并在 `ack` 中返回 `not_controllable`，不得执行该动作。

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
| `ttl_ms` | number | 条件必填 | `state` 型必须出现。`delta` 型不得出现 |

`signal` 不携带 `params`。

#### 7.3.1 `state` 型

- 发送后保持 `value`，同一逻辑帧内后到消息覆盖先到消息。
- `ttl_ms` 为存活时长。到期后必须按动作 `default` 归零。
- `ttl_ms` 超过动作 `max_ttl_ms` 时，服务端必须截断至上限。
- `ttl_ms <= 0` 表示显式撤销。此时 `value` 可以省略；出现时必须忽略，并按 `default` 归零。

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
- `actor` 未注册、越权或已被接管：`actor_unauthorized`；
- 消息格式非法：`malformed`。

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
| `params` | object | 否 | 动作参数。无参数时可以省略 |
| `state_seq` | integer | 条件必填 | 动作启用 `strict_seq` 时必须出现。见第 7.8 节 |

`goal.start` 不在 Actor 当前暴露清单中时，服务端必须拒绝并在 `ack` 中返回 `not_controllable`，不得启动任务。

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

### 7.6 暴露门控

- 暴露清单按 Actor 发布。未发布时默认为空集。
- `act` 与 `goal.start` 的动作不在当前暴露清单中时，必须拒绝并返回 `not_controllable`。
- `signal` 的动作不在当前暴露清单中时，必须丢弃并以 `not_controllable` 汇总为 `warn`。
- `goal.cancel` 是唯一不受暴露门控的输入消息。
- 某 `state` 型 `signal` 的动作从暴露清单移除时，服务端必须立即将其归零。暴露恢复后，该信号不得自动恢复移除前的值。
- 动作从暴露清单移除不得自动取消运行中 `goal`。任务的继续、暂停或取消由游戏决定。

### 7.7 幂等与去重

- 服务端必须按 Actor 保留已通过协议校验并交付游戏执行的请求 `id`。保留范围建议为最近 60 秒或 1000 条；该数值不是保证，见附录 B。
- 协议层拒绝（包括 `not_controllable`、`seq_stale`）与 `noop` 不得记入去重缓存。
- 已交付游戏执行的请求，即使业务判定失败，也必须记入去重缓存。
- 同一 `id` 重发时，服务端必须返回上次结果，不得重复执行。`goal.start` 重发为例外，见下条。
- 同一 `id` 且同一 `goal_id` 的 `goal.start` 重发时，服务端必须返回任务最新状态：运行中返回 `running`；去重窗口内已终态时返回终态与 `reason`。即使任务运行时间超过去重窗口，也必须返回 `running`，不得返回 `id_conflict`。
- `id` 与 `goal_id` 在同一 `session_id` 内对同一 Actor 不得重复用于不同请求或任务。客户端应当为编号添加随机前缀，或使用跨进程重启延续的持久化计数器。
- 每个任务实例必须使用新的 `goal_id`。在去重窗口内，以新 `id` 对运行中或刚结束的 `goal_id` 再次发送 `goal.start` 时，必须拒绝并返回 `id_conflict`。

### 7.8 `strict_seq` 与决策局面推进

- `current_seq` 仅在决策局面变化时推进。是否构成决策局面变化由游戏决定，回合变化、阶段变化、弹窗出现或消失、暴露清单变化均属于此类。
- `current_seq` 不得随逻辑帧自动推进。
- 推进 `current_seq` 时，服务端必须发送 `frame`。
- 动作未启用 `strict_seq` 时，服务端不校验 `state_seq`。
- 动作启用 `strict_seq` 时，`act` 与 `goal.start` 必须携带 `state_seq`，且其值必须严格等于当前 `current_seq`。缺失或不相等时，必须拒绝并返回 `seq_stale`。
- `goal.cancel` 不校验帧号。
- 客户端的 `state_seq` 取最近一帧的 `seq` 或 `joined.current_seq`。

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
| `seq` | integer | 是 | 发送时的 `current_seq`。单调不减，切关不归零 |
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
- `current_seq` 推进时，必须立即发送帧。
- 暴露清单的 `name`、`actions`、`deadline_ms` 任一变化时，必须推进 `current_seq` 并立即发送帧，不受降频影响。
- 决策局面未变化时，连续帧的 `seq` 相同合法。`seq` 跳号合法。客户端只比较大小，不得假设连续。
- `joined` 后必须立即发送首帧。`sync` 响应帧的规则见第 5.3 节。
- `state` 应当仅包含决策需要的字段。渲染细节、静态数据与可推导的冗余量不应当放入 `state`。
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
| `ok` | boolean | 是 | 请求结果。精确语义的未定部分见附录 B |
| `code` | string | 条件必填 | `ok` 为 `false` 时必须出现。小写 `snake_case`。`noop` 时与 `ok: true` 同时出现 |
| `goal_id` | string | 条件必填 | `goal.start` 与 `goal.cancel` 的 `ack` 必须出现，`noop` 除外 |
| `goal_status` | string | 条件必填 | `goal.start` 与 `goal.cancel` 的 `ack` 必须出现，`noop` 除外。值为 `running` 或终态 |
| `reason` | string | 否 | 终态原因，小写 `snake_case` |

处理规则：

- 协议层拒绝使用第 9 章登记的错误码。
- 业务失败必须在同一条 `ack` 中以业务码返回。服务端不得先返回 `ok: true`，再要求客户端从帧中推断失败。
- 无法在消费请求时同步判定的异步结果不得补发第二条 `ack`，必须通过 `frame` 或 `goal_event` 表达。
- 同一 `id` 重发时，返回上次 `ack`，包括业务失败结果。`goal.start` 重发按第 7.7 节返回最新状态。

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
- 断线期间结束的任务通过 `joined` 判定：`goal_id` 在 `finished_goals` 中表示已终态；在 `goals` 中表示仍在运行；两者均不存在且 `session_id` 已变化表示任务随游戏重启作废；两者均不存在且 `session_id` 未变化表示已超出保留窗口，结果未知。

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

同一 `(actor, action, code)` 在 1000 毫秒窗口内必须合并计数，窗口结束时发送一条汇总。`warn` 是诊断信号。服务端不得因 `warn` 断开连接或降低服务等级。客户端收到 `warn` 后应当修正发送内容。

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

同一连接上的消息按 WebSocket 顺序交付。`frame`、`ack`、`goal_event`、`warn` 之间的相对排序保证尚未确定，见附录 B。客户端不得假设未在本规范中规定的排序。

## 9. 错误处理

### 9.1 错误表达位置

| 位置 | 用途 |
|---|---|
| `error.code` | 握手期错误与 Session 运行期错误 |
| `ack.code` | `act`、`goal.start`、`goal.cancel` 的协议层拒绝与业务失败 |
| `warn.code` | 被丢弃 `signal` 的原因汇总 |
| `goal_event.reason`、`ack.reason` | 任务终态原因 |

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
| `actor_unauthorized` | Session / 输入 | `token` 无效或失效、`actor` 未注册、越权或已被接管 | `error.code`、`ack.code`、`warn.code` | 握手期是，运行期否 |
| `room_full` | Session | 无可用 Actor 槽位，或 `count` 超过上限 | `error.code` | 是 |
| `message_too_large` | Session | 单条消息超过 `max_message_size` | `error.code` | 是 |
| `internal_error` | Session | 服务端内部异常 | `error.code` | 按握手期或运行期规则 |
| `id_conflict` | 输入 | 去重窗口内以新 `id` 复用 `goal_id` | `ack.code` | 否 |
| `unknown_action` | 输入 | 动作未在 `action_defs` 中注册 | `ack.code`、`warn.code` | 否 |
| `invalid_params` | 输入 | 参数或数值非法、`delta` 型 `signal` 携带 `ttl_ms` | `ack.code`、`warn.code` | 否 |
| `not_controllable` | 输入 | 动作不在 Actor 当前暴露清单中 | `ack.code`、`warn.code` | 否 |
| `seq_stale` | 输入 | `strict_seq` 动作的 `state_seq` 缺失或不等于 `current_seq` | `ack.code` | 否 |
| `noop` | 输入 | 取消不存在的任务。非错误 | `ack.code`，与 `ok: true` 同时出现 | 否 |

### 9.4 游戏业务错误码

游戏业务错误码与终态原因必须为小写 `snake_case`，通过 `ack.code`、`ack.reason` 或 `goal_event.reason` 返回。协议不为业务码设置保留字。业务码的登记与枚举方式尚未确定，见附录 B。

## 10. 安全与信息隔离

### 10.1 Actor 隔离

- 每个 Actor 必须拥有独立的暴露清单、去重窗口与任务集合。
- 帧与事件必须按 Actor 发送。服务端不得把某 Actor 的 `token` 发送给其他 Actor。
- 客户端仅可操作其连接绑定的 Actor。越权操作必须返回 `actor_unauthorized`。

`state` 是否必须满足信息对等（仅包含该 Actor 可见的信息）尚未确定，见附录 B。第 8.1 节的字段纪律不构成信息对等保证。

### 10.2 `token` 保密与鉴权限频

- 客户端与服务端必须将 `token` 作为凭据保密，不得写入公开日志。
- 回环来源握手鉴权失败时，服务端必须延迟 1 秒再返回 `error` 并关闭连接，不得对回环来源做来源级封禁。
- 非回环来源在 1 分钟内鉴权失败达到 5 次后，服务端必须拒绝该来源的新连接 60 秒。

### 10.3 跨网加入

跨网传输必须满足第 3.4 节。跨网首次加入的鉴权方式尚未确定，见附录 B。在该事项确定前，部署者不得假设跨网首次加入已经获得协议层鉴权保护。

### 10.4 观战扩展隔离

观战思考流与意图流属于扩展，不属于 Core。扩展启用时，其信息隔离边界必须由扩展规范定义。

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

Co-Pilot 是多个操作者抢控同一对象的可选扩展，当前状态为未来方向，暂缓实现，不属于 Core。其现行草案见 [`../spec/in-copilot-ext.zh-CN.md`](../spec/in-copilot-ext.zh-CN.md)。

重新启动 Co-Pilot 设计前，必须先解决下列已知问题：

1. 同优先级先占者持续续约导致后到者无法取得控制权，且无破平路径；
2. `state` 型信号收到即视为活跃，默认值续约可锁死低优先级操作者；
3. 被压制信号在控制者释放后无新消息自动生效；
4. `delta` 型信号仲裁与断连后控制者释放未定义；
5. 扩展终态超出 Core 三种终态时，`ack` 将出现未声明的值。

## 12. 一致性

### 12.1 客户端一致性要求

符合本规范的客户端必须：

- 以 `join` 作为连接后的第一条消息；
- 忽略未知字段与服务端未知 `type` 消息；
- 在同一 `session_id` 内不重复使用 `id` 与 `goal_id` 表示不同请求或任务；
- 仅使用 `joined.capabilities` 广告启用的扩展；
- 保密保存 `token`。

客户端应当在正常退出时发送 `leave`。

### 12.2 服务端一致性要求

符合本规范的服务端必须：

- 默认仅监听回环地址，并满足第 3.4 节的传输要求；
- 对每条 `act`、`goal.start`、`goal.cancel` 恰好返回一条 `ack`；
- 对每个任务终态发送 `goal_event`；
- 实施暴露门控、幂等去重与 `strict_seq` 校验；
- 在断开与 `leave` 时归零对应 Actor 的 `signal`；
- 按第 9.3 节登记表使用协议错误码。

### 12.3 一致性测试范围

一致性样本位于 [`conformance/`](conformance/README.md)，分为合法样本与非法样本。样本覆盖消息结构与可由单条消息判定的约束。依赖连接状态、暴露清单、动作模式或时序的规则不能仅由单条样本判定，必须通过行为测试验证。

### 12.4 当前实现状态与未实现项

下列事项已经写入本规范，但参考实现尚未完成：

1. `current_seq` 改为仅在决策局面变化时由游戏显式推进，推进与推帧联动；暴露清单变化即推进并立即推帧；
2. `goal.cancel` 不受暴露门控；
3. `joined.actors[]` 附带去重窗口内 `finished_goals`；
4. `leave` 释放槽位、使 `token` 失效、归零 `signal` 并通知游戏；
5. `goal.cancel` 的 `ack` 携带 `goal_status` 与 `reason`，`goal.start` 重发返回最新状态。

Co-Pilot 扩展无实现、无测试。输出消息封装与完整端到端验证尚未完成。

## 附录 A. 完整消息示例（非规范性）

### A.1 首次加入

```json
{ "type": "join", "v": "2", "client_info": { "name": "Agent-Alpha", "version": "1.0" } }
```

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
      "goals": [],
      "finished_goals": []
    }
  ],
  "action_defs": {
    "locomotion.move": { "kind": "signal", "mode": "state", "value_type": "vec2", "default": [0.0, 0.0], "max_ttl_ms": 5000 },
    "camera.look_delta": { "kind": "signal", "mode": "delta", "value_type": "vec2" },
    "combat.attack": { "kind": "act" },
    "locomotion.move_to": { "kind": "goal" }
  },
  "capabilities": { "copilot": false },
  "limits": { "max_message_size": 1048576, "max_actors_per_join": 8 }
}
```

### A.2 重连

```json
{ "type": "join", "v": "2", "token": "tok_9f8e7d6c5b4a39281706f5e4d3c2b1a0" }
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
{ "type": "goal.start", "id": "r_02", "goal_id": "g_01", "action": "locomotion.move_to", "params": { "x": 12.5 } }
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
| TBD-1 | `act` 与 `goal.start` 的 `params` 参数结构定义 | `action_defs` 无参数模式字段，客户端无法从协议发现参数名、类型、必填项、枚举与范围 |
| TBD-2 | `ack.ok` 的精确语义 | 受理、执行与业务成功之间的边界未完全定义，异步动作的假成功风险未排除 |
| TBD-3 | `state` 信息对等 | 仅有字段纪律，未定义隐藏信息、种子、内部名称与调试字段的强制禁令 |
| TBD-4 | 错误恢复载荷 | `seq_stale`、`not_controllable`、`invalid_params`、`room_full` 等错误未定义恢复所需的附加字段 |
| TBD-5 | 跨网首次加入鉴权 | 跨网传输要求已定义，首次加入凭据未定义 |
| TBD-6 | 帧体积预算 | 未定义字节或 token 预算、截断标记与分页方式 |
| TBD-7 | 输出消息排序 | `frame`、`ack`、`goal_event`、`warn` 的相对排序保证未定义 |
| TBD-8 | 去重窗口保证 | 60 秒或 1000 条仅为建议，保留下限未定义 |
| TBD-9 | 业务错误码登记与枚举 | 业务码格式已定义，登记位置与可发现性未定义 |
| TBD-10 | 实时约束发现 | 冷却、资源、距离等实时边界未通过协议下发 |
| TBD-11 | `ttl_ms` 超限处理 | 当前为静默截断，是否改为拒绝或告警未定 |
| TBD-12 | 观战扩展隔离 | 思考流与意图流的可见范围未定义 |

## 附录 C. 参考资料

- BCP 14：RFC 2119 与 RFC 8174，要求关键词定义。
- Debug Adapter Protocol Specification：消息分类、生命周期与一致性组织方式。
- Game Agent Bridge Protocol（GABP）：规范、Schema、示例与一致性样本的文档分工。
- Model Context Protocol Specification：生命周期与能力协商的规范写法。
