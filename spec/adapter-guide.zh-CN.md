[English](adapter-guide.md) | 简体中文

# GameJack v1.0 引擎适配器开发与避坑指南

本文档沉淀自真实游戏引擎（Unity、Godot、Unreal、SMAPI）接入 **GameJack v1.0** 的实战经验。下文所有品类字段均放在开放的 `state` 对象（或 `events[].data`）中，不进入核心协议信封。

---

## 1. 空间坐标与可见性（杜绝“AI 看见人类看不见的东西”）

1. **物理碰撞中心 vs. 父节点锚点（1 格偏移陷阱）**
   - 许多 2D 引擎中，父节点 `Transform.position` 只是美术或动画枢轴，真实判定盒 `Collider2D` 往往带有局部偏移（`offset`）。
   - **错误做法**：直接读 `transform.position`，或仅在碰撞体激活时读 `collider.bounds.center`（未激活碰撞体可能退化为 `(0, 0, 0)`，导致与相邻实体错误重合）。
   - **正确做法**：优先使用 `collider.transform.TransformPoint(collider.offset)`——无论碰撞体是否激活，都能拿到真实世界中心。
2. **主摄像机视口裁剪（屏外物体泄露）**
   - 场景中常在镜头外摆放待命对象、远端锚点或装饰块。
   - 入帧前用主摄像机视口（`WorldToViewportPoint` ∈ `[0, 1]`）与渲染可见性（`Renderer.enabled`、`alpha > 0.05`、非零缩放、`isVisible`）过滤，并将网格边界 `[min_x..max_x, min_y..max_y]` 裁剪到可见区域内。
3. **子对象失活 vs. 父节点残留（打碎后幽灵目标）**
   - 引擎销毁可破坏目标时，常只对子组件调用 `SetActive(false)` 而保留父节点。
   - 输出 `state` 前必须确认实际承担交互/渲染的子组件仍处于激活且可见状态。
4. **同格重叠实体（遮挡冲突）**
   - 当地面机关、可拾取物、箱子、敌人、目标点与主角位于同一格时，单字符网格只能画一个符号。
   - **推荐做法**：按视觉遮挡优先级画主网格（动态实体优先于静态触发点），同时提供独立叠层（如 `state.spike_rows`、`state.hazard_rows`）并在实体对象上附 `overlapped_by`。

---

## 2. 实时 / 弹幕 / 动画驱动关卡适配

1. **步进模式（Step-Gated Mode）解决云端延迟**
   - 当远程 LLM 单次往返延迟（1–3 秒）大于游戏内反应窗口（0.3–0.8 秒）时，原速实时在物理上不可玩。
   - 在 `state` 中声明可选步进元数据（`state.is_realtime = true`、`state.step_gated = true`、`state.step_duration_ms = 250`）：
     - 等待动作期间冻结仿真时间（`Time.timeScale = 0`）；
     - 在 `actions` 中提供 `wait` 动作允许原地等待一拍；
     - 收到动作后恢复仿真推进一个时间片，结算完毕再冻结并推下一帧 `frame`；
     - 单独维护 `_isStepFrozen` 标志，绝不覆盖游戏原生暂停菜单；断线或离开解谜态时立即解冻。
2. **游戏缩放时钟 vs. 墙钟**
   - 墙钟在冻结期间仍会增长，无法用于计算周期相位。
   - 在 `state` 中下发缩放时钟 `state.game_time_ms`（冻结时静止、每步递增 `step_duration_ms`）和 `state.level_time_ms`（重载/死亡时归零，便于检测即死重置）。
3. **过渡期（`transition`）防空跑与免伤护盾**
   - 若某步结束时游戏处于短暂位移锁或动画锁（`phase: "transition"`），不要盲睡后再轮询——否则机关会在不可操作空隙里暗中推进。
   - **正确做法**：每帧检测可操作状态，恢复首帧立刻复冻推帧；仅在角色原本无无敌时开启短暂保护，并为过渡帧打上 `state.stale = true` 与 `state.transition_reason`。
