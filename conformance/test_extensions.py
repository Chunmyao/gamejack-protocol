"""Conformance & AX behavior tests for v1 ground fixes and 5 OKAME-ready extensions.

Covers:
- Ground fixes: default exposed.name ('waiting'), deadline_ms reset advancing seq,
  pre-cache spectator leak check, Spec 10.2 auth delay & non-loopback rate limit,
  unified forbidden state keys + state.untrusted skip, reconnect ack routing,
  signal.ttl_ms strict integer, signal.destructive wire serialization, probe_protocol_version.
- Extension 1: `auth` (auth_required + schemes, auth_failed + rate limit, role gating,
  fixed actor binding, authenticated gateway restart exemption for TBD-5).
- Extension 2: `thought` (upstream monologue, max_thought_length warn, disabled warn,
  spectator rejection, player state isolation).
- Extension 3: `spectator_omniscient` (live, delayed with sync watermark anti-cheat,
  post_match locked -> unlock_omniscient streaming final state & buffered thoughts,
  omniscient leak guard, unauthorized downgrade to public).
- Extension 4: `dynamic_actions` (per-actor isolation, OutPipeline ordering barrier,
  removed state signal zeroing, replace+remove mutual exclusion, client cache & reconnect).
- Extension 5: `handoff` (Make-Before-Break success & target-failure rollback, anti-SSRF
  remote->loopback/private/ws blocking, allowed_hosts whitelist, redirect loop guard).
"""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from typing import Any

import jsonschema
import websockets

from gamejack import (
    PROTOCOL_VERSION,
    ActorSpec,
    AgentBackend,
    AuthResult,
    GameJackClient,
    GameJackInHost,
    probe_protocol_version,
    validate_frame,
    validate_handoff_target,
    validate_omniscient_state,
    validate_player_state,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((REPO_ROOT / "spec" / "schema" / "protocol.schema.json").read_text(encoding="utf-8"))


def _validate(msg: dict[str, Any]) -> dict[str, Any]:
    jsonschema.validate(msg, SCHEMA)
    return msg


class _FakeClock:
    def __init__(self, start_ms: int = 10_000) -> None:
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, delta_ms: int) -> None:
        self.now_ms += delta_ms


def _street_actions() -> dict[str, dict[str, Any]]:
    return {
        "street.move": {
            "kind": "signal",
            "mode": "state",
            "value_type": "vec2",
            "default": [0.0, 0.0],
            "max_ttl_ms": 500,
            "description": "街区移动摇杆，[-1, 1] 比例",
        },
        "street.chat": {
            "kind": "act",
            "strict_seq": False,
            "description": "在街区发言",
            "params": {
                "type": "object",
                "required": ["text"],
                "properties": {"text": {"type": "string", "minLength": 1}},
            },
        },
        "danger.hold": {
            "kind": "signal",
            "mode": "state",
            "value_type": "bool",
            "default": False,
            "destructive": True,
            "description": "破坏性按住测试信号：true 按住，false 松开",
        },
    }


def _cartridge_actions() -> dict[str, dict[str, Any]]:
    return {
        "card.vote": {
            "kind": "act",
            "strict_seq": True,
            "description": "在卡带牌桌中投票给目标玩家",
            "params": {
                "type": "object",
                "required": ["target"],
                "properties": {"target": {"type": "string", "minLength": 1}},
            },
        },
        "card.hold_bet": {
            "kind": "signal",
            "mode": "state",
            "value_type": "bool",
            "default": False,
            "max_ttl_ms": 1000,
            "description": "按住加注：true 表示持续加注，false 表示松开",
        },
    }


