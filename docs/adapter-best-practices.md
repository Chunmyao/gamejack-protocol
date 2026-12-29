# GameJack 引擎适配器开发与避坑指南（Adapter Best Practices）

本文档沉淀自真实游戏引擎（如 Unity / Godot / Unreal）接入 GameJack 协议的实战经验，聚焦**跨引擎通用的语义提取陷阱、实时动作关卡适配与人机信息等价（Information Parity）**。

---

## 1. 空间坐标与可见性（杜绝“AI 看见人类看不见的东西”）

1. **物理碰撞中心 vs. 父节点锚点（1 格偏移陷阱）**
   - 许多 2D 引擎中，父节点 `Transform.position` 只是美术或动画枢轴，真实判定盒 `Collider2D` 往往带有局部偏移（`offset`）。
   - **错误做法**：直接读 `transform.position`，或仅在碰撞体激活时读 `collider.bounds.center`（未激活碰撞体的 `bounds.center` 在部分引擎中会退化为 `(0, 0, 0)`，导致回退坐标与相邻实体碰撞产生同格重复条目）。
   - **正确做法**：优先使用 `collider.transform.TransformPoint(collider.offset)`——无论碰撞体当前是否激活，都能拿到完全一致的真实世界坐标。
2. **主摄像机视口裁剪（屏外物体泄露）**
   - 场景中经常在镜头外预先摆放待命对象、远端锚点或装饰性物理块。
   - 必须在入帧前用主摄像机视口（`WorldToViewportPoint` ∈ `[0, 1]`）与渲染可见性（`Renderer.enabled`、透明度 `alpha > 0.05`、非零缩放、`isVisible`）过滤，并将网格边界 `[min_x..max_x, min_y..max_y]` 裁剪到当前可见区域内。
3. **子对象失活 vs. 父节点残留（打碎后幽灵目标）**
   - 引擎销毁可破坏目标时，常只对子组件/子节点调用 `SetActive(false)`，而把父节点 `Transform` 留在场景列表里。
   - 扫描目标列表时，必须验证**实际承担交互/渲染的子组件**仍然 `activeInHierarchy` 且可见，否则物体打碎后仍会残留在语义帧里误导 AI。
4. **同格重叠实体（遮挡冲突）**
   - 当地面机关、可拾取物、可推箱子、敌人、目标点或主角可能位于同一格时，单字符网格只能画一个符号。
   - **推荐做法**：按视觉遮挡优先级画主网格（动态实体优先于静态触发点），同时提供独立叠层（如 `spike_rows`、`hazard_rows`）并在实体对象上附加 `overlapped_by` 字段。

---

## 2. 实时 / 弹幕 / 动画驱动关卡适配

1. **步进模式（Step-Gated Mode）解决云端延迟**
   - 当远程 LLM 单次往返延迟（1–3 秒）大于游戏内反应窗口（0.3–0.8 秒）时，原速实时在物理上不可玩。
   - 在适配层引入可配置的步进模式（`world.is_realtime = true`、`world.step_gated = true`、`world.step_duration_ms = 250`）：
     - 等待 AI 决策期间冻结仿真时间（`Time.timeScale = 0`）；
     - 提供 `wait` 动作允许原地等待一拍；
     - 收到动作后恢复仿真推进一个时间片，结算完毕再冻结并推帧；
     - **隔离游戏原生暂停菜单**：单独维护 `_isStepFrozen` 标志，绝不覆盖游戏原生暂停菜单对 `Time.timeScale` 的控制；AI 断线或离开实时解谜态时必须立即解冻。
2. **游戏缩放时钟 vs. 墙钟**
   - 墙钟（`unscaledTime`）在冻结期间仍会增长，AI 无法用它计算周期相位。
   - 必须额外下发缩放时钟 `world.game_time_ms`（冻结时静止、每步精确递增 `step_duration_ms`）和 `world.level_time_ms`（场景重载/死亡重置时归零，用于可靠检测即死重置）。