4. **避开极短致命窗口停帧**
   - 若某机关致命碰撞体仅开启极短时间（如 20 ms），冻结前额外放行 ~30 ms 让伤害结算干净再停帧。

---

## 3. 危险物、动画与事件语义

1. **动画语义等价（不泄内部名）**
   - 用语义阶段 `anim_phase`（`rising` / `retracting` / `charging` / `active` / `idle`）、归一化进度 `anim_progress`（`0.0..1.0`）和 `state.environment_motion` 表达可见变化趋势。
2. **危险物三态与单帧抖动缓冲**
   - 严格区分 `telegraph`（预警中，附 `ms_until_active`）、`active`（致命）、`retracting`（已爆发消散，安全）。
   - 对协程定时（`WaitForSeconds(T)`）机关，按实例记录游戏时钟出生时刻而非猜测剪辑 `normalizedTime`，并在 `retracting` 切换处保留 ~40 ms 抖动缓冲。
3. **范围型危险物显式声明命中跨度**
   - 贯穿整行/整列的危险物除锚点外，提供 `axis`、`span`（`full_row` / `full_column`）及 `affected_row` / `affected_column`，同格多实例按严重度去重（`active > telegraph > retracting`）。
4. **跨动作差分事件**
   - 生命值变化、死亡/重置检测需覆盖所有动作（含 `wait`）和后台更新；实体数量差值限定在同一场景与同 `phase` 下，避免切场误报。
5. **无剧透探索模式**
   - 若考察 AI 自主归纳规则的能力，`joined.rules` 仅保留基础操作、坐标系与画面图例，不剧透隐藏机制，靠客观 `events` 反馈让 AI 试错总结。

---

## 4. 闭源 Mod、脚本驱动与 UI 菜单类游戏（文件 IPC）

1. **文件 IPC 侧信道隔离**
   - 当游戏内 Mod 与外部 GameJack 服务端通过本地文件（如 `state.json`）通信时，将隐藏真相直接落盘会向拥有读盘权限的本地 Agent 泄密。
   - **正确做法**：默认**不向磁盘写入** `omniscient_*` 字段，仅在服务端显式启用开关文件时才采集输出；严格隔离模式下移除开关并将 `omniscient` 请求降级为 `public`。
2. **UI 映射完整性与类名剥离**
   - 离线测试校验全部已声明 UI 控件类型均有映射；运行时对含按钮的未映射可见控件打印去重告警。
   - 玩家帧与公开观战帧的 `state.ui` **MUST NOT** 泄露引擎类名或内部 ID，仅保留语义 `kind`、可见文本与按钮 `index`/`label`。
3. **差分事件合成**
   - 当金币、血量、上限或阈值失败仅通过动画/音效呈现而无文字日志时，对比前后快照合成 `trust: "system"` 增量事件。
4. **异步过场与脚本回调**
   - 脚本驱动的弹窗优先绑定原生命令处理器（如 `WaitChoice::HandleChoiceSelected`）；过场等待期提供显式 `wait` 动作，吸收 `dialogue_next` 切帧竞态，并通过 `state.stale = true` 或简短 `ack.message` 提示等待。

---

## 5. Godot 无侵入注入、进程内 WebSocket 与富样式字符网格

1. **零改动 `.pck` 注入（`override.cfg` AutoLoad）**
   - 对未加密且允许 `override.cfg` 的 Godot 3.x 游戏，在 `.exe` 同级放置 `override.cfg` 并注册本地 `.gd` 脚本即可挂载单例；删除文件即完全复原。
2. **进程内 `WebSocketServer` 的两个常见坑**
   - 在 `_ready()` 中设置 `pause_mode = Node.PAUSE_MODE_PROCESS`，避免暂停菜单停掉 `_server.poll()`。
   - 避免握手前用裸 TCP 探针探测端口，应直接带重试发起 WebSocket 连接。
