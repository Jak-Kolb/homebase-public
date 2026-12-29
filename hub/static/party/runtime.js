// Party runtime: connections, timers, sounds, the TV app and the phone app. Games plug in through game.js.
import {el,chip,colorOf,avatarOf,makeKit,cleanDrawing,renderDrawing,randomDrawing} from './kit.js';
import {qr} from './qr.js';
import {Tutorial,makeFx} from './tutorial.js';
import {cover,LOOK} from './covers.js';
import {Lobby,showPodium,phoneShell,joinForm,reactRow,REACTIONS} from './shell.js';
const HERE=new URL('./',import.meta.url);
const store=(s,k,v)=>{try{if(v===undefined)return JSON.parse(s.getItem(k));if(v===null)s.removeItem(k);else s.setItem(k,JSON.stringify(v));}catch{return null;}};

/* ---- connections ---- */
export class WsConn{
  constructor(path){this.url=(location.protocol==='https:'?'wss://':'ws://')+location.host+path;this.n=0;this.dead=false;
    addEventListener('online',()=>this.kick());document.addEventListener('visibilitychange',()=>{if(!document.hidden)this.kick();});
    setInterval(()=>{if(this.up()){if(Date.now()-this.seen>40000)this.ws.close();else this.send({t:'ping'});}},15000);}
  start(){this.open();}
  up(){return this.ws&&this.ws.readyState===1;}
  kick(){if(this.dead)return;if(this.up()){this.send({t:'ping'});const s=Date.now();setTimeout(()=>{if(this.up()&&this.seen<s)this.ws.close();},3000);}else if(!this.ws||this.ws.readyState>1){clearTimeout(this.tm);this.open();}}
  open(){const ws=this.ws=new WebSocket(this.url);ws.onopen=()=>{if(ws!==this.ws)return;this.n=0;this.seen=Date.now();this.onopen?.();};
    ws.onmessage=e=>{if(ws!==this.ws)return;this.seen=Date.now();let m;try{m=JSON.parse(e.data);}catch{return;}if(m.t!=='pong')this.onmessage?.(m);};
    ws.onclose=e=>{if(ws!==this.ws||this.dead)return;this.onclose?.();if(e.code===4001){this.dead=true;this.onreplaced?.();return;}this.tm=setTimeout(()=>this.open(),Math.min(5000,400*2**this.n++)+Math.random()*300);};}
  send(m){if(this.up())this.ws.send(JSON.stringify(m));}
  revive(){this.dead=false;this.open();} // this tab takes the seat back after another tab took it
  stop(){this.dead=true;clearTimeout(this.tm);this.ws?.close();}
}
export class DevConn{ // dev.html plays the server over a BroadcastChannel
  constructor(room,who){this.ch=new BroadcastChannel('party-dev-'+room);this.who=who;this.ch.onmessage=e=>{if(e.data.to===who){if(e.data.m.t==='_drop')this.onclose?.();else if(e.data.m.t==='_up')this.onopen?.();else this.onmessage?.(e.data.m);}};}
  start(){setTimeout(()=>this.onopen?.(),50);}
  send(m){this.ch.postMessage({from:this.who,m});}
  stop(){this.ch.close();}
}

/* ---- sound ---- */
let AC=null,muted=false;
export function sound(name){if(muted)return;try{AC??=new (window.AudioContext||window.webkitAudioContext)();if(AC.state==='suspended')AC.resume();
  const t=AC.currentTime,n=(f,a,d,type='sine',v=.18,to)=>{const o=AC.createOscillator(),g=AC.createGain();o.type=type;o.frequency.setValueAtTime(f,t+a);if(to)o.frequency.exponentialRampToValueAtTime(to,t+a+d);
    g.gain.setValueAtTime(0,t+a);g.gain.linearRampToValueAtTime(v,t+a+.01);g.gain.exponentialRampToValueAtTime(.001,t+a+d);o.connect(g).connect(AC.destination);o.start(t+a);o.stop(t+a+d+.02);};
  ({tick:()=>n(900,0,.05,'square',.05),ding:()=>{n(880,0,.35);n(1320,.08,.4);},buzz:()=>{n(150,0,.4,'sawtooth',.14,90);},whoosh:()=>n(200,0,.35,'triangle',.16,900),pop:()=>n(420,0,.1,'sine',.2,820),
    turn:()=>{n(587,0,.12,'triangle',.18);n(880,.12,.3,'triangle',.18);},drum:()=>{for(let i=0;i<14;i++)n(110,i*.07,.08,'triangle',.05+i*.012,70);},reveal:()=>{n(140,0,.5,'triangle',.25,60);[523,784,1047].forEach(f=>n(f,.04,.6,'triangle',.1));},score:()=>[659,784,988].forEach((f,i)=>n(f,i*.07,.18,'triangle',.14)),win:()=>[523,523,523,698,880,784,880,1047].forEach((f,i)=>n(f,i*.12,i>6?.8:.18,'triangle',.18)),sad:()=>[392,370,349,311].forEach((f,i)=>n(f,i*.2,i>2?.6:.2,'triangle',.14)),
    boing:()=>{n(170,0,.16,'triangle',.3,640);[520,640,500,620,520].forEach((f,i)=>n(f,.15+i*.07,.09,'triangle',.16-.025*i,f*1.12));},thud:()=>{n(120,0,.28,'triangle',.45,38);n(60,0,.2,'square',.05,30);},
    crank:()=>{let a=0;[392,494,587,494,440,523,659,523,392,494,587,784,740,784,880,988].forEach((f,i)=>{n(f,a,.16,'square',.035);n(f*2,a,.12,'sine',.05);a+=.31-i*.009;});},
    fanfare:()=>[523,659,784,1047,784,1047].forEach((f,i)=>n(f,i*.13,i>3?.5:.16,'triangle',.18))}[name]||(()=>{}))();}catch{}}
