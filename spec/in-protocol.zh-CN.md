# GameJack 核心协议规范：In 方向（Actor → World）

> 状态：修订版 v1.1（第一阶段优先服务 AI 与人机同玩，保留多外设扩展接口）

## 1. 边界与基础约定

- **适用范围**：定义所有外部操作者（AI 智能体、人类外设、无障碍设备、人机混合体）向模拟世界（游戏引擎 / 仿真器）发送的控制面输入。
- **操作者与传输无关**：内核不区分输入源类型，不绑定底层传输（默认 WebSocket + JSON；高频场景可在传输层协商切换为二进制帧、UDP / WebRTC DataChannel 或本机共享内存 SHM，语义一致）。
  - **防乱序边界**：单连接内防乱序与跨重连隔离旧包由**传输层绑定**负责（WS / SHM 天然有序；无序 UDP 通道须在传输层通过会话 ID 与包序号丢弃旧包），不依赖应用层时间戳判乱序。
- **外围适配边界**：按键防抖、双击、长按防误触、摇杆死区、手势识别、传感器融合（IMU / SLAM）、音频特征提取均由外设适配层或游戏原生输入层处理，不进入 GJ 内核。
  - **本地人机同玩捷径**：本地玩现有游戏时，人类键鼠/手柄无需改走网络 JSON；游戏 Mod 可直接将原生人类输入映射为内置高优先级 `actor`（如 `priority = 100`）参与同一套仲裁；本地同屏多人时每个物理输入设备须映射为独立 `actor`（如 `local_pad_1` / `local_pad_2`）。
- **身份、控制对象与优先级**：每个逻辑操作者由 `actor` 唯一标识，在连接 / 注册时由世界端绑定**控制对象**（如 `player_1` / `vehicle_1`）与整数 `priority`（如 人类 = 100，AI = 50）。
  - 多人绑定**同一控制对象** → 副驾驶 / 人机共驾（不同 `channel` 并行，同 `channel` 按优先级仲裁）；
  - 多人绑定**不同控制对象** → 同屏双人 / AI 队友（槽位完全隔离，互不干扰）。
- **状态帧号（`state_seq`）基准**：世界端维护当前状态帧号 `current_seq`，**同一会话内单调递增，切关不归零**（防止上一幕在途旧包落入新关窗口）。
- **时间单位与时间戳（`ts_ms`）**：协议内所有时间字段统一采用**毫秒（`_ms`）**。`ts_ms` 为可选的毫秒级单调采样/发送时间戳（JSON 传输下不超过 53 位安全整数 `2^53 - 1`），用于延迟统计、运动插值或日志；不承担防乱序职责，也不用于跨端共同时钟判定。
- **前向兼容与能力协商**：
  - 未识别的非语义扩展字段默认忽略；**改变执行语义的新字段（如未来的定帧执行 `at_seq`）必须经握手能力协商启用，不得依赖“忽略未知字段”静默兼容**。
  - 收到未知 `type` 或缺少必填字段的报文一律拒绝，原因码为 `malformed`。
- **与 Out 规范的边界**：本文档仅定义输入形态、执行规则与结果/拒绝原因码（统一小写 `snake_case`）；具体回执报文格式、限频告警策略、世界事件（`events`）及当前槽位占用状态的公开，由 **Out 规范** 统一定义。3D 空间姿态约定见附录 C。

---

## 2. 公共头、三原语与打包容器

### 2.0 公共可选头字段（所有 In 消息共享）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `actor` | string | 单连接单操作者可省；单连接复用多操作者**必填** | 操作者标识。连接仅允许使用已授权给自身的 `actor`，未注册或越权一律拒绝，原因码 `actor_unauthorized` |

> 注：控制槽位（`slot`）**不暴露给客户端**，统一由世界端按 `(控制对象, channel[, scope])` 在内部映射：
> - `channel` 在 `action_defs` 的 `channels` 中声明（缺省等于 `action` 名）；
> - 多单位游戏（如 RTS / 战棋）可由世界端从 `params` 提取目标实体（如 `unit_id`）作为 `scope`，且须校验该实体落在该 `actor` 的授权控制范围内，越界拒绝报 `actor_unauthorized`；
> - 第一阶段限定 `signal` 类 `action` 只占**单个 `channel`**，且**不分 `scope`**。

