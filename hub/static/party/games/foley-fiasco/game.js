// Foley Fiasco — Homebase Party Games v1 (Host TV + Phone Player + Bot)
// Zero-dependency ES module, CSP-clean (DOM/SVG APIs only, no external URLs).

import { PADS, PAD_BY_ID, STORIES, pickStoryChoices, AWARD_NOTES } from './content.js';

export const meta = {
  id: 'foley-fiasco',
  title: 'Foley Fiasco',
  tagline: 'Perform silly stories live using only cartoon sound effects!',
  minPlayers: 3,
  maxPlayers: 10,
  minutes: 9,
  howTo: [
    'One player enters the sound booth with a secret story and 9 cartoon sound pads.',
    'Tap pads on your phone—the TV blasts the sounds live while everyone listens for 8 seconds.',
    'Once guessing opens, tap the matching story title on your phone before time runs out!',
  ],
  accent: '#f97316',
};

const USED_STORAGE_KEY = 'party:foley-fiasco:used';
const SVG_NS = 'http://www.w3.org/2000/svg';
const CHOICE_LETTERS = ['A', 'B', 'C', 'D', 'E'];
const FALLBACK_COLORS = [
  '#f97316',
  '#38bdf8',
  '#a78bfa',
  '#f472b6',
  '#4ade80',
  '#facc15',
  '#fb7185',
  '#22d3ee',
  '#818cf8',
  '#fb923c',
];

const DURATIONS = {
  prep: 8,
  listen: 8,
  perform: 22,
  guessWindowMs: 30000,
  replay: 4.5,
  scores: 7,
};

const MAX_TAPS_PER_SEC = 8;
const MAX_EVENTS_PER_TURN = 180;
const STORY_BY_ID = Object.fromEntries(STORIES.map((s) => [s.id, s]));

// ============================================================================
// Pure Utilities & Safe DOM / SVG Builders
// ============================================================================

function turnsForCount(n) {
  if (n <= 3) return 6;
  if (n === 4) return 8;
  if (n === 5) return 6;
  if (n === 6) return 6;
  if (n === 7) return 7;
  return 8;
}

function shuffleWith(list, ctx) {
  const copy = [...list];
  if (ctx && typeof ctx.shuffle === 'function') {
    const out = ctx.shuffle(copy);
    return Array.isArray(out) ? out : copy;
  }
  const rng = ctx && typeof ctx.rng === 'function' ? ctx.rng : Math.random;
  for (let i = copy.length - 1; i > 0; i -= 1) {
    const j = Math.floor(rng() * (i + 1));
    [copy[i], copy[j]] = [copy[j], copy[i]];
  }
  return copy;
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function readUsedStoryIds() {
  try {
    if (typeof localStorage === 'undefined') return [];
    const raw = localStorage.getItem(USED_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((x) => typeof x === 'string') : [];
  } catch {
    return [];
  }
}

function writeUsedStoryIds(ids) {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(USED_STORAGE_KEY, JSON.stringify(ids));
  } catch {
    // Safe no-op in Node or restricted storage contexts
  }
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      node.setAttribute(k, String(v));
    }
  }
  return node;
}

function initialsOf(name) {
  const clean = String(name || '?').trim();
  if (!clean) return '?';
  const parts = clean.split(/\s+/);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return clean.slice(0, 2).toUpperCase();
}

/* ---- drawing: a radio studio in wood and velvet, everything with an ink edge ---- */
const INK = '#14172e';
const INKED = { stroke: INK, 'stroke-width': 5, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' };
const LETTER_COLORS = ['#f0412e', '#ffcb1f', '#2bb673', '#3d8bff', '#c06bff'];
const calm = () => typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion:reduce)').matches;

// shapes: [tag, attributes]. Every shape gets the ink edge unless it says otherwise.
function drawing(viewBox, className, shapes) {
  const svg = svgEl('svg', { viewBox, class: className, 'aria-hidden': 'true', focusable: 'false' });
  for (const [tag, attrs, kids] of shapes) {
    const n = svgEl(tag, tag === 'g' ? attrs : { ...INKED, ...attrs });
    for (const [t, a] of kids || []) n.appendChild(svgEl(t, { ...INKED, ...a }));
    svg.appendChild(n);
  }
  return svg;
}
const line = (d, w = 5, stroke = INK) => ['path', { d, fill: 'none', stroke, 'stroke-width': w }];
const cord = (d, w, color) => [line(d, w + 8), line(d, w, color)]; // a coloured line with an ink edge
const dot = (cx, cy, r, fill = INK) => ['circle', { cx, cy, r, fill, 'stroke-width': 0 }];

const PAD_ART = {
  tiptoe: () => [
    ['g', { transform: 'translate(90 82) rotate(27) scale(.86) translate(-88 -80)' }, [
      ['path', { d: 'M18 46V12h20v32z', fill: '#fff' }], line('M18 22h20', 5, '#3d8bff'),
      ['path', { d: 'M14 74V44c0-6 4-8 9-8h13c5 13 13 18 24 20l18 4c8 2 10 8 10 14z', fill: '#f0412e' }],
      ['path', { d: 'M12 74h78v10H12z', fill: '#fff' }], line('M42 46l-8 8M52 53l-7 9'),
    ]],
    line('M8 90h34M14 76h14', 6),
  ],
  creak: () => [
    ['path', { d: 'M16 6h70v88H16z', fill: INK }],
    ['path', { d: 'M16 6l42 10v82L16 94z', fill: '#c9772f' }], line('M25 20l23 5v24l-23-3zM25 60l23 2v22l-23-3z', 4),
    ['circle', { cx: 51, cy: 56, r: 4.5, fill: '#ffcb1f', 'stroke-width': 3 }],
    dot(66, 40, 6.5, '#fff'), dot(79, 40, 6.5, '#fff'), dot(65, 41, 3), dot(78, 41, 3),
  ],
  boing: () => [
    ...cord('M34 46l34 6-36 7 36 7-36 7 34 7', 6, '#fff'),
    ['path', { d: 'M22 82h56v13H22z', fill: '#f0412e' }],
    ['circle', { cx: 50, cy: 25, r: 20, fill: '#ffcb1f' }], dot(43, 21, 3.4), dot(57, 21, 3.4), line('M40 29c5 8 15 8 20 0', 4),
    line('M14 20c-6 8-6 18 0 26M86 20c6 8 6 18 0 26', 5),
  ],
  whistle: () => [
    ...cord('M8 38h50c17 0 17-26 1-26-10 0-12 10-5 14', 7, '#fff'),
    ...cord('M20 57h58c19 0 17 26 2 24-8-1-9-9-4-12', 7, '#fff'),
    ...cord('M8 76h34c13 0 11 17 0 15', 7, '#fff'),
  ],
  crash: () => [
    ['path', { d: starPath(50, 50, 49, 33, 12), fill: '#ffcb1f' }],
    ['path', { d: 'M46 20a30 30 0 0 0-2 59l-5-14 9-13-9-15z', fill: '#fff', transform: 'rotate(-10 46 50)' }],
    ['path', { d: 'M54 20a30 30 0 0 1 2 59l-5-14 9-13-9-15z', fill: '#fff', transform: 'translate(3 1) rotate(10 54 50)' }],
    line('M27 40c-4 8-3 16 1 22M75 40c4 8 3 16-1 22', 4, '#3d8bff'),
  ],
  quack: () => [
    ['path', { d: 'M20 60c-7 12-8 24-6 37h52c3-14 0-26-6-37z', fill: '#ffcb1f' }],
    line('M36 14c-6-4-7-9-4-12M42 12c-1-5 1-9 5-10'),
    ['circle', { cx: 42, cy: 40, r: 28, fill: '#ffcb1f' }],
    ['path', { d: 'M62 34l32-13c5 11-6 21-30 23z', fill: '#ff7a1a' }], ['path', { d: 'M63 47l25 10c-4 10-19 9-28-1z', fill: '#ff7a1a' }],
    ['circle', { cx: 47, cy: 32, r: 9, fill: '#fff', 'stroke-width': 4 }], dot(50, 33, 4),
  ],
  splash: () => [
    ['path', { d: 'M6 64c5-20 15-14 20-4 1-20 6-36 11-36s9 16 13 28c3-14 8-32 13-32s9 24 10 40c5-10 16-12 21 4-3 24-22 32-44 32S9 88 6 64z', fill: '#39b8ff' }],
    line('M22 76c8 8 18 10 28 10', 5, '#fff'),
    ...[[18, 30], [50, 16], [82, 28]].map(([x, y]) => ['path', { d: `M${x} ${y - 13}c-9 12-7 19 0 19s9-7 0-19z`, fill: '#39b8ff', 'stroke-width': 4 }]),
  ],
  organ: () => [
    ['path', { d: 'M18 94V46C18-6 82-6 82 46v48l-11-10-10 10-11-10-10 10-11-10z', fill: '#fff' }],
    ['path', { d: 'M18 56C6 54 4 42 8 36M82 56c12-2 14-14 10-20', fill: 'none' }],
    ['ellipse', { cx: 39, cy: 38, rx: 5, ry: 8, fill: INK, 'stroke-width': 0 }], ['ellipse', { cx: 61, cy: 38, rx: 5, ry: 8, fill: INK, 'stroke-width': 0 }],
    ['ellipse', { cx: 50, cy: 61, rx: 8, ry: 11, fill: INK, 'stroke-width': 0 }],
  ],
  trombone: () => [
    ...cord('M12 26h38c19 0 23 12 22 28', 10, '#ffcb1f'),
    ...cord('M24 26v18h22V28', 6, '#ffcb1f'),
    ['path', { d: 'M4 15h9v22H4z', fill: '#fff' }],
    ['path', { d: 'M62 50h20l15 30c-14 9-36 9-50 0z', fill: '#ffcb1f' }],
    ['path', { d: 'M22 60c-9 12-7 20 0 20s9-8 0-20zM33 78c-7 9-5 15 0 15s7-6 0-15z', fill: '#39b8ff', 'stroke-width': 4 }],
  ],
};

function starPath(cx, cy, r, q, n, squash = 1, wobble = 0) {
  return `M${Array.from({ length: n * 2 }, (_, i) => {
    const a = (Math.PI * i) / n - Math.PI / 2;
    const d = (i % 2 ? q : r) * (1 + wobble * Math.sin(i * 7.3));
    return `${(cx + d * Math.cos(a)).toFixed(1)} ${(cy + d * squash * Math.sin(a)).toFixed(1)}`;
  }).join('L')}z`;
}

const padIcon = (id, className = 'ff-icon') => drawing('-4 -4 108 108', className, (PAD_ART[id] || PAD_ART.trombone)());

const micArt = () => drawing('0 0 200 380', 'ff-mic', [
  ...cord('M100 250v140', 16, '#8b93a7'),
  line('M22 104v46c0 122 156 122 156 0v-46', 22), line('M22 104v46c0 122 156 122 156 0v-46', 10, '#f2b632'),
  ['path', { d: 'M40 96c0-116 120-116 120 0v62c0 88-120 88-120 0z', fill: '#e8ecf4', 'stroke-width': 8 }],
  line('M46 66h108M42 88h116M42 164h116M50 186h100M66 206h68M56 44h88', 7, '#8b93a7'),
  line('M100 14v88M100 154v66', 7, '#8b93a7'),
  ['path', { d: 'M32 104h136v42H32z', fill: '#f0412e', 'stroke-width': 8 }], line('M46 118h60', 7, '#ff9b8d'),
  line('M60 38c-8 10-10 22-10 34', 9, '#fff'),
]);

const headphones = () => drawing('0 0 260 240', 'ff-cans', [
  line('M30 126C18-24 242-24 230 126', 30), line('M30 126C18-24 242-24 230 126', 15, '#f0412e'),
  ...[8, 212].map((x) => ['rect', { x, y: 104, width: 40, height: 78, rx: 17, fill: '#f0412e', 'stroke-width': 8 }]),
]);

const earArt = () => drawing('0 0 200 240', 'ff-ear', [
  ['path', { d: 'M58 214c-26-20-14-52-24-84C10 54 58 10 108 12c58 2 84 58 62 104-12 26-34 32-40 58-8 38-42 62-72 40z', fill: '#ffc08a', 'stroke-width': 9 }],
  line('M66 122C46 66 78 40 108 44c36 4 48 38 32 64-10 16-28 20-34 40', 9), line('M78 104c14-18 34-10 34 6 0 14-16 18-24 32-6 12 2 22-8 32', 9),
]);

