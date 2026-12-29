// Phone ink is optimistic. Stream only the points added since the previous batch.
const colors=['#242032','#e64549','#2366da','#158660'];
export function pad(ctx,v){
  const {el,renderDrawing}=ctx.kit;
  const {phase}=v;
  const button=(text,fn,cls='')=>el('button',{type:'button',class:cls,text,onclick:fn});
  const drawing=JSON.parse(JSON.stringify(v.drawing));
  const strokes=drawing.strokes;
  let ink=colors[0],pointer=null,serial=Date.now()%9000000,active=null,packet=null;
  let count=strokes.reduce((n,s)=>n+s.pts.length/2,0),locked=false;
  const queue=[];
  const cv=el('canvas',{width:900,height:900,'aria-label':'Draw with your finger'});
  const hint=el('div',{class:'ss-hint',text:v.twist||'No letters or talking'});
  const done=button('Someone got it!',()=>finish({op:'press'}),'ss-primary');
  const skip=button('Skip · '+v.skips,()=>finish({op:'skip'}),'ss-skip');
  skip.disabled=!v.skips;
  const undo=button('Undo',()=>{
    if(!strokes.length||locked)return;
    count-=strokes.pop().pts.length/2;release();queue.push({op:'undo'});paint();
  });
  const clear=button('Clear',()=>{
    if(!strokes.length||locked)return;
    count=0;strokes.length=0;release();queue.length=0;queue.push({op:'clear'});paint();
  });
  const palette=button('',()=>{
    ink=colors[(colors.indexOf(ink)+1)%colors.length];palette.style.setProperty('--ink-color',ink);
  },'ss-color');
  palette.setAttribute('aria-label','Change pen color');
  const picker=el('div',{class:'ss-picker',hidden:true});
  const root=el('div',{class:'ss-pad'},
    el('div',{class:'ss-secret',text:v.word}),hint,
    el('div',{class:'ss-paper'},cv),el('div',{class:'ss-tools'},palette,undo,clear,skip),done,picker);
  ctx.root.replaceChildren(root);
  function paint(){
    renderDrawing(cv,drawing);
    undo.disabled=clear.disabled=!count;
    done.disabled=!count||!v.people.length||locked;
    hint.textContent=count>=2200||strokes.length>=150?'Pad full · Undo or clear':v.twist||'No letters or talking';
  }
  function release(){active=null;packet=null;pointer=null;}
  function at(e){
    const r=cv.getBoundingClientRect();
    const unit=x=>Math.round(1000*Math.max(0,Math.min(1,x)));
    return [unit((e.clientX-r.left)/r.width),unit((e.clientY-r.top)/r.height)];
  }
  function point(e){
    if(locked||!active||pointer!==e.pointerId||count>=2200)return;
    const [x,y]=at(e),p=active.pts,n=p.length;
    if(n&&Math.hypot(x-p[n-2],y-p[n-1])<5)return;
    if(!packet||packet.pts.length>=400){
      packet={op:'add',stroke:serial,color:active.color,size:active.size,pts:[]};
      queue.push(packet);
    }
    packet.pts.push(x,y);p.push(x,y);count++;paint();
  }
  cv.addEventListener('pointerdown',e=>{
    if(pointer!==null||locked||count>=2200||strokes.length>=150||queue.length>5)return;
    e.preventDefault();pointer=e.pointerId;
    try{cv.setPointerCapture(pointer);}catch{}
    serial++;active={color:ink,size:14,pts:[]};strokes.push(active);point(e);
  });
  cv.addEventListener('pointermove',point);
  for(const type of ['pointerup','pointercancel','lostpointercapture'])cv.addEventListener(type,e=>{
    if(e.pointerId===pointer)release();
  });
  // All pad traffic, including actions, shares this lane. A final mark precedes its score.
  const tick=setInterval(()=>{
    if(!queue.length)return;
    const m=queue.shift();if(packet===m)packet=null;
    ctx.send({phase,...m});
  },140);
  function finish(m){
    if(locked)return;
    locked=true;release();queue.push(m);ctx.vibrate(30);
    done.disabled=skip.disabled=true;picker.hidden=true;
  }
  function choose(){   // the clock is stopped while this shows
    const act=m=>()=>{for(const b of picker.querySelectorAll('button'))b.disabled=true;ctx.vibrate(30);queue.push(m);};
    picker.replaceChildren(el('h2',{text:'Who got it?'}),el('p',{text:'You both score '+v.pays+'. The clock is stopped.'}),
      el('div',{class:'ss-names'},v.people.map(p=>button(p.name,act({op:'got',id:p.id}),'ss-primary'))),
      button('Oops, keep drawing',act({op:'back'})));
  }
  function update(next){
    // An unchanged phase after a confirmation means a rejection or reconnection.
    if(locked&&!queue.length){locked=false;skip.disabled=!next.skips;}
    if(pointer===null&&!queue.length&&next.drawing!==v.drawing&&
        next.drawing.strokes.reduce((n,s)=>n+s.pts.length/2,0)>count){
      strokes.splice(0,strokes.length,...JSON.parse(JSON.stringify(next.drawing.strokes)));
      count=strokes.reduce((n,s)=>n+s.pts.length/2,0);paint();
    }
    v=next;
    if(v.got&&(picker.hidden||picker.dataset.n!==String(v.people.length))){choose();picker.dataset.n=v.people.length;}
    picker.hidden=!v.got;
    done.disabled=!count||!v.people.length||locked;
  }
  paint();update(v);
  return {update,destroy(){clearInterval(tick);}};
}
