"""Standalone GameJack Protocol AI Console (external AX semantic viewer + LLM driver).

Runs independently from any game executable. Connects over WebSocket using
`GameJackClient`, serves a local browser UI (`ai_console.html`) displaying the
pure semantic view received by AI/accessibility clients, and supports rule-based
demo play as well as OpenAI-compatible and Anthropic Messages LLM APIs.

API keys and session tokens are kept strictly in process memory and are never
logged, written to disk, or returned by `/api/state`.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import functools
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from collections import deque
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent
_SDK_SRC = _REPO_ROOT / "sdk" / "python" / "src"
for _p in (str(_HERE), str(_SDK_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gamejack import GameJackClient  # noqa: E402

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "rule_2048": {
        "label": "本地演示策略（免 Key）",
        "api_type": "rule",
        "base_url": "",
        "model": "heuristic-2048",
        "models": ["heuristic-2048"],
        "needs_key": False,
    },
    "deepseek": {
        "label": "DeepSeek",
        "api_type": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "needs_key": True,
    },
    "openai": {
        "label": "OpenAI",
        "api_type": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4.1-mini",
        "models": ["gpt-4.1-mini", "gpt-4.1", "gpt-4o", "o4-mini"],
        "needs_key": True,
    },
    "gemini": {
        "label": "Google Gemini",
        "api_type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "needs_key": True,
    },
    "anthropic": {
        "label": "Anthropic Claude",
        "api_type": "anthropic",
        "base_url": "https://api.anthropic.com/v1/messages",
        "model": "claude-sonnet-4-20250514",
        "models": ["claude-sonnet-4-20250514", "claude-3-5-haiku-latest"],
        "needs_key": True,
    },
    "openrouter": {
        "label": "OpenRouter",
        "api_type": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "deepseek/deepseek-chat-v3-0324",
        "models": [
            "deepseek/deepseek-chat-v3-0324",
            "openai/gpt-4.1-mini",
            "anthropic/claude-sonnet-4",
        ],
        "needs_key": True,
    },
    "ollama": {
        "label": "Ollama (本地免 Key)",
        "api_type": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "models": ["qwen2.5:7b", "llama3.1:8b", "deepseek-r1:8b"],
        "needs_key": False,
    },
    "custom": {
        "label": "自定义 OpenAI 兼容",
        "api_type": "openai",
        "base_url": "",
        "model": "",
        "models": [],
        "needs_key": True,
    },
}

DEFAULT_SYSTEM_PROMPT = (
    "你正在通过 GameJack 纯语义协议操作游戏。\n"
    "原则：\n"
    "1. 只能从当前帧 exposed.actions 提供的合法动作中选择一个执行。\n"
    "2. 若当前是 2048，保持最大方块稳定在左下角并维持单调梯度，优先合并并留出空格。\n"
    "3. 除非局势明确需要或用户要求，不要随意调用 restart 或修改无障碍设置（如 set_rumble）。\n"
    "4. 可在 intent/thought 中用简短中文说明意图与推理依据（仅在控制台本地展示）。"
)

PERSONA_PRESETS: dict[str, dict[str, str]] = {
    "default": {
        "label": "通用语义决策（默认）",
        "prompt": DEFAULT_SYSTEM_PROMPT,
    },
    "cautious": {
        "label": "稳健控风险",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：极度重视安全性与空格/容错余量，在 thought 中简述主要风险。",
    },
    "aggressive": {
        "label": "激进冲高分",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：追求连环合并和高分爆发，局势允许时敢于果断推进。",
    },
    "assist_narrator": {
        "label": "无障碍口述解说",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：在 thought 中用简明、自然的中文向人类玩家口述当前局面、可行动作及无障碍状态（如有）。",
    },
}

_RULE_PREFER_ORDER: tuple[str, ...] = ("left", "down", "right", "up")


def _now_ts() -> str:
    return time.strftime("%H:%M:%S")


def _is_loopback_url(url: str) -> bool:
    low = url.lower()
    return (
        low.startswith("http://127.0.0.1")
        or low.startswith("http://localhost")
        or low.startswith("http://[::1]")
    )


def _extract_json_object(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return None


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float = 45.0,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if _is_loopback_url(url)
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"LLM HTTP {exc.code}: {body}") from exc


def _build_tools(act_actions: list[str], action_defs: dict[str, Any]) -> list[dict[str, Any]]:
    action_hints = []
    for name in act_actions:
        adef = action_defs.get(name) or {}
        desc = str(adef.get("description") or "").strip()
        action_hints.append(f"{name}: {desc}" if desc else name)
    action_desc = "必须从当前合法动作中选择其一：" + "；".join(action_hints) if action_hints else "动作名称"
    return [
        {
            "type": "function",
            "function": {
                "name": "gamejack_act",
                "description": "向 GameJack 游戏提交一步语义动作。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": act_actions,
                            "description": action_desc,
                        },
                        "params": {
                            "type": "object",
                            "description": "动作参数对象；无参数动作传 {}",
                        },
                        "intent": {
                            "type": "string",
                            "description": "简短中文意图标签（仅在控制台展示）",
                        },
                        "thought": {
                            "type": "string",
                            "description": "简短中文推理依据（仅在控制台展示）",
                        },
                    },
                    "required": ["action"],
                },
            },
        }
    ]


def _format_board(board: list[list[Any]]) -> str:
    return "\n".join(" ".join(f"{str(v):>4}" for v in row) for row in board)


def _is_2d_matrix(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) > 0
        and all(isinstance(row, list) and len(row) > 0 and all(not isinstance(cell, (dict, list)) for cell in row) for row in value)
    )


def _format_frame_prompt(
    frame: dict[str, Any],
    action_defs: dict[str, Any],
    game_info: dict[str, Any] | None,
) -> str:
    exposed = frame.get("exposed") or {}
    phase = str(exposed.get("name") or "")
    raw_actions = list(exposed.get("actions") or ())
    act_actions = [a for a in raw_actions if (action_defs.get(a) or {}).get("kind") == "act"]
    state = frame.get("state") or {}
    game_name = (game_info or {}).get("name") or "unknown"

    lines = [
        f"game={game_name} seq={frame.get('seq')} exposed={phase}",
        "legal_actions:",
    ]
    for name in act_actions:
        adef = action_defs.get(name) or {}
        desc = str(adef.get("description") or "").strip()
        params_schema = adef.get("params") or {}
        required = params_schema.get("required") or []
        req_hint = f" [required_params={required}]" if required else ""
        lines.append(f"  - {name}: {desc}{req_hint}")

    scalars: list[str] = []
    for k, v in state.items():
        if k in ("board", "settings", "menu"):
            continue
        if not isinstance(v, (dict, list)):
            scalars.append(f"{k}={v}")
    if scalars:
        lines.append("state: " + " ".join(scalars))

    board = state.get("board")
    if _is_2d_matrix(board):
        lines.append("board:")
        lines.append(_format_board(board))

    if "settings" in state:
        lines.append(f"settings: {json.dumps(state['settings'], ensure_ascii=False)}")
    if "menu" in state:
        lines.append(f"menu: {json.dumps(state['menu'], ensure_ascii=False)}")

    # Include any other non-scalar state fields for generic games
    for k, v in state.items():
        if k in ("board", "settings", "menu"):
            continue
        if isinstance(v, (dict, list)):
            lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")

    lines.append("请调用 gamejack_act 执行下一步。")
    return "\n".join(lines)


def _call_openai(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, int, int]:
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = f"{endpoint}/chat/completions"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "system", "content": system_prompt}, *messages],
        "tools": tools,
        "tool_choice": "auto",
        "temperature": 0.2,
    }
    data = _http_post_json(endpoint, payload, headers)
    usage = data.get("usage") or {}
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    choices = data.get("choices") or []
    if not choices:
        return None, pt, ct
    msg = choices[0].get("message") or {}
    tool_calls = msg.get("tool_calls") or []
    if tool_calls:
        fn = tool_calls[0].get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        parsed = _extract_json_object(raw_args) if isinstance(raw_args, str) else raw_args
        if isinstance(parsed, dict):
            return parsed, pt, ct
    content = msg.get("content")
    if isinstance(content, str):
        parsed = _extract_json_object(content)
        if isinstance(parsed, dict):
            return parsed, pt, ct
    return None, pt, ct


def _call_anthropic(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, int, int]:
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/messages"):
        endpoint = f"{endpoint}/v1/messages"
    ant_tools = [
        {
            "name": t["function"]["name"],
            "description": t["function"]["description"],
            "input_schema": t["function"]["parameters"],
        }
        for t in tools
    ]
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": 512,
        "system": system_prompt,
        "messages": messages,
        "tools": ant_tools,
        "temperature": 0.2,
    }
    data = _http_post_json(endpoint, payload, headers)
    usage = data.get("usage") or {}
    pt = int(usage.get("input_tokens") or 0)
    ct = int(usage.get("output_tokens") or 0)
    for block in data.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "gamejack_act":
            inp = block.get("input")
            if isinstance(inp, dict):
                return inp, pt, ct
    for block in data.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parsed = _extract_json_object(str(block.get("text") or ""))
            if isinstance(parsed, dict):
                return parsed, pt, ct
    return None, pt, ct


class AIConsoleController:
    """Single-owner asyncio controller managing a GameJack WebSocket session and AI loop."""

    def __init__(self, default_ws_uri: str = "ws://127.0.0.1:8765") -> None:
        self._lock = threading.Lock()
        self._ws_uri: str = default_ws_uri
        self._connected: bool = False
        self._session_id: str | None = None
        self._game: dict[str, Any] | None = None
        self._actor: str | None = None
        self._action_defs: dict[str, Any] = {}
        self._latest_frame: dict[str, Any] | None = None
        self._last_ack: dict[str, Any] | None = None
        self._saved_tokens: dict[str, str] = {}

        self._ai_running: bool = False
        self._ai_status: str = "idle"
        self._provider: str = "rule_2048"
        self._model: str = "heuristic-2048"
        self._turns: int = 0
        self._prompt_tokens: int = 0
        self._completion_tokens: int = 0
        self._last_error: str = ""

        self._thoughts: deque[dict[str, Any]] = deque(maxlen=80)
        self._events: deque[dict[str, Any]] = deque(maxlen=120)

        # Asyncio loop internals (owned exclusively by background thread)
        self._client: GameJackClient | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._ai_task: asyncio.Task[None] | None = None
        self._pending_acks: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._frame_event: asyncio.Event | None = None
        self._frame_version: int = 0

        self._loop_ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run_loop_thread, name="gj-ai-console", daemon=True)
        self._thread.start()
        self._loop_ready.wait(timeout=5.0)

    def _run_loop_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._frame_event = asyncio.Event()
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                loop.close()
                self._loop = None

    def _submit(self, coro: Any, timeout: float = 15.0) -> Any:
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("控制台后台事件循环未运行")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def _log_event(self, direction: str, kind: str, summary: str) -> None:
        entry = {"ts": _now_ts(), "dir": direction, "type": kind, "summary": summary}
        with self._lock:
            self._events.appendleft(entry)

    def _fail_all_pending_acks(self, reason: str) -> None:
        for req_id, fut in list(self._pending_acks.items()):
            self._pending_acks.pop(req_id, None)
            if not fut.done():
                fut.set_result({"type": "ack", "id": req_id, "ok": False, "code": reason})

    # ── Async internals ───────────────────────────────────────────────────

    async def _stop_ai_task(self) -> None:
        task = self._ai_task
        self._ai_task = None
        with self._lock:
            self._ai_running = False
            if self._ai_status in ("thinking", "waiting_paused"):
                self._ai_status = "idle"
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _stop_reader_task(self) -> None:
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _close_client_no_leave(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass

    async def _wait_for_frame_update(self, prev_version: int, timeout: float) -> bool:
        assert self._frame_event is not None
        deadline = asyncio.get_running_loop().time() + timeout
        while self._frame_version == prev_version:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            self._frame_event.clear()
            if self._frame_version != prev_version:
                return True
            try:
                await asyncio.wait_for(self._frame_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return False
        return True

    async def _reader_loop(self, client: GameJackClient) -> None:
        try:
            while self._client is client:
                msg = await client.recv(timeout=60.0)
                mtype = str(msg.get("type") or "")
                if mtype == "frame":
                    seq = msg.get("seq")
                    exposed = msg.get("exposed") or {}
                    phase = exposed.get("name", "")
                    actions = exposed.get("actions") or []
                    with self._lock:
                        self._latest_frame = copy.deepcopy(msg)
                    self._frame_version += 1
                    if self._frame_event is not None:
                        self._frame_event.set()
                    self._log_event("IN", "frame", f"seq={seq} phase={phase} actions={actions}")
                elif mtype == "ack":
                    req_id = str(msg.get("id") or "")
                    ok = msg.get("ok")
                    code = msg.get("code")
                    with self._lock:
                        self._last_ack = copy.deepcopy(msg)
                    fut = self._pending_acks.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    detail = f"id={req_id} ok={ok}" + (f" code={code}" if code else "")
                    self._log_event("IN", "ack", detail)
                elif mtype == "warn":
                    self._log_event("IN", "warn", f"code={msg.get('code')} count={msg.get('count', 1)}")
                elif mtype == "error":
                    code = str(msg.get("code") or "error")
                    with self._lock:
                        self._last_error = f"server error: {code}"
                    self._log_event("IN", "error", f"code={code}")
                elif mtype == "goal_event":
                    self._log_event(
                        "IN",
                        "goal_event",
                        f"goal={msg.get('goal_id')} status={msg.get('status')}",
                    )
                else:
                    self._log_event("IN", mtype or "unknown", str(msg)[:120])
        except asyncio.TimeoutError:
            # Keep waiting on idle connection if still active
            if self._client is client:
                self._reader_task = asyncio.create_task(self._reader_loop(client))
                return
        except asyncio.CancelledError:
            return
        except Exception as exc:
            if self._client is client:
                self._client = None
                with self._lock:
                    self._connected = False
                    if self._ai_running:
                        self._ai_status = "error"
                        self._last_error = f"连接断开：{exc}"
                self._fail_all_pending_acks("disconnected")
                ai_task = self._ai_task
                self._ai_task = None
                with self._lock:
                    self._ai_running = False
                if ai_task is not None and not ai_task.done():
                    ai_task.cancel()
                self._log_event("SYS", "disconnect", f"连接已断开（{type(exc).__name__}）")

    async def _connect_async(self, ws_uri: str) -> dict[str, Any]:
        ws_uri = ws_uri.strip()
        if not (ws_uri.startswith("ws://") or ws_uri.startswith("wss://")):
            raise ValueError("WebSocket 地址必须以 ws:// 或 wss:// 开头")

        await self._stop_ai_task()
        await self._stop_reader_task()
        await self._close_client_no_leave()
        self._fail_all_pending_acks("disconnected")

        with self._lock:
            saved_token = self._saved_tokens.get(ws_uri)
            self._ws_uri = ws_uri
            self._connected = False
            self._latest_frame = None
            self._last_ack = None
            self._last_error = ""

        client = GameJackClient(ws_uri)
        client_info = {"name": "gj-ai-console", "version": "0.1.0"}
        reconnected_flag = False
        try:
            reply = await client.connect(client_info=client_info, token=saved_token, timeout=5.0)
            if saved_token and reply.get("type") == "error" and reply.get("code") == "actor_unauthorized":
                self._log_event("SYS", "reconnect", "旧令牌已失效（actor_unauthorized），自动重新申请会话")
                reply = await client.connect(client_info=client_info, token=None, timeout=5.0)
            elif saved_token and reply.get("type") == "joined":
                reconnected_flag = True
        except Exception as exc:
            await client.close()
            err_msg = f"无法连接到 {ws_uri}：{exc}"
            with self._lock:
                self._last_error = err_msg
            raise RuntimeError(err_msg) from exc

        if reply.get("type") != "joined":
            code = str(reply.get("code") or "unknown")
            await client.close()
            if code == "room_full":
                msg = "连接被拒绝（room_full）：槽位已被占用或已退出。请在游戏内将模式切换一次（本地 -> 观战 AI / 无障碍）以重置会话。"
            else:
                msg = f"握手失败：{code}"
            with self._lock:
                self._last_error = msg
            self._log_event("SYS", "error", msg)
            raise RuntimeError(msg)

        actors = list(reply.get("actors") or ())
        if not actors:
            await client.close()
            raise RuntimeError("握手成功但未分配任何 actor 槽位")
        actor = str(actors[0]["actor"])
        tok = client.tokens.get(actor)

        with self._lock:
            self._session_id = reply.get("session_id")
            self._game = copy.deepcopy(reply.get("game"))
            self._actor = actor
            self._action_defs = copy.deepcopy(reply.get("action_defs") or {})
            if tok:
                self._saved_tokens[ws_uri] = tok
            self._connected = True
            self._last_error = ""
            self._ai_status = "idle"

        self._client = client
        prev_ver = self._frame_version
        self._reader_task = asyncio.create_task(self._reader_loop(client))
        tag = "重连成功" if reconnected_flag else "已连接"
        self._log_event("SYS", "joined", f"{tag} {ws_uri} actor={actor}")

        got = await self._wait_for_frame_update(prev_ver, 0.6)
        if not got and self._client is client:
            await client.sync()
            self._log_event("OUT", "sync", "请求初始语义帧")
            await self._wait_for_frame_update(prev_ver, 0.9)

        return self.get_state()

    async def _disconnect_async(self) -> dict[str, Any]:
        await self._stop_ai_task()
        await self._stop_reader_task()
        await self._close_client_no_leave()
        self._fail_all_pending_acks("disconnected")
        with self._lock:
            self._connected = False
            if self._ai_status in ("thinking", "waiting_paused"):
                self._ai_status = "idle"
        self._log_event("SYS", "disconnect", "已主动断开（保留重连令牌）")
        return self.get_state()

    async def _sync_async(self) -> dict[str, Any]:
        client = self._client
        if client is None or not self._connected:
            raise RuntimeError("尚未连接到游戏")
        prev_ver = self._frame_version
        await client.sync()
        self._log_event("OUT", "sync", "手动请求同步最新语义帧")
        await self._wait_for_frame_update(prev_ver, 1.0)
        return self.get_state()

    async def _send_act_and_wait(
        self,
        action: str,
        params: dict[str, Any] | None,
        *,
        state_seq: int | None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        client = self._client
        if client is None or not self._connected:
            raise RuntimeError("尚未连接到游戏")
        req_id = f"r_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_acks[req_id] = fut
        clean_params = params if isinstance(params, dict) else {}
        try:
            await client.act(action, clean_params, req_id=req_id, state_seq=state_seq)
            seq_tag = f" state_seq={state_seq}" if state_seq is not None else ""
            self._log_event("OUT", "act", f"id={req_id} action={action}{seq_tag}")
            ack = await asyncio.wait_for(fut, timeout=timeout)
            return ack
        except asyncio.TimeoutError:
            self._pending_acks.pop(req_id, None)
            return {"type": "ack", "id": req_id, "ok": False, "code": "timeout"}
        except Exception:
            self._pending_acks.pop(req_id, None)
            raise

    async def _manual_action_async(self, action: str, params: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            connected = self._connected
            frame = copy.deepcopy(self._latest_frame)
            action_defs = copy.deepcopy(self._action_defs)
        if not connected or self._client is None:
            raise RuntimeError("尚未连接到游戏")
        if frame is None:
            raise RuntimeError("尚未收到语义帧，请先点同步")
        if not isinstance(action, str) or not action.strip():
            raise ValueError("action 不能为空")
        action = action.strip()
        adef = action_defs.get(action) or {}
        strict_seq = bool(adef.get("strict_seq", False))
        prev_ver = self._frame_version
        ack = await self._send_act_and_wait(
            action,
            params or {},
            state_seq=int(frame["seq"]) if strict_seq else None,
        )
        if ack.get("ok") is True:
            await self._wait_for_frame_update(prev_ver, 1.0)
        return {"ok": bool(ack.get("ok")), "ack": ack, "state": self.get_state()}

    async def _ai_loop(
        self,
        *,
        api_type: str,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        step_delay: float,
        history_turns: int,
        auto_restart: bool,
    ) -> None:
        history: deque[dict[str, Any]] = deque(maxlen=history_turns * 2)
        try:
            while True:
                with self._lock:
                    if not self._ai_running or not self._connected:
                        break
                    frame = copy.deepcopy(self._latest_frame)
                    action_defs = copy.deepcopy(self._action_defs)
                    game_info = copy.deepcopy(self._game)

                if frame is None:
                    prev_ver = self._frame_version
                    await self._wait_for_frame_update(prev_ver, 0.5)
                    continue

                seq = int(frame["seq"])
                exposed = frame.get("exposed") or {}
                phase = str(exposed.get("name") or "")
                raw_actions = list(exposed.get("actions") or ())
                act_actions = [a for a in raw_actions if (action_defs.get(a) or {}).get("kind") == "act"]

                if phase == "paused" or not act_actions:
                    with self._lock:
                        self._ai_status = "waiting_paused"
                    prev_ver = self._frame_version
                    await self._wait_for_frame_update(prev_ver, 0.5)
                    continue

                action = ""
                params: dict[str, Any] = {}
                intent = ""
                thought = ""
                user_msg = ""
                pt = 0
                ct = 0
                t0 = time.monotonic()

                if phase in ("game_over", "won"):
                    if auto_restart and "restart" in act_actions:
                        action = "restart"
                        params = {}
                        intent = "自动重开"
                        thought = f"本局结束（{phase}），自动开新局"
                    else:
                        with self._lock:
                            self._ai_status = "finished"
                            self._ai_running = False
                        self._log_event("SYS", "ai", f"对局结束（{phase}），AI 自动停止")
                        break
                else:
                    with self._lock:
                        self._ai_status = "thinking"

                    if api_type == "rule":
                        action = next((d for d in _RULE_PREFER_ORDER if d in act_actions), "")
                        if not action:
                            action = next((a for a in act_actions if a != "restart"), act_actions[0])
                        params = {}
                        intent = f"规则策略：{action}"
                        thought = f"从合法动作 {act_actions} 中按优先序选择 {action}"
                    else:
                        user_msg = _format_frame_prompt(frame, action_defs, game_info)
                        tools = _build_tools(act_actions, action_defs)
                        call_msgs = [*history, {"role": "user", "content": user_msg}]
                        if api_type == "anthropic":
                            decision, pt, ct = await asyncio.to_thread(
                                _call_anthropic,
                                base_url=base_url,
                                api_key=api_key,
                                model=model,
                                system_prompt=system_prompt,
                                messages=call_msgs,
                                tools=tools,
                            )
                        else:
                            decision, pt, ct = await asyncio.to_thread(
                                _call_openai,
                                base_url=base_url,
                                api_key=api_key,
                                model=model,
                                system_prompt=system_prompt,
                                messages=call_msgs,
                                tools=tools,
                            )

                        with self._lock:
                            self._prompt_tokens += pt
                            self._completion_tokens += ct

                        if isinstance(decision, dict):
                            cand = str(decision.get("action") or decision.get("name") or "").strip()
                            if cand in act_actions:
                                action = cand
                                raw_p = decision.get("params")
                                if isinstance(raw_p, dict):
                                    params = raw_p
                            raw_i = decision.get("intent")
                            raw_t = decision.get("thought")
                            if isinstance(raw_i, str):
                                intent = raw_i.strip()
                            if isinstance(raw_t, str):
                                thought = raw_t.strip()

                        if not action:
                            action = next((a for a in act_actions if a != "restart"), act_actions[0])
                            params = {}
                            note = f"（模型未返回合法动作，回退为 {action}）"
                            thought = f"{thought} {note}".strip()

                with self._lock:
                    if not self._ai_running or not self._connected:
                        break
                    cur_frame = self._latest_frame
                    cur_seq = int(cur_frame["seq"]) if cur_frame is not None else seq

                if cur_seq != seq:
                    self._log_event("SYS", "ai", f"局面已更新（{seq}→{cur_seq}），丢弃过期决策并重新观察")
                    continue

                adef = action_defs.get(action) or {}
                strict_seq = bool(adef.get("strict_seq", False))
                prev_ver = self._frame_version
                ack = await self._send_act_and_wait(
                    action,
                    params,
                    state_seq=seq if strict_seq else None,
                )
                latency_ms = int((time.monotonic() - t0) * 1000)
                ok = ack.get("ok") is True
                code = ack.get("code")

                with self._lock:
                    self._turns += 1
                    self._thoughts.appendleft(
                        {
                            "ts": _now_ts(),
                            "seq": seq,
                            "phase": phase,
                            "action": action,
                            "params": params,
                            "intent": intent,
                            "thought": thought,
                            "ok": ok,
                            "code": code,
                            "latency_ms": latency_ms,
                        }
                    )
                    if not ok:
                        self._last_error = f"ack rejected: {code}"

                if api_type != "rule" and user_msg:
                    history.append({"role": "user", "content": user_msg})
                    history.append(
                        {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "action": action,
                                    "params": params,
                                    **({"intent": intent} if intent else {}),
                                    **({"thought": thought} if thought else {}),
                                },
                                ensure_ascii=False,
                            ),
                        }
                    )

                if ok:
                    await self._wait_for_frame_update(prev_ver, 1.5)
                    await asyncio.sleep(step_delay)
                else:
                    if code in ("seq_stale", "not_controllable") and self._client is not None:
                        await self._client.sync()
                        await asyncio.sleep(0.2)
                    await asyncio.sleep(min(step_delay, 0.5))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            with self._lock:
                self._ai_status = "error"
                self._last_error = str(exc)
            self._log_event("SYS", "error", f"AI 循环异常：{exc}")
        finally:
            with self._lock:
                self._ai_running = False
                if self._ai_status in ("thinking", "waiting_paused"):
                    self._ai_status = "idle"

    async def _start_ai_async(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(cfg, dict):
            raise ValueError("请求体必须是 JSON 对象")

        target_uri = str(cfg.get("ws_uri") or self._ws_uri).strip()
        if not target_uri:
            raise ValueError("ws_uri 不能为空")

        preset_key = str(cfg.get("preset") or "rule_2048").strip()
        preset = PROVIDER_PRESETS.get(preset_key, PROVIDER_PRESETS["custom"])
        api_type = str(cfg.get("api_type") or preset.get("api_type") or "openai").strip().lower()
        if api_type not in ("rule", "openai", "anthropic"):
            raise ValueError("api_type 必须是 rule / openai / anthropic")

        base_url = str(cfg.get("base_url") or preset.get("base_url") or "").strip()
        model = str(cfg.get("model") or preset.get("model") or "").strip()
        api_key = str(cfg.get("api_key") or "").strip()
        needs_key = (
            preset_key != "rule_2048"
            and api_type != "rule"
            and bool(preset.get("needs_key", True))
            and not _is_loopback_url(base_url)
        )

        if api_type != "rule":
            if not base_url or not (base_url.startswith("http://") or base_url.startswith("https://")):
                raise ValueError("base_url 必须以 http:// 或 https:// 开头")
            if not model:
                raise ValueError("model 不能为空")
            if needs_key and not api_key:
                raise ValueError("该服务商需要填写 API Key")

        persona_key = str(cfg.get("persona") or "default").strip()
        custom_prompt = str(cfg.get("system_prompt") or "").strip()
        system_prompt = custom_prompt or PERSONA_PRESETS.get(persona_key, PERSONA_PRESETS["default"])["prompt"]

        raw_delay = cfg.get("step_delay", 0.5)
        try:
            delay = float(raw_delay)
            if not math.isfinite(delay):
                delay = 0.5
        except (TypeError, ValueError):
            delay = 0.5
        step_delay = min(max(delay, 0.05), 5.0)

        raw_hist = cfg.get("history_turns", 8)
        try:
            hist_turns = int(raw_hist)
        except (TypeError, ValueError):
            hist_turns = 8
        hist_turns = min(max(hist_turns, 2), 24)
        auto_restart = bool(cfg.get("auto_restart", False))

        if (not self._connected) or (target_uri != self._ws_uri):
            await self._connect_async(target_uri)

        await self._stop_ai_task()
        with self._lock:
            self._ai_running = True
            self._ai_status = "thinking"
            self._provider = preset_key
            self._model = model or "heuristic-2048"
            self._turns = 0
            self._prompt_tokens = 0
            self._completion_tokens = 0
            self._last_error = ""

        self._log_event("SYS", "ai", f"启动 AI：{preset_key} / {self._model}（间隔 {step_delay:.2f}s）")
        self._ai_task = asyncio.create_task(
            self._ai_loop(
                api_type=api_type,
                base_url=base_url,
                api_key=api_key,
                model=model or "heuristic-2048",
                system_prompt=system_prompt,
                step_delay=step_delay,
                history_turns=hist_turns,
                auto_restart=auto_restart,
            )
        )
        return self.get_state()

    async def _shutdown_async(self) -> None:
        await self._stop_ai_task()
        await self._stop_reader_task()
        await self._close_client_no_leave()
        self._fail_all_pending_acks("shutdown")
        with self._lock:
            self._connected = False

    # ── Public sync API ───────────────────────────────────────────────────

    def connect(self, ws_uri: str) -> dict[str, Any]:
        return self._submit(self._connect_async(ws_uri), timeout=15.0)

    def disconnect(self) -> dict[str, Any]:
        return self._submit(self._disconnect_async(), timeout=10.0)

    def request_sync(self) -> dict[str, Any]:
        return self._submit(self._sync_async(), timeout=10.0)

    def send_manual_action(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._submit(self._manual_action_async(action, params), timeout=10.0)

    def start_ai(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return self._submit(self._start_ai_async(cfg), timeout=20.0)

    def stop_ai(self) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            await self._stop_ai_task()
            self._log_event("SYS", "ai", "已暂停 AI（保留 WebSocket 连接）")
            return self.get_state()

        return self._submit(_run(), timeout=10.0)

    def clear_logs(self) -> dict[str, Any]:
        with self._lock:
            self._thoughts.clear()
            self._events.clear()
        return self.get_state()

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ws_uri": self._ws_uri,
                "connected": self._connected,
                "session_id": self._session_id,
                "game": copy.deepcopy(self._game),
                "actor": self._actor,
                "action_defs": copy.deepcopy(self._action_defs),
                "latest_frame": copy.deepcopy(self._latest_frame),
                "last_ack": copy.deepcopy(self._last_ack),
                "ai": {
                    "running": self._ai_running,
                    "status": self._ai_status,
                    "provider": self._provider,
                    "model": self._model,
                    "turns": self._turns,
                    "prompt_tokens": self._prompt_tokens,
                    "completion_tokens": self._completion_tokens,
                    "last_error": self._last_error,
                },
                "thoughts": list(self._thoughts),
                "events": list(self._events),
                "presets": PROVIDER_PRESETS,
                "personas": PERSONA_PRESETS,
            }

    def shutdown(self) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(), loop)
                fut.result(timeout=5.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        self._thread.join(timeout=5.0)


class _ConsoleHTTPHandler(SimpleHTTPRequestHandler):
    controller: AIConsoleController | None = None
    shutdown_event: threading.Event | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        _ = (format, args)

    def _is_loopback_client(self) -> bool:
        addr = self.client_address[0] if self.client_address else ""
        return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length < 0 or length > 256 * 1024:
            self._send_json(413, {"error": "Payload too large"})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "Invalid JSON body"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return data

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/state":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only"})
                return
            assert self.controller is not None
            self._send_json(200, self.controller.get_state())
            return
        if self.path in ("/", "/index.html"):
            self.path = "/ai_console.html"
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        if not self._is_loopback_client():
            self._send_json(403, {"error": "Loopback only"})
            return
        assert self.controller is not None
        ctrl = self.controller
        try:
            if self.path == "/api/connect":
                body = self._read_json_body()
                if body is None:
                    return
                uri = str(body.get("ws_uri") or ctrl.get_state()["ws_uri"])
                self._send_json(200, ctrl.connect(uri))
                return
            if self.path == "/api/disconnect":
                self._send_json(200, ctrl.disconnect())
                return
            if self.path == "/api/sync":
                self._send_json(200, ctrl.request_sync())
                return
            if self.path == "/api/action":
                body = self._read_json_body()
                if body is None:
                    return
                action = str(body.get("action") or "")
                params = body.get("params") if isinstance(body.get("params"), dict) else {}
                self._send_json(200, ctrl.send_manual_action(action, params))
                return
            if self.path == "/api/ai/start":
                body = self._read_json_body()
                if body is None:
                    return
                self._send_json(200, ctrl.start_ai(body))
                return
            if self.path == "/api/ai/stop":
                self._send_json(200, ctrl.stop_ai())
                return
            if self.path == "/api/logs/clear":
                self._send_json(200, ctrl.clear_logs())
                return
            if self.path == "/api/shutdown":
                self._send_json(200, {"ok": True})
                if self.shutdown_event is not None:
                    self.shutdown_event.set()
                return
        except (ValueError, RuntimeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return

        self._send_json(404, {"error": f"Unknown route: {self.path}"})


def _start_http_server(
    host: str,
    port: int,
    controller: AIConsoleController,
    shutdown_event: threading.Event,
) -> ThreadingHTTPServer:
    class _BoundHandler(_ConsoleHTTPHandler):
        pass

    _BoundHandler.controller = controller
    _BoundHandler.shutdown_event = shutdown_event
    handler = functools.partial(_BoundHandler, directory=str(_HERE))
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, name="gj-console-http", daemon=True)
    thread.start()
    return httpd


def _http_json(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, str, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, raw, json.loads(raw)


def _run_self_test() -> int:
    from board_2048 import Board2048, GameSettings
    from gamejack import AgentBackend, GameJackInHost, ThreadedAgentBackend

    def _spawn_game(seed: int = 2048) -> tuple[Board2048, GameJackInHost, ThreadedAgentBackend, threading.Event, threading.Thread]:
        settings = GameSettings()
        game = Board2048(seed=seed, settings=settings, allow_settings=True)
        host = GameJackInHost()
        game.attach_gj(host, actor="player_1", allowed_backends="any")
        bridge = ThreadedAgentBackend(
            AgentBackend(
                host,
                game_name="2048",
                game_version="0.2.0",
                bind_host="127.0.0.1",
                port=0,
                allow_spectators=True,
            )
        )
        bridge.start()
        stop_ev = threading.Event()

        def _ticker() -> None:
            while not stop_ev.is_set():
                game.step_gj(host, dt_ms=20)
                bridge.flush_outbound()
                stop_ev.wait(0.02)

        t = threading.Thread(target=_ticker, name="self-test-ticker", daemon=True)
        t.start()
        return game, host, bridge, stop_ev, t

    game, host, bridge, stop_ev, ticker = _spawn_game()
    ws_uri = f"ws://127.0.0.1:{bridge.bound_port}"
    ctrl = AIConsoleController(ws_uri)
    sd_ev = threading.Event()
    httpd = _start_http_server("127.0.0.1", 0, ctrl, sd_ev)
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    game2_bundle = None
    fake_secret = "sk-FAKE-SECRET-NEVER-LEAK-999"
    try:
        # 1. Connect via HTTP API
        code, _, state = _http_json(opener, "POST", f"{base_url}/api/connect", {"ws_uri": ws_uri})
        assert code == 200 and state["connected"] is True
        assert state["game"]["name"] == "2048"
        assert state["latest_frame"] is not None
        assert "board" in state["latest_frame"]["state"]
        assert "settings" in state["latest_frame"]["state"]
        seq0 = state["latest_frame"]["seq"]

        # 2. Ensure tokens never leak in /api/state
        code, raw_state, _ = _http_json(opener, "GET", f"{base_url}/api/state")
        assert code == 200 and "tok_" not in raw_state

        # 3. Manual legal move
        legal = [a for a in state["latest_frame"]["exposed"]["actions"] if a in ("up", "down", "left", "right")]
        assert legal, f"Expected legal directions, got {state['latest_frame']['exposed']}"
        code, _, act_res = _http_json(opener, "POST", f"{base_url}/api/action", {"action": legal[0], "params": {}})
        assert code == 200 and act_res["ok"] is True
        assert act_res["state"]["latest_frame"]["seq"] > seq0

        # 4. Pause with menu_focus -> reflected in /api/state
        game.set_paused(
            host,
            True,
            menu_focus={"items": ["继续游戏", "退出游戏"], "selected": 0, "current": "继续游戏"},
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _, _, st = _http_json(opener, "GET", f"{base_url}/api/state")
            lf = st["latest_frame"]
            if lf and lf["exposed"]["name"] == "paused" and lf["state"].get("menu", {}).get("selected") == 0:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Did not observe paused state with menu.selected == 0")

        # 5. Unpause
        game.set_paused(host, False)
        time.sleep(0.1)

        # 6. Start rule_2048 AI (also passing a fake api_key to confirm it never leaks)
        code, _, _ = _http_json(
            opener,
            "POST",
            f"{base_url}/api/ai/start",
            {
                "ws_uri": ws_uri,
                "preset": "rule_2048",
                "step_delay": 0.05,
                "api_key": fake_secret,
            },
        )
        assert code == 200
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _, raw_state, st = _http_json(opener, "GET", f"{base_url}/api/state")
            assert fake_secret not in raw_state and "tok_" not in raw_state
            if st["ai"]["turns"] >= 3:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"AI did not complete 3 turns in time: {st['ai']}")
        assert len(st["thoughts"]) >= 3
        assert game.moves >= 4

        # 7. Stop AI keeps WS connected
        _, _, st = _http_json(opener, "POST", f"{base_url}/api/ai/stop", {})
        assert st["ai"]["running"] is False and st["connected"] is True

        # 8. Disconnect & token reconnect to same server
        _, _, st = _http_json(opener, "POST", f"{base_url}/api/disconnect", {})
        assert st["connected"] is False
        _, _, st = _http_json(opener, "POST", f"{base_url}/api/connect", {"ws_uri": ws_uri})
        assert st["connected"] is True and st["actor"] == "player_1"

        # 9. Stale token fallback join after actor_unauthorized on a fresh server
        game2_bundle = _spawn_game(seed=99)
        ws_uri2 = f"ws://127.0.0.1:{game2_bundle[2].bound_port}"
        with ctrl._lock:
            ctrl._saved_tokens[ws_uri2] = "tok_" + ("0" * 32)
        _, raw_state, st = _http_json(opener, "POST", f"{base_url}/api/connect", {"ws_uri": ws_uri2})
        assert st["connected"] is True and st["actor"] == "player_1"
        assert "tok_" not in raw_state and fake_secret not in raw_state
    finally:
        ctrl.shutdown()
        httpd.shutdown()
        httpd.server_close()
        stop_ev.set()
        ticker.join(timeout=2.0)
        bridge.stop()
        if game2_bundle is not None:
            game2_bundle[3].set()
            game2_bundle[4].join(timeout=2.0)
            game2_bundle[2].stop()

    print("AI-CONSOLE SELF-TEST PASSED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="GameJack Protocol standalone AI Console")
    parser.add_argument("--ws-uri", default="ws://127.0.0.1:8765", help="GameJack WebSocket URI")
    parser.add_argument("--host", default="127.0.0.1", help="Console HTTP bind host (default: 127.0.0.1)")
    parser.add_argument("--ui-port", type=int, default=8770, help="Console HTTP bind port (default: 8770)")
    parser.add_argument("--no-open", action="store_true", help="Do not open browser automatically")
    parser.add_argument("--self-test", action="store_true", help="Run automated self-test and exit")
    args = parser.parse_args()

    if args.self_test:
        return _run_self_test()

    ctrl = AIConsoleController(args.ws_uri)
    shutdown_event = threading.Event()
    httpd = _start_http_server(args.host, args.ui_port, ctrl, shutdown_event)
    bound_port = httpd.server_address[1]
    ui_url = f"http://{args.host}:{bound_port}/ai_console.html"
    print(f"GameJack AI Console listening on {ui_url}", flush=True)
    print(f"Target game WS: {args.ws_uri}", flush=True)
    if not args.no_open:
        webbrowser.open(ui_url)
    try:
        while not shutdown_event.is_set():
            shutdown_event.wait(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        ctrl.shutdown()
        t = threading.Thread(target=httpd.shutdown, daemon=True)
        t.start()
        t.join(timeout=1.0)
        try:
            httpd.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
