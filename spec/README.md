# GameJack 规范文档

GameJack 协议线版本为 `"1"`。本目录按读者角色与 **UX / Host / AX 三层边界** 拆分文档，包含架构总览、游戏侧接口、后端插件接口、网络线主规范、集成指南、机器可读 Schema 与一致性样本。

| 内容 | 面向读者 | 性质 | 位置 |
|---|---|---|---|
| 架构总览 | 全体 / 架构设计 | 非规范性 | [architecture.zh-CN.md](architecture.zh-CN.md) |
| GJ API（合并 In / Out） | 游戏开发者 | 非规范性 | [gj-api.zh-CN.md](gj-api.zh-CN.md) |
| Backend API | 后端 / 驱动开发者 | 非规范性 | [backend-api.zh-CN.md](backend-api.zh-CN.md) |
| GameJack Protocol（网络线主规范） | AI Agent / 无障碍读屏 / 自动化终端 | **规范性** | [protocol.zh-CN.md](protocol.zh-CN.md) |
| 集成指南 | 引擎接入与打包者 | 非规范性 | [integration.zh-CN.md](integration.zh-CN.md) |
| JSON Schema | 机器校验 | 机器可读定义 | [schema/protocol.schema.json](schema/protocol.schema.json) |
| 一致性样本 | 实现测试 | 测试集 | [conformance/README.md](conformance/README.md) |

主规范是唯一规范性文本。架构总览、GJ API、Backend API 与集成指南用于指导 `GameJack Host`、外设后端及引擎接入，不增加额外的线协议要求。Schema 与一致性样本与主规范冲突时，以主规范为准。

当前状态：Core 基线已冻结（线版本 `"1"`），2027-01-02 增补 `auth`、`thought`、`spectator_omniscient`、`dynamic_actions`、`handoff` 五项可选扩展并关闭 TBD-5 与 TBD-12。实现状态与待定事项见主规范第 12.4 节与附录 B。
