// Wrong Statue: everyone copies a seated pose. One phone shows a near-copy. Vote for the odd pose.
import {POSES, words} from './content.js';
import {el, avatarOf, colorOf} from '../../kit.js';

export const meta = {
  id: 'wrong-statue',
  title: 'Act Natural',
  tagline: 'Everyone strikes the same pose. Almost everyone.',
  minPlayers: 3,
  maxPlayers: 10,
  minutes: 7,
  howTo: [
    'Your phone shows a pose. Keep it secret, then strike it.',
    'Freeze! One person got a slightly different pose, and nobody told them.',
    'Vote for the odd one out. It might be you.',
  ],
  accent: '#e8c069',
};

const USED = 'party:wrong-statue:used';
const NS = 'http://www.w3.org/2000/svg';

function svgEl(name, attrs) {
  const n = document.createElementNS(NS, name);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  return n;
}

const HAND = {
  hip: {l: [52, 172], r: [148, 172]}, head: {l: [62, 52], r: [138, 52]}, chest: {l: [78, 128], r: [122, 128]},
  wave: {l: [42, 70], r: [158, 70]}, chin: {l: [86, 120], r: [114, 120]}, lap: {l: [70, 190], r: [130, 190]},
  up: {l: [48, 36], r: [152, 36]}, out: {l: [15, 106], r: [185, 106]}, mouth: {l: [86, 110], r: [114, 110]},
  nose: {l: [90, 92], r: [110, 92]}, cheek: {l: [62, 104], r: [138, 104]}, eye: {l: [70, 78], r: [130, 78]},
  temple: {l: [58, 62], r: [142, 62]}, fold: {l: [78, 150], r: [122, 150]}, peek: {l: [74, 78], r: [126, 78]},
  cover: {l: [82, 84], r: [118, 84]}, flex: {l: [46, 108], r: [154, 108]}, heart: {l: [88, 142], r: [112, 142]},
  highheart: {l: [88, 86], r: [112, 86]}, salute: {l: [64, 54], r: [136, 54]}, neck: {l: [58, 118], r: [78, 128]},
  strum: {l: [122, 158], r: [142, 150]}, ear: {l: [48, 78], r: [152, 78]}, book: {l: [78, 152], r: [122, 152]},
  cross: {l: [78, 146], r: [122, 146]}, frame: {l: [72, 78], r: [128, 78]}, framechest: {l: [72, 140], r: [128, 140]},
  knee: {l: [64, 204], r: [136, 204]}, crown: {l: [78, 32], r: [122, 32]},
};

export function poseSpec(pose, odd) {
  return odd ? pose.odd : pose.base;
}

