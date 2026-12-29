"""GameJack (GJ) v0.2 Conformance & 5x5 Blind Dungeon Stress-Test Suite.

Run directly:
    .venv/bin/python conformance/test_v02_conformance.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import websockets

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from a11y_shell import parse_param_input
from ai_driver import (
    build_action_json_schema,
    build_llm_prompt,
    format_actions_for_llm,
    normalize_and_validate_decision,
    run_ai_driver,
)
from game_wumpus import DIRECTIONS, WumpusDungeonGame
from server import GameJackServer

ALLOWED_URGENCIES = {"interrupt", "normal", "background"}
FORBIDDEN_KEYS_IN_PLAYER_FRAME = {
    "seed",
    "pits",
    "wumpus_pos",
    "gold_pos",
    "grid",
    "row",
    "col",
    "god_view",
    "player_pos",
    "entrance",
}
GAME_SPECIFIC_CLIENT_TOKENS = (
    "wumpus",
    "breeze",
    "stench",
    "glitter",
    "entry_draft",
    "fell_into_pit",
    "推字",
    "删字",
    "拉字",
    "word_pushed",
    "backspace_empty",
    "pull_failed",
)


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


def _solve_path(
    size: int,
    start: tuple[int, int],
    target: tuple[int, int],
    blocked: set[tuple[int, int]],
) -> list[str]:
    queue: deque[tuple[tuple[int, int], list[str]]] = deque([(start, [])])
    seen: set[tuple[int, int]] = {start}
    while queue:
        (r, c), path = queue.popleft()
        if (r, c) == target:
            return path
        for d, (dr, dc) in DIRECTIONS.items():
            nr, nc = r + dr, c + dc
            if 0 <= nr < size and 0 <= nc < size and (nr, nc) not in blocked and (nr, nc) not in seen:
                seen.add((nr, nc))
                queue.append(((nr, nc), path + [d]))
    raise RuntimeError(f"No safe path from {start} to {target}")


@asynccontextmanager
async def running_wumpus_server(
    seed: int = 101,
    allowed_spectator_views: set[str] | None = None,
    spectator_tokens: dict[str, str] | None = None,
) -> AsyncIterator[tuple[GameJackServer, WumpusDungeonGame, str]]:
    game = WumpusDungeonGame(seed=seed)
    server = GameJackServer(
        host="127.0.0.1",
        port=0,
        game=game,
        protocol_version="0.2",
        allowed_spectator_views=allowed_spectator_views,
        spectator_tokens=spectator_tokens,
    )
    await server.start()
    uri = f"ws://127.0.0.1:{server.bound_port}"
    try:
        yield server, game, uri
    finally:
        await server.stop()


async def test_1_coordinate_free_and_anti_leak() -> None:
    """Verify 20 random seeds leak ZERO coordinates, hazard maps, or RNG seeds."""
    for seed in range(100, 120):
        async with running_wumpus_server(seed=seed) as (_srv, game, uri):
            async with (
                websockets.connect(uri, proxy=None) as ws_spec_pub,
                websockets.connect(uri, proxy=None) as ws_player,
            ):
                await ws_spec_pub.send(
                    json.dumps({"type": "spectate", "protocol": "0.2", "spectator_view": "public"})
                )
                spec_ack = json.loads(await ws_spec_pub.recv())
                assert spec_ack["type"] == "spectating" and spec_ack["spectator_view"] == "public"

                await ws_player.send(
                    json.dumps({"type": "join", "protocol": "0.2", "name": "Explorer"})
                )
                joined = json.loads(await ws_player.recv())
                assert joined["type"] == "joined" and joined["protocol"] == "0.2"

                player_raw = await ws_player.recv()
                player_frame = json.loads(player_raw)
                pub_raw = await ws_spec_pub.recv()
                pub_frame = json.loads(pub_raw)

                for label, frame, raw in (
                    ("player", player_frame, player_raw),
                    ("public_spectator", pub_frame, pub_raw),
                ):
                    keys = _walk_keys(frame)
                    bad = keys & FORBIDDEN_KEYS_IN_PLAYER_FRAME
                    assert not bad, f"seed={seed} {label} leaked forbidden keys: {bad}"
                    assert '"thought"' not in raw, f"seed={seed} {label} leaked thought key!"
                    assert "rules_summary" not in frame, f"seed={seed} {label} repeated rules_summary!"
                    for ev in frame.get("events", []):
                        assert ev["urgency"] in ALLOWED_URGENCIES
                        assert ev["trust"] in {"system", "player_speech"}

                # Check literal coordinate pair strings for hazards don't appear
                for hazard in (*game._pits, game._wumpus, game._gold):
                    coord_str = json.dumps([hazard[0], hazard[1]])
                    assert coord_str not in player_raw, f"seed={seed}: coordinate {coord_str} leaked to player!"
                    assert coord_str not in pub_raw, f"seed={seed}: coordinate {coord_str} leaked to public spectator!"

    print("PASS [1/7] 无坐标与防泄密扫描 (20 组随机种子，玩家与公开观战零坐标/零种子泄漏)")


async def test_2_handshake_version_mismatch_and_rules_summary() -> None:
    async with running_wumpus_server(seed=202) as (_srv, _game, uri):
        # Major version mismatch rejected at handshake
        async with websockets.connect(uri, proxy=None) as ws_bad:
            await ws_bad.send(json.dumps({"type": "join", "protocol": "1.0", "name": "FutureClient"}))
            err = json.loads(await ws_bad.recv())
            assert err["type"] == "error", f"Expected error, got {err}"
            assert err["error"] == "version_mismatch", f"Unexpected error code: {err}"

        # Compatible 0.2 gets rules_summary once in joined, not in semantic_frame
        async with websockets.connect(uri, proxy=None) as ws_ok:
            await ws_ok.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Explorer"}))
            joined = json.loads(await ws_ok.recv())
            assert joined["type"] == "joined"
            assert joined["protocol"] == "0.2"
            assert isinstance(joined.get("rules_summary"), str) and len(joined["rules_summary"]) > 10
            frame = json.loads(await ws_ok.recv())
            assert frame["type"] == "semantic_frame"
            assert frame["protocol"] == "0.2"
            assert "rules_summary" not in frame

    print("PASS [2/7] 握手协议版本协商、拒绝不兼容主版本、rules_summary 单次下发")


async def test_3_action_ack_error_codes_and_idempotency() -> None:
    async with running_wumpus_server(seed=303) as (_srv, game, uri):
        async with websockets.connect(uri, proxy=None) as ws:
            await ws.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Tester"}))
            joined = json.loads(await ws.recv())
            tok = joined["seat_token"]
            f0 = json.loads(await ws.recv())
            fid0 = f0["frame_id"]

            # 1. seat_invalid
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": "tok_wrong",
                        "action_id": "act_bad_seat",
                        "frame_id": fid0,
                        "action": "move",
                        "params": {"direction": "north"},
                    }
                )
            )
            ack = json.loads(await ws.recv())
            assert ack == {
                "type": "action_ack",
                "action_id": "act_bad_seat",
                "ok": False,
                "error": "seat_invalid",
                "detail": ack["detail"],
            }

            # 2. stale_frame
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "act_stale",
                        "frame_id": fid0 + 99,
                        "action": "move",
                        "params": {"direction": "north"},
                    }
                )
            )
            ack = json.loads(await ws.recv())
            assert ack["type"] == "action_ack" and ack["ok"] is False and ack["error"] == "stale_frame"

            # 3. illegal_action (grab not on gold / unknown action)
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "act_illegal",
                        "frame_id": fid0,
                        "action": "grab",
                        "params": {},
                    }
                )
            )
            ack = json.loads(await ws.recv())
            assert ack["type"] == "action_ack" and ack["ok"] is False and ack["error"] == "illegal_action"

            # 4. invalid_params (west wall at bottom-left corner)
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "act_bad_param",
                        "frame_id": fid0,
                        "action": "move",
                        "params": {"direction": "west"},
                    }
                )
            )
            ack = json.loads(await ws.recv())
            assert ack["type"] == "action_ack" and ack["ok"] is False and ack["error"] == "invalid_params"

            # 5. Valid move + duplicate action_id idempotency
            valid_msg = {
                "type": "semantic_action",
                "seat_token": tok,
                "action_id": "act_move_1",
                "frame_id": fid0,
                "action": "move",
                "params": {"direction": "north"},
            }
            await ws.send(json.dumps(valid_msg))
            ack1 = json.loads(await ws.recv())
            f1 = json.loads(await ws.recv())
            assert ack1 == {"type": "action_ack", "action_id": "act_move_1", "ok": True}
            assert game.steps == 1

            # Resend EXACT same action_id (even with old frame_id!) -> duplicate: true, steps still 1
            await ws.send(json.dumps(valid_msg))
            ack_dup = json.loads(await ws.recv())
            assert ack_dup == {
                "type": "action_ack",
                "action_id": "act_move_1",
                "ok": True,
                "duplicate": True,
            }
            assert game.steps == 1

            # Shoot arrow -> shoot action must disappear on next frame
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "act_shoot_1",
                        "frame_id": f1["frame_id"],
                        "action": "shoot",
                        "params": {"direction": "east"},
                    }
                )
            )
            ack_shoot = json.loads(await ws.recv())
            f2 = json.loads(await ws.recv())
            assert ack_shoot["ok"] is True
            assert "shoot" not in {a["action"] for a in f2["available_actions"]}

            # 6. Finish game deterministically using god view solver -> then verify not_your_turn
            god = game.build_god_view()
            blocked = {tuple(p) for p in god["pits"]}
            if god["wumpus_alive"]:
                blocked.add(tuple(god["wumpus"]))
            cur_frame = f2
            path_to_gold = _solve_path(
                god["size"], tuple(god["player_pos"]), tuple(god["gold"]), blocked
            )
            step_idx = 0
            for d in path_to_gold:
                step_idx += 1
                await ws.send(
                    json.dumps(
                        {
                            "type": "semantic_action",
                            "seat_token": tok,
                            "action_id": f"act_g_{step_idx}",
                            "frame_id": cur_frame["frame_id"],
                            "action": "move",
                            "params": {"direction": d},
                        }
                    )
                )
                assert json.loads(await ws.recv())["ok"] is True
                cur_frame = json.loads(await ws.recv())

            assert "grab" in {a["action"] for a in cur_frame["available_actions"]}
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "act_grab",
                        "frame_id": cur_frame["frame_id"],
                        "action": "grab",
                        "params": {},
                    }
                )
            )
            assert json.loads(await ws.recv())["ok"] is True
            cur_frame = json.loads(await ws.recv())

            path_home = _solve_path(
                god["size"], tuple(game._pos), tuple(god["entrance"]), blocked
            )
            for d in path_home:
                step_idx += 1
                await ws.send(
                    json.dumps(
                        {
                            "type": "semantic_action",
                            "seat_token": tok,
                            "action_id": f"act_h_{step_idx}",
                            "frame_id": cur_frame["frame_id"],
                            "action": "move",
                            "params": {"direction": d},
                        }
                    )
                )
                assert json.loads(await ws.recv())["ok"] is True
                cur_frame = json.loads(await ws.recv())

            assert "climb" in {a["action"] for a in cur_frame["available_actions"]}
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "act_climb",
                        "frame_id": cur_frame["frame_id"],
                        "action": "climb",
                        "params": {},
                    }
                )
            )
            assert json.loads(await ws.recv())["ok"] is True
            f_end = json.loads(await ws.recv())
            assert f_end["world"]["status"] == "finished"
            assert f_end["world"]["outcome"] == "escaped_with_gold"
            assert f_end["available_actions"] == []

            # Action after game finished -> not_your_turn
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "act_after_end",
                        "frame_id": f_end["frame_id"],
                        "action": "climb",
                        "params": {},
                    }
                )
            )
            ack_end = json.loads(await ws.recv())
            assert ack_end["type"] == "action_ack" and ack_end["ok"] is False and ack_end["error"] == "not_your_turn"

    print("PASS [3/7] action_ack 幂等重发 (duplicate: true)、全部 5 个错误码与动态动作收缩")


async def test_4_reconnect_takeover() -> None:
    async with running_wumpus_server(seed=404) as (_srv, game, uri):
        ws1 = await websockets.connect(uri, proxy=None)
        await ws1.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Reconnector"}))
        j1 = json.loads(await ws1.recv())
        tok = j1["seat_token"]
        f0 = json.loads(await ws1.recv())

        # Move 1 step on ws1
        await ws1.send(
            json.dumps(
                {
                    "type": "semantic_action",
                    "seat_token": tok,
                    "action_id": "act_before_drop",
                    "frame_id": f0["frame_id"],
                    "action": "move",
                    "params": {"direction": "north"},
                }
            )
        )
        assert json.loads(await ws1.recv())["ok"] is True
        f1 = json.loads(await ws1.recv())
        assert game.steps == 1

        # Reconnect with ws2 while ws1 is still open -> ws1 must be force-closed!
        ws2 = await websockets.connect(uri, proxy=None)
        await ws2.send(
            json.dumps(
                {
                    "type": "join",
                    "protocol": "0.2",
                    "name": "Reconnector",
                    "seat_token": tok,
                }
            )
        )
        j2 = json.loads(await ws2.recv())
        assert j2["type"] == "joined" and j2["seat_token"] == tok and j2["seat_id"] == j1["seat_id"]
        snap = json.loads(await ws2.recv())
        assert snap["type"] == "semantic_frame"
        assert snap["frame_id"] == f1["frame_id"], "Reconnect snapshot must not bump frame_id!"
        assert snap["self"]["public"]["steps"] == 1

        # Confirm ws1 was closed by server
        try:
            await asyncio.wait_for(ws1.recv(), timeout=2.0)
            raise AssertionError("Expected old ws1 to be closed upon reconnect takeover!")
        except websockets.ConnectionClosed:
            pass

        # Continue playing smoothly on ws2
        await ws2.send(
            json.dumps(
                {
                    "type": "semantic_action",
                    "seat_token": tok,
                    "action_id": "act_after_reconnect",
                    "frame_id": snap["frame_id"],
                    "action": "move",
                    "params": {"direction": "south"},
                }
            )
        )
        ack2 = json.loads(await ws2.recv())
        f2 = json.loads(await ws2.recv())
        assert ack2["ok"] is True and f2["self"]["public"]["steps"] == 2
        await ws2.close()

    print("PASS [4/7] seat_token 断线重连顶号接管、强制踢旧连接与快照恢复")


async def test_5_spectator_views_seed_and_replay_anti_leak() -> None:
    # 0. Secure-by-default check: unconfigured server MUST reject omniscient spectating.
    async with running_wumpus_server(seed=504) as (_default_srv, _default_game, default_uri):
        async with websockets.connect(default_uri, proxy=None) as ws_unauth:
            await ws_unauth.send(
                json.dumps({"type": "spectate", "protocol": "0.2", "spectator_view": "omniscient"})
            )
            err_default = json.loads(await ws_unauth.recv())
            assert err_default["type"] == "error" and err_default["error"] == "spectator_view_denied", err_default

    async with running_wumpus_server(
        seed=505,
        allowed_spectator_views={"public", "omniscient"},
        spectator_tokens={"spec_pub": "public", "spec_god": "omniscient"},
    ) as (_srv, game, uri):
        # Disallowed view rejected
        async with websockets.connect(uri, proxy=None) as ws_bad:
            await ws_bad.send(
                json.dumps(
                    {
                        "type": "spectate",
                        "protocol": "0.2",
                        "spectator_view": "omniscient",
                        "spectator_token": "spec_pub",
                    }
                )
            )
            err = json.loads(await ws_bad.recv())
            assert err["type"] == "error" and err["error"] == "spectator_view_denied"

        async with (
            websockets.connect(uri, proxy=None) as ws_pub,
            websockets.connect(uri, proxy=None) as ws_god,
            websockets.connect(uri, proxy=None) as ws_p,
        ):
            await ws_pub.send(
                json.dumps(
                    {
                        "type": "spectate",
                        "protocol": "0.2",
                        "spectator_view": "public",
                        "spectator_token": "spec_pub",
                    }
                )
            )
            assert json.loads(await ws_pub.recv())["spectator_view"] == "public"

            await ws_god.send(
                json.dumps(
                    {
                        "type": "spectate",
                        "protocol": "0.2",
                        "spectator_view": "omniscient",
                        "spectator_token": "spec_god",
                    }
                )
            )
            assert json.loads(await ws_god.recv())["spectator_view"] == "omniscient"

            await ws_p.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Hero"}))
            joined = json.loads(await ws_p.recv())
            f0 = json.loads(await ws_p.recv())
            pub_frame = json.loads(await ws_pub.recv())
            god_frame_raw = await ws_god.recv()
            god_frame = json.loads(god_frame_raw)

            # public: no god_view, no seed, empty available_actions
            assert "god_view" not in pub_frame
            assert "seed" not in _walk_keys(pub_frame)
            assert pub_frame["available_actions"] == []

            # omniscient: has god_view, empty available_actions, STILL NO seed!
            assert "god_view" in god_frame and len(god_frame["god_view"]["pits"]) == 3
            assert "seed" not in _walk_keys(god_frame)
            assert god_frame["available_actions"] == []

            # Replay forbidden during active game
            try:
                game.export_replay()
                raise AssertionError("export_replay() MUST raise PermissionError while game is active!")
            except PermissionError:
                pass

            # Win game using god view path -> replay export succeeds with seed & history
            god = god_frame["god_view"]
            blocked = {tuple(p) for p in god["pits"]} | {tuple(god["wumpus"])}
            cur = f0
            idx = 0
            for d in _solve_path(god["size"], tuple(god["player_pos"]), tuple(god["gold"]), blocked):
                idx += 1
                await ws_p.send(
                    json.dumps(
                        {
                            "type": "semantic_action",
                            "seat_token": joined["seat_token"],
                            "action_id": f"r_{idx}",
                            "frame_id": cur["frame_id"],
                            "action": "move",
                            "params": {"direction": d},
                        }
                    )
                )
                assert json.loads(await ws_p.recv())["ok"] is True
                cur = json.loads(await ws_p.recv())
            await ws_p.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": joined["seat_token"],
                        "action_id": "r_grab",
                        "frame_id": cur["frame_id"],
                        "action": "grab",
                        "params": {},
                    }
                )
            )
            assert json.loads(await ws_p.recv())["ok"] is True
            cur = json.loads(await ws_p.recv())
            for d in _solve_path(god["size"], tuple(game._pos), tuple(god["entrance"]), blocked):
                idx += 1
                await ws_p.send(
                    json.dumps(
                        {
                            "type": "semantic_action",
                            "seat_token": joined["seat_token"],
                            "action_id": f"rh_{idx}",
                            "frame_id": cur["frame_id"],
                            "action": "move",
                            "params": {"direction": d},
                        }
                    )
                )
                assert json.loads(await ws_p.recv())["ok"] is True
                cur = json.loads(await ws_p.recv())
            await ws_p.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": joined["seat_token"],
                        "action_id": "r_climb",
                        "frame_id": cur["frame_id"],
                        "action": "climb",
                        "params": {},
                    }
                )
            )
            assert json.loads(await ws_p.recv())["ok"] is True
            _end = json.loads(await ws_p.recv())

            replay = game.export_replay()
            assert replay["protocol"] == "0.2"
            assert replay["seed"] == 505
            assert replay["outcome"] == "escaped_with_gold"
            assert len(replay["history"]) == replay["steps"]

    print("PASS [5/7] 观战分级 (public/omniscient)、局中禁导回放与 seed 严禁入帧")


async def test_6_zero_if_ai_driver_end_to_end() -> None:
    async with running_wumpus_server(seed=101) as (_srv, game, uri):
        final_frame = await asyncio.wait_for(
            run_ai_driver(uri=uri, name="ZeroIf-AI", force_mock=True, delay=0.0, seed=42, quiet=True),
            timeout=15.0,
        )
        assert final_frame is not None
        assert final_frame["world"]["status"] == "finished"
        assert final_frame["available_actions"] == []
        assert game.status == "finished"
        assert game.steps >= 1

    print(
        f"PASS [6/7] 通用 ai_driver 零特判通关/完赛 5×5 盲玩地牢 "
        f"(outcome={final_frame['world']['outcome']}, steps={game.steps})"
    )


def test_7_a11y_parser_and_zero_if_source_scan() -> None:
    # Generic v0.2 parameter parser checks
    enum_spec = {"type": "enum", "values": ["north", "east"]}
    assert parse_param_input("1", enum_spec) == (True, "north", "")
    assert parse_param_input("east", enum_spec) == (True, "east", "")
    assert parse_param_input("west", enum_spec)[0] is False

    bool_spec = {"type": "bool"}
    assert parse_param_input("1", bool_spec) == (True, True, "")
    assert parse_param_input("false", bool_spec) == (True, False, "")
    assert parse_param_input("maybe", bool_spec)[0] is False

    int_arr_spec = {"type": "int[]", "min_items": 1, "max_items": 2, "item_min": 0, "item_max": 5}
    assert parse_param_input("0, 2", int_arr_spec) == (True, [0, 2], "")
    assert parse_param_input("0, 9", int_arr_spec)[0] is False
    assert parse_param_input("0, 1, 2", int_arr_spec)[0] is False

    str_arr_spec = {"type": "string[]", "min_items": 1, "max_items": 2, "values": ["a", "b", "c"]}
    assert parse_param_input("a,c", str_arr_spec) == (True, ["a", "c"], "")
    assert parse_param_input("z", str_arr_spec)[0] is False

    # Zero game-specific identifiers in universal clients & HTTP gateway
    for filename in ("ai_driver.py", "a11y_shell.py", "web_console.html", "mcp_bridge.py", "mcp_http_gateway.py"):
        text = (ROOT / filename).read_text(encoding="utf-8").lower()
        for token in GAME_SPECIFIC_CLIENT_TOKENS:
            assert token not in text, f"Client '{filename}' violated zero-if rule by referencing '{token}'!"

    print("PASS [7/7] 通用客户端 v0.2 参数解析与零游戏特判源码扫描")


def test_8_llm_schema_compiler_and_sanitizer() -> None:
    sample_actions = [
        {
            "action": "act_combo",
            "label": "组合动作",
            "desc": "多类型测试",
            "params": {
                "dir": {"type": "enum", "values": ["north", "east"]},
                "power": {"type": "int", "min": 1, "max": 5},
                "slots": {"type": "int[]", "min_items": 1, "max_items": 2, "item_min": 0, "item_max": 3},
                "loud": {"type": "bool", "optional": True},
            },
        },
        {
            "action": "skip",
            "label": "跳过",
            "desc": "无参数动作",
            "params": {},
        },
    ]

    schema = build_action_json_schema(sample_actions)
    assert "anyOf" in schema and len(schema["anyOf"]) == 2
    b0 = schema["anyOf"][0]
    assert b0["properties"]["action"] == {"type": "string", "const": "act_combo"}
    p0 = b0["properties"]["params"]
    assert p0["properties"]["dir"] == {"type": "string", "enum": ["north", "east"]}
    assert p0["properties"]["power"] == {"type": "integer", "minimum": 1, "maximum": 5}
    assert p0["properties"]["slots"]["type"] == "array"
    assert p0["properties"]["loud"] == {"type": "boolean"}
    assert set(p0["required"]) == {"dir", "power", "slots"}
    assert p0["additionalProperties"] is False

    b1 = schema["anyOf"][1]
    assert b1["properties"]["action"] == {"type": "string", "const": "skip"}
    assert b1["properties"]["params"]["properties"] == {}

    # Single action unwraps anyOf directly
    single_schema = build_action_json_schema([sample_actions[1]])
    assert "anyOf" not in single_schema

    # Concrete-example renderer + prompt strips UI-only world.labels
    rendered = format_actions_for_llm(sample_actions)
    assert '示例：{"action":"act_combo","params":{"dir":"north","power":1,"slots":[0]}}' in rendered
    assert '示例：{"action":"skip","params":{}}' in rendered

    prompt = build_llm_prompt(
        {
            "frame_id": 1,
            "summary_text": "test",
            "self": {"id": "p1"},
            "world": {"status": "playing", "labels": {"secret_ui_label": "UI专属词"}},
            "available_actions": sample_actions,
        },
        deque(),
    )
    assert "secret_ui_label" not in prompt
    assert "UI专属词" not in prompt

    # Sanitizer rejects copied schema dicts
    bad_schema_echo = {"action": "act_combo", "params": {"dir": {"type": "enum", "values": ["north"]}, "power": 2, "slots": [0]}}
    assert normalize_and_validate_decision(bad_schema_echo, sample_actions)[0] is False

    # Sanitizer rejects out-of-range enum
    bad_enum = {"action": "act_combo", "params": {"dir": "west", "power": 2, "slots": [0]}}
    assert normalize_and_validate_decision(bad_enum, sample_actions)[0] is False

    # Sanitizer lifts flat top-level params and coerces string int / bool
    flat_ok = {"action": "act_combo", "dir": "east", "power": "4", "slots": ["1", 2], "loud": "true"}
    ok, act_name, clean_p, _thought, err = normalize_and_validate_decision(flat_ok, sample_actions)
    assert ok, f"Expected ok, got err={err}"
    assert act_name == "act_combo"
    assert clean_p == {"dir": "east", "power": 4, "slots": [1, 2], "loud": True}

    print("PASS [8/8] LLM 动态 JSON Schema 编译器、精简示例 Prompt（剥离 labels）与预校验器")


async def test_9_mcp_bridge_v02_e2e() -> None:
    """Verify mcp_bridge.py works seamlessly against GJ v0.2 with uri override and action_ack."""
    async with running_wumpus_server(seed=909) as (_srv, game, uri):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(ROOT / "mcp_bridge.py"),
            "--uri",
            "ws://127.0.0.1:1",  # deliberately wrong default to test uri override
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def rpc(payload: dict[str, Any]) -> dict[str, Any]:
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
            assert raw, "MCP bridge closed stdout unexpectedly"
            return json.loads(raw.decode("utf-8"))

        try:
            init_resp = await rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert "result" in init_resp

            list_resp = await rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools = {t["name"]: t for t in list_resp["result"]["tools"]}
            assert "uri" in tools["gamejack_join"]["inputSchema"]["properties"]
            assert "thought" not in tools["gamejack_act"]["inputSchema"].get("required", [])

            join_resp = await rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "gamejack_join", "arguments": {"name": "Codex-Test", "uri": uri}},
                }
            )
            jd = json.loads(join_resp["result"]["content"][0]["text"])
            assert not join_resp["result"]["isError"], f"Join failed: {jd}"
            assert jd["protocol"] == "0.2"
            assert isinstance(jd.get("rules_summary"), str) and len(jd["rules_summary"]) > 10
            assert "labels" not in jd["world"]
            assert jd["available_actions"]

            # Wall move -> fast rejection via action_ack
            bad_resp = await rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "gamejack_act",
                        "arguments": {"action": "move", "params": {"direction": "west"}},
                    },
                }
            )
            bd = json.loads(bad_resp["result"]["content"][0]["text"])
            assert bd["action_accepted"] is False
            assert bd["last_action"]["error"] == "invalid_params"
            assert game.steps == 0

            # Legal move -> accepted and advances state
            ok_resp = await rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "gamejack_act",
                        "arguments": {"action": "move", "params": {"direction": "north"}},
                    },
                }
            )
            od = json.loads(ok_resp["result"]["content"][0]["text"])
            assert od["action_accepted"] is True
            assert game.steps == 1

            leave_resp = await rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "gamejack_leave", "arguments": {}},
                }
            )
            assert json.loads(leave_resp["result"]["content"][0]["text"])["left"] is True
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    print("PASS [9/9] MCP stdio 桥接 v0.2 兼容 (uri 覆盖 + action_ack + rules_summary + 剥离 labels)")


async def run_all() -> None:
    await test_1_coordinate_free_and_anti_leak()
    await test_2_handshake_version_mismatch_and_rules_summary()
    await test_3_action_ack_error_codes_and_idempotency()
    await test_4_reconnect_takeover()
    await test_5_spectator_views_seed_and_replay_anti_leak()
    await test_6_zero_if_ai_driver_end_to_end()
    test_7_a11y_parser_and_zero_if_source_scan()
    test_8_llm_schema_compiler_and_sanitizer()
    await test_9_mcp_bridge_v02_e2e()
    print("\nALL CHECKS PASSED (9/9) — GameJack v0.2 一致性与 5×5 盲玩地牢压测通过！")


if __name__ == "__main__":
    asyncio.run(run_all())
