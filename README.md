# GameJack (GJ) v0.4

> [!IMPORTANT]
> **命名与免责声明**：本项目（开源仓库 `gamejack-protocol`）为**非视觉、语义原生游戏外设协议**，与德国 Engelmann Software 旗下的 GameJack 光驱/镜像软件**无任何关联**。

> **当前版本概览（v0.4，向后兼容 v0.2 / v0.3）**
> - **协议规范与 Schema**：[SPEC.md](SPEC.md) + [schemas/gamejack-0.4.schema.json](schemas/gamejack-0.4.schema.json)（保留 [v0.3](schemas/gamejack-0.3.schema.json) / [v0.2](schemas/gamejack-0.2.schema.json) 兼容 Schema）
> - **v0.4 核心特性**：结算回执（`settled_frame_id` + `feedback`）、错误恢复能力声明（`capabilities.error_recovery`）、增量网格（`grid_diff` / `get_state.full_grid`）与受控多模态引用（`get_asset` / `asset_data`）
> - **SDK 与 CLI**：可安装 `gamejack` Python 包（[pyproject.toml](pyproject.toml)），提供 `GameAdapter` 基类与统一命令 `gj check | play | mcp | serve`
> - **参考游戏与验证套**：`wumpus`（5×5 盲玩地牢）、`splendor`（桥接开源 [`Srivar-Burla/splendor`](https://github.com/Srivar-Burla/splendor)）及 `conformance/` 静态 Schema 与动态黑盒测试；另保留 v0.1 演示（《吹牛骰子》、《2048》、《Elite-Poker》）

**GameJack（GJ）** 是一个面向回合制游戏与步进交互环境的**非视觉、语义原生（Semantic-Native）通用外设协议**，以及基于 Python 的轻量开源参考实现。协议只约定跨实现必须一致的语义，部署策略与游戏表现层留在规范之外。

---

## 1. 定位与三端合一

- **逻辑层直出**：状态与合法动作直接来自游戏逻辑层，不使用截屏 OCR、音频识别或模拟键鼠。本协议不承担权威服务器同步，也不覆盖带内核反作弊的商业网游。
- **三端共享语义数据线**（非共享屏幕画面）：
  - **AI Agent**（[ai_driver.py](ai_driver.py) / `gj play`）：消费 WebSocket 推送的 `semantic_frame`，基于动态 JSON Schema 约束输出并做本地预校验。
  - **人类玩家**：通用调试台 [web_console.html](web_console.html)（支持可选 `labels` 显示，以及仅限全知观战模式的 2D `god_view` 网格）或各游戏正式前端。
  - **非视觉 / 读屏参考外壳**（[a11y_shell.py](a11y_shell.py)）：纯键盘交互 + `urgency` 语音打断分级。
- **协议独立性**：原生 WebSocket 主动推帧为协议本体；[mcp_bridge.py](mcp_bridge.py)（`gj mcp`）是独立的生态兼容转接器。

---

## 2. 协议要点（详见 [SPEC.md](SPEC.md)）

- **两层字段模型**：协议层（信封）固定跨实现一致的语义字段；游戏层（信纸：`params`、`self.private`、`self.public`、`world`、`events[].data`）完全由具体游戏规则定义。
- **四条核心约束**：
  1. 座位视图硬隔离（含 `public` 观战禁止泄露暗牌与内部字段）
  2. 动态合法动作表与参数类型封顶（基础类型、一维数组、一层扁平对象）
  3. 语义来源标记（`system` 与带 `from` 的 `player_speech`）
  4. 紧急度分级（`interrupt` / `normal` / `background`）
- **幂等回执与 5 个错误码**：重复 `action_id` 仅执行一次并返回原回执 + `"duplicate": true`；局内错误码限定为 `stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`（握手错误另走 `error`）。
- **重连、观战与安全默认值**：`seat_token` 禁入日志与 URL 查询参数；重连断开旧连接并推送同 `frame_id` 快照；默认仅监听回环地址，全知观战与明文持久化私密状态默认关闭。
- **可选扩展**：实时步进门控、`get_state`（含 `full_grid`）、结算屏障与错误恢复、`grid_diff`、受控多模态 `get_asset` / `asset_data`。
- **游戏层推荐模式**：UI 锁定按钮、动画阶段、区域危险物倒计时与静态元数据去重等工程经验不进核心信封，统一收录于 [docs/adapter-best-practices.md](docs/adapter-best-practices.md)。
- **Non-Goals**：TLS/WSS 部署、观战延迟、令牌轮换、心跳背压、断线历史补发、反作弊/提示词注入根治、账号大厅与多语言 SDK。

---

## 3. 参考接入实测记录

以下为各参考游戏在单次本地/在线验证中的实测记录（非跨模型横向基准）：

| 游戏 | 接入方式 | 验证维度 | 实测记录 |
| :--- | :--- | :--- | :--- |
| 《吹牛骰子》 | 自研轻量引擎（v0.1 兼容） | 多人暗牌隔离 + 发言边界 | `verify_gamejack.py` 12/12 通过（无 `Elite-Poker` 时 10 passed, 2 skipped） |
| 《2048》 | 开源 `term2048` 适配（v0.1 兼容） | 单人终端极薄适配 | 通用 AI 驱动可完整完赛 |
| 《Elite-Poker》 | 开源 Node+React 桥接（v0.1 兼容） | 跨语言正式 GUI | 暗牌无干扰 + 双端完赛 |
| **5×5 盲玩地牢** | 原生 `game_wumpus.py` | 无坐标空间拓扑 + 感官线索 | Codex (GPT) 14 步零报错逃生；本地 `Qwen2.5-3B` 6/6 首试合法命中（均 936 ms/步、12 output tokens/步，总 `in=6069 / out=72`） |
| **《璀璨宝石》** | 开源 MIT [`Srivar-Burla/splendor`](https://github.com/Srivar-Burla/splendor) 桥接 | 高密度牌面 + `string[]` + 暗留隔离 | 4/4 一致性测试通过，双端无特判 AI 完整跑完 |

> **通用性检查**：[ai_driver.py](ai_driver.py)、[a11y_shell.py](a11y_shell.py)、[mcp_bridge.py](mcp_bridge.py)、[web_console.html](web_console.html) 均通过自动化源码扫描，不含特定游戏分支或专用词汇。

---

## 4. 项目结构

| 文件 / 目录 | 作用 |
| :--- | :--- |
| [SPEC.md](SPEC.md) | **GameJack v0.4** 正式协议规范（向后兼容 v0.2 / v0.3） |
| [CHANGELOG.md](CHANGELOG.md) | 协议规范与参考实现变更日志 |
| [pyproject.toml](pyproject.toml) | `gamejack` Python 包元数据、可选 `dev` 依赖（含 `jsonschema>=4.0`）与 `gj` CLI 入口 |
| [gamejack/](gamejack/) | `GameAdapter` 基类、`create_server` / `serve` 与统一 CLI（`gj check \| mcp \| play \| serve`） |
| [schemas/gamejack-0.4.schema.json](schemas/gamejack-0.4.schema.json) | 正式 v0.4 JSON Schema（Draft 2020-12） |
| [schemas/gamejack-0.3.schema.json](schemas/gamejack-0.3.schema.json) / [0.2](schemas/gamejack-0.2.schema.json) | 历史兼容 JSON Schema |
| [docs/quickstart.md](docs/quickstart.md) | 接入指南（约 35 行 Python 示例、`GameAdapter` API 速查与多语言最小清单） |
| [docs/adapter-best-practices.md](docs/adapter-best-practices.md) | 适配器工程实践（坐标、步进模式、IPC 隔离、UI 锁定按钮、`project_frame` 与实机验证经验） |
| [docs/RFC-v0.4-error-recovery.md](docs/RFC-v0.4-error-recovery.md) | v0.4 `capabilities.error_recovery` 错误恢复机制说明 |
| [docs/roadmap.md](docs/roadmap.md) | 演进路线图与 Non-Goals |
| [docs/replay.html](docs/replay.html) | 纯静态 JSON 回放器（零依赖） |
| [conformance/check_server.py](conformance/check_server.py) | 动态黑盒验收工具（`gj check`，支持 `--check-v03` 与 `--skip-origin-check`） |
| [conformance/test_schema_fixtures.py](conformance/test_schema_fixtures.py) | 静态 JSON Schema 正/反样本校验（`conformance/fixtures/`） |
| [conformance/test_game_adapter.py](conformance/test_game_adapter.py) | `GameAdapter` SDK 与 `gj` CLI 自动化测试 |
| [conformance/test_v02_conformance.py](conformance/test_v02_conformance.py) | v0.2 通用一致性与 5×5 地牢测试套（9/9） |
| [conformance/test_v03_realtime_and_gateway.py](conformance/test_v03_realtime_and_gateway.py) | 实时步进、HTTP MCP 网关与 v0.4 回执测试套（10/10） |
| [conformance/test_splendor_v02.py](conformance/test_splendor_v02.py) | 开源《璀璨宝石》复合动作与暗留隔离测试套（4/4） |
| [server.py](server.py) | 统一 WebSocket + HTTP 服务端（支持 v0.1–v0.4） |
| [mcp_http_gateway.py](mcp_http_gateway.py) | 鉴权 Streamable HTTP MCP 网关 |
| [game_wumpus.py](game_wumpus.py) | 5×5 无坐标盲玩地牢《猎杀乌姆帕斯》 |
| [splendor_adapter.py](splendor_adapter.py) | 开源 `Srivar-Burla/splendor` 适配器 |
| [ai_driver.py](ai_driver.py) | 通用 AI 驱动（Ollama / OpenAI / Gemini / Mock） |
| [a11y_shell.py](a11y_shell.py) | 通用非视觉 / 读屏参考外壳 |
| [mcp_bridge.py](mcp_bridge.py) | 独立 `GJ-to-MCP` stdio 兼容转接器 |
| [web_console.html](web_console.html) | 通用调试控制台（Protocol Inspector、上帝视角网格、`labels` 显示） |
| [game_core.py](game_core.py) / [game_2048_adapter.py](game_2048_adapter.py) / [elite_poker_bridge.py](elite_poker_bridge.py) | v0.1 演示游戏与开源桥接（保持向后兼容） |
| [verify_gamejack.py](verify_gamejack.py) | v0.1 回归质检脚本（12/12；无 `Elite-Poker` 时 10 passed, 2 skipped） |
| [LICENSE](LICENSE) | MIT 开源协议 |

---

## 5. 快速上手

### 5.1 安装（推荐可编辑模式 + `dev` 依赖）

**Windows PowerShell：**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

**macOS / Linux：**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

> 如需运行《璀璨宝石》压测适配器（MIT 开源，不随主库提交）：
> ```bash
> git clone https://github.com/Srivar-Burla/splendor.git third_party/splendor
> ```

### 5.2 运行测试与黑盒验收

激活虚拟环境后执行：

```bash
python conformance/test_schema_fixtures.py            # 静态 Schema 样本校验
python conformance/test_game_adapter.py               # GameAdapter SDK 验收
python conformance/test_v02_conformance.py            # 9/9 v0.2 一致性 + 5×5 地牢
python conformance/test_v03_realtime_and_gateway.py   # 10/10 实时步进 + HTTP 网关 + v0.4 回执
python conformance/test_splendor_v02.py               # 4/4 《璀璨宝石》（需克隆 third_party/splendor）
python verify_gamejack.py                             # 12/12 v0.1 回归（无 Elite-Poker 时 10 passed, 2 skipped）

# 动态黑盒验收（任意语言服务端启动后可执行；实时/步进服务端可加 --check-v03）：
gj check --uri ws://127.0.0.1:8766 --players 1
gj check --uri ws://127.0.0.1:8766 --players 2
gj check --uri ws://127.0.0.1:8765 --players 1 --check-v03
```

如需为自己的游戏编写适配器，请参考 [docs/quickstart.md](docs/quickstart.md)。

### 5.3 启动参考游戏与连接客户端

```bash
# 5×5 盲玩地牢（单人）
python server.py --game wumpus --port 8766 --seed 104

# 或开源《璀璨宝石》（双人）
python server.py --game splendor --port 8766 --players 2 --seed 703
```

- 浏览器调试与观战：`http://127.0.0.1:8766/?mode=spectate`（上帝视角）或 `http://127.0.0.1:8766/?mode=spectate&spectator_view=public`（公开视角）。
- 连接 AI（`openai` / `gemini` 需提前设置 `OPENAI_API_KEY` / `GEMINI_API_KEY`）：
  ```bash
  gj play --mock --uri ws://127.0.0.1:8766 --delay 1.0
  gj play --provider ollama --model qwen2.5:3b --uri ws://127.0.0.1:8766
  gj play --provider openai --uri ws://127.0.0.1:8766 --name "GPT"
  gj play --provider gemini --uri ws://127.0.0.1:8766 --name "Gemini"
  ```
- MCP 客户端入口：`gj mcp --uri ws://127.0.0.1:8766`
- 静态回放器：用浏览器直接打开 [docs/replay.html](docs/replay.html)。

---

## 6. 验收目标

外部开发者在仅凭 [SPEC.md](SPEC.md)、JSON Schema、[docs/quickstart.md](docs/quickstart.md) 与参考实现的情况下，能够独立完成游戏接入并通过 `gj check` 与静态 Schema 校验。