3. **低 Token 富样式字符网格**
   - 输出紧凑 `state.grid_rows`（字符串数组）+ 稀疏 `state.styled_cells`（颜色、旋转、打字机动态文本 `typed`、翻页标记 `dialog_end`），避免逐格重复序列化 JSON 对象。
   - 不暴露未揭开的谜底规则或未翻开的提示词库，仅输出屏幕已渲染内容。
4. **快照同步与即时推帧**
   - `sync` 或令牌重连时保持 `seq` 不递增并同步内部状态签名缓存（`_last_state_sig`），防止后台轮询误推多余帧。
   - 合法 `action` 执行后先发 `ack`（`ok: true`），再立即广播最新 `frame`；重复 `id`（`duplicate: true`）**MUST NOT** 推帧。

---

## 6. 全流程通关级信息等价与多媒体演出

1. **预渲染过场视频实时时钟字幕同步**
   - 离线提取视频内文字与精确起止时间 `(t, end)`，绑定引擎实时播放时钟（如 `VideoPlayer.stream_position` / `VideoPlayer.time`）。
   - 仅当 `t <= position <= end` 时写入 `state`（防提前剧透），仅在字幕索引切换时发一次增量事件。
2. **内部占位符 vs. 屏幕真实字形**
   - 输出网格时将主角占位符（如全角 `Ｍ`）转换为屏幕真实渲染字形；定位主角必须依据 `self.public.position`，严禁全局字符查找替换。
3. **四类易漏非文本信号**
   - 背景图或动画精灵上的烘培文字；
   - 脱离主网格的自由移动实体（`state.moving_entities`）；
   - 全屏转场特效（`screen_fade`、`screen_whirl`、震屏、自动存档提示）；
   - 音频叙事线索（BGM 切换与去重后的一次性音效）。
4. **过场去抖与长按锁定保护**
   - 连续观察 3–4 帧 `event_running` 后再切 `phase: "cutscene"`；持续校验长按/拉取锁定状态，失焦意外释放时主动发事件通知。
5. **批处理快速失败与对照遥测**
   - 若客户端或 MCP 包装层提供多步批处理，遇到 `blocked`、`no_effect` 或 `phase` 变更时应立即中止并返回最新 `frame`；记录“预期 vs. 实际”差异便于排查偏移缺陷。
6. **UI 按钮上锁三原则与按需省略**
   - 画面可见的灰掉/带锁按钮在 `state.ui.buttons[]` 中保留原位并标 `enabled: false`（可附 `lock_reason`），防止后续下标左移。
   - `actions` 只放行 `enabled: true` 的按钮。
   - 强点禁用按钮时返回 `ack.code = "illegal_action"` 与简短 `ack.message`，禁止假成功（`ok: true`）。
   - `selected`、`checked`、`cost`、`destructive`、`ready`、`badge` 等字段仅在成立时输出，不预留空占位字段；不暴露隐藏控件；线索门控点位不提前剧透未揭示收益。

---

## 7. 服务端防泄密单点投影范式（`project_frame`）

权威完整状态 `full_state`（全部暗牌、`seed`、调试字段）**MUST NOT** 直接序列化发送；所有玩家帧与观战帧统一经过纯白名单函数 `project_frame(...)`，并配合 `gj check` 黑盒扫描：

