// How well does the family know the star?
// Static ES module. Host logic runs on the TV page; phones draw one view at a time.
import { PAIRS } from './content.js';
import {
  cleanPin, inCenter, HALF, PLACE_SECONDS, planStars, scoreStar, dist,
} from './logic.js';

export const meta = {
  id: 'family-compass',
  title: "That's So You",
  tagline: 'Pin where the star belongs. How well do we know each other?',
  minPlayers: 3,
  maxPlayers: 12,
  minutes: 10,
  howTo: [
    'Each round, one of you is the star. The TV shows two scales.',
    'Everyone, star included, pins where the star belongs. Nobody pins the middle.',
    'Close guesses score up to 200. The star earns up to 100 when the family reads them well.',
  ],
  accent: '#ffcf4a',
};

const USED_KEY = 'party:family-compass:used';
const SVG = 'http://www.w3.org/2000/svg';

function loadUsed() {
  try { const v = JSON.parse(localStorage.getItem(USED_KEY) || '[]'); return Array.isArray(v) ? v.filter(x => typeof x === 'string') : []; }
  catch { return []; }
}
function saveUsed(ids) {
  try { localStorage.setItem(USED_KEY, JSON.stringify(ids.slice(-PAIRS.length))); } catch { /* private mode */ }
}

function svg(tag, attrs = {}) {
  const n = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  return n;
}

const short = (s, n = 14) => String(s ?? '').slice(0, n);
const wordFor = pts => pts >= 185 ? 'Bullseye!' : pts >= 130 ? 'So close' : pts >= 60 ? 'Warm' : pts > 0 ? 'Cold' : 'Way off';

// The map both the TV and the phones draw: old paper, two paths, and a compass in the middle where no pin may land.
function mapArt() {
  const g = svg('svg', { viewBox: '0 0 100 100', class: 'fc-art', 'aria-hidden': 'true' });
  const p = (d, cls) => g.append(svg('path', { d, class: cls }));
  p('M8 0V100M92 0V100M0 8H100M0 92H100M25 0V100M75 0V100M0 25H100M0 75H100', 'fc-lines');
  p('M50 2V98M2 50H98', 'fc-axis');
  p('M12 22l5-9 4 6 3-4 6 7z', 'fc-doodle'); p('M80 84c-1-6 0-9 2-12m0 0c-4-3-7-1-8 1m8-1c-1-5 3-7 6-6m-6 6c4-3 8-1 9 2m-9-2c1 2 5 3 6 6', 'fc-doodle');
  p('M14 80c4-5 8 4 12-1s8 4 11 0', 'fc-doodle'); p('M74 20h14l-3 5h-8zM81 20v-9l6 6z', 'fc-doodle');
  g.append(svg('circle', { cx: 50, cy: 50, r: 8, class: 'fc-rose' }));
  p('M50 39.5 52.6 47.4 60.5 50 52.6 52.6 50 60.5 47.4 52.6 39.5 50 47.4 47.4z', 'fc-star');
  return g;
}
// Near the top a pin hangs under its point instead of standing on it, so it never covers the words above the map.
const hang = (p, truth) => p.y > (truth ? .64 : .74) ? ' under' : '';
const at = p => ({ left: (p.x * 100) + '%', top: ((1 - p.y) * 100) + '%' });

