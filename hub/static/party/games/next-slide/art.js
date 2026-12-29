// Conference visual aids, all hand drawn here. World size is always 960 × 540.
const ink='#20213c',paper='#fff8df',white='#fffef9',sun='#ffce38',red='#ff5650',mint='#56dfbe',
  sea='#247eba',ice='#9de8fa',blue='#5274ef',rose='#ff93ba',purple='#a783ef',leaf='#94d44d',
  tan='#ffc280',toast='#ca743f',dark='#754132',fog='#eadfbf',grey='#adb8d3';
const scenes=[];
export const pictures=[];
function slide(name,scene){pictures.push(name);scenes.push(scene);}

let g;
export function paint(context,index){
  g=context;g.save();
  try{
    g.lineJoin='round';g.lineCap='round';g.fillStyle=paper;g.fillRect(0,0,960,540);
    scenes[index]();
  }finally{g.restore();g=null;}
}
function at(x,y,s,a,fn,flip=false){
  g.save();g.translate(x,y);g.rotate(a);g.scale(flip?-s:s,s);fn();g.restore();
}
function finish(c,w=8,edge=ink){
  if(c){g.fillStyle=c;g.fill();}
  if(w){g.lineWidth=w;g.strokeStyle=edge;g.stroke();}
}
function oval(x,y,w,h,c,stroke=8,a=0){
  g.beginPath();g.ellipse(x,y,w,h,a,0,Math.PI*2);finish(c,stroke);
}
function dot(x,y,r,c=ink,w=0){oval(x,y,r,r,c,w);}
function box(x,y,w,h,c,r=13,b=8){
  g.beginPath();g.roundRect(x,y,w,h,r);finish(c,b);
}
// Flat x,y pairs are corners. Nested quadruples and sextuples bend the line.
function path(c,w,edge,x,y,...points){
  g.beginPath();g.moveTo(x,y);
  for(let i=0;i<points.length;i++){
    const p=points[i];
    if(!Array.isArray(p))g.lineTo(p,points[++i]);
    else if(p.length===4)g.quadraticCurveTo(...p);
    else g.bezierCurveTo(...p);
  }
  if(c)g.closePath();finish(c,w,edge);
}
const line=(...p)=>path(null,8,ink,...p);
const draw=(c,w,...p)=>path(null,w,c,...p);
const shape=(c,...p)=>path(c,8,ink,...p);
const flat=(c,...p)=>path(c,0,null,...p);
const shadow=(x=480,y=454,w=295)=>oval(x,y,w,21,fog,0);
function glint(x,y,s=1){at(x,y,s,0,()=>shape(sun,0,-44,10,-10,38,0,10,10,0,44,-10,10,-38,0,-10,-10));}
function alarm(x,y,a=0){at(x,y,1,a,()=>{line(-22,-6,-40,-27);line(0,-14,0,-48);line(22,-6,43,-26);});}
function motion(x,y){
  draw(ink,7,x-106,y,x,y);draw(ink,7,x-132,y+23,x-45,y+23);draw(ink,7,x-59,y+46,x+18,y+46);
}
function eyes(x,y,s=1,look=1){
  at(x,y,s,0,()=>{for(const d of [-19,19]){oval(d,0,20,24,white,5);dot(d+6*look,2,8);}});
}
function face(x,y,s=1,surprise=false){
  at(x,y,s,0,()=>{eyes(0,0);if(surprise)oval(4,39,9,11,ink);else line(-14,34,[3,53,22,31]);});
}
function tie(x,y,s=1){
  at(x,y,s,0,()=>{shape(red,-12,10,-24,84,0,107,24,84,12,10);flat(white,-16,42,15,24,17,40,-19,61);shape(red,-24,-5,24,-5,12,19,-12,19);});
}
function wheel(x,y,r=36){
  dot(x,y,r,ink);dot(x,y,r*.62,grey);dot(x,y,r*.26,ink);
}
function hat(x,y,s=1,a=0){
  at(x,y,s,a,()=>{shape(blue,-43,-9,-51,-82,49,-82,43,-9);box(-46,-35,92,24,sun,2,5);box(-77,-12,154,20,ink);});
}
function goose(x,y,s=1,flip=false){
  at(x,y,s,0,()=>{
    for(const d of [-60,22]){line(d,35,d,95);shape(sun,d-6,90,d+26,87,d+49,104,d-12,104);}
    shape(white,-127,-43,-82,-28,[0,-45,10,-35],10,-119,[0,-189,112,-185,109,-125],
      [111,-90,60,-93],60,0,[40,114,-101,63,-104,-6]);
    shape(sun,94,-138,156,-113,[125,-91,89,-109]);
    dot(66,-140,8);draw(ink,6,53,-157,76,-153);
    shape(white,-24,-7,[-132,-49,-77,44,-24,25]);
  },flip);
}
function chick(x,y,s=1,a=0,c=sun){
  at(x,y,s,a,()=>{
    line(-11,28,-18,65,-3,65);line(18,28,16,62,31,62);
    shape(c,-49,-7,-86,-20,-60,17,-23,17);
    oval(0,0,55,48,c);shape(c,-6,-5,[-67,-31,-70,28,-28,28],-6,13);
    shape(tan,49,-15,83,0,45,7);dot(27,-15,7);
    line(0,-48,-13,-61);line(2,-47,6,-63);
  });
}
function cloud(x,y,s=1,c=white){
  at(x,y,s,0,()=>shape(c,-76,27,[-135,19,-113,-45,-63,-32],[-48,-101,52,-99,54,-31],[113,-59,137,25,81,27]));
}
function board(x,y,w,h){
  line(x+w*.27,y+h-13,x+w*.2,y+h+73);line(x+w*.73,y+h-13,x+w*.8,y+h+73);
  box(x,y,w,h,white);box(x-11,y-10,w+22,23,blue,7);
}
function arrow(x,y,s,a,c=red){
  at(x,y,s,a,()=>shape(c,-73,-13,9,-13,9,-38,72,0,9,38,9,13,-73,13));
}
function pie(x,y,s=1){
  at(x,y,s,0,()=>{
    oval(0,18,118,112,toast);
    dot(0,0,116,tan,8);dot(0,0,94,red,6);
    for(const a of [-.78,.78])at(0,0,1,a,()=>{
      for(let i=-60;i<=60;i+=40){const z=Math.sqrt(94*94-i*i);draw(tan,15,i,-z,i,z);}
    });
    for(let i=0;i<20;i++)at(0,0,1,i*Math.PI/10,()=>draw(toast,5,0,-112,0,-103));
  });
}
function sandwich(x,y,s=1){
  at(x,y,s,0,()=>{
    box(-140,40,280,47,tan,20);box(-148,8,296,37,red);
    shape(sun,-161,5,144,1,89,61,32,28,-140,28);
    shape(leaf,-139,-30,127,-21,[179,-11,142,9],[109,29,82,5],[30,26,7,7],[-40,31,-71,11],[-159,44,-139,-30]);
    shape(tan,-133,-26,[-147,-109,124,-136,132,-28]);
    for(const [a,b] of [[-78,-54],[-20,-75],[42,-66],[91,-47]])draw(white,7,a,b,a+8,b-4);
  });
}
function bolt(x,y,s=1){
  at(x,y,s,0,()=>shape(sun,5,-85,-50,12,-9,12,-21,87,54,-19,8,-19,34,-85));
}
function mug(x,y,s=1,c=red){
  at(x,y,s,0,()=>{
    oval(72,-5,49,46,c);oval(72,-5,27,24,paper,6);
    box(-80,-75,160,152,c,34);oval(0,-61,80,24,white);
    oval(0,-55,59,13,dark,0);
  });
}
function plant(x,y,s=1){
  at(x,y,s,0,()=>{
    line(0,0,0,-120);
    shape(leaf,0,-78,[-106,-64,-94,-145],[-10,-156,0,-78]);
    shape(mint,0,-48,[22,-131,105,-102],[91,-31,0,-48]);
    shape(toast,-74,-4,74,-4,54,85,-54,85);box(-84,-23,168,37,tan,6);
  });
}
function fish(x,y,s=1,a=0){
  at(x,y,s,a,()=>{
    shape(red,-64,-15,-129,-58,-119,0,-129,53,-70,24);
    shape(red,-36,-23,-43,-76,[7,-85,34,-38]);oval(0,0,97,57,sun);
    shape(tan,-5,-6,[-93,-27,-53,47,-5,11]);eyes(63,-17,.8);
    oval(91,21,12,10,red,5);
  });
}
function cheese(x,y,s=1){
  at(x,y,s,0,()=>{
    shape(sun,-114,-16,49,-94,[110,-88,120,-27],119,70,-114,70);
    line(-114,-16,120,-27);
    for(const [a,b,r] of [[42,-52,13],[-59,16,10],[31,33,20],[87,6,12]])dot(a,b,r,toast);
  });
}
function pizza(x,y,s=1,a=0){
  at(x,y,s,a,()=>{
    shape(sun,-104,-90,104,-90,0,117);
    for(const [a,b] of [[-49,-56],[23,-41],[-9,11]])dot(a,b,18,red,4);
    draw(ink,41,-104,-89,[0,-126,104,-89]);draw(tan,25,-104,-89,[0,-126,104,-89]);
  });
}
function cat(x,y,s=1,c=tan){
  at(x,y,s,0,()=>{
    shape(c,-91,-31,-92,-110,-37,-75,[0,-89,39,-73],94,-110,89,-30,[136,98,-130,100,-91,-31]);
    flat(rose,-81,-60,-81,-89,-56,-69);flat(rose,80,-60,82,-89,58,-70);
    eyes(0,-26,1.2);shape(rose,-12,7,11,7,0,18);
    draw(ink,5,-26,25,[-15,40,0,18],[16,42,25,25]);
    for(const d of [-1,1]){draw(ink,5,53*d,11,113*d,1);draw(ink,5,56*d,25,118*d,34);}
  });
}
function snail(x,y,s=1){
  at(x,y,s,0,()=>{
    line(89,-41,87,-108);line(119,-41,144,-114);
    eyes(118,-115,1.47);
    shape(mint,-143,60,[73,46,31,2,65,-42],[86,-74,175,-77,147,3],[133,85,28,76,-143,60]);
    line(96,-13,[108,8,125,-11]);
    dot(-27,-21,79,purple,9);
    line(-18,53,[-108,19,-71,-92,-12,-68],[53,-43,2,39,-34,9],[-60,-11,-38,-40,-28,-26]);
  });
}
function balloon(x,y,s,c){
  oval(x,y,s*46,s*57,c);shape(c,x,y+55*s,x-9*s,y+68*s,x+9*s,y+68*s);
  oval(x-19*s,y-22*s,9*s,16*s,white,0,.45);
}
function rocket(x,y,s=1,a=0){
  at(x,y,s,a,()=>{
    shape(red,-42,41,[-87,55,-90,119],0,73,88,119,[87,52,41,36]);
    shape(sun,-30,90,[0,207,32,90]);shape(white,0,-130,[-77,-71,-57,60,-40,90],39,90,[83,-51,0,-130]);
    shape(red,0,-130,[-36,-99,-42,-67],42,-67,[35,-100,0,-130]);
    dot(0,-9,30,ice,8);draw(white,6,-12,-11,0,-22);
  });
}

