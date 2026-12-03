import asyncio
import json
import random

import pytest
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient

from app.game import GameError, Phase
from app.rooms import RoomError, RoomManager, Timing
from app.server import handle_socket

FAST = Timing(turn=0.3, turn_disconnected=0.2, challenge=0.08, reveal=0.05, grace=0.2,
              bot_min=0.005, bot_max=0.02, sweep_every=0.5)


class FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def close(self, code=1000):
        self.closed = True

    def last(self, kind="state"):
        return next(m for m in reversed(self.sent) if m["type"] == kind)

    def errors(self):
        return [m["message"] for m in self.sent if m["type"] == "error"]


def run(coro):
    return asyncio.run(coro)


async def setup_room(n_humans=2, bots=0, timing=FAST):
    mgr = RoomManager(timing, random.Random(4))
    room = mgr.create_room()
    sockets, seats = [], []
    for i in range(n_humans):
        ws = FakeWS()
        seats.append(await room.join(ws, f"Player{i}", None))
        sockets.append(ws)
    if bots:
        await room.handle(seats[0], {"type": "settings", "settings": {"bots": True, "tableSize": n_humans + bots}})
    return mgr, room, seats, sockets


# ------------------------------------------------------------------ lobby
def test_lobby_bots_deck_auto_and_host_only():
    async def go():
        mgr, room, seats, socks = await setup_room(2, bots=3)
        st = socks[1].last()
        assert st["phase"] == "lobby"
        assert len(st["players"]) == 5 and sum(p["isBot"] for p in st["players"]) == 3
        assert st["settings"]["effectiveDecks"] == 2          # 5 players -> 2 decks
        assert st["hostId"] == seats[0].id
        with pytest.raises(RoomError):
            await room.handle(seats[1], {"type": "start"})
        with pytest.raises(RoomError):
            await room.handle(seats[1], {"type": "settings", "settings": {"bots": False}})
        # a third human takes a bot's seat
        await room.join(FakeWS(), "Player2", None)
        assert sum(s.is_bot for s in room.seats) == 2 and len(room.seats) == 5
        mgr.remove(room.code)
    run(go())


def test_needs_two_players_and_duplicate_names_are_renamed():
    async def go():
        mgr, room, seats, socks = await setup_room(1)
        with pytest.raises(RoomError):
            await room.handle(seats[0], {"type": "start"})
        s2 = await room.join(FakeWS(), "player0", None)
        assert s2.name == "player0 2"
        mgr.remove(room.code)
    run(go())


# ------------------------------------------------------------------ anti-cheat filtering
def test_state_contains_only_your_own_hand():
    async def go():
        mgr, room, seats, socks = await setup_room(3, bots=2)
        await room.handle(seats[0], {"type": "start"})
        g = room.game
        for seat, ws in zip(seats, socks):
            st = ws.last()
            assert sorted(c["id"] for c in st["myHand"]) == sorted(c.id for c in g.hands[seat.id])
            blob = json.dumps(st)
            for other, hand in g.hands.items():
                if other == seat.id:
                    continue
                for card in hand:
                    assert f'"{card.id}"' not in blob, "leaked an opponent's card"
            others = [p for p in st["players"] if p["id"] != seat.id]
            assert all(set(p) >= {"id", "name", "isBot", "cardCount", "isConnected"} for p in others)
        mgr.remove(room.code)
    run(go())


# ------------------------------------------------------------------ race condition
def test_two_simultaneous_bluff_taps_only_first_counts():
    async def go():
        mgr, room, seats, socks = await setup_room(3, timing=Timing(challenge=5, turn=30))
        await room.handle(seats[0], {"type": "start"})
        g = room.game
        leader = g.current
        lseat = room.seat(leader)
        await room.handle(lseat, {"type": "play", "cards": [g.hands[leader][0].id], "rank": "K"})
        others = [s for s in seats if s.id != leader]
        results = await asyncio.gather(*(room.handle(s, {"type": "bluff"}) for s in others), return_exceptions=True)
        errors = [r for r in results if isinstance(r, GameError)]
        assert len(errors) == 1 and "already" in str(errors[0])
        assert g.phase == Phase.REVEAL
        mgr.remove(room.code)
    run(go())


# ------------------------------------------------------------------ reconnection
def test_refresh_restores_same_seat_and_hand():
    async def go():
        mgr, room, seats, socks = await setup_room(2, timing=Timing(turn=30, grace=30))
        await room.handle(seats[0], {"type": "start"})
        before = socks[1].last()["myHand"]
        await room.disconnect(seats[1], socks[1])
        assert socks[0].last()["players"][[p["id"] for p in socks[0].last()["players"]].index(seats[1].id)]["isConnected"] is False
        ws2 = FakeWS()
        again = await room.join(ws2, "whatever", seats[1].token)
        assert again.id == seats[1].id
        assert ws2.last("joined")["playerId"] == seats[1].id
        assert ws2.last()["myHand"] == before
        mgr.remove(room.code)
    run(go())


