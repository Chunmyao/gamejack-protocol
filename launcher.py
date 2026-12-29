"""GameJack (GJ) v0.4 — Zero-Terminal Unified Web Control Hub.

Runs a lightweight stdlib HTTP server (default http://127.0.0.1:8760/) that serves
`portal.html` with 3 top-level entry points:
  1. Human Entry (Elite-Poker React GUI :5173 or GameJack console :8765/?mode=play)
  2. Agent Entry & Config Center (API/Mock spawner, MCP copyable config, WS/Voice info)
  3. Preserved Entry (God-view live broadcast & original 3-column debug console)

Security & hygiene:
- Raw API keys are passed ONLY via child process env or written to gitignored `.env`.
- GET /api/status NEVER returns raw API key secrets (only boolean `has_*_key` flags).
- Zero external dependencies beyond Python stdlib.
"""

from __future__ import annotations

import argparse
import collections
import hmac
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
PORTAL_HTML_PATH = ROOT_DIR / "portal.html"
ENV_FILE_PATH = ROOT_DIR / ".env"
EP_DIR = ROOT_DIR / "third_party" / "Elite-Poker"
VENV_PYTHON = ROOT_DIR / ".venv" / "bin" / "python"
MCP_BRIDGE_PATH = ROOT_DIR / "mcp_bridge.py"
AI_DRIVER_PATH = ROOT_DIR / "ai_driver.py"
A11Y_SHELL_PATH = ROOT_DIR / "a11y_shell.py"

EXTRA_PATH_DIRS = ["/opt/homebrew/bin", "/usr/local/bin"]
ALLOWED_ENV_KEYS = (
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "OPENAI_BASE_URL",
)

