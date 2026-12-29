# 极简接入指南：把你的游戏接上 GameJack v0.4

这份指南让你在 **30 分钟内**把一款回合制游戏接进 **GameJack（GJ）v0.4**（向后兼容 v0.2/v0.3），并直接复用：
- 通用 AI 驱动（Ollama / OpenAI / Gemini / Mock，一行特判不写）
- 非视觉 / 读屏参考外壳（纯键盘操作）
- 通用网页调试台（Protocol Inspector）
- 黑盒体检仪（[conformance/check_server.py](../conformance/check_server.py)）

---

## 一、先记一个核心心法：两层字段模型

- **协议层（信封）—— GJ 固定规矩**：`protocol`、`seat_token`、`action_id`、`frame_id`、`self.private`、`self.public`、`world`、`events`、`available_actions`、`action_ack`（5 个错误码）。
- **游戏层（信纸）—— 100% 你说了算**：`params` 里的参数名、`self.private` / `self.public` / `world` 里的具体字段。

---

## 二、极简 Python 示例：猜数字游戏（约 50 行）

新建 `my_guess_game.py`：

```python
import asyncio
import random
from server import GameJackServer


class GuessGame:
    protocol_version = "0.4"
    max_players = 1
    rules_summary = "系统随机想了一个 1~10 的整数，你来猜大小直到猜中。"

    def __init__(self):
        self._seed = random.randint(1, 10000)
        self._target = random.Random(self._seed).randint(1, 10)
        self.status = "waiting"
        self.players = {}
        self.active_seat = None
        self.steps = 0
        self.frame_ids = {}

    @property
    def is_full(self):
        return len(self.players) >= self.max_players

    def add_player(self, name):
        self.players["player_1"] = {"name": name}
        self.frame_ids["player_1"] = 0
        return "player_1"

    def start_game(self):
        self.status = "playing"
        self.active_seat = "player_1"
        return {"player_1": self.build_frame("player_1", [{"urgency": "interrupt", "trust": "system", "text": "我想好了 1~10 的数字，开始猜吧！"}])}

    def build_frame(self, seat_id, events, increment_frame=True):
        if increment_frame:
            self.frame_ids[seat_id] += 1
        actions = [] if self.status != "playing" else [{
            "action": "guess",
            "label": "猜一个数字",
            "desc": "提交 1~10 的整数",
            "params": {"number": {"type": "int", "min": 1, "max": 10}},
        }]
        return {
            "type": "semantic_frame",
            "protocol": "0.4",
            "frame_id": self.frame_ids[seat_id],
            "summary_text": f"已猜 {self.steps} 次 | 状态: {self.status}",
            "self": {"id": seat_id, "private": {}, "public": {"steps": self.steps}},
            "world": {"status": self.status, "active_seat": self.active_seat, "opponents": []},
            "events": events,
            "available_actions": actions,
        }

    def build_snapshot_frame(self, seat_id):
        return self.build_frame(seat_id, [{"urgency": "normal", "trust": "system", "text": "重连快照"}], increment_frame=False)

    def apply_action_v2(self, seat_id, frame_id, action, params):
        if seat_id not in self.players:
            return False, "seat_invalid", "Unknown seat", {}
        if self.status != "playing" or self.active_seat != seat_id:
            return False, "not_your_turn", "Not your turn", {}
        if frame_id != self.frame_ids[seat_id]:
            return False, "stale_frame", f"Expected {self.frame_ids[seat_id]}, got {frame_id}", {}
        if action != "guess":
            return False, "illegal_action", "Only 'guess' is legal", {}
        n = params.get("number") if isinstance(params, dict) else None
        if not isinstance(n, int) or isinstance(n, bool) or not (1 <= n <= 10):
            return False, "invalid_params", "number must be int 1..10", {}

        self.steps += 1
        if n == self._target:
            self.status = "finished"
            self.active_seat = None
            msg = f"猜中了！答案是 {self._target}，共猜 {self.steps} 次。"
        elif n < self._target:
            msg = f"{n} 太小了，再猜！"
        else:
            msg = f"{n} 太大了，再猜！"
        return True, None, "", {seat_id: self.build_frame(seat_id, [{"urgency": "interrupt", "trust": "system", "text": msg}])}


async def main():
    srv = GameJackServer(host="127.0.0.1", port=8765, game_factory=GuessGame, protocol_version="0.4")
    await srv.start()
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
```

> **注意**：`self._seed` 和 `self._target` 只保存在服务端内部，**绝不放进 `semantic_frame`**；只有对局结束后才允许导出回放。

---

## 三、三步验收

1. **跑黑盒体检仪**（验证你拿到了 GJ 协议合格证）：
   ```bash
   python conformance/check_server.py --uri ws://127.0.0.1:8765 --players 1
   ```
2. **零改动接入通用 AI**：
   ```bash
   python ai_driver.py --mock --uri ws://127.0.0.1:8765
   # 或接本地 Ollama：
   python ai_driver.py --provider ollama --model qwen2.5:3b --uri ws://127.0.0.1:8765
   ```
3. **零改动接入盲人外壳 / 网页调试台**：
   ```bash
   python a11y_shell.py --uri ws://127.0.0.1:8765
   ```
   浏览器打开 `http://127.0.0.1:8765/` 即可看到自动渲染的表单和事件流。

---

## 四、用其他语言（Go / Rust / Node.js / Unity）接入的 5 条最小清单

只要你的 WebSocket 服务端满足这 4 件事，就能直接通过 `conformance/check_server.py`：

1. **握手 `join` / `joined`**：主版本号不匹配（如 `99.0`）返回 `{"type": "error", "error": "version_mismatch", ...}`；携带旧 `seat_token` 时踢掉旧连接并立刻推最新快照（不涨 `frame_id`）。
2. **主动推送 `semantic_frame`**：严格隔离 `self.private`，不含 `seed` / `thought`；非回合座位 `available_actions` 恒为 `[]`。
3. **回执 `action_ack` + 幂等防重**：每个 `semantic_action` 必回 `action_ack`；重复 `action_id` 只执行一次，返回原回执并附加 `"duplicate": true`；错误码严格限定为 `stale_frame`、`illegal_action`、`invalid_params`、`not_your_turn`、`seat_invalid`。
4. **观战只读（可选）**：若开放 `spectate(spectator_view="public")`，必须保证无 `god_view`、无暗牌、无 `seed`，且拒绝一切动作消息。
5. **安全默认值（Check 9）**：全知观战与暗牌落盘默认关闭（需显式开启并鉴权）；本地服务端默认仅监听回环地址；本地 WebSocket 校验 `Origin`（跨站握手拒绝，引擎不暴露升级头时用 `--skip-origin-check`）；在线座位防无凭证顶号（`seat_occupied` / `room_full`）。

### 推荐防泄密写法：单点投影 `project_frame`

严禁在各处直接拼接或序列化完整 `full_state` 往外发送。建议把所有玩家帧与观战帧收口到唯一裁剪函数 `project_frame(full_state, seat_id=None, spectator_view="public")`，从源码结构上保证暗牌不会漏出（详见 [adapter-best-practices.md 第 7 节](adapter-best-practices.md#7-服务端防泄密单点投影范式project_frame)）。

完整消息字段与约束请查阅 [SPEC.md](../SPEC.md) 和 [schemas/gamejack-0.4.schema.json](../schemas/gamejack-0.4.schema.json)。
