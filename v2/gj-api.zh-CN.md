# GameJack v2 GJ API（游戏侧 In / Out 接口）

> 本文档为非规范性接口契约，合并原 `In API` 与 `Out API`，定义游戏代码直接调用的 **`GJ API`（插座正面）**。整体分层见 [架构总览](architecture.zh-CN.md)，线格式与协议一致性以 [主规范](protocol.zh-CN.md) 为准。

## 1. 定位与职责

`GJ API` 是内嵌在游戏主循环中的唯一控制与观测接口，由 `GameJack Host`（`libgj`）承载：

- **为什么合并 `In` 与 `Out`**：游戏开发者在同一帧内连续完成“读输入 → 跑规则 → 改门控 → 发回执/状态帧”；`SetExposed` 同时是 `In` 门控与 `Out` 推帧的共享真相源。
- **输入统一、输出分流**：
  - **输入（`GJ In`）**：所有 `Backend`（Agent、通用手柄等）翻译后的动作统一进入 Host FIFO 队列，经同一套门控与校验后供游戏读取。
  - **输出（`GJ Out`）**：拆分为**语义通道**（`frame` / `ack` / `goal_event` / `warn`，面向 Agent）与**触觉旁路**（基础震动，面向本地物理外设），避免把毫秒级硬件震动塞进决策 `state`。

## 2. 最小接口契约（建议签名）

### 2.1 生命周期与动作注册

- `Init(config)` / `Shutdown()`：初始化或关闭 Host，并按配置挂载启用的 `Backend`（v1 为 `Agent Backend` + 可选 `Gamepad Backend`）。
- `RegisterActions(action_defs)`：注册全部动作定义（`act` / `signal` / `goal`、值类型、默认值、参数 Schema、`strict_seq`、`destructive`）。
- `Tick(dt_ms)`：每逻辑帧开头调用一次。Host 统一触发各 `Backend.Poll()`，按 FIFO 消费入队输入，执行门控、参数校验、`ttl_ms` 租约到期归零，并更新 `bool signal` 的帧间边沿状态。

### 2.2 Actor 槽位、事件与暴露门控（In / Out 共享真相源）

- `DeclareActors(actor_specs)`：开局声明本局有哪些 Actor 座位，以及每个座位允许接入的后端类型（`local` 仅本地外设 / `agent` 仅网络 AI / `any` 混合，默认 `any`）。网络端申请加入时，Host 据此分配空位或返回 `room_full`。
- `BindActor(actor, backend_handle)` / `UnbindActor(actor, reason)`：管理本地设备槽位绑定（网络终端由 `Agent Backend` 通过 `join` / `leave` 自动托管）。
- `PollActorEvents()`：取出当帧发生的座位状态变化事件（`joined` 新接入、`reconnected` 闪断重连、`disconnected` 掉线/拔出、`left` 主动离开、`sync_requested` 客户端请求重新同步当前局势）。游戏据此刷出角色、决定是否暂停，或在接入/同步时补发一帧最新 `state`。
- `SetExposed(actor, name, actions[], deadline_ms?)`：
  - **对 `In`**：立即生效为该 Actor 的门控白名单；任何被移出清单的 `state` 型 `signal` 必须立即归零（恢复暴露后不自动还原）。
  - **对 `Out`**：当 `name`、`actions` 或 `deadline_ms` 发生变化时，Host 自动推进该 Actor 的 `current_seq` 并触发立即推帧。
  - **AX 模态前置展开**：当战斗或背包存在大量隐藏项（如问号、多技能目标预览）时，不靠物理修饰键叠层，而是通过两段式 **`act` + `SetExposed`** 渐进披露（例如先发 `act("enter_skill_menu")`，Host 将 `exposed` 切换为 `combat_skill_select` 并在下一帧展开子项详情，选定或取消后切回常态）。

### 2.3 输入读取与重置（`GJ In`）

- `PollActs(actor)`：取出当帧通过门控与校验的离散 `act` 列表（含 `req_id`、`action`、`params`）。
- `GetSignalState(actor, action)`：读取 `state` 型 `signal` 当前值（`bool` / `number` / `vec2` / `vec3`）。
- `IsJustPressed(actor, action)` / `IsJustReleased(actor, action)`：基于 `state` 型 `bool signal` 的帧间边沿便捷查询（纯本地封装，不新增协议原语；用于拉弓放箭、松手投掷等场景）。
- `ConsumeDeltas(actor, action)`：取出并清空当帧全量保留/累加的 `delta` 型增量。
- `ResetSignal(actor, action)`：当游戏规则强制打断持续状态（如换弹、疾跑、受击硬直强制取消瞄准/蓄力）时调用。Host 立即归零该信号，并回调本地外设 `Backend` 同步清除 Toggle 开关状态，防止人机操作不同步。
- `PollGoalStarts(actor)` / `PollGoalCancels(actor)`：取出任务委托与取消请求（仅网络/Agent 后端产生）。

