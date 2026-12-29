"""GameJack (GJ) v0.3 Realtime Step-Gated, Strict Isolation & HTTP MCP Gateway Test Suite.

Run directly:
    .venv/bin/python conformance/test_v03_realtime_and_gateway.py
"""

from __future__ import annotations

import asyncio
import http.client
import json
import secrets
import sys
import threading
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import websockets
from websockets.datastructures import Headers
from websockets.http11 import Response

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from conformance.check_server import _validate_frame_structure, run_checks
import mcp_http_gateway as gw
from mcp_bridge import GameJackMCPBridge


class MockRealtimeV03Server:
    """Minimal compliant v0.2 + v0.3-draft step-gated realtime WebSocket server."""

    def __init__(self) -> None:
        self.seat_id = "player_1"
        self.seat_token: str | None = None
        self.seat_ws: Any = None
        self.frame_id = 0
        self.game_time_ms = 0
        self.level_time_ms = 0
        self.pos = [3, 3]
        self.step_duration_ms = 250
        self.ack_cache: dict[str, dict[str, Any]] = {}
        self.get_state_calls = 0
        self.next_interrupt = False
        self.in_transition = False

    def _build_frame(self, spectator: bool = False) -> dict[str, Any]:
        world: dict[str, Any] = {
            "status": "waiting" if self.in_transition else "playing",
            "mode": "transition" if self.in_transition else "boss_realtime",
            "is_realtime": True,
            "step_gated": True,
            "step_duration_ms": self.step_duration_ms,
            "frame_time_ms": self.game_time_ms,
            "game_time_ms": self.game_time_ms,
            "level_time_ms": self.level_time_ms,
            "stale": self.in_transition,
            "environment_motion": {
                "arena_scroll": "down",
                "standing_player_drift_relative_to_screen": "up",
                "active": True,
            },
            "grid": {
                "width": 7,
                "height": 7,
                "rows": ["......."] * 7,
            },
            "entities": [{"kind": "player", "x": self.pos[0], "y": self.pos[1]}],
            "hazards": [
                {
                    "kind": "sin_chain",
                    "span": "full_column",
                    "affected_column": 2,
                    "state": "telegraph",
                    "ms_until_active": 500,
                    "anim_phase": "charging",
                    "anim_progress": 0.5,
                }
            ],
        }
        if self.in_transition:
            world["transition_reason"] = "stage_cutscene"

        events: list[dict[str, Any]] = []
        if self.next_interrupt:
            events.append(
                {
                    "urgency": "interrupt",
                    "trust": "system",
                    "text": "Boss phase shifted!",
                    "data": {"phase": 2},
                }
            )
            self.next_interrupt = False
        else:
            events.append(
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": f"Step ready at t={self.game_time_ms}ms",
                }
            )

        actions: list[dict[str, Any]] = []
        if not spectator and not self.in_transition:
            actions = [
                {
                    "action": "move",
                    "label": "移动",
                    "desc": "向指定方向移动一格并推进一拍",
                    "params": {
                        "direction": {
                            "type": "enum",
                            "values": ["up", "down", "left", "right"],
                        }
                    },
                },
                {
                    "action": "wait",
                    "label": "等待",
                    "desc": "原地等待一拍（250ms）",
                    "params": {},
                },
            ]

        frame: dict[str, Any] = {
            "type": "semantic_frame",
            "protocol": "0.2",
            "frame_id": self.frame_id,
            "summary_text": f"Pos=({self.pos[0]},{self.pos[1]}) t={self.game_time_ms}ms",
            "self": {
                "id": "spectator" if spectator else self.seat_id,
                "private": {},
                "public": {"x": self.pos[0], "y": self.pos[1], "hearts": 4},
            },
            "world": world,
            "events": events,
            "available_actions": actions,
        }
        if spectator:
            frame["spectator"] = True
            frame["spectator_view"] = "public"
        return frame

    async def process_request(self, _connection: Any, request: Any) -> Response | None:
        if request.headers.get("Upgrade", "").lower() == "websocket":
            origin = (request.headers.get("Origin") or "").strip()
            if origin:
                parsed = urllib.parse.urlparse(origin)
                if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
                    return Response(403, "Forbidden", Headers([("Content-Type", "text/plain")]), b"Forbidden Origin")
        return None

    async def handle(self, ws: Any) -> None:
        is_spectator = False
        try:
            raw_first = await ws.recv()
            first = json.loads(raw_first)
        except Exception:
            return

        mtype = first.get("type")
        proto = str(first.get("protocol") or "0.2")
        if not proto.startswith("0."):
            await ws.send(json.dumps({"type": "error", "error": "version_mismatch", "detail": proto}))
            return

        if mtype == "spectate":
            is_spectator = True
            view = "public"
            await ws.send(json.dumps({"type": "spectating", "protocol": "0.2", "spectator_view": view}))
            await ws.send(json.dumps(self._build_frame(spectator=True)))
        elif mtype == "join":
            req_tok = first.get("seat_token")
            if req_tok and self.seat_token and req_tok == self.seat_token:
                old = self.seat_ws
                self.seat_ws = ws
                if old is not None and old is not ws:
                    try:
                        await old.close(code=4001, reason="reconnected")
                    except Exception:
                        pass
            else:
                old = self.seat_ws
                if old is not None and old is not ws and getattr(old, "close_code", None) is None:
                    await ws.send(json.dumps({"type": "error", "error": "seat_occupied"}))
                    return
                self.seat_token = f"tok_{secrets.token_hex(8)}"
                self.seat_ws = ws
            await ws.send(
                json.dumps(
                    {
                        "type": "joined",
                        "protocol": "0.2",
                        "seat_id": self.seat_id,
                        "seat_token": self.seat_token,
                        "rules_summary": "Mock v0.3 step-gated realtime arena.",
                    }
                )
            )
            await ws.send(json.dumps(self._build_frame(spectator=False)))
        else:
            await ws.send(json.dumps({"type": "error", "error": "invalid_handshake"}))
            return

        try:
            async for raw in ws:
                msg = json.loads(raw)
                t = msg.get("type")
                if is_spectator:
                    await ws.send(json.dumps({"type": "error", "error": "spectator_read_only"}))
                    continue

                if t == "get_state":
                    if msg.get("seat_token") != self.seat_token:
                        await ws.send(json.dumps({"type": "error", "error": "seat_invalid"}))
                        continue
                    self.get_state_calls += 1
                    self.frame_id += 1
                    await ws.send(json.dumps(self._build_frame(spectator=False)))
                    continue

                if t != "semantic_action":
                    await ws.send(json.dumps({"type": "error", "error": "unknown_message"}))
                    continue

                aid = msg.get("action_id") or ""
                if aid in self.ack_cache:
                    dup = dict(self.ack_cache[aid])
                    dup["duplicate"] = True
                    await ws.send(json.dumps(dup))
                    continue

                if msg.get("seat_token") != self.seat_token:
                    await ws.send(
                        json.dumps({"type": "action_ack", "action_id": aid, "ok": False, "error": "seat_invalid"})
                    )
                    continue
                if msg.get("frame_id") != self.frame_id:
                    await ws.send(
                        json.dumps({"type": "action_ack", "action_id": aid, "ok": False, "error": "stale_frame"})
                    )
                    continue

                action = msg.get("action")
                params = msg.get("params") or {}
                if action not in ("move", "wait"):
                    await ws.send(
                        json.dumps({"type": "action_ack", "action_id": aid, "ok": False, "error": "illegal_action"})
                    )
                    continue
                if action == "move":
                    direction = params.get("direction")
                    if direction not in ("up", "down", "left", "right"):
                        await ws.send(
                            json.dumps(
                                {"type": "action_ack", "action_id": aid, "ok": False, "error": "invalid_params"}
                            )
                        )
                        continue
                    dx, dy = {"up": (0, 1), "down": (0, -1), "left": (-1, 0), "right": (1, 0)}[direction]
                    self.pos[0] = max(0, min(6, self.pos[0] + dx))
                    self.pos[1] = max(0, min(6, self.pos[1] + dy))

                ack = {"type": "action_ack", "action_id": aid, "ok": True}
                self.ack_cache[aid] = ack
                await ws.send(json.dumps(ack))

                self.frame_id += 1
                self.game_time_ms += self.step_duration_ms
                self.level_time_ms += self.step_duration_ms
                await ws.send(json.dumps(self._build_frame(spectator=False)))
        except websockets.ConnectionClosed:
            pass
        finally:
            if self.seat_ws is ws:
                self.seat_ws = None


