"""WebSocket protocol handler, independent of the web framework.

FastAPI's `WebSocket` *is* Starlette's, so `handle_socket` is mounted by
`main.py` (FastAPI) and by the tests (plain Starlette) unchanged.

Client -> server messages (JSON):
  {"type": "create", "name": "Asha"}
  {"type": "join", "room": "KQXT", "name": "Ravi", "token": "<from localStorage, optional>"}
  {"type": "settings", "settings": {"bots": true, "tableSize": 5, "decks": "auto"|1|2,
                                    "jokers": false, "playForRanks": true, "strictPass": false}}
  {"type": "start"} | {"type": "play_again"} | {"type": "leave"}
  {"type": "play", "cards": ["KS0", "KH0"], "rank": "K"}   # rank only matters when leading
  {"type": "pass"} | {"type": "bluff"}
  {"type": "react", "emoji": "🧢"} | {"type": "ping"}

Server -> client:
  {"type": "joined", "room", "playerId", "token"}
  {"type": "state", ...}        personalised: your own hand only (see Room.state_for)
  {"type": "reaction", "playerId", "emoji"}
  {"type": "error", "message"} | {"type": "pong"}
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from starlette.websockets import WebSocket, WebSocketDisconnect

from .game import GameError
from .rooms import Room, RoomError, RoomManager, Seat

log = logging.getLogger("bluff")
MAX_MESSAGE = 4096


async def handle_socket(ws: WebSocket, manager: RoomManager) -> None:
    await ws.accept()
    room: Optional[Room] = None
    seat: Optional[Seat] = None

    async def error(message: str, code: str = "error") -> None:
        if room and seat:
            await room.send(seat, {"type": "error", "message": message, "code": code})
        else:
            try:
                await ws.send_text(json.dumps({"type": "error", "message": message, "code": code}))
            except Exception:
                pass

    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > MAX_MESSAGE:
                continue
            try:
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    raise ValueError
            except ValueError:
                await error("Bad message.")
                continue
            kind = msg.get("type")
            if kind == "ping":
                if room and seat:
                    await room.send(seat, {"type": "pong"})
                else:
                    await ws.send_text('{"type":"pong"}')
                continue
            try:
                if seat is None:
                    if kind == "create":
                        new_room = manager.create_room()
                        try:
                            seat = await new_room.join(ws, msg.get("name"), None)
                        except RoomError:
                            manager.remove(new_room.code)
                            raise
                        room = new_room
                    elif kind == "join":
                        target = manager.get(msg.get("room"))
                        if target is None:
                            await error("Room not found. Check the code, or the room may have closed.", "room_not_found")
                            continue
                        seat = await target.join(ws, msg.get("name"), msg.get("token"))
                        room = target
                    else:
                        await error("Join or create a room first.", "not_joined")
                else:
                    if kind in ("create", "join"):
                        await error("You're already in a room. Leave it first.")
                        continue
                    await room.handle(seat, msg)
                    if kind == "leave":
                        room, seat = None, None
            except (GameError, RoomError) as e:
                await error(str(e))
    except WebSocketDisconnect:
        pass
    except Exception:  # pragma: no cover - log and drop the socket
        log.exception("websocket handler crashed")
    finally:
        if room is not None and seat is not None:
            await room.disconnect(seat, ws)
