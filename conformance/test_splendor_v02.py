"""GameJack v0.2 Conformance & Stress Test for Unmodified Open-Source `Srivar-Burla/splendor`.

Verifies:
1. Compound `string[]` actions (`take3` with `unique_items`), idempotency (`duplicate: true`),
   and all 5 minimal v0.2 error codes (`seat_invalid`, `not_your_turn`, `stale_frame`,
   `illegal_action`, `invalid_params`).
2. Strict multiplayer blind-reserve privacy isolation (`self.private.reserved_cards`),
   `public` vs `omniscient` spectator separation, `seed` exclusion from all live frames,
   and `export_replay()` forbidden during active play.
3. Full 2-player end-to-end Splendor match driven by two zero-`if` `ai_driver` instances.
4. Zero Splendor-specific identifiers anywhere in the 4 universal clients.

Run directly:
    .venv/bin/python conformance/test_splendor_v02.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import websockets

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ai_driver import run_ai_driver
from server import GameJackServer
from splendor_adapter import SplendorGameAdapter

SPLENDOR_CLIENT_FORBIDDEN_TOKENS = ("splendor", "emerald", "sapphire", "onyx", "noble")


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


@asynccontextmanager
async def running_splendor_server(
    seed: int = 777,
    max_turns: int = 200,
    spectator_tokens: dict[str, str] | None = None,
) -> AsyncIterator[tuple[GameJackServer, SplendorGameAdapter, str]]:
    game = SplendorGameAdapter(num_players=2, seed=seed, max_turns=max_turns)
    server = GameJackServer(
        host="127.0.0.1",
        port=0,
        game=game,
        protocol_version="0.2",
        spectator_tokens=spectator_tokens,
    )
    await server.start()
    uri = f"ws://127.0.0.1:{server.bound_port}"
    try:
        yield server, game, uri
    finally:
        await server.stop()


async def test_1_compound_actions_errors_and_idempotency() -> None:
    async with running_splendor_server(seed=701) as (_srv, game, uri):
        async with (
            websockets.connect(uri, proxy=None) as ws1,
            websockets.connect(uri, proxy=None) as ws2,
        ):
            await ws1.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Alice"}))
            j1 = json.loads(await ws1.recv())
            _w1 = json.loads(await ws1.recv())

            await ws2.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Bob"}))
            j2 = json.loads(await ws2.recv())
            f1 = json.loads(await ws1.recv())
            f2 = json.loads(await ws2.recv())

            # Identify active & inactive player
            active_sid = f1["world"]["active_seat"]
            if active_sid == j1["seat_id"]:
                act_ws, act_j, act_f = ws1, j1, f1
                idle_ws, idle_j, idle_f = ws2, j2, f2
            else:
                act_ws, act_j, act_f = ws2, j2, f2
                idle_ws, idle_j, idle_f = ws1, j1, f1

            assert idle_f["available_actions"] == []
            act_map = {a["action"]: a for a in act_f["available_actions"]}
            assert "take3" in act_map
            colors_spec = act_map["take3"]["params"]["colors"]
            assert colors_spec["type"] == "string[]" and colors_spec.get("unique_items") is True

            # 1. seat_invalid
            await act_ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": "tok_forged",
                        "action_id": "sp_bad_seat",
                        "frame_id": act_f["frame_id"],
                        "action": "take3",
                        "params": {"colors": colors_spec["values"][:3]},
                    }
                )
            )
            assert json.loads(await act_ws.recv())["error"] == "seat_invalid"

            # 2. not_your_turn
            await idle_ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": idle_j["seat_token"],
                        "action_id": "sp_wrong_turn",
                        "frame_id": idle_f["frame_id"],
                        "action": "take3",
                        "params": {"colors": colors_spec["values"][:3]},
                    }
                )
            )
            assert json.loads(await idle_ws.recv())["error"] == "not_your_turn"

            # 3. stale_frame
            await act_ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": act_j["seat_token"],
                        "action_id": "sp_stale",
                        "frame_id": act_f["frame_id"] + 50,
                        "action": "take3",
                        "params": {"colors": colors_spec["values"][:3]},
                    }
                )
            )
            assert json.loads(await act_ws.recv())["error"] == "stale_frame"

            # 4. illegal_action (buy is not yet affordable on turn 0)
            await act_ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": act_j["seat_token"],
                        "action_id": "sp_illegal",
                        "frame_id": act_f["frame_id"],
                        "action": "totally_fake_action",
                        "params": {},
                    }
                )
            )
            assert json.loads(await act_ws.recv())["error"] == "illegal_action"

            # 5. invalid_params (duplicate colors in string[])
            c0 = colors_spec["values"][0]
            await act_ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": act_j["seat_token"],
                        "action_id": "sp_dup_color",
                        "frame_id": act_f["frame_id"],
                        "action": "take3",
                        "params": {"colors": [c0, c0]},
                    }
                )
            )
            assert json.loads(await act_ws.recv())["error"] == "invalid_params"

            # 6. Valid compound string[] take3 + idempotency replay
            valid_take = {
                "type": "semantic_action",
                "seat_token": act_j["seat_token"],
                "action_id": "sp_take3_ok",
                "frame_id": act_f["frame_id"],
                "action": "take3",
                "params": {"colors": colors_spec["values"][:3]},
            }
            await act_ws.send(json.dumps(valid_take))
            ack1 = json.loads(await act_ws.recv())
            assert ack1 == {"type": "action_ack", "action_id": "sp_take3_ok", "ok": True}
            _act_next = json.loads(await act_ws.recv())
            _idle_next = json.loads(await idle_ws.recv())
            assert game.turn_num == 1

            # Resend same action_id -> duplicate: true, turn_num unchanged
            await act_ws.send(json.dumps(valid_take))
            ack_dup = json.loads(await act_ws.recv())
            assert ack_dup == {
                "type": "action_ack",
                "action_id": "sp_take3_ok",
                "ok": True,
                "duplicate": True,
            }
            assert game.turn_num == 1

    print("PASS [1/4] Splendor 复合 string[] 动作、幂等重发与全部 5 个 v0.2 错误码")


async def test_2_blind_reserve_privacy_and_replay_guard() -> None:
    async with running_splendor_server(
        seed=702,
        spectator_tokens={"pub_tok": "public", "god_tok": "omniscient"},
    ) as (_srv, game, uri):
        async with (
            websockets.connect(uri, proxy=None) as ws_pub,
            websockets.connect(uri, proxy=None) as ws_god,
            websockets.connect(uri, proxy=None) as ws1,
            websockets.connect(uri, proxy=None) as ws2,
        ):
            await ws_pub.send(json.dumps({"type": "spectate", "protocol": "0.2", "spectator_view": "public", "spectator_token": "pub_tok"}))
            assert json.loads(await ws_pub.recv())["spectator_view"] == "public"

            await ws_god.send(json.dumps({"type": "spectate", "protocol": "0.2", "spectator_view": "omniscient", "spectator_token": "god_tok"}))
            assert json.loads(await ws_god.recv())["spectator_view"] == "omniscient"

            await ws1.send(json.dumps({"type": "join", "protocol": "0.2", "name": "P1"}))
            j1 = json.loads(await ws1.recv())
            _w1 = json.loads(await ws1.recv())
            _ = json.loads(await ws_pub.recv())
            _ = json.loads(await ws_god.recv())

            await ws2.send(json.dumps({"type": "join", "protocol": "0.2", "name": "P2"}))
            j2 = json.loads(await ws2.recv())
            f1 = json.loads(await ws1.recv())
            f2 = json.loads(await ws2.recv())
            _ = json.loads(await ws_pub.recv())
            _ = json.loads(await ws_god.recv())

            if f1["world"]["active_seat"] == j1["seat_id"]:
                act_ws, act_j, act_f = ws1, j1, f1
                opp_ws = ws2
            else:
                act_ws, act_j, act_f = ws2, j2, f2
                opp_ws = ws1

            # Blind-reserve top card of tier 2 deck
            await act_ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": act_j["seat_token"],
                        "action_id": "sp_blind_res",
                        "frame_id": act_f["frame_id"],
                        "action": "reserve_deck",
                        "params": {"tier": "2"},
                    }
                )
            )
            assert json.loads(await act_ws.recv())["ok"] is True
            act_after_raw = await act_ws.recv()
            opp_after_raw = await opp_ws.recv()
            pub_raw = await ws_pub.recv()
            god_raw = await ws_god.recv()

            act_after = json.loads(act_after_raw)
            opp_after = json.loads(opp_after_raw)
            pub_frame = json.loads(pub_raw)
            god_frame = json.loads(god_raw)

            reserved_cards = act_after["self"]["private"]["reserved_cards"]
            assert len(reserved_cards) == 1
            secret_card_id = reserved_cards[0]["id"]
            secret_card_json = json.dumps(reserved_cards[0], ensure_ascii=False)

            # Opponent MUST NOT see reserved_cards or the secret card object/id
            assert opp_after["self"]["private"]["reserved_cards"] == []
            opp_world_no_labels = {k: v for k, v in opp_after["world"].items() if k != "labels"}
            assert "reserved_cards" not in json.dumps(opp_world_no_labels)
            assert secret_card_json not in opp_after_raw
            assert f'"id": {secret_card_id}' not in opp_after_raw
            assert "seed" not in _walk_keys(opp_after)

            # Public spectator MUST NOT see god_view, seed, or the secret card
            assert "god_view" not in pub_frame
            assert secret_card_json not in pub_raw
            assert "seed" not in _walk_keys(pub_frame)
            assert pub_frame["available_actions"] == []

            # Omniscient spectator sees god_view with the blind-reserved card, STILL NO seed
            assert "god_view" in god_frame
            god_reserved = [
                c
                for p in god_frame["god_view"]["players"]
                for c in p.get("reserved_cards", [])
            ]
            assert any(c["id"] == secret_card_id for c in god_reserved)
            assert "seed" not in _walk_keys(god_frame)
            assert god_frame["available_actions"] == []

            # Replay export forbidden during active game
            try:
                game.export_replay()
                raise AssertionError("export_replay() must raise PermissionError while active!")
            except PermissionError:
                pass

    print("PASS [2/4] Splendor 暗牌预留硬隔离、public/omniscient 观战分级与局中禁导回放")


async def test_3_two_zero_if_ai_drivers_full_match() -> None:
    async with running_splendor_server(seed=703, max_turns=160) as (_srv, game, uri):
        t1 = asyncio.create_task(
            run_ai_driver(uri=uri, name="Bot-A", force_mock=True, delay=0.0, seed=11, quiet=True)
        )
        t2 = asyncio.create_task(
            run_ai_driver(uri=uri, name="Bot-B", force_mock=True, delay=0.0, seed=22, quiet=True)
        )
        f1, f2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=30.0)
        assert f1 is not None and f2 is not None
        assert f1["world"]["status"] == "finished"
        assert f2["world"]["status"] == "finished"
        assert f1["available_actions"] == [] and f2["available_actions"] == []

        replay = game.export_replay()
        assert replay["protocol"] == "0.2"
        assert replay["game"] == "splendor"
        assert replay["seed"] == 703
        assert len(replay["history"]) == replay["turns"]
        assert replay["scores"]

    print(
        f"PASS [3/4] 双端零特判 AI 完整跑完开源《璀璨宝石》 "
        f"(turns={game.turn_num}, winner={game.winner})"
    )


def test_4_zero_if_client_source_scan() -> None:
    for filename in ("ai_driver.py", "a11y_shell.py", "mcp_bridge.py", "mcp_http_gateway.py", "web_console.html"):
        text = (ROOT / filename).read_text(encoding="utf-8").lower()
        for token in SPLENDOR_CLIENT_FORBIDDEN_TOKENS:
            assert token not in text, f"Client '{filename}' referenced game-specific term '{token}'!"
    print("PASS [4/4] 四个通用客户端源码零《璀璨宝石》特判词扫描")


async def run_all() -> None:
    await test_1_compound_actions_errors_and_idempotency()
    await test_2_blind_reserve_privacy_and_replay_guard()
    await test_3_two_zero_if_ai_drivers_full_match()
    test_4_zero_if_client_source_scan()
    print("\nALL CHECKS PASSED (4/4) — 开源《璀璨宝石》GJ v0.2 复合动作压测通过！")


if __name__ == "__main__":
    asyncio.run(run_all())
