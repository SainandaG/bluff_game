"""Authoritative Bluff Check game engine.

Pure game logic: no networking, no clocks. The room layer (rooms.py) owns the
timers and calls `close_challenge_window`, `resolve_reveal` and `timeout` when
they fire. Every rule decision lives here so it can be unit-tested.

Phases
------
LEAD       The round leader must play 1-4 cards face down and declare a rank (A-K).
CHALLENGE  The 4-second window right after any play. Anyone except the player who
           just played may call BLUFF. Nobody may play or pass yet.
TURN       The next player may play (claiming the active rank), pass, or call BLUFF.
           Everyone else may still call BLUFF on the last play until that player acts.
REVEAL     Only the challenged batch is shown to everyone; the room resolves it
           after 3 seconds.
GAME_OVER  Rankings are final.
"""
from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Optional

from .cards import RANKS, Card, build_deck, sort_key

MAX_CARDS_PER_PLAY = 4


class Phase(str, Enum):
    LEAD = "lead"
    CHALLENGE = "challenge"
    TURN = "turn"
    REVEAL = "reveal"
    GAME_OVER = "game_over"


class GameError(Exception):
    """An illegal move. The message is safe to show to the player."""


@dataclass
class Play:
    player_id: str
    cards: list[Card]
    rank: str
    is_lead: bool
    locked: bool = False   # locked = can no longer be challenged

    @property
    def count(self) -> int:
        return len(self.cards)

    def is_truthful(self) -> bool:
        return all(c.matches(self.rank) for c in self.cards)


@dataclass
class GameOptions:
    decks: int = 1
    jokers: bool = False          # jokers are wild: always count as the declared rank
    play_for_ranks: bool = True   # keep playing until one player is left holding cards
    strict_pass: bool = False     # once you pass you sit out until the round ends (you can still call BLUFF)
    max_per_play: int = MAX_CARDS_PER_PLAY


