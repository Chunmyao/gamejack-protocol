# GameJack 核心协议规范：In 方向（Actor → World）

> 状态：v1.4 正式冻结版（面向 AI 控制与本地人机同玩，已通过 3000 轮 Fuzz 与乱序验证；`keep_last`、`batch`、`goal.update`、`scope`、3D 姿态与 `ts_ms` 留作二期可选扩展）

## 1. 边界与基础约定

- **适用范围**：定义所有外部操作者（AI 智能体、人类外设、无障碍设备、人机混合体）向模拟世界（游戏引擎 / 仿真器）发送的控制面输入。
- **生效时机（ASAP）**：所有 In 消息按到达后的下一个仿真 tick 立即生效，不做延迟排程或回溯判定。
- **操作者与传输无关**：内核不区分输入源类型，不绑定底层传输（默认 WebSocket + JSON；高频场景可在传输层协商切换为二进制帧、UDP / WebRTC DataChannel 或本机共享内存 SHM，语义一致）。
  - **防乱序边界**：单连接内防乱序与跨重连隔离旧包由**传输层绑定**负责（WS / SHM 天然有序；无序 UDP 通道须在传输层通过会话 ID 与包序号丢弃旧包）。
- **外围适配边界**：按键防抖、双击、长按防误触、摇杆死区、手势识别、传感器融合等均由外设适配层或游戏原生输入层处理，不进入 GJ 内核。
  - **本地人机同玩捷径**：本地玩现有游戏时，人类键鼠/手柄无需改走网络 JSON；游戏 Mod 可直接将原生人类输入映射为内置高优先级 `actor`（如 `priority = 100`）参与同一套仲裁；本地同屏多人时每个物理输入设备须映射为独立 `actor`（如 `local_pad_1` / `local_pad_2`）。
- **身份、控制对象与优先级**：每个逻辑操作者由 `actor` 唯一标识，在连接 / 注册时由世界端绑定**控制对象**（如 `player_1` / `vehicle_1`）与整数 `priority`（如 人类 = 100，AI = 50）。
  - 多人绑定**同一控制对象** → 副驾驶 / 人机共驾（不同 `channel` 并行，同 `channel` 按优先级仲裁）；
  - 多人绑定**不同控制对象** → 同屏双人 / AI 队友（槽位完全隔离，互不干扰）。
- **状态帧号（`state_seq`）基准**：世界端维护当前状态帧号 `current_seq`，**同一会话内单调递增，切关不归零**。
- **时间单位**：协议内所有时间字段统一采用**毫秒（`_ms`）**。
- **前向兼容与能力协商**：
  - 未识别的非语义扩展字段默认忽略；**改变执行语义的新字段（如未来的定帧执行 `at_seq`）必须经握手能力协商启用，不得依赖“忽略未知字段”静默兼容**。
  - 收到未知 `type` 或缺少必填字段的报文一律拒绝，原因码为 `malformed`。
- **与 Out 规范的边界**：本文档仅定义输入形态、执行规则与原因码（统一小写 `snake_case`）；具体回执报文格式、限频告警策略、世界事件（`events`）及当前槽位占用状态的公开，由 **Out 规范** 统一定义。

---

## 2. 公共头与三原语

### 2.0 公共可选头字段（所有 In 消息共享）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `actor` | string | 单连接单操作者可省；单连接复用多操作者**必填** | 操作者标识。连接仅允许使用已授权给自身的 `actor`，未注册或越权一律拒绝（`actor_unauthorized`） |

> 注：控制槽位不暴露给客户端，统一由世界端按 **`(控制对象, channel)`** 在内部映射；第一阶段每个动作固定归属单个 `channel`（在 `action_defs.channel` 声明，缺省等于 `action` 名）。

