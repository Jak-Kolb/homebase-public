import {HostApp,WsConn,DevConn} from './runtime.js';
const q=new URLSearchParams(location.search),dev=q.get('dev');
const app=new HostApp(document.getElementById('app'),dev?new DevConn(dev,'host'):new WsConn('/games/party/ws'),{only:q.get('only')?.split(',')});
window.party=app;app.start();
