// Franken-Frame (the title people see is meta.title): a few artists each draw one part of a secret scene blind, everybody else guesses the scene.
// Top: rules (state only) and the paper art. Middle: the TV. Bottom: the phone, the bench's bot and the tutorial.
import { SCENES, TITLES, PRICES, CLASH } from './content.js';

export const meta = {
  id: 'franken-frame',
  title: 'Head, Shoulders, Oh No',
  tagline: 'Draw one part of a picture. See what it gets sewn onto.',
  minPlayers: 3,
  maxPlayers: 10,
  minutes: 9,
  howTo: [
    'Artists each draw one part of a secret scene, blind.',
    'The TV sews it together. Guess who it is and what they do!',
    'Then vote for the funniest part. Everyone gets to draw.',
  ],
  accent: '#ff93a8',
};

const ARTISTS = { 1: 1, 2: 1, 3: 2, 4: 2, 5: 3, 6: 3, 7: 3, 8: 4, 9: 3, 10: 4 };
const ROUNDS = { 3: 6, 4: 6, 5: 5, 6: 6, 7: 7, 8: 6, 9: 6, 10: 5 };  // everyone draws equally often
const SECONDS = { brief: 9, draw: 32, reveal: 1.9, who: 15, doing: 15, answer: 8, vote: 13, scores: 7, gallery: 12 };
const TIMED = ['draw', 'who', 'doing', 'vote'];   // phases where people answer, so the TV shows the countdown
const HURRY = 10;
const GRACE = 5000;            // a phone that drops out this briefly (ms) does not count as gone
const NEXT = { brief: 'draw', draw: 'reveal', reveal: 'who', who: 'doing', doing: 'answer', answer: 'vote', vote: 'scores' };
const MAX_KEPT = 7000;         // characters kept per drawing: a whole game has to fit in one snapshot
const PENS = ['#1c1424', '#d9343a', '#2f8f46', '#2467c9', '#f2b417', '#8a5a34'];
const LETTERS = ['A', 'B', 'C', 'D'];

// Where each part sits in the picture, and the marks on its edges that tell two artists where to meet.
const neck = [420, 580], waist = [380, 620];
const down = (xs, y) => xs.map(x => [x, y]);
const LAYOUTS = {
  1: { w: 1000, h: 1300, parts: { all: { name: 'Everything', x: 0, y: 0, w: 1000, h: 1300, marks: [] } } },
  2: { w: 1000, h: 1600, parts: {
    top: { name: 'Head and arms', x: 0, y: 0, w: 1000, h: 800, marks: down(waist, 800) },
    bottom: { name: 'Belly and legs', x: 0, y: 800, w: 1000, h: 800, marks: down(waist, 0) } } },
  3: { w: 1000, h: 1860, parts: {
    head: { name: 'Head', x: 0, y: 0, w: 1000, h: 620, marks: down(neck, 620) },
    middle: { name: 'Body and arms', x: 0, y: 620, w: 1000, h: 620, marks: [...down(neck, 0), ...down(waist, 620)] },
    legs: { name: 'Legs', x: 0, y: 1240, w: 1000, h: 620, marks: down(waist, 0) } } },
  4: { w: 2000, h: 1800, parts: {
    head: { name: 'Head', x: 0, y: 0, w: 1000, h: 600, marks: down(neck, 600) },
    middle: { name: 'Body and arms', x: 0, y: 600, w: 1000, h: 600, marks: [...down(neck, 0), ...down(waist, 600), [1000, 300]] },
    legs: { name: 'Legs', x: 0, y: 1200, w: 1000, h: 600, marks: [...down(waist, 0), [1000, 520]] },
    side: { name: 'Background', x: 1000, y: 0, w: 1000, h: 1800, marks: [[0, 900], [0, 1720]] } } },
};
const REVEAL = { 1: ['all'], 2: ['bottom', 'top'], 3: ['legs', 'middle', 'head'], 4: ['legs', 'side', 'middle', 'head'] };

const sceneById = id => SCENES.find(s => s.id === id) || SCENES[0];
const cap = s => s.charAt(0).toUpperCase() + s.slice(1);

function hintFor(scene, part) {
  const p = scene.parts;
  if (part === 'top') return [p.head, p.middle];
  if (part === 'bottom') return [p.legs, p.side];
  if (part === 'all') return [p.head, p.middle, p.legs];
  return [p[part]];
}

/* ---------- drawings: untrusted input ---------- */

const num = (v, lo, hi) => (Number.isFinite(v) ? Math.min(hi, Math.max(lo, Math.round(v))) : null);

function thin(pts, gap) {                       // drop points closer than `gap` to the last one kept
  const out = pts.slice(0, 2);
  for (let i = 2; i < pts.length; i += 2) {
    const last = i + 2 >= pts.length;
    if (last || Math.hypot(pts[i] - out[out.length - 2], pts[i + 1] - out[out.length - 1]) >= gap) out.push(pts[i], pts[i + 1]);
  }
  return out;
}

function cleanDrawing(raw, w, h) {
  if (!raw || typeof raw !== 'object' || !Array.isArray(raw.strokes)) return null;
  let strokes = [];
  for (const s of raw.strokes.slice(0, 400)) {
    if (!s || !Array.isArray(s.pts)) continue;
    const pts = [];
    for (let i = 0; i + 1 < Math.min(s.pts.length, 4000); i += 2) {
      const x = num(s.pts[i], 0, w), y = num(s.pts[i + 1], 0, h);
      if (x !== null && y !== null) pts.push(x, y);
    }
    if (pts.length) strokes.push({ color: PENS.includes(s.color) ? s.color : PENS[0], size: num(s.size, 4, 80) ?? 16, pts });
  }
  for (let gap = 6; JSON.stringify(strokes).length > MAX_KEPT && gap < 200; gap *= 1.5) {
    strokes = strokes.map(s => ({ ...s, pts: thin(s.pts, gap) }));
  }
  while (JSON.stringify(strokes).length > MAX_KEPT) strokes.pop();
  return { w, h, strokes };
}

const isBlank = d => !d || !d.strokes.length;

function paint(canvas, d) {
  const g = canvas.getContext('2d'), k = canvas.width / d.w;
  g.clearRect(0, 0, canvas.width, canvas.height);
  g.lineCap = g.lineJoin = 'round';
  for (const s of d.strokes) {
    const p = s.pts;
    g.strokeStyle = g.fillStyle = s.color;
    g.lineWidth = s.size * k;
    g.beginPath();
    if (p.length < 4) {
      g.arc(p[0] * k, p[1] * k, s.size * k / 2, 0, 7);
      g.fill();
      continue;
    }
    g.moveTo(p[0] * k, p[1] * k);
    for (let i = 2; i < p.length - 2; i += 2) {
      g.quadraticCurveTo(p[i] * k, p[i + 1] * k, (p[i] + p[i + 2]) / 2 * k, (p[i + 1] + p[i + 3]) / 2 * k);
    }
    g.lineTo(p[p.length - 2] * k, p[p.length - 1] * k);
    g.stroke();
  }
}

/* ---------- used scenes, so three games in a row do not repeat ---------- */

const USED = 'party:franken-frame:used';
function readUsed() {
  try { const u = JSON.parse(localStorage.getItem(USED)); return Array.isArray(u) ? u : []; } catch { return []; }
}
function writeUsed(ids) { try { localStorage.setItem(USED, JSON.stringify(ids)); } catch { /* private window */ } }

/* ---------- small DOM helpers ---------- */

const HAS_DOM = typeof document !== 'undefined';
function h(tag, cls, ...kids) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  for (const k of kids) if (k !== null && k !== undefined) e.append(k);   // strings become text nodes
  return e;
}

/* ---------- the paper workshop: the same art for the TV, the phones and the tutorial ---------- */

const SHEET = { all: '#ffd166', top: '#ffd166', head: '#ffd166', middle: '#ff93a8', bottom: '#ff93a8', legs: '#9fdcff', side: '#b9f0a8' };
const SCRAPS = ['#ffd166', '#ff93a8', '#9fdcff', '#ffffff', '#b9f0a8'];
const SHORT = { all: 'Everything', top: 'Head', head: 'Head', middle: 'Body', bottom: 'Legs', legs: 'Legs', side: 'Background' };
const NS = 'http://www.w3.org/2000/svg';
const still = () => matchMedia('(prefers-reduced-motion:reduce)').matches;

function s(tag, attrs, ...kids) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
  e.append(...kids);
  return e;
}

// A headline cut out of paper: short ones letter by letter, long ones word by word.
function cutout(text, cls = '') {
  const e = h('h1', `ff-cut ${cls}`), byLetter = text.length <= 15 && !cls;
  e.setAttribute('aria-label', text);
  let n = text.length;
  for (const word of text.split(' ')) {
    const w = h('span', 'ff-word');
    for (const bit of byLetter ? [...word] : [word]) {
      const i = h('i', `ff-c${n % 5}`, bit);
      i.style.setProperty('--p', byLetter ? SCRAPS[n % 4] : '#fff');
      i.style.setProperty('--d', `${(byLetter ? 35 : 80) * (n - text.length)}ms`);
      n++;
      w.append(i);
    }
    e.append(w, ' ');
  }
  return e;
}

