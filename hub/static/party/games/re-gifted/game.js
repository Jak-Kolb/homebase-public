// Rules first (plain state + functions, no DOM), then the TV, then the phone.
import { GIFTS, PITCHES, NOTES } from './content.js';

export const meta = {
  id: 're-gifted',
  title: 'It’s Not Fruitcake',
  tagline: 'Somebody is lying about their present.',
  minPlayers: 3,
  maxPlayers: 10,
  minutes: 10,
  howTo: [
    'Everyone gets a wrapped gift. Peek at yours on your phone.',
    'Say what is in your box. Truth or lie! They swap with you, or call your bluff.',
    'At the end you score what is in your box. Nobody wants the fruitcake.',
  ],
  accent: '#ffcf4a',
};

/* ------------------------------------------------------------------ rules */

export const SECS = { peek: 12, pick: 12, claim: 15, decide: 25, drum: 2, result: 6.5 };
const TURNS = { 3: 9, 4: 12, 5: 10, 6: 12, 7: 7, 8: 8, 9: 9, 10: 10 };
const PAPERS = 10;
const GRACE = 5;
const PITCH = 8, HANGING = 6;   // seconds a pitch always gets, and how long the guessers still have once the target decided
const BET = 50, CAUGHT = 150, LIAR = -100, SOLD = 100, WRONG = -50;   // telling the truth pays nothing by itself, or it would always win
const USED = 'party:re-gifted:used';

const byId = new Map(GIFTS.map((g) => [g.id, g]));
export const gift = (id) => byId.get(id);
const pickOne = (a, rnd) => a[Math.min(a.length - 1, Math.floor(rnd() * a.length))];
const mix = (list, rnd) => {
  const a = [...list];
  for (let i = a.length - 1; i > 0; i--) { const j = Math.min(i, Math.floor(rnd() * (i + 1))); [a[i], a[j]] = [a[j], a[i]]; }
  return a;
};
const capital = (t) => t[0].toUpperCase() + t.slice(1);
const money = (n) => (n > 0 ? '+' + n : n < 0 ? '−' + -n : '0');

// n gifts: always the fruitcake, always a great one, about half good. Least recently used ones first.
export function dealGifts(n, used, rnd) {
  const age = (g) => used.lastIndexOf(g.id); // -1 = never used
  const left = mix(GIFTS.filter((g) => g.id !== 'fruitcake'), rnd).sort((a, b) => age(a) - age(b));
  const take = (ok) => { const i = left.findIndex(ok); return left.splice(i < 0 ? 0 : i, 1)[0]; };
  const out = [gift('fruitcake'), take((g) => g.value >= 175)];
  while (out.length < n) {
    const good = out.filter((g) => g.value > 0).length;
    out.push(take(good * 2 <= out.length ? (g) => g.value > 0 : (g) => g.value <= 0));
  }
  return mix(out, rnd).map((g) => g.id);
}

export function newGame(players, rnd, used = []) {
  const seats = players.map((p) => ({ id: p.id, name: String(p.name).slice(0, 14), color: String(p.color), avatar: String(p.avatar) }));
  const papers = mix([...Array(PAPERS).keys()], rnd);
  const boxes = dealGifts(seats.length, used, rnd).map((g, i) => ({ gift: g, paper: papers[i], said: null }));
  const holds = {}, points = {}, stats = {};
  seats.forEach((p, i) => {
    holds[p.id] = i; points[p.id] = 0;
    stats[p.id] = { lies: 0, sold: 0, honest: 0, right: 0, fooled: 0, bets: 0 };
  });
  const order = mix(seats.map((p) => p.id), rnd);
  const total = TURNS[seats.length] || seats.length;
  return {
    v: 1, g: Math.floor(rnd() * 1e9).toString(36), step: 0, kind: 'peek',
    seats, boxes, holds, points, stats,
    schedule: Array.from({ length: total }, (_, i) => order[i % order.length]),
    turn: -1, last: null, cur: null, answers: {}, reveal: [], open: 0, cut: 0, left: SECS.peek,
  };
}

const FINALE = ['swore', 'open', 'done'];
export const phaseOf = (s) => `${s.g}-${s.step}-${s.kind}`;
const boxOf = (s, id) => s.boxes[s.holds[id]];

// What this player may answer right now, or null.
export function asks(s, id) {
  if (!s.holds || !Object.hasOwn(s.holds, id)) return null;
  const c = s.cur;
  switch (s.kind) {
    case 'peek': return ['ok'];
    case 'pick': return id === c.active ? c.targets : null;
    case 'claim': return id === c.active ? c.choices : null;
    case 'decide': return id === c.active ? null : id === c.target ? ['swap', 'bluff'] : ['true', 'lie'];
    default: return null;
  }
}

export function answer(s, id, pick) {
  const ok = asks(s, id);
  if (!ok || typeof pick !== 'string' || !ok.includes(pick) || Object.hasOwn(s.answers, id)) return false;
  s.answers[id] = pick;
  return true;
}

// Everyone who is here and must answer has answered. Nobody here: let the timer run.
export function complete(s, online) {
  const need = s.seats.map((p) => p.id).filter((id) => asks(s, id));
  if (!need.length) return false;
  if (need.every((id) => Object.hasOwn(s.answers, id))) return true;
  const here = need.filter((id) => online.includes(id));
  return here.length > 0 && here.every((id) => Object.hasOwn(s.answers, id));
}

function enter(s, kind) { s.kind = kind; s.step++; s.answers = {}; s.cut = 0; }

export function startTurn(s, online, rnd) {
  s.turn++;
  // Someone who isn't here loses the turn, if a later turn belongs to someone who is.
  if (s.schedule.slice(s.turn).some((id) => online.includes(id))) {
    while (!online.includes(s.schedule[s.turn])) s.turn++;
  }
  if (s.turn >= s.schedule.length) { // midnight: open everything, best gift first, worst last
    const value = (id) => gift(boxOf(s, id).gift).value;
    s.turn = s.schedule.length; s.cur = null;
    s.reveal = mix(s.seats.map((p) => p.id), rnd).sort((a, b) => value(b) - value(a));
    enter(s, 'swore'); return;
  }
  const active = s.schedule[s.turn];
  const others = s.seats.map((p) => p.id).filter((id) => id !== active);
  const fresh = others.length >= 3 ? others.filter((id) => id !== s.last) : others;
  const here = fresh.filter((id) => online.includes(id));
  s.cur = { active, targets: here.length ? here : fresh, target: null, choices: [], claim: null, pitch: Math.floor(rnd() * 1e6), out: null };
  enter(s, 'pick');
}