logging.basicConfig(
    level=logging.INFO,
    format="[launcher %(asctime)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("gamejack.launcher")


def _augmented_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    cur_path = env.get("PATH", "")
    parts = [p for p in cur_path.split(":") if p]
    for d in reversed(EXTRA_PATH_DIRS):
        if d not in parts:
            parts.insert(0, d)
    env["PATH"] = ":".join(parts)
    env["PYTHONUNBUFFERED"] = "1"
    if extra:
        env.update(extra)
    return env


def _python_bin() -> str:
    if VENV_PYTHON.is_file():
        return str(VENV_PYTHON)
    return sys.executable


def _is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _load_env_file(path: Path = ENV_FILE_PATH) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip()
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            if key in ALLOWED_ENV_KEYS:
                data[key] = val
    except OSError:
        pass
    return data


def _save_env_file(updates: dict[str, str], path: Path = ENV_FILE_PATH) -> None:
    existing_lines: list[str] = []
    if path.is_file():
        try:
            existing_lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            existing_lines = []

    applied: set[str] = set()
    new_lines: list[str] = []
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in updates and updates[k]:
                new_lines.append(f'{k}="{updates[k]}"')
                applied.add(k)
                continue
        new_lines.append(raw_line)

    for k, v in updates.items():
        if k in ALLOWED_ENV_KEYS and v and k not in applied:
            new_lines.append(f'{k}="{v}"')

    path.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _terminate_proc(proc: subprocess.Popen[Any] | None, timeout: float = 3.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.08)

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


@dataclass
class _ManagedAgent:
    agent_id: str
    name: str
    mode: str
    model: str
    uri: str
    proc: subprocess.Popen[str]
    started_at: float
    logs: collections.deque[str] = field(default_factory=lambda: collections.deque(maxlen=30))

    def to_dict(self) -> dict[str, Any]:
        rc = self.proc.poll()
        return {
            "id": self.agent_id,
            "name": self.name,
            "mode": self.mode,
            "model": self.model,
            "uri": self.uri,
            "pid": self.proc.pid,
            "running": rc is None,
            "exit_code": rc,
            "started_at": self.started_at,
            "logs": list(self.logs),
        }


class GameJackHub:
    """Thread-safe subprocess orchestrator and HTTP API backend for GameJack."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8760,
        *,
        gj_port: int = 8765,
        ep_be_port: int = 3000,
        ep_fe_port: int = 5173,
        auto_start: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.gj_port = gj_port
        self.ep_be_port = ep_be_port
        self.ep_fe_port = ep_fe_port
        self.auto_start = auto_start
        self.api_token: str = secrets.token_urlsafe(32)

        self._lock = threading.Lock()
        self._active_game: str | None = None
        self._game_settings: dict[str, Any] = {}
        self._game_procs: dict[str, subprocess.Popen[str]] = {}
        self._agents: dict[str, _ManagedAgent] = {}
        self._agent_seq = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        if self._httpd is None:
            return self.port
        return int(self._httpd.server_address[1])

    def _pipe_reader(self, stream: Any, sink: collections.deque[str] | None, tag: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                text = line.rstrip("\r\n")
                if not text:
                    continue
                if sink is not None:
                    sink.append(text)
                else:
                    logger.info("[%s] %s", tag, text)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _spawn_process(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        log_sink: collections.deque[str] | None = None,
        tag: str = "proc",
    ) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd or ROOT_DIR),
            env=_augmented_env(extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        if proc.stdout is not None:
            t = threading.Thread(target=self._pipe_reader, args=(proc.stdout, log_sink, tag), daemon=True)
            t.start()
        return proc

    def get_env_summary(self) -> dict[str, Any]:
        file_env = _load_env_file()
        gemini_key = file_env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
        openai_key = file_env.get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        return {
            "has_gemini_key": bool(gemini_key.strip()),
            "has_openai_key": bool(openai_key.strip()),
            "gemini_model": file_env.get("GEMINI_MODEL") or os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
            "openai_model": file_env.get("OPENAI_MODEL") or os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
            "openai_base_url": file_env.get("OPENAI_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        }

    def save_env_config(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        updates: dict[str, str] = {}
        mapping = {
            "gemini_api_key": "GEMINI_API_KEY",
            "gemini_model": "GEMINI_MODEL",
            "openai_api_key": "OPENAI_API_KEY",
            "openai_model": "OPENAI_MODEL",
            "openai_base_url": "OPENAI_BASE_URL",
        }
        for field_name, env_key in mapping.items():
            val = payload.get(field_name)
            if isinstance(val, str) and val.strip():
                updates[env_key] = val.strip()
        if "OPENAI_BASE_URL" in updates and "OPENAI_API_KEY" not in updates:
            file_env = _load_env_file()
            saved_base = (
                file_env.get("OPENAI_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
            ).strip()
            if updates["OPENAI_BASE_URL"].rstrip("/") != saved_base.rstrip("/"):
                return 400, {
                    "ok": False,
                    "error": "修改 openai_base_url 时必须同时提供 openai_api_key，禁止将已保存的密钥配给新地址。",
                }
        if updates:
            _save_env_file(updates)
        return 200, {"ok": True, "env": self.get_env_summary()}

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            active_game = self._active_game
            settings = dict(self._game_settings)
            agents_list = [a.to_dict() for a in self._agents.values()]
            proc_states = {k: (p.poll() is None) for k, p in self._game_procs.items()}

        ep_be_up = _is_port_open("127.0.0.1", self.ep_be_port)
        ep_fe_up = _is_port_open("127.0.0.1", self.ep_fe_port)
        gj_up = _is_port_open("127.0.0.1", self.gj_port)

        return {
            "ok": True,
            "active_game": active_game,
            "settings": settings,
            "services": {
                "elite_backend": {
                    "port": self.ep_be_port,
                    "url": f"ws://127.0.0.1:{self.ep_be_port}",
                    "running": ep_be_up,
                    "managed": proc_states.get("ep_backend", False),
                },
                "elite_frontend": {
                    "port": self.ep_fe_port,
                    "url": f"http://127.0.0.1:{self.ep_fe_port}/",
                    "running": ep_fe_up,
                    "managed": proc_states.get("ep_frontend", False),
                },
                "gamejack_server": {
                    "port": self.gj_port,
                    "http_url": f"http://127.0.0.1:{self.gj_port}/",
                    "ws_url": f"ws://127.0.0.1:{self.gj_port}",
                    "running": gj_up,
                    "managed": proc_states.get("gamejack", False),
                },
            },
            "urls": {
                "portal": f"http://127.0.0.1:{self.bound_port}/",
                "human_poker": f"http://127.0.0.1:{self.ep_fe_port}/",
                "human_gamejack": f"http://127.0.0.1:{self.gj_port}/?mode=play",
                "spectate_broadcast": f"http://127.0.0.1:{self.gj_port}/?mode=spectate&view=broadcast",
                "debug_console": f"http://127.0.0.1:{self.gj_port}/",
            },
            "agents": agents_list,
            "env": self.get_env_summary(),
            "elite_poker_installed": (EP_DIR / "backend" / "server.js").is_file()
            and (EP_DIR / "frontend" / "node_modules").is_dir(),
        }

    def get_mcp_config(self) -> dict[str, Any]:
        py = _python_bin()
        bridge = str(MCP_BRIDGE_PATH)
        ws_uri = f"ws://127.0.0.1:{self.gj_port}"
        codex_toml = (
            "[mcp_servers.gamejack]\n"
            f'command = "{py}"\n'
            f'args = ["{bridge}", "--uri", "{ws_uri}"]\n'
        )
        generic_json = json.dumps(
            {
                "mcpServers": {
                    "gamejack": {
                        "command": py,
                        "args": [bridge, "--uri", ws_uri],
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        )
        prompts = {
            "elite_poker": (
                "你现在是一名德州扑克高手，请通过 GameJack MCP 陪我打牌，严格遵守："
                '先调用 gamejack_join(name="MCP-Poker")；只要 status != "finished"，'
                "严禁停止回复或问我是否继续；若 waiting_for_opponent=true 或 available_actions 为空，"
                "立刻调用 gamejack_wait_turn(timeout_sec=60)；轮到你时立刻调用 gamejack_act，"
                "thought 必填 1~2 句中文算计，加注时可选在 speech 里放一句中文狠话；直到 status == \"finished\" 才总结。"
            ),
            "liars_dice": (
                "你现在是一名《吹牛骰子》高手，请通过 GameJack MCP 陪我打完一整局，严格遵守："
                '先调用 gamejack_join(name="MCP-Dice")；只要 status != "finished"，严禁停止回复；'
                "若 waiting_for_opponent=true 或 available_actions 为空，立刻调用 gamejack_wait_turn(timeout_sec=60)；"
                "轮到你时立刻调用 gamejack_act，thought 必填 1~2 句中文算计，叫点时可在 speech 里飙一句中文垃圾话。"
            ),
            "2048": (
                '调用 gamejack_join(name="MCP-2048")，只要 status != "finished" 严禁输出多余文字，'
                "连续调用 gamejack_act_batch 每次规划 3~5 步（delay_ms=100，每步 thought 不超过 10 个字），直到结束汇报分数。"
            ),
        }
        return {
            "ok": True,
            "ws_uri": ws_uri,
            "python": py,
            "mcp_bridge": bridge,
            "codex_toml": codex_toml,
            "generic_json": generic_json,
            "prompts": prompts,
            "voice_cmd": f'"{py}" "{A11Y_SHELL_PATH}" --uri "{ws_uri}" --name "我"',
            "ai_driver_mock_cmd": f'"{py}" "{AI_DRIVER_PATH}" --uri "{ws_uri}" --name "AI-Poker" --mock --delay 0.8',
        }

    def stop_game_stack(self, *, stop_agents: bool = True) -> None:
        if stop_agents:
            self.stop_agent(stop_all=True)
        with self._lock:
            procs = list(self._game_procs.values())
            self._game_procs.clear()
            self._active_game = None
            self._game_settings = {}
        for p in procs:
            _terminate_proc(p)

    def start_game(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        game = str(payload.get("game") or "elite_poker").strip()
        if game not in ("elite_poker", "liars_dice", "2048"):
            return 400, {"ok": False, "error": f"不支持的游戏类型：{game}"}

        if game == "elite_poker" and not (EP_DIR / "backend" / "server.js").is_file():
            return 400, {"ok": False, "error": "未找到 third_party/Elite-Poker，请先安装。"}

        lobby_name = str(payload.get("lobby_name") or "GameJack Table").strip()[:32] or "GameJack Table"
        chips = max(100, int(payload.get("chips") or 1000))
        sb = max(1, int(payload.get("sb") or 10))
        bb = max(sb, int(payload.get("bb") or 20))
        match_hands = max(0, int(payload.get("match_hands") or 0))
        dice = max(1, min(10, int(payload.get("dice") or 5)))
        goal = int(payload.get("goal") or 2048)

        # Cleanly stop any previous game stack & agents
        self.stop_game_stack(stop_agents=True)
        time.sleep(0.25)

        py = _python_bin()
        started: dict[str, subprocess.Popen[str]] = {}
        try:
            if game == "elite_poker":
                if not _is_port_open("127.0.0.1", self.ep_be_port):
                    started["ep_backend"] = self._spawn_process(
                        ["node", "server.js"],
                        cwd=EP_DIR / "backend",
                        extra_env={"PORT": str(self.ep_be_port)},
                        tag="ep-be",
                    )
                    # Wait briefly for Node WS server
                    for _ in range(30):
                        if _is_port_open("127.0.0.1", self.ep_be_port):
                            break
                        time.sleep(0.1)

                if not _is_port_open("127.0.0.1", self.ep_fe_port):
                    started["ep_frontend"] = self._spawn_process(
                        ["npm", "run", "dev", "--", "--host", "127.0.0.1", "--port", str(self.ep_fe_port)],
                        cwd=EP_DIR / "frontend",
                        tag="ep-fe",
                    )

                started["gamejack"] = self._spawn_process(
                    [
                        py,
                        str(ROOT_DIR / "server.py"),
                        "--game",
                        "elite_poker",
                        "--port",
                        str(self.gj_port),
                        "--elite-url",
                        f"ws://127.0.0.1:{self.ep_be_port}",
                        "--lobby-name",
                        lobby_name,
                        "--chips",
                        str(chips),
                        "--sb",
                        str(sb),
                        "--bb",
                        str(bb),
                        "--match-hands",
                        str(match_hands),
                    ],
                    tag="gj-poker",
                )
                settings: dict[str, Any] = {
                    "lobby_name": lobby_name,
                    "chips": chips,
                    "sb": sb,
                    "bb": bb,
                    "match_hands": match_hands,
                }
            elif game == "liars_dice":
                started["gamejack"] = self._spawn_process(
                    [
                        py,
                        str(ROOT_DIR / "server.py"),
                        "--game",
                        "liars_dice",
                        "--port",
                        str(self.gj_port),
                        "--dice",
                        str(dice),
                    ],
                    tag="gj-dice",
                )
                settings = {"dice": dice}
            else:
                started["gamejack"] = self._spawn_process(
                    [
                        py,
                        str(ROOT_DIR / "server.py"),
                        "--game",
                        "2048",
                        "--port",
                        str(self.gj_port),
                        "--goal",
                        str(goal),
                    ],
                    tag="gj-2048",
                )
                settings = {"goal": goal}

            # Brief wait for GameJack port to come up
            for _ in range(30):
                if _is_port_open("127.0.0.1", self.gj_port):
                    break
                time.sleep(0.1)

        except Exception as exc:
            for p in started.values():
                _terminate_proc(p)
            return 500, {"ok": False, "error": f"启动失败：{exc}"}

        with self._lock:
            self._game_procs = started
            self._active_game = game
            self._game_settings = settings

        return 200, self.get_status()

    def spawn_agent(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        name = str(payload.get("name") or "AI-Agent").strip()[:32] or "AI-Agent"
        mode = str(payload.get("mode") or "mock").strip().lower()
        if mode not in ("mock", "gemini", "openai"):
            return 400, {"ok": False, "error": f"不支持的 AI 模式：{mode}"}

        try:
            delay = max(0.0, min(10.0, float(payload.get("delay", 0.8))))
        except (TypeError, ValueError):
            delay = 0.8

        uri = str(payload.get("uri") or f"ws://127.0.0.1:{self.gj_port}").strip()
        api_key = str(payload.get("api_key") or "").strip()
        model = str(payload.get("model") or "").strip()
        base_url = str(payload.get("base_url") or "").strip()
        save_env = bool(payload.get("save_env", False))

        file_env = _load_env_file()
        child_env: dict[str, str] = {}
        env_updates: dict[str, str] = {}
        cmd = [_python_bin(), str(AI_DRIVER_PATH), "--uri", uri, "--name", name, "--delay", str(delay)]
        effective_model = "generic-mock"

        if mode == "mock":
            cmd.append("--mock")
            # Clear provider keys so ai_driver always stays in mock mode
            child_env["GEMINI_API_KEY"] = ""
            child_env["OPENAI_API_KEY"] = ""
        elif mode == "gemini":
            resolved_key = api_key or file_env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY", "").strip()
            if not resolved_key:
                return 400, {"ok": False, "error": "请填写 Gemini API Key（或先保存到本地 .env）。"}
            effective_model = model or file_env.get("GEMINI_MODEL") or os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
            child_env["GEMINI_API_KEY"] = resolved_key
            child_env["GEMINI_MODEL"] = effective_model
            child_env["OPENAI_API_KEY"] = ""
            if save_env:
                if api_key:
                    env_updates["GEMINI_API_KEY"] = api_key
                env_updates["GEMINI_MODEL"] = effective_model
        else:
            saved_base = (
                file_env.get("OPENAI_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
            ).strip()
            # Security: never send a locally stored API key to a caller-supplied custom base_url.
            if base_url and base_url.rstrip("/") != saved_base.rstrip("/") and not api_key:
                return 400, {
                    "ok": False,
                    "error": "指定自定义 base_url 时必须显式提供 api_key，禁止复用本地已保存的密钥。",
                }
            resolved_key = api_key or file_env.get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY", "").strip()
            resolved_base = base_url or saved_base
            if not resolved_key:
                return 400, {"ok": False, "error": "请填写 OpenAI 兼容 API Key（本地 Ollama 可随意填如 ollama）。"}
            effective_model = model or file_env.get("OPENAI_MODEL") or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
            child_env["OPENAI_API_KEY"] = resolved_key
            child_env["OPENAI_MODEL"] = effective_model
            child_env["OPENAI_BASE_URL"] = resolved_base
            child_env["GEMINI_API_KEY"] = ""
            if save_env:
                if api_key:
                    env_updates["OPENAI_API_KEY"] = api_key
                env_updates["OPENAI_MODEL"] = effective_model
                env_updates["OPENAI_BASE_URL"] = resolved_base

        if env_updates:
            _save_env_file(env_updates)

        with self._lock:
            self._agent_seq += 1
            agent_id = f"agent_{self._agent_seq}"

        logs: collections.deque[str] = collections.deque(maxlen=30)
        proc = self._spawn_process(cmd, extra_env=child_env, log_sink=logs, tag=agent_id)
        agent = _ManagedAgent(
            agent_id=agent_id,
            name=name,
            mode=mode,
            model=effective_model,
            uri=uri,
            proc=proc,
            started_at=time.time(),
            logs=logs,
        )
        with self._lock:
            self._agents[agent_id] = agent

        logger.info("已召唤 AI [%s]: %s (mode=%s, model=%s -> %s)", agent_id, name, mode, effective_model, uri)
        return 200, {"ok": True, "agent": agent.to_dict(), "env": self.get_env_summary()}

    def stop_agent(self, agent_id: str | None = None, *, stop_all: bool = False) -> dict[str, Any]:
        targets: list[_ManagedAgent] = []
        with self._lock:
            if stop_all:
                targets = list(self._agents.values())
                self._agents.clear()
            elif agent_id and agent_id in self._agents:
                targets = [self._agents.pop(agent_id)]
        for a in targets:
            _terminate_proc(a.proc)
        return {"ok": True, "stopped": [a.agent_id for a in targets]}

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        hub = self

        class HubHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _send_json(self, code: int, data: dict[str, Any]) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> dict[str, Any] | None:
                length_raw = self.headers.get("Content-Length", "0")
                try:
                    length = int(length_raw)
                except ValueError:
                    return None
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 65536))
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    return parsed if isinstance(parsed, dict) else None
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None

            def _validate_host_and_origin(self) -> tuple[bool, str]:
                allowed_hosts = {"127.0.0.1", "localhost", "::1"}
                host_hdr = (self.headers.get("Host") or "").strip()
                if host_hdr:
                    parsed_host = urllib.parse.urlparse(f"http://{host_hdr}")
                    if (parsed_host.hostname or "").lower() not in allowed_hosts:
                        return False, "不允许的 Host 头。"
                origin_hdr = (self.headers.get("Origin") or "").strip()
                if origin_hdr:
                    parsed_origin = urllib.parse.urlparse(origin_hdr)
                    if (
                        parsed_origin.scheme != "http"
                        or (parsed_origin.hostname or "").lower() not in allowed_hosts
                        or parsed_origin.port != hub.bound_port
                    ):
                        return False, "不允许的跨域 Origin。"
                return True, ""

            def _check_api_token(self) -> bool:
                provided = (self.headers.get("X-GJ-Token") or "").strip()
                return bool(provided) and hmac.compare_digest(provided, hub.api_token)

            def do_GET(self) -> None:  # noqa: N802
                ok_ho, err_ho = self._validate_host_and_origin()
                if not ok_ho:
                    self._send_json(403, {"ok": False, "error": err_ho})
                    return

                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path in ("/", "/index.html", "/portal.html"):
                    if not PORTAL_HTML_PATH.is_file():
                        self.send_error(404, "portal.html not found")
                        return
                    html_text = PORTAL_HTML_PATH.read_text(encoding="utf-8")
                    meta_tag = f'<meta name="gj-hub-token" content="{hub.api_token}" />'
                    if "</head>" in html_text:
                        html_text = html_text.replace("</head>", f"  {meta_tag}\n</head>", 1)
                    else:
                        html_text = meta_tag + "\n" + html_text
                    body = html_text.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/api/status":
                    if not self._check_api_token():
                        self._send_json(401, {"ok": False, "error": "缺少或无效的 X-GJ-Token。"})
                        return
                    self._send_json(200, hub.get_status())
                elif path == "/api/config/mcp":
                    if not self._check_api_token():
                        self._send_json(401, {"ok": False, "error": "缺少或无效的 X-GJ-Token。"})
                        return
                    self._send_json(200, hub.get_mcp_config())
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                ok_ho, err_ho = self._validate_host_and_origin()
                if not ok_ho:
                    self._send_json(403, {"ok": False, "error": err_ho})
                    return
                if not self._check_api_token():
                    self._send_json(401, {"ok": False, "error": "缺少或无效的 X-GJ-Token。"})
                    return
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    self._send_json(415, {"ok": False, "error": "Content-Type 必须为 application/json。"})
                    return

                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                body = self._read_json_body()
                if body is None:
                    self._send_json(400, {"ok": False, "error": "请求体必须是合法 JSON。"})
                    return

                if path == "/api/game/start":
                    code, resp = hub.start_game(body)
                    self._send_json(code, resp)
                elif path == "/api/game/stop":
                    hub.stop_game_stack(stop_agents=True)
                    self._send_json(200, hub.get_status())
                elif path == "/api/agents/spawn":
                    code, resp = hub.spawn_agent(body)
                    self._send_json(code, resp)
                elif path == "/api/agents/stop":
                    resp = hub.stop_agent(
                        agent_id=str(body.get("agent_id") or "") or None,
                        stop_all=bool(body.get("all", False)),
                    )
                    self._send_json(200, resp)
                elif path == "/api/env/save":
                    code, resp = hub.save_env_config(body)
                    self._send_json(code, resp)
                elif path == "/api/shutdown":
                    self._send_json(200, {"ok": True, "msg": "正在关闭全部服务..."})
                    threading.Thread(target=hub.shutdown_async, daemon=True).start()
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})

        return HubHandler

    def start_background(self) -> None:
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        self._httpd.daemon_threads = True
        self._server_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._server_thread.start()
        logger.info("GameJack 统一入口已启动: http://%s:%d/", self.host, self.bound_port)
        if self.auto_start and self.auto_start != "none":
            self.start_game({"game": self.auto_start})

    def shutdown_async(self) -> None:
        time.sleep(0.2)
        self.stop_all()

    def stop_all(self) -> None:
        self.stop_game_stack(stop_agents=True)
        httpd = self._httpd
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            self._httpd = None
        logger.info("GameJack 统一入口已关闭。")

    def serve_forever(self, *, open_browser: bool = False) -> None:
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        self._httpd.daemon_threads = True
        url = f"http://{self.host}:{self.bound_port}/"
        logger.info("GameJack 统一入口已启动: %s", url)

        if self.auto_start and self.auto_start != "none":
            threading.Thread(
                target=self.start_game,
                args=({"game": self.auto_start},),
                daemon=True,
            ).start()

        if open_browser:
            threading.Timer(0.4, lambda: webbrowser.open(url)).start()

        def _handle_sig(_signum: int, _frame: Any) -> None:
            threading.Thread(target=self.stop_all, daemon=True).start()

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)
        try:
            self._httpd.serve_forever()
        finally:
            self.stop_all()


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack (GJ) v0.4 Unified Web Control Hub")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8760)
    parser.add_argument("--gj-port", type=int, default=8765)
    parser.add_argument("--ep-be-port", type=int, default=3000)
    parser.add_argument("--ep-fe-port", type=int, default=5173)
    parser.add_argument(
        "--auto-start",
        choices=["none", "elite_poker", "liars_dice", "2048"],
        default="elite_poker",
    )
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()

    hub = GameJackHub(
        host=args.host,
        port=args.port,
        gj_port=args.gj_port,
        ep_be_port=args.ep_be_port,
        ep_fe_port=args.ep_fe_port,
        auto_start=args.auto_start,
    )
    hub.serve_forever(open_browser=args.open_browser)


if __name__ == "__main__":
    main()
