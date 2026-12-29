// The toy box: lobby, winner screen, and the phone screens around a game. Players' animals live in a painted toy box.
import {el} from './kit.js';
import {cover,lettering} from './covers.js';
const calm=()=>matchMedia('(prefers-reduced-motion:reduce)').matches;
const num=n=>Number(n||0).toLocaleString('en-US').replace('-','−');
// an animal on a spring in a box with a crank. .open lets it out.
const jack=(face,color)=>el('div',{class:'jack',style:{'--c':color}},el('div',{class:'spring'}),el('div',{class:'head'},face),el('div',{class:'lid'}),el('div',{class:'crate'},el('span',{text:'?'})),el('div',{class:'crank'},el('i')));

/* ================= lobby ================= */
export class Lobby{
  constructor(app,t){Object.assign(this,{app,t,line:[],busy:false,toys:new Map()});
    this.qr=el('canvas');this.code=el('div',{class:'code'});this.url=el('div',{class:'url'});this.box=el('div',{class:'toys'});this.shelf=el('div',{class:'shelf'});this.big=el('div',{class:'chosen'});this.pop=el('div',{class:'joined'});
    this.node=el('div',{class:'lobby'},el('div',{class:'room'}),
      el('div',{class:'join'},el('div',{class:'scan'},el('span',{text:'📱'}),el('b',{text:'Scan to play'})),el('div',{class:'qr'},this.qr),this.url,this.code),
      this.big,this.shelf,this.pop,this.box,el('div',{class:'boxfront'}));}
  update(icons){const {app,t}=this,{players,games,wins}=app,on=players.filter(p=>p.connected).length;
    if(this.shown!==app.code){this.shown=app.code;t.qr(this.qr,location.protocol+'//'+app.joinUrl+'?code='+app.code);this.url.replaceChildren(...app.joinUrl.split(/(?=\/)/).flatMap(x=>[x,el('wbr')]));this.code.replaceChildren(...String(app.code).split('').map(c=>el('b',{text:c})));}
    // the chosen game
    const g=games.find(x=>x.id===app.pick),short=g?Math.max(0,g.minPlayers-on):0,ok=g&&!short&&on<=g.maxPlayers,k=JSON.stringify([app.pick,on,t.paceText(),games.length]);
    if(k!==this.bigK){const same=this.bigPick===app.pick;this.bigK=k;this.bigPick=app.pick;
      this.big.replaceChildren(...(g?[el('div',{class:'poster'+(same?'':' new')},cover(g.id,icons[g.id]),lettering(g.id,g.title)),el('p',{class:'tag',text:g.tagline}),
        el('div',{class:'facts'},el('span',{text:`👥 ${g.minPlayers} to ${g.maxPlayers}`}),el('span',{text:`${g.minutes||10} min`}),el('button',{class:'pace',type:'button',text:'⏱ '+t.paceText(),onclick:()=>app.setPace()})),
        el('button',{class:'big',type:'button',disabled:!ok,onclick:()=>app.begin(g.id)},...(ok?['▶ Play']:short?[`${short} more to play`,...Array.from({length:short},()=>el('i',{class:'empty'}))]:[`At most ${g.maxPlayers} players`]))]:[el('p',{class:'tag',text:'No games installed'})]));}
    // the other boxes on the shelf
    if(!this.shelf.childElementCount&&games.length>1)this.shelf.append(...games.map(x=>el('button',{class:'cardgame',type:'button','data-id':x.id,onclick:()=>{app.pick=x.id;t.sound('pop');app.lobby();}},cover(x.id,icons[x.id],true),el('b',{text:x.title}))));
    this.node.classList.toggle('single',games.length<2);
    for(const c of this.shelf.children)c.setAttribute('aria-pressed',String(c.dataset.id===app.pick));
    // the toys: one per player, kept between updates so nobody jumps for no reason
    for(const [id,n] of this.toys)if(!players.some(p=>p.id===id)){n.remove();this.toys.delete(id);}
    for(const p of players){let n=this.toys.get(p.id);if(!n){n=el('button',{class:'toy',type:'button','data-id':p.id,title:'Click twice to remove'},el('span',{class:'av'}),el('b',{class:'nm'}));this.toys.set(p.id,n);
        n.addEventListener('click',()=>{if(n.dataset.sure)app.conn.send({t:'kick',id:p.id});else{n.dataset.sure=1;n.querySelector('.nm').textContent='Remove?';setTimeout(()=>{delete n.dataset.sure;if(n.isConnected)app.lobby();},2500);}});}
      this.box.append(n);n.style.setProperty('--c',t.colorOf(p));n.classList.toggle('off',!p.connected);n.firstChild.textContent=t.avatarOf(p);if(wins[p.id])n.firstChild.append(el('i',{class:'crown',text:'👑'+(wins[p.id]>1?wins[p.id]:'')}));if(!n.dataset.sure)n.querySelector('.nm').textContent=p.name;}
    this.box.style.setProperty('--n',Math.max(players.length,3));this.box.classList.toggle('two',players.length>5);
    let e=this.box.querySelector('.nobody');if(players.length)e?.remove();else if(!e)this.box.append(el('div',{class:'nobody'},['🦊','🐼','🐸'].map(a=>el('span',{text:a}))));}
  // somebody new: their animal shoots out of the box with their name, then drops in with the others
  join(p){const n=this.toys.get(p.id);if(calm()||!n)return;n.classList.add('hidden');this.line.push([p,n]);if(!this.busy)this.next();}
  next(){const x=this.line.shift();if(!x||!this.node.isConnected){this.busy=false;for(const [,n] of this.line)n.classList.remove('hidden');return;}this.busy=true;const [p,n]=x,ms=this.line.length>1?750:1500;
    const s=el('div',{class:'hello',style:{'--c':this.t.colorOf(p),'--ms':ms+'ms','--f':Math.min(9,96/(p.name.length+1)).toFixed(2)+'rem'}},el('span',{class:'av',text:this.t.avatarOf(p)}),el('b',{text:p.name+'!'}));this.pop.replaceChildren(s);this.t.sound('boing');
    setTimeout(()=>{s.remove();n.classList.remove('hidden');n.classList.remove('land');void n.offsetWidth;n.classList.add('land');this.t.sound('thud');this.next();},ms);}
  wave(id){const c=this.toys.get(id)?.firstChild;if(!c)return;this.t.sound('pop');const side=Math.random()<.5?-1:1;c.animate([{transform:'none'},{transform:`translateY(-7rem) rotate(${side*14}deg) scale(1.15)`,easing:'ease-in'},{transform:'translateY(.8rem) scale(1.12,.86)'},{transform:'none'}],{duration:560,easing:'ease-out'});}
}