function face(p, cls = '') {                      // somebody's animal as a round sticker
  const e = h('span', `ff-av ${cls}`, p?.avatar || p?.a || '');
  e.style.setProperty('--c', p?.color || p?.c || '#fff');
  return e;
}

// A small paper figure with one part in colour: what an artist has to draw.
function doll(part, withSide = part === 'side') {
  const on = { all: 'habl', top: 'ha', bottom: 'bl', head: 'h', middle: 'ab', legs: 'l', side: 's' }[part] || '';
  const bit = (k, d) => s('path', { d, class: on.includes(k) ? 'ff-on' : 'ff-off', style: `--p:${SHEET[part] || '#fff'}` });
  return s('svg', { viewBox: withSide ? '0 0 190 190' : '0 0 110 190', class: 'ff-doll', 'aria-hidden': 'true' },
    ...(withSide ? [bit('s', 'M118 186V96c-14-4-18-40 8-46 4-34 44-34 46 0 22 8 18 42 2 46v90z')] : []),
    bit('a', 'M36 66L6 96l10 14 24-20zM74 66l30 30-10 14-24-20z'), bit('l', 'M34 122h42l4 50h12v14H60l-5-40-5 40H18v-14h12z'),
    bit('b', 'M34 62h42l4 62H30z'), bit('h', 'M55 4c22 0 32 14 30 32S72 62 55 62 27 54 25 36 33 4 55 4z'),
    ...(on.includes('h') ? [s('path', { d: 'M44 28v7m22-7v7M42 46q13 9 26 0', class: 'ff-line' })] : []));
}

// Every edge where two shown parts touch.
function seams(cur, shown) {
  const P = LAYOUTS[cur.artists.length].parts, out = [];
  for (const a of shown) for (const b of shown) {
    const p = P[a], q = P[b];
    if (p.x === q.x && p.y + p.h === q.y) out.push({ a, b, x0: p.x, y0: q.y, x1: p.x + p.w, y1: q.y });
    if (p.x + p.w === q.x && a !== b) out.push({ a, b, x0: q.x, y0: p.y, x1: q.x, y1: p.y + p.h });
  }
  return out;
}

function sheet(a, cur, who) {                     // one artist's drawing on its own piece of paper
  const p = LAYOUTS[cur.artists.length].parts[a.part], box = h('div', 'ff-sheet'), d = cur.drawings[a.id];
  box.style.setProperty('--p', SHEET[a.part]);
  box.style.setProperty('--ar', p.w / p.h);
  if (isBlank(d)) { box.append(h('span', 'ff-blank', '💤', h('small', '', who?.(a.id) || ''))); return box; }
  const cv = h('canvas');
  cv.width = p.w * 0.8; cv.height = p.h * 0.8;
  paint(cv, d);
  box.append(cv);
  return box;
}

// The creature: sheets sewn along their seams, with eyes on its top edge and paper feet, so it never covers a drawing.
function monster(cur, { shown = cur.artists.map(a => a.part), who = null, alive = true, ghost = false } = {}) {
  const L = LAYOUTS[cur.artists.length], pic = h('div', 'ff-pic'), mon = h('div', `ff-mon${alive ? ' ff-alive' : ''}${cur.artists.length === 4 ? ' ff-four' : ''}`);
  mon.style.setProperty('--ar', L.w / L.h);
  const put = (e, p) => { Object.assign(e.style, { left: `${p.x / L.w * 100}%`, top: `${p.y / L.h * 100}%`, width: `${p.w / L.w * 100}%`, height: `${p.h / L.h * 100}%` }); return e; };
  for (const a of cur.artists) {
    const p = L.parts[a.part];
    if (!shown.includes(a.part)) { if (ghost) pic.append(put(h('div', 'ff-ghost', '?'), p)); continue; }
    const part = put(h('div', 'ff-part', sheet(a, cur, who)), p);
    part.dataset.part = a.part;
    pic.append(part);
  }
  const thread = s('svg', { viewBox: `0 0 ${L.w} ${L.h}`, class: 'ff-thread', 'aria-hidden': 'true' });
  const stitches = new Map();
  for (const e of seams(cur, shown)) {
    const n = Math.round(Math.hypot(e.x1 - e.x0, e.y1 - e.y0) / 90), list = [];
    for (let i = 0; i < n; i++) {
      const x = e.x0 + (e.x1 - e.x0) * (i + 0.5) / n, y = e.y0 + (e.y1 - e.y0) * (i + 0.5) / n;
      const g = s('path', { d: `M${x - 24} ${y - 28}l48 56M${x + 24} ${y - 28}l-48 56`, class: 'ff-stitch' });
      thread.append(g);
      list.push({ g, x, y });
    }
    stitches.set(e, list);
  }
  pic.append(thread);
  const pair = cls => h('div', cls, h('i'), h('i'));
  mon.append(pair('ff-feet'), ...(cur.artists.length === 4 ? [pair('ff-feet ff-feet2')] : []), pair('ff-eyes'), pic);

  // The signature: the new part lands, a needle sews it on stitch by stitch.
  mon.sew = (part, { at, sound, land = 380, ms = 1000 }) => {
    const box = pic.querySelector(`[data-part="${part}"]`), todo = [...stitches].filter(([e]) => e.a === part || e.b === part).flatMap(([, l]) => l);
    if (still()) return;
    box?.classList.add('ff-land');
    at(land - 60, () => sound('thud'));
    if (!todo.length) return;
    const frames = [{ transform: `translate(${todo[0].x - 500}px,${todo[0].y - 500}px)`, offset: 0 }], step = ms / todo.length, all = land + ms + 260;
    todo.forEach((t, i) => {
      const when = land + step * i;
      t.g.style.animation = `ff-stitch .16s ${when}ms backwards`;
      frames.push({ transform: `translate(${t.x}px,${t.y + 18}px)`, offset: when / all }, { transform: `translate(${t.x + 30}px,${t.y - 90}px)`, offset: (when + step * 0.5) / all });
      if (i % 3 === 0) at(when, () => sound('tick'));
    });
    const last = todo[todo.length - 1];
    frames.push({ transform: `translate(${last.x + 700}px,${last.y - 700}px)`, offset: 1 });
    const needle = s('g', { class: 'ff-needle' }, s('path', { d: 'M120 -160q60-120 170-60t190-60', class: 'ff-tail' }), s('path', { d: 'M0 0L118-196q26-22 42 6 6 22-18 34z', class: 'ff-steel' }), s('path', { d: 'M124-160l16-24', class: 'ff-eyelet' }));
    thread.append(needle);
    needle.animate(frames, { duration: all, fill: 'both' });
    at(all, () => needle.remove());
  };
  return mon;
}

function plaque(title, price) { return h('div', 'ff-plaque', h('b', '', title), price ? h('span', '', cap(price)) : null); }

/* ---------- three sample drawings: "an astronaut dancing ballet" by three people who could not see each other ---------- */

