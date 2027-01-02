"""Conformance tests for the GameJack black-box checker (`gj check` / `gj list`)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SDK_SRC = str(_REPO_ROOT / "sdk" / "python" / "src")
_EXAMPLES_2048 = str(_REPO_ROOT / "examples" / "2048")
for _p in (_SDK_SRC, _EXAMPLES_2048):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from board_2048 import Board2048  # noqa: E402
from gamejack import (  # noqa: E402
    AgentBackend,
    GameJackInHost,
    ThreadedAgentBackend,
    register_instance,
    run_conformance,
    validate_frame,
)


def _start_2048_server(*, allow_settings: bool = False) -> tuple[ThreadedAgentBackend, threading.Event, threading.Thread]:
    game = Board2048(seed=2048, allow_settings=allow_settings)
    host = GameJackInHost()
    game.attach_gj(host, actor="player_1", allowed_backends="agent")
    bridge = ThreadedAgentBackend(
        AgentBackend(
            host,
            game_name="2048",
            game_version="0.2.0",
            bind_host="127.0.0.1",
            port=0,
            register_instance=False,
        )
    )
    bridge.start()
    stop_ev = threading.Event()

    def _ticker() -> None:
        while not stop_ev.is_set():
            game.step_gj(host, dt_ms=16)
            bridge.flush_outbound()
            stop_ev.wait(0.015)

    t = threading.Thread(target=_ticker, name="check-test-ticker", daemon=True)
    t.start()
    return bridge, stop_ev, t


class TestBlackBoxChecker(unittest.IsolatedAsyncioTestCase):
    def test_validate_frame_rejects_leaks_and_unregistered_actions(self) -> None:
        base_defs = {"left": {"kind": "act", "description": "Move left", "params": {"type": "object", "properties": {}}}}
        good = {
            "type": "frame",
            "actor": "player_1",
            "seq": 1,
            "exposed": {"name": "playing", "actions": ["left"]},
            "state": {"score": 0},
        }
        validate_frame(good, action_defs=base_defs, expected_actor="player_1")

        # Forbidden token at frame top-level
        bad_token = {**good, "token": "tok_" + "a" * 32}
        with self.assertRaises(AssertionError):
            validate_frame(bad_token, action_defs=base_defs)

        # Forbidden internal/debug/omniscient keys in state
        for key in ("_internal_id", "debug_seed", "omniscient_hands"):
            bad_state = {**good, "state": {key: 123}}
            with self.assertRaises(AssertionError):
                validate_frame(bad_state, action_defs=base_defs)

        # Unregistered exposed action
        bad_exp = {**good, "exposed": {"name": "playing", "actions": ["ghost_action"]}}
        with self.assertRaises(AssertionError):
            validate_frame(bad_exp, action_defs=base_defs)

    async def test_run_conformance_against_2048(self) -> None:
        bridge, stop_ev, ticker = _start_2048_server(allow_settings=False)
        uri = f"ws://127.0.0.1:{bridge.bound_port}"
        try:
            res = await run_conformance(uri, actors=1, check_leave=True)
            self.assertEqual(res["protocol"], "1")
            self.assertEqual(res["game"]["name"], "2048")
            self.assertEqual(res["actors"], ["player_1"])
            joined_text = " | ".join(res["passed"])
            for marker in (
                "Cross-origin",
                "Handshake rejections",
                "duplicate join",
                "unknown_action",
                "seq_stale",
                "not_controllable",
                "Reconnect takeover",
                "dedup replay",
                "Voluntary leave",
            ):
                self.assertIn(marker, joined_text)
        finally:
            stop_ev.set()
            ticker.join(timeout=2.0)
            bridge.stop()

    def test_cli_check_and_list_subcommands(self) -> None:
        bridge, stop_ev, ticker = _start_2048_server(allow_settings=False)
        uri = f"ws://127.0.0.1:{bridge.bound_port}"
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "gamejack.cli", "check", uri],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("ALL CHECKS PASSED", proc.stdout)
        finally:
            stop_ev.set()
            ticker.join(timeout=2.0)
            bridge.stop()

        # Fresh server to test --read-only check
        bridge2, stop_ev2, ticker2 = _start_2048_server(allow_settings=False)
        uri2 = f"ws://127.0.0.1:{bridge2.bound_port}"
        try:
            proc_auto = subprocess.run(
                [sys.executable, "-m", "gamejack.cli", "check", uri2, "--read-only"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_auto.returncode, 0, f"stdout:\n{proc_auto.stdout}\nstderr:\n{proc_auto.stderr}")
            self.assertIn("ALL CHECKS PASSED", proc_auto.stdout)
        finally:
            stop_ev2.set()
            ticker2.join(timeout=2.0)
            bridge2.stop()

        with tempfile.TemporaryDirectory() as tmp:
            reg_dir = Path(tmp) / "instances"
            register_instance(
                session_id="ses_cli_list",
                game_name="2048",
                game_version="0.2.0",
                bind_host="127.0.0.1",
                port=8799,
                mode="assist",
                pid=os.getpid(),
                registry_dir=reg_dir,
            )
            env = os.environ.copy()
            env["GJ_REGISTRY_DIR"] = str(reg_dir)
            proc_list = subprocess.run(
                [sys.executable, "-m", "gamejack.cli", "list"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc_list.returncode, 0, f"stderr:\n{proc_list.stderr}")
            self.assertIn("ws://127.0.0.1:8799", proc_list.stdout)
            self.assertIn("mode=assist", proc_list.stdout)

    def test_top_level_gamejack_exports(self) -> None:
        import gamejack

        self.assertEqual(gamejack.PROTOCOL_VERSION, "1")
        for sym in (
            "GameJackClient",
            "GameJackInHost",
            "AgentBackend",
            "run_conformance",
            "validate_frame",
            "list_live_instances",
        ):
            self.assertTrue(hasattr(gamejack, sym), f"Missing export: {sym}")

        proc_help = subprocess.run(
            [sys.executable, "-m", "gamejack.cli", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_help.returncode, 0, f"stderr:\n{proc_help.stderr}")
        self.assertIn("check", proc_help.stdout)
        self.assertIn("list", proc_help.stdout)
        self.assertNotIn("mcp", proc_help.stdout)

    async def test_run_conformance_seq_stale_with_required_enum_param(self) -> None:
        from gamejack import ActorSpec

        host = GameJackInHost()
        host.declare_actors([ActorSpec(actor="player_1", allowed_backends="agent")])
        host.register_actions(
            {
                "pick_cup": {
                    "kind": "act",
                    "description": "Pick a cup",
                    "params": {
                        "type": "object",
                        "properties": {"cup": {"type": "string", "enum": ["left", "mid", "right"]}},
                        "required": ["cup"],
                    },
                    "strict_seq": True,
                },
            }
        )
        host.set_exposed("player_1", "playing", ["pick_cup"])
        bridge = ThreadedAgentBackend(
            AgentBackend(
                host,
                game_name="enum-param-demo",
                game_version="0.1.0",
                bind_host="127.0.0.1",
                port=0,
                register_instance=False,
            )
        )
        bridge.start()
        stop_ev = threading.Event()

        def _ticker() -> None:
            while not stop_ev.is_set():
                host.tick(16)
                for ev in host.poll_actor_events():
                    if ev.actor == "player_1" and ev.type in ("joined", "reconnected", "sync_requested"):
                        host.emit_frame("player_1", {"ok": True})
                bridge.flush_outbound()
                stop_ev.wait(0.015)

        t = threading.Thread(target=_ticker, name="enum-param-ticker", daemon=True)
        t.start()
        try:
            res = await run_conformance(f"ws://127.0.0.1:{bridge.bound_port}", actors=1, read_only=True)
            self.assertIn("seq_stale", " | ".join(res["passed"]))
        finally:
            stop_ev.set()
            t.join(timeout=2.0)
            bridge.stop()


if __name__ == "__main__":
    unittest.main()