/* ================= winner ================= */
/* 4th and lower at once, then third, second, a crank tune, and the winner jumps out of the box. Phones hear it at the same moment. */
export function showPodium(app,rows,{id,title,over,sound}){
  const top=rows.slice(0,3),rest=rows.slice(3),order=[top[1],top[0],top[2]].filter(Boolean),winners=rows.filter(r=>r.rank===1),many=winners.length>1;
  const head=el('h1',{text:'Who won?'}),cols=new Map();
  const col=r=>{const pts=el('b',{class:'pts',text:num(r.score)}),box=r.rank===1&&jack(el('span',{class:'av',text:r.p.avatar}),r.p.color);
    const n=el('div',{class:'col r'+r.rank,style:{'--c':r.p.color}},el('div',{class:'top'},box||el('span',{class:'av',text:r.p.avatar}),el('b',{class:'nm',text:r.p.name}),pts),el('div',{class:'block'},el('i',{text:r.rank}),el('p',{},r.rank===1&&el('b',{class:many&&r.p.name.length>10?'long':'',text:many?r.p.name:num(r.score)}),r.rank===1&&many?num(r.score):r.note&&el('span',{class:'note'+(r.note.length>22?' long':''),text:r.note}))));cols.set(r,{n,box,pts});return n;};
  const acts=el('div',{class:'acts'},el('button',{class:'big',type:'button',text:'Another game',onclick:()=>app.lobby()}),el('button',{class:'ghost',type:'button',text:'↻ Play again',onclick:()=>app.begin(id)}));
  const node=el('div',{class:'podium wait'+(many?' tie':'')},el('div',{class:'room'}),el('div',{class:'rays'}),head,el('div',{class:'cols'},order.map(col)),el('div',{class:'rest'+(rest.length>6?' many':'')},rest.map(r=>el('div',{class:'also',style:{'--c':r.p.color}},el('i',{text:r.rank}),el('span',{class:'av',text:r.p.avatar}),el('b',{text:r.p.name}),el('span',{text:num(r.score)})))),acts);
  const show=r=>{cols.get(r)?.n.classList.add('in');over(r);};
  let done=false;
  const pop=()=>{if(done)return;done=true;for(const r of top)if(r.rank>1&&!cols.get(r).n.classList.contains('in'))show(r);node.classList.remove('wait','crank');node.classList.add('won');
    for(const r of winners){show(r);cols.get(r)?.box?.classList.add('open');}
    head.textContent=many?'It’s a tie!':winners[0]?winners[0].p.name+' wins!':'The end';head.style.fontSize=Math.min(6.4,110/head.textContent.length)+'rem';sound('boing');sound('win');app.confetti();app.store();};
  rest.filter(r=>r.rank>1).forEach(over);
  if(calm()||!top.length){queueMicrotask(pop);return node;}
  let t=.7;const at=(s,f)=>app.timers.add(s,f);
  for(const k of [3,2]){const g=top.filter(r=>r.rank===k);if(!g.length)continue;at(t,()=>{if(done)return;sound('thud');g.forEach(show);});t+=2.1;}
  for(const r of winners)if(cols.has(r))cols.get(r).n.classList.add('box');
  at(t,()=>{if(done)return;node.classList.add('crank');sound('crank');});at(t+4.5,pop);
  node.addEventListener('click',e=>{if(!e.target.closest('button'))pop();}); // a click skips the suspense
  return node;
}

