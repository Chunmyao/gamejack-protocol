"""End-to-end WebSocket Session conformance tests for GameJack Protocol."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from typing import Any

import jsonschema
import websockets
from websockets.exceptions import InvalidStatus

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_2048 = REPO_ROOT / "examples" / "2048"
if str(EXAMPLES_2048) not in sys.path:
    sys.path.insert(0, str(EXAMPLES_2048))

from board_2048 import Board2048  # noqa: E402
from demo_bot import run_bot  # noqa: E402
from gamejack import (  # noqa: E402
    ActorSpec,
    AgentBackend,
    GameJackInHost,
    GameJackClient,
    ThreadedAgentBackend,
)

SCHEMA_PATH = REPO_ROOT / "spec" / "schema" / "protocol.schema.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _validate(msg: dict[str, Any]) -> dict[str, Any]:
    jsonschema.validate(msg, SCHEMA)
    return msg


def _basic_action_defs() -> dict[str, dict[str, Any]]:
    return {
        "ping": {
            "kind": "act",
            "strict_seq": True,
            "description": "测试离散动作",
            "params": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        "hold": {
            "kind": "signal",
            "mode": "state",
            "value_type": "bool",
            "default": False,
            "max_ttl_ms": 5000,
            "description": "按住测试信号：true 为按住，false 为松开",
        },
    }


class TestSession(unittest.IsolatedAsyncioTestCase):
    async def _pump_host(
        self,
        host: GameJackInHost,
        backend: AgentBackend,
        actors: list[str],
        *,
        settle: bool = True,
    ) -> None:
        if settle:
            await asyncio.sleep(0.03)
        host.tick(16)
        for ev in host.poll_actor_events():
            if ev.type in ("joined", "reconnected", "sync_requested"):
                host.emit_frame(ev.actor, {"tick": 1})
        for actor in actors:
            for act in host.poll_acts(actor):
                host.emit_ack(actor, act.req_id, ok=True)
                host.emit_frame(actor, {"did": act.action})
        await backend.flush_outbound()

    async def test_first_join_and_initial_frame_preserves_seq(self) -> None:
        host = GameJackInHost()
        host.register_actions(_basic_action_defs())
        host.declare_actors([ActorSpec("p1")])
        init_seq = host.set_exposed("p1", "lobby", ["ping", "hold"])

        backend = AgentBackend(host, game_name="test-game", game_version="0.1.0", port=0)
        port = await backend.start()
        try:
            uri = f"ws://127.0.0.1:{port}"
            async with GameJackClient(uri) as client:
                joined = _validate(await client.connect(client_info={"name": "bot", "version": "1.0"}))
                self.assertEqual(joined["type"], "joined")
                self.assertEqual(joined["v"], "1")
                self.assertTrue(joined["session_id"].startswith("ses_"))
                self.assertEqual(joined["actors"][0]["actor"], "p1")
                self.assertEqual(joined["actors"][0]["current_seq"], init_seq)
                self.assertRegex(joined["actors"][0]["token"], r"^tok_[0-9a-fA-F]{32,}$")

                await self._pump_host(host, backend, ["p1"])
                frame = _validate(await client.recv())
                self.assertEqual(frame["type"], "frame")
                self.assertEqual(frame["seq"], init_seq)
        finally:
            await backend.stop()

    async def test_origin_whitelist_enforced_even_on_loopback(self) -> None:
        host = GameJackInHost()
        host.register_actions(_basic_action_defs())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["ping"])

        backend = AgentBackend(
            host,
            game_name="origin-game",
            port=0,
            allowed_origins=("http://allowed.local",),
        )
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            # Disallowed origin -> HTTP 403
            with self.assertRaises(InvalidStatus) as ctx:
                async with websockets.connect(uri, origin="http://evil.local", proxy=None):
                    pass
            self.assertEqual(ctx.exception.response.status_code, 403)

            # Allowed origin -> succeeds
            async with GameJackClient(uri) as ok_client:
                reply = _validate(await ok_client.connect(origin="http://allowed.local"))
                self.assertEqual(reply["type"], "joined")
                await ok_client.leave()

            # Absent Origin (non-browser client) -> succeeds on a fresh actor
            host.declare_actors([ActorSpec("p2")])
            host.set_exposed("p2", "lobby", ["ping"])
            async with GameJackClient(uri) as nobrowser_client:
                reply = _validate(await nobrowser_client.connect())
                self.assertEqual(reply["type"], "joined")
        finally:
            await backend.stop()

    async def test_handshake_rejections_close_connection(self) -> None:
        host = GameJackInHost()
        host.register_actions(_basic_action_defs())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["ping"])

        backend = AgentBackend(host, game_name="rej-game", port=0, max_message_size=128)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        cases: list[tuple[dict[str, Any], str]] = [
            ({"type": "sync"}, "malformed"),
            ({"type": "join", "v": "1.0"}, "version_mismatch"),
            ({"type": "join", "v": "2"}, "version_mismatch"),
            ({"type": "join", "v": "1", "token": "tok_" + "a" * 32, "count": 1}, "malformed"),
            ({"type": "join", "v": "1", "tokens": ["tok_dup", "tok_dup"]}, "malformed"),
            ({"type": "join", "v": "1", "count": 2}, "room_full"),
            ({"type": "join", "v": "1", "client_info": {"name": "x" * 200, "version": "1"}}, "message_too_large"),
        ]
        try:
            for payload, expected_code in cases:
                with self.subTest(expected=expected_code):
                    async with websockets.connect(uri, proxy=None) as ws:
                        await ws.send(json.dumps(payload))
                        err = _validate(json.loads(await ws.recv()))
                        self.assertEqual(err["type"], "error")
                        self.assertEqual(err["code"], expected_code)
                        if expected_code == "room_full":
                            self.assertIn("retry_after_ms", err)
                        await asyncio.wait_for(ws.wait_closed(), timeout=2.0)
        finally:
            await backend.stop()

    async def test_reconnect_takeover_preserves_token_and_ignores_old_disconnect(self) -> None:
        host = GameJackInHost()
        host.register_actions(_basic_action_defs())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "play", ["ping", "hold"])

        backend = AgentBackend(host, game_name="takeover-game", port=0)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            old_client = GameJackClient(uri)
            new_client = GameJackClient(uri)
            try:
                j1 = _validate(await old_client.connect())
                token = j1["actors"][0]["token"]
                await self._pump_host(host, backend, ["p1"])
                _ = _validate(await old_client.recv())

                # New client takes over with same token
                j2 = _validate(await new_client.connect(token=token))
                self.assertEqual(j2["type"], "joined")
                self.assertEqual(j2["actors"][0]["token"], token)
                self.assertEqual(j2["session_id"], j1["session_id"])
                await self._pump_host(host, backend, ["p1"])
                _ = _validate(await new_client.recv())

                # New client holds `hold` signal
                await new_client.signal("hold", True, ttl_ms=3000)
                await self._pump_host(host, backend, ["p1"])
                self.assertIs(host.get_signal_state("p1", "hold"), True)

                # Old client tries to act -> actor_unauthorized with NO recovery fields
                await old_client.act("ping", {}, state_seq=host.get_current_seq("p1"))
                await self._pump_host(host, backend, ["p1"])
                ack = _validate(await old_client.recv())
                self.assertEqual(ack["code"], "actor_unauthorized")
                self.assertNotIn("exposed_name", ack)
                self.assertNotIn("actions", ack)

                # Closing old connection MUST NOT zero signal held by new connection
                await old_client.close()
                await asyncio.sleep(0.05)
                await self._pump_host(host, backend, ["p1"])
                self.assertIs(host.get_signal_state("p1", "hold"), True)
            finally:
                await old_client.close()
                await new_client.close()
        finally:
            await backend.stop()

    async def test_batch_tokens_invalid_reports_token_index(self) -> None:
        host = GameJackInHost()
        host.register_actions(_basic_action_defs())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "play", ["ping"])

        backend = AgentBackend(host, game_name="batch-game", port=0)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as c1:
                j1 = _validate(await c1.connect())
                valid_tok = j1["actors"][0]["token"]
                async with websockets.connect(uri, proxy=None) as ws:
                    await ws.send(
                        json.dumps({"type": "join", "v": "1", "tokens": [valid_tok, "tok_" + "0" * 32]})
                    )
                    err = _validate(json.loads(await ws.recv()))
                    self.assertEqual(err["code"], "actor_unauthorized")
                    self.assertEqual(err["token_index"], 1)
                    await asyncio.wait_for(ws.wait_closed(), timeout=2.0)
        finally:
            await backend.stop()

    async def test_leave_partial_full_and_non_reusable_actor(self) -> None:
        host = GameJackInHost()
        host.register_actions(_basic_action_defs())
        host.declare_actors([ActorSpec("p1"), ActorSpec("p2")])
        host.set_exposed("p1", "play", ["ping"])
        host.set_exposed("p2", "play", ["ping"])

        backend = AgentBackend(host, game_name="leave-game", port=0)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as client:
                joined = _validate(await client.connect(count=2))
                tok1 = client.tokens["p1"]
                tok2 = client.tokens["p2"]
                self.assertEqual([a["actor"] for a in joined["actors"]], ["p1", "p2"])
                await self._pump_host(host, backend, ["p1", "p2"])
                _ = _validate(await client.recv())
                _ = _validate(await client.recv())

                # Multi-actor sync with omitted actor syncs BOTH without advancing seq
                seq_p1 = host.get_current_seq("p1")
                seq_p2 = host.get_current_seq("p2")
                await client.sync()
                await self._pump_host(host, backend, ["p1", "p2"])
                f_a = _validate(await client.recv())
                f_b = _validate(await client.recv())
                self.assertEqual({f_a["actor"], f_b["actor"]}, {"p1", "p2"})
                self.assertEqual(host.get_current_seq("p1"), seq_p1)
                self.assertEqual(host.get_current_seq("p2"), seq_p2)

                # Runtime errors keep connection open
                await client.send_raw({"type": "join", "v": "1"})
                e1 = _validate(await client.recv())
                self.assertEqual(e1["code"], "malformed")

                await client.sync(actor="ghost")
                await self._pump_host(host, backend, ["p1", "p2"])
                e2 = _validate(await client.recv())
                self.assertEqual(e2["code"], "actor_unauthorized")

                await client.leave(actor="ghost")
                e3 = _validate(await client.recv())
                self.assertEqual(e3["code"], "actor_unauthorized")

                # Partial leave: release p1, p2 stays alive
                await client.leave(actor="p1")
                await self._pump_host(host, backend, ["p1", "p2"])
                await client.act("ping", {}, actor="p2", state_seq=seq_p2)
                await self._pump_host(host, backend, ["p2"])
                ack = _validate(await client.recv())
                self.assertEqual(ack["actor"], "p2")
                self.assertTrue(ack["ok"])
                _ = _validate(await client.recv())  # p2 frame

                # Leave last actor -> server closes connection
                await client.leave(actor="p2")
                await asyncio.wait_for(client._ws.wait_closed(), timeout=2.0)

            # Old tokens are revoked and no slots can be reused -> room_full on new join
            async with GameJackClient(uri) as c2:
                e_tok1 = _validate(await c2.connect(token=tok1))
                self.assertEqual(e_tok1["code"], "actor_unauthorized")
            async with GameJackClient(uri) as c3:
                e_tok2 = _validate(await c3.connect(token=tok2))
                self.assertEqual(e_tok2["code"], "actor_unauthorized")
            async with GameJackClient(uri) as c4:
                e_full = _validate(await c4.connect())
                self.assertEqual(e_full["code"], "room_full")
        finally:
            await backend.stop()

    async def test_2048_end_to_end_over_websocket(self) -> None:
        game = Board2048(seed=2048)
        game.board = [
            [2, 2, 0, 0],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
            [0, 0, 0, 0],
        ]
        host = GameJackInHost()
        game.attach_gj(host, actor="player_1", allowed_backends="any")
        backend = AgentBackend(host, game_name="2048", game_version="0.2.0", port=0)
        port = await backend.start()
        try:
            async with GameJackClient(f"ws://127.0.0.1:{port}") as client:
                joined = _validate(await client.connect(client_info={"name": "agent-2048", "version": "1.0"}))
                self.assertEqual(joined["type"], "joined")
                self.assertIn("left", joined["action_defs"])
                self.assertIn("restart", joined["action_defs"])

                game.step_gj(host)
                await backend.flush_outbound()
                f0 = _validate(await client.recv())
                self.assertEqual(f0["type"], "frame")
                seq0 = f0["seq"]
                self.assertIn("left", f0["exposed"]["actions"])
                self.assertNotIn("up", f0["exposed"]["actions"])

                # Valid left merge -> ack ok + updated frame with score=4 and higher seq
                await client.act("left", {}, state_seq=seq0)
                await asyncio.sleep(0.03)
                game.step_gj(host)
                await backend.flush_outbound()
                ack1 = _validate(await client.recv())
                f1 = _validate(await client.recv())
                self.assertEqual(ack1["type"], "ack")
                self.assertTrue(ack1["ok"])
                self.assertEqual(f1["state"]["score"], 4)
                self.assertGreater(f1["seq"], seq0)

                # Force dead `up` -> ack not_controllable with recovery actions
                game.board = [
                    [4, 8, 16, 32],
                    [0, 0, 0, 0],
                    [0, 0, 0, 0],
                    [0, 0, 0, 0],
                ]
                game.sync_exposed(host)
                cur_seq = host.get_current_seq("player_1")
                await client.act("up", {}, state_seq=cur_seq)
                await asyncio.sleep(0.03)
                game.step_gj(host)
                await backend.flush_outbound()
                ack_bad = _validate(await client.recv())
                self.assertFalse(ack_bad["ok"])
                self.assertEqual(ack_bad["code"], "not_controllable")
                self.assertNotIn("up", ack_bad["actions"])

                # Restart resets score to 0
                await client.act("restart", {})
                await asyncio.sleep(0.03)
                game.step_gj(host)
                await backend.flush_outbound()
                ack_r = _validate(await client.recv())
                f_r = _validate(await client.recv())
                self.assertTrue(ack_r["ok"])
                self.assertEqual(f_r["state"]["score"], 0)
                self.assertEqual(f_r["state"]["moves"], 0)

                # Leave cleanly closes connection
                await client.leave()
                await asyncio.wait_for(client._ws.wait_closed(), timeout=2.0)
        finally:
            await backend.stop()

    async def test_threaded_agent_backend_watch_and_assist_modes(self) -> None:
        game = Board2048(seed=2048, allow_settings=True)
        host = GameJackInHost()
        game.attach_gj(host, actor="player_1", allowed_backends="any")
        bridge = ThreadedAgentBackend(
            AgentBackend(host, game_name="2048", game_version="0.2.0", port=0)
        )
        port = bridge.start()
        try:
            async with GameJackClient(f"ws://127.0.0.1:{port}") as client:
                joined = _validate(await client.connect())
                self.assertEqual(joined["type"], "joined")

                await asyncio.sleep(0.03)
                game.step_gj(host)
                bridge.flush_outbound()
                f0 = _validate(await client.recv())
                self.assertEqual(f0["state"]["settings"], {"rumble": True})
                self.assertNotIn("menu", f0["state"])

                # Open pause menu with focus payload -> state.menu appears
                items = ["继续游戏", "重新开始", "震动：开", "退出游戏"]
                game.set_paused(
                    host,
                    True,
                    menu_focus={"items": items, "selected": 0, "current": items[0]},
                )
                bridge.flush_outbound()
                f_paused = _validate(await client.recv())
                self.assertEqual(f_paused["exposed"]["name"], "paused")
                self.assertEqual(f_paused["state"]["menu"]["selected"], 0)

                # Move cursor focus -> updated state.menu emitted immediately
                game.update_menu_focus(
                    host,
                    {"items": items, "selected": 2, "current": items[2]},
                )
                bridge.flush_outbound()
                f_nav = _validate(await client.recv())
                self.assertEqual(f_nav["state"]["menu"]["selected"], 2)

                # Assist AI toggles rumble OFF while paused
                await client.act("set_rumble", {"enabled": False})
                await asyncio.sleep(0.03)
                game.step_gj(host)
                bridge.flush_outbound()
                ack = _validate(await client.recv())
                f_rumble = _validate(await client.recv())
                self.assertTrue(ack["ok"])
                self.assertFalse(game.settings.rumble_enabled)
                self.assertEqual(f_rumble["state"]["settings"], {"rumble": False})

                # Close pause menu -> menu key disappears
                game.set_paused(host, False)
                bridge.flush_outbound()
                f_resume = _validate(await client.recv())
                self.assertEqual(f_resume["exposed"]["name"], "playing")
                self.assertNotIn("menu", f_resume["state"])
        finally:
            bridge.stop()

    async def test_headless_mode_runner_and_demo_bot(self) -> None:
        game = Board2048(seed=2048, allow_settings=False)
        host = GameJackInHost()
        game.attach_gj(host, actor="player_1", allowed_backends="agent")
        wakeup = asyncio.Event()
        loop = asyncio.get_running_loop()
        backend = AgentBackend(
            host,
            game_name="2048",
            game_version="0.2.0",
            port=0,
            on_message_enqueued=lambda: loop.call_soon_threadsafe(wakeup.set),
        )
        port = await backend.start()
        stop_flag = False

        async def _server_loop() -> None:
            while not stop_flag:
                try:
                    await asyncio.wait_for(wakeup.wait(), timeout=0.05)
                except asyncio.TimeoutError:
                    pass
                wakeup.clear()
                game.step_gj(host)
                await backend.flush_outbound()

        task = asyncio.create_task(_server_loop())
        try:
            steps = await run_bot(f"ws://127.0.0.1:{port}", max_steps=5, delay=0.0)
            self.assertEqual(steps, 5)
            self.assertEqual(game.moves, 5)
        finally:
            stop_flag = True
            await task
            await backend.stop()


if __name__ == "__main__":
    unittest.main()
