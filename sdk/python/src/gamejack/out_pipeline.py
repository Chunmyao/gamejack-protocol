"""GameJack Out pipeline (Spec sections 8.1, 8.4, 8.6, 10.1).

Handles:
- Player state isolation guard (forbids seed, god_view, debug_*, _internal_*)
- Exposed phase name validation (lowercase snake_case)
- Per-actor unsent frame coalescing with monotonic seq guarantee
- Ordering barrier on `ack` and terminal `goal_event` (drops stale unsent frames)
- `warn` aggregation over a configurable sliding window (default 1000 ms)
"""

from __future__ import annotations

import copy
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .types import TERMINAL_GOAL_STATUSES

FORBIDDEN_STATE_PREFIXES: tuple[str, ...] = ("debug_", "_internal_")
FORBIDDEN_STATE_KEYS: frozenset[str] = frozenset({"seed", "god_view"})
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass
class OutboundRecord:
    """Flushed outbound wire message routed to an AX Agent Backend connection."""

    conn_id: str | None
    message: dict[str, Any]


def validate_exposed_name(name: str) -> None:
    """Validate that an exposed局面 name is lowercase snake_case (Spec 8.1)."""
    if not isinstance(name, str) or not _SNAKE_CASE_RE.match(name):
        raise ValueError(f"exposed.name must be lowercase snake_case, got {name!r}")