3. **过渡期（`transition`）防空跑与免伤护盾**
   - 若某步结束时游戏正处于短暂位移锁或动画锁（`mode: "transition"`），不能简单解冻等几百毫秒后再轮询——否则游戏会在 AI 无法操作的空隙里暗中推进并结算伤害。
   - **正确做法**：在 `Update()` 中**逐帧检测**可操作状态，恢复可操作的首帧立刻复冻推帧；在步骤间隙的短暂 `transition` 中开启临时免伤保护（仅当角色原本无无敌时），并为 `transition` 帧打上 `world.stale = true` 与 `world.transition_reason`。
4. **避开极短致命窗口停帧**
   - 若某机关的致命碰撞体仅开启极短时间（如 20ms），冻结前应检查是否正处于该窗口内，若是则额外放行 30ms 让伤害判定结算干净再停帧。

---

## 3. 危险物、动画与事件语义

1. **动画语义等价（不泄内部名、不压成布尔值）**
   - 用语义阶段 `anim_phase`（`rising` / `retracting` / `charging` / `active` / `idle`）+ 归一化进度 `anim_progress (0.0..1.0)` + `world.environment_motion` 表达人眼可见的变化趋势。
2. **危险物三态与单帧抖动缓冲**
   - 严格区分 `telegraph`（预警中，附 `ms_until_active`）→ `active`（致命）→ `retracting`（已爆发消散，安全）。
   - 若逻辑计时由协程 `WaitForSeconds(T)` 驱动，不要用动画剪辑 `normalizedTime` 猜是否已爆发（剪辑长度与逻辑时长可能不一致）；应按对象实例记录游戏时钟出生时刻，并在切入 `retracting` 时预留 ~40ms 的单帧抖动缓冲。
3. **范围型危险物必须声明命中跨度**
   - 贯穿整行/整列的危险物除锚点 `(x, y)` 外，必须显式提供 `axis`、`span`（`full_row` / `full_column`）及 `affected_row` / `affected_column`，并对同格多实例按严重度去重（`active > telegraph > retracting`）。
4. **状态变化事件不要只绑在单一动作上**
   - 生命值变化、死亡/重置检测必须对所有动作（包括 `wait`）和后台 `Update()` 生效；实体数量差值对比（如“击碎/解锁”）必须限定在同一场景且保持同模式时，避免切入对话或切关时产生假事件。
5. **无剧透探索模式（Discovery Mode）**
   - 若评测目标是考察 AI 自主探索规则的能力，`rules_summary` 应仅包含**基础操作、坐标系与画面图例**，不提前剧透机关结算时机与隐藏机制；确保每步 `events` 如实反馈客观结果，让 AI 通过试错自行归纳规则。

---

## 4. 闭源 Mod、脚本驱动与 UI 菜单类游戏适配（文件 IPC 实战经验）

1. **文件 IPC 侧信道隔离（默认不落盘隐藏真相）**
   - 当游戏内 Mod 与外部 GameJack 服务端通过本地文件 IPC（如 `state.json`）通信时，如果 AI Agent 运行在同一台机器且拥有文件读取能力，将暗牌或隐藏目标直接写入 `state.json` 会形成侧信道剧透。
   - **正确做法**：Mod 默认**不向磁盘写入**任何全知字段（`omniscient_*`），仅在服务端显式启用全知观战（写入约定开关文件）时才采集并输出；开启严格隔离模式（如 `--strict-isolation`）时，服务端删除开关文件并将所有 `omniscient` 观战请求降级为 `public`。
2. **UE5 / UI 控件零遗漏自检与类名剥离**
   - 商业游戏常有数十种弹窗与菜单控件，单纯手工维护容易漏掉低频弹窗导致 AI 卡死。
   - **双层防漏**：① 离线单测校验 Mod 侧声明的全部 UI 控件类型与服务端 `UI_MODES` 100% 对齐；② 运行时在 `idle` / `waiting` 模式下扫描可见且含按钮的未映射控件并打印去重告警。
   - **严禁泄漏内部类名**：玩家帧与公开观战帧的 `world.ui` 只保留语义 `kind`、可见文本与按钮 `index`/`label`，剥离 `class_name` 等引擎内部标识。