### 2.4 状态与反馈输出（`GJ Out`）

- **语义通道（v1 必做，自动路由至 `Agent Backend`）**：
  - `EmitFrame(actor, state, goals?)`：发送语义状态帧；`seq` 与当前 `exposed` 由 Host 自动附带。
  - `EmitAck(actor, req_id, ok, code?, payload?)`：消费完 `act` / `goal.start` / `goal.cancel` 后发送回执。
  - `EmitGoalEvent(actor, goal_id, status, reason?, progress?)`：推送运行中进度或终态事件。
  - *注：`warn` 与协议级 `error` 由 Host 在 `Tick` 校验阶段自动发出，游戏业务代码无需手动调用。*
- **触觉旁路（v1 仅基础震动，绑 Agent 时静默忽略）**：
  - `TriggerHapticPulse(actor, low_freq, high_freq, duration_ms)` / `ClearHaptics(actor)`：驱动通用手柄双马达震动。
  - *预留（v1 空实现）*：`SetTriggerEffect(actor, hand, profile)`。

### 2.5 前端 UI 查询（UX 预留口）

供游戏自身 UI 层决定渲染键鼠快捷栏、Xbox 轮盘还是 DualSense 图标，不影响游戏规则：

- `GetActiveDeviceKind(actor)`：返回当前活跃后端类型（`agent` / `gamepad` / `kbm` / `none`）。
- `GetActionOrigin(actor, action)`：查询动作当前绑定的物理键位标识（如 `gamepad.rb`）；Agent 槽位返回空。

## 3. 主循环调用示例

```c
// 1. 帧首推进 Host（轮询后端、门控校验、租约归零、边沿更新）
gj_tick(dt_ms);

// 2. 处理进退房与同步请求（如新连入/重连时立刻补发首帧）
for (gj_actor_event ev : gj_poll_actor_events()) {
    if (ev.type == JOINED || ev.type == RECONNECTED || ev.type == SYNC_REQUESTED) {
        gj_emit_frame(ev.actor, build_visible_state(ev.actor));
    }
}

// 3. 读取当帧合法动作并驱动游戏规则
vec2 move = gj_get_signal_vec2(actor, "move");
bool aiming = gj_get_signal_bool(actor, "aim");
if (gj_is_just_released(actor, "charge_bow")) {
    fire_arrow(actor);
}

for (gj_act act : gj_poll_acts(actor)) {
    bool ok = execute_game_command(actor, act.action, act.params);
    gj_emit_ack(actor, act.req_id, ok);
}

// 4. 规则打断、门控更新与状态输出
if (entered_reload) {
    gj_reset_signal(actor, "aim");
}
if (phase_or_legality_changed) {
    gj_set_exposed(actor, phase_name, legal_actions);
}
gj_emit_frame(actor, build_visible_state(actor));
```

## 4. 关键不变量

1. **布尔按住归零**：网络终端依赖 `ttl_ms` 租约续约；本地物理设备按按下/松开驱动，不使用租约。断线、`leave`、踢除、拔出、移出 `exposed` 或调用 `ResetSignal` 时，必须立即归零为 `false`。
2. **导航层与命令层门控一致**：手柄经本地 UI 导航拼参、Agent 直接发带参 `act`，两者最终进入同一游戏命令层并受同一状态合法性约束，不得允许任一端绕过硬直或冷却限制。
3. **设备实例 ID 隔离**：底层驱动的设备实例 ID 仅限 Host 与 Backend 内部使用，严禁进入 `frame.state` 或任何线格式消息。
4. **`goal.cancel` 例外**：取消任务不受暴露门控与 `strict_seq` 阻塞。
5. **帧序单调与信息隔离**：同一 Actor 的 `frame.seq` 单调不减；帧合并不得丢弃 `ack`、`goal_event`、`warn`、`error`，也不得在 `ack` 或终态 `goal_event` 后发出更早状态的帧；隐藏真值与调试字段严禁进入玩家帧，不可信文本统一置于 `state.untrusted`。
