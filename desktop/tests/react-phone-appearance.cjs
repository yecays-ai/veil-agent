'use strict';
// Isolated Chromium storage; no live VEIL data or network.
const {app,BrowserWindow,protocol,net}=require('electron');
app.on('window-all-closed',()=>{});
const assert=require('node:assert/strict'),fs=require('node:fs/promises'),os=require('node:os'),path=require('node:path');
const {pathToFileURL}=require('node:url');
protocol.registerSchemesAsPrivileged([{scheme:'veilphone',privileges:{standard:true,secure:true,supportFetchAPI:true,corsEnabled:true}}]);
const root=path.resolve(__dirname,'../ui/dist');
const wait=async fn=>{for(let i=0;i<100;i++){if(await fn())return;await new Promise(r=>setTimeout(r,60));}throw Error('Phone homepage did not open');};
const gif='data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
const requests={};let failStorage=true;
const keys={chat:'veil.desktop.wallpaper',layout:'veil.phone.desktop.layout.v2',legacy:'companion-phone.appearance.v1',wallpaper:'veil.phone.desktop.wallpaper.v1',polaroid:'veil.phone.polaroid.photo.v1',done:'veil.phone.appearance.migrated.v2'};
async function dbRows(writes) {
  const db=await new Promise((resolve,reject)=>{const r=indexedDB.open('veil-appearance-images-v1',1);r.onupgradeneeded=()=>r.result.createObjectStore('assets',{keyPath:'id'});r.onsuccess=()=>resolve(r.result);r.onerror=()=>reject(r.error);});
  return new Promise((resolve,reject)=>{const tx=db.transaction('assets',writes?'readwrite':'readonly'),store=tx.objectStore('assets');let rows;
    if(writes)for(const row of writes)store.put(row);
    const request=store.getAll();request.onsuccess=()=>{rows=request.result;};
    tx.oncomplete=()=>{db.close();resolve(rows);};tx.onerror=()=>reject(tx.error);
  });
}
(async()=>{
  app.setPath('userData',await fs.mkdtemp(path.join(os.tmpdir(),'veil-appearance-upgrade-')));
  await app.whenReady();
  protocol.handle('veilphone',r=>{
    const u=new URL(r.url);if(u.pathname==='/seed')return new Response('<html></html>',{headers:{'Content-Type':'text/html'}});
    if(u.pathname==='/api/mobile/background'){
      const count=requests[u.hostname]=(requests[u.hostname]||0)+1;
      const retry=u.hostname==='fixture-retry'&&count===1;
      return new Response(JSON.stringify(retry?{}:{dataUrl:u.hostname==='fixture-old-clear'?null:gif}),{status:retry?503:200,headers:{'Content-Type':'application/json'}});
    }
    if(u.pathname.startsWith('/api/'))return new Response(JSON.stringify(u.pathname==='/api/events'?{events:[],ready:true,busy:false,role_id:'fixture',name:'Fixture',character_name:'Fixture',user_name:'User',models:{use:{},models:[],endpoints:[]}}:{}),{headers:{'Content-Type':'application/json'}});
    if(u.hostname==='fixture-storage-retry'&&u.pathname==='/quota-failure.js')
      return new Response('const transaction=IDBDatabase.prototype.transaction;IDBDatabase.prototype.transaction=function(store,mode,...args){if(mode==="readwrite")throw new DOMException("Synthetic quota failure","QuotaExceededError");return transaction.call(this,store,mode,...args)}',{headers:{'Content-Type':'text/javascript'}});
    if(u.hostname==='fixture-storage-retry'&&u.pathname==='/mobile/'&&failStorage){
      failStorage=false;
      return fs.readFile(path.join(root,'phone.html'),'utf8').then(page=>new Response(page.replace('<head>','<head><script src="/quota-failure.js"></script>'),{headers:{'Content-Type':'text/html'}}));
    }
    const rel=u.pathname.replace(/^\/mobile\/?/,'/');const file=path.resolve(root,'.'+(rel==='/'?'/phone.html':rel));
    if(!file.startsWith(root+path.sep))return new Response('',{status:403});return net.fetch(pathToFileURL(file).href);
  });
  for(const mode of ["legacy","modern","saved","old-clear","retry","storage-retry"]){
    const modern=["modern","saved"].includes(mode), oldClear=mode==="old-clear";
    const win=new BrowserWindow({width:390,height:844,show:false,webPreferences:{contextIsolation:true,sandbox:true,backgroundThrottling:false}});
    const run=s=>win.webContents.executeJavaScript(s);const origin='veilphone://fixture-'+mode;const url=origin+'/mobile/?view=appearance&t=fixture';
    await win.loadURL(origin+'/seed');
    const old={profile:{version:1,wallpaper:{source:'appearance-asset:'+'a'.repeat(64),blur:9},icons:{messages:gif}},iconLayout:[{id:'life',page:1,row:3,col:2}],dockLayout:['messages'],widgets:[{id:'old-widget',type:'here-there',size:'2x2',page:1,row:1,col:1}],pageCount:2};
    const legacy=JSON.stringify({current:old,presets:[{id:'old-preset',name:'Stored theme',snapshot:old}]});
    const current={theme:'mist',preset:'rich',pageCount:2,icons:[{id:'favorites',page:0,row:2,col:4}],widgets:[],dock:['messages'],folders:{},legacyDecoration:{dock:{image:"appearance-asset:"+"a".repeat(64)}},wallpaperBlur:12,wallpaperFit:'cover',wallpaperScrim:38,iconImages:{messages:gif,life:gif}};
    const values={[keys.legacy]:legacy,[keys.polaroid]:gif};
    if(modern){values[keys.layout]=JSON.stringify(current);values[keys.wallpaper]=gif;}
    if(oldClear)values[keys.wallpaper]='';
    if(modern)values[keys.chat]=mode==='saved'?gif:'';
    await run('Object.entries('+JSON.stringify(values)+').forEach(([k,v])=>localStorage.setItem(k,v))');
    const rows=modern?[{id:'phone:wallpaper',value:null},{id:'phone:icon:messages',value:null},{id:'phone:theme-presets',value:[]}]:[];
    await run('('+dbRows+')([...'+JSON.stringify(rows)+',{id:' + JSON.stringify('a'.repeat(64))+',blob:new Blob([Uint8Array.from(atob('+JSON.stringify(gif.split(',')[1])+'),c=>c.charCodeAt(0))],{type:"image/gif"})}])');
    if(mode==="storage-retry"){
      await win.loadURL(url);
      await wait(()=>run('!document.querySelector("[data-phone-screen]")&&document.body.textContent.includes("\u56fe\u7247\u672a\u4fdd\u5b58")'));
      assert.equal(await run('localStorage.getItem('+JSON.stringify(keys.done)+')'),null);
      assert.equal(await run('localStorage.getItem('+JSON.stringify(keys.legacy)+')'),legacy);
      assert.equal(await run('localStorage.getItem('+JSON.stringify(keys.layout)+')'),null);
      await win.reload();
    }else await win.loadURL(url);
    const check=async()=>{
      await wait(()=>run('!!document.querySelector("[data-phone-screen]")&&!!localStorage.getItem('+JSON.stringify(keys.done)+')'));
      const data=await run('('+dbRows+')()');const asset=Object.fromEntries(data.map(r=>[r.id,r.value]));
      const layout=JSON.parse(await run('localStorage.getItem('+JSON.stringify(keys.layout)+')'));
      assert.equal(await run('localStorage.getItem('+JSON.stringify(keys.legacy)+')'),legacy);
      assert.equal(asset['phone:polaroid'],gif);
      assert.equal(asset['phone:wallpaper'],modern||oldClear?null:gif);
      assert.equal(asset['phone:icon:messages'],modern?null:gif);
      assert.deepEqual(layout.icons,modern?current.icons:[{id:'life',page:0,row:3,col:2}]);
      assert.equal(layout.wallpaperBlur,modern?12:9);
      if(modern){assert.equal(layout.legacyDecoration.dock.image,gif);assert.equal(asset['phone:icon:life'],gif);assert.deepEqual(asset['phone:theme-presets'],[]);}
      else{assert.equal(asset['phone:theme-presets'][0].name,'Stored theme');assert.equal(asset['phone:theme-presets'][0].snapshot.photos.wallpaper,gif);}
      return {layout,assets:asset};
    };
    const first=await check();
    const hostname='fixture-'+mode;
    if(mode==='retry'){
      await wait(()=>requests[hostname]===1);
      assert.equal(await run('localStorage.getItem('+JSON.stringify(keys.chat)+')'),null);
    }else{
      await wait(()=>run('localStorage.getItem('+JSON.stringify(keys.chat)+')!==null'));
      assert.equal(await run('localStorage.getItem('+JSON.stringify(keys.chat)+')'),mode==='modern'||oldClear?'':gif);
    }
    const before=requests[hostname]||0;assert.equal(before,modern?0:1);
    await win.reload();const second=await check();assert.deepEqual(second,first);
    await wait(()=>run('localStorage.getItem('+JSON.stringify(keys.chat)+')!==null'));
    assert.equal(await run('localStorage.getItem('+JSON.stringify(keys.chat)+')'),mode==='modern'||oldClear?'':gif);
    assert.equal(requests[hostname]||0,before+(mode==='retry'?1:0));
    console.log(mode,JSON.stringify({layout:first.layout.icons,assets:Object.keys(first.assets)}));
    win.destroy();
  }
  app.exit(0);
})().catch(error=>{console.error(error);app.exit(1);});
setTimeout(()=>app.exit(1),45000).unref();
