"""Conformance tests for the read-only `spectator` extension (Spec 11.5)."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

from gamejack import ActorSpec, AgentBackend, GameJackClient, GameJackInHost, PROTOCOL_VERSION

_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "sdk"
    / "python"
    / "src"
    / "gamejack"
    / "schemas"
    / "protocol.schema.json"
)


async def _start_demo_server(*, allow_spectators: bool = True, max_spectators: int = 16):
    host = GameJackInHost()
    host.register_actions(
        {
            "step": {
                "kind": "act",
                "description": "Advance score by 1.",
                "params": {"type": "object", "properties": {}},
            },
            "hold": {
                "kind": "signal",
                "description": "Hold button.",
                "mode": "state",
                "value_type": "bool",
                "default": False,
            },
            "run_goal": {
                "kind": "goal",
                "description": "Sample goal.",
                "params": {"type": "object", "properties": {}},
            },
        }
    )
    host.declare_actors([ActorSpec(actor="player_1", allowed_backends="agent")])
    host.set_exposed("player_1", "playing", ["step", "hold", "run_goal"])
    host.emit_spectator_frame({"score": 0, "public": True}, exposed_name="playing")

    backend = AgentBackend(
        host,
        game_name="spectator-demo",
        game_version="1.0.0",
        port=0,
        allow_spectators=allow_spectators,
        max_spectators=max_spectators,
        register_instance=False,
    )
    port = await backend.start()
    stop_event = asyncio.Event()
    state = {"score": 0}

    async def _pump() -> None:
        while not stop_event.is_set():
            host.tick(16)
            for ev in host.poll_actor_events():
                if ev.actor == "player_1" and ev.type in ("joined", "reconnected", "sync_requested"):
                    host.emit_frame("player_1", {"score": state["score"], "secret": "p1_only"})
            for act in host.poll_acts("player_1"):
                if act.action == "step":
                    state["score"] += 1
                    host.emit_ack("player_1", act.req_id, ok=True)
                    host.emit_frame("player_1", {"score": state["score"], "secret": "p1_only"})
                    host.emit_spectator_frame({"score": state["score"], "public": True}, exposed_name="playing")
            await backend.flush_outbound()
            await asyncio.sleep(0.01)

    pump_task = asyncio.create_task(_pump())

    async def _cleanup() -> None:
        stop_event.set()
        pump_task.cancel()
        try:
            await pump_task
        except asyncio.CancelledError:
            pass
        await backend.stop()

    return f"ws://127.0.0.1:{port}", _cleanup


class SpectatorExtensionTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_spectators_schema_sync_and_read_only(self) -> None:
        uri, cleanup = await _start_demo_server()
        self.addAsyncCleanup(cleanup)

        validator = Draft202012Validator(json.loads(_SCHEMA_PATH.read_text(encoding="utf-8")))
        validator.validate({"type": "join", "v": PROTOCOL_VERSION, "role": "spectator", "extensions": ["spectator"]})

        async with (
            GameJackClient(uri) as p1,
            GameJackClient(uri) as extra_actor,
            GameJackClient(uri) as spec1,
            GameJackClient(uri) as spec2,
        ):
            j1 = await p1.connect()
            self.assertEqual(j1["type"], "joined")
            self.assertTrue(j1["capabilities"]["spectator"])
            validator.validate(j1)
            f1 = await p1.recv()
            self.assertEqual(f1["actor"], "player_1")

            # 2nd actor gets room_full while spectators join freely
            j_full = await extra_actor.connect()
            self.assertEqual(j_full["type"], "error")
            self.assertEqual(j_full["code"], "room_full")

            js1 = await spec1.connect(role="spectator")
            js2 = await spec2.connect(role="spectator")
            for js in (js1, js2):
                self.assertEqual(js["type"], "joined")
                self.assertEqual(js["role"], "spectator")
                self.assertEqual(js["actors"], [])
                self.assertTrue(js["capabilities"]["spectator"])
                validator.validate(js)

            sf1 = await spec1.recv()
            sf2 = await spec2.recv()
            for sf in (sf1, sf2):
                self.assertEqual(sf["type"], "frame")
                self.assertEqual(sf["actor"], "spectator")
                self.assertEqual(sf["exposed"], {"name": "playing", "actions": []})
                self.assertEqual(sf["state"], {"score": 0, "public": True})
                self.assertNotIn("secret", sf["state"])

            # sync does not advance seq
            await spec1.sync()
            sf1_sync = await spec1.recv()
            self.assertEqual(sf1_sync["seq"], sf1["seq"])

            # Mutating messages are rejected with actor_unauthorized without closing
            await spec1.act("step", {})
            self.assertEqual(await spec1.recv(), {"type": "error", "code": "actor_unauthorized"})
            await spec1.signal("hold", True, ttl_ms=500)
            self.assertEqual(await spec1.recv(), {"type": "error", "code": "actor_unauthorized"})
            await spec1.goal_start("run_goal", {})
            self.assertEqual(await spec1.recv(), {"type": "error", "code": "actor_unauthorized"})
            await spec1.goal_cancel("g_1")
            self.assertEqual(await spec1.recv(), {"type": "error", "code": "actor_unauthorized"})

            # Actor plays -> both spectators receive public update
            await p1.act("step", {})
            ack = await p1.recv()
            self.assertTrue(ack["ok"])
            p1_next = await p1.recv()
            self.assertEqual(p1_next["state"]["score"], 1)

            sf1_next = await spec1.recv()
            sf2_next = await spec2.recv()
            for sf in (sf1_next, sf2_next):
                self.assertGreater(sf["seq"], sf1["seq"])
                self.assertEqual(sf["state"], {"score": 1, "public": True})

            # Spectator leave does NOT retire player_1
            await spec1.leave()
            await p1.act("step", {})
            ack2 = await p1.recv()
            self.assertTrue(ack2["ok"])
            _ = await p1.recv()
            sf2_final = await spec2.recv()
            self.assertEqual(sf2_final["state"]["score"], 2)

    async def test_spectator_rejections(self) -> None:
        uri, cleanup = await _start_demo_server(allow_spectators=False)
        self.addAsyncCleanup(cleanup)

        async with GameJackClient(uri) as c1:
            r_dis = await c1.connect(role="spectator")
            self.assertEqual(r_dis["type"], "error")
            self.assertEqual(r_dis["code"], "room_full")

            # Raw malformed join with role=spectator + count
            import websockets

            async with websockets.connect(uri, proxy=None) as ws:
                await ws.send(json.dumps({"type": "join", "v": PROTOCOL_VERSION, "role": "spectator", "count": 1}))
                err = json.loads(await ws.recv())
                self.assertEqual(err["code"], "malformed")
