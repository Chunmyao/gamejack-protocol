# RFC: GameJack (GJ) v0.4 扩展 — 输入形态与通讯频道（input channels）

- **Status**: Draft（2026-12-29 LIU 提出，待评审）
- **Target Version**: `0.4`（同主版本可选扩展，不升协议号；全部为可选能力层）
- **Motivated By**: 3D 探索、多模态 AI、笔迹/音乐类游戏、开麦语音与距离/维度限制

> 核心铁律不变：协议只管协商与声明，玩法归开发者；核心层永远是语义帧，
> 扩展层是开发者自选的外设形态。不实现扩展层也能过基础一致性。

---

## 1. 背景

v0.4 的动作模型是「一帧一个离散动作」。以下游戏形态放不进去：

1. **连续输入**：移动向量、视角转动、力度——不适合枚举成离散按钮。
2. **事件流输入**：笔迹点列 `(x, y, t, pressure)`、音符事件
   `(pitch, start, duration, velocity)`、节奏打击时刻——带时间轴的事件列。
3. **视觉步进**：多模态 AI 看画面操作 3D 场景，一步一图。
4. **成品上传**：画作、音频等 asset 作品提交（现只有 `get_asset` 下发）。
5. **外设输出**：震动、力反馈、灯光——现无输出方向。
6. **通讯拓扑**：开麦语音、距离限制、维度/频道限制（死亡组、开局大厅）。

## 2. 总原则

- **分层**：核心层（语义帧 + 离散动作 + 座位隔离）不变；本 RFC 全部内容
  是可选能力层，开发者按卡带品类自选。
- **能力声明**：AI 接入时读 `capabilities`，知道面对哪种形态，不靠猜。
- **隔离声明**：视觉/上传/输出通道不受字段级 strict-isolation 控制，
  开发者必须显式声明隔离边界。
- **默认最小暴露**：感知默认黑雾，出声/行动才产生事件；身份与位置
  分开暴露，开发者决定给不给。

```json
"capabilities": {
  "input_modes": ["discrete", "continuous", "event_stream", "visual_step"],
  "asset_upload": true,
  "device_output": ["haptics"],
  "voice_channels": true,
  "isolation": "semantic_only"
}
```

`isolation` 取值：`full`（全通道保证）/ `semantic_only`（仅语义帧保证，
视觉等通道不保证）/ `none`（开发者自理）。

## 3. 连续输入

现有参数类型（数值、数组、一层扁平对象）已可表达，无需协议新增：

```json
{"action": "move", "params": {"vec": [0.7, -0.3], "look": [12.5, 0]}}
```

配合 step-gated 一步一帧。开发者定义动作名、参数语义与步长。

## 4. 事件流参数类型（协议新增）

唯一需要协议新增的参数类型：**定长元组数组 + 时间戳约定**。

```json
{"action": "submit_stroke", "params": {
  "points": [[x, y, t_ms, pressure], "..."],
  "clock": "step_relative"
}}
```

规则：

- 一帧批量提交 N 个事件，不做 N 次 `act`；`action_ack` 照常回执。
- 时间基准二选一，开发者声明：`step_relative`（相对本步开始）或
  `session_absolute`（相对会话开始）。**此约定一旦发布不可改**，
  是本 RFC 最需要想透的一处。
- 采样率、坐标系原点、单位由开发者声明，协议只管格式。
- 多轨迹（多点触控）用轨迹 ID 分组；注视/姿态关节点列同形。

## 5. 视觉步进

- 开发者决定给不给图、分辨率、频率；MCP 桥透传为 `ImageContent`
  （base64 + mimeType），通道现成。MCP 无视频流/步进约定，
  对齐规则由 GJ 定：一步一图，图与语义帧同 `frame_id`。
- 语义帧照常推，AI 两边对照；纯视觉（无语义帧）不推荐，
  隔离与状态对账无从保证。
- 声明 `visual_step` 即声明 `isolation` 至多 `semantic_only`：
  画面像素不受字段过滤控制。

## 6. Asset 上传与外设输出

- **上传**：与 `get_asset` 对称的 `put_asset`，带类型、大小上限声明；
  上传内容可能藏信息，隔离声明覆盖此通道。
- **输出**：帧内 `device_output` 字段下发震动/灯光等指令；
  输出编码可作侧信道，同样纳入隔离声明。

## 7. 通讯频道（voice channels）

视图隔离管眼睛，频道模型管耳朵。频道定义四字段：

```json
"channels": [
  {"id": "alive", "members": "alive_players", "can_speak": true,
   "heard_by": ["alive", "dead", "spectator"],
   "spatial": {"radius_m": 15}},
  {"id": "dead", "members": "dead_players", "can_speak": true,
   "heard_by": ["dead"], "hears": ["alive", "dead"]},
  {"id": "lobby", "members": "all", "active_when": "phase == lobby",
   "heard_by": ["lobby"]}
]
```

- `heard_by`：我说话谁能听见。防泄密核心，AI 开口前查此字段。
- `hears`：我能听见谁。与 `heard_by` 不对称即单向渗透
  （死亡组听活人、活人听不到死亡组），必须显式写。
- `active_when`：频道生效阶段；阶段切换时帧内通知
  「你已进入 dead 频道」。
- `spatial`：距离限制参数。半径由开发者定。

每帧给 AI 自己的视角（服务端算好，AI 不碰坐标）：

```json
"voice": {"channel": "all", "can_hear": ["p2", "p3"], "heard_by": ["p2", "p3"]}
```

全麦但距离远 = 不在名单里 = 听不见（二值）。进出可听范围给事件
（`entered_earshot` / `left_earshot`），AI 不用逐帧对比名单。

## 8. 感知黑雾

- **默认不暴露存在**：可听但不可见的区域保持黑雾，帧里不给名单、
  不给人数。沉默 = 不存在于帧中。
- **出声才产生事件**，身份由开发者决定暴露与否：

```json
{"type": "voice", "speaker": "p7", "zone": "audible_only", "text": "在的"}
{"type": "voice", "speaker": null, "zone": "audible_only", "text": "在的"}
```

- `zone` 区分 `visible` / `audible_only`：身份暴露 ≠ 位置暴露，
  知道说话者 ID 不等于掌握其位置。
- 听不清的内容不得以完整文本进帧，否则距离限制形同虚设
  （与暗牌明牌同一隔离问题）。
- 开发者可选择暴露常驻附近实体表（社交型卡带），或只给语音事件
  （潜行/推理型）。协议只定事件格式与声明，玩法归开发者。

## 9. 一致性测试（草案）

- 声明 `event_stream` 的卡带：提交元组数组，服务端按声明时钟排序处理；
  时间戳越界回 `invalid_params`。
- 频道：AI 在 dead 频道发言，alive 座位帧中不得出现该语音事件；
  单向渗透方向与声明一致。
- 黑雾：可听圈内沉默玩家不得出现在任何帧字段中；出声后仅出现
  一条语音事件，`zone` 正确。
- 视觉步进：图与语义帧 `frame_id` 一致；未声明 `visual_step` 的
  卡带不得下发图像。

## 10. 未决

- 事件流时间基准最终选择（`step_relative` vs `session_absolute`），
  及与 step-gated 超时的交互。
- `put_asset` 的大小/类型上限默认值与存储生命周期。
- 语音音频流本身走何通道（asset / 独立流），转写文本与原音频的
  隔离关系。
- 是否需要清晰度档位（clear/muffled）与方向表达——首版只做二值
  听见/听不见，真实卡带需要时再加。