const ring = (cx, cy, rx, ry, a0 = 0, a1 = 6.4, n = 26) => Array.from({ length: n + 1 }, (_, i) => { const a = a0 + (a1 - a0) * i / n, w = 1 + 0.025 * Math.sin(i * 2.3); return [Math.round(cx + Math.cos(a) * rx * w), Math.round(cy + Math.sin(a) * ry * w)]; }).flat();
const zig = (x0, y0, x1, y1, amp, n) => Array.from({ length: n + 1 }, (_, i) => [Math.round(x0 + (x1 - x0) * i / n), Math.round(y0 + (y1 - y0) * i / n + (i % 2 ? amp : -amp))]).flat();
const [INK, RED, GREEN, BLUE, YELLOW, BROWN] = PENS;
const ln = (color, pts, size = 16) => ({ color, size, pts });
const SAMPLES = {
  head: { w: 1000, h: 620, strokes: [
    ln(BLUE, zig(368, 250, 640, 205, 26, 12), 40), ln(INK, ring(500, 300, 262, 232, 1.86, 7.56)), ln(INK, ring(500, 300, 178, 142)),
    ln(INK, [430, 522, 424, 570, 420, 620]), ln(INK, [572, 520, 576, 570, 580, 620]), ln(INK, [500, 66, 508, 40, 498, 24]), ln(RED, ring(498, 24, 14, 12, 0, 6.4, 8), 22),
    ln(INK, ring(438, 282, 27, 32, 0, 6.4, 14), 12), ln(INK, ring(562, 276, 36, 40, 0, 6.4, 14), 12), ln(INK, [444, 290], 26), ln(INK, [556, 288], 30),
    ln(INK, [420, 352, 450, 386, 500, 398, 552, 384, 588, 340]), ln(RED, [470, 392, 478, 428, 508, 430, 516, 394], 14), ln(BROWN, [452, 338, 476, 324, 500, 336, 526, 322, 552, 334], 22),
    ln(INK, [236, 262, 196, 250, 188, 340, 238, 346]), ln(INK, [764, 256, 808, 248, 812, 338, 762, 348]), ln(YELLOW, ring(122, 110, 34, 34, 0, 6.4, 8), 20), ln(YELLOW, [860, 90, 900, 150, 850, 128, 916, 112, 870, 156], 14) ] },
  middle: { w: 1000, h: 620, strokes: [
    ln(RED, zig(420, 120, 580, 250, 24, 12), 40), ln(INK, [420, 0, 418, 50, 380, 82, 330, 96]), ln(INK, [580, 0, 584, 52, 622, 80, 672, 92]),
    ln(INK, [330, 96, 250, 130, 176, 100, 140, 30, 176, 22, 210, 72, 262, 84]), ln(INK, [672, 92, 760, 128, 838, 104, 872, 26, 836, 20, 800, 70, 744, 82]),
    ln(INK, [140, 30, 122, 8, 150, 14, 158, 2, 170, 20], 12), ln(INK, [872, 26, 890, 6, 862, 12, 852, 2, 840, 18], 12),
    ln(INK, [386, 100, 398, 190, 424, 262, 398, 330]), ln(INK, [616, 98, 604, 190, 580, 262, 606, 330]), ln(INK, ring(500, 226, 12, 10, 0, 6.4, 6), 10),
    ln(RED, zig(150, 400, 850, 392, 44, 26), 24), ln(RED, zig(180, 440, 820, 436, 30, 22), 24), ln(INK, [398, 330, 250, 350, 110, 420, 170, 470, 250, 446, 330, 486, 420, 456, 500, 492, 590, 454, 670, 486, 750, 444, 830, 470, 892, 414, 740, 348, 606, 330]),
    ln(INK, [396, 486, 388, 550, 380, 620]), ln(INK, [610, 484, 614, 550, 620, 620]) ] },
  legs: { w: 1000, h: 620, strokes: [
    ln(BROWN, zig(390, 60, 610, 130, 34, 12), 34), ln(INK, [380, 0, 340, 60, 344, 130, 400, 184, 500, 200, 604, 182, 658, 126, 660, 60, 620, 0]), ln(INK, [344, 70, 270, 40, 300, 84, 244, 92, 300, 118, 262, 150, 346, 130]),
    ln(YELLOW, [434, 200, 420, 300, 452, 390, 430, 520], 30), ln(YELLOW, [566, 200, 600, 290, 560, 380, 590, 520], 30), ln(YELLOW, [430, 520, 340, 572, 430, 526, 418, 596, 434, 524, 500, 578], 26), ln(YELLOW, [590, 520, 520, 590, 592, 526, 604, 600, 596, 522, 690, 566], 26),
    ln(INK, [404, 380, 474, 402], 12), ln(INK, [530, 372, 606, 388], 12), ln(INK, ring(800, 520, 52, 70), 14), ln(INK, [774, 500, 790, 520, 804, 498, 822, 522], 10) ] },
  side: { w: 1000, h: 1800, strokes: [
    ln(YELLOW, ring(740, 260, 120, 120), 40), ln(INK, [0, 900, 180, 880, 320, 960, 520, 900, 760, 980, 1000, 920]), ln(GREEN, zig(60, 1500, 940, 1500, 60, 30), 34), ln(INK, [0, 1720, 400, 1700, 1000, 1724]),
    ln(BROWN, [420, 1680, 430, 1300, 400, 1180], 50), ln(GREEN, ring(410, 1080, 190, 170), 40), ln(INK, ring(200, 420, 100, 60)), ln(INK, ring(700, 1380, 90, 90)), ln(INK, [670, 1360], 30), ln(INK, [730, 1360], 30), ln(INK, [660, 1410, 700, 1430, 744, 1406]) ] },
};

/* ================= host ================= */

