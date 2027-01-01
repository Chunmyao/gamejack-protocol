# GameJack 核心协议规范：In 方向（Actor → World）

> 状态：修订版（第一阶段优先服务 AI 与人机同玩，保留多外设扩展接口）

## 1. 边界与基础约定

- **适用范围**：定义所有外部操作者（AI 智能体、人类外设、无障碍设备、人机混合体）向模拟世界（游戏引擎 / 仿真器）发送的控制面输入。
- **操作者与传输无关**：内核不区分输入源类型，不绑定底层传输（默认 WebSocket + JSON；高频场景可在传输层协商切换为二进制帧、UDP / WebRTC DataChannel 或本机共享内存 SHM，语义一致）。
  - **防乱序边界**：单连接内防乱序与跨重连隔离旧包由**传输层绑定**负责（WS / SHM 天然有序；无序 UDP 通道须在传输层通过会话 ID 与包序号丢弃旧包），不依赖应用层时间戳判乱序。
- **外围适配边界**：按键防抖、双击、长按防误触、摇杆死区、手势识别、传感器融合（IMU / SLAM）、音频特征提取均由外设适配层或游戏原生输入层处理，不进入 GJ 内核。
  - **本地人机同玩捷径**：本地玩现有游戏时，人类键鼠/手柄无需改走网络 JSON；游戏 Mod 可直接将原生人类输入映射为内置高优先级 `actor`（如 `priority = 100`）参与同一套槽位仲裁；本地同屏多人时每个物理输入设备须映射为独立 `actor`（如 `local_pad_1` / `local_pad_2`）。
- **身份、控制对象与优先级**：每个逻辑操作者由 `actor` 唯一标识，在连接 / 注册时由世界端绑定**控制对象**（如 `player_1` / `vehicle_1`）与整数 `priority`（如 人类 = 100，AI = 50）。
  - 多人绑定**同一控制对象** → 副驾驶 / 人机共驾（不同槽位并行，同槽位按优先级仲裁）；
  - 多人绑定**不同控制对象** → 同屏双人 / AI 队友（槽位完全隔离，互不干扰）。
- **状态帧号（`current_seq`）基准**：世界端维护当前状态帧号 `current_seq`，**同一会话内单调递增不归零；重连或切关视为新会话，重置帧号并从新会话起算**。
- **时间单位与时间戳（`ts_ms`）**：协议内所有时间字段统一采用**毫秒（`_ms`）**。`ts_ms` 为可选的毫秒级单调采样/发送时间戳（JSON 传输下不超过 53 位安全整数 `2^53 - 1`），用于延迟统计、运动插值或日志；不承担防乱序职责。
- **3D 空间姿态约定（可选扩展）**：仅在涉及 3D 绝对空间姿态时适用（2D 与常规游戏可忽略）——位置单位为米（m），采用**右手坐标系、Y 轴向上、-Z 为前向**（对齐 OpenXR / glTF），旋转为单位四元数 `[qx, qy, qz, qw]`；参考系（`world` / `local`）在 `action_defs` 声明。
- **前向兼容与非法报文**：世界端收到未识别的可选字段时**默认忽略**；收到未知 `type` 或缺少必填字段的报文一律拒绝，原因码为 `malformed`。
- **与 Out 规范的边界**：本文档仅定义输入形态、执行规则与结果/拒绝原因码（统一使用小写 `snake_case`）；具体回执报文格式、限频告警策略、世界事件（`events`）及当前槽位占用状态的公开，由 **Out 规范** 统一定义。

---

## 2. 公共头、三原语与打包容器

### 2.0 公共可选头字段（所有 In 消息共享）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `actor` | string | 否 | 操作者标识；默认绑定当前连接，仅单连接复用多操作者时显式携带（连接仅允许使用已授权给自身的 `actor`，未注册或越权一律拒绝，原因码 `actor_unauthorized`） |

