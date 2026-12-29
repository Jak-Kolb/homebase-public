// Pose pairs. Rules for a new one, so that nobody is blamed by mistake:
// people copy a picture mirrored, so left against right is never the difference; the words name no side; and at least
// one hand has to move a long way (another part of the body), so you can see it from across a room.
const TEXT = { // one hand, both hands
  hip: ['on your hip', 'on your hips'], head: ['on top of your head', 'on top of your head'], up: ['straight up in the air', 'straight up in the air'],
  out: ['stretched out to the side', 'stretched out to the sides'], lap: ['in your lap', 'in your lap'], chin: ['under your chin', 'under your chin'],
  eye: ['over one eye', 'over your eyes'], ear: ['over your ear', 'over your ears'], chest: ['on your chest', 'on your chest'],
  mouth: ['over your mouth', 'over your mouth'], knee: ['on your knee', 'on your knees'], flex: ['flexing like a strongman', 'flexing like a strongman'],
};
export const words = ({lh, rh}) => lh === rh ? `Both hands ${TEXT[lh][1]}` : `One hand ${TEXT[lh][0]}, the other ${TEXT[rh][0]}`;

const P = [ // name, face, everybody's hands, the odd one's hands
  ['Teapot', 'smile', 'hip hip', 'hip head'], ['Sleepy bear', 'shut', 'chin chin', 'chin lap'], ['Royal wave', 'smile', 'lap up', 'up up'],
  ['Superhero', 'flat', 'hip hip', 'hip up'], ['Library hush', 'flat', 'lap mouth', 'lap up'], ['Strongman', 'flat', 'flex flex', 'flex lap'],
  ['Binoculars', 'flat', 'eye eye', 'lap lap'], ['Jazz hands', 'smile', 'up up', 'up lap'], ['Airplane', 'smile', 'out out', 'out up'],
  ['Scarecrow', 'flat', 'out out', 'out hip'], ['Loud concert', 'o', 'ear ear', 'ear lap'], ['Scary movie', 'o', 'eye eye', 'knee knee'],
  ['Oh no', 'o', 'mouth mouth', 'head head'], ['Lost keys', 'flat', 'head head', 'chest chest'], ['Winner', 'smile', 'up up', 'out out'],
  ['Royal portrait', 'flat', 'chest lap', 'chest up'], ['Gorilla', 'o', 'chest chest', 'head head'], ['Meditation', 'shut', 'knee knee', 'up up'],
  ['Fancy waiter', 'smile', 'up hip', 'up up'], ['Crossing guard', 'flat', 'out up', 'out out'], ['Phone call', 'smile', 'ear lap', 'ear up'],
  ['Deep thinker', 'flat', 'chin lap', 'head lap'], ['New crown', 'smile', 'head head', 'hip hip'], ['Drumroll', 'o', 'knee knee', 'knee head'],
  ['Salute', 'flat', 'head lap', 'head out'], ['Ballerina', 'smile', 'up out', 'up hip'], ['Freezing cold', 'flat', 'chest chest', 'chest out'],
  ['Peekaboo', 'smile', 'eye eye', 'eye lap'], ['Opera singer', 'o', 'out chest', 'up up'], ['Confused monkey', 'o', 'head chest', 'head out'],
  ['Sunbathing', 'shut', 'head head', 'head lap'], ['Dinner is late', 'flat', 'chin chin', 'hip hip'],
];
export const POSES = P.map(([name, face, all, odd], i) => {
  const spec = h => { const [lh, rh] = h.split(' '); return {eyes: face === 'shut' ? 'shut' : face === 'o' ? 'wide' : 'open', mouth: face === 'shut' ? 'flat' : face, tilt: 0, lh, rh}; };
  return {id: 'an' + (i + 1), name, base: spec(all), odd: spec(odd)};
});