@dataclass
class Game:
    player_ids: Iterable[str]
    options: GameOptions = field(default_factory=GameOptions)
    rng: random.Random = field(default_factory=random.Random)
    first_player: Optional[str] = None

    def __post_init__(self) -> None:
        self.order: list[str] = list(self.player_ids)
        if len(self.order) < 2:
            raise ValueError("Bluff needs at least 2 players")
        if len(set(self.order)) != len(self.order):
            raise ValueError("duplicate player ids")

        deck = build_deck(self.options.decks, self.options.jokers)
        self.total_cards = len(deck)
        self.rng.shuffle(deck)
        n = len(self.order)
        start = self.order.index(self.first_player) if self.first_player else self.rng.randrange(n)

        # Deal everything. Uneven decks give the extra cards to the first players
        # after (and including) the starting player.
        self.hands: dict[str, list[Card]] = {pid: [] for pid in self.order}
        for i, card in enumerate(deck):
            self.hands[self.order[(start + i) % n]].append(card)
        for hand in self.hands.values():
            hand.sort(key=sort_key)

        self.phase: Phase = Phase.LEAD
        self.current: Optional[str] = self.order[start]
        self.active_rank: Optional[str] = None
        self.pile: list[Play] = []
        self.passed: set[str] = set()
        self.finished: list[str] = []
        self.ranking: list[str] = []
        self.loser: Optional[str] = None
        self.discarded = 0
        self.reveal: Optional[dict] = None
        self.round_no = 1
        self.events: list[dict] = []
        self._emit("round_start", leader=self.current, round=self.round_no)

    # ------------------------------------------------------------------ queries
    @property
    def last_play(self) -> Optional[Play]:
        return self.pile[-1] if self.pile else None

    def pile_count(self) -> int:
        return sum(p.count for p in self.pile)

    def in_game(self, pid: str) -> bool:
        """Still holding cards (players who emptied their hand can't act)."""
        return bool(self.hands.get(pid)) and pid not in self.finished

    def active_players(self) -> list[str]:
        return [p for p in self.order if self.in_game(p)]

    def next_player_after(self, pid: str, skip_passed: bool = False) -> Optional[str]:
        n = len(self.order)
        i = self.order.index(pid)
        for k in range(1, n):
            q = self.order[(i + k) % n]
            if self.in_game(q) and not (skip_passed and q in self.passed):
                return q
        return None

    def can_play(self, pid: str) -> bool:
        return self.phase in (Phase.LEAD, Phase.TURN) and pid == self.current

    def can_pass(self, pid: str) -> bool:
        return self.phase == Phase.TURN and pid == self.current

    def can_challenge(self, pid: str) -> bool:
        lp = self.last_play
        return (
            self.phase in (Phase.CHALLENGE, Phase.TURN)
            and lp is not None
            and not lp.locked
            and pid != lp.player_id
            and self.in_game(pid)
        )

    def cards_accounted(self) -> int:
        """Invariant helper for tests: every card is somewhere."""
        return sum(len(h) for h in self.hands.values()) + self.pile_count() + self.discarded

    # ------------------------------------------------------------------ actions
    def play(self, pid: str, card_ids: list[str], declared_rank: Optional[str] = None) -> None:
        if self.phase == Phase.CHALLENGE:
            raise GameError("Hold on, the bluff window is still open.")
        if self.phase not in (Phase.LEAD, Phase.TURN) or pid != self.current:
            raise GameError("It's not your turn.")
        is_lead = self.phase == Phase.LEAD
        if is_lead:
            if declared_rank not in RANKS:
                raise GameError("Pick a rank (A to K) to declare.")
            rank = declared_rank
        else:
            rank = self.active_rank  # the declared rank is locked for the round
        cards = self._validate_selection(pid, card_ids)

        if not is_lead:
            # Acting on your turn locks the previous play: too late to challenge it now.
            self._lock_last_play()
            if self.phase == Phase.GAME_OVER:
                return

        chosen = {c.id for c in cards}
        self.hands[pid] = [c for c in self.hands[pid] if c.id not in chosen]
        if is_lead:
            self.active_rank = rank
            self.passed.clear()
        elif not self.options.strict_pass:
            self.passed.clear()
        self.pile.append(Play(pid, cards, rank, is_lead))
        self.phase = Phase.CHALLENGE
        self.current = pid
        self._emit("play", player=pid, count=len(cards), rank=rank, lead=is_lead,
                   cards_left=len(self.hands[pid]))

    def pass_turn(self, pid: str, auto: bool = False) -> None:
        if self.phase == Phase.CHALLENGE:
            raise GameError("Hold on, the bluff window is still open.")
        if self.phase == Phase.LEAD and pid == self.current:
            raise GameError("You're leading this round, so you must play at least one card.")
        if self.phase != Phase.TURN or pid != self.current:
            raise GameError("It's not your turn.")
        self._lock_last_play()
        if self.phase == Phase.GAME_OVER:
            return
        self.passed.add(pid)
        self._emit("pass", player=pid, auto=auto)
        self._advance_after(pid)

    def challenge(self, pid: str) -> None:
        lp = self.last_play
        if self.phase == Phase.REVEAL:
            raise GameError("Someone already called BLUFF!")
        if lp is None or self.phase not in (Phase.CHALLENGE, Phase.TURN):
            raise GameError("There's nothing to call bluff on right now.")
        if lp.locked:
            raise GameError("Too late, that play is locked in.")
        if pid == lp.player_id:
            raise GameError("You can't call bluff on your own play.")
        if not self.in_game(pid):
            raise GameError("Only players still holding cards can call bluff.")
        bluff = not lp.is_truthful()
        self.phase = Phase.REVEAL
        self.current = None
        self.reveal = {
            "challengerId": pid,
            "targetId": lp.player_id,
            "rank": lp.rank,
            "cards": [c.to_dict() for c in lp.cards],
            "wasBluff": bluff,
            "pileCount": self.pile_count(),
            "takerId": lp.player_id if bluff else pid,
        }
        self._emit("challenge", challenger=pid, target=lp.player_id)

    # Timer callbacks ---------------------------------------------------------
    def close_challenge_window(self) -> bool:
        if self.phase != Phase.CHALLENGE:
            return False
        lp = self.last_play
        nxt = self.next_player_after(lp.player_id, skip_passed=self.options.strict_pass)
        if nxt is None:  # defensive: nobody left who may act this round
            self._lock_last_play()
            if self.phase != Phase.GAME_OVER:
                self._clear_round()
            return True
        self.phase = Phase.TURN
        self.current = nxt
        return True

    def resolve_reveal(self) -> bool:
        if self.phase != Phase.REVEAL:
            return False
        r = self.reveal
        lp = self.last_play
        lp.locked = True
        bluff = r["wasBluff"]
        taker = r["targetId"] if bluff else r["challengerId"]
        picked = [c for p in self.pile for c in p.cards]
        self.hands[taker].extend(picked)
        self.hands[taker].sort(key=sort_key)
        self._emit("reveal_result", challenger=r["challengerId"], target=r["targetId"], bluff=bluff,
                   taker=taker, picked_up=len(picked), rank=r["rank"], cards=r["cards"])
        self.pile = []
        self.reveal = None

        # Winner of the challenge leads: the challenger if the bluff was caught,
        # otherwise the truthful player.
        leader = r["challengerId"] if bluff else r["targetId"]
        target = r["targetId"]
        if not bluff and not self.hands[target] and target not in self.finished:
            # A truthful final play survived the challenge: that player is out.
            self._finish(target)
            if self.phase == Phase.GAME_OVER:
                return True
            leader = self.next_player_after(target)
        self._start_round(leader)
        return True

    def timeout(self, pid: str) -> bool:
        """Turn timer ran out: auto-pass, or auto-lead one card if leading."""
        if pid != self.current:
            return False
        if self.phase == Phase.LEAD:
            card, rank = self._auto_lead_choice(pid)
            self.play(pid, [card.id], rank)
            self.events[-1]["auto"] = True
            return True
        if self.phase == Phase.TURN:
            self.pass_turn(pid, auto=True)
            return True
        return False

    # ------------------------------------------------------------------ views
    def public_view(self, viewer: Optional[str] = None) -> dict:
        """State that is safe to send to `viewer`. Never contains hidden cards."""
        lp = self.last_play
        view = {
            "phase": self.phase.value,
            "currentPlayerId": self.current,
            "activeRank": self.active_rank,
            "pileCount": self.pile_count(),
            "pilePlays": [{"playerId": p.player_id, "count": p.count} for p in self.pile],
            "discardedCount": self.discarded,
            "roundNo": self.round_no,
            "lastPlay": None if lp is None else {
                "playerId": lp.player_id, "count": lp.count, "rank": lp.rank,
                "locked": lp.locked, "isLead": lp.is_lead,
            },
            "passedIds": [p for p in self.order if p in self.passed],
            "finishedIds": list(self.finished),
            "ranking": list(self.ranking),
            "loserId": self.loser,
            "handCounts": {pid: len(h) for pid, h in self.hands.items()},
            "reveal": dict(self.reveal) if self.reveal else None,
            "maxPerPlay": self.options.max_per_play,
            "totalCards": self.total_cards,
            "decks": self.options.decks,
            "jokers": self.options.jokers,
            "strictPass": self.options.strict_pass,
        }
        if viewer in self.hands:
            view["you"] = {
                "canPlay": self.can_play(viewer),
                "canPass": self.can_pass(viewer),
                "canChallenge": self.can_challenge(viewer),
                "mustLead": self.phase == Phase.LEAD and self.current == viewer,
            }
        return view

    def hand_of(self, pid: str) -> list[dict]:
        return [c.to_dict() for c in sorted(self.hands.get(pid, []), key=sort_key)]

    def drain_events(self) -> list[dict]:
        out, self.events = self.events, []
        return out

    # ------------------------------------------------------------------ internals
    def _emit(self, kind: str, **data) -> None:
        self.events.append({"kind": kind, **data})

    def _validate_selection(self, pid: str, card_ids) -> list[Card]:
        if not isinstance(card_ids, (list, tuple)) or not all(isinstance(c, str) for c in card_ids):
            raise GameError("Invalid card selection.")
        n = len(card_ids)
        if n < 1 or n > self.options.max_per_play:
            raise GameError(f"Play between 1 and {self.options.max_per_play} cards.")
        if len(set(card_ids)) != n:
            raise GameError("The same card was selected twice.")
        by_id = {c.id: c for c in self.hands[pid]}
        missing = [cid for cid in card_ids if cid not in by_id]
        if missing:
            raise GameError("You don't have those cards.")
        return [by_id[cid] for cid in card_ids]

    def _lock_last_play(self) -> None:
        lp = self.last_play
        if lp is None or lp.locked:
            return
        lp.locked = True
        if not self.hands[lp.player_id] and lp.player_id not in self.finished:
            # Their final cards survived: nobody challenged before the next move.
            self._finish(lp.player_id)

    def _advance_after(self, pid: str) -> None:
        lp = self.last_play
        others = [p for p in self.active_players() if p != lp.player_id]
        if all(p in self.passed for p in others):
            self._clear_round()
            return
        nxt = self.next_player_after(pid, skip_passed=self.options.strict_pass)
        if nxt is None:
            self._clear_round()
            return
        self.phase = Phase.TURN
        self.current = nxt

    def _clear_round(self) -> None:
        """Everyone else passed: the pile is discarded unseen."""
        lp = self.last_play
        n = self.pile_count()
        self.discarded += n
        last = lp.player_id
        leader = last if self.in_game(last) else self.next_player_after(last)
        self._emit("round_clear", discarded=n, leader=leader, last_player=last)
        self.pile = []
        self._start_round(leader)

    def _start_round(self, leader: str) -> None:
        self.pile = []
        self.passed.clear()
        self.active_rank = None
        self.reveal = None
        self.round_no += 1
        self.phase = Phase.LEAD
        self.current = leader
        self._emit("round_start", leader=leader, round=self.round_no)

    def _finish(self, pid: str) -> None:
        self.finished.append(pid)
        self._emit("finished", player=pid, place=len(self.finished))
        remaining = self.active_players()
        if not self.options.play_for_ranks or len(remaining) <= 1:
            self._end_game(remaining)

    def _end_game(self, remaining: list[str]) -> None:
        remaining = sorted(remaining, key=lambda p: len(self.hands[p]))
        self.ranking = list(self.finished) + remaining
        self.loser = remaining[-1] if remaining else None
        self.phase = Phase.GAME_OVER
        self.current = None
        self._emit("game_over", ranking=list(self.ranking), loser=self.loser)

    def _auto_lead_choice(self, pid: str) -> tuple[Card, str]:
        hand = self.hands[pid]
        counts = Counter(c.rank for c in hand if not c.is_joker)
        if not counts:
            return hand[0], RANKS[0]
        best = max(counts.values())
        rank = min((r for r, v in counts.items() if v == best), key=RANKS.index)
        return next(c for c in hand if c.rank == rank), rank