export function createHost(ctx) {
  let S = null, timer = null, paused = false, ticker = null, lastSave = 0, quiet = false, desks = {}, notes = {};
  const beats = new Set();
  const away = {};

  const people = () => ctx.players().filter(p => S.ids.includes(p.id));
  const online = id => people().some(p => p.id === id && p.connected);
  const here = id => {                            // connected, or away for only a moment
    if (online(id)) { delete away[id]; return true; }
    away[id] ??= Date.now();
    return Date.now() - away[id] < GRACE;
  };
  const nameOf = id => (S.names[id] || 'Someone').slice(0, 14);
  const person = id => people().find(p => p.id === id) || { id, name: nameOf(id), avatar: '', color: '#fff' };
  const phaseKey = () => `${S.game}-r${S.round}-${S.phase}`;
  const layout = (cur = S.cur) => LAYOUTS[cur.artists.length];
  const isArtist = id => S.cur.artists.some(a => a.id === id);
  const detectives = () => S.ids.filter(id => !isArtist(id));

  /* ----- rounds ----- */

  function newGame() {
    const ps = ctx.players(), ids = ps.map(p => p.id);
    const zero = () => Object.fromEntries(ids.map(id => [id, 0]));
    const used = readUsed();
    let deck = SCENES.map(s => s.id).filter(id => !used.includes(id));
    if (deck.length < 8) { writeUsed([]); deck = SCENES.map(s => s.id); }
    S = {
      v: 1, game: Math.floor(ctx.rng() * 46655).toString(36), ids, names: Object.fromEntries(ps.map(p => [p.id, p.name])),
      round: 0, rounds: ROUNDS[Math.min(10, Math.max(3, ids.length))], phase: '', left: 0, deck: ctx.shuffle(deck).slice(0, 12),
      titles: ctx.shuffle(TITLES).slice(0, 30), total: zero(), drawn: zero(), last: zero(), eyes: zero(), laughs: zero(), partsDone: {},
      cur: null, gallery: [],
    };
  }

  function pickArtists() {
    let pool = people().filter(p => p.connected).map(p => p.id);
    if (pool.length < 2) pool = S.ids;
    const k = ARTISTS[Math.min(10, pool.length)] || 4;
    const chosen = ctx.shuffle(pool).sort((a, b) => S.drawn[a] - S.drawn[b] || S.last[a] - S.last[b]).slice(0, k);
    const parts = Object.keys(LAYOUTS[chosen.length].parts);
    let best = null;                              // give each artist the part they have drawn least
    for (let i = 0; i < 24; i++) {
      const order = ctx.shuffle(parts);
      const cost = chosen.reduce((sum, id, n) => sum + (S.partsDone[`${id}:${order[n]}`] || 0), 0);
      if (!best || cost < best.cost) best = { cost, order };
    }
    return chosen.map((id, n) => ({ id, part: best.order[n] })).sort((a, b) => parts.indexOf(a.part) - parts.indexOf(b.part));
  }

  function options(scene, key) {
    const others = ctx.shuffle(SCENES.filter(s => s.id !== scene.id && s[key] !== scene[key] && !CLASH.some(c => c.includes(s.id) && c.includes(scene.id))));
    const near = key === 'who' ? others.filter(s => s.kind === scene.kind).slice(0, 2) : [];
    const list = [scene[key]];
    for (const s of [...near, ...others]) if (list.length < 4 && !list.includes(s[key])) list.push(s[key]);
    return ctx.shuffle(list);
  }

  function newRound() {
    S.round++;
    const scene = sceneById(S.deck.pop());
    writeUsed([...readUsed().filter(id => id !== scene.id), scene.id]);
    const artists = pickArtists();
    for (const a of artists) {
      S.drawn[a.id]++;
      S.last[a.id] = S.round;
      S.partsDone[`${a.id}:${a.part}`] = (S.partsDone[`${a.id}:${a.part}`] || 0) + 1;
    }
    S.cur = {
      scene: scene.id, artists, options: { who: options(scene, 'who'), doing: options(scene, 'doing') },
      titles: [S.titles.pop(), S.titles.pop(), S.titles.pop()].map((t, i) => t || TITLES[i]),
      prices: ctx.shuffle(PRICES).slice(0, 3), drawings: {}, done: {}, picks: { who: {}, doing: {}, title: {}, price: {}, vote: {} }, plaque: '', price: '', step: 0, hurry: false, gain: {}, best: [],
    };
    enter('brief');
  }

  /* ----- phases ----- */

  function enter(phase) {
    S.phase = phase;
    const c = S.cur;
    if (phase === 'reveal') { c.step = 0; c.plaque = winner(c.picks.title, c.titles); c.price = winner(c.picks.price, c.prices); }
    if (phase === 'answer') scoreGuesses();
    if (phase === 'scores') scoreVote();
    if (phase === 'gallery') S.cur.step = 0;
    const seconds = phase === 'reveal' ? 1.2 : SECONDS[phase];
    begin(seconds);
    ({ draw: () => ctx.sound('whoosh'), reveal: () => ctx.sound('drum'), answer: () => ctx.sound('drum'), gallery: () => ctx.sound('fanfare') })[phase]?.();
    ctx.save();
    maybeAdvance();
  }

  function begin(seconds) {
    timer?.stop();
    timer = ctx.timer(seconds, phaseOver, { show: TIMED.includes(S.phase), think: S.phase === 'brief' || TIMED.includes(S.phase) });
    if (paused) timer.pause();
    sendViews();
    render();
  }

  function phaseOver() {
    if (!S) return;
    const c = S.cur;
    if (S.phase === 'reveal' && c.step < c.artists.length) {
      c.step++;
      ctx.sound('whoosh');
      timer?.stop();
      timer = ctx.timer(c.step === c.artists.length ? 2.6 : SECONDS.reveal, phaseOver, { show: false });
      if (paused) timer.pause();
      render();
      ctx.save();
      return;
    }
    if (S.phase === 'vote' || (S.phase === 'answer' && !voters().length)) return enter('scores');
    if (S.phase === 'scores') {
      S.gallery.push({ scene: c.scene, artists: c.artists, drawings: c.drawings, plaque: c.plaque, price: c.price });
      return S.round < S.rounds && S.deck.length ? newRound() : enter('gallery');
    }
    if (S.phase === 'gallery') return finish();
    enter(NEXT[S.phase]);
  }

  const voteChoices = id => S.cur.artists.filter(a => a.id !== id && !isBlank(S.cur.drawings[a.id]));
  const voters = () => S.ids.filter(id => voteChoices(id).length > 1);   // one option is no vote

  function waitingFor() {                         // who still has to answer; null when this phase only runs on its timer
    const c = S.cur;
    if (S.phase === 'draw') return c.artists.map(a => a.id).filter(id => !c.done[id]);
    if (S.phase === 'who' || S.phase === 'doing') return detectives().filter(id => !(id in c.picks[S.phase]));
    if (S.phase === 'vote') return voters().filter(id => !(id in c.picks.vote));
    return null;
  }

  function maybeAdvance() {
    if (!S || paused) return;
    const left = waitingFor();
    if (left && !left.some(here) && people().some(p => p.connected)) phaseOver();
  }

  function winner(picks, list) {                  // most votes; ties go to the earlier one
    const n = list.map((_, i) => Object.values(picks).filter(v => v === i).length);
    return list[n.indexOf(Math.max(...n))];
  }

  function add(id, points) {
    if (!points) return;
    S.total[id] += points;
    S.cur.gain[id] = (S.cur.gain[id] || 0) + points;
  }

  function rightHalves(id) {
    const c = S.cur, scene = sceneById(c.scene);
    return ['who', 'doing'].map(k => c.options[k][c.picks[k][id]] === scene[k]);
  }

  function scoreGuesses() {
    const c = S.cur, ds = detectives();
    let halves = 0, counted = 0;
    for (const id of ds) {
      const right = rightHalves(id).filter(Boolean).length;
      if (id in c.picks.who || id in c.picks.doing) counted++;   // someone asleep does not cost the artists points
      halves += right;
      S.eyes[id] += right;
      add(id, 75 * right);
    }
    const each = counted ? Math.round(50 * halves / counted / 5) * 5 : 0;
    for (const a of c.artists) if (!isBlank(c.drawings[a.id])) add(a.id, each);
  }

  function scoreVote() {
    const c = S.cur, votes = Object.values(c.picks.vote);
    const n = c.artists.map(a => votes.filter(v => v === a.id).length), top = Math.max(0, ...n);
    c.best = top ? c.artists.filter((_, i) => n[i] === top).map(a => a.id) : [];
    for (const id of c.best) { add(id, 75); S.laughs[id]++; }
  }

  function finish() {
    const top = (o) => { const m = Math.max(...Object.values(o)); return m > 0 ? S.ids.filter(id => o[id] === m) : []; };
    const eyes = top(S.eyes), laughs = top(S.laughs), scores = S.ids.map(id => ({
      playerId: id, score: S.total[id],
      note: laughs.includes(id) ? 'Funniest artist' : eyes.includes(id) ? 'Sharpest eye'
        : S.laughs[id] ? 'Prize winner' : S.eyes[id] ? 'Scribble reader' : 'Misunderstood',
    }));
    timer?.stop();
    timer = null;
    ctx.end(scores);
  }

  /* ----- phones ----- */

  const faceOf = id => { const p = person(id); return { a: p.avatar, c: p.color, n: nameOf(id) }; };
  const crew = () => S.cur.artists.map(a => ({ ...faceOf(a.id), part: a.part }));

  function whyOf(id) {                            // where this round's points came from
    const c = S.cur, out = [];
    if (!isArtist(id)) { const [w, d] = rightHalves(id); if (w || d) out.push(w && d ? 'Guessed it all' : w ? 'Guessed who' : 'Guessed what'); }
    else if ((c.gain[id] || 0) > (c.best.includes(id) ? 75 : 0)) out.push('good art');
    if (c.best.includes(id)) out.unshift(out.length ? 'Funniest' : 'Funniest part');
    return cap(out.join(' + '));
  }

  function viewFor(id) {
    const c = S.cur, base = { phase: phaseKey() }, scene = sceneById(c.scene), mine = c.artists.find(a => a.id === id);
    const wait = (icon, text, card, more) => ({ ...base, kind: 'wait', turn: { icon, text }, react: true, card, ...more });
    const you = (icon, text) => ({ icon, text, you: true });
    const left = () => ({ waitFor: (waitingFor() || []).filter(online) });
    const spot = mine && layout().parts[mine.part];
    const own = more => ({ type: 'mine', part: mine.part, name: spot.name, ...more });
    switch (S.phase) {
      case 'brief':
        return mine
          ? { ...base, kind: 'brief', turn: you('✏️', `You draw: ${SHORT[mine.part]}`), scene: `${scene.who} ${scene.doing}`, slot: mine.part, part: spot.name, hints: hintFor(scene, mine.part), done: 'Ready to draw' }
          : wait('🔍', 'You are a detective', { type: 'crew', crew: crew(), say: 'They draw in secret. You guess!' });
      case 'draw':
        if (mine) {
          if (c.done[id]) return wait('🤫', 'Done! Tell nobody', own({ say: 'Your part is ready to sew' }), left());
          return { ...base, kind: 'draw', turn: c.hurry ? you('⏰', '10 seconds left!') : you('✏️', `Draw: ${SHORT[mine.part]}`), scene: `${scene.who} ${scene.doing}`, slot: mine.part, part: spot.name, hints: hintFor(scene, mine.part),
            w: spot.w, h: spot.h, marks: spot.marks, hurry: c.hurry, saved: c.drawings[id] || null };
        }
        if (id in c.picks.price) return wait('📌', 'Pinned up!', { type: 'tag', title: c.titles[c.picks.title[id]], price: cap(c.prices[c.picks.price[id]]), say: 'You picked' }, left());
        return id in c.picks.title ? { ...base, kind: 'pick', slot: 'price', turn: you('💰', 'What is it worth?'), title: '', options: c.prices.map(cap), plain: true }
          : { ...base, kind: 'pick', slot: 'title', turn: you('📌', 'Name the monster!'), title: '', options: c.titles, plain: true };
      case 'reveal':
        return mine ? wait('🧵', 'Your part gets sewn on', own({ say: SHORT[mine.part] })) : wait('👀', 'Look closely. You guess next!', { type: 'crew', crew: crew(), say: 'Who is this monster?' });
      case 'who': case 'doing': {
        const picks = c.picks[S.phase], right = c.options[S.phase].indexOf(scene[S.phase]);
        if (mine) return wait('🤐', 'Not a word! They guess', own({ guesses: detectives().filter(d => d in picks).map(d => ({ ...faceOf(d), t: cap(c.options[S.phase][picks[d]]), ok: picks[d] === right })) }), left());
        if (id in picks) return wait('🔒', 'Locked in!', { type: 'pick', letter: LETTERS[picks[id]], text: cap(c.options[S.phase][picks[id]]), say: 'You picked' }, left());
        return { ...base, kind: 'pick', turn: you('🔍', S.phase === 'who' ? 'Who is it?' : 'What are they doing?'), title: '', options: c.options[S.phase].map(cap) };
      }
      case 'answer': {
        const got = c.gain[id] || 0;
        if (mine) return wait('🥁', 'Look at the TV!', { type: 'result', after: 5.2, say: got ? 'They understood your art!' : 'Nobody understood your art', gain: got, lines: [{ ok: got > 0, t: `${cap(scene.who)} ${scene.doing}` }] });
        const [w, d] = rightHalves(id);
        return wait('🥁', 'Look at the TV!', { type: 'result', after: 4, say: w && d ? 'You got it all!' : w || d ? 'Half right!' : 'Not this time', gain: got, lines: [{ ok: w, t: cap(scene.who) }, { ok: d, t: cap(scene.doing) }] });
      }
      case 'vote': {
        const choices = voteChoices(id), tag = a => ({ ...faceOf(a.id), l: LETTERS[c.artists.indexOf(a)], part: a.part });
        if (choices.length < 2) return wait('🗳️', 'The others vote', mine ? own({ say: 'Do they like yours?' }) : { type: 'crew', crew: crew(), say: 'Funniest part?' }, left());
        if (id in c.picks.vote) { const a = c.artists.find(x => x.id === c.picks.vote[id]); return wait('🗳️', 'Vote counted!', { type: 'voted', ...tag(a), text: layout().parts[a.part].name, say: 'You picked' }, left()); }
        return { ...base, kind: 'pick', turn: you('😂', 'Which part is the funniest?'), title: '', plain: true, badges: choices.map(tag),
          options: choices.map(a => `${layout().parts[a.part].name}, by ${nameOf(a.id)}`) };
      }
      case 'scores': {
        const best = c.best.includes(id), rank = 1 + S.ids.filter(o => S.total[o] > S.total[id]).length;
        return wait('⭐', 'Points!',
          { type: 'total', after: Object.keys(c.picks.vote).length ? 3.6 : 0, say: best ? 'You drew the funniest part!' : '', gain: c.gain[id] || 0, why: whyOf(id), total: S.total[id], rank, of: S.ids.length });
      }
      default:
        return wait('🎪', 'The monster parade!', { type: 'total', gain: 0, why: '', total: S.total[id], rank: 1 + S.ids.filter(o => S.total[o] > S.total[id]).length, of: S.ids.length });
    }
  }
  const refreshWaiting = () => { for (const id of S.ids) if (viewFor(id).waitFor) sendView(id); };   // who is still thinking, and guesses for the artists
  const sendView = id => ctx.setView(id, viewFor(id));
  const sendViews = () => S.ids.forEach(sendView);

  function onMessage(id, m) {
    if (!S || !m || typeof m !== 'object' || m.phase !== phaseKey() || !S.ids.includes(id)) return;
    const c = S.cur, mine = c.artists.find(a => a.id === id);
    if (S.phase === 'draw' && mine) {
      if (c.done[id] || (m.type !== 'draft' && m.type !== 'done')) return;
      const spot = layout().parts[mine.part], d = cleanDrawing(m.drawing, spot.w, spot.h);
      if (d) c.drawings[id] = d;
      if (m.type === 'done') { c.done[id] = true; sendView(id); ctx.sound('pop'); finished(id); updateCount(); refreshWaiting(); ctx.save(); return maybeAdvance(); }
      scribble(id);
      if (Date.now() - lastSave > 5000) { lastSave = Date.now(); ctx.save(); }
      return;
    }
    if (m.type !== 'pick' || !Number.isInteger(m.i) || m.i < 0) return;
    let slot, value = m.i;
    if (S.phase === 'draw') { slot = id in c.picks.title ? 'price' : 'title'; if (m.slot !== slot || m.i >= 3) return; }
    else if ((S.phase === 'who' || S.phase === 'doing') && !mine) { slot = S.phase; if (m.i >= c.options[slot].length) return; }
    else if (S.phase === 'vote' && voteChoices(id).length > 1) { slot = 'vote'; value = voteChoices(id)[m.i]?.id; if (!value) return; }
    else return;
    if (id in c.picks[slot]) return;
    c.picks[slot][id] = value;
    ctx.sound('pop');
    sendView(id);
    if (S.phase === 'draw') pin(id, true);
    updateCount();
    refreshWaiting();
    ctx.save();
    maybeAdvance();
  }

  /* ----- TV ----- */

  const at = (ms, fn) => {                        // beats of a scene; after a TV refresh everything is there at once
    if (quiet) return fn();
    const t = setTimeout(() => { beats.delete(t); fn(); }, ms);
    beats.add(t);
  };
  const sound = name => { if (!quiet) ctx.sound(name); };
  const delay = (e, ms) => { e.style.setProperty('--d', `${ms}ms`); return e; };
  const creature = (cur, o) => monster(cur, { who: nameOf, ...o });

  function updateCount() { ctx.waitFor?.((waitingFor() || []).filter(online)); }

  /* the workshop: artists at their desks, detectives at the string board */

  function scraps(desk, n) {                      // the pile in front of an artist grows with every stroke
    const pile = desk.querySelector('.ff-pile');
    while (pile.childElementCount < Math.min(16, n)) {
      const i = pile.childElementCount, e = h('i', `ff-c${i % 5}`);
      e.style.cssText = `left:${(i * 37) % 88}%;bottom:${(i % 3) * 0.7}rem;rotate:${i * 47}deg;--p:${SCRAPS[(i * 3) % 5]};--fx:${(i % 2 ? 1 : -1) * (3 + i % 4)}rem`;
      pile.append(e);
    }
  }
  function scribble(id) {                         // strokes came in: only that somebody draws, never what
    const d = desks[id];
    if (!d) return;
    d.classList.add('ff-busy');
    clearTimeout(d.rest);
    d.rest = setTimeout(() => d.classList.remove('ff-busy'), 1700);
    scraps(d, S.cur.drawings[id]?.strokes.length || 0);
  }
  function finished(id) {
    const d = desks[id];
    if (!d) return;
    clearTimeout(d.rest);
    d.classList.remove('ff-busy');
    d.classList.add('ff-ready');
  }
  function pin(id, fresh) {
    const c = S.cur, n = notes[id], t = c.titles[c.picks.title[id]], p = c.prices[c.picks.price[id]];
    if (!n) return;
    n.replaceChildren(face(person(id)), h('div', '', t ? h('b', '', t) : h('b', 'ff-nm', nameOf(id)), p ? h('span', '', cap(p)) : null), ...(t ? [] : [h('em', '', '🔍')]));
    n.classList.toggle('ff-pinned', !!t);
    if (fresh) n.animate?.([{ transform: 'translateY(-3rem) rotate(6deg) scale(1.15)' }, { transform: 'none' }], { duration: 320, easing: 'cubic-bezier(.3,1.6,.5,1)' });
  }

  function workshop() {
    const c = S.cur, row = h('div', 'ff-desks'), board = h('div', 'ff-board'), ds = detectives();
    row.style.setProperty('--n', Math.max(2, c.artists.length));
    desks = {}; notes = {};
    c.artists.forEach((a, i) => {
      const card = h('div', 'ff-easel', doll(a.part, c.artists.length === 4), h('b', '', SHORT[a.part]));
      card.style.setProperty('--p', SHEET[a.part]);
      const d = delay(h('div', 'ff-desk', face(person(a.id)), h('i', 'ff-pencil'), card, h('span', 'ff-done', '✓'), h('b', 'ff-nm', nameOf(a.id)), h('div', 'ff-pile')), 1000 + i * 200);
      desks[a.id] = d;
      if (S.phase === 'draw') scraps(d, c.drawings[a.id]?.strokes.length || 0);
      if (c.done[a.id]) d.classList.add('ff-ready');
      row.append(d);
    });
    if (ds.length) {
      const line = s('svg', { viewBox: '0 0 100 100', preserveAspectRatio: 'none', class: 'ff-string' },
        s('polyline', { points: ds.map((_, i) => `${i % 2 ? 12.9 : 2.9},${i * 102.2 / Math.max(3, ds.length) + 2.6}`).join(' '), 'vector-effect': 'non-scaling-stroke' }));
      board.append(line);
      board.classList.toggle('ff-many', ds.length > 4);
      board.style.setProperty('--n', Math.max(3, ds.length));
      ds.forEach((id, i) => { notes[id] = delay(h('div', 'ff-note'), 1300 + i * 110); pin(id); board.append(notes[id]); });
    }
    return [row, h('div', 'ff-snoop', cutout('Snoop!')), board];
  }

  /* the parts side by side, for the vote and its result */
  function lineup() {
    const c = S.cur, row = h('div', `ff-lineup ff-n${c.artists.length}`);
    c.artists.forEach((a, i) => {
      if (isBlank(c.drawings[a.id])) return;
      const e = delay(h('div', 'ff-entry', sheet(a, c, nameOf), h('b', 'ff-letter', LETTERS[i]), h('div', 'ff-by', face(person(a.id)), h('b', 'ff-nm', nameOf(a.id))), h('div', 'ff-votes')), i * 120);
      e.dataset.id = a.id;
      row.append(e);
    });
    return row;
  }

  function showStandings(root) {
    const c = S.cur, table = h('div', 'ff-table'), mon = creature(c);
    root.replaceChildren(h('div', 'ff-corner', mon), table);
    table.style.setProperty('--rows', S.ids.length);
    ctx.fx?.standings(table, S.ids.map(id => ({ p: { ...person(id), name: nameOf(id) }, from: S.total[id] - (c.gain[id] || 0), to: S.total[id], why: whyOf(id) })), { still: quiet });
    if (!quiet) at(1900, () => mon.classList.add('ff-walk'));
  }

  const VERB = { brief: 'Ready?', draw: 'Draw!', reveal: 'Sewing!', who: 'Guess!', doing: 'Guess!', answer: 'Ta-da!', vote: 'Vote!', scores: 'Points!' };

  function render() {
    if (!HAS_DOM || !S) return;
    for (const t of beats) clearTimeout(t);
    beats.clear();
    const c = S.cur, scene = sceneById(c.scene), four = c.artists.length === 4, root = h('div', `ff ff-${S.phase}${four ? ' ff-wide' : ''}${quiet ? ' ff-still' : ''}`), last = S.round === S.rounds;
    ctx.hud?.(S.phase === 'gallery' ? null : { round: S.round, of: S.rounds, verb: VERB[S.phase] });
    updateCount();
    ctx.root.replaceChildren(root);
    if (last && S.phase !== 'gallery') root.classList.add('ff-last');

    if (S.phase === 'brief' || S.phase === 'draw') {
      root.append(...workshop());
      if (S.phase === 'brief' && !quiet) ctx.fx?.splash({ title: last ? 'Last monster!' : `Monster ${S.round}`, sub: ['', 'This one draws it', 'These two draw it', 'These three draw it', 'These four draw it'][c.artists.length], people: c.artists.map(a => person(a.id)), tone: last ? '#ffd166' : '#ff93a8', ms: last ? 2100 : 1500 });
      if (last && S.phase === 'brief') sound('fanfare');
    } else if (S.phase === 'reveal') {
      const order = REVEAL[c.artists.length], shown = order.slice(0, c.step), now = shown[c.step - 1], end = c.step === order.length;
      const mon = creature(c, { shown, alive: quiet && end, ghost: true }), tags = h('div', 'ff-tags');
      for (const part of shown) {
        const a = c.artists.find(x => x.part === part), p = layout().parts[part], t = h('div', `ff-tag${part === now ? ' ff-new' : ''}${part === 'side' ? ' ff-far' : ''}`, face(person(a.id)), h('b', 'ff-nm', nameOf(a.id)));
        t.style.top = `${(p.y + p.h / 2) / layout().h * 100}%`;
        tags.append(t);
      }
      mon.append(tags);
      root.append(h('div', 'ff-centre', mon));
      if (!now) return;
      if (!quiet) mon.sew(now, { at, sound, ms: end ? 850 : 1000 });
      if (end) at(1450, () => {
        mon.classList.add('ff-alive', 'ff-wake');
        tags.remove();
        sound('boing');
        root.append(h('div', 'ff-left', cutout('It’s alive!')), h('div', 'ff-right', plaque(c.plaque, c.price)));
      });
    } else if (S.phase === 'who' || S.phase === 'doing') {
      const ol = h('ol', 'ff-options');
      c.options[S.phase].forEach((t, i) => ol.append(delay(h('li', '', h('b', 'ff-letter', LETTERS[i]), h('span', '', cap(t))), 200 + i * 110)));
      root.append(h('div', 'ff-stand', creature(c)), plaque(c.plaque, c.price), h('div', 'ff-panel', cutout(S.phase === 'who' ? 'Who is it?' : 'Doing what?'), ol));
    } else if (S.phase === 'answer') {
      const mon = creature(c), panel = h('div', 'ff-panel'), ds = detectives();
      root.append(h('div', 'ff-stand', mon), plaque(c.plaque, c.price), panel);
      const hits = (ids, points, icon) => {
        const row = h('div', 'ff-hits', icon ? h('em', '', icon) : null);
        ids.forEach((id, i) => row.append(delay(h('div', '', face(person(id)), ids.length < 3 && ids.map(nameOf).join('').length < 18 ? h('b', 'ff-nm', nameOf(id)) : null, h('b', 'ff-plus', `+${points}`)), i * 90)));
        if (!ids.length) row.append(h('b', 'ff-none', 'Nobody!'));
        sound(ids.length ? 'score' : 'sad');
        if (ids.length) { mon.classList.remove('ff-wake'); void mon.offsetWidth; mon.classList.add('ff-wake'); }
        return row;
      };
      const paid = Math.max(0, ...c.artists.map(a => c.gain[a.id] || 0));
      if (!quiet) at(100, () => mon.classList.add('ff-wake'));
      at(700, () => { sound('reveal'); panel.append(cutout(cap(scene.who), 'ff-big')); });
      at(1500, () => panel.append(hits(ds.filter(id => rightHalves(id)[0]), 75)));
      at(2900, () => { sound('reveal'); panel.append(cutout(`${scene.doing}!`, 'ff-big')); });
      at(3700, () => panel.append(hits(ds.filter(id => rightHalves(id)[1]), 75)));
      at(5000, () => { if (paid) { const r = hits(c.artists.filter(a => c.gain[a.id]).map(a => a.id), paid, '✏️'); r.classList.add('ff-paid'); panel.append(r); } });
    } else if (S.phase === 'vote') {
      root.append(h('div', 'ff-top', cutout('Funniest?')), lineup());
    } else if (S.phase === 'scores') {
      const votes = Object.entries(c.picks.vote), row = lineup();
      if (quiet || !votes.length) return showStandings(root);
      root.append(h('div', 'ff-top', cutout('Funniest?')), row);
      const step = Math.min(330, 1900 / votes.length), entry = id => row.querySelector(`[data-id="${id}"]`);
      votes.forEach(([voter, id], i) => at(250 + i * step, () => { entry(id)?.querySelector('.ff-votes').append(face(person(voter))); sound('pop'); }));
      at(450 + votes.length * step, () => {
        sound('fanfare');
        for (const e of row.children) e.classList.add(c.best.includes(e.dataset.id) ? 'ff-won' : 'ff-lost');
        for (const id of c.best) entry(id)?.append(h('b', 'ff-plus', '+75'));
      });
      at(3500, () => showStandings(root));
    } else {
      const two = S.gallery.length > 3 && S.gallery.some(x => x.artists.length === 4), hall = h('div', `ff-hall${two ? ' ff-two' : ''}`);
      hall.style.setProperty('--n', two ? Math.ceil(S.gallery.length / 2) : Math.max(3, S.gallery.length));
      S.gallery.forEach((g, i) => {
        const sc = sceneById(g.scene), mon = creature(g);
        const e = delay(h('div', 'ff-exhibit', mon, h('div', '', h('b', '', g.plaque), h('p', '', `${cap(sc.who)} ${sc.doing}`))), 200 + i * 380);
        if (!quiet) { mon.classList.add('ff-step'); at(1900 + i * 380, () => { mon.classList.remove('ff-step'); sound('pop'); }); }
        hall.append(e);
      });
      root.append(h('div', 'ff-top', cutout('Monster parade!')), hall);
    }
  }

  function tick() {                               // notices who stayed away, and tells artists that time is short
    if (!S || !timer || paused) return;
    if (waitingFor()?.some(id => !online(id))) maybeAdvance();
    if (!S || S.phase !== 'draw' || S.cur.hurry || timer.remaining() > HURRY) return;
    S.cur.hurry = true;
    ctx.root?.firstChild?.classList?.add('ff-hurry');
    for (const a of S.cur.artists) if (!S.cur.done[a.id]) sendView(a.id);
  }
  const startTicker = () => { clearInterval(ticker); ticker = setInterval(tick, 500); };

  return {
    start() { newGame(); startTicker(); newRound(); },
    onMessage,
    onPlayers(players) {
      if (!S) return;
      for (const p of players) if (S.ids.includes(p.id)) S.names[p.id] = p.name;
      if (S.phase === 'draw') for (const a of S.cur.artists) if (online(a.id) && !S.cur.done[a.id]) sendView(a.id);  // hands a returned artist their drawing
      S.ids.forEach(here);
      updateCount();
      maybeAdvance();
    },
    skip() {
      if (!S || !timer) return;
      if (S.phase === 'reveal') S.cur.step = S.cur.artists.length;
      phaseOver();
    },
    pause() { paused = true; timer?.pause(); },
    resume() { paused = false; timer?.resume(); maybeAdvance(); },
    snapshot() { return S && { ...S, left: timer ? timer.remaining() : 0 }; },
    restore(state) {
      if (!state || state.v !== 1) return this.start();
      S = JSON.parse(JSON.stringify(state));
      startTicker();
      quiet = true;
      begin(Math.max(1, S.left));
      quiet = false;
      maybeAdvance();
    },
    destroy() { for (const t of beats) clearTimeout(t); beats.clear(); timer?.stop(); timer = null; clearInterval(ticker); S = null; ctx.root?.replaceChildren?.(); },
  };
}