const TUNE=[[0,7,12,7],[5,9,12,9],[9,12,16,12],[7,11,14,11]];let beat=0,nextAt=0; // soft lobby tune, one 8th note at a time
export function lobbyTune(){if(muted||!AC||AC.state!=='running')return;const t=AC.currentTime;if(nextAt<t)nextAt=t+.05;while(nextAt<t+.3){const bar=TUNE[Math.floor(beat/8)%4],i=beat%8,n=(f,d,type,v)=>{const o=AC.createOscillator(),g=AC.createGain();o.type=type;o.frequency.value=f;g.gain.setValueAtTime(v,nextAt);g.gain.exponentialRampToValueAtTime(.0005,nextAt+d);o.connect(g).connect(AC.destination);o.start(nextAt);o.stop(nextAt+d+.02);},hz=k=>261.63*2**(k/12);
  if(i%4===0)n(hz(bar[0]-24),.38,'triangle',.1);if(i%2||i===0||i===6)n(hz(bar[(i>>1)%4]+(i===7?12:0)),.22,'triangle',.035);if(i%2)n(6000,.03,'square',.004);beat++;nextAt+=.23;}}
export function audioContext(){try{return AC??=new (window.AudioContext||window.webkitAudioContext)();}catch{return null;}}

/* ---- timers run on a deadline, so a slow or hidden tab stays right ---- */
class Timers{constructor(){this.all=new Set();this.paused=false;}
  add(sec,fn){const T=this,ms=sec*1000;const t={total:ms,end:Date.now()+ms,left:ms,held:false,fn,
      remaining(){return Math.max(0,(t.held||T.paused?t.left:t.end-Date.now())/1000);},stop(){T.all.delete(t);},
      pause(){if(!t.held){if(!T.paused)t.left=t.end-Date.now();t.held=true;}},resume(){if(t.held){t.held=false;if(!T.paused)t.end=Date.now()+t.left;}}};
    if(T.paused)t.left=ms;T.all.add(t);return t;}
  pause(){if(this.paused)return;for(const t of this.all)if(!t.held)t.left=t.end-Date.now();this.paused=true;}
  resume(){if(!this.paused)return;this.paused=false;for(const t of this.all)if(!t.held)t.end=Date.now()+t.left;}
  run(){if(this.paused)return;for(const t of [...this.all])if(!t.held&&Date.now()>=t.end&&this.all.delete(t))t.fn();}
  clear(){this.all.clear();}
}
function css(id){const h=new URL(`games/${id}/style.css`,HERE).href;if(![...document.styleSheets].some(s=>s.href===h)&&!document.querySelector(`link[data-g="${id}"]`))document.head.append(el('link',{rel:'stylesheet',href:h,'data-g':id,media:'not all'}));}
// All games' styles load with the lobby, but only the game being played wears its own: two games may use the same class name.
const wear=id=>{for(const l of document.querySelectorAll('link[data-g]'))l.media=l.dataset.g===id?'all':'not all';};
const loadGame=id=>{if(!/^[a-z0-9-]{1,40}$/.test(id))throw Error('bad game id');css(id);return import(new URL(`games/${id}/game.js`,HERE).href).then(m=>({...m,meta:{...m.meta,...(NAMES[id]&&{title:NAMES[id]})}}));};
/* Timer length. A game marks a timer that waits for people with {think:true}; reveals keep their own time. */
const PACES={quick:1.5,long:3,off:0},PACE_TEXT={quick:'Quick timers',long:'Long timers',off:'No timers'},NO_LIMIT=900; // "off" still moves on after 15 minutes, so a room can't hang for ever
const doneOf=v=>v&&(v.s==='game'?v.v&&v.v.done:v.done),stampOf=v=>v&&(v.s==='game'?v.v&&v.v.phase:v.s);
let NAMES={},ICONS={}; // games.json "titles" wins over a game's own title
export const gameList=async()=>(await fetch(new URL('games.json',HERE),{cache:'no-cache'})).json();

