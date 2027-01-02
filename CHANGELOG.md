# Changelog

本文档记录 **GameJack (`gamejack-protocol`)** 协议规范与参考实现的重要变更。

## 2027-01-02 — GameJack `v="1"` Core 基线冻结与 5 项平台级可选扩展（SDK `1.0.0a2`）

### Added
- **5 项向后兼容可选扩展（`spec/protocol.zh-CN.md §11.6–11.9`、`protocol.schema.json`、Python SDK `1.0.0a2`）**：
  - **`auth`**：通用不透明握手鉴权（`join.auth: {scheme, credential}`）、`auth_required`（含 `schemes` 发现且不计限频）与 `auth_failed` 错误码、角色/固定座位授权绑定，以及已鉴权网关重启后批量 `tokens` 失效限频豁免（关闭 `TBD-5`）。
  - **`thought`**：Actor 侧无 `ack` 单向上行思考消息（`type: "thought"`，受 `limits.max_thought_length` 约束并以 `warn` 降级，严禁进入玩家 `frame.state`）。
  - **`spectator_omniscient`**：分级全知观战扩展（`joined.spectator_view` 声明 `live` / `delayed` / `post_match`、`thought_event` 流式推送、服务端强制已释放水位线防止 `sync` 旁路偷看底牌，非回环部署强制配合 `auth`，关闭 `TBD-12`）。
  - **`dynamic_actions`**：按 Actor 作用域增量更新动作表（`actions_updated`：`upsert` / `remove` / `replace`，作为 `OutPipeline` 排序屏障丢弃旧帧，卸载动作同步移出 `exposed` 并归零 `state` 信号，重连经 `joined.actors[].action_defs` 同步）。
  - **`handoff`**：先建后断（Make-Before-Break）跨服/跨实例移交指令与客户端 `follow_handoff()` / `validate_handoff_target()` 防 SSRF（拦截远程向回环/私网/明文 `ws://` 降级）与连续跳转死循环保护。
- **治理与一致性资产**：
  - 新增 [`docs/adr/0003-versioning-and-extension-policy.md`](docs/adr/0003-versioning-and-extension-policy.md) 固化 `v="1"` Core 冻结与 `capabilities` 演进规则；重写 [`GLOSSARY.md`](GLOSSARY.md) 修正 `Actor` 漂移并补全序列号与扩展术语。
  - 新增 14 份官方 Schema 样本（后续复核补充 3 份非法样本，总计 33 合法 + 30 非法 = 63 份）与 `conformance/test_extensions.py`（全套件 62 项测试全绿；参考 SDK 所有可选扩展默认关闭，需宿主显式开启）。

### Breaking Changes (SDK Defaults & Strict Handshake)
- **可选扩展默认关闭（strict opt-in）**：`AgentBackend` 的 `allow_spectators` / `allow_omniscient_spectators` 与 `GameJackInHost` 的 `allow_thoughts` / `allow_dynamic_actions` / `allow_handoff` 均默认 `False`，宿主须显式开启。
- **裸协议客户端严格握手**：以 `role: "spectator"` 连接的非 SDK 客户端必须在 `join.extensions` 中显式声明 `"spectator"`；未配置 `auth_verifier` 的服务端收到 `join.auth` 一律以 `auth_failed` fail-closed 拒绝，且声明 `auth_schemes` 必须同时提供 `auth_verifier`。
- **下游适配器联动升级**：`pukey-goddess-gj-mod` 与 `helltaker-gj-mod` 已同步补齐 `allow_spectators=True`，需与 `gamejack-protocol` 同批推送/升级以避免观战连接被拒。

### Fixed & Changed
- **第三轮复审收口（推送前加固）**：
  - 按连接强制执行 `dynamic_actions` 与 `handoff` 能力协商，未协商连接不再收到 `actions_updated` 或含凭证的 `handoff`；`send_records()` 发送前复查 `handoff` 的当前归属代次与过期时间戳，并增加每连接 `send_lock` 保证并发发送顺序。
  - `OutPipeline` 增加 `max_non_frames_per_actor`（默认 `1024`，超限优先淘汰 `warn`）；`GameJackInHost.submit_network_message()` 返回 `bool` 并为 `goal.cancel`/`sync` 预留 `256` 槽位，`AgentBackend` 在 inbox 满时明确回 `ack(action_failed)` / `warn(rate_limited)` / `error(rate_limited)`；`ThreadedAgentBackend` 改为在 `drain_outbound()` 前检查背压，满载返回 `0` 且不丢弃 `ack`/`handoff`。
  - 补强 `emit_ack`（校验 `payload` 为 `dict | None`、拒绝非 goal 注入与重复覆盖 `dedup`、限制 `seq_stale.current_seq <= 10**18`）、`AuthResult` 字段校验与 async callable 对象支持、`params.py` 无类型数组与 `additionalProperties: true` 嵌套大整数拦截以及 `default`/`examples` 注册校验、`GameJackClient` 的 `allowed_hosts` 前置校验 / 消费后清理 ticket / 严格 `bool` `capabilities` 与重复 actor 拦截 / 过期与超大 `actions_updated.current_seq` 过滤。