3. **差分事件合成（补齐无文本提示的数值变化）**
   - 许多商业游戏的金币增减、血量/上限变化、精确达阈值触发失败（如“酒精度恰好等于上限即爆”）仅通过动画或音效表现，没有文字日志。
   - 服务端应在每次状态推进时对比前后快照，自动合成 `trust: "system"` 的增量事件，避免 AI 看不懂局势为何变化。
4. **异步过场、脚本回调与竞态吸收**
   - 脚本驱动的选项弹窗（如 UE5 异步事件命令）点击底层按钮控件可能只触发空回调，应优先绑定驱动该弹窗的原生命令处理器（如 `WaitChoice::HandleChoiceSelected`）。
   - 演出等待期显式提供 `wait` 动作替代客户端盲等；对话翻页（`dialogue_next`）在帧切换瞬间产生的竞态可由服务端吸收，并在过场动画期间通过 `action_ack.transitioning = true` 或 `world.stale = true` 提示客户端等待切帧，避免误连点。

---

## 5. Godot 引擎无侵入注入、进程内 WebSocket 与富样式字符网格实战经验

1. **零改动 `.pck` 的无侵入注入（`override.cfg` AutoLoad）**
   - 对于未加密 `.pck` 且未禁用 `override.cfg` 的 Godot 3.x 商业游戏，无需重打包原版 `.pck` 或依赖第三方 Hook 框架：在 `.exe` 同级目录放置 `override.cfg`，在 `[autoload]` 下注册本地 `.gd` 桥接脚本即可在游戏启动时自动挂载单例节点。
   - 卸载时删除 `override.cfg` 即可 100% 恢复原版，对游戏文件零侵入。
2. **进程内原生 `WebSocketServer` 的两个必踩坑**
   - **`pause_mode = Node.PAUSE_MODE_PROCESS`**：Godot 游戏打开暂停菜单或切场过场时通常会调用 `get_tree().paused = true`，若桥接节点沿用默认暂停策略，`_process()` 会停止轮询 `_server.poll()`，导致 WebSocket 连接假死或握手超时。必须在 `_ready()` 中强制设置 `pause_mode = Node.PAUSE_MODE_PROCESS`。
   - **避免在握手前用裸 TCP 探针探测端口**：Godot 3 的 `WebSocketServer` 在同一端口收到未发 HTTP Upgrade 的裸 TCP 探测连接时，可能短暂干扰紧随其后的真实 WebSocket 握手；自动化测试应直接带重试发起 WebSocket 连接。
3. **富样式字符网格的低 Token 表达与防剧透红线**
   - 文字解谜类游戏（如《文字游戏》）中，汉字本身同时承担地形、实体与谜面角色。应输出紧凑的 `grid_rows`（字符串数组）作为主网格，再以稀疏列表 `styled_cells` 仅标注颜色异常、旋转、打字机动态文本（`typed`）及翻页标记（`dialog_end`），避免对每个空格/白字重复序列化 JSON 对象。
   - **严守 Information Parity**：绝不读取或暴露地图脚本中的谜底规则（如 `sentence_rules` 正则表）或尚未被玩家主动翻开的提示词库（如 `murmur_data.json`）；仅输出已绘制在屏幕上的可见高亮框（如 `EffectLayer.effects_to_draw`）与已揭开的提示文本。
4. **单帧快照同步与合法动作即时推帧**
   - 玩家重连或主动 `get_state` 拉取快照时，应保持当前 `frame_id` 不自增并同步内部状态签名缓存（`_last_state_sig`），防止后台定时轮询误判状态变更而推发多余帧。
   - 收到合法 `semantic_action` 并返回 `action_ack(ok=true)` 后，应立即推送一帧最新 `semantic_frame`（而重复 `action_id` 返回 `duplicate=true` 时不推帧），确保幂等防重与客户端帧号严格对齐。

---

## 6. 全流程通关级 Information Parity 与多媒体演出实战经验