- **`state_seq` 校验规则（适用于 `act` 与 `goal.start`）**：
  - 未携带 `state_seq` 时放行（兼容不感知帧号的实时外设）。
  - 携带 `state_seq` 且该动作配置了 `max_seq_lag`（`0` 严格等于当前帧，`N > 0` 允许落后不超过 `N` 帧）时，对照**本 tick 开始时冻结的 `current_seq`**，须满足 `current_seq - max_seq_lag <= state_seq <= current_seq`，越界拒绝报 `seq_stale`。
  - 仅建议对低频决策类动作（回合制、LLM 慢思考出招）开启 `max_seq_lag`，实时高频动作不应开启；`max_seq_lag` 应 `≥` 典型 RTT 帧数。

---

### 2.1 原语一：`act`（离散瞬时动作）

用于不可拆分、在单次逻辑步内完成结算的瞬时操作（如跳跃、开火、切目标、使用物品、回合制移动/建造）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"act"` | 是 | 固定值 |
| `id` | string | 是 | 跨会话唯一的请求 ID，与 `actor` 组成幂等键 `(actor, id)` |
| `action` | string | 是 | 动作名称（推荐 `domain.name`） |
| `params` | object | 否 | 动作参数，无参动作可省略 |
| `state_seq` | int | 否 | 发起决策时依据的状态帧版本号 |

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

用于随时间连续变化的物理量或持续按住状态（如摇杆移动、视角转动、油门、按住看战绩表）。无需逐包回执。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"signal"` | 是 | 固定值 |
| `action` | string | 是 | 动作名称（其 `mode` 在 `action_defs` 中固定，报文不传 `mode`） |
| `value` | number \| number[] \| bool | 是 | 标量、向量或布尔值 |
| `ttl_ms` | int | 条件必填 | `absolute` 与 `rate` 必填；`delta` 禁止携带（携带视为 `invalid_params`） |

- **`mode` 下放**：`mode`（`"absolute"` / `"rate"` / `"delta"`）在 `action_defs` 中固定；同一 `action` 仅对应一种 `mode`（例如鼠标与摇杆转视角拆分为 `camera.look_delta` 与 `camera.look_rate`，归属同一 `channel: "aim"`；AI 辅助压枪声明为独立的 `camera.assist_delta` 并配 `mix: "additive"`）。
- **`delta` 通道约束**：`delta`（相对增量，不入库、应用一次即丢）**必须走可靠有序通道**。
- **超时复位**：`ttl_ms` 默认按实时单调墙钟计时（变速仿真可在握手声明切换 `sim_time`）；超期一律复位为默认值（`number → 0`、`bool → false`、`rate` 向量 → 全零；`absolute` 向量须注册显式安全默认值）。
- **显式撤销与校验**：
  - `ttl_ms <= 0` 表示**显式撤销本信号**（不以本条 `value` 改写存量值，立即复位默认值并退出活跃集，已在计时的 `hold_ms` 照常走完）；`ttl_ms > max_ttl_ms` 静默钳位至上限。
  - **非法格式**（未知 `action`、类型/维度不匹配、`delta` 携带 `ttl_ms`、非有限数值 `NaN`/`Infinity`）→ 丢弃并通过 **Out 限频告警**；**合法但被槽位压制或忽略** → **不告警、不产生 `slot_busy` 回执**，仅通过 Out 槽位占用状态公开。

```json
// 速率信号（mode="rate"）
{ "type": "signal", "action": "locomotion.move", "value": [0.0, 1.0], "ttl_ms": 200 }

// 相对增量信号（mode="delta"）
{ "type": "signal", "action": "camera.look_delta", "value": [12.5, -3.0] }

// 布尔持续信号（mode="absolute"）
{ "type": "signal", "action": "ui.scoreboard", "value": true, "ttl_ms": 200 }
```

---

### 2.3 原语三：`goal.*`（跨帧目标契约）