const avatarText = (p) => {
  const a = p?.avatar ? String(p.avatar).trim() : '';
  return a && a.length <= 4 ? a : initialsOf(p?.name);
};
function face(p, className = '') {
  const n = el('span', `ff-face ${className}`.trim(), avatarText(p));
  n.style.setProperty('--c', p?.color || '#ffcb1f');
  return n;
}
function letterTile(i) {
  const n = el('b', 'ff-letter', CHOICE_LETTERS[i] || String(i + 1));
  n.style.setProperty('--c', LETTER_COLORS[i % LETTER_COLORS.length]);
  return n;
}
function sticker(padId, className = '') {
  const n = el('span', `ff-sticker ${className}`.trim());
  n.style.setProperty('--c', PAD_BY_ID[padId]?.color || '#fff');
  n.appendChild(padIcon(padId));
  return n;
}
function padTile(pad, order) {
  const b = el('button', `ff-pad${order ? ' hint' : ''}`);
  b.type = 'button';
  b.style.setProperty('--c', pad.color);
  b.appendChild(padIcon(pad.id));
  b.appendChild(el('span', 'ff-pad-word', pad.label));
  if (order) b.appendChild(el('b', 'ff-order', order));
  return b;
}

/* ---- the studio: one set for the whole game. The TV and the tutorial both use it. ---- */
function buildStudio() {
  const root = el('div', 'ff-scene');
  const set = el('div', 'ff-set');
  const wall = el('div', 'ff-wall');
  const star = el('div', 'ff-star');
  const body = el('div', 'ff-body');
  const head = el('div', 'ff-head');
  const emoji = el('span', 'ff-emoji');
  head.append(emoji, headphones());
  const script = el('div', 'ff-script', '?');
  const mic = el('div', 'ff-micbox');
  mic.appendChild(micArt());
  star.append(body, head, script, mic);
  const lamp = el('div', 'ff-lamp');
  lamp.appendChild(el('span', '', 'ON AIR'));
  const desk = el('div', 'ff-desk');
  const trail = el('div', 'ff-trail');
  desk.appendChild(trail);
  const left = el('div', 'ff-curtain l');
  const right = el('div', 'ff-curtain r');
  const scallops = (y) => Array.from({ length: 20 }, (_, i) => `Q${1560 - i * 80} ${y + 46} ${1520 - i * 80} ${y}`).join('');
  const valance = drawing('0 0 1600 82', 'ff-valance', [['path', { d: `M0 0H1600V46${scallops(46)}z`, fill: '#a3193f', 'stroke-width': 7 }], line(`M1600 34${scallops(34)}`, 6, '#f2b632')]);
  set.append(wall, star, desk, left, right, valance, lamp);
  const layer = el('div', 'ff-layer');
  const bursts = el('div', 'ff-bursts');
  root.append(set, layer, bursts);
  let n = 0;
  return {
    root, layer, trail,
    // say: which parts of the set are on. live: lamp, closed: curtain, side: animal moves left, gone: no animal, reading: secret script
    state(on) { for (const k of ['live', 'closed', 'side', 'gone', 'reading']) root.classList.toggle(k, Boolean(on[k])); },
    star(p) { emoji.textContent = avatarText(p); star.style.setProperty('--c', p?.color || '#ffcb1f'); },
    jump() {
      if (calm() || typeof set.animate !== 'function') return;
      const s = n % 2 ? 1 : -1;
      set.animate([{ transform: 'none' }, { transform: `translate(${s}rem,-1.6rem) rotate(${s * 0.9}deg)` }, { transform: `translate(${-s * 0.6}rem,.7rem) rotate(${-s * 0.5}deg)` }, { transform: 'none' }], { duration: 340, easing: 'ease-out' });
      lamp.animate([0, 13, -10, 6, -3, 0].map((r) => ({ transform: `rotate(${r * s}deg)` })), { duration: 900, easing: 'ease-out' });
      mic.animate([0, 14, -9, 5, 0].map((r) => ({ transform: `rotate(${r * s}deg)` })), { duration: 480, easing: 'ease-out' });
      head.animate([{ transform: 'none' }, { transform: 'scale(1.14,.82)' }, { transform: `translateY(-3rem) scale(.92,1.12) rotate(${s * 7}deg)` }, { transform: 'none' }], { duration: 420, easing: 'ease-out' });
    },
    burst(padId) {
      const pad = PAD_BY_ID[padId];
      if (!pad) return;
      n += 1;
      this.jump();
      const [x, y, r] = [[-9, -1, -6], [11, 2, 5], [-3, 3, 4], [9, -2, -4], [-12, 3, 6]][n % 5];
      const k = PADS.indexOf(pad);
      const b = el('div', 'ff-burst');
      for (const [a, v] of Object.entries({ '--x': `${x}rem`, '--y': `${y}rem`, '--r': `${r}deg`, '--c': pad.color, '--f': `${Math.min(17, 116 / pad.burst.length)}rem` })) b.style.setProperty(a, v);
      const pts = 13 + (k % 4) * 2;
      const q = 76 - (k % 3) * 4;
      b.appendChild(drawing('-6 -6 212 136', 'ff-boom', [
        ['path', { d: starPath(103, 65, 100, q + 2, pts, 0.6, 0.05), fill: INK }],
        ['path', { d: starPath(100, 60, 100, q, pts, 0.6, 0.05), fill: pad.color, 'stroke-width': 2.4 }],
        ['path', { d: starPath(100, 60, 84, q - 13, pts, 0.6, 0.05), fill: '#fff', 'stroke-width': 0 }],
      ]));
      b.append(padIcon(pad.id), el('span', 'ff-sfx', pad.burst));
      bursts.appendChild(b);
      while (bursts.children.length > 3) bursts.firstChild.remove();
      setTimeout(() => b.remove(), 1500);
    },
    hush() { bursts.replaceChildren(); },
  };
}
const answerCard = (choice, i) => {
  const n = el('div', `ff-answer${choice.title.length > 26 ? ' long' : ''}`);
  n.style.setProperty('--i', i);
  n.append(letterTile(i), el('span', '', choice.title));
  return n;
};

// ============================================================================
// Procedural Cartoon WebAudio Synths (TV ONLY, 4-voice cap, compressor bus)
// ============================================================================

const AUDIO_BUS_CACHE = new WeakMap();

function getAudioBus(ac) {
  let bus = AUDIO_BUS_CACHE.get(ac);
  if (bus) return bus;

  const compressor = ac.createDynamicsCompressor();
  compressor.threshold.value = -14;
  compressor.knee.value = 18;
  compressor.ratio.value = 8;
  compressor.attack.value = 0.003;
  compressor.release.value = 0.15;

  const master = ac.createGain();
  master.gain.value = 0.85;

  compressor.connect(master);
  master.connect(ac.destination);

  // Reusable 1.2s white noise buffer
  const sampleRate = ac.sampleRate || 44100;
  const length = Math.floor(sampleRate * 1.2);
  const noiseBuffer = ac.createBuffer(1, length, sampleRate);
  const data = noiseBuffer.getChannelData(0);
  for (let i = 0; i < length; i += 1) {
    data[i] = Math.random() * 2 - 1;
  }

  bus = { compressor, master, noiseBuffer, voices: [] };
  AUDIO_BUS_CACHE.set(ac, bus);
  return bus;
}

function allocateVoice(ac, bus, durationSec) {
  const now = ac.currentTime;
  bus.voices = bus.voices.filter((v) => v.stopAt > now);
  while (bus.voices.length >= 4) {
    const oldest = bus.voices.shift();
    try {
      oldest.gain.gain.cancelScheduledValues(now);
      oldest.gain.gain.setValueAtTime(Math.max(0.0001, oldest.gain.gain.value), now);
      oldest.gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.02);
    } catch {
      // Ignore already-finished voice
    }
  }
  const voiceGain = ac.createGain();
  voiceGain.gain.setValueAtTime(1, now);
  voiceGain.connect(bus.compressor);
  bus.voices.push({ stopAt: now + durationSec + 0.05, gain: voiceGain });
  return voiceGain;
}