// 01–05 · Executive findings
slide('a goose in a tie',()=>{
  shadow();board(524,79,325,242);
  for(let i=0;i<3;i++)box(565+85*i,225-37*i,47,63+37*i,[mint,blue,red][i],3,6);
  goose(319,297,1.16);tie(383,237,.85);line(356,295,652,112);dot(652,112,10,red,4);
  shape(tan,170,358,774,358,914,487,39,487);
  for(const [x,c] of [[125,purple],[828,blue]]){
    oval(x,406,87,67,c);box(x-77,425,154,82,ink,34);
  }
  mug(602,399,.45,mint);
});
slide('an edible pie chart',()=>{
  shadow(470,455,235);pie(425,251,1.52);
  shape(paper,425,251,621,113,663,313);flat(paper,602,132,645,101,692,318,603,295);
  shape(toast,509,234,663,113,705,258,703,286,508,267);
  shape(sun,509,234,663,113,[716,179,705,258]);
  dot(669,206,15,red,5);line(666,188,[671,166,691,163]);
  line(281,201,194,122,103,122);line(432,367,615,424,769,424);
  box(72,103,39,39,red,4);box(770,404,39,39,sun,4);glint(778,110,.7);
});
slide('the sandwich investigation',()=>{
  shadow();sandwich(465,276,1.55);eyes(466,196,1.5,-1);
  for(const x of [134,818]){box(x-12,108,24,347,grey,4);dot(x,108,26,red,7);box(x-47,438,94,31,ink);}
  for(const a of [-.22,.21])at(480,302,1,a,()=>{
    box(-375,-22,750,44,sun,1,6);
    for(let i=-350;i<=350;i+=60)flat(ink,i-15,19,i+7,-19,i+31,-19,i+9,19);
  });
  alarm(478,104);
});
slide('a graph that hit a bird',()=>{
  board(165,151,586,268);line(223,198,223,370,704,370);
  draw(red,18,225,340,352,229,460,303,580,180,664,206,777,90);
  arrow(737,132,.74,-.8);
  chick(819,86,.94,.53);alarm(691,89,-.62);
  glint(853,191,.6);glint(894,110,.46);
});
slide('a coffee waterfall',()=>{
  shadow();at(327,121,1.05,.83,()=>mug(0,0,1,blue));
  draw(ink,56,434,135,[566,122,530,356]);draw(dark,42,434,135,[566,122,530,356]);
  mug(523,373,1.13);face(509,392,.99,true);
  line(588,258,613,236);line(478,255,458,226);oval(598,205,9,16,dark,6,.4);
});

