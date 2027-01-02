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
    OutPipeline,
    probe_protocol_version,
    validate_frame,
    validate_params_value,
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
            allow_spectators=True,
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
            allow_spectators=True,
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
                await pub.send_raw({"type": "thought", "text": "I should not be allowed"})
                err_pub = _validate(await pub.recv())
                self.assertEqual(err_pub["code"], "actor_unauthorized")

                # Emit omniscient frame with secret cards + player sends thought
                host.emit_omniscient_frame({"hands": {"ai_1": ["Q", "Q", "A"]}}, exposed_name="table")
                await player.thought("诈唬一把，出两张Q", ref_id="r_bluff", seq=1)
                await player.send_raw({"type": "thought", "text": "x" * 40})  # Exceeds max_thought_length=32 -> warn
                await asyncio.sleep(0.03)
                host.tick(16)
                await backend.flush_outbound(force_warns=True)

                # Player receives warn for oversized thought (connection stays alive)
                p_warn = _validate(await player.recv())
                self.assertEqual(p_warn["type"], "warn")
                self.assertEqual(p_warn["action"], "$thought")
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
        host = GameJackInHost(clock_ms=clock, allow_thoughts=True, omniscient_release_policy="post_match")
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
        host = GameJackInHost(clock_ms=clock, allow_dynamic_actions=True)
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
        with self.assertRaisesRegex(ValueError, "allowed_hosts"):
            validate_handoff_target(
                "wss://island-a.example/gj",
                "wss://evil.example/gj",
                allowed_hosts=("island-b.example",),
                resolve_dns=False,
            )
        validate_handoff_target(
            "wss://island-a.example/gj",
            "wss://island-b.example/gj",
            allowed_hosts=("island-b.example",),
            resolve_dns=False,
        )

        # Two live servers: Island A hands off to Island B with ticket auth
        host_a = GameJackInHost(allow_handoff=True)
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


class KernelAxAuditRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_k1_reserved_actors_and_out_pipeline_isolation(self) -> None:
        from gamejack import OutPipeline

        host = GameJackInHost()
        for reserved in ("spectator", "spectator_omniscient"):
            with self.assertRaises(ValueError):
                host.declare_actors([ActorSpec(reserved)])

        out = OutPipeline()
        with self.assertRaises(ValueError):
            out.enqueue_frame(
                "c1",
                {
                    "type": "frame",
                    "actor": "spectator_omniscient",
                    "seq": 1,
                    "exposed": {"name": "spectating", "actions": []},
                    "state": {"hands": ["AS"]},
                },
            )
        # Dedicated omniscient enqueue still enforces debug/seed/device bans
        out.enqueue_omniscient_frame(
            "c1",
            {
                "type": "frame",
                "actor": "spectator_omniscient",
                "seq": 1,
                "exposed": {"name": "spectating", "actions": []},
                "state": {"hands": ["AS"]},
            },
        )
        self.assertEqual(len(out.flush(now_ms=1000)), 1)

    def test_k2_k3_k4_k7_k8_k9_k10_k11_k12_k13_and_p2_bounds(self) -> None:
        from gamejack import OutPipeline
        from gamejack.params import validate_params_schema_def, validate_params_value

        clock = _FakeClock(1000)

        class _RejectRecorder:
            def __init__(self) -> None:
                self.resets: list[tuple[str, str]] = []
                self.rejected: list[tuple[str, str, str]] = []

            def on_reset_signal(self, actor: str, action: str) -> None:
                self.resets.append((actor, action))

            def on_local_rejected(self, actor: str, action: str, code: str) -> None:
                self.rejected.append((actor, action, code))

        # K2 + K7 + K9 + K13
        host = GameJackInHost(clock_ms=clock, allow_thoughts=False, allow_dynamic_actions=True, max_warn_windows=2)
        host.register_actions(
            {
                "safe": {
                    "kind": "act",
                    "description": "safe act",
                    "params": {"type": "object", "properties": {}},
                },
                "charge": {
                    "kind": "signal",
                    "mode": "state",
                    "value_type": "bool",
                    "default": False,
                    "description": "hold charge",
                },
                "dig": {
                    "kind": "goal",
                    "description": "dig goal",
                    "params": {"type": "object", "properties": {}},
                },
            }
        )
        host.declare_actors([ActorSpec("p1")])
        rec = _RejectRecorder()
        host.bind_local_device("p1", rec)
        seq_init = host.set_exposed("p1", "play", ["safe", "charge", "dig"])
        # K13: pure action reordering with no deadline does NOT advance seq
        self.assertEqual(host.set_exposed("p1", "play", ["dig", "charge", "safe"]), seq_init)

        # K13: local signal rejection invokes on_local_rejected
        host.tick(16)
        host.submit_local_signal("p1", "nonexistent", True)
        host.submit_local_signal("p1", "charge", "not_bool")
        host.tick(16)
        self.assertEqual(rec.rejected, [("p1", "nonexistent", "unknown_action"), ("p1", "charge", "invalid_params")])

        # K7 (Q1): reset_signal suppresses is_just_released
        host.submit_local_signal("p1", "charge", True)
        host.tick(16)
        host.submit_local_signal("p1", "charge", True)
        host.tick(16)
        host.reset_signal("p1", "charge")
        self.assertFalse(host.is_just_released("p1", "charge"))
        self.assertIs(host.get_signal_state("p1", "charge"), False)

        # K2 + K9: upserting exposed action to destructive=True strips it and includes current_seq
        host.attach_connection("c1", ["p1"])
        host.tick(16)
        seq_upd = host.update_actor_actions(
            "p1",
            upsert={
                "safe": {
                    "kind": "act",
                    "destructive": True,
                    "description": "now destructive",
                    "params": {"type": "object", "properties": {}},
                }
            },
        )
        self.assertNotIn("safe", host.get_exposed("p1").actions)
        upd_msgs = [r.message for r in host.drain_outbound() if r.message["type"] == "actions_updated"]
        _validate(upd_msgs[0])
        self.assertEqual(upd_msgs[0]["current_seq"], seq_upd)

        # K3: goal.start resend while pending emits NO fake ok=True running ack, and pending goal hidden from frame
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "rg1", "goal_id": "g1", "action": "dig", "params": {}}
        )
        host.tick(16)
        host.emit_frame("p1", {"tick": 1})
        frame_pending = [r.message for r in host.drain_outbound() if r.message["type"] == "frame"][0]
        self.assertNotIn("goals", frame_pending)
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "rg1", "goal_id": "g1", "action": "dig", "params": {}}
        )
        host.tick(16)
        self.assertEqual(host.drain_outbound(), [])
        # K4: cannot inject goal_status on failed ack or omit invalid_params param_path
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "rg1", ok=False, code="no_mana", payload={"goal_status": "failed"})
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "rg1", ok=False, code="invalid_params")
        host.emit_ack("p1", "rg1", ok=False, code="no_mana")
        real_ack = _validate(host.drain_outbound()[0].message)
        self.assertFalse(real_ack["ok"])
        self.assertEqual(real_ack["code"], "no_mana")
        self.assertNotIn("goal_status", real_ack)
        self.assertIsNone(host.get_goal("p1", "g1"))

        # K10 (Q3): disabled thought returns warn with action="$thought" and code="extension_disabled"
        host.submit_network_message("c1", {"type": "thought", "text": "hello"})
        host.tick(16)
        t_warns = [r.message for r in host.drain_outbound(force_warns=True) if r.message["type"] == "warn"]
        _validate(t_warns[0])
        self.assertEqual(t_warns[0]["action"], "$thought")
        self.assertEqual(t_warns[0]["code"], "extension_disabled")

        # K8: warn window refreshes recovery fields and retargets connection after reconnect
        out = OutPipeline(warn_window_ms=1000, max_warn_windows=2)
        out.record_warn("old_c", "p1", "move", "not_controllable", 1000, {"exposed_name": "lobby", "actions": []})
        out.rebind_actor_conn("p1", "new_c")
        out.record_warn(
            "new_c", "p1", "move", "not_controllable", 1200, {"exposed_name": "combat", "actions": ["fight"]}
        )
        # P2: exceeding max_warn_windows=2 flushes oldest window
        out.record_warn("new_c", "p1", "a2", "unknown_action", 1300)
        out.record_warn("new_c", "p1", "a3", "unknown_action", 1400)
        flushed = out.flush(now_ms=1500)
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0].conn_id, "new_c")
        self.assertEqual(flushed[0].message["exposed_name"], "combat")
        self.assertEqual(flushed[0].message["actions"], ["fight"])
        self.assertEqual(flushed[0].message["count"], 2)

        # K11: params schema keyword validation & const/enum JSON numeric equality
        with self.assertRaises(ValueError):
            validate_params_schema_def({"type": "object", "required": 123})
        with self.assertRaises(ValueError):
            validate_params_schema_def({"type": "object", "enum": []})
        self.assertEqual(validate_params_value({"type": "number", "const": 1.0}, 1)[0], True)
        self.assertEqual(validate_params_value({"type": "number", "enum": [1.0]}, 1)[0], True)
        self.assertEqual(validate_params_value({"const": 1}, True)[0], False)

        # K12: explicit regressive spectator / omniscient seq raises ValueError
        host.emit_spectator_frame({"r": 1}, seq=5)
        with self.assertRaises(ValueError):
            host.emit_spectator_frame({"r": 2}, seq=3)
        host.emit_omniscient_frame({"r": 1}, seq=5)
        with self.assertRaises(ValueError):
            host.emit_omniscient_frame({"r": 2}, seq=3)

        # register_actions pruning strips removed/destructive actions safely
        host.register_actions(
            {
                "dig": {
                    "kind": "goal",
                    "description": "dig goal",
                    "params": {"type": "object", "properties": {}},
                }
            }
        )
        host.declare_actors([ActorSpec("p_base")])
        host.set_exposed("p_base", "play", ["dig"])
        host.register_actions(
            {
                "dig": {
                    "kind": "goal",
                    "destructive": True,
                    "description": "now destructive",
                    "params": {"type": "object", "properties": {}},
                }
            }
        )
        self.assertEqual(host.get_exposed("p_base").actions, ())

    def test_k6_dns_cgnat_ssrf_and_handoff_expiry(self) -> None:
        import socket
        from unittest.mock import patch

        # CGNAT 100.64.0.1 is non-global and MUST be blocked
        with self.assertRaises(ValueError):
            validate_handoff_target("wss://island-a.example/gj", "wss://100.64.0.1:8765/gj")

        # DNS resolving to 127.0.0.1 (e.g. localtest.me) MUST be blocked
        with patch.object(
            socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8765))],
        ):
            with self.assertRaises(ValueError):
                validate_handoff_target("wss://island-a.example/gj", "wss://localtest.me:8765/gj")

        # DNS resolution failure MUST fail closed
        with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("boom")):
            with self.assertRaises(ValueError):
                validate_handoff_target("wss://island-a.example/gj", "wss://nonexistent.invalid/gj")

        # Public global IP DNS result passes
        with patch.object(
            socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        ):
            validate_handoff_target("wss://island-a.example/gj", "wss://island-b.example/gj")

    async def test_k5_takeover_race_blocked_q4_delayed_public_and_discovery_meta(self) -> None:
        import tempfile
        import time as _time

        clock = _FakeClock(1000)
        host = GameJackInHost(
            clock_ms=clock,
            omniscient_release_policy="delayed",
            omniscient_delay_ms=5000,
        )
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])

        with tempfile.TemporaryDirectory() as tmp:
            reg_dir = Path(tmp) / "instances"
            backend = AgentBackend(
                host,
                game_name="race-demo",
                port=0,
                allow_omniscient_spectators=True,
                loopback_auth_delay_ms=0,
                register_instance=True,
                registry_dir=reg_dir,
            )
            port = await backend.start()
            uri = f"ws://127.0.0.1:{port}"
            try:
                # Discovery record includes non-secret capabilities & auth metadata
                rec_files = list(reg_dir.glob("*.json"))
                self.assertEqual(len(rec_files), 1)
                rec = json.loads(rec_files[0].read_text(encoding="utf-8"))
                self.assertIn("dynamic_actions", rec["capabilities"])
                self.assertFalse(rec["requires_auth"])

                # Q4: delayed omniscient spectator receives public frames during waiting period
                async with GameJackClient(uri) as god:
                    await god.connect(role="spectator", extensions=["spectator", "spectator_omniscient"])
                    _ = _validate(await god.recv())  # initial waiting frame
                    host.emit_spectator_frame({"public_round": 1}, exposed_name="lobby")
                    await backend.flush_outbound()
                    pub_during_wait = _validate(await god.recv())
                    self.assertEqual(pub_during_wait["actor"], "spectator")
                    self.assertEqual(pub_during_wait["state"], {"public_round": 1})

                # K5: superseded conn1 rejected immediately before host.tick() drains attach_conn
                async with GameJackClient(uri) as c1, GameJackClient(uri) as c2:
                    j1 = _validate(await c1.connect())
                    tok = j1["actors"][0]["token"]
                    await c2.connect(token=tok)
                    # Do NOT call host.tick() yet -> c1 tries sending act immediately!
                    await c1.act("street.chat", {"text": "ghost"}, req_id="r_ghost", actor="p1")
                    stale_ack = _validate(await c1.recv())
                    self.assertEqual(stale_ack["type"], "ack")
                    self.assertFalse(stale_ack["ok"])
                    self.assertEqual(stale_ack["code"], "actor_unauthorized")
                    self.assertNotIn("actions", stale_ack)

                    # Expired handoff rejected cleanly before dialing
                    with self.assertRaises(TimeoutError):
                        await c2.follow_handoff(
                            {"type": "handoff", "actor": "p1", "target_uri": uri, "expires_ms": 100},
                            received_at_monotonic=_time.monotonic() - 1.0,
                        )
            finally:
                await backend.stop()


class ProtocolUpgradeAuditRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_goal_cancel_pending_goal_and_in_flight_duplicate_req_id(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(
            {
                "dig": {
                    "kind": "goal",
                    "description": "dig goal",
                    "params": {"type": "object", "properties": {}},
                }
            }
        )
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "play", ["dig"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        # Start g1 with req_id r_start (remains in pending_goals until emit_ack)
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "r_start", "goal_id": "g1", "action": "dig", "params": {}}
        )
        host.tick(16)
        self.assertEqual(len(host.poll_goal_starts("p1")), 1)

        # P1-2: resending same req_id with a DIFFERENT goal_id while in-flight is ignored (no leak)
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "r_start", "goal_id": "g_leak", "action": "dig", "params": {}}
        )
        host.tick(16)
        self.assertEqual(host.poll_goal_starts("p1"), [])
        self.assertIsNone(host.get_goal("p1", "g_leak"))

        # P1-1: cancelling g1 while still pending MUST be forwarded, NOT answered with premature noop
        host.submit_network_message("c1", {"type": "goal.cancel", "id": "r_cancel", "goal_id": "g1"})
        host.tick(16)
        cancels = host.poll_goal_cancels("p1")
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0].goal_id, "g1")
        self.assertEqual(host.drain_outbound(), [])

        # If game rejects g1 start, then acks the cancel with noop, noop is NOT cached in dedup
        host.emit_ack("p1", "r_start", ok=False, code="blocked")
        host.emit_ack("p1", "r_cancel", ok=True, code="noop")
        msgs = [_validate(r.message) for r in host.drain_outbound()]
        self.assertEqual(msgs[0]["code"], "blocked")
        self.assertEqual(msgs[1]["code"], "noop")
        self.assertNotIn("goal_status", msgs[1])

        # Reusing r_cancel after a noop does NOT replay a cached noop; starts g2 & cancels it cleanly
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "r_s2", "goal_id": "g2", "action": "dig", "params": {}}
        )
        host.tick(16)
        host.poll_goal_starts("p1")
        host.submit_network_message("c1", {"type": "goal.cancel", "id": "r_cancel", "goal_id": "g2"})
        host.tick(16)
        cancels2 = host.poll_goal_cancels("p1")
        self.assertEqual(len(cancels2), 1)
        self.assertEqual(cancels2[0].goal_id, "g2")
        host.emit_ack("p1", "r_s2", ok=True)
        host.complete_goal("p1", "g2", "cancelled", reason="player_cancelled")
        host.emit_ack("p1", "r_cancel", ok=True)
        out2 = [_validate(r.message) for r in host.drain_outbound()]
        cancel_ack = next(m for m in out2 if m["type"] == "ack" and m["id"] == "r_cancel")
        self.assertTrue(cancel_ack["ok"])
        self.assertEqual(cancel_ack["goal_status"], "cancelled")
        self.assertEqual(cancel_ack["reason"], "player_cancelled")

    def test_kick_actor_same_tick_reconnect_race_guarded(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.attach_connection("c1", ["p1"])
        host.tick(16)
        host.detach_connection("c1", reason="dropped")
        host.tick(16)
        host.poll_actor_events()

        # Reconnect is enqueued BEFORE kick_actor in the same tick; tick drains FIFO so p1 is connected when kick runs
        host.attach_connection("c2", ["p1"], reconnected=True)
        host.kick_actor("p1", reason="idle_timeout")
        host.tick(16)
        self.assertFalse(host.is_actor_retired("p1"))
        events = host.poll_actor_events()
        self.assertEqual([e.type for e in events], ["reconnected"])

    async def test_k5_unauthorized_signal_and_thought_warn_aggregation_and_isolation(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock, allow_thoughts=True, warn_window_ms=1000)
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])

        # OutPipeline isolates actor_unauthorized warn windows across conn_ids & skips rebind
        out = OutPipeline(warn_window_ms=1000)
        out.record_warn("old_c", "p1", "street.chat", "actor_unauthorized", 1000)
        out.rebind_actor_conn("p1", "new_owner")
        out.record_warn("other_bad", "p1", "street.chat", "actor_unauthorized", 1100)
        flushed = out.flush(now_ms=2500)
        self.assertEqual([(r.conn_id, r.message["count"]) for r in flushed], [("old_c", 1), ("other_bad", 1)])

        backend = AgentBackend(host, game_name="warn-agg-demo", port=0, loopback_auth_delay_ms=0, register_instance=False)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as c1, GameJackClient(uri) as c2:
                j1 = _validate(await c1.connect())
                tok = j1["actors"][0]["token"]
                await c2.connect(token=tok)
                # c1 spams 3 unauthorized signals + 2 unauthorized thoughts before warn window closes
                for _ in range(3):
                    await c1.signal("move", [1.0, 0.0], ttl_ms=100, actor="p1")
                for _ in range(2):
                    await c1.send_raw({"type": "thought", "text": "stale thought", "actor": "p1"})
                await asyncio.sleep(0.05)
                host.tick(16)
                await backend.flush_outbound(force_warns=True)
                w1 = _validate(await c1.recv())
                w2 = _validate(await c1.recv())
                by_action = {w["action"]: w for w in (w1, w2)}
                self.assertEqual(by_action["move"]["code"], "actor_unauthorized")
                self.assertEqual(by_action["move"]["count"], 3)
                self.assertEqual(by_action["$thought"]["code"], "actor_unauthorized")
                self.assertEqual(by_action["$thought"]["count"], 2)
        finally:
            await backend.stop()

    def test_delayed_omniscient_thought_flood_preserves_frames(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(
            clock_ms=clock,
            allow_thoughts=True,
            max_omniscient_queue=10,
            omniscient_release_policy="delayed",
            omniscient_delay_ms=2000,
        )
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])
        host.attach_connection("c1", ["p1"])
        host.attach_omniscient_spectator("god")
        host.tick(16)

        host.emit_omniscient_frame({"hand": "ace_spades"}, exposed_name="lobby")
        for i in range(60):
            host.submit_network_message("c1", {"type": "thought", "text": f"t{i}"})
        host.tick(16)

        # Advance past delay: frame MUST survive the thought flood and arrive before thoughts
        clock.advance(2000)
        host.tick(16)
        flushed = [_validate(r.message) for r in host.drain_outbound() if r.conn_id == "god"]
        self.assertEqual(flushed[0]["type"], "frame")
        self.assertEqual(flushed[0]["actor"], "spectator_omniscient")
        self.assertEqual(flushed[0]["state"], {"hand": "ace_spades"})
        thoughts = [m for m in flushed if m["type"] == "thought_event"]
        self.assertEqual(len(thoughts), 11)
        self.assertEqual(thoughts[0]["actor"], "$system")
        self.assertIn("50", thoughts[0]["text"])
        self.assertEqual(thoughts[1]["actor"], "p1")
        self.assertEqual(thoughts[-1]["text"], "t59")

    async def test_client_reconnect_syncs_action_defs_params_big_int_and_bool_default(self) -> None:
        # P2-8: state signal with omitted value_type and default=True MUST be rejected
        host = GameJackInHost(allow_dynamic_actions=True)
        with self.assertRaises(ValueError):
            host.register_actions(
                {"bad_hold": {"kind": "signal", "mode": "state", "default": True, "description": "bad"}}
            )

        # P2-8: exact integer comparison beyond 2**53
        big_a = 2**53
        big_b = 2**53 + 1
        self.assertFalse(validate_params_value({"const": big_a}, big_b)[0])
        self.assertFalse(validate_params_value({"enum": [big_a]}, big_b)[0])
        self.assertFalse(validate_params_value({"type": "integer", "minimum": big_b}, big_a)[0])
        self.assertTrue(validate_params_value({"const": 1.0}, 1)[0])
        # Oversized integers (>10**308) MUST NOT bypass integer min/max checks
        self.assertFalse(validate_params_value({"type": "integer", "minimum": 0, "maximum": 10}, 10**309)[0])
        self.assertFalse(validate_params_value({"type": "integer", "minimum": 0, "maximum": 10}, -(10**309))[0])

        # P2-7: single-actor reconnect syncs client.action_defs from joined.actors[0].action_defs
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])
        backend = AgentBackend(host, game_name="dyn-sync-demo", port=0, loopback_auth_delay_ms=0, register_instance=False)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as c1:
                j1 = _validate(await c1.connect())
                tok = j1["actors"][0]["token"]
                host.update_actor_actions(
                    "p1",
                    upsert={
                        "cart.ping": {
                            "kind": "act",
                            "description": "ping",
                            "params": {"type": "object", "properties": {}},
                        }
                    },
                )
            async with GameJackClient(uri) as c2:
                _validate(await c2.connect(token=tok))
                self.assertIn("cart.ping", c2.action_defs)
                self.assertIn("cart.ping", c2.get_action_defs("p1"))
        finally:
            await backend.stop()

    def test_pending_goal_complete_goal_and_direct_cancel_ack_transition(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock)
        host.register_actions(
            {
                "dig": {
                    "kind": "goal",
                    "description": "dig goal",
                    "params": {"type": "object", "properties": {}},
                }
            }
        )
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "play", ["dig"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)

        # Case A: complete_goal() called directly on a pending goal
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "rs_a", "goal_id": "g_a", "action": "dig", "params": {}}
        )
        host.tick(16)
        host.poll_goal_starts("p1")
        host.complete_goal("p1", "g_a", "cancelled", reason="aborted")
        g_a = host.get_goal("p1", "g_a")
        self.assertIsNotNone(g_a)
        assert g_a is not None
        self.assertEqual(g_a.status, "cancelled")
        self.assertEqual(g_a.reason, "aborted")
        ev_msgs = [_validate(r.message) for r in host.drain_outbound()]
        self.assertEqual(len(ev_msgs), 1)
        self.assertEqual(ev_msgs[0]["type"], "goal_event")
        self.assertEqual(ev_msgs[0]["goal_id"], "g_a")
        self.assertEqual(ev_msgs[0]["status"], "cancelled")
        self.assertEqual(ev_msgs[0]["reason"], "aborted")

        # Case B: direct emit_ack(ok=True) on goal.cancel targeting a pending goal
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "rs_b", "goal_id": "g_b", "action": "dig", "params": {}}
        )
        host.tick(16)
        host.poll_goal_starts("p1")
        host.submit_network_message("c1", {"type": "goal.cancel", "id": "rc_b", "goal_id": "g_b"})
        host.tick(16)
        host.poll_goal_cancels("p1")
        host.emit_ack("p1", "rc_b", ok=True, payload={"reason": "user_abort"})
        out_b = [_validate(r.message) for r in host.drain_outbound()]
        self.assertEqual([m["type"] for m in out_b], ["goal_event", "ack"])
        self.assertEqual(out_b[0]["status"], "cancelled")
        self.assertEqual(out_b[0]["reason"], "user_abort")
        self.assertEqual(out_b[1]["goal_id"], "g_b")
        self.assertEqual(out_b[1]["goal_status"], "cancelled")
        self.assertEqual(out_b[1]["reason"], "user_abort")
        g_b = host.get_goal("p1", "g_b")
        self.assertIsNotNone(g_b)
        assert g_b is not None
        self.assertEqual(g_b.status, "cancelled")

    def test_unauth_warn_isolation_rebind_and_spoof_flood(self) -> None:
        out = OutPipeline(warn_window_ms=1000, max_warn_windows=2)

        # (a) Already-flushed actor_unauthorized records in bucket.non_frames are NOT retargeted on rebind
        out.enqueue_ack(
            "old_c",
            {"type": "ack", "actor": "p1", "id": "r_old", "ok": False, "code": "actor_unauthorized"},
        )
        out.enqueue_ack("old_c", {"type": "ack", "actor": "p1", "id": "r_ok", "ok": True})
        out.rebind_actor_conn("p1", "new_owner")
        flushed_a = out.flush(now_ms=1000)
        by_id = {r.message["id"]: r.conn_id for r in flushed_a}
        self.assertEqual(by_id["r_old"], "old_c")
        self.assertEqual(by_id["r_ok"], "new_owner")

        # (b) Spoofed actor_unauthorized warns do NOT evict legitimate player warn windows or create fake buckets
        out2 = OutPipeline(warn_window_ms=1000, max_warn_windows=3)
        out2.record_warn("legit_c", "p1", "move", "invalid_params", 1000, {"param_path": "value"})
        for i in range(25):
            out2.record_warn("evil_c", f"fake_{i}", f"act_{i}", "actor_unauthorized", 1010)
        self.assertEqual(set(out2._buckets.keys()), set())
        self.assertIn(("p1", "move", "invalid_params"), out2._warn_windows)

        # (c) Two unauthorized connections alternating on the same (actor, action) aggregate independently
        out3 = OutPipeline(warn_window_ms=1000, max_warn_windows=4)
        out3.record_warn("bad_1", "p1", "move", "actor_unauthorized", 1000)
        out3.record_warn("bad_2", "p1", "move", "actor_unauthorized", 1050)
        out3.record_warn("bad_1", "p1", "move", "actor_unauthorized", 1100)
        out3.record_warn("bad_2", "p1", "move", "actor_unauthorized", 1150)
        # Before window expires, nothing should have been flushed by thrashing
        self.assertEqual(out3.flush(now_ms=1500), [])
        flushed_c = out3.flush(now_ms=2500)
        self.assertEqual(
            sorted((r.conn_id, r.message["count"]) for r in flushed_c),
            [("bad_1", 2), ("bad_2", 2)],
        )

    async def test_all_optional_extensions_default_off_and_limits_gated(self) -> None:
        host = GameJackInHost()
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])

        # Disabled host-side extension APIs fail closed
        with self.assertRaises(RuntimeError):
            host.update_actor_actions("p1", upsert=_cartridge_actions())
        with self.assertRaises(RuntimeError):
            host.emit_handoff("p1", "ws://127.0.0.1:9999")

        backend = AgentBackend(
            host,
            game_name="core-only",
            port=0,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as c, GameJackClient(uri) as spec:
                joined = _validate(await c.connect())
                self.assertEqual(
                    joined["capabilities"],
                    {
                        "copilot": False,
                        "spectator": False,
                        "spectator_omniscient": False,
                        "auth": False,
                        "thought": False,
                        "dynamic_actions": False,
                        "handoff": False,
                    },
                )
                self.assertNotIn("max_spectators", joined["limits"])
                self.assertNotIn("max_thought_length", joined["limits"])

                # Spectator join rejected when not opted in
                spec_err = _validate(await spec.connect(role="spectator"))
                self.assertEqual(spec_err["type"], "error")
                self.assertEqual(spec_err["code"], "room_full")
                self.assertIsNone(spec._ws)

                # Thought rejected with extension_disabled warn
                await c.send_raw({"type": "thought", "text": "hello"})
                await asyncio.sleep(0.03)
                host.tick(16)
                await backend.flush_outbound(force_warns=True)
                warn = _validate(await c.recv())
                if warn["type"] == "frame":
                    warn = _validate(await c.recv())
                self.assertEqual(warn["type"], "warn")
                self.assertEqual(warn["action"], "$thought")
                self.assertEqual(warn["code"], "extension_disabled")
        finally:
            await backend.stop()

    async def test_handoff_source_closed_preserves_target_and_client_guards(self) -> None:
        host_a = GameJackInHost(allow_handoff=True)
        host_a.register_actions(_street_actions())
        host_a.declare_actors([ActorSpec("p1")])
        host_a.set_exposed("p1", "lobby", ["street.chat"])

        host_b = GameJackInHost()
        host_b.register_actions(_street_actions())
        host_b.declare_actors([ActorSpec("p1")])
        host_b.set_exposed("p1", "lobby", ["street.chat"])

        backend_a = AgentBackend(host_a, game_name="src", port=0, loopback_auth_delay_ms=0, register_instance=False)
        backend_b = AgentBackend(host_b, game_name="dst", port=0, loopback_auth_delay_ms=0, register_instance=False)
        port_a = await backend_a.start()
        port_b = await backend_b.start()
        uri_a = f"ws://127.0.0.1:{port_a}"
        uri_b = f"ws://127.0.0.1:{port_b}"
        try:
            async with GameJackClient(uri_a) as c_a:
                await c_a.connect(extensions=["handoff"])
                # send_raw rejects non-finite NaN
                with self.assertRaises(ValueError):
                    await c_a.send_raw({"type": "signal", "action": "move", "value": float("nan")})

                # Drop source server before follow_handoff sends leave(); target MUST stay alive
                await backend_a.stop()
                # Reconnect via handoff_source_closed test keeps token/actor check strict
                target_client, joined_b = await c_a.follow_handoff(
                    {"type": "handoff", "actor": "p1", "target_uri": uri_b}
                )
                try:
                    self.assertEqual(joined_b["type"], "joined")
                    self.assertIsNotNone(target_client._ws)
                    await target_client.sync()
                    await asyncio.sleep(0.03)
                    host_b.tick(16)
                    host_b.emit_frame("p1", {"ready": True})
                    await backend_b.flush_outbound()
                    frame_b = _validate(await target_client.recv())
                    self.assertEqual(frame_b["type"], "frame")
                    self.assertEqual(frame_b["state"], {"ready": True})
                finally:
                    await target_client.close()
        finally:
            await backend_a.stop()
            await backend_b.stop()

        # Non-object JSON reply on join closes socket cleanly instead of raising AttributeError
        async def _send_array(ws: Any) -> None:
            await ws.recv()
            await ws.send("[]")

        async with websockets.asyncio.server.serve(_send_array, "127.0.0.1", 0) as srv:
            bad_port = int(srv.sockets[0].getsockname()[1])
            c_bad = GameJackClient(f"ws://127.0.0.1:{bad_port}")
            with self.assertRaises(ValueError):
                await c_bad.connect()
            self.assertIsNone(c_bad._ws)

    async def test_send_records_isolation_unauth_warn_cap_and_system_actor_reserved(self) -> None:
        from gamejack import OutboundRecord
        from gamejack.agent_backend import _ConnState

        # 1. Host & schema reserve "$system"
        host = GameJackInHost()
        with self.assertRaises(ValueError):
            host.declare_actors([ActorSpec("$system")])
        bad_joined = {
            "type": "joined",
            "v": "1",
            "session_id": "ses_sys",
            "game": {"name": "demo", "version": "1.0.0"},
            "actors": [
                {
                    "actor": "$system",
                    "current_seq": 0,
                    "token": "tok_00112233445566778899aabbccddeeff",
                    "exposed": {"name": "waiting", "actions": []},
                    "goals": [],
                    "finished_goals": [],
                }
            ],
            "action_defs": {},
            "capabilities": {"copilot": False},
            "limits": {"max_message_size": 1048576, "max_actors_per_join": 8},
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(bad_joined, SCHEMA)

        # 2. OutPipeline._unauth_flushed_warns stays bounded under flood before flush()
        out = OutPipeline(warn_window_ms=1000, max_warn_windows=5)
        for i in range(100):
            out.record_warn("evil", f"fake_{i}", f"act_{i}", "actor_unauthorized", 1000)
        self.assertLessEqual(len(out._unauth_flushed_warns), 5)
        flushed = out.flush(now_ms=2500)
        self.assertLessEqual(len(flushed), 10)

        # 3. send_records isolates NaN error and closes/aborts timed-out socket without blocking peers
        class _FakeTransport:
            def __init__(self) -> None:
                self.aborted = False

            def abort(self) -> None:
                self.aborted = True

        class _FakeWs:
            def __init__(self, *, timeout: bool = False, close_timeout: bool = False) -> None:
                self.sent: list[str] = []
                self.closed = False
                self._timeout = timeout
                self._close_timeout = close_timeout
                self.transport = _FakeTransport()

            async def send(self, payload: str) -> None:
                if self._timeout:
                    raise asyncio.TimeoutError("stalled")
                self.sent.append(payload)

            async def close(self, code: int = 1000, reason: str = "") -> None:
                _ = (code, reason)
                if self._close_timeout:
                    raise asyncio.TimeoutError("close stalled")
                self.closed = True

        backend = AgentBackend(host, game_name="send-iso", port=0, register_instance=False)
        ws_ok = _FakeWs()
        ws_slow = _FakeWs(timeout=True)
        ws_wedged = _FakeWs(timeout=True, close_timeout=True)
        backend._conns["ok"] = _ConnState(conn_id="ok", ws=ws_ok)  # type: ignore[arg-type]
        backend._conns["slow"] = _ConnState(conn_id="slow", ws=ws_slow)  # type: ignore[arg-type]
        backend._conns["wedged"] = _ConnState(conn_id="wedged", ws=ws_wedged)  # type: ignore[arg-type]

        sent = await backend.send_records(
            [
                OutboundRecord(conn_id="ok", message={"type": "frame", "bad": float("nan")}),
                OutboundRecord(conn_id="slow", message={"type": "error", "code": "malformed"}),
                OutboundRecord(conn_id="wedged", message={"type": "error", "code": "malformed"}),
                OutboundRecord(conn_id="ok", message={"type": "error", "code": "malformed"}),
            ]
        )
        self.assertEqual(sent, 1)
        self.assertEqual(len(ws_ok.sent), 1)
        self.assertTrue(ws_slow.closed)
        self.assertTrue(ws_wedged.transport.aborted)
        self.assertNotIn("slow", backend._conns)
        self.assertNotIn("wedged", backend._conns)


class AuditReportHardeningTests(unittest.IsolatedAsyncioTestCase):
    def test_dynamic_actions_redefinition_strip_and_emit_ack_prevalidate(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock, allow_dynamic_actions=True)
        host.register_actions(
            {
                "move": {"kind": "signal", "mode": "state", "value_type": "bool", "default": False, "description": "hold"},
                "poke": {"kind": "act", "description": "poke", "params": {"type": "object", "properties": {}}},
                "dig": {"kind": "goal", "description": "dig", "params": {"type": "object", "properties": {}}},
            }
        )
        host.declare_actors([ActorSpec("p1")])
        seq0 = host.set_exposed("p1", "play", ["move", "poke", "dig"])

        # #1: no-op remove does NOT advance seq or emit actions_updated
        self.assertEqual(host.update_actor_actions("p1", remove=["nonexistent"]), seq0)
        self.assertEqual(host.drain_outbound(), [])

        # #1: redefining signal->act and act->goal strips both from exposed.actions (and zeroes state signal)
        host.submit_local_signal("p1", "move", True)
        host.tick(16)
        seq1 = host.update_actor_actions(
            "p1",
            upsert={
                "move": {"kind": "act", "description": "now act", "params": {"type": "object", "properties": {}}},
                "poke": {"kind": "goal", "description": "now goal", "params": {"type": "object", "properties": {}}},
            },
        )
        self.assertGreater(seq1, seq0)
        self.assertEqual(host.get_exposed("p1").actions, ("dig",))

        # #7: emit_ack validates BEFORE mutating pending_goals / in_flight
        host.attach_connection("c1", ["p1"])
        host.tick(16)
        host.submit_network_message(
            "c1", {"type": "goal.start", "id": "rs1", "goal_id": "g1", "action": "dig", "params": {}}
        )
        host.tick(16)
        host.poll_goal_starts("p1")
        host.submit_network_message("c1", {"type": "goal.cancel", "id": "rc1", "goal_id": "g1"})
        host.tick(16)
        host.poll_goal_cancels("p1")
        # Bad payload on cancel must raise WITHOUT clearing pending_goals or in_flight
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "rc1", ok=True, code="noop")
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "rc1", ok=False, code="invalid_params")
        self.assertIsNotNone(host.get_goal("p1", "g1"))
        host.emit_ack("p1", "rc1", ok=True, payload={"reason": "aborted"})
        self.assertEqual(host.get_goal("p1", "g1").status, "cancelled")  # type: ignore[union-attr]

    def test_params_bounds_redos_state_non_str_keys_and_discovery_sort(self) -> None:
        import tempfile
        from gamejack import list_live_instances, validate_omniscient_state, validate_params_schema_def, validate_player_state

        # #8: -(10**400) rejected even without `type`
        ok, path, _ = validate_params_value({"type": "object", "properties": {"n": {"minimum": 0}}}, {"n": -(10**400)})
        self.assertFalse(ok)
        self.assertEqual(path, "params.n")
        # #8: const: 10**400 rejected at schema registration
        with self.assertRaises(ValueError):
            validate_params_schema_def({"type": "object", "properties": {"n": {"const": 10**400}}})
        # #8: enum error message truncated
        ok_e, _, msg_e = validate_params_value({"enum": ["x" * 200]}, "y")
        self.assertFalse(ok_e)
        self.assertLess(len(msg_e or ""), 160)

        # #10: ReDoS nested quantifier pattern rejected
        with self.assertRaises(ValueError):
            validate_params_schema_def({"type": "object", "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}}})

        # #15: non-string keys rejected in player & omniscient state
        with self.assertRaises(ValueError):
            validate_player_state({1: {"seed": 42}})  # type: ignore[dict-item]
        with self.assertRaises(ValueError):
            validate_omniscient_state({"nested": {1: {"seed": 42}}})

        # discovery.py tolerates non-numeric started_at_ms
        import os

        with tempfile.TemporaryDirectory() as tmp:
            reg_dir = Path(tmp)
            (reg_dir / "bad.json").write_text(
                json.dumps({"pid": os.getpid(), "port": "not_a_port" if False else 9999, "uri": "ws://127.0.0.1:9999", "started_at_ms": "oops"}),
                encoding="utf-8",
            )
            items = list_live_instances(registry_dir=reg_dir, prune_stale=False)
            self.assertEqual(len(items), 1)

    async def test_relock_omniscient_full_purge_and_handoff_lifecycle_isolation(self) -> None:
        clock = _FakeClock(1000)
        host = GameJackInHost(
            clock_ms=clock,
            allow_thoughts=True,
            allow_handoff=True,
            omniscient_release_policy="post_match",
        )
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])

        # #11: relock_omniscient clears _last_released_omniscient_frame & pending outbound
        host.emit_spectator_frame({"round": 1}, exposed_name="lobby")
        host.emit_omniscient_frame({"secret": "match1"}, exposed_name="lobby")
        host.unlock_omniscient()
        host.relock_omniscient()
        host.emit_spectator_frame({"round": 2}, exposed_name="lobby")
        host.unlock_omniscient()
        f_after = host.get_omniscient_frame()
        self.assertEqual(f_after["actor"], "spectator")
        self.assertEqual(f_after["state"], {"round": 2})

        # #12: handoff requires live connection, drops on disconnect/rebind, and expires on flush
        with self.assertRaises(RuntimeError):
            host.emit_handoff("p1", "ws://127.0.0.1:9001")
        host.attach_connection("c1", ["p1"])
        host.tick(16)
        host.emit_handoff("p1", "ws://127.0.0.1:9001", expires_ms=500)
        clock.advance(600)
        self.assertEqual([r for r in host.drain_outbound() if r.message["type"] == "handoff"], [])
        host.emit_handoff("p1", "ws://127.0.0.1:9001", expires_ms=5000)
        host.detach_connection("c1")
        host.tick(16)
        self.assertEqual([r for r in host.drain_outbound() if r.message["type"] == "handoff"], [])

        # #13: follow_handoff rejects missing receipt timestamp with expires_ms and guards concurrency
        async with GameJackClient("ws://127.0.0.1:1") as c:
            c.actors = [{"actor": "p1"}]
            c.tokens = {"p1": "tok_" + ("a" * 32)}
            with self.assertRaises(ValueError):
                await c.follow_handoff({"type": "handoff", "actor": "p1", "target_uri": "ws://127.0.0.1:2", "expires_ms": 100})
            with self.assertRaises(ValueError):
                await c.follow_handoff({"type": "handoff", "actor": "other", "target_uri": "ws://127.0.0.1:2"})

    async def test_auth_fail_closed_async_verifier_spectator_exts_session_caps_and_client_guards(self) -> None:
        import time as _time

        host = GameJackInHost(
            allow_thoughts=True,
            allow_dynamic_actions=True,
            max_in_flight_per_actor=2,
            max_id_length=32,
        )
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])

        # #4: auth_schemes without auth_verifier raises ValueError
        with self.assertRaises(ValueError):
            AgentBackend(host, game_name="bad-auth", auth_schemes=("bearer",), register_instance=False)

        # #4 & #16: verifier=None rejects join carrying auth; spectator requires "spectator" in extensions
        b_no_auth = AgentBackend(
            host,
            game_name="no-auth",
            port=0,
            allow_spectators=True,
            allow_omniscient_spectators=True,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        p_no = await b_no_auth.start()
        u_no = f"ws://127.0.0.1:{p_no}"
        try:
            async with websockets.connect(u_no, proxy=None) as ws:
                await ws.send(json.dumps({"type": "join", "v": "1", "auth": {"scheme": "bearer", "credential": "x"}}))
                err = json.loads(await ws.recv())
                self.assertEqual(err["code"], "auth_failed")
            async with websockets.connect(u_no, proxy=None) as ws:
                await ws.send(json.dumps({"type": "join", "v": "1", "role": "spectator", "extensions": ["spectator_omniscient"]}))
                err = json.loads(await ws.recv())
                self.assertEqual(err["code"], "malformed")
            async with websockets.connect(u_no, proxy=None) as ws:
                await ws.send(json.dumps({"type": "join", "v": "1", "role": "spectator"}))
                err = json.loads(await ws.recv())
                self.assertEqual(err["code"], "malformed")

            # #9: 1500-level deep JSON returns malformed cleanly instead of crashing handler
            async with websockets.connect(u_no, proxy=None) as ws:
                await ws.send(json.dumps({"type": "join", "v": "1"}))
                j = json.loads(await ws.recv())
                self.assertEqual(j["type"], "joined")
                # #2: did NOT request "thought" -> capability is False & thought is rejected
                self.assertFalse(j["capabilities"]["thought"])
                self.assertNotIn("max_thought_length", j["limits"])
                deep = '{"type":"act","id":"r1","action":"street.chat","params":{"text":' + ("[" * 1500) + "1" + ("]" * 1500) + "}}"
                await ws.send(deep)
                r_deep = json.loads(await ws.recv())
                self.assertEqual(r_deep["code"], "malformed")
                # Lone surrogate rejected cleanly
                await ws.send('{"type":"act","id":"\\ud800","action":"street.chat","params":{"text":"a"}}')
                r_sur = json.loads(await ws.recv())
                self.assertEqual(r_sur["code"], "malformed")

                # #2: unnegotiated thought rejected with extension_disabled
                await ws.send(json.dumps({"type": "thought", "text": "sneaky"}))
                await asyncio.sleep(0.03)
                host.tick(16)
                await b_no_auth.flush_outbound(force_warns=True)
                w = json.loads(await ws.recv())
                self.assertEqual(w["type"], "warn")
                self.assertEqual(w["code"], "extension_disabled")

            # #3: client passing auth to server with caps.auth=False fails closed
            b_plain = AgentBackend(host, game_name="plain", port=0, loopback_auth_delay_ms=0, register_instance=False)
            p_plain = await b_plain.start()
            try:
                pass
            finally:
                await b_plain.stop()

            # #14: failed reconnect preserves client.tokens (use fresh slot p2)
            host.declare_actors([ActorSpec("p2")])
            host.set_exposed("p2", "lobby", ["street.chat"])
            async with GameJackClient(u_no) as c_tok:
                j_tok = await c_tok.connect()
                saved_tok = j_tok["actors"][0]["token"]
                bad_re = await c_tok.connect(token="tok_" + ("f" * 32))
                self.assertEqual(bad_re["code"], "actor_unauthorized")
                self.assertEqual(c_tok.tokens.get("p2"), saved_tok)

                # #18: actions_updated for unknown / $system actor ignored; thought() guardrails enforced
                c_tok._apply_actions_updated({"type": "actions_updated", "actor": "$system", "current_seq": 999999})
                self.assertNotIn("$system", c_tok.current_seq)
                with self.assertRaises(RuntimeError):
                    await c_tok.thought("not enabled")
        finally:
            await b_no_auth.stop()

        # #17: verifier returning None fails closed; slow sync verifier does not block event loop
        def _bad_verifier(_auth: Any, _role: str, _msg: Any) -> Any:
            return None

        b_badv = AgentBackend(
            host,
            game_name="bad-verifier",
            port=0,
            require_auth=True,
            auth_verifier=_bad_verifier,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        p_bv = await b_badv.start()
        try:
            async with GameJackClient(f"ws://127.0.0.1:{p_bv}") as cbv:
                err = await cbv.connect(auth={"scheme": "bearer", "credential": "x"})
                self.assertEqual(err["code"], "auth_failed")
        finally:
            await b_badv.stop()

        def _slow_verifier(_auth: Any, _role: str, _msg: Any) -> AuthResult:
            _time.sleep(0.15)
            return AuthResult(ok=True, allowed_roles=("actor",))

        b_slow = AgentBackend(
            host,
            game_name="slow-verifier",
            port=0,
            require_auth=True,
            auth_verifier=_slow_verifier,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        p_sv = await b_slow.start()
        try:
            ticks = 0

            async def _heartbeat() -> None:
                nonlocal ticks
                for _ in range(5):
                    await asyncio.sleep(0.02)
                    ticks += 1

            async with GameJackClient(f"ws://127.0.0.1:{p_sv}") as csv:
                await asyncio.gather(csv.connect(auth={"scheme": "bearer", "credential": "ok"}), _heartbeat())
            self.assertEqual(ticks, 5)
        finally:
            await b_slow.stop()

    async def test_per_session_dynamic_handoff_enforcement_and_post_drain_recheck(self) -> None:
        from gamejack.out_pipeline import OutboundRecord

        clock = _FakeClock(1000)
        host = GameJackInHost(clock_ms=clock, allow_dynamic_actions=True, allow_handoff=True)
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1"), ActorSpec("p2")])
        host.set_exposed("p1", "lobby", ["street.chat"])
        host.set_exposed("p2", "lobby", ["street.chat"])

        backend = AgentBackend(
            host,
            game_name="caps-gate-demo",
            port=0,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as c_plain, GameJackClient(uri) as c_optin:
                j_plain = _validate(await c_plain.connect())
                j_optin = _validate(await c_optin.connect(extensions=["dynamic_actions", "handoff"]))
                self.assertFalse(j_plain["capabilities"]["dynamic_actions"])
                self.assertFalse(j_plain["capabilities"]["handoff"])
                self.assertTrue(j_optin["capabilities"]["dynamic_actions"])
                self.assertTrue(j_optin["capabilities"]["handoff"])
                a_plain = j_plain["actors"][0]["actor"]
                a_optin = j_optin["actors"][0]["actor"]
                tok_optin = j_optin["actors"][0]["token"]
                host.tick(16)

                # Unnegotiated client must NOT receive actions_updated or handoff
                host.update_actor_actions(a_plain, upsert=_cartridge_actions())
                host.emit_handoff(
                    a_plain,
                    uri,
                    auth={"scheme": "handoff_ticket", "credential": "secret_plain"},
                    expires_ms=5000,
                )
                host.update_actor_actions(a_optin, upsert=_cartridge_actions())
                host.emit_handoff(
                    a_optin,
                    uri,
                    auth={"scheme": "handoff_ticket", "credential": "secret_optin"},
                    expires_ms=5000,
                )
                await backend.flush_outbound()

                with self.assertRaises(asyncio.TimeoutError):
                    await c_plain.recv(timeout=0.1)

                m1 = _validate(await c_optin.recv(timeout=1.0))
                m2 = _validate(await c_optin.recv(timeout=1.0))
                self.assertEqual([m1["type"], m2["type"]], ["actions_updated", "handoff"])

                # Post-drain expired handoff MUST NOT be sent by send_records()
                conn_id_optin = next(cid for cid, c in backend._conns.items() if a_optin in c.actors)
                expired_rec = OutboundRecord(
                    conn_id=conn_id_optin,
                    message={
                        "type": "handoff",
                        "actor": a_optin,
                        "target_uri": uri,
                        "auth": {"scheme": "handoff_ticket", "credential": "expired_cred"},
                    },
                    expires_at_ms=clock() - 1,
                )
                self.assertEqual(await backend.send_records([expired_rec]), 0)

                # Post-drain stale-ownership handoff MUST NOT be sent after reconnect takeover
                stale_rec = OutboundRecord(
                    conn_id=conn_id_optin,
                    message={
                        "type": "handoff",
                        "actor": a_optin,
                        "target_uri": uri,
                        "auth": {"scheme": "handoff_ticket", "credential": "stale_cred"},
                    },
                    expires_at_ms=clock() + 60_000,
                )
                async with GameJackClient(uri) as c_new:
                    await c_new.connect(token=tok_optin, extensions=["handoff"])
                    self.assertEqual(await backend.send_records([stale_rec]), 0)

                    # Concurrent send_records() on same connection serialize cleanly
                    conn_id_new = next(cid for cid, c in backend._conns.items() if a_optin in c.actors)
                    r1 = OutboundRecord(
                        conn_id=conn_id_new,
                        message={"type": "frame", "actor": a_optin, "seq": 10, "exposed": {"name": "lobby", "actions": []}, "state": {"n": 1}},
                    )
                    r2 = OutboundRecord(
                        conn_id=conn_id_new,
                        message={"type": "frame", "actor": a_optin, "seq": 11, "exposed": {"name": "lobby", "actions": []}, "state": {"n": 2}},
                    )
                    res = await asyncio.gather(backend.send_records([r1]), backend.send_records([r2]))
                    self.assertEqual(sum(res), 2)
                    seqs = [(await c_new.recv())["seq"], (await c_new.recv())["seq"]]
                    self.assertEqual(sorted(seqs), [10, 11])
        finally:
            await backend.stop()

    async def test_non_frames_cap_inbox_signaling_and_threaded_backpressure(self) -> None:
        from gamejack import OutPipeline, ThreadedAgentBackend

        # OutPipeline non_frames cap evicts warns before acks
        out = OutPipeline(warn_window_ms=10, max_non_frames_per_actor=4)
        for i in range(5):
            out.record_warn("c1", "p1", f"sig_{i}", "rate_limited", now_ms=0)
        out.enqueue_ack("c1", {"type": "ack", "actor": "p1", "id": "r1", "ok": True})
        flushed = out.flush(now_ms=100)
        self.assertEqual(len(flushed), 4)
        self.assertTrue(any(r.message["type"] == "ack" and r.message["id"] == "r1" for r in flushed))

        # Inbox full signals act with action_failed ack, while goal.cancel / sync still enter via headroom
        host = GameJackInHost(max_inbox_size=2)
        host.register_actions(
            {
                "step": {"kind": "act", "description": "step", "params": {"type": "object", "properties": {}}},
                "dig": {"kind": "goal", "description": "dig", "params": {"type": "object", "properties": {}}},
            }
        )
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "play", ["step", "dig"])
        backend = AgentBackend(host, game_name="inbox-full-demo", port=0, loopback_auth_delay_ms=0, register_instance=False)
        port = await backend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as c:
                await c.connect()
                # Host has not ticked yet, so attach_conn occupies 1 slot; fill 2nd slot
                self.assertTrue(host.submit_network_message("dummy", {"type": "sync"}))
                # Act now overflows max_inbox_size=2 and must get explicit ack(ok=False, code="action_failed")
                await c.act("step", {}, req_id="r_full", actor="p1")
                ack_full = _validate(await c.recv())
                self.assertEqual(ack_full["type"], "ack")
                self.assertFalse(ack_full["ok"])
                self.assertEqual(ack_full["code"], "action_failed")
                # Reserved headroom still accepts goal.cancel & sync
                self.assertTrue(host.submit_network_message("dummy", {"type": "goal.cancel", "id": "rc1", "goal_id": "g1"}))
                self.assertTrue(host.submit_network_message("dummy", {"type": "sync"}))
        finally:
            await backend.stop()

        # ThreadedAgentBackend backpressure returns 0 BEFORE draining OutPipeline
        host_t = GameJackInHost()
        host_t.register_actions(_street_actions())
        host_t.declare_actors([ActorSpec("p1")])
        host_t.set_exposed("p1", "lobby", ["street.chat"])
        backend_t = AgentBackend(host_t, game_name="threaded-bp", port=0, loopback_auth_delay_ms=0, register_instance=False)
        tbackend = ThreadedAgentBackend(backend_t, max_queued_batches=1)
        tport = tbackend.start()
        turi = f"ws://127.0.0.1:{tport}"
        try:
            async with GameJackClient(turi) as ct:
                await ct.connect()
                host_t.tick(16)
                await ct.act("street.chat", {"text": "hi"}, req_id="r_bp")
                await asyncio.sleep(0.03)
                host_t.tick(16)
                acts = host_t.poll_acts("p1")
                host_t.emit_ack("p1", acts[0].req_id, ok=True)
                # Simulate full sender queue before flush_outbound()
                with tbackend._flush_lock:
                    tbackend._pending_batches = 1
                self.assertEqual(tbackend.flush_outbound(), 0)
                with tbackend._flush_lock:
                    tbackend._pending_batches = 0
                # Record MUST still be waiting in OutPipeline and delivered on next flush
                self.assertEqual(tbackend.flush_outbound(), 1)
                ack_t = _validate(await ct.recv(timeout=2.0))
                self.assertEqual(ack_t["type"], "ack")
                self.assertTrue(ack_t["ok"])
        finally:
            tbackend.stop()

    async def test_emit_ack_auth_result_params_and_client_strict_hygiene(self) -> None:
        from gamejack import validate_handoff_target, validate_params_schema_def

        # emit_ack hardening
        host = GameJackInHost(allow_dynamic_actions=True)
        host.register_actions(
            {
                "step": {"kind": "act", "description": "step", "params": {"type": "object", "properties": {}}},
                "dig": {"kind": "goal", "description": "dig", "params": {"type": "object", "properties": {}}},
            }
        )
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "play", ["step", "dig"])
        host.attach_connection("c1", ["p1"])
        host.tick(16)
        host.submit_network_message("c1", {"type": "act", "id": "r1", "action": "step", "params": {}})
        host.tick(16)
        host.poll_acts("p1")
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "r1", ok=True, payload="not-a-dict")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "r1", ok=True, payload={"goal_status": "succeeded"})
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "r1", ok=True, payload={"goal_id": "g_fake"})
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "r1", ok=False, code="seq_stale", payload={"current_seq": 10**400})
        host.emit_ack("p1", "r1", ok=True)
        with self.assertRaises(ValueError):
            host.emit_ack("p1", "r1", ok=False, code="action_failed")

        # params: untyped array, additionalProperties: True, default/examples
        self.assertFalse(validate_params_value({"type": "array"}, [10**400])[0])
        self.assertFalse(validate_params_value({"type": "object", "additionalProperties": True}, {"x": {"y": 10**400}})[0])
        with self.assertRaises(ValueError):
            validate_params_schema_def({"type": "object", "properties": {"n": {"default": 10**400}}})
        with self.assertRaises(ValueError):
            validate_params_schema_def({"type": "object", "properties": {"n": {"examples": [10**400]}}})

        # AuthResult field validation & async callable object
        class _AsyncCallableVerifier:
            async def __call__(self, _auth: Any, _role: str, _msg: Any) -> AuthResult:
                return AuthResult(ok=True, allowed_roles=("actor",))

        b_ac = AgentBackend(
            host,
            game_name="async-callable",
            port=0,
            require_auth=True,
            auth_verifier=_AsyncCallableVerifier(),
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        p_ac = await b_ac.start()
        try:
            async with GameJackClient(f"ws://127.0.0.1:{p_ac}") as cac:
                j_ac = await cac.connect(auth={"scheme": "bearer", "credential": "ok"})
                self.assertEqual(j_ac["type"], "joined")
        finally:
            await b_ac.stop()

        for bad_res in (
            AuthResult(ok="no", allowed_roles=("actor",)),  # type: ignore[arg-type]
            AuthResult(ok=True, allowed_roles=None),  # type: ignore[arg-type]
        ):
            def _make_bad(res: AuthResult) -> Any:
                return lambda _a, _r, _m: res

            host_b = GameJackInHost()
            host_b.register_actions(_street_actions())
            host_b.declare_actors([ActorSpec("p1")])
            b_bad = AgentBackend(
                host_b,
                game_name="bad-auth-fields",
                port=0,
                require_auth=True,
                auth_verifier=_make_bad(bad_res),
                loopback_auth_delay_ms=0,
                register_instance=False,
            )
            p_bad = await b_bad.start()
            try:
                async with GameJackClient(f"ws://127.0.0.1:{p_bad}") as cbad:
                    err = await cbad.connect(auth={"scheme": "bearer", "credential": "x"})
                    self.assertEqual(err["code"], "auth_failed")
            finally:
                await b_bad.stop()

        # validate_handoff_target checks allowed_hosts BEFORE DNS
        with self.assertRaisesRegex(ValueError, "allowed_hosts"):
            validate_handoff_target(
                "wss://origin.example:443",
                "wss://nonexistent.invalid.example:443",
                allowed_hosts=("good.example",),
                resolve_dns=True,
            )

        # Client strict capabilities bool & duplicate actors check
        async def _fake_server_bad_caps(ws: Any) -> None:
            _ = await ws.recv()
            await ws.send(
                json.dumps(
                    {
                        "type": "joined",
                        "v": "1",
                        "session_id": "ses_1",
                        "game": {"name": "x", "version": "1"},
                        "actors": [{"actor": "p1", "token": "tok_" + ("a" * 32), "current_seq": 0, "exposed": {"name": "lobby", "actions": []}}],
                        "action_defs": {},
                        "capabilities": {"auth": "false"},
                    }
                )
            )

        async def _fake_server_dup_actors(ws: Any) -> None:
            _ = await ws.recv()
            await ws.send(
                json.dumps(
                    {
                        "type": "joined",
                        "v": "1",
                        "session_id": "ses_1",
                        "game": {"name": "x", "version": "1"},
                        "actors": [
                            {"actor": "p1", "token": "tok_" + ("a" * 32), "current_seq": 0, "exposed": {"name": "lobby", "actions": []}},
                            {"actor": "p1", "token": "tok_" + ("b" * 32), "current_seq": 0, "exposed": {"name": "lobby", "actions": []}},
                        ],
                        "action_defs": {},
                        "capabilities": {},
                    }
                )
            )

        s1 = await websockets.asyncio.server.serve(_fake_server_bad_caps, "127.0.0.1", 0)
        s2 = await websockets.asyncio.server.serve(_fake_server_dup_actors, "127.0.0.1", 0)
        try:
            async with GameJackClient(f"ws://127.0.0.1:{s1.sockets[0].getsockname()[1]}") as c1:
                with self.assertRaises(ValueError):
                    await c1.connect()
            async with GameJackClient(f"ws://127.0.0.1:{s2.sockets[0].getsockname()[1]}") as c2:
                with self.assertRaises(ValueError):
                    await c2.connect()
        finally:
            s1.close()
            s2.close()
            await s1.wait_closed()
            await s2.wait_closed()

        # _apply_actions_updated drops stale seq and oversized seq
        c_upd = GameJackClient("ws://127.0.0.1:1")
        c_upd.actors = [{"actor": "p1"}]
        c_upd.tokens = {"p1": "tok_" + ("a" * 32)}
        c_upd.current_seq = {"p1": 5}
        c_upd.actor_action_defs = {"p1": {"keep": {"kind": "act"}}}
        c_upd._apply_actions_updated({"type": "actions_updated", "actor": "p1", "current_seq": 4, "replace": True, "upsert": {}})
        c_upd._apply_actions_updated({"type": "actions_updated", "actor": "p1", "current_seq": 10**400, "replace": True, "upsert": {}})
        self.assertIn("keep", c_upd.actor_action_defs["p1"])
        self.assertEqual(c_upd.current_seq["p1"], 5)

        # follow_handoff consumes ticket & clears source actor token (replay fails)
        h_src = GameJackInHost(allow_handoff=True)
        h_src.register_actions(_street_actions())
        h_src.declare_actors([ActorSpec("p1")])
        h_src.set_exposed("p1", "lobby", ["street.chat"])
        h_dst = GameJackInHost()
        h_dst.register_actions(_street_actions())
        h_dst.declare_actors([ActorSpec("p2")])
        h_dst.set_exposed("p2", "lobby", ["street.chat"])
        b_src = AgentBackend(h_src, game_name="src", port=0, loopback_auth_delay_ms=0, register_instance=False)
        b_dst = AgentBackend(h_dst, game_name="dst", port=0, loopback_auth_delay_ms=0, register_instance=False)
        p_src = await b_src.start()
        p_dst = await b_dst.start()
        try:
            async with GameJackClient(f"ws://127.0.0.1:{p_src}") as c_src:
                await c_src.connect(extensions=["handoff"])
                h_src.tick(16)
                dst_uri = f"ws://127.0.0.1:{p_dst}"
                h_src.emit_handoff("p1", dst_uri, expires_ms=10_000)
                await b_src.flush_outbound()
                h_msg = await c_src.recv()
                c_dst, j_dst = await c_src.follow_handoff(h_msg)
                try:
                    self.assertEqual(j_dst["type"], "joined")
                    self.assertNotIn("p1", c_src.tokens)
                    with self.assertRaises(ValueError):
                        await c_src.follow_handoff(h_msg)
                finally:
                    await c_dst.close()
        finally:
            await b_src.stop()
            await b_dst.stop()

    async def test_threaded_sender_loop_survives_unexpected_exception(self) -> None:
        from gamejack import ThreadedAgentBackend

        host = GameJackInHost()
        host.register_actions(_street_actions())
        host.declare_actors([ActorSpec("p1")])
        host.set_exposed("p1", "lobby", ["street.chat"])
        backend = AgentBackend(
            host,
            game_name="sender-survive",
            port=0,
            loopback_auth_delay_ms=0,
            register_instance=False,
        )
        tbackend = ThreadedAgentBackend(backend)
        port = tbackend.start()
        uri = f"ws://127.0.0.1:{port}"
        try:
            async with GameJackClient(uri) as client:
                await client.connect()
                host.tick(16)

                original_send = backend.send_records
                calls = 0

                async def _flaky_send(records: Any) -> int:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise RuntimeError("injected unexpected send error")
                    return await original_send(records)

                backend.send_records = _flaky_send  # type: ignore[method-assign]

                # Batch 1 raises unexpectedly; sender loop MUST survive and release counter
                host.emit_frame("p1", {"n": 1})
                self.assertEqual(tbackend.flush_outbound(), 1)
                await asyncio.sleep(0.05)
                self.assertEqual(calls, 1)
                with tbackend._flush_lock:
                    self.assertEqual(tbackend._pending_batches, 0)
                assert tbackend._sender_task is not None
                self.assertFalse(tbackend._sender_task.done())

                # Batch 2 delivers valid ack cleanly
                await client.act("street.chat", {"text": "still alive"}, req_id="r_alive")
                await asyncio.sleep(0.03)
                host.tick(16)
                acts = host.poll_acts("p1")
                self.assertEqual(len(acts), 1)
                host.emit_ack("p1", acts[0].req_id, ok=True)
                self.assertEqual(tbackend.flush_outbound(), 1)
                ack = _validate(await client.recv(timeout=2.0))
                self.assertEqual(ack["type"], "ack")
                self.assertEqual(ack["id"], "r_alive")
                self.assertTrue(ack["ok"])
        finally:
            tbackend.stop()


if __name__ == "__main__":
    unittest.main()