function playFoleySound(ac, padId) {
  try {
    if (!ac || typeof ac.createOscillator !== 'function') return;
    if (ac.state !== 'running') return;
    const bus = getAudioBus(ac);
    const t = ac.currentTime + 0.005;
    const p = 0.95 + Math.random() * 0.1; // +-5% natural pitch variation

    switch (padId) {
      case 'tiptoe': {
        // 3 quick ascending staccato pizzicato plucks
        const out = allocateVoice(ac, bus, 0.45);
        const notes = [523.25, 659.25, 783.99];
        notes.forEach((freq, idx) => {
          const st = t + idx * 0.115;
          const osc = ac.createOscillator();
          const sub = ac.createOscillator();
          const g = ac.createGain();
          osc.type = 'triangle';
          sub.type = 'sine';
          osc.frequency.setValueAtTime(freq * p * 1.09, st);
          osc.frequency.exponentialRampToValueAtTime(freq * p, st + 0.025);
          sub.frequency.setValueAtTime(freq * p * 2, st);
          g.gain.setValueAtTime(0.0001, st);
          g.gain.linearRampToValueAtTime(0.55, st + 0.008);
          g.gain.exponentialRampToValueAtTime(0.0001, st + 0.095);
          const subG = ac.createGain();
          subG.gain.value = 0.22;
          osc.connect(g);
          sub.connect(subG);
          subG.connect(g);
          g.connect(out);
          osc.start(st);
          sub.start(st);
          osc.stop(st + 0.105);
          sub.stop(st + 0.105);
        });
        break;
      }

      case 'creak': {
        // Resonant bandpass sawtooth slow groan with hinge wobble
        const out = allocateVoice(ac, bus, 0.72);
        const osc = ac.createOscillator();
        const lfo = ac.createOscillator();
        const lfoGain = ac.createGain();
        const bp = ac.createBiquadFilter();
        const g = ac.createGain();

        osc.type = 'sawtooth';
        osc.frequency.setValueAtTime(128 * p, t);
        osc.frequency.linearRampToValueAtTime(212 * p, t + 0.22);
        osc.frequency.linearRampToValueAtTime(152 * p, t + 0.42);
        osc.frequency.linearRampToValueAtTime(255 * p, t + 0.65);

        lfo.type = 'sine';
        lfo.frequency.setValueAtTime(16, t);
        lfo.frequency.linearRampToValueAtTime(10, t + 0.65);
        lfoGain.gain.value = 19;
        lfo.connect(lfoGain);
        lfoGain.connect(osc.frequency);

        bp.type = 'bandpass';
        bp.Q.value = 7.5;
        bp.frequency.setValueAtTime(480 * p, t);
        bp.frequency.exponentialRampToValueAtTime(980 * p, t + 0.35);
        bp.frequency.exponentialRampToValueAtTime(520 * p, t + 0.66);

        g.gain.setValueAtTime(0.0001, t);
        g.gain.linearRampToValueAtTime(0.75, t + 0.05);
        g.gain.setValueAtTime(0.65, t + 0.52);
        g.gain.exponentialRampToValueAtTime(0.0001, t + 0.68);

        osc.connect(bp);
        bp.connect(g);
        g.connect(out);
        osc.start(t);
        lfo.start(t);
        osc.stop(t + 0.7);
        lfo.stop(t + 0.7);
        break;
      }

      case 'boing': {
        // FM spring wobble sweeping 140Hz -> 540Hz -> 210Hz
        const out = allocateVoice(ac, bus, 0.66);
        const car = ac.createOscillator();
        const mod = ac.createOscillator();
        const modGain = ac.createGain();
        const g = ac.createGain();

        car.type = 'triangle';
        car.frequency.setValueAtTime(140 * p, t);
        car.frequency.exponentialRampToValueAtTime(540 * p, t + 0.14);
        car.frequency.exponentialRampToValueAtTime(210 * p, t + 0.6);

        mod.type = 'sine';
        mod.frequency.setValueAtTime(26, t);
        mod.frequency.exponentialRampToValueAtTime(11, t + 0.6);
        modGain.gain.setValueAtTime(185, t);
        modGain.gain.exponentialRampToValueAtTime(18, t + 0.6);

        g.gain.setValueAtTime(0.0001, t);
        g.gain.linearRampToValueAtTime(0.68, t + 0.015);
        g.gain.exponentialRampToValueAtTime(0.0001, t + 0.62);

        mod.connect(modGain);
        modGain.connect(car.frequency);
        car.connect(g);
        g.connect(out);
        car.start(t);
        mod.start(t);
        car.stop(t + 0.64);
        mod.stop(t + 0.64);
        break;
      }

      case 'whistle': {
        // Clean sine slide-whistle sweeping 650Hz -> 1950Hz -> 820Hz
        const out = allocateVoice(ac, bus, 0.58);
        const osc = ac.createOscillator();
        const harm = ac.createOscillator();
        const harmG = ac.createGain();
        const g = ac.createGain();

        osc.type = 'sine';
        harm.type = 'sine';
        osc.frequency.setValueAtTime(650 * p, t);
        osc.frequency.exponentialRampToValueAtTime(1950 * p, t + 0.22);
        osc.frequency.exponentialRampToValueAtTime(820 * p, t + 0.54);

        harm.frequency.setValueAtTime(1300 * p, t);
        harm.frequency.exponentialRampToValueAtTime(3900 * p, t + 0.22);
        harm.frequency.exponentialRampToValueAtTime(1640 * p, t + 0.54);
        harmG.gain.value = 0.1;

        g.gain.setValueAtTime(0.0001, t);
        g.gain.linearRampToValueAtTime(0.55, t + 0.025);
        g.gain.setValueAtTime(0.48, t + 0.42);
        g.gain.exponentialRampToValueAtTime(0.0001, t + 0.56);

        osc.connect(g);
        harm.connect(harmG);
        harmG.connect(g);
        g.connect(out);
        osc.start(t);
        harm.start(t);
        osc.stop(t + 0.57);
        harm.stop(t + 0.57);
        break;
      }

      case 'crash': {
        // Filtered white-noise smash + metallic FM clang + punchy low thud
        const out = allocateVoice(ac, bus, 0.62);

        // 1. Noise burst
        const noise = ac.createBufferSource();
        noise.buffer = bus.noiseBuffer;
        const hp = ac.createBiquadFilter();
        hp.type = 'highpass';
        hp.frequency.setValueAtTime(900, t);
        const nGain = ac.createGain();
        nGain.gain.setValueAtTime(0.7, t);
        nGain.gain.exponentialRampToValueAtTime(0.0001, t + 0.54);
        noise.connect(hp);
        hp.connect(nGain);
        nGain.connect(out);
        noise.start(t);
        noise.stop(t + 0.56);

        // 2. Metallic FM clang
        const fmMod = ac.createOscillator();
        const fmDepth = ac.createGain();
        fmMod.type = 'square';
        fmMod.frequency.setValueAtTime(193 * p, t);
        fmDepth.gain.setValueAtTime(240, t);
        fmDepth.gain.exponentialRampToValueAtTime(12, t + 0.42);
        fmMod.connect(fmDepth);
        [312, 487, 719].forEach((f, idx) => {
          const m = ac.createOscillator();
          const mg = ac.createGain();
          m.type = idx === 0 ? 'square' : 'triangle';
          m.frequency.setValueAtTime(f * p, t);
          fmDepth.connect(m.frequency);
          mg.gain.setValueAtTime(0.24 / (idx + 1), t);
          mg.gain.exponentialRampToValueAtTime(0.0001, t + 0.45);
          m.connect(mg);
          mg.connect(out);
          m.start(t);
          m.stop(t + 0.47);
        });
        fmMod.start(t);
        fmMod.stop(t + 0.47);

        // 3. Punchy low thud
        const thud = ac.createOscillator();
        const tg = ac.createGain();
        thud.type = 'sine';
        thud.frequency.setValueAtTime(140 * p, t);
        thud.frequency.exponentialRampToValueAtTime(38, t + 0.17);
        tg.gain.setValueAtTime(0.85, t);
        tg.gain.exponentialRampToValueAtTime(0.0001, t + 0.2);
        thud.connect(tg);
        tg.connect(out);
        thud.start(t);
        thud.stop(t + 0.22);
        break;
      }

      case 'quack': {
        // Nasal bandpass sawtooth double-quack (wah-wah)
        const out = allocateVoice(ac, bus, 0.46);
        const hits = [
          { offset: 0, dur: 0.15, pitch: 265 },
          { offset: 0.18, dur: 0.21, pitch: 245 },
        ];
        hits.forEach(({ offset, dur, pitch }) => {
          const st = t + offset;
          const osc = ac.createOscillator();
          const bp = ac.createBiquadFilter();
          const g = ac.createGain();
          osc.type = 'sawtooth';
          osc.frequency.setValueAtTime(pitch * p, st);
          osc.frequency.exponentialRampToValueAtTime(pitch * p * 0.84, st + dur);

          bp.type = 'bandpass';
          bp.Q.value = 5.5;
          bp.frequency.setValueAtTime(880 * p, st);
          bp.frequency.exponentialRampToValueAtTime(1720 * p, st + dur * 0.35);
          bp.frequency.exponentialRampToValueAtTime(760 * p, st + dur);

          g.gain.setValueAtTime(0.0001, st);
          g.gain.linearRampToValueAtTime(0.85, st + 0.015);
          g.gain.exponentialRampToValueAtTime(0.0001, st + dur);

          osc.connect(bp);
          bp.connect(g);
          g.connect(out);
          osc.start(st);
          osc.stop(st + dur + 0.02);
        });
        break;
      }

      case 'splash': {
        // Bandpass-swept noise splash + 3 bubbly high sine pops
        const out = allocateVoice(ac, bus, 0.58);
        const noise = ac.createBufferSource();
        noise.buffer = bus.noiseBuffer;
        const bp = ac.createBiquadFilter();
        bp.type = 'bandpass';
        bp.Q.value = 2.2;
        bp.frequency.setValueAtTime(360, t);
        bp.frequency.exponentialRampToValueAtTime(2500, t + 0.12);
        bp.frequency.exponentialRampToValueAtTime(640, t + 0.5);

        const ng = ac.createGain();
        ng.gain.setValueAtTime(0.0001, t);
        ng.gain.linearRampToValueAtTime(0.75, t + 0.025);
        ng.gain.exponentialRampToValueAtTime(0.0001, t + 0.52);

        noise.connect(bp);
        bp.connect(ng);
        ng.connect(out);
        noise.start(t);
        noise.stop(t + 0.54);

        // 3 bubbly pops
        const pops = [
          { off: 0.09, f0: 420, f1: 980 },
          { off: 0.2, f0: 540, f1: 1320 },
          { off: 0.31, f0: 460, f1: 1140 },
        ];
        pops.forEach(({ off, f0, f1 }) => {
          const st = t + off;
          const b = ac.createOscillator();
          const bg = ac.createGain();
          b.type = 'sine';
          b.frequency.setValueAtTime(f0 * p, st);
          b.frequency.exponentialRampToValueAtTime(f1 * p, st + 0.065);
          bg.gain.setValueAtTime(0.0001, st);
          bg.gain.linearRampToValueAtTime(0.42, st + 0.01);
          bg.gain.exponentialRampToValueAtTime(0.0001, st + 0.075);
          b.connect(bg);
          bg.connect(out);
          b.start(st);
          b.stop(st + 0.085);
        });
        break;
      }

      case 'organ': {
        // Dramatic diminished pipe-organ chord (D3, F3, Ab3, B3) with slow vibrato
        const out = allocateVoice(ac, bus, 0.96);
        const freqs = [146.83, 174.61, 207.65, 246.94];
        const lp = ac.createBiquadFilter();
        lp.type = 'lowpass';
        lp.frequency.setValueAtTime(2000, t);
        lp.frequency.exponentialRampToValueAtTime(900, t + 0.9);

        const g = ac.createGain();
        g.gain.setValueAtTime(0.0001, t);
        g.gain.linearRampToValueAtTime(0.62, t + 0.045);
        g.gain.setValueAtTime(0.55, t + 0.44);
        g.gain.exponentialRampToValueAtTime(0.0001, t + 0.92);

        const vib = ac.createOscillator();
        const vibG = ac.createGain();
        vib.type = 'sine';
        vib.frequency.value = 5.4;
        vibG.gain.value = 3.2;
        vib.connect(vibG);

        lp.connect(g);
        g.connect(out);

        freqs.forEach((f) => {
          const o1 = ac.createOscillator();
          const o2 = ac.createOscillator();
          const og = ac.createGain();
          o1.type = 'sawtooth';
          o2.type = 'triangle';
          o1.frequency.setValueAtTime(f * p, t);
          o2.frequency.setValueAtTime(f * 2 * p, t);
          vibG.connect(o1.frequency);
          vibG.connect(o2.frequency);
          og.gain.value = 0.25;
          o1.connect(og);
          o2.connect(og);
          og.connect(lp);
          o1.start(t);
          o2.start(t);
          o1.stop(t + 0.94);
          o2.stop(t + 0.94);
        });
        vib.start(t);
        vib.stop(t + 0.94);
        break;
      }

      case 'trombone': {
        // Classic descending wah-wah-waaaah muted brass slide
        const out = allocateVoice(ac, bus, 1.12);
        const notes = [
          { off: 0.0, dur: 0.16, f0: 233.08, f1: 229.0 },
          { off: 0.18, dur: 0.16, f0: 220.0, f1: 216.0 },
          { off: 0.36, dur: 0.16, f0: 207.65, f1: 203.0 },
          { off: 0.54, dur: 0.52, f0: 196.0, f1: 176.0, vibrato: true },
        ];
        notes.forEach(({ off, dur, f0, f1, vibrato }) => {
          const st = t + off;
          const osc = ac.createOscillator();
          const filt = ac.createBiquadFilter();
          const g = ac.createGain();

          osc.type = 'sawtooth';
          osc.frequency.setValueAtTime(f0 * p, st);
          osc.frequency.exponentialRampToValueAtTime(f1 * p, st + dur);

          if (vibrato) {
            const lfo = ac.createOscillator();
            const lg = ac.createGain();
            lfo.type = 'sine';
            lfo.frequency.value = 6.2;
            lg.gain.value = 6.5;
            lfo.connect(lg);
            lg.connect(osc.frequency);
            lfo.start(st);
            lfo.stop(st + dur + 0.03);
          }

          filt.type = 'bandpass';
          filt.Q.value = 3.2;
          filt.frequency.setValueAtTime(580, st);
          filt.frequency.exponentialRampToValueAtTime(1320, st + dur * 0.32);
          filt.frequency.exponentialRampToValueAtTime(480, st + dur);

          g.gain.setValueAtTime(0.0001, st);
          g.gain.linearRampToValueAtTime(0.8, st + 0.02);
          g.gain.setValueAtTime(0.68, st + dur * 0.72);
          g.gain.exponentialRampToValueAtTime(0.0001, st + dur);

          osc.connect(filt);
          filt.connect(g);
          g.connect(out);
          osc.start(st);
          osc.stop(st + dur + 0.03);
        });
        break;
      }

      default:
        break;
    }
  } catch {
    // Safe fallback if headless / AudioContext unavailable
  }
}

// ============================================================================
// Highlight Window Selection (4.0s densest slice, up to 12 events)
// ============================================================================

function selectHighlight(events) {
  if (!Array.isArray(events) || events.length === 0) {
    return [{ offsetSec: 0.8, pad: 'trombone' }];
  }

  const sorted = [...events]
    .filter((e) => e && PAD_BY_ID[e.pad])
    .sort((a, b) => a.t - b.t);

  if (sorted.length === 0) {
    return [{ offsetSec: 0.8, pad: 'trombone' }];
  }

  const WINDOW_MS = 4000;
  let bestStart = 0;
  let bestEnd = 0;
  let bestScore = -1;

  for (let i = 0; i < sorted.length; i += 1) {
    const startT = sorted[i].t;
    let j = i;
    const uniquePads = new Set();
    while (j < sorted.length && sorted[j].t - startT <= WINDOW_MS) {
      uniquePads.add(sorted[j].pad);
      j += 1;
    }
    const count = j - i;
    // Favor denser windows, with a small tie-breaker for pad variety
    const score = count * 10 + uniquePads.size;
    if (score > bestScore) {
      bestScore = score;
      bestStart = i;
      bestEnd = j;
    }
  }

  let slice = sorted.slice(bestStart, bestEnd);
  if (slice.length > 12) {
    const picked = [];
    for (let k = 0; k < 12; k += 1) {
      const idx = Math.round((k * (slice.length - 1)) / 11);
      picked.push(slice[idx]);
    }
    slice = picked;
  }

  const baseT = slice[0].t;
  const result = [];
  let prevSec = -1;
  for (const ev of slice) {
    let sec = 0.2 + ((ev.t - baseT) / 1000) * 0.9;
    if (prevSec >= 0 && sec - prevSec < 0.14) {
      sec = prevSec + 0.14;
    }
    sec = clamp(sec, 0.15, 3.85);
    result.push({ offsetSec: Number(sec.toFixed(3)), pad: ev.pad });
    prevSec = sec;
  }
  return result;
}

// ============================================================================
// Managed Timer Helper (pause / resume / remainingSec / cancel / ctx.timer)
// ============================================================================

