/* Bluff Check web client. Vanilla JS, no build step.
   The server is authoritative: this file only renders the state it receives
   and sends the player's intentions (play / pass / bluff / react). */
'use strict';
(() => {
  const CFG = window.BLUFF_CONFIG || {};
  const RANKS = ['A', '2', '3', '4', '5', '6', '7', '8', '9', '10', 'J', 'Q', 'K'];
  const RANK_NAME = { A: 'Aces', 2: 'Twos', 3: 'Threes', 4: 'Fours', 5: 'Fives', 6: 'Sixes', 7: 'Sevens', 8: 'Eights', 9: 'Nines', 10: 'Tens', J: 'Jacks', Q: 'Queens', K: 'Kings' };
  const RANK_ONE = { A: 'Ace', J: 'Jack', Q: 'Queen', K: 'King' };
  const SUIT = { S: '♠', H: '♥', D: '♦', C: '♣' };
  const SUIT_NAME = { S: 'spades', H: 'hearts', D: 'diamonds', C: 'clubs' };
  const SUIT_ORDER = { S: 0, H: 1, C: 2, D: 3 };
  const REACTIONS = ['😂', '👀', '🔥', '🧢', '😬', '👏'];
  const AV_COLORS = ['#F2B33D', '#E8833A', '#E07A9B', '#6BC4A6', '#9DB4FF', '#C9A2F2', '#F28C82', '#B8D86B'];

  const $ = (s) => document.querySelector(s);
  const $$ = (s) => [...document.querySelectorAll(s)];
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const ordinal = (n) => { const s = ['th', 'st', 'nd', 'rd'], v = n % 100; return n + (s[(v - 20) % 10] || s[v] || s[0]); };
  const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
  const rankWord = (r) => RANK_ONE[r] || r;

  const LS = {
    get(k, d = null) { try { const v = localStorage.getItem('bluff.' + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem('bluff.' + k, JSON.stringify(v)); } catch { /* private mode */ } },
    del(k) { try { localStorage.removeItem('bluff.' + k); } catch { /* ignore */ } },
  };

  // ------------------------------------------------------------------ state
  let ws = null;
  let S = null;                         // latest state from the server
  let session = LS.get('session');      // {room, token, playerId}: lets a refresh reclaim the seat
  let pending = null;                   // create/join message waiting for a socket
  let awaitingJoin = false;
  let wantSocket = false;
  let backoff = 500, retryTimer = null, pingTimer = null, slowTimer = null, waking = false;
  const selected = new Set();
  let leadRank = null, leadAuto = true, leadKey = null;
  let sortBy = LS.get('sort', 'rank');
  let soundOn = LS.get('sound', true);
  let deadline = 0, totalMs = 1, lastSecs = null;
  let turnKey = null, revealKey = null, leaveArmedAt = 0;

  // ------------------------------------------------------------------ socket
  function wsUrl() {
    if (CFG.wsUrl) return CFG.wsUrl;
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    return `${proto}://${location.host}/ws`;
  }

  function connect() {
    if (ws && ws.readyState <= 1) return;
    clearTimeout(retryTimer);
    wantSocket = true;
    armSlowNotice();
    let sock;
    try { sock = new WebSocket(wsUrl()); } catch { scheduleRetry(); return; }
    ws = sock;
    sock.onopen = () => {
      if (sock !== ws) { try { sock.close(); } catch { /* ignore */ } return; }
      backoff = 500;
      setConn(true);
      if (pending) send(pending);
      else if (session) { awaitingJoin = true; send({ type: 'join', room: session.room, token: session.token, name: LS.get('name', 'Player') }); }
      clearInterval(pingTimer);
      pingTimer = setInterval(() => send({ type: 'ping' }), 20000);
    };
    sock.onmessage = (e) => {
      if (sock !== ws) return;
      if (!$('#conn').hidden) setConn(true);   // hearing from the server means we're connected
      let m;
      try { m = JSON.parse(e.data); } catch { return; }
      onMessage(m);
    };
    sock.onclose = () => {
      if (sock !== ws) return;
      clearInterval(pingTimer);
      ws = null;
      if (wantSocket && (session || pending)) { setConn(false); scheduleRetry(); }
    };
  }

  // One timer for the whole connection attempt (all retries included). If we still
  // aren't connected after 4 s, the free-tier server is probably asleep: say so.
  // It is cleared exactly once, when a socket opens, so it can never fire late.
  function armSlowNotice() {
    if (slowTimer) return;
    slowTimer = setTimeout(() => {
      slowTimer = null;
      if (wantSocket && (session || pending) && !(ws && ws.readyState === 1)) {
        waking = true;
        setConn(false);
      }
    }, 4000);
  }

  function wakeServer() {
    // Fire-and-forget ping so a sleeping server starts booting while people type their names.
    try {
      const u = new URL(wsUrl().replace(/^ws/, 'http'));
      u.pathname = '/health';
      u.search = '';
      fetch(u.toString(), { mode: 'no-cors', cache: 'no-store' }).catch(() => {});
    } catch { /* ignore */ }
  }

  function scheduleRetry() {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, backoff);
    backoff = Math.min(backoff * 2, 5000);
  }

  function send(m) {
    if (ws && ws.readyState === 1) { ws.send(JSON.stringify(m)); return true; }
    return false;
  }

  function dropSocket() {
    wantSocket = false;
    clearTimeout(retryTimer);
    clearInterval(pingTimer);
    if (ws) { const s = ws; ws = null; try { s.close(); } catch { /* ignore */ } }
    setConn(true);
  }

  function setConn(ok) {
    const el = $('#conn');
    if (ok) {
      clearTimeout(slowTimer);
      slowTimer = null;
      waking = false;
      el.hidden = true;
      return;
    }
    el.textContent = waking ? 'Waking up the game server. This can take up to a minute…' : (S ? 'Reconnecting…' : 'Connecting…');
    el.hidden = false;
  }

  // ------------------------------------------------------------------ messages
  function onMessage(m) {
    switch (m.type) {
      case 'joined':
        session = { room: m.room, token: m.token, playerId: m.playerId };
        LS.set('session', session);
        pending = null;
        awaitingJoin = false;
        setHomeBusy(false);
        setUrlRoom(m.room);
        break;
      case 'state':
        applyState(m);
        break;
      case 'reaction':
        floatReaction(m.playerId, m.emoji);
        sfx('pop');
        break;
      case 'error':
        if (awaitingJoin || m.code === 'room_not_found') {
          // Couldn't get (back) into a room: the saved seat is no longer valid.
          pending = null;
          awaitingJoin = false;
          session = null;
          LS.del('session');
          S = null;
          dropSocket();
          setHomeBusy(false);
          setUrlRoom(null);
          render();
        }
        toast(m.message, true);
        break;
      default:
        break;
    }
  }

  function applyState(m) {
    S = m;
    const inHand = new Set(m.myHand.map((c) => c.id));
    for (const id of [...selected]) if (!inHand.has(id)) selected.delete(id);
    const g = m.game;
    if (g && g.remainingMs != null) {
      deadline = performance.now() + g.remainingMs;
      totalMs = Math.max(1, g.totalMs || g.remainingMs);
    } else {
      deadline = 0;
    }
    const lk = g && g.you && g.you.mustLead ? g.roundNo : null;
    if (lk !== leadKey) { leadKey = lk; leadRank = null; leadAuto = true; }
    if (lk) autoLeadRank();
    render();
    handleEvents(m.events || []);
  }

  // ------------------------------------------------------------------ helpers
  function byId(id) { return S && S.players.find((p) => p.id === id); }
  function nameOf(id) { if (S && id === S.you) return 'You'; const p = byId(id); return p ? p.name : 'Someone'; }
  const nm = (id) => esc(nameOf(id));
  const poss = (id) => (S && id === S.you ? 'your' : `${nm(id)}'s`);
  const s3 = (id, verb) => (S && id === S.you ? verb : verb + 's');   // "You pick" / "Ravi picks"
  function initial(name) { return (String(name || '?').trim().charAt(0) || '?').toUpperCase(); }
  function colorFor(id) { let h = 0; for (const ch of String(id)) h = (h * 31 + ch.charCodeAt(0)) >>> 0; return AV_COLORS[h % AV_COLORS.length]; }
  function inviteLink() { return `${location.origin}${location.pathname}?room=${S ? S.room : ''}`; }
  function setUrlRoom(code) { try { history.replaceState(null, '', code ? `?room=${code}` : location.pathname); } catch { /* file:// */ } }
  function cssPx(name) { return parseFloat(getComputedStyle(document.documentElement).getPropertyValue(name)) || 60; }
  function buzz(ms) { try { if (navigator.vibrate) navigator.vibrate(ms); } catch { /* ignore */ } }

  function sortHand(hand) {
    const ri = (c) => (c.rank === 'JK' ? 99 : RANKS.indexOf(c.rank));
    const si = (c) => (c.rank === 'JK' ? 9 : SUIT_ORDER[c.suit]);
    return [...hand].sort((a, b) => (sortBy === 'suit' ? si(a) - si(b) || ri(a) - ri(b) : ri(a) - ri(b) || si(a) - si(b)));
  }

  function cardHTML(c, extra = '', i = 0, inert = false) {
    const tag = inert ? 'div' : 'button';
    const common = inert
      ? `class="card %CLS% ${extra}" style="--i:${i}" role="img"`
      : `type="button" class="card %CLS% ${extra}" data-id="${esc(c.id)}" aria-pressed="${selected.has(c.id)}"`;
    if (c.rank === 'JK') {
      return `<${tag} ${common.replace('%CLS%', 'joker')} aria-label="Joker"><span class="ix">JOKER</span><span class="pip">★</span></${tag}>`;
    }
    const red = c.suit === 'H' || c.suit === 'D' ? 'red' : '';
    return `<${tag} ${common.replace('%CLS%', red)} aria-label="${rankWord(c.rank)} of ${SUIT_NAME[c.suit]}"><span class="ix">${esc(c.rank)}<i>${SUIT[c.suit]}</i></span><span class="pip">${SUIT[c.suit]}</span></${tag}>`;
  }

  function avatarHTML(p, ring = '') {
    if (p.isBot) return `<span class="av bot" aria-hidden="true">${ring}🤖</span>`;
    return `<span class="av" style="--c:${colorFor(p.id)}" aria-hidden="true">${ring}${esc(initial(p.name))}</span>`;
  }

  // ------------------------------------------------------------------ render
  function show(which) {
    $('#screen-home').hidden = which !== 'home';
    $('#screen-lobby').hidden = which !== 'lobby';
    $('#screen-game').hidden = which !== 'game';
  }

  function render() {
    if (!S) { show('home'); return; }
    if (S.phase === 'lobby') { show('lobby'); renderLobby(); } else { show('game'); renderGame(); }
  }

  function renderLobby() {
    const isHost = S.hostId === S.you;
    const st = S.settings;
    $('#lobby-code').textContent = S.room;
    $('#btn-wa').href = 'https://wa.me/?text=' + encodeURIComponent(`Join my Bluff Check table 🃏 Room ${S.room}: ${inviteLink()}`);
    $('#btn-share').hidden = !navigator.share;
    $('#lobby-count').textContent = `${S.players.length} of ${st.maxSeats}`;
    $('#lobby-players').innerHTML = S.players.map((p) => `
      <li class="seat">${avatarHTML(p)}
        <span class="nm">${esc(p.name)}${p.id === S.you ? ' (you)' : ''}</span>
        ${p.isHost ? '<b class="tag host">Host</b>' : ''}${p.isBot ? '<b class="tag">AI bot</b>' : ''}${!p.isConnected ? '<b class="tag off">Offline</b>' : ''}
      </li>`).join('');

    $('#settings').classList.toggle('readonly', !isHost);
    $$('[data-setting]').forEach((inp) => { inp.checked = !!st[inp.dataset.setting]; inp.disabled = !isHost; });
    $('#row-size').hidden = !st.bots;
    $('#out-size').textContent = st.tableSize;
    $$('[data-step]').forEach((b) => {
      const d = +b.dataset.step;
      b.disabled = !isHost || (d < 0 ? st.tableSize <= Math.max(2, st.humans) : st.tableSize >= st.maxSeats);
    });
    $$('[data-decks]').forEach((b) => { b.setAttribute('aria-checked', String(String(st.decks) === b.dataset.decks)); b.disabled = !isHost; });
    const deckText = st.effectiveDecks === 2 ? '2 decks (104 cards)' : '1 deck (52 cards)';
    $('#deck-hint').textContent = `${deckText}${st.jokers ? ' plus jokers' : ''} for ${plural(S.players.length, 'player')}.` +
      (st.decks === 'auto' ? ' Auto uses 1 deck for 2–4 players and 2 decks for 5–8.' : '');
    $('#settings-note').textContent = isHost ? '' : '(set by the host)';

    const enough = S.players.length >= 2;
    $('#btn-start').hidden = !isHost;
    $('#btn-start').disabled = !enough;
    const host = byId(S.hostId);
    $('#lobby-wait').textContent = isHost
      ? (enough ? '' : 'Share the code, or turn on AI bots, to start.')
      : `Waiting for ${host ? host.name : 'the host'} to start the game…`;
  }

  function renderGame() {
    const g = S.game;
    if (!g) return;
    const me = S.you;
    const you = g.you || {};
    const inGame = g.handCounts[me] != null;
    const iAmOut = g.finishedIds.includes(me);
    const lp = g.lastPlay;
    const cur = g.currentPlayerId;

    $('#tb-code').textContent = S.room;
    $('#tb-meta').textContent = `Round ${g.roundNo}` + (g.discardedCount ? `, ${g.discardedCount} out` : '');

    // opponents, clockwise from the player after me
    const seated = S.players.filter((p) => p.inGame);
    const idx = seated.findIndex((p) => p.id === me);
    const opps = idx >= 0 ? seated.slice(idx + 1).concat(seated.slice(0, idx)) : seated;
    $('#opponents').innerHTML = opps.map((p) => oppChip(p, g)).join('');

    // pile + rank
    const pc = g.pileCount;
    $('#pile').classList.toggle('empty', pc === 0);
    $('#pile-count').textContent = pc;
    const layers = Math.min(7, Math.ceil(pc / 2));
    let stack = '';
    for (let i = 0; i < layers; i++) {
      const r = ((i * 37) % 23) - 11, x = ((i * 13) % 9) - 4, y = ((i * 7) % 7) - 3;
      stack += `<i style="--r:${r}deg;--x:${x}px;--y:${y}px"></i>`;
    }
    $('#pile-stack').innerHTML = stack;
    const rb = $('#rank-badge');
    rb.classList.toggle('none', !g.activeRank);
    $('#rank-big').textContent = g.activeRank || '?';
    $('#rank-name').textContent = g.activeRank ? RANK_NAME[g.activeRank] : 'New round';

    // claim + status
    let claim = '';
    if (g.phase === 'reveal' && g.reveal) claim = `${nm(g.reveal.challengerId)} called bluff!`;
    else if (lp) claim = `${nm(lp.playerId)} played <em>${lp.count} × ${esc(lp.rank)}</em>`;
    else if (g.phase === 'lead') claim = cur === me ? 'You lead this round' : `${nm(cur)} leads this round`;
    $('#claim').innerHTML = claim;

    let status = '';
    if (!inGame) status = "You're watching. You'll be dealt in next game.";
    else if (iAmOut) status = `You're out in ${ordinal(g.finishedIds.indexOf(me) + 1)} place. Watch the rest.`;
    else if (S.myHand.length === 0 && lp && lp.playerId === me && !lp.locked) status = "That was your last card. You're out once the next player moves without calling bluff.";
    else if (g.phase === 'challenge') status = lp && lp.playerId === me ? 'Waiting to see if anyone calls bluff…' : 'Think it’s a lie? Call bluff now.';
    else if (g.phase === 'turn') status = cur === me ? `Your turn: play ${RANK_NAME[g.activeRank]}, pass, or call bluff.` : `${nameOf(cur)}'s turn.` + (you.canChallenge ? ' You can still call bluff.' : '');
    else if (g.phase === 'lead') status = cur === me ? 'Pick 1–4 cards, then the rank you’ll claim.' : `${nameOf(cur)} is picking a rank.`;
    else if (g.phase === 'reveal') status = 'Turning the cards over…';
    $('#status').textContent = status;

    const bluff = $('#btn-bluff');
    bluff.disabled = !you.canChallenge;
    bluff.classList.toggle('live', !!you.canChallenge && g.phase === 'challenge');
    bluff.setAttribute('aria-label', lp ? `Call bluff on ${nameOf(lp.playerId)}'s ${lp.count} ${RANK_NAME[lp.rank] || ''}` : 'Call bluff');

    // hand
    const hand = sortHand(S.myHand);
    $('#hand-area').classList.toggle('my-turn', !!you.canPlay);
    lastSecs = null;
    setHandTitle();
    renderHand(hand, inGame && !iAmOut && g.phase !== 'game_over');
    const note = $('#hand-note');
    if (!inGame) { note.hidden = false; note.textContent = 'Spectating this game. The host can deal you in next time.'; }
    else if (iAmOut) { note.hidden = false; note.textContent = 'No cards left. Nice game!'; }
    else note.hidden = true;

    $('#rank-picker').hidden = !you.mustLead;
    if (you.mustLead) renderPicker(hand);

    const mb = $('#btn-pick-match');
    const matchCount = g.activeRank ? hand.filter((c) => c.rank === g.activeRank).length : 0;
    mb.hidden = !(inGame && g.activeRank && matchCount && (g.phase === 'turn' || g.phase === 'challenge'));
    mb.textContent = `Select my ${g.activeRank}s (${matchCount})`;
    $('#btn-sort').textContent = `Sort: ${sortBy}`;

    updateActions();
    renderLog();
    renderReveal(g);
    renderResults(g);
  }

  function oppChip(p, g) {
    const cur = g.currentPlayerId === p.id && (g.phase === 'lead' || g.phase === 'turn');
    const justPlayed = g.lastPlay && !g.lastPlay.locked && g.lastPlay.playerId === p.id;
    const out = p.place != null;
    let st = '';
    if (out) st = `Out, ${ordinal(p.place)}`;
    else if (!p.isConnected && !p.isAutopilot) st = 'Offline';
    else if (p.isAutopilot) st = 'Autopilot';
    else if (cur) st = g.phase === 'lead' ? 'Picking…' : 'Thinking…';
    else if (justPlayed) st = 'Just played';
    else if (g.passedIds.includes(p.id)) st = 'Passed';
    const cls = ['opp', cur && 'current', justPlayed && 'last-play', out && 'out', (!p.isConnected || p.isAutopilot) && 'offline'].filter(Boolean).join(' ');
    const ring = cur ? '<span class="on-turn-ring" data-ring></span>' : '';
    const count = p.cardCount ?? 0;
    return `<div class="${cls}" data-pid="${esc(p.id)}" role="group" aria-label="${esc(p.name)}, ${plural(count, 'card')}${st ? ', ' + esc(st) : ''}">
      ${avatarHTML(p, ring)}
      <div class="nm">${esc(p.name)}</div>
      <div class="cc">${count} <small>${count === 1 ? 'card' : 'cards'}</small></div>
      <div class="st">${esc(st)}</div></div>`;
  }

  function renderHand(hand, interactive) {
    const el = $('#hand');
    el.classList.remove('scroll');
    if (!hand.length) { el.innerHTML = ''; return; }
    const W = (el.clientWidth || 340) - 20;   // room for the fan's tilt
    const cw = cssPx('--cw');
    const perRow = Math.max(4, Math.floor((W - 16 - cw) / 22) + 1);
    const rows = Math.min(4, Math.ceil(hand.length / perRow));
    const size = Math.ceil(hand.length / rows);
    let html = '';
    for (let r = 0; r < rows; r++) {
      const part = hand.slice(r * size, (r + 1) * size);
      html += `<div class="fan-row" style="position:relative;z-index:${r + 1}">${part.map((c) => cardHTML(c, selected.has(c.id) ? 'sel' : '')).join('')}</div>`;
    }
    el.innerHTML = html;
    let overflow = false;
    el.querySelectorAll('.fan-row').forEach((row) => { overflow = fanRow(row, W, cw) || overflow; });
    el.classList.toggle('scroll', overflow);
    if (!interactive) el.querySelectorAll('.card').forEach((b) => { b.disabled = true; });
  }

  function fanRow(row, W, cw) {
    const cards = row.children;
    const n = cards.length;
    let step = n > 1 ? Math.min(cw * 0.72, (W - 16 - cw) / (n - 1)) : 0;
    step = Math.max(step, 16);
    const mid = (n - 1) / 2;
    const spread = Math.min(16, n * 1.3);
    for (let i = 0; i < n; i++) {
      const t = n > 1 ? (i - mid) / mid : 0;
      const c = cards[i];
      c.style.marginLeft = i ? `${step - cw}px` : '0';
      c.style.setProperty('--rot', `${(t * spread) / 2}deg`);
      c.style.setProperty('--lift', `${t * t * 8}px`);
      c.style.zIndex = String(i + 1);
    }
    return cw + step * (n - 1) > W - 8;
  }

  function renderPicker(hand) {
    const have = new Set(hand.map((c) => c.rank));
    $('#rank-picker').innerHTML = RANKS.map((r) =>
      `<button type="button" role="radio" data-rank="${r}" aria-checked="${leadRank === r}" class="${have.has(r) ? 'have' : ''}" aria-label="Claim ${RANK_NAME[r]}">${r}</button>`).join('');
  }

  function syncPicker() {
    $$('#rank-picker button').forEach((b) => b.setAttribute('aria-checked', String(b.dataset.rank === leadRank)));
  }

  function autoLeadRank() {
    // When leading, suggest the rank of the selected cards (the player can override it).
    if (!leadAuto || !S) return;
    const ranks = new Set(S.myHand.filter((c) => selected.has(c.id) && c.rank !== 'JK').map((c) => c.rank));
    leadRank = ranks.size === 1 ? [...ranks][0] : (selected.size ? leadRank : null);
  }

  function updateActions() {
    const g = S && S.game;
    if (!g) return;
    const you = g.you || {};
    const n = selected.size;
    const rank = you.mustLead ? leadRank : g.activeRank;
    let label;
    let ok = false;
    if (you.canPlay) {
      if (n === 0) label = you.mustLead ? 'Select 1–4 cards' : 'Select cards';
      else if (n > g.maxPerPlay) label = `Max ${g.maxPerPlay} cards`;
      else if (!rank) label = 'Pick a rank above';
      else { label = `Play ${n} as ${rank}`; ok = true; }
    } else if (g.phase === 'game_over') label = 'Game over';
    else label = n ? `${n} selected` : 'Not your turn';
    const play = $('#btn-play');
    play.textContent = label;
    play.disabled = !ok;
    $('#btn-pass').disabled = !you.canPass;
  }

  function setHandTitle() {
    const g = S && S.game;
    if (!g) return;
    const inGame = g.handCounts[S.you] != null;
    let t = inGame ? `Your cards (${S.myHand.length})` : 'Spectating';
    if (g.you && g.you.canPlay && deadline) {
      const secs = Math.ceil(Math.max(0, deadline - performance.now()) / 1000);
      t = `Your turn, ${secs}s left`;
      lastSecs = secs;
    }
    $('#hand-title').textContent = t;
  }

  function renderLog() {
    $('#log-list').innerHTML = [...S.log].reverse().map((l) => `<li>${esc(l)}</li>`).join('');
  }

  function renderReveal(g) {
    const ov = $('#reveal');
    if (g.phase !== 'reveal' || !g.reveal) { ov.hidden = true; return; }
    const r = g.reveal;
    const key = `${g.roundNo}:${g.pilePlays.length}`;
    if (key === revealKey && !ov.hidden) return;   // same reveal: don't restart the animation
    revealKey = key;
    ov.hidden = false;
    $('#reveal-who').innerHTML = `${nm(r.challengerId)} called bluff on ${poss(r.targetId)} <span style="white-space:nowrap">${r.cards.length} × ${esc(r.rank)}</span>`;
    $('#reveal-cards').innerHTML = r.cards.map((c, i) => cardHTML(c, c.rank !== r.rank && c.rank !== 'JK' ? 'liar' : '', i, true)).join('');
    const stamp = $('#reveal-stamp');
    stamp.className = 'stamp' + (r.wasBluff ? '' : ' true');
    stamp.textContent = r.wasBluff ? 'PAKDA!' : 'SACH!';
    stamp.setAttribute('aria-label', r.wasBluff ? 'Caught' : 'True');
    stamp.style.animation = 'none';
    void stamp.offsetWidth;
    stamp.style.animation = '';
    const taker = r.takerId;
    $('#reveal-outcome').innerHTML = (r.wasBluff ? 'Caught bluffing. ' : 'It was true. ') +
      `${nm(taker)} ${s3(taker, 'pick')} up ${plural(r.pileCount, 'card')}.`;
  }

  function renderResults(g) {
    const ov = $('#results');
    if (g.phase !== 'game_over') { ov.hidden = true; return; }
    ov.hidden = false;
    const medals = ['🥇', '🥈', '🥉'];
    $('#ranking').innerHTML = g.ranking.map((pid, i) => {
      const loser = pid === g.loserId;
      const left = g.handCounts[pid] || 0;
      const mark = loser ? '🧢' : (medals[i] || ordinal(i + 1));
      return `<li class="${pid === S.you ? 'me' : ''} ${loser ? 'loser' : ''}"><span class="pl">${mark}</span><span class="nm">${nm(pid)}</span><span class="muted">${g.finishedIds.includes(pid) ? 'out' : plural(left, 'card') + ' left'}</span></li>`;
    }).join('');
    $('#loser-line').textContent = g.loserId ? `${nameOf(g.loserId)} ${g.loserId === S.you ? 'are' : 'is'} left holding the cards.` : '';
    const isHost = S.hostId === S.you;
    $('#btn-again').hidden = !isHost;
    $('#btn-lobby').hidden = !isHost;
    const host = byId(S.hostId);
    $('#results-wait').textContent = isHost ? '' : `Waiting for ${host ? host.name : 'the host'} to deal again…`;
  }

  // ------------------------------------------------------------------ events & feedback
  function handleEvents(events) {
    const me = S.you;
    for (const ev of events) {
      if (ev.kind === 'play' && ev.player !== me) sfx('card');
      else if (ev.kind === 'challenge') { sfx('stamp'); buzz(70); }
      else if (ev.kind === 'reveal_result') setTimeout(() => sfx(ev.bluff ? 'caught' : 'true'), 700);
      else if (ev.kind === 'round_clear') toast(`Everyone passed. ${plural(ev.discarded, 'card')} thrown out. ${nameOf(ev.leader)} ${s3(ev.leader, 'lead')} next.`);
      else if (ev.kind === 'finished') toast(ev.player === me ? `You're out in ${ordinal(ev.place)} place!` : `${nameOf(ev.player)} is out in ${ordinal(ev.place)} place`);
      else if (ev.kind === 'game_over') sfx('end');
    }
    const g = S.game;
    const key = g && g.you && g.you.canPlay ? `${g.roundNo}:${g.pilePlays.length}:${g.phase}` : null;
    if (key && key !== turnKey) { sfx('turn'); buzz(40); }
    turnKey = key;
  }

  function toast(msg, err = false) {
    const box = $('#toasts');
    const t = document.createElement('div');
    t.className = 'toast' + (err ? ' err' : '');
    t.textContent = msg;
    box.appendChild(t);
    while (box.children.length > 3) box.firstChild.remove();
    setTimeout(() => t.remove(), err ? 4200 : 3200);
  }

  function floatReaction(pid, emoji) {
    if (!S) return;
    let host = pid === S.you ? $('#hand-area .hand-head') : document.querySelector(`.opp[data-pid="${CSS.escape(pid)}"]`);
    if (!host) host = $('#reactions');
    if (!host) return;
    const f = document.createElement('span');
    f.className = 'float';
    f.textContent = emoji;
    if (getComputedStyle(host).position === 'static') host.style.position = 'relative';
    if (!host.classList.contains('opp')) f.style.cssText = 'position:absolute;left:50%;top:0;font-size:30px;pointer-events:none;animation:floatUp 1.6s ease-out forwards';
    host.appendChild(f);
    setTimeout(() => f.remove(), 1700);
  }

  let actx = null;
  const SOUNDS = {
    turn: [[660, 0.08], [880, 0.12]], card: [[210, 0.05]], tick: [[1300, 0.02]], pop: [[900, 0.05]],
    stamp: [[130, 0.2]], caught: [[523, 0.1], [392, 0.1], [262, 0.24]], true: [[392, 0.1], [523, 0.1], [659, 0.22]],
    end: [[523, 0.12], [659, 0.12], [784, 0.26]],
  };
  function sfx(kind) {
    if (!soundOn || !SOUNDS[kind]) return;
    try {
      actx = actx || new (window.AudioContext || window.webkitAudioContext)();
      if (actx.state === 'suspended') actx.resume();
      let t = actx.currentTime;
      for (const [f, d] of SOUNDS[kind]) {
        const o = actx.createOscillator();
        const gn = actx.createGain();
        o.type = kind === 'stamp' || kind === 'card' ? 'triangle' : 'sine';
        o.frequency.value = f;
        gn.gain.setValueAtTime(0.0001, t);
        gn.gain.exponentialRampToValueAtTime(0.16, t + 0.01);
        gn.gain.exponentialRampToValueAtTime(0.0001, t + d);
        o.connect(gn).connect(actx.destination);
        o.start(t);
        o.stop(t + d + 0.03);
        t += d * 0.9;
      }
    } catch { /* audio unavailable */ }
  }

  // ------------------------------------------------------------------ timers (visual only; the server enforces them)
  function tick() {
    requestAnimationFrame(tick);
    if (!S || !S.game) return;
    const bar = $('#timer');
    if (!deadline) { bar.classList.remove('on'); return; }
    const left = Math.max(0, deadline - performance.now());
    const frac = Math.min(1, left / totalMs);
    bar.classList.add('on');
    bar.classList.toggle('window', S.game.phase === 'challenge');
    $('#timer-bar').style.transform = `scaleX(${frac})`;
    const ring = document.querySelector('[data-ring]');
    if (ring) ring.style.setProperty('--t', frac.toFixed(3));
    if (S.game.you && S.game.you.canPlay) {
      const secs = Math.ceil(left / 1000);
      if (secs !== lastSecs) setHandTitle();
    }
  }

  // ------------------------------------------------------------------ actions
  function setHomeBusy(busy) {
    $('#btn-create').disabled = busy;
    $('#btn-join').disabled = busy;
    $('#btn-create').textContent = busy && pending && pending.type === 'create' ? 'Creating…' : 'Create a room';
    $('#btn-join').textContent = busy && pending && pending.type === 'join' ? 'Joining…' : 'Join';
  }

  function nickname() {
    const n = $('#in-name').value.trim();
    if (!n) { toast('Enter a nickname first', true); $('#in-name').focus(); return null; }
    LS.set('name', n);
    return n;
  }

  function begin(msg) {
    pending = msg;
    awaitingJoin = true;
    setHomeBusy(true);
    if (!send(msg)) connect();
  }

  function createRoom() {
    const name = nickname();
    if (name) begin({ type: 'create', name });
  }

  function joinRoom() {
    const name = nickname();
    if (!name) return;
    const code = $('#in-code').value.trim().toUpperCase();
    if (!/^[A-Z]{4}$/.test(code)) { toast('Room codes are 4 letters', true); $('#in-code').focus(); return; }
    const token = session && session.room === code ? session.token : undefined;
    begin({ type: 'join', room: code, name, token });
  }

  function leaveRoom() {
    send({ type: 'leave' });
    session = null;
    LS.del('session');
    S = null;
    selected.clear();
    dropSocket();
    setUrlRoom(null);
    $('#log').hidden = true;
    render();
  }

  function armLeave() {
    const now = Date.now();
    if (now - leaveArmedAt < 3500) { leaveRoom(); return; }
    leaveArmedAt = now;
    toast('Tap leave again to quit. Autopilot will play your cards.');
  }

  async function copyInvite() {
    const link = inviteLink();
    try {
      await navigator.clipboard.writeText(link);
    } catch {
      const ta = document.createElement('textarea');
      ta.value = link;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); } catch { /* ignore */ }
      ta.remove();
    }
    toast('Invite link copied');
  }

  function bind() {
    $('#home-form').addEventListener('submit', (e) => {
      e.preventDefault();
      if (/^[A-Za-z]{4}$/.test($('#in-code').value.trim())) joinRoom(); else createRoom();
    });
    $('#btn-create').addEventListener('click', createRoom);
    $('#btn-join').addEventListener('click', joinRoom);
    $('#in-code').addEventListener('input', (e) => { e.target.value = e.target.value.replace(/[^a-z]/gi, '').toUpperCase().slice(0, 4); });
    $('#in-code').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); joinRoom(); } });

    $$('[data-open-rules]').forEach((b) => b.addEventListener('click', () => { const d = $('#rules'); if (d.showModal) d.showModal(); else d.setAttribute('open', ''); }));

    // lobby
    $('#btn-copy').addEventListener('click', copyInvite);
    $('#btn-share').addEventListener('click', () => {
      navigator.share({ title: 'Bluff Check', text: `Join my Bluff Check table. Room ${S.room}`, url: inviteLink() }).catch(() => {});
    });
    $$('[data-setting]').forEach((inp) => inp.addEventListener('change', () => send({ type: 'settings', settings: { [inp.dataset.setting]: inp.checked } })));
    $$('[data-step]').forEach((b) => b.addEventListener('click', () => send({ type: 'settings', settings: { tableSize: S.settings.tableSize + Number(b.dataset.step) } })));
    $$('[data-decks]').forEach((b) => b.addEventListener('click', () => {
      const v = b.dataset.decks === 'auto' ? 'auto' : Number(b.dataset.decks);
      send({ type: 'settings', settings: { decks: v } });
    }));
    $('#btn-start').addEventListener('click', () => send({ type: 'start' }));
    $('#btn-leave-lobby').addEventListener('click', leaveRoom);

    // game
    $('#hand').addEventListener('click', (e) => {
      const b = e.target.closest('.card');
      if (!b || b.disabled || !S || !S.game) return;
      const id = b.dataset.id;
      if (selected.has(id)) selected.delete(id);
      else {
        const max = S.game.maxPerPlay || 4;
        if (selected.size >= max) { toast(`You can play at most ${max} cards at once`); return; }
        selected.add(id);
      }
      b.classList.toggle('sel', selected.has(id));
      b.setAttribute('aria-pressed', String(selected.has(id)));
      if (S.game.you && S.game.you.mustLead) { autoLeadRank(); syncPicker(); }
      updateActions();
      sfx('tick');
    });
    $('#rank-picker').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-rank]');
      if (!b) return;
      leadRank = b.dataset.rank;
      leadAuto = false;
      syncPicker();
      updateActions();
    });
    $('#btn-pick-match').addEventListener('click', () => {
      const g = S && S.game;
      if (!g || !g.activeRank) return;
      selected.clear();
      S.myHand.filter((c) => c.rank === g.activeRank).slice(0, g.maxPerPlay).forEach((c) => selected.add(c.id));
      renderGame();
    });
    $('#btn-sort').addEventListener('click', () => { sortBy = sortBy === 'rank' ? 'suit' : 'rank'; LS.set('sort', sortBy); renderGame(); });
    $('#btn-play').addEventListener('click', () => {
      const g = S && S.game;
      if (!g || !g.you || !g.you.canPlay) return;
      const rank = g.you.mustLead ? leadRank : g.activeRank;
      if (!selected.size || !rank) return;
      send({ type: 'play', cards: [...selected], rank });
      $('#btn-play').disabled = true;
      sfx('card');
    });
    $('#btn-pass').addEventListener('click', () => { send({ type: 'pass' }); $('#btn-pass').disabled = true; });
    $('#btn-bluff').addEventListener('click', () => {
      send({ type: 'bluff' });
      $('#btn-bluff').disabled = true;
      buzz(30);
    });
    $('#reactions').innerHTML = REACTIONS.map((e) => `<button type="button" data-emoji="${e}" aria-label="React ${e}">${e}</button>`).join('');
    $('#reactions').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-emoji]');
      if (b) send({ type: 'react', emoji: b.dataset.emoji });
    });
    $('#btn-log').addEventListener('click', () => { $('#log').hidden = !$('#log').hidden; });
    $('#btn-log-close').addEventListener('click', () => { $('#log').hidden = true; });
    $('#btn-sound').addEventListener('click', () => {
      soundOn = !soundOn;
      LS.set('sound', soundOn);
      syncSoundBtn();
      if (soundOn) sfx('tick');
    });
    $('#btn-leave-game').addEventListener('click', armLeave);
    $('#btn-again').addEventListener('click', () => send({ type: 'start' }));
    $('#btn-lobby').addEventListener('click', () => send({ type: 'play_again' }));
    $('#btn-leave-results').addEventListener('click', leaveRoom);

    let raf = 0;
    window.addEventListener('resize', () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => { if (S && S.game) renderGame(); });
    });
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible' && wantSocket && (!ws || ws.readyState > 1)) { backoff = 500; connect(); }
    });
  }

  function syncSoundBtn() {
    const b = $('#btn-sound');
    b.classList.toggle('off', !soundOn);
    b.setAttribute('aria-label', soundOn ? 'Sound on' : 'Sound off');
  }

  function init() {
    bind();
    syncSoundBtn();
    $('#in-name').value = LS.get('name', '');
    const code = (new URLSearchParams(location.search).get('room') || '').toUpperCase().replace(/[^A-Z]/g, '').slice(0, 4);
    if (code) {
      $('#in-code').value = code;
      $('#btn-join').classList.add('primary');
      $('#btn-create').classList.remove('primary');
    }
    render();
    requestAnimationFrame(tick);
    wakeServer();
    // A saved seat for this room (or no room in the link): try to take it back.
    if (session && (!code || code === session.room)) connect();
  }

  init();
})();
