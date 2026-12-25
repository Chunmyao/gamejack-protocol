"""GameJack v0.1 — Universal Accessibility Voice & Keyboard Shell.

Strictly game-agnostic: contains ZERO hardcoded rules or terminology for any
specific game. Renders all announcements from `events` / `summary_text` and
builds its interactive keyboard menu dynamically from `available_actions`.

Key features:
- Native OS TTS (macOS `say`, Windows SAPI, Linux `espeak`/`spd-say`) with
  graceful terminal fallback (`[INTERRUPT]` / `[NORMAL]` / `[BACKGROUND]`).
- Same-frame speech preservation: an `interrupt` in a new frame stops any
  unfinished speech from *previous* frames, then reads all events of the
  current frame in order so opponent speech is never swallowed.
- Non-blocking keyboard input via `asyncio.to_thread` so incoming frames and
  TTS never freeze.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import shutil
from typing import Any

import websockets


class SpeechEngine:
    """Async TTS queue with frame-level interrupt support."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.system = platform.system()
        self._backend = self._detect_backend() if enabled else None
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._current_proc: asyncio.subprocess.Process | None = None
        self._worker_task: asyncio.Task[None] | None = None

    def _detect_backend(self) -> str | None:
        if self.system == "Darwin" and shutil.which("say"):
            return "macos_say"
        if self.system == "Windows" and shutil.which("powershell"):
            return "windows_sapi"
        if shutil.which("spd-say"):
            return "linux_spd"
        if shutil.which("espeak"):
            return "linux_espeak"
        return None

    async def start(self) -> None:
        if self._backend is not None and self._worker_task is None:
            self._worker_task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        await self.interrupt()
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

    async def interrupt(self) -> None:
        """Clear pending speech from previous frames and terminate active TTS."""
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:
                break
        if self._current_proc is not None and self._current_proc.returncode is None:
            try:
                self._current_proc.terminate()
            except ProcessLookupError:
                pass

    async def speak(self, text: str) -> None:
        if self._backend is not None and text.strip():
            await self._queue.put(text.strip())

    async def _worker(self) -> None:
        while True:
            text = await self._queue.get()
            try:
                await self._run_tts(text)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self._queue.task_done()

    async def _run_tts(self, text: str) -> None:
        if self._backend == "macos_say":
            cmd = ["say", text]
        elif self._backend == "windows_sapi":
            safe = text.replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                f"$s.Speak('{safe}')"
            )
            cmd = ["powershell", "-NoProfile", "-Command", ps]
        elif self._backend == "linux_spd":
            cmd = ["spd-say", "-w", text]
        elif self._backend == "linux_espeak":
            cmd = ["espeak", text]
        else:
            return

        self._current_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await self._current_proc.wait()
        self._current_proc = None


def _format_event_line(ev: dict[str, Any]) -> tuple[str, str]:
    urgency = str(ev.get("urgency", "normal")).upper()
    trust = ev.get("trust", "system")
    text = str(ev.get("text", ""))
    if trust == "player_speech":
        sender = ev.get("from", "player")
        display = f"[{urgency}] [发言 {sender}] {text}"
        spoken = f"{sender} 说：{text}"
    else:
        display = f"[{urgency}] {text}"
        spoken = text
    return display, spoken


def _describe_actions(actions: list[dict[str, Any]]) -> str:
    lines = ["可选操作："]
    for idx, act in enumerate(actions, start=1):
        label = act.get("label") or act.get("action")
        desc = act.get("desc", "")
        lines.append(f"  [{idx}] {label}" + (f" — {desc}" if desc else ""))
    lines.append("  [S] 播报当前局势摘要   [R] 重听动作菜单")
    return "\n".join(lines)