以下经验沉淀自远程 AI Agent 全章节通关商业单机（《文字遊戲：第零章》至致谢页）后的逐帧复盘：

1. **预渲染过场视频的实时时钟字幕同步（杜绝时间轴漂移）**
   - 商业游戏常在关键剧情或结局插入内嵌文字的预渲染视频（`.webm` / `.mp4`），引擎脚本本身往往不包含视频内的对白文本。
   - **错误做法**：只在视频开始时发一条“正在播放视频”，导致 AI 丢失整段结局叙事；或用外部计时器 / 帧计数推算字幕，在卡顿或切窗口后严重漂移。
   - **正确做法**：离线提取视频内屏幕文字与精确起止时间 `(t, end)`，在适配器中直接绑定引擎播放器的实时播放时钟（如 Godot `VideoPlayer.stream_position`、Unity `VideoPlayer.time`——通常也是游戏自身触发过场事件的同一时钟）：
     - 仅当 `t <= stream_position <= end` 时才将对应字幕写入 `world`（并按游戏语言配置切换简/繁/多语版本），严格保证不在画面出现前剧透；
     - 仅在字幕索引切换时触发一次 `ending_caption` 增量事件，视频结束时重置索引。
2. **内部占位符 vs. 屏幕真实字形（杜绝字符匹配误伤）**
   - 引擎网格数据常把主角存为固定占位符（如全角 `Ｍ`），但屏幕渲染字形可能随章节动态变化（如正篇显示「我」、致谢页显示「你」）。
   - 适配器输出网格时应统一转换为**当前屏幕真实可见字形**；观战端与客户端定位/高亮主角必须严格以 `self.public.position` 坐标为准，**绝不能按字符全文查找替换**（否则会把场景文字如 `ＴＥＡＭ９` 中的字母 `Ｍ` 误替换或误高亮成主角）。
3. **非文本视觉/听觉信号的零遗漏补全**
   - 全流程通关中极易遗漏但对人类极具信息量的四类通道：
     - **烘培/精灵文字**：贴在静态背景图或独立动画精灵上的字（如装备图标、拉链动画字），需通过静态层叠加或精灵扫描补齐；
     - **动态非网格实体**：脱离主瓦片网格自由移动的 NPC、巨人/Boss 抓握挣扎态，需单独输出 `moving_entities` 与状态字段；
     - **全屏演出特效**：黑屏淡入淡出（`screen_fade`）、旋涡转场（`screen_whirl`）、震屏、暗角遮罩、自动存档提示等，能帮 AI 区分“演出中”与“卡死”；
     - **音频叙事线索**：持续播放的 `bgm` 曲目名变化，以及短促一次性音效（`SE`）——对一次性 `AudioStreamPlayer` 节点可用实例 ID 去重捕获，转化为轻量事件推给 AI。
4. **过场瞬态抖动防抖与长按/聚焦态保护**
   - **过场去抖（3–4 帧）**：脚本驱动的对话翻页或事件链在切换瞬间常闪烁 1–3 帧 `event_running`，若立刻把 `mode` 切成 `cutscene`，会导致客户端误判状态或中断连贯决策；建议连续观察到 3–4 帧后再切入 `cutscene`。
   - **长按/锁定态失焦保护**：需要持续按住按键的机制（如拉住物体 `pull_lock`）在窗口失焦或引擎清空输入缓冲时可能被静默释放；适配器应持续校验引擎真实的锁定状态变量，异常解除时主动推送状态变更事件。
5. **批处理快速失败（Fail-Fast）与 Expected-vs-Actual 遥测**
   - 远程 MCP 批处理（`act_batch`）执行多步移动或交互时，一旦某一步返回 `blocked`、`no_effect` 或触发模式切换（如踩入剧情触发格、进入对话），必须**立即中止剩余步骤**并返回已执行步数与中断原因，避免在撞墙或切场后盲目吞掉后续指令。
   - 在网关或观战台记录每步动作的「预期结果（Expected） vs 实际帧变化（Actual）」对照卡片，可快速暴露 1 格碰撞偏移、换向未位移、教学锁未解除等隐蔽适配缺陷。