- **`state_seq` 校验规则（适用于 `act` 与 `goal.start`）**：
  - 动作在 `action_defs` 中配置 `max_seq_lag`（`null` 表示不校验，`0` 要求等于当前帧，`N > 0` 允许落后不超过 `N` 帧）与可选 `require_seq`（默认 `false`）。
  - `require_seq = true` 且客户端未携带 `state_seq` 时拒绝（`seq_stale`）；`require_seq = false` 且未携带时放行（兼容不感知帧号的实时外设）。
  - 携带 `state_seq` 且开启 `max_seq_lag` 时，须满足 `current_seq - max_seq_lag <= state_seq <= current_seq`，越界拒绝报 `seq_stale`。
  - **适用面约束**：仅建议对低频决策类动作（回合制、LLM 慢思考出招）开启 `max_seq_lag`，实时高频动作不应开启；`max_seq_lag` 应 `≥` 典型 RTT 帧数。

---

### 2.1 原语一：`act`（离散瞬时动作）

用于不可拆分、在单次逻辑步内完成结算的瞬时操作（如跳跃、开火、切目标、使用物品）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"act"` | 是 | 固定值 |
| `id` | string | 是 | 跨会话唯一的请求 ID，与 `actor` 组成幂等键 `(actor, id)` |
| `action` | string | 是 | 动作名称（推荐 `domain.name`） |
| `params` | object | 否 | 动作参数，无参动作可省略 |
| `state_seq` | int | 否 | 发起决策时依据的状态帧版本号 |
| `ts_ms` | int | 否 | 可选毫秒级时间戳 |

```json
{
  "type": "act",
  "id": "r_001",
  "action": "combat.attack",
  "params": { "target_id": "enemy_2" },
  "state_seq": 1042
}
```

---

### 2.2 原语二：`signal`（连续信号）

用于随时间连续变化的物理量或持续按住状态（如摇杆移动、视角转动、按住看战绩表）。无需逐包回执。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"signal"` | 是 | 固定值 |
| `action` | string | 是 | 动作名称（其 `mode` 在 `action_defs` 中固定，报文不传 `mode`） |
| `value` | number \| number[] \| bool | 是 | 标量、向量、姿态数组或布尔值 |
| `ttl_ms` | int | 条件必填 | `absolute` 与 `rate` 必填；`delta` 不填 |
| `ts_ms` | int | 否 | 可选毫秒级时间戳 |

- **`mode` 下放与通道映射**：`mode`（`"absolute"` / `"rate"` / `"delta"`）在 `action_defs` 中固定；同一 `action` 仅对应一种 `mode`（例如鼠标与摇杆转视角拆分为 `camera.look_delta` 与 `camera.look_rate`，两者声明归属同一 `channel: "aim"` 参与统一仲裁）。
- **`delta` 通道约束**：`delta`（相对增量，同帧累加、tick 末清零）**必须走可靠有序通道**；若未来外设必须走不可靠无序通道，适配层应改为发送单调递增累计值，而非裸 `delta`。
- **时钟基准**：`ttl_ms` 默认按实时单调墙钟计时，防止断连卡键；非 1:1 变速仿真或加速训练可在握手策略中声明切换为 `sim_time` 换算或步进确认。
- **超时策略（`on_timeout`）**：仅支持 `"default"` 与 `"keep_last"`（在 `action_defs` 声明，缺省 `"default"`）：
  - `"default"`：超期后复位至默认值——`number → 0`、`bool → false`、`rate` 向量 → 全零向量；`absolute` 向量与 3D 姿态**必须**在注册时提供显式安全默认值。
  - `"keep_last"`：超期后保持末值并标记保持态（Out 侧可标 `untracked`）；`absolute` 向量与 3D 姿态声明 `"keep_last"` 时亦须在注册时提供显式安全初始/兜底默认值。
- **显式撤销与越界处理**：
  - `ttl_ms <= 0` 表示**显式撤销本信号**（立即触发 `on_timeout` 并退出活跃集，但已在计时的 `hold_ms` 照常走完）；`ttl_ms > max_ttl_ms` 时静默钳位至上限。
  - **非法格式**（未知 `action`、类型不匹配、维度不匹配、非有限数值 `NaN`/`Infinity` 或无效四元数）→ 丢弃并通过 **Out 限频告警**；**合法但被槽位压制或忽略** → **不告警、不产生 `slot_busy` 回执**，仅通过 Out 槽位占用状态公开。