用于跨越多步模拟、需观测进度或中途干预的持续任务（如自动寻路、蓄力拉弓、持续采集）。中途更改目标直接发新的 `goal.start`（新 `goal_id`）自动替换旧任务。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | string | 是 | `"goal.start"` / `"goal.commit"` / `"goal.cancel"` |
| `id` | string | 是 | 跨会话唯一的请求 ID，与 `actor` 组成幂等键 `(actor, id)` 并关联回执 |
| `goal_id` | string | 是 | 任务实例唯一 ID，与 `actor` 组成任务主键 `(actor, goal_id)` |
| `action` | string | 仅 `start` | 动作名称 |
| `params` | object | 否 | 启动或提交参数（`commit` 参数与存量 `params` 合并覆盖） |
| `state_seq` | int | 仅 `start` 可选 | 发起决策时依据的状态帧版本号 |

- **生命周期与终态**：
  - 终态限定为 4 种：**`succeeded`** / **`failed`** / **`cancelled`** / **`interrupted`**。
  - `goal.commit` 结束持续阶段并提交结算，**成功即进入终态**（`succeeded` 或 `failed`）；不支持 `commit` 的动作返回 `unsupported`。
  - 若 `action_defs` 配置了 `max_duration_ms`，按仿真时间（`sim_time`，**不计暂停时间**）计时，超时固定进入终态 **`failed`**（原因 `timeout`）。
  - 对不存在或已终态的 `(actor, goal_id)`，`goal.cancel` 幂等返回当前终态或 `noop`；`goal.commit` 返回 `goal_not_active`。

```json
// 启动任务
{ "type": "goal.start", "id": "r_02", "goal_id": "g_01", "action": "locomotion.move_to", "params": { "x": 12.5, "z": -4.0 } }

// 提交结算（如蓄力放箭）
{ "type": "goal.commit", "id": "r_03", "goal_id": "g_02", "params": { "release_speed": 1.0 } }
```

---

## 3. 世界端执行模型与四条铁律

> **线程与处理流水线**：所有收到的 In 消息先入队，**仅在仿真线程按 tick 消费**。单条消息严格按固定顺序处理：
> **`解析 → 鉴权 → 查重 → [goal.commit/cancel 定位实例反查 action_defs] → 参数校验 → 状态门控 → state_seq → 仲裁 → 执行 → 缓存`**
> （`goal.commit / cancel` 若未找到实例或已终态，在定位步骤直接结算 `goal_not_active` / `noop`。）

### 铁律 1：按 `actor` 分窗幂等与缓存边界

- **统一幂等键**：请求级幂等键统一为 **`(actor, id)`**（覆盖所有 `act` 与 `goal.*`）；`goal` 实例主键为 **`(actor, goal_id)`**。请求 `id` 须跨会话唯一。
- **按 `actor` 分窗与防淘汰**：滑动窗口**按 `actor` 独立维护**（推荐每 `actor` 保留最近 60 秒或 1000 条）；**运行中 `goal` 对应的 `goal.start` 记录独立存储、不占滑动窗口配额**，进终态后再随窗口淘汰。
- **查重与冲突**：查重位于 `state_seq` 校验之前。窗口内命中相同 `(actor, id)` 时：
  - 指纹**只取本规范定义的字段**（`type`、`id`、`actor`、`action`、`params`、`state_seq`、`goal_id`，其中 `params` 整体计入；忽略未知字段，键排序 + 数值规范化）；指纹一致直接返回原缓存结果（原结果为拒绝则原样返回拒绝；已创建的 `goal.start` 返回该任务**当前状态**）；
  - 指纹不一致，或对**已成功创建**（运行中或窗口内未淘汰）的 `(actor, goal_id)` 以不同 `id` 再次发送 `goal.start`，拒绝执行并返回 `id_conflict`（且**不覆盖原缓存记录**）。被拒 `goal.start` **不占用 `goal_id`**，换新 `id` 可正常重试。
- **拒绝结果缓存**：校验/门控/仲裁拒绝的结果一律写入幂等缓存，重试须换新 `id`；**特例：鉴权失败（`actor_unauthorized`）不写入缓存**。

### 铁律 2：每 Tick 唯一执行与仲裁定义

