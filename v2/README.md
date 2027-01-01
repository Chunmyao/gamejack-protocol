# GameJack v2

GameJack 协议线版本为 `"2"`。本目录包含一份主规范、一份非规范性集成指南、机器可读定义与一致性样本。

| 内容 | 性质 | 位置 |
|---|---|---|
| 主规范 | 规范性 | [protocol.zh-CN.md](protocol.zh-CN.md) |
| 集成指南 | 非规范性 | [integration.zh-CN.md](integration.zh-CN.md) |
| JSON Schema | 机器可读定义 | [schema/protocol.schema.json](schema/protocol.schema.json) |
| 一致性样本 | 实现测试 | [conformance/README.md](conformance/README.md) |

主规范是唯一规范性文本。集成指南只说明建议的 Host、Client、适配器与引擎接入方式，不增加协议要求。Schema 与一致性样本用于机器校验和实现测试；与主规范冲突时，以主规范为准。

当前状态：Core 已冻结，2027-01-01 冻结后澄清设备模型与按住语义。实现状态与待定事项见主规范第 12.4 节与附录 B。
