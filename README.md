# GameJack v0.1

> **游戏界的 MIDI · 带单向玻璃的 AI 游戏荷官**  
> 跳过像素画面与截图猜测，只传轻量的**游戏语义**。让任何 **AI Agent（直连 / MCP）**、**网页玩家**、**上帝视角观众** 和 **盲人无障碍语音外壳**，全部插进同一个 WebSocket 端口同台游玩任意游戏。

---

## 1. 一句话看懂 GameJack

如果把传统游戏比作“把屏幕和按键焊死在一起的老式掌机”，**GameJack（GJ）** 就是给游戏装上的 **Type-C 通用插口 + 带保安的智能分线器**：

- **用一道「判断题」秒懂**：
  1. 游戏往 GJ 递出一张纸条（`semantic_frame`）：`题面：“太阳从西边升起吗？”` ｜ `可用按钮：["对", "错"]`。
  2. 不管外面是谁——网页人点按钮、盲人敲数字键、直连 AI 回 JSON、MCP Agent 调工具——全都发回同一句（`semantic_action`）：`选 "错"`。
  3. 游戏判卷，主动把下一张纸条推送给所有人。
- **为什么不是“每款游戏各自写 API”或“只加 MCP”？**

| 对比维度 | 传统 GUI | 各写私有 API | 只加 MCP | **GameJack (GJ)** |
| :--- | :--- | :--- | :--- | :--- |
| **给谁用** | 仅健全人肉眼 | 开发者各自适配 | 仅 MCP 客户端 | **直连 AI / MCP / 网页 / 盲人语音共用** |
| **沟通方式** | 看图 + 模拟按键 | 格式互不相同 | 被动“你问我答” | **WebSocket 实时主动推送 + 双向对讲** |
| **暗牌与安全** | 靠画面遮挡 | 无统一规范 | 无统一规范 | **内置暗牌隔离、防嘴炮注入、紧急度分级** |
| **换一款新游戏** | 重做画面与交互 | 客户端全部重写 | MCP 工具全部重写 | **只换服务端薄适配器，客户端一行不改** |

> **独立性**：GameJack **100% 独立于 MCP**。WebSocket + JSON 才是主干，[mcp_bridge.py](mcp_bridge.py) 只是插在主干上的一个“MCP 转接头”。

---

## 2. 系统架构

```text
                                      ┌── 🤖 直连 AI Agent（ai_driver.py / 自定义 SDK）
                                      │      毫秒级响应 · 绝不暂停 · 15 条事件滑窗
🎮 任意游戏引擎                       │
  • term2048 (开源单人)  ──┐          ├── 🌉 MCP 转接头（mcp_bridge.py）
  • 吹牛骰子 (双人暗牌)  ──┼── 🔌 GJ ─┼      接 Codex / Claude / Cursor（含批量提速与自动等回合）
  • 未来: 扑克 / UNO ... ──┘  :8765   │
   （仅几十行薄适配器）               ├── 🖥️ 网页控制台（web_console.html，同端口托管）
                                      │      人类游玩 · 上帝视角旁观 · 📺 直播视图 · 指哪亮哪
                                      │
                                      └── 🔊 盲人语音外壳（a11y_shell.py）
                                             macOS say / Windows SAPI · 纯键盘闭眼打完全局
```

---

## 3. 接口一览（输入 / 输出与归属）

全部通信通过单一端口（默认 `http://127.0.0.1:8765/` 与 `ws://127.0.0.1:8765`）：

| 方向 | 消息 `type` | 归属 | 作用说明 |
| :--- | :--- | :--- | :--- |
| **输入**（Client → Server） | `join` | **GJ 通用** | 敲门入座，报上昵称 |
| **输入**（Client → Server） | `semantic_action` | **GJ 通用** | 携带 `seat_token`、`frame_id`、动作名、参数及可选 `thought` 出招 |
| **输出**（Server → Client） | `joined` | **GJ 通用** | 入座回执，发放 `seat_id` 与防伪 `seat_token` |
| **输出**（Server → Client） | `semantic_frame` | **GJ 通用** | 主动推送最新局势、事件与动态合法动作表 |
| **输出**（Server → Client） | `error` | **GJ 通用** | 房间已满、格式错误、越权操作等提示 |
| **输入**（Client → Server） | `spectate` | **GUI 旁观** | 不占玩家座位，申请只读旁观 |
| **输出**（Server → Client） | `spectating` | **GUI 旁观** | 确认进入只读旁观模式（不发放 `seat_token`） |

