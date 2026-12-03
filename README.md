# Bluff Check 🃏

Real-time online multiplayer **Bluff** (also called Cheat or I Doubt It), the Indian card game, for 2–8 friends on their phones. One person creates a room, shares the 4-letter code or a WhatsApp link, and everyone plays in the browser. Bots can fill empty seats.

- **Backend:** Python 3.10+, FastAPI and WebSockets. The server holds all game state and is the only authority.
- **Frontend:** plain HTML/CSS/JS, mobile-first, no build step.
- **Rules and every edge case:** see [RULES.md](RULES.md).

## Run it on your computer

```bash
cd backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000. To try a multiplayer game alone, open a second browser window (or an incognito one), join with the code, or turn on bots.

To play with phones on the same Wi-Fi, run `uvicorn app.main:app --host 0.0.0.0 --port 8000` and open `http://<your-computer-ip>:8000` on each phone.

### Tests

```bash
cd backend
pip install -r requirements-dev.txt
pytest -q
```

There are 330+ tests: every rule and edge case, 300 complete bot-vs-bot games (cards are counted at every step), the room lock under simultaneous BLUFF taps, reconnect/grace/autopilot, and a real WebSocket session that checks no opponent card ever reaches another client.

## Deploy so friends can open a link

The server keeps rooms in memory, so it needs a **persistent process** (not serverless) and **exactly one worker**.

### Render (free, simplest)
1. Push this folder to a GitHub repo.
2. On Render choose **New → Blueprint**, pick the repo, and it will read `render.yaml`. Or create a Web Service by hand: root directory `backend`, build `pip install -r requirements.txt`, start `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`.
3. Share `https://<your-app>.onrender.com`. The same server serves the game page and the WebSocket.

The free tier sleeps after about 15 minutes with no traffic. The first visit after that takes 30–60 seconds to wake up, and any rooms that were open are lost. Fine for a game night. A paid instance stays awake.

### Railway / Fly.io
Both use the included `Dockerfile`:
- **Railway:** New project → Deploy from GitHub repo. Railway sets `$PORT`.
- **Fly.io:** `fly launch` (keep the Dockerfile), then `fly deploy`. Keep a single machine (`fly scale count 1`).

### Frontend on Vercel / Cloudflare Pages (optional)
If you'd rather host the page separately:
1. Deploy the `frontend/` folder as a static site.
2. In `frontend/config.js` set `wsUrl: "wss://<your-backend-host>/ws"`.
3. Optionally limit who can call the API with `ALLOWED_ORIGINS=https://your-site.vercel.app` on the backend. WebSockets themselves aren't restricted by CORS.

## How it fits together

```
backend/app/
  cards.py       deck building (1 or 2 decks, optional jokers), deck auto-scaling
  game.py        the rules engine: pure Python, no I/O, fully unit-tested
  bot_engine.py  optional AI players (card counting + probability), only used when bots are on
  rooms.py       rooms, seats, tokens, per-room asyncio.Lock, server timers, per-player state filtering
  server.py      WebSocket protocol (JSON messages)
  main.py        FastAPI app: /ws, /health, and serves ../frontend
frontend/
  index.html  styles.css  app.js  config.js
```

### Anti-cheat
- Shuffling, dealing, the pile, timers and bluff checks all happen on the server.
- `Room.state_for(player)` builds a separate payload for each player: their own `myHand`, plus only public metadata for everyone else (`id, name, isBot, cardCount, isConnected`). Face-down pile cards are never sent. After a challenge, only the challenged batch is revealed.
- Every move is checked on the server (your turn? cards really yours? 1–4 cards? rank fixed for the round?).

### Timers
After every play, a 4 s bluff window opens. A human turn lasts 20 s (8 s while that player is disconnected). The reveal stays up for 3 s. Every timer records the room's state version when it starts and does nothing if the state has changed since, so a stale timer can never act. You can change the values in `rooms.Timing`.

### WebSocket messages
Client → server: `create`, `join` (with the saved `token` to reclaim a seat), `settings`, `start`, `play {cards, rank}`, `pass`, `bluff`, `react {emoji}`, `play_again`, `leave`, `ping`.
Server → client: `joined {room, playerId, token}`, `state {…}` (personalised), `reaction`, `error {message, code}`, `pong`.

### Bots
`bot_engine.BotBrain` gets the same filtered view a human would. It remembers cards it saw revealed and picked up, and cards it put on piles that were later thrown out. From that it works out the most copies the challenged player could have, and always calls impossible claims. Other calls use a logistic model fitted on simulated games: in testing, bots called bluff on about 9% of plays and were right about half the time.

## Ideas for later
- Persist rooms in Redis so a redeploy doesn't end games.
- Sound packs and a "Cap 🧢" sticker sheet.
- Optional "challenge reveals the whole pile" house rule.