async def _prompt_action_from_user(
    frame: dict[str, Any],
    speech: SpeechEngine,
) -> dict[str, Any] | None:
    """Dynamically build a pure-keyboard form from `available_actions`."""
    actions: list[dict[str, Any]] = frame.get("available_actions") or []
    if not actions:
        return None

    menu_text = _describe_actions(actions)
    print("\n" + menu_text)

    # Read action labels aloud concisely
    short_menu = "；".join(
        f"按 {i} {a.get('label') or a.get('action')}"
        for i, a in enumerate(actions, start=1)
    )
    await speech.speak(f"{short_menu}。按 S 听局势摘要。")

    while True:
        choice = (await asyncio.to_thread(input, "\n请输入编号 (1~N / S / R): ")).strip()
        if not choice:
            continue

        if choice.lower() == "s":
            summary = frame.get("summary_text") or json.dumps(
                {"self": frame.get("self"), "world": frame.get("world")},
                ensure_ascii=False,
            )
            print(f"[STATUS] {summary}")
            await speech.interrupt()
            await speech.speak(summary)
            continue

        if choice.lower() == "r":
            print("\n" + menu_text)
            await speech.interrupt()
            await speech.speak(short_menu)
            continue

        if not choice.isdigit():
            msg = "请输入有效编号。"
            print(msg)
            await speech.interrupt()
            await speech.speak(msg)
            continue

        idx = int(choice)
        if not (1 <= idx <= len(actions)):
            msg = f"编号超出范围，请输入 1 到 {len(actions)}。"
            print(msg)
            await speech.interrupt()
            await speech.speak(msg)
            continue

        selected = actions[idx - 1]
        action_name = selected["action"]
        param_specs: dict[str, Any] = selected.get("params") or {}

        # Collect parameters dynamically based on schema
        params: dict[str, Any] = {}
        cancelled = False
        for pname, spec in param_specs.items():
            ptype = spec.get("type", "string")
            optional = bool(spec.get("optional", False))

            while True:
                if ptype == "int":
                    lo = spec.get("min")
                    hi = spec.get("max")
                    range_hint = f"{lo}~{hi}" if lo is not None and hi is not None else "整数"
                    prompt_text = f"请输入 {pname} ({range_hint}，输入 b 返回重选): "
                    await speech.interrupt()
                    await speech.speak(f"请输入 {pname}，范围 {range_hint}")
                elif ptype == "string":
                    opt_hint = "可选，直接回车跳过" if optional else "必填"
                    prompt_text = f"请输入 {pname} ({opt_hint}，输入 b 返回重选): "
                    await speech.interrupt()
                    await speech.speak(f"请输入 {pname}，{opt_hint}")
                else:
                    prompt_text = f"请输入 {pname} (输入 b 返回重选): "

                raw_val = (await asyncio.to_thread(input, prompt_text)).strip()
                if raw_val.lower() == "b":
                    cancelled = True
                    break

                if ptype == "int":
                    try:
                        val = int(raw_val)
                    except ValueError:
                        err = "请输入有效整数。"
                        print(err)
                        await speech.interrupt()
                        await speech.speak(err)
                        continue
                    if lo is not None and val < int(lo):
                        err = f"数值不能小于 {lo}。"
                        print(err)
                        await speech.interrupt()
                        await speech.speak(err)
                        continue
                    if hi is not None and val > int(hi):
                        err = f"数值不能大于 {hi}。"
                        print(err)
                        await speech.interrupt()
                        await speech.speak(err)
                        continue
                    params[pname] = val
                    break

                if ptype == "string":
                    if not raw_val:
                        if optional:
                            break
                        err = f"{pname} 为必填项。"
                        print(err)
                        await speech.interrupt()
                        await speech.speak(err)
                        continue
                    params[pname] = raw_val
                    break

                # Generic fallback for any other scalar type
                params[pname] = raw_val
                break

            if cancelled:
                break

        if cancelled:
            print("\n已返回动作菜单。")
            await speech.interrupt()
            await speech.speak("已返回动作菜单。")
            continue

        return {
            "action": action_name,
            "params": params,
        }


async def run_a11y_shell(
    uri: str = "ws://127.0.0.1:8765",
    name: str = "Player",
    enable_tts: bool = True,
) -> None:
    speech = SpeechEngine(enabled=enable_tts)
    await speech.start()
    print(f"正在连接 GameJack 服务端: {uri} ...")

    latest_action_frame: dict[str, Any] | None = None
    action_event = asyncio.Event()
    finished_event = asyncio.Event()

    try:
        async with websockets.connect(uri, proxy=None) as ws:
            await ws.send(json.dumps({"type": "join", "name": name}, ensure_ascii=False))
            joined = json.loads(await ws.recv())
            if joined.get("type") != "joined":
                print(f"连接失败: {joined}")
                return

            seat_token = joined["seat_token"]
            seat_id = joined["seat_id"]
            print(f"已连接！座位: {seat_id} | 协议: {joined.get('protocol')}")
            await speech.speak(f"已连接游戏，你的座位是 {seat_id}")

            async def receiver_loop() -> None:
                nonlocal latest_action_frame
                async for raw_msg in ws:
                    frame = json.loads(raw_msg)
                    if frame.get("type") != "semantic_frame":
                        continue

                    events = frame.get("events") or []
                    has_interrupt = any(ev.get("urgency") == "interrupt" for ev in events)
                    # Interrupt unfinished speech from *previous* frames, then read
                    # all events of this frame in order so opponent speech isn't cut off.
                    if has_interrupt:
                        await speech.interrupt()

                    print("\n" + "=" * 52)
                    if frame.get("summary_text"):
                        print(f"[局势] {frame['summary_text']}")
                    for ev in events:
                        display, spoken = _format_event_line(ev)
                        print(display)
                        if ev.get("urgency") != "background":
                            await speech.speak(spoken)

                    world = frame.get("world") or {}
                    if world.get("status") == "finished":
                        finished_event.set()
                        action_event.set()
                        break

                    if frame.get("available_actions"):
                        latest_action_frame = frame
                        action_event.set()

            async def input_loop() -> None:
                nonlocal latest_action_frame
                while not finished_event.is_set():
                    await action_event.wait()
                    action_event.clear()
                    if finished_event.is_set():
                        break
                    frame = latest_action_frame
                    if frame is None:
                        continue
                    latest_action_frame = None

                    result = await _prompt_action_from_user(frame, speech)
                    if result is None or finished_event.is_set():
                        break

                    outbound = {
                        "type": "semantic_action",
                        "seat_token": seat_token,
                        "frame_id": frame["frame_id"],
                        "action": result["action"],
                        "params": result["params"],
                    }
                    await ws.send(json.dumps(outbound, ensure_ascii=False))

            recv_task = asyncio.create_task(receiver_loop())
            inp_task = asyncio.create_task(input_loop())
            done, pending = await asyncio.wait(
                {recv_task, inp_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            # Let final TTS announcement finish briefly if desired
            await asyncio.sleep(0.2)
    finally:
        await speech.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack v0.1 Accessibility Voice Shell")
    parser.add_argument("--uri", default="ws://127.0.0.1:8765", help="GameJack WebSocket URI")
    parser.add_argument("--name", default="Player", help="Player display name")
    parser.add_argument("--no-tts", action="store_true", help="Disable native OS TTS")
    args = parser.parse_args()
    try:
        asyncio.run(run_a11y_shell(uri=args.uri, name=args.name, enable_tts=not args.no_tts))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