- **`active` 精确定义**：某条 `signal` 为 `active`，当且仅当它未过期且：
  - `mode = "absolute"`：**收到即算 `active`**（`ttl_ms <= 0` 显式撤销除外）。*注：本地 Mod 或外设适配层仅应在人类实际操控时发送 `absolute` 信号，不可空闲每帧发 `0` 锁死 AI。*
  - `mode = "rate"` / `"delta"`：**值非默认**（含非零 `delta`）。
- **每 tick 执行步骤（仅在仿真线程，本文档唯一的仲裁规则定义）**：
  1. **过期与释放**：冻结本 tick 的 `current_seq`；对过期 `signal` 复位为默认值；`owner` 滞留期已过、当前不 `active` 且无运行中 `goal` 时释放 `channel`。
  2. **无主补选**：对当前无主的 `channel`，从仍有效的存量 `active` 的 `exclusive` 信号中补选 `owner`（`priority` 最高者胜出；同优先级现任优先，再按 `actor` 字典序破平）。
  3. **稳定排序**：本 tick 待处理队列**必须**按 **`(priority 降序, actor 字典序)` 稳定排序**（同一 `actor` 保持到达顺序），确保同 tick 内同优先级多 `actor` 零顺序分歧。
  4. **逐条执行**：
     - **`signal`**（先完成格式校验与越界钳位）：
       - `ttl_ms <= 0` → 显式撤销（不改写存量值，复位为默认值，不刷新 `hold_ms`）；
       - `mix = "additive"`（仅限 `delta`）→ 不参选、不改 `owner`、不刷新 `hold_ms`、不打断 `goal`；`channel` 上无更高优先级 `goal` 时按每 `channel` 每 tick 净叠加量上限 `[-delta_tick_limit, +delta_tick_limit]` 钳位叠加生效（允许同 tick 反向修正；无主则叠在默认基线上）；
       - **`absolute` / `rate` 即使被压制也写入该 `actor` 自身存量**（防释放后复活旧值）；`delta` 不入库；
       - 自身在该 `channel` 有运行中 `goal` → 按 `on_own_signal` 处理（`"ignore"` 默认不生效；`"cancel"` 仅由 `active` 信号触发，取消自身 `goal` 并接管）；
       - 否则（`exclusive`）：已是 `owner` → 若 `active` 则置 `acted_this_tick` 并取 `max(原值, now + hold_ms)`；若 `active` 且（无主或优先级严格高于当前 `owner`）→ 若原 `owner` 有运行中 `goal` 先触发 `interrupted(slot_override)`（不自动恢复），再接管为 `owner` 并**重新计时 `hold_until = now + hold_ms`**。
     - **`act`**：
       - 若 `channel` 上有他人 `goal` 且自身优先级 `≤` 对方 → 拒绝（`slot_busy`，即使 `interrupts_goal = false`）；
       - 若 `channel` 上无 `goal` 但他人为 `owner` 且自身优先级 `≤` 对方 → 拒绝（`slot_busy`）；
       - 通过门控后：若存在运行中 `goal` 且 `interrupts_goal = true`，则打断（同源 `cancelled`，跨源 `interrupted(slot_override)`）；
       - 若与他人 `goal` 并存（`interrupts_goal = false`），旁路执行，**不改 `owner`、不续 `hold_ms`**；
       - 若 `hold_ms = 0`，执行成功但**不写 `owner`**（若其打断了他人 `goal`，释放 `channel` 为无主）；
       - 其余成功者成为 `owner`：同 `owner` 取 `max(原值, now + hold_ms)`，**跨源换 `owner` 重置为 `now + hold_ms`**。
     - **`goal.start`**：
       - 若 `channel` 上有他人 `goal` 或他人 `owner` 且自身优先级 `≤` 对方 → 拒绝（`slot_busy`）；
       - 通过门控后：若自身在同 `channel` 有不同 `goal_id` 的旧 `goal` 则取消之（不清空 `owner` 与已有滞留期）；若他人有 `goal` 则触发 `interrupted(slot_override)`；
       - 成为 `owner` 并绑定 `goal`（同时**清空自身在该 `channel` 的存量 `signal`**，防止任务取消后旧信号复活）：同 `owner` 取 `max(原值, now + hold_ms)`，跨源换 `owner` 重置为 `now + hold_ms`。
     - **`goal` 终态释放规则**：
       - 主动取消（`goal.cancel`）、断连（`disconnected`）或不可恢复切态（`state_changed`）→ 立即释放 `owner` 并清零 `hold_ms`；
       - 自然结束（`goal.commit` 结算为 `succeeded` / `failed`，或超时 `failed(timeout)`）→ 保留剩余 `hold_ms`（开发者可通过给该动作配 `hold_ms = 0` 关闭结束后的缓冲期）；
       - 同源 `goal.start` 替换自身旧 `goal` → 不清空 `owner`，按 `max(原值, now + hold_ms)` 续期。
  5. **续期**：`owner` 本 tick `active` 或 `acted_this_tick` 为真时，取该 `channel` 上本 tick 活跃动作的最大 `hold_ms` 续期。
