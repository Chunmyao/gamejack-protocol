# GameJack 集成指南

> 本文档为非规范性集成指南，不增加 [主规范](protocol.zh-CN.md) 的协议要求。协议语义、线格式与一致性要求以主规范为准；本文只说明建议的软件分工与引擎、平台接入方式。

## 1. 形态分工

GameJack 可以拆成下列形态。它们是软件边界建议，不要求每个游戏全部采用。

| 形态 | 职责 |
|---|---|
| 协议 | 主规范、JSON Schema 与一致性样本，定义网络终端与 Host 之间的线格式和动作语义 |
| Host | 游戏侧底层。维护 Actor 槽位与终端绑定，接收本地设备和网络终端输入，执行暴露门控、动作校验与逻辑帧消费，并向网络终端发送语义帧 |
| 游戏适配器 | 把具体游戏接进 Host。定义该游戏的动作，把内部状态翻译为语义帧，并把收到的动作交给游戏函数、ViewModel 或回合逻辑执行 |
| agent Client | LLM 一侧的设备端。保存配对凭据，处理重连、帧缓存与过期、ack 等待、goal 终态判定，并把动作说明翻译为模型可用的工具或提示 |
| 物理设备驱动 | 把手柄、键盘、无障碍设备或平台输入 API 的事件翻译为 Host 的 `act` / `signal` 语义 |
| OKAME 平台 | 面向卡带分发、观战与社区的上层产品形态，不属于协议 Core |

驱动者、终端、Actor 槽位与授权人的定义见主规范第 1.3 节。尤其是：与物理手柄等价的是 agent Client 这一设备端；Actor 是游戏侧槽位，不是人或设备。

## 2. Host、Client 与发行封装

建议架构上分开、发行时可以封装：

- Host 与 agent Client 只通过主规范线格式通信，不共享私有对象或游戏内部状态。
- 游戏开发者只需要 Host、集成文档和可运行示例，不应为了验证接入效果先自行编写 agent Client。
- agent 开发者只需要 Client 库或 MCP 桥，不应依赖游戏内部实现。
- 物理设备驱动只依赖 Host 内部接口和目标平台的输入 API，不依赖 agent Client。

一种建议的发行包结构如下；这是推广与交付建议，不是已经确定的产品事实：

```text
GameJack
├─ gj-host        游戏侧 SDK
├─ gj-client      agent 客户端库
├─ gj-mcp         MCP 桥
├─ examples/      同时集成 Host 与 Client 的示例卡带
├─ protocol       主规范与 Schema
└─ conformance    一致性样本与行为测试
```

## 3. 游戏侧共同接入面

无论使用哪种引擎，游戏或适配器通常提供三部分：

1. **动作定义**：声明动作名、类型、说明、参数和当前暴露集合。离散触发使用 `act`，连续量与持续按住状态使用 `signal`；只有需要把较长任务委托给游戏时才定义 `goal`。
2. **状态提供**：为每个 Actor 生成其可见的语义状态。不得把隐藏真值、内部对象名或设备实例标识放进状态。
3. **动作执行**：订阅 Host 已校验的动作事件，调用游戏自己的移动、攻击、菜单或回合逻辑。

持续按住状态使用 `state` 型 boolean `signal`：按下为 `true`，松开为 `false`。本地驱动在物理按下和松开时更新同一状态；设备拔出或解绑时归零。网络终端发送 `true` 时还要在租约到期前刷新。详细语义见主规范第 7.3.1 节。

## 4. Unity 接入

建议以 UPM 包形式提供 Unity Host 插件，并复用 Unity Input System 已有的动作资产：

- Input Action Asset 中的 Action Map 可对应一组 `exposed` 局面；Action 可对应 `action_defs` 中的动作。
- Binding 继续负责把键盘、手柄等物理控件映射到 Action，死区、处理器和重绑定继续使用 Unity Input System。
- 插件订阅 InputAction 的开始、执行与取消回调，把离散动作和连续量翻译为 Host 的 `act` / `signal`。持续按住状态在开始时置 `true`、取消时置 `false`。
- agent Client 的网络输入进入同一个 Host；游戏逻辑只订阅 Host 的动作事件，不再为物理输入和 agent 输入维护两套执行路径。
- 游戏负责定义动作、按 Actor 提供 `state`、维护当前 `exposed`，并执行 Host 交付的动作。

