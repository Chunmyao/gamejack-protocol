"""GameJack (GJ) v1.0 Black-Box Conformance Checker."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import websockets

from gamejack.protocol import (
    ALLOWED_ERROR_CODES,
    ALLOWED_TRUST,
    ALLOWED_URGENCIES,
    FORBIDDEN_KEY_PREFIXES,
    PROTOCOL_MAJOR,
    PROTOCOL_VERSION,
    is_strict_int,
    parse_major,
)

_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "gamejack-1.0.schema.json"


def _walk_keys(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(str(k))
            found.update(_walk_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            found.update(_walk_keys(item))
    return found


def validate_v10_frame(frame: dict[str, Any], label: str = "frame") -> None:
    """Validate structural and anti-leak invariants on a v1.0 `frame`."""
    for key in ("type", "seq", "state", "actions"):
        assert key in frame, f"{label}: missing required field '{key}'"
    assert frame["type"] == "frame", f"{label}: unexpected type {frame['type']!r}"
    if "v" in frame:
        assert parse_major(frame["v"]) == PROTOCOL_MAJOR, f"{label}: bad v {frame['v']!r}"
    assert is_strict_int(frame["seq"]) and frame["seq"] >= 0, f"{label}: seq must be non-negative int"
    assert isinstance(frame["state"], dict), f"{label}: state must be object"
    assert isinstance(frame["actions"], list), f"{label}: actions must be array"

    if "self" in frame:
        assert isinstance(frame["self"], dict), f"{label}: self must be object"
        if "private" in frame["self"]:
            assert isinstance(frame["self"]["private"], dict), f"{label}: self.private must be object"
        if "public" in frame["self"]:
            assert isinstance(frame["self"]["public"], dict), f"{label}: self.public must be object"

    for ev in frame.get("events", []):
        assert isinstance(ev, dict) and "text" in ev, f"{label}: event missing 'text'"
        urgency = ev.get("urgency", "normal")
        trust = ev.get("trust", "system")
        assert urgency in ALLOWED_URGENCIES, f"{label}: illegal urgency {urgency!r}"
        assert trust in ALLOWED_TRUST, f"{label}: illegal trust {trust!r}"
        if trust == "player_speech":
            assert ev.get("from"), f"{label}: player_speech missing 'from'"

    keys = _walk_keys(frame)
    assert "seed" not in keys, f"{label}: 'seed' MUST NOT appear in live frame"
    assert "thought" not in keys, f"{label}: 'thought' MUST NOT appear in live frame"
    assert "rules" not in frame, f"{label}: 'rules' MUST NOT repeat per frame"
    if frame.get("view") != "omniscient":
        assert "god_view" not in keys, f"{label}: 'god_view' leaked in player/public frame"
        leaked = sorted(k for k in keys if k.startswith(FORBIDDEN_KEY_PREFIXES))
        assert not leaked, f"{label}: internal keys leaked: {leaked}"


def _sample_params(schema: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, spec in schema.items():
        if not isinstance(spec, dict) or spec.get("optional"):
            continue
        t = spec.get("type", "string")
        if t == "int":
            out[k] = int(spec.get("min", 1))
        elif t == "float":
            out[k] = float(spec.get("min", 0.5))
        elif t == "bool":
            out[k] = True
        elif t == "string":
            out[k] = "ok"
        elif t == "enum":
            out[k] = spec["values"][0]
        elif t == "int[]":
            n = max(1, int(spec.get("min_items", 1)))
            lo = int(spec.get("item_min", 0))
            out[k] = [lo + i for i in range(n)]
        elif t == "string[]":
            n = max(1, int(spec.get("min_items", 1)))
            vals = spec.get("values") or ["a", "b", "c"]
            out[k] = list(vals[:n])
        elif t == "object":
            out[k] = _sample_params(spec.get("properties") or {})
    return out


async def run_v10_conformance(uri: str, *, players: int = 1, skip_origin_check: bool = False) -> dict[str, Any]:
    """Run black-box v1.0 conformance checks against a live server. Raises AssertionError on failure."""
    passed: list[str] = []

    # 1. Version negotiation & missing v rejection
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({"type": "join", "v": "99.0", "name": "BadVer"}))
        rep = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
        assert rep.get("type") == "error" and rep.get("code") == "version_mismatch", f"Expected version_mismatch, got {rep}"
    passed.append("1. version_mismatch")

    # 2. Join players & validate initial frames
    conns: list[Any] = []
    joined_list: list[dict[str, Any]] = []
    frames: dict[str, dict[str, Any]] = {}
    try:
        for i in range(players):
            ws = await websockets.connect(uri)
            conns.append(ws)
            await ws.send(json.dumps({"type": "join", "v": PROTOCOL_VERSION, "name": f"ChkP{i+1}"}))
            j = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            assert j.get("type") == "joined", f"Expected joined, got {j}"
            assert j.get("seat") and j.get("token"), f"Player joined missing seat/token: {j}"
            joined_list.append(j)

        for i, ws in enumerate(conns):
            f = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            validate_v10_frame(f, f"initial_p{i+1}")
            frames[joined_list[i]["seat"]] = f
        passed.append("2. handshake_and_frame")

        # Identify active player
        active_idx = next((i for i, j in enumerate(joined_list) if frames[j["seat"]]["actions"]), 0)
        ws_a = conns[active_idx]
        seat_a = joined_list[active_idx]["seat"]
        tok_a = joined_list[active_idx]["token"]
        f_a = frames[seat_a]

        # 3. Minimal error codes: seat_invalid, stale_frame, illegal_action, invalid_params (+ not_your_turn if multiplayer)
        await ws_a.send(json.dumps({"type": "action", "token": "tok_forged", "id": "chk_seat", "seq": f_a["seq"], "name": "pass"}))
        ack = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
        assert ack.get("type") == "ack" and ack.get("ok") is False and ack.get("code") == "seat_invalid", ack

        await ws_a.send(json.dumps({"type": "action", "id": "chk_stale", "seq": f_a["seq"] + 999, "name": "pass"}))
        ack = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
        assert ack.get("ok") is False and ack.get("code") == "stale_frame", ack

        await ws_a.send(json.dumps({"type": "action", "id": "chk_bad_seq", "seq": "not_int", "name": "pass"}))
        ack = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
        assert ack.get("ok") is False and ack.get("code") == "invalid_params", ack

        await ws_a.send(json.dumps({"type": "action", "id": "chk_illegal", "seq": f_a["seq"], "name": "__nonexistent__"}))
        ack = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
        assert ack.get("ok") is False and ack.get("code") == "illegal_action", ack

        if players > 1:
            other_idx = 1 - active_idx
            ws_b = conns[other_idx]
            f_b = frames[joined_list[other_idx]["seat"]]
            await ws_b.send(json.dumps({"type": "action", "id": "chk_turn", "seq": f_b["seq"], "name": "pass"}))
            ack = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=3.0))
            assert ack.get("ok") is False and ack.get("code") == "not_your_turn", ack
        passed.append("3. error_codes")

        # 4. Execute valid action + idempotency duplicate check (token omitted on authenticated WS!)
        first_act = f_a["actions"][0]
        params = _sample_params(first_act.get("params") or {})
        act_msg: dict[str, Any] = {"type": "action", "id": "chk_idem_1", "seq": f_a["seq"], "name": first_act["name"]}
        if params:
            act_msg["params"] = params
        await ws_a.send(json.dumps(act_msg))
        ack1 = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
        assert ack1.get("type") == "ack" and ack1.get("ok") is True, f"Expected ok ack, got {ack1}"
        f_next = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
        validate_v10_frame(f_next, "post_action")
        if "settled_seq" in ack1:
            assert ack1["settled_seq"] == f_next["seq"], f"settled_seq mismatch: {ack1} vs {f_next['seq']}"

        # Drain other players' updated frames
        for i, ws in enumerate(conns):
            if i != active_idx:
                f_other = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                validate_v10_frame(f_other, f"post_action_p{i+1}")

        # Duplicate submit must return duplicate=true and NOT push a frame
        await ws_a.send(json.dumps(act_msg))
        ack_dup = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
        assert ack_dup.get("type") == "ack" and ack_dup.get("duplicate") is True, f"Expected duplicate=true, got {ack_dup}"
        passed.append("4. idempotency")

        # 5. Reconnect takeover (same seq, old ws closed)
        ws_re = await websockets.connect(uri)
        await ws_re.send(json.dumps({"type": "join", "v": PROTOCOL_VERSION, "token": tok_a}))
        j_re = json.loads(await asyncio.wait_for(ws_re.recv(), timeout=3.0))
        assert j_re.get("type") == "joined" and j_re.get("seat") == seat_a, j_re
        f_re = json.loads(await asyncio.wait_for(ws_re.recv(), timeout=3.0))
        validate_v10_frame(f_re, "reconnect")
        assert f_re["seq"] == f_next["seq"], f"Reconnect must preserve seq={f_next['seq']}, got {f_re['seq']}"
        conns[active_idx] = ws_re
        passed.append("5. reconnect_takeover")

        # 6. Security defaults: unauthenticated takeover rejected, omniscient denied, cross-origin rejected
        async with websockets.connect(uri) as ws_int:
            await ws_int.send(json.dumps({"type": "join", "v": PROTOCOL_VERSION, "name": "Intruder"}))
            rep = json.loads(await asyncio.wait_for(ws_int.recv(), timeout=3.0))
            assert rep.get("type") == "error" and rep.get("code") in ("seat_taken", "room_full"), rep

        async with websockets.connect(uri) as ws_omni:
            await ws_omni.send(json.dumps({"type": "join", "v": PROTOCOL_VERSION, "role": "spectator", "view": "omniscient"}))
            rep = json.loads(await asyncio.wait_for(ws_omni.recv(), timeout=3.0))
            assert (rep.get("type") == "error" and rep.get("code") in ("spectator_view_denied", "spectator_disabled")) or (
                rep.get("type") == "joined" and rep.get("view") == "public"
            ), f"Unauthenticated omniscient must be denied/downgraded: {rep}"

        if not skip_origin_check:
            rejected = False
            try:
                async with websockets.connect(uri, origin="https://evil.example"):
                    pass
            except Exception:
                rejected = True
            assert rejected, "Cross-origin WebSocket upgrade MUST be rejected with 403"
        passed.append("6. security_defaults")

        # 7. HTTP data plane security (when enabled)
        if joined_list[active_idx].get("capabilities", {}).get("http_data"):
            parsed = urlparse(uri)
            base = f"http://{parsed.netloc}"

            def _probe_query_token() -> tuple[int, dict[str, str]]:
                try:
                    with urllib.request.urlopen(f"{base}/query/any?token={tok_a}", timeout=3.0) as r:
                        return r.status, dict(r.headers.items())
                except urllib.error.HTTPError as exc:
                    return exc.code, dict(exc.headers.items())

            status_code, hdrs = await asyncio.to_thread(_probe_query_token)
            assert status_code == 403, f"Expected 403 on query token, got {status_code}"
            assert "Access-Control-Allow-Origin" not in hdrs
            passed.append("7. http_data_security")

    finally:
        for ws in conns:
            try:
                await ws.close()
            except Exception:
                pass

    return {"passed": passed, "failed": []}
