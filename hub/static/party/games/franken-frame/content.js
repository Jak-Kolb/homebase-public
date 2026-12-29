// Franken-Frame content: secret scenes and museum titles. Data only.
// Row: id, who, kind, doing, [head, middle, legs, side]
const ROWS = [
  // ---- animals ----
  ['trex-gift', 'a T-Rex', 'animal', 'wrapping a tiny gift', [
    'Huge dinosaur head, tongue out, tape stuck on its nose',
    'Big belly, two tiny arms that can\'t reach a tiny gift',
    'Giant dino legs and tail, wrapping paper stuck to one foot',
    'A mountain of ripped paper, scissors and a mile of ribbon']],
  ['penguin-lobster', 'a penguin', 'animal', 'serving an angry lobster', [
    'Penguin face, orange beak, bow tie, a claw pinching the beak',
    'White belly, flipper holding a tray with a lobster on it',
    'Flat orange webbed feet slipping on butter, a dropped fork',
    'A fancy dinner table and a very scared customer']],
  ['giraffe-scarves', 'a giraffe', 'animal', 'trying on nine scarves', [
    'Giraffe face, two little horns, and a very long neck',
    'Even more neck! Wrap it in as many scarves as you can',
    'Four long spotty legs, scarf ends dragging on the floor',
    'A tall mirror and a coat rack buried in stripy scarves']],
  ['cat-cups', 'a cat', 'animal', 'knocking cups off a table', [
    'Smug cat face, whiskers, not one bit sorry',
    'One long paw pushing a cup off the edge of a table',
    'Cat paws and curly tail standing in broken cups',
    'Three cups falling through the air, one still full']],
  ['flamingo-pancakes', 'a flamingo', 'animal', 'balancing a stack of pancakes', [
    'Flamingo head on a bendy neck, very worried eyes',
    'Fluffy bird body, one wing holding up 10 wobbly pancakes',
    'ONE super skinny leg, the other tucked up, syrup puddle',
    'A leaning tower of pancakes with butter sliding off']],
  ['octopus-dishes', 'an octopus', 'animal', 'washing the dishes', [
    'Big round octopus head with a soap bubble on top',
    'Lots of wavy arms, each holding a plate, cup or sponge',
    'More curly tentacles with suckers, standing in soapy water',
    'A sink overflowing with bubbles and a tower of dirty plates']],
  ['cow-trampoline', 'a cow', 'animal', 'jumping on a trampoline', [
    'Cow face, horns, ears flying up, mouth wide open',
    'Spotty cow body in mid-air, bell flying, arms out',
    'Hooves and udder high above a bouncy trampoline',
    'A cloud, a surprised bird, and arrows going up and down']],
  ['chicken-bumper-car', 'a chicken', 'animal', 'driving a bumper car', [
    'Chicken head, red comb, crash helmet, screaming beak',
    'Feathery wings gripping a steering wheel very tightly',
    'Skinny chicken feet on pedals in a round car, one egg',
    'Another bumper car, a big CRASH star and flying feathers']],
  ['hippo-ballet', 'a hippo', 'animal', 'dancing ballet', [
    'Enormous hippo face, tiny ears, a tiny sparkly crown',
    'Very round body in a tutu, arms in a graceful circle',
    'Chunky hippo legs on tiptoe in ribbon shoes, floor cracking',
    'A stage curtain, a spotlight and roses being thrown']],
  ['sloth-race', 'a sloth', 'animal', 'winning a race', [
    'Sleepy sloth face, half-shut eyes, headband, slow smile',
    'Long hairy arms up, a ribbon across the chest, gold medal',
    'Short furry legs with long claws crossing a finish line',
    'A finish flag, a gold cup, and a snail in second place']],
  ['reindeer-ticket', 'a reindeer', 'animal', 'getting a speeding ticket', [
    'Reindeer face, big antlers, very guilty smile',
    'Furry body with jingle bells, hoof taking a paper ticket',
    'Four hooves on a road with smoking skid marks',
    'A police car with flashing lights and a turtle speeding by']],
  ['hedgehog-balloons', 'a hedgehog', 'animal', 'popping all the balloons', [
    'Tiny pointy nose, spikes for hair, and a big "oops" face',
    'Round spiky body with popped balloons stuck all over it',
    'Tiny feet tiptoeing through balloon scraps and strings',
    'Party balloons, one going POP! and a sad party hat']],
  ['crocodile-teeth', 'a crocodile', 'animal', 'brushing its teeth', [
    'Very long snout with way too many teeth and lots of foam',
    'Bumpy green body, short arm holding a huge toothbrush',
    'Stubby claws and a long bumpy tail on a bath mat',
    'A bathroom mirror, a giant toothpaste tube, foam everywhere']],
  ['elephant-lamp', 'an elephant', 'animal', 'hiding behind a floor lamp', [
    'A lampshade on top, with big ears and a trunk sticking out',
    'A super skinny lamp pole with a HUGE belly behind it',
    'A lamp base between four giant round feet, trying to tiptoe',
    'Someone with a flashlight asking "Hello?" and a sofa']],
  ['polar-bear-sauna', 'a polar bear', 'animal', 'sweating in a sauna', [
    'White bear face, tongue out, towel on head, sweat drops',
    'Big fluffy tummy wrapped in a towel, waving a little fan',
    'Furry bear paws in flip-flops in a puddle of sweat',
    'Hot steaming rocks and a thermometer bursting at the top']],
  ['hamster-weights', 'a hamster', 'animal', 'lifting weights', [
    'Hamster face, cheeks stuffed full, sweatband, gritted teeth',
    'Tiny body with GIANT muscles holding up a heavy barbell',
    'Two teeny shaking hamster feet on a cracked gym floor',
    'A gym poster, a dumbbell, and a hamster wheel']],
  ['goat-umbrella', 'a goat', 'animal', 'eating an umbrella', [
    'Goat face, beard, horns, umbrella handle out of its mouth',
    'Shaggy body with an umbrella-shaped bulge in the belly',
    'Knobby goat legs and hooves, chewed umbrella bits, puddles',
    'Rain pouring on a soaked person holding only a handle']],
  ['snail-pizza', 'a snail', 'animal', 'delivering a pizza', [
    'Two long eye stalks with a tiny delivery cap on top',
    'A swirly shell with a pizza box strapped onto it',
    'One long slimy foot, a slime trail with pizza slices in it',
    'A front door, a very hungry person with a very long beard']],
  ['pig-sled', 'a pig', 'animal', 'sledding down a hill', [
    'Pig snout, floppy ears, wool hat blown back, WHEEE!',
    'Round pink body, arms up, scarf flying straight out',
    'Little trotters and curly tail on a sled on a steep hill',
    'Snowy trees, flying snow, a rabbit jumping out of the way']],
  ['raccoon-lights', 'a raccoon', 'animal', 'getting tangled in string lights', [
    'Raccoon face, black eye mask, a glowing bulb in its mouth',
    'Furry body wrapped up in a knot of colorful light bulbs',
    'Stripy tail, little paws tied together with a light cord',
    'A plug, sparks, and a house with half its lights missing']],

  // ---- people ----
  ['grandma-snowball', 'a grandma', 'person', 'winning a snowball fight', [
    'Grandma face, hair bun, glasses, snow on her nose, evil grin',
    'Cozy cardigan, one arm throwing a giant snowball',
    'Knitted stockings and slippers in snow, a pile of snowballs',
    'A snow fort with a white flag and kids covered in snow']],
  ['pirate-duck', 'a pirate', 'person', 'digging up a rubber duck', [
    'Eye patch, big beard, pirate hat, amazed happy face',
    'Striped shirt, hook hand hugging a rubber duck, shovel',
    'One wooden leg, one boot, standing in a deep sandy hole',
    'A treasure map with a big X and a chest full of ducks']],
  ['chef-meatball', 'a chef', 'person', 'chasing a runaway meatball', [
    'Tall puffy chef hat, curly mustache, shouting face',
    'White apron with sauce on it, arm swinging a big fork',
    'Running legs in checkered pants, a meatball rolling ahead',
    'A meatball with little legs escaping, a trail of sauce']],
  ['knight-slide', 'a knight', 'person', 'going down a water slide', [
    'Metal helmet with a feather, water squirting out of it',
    'Shiny armor inside a swim ring, both arms up',
    'Metal boots pointing up on a curvy slide, big splash',
    'A twisty water slide, a pool, and a sword floating by']],
  ['astronaut-rock', 'an astronaut', 'person', 'walking a pet rock on a leash', [
    'Big round space helmet with a proud smile inside',
    'Puffy space suit, one hand holding a leash that goes down',
    'Moon boots on moon craters, a leash tied to a small rock',
    'A rock with a bow and googly eyes, planet Earth above']],
  ['baby-speech', 'a baby', 'person', 'giving a business speech', [
    'Baby face, one curl of hair, pacifier, very serious look',
    'Suit jacket and tie, tiny hand pointing at a chart',
    'A diaper, chubby bare legs and a briefcase on the floor',
    'A big chart with a line going up, and people clapping']],
  ['king-toilet', 'a king', 'person', 'unclogging a toilet', [
    'Big gold crown, curly beard, holding his breath',
    'Fancy royal robe, both hands pushing a toilet plunger',
    'Royal stockings and buckle shoes in water, by a toilet',
    'A golden toilet overflowing and a guard holding his nose']],
  ['mail-goose', 'a mail carrier', 'person', 'running away from a goose', [
    'Cap with an envelope on it, screaming face, sweat flying',
    'Shoulder bag with letters flying out, arms waving',
    'Shorts, fast running legs, a goose biting one sock',
    'One very angry goose, a mailbox, letters everywhere']],
  ['opera-windows', 'an opera singer', 'person', 'breaking all the windows', [
    'Mouth open HUGE, tall fancy hair, music notes, eyes shut',
    'Sparkly gown, hand on heart, other arm up, glass flying',
    'Long gown, fancy shoes standing in piles of broken glass',
    'A house with cracked windows, a dog covering its ears']],
  ['cowboy-ostrich', 'a cowboy', 'person', 'riding a grumpy ostrich', [
    'Giant cowboy hat, mustache, bandana, yelling with joy',
    'Vest with a star, one arm swinging a rope, feathers flying',
    'Boots with spurs on a fluffy bird with two long skinny legs',
    'A long bird neck with a very grumpy face and a saddle']],
  ['lumberjack-knit', 'a lumberjack', 'person', 'knitting a giant sweater', [
    'Huge bushy beard, wool cap, tongue out, concentrating',
    'Checkered shirt, big hands with needles, half a sweater',
    'Work boots on a tree stump, a ball of yarn, an axe',
    'A giant sweater with three sleeves hanging on a tree']],
  ['magician-noodles', 'a magician', 'person', 'pulling noodles out of a hat', [
    'Pointy mustache, bow tie, one noodle on the head, TA-DA!',
    'Black cape, hands pulling endless noodles from a top hat',
    'Shiny shoes and a magic wand, buried in noodles',
    'A curtain, a rabbit with a fork, and a noodle mountain']],
  ['firefighter-flower', 'a firefighter', 'person', 'watering one small flower', [
    'Red fire helmet with a badge, sweet gentle smile',
    'Big coat with stripes, arms around a gigantic water hose',
    'Rubber boots in a flood, one tiny flower between them',
    'A fire truck, a giant splash and one very wet daisy']],
  ['diver-soup', 'a scuba diver', 'person', 'swimming in a bowl of soup', [
    'Diving mask, snorkel, a noodle hanging on one ear',
    'Air tank, arms swimming past peas and carrot slices',
    'Big rubber flippers kicking at the bottom of a soup bowl',
    'A giant spoon coming down and steam from a huge bowl']],
  ['climber-potatoes', 'a mountain climber', 'person', 'climbing a hill of mashed potatoes', [
    'Climbing helmet with a lamp, rope on one ear, gravy beard',
    'Rope around the waist, arms stuck elbow-deep in potatoes',
    'Spiky boots sinking into mashed potatoes, gravy river',
    'A potato mountain with a flag on top and a giant fork']],
  ['bride-touchdown', 'a bride', 'person', 'scoring a touchdown', [
    'Long veil, flowers in hair, black stripes under the eyes',
    'White wedding dress, football tucked under one arm',
    'Puffy dress, muddy football shoes, jumping over a line',
    'Goal posts, a cheering crowd and a groom covered in mud']],
  ['detective-crumbs', 'a sneaky spy', 'person', 'following cookie crumbs', [
    'Big hat pulled low, dark glasses and a fake mustache',
    'Long coat, one hand picking up a crumb with tweezers',
    'Sneaky tiptoeing shoes on a long trail of cookie crumbs',
    'An empty cookie plate, spilled milk and a guilty dog']],
  ['viking-bathtub', 'a Viking', 'person', 'paddling a bathtub', [
    'Helmet with two horns, braided beard, brave battle yell',
    'Fur vest, big arms rowing with a long-handled spoon',
    'Hairy legs out of a bathtub with clawed feet, on the sea',
    'Big waves, a sail made from a towel, a confused fish']],
  ['ninja-watermelon', 'a ninja', 'person', 'karate-chopping a watermelon', [
    'All-black mask, only two angry eyes, a seed on the nose',
    'Black suit and belt, flat hand smashing a watermelon',
    'One leg in a high kick, melon juice and seeds on the floor',
    'Watermelon halves flying and one very nervous pineapple']],
  ['skier-stairs', 'a skier', 'person', 'skiing down the stairs', [
    'Ski goggles, pom-pom hat, wind-blown cheeks, AAAH!',
    'Puffy jacket, a ski pole in each hand, laundry on one arm',
    'Two long skis bumping down a carpeted staircase',
    'Stair railing, crooked family photos, mom looking shocked']],
  ['goalie-gingerbread', 'a hockey goalie', 'person', 'building a gingerbread house', [
    'Goalie mask with a cage, frosting on it, missing tooth',
    'HUGE gloves holding one teeny gumdrop and a frosting bag',
    'Giant leg pads and ice skates, candy all over the ice',
    'A crooked cookie house with a caved-in frosting roof']],
  ['dad-block', 'a dad in pajamas', 'person', 'stepping on a toy block', [
    'Messy bed hair, stubble, silent scream, one tear',
    'Pajama top with ducks, spilling coffee, grabbing one foot',
    'Hopping on one bare foot, toy block stuck to the other',
    'Toy blocks everywhere, the moon in the window']],

  // ---- creatures ----
  ['dragon-candles', 'a dragon', 'creature', 'blowing out birthday candles', [
    'Dragon head, horns, party hat, fire coming from its mouth',
    'Scaly body, small wings, a burnt cake held in both claws',
    'Dragon claws and spiky tail, melted candles on the floor',
    'A birthday cake totally on fire and guests with no eyebrows']],
  ['unicorn-wreath', 'a unicorn', 'creature', 'getting stuck in a wreath', [
    'Horse face, a long horn with a red bow stuck on its tip',
    'Horse tummy squeezed in a leafy green ring with berries',
    'Four kicking hooves, sparkly tail, leaves falling off',
    'A front door with a unicorn-shaped hole and jingle bells']],
  ['mermaid-shoes', 'a mermaid', 'creature', 'shopping for shoes', [
    'Long wavy hair, starfish clip, confused face',
    'Seashell top, holding up one high heel and one rain boot',
    'A big fish tail squeezed into one tiny sneaker',
    'Shelves of shoe boxes and a shop helper scratching his head']],
  ['yeti-angel', 'a yeti', 'creature', 'making snow angels', [
    'Shaggy white fur, blue face, icicle beard, dreamy smile',
    'Hairy body, long arms sweeping big wing shapes in snow',
    'Enormous hairy feet with fat toes, legs swishing the snow',
    'A row of angel shapes in the snow, each one bigger']],
  ['robot-proposal', 'a robot', 'creature', 'proposing to a vending machine', [
    'Square metal head, antenna, heart-shaped eyes, oil tear',
    'Box body with buttons, metal claw holding up a shiny ring',
    'One metal knee on the floor, one wheel foot, rose petals',
    'A snack machine, blushing, with hearts all around it']],
  ['ghost-clothesline', 'a ghost', 'creature', 'hanging on a clothesline', [
    'White sheet with two eye holes, clothespins on both ears',
    'Floppy sheet arms pinned to a rope next to big underpants',
    'A wavy sheet bottom, NO feet, water dripping, a basket',
    'A rope with socks and huge underpants blowing in the wind']],
  ['vampire-sunscreen', 'a vampire', 'creature', 'putting on too much sunscreen', [
    'Slicked black hair, two fangs, face covered in white goo',
    'Black cape, one hand squeezing a giant bottle of lotion',
    'Bare bony legs in swim shorts and flip-flops, lotion puddle',
    'A blazing sun, a beach umbrella and a coffin beach chair']],
  ['elf-stocking', 'an elf', 'creature', 'sleeping in a giant stocking', [
    'Pointy ears, pointy hat with a bell, snoring: ZZZ',
    'Stocking pulled up like a blanket, hugging a candy cane',
    'The toe of a huge sock, one curly shoe through a hole',
    'A fireplace, a teddy bear and a tiny alarm clock']],
  ['alien-lawn', 'an alien', 'creature', 'mowing the lawn', [
    'Green head, three eyes, antennas, a straw sun hat',
    'Skinny body, four arms pushing a lawn mower',
    'Six wiggly toes in sandals, flying grass, a mower wheel',
    'A flying saucer parked on the grass by swirly cut circles']],
  ['witch-vacuum', 'a witch', 'creature', 'riding a vacuum cleaner', [
    'Pointy black hat, long nose with a wart, pilot goggles',
    'Black dress, both hands holding on to a vacuum hose',
    'Striped socks and pointy boots, a flying vacuum, long cord',
    'The moon, a broom crying, and a cat stuck in the hose']],
  ['cyclops-chart', 'a cyclops', 'creature', 'reading an eye chart', [
    'ONE gigantic eye in the middle, squinting, one tooth',
    'Hairy chest, one hand with an eye patch, one arm pointing',
    'Big bare giant feet toes right up to a line on the floor',
    'A wall chart of shapes, big to tiny, and a tiny eye doctor']],
  ['centaur-bicycle', 'a centaur', 'creature', 'riding a bicycle', [
    'Man with long flowing hair, a tiny bike helmet, worried',
    'Bare human chest on top of a horse, hands on handlebars',
    'FOUR horse legs and a tail, all fighting for two pedals',
    'A bike with a bent wheel, a bell and a carrot in the basket']],
  ['mummy-treadmill', 'a mummy', 'creature', 'jogging on a treadmill', [
    'Head wrapped in bandages, two eyes, headband, sweat',
    'Bandaged body coming undone, arms swinging, water bottle',
    'Bandage legs running on a treadmill, wraps caught in it',
    'A pyramid, a gym mirror and a long pile of bandages']],
  ['troll-pedicure', 'a bridge troll', 'creature', 'getting a pedicure', [
    'Lumpy green face, moss hair, cucumber slices on the eyes',
    'Lumpy belly in a fluffy robe, leaning back, very relaxed',
    'GIGANTIC hairy feet, long toenails, half painted pink',
    'A worker with a clothespin on the nose, a saw, nail polish']],
  ['genie-teapot', 'a genie', 'creature', 'squeezing out of a teapot', [
    'Swirly hair with a jewel, pointy beard, cheeks puffed out',
    'Crossed strong arms with gold bracelets, tight squeeze',
    'NO legs, just a swirl of smoke from a teapot spout',
    'A shocked old lady holding a teacup and three cookies']],
  ['lake-monster-selfie', 'a lake monster', 'creature', 'taking a selfie', [
    'Long neck, tiny head, duck lips, one eye winking',
    'Humps in the water, a flipper holding up a phone',
    'A long scaly tail under water, fish making silly poses',
    'A phone with a blurry photo and a fisherman fainting']],
  ['threedog-carols', 'a three-headed dog', 'creature', 'singing Christmas carols', [
    'THREE dog heads howling, each with a different winter hat',
    'One dog body in a big scarf, paws holding a song book',
    'Four dog legs and a wagging tail in snow, music notes',
    'A front door, a person covering both ears, music notes']],
  ['werewolf-hair', 'a werewolf', 'creature', 'getting a fancy haircut', [
    'Wolf snout, pointy ears, hair curlers and a pink bow',
    'Barber cape, hairy arms, claws holding a magazine',
    'Ripped pants, hairy wolf feet, a giant pile of cut hair',
    'A barber with scissors, a mirror and a full moon']],
  ['fairy-piano', 'a fairy', 'creature', 'carrying a piano', [
    'Flower crown, sparkles, red face, veins popping out',
    'Little wings flapping hard, both arms under a huge piano',
    'Teeny shoes hovering above the floor, piano keys falling',
    'A very long staircase and a piano player still on the bench']],
  ['skeleton-cocoa', 'a skeleton', 'creature', 'drinking hot chocolate', [
    'Smiling skull, wool hat, whipped cream mustache',
    'Ribs with hot chocolate pouring through, hand on a mug',
    'Bony legs in fuzzy slippers in a puddle of hot chocolate',
    'A giant steaming mug, marshmallows and a mop']],

  // ---- things ----
  ['snowman-nose', 'a snowman', 'thing', 'eating its own nose', [
    'Snowball head, coal eyes, a carrot with a big bite in it',
    'Round snow belly, stick hands with a fork and half a carrot',
    'A big snowball bottom with carrot crumbs and a napkin',
    'A rabbit, shocked, and a plate with three spare carrots']],
  ['gingerbread-milk', 'a gingerbread cookie', 'thing', 'diving into a glass of milk', [
    'Round cookie face, icing smile, swim goggles, a bite gone',
    'Flat cookie body, gumdrop buttons, arms ready to dive',
    'Flat cookie feet with icing on a high diving board',
    'A giant glass of milk with a splash and a ladder']],
  ['tree-hula', 'a Christmas tree', 'thing', 'hula-hooping', [
    'Pointy green tree top, a crooked star, a dizzy face',
    'Wide green branches, two hula hoops, ornaments flying off',
    'A tree trunk with dancing feet, needles all over the floor',
    'A hula hoop rolling away and a cat dodging ornaments']],
  ['toaster-basketball', 'a toaster', 'thing', 'playing basketball', [
    'A silver box face, two slots on top, toast popping out',
    'Lever on one side, long arms, basketball on one finger',
    'Skinny legs in huge sneakers, a plug dragging behind',
    'A basketball hoop with a piece of toast going in']],
  ['banana-splits', 'a banana', 'thing', 'doing the splits', [
    'Yellow pointy top with a stem, big regret on its face',
    'Curved body, half peeled, arms out saying TA-DA!',
    'Legs stretched flat left and right, a big RIP! sound',
    'Three judges: two very happy, one very grumpy']],
  ['cactus-hugs', 'a cactus', 'thing', 'giving free hugs', [
    'Green prickly head, a flower on top, big hopeful smile',
    'Spiky body, arms open wide, a heart drawn on the chest',
    'A clay flower pot with two little feet, dropped bandages',
    'A crowd of people running away, one brave porcupine']],
  ['hotdog-tuba', 'a hot dog', 'thing', 'playing the tuba', [
    'Sausage head, mustard hair, cheeks blown up like balloons',
    'A bun like a jacket, arms wrapped around a giant tuba',
    'Sausage end out of a bun, marching boots, ketchup drips',
    'Giant music notes and an audience blown off its chairs']],
  ['taco-coaster', 'a taco', 'thing', 'riding a roller coaster', [
    'Crunchy shell top, lettuce hair flying, terrified eyes',
    'Folded taco shell, arms up, tomatoes and cheese flying',
    'Tiny legs in a roller coaster car, wheels on a track',
    'A giant loop and people below covered in salsa']],
  ['globe-bull', 'a snow globe', 'thing', 'riding a mechanical bull', [
    'Glass dome, a tiny house and wild snow inside, dizzy eyes',
    'One arm waving a cowboy hat, one holding a rope',
    'A round wooden base with boots, on a bucking robot bull',
    'A crowd in cowboy hats and a big pile of hay']],
  ['nutcracker-gum', 'a nutcracker', 'thing', 'blowing a giant gum bubble', [
    'Tall soldier hat, square wooden jaw, a HUGE pink bubble',
    'Red coat, gold buttons, stiff arms holding gum packs',
    'Stiff wooden legs in boots, lifting off, gum on one heel',
    'A gumball machine, POP! and a squirrel stuck in gum']],
  ['candycane-dog', 'a candy cane', 'thing', 'getting licked by a dog', [
    'A striped hook for a head, eyes squeezed shut, "EWWW!"',
    'Thin striped body, little arms pushing a big wet tongue away',
    'One striped pole leg in a drool puddle, dog paws next to it',
    'A huge happy dog with a very long tongue']],
  ['burger-wrestling', 'a hamburger', 'thing', 'arm-wrestling a pickle', [
    'Round bun top with seeds, angry eyebrows, gritted teeth',
    'Lettuce, cheese and meat layers, one HUGE arm, a green hand',
    'Bottom bun in sneakers under a wobbly table, sauce drips',
    'A pickle with big muscles and a cheering french fry']],
  ['washer-disco', 'a washing machine', 'thing', 'disco dancing', [
    'White box top with knobs, sunglasses and a giant curly wig',
    'A round window with spinning socks, one arm pointing up',
    'Square bottom, shiny platform shoes, bubbles, light-up floor',
    'A disco ball, colored lights and socks dancing in pairs']],
  ['egg-tightrope', 'an egg', 'thing', 'walking a tightrope', [
    'Smooth round top with a crack in it, terrified face',
    'Round white body, wobbly arms holding a very long pole',
    'Tiny shaking feet on a thin rope, way up high',
    'A frying pan waiting far below, next to some bacon']],
  ['armchair-man', 'an armchair', 'thing', 'sitting on a man', [
    'A cushioned chair back with a sleepy, happy face',
    'Puffy armrests holding a newspaper and a cup of tea',
    'Four wooden chair legs on a man lying flat, kicking',
    'A floor lamp, a TV, and a dog that can\'t believe it']],
  ['cupcake-boxing', 'a cupcake', 'thing', 'boxing against a fork', [
    'Swirly frosting hair, a cherry on top, one black eye',
    'Cupcake body, two red boxing gloves up, sprinkles flying',
    'Pleated paper cup as shorts, bouncy boxing shoes',
    'An angry fork in boxing gloves, ring ropes, a bell']],
  ['pineapple-limbo', 'a pineapple', 'thing', 'doing the limbo', [
    'Spiky leaf hair, sunglasses, head tipped way back',
    'Crisscross body bending backward under a low stick',
    'Bent knees, bare feet in sand, leaf bits left behind',
    'Two coconuts holding a stick, a drum and a palm tree']],
  ['turkey-window', 'a roast turkey', 'thing', 'climbing out a window', [
    'Golden roast top, steam, a parsley hat, sneaky eyes',
    'Golden round roast with little wings, gripping a bedsheet',
    'Two drumsticks with paper frills dangling out a window',
    'An open window, a knotted sheet, a family with empty plates']],
  ['clock-bus', 'an alarm clock', 'thing', 'chasing a bus', [
    'Two bells on top, a round clock face, panicking',
    'Clock hands, arms waving a briefcase, toast in one hand',
    'Two little metal legs running fast, one shoe missing',
    'The back of a bus driving off, passengers waving bye-bye']],
  ['ornament-bungee', 'a Christmas ornament', 'thing', 'bungee jumping', [
    'A shiny ball with a metal hook on top, upside-down scream',
    'Round glittery body, arms flapping, stretchy cord around it',
    'Little feet tied to a long bouncy cord, a branch far above',
    'A tall bridge, a long cord and a pillow on the ground']],
];

