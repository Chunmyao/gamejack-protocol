"""GameJack v1.0 example: Who is the Undercover (谁是卧底) adapter + optional Web UI.

Supports 4-8 players, civilian + undercover + optional blank (白板), tie-break PK
rounds, per-seat hidden-word isolation, spectator thoughts/omniscient view, HTTP
data plane (`/query/rules`, `/query/history`, `/query/secret`, `/replay`), and
deterministic `POST /debug/state` (when explicitly enabled via `--debug-token`).
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import random
import sys
import threading
import urllib.error
import urllib.request
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from gamejack import GameAdapter, create_server
from gamejack.protocol import is_strict_int, validate_params

_EXAMPLES_DIR = str(Path(__file__).resolve().parent)
if _EXAMPLES_DIR not in sys.path:
    sys.path.insert(0, _EXAMPLES_DIR)
from ai_driver_undercover import BuiltinAIUndercoverDriver  # noqa: E402

DEFAULT_WORDS_FILE = Path(__file__).resolve().parent / "undercover_words.json"
MAX_SPEECH_LEN = 200
MAX_GUESS_LEN = 64
MAX_RECENT_SPEECHES = 40
VALID_ROLES = frozenset({"civilian", "undercover", "blank"})


def load_word_pairs(path: Path | None = None) -> list[dict[str, str]]:
    """Load word pairs from JSON. Supports both `civilian` and `common` keys."""
    target = Path(path) if path is not None else DEFAULT_WORDS_FILE
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Word list must be a non-empty JSON array: {target}")

    pairs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Word entry #{idx} must be an object.")
        civ_raw = item.get("civilian", item.get("common"))
        und_raw = item.get("undercover")
        if not isinstance(civ_raw, str) or not isinstance(und_raw, str):
            raise ValueError(f"Word entry #{idx} must contain string civilian/common and undercover fields.")
        civ = civ_raw.strip()
        und = und_raw.strip()
        if not civ or not und or civ.casefold() == und.casefold():
            raise ValueError(f"Word entry #{idx} must have two distinct non-empty words.")
        key = (civ.casefold(), und.casefold())
        if key in seen:
            continue
        seen.add(key)
        cat_raw = item.get("category")
        category = cat_raw.strip() if isinstance(cat_raw, str) and cat_raw.strip() else "general"
        pairs.append({"civilian": civ, "undercover": und, "category": category})

    if not pairs:
        raise ValueError(f"No valid word pairs found in {target}")
    return pairs


def validate_undercover_config(max_players: int, undercover_count: int, blank_count: int) -> None:
    """Validate player/role counts for a balanced 4-8 player match."""
    if not is_strict_int(max_players) or not (4 <= max_players <= 8):
        raise ValueError(f"max_players must be an integer in [4, 8], got {max_players!r}.")
    if not is_strict_int(undercover_count) or undercover_count < 0:
        raise ValueError(f"undercover_count must be a non-negative integer, got {undercover_count!r}.")
    if not is_strict_int(blank_count) or blank_count < 0:
        raise ValueError(f"blank_count must be a non-negative integer, got {blank_count!r}.")
    impostors = undercover_count + blank_count
    if impostors < 1:
        raise ValueError("undercover_count + blank_count must be at least 1.")
    if impostors >= max_players / 2:
        raise ValueError(
            f"Too many impostors ({impostors}) for {max_players} players; must be < max_players / 2."
        )


def _seat_sort_key(seat: str) -> tuple[int, str]:
    if seat.startswith("player_"):
        suffix = seat[len("player_") :]
        if suffix.isdigit():
            return (int(suffix), seat)
    return (10**9, seat)


class UndercoverGame(GameAdapter):
    """Pure GameJack v1.0 Who is the Undercover (谁是卧底) adapter."""

    game_name = "undercover"
    max_players = 4
    undercover_count = 1
    blank_count = 0
    word_pairs: list[dict[str, str]] | None = None
    default_seed: int | str | None = None
    rules = (
        "Who is the Undercover (4-8 players). Describe your secret word without saying it directly, "
        "then vote to eliminate suspects. Tied votes trigger a PK round; Blank (Mr. White) has no word "
        "and wins immediately if they guess the civilian word."
    )
    allow_reset = True
    http_data = True
    allow_debug = False
    expose_thoughts = "restricted"

    def __init__(self) -> None:
        super().__init__()
        validate_undercover_config(self.max_players, self.undercover_count, self.blank_count)
        self._seed: int | str = 0
        self._rng = random.Random(0)
        self._civilian_word: str = ""
        self._undercover_word: str = ""
        self._word_category: str = ""
        self._seat_roles: dict[str, str] = {}
        self._seat_words: dict[str, str | None] = {}
        self._alive: dict[str, bool] = {}
        self.round: int = 0
        self.stage: str = "waiting"
        self._turn_order: list[str] = []
        self._turn_idx: int = 0
        self._current_votes: dict[str, str] = {}
        self._pk_candidates: list[str] = []
        self._pending_blank_seat: str | None = None
        self._winning_seats: list[str] = []
        self._speeches: list[dict[str, Any]] = []
        self._vote_rounds: list[dict[str, Any]] = []
        self._eliminations: list[dict[str, Any]] = []

    # --------------------------------------------------------- internal helpers

    def _sorted_seats(self) -> list[str]:
        return sorted(self.players.keys(), key=_seat_sort_key)

    def _alive_seats(self) -> list[str]:
        return [s for s in self._sorted_seats() if self._alive.get(s, False)]

    def _player_name(self, seat: str) -> str:
        info = self.players.get(seat)
        return str(info.get("name", seat)) if isinstance(info, dict) else seat

    def _sync_seat_words(self) -> None:
        self._seat_words = {}
        for seat, role in self._seat_roles.items():
            if role == "civilian":
                self._seat_words[seat] = self._civilian_word
            elif role == "undercover":
                self._seat_words[seat] = self._undercover_word
            else:
                self._seat_words[seat] = None

    def _init_match(self, seed: int | str | None = None) -> None:
        validate_undercover_config(self.max_players, self.undercover_count, self.blank_count)
        if seed is not None:
            self._seed = seed
        elif self.default_seed is not None:
            self._seed = self.default_seed
        else:
            self._seed = random.SystemRandom().randint(1, 2**31 - 1)
        self._rng = random.Random(self._seed)

        pool_pairs = self.word_pairs if self.word_pairs else load_word_pairs()
        chosen = self._rng.choice(pool_pairs)
        self._civilian_word = chosen["civilian"]
        self._undercover_word = chosen["undercover"]
        self._word_category = chosen.get("category", "general")

        seats = self._sorted_seats()
        total = len(seats)
        civ_count = total - self.undercover_count - self.blank_count
        if civ_count < 1:
            raise ValueError(f"Not enough players ({total}) for configured impostors.")
        roles = (
            ["undercover"] * self.undercover_count
            + ["blank"] * self.blank_count
            + ["civilian"] * civ_count
        )
        self._rng.shuffle(roles)

        self._seat_roles = {seat: role for seat, role in zip(seats, roles)}
        self._sync_seat_words()
        self._alive = {seat: True for seat in seats}

        self.round = 1
        self.stage = "speaking"
        self.winner = None
        self._turn_order = list(seats)  # Round 1 starts at player_1 for predictable turn handshake
        self._turn_idx = 0
        self.active_seat = self._turn_order[0]
        self._current_votes = {}
        self._pk_candidates = []
        self._pending_blank_seat = None
        self._winning_seats = []
        self._speeches = []
        self._vote_rounds = []
        self._eliminations = []

    def _begin_next_round(self) -> list[dict[str, Any]]:
        self.round += 1
        self._current_votes = {}
        self._pk_candidates = []
        self._pending_blank_seat = None
        alive = self._alive_seats()
        if not alive:
            self._check_winner()
            return []
        offset = (self.round - 1) % len(alive)
        self._turn_order = alive[offset:] + alive[:offset]
        self._turn_idx = 0
        self.stage = "speaking"
        self.active_seat = self._turn_order[0]
        first_name = self._player_name(self.active_seat)
        return [
            {
                "text": f"Round {self.round} begins. {first_name} ({self.active_seat}) speaks first.",
                "urgency": "interrupt",
            }
        ]

    def _check_winner(self) -> str | None:
        alive = self._alive_seats()
        civ = sum(1 for s in alive if self._seat_roles.get(s) == "civilian")
        und = sum(1 for s in alive if self._seat_roles.get(s) == "undercover")
        blk = sum(1 for s in alive if self._seat_roles.get(s) == "blank")

        winner: str | None = None
        if und == 0 and blk == 0:
            winner = "civilian"
        elif und > 0 and und >= (civ + blk):
            winner = "undercover"
        elif und == 0 and blk > 0 and blk >= civ:
            winner = "blank"

        if winner is not None:
            self._winning_seats = [
                s for s in self._sorted_seats() if self._seat_roles.get(s) == winner
            ]
            self._pending_blank_seat = None
            self.stage = "finished"
            self.finish(winner=winner)
        return winner

    def _win_events(self) -> list[dict[str, Any]]:
        assert self.winner is not None
        return [
            {
                "text": (
                    f"Game over! {self.winner.upper()} wins! "
                    f"Civilian word: {self._civilian_word}, Undercover word: {self._undercover_word}."
                ),
                "urgency": "interrupt",
                "data": {"winner": self.winner, "winning_seats": list(self._winning_seats)},
            }
        ]

    def _advance_turn_after_elimination(self, prev_stage: str) -> list[dict[str, Any]]:
        if prev_stage == "pk_speaking":
            alive_pk = [s for s in self._pk_candidates if self._alive.get(s, False)]
            if len(alive_pk) <= 1:
                events = [{"text": "PK cancelled because fewer than 2 candidates remain."}]
                events.extend(self._begin_next_round())
                return events

        next_idx = self._turn_idx + 1
        while next_idx < len(self._turn_order) and not self._alive.get(self._turn_order[next_idx], False):
            next_idx += 1

        if next_idx < len(self._turn_order):
            self._turn_idx = next_idx
            self.active_seat = self._turn_order[next_idx]
            next_name = self._player_name(self.active_seat)
            return [{"text": f"Now it is {next_name} ({self.active_seat})'s turn to speak."}]

        if prev_stage == "pk_speaking":
            self.stage = "pk_voting"
            self._pk_candidates = [s for s in self._pk_candidates if self._alive.get(s, False)]
            self._current_votes = {}
            self.active_seat = None
            return [
                {
                    "text": f"PK speeches finished. Vote among {', '.join(self._pk_candidates)}.",
                    "urgency": "interrupt",
                }
            ]

        self.stage = "voting"
        self._current_votes = {}
        self.active_seat = None
        return [{"text": f"Round {self.round} speeches finished. All alive players, vote now.", "urgency": "interrupt"}]

    def _shared_state(self) -> dict[str, Any]:
        in_voting = self.stage in ("voting", "pk_voting")
        finished = self.phase == "finished"
        roster: list[dict[str, Any]] = []
        for seat in self._sorted_seats():
            alive = self._alive.get(seat, False)
            entry: dict[str, Any] = {
                "seat": seat,
                "name": self._player_name(seat),
                "alive": alive,
                "has_voted": (seat in self._current_votes) if in_voting else False,
            }
            if (not alive) or finished:
                entry["revealed_role"] = self._seat_roles.get(seat)
            roster.append(entry)

        state: dict[str, Any] = {
            "round": self.round,
            "stage": self.stage,
            "active_speaker": self.active_seat if self.stage in ("speaking", "pk_speaking", "blank_guess") else None,
            "turn_order": list(self._turn_order) if self.stage in ("speaking", "pk_speaking") else [],
            "pk_candidates": list(self._pk_candidates) if self._pk_candidates else [],
            "roster": roster,
            "speeches": list(self._speeches[-MAX_RECENT_SPEECHES:]),
            "last_vote_summary": dict(self._vote_rounds[-1]) if self._vote_rounds else None,
            "eliminated": list(self._eliminations),
            "winner": self.winner if finished else None,
            "winning_seats": list(self._winning_seats) if finished else [],
        }
        if finished:
            state["reveal"] = {
                "civilian_word": self._civilian_word,
                "undercover_word": self._undercover_word,
                "category": self._word_category,
                "roles": dict(self._seat_roles),
                "words": dict(self._seat_words),
            }
        return state

    # ------------------------------------------------------------ GameAdapter hooks

    def on_start(self) -> list[dict[str, Any]]:
        self._init_match(seed=None)
        first_name = self._player_name(self.active_seat or "player_1")
        return [
            {
                "text": (
                    f"Match started ({len(self.players)} players: {self.undercover_count} undercover, "
                    f"{self.blank_count} blank). Round 1 begins — {first_name} ({self.active_seat}) speaks first."
                ),
                "urgency": "interrupt",
            }
        ]

    def on_reset(self, seed: int | str | None = None) -> list[dict[str, Any]]:
        self._init_match(seed=seed)
        first_name = self._player_name(self.active_seat or "player_1")
        return [
            {
                "text": (
                    f"Match reset. Round 1 begins — {first_name} ({self.active_seat}) speaks first."
                ),
                "urgency": "interrupt",
            }
        ]

    def get_state(self, seat: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        private = {
            "role": self._seat_roles.get(seat),
            "word": self._seat_words.get(seat),
        }
        public = {
            "seat": seat,
            "name": self._player_name(seat),
            "alive": self._alive.get(seat, False),
            "has_voted": seat in self._current_votes,
        }
        return private, public, self._shared_state()

    def get_public_state(self) -> dict[str, Any]:
        return self._shared_state()

    def get_actions(self, seat: str) -> list[dict[str, Any]]:
        if self.phase != "playing":
            return []

        if self.stage == "blank_guess":
            if seat != self._pending_blank_seat:
                return []
            return [
                {
                    "name": "guess_word",
                    "label": "Guess Civilian Word",
                    "description": "Last chance: guess the civilian word to win immediately.",
                    "params": {"word": {"type": "string"}},
                },
                {
                    "name": "skip_guess",
                    "label": "Skip Guess",
                    "description": "Give up your last-chance guess and finalize elimination.",
                    "destructive": True,
                },
            ]

        if not self._alive.get(seat, False):
            return []

        if self.stage in ("speaking", "pk_speaking"):
            if seat != self.active_seat:
                return []
            actions: list[dict[str, Any]] = [
                {
                    "name": "speak",
                    "label": "Speak",
                    "description": f"Describe your word (1-{MAX_SPEECH_LEN} chars) without saying your secret word.",
                    "params": {"text": {"type": "string"}},
                }
            ]
            if self._seat_roles.get(seat) == "blank":
                actions.append(
                    {
                        "name": "guess_word",
                        "label": "Guess Civilian Word",
                        "description": "Risky: guess the civilian word to win immediately; a wrong guess eliminates you.",
                        "destructive": True,
                        "params": {"word": {"type": "string"}},
                    }
                )
            return actions

        if self.stage in ("voting", "pk_voting"):
            if seat in self._current_votes:
                return []
            if self.stage == "voting":
                targets = [s for s in self._alive_seats() if s != seat]
            else:
                targets = [s for s in self._pk_candidates if self._alive.get(s, False) and s != seat]
            if not targets:
                return []
            return [
                {
                    "name": "vote",
                    "label": "Vote",
                    "description": "Vote to eliminate one suspected player.",
                    "params": {"target": {"type": "enum", "values": targets}},
                }
            ]

        return []

    def apply_action(
        self,
        seat: str,
        seq: Any,
        name: Any,
        params: Any,
    ) -> tuple[bool, str | None, str, dict[str, dict[str, Any]]]:
        # Precondition checks mirror GameAdapter.apply_action order before domain validation.
        if seat not in self.players:
            return False, "seat_invalid", f"Unknown seat: {seat!r}", {}
        if self.phase in ("waiting", "finished") or (self.active_seat is not None and self.active_seat != seat):
            return False, "not_your_turn", "Not your turn.", {}
        if not is_strict_int(seq):
            return False, "invalid_params", "Field 'seq' must be an integer.", {}
        expected_seq = self._seqs.get(seat, 0)
        if seq != expected_seq:
            return False, "stale_frame", f"Expected seq {expected_seq}, got {seq}.", {}
        if not isinstance(name, str) or not name:
            return False, "invalid_params", "Field 'name' must be a non-empty string.", {}

        legal = self._last_actions.get(seat, [])
        action_spec = next((a for a in legal if a.get("name") == name), None)
        if action_spec is None:
            return False, "illegal_action", f"Action '{name}' is not available in seq {expected_seq}.", {}

        schema = action_spec.get("params") or {}
        if not isinstance(schema, dict):
            schema = {}
        err = validate_params(schema, params)
        if err is not None:
            return False, "invalid_params", err, {}

        if name == "speak":
            text = params["text"].strip()
            if not text:
                return False, "invalid_params", "Speech text must not be empty.", {}
            if len(text) > MAX_SPEECH_LEN:
                return False, "invalid_params", f"Speech text must be <= {MAX_SPEECH_LEN} characters.", {}
            my_word = self._seat_words.get(seat)
            if my_word and my_word.casefold() in text.casefold():
                return False, "invalid_params", "Speech must not contain your own secret word.", {}
        elif name == "guess_word":
            guess = params["word"].strip()
            if not guess:
                return False, "invalid_params", "Guessed word must not be empty.", {}
            if len(guess) > MAX_GUESS_LEN:
                return False, "invalid_params", f"Guessed word must be <= {MAX_GUESS_LEN} characters.", {}

        return super().apply_action(seat, seq, name, params)

    def on_action(self, seat: str, name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        actor_name = self._player_name(seat)

        if name == "speak":
            prev_stage = self.stage
            text = params["text"].strip()
            self._speeches.append(
                {
                    "round": self.round,
                    "stage": prev_stage,
                    "seat": seat,
                    "name": actor_name,
                    "text": text,
                }
            )
            events: list[dict[str, Any]] = [
                {
                    "text": text,
                    "trust": "player",
                    "from": seat,
                    "data": {"round": self.round, "stage": prev_stage},
                }
            ]
            self._turn_idx += 1
            if self._turn_idx < len(self._turn_order):
                self.active_seat = self._turn_order[self._turn_idx]
                next_name = self._player_name(self.active_seat)
                events.append({"text": f"Now it is {next_name} ({self.active_seat})'s turn to speak."})
            else:
                self._current_votes = {}
                self.active_seat = None
                if prev_stage == "pk_speaking":
                    self.stage = "pk_voting"
                    events.append(
                        {
                            "text": f"PK speeches finished. Vote among {', '.join(self._pk_candidates)}.",
                            "urgency": "interrupt",
                        }
                    )
                else:
                    self.stage = "voting"
                    events.append(
                        {
                            "text": f"Round {self.round} speeches finished. All alive players, vote now.",
                            "urgency": "interrupt",
                        }
                    )
            return events

        if name == "vote":
            target = params["target"]
            self._current_votes[seat] = target
            alive = self._alive_seats()
            if len(self._current_votes) < len(alive):
                return [
                    {
                        "text": f"{actor_name} ({seat}) submitted a vote ({len(self._current_votes)}/{len(alive)}).",
                    }
                ]

            is_pk = self.stage == "pk_voting"
            votes_snapshot = dict(self._current_votes)
            tally_counter = Counter(votes_snapshot.values())
            tally = {s: tally_counter[s] for s in sorted(tally_counter, key=_seat_sort_key)}
            max_votes = max(tally.values())
            top_seats = sorted([s for s, c in tally.items() if c == max_votes], key=_seat_sort_key)

            summary_text = ", ".join(f"{self._player_name(s)} ({s}): {c}" for s, c in tally.items())
            events = [{"text": f"Round {self.round}{' PK' if is_pk else ''} vote tally — {summary_text}."}]

            if len(top_seats) == 1:
                out_seat = top_seats[0]
                out_name = self._player_name(out_seat)
                out_role = self._seat_roles[out_seat]
                self._alive[out_seat] = False
                self._eliminations.append(
                    {
                        "round": self.round,
                        "seat": out_seat,
                        "name": out_name,
                        "role": out_role,
                        "reason": "voted_out",
                    }
                )
                self._vote_rounds.append(
                    {
                        "round": self.round,
                        "pk": is_pk,
                        "votes": votes_snapshot,
                        "tally": tally,
                        "eliminated": out_seat,
                        "outcome": "eliminated",
                    }
                )
                self._current_votes = {}
                self._pk_candidates = []

                if out_role == "blank":
                    self._pending_blank_seat = out_seat
                    self.stage = "blank_guess"
                    self.active_seat = out_seat
                    events.append(
                        {
                            "text": (
                                f"{out_name} ({out_seat}) was voted out and revealed as BLANK. "
                                "Last chance to guess the civilian word!"
                            ),
                            "urgency": "interrupt",
                        }
                    )
                    return events

                events.append(
                    {
                        "text": f"{out_name} ({out_seat}) was voted out (role: {out_role}).",
                        "urgency": "interrupt",
                    }
                )
                if self._check_winner() is not None:
                    events.extend(self._win_events())
                else:
                    events.extend(self._begin_next_round())
                return events

            # Tie handling
            if not is_pk:
                self._vote_rounds.append(
                    {
                        "round": self.round,
                        "pk": False,
                        "votes": votes_snapshot,
                        "tally": tally,
                        "eliminated": None,
                        "outcome": "pk",
                    }
                )
                self._pk_candidates = list(top_seats)
                self._turn_order = list(top_seats)
                self._turn_idx = 0
                self._current_votes = {}
                self.stage = "pk_speaking"
                self.active_seat = self._turn_order[0]
                first_name = self._player_name(self.active_seat)
                events.append(
                    {
                        "text": (
                            f"Tie vote between {', '.join(top_seats)}! Entering PK round — "
                            f"{first_name} ({self.active_seat}) speaks first."
                        ),
                        "urgency": "interrupt",
                    }
                )
                return events

            # Second tie in PK -> no elimination this round
            self._vote_rounds.append(
                {
                    "round": self.round,
                    "pk": True,
                    "votes": votes_snapshot,
                    "tally": tally,
                    "eliminated": None,
                    "outcome": "tie_no_elimination",
                }
            )
            self._pk_candidates = []
            self._current_votes = {}
            events.append(
                {
                    "text": f"PK vote tied again ({', '.join(top_seats)}). Nobody is eliminated this round.",
                    "urgency": "interrupt",
                }
            )
            events.extend(self._begin_next_round())
            return events

        if name == "guess_word":
            prev_stage = self.stage
            guess = params["word"].strip()
            if guess.casefold() == self._civilian_word.casefold():
                self._pending_blank_seat = None
                self._winning_seats = [seat]
                self.stage = "finished"
                self.finish(winner="blank")
                return [
                    {
                        "text": f"{actor_name} ({seat}) correctly guessed the civilian word '{self._civilian_word}'!",
                        "urgency": "interrupt",
                    },
                    *self._win_events(),
                ]

            if prev_stage == "blank_guess":
                self._pending_blank_seat = None
                events = [
                    {
                        "text": f"{actor_name} ({seat}) guessed '{guess}' — incorrect. Elimination finalized.",
                        "urgency": "interrupt",
                    }
                ]
                if self._check_winner() is not None:
                    events.extend(self._win_events())
                else:
                    events.extend(self._begin_next_round())
                return events

            # Wrong mid-round guess by an alive blank player
            self._alive[seat] = False
            self._eliminations.append(
                {
                    "round": self.round,
                    "seat": seat,
                    "name": actor_name,
                    "role": "blank",
                    "reason": "wrong_guess",
                }
            )
            events = [
                {
                    "text": f"{actor_name} ({seat}) guessed '{guess}' — wrong! Eliminated (role: blank).",
                    "urgency": "interrupt",
                }
            ]
            if self._check_winner() is not None:
                events.extend(self._win_events())
            else:
                events.extend(self._advance_turn_after_elimination(prev_stage))
            return events

        if name == "skip_guess":
            self._pending_blank_seat = None
            events = [
                {
                    "text": f"{actor_name} ({seat}) skipped the last-chance guess. Elimination finalized.",
                    "urgency": "interrupt",
                }
            ]
            if self._check_winner() is not None:
                events.extend(self._win_events())
            else:
                events.extend(self._begin_next_round())
            return events

        return []

    # ------------------------------------------------------- HTTP data-plane hooks

    def get_http_query(self, seat: str | None, view: str, topic: str) -> Any:
        if topic == "rules":
            return {
                "game": self.game_name,
                "max_players": self.max_players,
                "undercover_count": self.undercover_count,
                "blank_count": self.blank_count,
                "rules": self.rules,
            }
        if topic == "history":
            return {
                "round": self.round,
                "stage": self.stage,
                "speeches": list(self._speeches),
                "vote_rounds": list(self._vote_rounds),
                "eliminations": list(self._eliminations),
            }
        if topic == "secret":
            if view == "omniscient":
                return {
                    "words": {
                        "civilian": self._civilian_word,
                        "undercover": self._undercover_word,
                        "category": self._word_category,
                    },
                    "roles": dict(self._seat_roles),
                    "seat_words": dict(self._seat_words),
                }
            if seat in self._seat_roles:
                return {
                    "seat": seat,
                    "role": self._seat_roles[seat],
                    "word": self._seat_words[seat],
                }
            raise PermissionError("Forbidden")
        return None

    def get_replay(self) -> dict[str, Any]:
        return {
            "type": "replay",
            "v": "1.0",
            "game": self.game_name,
            "seed": self._seed,
            "winner": self.winner,
            "winning_seats": list(self._winning_seats),
            "words": {
                "civilian": self._civilian_word,
                "undercover": self._undercover_word,
                "category": self._word_category,
            },
            "roles": dict(self._seat_roles),
            "rounds": self.round,
            "speeches": list(self._speeches),
            "vote_rounds": list(self._vote_rounds),
            "eliminations": list(self._eliminations),
        }

    def on_debug_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("patch must be a JSON object")

        new_civ = self._civilian_word
        new_und = self._undercover_word
        if "civilian_word" in patch:
            cw = patch["civilian_word"]
            if not isinstance(cw, str) or not cw.strip():
                raise ValueError("civilian_word must be a non-empty string")
            new_civ = cw.strip()
        if "undercover_word" in patch:
            uw = patch["undercover_word"]
            if not isinstance(uw, str) or not uw.strip():
                raise ValueError("undercover_word must be a non-empty string")
            new_und = uw.strip()
        if new_civ and new_und and new_civ.casefold() == new_und.casefold():
            raise ValueError("civilian_word and undercover_word must differ")

        new_roles = dict(self._seat_roles)
        if "roles" in patch:
            roles_patch = patch["roles"]
            if not isinstance(roles_patch, dict):
                raise ValueError("roles must be an object mapping seat -> role")
            expected_seats = set(self.players.keys())
            if set(roles_patch.keys()) != expected_seats:
                raise ValueError(f"roles must specify exact seats: {sorted(expected_seats)}")
            for s, r in roles_patch.items():
                if not isinstance(r, str) or r not in VALID_ROLES:
                    raise ValueError(f"Invalid role {r!r} for seat {s!r}")
            civ_n = sum(1 for r in roles_patch.values() if r == "civilian")
            imp_n = sum(1 for r in roles_patch.values() if r in ("undercover", "blank"))
            if civ_n < 1 or imp_n < 1:
                raise ValueError("roles must include at least 1 civilian and 1 undercover/blank")
            new_roles = dict(roles_patch)

        self._civilian_word = new_civ
        self._undercover_word = new_und
        self._seat_roles = new_roles
        self._sync_seat_words()
        return {
            "round": self.round,
            "stage": self.stage,
            "civilian_word": self._civilian_word,
            "undercover_word": self._undercover_word,
            "roles": dict(self._seat_roles),
        }


def make_undercover_game_cls(
    *,
    max_players: int = 4,
    undercover_count: int = 1,
    blank_count: int = 0,
    word_pairs: list[dict[str, str]] | None = None,
    default_seed: int | str | None = None,
    expose_thoughts: str = "restricted",
) -> type[UndercoverGame]:
    """Create a configured `UndercoverGame` subclass suitable for `GameJackServer`."""
    validate_undercover_config(max_players, undercover_count, blank_count)
    if expose_thoughts not in ("off", "restricted", "public"):
        raise ValueError(f"Invalid expose_thoughts: {expose_thoughts!r}")

    configured_pairs = list(word_pairs) if word_pairs is not None else None

    class _ConfiguredUndercover(UndercoverGame):
        pass

    _ConfiguredUndercover.max_players = max_players
    _ConfiguredUndercover.undercover_count = undercover_count
    _ConfiguredUndercover.blank_count = blank_count
    _ConfiguredUndercover.word_pairs = configured_pairs
    _ConfiguredUndercover.default_seed = default_seed
    _ConfiguredUndercover.expose_thoughts = expose_thoughts
    return _ConfiguredUndercover


# --------------------------------------------------------------- local Web UI

async def _force_reset_room(srv: Any) -> dict[str, Any]:
    """Force-reset the room (clear seats/tokens/thoughts) for local operator recovery."""
    async with srv._lock:
        old_conns = list(srv._connections.values())
        spec_targets = list(srv._spectators.items())
        srv._connections.clear()
        srv._token_to_seat.clear()
        srv._seat_to_token.clear()
        srv._ack_cache.clear()
        srv._last_frames.clear()
        srv._last_thoughts.clear()
        srv._last_intents.clear()
        srv._empty_since = None
        srv.game = srv._game_cls()
    for ws in old_conns:
        try:
            await asyncio.wait_for(ws.close(code=4001, reason="room_reset"), timeout=1.0)
        except Exception:
            pass
    for spec_ws, meta in spec_targets:
        waiting_frame: dict[str, Any] = {
            "type": "frame",
            "seq": 0,
            "phase": "waiting",
            "role": "spectator",
            "view": meta.get("view", "public"),
            "state": {},
            "actions": [],
        }
        if meta.get("seat"):
            waiting_frame["seat"] = meta["seat"]
        try:
            await srv._send_json(spec_ws, waiting_frame)
        except Exception:
            pass
    return {"ok": True, "phase": srv.game.phase}


async def _disconnect_players(srv: Any) -> int:
    """Disconnect active player connections (built-in or external AI) and open seats immediately.

    Keeps the current match state intact so spectators/replay can still inspect it.
    """
    async with srv._lock:
        old_conns = list(srv._connections.values())
        srv._connections.clear()
        if srv.game.is_full and srv.game.phase != "waiting":
            srv._empty_since = 0.0
    for ws in old_conns:
        try:
            await asyncio.wait_for(ws.close(code=4002, reason="ai_stopped_by_operator"), timeout=1.0)
        except Exception:
            pass
    return len(old_conns)


async def _close_all_ws(srv: Any) -> None:
    """Close all active player & spectator WebSockets so server shutdown returns immediately."""
    async with srv._lock:
        targets = list(srv._connections.values()) + list(srv._spectators.keys())
        srv._connections.clear()
        srv._spectators.clear()
    for ws in targets:
        try:
            await asyncio.wait_for(ws.close(code=1001, reason="server_shutdown"), timeout=0.5)
        except Exception:
            pass


def _room_summary(srv: Any) -> dict[str, Any]:
    if srv is None:
        return {}
    game = srv.game
    return {
        "max_players": int(game.max_players),
        "occupied_seats": len(getattr(srv, "_connections", {})),
        "phase": str(getattr(game, "phase", "waiting")),
        "stage": str(getattr(game, "stage", "waiting")),
        "allow_omniscient": bool(getattr(srv, "allow_omniscient", False)),
        "expose_thoughts": str(getattr(srv, "expose_thoughts", "off")),
    }


class _QuietHandler(SimpleHTTPRequestHandler):
    api_host: str = "127.0.0.1"
    api_port: int = 8775
    ai_driver: BuiltinAIUndercoverDriver | None = None
    gj_server: Any = None
    gj_loop: asyncio.AbstractEventLoop | None = None
    stop_event: asyncio.Event | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _is_loopback_client(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _send_json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length."})
            return None
        if length < 0 or length > 64 * 1024:
            self._send_json(413, {"error": "Payload too large."})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return None
        if not isinstance(obj, dict):
            self._send_json(400, {"error": "JSON body must be an object."})
            return None
        return obj

    def _proxy(self, method: str, target_path: str, body: bytes | None = None) -> None:
        url = f"http://{self.api_host}:{self.api_port}{target_path}"
        headers: dict[str, str] = {}
        auth = self.headers.get("Authorization")
        if auth:
            headers["Authorization"] = auth
        ctype = self.headers.get("Content-Type")
        if ctype:
            headers["Content-Type"] = ctype
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5.0) as resp:
                data = resp.read()
                status = resp.status
                resp_ctype = resp.headers.get("Content-Type", "application/json; charset=utf-8")
        except urllib.error.HTTPError as exc:
            data = exc.read()
            status = exc.code
            resp_ctype = exc.headers.get("Content-Type", "application/json; charset=utf-8")
        except Exception as exc:
            data = f'{{"error":"upstream unreachable: {type(exc).__name__}"}}'.encode("utf-8")
            status = 502
            resp_ctype = "application/json; charset=utf-8"

        self.send_response(status)
        self.send_header("Content-Type", resp_ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/ai/status":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.ai_driver is None:
                self._send_json(503, {"error": "AI driver unavailable."})
                return
            payload = self.ai_driver.status()
            payload["room"] = _room_summary(self.gj_server)
            self._send_json(200, payload)
            return
        if self.path.startswith("/api/query/") or self.path == "/api/replay" or self.path == "/api/health":
            self._proxy("GET", self.path[len("/api"):])
            return
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        if self.path in ("/api/ai/start", "/api/ai/stop"):
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.ai_driver is None:
                self._send_json(503, {"error": "AI driver unavailable."})
                return
            if self.path == "/api/ai/stop":
                payload = self.ai_driver.stop()
                payload["room"] = _room_summary(self.gj_server)
                self._send_json(200, payload)
                return
            cfg = self._read_json_body()
            if cfg is None:
                return
            raw_bots = cfg.get("bot_count", 0)
            try:
                bot_count = int(raw_bots) if raw_bots not in (None, "") else 0
            except (TypeError, ValueError):
                self._send_json(400, {"error": "bot_count must be an integer."})
                return
            if bot_count <= 0 and self.gj_server is not None:
                info = _room_summary(self.gj_server)
                max_p = int(info.get("max_players", 4))
                occ = int(info.get("occupied_seats", 0))
                if info.get("phase") == "finished":
                    cfg["bot_count"] = max_p
                else:
                    cfg["bot_count"] = max(1, max_p - occ)
            try:
                status = self.ai_driver.start(cfg)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            status["room"] = _room_summary(self.gj_server)
            self._send_json(200, status)
            return
        if self.path == "/api/server/shutdown":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.gj_loop is None or self.stop_event is None:
                self._send_json(503, {"error": "Shutdown unavailable."})
                return
            self._send_json(200, {"ok": True, "message": "Shutting down..."})
            self.wfile.flush()
            self.gj_loop.call_soon_threadsafe(self.gj_loop.call_later, 0.05, self.stop_event.set)
            return
        if self.path == "/api/ai/quit":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            ai_status = self.ai_driver.stop() if self.ai_driver is not None else None
            disconnected = 0
            if self.gj_server is not None and self.gj_loop is not None:
                try:
                    disconnected = asyncio.run_coroutine_threadsafe(
                        _disconnect_players(self.gj_server),
                        self.gj_loop,
                    ).result(timeout=5.0)
                except Exception as exc:
                    self._send_json(500, {"error": f"Quit AI failed: {exc}"})
                    return
            self._send_json(200, {"ok": True, "disconnected": disconnected, "ai": ai_status, "room": _room_summary(self.gj_server)})
            return
        if self.path == "/api/room/reset":
            if not self._is_loopback_client():
                self._send_json(403, {"error": "Loopback only."})
                return
            if self.ai_driver is not None:
                self.ai_driver.stop()
            if self.gj_server is None or self.gj_loop is None:
                self._send_json(503, {"error": "Room server unavailable."})
                return
            try:
                res = asyncio.run_coroutine_threadsafe(_force_reset_room(self.gj_server), self.gj_loop).result(timeout=5.0)
            except Exception as exc:
                self._send_json(500, {"error": f"Reset failed: {exc}"})
                return
            self._send_json(200, res)
            return
        if self.path == "/api/debug/state":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > 64 * 1024:
                self.send_response(413)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = self.rfile.read(length) if length > 0 else b"{}"
            self._proxy("POST", "/debug/state", body=body)
            return
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _start_ui_server(
    host: str,
    ui_port: int,
    api_port: int = 8775,
    srv: Any = None,
    loop: asyncio.AbstractEventLoop | None = None,
    stop_event: asyncio.Event | None = None,
) -> ThreadingHTTPServer:
    examples_dir = Path(__file__).resolve().parent
    driver = BuiltinAIUndercoverDriver(f"ws://{host}:{api_port}")

    class _BoundHandler(_QuietHandler):
        pass

    _BoundHandler.api_host = host
    _BoundHandler.api_port = api_port
    _BoundHandler.ai_driver = driver
    _BoundHandler.gj_server = srv
    _BoundHandler.gj_loop = loop
    _BoundHandler.stop_event = stop_event
    handler = functools.partial(_BoundHandler, directory=str(examples_dir))
    httpd = ThreadingHTTPServer((host, ui_port), handler)
    httpd.daemon_threads = True
    httpd._ai_driver = driver  # type: ignore[attr-defined]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


async def _run(args: argparse.Namespace) -> None:
    word_pairs = load_word_pairs(Path(args.words_file)) if args.words_file else None
    game_cls = make_undercover_game_cls(
        max_players=args.players,
        undercover_count=args.undercover,
        blank_count=args.blank,
        word_pairs=word_pairs,
        default_seed=args.seed,
        expose_thoughts=args.expose_thoughts,
    )
    allow_debug = bool(args.debug_token)
    allow_omniscient = False if args.no_omniscient else bool(args.allow_omniscient or args.spectator_token)
    srv = create_server(
        game_cls,
        host=args.host,
        port=args.port,
        allow_omniscient=allow_omniscient,
        spectator_token=args.spectator_token,
        allow_replay=args.allow_replay,
        allow_debug=allow_debug,
        debug_token=args.debug_token,
    )
    await srv.start()

    stop_event = asyncio.Event()
    httpd: ThreadingHTTPServer | None = None
    if not args.no_ui:
        httpd = _start_ui_server(
            args.host,
            args.ui_port,
            api_port=srv.bound_port,
            srv=srv,
            loop=asyncio.get_running_loop(),
            stop_event=stop_event,
        )

    ws_url = f"ws://{args.host}:{srv.bound_port}"
    print("GameJack v1.0 Undercover (谁是卧底) running:")
    print(f"  Config    : {args.players} players ({args.undercover} undercover, {args.blank} blank)")
    print(f"  WS server : {ws_url}")
    if httpd is not None:
        print(f"  Web UI    : http://{args.host}:{args.ui_port}/undercover.html")
    print(f"  Check     : gj check {ws_url} --players {args.players}")
    print(f"  MCP       : gj mcp --uri {ws_url}")
    try:
        await stop_event.wait()
    finally:
        if httpd is not None:
            drv = getattr(httpd, "_ai_driver", None)
            if drv is not None:
                drv.stop()
        await _close_all_ws(srv)
        try:
            await asyncio.wait_for(srv.stop(), timeout=1.5)
        except (asyncio.TimeoutError, TimeoutError):
            pass
        if httpd is not None:
            t_sd = threading.Thread(target=httpd.shutdown, daemon=True)
            t_sd.start()
            t_sd.join(timeout=1.0)
            try:
                httpd.server_close()
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Run GameJack v1.0 Who is the Undercover example server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("GJ_PORT", "8775")),
        help="WebSocket/HTTP port (default: $GJ_PORT or 8775)",
    )
    parser.add_argument("--ui-port", type=int, default=8776, help="Static Web UI port (default: 8776)")
    parser.add_argument("--no-ui", action="store_true", help="Disable static Web UI HTTP server")
    parser.add_argument("--players", type=int, default=4, help="Total seats (4-8, default: 4)")
    parser.add_argument("--undercover", type=int, default=1, help="Number of undercover players (default: 1)")
    parser.add_argument("--blank", type=int, default=0, help="Number of blank (Mr. White) players (default: 0)")
    parser.add_argument("--seed", default=None, help="Optional default deterministic seed")
    parser.add_argument("--words-file", default=None, help="Optional custom JSON word-pairs file")
    parser.add_argument(
        "--spectator-token",
        default=os.environ.get("GJ_SPECTATOR_TOKEN"),
        help="Read-only token for seat/omniscient spectators (default: $GJ_SPECTATOR_TOKEN)",
    )
    parser.add_argument("--allow-omniscient", action="store_true", help="Enable view='omniscient' spectator mode")
    parser.add_argument("--no-omniscient", action="store_true", help="Force-disable view='omniscient'")
    parser.add_argument(
        "--expose-thoughts",
        choices=["off", "restricted", "public"],
        default="restricted",
        help="Spectator thought/intent exposure policy (default: restricted)",
    )
    parser.add_argument("--debug-token", default=None, help="Enable POST /debug/state with this independent Bearer token")
    parser.add_argument("--no-replay", dest="allow_replay", action="store_false", help="Disable post-match GET /replay")
    parser.set_defaults(allow_replay=True)
    args = parser.parse_args()
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
