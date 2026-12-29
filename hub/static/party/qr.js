// QR code, version 4-L, byte mode, mask 0. Holds up to 78 characters.
export function qrMatrix(text){
  const b=[...new TextEncoder().encode(text)];if(b.length>78)return null;const N=33,D=80,E=20;
  let bits='0100'+b.length.toString(2).padStart(8,'0')+b.map(x=>x.toString(2).padStart(8,'0')).join('')+'0000';bits=bits.slice(0,D*8);while(bits.length%8)bits+='0';
  const data=[];for(let i=0;i<bits.length;i+=8)data.push(parseInt(bits.slice(i,i+8),2));for(let p=0;data.length<D;p^=1)data.push(p?0x11:0xEC);
  const X=[],L=[];for(let i=0,x=1;i<255;i++){X[i]=x;L[x]=i;x<<=1;if(x>255)x^=285;}const mul=(a,c)=>a&&c?X[(L[a]+L[c])%255]:0;
  let g=[1];for(let i=0;i<E;i++){const n=Array(g.length+1).fill(0);g.forEach((c,j)=>{n[j]^=c;n[j+1]^=mul(c,X[i]);});g=n;}
  const r=[...data,...Array(E).fill(0)];for(let i=0;i<D;i++){const f=r[i];if(f)g.forEach((c,j)=>{r[i+j]^=mul(c,f);});}
  const cw=[...data,...r.slice(D)],m=Array.from({length:N},()=>Array(N).fill(null));
  const set=(y,x,v)=>{if(y>=0&&x>=0&&y<N&&x<N)m[y][x]=v;};
  for(const [oy,ox] of [[0,0],[0,N-7],[N-7,0]])for(let y=-1;y<8;y++)for(let x=-1;x<8;x++)set(oy+y,ox+x,y>=0&&y<7&&x>=0&&x<7&&(y===0||y===6||x===0||x===6||(y>1&&y<5&&x>1&&x<5))?1:0);
  for(let y=-2;y<3;y++)for(let x=-2;x<3;x++)set(26+y,26+x,Math.max(Math.abs(y),Math.abs(x))!==1?1:0);
  for(let i=8;i<N-8;i++){m[6][i]=m[i][6]=i%2?0:1;}
  let f=(1<<3)|0,rem=f<<10;for(let i=14;i>=10;i--)if(rem>>i&1)rem^=0x537<<(i-10);f=((f<<10)|rem)^0x5412;const fb=i=>f>>i&1;
  for(let i=0;i<15;i++){const v=fb(i);if(i<6)m[i][8]=v;else if(i<8)m[i+1][8]=v;else m[N-15+i][8]=v;if(i<8)m[8][N-1-i]=v;else if(i<9)m[8][7]=v;else m[8][14-i]=v;}
  m[N-8][8]=1;
  let k=0;const all=cw.length*8;for(let x=N-1,up=true;x>0;x-=2,up=!up){if(x===6)x--;for(let i=0;i<N;i++){const y=up?N-1-i:i;for(const c of [x,x-1])if(m[y][c]===null){const bit=k<all?cw[k>>3]>>(7-(k&7))&1:0;k++;m[y][c]=bit^((y+c)%2===0?1:0);}}}
  return m;
}
export function qr(canvas,text){const m=qrMatrix(text);if(!m)return false;const s=8,n=m.length;canvas.width=canvas.height=n*s;const g=canvas.getContext('2d');g.fillStyle='#fff';g.fillRect(0,0,n*s,n*s);g.fillStyle='#000';m.forEach((r,y)=>r.forEach((v,x)=>{if(v)g.fillRect(x*s,y*s,s,s);}));return true;}