@asynccontextmanager
async def _run_mock_ws() -> AsyncIterator[tuple[str, MockRealtimeV03Server]]:
    srv = MockRealtimeV03Server()
    server = await websockets.serve(srv.handle, "127.0.0.1", 0, process_request=srv.process_request)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}", srv
    finally:
        server.close()
        await server.wait_closed()


def test_1_v03_schema_and_validator() -> None:
    schema_path = ROOT / "schemas" / "gamejack-0.3.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    defs = schema["$defs"]
    for req_def in (
        "join",
        "joined",
        "spectate",
        "spectating",
        "get_state",
        "error",
        "semantic_frame",
        "semantic_action",
        "action_ack",
        "replay",
        "hazard_state",
        "hazard_span",
        "anim_metadata",
        "area_hazard",
    ):
        assert req_def in defs, f"Missing $defs.{req_def} in v0.3-draft schema"

    world_props = defs["semantic_frame"]["properties"]["world"]["properties"]
    for rt_key in (
        "is_realtime",
        "step_gated",
        "step_duration_ms",
        "frame_time_ms",
        "game_time_ms",
        "level_time_ms",
        "stale",
        "transition_reason",
        "environment_motion",
    ):
        assert rt_key in world_props, f"Missing world.{rt_key} in v0.3 schema"
    ack_props = defs["action_ack"]["properties"]
    assert "transitioning" in ack_props, "Missing action_ack.transitioning in v0.3 schema"

    # Positive frame check
    mock = MockRealtimeV03Server()
    valid_frame = mock._build_frame()
    _validate_frame_structure(valid_frame, "valid_v03")

    # Negative: step_gated=true without step_duration_ms
    bad1 = json.loads(json.dumps(valid_frame))
    del bad1["world"]["step_duration_ms"]
    try:
        _validate_frame_structure(bad1, "bad_step_gated")
        raise AssertionError("Expected failure when step_duration_ms missing")
    except AssertionError as e:
        assert "step_duration_ms" in str(e)

    # Negative: anim_progress out of bounds
    bad2 = json.loads(json.dumps(valid_frame))
    bad2["world"]["hazards"][0]["anim_progress"] = 1.5
    try:
        _validate_frame_structure(bad2, "bad_anim_progress")
        raise AssertionError("Expected failure when anim_progress > 1.0")
    except AssertionError as e:
        assert "anim_progress" in str(e)

    # Negative: mode=transition with stale=false
    bad3 = json.loads(json.dumps(valid_frame))
    bad3["world"]["mode"] = "transition"
    bad3["world"]["stale"] = False
    try:
        _validate_frame_structure(bad3, "bad_transition_stale")
        raise AssertionError("Expected failure when transition sets stale=false")
    except AssertionError as e:
        assert "stale" in str(e)

    # Negative: forbidden omniscient_/debug_/_internal_ prefix leaked in player frame
    for leaked_key in ("omniscient_secret", "debug_widgets", "_internal_id"):
        bad4 = json.loads(json.dumps(valid_frame))
        bad4["world"][leaked_key] = "CANARY"
        try:
            _validate_frame_structure(bad4, f"bad_leak_{leaked_key}")
            raise AssertionError(f"Expected failure when {leaked_key} leaked")
        except AssertionError as e:
            assert leaked_key in str(e)

    print("[PASS] 1. v0.3 正式 JSON Schema 结构、防泄密前缀与校验器正反向测试")


