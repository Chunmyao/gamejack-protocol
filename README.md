# GameJack (GJ) v0.4

> [!IMPORTANT]
> **命名与免责声明**：本项目（开源仓库 `gamejack-protocol`）为**非视觉、语义原生游戏外设协议**，与德国 Engelmann Software 旗下的 GameJack 光驱/镜像软件**无任何关联**。

> **当前仓库状态**：  
> - **协议规范**：[SPEC.md](SPEC.md)（**v0.4 正式版**，v0.2 / v0.3 的严格向后兼容超集）+ 正式 JSON Schema [schemas/gamejack-0.4.schema.json](schemas/gamejack-0.4.schema.json)（[v0.3 Schema](schemas/gamejack-0.3.schema.json) / [v0.2 Schema](schemas/gamejack-0.2.schema.json) 保持兼容）
> - **v0.4 新增**：结算回执 `settled_frame_id` + 结构化 `feedback`（outcome/reason/summary）、`get_asset` 标准错误、受控多模态与增量网格（`grid_diff`）、UI 锁定按钮与稀疏可选字段规范；MCP 桥透传全部回执字段，陈旧 `transitioning` 在帧推进后自动清除  
> - **原生 v0.2 参考实现与压测游戏**：`wumpus`（5×5 无坐标盲玩地牢）与 `splendor`（零改动桥接开源 MIT `Srivar-Burla/splendor` 复合动作《璀璨宝石》），含 `conformance/` 一致性测试套与纯静态回放器 [docs/replay.html](docs/replay.html)  
> - **向后兼容 v0.1 演示**：《吹牛骰子》、《2048》（`term2048`）、《Elite-Poker》（Node + React GUI）及 [verify_gamejack.py](verify_gamejack.py)（11/11 回归通过）

**GameJack（GJ）** 是一个面向回合制游戏与动态交互环境的**非视觉、语义原生（Semantic-Native）通用外设协议**，以及基于 Python 的轻量开源参考实现。  
**核心铁律**：**协议只管跨实现必须一致的语义，策略与部署不进规范。**

---

## 1. 核心定位与“三端合一”

- **技术红线**：只认“逻辑层直出”，不做截屏 OCR、音频识别或模拟键鼠；GJ 不提供权威服务器与联机同步逻辑；带内核反作弊的商业网游明确划出射程。
- **“三端合一”指的是底层语义数据线合一，而不是屏幕画面合一**：
  - **AI Agent**（[ai_driver.py](ai_driver.py)）：纯 WebSocket 主动推帧，内置动态 `anyOf` JSON Schema 强约束输出、精简示例 Prompt（剥离 UI 词典省 Token）、本地预校验与耗时/Token 统计。
  - **人类玩家**：通用调试端 Protocol Inspector（[web_console.html](web_console.html)，支持可选 `labels` 中文显示与通用 2D `god_view` 网格）或各游戏正式前端（如 `Elite-Poker` React 牌桌）。
  - **非视觉 / 读屏参考外壳**（[a11y_shell.py](a11y_shell.py)）：纯键盘 + `urgency` 语音打断分级，验证无像素画面下的完整可玩性。
- **独立性**：原生 WebSocket 主动推帧始终是本体；[mcp_bridge.py](mcp_bridge.py) 只是独立生态兼容转接器（已支持 v0.4 `settled_frame_id` / `feedback` / `transitioning` 回执透传，以及 v0.2 `action_id`、`action_ack`、`rules_summary` 与 `uri` 临时覆盖）。

---

## 2. 协议核心一览（v0.2 核心 + v0.3 / v0.4 扩展）（详见 [SPEC.md](SPEC.md)）

- **两层字段模型**：协议层（信封）固定跨实现一致的语义字段；游戏层（信纸：`params`、`private`/`public`/`world`、`events[].data`）100% 由具体游戏规则决定。`thought` 与 `cue` 已移出核心协议。
- **四条核心约束**：① 座位视图硬隔离（含 `public` 观战禁泄暗牌） ② 动态合法动作表与类型上限（基础类型 + 一维数组 + 一层扁平对象） ③ 语义来源标记（`system` vs `player_speech` + `from`） ④ 紧急度分级（`interrupt` / `normal` / `background`）。
- **幂等回执与 5 个错误码**：`action_id` 重复提交仅执行一次并返回原回执 + `"duplicate": true`；错误码严格限定为 `stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`（握手失败另走 `error`）。
- **重连、观战、`seed` 与回放边界**：`seat_token` 禁入日志与 URL 查询参数，重连顶号踢旧连接并推最新快照；`spectator_view` 支持 `"public"` / `"omniscient"`；`seed` 与全视角回放严禁在局中露出。
- **v0.3 / v0.4 扩展**：实时步进与 `get_state` 主动拉帧、异步过渡 `transitioning`、严格隔离（玩家/public 帧禁 `omniscient_*` / `debug_*` / `_internal_*` / `god_view` / 引擎类名）、结算回执 `settled_frame_id` + `feedback`、增量网格与受控多模态。
- **Non-Goals**：TLS/WSS 部署参数、观战延迟时长、令牌轮换、心跳背压、断线历史事件补发、反作弊/提示词注入根治、账号大厅/数据库/商业经济、多语言 SDK 摊大饼。