- **Core 地基修复（B1–B6）与 Schema 收紧**：
  - `host_in.py`：默认 `exposed.name` 改为合法 `"waiting"`；`set_exposed` 重置相同 `deadline_ms` 时强制刷新截止时刻并推进 `current_seq`；`emit_spectator_frame` 缓存前强制执行防泄漏校验；`emit_ack` 优先路由至重连后的活跃连接。
  - `agent_backend.py`：补齐第 10.2 节回环鉴权失败 1 秒延迟与非回环 1 分钟 5 次失败封禁 60 秒机制。
  - `out_pipeline.py` & `check.py`：统一玩家/公开观战防泄漏黑名单（`seed` / `god_view` / `device_id` / `device_instance_id` / `debug_*` / `_internal_*` / `omniscient_*`）并在 `check.validate_frame` 中跳过 `state.untrusted`；修复 `probe_protocol_version` 误判带可选 `message` 的 `v="1"` 服务端。
  - 字段与 Schema 收紧：`signal.ttl_ms` 收紧为严格 `integer`；补齐 `join` 的 `role: "spectator"` 互斥、`action_defs[].max_ttl_ms >= 1`、`bool` 按住信号 `default: false`、`warn.message`、非负 `seq` 与非空标识符；修复 `ActionDef.to_wire()` 丢失 `signal.destructive`。
- **文档纠偏**：同步更新 `spec/protocol.zh-CN.md` 的 `§5.6`（完整扩展列表与 `limits`）、`§12.4`（最新实现状态）与附录 B。

## 2027-01-01 — GameJack `v="1"` 三原语架构重构与只读观战扩展（SDK `1.0.0a1`）

- 完成 UX / Host / AX 三层拆分架构（`ADR-0001`、`ADR-0002`），线版本切换为 `"1"`，推出 Python 参考 SDK `1.0.0a1`、本机实例自动发现、`gj check` / `gj list` 黑盒体检仪、`examples/2048/` 样板与只读 `spectator` 扩展（`fe2b87d`）。

## 2026-12-29 — GameJack v0.4 正式版（结算回执、增量网格与实机防剧透沉淀）

### Added & Changed
- **SPEC.md / schemas/gamejack-0.4.schema.json**：v0.4 升为正式规范（v0.2 / v0.3 严格向后兼容超集）：结算帧与机读反馈（`settled_frame_id` + 结构化 `feedback`）、`get_asset` 标准错误、受控多模态、结算屏障与增量网格（`grid_diff`）、UI 锁定按钮（`enabled` / `lock_reason` / `destructive`）与稀疏可选字段规范。
- **mcp_bridge.py**：透传 v0.4 回执字段（`settled_frame_id` / `feedback` / `transitioning`）；帧推进后自动清除陈旧 `transitioning` 并更新为 `settled`。
- **实机验证**：《酒鬼女神的酒诡》UE5 适配器全链路实测（菜单/探索/决斗/酒诡卡选目标/取消），洗牌后暗杯、事件日志与旁观隔离均经严格隔离验证。
- **README.md**：同步更新至 v0.4。

## 2026-12-27 — GameJack v0.3 正式版封板（严格隔离、异步过渡与跨引擎实战沉淀）

### Added & Changed
- **SPEC.md**：正式定稿 **GameJack v0.3**（完全向后兼容 v0.2），在合并实时步进与动画语义等价的基础上，沉淀商业 Unity / UE5 实机联调经验：
  - 将 `world.stale`、`world.transition_reason` 与显式 `wait` 语义推广至回合制与脚本演出过渡期，并在 `action_ack` 中新增可选 `transitioning: bool` 提示异步过场已受理；
  - 在第 6 节收紧信息对等约束，明确玩家帧与 `public` 观战帧严禁透传 `omniscient_*` / `debug_*` / `_internal_*` 前缀字段、`god_view` 及引擎内部类名（如 `class_name`），并正式规范严格隔离模式下的观战视角静默降级语义。