async def test_2_blackbox_checker_on_v03_realtime() -> None:
    async with _run_mock_ws() as (uri, srv):
        code = await run_checks(uri=uri, players=1, skip_spectate=False, timeout=5.0, check_v03=True)
        assert code == 0, f"check_server.py failed on mock v0.3 server with code {code}"
        assert srv.get_state_calls >= 1, "Expected check_server to exercise get_state"
    print("[PASS] 2. 黑盒体检仪 (check_server.py --check-v03) 实测通过")


async def test_3_mcp_bridge_realtime_pull_and_compact() -> None:
    async with _run_mock_ws() as (uri, srv):
        bridge = GameJackMCPBridge(uri)
        try:
            is_err, joined = await bridge.tool_join({"name": "V03-Tester", "compact": True})
            assert not is_err, f"tool_join failed: {joined}"
            assert joined.get("seat_token"), "Missing seat_token from tool_join"
            assert isinstance(joined.get("self"), dict) and joined["self"].get("hearts") == 4, (
                f"Expected compact mode to preserve top-level self, got {joined.get('self')}"
            )
            assert "entities" not in (joined.get("world") or {}), (
                "Expected compact mode to strip world.entities when world.grid is present"
            )
            fid0 = joined["frame_id"]

            is_err2, pulled = await bridge.tool_get_state()
            assert not is_err2, f"tool_get_state failed: {pulled}"
            assert srv.get_state_calls >= 1, "tool_get_state did not send live get_state pull"
            assert pulled["frame_id"] > fid0, f"Expected fresher frame_id > {fid0}, got {pulled['frame_id']}"
            assert pulled.get("stale") is not True
        finally:
            await bridge.tool_leave()
    print("[PASS] 3. mcp_bridge 实时 get_state 主动拉帧与 compact 模式验证")


async def test_4_mcp_bridge_interrupt_stop_and_stale_disconnect() -> None:
    srv = MockRealtimeV03Server()
    ws_server = await websockets.serve(srv.handle, "127.0.0.1", 0)
    port = ws_server.sockets[0].getsockname()[1]
    uri = f"ws://127.0.0.1:{port}"
    bridge = GameJackMCPBridge(uri)
    try:
        is_err, _ = await bridge.tool_join({"name": "Batch-Tester", "compact": True})
        assert not is_err
        srv.next_interrupt = True
        is_err_b, batch_res = await bridge.tool_act_batch(
            {
                "moves": [
                    {"action": "wait", "params": {}},
                    {"action": "wait", "params": {}},
                    {"action": "wait", "params": {}},
                ]
            }
        )
        assert not is_err_b, f"tool_act_batch failed: {batch_res}"
        assert batch_res.get("stopped_reason") == "interrupt", (
            f"Expected stopped_reason='interrupt', got {batch_res.get('stopped_reason')}"
        )
        assert batch_res.get("executed") == 1, f"Expected batch to halt after 1 step, got {batch_res.get('executed')}"

        # Tear down server and verify tool_get_state marks cached frame as stale
        ws_server.close()
        await ws_server.wait_closed()
        if bridge._ws is not None:
            try:
                await bridge._ws.close()
            except Exception:
                pass
            bridge._ws = None

        _, stale_res = await bridge.tool_get_state()
        assert stale_res.get("connected") is False, f"Expected connected=False, got {stale_res}"
        assert stale_res.get("stale") is True, f"Expected stale=True on disconnect, got {stale_res}"
        assert stale_res.get("disconnect_error"), "Expected disconnect_error message"
    finally:
        await bridge.tool_leave()
        ws_server.close()
        await ws_server.wait_closed()
    print("[PASS] 4. mcp_bridge interrupt 批处理急停与断线 stale 标记验证")