const room=id=>document.documentElement.style.setProperty('--room',LOOK[id]?.room||''); // the colour behind everything
/* ================= TV ================= */
export class HostApp{
  constructor(app,conn,{joinUrl,only}={}){Object.assign(this,{app,conn,only,joinUrl:joinUrl||location.host+'/games/join',players:[],wins:{},screen:'lobby',locked:[],timers:new Timers(),games:[],queue:[],code:'----',doneBy:new Set()});
    this.pace=PACES[store(localStorage,'party:pace')]!=null?store(localStorage,'party:pace'):'long';
    document.documentElement.classList.add('tv');
    this.stage=el('div');this.bar=this.makeBar();this.ring=this.makeRing();app.append(this.stage,this.ring,this.bar);
    conn.onopen=()=>{this.toast('');conn.send({t:'open',hostToken:store(localStorage,'party:host')||undefined});};
    conn.onclose=()=>this.toast('Reconnecting…');
    conn.onreplaced=()=>{this.toast('');this.timers.pause();const n=el('div',{id:'paused'},el('button',{class:'big',type:'button',text:'Open in another tab. Use this one instead',onclick:()=>location.reload()}));this.app.append(n);};
    conn.onmessage=m=>this.on(m);
    setInterval(()=>this.loop(),100);
    let idle;const wake=()=>{this.bar.classList.remove('idle');clearTimeout(idle);idle=setTimeout(()=>this.bar.classList.add('idle'),3500);};addEventListener('mousemove',wake);addEventListener('keydown',wake);wake();
    addEventListener('keydown',e=>{if(e.key==='f'&&!/INPUT|TEXTAREA/.test(e.target.tagName))this.full();});
  }
  async start(){this.games=[];const list=await gameList();NAMES=list.titles||{};ICONS=list.icons||{};for(const id of list.games){if(this.only&&!this.only.includes(id))continue;try{this.games.push((await loadGame(id)).meta);}catch(e){console.error('game failed to load',id,e);}}
    this.pick=this.games[0]?.id;this.conn.start();}
  on(m){
    if(m.t==='room'){const fresh=!this.token||this.token!==m.hostToken;this.token=m.hostToken;store(localStorage,'party:host',m.hostToken);this.code=m.code;this.players=m.players||[];
      if(fresh&&!this.inst){const s=m.store;if(s&&s.screen==='game'&&s.gameId){this.wins=s.wins||{};this.resumeGame(s);}else if(s&&s.screen==='howto'&&s.gameId){this.wins=s.wins||{};this.lobby();this.begin(s.gameId).catch(e=>{console.error(e);this.lobby();});}else{if(s)this.wins=s.wins||{};this.lobby();}}
      else if(this.inst||this.screen!=='lobby')this.resendViews();else this.lobby();
      this.codeEl.textContent='Join code '+this.code;}
    else if(m.t==='players'){const n=this.players.length;const had=new Set(this.players.map(p=>p.id));this.players=m.players;if(m.players.length>n)sound(this.screen==='lobby'?'boing':'pop');
      if(this.screen==='lobby'){this.lobby();for(const p of this.players)if(!had.has(p.id))this.lob.join(p);}else{this.lateViews();if(this.inst)this.safe(()=>this.inst.onPlayers?.(this.gamePlayers()));this.checkDone();}}
    else if(m.t==='msg'&&this.screen==='lobby'){if(m.msg&&m.msg.wave)this.wave(m.from);}
    else if(m.t==='msg'&&m.msg&&m.msg.__react!=null)this.react(m.from,m.msg.__react);
    else if(m.t==='msg'&&m.msg&&m.msg.__done){if(!this.timers.paused)this.done(m.from,m.msg.p);}
    else if(m.t==='msg'){if(this.inst&&this.locked.includes(m.from)&&m.msg&&typeof m.msg==='object'){if(this.timers.paused)this.queue.push(m);else this.safe(()=>this.inst.onMessage(m.from,m.msg));}}
    else if(m.t==='error')this.toast(m.text||m.code);
  }
  wave(id){this.lob?.wave(id);}
  react(id,i){const p=this.players.find(p=>p.id===id),n=Date.now(),e=REACTIONS[i];if(!p||!e||n-((this.reacted??={})[id]||0)<350||this.app.querySelectorAll('.react').length>14)return;this.reacted[id]=n;
    const b=el('div',{class:'react',style:{'--c':colorOf(p),left:4+Math.random()*88+'%'}},el('span',{text:e}),el('i',{text:avatarOf(p)}));this.app.append(b);setTimeout(()=>b.remove(),2600);sound('pop');}
  think(sec){return this.pace==='off'?NO_LIMIT:sec*PACES[this.pace];}
  thinkTimer(sec,fn,base){const t=this.timers.add(sec,fn);t.base=base;this.thinkT=t;this.doneBy.clear();return t;}
  /* Done: the timer ends early once every connected phone that shows a Done button has pressed it. A game can take over with onDone(id). */
  done(id,stamp){const v=this.last?.[id];if(!doneOf(v)||String(stampOf(v))!==String(stamp)||this.doneBy.has(id))return;this.doneBy.add(id);sound('pop');
    if(v.s==='game'&&this.inst?.onDone&&this.safe(()=>this.inst.onDone(id)))return;this.checkDone();}
  checkDone(){const t=this.thinkT;if(!t||!this.timers.all.has(t)||this.timers.paused||this.inst?.onDone)return;const need=this.players.filter(p=>p.connected&&this.locked.includes(p.id)&&doneOf(this.last?.[p.id]));
    if(need.length&&need.every(p=>this.doneBy.has(p.id))&&this.timers.all.delete(t))t.fn();}
  setPace(){const k=Object.keys(PACES);this.pace=k[(k.indexOf(this.pace)+1)%k.length];store(localStorage,'party:pace',this.pace);this.paceB.textContent=PACE_TEXT[this.pace];const t=this.thinkT;
    if(t&&this.timers.all.has(t)){t.total=t.left=this.think(t.base||20)*1000;t.end=Date.now()+t.left;}if(this.screen==='lobby')this.lobby();}
  addMinute(){const t=this.shown;if(t&&this.timers.all.has(t)){t.end+=60000;t.left+=60000;t.total=Math.max(t.total,t.remaining()*1000);}}
  safe(fn){try{return fn();}catch(e){console.error(e);window.__partyErrors=(window.__partyErrors||0)+1;this.toast('Small hiccup in this game. Press Skip if it looks stuck.');}}
  toast(t){this.app.querySelector('#toast')?.remove();if(t){const n=el('div',{id:'toast',text:t});this.app.append(n);if(t!=='Reconnecting…')setTimeout(()=>n.remove(),5000);}}
  loop(){if(this.screen==='lobby')lobbyTune();this.safe(()=>this.timers.run());const t=this.shown;const on=t&&this.timers.all.has(t)&&t.remaining()<NO_LIMIT-240;this.ring.hidden=!on;
    if(on){const r=t.remaining(),s=Math.ceil(r);if(s!==this.lastS){this.lastS=s;this.ringN.textContent=s>99?Math.floor(s/60)+':'+String(s%60).padStart(2,'0'):s;this.ring.classList.toggle('wide',s>99);this.ring.classList.toggle('low',s<=5);if(s<=5&&s>0&&!this.timers.paused&&this.screen==='game')sound('tick');}
      this.ringC.setAttribute('stroke-dashoffset',String(283*(1-r*1000/t.total)));}}
  makeRing(){const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg'),c=document.createElementNS(ns,'circle');svg.setAttribute('viewBox','0 0 100 100');for(const [k,v] of Object.entries({cx:50,cy:50,r:45,fill:'none',stroke:'var(--accent)','stroke-width':8,'stroke-dasharray':283}))c.setAttribute(k,v);svg.append(c);this.ringC=c;this.ringN=el('span');return el('div',{id:'ring',hidden:true},svg,this.ringN);}
  makeBar(){this.codeEl=el('span',{class:'code'});this.paceB=el('button',{text:PACE_TEXT[this.pace],title:'Timer length',onclick:()=>this.setPace()});this.gameBtns=[el('button',{text:'Skip ⏭',onclick:()=>this.skip()}),el('button',{text:'+1 minute',onclick:()=>this.addMinute()}),this.pauseB=el('button',{text:'Pause',onclick:()=>this.pause()}),el('button',{text:'End game',onclick:e=>{const b=e.currentTarget;if(b.dataset.sure){this.lobby();delete b.dataset.sure;b.textContent='End game';}else{b.dataset.sure=1;b.textContent='Sure? Press again';setTimeout(()=>{delete b.dataset.sure;b.textContent='End game';},2500);}}})];
    return el('div',{id:'bar'},this.codeEl,...this.gameBtns,this.paceB,el('button',{text:'Sound on',onclick:e=>{muted=!muted;e.currentTarget.textContent=muted?'Sound off':'Sound on';if(AC)muted?AC.suspend():AC.resume();}}),el('button',{text:'Full screen',onclick:()=>this.full()}));}
  full(){document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen?.().catch(()=>{});}
  setScreen(s){this.screen=s;this.tut=null;this.shown=this.thinkT=null;this.timers.clear();this.timers.paused=false;this.queue=[];if(s!=='lobby')this.lob=null;this.app.dataset.screen=s;this.app.querySelector('#paused')?.remove();this.pauseB.textContent='Pause';for(const b of this.gameBtns)b.hidden=!(s==='game'||s==='howto');document.querySelector('#confetti')?.remove();}
  faces(ids){return ids.map(id=>this.players.find(p=>p.id===id)).filter(Boolean).slice(0,12).map(p=>({n:p.name,a:avatarOf(p),c:colorOf(p)}));}
  sound(name){sound(name);}
  waitStrip(root,ids){let w=root.querySelector(':scope>.waiting');if(!ids?.length){w?.remove();return;}const k=ids.join();if(w?.dataset.k===k)return;w?.remove();const f=this.faces(ids);w=el('div',{class:'waiting'},el('span',{class:'glass',text:'⏳'}),f.map(p=>el('span',{class:'av',style:{'--c':p.c},title:p.n,text:p.a})),f.length<4&&el('span',{text:f.map(p=>p.n).join(', ')}));w.dataset.k=k;root.append(w);}
  /* hud({round,of,who,verb,note}): top left in every game. who: the player whose turn it is. verb: what the room does now, one or two words. */
  hud(root,h){const k=h?JSON.stringify(h):'';let n=root.querySelector(':scope>.hud');if((n?.dataset.k||'')===k)return;const old=n?.dataset.k?JSON.parse(n.dataset.k):{};n?.remove();if(!h)return;const p=h.who&&this.players.find(p=>p.id===h.who);
    n=el('div',{class:'hud'+(old.who===h.who&&old.verb===h.verb?'':' new')},p&&el('span',{class:'av',style:{'--c':colorOf(p)},text:avatarOf(p)}),el('div',{},p&&el('div',{class:'nm',text:p.name}),h.verb&&el('div',{class:'verb',text:h.verb}),!!h.of&&el('div',{class:'pips'},Array.from({length:h.of},(_,i)=>el('i',{class:i+1<h.round?'was':i+1===h.round?'on':''})))));n.dataset.k=k;root.append(n);}
  gamePlayers(){return this.players.filter(p=>this.locked.includes(p.id)).map(p=>({...p,color:colorOf(p),avatar:avatarOf(p)}));}
  send(to,view){(this.last??={});if(to==='all'){for(const p of this.players)this.last[p.id]=view;}else this.last[to]=view;this.conn.send({t:'view',to,view});}
  resendViews(){for(const p of this.players)if(this.last?.[p.id])this.conn.send({t:'view',to:p.id,view:this.last[p.id]});this.lateViews();}
  lateViews(){for(const p of this.players)if(!this.locked.includes(p.id)&&!this.last?.[p.id])this.send(p.id,{s:'late',g:this.cur?.id,title:this.cur?.title||''});}
  store(){this.conn.send({t:'store',data:{screen:this.screen,gameId:this.cur?.id,locked:this.locked,wins:this.wins,last:this.last,snap:this.inst?this.safe(()=>this.inst.snapshot?.()):null}});}
  kill(){const i=this.inst;this.inst=null;if(i)this.safe(()=>i.destroy?.());}
  lobby(){
    if(this.screen!=='lobby'||this.inst||this.cur){this.kill();this.cur=null;this.locked=[];this.last={};this.setScreen('lobby');this.store();}
    else this.setScreen('lobby');
    document.documentElement.style.setProperty('--accent','#ffcb1f');room();
    for(const p of this.players)if(!this.last?.[p.id])this.send(p.id,{s:'lobby'});
    if(!this.lob){this.lob=new Lobby(this,{qr,sound,colorOf,avatarOf,paceText:()=>PACE_TEXT[this.pace]});this.stage.replaceChildren(this.lob.node);}
    this.lob.update(ICONS);
  }
  async begin(id){const mod=await loadGame(id);wear(id);this.kill();this.cur=mod.meta;this.mod=mod;this.locked=this.players.filter(p=>p.connected).slice(0,mod.meta.maxPlayers).map(p=>p.id);this.last={};this.setScreen('howto');room(id);
    document.documentElement.style.setProperty('--accent',mod.meta.accent||'#ffb400');sound('fanfare');
    this.send('all',{s:'look',g:id,title:mod.meta.title,done:'Got it, start!'});this.last={...this.last};for(const p of this.players)if(!this.locked.includes(p.id))this.send(p.id,{s:'late',g:id,title:mod.meta.title});this.store();
    if(mod.tutorial?.steps?.length){this.tut=new Tutorial(this,mod,{start:()=>this.play()});this.stage.replaceChildren(this.tut.node);const known=(this.taught??=new Set()).has(id);this.taught.add(id);this.replay(known);return;}
    this.stage.replaceChildren(el('div',{class:'fill howto'},el('h1',{text:mod.meta.title}),el('ol',{},mod.meta.howTo.map(t=>el('li',{text:t})))));
    this.shown=this.thinkTimer(this.think(13),()=>this.play(),13);}
  replay(short){if(this.screen!=='howto'||!this.tut)return;this.timers.clear();this.shown=null;this.thinkTimer((short?0:this.tut.total)+this.think(8),()=>this.play(),8);if(short)this.tut.end();else this.tut.play();}
  tutorialEnded(){const t=this.thinkT;if(t&&this.timers.all.has(t)){t.left=t.total=this.think(8)*1000;t.end=Date.now()+t.left;this.shown=t;}}
  play(){this.setScreen('game');this.make();this.safe(()=>this.inst.start());this.store();}
  make(){const root=el('div',{class:'g-'+this.cur.id,style:{position:'absolute',inset:'0',overflow:'hidden'}}),over=el('div',{class:'over g-'+this.cur.id});this.stage.replaceChildren(root,over);room(this.cur.id);
    const me=this,gid=this.cur.id;let alive=true;
    const ctx={root,players:()=>me.gamePlayers(),setView:(to,view)=>{if(!alive)return;const env={s:'game',g:gid,v:Array.isArray(view?.waitFor)?{...view,waitFor:me.faces(view.waitFor)}:view};if(to==='all'){for(const id of me.locked)me.send(id,env);}else if(me.locked.includes(to))me.send(to,env);},
      think:sec=>me.think(sec), // the length of a wait for people, as the TV is set
      timer:(sec,fn,{show=true,think=false}={})=>{const go=()=>{if(alive)me.safe(fn);},t=think?me.thinkTimer(think==='set'||me.restoring?sec:me.think(sec),go,think==='set'?0:sec):me.timers.add(sec,go);if(show)me.shown=t;return t;},
      sound,audioContext,fx:makeFx(me,over),waitFor:ids=>{if(alive)me.waitStrip(over,ids);},hud:h=>{if(alive)me.hud(over,h);},save:()=>{if(alive)me.store();},rng:()=>Math.random(),shuffle:a=>{a=[...a];for(let i=a.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[a[i],a[j]]=[a[j],a[i]];}return a;},
      end:scores=>{if(alive){alive=false;me.podium(scores);}},kit:{el,chip,renderDrawing,cleanDrawing,randomDrawing}};
    this.inst=this.safe(()=>this.mod.createHost(ctx))||{start(){},onMessage(){}};}
  async resumeGame(s){try{this.mod=await loadGame(s.gameId);wear(s.gameId);this.cur=this.mod.meta;this.locked=s.locked||[];this.last=s.last||{};this.setScreen('game');document.documentElement.style.setProperty('--accent',this.cur.accent||'#ffb400');this.make();if(s.snap&&this.inst.restore){this.restoring=true;this.safe(()=>this.inst.restore(s.snap));this.restoring=false;}else this.safe(()=>this.inst.start());}catch(e){console.error(e);this.screen='x';this.lobby();}}
  skip(){if(this.timers.paused)this.pause();if(this.screen==='howto'){if(this.tut&&this.tut.i<this.tut.t.steps.length)this.tut.go(this.tut.t.steps.length);else this.play();return;}if(this.inst)this.safe(()=>this.inst.skip?.());}
  pause(){const p=this.timers.paused;if(p){this.timers.resume();this.app.querySelector('#paused')?.remove();this.pauseB.textContent='Pause';if(this.inst)this.safe(()=>this.inst.resume?.());for(const m of this.queue.splice(0))if(this.inst)this.safe(()=>this.inst.onMessage(m.from,m.msg));this.checkDone();}
    else{this.timers.pause();this.app.append(el('div',{id:'paused',text:'Paused'}));this.pauseB.textContent='Resume';if(this.inst)this.safe(()=>this.inst.pause?.());}}
  podium(scores){const by=new Map((scores||[]).map(s=>[s.playerId,s]));const rows=this.gamePlayers().map(p=>({p,score:Number(by.get(p.id)?.score)||0,note:by.get(p.id)?.note})).sort((a,b)=>b.score-a.score);
    let rank=0;rows.forEach((r,i)=>{if(!i||r.score<rows[i-1].score)rank=i+1;r.rank=rank;});for(const r of rows)if(r.rank===1)this.wins[r.p.id]=(this.wins[r.p.id]||0)+1;
    const id=this.cur.id,title=this.cur.title;this.kill();this.setScreen('podium');room();document.documentElement.style.setProperty('--accent','#ffcb1f');
    const over=r=>this.send(r.p.id,{s:'over',rank:r.rank,score:r.score,of:rows.length,note:r.note,name:r.p.name});
    for(const r of rows)this.send(r.p.id,{s:'drum'});
    this.stage.replaceChildren(showPodium(this,rows,{id,title,over,sound}));this.store();}
  confetti(){if(matchMedia('(prefers-reduced-motion:reduce)').matches)return;const c=el('canvas',{id:'confetti'});document.body.append(c);c.width=innerWidth;c.height=innerHeight;const g=c.getContext('2d');const b=Array.from({length:160},()=>({x:Math.random()*c.width,y:-Math.random()*c.height,v:2+Math.random()*4,r:Math.random()*6,c:`hsl(${Math.random()*360} 90% 60%)`}));const t0=Date.now();
    const f=()=>{if(!c.isConnected)return;if(Date.now()-t0>7000)return c.remove();g.clearRect(0,0,c.width,c.height);for(const p of b){p.y+=p.v;p.x+=Math.sin(p.y/40);p.r+=.1;g.save();g.translate(p.x,p.y);g.rotate(p.r);g.fillStyle=p.c;g.fillRect(-6,-4,12,8);g.restore();}requestAnimationFrame(f);};f();}
}

/* ================= phone ================= */
export class PhoneApp{
  constructor(app,conn,{code='',name='',auto=false,bot=false,seatKey='party:seat'}={}){Object.assign(this,{app,conn,code,auto,bot,seatKey});document.documentElement.classList.add('phone');
    const s=store(localStorage,seatKey)||{};this.seat=s;this.name=name||s.name||'';if(!code&&s.code)this.code=s.code;this.want=!!(auto||(s.token&&(!code||code===s.code)));
    conn.onopen=()=>{this.up=true;this.status();if(this.want)this.join(!this.joined);else if(!this.joined)this.form();};conn.onclose=()=>{this.up=false;this.status();};conn.onmessage=m=>this.on(m);
    conn.onreplaced=()=>{this.joined=false;this.kill();this.app.replaceChildren(el('div',{class:'k mid'},el('div',{class:'emoji',text:'📱'}),el('h2',{text:'You have the game open in another tab'}),el('button',{class:'go',type:'button',text:'Play here instead',onclick:()=>{this.want=true;conn.revive();}})));};
    document.addEventListener('visibilitychange',()=>{if(!document.hidden&&this.joined)this.awake();});}
  start(){if(!this.want)this.form();else this.app.replaceChildren(el('div',{class:'k mid'},el('h2',{text:'Joining…'})));this.conn.start();}
  async awake(){try{this.wl=await navigator.wakeLock?.request('screen');}catch{}}
  join(){this.want=true;this.conn.send({t:'join',code:this.code,name:this.name,token:this.seat.code===this.code?this.seat.token:undefined});}
  form(err,askCode){this.joined=false;this.view=null;this.kill();
    this.app.replaceChildren(joinForm({code:this.code,name:this.name,err,askCode,submit:(code,name)=>{this.code=code;this.name=name;this.awake();if(this.up)this.join();else this.want=true;},other:()=>this.form('',true)}));}
  status(){if(this.st)this.st.textContent=this.up?(this.hostUp===false?'TV is reconnecting…':''):'Reconnecting…';}
  on(m){
    if(m.t==='joined'){this.me={...m.me,color:colorOf(m.me),avatar:avatarOf(m.me)};this.name=m.me.name;this.seat={code:this.code,name:this.name,token:m.token};store(localStorage,this.seatKey,this.seat);
      if(!this.joined){this.joined=true;this.st=el('span',{class:'st'});this.game=el('div',{id:'game'});this.app.replaceChildren(el('div',{class:'me',style:{'--c':this.me.color}},el('span',{class:'av',text:this.me.avatar}),el('span',{text:this.me.name}),this.st),this.game);this.kit=makeKit(this.game,ms=>this.vib(ms));this.awake();}
      this.hostUp=m.host!==false;this.status();this.show(m.view||{s:'lobby'});}
    else if(m.t==='view')this.show(m.view);
    else if(m.t==='host'){this.hostUp=m.connected;this.status();}
    else if(m.t==='kicked'||m.t==='closed'){this.want=false;this.seat={name:this.name};store(localStorage,this.seatKey,this.seat);this.code=m.t==='closed'?'':this.code;this.form(m.t==='closed'?'That room has closed. Look for a new code on the TV.':'You were removed from the room.');}
    else if(m.t==='error'){if(this.joined&&!['bad_code','closed','full'].includes(m.code))return;const had=this.seat.token;this.want=false;if(m.code==='bad_code'||m.code==='closed'){this.seat={name:this.name};store(localStorage,this.seatKey,this.seat);}
      if(m.code==='bad_code'||m.code==='closed')this.code='';this.form(m.code==='bad_code'&&had?'That game has ended. Enter the new code on the TV.':{bad_code:"That code isn't right. Check the TV.",full:'This room is full.',slow_down:'Too many tries. Wait a minute, then try again.',bad_name:'Try a different name.',closed:'That room has closed.'}[m.code]||m.text||'Something went wrong. Try again.');}
  }
  vib(ms){try{navigator.vibrate?.(ms);}catch{}}
  doneBar(){const v=this.view,label=this.joined&&doneOf(v),stamp=String(stampOf(v));let b=this.app.querySelector('.donebar');if(!label){b?.remove();return;}
    if(b&&b.dataset.k===stamp+label)return;b?.remove();const pressed=this.donePressed===stamp;
    const go=el('button',{class:'go',type:'button',text:pressed?'✓ Done':label,disabled:pressed,onclick:()=>{this.donePressed=stamp;go.disabled=true;go.textContent='✓ Done';this.vib(30);this.conn.send({t:'msg',msg:{__done:1,p:stamp}});}});
    b=el('div',{class:'donebar'},go);b.dataset.k=stamp+label;this.app.append(b);}
  /* turn: {icon,text,you} says what this phone does now. waitFor: the people everyone waits for. The game never draws these itself. */
  strips(){const v=this.view?.s==='game'?this.view.v:null,t=this.joined&&v?.turn,w=this.joined&&v?.waitFor;let a=this.app.querySelector('.turn'),b=this.app.querySelector('.waitfor');
    const k=t?JSON.stringify(t):'';if((a?.dataset.k||'')!==k){a?.remove();if(t){a=el('div',{class:'turn'+(t.you?' you':'')},t.icon&&el('i',{text:t.icon}),el('span',{text:t.text}));a.dataset.k=k;this.app.querySelector('.me').after(a);if(t.you){this.vib([60,60,60]);sound('turn');}}}
    const j=w?.length?JSON.stringify(w):'';if((b?.dataset.k||'')!==j){b?.remove();if(j){b=el('div',{class:'waitfor'},el('span',{class:'glass',text:'⏳'}),w.map(p=>el('span',{class:'av',style:{'--c':p.c},text:p.a})),w.length<3&&el('span',{text:w.map(p=>p.n).join(' and ')}));b.dataset.k=j;this.game.after(b);}}
    let c=this.app.querySelector('.reacts');if(!(this.joined&&v?.react))c?.remove();else if(!c){c=reactRow(this);(this.app.querySelector('.waitfor')||this.game).after(c);}}
  kill(){this.drawn=null;clearInterval(this.botT);const i=this.inst;this.inst=null;this.gid=null;try{i?.destroy?.();}catch(e){console.error(e);}}
  async show(v){if(!v||!this.game)return;this.view=v;this.doneBar();this.strips();
    if(v.s!=='game'){this.kill();if(this.shownS!==v.s)this.kit.reset();this.shownS=v.s;document.documentElement.style.setProperty('--accent','#ffcb1f');room(v.g);
      phoneShell(this,v,{sound,send:m=>this.conn.send({t:'msg',msg:m})});return;}
    this.shownS='game';
    if(this.gid!==v.g){this.kill();this.gid=v.g;this.kit.reset();let mod;try{mod=await loadGame(v.g);wear(v.g);}catch(e){console.error(e);this.gid=null;this.kit.wait('Could not load the game','Pull down to refresh, or reopen the page.','⚠️');return;}
      if(this.gid!==v.g)return;this.game.className='g-'+v.g;room(v.g);document.documentElement.style.setProperty('--accent',mod.meta.accent||'#ffb400');
      const ctx={root:this.game,me:this.me,send:m=>this.conn.send({t:'msg',msg:m}),vibrate:ms=>this.vib(ms),kit:Object.assign(this.kit,{el,chip,renderDrawing,randomDrawing}),sound,audioContext};
      try{this.inst=mod.createPlayer(ctx);}catch(e){console.error(e);window.__partyErrors=(window.__partyErrors||0)+1;}
      if(this.bot&&mod.bot)this.botT=setInterval(()=>{if(this.view?.s!=='game')return;if(doneOf(this.view)&&Math.random()<.25&&this.donePressed!==String(stampOf(this.view)))this.app.querySelector('.donebar .go')?.click();const m=mod.bot(this.view.v,Math.random,this.me);if(m)this.conn.send({t:'msg',msg:m});},700+Math.random()*1500);}
    if(this.inst&&this.view.s==='game')try{const {waitFor,...core}=this.view.v||{},k=JSON.stringify(core);if(k!==this.drawn||!this.game.childElementCount){this.drawn=k;this.inst.onView(this.view.v);}}catch(e){console.error(e);window.__partyErrors=(window.__partyErrors||0)+1;}
  }
}