/* ================= phone ================= */

export function createPlayer(ctx) {
  let shown = '', pad = null, answer = null, art = null;   // art: this phone's own drawing of the round

  function onView(v) {
    const key = `${v.phase}/${v.kind}/${v.slot || ''}`;
    if (key === shown && v.kind !== 'wait') {      // same screen again: never wipe it, but the TV may have missed the answer
      if (pad) pad.update(v); else if (answer) ctx.send(answer);
      return;
    }
    answer = null;
    pad?.destroy(true);
    pad = null;
    shown = key;
    if (v.kind === 'draw') { ctx.vibrate(120); pad = drawingPad(v); return; }
    if (v.kind === 'brief') return brief(v);
    if (v.kind === 'pick') {
      ctx.kit.choices({
        key, title: v.title, options: v.options.map((label, i) => ({ id: String(i), label })),
        onPick(id) { answer = { phase: v.phase, type: 'pick', slot: v.slot, i: Number(id) }; ctx.send(answer); },
      });
      [...ctx.root.querySelectorAll('.opt')].forEach((b, i) => {     // a letter, or the part and its artist, in front of the words
        const g = v.badges?.[i];
        b.prepend(...(g ? [h('i', 'ffp-letter', g.l), doll(g.part), face(g)] : v.plain ? [h('i', 'ffp-pin', '📌')] : [h('i', 'ffp-letter', LETTERS[i])]));
      });
      return;
    }
    show(v.card);
  }

  function own(part, big) {                       // this phone's own drawing, or the paper figure when it is gone (page reloaded)
    if (!art || !art.strokes.length) return doll(part);
    const box = h('div', `ffp-own${big ? ' ffp-big' : ''}`), cv = h('canvas');
    cv.width = art.w * 0.6; cv.height = art.h * 0.6;
    box.style.setProperty('--p', SHEET[part]);
    box.style.setProperty('--ar', art.w / art.h);
    paint(cv, art);
    box.append(cv);
    return box;
  }

  function show(c, told) {
    const box = h('div', `ffp ffp-card ffp-${c?.type || 'none'}`), say = c?.say ? h('p', 'ffp-say', c.say) : null;
    if (c?.type === 'crew') box.append(say, h('div', 'ffp-crew', ...c.crew.map(a => { const e = h('div', '', doll(a.part), face(a), h('b', '', a.n)); e.style.setProperty('--p', SHEET[a.part]); return e; })));
    else if (c?.type === 'mine') {
      box.append(own(c.part, !c.guesses?.length), ...(say ? [say] : []));
      if (c.guesses) box.append(h('div', 'ffp-guesses', ...c.guesses.map(g => h('div', g.ok ? 'ffp-ok' : '', face(g), h('span', '', g.t), h('b', '', g.ok ? '✓' : '✗')))));
    } else if (c?.type === 'tag') box.append(say, h('div', 'ffp-slip', h('i', 'ffp-pin', '📌'), h('b', '', c.title), h('span', '', c.price)));
    else if (c?.type === 'pick') box.append(say, h('div', 'ffp-slip', h('i', 'ffp-letter', c.letter), h('b', '', c.text)));
    else if (c?.type === 'voted') box.append(say, h('div', 'ffp-slip', h('i', 'ffp-letter', c.l), doll(c.part), h('b', '', c.text), h('div', 'ffp-by', face(c), h('b', '', c.n))));
    else if (c?.type === 'result') box.append(say, h('div', `ffp-gain${c.gain ? '' : ' ffp-zero'}`, c.gain ? `+${c.gain}` : '0'), h('div', 'ffp-lines', ...c.lines.map(l => h('p', l.ok ? 'ffp-ok' : '', h('b', '', l.ok ? '✓' : '✗'), l.t))));
    else if (c?.type === 'total') box.append(...(say ? [say] : []), ...(c.gain ? [h('div', 'ffp-gain', `+${c.gain}`), h('p', 'ffp-say', c.why)] : []), h('div', 'ffp-slip ffp-sum', h('b', '', String(c.total)), h('span', '', `points, number ${c.rank} of ${c.of}`)));
    if (c?.after && !told) {                       // the TV tells it first
      box.replaceChildren(h('div', 'ffp-look', '👀'));
      setTimeout(() => { if (box.isConnected) show(c, true); }, c.after * 1000);
    }
    ctx.kit.reset?.();
    ctx.root.replaceChildren(box);
  }

  const job = v => h('div', 'ffp-job', doll(v.slot), h('div', '', h('p', 'ffp-scene', cap(v.scene)), ...v.hints.slice(0, 2).map(t => h('p', 'ffp-hint', cap(t)))));

  function brief(v) {
    ctx.vibrate(200);
    art = null;
    ctx.kit.reset?.();
    ctx.root.replaceChildren(h('div', 'ffp ffp-brief', h('p', 'ffp-say', 'Your secret'), h('h1', '', cap(v.scene)), h('div', 'ffp-part', doll(v.slot), h('div', '', h('b', '', `Only the ${v.part.toLowerCase()}`), ...v.hints.slice(0, 2).map(t => h('p', 'ffp-hint', t))))));
  }

  function drawingPad(v) {
    let strokes = (v.saved?.strokes || []).map(s => ({ ...s, pts: [...s.pts] })), pen = PENS[0], fat = false, live = null, sentAt = 0, dirty = false, over = false;
    const cv = h('canvas'), area = h('div', 'ffp-area'), paper = h('div', 'ffp-paper', cv);
    const thinPen = v.h > v.w ? 26 : 16;
    area.append(paper);
    for (const [x, y] of v.marks) {
      const m = h('i', `ffp-mark ${x === 0 ? 'ffp-l' : x === v.w ? 'ffp-r' : y === 0 ? 'ffp-t' : 'ffp-b'}`);
      m.style.left = `${x / v.w * 100}%`; m.style.top = `${y / v.h * 100}%`;
      paper.append(m);
    }
    const tools = h('div', 'ffp-tools');
    const swatches = PENS.map((color, i) => {
      const b = h('button', 'ffp-pen');
      b.type = 'button'; b.style.setProperty('--pen', color);
      b.setAttribute('aria-label', ['Black', 'Red', 'Green', 'Blue', 'Yellow', 'Brown'][i]);
      b.onclick = () => { pen = color; mark(); };
      return b;
    });
    const size = h('button', 'ffp-size', h('i')); size.type = 'button'; size.setAttribute('aria-label', 'Thick pen');
    size.onclick = () => { fat = !fat; mark(); };
    const undo = h('button', 'ffp-undo', 'Undo'); undo.type = 'button';
    undo.onclick = () => { budget += strokes.pop()?.pts.length || 0; live = null; draw(); dirty = true; };
    tools.append(...swatches, size, undo);
    const done = h('button', 'ffp-done', 'Finished!'); done.type = 'button';
    done.onclick = () => {
      if (over || !strokes.length) return;
      over = true;
      finish();
      stop();
      show({ type: 'mine', part: v.slot, say: 'Your part is ready to sew' });
    };
    const finish = () => ctx.send({ phase: v.phase, type: 'done', drawing: pack() });
    const mark = () => {
      swatches.forEach((b, i) => b.classList.toggle('ffp-on', PENS[i] === pen));
      size.classList.toggle('ffp-on', fat);
      size.style.setProperty('--pen', pen);
    };
    const tip = h('p', 'ffp-tip', v.marks.length ? 'Join your lines to the orange marks' : 'You draw everything!');
    const box = h('div', 'ffp ffp-draw', job(v), tip, area, tools, done);
    ctx.kit.reset?.();
    ctx.root.replaceChildren(box);
    mark();

    const pack = () => (art = { w: v.w, h: v.h, strokes });
    const draw = () => { if (cv.width) paint(cv, pack()); done.disabled = !strokes.length; };
    const fit = () => {
      const k = Math.min(area.clientWidth / v.w, area.clientHeight / v.h);
      if (!(k > 0)) return;
      paper.style.width = `${v.w * k}px`; paper.style.height = `${v.h * k}px`;
      const dpr = Math.min(3, window.devicePixelRatio || 1);
      cv.width = Math.round(v.w * k * dpr); cv.height = Math.round(v.h * k * dpr);
      draw();
    };
    const at = e => {
      const r = cv.getBoundingClientRect();
      return [num((e.clientX - r.left) / r.width * v.w, 0, v.w), num((e.clientY - r.top) / r.height * v.h, 0, v.h)];
    };
    let budget = 9000 - strokes.reduce((n, s) => n + s.pts.length, 0);           // keeps a message far below 48 KB
    cv.onpointerdown = e => {
      if (live || budget <= 0) return;
      e.preventDefault();
      try { cv.setPointerCapture(e.pointerId); } catch { /* the pointer is already gone */ }
      live = { id: e.pointerId, stroke: { color: pen, size: fat ? thinPen * 3 : thinPen, pts: at(e) } };
      strokes.push(live.stroke); dirty = true; draw();
    };
    cv.onpointermove = e => {
      if (!live || e.pointerId !== live.id || budget <= 0) return;
      const [x, y] = at(e), p = live.stroke.pts;
      if (Math.hypot(x - p[p.length - 2], y - p[p.length - 1]) < 7) return;
      p.push(x, y); budget -= 2; dirty = true; draw();
    };
    cv.onpointerup = cv.onpointercancel = e => { if (live && e.pointerId === live.id) { live = null; sentAt = 0; } };
    const drafts = setInterval(() => {            // a half-finished drawing still counts when time runs out
      if (!dirty || over || Date.now() - sentAt < 1000) return;
      dirty = false; sentAt = Date.now();
      ctx.send({ phase: v.phase, type: 'draft', drawing: pack() });
    }, 250);
    const watch = new ResizeObserver(fit);
    watch.observe(area);
    fit();
    const stop = () => { clearInterval(drafts); watch.disconnect(); };
    const update = n => {
      if (over) return finish();                  // this view again means the TV missed it
      if (strokes.length) dirty = true;
      if (n.hurry) { if (!box.classList.contains('ffp-hurry')) ctx.vibrate(250); box.classList.add('ffp-hurry'); tip.textContent = 'What you have drawn counts'; }
      if (n.saved && !strokes.length) { strokes = n.saved.strokes.map(s => ({ ...s, pts: [...s.pts] })); draw(); }
    };
    update(v);
    return { update, destroy: stop };
  }

  return { onView, destroy() { pad?.destroy(); pad = null; shown = ''; ctx.root.replaceChildren(); } };
}