def _http_post_json(
    port: int,
    path: str,
    body: dict[str, Any],
    headers: dict[str, str] | None = None,
    chunked: bool = False,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8")
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        if chunked:
            hdrs["Transfer-Encoding"] = "chunked"
            conn.putrequest("POST", path)
            for k, v in hdrs.items():
                conn.putheader(k, v)
            conn.endheaders()
            mid = max(1, len(raw) // 2)
            for part in (raw[:mid], raw[mid:]):
                if part:
                    conn.send(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            conn.send(b"0\r\n\r\n")
        else:
            conn.request("POST", path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        resp_body = resp.read().decode("utf-8")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        parsed = json.loads(resp_body) if resp_body.strip() else {}
        return resp.status, resp_headers, parsed
    finally:
        conn.close()


async def test_5_mcp_http_gateway_auth_chunked_and_takeover() -> None:
    async with _run_mock_ws() as (ws_uri, _srv):
        old_uri, old_key, old_takeover = gw.CFG.gj_uri, gw.CFG.api_key, gw.CFG.single_player_takeover
        test_key = "gj_test_secret_token_1234567890"
        gw.CFG.gj_uri = ws_uri
        gw.CFG.api_key = test_key
        gw.CFG.single_player_takeover = True

        httpd = gw.ThreadingHTTPServer(("127.0.0.1", 0), gw.MCPHttpHandler)
        gw_port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        try:
            # 1) Unauthenticated -> 401
            st, _, _ = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert st == 401, f"Expected 401 without auth, got {st}"

            # 2) Wrong Bearer -> 401
            st, _, _ = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"Authorization": "Bearer wrong_key"},
            )
            assert st == 401, f"Expected 401 with wrong key, got {st}"

            # 3) Valid Bearer initialize -> 200 + Mcp-Session-Id + instructions
            st, hdrs, data = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "GW-Test", "version": "1"}},
                },
                {"Authorization": f"Bearer {test_key}"},
            )
            assert st == 200, f"Expected 200 on initialize, got {st}: {data}"
            sid1 = hdrs.get("mcp-session-id")
            assert sid1, "Missing Mcp-Session-Id header"
            assert data.get("result", {}).get("instructions"), "Missing MCP instructions in initialize response"

            # 4) Valid X-API-Key + Transfer-Encoding: chunked gamejack_join -> 200
            st, _, join_resp = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "gamejack_join", "arguments": {"name": "Client-1", "compact": True}},
                },
                {"X-API-Key": test_key, "Mcp-Session-Id": sid1},
                True,
            )
            assert st == 200, f"Expected 200 on chunked join, got {st}: {join_resp}"
            text1 = join_resp["result"]["content"][0]["text"]
            payload1 = json.loads(text1)
            assert payload1.get("seat_id") == "player_1", f"Unexpected join payload: {payload1}"

            # 5) Second session gamejack_join -> single-player takeover succeeds
            st, hdrs2, join_resp2 = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "gamejack_join", "arguments": {"name": "Client-2", "compact": True}},
                },
                {"Authorization": f"Bearer {test_key}"},
            )
            assert st == 200, f"Expected 200 on takeover join, got {st}: {join_resp2}"
            sid2 = hdrs2.get("mcp-session-id")
            assert sid2 and sid2 != sid1
            payload2 = json.loads(join_resp2["result"]["content"][0]["text"])
            assert payload2.get("seat_id") == "player_1"

            # 6) DELETE /mcp cleans up session -> 204
            def _delete_session(session_id: str) -> int:
                conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=10)
                try:
                    conn.request(
                        "DELETE",
                        "/mcp",
                        headers={"Authorization": f"Bearer {test_key}", "Mcp-Session-Id": session_id},
                    )
                    return conn.getresponse().status
                finally:
                    conn.close()

            del_status = await asyncio.to_thread(_delete_session, sid2)
            assert del_status in (200, 204), f"Expected 200/204 on DELETE /mcp, got {del_status}"
        finally:
            httpd.shutdown()
            httpd.server_close()
            gw.CFG.gj_uri = old_uri
            gw.CFG.api_key = old_key
            gw.CFG.single_player_takeover = old_takeover
    print("[PASS] 5. mcp_http_gateway 鉴权、chunked 传输、会话清理与单人接管验证")


async def test_6_outcome_string_events_and_batch_push() -> None:
    fails, notes = gw._extract_event_flags({"events_safe": "(暂无事件)"})
    assert fails == [] and notes == [], f"Expected empty flags for placeholder, got {(fails, notes)}"

    fails, notes = gw._extract_event_flags(
        {"events_safe": "[SYSTEM:BACKGROUND] Triggered mechanism\n[SYSTEM:BACKGROUND] Other note"}
    )
    assert fails == [] and any("Triggered mechanism" in n for n in notes), (fails, notes)

    before = {"frame_id": 10, "mode": "explore", "map_name": "m1", "position": {"x": 5, "y": 5}, "facing": "right"}
    inplace_body = {
        "frame_id": 11,
        "action_accepted": True,
        "events_safe": "[SYSTEM:BACKGROUND] Triggered mechanism",
        "self": {"position": {"x": 5, "y": 5}, "facing": "right"},
        "world": {"mode": "explore", "map_name": "m1"},
    }
    out_inplace = gw._build_single_outcome("move", {"direction": "right"}, before, inplace_body, False)
    assert out_inplace["status"] == "ok", f"In-place event should be ok, got {out_inplace}"

    empty_body = {
        "frame_id": 12,
        "action_accepted": True,
        "feedback": {"ok": False, "code": "no_target", "message": "No interactable target"},
        "events_safe": "",
        "self": {"position": {"x": 5, "y": 5}, "facing": "right"},
        "world": {"mode": "explore", "map_name": "m1"},
    }
    out_empty = gw._build_single_outcome("interact", {}, before, empty_body, False)
    assert out_empty["status"] == "fail" and out_empty["fail_events"], f"feedback.ok=False should be fail, got {out_empty}"

    batch_body = {
        "frame_id": 13,
        "executed": 1,
        "trace": [
            {
                "step": 1,
                "action": "move",
                "ok": True,
                "frame_id": 13,
                "events": ["mechanism_triggered"],
                "self": {"position": {"x": 5, "y": 5}, "facing": "right"},
            }
        ],
        "self": {"position": {"x": 5, "y": 5}, "facing": "right"},
    }
    out_batch = gw._build_batch_outcome([{"action": "move", "params": {"direction": "right"}}], before, batch_body, False)
    assert out_batch["status"] == "ok" and out_batch["steps"][0]["kind"] == "ok", out_batch
    print("[PASS] 6. events_safe 与 v0.4 feedback 通用单步/批量结果判定")


