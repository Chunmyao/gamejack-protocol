# RFC: GameJack (GJ) v0.5 — 错误恢复模式声明（error_recovery）

- **Status**: Draft（2026-12-29 LIU 提出，待评审）
- **Target Version**: `0.5`（向后兼容，新增可选字段）
- **Motivated By**: 与 Game2AgentProtocol (GAP) 对比；非法动作处理方式之争

> 核心铁律不变：协议只管跨实现必须一致的语义，策略归开发者；新增字段可选、可安全忽略。

---

## 1. 背景

AI 提交非法动作（不在 `available_actions` 内、参数类型错误）时，现有实现两种处理：

1. **直接停**：GJ 现状。桥校验失败即停（`stopped_reason=mode_changed/invalid_move`），AI 需再 `get_state` 看合法表，多一轮往返。
2. **回合法列表**：GAP 做法。错误回执带当前合法动作，AI 当场自纠。

两种各有适用场景：回列表拉平接口容错差距，弱模型不因一次幻觉出局；直接停保留容错作为实力的一部分，适合竞技/排行榜。**不应由协议一刀切，应由开发者声明。**

## 2. 提案：`error_recovery` 能力声明

游戏在握手/帧中声明：

```json
"capabilities": {
  "error_recovery": "legal_list"
}
```

取值：

| 值 | 语义 | 适用 |
|---|---|---|
| `legal_list`（默认） | `illegal_action` / `invalid_params` 回执带当前 `available_actions` 全表 | 休闲卡带、弱模型友好 |
| `stop` | 非法动作即停，`act_batch` 中止并报告已执行步数 | 竞技、排行榜 |
| `silent` | 只回错误码，不回列表 | 硬核模式，AI 自记动作表 |

规则：

- AI 接入时读声明，知道容错规则，不用猜。
- 未声明时按 `legal_list` 处理（向后兼容：旧客户端忽略未知字段）。
- `act_batch` 中止时，无论哪种模式，回执都带已执行步数（`executed`）与停止原因，便于对账。
- `legal_list` 模式下回执的 `available_actions` 与当前帧一致，不得包含该座位不可见的动作（隔离不破）。

## 3. 一致性测试（草案）

- 提交不在表内的动作名 → 回执含 `error_code=illegal_action`；`legal_list` 模式下含 `available_actions` 且与帧内一致。
- `stop` 模式下 `act_batch` 第 k 步非法 → 回执 `executed=k-1`，后续步骤不执行。
- `silent` 模式下回执不含 `available_actions`。

## 4. 未决

- 声明位置：握手响应 vs 每帧 `capabilities`（倾向握手一次，帧内可覆盖）。
- 是否允许对局中途切换模式（倾向不允许，防规则漂移）。
