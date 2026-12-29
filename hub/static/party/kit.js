// Shared look and small tools for phones and the TV. Text only ever goes in through textContent.
export const COLORS=['#ff8a80','#ffd54f','#81d4fa','#a5d6a7','#ce93d8','#ffab91','#80cbc4','#f48fb1','#c5e1a5','#b0bec5','#ffcc80','#9fa8da'];
export const AVATARS=['🦊','🐼','🐸','🐙','🦁','🐧','🦄','🐝','🐢','🦖','🐨','🐷'];
export function el(tag,props={},...kids){
  const n=document.createElement(tag);
  for(const [k,v] of Object.entries(props||{})){
    if(v==null||v===false)continue;
    if(k==='text')n.textContent=String(v);
    else if(k==='class')n.className=v;
    else if(k==='style')for(const [a,b] of Object.entries(v))n.style.setProperty(a,b);
    else if(k.startsWith('on')&&typeof v==='function')n.addEventListener(k.slice(2),v);
    else n.setAttribute(k,v===true?'':String(v));
  }
  for(const c of kids.flat())if(c!=null&&c!==false)n.append(c.nodeType?c:document.createTextNode(String(c)));
  return n;
}
export const colorOf=p=>typeof p.color==='string'?p.color:COLORS[(p.color||0)%COLORS.length];
export const avatarOf=p=>typeof p.avatar==='string'?p.avatar:AVATARS[(p.avatar||0)%AVATARS.length];
export function chip(p,note){return el('span',{class:'chip'+(p.connected===false?' off':''),style:{'--c':colorOf(p)}},
  el('span',{class:'av',text:avatarOf(p)}),el('span',{text:p.name}),note!=null&&el('small',{text:note}));}