// 06–10 · Field research
slide('a cat in a hot air balloon',()=>{
  shadow(465,484,136);
  for(const i of [-1,1])line(467+i*114,207,470+i*75,392);
  balloon(385,141,1.7,red);balloon(565,143,1.68,blue);balloon(470,127,1.8,sun);
  cat(474,342,.86);shape(toast,366,358,581,358,554,456,391,456);box(358,352,229,30,tan);
  line(412,398,536,398);cloud(154,240,.72);cloud(775,323,.82);
});
slide('a racing snail',()=>{
  shadow(500,441);motion(280,276);motion(278,358);
  line(748,433,748,74);shape(white,748,76,887,76,887,193,748,193);
  for(let i=0;i<4;i++)for(let j=0;j<4;j++)if((i+j)%2===0)box(748+34*i,76+j*29,35,30,ink,0,0);
  snail(481,303,1.36);wheel(365,397,43);wheel(576,397,43);
  for(const i of [0,1])draw(red,10,686,276+i*46,704,276+i*46);
});
slide('a fish walking a duck',()=>{
  shadow();line(250,292,243,421,304,421);line(356,297,383,414,433,414);
  fish(317,226,1.5,-.08);
  draw(red,8,449,253,[532,429,678,352]);
  chick(717,335,1.33);box(680,357,80,13,red,5,5);
  dot(516,170,18,ice,6);dot(552,125,10,ice,5);
});
slide('an astronaut mouse',()=>{
  shadow(468,439);cheese(694,323,1.23);
  box(194,255,102,112,grey);box(250,244,145,156,white,37);
  box(230,377,79,56,white);box(352,377,79,56,white);
  dot(325,185,124,ice,10);dot(267,157,43,grey,7);dot(267,157,23,rose);
  shape(grey,260,191,[361,123,437,228],272,251);dot(345,195,9);dot(425,221,13,ink);
  line(399,288,498,238,498,421);shape(red,500,116,618,161,500,197);glint(665,101);glint(143,180,.6);
});
slide('a plant taking a selfie',()=>{
  shadow(420,452);plant(386,335,1.26);face(388,367,1);
  line(466,274,[541,309,621,185]);at(662,157,1,.32,()=>{
    box(-51,-90,102,180,blue);dot(-23,-63,13,ice,5);dot(0,0,16,white);
  });
  glint(783,119);glint(551,96,.7);glint(238,287,.66);
});
slide('rocket pizza',()=>{
  cloud(163,146,.7);cloud(805,359,.8);
  at(484,240,1.36,.8,()=>{
    shape(red,-51,74,[0,238,51,74]);shape(sun,-24,75,[0,173,24,75]);pizza(0,0,1,Math.PI);
  });
  draw(ink,6,333,306,257,386);draw(ink,6,499,377,435,442);glint(704,112);
});

