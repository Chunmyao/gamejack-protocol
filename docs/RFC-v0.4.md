# RFC: GameJack (GJ) v0.4 Protocol Extensions

- **Status**: Promoted to `SPEC.md` v0.4 (`schemas/gamejack-0.4.schema.json`)
- **Target Version**: `0.4`（严格向后兼容 `0.2` / `0.3` 同主版本族）
- **Motivated By**: 《文字遊戲：第零章》（Godot 3.3.2）、《酒鬼女神的酒诡》（UE5）、《斗地主 / 德州扑克》及商业单机 Mod 实测反馈

> **核心铁律不变**：协议只管跨实现必须一致的语义，策略与部署不进规范；同主版本下，新增字段与消息类型一律可选、可安全忽略。

> **当前参考实现落地情况**：
> - `pukey-goddess-gj-mod` (`protocol: "0.4"`, 8/8 离线测试通过)：已落地 `action_ack.settled_frame_id`、`action_ack.feedback` 及 `get_asset` 标准 `asset_not_found` 占位响应；无 2D 网格（不适用 `grid_diff`）。
> - `wordgame-gj-mod` (`protocol: "0.3"`) + `mcp_bridge.py`：已落地 Settle 窗口（通过 `events` 表达反馈）与桥接层本地 `world.grid_diff` 压缩；`asset_ref` 尚未接入。

---

## 1. 背景与实测痛点

在 v0.3 真实远程 AI 通关测试（MCP Streamable HTTP + 商业单机 Mod）中，暴露出三类高频共性需求：

1. **非文本视觉要素的“按需感知”**：部分关卡存在纯图像谜题、特殊精灵动画（如拉链头盔、发光道具、手绘地图、拼图或象形图案）。v0.3 只能在 `world` 中用文字标签描述，无法在不破坏“纯语义低 Token”的前提下按需提供受控多模态素材。
2. **动作级即时反馈缺失（Action Feedback）**：`action_ack` 目前仅表达“服务端是否受理该动作”（`ok: true/false`），但受理后是否真正产生效果（例如转身 vs. 移动、撞墙未移动、删字/拉字目标不可交互、进入演出）只能靠客户端自行比对前后两帧去猜，容易在批处理（`act_batch`）中产生误判或滞后一拍。
3. **高密度网格游戏的 Token 膨胀**：32×18 汉字网格或大型战棋地图，每步往往只变化 2~10 个格子，全量重发导致远程 Agent 60%~80% 的上下文被静态地图重复占据。

---

## 2. 提案一：受控多模态附件（`asset_ref` / `get_asset`）

### 2.1 设计原则

- **声明与传输分离**：`semantic_frame` 中永远不内联 Base64 图像或音频字节，只携带轻量级引用 `asset_ref`（含强制 `alt` 文本描述，保证纯文本 Agent 与读屏外壳零降级）。
- **严格信息平权**：服务端只能引用当前屏幕上**对人类玩家可见**的素材（禁止暴露隐藏贴图或未解锁过场）。
- **按需拉取**：具备多模态能力的客户端可主动发送 `get_asset` 请求；不认识该消息的服务端返回标准 `unknown_type` 错误，客户端安全退回 `alt` 文本。

### 2.2 `semantic_frame` 中的 `assets` 引用（可选）

游戏层可在 `world.assets`（或任意实体字段的 `asset_ref`）中声明当前可见的非文本素材引用：

