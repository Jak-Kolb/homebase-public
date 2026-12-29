// Foley Fiasco — cartoon sound pads, 60 family slapstick stories, and smart decoy picker.

export const PADS = [
  { id: 'tiptoe', label: 'Tiptoe', sub: 'sneak / scurry', burst: 'TIP-TOE!', color: '#38bdf8', badge: '1' },
  { id: 'creak', label: 'Creak', sub: 'door / floor', burst: 'CREEEEAK!', color: '#a78bfa', badge: '2' },
  { id: 'boing', label: 'Boing', sub: 'bounce / hop', burst: 'BOING!', color: '#f472b6', badge: '3' },
  { id: 'whistle', label: 'Whoosh', sub: 'zip / slip', burst: 'ZWOOOP!', color: '#facc15', badge: '4' },
  { id: 'crash', label: 'Crash', sub: 'drop / smash', burst: 'KA-CRASH!', color: '#fb7185', badge: '5' },
  { id: 'quack', label: 'Quack', sub: 'bird / honk', burst: 'QUACK!', color: '#fb923c', badge: '6' },
  { id: 'splash', label: 'Splash', sub: 'water / soup', burst: 'SPLASH!', color: '#22d3ee', badge: '7' },
  { id: 'organ', label: 'Spooky', sub: 'drama / gasp', burst: 'DUN-DUN!', color: '#818cf8', badge: '8' },
  { id: 'trombone', label: 'Womp', sub: 'fail / snore', burst: 'WOMP-WOMP!', color: '#4ade80', badge: '9' },
];

export const PAD_BY_ID = Object.fromEntries(PADS.map((p) => [p.id, p]));

