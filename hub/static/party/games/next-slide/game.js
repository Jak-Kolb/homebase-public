// The host owns the deck, the clock and the scores. Only slide IDs leave the TV.
import {titles, lines, questions, awards} from './content.js';
import {pictures} from './art.js';
import {stage, controller, demo} from './stage.js';

export const meta={
  id:'next-slide',title:'Next Slide, Please',tagline:'Give the keynote. Nobody gave you the slides.',
  minPlayers:3,maxPlayers:8,minutes:10,accent:'#ffce56',
  howTo:['Pick a title. When you’re on stage, explain every picture and read every line aloud.',
    'Your assistant secretly chooses what comes next. Six slides. No rehearsals.',
    'Everyone else, react on your phones! The speaker scores and the assistant earns a third.']
};
const ids=(prefix,list)=>list.map((_,i)=>prefix+i);
const library={h:ids('h',titles),p:ids('p',pictures),t:ids('t',lines),q:ids('q',questions)};
const valid=(i,n)=>Number.isInteger(i)&&i>=0&&i<n;

export function createHost(ctx){
  let S,clock,grace,tv,closed=false,paused=false;
  const DO={h:'You’re on! Say your title',p:'Explain this picture!',t:'Read it. Explain it!',q:'Ask this, then answer it!'};
  const person=id=>ctx.players().find(p=>p.id===id);
  const online=id=>!!person(id)?.connected;
  const name=id=>person(id)?.name||'Guest';
  const phase=()=>S.game+'-'+S.phase;
  const live=()=>S.step==='slide'||S.step==='title';
  const spent=()=>Math.max(0,S.limit-clock.remaining());
  const done=()=>S.order.every(id=>!online(id)||S.picks[id]);
  const send=(id,kind,data={})=>ctx.setView(id,{phase:phase(),kind,...data});
  const snapshot=()=>({S,left:clock.remaining(),grace:grace?.remaining(),saved:paused?null:Date.now()});

  // Don't recycle anything projected. Within a talk even rejected previews stay out.
  function deal(type){
    const pool=ctx.shuffle(library[type].filter(id=>!S.used.includes(id)&&!S.offered.includes(id)));
    if(pool.length<3)pool.push(...ctx.shuffle(library[type].filter(id=>S.used.includes(id)&&!S.offered.includes(id))));
    const options=pool.slice(0,3);
    S.offered.push(...options);
    return options;
  }
  function view(id){
    if(S.step==='titles'){
      if(S.picks[id])send(id,'wait',{current:S.picks[id],react:true,turn:{icon:'✓',text:'Your talk is ready'},waitFor:S.order.filter(x=>online(x)&&!S.picks[x])});
      else send(id,'titles',{options:S.choices[id],turn:{icon:'🎤',text:'Pick your talk',you:true}});
      return;
    }
    const common={speaker:name(S.speaker),slide:S.slide};
    if(S.step==='recap'){
      send(id,'recap',{...common,current:S.best.id,points:id===S.speaker?S.points:id===S.assistant?S.support:0,role:id===S.speaker?'speaker':id===S.assistant?'assistant':'audience',react:true,turn:{icon:'👀',text:'The excitement report'}});
    }else if(id===S.speaker){
      send(id,'speaker',{...common,current:S.current,title:S.picks[id],done:S.slide===6?'Thank you, goodbye!':'Next slide, please!',turn:{icon:'🎤',text:DO[S.current[0]],you:true}});
    }else if(id===S.assistant){
      send(id,'assistant',{...common,options:S.options,pending:S.pending!==null,chosen:S.pending,turn:S.pending===null?{icon:'🤫',text:S.slide===6?'End the talk when it’s time':'Pick the next slide',you:true}:{icon:'✓',text:'Slide loaded'}});
    }else send(id,'audience',{...common,turn:{icon:'👏',text:S.slide?'React to the talk!':'Get ready to react',you:!!S.slide}});
  }
  function render(){
    tv=stage(ctx,S,name,online);
    for(const id of S.order)view(id);
  }
  function watchSpeaker(left=9){
    if(!live()||online(S.speaker)){grace?.stop();grace=null;}
    else if(!grace)grace=ctx.timer(left,()=>{
      grace=null;
      if(!closed&&live()&&!online(S.speaker))nextTalk();
    },{show:false});
  }
  function arm(sec,think){   // slides and titles wait for people, so they follow the TV's timer setting
    clock?.stop();clock=ctx.timer(Math.max(.05,sec),advance,{think:think&&'set'});
  }
  function enter(step,sec){
    const think=step==='titles'||step==='slide';
    S.step=step;S.phase++;S.limit=think?ctx.think(sec):sec;
    arm(S.limit,think);watchSpeaker();render();ctx.save();
  }
  function chooseTitles(){
    S.offered=[];S.choices={};S.picks={};
    for(const id of S.order)S.choices[id]=deal('h');
    enter('titles',15);
  }
  function startLap(){
    S.lap++;
    for(const id of S.order){
      S.picks[id]??=S.choices[id][0];
      S.used.push(S.picks[id]);
    }
    nextTalk();
  }
  function nextTalk(){
    grace?.stop();grace=null;
    const n=S.order.length;
    while(++S.turn<S.total){
      if(S.turn===n&&S.lap===1){
        S.turn--;return chooseTitles();
      }
      if(online(S.order[S.turn%n]))break;
    }
    if(S.turn>=S.total)return finish();
    S.speaker=S.order[S.turn%n];
    const offset=S.turn<n?1:n-1;
    S.assistant=S.order[(S.turn+offset)%n];
    if(!online(S.assistant))S.assistant=S.order.find(id=>id!==S.speaker&&online(id))||S.assistant;
    S.audience=S.order.filter(id=>id!==S.speaker&&id!==S.assistant);
    S.seats=Math.max(1,S.audience.filter(online).length);
    S.current=S.picks[S.speaker];S.slide=0;
    S.pattern=ctx.rng()<.5?'ptptpq':'tpptpq';
    S.offered=[];S.options=deal(S.pattern[0]);S.pending=null;
    S.timeline=[];S.reactionAt={};S.totalClaps=0;S.elapsed=0;S.lastSound=-1;
    ctx.sound('fanfare');enter('title',9);
    ctx.fx?.splash({title:name(S.speaker)+' speaks!',sub:name(S.assistant)+' picks the slides',people:[person(S.speaker)].filter(Boolean),tone:'#ffce56',ms:2000});
  }
  function project(){
    S.current=S.options[S.pending??0];S.used.push(S.current);
    S.slide++;S.pending=null;
    S.timeline.push({id:S.current,start:S.elapsed,bins:[],hits:0});
    S.options=S.slide===6?[]:deal(S.pattern[S.slide]);
    ctx.sound('thud');enter('slide',14);
  }
  function recap(){
    // Rank by a three-second burst rather than giving the longest slide an advantage.
    S.best={id:S.timeline[0].id,at:0,hits:0};
    for(const page of S.timeline){
      for(let j=0;j<page.bins.length;j++){
        const hits=page.bins.slice(Math.max(0,j-2),j+1).reduce((a,b)=>a+(b||0),0);
        if(hits>S.best.hits)S.best={id:page.id,at:page.start+j,hits};
      }
    }
    // Excitement is reactions per seat per second, so a long talk doesn't pay more than a short one.
    S.support=Math.min(100,Math.round(100*S.totalClaps/S.seats/Math.max(20,S.elapsed)));S.points=3*S.support;
    S.scores[S.speaker]+=S.points;S.scores[S.assistant]+=S.support;
    const picture=S.timeline.filter(p=>p.id[0]==='p').sort((a,b)=>b.hits-a.hits)[0];
    const label=pictures[Number(picture.id.slice(1))];
    if(label.length<=27)S.notes[S.speaker]='Best use of '+label;
    ctx.sound('drum');enter('recap',11);
  }
  function finish(){
    closed=true;clock.stop();grace?.stop();
    ctx.end(S.order.map(playerId=>({playerId,score:S.scores[playerId],note:S.notes[playerId]})));
  }
  function advance(){
    if(closed)return;
    if(S.step==='titles')return startLap();
    if(S.step==='recap')return nextTalk();
    if(S.step==='slide')S.elapsed+=spent();
    if(S.slide===6)recap();else project();
  }
  function react(id,i){
    if(S.step!=='slide'||!S.audience.includes(id)||!valid(i,4))return;
    const now=S.elapsed+spent();
    if(now-(S.reactionAt[id]??-2)<1)return;
    S.reactionAt[id]=now;
    const page=S.timeline.at(-1),sec=Math.floor(spent());
    page.bins[sec]=(page.bins[sec]||0)+1;page.hits++;S.totalClaps++;
    tv.react(i,now,id);
    if(now-S.lastSound>=.28){ctx.sound(['pop','whoosh','ding','pop'][i]);S.lastSound=now;}
    ctx.save();
  }
  function onMessage(id,m){
    if(closed||paused||!m||m.phase!==phase()||!clock.remaining()||!S.order.includes(id)||!online(id))return;
    if(S.step==='titles'){
      if(m.op!=='title'||!valid(m.i,3)||S.picks[id])return;
      S.picks[id]=S.choices[id][m.i];
      ctx.sound('pop');
      if(done())startLap();
      else{view(id);tv.checkIn();ctx.save();}
      return;
    }
    if(!live())return;
    if(m.op==='react')return react(id,m.i);
    if(id!==S.assistant||m.op!=='next'||S.pending!==null||!valid(m.i,S.slide===6?1:3))return;
    S.pending=m.i;
    const seen=spent();
    if(seen>=6)return advance();
    // Lock an early choice, but leave the speaker six uninterrupted seconds.
    if(S.limit>6){S.limit=6;arm(6-seen);}
    view(id);ctx.save();
  }
  return {
    start(){
      const order=ctx.shuffle(ctx.players().map(p=>p.id)),notes={},scores={},badges=ctx.shuffle(awards);
      order.forEach((id,i)=>{notes[id]=badges[i];scores[id]=0;});
      S={game:Math.floor(ctx.rng()*1e9),phase:0,turn:-1,lap:0,order,notes,scores,used:[],
         total:order.length*(order.length<=4?2:1)};
      chooseTitles();
    },
    onMessage,
    onPlayers(){
      if(closed)return;
      if(S.step==='titles'&&done())return startLap();
      watchSpeaker();render();ctx.save();
    },
    onDone(id){   // the speaker says it out loud and presses it
      if(live()&&id===S.speaker){ctx.sound('whoosh');advance();}
      return true;
    },
    skip:advance,
    pause(){paused=true;ctx.save();},resume(){paused=false;ctx.save();},
    snapshot,
    restore(data){
      S=data.S;
      const elapsed=data.saved==null?0:Math.max(0,(Date.now()-data.saved)/1000);
      arm(data.left-elapsed,S.step==='titles'||S.step==='slide');watchSpeaker(Math.max(.1,(data.grace??9)-elapsed));render();ctx.save();
    },
    destroy(){closed=true;clock?.stop();grace?.stop();}
  };
}

export const createPlayer=controller;
export const tutorial=demo;
export function bot(v,rng){
  if(v.kind==='titles')return {phase:v.phase,op:'title',i:Math.floor(rng()*3)};
  if(v.kind==='assistant'&&!v.pending&&rng()<.32)
    return {phase:v.phase,op:'next',i:v.slide===6?0:Math.floor(rng()*3)};
  if(v.kind==='audience'&&v.slide&&rng()<.75)return {phase:v.phase,op:'react',i:Math.floor(rng()*4)};
  return null;
}
