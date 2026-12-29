// Take My Money!: finish a problem, invent something for somebody else's problem, sell it on late-night TV, then invest.
// Top: rules (state only). Middle: the TV. Bottom: the phone and the bench's bot.
import { PROBLEMS, NAME_A, NAME_B, NAME_C, SLOGANS, BONUS, PRICES, ADS, OPENERS } from './content.js';
import { el, avatarOf, colorOf, cleanDrawing, renderDrawing, randomDrawing } from '../../kit.js';

export const meta = {
  id: 'genius-garage',
  title: 'Take My Money!',
  tagline: 'Invent something ridiculous. Then sell it to your own family.',
  minPlayers: 3,
  maxPlayers: 8,
  minutes: 10,
  howTo: [
    'Write down a small problem. Somebody else has to solve it.',
    'Draw your invention, name it, then sell it out loud to the room.',
    'Everyone invests play money. The most money wins.',
  ],
  accent: '#ffe600',
};

const USED = 'party:genius-garage:used';
const SEC = { problem: 35, draw: 60, name: 35, fund: 30, results: 5, winner: 9 };
const STEPS = n => (n > 5 ? [8, 6, 15, 10] : [10, 7, 20, 12]);   // problem, name, invention, bonus
const PURSE = 1000, CHIP = 100, FUNDED = 1000, BOOST = 500;
const KEEP = 9000;   // characters kept per drawing, so a whole round fits in one snapshot
const clean = (s, max) => typeof s === 'string' ? s.replace(/\s+/g, ' ').trim().slice(0, max) : '';
const pickOf = (list, rng) => list[Math.floor(rng() * list.length)];
const rollName = rng => `${pickOf(NAME_A, rng)} ${pickOf(NAME_B, rng)}${pickOf(NAME_C, rng)}`;
const money = n => '$' + Number(n || 0).toLocaleString('en-US');
const fill = (start, end) => { const [a, b = ''] = start.split('___'); return { a, end, b }; };

function slim(d) {   // a very busy drawing loses every second point until it fits
  let out = cleanDrawing(d);
  for (let i = 0; out && i < 4 && JSON.stringify(out).length > KEEP; i++) {
    out = { ...out, strokes: out.strokes.map(s => ({ ...s, pts: s.pts.length < 9 ? s.pts : s.pts.filter((_, k) => k >= s.pts.length - 2 || k % 4 < 2) })) };
  }
  return out && out.strokes && out.strokes.length ? out : null;
}