export function createHost(ctx) {
  const { el, chip } = ctx.kit;
  let S = null;
  let timer = null;
  let beatT = null, scene = '', pinned = new Map();
  let dead = false;
  const players = () => ctx.players();
  const ids = () => players().map(p => p.id);
  const byId = id => players().find(p => p.id === id);
  const phase = () => S ? `${S.r}:${S.step}:${S.seq}` : 'none';

  function pickPairs(count) {
    let used = loadUsed();
    let pool = PAIRS.filter(p => !used.includes(p.id));
    if (pool.length < count) { used = []; pool = PAIRS.slice(); }
    pool = ctx.shuffle(pool);
    const chosen = pool.slice(0, count);
    saveUsed(used.concat(chosen.map(p => p.id)));
    return chosen.map(p => p.id);
  }
  const pairOf = id => PAIRS.find(p => p.id === id) || PAIRS[0];

  function begin() {
    const roster = ids();
    S = {
      roster,
      plan: planStars(roster, ctx.rng),
      r: -1,
      step: 'intro',
      seq: 0,
      pairs: [],
      pins: {},     // starId -> playerId -> {x,y}
      locked: {},   // starId -> playerId -> true
      scores: {},
      gained: {},
      results: [],
      revealAt: 0,
    };
    for (const id of roster) S.scores[id] = 0;
    nextRound();
  }

  function nextRound() {
    S.r++;
    if (S.r >= S.plan.length) return finish();
    S.pairs = pickPairs(S.plan[S.r].length);
    S.pins = {};
    S.locked = {};
    for (const sid of S.plan[S.r]) { S.pins[sid] = {}; S.locked[sid] = {}; }
    S.results = [];
    S.gained = {};
    const st = S.plan[S.r].map(byId).filter(Boolean);
    ctx.fx?.splash({ title: st.length > 1 ? st.map(p => short(p.name)).join(' & ') : `${short(st[0]?.name || 'You')} is the star!`, sub: st.length > 1 ? 'are the stars. How well do we know them?' : 'How well do we know them?', people: st, tone: '#ffcf4a', ms: 1800 });
    go('intro', 7, startPlace);
  }

  function startPlace() { go('place', PLACE_SECONDS, startReveal); }

  function startReveal() {
    // Drafts count when time runs out: a pin that was placed but not locked still counts.
    S.results = S.plan[S.r].map(sid => scoreStar(sid, S.roster, S.pins[sid] || {}));
    S.gained = {};
    for (const res of S.results) for (const [id, pts] of Object.entries(res.points)) S.gained[id] = (S.gained[id] || 0) + pts;
    for (const [id, pts] of Object.entries(S.gained)) S.scores[id] = (S.scores[id] || 0) + pts;
    S.revealAt = 0;
    go('reveal', beats().reduce((t, b) => t + b.wait, 0) + .5, startTally);
  }

  function startTally() { go('tally', 9, nextRound); }

  function finish() {
    timer?.stop();
    timer = null;
    ctx.end(S.roster.map(id => ({ playerId: id, score: S.scores[id] || 0 })));
  }

  function go(step, sec, next) {
    if (dead) return;
    timer?.stop();
    beatT?.stop();
    S.step = step;
    S.seq++;
    timer = ctx.timer(sec, () => { if (!dead) next(); }, { think: step === 'place' });
    draw();
    views();
    ctx.save();
    beat();
  }

  function stars() { return S.plan[S.r] || []; }

  function needed(pid) { return stars(); }

  function allLocked(pid) { return stars().every(sid => S.locked[sid]?.[pid]); }

  function everyoneDone() {
    const live = players().filter(p => p.connected && S.roster.includes(p.id));
    if (!live.length) return false;
    return live.every(p => allLocked(p.id));
  }

  // The reveal, star by star: the family's pins fall one at a time, then the truth, then the points.
  function beats() {
    const out = [];
    for (const sid of stars()) {
      const pins = S.pins[sid] || {}, first = out.length;
      for (const pid of S.roster) if (pid !== sid && pins[pid]) out.push({ sid, kind: 'pin', pid, wait: .7 });
      if (out[first]) out[first].wait = 1.6;
      if (pins[sid]) out.push({ sid, kind: 'truth', pid: sid, wait: 2 });
      out.push({ sid, kind: 'points', wait: 1.4 });
      out.push({ sid, kind: 'hold', wait: 4.4 });
    }
    return out;
  }
  function beat() {
    if (dead || !S || S.step !== 'reveal') return;
    const list = beats(), b = list[S.revealAt];
    if (!b) return;
    if (b.kind === 'truth') ctx.sound('drum');
    beatT = ctx.timer(b.wait, () => {
      if (dead || S.step !== 'reveal') return;
      S.revealAt++;
      const next = list[S.revealAt];
      if (b.kind === 'hold' && next && next.sid !== b.sid) draw();   // on to the second star's map
      else show(b);
      ctx.save();
      beat();
    }, { show: false });
  }

  // ---------- TV drawing ----------
  const ARROW = { top: '▲', bottom: '▼', left: '◀', right: '▶' };
  const sign = (side, text) => el('div', { class: 'fc-sign ' + side, style: { '--l': Math.max(6, ...String(text).split(' ').map(w => w.length)) } }, el('i', { text: ARROW[side] }), el('b', { text }));
  const face = (p, cls = '') => el('span', { class: 'fc-face ' + cls, style: { '--c': p?.color || '#fff' }, text: p?.avatar || '●' });

  function mapEl(sid, index, guess) {
    const pair = pairOf(S.pairs[index]), star = byId(sid);
    const board = el('div', { class: 'fc-board', role: 'img', 'aria-label': 'Treasure map' }, mapArt());
    if (guess) board.append(el('div', { class: 'fc-who' }, face(star), el('b', { text: short(star?.name || 'Star') })));
    return el('div', { class: 'fc-map' }, sign('left', pair.x[0]), el('div', { class: 'fc-frame' }, sign('top', pair.y[1]), board, sign('bottom', pair.y[0])), sign('right', pair.x[1]));
  }

  // Nudge drawn pins apart when they land on top of each other. Scores use the real spots.
  function spreadPins(pins) {
    const out = pins.map(p => ({ x: p.x, y: p.y }));
    for (let pass = 0; pass < 8; pass++) {
      for (let i = 0; i < out.length; i++) for (let j = i + 1; j < out.length; j++) {
        const dx = out[j].x - out[i].x, dy = out[j].y - out[i].y, d = Math.hypot(dx, dy), min = .1;
        if (d >= min) continue;
        const push = (min - d) / 2 || .02, ux = d < 1e-4 ? (i % 2 ? 1 : -1) : dx / d, uy = d < 1e-4 ? .4 : dy / d;
        out[i].x -= ux * push; out[i].y -= uy * push; out[j].x += ux * push; out[j].y += uy * push;
      }
      for (const p of out) { p.x = Math.min(.94, Math.max(.06, p.x)); p.y = Math.min(.97, Math.max(.03, p.y)); }
    }
    return out;
  }

  const nowStar = () => { const l = beats(); return (l[S.revealAt] || l.at(-1)).sid; };
  // Put one beat of the reveal on the screen. still: no falling, for a TV that was refreshed.
  function show(b, still) {
    const board = ctx.root.querySelector('.fc-board'), panel = ctx.root.querySelector('.fc-panel');
    if (!board || !panel) return;
    const res = S.results.find(x => x.starId === b.sid), p = byId(b.pid);
    if (b.kind === 'pin' || b.kind === 'truth') {
      const truth = b.kind === 'truth';
      board.append(el('div', { class: 'fc-pin' + (truth ? ' truth' : '') + hang(pinned.get(b.pid) || { y: 0 }, truth) + (still ? ' still' : ''), style: { ...at(pinned.get(b.pid) || { x: .5, y: .5 }), '--c': p?.color || '#fff' } }, el('span', { text: p?.avatar || '●' })));
      if (truth) panel.querySelector('.fc-ask')?.replaceChildren(el('b', { text: `${short(p?.name || 'The star')} says: here!` }));
      if (still) return;
      ctx.sound(truth ? 'thud' : 'pop');
      if (truth) ctx.root.querySelector('.fc-map').animate([{ transform: 'none' }, { transform: 'translateY(1.2rem) rotate(.6deg)' }, { transform: 'translateY(-.6rem) rotate(-.4deg)' }, { transform: 'none' }], { duration: 380, delay: 260 });
    } else if (b.kind === 'points') {
      const truth = pinned.get(b.sid);
      if (truth) {
        const lines = svg('svg', { viewBox: '0 0 100 100', class: 'fc-ropes', 'aria-hidden': 'true' });
        for (const [id, q] of pinned) if (id !== b.sid) lines.append(svg('line', { x1: q.x * 100, y1: 100 - q.y * 100, x2: truth.x * 100, y2: 100 - truth.y * 100, style: 'stroke:' + (byId(id)?.color || '#fff') }));
        board.querySelector('.fc-art').after(lines);
      }
      const star = byId(b.sid), row = (q, why, pts, cls) => el('div', { class: 'fc-row ' + cls }, face(q), el('b', { text: short(q?.name || 'Player') }), el('i', { text: why }), el('strong', { text: '+' + pts }));
      const guesses = S.roster.filter(id => id !== b.sid).map(id => ({ id, pts: res?.points[id] || 0, pin: S.pins[b.sid]?.[id] })).sort((a, c) => c.pts - a.pts);
      panel.replaceChildren(...(truth ? [
        row(star, (res.points[b.sid] || 0) >= 60 ? 'We know you!' : 'A mystery', res.points[b.sid] || 0, 'star'),
        ...guesses.map(g => row(byId(g.id), g.pin ? wordFor(g.pts) : 'No pin', g.pts, g.pts >= 185 ? 'best' : '')),
      ] : [el('div', { class: 'fc-ask' }, el('b', { text: `${short(star?.name || 'The star')} never pinned the truth.` }), el('p', { text: 'No points on this map.' }))]));
      panel.style.setProperty('--n', guesses.length + 1); panel.classList.toggle('many', guesses.length > 5);
      if (still) return panel.classList.add('still');
      ctx.sound(guesses[0]?.pts >= 185 ? 'reveal' : 'score');
      if (res?.twist) ctx.fx?.splash({ title: 'Plot twist!', sub: `Hardly anyone knew that about ${short(star?.name || 'them')}.`, people: star ? [star] : [], tone: 'bad', ms: 1500 });
    }
  }

  function signs() {
    const st = stars(), two = st.length > 1, reveal = S.step === 'reveal';
    const verb = { intro: two ? 'Two stars!' : 'The star!', place: two ? 'Pin them both!' : 'Pin it!', reveal: 'How close?', tally: 'The scores' }[S.step];
    ctx.hud?.({ round: S.r + 1, of: S.plan.length, who: S.step === 'tally' ? null : reveal ? nowStar() : two ? null : st[0], verb });
    ctx.waitFor?.(S.step === 'place' ? players().filter(p => p.connected && S.roster.includes(p.id) && !allLocked(p.id)).map(p => p.id) : []);
  }

  function draw() {
    if (!S || dead) return;
    signs();
    const two = stars().length > 1, key = `${S.r}:${S.step}:${S.step === 'reveal' ? nowStar() : ''}`;
    if (key === scene && ctx.root.firstChild) return;
    const fresh = scene === ''; scene = key;
    const stage = (cls, ...kids) => ctx.root.replaceChildren(el('div', { class: `fc-stage ${cls}` }, ...kids));
    if (S.step === 'intro' || S.step === 'place') {
      const maps = el('div', { class: 'fc-maps' + (two ? ' two' : '') }, stars().map((sid, i) => mapEl(sid, i, true))), n = short(byId(stars()[0])?.name || 'the star');
      if (two) return stage(S.step, maps);
      return stage(S.step, el('div', { class: 'fc-panel' }, el('div', { class: 'fc-ask' }, el('b', { text: `Where does ${n} belong?` }),
        el('p', {}, el('span', { text: '👪' }), 'Everyone: take a guess.'), el('p', {}, el('span', { text: '⭐' }), `${n}: tell the truth.`))), maps);
    }
    if (S.step === 'reveal') {
      const sid = nowStar(), pins = S.pins[sid] || {}, ids2 = S.roster.filter(id => pins[id]);
      const spots = spreadPins(ids2.map(id => pins[id])), star = spots[ids2.indexOf(sid)];
      if (star) star.x = Math.min(.9, Math.max(.1, star.x));   // the star's pin is twice as big
      pinned = new Map(ids2.map((id, i) => [id, spots[i]]));
      stage('reveal', el('div', { class: 'fc-panel' }, el('div', { class: 'fc-ask' }, el('b', { text: 'The family says…' }))), el('div', { class: 'fc-maps' }, mapEl(sid, stars().indexOf(sid))));
      beats().slice(0, S.revealAt).filter(b => b.sid === sid).forEach(b => show(b, true));
      return;
    }
    const table = el('div', { class: 'fc-tally' });
    stage('tally', table);
    const why = id => { const l = stars().map(sid => { const v = S.results.find(x => x.starId === sid)?.points[id]; return v === undefined ? '' : sid === id ? 'was the star' : wordFor(v); }).filter(Boolean); return l.join(', ') || 'No pin'; };
    ctx.fx?.standings(table, S.roster.map(id => ({ p: byId(id) || { name: 'Player', color: '#fff', avatar: '●' }, from: (S.scores[id] || 0) - (S.gained[id] || 0), to: S.scores[id] || 0, why: why(id) })), { still: fresh });
  }

  function views() {
    if (!S) return;
    for (const p of players()) if (S.roster.includes(p.id)) ctx.setView(p.id, viewFor(p.id));
  }

  function viewFor(pid) {
    const ph = phase(), me = byId(pid), mine = stars().includes(pid);
    const names = stars().map(id => short(byId(id)?.name || 'Star')).join(' & ');
    const base = { phase: ph, a: me?.avatar || '●', c: me?.color || '#fff' };
    const list = (truth) => stars().map((sid, i) => {
      const pair = pairOf(S.pairs[i]), res = S.results.find(x => x.starId === sid);
      return { id: sid, name: short(byId(sid)?.name || 'Star'), you: sid === pid, x: pair.x, y: pair.y, locked: !!S.locked[sid]?.[pid], pin: S.pins[sid]?.[pid] || null,
        ...(truth && { truth: S.pins[sid]?.[sid] || null, face: byId(sid)?.avatar || '★', pts: res?.points[pid] || 0 }) };
    });
    if (S.step === 'intro') return { ...base, kind: 'wait', turn: { icon: '⭐', text: mine ? 'You are the star!' : `${names} ${stars().length > 1 ? 'are the stars' : 'is the star'}`, you: mine }, title: mine ? 'Tell the truth!' : 'Get ready to guess', sub: 'The map is on the TV.', emoji: mine ? '⭐' : '🗺️' };
    if (S.step === 'place' && !allLocked(pid)) return { ...base, kind: 'place', stars: list(), turn: { icon: '📍', text: mine && stars().length === 1 ? 'Pin the truth about you' : mine ? 'Pin the truth, then guess' : stars().length > 1 ? 'Guess for both stars' : `Guess: where does ${names} go?`, you: true } };
    if (S.step === 'place') return { ...base, kind: 'mine', stars: list(), react: true, turn: { icon: '✓', text: 'You’re locked in' }, waitFor: players().filter(p => p.connected && S.roster.includes(p.id) && !allLocked(p.id)).map(p => p.id) };
    if (S.step === 'reveal') return { ...base, kind: 'mine', stars: list(), react: true, turn: { icon: '👀', text: 'Watch the pins fall' } };
    return { ...base, kind: 'result', stars: list(true), react: true, gained: S.gained[pid] || 0, turn: { icon: '🏁', text: 'How you did' } };
  }

  function onMessage(pid, msg) {
    if (!S || !msg || typeof msg !== 'object') return;
    if (msg.phase !== phase() || S.step !== 'place') return;
    if (!S.roster.includes(pid)) return;
    const sid = msg.star;
    if (typeof sid !== 'string' || !stars().includes(sid)) return;
    if (S.locked[sid]?.[pid]) return;
    const pin = cleanPin(msg.x, msg.y);
    if (!pin) return;
    if (msg.a !== 'draft' && msg.a !== 'lock') return;
    S.pins[sid][pid] = pin;
    if (msg.a === 'lock') {
      S.locked[sid][pid] = true;
      ctx.sound('pop');
    }
    if (msg.a !== 'lock') return;   // a pin that is still moving changes nothing on the TV
    signs(); views(); ctx.save();
    if (everyoneDone()) startReveal();
  }

  return {
    start: begin,
    onMessage,
    onPlayers() {
      if (!S) return;
      draw();
      views();
      if (S.step === 'place' && everyoneDone()) startReveal();
    },
    skip() {
      if (!S) return;
      if (S.step === 'intro') startPlace();
      else if (S.step === 'place') startReveal();
      else if (S.step === 'reveal') startTally();
      else if (S.step === 'tally') nextRound();
    },
    pause() {}, resume() {},
    snapshot() { return { S, left: timer ? timer.remaining() : 0 }; },
    restore(state) {
      if (!state || !state.S) return begin();
      S = state.S;
      scene = '';
      const left = Math.max(1, Number(state.left) || 3);
      const next = S.step === 'intro' ? startPlace : S.step === 'place' ? startReveal : S.step === 'reveal' ? startTally : nextRound;
      timer?.stop();
      timer = ctx.timer(left, () => { if (!dead) next(); }, { think: S.step === 'place' });
      draw();
      views();
      beat();
    },
    destroy() { dead = true; timer?.stop(); beatT?.stop(); },
  };
}