// 11–15 · Food science
slide('a donut eclipse',()=>{
  dot(461,268,189,sun,10);
  for(let i=0;i<16;i++)at(461,268,1,i*Math.PI/8,()=>draw(ink,9,0,-206,0,-238));
  dot(493,268,166,toast,9);dot(493,256,157,rose,7);dot(493,256,65,sun,8);
  for(let i=0;i<23;i++)at(493,256,1,i*2.4,()=>draw([white,blue,red][i%3],11,-9,-90-i%4*13,9,-82-i%4*13));
  eyes(493,256,1.22);line(476,286,[489,295,510,283]);
});
slide('a cheese weightlifter',()=>{
  shadow();line(405,371,378,432,335,432);line(550,373,583,432,622,432);
  line(382,325,282,261,291,126);line(564,319,669,262,671,126);
  cheese(470,296,1.29);face(466,312,1.17,true);line(190,126,780,126);
  for(const x of [180,225,737,782])box(x-18,57,36,137,blue);
  alarm(473,190);
});
slide('a surprise inside a sandwich',()=>{
  shadow();sandwich(474,343,1.2);chick(468,194,1.55,.11);
  at(470,95,1.15,-.14,()=>shape(tan,-133,-20,[-110,-93,78,-107,135,-19]));
  glint(255,151);glint(691,176,.75);
});
slide('a pie on a skateboard',()=>{
  shadow(513,443,226);motion(294,245);motion(268,328);
  pie(468,232,1.07);face(470,206,1.4,true);
  line(414,350,398,387);line(524,352,546,387);
  wheel(353,414,29);wheel(581,414,29);
  draw(ink,30,252,360,[270,397,331,388],624,388,[676,390,704,344]);draw(mint,15,252,360,[270,397,331,388],624,388,[676,390,704,344]);
  alarm(683,230,.52);
});
slide('an exploding toaster',()=>{
  shadow();box(313,233,323,209,mint,49);box(353,256,247,27,ink);
  dot(588,391,22,white,6);line(636,326,706,326);box(684,306,40,41,red);face(455,346,1.3,true);
  for(const d of [-1,1])at(474+d*123,126,1,d*.36,()=>{
    shape(tan,-58,57,-58,-8,[-119,-91,111,-90,58,-8],58,57);box(-45,-36,90,78,paper,18,0);
  });
  bolt(474,116,.8);line(279,232,241,190);line(672,232,713,194);
});