/* ================= phone ================= */
export const REACTIONS=['😂','😱','👏','❤️','🤔'];
export function reactRow(app){let last=0;return el('div',{class:'reacts'},REACTIONS.map((e,i)=>el('button',{type:'button',text:e,'aria-label':'Send '+e+' to the TV',onclick:ev=>{const n=Date.now();if(n-last<350)return;last=n;app.vib(15);ev.currentTarget.animate([{transform:'none'},{transform:'translateY(-14px) scale(1.35)'},{transform:'none'}],{duration:260});app.conn.send({t:'msg',msg:{__react:i}});}})));}
export function phoneShell(app,v,{sound,send}){
  const g=app.game,me=app.me,key=JSON.stringify([v.s,v.rank,v.score,v.g]);g.className='shell s-'+v.s;if(g.dataset.k===key&&g.firstChild)return;g.dataset.k=key;app.kit.reset();g.style.setProperty('--c',me.color);
  const big=(...k)=>g.replaceChildren(el('div',{class:'sh'},...k));
  if(v.s==='lobby'){let last=0;const b=el('button',{class:'hop',type:'button','aria-label':'Jump on the TV',onclick:()=>{const n=Date.now();if(n-last<200)return;last=n;app.vib(20);sound('pop');b.animate([{transform:'none'},{transform:'translateY(-60px) rotate(-10deg)',easing:'ease-in'},{transform:'scale(1.12,.86)'},{transform:'none'}],{duration:480,easing:'ease-out'});send({wave:1});}},me.avatar);
    big(el('h2',{text:'You’re in!'}),el('div',{class:'cratetop'},b),el('div',{class:'crate2'},el('span',{text:'👆 Tap to jump on the TV'})));}
  else if(v.s==='look')big(cover(v.g),el('h2',{text:v.title}),el('div',{class:'eyes',text:'👀'}),el('p',{text:'Watch the TV'}));
  else if(v.s==='late')big(v.g&&cover(v.g),el('h2',{text:'You’re in the next one!'}),el('p',{text:'Until then, cheer on the TV:'}),reactRow(app));
  else if(v.s==='drum')big(jack(me.avatar,me.color),el('h2',{text:'Who won?'}));
  else if(v.s==='over'){const won=v.rank===1;big(el('div',{class:'medal'+(won?' won':'')},el('span',{text:me.avatar}),won&&el('i',{text:'👑'})),el('h2',{text:won?'You win!':['','','Second place!','Third place!'][v.rank]||`Number ${v.rank} of ${v.of}`}),el('div',{class:'pts',text:num(v.score)}),v.note&&el('p',{text:v.note}),reactRow(app));
    if(won){app.vib([80,60,80,60,200]);sound('win');}}
}
export function joinForm({code,name,err,askCode,submit,other}){
  const known=/^\d{4}$/.test(code||'')&&!askCode;
  const c=el('input',{type:'text',class:'code-in',inputmode:'numeric',pattern:'[0-9]*',maxlength:4,placeholder:'0000',autocomplete:'off','aria-label':'4-digit code on the TV'}),n=el('input',{type:'text',maxlength:14,placeholder:'Your name',autocomplete:'off',autocapitalize:'words',enterkeyhint:'go','aria-label':'Your name'});c.value=code||'';n.value=name||'';
  const go=el('button',{class:'go',type:'submit',text:'Play'}),chk=()=>{go.disabled=!(/^\d{4}$/.test(c.value)&&n.value.trim());};
  c.addEventListener('input',()=>{c.value=c.value.replace(/\D/g,'').slice(0,4);chk();if(c.value.length===4&&!n.value)n.focus();});n.addEventListener('input',chk);chk();
  return el('form',{class:'shell joinpage',onsubmit:e=>{e.preventDefault();if(go.disabled)return;go.disabled=true;go.textContent='Joining…';submit(c.value,n.value.trim());}},
    el('div',{class:'gang','aria-hidden':'true'},['🦊','🐼','🐸','🐙','🦁'].map(a=>el('span',{text:a}))),
    el('div',{class:'crate2 form'},err&&el('p',{class:'err',role:'alert',text:err}),!known&&el('label',{},el('b',{text:'Code on the TV'}),c),el('label',{},el('b',{text:'Your name'}),n),go,known&&el('button',{class:'other',type:'button',text:`Room ${code}. Other code?`,onclick:other})));
}