export function createPlayer(ctx) {
  const { el } = ctx.kit;
  let built = '';
  let local = {}; // starId -> {x,y}
  let tab = 0;
  let lockedLocal = {};
  let lastSent = 0;
  let sendTimer = null;

  const pin = (p, a, c, cls = '') => el('div', { class: 'fc-pin still ' + cls + hang(p, cls === 'truth'), style: { ...at(p), '--c': c } }, el('span', { text: a }));
  const rope = (p, q, c) => { const g = svg('svg', { viewBox: '0 0 100 100', class: 'fc-ropes', 'aria-hidden': 'true' }); g.append(svg('line', { x1: p.x * 100, y1: 100 - p.y * 100, x2: q.x * 100, y2: 100 - q.y * 100, style: 'stroke:' + c })); return g; };
  function keyOf(v) { return v.phase + ':' + v.kind; }

  function onView(v) {
    if (!v || typeof v !== 'object') return;
    if (v.kind !== 'place') {
      built = keyOf(v);
      if (v.kind === 'wait') return ctx.kit.wait(v.title || 'Look at the TV', v.sub || '', v.emoji || '🗺️');
      const got = v.kind === 'result';
      ctx.kit.reset();
      ctx.root.replaceChildren(el('div', { class: 'fc-phone fc-after' + (v.stars.length > 1 ? ' two' : '') },
        got ? el('div', { class: 'fc-got', text: '+' + v.gained }) : null,
        v.stars.map(s => el('div', { class: 'fc-mini' }, el('b', { text: got ? (s.you ? 'You were the star' : `${s.name}: ${s.pin ? wordFor(s.pts) : 'no pin'}`) : s.you ? 'The truth about you' : `Your guess for ${s.name}` }),
          el('div', { class: 'fc-p-board' }, mapArt(), got && s.pin && s.truth && !s.you ? rope(s.pin, s.truth, v.c) : null, got && s.truth && !s.you ? pin(s.truth, s.face, '#ffcf4a', 'truth') : null, s.pin ? pin(s.pin, v.a, v.c) : null)))));
      return;
    }
    const k = keyOf(v);
    if (k === built && ctx.root.querySelector('.fc-phone')) {
      // same phase: keep the pin the player is moving
      syncLocked(v);
      return;
    }
    built = k;
    local = {};
    lockedLocal = {};
    tab = 0;
    for (const s of v.stars || []) {
      if (s.pin) local[s.id] = { x: s.pin.x, y: s.pin.y };
      if (s.locked) lockedLocal[s.id] = true;
      try {
        const saved = JSON.parse(sessionStorage.getItem('fc:' + v.phase + ':' + s.id) || 'null');
        if (saved && !local[s.id]) local[s.id] = saved;
      } catch { /* ignore */ }
    }
    const firstOpen = (v.stars || []).findIndex(s => !s.locked);
    tab = firstOpen < 0 ? 0 : firstOpen;
    drawPhone(v);
  }

  function syncLocked(v) {
    for (const s of v.stars || []) if (s.locked) lockedLocal[s.id] = true;
  }

  function drawPhone(v) {
    ctx.kit.reset();
    const stars = v.stars || [];
    const s = stars[Math.min(tab, stars.length - 1)];
    if (!s) { ctx.kit.wait('Look at the TV'); return; }
    const wrap = el('div', { class: 'fc-phone' });
    wrap.append(el('div', { class: 'fc-p-title', text: s.you ? 'Where do you belong?' : `Where does ${s.name} belong?` }));
    if (stars.length > 1) {
      const tabs = el('div', { class: 'fc-tabs' });
      stars.forEach((st, i) => {
        const b = el('button', { type: 'button', class: 'fc-tab' + (i === tab ? ' on' : '') + (lockedLocal[st.id] || st.locked ? ' done' : ''), text: (lockedLocal[st.id] || st.locked ? '✓ ' : '') + st.name });
        b.addEventListener('click', () => { tab = i; drawPhone(v); });
        tabs.append(b);
      });
      wrap.append(tabs);
    }
    const board = el('div', { class: 'fc-p-board' }, mapArt());
    const own = local[s.id];
    if (own) board.append(pin(own, v.a, v.c));
    const locked = !!(lockedLocal[s.id] || s.locked);
    const place = (ev) => {
      if (locked) return;
      const r = board.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const x = (ev.clientX - r.left) / r.width;
      const y = 1 - (ev.clientY - r.top) / r.height;
      const cleaned = cleanPin(x, y);
      if (!cleaned) return;
      local[s.id] = cleaned;
      try { sessionStorage.setItem('fc:' + v.phase + ':' + s.id, JSON.stringify(cleaned)); } catch { /* ignore */ }
      paintPin(board, cleaned, v);
      status.textContent = inCenter(x, y) ? 'No sitting on the compass! Drag to adjust.' : 'Drag to adjust, then lock it in.';
      lockBtn.disabled = false;
      sendDraft(v, s.id, cleaned);
      ctx.vibrate?.(12);
    };
    board.addEventListener('pointerdown', (ev) => { ev.preventDefault(); try { board.setPointerCapture(ev.pointerId); } catch { /* */ } place(ev); });
    let dragging = false;
    board.addEventListener('pointerdown', () => { dragging = true; });
    board.addEventListener('pointermove', (ev) => { if (dragging) place(ev); });
    board.addEventListener('pointerup', () => { dragging = false; });
    board.addEventListener('pointercancel', () => { dragging = false; });

    const status = el('div', { class: 'fc-p-status', text: locked ? 'Locked in!' : own ? 'Drag to adjust, then lock it in.' : 'Tap the map to place your pin.' });
    const lockBtn = el('button', { type: 'button', class: 'fc-lock', text: locked ? '✓ Locked' : 'Lock it in', disabled: locked || !own });
    lockBtn.addEventListener('click', () => {
      const p = local[s.id];
      if (!p || lockedLocal[s.id]) return;
      lockedLocal[s.id] = true;
      ctx.send({ phase: v.phase, a: 'lock', star: s.id, x: p.x, y: p.y });
      ctx.vibrate?.(30);
      const next = stars.findIndex(st => !(lockedLocal[st.id] || st.locked));
      if (next >= 0) { tab = next; drawPhone(v); }
      else {
        lockBtn.disabled = true;
        lockBtn.textContent = '✓ Locked';
        status.textContent = 'Locked in! Watch the TV.';
      }
    });

    const map = el('div', { class: 'fc-p-map' },
      el('div', { class: 'fc-p-lab top', text: '▲ ' + s.y[1] }),
      el('div', { class: 'fc-p-row' },
        el('div', { class: 'fc-p-lab left', text: s.x[0] }),
        board,
        el('div', { class: 'fc-p-lab right', text: s.x[1] }),
      ),
      el('div', { class: 'fc-p-lab bottom', text: '▼ ' + s.y[0] }),
    );
    wrap.append(map, status, lockBtn);
    ctx.root.replaceChildren(wrap);
  }

  function paintPin(board, p, v) {
    const old = board.querySelector('.fc-pin');
    if (old) { Object.assign(old.style, at(p)); old.classList.toggle('under', !!hang(p)); } else board.append(pin(p, v.a, v.c));
  }

  function sendDraft(v, sid, p) {
    const now = Date.now();
    const send = () => { lastSent = Date.now(); ctx.send({ phase: v.phase, a: 'draft', star: sid, x: p.x, y: p.y }); };
    if (now - lastSent > 280) send();
    else { clearTimeout(sendTimer); sendTimer = setTimeout(send, 300); }
  }

  return { onView, destroy() { clearTimeout(sendTimer); } };
}

