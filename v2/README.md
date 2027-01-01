# GameJack v2（新构思）

新构思正线：三原语 `act` / `signal` / `goal.*`，字段重新设计。统一协议文档：[protocol.zh-CN.md](protocol.zh-CN.md)（Session / In / Out 合并为一份）；本 README 只保留定位、状态与实现注记。

## 定位（LIU 2027-01-01 决定）

- `main`：最初构想，最乱，已舍弃。
- `v1` 分支 / RFC-1.0：过渡学习产物。Pukey 网关六工具（join/state/wait/act/query/leave）是存量实机，不是方向；其规范与测试在新线落地、实机迁移后整体归档。
- `v2/`（本目录）：新构思的家，协议正文统一为 [protocol.zh-CN.md](protocol.zh-CN.md)。线版本定为只带主版本 `v: "2"`（同主版本 additive，功能差异走 capabilities 广告）；目录名不等于已发布 v2，正式发布待协议闭环与实机验证。

## 文档状态

| 文档 | 状态 |
|---|---|
| [protocol.zh-CN.md](protocol.zh-CN.md) | 统一草案（2027-01-01 由 Session / In / Out 三份合并，待 LIU 审）。Session：token ≥128 bit 且不轮换、limits、capabilities 服务端广告、主版本 `"2"`、joined 接缝字段（含已终态 goal 列表）、`leave` 释放槽位、回环鉴权只延迟不拒连。In：以 `c848e6d` 为底（Core 7 项修复已推送并核实），评审修订含 `current_seq` 只在决策局面变化时推进、`goal.cancel` 免暴露门控、`id`/`goal_id` 不得重复、未知 `type` 分工、版本号统一 `"2"`（差异列于协议附录 A）。Out：帧（信封+exposed name/deadline，暴露变化强制推进 seq 并推帧）+ ack（cancel 带 goal_status，goal.start 重发返回最新状态）/goal_event/warn，slot 随 Co-Pilot ext |

## 边界（三层分工）

- **In**（协议第 2 章）：消息语义——三原语、仲裁、幂等、门控。
- **Out**（协议第 3 章）：帧信封与回执/事件封装——frame（exposed name/deadline）、ack、goal 终态事件、限频告警；槽位占用随 Co-Pilot ext。
- **Session**（协议第 1 章）：握手与 actor 注册/凭据、能力协商。

## 内核待改（文档已先行，代码另行）

参考内核（`in_processor.py` 等）与现行统一文档不一致处，改代码时逐条清：

1. `current_seq` 改为只在决策局面变化时由游戏显式推进（tick 不再自动 `+= 1`），推进与推帧联动；暴露清单变化即推进并立即推帧。
2. `goal.cancel` 不受暴露门控（唯一例外）。
3. `joined.actors[]` 附带去重窗口内已终态 `finished_goals` 列表。
4. `leave` 消息：释放 actor 槽位、token 失效、signal 归零并通知游戏。
5. `goal.cancel` 的 ack 带 `goal_status`/`reason`；`goal.start` 重发返回最新状态（c848e6d 内核已是此行为，Out 封装时对齐）。

## Co-Pilot（未来方向，暂缓实现）

多人抢控同一角色的仲裁扩展，现 [`spec/in-copilot-ext.zh-CN.md`](../spec/in-copilot-ext.zh-CN.md)。已标未来方向：不进当前 Core、无实现无测试。重开时先清已知问题：

1. 同级锁死：同优先级先占者持续续约，后者 act 永远 `slot_busy`，无破平路径。
2. `state` 收到即 active：值等于默认值也续 hold，空闲发 0 锁死低优先级。
3. 存量复活：被压制信号写存量 + 无主补选，owner 松手后旧值无新包自动生效。
4. `delta` 仲裁与断连 owner 释放未定义。
5. `interrupted` 是 Core 三终态外的第四终态，Core ack 会出现未声明的值。
