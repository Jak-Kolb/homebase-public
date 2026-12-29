import {titles,lines,questions} from './content.js';
import {pictures,paint} from './art.js';

const reactions=[['👏','Clap'],['😂','Laugh'],['😮','Gasp'],['💸','Sold!']];
const VERB={h:'Keynote!',p:'Explain it!',t:'Read it out!',q:'Any questions?'};
const div=(el,cls,...kids)=>el('div',{class:'ns-'+cls},...kids);
const copy=id=>({h:titles,t:lines,q:questions,p:pictures})[id[0]][Number(id.slice(1))];
const face=(el,p,cls='')=>el('span',{class:'ns-face '+cls,style:{'--c':p?.color||'#ccc'},text:p?.avatar||'?'});

// One slide. Pictures are drawn, words are set as big as they fit.
function slide(el,id){
  if(id[0]==='p'){
    const cv=el('canvas',{class:'ns-art',width:960,height:540,role:'img','aria-label':copy(id)});
    paint(cv.getContext('2d'),Number(id.slice(1)));
    return cv;
  }
  const text=copy(id);
  return el('div',{class:'ns-words ns-'+id[0],style:{'--len':Math.max(16,text.length)}},el('p',{text}));
}

// The excitement curve: how much of the audience reacted in each second.
function plot(cv,S,seconds){
  const g=cv.getContext('2d'),w=cv.width,h=cv.height;
  g.clearRect(0,0,w,h);
  const x=t=>14+(w-28)*t/Math.max(12,seconds+1),y=v=>h-14-(h-60)*Math.min(1,v/S.seats);
  const pts=[[x(0),y(0)]];
  S.timeline.forEach((p,i)=>{
    const end=S.timeline[i+1]?.start??seconds;
    for(let j=0;j<Math.max(1,Math.ceil(end-p.start));j++)pts.push([x(p.start+j+.5),y(p.bins[j]||0)]);
  });
  g.lineJoin=g.lineCap='round';g.beginPath();pts.forEach((p,i)=>i?g.lineTo(...p):g.moveTo(...p));
  g.strokeStyle='#e23b3b';g.lineWidth=12;g.stroke();
  if(S.best?.hits){
    const bx=x(S.best.at-.5);
    g.beginPath();g.arc(bx,y(S.seats*.98),17,0,7);g.fillStyle='#ffce56';g.fill();g.lineWidth=6;g.strokeStyle='#1a1530';g.stroke();
  }
}

