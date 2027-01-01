# GameJack 核心协议规范：In 方向（Actor → World）

> 状态：修订草案（第一阶段优先服务 AI 与人机同玩，保留多外设扩展接口）

## 1. 边界与基础约定

- **适用范围**：定义所有外部操作者（AI 智能体、人类外设、无障碍设备、人机混合体）向模拟世界（游戏引擎 / 仿真器）发送的控制面输入。
- **操作者与传输无关**：内核不区分输入源类型，不绑定底层传输（默认 WebSocket + JSON；高频场景可在传输层协商切换为二进制帧、UDP / WebRTC DataChannel 或本机共享内存 SHM，语义一致）。
  - **防乱序边界**：单连接内防乱序与跨重连隔离旧包由**传输层绑定**负责（WS / SHM 天然有序；无序 UDP 通道须在传输层通过会话 ID 与包序号丢弃旧包），不依赖应用层时间戳判乱序。
- **外围适配边界**：按键防抖、双击、长按防误触、摇杆死区、手势识别、传感器融合（IMU / SLAM）、音频特征提取均由外设适配层或游戏原生输入层处理，不进入 GJ 内核。
  - **本地人机同玩捷径**：本地玩现有游戏时，人类键鼠/手柄无需改走网络 JSON；游戏 Mod 可直接将原生人类输入映射为内置高优先级 `actor_id`（如 `priority = 100`）参与同一套槽位仲裁。
- **身份、控制对象与优先级**：每个逻辑操作者由 `actor_id` 唯一标识，在连接 / 注册时由世界端绑定**控制对象**（如 `player_1` / `vehicle_1`）与整数 `priority`（如 人类 = 100，AI = 50）。
  - 多人绑定**同一控制对象** → 副驾驶 / 人机共驾（不同槽位并行，同槽位按优先级仲裁）；
  - 多人绑定**不同控制对象** → 同屏双人 / AI 队友（槽位完全隔离，互不干扰）。
- **时间戳（`ts_us`）**：可选的微秒级单调采样/发送时间戳（JSON 传输下不超过 53 位安全整数 `2^53 - 1`），用于延迟统计、运动插值或日志；不承担防乱序职责。
- **3D 空间姿态约定（可选扩展）**：仅在涉及 3D 绝对空间姿态时适用（2D 与常规游戏可忽略）——位置单位为米（m），采用**右手坐标系、Y 轴向上、-Z 为前向**（对齐 OpenXR / glTF），旋转为单位四元数 `[qx, qy, qz, qw]`；参考系（`world` / `local`）在 `action_defs` 声明。
- **前向兼容**：世界端收到未识别的可选字段时**默认忽略**，确保协议小版本演进不破坏旧版实现。
- **与 Out 规范的边界**：本文档仅定义输入形态、执行规则与结果/拒绝原因码；具体回执报文格式、限频告警策略及当前槽位占用状态的公开，由 **Out 规范** 统一定义。

---

## 2. 公共头、三原语与打包容器

### 2.0 公共可选头字段（所有 In 消息共享）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `actor_id` | string | 否 | 默认绑定当前连接；仅单连接复用多操作者时显式携带 |

> 注：控制槽位（`slot`）**不暴露给客户端**，统一由世界端按 `(控制对象, action)` 在内部映射，防止越权或误填。

- **`base_seq` 校验规则（适用于 `event` 与 `goal.start`）**：
  - **不带不查**：未携带 `base_seq` 时直接放行（兼容不感知帧号的实时外设）。
  - **带了才查**：若该动作在 `action_defs` 中声明了 `seq_check`（`"strict"` 等价于 `N = 0`，或 `"window"` 允许落后不超过 `N` 帧），必须满足 `current_seq - N <= base_seq <= current_seq`；落后超限或超前于当前帧（如切关重置后的旧帧号）均拒绝执行，原因码为 `SEQ_STALE`。

---

### 2.1 原语一：`event`（离散跃迁）

