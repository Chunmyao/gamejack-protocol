[English](README.md) | 简体中文

# GameJack (GJ) v1.0 Draft

> [!IMPORTANT]
> **命名与免责声明**：本项目（开源仓库 `gamejack-protocol`）为**非视觉、语义原生游戏外设协议**，与德国 Engelmann Software 旗下的 GameJack 光驱/镜像软件**无任何关联**。

> [!NOTE]
> **当前分支状态**：`v1` 为重构中的 **v1.0 (`1.0.0-alpha.1`) 草案**（未定稿，独立于 `main` 分支的 `v0.4`）。

**GameJack（GJ）** 是一个面向游戏与步进交互环境的**非视觉、语义原生（Semantic-Native）通用外设协议**：以 **WebSocket 控制面**（6 条核心消息：推帧 + 指令回执）为主，辅以可选**同端口 HTTP 数据面**（`/health`、`/assets/<id>`、`/query/<topic>`、`/replay`、可选 `POST /debug/state`）。

---

## 仓库结构

```text
gamejack-protocol/
├── spec/
│   ├── RFC-1.0.md                  # 一页纸核心规范（英文）
│   ├── RFC-1.0.zh-CN.md            # 一页纸核心规范（简体中文）
│   ├── gamejack-1.0.schema.json    # 唯一真相源（Draft 2020-12）
│   ├── adapter-guide.md            # 各品类 state / actions 建模指南（英文）
│   └── adapter-guide.zh-CN.md      # 各品类 state / actions 建模指南（简体中文）
├── conformance/
│   ├── fixtures/                   # 语言无关的 valid/ & invalid/ JSON 样本
│   ├── test_schema.py              # Schema 样本与 SDK 副本一致性校验
│   └── test_core.py                # 端到端参考实现、MCP 与 CLI 测试
├── sdk/
│   └── python/                     # 可安装 `gamejack` Python SDK（src/ 布局）
│       ├── pyproject.toml          # websockets>=14.0；内置 Schema
│       └── src/gamejack/
│           ├── protocol.py         # 常量、参数校验、帧归一化
│           ├── adapter.py          # GameAdapter 基类
│           ├── server.py           # 同端口 WS + HTTP 参考服务端
│           ├── client.py           # 异步 WS + HTTP 客户端（支持 async with）
│           ├── check.py            # 黑盒一致性检查器（含 Schema 校验）
│           ├── mcp.py              # 薄 v1.0 stdio MCP Bridge（5 工具）
│           └── cli.py              # `gj check` / `gj mcp`
└── examples/
    ├── guess.py                    # 单人极简示例
    ├── mini_poker.py               # 双人暗牌 + HTTP 数据面示例
    ├── 2048/                       # 独立的 2048 示例（默认端口 8765/8766）
    │   ├── game_2048.py            # 零依赖 2048 v1.0 适配器（HTTP 统计/回放/调试）
    │   ├── ai_driver_2048.py       # 2048 内置 LLM 驱动（支持 API Key 直玩）
    │   ├── game_2048.html          # 单文件暗色 2048 网页 UI 与协议调试台
    │   └── start_2048.bat          # Windows 一键启动脚本
    └── undercover/                 # 独立的谁是卧底示例（默认端口 8775/8776）
        ├── undercover.py           # 4-8 人适配器（白板、平票 PK、思考透传）
        ├── ai_driver_undercover.py # 内置多智能体 LLM 驱动（支持 API Key 直玩）
        ├── undercover_words.json   # 精选中文谁是卧底词库
        ├── undercover.html         # 单文件暗色网页 UI 与观战台
        └── start_undercover.bat    # Windows 一键启动脚本
```

---

## 快速开始

```bash
# 安装 Python SDK 与开发校验依赖
python -m pip install -e "./sdk/python[dev]"

# 运行 Schema 样本 + 一致性测试
python conformance/test_schema.py
python conformance/test_core.py

# 启动示例游戏
python examples/guess.py

# 黑盒验收任意实现的服务端（语言无关）
gj check ws://127.0.0.1:8765 --players 1

# 启动 stdio MCP Bridge 接入任意 MCP Agent
gj mcp --uri ws://127.0.0.1:8765
```

---

## 规范要点

- **核心规范**：见 [spec/RFC-1.0.zh-CN.md](spec/RFC-1.0.zh-CN.md) 与 [spec/gamejack-1.0.schema.json](spec/gamejack-1.0.schema.json)。
- **6 条 WS 核心消息**：`join`、`joined`、`frame`、`action`、`ack`、`error`（另有可选 `sync`、`reset`）。
- **5 个局内错误码**：`stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`。
- **安全不变量**：默认仅回环监听、`Host`/`Origin` 校验、`Authorization: Bearer` 鉴权（禁 `?token=`）、默认无 CORS、座位暗牌隔离、`POST /debug/state` 默认关闭且使用独立 `debug_token`。