export function stage(ctx,S,name,online){
  const {el}=ctx.kit,who=id=>ctx.players().find(p=>p.id===id);
  const d=(cls,...k)=>div(el,cls,...k);
  const room=d('stage ns-'+S.step,d('curtain'),d('curtain ns-east'),d('floor'));
  ctx.root.replaceChildren(room);
  const waiting=ids=>ctx.waitFor?.(ids);
  if(S.step==='titles'){
    const seats=d('checkin');
    room.append(d('screen ns-wide',el('div',{class:'ns-words ns-h',style:{'--len':16}},el('p',{text:'What’s your big idea?'}))),seats);
    ctx.hud?.({verb:'Pick your talk!'});
    function checkIn(){
      seats.replaceChildren(...S.order.map(id=>el('div',{class:S.picks[id]?'in':''},face(el,who(id)),el('b',{text:name(id)}),el('i',{text:S.picks[id]?'✓':'…'}))));
      waiting(S.order.filter(id=>online(id)&&!S.picks[id]));
    }
    checkIn();return {checkIn};
  }
  waiting([]);
  if(S.step==='recap'){
    ctx.hud?.({verb:'The excitement report'});
    const cv=el('canvas',{class:'ns-chart',width:1500,height:330,'aria-label':'Audience excitement over time'});
    const gain=(id,n,why,cls)=>el('div',{class:'ns-gain '+cls},face(el,who(id)),el('b',{text:name(id)}),el('strong',{text:'+'+n}),el('i',{text:why}));
    room.append(d('screen ns-best',slide(el,S.best.id),S.best.hits?el('span',{class:'ns-peak',text:'The big moment!'}):null),
      d('gains',gain(S.speaker,S.points,'gave the talk','main'),gain(S.assistant,S.support,'picked the slides','')),
      d('report',cv,el('span',{text:S.best.hits?S.totalClaps+' reactions':'Not a single clap. Bold.'})));
    plot(cv,S,S.elapsed);
    if(S.points)setTimeout(()=>ctx.sound('score'),900);
    return {};
  }
  const type=S.current[0];
  ctx.hud?.({round:S.slide,of:6,who:S.speaker,verb:online(S.speaker)?VERB[type]:'Reconnecting…'});
  const seats=new Map(S.audience.map(id=>[id,el('div',{class:'ns-seat'+(online(id)?'':' off')},face(el,who(id)))]));
  const fill=el('i'),float=d('float');
  room.append(d('beam'),d('screen'+(S.slide?' clunk':''),slide(el,S.current)),
    d('speaker',d('light'),face(el,who(S.speaker),'huge'),d('lectern',d('mic'),el('b',{text:name(S.speaker)}))),
    d('crew',face(el,who(S.assistant)),el('span',{text:(online(S.assistant)?name(S.assistant):'Autopilot')+' picks the slides'})),
    d('crowd',...seats.values()),d('meter',d('tube',fill),el('span',{text:'🔥'})),float);
  function heat(){   // the last three seconds, as a share of a clapping room
    const b=S.timeline.at(-1)?.bins||[],v=b.slice(-3).reduce((a,x)=>a+(x||0),0)/(S.seats*3);
    fill.style.height=Math.min(100,Math.round(v*100))+'%';
  }
  return {
    update(){},
    react(i,now,id){
      const s=seats.get(id),bubble=el('div',{class:'ns-bubble',text:reactions[i][0]});
      const r=s?.getBoundingClientRect(),f=float.getBoundingClientRect();
      bubble.style.left=(r&&f.width?100*(r.left+r.width/2-f.left)/f.width:50)+'%';
      setTimeout(()=>bubble.remove(),1700);
      if(float.children.length>=18)float.firstChild.remove();
      float.append(bubble);heat();
      s?.animate([{transform:'none'},{transform:'translateY(-2.4rem)'},{transform:'none'}],{duration:320,easing:'ease-out'});
      if(i===1||i===2)room.querySelector('.ns-face.huge')?.animate([{transform:'rotate(0)'},{transform:'rotate(-7deg)'},{transform:'rotate(6deg)'},{transform:'none'}],{duration:360});
    }
  };
}

/* ---------- phones ---------- */
export function controller(ctx){
  const {el}=ctx.kit;
  let batch=null,queued=null;
  function stop(){clearInterval(batch);batch=null;queued=null;}
  function onView(v){
    stop();
    const root=el('div',{class:'ns-phone ns-'+v.kind});
    const say=(cls,t)=>root.append(el('p',{class:'ns-'+cls,text:t}));
    function options(op,items){
      const box=el('div',{class:'ns-options'});
      const buttons=items.map((id,i)=>el('button',{type:'button',class:'ns-option'+(id==null?' ns-end':''),onclick:()=>{
        for(const b of buttons)b.disabled=true;
        buttons[i].classList.add('ns-picked');ctx.vibrate(25);
        ctx.send({phase:v.phase,op,i});
      }},id==null?el('span',{text:'👋 End the talk'}):slide(el,id)));
      box.append(...buttons);root.append(box);
    }
    if(v.kind==='titles')options('title',v.options);
    else if(v.kind==='wait'){root.append(slide(el,v.current));say('tip','This is your talk. Start thinking!');}
    else if(v.kind==='speaker'){
      root.append(slide(el,v.current));
      say('big',v.slide===0?'Hello everybody! My talk is…':v.current[0]==='p'?'As you can clearly see here…':v.current[0]==='q'?'Take one question from the room.':'And why is that? Because…');
      if(v.slide)say('tip','Your talk: '+copy(v.title));
    }else if(v.kind==='assistant'){
      if(v.pending){
        if(v.options.length)root.append(slide(el,v.options[v.chosen]));
        say('big',v.speaker+' has no idea.');
      }else options('next',v.options.length?v.options:[null]);
    }else if(v.kind==='audience'){
      const box=el('div',{class:'ns-reactions'});
      reactions.forEach(([icon,title],i)=>box.append(el('button',{type:'button',disabled:!v.slide,
        onclick:e=>{queued=i;ctx.vibrate(15);e.currentTarget.animate([{transform:'scale(.9)'},{transform:'none'}],{duration:140});}},el('span',{text:icon}),title)));
      root.append(box);
      if(v.slide)batch=setInterval(()=>{
        if(queued===null)return;
        ctx.send({phase:v.phase,op:'react',i:queued});queued=null;
      },250);
    }else if(v.kind==='recap'){
      if(v.role!=='audience')root.append(el('strong',{class:'ns-got',text:'+'+v.points}));
      say('big',{speaker:'What a talk!',assistant:'Great slides!',audience:'You were a lovely crowd.'}[v.role]);
      root.append(slide(el,v.current));say('tip','The big moment');
    }
    ctx.root.replaceChildren(root);
  }
  return {onView,destroy:stop};
}