```json
{
  "world": {
    "assets": [
      {
        "asset_id": "sprite:helmet_zip_01",
        "kind": "image",
        "mime": "image/png",
        "alt": "四目頭盔拉鏈拉開的動畫精靈，位於座標 (18, 9)",
        "bounds": {"x": 18, "y": 9, "w": 1, "h": 1},
        "cacheable": true
      }
    ]
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `asset_id` | `string` | 是 | 会话内唯一标识符，供 `get_asset` 拉取及客户端去重缓存 |
| `kind` | `"image" \| "audio" \| "svg"` | 是 | 素材模态类别 |
| `mime` | `string` | 是 | 标准 MIME 类型（如 `image/png`、`image/webp`、`image/svg+xml`） |
| `alt` | `string` | 是 | 面向纯文本 AI 与视障用户的客观视觉/听觉描述（禁止剧透） |
| `bounds` | `object` | 否 | 在当前语义网格或归一化坐标系中的位置 |
| `cacheable` | `boolean` | 否 | 相同 `asset_id` 在本会话中内容不变，允许客户端缓存（默认 `true`） |

### 2.3 按需拉取消息（`get_asset` / `asset_data`）

客户端请求：

```json
{
  "type": "get_asset",
  "seat_token": "tok_xxx",
  "asset_id": "sprite:helmet_zip_01",
  "max_bytes": 131072
}
```

服务端响应：

```json
{
  "type": "asset_data",
  "asset_id": "sprite:helmet_zip_01",
  "mime": "image/png",
  "encoding": "base64",
  "data": "iVBORw0KGgoAAAANS...",
  "sha256": "..."
}
```

- 服务端可基于安全/带宽策略拒绝过大或已不可见的 `asset_id`，返回标准 `error`（`asset_not_visible` / `asset_too_large` / `asset_not_found`）。

---

## 3. 提案二：标准化动作回执反馈（`action_ack.feedback`）与结算屏障

### 3.1 问题

在实时引擎 Mod（Godot / Unity / UE）中，输入注入后往往需要数帧才能完成位移、冷却、动画或事件触发。若服务端在收到 `semantic_action` 当帧立即推回旧帧，客户端会出现“滞后一拍”和批处理误判。

### 3.2 `action_ack` 扩展字段（均可选）

```json
{
  "type": "action_ack",
  "action_id": "act_9f2a1c",
  "ok": true,
  "transitioning": false,
  "settled_frame_id": 1325,
  "feedback": {
    "outcome": "blocked",
    "reason": "wall_or_obstacle",
    "summary": "面前為「牆」，無法前進"
  }
}
```

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `settled_frame_id` | `integer` | 与本次动作结算结果严格对应的 `semantic_frame.frame_id`（客户端可直接等待该帧到达） |
| `feedback.outcome` | `string` | 标准枚举：`applied`（生效）、`turned`（仅转向）、`blocked`（受阻未移动）、`no_effect`（合法但无效果，如对不可删文字挥剑）、`triggered_cutscene`（进入演出） |
| `feedback.reason` | `string` | 机器可读短因码（游戏层自定义，如 `not_deletable`、`not_pullable`、`cooldown`） |
| `feedback.summary` | `string` | 简短人类/读屏可读反馈 |

### 3.3 Action Settle Barrier 推荐行为（Adapter 指南）

当适配器向引擎注入动作后，推荐启用**结算屏障**：
1. 在动作未结算前抑制周期性心跳推送，避免把半途中间帧误发给等待结果帧的客户端。
2. 等待输入释放、冷却/位移结束，且连续 2 帧处于非 `stale` 态（或达到安全上限超时 / 进入长 `cutscene`）后，再推送最新 `semantic_frame`。

---

## 4. 提案三：增量网格协议约定（`world.grid_diff`）

### 4.1 语义约定

对于提供字符/瓦片网格的游戏（如 `world.grid_rows` 或 `world.grid`），桥接层（如 MCP Bridge）或原生服务端可在连续帧满足以下条件时，发送增量补丁替代全量网格：

- `map_name`、`viewport` 与 `grid_size` 均未变化；
- 变化格子数不超过阈值（建议 `<= 64` 或不超过总格数的 15%）；
- 客户端未显式请求全量快照。

```json
{
  "world": {
    "map_name": "push_tutorial",
    "viewport": {"x": 0, "y": 0, "width": 32, "height": 18},
    "grid_diff_base_frame": 1322,
    "grid_diff": [
      {"x": 12, "y": 12, "c": "＿"},
      {"x": 13, "y": 12, "c": "Ｍ"}
    ]
  }
}
```

- 坐标 `(x, y)` 必须与 `self.public.position` 及 `styled_cells` 使用同一世界坐标系。
- `get_state` 新增可选布尔参数 `full_grid: true`，供客户端或 Agent 在任何时刻强制拉取完整 `grid_rows` 重新对齐基准。

---

## 5. 向后兼容性与迁移路径

| 参与方 | v0.3 客户端连 v0.4 服务端 | v0.4 客户端连 v0.3 服务端 |
| :--- | :--- | :--- |
| `world.assets` | 静默忽略，仅消费已有文本/网格字段 | 无该字段，不调用 `get_asset` |
| `action_ack.feedback` | 静默忽略，继续按 `ok` 与 `semantic_frame` 判断 | 无该字段，回退至前后帧差分判断 |
| `world.grid_diff` | 仅当客户端在 `join` 中显式声明支持或由 MCP Bridge 侧本地差分生成时启用，**绝不破坏旧 WS 客户端** | MCP Bridge 侧可无缝对任意 v0.3 服务端做本地 `grid_diff` 压缩 |
