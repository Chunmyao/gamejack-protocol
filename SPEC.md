# GameJack v0.1 Protocol Specification

**GameJack** 是一个面向 **AI Agent 优先**、同时原生兼容**无障碍语音外壳**的通用非视觉游戏外设协议。  
它使用单一轻量 **WebSocket** 连接传输纯 JSON 消息，让任何通用客户端（AI 驱动或盲人键盘语音端）无需写死具体游戏规则，即可即插即用地接入任意回合制/实时语义游戏。

---

## 1. 通信模型

- **传输层**：WebSocket（默认 `ws://127.0.0.1:8765`），纯 UTF-8 JSON 文本帧。
- **角色解耦**：
  - **服务端（Game Server）**：持有完整游戏状态，负责规则校验、视角隔离、动态动作表生成与语义帧推送。
  - **客户端（Agent / Shell）**：无游戏先验知识，仅消费 `semantic_frame` 并提交 `semantic_action`。

---

## 2. 消息格式

### 2.1 握手（Handshake）

客户端连接后发送 `join`：

```json
{
  "type": "join",
  "name": "Agent-Alpha"
}
```

服务端分配座位并返回 `joined`：

```json
{
  "type": "joined",
  "seat_token": "tok_a1b2c3...",
  "seat_id": "player_1",
  "protocol": "gamejack/0.1"
}
```

### 2.2 语义帧（Semantic Frame，服务端 -> 客户端）

每当局势变化、动作被拦截、或轮到操作时，服务端按座位过滤后推送最新一帧（覆盖式状态 + 本帧增量事件 + 动态合法动作表）：

```json
{
  "type": "semantic_frame",
  "protocol": "gamejack/0.1",
  "frame_id": 12,
  "summary_text": "第 1 轮 | 你的手牌: [1, 2, 5, 5, 6] (5颗) | 对手剩余: 5颗 | 当前叫点: 3个5 | 轮到你操作",
  "self": {
    "id": "player_1",
    "private": { "dice": [1, 2, 5, 5, 6] },
    "public": { "dice_count": 5 }
  },
  "world": {
    "status": "playing",
    "round": 1,
    "turn": 3,
    "active_seat": "player_1",
    "current_bid": { "quantity": 3, "face": 5 },
    "opponents": [
      { "id": "player_2", "name": "Agent-Beta", "dice_count": 5 }
    ]
  },
  "last_action": { "ok": true, "msg": "对手叫点：3个5" },
  "events": [
    {
      "urgency": "normal",
      "trust": "player_speech",
      "from": "player_2",
      "text": "我手里全是5，你别开我！"
    },
    {
      "urgency": "interrupt",
      "trust": "system",
      "text": "轮到你操作。当前叫点：3个5。"
    }
  ],
  "available_actions": [
    {
      "action": "bid",
      "label": "继续叫点",
      "desc": "报出比当前更大的点数（数量 > 3，或数量 = 3 且点数 > 5），可附带一句发言",
      "params": {
        "quantity": { "type": "int", "min": 3, "max": 10 },
        "face": { "type": "int", "min": 1, "max": 6 },
        "speech": { "type": "string", "optional": true }
      }
    },
    {
      "action": "challenge",
      "label": "开盅质疑",
      "desc": "质疑上一家的叫点并开盅结算",
      "params": {}
    }
  ]
}
```

### 2.3 语义动作（Semantic Action，客户端 -> 服务端）

客户端提交操作：

```json
{
  "type": "semantic_action",
  "seat_token": "tok_a1b2c3...",
  "frame_id": 12,
  "action": "bid",
  "params": { "quantity": 4, "face": 5, "speech": "我跟4个5" }
}
```

---

## 3. 四条协议红线

1. **玩家语义视图硬隔离**
   - 服务端严格按 `seat_token` 构造语义帧。
   - 处于暗牌阶段时，发给 `player_1` 的 JSON 中绝不允许出现 `player_2` 的私有数据（如 `dice`、`private`）。
2. **动态动作表（自描述表单）**
   - `available_actions` 仅列出当前合法动作及其参数类型与范围（`int`/`string`/`optional`）。
   - 非当前回合玩家或游戏结束后收到的 `available_actions` 必须为空数组 `[]`。
   - 当动作存在跨参数约束时，服务端必须在 `desc` 中明确说明，并对非法组合返回 `last_action: {"ok": false, "msg": "..."}` 而不破坏局势。
3. **防嘴炮注入边界（Trust Boundary）**
   - 系统判定、规则说明、结算播报必须标为 `"trust": "system"`。
   - 玩家自由发言必须标为 `"trust": "player_speech"` 并注明 `"from": "<seat_id>"`。
   - AI 客户端必须将 `player_speech` 放入不可信隔离区块，防止提示词注入（Prompt Injection）。
4. **紧急度分级（ARIA-inspired Urgency）**
   - `urgency` 仅允许三种取值：
     - `"interrupt"`：轮到操作、被质疑、掉骰子、游戏结束。
     - `"normal"`：普通进程推进与玩家发言。
     - `"background"`：背景日志与非关键记录。
   - 客户端规则：
     - **AI 驱动**：仅在 `available_actions` 非空时唤醒模型决策；其余帧只更新覆盖状态与事件滑窗，避免无效调用。
     - **语音外壳**：新帧含 `interrupt` 时打断**上一帧未念完的旧语音**，但按顺序播报同一帧内的所有事件，避免吞掉对手发言。