export const STORIES = [
  // Kitchen & Snack Chaos
  {
    id: 'midnight-cookie-heist',
    title: 'Midnight Cookie Jar Heist',
    cue: 'Sneak into the kitchen, open the squeaky pantry, drop the jar, and sigh!',
    sounds: ['tiptoe', 'creak', 'crash', 'trombone'],
  },
  {
    id: 'runaway-soup-pot',
    title: "Grandpa's Runaway Soup Pot",
    cue: 'Slip on a stray pea, launch the soup sky-high, smash the lid, and droop.',
    sounds: ['whistle', 'splash', 'crash', 'trombone'],
  },
  {
    id: 'pancake-ceiling-flip',
    title: 'Pancake Stuck To The Ceiling',
    cue: 'Whip-flip a giant flapjack, gasp as it sticks, splat batter below, womp!',
    sounds: ['whistle', 'organ', 'splash', 'trombone'],
  },
  {
    id: 'fridge-mystery-leftovers',
    title: 'Haunted Fridge Mystery Leftovers',
    cue: 'Crack open the groaning fridge, gasp at fuzzy leftovers, knock the jars!',
    sounds: ['creak', 'organ', 'crash'],
  },
  {
    id: 'toaster-muffin-launch',
    title: 'Supercharged Toaster Muffin Launch',
    cue: 'Press the stiff toaster lever, sproing a muffin to the rafters, kaboom!',
    sounds: ['creak', 'boing', 'crash'],
  },
  {
    id: 'dish-soap-mountain',
    title: 'Squeaky Dish Soap Mountain',
    cue: 'Slosh too much soap, squeeze a hidden bath duck, slide across suds, flop!',
    sounds: ['splash', 'quack', 'whistle', 'trombone'],
  },

  // Pets & Backyard Critters
  {
    id: 'squirrel-trampoline-audition',
    title: 'Squirrel On The Backyard Trampoline',
    cue: 'Scurry onto the bounce mat, spring sky-high, zip over the fence, hit the pool!',
    sounds: ['tiptoe', 'boing', 'whistle', 'splash'],
  },
  {
    id: 'goose-picnic-bandit',
    title: 'Bossy Goose Steals A Sandwich',
    cue: 'Waddle behind the picnic blanket, honk furiously, zip off with lunch, sad sigh.',
    sounds: ['tiptoe', 'quack', 'whistle', 'trombone'],
  },
  {
    id: 'frog-in-rain-boots',
    title: 'Surprise Frog Inside Rain Boots',
    cue: 'Open the mudroom closet, freeze at a wiggle, hop straight out into a puddle!',
    sounds: ['creak', 'organ', 'boing', 'splash'],
  },
  {
    id: 'sleepy-hound-snore',
    title: 'Old Hound Snores Through Dinner',
    cue: 'Sneak past the dog bed, step on his squeaky toy—he just snores louder!',
    sounds: ['tiptoe', 'quack', 'trombone'],
  },
  {
    id: 'cat-vs-cucumber',
    title: 'Cat Discovers A Sneaky Cucumber',
    cue: 'Prowl toward the bowl, spot a sneaky green veggie, rocket straight up!',
    sounds: ['tiptoe', 'organ', 'boing'],
  },
  {
    id: 'hamster-ball-turbo',
    title: 'Turbo Hamster Escapes Its Ball',
    cue: 'Zoom down the hallway, bounce off the ottoman, topple blocks, bonk a toy duck!',
    sounds: ['whistle', 'boing', 'crash', 'quack'],
  },

  // Camping & Great Outdoors
  {
    id: 'tippy-canoe-ducks',
    title: 'Tippy Canoe Meets Angry Ducks',
    cue: 'Rock the wooden canoe, startle the duck squad, tip right in, soggy defeat.',
    sounds: ['creak', 'quack', 'splash', 'trombone'],
  },
  {
    id: 'popup-tent-rebellion',
    title: 'Pop-Up Tent Attacks The Camper',
    cue: 'Creep up to the coiled tent, sproing into the cooler, flatten it, groan.',
    sounds: ['tiptoe', 'boing', 'crash', 'trombone'],
  },
  {
    id: 'marshmallow-rocket-toss',
    title: 'Flaming Marshmallow Rocket Toss',
    cue: 'Whip the gooey stick, gasp as it flies, dunk it in the lake, startle a mallard!',
    sounds: ['whistle', 'organ', 'splash', 'quack'],
  },
  {
    id: 'raccoon-cooler-heist',
    title: 'Raccoon Opens The Camp Cooler',
    cue: 'Creep around the tent, pry the squeaky lid, splash in ice, dump the cans!',
    sounds: ['tiptoe', 'creak', 'splash', 'crash'],
  },
  {
    id: 'spooky-camp-goose',
    title: 'Spooky Camp Ghost Was A Goose',
    cue: "Sneak down the dark trail, push a creaky cabin door, gasp—it's a goose!",
    sounds: ['tiptoe', 'creak', 'organ', 'quack'],
  },
  {
    id: 'hammock-bush-launch',
    title: 'Hammock Launches Uncle Into Bushes',
    cue: 'Stretch the tired rope, snap-bounce upside down, plow through ferns, sigh.',
    sounds: ['creak', 'boing', 'crash', 'trombone'],
  },

  // Snow Days & Slippery Weather
  {
    id: 'wobbly-ice-skating',
    title: 'Wobbly First Lap Ice Skating',
    cue: 'Step gingerly onto the rink, zip sideways, bounce off the boards, pile-up!',
    sounds: ['tiptoe', 'whistle', 'boing', 'crash'],
  },
  {
    id: 'runaway-sled-snowman',
    title: 'Runaway Sled Demolishes Giant Snowman',
    cue: 'Zoom downhill too fast, gasp at a towering snowman, smash right through, womp!',
    sounds: ['whistle', 'organ', 'crash', 'trombone'],
  },
  {
    id: 'giant-puddle-trap',
    title: 'Giant Puddle Hides Deep Mud',
    cue: 'Leap joyfully at a tiny puddle, sink knee-deep, gasp at wet socks, groan.',
    sounds: ['boing', 'splash', 'organ', 'trombone'],
  },
  {
    id: 'windy-umbrella-parachute',
    title: 'Windy Umbrella Turns Into Parachute',
    cue: 'Pop open a stiff umbrella, zoom in a gust, dodge a goose, land in a pond!',
    sounds: ['creak', 'whistle', 'quack', 'splash'],
  },
  {
    id: 'icy-porch-steps',
    title: 'Porch Steps Turned Pure Ice',
    cue: 'Open the front door, test one careful toe, zip down five steps, drop the mail!',
    sounds: ['creak', 'tiptoe', 'whistle', 'crash'],
  },
  {
    id: 'turkey-snowman-nose',
    title: "Turkey Steals The Snowman's Nose",
    cue: 'Sneak up to the snowman, honk proudly at the carrot, then zoom away!',
    sounds: ['tiptoe', 'quack', 'whistle'],
  },

  // Bathtime, Pools & Water Mayhem
  {
    id: 'high-dive-belly-flop',
    title: 'High Diving Board Belly Flop',
    cue: 'Bounce dramatically on the board, soar like an eagle, pancake flat, ow-womp!',
    sounds: ['boing', 'whistle', 'splash', 'trombone'],
  },
  {
    id: 'garden-hose-revenge',
    title: 'Kinked Garden Hose Fights Back',
    cue: 'Crank the rusty spigot, peer in the nozzle, whip sideways, get soaked!',
    sounds: ['creak', 'organ', 'whistle', 'splash'],
  },
  {
    id: 'rubber-duck-avalanche',
    title: 'One Hundred Rubber Ducks Escape',
    cue: 'Bump the bathroom shelf, unleash a honking wave, bounce off tiles, splash!',
    sounds: ['creak', 'quack', 'boing', 'splash'],
  },
  {
    id: 'juggling-goldfish-bowl',
    title: 'Juggling The Goldfish Bowl',
    cue: 'Slip on a stray sock, launch the fishbowl, soak the rug, dramatic gasp!',
    sounds: ['whistle', 'splash', 'organ'],
  },
  {
    id: 'car-wash-open-window',
    title: 'Car Wash With Open Window',
    cue: 'Hear the jammed window groan, panic at the foam brushes, get drenched, womp!',
    sounds: ['creak', 'organ', 'splash', 'trombone'],
  },
  {
    id: 'cardboard-pool-shark',
    title: 'Cardboard Shark In Kiddie Pool',
    cue: 'Play spooky shark music, creep around the yard, cannonball in, squeeze a duck!',
    sounds: ['organ', 'tiptoe', 'splash', 'quack'],
  },

  // Silly Inventions & Garage Experiments
  {
    id: 'rocket-pogo-test',
    title: 'Homemade Rocket Pogo Stick Test',
    cue: 'Take one giant springy hop, zoom past the lawnmower, topple the paint cans!',
    sounds: ['boing', 'whistle', 'crash'],
  },
  {
    id: 'robot-vacuum-duck',
    title: 'Robot Vacuum Battles Bath Duck',
    cue: 'Watch it creep across the floor, chomp a squeaky duck, ram the sofa!',
    sounds: ['tiptoe', 'quack', 'crash'],
  },
  {
    id: 'science-fair-volcano',
    title: 'Science Fair Volcano Overachieves',
    cue: 'Pour the secret vinegar, erupt red foam everywhere, knock down the poster!',
    sounds: ['organ', 'splash', 'crash'],
  },
  {
    id: 'ejector-alarm-bed',
    title: 'Ejector Seat Alarm Clock Bed',
    cue: 'Snore right through the buzz, get sprung into the air, land in laundry!',
    sounds: ['trombone', 'boing', 'crash'],
  },
  {
    id: 'leaf-blower-skateboard',
    title: 'Leaf Blower Skateboard Hits Sprinklers',
    cue: 'Blast down the driveway, skid through lawn sprinklers, smash the mailbox!',
    sounds: ['whistle', 'splash', 'crash'],
  },
  {
    id: 'musical-doorbell-prank',
    title: "Dad's Musical Doorbell Invention",
    cue: 'Sneak to the porch to test it, trigger a giant honk, jump ten feet in shock!',
    sounds: ['tiptoe', 'quack', 'organ'],
  },

  // Haunted House & Spooky Goofs
  {
    id: 'attic-ghost-grandpa',
    title: 'Attic Ghost Is Just Grandpa',
    cue: 'Climb the groaning ladder, gasp at a floating sheet, hear Grandpa snore!',
    sounds: ['creak', 'organ', 'trombone'],
  },
  {
    id: 'basement-mop-monster',
    title: 'Basement Monster Was A Mop',
    cue: 'Creep down into the dark cellar, shriek at a shadow, knock over the bucket!',
    sounds: ['tiptoe', 'organ', 'crash'],
  },
  {
    id: 'haunted-rocking-chair',
    title: 'Rocking Chair Moves By Itself',
    cue: 'Hear the porch chair squeak alone, gasp dramatically—out springs a tabby cat!',
    sounds: ['creak', 'organ', 'boing'],
  },
  {
    id: 'toilet-paper-mummy',
    title: 'Toilet Paper Mummy Trips Hard',
    cue: 'Make spooky groans, shuffle blindly in paper, slip on a rug, bowl into pillows!',
    sounds: ['organ', 'tiptoe', 'whistle', 'crash'],
  },
  {
    id: 'cuckoo-clock-midnight',
    title: 'Cuckoo Clock Attacks At Midnight',
    cue: 'Wait for the eerie chime, watch the tiny door swing, honk, spring right out!',
    sounds: ['organ', 'creak', 'quack', 'boing'],
  },
  {
    id: 'pickle-jar-mystery',
    title: 'Mystery Noise Behind Pickle Jars',
    cue: 'Pull the rusty latch, creep past shelves, gasp at a rustle, drop the brine!',
    sounds: ['creak', 'tiptoe', 'organ', 'splash'],
  },

  // Awkward Errands & Shopping Silliness
  {
    id: 'rogue-shopping-cart',
    title: 'Rogue Cart Drifts Into Cereal',
    cue: 'Push a wheel that begs for oil, swerve out of control, topple a box pyramid!',
    sounds: ['creak', 'whistle', 'crash'],
  },
  {
    id: 'library-giant-sneeze',
    title: 'Quiet Library Meets Giant Sneeze',
    cue: 'Tiptoe past sleeping readers, honk a trumpet sneeze, drop six books, blush!',
    sounds: ['tiptoe', 'quack', 'crash', 'trombone'],
  },
  {
    id: 'revolving-door-trap',
    title: 'Trapped Forever In Revolving Door',
    cue: 'Spin round and round too fast, bounce off the glass, stagger out dizzy!',
    sounds: ['whistle', 'boing', 'trombone'],
  },
  {
    id: 'six-tier-cake-delivery',
    title: 'Delivering A Six-Tier Wedding Cake',
    cue: 'Carry the giant cake carefully, slip on confetti, smash all six tiers, womp!',
    sounds: ['tiptoe', 'whistle', 'crash', 'trombone'],
  },
  {
    id: 'overstuffed-washer-party',
    title: 'Overstuffed Washer Throws A Party',
    cue: 'Watch the washer hop across the room, burst soapy water, dump the basket!',
    sounds: ['boing', 'splash', 'crash'],
  },
  {
    id: 'hyper-barber-chair',
    title: 'Hyper Barber Chair Goes Wild',
    cue: 'Pump the squeaky pedal once too hard, rocket to the ceiling, spin wildly!',
    sounds: ['creak', 'boing', 'whistle'],
  },

  // Birthday Parties & Talent Shows
  {
    id: 'blindfolded-pinata-whiff',
    title: 'Blindfolded Piñata Swing Hits Dad',
    cue: 'Wind up with full confidence, whiff into the punch table, sad tuba exit!',
    sounds: ['whistle', 'crash', 'trombone'],
  },
  {
    id: 'water-balloon-juggler',
    title: 'Talent Show Water Balloon Juggler',
    cue: 'Toss three jiggly balloons, pop all three on your head, take a soggy bow!',
    sounds: ['boing', 'splash', 'trombone'],
  },
  {
    id: 'clown-shoes-tap-dance',
    title: 'Oversized Clown Shoes Tap Routine',
    cue: 'Honk with every giant step, trip into a cartwheel, flatten the music stand!',
    sounds: ['quack', 'boing', 'crash'],
  },
  {
    id: 'deflating-bouncy-castle',
    title: 'Bouncy Castle Slowly Deflates Mid-Jump',
    cue: 'Leap like a superhero, hear the plug pop out, sink softly in slow motion!',
    sounds: ['boing', 'organ', 'trombone'],
  },
  {
    id: 'magician-angry-duck',
    title: 'Magician Pulls Out Angry Duck',
    cue: 'Wave the wand with high drama, yank out a furious mallard, sprint offstage!',
    sounds: ['organ', 'quack', 'whistle'],
  },
  {
    id: 'musical-chairs-grandpa',
    title: 'Musical Chairs Grandpa Victory Dive',
    cue: 'Stalk the last chair slowly, zip in for the steal, miss completely, womp!',
    sounds: ['tiptoe', 'whistle', 'trombone'],
  },

  // Sleepy Relatives & Home Hijinks
  {
    id: 'sneaking-past-squeaks',
    title: 'Sneaking Upstairs Past Every Squeak',
    cue: 'Creep up step by step, hit the loudest board in history, freeze like a statue!',
    sounds: ['tiptoe', 'creak', 'organ'],
  },
  {
    id: 'recliner-slipper-launch',
    title: "Recliner Lever Launches Uncle's Slippers",
    cue: 'Pull the stiff footrest handle, fling both slippers sky-high, miss the catch!',
    sounds: ['creak', 'boing', 'trombone'],
  },
  {
    id: 'naptime-spoon-drop',
    title: 'Dropping A Spoon During Naptime',
    cue: 'Tiptoe like a ninja past the crib, drop one metal spoon—total defeat!',
    sounds: ['tiptoe', 'crash', 'trombone'],
  },
  {
    id: 'couch-fort-collapse',
    title: 'Grand Couch Cushion Fort Collapse',
    cue: 'Hear the broomstick roof groan, get buried under pillows, muffled sad groan.',
    sounds: ['creak', 'crash', 'trombone'],
  },
  {
    id: 'vintage-waterbed-leap',
    title: "Jumping On Aunt's Vintage Waterbed",
    cue: 'Take a running leap, zip across a giant mattress wave, slosh right off!',
    sounds: ['boing', 'whistle', 'splash'],
  },
  {
    id: 'duck-caller-alarm',
    title: 'Duck Caller Replaces Morning Alarm',
    cue: 'Snore peacefully, blast awake to a duck call, spring ten feet out of bed!',
    sounds: ['trombone', 'quack', 'boing'],
  },
];

