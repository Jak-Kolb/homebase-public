// tutorial.js
// The animated how-to-play that runs on the TV before a game, and the shared big moments (fx).
// A game exports: tutorial = {steps: [{say, ms, draw(box, k)}], score: [{icon, text, points}]}.
import {el, chip, renderDrawing} from './kit.js';
import {cover, lettering} from './covers.js';

export const PEOPLE = [ // the example family. Never a real player.
  {id: 'ex1', name: 'Mia', color: '#ff8a80', avatar: '🦊'}, {id: 'ex2', name: 'Grandpa', color: '#ffd54f', avatar: '🐼'},
  {id: 'ex3', name: 'Leo', color: '#81d4fa', avatar: '🐸'}, {id: 'ex4', name: 'Aunt Bea', color: '#a5d6a7', avatar: '🐙'},
];
const calm = () => matchMedia('(prefers-reduced-motion:reduce)').matches;

export class Tutorial {
  // app: the HostApp. It lends its timers, so Pause works here too.
  constructor(app, mod, {start}) {
    Object.assign(this, {app, mod, onStart: start, t: mod.tutorial, i: -1, mine: new Set()});
    this.box = el('div', {class: 'tut-box g-' + mod.meta.id});
    this.say = el('p', {class: 'tut-say'});
    this.dots = el('div', {class: 'tut-dots'}, this.t.steps.map(() => el('i')));
    this.node = el('div', {class: 'fill tut'}, this.box, el('div', {class: 'tut-top'}, el('b', {text: mod.meta.title}), this.dots), this.say);
  }
  get total() { return this.t.steps.reduce((s, x) => s + (x.ms || 5000), 0) / 1000; }
  at(ms, fn) { const n = this.i, t = this.app.timers.add(ms / 1000, () => { this.mine.delete(t); if (this.i === n && this.node.isConnected) this.app.safe(fn); }); this.mine.add(t); return t; }
  clear() { for (const t of this.mine) t.stop(); this.mine.clear(); }
  play() { this.go(0); }
  go(i) {
    this.clear(); this.i = i;
    if (i >= this.t.steps.length) return this.end();
    const s = this.t.steps[i];
    this.node.classList.remove('tut-end');
    [...this.dots.children].forEach((d, k) => { d.className = k < i ? 'was' : k === i ? 'on' : ''; });
    this.say.textContent = s.say; this.say.classList.toggle('long', s.say.length > 38);
    if (!calm()) this.say.animate([{opacity: 0, transform: 'translateY(1.2rem)'}, {opacity: 1, transform: 'none'}], {duration: 300, easing: 'ease-out'});
    this.box.replaceChildren(); this.box.dataset.step = i;
    this.app.safe(() => s.draw(this.box, this.kit()));
    this.at(s.ms || 5000, () => this.go(i + 1));
  }
  end() {
    this.clear(); this.i = this.t.steps.length; this.node.classList.add('tut-end');
    [...this.dots.children].forEach(d => { d.className = 'was'; });
    this.say.textContent = '';
    this.box.replaceChildren(el('div', {class: 'tut-cover'}, cover(this.mod.meta.id), lettering(this.mod.meta.id, this.mod.meta.title)), el('div', {class: 'tut-side'},
      el('div', {class: 'tut-score'}, (this.t.score || []).map(r => el('div', {}, el('i', {text: r.icon || '⭐'}), el('span', {text: r.text}), r.points && el('b', {text: r.points})))),
      el('div', {class: 'tut-acts'}, el('button', {class: 'ghost', type: 'button', text: '↻ Watch again', onclick: () => this.app.replay()}), el('button', {class: 'big', type: 'button', text: 'Start', onclick: () => this.onStart()}))));
    this.app.tutorialEnded();
  }
  kit() {
    const me = this;
    return {
      el, chip, renderDrawing, people: PEOPLE, calm: calm(),
      at: (ms, fn) => me.at(ms, fn),                     // run fn later; dropped by itself on skip, replay or the next step
      sound: name => me.app.sound(name),
      // a little phone to put in the picture: phone(person, child, child…). Its .screen holds the children.
      phone: (p, ...kids) => el('div', {class: 'tut-phone', style: {'--c': p.color}}, el('div', {class: 'who'}, el('span', {text: p.avatar}), el('span', {text: p.name})), el('div', {class: 'screen'}, ...kids)),
      // a finger that comes in and taps a node inside the box, then calls fn
      tap(node, fn) {
        const b = me.box.getBoundingClientRect(), r = node.getBoundingClientRect();
        const f = el('div', {class: 'tut-hand', text: '👆', style: {left: (r.left + r.width / 2 - b.left) + 'px', top: (r.top + r.height * .62 - b.top) + 'px'}});
        me.box.append(f);
        me.at(420, () => { node.classList.add('tapped'); me.app.sound('pop'); fn?.(); });
        me.at(900, () => f.remove());
      },
      points: (node, text) => pointsOn(node, text),
      say: (p, text) => el('div', {class: 'tut-bubble', style: {'--c': p.color}}, el('span', {class: 'av', text: p.avatar}), el('span', {text})),
    };
  }
}