/* ================= bench bot ================= */

export function bot(view, rng) {
  if (view?.kind === 'pick') return { phase: view.phase, type: 'pick', slot: view.slot, i: Math.floor(rng() * view.options.length) };
  if (view?.kind !== 'draw') return null;
  const like = SAMPLES[view.slot];
  if (like && rng() < 0.7) return { phase: view.phase, type: rng() < 0.6 ? 'done' : 'draft', drawing: { ...like, h: view.h, strokes: like.strokes.map(k => ({ ...k, pts: k.pts.map((n, i) => (i % 2 ? Math.round(n * view.h / like.h) : n)) })) } };
  const { w, h: H, marks } = view, strokes = [], r = (a, b) => a + rng() * (b - a);
  const color = () => PENS[Math.floor(rng() * PENS.length)];
  const cx = w / 2, cy = H / 2, rad = Math.min(w, H) * r(0.22, 0.4), blob = [];
  for (let i = 0; i <= 24; i++) {
    const a = i / 24 * Math.PI * 2, k = rad * r(0.93, 1.07);
    blob.push(Math.round(cx + Math.cos(a) * k), Math.round(cy + Math.sin(a) * k));
  }
  strokes.push({ color: PENS[0], size: 16, pts: blob });
  for (const [x, y] of marks) strokes.push({ color: PENS[0], size: 16, pts: [x, y, Math.round((x + cx) / 2 + r(-20, 20)), Math.round((y + cy) / 2), Math.round(cx + (x - cx) * 0.8), Math.round(cy + (y - cy) * 0.5)] });
  for (let n = 0; n < 6; n++) {
    const x = r(w * 0.3, w * 0.7), y = r(H * 0.3, H * 0.7), pts = [];
    for (let i = 0; i < 9; i++) pts.push(Math.round(x + i * r(4, 14)), Math.round(y + Math.sin(i * r(0.5, 1.2)) * r(10, 50)));
    strokes.push({ color: color(), size: rng() < 0.3 ? 48 : 16, pts });
  }
  return { phase: view.phase, type: rng() < 0.75 ? 'done' : 'draft', drawing: { w, h: H, strokes } };
}

