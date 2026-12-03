"""Rooms, seats, timers and per-player state filtering.

Every room keeps its whole game in server memory and serialises all changes
through one `asyncio.Lock`. That lock is what makes two simultaneous BLUFF!
taps safe: the first one processed flips the game into REVEAL, the second one
gets "Someone already called BLUFF!".

Timers never mutate state directly. Each one remembers the room's `seq` at the
moment it was scheduled; any state change bumps `seq`, so stale timers do nothing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .bot_engine import BOT_NAMES, BotBrain
from .cards import auto_deck_count
from .game import Game, GameError, GameOptions, Phase

log = logging.getLogger("bluff")

ROOM_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ"   # no I / O: easy to read out loud
MAX_SEATS = 8
REACTIONS = ("😂", "👀", "🔥", "🧢", "😬", "👏")
NAME_MAX = 14


class RoomError(Exception):
    """A request that can't be honoured. Message is shown to the player."""


@dataclass
class Timing:
    turn: float = 20.0               # human turn timer
    turn_disconnected: float = 8.0   # turn timer while a player is in their reconnect grace period
    challenge: float = 4.0           # bluff window after every play
    reveal: float = 3.0              # how long the challenged cards stay face up
    grace: float = 60.0              # seat kept for a dropped player
    bot_min: float = 0.9
    bot_max: float = 2.2
    room_idle: float = 15 * 60       # delete rooms with nobody connected after this long
    sweep_every: float = 60.0


@dataclass
class Seat:
    id: str
    name: str
    is_bot: bool = False
    token: str = ""
    ws: Any = None
    connected: bool = False
    autopilot: bool = False          # a dropped human whose seat is being played safely by the server
    brain: Optional[BotBrain] = None
    disconnect_gen: int = 0
    last_react: float = 0.0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def clean_name(raw: Any) -> str:
    name = " ".join(str(raw or "").split())[:NAME_MAX]
    if not name:
        raise RoomError("Please enter a nickname.")
    return name


