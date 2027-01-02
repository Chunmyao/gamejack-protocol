[English](README.md) | 简体中文

# GameJack (GJ) v2

> [!IMPORTANT]
> **命名与免责声明**：本项目（开源仓库 `gamejack-protocol`）为**非视觉、语义原生游戏外设协议**，与德国 Engelmann Software 旗下的 GameJack 光驱/镜像软件**无任何关联**。

> [!NOTE]
> **当前分支状态**：`main` 现已主推 **GameJack v2**（线协议草案 `v="2"`、UX / Host / AX 三层拆分架构、Python 参考 SDK、本机自动发现与 `examples/2048_v2/` 完整样板）。已冻结的 **v1.0** 兼容层仍保留在 `spec/`、`examples/2048/` 与独立 `v1` 分支中，供既有 v1 Mod 使用。

**GameJack（GJ）** 是一个面向 **AI Agent、无障碍读屏软件与自动化终端** 的**非视觉、语义原生（Semantic-Native）游戏外设协议**，采用清晰的 **UX / Host / AX** 三层解耦架构：

- **UX 层**：本地人类窗口、菜单导航、物理手柄（如 DualSense）与双马达震动反馈，零 JSON 开销。
- **Host 层（`GameJackInHost`）**：共享 `GJ API` 内核，统一合并本地与网络输入至同一 FIFO 队列，执行每帧 `exposed.actions` 白名单门控、参数校验、按 `actor` 隔离的 `current_seq` 及 `OutPipeline` 顺序屏障/合帧。
- **AX 层（`GameJack Protocol` v2）**：语言无关的 WebSocket JSON 线协议，提供三类输入原语——**`act`**（离散动作）、**`signal`**（持续/增量信号，含租约 `ttl_ms` 自动归零）与 **`goal`**（高层持续目标）。

---

## 仓库结构

```text
gamejack-protocol/
├── v2/                             # GameJack v2 文档、Schema 与一致性样本
│   ├── README.md                   # 分角色阅读指南（UX / Host / AX）
│   ├── architecture.zh-CN.md       # 三层架构总览
│   ├── gj-api.zh-CN.md             # 游戏侧 GJ API 指南（In / Out）
│   ├── backend-api.zh-CN.md        # 后端与驱动插件指南
│   ├── protocol.zh-CN.md           # GameJack Protocol v2 规范性主文档
│   ├── integration.zh-CN.md        # 引擎接入与打包指南
│   ├── schema/protocol.schema.json # v2 机器可读 JSON Schema
│   └── conformance/                # 语言无关的 v2 valid/ & invalid/ 样本集
├── sdk/python/src/gamejack/
│   ├── v2/                         # v2 参考 SDK
│   │   ├── host_in.py              # 统一 In/Out Host 内核与震动旁路
│   │   ├── out_pipeline.py         # 顺序屏障、frame 合帧与 warn 聚合
│   │   ├── params.py               # 受限 JSON Schema 参数校验器
│   │   ├── agent_backend.py        # 默认回环 WS AgentBackend 与 ThreadedAgentBackend
│   │   ├── client.py               # 异步 GameJackV2Client（act/signal/goal）
│   │   └── discovery.py            # 零密钥本机运行态实例自动发现
│   └── *.py                        # （v1.0 兼容层）adapter、server、client、check、mcp、cli
├── conformance/
│   ├── test_v2_schema.py           # 官方 v2 JSON Schema 样本校验
│   ├── test_v2_in.py               # v2 In 内核测试
│   ├── test_v2_out.py              # v2 Out 管线与震动旁路测试
│   ├── test_v2_session.py          # 真实 WS 握手、重连、Origin 与模式测试
│   ├── test_v2_discovery.py        # 自动发现与客户端 goal 线格式测试
│   └── test_{schema,core,in_processor}.py  # （v1.0 兼容层）一致性测试
├── examples/
│   ├── 2048_v2/                    # 完整 v2 样板（gui / headless / watch / assist）
│   │   ├── board_2048.py           # 符合 AX 规范的 2048 引擎与 GameSettings
│   │   ├── dualsense_backend.py    # SDL2 手柄 UX 后端与震动反馈
│   │   ├── play_dualsense.py       # 支持游戏内实时切换模式的单 exe 入口
│   │   ├── demo_bot.py             # 极简 v2 WebSocket 示例 bot
│   │   ├── ai_console.{py,html}    # 独立 v2 AI 控制台（语义视角 + 多模型驱动）
│   │   └── start_*.bat             # Windows 快捷启动脚本
│   ├── 2048/                       # （v1.0 兼容层）2048 网页示例
│   ├── undercover/                 # （v1.0 兼容层）谁是卧底示例
│   ├── guess.py                    # （v1.0 兼容层）单人极简示例
│   └── mini_poker.py               # （v1.0 兼容层）双人暗牌示例
└── spec/                           # （v1.0 兼容层）已冻结 v1.0 规范与 Schema
```

---

## 快速开始（v2）

```bash
# 安装 Python SDK 与开发校验依赖
python -m pip install -e "./sdk/python[dev]"

# 运行 v2 全套一致性测试
python -m unittest conformance/test_v2_schema.py conformance/test_v2_in.py conformance/test_v2_out.py conformance/test_v2_session.py conformance/test_v2_discovery.py -v

# 运行 2048 v2 引擎与独立 AI 控制台自检
python examples/2048_v2/board_2048.py
python examples/2048_v2/ai_console.py --self-test

# 启动无头 2048 v2 服务与示例 bot（两个终端）
python examples/2048_v2/play_dualsense.py --mode headless --port 8765
python examples/2048_v2/demo_bot.py --uri ws://127.0.0.1:8765 --steps 30 --restart-on-over

# （可选）安装 pygame-ce 体验窗口 / DualSense 手柄 / 观战与无障碍模式
python -m pip install pygame-ce
python examples/2048_v2/play_dualsense.py --mode gui
```

### 既有 v1.0 兼容检查

```bash
python conformance/test_schema.py
python conformance/test_core.py
python conformance/test_in_processor.py
```

---

## 规范要点（v2）

- **主规范**：见 [v2/protocol.zh-CN.md](v2/protocol.zh-CN.md) 与 [v2/schema/protocol.schema.json](v2/schema/protocol.schema.json)。
- **三类输入原语**：`act`（离散动作 + `ack`）、`signal`（持续/增量输入 + 租约 `ttl_ms` 自动归零）、`goal`（`goal.start` / `goal.cancel` + `goal_event`）。
- **暴露门控与恢复**：每帧明确 `exposed.name` 与严格合法的 `exposed.actions`；`strict_seq` 拒收时附带 `current_seq` 恢复提示。
- **安全不变量**：默认仅回环监听、Fail-Closed `Origin` 白名单、128 位 `tok_<32 hex>` 常量时间校验重连令牌，以及零密钥本机实例发现文件。