// The true gift and one other from each third of the value range.
export function claimChoices(trueId, rnd) {
  const rest = GIFTS.filter((g) => g.id !== trueId).sort((a, b) => b.value - a.value);
  const third = Math.ceil(rest.length / 3);
  return mix([trueId, ...[0, 1, 2].map((i) => pickOne(rest.slice(i * third, (i + 1) * third), rnd).id)], rnd);
}

export function judge(s) {
  const { active, target, claim } = s.cur;
  const truth = boxOf(s, active).gift === claim;
  const call = s.answers[target] || 'swap';
  const delta = {};
  const add = (id, n) => { delta[id] = (delta[id] || 0) + n; };
  if (call === 'bluff') {
    if (truth) add(target, WRONG); else { add(target, CAUGHT); add(active, LIAR); }
  } else if (!truth) add(active, SOLD);
  const bets = Object.entries(s.answers).filter(([id]) => id !== target);
  const winners = bets.filter(([, b]) => (b === 'true') === truth).map(([id]) => id);
  winners.forEach((id) => add(id, BET));
  return { truth, call, asleep: !s.answers[target], delta, winners, bets: bets.length };
}

function applyOutcome(s) {
  const { active, target, out } = s.cur;
  for (const [id, n] of Object.entries(out.delta)) s.points[id] += n;
  out.winners.forEach((id) => { s.stats[id].bets++; });
  const a = s.stats[active], t = s.stats[target];
  if (out.truth) a.honest++; else a.lies++;
  if (out.call === 'bluff') {
    if (!out.truth) t.right++;
  } else {
    if (!out.truth) { a.sold++; t.fooled++; }
    [s.holds[active], s.holds[target]] = [s.holds[target], s.holds[active]];
  }
}

export const worth = (s, id) => gift(boxOf(s, id).gift).value;

// The current phase is over (answers in, time out, or Skip): move to the next one.
export function advance(s, online, rnd) {
  const c = s.cur;
  switch (s.kind) {
    case 'peek': case 'result': startTurn(s, online, rnd); break;
    case 'pick':
      c.slow = !s.answers[c.active];
      c.target = s.answers[c.active] || pickOne(c.targets, rnd);
      s.last = c.target;
      c.choices = claimChoices(boxOf(s, c.active).gift, rnd);
      enter(s, 'claim'); break;
    case 'claim':
      c.claim = s.answers[c.active] || pickOne(c.choices, rnd);
      boxOf(s, c.active).said = { gift: c.claim, by: c.active }; // the box remembers the last claim
      enter(s, 'decide'); break;
    case 'decide': c.out = judge(s); enter(s, 'drum'); break;
    case 'drum': applyOutcome(s); enter(s, 'result'); break;
    case 'swore': s.open++; enter(s, 'open'); break;
    case 'open': enter(s, s.open < s.reveal.length ? 'swore' : 'done'); break;
    default:
  }
}

export function seconds(s) {
  const last = s.reveal.length - (s.kind === 'swore' ? 1 : 0) === s.open, many = s.seats.length > 6;
  if (s.kind === 'swore') return last ? 4 : many ? 2 : 2.6;
  if (s.kind === 'open') return last ? 8 : many ? 2.8 : 3.6;
  if (s.kind === 'claim' && s.cur.slow) return 7;   // nobody waits twice for the same sleeper
  return SECS[s.kind] || 1;
}

// Score on show: points, plus the gifts opened so far.
export const shown = (s, id) => s.points[id] + (s.reveal.slice(0, s.open).includes(id) ? worth(s, id) : 0);

// Whose box is on the TV in the finale.
const onStage = (s) => s.reveal[s.kind === 'swore' ? s.open : Math.max(0, s.open - 1)];
const nameOf = (s, id) => s.seats.find((p) => p.id === id)?.name || '?';
const names = (s, ids) => ids.map((id) => nameOf(s, id));

// Everything one phone may know. Its own gift is the only real gift in here.
export function viewFor(s, id) {
  const v = { phase: phaseOf(s), kind: s.kind };
  const c = s.cur, box = boxOf(s, id);
  v.score = shown(s, id);
  v.mine = { gift: box.gift, paper: box.paper };
  const opts = asks(s, id);
  const answered = Object.hasOwn(s.answers, id);
  if (answered) v.picked = s.answers[id];
  if (c) { v.active = nameOf(s, c.active); v.role = id === c.active ? 'active' : id === c.target ? 'target' : 'bettor'; }
  if (!opts || answered) { v.waitFor = missing(s); v.react = !['drum', 'peek'].includes(s.kind) && !(s.kind === 'decide' && v.role === 'active'); } // the one talking needs the room
  if (c && c.target) v.target = nameOf(s, c.target);
  if (opts) v.options = opts;
  if (s.kind === 'pick' && opts) v.targets = opts.map((t) => ({ id: t, name: nameOf(s, t), paper: boxOf(s, t).paper }));
  if (s.kind === 'decide') { v.claim = c.claim; if (id === c.active) v.pitch = c.pitch; }
  if (s.kind === 'result') {
    v.truth = c.out.truth; v.call = c.out.call; v.delta = c.out.delta[id] || 0;
    v.fresh = c.out.call === 'swap' && v.role !== 'bettor';
  }
  if (s.kind === 'swore' || s.kind === 'open') { v.opened = s.reveal.slice(0, s.open).includes(id); v.now = onStage(s) === id; v.worth = v.opened ? worth(s, id) : 0; }
  v.turn = turnSign(s, id, v);
  return v;
}

export const missing = (s) => s.seats.filter((p) => asks(s, p.id) && !Object.hasOwn(s.answers, p.id)).map((p) => p.id);

