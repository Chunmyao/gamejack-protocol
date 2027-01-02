"""Conformance tests for GameJack local discovery & client goal helpers."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SDK_SRC = str(_REPO_ROOT / "sdk" / "python" / "src")
if _SDK_SRC not in sys.path:
    sys.path.insert(0, _SDK_SRC)

from gamejack import (  # noqa: E402
    ActorSpec,
    AgentBackend,
    GameJackInHost,
    GameJackClient,
    PROTOCOL_VERSION,
    list_live_instances,
    register_instance,
)


class TestDiscoveryAndGoals(unittest.IsolatedAsyncioTestCase):
    async def test_agent_backend_registers_updates_and_unregisters_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg_dir = Path(tmp) / "instances"
            host = GameJackInHost()
            host.declare_actors([ActorSpec(actor="player_1", allowed_backends="agent")])
            host.register_actions(
                {
                    "ping": {
                        "kind": "act",
                        "description": "Ping test action.",
                        "params": {"type": "object", "properties": {}, "additionalProperties": False},
                    }
                }
            )
            host.set_exposed("player_1", "playing", ["ping"])

            backend = AgentBackend(
                host,
                game_name="Discovery Demo",
                game_version="0.2.0",
                bind_host="127.0.0.1",
                port=0,
                runtime_mode="watch",
                registry_dir=reg_dir,
            )
            bound_port = await backend.start()
            try:
                live = list_live_instances(registry_dir=reg_dir)
                self.assertEqual(len(live), 1)
                rec = live[0]
                self.assertEqual(rec["session_id"], backend.session_id)
                self.assertEqual(rec["protocol_version"], PROTOCOL_VERSION)
                self.assertEqual(rec["game_id"], "discovery-demo")
                self.assertEqual(rec["game_name"], "Discovery Demo")
                self.assertEqual(rec["game_version"], "0.2.0")
                self.assertEqual(rec["port"], bound_port)
                self.assertEqual(rec["uri"], f"ws://127.0.0.1:{bound_port}")
                self.assertEqual(rec["mode"], "watch")
                self.assertEqual(rec["pid"], os.getpid())
                self.assertNotIn("tok_", json.dumps(rec))

                backend.update_discovery_meta(mode="assist")
                live2 = list_live_instances(registry_dir=reg_dir)
                self.assertEqual(len(live2), 1)
                self.assertEqual(live2[0]["mode"], "assist")
                self.assertEqual(live2[0]["port"], bound_port)
                self.assertEqual(live2[0]["session_id"], backend.session_id)
            finally:
                await backend.stop()

            self.assertEqual(list_live_instances(registry_dir=reg_dir), [])

    async def test_list_live_instances_prunes_stale_dead_pid_and_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg_dir = Path(tmp) / "instances"
            register_instance(
                session_id="ses_dead_pid",
                game_name="Stale Game",
                game_version="0.1.0",
                bind_host="127.0.0.1",
                port=9999,
                pid=99999999,
                registry_dir=reg_dir,
            )
            register_instance(
                session_id="ses_live_pid",
                game_name="Live Game",
                game_version="0.1.0",
                bind_host="0.0.0.0",
                port=8888,
                pid=os.getpid(),
                registry_dir=reg_dir,
            )
            bad_file = reg_dir / "broken.json"
            bad_file.write_text("{not valid json", encoding="utf-8")

            live = list_live_instances(registry_dir=reg_dir, prune_stale=True)
            self.assertEqual(len(live), 1)
            self.assertEqual(live[0]["session_id"], "ses_live_pid")
            self.assertEqual(live[0]["host"], "127.0.0.1")
            self.assertEqual(live[0]["uri"], "ws://127.0.0.1:8888")
            self.assertFalse((reg_dir / "ses_dead_pid.json").exists())
            self.assertFalse(bad_file.exists())

    async def test_client_goal_start_and_cancel_wire_shapes(self) -> None:
        sent_messages: list[dict[str, object]] = []
        client = GameJackClient("ws://127.0.0.1:8765")

        async def _capture(payload: dict[str, object] | str) -> None:
            sent_messages.append(json.loads(payload) if isinstance(payload, str) else payload)

        client.send_raw = _capture  # type: ignore[method-assign]
        rid, gid = await client.goal_start(
            "locomotion.move_to",
            {"x": 12.5, "y": 4.0},
            goal_id="g_01",
            req_id="r_02",
            actor="player_1",
            state_seq=7,
        )
        self.assertEqual((rid, gid), ("r_02", "g_01"))
        self.assertEqual(
            sent_messages[0],
            {
                "type": "goal.start",
                "id": "r_02",
                "goal_id": "g_01",
                "action": "locomotion.move_to",
                "params": {"x": 12.5, "y": 4.0},
                "actor": "player_1",
                "state_seq": 7,
            },
        )

        cancel_rid = await client.goal_cancel("g_01", req_id="r_03", actor="player_1")
        self.assertEqual(cancel_rid, "r_03")
        self.assertEqual(
            sent_messages[1],
            {
                "type": "goal.cancel",
                "id": "r_03",
                "goal_id": "g_01",
                "actor": "player_1",
            },
        )
        await asyncio.sleep(0)


if __name__ == "__main__":
    unittest.main()