> 注：控制槽位（`slot`）**不暴露给客户端**，统一由世界端按 `(控制对象, action[, 参数作用域])` 在内部映射（例如 RTS / 模拟经营可从 `params` 提取 `unit_id` 作为作用域，且须校验该实体属于当前 `actor` 的授权控制范围），防止越权或误填。

- **`seq` 校验规则（适用于 `act` 与 `goal.start`）**：
  - **不带不查**：未携带 `seq` 时直接放行（兼容不感知帧号的实时外设）。
  - **带了才查**：若该动作在 `action_defs` 中声明了 `seq_check`（`"strict"` 等价于 `N = 0`，或 `"window"` 允许落后不超过 `N` 帧），必须满足 `current_seq - N <= seq <= current_seq`；落后超限或超前于当前帧均拒绝执行，原因码为 `seq_stale`。
  - **适用面约束**：`seq_check` 仅建议对低频决策类动作（回合制、LLM 慢思考出招）开启，实时高频动作不应开启；使用 `"window"` 时，`N` 表示允许落后帧数，应 `≥` 典型 RTT 帧数。

---

### 2.1 原语一：`act`（离散瞬时动作）

用于不可拆分、在单次逻辑步内完成结算的瞬时操作（如跳跃、开火、切目标、使用物品）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"act"` | 是 | 固定值 |
| `id` | string | 是 | 客户端生成的请求唯一 ID，与 `actor` 组成复合幂等键 `(actor, id)` |
| `action` | string | 是 | 动作名称（推荐 `domain.name`） |
| `params` | object | 否 | 动作参数，无参动作可省略 |
| `seq` | int | 否 | 发起决策时依据的状态帧版本号 |
| `ts_ms` | int | 否 | 可选毫秒级时间戳 |

```json
{
  "type": "act",
  "id": "r_001",
  "action": "combat.attack",
  "params": { "target_id": "enemy_2" },
  "seq": 1042
}
```

---

### 2.2 原语二：`signal`（连续信号）

用于随时间连续变化的物理量或持续按住状态（如摇杆移动、视角转动、按住看战绩表）。无需逐包回执。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"signal"` | 是 | 固定值 |
| `action` | string | 是 | 动作名称 |
| `mode` | string | 是 | `"absolute"` / `"rate"` / `"delta"` |
| `value` | number \| number[] \| bool | 是 | 标量、向量、姿态数组或布尔值 |
| `ttl_ms` | int | 条件必填 | `absolute` 与 `rate` 必填；`delta` 不填 |
| `ts_ms` | int | 否 | 可选毫秒级时间戳 |

- **`delta` 通道约束**：`delta`（相对增量，同帧累加、读取后清零）**必须走可靠有序通道**；若未来外设必须走不可靠无序通道，适配层应改为发送单调递增累计值，而非裸 `delta`。
- **时钟基准**：`ttl_ms` 默认按实时单调墙钟计时，防止断连卡键；非 1:1 变速仿真或加速训练可在握手策略中声明切换为 `sim_time` 换算或步进确认。
- **超时策略（`on_timeout`）**：仅支持 `"default"` 与 `"hold"`（在 `action_defs` 声明，缺省为 `"default"`）：
  - `"default"`：超期后复位至默认值（标量兜底 `number → 0`、`bool → false`；向量 / 姿态等非标量须在注册时提供显式安全默认值）；
  - `"hold"`：超期后保持末值（Out 侧可标记为 `untracked`）；向量 / 姿态等非标量若声明 `"hold"`，亦须在注册时提供显式安全初始/兜底默认值，否则退化为 `"default"`。
- **越界、归一化与告警边界**：
  - `ttl_ms <= 0` 视为立即触发超时策略；超过 `max_ttl_ms` 时静默钳位至上限。
  - 3D 四元数固定处理顺序：**先查有限性（拒绝 `NaN` / `Infinity`）→ 模长 `< 1e-6` 丢弃 → 自动归一化**。
  - **非法格式**（非法 `mode`、维度不匹配、非有限数值或无效四元数）→ 丢弃并通过 **Out 限频告警**；**合法但被槽位压制或忽略** → **不告警、不产生 `slot_busy` 回执**，仅通过 Out 槽位占用状态公开。