// The strip on top of the phone: what this person does now, in a few words.
function turnSign(s, id, v) {
  const t = (icon, text, you = false) => ({ icon, text, you }), done = v.picked !== undefined;
  switch (s.kind) {
    case 'peek': return done ? t('🤫', 'Don’t tell anyone!') : t('🎁', 'Peek at your gift!', true);
    case 'pick': return v.role === 'active' ? t('👉', 'Pick someone!', true) : t('😇', `${v.active} is picking…`);
    case 'claim': return v.role === 'active' ? t('🤥', 'Truth or lie?', true) : v.role === 'target' ? t('😬', 'You’re getting a gift!') : t('👂', `${v.active} and ${v.target}`);
    case 'decide': return v.role === 'active' ? t('📣', 'Say it out loud!', true) : done ? t('🔒', 'Locked in!') : v.role === 'target' ? t('🎁', 'Swap or call it?', true) : t('🤔', 'True or lie?', true);
    case 'drum': return t('🥁', 'And the truth is…');
    case 'result': return v.fresh ? t('🎁', 'You have a new box!', true) : t(v.truth ? '✅' : '🤥', v.truth ? 'It was true!' : 'It was a lie!');
    case 'swore': return v.now ? t('🎁', 'Your box!', true) : t('🕛', 'Midnight! Open the boxes!');
    case 'open': return v.now ? t('🎁', 'This is yours!', true) : t('🕛', 'Midnight! Open the boxes!');
    default: return t('🏁', 'All open!');
  }
}

// One funny line per player for the podium.
export function finalScores(s) {
  const top = (f, min) => {
    const best = Math.max(min, ...s.seats.map((p) => f(s.stats[p.id])));
    return s.seats.filter((p) => f(s.stats[p.id]) === best).map((p) => p.id);
  };
  const gifts = s.seats.map((p) => worth(s, p.id));
  const liars = top((t) => t.sold, 1), sharp = top((t) => t.right * 2 + t.bets, 2), fooled = top((t) => t.fooled, 1);
  const count = {}, offset = parseInt(s.g, 36) || 0;
  return s.seats.map((p, i) => {
    const w = gifts[i], st = s.stats[p.id], why = [];
    if (w <= -100 && w === Math.min(...gifts)) why.push('awful');
    if (w >= 100 && w === Math.max(...gifts)) why.push('rich');
    if (liars.includes(p.id)) why.push('liar');
    if (sharp.includes(p.id)) why.push('sharp');
    if (fooled.includes(p.id)) why.push('fooled');
    if (st.honest > 1 && !st.lies) why.push('honest');
    why.push('plain');
    const key = why.find((k) => !count[k]) || why[0];
    count[key] = (count[key] || 0) + 1;
    const lines = NOTES[key];
    return { playerId: p.id, score: s.points[p.id] + w, note: lines[(offset + count[key]) % lines.length] };
  });
}

// Test bench: a random legal message, or null.
export function bot(view, rng) {
  if (!view || !Array.isArray(view.options) || view.picked !== undefined) return null;
  return { phase: view.phase, pick: pickOne(view.options, rng) };
}

/* ---------------------------------------------------------------- drawing */
// The look: a living room at midnight, wrapped boxes, and light that comes out when a lid flies off.

// h('div.big', {style, onclick, ...}, children...)  Strings always become text nodes.
function h(tag, props, ...kids) {
  const [t, ...cls] = tag.split('.');
  const e = document.createElement(t);
  if (cls.length) e.className = cls.join(' ');
  for (const [k, v] of Object.entries(props || {})) {
    if (k === 'style') for (const [a, b] of Object.entries(v)) e.style.setProperty(a, b);
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) e.setAttribute(k, v === true ? '' : v);
  }
  e.append(...kids.flat().filter((x) => x != null && x !== false && x !== ''));
  return e;
}
const uri = (svg) => 'data:image/svg+xml,' + encodeURIComponent(svg);
const cache = new Map();
const once = (key, make) => { if (!cache.has(key)) cache.set(key, uri(make())); return cache.get(key); };
const img = (cls, src) => h('img.' + cls, { src, alt: '', draggable: 'false' });
const giftImg = (id) => img('rg-art', once('g' + id, () => gift(id).art));

