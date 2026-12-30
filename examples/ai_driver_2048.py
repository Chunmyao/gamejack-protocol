"""Built-in multi-provider AI player driver for GameJack v1.0 2048 example.

Connects to the local `game_2048.py` WebSocket server as `player_1` using
`GameJackClient`, calls an OpenAI-compatible or Anthropic Messages API with
stdlib `urllib.request`, and submits optional `intent` + `thought` alongside
each move so spectators see live AI reasoning.

API keys are kept strictly in process memory for the active run and are never
logged, written to disk, or returned by `status()`.
"""

from __future__ import annotations

import asyncio
import json
import math
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any

from gamejack import GameJackClient

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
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
    "你正在游玩《2048》（GameJack v1.0 纯语义协议）。\n"
    "策略与规则：\n"
    "1. 你只能从当前帧提供的 legal_actions 中选择一个方向（up / down / left / right）。\n"
    "2. 经典高分原则：把最大方块稳定锁在左下角（或某一个角），保持蛇形单调梯度，避免轻易上移/右移破坏角落。\n"
    "3. 优先创造合并、留出更多空格，避免产生被大块夹住的小孤块。\n"
    "4. 如果需要输出 intent/thought，请用简短中文说明目标与判断依据。"
)

PERSONA_PRESETS: dict[str, dict[str, str]] = {
    "default": {
        "label": "标准蛇形策略（默认）",
        "prompt": DEFAULT_SYSTEM_PROMPT,
    },
    "cautious": {
        "label": "稳健控空格",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：极度重视空格数量与安全性，优先保证角块绝对不动，在 thought 中简述各方向风险。",
    },
    "aggressive": {
        "label": "激进冲大数",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：追求连续大合并和高分爆发，敢在局势紧凑时果断变阵。",
    },
    "commentator": {
        "label": "戏精实况解说",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：操作保持理性，但在 thought 中用生动幽默的实况解说口吻向围观观众播报本步博弈。",
    },
}


def _build_tools(thought_mode: str) -> list[dict[str, Any]]:
    props: dict[str, Any] = {
        "name": {
            "type": "string",
            "enum": ["up", "down", "left", "right"],
            "description": "本步移动方向，必须位于当前帧 legal_actions 内。",
        }
    }
    required = ["name"]
    if thought_mode != "off":
        props["intent"] = {
            "type": "string",
            "description": "简短中文意图标签（例如：保左下角 / 合并16）。",
        }
        props["thought"] = {
            "type": "string",
            "description": "简短中文推理依据。",
        }
        if thought_mode == "required":
            required.append("thought")
    return [
        {
            "type": "function",
            "function": {
                "name": "gamejack_act",
                "description": "提交一步 2048 移动方向。",
                "parameters": {"type": "object", "properties": props, "required": required},
            },
        }
    ]


def _format_board(board: list[list[int]]) -> str:
    return "\n".join(" ".join(f"{v:>4}" for v in row) for row in board)


def _format_frame_user_msg(frame: dict[str, Any]) -> str:
    st = frame.get("state") or {}
    board = st.get("board") or [[0] * 4 for _ in range(4)]
    legal = [a.get("name") for a in (frame.get("actions") or []) if isinstance(a, dict)]
    return (
        f"seq={frame.get('seq')} score={st.get('score', 0)} best={st.get('best_tile', 0)} "
        f"moves={st.get('moves', 0)} empty={st.get('empty', 0)} goal={st.get('goal', 2048)}\n"
        f"legal_actions={legal}\n"
        f"board:\n{_format_board(board)}\n"
        "请调用 gamejack_act 执行下一步。"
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


def _is_loopback_url(url: str) -> bool:
    low = url.lower()
    return low.startswith("http://127.0.0.1") or low.startswith("http://localhost") or low.startswith("http://[::1]")


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 45.0) -> dict[str, Any]:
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


