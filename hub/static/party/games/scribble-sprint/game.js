import {decks} from './content.js';
import {pad} from './pad.js';

export const meta={
  id:'scribble-sprint',title:'Is That a Horse?',tagline:'Draw on your phone. Shout at the TV!',
  minPlayers:3,maxPlayers:12,minutes:9,accent:'#ffce47',
  howTo:['Pick a secret word and draw it. No letters, no talking.',
    'Everyone else shouts! The artist presses “Someone got it!” and picks who.',
    'Artist and guesser both score. The faster it is guessed, the more it pays.']
};
const teams=['Disco Ducks','Turbo Tacos'];
const twists=['One unbroken line','Eyes closed','Wrong hand','Only circles'];
const blank=()=>({w:1000,h:1000,strokes:[]});
const cap=2200;
const BASE=[100,150,200];   // easy, medium, hard: worth this at once, sinking to a third over a minute and a half
const worth=(base,sec)=>Math.max(10,Math.round(base*Math.max(1/3,1-Math.max(0,sec-3)/90*2/3)/10)*10);
const PICK_SECONDS=60;       // how long the artist may take to say who guessed it before the clock runs on

// Bound the gallery separately from the live pad. Keep the endpoints of every sampled stroke.
function miniature(d){
  const stride=Math.max(1,Math.ceil(d.strokes.length/32));
  const strokes=d.strokes.filter((_,i)=>i%stride===0);
  const step=Math.max(1,Math.ceil(strokes.reduce((n,s)=>n+s.pts.length/2,0)/125));
  return {...blank(),strokes:strokes.map(({color,size,pts})=>{
    const out=[];
    for(let i=0;i<pts.length-2;i+=2*step)out.push(pts[i],pts[i+1]);
    return {color,size,pts:out.concat(pts.slice(-2))};
  })};
}

// A deliberately wonky pony, as a list of marks, so the how-to-play can draw it one mark at a time.
function ponyMarks(cv){
  const g=cv.getContext('2d'),marks=[];
  g.scale(cv.width/350,cv.width/350);g.lineJoin=g.lineCap='round';
  const ink='#252140';
  function line(points,width=6,color=ink){
    g.beginPath();g.moveTo(points[0],points[1]);
    for(let i=2;i<points.length;i+=2)g.lineTo(points[i],points[i+1]);
    g.strokeStyle=color;g.lineWidth=width;g.stroke();
  }
  function spot(x,y,w,h,color){
    g.beginPath();g.ellipse(x,y,w,h,-.09,0,Math.PI*2);g.fillStyle=color;g.fill();
  }
  const add=f=>marks.push(f);
  add(()=>line([63,219,174,214,232,220,265,215],11,'#a0e1d4'));
  add(()=>line([99,129,77,116,62,117,46,126,28,155,50,148,66,133,84,135],9,'#ef6854'));
  add(()=>line([87,132,72,121,53,126,33,146],4));
  for(const [x,y,dx] of [[104,154,-8],[130,159,4],[181,153,-17],[204,147,8]]){
    add(()=>line([x,y,x+dx,y+50,x+dx+9,y+50],6));
    add(()=>line([x+dx-1,y+50,x+dx+10,y+50],9));
  }
  add(()=>spot(150,139,69,37,'#ffce47'));
  add(()=>line([94,117,114,109,155,110,175,101,194,58,211,42,218,51,204,66,213,81,222,96,218,140],16,'#ffce47'));
  add(()=>line([165,104,162,94,177,92,168,76,188,75,178,59,199,58,193,42,213,45],9,'#ef6854'));
  add(()=>line([215,140,209,159,191,169,149,176,111,173,89,162,81,143,85,127,96,116,123,109,168,108,190,62,208,44,208,22,223,38,241,27,238,47,266,66,278,80,272,94,259,98,220,85,214,102,215,140]));
  add(()=>spot(220,58,6,7,ink));add(()=>spot(256,78,4,4,ink));
  add(()=>line([248,78,253,86,269,91],3));
  add(()=>line([221,22,229,9],4,'#ef6854'));
  add(()=>line([282,45,288,34,308,32,317,40,314,54,301,60,301,66],8));
  add(()=>spot(300,81,5,5,ink));
  return marks;
}