export function createHost(ctx) {
  const rng = () => ctx.rng();
  let t = null, S = null, drawn = '', adTimer = 0;

  const players = () => ctx.players();
  const who = id => players().find(p => p.id === id) || { id, name: 'Somebody', avatar: '👻', color: '#b0bec5', connected: false };
  const phase = () => `${S.round}:${S.step}${S.step === 'pitch' ? ':' + S.turn + ':' + S.beat : S.step === 'results' ? ':' + S.beat : ''}`;
  const here = () => players().filter(p => p.connected);
  const item = id => S.items[id];

  function loadUsed() { try { const v = JSON.parse(localStorage.getItem(USED) || '[]'); return Array.isArray(v) ? v : []; } catch { return []; } }
  function deal(n) {
    let used = loadUsed();
    let pool = PROBLEMS.filter(p => !used.includes(p.id));
    if (pool.length < n) { used = []; pool = PROBLEMS.slice(); }
    const got = ctx.shuffle(pool).slice(0, n);
    try { localStorage.setItem(USED, JSON.stringify([...used, ...got.map(p => p.id)].slice(-200))); } catch {}
    return got;
  }
  // Bonuses, prices and slogans don't come back within one game.
  function fresh(kind, list) { const left = list.filter(x => !S.seen.includes(kind + x)); const x = pickOf(left.length ? left : list, rng); S.seen.push(kind + x); return x; }

  function go(step, sec, next) {
    t?.stop();
    S.step = step;
    t = ctx.timer(sec, next, { think: step !== 'results' });
    draw(); views(); ctx.save();
  }
  function beginRound() {
    S.round += 1;
    const ids = players().map(p => p.id);
    if (S.round >= S.rounds || !ids.length) return finish();
    S.order = ctx.shuffle(ids.slice());
    S.items = {}; S.done = {}; S.split = {}; S.turn = 0; S.beat = 0;
    const cards = deal(ids.length), shift = ids.length > 1 ? 1 + (S.round % (ids.length - 1)) : 0;
    S.order.forEach((author, i) => {
      const owner = S.order[(i + shift) % S.order.length], c = cards[i];
      S.items[owner] = { owner, author, start: c.start, ends: c.ends, end: '', drawing: null, name: '', slogan: '', bonus: fresh('b', BONUS), price: fresh('p', PRICES), opener: fresh('o', OPENERS),
        names: [rollName(rng), rollName(rng), rollName(rng)], slogans: [fresh('s', SLOGANS), fresh('s', SLOGANS), fresh('s', SLOGANS)], money: 0 };
    });
    ctx.sound('whoosh');
    go('problem', SEC.problem, toDraw);
  }
  const byAuthor = id => Object.values(S.items).find(x => x.author === id);
  function toDraw() {
    for (const x of Object.values(S.items)) if (!x.end) x.end = pickOf(x.ends, rng);
    S.done = {}; ctx.sound('ding');
    go('draw', SEC.draw, toName);
  }
  function toName() { S.done = {}; ctx.sound('ding'); go('name', SEC.name, toPitch); }
  function toPitch() {
    for (const x of Object.values(S.items)) { x.name = x.name || x.names[0]; x.slogan = x.slogan || x.slogans[0]; }
    S.done = {}; S.turn = 0; S.beat = 0; S.sold = 0;
    ctx.sound('fanfare');
    pitch();
  }
  function pitch() { if (!S.beat) { const p = who(S.order[S.turn]); ctx.sound('turn'); ctx.fx?.splash({ title: `${p.name} is live!`, sub: 'See something you want? Tap SOLD!', people: [{ ...p, avatar: avatarOf(p), color: colorOf(p) }], tone: '#ff7ab0', ms: 1700 }); } go('pitch', STEPS(S.order.length)[S.beat], nextBeat); }
  function nextBeat() {
    if (S.beat < 3) { S.beat += 1; ctx.sound(['', 'whoosh', 'fanfare', 'ding'][S.beat]); return pitch(); }
    nextTurn();
  }
  function nextTurn() {
    S.turn += 1; S.beat = 0; S.sold = 0;
    if (S.turn >= S.order.length) { S.done = {}; ctx.sound('ding'); return go('fund', SEC.fund, results); }
    ctx.sound('whoosh'); pitch();
  }
  function results() {
    for (const [from, split] of Object.entries(S.split)) for (const [to, n] of Object.entries(split)) if (item(to) && to !== from) item(to).money += n;
    for (const x of Object.values(S.items)) {
      const won = x.money + (x.money >= FUNDED ? BOOST : 0);
      S.score[x.owner] = (S.score[x.owner] || 0) + won;
      if (!S.best[x.owner] || x.money > S.best[x.owner].money) S.best[x.owner] = { name: x.name, money: x.money };
    }
    S.beat = 0; ctx.sound('drum');
    go('results', SEC.results + S.order.length * .8, afterBoard);
  }
  const ranked = () => Object.values(S.items).sort((a, b) => b.money - a.money);
  // First the money, then one last advert for whatever raised the most.
  function afterBoard() {
    if (S.beat || !ranked()[0]?.money) return beginRound();
    S.beat = 1; ctx.sound('win'); go('results', SEC.winner, afterBoard); ctx.fx?.confetti();
  }
  function finish() {
    t?.stop();
    ctx.end(players().map(p => ({ playerId: p.id, score: S.score[p.id] || 0, note: S.best[p.id] ? S.best[p.id].name : '' })));
  }

  /* ---------- TV ---------- */
  const problemLine = x => { const f = fill(x.start, x.end); return el('p', { class: 'prob' }, f.a, el('mark', { text: f.end }), f.b); };
  const face = p => el('span', { class: 'face', style: { '--c': colorOf(p) }, text: avatarOf(p) });
  const pic = x => { const cv = el('canvas', { width: 900, height: 900 });
    if (x.drawing) { cv.height = Math.round(Math.max(.5, Math.min(1.5, x.drawing.h / x.drawing.w)) * 900); renderDrawing(cv, x.drawing); } return x.drawing ? cv : el('div', { class: 'nopic', text: '📦' }); };

  const VERB = { problem: 'What’s your problem?', draw: 'Invent the fix!', name: 'Name that thing!', fund: 'Open your wallets!' };
  const SUB = { problem: 'Somebody else has to solve it.', draw: 'Somebody’s problem is on your phone.', name: 'You will say it out loud, so make it good.', fund: `You have ${money(PURSE)} each. Spread it around or bet it all.` };
  function signs() {   // the shared sign at the top and who the room waits for
    const pitching = S.step === 'pitch', show = S.rounds > 1 ? { round: S.round + 1, of: S.rounds } : {};
    ctx.hud?.(pitching ? { round: S.turn + 1, of: S.order.length, who: S.order[S.turn], verb: 'On the air!' }
      : { ...show, verb: S.step === 'results' ? (S.beat ? 'We’re making it!' : ranked()[0]?.money ? 'The money is in!' : 'No sale!') : VERB[S.step] });
    ctx.waitFor?.(NEXT[S.step] ? here().filter(p => !S.done[p.id]).map(p => p.id) : []);
  }
  function busy() {
    const ads = ctx.shuffle(ADS.slice()).slice(0, 8);
    return [el('p', { class: 'sub', text: SUB[S.step] }),
      el('div', { class: 'ads' }, el('div', { class: 'adtag', text: 'A word from our sponsors' }), ads.map(([e, n, t], i) => el('div', { class: 'ad' + (i ? '' : ' on') }, el('span', { text: e }), el('b', { text: n }), el('p', { text: t }))))];
  }
  const long = x => x.name.length > 15 ? ' long' : '';
  const burst = text => el('div', { class: 'burst' }, el('span', { text }));
  function pitchScene() {
    const x = item(S.order[S.turn]), b = S.beat;
    const sold = el('div', { class: 'sold' + (S.sold ? ' on' : ''), style: { '--s': Math.min(1, S.sold / (S.order.length * 5)) } }, el('i', { text: 'SOLD' }), el('b', { class: 'orders', text: String(S.sold || 0) }));
    if (b === 0) return [el('div', { class: 'ask' }, el('h2', { text: 'Does this happen to you?' }), problemLine(x)), sold];
    if (b === 1) return [el('div', { class: 'intro' }, el('h2', { text: 'Then you need the' }), el('h1', { text: x.name })), sold];
    if (b === 2) return [el('div', { class: 'show' }, el('div', { class: 'shot' }, el('div', { class: 'card' }, pic(x)), burst(x.price)), el('div', { class: 'say' + long(x) }, el('h1', { text: x.name }), el('p', { class: 'slogan', text: `“${x.slogan}”` }))), sold];
    return [el('div', { class: 'show more' }, el('div', { class: 'shot' }, el('div', { class: 'card' }, pic(x))), el('div', { class: 'say' }, el('h2', { text: 'But wait, there’s more!' }), el('p', { class: 'slogan', text: 'Order tonight and you also get' }), el('div', { class: 'bonus', text: x.bonus }))), sold];
  }
  function resultScene() {
    const list = ranked(), top = Math.max(FUNDED, ...list.map(x => x.money));
    if (S.beat) {
      const x = list[0], p = who(x.owner);
      return [el('div', { class: 'show win' }, el('div', { class: 'shot' }, el('div', { class: 'card' }, pic(x)), burst('As seen on TV!')),
        el('div', { class: 'say' + long(x) }, el('h1', { text: x.name }), el('p', { class: 'slogan', text: `“${x.slogan}”` }), el('div', { class: 'raised' }, el('b', { text: money(x.money) }), el('span', {}, 'raised by ', face(p), ' ' + p.name))))];
    }
    const n = list.length, at = i => (n - 1 - i) * .8 + .3;   // last place first, the winner at the end
    const key = phase();
    list.forEach((x, i) => setTimeout(() => { if (drawn !== key) return; ctx.sound(x.money >= FUNDED ? 'score' : x.money ? 'pop' : 'sad'); ctx.fx?.count(ctx.root.querySelectorAll('.cash b')[i], 0, x.money, 600); }, at(i) * 1000));
    return [el('p', { class: 'sub', text: `Raise ${money(FUNDED)} or more and it gets made, with a ${money(BOOST)} bonus.` }),
      el('div', { class: 'board', style: { '--n': n } }, list.map((x, i) => el('div', { class: 'row' + (x.money >= FUNDED ? ' yes' : ''), style: { '--at': at(i) + 's' } },
        el('div', { class: 'thumb' }, pic(x)), face(who(x.owner)), el('div', { class: 'nm' }, el('b', { text: x.name }), el('i', { text: who(x.owner).name })),
        el('div', { class: 'bar' }, el('span', { style: { '--w': `${Math.round(x.money / top * 100)}%` } }), el('em', { style: { left: `${FUNDED / top * 100}%` } })), el('div', { class: 'cash' }, el('b', { text: '0' })), el('div', { class: 'stamp', text: x.money >= FUNDED ? `Made! +${money(BOOST)}` : '' }))))];
  }
  function draw() {
    const key = phase();
    signs();
    if (key === drawn && ctx.root.firstChild) return;   // same scene: only who we wait for can have changed, so the ads keep playing
    drawn = key;
    const kids = ['problem', 'draw', 'name'].includes(S.step) ? busy()
      : S.step === 'pitch' ? pitchScene()
      : S.step === 'fund' ? [el('p', { class: 'sub', text: SUB.fund }),
          el('div', { class: 'shelf' + (S.order.length > 5 ? ' two' : ''), style: { '--n': S.order.length } }, S.order.map(id => el('div', { class: 'good' }, el('div', { class: 'card' }, pic(item(id))), el('b', { text: item(id).name }), el('i', {}, face(who(id)), ' ' + who(id).name))))]
      : resultScene();
    clearInterval(adTimer);
    adTimer = setInterval(() => { const a = [...ctx.root.querySelectorAll('.ad')], i = a.findIndex(x => x.classList.contains('on')); if (a.length) { a[i].classList.remove('on'); a[(i + 1) % a.length].classList.add('on'); } }, 7000);
    ctx.root.replaceChildren(el('div', { class: `studio ${S.step} b${S.beat}` }, el('div', { class: 'rays' }), el('div', { class: 'stage' }, kids),
      el('div', { class: 'tick' }, el('b', { text: 'LIVE' }), el('span', { text: 'The Late Late Shopping Show' }), el('em', { text: S.rounds > 1 ? `Show ${S.round + 1} of ${S.rounds}` : 'One night only' }))));
  }
  function order(id) {   // somebody tapped SOLD: the counter jumps and their animal flies up
    S.sold = (S.sold || 0) + 1;
    const o = ctx.root.querySelector('.orders'), s = ctx.root.querySelector('.stage');
    if (o) { const k = o.parentNode; o.textContent = String(S.sold); k.classList.add('on'); k.style.setProperty('--s', Math.min(1, S.sold / (S.order.length * 5))); o.animate([{ transform: 'scale(1.7) rotate(-12deg)' }, { transform: 'none' }], { duration: 280 }); }
    if (!s || s.querySelectorAll('.fly').length > 24) return;
    const f = el('div', { class: 'fly', style: { left: `${8 + Math.random() * 84}%` } }, avatarOf(who(id)) + ' 💵');
    s.append(f); setTimeout(() => f.remove(), 1800); ctx.sound('pop');
  }

  /* ---------- phones ---------- */
  function views() {
    for (const p of players()) ctx.setView(p.id, viewFor(p.id));
  }
  function viewFor(id) {
    const ph = phase(), x = item(id), mine = byAuthor(id);
    const left = NEXT[S.step] ? here().filter(p => !S.done[p.id]).map(p => p.id) : [];
    const wait = (title, sub, emoji, turn, more) => ({ phase: ph, kind: 'wait', title, sub, emoji, react: true, turn, ...more });
    if (NEXT[S.step] && S.done[id]) return S.step === 'fund' ? wait('Money sent!', '', '💸', { icon: '✓', text: 'Your money is in' }, { waitFor: left }) : wait('Got it!', 'Enjoy the ads.', '📺', { icon: '✓', text: 'You’re done' }, { waitFor: left });
    if (S.step === 'problem' && mine) return { phase: ph, kind: 'fill', start: mine.start, ends: mine.ends, turn: { icon: '😩', text: 'Tell us your problem', you: true } };
    if (S.step === 'draw' && x) return { phase: ph, kind: 'draw', line: x.start.replace('___', x.end), turn: { icon: '💡', text: 'Invent something that fixes it', you: true } };
    if (S.step === 'name' && x) return { phase: ph, kind: 'name', line: x.start.replace('___', x.end), names: x.names, slogans: x.slogans, turn: { icon: '🏷️', text: 'Name your invention', you: true } };
    if (S.step === 'pitch') {
      const sid = S.order[S.turn], y = item(sid);
      if (sid !== id) return { phase: ph, kind: 'sold', at: `${S.round}:${S.turn}`, name: S.beat ? y.name : '', turn: { icon: '🛒', text: `${who(sid).name} is selling` } };
      return { phase: ph, kind: 'sell', beat: S.beat, opener: y.opener, line: y.start.replace('___', y.end), name: y.name, slogan: y.slogan, bonus: y.bonus, turn: { icon: '🎤', text: 'You’re on the air!', you: true } };
    }
    if (S.step === 'fund') return { phase: ph, kind: 'fund', purse: PURSE, chip: CHIP, goods: S.order.filter(o => o !== id).map(o => ({ id: o, name: item(o).name, who: who(o).name, face: avatarOf(who(o)) })), turn: { icon: '💸', text: 'Who gets your money?', you: true } };
    if (S.step === 'results' && !S.beat && ranked()[0]?.money) return wait('Watch the TV!', 'The money is coming in.', '🤞', { icon: '💵', text: 'Counting the money' });
    if (S.step === 'results' && x) { const made = x.money >= FUNDED;
      return { phase: ph, kind: 'got', react: true, turn: { icon: '💵', text: 'The money is in' }, won: x.money + (made ? BOOST : 0), name: x.name, why: made ? `${money(x.money)} raised, plus ${money(BOOST)} for getting made` : x.money ? `raised, and ${money(FUNDED)} gets it made` : 'The world is not ready.' }; }
    return wait('Look at the TV', '', '📺');
  }
  const allIn = () => here().length > 0 && here().every(p => S.done[p.id]);
  const NEXT = { problem: toDraw, draw: toName, name: toPitch, fund: results };
  function finished(id) { S.done[id] = 1; ctx.sound('pop'); draw(); for (const p of players()) if (S.done[p.id]) ctx.setView(p.id, viewFor(p.id)); if (allIn()) NEXT[S.step](); else ctx.save(); }

  return {
    start() {
      const n = players().length;
      S = { round: -1, rounds: n <= 5 ? 2 : 1, step: 'problem', order: [], items: {}, done: {}, split: {}, score: {}, best: {}, seen: [], turn: 0, beat: 0, sold: 0 };
      beginRound();
    },
    onMessage(id, msg) {
      if (!msg || typeof msg !== 'object' || !players().some(p => p.id === id)) return;
      if (S.step === 'pitch') {
        if (msg.op === 'sold' && msg.turn === `${S.round}:${S.turn}` && S.order[S.turn] !== id) return order(id);
        if (msg.op === 'next' && msg.phase === phase() && S.order[S.turn] === id) nextBeat();
        return;
      }
      if (msg.phase !== phase() || S.done[id]) return;
      const last = msg.op === 'done', x = item(id);
      if (S.step === 'problem') { const m = byAuthor(id); if (!m) return; m.end = clean(msg.text, 60).replace(/[.!]+$/, ''); if (last && m.end) finished(id); }
      else if (S.step === 'draw' && x) { const d = slim(msg.drawing); if (d) x.drawing = d; if (last && x.drawing) finished(id); }
      else if (S.step === 'name' && x) { x.name = clean(msg.name, 30); x.slogan = clean(msg.slogan, 60); if (last && x.name) finished(id); }
      else if (S.step === 'fund') {
        const split = {}; let left = PURSE;
        for (const [to, n] of Object.entries(msg.split && typeof msg.split === 'object' ? msg.split : {}).slice(0, 20)) {
          if (to === id || !Object.hasOwn(S.items, to) || !Number.isInteger(n) || n <= 0 || n % CHIP) continue;
          const give = Math.min(n, left); if (give) { split[to] = give; left -= give; }
        }
        S.split[id] = split; if (last) finished(id);
      }
    },
    onPlayers() { draw(); views(); if (NEXT[S.step] && allIn()) NEXT[S.step](); },
    skip() { if (S.step === 'pitch') nextTurn(); else if (S.step === 'results') afterBoard(); else NEXT[S.step](); },
    pause() {}, resume() {},
    snapshot() { return { S, left: t ? t.remaining() : 5 }; },
    restore(snap) {
      if (!snap || !snap.S) return this.start();
      S = snap.S; drawn = '';
      go(S.step, Math.max(3, snap.left || 5), S.step === 'pitch' ? nextBeat : S.step === 'results' ? afterBoard : NEXT[S.step]);
    },
    destroy() { t?.stop(); clearInterval(adTimer); },
  };
}

