// Every scale measures ONE thing, from very little to very much, so any spot between the ends means something.
// Test for a new one: can you say "a bit more" or "a bit less" of it? If not, it doesn't belong here.
// Both ends name the same thing in opposite amounts. No jokes that change the subject, and no word over 8 letters left or right (the signs are narrow).
// Each map crosses two scales that have nothing to do with each other, so the corners get silly.
// Kind only: nothing about looks, money, health or relationships.
const S = [ // left, right | bottom, top
  ['Up at 5 AM', 'Up at noon', 'Zero emoji in a text', 'Nothing but emoji'],
  ['House at 62 degrees', 'House at 78 degrees', 'Silent at the movies', 'Talks through the whole movie'],
  ['Drives 5 under', 'Drives 15 over', 'Reads no instructions', 'Reads every instruction'],
  ['0 unread emails', '40,000 unread emails', 'Opens a gift in 2 seconds', 'Opens a gift in 10 minutes'],
  ['Loses very calmly', 'Loses very loudly', 'Hot sauce on nothing', 'Hot sauce on everything'],
  ['Packs one bag', 'Packs ten bags', 'Never snacks', 'Snacks every hour'],
  ['Phone always at 100%', 'Phone always at 2%', 'Terrible poker face', 'Perfect poker face'],
  ['Shows up 1 hour early', 'Shows up 1 hour late', "Can't cook at all", 'Cooks like a chef'],
  ['Never cries at movies', 'Cries at every movie', "Can't sing at all", 'Sings like a star'],
  ['Asleep by 8 PM', 'Asleep by 3 AM', 'Sits all day', 'On their feet all day'],
  ['Texts back in 5 seconds', 'Texts back in 5 days', 'Lasts 1 hour in the woods', 'Lasts 1 year in the woods'],
  ['2 minute showers', '1 hour showers', 'Laughs at nothing', 'Laughs at everything'],
  ['Zero cups of coffee', 'Nine cups of coffee', 'Says 10 words a day', 'Says 10,000 words a day'],
  ['Always whispers', 'Always shouts', 'Folds no laundry', 'Folds every last sock'],
  ['Never dances', 'Always dancing', 'Zero sugar in a drink', 'Ten sugars in a drink'],
  ['Owns 2 pairs of shoes', 'Owns 200 pairs of shoes', 'Believes nothing they hear', 'Believes everything they hear'],
  ['Leaves a store with 1 thing', 'Leaves a store with 50 things', 'Nothing scares them', 'Everything scares them'],
  ['Dinner at 4 PM', 'Dinner at 10 PM', 'Never asks for help', 'Always asks for help'],
  ['Toast barely warm', 'Toast burnt black', 'Plans nothing', 'Plans every minute'],
  ['Zero house plants', '100 house plants', 'Always cold', 'Always hot'],
  ['Never hums', 'Hums all day long', 'Zero holiday lights', '10,000 holiday lights'],
  ['Eats one chip', 'Eats the whole bag', 'On their phone 5 minutes a day', 'On their phone 15 hours a day'],
  ['Eats only 5 foods', 'Eats any food', 'Keeps nothing', 'Keeps everything'],
  ['Never gets lost', 'Always gets lost', 'Shares none of their fries', 'Shares all of their fries'],
  ['Texts one word', 'Texts ten pages', 'Never brags', 'Always brags'],
  ['Hates a surprise', 'Loves a surprise', 'TV volume at 1', 'TV volume at 100'],
  ['Pets no dogs', 'Pets every dog', 'Done eating in 3 minutes', 'Done eating in 2 hours'],
  ['Zero photos a day', '400 photos a day', 'Every plant they own dies', 'Every plant they own thrives'],
  ['Decides in 1 second', 'Decides in 3 weeks', 'Remembers no names', 'Remembers every name'],
  ['Tidiest room here', 'Messiest room here', "Can't fix anything", 'Can fix anything'],
  ['Home every night', 'Out every night', "Doesn't care who wins", 'Has to win every game'],
  ['Wraps gifts badly', 'Wraps gifts like a pro', 'Never tells jokes', 'Never stops telling jokes'],
  ['Never naps', 'Naps three times a day', 'Hugs nobody', 'Hugs everybody'],
  ['In the pool in 1 second', 'In the pool in 1 hour', 'No patience at all', 'Endless patience'],
  ['Says bye in 2 seconds', 'Says bye for an hour', 'Never follows a recipe', 'Always follows a recipe'],
  ['Sleeps 4 hours', 'Sleeps 12 hours', 'Keeps no secrets', 'Keeps every secret'],
];
export const PAIRS = S.map(([l, r, b, t], i) => ({ id: 'sc' + String(i + 1).padStart(2, '0'), x: [l, r], y: [b, t] }));