6. **UI 按钮/控件状态、上锁三原则与按需省略（游戏层推荐约定）**
   - 对含有菜单或弹窗按钮的适配层，建议在 `world.ui.buttons[]`（游戏层）中遵循以下三条规则，而无需将其固化进协议信封或 JSON Schema：
     1. **保留占位，显式标注锁定态**：人类在画面上可见的灰掉/带锁按钮不应直接从 `buttons[]` 过滤隐藏（否则既丢失信息对等，也会导致后续按钮下标左移、诱发误触危险选项）。应保留原位并标注 `enabled: false`，有明确原因时附可选 `lock_reason`（如 `"未解锁"`、`"金币不足"`、`"封印中"`）。
     2. **`available_actions` 只放行可用项**：仅将 `enabled: true` 的按钮列入可点击的 `click_nav` 合法范围，避免 AI 白费回合盲点不可用项。
     3. **强点显式拒绝（禁止假成功）**：若客户端仍提交了禁用/上锁按钮的下标，适配器应在服务端直接拦截并返回 `illegal_action`（v0.4 回执可附带 `feedback.outcome: "blocked"` 及简短原因），严禁转发空点击或返回 `ok: true`。
   - **其他按需可选状态（默认省略，不加空预备字段）**：
     - 仅在成立时输出的语义字段：`selected` / `checked`（选中或开关态）、`cost`（消耗前置）、`destructive: true`（不可逆危险操作，如删除存档）、`ready: false` / `ui_stable: false`（逐个弹出或过场未就绪）、`badge`（如 `"new"`）。
     - **严禁输出**：不可见/折叠控件（防剧透与噪音）、纯视觉悬停/透明度、以及底层引擎内部类名或标签。
     - **不预留空字段**（如 `extra: {}`、`reserved: null`）：JSON 与 `0.x` 兼容族天然支持按需追加可选字段，提前占位只会浪费 Token 并干扰模型判断。
   - **线索与触发门控点位（动态实时刷新、不替 AI 推理）**：
     - 一直存在的探索点位在提示前后都按物件外观正常列出，线索文本只走 `dialogue` / `events`，**不要**把“某处有黄金”之类的提示或未揭示收益写进 `spots.label`。
     - 触发/提示后才可进入的地点：画面可见但上锁时标 `enabled: false`（移出 `available_actions`）；画面隐藏/尚未出现时完全不放入 `spots`，待引擎状态解锁或显示后再实时放出。
     - 触发前可进、触发后封闭或消失的地点同理，每帧直接反映原生状态，禁止缓存旧列表或靠传送硬穿门。

---

## 7. 服务端防泄密单点投影范式（`project_frame`）

在多座位或含暗牌/隐藏信息的游戏中，把视图裁剪逻辑散落在各个发送点极易漏字段泄密。推荐借鉴 `boardgame.io` 的 `playerView` 思想，约定**唯一帧出口**：

- 权威完整状态 `full_state`（含全部座位暗牌、`seed`、内部调试字段）**严禁直接序列化发送**；
- 所有发给玩家座位与观战者的 `semantic_frame` **必须**经过同一个纯函数 `project_frame(...)` 按角色白名单裁剪；
- 配合 `conformance/check_server.py` 黑盒防泄密扫描，形成“源码结构约束 + 外部自动化体检”双保险。