/* ---- drawings: points are whole numbers in a 1000-wide space ---- */
const MAXPTS=3500;
export function cleanDrawing(d){ // the host calls this on anything a phone sends
  if(!d||typeof d!=='object'||!Array.isArray(d.strokes))return null;
  const num=(v,a,b,f)=>Number.isFinite(v)?Math.min(b,Math.max(a,Math.round(v))):f;
  let left=MAXPTS*2;const strokes=[];
  for(const s of d.strokes.slice(0,400)){
    if(!s||!Array.isArray(s.pts)||left<=0)continue;
    const pts=s.pts.slice(0,left).map(v=>num(v,-50,3050,0));if(pts.length%2)pts.pop();
    if(pts.length<2)continue;left-=pts.length;
    strokes.push({color:/^#[0-9a-f]{6}$/i.test(s.color)?s.color:'#14091f',size:num(s.size,2,80,10),pts});
  }
  return {w:1000,h:num(d.h,300,3000,1000),strokes};
}
export function renderDrawing(canvas,d,{progress=1,clear=true}={}){ // fits the drawing into the canvas; progress 0..1 replays it
  const g=canvas.getContext('2d');if(clear)g.clearRect(0,0,canvas.width,canvas.height);
  d=cleanDrawing(d);if(!d)return;
  const k=Math.min(canvas.width/d.w,canvas.height/d.h);
  g.save();g.translate((canvas.width-d.w*k)/2,(canvas.height-d.h*k)/2);g.scale(k,k);g.lineCap=g.lineJoin='round';
  let n=Math.ceil(d.strokes.reduce((a,s)=>a+s.pts.length/2,0)*progress);
  for(const s of d.strokes){if(n<=0)break;const p=s.pts;g.strokeStyle=g.fillStyle=s.color;g.lineWidth=s.size;
    if(p.length===2){g.beginPath();g.arc(p[0],p[1],s.size/2,0,7);g.fill();n--;continue;}
    g.beginPath();g.moveTo(p[0],p[1]);n--;for(let i=2;i<p.length&&n>0;i+=2,n--)g.lineTo(p[i],p[i+1]);g.stroke();}
  g.restore();
}
export function randomDrawing(rng=Math.random){const strokes=[];for(let i=0;i<4;i++){const pts=[];let x=200+rng()*600,y=200+rng()*600;for(let j=0;j<20;j++){pts.push(Math.round(x),Math.round(y));x+=rng()*120-60;y+=rng()*120-60;}strokes.push({color:'#d62839',size:14,pts});}return{w:1000,h:1000,strokes};}

/* ---- phone screens. Calling one again with the same content changes nothing, so typed text survives ---- */
export function makeKit(root,vibrate=()=>{}){
  let cur='';
  const put=(type,o,build)=>{const {onPick,onSubmit,onDraft,...d}=o;const key=o.key!=null?type+'#'+o.key:type+JSON.stringify(d);
    if(key===cur&&root.firstChild)return;cur=key;root.replaceChildren(build());root.scrollTop=0;};
  const head=o=>[o.title&&el('h2',{text:o.title}),o.sub&&el('p',{text:o.sub})];
  const sent=(btn)=>{btn.disabled=true;btn.textContent='✓ Sent';vibrate(30);};
  return {
    reset(){cur='';root.replaceChildren();},
    wait(title,sub,emoji='⏳'){put('wait',{title,sub,emoji},()=>el('div',{class:'k mid'},el('div',{class:'emoji',text:emoji}),...head({title,sub})));},
    choices(o){put('choices',o,()=>{const box=el('div',{class:'opts'+(o.two||o.options.length>6?' two':'')});
      for(const op of o.options)box.append(el('button',{class:'opt',type:'button',disabled:op.disabled,style:op.color!=null?{'--c':typeof op.color==='number'?COLORS[op.color%12]:op.color}:null,text:op.label,
        onclick:e=>{for(const b of box.children)b.disabled=true;e.currentTarget.classList.add('on');vibrate(30);o.onPick(op.id);}}));
      return el('div',{class:'k'},...head(o),box);});},
    text(o){put('text',o,()=>{const max=o.max||60;const inp=el(o.long?'textarea':'input',{type:o.long?null:'text',rows:o.long?3:null,maxlength:max,placeholder:o.placeholder||'',autocomplete:'off',autocapitalize:'sentences',enterkeyhint:'send'});
      const go=el('button',{class:'go',type:'button',disabled:true,text:o.button||'Send'});let t=0;
      const val=()=>inp.value.trim().slice(0,max);
      const submit=()=>{if(!val()||inp.disabled)return;clearTimeout(t);inp.disabled=true;sent(go);o.onSubmit(val());};
      inp.addEventListener('input',()=>{go.disabled=!val();if(o.onDraft){clearTimeout(t);t=setTimeout(()=>o.onDraft(val()),700);}});
      inp.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();submit();}});go.addEventListener('click',submit);
      return el('div',{class:'k'},...head(o),inp,go);});},
    slider(o){put('slider',o,()=>{const mid=Math.round((o.min+o.max)/2);const v=el('div',{class:'val',text:(o.format||String)(o.start??mid)});
      const r=el('input',{type:'range',min:o.min,max:o.max,step:o.step||1,'aria-label':o.title});r.value=o.start??mid;
      r.addEventListener('input',()=>{v.textContent=(o.format||String)(+r.value);if(o.onDraft)o.onDraft(+r.value);});
      const go=el('button',{class:'go',type:'button',text:o.button||'Lock it in',onclick:()=>{r.disabled=true;sent(go);o.onSubmit(+r.value);}});
      return el('div',{class:'k mid'},...head(o),v,r,o.labels&&el('div',{class:'ends'},el('span',{text:o.labels[0]}),el('span',{text:o.labels[1]})),go);});},
    draw(o){put('draw',o,()=>{
      const inks=o.colors||['#14091f','#d62839','#1d6fe0','#1f9d55','#f59e0b','#8b5e3c','#ffffff'];let ink=inks[0],size=12,strokes=[],s=null,pts=0,done=false,dirty=false;
      const cv=el('canvas'),tools=el('div',{class:'tools'});const g=cv.getContext('2d');
      const data=()=>({w:1000,h:Math.round(1000*cv.height/Math.max(1,cv.width)),strokes});
      const paint=()=>renderDrawing(cv,data());
      const fit=()=>{const b=cv.getBoundingClientRect();if(!b.width)return;const q=Math.min(2,devicePixelRatio||1);cv.width=b.width*q;cv.height=b.height*q;paint();};
      const at=e=>{const b=cv.getBoundingClientRect();return[Math.round((e.clientX-b.left)/b.width*1000),Math.round((e.clientY-b.top)/b.width*1000)];};
      cv.addEventListener('pointerdown',e=>{if(done||pts>MAXPTS)return;e.preventDefault();try{cv.setPointerCapture(e.pointerId);}catch{}s={color:ink,size,pts:at(e)};strokes.push(s);pts++;dirty=true;go.disabled=false;paint();});
      cv.addEventListener('pointermove',e=>{if(!s||done||pts>MAXPTS)return;const [x,y]=at(e),n=s.pts.length;if(Math.hypot(x-s.pts[n-2],y-s.pts[n-1])<6)return;s.pts.push(x,y);pts++;dirty=true;
        const k=cv.width/1000;g.save();g.scale(k,k);g.lineCap='round';g.strokeStyle=s.color;g.lineWidth=s.size;g.beginPath();g.moveTo(s.pts[n-2],s.pts[n-1]);g.lineTo(x,y);g.stroke();g.restore();});
      const up=()=>{s=null;};cv.addEventListener('pointerup',up);cv.addEventListener('pointercancel',up);
      const mark=(sel,b)=>{for(const x of tools.querySelectorAll(sel))x.classList.toggle('on',x===b);};
      inks.forEach((c,i)=>tools.append(el('button',{type:'button',class:'ink'+(i?'':' on'),'aria-label':'color '+(i+1),style:{'--c':c},onclick:e=>{ink=c;mark('.ink',e.currentTarget);}})));
      [[12,'•'],[30,'⬤']].forEach(([z,t],i)=>tools.append(el('button',{type:'button',class:'sz'+(i?'':' on'),text:t,'aria-label':i?'thick':'thin',onclick:e=>{size=z;mark('.sz',e.currentTarget);}})));
      tools.append(el('button',{type:'button',class:'w',text:'↶ Undo',onclick:()=>{const x=strokes.pop();if(x)pts-=x.pts.length/2;dirty=true;go.disabled=!strokes.length;paint();}}));
      const go=el('button',{class:'go',type:'button',disabled:true,text:o.button||'Done',onclick:()=>{done=true;sent(go);tools.hidden=true;clearInterval(iv);o.onSubmit(data());}});
      const iv=setInterval(()=>{if(!cv.isConnected){if(cv.width!==300)clearInterval(iv);return;}if(dirty&&!done&&!s&&o.onDraft){dirty=false;o.onDraft(data());}},2000);
      new ResizeObserver(fit).observe(cv);
      return el('div',{class:'k draw'},...head(o),cv,tools,go);});}
  };
}