### 4 条协议红线 + 单向玻璃机制（详见 [SPEC.md](SPEC.md)）
1. **玩家语义视图硬隔离**：严格按 `seat_token` 过滤，发给 `player_1` 的 JSON 绝不包含对手私有暗牌。
2. **动态动作表（自描述表单）**：`available_actions` 仅列出当下合法动作与参数范围（例如 2048 无法向下时自动隐藏 `down`）；非当前回合或已结束必须为空数组 `[]`。
3. **防嘴炮注入边界**：系统判定标为 `"trust": "system"`，玩家发言标为 `"trust": "player_speech"` 并注明 `from`，AI 端将其放入 `<UNTRUSTED_PLAYER_SPEECH>` 隔离块。
4. **紧急度分级（参考 ARIA）**：仅允许 `interrupt`、`normal`、`background`；AI 仅在 `available_actions` 非空时唤醒，语音壳打断旧帧但不吞掉同帧对手发言。
5. **思考过程单向隔离（演播室玻璃）**：出招时附带的可选 `thought` **只推送给旁观者**（`observed_action.thought`），绝不进入任何对手的语义帧。

---

## 4. 项目文件结构

| 文件 | 作用 |
| :--- | :--- |
| [SPEC.md](SPEC.md) | GameJack v0.1 协议规范与 4 条安全红线 |
| [server.py](server.py) | 统一 WebSocket + HTTP 服务端（托管网页控制台、只读旁观/上帝视角、中途/结束断线自动重置） |
| [game_core.py](game_core.py) | 2 人《吹牛骰子》引擎（每人 5 颗骰子，1 点为普通点数，支持 `bid` + `speech` / `challenge`） |
| [game_2048_adapter.py](game_2048_adapter.py) | 开源 `term2048` 的薄适配器（不重写 2048 规则，仅做语义翻译） |
| [ai_driver.py](ai_driver.py) | 零游戏逻辑硬编码的通用直连 AI 驱动（支持 Gemini / OpenAI 兼容 API / 离线 `--mock`） |
| [a11y_shell.py](a11y_shell.py) | 零游戏逻辑硬编码的盲人无障碍语音 & 键盘外壳 |
| [mcp_bridge.py](mcp_bridge.py) | 轻量 MCP stdio 桥接器（精简载荷、`gamejack_act_batch` 批量提速、多人自动等回合、必填 `thought`） |
| [web_console.html](web_console.html) | 三栏网页控制台（通用游玩、上帝视角骰桌、`💬 嘴上说` vs `🧠 心里想` 气泡、`📺 直播视图`、指哪亮哪数据流图、实时 I/O 日志） |
| [verify_gamejack.py](verify_gamejack.py) | 7 项自动化端到端质检脚本（防泄密、越权拦截、防注入、双端对局、2048 零改动、旁观思考隔离、MCP 桥接） |

---

## 5. 快速上手

### 5.1 安装依赖与跑通 7/7 质检
```bash
cd /Users/chunmyao/Projects/GameJack
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python verify_gamejack.py
```

### 5.2 启动服务端（单端口同时提供 WebSocket 与网页控制台）
```bash
# 双人《吹牛骰子》（强博弈 + 暗牌 + 嘴炮 + 上帝视角直播）
.venv/bin/python server.py --game liars_dice

# 或单人开源《2048》
.venv/bin/python server.py --game 2048
```
浏览器打开 http://127.0.0.1:8765/ ：
- 点击 **「连接 / 开始」**：亲自下场游玩；
- 点击 **「👁️ 旁观模式」** + **「📺 直播视图」**：开启上帝视角，同时查看双方真实骰子、**`💬 嘴上说` / `🧠 心里想`** 反差气泡。

### 5.3 接入直连 AI（绝不暂停，速度最快）
```bash
# 离线零成本模拟策略（无需 API Key）
.venv/bin/python ai_driver.py --name "AI-Agent" --mock --delay 0.5

# 或接入 Gemini API
export GEMINI_API_KEY="你的Key"
.venv/bin/python ai_driver.py --name "Gemini" --delay 0.5

# 或接入 OpenAI / DeepSeek / 中转站 / 本地 Ollama
export OPENAI_API_KEY="你的Key"
export OPENAI_MODEL="gpt-4o-mini"
# export OPENAI_BASE_URL="https://你的兼容地址/v1"
.venv/bin/python ai_driver.py --name "GPT" --delay 0.5
```