function firstWordOf(title) {
  return String(title || '')
    .trim()
    .split(/\s+/)[0]
    .toLowerCase()
    .replace(/^[^a-z0-9]+|[^a-z0-9]+$/g, '');
}

function shuffleInPlace(list, rng) {
  for (let i = list.length - 1; i > 0; i -= 1) {
    const j = Math.floor(rng() * (i + 1));
    [list[i], list[j]] = [list[j], list[i]];
  }
  return list;
}

export function pickStoryChoices(target, allStories = STORIES, rng = Math.random) {
  const targetSounds = new Set(target.sounds);
  const candidates = allStories.filter((story) => story.id !== target.id);

  const smartPool = [];
  const zeroOverlapPool = [];
  const extraValidPool = [];

  for (const story of candidates) {
    const storySounds = new Set(story.sounds);
    let overlap = 0;
    for (const padId of targetSounds) {
      if (storySounds.has(padId)) overlap += 1;
    }
    const unionSize = targetSounds.size + storySounds.size - overlap;
    const jaccard = unionSize === 0 ? 0 : overlap / unionSize;
    const containsAllTarget = overlap === targetSounds.size;

    if (containsAllTarget || jaccard >= 0.75) {
      continue;
    }

    if (overlap === 1 || overlap === 2) {
      smartPool.push(story);
    } else if (overlap === 0) {
      zeroOverlapPool.push(story);
    } else {
      extraValidPool.push(story);
    }
  }

  shuffleInPlace(smartPool, rng);
  shuffleInPlace(zeroOverlapPool, rng);
  shuffleInPlace(extraValidPool, rng);

  const chosen = [];
  const chosenIds = new Set([target.id]);
  const usedFirstWords = new Set([firstWordOf(target.title)]);

  const pickFrom = (pool, maxCount, avoidDuplicateFirstWord) => {
    for (const story of pool) {
      if (chosen.length >= maxCount) break;
      if (chosenIds.has(story.id)) continue;
      const fw = firstWordOf(story.title);
      if (avoidDuplicateFirstWord && fw && usedFirstWords.has(fw)) continue;
      chosen.push(story);
      chosenIds.add(story.id);
      if (fw) usedFirstWords.add(fw);
    }
  };

  // Pick 3 tricky 1–2 sound decoys (at least 2 guaranteed) with distinct first words.
  pickFrom(smartPool, 3, true);
  if (chosen.length < 2) {
    pickFrom(smartPool, 2, false);
  }

  // Fill to 4 decoys using contrasting 0-overlap stories first, then remaining valid stories.
  pickFrom(zeroOverlapPool, 4, true);
  pickFrom(smartPool, 4, true);
  pickFrom(extraValidPool, 4, true);
  pickFrom(zeroOverlapPool, 4, false);
  pickFrom(smartPool, 4, false);
  pickFrom(extraValidPool, 4, false);

  // Fallback only if a very small custom story list was supplied.
  if (chosen.length < 4) {
    const fallback = shuffleInPlace(
      candidates.filter((story) => !chosenIds.has(story.id)),
      rng
    );
    pickFrom(fallback, 4, true);
    pickFrom(fallback, 4, false);
  }

  return shuffleInPlace([target, ...chosen.slice(0, 4)], rng);
}

export const AWARD_NOTES = [
  'Certified Cartoon Sound Wizard',
  'Could Foley a sneeze into a symphony',
  'Master of the Dramatic Dun-Dun',
  'Zero hesitation on the Quack button',
  'Living-room slapstick hall of famer',
  'Turns every creak into pure cinema',
  'Gold medal in imaginary pratfalls',
  'Officially banned from sneaking cookies',
  'Best comedic timing on the couch',
  'Leaves every duck in the room guessing',
];