- **游戏读到的生效值**：
  - **`delta`**：不入库，应用一次即丢；被压制的直接丢弃，不跨 tick 积攒。
  - **`absolute` / `rate`**：若当前 `owner` 在该 `channel` 上有运行中 `goal`，**不读其 `signal`**（返回默认值，Mod 须将其视为**无输入**，不得把油门 `0` 写回去与 `goal` 抢控制）；否则有 `owner` 时取 `owner` 对该 `action` 的存量值，无 `owner` 时取默认值。

### 铁律 3：仲裁设计说明（非重复定义）

- 具体状态转换以铁律 2 为唯一基准；不同控制对象或不同 `channel` 天然并行。
- 跨源打断他人 `goal` 后不自动恢复，由 Out 通知原 `actor` 重规划；彻底关闭 AI 的 `additive` 叠加由 Mod 本地开关处理。
- 持续追踪型传感器的活跃死区阈值、`hold_ms` 变速时钟基准等留待多外设阶段细化。

### 铁律 4：持续状态门控与代次化断连清理

- **持续状态门控（`available_in`）**：
  - 每个动作在 `action_defs` 声明允许执行的游戏状态集合（缺省 `["gameplay"]`）；`menu` 等非 `gameplay` 动作**须使用独立 `channel`（如 `"ui"`）**，避免与暂停保留中的 `gameplay` 任务冲突。
  - 处于非允许状态期间，世界端**仍须照常消费 In 队列**并对不可用消息持续拒绝（`not_controllable`）、不入库、直接丢弃 `delta`。
  - **撤销特例**：`goal.cancel` 与 `signal(ttl_ms <= 0)` 仅用于撤销输入，**任何游戏状态下均放行**。
  - **状态切换清理**：世界端为每个游戏状态声明语义策略 **`run` / `pause` / `cancel`**（推荐默认映射：`gameplay → run`，`pause` / `menu → pause`，`cutscene` / `level_change` / `dead → cancel`；游戏可按需注册自定义状态如 `dialogue`、`inventory`、`loading`）。进入不可控状态时，不再可用动作的活跃 `signal` 与 `act` 持有的 `owner` 一律复位并释放 `hold_ms`（**`channel` 上有运行中 `goal` 时只清零滞留期，保留 `owner`**）；`pause` 策略状态中运行中 `goal` 默认保留待恢复（不计仿真耗时；若暂停期间外设松开蓄力导致 `commit` 被拒，恢复时由适配层按实际按键补发或取消）；`cancel` 策略状态强制取消不再可用的运行中 `goal`（原因 `state_changed`）。
- **代次化断连清理**：
  - 断连清理绑定**连接代次（connection generation）**，防止迟到的旧连接断连事件误清重连后的新会话。
  - 仅清理断开 `actor` 的全部存量 `signal`（复位为默认值）、取消其运行中 `goal`（原因 `disconnected`）并立即释放其 `hold_ms`，绝不影响其他在线操作者；**保留滑动窗口内的幂等记录**。

