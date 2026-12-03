import json
import random

import pytest

from app.bot_engine import BotBrain
from app.cards import Card, auto_deck_count, build_deck
from app.game import Game, GameError, GameOptions, Phase


def C(spec: str, deck: int = 0) -> Card:
    """C('KS') -> King of spades; C('10H'); C('JK') -> joker."""
    if spec.startswith("JK"):
        return Card(f"JK{deck}{spec[2:] or 'a'}", "JK", "")
    return Card(f"{spec}{deck}", spec[:-1], spec[-1])


def rigged(hands: dict, first: str, **opts) -> Game:
    """A game with hand-picked cards, so edge cases are deterministic."""
    g = Game(list(hands), GameOptions(**opts), random.Random(1), first_player=first)
    g.hands = {pid: [C(s) if isinstance(s, str) else s for s in cards] for pid, cards in hands.items()}
    g.total_cards = sum(len(h) for h in g.hands.values())
    g.drain_events()
    return g


def ids(g: Game, pid: str, *specs: str) -> list[str]:
    out = []
    for s in specs:
        out.append(next(c.id for c in g.hands[pid] if c.id.startswith(s) and c.id not in out))
    return out


# ------------------------------------------------------------------ deal
def test_deal_one_deck_three_players_uneven():
    g = Game(["a", "b", "c"], GameOptions(decks=1), random.Random(7), first_player="b")
    sizes = {p: len(h) for p, h in g.hands.items()}
    assert sizes == {"b": 18, "c": 17, "a": 17}       # the extra card goes to the starter
    assert g.current == "b" and g.phase == Phase.LEAD
    assert g.cards_accounted() == 52


def test_two_decks_for_five_plus_and_jokers():
    assert auto_deck_count(4) == 1 and auto_deck_count(5) == 2 and auto_deck_count(8) == 2
    assert len(build_deck(2)) == 104
    assert len(build_deck(2, jokers=True)) == 108
    g = Game([f"p{i}" for i in range(5)], GameOptions(decks=2), random.Random(3))
    assert sorted(len(h) for h in g.hands.values()) == [20, 21, 21, 21, 21]
    all_ids = [c.id for h in g.hands.values() for c in h]
    assert len(all_ids) == len(set(all_ids)) == 104   # duplicate cards still have unique ids


# ------------------------------------------------------------------ lead / turn rules
def test_leader_must_declare_rank_and_cannot_pass():
    g = rigged({"a": ["KS", "KH", "2C"], "b": ["3S", "4S"]}, "a")
    with pytest.raises(GameError):
        g.pass_turn("a")
    with pytest.raises(GameError):
        g.play("a", ids(g, "a", "KS"))           # no rank declared
    with pytest.raises(GameError):
        g.play("a", ids(g, "a", "KS"), "Z")
    with pytest.raises(GameError):
        g.challenge("b")                          # nothing to challenge yet
    g.play("a", ids(g, "a", "KS", "KH"), "K")
    assert g.phase == Phase.CHALLENGE and g.active_rank == "K"


