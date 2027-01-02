"""GameJack Out pipeline (Spec sections 8.1, 8.4, 8.6, 10.1, 11.5–11.9).

Handles:
- Player & public spectator state isolation guard (forbids seed, god_view, debug_*, _internal_*, omniscient_*, device IDs)
- Omniscient spectator state isolation guard (via dedicated `enqueue_omniscient_frame`)
- Exposed phase name validation (lowercase snake_case)
- Per-actor unsent frame coalescing with monotonic seq guarantee
- Ordering barriers on `ack`, terminal `goal_event`, and `actions_updated` (drops stale unsent frames)
- Ordered non-frame delivery for `handoff` and omniscient `thought_event`
- Bounded `warn` aggregation over a configurable sliding window keeping latest recovery fields and connection ID
- Connection rebinding on actor reconnect takeover
"""

from __future__ import annotations

import copy
import re
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from .types import TERMINAL_GOAL_STATUSES

FORBIDDEN_STATE_PREFIXES: tuple[str, ...] = ("debug_", "_internal_", "omniscient_")
FORBIDDEN_STATE_KEYS: frozenset[str] = frozenset({"seed", "god_view", "device_id", "device_instance_id"})
OMNISCIENT_FORBIDDEN_STATE_PREFIXES: tuple[str, ...] = ("debug_", "_internal_")
OMNISCIENT_FORBIDDEN_STATE_KEYS: frozenset[str] = frozenset({"seed", "device_id", "device_instance_id"})
RESERVED_ACTOR_NAMES: frozenset[str] = frozenset({"spectator", "spectator_omniscient", "$system"})
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass
class OutboundRecord:
    """Flushed outbound wire message routed to an AX Agent Backend connection."""

    conn_id: str | None
    message: dict[str, Any]
    expires_at_ms: int | None = None


def validate_exposed_name(name: str) -> None:
    """Validate that an exposed局面 name is lowercase snake_case (Spec 8.1)."""
    if not isinstance(name, str) or not _SNAKE_CASE_RE.match(name):
        raise ValueError(f"exposed.name must be lowercase snake_case, got {name!r}")


_MAX_STATE_DEPTH = 64


def _scan_state_value(
    value: Any,
    path: str,
    *,
    forbidden_keys: frozenset[str],
    forbidden_prefixes: tuple[str, ...],
    label: str,
    depth: int = 0,
) -> None:
    if depth > _MAX_STATE_DEPTH:
        raise ValueError(f"Maximum state nesting depth ({_MAX_STATE_DEPTH}) exceeded at {path}")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"Non-string key {k!r} in {label} at {path}")
            if k in forbidden_keys or k.startswith(forbidden_prefixes):
                raise ValueError(f"Forbidden key {k!r} in {label} at {path}.{k}")
            _scan_state_value(
                v,
                f"{path}.{k}",
                forbidden_keys=forbidden_keys,
                forbidden_prefixes=forbidden_prefixes,
                label=label,
                depth=depth + 1,
            )
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_state_value(
                item,
                f"{path}[{idx}]",
                forbidden_keys=forbidden_keys,
                forbidden_prefixes=forbidden_prefixes,
                label=label,
                depth=depth + 1,
            )


def validate_player_state(state: dict[str, Any]) -> None:
    """Validate that player / public spectator `state` does not leak forbidden debug/hidden keys.

    Top-level `untrusted` subtree is skipped because it carries user-generated data.
    """
    if not isinstance(state, dict):
        raise ValueError("frame.state must be an object")
    for k, v in state.items():
        if not isinstance(k, str):
            raise ValueError(f"Non-string key {k!r} in player state at state")
        if k == "untrusted":
            continue
        if k in FORBIDDEN_STATE_KEYS or k.startswith(FORBIDDEN_STATE_PREFIXES):
            raise ValueError(f"Forbidden key {k!r} in player state at state.{k}")
        _scan_state_value(
            v,
            f"state.{k}",
            forbidden_keys=FORBIDDEN_STATE_KEYS,
            forbidden_prefixes=FORBIDDEN_STATE_PREFIXES,
            label="player state",
            depth=1,
        )


def validate_omniscient_state(state: dict[str, Any]) -> None:
    """Validate omniscient spectator `state` (allows gameplay hidden truth, still forbids debug/seed/device IDs).

    Top-level `untrusted` subtree is skipped because it carries user-generated data.
    """
    if not isinstance(state, dict):
        raise ValueError("frame.state must be an object")
    for k, v in state.items():
        if not isinstance(k, str):
            raise ValueError(f"Non-string key {k!r} in omniscient state at state")
        if k == "untrusted":
            continue
        if k in OMNISCIENT_FORBIDDEN_STATE_KEYS or k.startswith(OMNISCIENT_FORBIDDEN_STATE_PREFIXES):
            raise ValueError(f"Forbidden key {k!r} in omniscient state at state.{k}")
        _scan_state_value(
            v,
            f"state.{k}",
            forbidden_keys=OMNISCIENT_FORBIDDEN_STATE_KEYS,
            forbidden_prefixes=OMNISCIENT_FORBIDDEN_STATE_PREFIXES,
            label="omniscient state",
            depth=1,
        )


