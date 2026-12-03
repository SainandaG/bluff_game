"""Optional AI bots for Bluff Check.

Bots only ever see what a human sitting in their seat would see:
  * their own hand,
  * the public game view (card counts, claims, pile size, ...),
  * the public event stream (plays, passes, revealed cards after a challenge).
They never read other players' hidden cards.

Card counting
-------------
Each bot remembers:
  * `known[pid]`  ranks it *knows* another player holds, because it saw those cards
                  revealed and picked up (plus any cards the bot itself had put on that pile),
  * `burned`      its own cards that were discarded unseen when a round cleared,
  * `my_pile`     cards it has put on the current pile.
From that it computes how many copies of a rank could possibly still be in the
challenged player's hand. A claim larger than that is impossible and is always
challenged. Otherwise it estimates a bluff probability and compares it with a
risk threshold that grows with the size of the pile.

`style="autopilot"` is a cautious stand-in for a disconnected human: it only plays
truthfully, passes otherwise, and never calls bluff.
"""
from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Optional

from .cards import JOKER, RANKS, Card

BOT_NAMES = ["Chintu", "Pinky", "Bunty", "Golu", "Tinku", "Munni", "Babloo", "Dolly", "Pappu", "Rinku"]


@dataclass
class BotDecision:
    action: str                      # "play" | "pass" | "challenge"
    card_ids: list[str] = field(default_factory=list)
    rank: Optional[str] = None


