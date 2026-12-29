import {PhoneApp,WsConn,DevConn} from './runtime.js';
const q=new URLSearchParams(location.search),dev=q.get('dev'),code=(q.get('code')||'').replace(/\D/g,'').slice(0,4);
const app=new PhoneApp(document.getElementById('app'),dev?new DevConn(dev,q.get('seat')):new WsConn('/games/join/ws'),
  {code,name:dev?q.get('name'):'',auto:!!dev,bot:q.get('bot')==='1',seatKey:dev?'party:dev:'+dev+q.get('seat'):'party:seat'});
window.party=app;app.start();
