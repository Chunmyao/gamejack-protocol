# GameJack In 协议未来方向：人机共驾仲裁（Co-Pilot Future Direction）

> 状态：未来方向 / 暂缓实现（当前版本不纳入 Core 也不提供参考实现与测试；配合 [`in-protocol.zh-CN.md`](in-protocol.zh-CN.md) v1.5 Core 演进）

## 1. 适用场景

当**多个 `Actor` 同时绑定同一个 `Target`**（例如人类手柄 + AI 副驾驶共控同一个角色或载具）时启用本扩展。

- 单人 AI 游玩、同屏多人（人类控 P1、AI 控 P2 队友）等 **1 `Actor` ↔ 1 `Target`** 场景无需实现本扩展。
- 本扩展完全复用 Core 的三原语消息格式（`act`、`signal`、`goal.start` / `goal.cancel`），仅在世界端注册、动作配置与每 tick 仲裁中增加优先级与槽位控制权。

---

## 2. 新增概念与配置

### 2.1 注册与槽位

- **`priority`（整数优先级）**：连接/注册时为每个 `Actor` 绑定整数 `priority`（如 人类 = 100，AI = 50）。
- **`Slot = (Target, channel)`**：内部仲裁单元，同一时刻至多由 1 个 `Actor` 作为 `owner` 持有。不同 `Target` 或不同 `channel` 天然并行。
- **本地人机同玩捷径**：本地玩现有游戏时，人类键鼠/手柄无需改走网络 JSON；Mod 可直接将原生人类输入映射为内置高优先级 `Actor`（如 `priority = 100`）参与同一套仲裁。

### 2.2 `action_defs` 扩展字段

| 字段名 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `channel` | string | `action` | 逻辑控制通道名（如 `"move"`、`"aim"`、`"ui"`），用于将互相竞争的动作归入同一 `Slot` |
| `hold_ms` | int | `300` | **Hold Window**（现实墙钟毫秒）：抢占或活跃后保护 `Slot` 不被低优先级立即抢回的缓冲窗；配 `0` 表示不占 `owner` |
| `interrupts_goal` | bool | `true` | 通过优先级门控的 `act` 是否打断同 `Slot` 运行中 `goal` |
| `on_own_signal` | `"ignore"` \| `"cancel"` | `"ignore"` | 同源 `signal` 遇到自身运行中 `goal` 时直接忽略（不入库）或取消自身 `goal` 并接管 |

---

## 3. 每 Tick 仲裁规则

> **活跃（`active`）定义**：`state` 信号未过期且未显式撤销（`ttl_ms <= 0`）即视为活跃（松手或停控时应发 `ttl_ms <= 0` 撤销或停止续约，不可空闲每帧续发）；`delta` 信号值非默认即视为活跃。

1. **过期与释放**：按现实墙钟复位过期 `state` 信号；若某 `Slot` 的 `owner` 的 **Hold Window** 已过、当前无活跃信号且无运行中 `goal`，释放该 `Slot` 为无主。
2. **无主补选**：对当前无主的 `Slot`，从仍有效且活跃的存量 `state` 信号中补选 `owner`（`priority` 最高者胜出；同优先级按 `actor` 字典序破平）。
3. **稳定排序**：本 tick 待处理 In 队列按 **`(priority 降序, actor 字典序)` 稳定排序**（同 `actor` 保持到达顺序），消除同 tick 并发到达顺序分歧。
4. **逐条仲裁**：
   - **`signal`**：
     - 自身在同 `Slot` 有运行中 `goal` → 先于存量写入按 `on_own_signal` 处理（`"ignore"` 丢弃不入库；`"cancel"` 取消自身 `goal`、写入存量并接管）。
     - `state` 信号即使被他人压制也写入该 `actor` 自身存量（防止高优先级松手后旧值复活）；活跃写入时隐式清空本 `actor` 同 `Slot` 的其他存量信号。
     - 合法但被压制的 `signal` 不产生回执也不告警，仅通过 Out 槽位占用态公开。
     - 若自身已是 `owner` 且活跃 → 刷新 `hold_until = max(原值, now + hold_ms)`；若无主或自身 `priority` 严格高于当前 `owner` → 若原 `owner` 有运行中 `goal` 先触发 **`interrupted(slot_override)`**（不自动恢复），再接管为 `owner` 并**重新计时 `hold_until = now + hold_ms`**（不继承前任更长的保护窗）。
   - **`act`**：
     - 同 `Slot` 上他人有 `goal` 或他人为 `owner` 且自身 `priority <= 对方` → 拒绝（`slot_busy`）。
     - 通过门控后：若存在运行中 `goal` 且 `interrupts_goal = true`，则打断（同源 `cancelled`，跨源 `interrupted(slot_override)`）；若 `interrupts_goal = false` 且与他人 `goal` 并存，旁路执行不改 `owner`、不续 `hold_ms`。
     - 若 `hold_ms = 0`，执行成功但不写 `owner`（若其打断他人 `goal` 则释放为无主）；否则同 `owner` 取 `max(原值, now + hold_ms)`，跨源换 `owner` 重置为 `now + hold_ms`。
   - **`goal.start`**：
     - 同 `Slot` 上他人有 `goal` 或他人为 `owner` 且自身 `priority <= 对方` → 拒绝（`slot_busy`）。
     - 通过门控后：同源旧 `goal` 取消（保留 `owner` 与已有保护窗）；跨源旧 `goal` 触发 `interrupted(slot_override)`；成为 `owner` 并清空自身同 `Slot` 存量信号。
5. **续期与终态释放**：
   - 运行中 `goal` 与活跃 `signal` 在其动作处于当前暴露控件列表时，每 tick 按 `hold_ms` 续期 **Hold Window**。
   - 异常终止（`goal.cancel`、`disconnected`、`interrupted`）→ 立即释放 `owner` 并清零 **Hold Window**。
   - 自然结束（世界端结单为 `succeeded` / 业务 `failed`）→ 保留 **Hold Window**（`hold_ms = 0` 时立即释放），防止低优先级瞬间抢跑。
   - 当某动作从当前暴露控件列表中下线时，清零其对应的 **Hold Window**；若 `Slot` 上仍有游戏保留中的运行中 `goal`（如暂停期间），保留 `owner` 防止恢复前控制权分裂。

---

## 4. 扩展原因码

- **拒绝码**：`slot_busy`（目标 `Slot` 正被同级或更高优先级 `Actor` 占用）。
- **`Goal` 扩展终态与原因码**：终态 **`interrupted`**，原因码 **`slot_override`**（`Goal` 被更高优先级 `Actor` 跨源抢占打断）。