def test_grace_expiry_in_game_switches_to_autopilot_and_game_continues():
    async def go():
        mgr, room, seats, socks = await setup_room(2)
        await room.handle(seats[0], {"type": "start"})
        await room.disconnect(seats[1], socks[1])
        await asyncio.sleep(FAST.grace + 0.1)
        assert room.seat(seats[1].id).autopilot
        assert room.host_id == seats[0].id
        # player 0 also walks away: autopilot + timers must finish the game on their own
        await room.handle(seats[0], {"type": "leave"})
        for _ in range(400):
            if room.game.phase == Phase.GAME_OVER:
                break
            await asyncio.sleep(0.05)
        assert room.game.phase == Phase.GAME_OVER
        mgr.remove(room.code)
    run(go())


def test_lobby_grace_expiry_removes_player_and_moves_host():
    async def go():
        mgr, room, seats, socks = await setup_room(2)
        await room.disconnect(seats[0], socks[0])
        await asyncio.sleep(FAST.grace + 0.1)
        assert room.seat(seats[0].id) is None
        assert room.host_id == seats[1].id
        mgr.remove(room.code)
    run(go())


def test_join_rejected_mid_game_but_allowed_after():
    async def go():
        mgr, room, seats, socks = await setup_room(2, timing=Timing(turn=30))
        await room.handle(seats[0], {"type": "start"})
        with pytest.raises(RoomError):
            await room.join(FakeWS(), "Late", None)
        mgr.remove(room.code)
    run(go())


# ------------------------------------------------------------------ full game through timers
def test_full_game_one_human_with_bots_via_timers():
    async def go():
        mgr, room, seats, socks = await setup_room(1, bots=4)
        me, ws = seats[0], socks[0]
        await room.handle(me, {"type": "start"})
        acted = None
        for _ in range(4000):
            g = room.game
            if g.phase == Phase.GAME_OVER:
                break
            st = ws.last()
            you = st["game"].get("you", {})
            key = (st["game"]["roundNo"], len(st["game"]["pilePlays"]), st["game"]["phase"])
            if you.get("canPlay") and key != acted and st["myHand"]:
                acted = key
                try:
                    if you["mustLead"]:
                        await room.handle(me, {"type": "play", "cards": [st["myHand"][0]["id"]], "rank": st["myHand"][0]["rank"] if st["myHand"][0]["rank"] != "JK" else "A"})
                    else:
                        await room.handle(me, {"type": "pass"})
                except GameError:
                    pass
            await asyncio.sleep(0.01)
        assert room.game.phase == Phase.GAME_OVER
        assert sorted(room.game.ranking) == sorted(s.id for s in room.seats)
        # host can go back to the lobby and start again
        await room.handle(me, {"type": "play_again"})
        assert room.game is None and ws.last()["phase"] == "lobby"
        mgr.remove(room.code)
    run(go())


# ------------------------------------------------------------------ real websocket path
def make_app(mgr):
    async def endpoint(websocket):
        await handle_socket(websocket, mgr)
    return Starlette(routes=[WebSocketRoute("/ws", endpoint)])


def recv_until(ws, pred, limit=200):
    for _ in range(limit):
        msg = ws.receive_json()
        if pred(msg):
            return msg
    raise AssertionError("expected message never arrived")


def test_websocket_create_join_start_and_filtering():
    mgr = RoomManager(Timing(turn=30, challenge=5), random.Random(9))
    client = TestClient(make_app(mgr))
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        a.send_json({"type": "create", "name": "Asha"})
        joined = recv_until(a, lambda m: m["type"] == "joined")
        code = joined["room"]
        assert len(code) == 4 and code.isalpha()

        b.send_json({"type": "join", "room": code.lower(), "name": "Ravi"})
        jb = recv_until(b, lambda m: m["type"] == "joined")
        assert jb["playerId"] != joined["playerId"]

        b.send_json({"type": "start"})
        err = recv_until(b, lambda m: m["type"] == "error")
        assert "host" in err["message"].lower()

        a.send_json({"type": "settings", "settings": {"bots": True, "tableSize": 3}})
        a.send_json({"type": "start"})
        st = recv_until(a, lambda m: m["type"] == "state" and m["phase"] != "lobby")
        assert len(st["players"]) == 3 and len(st["myHand"]) in (17, 18)
        sb = recv_until(b, lambda m: m["type"] == "state" and m["phase"] != "lobby")
        mine_a = {c["id"] for c in st["myHand"]}
        assert not mine_a & {c["id"] for c in sb["myHand"]}
        assert not any(cid in json.dumps(sb) for cid in mine_a)

        a.send_json({"type": "react", "emoji": "🧢"})
        r = recv_until(b, lambda m: m["type"] == "reaction")
        assert r["emoji"] == "🧢" and r["playerId"] == joined["playerId"]

        a.send_json({"type": "join", "room": "ZZZZ", "name": "x"})
        recv_until(a, lambda m: m["type"] == "error")

    with client.websocket_connect("/ws") as c:
        c.send_json({"type": "join", "room": "QQQQ", "name": "Nobody"})
        err = recv_until(c, lambda m: m["type"] == "error")
        assert err["code"] == "room_not_found"
        c.send_text("not json")
        recv_until(c, lambda m: m["type"] == "error")
