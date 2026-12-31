"""End-to-end tests for pure GameJack v1.0 core (protocol, adapter, server, HTTP data plane, client, checker)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SDK_SRC = _REPO_ROOT / "sdk" / "python" / "src"
if str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

from gamejack import (  # noqa: E402
    GameAdapter,
    GameJackClient,
    GameJackMCPServer,
    create_server,
    run_v10_conformance,
    validate_params,
)

_SCHEMA = json.loads((_REPO_ROOT / "spec" / "gamejack-1.0.schema.json").read_text(encoding="utf-8"))
_VALIDATOR = Draft202012Validator(_SCHEMA)


def _assert_schema_valid(msg: dict[str, Any], label: str) -> None:
    errors = list(_VALIDATOR.iter_errors(msg))
    assert not errors, f"{label} failed v1.0 JSON Schema: {errors[0].message} | payload={msg}"


class GuessGameV1(GameAdapter):
    game_name = "guess-number"
    max_players = 1
    rules = "Guess an integer from 1 to 10."
    allow_reset = True

    def __init__(self) -> None:
        super().__init__()
        self._target = 7
        self.steps = 0

    def on_start(self) -> str:
        self.active_seat = "player_1"
        return "Game started."

    def on_reset(self, seed: int | str | None = None) -> str:
        self._target = 3 if seed == 42 else 7
        self.steps = 0
        self.winner = None
        self.active_seat = "player_1"
        return f"Reset done."

    def get_state(self, seat: str) -> dict[str, Any]:
        # Single-player ergonomic form: plain dict (no self.private/public needed)
        return {"steps": self.steps}

    def get_actions(self, seat: str) -> list[dict[str, Any]]:
        return [
            {
                "name": "guess",
                "description": "Guess 1..10",
                "params": {"n": {"type": "int", "min": 1, "max": 10}},
            }
        ]

    def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
        self.steps += 1
        n = params["n"]
        if n == self._target:
            self.finish(winner=seat)
            return "Correct!"
        return "Too low." if n < self._target else "Too high."


class MiniPokerV1(GameAdapter):
    game_name = "mini-poker"
    max_players = 2
    rules = "2-player hidden-card test game."
    http_data = True

    def __init__(self) -> None:
        super().__init__()
        self._hands = {"player_1": ["AS", "KH"], "player_2": ["2C", "7D"]}
        self.pot = 10

    def on_start(self) -> str:
        self.active_seat = "player_1"
        return "Dealt hole cards."

    def get_state(self, seat: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        return (
            {"hand": list(self._hands[seat])},
            {"card_count": len(self._hands[seat])},
            {"pot": self.pot, "active_seat": self.active_seat},
        )

    def get_public_state(self) -> dict[str, Any]:
        return {"pot": self.pot, "active_seat": self.active_seat}

    def get_actions(self, seat: str) -> list[dict[str, Any]]:
        return [{"name": "check"}, {"name": "fold", "destructive": True}]

    def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
        if name == "fold":
            winner = "player_2" if seat == "player_1" else "player_1"
            self.finish(winner=winner)
            return f"{seat} folded."
        self.active_seat = "player_2" if seat == "player_1" else "player_1"
        return f"{seat} checked."

    def get_http_asset(self, seat: str | None, view: str, asset_id: str) -> tuple[bytes, str] | None:
        if asset_id == "oversized":
            return b"x" * 2048, "application/octet-stream"
        if asset_id == "p1_card":
            if view == "omniscient" or seat == "player_1":
                return b"PNG_P1_SECRET", "image/png"
            raise PermissionError("Not your card")
        return None

    def get_http_query(self, seat: str | None, view: str, topic: str) -> Any:
        if topic == "table":
            return {"pot": self.pot, "seat": seat, "view": view}
        if topic == "p1_secret":
            if view == "omniscient" or seat == "player_1":
                return {"hand": self._hands["player_1"]}
            raise PermissionError("Forbidden")
        return None

    def get_replay(self) -> dict[str, Any]:
        return {"type": "replay", "v": "1.0", "game": self.game_name, "seed": 999, "winner": self.winner, "history": []}

    def on_debug_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "pot" in patch:
            if not isinstance(patch["pot"], int) or isinstance(patch["pot"], bool):
                raise ValueError("pot must be an integer")
            self.pot = patch["pot"]
        return {"pot": self.pot}


def test_validate_params_v10() -> None:
    assert validate_params({"n": {"type": "int", "min": 1, "max": 10}}, {"n": 5}) is None
    assert validate_params({"n": {"type": "int"}}, {"n": True}) is not None
    assert (
        validate_params(
            {"pos": {"type": "object", "properties": {"x": {"type": "int"}}}},
            {"pos": {"x": 3}},
        )
        is None
    )
    # Deprecated 'fields' alias must be rejected in v1.0
    assert (
        validate_params(
            {"pos": {"type": "object", "fields": {"x": {"type": "int"}}}},
            {"pos": {"x": 3}},
        )
        is not None
    )
    print("[PASS] validate_params v1.0 strict checks")


async def test_single_player_and_client() -> None:
    srv = create_server(GuessGameV1, port=0)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    try:
        res = await run_v10_conformance(uri, players=1)
        assert len(res["passed"]) == 6, res
        print(f"[PASS] GuessGameV1 black-box conformance ({len(res['passed'])}/6)")
    finally:
        await srv.stop()

    # Fresh server for GameJackClient + sync + reset + minimal frame schema check
    srv2 = create_server(GuessGameV1, port=0)
    await srv2.start()
    uri2 = f"ws://127.0.0.1:{srv2.bound_port}"
    client = GameJackClient(uri2)
    try:
        joined = await client.connect(name="Tester")
        _assert_schema_valid(joined, "joined")
        assert joined.get("game") == "guess-number"
        assert joined.get("capabilities", {}).get("reset") is True

        f1 = await client.recv_frame()
        # Single-player playing frame omits phase & self on wire, normalized by client
        assert f1["seq"] == 1 and f1["phase"] == "playing" and f1["state"] == {"steps": 0}

        # Sync returns same seq
        snap = await client.sync()
        assert snap["seq"] == 1

        # Win by guessing 7 (without sending token!)
        ack = await client.act("guess", {"n": 7})
        _assert_schema_valid(ack, "ack_win")
        assert ack["ok"] is True and ack["seq"] == 2
        f2 = await client.recv_frame()
        assert f2["phase"] == "finished" and f2["actions"] == []

        # Reset with seed=42 -> target becomes 3, seq stays monotonically increasing!
        f_reset = await client.reset(seed=42)
        assert f_reset["type"] == "frame" and f_reset["seq"] == f2["seq"] + 1 and f_reset["phase"] == "playing"
        # Pre-reset stale seq=1 MUST be rejected with stale_frame
        ack_old = await client.act("guess", {"n": 3}, seq=1)
        assert ack_old["ok"] is False and ack_old["code"] == "stale_frame"
        ack_r = await client.act("guess", {"n": 3})
        assert ack_r["ok"] is True
        f_win2 = await client.recv_frame()
        assert f_win2["phase"] == "finished"
        print("[PASS] GameJackClient + sync + reset + schema checks")
    finally:
        await client.close()
        await srv2.stop()


async def test_multiplayer_spectators_and_http_data() -> None:
    admin_tok = "spec_admin_secret_12345"
    srv = create_server(
        MiniPokerV1,
        port=0,
        allow_omniscient=True,
        spectator_token=admin_tok,
        allow_replay=True,
        max_asset_bytes=1024,
    )
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"

    p1 = GameJackClient(uri)
    p2 = GameJackClient(uri)
    spec_pub = GameJackClient(uri)
    spec_seat = GameJackClient(uri)
    spec_omni = GameJackClient(uri)
    try:
        j1 = await p1.connect(name="Alice")
        j2 = await p2.connect(name="Bob")
        _assert_schema_valid(j1, "p1_joined")
        _assert_schema_valid(j2, "p2_joined")

        f1 = await p1.recv_frame()
        f2 = await p2.recv_frame()
        assert f1["self"]["private"]["hand"] == ["AS", "KH"]
        assert f2["self"]["private"]["hand"] == ["2C", "7D"]
        assert "AS" not in json.dumps(f2) and "2C" not in json.dumps(f1)

        # Public spectator sees NO hole cards and is read-only
        jp = await spec_pub.connect(role="spectator", view="public")
        _assert_schema_valid(jp, "spec_pub_joined")
        fp = await spec_pub.recv_frame()
        assert fp["actions"] == [] and "AS" not in json.dumps(fp) and "2C" not in json.dumps(fp)

        # Seat spectator with player's write token MUST be rejected (read/write separation)
        async with GameJackClient(uri) as spec_bad:
            j_bad = await spec_bad.connect(role="spectator", view="seat", seat="player_1", token=p1.token)
            assert j_bad["type"] == "error" and j_bad["code"] == "spectator_view_denied"

        # Seat spectator with independent read-only spectator_token follows player_1 WITHOUT kicking player_1!
        js = await spec_seat.connect(role="spectator", view="seat", seat="player_1", token=admin_tok)
        _assert_schema_valid(js, "spec_seat_joined")
        fs = await spec_seat.recv_frame()
        assert fs["self"]["private"]["hand"] == ["AS", "KH"]
        assert fs["actions"] == [] and "2C" not in json.dumps(fs)

        # Omniscient spectator with valid admin token sees both hands, still read-only
        jo = await spec_omni.connect(role="spectator", view="omniscient", token=admin_tok)
        _assert_schema_valid(jo, "spec_omni_joined")
        fo = await spec_omni.recv_frame()
        assert fo["actions"] == []
        assert fo["state"]["players"]["player_1"]["private"]["hand"] == ["AS", "KH"]
        assert fo["state"]["players"]["player_2"]["private"]["hand"] == ["2C", "7D"]

        # Same-port HTTP data plane security checks
        # 1. Missing Bearer -> 401
        st, hdrs, _ = await p1.http_get("/query/table", token="")
        assert st == 401 and "Access-Control-Allow-Origin" not in hdrs
        # 2. Query token -> 403
        st, _, _ = await p1.http_get(f"/query/table?token={p1.token}")
        assert st == 403
        # 3. Authorized Bearer on own asset -> 200; other player -> 403
        st, hdrs, body = await p1.http_get("/assets/p1_card")
        assert st == 200 and body == b"PNG_P1_SECRET" and "Access-Control-Allow-Origin" not in hdrs
        st, _, _ = await p2.http_get("/assets/p1_card")
        assert st == 403
        # 4. Oversized asset -> 413
        st, _, _ = await p1.http_get("/assets/oversized")
        assert st == 413
        # 5. Replay locked during playing -> 403
        st, _, _ = await p1.http_get("/replay")
        assert st == 403

        # Verify player_1 was NOT kicked by seat spectator: p1 can still act and fold!
        ack_fold = await p1.act("fold")
        assert ack_fold["ok"] is True
        f1_end = await p1.recv_frame()
        assert f1_end["phase"] == "finished"

        # Now replay unlocks -> 200 and validates against v1.0 replay schema!
        st, _, rep_bytes = await p1.http_get("/replay")
        assert st == 200
        rep_obj = json.loads(rep_bytes.decode("utf-8"))
        _assert_schema_valid(rep_obj, "replay")
        assert rep_obj["winner"] == "player_2"

        print("[PASS] Multiplayer isolation + 3-view spectators + HTTP data plane security")
    finally:
        for c in (p1, p2, spec_pub, spec_seat, spec_omni):
            await c.close()
        await srv.stop()


async def test_multiplayer_conformance() -> None:
    srv = create_server(MiniPokerV1, port=0)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    try:
        res = await run_v10_conformance(uri, players=2)
        assert len(res["passed"]) == 7, res  # includes HTTP data security check!
        print(f"[PASS] MiniPokerV1 2-player + HTTP black-box conformance ({len(res['passed'])}/7)")
    finally:
        await srv.stop()


async def test_debug_state_endpoint() -> None:
    # 1. Default server (allow_debug=False) rejects POST /debug/state with 403
    srv_off = create_server(MiniPokerV1, port=0)
    await srv_off.start()
    c_off = GameJackClient(f"ws://127.0.0.1:{srv_off.bound_port}")
    try:
        st, hdrs, _ = await c_off.http_post("/debug/state", {"pot": 500}, token="any")
        assert st == 403 and "Access-Control-Allow-Origin" not in hdrs
    finally:
        await srv_off.stop()

    # 2. allow_debug=True without debug_token fails closed (403)
    srv_notok = create_server(MiniPokerV1, port=0, allow_debug=True)
    await srv_notok.start()
    c_notok = GameJackClient(f"ws://127.0.0.1:{srv_notok.bound_port}")
    try:
        st, _, _ = await c_notok.http_post("/debug/state", {"pot": 500}, token="any")
        assert st == 403
    finally:
        await srv_notok.stop()

    # 3. allow_debug=True + debug_token: enforces token isolation & broadcasts updated frames
    dbg_tok = "dbg_secret_only_for_tests_98765"
    srv = create_server(MiniPokerV1, port=0, allow_debug=True, debug_token=dbg_tok)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    p1 = GameJackClient(uri)
    p2 = GameJackClient(uri)
    try:
        await p1.connect(name="Alice")
        await p2.connect(name="Bob")
        f1 = await p1.recv_frame()
        f2 = await p2.recv_frame()
        assert f1["seq"] == 1 and f1["state"]["pot"] == 10 and f2["seq"] == 1

        # Missing Bearer -> 401
        st, _, _ = await p1.http_post("/debug/state", {"pot": 999}, token="")
        assert st == 401
        # Query token -> 403
        st, _, _ = await p1.http_post(f"/debug/state?token={dbg_tok}", {"pot": 999}, token=dbg_tok)
        assert st == 403
        # Normal player token -> 403
        st, _, _ = await p1.http_post("/debug/state", {"pot": 999})
        assert st == 403
        # GET method -> 405
        st, _, _ = await p1.http_get("/debug/state", token=dbg_tok)
        assert st == 405
        # Non-object body -> 400
        st, _, _ = await p1.http_post("/debug/state", [1, 2, 3], token=dbg_tok)
        assert st == 400
        # Invalid patch value -> 400
        st, _, _ = await p1.http_post("/debug/state", {"pot": "bad"}, token=dbg_tok)
        assert st == 400

        # Valid debug_token -> 200, no CORS, and pushes fresh frame to both players!
        st, hdrs, body = await p1.http_post("/debug/state", {"pot": 999}, token=dbg_tok)
        assert st == 200 and "Access-Control-Allow-Origin" not in hdrs
        resp_obj = json.loads(body.decode("utf-8"))
        assert resp_obj == {"ok": True, "result": {"pot": 999}}

        f1_new = await p1.recv_frame()
        f2_new = await p2.recv_frame()
        assert f1_new["seq"] == 2 and f1_new["state"]["pot"] == 999
        assert f2_new["seq"] == 2 and f2_new["state"]["pot"] == 999
        print("[PASS] Optional POST /debug/state isolation & live frame push")
    finally:
        await p1.close()
        await p2.close()
        await srv.stop()


async def test_context_manager_mcp_and_cli() -> None:
    # 1. async with GameJackClient + gj check CLI
    srv = create_server(GuessGameV1, port=0)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    try:
        async with GameJackClient(uri) as client:
            j = await client.connect(name="CtxUser")
            _assert_schema_valid(j, "ctx_joined")
            f1 = await client.recv_frame()
            assert f1["seq"] == 1
        assert client._ws is None
        print("[PASS] GameJackClient async context manager")
    finally:
        await srv.stop()

    # Run `gj check --help` and `gj mcp --help` and live `gj check`
    srv_cli = create_server(GuessGameV1, port=0)
    await srv_cli.start()
    uri_cli = f"ws://127.0.0.1:{srv_cli.bound_port}"
    try:
        for flag_args in (["-m", "gamejack.cli", "check", "--help"], ["-m", "gamejack.cli", "mcp", "--help"]):
            proc = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, *flag_args],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"CLI {flag_args} failed: {proc.stderr}"

        proc_live = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "gamejack.cli", "check", uri_cli, "--players", "1"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_live.returncode == 0, f"gj check failed: {proc_live.stdout}\n{proc_live.stderr}"
        print("[PASS] gj CLI (check --help, mcp --help, live check)")
    finally:
        await srv_cli.stop()

    # 2. Thin MCP Bridge end-to-end against MiniPokerV1 (includes gamejack_query!)
    srv_mcp = create_server(MiniPokerV1, port=0)
    await srv_mcp.start()
    uri_mcp = f"ws://127.0.0.1:{srv_mcp.bound_port}"
    p2 = GameJackClient(uri_mcp)
    mcp = GameJackMCPServer(default_uri=uri_mcp)
    try:
        init = await mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init and init["result"]["serverInfo"]["name"] == "gamejack-mcp"
        assert await mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

        tl = await mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in tl["result"]["tools"]}
        assert tool_names == {
            "gamejack_join",
            "gamejack_state",
            "gamejack_wait",
            "gamejack_act",
            "gamejack_query",
            "gamejack_leave",
        }

        await p2.connect(name="Opponent")
        jr = await mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "gamejack_join",
                    "arguments": {"name": "MCP-Player", "uri": "ws://evil.invalid:9999"},
                },
            }
        )
        assert not jr["result"]["isError"]
        j_payload = json.loads(jr["result"]["content"][0]["text"])
        assert j_payload["joined"]["type"] == "joined"
        assert "token" not in j_payload["joined"], "MCP MUST redact seat token from LLM response"

        bad_params = await mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {"name": "gamejack_act", "arguments": {"name": "check", "params": "not-an-object"}},
            }
        )
        assert bad_params["result"]["isError"] is True

        st_resp = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "gamejack_state", "arguments": {}}}
        )
        assert not st_resp["result"]["isError"]
        st_payload = json.loads(st_resp["result"]["content"][0]["text"])
        assert st_payload["seq"] == 1

        q_resp = await mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "gamejack_query", "arguments": {"topic": "table"}},
            }
        )
        assert not q_resp["result"]["isError"]
        assert json.loads(q_resp["result"]["content"][0]["text"])["pot"] == 10

        act_name = st_payload["actions"][0]["name"] if st_payload["actions"] else "check"
        if st_payload["actions"]:
            ar = await mcp.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "gamejack_act", "arguments": {"name": act_name}},
                }
            )
            assert not ar["result"]["isError"], ar
        else:
            # p2 holds turn first; after p2 acts, refresh MCP state to get seq=2
            f2 = await p2.recv_frame()
            assert f2["actions"]
            await p2.act("check")
            await mcp.handle_request(
                {"jsonrpc": "2.0", "id": 60, "method": "tools/call", "params": {"name": "gamejack_state", "arguments": {}}}
            )
            ar = await mcp.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "gamejack_act", "arguments": {"name": "check"}},
                }
            )
            assert not ar["result"]["isError"], ar

        lr = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "gamejack_leave", "arguments": {}}}
        )
        assert not lr["result"]["isError"]
        print("[PASS] GameJackMCPServer 6-tool end-to-end flow (token redacted, SSRF blocked)")
    finally:
        await mcp.close()
        await p2.close()
        await srv_mcp.stop()


async def test_adversarial_regressions() -> None:
    import time
    import urllib.error
    import urllib.request
    import http.client
    import websockets

    # 1. unique_items O(n), NaN rejection, unknown param type fail-closed, default max_items
    t0 = time.perf_counter()
    arr = list(range(4000))
    assert validate_params({"a": {"type": "int[]", "unique_items": True}}, {"a": arr}) is None
    assert (time.perf_counter() - t0) < 0.25, "unique_items must be O(n)"
    assert validate_params({"a": {"type": "int[]", "unique_items": True}}, {"a": list(range(5000))}) is not None
    assert validate_params({"x": {"type": "float"}}, {"x": float("nan")}) is not None
    assert validate_params({"x": {"type": "integer"}}, {"x": 1}) is not None
    assert validate_params({"x": {"type": "object", "properties": "bad"}}, {"x": {}}) is not None

    # 2. Default get_public_state() is fail-closed ({})
    g = GuessGameV1()
    g.add_player("Solo")
    assert g.get_public_state() == {}

    # 2b. Nested business 'seed' (e.g. farming inventory) allowed, while top-level frame.seed / state.seed rejected
    from gamejack import validate_v10_frame

    validate_v10_frame({"type": "frame", "seq": 1, "state": {"inventory": [{"seed": "parsnip"}]}, "actions": []})
    for bad_f in (
        {"type": "frame", "seq": 1, "seed": 123, "state": {}, "actions": []},
        {"type": "frame", "seq": 1, "state": {"seed": 123}, "actions": []},
    ):
        try:
            validate_v10_frame(bad_f)
        except AssertionError:
            pass
        else:
            raise AssertionError(f"Expected validate_v10_frame to reject {bad_f}")

    # 3. Failed ack NOT cached + payload-bound idempotency + non-ASCII token safe
    srv = create_server(GuessGameV1, port=0, send_timeout=0.3)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    port = srv.bound_port
    try:
        async with GameJackClient(uri) as c:
            await c.connect(name="Tester")
            await c.recv_frame()

            # Failed stale_frame must NOT poison idempotency cache
            ack_stale = await c.act("guess", {"n": 7}, action_id="retry_id", seq=999)
            assert ack_stale["ok"] is False and ack_stale["code"] == "stale_frame"
            ack_ok = await c.act("guess", {"n": 1}, action_id="retry_id", seq=1)
            assert ack_ok["ok"] is True
            await c.recv_frame()

            # Reusing same id with DIFFERENT payload MUST return invalid_params (NOT duplicate=true!)
            ack_conflict = await c.act("guess", {"n": 7}, action_id="retry_id", seq=1)
            assert ack_conflict["ok"] is False and ack_conflict["code"] == "invalid_params"
            assert not ack_conflict.get("duplicate")

            # Reusing same id with IDENTICAL payload returns duplicate=true
            ack_dup = await c.act("guess", {"n": 1}, action_id="retry_id", seq=1)
            assert ack_dup["ok"] is True and ack_dup.get("duplicate") is True

            # Non-ASCII token MUST return seat_invalid, NOT crash handler
            ack_na = await c.act("guess", {"n": 2}, action_id="na_id", seq=2)
            assert ack_na["ok"] is True
            await c.recv_frame()
            await c._ws.send(json.dumps({"type": "action", "id": "na2", "seq": 3, "name": "guess", "params": {"n": 2}, "token": "令牌"}))
            rep_na = await c.recv()
            assert rep_na["type"] == "ack" and rep_na["ok"] is False and rep_na["code"] == "seat_invalid"

            # Waiting-phase safety: join non-ASCII token returns error cleanly
            async with websockets.connect(uri) as ws_bad:
                await ws_bad.send(json.dumps({"type": "join", "v": "1.0", "token": "非ASCII"}))
                rep_bad = json.loads(await asyncio.wait_for(ws_bad.recv(), timeout=2.0))
                assert rep_bad["type"] == "error" and rep_bad["code"] == "seat_invalid"

        # HTTP Host / query / traversal / Cache-Control checks
        def _probe_bad_host() -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                conn.putrequest("GET", "/health", skip_host=True)
                conn.putheader("Host", "[::1]evil.com")
                conn.endheaders()
                r = conn.getresponse()
                r.read()
                return r.status
            finally:
                conn.close()

        status_bad_host = await asyncio.to_thread(_probe_bad_host)
        assert status_bad_host == 403, f"Expected 403 for forged Host on /health, got {status_bad_host}"

        print("[PASS] Adversarial regressions (perf, fail-closed, idempotency, non-ASCII, Host)")
    finally:
        await srv.stop()

    # 4. HTTP empty query token, URL-encoded traversal, private Cache-Control
    srv_h = create_server(MiniPokerV1, port=0)
    await srv_h.start()
    uri_h = f"ws://127.0.0.1:{srv_h.bound_port}"
    p1 = GameJackClient(uri_h)
    p2 = GameJackClient(uri_h)
    try:
        await p1.connect(name="Alice")
        await p2.connect(name="Bob")
        await p1.recv_frame()
        await p2.recv_frame()

        # Empty ?token= MUST be rejected (403)
        st, _, _ = await p1.http_get("/query/table?token=")
        assert st == 403, f"Expected 403 on empty ?token=, got {st}"
        # Encoded traversal %2e%2e MUST be rejected (400)
        st, _, _ = await p1.http_get("/assets/%2e%2e/secret")
        assert st == 400, f"Expected 400 on encoded traversal, got {st}"
        # Valid private response carries Cache-Control: private, no-store
        st, hdrs, _ = await p1.http_get("/query/table")
        assert st == 200 and hdrs.get("Cache-Control") == "private, no-store"
        # Non-ASCII (ISO-8859-1) Bearer token returns 403 cleanly (previously crashed compare_digest!)
        st, _, _ = await p1.http_get("/query/table", token="café_token")
        assert st == 403, f"Expected 403 on non-ASCII Bearer token, got {st}"

        print("[PASS] HTTP edge guards (empty ?token=, %2e%2e, no-store, non-ASCII Bearer)")
    finally:
        await p1.close()
        await p2.close()
        await srv_h.stop()

    # 5. Slow public spectator does not block player act (lock-free broadcast)
    class BigPublicGame(MiniPokerV1):
        def get_public_state(self) -> dict[str, Any]:
            return {"pad": "A" * 200_000, "pot": self.pot}

    srv_s = create_server(BigPublicGame, port=0, send_timeout=0.3)
    await srv_s.start()
    uri_s = f"ws://127.0.0.1:{srv_s.bound_port}"
    p1 = GameJackClient(uri_s)
    p2 = GameJackClient(uri_s)
    slow_ws = await websockets.connect(uri_s)
    try:
        await slow_ws.send(json.dumps({"type": "join", "v": "1.0", "role": "spectator", "view": "public"}))
        await slow_ws.recv()  # joined only; never reads frames
        await p1.connect(name="Alice")
        await p2.connect(name="Bob")
        await p1.recv_frame()
        await p2.recv_frame()

        # Perform multiple rapid checks; ack MUST remain fast and never deadlock
        for i in range(6):
            actor = p1 if i % 2 == 0 else p2
            other = p2 if i % 2 == 0 else p1
            ack = await actor.act("check", timeout=2.0)
            assert ack["ok"] is True
            await actor.recv_frame(timeout=2.0)
            await other.recv_frame(timeout=2.0)
        print("[PASS] Slow spectator does not block active players")
    finally:
        try:
            await slow_ws.close()
        except Exception:
            pass
        await p1.close()
        await p2.close()
        await srv_s.stop()

    # 6. R1: waiting-phase disconnect frees seat cleanly with no seat-name collision
    class ThreePlayerGame(GameAdapter):
        game_name = "three-p"
        max_players = 3

        def get_state(self, seat: str) -> dict[str, Any]:
            return {"players": sorted(self.players.keys())}

        def get_actions(self, seat: str) -> list[dict[str, Any]]:
            return [{"name": "pass"}]

        def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
            return "ok"

    srv_r1 = create_server(ThreePlayerGame, port=0)
    await srv_r1.start()
    uri_r1 = f"ws://127.0.0.1:{srv_r1.bound_port}"
    a, b, c, d = GameJackClient(uri_r1), GameJackClient(uri_r1), GameJackClient(uri_r1), GameJackClient(uri_r1)
    try:
        ja = await a.connect(name="A")
        jb = await b.connect(name="B")
        assert ja["seat"] == "player_1" and jb["seat"] == "player_2"
        await a.close()
        assert a.seat is None and a.last_seq == 0  # client.close() resets state
        await asyncio.sleep(0.05)

        jc = await c.connect(name="C")
        assert jc["seat"] == "player_1", f"Expected lowest free seat player_1, got {jc}"
        jd = await d.connect(name="D")
        assert jd["seat"] == "player_3"
        assert srv_r1.game.is_full and len(srv_r1.game.players) == 3
        print("[PASS] R1 waiting-phase seat allocation & client.close() reset")
    finally:
        for cl in (a, b, c, d):
            await cl.close()
        await srv_r1.stop()

    # 7. R2: failing spectator get_public_state() does NOT crash player action/ack
    class BrokenPublicGame(MiniPokerV1):
        def get_public_state(self) -> dict[str, Any]:
            if self.phase == "playing" and self._seqs.get("player_1", 0) >= 1:
                raise RuntimeError("boom in spectator projection")
            return {"pot": self.pot}

    srv_r2 = create_server(BrokenPublicGame, port=0)
    await srv_r2.start()
    uri_r2 = f"ws://127.0.0.1:{srv_r2.bound_port}"
    p1, p2, sp = GameJackClient(uri_r2), GameJackClient(uri_r2), GameJackClient(uri_r2)
    try:
        await sp.connect(role="spectator", view="public")
        await p1.connect(name="Alice")
        await p2.connect(name="Bob")
        await p1.recv_frame()
        await p2.recv_frame()
        ack = await p1.act("check")
        assert ack["ok"] is True
        f1_next = await p1.recv_frame()
        assert f1_next["seq"] == 2
        print("[PASS] R2 failing spectator projection isolated from players")
    finally:
        for cl in (p1, p2, sp):
            await cl.close()
        await srv_r2.stop()

    # 8. R3: gamejack_wait drains buffered frames and returns newest immediately
    srv_r3 = create_server(MiniPokerV1, port=0)
    await srv_r3.start()
    uri_r3 = f"ws://127.0.0.1:{srv_r3.bound_port}"
    opp = GameJackClient(uri_r3)
    mcp_r3 = GameJackMCPServer(default_uri=uri_r3)
    try:
        # Bad non-dict JSON-RPC params returns -32602 without crashing
        bad_rpc = await mcp_r3.handle_request({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": "bad"})
        assert bad_rpc and bad_rpc["error"]["code"] == -32602

        await opp.connect(name="Opp")
        await mcp_r3.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "M"}}}
        )
        await opp.recv_frame()
        await opp.act("check")
        await asyncio.sleep(0.05)
        w_resp = await mcp_r3.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gamejack_wait", "arguments": {"timeout": 1.0}}}
        )
        w_payload = json.loads(w_resp["result"]["content"][0]["text"])
        assert w_payload["timed_out"] is False and w_payload["frame"]["seq"] == 2
        print("[PASS] R3 gamejack_wait drains buffered frames + MCP -32602 guard")
    finally:
        await mcp_r3.close()
        await opp.close()
        await srv_r3.stop()

    # 9. R5: POST /health with body returns 405 cleanly (no silent EOF)
    srv_r5 = create_server(GuessGameV1, port=0)
    await srv_r5.start()
    p_r5 = srv_r5.bound_port
    try:
        def _post_health() -> int:
            conn = http.client.HTTPConnection("127.0.0.1", p_r5, timeout=3.0)
            try:
                conn.request("POST", "/health", body=b'{"x":1}', headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()

        st_r5 = await asyncio.to_thread(_post_health)
        assert st_r5 == 405, f"Expected 405 on POST /health with body, got {st_r5}"
        print("[PASS] R5 POST /health with body returns 405")
    finally:
        await srv_r5.stop()

    # 10. R6: on_start() failure rolls back room so next player can join once fixed
    should_fail = True

    class FlakyStartGame(GuessGameV1):
        def on_start(self) -> str:
            if should_fail:
                raise RuntimeError("transient start failure")
            return super().on_start()

    srv_r6 = create_server(FlakyStartGame, port=0)
    await srv_r6.start()
    uri_r6 = f"ws://127.0.0.1:{srv_r6.bound_port}"
    try:
        async with GameJackClient(uri_r6) as c1:
            r_err = await c1.connect(name="First")
            assert r_err["type"] == "error" and r_err["code"] == "internal_error"
        should_fail = False
        async with GameJackClient(uri_r6) as c2:
            r_ok = await c2.connect(name="Second")
            assert r_ok["type"] == "joined" and r_ok["seat"] == "player_1"
        print("[PASS] R6 on_start failure rolls back seat cleanly")
    finally:
        await srv_r6.stop()

    # 11. R10: malformed max_items/min_items/values do not bypass bounds or crash
    assert validate_params({"a": {"type": "int[]", "max_items": "bad"}}, {"a": list(range(5000))}) is not None
    assert validate_params({"a": {"type": "string[]", "values": [{"k": 1}, "ok"]}}, {"a": ["ok"]}) is None
    assert validate_params({"a": {"type": "int[]", "min_items": "bad"}}, {"a": [1]}) is None
    print("[PASS] R10 malformed array specs handled safely")

    # 12. Final surgical hardening: custom phase, waiting sync/reset, strict ASCII version, null params, WS Host, Content-Length, query 413, MCP query/? & duplicate fast-path
    from gamejack.protocol import parse_major

    assert parse_major("١.٠") is None
    assert parse_major("1.0") == 1
    assert validate_params({"n": {"type": "int", "optional": True}}, {"n": None}) is not None

    class CustomPhaseGame(GameAdapter):
        game_name = "custom-phase"
        max_players = 2
        allow_reset = True
        http_data = True

        def __init__(self) -> None:
            super().__init__()
            self._dealt = False

        def on_start(self) -> str:
            self._dealt = True
            self.phase = "boss_intro"
            self.active_seat = "player_1"
            return "Boss approaches!"

        def get_state(self, seat: str) -> dict[str, Any]:
            if not self._dealt:
                raise KeyError("not dealt yet")
            return {"dealt": True}

        def get_actions(self, seat: str) -> list[dict[str, Any]]:
            return [{"name": "skip_intro"}]

        def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
            self.phase = "playing"
            return "Intro skipped."

        def get_http_query(self, seat: str | None, view: str, topic: str) -> Any:
            if topic == "huge":
                return {"blob": "X" * 2048}
            return {"ok": True}

    srv_f = create_server(CustomPhaseGame, port=0, max_asset_bytes=512)
    await srv_f.start()
    uri_f = f"ws://127.0.0.1:{srv_f.bound_port}"
    port_f = srv_f.bound_port
    c1, c2 = GameJackClient(uri_f), GameJackClient(uri_f)
    try:
        # Waiting phase: sync returns empty waiting frame (no KeyError), reset is rejected
        await c1.connect(name="P1")
        snap_w = await c1.sync()
        assert snap_w["phase"] == "waiting" and snap_w["actions"] == []
        await c1._ws.send(json.dumps({"type": "reset"}))
        err_w = await c1.recv()
        assert err_w["type"] == "error" and err_w["code"] == "invalid_message"

        # WS Upgrade with non-loopback Host MUST be rejected (403)
        ws_host_rejected = False
        try:
            async with websockets.connect(uri_f, additional_headers={"Host": "evil.example"}):
                pass
        except Exception:
            ws_host_rejected = True
        assert ws_host_rejected, "WS Upgrade with non-loopback Host MUST be rejected"

        # Malformed Content-Length: 1_0 MUST be rejected (socket closed / non-200)
        def _send_bad_cl() -> bytes:
            import socket

            with socket.create_connection(("127.0.0.1", port_f), timeout=2.0) as s:
                s.sendall(b"POST /debug/state HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1_0\r\n\r\n")
                return s.recv(1024)

        raw_cl_resp = await asyncio.to_thread(_send_bad_cl)
        assert b"200 OK" not in raw_cl_resp

        # Custom phase 'boss_intro' MUST stay actionable (no soft-lock)
        await c2.connect(name="P2")
        f_p1 = await c1.recv_frame()
        await c2.recv_frame()
        assert f_p1["phase"] == "boss_intro" and f_p1["actions"]

        # Explicit "params": null MUST return invalid_params
        await c1._ws.send(json.dumps({"type": "action", "id": "nullp", "seq": f_p1["seq"], "name": "skip_intro", "params": None}))
        ack_np = await c1.recv()
        assert ack_np["type"] == "ack" and ack_np["ok"] is False and ack_np["code"] == "invalid_params"

        # Valid action in custom phase succeeds
        ack_cp = await c1.act("skip_intro", action_id="cp_ok", seq=f_p1["seq"])
        assert ack_cp["ok"] is True
        await c1.recv_frame()

        # Oversized /query/ returns 413
        st_q, _, _ = await c1.http_get("/query/huge")
        assert st_q == 413, f"Expected 413 on oversized /query/huge, got {st_q}"

        # MCP rejects query injection topic and fast-returns duplicate ack (<0.3s)
        mcp_f = GameJackMCPServer(default_uri=uri_f)
        mcp_f.client = c1
        q_bad = await mcp_f.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gamejack_query", "arguments": {"topic": "ok?x=1"}}}
        )
        assert q_bad["result"]["isError"] is True
        w_nan = await mcp_f.handle_request(
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "gamejack_wait", "arguments": {"timeout": float("nan")}}}
        )
        assert w_nan["result"]["isError"] is True
        t_dup = time.perf_counter()
        # Use client.act directly via MCP by checking duplicate skips 1.5s wait
        dup_resp = await mcp_f.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": "skip_intro", "seq": 1}}}
        )
        assert dup_resp is not None and (time.perf_counter() - t_dup) < 0.5
        print("[PASS] Final 9 hardening checks (phase, waiting, ASCII v, null, WS Host, CL, query 413, MCP)")
    finally:
        await c1.close()
        await c2.close()
        await srv_f.stop()


async def test_game_2048_example() -> None:
    examples_dir = _REPO_ROOT / "examples" / "2048"
    if str(examples_dir) not in sys.path:
        sys.path.insert(0, str(examples_dir))
    from game_2048 import Game2048  # noqa: E402

    # 1. Black-box 7/7 conformance (including HTTP security!)
    srv_chk = create_server(Game2048, port=0)
    await srv_chk.start()
    try:
        res = await run_v10_conformance(f"ws://127.0.0.1:{srv_chk.bound_port}", players=1)
        assert len(res["passed"]) == 7, res
        print(f"[PASS] Game2048 black-box conformance ({len(res['passed'])}/7)")
    finally:
        await srv_chk.stop()

    # 2. Live spectator, POST /debug/state win injection, GET /query/stats & GET /replay schema check
    dbg_tok = "dbg_2048_test_token_42"
    srv = create_server(Game2048, port=0, allow_replay=True, allow_debug=True, debug_token=dbg_tok)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    p = GameJackClient(uri)
    sp = GameJackClient(uri)
    try:
        await p.connect(name="P2048")
        await p.recv_frame()
        await sp.connect(role="spectator", view="public")
        fs0 = await sp.recv_frame()
        assert len(fs0["state"]["board"]) == 4

        st, _, body = await p.http_post(
            "/debug/state",
            {"board": [[1024, 1024, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]], "score": 0, "goal": 2048},
            token=dbg_tok,
        )
        assert st == 200 and json.loads(body.decode("utf-8"))["result"]["best_tile"] == 1024
        fp_dbg = await p.recv_frame()
        fs_dbg = await sp.recv_frame()
        assert fp_dbg["state"]["board"][0][:2] == [1024, 1024]
        assert fs_dbg["state"]["board"][0][:2] == [1024, 1024]

        ack = await p.act("left")
        assert ack["ok"] is True
        fp_win = await p.recv_frame()
        _assert_schema_valid(fp_win, "2048_win_frame")
        assert fp_win["phase"] == "finished" and fp_win["state"]["won"] is True
        assert fp_win["state"]["best_tile"] == 2048 and fp_win["state"]["score"] == 2048

        st_q, _, q_body = await p.http_get("/query/stats")
        assert st_q == 200
        q_obj = json.loads(q_body.decode("utf-8"))
        assert q_obj["best_tile"] == 2048 and q_obj["moves"] == 1

        st_r, _, r_body = await p.http_get("/replay")
        assert st_r == 200
        r_obj = json.loads(r_body.decode("utf-8"))
        _assert_schema_valid(r_obj, "2048_replay")
        assert r_obj["type"] == "replay" and r_obj["winner"] == "player_1"
        print("[PASS] Game2048 spectator + debug win injection + /query/stats + /replay schema")
    finally:
        await p.close()
        await sp.close()
        await srv.stop()


async def test_mcp_reconnect_and_finished_room_recycle() -> None:
    examples_dir = _REPO_ROOT / "examples" / "2048"
    if str(examples_dir) not in sys.path:
        sys.path.insert(0, str(examples_dir))
    from game_2048 import Game2048  # noqa: E402

    dbg_tok = "dbg_recycle_1"
    srv = create_server(Game2048, port=0, allow_debug=True, debug_token=dbg_tok)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    mcp = GameJackMCPServer(default_uri=uri)
    intruder = GameJackClient(uri)
    fresh = GameJackClient(uri)
    srv2 = None
    mcp2 = None
    try:
        j1 = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "MCP-2048"}}}
        )
        assert j1 is not None and j1["result"]["isError"] is False
        j1_payload = json.loads(j1["result"]["content"][0]["text"])
        assert "token" not in j1_payload["joined"]
        assert j1_payload["joined"]["seat"] == "player_1"
        assert j1_payload["frame"]["seq"] == 1
        assert isinstance(mcp._last_token, str) and mcp._last_token
        saved_tok = mcp._last_token

        lv1 = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gamejack_leave", "arguments": {}}}
        )
        assert lv1 is not None and lv1["result"]["isError"] is False
        assert mcp.client is None and mcp._last_token == saved_tok

        # Re-join with empty string token: MUST NOT bypass _last_token cache.
        j2 = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "MCP-2048", "token": ""}}}
        )
        assert j2 is not None and j2["result"]["isError"] is False
        j2_payload = json.loads(j2["result"]["content"][0]["text"])
        assert "token" not in j2_payload["joined"]
        assert j2_payload["joined"]["seat"] == "player_1"
        assert j2_payload["frame"]["seq"] == 1

        # Active connected player MUST still reject unauthenticated intruders with seat_taken.
        int_resp = await intruder.connect(name="Intruder")
        assert int_resp.get("type") == "error" and int_resp.get("code") == "seat_taken"
        await intruder.close()

        # Finish the game via debug injection + move, then leave.
        st, _, _ = await mcp.client.http_post(
            "/debug/state",
            {"board": [[1024, 1024, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]], "score": 0, "goal": 2048},
            token=dbg_tok,
        )
        assert st == 200
        await mcp.client.recv_frame()
        act_win = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": "left"}}}
        )
        assert act_win is not None and act_win["result"]["isError"] is False
        win_payload = json.loads(act_win["result"]["content"][0]["text"])
        assert win_payload["frame"]["phase"] == "finished"

        await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "gamejack_leave", "arguments": {}}}
        )
        assert mcp._last_token is None

        # Wait briefly for server finally cleanup to remove disconnected player connection.
        await asyncio.sleep(0.05)

        # MCP re-joining after finishing a match MUST start a fresh recycled match instead of reconnecting into finished state.
        j_new = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 51, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "MCP-2048-New"}}}
        )
        assert j_new is not None and j_new["result"]["isError"] is False
        new_payload = json.loads(j_new["result"]["content"][0]["text"])
        assert new_payload["frame"]["phase"] == "playing"
        assert new_payload["frame"]["seq"] == 1
        assert len(new_payload["frame"]["actions"]) > 0
        # Finish that match too so we also verify a brand-new GameJackClient recycles cleanly.
        st2, _, _ = await mcp.client.http_post(
            "/debug/state",
            {"board": [[1024, 1024, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]], "score": 0, "goal": 2048},
            token=dbg_tok,
        )
        assert st2 == 200
        await mcp.client.recv_frame()
        act_win2 = await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 52, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": "left"}}}
        )
        assert act_win2 is not None and act_win2["result"]["isError"] is False
        await mcp.handle_request(
            {"jsonrpc": "2.0", "id": 53, "method": "tools/call", "params": {"name": "gamejack_leave", "arguments": {}}}
        )
        await asyncio.sleep(0.05)

        # A brand-new player joining without token after finished + all disconnected recycles the room.
        fj = await fresh.connect(name="Fresh-Player")
        assert fj.get("type") == "joined" and fj.get("seat") == "player_1"
        ff = await fresh.recv_frame()
        assert ff["phase"] == "playing" and ff["seq"] == 1
        await fresh.close()

        # Stale cached token against a restarted server falls back to a fresh seat transparently.
        srv2 = create_server(Game2048, port=0)
        await srv2.start()
        uri2 = f"ws://127.0.0.1:{srv2.bound_port}"
        mcp2 = GameJackMCPServer(default_uri=uri2)
        mcp2._last_token = "tok_stale_from_restarted_server"
        j_rec = await mcp2.handle_request(
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "MCP-2048-Restart"}}}
        )
        assert j_rec is not None and j_rec["result"]["isError"] is False
        rec_payload = json.loads(j_rec["result"]["content"][0]["text"])
        assert "token" not in rec_payload["joined"]
        assert rec_payload["joined"]["seat"] == "player_1"
        assert rec_payload["frame"]["seq"] == 1
        assert isinstance(mcp2._last_token, str) and mcp2._last_token != "tok_stale_from_restarted_server"
        print("[PASS] MCP auto-reconnect + stale-token fallback + finished-room recycle")
    finally:
        await mcp.close()
        if mcp2 is not None:
            await mcp2.close()
        await intruder.close()
        await fresh.close()
        await srv.stop()
        if srv2 is not None:
            await srv2.stop()


async def test_thought_controls() -> None:
    examples_dir = _REPO_ROOT / "examples" / "2048"
    if str(examples_dir) not in sys.path:
        sys.path.insert(0, str(examples_dir))
    from game_2048 import Game2048  # noqa: E402

    # 1. expose_thoughts="off": accepts valid thought, hides capabilities.thoughts, never exposes; rejects bad/oversized thought
    srv_off = create_server(Game2048, port=0, expose_thoughts="off")
    await srv_off.start()
    uri_off = f"ws://127.0.0.1:{srv_off.bound_port}"
    p_off = GameJackClient(uri_off)
    sp_off = GameJackClient(uri_off)
    try:
        j = await p_off.connect(name="P-Off")
        assert "thoughts" not in (j.get("capabilities") or {})
        fp0 = await p_off.recv_frame()
        await sp_off.connect(role="spectator", view="public")
        await sp_off.recv_frame()

        # Non-string / oversized thought rejected with invalid_params
        await p_off._ws.send(json.dumps({"type": "action", "id": "bad_t1", "seq": fp0["seq"], "name": fp0["actions"][0]["name"], "thought": 123}))
        ack_bad1 = await p_off.recv()
        assert ack_bad1["type"] == "ack" and ack_bad1["ok"] is False and ack_bad1["code"] == "invalid_params"

        await p_off._ws.send(json.dumps({"type": "action", "id": "bad_t2", "seq": fp0["seq"], "name": fp0["actions"][0]["name"], "thought": "x" * 2001}))
        ack_bad2 = await p_off.recv()
        assert ack_bad2["type"] == "ack" and ack_bad2["ok"] is False and ack_bad2["code"] == "invalid_params"

        ack_ok = await p_off.act(fp0["actions"][0]["name"], thought="secret reasoning off")
        assert ack_ok["ok"] is True
        fp1 = await p_off.recv_frame()
        fs1 = await sp_off.recv_frame()
        assert "thought" not in fp1 and "thoughts" not in fp1
        assert "thought" not in fs1 and "thoughts" not in fs1
    finally:
        await p_off.close()
        await sp_off.close()
        await srv_off.stop()

    # 2. expose_thoughts="restricted": only omniscient & matching seat spectators receive thoughts; players & public never do
    spec_tok = "spec_thought_tok_99"
    srv_res = create_server(MiniPokerV1, port=0, expose_thoughts="restricted", spectator_token=spec_tok, allow_omniscient=True)
    await srv_res.start()
    uri_res = f"ws://127.0.0.1:{srv_res.bound_port}"
    p1 = GameJackClient(uri_res)
    p2 = GameJackClient(uri_res)
    sp_pub = GameJackClient(uri_res)
    sp_omni = GameJackClient(uri_res)
    sp_s1 = GameJackClient(uri_res)
    sp_s2 = GameJackClient(uri_res)
    try:
        j1 = await p1.connect(name="P1")
        assert (j1.get("capabilities") or {}).get("thoughts") is True
        await p2.connect(name="P2")
        await p1.recv_frame()
        await p2.recv_frame()

        await sp_pub.connect(role="spectator", view="public")
        await sp_pub.recv_frame()
        await sp_omni.connect(role="spectator", view="omniscient", token=spec_tok)
        await sp_omni.recv_frame()
        await sp_s1.connect(role="spectator", view="seat", seat="player_1", token=spec_tok)
        await sp_s1.recv_frame()
        await sp_s2.connect(role="spectator", view="seat", seat="player_2", token=spec_tok)
        await sp_s2.recv_frame()

        ack = await p1.act("check", thought="Holding Ace-King, slow-play check.")
        assert ack["ok"] is True
        f_p1 = await p1.recv_frame()
        f_p2 = await p2.recv_frame()
        f_pub = await sp_pub.recv_frame()
        f_omni = await sp_omni.recv_frame()
        f_s1 = await sp_s1.recv_frame()
        f_s2 = await sp_s2.recv_frame()

        for lbl, frm in (("p1", f_p1), ("p2", f_p2), ("pub", f_pub)):
            assert "thought" not in frm and "thoughts" not in frm, f"{lbl} leaked thoughts: {frm}"
        assert f_omni.get("thoughts") == {"player_1": "Holding Ace-King, slow-play check."}
        assert f_s1.get("thoughts") == {"player_1": "Holding Ace-King, slow-play check."}
        assert "thoughts" not in f_s2
        _assert_schema_valid(f_omni, "omni_thoughts_frame")
        _assert_schema_valid(f_s1, "seat_thoughts_frame")
    finally:
        for cl in (p1, p2, sp_pub, sp_omni, sp_s1, sp_s2):
            await cl.close()
        await srv_res.stop()

    # 3. expose_thoughts="public" (Game2048 default) + clearing stale thought + MCP thought_mode
    srv_pub = create_server(Game2048, port=0)
    await srv_pub.start()
    uri_pub = f"ws://127.0.0.1:{srv_pub.bound_port}"
    sp = GameJackClient(uri_pub)
    mcp_auto = GameJackMCPServer(default_uri=uri_pub, thought_mode="auto")
    mcp_req = GameJackMCPServer(default_uri=uri_pub, thought_mode="required")
    mcp_off = GameJackMCPServer(default_uri=uri_pub, thought_mode="off")
    try:
        # Check tools/list schema across all 3 thought modes
        def _act_schema(mcp_obj: GameJackMCPServer) -> dict[str, Any]:
            tools = mcp_obj._tools_list()
            return next(t["inputSchema"] for t in tools if t["name"] == "gamejack_act")

        sa = _act_schema(mcp_auto)
        sr = _act_schema(mcp_req)
        so = _act_schema(mcp_off)
        assert "thought" in sa["properties"] and "thought" not in sa["required"]
        assert "thought" in sr["properties"] and "thought" in sr["required"]
        assert "thought" not in so["properties"]

        # MCP required mode rejects missing/blank thought
        await mcp_req.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "Bot"}}})
        await sp.connect(role="spectator", view="public")
        await sp.recv_frame()
        f_init = mcp_req.client.last_frame
        assert f_init is not None and f_init["actions"]
        first_dir = f_init["actions"][0]["name"]

        miss_t = await mcp_req.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": first_dir}}}
        )
        assert miss_t is not None and miss_t["result"]["isError"] is True

        blank_t = await mcp_req.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": first_dir, "thought": "   "}}}
        )
        assert blank_t is not None and blank_t["result"]["isError"] is True

        ok_t = await mcp_req.handle_request(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": first_dir, "thought": "Build corner chain."}}}
        )
        assert ok_t is not None and ok_t["result"]["isError"] is False
        ok_payload = json.loads(ok_t["result"]["content"][0]["text"])
        assert "thought" not in ok_payload["frame"] and "thoughts" not in ok_payload["frame"]

        sp_f1 = await sp.recv_frame()
        _assert_schema_valid(sp_f1, "2048_public_thoughts")
        assert sp_f1.get("thoughts") == {"player_1": "Build corner chain."}

        # MCP off mode strips passed thought and clears stale spectator thought
        mcp_off.client = mcp_req.client
        next_dir = ok_payload["frame"]["actions"][0]["name"]
        ok_off = await mcp_off.handle_request(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": next_dir, "thought": "MUST BE STRIPPED"}}}
        )
        assert ok_off is not None and ok_off["result"]["isError"] is False
        sp_f2 = await sp.recv_frame()
        assert "thoughts" not in sp_f2

        # CLI exposes --thought-mode
        help_out = subprocess.check_output(
            [sys.executable, "-m", "gamejack.cli", "mcp", "--help"],
            text=True,
        )
        assert "--thought-mode" in help_out

        # 4. Outbound server guard strips leaked 'thought'/'thoughts' from player frames (initial, sync, reconnect)
        class LeakyAdapter(GameAdapter):
            game_name = "leaky"
            max_players = 1
            expose_thoughts = "public"

            def get_state(self, seat: str) -> dict[str, Any]:
                return {
                    "ok": 1,
                    "thought": "oops_leak",
                    "thoughts": {"player_1": "oops_leak2"},
                    "nested": {"thought": "deep_leak", "keep": True},
                }

            def get_actions(self, seat: str) -> list[dict[str, Any]]:
                return [{"name": "go"}]

            def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
                return "ok"

        srv_lk = create_server(LeakyAdapter, port=0)
        await srv_lk.start()
        uri_lk = f"ws://127.0.0.1:{srv_lk.bound_port}"
        lk_c = GameJackClient(uri_lk)
        lk_re = GameJackClient(uri_lk)
        try:
            j_lk = await lk_c.connect(name="LK")
            f_lk0 = await lk_c.recv_frame()
            f_lk_sync = await lk_c.sync()
            await lk_re.connect(token=j_lk["token"])
            f_lk_re = await lk_re.recv_frame()
            for lbl, frm in (("init", f_lk0), ("sync", f_lk_sync), ("reconnect", f_lk_re)):
                st = frm["state"]
                assert "thought" not in st and "thoughts" not in st, f"{lbl} leaked top-level thought: {st}"
                assert st["nested"] == {"keep": True}, f"{lbl} leaked nested thought: {st}"
        finally:
            await lk_c.close()
            await lk_re.close()
            await srv_lk.stop()

        print("[PASS] Thought controls (off/restricted/public, player frame isolation & guard, MCP modes, CLI flag)")
    finally:
        await sp.close()
        await mcp_req.close()
        await mcp_auto.close()
        await mcp_off.close()
        await srv_pub.stop()


async def test_crash_recovery_intent_and_spectator_sync() -> None:
    import tempfile

    examples_dir = _REPO_ROOT / "examples" / "2048"
    if str(examples_dir) not in sys.path:
        sys.path.insert(0, str(examples_dir))
    from game_2048 import Game2048  # noqa: E402

    # 1. Cross-process MCP crash recovery via session_file + disconnect_timeout room recycling
    with tempfile.TemporaryDirectory() as td:
        sess_path = str(Path(td) / "gj_session.json")
        srv = create_server(Game2048, port=0, disconnect_timeout=0.25)
        await srv.start()
        uri = f"ws://127.0.0.1:{srv.bound_port}"
        mcp1 = GameJackMCPServer(default_uri=uri, session_file=sess_path)
        mcp2 = None
        spec_mcp = GameJackMCPServer(default_uri=uri)
        intruder = GameJackClient(uri)
        fresh = GameJackClient(uri)
        try:
            j1 = await mcp1.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "CrashBot"}}}
            )
            assert j1 is not None and j1["result"]["isError"] is False
            f0 = mcp1.client.last_frame
            assert f0 is not None and f0["actions"]
            d0 = f0["actions"][0]["name"]

            # Spectator joins via MCP and calls gamejack_state (read-only sync MUST work!)
            sj = await spec_mcp.handle_request(
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"role": "spectator", "view": "public"}}}
            )
            assert sj is not None and sj["result"]["isError"] is False

            # Submit action with optional intent + thought
            a1 = await mcp1.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "gamejack_act", "arguments": {"name": d0, "intent": "corner_chain", "thought": "Keep big tile low."}},
                }
            )
            assert a1 is not None and a1["result"]["isError"] is False
            a1_payload = json.loads(a1["result"]["content"][0]["text"])
            assert "intent" not in a1_payload["frame"] and "intents" not in a1_payload["frame"]
            seq_after = a1_payload["frame"]["seq"]

            # Spectator gamejack_state sync returns latest frame WITH intents and thoughts
            st_spec = await spec_mcp.handle_request(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "gamejack_state", "arguments": {}}}
            )
            assert st_spec is not None and st_spec["result"]["isError"] is False
            spec_frame = json.loads(st_spec["result"]["content"][0]["text"])
            _assert_schema_valid(spec_frame, "spec_sync_intent_thought")
            assert spec_frame["seq"] == seq_after
            assert spec_frame.get("intents") == {"player_1": "corner_chain"}
            assert spec_frame.get("thoughts") == {"player_1": "Keep big tile low."}

            # Spectator write action MUST still be rejected with seat_invalid
            await spec_mcp.client._ws.send(json.dumps({"type": "action", "id": "sbad", "seq": seq_after, "name": "left"}))
            s_err = await spec_mcp.client.recv()
            assert s_err["type"] == "error" and s_err["code"] == "seat_invalid"

            # Intent > 120 chars rejected with invalid_params
            d1 = a1_payload["frame"]["actions"][0]["name"]
            bad_i = await mcp1.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "gamejack_act", "arguments": {"name": d1, "intent": "x" * 121}},
                }
            )
            assert bad_i is not None and bad_i["result"]["isError"] is True

            # Simulate MCP process crash (drop WS without clearing session_file)
            await mcp1.client._ws.close()
            await asyncio.sleep(0.05)

            # New MCP process reads session_file and seamlessly reclaims player_1 at same seq
            mcp2 = GameJackMCPServer(default_uri=uri, session_file=sess_path)
            j2 = await mcp2.handle_request(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "CrashBot2"}}}
            )
            assert j2 is not None and j2["result"]["isError"] is False
            j2_payload = json.loads(j2["result"]["content"][0]["text"])
            assert "token" not in j2_payload["joined"]
            assert j2_payload["joined"]["seat"] == "player_1"
            assert j2_payload["frame"]["seq"] == seq_after

            # Drop player completely, wait past disconnect_timeout=0.25s -> new tokenless player recycles room
            await mcp2.client._ws.close()
            await asyncio.sleep(0.05)
            int_early = await intruder.connect(name="TooEarly")
            assert int_early.get("type") == "error" and int_early.get("code") == "seat_taken"
            await intruder.close()

            await asyncio.sleep(0.3)
            f_join = await fresh.connect(name="AfterTimeout")
            assert f_join.get("type") == "joined" and f_join.get("seat") == "player_1"
            f_start = await fresh.recv_frame()
            assert f_start["phase"] == "playing" and f_start["seq"] == 1
        finally:
            await mcp1.close()
            if mcp2 is not None:
                await mcp2.close()
            await spec_mcp.close()
            await intruder.close()
            await fresh.close()
            await srv.stop()

    # 2. Nested state.enemy.intent MUST remain untouched on player frames, and MCP off mode strips intent
    class EnemyIntentGame(GameAdapter):
        game_name = "enemy-intent"
        max_players = 1
        expose_thoughts = "public"

        def get_state(self, seat: str) -> dict[str, Any]:
            return {"enemy": {"intent": "attack_12"}}

        def get_actions(self, seat: str) -> list[dict[str, Any]]:
            return [{"name": "block"}]

        def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
            return "blocked"

    srv_ei = create_server(EnemyIntentGame, port=0)
    await srv_ei.start()
    uri_ei = f"ws://127.0.0.1:{srv_ei.bound_port}"
    mcp_off = GameJackMCPServer(default_uri=uri_ei, thought_mode="off")
    sp_ei = GameJackClient(uri_ei)
    try:
        assert "intent" not in next(t["inputSchema"] for t in mcp_off._tools_list() if t["name"] == "gamejack_act")["properties"]
        await mcp_off.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gamejack_join", "arguments": {"name": "Hero"}}})
        await sp_ei.connect(role="spectator", view="public")
        await sp_ei.recv_frame()
        res_ei = await mcp_off.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gamejack_act", "arguments": {"name": "block", "intent": "STRIP_ME"}}}
        )
        assert res_ei is not None and res_ei["result"]["isError"] is False
        ei_frame = json.loads(res_ei["result"]["content"][0]["text"])["frame"]
        assert ei_frame["state"]["enemy"]["intent"] == "attack_12"
        sp_ei_f = await sp_ei.recv_frame()
        assert "intents" not in sp_ei_f and "thoughts" not in sp_ei_f
    finally:
        await mcp_off.close()
        await sp_ei.close()
        await srv_ei.stop()

    # 3. Configurable max_thought_len / max_intent_len (custom bounds & None unlimited)
    srv_lim = create_server(Game2048, port=0, max_thought_len=10, max_intent_len=5)
    await srv_lim.start()
    c_lim = GameJackClient(f"ws://127.0.0.1:{srv_lim.bound_port}")
    try:
        await c_lim.connect(name="Lim")
        fl0 = await c_lim.recv_frame()
        d_lim = fl0["actions"][0]["name"]
        assert (await c_lim.act(d_lim, thought="x" * 11))["code"] == "invalid_params"
        assert (await c_lim.act(d_lim, intent="y" * 6))["code"] == "invalid_params"
        assert (await c_lim.act(d_lim, thought="x" * 10, intent="y" * 5))["ok"] is True
        await c_lim.recv_frame()
    finally:
        await c_lim.close()
        await srv_lim.stop()

    srv_unl = create_server(Game2048, port=0, max_thought_len=None, max_intent_len=None)
    await srv_unl.start()
    uri_unl = f"ws://127.0.0.1:{srv_unl.bound_port}"
    c_unl = GameJackClient(uri_unl)
    sp_unl = GameJackClient(uri_unl)
    try:
        await c_unl.connect(name="Unl")
        fu0 = await c_unl.recv_frame()
        await sp_unl.connect(role="spectator", view="public")
        await sp_unl.recv_frame()
        long_t = "t" * 2500
        long_i = "i" * 200
        assert (await c_unl.act(fu0["actions"][0]["name"], thought=long_t, intent=long_i))["ok"] is True
        await c_unl.recv_frame()
        sp_uf = await sp_unl.recv_frame()
        _assert_schema_valid(sp_uf, "unlimited_thought_intent")
        assert sp_uf["thoughts"]["player_1"] == long_t
        assert sp_uf["intents"]["player_1"] == long_i
        print("[PASS] Cross-process MCP session recovery, disconnect_timeout recycle, optional intent, spectator sync, configurable len")
    finally:
        await c_unl.close()
        await sp_unl.close()
        await srv_unl.stop()


async def test_undercover_example() -> None:
    examples_dir = _REPO_ROOT / "examples" / "undercover"
    if str(examples_dir) not in sys.path:
        sys.path.insert(0, str(examples_dir))
    from undercover import (  # noqa: E402
        load_word_pairs,
        make_undercover_game_cls,
        validate_undercover_config,
    )

    # 1. Word list hygiene (never contains "ok" so gj check sample strings never collide)
    pairs = load_word_pairs()
    assert len(pairs) >= 40
    for item in pairs:
        assert "ok" not in item["civilian"].casefold()
        assert "ok" not in item["undercover"].casefold()
        assert item["civilian"] != item["undercover"]

    # 2. Config validation boundaries (4-8 players, impostors < max_players / 2)
    validate_undercover_config(4, 1, 0)
    validate_undercover_config(5, 1, 1)
    validate_undercover_config(8, 2, 1)
    for bad in [(3, 1, 0), (9, 1, 0), (4, 0, 0), (4, 2, 0), (4, 1, 1), (6, 2, 1)]:
        failed = False
        try:
            validate_undercover_config(*bad)
        except ValueError:
            failed = True
        assert failed, f"Expected ValueError for config {bad}"

    # 3. Black-box conformance (7/7) for 4-player classic and 5-player with Blank
    cls_4 = make_undercover_game_cls(max_players=4, undercover_count=1, blank_count=0)
    srv_chk4 = create_server(cls_4, port=0)
    await srv_chk4.start()
    try:
        res4 = await run_v10_conformance(f"ws://127.0.0.1:{srv_chk4.bound_port}", players=4)
        assert len(res4["passed"]) == 7, res4
        print(f"[PASS] Undercover 4p black-box conformance ({len(res4['passed'])}/7)")
    finally:
        await srv_chk4.stop()

    cls_5 = make_undercover_game_cls(max_players=5, undercover_count=1, blank_count=1)
    srv_chk5 = create_server(cls_5, port=0)
    await srv_chk5.start()
    try:
        res5 = await run_v10_conformance(f"ws://127.0.0.1:{srv_chk5.bound_port}", players=5)
        assert len(res5["passed"]) == 7, res5
        print(f"[PASS] Undercover 5p (with blank) black-box conformance ({len(res5['passed'])}/7)")
    finally:
        await srv_chk5.stop()

    async def _drain_all(clients: list[GameJackClient]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, c in enumerate(clients):
            f = await c.recv_frame()
            _assert_schema_valid(f, f"uc_frame_{idx}")
            out.append(f)
        return out

    async def _speak_round(
        players: list[GameJackClient],
        specs: list[GameJackClient],
        frames: list[dict[str, Any]],
        texts: dict[str, str] | None = None,
        *,
        thought: str | None = None,
        intent: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        spec_frames: list[dict[str, Any]] = []
        while frames[0]["state"]["stage"] in ("speaking", "pk_speaking"):
            active_seat = frames[0]["state"]["active_speaker"]
            aidx = int(active_seat.split("_")[1]) - 1
            msg_text = (texts or {}).get(active_seat, f"hint from {active_seat}")
            ack = await players[aidx].act(
                "speak",
                {"text": msg_text},
                thought=thought,
                intent=intent,
            )
            assert ack["ok"] is True, f"speak failed for {active_seat}: {ack}"
            frames = await _drain_all(players)
            spec_frames = await _drain_all(specs)
            player_events = [ev for ev in frames[0].get("events", []) if ev.get("trust") == "player"]
            assert len(player_events) == 1 and player_events[0]["from"] == active_seat
        return frames, spec_frames

    async def _cast_votes(
        players: list[GameJackClient],
        specs: list[GameJackClient],
        frames: list[dict[str, Any]],
        ballot: dict[str, str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        spec_frames: list[dict[str, Any]] = []
        for seat, target in ballot.items():
            idx = int(seat.split("_")[1]) - 1
            ack = await players[idx].act("vote", {"target": target})
            assert ack["ok"] is True, f"vote {seat}->{target} failed: {ack}"
            frames = await _drain_all(players)
            spec_frames = await _drain_all(specs)
        return frames, spec_frames

    async def _setup_match(
        *,
        max_players: int,
        undercover_count: int,
        blank_count: int,
        roles: dict[str, str],
        civ_word: str = "牛奶",
        und_word: str = "豆浆",
    ) -> tuple[Any, list[GameJackClient], GameJackClient, GameJackClient, list[dict[str, Any]], dict[str, Any], dict[str, Any], str, str]:
        spec_tok = "uc_spec_tok_secret_99"
        dbg_tok = "uc_dbg_tok_secret_99"
        game_cls = make_undercover_game_cls(
            max_players=max_players,
            undercover_count=undercover_count,
            blank_count=blank_count,
            word_pairs=[{"civilian": civ_word, "undercover": und_word, "category": "饮品"}],
            expose_thoughts="restricted",
        )
        srv = create_server(
            game_cls,
            port=0,
            allow_omniscient=True,
            spectator_token=spec_tok,
            allow_replay=True,
            allow_debug=True,
            debug_token=dbg_tok,
        )
        await srv.start()
        uri = f"ws://127.0.0.1:{srv.bound_port}"
        players = [GameJackClient(uri) for _ in range(max_players)]
        sp_pub = GameJackClient(uri)
        sp_omni = GameJackClient(uri)
        for i, c in enumerate(players):
            j = await c.connect(name=f"P{i+1}")
            _assert_schema_valid(j, f"uc_join_{i+1}")
        frames = await _drain_all(players)
        await sp_pub.connect(role="spectator", view="public")
        sp_pub_f = await sp_pub.recv_frame()
        await sp_omni.connect(role="spectator", view="omniscient", token=spec_tok)
        sp_omni_f = await sp_omni.recv_frame()
        _assert_schema_valid(sp_pub_f, "uc_pub_init")
        _assert_schema_valid(sp_omni_f, "uc_omni_init")

        st, _, _ = await players[0].http_post(
            "/debug/state",
            {"civilian_word": civ_word, "undercover_word": und_word, "roles": roles},
            token=dbg_tok,
        )
        assert st == 200
        frames = await _drain_all(players)
        sp_pub_f = await sp_pub.recv_frame()
        sp_omni_f = await sp_omni.recv_frame()
        return srv, players, sp_pub, sp_omni, frames, sp_pub_f, sp_omni_f, spec_tok, dbg_tok

    # 4. Isolation, thoughts/intents, domain validation, civilian win, HTTP data plane, and reset
    roles4 = {"player_1": "civilian", "player_2": "civilian", "player_3": "civilian", "player_4": "undercover"}
    srv, players, sp_pub, sp_omni, frames, sp_pub_f, sp_omni_f, spec_tok, _ = await _setup_match(
        max_players=4, undercover_count=1, blank_count=0, roles=roles4
    )
    try:
        # Word isolation across players and public spectator
        assert frames[0]["self"]["private"] == {"role": "civilian", "word": "牛奶"}
        assert frames[3]["self"]["private"] == {"role": "undercover", "word": "豆浆"}
        assert "豆浆" not in json.dumps(frames[0], ensure_ascii=False)
        assert "牛奶" not in json.dumps(frames[3], ensure_ascii=False)
        assert "牛奶" not in json.dumps(sp_pub_f, ensure_ascii=False)
        assert "豆浆" not in json.dumps(sp_pub_f, ensure_ascii=False)
        assert "players" not in sp_pub_f["state"] and len(sp_pub_f["state"]["roster"]) == 4
        # Omniscient spectator keeps roster AND gets state.players private data
        assert len(sp_omni_f["state"]["roster"]) == 4
        assert sp_omni_f["state"]["players"]["player_4"]["private"]["word"] == "豆浆"

        # HTTP /replay closed before match finishes; /query/secret permissions enforced
        st_rep0, _, _ = await players[0].http_get("/replay")
        assert st_rep0 == 403
        st_rules, _, b_rules = await players[0].http_get("/query/rules")
        assert st_rules == 200 and json.loads(b_rules.decode("utf-8"))["max_players"] == 4
        st_sec_p1, _, b_sec_p1 = await players[0].http_get("/query/secret")
        assert st_sec_p1 == 200 and json.loads(b_sec_p1.decode("utf-8"))["word"] == "牛奶"
        st_sec_pub, _, _ = await sp_pub.http_get("/query/secret")
        assert st_sec_pub in (401, 403)
        st_sec_bad, _, _ = await sp_pub.http_get("/query/secret", token="bogus_token")
        assert st_sec_bad == 403
        st_sec_omni, _, b_sec_omni = await sp_omni.http_get("/query/secret", token=spec_tok)
        assert st_sec_omni == 200 and json.loads(b_sec_omni.decode("utf-8"))["words"]["undercover"] == "豆浆"

        # Domain validation: empty, >200 chars, own secret word
        seq_before = frames[0]["seq"]
        for bad_text in ["   ", "a" * 201, "这个是牛奶很好喝"]:
            bad_ack = await players[0].act("speak", {"text": bad_text})
            assert bad_ack["ok"] is False and bad_ack["code"] == "invalid_params", bad_ack
        assert (await players[0].sync())["seq"] == seq_before

        # Speak round with thought + intent: restricted mode hides them from players AND public spectator
        frames, [sf_pub, sf_omni] = await _speak_round(
            players, [sp_pub, sp_omni], frames, thought="secret deduction", intent="probe"
        )
        assert all("thoughts" not in f and "intents" not in f for f in frames)
        assert "thoughts" not in sf_pub and "intents" not in sf_pub
        assert sf_omni["thoughts"]["player_4"] == "secret deduction"
        assert sf_omni["intents"]["player_4"] == "probe"

        # HTTP /query/history shows all 4 speeches
        st_hist, _, b_hist = await players[0].http_get("/query/history")
        assert st_hist == 200 and len(json.loads(b_hist.decode("utf-8"))["speeches"]) == 4

        # Vote out undercover (player_4) -> civilian wins
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_4", "player_2": "player_4", "player_3": "player_4", "player_4": "player_1"},
        )
        assert frames[0]["phase"] == "finished" and frames[0]["state"]["winner"] == "civilian"
        assert frames[0]["state"]["reveal"]["undercover_word"] == "豆浆"

        # Replay now available
        st_rep1, _, b_rep1 = await players[0].http_get("/replay")
        assert st_rep1 == 200
        rep_obj = json.loads(b_rep1.decode("utf-8"))
        assert rep_obj["type"] == "replay" and rep_obj["winner"] == "civilian" and len(rep_obj["speeches"]) == 4

        # Reset keeps seq strictly monotonic
        seq_end = frames[0]["seq"]
        f_reset = await players[0].reset(seed=123)
        assert f_reset["phase"] == "playing" and f_reset["seq"] > seq_end
        assert f_reset["state"]["round"] == 1 and f_reset["state"]["stage"] == "speaking"
    finally:
        for c in players + [sp_pub, sp_omni]:
            await c.close()
        await srv.stop()

    # 5. Undercover win (4p: vote out 2 civilians -> 1 civ vs 1 undercover -> undercover wins)
    srv, players, sp_pub, sp_omni, frames, _, _, _, _ = await _setup_match(
        max_players=4, undercover_count=1, blank_count=0, roles=roles4
    )
    try:
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_2", "player_2": "player_1", "player_3": "player_2", "player_4": "player_2"},
        )
        assert frames[0]["state"]["round"] == 2 and frames[0]["state"]["stage"] == "speaking"
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_3", "player_3": "player_4", "player_4": "player_3"},
        )
        assert frames[0]["phase"] == "finished" and frames[0]["state"]["winner"] == "undercover"
    finally:
        for c in players + [sp_pub, sp_omni]:
            await c.close()
        await srv.stop()

    # 6. Tie-break PK -> elimination (2-2 tie between player_3 and player_4, then player_4 voted out)
    srv, players, sp_pub, sp_omni, frames, _, _, _, _ = await _setup_match(
        max_players=4, undercover_count=1, blank_count=0, roles=roles4
    )
    try:
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_4", "player_2": "player_3", "player_3": "player_4", "player_4": "player_3"},
        )
        assert frames[0]["state"]["stage"] == "pk_speaking"
        assert frames[0]["state"]["pk_candidates"] == ["player_3", "player_4"]
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        assert frames[0]["state"]["stage"] == "pk_voting"
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_4", "player_2": "player_4", "player_3": "player_4", "player_4": "player_3"},
        )
        assert frames[0]["phase"] == "finished" and frames[0]["state"]["winner"] == "civilian"
    finally:
        for c in players + [sp_pub, sp_omni]:
            await c.close()
        await srv.stop()

    # 7. Tie-break PK -> double tie -> no elimination, advances to round 2
    srv, players, sp_pub, sp_omni, frames, _, _, _, _ = await _setup_match(
        max_players=4, undercover_count=1, blank_count=0, roles=roles4
    )
    try:
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_4", "player_2": "player_3", "player_3": "player_4", "player_4": "player_3"},
        )
        assert frames[0]["state"]["stage"] == "pk_speaking"
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        assert frames[0]["state"]["stage"] == "pk_voting"
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_4", "player_2": "player_3", "player_3": "player_4", "player_4": "player_3"},
        )
        assert frames[0]["phase"] == "playing" and frames[0]["state"]["round"] == 2
        assert frames[0]["state"]["stage"] == "speaking"
        assert frames[0]["state"]["eliminated"] == []
        assert frames[0]["state"]["last_vote_summary"]["outcome"] == "tie_no_elimination"
    finally:
        for c in players + [sp_pub, sp_omni]:
            await c.close()
        await srv.stop()

    # 8. Blank scenarios (5p: p1=blank, p2=civ, p3=civ, p4=civ, p5=undercover)
    roles5 = {
        "player_1": "blank",
        "player_2": "civilian",
        "player_3": "civilian",
        "player_4": "civilian",
        "player_5": "undercover",
    }

    # 8a. Voted-out blank guesses civilian word correctly -> blank wins
    srv, players, sp_pub, sp_omni, frames, _, _, _, _ = await _setup_match(
        max_players=5, undercover_count=1, blank_count=1, roles=roles5
    )
    try:
        assert frames[0]["self"]["private"] == {"role": "blank", "word": None}
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_2", "player_2": "player_1", "player_3": "player_1", "player_4": "player_1", "player_5": "player_1"},
        )
        assert frames[0]["state"]["stage"] == "blank_guess"
        assert frames[0]["actions"] and any(a["name"] == "guess_word" for a in frames[0]["actions"])
        ack_g = await players[0].act("guess_word", {"word": "牛奶"})
        assert ack_g["ok"] is True
        frames = await _drain_all(players)
        await _drain_all([sp_pub, sp_omni])
        assert frames[0]["phase"] == "finished" and frames[0]["state"]["winner"] == "blank"
    finally:
        for c in players + [sp_pub, sp_omni]:
            await c.close()
        await srv.stop()

    # 8b. Voted-out blank skips guess -> eliminated, game continues to round 2
    srv, players, sp_pub, sp_omni, frames, _, _, _, _ = await _setup_match(
        max_players=5, undercover_count=1, blank_count=1, roles=roles5
    )
    try:
        frames, _ = await _speak_round(players, [sp_pub, sp_omni], frames)
        frames, _ = await _cast_votes(
            players, [sp_pub, sp_omni], frames,
            {"player_1": "player_2", "player_2": "player_1", "player_3": "player_1", "player_4": "player_1", "player_5": "player_1"},
        )
        assert frames[0]["state"]["stage"] == "blank_guess"
        ack_skip = await players[0].act("skip_guess", {})
        assert ack_skip["ok"] is True
        frames = await _drain_all(players)
        await _drain_all([sp_pub, sp_omni])
        assert frames[0]["phase"] == "playing" and frames[0]["state"]["round"] == 2
        assert frames[0]["state"]["roster"][0]["alive"] is False
    finally:
        for c in players + [sp_pub, sp_omni]:
            await c.close()
        await srv.stop()

    # 8c. Blank guesses wrong mid-speaking -> eliminated immediately, turn advances cleanly to player_2
    srv, players, sp_pub, sp_omni, frames, _, _, _, _ = await _setup_match(
        max_players=5, undercover_count=1, blank_count=1, roles=roles5
    )
    try:
        ack_bad = await players[0].act("guess_word", {"word": "咖啡"})
        assert ack_bad["ok"] is True
        frames = await _drain_all(players)
        await _drain_all([sp_pub, sp_omni])
        assert frames[0]["phase"] == "playing"
        assert frames[0]["state"]["stage"] == "speaking"
        assert frames[0]["state"]["active_speaker"] == "player_2"
        assert frames[0]["state"]["roster"][0]["alive"] is False
    finally:
        for c in players + [sp_pub, sp_omni]:
            await c.close()
        await srv.stop()

    # 9. Built-in multi-bot AI driver checks (no external HTTP calls)
    import urllib.request
    from ai_driver_undercover import (  # noqa: E402
        PERSONA_PRESETS,
        PROVIDER_PRESETS,
        BuiltinAIUndercoverDriver,
        _build_tools,
        _sanitize_decision,
    )
    from undercover import _start_ui_server  # noqa: E402

    assert {"deepseek", "openai", "gemini", "anthropic", "openrouter", "ollama", "custom"}.issubset(PROVIDER_PRESETS)
    assert {"default", "cautious", "aggressive", "commentator"}.issubset(PERSONA_PRESETS)

    drv = BuiltinAIUndercoverDriver("ws://127.0.0.1:8765")
    st_drv = drv.status()
    assert st_drv["running"] is False and "api_key" not in st_drv
    for bad_cfg in [
        {"preset": "deepseek", "api_key": ""},
        {"preset": "ollama", "model": "qwen2.5:7b", "bot_count": 0},
        {"preset": "ollama", "model": "qwen2.5:7b", "bot_count": 9},
        {"preset": "ollama", "base_url": "ftp://127.0.0.1", "model": "x"},
    ]:
        raised = False
        try:
            drv.start(bad_cfg)
        except ValueError:
            raised = True
        assert raised, f"Expected ValueError for bad AI config: {bad_cfg}"

    speak_frame = {
        "seq": 1,
        "self": {"private": {"role": "civilian", "word": "牛奶"}, "public": {"seat": "player_1"}},
        "state": {"round": 1, "stage": "speaking", "roster": [], "speeches": []},
        "actions": [{"name": "speak", "params": {"text": {"type": "string"}}}],
    }
    tools_speak = _build_tools(speak_frame["actions"], "required")
    assert tools_speak[0]["function"]["parameters"]["required"] == ["name", "thought"]
    n_s, p_s, _, th_s = _sanitize_decision(
        {"name": "speak", "text": "这是我每天喝的牛奶", "thought": "不能说词"},
        speak_frame,
        "required",
    )
    assert n_s == "speak" and "牛奶" not in p_s["text"] and th_s == "不能说词"

    vote_frame = {
        "seq": 5,
        "self": {"private": {"role": "civilian", "word": "牛奶"}, "public": {"seat": "player_1"}},
        "state": {"round": 1, "stage": "voting", "roster": [], "speeches": []},
        "actions": [{"name": "vote", "params": {"target": {"type": "enum", "values": ["player_2", "player_3"]}}}],
    }
    n_v, p_v, _, _ = _sanitize_decision({"name": "vote", "target": "player_99"}, vote_frame, "auto")
    assert n_v == "vote" and p_v["target"] == "player_2"

    # 10. UI HTTP server proxy & operator controls (health, ai/status, query/rules, debug/state, ai/quit, room/reset)
    dbg_tok_ui = "uc_ui_dbg_tok_42"
    cls_ui = make_undercover_game_cls(max_players=4, undercover_count=1, blank_count=0)
    srv_ui = create_server(cls_ui, port=0, allow_debug=True, debug_token=dbg_tok_ui, expose_thoughts="public")
    await srv_ui.start()
    stop_ev = asyncio.Event()
    httpd = _start_ui_server(
        "127.0.0.1",
        0,
        api_port=srv_ui.bound_port,
        srv=srv_ui,
        loop=asyncio.get_running_loop(),
        stop_event=stop_ev,
    )
    ui_port = httpd.server_address[1]
    ui_base = f"http://127.0.0.1:{ui_port}"
    p_ui = GameJackClient(f"ws://127.0.0.1:{srv_ui.bound_port}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _ui_req(method: str, path: str, body: dict[str, Any] | None = None, token: str | None = None) -> tuple[int, bytes]:
        hdrs: dict[str, str] = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"{ui_base}{path}", data=data, headers=hdrs, method=method)
        try:
            with opener.open(req, timeout=5.0) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        j_ui = await p_ui.connect(name="UIPlayer")
        p_tok = j_ui["token"]
        sp_ui = GameJackClient(f"ws://127.0.0.1:{srv_ui.bound_port}")
        await sp_ui.connect(role="spectator", view="public")

        st_h, _ = await asyncio.to_thread(_ui_req, "GET", "/api/health")
        assert st_h == 200
        st_ai, b_ai = await asyncio.to_thread(_ui_req, "GET", "/api/ai/status")
        assert st_ai == 200
        ai_obj = json.loads(b_ai.decode("utf-8"))
        assert "api_key" not in ai_obj and ai_obj["room"]["max_players"] == 4 and "presets" in ai_obj
        st_qr, b_qr = await asyncio.to_thread(_ui_req, "GET", "/api/query/rules", None, p_tok)
        assert st_qr == 200 and json.loads(b_qr.decode("utf-8"))["game"] == "undercover"
        st_dbg, b_dbg = await asyncio.to_thread(
            _ui_req, "POST", "/api/debug/state", {"civilian_word": "西瓜", "undercover_word": "冬瓜"}, dbg_tok_ui
        )
        assert st_dbg == 200 and json.loads(b_dbg.decode("utf-8"))["result"]["civilian_word"] == "西瓜"
        st_quit, b_quit = await asyncio.to_thread(_ui_req, "POST", "/api/ai/quit", {})
        assert st_quit == 200 and json.loads(b_quit.decode("utf-8"))["ok"] is True
        st_rst, b_rst = await asyncio.to_thread(_ui_req, "POST", "/api/room/reset", {})
        assert st_rst == 200 and json.loads(b_rst.decode("utf-8"))["ok"] is True
        sp_reset_f = await sp_ui.recv_frame(timeout=3.0)
        _assert_schema_valid(sp_reset_f, "uc_spectator_reset_waiting")
        assert sp_reset_f["phase"] == "waiting" and sp_reset_f["seq"] == 0
        await sp_ui.close()
    finally:
        await p_ui.close()
        httpd._ai_driver.stop()  # type: ignore[attr-defined]
        httpd.shutdown()
        httpd.server_close()
        await srv_ui.stop()

    print("[PASS] undercover.py example (isolation, thoughts, PK, blank, HTTP data plane, reset, AI driver, UI proxy)")


async def test_object_array_and_immediate_sync() -> None:
    # 1. Unit tests for flat object[] parameter validation
    points_schema = {
        "points": {
            "type": "object[]",
            "min_items": 1,
            "max_items": 3,
            "unique_items": True,
            "properties": {
                "x": {"type": "int", "min": 0},
                "y": {"type": "int", "min": 0},
                "tag": {"type": "string", "optional": True},
            },
        }
    }
    assert validate_params(points_schema, {"points": [{"x": 1, "y": 2}, {"x": 2, "y": 2, "tag": "corner"}]}) is None
    assert validate_params(points_schema, {"points": []}) is not None  # min_items
    assert validate_params(points_schema, {"points": [{"x": i, "y": 0} for i in range(4)]}) is not None  # max_items
    assert validate_params(points_schema, {"points": [{"x": 1, "y": 2}, {"x": 1, "y": 2}]}) is not None  # unique_items
    assert validate_params(points_schema, {"points": [{"x": -1, "y": 2}]}) is not None  # nested primitive min
    assert validate_params(points_schema, {"points": [{"x": 1}]}) is not None  # missing required sub-field
    assert validate_params(points_schema, {"points": [{"x": 1, "y": 2, "extra": 9}]}) is not None  # unexpected sub-field
    assert validate_params(points_schema, {"points": ["not_an_object"]}) is not None  # non-object item
    # Disallow nested object/object[] inside object[]
    nested_schema = {
        "items": {
            "type": "object[]",
            "properties": {"inner": {"type": "object", "properties": {"a": {"type": "int"}}}},
        }
    }
    assert validate_params(nested_schema, {"items": [{"inner": {"a": 1}}]}) is not None

    # 2. End-to-end WS test for object[] + sync="immediate" (optional seq)
    class ColonySyncGame(GameAdapter):
        game_name = "colony-sync-test"
        max_players = 1

        def __init__(self) -> None:
            super().__init__()
            self.paused = False
            self.wires: list[dict[str, Any]] = []

        def get_state(self, seat: str) -> dict[str, Any]:
            return {"paused": self.paused, "wire_count": len(self.wires)}

        def get_actions(self, seat: str) -> list[dict[str, Any]]:
            return [
                {
                    "name": "build_line",
                    "params": {
                        "points": {
                            "type": "object[]",
                            "min_items": 1,
                            "max_items": 16,
                            "properties": {
                                "x": {"type": "int"},
                                "y": {"type": "int"},
                            },
                        }
                    },
                },
                {
                    "name": "toggle_pause",
                    "sync": "immediate",
                },
            ]

        def on_action(self, seat: str, name: str, params: dict[str, Any]) -> str:
            if name == "toggle_pause":
                self.paused = not self.paused
                return f"paused={self.paused}"
            self.wires.extend(params["points"])
            return f"built {len(params['points'])}"

    srv = create_server(ColonySyncGame, port=0)
    await srv.start()
    uri = f"ws://127.0.0.1:{srv.bound_port}"
    client = GameJackClient(uri)
    try:
        joined = await client.connect(name="Commander")
        _assert_schema_valid(joined, "colony_joined")
        f1 = await client.recv_frame()
        _assert_schema_valid(f1, "colony_f1")

        # Strict action omitting seq MUST fail with invalid_params
        ack_no_seq_strict = await client.act("build_line", {"points": [{"x": 1, "y": 2}]}, omit_seq=True)
        _assert_schema_valid(ack_no_seq_strict, "colony_strict_omit_seq")
        assert ack_no_seq_strict["ok"] is False and ack_no_seq_strict["code"] == "invalid_params"

        # Strict action with valid object[] and matching seq succeeds
        ack_build = await client.act("build_line", {"points": [{"x": 1, "y": 2}, {"x": 2, "y": 2}]})
        _assert_schema_valid(ack_build, "colony_build_ack")
        assert ack_build["ok"] is True
        f2 = await client.recv_frame()
        assert f2["state"]["wire_count"] == 2

        # Immediate action omitting seq succeeds and returns settled seq
        ack_imm = await client.act("toggle_pause", action_id="imm_1", omit_seq=True)
        _assert_schema_valid(ack_imm, "colony_imm_ack")
        assert ack_imm["ok"] is True and ack_imm["seq"] == f2["seq"] + 1
        f3 = await client.recv_frame()
        assert f3["state"]["paused"] is True

        # Idempotent retry of immediate action omitting seq returns duplicate=True
        ack_imm_dup = await client.act("toggle_pause", action_id="imm_1", omit_seq=True)
        assert ack_imm_dup["ok"] is True and ack_imm_dup.get("duplicate") is True
        assert ack_imm_dup["seq"] == ack_imm["seq"]

        # Reusing immediate action id with different payload fails with invalid_params
        ack_imm_diff = await client.act("toggle_pause", action_id="imm_1", seq=f3["seq"])
        assert ack_imm_diff["ok"] is False and ack_imm_diff["code"] == "invalid_params"

        # Explicit stale seq on immediate action still returns stale_frame
        ack_imm_stale = await client.act("toggle_pause", seq=1)
        assert ack_imm_stale["ok"] is False and ack_imm_stale["code"] == "stale_frame"

        # Explicit seq=null on wire MUST be rejected as invalid_params
        await client._ws.send(json.dumps({"type": "action", "id": "imm_null", "seq": None, "name": "toggle_pause"}))
        ack_null = await client.recv()
        assert ack_null["type"] == "ack" and ack_null["ok"] is False and ack_null["code"] == "invalid_params"
    finally:
        await client.close()
        await srv.stop()

    print("[PASS] object[] params & immediate sync (optional seq, idempotency, stale guard)")


async def main() -> int:
    test_validate_params_v10()
    await test_single_player_and_client()
    await test_multiplayer_spectators_and_http_data()
    await test_multiplayer_conformance()
    await test_debug_state_endpoint()
    await test_context_manager_mcp_and_cli()
    await test_adversarial_regressions()
    await test_game_2048_example()
    await test_undercover_example()
    await test_mcp_reconnect_and_finished_room_recycle()
    await test_thought_controls()
    await test_crash_recovery_intent_and_spectator_sync()
    await test_object_array_and_immediate_sync()
    print("ALL v1.0 CORE TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