- **schemas/gamejack-0.3.schema.json**：发布正式 v0.3 JSON Schema（Draft 2020-12），包含 `action_ack.transitioning` 等全部 v0.3 正式定义。
- **conformance/check_server.py & conformance/test_v03_realtime_and_gateway.py**：黑盒体检仪升级为 `v0.2 / v0.3`，对玩家帧和 `public` 观战帧自动拦截 `omniscient_*`、`debug_*`、`_internal_*` 前缀及 `god_view` 泄漏；测试套同步切换至正式 `gamejack-0.3.schema.json` 并补充前缀防泄密反向用例。
- **docs/adapter-best-practices.md**：新增第 4 节《闭源 Mod、脚本驱动与 UI 菜单类游戏适配》，总结文件 IPC 侧信道隔离、UI 控件零遗漏自检、差分事件合成与异步脚本过场处理。
- **README.md**：同步更新至 v0.3 正式版文档与结构说明。

## 2026-12-27 — v0.3-draft 工程闭环：JSON Schema、黑盒体检仪升级与网关测试套

### Added
- **schemas/gamejack-0.3-draft.schema.json**：新增向后兼容 v0.2 的正式 Draft 2020-12 JSON Schema，覆盖 `get_state` 主动拉帧、步进实时字段（`is_realtime` / `step_gated` / `step_duration_ms` / 缩放时钟 / `stale` / `transition_reason` / `environment_motion`）、动画语义元数据（`anim_phase` / `anim_progress`）与区域危险物三态结构（`hazard_state` / `hazard_span` / `area_hazard`）。
- **conformance/check_server.py**：新增第 8 项检查「v0.3-draft 实时步进与主动拉帧」（含 `--check-v03` 开关），自动校验实时步进字段、`anim_progress` 范围、`transition` 的 `stale` 约束以及 `get_state` 正常拉帧与伪造令牌拦截；纯回合制 v0.2 服务端保持自动跳过、向后兼容。
- **conformance/test_v03_realtime_and_gateway.py**：新增 5/5 自动化测试套，覆盖 v0.3-draft Schema 与校验器正反向测试、内置 Mock 步进实时服务端黑盒体检、`mcp_bridge.py` 实时拉帧/`compact`/`interrupt` 急停/断线 `stale` 标记，以及 `mcp_http_gateway.py` 鉴权（401/Bearer/`X-API-Key`）、`chunked` 传输、会话清理与单人断线接管。

## 2026-12-27 — v0.3-draft：实时步进规范、引擎适配器避坑手册与远程 HTTP MCP 网关

### Added
- **SPEC.md**：新增第 5 节第 6 条「实时与半实时动作游戏扩展（Realtime & Step-Gated Extension，v0.3-draft，完全向后兼容 v0.2）」，标准化步进模式（`is_realtime` / `step_gated` / `step_duration_ms` / `wait`）、游戏内缩放时钟（`game_time_ms` / `level_time_ms`）、`transition` 过渡期保护与 `stale` 标记、区域危险物三态倒计时（`span` / `affected_row` / `affected_column` / `ms_until_active`）及 `get_state` 主动拉帧。
- **docs/adapter-best-practices.md**：新增游戏无关的引擎适配器实战避坑手册，系统总结物理中心 vs. 父节点偏移、视口裁剪、子对象失活、同格叠层、步进模式、单帧抖动缓冲与无剧透探索模式。
- **mcp_http_gateway.py**：正式收编 100% 游戏无关的鉴权 Streamable HTTP MCP 网关（支持 Bearer / `X-API-Key` 鉴权、`Transfer-Encoding: chunked`、单人座位断线接管、可选旁观思考流转发与人类暂停/指令旁路）。

## 2026-12-27 — `get_state` 断线缓存帧增加 `stale` 标记

### Added
- **mcp_bridge.py**：`tool_get_state()` 在自动重连失败但仍返回本地缓存快照时，明确附加 `connected: false`、`stale: true` 与 `disconnect_error`，避免客户端误以为对局仍在进行中。

## 2026-12-27 — 规范补充：动画语义等价（Animation-to-Semantics Parity）

### Added
- **SPEC.md**：在第 5 节新增「动画语义等价」约束，明确实时/动画驱动场景不应将升起、缩回、闪烁蓄力、传送带滚动等变化压缩为静态布尔值，推荐使用 `anim_phase`、`anim_progress`（`0.0..1.0`）和 `world.environment_motion` 表达趋势，同时严禁泄漏底层引擎内部剪辑名。

## 2026-12-27 — 实时关卡 `get_state` 主动拉帧支持

### Added
- **mcp_bridge.py**：`tool_get_state()` 在 `world.is_realtime == true` 的 v0.2 实时场景中会向服务端发送 `{"type": "get_state", "seat_token": ...}` 请求并等待最新帧（超时 `1.5s`，服务端不支持时优雅回退到缓存帧），避免静置轮询始终拿到旧快照。

