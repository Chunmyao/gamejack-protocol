# GameJack Out 方向（占位草案，未写）

> 状态：未写，待 Out 阶段。本文只记录已决定的范围与边界，不定义协议细节。

## 最小版必选（与 In 一起构成核心）

In 的三处语义靠 Out 兑现才成立，故最小版必选、非可选扩展：

1. **ack**：`act` / `goal.*` 受理回执，带 `(actor, id)` 与结果码；业务失败（蓝量不够、CD 中）由游戏把原因写回 ack。
2. **goal 终态事件**：`{goal_id, status, reason}`，终态必发。进度条不能替代：停滞/归零都分不清 interrupted / timeout / cancelled / 自行取消，四种后续完全不同。进度 `progress`（0–1）为可选字段，游戏想发才发。
3. **槽位占用公开**：channel 的 owner 变更时发一条 `{channel, owner_actor, priority}`，不逐 tick 广播。signal 被压制静默，操作者靠此知道自己是否在控制。
4. **限频告警**：非法 signal 丢弃的汇总告警，限频发送，带 action 名与错误类型。

## ext（可选）

观战 thought/intent、回放、状态帧全量同步、进度细粒度。

## 边界

- Out 管：ack 与事件封装。
- Session 管：握手、actor 注册/凭据、能力协商。
- In 管：消息语义（三原语、仲裁、幂等、门控）。
