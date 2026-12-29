"""Authenticated Streamable HTTP MCP Gateway for GameJack (game-agnostic).

Exposes GameJackMCPBridge over MCP Streamable HTTP (`POST /mcp`, `DELETE /mcp`)
with mandatory Bearer / X-API-Key authentication for remote cloud MCP clients
(e.g. via Tailscale Funnel or reverse proxy).

Features:
- Mandatory Bearer token / X-API-Key authentication (auto-generated if omitted)
- Supports both `Content-Length` and `Transfer-Encoding: chunked` request bodies
- Single-player stale-session takeover on fresh `gamejack_join`
- Optional spectator thought forwarding (`--spectator-thought-url`)
- Optional human pause gate & directive sideband (`--spectator-directives-url`)
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import pathlib
import secrets
import threading
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from mcp_bridge import GameJackMCPBridge

logging.basicConfig(
    level=logging.INFO,
    format="[gj-mcp-http] %(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("gamejack.mcp.http")

GATED_TOOLS = {"gamejack_act", "gamejack_act_batch"}
SESSION_TTL_SEC = 1800.0


class GatewayConfig:
    host: str = "127.0.0.1"
    port: int = 8781
    gj_uri: str = "ws://127.0.0.1:8765"
    api_key: str = ""
    spectator_thought_url: str = ""
    spectator_directives_url: str = ""
    pause_max_wait_sec: float = 60.0
    single_player_takeover: bool = True


CFG = GatewayConfig()

# Dedicated asyncio loop for all GameJackMCPBridge WebSocket sessions
ASYNC_LOOP = asyncio.new_event_loop()


def _run_async_loop() -> None:
    asyncio.set_event_loop(ASYNC_LOOP)
    ASYNC_LOOP.run_forever()


LOOP_THREAD = threading.Thread(target=_run_async_loop, daemon=True)
LOOP_THREAD.start()


def load_or_create_token(token_file: str | None) -> str:
    env_tok = os.environ.get("GJ_MCP_API_KEY", "").strip()
    if env_tok:
        return env_tok
    if token_file:
        p = pathlib.Path(token_file)
        if p.exists():
            tok = p.read_text(encoding="utf-8").strip()
            if len(tok) >= 24:
                return tok
        tok = "gj_" + secrets.token_urlsafe(32)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(tok + "\n", encoding="utf-8")
        return tok
    return "gj_" + secrets.token_urlsafe(32)


class SessionStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[GameJackMCPBridge, float]] = {}
        self._meta: dict[str, dict[str, Any]] = {}

    def get_or_create(self, session_id: str | None) -> tuple[str, GameJackMCPBridge]:
        now = time.time()
        expired: list[tuple[str, GameJackMCPBridge]] = []
        with self._lock:
            stale_sids = [s for s, (_, ts) in self._sessions.items() if now - ts > SESSION_TTL_SEC and s != session_id]
            for s in stale_sids:
                entry = self._sessions.pop(s, None)
                self._meta.pop(s, None)
                if entry is not None:
                    expired.append((s, entry[0]))
            if session_id and session_id in self._sessions:
                bridge, _ = self._sessions[session_id]
                self._sessions[session_id] = (bridge, now)
                result = (session_id, bridge)
            else:
                sid = session_id or f"gj_{secrets.token_hex(12)}"
                bridge = GameJackMCPBridge(CFG.gj_uri)
                self._sessions[sid] = (bridge, now)
                self._meta[sid] = {"client_name": "Remote-MCP", "last_resp_ts": None, "directive_after": 0, "directive_boot_id": ""}
                result = (sid, bridge)
        for old_sid, old_bridge in expired:
            logger.info("Expiring idle session %s", old_sid[:10])
            try:
                asyncio.run_coroutine_threadsafe(old_bridge.tool_leave(), ASYNC_LOOP)
            except Exception:
                pass
        return result

    def pop_expired(self, ttl_sec: float = SESSION_TTL_SEC) -> list[tuple[str, GameJackMCPBridge]]:
        now = time.time()
        expired: list[tuple[str, GameJackMCPBridge]] = []
        with self._lock:
            stale_sids = [s for s, (_, ts) in self._sessions.items() if now - ts > ttl_sec]
            for s in stale_sids:
                entry = self._sessions.pop(s, None)
                self._meta.pop(s, None)
                if entry is not None:
                    expired.append((s, entry[0]))
        return expired

    def get_meta(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            return dict(
                self._meta.setdefault(
                    session_id,
                    {"client_name": "Remote-MCP", "last_resp_ts": None, "directive_after": 0, "directive_boot_id": ""},
                )
            )

    def get_meta_snapshot(self, session_id: str) -> dict[str, Any]:
        return self.get_meta(session_id)

    def update_meta(self, session_id: str, **kwargs: Any) -> None:
        with self._lock:
            meta = self._meta.setdefault(
                session_id,
                {"client_name": "Remote-MCP", "last_resp_ts": None, "directive_after": 0, "directive_boot_id": ""},
            )
            meta.update(kwargs)

    def delete(self, session_id: str | None) -> GameJackMCPBridge | None:
        if not session_id:
            return None
        with self._lock:
            self._meta.pop(session_id, None)
            entry = self._sessions.pop(session_id, None)
            return entry[0] if entry else None

    def pop_others(self, keep_sid: str) -> list[tuple[str, GameJackMCPBridge]]:
        with self._lock:
            others = [(s, b) for s, (b, _) in self._sessions.items() if s != keep_sid]
            for s, _ in others:
                self._sessions.pop(s, None)
                self._meta.pop(s, None)
            return others


SESSIONS = SessionStore()


def _post_thought_async(entry: dict[str, Any]) -> None:
    if not CFG.spectator_thought_url:
        return

    def _send() -> None:
        try:
            body = json.dumps(entry, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                CFG.spectator_thought_url,
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=1.5) as _:
                pass
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def _fetch_directives(after_id: int) -> dict[str, Any] | None:
    if not CFG.spectator_directives_url:
        return None
    try:
        with urllib.request.urlopen(f"{CFG.spectator_directives_url}?after={after_id}", timeout=1.5) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _fetch_directives_for_session(sid: str, meta: dict[str, Any]) -> dict[str, Any] | None:
    after_id = int(meta.get("directive_after", 0))
    info = _fetch_directives(after_id)
    if not info:
        return None
    boot_id = str(info.get("boot_id") or "")
    prev_boot_id = str(meta.get("directive_boot_id") or "")
    if boot_id and prev_boot_id and boot_id != prev_boot_id:
        logger.info("Spectator boot_id changed (%s -> %s); resetting directive cursor for %s", prev_boot_id, boot_id, sid[:10])
        meta["directive_after"] = 0
        meta["directive_boot_id"] = boot_id
        SESSIONS.update_meta(sid, directive_after=0, directive_boot_id=boot_id)
        refetched = _fetch_directives(0)
        return refetched if refetched is not None else info
    if boot_id and boot_id != prev_boot_id:
        meta["directive_boot_id"] = boot_id
        SESSIONS.update_meta(sid, directive_boot_id=boot_id)
    return info


def _tool_text_result(req_id: Any, text: str, is_error: bool = False) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}


def _format_move_brief(move: dict[str, Any]) -> str:
    act = str(move.get("action") or "?")
    params = move.get("params") or {}
    if isinstance(params, dict) and params:
        if "direction" in params and len(params) == 1:
            return f"{act}({params['direction']})"
        return f"{act}({json.dumps(params, ensure_ascii=False)})"
    return act


def _snapshot_bridge_state(bridge: GameJackMCPBridge) -> dict[str, Any]:
    latest = getattr(bridge, "_latest_frame", None)
    if not isinstance(latest, dict):
        return {}
    world = latest.get("world") if isinstance(latest.get("world"), dict) else {}
    self_blk = latest.get("self") if isinstance(latest.get("self"), dict) else {}
    pub = self_blk.get("public") if isinstance(self_blk.get("public"), dict) else {}
    return {
        "frame_id": latest.get("frame_id"),
        "mode": world.get("mode"),
        "map_name": world.get("map_name"),
        "position": dict(pub["position"]) if isinstance(pub.get("position"), dict) else None,
        "facing": pub.get("facing"),
    }


def _extract_resp_body(resp: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(resp, dict):
        return {}
    result = resp.get("result")
    if not isinstance(result, dict):
        return {}
    content = result.get("content")
    if not isinstance(content, list):
        return {}
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                parsed = json.loads(item.get("text") or "")
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return {}


def _extract_frame_id(resp: dict[str, Any] | None, bridge: GameJackMCPBridge) -> Any:
    body = _extract_resp_body(resp)
    if "frame_id" in body:
        return body["frame_id"]
    latest = getattr(bridge, "_latest_frame", None)
    if isinstance(latest, dict):
        return latest.get("frame_id")
    return None


def _fmt_pos(pos: Any) -> str:
    if isinstance(pos, dict) and "x" in pos and "y" in pos:
        return f"({pos['x']},{pos['y']})"
    return ""


def _extract_event_flags(body: dict[str, Any]) -> tuple[list[str], list[str]]:
    ev_list = body.get("events_safe")
    if isinstance(ev_list, str):
        ev_list = [ln for ln in ev_list.splitlines() if ln.strip() and ln.strip() != "(暂无事件)"]
    elif not isinstance(ev_list, list):
        ev_list = []
    fails: list[str] = []
    notes: list[str] = []
    fb = body.get("feedback")
    if not isinstance(fb, dict):
        la = body.get("last_action")
        if isinstance(la, dict) and isinstance(la.get("feedback"), dict):
            fb = la["feedback"]
    if isinstance(fb, dict):
        outcome = str(fb.get("outcome") or "").strip().lower()
        if outcome in ("blocked", "no_effect"):
            fb_msg = str(fb.get("summary") or fb.get("reason") or outcome).strip()
            if fb_msg:
                fails.append(fb_msg)
        elif fb.get("ok") is False:
            fb_msg = str(fb.get("summary") or fb.get("message") or fb.get("reason") or fb.get("code") or "action_failed").strip()
            if fb_msg:
                fails.append(fb_msg)
    fail_markers = (
        "action_rejected",
        "illegal_action",
        "invalid_params",
        "stale_frame",
        "not_your_turn",
        "seat_invalid",
        "move_blocked",
    )
    for ev in ev_list:
        s = str(ev).strip()
        if not s:
            continue
        if any(m in s for m in fail_markers):
            fails.append(s)
        else:
            notes.append(s)
    return fails, notes


def _build_single_outcome(
    action: str,
    act_params: dict[str, Any],
    before: dict[str, Any],
    body: dict[str, Any],
    is_err: bool,
) -> dict[str, Any]:
    after_self = body.get("self") if isinstance(body.get("self"), dict) else {}
    after_world = body.get("world") if isinstance(body.get("world"), dict) else {}
    after_pos = after_self.get("position") if isinstance(after_self.get("position"), dict) else None
    after_facing = after_self.get("facing")
    after_mode = after_world.get("mode")
    after_map = after_world.get("map_name")
    before_pos = before.get("position")
    before_facing = before.get("facing")
    before_mode = before.get("mode")
    before_map = before.get("map_name")

    accepted = body.get("action_accepted")
    last_act = body.get("last_action") if isinstance(body.get("last_action"), dict) else {}
    fail_evs, note_evs = _extract_event_flags(body)

    status = "ok"
    parts: list[str] = []

    if is_err or accepted is False or last_act.get("ok") is False:
        status = "fail"
        err_code = body.get("error") or last_act.get("error") or "rejected"
        detail = last_act.get("detail") or ""
        parts.append(f"执行被拒 ({err_code}{': ' + str(detail) if detail else ''})")
    elif fail_evs:
        status = "fail"
        parts.append(fail_evs[0])
    elif action == "move":
        if before_pos and after_pos and before_pos != after_pos:
            parts.append(f"位移 {_fmt_pos(before_pos)}→{_fmt_pos(after_pos)}")
        elif note_evs:
            parts.append(f"原地触发事件 ({_fmt_pos(after_pos)})")
        elif before_facing and after_facing and before_facing != after_facing:
            status = "warn"
            parts.append(f"仅原地转向 {before_facing}→{after_facing}（未位移）")
        elif before_pos and after_pos and before_pos == after_pos and before_mode == after_mode:
            status = "fail"
            parts.append(f"受阻未移动，仍停 {_fmt_pos(after_pos)}")
        else:
            parts.append(f"已执行 ({after_mode or '-'})")
    else:
        if before_map and after_map and before_map != after_map:
            parts.append(f"切图 {before_map}→{after_map}")
        elif before_mode and after_mode and before_mode != after_mode:
            parts.append(f"模式 {before_mode}→{after_mode}")
        else:
            parts.append("已执行")

    if note_evs:
        parts.append(note_evs[0][:40])

    return {
        "status": status,
        "summary": " · ".join(parts),
        "before_frame_id": before.get("frame_id"),
        "after_frame_id": body.get("frame_id"),
        "fail_events": fail_evs,
    }


def _build_batch_outcome(
    moves: list[Any],
    before: dict[str, Any],
    body: dict[str, Any],
    is_err: bool,
) -> dict[str, Any]:
    trace = body.get("trace") if isinstance(body.get("trace"), list) else []
    executed = int(body.get("executed", len(trace)) or 0)
    planned = len(moves)
    stopped_reason = body.get("stopped_reason")
    fail_evs, note_evs = _extract_event_flags(body)

    prev_pos = before.get("position")
    prev_facing = before.get("facing")
    steps: list[dict[str, Any]] = []
    has_fail = bool(is_err or fail_evs)
    has_warn = False

    for idx, move in enumerate(moves):
        planned_str = _format_move_brief(move) if isinstance(move, dict) else str(move)
        act_name = str(move.get("action") or "?") if isinstance(move, dict) else "?"
        if idx < len(trace) and isinstance(trace[idx], dict):
            tr = trace[idx]
            tr_ok = bool(tr.get("ok", True))
            tr_self = tr.get("self") if isinstance(tr.get("self"), dict) else {}
            cur_pos = tr_self.get("position") if isinstance(tr_self.get("position"), dict) else None
            cur_facing = tr_self.get("facing")
            kind = "ok"
            res_txt = ""
            tr_evs = tr.get("events") if isinstance(tr.get("events"), list) else []
            if not tr_ok:
                kind = "fail"
                has_fail = True
                res_txt = str(tr.get("error") or "被拒")
            elif act_name == "move":
                if prev_pos and cur_pos and cur_pos != prev_pos:
                    res_txt = _fmt_pos(cur_pos)
                elif prev_facing and cur_facing and cur_facing != prev_facing:
                    kind = "turn"
                    has_warn = True
                    res_txt = f"转向 {cur_facing}"
                elif prev_pos and cur_pos and cur_pos == prev_pos:
                    if tr_evs:
                        res_txt = str(tr_evs[0])[:24]
                    else:
                        kind = "blocked"
                        has_fail = True
                        res_txt = "受阻"
                else:
                    res_txt = _fmt_pos(cur_pos) or "已移"
            else:
                res_txt = "已执行"
            tr_fb = tr.get("feedback")
            if isinstance(tr_fb, dict):
                tr_outcome = str(tr_fb.get("outcome") or "").strip().lower()
                if tr_outcome in ("blocked", "no_effect"):
                    kind = "blocked" if tr_outcome == "blocked" else "fail"
                    has_fail = True
                    res_txt = str(tr_fb.get("summary") or tr_fb.get("reason") or tr_outcome)
            if idx == len(trace) - 1 and fail_evs and kind == "ok":
                kind = "fail"
                res_txt = "执行失败"
            if cur_pos:
                prev_pos = cur_pos
            if cur_facing:
                prev_facing = cur_facing
            steps.append({
                "step": idx + 1,
                "planned": planned_str,
                "kind": kind,
                "result": res_txt,
                "frame_id": tr.get("frame_id"),
            })
        else:
            steps.append({
                "step": idx + 1,
                "planned": planned_str,
                "kind": "skipped",
                "result": "未执行",
                "frame_id": None,
            })

    reason_zh = {
        "blocked": "受阻中止",
        "no_effect": "无效果中止",
        "triggered_cutscene": "触发演出中止",
        "interrupt": "触发关键事件中止",
        "mode_changed": "模式切换中止",
        "transition": "进入演出/过渡中止",
        "action_rejected": "动作被拒中止",
        "illegal_action": "非法动作中止",
        "stale_frame": "帧过期中止",
        "finished": "对局结束",
        "no_actions": "无可用动作",
    }
    if stopped_reason in ("blocked", "no_effect", "action_rejected", "illegal_action", "stale_frame", "invalid_move"):
        has_fail = True
    elif stopped_reason is not None or executed < planned:
        has_warn = True

    status = "fail" if has_fail else ("warn" if has_warn else "ok")
    after_self = body.get("self") if isinstance(body.get("self"), dict) else {}
    after_pos = after_self.get("position") if isinstance(after_self.get("position"), dict) else prev_pos

    parts = [f"完成 {executed}/{planned} 步"]
    if stopped_reason:
        parts.append(reason_zh.get(str(stopped_reason), str(stopped_reason)))
    if before.get("position") and after_pos:
        if before["position"] != after_pos:
            parts.append(f"{_fmt_pos(before['position'])}→{_fmt_pos(after_pos)}")
        else:
            parts.append(f"仍停 {_fmt_pos(after_pos)}")
    if fail_evs:
        parts.append(fail_evs[0])
    elif note_evs:
        parts.append(note_evs[0][:36])

    return {
        "status": status,
        "summary": " · ".join(parts),
        "before_frame_id": before.get("frame_id"),
        "after_frame_id": body.get("frame_id"),
        "executed": executed,
        "planned": planned,
        "stopped_reason": stopped_reason,
        "steps": steps,
        "fail_events": fail_evs,
    }


def _forward_tool_call_to_spectator(
    sid: str,
    bridge: GameJackMCPBridge,
    payload: dict[str, Any],
    resp: dict[str, Any] | None,
    think_ms: int,
    before_snap: dict[str, Any] | None = None,
) -> None:
    if not CFG.spectator_thought_url:
        return
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        return
    tool_name = str(params.get("name") or "")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        args = {}

    meta = SESSIONS.get_meta(sid)
    agent = getattr(bridge, "_last_join_name", None) or meta.get("client_name") or "Remote-MCP"
    frame_id = _extract_frame_id(resp, bridge)
    body = _extract_resp_body(resp)
    is_err = bool(isinstance(resp, dict) and isinstance(resp.get("result"), dict) and resp["result"].get("isError"))
    before = before_snap or {}

    if tool_name == "gamejack_act":
        action = str(args.get("action") or "?")
        act_params = args.get("params") if isinstance(args.get("params"), dict) else {}
        intent = str(args.get("intent") or "").strip()
        thought = str(args.get("thought") or "").strip()
        outcome = _build_single_outcome(action, act_params, before, body, is_err)
        _post_thought_async({
            "agent": agent,
            "frame_id": frame_id,
            "before_frame_id": before.get("frame_id"),
            "latency_ms": think_ms,
            "in_tokens": 0,
            "out_tokens": 0,
            "action": action,
            "params": act_params,
            "intent": intent,
            "thought": thought,
            "outcome": outcome,
            "reason": thought or intent or f"(no thought provided · {action})",
        })
    elif tool_name == "gamejack_act_batch":
        moves = args.get("moves") if isinstance(args.get("moves"), list) else []
        top_intent = str(args.get("intent") or "").strip()
        top_thought = str(args.get("thought") or "").strip()
        move_thoughts = [
            str(m.get("thought") or "").strip()
            for m in moves
            if isinstance(m, dict) and str(m.get("thought") or "").strip()
        ]
        dedup_thoughts: list[str] = []
        for t in move_thoughts:
            if not dedup_thoughts or dedup_thoughts[-1] != t:
                dedup_thoughts.append(t)
        thought = top_thought or " | ".join(dedup_thoughts)
        seq = [_format_move_brief(m) for m in moves if isinstance(m, dict)]
        outcome = _build_batch_outcome(moves, before, body, is_err)
        _post_thought_async({
            "agent": agent,
            "frame_id": frame_id,
            "before_frame_id": before.get("frame_id"),
            "latency_ms": think_ms,
            "in_tokens": 0,
            "out_tokens": 0,
            "action": f"batch[{len(moves)}]",
            "params": {"moves": seq},
            "intent": top_intent,
            "thought": thought,
            "outcome": outcome,
            "reason": thought or top_intent or f"(no thought provided · batch[{len(moves)}])",
        })
    elif tool_name == "gamejack_join":
        name = str(args.get("name") or agent)
        err_text = ""
        if is_err:
            try:
                err_text = resp["result"]["content"][0]["text"]
            except Exception:
                err_text = "unknown error"
        _post_thought_async({
            "agent": name,
            "frame_id": frame_id,
            "latency_ms": think_ms,
            "in_tokens": 0,
            "out_tokens": 0,
            "action": "gamejack_join",
            "params": {"name": name},
            "outcome": {"status": "fail" if is_err else "ok", "summary": err_text if is_err else "成功入座"},
            "reason": (f"join failed: {err_text}" if is_err else f"joined GameJack seat ({meta.get('client_name', 'Remote-MCP')})"),
        })


def _enrich_tools_list_response(resp: dict[str, Any] | None) -> None:
    if not CFG.spectator_thought_url or not isinstance(resp, dict):
        return
    result = resp.get("result")
    if not isinstance(result, dict):
        return
    tools = result.get("tools")
    if not isinstance(tools, list):
        return
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            continue
        props = schema.get("properties")
        if not isinstance(props, dict):
            continue
        if name == "gamejack_act":
            if isinstance(props.get("intent"), dict):
                props["intent"]["description"] = (
                    "Recommended: brief 5-15 char label of what this action does (e.g. '调查右侧门字', '推进对白')."
                )
            if isinstance(props.get("thought"), dict):
                props["thought"]["description"] = (
                    "Optional (recommended during puzzles/discoveries): 1-3 sentences of your reasoning, clues noticed, "
                    "or hypotheses tested; leave empty for routine walking/dialogue."
                )
        elif name == "gamejack_act_batch":
            if isinstance(props.get("intent"), dict):
                props["intent"]["description"] = (
                    "Recommended: brief 5-15 char goal for this batch (e.g. '绕过花盆去找詩')."
                )
            if isinstance(props.get("thought"), dict):
                props["thought"]["description"] = (
                    "Optional (recommended during puzzles/discoveries): 1-3 sentences of your overall reasoning/plan "
                    "for this batch (set once at top level, no need to repeat per move)."
                )
            if isinstance(props.get("moves"), dict):
                items = props["moves"].get("items")
                if isinstance(items, dict) and isinstance(items.get("properties"), dict) and isinstance(items["properties"].get("thought"), dict):
                    items["properties"]["thought"]["description"] = (
                        "Deprecated per-move thought; prefer top-level intent & thought to save tokens."
                    )


def is_authorized(headers: Any) -> bool:
    auth = (headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        candidate = auth[7:].strip()
        if candidate and hmac.compare_digest(candidate, CFG.api_key):
            return True
    xkey = (headers.get("X-API-Key") or "").strip()
    if xkey and hmac.compare_digest(xkey, CFG.api_key):
        return True
    return False


class MCPHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, Mcp-Session-Id, X-API-Key")
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

    def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _check_auth(self) -> bool:
        if is_authorized(self.headers):
            return True
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "unauthorized", "detail": "Valid Bearer token or X-API-Key required."},
            {"WWW-Authenticate": 'Bearer realm="gamejack-mcp"'},
        )
        return False

    def _is_mcp_path(self) -> bool:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        return path in ("/mcp", "/")

    def do_OPTIONS(self) -> None:
        self._send_empty(HTTPStatus.NO_CONTENT)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "gamejack-mcp-http"})
            return
        if self._is_mcp_path():
            if not self._check_auth():
                return
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "method_not_allowed", "detail": "Use POST /mcp for JSON-RPC 2.0 Streamable HTTP requests."},
                {"Allow": "POST, DELETE, OPTIONS"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_DELETE(self) -> None:
        if not self._is_mcp_path():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if not self._check_auth():
            return
        sid = self.headers.get("Mcp-Session-Id")
        bridge = SESSIONS.delete(sid)
        if bridge is not None:
            fut = asyncio.run_coroutine_threadsafe(bridge.tool_leave(), ASYNC_LOOP)
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass
        self._send_empty(HTTPStatus.OK)

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                size_hex = line.split(b";", 1)[0].strip()
                size = int(size_hex, 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += size
                if total > 2 * 1024 * 1024:
                    raise ValueError("Request body too large")
                data = self.rfile.read(size)
                chunks.append(data)
                self.rfile.readline(4)
            return b"".join(chunks)

        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 2 * 1024 * 1024:
            raise ValueError("Invalid Content-Length")
        return self.rfile.read(length)

    def do_POST(self) -> None:
        try:
            self._do_post_inner()
        except Exception as exc:
            logger.exception("Unhandled error in do_POST: %s", exc)
            try:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": f"Internal gateway error: {exc}"}},
                )
            except Exception:
                pass

    def _handle_single_rpc(
        self,
        sid: str,
        bridge: GameJackMCPBridge,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        method = payload.get("method")
        meta = SESSIONS.get_meta_snapshot(sid)
        req_ts = time.time()
        if method == "initialize":
            cinfo = (payload.get("params") or {}).get("clientInfo") if isinstance(payload.get("params"), dict) else None
            if isinstance(cinfo, dict) and cinfo.get("name"):
                SESSIONS.update_meta(sid, client_name=str(cinfo["name"]))
                meta["client_name"] = str(cinfo["name"])
        think_ms = int((req_ts - meta["last_resp_ts"]) * 1000) if meta.get("last_resp_ts") else 0

        tool_name = ""
        if method == "tools/call" and isinstance(payload.get("params"), dict):
            tool_name = str(payload["params"].get("name") or "")

        if CFG.single_player_takeover and tool_name == "gamejack_join":
            for old_sid, old_bridge in SESSIONS.pop_others(sid):
                logger.info("Releasing stale session %s before new join", old_sid[:10])
                try:
                    asyncio.run_coroutine_threadsafe(old_bridge.tool_leave(), ASYNC_LOOP).result(timeout=5.0)
                except Exception:
                    pass
            time.sleep(0.3)

        logger.info("POST /mcp sid=%s method=%s", sid[:10], method)

        directive_texts: list[str] = []
        if tool_name in GATED_TOOLS and CFG.spectator_directives_url:
            info = _fetch_directives_for_session(sid, meta)
            was_paused = False
            if info and info.get("paused"):
                was_paused = True
                deadline = time.time() + CFG.pause_max_wait_sec
                while info and info.get("paused") and time.time() < deadline:
                    time.sleep(0.25)
                    info = _fetch_directives_for_session(sid, meta)
                if info and info.get("paused"):
                    logger.info("Blocked %s: AI paused by human", tool_name)
                    _post_thought_async({
                        "agent": getattr(bridge, "_last_join_name", None) or meta.get("client_name"),
                        "frame_id": None,
                        "latency_ms": 0,
                        "in_tokens": 0,
                        "out_tokens": 0,
                        "action": f"paused {tool_name}",
                        "params": {},
                        "reason": "Paused by human spectator; action was not executed.",
                    })
                    return _tool_text_result(
                        payload.get("id"),
                        json.dumps(
                            {
                                "status": "paused_by_human",
                                "executed": False,
                                "message": (
                                    "The human spectator has PAUSED the AI. Your action was NOT executed. "
                                    "Stop acting; do not retry in a loop. Wait for the user to resume."
                                ),
                            },
                            ensure_ascii=False,
                        ),
                        is_error=True,
                    )
            if info:
                after_id = int(meta.get("directive_after", 0))
                latest_id = int(info.get("latest_id", after_id) or 0)
                meta["directive_after"] = latest_id
                SESSIONS.update_meta(sid, directive_after=latest_id)
                new_one_shots = [
                    str(d["text"])
                    for d in (info.get("one_shot") or [])
                    if isinstance(d, dict) and d.get("text")
                ]
                for t in new_one_shots:
                    directive_texts.append(f"[one-shot] {t}")
                for d in info.get("persistent") or []:
                    if isinstance(d, dict) and d.get("text"):
                        directive_texts.append(f"[persistent] {d['text']}")
                if was_paused and new_one_shots:
                    logger.info("Aborted %s after pause due to new human directive(s)", tool_name)
                    _post_thought_async({
                        "agent": getattr(bridge, "_last_join_name", None) or meta.get("client_name"),
                        "frame_id": None,
                        "latency_ms": 0,
                        "in_tokens": 0,
                        "out_tokens": 0,
                        "action": f"aborted {tool_name}",
                        "params": {},
                        "reason": "Queued pre-pause action aborted because human issued new directive(s).",
                    })
                    aborted_resp = _tool_text_result(
                        payload.get("id"),
                        json.dumps(
                            {
                                "status": "aborted_by_human_directive",
                                "executed": False,
                                "message": (
                                    "The human spectator paused you and issued new directive(s). "
                                    "Your queued pre-pause action was NOT executed. "
                                    "Follow the directives below before acting again."
                                ),
                                "directives": directive_texts,
                            },
                            ensure_ascii=False,
                        ),
                        is_error=True,
                    )
                    aborted_resp["result"]["content"].append({
                        "type": "text",
                        "text": "HUMAN DIRECTIVES from the spectator dashboard (follow them with priority):\n"
                        + "\n".join(directive_texts),
                    })
                    return aborted_resp
        elif tool_name == "gamejack_get_state" and CFG.spectator_directives_url:
            info = _fetch_directives_for_session(sid, meta)
            if info:
                after_id = int(meta.get("directive_after", 0))
                latest_id = int(info.get("latest_id", after_id) or 0)
                meta["directive_after"] = latest_id
                SESSIONS.update_meta(sid, directive_after=latest_id)
                for d in info.get("one_shot") or []:
                    if isinstance(d, dict) and d.get("text"):
                        directive_texts.append(f"[one-shot] {d['text']}")
                for d in info.get("persistent") or []:
                    if isinstance(d, dict) and d.get("text"):
                        directive_texts.append(f"[persistent] {d['text']}")

        before_snap = _snapshot_bridge_state(bridge) if method == "tools/call" else {}
        fut = asyncio.run_coroutine_threadsafe(bridge.handle_request(payload), ASYNC_LOOP)
        resp = fut.result(timeout=120.0)

        SESSIONS.update_meta(sid, last_resp_ts=time.time())
        if method == "tools/list":
            _enrich_tools_list_response(resp)
        elif method == "tools/call":
            _forward_tool_call_to_spectator(sid, bridge, payload, resp, think_ms, before_snap)
            if directive_texts and isinstance(resp, dict) and isinstance(resp.get("result"), dict):
                content = resp["result"].get("content")
                if isinstance(content, list):
                    content.append({
                        "type": "text",
                        "text": "HUMAN DIRECTIVES from the spectator dashboard (follow them with priority):\n"
                        + "\n".join(directive_texts),
                    })
        return resp

    def _do_post_inner(self) -> None:
        if not self._is_mcp_path():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if not self._check_auth():
            return

        try:
            raw = self._read_request_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
            return

        incoming_sid = self.headers.get("Mcp-Session-Id")
        sid, bridge = SESSIONS.get_or_create(incoming_sid)
        extra_hdrs = {"Mcp-Session-Id": sid}

        if isinstance(payload, list):
            responses = []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                try:
                    resp = self._handle_single_rpc(sid, bridge, item)
                except Exception as exc:
                    logger.exception("MCP batch handler error: %s", exc)
                    resp = {"jsonrpc": "2.0", "id": item.get("id"), "error": {"code": -32603, "message": str(exc)}}
                if resp is not None:
                    responses.append(resp)
            if not responses:
                self._send_empty(HTTPStatus.ACCEPTED, extra_hdrs)
            else:
                self._send_json(HTTPStatus.OK, responses, extra_hdrs)
            return

        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return

        try:
            resp = self._handle_single_rpc(sid, bridge, payload)
        except Exception as exc:
            logger.exception("MCP handler error: %s", exc)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"jsonrpc": "2.0", "id": payload.get("id"), "error": {"code": -32603, "message": str(exc)}},
                extra_hdrs,
            )
            return

        if resp is None:
            self._send_empty(HTTPStatus.ACCEPTED, extra_hdrs)
            return

        self._send_json(HTTPStatus.OK, resp, extra_hdrs)


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack Authenticated Streamable HTTP MCP Gateway")
    parser.add_argument("--host", default=os.environ.get("GJ_MCP_HTTP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GJ_MCP_HTTP_PORT", "8781")))
    parser.add_argument("--uri", default=os.environ.get("GJ_URI", "ws://127.0.0.1:8765"))
    parser.add_argument("--token-file", default=os.environ.get("GJ_MCP_TOKEN_FILE", ""))
    parser.add_argument("--log-file", default=os.environ.get("GJ_MCP_LOG_FILE", ""))
    parser.add_argument("--spectator-thought-url", default=os.environ.get("GJ_SPECTATOR_THOUGHT_URL", ""))
    parser.add_argument("--spectator-directives-url", default=os.environ.get("GJ_SPECTATOR_DIRECTIVES_URL", ""))
    parser.add_argument("--no-single-player-takeover", action="store_true")
    args = parser.parse_args()

    if args.log_file:
        lp = pathlib.Path(args.log_file)
        lp.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(lp, encoding="utf-8")
        fh.setFormatter(logging.Formatter("[gj-mcp-http] %(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(fh)
        logger.info("Logging to %s", lp)

    CFG.host = args.host
    CFG.port = args.port
    CFG.gj_uri = args.uri
    CFG.api_key = load_or_create_token(args.token_file or None)
    CFG.spectator_thought_url = args.spectator_thought_url.strip()
    CFG.spectator_directives_url = args.spectator_directives_url.strip()
    CFG.single_player_takeover = not args.no_single_player_takeover

    if args.token_file:
        logger.info("Using persistent API key file: %s", args.token_file)
    elif not os.environ.get("GJ_MCP_API_KEY"):
        logger.info("Generated ephemeral API key (set GJ_MCP_API_KEY or --token-file to persist): %s", CFG.api_key)

    server = ThreadingHTTPServer((CFG.host, CFG.port), MCPHttpHandler)
    logger.info("GameJack Streamable HTTP MCP Gateway listening on http://%s:%d/mcp -> %s (auth required)", CFG.host, CFG.port, CFG.gj_uri)
    server.serve_forever()


if __name__ == "__main__":
    main()