已有项目若仍直接在游戏逻辑中读取 InputAction，可以先由适配层转发到 Host，再逐步把执行入口收拢到 Host 事件；不需要为了接入 GameJack 重写物理映射资产。

## 5. Unreal Engine 接入

建议以 UE 插件形式提供 Host，并复用 Enhanced Input：

- Input Action 可对应 `action_defs` 中的动作；Input Mapping Context 可对应 `exposed` 局面。
- 插件监听 Enhanced Input 的 Triggered、Ongoing 与 Completed 等事件，把离散触发、连续量和持续按住状态翻译为 Host 的 `act` / `signal`。
- 游戏切换局面时，适配器同步更新 Host 的 `exposed` 与当前 Mapping Context，避免物理设备和 agent 看到不同的合法动作集合。
- agent Client 的网络输入与 Enhanced Input 的物理输入进入同一个 Host，游戏逻辑只处理 Host 交付的动作。
- 游戏负责定义动作、按 Actor 提供 `state`，并通过角色、控制器、ViewModel 或回合系统执行动作。

## 6. Steam Input 原生模式

带 GameJack 的游戏仍可接入 Steam Input 原生模式。推荐把 Steam Input 作为 Host 的一个物理设备驱动，而不是让游戏逻辑同时读取 Steam Input 与 GameJack 两套动作：

```text
物理手柄 → Steam Input 原生模式 ──┐
键盘 / 鼠标 → 引擎输入系统 ───────┤
agent Client → 网络线格式 ────────┼─→ GJ Host → 游戏逻辑
无障碍设备 → 对应驱动 ────────────┘
```

建议映射如下：

| GameJack | Steam Input |
|---|---|
| `act` | Digital Action |
| `signal` | Analog Action；boolean 按住状态也可由数字动作的按下 / 松开状态驱动 |
| `exposed` | Action Set |
| 按键提示 | 查询 Action Origin 后显示对应图标 |

接入要点：

- 由同一份游戏动作表生成 Steam Input 动作 manifest，避免 GameJack 动作与 Steam 动作长期漂移。
- Steam 配置器负责玩家重绑定、死区、陀螺仪、触摸板模式等物理设备设置；Host 只接收翻译后的动作状态。
- `exposed` 变化时，Host 或适配器同步切换 Steam Input Action Set。
- 非 Steam 版本可以换用 Unity、UE、SDL 或其他平台驱动；动作表、Host 与游戏逻辑保持不变。
- Steamworks SDK 是 Valve 的专有许可软件。Steam Input 驱动应做成可选模块，SDK 由游戏开发者自行取得和提供；GameJack 仓库不应打包 Valve 的 SDK 头文件或二进制。

## 7. 多手柄与设备标识

多只手柄由引擎、操作系统或 Steam Input 提供的设备实例 ID 区分。Host 在内部维护“设备实例 → Actor 槽位”的绑定：

- 不同设备可以绑定不同 Actor；游戏逻辑只看到 Actor，不看到设备实例 ID。
- 同型号手柄也以设备实例区分，不以产品名区分。
- 设备拔出或解绑时，Host 立即归零该设备保持的全部 `signal`，包括 boolean 按住状态。Host 可以保留槽位绑定等待重连，也可以按游戏规则释放槽位。
- 键盘、手柄和 agent Client 绑定同一 Actor 时属于 Co-Pilot 场景。来源标识只在 Host 内部用于仲裁，不进入线格式、游戏逻辑或观战帧；Core 不定义该仲裁。
- 设备实例 ID 不发送给 agent Client 或观战者，也不写入语义状态。

## 8. 存量游戏与 mod 适配器

没有源码或不便修改游戏本体的存量游戏，可以用 mod 适配器接入：

- mod 钩住游戏内部状态、UI 控件、ViewModel 或回合逻辑，生成 Actor 可见的语义帧。
- mod 把 Host 交付的动作翻译为游戏内部函数调用，不用截图坐标点击模拟操作。
- 物理输入若无法改道进入 Host，至少应保证 agent 输入与游戏原有动作逻辑使用同一执行入口，并明确记录该适配器的边界。
- 适配器应隔离每个 Actor 的可见信息，不把调试字段、全知状态或设备实例标识暴露给 agent 与观战者。

新游戏或有源码的项目优先把 Host 作为原生输入总线接入；mod 路线主要用于存量游戏和验证适配成本。