用于不可拆分、在单次逻辑步内完成结算的瞬时操作（如跳跃、开火、切目标、使用物品）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"event"` | 是 | 固定值 |
| `id` | string | 是 | 客户端生成的唯一 ID，与 `actor_id` 组成复合幂等键 |
| `action` | string | 是 | 动作名称（推荐 `domain.name`） |
| `params` | object | 否 | 动作参数，无参动作可省略 |
| `base_seq` | int | 否 | 发起决策时依据的状态帧版本号 |
| `ts_us` | int | 否 | 可选微秒级时间戳 |

```json
{
  "type": "event",
  "id": "e_001",
  "action": "combat.attack",
  "params": { "target_id": "enemy_2" },
  "base_seq": 1042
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
| `ts_us` | int | 否 | 可选微秒级时间戳 |

- **`delta` 通道约束**：`delta`（相对增量，同帧累加、读取后清零）**必须走可靠有序通道**；若未来外设必须走不可靠无序通道，适配层应改为发送单调递增累计值，而非裸 `delta`。
- **时钟基准**：`ttl_ms` 默认按实时单调墙钟计时，防止断连卡键；非 1:1 变速仿真或加速训练可在握手策略中声明切换为 `sim_time` 换算或步进确认。
- **超时策略（`on_timeout`）**：`absolute` 与 `rate` 超期后按 `action_defs` 声明处理；未声明时按类型兜底：`number → 0`、`bool → false`、`hold → 保持末值并标 untracked`；向量 / 姿态等非标量若走 `default`，须在注册时提供显式安全默认值。
- **越界与非法值处理**：
  - `ttl_ms <= 0` 视为立即触发超时策略；超过 `max_ttl_ms` 时静默钳位至上限。
  - 3D 四元数模长近似为 0（`< 1e-6`）视为非法；非零但非单位长度（如浮点漂移）**自动归一化**。
  - 非法 `mode`、维度不匹配、非有限数值（`NaN` / `Infinity`）或无效四元数直接丢弃，不逐包回执（格式错误通过 Out 方向限频告警；被高优先级槽位压制不算错误，通过 Out 状态公开当前占用方）。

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
| `id` | string | 是 | 任务实例唯一 ID，与 `actor_id` 组成复合实例主键 |
| `req_id` | string | 否 | 仅 `update` / `release` / `cancel` 可选；用于单次控制指令幂等并精确关联回执 |
| `action` | string | 仅 `start` | 动作名称 |
| `params` | object | 否 | 各阶段参数（如 `release` 附带投掷速度） |
| `base_seq` | int | 否 | 仅 `start` 可选 |

- **终态幂等兜底**：对不存在或已终态的 `(actor_id, id)`，`goal.cancel` 幂等返回当前终态或 `NOOP`；`goal.release` 返回 `GOAL_NOT_ACTIVE`（防止蓄力已断误放箭）。

```json
// 启动任务
{ "type": "goal.start", "id": "g_01", "action": "locomotion.move_to", "params": { "x": 12.5, "z": -4.0 } }

// 带 req_id 更新目标（若参数非法被拒，仅拒绝该 req_id，不影响 g_01 继续运行）
{ "type": "goal.update", "id": "g_01", "req_id": "r_02", "params": { "x": 14.0, "z": -2.5 } }
```

---

### 2.4 组合容器：`batch`（可选：同帧打包 / Same-Tick Bundle）

要求在同一逻辑步内**严格按顺序生效**的跨原语组合（非事务，失败不回滚）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `"batch"` | 是 | 固定值 |
| `id` | string | 否 | 可选打包追踪 ID，用于关联顶层校验失败回执 |
| `actor_id` | string | 否 | 归属的单一操作者（子项统一继承，禁止混装多个 `actor_id`） |
| `items` | object[] | 是 | `signal` / `event` / `goal.*` 数组（禁止嵌套 `batch`） |
| `on_error` | string | 否 | `"stop"`（默认）或 `"continue"` |

- **顺序与错误规则**：
  - 按 `items` 数组顺序逐条生效（仅允许折叠**紧邻**的同 `action` `signal`，不得把排在 `event`/`goal.*` 之后的 `signal` 提前执行）。
  - 包内任意项（**包括 `signal`**）若格式非法或执行失败，均视为遇错：`"stop"` 立即终止后续项执行，`"continue"` 继续执行后续项。
  - 包内 `event` 与 `goal.*` 仍按各自独立主键做幂等去重；建议走可靠有序通道。

```json
{
  "type": "batch",
  "id": "b_01",
  "on_error": "stop",
  "items": [
    { "type": "event", "id": "e_008", "action": "weapon.switch", "params": { "weapon": "sniper" } },
    { "type": "signal", "action": "camera.look", "mode": "delta", "value": [15.0, -2.0] },
    { "type": "event", "id": "e_009", "action": "combat.fire" }
  ]
}
```

---

## 3. 世界端四条执行铁律

1. **滑动窗口幂等与同帧顺序执行**
   - `event` 去重键为 `(actor_id, id)`；`goal` 实例主键为 `(actor_id, id)`（仅 `goal.start` 按此主键做启动去重）；`goal.update` / `release` / `cancel` 若携带 `req_id` 则按 `(actor_id, req_id)` 做单次指令幂等。
   - 去重记录采用**滑动窗口**（推荐保留最近 60 秒或 1000 条，超限自动淘汰）；窗口内收到重复键时直接返回原缓存结果，不重复执行。
   - 若窗口内收到相同 `id` / `req_id` 但 `action` 或 `params` 与原请求不一致（如客户端误复用 ID），实现可拒绝执行并返回 `ID_CONFLICT`。
   - `batch` 仅允许单 `actor_id`，在同一步内严格按 `items` 顺序执行，遇错按 `on_error` 处理且绝不回滚。

2. **`signal` 隔离存储、越界防护与租约检查**
   - 按 `(actor_id, action)` 隔离存储；写入前执行越界钳位、非零四元数归一化或非法丢弃。
   - `ttl_ms` 默认按实时单调墙钟计时（变速仿真可按握手声明切换 `sim_time` 换算或步进确认），到期按 `on_timeout` 复位。

3. **内部槽位映射、同源覆写与跨源仲裁**
   - **内部映射**：世界端按 `(控制对象, action)` 自动映射到内部槽位；不同控制对象或不同槽位天然并行、互不干扰。
   - **同源规则（同一 `actor_id` 同槽位）**：
     - 新的 `goal.start` 自动取消自身运行中的旧 `goal` 并启动新任务；
     - 同槽位存在自身运行中 `goal` 时，同源 `signal` 不打断自身 `goal` 且**默认忽略**（除非该动作在 `action_defs` 显式允许叠加微调）；
     - 同源 `event` 按 `interrupts_goal`（默认 `true`）决定是否打断自身 `goal`。
   - **跨源仲裁（不同 `actor_id` 争抢同一槽位）**：
     - 仅非默认值（含非零 `delta`）的活跃 `signal` 才能抢占槽位并刷新 `hold_ms` 滞留窗口（默认 300~500ms）；闲置输入持续发送默认值不占位、不续期。
     - **无运行中 `goal` 时**：更高优先级的活跃 `signal` 立即接管槽位并刷新 `hold_ms`；低优先级在 `hold_ms` 窗口过期前一律忽略（`event` / `goal.start` 返回 `SLOT_BUSY`）。
     - **已有他人运行中 `goal` 时**：跨源打断（无论来源是 `goal.start`、`signal` 还是 `event`）统一要求优先级严格大于当前占用者，否则拒绝（`SLOT_BUSY`，`signal` 直接忽略）；成功打断时触发 `interrupted`（`reason: "SLOT_OVERRIDE"`）。
     - 满足门控的高优先级 `event` 按 `interrupts_goal`（默认 `true`）决定是否打断他人 `goal`，并在成功执行后同样刷新该槽位的 `hold_ms` 滞留窗口（防止高优先级点按刚结束、下一帧就被低优先级立刻抢回控制权）。
   - **外设阶段预留（第一阶段不强制定死）**：同优先级多源 `signal` 的合并/防抖策略、持续追踪型传感器的活跃死区阈值、`hold_ms` 在变速仿真下的时钟基准，留待后续多外设阶段按需细化。

4. **断连隔离与切态清理**
   - **断连清理**：仅清理断开 `actor_id` 的活跃 `signal`（按 `on_timeout` 复位）、取消其运行中 `goal` 并立即释放其 `hold_ms` 滞留窗口，绝不影响其他在线操作者。
   - **切态清理**：当控制对象进入不可控状态（如游戏暂停、弹出菜单、过场动画、切关或角色死亡）时，世界端应自动按 `on_timeout` 复位该控制对象关联的活跃 `signal`、取消不再适用的运行中 `goal` 并释放其 `hold_ms`，避免恢复游玩瞬间出现残留冲刺或执行上一幕旧任务。