def _scan_state_value(value: Any, path: str) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            if k in FORBIDDEN_STATE_KEYS or k.startswith(FORBIDDEN_STATE_PREFIXES):
                raise ValueError(f"Forbidden key {k!r} in player state at {path}.{k}")
            _scan_state_value(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_state_value(item, f"{path}[{idx}]")


def validate_player_state(state: dict[str, Any]) -> None:
    """Validate that player `state` does not leak forbidden debug/hidden keys.

    Top-level `untrusted` subtree is skipped because it carries user-generated data.
    """
    if not isinstance(state, dict):
        raise ValueError("frame.state must be an object")
    for k, v in state.items():
        if not isinstance(k, str):
            continue
        if k == "untrusted":
            continue
        if k in FORBIDDEN_STATE_KEYS or k.startswith(FORBIDDEN_STATE_PREFIXES):
            raise ValueError(f"Forbidden key {k!r} in player state at state.{k}")
        _scan_state_value(v, f"state.{k}")


@dataclass
class _ActorOutBucket:
    non_frames: list[OutboundRecord] = field(default_factory=list)
    pending_frame: OutboundRecord | None = None


@dataclass
class _WarnWindow:
    start_ms: int
    count: int
    extra: dict[str, Any] | None = None


class OutPipeline:
    """Per-actor outbound queue enforcing Spec 8.4 warn aggregation & 8.6 ordering."""

    def __init__(self, warn_window_ms: int = 1000) -> None:
        if not isinstance(warn_window_ms, int) or isinstance(warn_window_ms, bool) or warn_window_ms <= 0:
            raise ValueError("warn_window_ms must be a positive integer")
        self._warn_window_ms = warn_window_ms
        self._buckets: OrderedDict[str | None, _ActorOutBucket] = OrderedDict()
        self._last_sent_seq: dict[str, int] = {}
        self._spectator_pending: OrderedDict[str | None, OutboundRecord] = OrderedDict()
        self._last_spectator_seq: int = 0
        self._warn_windows: OrderedDict[tuple[str | None, str, str, str], _WarnWindow] = OrderedDict()

    def _bucket(self, actor: str | None) -> _ActorOutBucket:
        bucket = self._buckets.get(actor)
        if bucket is None:
            bucket = _ActorOutBucket()
            self._buckets[actor] = bucket
        return bucket

    def enqueue_ack(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Enqueue an `ack` and drop any unsent older frame for that actor (Spec 8.6)."""
        actor = msg.get("actor")
        bucket = self._bucket(actor if isinstance(actor, str) else None)
        bucket.pending_frame = None
        bucket.non_frames.append(OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_goal_event(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Enqueue a `goal_event`; terminal events drop unsent older frames (Spec 8.6)."""
        actor = msg.get("actor")
        bucket = self._bucket(actor if isinstance(actor, str) else None)
        if msg.get("status") in TERMINAL_GOAL_STATUSES:
            bucket.pending_frame = None
        bucket.non_frames.append(OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_error(
        self,
        conn_id: str | None,
        msg: dict[str, Any],
        actor: str | None = None,
    ) -> None:
        """Enqueue a protocol `error` (never dropped)."""
        bucket = self._bucket(actor)
        bucket.non_frames.append(OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_frame(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Validate and coalesce an outbound `frame` for its actor (Spec 8.1 & 8.6)."""
        actor = msg.get("actor")
        if not isinstance(actor, str) or not actor:
            raise ValueError("frame.actor must be a non-empty string")
        state = msg.get("state")
        validate_player_state(state)  # type: ignore[arg-type]

        seq = msg.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ValueError("frame.seq must be an integer")

        if actor == "spectator":
            min_spec_seq = self._last_spectator_seq
            existing = self._spectator_pending.get(conn_id)
            if existing is not None:
                pending_seq = int(existing.message["seq"])
                if pending_seq > min_spec_seq:
                    min_spec_seq = pending_seq
            if seq < min_spec_seq:
                raise ValueError(f"Non-monotonic frame.seq for actor {actor!r}: {seq} < {min_spec_seq}")
            self._spectator_pending[conn_id] = OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg))
            return

        min_seq = self._last_sent_seq.get(actor, 0)
        bucket = self._bucket(actor)
        if bucket.pending_frame is not None:
            pending_seq = int(bucket.pending_frame.message["seq"])
            if pending_seq > min_seq:
                min_seq = pending_seq
        if seq < min_seq:
            raise ValueError(f"Non-monotonic frame.seq for actor {actor!r}: {seq} < {min_seq}")

        bucket.pending_frame = OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg))

    def record_warn(
        self,
        conn_id: str | None,
        actor: str,
        action: str,
        code: str,
        now_ms: int,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Aggregate a signal `warn` within the sliding `warn_window_ms` window (Spec 8.4)."""
        key = (conn_id, actor, action, code)
        win = self._warn_windows.get(key)
        if win is not None:
            if now_ms >= win.start_ms + self._warn_window_ms:
                self._flush_warn_key(key, win)
                self._warn_windows.pop(key, None)
                self._warn_windows[key] = _WarnWindow(
                    start_ms=now_ms,
                    count=1,
                    extra=copy.deepcopy(extra) if extra else None,
                )
            else:
                win.count += 1
        else:
            self._warn_windows[key] = _WarnWindow(
                start_ms=now_ms,
                count=1,
                extra=copy.deepcopy(extra) if extra else None,
            )

    def _flush_warn_key(
        self,
        key: tuple[str | None, str, str, str],
        win: _WarnWindow,
    ) -> None:
        conn_id, actor, action, code = key
        warn_msg: dict[str, Any] = {
            "type": "warn",
            "actor": actor,
            "action": action,
            "code": code,
            "count": win.count,
        }
        if win.extra:
            warn_msg.update(win.extra)
        self._bucket(actor).non_frames.append(OutboundRecord(conn_id=conn_id, message=warn_msg))

    def flush(self, now_ms: int, *, force_warns: bool = False) -> list[OutboundRecord]:
        """Flush expired warns (or all if force_warns), then emit non-frames and latest frames."""
        expired_keys = [
            key
            for key, win in self._warn_windows.items()
            if force_warns or now_ms >= win.start_ms + self._warn_window_ms
        ]
        for key in expired_keys:
            win = self._warn_windows.pop(key)
            self._flush_warn_key(key, win)

        flushed: list[OutboundRecord] = []
        for actor, bucket in self._buckets.items():
            if bucket.non_frames:
                flushed.extend(bucket.non_frames)
            if bucket.pending_frame is not None:
                if isinstance(actor, str):
                    self._last_sent_seq[actor] = int(bucket.pending_frame.message["seq"])
                flushed.append(bucket.pending_frame)
        self._buckets.clear()
        if self._spectator_pending:
            for rec in self._spectator_pending.values():
                rec_seq = int(rec.message["seq"])
                if rec_seq > self._last_spectator_seq:
                    self._last_spectator_seq = rec_seq
                flushed.append(rec)
            self._spectator_pending.clear()
        return flushed