function createManagedTimer(ctx, seconds, callback, opts = { show: true }) {
  const getNow = () => (ctx && typeof ctx.now === 'function' ? ctx.now() : Date.now());
  let remainingMs = Math.max(0, seconds * 1000);
  let startedAt = getNow();
  let paused = false;
  let done = false;
  let handle = null;
  let nativePause = false;

  const stopHandle = () => {
    if (!handle) return;
    if (typeof handle.stop === 'function') handle.stop();
    else if (typeof handle.cancel === 'function') handle.cancel();
    handle = null;
  };

  const fire = () => {
    if (done) return;
    done = true;
    handle = null;
    remainingMs = 0;
    callback();
  };

  const arm = (sec) => {
    const safeSec = Math.max(0.001, sec);
    startedAt = getNow();
    if (ctx && typeof ctx.timer === 'function') {
      handle = ctx.timer(safeSec, fire, opts);
    } else {
      const tid = setTimeout(fire, safeSec * 1000);
      handle = { stop: () => clearTimeout(tid) };
    }
  };

  arm(seconds);

  const stop = () => {
    if (done) return;
    done = true;
    stopHandle();
  };

  return {
    stop,
    cancel: stop,
    pause() {
      if (done || paused) return;
      paused = true;
      const elapsed = Math.max(0, getNow() - startedAt);
      remainingMs = Math.max(50, remainingMs - elapsed);
      if (handle && typeof handle.pause === 'function' && typeof handle.resume === 'function') {
        nativePause = true;
        handle.pause();
      } else {
        nativePause = false;
        stopHandle();
      }
    },
    resume() {
      if (done || !paused) return;
      paused = false;
      startedAt = getNow();
      if (nativePause && handle && typeof handle.resume === 'function') {
        handle.resume();
      } else {
        arm(remainingMs / 1000);
      }
    },
    remainingSec() {
      if (done) return 0;
      if (handle && typeof handle.remaining === 'function') {
        const r = handle.remaining();
        if (typeof r === 'number' && Number.isFinite(r)) return Math.max(0, r);
      }
      if (paused) return Math.max(0, remainingMs / 1000);
      const elapsed = Math.max(0, getNow() - startedAt);
      return Math.max(0, (remainingMs - elapsed) / 1000);
    },
    isDone() {
      return done;
    },
  };
}

// ============================================================================
// Host (TV) Implementation
// ============================================================================

