"""Lightweight local runtime instance discovery for GameJack Protocol.

Allows natively launched GameJack games (e.g., double-clicked desktop `.exe`
switching to `watch` or `assist` mode) to advertise their loopback WebSocket
endpoint so `gamejack-hub` or external AX tools can discover them automatically.

Discovery files contain ONLY public endpoint metadata and MUST NEVER store
session tokens, API keys, or other secrets.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import time
from pathlib import Path
from typing import Any

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def default_registry_dir() -> Path:
    """Return the platform-default directory for local GameJack instance records."""
    override = os.environ.get("GJ_REGISTRY_DIR", "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "GameJack" / "instances"
    return Path.home() / ".gamejack" / "instances"


def _resolve_registry_dir(registry_dir: Path | str | None) -> Path:
    return Path(registry_dir) if registry_dir is not None else default_registry_dir()


def is_pid_alive(pid: int) -> bool:
    """Return True if a local OS process with `pid` appears to be running."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False

    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def normalize_connect_host(bind_host: str) -> str:
    """Convert wildcard bind addresses into a connectable loopback host."""
    host = bind_host.strip()
    if host == "0.0.0.0":
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def slugify_game_id(name: str) -> str:
    """Produce a safe lowercase game identifier from a display name."""
    raw = name.strip().lower().replace(" ", "-")
    slug = _SLUG_RE.sub("-", raw).strip("-_")
    return slug or "game"


def _build_ws_uri(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"ws://[{host}]:{port}"
    return f"ws://{host}:{port}"


def _safe_record_filename(session_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", session_id.strip())
    return f"{cleaned or 'instance'}.json"


def register_instance(
    *,
    session_id: str,
    game_name: str,
    game_version: str,
    bind_host: str,
    port: int,
    game_id: str | None = None,
    mode: str | None = None,
    capabilities: dict[str, bool] | None = None,
    requires_auth: bool | None = None,
    auth_schemes: list[str] | None = None,
    pid: int | None = None,
    started_at_ms: int | None = None,
    registry_dir: Path | str | None = None,
) -> Path:
    """Atomically write a local discovery JSON record (strictly without secrets)."""
    reg_dir = _resolve_registry_dir(registry_dir)
    reg_dir.mkdir(parents=True, exist_ok=True)

    connect_host = normalize_connect_host(bind_host)
    resolved_port = int(port)
    resolved_game_id = (
        game_id
        or os.environ.get("GJ_GAME_ID", "").strip()
        or slugify_game_id(game_name)
    )
    resolved_pid = int(pid if pid is not None else os.getpid())
    resolved_started = int(started_at_ms if started_at_ms is not None else time.time() * 1000)

    from .agent_backend import PROTOCOL_VERSION

    record: dict[str, Any] = {
        "schema_version": 1,
        "instance_id": session_id,
        "protocol_version": PROTOCOL_VERSION,
        "game_id": resolved_game_id,
        "game_name": game_name,
        "game_version": game_version,
        "session_id": session_id,
        "host": connect_host,
        "port": resolved_port,
        "uri": _build_ws_uri(connect_host, resolved_port),
        "pid": resolved_pid,
        "mode": mode,
        "started_at_ms": resolved_started,
    }
    if capabilities is not None:
        record["capabilities"] = {str(k): bool(v) for k, v in capabilities.items()}
    if requires_auth is not None:
        record["requires_auth"] = bool(requires_auth)
    if auth_schemes:
        record["auth_schemes"] = [str(s) for s in auth_schemes if isinstance(s, str) and s]

    target = reg_dir / _safe_record_filename(session_id)
    tmp = reg_dir / f"{target.name}.{os.getpid()}.tmp"
    payload = json.dumps(record, ensure_ascii=False, indent=2)
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, target)
    return target


def unregister_instance(
    session_id: str,
    *,
    registry_dir: Path | str | None = None,
) -> bool:
    """Remove a discovery record if present. Returns True if a file was removed."""
    reg_dir = _resolve_registry_dir(registry_dir)
    target = reg_dir / _safe_record_filename(session_id)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False


def list_live_instances(
    *,
    registry_dir: Path | str | None = None,
    prune_stale: bool = True,
) -> list[dict[str, Any]]:
    """Return live discovered GameJack instances sorted deterministically."""
    reg_dir = _resolve_registry_dir(registry_dir)
    if not reg_dir.is_dir():
        return []

    instances: list[dict[str, Any]] = []
    for path in reg_dir.glob("*.json"):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            if prune_stale:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            continue

        if not isinstance(raw, dict):
            if prune_stale:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            continue

        pid = raw.get("pid")
        port = raw.get("port")
        uri = raw.get("uri")
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not isinstance(uri, str)
            or not uri
            or not is_pid_alive(pid)
        ):
            if prune_stale:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            continue

        instances.append(raw)

    def _safe_int(val: Any) -> int:
        if isinstance(val, bool) or val is None:
            return 0
        try:
            return int(val)
        except (TypeError, ValueError):
            return 0

    instances.sort(
        key=lambda r: (
            _safe_int(r.get("started_at_ms")),
            str(r.get("game_id") or ""),
            _safe_int(r.get("port")),
        )
    )
    return instances