---

## 3. 异构压测与实测基准（Benchmark）

| 游戏 | 接入方式 | 压测维度 | 实测结果 |
| :--- | :--- | :--- | :--- |
| 《吹牛骰子》 | 自研轻量引擎 | 多人暗牌隔离 + 发言边界 | 11/11 回归通过（`verify_gamejack.py`） |
| 《2048》 | 开源 `term2048` 适配 | 单人终端极薄适配 | 零改动 AI 完整完赛 |
| 《Elite-Poker》 | 开源 Node+React 桥接 | 跨语言正式 GUI 零改动 | 暗牌无干扰 + 双端完赛通过 |
| **5×5 盲玩地牢** | 原生 v0.2（[game_wumpus.py](game_wumpus.py)） | 无坐标空间拓扑 + 感官线索 | **Codex (GPT) 14 步零报错偷金逃生**；**本地 `Qwen2.5-3B` 6/6 首试合法命中、平均 936 ms/步、仅 12 output tokens/步**（总 Token `in=6069 / out=72`） |
| **《璀璨宝石》** | 开源 MIT [`Srivar-Burla/splendor`](https://github.com/Srivar-Burla/splendor) 零改动桥接 | 高密度牌面 + 复合 `string[]` + 多人暗留隔离 | 4/4 一致性压测通过，双端零特判 AI 完整跑完 |

> **验收红线**：[ai_driver.py](ai_driver.py)、[a11y_shell.py](a11y_shell.py)、[mcp_bridge.py](mcp_bridge.py)、[web_console.html](web_console.html) 均通过自动化源码扫描，**零特定游戏 `if` 分支与专用词汇**。

---

## 4. 项目结构

| 文件 / 目录 | 作用 |
| :--- | :--- |
| [SPEC.md](SPEC.md) | **GameJack v0.4** 正式协议规范（向后兼容 v0.2 / v0.3） |
| [CHANGELOG.md](CHANGELOG.md) | 协议规范与参考实现变更日志 |
| [schemas/gamejack-0.4.schema.json](schemas/gamejack-0.4.schema.json) | **正式 v0.4 JSON Schema**（Draft 2020-12，覆盖结算回执、增量网格、受控多模态与防泄密约束） |
| [schemas/gamejack-0.3.schema.json](schemas/gamejack-0.3.schema.json) | v0.3 历史兼容 JSON Schema（实时步进、异步过渡回执与 `get_state`） |
| [schemas/gamejack-0.2.schema.json](schemas/gamejack-0.2.schema.json) | v0.2 历史兼容 JSON Schema |
| [docs/replay.html](docs/replay.html) | 纯静态 JSON 回放器（零依赖，可直接托管到 GitHub Pages） |
| [docs/quickstart.md](docs/quickstart.md) | 极简接入指南（约 50 行 Python 例子 + 多语言最小清单） |
| [docs/adapter-best-practices.md](docs/adapter-best-practices.md) | 引擎适配器实战避坑手册（Unity/UE5 坐标、步进模式、文件 IPC 侧信道隔离、UI 控件零遗漏与差分事件） |
| [docs/roadmap.md](docs/roadmap.md) | 演进路线图（P0/P1 优先级、RFC 观望区与 Non-Goals 边界） |
| [mcp_http_gateway.py](mcp_http_gateway.py) | 鉴权 Streamable HTTP MCP 网关（供云端 Agent 远程接入，支持 chunked 与断线接管） |
| [conformance/check_server.py](conformance/check_server.py) | **独立黑盒体检仪**（仅依赖 `websockets`，跨语言验证任意 GJ v0.2 / v0.3 / v0.4 服务端，内置前缀防泄密扫描与 `--check-v03`） |
| [conformance/test_v02_conformance.py](conformance/test_v02_conformance.py) | v0.2 通用一致性与 5×5 盲玩地牢测试套（9/9） |
| [conformance/test_v03_realtime_and_gateway.py](conformance/test_v03_realtime_and_gateway.py) | 实时步进、HTTP MCP 网关与 v0.4 回执自动化测试套（9/9） |
| [conformance/test_splendor_v02.py](conformance/test_splendor_v02.py) | 开源《璀璨宝石》复合动作与暗牌预留压测（4/4） |
| [server.py](server.py) | 统一 WebSocket + HTTP 服务端（支持 v0.2 与 v0.1） |
| [game_wumpus.py](game_wumpus.py) | 5×5 无坐标盲玩地牢《猎杀乌姆帕斯》（原生 v0.2） |
| [splendor_adapter.py](splendor_adapter.py) | 开源 `Srivar-Burla/splendor` 零改动 v0.2 适配器 |
| [ai_driver.py](ai_driver.py) | 通用 AI 驱动（Ollama / OpenAI / Gemini / Mock + 动态 JSON Schema 约束输出） |
| [a11y_shell.py](a11y_shell.py) | 通用非视觉 / 读屏语音参考外壳 |
| [mcp_bridge.py](mcp_bridge.py) | 独立 `GJ-to-MCP` stdio 兼容转接器（支持至 v0.4 回执透传） |
| [web_console.html](web_console.html) | 通用调试控制台（Protocol Inspector、上帝视角网格、中文 `labels` 支持） |
| [game_core.py](game_core.py) / [game_2048_adapter.py](game_2048_adapter.py) / [elite_poker_bridge.py](elite_poker_bridge.py) | v0.1 演示游戏与开源桥接（保持向后兼容） |
| [verify_gamejack.py](verify_gamejack.py) | v0.1 回归质检脚本（11/11） |
| [LICENSE](LICENSE) | MIT 开源协议 |

---

## 5. 快速上手

### 5.1 安装依赖与克隆开源压测游戏（可选）
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 如需运行《璀璨宝石》压测适配器（MIT 开源，不随主库提交）：
git clone https://github.com/Srivar-Burla/splendor.git third_party/splendor
```

### 5.2 跑通全部一致性、黑盒体检与回归测试
```bash
.venv/bin/python conformance/test_v02_conformance.py          # 9/9 v0.2 一致性 + 5×5 地牢
.venv/bin/python conformance/test_v03_realtime_and_gateway.py  # 9/9 实时步进 + HTTP 网关 + v0.4 回执
.venv/bin/python conformance/test_splendor_v02.py              # 4/4 《璀璨宝石》复合动作压测
.venv/bin/python verify_gamejack.py                            # 11/11 v0.1 回归质检

# 黑盒体检仪（任意语言服务端跑起来后，一条命令自证合规；实时/步进服务端可加 --check-v03）：
.venv/bin/python conformance/check_server.py --uri ws://127.0.0.1:8766 --players 1
.venv/bin/python conformance/check_server.py --uri ws://127.0.0.1:8766 --players 2
.venv/bin/python conformance/check_server.py --uri ws://127.0.0.1:8765 --players 1 --check-v03
```
想给自己的游戏接入 GJ？请直接看 [docs/quickstart.md](docs/quickstart.md)。

### 5.3 启动 v0.2 游戏与观战
```bash
# 5×5 盲玩地牢（单人，无坐标感官探索）
.venv/bin/python server.py --game wumpus --port 8766 --seed 104

# 或开源《璀璨宝石》（双人，复合 string[] 动作 + 暗留隔离）
.venv/bin/python server.py --game splendor --port 8766 --players 2 --seed 703
```
- 浏览器打开 `http://127.0.0.1:8766/?mode=spectate`（上帝视角）或 `http://127.0.0.1:8766/?mode=spectate&spectator_view=public`（公开盲看视角）。
- 连接 AI：
  ```bash
  # 本地 Ollama
  .venv/bin/python ai_driver.py --provider ollama --model qwen2.5:3b --uri ws://127.0.0.1:8766

  # 或 OpenAI / Gemini / 离线 Mock
  .venv/bin/python ai_driver.py --provider openai --uri ws://127.0.0.1:8766 --name "GPT"
  .venv/bin/python ai_driver.py --provider gemini --uri ws://127.0.0.1:8766 --name "Gemini"
  .venv/bin/python ai_driver.py --mock --uri ws://127.0.0.1:8766 --delay 1.0
  ```
- 静态回放器：直接用浏览器打开 [docs/replay.html](docs/replay.html)（或开启 GitHub Pages 指向 `/docs`）。

---

## 6. 务实成功标准

一个陌生外部开发者在无作者协助下，仅凭 [SPEC.md](SPEC.md)、JSON Schema 与参考代码，能在数小时内给自己的游戏接上 GJ 并通过 `conformance/` 一致性测试；阶段里程碑为收获第一个外部适配器、Issue 或 PR。