async def test_7_bridge_unsolicited_frame_and_batch_guards() -> None:
    # A) Unsolicited frame BEFORE action_ack must NOT satisfy _send_single_action's post-ack wait
    srv_a = MockRealtimeV03Server()
    sent_actions: list[str] = []

    async def handle_unsolicited(ws: Any) -> None:
        raw_first = await ws.recv()
        first = json.loads(raw_first)
        if first.get("type") != "join":
            return
        srv_a.seat_token = "tok_unsol"
        await ws.send(json.dumps({"type": "joined", "protocol": "0.3", "seat_id": "player_1", "seat_token": "tok_unsol"}))
        f0 = srv_a._build_frame(spectator=False)
        f0["frame_id"] = 1
        f0["world"]["mode"] = "map_explore"
        f0["world"]["map_name"] = "m1"
        f0["self"]["public"]["position"] = {"x": 1, "y": 1}
        f0["self"]["public"]["facing"] = "right"
        await ws.send(json.dumps(f0))

        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") != "semantic_action":
                continue
            aid = msg.get("action_id")
            sent_actions.append(str(msg.get("action")))
            # First send an unsolicited stale frame BEFORE action_ack
            unsol = srv_a._build_frame(spectator=False)
            unsol["frame_id"] = 2
            unsol["world"]["mode"] = "map_explore"
            unsol["world"]["map_name"] = "m1"
            unsol["self"]["public"]["position"] = {"x": 1, "y": 1}
            unsol["self"]["public"]["facing"] = "right"
            await ws.send(json.dumps(unsol))
            await asyncio.sleep(0.02)
            # Send wrong-id ack first to verify action_id matching ignores it
            await ws.send(json.dumps({"type": "action_ack", "action_id": "wrong_id", "ok": True}))
            # Now send matching ack
            await ws.send(json.dumps({"type": "action_ack", "action_id": aid, "ok": True}))
            await asyncio.sleep(0.02)
            # Now send actual post-action frame
            post = srv_a._build_frame(spectator=False)
            post["frame_id"] = 3
            post["world"]["mode"] = "map_explore"
            post["world"]["map_name"] = "m1"
            post["self"]["public"]["position"] = {"x": 2, "y": 1}
            post["self"]["public"]["facing"] = "right"
            await ws.send(json.dumps(post))

    server_a = await websockets.serve(handle_unsolicited, "127.0.0.1", 0)
    port_a = server_a.sockets[0].getsockname()[1]
    bridge_a = GameJackMCPBridge(f"ws://127.0.0.1:{port_a}")
    try:
        is_err, _ = await bridge_a.tool_join({"name": "UnsolTest"})
        assert not is_err
        is_err, body = await bridge_a.tool_act({"action": "move", "params": {"direction": "right"}})
        assert not is_err and body["frame_id"] == 3 and body["self"]["position"] == {"x": 2, "y": 1}, body
    finally:
        await bridge_a.tool_leave()
        server_a.close()
        await server_a.wait_closed()

    # B) act_batch stops on intermediate interrupt during player_busy AND does NOT retry stale_frame across map change
    async def handle_batch_guards(ws: Any) -> None:
        raw_first = await ws.recv()
        if json.loads(raw_first).get("type") != "join":
            return
        await ws.send(json.dumps({"type": "joined", "protocol": "0.3", "seat_id": "player_1", "seat_token": "tok_bg"}))
        mode = {"step": 0}

        def make_frame(fid: int, map_name: str, stale: bool = False, reason: str = "", evs: list[dict[str, Any]] | None = None, pos_x: int = 1) -> dict[str, Any]:
            w: dict[str, Any] = {"status": "playing", "mode": "map_explore", "map_name": map_name, "stale": stale}
            if reason:
                w["transition_reason"] = reason
            return {
                "type": "semantic_frame",
                "protocol": "0.3",
                "frame_id": fid,
                "self": {"id": "player_1", "public": {"position": {"x": pos_x, "y": 1}, "facing": "right"}, "private": {}},
                "world": w,
                "events": evs or [],
                "available_actions": [{"action": "move", "params": {"direction": {"type": "enum", "values": ["right"]}}}],
            }

        await ws.send(json.dumps(make_frame(1, "mapA")))
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") != "semantic_action":
                continue
            mode["step"] += 1
            aid = msg.get("action_id")
            if mode["step"] == 1:
                # First: deliver player_busy frame WITH interrupt event, then settled frame with empty events
                await ws.send(json.dumps({"type": "action_ack", "action_id": aid, "ok": True}))
                await ws.send(json.dumps(make_frame(
                    2, "mapA", stale=True, reason="player_busy",
                    evs=[{"kind": "sentence_legal", "urgency": "interrupt", "trust": "system", "text": "solved"}],
                    pos_x=2,
                )))
                await asyncio.sleep(0.02)
                await ws.send(json.dumps(make_frame(3, "mapA", stale=False, evs=[], pos_x=2)))
            elif mode["step"] == 2:
                # Simulate map change with same mode='map_explore' returning stale_frame
                await ws.send(json.dumps(make_frame(
                    4, "mapB", stale=False,
                    evs=[{"kind": "map_changed", "urgency": "interrupt", "trust": "system", "text": "mapA->mapB"}],
                    pos_x=1,
                )))
                await ws.send(json.dumps({"type": "action_ack", "action_id": aid, "ok": False, "error": "stale_frame"}))
            else:
                # Should never retry step 2!
                await ws.send(json.dumps({"type": "action_ack", "action_id": aid, "ok": True}))
                await ws.send(json.dumps(make_frame(5, "mapB", pos_x=99)))

    server_b = await websockets.serve(handle_batch_guards, "127.0.0.1", 0)
    port_b = server_b.sockets[0].getsockname()[1]
    bridge_b = GameJackMCPBridge(f"ws://127.0.0.1:{port_b}")
    try:
        is_err, _ = await bridge_b.tool_join({"name": "BatchGuard"})
        assert not is_err
        is_err, res1 = await bridge_b.tool_act_batch({
            "moves": [
                {"action": "move", "params": {"direction": "right"}},
                {"action": "move", "params": {"direction": "right"}},
            ],
            "delay_ms": 0,
        })
        assert not is_err and res1["executed"] == 1 and res1["stopped_reason"] == "interrupt", res1
        assert "sentence_legal" in res1["trace"][0].get("events", []), res1

        is_err, res2 = await bridge_b.tool_act_batch({
            "moves": [{"action": "move", "params": {"direction": "right"}}],
            "delay_ms": 0,
        })
        assert not is_err and res2["executed"] == 1 and res2["stopped_reason"] == "stale_frame", res2
    finally:
        await bridge_b.tool_leave()
        server_b.close()
        await server_b.wait_closed()
    print("[PASS] 7. mcp_bridge 非请求帧防抢跑、action_id 匹配、中间中断早停与跨图禁重试")