```json
// 速率信号（action_defs 中 mode="rate"，超时按 default 退回零向量）
{ "type": "signal", "action": "locomotion.move", "value": [0.0, 1.0], "ttl_ms": 200 }

// 相对增量信号（action_defs 中 mode="delta"，同帧累加、tick 末清零）
{ "type": "signal", "action": "camera.look_delta", "value": [12.5, -3.0] }

// 布尔持续信号（action_defs 中 mode="absolute"，按住显示，松开或超时关闭）
{ "type": "signal", "action": "ui.scoreboard", "value": true, "ttl_ms": 200 }
```

---

### 2.3 原语三：`goal.*`（跨帧目标契约）

用于跨越多步模拟、需观测进度或中途干预的持续任务（如自动寻路、蓄力拉弓、持续采集）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | string | 是 | `"goal.start"` / `"goal.update"` / `"goal.commit"` / `"goal.cancel"` |
| `id` | string | `start` 必填；其余可选 | 跨会话唯一的请求 ID，与 `actor` 组成幂等键 `(actor, id)` 并关联回执 |
| `goal_id` | string | 是 | 任务实例唯一 ID，与 `actor` 组成任务主键 `(actor, goal_id)` |
| `action` | string | 仅 `start` | 动作名称 |
| `params` | object | 否 | 各阶段参数（如 `commit` 附带投掷速度） |
| `state_seq` | int | 仅 `start` 可选 | 发起决策时依据的状态帧版本号 |
| `ts_ms` | int | 否 | 可选毫秒级时间戳 |

- **生命周期与终态**：
  - 终态严格限定为 4 种：**`succeeded`** / **`failed`** / **`cancelled`** / **`interrupted`**。
  - `goal.update` 的 `params` 为**整体替换**，且禁止修改决定槽位作用域的字段（如 `unit_id`，违者拒绝报 `invalid_params`）。
  - `goal.commit` 表示结束持续阶段并提交结算，**成功即进入终态**（`succeeded` 或 `failed`）；不支持 `commit` 的动作（如 `move_to`）返回 `unsupported`。
  - **超时兜底**：若 `action_defs` 配置了 `max_duration_ms`，超时未结束的任务自动进入终态（`failed` 或 `cancelled`），防止客户端在线卡死导致永久蓄力。
  - **终态兜底**：对不存在或已终态的 `(actor, goal_id)`，`goal.cancel` 幂等返回当前终态或 `noop`；`goal.update` 与 `goal.commit` 返回 `goal_not_active`。

```json
// 启动任务
{ "type": "goal.start", "id": "r_02", "goal_id": "g_01", "action": "locomotion.move_to", "params": { "x": 12.5, "z": -4.0 } }

// 更新目标（整体替换 params；若非法被拒，仅拒绝该 id，不影响 g_01 运行）
{ "type": "goal.update", "id": "r_03", "goal_id": "g_01", "params": { "x": 14.0, "z": -2.5 } }

// 提交结算（如蓄力放箭）
{ "type": "goal.commit", "id": "r_04", "goal_id": "g_02", "params": { "release_speed": 1.0 } }
```

---

### 2.4 组合容器：`batch`（可选：同帧打包 / Same-Tick Bundle）