/* ---------- the phone ---------- */
export function createPlayer(ctx) {
  let key = '', timer = 0;
  const draftSoon = msg => { clearTimeout(timer); timer = setTimeout(() => ctx.send(msg()), 600); };
  const input = (max, placeholder) => el('input', { type: 'text', maxlength: max, placeholder, autocomplete: 'off', autocapitalize: 'sentences', enterkeyhint: 'done' });
  const show = (...kids) => { ctx.kit.reset(); ctx.root.replaceChildren(el('div', { class: 'k tm' }, ...kids)); ctx.root.scrollTop = 0; };

  const screens = {
    wait(v) { ctx.kit.wait(v.title || 'Look at the TV', v.sub || '', v.emoji || '📺'); },
    fill(v) {
      const f = fill(v.start, '');
      const inp = input(60, 'your own words');
      const go = el('button', { class: 'go', type: 'button', disabled: true, text: 'Send my problem', onclick: () => finish(inp.value.trim()) });
      const finish = text => { if (!text) return; clearTimeout(timer); for (const b of ctx.root.querySelectorAll('button,input')) b.disabled = true; ctx.vibrate(30); ctx.send({ phase: v.phase, op: 'done', text }); };
      inp.addEventListener('input', () => { go.disabled = !inp.value.trim(); draftSoon(() => ({ phase: v.phase, op: 'draft', text: inp.value })); });
      inp.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); finish(inp.value.trim()); } });
      show(el('h2', {}, f.a, el('u', { text: '      ' }), f.b), inp, go, el('p', { text: 'or tap one' }), el('div', { class: 'opts' }, v.ends.map(e => el('button', { class: 'opt', type: 'button', text: e, onclick: ev => { ev.currentTarget.classList.add('on'); finish(e); } }))));
    },
    draw(v) { ctx.kit.draw({ key: v.phase, title: v.line, sub: 'Draw the thing that fixes it.', button: 'It is finished!', onDraft: drawing => ctx.send({ phase: v.phase, op: 'draft', drawing }), onSubmit: drawing => ctx.send({ phase: v.phase, op: 'done', drawing }) }); },
    name(v) {
      const a = input(30, 'its name'), b = input(60, 'slogan'); let i = 0, j = 0;
      const msg = op => ({ phase: v.phase, op, name: a.value.trim(), slogan: b.value.trim() });
      const go = el('button', { class: 'go', type: 'button', disabled: true, text: 'Ready to sell', onclick: () => { clearTimeout(timer); for (const x of ctx.root.querySelectorAll('button,input')) x.disabled = true; ctx.vibrate(30); ctx.send(msg('done')); } });
      const changed = () => { go.disabled = !a.value.trim(); draftSoon(() => msg('draft')); };
      a.addEventListener('input', changed); b.addEventListener('input', changed);
      const dice = (label, set) => el('button', { class: 'dice', type: 'button', 'aria-label': label, text: '🎲', onclick: () => { set(); ctx.vibrate(15); changed(); } });
      show(el('p', { class: 'line', text: v.line }), el('h2', { text: 'What is it called?' }), el('div', { class: 'pair' }, a, dice('Pick a name for me', () => { a.value = v.names[i++ % v.names.length]; })),
        el('h2', { text: 'What is the slogan?' }), el('div', { class: 'pair' }, b, dice('Pick a slogan for me', () => { b.value = v.slogans[j++ % v.slogans.length]; })), go);
    },
    sell(v) {
      const say = [[v.opener, `“${v.line}.” Does that sound like you?`], ['Say it like a game show host:', `Then you need the ${v.name}!`], ['Now sell it. How does it work?', `“${v.slogan}”`], ['Explain why this is amazing:', `You also get ${v.bonus}!`]][v.beat] || ['', ''];
      show(el('div', { class: 'steps' }, ['Problem', 'Name', 'Show it', 'Bonus'].map((t, i) => el('i', { class: i < v.beat ? 'was' : i === v.beat ? 'on' : '', text: t }))), el('p', { text: say[0] }), el('h2', { class: 'cue', text: say[1] }), el('button', { class: 'go', type: 'button', text: ['Reveal the name', 'Reveal the invention', 'But wait, there is more!', 'Thank you, good night!'][v.beat] || 'Next', onclick: e => { e.currentTarget.disabled = true; ctx.vibrate(30); ctx.send({ phase: v.phase, op: 'next' }); } }));
    },
    sold(v) {
      let last = 0, n = 0;
      const tally = el('p', { class: 'want', text: 'Tap it whenever you want one.' });
      const b = el('button', { class: 'soldbtn', type: 'button', text: 'SOLD!', onclick: () => { const now = Date.now(); if (now - last < 260) return; last = now; n++; tally.textContent = n === 1 ? 'You want one!' : `You want ${n} of them!`; ctx.vibrate(15); b.animate([{ transform: 'scale(.92)' }, { transform: 'none' }], { duration: 160 }); ctx.send({ op: 'sold', turn: v.at }); } });
      show(b, tally);
    },
    got(v) { show(el('div', { class: 'won' + (v.won ? '' : ' none') }, el('b', { text: v.won ? `+${money(v.won)}` : '🪦' }), el('h2', { text: v.name }), el('p', { text: v.why }))); },
    fund(v) {
      const got = {}; const left = () => v.purse - Object.values(got).reduce((s, n) => s + n, 0);
      const purse = el('h2', { class: 'purse' }), rows = [];
      const go = el('button', { class: 'go', type: 'button', text: 'Invest it', onclick: () => { clearTimeout(timer); for (const x of ctx.root.querySelectorAll('button')) x.disabled = true; ctx.vibrate(30); ctx.send({ phase: v.phase, op: 'done', split: got }); } });
      const paint = () => { purse.textContent = left() ? `${money(left())} left to spend` : 'All in!'; go.disabled = left() === v.purse; for (const r of rows) r(); };
      const move = (id, d) => { const n = (got[id] || 0) + d; if (n < 0 || d > left()) return; if (n) got[id] = n; else delete got[id]; ctx.vibrate(10); paint(); draftSoon(() => ({ phase: v.phase, op: 'draft', split: got })); };
      const list = el('div', { class: 'goods' }, v.goods.map(g => { const amt = el('span', { class: 'amt' }), less = el('button', { type: 'button', text: '−', 'aria-label': 'less for ' + g.name, onclick: () => move(g.id, -v.chip) }), more = el('button', { type: 'button', text: '+', 'aria-label': 'more for ' + g.name, onclick: () => move(g.id, v.chip) });
        rows.push(() => { amt.textContent = money(got[g.id] || 0); less.disabled = !got[g.id]; more.disabled = !left(); });
        return el('div', { class: 'g' }, el('div', { class: 'gn' }, el('b', { text: g.name }), el('i', { text: `${g.face} ${g.who}` })), less, amt, more); }));
      show(purse, list, go); paint();
    },
  };
  return {
    onView(v) {
      if (!v || typeof v !== 'object' || !screens[v.kind]) return;
      const k = v.kind === 'sold' ? 'sold' + v.at : `${v.phase}:${v.kind}`;
      if (k === key && ctx.root.firstChild) return;
      clearTimeout(timer); key = k; screens[v.kind](v);
    },
    destroy() { clearTimeout(timer); },
  };
}