/* ---------- how to play ---------- */
const show=(k,id,cls='')=>k.el('div',{class:'ns-tscreen '+cls},slide(k.el,id));
const man=(k,p)=>k.el('div',{class:'ns-tman'},face(k.el,p,'huge'),k.el('div',{class:'ns-lectern'},k.el('b',{text:p.name})));
export const demo={
  score:[{icon:'👏',text:'Make the room react',points:'up to 300'},{icon:'🤫',text:'Slide picker gets a third',points:'up to 100'}],
  steps:[
    {say:'You give a talk about nonsense.',ms:4600,draw(box,k){
      const s=show(k,'h2'),m=man(k,k.people[0]);box.append(m,s);k.sound('fanfare');
      k.at(1500,()=>{const b=k.say(k.people[0],'Good evening!');b.classList.add('ns-tsay');box.append(b);k.sound('pop');});
    }},
    {say:'A friend secretly picks your slides.',ms:5000,draw(box,k){
      const o=['p0','p1','p2'].map(id=>k.el('div',{class:'ns-tpick'},slide(k.el,id))),f=k.phone(k.people[2],...o);f.classList.add('xl');
      const s=k.el('div',{class:'ns-tscreen'},k.el('b',{class:'ns-tq',text:'?'}));box.append(f,s);
      k.at(900,()=>k.tap(o[1],()=>k.at(500,()=>{s.replaceChildren(slide(k.el,'p1'));s.classList.add('clunk');k.sound('thud');})));
    }},
    {say:'Explain it like you meant it!',ms:5200,draw(box,k){
      const m=man(k,k.people[0]);box.append(m,show(k,'p1'));
      ['Uh…','This is our… profit!'].forEach((t,i)=>k.at(500+i*1500,()=>{box.querySelector('.ns-tsay')?.remove();const b=k.say(k.people[0],t);b.classList.add('ns-tsay');box.append(b);k.sound('pop');}));
    }},
    {say:'Say it: “Next slide, please!”',ms:4600,draw(box,k){
      const g=k.el('div',{class:'ns-tgo',text:'Next slide, please!'}),f=k.phone(k.people[0],slide(k.el,'p1'),g);f.classList.add('xl');
      const s=show(k,'p1');box.append(f,s);
      k.at(900,()=>k.tap(g,()=>k.at(350,()=>{s.replaceChildren(slide(k.el,'t2'));s.classList.add('clunk');k.sound('thud');})));
    }},
    {say:'Everyone else: tap, laugh, clap!',ms:5400,draw(box,k){
      const m=man(k,k.people[0]),row=k.el('div',{class:'ns-tcrowd'},k.people.slice(1).map(p=>face(k.el,p)));box.append(m,show(k,'t2'),row);
      for(let i=0;i<9;i++)k.at(300+i*280,()=>{const f=row.children[i%3],b=k.el('span',{class:'ns-tpop',text:reactions[i%4][0]});f.append(b);k.sound('pop');});
      k.at(3100,()=>{k.points(m,'+240');k.sound('score');});
    }},
  ],
};