// 16–20 · Growth strategy
slide('a money tree',()=>{
  shadow();plant(478,336,1.29);
  for(const [x,y,a] of [[328,146,-.35],[468,99,0],[625,190,.41],[229,311,-.77],[741,343,.72]])at(x,y,1,a,()=>{
    box(-64,-36,128,72,mint,6);dot(0,0,24,sun,5);line(0,-12,0,12);dot(44,0,5);dot(-44,0,5);
  });
  glint(717,113,.63);glint(192,214,.78);
});
slide('a goose running a lemonade stand',()=>{
  shadow();goose(425,290,.94);box(250,82,20,352,tan);box(689,82,20,352,tan);box(221,309,520,143,tan);
  for(let i=0;i<8;i++)box(188+i*73,53,73,90,i%2?white:red,18,6);
  oval(464,379,54,39,sun);shape(leaf,492,349,[508,307,547,340],[518,357,492,349]);
  shape(ice,575,221,655,221,644,305,583,305);flat(sun,585,249,646,249,638,299,590,299);line(611,255,662,169);
});
slide('a cloud with an umbrella',()=>{
  shadow(472,464,215);
  line(478,92,478,371,[474,448,420,399]);
  shape(red,236,169,[323,-31,634,-28,720,169],[666,137,600,169],[478,127,347,169],[287,135,236,169]);
  line(347,169,[391,65,478,71],[558,60,600,169]);
  cloud(475,295,1.65);face(474,261,1.16);
  for(let i=0;i<5;i++)draw(blue,10,324+i*77,365,312+i*77,397);
});
slide('a cactus hugging balloons',()=>{
  shadow();line(351,296,609,116);line(401,302,692,247);line(432,279,689,90);
  balloon(580,135,1.46,red);balloon(712,170,1.56,sun);
  draw(ink,87,286,159,286,256,[280,295,389,284],506,263,506,201);
  draw(leaf,71,286,159,286,256,[280,295,389,284],506,263,506,201);
  box(330,79,127,345,leaf,60);face(390,154,1.05);
  for(const i of [233,280,326])line(343,i,326,i-21);
  box(297,365,192,76,toast);box(281,340,224,39,tan);alarm(580,289,1.87);
});
slide('a cat CEO',()=>{
  shadow();box(330,102,288,282,purple,50);cat(472,222,1.26);box(388,281,159,121,blue,48);tie(471,296,.8);
  box(151,361,653,76,tan);mug(650,299,.66,mint);box(241,312,156,73,ink);
  for(let i=0;i<3;i++)dot(282+37*i,347,10,sun);hat(482,104,.81,.12);
});