export function createHost(ctx) {
  const rootEl = ctx?.el || ctx?.root || null;
  const hasDom = Boolean(rootEl && typeof document !== 'undefined');
  const rng = () => (ctx && typeof ctx.rng === 'function' ? ctx.rng() : Math.random());
  const now = () => (ctx && typeof ctx.now === 'function' ? ctx.now() : Date.now());

  let destroyed = false;
  let paused = false;
  let phaseTimer = null;
  let unlockTimer = null;
  let beats = []; // timers for what happens inside a phase: the replayed sounds, the steps of a reveal
  let heardTimer = null;

  let scene = null; // the studio on the TV

  // Authoritative game state
  const state = {
    stage: 'idle', // idle | prep | perform | replay | scores | ended
    phase: 'idle',
    turnIndex: 0,
    turnTotal: 6,
    rosterIds: [],
    performerQueue: [],
    storyIds: [],
    playersById: {},
    scores: {},
    stats: {},
    turn: null,
  };

  function readContextPlayers(explicitList) {
    const raw = explicitList ?? (typeof ctx?.players === 'function' ? ctx.players() : ctx?.players);
    return Array.isArray(raw) ? raw : [];
  }

  function normalizePlayer(p, idx) {
    const id = String(p.id);
    return {
      id,
      name: String(p.name || `Player ${idx + 1}`),
      color: p.color || FALLBACK_COLORS[idx % FALLBACK_COLORS.length],
      avatar: p.avatar || null,
      connected: p.connected !== false && !p.offline,
    };
  }

  function syncPlayersMap(list) {
    const prev = state.playersById;
    const next = {};
    list.forEach((p, idx) => {
      if (!p || p.id === undefined || p.id === null) return;
      const id = String(p.id);
      const existing = prev[id];
      const norm = normalizePlayer(p, idx);
      next[id] = {
        ...norm,
        color: p.color || existing?.color || norm.color,
      };
    });
    // Retain roster players who disappeared completely as disconnected so scores stay intact
    for (const pid of state.rosterIds) {
      if (!next[pid] && prev[pid]) {
        next[pid] = { ...prev[pid], connected: false };
      }
    }
    state.playersById = next;
  }

  function isConnected(playerId) {
    const p = state.playersById[playerId];
    return Boolean(p && p.connected);
  }

  function getPlayer(playerId) {
    return state.playersById[playerId] || {
      id: String(playerId),
      name: 'Player',
      color: '#f97316',
      avatar: null,
      connected: false,
    };
  }

  function ensurePlayerStats(pid) {
    if (!state.stats[pid]) {
      state.stats[pid] = {
        rightGuesses: 0,
        totalGuesses: 0,
        fastestGuessMs: null,
        performerTaps: 0,
        performerRightTotal: 0,
        performerEligibleTotal: 0,
        turnsPerformed: 0,
        perfectPerformances: 0,
      };
    }
    return state.stats[pid];
  }

  function clearAllTimers() {
    if (phaseTimer) {
      phaseTimer.cancel();
      phaseTimer = null;
    }
    if (unlockTimer) {
      unlockTimer.cancel();
      unlockTimer = null;
    }
    if (heardTimer) {
      heardTimer.cancel();
      heardTimer = null;
    }
    for (const t of beats) t.cancel();
    beats = [];
  }

  function getPerformElapsedMs() {
    if (!state.turn) return 0;
    const base = state.turn.performElapsedBaseMs || 0;
    if (paused || state.stage !== 'perform') return base;
    return base + Math.max(0, now() - (state.turn.performSegmentStartMs || now()));
  }

  function safeSave() {
    try {
      ctx?.save?.();
    } catch {
      // Ignore save errors in minimal test harnesses
    }
  }

  function safeSound(name) {
    try {
      ctx?.sound?.(name);
    } catch {
      // Ignore sound errors
    }
  }

  function safeSend(playerId, view) {
    try {
      if (typeof ctx?.setView === 'function') {
        ctx.setView(playerId, view);
      } else {
        ctx?.send?.(playerId, view);
      }
    } catch {
      // Ignore send errors
    }
  }

  function getAudioCtx() {
    try {
      return ctx?.audioContext?.() || null;
    } catch {
      return null;
    }
  }

  function connectedEligibleGuessers() {
    if (!state.turn) return [];
    return state.rosterIds.filter((id) => id !== state.turn.performerId && isConnected(id));
  }

  function checkAllConnectedGuessed() {
    if (destroyed || state.stage !== 'perform' || !state.turn || !state.turn.canGuess) return false;
    const eligible = connectedEligibleGuessers();
    if (eligible.length === 0) return false;
    if (eligible.every((id) => Boolean(state.turn.guesses[id]))) {
      endPerform();
      return true;
    }
    return false;
  }

  function buildSortedStandings() {
    return [...state.rosterIds]
      .sort((a, b) => {
        const scoreDiff = (state.scores[b] || 0) - (state.scores[a] || 0);
        if (scoreDiff !== 0) return scoreDiff;
        const rightDiff = (state.stats[b]?.rightGuesses || 0) - (state.stats[a]?.rightGuesses || 0);
        if (rightDiff !== 0) return rightDiff;
        return getPlayer(a).name.localeCompare(getPlayer(b).name);
      })
      .map((pid, idx) => ({
        playerId: pid,
        rank: idx + 1,
        score: state.scores[pid] || 0,
        delta: state.turn?.results?.deltas?.[pid] || 0,
        player: getPlayer(pid),
      }));
  }

  function buildPlayerView(playerId) {
    const turnNum = state.turnIndex + 1;
    const turnTotal = state.turnTotal;
    const isRoster = state.rosterIds.includes(playerId);

    if (!isRoster) {
      return {
        phase: state.phase,
        screen: 'late',
        role: 'late',
        turnNum,
        turnTotal,
        message: "You're in for the next game!",
      };
    }

    if (state.stage === 'ended') {
      const standings = buildSortedStandings();
      const me = standings.find((s) => s.playerId === playerId);
      return {
        phase: 'ended',
        screen: 'ended',
        role: 'player',
        rank: me?.rank || 1,
        place: 1 + standings.filter((s) => s.score > (me?.score || 0)).length, // the same place for the same score
        totalPlayers: standings.length,
        totalScore: me?.score || 0,
      };
    }

    if (!state.turn) {
      return { phase: state.phase, screen: 'wait', role: 'guesser', turnNum, turnTotal };
    }

    const isPerformer = playerId === state.turn.performerId;
    const performer = getPlayer(state.turn.performerId);
    const story = STORY_BY_ID[state.turn.storyId] || STORIES[0];

    if (state.stage === 'prep') {
      if (isPerformer) {
        return {
          phase: state.phase,
          screen: 'prep',
          role: 'performer',
          turnNum,
          turnTotal,
          storyTitle: story.title,
          cue: story.cue,
          suggestedPads: [...story.sounds],
          endsIn: Math.ceil(phaseTimer ? phaseTimer.remainingSec() : DURATIONS.prep),
        };
      }
      // Secrets rule: NO storyId, NO storyTitle, NO cue, NO suggestedPads for guessers!
      return {
        phase: state.phase,
        screen: 'prep',
        role: 'guesser',
        turnNum,
        turnTotal,
        performerName: performer.name,
        performerColor: performer.color,
        performerAvatar: performer.avatar,
        endsIn: Math.ceil(phaseTimer ? phaseTimer.remainingSec() : DURATIONS.prep),
      };
    }

    if (state.stage === 'perform') {
      if (isPerformer) {
        return {
          phase: state.phase,
          screen: 'perform',
          role: 'performer',
          turnNum,
          turnTotal,
          storyTitle: story.title,
          cue: story.cue,
          suggestedPads: [...story.sounds],
          canGuess: state.turn.canGuess,
          tapCount: state.turn.events.length,
          ...(state.turn.finished ? {} : { done: 'I am finished' }),
        };
      }
      // Secrets rule: choices contain ONLY { id, title }, NEVER the answer!
      return {
        phase: state.phase,
        screen: 'perform',
        role: 'guesser',
        turnNum,
        turnTotal,
        performerName: performer.name,
        performerColor: performer.color,
        performerAvatar: performer.avatar,
        canGuess: state.turn.canGuess,
        choices: state.turn.choices.map((c) => ({ id: c.id, title: c.title })),
        picked: state.turn.guesses[playerId]?.choiceId || null,
        heard: state.turn.events.slice(-6).map((e) => e.pad),
        heardCount: state.turn.events.length,
      };
    }

    if (state.stage === 'replay') {
      const res = state.turn.results;
      if (isPerformer) {
        return {
          phase: state.phase,
          screen: 'replay',
          role: 'performer',
          turnNum,
          turnTotal,
          storyTitle: res.storyTitle,
          rightCount: res.rightCount,
          eligibleCount: res.eligibleCount,
          perfect: res.perfectBonus,
          delta: res.deltas[playerId] || 0,
          totalScore: state.scores[playerId] || 0,
        };
      }
      const guess = state.turn.guesses[playerId];
      return {
        phase: state.phase,
        screen: 'replay',
        role: 'guesser',
        turnNum,
        turnTotal,
        storyTitle: res.storyTitle,
        picked: guess?.choiceId || null,
        pickedTitle: STORY_BY_ID[guess?.choiceId]?.title || '',
        correct: Boolean(guess && guess.choiceId === res.storyId),
        delta: res.deltas[playerId] || 0,
        totalScore: state.scores[playerId] || 0,
      };
    }

    if (state.stage === 'scores') {
      const standings = buildSortedStandings();
      const me = standings.find((s) => s.playerId === playerId);
      const nextPerformerId = state.turnIndex + 1 < state.turnTotal
        ? peekNextPerformer(state.turnIndex + 1)
        : null;
      return {
        phase: state.phase,
        screen: 'scores',
        role: isPerformer ? 'performer' : 'guesser',
        turnNum,
        turnTotal,
        rank: me?.rank || 1,
        place: 1 + standings.filter((s) => s.score > (me?.score || 0)).length, // the same place for the same score
        totalPlayers: standings.length,
        delta: me?.delta || 0,
        totalScore: me?.score || 0,
        nextPerformerName: nextPerformerId ? getPlayer(nextPerformerId).name : null,
        nextPerformerColor: nextPerformerId ? getPlayer(nextPerformerId).color : null,
        nextPerformerAvatar: nextPerformerId ? getPlayer(nextPerformerId).avatar : null,
        nextIsYou: nextPerformerId === playerId,
      };
    }

    return { phase: state.phase, screen: 'wait', role: 'guesser', turnNum, turnTotal };
  }

  // What each phone says at the top, who it waits for, and whether it can send emojis to the TV.
  function strips(playerId, view) {
    const performing = view.role === 'performer';
    const open = state.stage === 'perform' && state.turn.canGuess;
    const T = (icon, text, you = false) => ({ icon, text, you });
    if (view.screen === 'prep') return performing ? { turn: T('🤫', 'Your secret story', true) } : { turn: T('👂', 'Get ready to listen'), react: true };
    if (view.screen === 'perform' && performing) {
      return { turn: state.turn.finished ? T('🤔', 'They are guessing') : T('🎙️', 'Tap the sounds!', true), waitFor: waitingGuessers() };
    }
    if (view.screen === 'perform' && !open) return { turn: T('📺', 'Listen to the TV!'), react: true };
    if (view.screen === 'perform' && !view.picked) return { turn: T('👆', 'Which story was it?', true) };
    if (view.screen === 'perform') return { turn: T('✅', 'Good! Now wait'), waitFor: waitingGuessers(), react: true };
    if (view.screen === 'replay') return { turn: T('🥁', 'The answer is…'), react: true };
    if (view.screen === 'scores') return { turn: T('🏆', 'Your place now'), react: true };
    return {};
  }

  // The sounds appear on the listening phones too, at most twice a second.
  function tellListeners() {
    if (heardTimer) return;
    const tell = () => {
      state.turn.told = state.turn.events.length;
      for (const id of connectedEligibleGuessers()) safeSend(id, phoneView(id));
      heardTimer = createManagedTimer(ctx, 0.5, () => {
        heardTimer = null;
        if (state.stage === 'perform' && state.turn.told !== state.turn.events.length) tell();
      }, { show: false });
    };
    tell();
  }

  const phoneView = (id) => {
    const view = buildPlayerView(id);
    return { ...view, ...strips(id, view) };
  };

  function pushAllViews() {
    const allIds = new Set([...state.rosterIds, ...Object.keys(state.playersById)]);
    for (const pid of allIds) {
      safeSend(pid, phoneView(pid));
    }
  }

  // --------------------------------------------------------------------------
  // The TV
  // --------------------------------------------------------------------------

  function ensureScene() {
    if (!hasDom) return null;
    if (!scene || scene.root.parentNode !== rootEl) {
      scene = buildStudio();
      rootEl.replaceChildren(scene.root);
    }
    return scene;
  }

  // Something that happens later inside a phase. It follows Pause and goes away with the phase.
  function beat(sec, fn) {
    if (!hasDom) return;
    beats.push(createManagedTimer(ctx, sec, () => { if (!destroyed) fn(); }, { show: false }));
  }

  function hud(verb, withPerformer = true) {
    if (!hasDom) return;
    ctx.hud?.({ round: state.turnIndex + 1, of: state.turnTotal, who: withPerformer ? state.turn.performerId : null, verb });
  }

  const isLastTurn = () => state.turnIndex + 1 >= state.turnTotal;
  const waitingGuessers = () => (state.stage === 'perform' && state.turn?.canGuess
    ? connectedEligibleGuessers().filter((id) => !state.turn.guesses[id]) : []);
  function updateTvWaiting() {
    if (!hasDom) return;
    ctx.waitFor?.(state.stage === 'prep' ? [state.turn.performerId] : waitingGuessers());
  }

  function triggerTvBurst(padId) {
    if (!hasDom || !scene) return;
    if (state.stage === 'replay') {
      const next = scene.layer.querySelector('.ff-sticker.todo');
      next?.classList.remove('todo');
      scene.jump();
      return;
    }
    scene.burst(padId);
    addToTrail(scene.trail, padId, 6);
  }

  function addToTrail(node, padId, max) {
    if (!PAD_BY_ID[padId]) return;
    node.appendChild(sticker(padId));
    while (node.children.length > max) node.firstChild.remove();
  }

  // Whose turn it is: closed curtain, spotlight, one big animal. Then the curtain opens.
  function renderTvPrep(still) {
    if (!ensureScene()) return;
    const performer = getPlayer(state.turn.performerId);
    scene.star(performer);
    scene.hush();
    scene.trail.replaceChildren();
    const open = () => {
      scene.state({ reading: true });
      scene.layer.replaceChildren(el('div', 'ff-caption inked', 'A secret story…'));
      hud('Shh!');
      updateTvWaiting();
    };
    if (still) open();
    else {
      scene.state({ closed: true });
      ctx.hud?.(null);
      const who = el('div', 'ff-enter');
      who.appendChild(el('div', 'ff-last', isLastTurn() ? 'Last turn!' : 'Your turn!'));
      who.append(face(performer), el('div', 'ff-name inked', performer.name));
      scene.layer.replaceChildren(el('div', 'ff-spot'), who);
      safeSound(isLastTurn() ? 'fanfare' : 'turn');
      ctx.waitFor?.([]);
      beat(2.2, () => { open(); safeSound('whoosh'); });
    }
  }

  function renderTvPerform(still) {
    if (!ensureScene()) return;
    scene.star(getPlayer(state.turn.performerId));
    scene.hush();
    scene.layer.replaceChildren();
    scene.trail.replaceChildren();
    for (const ev of state.turn.events.slice(-6)) addToTrail(scene.trail, ev.pad, 6);
    if (state.turn.canGuess) openAnswers(still);
    else {
      scene.state({ live: true });
      hud('Listen!');
      if (!still) { scene.jump(); safeSound('thud'); }
    }
    updateTvWaiting();
  }

  const answers = (cls) => {
    const list = el('div', `ff-answers ${cls}`);
    list.append(...state.turn.choices.map(answerCard));
    return list;
  };
  function openAnswers(still) {
    if (!hasDom || !scene) return;
    scene.hush();
    scene.state({ live: true, side: true });
    scene.layer.replaceChildren(answers(still ? 'still' : 'drop'));
    hud('Guess!');
    updateTvWaiting();
  }

  // Wrong stories fall away, the right one is stamped, points land, then its sounds play once more.
  function renderTvReplay(elapsed = 0) {
    const res = state.turn?.results;
    if (!res || !ensureScene()) return;
    const still = elapsed > 0.5;
    scene.hush();
    scene.trail.replaceChildren();
    scene.star(getPlayer(state.turn.performerId));
    ctx.waitFor?.([]);
    const right = Math.max(0, state.turn.choices.findIndex((c) => c.id === res.storyId));
    if (!still) {
      const list = answers('still');
      scene.state({ live: true, side: true });
      scene.layer.replaceChildren(list);
      hud('It was…');
      safeSound('drum');
      [...list.children].filter((_, i) => i !== right).forEach((n, i) => beat(0.1 + i * 0.2, () => n.classList.add('fall')));
      beat(0.95, () => stamp(res, right, false));
    } else stamp(res, right, true, elapsed);
  }

  function stamp(res, right, still, elapsed = 0) {
    scene.state({ gone: true });
    const board = el('div', `ff-reveal${still ? ' still' : ''}`);
    const title = el('div', 'ff-title');
    title.append(letterTile(right), el('span', '', res.storyTitle), el('b', 'ff-stamp', 'THAT!'));
    const row = el('div', 'ff-again');
    row.style.setProperty('--n', res.highlight.length);
    res.highlight.forEach((h) => row.appendChild(sticker(h.pad, replayAt(h.offsetSec) > elapsed ? 'todo' : '')));
    const ids = [state.turn.performerId, ...res.rightIds, ...state.rosterIds.filter((id) => id !== state.turn.performerId && !res.rightIds.includes(id))];
    const people = el('div', `ff-people${ids.length > 6 ? ' many' : ''}`);
    people.style.setProperty('--n', ids.length);
    ids.forEach((id, i) => {
      const pts = res.deltas[id] || 0;
      const guess = state.turn.guesses[id];
      const n = el('div', `ff-person${pts ? ' won' : ''}${i ? '' : ' host'}`);
      n.style.setProperty('--i', i);
      const pic = face(getPlayer(id));
      if (!i) pic.appendChild(el('i', 'ff-tag', '🎙️'));
      else if (guess) pic.appendChild(letterTile(state.turn.choices.findIndex((c) => c.id === guess.choiceId)));
      n.append(el('div', 'ff-pts', pts ? `+${pts}` : i && !guess ? '💤' : '✗'), pic, el('div', 'ff-who', getPlayer(id).name));
      people.appendChild(n);
    });
    board.append(title, row, people);
    scene.layer.replaceChildren(board);
    const land = () => {
      board.classList.add('landed');
      hud(res.rightCount === 0 ? 'Nobody got it!' : res.perfectBonus ? 'Everybody got it!' : `${res.rightCount} got it!`);
    };
    if (still) { land(); return; }
    hud('THAT was it!');
    scene.jump();
    safeSound('reveal');
    beat(0.55, () => { land(); safeSound(res.rightCount ? 'score' : 'sad'); });
  }

  function whyOf(pid) {
    const res = state.turn?.results;
    if (!res) return '';
    if (pid === state.turn.performerId) return res.perfectBonus ? 'Everybody got it' : `${res.rightCount} of ${res.eligibleCount} got it`;
    if (!res.rightIds.includes(pid)) return state.turn.guesses[pid] ? 'Wrong story' : 'No answer';
    return res.deltas[pid] >= 130 ? 'Right, fast' : 'Right story';
  }

  function renderTvScores(still) {
    if (!ensureScene()) return;
    scene.hush();
    scene.trail.replaceChildren();
    scene.state({ gone: true });
    ctx.waitFor?.([]);
    hud('Scores', false);
    const table = el('div', `ff-table ${state.rosterIds.length < 6 ? 'few' : 'many'}`);
    const next = el('div', 'ff-next');
    const nextId = isLastTurn() ? null : peekNextPerformer(state.turnIndex + 1);
    if (nextId) next.append(el('div', 'inked', state.turnIndex + 2 >= state.turnTotal ? 'Last turn' : 'Next'), face(getPlayer(nextId)), el('div', 'ff-who', getPlayer(nextId).name));
    else next.append(el('div', 'inked', 'Who won?'), el('span', 'ff-cup', '🏆'));
    scene.layer.replaceChildren(table, next);
    ctx.fx?.standings(table, buildSortedStandings().map((r) => ({ p: r.player, from: r.score - r.delta, to: r.score, why: whyOf(r.playerId) })), { still });
  }

  // still: after a TV refresh. The end of each picture, without build up.
  function renderTvForCurrentStage(elapsedReplay) {
    if (!hasDom) return;
    if (state.stage === 'prep') renderTvPrep(true);
    else if (state.stage === 'perform') renderTvPerform(true);
    else if (state.stage === 'replay') renderTvReplay(Math.max(0.6, elapsedReplay));
    else if (state.stage === 'scores') renderTvScores(true);
  }

  // --------------------------------------------------------------------------
  // Phase Transitions
  // --------------------------------------------------------------------------

  function peekNextPerformer(turnIndex) {
    if (turnIndex < 0 || turnIndex >= state.performerQueue.length) return null;
    const scheduled = state.performerQueue[turnIndex];
    if (isConnected(scheduled)) return scheduled;

    for (let j = turnIndex + 1; j < state.performerQueue.length; j += 1) {
      const candidate = state.performerQueue[j];
      if (isConnected(candidate)) return candidate;
    }

    const connectedRoster = state.rosterIds.filter((id) => isConnected(id));
    if (connectedRoster.length > 0) {
      connectedRoster.sort(
        (a, b) => (state.stats[a]?.turnsPerformed || 0) - (state.stats[b]?.turnsPerformed || 0)
      );
      return connectedRoster[0];
    }

    return scheduled;
  }

  function pickTurnPerformer(turnIndex) {
    const scheduled = state.performerQueue[turnIndex];
    if (isConnected(scheduled)) return scheduled;

    // Swap ahead to the next connected player in remaining queue
    for (let j = turnIndex + 1; j < state.performerQueue.length; j += 1) {
      const candidate = state.performerQueue[j];
      if (isConnected(candidate)) {
        state.performerQueue[turnIndex] = candidate;
        state.performerQueue[j] = scheduled;
        return candidate;
      }
    }

    // Fallback: any connected roster player with fewest turns performed
    const connectedRoster = state.rosterIds.filter((id) => isConnected(id));
    if (connectedRoster.length > 0) {
      connectedRoster.sort(
        (a, b) => (state.stats[a]?.turnsPerformed || 0) - (state.stats[b]?.turnsPerformed || 0)
      );
      state.performerQueue[turnIndex] = connectedRoster[0];
      return connectedRoster[0];
    }

    return scheduled;
  }

  function startPrep() {
    if (destroyed) return;
    clearAllTimers();

    const turnNum = state.turnIndex + 1;
    const performerId = pickTurnPerformer(state.turnIndex);
    const storyId = state.storyIds[state.turnIndex] || STORIES[state.turnIndex % STORIES.length].id;
    const story = STORY_BY_ID[storyId] || STORIES[0];
    const choices = pickStoryChoices(story, STORIES, rng).map((c) => ({
      id: c.id,
      title: c.title,
    }));

    state.stage = 'prep';
    state.phase = `t${turnNum}-prep`;
    state.turn = {
      performerId,
      storyId: story.id,
      choices,
      canGuess: false,
      events: [],
      guesses: {},
      tapTimestamps: [],
      performElapsedBaseMs: 0,
      performSegmentStartMs: 0,
      unlockElapsedMs: 0,
      results: null,
    };

    phaseTimer = createManagedTimer(ctx, DURATIONS.prep, startPerform, { show: true, think: true });
    renderTvPrep();
    pushAllViews();
    safeSave();
  }

  function startPerform() {
    if (destroyed || !state.turn) return;
    clearAllTimers();

    const turnNum = state.turnIndex + 1;
    state.stage = 'perform';
    state.phase = `t${turnNum}-perform`;
    state.turn.canGuess = false;
    state.turn.events = [];
    state.turn.guesses = {};
    state.turn.tapTimestamps = [];
    state.turn.performElapsedBaseMs = 0;
    state.turn.performSegmentStartMs = now();
    state.turn.unlockElapsedMs = 0;

    unlockTimer = createManagedTimer(ctx, DURATIONS.listen, unlockGuessing, { show: false });
    phaseTimer = createManagedTimer(ctx, DURATIONS.perform, endPerform, { show: true, think: true });
    renderTvPerform();
    pushAllViews();
    safeSave();
  }

  function unlockGuessing() {
    if (destroyed || state.stage !== 'perform' || !state.turn || state.turn.canGuess) return;
    state.turn.canGuess = true;
    state.turn.unlockElapsedMs = getPerformElapsedMs();

    safeSound('ding');

    openAnswers();
    pushAllViews();
    safeSave();
  }

  // The performer pressed Done: guessing opens at once, and the turn ends when everybody has guessed.
  function onDone(id) {
    if (state.stage !== 'perform' || !state.turn || String(id) !== state.turn.performerId) return;
    state.turn.finished = true;
    unlockTimer?.stop();
    unlockGuessing();
    pushAllViews();
    safeSave();
  }

  function endPerform() {
    if (destroyed || state.stage !== 'perform' || !state.turn) return;
    clearAllTimers();

    const turn = state.turn;
    const story = STORY_BY_ID[turn.storyId] || STORIES[0];
    const performerId = turn.performerId;
    const deltas = {};
    const rightIds = [];
    const wrongIds = [];
    const noGuessIds = [];

    const nonPerformers = state.rosterIds.filter((id) => id !== performerId);
    const eligibleIds = nonPerformers.filter((id) => isConnected(id) || Boolean(turn.guesses[id]));
    const eligibleCount = Math.max(1, eligibleIds.length || nonPerformers.length);

    for (const pid of nonPerformers) {
      const guess = turn.guesses[pid];
      const st = ensurePlayerStats(pid);
      if (!guess) {
        noGuessIds.push(pid);
        deltas[pid] = 0;
        continue;
      }
      st.totalGuesses += 1;
      if (guess.choiceId === story.id) {
        const speedBonus = Math.round(50 * Math.max(0, 1 - (guess.offsetMs || 0) / DURATIONS.guessWindowMs));
        const pts = 100 + speedBonus;
        deltas[pid] = pts;
        state.scores[pid] = (state.scores[pid] || 0) + pts;
        rightIds.push(pid);
        st.rightGuesses += 1;
        if (st.fastestGuessMs === null || guess.offsetMs < st.fastestGuessMs) {
          st.fastestGuessMs = guess.offsetMs;
        }
      } else {
        deltas[pid] = 0;
        wrongIds.push(pid);
      }
    }

    const rightCount = rightIds.length;
    const perfectBonus = eligibleIds.length > 0 && rightCount === eligibleIds.length;
    const perfBase = Math.round(200 * (rightCount / Math.max(1, eligibleCount)));
    const perfPoints = Math.min(225, perfBase + (perfectBonus ? 25 : 0));

    deltas[performerId] = perfPoints;
    state.scores[performerId] = (state.scores[performerId] || 0) + perfPoints;

    const perfStats = ensurePlayerStats(performerId);
    perfStats.turnsPerformed += 1;
    perfStats.performerTaps += turn.events.length;
    perfStats.performerRightTotal += rightCount;
    perfStats.performerEligibleTotal += eligibleCount;
    if (perfectBonus) perfStats.perfectPerformances += 1;

    const highlight = selectHighlight(turn.events);
    turn.results = {
      storyId: story.id,
      storyTitle: story.title,
      deltas,
      rightIds,
      wrongIds,
      noGuessIds,
      eligibleCount,
      rightCount,
      perfectBonus,
      highlight,
    };

    startReplay(0);
  }

  // The best few seconds play again after the reveal, a little faster so they fit before the scores.
  const replayAt = (offsetSec) => 1.9 + offsetSec * 0.6;
  function scheduleHighlightTimers(highlight, alreadyElapsedSec) {
    for (const item of highlight) {
      const delaySec = replayAt(item.offsetSec) - alreadyElapsedSec;
      if (delaySec <= 0.01) continue;
      beats.push(createManagedTimer(ctx, delaySec, () => {
        if (destroyed || state.stage !== 'replay') return;
        playFoleySound(getAudioCtx(), item.pad);
        triggerTvBurst(item.pad);
      }, { show: false }));
    }
  }

  function startReplay(alreadyElapsedSec) {
    if (destroyed || !state.turn || !state.turn.results) return;
    clearAllTimers();

    const turnNum = state.turnIndex + 1;
    state.stage = 'replay';
    state.phase = `t${turnNum}-replay`;

    const remainingReplaySec = Math.max(0.25, DURATIONS.replay - (alreadyElapsedSec || 0));
    phaseTimer = createManagedTimer(ctx, remainingReplaySec, startScores, { show: true });
    renderTvReplay(alreadyElapsedSec || 0);
    scheduleHighlightTimers(state.turn.results.highlight, alreadyElapsedSec || 0);
    pushAllViews();
    safeSave();
  }

  function startScores() {
    if (destroyed) return;
    clearAllTimers();

    const turnNum = state.turnIndex + 1;
    state.stage = 'scores';
    state.phase = `t${turnNum}-scores`;

    phaseTimer = createManagedTimer(ctx, DURATIONS.scores, advanceTurnOrEnd, { show: true });
    renderTvScores();
    pushAllViews();
    safeSave();
  }

  function buildFinalScores() {
    const standings = buildSortedStandings();
    const notesByPlayer = {};
    const claimedAwards = new Set();

    // 1. Master Foley Artist (best performer hit ratio with >= 1 right)
    let bestFoley = null;
    let bestFoleyScore = 0;
    for (const row of standings) {
      const st = state.stats[row.playerId];
      if (!st || st.performerRightTotal <= 0) continue;
      const ratio = st.performerRightTotal / Math.max(1, st.performerEligibleTotal);
      const metric = ratio * 100 + st.performerRightTotal;
      if (metric > bestFoleyScore) {
        bestFoleyScore = metric;
        bestFoley = row.playerId;
      }
    }
    if (bestFoley) {
      notesByPlayer[bestFoley] = 'Master Foley Artist';
      claimedAwards.add(bestFoley);
    }

    // 2. Golden Ears (most correct guesses)
    let bestEars = null;
    let bestEarsCount = 0;
    for (const row of standings) {
      if (claimedAwards.has(row.playerId)) continue;
      const st = state.stats[row.playerId];
      if (st && st.rightGuesses > bestEarsCount) {
        bestEarsCount = st.rightGuesses;
        bestEars = row.playerId;
      }
    }
    if (bestEars) {
      notesByPlayer[bestEars] = 'Golden Ears';
      claimedAwards.add(bestEars);
    }

    // 3. Quickest Draw (fastest single correct guess)
    let fastestPid = null;
    let fastestMs = Infinity;
    for (const row of standings) {
      if (claimedAwards.has(row.playerId)) continue;
      const st = state.stats[row.playerId];
      if (st && st.fastestGuessMs !== null && st.fastestGuessMs < fastestMs) {
        fastestMs = st.fastestGuessMs;
        fastestPid = row.playerId;
      }
    }
    if (fastestPid) {
      notesByPlayer[fastestPid] = 'Quickest Draw';
      claimedAwards.add(fastestPid);
    }

    // 4. Fill remaining players with unique funny notes from AWARD_NOTES
    const shuffledNotes = shuffleWith(AWARD_NOTES, ctx);
    let noteIdx = 0;
    for (const row of standings) {
      if (!notesByPlayer[row.playerId]) {
        notesByPlayer[row.playerId] = shuffledNotes[noteIdx % shuffledNotes.length] || 'Couch Slapstick Legend';
        noteIdx += 1;
      }
    }

    return standings.map((row) => ({
      playerId: row.playerId,
      score: Math.round(row.score),
      note: notesByPlayer[row.playerId],
    }));
  }

  function advanceTurnOrEnd() {
    if (destroyed) return;
    clearAllTimers();

    if (state.turnIndex + 1 < state.turnTotal) {
      state.turnIndex += 1;
      startPrep();
      return;
    }

    state.stage = 'ended';
    state.phase = 'ended';
    const finalScores = buildFinalScores();
    pushAllViews();
    safeSave();
    try {
      ctx?.end?.(finalScores);
    } catch {
      // Ignore host callback error
    }
  }

  // --------------------------------------------------------------------------
  // Host Public API
  // --------------------------------------------------------------------------

  function start(initialPlayers) {
    if (destroyed) return;
    clearAllTimers();
    paused = false;

    const list = readContextPlayers(initialPlayers);
    syncPlayersMap(list);

    const activeIds = Object.keys(state.playersById);
    const shuffledRoster = shuffleWith(activeIds, ctx);
    state.rosterIds = shuffledRoster;
    state.turnTotal = turnsForCount(shuffledRoster.length);
    state.turnIndex = 0;

    state.performerQueue = [];
    for (let i = 0; i < state.turnTotal; i += 1) {
      state.performerQueue.push(shuffledRoster[i % Math.max(1, shuffledRoster.length)]);
    }

    state.scores = {};
    state.stats = {};
    for (const pid of shuffledRoster) {
      state.scores[pid] = 0;
      ensurePlayerStats(pid);
    }

    // No-repeat stories across 3+ games via localStorage
    const usedIds = readUsedStoryIds();
    let usedSet = new Set(usedIds);
    let unused = STORIES.filter((s) => !usedSet.has(s.id));
    if (unused.length < state.turnTotal) {
      usedSet = new Set();
      unused = [...STORIES];
    }
    const pickedStories = shuffleWith(unused, ctx).slice(0, state.turnTotal);
    state.storyIds = pickedStories.map((s) => s.id);
    writeUsedStoryIds([...usedSet, ...state.storyIds]);

    startPrep();
  }

  function onMessage(playerId, msg) {
    if (destroyed || paused || !msg || typeof msg !== 'object') return;
    const pid = String(playerId);
    if (!state.turn || msg.phase !== state.phase) return;

    // 1. Performer ready skip during prep
    if (state.stage === 'prep') {
      if (pid === state.turn.performerId && msg.ready === true) {
        startPerform();
      }
      return;
    }

    // 2. Live perform stage: pads & guesses
    if (state.stage === 'perform') {
      // Performer pad tap
      if (typeof msg.pad === 'string') {
        if (pid !== state.turn.performerId) return;
        if (!PAD_BY_ID[msg.pad]) return;

        // Sliding 1s rate cap: max 8 taps/sec
        const tNow = now();
        const cutoff = tNow - 1000;
        const stamps = state.turn.tapTimestamps;
        while (stamps.length > 0 && stamps[0] <= cutoff) {
          stamps.shift();
        }
        if (stamps.length >= MAX_TAPS_PER_SEC) return;
        stamps.push(tNow);

        const elapsedMs = Math.max(0, Math.round(getPerformElapsedMs()));
        if (state.turn.events.length < MAX_EVENTS_PER_TURN) {
          state.turn.events.push({ t: elapsedMs, pad: msg.pad });
        }

        playFoleySound(getAudioCtx(), msg.pad);
        triggerTvBurst(msg.pad);
        tellListeners();
        return;
      }

      // Guesser submission
      if (typeof msg.guess === 'string') {
        if (!state.turn.canGuess) return; // Strict 8s listen-only gate
        if (pid === state.turn.performerId) return;
        if (!state.rosterIds.includes(pid)) return; // Late joiners cannot guess
        if (state.turn.guesses[pid]) return; // One guess per player
        if (!state.turn.choices.some((c) => c.id === msg.guess)) return; // Unknown choice ID

        const offsetMs = Math.max(0, Math.round(getPerformElapsedMs() - (state.turn.unlockElapsedMs || 8000)));
        state.turn.guesses[pid] = { choiceId: msg.guess, offsetMs };

        safeSound('pop');
        pushAllViews();
        updateTvWaiting();
        if (!checkAllConnectedGuessed()) {
          safeSave();
        }
      }
    }
  }

  function onPlayers(playersList) {
    if (destroyed) return;
    const list = Array.isArray(playersList) ? playersList : readContextPlayers();
    syncPlayersMap(list);

    if (state.stage === 'idle' || state.stage === 'ended') return;

    // Push views to all connected players (including late joiners & reconnecting players)
    pushAllViews();
    updateTvWaiting();

    // If a player dropped during open guessing, check if all remaining connected guessers have locked in
    if (state.stage === 'perform' && state.turn?.canGuess) {
      checkAllConnectedGuessed();
    }
  }

  function skip() {
    if (destroyed || state.stage === 'idle' || state.stage === 'ended') return;
    paused = false;
    clearAllTimers();

    if (state.stage === 'prep') startPerform();
    else if (state.stage === 'perform') endPerform();
    else if (state.stage === 'replay') startScores();
    else if (state.stage === 'scores') advanceTurnOrEnd();
  }

  function pause() {
    if (destroyed || paused || state.stage === 'idle' || state.stage === 'ended') return;
    if (state.stage === 'perform' && state.turn) {
      state.turn.performElapsedBaseMs = getPerformElapsedMs();
    }
    paused = true;
    if (phaseTimer) phaseTimer.pause();
    if (unlockTimer) unlockTimer.pause();
    for (const t of beats) t.pause();
    if (heardTimer) heardTimer.pause();
  }

  function resume() {
    if (destroyed || !paused) return;
    paused = false;
    if (state.stage === 'perform' && state.turn) {
      state.turn.performSegmentStartMs = now();
    }
    if (phaseTimer) phaseTimer.resume();
    if (unlockTimer) unlockTimer.resume();
    for (const t of beats) t.resume();
    if (heardTimer) heardTimer.resume();
  }

  function snapshot() {
    const turnSnap = state.turn
      ? {
          performerId: state.turn.performerId,
          storyId: state.turn.storyId,
          choices: state.turn.choices.map((c) => ({ id: c.id, title: c.title })),
          canGuess: Boolean(state.turn.canGuess),
          events: state.turn.events.map((e) => ({ t: e.t, pad: e.pad })),
          guesses: Object.fromEntries(
            Object.entries(state.turn.guesses).map(([k, v]) => [k, { choiceId: v.choiceId, offsetMs: v.offsetMs }])
          ),
          performElapsedMs: Math.round(getPerformElapsedMs()),
          unlockElapsedMs: Math.round(state.turn.unlockElapsedMs || 0),
          results: state.turn.results
            ? {
                ...state.turn.results,
                deltas: { ...state.turn.results.deltas },
                rightIds: [...state.turn.results.rightIds],
                wrongIds: [...state.turn.results.wrongIds],
                noGuessIds: [...state.turn.results.noGuessIds],
                highlight: state.turn.results.highlight.map((h) => ({ ...h })),
              }
            : null,
        }
      : null;

    return {
      v: 1,
      stage: state.stage,
      phase: state.phase,
      turnIndex: state.turnIndex,
      turnTotal: state.turnTotal,
      paused,
      rosterIds: [...state.rosterIds],
      performerQueue: [...state.performerQueue],
      storyIds: [...state.storyIds],
      scores: { ...state.scores },
      stats: Object.fromEntries(
        Object.entries(state.stats).map(([k, v]) => [k, { ...v }])
      ),
      turn: turnSnap,
      timers: {
        phaseRemainingSec: phaseTimer ? Number(phaseTimer.remainingSec().toFixed(3)) : 0,
        unlockRemainingSec: unlockTimer ? Number(unlockTimer.remainingSec().toFixed(3)) : 0,
      },
    };
  }

  function restore(snap) {
    if (destroyed || !snap || typeof snap !== 'object') return;
    clearAllTimers();
    paused = false;

    syncPlayersMap(readContextPlayers());
    state.stage = snap.stage || 'idle';
    state.phase = snap.phase || 'idle';
    state.turnIndex = Number.isInteger(snap.turnIndex) ? snap.turnIndex : 0;
    state.turnTotal = Number.isInteger(snap.turnTotal) ? snap.turnTotal : 6;
    state.rosterIds = Array.isArray(snap.rosterIds) ? snap.rosterIds.map(String) : [];
    state.performerQueue = Array.isArray(snap.performerQueue) ? snap.performerQueue.map(String) : [];
    state.storyIds = Array.isArray(snap.storyIds) ? snap.storyIds.map(String) : [];
    state.scores = snap.scores ? { ...snap.scores } : {};
    state.stats = snap.stats
      ? Object.fromEntries(Object.entries(snap.stats).map(([k, v]) => [k, { ...v }]))
      : {};

    if (snap.turn) {
      state.turn = {
        performerId: String(snap.turn.performerId),
        storyId: String(snap.turn.storyId),
        choices: Array.isArray(snap.turn.choices)
          ? snap.turn.choices.map((c) => ({ id: String(c.id), title: String(c.title) }))
          : [],
        canGuess: Boolean(snap.turn.canGuess),
        events: Array.isArray(snap.turn.events)
          ? snap.turn.events.map((e) => ({ t: Number(e.t) || 0, pad: String(e.pad) }))
          : [],
        guesses: snap.turn.guesses
          ? Object.fromEntries(
              Object.entries(snap.turn.guesses).map(([k, v]) => [
                String(k),
                { choiceId: String(v.choiceId), offsetMs: Number(v.offsetMs) || 0 },
              ])
            )
          : {},
        tapTimestamps: [],
        performElapsedBaseMs: Number(snap.turn.performElapsedMs) || 0,
        performSegmentStartMs: now(),
        unlockElapsedMs: Number(snap.turn.unlockElapsedMs) || 0,
        results: snap.turn.results
          ? {
              ...snap.turn.results,
              deltas: { ...snap.turn.results.deltas },
              rightIds: [...(snap.turn.results.rightIds || [])],
              wrongIds: [...(snap.turn.results.wrongIds || [])],
              noGuessIds: [...(snap.turn.results.noGuessIds || [])],
              highlight: (snap.turn.results.highlight || []).map((h) => ({ ...h })),
            }
          : null,
      };
    } else {
      state.turn = null;
    }

    const rawPhaseRem = Number(snap.timers?.phaseRemainingSec);
    const phaseRem = Number.isFinite(rawPhaseRem) && rawPhaseRem > 0 ? Math.max(0.1, rawPhaseRem) : 0;
    const rawUnlockRem = Number(snap.timers?.unlockRemainingSec);
    const unlockRem = Number.isFinite(rawUnlockRem) && rawUnlockRem > 0 ? Math.max(0.05, rawUnlockRem) : 0;

    if (state.stage === 'prep') {
      phaseTimer = createManagedTimer(ctx, phaseRem || DURATIONS.prep, startPerform, { show: true, think: true });
    } else if (state.stage === 'perform') {
      if (!state.turn?.canGuess) {
        unlockTimer = createManagedTimer(ctx, unlockRem || DURATIONS.listen, unlockGuessing, { show: false });
      }
      phaseTimer = createManagedTimer(ctx, phaseRem || DURATIONS.perform, endPerform, { show: true, think: true });
    } else if (state.stage === 'replay') {
      const rem = phaseRem || DURATIONS.replay;
      const elapsedReplaySec = Math.max(0, DURATIONS.replay - rem);
      phaseTimer = createManagedTimer(ctx, rem, startScores, { show: true });
      if (state.turn?.results?.highlight) {
        scheduleHighlightTimers(state.turn.results.highlight, elapsedReplaySec);
      }
    } else if (state.stage === 'scores') {
      phaseTimer = createManagedTimer(ctx, phaseRem || DURATIONS.scores, advanceTurnOrEnd, { show: true });
    }

    renderTvForCurrentStage(DURATIONS.replay - phaseRem);
    pushAllViews();

    if (state.stage === 'perform' && state.turn?.canGuess) {
      checkAllConnectedGuessed();
    }
  }

  function destroy() {
    destroyed = true;
    clearAllTimers();
    if (hasDom && rootEl) {
      rootEl.replaceChildren();
    }
    scene = null;
  }

  return {
    start,
    onMessage,
    onDone,
    onPlayers,
    skip,
    pause,
    resume,
    snapshot,
    restore,
    destroy,
  };
}

