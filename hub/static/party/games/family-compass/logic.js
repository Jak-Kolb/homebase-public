// Pure rules for this game. No DOM, so the tests can import it in node.

export const CENTER = 0.15;          // nobody may pin the middle 15% of the map
export const HALF = CENTER / 2;      // 0.075 each side of the middle
export const EDGE = 0.015;           // keep pins just inside the border
export const PLACE_SECONDS = 20;
export const ZERO_AT = 0.62;         // a guess this far from the star's pin scores 0
export const FAR = 0.34;             // a guess farther than this counts as "far off"

const clamp = (v, a, b) => Math.min(b, Math.max(a, v));

export function inCenter(x, y) {
  return Math.abs(x - 0.5) < HALF - 1e-9 && Math.abs(y - 0.5) < HALF - 1e-9;
}

// Returns a legal pin, or null if the input is not two finite numbers.
// Pins inside the middle 15% are pushed straight out to the nearest edge of that zone.
export function cleanPin(x, y) {
  if (typeof x !== 'number' || typeof y !== 'number' || !Number.isFinite(x) || !Number.isFinite(y)) return null;
  x = clamp(x, EDGE, 1 - EDGE);
  y = clamp(y, EDGE, 1 - EDGE);
  if (inCenter(x, y)) {
    const dx = HALF - Math.abs(x - 0.5);
    const dy = HALF - Math.abs(y - 0.5);
    if (dx <= dy) x = x < 0.5 ? 0.5 - HALF : 0.5 + HALF;
    else y = y < 0.5 ? 0.5 - HALF : 0.5 + HALF;
  }
  return { x: Math.round(x * 1000) / 1000, y: Math.round(y * 1000) / 1000 };
}

export const dist = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

// 0 to 200, smooth (smoothstep), full marks on the star's pin, 0 from ZERO_AT away.
export function guessPoints(d) {
  const t = clamp(1 - d / ZERO_AT, 0, 1);
  return Math.round(200 * t * t * (3 - 2 * t));
}

// The star gets up to +100 for how close the family's average pin was to the star's own pin.
export function starPoints(d) {
  return Math.round(guessPoints(d) / 2);
}

export function average(pins) {
  if (!pins.length) return null;
  return { x: pins.reduce((a, p) => a + p.x, 0) / pins.length, y: pins.reduce((a, p) => a + p.y, 0) / pins.length };
}

// stars: how many stars share a round.
export function starsPerRound(n) { return n >= 7 ? 2 : 1; }

// 6 to 8 rounds, chosen so star turns are shared as evenly as possible.
export function roundCount(n) {
  const per = starsPerRound(n);
  let best = 6, bestSpread = Infinity;
  for (let r = 6; r <= 8; r++) {
    const slots = r * per;
    const spread = slots % n === 0 ? 0 : 1;
    if (spread < bestSpread || (spread === bestSpread && r > best)) { best = r; bestSpread = spread; }
  }
  return best;
}

// rounds: array of arrays of star ids. Everyone is the star about equally, and nobody is
// both stars of the same round.
export function planStars(ids, rng = Math.random) {
  const n = ids.length;
  const per = starsPerRound(n);
  const rounds = roundCount(n);
  const order = [...ids];
  for (let i = order.length - 1; i > 0; i--) { const j = Math.floor(rng() * (i + 1)); [order[i], order[j]] = [order[j], order[i]]; }
  const slots = rounds * per;
  const seq = [];
  for (let k = 0; k < slots; k++) seq.push(order[k % n]);
  const out = [];
  for (let r = 0; r < rounds; r++) {
    const group = seq.slice(r * per, r * per + per);
    if (group.length === 2 && group[0] === group[1]) {
      // swap with the next slot that differs
      for (let k = r * per + 2; k < seq.length; k++) if (seq[k] !== group[0]) { [seq[r * per + 1], seq[k]] = [seq[k], seq[r * per + 1]]; break; }
      group[1] = seq[r * per + 1];
    }
    out.push(group);
  }
  return out;
}

// Score one star. pins: {playerId: {x,y}} for everyone who placed a pin for this star.
// Guessers are everyone except the star. Returns per-player points and reveal facts.
export function scoreStar(starId, playerIds, pins) {
  const starPin = pins[starId] || null;
  const guessers = playerIds.filter(id => id !== starId);
  const placed = guessers.filter(id => pins[id]);
  const points = {};
  const each = {};
  let twist = false, avg = null, avgDist = null;
  if (starPin) {
    for (const id of placed) {
      const d = dist(pins[id], starPin);
      each[id] = { d, pts: guessPoints(d) };
      points[id] = each[id].pts;
    }
    avg = average(placed.map(id => pins[id]));
    if (avg) {
      avgDist = dist(avg, starPin);
      points[starId] = starPoints(avgDist);
    } else points[starId] = 0;
    const far = placed.filter(id => dist(pins[id], starPin) > FAR).length;
    twist = placed.length > 0 && far * 2 > placed.length;
  } else {
    points[starId] = 0;
  }
  return { starId, starPin, points, each, avg, avgDist, twist, placed: placed.length, guessers: guessers.length };
}