export function bot(v, rng) {
  if (!v || v.kind !== 'place') return null;
  const open = (v.stars || []).find(s => !s.locked);
  if (!open) return null;
  let x = 0.08 + rng() * 0.84;
  let y = 0.08 + rng() * 0.84;
  const pin = cleanPin(x, y);
  return { phase: v.phase, a: rng() < 0.35 ? 'draft' : 'lock', star: open.id, x: pin.x, y: pin.y };
}

/* ---------- how to play ---------- */
const tMap = (k, ...kids) => k.el('div', { class: 'fc-tmap' }, k.el('div', { class: 'fc-sign top' }, k.el('b', { text: 'Eats like a bird' })), k.el('div', { class: 'fc-sign bottom' }, k.el('b', { text: 'Eats like a bear' })), k.el('div', { class: 'fc-sign left' }, k.el('b', { text: 'Up at 5 AM' })), k.el('div', { class: 'fc-sign right' }, k.el('b', { text: 'Up at noon' })), k.el('div', { class: 'fc-board' }, mapArt(), ...kids));
const tPin = (k, i, x, y, cls = '') => k.el('div', { class: 'fc-pin ' + cls, style: { ...at({ x, y }), '--c': k.people[i].color } }, k.el('span', { text: k.people[i].avatar }));
const GUESS = [[0, .3, .3], [2, .64, .3], [3, .84, .74]], TRUTH = [1, .83, .14];
export const tutorial = {
  score: [{ icon: '📍', text: 'The closer your pin, the more you get', points: 'up to 200' }, { icon: '⭐', text: 'The star scores when we know them well', points: 'up to 100' }],
  steps: [
    { say: 'One of you is the star.', ms: 4600, draw(box, k) {
      const p = k.people[1]; box.append(tMap(k, k.el('div', { class: 'fc-who' }, k.el('span', { class: 'fc-face', style: { '--c': p.color }, text: p.avatar }), k.el('b', { text: p.name }))));
      k.sound('turn'); [...box.querySelectorAll('.fc-sign')].forEach((n, i) => k.at(1100 + i * 550, () => { n.classList.add('hey'); k.sound('tick'); }));
    } },
    { say: 'Pin where they belong!', ms: 5000, draw(box, k) {
      const b = k.el('div', { class: 'fc-board' }, mapArt()), f = k.phone(k.people[2], k.el('small', { text: '▲ Eats like a bird' }), b, k.el('small', { text: '▼ Eats like a bear' })), spot = k.el('i', { class: 'fc-spot', style: at({ x: .64, y: .3 }) }), go = k.el('div', { class: 'fc-tgo', text: 'Lock it in' });
      f.classList.add('xl'); f.querySelector('.screen').append(go); b.append(spot); box.append(f);
      const s = k.say(k.people[2], 'He eats a LOT.'); s.classList.add('fc-tsay'); k.at(400, () => { box.append(s); k.sound('pop'); });
      k.at(1300, () => k.tap(spot, () => b.append(tPin(k, 2, .64, .3)))); k.at(2900, () => k.tap(go));
    } },
    { say: 'The star pins the truth.', ms: 4600, draw(box, k) {
      const m = tMap(k), b = m.querySelector('.fc-board'); box.append(m);
      GUESS.forEach(([i, x, y], n) => k.at(300 + n * 450, () => { b.append(tPin(k, i, x, y)); k.sound('pop'); }));
      k.at(1900, () => k.sound('drum')); k.at(2700, () => { b.append(tPin(k, ...TRUTH, 'truth')); k.sound('thud'); });
    } },
    { say: 'Close pins score big!', ms: 5200, draw(box, k) {
      const pins = GUESS.map(g => tPin(k, ...g, 'still')), t = tPin(k, ...TRUTH, 'truth still'), g = svg('svg', { viewBox: '0 0 100 100', class: 'fc-ropes' });
      GUESS.forEach(([i, x, y]) => g.append(svg('line', { x1: x * 100, y1: 100 - y * 100, x2: TRUTH[1] * 100, y2: 100 - TRUTH[2] * 100, style: 'stroke:' + k.people[i].color }))); box.append(tMap(k, g, ...pins, t));
      ['+6', '+129', '+1'].forEach((v, i) => k.at(700 + i * 600, () => { k.points(pins[i], v); k.sound(i === 1 ? 'score' : 'pop'); }));
      k.at(2700, () => { k.points(t, '+32'); k.sound('score'); });
    } },
  ],
};
