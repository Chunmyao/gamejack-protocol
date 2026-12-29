# RFC: GameJack (GJ) v0.4 扩展 — 错误恢复模式声明（error_recovery）

- **Status**: Final（2026-12-29 定稿，已在 `pukey-goddess-gj-mod` 与参考服务端 `server.py --error-recovery` 落地）
- **Target Version**: `0.4`（同主版本向后兼容可选扩展，不升级协议号）
- **Motivated By**: 与 Game2AgentProtocol (GAP) 对比；非法动作处理方式之争

> 核心铁律不变：协议只管跨实现必须一致的语义，策略归开发者；同主版本下新增字段一律可选、可安全忽略。

---

## 1. 背景

AI 提交非法动作（不在 `available_actions` 内、参数类型错误）时，现有实现有两种处理方式：

1. **直接停**：GJ 现状。桥校验失败即停（`stopped_reason=mode_changed/invalid_move`），AI 需再 `get_state` 看合法表，多一轮往返。
2. **回合法列表**：GAP 做法。错误回执带当前合法动作，AI 当场自纠。

两种各有适用场景：回列表拉平接口容错差距，弱模型不因一次幻觉出局；直接停保留容错作为实力的一部分，适合竞技/排行榜。**不应由协议一刀切，应由开发者声明。**

---

## 2. 提案：`joined.capabilities.error_recovery`

游戏服务端在握手响应 `joined` 中一次性声明能力（可选字段，对局中途不切换，防止规则漂移）：

```json
{
  "type": "joined",
  "protocol": "0.4",
  "seat_id": "player",
  "seat_token": "tok_xxx",
  "capabilities": {
    "error_recovery": "legal_list"
  }
}
```

取值：

| 值 | 语义 | 适用 |
| :--- | :--- | :--- |
| `legal_list` | `illegal_action` / `invalid_params` 失败回执附带当前 `available_actions` 全表 | 休闲卡带、弱模型友好 |
| `stop` | 非法动作即停，不附合法表；桥接层 `act_batch` 立即中止并报告已执行步数 | 竞技、排行榜 |
| `silent` | 只回错误码，不附合法表 | 硬核模式，AI 自记动作表 |

### 2.1 分层约定

- **WebSocket 协议层（`action_ack`）**：
  - 沿用 v0.4 `SPEC.md` 错误码字段名 `error`（`illegal_action` / `invalid_params` 等）。
  - `legal_list` 模式下，失败 `action_ack` 附带 `available_actions`，其内容必须与当前帧一致，不得包含该座位不可见的动作（座位视图硬隔离不破）。
  - `stop` / `silent` 模式下，失败 `action_ack` 不附带 `available_actions`。
- **MCP 桥接层（`act_batch`）**：
  - 无论哪种模式，`act_batch` 因非法动作中止时都返回已执行步数（`executed`）与停止原因（`stopped_reason`），便于对账。
  - `legal_list` 模式下，桥接层将 `action_ack.available_actions` 透传给 AI 当场自纠；`stop` 模式下非法即停。

### 2.2 向后兼容

- 既有 v0.4 服务端未声明 `capabilities.error_recovery` 时，不强制要求其失败回执携带 `available_actions`；客户端应以回执中是否实际存在 `available_actions` 为准，避免破坏旧服务端。
- 旧客户端忽略 `joined.capabilities` 与 `action_ack.available_actions` 即可正常运行。

---

## 3. 一致性测试（草案）

- 声明 `error_recovery: "legal_list"`：提交不在表内的动作名 → `action_ack` 含 `ok: false`、`error: "illegal_action"` 及当前座位 `available_actions`（与当前帧一致）。
- 声明 `error_recovery: "stop"`：`act_batch` 第 `k` 步非法 → 回执 `executed = k - 1`，后续步骤不执行，且 `action_ack` 不含 `available_actions`。
- 声明 `error_recovery: "silent"`：提交非法动作 → `action_ack` 仅含 `ok: false`、`error`（及可选 `detail`），不含 `available_actions`。
- 未声明 `capabilities.error_recovery`：沿用既有 v0.4 行为，不触发一致性报错。

---

## 4. 实测结论（2026-12-29，pukey-goddess-gj-mod `f4dc655`）

先在项目落地试跑、再用实测反哺协议，结论如下：

- **拒单回执闭环已验证**：真实引擎下故意提交不存在的动作与越界参数，
  `illegal_action` / `invalid_params` 回执均附带当前座位
  `available_actions`，`action_accepted=false`，离线测试 10/10。
- **MCP 桥必须透传 `capabilities`**：初版桥只透传 `rules_summary`，
  走 MCP 接入的 AI 读不到握手声明，声明打折。已补：桥缓存
  `joined.capabilities` 并在 `gamejack_join` 返回体透出（与
  `rules_summary` 同写法）。凡握手声明类字段，桥接层一律透传，
  不得只透传子集。
- **`stale_frame` 待确认项定案（分层）**：MCP 桥自动用当前最新
  `frame_id` 填包，天然不触发 `stale_frame`（实测带过期 frame_id
  提交未被拒、动作直接生效），MCP 路径无需处理。`stale_frame`
  只存在于直连 WebSocket 的客户端（如 `builtin_ai_driver.py`、
  自研 Bot）：`legal_list` 模式下其失败回执**可选**附最新帧
  `available_actions` 与最新 `frame_id`，省一次 `get_state` 往返；
  不附也不算违规。