/* ---- big moments, the same in every game ---- */
export function pointsOn(node, text) { // "+100" jumps out of a node
  const n = el('span', {class: 'fx-points' + (/^[-−]/.test(text) ? ' down' : ''), text});
  if (getComputedStyle(node).position === 'static') node.style.position = 'relative';
  node.append(n); setTimeout(() => n.remove(), 2200); return n;
}
export function makeFx(app, root) {
  return {
    // count(node, from, to): a number that runs up
    count(node, from, to, ms = 900) {
      const t0 = Date.now(), f = () => { const k = calm() ? 1 : Math.min(1, (Date.now() - t0) / ms), e = 1 - (1 - k) ** 3; node.textContent = Math.round(from + (to - from) * e).toLocaleString('en-US').replace('-', '−'); if (k < 1 && node.isConnected) requestAnimationFrame(f); };
      f();
    },
    points: pointsOn,
    // splash({title, sub, people, tone, ms}): one full-screen beat over the game. tone: 'good', 'bad', 'turn' or a colour.
    splash({title, sub, people = [], tone = 'turn', ms = 1600}) {
      root.querySelector('.fx-splash')?.remove();
      const c = {good: 'var(--good)', bad: 'var(--bad)', turn: 'var(--accent)'}[tone] || tone;
      const n = el('div', {class: 'fx-splash', style: {'--t': c}}, el('div', {}, people.length ? el('div', {class: 'who'}, people.map(p => el('span', {class: 'av', style: {'--c': p.color}, text: p.avatar}))) : null, el('h1', {text: title, style: {'--len': title.length}}), sub && el('p', {text: sub})));
      root.append(n); app.sound('whoosh'); setTimeout(() => n.classList.add('bye'), ms); setTimeout(() => n.remove(), ms + 350); return n;
    },
    confetti: () => app.confetti(),
    // standings(node, [{p, from, to, why}]): rows in the old order, points run up with the reason, then rows trade places.
    // p is a player ({name, color, avatar}). node needs a height. still: draw the end at once (after a TV refresh).
    standings(node, list, {still = false} = {}) {
      const by = k => [...list].sort((a, b) => b[k] - a[k]), end = by('to'), first = still || calm() ? end : by('from'), num = n => Math.round(n).toLocaleString('en-US').replace('-', '−');
      const rows = new Map(list.map(r => { const d = r.to - r.from, pts = el('b', {class: 'pts', text: num(first === end ? r.to : r.from)});
        return [r, {pts, d, n: el('div', {class: 'fx-row', style: {'--c': r.p.color}}, el('span', {class: 'av', text: r.p.avatar}), el('b', {class: 'nm', text: r.p.name}), el('span', {class: 'why', text: r.why || ''}), el('span', {class: 'plus' + (d < 0 ? ' down' : ''), text: d ? (d > 0 ? '+' : '') + num(d) : ''}), pts)}]; }));
      const place = o => o.forEach((r, i) => { rows.get(r).n.style.setProperty('--i', i); rows.get(r).n.classList.toggle('lead', o === end && r.to === end[0].to && r.to > 0); });
      const table = el('div', {class: 'fx-table', style: {'--n': list.length}}, [...rows.values()].map(x => x.n));
      place(first); node.replaceChildren(table);
      if (first === end) { table.classList.add('told'); return table; }
      setTimeout(() => { if (!table.isConnected) return; table.classList.add('told'); app.sound('score'); for (const [r, x] of rows) if (x.d) this.count(x.pts, r.from, r.to); }, 700);
      setTimeout(() => { if (table.isConnected) { place(end); if (end.some((r, i) => r !== first[i])) app.sound('whoosh'); } }, 2000);
      return table;
    },
  };
}