class GroundFixTests(unittest.IsolatedAsyncioTestCase):
    def test_default_exposed_name_deadline_reset_and_signal_fixes(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])

        # B1: default exposed.name is schema-valid 'waiting'
        snap = host.get_actor_snapshot("p1")
        self.assertEqual(snap["exposed"]["name"], "waiting")
        # Signal destructive preserved on wire
        self.assertTrue(host.action_defs_wire["danger.hold"]["destructive"])

        # B2: resetting identical deadline_ms MUST refresh deadline_at_ms and advance seq
        seq1 = host.set_exposed("p1", "turn", ["street.chat", "street.move"], deadline_ms=5000)
        clock.advance(4000)
        self.assertEqual(host.get_actor_snapshot("p1")["exposed"]["deadline_ms"], 1000)
        seq2 = host.set_exposed("p1", "turn", ["street.chat", "street.move"], deadline_ms=5000)
        self.assertEqual(seq2, seq1 + 1)
        self.assertEqual(host.get_actor_snapshot("p1")["exposed"]["deadline_ms"], 5000)

        # Strict integer signal.ttl_ms rejects float 0.5 with warn(invalid_params)
        host.attach_connection("c1", ["p1"])
        host.tick(16)
        host.submit_network_message(
            "c1",
            {"type": "signal", "action": "street.move", "value": [1.0, 0.0], "ttl_ms": 0.5},
        )
        host.tick(16)
        warns = [r.message for r in host.drain_outbound(force_warns=True) if r.message["type"] == "warn"]
        self.assertEqual(len(warns), 1)
        _validate(warns[0])
        self.assertEqual(warns[0]["code"], "invalid_params")
        self.assertEqual(warns[0]["param_path"], "ttl_ms")

    def test_pre_cache_spectator_leak_and_unified_forbidden_keys(self) -> None:
        host = GameJackInHost()
        # B3: validate BEFORE caching when 0 spectators are attached
        for bad_key in ("omniscient_cards", "seed", "god_view", "debug_hp", "_internal_ptr", "device_id"):
            with self.assertRaises(ValueError):
                host.emit_spectator_frame({bad_key: "secret"})
            with self.assertRaises(ValueError):
                validate_player_state({bad_key: "secret"})

        # B5: check.validate_frame skips state.untrusted while blocking seed/god_view/omniscient_
        good_untrusted = {
            "type": "frame",
            "actor": "p1",
            "seq": 1,
            "exposed": {"name": "playing", "actions": []},
            "state": {
                "score": 10,
                "untrusted": {"chat": [{"debug_note": "player typed debug_note", "seed": 42}]},
            },
        }
        validate_frame(good_untrusted)
        for bad_key in ("seed", "god_view", "omniscient_hand", "device_id"):
            bad = {
                "type": "frame",
                "actor": "p1",
                "seq": 1,
                "exposed": {"name": "playing", "actions": []},
                "state": {bad_key: 1},
            }
            with self.assertRaises(AssertionError):
                validate_frame(bad)

        # Omniscient state allows gameplay hidden hands, still forbids seed / debug_ / _internal_ / device_id
        validate_omniscient_state({"hands": {"p1": ["AS", "KH"]}, "role_map": {"p1": "werewolf"}})
        for bad_key in ("seed", "debug_info", "_internal_id", "device_instance_id"):
            with self.assertRaises(ValueError):
                validate_omniscient_state({bad_key: "nope"})

    async def test_probe_protocol_version_with_optional_message(self) -> None:
        host = GameJackInHost()
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        backend = AgentBackend(host, game_name="probe-demo", port=0, register_instance=False)
        port = await backend.start()
        try:
            ver = await probe_protocol_version(f"ws://127.0.0.1:{port}")
            self.assertEqual(ver, PROTOCOL_VERSION)
        finally:
            await backend.stop()


class AuthExtensionTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth_required_failed_role_binding_and_restart_exemption(self) -> None:
        clock = _FakeClock(50_000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("seat_a"), ActorSpec("seat_b")])
        host.set_exposed("seat_a", "lobby", ["street.chat"])
        host.set_exposed("seat_b", "lobby", ["street.chat"])

        def verifier(auth: dict[str, Any] | None, role: str, _msg: dict[str, Any]) -> AuthResult:
            if auth is None:
                return AuthResult(ok=False, code="auth_required", schemes=("passport_ed25519",))
            cred = auth["credential"]
            if cred == "gw_valid":
                return AuthResult(ok=True, allowed_roles=("actor",), actors=("seat_a", "seat_b"))
            if cred == "seat_b_only":
                return AuthResult(ok=True, allowed_roles=("actor",), actors=("seat_b",))
            if cred == "observer_public":
                return AuthResult(ok=True, allowed_roles=("spectator",), allow_omniscient=False)
            return AuthResult(ok=False, code="auth_failed")

        backend = AgentBackend(
            host,
            game_name="auth-island",
            port=0,
            require_auth=True,
            auth_schemes=("passport_ed25519",),
            auth_verifier=verifier,
            allow_omniscient_spectators=True,
            auth_clock_ms=clock,
            force_non_loopback_rate_limit=True,
            register_instance=False,
        )
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            # 1. Missing auth -> auth_required with schemes (does NOT trigger rate-limit ban)
            async with GameJackClient(uri) as c:
                for _ in range(6):
                    err = _validate(await c.connect())
                    self.assertEqual(err["code"], "auth_required")
                    self.assertEqual(err["schemes"], ["passport_ed25519"])

            # 2. Unsupported scheme -> auth_required with schemes
            async with GameJackClient(uri) as c:
                err = _validate(await c.connect(auth={"scheme": "unknown", "credential": "x"}))
                self.assertEqual(err["code"], "auth_required")
                self.assertEqual(err["schemes"], ["passport_ed25519"])

            # 3. Authenticated fixed-seat binding binds seat_b directly
            async with GameJackClient(uri) as c_b:
                joined = _validate(
                    await c_b.connect(
                        auth={"scheme": "passport_ed25519", "credential": "seat_b_only"},
                        extensions=["auth"],
                    )
                )
                self.assertEqual(joined["type"], "joined")
                self.assertTrue(joined["capabilities"]["auth"])
                self.assertEqual([a["actor"] for a in joined["actors"]], ["seat_b"])

            # 4. Authenticated gateway with 6 stale restart tokens is EXEMPT from rate-limit ban (TBD-5)
            async with GameJackClient(uri) as gw:
                for i in range(6):
                    err = _validate(
                        await gw.connect(
                            auth={"scheme": "passport_ed25519", "credential": "gw_valid"},
                            tokens=[f"tok_{i:032x}"],
                        )
                    )
                    self.assertEqual(err["code"], "actor_unauthorized")
                    self.assertEqual(err["token_index"], 0)
                # Still NOT banned -> can join seat_a cleanly
                ok_gw = _validate(
                    await gw.connect(auth={"scheme": "passport_ed25519", "credential": "gw_valid"})
                )
                self.assertEqual(ok_gw["type"], "joined")
                self.assertEqual([a["actor"] for a in ok_gw["actors"]], ["seat_a"])

            # 5. Five invalid auth credentials -> 60s block with retry_after_ms
            async with GameJackClient(uri) as bad:
                for idx in range(5):
                    err = _validate(
                        await bad.connect(auth={"scheme": "passport_ed25519", "credential": f"wrong_{idx}"})
                    )
                    self.assertEqual(err["code"], "auth_failed")
                blocked = _validate(
                    await bad.connect(auth={"scheme": "passport_ed25519", "credential": "gw_valid"})
                )
                self.assertEqual(blocked["code"], "auth_failed")
                self.assertGreater(blocked["retry_after_ms"], 0)

                # Advance past 60s ban window -> unblocked
                clock.advance(60_001)
                unblocked = _validate(
                    await bad.connect(
                        role="spectator",
                        auth={"scheme": "passport_ed25519", "credential": "observer_public"},
                        extensions=["spectator", "spectator_omniscient"],
                    )
                )
                self.assertEqual(unblocked["type"], "joined")
                # Unauthorized omniscient request degrades safely to public view
                self.assertEqual(unblocked["spectator_view"]["mode"], "public")
                self.assertFalse(unblocked["capabilities"]["spectator_omniscient"])
        finally:
            await backend.stop()