// 21–25 · New markets
slide('a goldfish in a submarine',()=>{
  box(0,0,960,540,ice,0,0);shadow(480,439,255);box(446,93,46,136,sun);box(439,66,132,52,sun);oval(562,92,17,29,ink);
  shape(blue,247,276,129,174,129,387,257,335);oval(487,290,277,136,sun);dot(472,289,118,grey,7);dot(472,289,100,paper,7);
  fish(483,284,.77);dot(677,278,25,sea,6);dot(300,278,25,sea,6);
  for(const [x,y,r] of [[820,186,18],[852,115,28],[793,70,13]])dot(x,y,r,white,5);
});
slide('a rocket-powered mug',()=>{
  cloud(201,170,.83);cloud(749,337,1);
  at(475,245,1.4,.56,()=>{
    for(const i of [-1,1])shape(sun,i*36-24,71,i*36,175,i*36+27,71);
    mug(0,0,1,blue);face(-12,0,.82);
    for(const i of [-1,1])draw(ink,6,i*35,-94,[i*61,-114,i*23,-133,i*45,-159]);
  });
  glint(651,92);
});
slide('a banana phone',()=>{
  shadow();shape(sun,245,130,[270,436,644,499,753,122],711,107,[590,253,384,306,284,110]);
  draw(toast,10,286,215,[420,429,653,326,711,198]);
  box(191,83,160,61,ink,26);box(646,70,166,65,ink,26);
  line(765,135,797,204,[743,231,825,260,769,272],[733,289,789,330,750,343],695,422);
  face(471,289,1.04);alarm(483,168);
});
slide('a snail delivering pizza',()=>{
  shadow();motion(287,282);snail(481,344,1.28);
  box(291,148,290,53,red,6);box(276,94,290,53,white,6);box(308,43,290,53,red,6);pizza(441,123,.54);
});
slide('a chicken crossing the moon',()=>{
  box(0,0,960,540,ink,0,0);dot(482,282,211,paper);
  for(const [x,y,r] of [[368,169,26],[544,154,39],[621,237,16],[570,407,42],[368,321,54]])dot(x,y,r,fog);
  flat(grey,111,292,839,292,839,383,111,383);
  for(let i=0;i<7;i++)flat(white,183+i*88,305,225+i*88,305,196+i*88,367,154+i*88,367);
  chick(488,211,1.72,-.18,red);glint(174,131);glint(761,107,.75);glint(782,435,.5);
});