class BotBrain:
    def __init__(self, player_id: str, rng: Optional[random.Random] = None, style: str = "bot") -> None:
        self.pid = player_id
        self.rng = rng or random.Random()
        self.style = style
        self.boldness = self.rng.uniform(0.75, 1.3) if style == "bot" else 0.0
        self.known: dict[str, Counter] = defaultdict(Counter)
        self.burned: Counter = Counter()
        self.my_pile: list[str] = []          # ranks of the cards I put on the current pile
        self._pending: list[str] = []         # ranks of the cards in my last decision
        self._considered: set[tuple] = set()  # plays I already decided whether to challenge

    # ------------------------------------------------------------- memory
    def observe(self, event: dict) -> None:
        kind = event.get("kind")
        if kind == "play":
            if event["player"] == self.pid:
                self.my_pile.extend(self._pending)
                self._pending = []
            else:
                # They might have played any of the cards I know about (a bluff
                # uses other ranks), so stay sound: forget up to `count` of each.
                k = self.known[event["player"]]
                for r in list(k):
                    k[r] = max(0, k[r] - event["count"])
        elif kind == "reveal_result":
            gained = Counter(self.my_pile)
            if event["target"] != self.pid:
                gained += Counter(c["rank"] for c in event["cards"])
            if event["taker"] != self.pid:
                self.known[event["taker"]] += gained
            self.my_pile = []
        elif kind == "round_clear":
            self.burned += Counter(self.my_pile)
            self.my_pile = []
        elif kind == "finished":
            self.known.pop(event["player"], None)

    # ------------------------------------------------------------- decisions
    @staticmethod
    def play_key(view: dict) -> tuple:
        return (view["roundNo"], len(view["pilePlays"]))

    def wants_challenge(self, view: dict, hand: list[Card]) -> bool:
        """Decide (once per play) whether to call BLUFF on the last play."""
        you = view.get("you") or {}
        if not you.get("canChallenge") or self.style != "bot":
            return False
        key = self.play_key(view)
        if key in self._considered:
            return False
        self._considered.add(key)

        lp = view["lastPlay"]
        p = self.bluff_probability(view, hand)
        if p >= 1.0:
            return True
        threshold = 0.45 + min(0.15, view["pileCount"] / 60)   # big pile = costly mistake
        if view["handCounts"].get(lp["playerId"], 1) == 0:
            threshold -= 0.12   # they're about to go out: worth the risk
        threshold /= 0.7 + 0.3 * self.boldness
        return p + self.rng.uniform(-0.08, 0.08) >= threshold

    def choose_turn(self, view: dict, hand: list[Card]) -> BotDecision:
        you = view.get("you") or {}
        if you.get("mustLead"):
            return self._lead(view, hand)
        if you.get("canChallenge") and self.wants_challenge(view, hand):
            return BotDecision("challenge")
        if you.get("canPlay"):
            return self._follow(view, hand)
        return BotDecision("pass")

    # ------------------------------------------------------------- estimates
    def max_possible(self, view: dict, hand: list[Card], target: str, rank: str) -> int:
        """Most copies of `rank` (jokers included) the target could have played."""
        decks = view["decks"]
        jokers_total = 2 * decks if view["jokers"] else 0
        certain_elsewhere = Counter(c.rank for c in hand)
        certain_elsewhere += Counter(self.my_pile)
        certain_elsewhere += self.burned
        for pid, k in self.known.items():
            if pid not in (target, self.pid):
                certain_elsewhere += k
        rank_left = 4 * decks - certain_elsewhere[rank]
        jokers_left = jokers_total - certain_elsewhere[JOKER]
        return max(0, rank_left) + max(0, jokers_left)

    def bluff_probability(self, view: dict, hand: list[Card]) -> float:
        lp = view["lastPlay"]
        target, n, rank = lp["playerId"], lp["count"], lp["rank"]
        avail = self.max_possible(view, hand, target, rank)
        if n > avail:
            return 1.0         # impossible claim: more copies than can exist outside my view
        if self.known[target][rank] >= n:
            return 0.05        # I watched them pick these exact cards up
        # Logistic model fitted on simulated games (see README). Big claims, claims
        # of a rank I hold many of, and plays that empty a hand are suspicious;
        # round leads usually pick a rank the leader really holds.
        left = view["handCounts"].get(target, 0)
        claimed_this_round = sum(pp["count"] for pp in view["pilePlays"])
        mine = sum(1 for c in hand if c.rank == rank)
        z = (-1.65
             + 0.46 * n
             - 0.65 * (n / max(avail, 1))
             + 1.10 * mine / (4 * view["decks"])
             + 1.36 * (left == 0)
             + 0.86 * (0 < left <= 2)
             - 2.00 * bool(lp.get("isLead"))
             + 0.12 * (claimed_this_round > avail))
        return 1.0 / (1.0 + math.exp(-z))

    # ------------------------------------------------------------- moves
    def _decide_play(self, cards: list[Card], rank: str) -> BotDecision:
        self._pending = [c.rank for c in cards]
        return BotDecision("play", [c.id for c in cards], rank)

    @staticmethod
    def _group(hand: list[Card]) -> dict[str, list[Card]]:
        groups: dict[str, list[Card]] = defaultdict(list)
        for c in hand:
            if not c.is_joker:
                groups[c.rank].append(c)
        return groups

    def _junk(self, hand: list[Card], exclude_rank: Optional[str], k: int, used: set[str]) -> list[Card]:
        """Least useful cards to bluff with: ranks I hold fewest of, never jokers."""
        groups = self._group(hand)
        pool = sorted(
            (c for r, cs in groups.items() if r != exclude_rank for c in cs if c.id not in used),
            key=lambda c: (len(groups[c.rank]), self.rng.random()),
        )
        return pool[:k]

    def _lead(self, view: dict, hand: list[Card]) -> BotDecision:
        mx = view["maxPerPlay"]
        groups = self._group(hand)
        jokers = [c for c in hand if c.is_joker]
        if not groups:                       # only jokers left: always truthful
            return self._decide_play(jokers[:mx], self.rng.choice(RANKS))
        best = max(len(v) for v in groups.values())
        rank = self.rng.choice([r for r, v in groups.items() if v and len(v) == best])

        # Can I go out right now, truthfully?
        if len(hand) <= mx and len(groups) == 1:
            return self._decide_play(hand, rank)
        # Bold bots sometimes try to dump a small mixed hand in one go.
        if self.style == "bot" and len(hand) <= mx and self.rng.random() < 0.25 * self.boldness:
            return self._decide_play(hand, rank)

        take = groups[rank][:mx]
        if self.style == "bot" and len(take) < mx and len(hand) > 3 and self.rng.random() < 0.18 * self.boldness:
            take = take + self._junk(hand, rank, 1, {c.id for c in take})
        return self._decide_play(take, rank)

    def _follow(self, view: dict, hand: list[Card]) -> BotDecision:
        rank = view["activeRank"]
        mx = view["maxPerPlay"]
        matching = [c for c in hand if c.rank == rank]
        jokers = [c for c in hand if c.is_joker]

        truthful = matching + jokers
        if truthful and len(hand) <= mx and len(truthful) == len(hand):
            return self._decide_play(hand, rank)          # go out truthfully
        if matching:
            take = matching[:mx]
            if self.style == "bot" and len(take) < mx and self.rng.random() < 0.15 * self.boldness:
                take = take + self._junk(hand, rank, 1, {c.id for c in take})
            return self._decide_play(take, rank)
        if self.style != "bot":
            return BotDecision("pass")
        if jokers and self.rng.random() < 0.5:
            return self._decide_play(jokers[:1], rank)

        supply = 4 * view["decks"] + (2 * view["decks"] if view["jokers"] else 0)
        claimed = sum(pp["count"] for pp in view["pilePlays"])
        chance = 0.32 * self.boldness - min(0.2, view["pileCount"] / 40)
        if claimed >= supply - 1:
            chance -= 0.25
        if len(hand) <= 3:
            chance += 0.1
        if self.rng.random() < chance:
            k = 2 if (len(hand) > 6 and self.rng.random() < 0.25) else 1
            k = min(k, max(0, supply - claimed))
            junk = self._junk(hand, rank, k, set())
            if junk:
                return self._decide_play(junk, rank)
        return BotDecision("pass")