// Ten papers and a spare: [paper colour, ink, ribbon, pattern tile (40x40)]
const WRAP = [
  ['#2b3a86', '#ffffff', '#ffcf4a', '<path d="M-10 10L10-10M0 40L40 0M30 50L50 30" stroke="I" stroke-width="7"/>'],
  ['#1f7a4d', '#ffffff', '#ffcf4a', '<circle cx="10" cy="10" r="5.5" fill="I"/><circle cx="30" cy="30" r="5.5" fill="I"/>'],
  ['#e0aa62', '#7a4316', '#2b3a86', '<path d="M20 5l4 10h10l-8 7 3 11-9-7-9 7 3-11-8-7h10z" fill="I"/>'],
  ['#ffffff', '#c22436', '#1f7a4d', '<path d="M0 8H40M0 28H40" stroke="I" stroke-width="7"/>'],
  ['#ffcf4a', '#c22436', '#2b3a86', '<path d="M0 30L10 12L20 30L30 12L40 30" fill="none" stroke="I" stroke-width="6"/>'],
  ['#5aa9e0', '#ffffff', '#ffffff', '<path d="M20 5V35M7 12L33 28M33 12L7 28" stroke="I" stroke-width="4.5" stroke-linecap="round"/>'],
  ['#6b3a86', '#ffcf4a', '#ffffff', '<path d="M0 0H20V20H0zM20 20H40V40H20z" fill="I" opacity=".8"/>'],
  ['#f08a3c', '#fff1d6', '#1f7a4d', '<path d="M10 0V40M30 0V40" stroke="I" stroke-width="3"/><path d="M0 10H40" stroke="I" stroke-width="9" opacity=".6"/>'],
  ['#a8e0bd', '#1f7a4d', '#2b3a86', '<path d="M20 4L31 20H25L34 33H6L15 20H9z" fill="I"/>'],
  ['#2c2c34', '#ffffff', '#a9d6f5', '<path d="M20 32C6 22 8 11 14 11C18 11 20 15 20 16C20 15 22 11 26 11C32 11 34 22 20 32z" fill="I"/>'],
  ['#c2243a', '#ffffff', '#ffcf4a', '<path d="M12 14c0-12 16-12 16 0 0 7-8 6-8 13M20 34v1" fill="none" stroke="I" stroke-width="5" stroke-linecap="round"/>'], // nobody's: only for pictures
];
const INK = '#1c2350';
const tileSvg = (paper) => {
  const [base, ink, , tile] = WRAP[paper % WRAP.length];
  return `<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40" viewBox="0 0 40 40"><rect width="40" height="40" fill="${base}"/>${tile.replaceAll('"I"', `"${ink}"`)}</svg>`;
};
const paperUrl = (paper) => `url("${once('t' + paper, () => tileSvg(paper))}")`;
const defs = (paper) => `<defs><pattern id="p" width="40" height="40" patternUnits="userSpaceOnUse">${tileSvg(paper).replace(' xmlns="http://www.w3.org/2000/svg"', '')}</pattern></defs>`;
const bow = (c) => `<g fill="${c}" stroke="${INK}" stroke-width="4" stroke-linejoin="round"><path d="M100 50C70 48 46 38 54 19C62 2 92 18 100 50C108 18 138 2 146 19C154 38 130 48 100 50z"/><circle cx="100" cy="46" r="11"/></g>`;
const boxPart = (paper, lid) => {
  const r = WRAP[paper % WRAP.length][2];
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 200">${defs(paper)}<g stroke="${INK}" stroke-width="5" stroke-linejoin="round">` + (lid
    ? `<path d="M14 54H186V92H14z" fill="url(#p)"/><path d="M86 54H114V92H86z" fill="${r}"/></g><g transform="translate(0 2)">${bow(r)}</g>`
    : `<path d="M26 88H174V197H26z" fill="url(#p)"/><path d="M86 88H114V197H86z" fill="${r}"/><path d="M26 88H174V102H26z" fill="${INK}" stroke="none" opacity=".25"/></g>`) + '</svg>';
};
// A wrapped box. .open lets the lid fly and the light out; what is inside rises.
const boxImg = (box, cls = '', inside) => h('div.bx' + cls, null, h('div.rays'), img('body', once('b' + box.paper, () => boxPart(box.paper, false))), inside && giftImg(inside), img('lid', once('l' + box.paper, () => boxPart(box.paper, true))));
const sticker = (n) => h('span.price' + (n < 0 ? '.bad' : ''), null, money(n));
const minus = (n) => String(n).replace('-', '−');

/* --------------------------------------------------------------------- TV */