def test_challenge_window_blocks_play_and_pass():
    g = rigged({"a": ["KS", "2C"], "b": ["3S", "4S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    with pytest.raises(GameError):
        g.play("b", ids(g, "b", "3S"))
    with pytest.raises(GameError):
        g.pass_turn("b")
    g.close_challenge_window()
    assert g.phase == Phase.TURN and g.current == "b"


def test_follow_play_ignores_client_rank():
    g = rigged({"a": ["KS", "2C"], "b": ["3S", "4S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.play("b", ids(g, "b", "3S"), "3")          # tries to change the rank
    assert g.last_play.rank == "K"


def test_selection_validation():
    g = rigged({"a": ["KS", "KH", "KD", "KC", "2C"], "b": ["3S"]}, "a")
    with pytest.raises(GameError):
        g.play("a", [c.id for c in g.hands["a"]], "K")   # 5 cards
    with pytest.raises(GameError):
        g.play("a", ["KS0", "KS0"], "K")
    with pytest.raises(GameError):
        g.play("a", ["3S0"], "K")                          # b's card
    with pytest.raises(GameError):
        g.play("a", "KS0", "K")                            # not a list
    with pytest.raises(GameError):
        g.play("a", [], "K")
    with pytest.raises(GameError):
        g.play("b", ["3S0"], "3")                          # not b's turn
    assert len(g.hands["a"]) == 5                          # nothing was taken


# ------------------------------------------------------------------ challenges
def test_bluff_caught_liar_takes_pile_and_challenger_leads():
    g = rigged({"a": ["KS", "2C", "5D"], "b": ["KH", "3S", "4S"], "c": ["6S", "7S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.play("b", ids(g, "b", "KH", "3S"), "K")       # 3S is a lie
    g.challenge("c")
    assert g.phase == Phase.REVEAL
    assert g.reveal["wasBluff"] is True and g.reveal["takerId"] == "b"
    assert sorted(c["id"] for c in g.reveal["cards"]) == ["3S0", "KH0"]   # only the last batch
    g.resolve_reveal()
    assert len(g.hands["b"]) == 1 + 3                 # 4S + whole pile (KS, KH, 3S)
    assert g.phase == Phase.LEAD and g.current == "c" and g.active_rank is None
    assert g.pile == []


def test_truthful_play_challenger_takes_pile_truthful_leads():
    g = rigged({"a": ["KS", "2C"], "b": ["3S", "4S"], "c": ["6S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.challenge("b")
    assert g.reveal["wasBluff"] is False
    g.resolve_reveal()
    assert len(g.hands["b"]) == 3 and g.current == "a" and g.phase == Phase.LEAD


def test_joker_is_always_truthful():
    g = rigged({"a": [C("JK"), "KS", "2C"], "b": ["3S"]}, "a", jokers=True)
    g.play("a", ["JK0a", "KS0"], "K")
    g.challenge("b")
    assert g.reveal["wasBluff"] is False


def test_anyone_can_challenge_until_next_player_acts():
    g = rigged({"a": ["KS", "2C"], "b": ["3S", "4S"], "c": ["6S", "7S"]}, "a")
    g.play("a", ids(g, "a", "2C"), "K")
    g.close_challenge_window()
    assert g.current == "b"
    assert g.can_challenge("c")                       # not c's turn, still allowed
    g.pass_turn("b")                                  # b acting locks a's play
    assert not g.can_challenge("c")
    with pytest.raises(GameError):
        g.challenge("c")


def test_cannot_challenge_own_play_or_after_reveal_started():
    g = rigged({"a": ["KS", "2C"], "b": ["3S"], "c": ["6S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    with pytest.raises(GameError):
        g.challenge("a")
    g.challenge("b")
    with pytest.raises(GameError):                    # simultaneous second tap
        g.challenge("c")


# ------------------------------------------------------------------ passing & pile clear
def test_everyone_passes_pile_discarded_last_player_leads():
    g = rigged({"a": ["KS", "2C"], "b": ["3S", "4S"], "c": ["6S", "7S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.pass_turn("b")
    g.pass_turn("c")
    assert g.phase == Phase.LEAD and g.current == "a"
    assert g.discarded == 1 and g.pile == [] and g.active_rank is None
    assert g.cards_accounted() == g.total_cards


def test_passing_resets_when_someone_plays():
    g = rigged({"a": ["KS", "2C"], "b": ["3S", "4S"], "c": ["KH", "7S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.pass_turn("b")
    g.play("c", ids(g, "c", "KH"))
    g.close_challenge_window()
    assert g.current == "a"
    g.pass_turn("a")
    assert g.current == "b"                           # b passed earlier but may act again
    g.pass_turn("b")
    assert g.phase == Phase.LEAD and g.current == "c" and g.discarded == 2


def test_strict_pass_sits_out_rest_of_round_but_may_challenge():
    g = rigged({"a": ["KS", "2C"], "b": ["3S", "4S"], "c": ["KH", "7S"]}, "a", strict_pass=True)
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.pass_turn("b")
    g.play("c", ids(g, "c", "7S"))
    assert g.can_challenge("b")                       # passed, but can still call bluff
    g.close_challenge_window()
    assert g.current == "a"
    g.pass_turn("a")                                  # b is skipped: round over
    assert g.phase == Phase.LEAD and g.current == "c"


# ------------------------------------------------------------------ going out
def test_last_card_survives_when_next_player_passes():
    g = rigged({"a": ["KS"], "b": ["3S", "4S"], "c": ["6S", "7S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    assert g.finished == []                           # not out until the play locks
    g.close_challenge_window()
    g.pass_turn("b")
    assert g.finished == ["a"]
    assert g.current == "c"
    g.pass_turn("c")                                  # pile cleared; a is out so b leads
    assert g.phase == Phase.LEAD and g.current == "b"


def test_last_card_bluff_caught_player_is_back_in():
    g = rigged({"a": ["2C"], "b": ["3S", "4S"], "c": ["6S"]}, "a")
    g.play("a", ids(g, "a", "2C"), "K")
    g.challenge("c")
    g.resolve_reveal()
    assert g.finished == [] and len(g.hands["a"]) == 1
    assert g.current == "c" and g.phase == Phase.LEAD


def test_last_card_truthful_challenged_player_finishes_next_leads():
    g = rigged({"a": ["KS"], "b": ["3S", "4S"], "c": ["6S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.challenge("c")
    g.resolve_reveal()
    assert g.finished == ["a"] and len(g.hands["c"]) == 2
    assert g.current == "b" and g.phase == Phase.LEAD


def test_last_card_locked_by_next_play_in_three_player_game():
    g = rigged({"a": ["KS"], "b": ["KH", "4S"], "c": ["6S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.play("b", ids(g, "b", "KH"))
    assert g.finished == ["a"]
    assert g.phase == Phase.CHALLENGE and g.last_play.player_id == "b"


def test_two_players_last_card_ends_game_and_next_play_is_not_applied():
    g = rigged({"a": ["KS"], "b": ["KH", "4S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.play("b", ids(g, "b", "KH"))
    assert g.phase == Phase.GAME_OVER
    assert g.ranking == ["a", "b"] and g.loser == "b"
    assert len(g.hands["b"]) == 2


def test_play_for_ranks_continues_until_one_left():
    g = rigged({"a": ["KS"], "b": ["2S"], "c": ["6S", "7S"]}, "a")
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.pass_turn("b")                                  # a out (1st)
    g.pass_turn("c")                                  # round clears, b leads
    g.play("b", ids(g, "b", "2S"), "2")
    g.close_challenge_window()
    g.pass_turn("c")                                  # b out (2nd) -> only c left
    assert g.phase == Phase.GAME_OVER and g.ranking == ["a", "b", "c"] and g.loser == "c"


def test_stop_at_first_winner_option():
    g = rigged({"a": ["KS"], "b": ["2S"], "c": ["6S", "7S"]}, "a", play_for_ranks=False)
    g.play("a", ids(g, "a", "KS"), "K")
    g.close_challenge_window()
    g.pass_turn("b")
    assert g.phase == Phase.GAME_OVER and g.ranking[0] == "a" and g.loser == "c"


# ------------------------------------------------------------------ timers
def test_timeout_auto_leads_one_card_then_auto_passes():
    g = rigged({"a": ["KS", "KH", "2C"], "b": ["3S", "4S"]}, "a")
    g.timeout("a")
    assert g.last_play.count == 1 and g.last_play.rank == "K" and g.last_play.is_truthful()
    g.close_challenge_window()
    g.timeout("b")
    assert g.phase == Phase.LEAD and g.current == "a"   # 2 players: b's pass clears the pile
    assert g.timeout("b") is False                       # stale timer for the wrong player


# ------------------------------------------------------------------ anti-cheat view
def test_public_view_never_contains_hidden_cards():
    g = Game(["a", "b", "c"], GameOptions(), random.Random(5), first_player="a")
    lead = g.hands["a"][:2]
    g.play("a", [c.id for c in lead], "Q")
    for viewer in ("a", "b", "c"):
        blob = json.dumps(g.public_view(viewer))
        for pid, hand in g.hands.items():
            for card in hand:
                assert card.id not in blob
        for card in lead:                                  # face-down pile cards stay hidden too
            assert card.id not in blob


# ------------------------------------------------------------------ full bot games
def run_bot_game(seed: int) -> Game:
    rng = random.Random(seed)
    n = rng.randint(2, 8)
    pids = [f"p{i}" for i in range(n)]
    opts = GameOptions(decks=auto_deck_count(n), jokers=rng.random() < 0.3,
                       play_for_ranks=rng.random() < 0.8, strict_pass=rng.random() < 0.3)
    g = Game(pids, opts, random.Random(seed))
    brains = {p: BotBrain(p, random.Random(seed * 31 + i), "bot" if rng.random() < 0.85 else "autopilot")
              for i, p in enumerate(pids)}

    def feed():
        for ev in g.drain_events():
            for b in brains.values():
                b.observe(ev)

    feed()
    steps = 0
    while g.phase != Phase.GAME_OVER:
        steps += 1
        assert steps < 20000, f"seed {seed} did not terminate"
        assert g.cards_accounted() == g.total_cards
        if g.phase == Phase.CHALLENGE:
            order = pids[:]
            rng.shuffle(order)
            caller = next((p for p in order if g.can_challenge(p)
                           and brains[p].wants_challenge(g.public_view(p), g.hands[p])), None)
            g.challenge(caller) if caller else g.close_challenge_window()
        elif g.phase == Phase.REVEAL:
            g.resolve_reveal()
        else:
            p = g.current
            d = brains[p].choose_turn(g.public_view(p), g.hands[p])
            if d.action == "play":
                g.play(p, d.card_ids, d.rank)
            elif d.action == "pass":
                g.pass_turn(p)
            else:
                g.challenge(p)
        feed()
    assert sorted(g.ranking) == sorted(pids)
    assert g.cards_accounted() == g.total_cards
    return g


@pytest.mark.parametrize("seed", range(300))
def test_random_bot_games_terminate_and_conserve_cards(seed):
    run_bot_game(seed)
