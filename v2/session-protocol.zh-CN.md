# GameJack Session（占位）

> 状态：草案在 pc-jp 本地提交 `c848e6d` 的 `spec/session-protocol.zh-CN.md`（未推送）。推上来后移入此处，本占位随之替换。

## 边界

- Session 管：握手、actor 注册/凭据、能力协商、顶号授权。
- Out 管：ack 与事件封装（ack、goal 终态事件、槽位占用、限频告警）。
- In 管：消息语义（三原语、仲裁、幂等、门控）。

ack 语义归 Out，session 草案不顺手定义 ack，避免越界。