```json
// 速率信号（超时按 default 退回零向量）
{ "type": "signal", "action": "locomotion.move", "mode": "rate", "value": [0.0, 1.0], "ttl_ms": 200 }

// 相对增量信号（同帧累加，读取后清零）
{ "type": "signal", "action": "camera.look", "mode": "delta", "value": [12.5, -3.0] }

// 布尔持续信号（按住显示，松开或超时关闭）
{ "type": "signal", "action": "ui.scoreboard", "mode": "absolute", "value": true, "ttl_ms": 200 }
```

---

### 2.3 原语三：`goal.*`（跨帧目标契约）

用于跨越多步模拟、需观测进度或中途干预的持续任务（如自动寻路、蓄力拉弓、持续采集）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | string | 是 | `"goal.start"` / `"goal.update"` / `"goal.release"` / `"goal.cancel"` |
| `id` | string | `start` 必填；其余可选 | 本条请求的唯一 ID，与 `actor` 组成统一幂等键 `(actor, id)` 并精确关联回执 |
| `goal` | string | 是 | 任务实例唯一 ID，与 `actor` 组成任务主键 `(actor, goal)` |
| `action` | string | 仅 `start` | 动作名称 |
| `params` | object | 否 | 各阶段参数（如 `release` 附带投掷速度） |
| `seq` | int | 仅 `start` 可选 | 发起决策时依据的状态帧版本号 |
| `ts_ms` | int | 否 | 可选毫秒级时间戳 |

- **终态幂等兜底**：对不存在或已终态的 `(actor, goal)`，`goal.cancel` 幂等返回当前终态或 `noop`；`goal.update` 与 `goal.release` 返回 `goal_not_active`（防止对已结束任务误更新或蓄力已断误放箭）。

```json
// 启动任务
{ "type": "goal.start", "id": "r_02", "goal": "g_01", "action": "locomotion.move_to", "params": { "x": 12.5, "z": -4.0 } }

// 更新目标（若参数非法被拒，仅拒绝该 id，不影响 g_01 继续运行）
{ "type": "goal.update", "id": "r_03", "goal": "g_01", "params": { "x": 14.0, "z": -2.5 } }
```

---

### 2.4 组合容器：`batch`（可选：同帧打包 / Same-Tick Bundle）