export function drawPose(spec) {
  const svg = svgEl('svg', {viewBox: '0 0 200 230', role: 'img', 'aria-label': 'pose'});
  const ink = '#fff6d8';
  const add = (name, attrs) => svg.append(svgEl(name, {fill: 'none', stroke: ink, 'stroke-width': 7, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', ...attrs}));
  add('path', {d: 'M48 210 Q100 168 152 210', fill: '#3a2a12', stroke: ink});
  add('path', {d: 'M70 150 Q100 132 130 150 L138 188 Q100 176 62 188 Z', fill: '#ffb400', stroke: ink});
  const tilt = spec.tilt || 0;
  const head = svgEl('g', {transform: `rotate(${tilt} 100 92)`});
  head.append(svgEl('circle', {cx: 100, cy: 88, r: 46, fill: '#ffe0b0', stroke: ink, 'stroke-width': 7}));
  const eye = (x, kind) => {
    if (kind === 'shut') head.append(svgEl('path', {d: `M${x - 10} 84 Q${x} 90 ${x + 10} 84`, fill: 'none', stroke: '#2a1848', 'stroke-width': 5, 'stroke-linecap': 'round'}));
    else if (kind === 'down') head.append(svgEl('circle', {cx: x, cy: 92, r: 5, fill: '#2a1848'}));
    else head.append(svgEl('circle', {cx: x, cy: 82, r: kind === 'wide' ? 7 : 5, fill: '#2a1848'}));
  };
  eye(82, spec.eyes === 'wink' ? 'shut' : spec.eyes);
  eye(118, spec.eyes);
  if (spec.mouth === 'smile') head.append(svgEl('path', {d: 'M84 108 Q100 122 116 108', fill: 'none', stroke: '#2a1848', 'stroke-width': 5, 'stroke-linecap': 'round'}));
  else if (spec.mouth === 'o') head.append(svgEl('ellipse', {cx: 100, cy: 112, rx: 8, ry: 10, fill: '#2a1848'}));
  else if (spec.mouth === 'tongue') {
    head.append(svgEl('path', {d: 'M86 108 Q100 118 114 108', fill: 'none', stroke: '#2a1848', 'stroke-width': 5, 'stroke-linecap': 'round'}));
    head.append(svgEl('ellipse', {cx: 100, cy: 118, rx: 6, ry: 7, fill: '#ff5d6c'}));
  } else head.append(svgEl('path', {d: 'M86 112 H114', fill: 'none', stroke: '#2a1848', 'stroke-width': 5, 'stroke-linecap': 'round'}));
  svg.append(head);
  const hand = (side, code) => {
    const spot = HAND[code] || HAND.lap;
    const [x, y] = spot[side] || spot.l;
    const sx = side === 'l' ? 68 : 132;
    add('path', {d: `M${sx} 156 Q${(sx + x) / 2} ${(156 + y) / 2} ${x} ${y}`});
    svg.append(svgEl('circle', {cx: x, cy: y, r: 11, fill: '#ffe0b0', stroke: ink, 'stroke-width': 6}));
  };
  hand('l', spec.lh);
  hand('r', spec.rh);
  return svg;
}

function loadUsed() {
  try { const v = JSON.parse(localStorage.getItem(USED) || '[]'); return Array.isArray(v) ? v.filter(x => typeof x === 'string') : []; }
  catch { return []; }
}
function saveUsed(ids) { try { localStorage.setItem(USED, JSON.stringify(ids.slice(-80))); } catch {} }

export function createHost(ctx) {
  
  let t = null;
  let S = null;
  let beatT = null;

  const players = () => ctx.players();
  const phase = () => `${S.round}:${S.step}`;
  const pose = () => POSES.find(p => p.id === S.poseId) || POSES[0];
  const connected = () => players().filter(p => p.connected);
  const nameOf = id => players().find(p => p.id === id)?.name || 'Someone';

  function roundsFor(n) { return Math.min(8, Math.max(6, Math.min(8, n * 2))); }

  function pickPose() {
    let used = loadUsed();
    let pool = POSES.filter(p => !used.includes(p.id));
    if (!pool.length) { used = []; pool = POSES.slice(); }
    const choice = pool[Math.floor(ctx.rng() * pool.length)];
    used.push(choice.id);
    saveUsed(used);
    S.poseId = choice.id;
  }

  function pickOdd() {
    const open = players().filter(p => (S.oddCount[p.id] || 0) < 2);
    const pool = open.length ? open : players();
    const pick = pool[Math.floor(ctx.rng() * pool.length)];
    S.oddId = pick.id;
    S.oddCount[pick.id] = (S.oddCount[pick.id] || 0) + 1;
  }

  function go(step, sec, next) {
    t?.stop();
    beatT?.stop();
    S.step = step;
    t = ctx.timer(sec, next, {think: ['look', 'hold', 'vote'].includes(step)});
    draw();
    views();
    ctx.save();
  }

  function beginRound() {
    S.round += 1;
    if (S.round >= S.rounds) {
      return ctx.end(players().map(p => ({playerId: p.id, score: S.score[p.id] || 0})));
    }
    S.votes = {};
    S.caught = [];
    S.gain = {};
    S.beat = 0;
    pickPose();
    pickOdd();
    ctx.sound('whoosh');
    go('look', 9, freeze);
    ctx.fx?.splash({title: S.round === S.rounds - 1 ? 'Last round!' : `Round ${S.round + 1}`, sub: 'Look at your phone', tone: '#e8c069', ms: 1300});
  }
  function freeze() { ctx.sound('tick'); go('freeze', 4, hold); }
  function hold() { go('hold', 15, vote); }
  function vote() { ctx.sound('ding'); go('vote', 20, reveal); }

  // The reveal has four beats: the votes land one by one, lights out, the torch finds the odd one, the points.
  function reveal() {
    const odd = S.oddId;
    const voters = players();
    const hits = voters.filter(p => S.votes[p.id] === odd);
    const give = (id, n, why) => { (S.gain[id] ??= {n: 0, why: []}).n += n; S.gain[id].why.push(why); S.score[id] = (S.score[id] || 0) + n; };
    S.caught = hits.map(p => p.id);
    S.gain = {};
    for (const p of hits) give(p.id, p.id === odd ? 150 : 100, p.id === odd ? 'You knew it was you' : 'Spotted it');
    if (hits.length * 2 < voters.length) give(odd, 200, 'Fooled the room');
    S.beat = 0;
    S.landed = 0;
    const n = Object.keys(S.votes).length, gap = Math.min(.6, 4 / Math.max(1, n));
    go('reveal', 16, beginRound);
    const step = () => {
      if (S.landed < n) { S.landed += 1; ctx.sound('pop'); draw(); later(S.landed === n ? .9 : gap, step); return; }
      S.beat += 1;
      ctx.sound(['', 'drum', 'reveal', S.caught.length ? 'score' : 'win'][S.beat]);
      draw(); views(); ctx.save();
      if (S.beat < 3) later(S.beat === 1 ? 2.2 : 2, step);
    };
    later(.7, step);
  }
  function later(sec, fn) { beatT?.stop(); beatT = ctx.timer(sec, fn, {show: false}); }

  // One statue: the player's animal in stone on a pedestal, with what matters in this step.
  function statue(pl) {
    const rev = S.step === 'reveal', named = rev && S.beat >= 2;
    const odd = named && pl.id === S.oddId;
    const gain = rev ? S.gain[pl.id] : null, paid = rev && S.beat >= 3 && gain;
    const accusers = rev ? Object.keys(S.votes).slice(0, S.landed).filter(v => S.votes[v] === pl.id).map(id => players().find(p => p.id === id)).filter(Boolean) : [];
    const voted = S.step === 'vote' && pl.id in S.votes;
    return el('div', {class: `st${odd ? ' odd' : ''}${named && !odd ? ' dim' : ''}${voted ? ' voted' : ''}${pl.connected === false ? ' off' : ''}`},
      accusers.length ? el('div', {class: 'acc'}, accusers.map(v => el('span', {style: {'--c': colorOf(v)}, text: avatarOf(v)}))) : null,
      el('div', {class: 'bust', text: avatarOf(pl)}),
      el('div', {class: 'ped'},
        el('div', {class: 'plate'}, el('b', {text: pl.name}), el('span', {text: voted ? 'voted ✓' : `${(S.score[pl.id] || 0) - (rev && S.beat < 3 && gain ? gain.n : 0)}`})),
        paid ? el('div', {class: 'paid'}, el('b', {text: `+${gain.n}`}), el('i', {text: gain.why.join(', ')})) : null));
  }

  function painting(label, spec, cls) {
    return el('figure', {class: 'frame ' + (cls || '')}, el('div', {class: 'canvas'}, drawPose(spec)), el('figcaption', {text: label}));
  }

  function draw() {
    const p = pose();
    const list = players();
    const rev = S.step === 'reveal';
    const title = {
      look: 'Learn your pose', freeze: 'Strike it now!', hold: 'Nobody move!', vote: 'Who looks wrong?',
      reveal: ['The votes!', 'The odd one is…', `It was ${nameOf(S.oddId)}!`, `It was ${nameOf(S.oddId)}!`][S.beat],
    }[S.step];
    const sub = {look: 'Keep your phone secret', freeze: '', hold: 'One of you has a different pose. Only your eyes may move.', vote: 'It could even be you', reveal: ''}[S.step];
    const kids = [
      el('div', {class: 'words'}, el('h1', {class: title.length > 16 ? 'long' : '', text: title}), sub ? el('div', {class: 'sub', text: sub}) : null),
    ];
    if (rev && S.beat >= 2) kids.push(el('div', {class: 'wall'}, painting('Everyone else', poseSpec(p, false)), painting(nameOf(S.oddId), poseSpec(p, true), 'fake')));
    else if (S.step === 'look') kids.push(el('div', {class: 'secret'}, [0, 1, 2].map(() => el('div', {class: 'canvas'}, el('b', {text: '?'})))));
    else if (S.step === 'freeze') kids.push(el('div', {class: 'count'}, [3, 2, 1].map((n, i) => el('b', {style: {'--i': i}, text: n}))));
    else kids.push(el('div', {class: 'window'}));
    kids.push(el('div', {class: 'plinths', style: {'--n': list.length}}, list.map(statue)));
    if (S.step === 'hold' || (rev && S.beat === 1)) kids.push(el('div', {class: 'torch'}));
    if (rev && S.beat === 2) kids.push(el('div', {class: 'flash'}));
    ctx.root.replaceChildren(el('div', {class: `hall ${S.step} b${rev ? S.beat : 0}`}, kids));
    ctx.hud?.({round: S.round + 1, of: S.rounds});
    ctx.waitFor?.(S.step === 'vote' ? connected().filter(x => !(x.id in S.votes)).map(x => x.id) : []);
  }

  function views() {
    const p = pose();
    const out = connected().filter(x => !(x.id in S.votes)).map(x => x.id);
    for (const pl of players()) {
      const you = pl.id === S.oddId, spec = poseSpec(p, you);
      if (S.step === 'look' || S.step === 'freeze' || S.step === 'hold') {
        ctx.setView(pl.id, {phase: phase(), kind: 'pose', name: p.name, spec, text: words(spec), hold: S.step !== 'look', done: {look: 'I know my pose', hold: 'Ready to vote'}[S.step],
          turn: {look: {icon: '🤫', text: 'Learn this pose. Keep it secret!', you: true}, freeze: {icon: '🗿', text: 'Strike your pose now!', you: true}, hold: {icon: '👀', text: 'Freeze! Who looks wrong?', you: true}}[S.step]});
      } else if (S.step === 'vote' && !(pl.id in S.votes)) {
        ctx.setView(pl.id, {phase: phase(), kind: 'vote', turn: {icon: '🗳️', text: 'Vote: who looked wrong?', you: true}, options: players().map(x => ({id: x.id, a: avatarOf(x), label: x.id === pl.id ? 'Me!' : x.name, color: colorOf(x)}))});
      } else if (S.step === 'reveal' && S.beat >= 2) {
        const right = S.votes[pl.id] === S.oddId, gain = S.gain[pl.id];
        ctx.setView(pl.id, {phase: phase(), kind: 'result', spec, gain: S.beat < 3 ? null : gain?.n || 0, react: true, turn: {icon: '👀', text: 'Compare with the TV'},
          title: you ? (right ? 'It was you, and you knew!' : S.caught.length * 2 < players().length ? 'It was you! You fooled them.' : 'It was you! They caught you.') : right ? 'You spotted it!' : S.votes[pl.id] ? `It was ${nameOf(S.oddId)}, not ${S.votes[pl.id] === pl.id ? 'you' : nameOf(S.votes[pl.id])}` : `It was ${nameOf(S.oddId)}`});
      } else {
        const v = players().find(x => x.id === S.votes[pl.id]);
        ctx.setView(pl.id, {phase: phase(), kind: 'voted', a: v ? avatarOf(v) : '🗳️', c: v ? colorOf(v) : '#e8c069', label: v ? (v.id === pl.id ? 'You voted for yourself' : `You voted for ${v.name}`) : 'No vote from you',
          react: true, turn: {icon: '👀', text: S.step === 'vote' ? 'Vote sent' : 'Eyes on the TV!'}, ...(S.step === 'vote' && {waitFor: out})});
      }
    }
  }

  function voteDone() {
    return S.step === 'vote' && connected().every(p => p.id in S.votes);
  }

  return {
    start() {
      const list = players();
      S = {round: -1, rounds: roundsFor(list.length), step: 'look', poseId: POSES[0].id, oddId: null, votes: {}, score: {}, oddCount: {}, caught: []};
      beginRound();
    },
    onMessage(id, msg) {
      if (!msg || msg.phase !== phase() || S.step !== 'vote' || id in S.votes) return;
      if (typeof msg.vote !== 'string' || !players().some(p => p.id === msg.vote)) return;
      S.votes[id] = msg.vote;
      ctx.sound('pop');
      draw();
      views();
      if (voteDone()) reveal();
    },
    onPlayers() { draw(); views(); if (voteDone()) reveal(); },
    skip() {
      if (S.step === 'look') freeze();
      else if (S.step === 'freeze') hold();
      else if (S.step === 'hold') vote();
      else if (S.step === 'vote') reveal();
      else beginRound();
    },
    pause() {},
    resume() {},
    snapshot() { return {S, left: t ? t.remaining() : 5}; },
    restore(snap) {
      if (!snap || !snap.S) return this.start();
      S = snap.S;
      const next = {look: freeze, freeze: hold, hold: vote, vote: reveal, reveal: beginRound}[S.step] || beginRound;
      if (S.step === 'reveal') { S.beat = 3; S.landed = 99; }
      go(S.step, Math.max(2, snap.left || 4), next);
    },
    destroy() { t?.stop(); beatT?.stop(); },
  };
}

export function createPlayer(ctx) {
  let shown = '';
  const {el} = ctx.kit;
  const screens = {
    pose: v => [el('h2', {text: v.name || 'Your pose'}), drawPose(v.spec || {}), el('p', {class: 'say', text: v.text || ''}), v.hold ? el('p', {text: 'Put the phone face down.'}) : null],
    result: v => [el('div', {class: 'gain' + (v.gain === 0 ? ' none' : ''), text: v.gain === null ? '👀' : `+${v.gain}`}), el('h2', {text: v.title}), drawPose(v.spec || {}), el('p', {text: 'This was your picture.'})],
    voted: v => [el('div', {class: 'ballot', style: {'--c': v.c}, text: v.a}), el('h2', {text: v.label})],
    vote: v => {
      const box = el('div', {class: 'lineup' + ((v.options || []).length > 6 ? ' many' : '')}, (v.options || []).map(o => el('button', {type: 'button', style: {'--c': o.color}, onclick: e => {
        for (const b of box.querySelectorAll('button')) b.disabled = true;
        e.currentTarget.classList.add('on');
        ctx.vibrate(30);
        ctx.send({phase: v.phase, vote: o.id});
      }}, el('span', {text: o.a}), el('b', {text: o.label}))));
      return [box];
    },
  };
  return {
    onView(v) {
      if (!v || typeof v !== 'object' || !screens[v.kind]) return;
      const key = `${v.phase}:${v.kind}:${v.name || v.label || v.title || ''}:${v.gain}`;
      if (shown === key && ctx.root.firstChild) return;
      shown = key;
      ctx.kit.reset();
      ctx.root.replaceChildren(el('div', {class: 'pose ' + v.kind}, screens[v.kind](v)));
    },
    destroy() {},
  };
}

export function bot(view, rng, me) {
  if (!view || view.kind !== 'vote' || !Array.isArray(view.options) || !view.options.length) return null;
  const pick = view.options[Math.floor(rng() * view.options.length)];
  return {phase: view.phase, vote: pick.id};
}

/* The animated how-to-play: the secret poses, the freeze, the torch on the odd one, the vote, the points. */
const EX = {all: {eyes: 'open', mouth: 'smile', tilt: 0, lh: 'hip', rh: 'hip'}, odd: {eyes: 'open', mouth: 'smile', tilt: 0, lh: 'hip', rh: 'up'}};
const row = (k, make) => k.people.map((p, i) => make(p, i));
const stand = (k, p, spec) => k.el('div', {class: 'tst'}, spec ? drawPose(spec) : null, k.el('span', {class: 'face', style: {'--c': p.color}, text: p.avatar}), k.el('b', {text: p.name}));
export const tutorial = {
  score: [
    {icon: '🔎', text: 'You vote for the odd one', points: '+100'},
    {icon: '🗿', text: 'You are the odd one and fool the room', points: '+200'},
    {icon: '🤯', text: 'You are the odd one and vote for yourself', points: '+150'},
  ],
  steps: [
    {say: 'Your phone shows a secret pose.', ms: 4600, draw(box, k) {
      box.append(...row(k, (p, i) => { const f = k.phone(p, k.el('b', {class: 'q', text: '?'})); k.at(400 + i * 450, () => { f.querySelector('.screen').replaceChildren(drawPose(i === 2 ? EX.odd : EX.all)); k.sound('pop'); }); return f; }));
    }},
    {say: 'Strike it. Freeze!', ms: 4200, draw(box, k) {
      const all = row(k, p => stand(k, p, {...EX.all, lh: 'lap', rh: 'lap'})); box.append(...all);
      all.forEach((n, i) => k.at(700 + i * 250, () => { n.querySelector('svg').replaceWith(drawPose(i === 2 ? EX.odd : EX.all)); n.classList.add('jump'); k.sound('pop'); }));
      k.at(2300, () => { box.classList.add('dark'); k.sound('buzz'); });
    }},
    {say: 'One of you got a different pose!', ms: 4600, draw(box, k) {
      const all = row(k, (p, i) => stand(k, p, i === 2 ? EX.odd : EX.all)); box.append(...all); box.classList.add('dark');
      [0, 1, 3, 2].forEach((j, n) => k.at(300 + n * 650, () => { all.forEach(x => x.classList.remove('lit')); all[j].classList.add('lit'); k.sound(j === 2 ? 'reveal' : 'tick'); if (j === 2) all[j].classList.add('odd'); }));
    }},
    {say: 'Vote for the one who looks wrong.', ms: 4300, draw(box, k) {
      box.classList.remove('dark');
      const b = row(k, p => k.el('div', {class: 'tut-pick', style: {'--c': p.color}}, k.el('span', {text: p.avatar}), p.name)), f = k.phone(k.people[0], k.el('div', {class: 'tgrid'}, b));
      f.classList.add('xl'); box.append(f); k.at(900, () => k.tap(b[2]));
    }},
    {say: 'Spot it and score. Or fool them all!', ms: 5600, draw(box, k) {
      const all = row(k, (p, i) => stand(k, p, i === 2 ? EX.odd : EX.all)); all[2].classList.add('odd', 'lit'); box.append(...all); k.sound('reveal');
      k.at(900, () => { k.points(all[0], '+100'); k.points(all[1], '+100'); k.sound('score'); });
      k.at(3000, () => { k.points(all[2], 'Nobody saw it? +200'); k.sound('win'); });
    }},
  ],
};