export function bot(view, rng) {
  if (!view) return null;
  const { phase } = view;
  if (view.kind === 'fill') return { phase, op: 'done', text: pickOf(view.ends, rng) };
  if (view.kind === 'draw') return { phase, op: 'done', drawing: randomDrawing(rng) };
  if (view.kind === 'name') return { phase, op: 'done', name: pickOf(view.names, rng), slogan: pickOf(view.slogans, rng) };
  if (view.kind === 'sell') return { phase, op: 'next' };
  if (view.kind === 'sold') return { op: 'sold', turn: view.at };
  if (view.kind === 'fund') { const split = {}; for (let i = 0; i < 10; i++) { const g = pickOf(view.goods, rng); split[g.id] = (split[g.id] || 0) + view.chip; } return { phase, op: 'done', split }; }
  return null;
}

/* ---------- how to play ---------- */
// A shoe magnet, drawn mark by mark, the way a family member would.
function magnet(cv) {
  const g = cv.getContext('2d'), u = cv.width / 100;
  const line = (c, w, ...pts) => () => { g.strokeStyle = c; g.lineWidth = w * u; g.lineCap = g.lineJoin = 'round'; g.beginPath(); pts.forEach(([x, y], i) => (i ? g.lineTo : g.moveTo).call(g, x * u, y * u)); g.stroke(); };
  const arc = (c, w, x, y, r, a, b) => () => { g.strokeStyle = c; g.lineWidth = w * u; g.lineCap = 'butt'; g.beginPath(); g.arc(x * u, y * u, r * u, a, b); g.stroke(); };
  const shoe = [[26, 60], [27, 73], [66, 74], [66, 68], [52, 64], [44, 55], [38, 60], [26, 60]];
  return [arc('#e53935', 11, 50, 24, 15, Math.PI, 0), line('#e53935', 11, [35, 24], [35, 33]), line('#e53935', 11, [65, 24], [65, 33]), line('#90a4ae', 11, [35, 38], [35, 40]), line('#90a4ae', 11, [65, 38], [65, 40]),
    line('#1e88e5', 3, ...shoe), line('#14091f', 2, [27, 76], [66, 76]), line('#14091f', 1.6, [41, 58], [46, 62]), line('#14091f', 1.6, [38, 61], [43, 65]),
    line('#fb8c00', 2, [24, 50], [20, 45]), line('#fb8c00', 2, [50, 50], [50, 44]), line('#fb8c00', 2, [74, 50], [79, 45])];
}
const sketch = (k, w, all) => { const cv = k.el('canvas', { width: w, height: Math.round(w * .8) }), m = magnet(cv); if (all) m.forEach(f => f()); return [cv, m]; };
export const tutorial = {
  score: [{ icon: '💵', text: 'Every dollar you raise is a point', points: '+$1' }, { icon: '🏭', text: `Raise ${money(FUNDED)} and it gets made`, points: `+${money(BOOST)}` }],
  steps: [
    { say: 'Give us a silly problem.', ms: 4800, draw(box, k) {
      const gap = k.el('u', { text: '            ' }), send = k.el('div', { class: 'tm-go', text: 'Send' }), f = k.phone(k.people[2], k.el('b', { class: 'tm-q' }, 'I can never find my ', gap), send);
      f.classList.add('xl'); box.append(f);
      [...'other shoe'].forEach((c, i) => k.at(700 + i * 130, () => { gap.textContent = 'other shoe'.slice(0, i + 1); if (i % 2) k.sound('tick'); }));
      k.at(2500, () => k.tap(send, () => { const b = k.say(k.people[2], 'I can never find my other shoe!'); b.classList.add('tm-cry'); box.append(b); k.sound('sad'); }));
    } },
    { say: 'Somebody else draws the fix!', ms: 5800, draw(box, k) {
      const [a, m] = sketch(k, 420), [b, n] = sketch(k, 1000), f = k.phone(k.people[0], k.el('b', { text: '“I can never find my other shoe.”' }), k.el('div', { class: 'tm-pad' }, a)); f.classList.add('xl');
      box.append(f, k.el('div', { class: 'tm-pic' }, b)); m.forEach((mark, i) => k.at(500 + i * 260, () => { mark(); n[i](); }));
    } },
    { say: 'Sell it like late-night TV!', ms: 5400, draw(box, k) {
      const p = k.people[0], card = k.el('div', { class: 'tm-pic' }, sketch(k, 1000, true)[0]);
      box.append(k.el('div', { class: 'tm-host' }, k.el('span', { class: 'face', style: { '--c': p.color }, text: p.avatar }), k.el('b', { text: p.name })), card);
      const talk = (at, t) => k.at(at, () => { box.querySelector('.tm-cry')?.remove(); const b = k.say(p, t); b.classList.add('tm-cry'); box.append(b); k.sound('pop'); });
      talk(500, 'Never lose a shoe again!'); talk(2300, 'It’s the Shoe Magnet!');
      k.at(2500, () => { card.append(k.el('div', { class: 'tm-tag', text: 'Shoe Magnet!' })); k.sound('fanfare'); });
    } },
    { say: 'Want one? Tap SOLD, then invest.', ms: 5200, draw(box, k) {
      const b = k.el('div', { class: 'tm-sold', text: 'SOLD!' }), f = k.phone(k.people[1], b), scr = f.querySelector('.screen'); f.classList.add('xl'); box.append(f, k.el('div', { class: 'tm-pic' }, sketch(k, 1000, true)[0]));
      k.at(400, () => k.tap(b)); k.at(1300, () => k.tap(b));
      k.at(2500, () => { const amt = k.el('strong', { text: '$0' }), plus = k.el('div', { class: 'tm-go', text: '+' }); scr.replaceChildren(k.el('b', { text: 'Shoe Magnet' }), amt, plus); k.tap(plus, () => { for (let i = 1; i < 6; i++) k.at(i * 180, () => { amt.textContent = money(i * CHIP); k.sound('pop'); }); }); });
    } },
    { say: `Raise ${money(FUNDED)} and it gets made!`, ms: 5000, draw(box, k) {
      const bar = k.el('i'), cash = k.el('b', { text: '$0' }), card = k.el('div', { class: 'tm-pic' }, sketch(k, 1000, true)[0]);
      box.append(card, k.el('div', { class: 'tm-raise' }, cash, k.el('div', { class: 'tm-bar' }, bar)));
      for (let i = 1; i <= 12; i++) k.at(400 + i * 130, () => { cash.textContent = money(i * CHIP); bar.style.width = `${i / 12 * 100}%`; if (i % 2) k.sound('tick'); });
      k.at(2300, () => { card.append(k.el('div', { class: 'tm-tag', text: 'We’re making it!' })); k.points(card, `+${money(BOOST)}`); k.sound('win'); });
    } },
  ],
};
