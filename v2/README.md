# GameJack v2（新构思）

新构思正线：三原语 `act` / `signal` / `goal.*`，字段重新设计。

## 定位（LIU 2027-01-01 决定）

- `main`：最初构想，最乱，已舍弃。
- `v1` 分支 / RFC-1.0：过渡学习产物。Pukey 网关六工具（join/state/wait/act/query/leave）是存量实机，不是方向；其规范与测试在新线落地、实机迁移后整体归档。
- `v2/`（本目录）：新构思三件套的家。正式版本号待三件套闭环后定，目录名不等于已发布 v2。

## 三件套状态

| 文档 | 状态 |
|---|---|
| [in-protocol.zh-CN.md](in-protocol.zh-CN.md) | 已对齐 `c848e6d`（Core 7 项修复已推送并核实，见评审存档）；本目录为该版现文 |
| [out-protocol.zh-CN.md](out-protocol.zh-CN.md) | 草案已出（2027-01-01）：帧（信封+exposed name/deadline）+ ack/goal_event/warn，slot 随 Co-Pilot ext；待 LIU 审 |
| [session-protocol.zh-CN.md](session-protocol.zh-CN.md) | 修订草案（2027-01-01）：token ≥128 bit、limits、capabilities 服务端广告、主版本模型、joined 接缝三字段；token 轮换待 LIU 确认 |

## 边界（防三份文档互相推诿）

- **In**：消息语义——三原语、仲裁、幂等、门控。
- **Out**：帧信封与回执/事件封装——frame（exposed name/deadline）、ack、goal 终态事件、限频告警；槽位占用随 Co-Pilot ext。
- **Session**：握手与 actor 注册/凭据、能力协商。

## Co-Pilot（未来方向，暂缓实现）

多人抢控同一角色的仲裁扩展，现 `spec/in-copilot-ext.zh-CN.md`。已标未来方向：不进当前 Core、无实现无测试。重开时先清已知问题：

1. 同级锁死：同优先级先占者持续续约，后者 act 永远 `slot_busy`，无破平路径。
2. `state` 收到即 active：值等于默认值也续 hold，空闲发 0 锁死低优先级。
3. 存量复活：被压制信号写存量 + 无主补选，owner 松手后旧值无新包自动生效。
4. `delta` 仲裁与断连 owner 释放未定义。
5. `interrupted` 是 Core 三终态外的第四终态，Core ack 会出现未声明的值。
