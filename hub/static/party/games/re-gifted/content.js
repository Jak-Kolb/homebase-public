// re-gifted (the title people see is meta.title) content: gifts (with original art), pitch prompts and end-of-game notes.

// Each picture sits on a light disc so its dark outline reads on any background.
const svg = (disc, body) =>
  '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200" viewBox="0 0 200 200">' +
  `<circle cx="100" cy="100" r="98" fill="${disc}"/>` +
  `<g stroke="#1b1b2f" stroke-width="6" stroke-linejoin="round" stroke-linecap="round" fill="none">${body}</g></svg>`;
// Draws a part and its left-right mirror image.
const both = (part) => part + `<g transform="translate(200)scale(-1 1)">${part}</g>`;

export const GIFTS = [
  {
    id: 'dragon', name: 'a pet baby dragon', value: 250,
    line: 'House-trained. The house was not dragon-trained.',
    art: svg('#cfeaff',
      both('<path fill="#ff9f43" d="M64 118L14 74l6 54 18-8 10 20 20-6z"/>') +
      '<path fill="#4cc27a" d="M126 162q24 2 28-16l-12-4 20-22 16 26-10 1q-4 36-42 35z"/>' +
      '<ellipse cx="100" cy="142" rx="38" ry="42" fill="#4cc27a"/><ellipse cx="100" cy="150" rx="22" ry="29" fill="#ffe08a"/>' +
      both('<ellipse cx="74" cy="183" rx="17" ry="9" fill="#4cc27a"/><path fill="#ffe08a" d="M66 44L58 12l30 20z"/>') +
      '<ellipse cx="100" cy="68" rx="48" ry="40" fill="#4cc27a"/><ellipse cx="100" cy="86" rx="30" ry="17" fill="#8fe3ab"/>' +
      both('<circle cx="80" cy="56" r="11" fill="#fff"/><circle cx="82" cy="58" r="3"/><path d="M91 80v1"/>') +
      '<path d="M88 92q12 8 24 0"/>'),
  },
  {
    id: 'treehouse', name: 'a treehouse with a slide', value: 225,
    line: 'No grown-ups allowed. Grandma has the password.',
    art: svg('#cfeaff',
      '<path fill="#8a5a34" d="M86 120h28l8 72H78z"/>' +
      both('<circle cx="50" cy="72" r="36" fill="#3fa66a"/>') + '<circle cx="100" cy="48" r="42" fill="#3fa66a"/>' +
      '<path fill="#ffc44d" d="M62 74h76v50H62z"/><path fill="#d8344f" d="M48 78l52-44 52 44z"/>' +
      '<path fill="#cfeaff" d="M72 88h22v20H72z"/><path fill="#8a5a34" d="M106 90h20v34h-20z"/>' +
      '<path fill="#3f8ee8" d="M130 128q8 50 54 56l6-16q-34-6-38-40z"/><path fill="#8a5a34" d="M46 122h108v11H46z"/>' +
      '<path d="M54 134l-6 52M72 134l-4 52M53 150h18M51 168h18"/>'),
  },
  {
    id: 'balloon', name: 'a hot-air balloon', value: 200,
    line: 'Seats four, or two people and a proper picnic.',
    art: svg('#bfe6ff',
      '<path fill="#fff" d="M18 152q-2-18 16-16 8-14 20-2 14 0 12 18zM140 60q0-14 14-12 10-12 20 2 14 0 10 14h-44z"/>' +
      '<path d="M74 120l8 32M126 120l-8 32M100 122v28"/>' +
      '<path fill="#e8405a" d="M100 12C34 12 22 82 68 124h64c46-42 34-112-32-112z"/>' +
      '<path fill="#ffc44d" d="M100 12c-32 30-28 84-14 112h28c14-28 18-82-14-112z"/>' +
      '<path fill="#b9763f" d="M76 152h48l-5 34H81z"/><path d="M79 168h42"/>'),
  },
  {
    id: 'jetpack', name: 'a gently used jetpack', value: 200,
    line: 'One owner. He only flew it to the mailbox.',
    art: svg('#dfe8ff',
      '<path stroke-width="16" d="M84 64C78 6 122 6 116 64"/><path stroke="#8a5a34" stroke-width="7" d="M84 64C78 6 122 6 116 64"/>' +
      both('<path fill="#ff7a2f" d="M48 148q-8 28 20 46 28-18 20-46z"/><path fill="#ffd84d" stroke="none" d="M58 152q-2 16 10 28 12-12 10-28z"/>' +
        '<path fill="#1b1b2f" d="M54 134h28l8 16H46z"/><rect x="44" y="52" width="48" height="84" rx="10" fill="#c9d3e6"/>' +
        '<path fill="#e8405a" d="M44 66Q46 22 68 20q22 2 24 46z"/><path fill="#e8405a" d="M44 104h48v14H44zM44 98l-20 34h20z"/>') +
      '<rect x="84" y="70" width="32" height="50" rx="6" fill="#ffc44d"/><circle cx="100" cy="88" r="9" fill="#fff"/><path d="M100 88l4-4M94 108h12"/>'),
  },
  {
    id: 'robot', name: 'a dishwashing robot', value: 175,
    line: 'It sighs loudly, but it does the pans too.',
    art: svg('#d3f3ec',
      '<path stroke-width="18" d="M62 100L34 122M138 100l22-14"/><path stroke="#9fb4c8" stroke-width="7" d="M62 100L34 122M138 100l22-14"/>' +
      '<path d="M100 28V14"/><circle cx="100" cy="13" r="6" fill="#e8405a"/>' +
      '<rect x="62" y="28" width="76" height="50" rx="12" fill="#9fb4c8"/><rect x="72" y="38" width="56" height="28" rx="8" fill="#1b1b2f"/>' +
      '<path stroke="#6ff0d8" d="M84 54q4-7 8 0M108 54q4-7 8 0"/>' +
      '<rect x="60" y="84" width="80" height="78" rx="12" fill="#9fb4c8"/><path fill="#ff8fb0" d="M74 84h52v20l8 44H66l8-44z"/><path d="M86 122h28v12H86z"/>' +
      both('<circle cx="78" cy="174" r="13" fill="#1b1b2f"/>') +
      '<circle cx="162" cy="78" r="27" fill="#fff"/><circle cx="162" cy="78" r="15" fill="#d8ecff" stroke-width="4"/>' +
      '<rect x="14" y="112" width="36" height="24" rx="6" fill="#ffd84d"/><g fill="#fff" stroke-width="4"><circle cx="26" cy="98" r="8"/><circle cx="42" cy="86" r="6"/><circle cx="28" cy="74" r="5"/></g>'),
  },
  {
    id: 'chocolate', name: 'a chocolate fountain', value: 150,
    line: 'Dip a strawberry. Dip a finger. Dip an uncle.',
    art: svg('#ffe3ea',
      '<path fill="#c9d3e6" d="M26 148h148q-6 38-44 40H70q-38-2-44-40z"/><ellipse cx="100" cy="148" rx="74" ry="13" fill="#7a4323"/>' +
      '<path fill="#7a4323" d="M50 104q50-20 100 0l-8 44q-8-9-16 2-12-12-26 2-14-14-26-2-8-11-16-2z"/>' +
      '<path fill="#7a4323" d="M70 60q30-16 60 0l-6 42q-12-9-24 2-12-11-24-2z"/><path fill="#7a4323" d="M88 60q-4-40 12-44 16 4 12 44z"/>' +
      '<path stroke="#c98a55" d="M66 112l4 22M84 68l2 18M97 30v18"/>' +
      '<path d="M190 48l-26 34"/><path fill="#e8405a" d="M142 82q14-12 28 6 2 22-28 30-10-22 0-36z"/><path fill="#3fa66a" d="M146 78l22 14 6-14-14-10z"/><path stroke="#ffd84d" stroke-width="4" d="M150 94v1M156 104v1M147 106v1"/>'),
  },
  {
    id: 'treasure', name: 'a pirate treasure chest', value: 150,
    line: 'The pirate would also like it back.',
    art: svg('#cdeef0',
      '<path fill="#8a5a34" d="M30 88Q28 26 100 26t70 62z"/><path fill="#5d3a1f" d="M44 88q0-46 56-46t56 46z"/>' +
      '<path fill="#ffc44d" d="M36 108q8-34 32-28 14-26 38-8 26-14 34 10 22 0 24 26z"/>' +
      '<g stroke-width="4"><circle cx="70" cy="92" r="9" fill="#ffe08a"/><circle cx="132" cy="92" r="9" fill="#ffe08a"/><path fill="#e8405a" d="M90 82l10-12 12 12-11 16z"/></g>' +
      '<path fill="#a86b3a" d="M28 106h144v66H28z"/><path d="M28 138h144"/>' +
      both('<path fill="#ffc44d" d="M44 106h14v66H44z"/>') + '<rect x="84" y="112" width="32" height="36" rx="6" fill="#ffc44d"/><path d="M100 126v10"/>'),
  },
  {
    id: 'castle', name: 'a bouncy castle', value: 125,
    line: 'Rated for ten kids or one uncle after dessert.',
    art: svg('#d9f2ff',
      '<path d="M44 40V12M156 40V12"/><path fill="#ffc44d" d="M44 12l22 8-22 8zM156 12l22 8-22 8z"/>' +
      '<rect x="50" y="72" width="100" height="84" rx="12" fill="#ffc44d"/><path fill="#5d3a8f" d="M66 156v-32q0-34 34-34t34 34v32z"/>' +
      both('<path fill="#3f8ee8" d="M24 66q2-28 20-32 18 4 20 32z"/><rect x="24" y="62" width="40" height="98" rx="16" fill="#e8405a"/><path d="M38 88h12"/>') +
      '<path stroke="#ffe0c2" stroke-width="7" d="M100 122l-18-12M100 122l18-12M100 126v10l-10 10M100 136l10 10"/><circle cx="100" cy="108" r="11" fill="#ffe0c2" stroke-width="4"/>' +
      '<rect x="14" y="150" width="172" height="34" rx="17" fill="#4cc27a"/><path d="M56 152v30M100 152v30M144 152v30"/>'),
  },
  {
    id: 'guitar', name: 'an electric guitar', value: 125,
    line: 'Goes up to eleven. Bedtime is at eight.',
    art: svg('#ffe9b8',
      '<path fill="#ffd84d" d="M30 34h30L48 60h20l-40 44 10-32H18zM158 104h24l-10 20h16l-32 36 8-26h-16z"/>' +
      '<g transform="rotate(32 100 100)"><path fill="#1b1b2f" d="M88 24L84 2l30-8 2 30z"/><path fill="#b9763f" d="M91 20h18v100H91z"/><path stroke-width="3" d="M91 40h18M91 56h18M91 72h18M91 88h18"/>' +
      '<path fill="#e8405a" d="M91 112C80 88 56 86 54 108c0 16 12 18 8 32-18 26-4 58 38 58s56-32 38-58c-4-14 8-16 8-32-2-22-26-20-37 4z"/>' +
      '<path fill="#fff" stroke-width="4" d="M82 126h36v44H82z"/><path d="M88 138h24M88 152h24M88 180h24"/><path stroke="#c9d3e6" stroke-width="2" d="M97 6v172M103 6v172"/></g>'),
  },
  {
    id: 'telescope', name: 'a big brass telescope', value: 100,
    line: 'See the rings of Saturn, or what the neighbors got.',
    art: svg('#cdd3ff',
      '<path fill="#fff3c4" d="M56 22a28 28 0 1 0 22 44A30 30 0 0 1 56 22z"/><path fill="#ffd84d" d="M106 20l5 11 12 1-9 8 3 12-11-7-11 7 3-12-9-8 12-1z"/>' +
      '<g fill="#8a5a34"><path d="M94 116h12v74H94z"/><path d="M90 114l12 6-38 70-14-4zM110 114l-12 6 38 70 14-4z"/></g>' +
      '<g transform="rotate(-28 100 104)"><path fill="#1b1b2f" d="M16 96h18v18H16z"/><path fill="#ffc44d" d="M32 88h50v34H32z"/><path fill="#e59a2f" d="M80 82h62v46H80z"/><path fill="#ffc44d" d="M140 74h24v62h-24z"/><path stroke="#fff3c4" d="M90 94h40"/></g>' +
      '<circle cx="100" cy="118" r="9" fill="#e8405a"/>'),
  },
  {
    id: 'teddy', name: 'a car-sized teddy bear', value: 100,
    line: 'It gets the front seat. You get the bus.',
    art: svg('#ffe3ea',
      both('<circle cx="62" cy="34" r="19" fill="#b9763f"/><circle cx="62" cy="34" r="8" fill="#ffd9a8" stroke="none"/><path fill="#b9763f" d="M62 98Q18 104 22 136q18 14 44-6z"/>') +
      '<ellipse cx="100" cy="138" rx="48" ry="48" fill="#b9763f"/><ellipse cx="100" cy="144" rx="28" ry="30" fill="#ffd9a8"/>' +
      both('<circle cx="60" cy="174" r="21" fill="#b9763f"/><circle cx="60" cy="174" r="9" fill="#ffd9a8" stroke="none"/>') +
      '<circle cx="100" cy="64" r="46" fill="#b9763f"/><ellipse cx="100" cy="78" rx="22" ry="17" fill="#ffd9a8"/><path fill="#1b1b2f" d="M93 70h14l-7 7z"/><path d="M90 84q10 8 20 0M80 54v3M120 54v3"/>' +
      '<path fill="#e8405a" d="M100 112L74 98v28zM100 112l26-14v28z"/>'),
  },
  {
    id: 'popcorn', name: 'a popcorn cart', value: 75,
    line: 'Butter on the popcorn, the couch and the cat.',
    art: svg('#d3f3ec',
      '<path fill="#fff" d="M50 62h100v64H50z"/><path fill="#ffe08a" d="M50 126v-24q8-14 18-8 6-16 20-8 10-12 22 0 14-8 20 6 14-4 20 10v24z"/>' +
      '<g fill="#fff" stroke-width="4"><circle cx="76" cy="80" r="7"/><circle cx="104" cy="72" r="7"/><circle cx="128" cy="82" r="7"/></g><path d="M66 112q5-6 10 0M94 106q5-6 10 0M122 112q5-6 10 0"/>' +
      '<path fill="#e8405a" d="M36 62l14-34h100l14 34z"/><path fill="#fff" d="M66 62l8-34h16l-3 34zM113 62l-3-34h16l8 34z"/>' +
      '<path fill="#e8405a" d="M44 126h112v34H44z"/><path stroke="#ffc44d" d="M60 143h80"/><path d="M156 134h24"/>' +
      both('<circle cx="66" cy="170" r="19" fill="#ffc44d"/><path d="M66 160v20M56 170h20"/>')),
  },
  {
    id: 'skate', name: 'one roller skate', value: 50,
    line: 'Half the fun, twice the hopping.',
    art: svg('#e6dcff',
      '<path fill="#ff6fa0" d="M54 26h56v48q8 18 40 22 26 6 26 34H48q8-50 6-104z"/><path fill="#fff" d="M50 22h64v20H50z"/><path fill="#fff" d="M176 130q0-26-22-32-10 12-10 32z"/>' +
      '<path stroke="#fff" d="M88 56h22M88 70h24M94 84h26"/><path fill="#ffd84d" d="M70 82l4 9 10 1-7 7 2 10-9-5-9 5 2-10-7-7 10-1z" stroke-width="4"/>' +
      '<path fill="#1b1b2f" d="M42 130h136v10H42z"/><path fill="#3fa66a" d="M172 138h16l-4 16h-10z"/>' +
      '<g fill="#3fd0c9"><circle cx="70" cy="162" r="19"/><circle cx="142" cy="162" r="19"/></g><path d="M70 162h.1M142 162h.1" stroke-width="12"/>'),
  },
  {
    id: 'duck', name: 'a duck in a top hat', value: 25,
    line: 'Rubber body. Iron dignity.',
    art: svg('#cfeaff',
      '<path fill="#ffd84d" d="M20 110q34 18 74 4h56q24 16 14 44-14 26-62 26-74 0-82-74z"/><circle cx="118" cy="88" r="36" fill="#ffd84d"/>' +
      '<ellipse stroke="none" fill="#ffd84d" cx="120" cy="114" rx="25" ry="14"/><path fill="#ffb52e" d="M62 136q28-12 54 2-6 26-32 24-18-4-22-26z"/>' +
      '<path fill="#ff7a2f" d="M150 84q32-4 36 10-14 14-38 8z"/><circle cx="130" cy="78" r="4" fill="#1b1b2f"/>' +
      '<g transform="rotate(-8 112 50)"><path fill="#4a4a78" d="M90 8h48v44H90z"/><path fill="#e8405a" d="M90 36h48v14H90z"/><path fill="#4a4a78" d="M74 50h80v11H74z"/></g>' +
      '<path fill="#6fb8f0" d="M10 164q14-14 30 0t30 0 30 0 30 0 30 0 30 0q-26 32-90 34-64-2-90-34z"/>'),
  },
  {
    id: 'sock', name: 'one sock with a hole', value: -25,
    line: 'The other sock got out while it could.',
    art: svg('#d9f2ff',
      '<path fill="#e8405a" d="M52 30h58v74q2 14 20 20 40 6 40 32 0 24-34 24H92q-42-2-40-50z"/>' +
      '<path fill="#fff" d="M52 58h58v18H52zM52 94h58v10q0 6 4 10H52z"/><path fill="#ffc44d" d="M46 18h70v24H46zM52 130q22 0 28 48-28-8-28-48z"/>' +
      '<circle cx="154" cy="152" r="17" fill="#5d2036"/><path fill="#ffc9a3" d="M146 160q-6-20 14-24 26-4 28 14 0 18-22 18-14 0-20-8z"/><path fill="#fff" stroke-width="4" d="M172 144q12-2 12 8-6 6-12 2z"/>'),
  },
  {
    id: 'sweater', name: 'a sweater with 3 arms', value: -25,
    line: 'Grandma lost count and will not discuss it.',
    art: svg('#ffe9b8',
      '<path fill="#2f8f5b" d="M112 74l40-60 28 18-40 72z"/><path fill="#ffc44d" d="M146 22l8-14 32 20-9 14z"/>' +
      both('<path fill="#2f8f5b" d="M66 62L18 122l24 22 32-34z"/><path fill="#ffc44d" d="M20 112L8 128l26 24 12-14z"/>') +
      '<path fill="#2f8f5b" d="M64 60h72l8 116H56z"/><path fill="#ffc44d" d="M78 58q22 20 44 0l-4-10H82zM55 164h90v16H55z"/>' +
      '<path stroke="#fff" d="M62 94l10 10 10-10 9 10 9-10 9 10 9-10 10 10 10-10"/><path fill="#e8405a" d="M100 148q-26-16-18-28 10-8 18 4 8-12 18-4 8 12-18 28z"/>'),
  },
  {
    id: 'candycane', name: 'a pre-licked candy cane', value: -50,
    line: 'Lightly fuzzy. Mostly minty.',
    art: svg('#d3f3ec',
      '<path stroke-width="46" stroke-linecap="butt" d="M74 186V78a36 34 0 0 1 72 0v26"/><path stroke="#fff" stroke-width="34" stroke-linecap="butt" d="M74 180V78a36 34 0 0 1 72 0v20"/>' +
      '<path stroke="#e8405a" stroke-width="34" stroke-linecap="butt" stroke-dasharray="17 17" d="M74 180V78a36 34 0 0 1 72 0v20"/>' +
      '<path fill="#ff8fb0" d="M192 116q-30-24-58-14-22 12-10 28 18 16 62 18z"/><path stroke="#c9486f" d="M184 132q-22-12-44-12"/>' +
      '<g fill="#6fc4ff" stroke-width="4"><path d="M124 148q-10 16 0 20 10-4 0-20zM146 154q-10 18 0 24 10-6 0-24z"/></g>' +
      '<path stroke-width="4" d="M52 120q-20-8-24 8M50 138q-16 2-18 16M96 128q14-2 12-14M96 152q12 8 18 0"/>'),
  },
  {
    id: 'lights', name: 'a knot of dead lights', value: -50,
    line: 'One bulb is out. Guess which one. Good luck.',
    art: svg('#ffe3ea',
      ['stroke-width="14"', 'stroke="#3fa66a" stroke-width="6"'].map((s) =>
        `<path ${s} d="M44 160C10 90 90 20 140 60S130 170 80 140 60 50 110 50s70 80 20 100S30 130 50 80s110-20 100 30-90 50-90 10 70-50 80-10-20 60-50 70q-12 4-10 12"/>`).join('') +
      '<path fill="#6b6b80" d="M90 176h22v16H90z"/>' +
      [[44, 66, -50, '#e8405a'], [88, 42, -12, '#ffd84d'], [142, 52, 35, '#3f8ee8'], [166, 108, 95, '#ffd84d'], [146, 150, 130, '#6b6b80'], [40, 134, -110, '#3f8ee8'], [104, 106, 20, '#e8405a']].map(([x, y, a, c]) =>
        `<g transform="translate(${x} ${y})rotate(${a})"><path fill="${c}" d="M-9-6q-9-20 9-32 18 12 9 32z"/><path fill="#1b1b2f" d="M-7-4H7V4H-7z"/></g>`).join('') +
      '<path stroke="#fff" stroke-width="3" d="M158 158l4 6-5 3 6 6"/>'),
  },
  {
    id: 'fish', name: 'a singing wall fish', value: -75,
    line: 'Knows one song. Knows no off switch.',
    art: svg('#fff0cc',
      '<rect x="14" y="66" width="172" height="100" rx="46" fill="#8a5a34"/><rect x="26" y="78" width="148" height="76" rx="34" fill="#b9763f" stroke-width="4"/>' +
      '<path fill="#e59a2f" d="M136 112l44-32-8 36 10 34z"/><path fill="#e59a2f" d="M74 88q24-32 48-4zM86 142l18 20 8-24z"/>' +
      '<path fill="#57b894" d="M22 88q34-20 72-10 36 8 52 36-24 36-70 34-30-2-46-14l28-20z"/><path fill="#d8344f" d="M22 88l36 26-28 20q-8-24-8-46z"/>' +
      '<circle cx="66" cy="96" r="9" fill="#fff"/><circle cx="64" cy="96" r="2"/><path d="M84 96q10 16 0 34M104 100q8 12 0 24M120 106q5 8 0 14"/>' +
      '<g fill="#1b1b2f"><path fill="none" d="M34 52V22l26-6v30M130 48V20"/><circle cx="28" cy="53" r="6"/><circle cx="54" cy="47" r="6"/><circle cx="124" cy="49" r="6"/><path fill="none" d="M130 20q14 2 12 16"/></g>'),
  },
  {
    id: 'cactus', name: 'a cactus that needs hugs', value: -75,
    line: 'It loves you. It loves you so sharply.',
    art: svg('#ffe6d1',
      '<path fill="#4cb870" d="M76 150V56q2-32 24-32t24 32v94z"/>' +
      both('<path fill="#4cb870" d="M76 122H52q-26-2-28-28V72q2-12 12-12t12 12v18q0 8 8 8h20z"/>') +
      '<path stroke="none" fill="#4cb870" d="M72 101h56v18H72z"/>' +
      '<path stroke-width="4" d="M100 34v7M86 50l-3-5M114 50l3-5M88 130v7M112 130v7M36 74v6M164 74v6M34 98l5 4M166 98l-5 4M58 107v6M142 107v6"/>' +
      '<path d="M88 74v3M112 74v3M88 88q12 14 24 0"/><path stroke="none" fill="#ff8fb0" d="M80 82h9v7h-9zM111 82h9v7h-9z"/>' +
      '<path fill="#e0703a" d="M68 156h64l-8 34H76z"/><path fill="#e0703a" d="M60 142h80v16H60z"/><path fill="#e8405a" d="M156 46q-20-12-14-24 8-8 14 3 6-11 14-3 6 12-14 24z"/>'),
  },
  {
    id: 'sprouts', name: 'a bowl of cold sprouts', value: -100,
    line: 'Boiled in October. Still squeaks.',
    art: svg('#ffe9b8',
      '<g stroke="#7a9b3a"><path d="M62 40q-10-10 0-20t0-16M138 40q-10-10 0-20t0-16"/></g>' +
      [[100, 62], [58, 84], [142, 84], [100, 104]].map(([x, y]) =>
        `<g transform="translate(${x} ${y})"><circle r="29" fill="#7cc04b"/><path fill="#a9dc74" d="M-28 6Q-24-26 4-28 8 4-10 26-24 22-28 6z"/><path stroke-width="4" d="M-20 8Q-10-2-4-16M28 0Q14-8 6-22M22 16Q14 4 4 2"/></g>`).join('') +
      '<path fill="#3f8ee8" d="M18 112h164q-4 58-54 70H72q-50-12-54-70z"/><path stroke="#fff" d="M36 132q8 24 28 34"/>'),
  },
  {
    id: 'pickles', name: 'a jar of odd pickles', value: -100,
    line: 'One of them is not a pickle.',
    art: svg('#e6dcff',
      '<path fill="#d6f2b8" d="M54 52h92q16 10 16 28v84q0 22-22 22H60q-22 0-22-22V80q0-18 16-28z"/>' +
      '<g fill="#5b9e3a"><rect x="50" y="74" width="28" height="98" rx="14"/><rect x="122" y="70" width="28" height="98" rx="14"/><rect x="86" y="118" width="28" height="60" rx="14"/></g><path stroke-width="5" d="M62 94v1M68 118v1M60 142v1M134 92v1M140 118v1M132 144v1M98 160v1"/>' +
      '<circle cx="100" cy="92" r="23" fill="#fff"/><circle cx="104" cy="90" r="11" fill="#3f8ee8"/><circle cx="105" cy="90" r="3"/><path stroke="#e8405a" stroke-width="3" d="M80 96l8 2M86 106l5-5"/>' +
      '<rect x="46" y="24" width="108" height="28" rx="7" fill="#e8405a"/><path d="M68 32v12M90 32v12M112 32v12M134 32v12"/>'),
  },
  {
    id: 'cheese', name: 'a very old cheese', value: -125,
    line: 'It has its own weather.',
    art: svg('#e6dcff',
      '<g stroke="#5f9e3a" stroke-width="7"><path d="M52 66q-14-12 0-24t0-26M96 48q-12-10 0-20t0-18M142 46q-12-10 0-20t0-14"/></g>' +
      '<path fill="#ffe08a" d="M16 118L132 58q42 8 50 60z"/><path fill="#ffc44d" d="M16 118h166v56H16z"/>' +
      '<g fill="#e59a2f"><circle cx="54" cy="146" r="13"/><circle cx="104" cy="156" r="9"/><circle cx="146" cy="140" r="14"/><ellipse cx="126" cy="88" rx="16" ry="9"/><ellipse cx="82" cy="104" rx="11" ry="6"/></g>' +
      '<path fill="#7cc04b" d="M16 174v-22q12 0 14 12 10-2 12 10zM182 118v22q-12 2-14-10-12 0-14-12z"/>' +
      '<g stroke-width="4"><ellipse cx="172" cy="52" rx="8" ry="6" fill="#1b1b2f"/><path fill="#fff" d="M170 46q-12-14-16-2 4 8 16 2zM174 46q12-14 16-2-4 8-16 2z"/></g>'),
  },
  {
    id: 'plunger', name: 'a plunger with a past', value: -125,
    line: 'It has seen things. It cannot unsee them.',
    art: svg('#d9f2ff',
      '<path fill="#e0b070" d="M91 12h18v104H91z"/><path fill="#e8405a" d="M88 108h24q4 16 22 22 24 10 24 42H42q0-32 24-42 18-6 22-22z"/><path fill="#b3203c" d="M36 164h128v18H36z"/><path stroke="#ff9db0" d="M66 150q4-10 16-14"/>' +
      '<path fill="#ffc44d" d="M100 52L66 34v36zM100 52l34-18v36z"/><circle cx="100" cy="52" r="8" fill="#ffc44d"/>' +
      '<g fill="#6fc4ff" stroke-width="4"><path d="M34 106q-14 22 0 28 14-6 0-28zM166 100q-14 22 0 28 14-6 0-28zM150 72q-8 14 0 18 8-4 0-18z"/></g>'),
  },
  {
    id: 'doll', name: 'a doll that blinks back', value: -150,
    line: 'You put it in the attic. It is in the hall.',
    art: svg('#dfe0ee',
      '<path fill="#6b3fa0" d="M80 118h40l36 70H44z"/>' + both('<path fill="#fbe9dc" d="M78 126l-36 26 8 12 36-18z"/>') +
      '<path fill="#fff" d="M74 118q26 20 52 0l-4 18q-22 10-44 0z"/>' +
      both('<g fill="#e59a2f"><circle cx="50" cy="96" r="14"/><circle cx="44" cy="72" r="15"/><circle cx="54" cy="46" r="17"/></g>') +
      '<circle cx="100" cy="72" r="48" fill="#fbe9dc"/><path fill="#e59a2f" d="M52 66q0-46 48-46t48 46q-22-4-48-24-20 22-48 24z"/>' +
      '<circle cx="80" cy="78" r="13" fill="#fff"/><circle cx="80" cy="78" r="4" fill="#1b1b2f"/><circle cx="122" cy="78" r="13" fill="#fbe9dc"/><path d="M109 79h26M114 88l-2 4M122 91v4M130 88l2 4"/>' +
      '<path d="M88 102q12 8 24 0"/><path stroke-width="3" d="M64 92l8 6-2 8 8 6"/><path fill="#e8405a" d="M100 24L74 8v30zM100 24l26-16v30z"/>'),
  },
  {
    id: 'toothbrush', name: 'a used toothbrush', value: -150,
    line: 'The big question is: used on what?',
    art: svg('#ffe3ea',
      '<g transform="rotate(-24 100 110)"><path fill="#fff" d="M112 98L100 62l12 10 4-22 10 20 8-26 8 26 14-22v24l18-10-12 36z"/><path stroke-width="3" d="M122 96l-4-20M134 96V72M146 96l4-22"/>' +
      '<path fill="#8fc641" d="M108 98q-6-20 8-18 4-12 14-2 14-8 14 8 6 2 2 12z"/>' +
      '<path fill="#3fa9e0" d="M18 100h78q8 0 14-4h58q12 2 12 12t-12 12h-58q-6-2-14-2H18q-10-2-10-9t10-9z"/><path stroke="#fff" d="M24 109h50"/></g>' +
      '<path fill="#8fc641" d="M150 92q-10 22 2 26 12-6-2-26z" stroke-width="4"/><g stroke="#5f9e3a"><path d="M70 62q-12-10 0-20t0-18M100 40q-10-8 0-16"/></g>' +
      '<g stroke-width="4"><ellipse cx="52" cy="86" rx="8" ry="6" fill="#1b1b2f"/><path fill="#fff" d="M50 80q-12-14-16-2 4 8 16 2zM54 80q12-14 16-2-4 8-16 2z"/></g>'),
  },
  {
    id: 'raccoon', name: 'one furious raccoon', value: -175,
    line: 'It ate the gift. It is the gift now.',
    art: svg('#fff0cc',
      '<path stroke-width="32" d="M148 120q36-20 20-66"/><path stroke="#8d93a8" stroke-width="20" d="M148 120q36-20 20-66"/><path stroke="#1b1b2f" stroke-width="20" stroke-linecap="butt" stroke-dasharray="10 13" d="M148 120q36-20 20-66"/>' +
      both('<path fill="#8d93a8" d="M56 56L50 18l34 16z"/>') + '<path fill="#8d93a8" d="M100 28q52 0 56 58-18 40-56 42-38-2-56-42 4-58 56-58z"/>' +
      both('<path fill="#1b1b2f" d="M94 74q-18-14-42 4 0 22 18 24 18-4 24-28z"/><circle cx="76" cy="84" r="9" fill="#fff" stroke="none"/><circle cx="79" cy="85" r="1.5"/><path stroke="#fff" d="M60 58l24 10"/>') +
      '<path fill="#fff" d="M100 86q18 4 18 20-6 14-18 14t-18-14q0-16 18-20z"/><path fill="#1b1b2f" d="M93 90h14l-7 8z"/><path stroke-width="4" d="M88 110l6-5 6 5 6-5 6 5"/>' +
      '<path fill="#d9a866" d="M34 126h132v62H34z"/><path fill="#c08a4a" d="M34 126l-20 22 20 8zM166 126l20 22-20 8z"/><path fill="#e8405a" d="M92 126h16v62H92z"/>' +
      both('<path fill="#1b1b2f" d="M56 120h18v14q-9 8-18 0z"/>')),
  },
  {
    id: 'fruitcake', name: 'a fruitcake from 1987', value: -200,
    line: 'Two knives have tried. Two knives have failed.',
    art: svg('#dbe6c8',
      '<ellipse cx="100" cy="168" rx="88" ry="16" fill="#fff"/>' +
      '<path fill="#8a4f2a" d="M26 92h148v64q0 10-10 10H36q-10 0-10-10z"/>' +
      '<path fill="#fff3dc" d="M20 92q0-32 30-32h100q30 0 30 32 0 16-10 16t-12-12q-4 22-16 22t-14-22q-4 12-14 12t-14-12q-4 28-16 28T72 96q-4 14-14 14T46 96q-4 14-14 14T20 92z"/>' +
      '<g stroke-width="4"><path fill="#4cc27a" d="M42 126h14v12H42zM118 142h14v12h-14z"/><path fill="#ffc44d" d="M68 138h14v12H68zM146 122h14v12h-14z"/><circle cx="98" cy="142" r="8" fill="#e8405a"/><circle cx="50" cy="152" r="6" fill="#e8405a"/><circle cx="150" cy="150" r="6" fill="#e8405a"/></g>' +
      '<g fill="#e8405a"><circle cx="58" cy="54" r="11"/><circle cx="92" cy="54" r="11"/></g><path d="M58 43q2-14 12-16M92 43q2-14 12-16"/>' +
      '<path fill="#c9d3e6" d="M124 72l10-34q22-4 18-24l14 2q4 26-18 32l-8 26z"/><path fill="#4a4a78" d="M150 16l2-14h20l-2 16z"/>'),
  },
];