## 2026-12-27 — 结构化 `self` 保留 / `seat_token` 重连 / 批处理每步回执

### Added
- **mcp_bridge.py**：
  - `_format_state_payload()` 现默认透传 `frame.self.public` 为顶层 `self` 字段（即使在 `compact=true` 模式下也保留），AI 无需再从 `summary` 文本中正则解析自身状态。
  - `gamejack_join` 新增可选 `seat_token` 参数并在返回值中透传 `seat_token`，支持客户端跨会话断线顶号恢复座位；加入失败时附带结构化 `error_code`（如 `seat_occupied` / `connection_failed` / `handshake_failed`）。
  - `tool_act_batch()` 的 `trace` 数组现包含每步 `frame_id`、精简 `self` 快照（<=240 字节时自动附带）以及失败时的 `error`/`detail`，便于精准定位失败步骤。

## 2026-12-27 — MCP `instructions` 自主游玩引导

### Added
- **mcp_bridge.py**：在 `initialize` 响应中返回 100% 游戏无关的 `instructions` 字段，自动引导接入的 MCP 客户端优先阅读 `rules_summary`、使用 `compact: true` 省 Token、批量提交确定性序列（`gamejack_act_batch`）、遇到 `stopped_reason` 重新核对状态并持续自主游玩，大幅减少用户手写提示词长度。

## 2026-12-27 — 断线自动重连 / `interrupt` 急停 / `compact` 精简模式

### Added
- **mcp_bridge.py**：
  - 新增断线自动重连（`_ensure_connected`）：在 `tool_get_state` / `tool_act` / `tool_act_batch` / `tool_wait_turn` 发现连接断开时，优先尝试携 `seat_token` 顶号重连，失败则自动重新入座。
  - 新增 `tool_act_batch()` `interrupt` 急停：当某一步返回包含 `urgency == "interrupt"` 的事件时，立即以 `stopped_reason = "interrupt"` 中止剩余队列。
  - `gamejack_join` 新增可选 `compact: bool` 参数（默认 `false`）：开启后若 `world` 已含 `grid`，自动省略冗余的 `world.entities` 以节省 Token。

## 2026-12-27 — `456ef09`

### Changed
- **mcp_bridge.py（`tool_act_batch` 过场等待与安全中止）**：
  - 将 `tool_act_batch()` 中遇到 `world.status == "waiting"` 且 `world.mode == "transition"` 时的等待超时从 `5.0s` 提升至 `15.0s`，避免较长切关动画提前超时。
  - 在批量执行某一步后若进入过场动画（`transition`），等待新状态就绪后以 `stopped_reason = "transition"` 安全中止剩余动作，避免在新关卡/重开后盲目继续执行旧路线。

## 2026-12-27 — `c29e811`

### Added
- **SPEC.md（视觉等价与伪装实体防剧透 / Information Parity & Mimic-Safe）**：
  - 玩家座位收到的 `semantic_frame` 严禁直接透传底层引擎内部对象名（如 `GameObject.name` / Prefab 名）、内部 `tag`、分支结果码（如对话选项 `effect`）或未触发的隐藏字段。
  - 伪装类实体（如宝箱怪 Mimic、假墙、暗门、隐藏陷阱）在触发或识破前必须按外观类别上报，揭示后再切换真实类别并通过 `events` 通知。
  - 未激活、不可见的物件严禁写入 `entities` 或 `grid`；未获得的隐藏收集品严禁下发 `false`/`0` 占位键。

### Changed
- **mcp_bridge.py（批量动作与过场等待安全处理）**：
  - `_is_actionable()`：在 `world.status == "waiting"` 且 `world.mode == "transition"` 时返回 `False`，避免过场动画期间误判为可操作。
  - `tool_act_batch()`：遇到过场自动等待就绪，并在 `finished` / `no_actions` / `invalid_move` / `mode_changed` / `action_rejected` 时安全中止批处理并在返回值中附加 `stopped_reason`。
  - `gamejack_act_batch`：单次批量动作上限从 `10` 放宽至 `50`（`maxItems: 50`），便于确定性解谜关卡一次性提交整关移动序列。

## 2026-12-26

- **`1fa21d9`**：新增工作区 `AGENTS.md` GitHub 自动同步规则。
- **`0e4b38c`**：新增独立黑盒体检仪 `conformance/check_server.py` 与极简接入指南 `docs/quickstart.md`。
- **`0506e1c`**：发布 GameJack v0.2 协议规范、正式 JSON Schema（`schemas/gamejack-0.2.schema.json`）、5×5 盲玩地牢 `game_wumpus.py`、开源《璀璨宝石》适配器 `splendor_adapter.py`、静态回放器 `docs/replay.html` 与一致性测试套。