```python
from copy import deepcopy
from typing import Any


def _sanitize_event(ev: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"text": ev["text"]}
    if "urgency" in ev and ev["urgency"] != "normal":
        out["urgency"] = ev["urgency"]
    if ev.get("trust") == "player":
        out["trust"] = "player"
        out["from"] = ev["from"]
    if isinstance(ev.get("data"), dict):
        out["data"] = deepcopy(ev["data"])
    return out


def project_frame(
    full_state: dict[str, Any],
    *,
    role: str = "player",
    seat: str | None = None,
    view: str = "public",
    allow_omniscient: bool = False,
) -> dict[str, Any]:
    """Build a sanitized v1.0 frame for a player seat or spectator.

    Never serialize `full_state` directly to WebSocket clients.
    """
    is_spectator = role == "spectator"
    is_omniscient = is_spectator and view == "omniscient" and allow_omniscient
    is_seat_spectator = is_spectator and view == "seat" and seat in full_state["seats"]

    safe_state = deepcopy(full_state["public_state"])
    safe_state.pop("seed", None)
    safe_state.pop("thought", None)

    frame: dict[str, Any] = {
        "type": "frame",
        "seq": full_state["seq"],
        "state": safe_state,
    }

    phase = full_state.get("phase", "playing")
    if phase != "playing":
        frame["phase"] = phase

    events = [
        _sanitize_event(ev)
        for ev in full_state.get("events", [])
        if is_omniscient
        or ev.get("visibility", "public") == "public"
        or ((not is_spectator or is_seat_spectator) and seat is not None and ev.get("to") == seat)
    ]
    if events:
        frame["events"] = events

    if not is_spectator and seat is not None:
        sdata = full_state["seats"][seat]
        priv = deepcopy(sdata.get("private", {}))
        pub = deepcopy(sdata.get("public", {}))
        if priv or pub:
            self_obj: dict[str, Any] = {"seat": seat}
            if priv:
                self_obj["private"] = priv
            if pub:
                self_obj["public"] = pub
            frame["self"] = self_obj
        frame["actions"] = (
            deepcopy(sdata.get("actions", []))
            if full_state.get("active_seat") == seat and phase == "playing"
            else []
        )
    elif is_seat_spectator and seat is not None:
        sdata = full_state["seats"][seat]
        frame["role"] = "spectator"
        frame["view"] = "seat"
        frame["self"] = {
            "seat": seat,
            "private": deepcopy(sdata.get("private", {})),
            "public": deepcopy(sdata.get("public", {})),
        }
        frame["actions"] = []
    elif is_omniscient:
        frame["role"] = "spectator"
        frame["view"] = "omniscient"
        frame["state"]["players"] = {
            sid: {
                "public": deepcopy(s.get("public", {})),
                "private": deepcopy(s.get("private", {})),
            }
            for sid, s in full_state["seats"].items()
        }
        frame["actions"] = []
    else:
        frame["role"] = "spectator"
        frame["view"] = "public"
        frame["actions"] = []

    return frame
```

- **白名单优先**：仅将公开桌面数据放入 `full_state["public_state"]`，避免先拷贝再 `pop()` 漏删敏感字段。
- **默认降级**：`allow_omniscient=False` 时，请求 `view="omniscient"` 也会安全落入 `public` 分支。
- **赛后才放 `seed`**：`seed` 与完整日志仅通过可选 `GET /replay` 在终局后导出，局中 `frame` **MUST NOT** 包含。

---

## 8. 商业桌面引擎 Mod 实机验证清单

源自 *Stardew Valley* 1.6（SMAPI 4.x）实机验收经验：

1. **增量网格与静态元数据去重**：
   - 局部 `17×13` 窗口中单格变更可将网格本身压缩约 84%；避免每帧重复下发静态图例、传送点或冗长 `actions[].description`，静态图例在 `joined` 一次性下发或仅切图时附带。
2. **失焦暂停与指针解耦**：
   - 关闭失焦暂停（如 `Game1.options.pauseWhenOutOfFocus = false`），保证 Agent 切窗时动画与结算正常推进；依赖指向的动作显式写入逻辑目标坐标，网格区分普通可走地（`.`）与可耕作泥土（`d`）。
3. **结算顺序、重连 `seq` 保真与占座防顶号**：
   - 先发送携带结算 `seq` 的 `ack`，再广播新 `frame`；有效 `token` 重连 **MUST NOT** 递增 `seq`；占座期间拒绝无有效 `token` 的 `join`（`code: "seat_taken"`），并保持 `view: "seat"` 观战只读且不踢掉在线玩家。