/* ================= the animated how-to-play ================= */

const EX = { artists: [{ id: 'ex1', part: 'head' }, { id: 'ex2', part: 'middle' }, { id: 'ex3', part: 'legs' }], drawings: { ex1: SAMPLES.head, ex2: SAMPLES.middle, ex3: SAMPLES.legs } };
const PART = ['head', 'middle', 'legs'];

export const tutorial = {
  score: [
    { icon: '🔍', text: 'You guess who, or what they do', points: '+75' },
    { icon: '✏️', text: 'They understand your drawing', points: 'up to +100' },
    { icon: '😂', text: 'You drew the funniest part', points: '+75' },
  ],
  steps: [
    { say: 'Artists secretly draw one part each.', ms: 5600, draw(box, k) {
      PART.forEach((part, i) => {
        const cv = h('canvas'), pad = h('div', 'ff-mini', cv, h('span', 'ff-nib', '✏️')), nib = pad.lastChild, d = SAMPLES[part];
        cv.width = 480; cv.height = 298;
        pad.style.setProperty('--p', SHEET[part]);
        const f = k.phone(k.people[i], doll(part), pad), pts = d.strokes.flatMap(x => x.pts);
        box.append(f);
        k.sound('pop');
        for (let n = 1; n <= 36; n++) k.at(500 + i * 150 + n * 110, () => {
          k.renderDrawing(cv, d, { progress: n / 36 });
          const at = Math.min(pts.length - 2, Math.round(pts.length * n / 72) * 2);
          nib.style.left = `${pts[at] / 10}%`; nib.style.top = `${pts[at + 1] / 6.2}%`;
          if (n === 36) { nib.remove(); f.classList.add('ff-hop'); if (!i) k.sound('pop'); }
        });
      });
    } },
    { say: 'The TV sews the parts together!', ms: 7000, draw(box, k) {
      const stage = h('div', 'ff-tutmon');
      box.append(stage);
      ['legs', 'middle', 'head'].forEach((part, i) => k.at(100 + i * 1700, () => {
        const mon = monster(EX, { shown: PART.slice(2 - i), alive: false, ghost: true });
        stage.replaceChildren(mon);
        k.sound('whoosh');
        mon.sew(part, { at: k.at, sound: k.sound, ms: 1000 });
        if (i === 2) k.at(1650, () => { mon.classList.add('ff-alive', 'ff-wake'); k.sound('boing'); });
      }));
    } },
    { say: 'Everybody else guesses the scene.', ms: 5600, draw(box, k) {
      const opt = t => h('div', 'ff-opt', ...t.split(' ').map(x => h('span', '', x)));
      const a = ['🐔', '🧑‍🚀', '🧙'].map(opt), b = ['🏈', '🩰', '🍕'].map(opt), f = k.phone(k.people[3], ...a);
      f.classList.add('ff-tutbig');
      box.append(h('div', 'ff-tutmon', monster(EX)), f);
      k.sound('whoosh');
      k.at(700, () => k.tap(a[1], () => a[1].append(h('b', '', '✓'))));
      k.at(2300, () => { f.querySelector('.screen').replaceChildren(...b); k.sound('whoosh'); });
      k.at(3000, () => k.tap(b[1], () => b[1].append(h('b', '', '✓'))));
    } },
    { say: 'Right! Points for you and the artists.', ms: 4200, draw(box, k) {
      const mon = monster(EX), pals = k.people.map(p => h('div', 'ff-pal', face(p), h('b', 'ff-nm', p.name)));
      mon.classList.add('ff-wake');
      box.append(h('div', 'ff-tutmon', mon), h('div', 'ff-tutside', h('div', 'ff-truth', '🧑‍🚀', h('b', '', '+'), '🩰', h('b', 'ff-tick', '✓')), h('div', 'ff-pals', pals[3]), h('div', 'ff-pals', ...pals.slice(0, 3))));
      k.sound('reveal');
      const win = (e, t) => e.append(h('b', 'ff-plus', t));
      k.at(700, () => { win(pals[3], '+150'); k.sound('score'); });
      k.at(1900, () => { pals.slice(0, 3).forEach(e => win(e, '+100')); k.sound('score'); });
    } },
    { say: 'Then vote for the funniest part!', ms: 5400, draw(box, k) {
      const row = h('div', 'ff-lineup ff-n3');
      EX.artists.forEach((a, i) => row.append(h('div', 'ff-entry', sheet(a, EX), h('div', 'ff-by', face(k.people[i]), h('b', 'ff-nm', k.people[i].name)), h('div', 'ff-votes'))));
      box.append(row);
      k.sound('whoosh');
      [[3, 2], [0, 2], [2, 0], [1, 2]].forEach(([p, to], i) => k.at(700 + i * 520, () => { row.children[to].querySelector('.ff-votes').append(face(k.people[p])); k.sound('pop'); }));
      k.at(3100, () => { [...row.children].forEach((e, i) => e.classList.add(i === 2 ? 'ff-won' : 'ff-lost')); row.children[2].append(h('b', 'ff-plus', '+75')); k.sound('fanfare'); });
    } },
  ],
};