async def test_8_gateway_pause_abort_and_batch_gate() -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer

    dir_state = {"paused": False, "latest_id": 0, "one_shot": [], "persistent": []}

    class MockDirHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            after = 0
            if "after=" in self.path:
                after = int(self.path.split("after=", 1)[1].split("&", 1)[0])
            payload = {
                "paused": dir_state["paused"],
                "latest_id": dir_state["latest_id"],
                "one_shot": [d for d in dir_state["one_shot"] if d["id"] > after],
                "persistent": list(dir_state["persistent"]),
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    dir_srv = HTTPServer(("127.0.0.1", 0), MockDirHandler)
    dir_port = dir_srv.server_address[1]
    dir_thread = threading.Thread(target=dir_srv.serve_forever, daemon=True)
    dir_thread.start()

    async with _run_mock_ws() as (ws_uri, srv):
        old_uri, old_key, old_dir, old_wait = (
            gw.CFG.gj_uri,
            gw.CFG.api_key,
            gw.CFG.spectator_directives_url,
            gw.CFG.pause_max_wait_sec,
        )
        test_key = "gj_test_pause_key_1234567890"
        gw.CFG.gj_uri = ws_uri
        gw.CFG.api_key = test_key
        gw.CFG.spectator_directives_url = f"http://127.0.0.1:{dir_port}/directives"
        gw.CFG.pause_max_wait_sec = 3.0

        httpd = gw.ThreadingHTTPServer(("127.0.0.1", 0), gw.MCPHttpHandler)
        gw_port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        try:
            st, hdrs, _ = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"Authorization": f"Bearer {test_key}"},
            )
            assert st == 200
            sid = hdrs["mcp-session-id"]
            st, _, _ = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "PauseTest"}}},
                {"Authorization": f"Bearer {test_key}", "Mcp-Session-Id": sid},
            )
            assert st == 200
            start_pos = list(srv.pos)

            # A) Pause -> add one-shot directive -> unpause => abort queued action
            dir_state["paused"] = True

            def _unpause_with_directive() -> None:
                import time
                time.sleep(0.35)
                dir_state["latest_id"] = 1
                dir_state["one_shot"].append({"id": 1, "text": "不要往右走，先往左"})
                dir_state["paused"] = False

            ut = threading.Thread(target=_unpause_with_directive, daemon=True)
            ut.start()
            st, _, resp = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"action": "move", "params": {"direction": "right"}}}},
                {"Authorization": f"Bearer {test_key}", "Mcp-Session-Id": sid},
            )
            ut.join(timeout=2)
            assert st == 200 and resp["result"]["isError"] is True, resp
            abort_body = json.loads(resp["result"]["content"][0]["text"])
            assert abort_body["status"] == "aborted_by_human_directive" and abort_body["executed"] is False, abort_body
            assert srv.pos == start_pos, f"Aborted action must not move player: {srv.pos} vs {start_pos}"

            # B) JSON-RPC array batch MUST respect pause gate
            dir_state["paused"] = True
            gw.CFG.pause_max_wait_sec = 0.2
            st, _, batch_resp = await asyncio.to_thread(
                _http_post_json,
                gw_port,
                "/mcp",
                [{"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"action": "move", "params": {"direction": "right"}}}}],
                {"Authorization": f"Bearer {test_key}", "Mcp-Session-Id": sid},
            )
            assert st == 200 and isinstance(batch_resp, list) and len(batch_resp) == 1, batch_resp
            assert batch_resp[0]["result"]["isError"] is True, batch_resp
            pause_body = json.loads(batch_resp[0]["result"]["content"][0]["text"])
            assert pause_body["status"] == "paused_by_human", pause_body
            assert srv.pos == start_pos
        finally:
            httpd.shutdown()
            httpd.server_close()
            dir_srv.shutdown()
            dir_srv.server_close()
            gw.CFG.gj_uri = old_uri
            gw.CFG.api_key = old_key
            gw.CFG.spectator_directives_url = old_dir
            gw.CFG.pause_max_wait_sec = old_wait
    print("[PASS] 8. 网关暂停→新指令中止旧动作与 JSON-RPC 数组批量门控验证")


async def test_9_compact_styled_cells_and_boot_id_reset() -> None:
    # A) compact=True strips plain white unrotated typed cells while preserving styled/glow/dialog_end/opacity/sprite_anim
    b = GameJackMCPBridge("ws://127.0.0.1:1")
    b._compact = True
    b._last_sent_grid_rows = ["abc"]
    b._latest_frame = {
        "frame_id": 5,
        "world": {
            "status": "playing",
            "mode": "map_explore",
            "map_name": "m1",
            "grid_rows": ["我門"],
            "styled_cells": [
                {"x": 1, "y": 1, "char": "你", "color": "#ffffff", "rotation": 0, "typed": True, "dialog_end": False},
                {"x": 2, "y": 1, "char": "好", "color": "#ff0000", "rotation": 0, "typed": True, "dialog_end": False},
                {"x": 3, "y": 1, "char": "▼", "color": "#ffffff", "rotation": 0, "typed": False, "dialog_end": True},
                {"x": 4, "y": 1, "char": "光", "color": "#ffffff", "rotation": 0, "typed": False, "glow": True},
                {"x": 5, "y": 1, "char": "淡", "color": "#ffffff", "rotation": 0, "typed": False, "opacity": 0.5},
            ],
        },
        "available_actions": [],
    }
    formatted = b._format_state_payload(force_full_grid=True)
    kept_chars = [c["char"] for c in formatted["world"]["styled_cells"]]
    assert kept_chars == ["好", "▼", "光", "淡"], f"Unexpected styled_cells: {kept_chars}"

    # Verify _ensure_connected resets grid baseline when reconnecting
    async with _run_mock_ws() as (ws_uri, _srv):
        b2 = GameJackMCPBridge(ws_uri)
        is_err, _ = await b2.tool_join({"name": "ReconnBase", "compact": True})
        assert not is_err
        b2._last_sent_grid_rows = ["stale_row"]
        b2._closed = True
        err = await b2._ensure_connected()
        assert err is None and b2._last_sent_grid_rows is None, (err, b2._last_sent_grid_rows)
        await b2.tool_leave()

    # B) Gateway resets directive_after to 0 when spectator boot_id changes
    from http.server import BaseHTTPRequestHandler, HTTPServer

    dir_state = {"boot_id": "boot_1", "latest_id": 5, "one_shot": [{"id": 5, "text": "旧指令"}]}

    class BootDirHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            after = int(self.path.split("after=", 1)[1].split("&", 1)[0]) if "after=" in self.path else 0
            payload = {
                "boot_id": dir_state["boot_id"],
                "paused": False,
                "latest_id": dir_state["latest_id"],
                "one_shot": [d for d in dir_state["one_shot"] if d["id"] > after],
                "persistent": [],
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    dir_srv = HTTPServer(("127.0.0.1", 0), BootDirHandler)
    dir_port = dir_srv.server_address[1]
    threading.Thread(target=dir_srv.serve_forever, daemon=True).start()
    old_url = gw.CFG.spectator_directives_url
    gw.CFG.spectator_directives_url = f"http://127.0.0.1:{dir_port}/directives"
    try:
        sid, _ = gw.SESSIONS.get_or_create("test_boot_sid")
        meta = gw.SESSIONS.get_meta_snapshot(sid)
        info1 = gw._fetch_directives_for_session(sid, meta)
        assert info1 and info1["boot_id"] == "boot_1"
        gw.SESSIONS.update_meta(sid, directive_after=5)
        meta = gw.SESSIONS.get_meta_snapshot(sid)
        # Simulate spectator restart: boot_id changes and directive_seq resets to 1
        dir_state["boot_id"] = "boot_2"
        dir_state["latest_id"] = 1
        dir_state["one_shot"] = [{"id": 1, "text": "重启后新指令"}]
        info2 = gw._fetch_directives_for_session(sid, meta)
        assert info2 and info2["boot_id"] == "boot_2"
        assert [d["text"] for d in info2["one_shot"]] == ["重启后新指令"], info2
        assert gw.SESSIONS.get_meta_snapshot(sid)["directive_after"] == 0
        gw.SESSIONS.delete(sid)
    finally:
        gw.CFG.spectator_directives_url = old_url
        dir_srv.shutdown()
        dir_srv.server_close()
    print("[PASS] 9. compact styled_cells 去重、重连基线重置与旁观台 boot_id 游标重置")


async def test_10_v04_ack_feedback_batch_abort_and_gateway_outcomes() -> None:
    # A) Mock v0.4 server returning action_ack.settled_frame_id and action_ack.feedback.outcome
    scripted_feedback: list[dict[str, Any]] = []

    async def handle_v04(ws: Any) -> None:
        raw_first = await ws.recv()
        if json.loads(raw_first).get("type") != "join":
            return
        await ws.send(json.dumps({"type": "joined", "protocol": "0.4", "seat_id": "player_1", "seat_token": "tok_v04"}))
        fid = 1
        pos = {"x": 2, "y": 2}
        facing = "up"

        def make_frame(frame_id: int) -> dict[str, Any]:
            return {
                "type": "semantic_frame",
                "protocol": "0.4",
                "frame_id": frame_id,
                "self": {"id": "player_1", "public": {"position": dict(pos), "facing": facing}, "private": {}},
                "world": {"status": "playing", "mode": "map_explore", "map_name": "m1"},
                "events": [],
                "available_actions": [
                    {"action": "interact", "params": {}},
                    {"action": "move", "params": {"direction": {"type": "enum", "values": ["right"]}}},
                ],
            }

        await ws.send(json.dumps(make_frame(fid)))
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") != "semantic_action":
                continue
            aid = msg.get("action_id")
            fb = scripted_feedback.pop(0) if scripted_feedback else {"outcome": "applied"}
            if msg.get("action") == "move":
                d = (msg.get("params") or {}).get("direction", "right")
                if fb.get("outcome") == "turned":
                    facing = d
                elif fb.get("outcome") == "applied":
                    pos["x"] += 1
                    facing = d
            fid += 1
            await ws.send(json.dumps({
                "type": "action_ack",
                "action_id": aid,
                "ok": True,
                "settled_frame_id": fid,
                "feedback": fb,
            }))
            await ws.send(json.dumps(make_frame(fid)))

    server = await websockets.serve(handle_v04, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    bridge = GameJackMCPBridge(f"ws://127.0.0.1:{port}")
    try:
        is_err, _ = await bridge.tool_join({"name": "V04FeedbackTest"})
        assert not is_err

        # 1) blocked -> batch aborts after step 1 with stopped_reason='blocked'
        scripted_feedback[:] = [
            {"outcome": "blocked", "reason": "target_locked", "summary": "Target cannot be modified"},
            {"outcome": "applied"},
        ]
        is_err, res_blocked = await bridge.tool_act_batch({
            "moves": [{"action": "interact"}, {"action": "interact"}],
            "delay_ms": 0,
        })
        assert not is_err
        assert res_blocked["executed"] == 1, res_blocked
        assert res_blocked["stopped_reason"] == "blocked", res_blocked
        assert res_blocked["trace"][0]["feedback"]["outcome"] == "blocked", res_blocked
        assert res_blocked["last_action"]["feedback"]["outcome"] == "blocked", res_blocked

        # 2) no_effect -> batch aborts after step 1 with stopped_reason='no_effect'
        scripted_feedback[:] = [
            {"outcome": "no_effect", "reason": "empty_target"},
            {"outcome": "applied"},
        ]
        is_err, res_noop = await bridge.tool_act_batch({
            "moves": [{"action": "interact"}, {"action": "interact"}],
            "delay_ms": 0,
        })
        assert not is_err
        assert res_noop["executed"] == 1, res_noop
        assert res_noop["stopped_reason"] == "no_effect", res_noop
        assert res_noop["last_action"]["feedback"]["outcome"] == "no_effect", res_noop

        # 3) turned then applied -> batch completes both steps
        scripted_feedback[:] = [
            {"outcome": "turned", "reason": "facing_changed"},
            {"outcome": "applied"},
        ]
        is_err, res_ok = await bridge.tool_act_batch({
            "moves": [
                {"action": "move", "params": {"direction": "right"}},
                {"action": "move", "params": {"direction": "right"}},
            ],
            "delay_ms": 0,
        })
        assert not is_err
        assert res_ok["executed"] == 2, res_ok
        assert res_ok.get("stopped_reason") is None, res_ok
    finally:
        await bridge.tool_leave()
        server.close()
        await server.wait_closed()

    # B) Gateway single/batch outcome classification on action_ack.feedback.outcome
    before = {"frame_id": 1, "mode": "map_explore", "map_name": "m1", "position": {"x": 2, "y": 2}, "facing": "right"}
    for outcome_val in ("blocked", "no_effect"):
        single_body = {
            "frame_id": 2,
            "action_accepted": True,
            "last_action": {"ok": True, "feedback": {"outcome": outcome_val, "reason": f"r_{outcome_val}"}},
            "events_safe": "",
            "self": {"position": {"x": 2, "y": 2}, "facing": "right"},
            "world": {"mode": "map_explore", "map_name": "m1"},
        }
        out_s = gw._build_single_outcome("interact", {}, before, single_body, False)
        assert out_s["status"] == "fail" and out_s["fail_events"], (outcome_val, out_s)

        batch_body = {
            "frame_id": 2,
            "executed": 1,
            "stopped_reason": outcome_val,
            "trace": [
                {
                    "step": 1,
                    "action": "interact",
                    "ok": True,
                    "frame_id": 2,
                    "feedback": {"outcome": outcome_val, "reason": f"r_{outcome_val}"},
                }
            ],
            "last_action": {"ok": True, "feedback": {"outcome": outcome_val, "reason": f"r_{outcome_val}"}},
            "self": {"position": {"x": 2, "y": 2}, "facing": "right"},
        }
        out_b = gw._build_batch_outcome([{"action": "interact"}, {"action": "interact"}], before, batch_body, False)
        assert out_b["status"] == "fail", (outcome_val, out_b)
        expected_kind = "blocked" if outcome_val == "blocked" else "fail"
        assert out_b["steps"][0]["kind"] == expected_kind, (outcome_val, out_b["steps"][0])

    print("[PASS] 10. v0.4 action_ack.feedback.outcome 批量中止与网关结果判定")


async def main() -> None:
    print("GameJack v0.3-draft Realtime & HTTP MCP Gateway Test Suite")
    print("=" * 72)
    test_1_v03_schema_and_validator()
    await test_2_blackbox_checker_on_v03_realtime()
    await test_3_mcp_bridge_realtime_pull_and_compact()
    await test_4_mcp_bridge_interrupt_stop_and_stale_disconnect()
    await test_5_mcp_http_gateway_auth_chunked_and_takeover()
    await test_6_outcome_string_events_and_batch_push()
    await test_7_bridge_unsolicited_frame_and_batch_guards()
    await test_8_gateway_pause_abort_and_batch_gate()
    await test_9_compact_styled_cells_and_boot_id_reset()
    await test_10_v04_ack_feedback_batch_abort_and_gateway_outcomes()
    print("=" * 72)
    print("ALL 10/10 v0.3/v0.4 REALTIME & GATEWAY TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
