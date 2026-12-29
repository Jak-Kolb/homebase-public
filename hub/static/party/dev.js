// Test bench: plays the server in the page. /games/party-dev?n=4&bots=1&only=<gameId>  (bots=0 to tap yourself, bots=2 leaves phone 1 for you)
const q=new URLSearchParams(location.search),n=+(q.get('n')||4),bots=q.get('bots')??'1',room='r'+Math.random().toString(36).slice(2,8);
const ch=new BroadcastChannel('party-dev-'+room),names=['Ann','Bob','Grandma Jo','Dee','Eli','Fay','Gus','Hal','Ivy','Jo','Kai','Lu'];
const S={players:[],views:{},store:null,down:new Set()};window.dev=S;
const to=(who,m)=>ch.postMessage({to:who,m}),pub=()=>S.players.map(p=>({...p}));
ch.onmessage=e=>{const {from,m}=e.data;if(S.down.has(from))return;
  if(from==='host'){if(m.t==='open')to('host',{t:'room',code:'1234',hostToken:'dev',players:pub(),store:S.store});
    if(m.t==='view'){if(JSON.stringify(m).length>65536)console.error('view too big');for(const p of S.players)if(m.to==='all'||m.to===p.id){S.views[p.id]=m.view;to(p.id,{t:'view',view:m.view});}}
    if(m.t==='store'){if(JSON.stringify(m).length>262144)console.error('store too big');S.store=m.data;}
    if(m.t==='kick'){S.players=S.players.filter(p=>p.id!==m.id);to(m.id,{t:'kicked'});to('host',{t:'players',players:pub()});}
  }else{if(m.t==='join'){let p=S.players.find(p=>p.id===from);if(!p){const i=+from.slice(1)-1;p={id:from,name:m.name,color:i%12,avatar:i%12};S.players.push(p);S.players.sort((a,b)=>a.id.slice(1)-b.id.slice(1));}p.connected=true;to(from,{t:'joined',me:p,token:'t'+from,view:S.views[from]||null,host:true});to('host',{t:'players',players:pub()});}
    if(m.t==='msg'){if(JSON.stringify(m).length>49152)console.error('phone message too big');to('host',{t:'msg',from,msg:m.msg});}}};
const F=(src)=>{const f=document.createElement('iframe');f.src=src;f.allow='autoplay; fullscreen';return f;},B=(t,fn)=>{const b=document.createElement('button');b.textContent=t;b.onclick=()=>fn(b);return b;};
S.drop=id=>{S.down.add(id);to(id,{t:'_drop'});const p=S.players.find(p=>p.id===id);if(p)p.connected=false;to('host',{t:'players',players:pub()});};
S.back=id=>{S.down.delete(id);to(id,{t:'_up'});};
const tv=F(`/games/party?dev=${room}${q.get('only')?'&only='+encodeURIComponent(q.get('only')):''}`);document.getElementById('tv').append(tv);S.refreshTv=()=>tv.contentWindow.location.reload();
document.getElementById('ctl').append('Test bench '+room,B('Refresh TV',()=>S.refreshTv()));
S.add=i=>{const id='p'+i,box=document.createElement('div'),bot=bots==='1'||(bots==='2'&&i>1);const f=F(`/games/join?dev=${room}&seat=${id}&name=${encodeURIComponent(names[(i-1)%12])}&bot=${bot?1:0}`);
  box.append(B('Drop '+id,b=>{if(S.down.has(id)){S.back(id);b.textContent='Drop '+id;}else{S.drop(id);b.textContent='Bring back '+id;}}),B('Refresh',()=>f.contentWindow.location.reload()),f);document.getElementById('phones').append(box);};
setTimeout(()=>{for(let i=1;i<=n;i++)S.add(i);},600);
document.getElementById('ctl').append(B('Late joiner',()=>S.add(document.getElementById('phones').children.length+1)));