export const SCENES = ROWS.map(([id, who, kind, doing, [head, middle, legs, side]]) => (
  { id, who, kind, doing, parts: { head, middle, legs, side } }));

export const TITLES = [
  'Sadness With Ham',
  'My Uncle, Mid-Sneeze',
  'Still Life With Regret',
  'The Tuesday Incident',
  'Portrait of a Bad Idea',
  'Oops, in Four Colors',
  'Hope, but Lumpy',
  'Nobody Told Kevin',
  'The Last Good Sock',
  'Elbows of Destiny',
  'It Was Like That Already',
  'Before the Lawsuit',
  'Whispers of Gravy',
  'Dignity, Leaving',
  'What the Neighbors Saw',
  'Moonlight on a Knee',
  'The Dentist Weeps',
  'Too Many Knees',
  'Grandpa\'s Secret Hobby',
  'Untitled (Please Help)',
  'Joy Has No Neck',
  'A Fine Day for Screaming',
  'The Nap That Changed Everything',
  'Mother\'s Least Favorite',
  'Beauty, Slightly Damp',
  'Found Behind the Fridge',
  'The Wobble Within',
  'Man\'s Search for Pants',
  'Self-Portrait, Dropped Once',
  'Confidence Without Reason',
  'The Accountant\'s Dream',
  'Lunch Remembers You',
  'Early Work (Age 46)',
  'Romance Near a Sandwich',
  'We Do Not Discuss Ohio',
  'Triumph of the Left Foot',
  'The Smell of Success',
  'A Warning to Others',
  'Majesty on a Budget',
  'Why We Moved',
  'The Doctor Said It\'s Normal',
  'Elegance, Briefly',
  'My Aunt\'s Revenge',
  'Soup of the Soul',
  'Three Beans in a Storm',
  'The Refund Was Denied',
  'Anatomy: A Guess',
  'Silence of the Yams',
  'The Batteries Were Not Included',
  'Love in the Time of Mustard',
  'Returned by Three Museums',
  'Awkward at Sunset',
  'The Committee Approved This',
  'Girl With a Pearl Onion',
  'A Feeling, but With Legs',
  'Please Stop Licking the Art',
  'Winner of Zero Awards',
  'Worth Eleven Dollars',
  'The Family Resemblance',
  'Bread, Interrupted',
];

// Looks too similar to be offered as wrong answers to each other.
export const CLASH = [['unicorn-wreath', 'tree-hula'], ['banana-splits', 'hippo-ballet'], ['cyclops-chart', 'baby-speech'], ['egg-tightrope', 'ghost-clothesline']];

// The second thing detectives decide while the artists draw. No points, just the plaque.
export const PRICES = ['one sandwich', '$11 or best offer', '$48 million', 'free, please take it', 'two coupons', 'a firm handshake', 'half a cookie', 'not for sale, sadly', 'three goats',
  'whatever is in your pocket', '$4, frame included', 'your last clean sock', 'a ride to the airport', 'nine easy payments', 'we will pay you'];