const AT = { swap: 2500, bluff: 1200 }; // ms after the stamp until the points show, on the TV and on the phones
const BULBS = ['#ffcf4a', '#ff5d6c', '#3ddc84', '#8fd0ff'];
const roomSvg = () => {
  const bulbs = Array.from({ length: 21 }, (_, i) => { const x = i * 80 + 20, y = 20 + 34 * Math.sin(((i % 5) / 4) * Math.PI); return `<g><circle cx="${x}" cy="${y + 12}" r="17" fill="${BULBS[i % 4]}" opacity=".25"/><circle cx="${x}" cy="${y + 12}" r="9" fill="${BULBS[i % 4]}"/></g>`; }).join('');
  const cord = 'M20 20' + Array.from({ length: 4 }, (_, i) => `q160 68 320 0q40 0 80 0`).join('');
  const snow = Array.from({ length: 16 }, (_, i) => `<circle cx="${1130 + (i * 67) % 210}" cy="${110 + (i * 41) % 230}" r="${3 + i % 3}" fill="#fff"/>`).join('');
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 900" preserveAspectRatio="xMidYMid slice">
  <path d="M0 0H1600V640H0z" fill="#1d2a6b"/><path d="M80 0V640M240 0V640M400 0V640M560 0V640M720 0V640M880 0V640M1040 0V640M1200 0V640M1360 0V640M1520 0V640" stroke="#24337c" stroke-width="26"/>
  <path d="M0 640H1600V900H0z" fill="#6b3421"/><path d="M0 700H1600M0 780H1600M240 640V700M900 640V700M560 700V780M1240 700V780M340 780V900M1000 780V900" stroke="#532616" stroke-width="7"/><path d="M0 622H1600V646H0z" fill="#f4e9d8" stroke="${INK}" stroke-width="6"/>
  <ellipse cx="800" cy="790" rx="640" ry="86" fill="#c2243a" stroke="${INK}" stroke-width="7"/><ellipse cx="800" cy="790" rx="560" ry="66" fill="none" stroke="#ffcf4a" stroke-width="7" stroke-dasharray="26 16"/>
  <g><path d="M1110 86H1360V350H1110z" fill="#0d1440" stroke="#f4e9d8" stroke-width="20"/><circle cx="1290" cy="160" r="38" fill="#fff3c4"/>${snow}<path d="M1235 86V350M1110 218H1360" stroke="#f4e9d8" stroke-width="12"/><path d="M1090 350H1380" stroke="#f4e9d8" stroke-width="26" stroke-linecap="round"/></g>
  <g stroke="${INK}" stroke-width="7" stroke-linejoin="round"><path d="M128 560H172V650H128z" fill="#532616"/><path d="M150 150L70 300H108L40 430H86L10 570H290L214 430H260L192 300H230z" fill="#1f7a4d"/><path d="M150 118l11 24 26 3-19 18 5 26-23-13-23 13 5-26-19-18 26-3z" fill="#ffcf4a"/></g>${[[118, 280, 0], [176, 330, 1], [96, 410, 2], [190, 450, 3], [130, 500, 1], [60, 540, 0], [230, 540, 2]].map(([x, y, c]) => `<circle cx="${x}" cy="${y}" r="13" fill="${BULBS[c]}"/>`).join('')}
  <path d="${cord}" fill="none" stroke="${INK}" stroke-width="5"/>${bulbs}</svg>`;
};

const inked = (tag, text, max, min) => h(tag + '.inked.fit', { 'data-fit': max + ' ' + min }, h('span', null, text));
const face = (p, cls = '') => h('span.av' + cls, { style: { '--c': p.color } }, p.avatar);
const bubble = (from, g, text) => h('div.bubble' + (from ? '.' + from : ''), null, g ? giftImg(g.id) : h('div.mystery', null, '?'), h('div.words', null, inked('div.what', text, 6.4, 3)), g && sticker(g.value));
// One of the two people in a trade: their animal, their box, their name.
const actor = (p, box, side, cls = '') => h('div.actor.' + side + cls, null, face(p), boxImg(box), h('div.nm', null, p.name));

function createStage(root, ctx) {
  const stage = h('div.scene'), el = h('div.rgh', null, img('room', once('room', roomSvg)), h('div.night'), stage);
  root.replaceChildren(el);
  let token = 0, timers = [];
  const seat = (s, id) => s.seats.find((p) => p.id === id);
  // something a moment later, unless the screen has moved on
  const later = (ms, fn) => { const t = token; timers.push(setTimeout(() => { if (t === token && el.isConnected) fn(); }, ms)); };

  // Shrink text until it fits its box. Sizes are in rem, so they follow the screen.
  const fit = (e) => {
    const [max, min] = e.dataset.fit.split(' ').map(Number);
    for (let f = max; ; f -= 0.2) {
      e.style.setProperty('--f', f.toFixed(2));
      const slack = parseFloat(getComputedStyle(e).fontSize) * 0.25; // letters may poke out of a tight line
      if (f <= min || (e.scrollWidth <= e.clientWidth + 1 && e.scrollHeight <= e.clientHeight + slack)) return;
    }
  };

  // everyone's box in the finale, with what was in it and the score so far
  function shelf(s) {
    return h('div.rg-shelf', null, s.seats.map((p) => {
      const box = boxOf(s, p.id), opened = s.reveal.slice(0, s.open).includes(p.id), now = p.id === onStage(s);
      return h('div.tile' + (now ? '.hot' : '') + (s.kind === 'open' && now ? '.late' : ''), { 'data-id': p.id }, h('div.pic', null, opened ? giftImg(box.gift) : boxImg(box)), face(p), h('b.pts', null, minus(shown(s, p.id))));
    }));
  }

  function opening(s) {
    const id = onStage(s), p = seat(s, id), box = boxOf(s, id), g = gift(box.gift), open = s.kind !== 'swore';
    const last = s.seats.length - (open ? 0 : 1) === s.open, claim = box.said && gift(box.said.gift), liar = box.said && seat(s, box.said.by), honest = claim && claim.id === g.id;
    return [
      h('div.grand' + (open ? '.open' : ''), null, boxImg(box, open ? '.open' : '.wobble', open && g.id), h('div.owner', null, face(p), h('div.nm', null, p.name)), open && sticker(g.value)),
      h('div.tells', null,
        open ? h('div.found', null, inked('div.what', last ? `${p.name} is stuck with it!` : capital(g.name) + '!', 6.6, 3.4), h('p', null, g.line)) : inked('div.what', last ? 'One box left…' : `What did ${p.name} get?`, 7, 3.6),
        claim && h('div.sworn', null, face(liar), h('div', null, h('small', null, `${liar.name} said`), h('b', null, claim.name)), giftImg(claim.id), open && h('em' + (honest ? '.true' : '.lie'), null, honest ? 'True' : 'Lie'))),
      shelf(s),
    ];
  }

  function scene(s, still) {
    const c = s.cur, A = c && seat(s, c.active), T = c && c.target && seat(s, c.target), a = c && boxOf(s, c.active), t = T && boxOf(s, c.target);
    switch (s.kind) {
      case 'peek': return [h('div.lurk', null, h('div.grand.open', null, boxImg({ paper: PAPERS }, '.open', 'fruitcake'), sticker(-200)), inked('div.what', 'Who has the fruitcake?', 7.6, 5))];
      case 'pick': {
        const lead = Math.max(...Object.values(s.points));
        return [s.seats.length <= 6 && h('div.askwho', null, inked('div.what', 'Who gets a gift?', 6.4, 4)), h('div.lineup' + (s.seats.length > 6 ? '.many' : ''), { style: { '--n': s.seats.length - 1 } }, s.seats.filter((p) => p.id !== c.active).map((p, i) =>
          h('div.cand' + (c.targets.includes(p.id) ? '' : '.no'), { style: { '--i': i } }, lead > 0 && s.points[p.id] === lead && h('span.crown', null, '👑'), face(p), boxImg(boxOf(s, p.id)), h('div.nm', null, p.name), h('b.pts', null, minus(s.points[p.id])))))];
      }
      case 'claim': return [actor(A, a, 'l'), actor(T, t, 'r', '.nervous'), bubble('l.dots', null, 'It’s…')];
      case 'decide': return [actor(A, a, 'l', '.talks'), actor(T, t, 'r', '.nervous'), bubble('l', gift(c.claim), `It’s ${gift(c.claim).name}!`), h('div.signs', null, h('b.swap', null, '🔄 Swap?'), h('b.liar', null, '🤥 Liar?'))];
      case 'drum': return [actor(A, a, 'l', '.shake'), actor(T, t, 'r'), bubble('l', gift(c.claim), `It’s ${gift(c.claim).name}!`), h('div.call.' + c.out.call, null, inked('div.what', c.out.call === 'bluff' ? 'Liar!' : c.out.asleep ? 'Zzz… swap!' : 'Swap!', 8.4, 4.4))];
      case 'result': {
        const o = c.out, swap = o.call === 'swap', why = (p) => { const d = o.delta[p.id] || 0; return d ? h('div.why' + (d < 0 ? '.down' : ''), { style: { '--at': AT[o.call] / 1000 + 's' } }, h('b', null, money(d)), p === A ? (d > 0 ? 'Fooled them' : 'Caught lying') : d > 0 ? 'Caught a liar' : 'Wrong call') : null; };
        const act = (p, box, side) => { const n = actor(p, box, side, swap && !still ? '.trade' : ''); const w = why(p); if (w) n.append(w); return n; };
        const [x, y] = swap && !still ? [t, a] : [a, t]; // a swap starts with the old boxes, then they fly
        return [act(A, x, 'l'), act(T, y, 'r'), bubble('l', gift(c.claim), `It’s ${gift(c.claim).name}!`), h('div.stamp' + (o.truth ? '.true' : '.lie'), null, o.truth ? 'True' : 'Lie'),
          h('div.headline', null, inked('div.what', swap ? (o.truth ? 'Honest!' : 'Fooled!') : o.truth ? 'Oops, true!' : 'Busted!', 8, 5)),
          o.winners.length > 0 && h('div.right', { style: { '--at': AT[o.call] / 1000 + 0.7 + 's' } }, h('span.ear', null, '🎯'), h('b', null, money(BET)), o.winners.map((id) => face(seat(s, id))))];
      }
      default: return opening(s);
    }
  }

  return {
    draw(s, on, still) {
      token++; timers.forEach(clearTimeout); timers = [];
      const c = s.cur, fin = FINALE.includes(s.kind), last = fin && s.seats.length - (s.kind === 'swore' ? 1 : 0) === s.open, who = c ? c.active : fin && s.kind !== 'done' ? onStage(s) : null;
      el.className = 'rgh' + (still ? ' still' : '') + (last ? ' doom' : '') + (s.kind === 'swore' || s.kind === 'open' ? ' finale' : '');
      el.dataset.kind = s.kind;
      stage.replaceChildren(...scene(s, still).filter(Boolean));
      stage.querySelectorAll('.fit').forEach(fit);
      ctx.hud?.(fin ? null : { who, round: c ? s.turn + 1 : 0, of: c ? s.schedule.length : 0,
        verb: { peek: 'Peek!', pick: 'Pick!', claim: 'Hmm…', decide: 'Convince them!', swore: 'Open it!', open: 'Open it!' }[s.kind] });
      this.marks(s, on);
      if (still) return;
      if (s.kind === 'pick') { const p = seat(s, c.active), end = s.turn === s.schedule.length - 1; ctx.fx?.splash({ title: p.name + '!', sub: end ? 'Last turn!' : '', people: [p], tone: p.color, ms: end ? 1500 : 1000 }); }
      if (s.kind === 'swore' && !s.open) ctx.fx?.splash({ title: 'Midnight!', sub: 'Open the boxes!', people: [{ color: '#fff', avatar: '🕛' }], tone: '#ffcf4a', ms: 1300 });
      if (s.kind === 'result') {
        const o = c.out, at = AT[o.call];
        if (o.call === 'swap') { later(900, () => { stage.querySelectorAll('.trade').forEach((n) => n.classList.add('fly')); ctx.sound('whoosh'); }); later(1900, () => ctx.sound('thud')); }
        later(at, () => { if (o.delta[c.active] || o.delta[c.target]) ctx.sound('score'); });
        later(at + 700, () => { if (o.winners.length) ctx.sound('score'); });
      }
    },
    marks(s, on) { ctx.waitFor?.(missing(s).filter((id) => on.includes(id))); },
    destroy() { token++; timers.forEach(clearTimeout); el.remove(); },
  };
}

export function createHost(ctx) {
  const rnd = () => ctx.rng();
  let s = null, timer = null, paused = false, dead = false, sent = {};
  const stage = typeof document !== 'undefined' && ctx.root ? createStage(ctx.root, ctx) : null;
  const left = {}; // when each missing phone went away
  const here = () => ctx.players().filter((p) => p.connected).map((p) => p.id);
  // A phone that locks for a moment still counts as here for GRACE seconds.
  function online() {
    const now = Date.now(), on = here();
    for (const { id } of s.seats) { if (on.includes(id)) delete left[id]; else left[id] ??= now; }
    return s.seats.map((p) => p.id).filter((id) => !left[id] || now - left[id] < GRACE * 1000);
  }

  function push() {
    for (const { id } of s.seats) {
      const v = viewFor(s, id), j = JSON.stringify(v);
      if (sent[id] !== j) { sent[id] = j; ctx.setView(id, v); }
    }
  }

  function begin(secs, still) {
    timer?.stop();
    timer = null;
    if (s.kind !== 'done') {
      timer = ctx.timer(secs, next, { show: s.seats.some((p) => asks(s, p.id)), think: s.seats.some((p) => asks(s, p.id)) }); // the base draws the countdown
      if (!still) s.full = timer.remaining(); // longer than SECS when the TV is set to long timers
      if (paused) timer.pause();
    }
    stage?.draw(s, here(), still);
    push();
    ctx.save();
    if (s.kind === 'done') ctx.end(finalScores(s));
  }

  function next() {
    if (dead || !s || s.kind === 'done') return;
    advance(s, online(), rnd);
    noise();
    begin(seconds(s));
  }
  function shorten(secs) {
    const old = timer.remaining();
    if (secs > old - 0.3) return;
    s.cut += old - secs;
    timer.stop();
    timer = ctx.timer(secs, next);
    ctx.save();
  }
  function maybeNext() {
    if (dead || !s || paused || !timer) return;
    const on = online();
    if ((s.kind === 'pick' || s.kind === 'claim') && on.length && !on.includes(s.cur.active)) { // left on their own turn
      startTurn(s, on, rnd);
      noise();
      begin(seconds(s));
      return;
    }
    const all = complete(s, on);
    if (s.kind !== 'decide') { if (all) next(); return; }
    const floor = PITCH - Math.max(0, (s.full || SECS.decide) - s.cut - timer.remaining());   // let them finish the pitch
    if (all) { if (floor <= 0) next(); else shorten(floor); }
    else if (Object.hasOwn(s.answers, s.cur.target)) shorten(Math.max(HANGING, floor));
  }
  const recheck = setInterval(maybeNext, 1000); // someone may have been gone long enough by now

  function noise() {
    const g = s.kind === 'open' && gift(boxOf(s, onStage(s)).gift), last = s.open === s.seats.length;
    const name = { pick: 'turn', claim: 'pop', decide: 'boing', drum: 'drum', swore: s.open === s.seats.length - 1 ? 'drum' : 'tick',
      result: s.cur?.out && (s.cur.out.truth ? 'ding' : 'buzz'), open: g && (last ? 'sad' : g.value >= 175 ? 'fanfare' : g.value < 0 ? 'buzz' : 'reveal') }[s.kind];
    if (name) ctx.sound(name);
  }

  return {
    start() {
      let used = [];
      try { const u = JSON.parse(localStorage.getItem(USED)); if (Array.isArray(u)) used = u; } catch { /* no storage */ }
      s = newGame(ctx.players(), rnd, used);
      const now = s.boxes.map((b) => b.gift);
      try { localStorage.setItem(USED, JSON.stringify([...used.filter((id) => byId.has(id) && !now.includes(id)), ...now])); } catch { /* no storage */ }
      begin(seconds(s));
    },
    onMessage(id, msg) {
      if (dead || !s || !msg || typeof msg !== 'object' || msg.phase !== phaseOf(s)) return;
      if (!answer(s, id, msg.pick)) return;
      stage?.marks(s, here());
      push();
      ctx.save();
      maybeNext();
    },
    onPlayers() {
      if (dead || !s) return;
      stage?.marks(s, here());
      push();
      maybeNext();
    },
    skip() { if (s && !dead) next(); },
    pause() { paused = true; timer?.pause(); },
    resume() { paused = false; timer?.resume(); maybeNext(); },
    snapshot() { return s && { ...JSON.parse(JSON.stringify(s)), left: timer ? timer.remaining() : 0 }; },
    restore(state) {
      s = JSON.parse(JSON.stringify(state));
      sent = {};
      begin(Math.max(1, Number(s.left) || 0), true);
    },
    destroy() { dead = true; clearInterval(recheck); timer?.stop(); stage?.destroy(); },
  };
}

/* ------------------------------------------------------------------ phone */

export function createPlayer(ctx) {
  let lateTill = 0; // the phone waits until the TV has shown it
  let view = null, json = '', local = null, peeking = false, peeked = false, peekKey = '', closeId = 0;
  const el = h('div.rgp');
  ctx.kit?.reset?.();
  ctx.root.replaceChildren(el);

  function pick(id) {
    if (!view?.options?.includes(id) || view.picked !== undefined || local) return;
    local = { phase: view.phase, pick: id };
    ctx.vibrate?.(25);
    ctx.send({ phase: view.phase, pick: id });
    draw();
  }
  function togglePeek() {
    const redraw = () => el.querySelector('.peek')?.replaceWith(peekPanel());
    peeking = !peeking; el.classList.remove('late');
    clearTimeout(closeId);
    if (peeking) closeId = setTimeout(() => { peeking = false; redraw(); }, 6000); // covers itself up again
    if (peeked) redraw(); else { peeked = true; draw(); }
    ctx.vibrate?.(10);
  }

  // Your own box: big when there is nothing else to do, a strip at the bottom when there is.
  function peekPanel() {
    const g = gift(view.mine.gift), big = roomy();
    return h('button.peek' + (big ? '.bigbox' : '') + (peeking ? '.open' : '') + (view.fresh && !peeking ? '.fresh' : ''), { type: 'button', onclick: togglePeek, 'aria-label': 'Look into your box' },
      boxImg(view.mine, peeking ? '.open' + (view.opened && !view.now ? '.rest' : '') : '', peeking && g.id), peeking && sticker(g.value),
      h('b.label', null, peeking ? capital(g.name) : view.fresh ? 'New box! Peek' : big ? 'Tap to peek' : 'Your box: tap to peek'));
  }

  const chosen = () => view.picked ?? local?.pick;
  const roomy = () => (!view.options && !(view.kind === 'decide' && view.role === 'active')) || (view.kind === 'peek') || (view.kind === 'pick' && chosen() !== undefined);
  const button = (id, cls, ...kids) => {
    const c = chosen();
    return h('button.opt' + cls + (c === id ? '.chosen' : c !== undefined ? '.other' : ''), {
      type: 'button', disabled: c !== undefined, onclick: () => pick(id),
    }, ...kids);
  };
  const says = (g, who) => h('div.says', null, giftImg(g.id), sticker(g.value), h('p', null, `${who}: “It’s ${g.name}!”`));

  function body() {
    const v = view, c = chosen();
    switch (v.kind) {
      case 'peek': return [peeked && c === undefined && button('ok', '.huge.go', '👍 Got it')];
      case 'pick': return v.role === 'active' && c === undefined ? [h('div.targets' + (v.targets.length > 4 ? '.two' : ''), null, v.targets.map((t) => button(t.id, '.slip', boxImg(t), h('span', null, t.name))))] : [];
      case 'claim': return v.role === 'active' ? [h('h1', null, `Tell ${v.target}: “It’s…`), h('div.claims', null, v.options.map((id) => button(id, '.slip', giftImg(id), h('span', null, gift(id).name), id === v.mine.gift ? h('small.truth', null, 'true') : null, sticker(gift(id).value))))] : [];
      case 'decide': {
        const g = gift(v.claim);
        if (v.role === 'active') return [h('div.shoutit', null, giftImg(g.id), h('h1', null, `“It’s ${g.name}!”`)), h('p.pitch', null, h('span', null, '🎭'), h('span', null, capital(pitchText(v.pitch))))];
        if (v.role === 'target') return [says(g, v.active), button('swap', '.huge.swap', h('i', null, '🔄'), h('span', null, 'Swap boxes')),
          button('bluff', '.huge.liar', h('i', null, '🤥'), h('span', null, 'Liar!', h('small', null, `Right ${money(CAUGHT)}, wrong ${money(WRONG)}`)))];
        return [says(g, v.active), h('div.bets', null, button('true', '.huge.yes', h('i', null, '✓'), h('span', null, 'True')), button('lie', '.huge.no', h('i', null, '✗'), h('span', null, 'Lie')))];
      }
      case 'drum': return [h('div.wow', null, '🥁')];
      case 'result': {
        const why = v.role === 'bettor' ? (v.delta ? 'You guessed right!' : 'You guessed wrong') : v.role === 'target' ? (v.fresh ? '' : v.delta > 0 ? 'You caught a liar!' : 'It was true. You keep your box.') : v.fresh ? (v.delta > 0 ? 'They fell for it!' : 'They took it.') : v.truth ? 'They called you a liar. You keep your box.' : 'You got caught!';
        return (v.delta || why) && [h('div.res' + (v.delta < 0 ? '.down' : v.delta ? '' : '.zero'), null, v.delta ? h('b', null, money(v.delta)) : null, why && h('p', null, why))];
      }
      default: return [];
    }
  }

  function draw() {
    el.className = 'rgp k-' + view.kind;
    if (view.kind === 'swore' || view.kind === 'open' || view.kind === 'done') peeking = view.opened || view.kind === 'done'; // by then the TV has shown it
    const kids = [body()].flat(2).filter(Boolean);
    const wait = lateTill - Date.now(); // a second drawing of the same screen does not start again
    el.classList.toggle('late', wait > 0); el.style.setProperty('--late', Math.max(0, wait) / 1000 + 's');
    el.replaceChildren(h('div.points', null, `${minus(view.score)} points`), kids.length ? h('div.card', null, kids) : '', peekPanel());
  }

  return {
    onView(v) {
      const j = JSON.stringify(v);
      if (local && v.phase === local.phase && v.picked === undefined) ctx.send(local); // the TV never got the answer
      if (j === json) return; // same view again: keep the screen
      const fresh = view?.phase !== v.phase;
      json = j; view = v;
      if (fresh) lateTill = Date.now() + (v.kind === 'open' && v.now ? 900 : v.kind === 'result' ? AT[v.role === 'bettor' ? (v.call || 'swap') : v.fresh ? 'swap' : 'bluff'] + (v.role === 'bettor' ? 700 : 0) : 0);
      if (fresh) local = null;
      const key = v.mine.paper + v.mine.gift;
      if (key !== peekKey) { peekKey = key; peeking = false; }
      if (fresh && v.options && v.kind !== 'peek') ctx.vibrate?.([40, 60, 40]);
      draw();
    },
    destroy() { clearTimeout(closeId); el.remove(); },
  };
}

function pitchText(n) {
  const p = PITCHES[n % PITCHES.length];
  return p[0].toLowerCase() + p.slice(1);
}

/* --------------------------------------------------------------- tutorial */
// Mia lies, Leo falls for it. Same boxes, bubbles and stamps as the game itself.
const EX = { mia: { paper: 4, gift: 'fruitcake' }, leo: { paper: 8, gift: 'dragon' } };
const tRoom = () => img('t-room', once('room', roomSvg));
export const tutorial = {
  score: [
    { icon: '🤥', text: 'They fall for your lie', points: money(SOLD) },
    { icon: '🕵️', text: 'You catch a liar', points: money(CAUGHT) },
    { icon: '🎁', text: 'The gift you end up with', points: '−200…+250' },
  ],
  steps: [
    { say: 'Everybody gets a secret gift.', ms: 5600, draw(box, k) {
      const row = h('div.t-row', null, k.people.map((p, i) => h('div.cand.t-drop', { style: { '--i': i } }, face(p), boxImg({ paper: [4, 1, 8, 5][i] }), h('div.nm', null, p.name)))), mine = boxImg(EX.mia), phone = k.phone(k.people[0], mine);
      box.append(tRoom(), row, phone); k.sound('thud');
      k.at(1700, () => k.tap(mine, () => { mine.replaceWith(boxImg(EX.mia, '.open', 'fruitcake')); k.sound('buzz'); }));
      k.at(2900, () => phone.querySelector('.screen').append(h('b.t-yuck', null, '😱 Fruitcake!')));
    } },
    { say: 'Say what is inside. Truth or lie!', ms: 5400, draw(box, k) {
      const mia = actor(k.people[0], EX.mia, 'l', '.talks'), leo = actor(k.people[2], EX.leo, 'r');
      box.append(tRoom(), mia, leo); k.sound('pop'); mia.append(h('div.t-think', null, giftImg('fruitcake')));
      k.at(900, () => { box.append(bubble('l', gift('chocolate'), 'It’s a chocolate fountain!')); box.querySelectorAll('.fit').forEach((e) => e.style.setProperty('--f', 4.9)); k.sound('boing'); });
      k.at(2700, () => { box.append(h('div.t-fib', null, '🤥')); k.sound('pop'); });
    } },
    { say: 'Swap boxes, or call them a liar?', ms: 4600, draw(box, k) {
      const swap = h('div.opt.huge.swap', null, h('i', null, '🔄'), h('span', null, 'Swap')), phone = k.phone(k.people[2], h('div.says', null, giftImg('chocolate')), swap, h('div.opt.huge.liar', null, h('i', null, '🤥'), h('span', null, 'Liar!')));
      box.append(tRoom(), h('span.t-face', { style: { '--c': k.people[2].color } }, k.people[2].avatar), phone, h('div.t-q', null, '?')); k.sound('pop'); k.at(1800, () => k.tap(swap));
    } },
    { say: 'Fooled! Leo gets the fruitcake.', ms: 5600, draw(box, k) {
      const mia = actor(k.people[0], EX.mia, 'l', '.trade'), leo = actor(k.people[2], EX.leo, 'r', '.trade');
      box.append(tRoom(), mia, leo); k.sound('drum');
      k.at(500, () => { mia.classList.add('fly'); leo.classList.add('fly'); k.sound('whoosh'); });
      k.at(1900, () => { mia.querySelector('.bx').replaceWith(boxImg(EX.leo, '.landed')); leo.querySelector('.bx').replaceWith(boxImg(EX.mia, '.open.landed', 'fruitcake')); k.sound('buzz'); });
      k.at(2700, () => { box.append(h('div.headline', null, h('div.what.inked', { style: { '--f': 8 } }, 'Fooled!'))); k.points(mia, money(SOLD)); k.sound('score'); });
    } },
    { say: 'At the end, your gift is your score.', ms: 5200, draw(box, k) {
      const show = (p, b, id) => { const n = h('div.t-end', null, face(p), boxImg(b), h('div.nm', null, p.name)); k.at(id === 'dragon' ? 700 : 2200, () => { n.querySelector('.bx').replaceWith(boxImg(b, '.open', id)); n.append(sticker(gift(id).value)); k.sound(id === 'dragon' ? 'fanfare' : 'sad'); }); return n; };
      box.append(tRoom(), show(k.people[0], EX.leo, 'dragon'), show(k.people[2], EX.mia, 'fruitcake')); k.sound('tick');
    } },
  ],
};