要求在同一逻辑步内**严格按顺序生效**的跨原语组合（非事务，失败不回滚）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"batch"` | 是 | 固定值 |
| `id` | string | 含 `delta` 时必填；其余可选 | 打包 ID，用于整包幂等去重及关联顶层校验失败回执 |
| `actor` | string | 否 | 归属的单一操作者（子项统一继承，禁止混装多个 `actor`） |
| `items` | object[] | 是 | `signal` / `act` / `goal.*` 数组（禁止嵌套 `batch`） |
| `on_error` | string | 否 | `"stop"`（默认）或 `"continue"` |

- **顺序与错误规则**：
  - **顶层预检**：执行任何子项之前，须先完成顶层结构校验（`items` 非空、无嵌套 `batch`、无混装多 `actor`、若包含任意 `delta` 子项则必须携带顶层 `id`）；不合法则整包拒绝，不执行任何子项。
  - 按 `items` 数组顺序逐条生效（仅允许折叠**紧邻**的同 `action` `signal`，不得把排在 `act`/`goal.*` 之后的 `signal` 提前执行）。
  - 包内任意项（**包括 `signal`**）若格式非法或执行失败，均视为遇错：`"stop"` 立即终止后续项执行，`"continue"` 继续执行后续项。
  - 包内 `act` 与 `goal.*` 仍按各自独立幂等键 `(actor, id)` 去重；建议走可靠有序通道。

```json
{
  "type": "batch",
  "id": "r_04",
  "on_error": "stop",
  "items": [
    { "type": "act", "id": "r_05", "action": "weapon.switch", "params": { "weapon": "sniper" } },
    { "type": "signal", "action": "camera.look", "mode": "delta", "value": [15.0, -2.0] },
    { "type": "act", "id": "r_06", "action": "combat.fire" }
  ]
}
```

---

## 3. 世界端四条执行铁律

1. **滑动窗口幂等与同帧顺序执行**
   - 全协议请求级幂等键统一为 **`(actor, id)`**（适用于 `act`、`goal.start` 以及携带 `id` 的 `goal.update` / `release` / `cancel` 与 `batch`——`batch` 带 `id` 时做整包去重，防止重发导致包内 `delta` 重复累加）；`goal` 任务实例主键为 **`(actor, goal)`**。
   - 去重记录采用**滑动窗口**（推荐保留最近 60 秒或 1000 条，超限自动淘汰）；窗口内收到重复 `(actor, id)` 时直接返回原缓存结果，不重复执行。
   - **冲突检测**：窗口内收到相同 `(actor, id)` 但规范化请求内容 `(type, action, goal, canonical_json(params))` 不一致（`canonical_json` 按键排序并规范化数值比较），或对运行中/窗口内已存在的 `(actor, goal)` 以不同 `id` 再次发送 `goal.start`，均拒绝执行并返回 `id_conflict`。
   - `batch` 仅允许单 `actor`，在同一步内严格按 `items` 顺序执行，遇错按 `on_error` 处理且绝不回滚。

2. **`signal` 隔离存储、越界防护与租约检查**
   - 按 `(actor, action)` 隔离存储；写入前先做格式校验（非法则丢弃并触发 Out 限频告警），再执行越界钳位与四元数归一化。
   - `ttl_ms` 默认按实时单调墙钟计时（变速仿真可按握手声明切换 `sim_time` 换算或步进确认），到期按 `on_timeout` 复位。
   - `ttl_ms` 超时复位为默认值后，该 `signal` 退出活跃集、不再刷新 `hold_ms`，但**已在计时的 `hold_ms` 保护窗继续走完**（不提前释放）。

3. **内部槽位映射、同源覆写与跨源仲裁**
   - **内部映射**：世界端按 `(控制对象, action[, 参数作用域])` 自动映射到内部槽位（多单位游戏如 RTS / 战棋可由世界端从 `params` 中提取目标实体如 `unit_id` 作为作用域，且须校验该实体落在该 `actor` 的授权控制范围内，越界拒绝报 `actor_unauthorized`）；不同控制对象或不同槽位天然并行、互不干扰。
   - **同源规则（同一 `actor` 同槽位）**：
     - 携带**不同 `goal` 名**的新 `goal.start` 自动取消自身运行中的旧 `goal` 并启动新任务（同 `goal` 名以新 `id` 再次 `start` 按铁律 1 返回 `id_conflict`）；
     - 同槽位存在自身运行中 `goal` 时，同源 `signal` 仍先做格式校验与告警，但默认**忽略**（不打断自身 `goal`、不写入存储、不刷新 `hold_ms`，`delta` 直接丢弃不积攒；除非该动作在 `action_defs` 显式允许叠加微调）；
     - 同源 `act` 按 `interrupts_goal`（默认 `true`）决定是否打断自身 `goal`。
   - **跨源仲裁（不同 `actor` 争抢同一槽位）**：
     - 槽位默认采用 **独占模式（`exclusive`）**（按下方优先级规则仲裁）；若某 `delta` 类 `signal` 动作在 `action_defs` 中显式声明为 **叠加模式（`additive`，如副驾驶辅助压枪 / 陀螺仪叠加瞄准）**，同一逻辑步内不同 `actor` 的 `delta` 直接相加生效——`additive` **仅做 `delta` 叠加，不改变槽位 owner、不刷新 `hold_ms`、不打断运行中 `goal`**。
     - 仅非默认值（含非零 `delta`）的活跃 `signal` 才能抢占槽位并刷新 `hold_ms` 滞留窗口（默认 `400`ms）；闲置输入持续发送默认值不占位、不续期。
     - **无运行中 `goal` 时**：更高优先级的活跃 `signal` 立即接管槽位并刷新 `hold_ms`；低优先级在 `hold_ms` 窗口过期前一律压制（合法 `signal` 不写入存储、不刷新 `hold_ms`、`delta` 直接丢弃不积攒且不产生 `slot_busy` 回执；`act` / `goal.start` 返回 `slot_busy`）。
     - **已有他人运行中 `goal` 时**：跨源打断（无论来源是 `goal.start`、`signal` 还是 `act`）统一要求优先级严格大于当前占用者，否则拒绝（`act` / `goal.start` 返回 `slot_busy`；`signal` 直接丢弃且不产生回执）；成功打断时触发 `interrupted`（`reason: "slot_override"`），由 Out 通知原 `actor` 重规划，**不自动恢复旧 `goal`**。
     - 满足门控的高优先级 `act` 按 `interrupts_goal`（默认 `true`）决定是否打断他人 `goal`，并在成功执行后同样刷新该槽位的 `hold_ms` 滞留窗口（防止高优先级点按刚结束、下一帧就被低优先级立刻抢回控制权）。
   - **外设阶段预留（第一阶段不强制定死）**：同优先级多源 `signal` 的合并/防抖策略、持续追踪型传感器的活跃死区阈值、`hold_ms` 在变速仿真下的时钟基准，留待后续多外设阶段按需细化。

4. **断连隔离与切态清理**
   - **断连清理**：仅清理断开 `actor` 的活跃 `signal`（按 `on_timeout` 复位）、取消其运行中 `goal` 并立即释放其 `hold_ms` 滞留窗口，绝不影响其他在线操作者；**保留滑动窗口内的幂等记录**（防刚断连重连就重放），窗口仍按时间/容量自然淘汰。
   - **切态清理**：
     - **可恢复暂停态**（游戏暂停、弹出菜单）：挂起并按 `on_timeout` 复位活跃 `signal`，运行中 `goal` 默认保留待恢复（动作可在 `action_defs` 自行声明不保留）；
     - **不可恢复切态**（过场动画、切关、角色死亡）：按 `on_timeout` 复位该控制对象关联的活跃 `signal`、强制取消运行中 `goal` 并释放 `hold_ms`，避免恢复游玩瞬间出现残留冲刺或执行上一幕旧任务。

---

## 4. 附录：`action_defs` 最小配置速查表

下表列出本文档引用的世界端动作配置项（具体下发协议与完整 Schema 由握手 / Out 规范定义）：

| 字段名 | 类型 | 默认值 | 适用场景备注 |
|---|---|---|---|
| `seq_check` | `"ignore"` \| `"strict"` \| `{ "window": int }` | `"ignore"` | 仅建议对低频决策类动作（回合制、LLM 慢思考出招）开启；实时高频动作不应开启，`window` 应 `≥` 典型 RTT 帧数 |
| `on_timeout` | `"default"` \| `"hold"` | `"default"` | `signal` 超期复位策略；非标量声明 `"default"` 或 `"hold"` 均须提供显式安全默认值 |
| `max_ttl_ms` | int | `5000` | `signal` 租约上限（毫秒），超限静默钳位 |
| `hold_ms` | int | `400` | 高优先级抢占后的保护滞留窗（毫秒，建议可配范围 300~500） |
| `interrupts_goal` | bool | `true` | 满足门控的 `act` 是否打断同槽位运行中 `goal` |
| `arbitration` | `"exclusive"` \| `"additive"` | `"exclusive"` | 跨源槽位仲裁模式；`"additive"` 仅用于 `delta` 类 `signal`（如副驾驶压枪 / 陀螺仪叠加） |
| `reference_frame` | `"world"` \| `"local"` | `"world"` | 仅 3D 绝对空间姿态类动作适用，声明坐标系参考系 |
