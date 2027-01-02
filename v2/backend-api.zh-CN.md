# GameJack v2 Backend API（后端与外设驱动接口）

> 本文档为非规范性接口说明，定义挂载在 `GameJack Host` 背面的 **`Backend`（插头）** 契约，以及 `Agent`、通用 `Gamepad`、单引擎原生输入桥接与预留 `SIAPI` 的职责划分。整体架构见 [架构总览](architecture.zh-CN.md)。

## 1. 定位与核心原则

**所有与具体输入源/硬件相关的 UX 细节，全部留在 `Backend` 内部消化**：

- 物理手柄的硬件轮询、摇杆死区与响应曲线、按键防抖、组合键（Chord）、`Action Set` / `Action Layer` 层叠、按住/切换（Hold/Toggle）偏好、游戏内改键与本地 `bindings.json` 持久化，均属于本地外设 `Backend` 的内部职责。
- 上述细节不进入 `GameJack Protocol` 线格式，也不污染 `GJ API` 的核心规则接口；进入 Host 统一 FIFO 队列的只有标准语义原语（`act` / `signal` / `goal`）。

## 2. Backend 最小插件接口

Host 通过以下 4 组薄接口与任意 `Backend` 对接：

### 2.1 生命周期与轮询（Host → Backend）

- `OnAttach(host_sink)` / `OnDetach()`：挂载或卸载后端，获取向 Host 提交输入的 `host_sink`。
- `Poll(dt_ms)`：由 Host 在 `gj_tick(dt_ms)` 内统一触发。
  - `Gamepad Backend` 在此轮询 SDL3 / OS 手柄状态并完成映射；
  - `Agent Backend` 在此排空 WebSocket 接收缓冲（或由独立 I/O 线程先入队）；
  - 未来的 `SIAPI Backend` 在此调用 `SteamInput()->RunFrame()`。

### 2.2 输入提交与座位状态通知（Backend → Host）

- `SubmitAct(actor, req_id?, action, params, state_seq?)`
- `SubmitSignal(actor, action, value, ttl_ms?)`（本地外设不传 `ttl_ms`）
- `SubmitGoalStart(...)` / `SubmitGoalCancel(...)`（仅网络/Agent 后端调用）
- `NotifyActorEvent(actor, event, reason?)`：向 Host 汇报座位连接变化（`joined` / `reconnected` / `disconnected` / `left` / `sync_requested`）。发生 `disconnected` 或 `left` 时（如物理手柄拔出、网络断线），Host 必须立即归零该 Actor 的全部 `state` 型 `signal`。

### 2.3 输出与状态回调（Host → Backend）

- **语义回调**（`Agent Backend` 实现，本地外设可忽略）：`OnFrame`、`OnAck`、`OnGoalEvent`、`OnWarn`、`OnError`。
- **门控与重置回调**：
  - `OnExposedChanged(actor, exposed)`：通知 Agent 下发新局面；本地外设也可据此按需联动。
  - `OnResetSignal(actor, action)`：游戏逻辑调用 `gj_reset_signal` 或动作移出 `exposed` 时触发，本地外设后端借此**同步清除内部 Toggle 开关位**，避免“角色已强制关镜、映射层还以为开着镜”的状态不同步。
- **触觉回调**（本地外设实现，`Agent Backend` 忽略）：`OnHapticPulse(actor, low_freq, high_freq, duration_ms)`、`OnClearHaptics(actor)`；预留 `OnTriggerEffect(...)`。

### 2.4 UX 映射与改键扩展（可选，仅本地外设后端实现）

Agent 后端对以下方法全部空实现：

- **本地集合/层切换**：`ActivateSet(actor, set_name)` / `PushLayer(actor, layer_name)` / `PopLayer(actor, layer_name)`（如按住肩键叠出轮盘层；退出层时仅归零该层引入或覆盖的 `state signal`，不得误杀底层按住状态）。
- **键标查询**：`GetActionOrigin(actor, action)`，供游戏 HUD 动态显示键鼠 / Xbox / DualSense 按键图标。
- **游戏内改键捕获**：`BeginCapturePhysicalInput(actor)` / `CancelCapture()`，改键界面临时拦截下一次原始物理按键并更新本地 `bindings.json`，不触发游戏内动作。

## 3. 通用手柄到协议原语的映射约定

通用手柄输入与 v2 协议原语一一对应，无需新增原语：

| 物理手柄输入 | 目标原语 | 映射规则 |
|---|---|---|
| 点按按键（A/B/X/Y、肩键、十字键等） | `act` | 按下边沿提交一次无阶段 `act` |
| 按住按键（防御、蓄力、奔跑、瞄准） | `signal`（`state` + `bool`） | **Hold 模式**：按下置 `true`，松开置 `false`；**Toggle 模式**：按下翻转开关，松开无操作，收到 `OnResetSignal` 时强制清为 `false`。不使用 `ttl_ms` |
| 左右摇杆（LS / RS） | `signal`（`state` + `vec2`） | 后端完成死区与曲线处理后提交，归零默认 `[0, 0]` |
| 线性扳机（LT / RT） | `signal`（`state` + `number`） | 归一化有限数，归零默认 `0` |
| 陀螺仪 / 触控板滑动（扩展） | `signal`（`delta` + `vec2`/`vec3`） | 不带 `ttl_ms`，同帧多条增量全量保留/累加 |
| 高层任务委托（`goal`） | 无需支持 | 物理手柄不要求产生 `goal` |

> **带参 `act` 与手柄选格**：物理手柄按键有限，无法直接输入复杂参数。人类操作由本地 UI 导航层（如摇杆/十字键移动焦点 + 确认）拼出参数后，与 Agent 的带参 `act` 共同汇入同一游戏命令层。

## 4. 各形态 Backend 实现策略（v1 与演进）

| Backend 形态 | v1 状态 | 推荐实现方式 |
|---|---|---|
| **`Agent Backend`** | **必做（核心）** | 内置 WebSocket + JSON 传输，严格实现 [主规范](protocol.zh-CN.md)，对外连接 `gj-mcp` 等客户端 |
| **`Gamepad Backend`** | **可选（极简）** | 底层直接复用 **SDL3**（C/C++）或 **gilrs**（Rust）做硬件识别、热插拔与基础双马达震动；外层包一层极薄的映射表与 Hold/Toggle 状态机 |
| **单引擎原生输入直连** | **推荐原型方案** | 在 Unity（Input System）、UE（Enhanced Input）或 Godot（GUIDE）中，**直接由引擎原生输入系统负责人类手柄、改键与图标**，不重复造手柄后端；GameJack 专注 `Host + Agent Backend`，人机在游戏命令层汇合 |
| **`SIAPI Backend`** | **预留（v1 不做）** | 后续在 Steam 环境下对接 `ISteamInput`，将 `ActivateSet`、键标查询与改键面板（`ShowBindingPanel`）直接转包给 Steam |
