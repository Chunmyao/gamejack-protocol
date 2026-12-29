"""GameJack (GJ) v0.4 (0.x) — Standalone Black-Box Conformance Checker.

Language-agnostic protocol verifier: connects to ANY live GameJack 0.x
WebSocket server (Python, Node.js, Go, Rust, Unity, UE5, etc.) using ONLY the
public wire protocol — zero imports from game source code or repo internals.

Dependencies: Python stdlib + `websockets`.

Usage:
    # Single-player game (e.g. 5x5 Blind Dungeon)
    python conformance/check_server.py --uri ws://127.0.0.1:8765 --players 1

    # Two-player game (e.g. Splendor)
    python conformance/check_server.py --uri ws://127.0.0.1:8765 --players 2
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import secrets
import sys
from dataclasses import dataclass
from typing import Any

import websockets

ALLOWED_URGENCIES = {"interrupt", "normal", "background"}
ALLOWED_TRUST = {"system", "player_speech"}
FORBIDDEN_KEY_PREFIXES = ("omniscient_", "debug_", "_internal_")


def _walk_keys(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(str(k))
            found |= _walk_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            found |= _walk_keys(item)
    return found


def _is_v0_version(ver: Any) -> bool:
    if not isinstance(ver, str):
        return False
    parts = ver.strip().split(".")
    return len(parts) == 2 and parts[0] == "0" and parts[1].isdigit()


def _sample_param(spec: dict[str, Any], rng: random.Random) -> Any:
    ptype = spec.get("type", "string")
    if ptype == "int":
        lo = int(spec.get("min", 0))
        hi = int(spec.get("max", lo))
        return rng.randint(lo, max(lo, hi))
    if ptype == "float":
        lo_f = float(spec.get("min", 0.0))
        hi_f = float(spec.get("max", lo_f))
        return round(rng.uniform(lo_f, max(lo_f, hi_f)), 2)
    if ptype == "bool":
        return rng.choice([True, False])
    if ptype == "enum":
        values = list(spec.get("values") or [])
        return rng.choice(values) if values else ""
    if ptype == "int[]":
        min_n = int(spec.get("min_items", 1))
        max_n = int(spec.get("max_items", max(min_n, 1)))
        count = rng.randint(min_n, max(min_n, max_n))
        lo = int(spec.get("item_min", spec.get("min", 0)))
        hi = int(spec.get("item_max", spec.get("max", lo + count)))
        pool = list(range(lo, max(lo, hi) + 1))
        if spec.get("unique_items") or count <= len(pool):
            return rng.sample(pool, min(count, len(pool)))
        return [rng.choice(pool) for _ in range(count)]
    if ptype == "string[]":
        min_n = int(spec.get("min_items", 1))
        max_n = int(spec.get("max_items", max(min_n, 1)))
        count = rng.randint(min_n, max(min_n, max_n))
        values = list(spec.get("values") or ["a", "b", "c"])
        if spec.get("unique_items") or count <= len(values):
            return rng.sample(values, min(count, len(values)))
        return [rng.choice(values) for _ in range(count)]
    if ptype == "object":
        sub = spec.get("fields") or spec.get("properties") or {}
        out: dict[str, Any] = {}
        if isinstance(sub, dict):
            for sk, sv in sub.items():
                if isinstance(sv, dict) and not sv.get("optional", False):
                    out[sk] = _sample_param(sv, rng)
        return out
    return "gj_probe"


def _sample_action(
    available_actions: list[dict[str, Any]],
    rng: random.Random,
) -> tuple[str, dict[str, Any]]:
    chosen = rng.choice(available_actions)
    params: dict[str, Any] = {}
    for pname, spec in (chosen.get("params") or {}).items():
        if isinstance(spec, dict) and not spec.get("optional", False):
            params[pname] = _sample_param(spec, rng)
    return chosen["action"], params


def _validate_anim_progress(obj: Any, label: str) -> None:
    if isinstance(obj, dict):
        if "anim_progress" in obj and obj["anim_progress"] is not None:
            val = obj["anim_progress"]
            assert isinstance(val, (int, float)) and not isinstance(val, bool), (
                f"{label}: anim_progress must be number, got {val!r}"
            )
            assert 0.0 <= float(val) <= 1.0, f"{label}: anim_progress out of [0.0, 1.0]: {val}"
        for v in obj.values():
            _validate_anim_progress(v, label)
    elif isinstance(obj, list):
        for item in obj:
            _validate_anim_progress(item, label)


def _validate_v03_optional_fields(frame: dict[str, Any], label: str) -> None:
    world = frame.get("world") or {}
    if "is_realtime" in world:
        assert isinstance(world["is_realtime"], bool), f"{label}: world.is_realtime must be bool"
    if "step_gated" in world:
        assert isinstance(world["step_gated"], bool), f"{label}: world.step_gated must be bool"
        if world["step_gated"] is True:
            assert world.get("is_realtime") is True, (
                f"{label}: world.step_gated=true requires world.is_realtime=true"
            )
            sd = world.get("step_duration_ms")
            assert isinstance(sd, int) and not isinstance(sd, bool) and sd > 0, (
                f"{label}: world.step_gated=true requires positive int world.step_duration_ms, got {sd!r}"
            )
    if "step_duration_ms" in world:
        sd = world["step_duration_ms"]
        assert isinstance(sd, int) and not isinstance(sd, bool) and sd > 0, (
            f"{label}: world.step_duration_ms must be positive int, got {sd!r}"
        )
    for clk in ("frame_time_ms", "game_time_ms", "level_time_ms"):
        if clk in world and world[clk] is not None:
            cv = world[clk]
            assert isinstance(cv, int) and not isinstance(cv, bool) and cv >= 0, (
                f"{label}: world.{clk} must be non-negative int, got {cv!r}"
            )
    if "stale" in world:
        assert isinstance(world["stale"], bool), f"{label}: world.stale must be bool"
    if world.get("mode") == "transition" and "stale" in world:
        assert world["stale"] is True, f"{label}: world.mode='transition' must not set world.stale=false"
    _validate_anim_progress(world, label)


def _validate_frame_structure(frame: dict[str, Any], label: str) -> None:
    required = ("type", "frame_id", "self", "world", "available_actions")
    for key in required:
        assert key in frame, f"{label}: missing required field '{key}'"
    assert frame["type"] == "semantic_frame", f"{label}: unexpected type {frame['type']!r}"
    if "protocol" in frame:
        assert _is_v0_version(frame["protocol"]), f"{label}: expected protocol '0.x', got {frame['protocol']!r}"
    assert isinstance(frame["frame_id"], int) and not isinstance(frame["frame_id"], bool), (
        f"{label}: frame_id must be integer"
    )
    assert isinstance(frame["self"], dict), f"{label}: self must be object"
    assert "id" in frame["self"], f"{label}: self missing 'id'"
    if "private" in frame["self"]:
        assert isinstance(frame["self"]["private"], dict), f"{label}: self.private must be object"
    if "public" in frame["self"]:
        assert isinstance(frame["self"]["public"], dict), f"{label}: self.public must be object"
    assert isinstance(frame["world"], dict) and "status" in frame["world"], (
        f"{label}: world must be object containing 'status'"
    )
    events = frame.get("events", [])
    assert isinstance(events, list), f"{label}: events must be array"
    for ev in events:
        urgency = ev.get("urgency", "normal")
        trust = ev.get("trust", "system")
        assert urgency in ALLOWED_URGENCIES, f"{label}: illegal urgency {urgency!r}"
        assert trust in ALLOWED_TRUST, f"{label}: illegal trust {trust!r}"
        if trust == "player_speech":
            assert ev.get("from"), f"{label}: player_speech event missing 'from'"
    assert isinstance(frame["available_actions"], list), f"{label}: available_actions must be array"

    keys = _walk_keys(frame)
    assert "seed" not in keys, f"{label}: 'seed' MUST NOT appear in live semantic_frame"
    assert "thought" not in keys, f"{label}: non-core 'thought' MUST NOT appear in semantic_frame"
    assert "rules_summary" not in frame, f"{label}: 'rules_summary' should be sent once in joined, not repeated per frame"
    if frame.get("spectator_view") != "omniscient":
        assert "god_view" not in frame, f"{label}: 'god_view' MUST NOT appear in player/public semantic_frame"
        leaked_prefixes = sorted(k for k in keys if k.startswith(FORBIDDEN_KEY_PREFIXES))
        assert not leaked_prefixes, f"{label}: internal/omniscient keys leaked: {leaked_prefixes}"
    _validate_v03_optional_fields(frame, label)


@dataclass
class SeatSession:
    ws: Any
    seat_id: str
    seat_token: str
    joined: dict[str, Any]
    frame: dict[str, Any]


async def _recv_json(ws: Any, timeout: float) -> dict[str, Any]:
    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
    data = json.loads(raw)
    assert isinstance(data, dict), f"Expected JSON object, got {type(data)}"
    return data


async def _drain_until_playing(ws: Any, timeout: float) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_frame: dict[str, Any] | None = None
    while loop.time() < deadline:
        remaining = max(0.2, deadline - loop.time())
        msg = await _recv_json(ws, remaining)
        if msg.get("type") == "semantic_frame":
            last_frame = msg
            if (msg.get("world") or {}).get("status") == "playing" or msg.get("available_actions"):
                return msg
    assert last_frame is not None, "Timed out waiting for initial semantic_frame"
    return last_frame


class Reporter:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.skipped = 0

    def ok(self, name: str, detail: str = "") -> None:
        self.passed += 1
        suffix = f" — {detail}" if detail else ""
        print(f"[PASS] {name}{suffix}")

    def fail(self, name: str, reason: str) -> None:
        self.failed += 1
        print(f"[FAIL] {name} — {reason}")

    def skip(self, name: str, reason: str) -> None:
        self.skipped += 1
        print(f"[SKIP] {name} — {reason}")


async def run_checks(
    uri: str,
    players: int,
    skip_spectate: bool,
    timeout: float,
    check_v03: bool = False,
    skip_origin_check: bool = False,
) -> int:
    rng = random.Random(2026)
    rep = Reporter()
    seats: list[SeatSession] = []

    print(f"GameJack (GJ) 0.x Black-Box Conformance Checker -> {uri} (players={players})")
    print("-" * 72)

    try:
        # Check 1: Version mismatch rejection
        try:
            async with websockets.connect(uri, proxy=None) as ws_probe:
                await ws_probe.send(
                    json.dumps({"type": "join", "protocol": "99.0", "name": "GJ-VersionProbe"})
                )
                reply = await _recv_json(ws_probe, timeout)
                assert reply.get("type") == "error", f"Expected type='error', got {reply}"
            rep.ok("1. 版本协商拒门", f"protocol=99.0 被拒绝 ({reply.get('error', 'error')})")
        except Exception as exc:
            rep.fail("1. 版本协商拒门", str(exc))

        # Check 2: Handshake, frame schema & anti-leak
        try:
            for idx in range(players):
                ws = await websockets.connect(uri, proxy=None)
                await ws.send(
                    json.dumps({"type": "join", "protocol": "0.2", "name": f"GJ-P{idx + 1}"})
                )
                joined = await _recv_json(ws, timeout)
                assert joined.get("type") == "joined", f"Seat {idx + 1} expected joined, got {joined}"
                assert _is_v0_version(joined.get("protocol")), f"Expected protocol '0.x', got {joined.get('protocol')!r}"
                assert isinstance(joined.get("seat_id"), str) and joined["seat_id"], "Missing seat_id"
                assert isinstance(joined.get("seat_token"), str) and joined["seat_token"], "Missing seat_token"
                seats.append(
                    SeatSession(
                        ws=ws,
                        seat_id=joined["seat_id"],
                        seat_token=joined["seat_token"],
                        joined=joined,
                        frame={},
                    )
                )

            for s in seats:
                s.frame = await _drain_until_playing(s.ws, timeout)
                _validate_frame_structure(s.frame, s.seat_id)

            active_seats = [s for s in seats if s.frame.get("available_actions")]
            assert len(active_seats) >= 1, "No seat received non-empty available_actions after game start"
            for s in seats:
                active_id = (s.frame.get("world") or {}).get("active_seat")
                if active_id and s.seat_id != active_id:
                    assert s.frame["available_actions"] == [], f"Inactive seat {s.seat_id} must get []"

            rules_flag = "含 rules_summary" if seats[0].joined.get("rules_summary") else "无 rules_summary (可选)"
            rep.ok("2. 握手、帧信封结构与防泄密", f"{players} 座位就绪，无 seed/thought 泄漏，{rules_flag}")
        except Exception as exc:
            rep.fail("2. 握手、帧信封结构与防泄密", str(exc))
            print("-" * 72)
            print(f"Report: {rep.passed} passed, {rep.skipped} skipped, {rep.failed} failed")
            return 1

        active = next(s for s in seats if s.frame.get("available_actions"))
        inactive = next((s for s in seats if s is not active), None)

        # Check 3: Minimal 5 error codes
        err_ok: list[str] = []
        err_issues: list[str] = []

        async def _probe_error(
            session: SeatSession,
            payload: dict[str, Any],
            expected_code: str,
        ) -> None:
            await session.ws.send(json.dumps(payload))
            ack = await _recv_json(session.ws, timeout)
            if ack.get("type") == "action_ack" and ack.get("ok") is False and ack.get("error") == expected_code:
                err_ok.append(expected_code)
            else:
                err_issues.append(f"expected {expected_code}, got {ack}")

        try:
            await _probe_error(
                active,
                {
                    "type": "semantic_action",
                    "seat_token": "tok_forged_gj_probe",
                    "action_id": "chk_err_seat",
                    "frame_id": active.frame["frame_id"],
                    "action": active.frame["available_actions"][0]["action"],
                    "params": {},
                },
                "seat_invalid",
            )
            await _probe_error(
                active,
                {
                    "type": "semantic_action",
                    "seat_token": active.seat_token,
                    "action_id": "chk_err_stale",
                    "frame_id": active.frame["frame_id"] + 999,
                    "action": active.frame["available_actions"][0]["action"],
                    "params": {},
                },
                "stale_frame",
            )
            await _probe_error(
                active,
                {
                    "type": "semantic_action",
                    "seat_token": active.seat_token,
                    "action_id": "chk_err_illegal",
                    "frame_id": active.frame["frame_id"],
                    "action": "__gj_illegal_action__",
                    "params": {},
                },
                "illegal_action",
            )

            req_param_act = next(
                (
                    a
                    for a in active.frame["available_actions"]
                    if any(
                        isinstance(sp, dict) and not sp.get("optional", False)
                        for sp in (a.get("params") or {}).values()
                    )
                ),
                None,
            )
            if req_param_act is not None:
                await _probe_error(
                    active,
                    {
                        "type": "semantic_action",
                        "seat_token": active.seat_token,
                        "action_id": "chk_err_params",
                        "frame_id": active.frame["frame_id"],
                        "action": req_param_act["action"],
                        "params": {},
                    },
                    "invalid_params",
                )

            if inactive is not None:
                await _probe_error(
                    inactive,
                    {
                        "type": "semantic_action",
                        "seat_token": inactive.seat_token,
                        "action_id": "chk_err_turn",
                        "frame_id": inactive.frame["frame_id"],
                        "action": active.frame["available_actions"][0]["action"],
                        "params": {},
                    },
                    "not_your_turn",
                )

            if err_issues:
                rep.fail("3. 最小错误码集", "; ".join(err_issues))
            else:
                skipped_note = ""
                if req_param_act is None:
                    skipped_note += " (当前无必填参数动作，跳过 invalid_params)"
                if inactive is None:
                    skipped_note += " (单人游戏，跳过 not_your_turn)"
                rep.ok("3. 最小错误码集", f"已校验 {err_ok}{skipped_note}")
        except Exception as exc:
            rep.fail("3. 最小错误码集", str(exc))

        # Check 4: Action idempotency (duplicate: true)
        try:
            accepted_msg: dict[str, Any] | None = None
            for attempt in range(5):
                act_name, act_params = _sample_action(active.frame["available_actions"], rng)
                aid = f"chk_idem_{secrets.token_hex(4)}_{attempt + 1:03d}"
                candidate = {
                    "type": "semantic_action",
                    "seat_token": active.seat_token,
                    "action_id": aid,
                    "frame_id": active.frame["frame_id"],
                    "action": act_name,
                    "params": act_params,
                }
                await active.ws.send(json.dumps(candidate))
                ack = await _recv_json(active.ws, timeout)
                if ack.get("type") == "action_ack" and ack.get("ok") is True and ack.get("action_id") == aid:
                    accepted_msg = candidate
                    break
            assert accepted_msg is not None, "Could not execute a valid action within 5 sampled attempts"

            # Drain updated semantic_frame on every seat so frame_ids stay synced
            for s in seats:
                nxt = await _recv_json(s.ws, timeout)
                assert nxt.get("type") == "semantic_frame", f"{s.seat_id} expected frame after valid move, got {nxt}"
                _validate_frame_structure(nxt, f"{s.seat_id} (after move)")
                s.frame = nxt

            # Resend EXACT same action_id -> expect duplicate: true and NO extra frame
            await active.ws.send(json.dumps(accepted_msg))
            dup_ack = await _recv_json(active.ws, timeout)
            assert dup_ack.get("type") == "action_ack", f"Expected action_ack, got {dup_ack}"
            assert dup_ack.get("action_id") == accepted_msg["action_id"]
            assert dup_ack.get("ok") is True
            assert dup_ack.get("duplicate") is True, f"Expected duplicate=true, got {dup_ack}"

            try:
                extra = await asyncio.wait_for(active.ws.recv(), timeout=0.35)
                raise AssertionError(f"Unexpected extra message after duplicate action_id: {extra}")
            except TimeoutError:
                pass

            rep.ok("4. 动作幂等防重 (action_id)", f"重复提交 {accepted_msg['action_id']} 返回 duplicate=true 且未重复推帧")
        except Exception as exc:
            rep.fail("4. 动作幂等防重 (action_id)", str(exc))

        # Check 5: Reconnect takeover via seat_token
        try:
            s0 = seats[0]
            old_ws = s0.ws
            expected_fid = s0.frame["frame_id"]
            new_ws = await websockets.connect(uri, proxy=None)
            await new_ws.send(
                json.dumps(
                    {
                        "type": "join",
                        "protocol": "0.2",
                        "name": "GJ-Reconnect",
                        "seat_token": s0.seat_token,
                    }
                )
            )
            re_joined = await _recv_json(new_ws, timeout)
            assert re_joined.get("type") == "joined", f"Expected joined on reconnect, got {re_joined}"
            assert re_joined.get("seat_id") == s0.seat_id
            assert re_joined.get("seat_token") == s0.seat_token
            snap = await _recv_json(new_ws, timeout)
            assert snap.get("type") == "semantic_frame", f"Expected snapshot frame, got {snap}"
            assert snap.get("frame_id") == expected_fid, (
                f"Expected reconnect snapshot frame_id={expected_fid}, got {snap.get('frame_id')}"
            )
            _validate_frame_structure(snap, f"{s0.seat_id} (reconnect snapshot)")
            s0.ws = new_ws
            s0.frame = snap

            try:
                await asyncio.wait_for(old_ws.recv(), timeout=2.0)
                raise AssertionError("Old WebSocket connection was NOT closed on reconnect takeover!")
            except websockets.ConnectionClosed:
                pass

            rep.ok("5. 断线重连顶号接管", f"{s0.seat_id} 旧连接已断开，新连接收到同 frame_id={expected_fid} 快照")
        except Exception as exc:
            rep.fail("5. 断线重连顶号接管", str(exc))

        # Check 6: Public spectator isolation & read-only enforcement
        if skip_spectate:
            rep.skip("6. 公开观战隔离与只读", "已通过 --skip-spectate 跳过")
        else:
            try:
                async with websockets.connect(uri, proxy=None) as ws_spec:
                    await ws_spec.send(
                        json.dumps(
                            {
                                "type": "spectate",
                                "protocol": "0.2",
                                "name": "GJ-SpecProbe",
                                "spectator_view": "public",
                            }
                        )
                    )
                    spec_ack = await _recv_json(ws_spec, timeout)
                    if spec_ack.get("type") == "error":
                        rep.skip("6. 公开观战隔离与只读", f"服务端未开放公开观战 ({spec_ack.get('error')})")
                    else:
                        assert spec_ack.get("type") == "spectating", f"Expected spectating, got {spec_ack}"
                        assert spec_ack.get("spectator_view") == "public"
                        try:
                            spec_frame = await _recv_json(ws_spec, 1.0)
                            if spec_frame.get("type") == "semantic_frame":
                                assert spec_frame.get("available_actions") == [], "Spectator must have [] actions"
                                assert "god_view" not in spec_frame, "Public spectator MUST NOT receive god_view"
                                skeys = _walk_keys(spec_frame)
                                assert "seed" not in skeys, "Public spectator MUST NOT receive seed"
                                assert "thought" not in skeys, "Public spectator MUST NOT receive thought"
                                leaked = sorted(k for k in skeys if k.startswith(FORBIDDEN_KEY_PREFIXES))
                                assert not leaked, f"Public spectator leaked forbidden keys: {leaked}"
                        except TimeoutError:
                            pass

                        await ws_spec.send(
                            json.dumps(
                                {
                                    "type": "semantic_action",
                                    "seat_token": "none",
                                    "action_id": "chk_spec_illegal",
                                    "frame_id": 0,
                                    "action": "noop",
                                    "params": {},
                                }
                            )
                        )
                        spec_err = await _recv_json(ws_spec, timeout)
                        assert spec_err.get("type") == "error", f"Expected error for spectator action, got {spec_err}"
                        rep.ok("6. 公开观战隔离与只读", "无 god_view/seed/thought，只读拦截正常")
            except Exception as exc:
                rep.fail("6. 公开观战隔离与只读", str(exc))

        # Check 7: Multiplayer opponent view check
        if players < 2:
            rep.skip("7. 多人对手视图字段检查", "单人游戏不适用")
        else:
            try:
                for s in seats:
                    opps = (s.frame.get("world") or {}).get("opponents") or []
                    for opp in opps:
                        okeys = _walk_keys(opp)
                        assert "private" not in okeys, f"{s.seat_id} opponent leaked 'private'"
                        assert "seed" not in okeys, f"{s.seat_id} opponent leaked 'seed'"
                rep.ok("7. 多人对手视图字段检查", "所有座位 world.opponents 不含 private / seed")
            except Exception as exc:
                rep.fail("7. 多人对手视图字段检查", str(exc))

        # Check 8: v0.3+ Realtime step-gated & on-demand get_state
        s0 = seats[0]
        world0 = s0.frame.get("world") or {}
        is_rt = world0.get("is_realtime") is True
        if not is_rt and not check_v03:
            rep.skip(
                "8. v0.3 实时步进与主动拉帧",
                "非实时回合制服务端，跳过 v0.3 扩展探测 (可加 --check-v03 强制检查)",
            )
        else:
            try:
                _validate_v03_optional_fields(s0.frame, f"{s0.seat_id} (v0.3)")
                prev_fid = s0.frame["frame_id"]
                await s0.ws.send(json.dumps({"type": "get_state", "seat_token": s0.seat_token}))
                pulled = await _recv_json(s0.ws, timeout)
                assert pulled.get("type") == "semantic_frame", (
                    f"Expected semantic_frame from get_state, got {pulled}"
                )
                assert pulled.get("frame_id", -1) >= prev_fid, (
                    f"get_state returned older frame_id {pulled.get('frame_id')} < {prev_fid}"
                )
                _validate_frame_structure(pulled, f"{s0.seat_id} (get_state)")
                s0.frame = pulled

                # Forged seat_token on get_state MUST NOT return a semantic_frame
                await s0.ws.send(json.dumps({"type": "get_state", "seat_token": "tok_forged_gj_probe"}))
                forged_reply = await _recv_json(s0.ws, timeout)
                assert forged_reply.get("type") != "semantic_frame", (
                    f"Forged get_state leaked semantic_frame: {forged_reply}"
                )

                mode_desc = (
                    f"step_gated={world0.get('step_gated')} step_ms={world0.get('step_duration_ms')}"
                    if is_rt
                    else "forced --check-v03"
                )
                rep.ok(
                    "8. v0.3 实时步进与主动拉帧",
                    f"get_state 拉帧正常 (frame_id={pulled['frame_id']}), 伪造令牌已拦截 ({mode_desc})",
                )
            except Exception as exc:
                rep.fail("8. v0.3 实时步进与主动拉帧", str(exc))

        # Check 9: Security defaults (omniscient off by default, seat takeover guard, Origin check)
        try:
            notes: list[str] = []
            # 9a) Unauthenticated omniscient spectate must be denied or downgraded to public
            if not skip_spectate:
                async with websockets.connect(uri, proxy=None) as ws_omni:
                    await ws_omni.send(
                        json.dumps(
                            {
                                "type": "spectate",
                                "protocol": "0.2",
                                "name": "GJ-OmniProbe",
                                "spectator_view": "omniscient",
                            }
                        )
                    )
                    omni_ack = await _recv_json(ws_omni, timeout)
                    if omni_ack.get("type") == "spectating":
                        assert omni_ack.get("spectator_view") != "omniscient", (
                            f"Unauthenticated omniscient spectate MUST NOT be granted by default: {omni_ack}"
                        )
                        notes.append("全知观战已降级为 public")
                    else:
                        assert omni_ack.get("type") == "error", f"Unexpected omniscient response: {omni_ack}"
                        notes.append(f"全知观战默认拒收 ({omni_ack.get('error')})")

            # 9b) Unauthenticated join while seats are online must be rejected (seat_occupied / room_full)
            async with websockets.connect(uri, proxy=None) as ws_hijack:
                await ws_hijack.send(json.dumps({"type": "join", "protocol": "0.2", "name": "GJ-HijackProbe"}))
                hj_ack = await _recv_json(ws_hijack, timeout)
                assert hj_ack.get("type") == "error", (
                    f"Unauthenticated join while seat is active MUST be rejected, got {hj_ack}"
                )
                notes.append(f"无凭证顶号已拦截 ({hj_ack.get('error')})")

            # 9c) Cross-origin browser WebSocket upgrade must be rejected (403)
            if not skip_origin_check:
                rejected_origin = False
                try:
                    async with websockets.connect(
                        uri,
                        proxy=None,
                        origin=websockets.Origin("https://evil.example"),
                    ) as _ws_evil:
                        pass
                except Exception:
                    rejected_origin = True
                assert rejected_origin, "Cross-origin WebSocket upgrade (Origin: https://evil.example) MUST be rejected!"
                notes.append("跨站 Origin 已拦截")
            else:
                notes.append("Origin 检查已跳过")

            rep.ok("9. 安全默认值（禁全知/防顶号/Origin）", ", ".join(notes))
        except Exception as exc:
            rep.fail("9. 安全默认值（禁全知/防顶号/Origin）", str(exc))
    finally:
        for s in seats:
            try:
                await s.ws.close()
            except Exception:
                pass

    print("-" * 72)
    print(f"Report: {rep.passed} passed, {rep.skipped} skipped, {rep.failed} failed")
    return 0 if rep.failed == 0 else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack v0.2 / v0.3 / v0.4 Black-Box Conformance Checker")
    parser.add_argument("--uri", default="ws://127.0.0.1:8765", help="Target GameJack WebSocket URI")
    parser.add_argument("--players", type=int, default=1, help="Number of players required to start (default: 1)")
    parser.add_argument("--skip-spectate", action="store_true", help="Skip public spectator probe")
    parser.add_argument("--skip-origin-check", action="store_true", help="Skip cross-origin WebSocket upgrade check")
    parser.add_argument("--check-v03", action="store_true", help="Force v0.3 get_state & realtime checks")
    parser.add_argument("--timeout", type=float, default=5.0, help="Per-message timeout in seconds (default: 5.0)")
    args = parser.parse_args()
    code = asyncio.run(
        run_checks(
            uri=args.uri,
            players=max(1, args.players),
            skip_spectate=args.skip_spectate,
            timeout=args.timeout,
            check_v03=args.check_v03,
            skip_origin_check=args.skip_origin_check,
        )
    )
    sys.exit(code)


if __name__ == "__main__":
    main()