// ============================================================================
// Player (Phone) Implementation — Portrait, No Scroll, Silent Pads
// ============================================================================

export function createPlayer(ctx) {
  const rootEl = ctx?.el || ctx?.root || null;
  const hasDom = Boolean(rootEl && typeof document !== 'undefined');
  let destroyed = false;
  let phoneRoot = null;
  let lastView = null;
  let lastRenderKey = '';
  let sent = null; // the answer this phone just tapped

  // Phone-side rate cap: max 8 taps/sec (125ms sliding window + 1s sliding window)
  let lastTapMs = 0;
  let tapWindow = [];
  const pressTimers = new Set();

  function safeSend(msg) {
    try {
      ctx?.send?.(msg);
    } catch {
      // Ignore send errors
    }
  }

  function safeVibrate(ms) {
    try {
      if (typeof ctx?.vibrate === 'function') {
        ctx.vibrate(ms);
      } else if (typeof navigator !== 'undefined' && typeof navigator.vibrate === 'function') {
        navigator.vibrate(ms);
      }
    } catch {
      // Ignore vibrate errors
    }
  }

  function screen(kind, ...kids) {
    if (!phoneRoot || phoneRoot.parentNode !== rootEl) {
      phoneRoot = el('div');
      rootEl.replaceChildren(phoneRoot);
    }
    phoneRoot.className = `ff-phone ${kind}`;
    phoneRoot.replaceChildren(...kids.filter(Boolean));
  }

  // fn runs once per press, from a finger or a key
  function onPress(btn, fn) {
    const go = (ev) => {
      if (destroyed || (ev.pointerType === 'mouse' && ev.button !== 0)) return;
      ev.preventDefault();
      fn();
    };
    btn.addEventListener('pointerdown', go);
    btn.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') go(ev); });
  }

  const person = (view) => ({ name: view.performerName, color: view.performerColor, avatar: view.performerAvatar });

  function performerPrep(view) {
    const paper = el('div', 'ff-paper');
    const row = el('div', 'ff-plan');
    (view.suggestedPads || []).forEach((id, i) => { if (PAD_BY_ID[id]) { const t = sticker(id); t.appendChild(el('b', 'ff-order', i + 1)); row.appendChild(t); } });
    paper.append(el('div', 'ff-story', view.storyTitle || ''), el('div', 'ff-cue', view.cue || ''), row);
    const go = el('button', 'ff-go', 'Go on air');
    go.type = 'button';
    onPress(go, () => {
      if (go.disabled) return;
      go.disabled = true;
      go.textContent = 'Here we go!';
      safeVibrate(22);
      safeSend({ ready: true, phase: view.phase });
    });
    screen('desk', paper, go);
  }

  function performerBooth(view) {
    const hints = view.suggestedPads || [];
    const grid = el('div', 'ff-pads');
    for (const pad of PADS) {
      const btn = padTile(pad, hints.indexOf(pad.id) + 1);
      onPress(btn, () => {
        if (!lastView || lastView.screen !== 'perform') return;
        const nowMs = Date.now();
        // max 8 taps a second: 125 ms apart, and 8 in any second
        if (nowMs - lastTapMs < 125) return;
        tapWindow = tapWindow.filter((ts) => ts > nowMs - 1000);
        if (tapWindow.length >= MAX_TAPS_PER_SEC) return;
        lastTapMs = nowMs;
        tapWindow.push(nowMs);
        // The phone stays silent: the TV makes the sound.
        btn.classList.remove('is-pressed');
        void btn.offsetWidth;
        btn.classList.add('is-pressed');
        const tid = setTimeout(() => { btn.classList.remove('is-pressed'); pressTimers.delete(tid); }, 160);
        pressTimers.add(tid);
        safeVibrate(18);
        safeSend({ pad: pad.id, phase: lastView.phase });
      });
      grid.appendChild(btn);
    }
    screen('desk', el('div', 'ff-story small', view.storyTitle || ''), grid);
  }

  function guesserPrep(view) {
    const card = el('div', 'ff-upnext');
    card.append(face(person(view)), el('b', '', view.performerName || ''), el('span', '', '🎙️'));
    screen('velvet', earArt(), el('div', 'ff-big inked', 'Ears ready!'), view.performerName && card);
  }

  // The sounds this phone has heard so far. New ones pop in; nothing else is drawn again.
  function showHeard(view) {
    const box = phoneRoot?.querySelector('.ff-heard');
    if (!box) return;
    const heard = view.heard || [];
    const count = view.heardCount || 0;
    const fresh = Math.min(heard.length, count - Number(box.dataset.n || 0));
    if (box.dataset.n && fresh <= 0) return;
    box.dataset.n = count;
    heard.slice(heard.length - Math.max(0, fresh)).forEach((id) => box.appendChild(sticker(id)));
    while (box.children.length > 6) box.firstChild.remove();
    const now = phoneRoot.querySelector('.ff-now');
    if (now && heard.length) {
      const pad = PAD_BY_ID[heard[heard.length - 1]];
      now.replaceChildren(sticker(pad.id), el('span', 'ff-sfx', pad.burst));
      now.style.setProperty('--c', pad.color);
      phoneRoot.querySelector('.ff-ear')?.animate?.(calm() ? [] : [{ rotate: '0deg' }, { rotate: '-14deg' }, { rotate: '10deg' }, { rotate: '0deg' }], 380);
    }
  }

  function guesserPerform(view) {
    const choices = view.choices || [];
    const heard = el('div', 'ff-heard');
    if (!view.canGuess) screen('velvet', earArt(), el('div', 'ff-now'), heard);
    else if (view.picked) {
      const i = Math.max(0, choices.findIndex((c) => c.id === view.picked));
      const card = el('div', 'ff-paper picked');
      card.append(letterTile(i), el('div', 'ff-story', choices[i]?.title || ''));
      screen('velvet', el('div', 'ff-big inked', 'You picked'), card, heard);
    } else {
      const list = el('div', 'ff-options');
      choices.forEach((choice, i) => {
        const btn = el('button', 'ff-option');
        btn.type = 'button';
        btn.style.setProperty('--c', LETTER_COLORS[i]);
        btn.append(letterTile(i), el('span', '', choice.title));
        onPress(btn, () => {
          if (!lastView || !lastView.canGuess || lastView.picked) return;
          sent = { phase: lastView.phase, id: choice.id, at: Date.now() };
          safeVibrate(22);
          safeSend({ guess: choice.id, phase: lastView.phase });
          onView({ ...lastView, picked: choice.id });
        });
        list.appendChild(btn);
      });
      screen('desk', heard, list);
    }
    showHeard(view);
  }

  const reason = (icon, text, pts) => {
    const n = el('div', 'ff-reason');
    n.append(el('i', '', icon), el('span', '', text), el('b', '', `+${pts}`));
    return n;
  };

  function resultPhone(view) {
    const pts = view.delta || 0;
    const kids = [];
    const story = el('div', 'ff-paper');
    story.appendChild(el('div', 'ff-story', view.storyTitle || ''));
    if (view.role === 'performer') {
      kids.push(el('div', 'ff-big inked', view.perfect ? 'Everybody got it!' : view.rightCount ? 'They heard it!' : 'Nobody got it!'));
      kids.push(el('div', 'ff-points inked', `+${pts}`));
      kids.push(reason('👂', `${view.rightCount} of ${view.eligibleCount} got it`, pts - (view.perfect ? 25 : 0)));
      if (view.perfect) kids.push(reason('⭐', 'All of them', 25));
    } else {
      kids.push(el('div', 'ff-big inked', view.correct ? 'You got it!' : view.picked ? 'Not that one!' : 'Too slow!'));
      kids.push(el('div', 'ff-points inked', `+${pts}`));
      if (view.correct) {
        kids.push(reason('👂', 'Right story', 100));
        if (pts > 100) kids.push(reason('⚡', 'Fast answer', pts - 100));
      } else {
        if (view.pickedTitle) kids.push(el('div', 'ff-paper no', `✗ ${view.pickedTitle}`));
        story.prepend(el('b', 'ff-stamp', 'THAT!'));
        kids.push(story);
      }
    }
    kids.push(el('div', 'ff-hush', '🥁'));
    screen(pts ? 'good' : 'velvet', ...kids);
  }

  const place = (n) => `${n}${{ 1: 'st', 2: 'nd', 3: 'rd' }[n % 100 > 10 && n % 100 < 14 ? 0 : n % 10] || 'th'}`;
  function placePhone(view) {
    const next = el('div', `ff-upnext${view.nextIsYou ? ' you' : ''}`);
    if (view.nextIsYou) next.append(el('span', '', '🎙️'), el('b', '', 'You are next!'));
    else if (view.nextPerformerName) next.append(face({ name: view.nextPerformerName, avatar: view.nextPerformerAvatar, color: view.nextPerformerColor }), el('b', '', `${view.nextPerformerName} is next`));
    else next.append(el('span', '', '🏆'), el('b', '', 'Who won?'));
    screen('velvet', el('div', 'ff-place inked', place(view.place || view.rank || 1)), el('div', 'ff-big inked', `${view.totalScore || 0} points`),
      view.screen === 'scores' && next);
  }

  function onView(view) {
    if (destroyed || !view || typeof view !== 'object') return;
    // A tap that is still on its way to the TV stays picked.
    if (view.screen === 'perform' && view.canGuess && !view.picked && sent?.phase === view.phase && Date.now() - sent.at < 1500) view = { ...view, picked: sent.id };
    lastView = view;
    if (!hasDom) return;
    // The pads stay as they are for the whole turn. The heard sounds are added in place.
    const key = `${view.phase}|${view.screen}|${view.role}${view.role === 'guesser' ? `|${view.canGuess ? 1 : 0}|${view.picked || ''}` : ''}`;
    if (key === lastRenderKey && phoneRoot?.childElementCount) { showHeard(view); return; }
    lastRenderKey = key;

    if (view.screen === 'late') screen('velvet', earArt(), el('div', 'ff-big inked', 'You play next game!'));
    else if (view.screen === 'scores' || view.screen === 'ended') placePhone(view);
    else if (view.screen === 'replay') resultPhone(view);
    else if (view.role === 'performer') (view.screen === 'perform' ? performerBooth : performerPrep)(view);
    else if (view.screen === 'perform') guesserPerform(view);
    else guesserPrep(view);
  }

  function destroy() {
    destroyed = true;
    for (const tid of pressTimers) clearTimeout(tid);
    pressTimers.clear();
    if (hasDom && rootEl) {
      rootEl.replaceChildren();
    }
    phoneRoot = null;
    lastView = null;
  }

  return { onView, destroy };
}

