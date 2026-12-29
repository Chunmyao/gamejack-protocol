# 快速接入指南：将游戏接入 GameJack v0.4

本文档说明如何将一款回合制游戏接入 **GameJack（GJ）v0.4**（向后兼容 v0.2 / v0.3），并复用仓库内置的工具链：
- 通用 AI 驱动（`gj play`：Ollama / OpenAI / Gemini / Mock，无需针对具体游戏编写特判）
- MCP 桥接入口（`gj mcp`）
- 非视觉 / 读屏参考外壳（纯键盘操作）
- 通用网页调试台（Protocol Inspector）
- 动态黑盒验收工具（`gj check`）

---

## 一、安装（可编辑模式）

```bash
pip install -e .
```

> 安装后会提供 `gamejack` Python 包与统一命令行 `gj`。

---

## 二、先记一个核心心法：两层字段模型

- **协议层（信封）—— GJ 固定字段**：`protocol`、`seat_token`、`action_id`、`frame_id`、`self.id`、`self.private`、`self.public`、`world`、`events`、`available_actions`、`action_ack`（5 个错误码）。
- **游戏层（信纸）—— 100% 你说了算**：`params` 里的参数名、`self.private` / `self.public` / `world` 里的具体字段。

使用 `GameAdapter` 基类时，`frame_id`、重连快照、参数 Schema 严格校验和 5 个错误码**全部自动托管**，你只需要写纯游戏逻辑。

---

## 三、Python 示例：猜数字游戏（约 35 行）

新建 `my_guess_game.py`：

```python
import random
from gamejack import GameAdapter, serve


class GuessGame(GameAdapter):
    max_players = 1
    rules_summary = "系统随机想了一个 1~10 的整数，你来猜大小直到猜中。"

    def __init__(self):
        super().__init__()
        self._seed = random.randint(1, 10000)
        self._target = random.Random(self._seed).randint(1, 10)
        self.steps = 0

    def on_start(self):
        self.active_seat = "player_1"
        return "我想好了 1~10 的数字，开始猜吧！"

    def get_state(self, seat_id):
        # 返回 (self_private, self_public, world)
        return {}, {"steps": self.steps}, {"status": self.status}

    def get_actions(self, seat_id):
        return [{
            "action": "guess",
            "label": "猜一个数字",
            "desc": "提交 1~10 的整数",
            "params": {"number": {"type": "int", "min": 1, "max": 10}},
        }]

    def on_action(self, seat_id, action, params):
        self.steps += 1
        n = params["number"]
        if n == self._target:
            self.finish(winner=seat_id)
            return f"猜中了！答案是 {self._target}，共猜 {self.steps} 次。"
        return f"{n} 太小了，再猜！" if n < self._target else f"{n} 太大了，再猜！"


if __name__ == "__main__":
    serve(GuessGame, port=8765)
```

> **注意**：`self._seed` 和 `self._target` 只保存在服务端内部，**绝不放进 `get_state` 的返回值**；只有对局结束后才允许导出回放。

### `GameAdapter` API 速查

| 类别 | 方法 / 属性 | 说明 |
| :--- | :--- | :--- |
| 必填 hook | `get_state(seat_id)` | 返回 `(self_private, self_public, world)` 三元组（均为 `dict`），只包含 `seat_id` 可见的数据 |
| 必填 hook | `get_actions(seat_id)` | 返回 `available_actions` 列表（仅在该座位可行动时被调用） |
| 必填 hook | `on_action(seat_id, action, params)` | 执行已校验的动作；可返回 `str`、`list[event]`、`dict[seat_id, list[event]]` 或 `None` |
| 可选 hook | `on_start()` | 房间坐满时调用一次，默认将 `self.active_seat` 设为 `"player_1"`；返回值同 `on_action` |
| 可选 hook | `get_public_world()` | 为 `spectator_view="public"` 提供公开桌面状态；未覆写时默认回退到首位座位的 `world` |
| 状态辅助 | `self.status` | 对局状态，常见取值 `"waiting" \| "playing" \| "finished"` |
| 状态辅助 | `self.active_seat` | 多人回合制中在此切换行动座位（例如设为 `"player_2"`）；`None` 表示同时可行动 |
| 状态辅助 | `self.finish(winner=...)` | 将 `self.status` 置为 `"finished"` 并清空 `self.active_seat` |

---

## 四、三步验收（统一 `gj` CLI）

1. **运行黑盒验收**（验证服务端满足 GJ 协议约束）：
   ```bash
   gj check --uri ws://127.0.0.1:8765 --players 1
   ```
2. **接入通用 AI 驱动**（使用 `openai` / `gemini` 前需先设置 `OPENAI_API_KEY` / `GEMINI_API_KEY` 环境变量）：
   ```bash
   gj play --mock --uri ws://127.0.0.1:8765
   # 或接本地 Ollama：
   gj play --provider ollama --model qwen2.5:3b --uri ws://127.0.0.1:8765
   ```
3. **零改动接入 MCP 客户端 / 网页调试台**：
   ```bash
   gj mcp --uri ws://127.0.0.1:8765
   ```
   浏览器打开 `http://127.0.0.1:8765/` 即可看到自动渲染的表单和事件流。

---

## 五、用其他语言（Go / Rust / Node.js / Unity）接入的 5 条最小清单

只要你的 WebSocket 服务端满足这 5 件事，就能直接通过 `gj check`：

1. **握手 `join` / `joined`**：主版本号不匹配（如 `99.0`）返回 `{"type": "error", "error": "version_mismatch", ...}`；携带旧 `seat_token` 时踢掉旧连接并立刻推最新快照（不涨 `frame_id`）。
2. **主动推送 `semantic_frame`**：严格隔离 `self.private`，不含 `seed` / `thought`；非回合座位 `available_actions` 恒为 `[]`。
3. **回执 `action_ack` + 幂等防重**：每个 `semantic_action` 必回 `action_ack`（先发 `action_ack`，再推对应 `semantic_frame`）；重复 `action_id` 只执行一次，返回原回执并附加 `"duplicate": true`；错误码严格限定为 `stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`。
4. **观战只读（可选）**：若开放 `spectate(spectator_view="public")`，必须保证无 `god_view`、无暗牌、无 `seed`，且拒绝一切动作消息。
5. **安全默认值（`gj check` 第 9 项）**：`gj check` 的第 9 项用于校验安全默认值——全知观战与明文持久化私密状态默认关闭（需显式开启并鉴权）；本地服务端默认仅监听回环地址；本地 WebSocket 校验 `Origin` 并拒绝跨站握手（若嵌入的游戏引擎不暴露 HTTP Upgrade `Origin` 头，运行验收时可加 `--skip-origin-check`）；在线座位拒绝未鉴权占座请求（推荐返回 `seat_taken`，兼容 `seat_occupied` / `room_full`）。

### 推荐防泄密写法：单点投影 `project_frame`

严禁在各处直接拼接或序列化完整 `full_state` 往外发送。建议把所有玩家帧与观战帧收口到唯一裁剪函数 `project_frame(full_state, seat_id=None, spectator_view="public")`，从源码结构上保证暗牌不会漏出（详见 [adapter-best-practices.md 第 7 节](adapter-best-practices.md#7-服务端防泄密单点投影范式project_frame)）。

完整消息字段与约束请查阅 [SPEC.md](../SPEC.md) 和 [schemas/gamejack-0.4.schema.json](../schemas/gamejack-0.4.schema.json)。