```python
from copy import deepcopy
from typing import Any


def project_frame(
    full_state: dict[str, Any],
    *,
    seat_id: str | None = None,
    spectator_view: str = "public",
    allow_omniscient: bool = False,
) -> dict[str, Any]:
    """Build a sanitized semantic_frame for a player seat or spectator.

    Never serialize `full_state` directly to WebSocket clients.
    """
    is_omniscient = (
        seat_id is None and spectator_view == "omniscient" and allow_omniscient
    )

    frame: dict[str, Any] = {
        "type": "semantic_frame",
        "protocol": "0.4",
        "frame_id": full_state["frame_id"],
        "world": deepcopy(full_state["public_world"]),
        "events": [
            deepcopy(ev)
            for ev in full_state.get("events", [])
            if is_omniscient or ev.get("visibility", "public") == "public" or ev.get("to") == seat_id
        ],
    }

    if seat_id is not None:
        seat = full_state["seats"][seat_id]
        frame["self"] = {
            "id": seat_id,
            "public": deepcopy(seat.get("public", {})),
            "private": deepcopy(seat.get("private", {})),
        }
        frame["available_actions"] = (
            deepcopy(seat.get("available_actions", []))
            if full_state.get("active_seat") == seat_id
            else []
        )
    elif is_omniscient:
        # 仅在显式授权全知观战时才暴露全部座位私有状态；严禁混入玩家帧。
        frame["self"] = {"id": "spectator", "public": {}, "private": {}}
        frame["world"]["players"] = {
            sid: {
                "public": deepcopy(s.get("public", {})),
                "private": deepcopy(s.get("private", {})),
            }
            for sid, s in full_state["seats"].items()
        }
        frame["available_actions"] = []
    else:
        # 默认 public 观战：清空所有座位私有暗牌，只读无动作。
        frame["self"] = {"id": "spectator", "public": {}, "private": {}}
        frame["available_actions"] = []

    return frame
```

- **白名单优先**：公开桌面数据显式放入 `full_state["public_world"]`，而不是先拷贝整个 `full_state` 再 `pop()` 删敏感字段（`pop()` 容易漏掉新增字段）。
- **默认降级**：未显式开启 `allow_omniscient=True` 时，即使客户端请求 `spectator_view="omniscient"`，也会安全落入 `public` 分支。
- **赛后才放 `seed`**：`seed` 与完整全知日志仅在局终归档/回放导出时提供，局中任何 `project_frame` 输出均不得包含。

---

## 8. 商业桌面引擎 Mod 实机验证清单（v0.4 经验沉淀）

来自 *Stardew Valley* 1.6（`stardew-gj-mod`，SMAPI 4.x）实机验收的 3 条可复用经验：

1. **`grid_diff` 压缩与静态元数据去重**：
   - 在 `17×13` 局部瓦片窗口中，单格锄地/浇水可将网格载荷本身压缩约 **84%**（实测 `grid_diff_len=1` 且与 `get_state(full_grid=true)` **100%** 一致）。
   - 但若每帧重复下发 `grid_legend`、`warps` 与冗长 `available_actions.desc`，整帧体积仍被静态元数据主导（实测 `3187B / 3404B`，约 `93.6%`）。建议将静态图例放在 `joined` 中一次性下发，或仅在切换地图时附带。
2. **失焦暂停与鼠标解耦**：
   - 桌面游戏默认往往会在切到终端或 Agent 窗口时暂停游戏循环（如星露谷需在 `GameLaunched` / `SaveLoaded` 设 `Game1.options.pauseWhenOutOfFocus = false`），否则动画与动作结算屏障无法推进。
   - 挥工具、放置等依赖指向的动作需在触发前显式写入逻辑目标坐标（如星露谷 `lastClick`），避免受真实鼠标指针位置干扰；升级版蓄力工具需在 `canReleaseTool` 时主动释放为单击语义。
   - 网格语义应区分“普通可走地”（`.`）与“可耕作泥土”（`d`），避免通用 Agent 在草坪/台阶上反复无效挥锄。
3. **结算顺序、重连帧号保真与活跃占座防顶号**：
   - Action Settle Barrier 结算完成后，应**先发送携带 `settled_frame_id` 的 `action_ack`**，再广播对应的 `semantic_frame`，避免客户端与黑盒体检仪误读乱序消息。
   - 有效 `seat_token` 重连补发全量快照时，**不得递增 `frame_id`**，确保断线前后帧号严格一致。
   - 活跃连接占座期间，必须拒绝未携带有效 `seat_token` 的新 `join`（返回 `error: "seat_taken"`）；仅在原连接断开后允许新入座并轮换 `seat_token`。