class ThoughtAndOmniscientTests(unittest.IsolatedAsyncioTestCase):
    async def test_thought_and_delayed_omniscient_anti_cheat_watermark(self) -> None:
        clock = _FakeClock(10_000)
        host = GameJackInHost(
            clock_ms=clock,
            allow_thoughts=True,
            max_thought_length=32,
            omniscient_release_policy="delayed",
            omniscient_delay_ms=5000,
        )
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("ai_1")])
        host.set_exposed("ai_1", "table", ["street.chat"])
        host.emit_spectator_frame({"round": 1, "public_pot": 10}, exposed_name="table")

        def verifier(auth: dict[str, Any] | None, role: str, _msg: dict[str, Any]) -> AuthResult:
            if auth and auth["credential"] == "god_key":
                return AuthResult(ok=True, allowed_roles=("spectator",), allow_omniscient=True)
            return AuthResult(ok=True, allowed_roles=("actor", "spectator"), allow_omniscient=False)

        backend = AgentBackend(
            host,
            game_name="liars-bar",
            port=0,
            allow_omniscient_spectators=True,
            auth_verifier=verifier,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as player, GameJackClient(uri) as god, GameJackClient(uri) as pub:
                jp = _validate(await player.connect(extensions=["thought"]))
                self.assertTrue(jp["capabilities"]["thought"])
                self.assertEqual(jp["limits"]["max_thought_length"], 32)

                jg = _validate(
                    await god.connect(
                        role="spectator",
                        auth={"scheme": "bearer", "credential": "god_key"},
                        extensions=["spectator", "spectator_omniscient"],
                    )
                )
                self.assertEqual(
                    jg["spectator_view"],
                    {"mode": "omniscient", "release_policy": "delayed", "delay_ms": 5000},
                )
                self.assertTrue(jg["capabilities"]["spectator_omniscient"])
                init_g = _validate(await god.recv())
                # Nothing released yet -> initial frame falls back to public frame (no leak)
                self.assertEqual(init_g["actor"], "spectator")

                jpub = _validate(await pub.connect(role="spectator"))
                self.assertEqual(jpub["spectator_view"]["mode"], "public")
                _ = _validate(await pub.recv())

                # Spectator sending thought -> actor_unauthorized without closing
                await pub.thought("I should not be allowed")
                err_pub = _validate(await pub.recv())
                self.assertEqual(err_pub["code"], "actor_unauthorized")

                # Emit omniscient frame with secret cards + player sends thought
                host.emit_omniscient_frame({"hands": {"ai_1": ["Q", "Q", "A"]}}, exposed_name="table")
                await player.thought("诈唬一把，出两张Q", ref_id="r_bluff", seq=1)
                await player.thought("x" * 40)  # Exceeds max_thought_length=32 -> warn
                await asyncio.sleep(0.03)
                host.tick(16)
                await backend.flush_outbound(force_warns=True)

                # Player receives warn for oversized thought (connection stays alive)
                p_warn = _validate(await player.recv())
                self.assertEqual(p_warn["type"], "warn")
                self.assertEqual(p_warn["action"], "thought")
                self.assertEqual(p_warn["code"], "invalid_params")

                # Game can poll recorded valid thought
                polled = host.poll_thoughts()
                self.assertEqual(len(polled), 1)
                self.assertEqual(polled[0].text, "诈唬一把，出两张Q")

                # Anti-cheat watermark: BEFORE 5000ms elapses, god.sync() MUST NOT leak secret hands!
                clock.advance(4000)
                host.tick(16)
                await backend.flush_outbound()
                await god.sync()
                sync_early = _validate(await god.recv())
                self.assertEqual(sync_early["actor"], "spectator")
                self.assertNotIn("hands", sync_early["state"])

                # Advance past 5000ms -> god receives omniscient frame FIRST, then thought_event
                clock.advance(1500)
                host.tick(16)
                await backend.flush_outbound()
                g_frame = _validate(await god.recv())
                g_thought = _validate(await god.recv())
                self.assertEqual(g_frame["type"], "frame")
                self.assertEqual(g_frame["actor"], "spectator_omniscient")
                self.assertEqual(g_frame["state"]["hands"]["ai_1"], ["Q", "Q", "A"])
                self.assertEqual(g_thought["type"], "thought_event")
                self.assertEqual(g_thought["actor"], "ai_1")
                self.assertEqual(g_thought["text"], "诈唬一把，出两张Q")
                self.assertEqual(g_thought["ref_id"], "r_bluff")

                # Now god.sync() returns the released omniscient frame without advancing seq
                await god.sync()
                sync_after = _validate(await god.recv())
                self.assertEqual(sync_after["actor"], "spectator_omniscient")
                self.assertEqual(sync_after["seq"], g_frame["seq"])
        finally:
            await backend.stop()

    async def test_post_match_omniscient_unlock(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock, omniscient_release_policy="post_match")
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("ai_1")])
        host.set_exposed("ai_1", "table", ["street.chat"])
        host.emit_spectator_frame({"round": 1}, exposed_name="table")

        backend = AgentBackend(
            host,
            game_name="werewolf",
            port=0,
            allow_omniscient_spectators=True,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as p1, GameJackClient(uri) as god:
                await p1.connect(extensions=["thought"])
                jg = _validate(await god.connect(role="spectator", extensions=["spectator", "spectator_omniscient"]))
                self.assertEqual(jg["spectator_view"]["release_policy"], "post_match")
                _ = _validate(await god.recv())

                # While locked: omniscient emits are held, public frames still flow to god
                host.emit_omniscient_frame({"wolves": ["ai_1"]}, exposed_name="night")
                await p1.thought("今晚刀3号")
                await asyncio.sleep(0.03)
                host.tick(16)
                await backend.flush_outbound()

                await god.sync()
                locked_sync = _validate(await god.recv())
                self.assertEqual(locked_sync["actor"], "spectator")
                self.assertNotIn("wolves", locked_sync["state"])

                # Match ends -> unlock_omniscient releases final omniscient frame + buffered thought_event
                host.unlock_omniscient()
                await backend.flush_outbound()
                f_end = _validate(await god.recv())
                t_end = _validate(await god.recv())
                self.assertEqual(f_end["actor"], "spectator_omniscient")
                self.assertEqual(f_end["state"]["wolves"], ["ai_1"])
                self.assertEqual(t_end["type"], "thought_event")
                self.assertEqual(t_end["text"], "今晚刀3号")
        finally:
            await backend.stop()


class DynamicActionsAndHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_actor_dynamic_actions_barrier_signal_zeroing_and_reconnect(self) -> None:
        clock = _FakeClock(2000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("a_street"), ActorSpec("b_table")])
        host.set_exposed("a_street", "street", ["street.chat", "street.move"])
        host.set_exposed("b_table", "street", ["street.chat", "street.move"])

        # Invalid replace=True + remove rejected
        with self.assertRaises(ValueError):
            host.update_actor_actions("b_table", upsert=_cartridge_actions(), remove=["street.move"], replace=True)

        backend = AgentBackend(host, game_name="okame-street", port=0, loopback_auth_delay_ms=0, register_instance=False)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as gw:
                joined = _validate(await gw.connect(count=2, extensions=["dynamic_actions"]))
                self.assertTrue(joined["capabilities"]["dynamic_actions"])
                tok_b = gw.tokens["b_table"]

                # Emit stale frame for b_table BEFORE actions_updated -> barrier MUST drop stale frame
                host.tick(16)
                _ = host.poll_actor_events()
                host.emit_frame("b_table", {"stale": True})
                new_seq = host.update_actor_actions("b_table", upsert=_cartridge_actions())
                host.set_exposed("b_table", "cartridge_table", ["street.chat", "card.vote", "card.hold_bet"])
                host.emit_frame("b_table", {"table": "werewolf_1"})
                await backend.flush_outbound()

                # Receive actions_updated FIRST, then post-update frame (stale frame dropped)
                m1 = _validate(await gw.recv())
                m2 = _validate(await gw.recv())
                self.assertEqual(m1["type"], "actions_updated")
                self.assertEqual(m1["actor"], "b_table")
                self.assertIn("card.vote", m1["upsert"])
                self.assertEqual(m2["type"], "frame")
                self.assertEqual(m2["state"], {"table": "werewolf_1"})
                self.assertGreaterEqual(m2["seq"], new_seq)

                # Client per-actor action_defs isolated: a_street does NOT have card.vote, b_table DOES
                self.assertNotIn("card.vote", gw.get_action_defs("a_street"))
                self.assertIn("card.vote", gw.get_action_defs("b_table"))

                # b_table holds card.hold_bet signal -> removing card.hold_bet MUST zero signal & strip exposed
                await gw.signal("card.hold_bet", True, ttl_ms=800, actor="b_table")
                await asyncio.sleep(0.03)
                host.tick(16)
                self.assertTrue(host.get_signal_state("b_table", "card.hold_bet"))

                # b_table executes dynamic strict_seq act
                await gw.act("card.vote", {"target": "p2"}, actor="b_table", state_seq=m2["seq"])
                await asyncio.sleep(0.03)
                host.tick(16)
                acts = host.poll_acts("b_table")
                self.assertEqual(len(acts), 1)
                self.assertEqual(acts[0].action, "card.vote")
                host.emit_ack("b_table", acts[0].req_id, ok=True)
                await backend.flush_outbound()
                ack_vote = _validate(await gw.recv())
                self.assertTrue(ack_vote["ok"])

                # Unload card.hold_bet -> zeroes signal & removes from exposed
                host.update_actor_actions("b_table", remove=["card.hold_bet"])
                self.assertNotIn("card.hold_bet", host.get_exposed("b_table").actions)
                host.emit_frame("b_table", {"table": "werewolf_1", "bet_removed": True})
                await backend.flush_outbound()
                upd_rm = _validate(await gw.recv())
                _ = _validate(await gw.recv())
                self.assertEqual(upd_rm["type"], "actions_updated")
                self.assertEqual(upd_rm["remove"], ["card.hold_bet"])
                self.assertNotIn("card.hold_bet", gw.get_action_defs("b_table"))

                # Reconnect b_table restores its per-actor action_defs in joined.actors[].action_defs
                async with GameJackClient(uri) as re_b:
                    rejoined = _validate(await re_b.connect(token=tok_b, extensions=["dynamic_actions"]))
                    self.assertIn("card.vote", rejoined["actors"][0]["action_defs"])
                    self.assertNotIn("card.hold_bet", rejoined["actors"][0]["action_defs"])
                    self.assertIn("card.vote", re_b.get_action_defs("b_table"))
        finally:
            await backend.stop()

    async def test_handoff_make_before_break_and_anti_ssrf(self) -> None:
        # Anti-SSRF unit checks
        with self.assertRaises(ValueError):
            validate_handoff_target("wss://island-a.example/gj", "ws://127.0.0.1:8765")
        with self.assertRaises(ValueError):
            validate_handoff_target("wss://island-a.example/gj", "wss://127.0.0.1:8765")
        with self.assertRaises(ValueError):
            validate_handoff_target("wss://island-a.example/gj", "wss://192.168.1.10:8765")
        with self.assertRaises(ValueError):
            validate_handoff_target("wss://island-a.example/gj", "ws://island-b.example/gj")
        with self.assertRaises(ValueError):
            validate_handoff_target(
                "wss://island-a.example/gj",
                "wss://evil.example/gj",
                allowed_hosts=("island-b.example",),
            )
        validate_handoff_target(
            "wss://island-a.example/gj",
            "wss://island-b.example/gj",
            allowed_hosts=("island-b.example",),
        )

        # Two live servers: Island A hands off to Island B with ticket auth
        host_a = GameJackInHost()
        host_a.register_actions(_street_actions())
        host_a.declare_actors([ActorSpec("traveler")])
        host_a.set_exposed("traveler", "station", ["street.chat"])

        host_b = GameJackInHost()
        host_b.register_actions(_cartridge_actions())
        host_b.declare_actors([ActorSpec("guest_1")])
        host_b.set_exposed("guest_1", "island_b", ["card.vote"])

        def verify_b(auth: dict[str, Any] | None, role: str, _msg: dict[str, Any]) -> AuthResult:
            if auth and auth.get("scheme") == "handoff_ticket" and auth.get("credential") == "valid_ticket":
                return AuthResult(ok=True, allowed_roles=("actor",))
            return AuthResult(ok=False, code="auth_failed")

        backend_a = AgentBackend(host_a, game_name="island-a", port=0, loopback_auth_delay_ms=0, register_instance=False)
        backend_b = AgentBackend(
            host_b,
            game_name="island-b",
            port=0,
            require_auth=True,
            auth_schemes=("handoff_ticket",),
            auth_verifier=verify_b,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        port_a = await backend_a.start()
        port_b = await backend_b.start()
        uri_a = f"ws://127.0.0.1:{port_a}"
        uri_b = f"ws://127.0.0.1:{port_b}"
        try:
            async with GameJackClient(uri_a, max_handoffs_per_minute=2) as c_a:
                ja = _validate(await c_a.connect(extensions=["handoff"]))
                self.assertTrue(ja["capabilities"]["handoff"])
                await asyncio.sleep(0.03)
                host_a.tick(16)
                _ = host_a.poll_actor_events()

                # 1. Failed handoff (bad ticket) -> Make-Before-Break keeps source connection alive!
                host_a.emit_handoff(
                    "traveler",
                    uri_b,
                    auth={"scheme": "handoff_ticket", "credential": "bad_ticket"},
                    expires_ms=10_000,
                    reason="rail_transfer",
                )
                await backend_a.flush_outbound()
                h_fail = _validate(await c_a.recv())
                self.assertEqual(h_fail["type"], "handoff")
                _, fail_reply = await c_a.follow_handoff(h_fail)
                self.assertEqual(fail_reply["code"], "auth_failed")
                # Source actor is NOT retired and still usable
                self.assertFalse(host_a.is_actor_retired("traveler"))
                await c_a.act("street.chat", {"text": "still on island A"})
                await asyncio.sleep(0.03)
                host_a.tick(16)
                acts_a = host_a.poll_acts("traveler")
                self.assertEqual(len(acts_a), 1)
                host_a.emit_ack("traveler", acts_a[0].req_id, ok=True)
                await backend_a.flush_outbound()
                self.assertTrue((await c_a.recv())["ok"])

                # 2. Successful handoff -> joins Island B first, then leaves & retires Island A
                host_a.emit_handoff(
                    "traveler",
                    uri_b,
                    auth={"scheme": "handoff_ticket", "credential": "valid_ticket"},
                    expires_ms=30_000,
                    reason="rail_transfer",
                )
                await backend_a.flush_outbound()
                h_ok = _validate(await c_a.recv())
                c_b, ok_reply = await c_a.follow_handoff(h_ok)
                try:
                    _validate(ok_reply)
                    self.assertEqual(ok_reply["type"], "joined")
                    self.assertEqual(ok_reply["game"]["name"], "island-b")
                    await asyncio.sleep(0.03)
                    host_a.tick(16)
                    self.assertTrue(host_a.is_actor_retired("traveler"))

                    # 3. Redirect loop guard after exceeding max_handoffs_per_minute
                    c_b._handoff_timestamps = [c_b._handoff_timestamps[-1], c_b._handoff_timestamps[-1]]
                    with self.assertRaises(RuntimeError):
                        await c_b.follow_handoff(
                            {"type": "handoff", "actor": "guest_1", "target_uri": uri_a}
                        )
                finally:
                    await c_b.close()
        finally:
            await backend_a.stop()
            await backend_b.stop()


if __name__ == "__main__":
    unittest.main()
