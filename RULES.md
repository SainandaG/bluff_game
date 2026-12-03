# Bluff Check: rules and edge cases

Bluff is the Indian name for the shedding game the UK calls *Cheat* and the US calls *I Doubt It*. This is the West Bengal / Indian variant: you can put down several cards at once, every turn in a round claims the same rank, and the game keeps going for 2nd, 3rd and so on until one player is left holding cards. The server enforces everything below. `backend/app/game.py` implements it, and `backend/tests/test_game.py` has a test for each rule.

## Setup

| Players | Deck | Cards each |
|---|---|---|
| 2–4 | 1 deck, 52 cards | 26 / 17–18 / 13 |
| 5–8 | 2 decks shuffled together, 104 cards | 20–21 / 17–18 / 14–15 / 13 |

- **Jokers** are left out by default. The host can turn on *Jokers are wild*, which adds 2 per deck (54 or 108 cards). A joker always counts as the claimed rank, so it can never be a lie.
- The whole deck is dealt. When it doesn't split evenly, the extra cards go to the first player and the players straight after them.
- In the first game a random player leads. In later games in the same room, the previous loser leads (the loser deals the next hand).
- The host can also set the deck count to 1 or 2 by hand.

## A round

1. **Lead.** The leader puts **1 to 4 cards** face down and claims a rank from A to K, for example "3 × K". The claim can be a lie. The leader **can't pass** and has nothing to challenge yet.
2. **Bluff window (4 s).** Straight after every play, anyone except the player who just played can tap **BLUFF!**. Nobody can play or pass during these 4 seconds, so the next player can't rush through and lock the play in.
3. **Next player's turn (20 s).** Going clockwise, the next player does one of these:
   - plays 1–4 cards claiming **the same rank** (the server ignores any other rank a client sends),
   - **passes**,
   - calls **BLUFF!** on the last play.

   Everyone else can **still call bluff** until this player plays or passes. Once they act, the previous play is **locked** and can never be challenged.
4. The number of cards in each play is public. Only the ranks are hidden.

## Calling bluff

- Only the **last batch played** is turned over, and everyone sees it for 3 seconds. The rest of the pile stays hidden.
- **Caught lying** (at least one card isn't the claimed rank and isn't a joker): the liar picks up the **whole pile**, and the **caller leads** a new round.
- **It was true:** the **caller** picks up the whole pile, and the **truthful player leads** a new round.
- Every challenge ends the round. The new leader picks any rank.

## Everyone passes

If every other player still in the game passes, one after another, after the last play:

- the pile is **thrown out face down and never revealed** (its cards leave the game),
- the **player who made the last play leads** a new round with any rank.

**Strict pass** (host option, off by default): once you pass, you sit out the rest of the round and your turns are skipped, but you can still call bluff. The round then ends once everyone except the last player to play has passed.

## Going out and winning

- Emptying your hand doesn't win straight away. Your final play has to **survive**:
  - **Locked:** the next player plays or passes (or times out) without anyone calling bluff. You're out.
  - **Challenged and true:** the caller picks up the pile and you're out. The player after you leads.
  - **Challenged and caught:** you pick up the whole pile and you're **back in**. The caller leads.
- By default play continues for the other places. The game ends when **one player is left holding cards**. That player is the loser 🧢.
- Host option *Play until one player is left* = off: the game ends when the first player goes out, and everyone else is ranked by how many cards they have left.

## Edge cases the server handles

| Situation | What happens |
|---|---|
| Two players tap BLUFF! at the same moment | Each room has one `asyncio.Lock`. The first tap processed starts the reveal. The second player sees "Someone already called BLUFF!". |
| Calling bluff on your own play | Rejected. |
| Calling bluff after the next player has acted | Rejected: "Too late, that play is locked in." |
| A player who has gone out tries to call bluff | Rejected. Only players still holding cards can call. |
| Leader's turn timer runs out | The server plays **1 card truthfully** for them (a card of the rank they hold most of), because a leader can't pass. |
| Follower's turn timer runs out | Automatic pass. A timeout locks the previous play like any other move. |
| Last player to play has already gone out and everyone passes | The pile is thrown out. The lead goes to the next player clockwise who still has cards. |
| Truthful last card is challenged | The challenger picks up the pile. The player goes out. The lead goes to the next player clockwise. |
| 2 players left, one plays their last card and the other plays instead of passing | The play locks the last card, the game ends, and the second play never happens (no cards move). |
| More than 4 cards, duplicate card ids, or cards you don't hold | Rejected, and nothing is taken from your hand. |
| Following with a different rank | Not possible: the active rank is fixed for the round. |
| Claim that can't be true (for example 3 Kings when you hold 2 of the 4) | Allowed. That's the point of the game. Bots spot impossible claims and always call them. |
| Joining while a game is running | Rejected. You can join in the lobby or on the results screen and get dealt in next game. |
| Duplicate nickname | A number is added ("Ravi 2"). |

## Connection rules

| Situation | What happens |
|---|---|
| Page refresh, locked phone, app switch | The browser keeps a `player_token` in `localStorage` and silently reclaims the **same seat and hand**. |
| Disconnected during the game | The seat is held for **60 s**. Their turns use an 8 s timer meanwhile, so the table isn't kept waiting. |
| Still gone after 60 s, or pressed Leave | **Autopilot** takes the seat: it only plays truthful cards, otherwise passes, and never calls bluff. The player can come back at any time and take the seat back. |
| Disconnected in the lobby for 60 s | The seat is removed. |
| Host leaves | Host moves to the next connected human. |
| Room with nobody connected for 15 min | Deleted from memory. |

## Bots (optional)

The host turns on *Fill empty seats with AI bots* and picks how many seats the table has. Bots fill the empty seats. A human who joins later takes a bot's seat.

Bots see only what a person in their seat would see: their own hand, card counts, claims, and the cards turned over after a challenge. They keep count of:

- cards they **saw** another player pick up,
- their own cards that were **thrown out** or are **in the pile**.

From that they work out the most copies of a rank the challenged player could hold. If a claim is larger, it's **impossible** and they always call it. Otherwise a small probability model (claim size, how many of that rank the bot holds, whether the player is about to go out, whether it was a lead) is compared with a risk threshold that rises as the pile grows. They usually play truthfully, sometimes slip in one extra card or lie when they have no matching cards, and are more careful when the pile is big.