要求在同一逻辑步内**严格按顺序生效、固定遇错即停**的跨原语组合（非事务，失败不回滚）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"batch"` | 是 | 固定值 |
| `id` | string | 含 `delta` 子项时必填；其余可选 | 跨会话唯一打包 ID，用于整包幂等去重及关联顶层校验失败回执 |
| `actor` | string | 单连接复用多操作者必填；其余可选 | 归属的单一操作者（子项统一继承，禁止混装多个 `actor`） |
| `items` | object[] | 是 | `signal` / `act` / `goal.*` 数组（禁止嵌套 `batch`） |

- **顺序与错误规则**：
  - **顶层预检**：执行任何子项之前，须先完成顶层结构校验（`items` 非空、无嵌套 `batch`、无混装多 `actor`、若包含任意 `delta` 子项则必须携带顶层 `id`）；不合法则整包拒绝（`batch_invalid`），不执行任何子项。
  - **严格按序、不做折叠**：按 `items` 顺序逐条执行（不折叠紧邻 `signal`，避免吞掉 `true → false` 点按），且前一条 `signal` 生效后**须在下一条执行前被游戏状态消费**（保证 `[瞄准, 开火]` 按序生效）。
  - **遇错即停**：包内任意项（含 `signal`）格式非法、状态门控拒绝或执行失败，均立即终止后续项；其中 `signal` 被高优先级槽位压制时**在批内按失败处理以终止后续项，但不触发 Out 格式告警**。
  - 包内 `act` 与 `goal.*` 仍按各自 `(actor, id)` 去重；建议走可靠有序通道。

```json
{
  "type": "batch",
  "id": "r_05",
  "items": [
    { "type": "act", "id": "r_06", "action": "weapon.switch", "params": { "weapon": "sniper" } },
    { "type": "signal", "action": "camera.look_delta", "value": [15.0, -2.0] },
    { "type": "act", "id": "r_07", "action": "combat.fire" }
  ]
}
```

---

## 3. 世界端执行模型与四条铁律

> **线程与处理流水线约定**：所有收到的 In 消息先入队，**仅在仿真线程按 tick 消费**。单条消息严格按以下固定顺序处理：
> **`解析 → 鉴权 → 查重 → 参数校验 → 状态门控 → state_seq → 仲裁 → 执行 → 缓存`**

### 铁律 1：按 `actor` 分窗幂等与缓存边界

- **统一幂等键**：请求级幂等键统一为 **`(actor, id)`**（覆盖 `act`、`goal.start`、携带 `id` 的 `goal.update` / `commit` / `cancel` 与 `batch`）；`goal` 实例主键为 **`(actor, goal_id)`**。请求 `id` 须跨会话唯一。
- **按 `actor` 分窗与防淘汰**：滑动窗口**按 `actor` 独立维护**（推荐每 `actor` 保留最近 60 秒或 1000 条），避免高 APM 操作者挤掉他人记录；**运行中 `goal` 对应的 `goal.start` 记录不得被淘汰**。
- **查重与冲突**：查重位于 `state_seq` 校验之前。窗口内命中相同 `(actor, id)` 时：
  - 指纹取**除 `ts_ms` 外的整条规范化消息**（键排序 + 数值规范化）；指纹一致直接返回原缓存结果（对于重发的 `goal.start`，返回该任务**当前状态**）；
  - 指纹不一致，或对运行中/窗口内已存在的 `(actor, goal_id)` 以不同 `id` 再次发送 `goal.start`，拒绝执行并返回 `id_conflict`（且**不覆盖原缓存记录**）。
- **拒绝结果缓存**：校验/门控/仲裁拒绝的结果一律写入幂等缓存，客户端重试须换新 `id`；**特例：鉴权失败（`actor_unauthorized`）不写入缓存**（防止其他连接污染某 `actor` 的 `id` 空间）。

### 铁律 2：每 Tick 求值模型与 `signal` 活跃定义

- **`active` 精确定义**：某条 `signal` 被判定为 `active`，当且仅当它未过期、非 `keep_last` 保持态，且：
  - `mode = "absolute"`：**收到即算 `active`**（`ttl_ms <= 0` 显式撤销除外）。*注：本地 Mod 或外设适配层仅应在人类实际操控时发送 `absolute` 信号，不可在空闲时每帧发送 `0`（否则会以高优先级永久锁死低优先级 AI）。*
  - `mode = "rate"` / `"delta"`：**值非默认**（含非零 `delta`）。
- **每 tick 执行步骤（仅在仿真线程）**：
  1. **过期与释放**：对过期 `signal` 执行 `on_timeout`；对滞留期已过、当前不 `active` 且无运行中 `goal` 的 `owner` 释放 `channel`。
  2. **无主补选**：对当前无主的 `channel`，从仍有效的存量 `active` 信号中选出 `owner`（`priority` 最高者胜出；同优先级现任优先，再按 `actor` 字典序）。
  3. **稳定排序**：本 tick 待处理队列按 **`(priority 降序, actor)` 稳定排序**；同一 `actor` 严格保持到达顺序，`batch` 保持整体不拆开。
  4. **逐条执行**：
     - **`signal`**：先按 `(actor, action)` 入库（执行格式校验、越界钳位与四元数归一化）；若 `active` 且（`channel` 无主或优先级严格高于当前 `owner`）则接管为 `owner`；仅当发件方是当前 `owner` 或合法 `additive` 时立即生效，且**下一条消息执行前须被游戏消费**。
     - **`act` / `goal.*`**：按此刻 `channel` 归属完成仲裁后立即执行。
  5. **续期与清零**：本 tick 内 `owner` 仍 `active` 则续期 `hold_ms`；tick 末**清空全部 `delta` 缓冲（含被压制的）**。

### 铁律 3：内部槽位映射、同源策略与跨源仲裁

- **内部映射与多槽位原子性**：
  - 归属按 `(控制对象, channel[, scope])` 决定，数值按 `action` 读取；不同控制对象或不同槽位天然并行。
  - 占多个 `channel` 或多单位（如 `unit_ids: [1, 2, 3]`）的 `act` / `goal.*`：**整体接受或整体拒绝**；运行中任一 `channel` 或单位被抢占，则整个 `goal` 中断（`interrupted`, `reason: "slot_override"`）。
- **同源规则（同一 `actor` 同槽位）**：
  - 携带**不同 `goal_id`** 的新 `goal.start` 自动取消自身运行中的旧 `goal` 并启动新任务（同 `goal_id` 以新 `id` 再次 `start` 按铁律 1 返 `id_conflict`）；
  - 同槽位存在自身运行中 `goal` 时，同源 `signal` 按 `action_defs.on_own_signal` 处理（默认 `"ignore"`：不打断且不生效；`"cancel"`：取消自身 `goal` 并接管；`"blend"`：与自身 `goal` 叠加微调）；
  - 同源 `act` 按 `interrupts_goal`（默认 `true`）决定是否打断自身 `goal`。
- **跨源仲裁（不同 `actor` 争抢同一槽位）**：
  - **独占模式（`mix: "exclusive"`，默认）**：
    - 无运行中 `goal` 时，优先级严格高于当前 `owner` 的 `active` `signal` / `act` / `goal.start` 立即接管并刷新 `hold_ms`（默认 `300`ms，单动作可配 `0`）；低优先级或同级在 `hold_ms` 过期前被压制（`act` / `goal.start` 返 `slot_busy`，`signal` 不生效且不产生回执）。
    - 已有他人运行中 `goal` 时，跨源打断统一要求优先级**严格大于**当前占用者；低优先级或同级的 `act` 即使 `interrupts_goal = false` 也返回 `slot_busy`。满足门控的高优先级 `act` 按 `interrupts_goal` 决定是否打断，并在成功后刷新 `hold_ms`。
    - 跨源打断他人 `goal` 时触发 `interrupted`（`reason: "slot_override"`），由 Out 通知原 `actor` 重规划，**不自动恢复旧 `goal`**。
  - **叠加模式（`mix: "additive"`，仅限 `delta` 类 `signal`）**：
    - 仅叠在当前 `owner` 之上，受单 tick 幅度上限（`delta_tick_limit`）约束；不改变 `owner`、不刷新 `hold_ms`、不打断运行中 `goal`。
    - 当 `channel` 被更高优先级的 `goal` 占用时，`additive` 无效。彻底关闭 AI 叠加由 Mod 本地开关处理。
- **外设阶段预留**：持续追踪型传感器的活跃死区阈值、`hold_ms` 在变速仿真下的时钟基准，留待多外设阶段按需细化。

### 铁律 4：持续状态门控与代次化断连清理

- **持续状态门控（`available_in`）**：
  - 每个动作在 `action_defs` 声明允许执行的游戏状态集合（`available_in`，缺省 `["gameplay"]`，如 UI 动作可声明 `["gameplay", "menu"]`）。
  - 处于非允许状态期间，对应消息**持续拒绝（`not_controllable`）**、不入库并清空该槽位 `delta` 缓冲。
  - **撤销特例**：`goal.cancel` 与 `signal(ttl_ms <= 0)` 仅用于撤销输入，**任何游戏状态下均放行**。
  - **状态切换清理**：进入不可控状态时，复位不再可用动作的活跃 `signal` 并释放 `hold_ms`；可恢复暂停态（暂停/菜单）中运行中 `goal` 默认保留待恢复，不可恢复切态（过场、切关、死亡）强制取消运行中 `goal`。
- **代次化断连清理**：
  - 断连清理绑定**连接代次（connection generation）**，防止迟到的旧连接断连事件误清重连后的新会话。
  - 仅清理断开 `actor` 的活跃 `signal`（按 `on_timeout` 复位）、取消其运行中 `goal` 并立即释放其 `hold_ms`，绝不影响其他在线操作者；**保留滑动窗口内的幂等记录**。

---

## 4. 附录

### 附录 A：`action_defs` 最小配置速查表

下表列出本文档引用的世界端动作配置项（具体下发协议与完整 Schema 由握手 / Out 规范定义）：

| 字段名 | 类型 | 默认值 | 适用场景备注 |
|---|---|---|---|
| `channels` | string[] | `[action]` | 逻辑控制通道列表（如 `["move"]`）；第一阶段 `signal` 仅限单元素 |
| `mode` | `"absolute"` \| `"rate"` \| `"delta"` | *(仅 `signal` 必填)* | 固定该 `signal` 动作的模式，报文不再传 `mode` |
| `mix` | `"exclusive"` \| `"additive"` | `"exclusive"` | 跨源仲裁模式；`"additive"` 仅限 `delta` 类 `signal`（如副驾驶压枪） |
| `delta_tick_limit` | number \| number[] | *(仅 `additive` 必填)* | `additive` 单 tick 叠加幅度上限 |
| `on_timeout` | `"default"` \| `"keep_last"` | `"default"` | `signal` 超期策略；`absolute` 向量与姿态须注册显式安全默认值 |
| `max_ttl_ms` | int | `5000` | `signal` 租约上限（毫秒），超限静默钳位 |
| `hold_ms` | int | `300` | 高优先级抢占后的保护滞留窗（毫秒）；建造等动作可配 `0` |
| `max_seq_lag` | int \| null | `null` | 允许落后最大帧数（`null` 不查，`0` 严格匹配）；**仅建议低频决策动作开启**，应 `≥` 典型 RTT 帧数 |
| `require_seq` | bool | `false` | 是否强制要求客户端携带 `state_seq` |
| `interrupts_goal` | bool | `true` | 满足门控的 `act` 是否打断同 `channel` 运行中 `goal` |
| `on_own_signal` | `"ignore"` \| `"cancel"` \| `"blend"` | `"ignore"` | 同源 `signal` 遇到自身运行中 `goal` 时的行为 |
| `available_in` | string[] | `["gameplay"]` | 允许执行该动作的游戏状态集合（`goal.cancel` 与 `ttl_ms <= 0` 除外） |
| `max_duration_ms` | int \| null | `null` | `goal` 最大运行时长上限（毫秒），防在线卡死永久蓄力 |
| `reference_frame` | `"world"` \| `"local"` | `"world"` | 仅 3D 绝对空间姿态类动作适用 |

### 附录 B：原因码全集（统一小写 `snake_case`，由 Out 规范封装返回）

| 原因码 | 触发场景 |
|---|---|
| `malformed` | 未知 `type` 或缺少必填字段 |
| `actor_unauthorized` | `actor` 未注册、越权，或 `params` 作用域（如 `unit_id`）超出授权范围 |
| `id_conflict` | 窗口内同 `(actor, id)` 指纹不一致，或对已存在 `(actor, goal_id)` 以新 `id` 再次 `goal.start` |
| `unknown_action` | 未注册的 `action` 名 |
| `invalid_params` | 参数类型/取值非法，或 `goal.update` 试图修改作用域字段 |
| `not_controllable` | 当前游戏状态不在 `available_in` 允许集合内 |
| `seq_stale` | `state_seq` 缺失（当 `require_seq=true`）或超出 `[current_seq - max_seq_lag, current_seq]` |
| `slot_busy` | 目标 `channel`/单位正被他人占用且优先级不足以接管/打断 |
| `slot_override` | `goal` 被更高优先级跨源打断时的 `interrupted` 原因 |
| `goal_not_active` | 对不存在或已终态的 `(actor, goal_id)` 发送 `goal.update` 或 `goal.commit` |
| `unsupported` | 对不支持 `goal.commit` 的动作调用 `goal.commit` |
| `batch_invalid` | `batch` 顶层预检失败（空 `items`、嵌套 `batch`、混装多 `actor`、含 `delta` 缺 `id`） |
| `noop` | 对不存在或已终态的 `(actor, goal_id)` 发送 `goal.cancel` 时的幂等空操作 |

### 附录 C：3D 空间姿态约定（可选扩展）

仅在涉及 3D 绝对空间姿态时适用（2D 与常规游戏可忽略）：
- **坐标系**：位置单位为米（m），采用**右手坐标系、Y 轴向上、-Z 为前向**（对齐 **OpenXR**；注意 glTF 2.0 资产正面朝 `+Z`，导入时须另做 180° Y 轴转换）。
- **旋转与姿态数组**：旋转采用单位四元数 `[qx, qy, qz, qw]`；6DoF 姿态数组固定为 7 元组 `[px, py, pz, qx, qy, qz, qw]`。
- **四元数校验顺序**：先查有限性（拒绝 `NaN` / `Infinity`）→ 模长 `< 1e-6` 丢弃 → 自动归一化。
