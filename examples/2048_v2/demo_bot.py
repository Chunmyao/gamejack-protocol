"""Minimal GameJack Protocol v2 demo bot for 2048 (`examples/2048_v2/demo_bot.py`)."""

from __future__ import annotations

import argparse
import asyncio

from gamejack.v2 import GameJackV2Client

_PREFER_ORDER: tuple[str, ...] = ("left", "down", "right", "up")


async def run_bot(
    uri: str,
    *,
    max_steps: int = 30,
    delay: float = 0.25,
    restart_on_over: bool = False,
) -> int:
    """Connect to a v2 2048 server, play up to `max_steps` legal moves, and leave cleanly."""
    steps_done = 0
    async with GameJackV2Client(uri) as client:
        joined = await client.connect(client_info={"name": "demo-bot-2048", "version": "0.1.0"})
        if joined.get("type") != "joined":
            print(f"Join rejected: {joined}")
            return 1

        frame = await client.recv()
        while frame.get("type") != "frame":
            frame = await client.recv()

        while steps_done < max_steps:
            exposed = frame.get("exposed", {})
            phase = exposed.get("name", "")
            actions = list(exposed.get("actions", ()))
            seq = int(frame["seq"])

            if phase == "paused":
                await asyncio.sleep(max(delay, 0.05))
                await client.sync()
                frame = await client.recv()
                continue

            if phase in ("game_over", "won"):
                if not restart_on_over or "restart" not in actions:
                    print(f"Game ended ({phase}), score={frame['state']['score']}, steps={steps_done}")
                    break
                chosen = "restart"
            else:
                chosen = next((d for d in _PREFER_ORDER if d in actions), "")
                if not chosen:
                    break

            await client.act(chosen, {}, state_seq=seq if chosen != "restart" else None)
            ack = await client.recv()
            while ack.get("type") != "ack":
                if ack.get("type") == "frame":
                    frame = ack
                ack = await client.recv()

            next_msg = await client.recv()
            while next_msg.get("type") != "frame":
                next_msg = await client.recv()
            frame = next_msg

            steps_done += 1
            print(
                f"[{steps_done}/{max_steps}] action={chosen} ok={ack.get('ok')} "
                f"score={frame['state']['score']} best={frame['state']['best_tile']} "
                f"phase={frame['exposed']['name']}"
            )
            if delay > 0:
                await asyncio.sleep(delay)

        await client.leave()
    return steps_done


def main() -> int:
    parser = argparse.ArgumentParser(description="Play GameJack v2 2048 over WebSocket")
    parser.add_argument("--uri", default="ws://127.0.0.1:8765", help="GameJack v2 WebSocket URI")
    parser.add_argument("--steps", type=int, default=30, help="Maximum steps to play")
    parser.add_argument("--delay", type=float, default=0.25, help="Delay between steps (seconds)")
    parser.add_argument("--restart-on-over", action="store_true", help="Restart automatically on game over")
    args = parser.parse_args()
    asyncio.run(
        run_bot(
            args.uri,
            max_steps=args.steps,
            delay=args.delay,
            restart_on_over=args.restart_on_over,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