// ============================================================================
// Tutorial: the real studio on a small TV, the real phone screens beside it
// ============================================================================

function tutorialTv(p, on) {
  const s = buildStudio();
  const node = el('div', 'ff-tvset');
  node.appendChild(s.root);
  s.star(p);
  s.state(on);
  return { ...s, node, s };
}
function tutorialPhone(k, p, kind, ...kids) {
  const inside = el('div', `ff-phone ${kind}`);
  inside.append(...kids);
  return k.phone(p, inside);
}
async function realSound(padId) { // the real pad sound, through the TV's own sound switch
  try {
    const { audioContext } = await import(new URL('../../runtime.js', import.meta.url).href);
    playFoleySound(audioContext(), padId);
  } catch {
    // The tutorial also works without sound
  }
}

const TOLD = ['tiptoe', 'creak', 'crash'];
const TOLD_TITLE = 'Midnight Cookie Jar Heist';
export const tutorial = {
  steps: [
    { say: 'One player gets a secret story.', ms: 5200, draw(box, k) {
      const [, grandpa] = k.people;
      const tv = tutorialTv(grandpa, { closed: true });
      const paper = el('div', 'ff-paper');
      const plan = el('div', 'ff-plan');
      TOLD.forEach((id, i) => { const t = sticker(id); t.appendChild(el('b', 'ff-order', i + 1)); plan.appendChild(t); });
      paper.append(el('div', 'ff-tut-jar', '🍪'), el('div', 'ff-story', TOLD_TITLE), plan);
      const phone = tutorialPhone(k, grandpa, 'desk', paper);
      phone.classList.add('ff-rise');
      box.append(tv.node, phone);
      k.at(300, () => { tv.state({ reading: true }); k.sound('whoosh'); });
      k.at(1500, () => { phone.classList.add('up'); k.sound('pop'); });
      k.at(2900, () => { box.append(el('div', 'ff-tut-shh', '🤫')); k.sound('tick'); });
    } },
    { say: 'Tap the sounds. The TV plays them!', ms: 7000, draw(box, k) {
      const [, grandpa] = k.people;
      const tv = tutorialTv(grandpa, { live: true });
      const pads = el('div', 'ff-pads');
      PADS.forEach((p) => pads.appendChild(padTile(p, TOLD.indexOf(p.id) + 1)));
      const phone = tutorialPhone(k, grandpa, 'desk', pads);
      phone.classList.add('ff-rise', 'up');
      box.append(tv.node, phone);
      k.at(150, () => { tv.s.jump(); k.sound('thud'); });
      TOLD.forEach((id, i) => k.at(700 + i * 1900, () => k.tap(pads.children[PADS.findIndex((p) => p.id === id)], () => { tv.s.burst(id); realSound(id); })));
    } },
    { say: 'Everybody else listens, then guesses.', ms: 6200, draw(box, k) {
      const [mia, , leo, bea] = k.people;
      const crowd = el('div', 'ff-tut-crowd');
      for (const p of [mia, leo, bea]) { const n = el('div', 'ff-tut-listener'); n.append(face(p), earArt()); crowd.appendChild(n); }
      const said = el('div', 'ff-tut-heard');
      const list = el('div', 'ff-options');
      [['Duck In The Bathtub', '🦆'], [TOLD_TITLE, '🍪'], ['Runaway Soup Pot', '🍲']].forEach(([t, pic], i) => {
        const o = el('div', 'ff-option');
        o.style.setProperty('--c', LETTER_COLORS[i]);
        o.append(letterTile(i), el('span', '', t), el('i', '', pic));
        list.appendChild(o);
      });
      const phone = tutorialPhone(k, leo, 'desk', list);
      phone.classList.add('ff-rise');
      const side = el('div', 'ff-tut-side');
      side.append(said, crowd);
      box.append(side, phone);
      TOLD.forEach((id, i) => k.at(250 + i * 600, () => { said.appendChild(sticker(id)); crowd.classList.toggle('odd'); realSound(id); }));
      k.at(2300, () => { phone.classList.add('up'); k.sound('ding'); });
      k.at(3500, () => k.tap(list.children[1], () => { list.children[1].classList.add('chosen'); [0, 2].forEach((i) => list.children[i].classList.add('dim')); }));
    } },
    { say: 'Right story? You both get points!', ms: 6400, draw(box, k) {
      const [mia, grandpa, leo, bea] = k.people;
      const board = el('div', 'ff-reveal');
      const title = el('div', 'ff-title');
      title.append(letterTile(1), el('span', '', TOLD_TITLE), el('i', '', '🍪'), el('b', 'ff-stamp', 'THAT!'));
      const people = el('div', 'ff-people');
      people.style.setProperty('--n', 4);
      [[grandpa, 133, null], [leo, 145, 1], [bea, 120, 1], [mia, 0, 0]].forEach(([p, pts, pick], i) => {
        const n = el('div', `ff-person${pts ? ' won' : ''}`);
        n.style.setProperty('--i', i);
        const pic = face(p);
        pic.appendChild(pick === null ? el('i', 'ff-tag', '🎙️') : letterTile(pick));
        n.append(el('div', 'ff-pts', pts ? `+${pts}` : '✗'), pic, el('div', 'ff-who', p.name));
        people.appendChild(n);
      });
      board.append(title, people);
      const scene = el('div', 'ff-scene ff-tut-wall');
      scene.append(el('div', 'ff-wall'), board);
      box.append(scene);
      k.sound('reveal');
      k.at(1500, () => { board.classList.add('landed'); k.sound('score'); });
    } },
  ],
  score: [
    { icon: '👂', text: 'Right story', points: '+100' },
    { icon: '⚡', text: 'Fast answer', points: 'up to +50' },
    { icon: '🎙️', text: 'They guess yours', points: 'up to +225' },
  ],
};