class Room:
    def __init__(self, code: str, manager: "RoomManager") -> None:
        self.code = code
        self.manager = manager
        self.timing: Timing = manager.timing
        self.rng: random.Random = manager.rng
        self.seats: list[Seat] = []
        self.host_id: Optional[str] = None
        self.settings = {
            "bots": False,          # fill empty seats with AI bots
            "tableSize": 4,         # seats to fill when bots are on
            "decks": "auto",        # "auto" | 1 | 2
            "jokers": False,
            "playForRanks": True,   # keep playing until one player is left
            "strictPass": False,
        }
        self.game: Optional[Game] = None
        self.lock = asyncio.Lock()
        self.seq = 0
        self.deadline: Optional[float] = None
        self.deadline_total: float = 0.0
        self.log: deque[str] = deque(maxlen=40)
        self.tasks: set[asyncio.Task] = set()
        self.last_activity = time.monotonic()
        self.closed = False
        self.last_loser: Optional[str] = None

    # ------------------------------------------------------------ helpers
    def seat(self, pid: Optional[str]) -> Optional[Seat]:
        return next((s for s in self.seats if s.id == pid), None)

    def humans(self) -> list[Seat]:
        return [s for s in self.seats if not s.is_bot]

    def name_of(self, pid: Optional[str]) -> str:
        s = self.seat(pid)
        return s.name if s else "?"

    def _unique_name(self, name: str) -> str:
        taken = {s.name.lower() for s in self.seats}
        if name.lower() not in taken:
            return name
        for i in range(2, 20):
            cand = f"{name[:NAME_MAX - 3]} {i}"
            if cand.lower() not in taken:
                return cand
        return f"{name[:8]}{secrets.randbelow(999)}"

    def connected_humans(self) -> list[Seat]:
        return [s for s in self.humans() if s.connected]

    def _spawn(self, coro: Awaitable) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def _later(self, delay: float, fn: Callable[[], Awaitable[None]]) -> None:
        """Run `fn` under the room lock after `delay`, unless the state changed first."""
        seq = self.seq

        async def runner() -> None:
            await asyncio.sleep(delay)
            async with self.lock:
                if self.closed or self.seq != seq:
                    return
                try:
                    await fn()
                except GameError as e:   # should not happen; never let a timer kill the room
                    log.warning("timer action rejected in %s: %s", self.code, e)

        self._spawn(runner())

    def close(self) -> None:
        self.closed = True
        for t in list(self.tasks):
            t.cancel()

    # ------------------------------------------------------------ messaging
    async def send(self, seat: Seat, msg: dict) -> None:
        ws = seat.ws
        if ws is None:
            return
        text = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        try:
            async with seat.send_lock:
                await asyncio.wait_for(ws.send_text(text), timeout=5)
        except Exception:   # dead socket: the receive loop will notice and disconnect
            pass

    async def broadcast_state(self, events: Optional[list[dict]] = None) -> None:
        await asyncio.gather(*(self.send(s, self.state_for(s, events or [])) for s in self.seats if s.ws))

    async def broadcast(self, msg: dict) -> None:
        await asyncio.gather(*(self.send(s, msg) for s in self.seats if s.ws))

    def state_for(self, seat: Seat, events: list[dict]) -> dict:
        """Per-player payload. Only `seat`'s own hand is ever included."""
        g = self.game
        order = list(g.order) if g else []
        ordered = [self.seat(pid) for pid in order if self.seat(pid)] + [s for s in self.seats if s.id not in order]
        players = []
        for s in ordered:
            p = {
                "id": s.id,
                "name": s.name,
                "isBot": s.is_bot,
                "isHost": s.id == self.host_id,
                "isConnected": s.is_bot or s.connected,
                "isAutopilot": s.autopilot,
                "inGame": bool(g and s.id in g.hands),
                "cardCount": len(g.hands[s.id]) if g and s.id in g.hands else None,
                "place": (g.finished.index(s.id) + 1) if g and s.id in g.finished else None,
            }
            players.append(p)
        humans = len(self.humans())
        seats_now = len(self.seats)
        state = {
            "type": "state",
            "room": self.code,
            "you": seat.id,
            "hostId": self.host_id,
            "phase": g.phase.value if g else "lobby",
            "settings": {
                **self.settings,
                "effectiveDecks": self._deck_count(seats_now),
                "humans": humans,
                "maxSeats": MAX_SEATS,
            },
            "players": players,
            "log": list(self.log)[-30:],
            "events": events,
            "reactions": list(REACTIONS),
            "myHand": g.hand_of(seat.id) if g else [],
            "game": None,
        }
        if g:
            view = g.public_view(seat.id)
            if self.deadline is not None:
                remaining = max(0.0, self.deadline - asyncio.get_running_loop().time())
                view["remainingMs"] = int(remaining * 1000)
                view["totalMs"] = int(self.deadline_total * 1000)
            state["game"] = view
        return state

    # ------------------------------------------------------------ change pipeline
    async def _after_change(self) -> None:
        """Call after every state change (inside the lock)."""
        self.seq += 1
        self.last_activity = time.monotonic()
        events = self.game.drain_events() if self.game else []
        self._digest(events)
        self._schedule_phase()
        await self.broadcast_state(events)

    def _digest(self, events: list[dict]) -> None:
        for ev in events:
            for s in self.seats:
                if s.brain:
                    s.brain.observe(ev)
            line = self._describe(ev)
            if line:
                self.log.append(line)
            if ev["kind"] == "game_over":
                self.last_loser = ev.get("loser")

    def _describe(self, ev: dict) -> Optional[str]:
        n = self.name_of
        k = ev["kind"]
        if k == "play":
            auto = " (time ran out)" if ev.get("auto") else ""
            verb = "leads" if ev["lead"] else "plays"
            return f"{n(ev['player'])} {verb} {ev['count']} × {ev['rank']}{auto}"
        if k == "pass":
            return f"{n(ev['player'])} {'timed out, pass' if ev.get('auto') else 'passes'}"
        if k == "challenge":
            return f"{n(ev['challenger'])} calls BLUFF on {n(ev['target'])}!"
        if k == "reveal_result":
            if ev["bluff"]:
                return f"Caught! {n(ev['taker'])} picks up {ev['picked_up']} cards"
            return f"It was true! {n(ev['taker'])} picks up {ev['picked_up']} cards"
        if k == "round_clear":
            return f"Everyone passed: {ev['discarded']} cards discarded. {n(ev['leader'])} leads"
        if k == "finished":
            return f"{n(ev['player'])} is out! Place #{ev['place']}"
        if k == "game_over":
            return f"Game over. {n(ev['loser'])} is left holding the cards 🧢" if ev.get("loser") else "Game over"
        return None

    def _set_deadline(self, secs: float) -> None:
        self.deadline = asyncio.get_running_loop().time() + secs
        self.deadline_total = secs

    def _schedule_phase(self) -> None:
        g = self.game
        self.deadline = None
        if g is None:
            return
        t = self.timing
        if g.phase in (Phase.LEAD, Phase.TURN):
            seat = self.seat(g.current)
            secs = t.turn if (seat.is_bot or seat.connected or seat.autopilot) else t.turn_disconnected
            self._set_deadline(secs)
            self._later(secs, self._on_turn_timeout)
            if seat.is_bot or seat.autopilot:
                self._later(self.rng.uniform(t.bot_min, t.bot_max), self._bot_turn)
        elif g.phase == Phase.CHALLENGE:
            self._set_deadline(t.challenge)
            self._later(t.challenge, self._on_window_close)
            for s in self.seats:
                if s.is_bot and g.can_challenge(s.id):
                    delay = self.rng.uniform(min(0.6, t.challenge * 0.2), t.challenge * 0.85)
                    self._later(delay, lambda pid=s.id: self._bot_challenge(pid))
        elif g.phase == Phase.REVEAL:
            self._set_deadline(t.reveal)
            self._later(t.reveal, self._on_reveal_done)

    # ------------------------------------------------------------ timer callbacks
    async def _on_turn_timeout(self) -> None:
        if self.game.timeout(self.game.current):
            await self._after_change()

    async def _on_window_close(self) -> None:
        if self.game.close_challenge_window():
            await self._after_change()

    async def _on_reveal_done(self) -> None:
        if self.game.resolve_reveal():
            await self._after_change()

    async def _bot_turn(self) -> None:
        g = self.game
        pid = g.current
        seat = self.seat(pid)
        if not seat or not (seat.is_bot or seat.autopilot) or not seat.brain:
            return
        d = seat.brain.choose_turn(g.public_view(pid), g.hands[pid])
        try:
            if d.action == "play":
                g.play(pid, d.card_ids, d.rank)
            elif d.action == "challenge":
                g.challenge(pid)
            else:
                g.pass_turn(pid)
        except GameError:
            g.timeout(pid)
        await self._after_change()

    async def _bot_challenge(self, pid: str) -> None:
        g = self.game
        seat = self.seat(pid)
        if seat and seat.brain and g.can_challenge(pid) and seat.brain.wants_challenge(g.public_view(pid), g.hands[pid]):
            g.challenge(pid)
            await self._after_change()

    # ------------------------------------------------------------ lobby
    def _deck_count(self, players: int) -> int:
        d = self.settings["decks"]
        return d if d in (1, 2) else auto_deck_count(max(players, 2))

    def _sync_bots(self) -> None:
        humans = self.humans()
        size = min(MAX_SEATS, max(int(self.settings["tableSize"]), len(humans), 2))
        self.settings["tableSize"] = size
        want = size - len(humans) if self.settings["bots"] else 0
        bots = [s for s in self.seats if s.is_bot]
        while len(bots) > want:
            self.seats.remove(bots.pop())
        used = {s.name for s in self.seats}
        names = [nm for nm in BOT_NAMES if nm not in used]
        self.rng.shuffle(names)
        while len(bots) < want:
            nm = names.pop() if names else f"Bot {len(bots) + 1}"
            bot = Seat(id=f"b_{secrets.token_hex(3)}", name=nm, is_bot=True, connected=True)
            self.seats.append(bot)
            bots.append(bot)

    def _ensure_host(self) -> None:
        host = self.seat(self.host_id)
        if host and not host.is_bot and (host.connected or not self.connected_humans()):
            return
        live = self.connected_humans() or self.humans()
        self.host_id = live[0].id if live else None

    def _game_running(self) -> bool:
        return self.game is not None and self.game.phase != Phase.GAME_OVER

    # ------------------------------------------------------------ public API
    async def join(self, ws: Any, name: Any, token: Optional[str]) -> Seat:
        async with self.lock:
            if self.closed:
                raise RoomError("That room has closed.")
            seat = next((s for s in self.humans() if token and s.token == token), None)
            if seat:                                         # reconnect: restore the same seat & hand
                old = seat.ws
                seat.ws, seat.connected = ws, True
                seat.disconnect_gen += 1
                if seat.autopilot:
                    seat.autopilot, seat.brain = False, None
                if old is not None and old is not ws:
                    self._spawn(self._close_quietly(old))
                self.log.append(f"{seat.name} is back")
                if self.seat(self.host_id) is None:
                    self._ensure_host()
                await self.send(seat, {"type": "joined", "room": self.code, "playerId": seat.id, "token": seat.token})
                await self.broadcast_state()
                return seat

            if self._game_running():
                raise RoomError("A game is in progress in this room. Wait for it to finish, or ask the host for a new room.")
            if len(self.humans()) >= MAX_SEATS:
                raise RoomError("This room is full (8 players).")
            seat = Seat(
                id=f"p_{secrets.token_hex(4)}",
                name=self._unique_name(clean_name(name)),
                token=secrets.token_urlsafe(18),
                ws=ws,
                connected=True,
            )
            self.seats.insert(len(self.humans()), seat)   # humans first, bots after
            if self.host_id is None:
                self.host_id = seat.id
            if self.game is None:
                self._sync_bots()
            self.log.append(f"{seat.name} joined")
            await self.send(seat, {"type": "joined", "room": self.code, "playerId": seat.id, "token": seat.token})
            await self._after_change()
            return seat

    @staticmethod
    async def _close_quietly(ws: Any) -> None:
        try:
            await ws.close(code=4000)
        except Exception:
            pass

    async def disconnect(self, seat: Seat, ws: Any) -> None:
        async with self.lock:
            if seat.ws is not ws:          # already replaced by a newer connection
                return
            seat.ws, seat.connected = None, False
            seat.disconnect_gen += 1
            gen = seat.disconnect_gen
            if not self.closed:
                self.log.append(f"{seat.name} lost connection")
                await self.broadcast_state()
        self._spawn(self._grace_expiry(seat.id, gen))

    async def _grace_expiry(self, pid: str, gen: int) -> None:
        await asyncio.sleep(self.timing.grace)
        async with self.lock:
            seat = self.seat(pid)
            if self.closed or not seat or seat.connected or seat.disconnect_gen != gen:
                return
            await self._drop(seat, reason="left the table")

    async def _drop(self, seat: Seat, reason: str) -> None:
        """A human is gone for good (grace expired or they pressed Leave)."""
        if self._game_running():
            seat.autopilot = True
            seat.brain = BotBrain(seat.id, random.Random(self.rng.random()), style="autopilot")
            self.log.append(f"{seat.name} {reason}; autopilot is playing their cards")
            self._ensure_host()
            g = self.game
            if g.current == seat.id and g.phase in (Phase.LEAD, Phase.TURN):
                self._later(self.rng.uniform(self.timing.bot_min, self.timing.bot_max), self._bot_turn)
            await self.broadcast_state()
            return
        if seat in self.seats:
            self.seats.remove(seat)
        self.log.append(f"{seat.name} {reason}")
        if not self.humans():
            self.manager.remove(self.code)
            return
        self._ensure_host()
        if self.game is None:
            self._sync_bots()
        await self._after_change()

    async def handle(self, seat: Seat, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "react":
            await self._react(seat, msg.get("emoji"))
            return
        async with self.lock:
            if self.closed:
                raise RoomError("That room has closed.")
            if kind in ("play", "pass", "bluff"):
                if not self._game_running():
                    raise RoomError("The game isn't running.")
                g = self.game
                if seat.id not in g.hands:
                    raise RoomError("You're watching this game. You'll be dealt in next time.")
                if kind == "play":
                    g.play(seat.id, msg.get("cards"), msg.get("rank"))
                elif kind == "pass":
                    g.pass_turn(seat.id)
                else:
                    g.challenge(seat.id)
                await self._after_change()
            elif kind == "settings":
                self._require_host(seat)
                if self.game is not None:
                    raise RoomError("Settings can only change in the lobby.")
                self._apply_settings(msg.get("settings") or {})
                self._sync_bots()
                await self._after_change()
            elif kind == "start":
                self._require_host(seat)
                await self._start()
            elif kind == "play_again":
                self._require_host(seat)
                if self.game is None or self.game.phase != Phase.GAME_OVER:
                    raise RoomError("The game is still running.")
                for s in [s for s in self.humans() if not s.connected]:
                    self.seats.remove(s)
                for s in self.seats:
                    s.autopilot, s.brain = False, None
                self.game = None
                self._ensure_host()
                self._sync_bots()
                self.log.append("Back to the lobby")
                await self._after_change()
            elif kind == "leave":
                seat.ws, seat.connected = None, False
                seat.disconnect_gen += 1
                await self._drop(seat, reason="left the table")
            else:
                raise RoomError("Unknown action.")

    def _require_host(self, seat: Seat) -> None:
        if seat.id != self.host_id:
            raise RoomError("Only the host can do that.")

    def _apply_settings(self, s: dict) -> None:
        cur = self.settings
        if "bots" in s:
            cur["bots"] = bool(s["bots"])
        if "tableSize" in s:
            try:
                cur["tableSize"] = max(2, min(MAX_SEATS, int(s["tableSize"])))
            except (TypeError, ValueError):
                pass
        if "decks" in s and s["decks"] in ("auto", 1, 2):
            cur["decks"] = s["decks"]
        for key in ("jokers", "playForRanks", "strictPass"):
            if key in s:
                cur[key] = bool(s[key])

    async def _start(self) -> None:
        if self._game_running():
            raise RoomError("The game has already started.")
        if self.game is not None:            # starting straight from the results screen
            for s in [s for s in self.humans() if not s.connected]:
                self.seats.remove(s)
            self.game = None
            self._sync_bots()
        if len(self.seats) < 2:
            raise RoomError("You need at least 2 players. Share the code, or turn on bots.")
        opts = GameOptions(
            decks=self._deck_count(len(self.seats)),
            jokers=self.settings["jokers"],
            play_for_ranks=self.settings["playForRanks"],
            strict_pass=self.settings["strictPass"],
        )
        order = [s.id for s in self.seats]
        # The previous loser starts the next game (like dealing the next hand); otherwise random.
        first = self.last_loser if self.last_loser in order else None
        for s in self.seats:
            s.autopilot = False
            s.brain = BotBrain(s.id, random.Random(self.rng.random()), "bot") if s.is_bot else None
        self.game = Game(order, opts, random.Random(self.rng.random()), first_player=first)
        decks = "2 decks (104 cards)" if opts.decks == 2 else "1 deck (52 cards)"
        jok = " + jokers" if opts.jokers else ""
        self.log.append(f"New game: {len(order)} players, {decks}{jok}")
        await self._after_change()

    async def _react(self, seat: Seat, emoji: Any) -> None:
        if emoji not in REACTIONS:
            return
        now = time.monotonic()
        if now - seat.last_react < 0.8:
            return
        seat.last_react = now
        await self.broadcast({"type": "reaction", "playerId": seat.id, "emoji": emoji})


class RoomManager:
    def __init__(self, timing: Optional[Timing] = None, rng: Optional[random.Random] = None) -> None:
        self.timing = timing or Timing()
        self.rng = rng or random.Random()
        self.rooms: dict[str, Room] = {}
        self._sweeper: Optional[asyncio.Task] = None

    def _new_code(self) -> str:
        for _ in range(1000):
            code = "".join(secrets.choice(ROOM_ALPHABET) for _ in range(4))
            if code not in self.rooms:
                return code
        raise RoomError("Server is busy, try again.")

    def create_room(self) -> Room:
        room = Room(self._new_code(), self)
        self.rooms[room.code] = room
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.ensure_future(self._sweep())
        return room

    def get(self, code: Any) -> Optional[Room]:
        if not isinstance(code, str):
            return None
        return self.rooms.get(code.strip().upper())

    def remove(self, code: str) -> None:
        room = self.rooms.pop(code, None)
        if room:
            room.close()

    async def _sweep(self) -> None:
        while self.rooms:
            await asyncio.sleep(self.timing.sweep_every)
            now = time.monotonic()
            for code, room in list(self.rooms.items()):
                if not room.connected_humans() and now - room.last_activity > self.timing.room_idle:
                    self.remove(code)