def _call_openai(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    messages: list[dict[str, Any]],
    thought_mode: str,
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
        "tools": _build_tools(thought_mode),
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
        fn = (tool_calls[0].get("function") or {})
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
    thought_mode: str,
) -> tuple[dict[str, Any] | None, int, int]:
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/messages"):
        endpoint = f"{endpoint}/v1/messages"
    oa_tools = _build_tools(thought_mode)
    ant_tools = [
        {
            "name": t["function"]["name"],
            "description": t["function"]["description"],
            "input_schema": t["function"]["parameters"],
        }
        for t in oa_tools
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


class BuiltinAI2048Driver:
    """In-memory multi-provider LLM driver for the GameJack v1.0 2048 example."""

    def __init__(self, ws_uri: str) -> None:
        self.ws_uri = ws_uri
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._running = False
        self._provider = ""
        self._model = ""
        self._seat: str | None = None
        self._seat_token: str | None = None
        self._turns = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._last_error = ""
        self._started_at: float | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "provider": self._provider,
                "model": self._model,
                "seat": self._seat,
                "turns": self._turns,
                "prompt_tokens": self._prompt_tokens,
                "completion_tokens": self._completion_tokens,
                "last_error": self._last_error,
                "started_at": self._started_at,
                "presets": PROVIDER_PRESETS,
                "personas": PERSONA_PRESETS,
            }

    def start(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(cfg, dict):
            raise ValueError("Request body must be a JSON object.")
        preset_key = str(cfg.get("preset") or "deepseek").strip()
        preset = PROVIDER_PRESETS.get(preset_key, PROVIDER_PRESETS["custom"])
        api_type = str(cfg.get("api_type") or preset.get("api_type") or "openai").strip().lower()
        if api_type not in ("openai", "anthropic"):
            raise ValueError("api_type must be 'openai' or 'anthropic'.")
        base_url = str(cfg.get("base_url") or preset.get("base_url") or "").strip()
        model = str(cfg.get("model") or preset.get("model") or "").strip()
        api_key = str(cfg.get("api_key") or "").strip()
        needs_key = bool(preset.get("needs_key", True)) and not _is_loopback_url(base_url)

        if not base_url:
            raise ValueError("base_url is required.")
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise ValueError("base_url must start with http:// or https://.")
        if not model:
            raise ValueError("model is required.")
        if needs_key and not api_key:
            raise ValueError("api_key is required for this provider.")

        persona_key = str(cfg.get("persona") or "default").strip()
        custom_prompt = str(cfg.get("system_prompt") or "").strip()
        system_prompt = custom_prompt or PERSONA_PRESETS.get(persona_key, PERSONA_PRESETS["default"])["prompt"]

        thought_mode = str(cfg.get("thought_mode") or "auto").strip().lower()
        if thought_mode not in ("auto", "required", "off"):
            thought_mode = "auto"

        raw_delay = cfg.get("step_delay", 0.6)
        try:
            delay = float(raw_delay)
            if not math.isfinite(delay):
                delay = 0.6
        except (TypeError, ValueError):
            delay = 0.6
        step_delay = min(max(delay, 0.05), 5.0)

        raw_hist = cfg.get("history_turns", 8)
        try:
            hist_turns = int(raw_hist)
        except (TypeError, ValueError):
            hist_turns = 8
        hist_turns = min(max(hist_turns, 2), 24)
        takeover_token = str(cfg.get("token") or "").strip() or None

        self.stop()
        stop_ev = threading.Event()
        with self._lock:
            self._stop_event = stop_ev
            self._running = True
            self._provider = preset_key
            self._model = model
            self._seat = None
            self._seat_token = takeover_token
            self._turns = 0
            self._prompt_tokens = 0
            self._completion_tokens = 0
            self._last_error = ""
            self._started_at = time.time()

        t = threading.Thread(
            target=self._run_thread,
            kwargs={
                "stop_ev": stop_ev,
                "api_type": api_type,
                "base_url": base_url,
                "api_key": api_key,
                "model": model,
                "system_prompt": system_prompt,
                "thought_mode": thought_mode,
                "step_delay": step_delay,
                "history_turns": hist_turns,
                "takeover_token": takeover_token,
            },
            daemon=True,
        )
        self._thread = t
        t.start()
        return self.status()

    def stop(self, *, return_token: bool = False) -> dict[str, Any]:
        with self._lock:
            ev = self._stop_event
            ev.set()
            t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.0)
        with self._lock:
            self._running = False
            self._thread = None
            tok = self._seat_token
        res = self.status()
        if return_token:
            res["handover_token"] = tok
        return res

    def _run_thread(
        self,
        *,
        stop_ev: threading.Event,
        api_type: str,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        thought_mode: str,
        step_delay: float,
        history_turns: int,
        takeover_token: str | None = None,
    ) -> None:
        try:
            asyncio.run(
                self._run_loop(
                    stop_ev=stop_ev,
                    api_type=api_type,
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    system_prompt=system_prompt,
                    thought_mode=thought_mode,
                    step_delay=step_delay,
                    history_turns=history_turns,
                    takeover_token=takeover_token,
                )
            )
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            with self._lock:
                self._running = False

    async def _run_loop(
        self,
        *,
        stop_ev: threading.Event,
        api_type: str,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        thought_mode: str,
        step_delay: float,
        history_turns: int,
        takeover_token: str | None = None,
    ) -> None:
        history: deque[dict[str, Any]] = deque(maxlen=history_turns * 2)
        async with GameJackClient(self.ws_uri) as client:
            joined = await client.connect(name=f"AI:{model[:24]}", token=takeover_token)
            if takeover_token and joined.get("type") != "joined" and joined.get("code") == "seat_invalid":
                joined = await client.connect(name=f"AI:{model[:24]}", token=None)
            if joined.get("type") != "joined":
                raise RuntimeError(f"Failed to join game: {joined.get('code')} — {joined.get('message')}")
            with self._lock:
                self._seat = str(joined.get("seat") or "player_1")
                self._seat_token = client.token

            frame = await client.recv_frame(timeout=5.0)
            while not stop_ev.is_set():
                if frame.get("phase") == "finished" or not frame.get("actions"):
                    break
                legal = [str(a.get("name")) for a in frame["actions"] if isinstance(a, dict) and a.get("name")]
                user_msg = _format_frame_user_msg(frame)
                call_msgs = [*history, {"role": "user", "content": user_msg}]

                if api_type == "anthropic":
                    decision, pt, ct = await asyncio.to_thread(
                        _call_anthropic,
                        base_url=base_url,
                        api_key=api_key,
                        model=model,
                        system_prompt=system_prompt,
                        messages=call_msgs,
                        thought_mode=thought_mode,
                    )
                else:
                    decision, pt, ct = await asyncio.to_thread(
                        _call_openai,
                        base_url=base_url,
                        api_key=api_key,
                        model=model,
                        system_prompt=system_prompt,
                        messages=call_msgs,
                        thought_mode=thought_mode,
                    )

                with self._lock:
                    self._prompt_tokens += pt
                    self._completion_tokens += ct

                if stop_ev.is_set():
                    break

                move = None
                intent = None
                thought = None
                if isinstance(decision, dict):
                    cand = str(decision.get("name") or decision.get("action") or "").strip().lower()
                    if cand in legal:
                        move = cand
                    if thought_mode != "off":
                        raw_i = decision.get("intent")
                        raw_t = decision.get("thought")
                        if isinstance(raw_i, str) and raw_i.strip():
                            intent = raw_i.strip()
                        if isinstance(raw_t, str) and raw_t.strip():
                            thought = raw_t.strip()

                if move is None:
                    move = legal[0]
                    if thought_mode != "off" and not thought:
                        thought = f"(Fallback to {move}: model did not pick a legal direction)"

                ack = await client.act(move, intent=intent, thought=thought, timeout=5.0)
                with self._lock:
                    self._turns += 1
                    if ack.get("ok") is not True:
                        self._last_error = f"ack {ack.get('code')}: {ack.get('message')}"

                history.append({"role": "user", "content": user_msg})
                history.append(
                    {
                        "role": "assistant",
                        "content": json.dumps(
                            {"name": move, **({"intent": intent} if intent else {}), **({"thought": thought} if thought else {})},
                            ensure_ascii=False,
                        ),
                    }
                )
                if ack.get("ok") is True:
                    frame = await client.recv_frame(timeout=5.0)
                else:
                    frame = await client.sync(timeout=5.0)

                await asyncio.sleep(step_delay)