// Short nudges for the person pitching. Each works for any box, true or not.
export const PITCHES = [
  'Say what your neighbor paid for one.',
  'Name a famous person who wants it back.',
  'Explain why you are only giving it up because you love them.',
  'Describe the sound it makes at 3 in the morning.',
  'Say how it changed your life in one week.',
  'Give it a slogan. Sing the slogan.',
  'Say which room of their house it belongs in, and why.',
  'Tell them who cried when they opened it.',
  'Quote a five-star review. Invent the reviewer.',
  'Whisper it like a secret. Make everyone lean in.',
  'Sell it like a late-night TV ad. "But wait..."',
  'Say what it smells like. Be brave.',
  'Explain what happens if you get it wet.',
  'Tell them what Grandma said when she saw it.',
  'Warn them about the one tiny problem.',
  'Say why it is perfect for their exact personality.',
  'Describe the shop where you found it.',
  'Stare into their eyes and say "trust me" three ways.',
  'Say what the instructions forgot to mention.',
  'Tell them what the dog thinks of it.',
  'Pretend you have changed your mind about giving it away.',
  'Say what it will be worth in fifty years.',
  'Pitch it as if you are a very sad auctioneer.',
  'Name three things it can replace in their life.',
];

// Funny end-of-game notes, picked by how the player did.
export const NOTES = {
  liar: ['Fibs like a pro', 'On Santa’s other list', 'Sells snow to snowmen', 'Lies with a smile'],
  honest: ['Too honest', 'Truthful to a fault', 'Slightly dented halo', 'Cannot tell a lie'],
  fooled: ['Believes anything', 'Said yes again', 'Trusts everybody', 'Will take two'],
  sharp: ['Human lie detector', 'Hears every fib', 'Fooled by nobody', 'Knows what you did'],
  awful: ['No returns', 'Said "I love it"', 'Kept no receipt', 'Smiled bravely'],
  rich: ['Santa’s favorite', 'Needs a bigger tree', 'Not sharing', 'Best unwrapper'],
  plain: ['Came for the snacks', 'Best cocoa', 'Suspiciously quiet', 'Neatly wrapped'],
};
