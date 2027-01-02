"""GameJack Protocol Black-Box Conformance Checker."""

from __future__ import annotations

import asyncio
import copy
import importlib.resources
import json
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import websockets
from websockets.exceptions import ConnectionClosed

from .agent_backend import PROTOCOL_VERSION
from .client import GameJackClient

_TOKEN_RE = re.compile(r"^tok_[0-9a-fA-F]{32,}$")
_FORBIDDEN_STATE_PREFIXES = ("_internal_", "debug_", "omniscient_")
_FORBIDDEN_STATE_KEYS = frozenset({"seed", "god_view", "device_id", "device_instance_id"})


def _is_loopback_uri(uri: str) -> bool:
    host = (urlparse(uri).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _ws_connect_kwargs(uri: str, *, origin: str | None = None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if _is_loopback_uri(uri):
        kwargs["proxy"] = None
    if origin is not None:
        kwargs["origin"] = origin
    return kwargs


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _load_schema_validator() -> Any:
    """Load bundled Draft 2020-12 validator when `jsonschema` is installed."""
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        return None

    raw: str | None = None
    try:
        schema_ref = importlib.resources.files("gamejack").joinpath("schemas/protocol.schema.json")
        if schema_ref.is_file():
            raw = schema_ref.read_text(encoding="utf-8")
    except Exception:
        raw = None

    if raw is None:
        fallback = Path(__file__).resolve().parents[4] / "spec" / "schema" / "protocol.schema.json"
        if fallback.is_file():
            raw = fallback.read_text(encoding="utf-8")

    if raw is None:
        return None
    return Draft202012Validator(json.loads(raw))


_SCHEMA_VALIDATOR = _load_schema_validator()


def _validate_schema(msg: dict[str, Any], label: str) -> None:
    if _SCHEMA_VALIDATOR is None:
        return
    errors = list(_SCHEMA_VALIDATOR.iter_errors(msg))
    assert not errors, f"{label}: schema violation: {errors[0].message} | payload={msg}"


def _find_forbidden_keys(obj: Any, path: str = "state", *, is_root: bool = True) -> list[str]:
    bad: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            if is_root and key_str == "untrusted":
                continue
            cur = f"{path}.{key_str}"
            if key_str in _FORBIDDEN_STATE_KEYS or key_str.startswith(_FORBIDDEN_STATE_PREFIXES):
                bad.append(cur)
            bad.extend(_find_forbidden_keys(v, cur, is_root=False))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            bad.extend(_find_forbidden_keys(item, f"{path}[{idx}]", is_root=False))
    return bad


def validate_frame(
    frame: dict[str, Any],
    *,
    action_defs: dict[str, Any] | None = None,
    expected_actor: str | None = None,
    label: str = "frame",
) -> None:
    """Validate structural, schema, exposure, and anti-leak invariants on a `frame`."""
    _validate_schema(frame, label)
    for key in ("type", "seq", "exposed", "state"):
        assert key in frame, f"{label}: missing required field {key!r}"
    assert frame["type"] == "frame", f"{label}: unexpected type {frame['type']!r}"
    assert _is_strict_int(frame["seq"]) and frame["seq"] >= 0, f"{label}: seq must be non-negative int"
    assert isinstance(frame["state"], dict), f"{label}: state must be an object"
    assert "token" not in frame, f"{label}: 'token' MUST NOT appear in frame"

    if expected_actor is not None:
        assert frame.get("actor") == expected_actor, (
            f"{label}: expected actor {expected_actor!r}, got {frame.get('actor')!r}"
        )

    exposed = frame["exposed"]
    assert isinstance(exposed, dict), f"{label}: exposed must be an object"
    exp_name = exposed.get("name")
    assert isinstance(exp_name, str) and exp_name, f"{label}: exposed.name must be a non-empty string"
    exp_actions = exposed.get("actions")
    assert isinstance(exp_actions, list), f"{label}: exposed.actions must be a list"
    if action_defs is not None:
        for act_name in exp_actions:
            assert act_name in action_defs, f"{label}: exposed action {act_name!r} missing from action_defs"

    forbidden = _find_forbidden_keys(frame["state"], "state")
    assert not forbidden, f"{label}: forbidden internal/debug key(s) leaked in state: {forbidden}"


async def probe_protocol_version(uri: str, *, timeout: float = 3.0) -> str:
    """Probe whether a live GameJack server speaks current wire version ('1') or legacy ('1.0')."""
    async with websockets.connect(uri, **_ws_connect_kwargs(uri)) as ws:
        await ws.send(json.dumps({"type": "join", "v": "999"}))
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        reply = json.loads(raw)
        if not isinstance(reply, dict):
            raise ValueError(f"Unexpected non-object probe reply: {reply!r}")
        if reply.get("type") == "error" and reply.get("code") == "version_mismatch":
            return PROTOCOL_VERSION
        if reply.get("type") == "error" and reply.get("code") == "malformed":
            raise ValueError(f"Server rejected version probe as malformed: {reply!r}")
        return "1.0"


async def _expect_error_and_close(
    uri: str,
    join_payload: dict[str, Any],
    expected_code: str,
    label: str,
    *,
    timeout: float,
    forbid_extra_keys: bool = False,
) -> None:
    async with websockets.connect(uri, **_ws_connect_kwargs(uri)) as ws:
        await ws.send(json.dumps(join_payload))
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        reply = json.loads(raw)
        _validate_schema(reply, label)
        assert reply.get("type") == "error", f"{label}: expected error, got {reply}"
        assert reply.get("code") == expected_code, f"{label}: expected code {expected_code!r}, got {reply}"
        if forbid_extra_keys:
            assert set(reply.keys()) == {"type", "code"}, f"{label}: unexpected recovery keys in {reply}"
        try:
            await asyncio.wait_for(ws.recv(), timeout=1.5)
        except ConnectionClosed:
            return
        raise AssertionError(f"{label}: expected server to close connection after handshake error")


def _sample_params_from_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Synthesize minimal schema-valid params for required properties."""
    if not isinstance(schema, dict):
        return {}
    props = schema.get("properties")
    required = schema.get("required")
    if not isinstance(props, dict) or not isinstance(required, list):
        return {}
    sample: dict[str, Any] = {}
    for key in required:
        pspec = props.get(key)
        if not isinstance(pspec, dict):
            continue
        if isinstance(pspec.get("enum"), list) and pspec["enum"]:
            sample[key] = pspec["enum"][0]
            continue
        ptype = pspec.get("type")
        if ptype == "integer":
            minimum = pspec.get("minimum")
            sample[key] = int(minimum) if _is_strict_int(minimum) else 0
        elif ptype == "number":
            minimum = pspec.get("minimum")
            sample[key] = minimum if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) else 0
        elif ptype == "string":
            sample[key] = ""
        elif ptype == "boolean":
            sample[key] = False
        elif ptype == "array":
            sample[key] = []
        elif ptype == "object":
            sample[key] = {}
    return sample


async def _recv_matching(
    client: GameJackClient,
    target_type: str,
    *,
    req_id: str | None = None,
    action_defs: dict[str, Any] | None = None,
    expected_actor: str | None = None,
    timeout: float = 5.0,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_frame: dict[str, Any] | None = None
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError(f"Timed out waiting for {target_type!r} (id={req_id!r})")
        msg = await client.recv(timeout=remaining)
        mtype = msg.get("type")
        if mtype == "frame":
            frame_actor = msg.get("actor")
            effective_defs = (
                client.get_action_defs(frame_actor)
                if (isinstance(frame_actor, str) and frame_actor in client.actor_action_defs)
                else action_defs
            )
            validate_frame(msg, action_defs=effective_defs, label="pushed frame")
            if expected_actor is None or msg.get("actor") == expected_actor:
                last_frame = msg
        elif mtype in ("ack", "error", "warn", "goal_event", "actions_updated", "handoff", "thought_event"):
            _validate_schema(msg, f"msg:{mtype}")

        if mtype == target_type:
            if target_type == "frame" and expected_actor is not None and msg.get("actor") != expected_actor:
                continue
            if req_id is None or msg.get("id") == req_id:
                return msg, last_frame


async def run_conformance(
    uri: str,
    *,
    actors: int = 1,
    skip_origin_check: bool = False,
    read_only: bool = False,
    check_leave: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Run black-box GameJack Protocol conformance checks against a live WebSocket server."""
    if not _is_strict_int(actors) or actors < 1:
        raise ValueError("actors must be a positive integer")

    passed: list[str] = []

    # 1. Cross-origin rejection
    if not skip_origin_check:
        rejected = False
        try:
            async with websockets.connect(uri, **_ws_connect_kwargs(uri, origin="https://evil.example")) as ws:
                await ws.send(json.dumps({"type": "join", "v": PROTOCOL_VERSION}))
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.5)
                    msg = json.loads(raw)
                    rejected = msg.get("type") != "joined"
                except ConnectionClosed:
                    rejected = True
        except Exception:
            rejected = True
        assert rejected, "Origin whitelist: server unexpectedly accepted https://evil.example"
        passed.append("Cross-origin WebSocket rejected")

    # 2. Handshake rejection checks
    await _expect_error_and_close(
        uri,
        {"type": "join", "v": "999"},
        "version_mismatch",
        "handshake:version_mismatch",
        timeout=timeout,
    )
    await _expect_error_and_close(
        uri,
        {"type": "join", "v": PROTOCOL_VERSION, "count": 1, "token": "tok_" + ("a" * 32)},
        "malformed",
        "handshake:mutual_exclusion",
        timeout=timeout,
    )
    await _expect_error_and_close(
        uri,
        {"type": "join", "v": PROTOCOL_VERSION, "token": "tok_" + ("0" * 32)},
        "actor_unauthorized",
        "handshake:invalid_token",
        timeout=timeout,
        forbid_extra_keys=True,
    )
    passed.append("Handshake rejections (version_mismatch, mutual_exclusion, actor_unauthorized)")

    # 3. Fresh join & initial frame
    client = GameJackClient(uri)
    try:
        joined = await client.connect(
            client_info={"name": "gj-check", "version": "0.1.0"},
            count=actors if actors > 1 else None,
            timeout=timeout,
        )
        _validate_schema(joined, "joined")
        assert joined.get("type") == "joined", f"Expected joined, got {joined}"
        assert len(joined["actors"]) == actors, f"Expected {actors} actors, got {len(joined['actors'])}"
        primary = joined["actors"][0]
        primary_actor = str(primary["actor"])
        action_defs = copy.deepcopy(primary.get("action_defs") or joined["action_defs"])
        assert isinstance(action_defs, dict) and len(action_defs) > 0, "action_defs must be non-empty"
        saved_token = str(primary["token"])
        assert _TOKEN_RE.match(saved_token), f"Invalid token format: {saved_token!r}"
        game_info = dict(joined["game"])

        try:
            init_frame, _ = await _recv_matching(
                client,
                "frame",
                action_defs=action_defs,
                expected_actor=primary_actor,
                timeout=1.0,
            )
        except asyncio.TimeoutError:
            await client.sync(actor=primary_actor)
            init_frame, _ = await _recv_matching(
                client,
                "frame",
                action_defs=action_defs,
                expected_actor=primary_actor,
                timeout=timeout,
            )
        validate_frame(init_frame, action_defs=action_defs, expected_actor=primary_actor, label="initial frame")
        passed.append(f"Join handshake & initial frame ({game_info.get('name')} v{game_info.get('version')})")

        # 4. Runtime sync & duplicate join guard
        await client.sync(actor=primary_actor)
        synced_frame, _ = await _recv_matching(
            client,
            "frame",
            action_defs=action_defs,
            expected_actor=primary_actor,
            timeout=timeout,
        )
        assert synced_frame["seq"] >= init_frame["seq"], "sync frame seq regressed"

        await client.send_raw({"type": "join", "v": PROTOCOL_VERSION})
        dup_err, _ = await _recv_matching(client, "error", timeout=timeout)
        assert dup_err.get("code") == "malformed", f"duplicate join expected malformed, got {dup_err}"
        await client.sync(actor=primary_actor)
        cur_frame, _ = await _recv_matching(
            client,
            "frame",
            action_defs=action_defs,
            expected_actor=primary_actor,
            timeout=timeout,
        )
        passed.append("Runtime sync & duplicate join guard (stays open)")

        # 5. Runtime act error recovery checks
        unk_id = f"gjc_unk_{uuid.uuid4().hex[:8]}"
        await client.act("__gj_check_unknown_action__", {}, req_id=unk_id, actor=primary_actor)
        unk_ack, maybe_f = await _recv_matching(
            client,
            "ack",
            req_id=unk_id,
            action_defs=action_defs,
            expected_actor=primary_actor,
            timeout=timeout,
        )
        if maybe_f is not None:
            cur_frame = maybe_f
        assert unk_ack.get("ok") is False and unk_ack.get("code") == "unknown_action", (
            f"Expected unknown_action ack, got {unk_ack}"
        )

        exposed_actions = list(cur_frame["exposed"]["actions"])
        checked_recovery = ["unknown_action"]

        strict_act = next(
            (
                name
                for name in exposed_actions
                if action_defs.get(name, {}).get("kind") == "act"
                and action_defs.get(name, {}).get("strict_seq") is True
            ),
            None,
        )
        if strict_act is not None:
            stale_seq = (int(cur_frame["seq"]) - 1) if int(cur_frame["seq"]) > 0 else 999999
            stale_id = f"gjc_stale_{uuid.uuid4().hex[:8]}"
            stale_params = _sample_params_from_schema(action_defs[strict_act].get("params"))
            await client.act(strict_act, stale_params, req_id=stale_id, actor=primary_actor, state_seq=stale_seq)
            stale_ack, maybe_f = await _recv_matching(
                client,
                "ack",
                req_id=stale_id,
                action_defs=action_defs,
                expected_actor=primary_actor,
                timeout=timeout,
            )
            if maybe_f is not None:
                cur_frame = maybe_f
            assert stale_ack.get("ok") is False and stale_ack.get("code") == "seq_stale", (
                f"Expected seq_stale ack, got {stale_ack}"
            )
            assert _is_strict_int(stale_ack.get("current_seq")), (
                f"seq_stale ack missing integer current_seq: {stale_ack}"
            )
            checked_recovery.append("seq_stale")

        unexposed_act = next(
            (
                name
                for name, adef in action_defs.items()
                if adef.get("kind") == "act" and name not in exposed_actions
            ),
            None,
        )
        if unexposed_act is not None:
            nc_id = f"gjc_nc_{uuid.uuid4().hex[:8]}"
            await client.act(unexposed_act, {}, req_id=nc_id, actor=primary_actor)
            nc_ack, maybe_f = await _recv_matching(
                client,
                "ack",
                req_id=nc_id,
                action_defs=action_defs,
                expected_actor=primary_actor,
                timeout=timeout,
            )
            if maybe_f is not None:
                cur_frame = maybe_f
            assert nc_ack.get("ok") is False and nc_ack.get("code") == "not_controllable", (
                f"Expected not_controllable ack, got {nc_ack}"
            )
            assert isinstance(nc_ack.get("actions"), list), (
                f"not_controllable ack missing actions list: {nc_ack}"
            )
            checked_recovery.append("not_controllable")

        passed.append(f"Act error recovery ({', '.join(checked_recovery)})")

        # 6. Reconnect takeover & token preservation
        await client.close()
        rejoined = await client.connect(
            client_info={"name": "gj-check", "version": "0.1.0"},
            token=saved_token,
            timeout=timeout,
        )
        _validate_schema(rejoined, "rejoined")
        assert rejoined.get("type") == "joined", f"Reconnect failed: {rejoined}"
        re_actor = rejoined["actors"][0]
        assert re_actor["actor"] == primary_actor, "Reconnect changed actor slot"
        assert re_actor["token"] == saved_token, "Reconnect unexpectedly rotated token"
        action_defs = copy.deepcopy(re_actor.get("action_defs") or rejoined["action_defs"])
        await client.sync(actor=primary_actor)
        cur_frame, _ = await _recv_matching(
            client,
            "frame",
            action_defs=action_defs,
            expected_actor=primary_actor,
            timeout=timeout,
        )
        passed.append("Reconnect takeover & token preservation")

        # 7. Live action execution & idempotent dedup replay
        if not read_only:
            candidates = [
                name
                for name in cur_frame["exposed"]["actions"]
                if action_defs.get(name, {}).get("kind") == "act"
                and not action_defs.get(name, {}).get("destructive", False)
                and not (action_defs.get(name, {}).get("params") or {}).get("required")
            ]
            chosen = next((c for c in candidates if c != "restart"), candidates[0] if candidates else None)
            if chosen is not None:
                adef = action_defs[chosen]
                state_seq = int(cur_frame["seq"]) if adef.get("strict_seq") else None
                act_id = f"gjc_ok_{uuid.uuid4().hex[:8]}"
                await client.act(chosen, {}, req_id=act_id, actor=primary_actor, state_seq=state_seq)
                act_ack, _ = await _recv_matching(
                    client,
                    "ack",
                    req_id=act_id,
                    action_defs=action_defs,
                    expected_actor=primary_actor,
                    timeout=timeout,
                )
                if act_ack.get("ok") is True:
                    await client.act(chosen, {}, req_id=act_id, actor=primary_actor, state_seq=state_seq)
                    dup_ack, _ = await _recv_matching(
                        client,
                        "ack",
                        req_id=act_id,
                        action_defs=action_defs,
                        expected_actor=primary_actor,
                        timeout=timeout,
                    )
                    assert dup_ack.get("ok") is True and dup_ack.get("id") == act_id, (
                        f"Dedup replay failed: {dup_ack}"
                    )
                    passed.append(f"Live act ({chosen}) & idempotent dedup replay")
                else:
                    passed.append(f"Live act ({chosen}) returned schema-valid failure ({act_ack.get('code')})")

        # 8. Optional voluntary leave & token revocation check
        if check_leave:
            await client.leave(actor=primary_actor)
            try:
                while True:
                    await client.recv(timeout=1.5)
            except (ConnectionClosed, asyncio.TimeoutError):
                pass
            await client.close()
            await _expect_error_and_close(
                uri,
                {"type": "join", "v": PROTOCOL_VERSION, "token": saved_token},
                "actor_unauthorized",
                "leave:revoked_token",
                timeout=timeout,
                forbid_extra_keys=True,
            )
            passed.append("Voluntary leave closes connection & revokes token")
    finally:
        await client.close()

    return {
        "uri": uri,
        "protocol": PROTOCOL_VERSION,
        "passed": passed,
        "game": game_info,
        "actors": [a["actor"] for a in joined["actors"]],
    }
