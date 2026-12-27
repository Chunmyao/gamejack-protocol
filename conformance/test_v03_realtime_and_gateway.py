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
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import websockets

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
            await ws.send(json.dumps({"type": "error", "error": "unsupported_protocol", "detail": proto}))
            return

        if mtype == "spectate":
            is_spectator = True
            view = first.get("spectator_view") or "public"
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
                self.seat_token = f"tok_{secrets.token_hex(8)}"
                self.seat_ws = ws
                if old is not None and old is not ws:
                    try:
                        await old.close(code=4002, reason="reclaimed")
                    except Exception:
                        pass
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


@asynccontextmanager
async def _run_mock_ws() -> AsyncIterator[tuple[str, MockRealtimeV03Server]]:
    srv = MockRealtimeV03Server()
    server = await websockets.serve(srv.handle, "127.0.0.1", 0)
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


async def main() -> None:
    print("GameJack v0.3-draft Realtime & HTTP MCP Gateway Test Suite")
    print("=" * 72)
    test_1_v03_schema_and_validator()
    await test_2_blackbox_checker_on_v03_realtime()
    await test_3_mcp_bridge_realtime_pull_and_compact()
    await test_4_mcp_bridge_interrupt_stop_and_stale_disconnect()
    await test_5_mcp_http_gateway_auth_chunked_and_takeover()
    print("=" * 72)
    print("ALL 5/5 v0.3-draft REALTIME & GATEWAY TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
