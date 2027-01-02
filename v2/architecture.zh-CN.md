# GameJack v2 架构总览

> 本文档为非规范性架构说明，定义 **UX / Host / AX 三层分离**、核心命名边界、单帧数据流与 v1 落地范围。网络线格式与协议一致性以 [主规范](protocol.zh-CN.md) 为准。

## 1. 核心模型：插座 + 插头

GameJack 的核心形态是**“嵌入式 Host（插座）+ 可插拔 Backend（插头）”**。游戏规则代码只面对 `GJ API` 这一套统一插座，不关心背后接的是人类手柄、键鼠还是 AI Agent。

| 术语 | 角色定位 | 典型形态 / 代码名 | 边界说明 |
|---|---|---|---|
| **`GJ API`** | 面向游戏代码的“插座正面” | `gj-api.zh-CN.md`（合并 `In` / `Out`） | 游戏主循环唯一调用的接口，含门控、输入读取、状态输出与基础震动 |
| **`GameJack Host`** | 嵌在游戏进程里的运行时实体 | `libgj` / `gamejack-host` | 维护 Actor 槽位、FIFO 队列、暴露门控、参数校验与信号归零 |
| **`Backend`** | 挂在 Host 背面的“插头” | `backend-agent`、`backend-gamepad`、`backend-siapi` | 负责把特定输入源翻译成统一动作语义，并消费对应通道的输出 |
| **`GameJack Protocol`** | 网络线协议规范 | `protocol.zh-CN.md` | 仅约束 `Agent Backend` 对外的 WebSocket + JSON 线格式 |
| **`gj-mcp`** | 面向大模型的客户端桥接 | 独立客户端 / MCP Server | 走 `GameJack Protocol` 连接 Host，把动作与帧包装为 LLM 工具 |

> **命名避坑**：`Actor`、`Slot`、`Channel`、`Target` 均已在 `GLOSSARY.md` 中有协议含义；`Client` 专指网络客户端（如 `gj-mcp`），`Plugin` 留给 Unity/UE 等引擎插件。后端驱动统一称为 **`Backend`**。

## 2. UX / Host / AX 三层分离

人类玩家与 AI Agent 的交互诉求本质不同，强行共享同一套界面或分组会让两端都别扭。GameJack 将职责明确拆为三层，**只在最底层的游戏规则/命令层汇合**：

| 层级 | 面向谁 | 负责什么 | 不负责什么 |
|---|---|---|---|
| **UX 映射与前端 UI** | 人类玩家（键鼠、Xbox、DualSense、无障碍设备） | 图形 HUD、快捷栏/轮盘、手柄 `Action Set` / `Action Layer`、修饰键、Hold/Toggle 偏好、死区、游戏内改键与按键图标（`Origin`） | 不进入线协议，不进入 `action_defs`，不干预 Agent |
| **Host 控制与规则层** | **人机共用**（`GJ API` + `GameJack Host`） | Actor 槽位绑定、`SetExposed` 门控、参数与合法性校验、`state` 信号归零、FIFO 逻辑帧消费、统一游戏命令执行 | 不管物理键位映射，不管图形 UI 或 LLM Prompt 包装 |
| **AX 语义层** | AI Agent（`GameJack Protocol` + `gj-mcp`） | `frame.state` 结构化语义帧、细粒度 `exposed`、带参 `act` / `goal`、`ack` 恢复载荷、`state.untrusted` 隔离、基于 `act + exposed` 的模态前置展开 | 不感知物理设备实例，不模拟修饰键或光标挪动 |

按此分层，同一款游戏可以天然为键鼠、Xbox 手柄、DualSense 手柄和 Agent 提供完全不同的前端界面，而底层只需维护一套游戏规则与合法性裁决。

## 3. 单帧数据流

每个逻辑帧内，数据沿固定顺序流过 Host：

1. **后端采集与入队**：游戏主循环调用 `gj_tick(dt_ms)`。Host 触发各已挂载 `Backend.Poll()`（或拉取异步 I/O 缓冲）：
   - `Agent Backend` 解析 WebSocket JSON 并将 `act` / `signal` / `goal` 推入 Host 统一 FIFO 队列；
   - `Gamepad Backend` 轮询物理硬件，在后端内部消化死区、映射、Action Set 与 Hold/Toggle 后，将翻译好的 `act` / `signal` 推入同一队列。
2. **Host 统一裁决**：Host 在 `Tick` 内按到达顺序执行暴露门控、参数校验、`ttl_ms` 租约到期归零，并更新 `bool signal` 的帧间边沿状态；非法网络信号汇总为 `warn`。
3. **游戏规则消费**：游戏逻辑调用 `gj_poll_acts` / `gj_get_signal_*` / `gj_is_just_pressed` 读取当帧合法动作并推进状态；若规则强制打断持续状态（如换弹打断瞄准），调用 `gj_reset_signal` 归零并通知后端清除本地 Toggle。
4. **门控更新与输出路由**：游戏调用 `gj_set_exposed` 与 `gj_emit_frame` / `gj_emit_ack` / `gj_trigger_haptic_pulse`。Host 自动将语义消息路由给 `Agent Backend`，将触觉脉冲路由给本地物理 `Backend`。

## 4. v1 落地范围与接入路线

v1 聚焦**最小可运行闭环**，不追求一次性包办重型外设生态：

- **必做核心**：`GameJack Host` + `GJ API` + `Agent Backend`（完整支持 `GameJack Protocol` v2 与 `gj-mcp`）。
- **可选轻量手柄**：通用双摇杆/线性扳机/基础双马达震动（如基于 SDL3 / gilrs 的 `Gamepad Backend`）。
- **延后预留**：`SIAPI Backend`、DualSense 自适应扳机曲线、复杂手势等作为独立 `Backend` 插件在后续演进，不在 v1 阻塞核心交付。

实际接入游戏时，推荐两条路线按需二选一：

1. **单引擎原型路线（最省事）**：在 Unity / UE / Godot 中直接沿用引擎自带输入系统（Unity Input System、UE Enhanced Input、Godot GUIDE）处理人类手柄、改键与图标，GameJack 只负责 `Host + Agent Backend`，两端在游戏命令层汇合。
2. **跨引擎独立库路线（`libgj`）**：通过 `libgj` 统一挂载 `Agent Backend` 与极简 `Gamepad Backend`，为无统一输入框架或跨引擎项目提供单一接入点。