---

## 4. 附录

### 附录 A：`action_defs` 最小配置速查表

| 字段名 | 类型 | 默认值 | 适用场景备注 |
|---|---|---|---|
| `channel` | string | `action` | 逻辑控制通道名（如 `"move"`、`"aim"`、`"ui"`） |
| `mode` | `"absolute"` \| `"rate"` \| `"delta"` | *(仅 `signal` 必填)* | 固定该 `signal` 动作的模式，报文不再传 `mode` |
| `default` | number \| number[] \| bool | 标量 `0`/`false`；`rate` 向量全零 | `signal` 默认值；`absolute` 向量必须显式声明安全默认值 |
| `mix` | `"exclusive"` \| `"additive"` | `"exclusive"` | 跨源仲裁模式；`"additive"` 仅限独立 `delta` 类 `signal`（如 `camera.assist_delta`） |
| `delta_tick_limit` | number \| number[] | *(仅 `additive` 必填)* | `additive` 每 `channel` 每 tick 净叠加量上限（钳位在 `[-limit, +limit]`） |
| `max_ttl_ms` | int | `5000` | `signal` 租约上限（毫秒），超限静默钳位 |
| `hold_ms` | int | `300` | 高优先级抢占后的保护滞留窗（毫秒）；建造等动作可配 `0` |
| `max_seq_lag` | int \| null | `null` | 允许落后最大帧数（`null` 不查，`0` 严格匹配）；**仅建议低频决策动作开启**，应 `≥` 典型 RTT 帧数 |
| `interrupts_goal` | bool | `true` | 满足门控的 `act` 是否打断同 `channel` 运行中 `goal` |
| `on_own_signal` | `"ignore"` \| `"cancel"` | `"ignore"` | 同源 `signal` 遇到自身运行中 `goal` 时的行为 |
| `available_in` | string[] | `["gameplay"]` | 允许执行该动作的游戏状态集合（`goal.cancel` 与 `ttl_ms <= 0` 除外） |
| `max_duration_ms` | int \| null | `null` | `goal` 最大仿真运行时长（不计暂停，毫秒），超时终态固定为 `failed(timeout)` |

### 附录 B：原因码全集（统一小写 `snake_case`，由 Out 规范封装返回）

**1. 请求拒绝 / 幂等返回码**

| 原因码 | 触发场景 |
|---|---|
| `malformed` | 未知 `type` 或缺少必填字段 |
| `actor_unauthorized` | `actor` 未注册或越权 |
| `id_conflict` | 窗口内同 `(actor, id)` 指纹不一致，或对已成功创建的 `(actor, goal_id)` 以新 `id` 再次 `goal.start` |
| `unknown_action` | 未注册的 `action` 名 |
| `invalid_params` | 参数类型/取值非法，或 `delta` 携带 `ttl_ms` |
| `not_controllable` | 当前游戏状态不在 `available_in` 允许集合内 |
| `seq_stale` | 携带的 `state_seq` 超出 `[current_seq - max_seq_lag, current_seq]` |
| `slot_busy` | 目标 `channel` 正被他人占用且优先级不足以接管/打断 |
| `goal_not_active` | 对不存在或已终态的 `(actor, goal_id)` 发送 `goal.commit` |
| `unsupported` | 对不支持 `goal.commit` 的动作调用 `goal.commit` |
| `noop` | 对不存在或已终态的 `(actor, goal_id)` 发送 `goal.cancel` 时的幂等空操作 |

**2. `goal` 终态原因码**

| 原因码 | 对应终态 | 触发场景 |
|---|---|---|
| `slot_override` | `interrupted` | `goal` 被更高优先级跨源打断 |
| `state_changed` | `cancelled` | 进入不可恢复切态（过场、切关、角色死亡）强制取消 |
| `timeout` | `failed` | 运行仿真时长超过 `max_duration_ms` |
| `disconnected` | `cancelled` | 操作者断连触发的清理取消 |