function pony(el){
  const cv=el('canvas',{class:'ss-pony',width:700,height:500,'aria-hidden':true});
  for(const mark of ponyMarks(cv))mark();
  return cv;
}

export function createHost(ctx){
  const {el,renderDrawing}=ctx.kit;
  let S,clock,canvas,badge,crayon,hold,hit,closed=false,paused=false;
  const player=id=>ctx.players().find(p=>p.id===id);
  const name=id=>player(id)?.name||'Artist';
  const solo=()=>S.mode==='solo';
  const eligible=()=>ctx.players().filter(p=>p.id!==S.artist&&p.connected!==false&&
    (solo()||S.side[p.id]===S.side[S.artist]));
  const roundLeft=()=>Math.max(0,S.bank-S.seconds+clock.remaining());
  const phase=()=>S.session+':'+S.phase;
  const snapshot=()=>({S,left:clock.remaining(),saved:paused?null:Date.now()});
  const elapsed=()=>S.used+Math.max(0,S.seconds-clock.remaining());
  const value=()=>worth(BASE[S.points-1],S.got??elapsed());
  const beat=setInterval(()=>{if(!closed&&S?.step==='draw'&&badge?.isConnected){badge.textContent=value();crayon.style.setProperty('--left',value()/BASE[S.points-1]);}},300);
  const send=(id,kind,data={})=>ctx.setView(id,{phase:phase(),kind,...data});
  // What this phone does now, in a few words. The runtime draws the strip.
  const DO={mode:['👉','You choose'],pick:['🤫','Pick a secret word',1],draw:['✏️','You draw. No talking!',1],guess:['📣','Shout your guess!',1]};
  const role=(kind)=>({icon:DO[kind][0],text:DO[kind][1],you:true});
  function artistView(){
    send(S.artist,'draw',{turn:S.got==null?role('draw'):{icon:'👉',text:'Who got it?',you:true},word:S.word,points:S.points,twist:S.twist,skips:S.skips,got:S.got!=null,pays:S.got==null?0:value(),...(S.got==null&&{done:'End my turn'}),
      drawing:S.drawing,people:eligible().map(({id,name})=>({id,name}))});
  }
  function views(){
    for(const p of ctx.players()){
      const id=p.id;
      if(S.step==='mode'&&id===S.leader)send(id,'mode',{turn:role('mode')});
      else if(S.step==='pick'&&id===S.artist)send(id,'pick',{turn:role('pick'),options:S.options,twist:S.twist});
      else if(S.step==='draw'&&id===S.artist)artistView();
      else if(S.step==='draw'&&eligible().some(q=>q.id===id))
        send(id,'guess',{turn:S.got==null?role('guess'):{icon:'👀',text:'Who got it?'},react:true,artist:name(S.artist),team:solo()?'':teams[S.side[id]],got:S.got!=null});
      else {
        const title={mode:'Choosing sides',pick:name(S.artist)+' is picking…',draw:'Let the other team guess!',
          show:'Pencils down!',gallery:'The grand exhibition'}[S.step];
        const sub=S.step==='mode'?name(S.leader)+' picks the game':(solo()?'Free-for-all':teams[S.side[id]])+' · '+S.score[id]+' pts';
        send(id,'wait',{title,sub,react:S.step!=='mode',turn:{icon:S.step==='draw'?'🙊':'👀',text:S.step==='draw'?'Not your team. Stay quiet!':S.step==='pick'?name(S.artist)+' draws next':'Watch the TV'},
          ...((S.step==='pick'||S.step==='mode')&&{waitFor:[S.step==='pick'?S.artist:S.leader]})});
      }
    }
  }

  const text=(cls,t)=>el('div',{class:cls,text:t});
  const face=p=>el('span',{class:'ss-face',style:{'--c':p?.color||'#ccc'},text:p?.avatar||'?'});
  function scoreboard(){
    const rows=solo()?ctx.players().map(p=>({k:p.id,f:face(p),n:p.name,v:S.score[p.id],me:p.id===S.artist})):
      teams.map((team,i)=>({k:i,f:el('span',{class:'ss-face',style:{'--c':i?'#ff7a59':'#59b7ff'},text:i?'🌮':'🦆'}),n:team,v:S.score[S.order[i]],me:S.side[S.artist]===i}));
    rows.sort((a,b)=>b.v-a.v);
    return el('div',{class:'ss-ranks'+(rows.length>7?' many':'')+(solo()?'':' teams')},rows.map(({f,n,v,me})=>el('div',{class:me?'me':''},f,el('span',{text:n}),el('b',{text:v}))));
  }
  function announce(){   // the turn sign: who draws and what the room does
    const gone=player(S.artist)?.connected===false,turn=['pick','draw','show'].includes(S.step);
    ctx.hud?.(turn?{round:S.turn+1,of:S.order.length,who:S.artist,verb:gone?'Reconnecting…':S.step==='pick'?'Picks a word':S.step==='show'?'Time!':S.got!=null?'Who got it?':'Shout!'}:null);
    crayon?.classList.toggle('stop',S.got!=null);
    ctx.waitFor?.(S.step==='pick'?[S.artist]:S.step==='mode'?[S.leader]:[]);
  }
  // The big moment: the drawing comes forward, the word is scrawled across it, artist and guesser score.
  const scrawl=w=>el('div',{class:'ss-scrawl'+(w.length>11?' long':''),style:{'--w':Math.max(...w.split(' ').map(x=>x.length))+1},text:w+'!'});
  function celebrate({word,drawing,people,pay}){
    hit?.remove?.();
    const cv=el('canvas',{width:900,height:900});renderDrawing(cv,drawing);
    const row=el('div',{class:'ss-both'},people.map(p=>el('div',{},face(p),el('b',{text:p.name}),el('i',{text:'+'+pay}))));
    hit=el('div',{class:'ss-hit'},el('div',{class:'ss-hitsheet'},cv,scrawl(word)),row);
    const mine=hit;ctx.root.append(hit);
    setTimeout(()=>mine.classList.add('bye'),2900);setTimeout(()=>{mine.remove?.();if(hit===mine)hit=null;},3250);
  }
  function draw(){
    canvas=badge=crayon=null;
    const wall=el('div',{class:'ss-wall ss-'+S.step});
    ctx.root.replaceChildren(wall);if(hit)ctx.root.append(hit);
    if(S.step==='gallery'){
      const shown=S.gallery.slice(S.page*6,S.page*6+6),grid=el('div',{class:'ss-grid n'+shown.length});
      wall.append(text('ss-head','The grand exhibition'),grid);
      shown.forEach((pic,i)=>{
        const cv=el('canvas',{width:440,height:440});
        grid.append(el('div',{class:'ss-print',style:{'--i':i}},cv,text('ss-caption',pic.word),el('div',{class:'ss-by'},face(player(pic.id)),name(pic.id))));
        renderDrawing(cv,pic.d);
      });
      return announce();
    }
    if(S.step==='mode'){
      wall.append(el('div',{class:'ss-head'},face(player(S.leader)),name(S.leader)+' picks'),
        el('div',{class:'ss-modes'},el('div',{},text('ss-emoji','🦆 vs 🌮'),text('ss-title','Two teams'),text('ss-copy','Only your own team guesses')),
          el('div',{},text('ss-emoji','🙋🙋🙋'),text('ss-title','Free-for-all'),text('ss-copy','Everybody guesses'))));
      return announce();
    }
    const last=S.turn===S.order.length-1;
    const sheet=el('div',{class:'ss-sheet'}),side=el('div',{class:'ss-side'});
    if(S.step==='pick')sheet.append(pony(el),text('ss-note',S.last||'No letters. No talking.'));
    else{
      canvas=el('canvas',{width:1100,height:1100,'aria-label':'Live drawing'});
      sheet.append(canvas);renderDrawing(canvas,S.drawing);
      if(S.step==='show')sheet.append(scrawl(S.word||'Pencils down'));
      if(S.step==='draw'){
        badge=el('b',{text:value()});
        crayon=el('div',{class:'ss-crayon',style:{'--left':value()/BASE[S.points-1]}},el('span',{},badge));
        side.append(crayon,text('ss-label','points'));
      }else side.append(el('div',{class:'ss-earned'},el('b',{text:'+'+S.earned}),'this turn'));
    }
    if(S.twist)sheet.append(el('div',{class:'ss-twist'},el('i',{text:'TWIST'}),S.twist));
    wall.append(el('div',{class:'ss-left'},last&&text('ss-label last','LAST TURN!'),!solo()&&S.step!=='show'&&text('ss-label',teams[S.side[S.artist]]+' guess'),scoreboard()),sheet,side);
    announce();
  }

  // Someone got it: the clock and the points stop while the artist picks who. Undo, or a minute of nothing, starts them again.
  function press(){S.got=elapsed();clock.pause();stopHold();hold=ctx.timer(PICK_SECONDS,unpress,{show:false});ctx.sound('ding');announce();views();ctx.save();}
  function stopHold(){hold?.stop();hold=null;}
  function release(){stopHold();if(S.got!=null){S.got=null;clock.resume();}}
  function unpress(){release();announce();views();ctx.save();}
  function award(id){
    const pay=value();
    for(const p of ctx.players())if(solo()?p.id===S.artist||p.id===id:S.side[p.id]===S.side[S.artist])S.score[p.id]+=pay;
    S.earned+=pay;S.last='';const show={word:S.word,drawing:S.drawing,people:[player(S.artist),player(id)].filter(Boolean),pay};
    remember();ctx.sound('fanfare');
    release();S.bank=roundLeft();deal(false);celebrate(show);
  }
  function go(step,seconds,restore=false){
    clock?.stop();S.step=step;if(!restore)S.phase++;
    S.seconds=seconds;clock=ctx.timer(seconds,advance,{think:['mode','pick','draw'].includes(step)&&'set'});draw();views();ctx.save();
  }
  function deal(first){
    if(!first&&S.bank<.25)return finishTurn(false);
    S.options=S.piles.map((pile,i)=>{
      if(!pile.length)S.piles[i]=pile=ctx.shuffle(decks[i]);
      return pile.pop();
    });
    S.got=null;S.used=0;S.drawing=blank();S.word='';S.stroke=-1;S.count=0;
    S.first=first;go('pick',first?ctx.think(10):Math.min(ctx.think(6),S.bank));
  }
  function choose(i){
    if(!S.first)S.bank=roundLeft();
    if(S.bank<.25)return finishTurn();
    S.word=S.options[i];S.points=i+1;S.last='';ctx.sound('whoosh');go('draw',S.bank);
  }
  function remember(){
    if(!S.drawing.strokes.length)return;
    S.gallery.push({word:S.word,id:S.artist,d:miniature(S.drawing)});
    if(S.gallery.length>24){
      // Drop an older duplicate artist first so everybody gets a place on the wall.
      S.gallery.splice(S.gallery.findIndex((p,i,a)=>a.some((q,j)=>j>i&&p.id===q.id)),1);
    }
  }
  function finishTurn(savePicture=true){
    if(savePicture&&S.step==='draw')remember();
    release();S.last=S.earned+' pts this turn';ctx.sound('buzz');go('show',4);
  }
  function next(){
    do {S.turn++;S.artist=S.order[S.turn];} while(S.artist&&!player(S.artist)?.connected);
    if(!S.artist){S.page=0;return S.gallery.length?go('gallery',8):end();}
    S.bank=ctx.think(30);S.skips=2;S.earned=0;S.last='';
    S.twist=S.turn>=S.twistFrom?S.twists[S.turn%twists.length]:'';
    deal(true);
    if(S.artist)ctx.fx?.splash({title:name(S.artist)+' draws!',sub:S.twist?'Twist: '+S.twist:S.turn===S.order.length-1?'Last turn!':solo()?'Everybody guesses':teams[S.side[S.artist]]+' guess',people:[player(S.artist)],tone:'#ffce47',ms:1900});ctx.sound('turn');
  }
  function begin(mode){
    S.mode=mode;
    const ids=ctx.shuffle(ctx.players().map(p=>p.id));
    ids.forEach((id,i)=>{S.score[id]=0;S.side[id]=i%2;});
    const laps=ids.length<=6?2:1;
    S.order=[];
    for(let lap=0;lap<laps;lap++){
      S.order.push(...ids);
      // Give the smaller side the same number of turns. Rotate its bonus artist.
      if(!solo()&&ids.length%2)S.order.push(ids[1+2*(lap%Math.floor(ids.length/2))]);
    }
    S.twistFrom=S.order.length-(laps===1?Math.ceil(ids.length/2):ids.length);
    next();
  }
  function end(){
    closed=true;clock.stop();clearInterval(beat);stopHold();
    ctx.end(ctx.players().map(p=>({playerId:p.id,score:S.score[p.id],note:solo()?'':teams[S.side[p.id]]})));
  }
  function advance(){
    if(closed)return;
    switch(S.step){
      case 'mode':return begin('teams');
      case 'pick':return choose(0);
      case 'draw':return finishTurn();
      case 'show':return next();
      case 'gallery':return ++S.page*6<S.gallery.length?go('gallery',8):end();
    }
  }
  function ink(m){
    const strokes=S.drawing.strokes;
    if(m.op==='clear'){strokes.length=0;S.count=0;S.stroke=-1;}
    else if(m.op==='undo'){
      if(!strokes.length)return;
      S.count-=strokes.pop().pts.length/2;S.stroke=-1;
    }else{
      if(!Number.isSafeInteger(m.stroke)||m.stroke<0||m.stroke>1e7||!Array.isArray(m.pts)||
         !m.pts.length||m.pts.length>400||m.pts.length%2||!m.pts.every(x=>Number.isFinite(x)&&x>=0&&x<=1000)||
         typeof m.color!=='string'||!/^#[0-9a-f]{6}$/i.test(m.color)||!Number.isFinite(m.size)||m.size<2||m.size>60||S.count>=cap)return;
      if(S.stroke!==m.stroke){
        if(strokes.length>=150)return;
        strokes.push({color:m.color,size:Math.round(m.size),pts:[]});S.stroke=m.stroke;
      }
      const pts=m.pts.slice(0,2*(cap-S.count)).map(Math.round);
      strokes.at(-1).pts.push(...pts);S.count+=pts.length/2;
    }
    renderDrawing(canvas,S.drawing);
    // Save the last packet too: a TV reload between pointer moves must not lose it.
    if(m.op!=='add'||strokes.at(-1).pts.length===m.pts.length)artistView();
    ctx.save();
  }
  function onMessage(id,m){
    if(closed||!m||m.phase!==phase()||!clock.remaining()||!player(id)?.connected)return;
    if(S.step==='mode'&&id===S.leader&&m.op==='mode'&&['teams','solo'].includes(m.mode))return begin(m.mode);
    if(id===S.artist&&S.step==='pick'&&m.op==='pick'&&Number.isInteger(m.i)&&m.i>=0&&m.i<3)return choose(m.i);
    if(S.step!=='draw')return;
    if(id!==S.artist)return;   // guessers only shout
    if(['add','clear','undo'].includes(m.op))return S.got==null&&ink(m);
    if(m.op==='press'){if(S.got==null&&S.count&&eligible().length)press();else artistView();return;}
    if(m.op==='back')return unpress();
    if(m.op==='got'&&S.got!=null&&eligible().some(p=>p.id===m.id))return award(m.id);
    if(m.op==='skip'&&S.skips&&S.got==null){S.skips--;S.last='Skipped · '+S.word;}
    else return artistView();
    S.bank=roundLeft();deal(false);
  }
  return {
    start(){
      const players=ctx.players();
      S={session:Math.floor(ctx.rng()*1e9),phase:0,turn:-1,leader:players[0].id,side:{},score:{},
        gallery:[],piles:decks.map(d=>ctx.shuffle(d)),twists:ctx.shuffle(twists)};
      if(players.length===3)begin('solo');else go('mode',ctx.think(15));
    },
    onMessage,onPlayers(){
      if(closed)return;
      if(S.step==='mode'&&!player(S.leader)?.connected)return begin('teams');
      draw();views();ctx.save();
    },
    skip:advance,pause(){paused=true;ctx.save();},resume(){paused=false;ctx.save();},snapshot,
    restore(x){
      S=x.S;
      const left=Math.max(0,x.left-(x.saved==null?0:Math.max(0,Date.now()-x.saved)/1000));
      if(S.step==='draw'||(S.step==='pick'&&!S.first)){S.bank-=S.seconds-left;S.used+=S.got==null?S.seconds-left:0;}
      go(S.step,Math.max(.1,left),true);
      if(S.step==='draw'&&S.got!=null){clock.pause();hold=ctx.timer(PICK_SECONDS,unpress,{show:false});announce();}
    },
    destroy(){closed=true;clock?.stop();clearInterval(beat);stopHold();hit=null;}
  };
}

export function bot(v,rng){
  const phase=v.phase;
  if(v.kind==='mode')return {phase,op:'mode',mode:rng()<.75?'teams':'solo'};
  if(v.kind==='pick')return {phase,op:'pick',i:Math.floor(rng()*3)};
  if(v.kind!=='draw')return null;
  if(v.got)return rng()<.15?{phase,op:'back'}:{phase,op:'got',id:v.people[Math.floor(rng()*v.people.length)]?.id};
  const stroke=v.drawing.strokes.length;
  if(stroke>=2&&v.people.length){
    if(v.skips&&rng()<.1)return {phase,op:'skip'};
    return {phase,op:'press'};
  }
  const pts=[];
  for(let i=0;i<=16;i++){
    const a=i*Math.PI/8;
    pts.push(Math.round(500+Math.cos(a)*(340-100*stroke)),Math.round(500+Math.sin(a)*270));
  }
  return {phase,op:'add',stroke,color:'#242032',size:16,pts};
}

export function createPlayer(ctx){
  const {el}=ctx.kit;
  let current,key;
  function onView(v){
    if(v.kind==='draw'&&current&&key===v.phase){current.update(v);return;}
    current?.destroy();current=null;key=v.phase;
    if(v.kind==='draw'){current=pad(ctx,v);return;}
    const screen=el('div',{class:'ss-phone'});
    const line=(cls,text)=>screen.append(el('div',{class:cls,text}));
    const action=(text,m,cls='')=>screen.append(el('button',{type:'button',class:cls,text,onclick:()=>{
      for(const b of screen.querySelectorAll('button'))b.disabled=true;
      ctx.vibrate(25);ctx.send({phase:v.phase,...m});
    }}));
    if(v.kind==='mode'){
      line('ss-big','How do we play?');
      action('🦆 vs 🌮  Two teams',{op:'mode',mode:'teams'},'ss-primary');
      action('🙋 Free-for-all',{op:'mode',mode:'solo'});
    }else if(v.kind==='pick'){
      if(v.twist)line('ss-eyebrow','Twist: '+v.twist);
      v.options.forEach((word,i)=>screen.append(el('button',{type:'button',class:'ss-word w'+i,onclick:()=>{
        for(const b of screen.querySelectorAll('button'))b.disabled=true;
        ctx.vibrate(25);ctx.send({phase:v.phase,op:'pick',i});
      }},el('span',{text:word}),el('b',{text:BASE[i]}))));
    }else if(v.kind==='guess'){
      screen.classList.add('ss-loud');
      line('ss-mega',v.got?'🙌':'📣');
      line('ss-big',v.got?'Somebody got it!':'What is it?!');
      line('ss-small',v.got?v.artist+' is picking who.':'Look at the TV and shout!');
    }else{
      line('ss-mega','✏️');line('ss-big',v.title);line('ss-small',v.sub);
    }
    ctx.root.replaceChildren(screen);
  }
  return {onView,destroy(){current?.destroy();}};
}

/* The animated how-to-play: a word, a drawing, the shouting, who got it, the points. */
export const tutorial={
  score:[{icon:'🙌',text:'Somebody gets it: artist and guesser both score',points:'+100'},{icon:'💪',text:'Harder words are worth more',points:'+200'},{icon:'⏱',text:'The points shrink every second'}],
  steps:[
    {say:'One of you gets a secret word.',ms:4300,draw(box,k){
      const w=['toaster','horse','haunted house'].map((t,i)=>k.el('div',{class:'ss-tw w'+i},k.el('span',{text:t}),k.el('b',{text:BASE[i]})));
      const f=k.phone(k.people[0],...w);f.classList.add('xl');box.append(f);
      k.at(1300,()=>k.tap(w[1],()=>{w[0].classList.add('no');w[2].classList.add('no');}));
    }},
    {say:'Draw it. No letters, no talking!',ms:6200,draw(box,k){
      const a=k.el('canvas',{width:350,height:250}),b=k.el('canvas',{width:1050,height:750}),f=k.phone(k.people[0],k.el('b',{text:'horse'}),k.el('div',{class:'ss-tpad'},a));
      f.classList.add('xl');box.append(f,k.el('div',{class:'ss-tarrow',text:'➜'}),k.el('div',{class:'ss-tsheet'},b));
      const x=ponyMarks(a),y=ponyMarks(b);x.forEach((m,i)=>k.at(250+i*260,()=>{m();y[i]();}));
    }},
    {say:'Everybody shouts guesses!',ms:4800,draw(box,k){
      const b=k.el('canvas',{width:1050,height:750});ponyMarks(b).forEach(m=>m());box.append(k.el('div',{class:'ss-tsheet'},b));
      [['A dog!',1,'l1'],['A sofa?!',3,'r1'],['A HORSE!',2,'r2']].forEach(([t,i,c],n)=>k.at(400+n*1100,()=>{const s=k.say(k.people[i],t);s.classList.add('ss-tshout',c);box.append(s);k.sound(n===2?'ding':'pop');}));
    }},
    {say:'The artist taps who got it.',ms:4300,draw(box,k){
      const n=k.people.slice(1).map(p=>k.el('div',{class:'ss-tw'},k.el('span',{text:p.avatar+' '+p.name}))),got=k.el('div',{class:'ss-tw go'},k.el('span',{text:'Someone got it!'})),f=k.phone(k.people[0],got);
      f.classList.add('xl');box.append(f);
      k.at(500,()=>k.tap(got,()=>k.at(350,()=>f.querySelector('.screen').replaceChildren(...n))));
      k.at(2300,()=>k.tap(n[1]));
    }},
    {say:'You both score. Faster pays more!',ms:5600,draw(box,k){
      const num=k.el('b',{text:'150'}),c=k.el('div',{class:'ss-crayon',style:{'--left':1}},k.el('span',{},num));
      const two=[0,2].map(i=>k.el('div',{class:'ss-tboth'},k.el('span',{class:'ss-face',style:{'--c':k.people[i].color},text:k.people[i].avatar}),k.el('b',{text:k.people[i].name})));
      box.append(two[0],c,two[1]);
      for(let i=1;i<=12;i++)k.at(300+i*160,()=>{const v=150-i*4;num.textContent=v;c.style.setProperty('--left',v/150);if(i%3===0)k.sound('tick');});
      k.at(2700,()=>{c.classList.add('stop');for(const t of two)k.points(t,'+102');k.sound('score');});
    }},
  ],
};
