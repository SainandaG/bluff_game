"""Card and deck primitives for Bluff Check."""
from __future__ import annotations

from dataclasses import dataclass

RANKS: tuple[str, ...] = ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")
SUITS: tuple[str, ...] = ("S", "H", "D", "C")
JOKER = "JK"
RANK_ORDER = {r: i for i, r in enumerate(RANKS)}
RANK_ORDER[JOKER] = len(RANKS)


@dataclass(frozen=True)
class Card:
    id: str      # unique inside one game, e.g. "KS0" (King of spades, deck 0) or "JK0a"
    rank: str    # "A".."K" or "JK"
    suit: str    # "S" | "H" | "D" | "C" | "" (joker)

    @property
    def is_joker(self) -> bool:
        return self.rank == JOKER

    def matches(self, declared_rank: str) -> bool:
        """A card is truthful for a claim if it is that rank, or a wild joker."""
        return self.is_joker or self.rank == declared_rank

    def to_dict(self) -> dict:
        return {"id": self.id, "rank": self.rank, "suit": self.suit}


def build_deck(decks: int = 1, jokers: bool = False) -> list[Card]:
    if decks not in (1, 2):
        raise ValueError("decks must be 1 or 2")
    cards: list[Card] = []
    for d in range(decks):
        for s in SUITS:
            for r in RANKS:
                cards.append(Card(f"{r}{s}{d}", r, s))
        if jokers:
            cards.append(Card(f"JK{d}a", JOKER, ""))
            cards.append(Card(f"JK{d}b", JOKER, ""))
    return cards


def sort_key(card: Card) -> tuple[int, str]:
    return (RANK_ORDER[card.rank], card.suit)


def auto_deck_count(players: int) -> int:
    """1 deck for 2-4 players, 2 decks (104 cards) for 5-8 players."""
    return 1 if players <= 4 else 2