// ============================================================================
// Bot Policy (exported for headless soak tests & party bots)
// ============================================================================

export function bot(view, rng, me) {
  void me;
  if (!view || !view.phase) return null;
  const rand = typeof rng === 'function' ? rng : Math.random;

  if (view.role === 'performer' && view.screen === 'prep') {
    return rand() < 0.35 ? { ready: true, phase: view.phase } : null;
  }

  if (view.role === 'performer' && view.screen === 'perform') {
    const suggested = Array.isArray(view.suggestedPads)
      ? view.suggestedPads.filter((id) => Boolean(PAD_BY_ID[id]))
      : [];
    if (suggested.length > 0 && rand() < 0.7) {
      const pad = suggested[Math.floor(rand() * suggested.length)];
      return { pad, phase: view.phase };
    }
    const pad = PADS[Math.floor(rand() * PADS.length)].id;
    return { pad, phase: view.phase };
  }

  if (
    view.role === 'guesser'
    && view.screen === 'perform'
    && view.canGuess
    && !view.picked
    && Array.isArray(view.choices)
    && view.choices.length > 0
  ) {
    const choice = view.choices[Math.floor(rand() * view.choices.length)];
    return choice && choice.id ? { guess: choice.id, phase: view.phase } : null;
  }

  return null;
}