### 5.4 接入盲人无障碍语音外壳
```bash
.venv/bin/python a11y_shell.py --name "我"
```
*(静音仅看终端可加 `--no-tts`；游戏中按 `S` 随时重听局势摘要。)*

### 5.5 接入 Codex / Claude Desktop / Cursor（通过 MCP 桥接）
- **Codex（`~/.codex/config.toml`）**：
  ```toml
  [mcp_servers.gamejack]
  command = "/Users/chunmyao/Projects/GameJack/.venv/bin/python"
  args = ["/Users/chunmyao/Projects/GameJack/mcp_bridge.py", "--uri", "ws://127.0.0.1:8765"]
  ```
- **通用 `mcpServers` JSON**：
  ```json
  {
    "mcpServers": {
      "gamejack": {
        "command": "/Users/chunmyao/Projects/GameJack/.venv/bin/python",
        "args": ["/Users/chunmyao/Projects/GameJack/mcp_bridge.py", "--uri", "ws://127.0.0.1:8765"]
      }
    }
  }
  ```

暴露的 6 个通用工具：`gamejack_join`、`gamejack_get_state`、`gamejack_act`（`thought` 必填）、`gamejack_act_batch`、`gamejack_wait_turn`、`gamejack_leave`。

#### 防暂停实战提示词（发给 Codex / Claude）
- **《吹牛骰子》**：
  > 你现在是一名《吹牛骰子》高手，请通过 GameJack MCP 陪我打完一整局，严格遵守：先调用 `gamejack_join(name="Codex")`；只要 `status != "finished"`，严禁停止本轮回复或问我是否继续；若 `waiting_for_opponent=true` 或 `available_actions` 为空，立刻调用 `gamejack_wait_turn(timeout_sec=60)`；轮到你时立刻调用 `gamejack_act`，`thought` 必填 1~2 句中文算计，叫点时请在 `speech` 里飙一句中文垃圾话；直到 `status == "finished"` 才结束总结。
- **《2048》极速模式**：
  > 调用 `gamejack_join(name="Codex")`，只要 `status != "finished"` 严禁输出多余文字，连续调用 `gamejack_act_batch` 每次规划 3~5 步（`delay_ms=100`，每步 `thought` 不超过 10 个字），直到结束汇报分数。

---

## 6. 实测验证亮点

- **零改动跨游戏**：`ai_driver.py` 与 `a11y_shell.py` 从第 1 个版本起**一行未改**，无缝通玩自研双人《吹牛骰子》和现成开源 `term2048`（`--delay 0.05` 下 6 秒跑完 111 步）。
- **零先验知识即插即用**：实测中给 Codex 发的是 2048 提示词，但它连上 GameJack 读完语义帧后**自己识别出服务端开的是《吹牛骰子》**，完整打完 5 轮分出胜负。
- **真大模型同台直播**：实测 **Antigravity 本尊（MCP 桥） vs Codex（MCP 桥）** 完整大战 7 轮（Antigravity 3:0 胜出，第 6 轮布置 `2个5` 铁牌陷阱、第 7 轮数学绝杀），全程无中途暂停、对手暗牌与 `thought` 零泄密。
- **质检覆盖**：`verify_gamejack.py` 全部 **7/7** 通过。

---

## 7. 下一步路线图

1. **更多现成开源游戏适配**：优先接入 `pokerkit`（德州扑克）或 `rlcard`（UNO / 斗地主），进一步验证多人暗牌通用性。
2. **大众推广三件套**（面向没有 API Key 的普通用户）：
   - 借鉴 Plazmi 做法，提供 **`/SKILL.md` + 极简 HTTP 接口**，让任意 Agent 读链接即可入座；
   - **一键「复制局势 / 粘贴出招」**，零安装兼容所有网页版 AI；
   - **免费网页端 AI 浏览器桥接插件**：自动把 `semantic_frame` 填进 ChatGPT / Gemini / DeepSeek 网页版并抓回出招，彻底解决网页 AI 暂停问题。
3. **极轻量直连 SDK（`gamejack_sdk.py`）**：让第三方开发者 3~5 行代码即可直连 GJ 协议。
4. **一键召唤 AI 对手**：在网页控制台直接拉起本地/云端直连 AI，普通人无需打开终端。
