// Smallest complete game. Copy its shape: phases, timers, early finish, snapshot, bot.
export const meta={id:'demo',title:'Quick Pick',tagline:'Guess what most people will pick.',minPlayers:2,maxPlayers:12,minutes:2,howTo:['A question shows on the TV.','Pick on your phone.','Match the crowd to score.'],accent:'#4dd0e1'};
const Q=[['Best pizza topping?',['Cheese','Pepperoni','Pineapple']],['Best time of day?',['Morning','Noon','Night']],['Best pet?',['Dog','Cat','Fish']]];
export function createHost(ctx){
  const {el,chip}=ctx.kit;let S={r:-1,step:'ask',ans:{},score:{}},t=null;
  const phase=()=>`${S.r}:${S.step}`;
  const go=(step,sec,next)=>{t?.stop();S.step=step;t=ctx.timer(sec,next);draw();views();ctx.save();};
  const ask=()=>{S.r++;if(S.r>=Q.length)return ctx.end(ctx.players().map(p=>({playerId:p.id,score:S.score[p.id]||0})));S.ans={};go('ask',15,reveal);};
  const reveal=()=>{const c={};for(const a of Object.values(S.ans))c[a]=(c[a]||0)+1;const top=Math.max(0,...Object.values(c));for(const [id,a] of Object.entries(S.ans))if(c[a]===top)S.score[id]=(S.score[id]||0)+100;go('show',5,ask);};
  const draw=()=>{const [q,o]=Q[S.r];ctx.root.replaceChildren(el('div',{class:'fill'},el('div',{class:'q',text:q}),el('div',{class:'row'},ctx.players().map(p=>chip(p,S.step==='show'?(o[S.ans[p.id]]??'no answer'):p.id in S.ans?'✓':'…')))));};
  const views=()=>{const [q,o]=Q[S.r];for(const p of ctx.players())ctx.setView(p.id,S.step==='ask'&&!(p.id in S.ans)?{phase:phase(),kind:'ask',q,o}:{phase:phase(),kind:'wait',t:S.step==='ask'?'Got it!':'Look at the TV'});};
  const done=()=>S.step==='ask'&&ctx.players().every(p=>!p.connected||p.id in S.ans);
  return{start:ask,onMessage(id,m){if(m.phase!==phase()||S.step!=='ask'||id in S.ans||!Number.isInteger(m.a)||m.a<0||m.a>=Q[S.r][1].length)return;S.ans[id]=m.a;ctx.sound('pop');draw();views();if(done())reveal();},
    onPlayers(){draw();views();if(done())reveal();},skip(){S.step==='ask'?reveal():ask();},snapshot:()=>({S,left:t?.remaining()}),
    restore(x){S=x.S;go(S.step,Math.max(3,x.left||5),S.step==='ask'?reveal:ask);},destroy(){t?.stop();}};
}
export function createPlayer(ctx){return{onView(v){if(v.kind==='ask')ctx.kit.choices({key:v.phase,title:v.q,options:v.o.map((l,i)=>({id:i,label:l})),onPick:a=>ctx.send({phase:v.phase,a})});else ctx.kit.wait(v.t);},destroy(){}};}
export function bot(v,rng){return v.kind==='ask'?{phase:v.phase,a:Math.floor(rng()*v.o.length)}:null;} // test bench only