@dataclass
class _ActorOutBucket:
    non_frames: list[OutboundRecord] = field(default_factory=list)
    pending_frame: OutboundRecord | None = None


@dataclass
class _WarnWindow:
    conn_id: str | None
    start_ms: int
    count: int
    extra: dict[str, Any] | None = None


class OutPipeline:
    """Per-actor outbound queue enforcing Spec 8.4 warn aggregation & 8.6 ordering."""

    def __init__(
        self,
        warn_window_ms: int = 1000,
        *,
        max_warn_windows: int = 256,
        max_omniscient_events: int = 4096,
        max_non_frames_per_actor: int = 1024,
    ) -> None:
        if not isinstance(warn_window_ms, int) or isinstance(warn_window_ms, bool) or warn_window_ms <= 0:
            raise ValueError("warn_window_ms must be a positive integer")
        if not isinstance(max_warn_windows, int) or isinstance(max_warn_windows, bool) or max_warn_windows <= 0:
            raise ValueError("max_warn_windows must be a positive integer")
        if not isinstance(max_omniscient_events, int) or isinstance(max_omniscient_events, bool) or max_omniscient_events <= 0:
            raise ValueError("max_omniscient_events must be a positive integer")
        if (
            not isinstance(max_non_frames_per_actor, int)
            or isinstance(max_non_frames_per_actor, bool)
            or max_non_frames_per_actor <= 0
        ):
            raise ValueError("max_non_frames_per_actor must be a positive integer")
        self._warn_window_ms = warn_window_ms
        self._max_warn_windows = max_warn_windows
        self._max_non_frames_per_actor = max_non_frames_per_actor
        self._buckets: OrderedDict[str | None, _ActorOutBucket] = OrderedDict()
        self._last_sent_seq: dict[str, int] = {}
        self._spectator_pending: OrderedDict[str | None, OutboundRecord] = OrderedDict()
        self._last_spectator_seq: int = 0
        self._omniscient_pending: OrderedDict[str | None, OutboundRecord] = OrderedDict()
        self._last_omniscient_seq: int = 0
        self._omniscient_events: deque[OutboundRecord] = deque(maxlen=max_omniscient_events)
        # Keyed by (actor, action, code) so reconnect updates conn_id & latest recovery fields
        self._warn_windows: OrderedDict[tuple[str, str, str], _WarnWindow] = OrderedDict()
        # Isolated unauthorized warns keyed by (conn_id, actor, action, code) so spoofed keys cannot evict player warns
        self._max_unauth_warn_windows = max_warn_windows
        self._unauth_warn_windows: OrderedDict[tuple[str | None, str, str, str], _WarnWindow] = OrderedDict()
        self._unauth_flushed_warns: deque[OutboundRecord] = deque(maxlen=max_warn_windows)

    def _bucket(self, actor: str | None) -> _ActorOutBucket:
        bucket = self._buckets.get(actor)
        if bucket is None:
            bucket = _ActorOutBucket()
            self._buckets[actor] = bucket
        return bucket

    def rebind_actor_conn(self, actor: str, conn_id: str) -> None:
        """Retarget buffered outbound records for `actor` after reconnect takeover.

        Never retargets `actor_unauthorized` records or one-shot `handoff` tickets (drops stale handoffs).
        """
        bucket = self._buckets.get(actor)
        if bucket is not None:
            kept: list[OutboundRecord] = []
            for rec in bucket.non_frames:
                if rec.message.get("type") == "handoff":
                    continue
                if rec.message.get("code") == "actor_unauthorized":
                    kept.append(rec)
                    continue
                rec.conn_id = conn_id
                kept.append(rec)
            bucket.non_frames = kept
            if bucket.pending_frame is not None:
                bucket.pending_frame.conn_id = conn_id
        for key, win in self._warn_windows.items():
            if key[0] == actor:
                win.conn_id = conn_id

    def drop_actor_handoffs(self, actor: str) -> None:
        """Remove any unsent `handoff` tickets queued for `actor` (e.g., on disconnect/leave/kick)."""
        bucket = self._buckets.get(actor)
        if bucket is not None and bucket.non_frames:
            bucket.non_frames = [r for r in bucket.non_frames if r.message.get("type") != "handoff"]

    def clear_omniscient_pending(self) -> None:
        """Clear unsent omniscient spectator frames and thought events (used on `relock_omniscient`)."""
        self._omniscient_pending.clear()
        self._omniscient_events.clear()

    def _append_non_frame(self, bucket: _ActorOutBucket, rec: OutboundRecord) -> None:
        if len(bucket.non_frames) >= self._max_non_frames_per_actor:
            evict_idx: int | None = None
            for idx, existing in enumerate(bucket.non_frames):
                if existing.message.get("type") == "warn":
                    evict_idx = idx
                    break
            if evict_idx is not None:
                bucket.non_frames.pop(evict_idx)
            elif rec.message.get("type") == "warn":
                return
            else:
                bucket.non_frames.pop(0)
        bucket.non_frames.append(rec)

    def enqueue_ack(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Enqueue an `ack` and drop any unsent older frame for that actor (Spec 8.6)."""
        actor = msg.get("actor")
        bucket = self._bucket(actor if isinstance(actor, str) else None)
        bucket.pending_frame = None
        self._append_non_frame(bucket, OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_goal_event(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Enqueue a `goal_event`; terminal events drop unsent older frames (Spec 8.6)."""
        actor = msg.get("actor")
        bucket = self._bucket(actor if isinstance(actor, str) else None)
        if msg.get("status") in TERMINAL_GOAL_STATUSES:
            bucket.pending_frame = None
        self._append_non_frame(bucket, OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_barrier_event(
        self,
        conn_id: str | None,
        msg: dict[str, Any],
        actor: str | None = None,
    ) -> None:
        """Enqueue an ordered barrier message (e.g., `actions_updated`) dropping stale unsent frames."""
        target_actor = actor if actor is not None else (msg.get("actor") if isinstance(msg.get("actor"), str) else None)
        bucket = self._bucket(target_actor)
        bucket.pending_frame = None
        self._append_non_frame(bucket, OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_non_frame(
        self,
        conn_id: str | None,
        msg: dict[str, Any],
        actor: str | None = None,
        *,
        expires_at_ms: int | None = None,
    ) -> None:
        """Enqueue a non-frame control message (e.g., `handoff`) without dropping pending frames."""
        target_actor = actor if actor is not None else (msg.get("actor") if isinstance(msg.get("actor"), str) else None)
        bucket = self._bucket(target_actor)
        self._append_non_frame(
            bucket,
            OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg), expires_at_ms=expires_at_ms),
        )

    def enqueue_thought_event(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Enqueue an omniscient spectator `thought_event` (never coalesced or dropped)."""
        self._omniscient_events.append(OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_error(
        self,
        conn_id: str | None,
        msg: dict[str, Any],
        actor: str | None = None,
    ) -> None:
        """Enqueue a protocol `error` (never dropped)."""
        bucket = self._bucket(actor)
        self._append_non_frame(bucket, OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg)))

    def enqueue_spectator_frame(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Validate and coalesce a public read-only spectator frame."""
        state = msg.get("state")
        validate_player_state(state)  # type: ignore[arg-type]
        seq = msg.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ValueError("frame.seq must be an integer")
        min_spec_seq = self._last_spectator_seq
        existing = self._spectator_pending.get(conn_id)
        if existing is not None:
            pending_seq = int(existing.message["seq"])
            if pending_seq > min_spec_seq:
                min_spec_seq = pending_seq
        if seq < min_spec_seq:
            raise ValueError(f"Non-monotonic frame.seq for actor 'spectator': {seq} < {min_spec_seq}")
        self._spectator_pending[conn_id] = OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg))

    def enqueue_omniscient_frame(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Validate and coalesce an authorized omniscient spectator frame."""
        state = msg.get("state")
        validate_omniscient_state(state)  # type: ignore[arg-type]
        seq = msg.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ValueError("frame.seq must be an integer")
        min_omni_seq = self._last_omniscient_seq
        existing = self._omniscient_pending.get(conn_id)
        if existing is not None:
            pending_seq = int(existing.message["seq"])
            if pending_seq > min_omni_seq:
                min_omni_seq = pending_seq
        if seq < min_omni_seq:
            raise ValueError(f"Non-monotonic frame.seq for actor 'spectator_omniscient': {seq} < {min_omni_seq}")
        self._omniscient_pending[conn_id] = OutboundRecord(conn_id=conn_id, message=copy.deepcopy(msg))

    def enqueue_frame(self, conn_id: str | None, msg: dict[str, Any]) -> None:
        """Validate and coalesce a player `frame` (ALWAYS enforces player anti-leak guard, Spec 8.1 & 8.6)."""
        actor = msg.get("actor")
        if not isinstance(actor, str) or not actor:
            raise ValueError("frame.actor must be a non-empty string")
        if actor == "spectator":
            self.enqueue_spectator_frame(conn_id, msg)
            return
        if actor == "spectator_omniscient":
            raise ValueError("Use enqueue_omniscient_frame() for reserved 'spectator_omniscient' frames")

        validate_player_state(msg.get("state"))  # type: ignore[arg-type]

        seq = msg.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ValueError("frame.seq must be an integer")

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
        """Aggregate a signal/thought `warn` within the sliding `warn_window_ms` window (Spec 8.4).

        Always refreshes `conn_id` and `extra` so flushed recovery payloads reflect the latest state
        and reconnect target. Bounded by `max_warn_windows` to prevent memory exhaustion DoS.
        """
        if code == "actor_unauthorized":
            ukey = (conn_id, actor, action, code)
            uwin = self._unauth_warn_windows.get(ukey)
            if uwin is not None:
                if now_ms >= uwin.start_ms + self._warn_window_ms:
                    self._flush_unauth_warn_key(ukey, uwin)
                    self._unauth_warn_windows.pop(ukey, None)
                    self._unauth_warn_windows[ukey] = _WarnWindow(
                        conn_id=conn_id,
                        start_ms=now_ms,
                        count=1,
                        extra=copy.deepcopy(extra) if extra else None,
                    )
                else:
                    uwin.count += 1
                    if extra is not None:
                        uwin.extra = copy.deepcopy(extra)
                    self._unauth_warn_windows.move_to_end(ukey)
            else:
                if len(self._unauth_warn_windows) >= self._max_unauth_warn_windows:
                    oldest_ukey, oldest_uwin = self._unauth_warn_windows.popitem(last=False)
                    self._flush_unauth_warn_key(oldest_ukey, oldest_uwin)
                self._unauth_warn_windows[ukey] = _WarnWindow(
                    conn_id=conn_id,
                    start_ms=now_ms,
                    count=1,
                    extra=copy.deepcopy(extra) if extra else None,
                )
            return

        key = (actor, action, code)
        win = self._warn_windows.get(key)
        if win is not None:
            if now_ms >= win.start_ms + self._warn_window_ms:
                self._flush_warn_key(key, win)
                self._warn_windows.pop(key, None)
                self._warn_windows[key] = _WarnWindow(
                    conn_id=conn_id,
                    start_ms=now_ms,
                    count=1,
                    extra=copy.deepcopy(extra) if extra else None,
                )
            else:
                win.count += 1
                win.conn_id = conn_id
                if extra is not None:
                    win.extra = copy.deepcopy(extra)
                self._warn_windows.move_to_end(key)
        else:
            if len(self._warn_windows) >= self._max_warn_windows:
                oldest_key, oldest_win = self._warn_windows.popitem(last=False)
                self._flush_warn_key(oldest_key, oldest_win)
            self._warn_windows[key] = _WarnWindow(
                conn_id=conn_id,
                start_ms=now_ms,
                count=1,
                extra=copy.deepcopy(extra) if extra else None,
            )

    def _flush_warn_key(
        self,
        key: tuple[str, str, str],
        win: _WarnWindow,
    ) -> None:
        actor, action, code = key
        warn_msg: dict[str, Any] = {
            "type": "warn",
            "actor": actor,
            "action": action,
            "code": code,
            "count": win.count,
        }
        if win.extra:
            warn_msg.update(win.extra)
        self._append_non_frame(self._bucket(actor), OutboundRecord(conn_id=win.conn_id, message=warn_msg))

    def _flush_unauth_warn_key(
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
        self._unauth_flushed_warns.append(OutboundRecord(conn_id=conn_id, message=warn_msg))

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

        expired_unauth_keys = [
            key
            for key, win in self._unauth_warn_windows.items()
            if force_warns or now_ms >= win.start_ms + self._warn_window_ms
        ]
        for key in expired_unauth_keys:
            win = self._unauth_warn_windows.pop(key)
            self._flush_unauth_warn_key(key, win)

        flushed: list[OutboundRecord] = []
        for actor, bucket in self._buckets.items():
            if bucket.non_frames:
                for rec in bucket.non_frames:
                    if rec.expires_at_ms is not None and now_ms >= rec.expires_at_ms:
                        continue
                    flushed.append(rec)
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

        # Emit omniscient frames BEFORE omniscient thought_events so thoughts never overtake their frame
        if self._omniscient_pending:
            for rec in self._omniscient_pending.values():
                rec_seq = int(rec.message["seq"])
                if rec_seq > self._last_omniscient_seq:
                    self._last_omniscient_seq = rec_seq
                flushed.append(rec)
            self._omniscient_pending.clear()

        if self._omniscient_events:
            flushed.extend(self._omniscient_events)
            self._omniscient_events.clear()

        if self._unauth_flushed_warns:
            flushed.extend(self._unauth_flushed_warns)
            self._unauth_flushed_warns.clear()

        return flushed
