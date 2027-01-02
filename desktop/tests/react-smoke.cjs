'use strict';
// Real Electron host/React renderer against an isolated local HTTP fixture only.
const { app, BrowserWindow, dialog, ipcMain, shell, Menu, Tray, nativeImage } = require('electron');
const assert = require('node:assert/strict');
app.on('browser-window-created', (_event, window) => window.setOpacity(0));
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const wait = async (check, description) => {
  for (let i=0;i<100;i++) { if (await check()) return; await new Promise(r=>setTimeout(r,100)); }
  throw Error(description);
};
let server, temp;
const failsafe = setTimeout(()=>app.exit(1),90000);
(async()=>{
  temp=await fs.mkdtemp(path.join(os.tmpdir(),'veil-react-smoke-'));
  process.env.VEIL_DESKTOP_TEST='1'; process.env.VEIL_DESKTOP_DATA=temp;
  const oldStyle = ':root { --legacy-appearance-marker: preserved; }';
  const oldBackground = Buffer.from('archived background fixture');
  await fs.writeFile(path.join(temp,'desktop.json'),JSON.stringify({root:temp,detachedViews:[],backgroundExt:'.png',avatarExt:'.png'}));
  const oldAvatar = Buffer.from('legacy default role avatar');
  await fs.writeFile(path.join(temp,'avatar.png'),oldAvatar);
  await fs.writeFile(path.join(temp,'chat-custom.css'),oldStyle);
  await fs.writeFile(path.join(temp,'appearance-background.png'),oldBackground);
  const side={blocked:false,remark:"",signature:"",pat_text:""};const relationship={user:{...side},character:{...side}};
  let busy=false;
  const cognition={learned:{sections:{facts:{text:'Fictional retained fact'},growth:{text:'Fictional retained growth'}},relationship:{updated_at:'r1',items:[{id:'fixture-rel',text:'Fictional uncertain relationship',status:'uncertain',locked:false},{id:'fixture-old-rel',text:'Fictional old relationship',status:'outdated'}]},ongoing:{updated_at:'o1',items:[{id:'fixture-done',text:'Fictional completed item',status:'completed',sources:[]}]}},versions:[],consolidation:{available:true}};
  let voiceStyle={available:true,enabled:false,text:'Fictional speaking style',characters:25,limit:400,samples:1};
  const voiceWrites=[],profileWrites=[]; let personaPage={persona:{text:'Fictional persona'},background:{text:'Fictional background'},user_persona:{text:'Fictional user'}};
  let checkpoint={id:'fixture-checkpoint',status:'open',goal:'Fictional current task',next_step:'Fictional next step',confirmed:[{tool:'fixture-tool',state:'done'}]};
  const liveContext=()=>({turns:[{kind:'chat',history_rounds:12,actual_input_tokens:1234,tools:[{tool:'fixture-tool'}]}],tool_inventory:{rows:[{name:'fixture-tool',bytes:100}],always_on_bytes:100,recent_call_total:1},voice_style:voiceStyle,work_checkpoint:checkpoint});
  let modelView={use:{peter:'fixture',autonomy:'follow-chat',delegate:'',glance:'follow-chat',image_gen:''},endpoints:[{id:'relay',name:'Fixture Relay',base_url:'https://relay.invalid/v1',key_set:true}],models:[{id:'fixture',model:'fixture-model',label:'Fixture',endpoint:'relay',endpoint_name:'Fixture Relay',key_set:true},{id:'fixture-alt',model:'fixture-alt-model',label:'Fixture Alt',endpoint:'relay',endpoint_name:'Fixture Relay',key_set:true},{id:'builtin-fixture',model:'builtin-fixture-model',label:'Builtin Fixture',builtin:true,endpoint_name:'Builtin',key_set:true}],authorized_models:[],request_options:{peter:{reasoning_effort:'high'}},presets:{}};
  let mcpView={enabled:true,revision:8,services:[{id:'sample',enabled:true,permission:'ask',status:'connected',tools:['fixture-first-tool']},{id:'galatea_garden',builtin:true,enabled:true,status:'connected',tools:['fixture-garden-tool']} ]};
  const modelWrites=[],external=[],relationshipWrites=[];
  const instructionWrites=[],approvalWrites=[],activityWrites=[],diagnosticTraces=[];
  let instructionPage={generated_at:'2026-12-26T10:00:00Z',categories:[{title:'核心',entries:[
    {id:'inst-a',title:'指令A',kind:'prompt',text:'原文A',editable:true,overridden:false},
    {id:'inst-b',title:'指令B',kind:'prompt',text:'原文B',editable:true,overridden:true},
  ]}]};
  let delayNextInstruction=false,releaseInstruction,pendingApprovals=[],activityEnabled=false,diagnosticUnavailable=true;
  const cap={spent_cny:0,limit_cny:10,remaining_cny:10};
  shell.openExternal=async url=>{external.push(url)}; // Record calls; never launch a real browser.

  const fixtureDay=new Date().toLocaleDateString('sv-SE');
  const yesterday=new Date();yesterday.setDate(yesterday.getDate()-1);
  const fixtureYesterday=yesterday.toLocaleDateString('sv-SE'),lifeWrites=[];
  const weekly = (id, title, date) => ({
    id, kind: 'note', title, content: '', date, state: 'active', repeat: 'weekly', created_by: 'character', revision: 3, occurrence_day: date, interval_days: 7,
  });
  const longTask={id:'long-task:fixture',kind:'plan',title:'Fixture paused task',content:'',date:fixtureYesterday,
    state:'paused',source:'long_task_update',revision:7,read_only:false,created_by:'character',
    updated_at:'2026-01-01T00:00:00',progress:[{text:'Latest step'}]};
  let progressReads=0;
  const weeklyRecords=[weekly('weekly-yesterday','Fictional weekly check',fixtureYesterday),
    weekly('weekly-cancelled','Fictional cancelled weekly',fixtureDay),weekly('weekly-snoozed','Fictional snoozed weekly',fixtureDay),
    weekly('weekly-expired','Fictional expired weekly',fixtureDay)];
  const lifeChecks={[fixtureYesterday]:{'weekly-yesterday':{state:'unchecked'}},[fixtureDay]:{
    'weekly-cancelled':{state:'unchecked',followup:'cancelled'},
    'weekly-snoozed':{state:'unchecked',followup:'snoozed',snoozed_until:new Date(Date.now()+3600000).toISOString()},
    'weekly-expired':{state:'unchecked',followup:'snoozed',snoozed_until:new Date(Date.now()-3600000).toISOString()}
  }};
  let activeRole='ghost', running=true, failNextRole=null, roleChoice=0, roleClick, openChatClick;
  const exits=[], errors=[], trayTips=[], trayAssets=[];
  let delayExit=false, dropExitReply=false, releaseExit, releaseRead, readResult, delayProfile=false, releaseProfile;
  const tip=Tray.prototype.setToolTip;Tray.prototype.setToolTip=function(value){trayTips.push(value);return tip.call(this,value);};
  const createImage=nativeImage.createFromPath;nativeImage.createFromPath=file=>{trayAssets.push(path.basename(file));return createImage(file);};
  let attachmentSeen=false, releaseAttachment, attachmentResult;const openedAttachments=[];
  shell.openPath=async file=>{openedAttachments.push(file);return "";};
  const endpointFile=path.join(temp,'data','web_service.json');
  await fs.mkdir(path.dirname(endpointFile),{recursive:true});
  for(const role of ['ghost','nova','peter']) {const dir=path.join(temp,'characters',role);await fs.mkdir(dir,{recursive:true});await fs.writeFile(path.join(dir,'character.toml'),'');}
  const token='test-local-fixture', requests=[], events=[{id:1,kind:'assistant',text:'Fictional saved history',message_id:'history-1',history:true,time:new Date().toISOString()}];
  server=http.createServer(async (req,res)=>{
    const u=new URL(req.url,'http://127.0.0.1'); requests.push([req.method,u.pathname]);
    res.setHeader('Content-Type','application/json');
    if(req.headers['x-token']!==token){res.statusCode=403;return res.end('{}');}
    let data={ok:true};
    if (u.pathname==='/api/events'&&activeRole!=='ghost') data={events:Number(u.searchParams.get('after'))<1?[{id:1,kind:'assistant',text:(activeRole==='nova'?'Nova':'Peter')+' fictional history',message_id:activeRole+'-1',history:true,time:new Date().toISOString()}]:[],ready:true,busy:false,name:activeRole==='nova'?'Nova':'Peter',character_name:activeRole==='nova'?'Nova':'Peter',user_name:'Mira',role_id:activeRole};
    else if (u.pathname==='/api/events') data={events:events.filter(e=>e.id>Number(u.searchParams.get('after'))),ready:true,busy,tool_activity:[{call_id:"fixture-tool",tool:"fixture-tool",detail:"Fictional tool result",state:"\u6210\u529f",category:"tool"}],started_at:1,role_id:'ghost',name:'Ghost',character_name:'Ghost',user_name:'Mira',activity_enabled:activityEnabled,glance_enabled:false,models:modelView,...(!u.searchParams.has('context')&&!u.searchParams.has('compact')?{live_context:liveContext()}: {})};
    else if(u.pathname==='/api/send'){
      let raw='';for await(const chunk of req)raw+=chunk;
      const body=JSON.parse(raw); assert.equal(req.headers.origin,'http://127.0.0.1:'+server.address().port);
      events.push({id:events.length+1,kind:'user',text:body.text,message_id:body.request_id,request_id:body.request_id,time:new Date().toISOString()});
    } else if(u.pathname==='/api/attachment'){attachmentSeen=true;await new Promise(resolve=>{releaseAttachment=resolve;});data={};}
    else if(u.pathname==='/api/chat/search'&&u.searchParams.get('id')==='pending-role'){await new Promise(resolve=>{releaseRead=resolve;});data={items:[],more:false};}
    else if(u.pathname==='/api/chat/search') data={items:u.searchParams.get('id')==='sample'?[{id:'sample',sender:'user',text:'Archive context',time:'2026-12-30T00:00:00Z'}]:[],more:false};
    else if(u.pathname==='/api/models/use') {
      let raw='';for await(const chunk of req)raw+=chunk;
      const body=JSON.parse(raw); modelWrites.push(body);
      modelView={...modelView,use:{...modelView.use,[body.role]:body.model},request_options:body.model==='fixture-alt'?{peter:{reasoning_effort:'low'}}:{peter:{reasoning_effort:'high'}}};
      await new Promise(r=>setTimeout(r,100));data={models:modelView};
    } else if(u.pathname==='/api/mcp') {
      assert.equal(req.method,'GET');
      if(u.searchParams.get('retry')==='1')mcpView={...mcpView,revision:9,services:mcpView.services.map(x=>x.id==='galatea_garden'?{...x,tools:['fixture-garden-refreshed']}:x)};
      data=mcpView;
    }
    else if(u.pathname==='/api/voice-style') {let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);if(body.text!==undefined){voiceWrites.push(body);if(body.previous_text!==voiceStyle.text){res.statusCode=409;return res.end(JSON.stringify({error:'别处更新，未覆盖'}));}}voiceStyle={...voiceStyle,...body};data={voice_style:voiceStyle};}
    else if(u.pathname==='/api/work-checkpoint') {let raw='';for await(const chunk of req)raw+=chunk;assert.deepEqual(JSON.parse(raw),{action:'close',id:checkpoint.id});checkpoint={...checkpoint,status:'closed'};data={work_checkpoint:checkpoint};}
    else if(u.pathname==='/api/pending-approvals') {
      if(req.method==='POST'){let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);approvalWrites.push(body);pendingApprovals=pendingApprovals.filter(x=>x.id!==body.id);}
      data={items:pendingApprovals};
    }
    else if(u.pathname==='/api/activity') {let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);activityWrites.push(body);activityEnabled=body.enabled;data={ok:true};}
    else if(u.pathname==='/api/stickers') data={packs:[]};
    else if(u.pathname==='/api/character-page') {
      if(req.method==='POST'){let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw); if(body.action==='load_response_directive'){data={text:'',max_bytes:40000};}else if(body.action==='save_persona'){profileWrites.push(body);if(body.previous_text!==personaPage.persona.text){res.statusCode=409;return res.end(JSON.stringify({error:'别处更新，未覆盖'}));}personaPage={...personaPage,persona:{text:body.text}};data=personaPage;}else{ const group=body.action.includes('ongoing')?'ongoing':'relationship';const block=cognition.learned[group];assert.equal(body.expected_updated_at,block.updated_at);
        if(body.action==='save_'+group)block.items=body.items;
        if(body.action==='lock_relationship')block.items.find(x=>x.id===body.id).locked=body.locked;
        if(body.action==='restore_relationship')block.items.push({id:'restored-fixture',text:'Fictional restored relationship',status:'confirmed'});
        block.updated_at+='x';data=cognition;}
      }else data=u.searchParams.get('view')==='cognition'?cognition:personaPage;
    }
    else if(u.pathname==='/api/message/action') {let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);if(body.action!=='relationship_state')relationshipWrites.push(body);
      if(['remark','signature','pat_text'].includes(body.action))relationship.user[body.action]=body.value;
      if(body.action==='block')relationship.user.blocked=body.blocked;
      data={relationship};}
    else if(u.pathname==='/api/instructions') {
      if(req.method==='POST'){
        let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);instructionWrites.push(body);
        instructionPage={...instructionPage,categories:[{title:'核心',entries:instructionPage.categories[0].entries.map(e=>e.id!==body.id?e:body.action==='reset'?{...e,text:'默认B',overridden:false}:{...e,text:body.text,overridden:true})}]};
        data={page:instructionPage};
      } else if(delayNextInstruction){
        delayNextInstruction=false;await new Promise(r=>{releaseInstruction=r;});
        data={generated_at:'2026-12-26T09:00:00Z',categories:[{title:'旧',entries:[{id:'stale',title:'过期指令',kind:'prompt',text:'stale'}]}]};
      } else data=instructionPage;
    }
    else if(u.pathname==='/api/request-snapshots') data={items:[{request_id:'fixture-request',kind:'chat',model:'fictional-snapshot-model',steps:2},
      {request_id:'preflight',kind:'chat',model:'preflight-only',steps:0,unsent:1}]};
    else if(u.pathname==='/api/request-snapshot') data={request_id:'fixture-request',steps:[{model:'snap-step-1',created_at:'2026-12-26T10:00:00Z',sent:true,estimated_tokens:100},{model:'snap-step-2',created_at:'2026-12-26T10:01:00Z',sent:true,estimated_tokens:200}]};
    else if(u.pathname==='/api/diagnostics/overview') {
      if(diagnosticUnavailable){res.statusCode=503;return res.end(JSON.stringify({error:'fixture diagnostics unavailable'}));}
      const hours = u.searchParams.get('hours') || '72';
      data = {generated_at:'2026-12-26T10:02:00Z',service:{ready:true,model:'fixture-model'},
              issues:hours==='168'?[]:[{id:'iss-'+hours,title:'异常-'+hours+'h',module_label:'tools',request_id:'tr-'+hours,
                ...(hours==='72'?{run_id:'wake-72',call_id:'tool-call-72'}:{})}]};
    }
    else if(u.pathname==='/api/diagnostics/trace') {
      diagnosticTraces.push(Object.fromEntries(u.searchParams));
      const request_id=u.searchParams.get('request_id'), call_id=u.searchParams.get('call_id');
      data={chain:{request_id,note:'trace-'+request_id,tools:[{call_id:call_id||'unrelated-tool-call'}]}};
    }
    else if(u.pathname==='/api/diagnostics/memory-review') data={items:[{ref:'r1',source_key:'k1',title:'核查草稿1',draft:'草稿正文',status:'pending',reason:'测试',message_count:2,time:'2026-12-26T10:00:00Z'}]};
    else if(u.pathname==='/api/brain/health/archive'){
      const issues=['2027-01-08-002','2027-01-01-001'];
      if(req.method==='GET') data={issues,covers:Object.fromEntries(issues.map(key=>[key,{title:key,summary:'Cover preview'}]))};
      else {
        let raw=''; for await(const chunk of req) raw+=chunk;
        const {key,action,index}=JSON.parse(raw);
        data={archive_id:key,revision:1,report:'# Checkup '+key+'\n## Recall\n[chat:sample]',notes:'## Recall\nMargin note',
          artwork:['data:image/svg+xml;base64,'+Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"><circle cx="12" cy="12" r="10"/></svg>').toString('base64')],resolved:action==='resolve'?[index]:[]};
      }
    }
    else if(u.pathname==='/api/memory/library') data={items:[{memory_id:'mem_fixture',title:'Fictional memory title',body:'Fictional memory detail'}],filtered:1};
    else if(u.pathname==='/api/memory/events') data={items:[{event_id:'evt_fixture',title:'Fictional event'}],count:1};
    else if(u.pathname==='/api/brain/overview') data={counts:{active:1,archived:0},layers:[]};
    else if(u.pathname==='/api/brain/health') data={report:{summary:{status_label:'Fictional health status'},checks:[]},markdown:'Fictional health report',settings:{enabled:true,schedule:'manual_only'}};
    else if(u.pathname==='/api/brain/recall-turns') data={items:[{request_id:'fixture-recall',summary:'Fictional recall turn',model:'fictional-recall-model'}],total:1};
    else if(u.pathname==='/api/life'){
      if(req.method==='POST'){
        let raw='';for await(const chunk of req)raw+=chunk;
        const change=JSON.parse(raw);
        if (change.find === longTask.id) {
          const record=progressReads++ ? {...longTask,progress:[{text:'Archived step'},...longTask.progress]} : null;
          return res.end(JSON.stringify({record}));
        }
        if (change.id === longTask.id) {
          assert.equal(change.expected_revision, longTask.revision);
          longTask.state=change.state;
        }
        const weeklyRecord = weeklyRecords.find(row => row.id === change.id);
        if (change.occurrence_day && weeklyRecord) {
          lifeWrites.push(change);
          weeklyRecord.revision++;
          lifeChecks[change.occurrence_day][change.id]={state:change.state==='completed'?'completed':'unchecked',at:new Date().toISOString(),by:'user'};
        }
      }
      data={records:[{id:'fixture-lan-event',kind:'event',title:'Fictional user event',content:'',date:fixtureDay,state:'active',created_by:'user'},
        longTask,{...longTask,id:'ordinary-plan',source:'manual',title:'Ordinary plan'},
        {id:'fixture-character-event',kind:'event',title:'Fictional character event',content:'',date:fixtureDay,state:'active',created_by:'character'},...weeklyRecords],
        daily_checks:{started:fixtureYesterday,days:lifeChecks},moods:{},periods:[]};
    }
    else if(u.pathname==='/api/screen-pop/next') data={commands:[]};
    else if(u.pathname==='/api/bookkeeping') data={ledger_revision:0,periods:{current:new Date().toISOString().slice(0,7)},accounts:[],transactions:[],categories:[],prefs:{bookName:"Fixture ledger",homeHeadline:"Fixture day",monthStartDay:1,walletPrefs:{}},wallet:{revision:1,pocket_cents:0,savings_cents:0,transactions:[]}};
    else if(u.pathname==='/api/budget/summary') data={schema_version:1,day:'2026-12-24',daily:cap,monthly:cap,pending_cny:0,ledger_unverified:false,categories:[],breakdown:[]};
    else if(u.pathname==='/api/wallet') data={pocket_cents:0,savings_cents:0,transactions:[]};
    else if(u.pathname==='/api/chat/together') data={today:fixtureDay,since:fixtureDay,days:1,streak:1,lit_today:true,activity:{[fixtureDay]:2}};
    else if(u.pathname==='/api/health') data={ready:running,stopped:!running,role_id:activeRole,character_name:activeRole==='ghost'?'Ghost':activeRole==='nova'?'Nova':'Peter',user_name:'Mira'};
    else if(u.pathname==='/api/exit') {exits.push(activeRole);
      if(dropExitReply){
        releaseExit=async()=>{running=false;await fs.unlink(endpointFile);};
        return res.destroy();
      }
      if(delayExit){await new Promise(resolve=>{releaseExit=resolve;});delayExit=false;}running=false;await fs.unlink(endpointFile);}
    else if(req.method==='POST'&&!['/api/composing','/api/request-reply'].includes(u.pathname)){res.statusCode=400;data={error:'Unexpected fixture write'};}
    res.end(JSON.stringify(data));
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  const origin='http://127.0.0.1:'+server.address().port;
  const writeEndpoint=()=>fs.writeFile(endpointFile,JSON.stringify({port:server.address().port,token,role_id:activeRole}));
  await writeEndpoint();
  const backend=require('../backend.cjs');backend.validRoot=async()=>true;
  backend.connect=async(_root,_launcher,selected)=>{
    if(!running){if(failNextRole===selected){failNextRole=null;throw Error('Fictional startup failure');}activeRole=selected;running=true;await writeEndpoint();}
    assert.ok(!selected||selected===activeRole);
    return {origin,url:origin+'/?t='+token,character_name:activeRole==='ghost'?'Ghost':activeRole==='nova'?'Nova':'Peter',user_name:'Mira',role_id:activeRole};
  };
  dialog.showMessageBox=async()=>({response:roleChoice});
  dialog.showErrorBox=(_title,message)=>{errors.push(message);console.error('host error:',message);};
  const menuBuild=Menu.buildFromTemplate.bind(Menu);
  Menu.buildFromTemplate=template=>{roleClick=template.find(item=>item.label==='\u5207\u6362\u89d2\u8272')?.click||roleClick;openChatClick=template[0].click;return menuBuild(template);};
  const hostCalls=[];const handle=ipcMain.handle.bind(ipcMain);
  ipcMain.handle=(channel,handler)=>handle(channel,async(event,...args)=>{
    const entry=event.senderFrame?.url;
    if(delayProfile&&channel==='chat:request'&&args[0].startsWith('/api/events')&&/view=(peter|my-profile)&detached=1/.test(entry)){delayProfile=false;await new Promise(resolve=>{releaseProfile=resolve;});}
    const result=await handler(event,...args);
    if(channel==='chat:request'&&args[0]==='/api/chat/search?id=pending-role')readResult=result;
    if(channel==='chat:open-attachment') attachmentResult=result;
    // Discarded responses after a window closed are not delivered to that view.
    if(channel==='chat:request'&&!event.sender.isDestroyed())hostCalls.push({entry,path:args[0],method:args[1]?'POST':'GET',action:args[1]?.action,status:result.status});
    return result;
  });
  const permissions=require('../main.cjs');
  let win; await wait(()=>{win=BrowserWindow.getAllWindows().find(w=>/ui\/dist\/index\.html$/.test(w.webContents.getURL()));return !!win},'new host failed to load');
  const run=s=>win.webContents.executeJavaScript(s);
  await wait(()=>run('document.body.textContent.includes("Fictional saved history")'),'React timeline not rendered');
  assert.equal(await run('window.veilDesktop.getAvatar()'),null,'another role inherited the legacy default-role avatar');
  assert.equal(await run("['getCustomCss','saveCustomCss','resetCustomCss','openCustomCss','onCustomCssChanged','chooseBackground','saveBackground','getBackground','clearBackground'].some(name=>name in window.veilDesktop)"),false);
  assert.equal(await run("getComputedStyle(document.documentElement).getPropertyValue('--legacy-appearance-marker')"),'');
  const prefs=win.webContents.getLastWebPreferences();assert.equal(prefs.contextIsolation,true);assert.equal(prefs.sandbox,true);assert.equal(prefs.nodeIntegration,false);assert.notEqual(prefs.webSecurity,false);
  assert.equal(win.isAlwaysOnTop(),false);assert.equal(win.isMinimizable(),true);
  const url=win.webContents.getURL();assert.ok(permissions.canRequestChatMedia(win.webContents,'media',{requestingUrl:url,mediaTypes:['audio']},win));assert.equal(permissions.canRequestChatMedia(win.webContents,'media',{requestingUrl:url,mediaTypes:['video']},win),false);
  assert.equal(await run('window.veilDesktop.request("/api/health").then(r=>r.status)'),200);
  assert.equal(await run('window.veilDesktop.request("/api/chat/search?kind=media&sender=assistant").then(r=>r.status)'),200);
  assert.equal(await run('window.veilDesktop.request("https://example.invalid/api/health").then(r=>r.status)'),403);
  await run('document.querySelector("textarea").focus()');await win.webContents.insertText('Fictional new message');
  const sendSelector='button[aria-label="\u53d1\u9001\u6d88\u606f"]';
  await wait(()=>run(`!document.querySelector(${JSON.stringify(sendSelector)}).disabled`),'new message not sendable');
  await run(`document.querySelector(${JSON.stringify(sendSelector)}).click()`);
  await wait(()=>events.some(e=>e.kind==='user'&&e.text==='Fictional new message'),'send not admitted');
  const sentId=events.find(e=>e.kind==='user'&&e.text==='Fictional new message').message_id;
  await wait(()=>run(`document.querySelectorAll('[data-message-id="${sentId}"]').length===1&&document.querySelector('[data-message-id="${sentId}"]').textContent.includes("已送达")`),'canonical sent bubble not received');
  assert.equal(requests.filter(r=>r[0]==='POST'&&r[1]==='/api/send').length,1);
  await run('window.veilDesktop.windowControl("toggle-maximize")');await wait(()=>win.isMaximized(),'maximize failed');
  await run('window.veilDesktop.windowControl("toggle-maximize")');await wait(()=>!win.isMaximized(),'restore failed');
  await run('window.veilDesktop.windowControl("minimize")');await wait(()=>win.isMinimized(),'minimize failed');win.restore();
  // Hovering reveals a stationary, clickable pin; it must not become title-bar drag space.
  const pinSelector='[data-desktop-rail] button[aria-pressed]';
  await run('document.activeElement?.blur()');
  win.webContents.sendInputEvent({type:'mouseMove',x:350,y:100});
  await new Promise(r=>setTimeout(r,500));
  win.webContents.sendInputEvent({type:'mouseMove',x:35,y:36});
  await wait(()=>run(`document.querySelector(${JSON.stringify(pinSelector)}).style.pointerEvents==='auto'`),'rail did not expand on hover');
  const pinPoint=await run(`(()=>{const b=document.querySelector(${JSON.stringify(pinSelector)}),r=b.getBoundingClientRect();return {x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2),hit:document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)?.closest('button')===b}})()`);
  assert.ok(pinPoint.hit&&pinPoint.x>180,'pin is moving or clipped after hover: '+JSON.stringify(pinPoint));
  win.webContents.sendInputEvent({type:'mouseMove',x:pinPoint.x,y:pinPoint.y});
  await new Promise(r=>setTimeout(r,350));
  assert.ok(await run(`(()=>{const b=document.querySelector(${JSON.stringify(pinSelector)}),r=b.getBoundingClientRect();return Math.abs(r.x+r.width/2-${pinPoint.x})<2&&document.elementFromPoint(${pinPoint.x},${pinPoint.y})?.closest('button')===b})()`),'pin slipped out from under the cursor');
  if(process.platform==='win32'&&process.env.VEIL_PYTHON){
    const {screen}=require('electron'),{execFile}=require('node:child_process'),content=win.getContentBounds(),handle=win.getNativeWindowHandle().readBigUInt64LE().toString();
    const pt=screen.dipToScreenPoint({x:content.x+pinPoint.x,y:content.y+pinPoint.y-8});
    const code='import ctypes,sys; u=ctypes.windll.user32; print(u.SendMessageW(ctypes.c_void_p(int(sys.argv[1])),0x84,0,((int(sys.argv[3])&65535)<<16)|(int(sys.argv[2])&65535)))';
    const {stdout}=await require('node:util').promisify(execFile)(process.env.VEIL_PYTHON,['-c',code,handle,String(pt.x),String(pt.y)],{encoding:'utf8',windowsHide:true,timeout:5000});
    assert.notEqual(Number(stdout),2,'expanded pin is inside native title-bar drag zone');
  }
  win.webContents.sendInputEvent({type:'mouseDown',x:pinPoint.x,y:pinPoint.y,button:'left',clickCount:1});
  win.webContents.sendInputEvent({type:'mouseUp',x:pinPoint.x,y:pinPoint.y,button:'left',clickCount:1});
  await wait(()=>run(`document.querySelector(${JSON.stringify(pinSelector)}).getAttribute('aria-pressed')==='true'`),'mouse click did not pin rail');
  win.webContents.sendInputEvent({type:'mouseMove',x:350,y:100});
  await new Promise(r=>setTimeout(r,400));
  assert.equal(await run(`document.querySelector(${JSON.stringify(pinSelector)}).getAttribute('aria-pressed')`),'true');
  await run(`document.querySelector(${JSON.stringify(pinSelector)}).click();document.activeElement?.blur()`);
  await wait(()=>run(`document.querySelector(${JSON.stringify(pinSelector)}).getAttribute('aria-pressed')==='false'`),'rail did not unpin');
  console.log('RAIL PIN PASS');
  // Every page shares the original model island and a real native title-bar drag region.
  async function checkChrome(label, window=win, call=run){
    const result=await call(`(()=>{const d=document.querySelector('[data-window-drag],header.veil-window-drag'), r=d?.getBoundingClientRect();if(!r)return null;
      const controls=[...document.querySelectorAll('.veil-window-button')].map(b=>{const c=b.getBoundingClientRect();return {x:Math.round(c.x+c.width/2),y:Math.round(c.y+c.height/2),hit:document.elementFromPoint(c.x+c.width/2,c.y+c.height/2)?.closest('button')===b}});
      const pts=[];for(let x=r.left+8;x<r.right-8;x+=8){const y=r.top+r.height/2;if(document.elementFromPoint(x,y)===d||document.elementFromPoint(x,y)?.closest('.veil-window-drag')===d)pts.push({x:Math.round(x),y:Math.round(y)})}
      return {region:getComputedStyle(d).getPropertyValue('-webkit-app-region'),width:r.width,points:pts,controls,model:!!document.querySelector('.veil-top-island'),modelHit:[...document.querySelectorAll('.veil-top-island button')].filter(b=>b.getClientRects().length>0).slice(0,3).every(b=>{const c=b.getBoundingClientRect();return document.elementFromPoint(c.x+c.width/2,c.y+c.height/2)?.closest('button')===b})}})()`);
    assert.ok(result?.region==='drag'&&result.points.length>=8,label+' lacks a usable drag strip: '+JSON.stringify(result));
    assert.ok(result.controls.length===3&&result.controls.every(c=>c.hit),label+' window controls obstructed');
    if(window===win){assert.ok(result.model&&result.modelHit,label+' original model island missing or obstructed')}
    if(process.platform==='win32'&&process.env.VEIL_PYTHON){
      const {screen}=require('electron'),{execFile}=require('node:child_process'),content=window.getContentBounds(),handle=window.getNativeWindowHandle().readBigUInt64LE().toString();
      const pts=[result.points[Math.floor(result.points.length/2)], result.controls[0]].map(p=>screen.dipToScreenPoint({x:content.x+p.x,y:content.y+p.y}));
      const code='import ctypes,sys,json; u=ctypes.windll.user32; hwnd=int(sys.argv[1]); pts=json.loads(sys.argv[2]); print(json.dumps([u.SendMessageW(ctypes.c_void_p(hwnd),0x84,0,((p["y"]&65535)<<16)|(p["x"]&65535)) for p in pts]))';
      const {stdout}=await require('node:util').promisify(execFile)(process.env.VEIL_PYTHON,['-c',code,handle,JSON.stringify(pts)],{encoding:'utf8',windowsHide:true,timeout:5000}); const hits=JSON.parse(stdout);
      assert.equal(hits[0],2,label+' native WM_NCHITTEST did not return HTCAPTION: '+JSON.stringify(hits));
      assert.notEqual(hits[1],2,label+' native window button incorrectly draggable');
    }
    console.log('WINDOW CHROME PASS '+label);
  }
  const tabs=['聊天','生活记录','自主活动','我的主页','记忆库','记忆引擎','账本预算','工具与 MCP','指令与诊断','统一配置','查看 Ghost 主页'];
  for(const label of tabs){
    const selector='[data-desktop-rail] button[aria-label='+JSON.stringify(label)+']';
    await run(`document.querySelector(${JSON.stringify(selector)}).click()`);
    await wait(()=>run(`document.querySelector(${JSON.stringify(selector)})?.getAttribute('aria-current')==='page'`),'navigation did not select '+label);
    await new Promise(r=>setTimeout(r,160));
    await checkChrome(label);
  }
  await run('document.querySelector(\'[data-desktop-rail] button[aria-label="聊天"]\').click()');
  const ledgerSelector='button[aria-label="\u8d26\u672c\u9884\u7b97"]';
  await run(`document.querySelector(${JSON.stringify(ledgerSelector)}).click()`);
  await wait(()=>requests.some(r=>r[0]==='GET'&&r[1]==='/api/bookkeeping'),'bookkeeping did not fetch through parent bridge');
  let ledgerFrame;await wait(()=>!!(ledgerFrame=win.webContents.mainFrame.frames.find(f=>/bookkeeping\/dist\/index\.html/.test(f.url))),'ledger frame not loaded');
  assert.equal(await run('document.querySelector("iframe").getBoundingClientRect().top >= document.querySelector("[aria-label=窗口控制]").getBoundingClientRect().bottom'),true,'native window controls overlap ledger content');
  const parentPalette=()=>run('getComputedStyle(document.documentElement).getPropertyValue("--veil-shell-solid").trim()');
  const childPalette=()=>ledgerFrame.executeJavaScript('document.documentElement.style.getPropertyValue("--veil-ledger-shell-solid").trim()');
  await wait(async()=>!!(await childPalette())&&(await childPalette())===(await parentPalette()),'ledger theme did not arrive');
  const originalPalette=await childPalette();
  await run('document.querySelector("button[role=radio][aria-checked=false]").click()');
  await wait(async()=>(await childPalette())!==originalPalette&&(await childPalette())===(await parentPalette()),'theme did not follow selection');
  assert.equal(await ledgerFrame.executeJavaScript('typeof window.veilDesktop'),'undefined','bookkeeping frame must not get host preload');
  const bookCall=js=>ledgerFrame.executeJavaScript(js);
  await wait(()=>bookCall('[...document.querySelectorAll("button")].some(e=>e.textContent.includes("今日 API"))'),'ledger API cost entry absent');
  await bookCall('[...document.querySelectorAll("button")].find(e=>e.textContent.includes("今日 API")).click()');
  await wait(()=>bookCall('[...document.querySelectorAll("button")].some(e=>e.textContent.includes("后台模块预算与频率"))'),'budget settings absent');
  await bookCall('[...document.querySelectorAll("button")].find(e=>e.textContent.includes("后台模块预算与频率")).click()');
  assert.equal(await bookCall(`document.body.innerText.includes("认知巩固共享预算")`), true);
  await run(`document.querySelector('button[aria-label="指令与诊断"]').click()`);
  await wait(()=>run('[...document.querySelectorAll("button")].some(b=>b.textContent.includes("指令A"))'),'instructions list not loaded');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent.includes("指令A")).click()');
  await wait(()=>run('[...document.querySelectorAll("button")].some(b=>b.textContent==="修改")'),'instruction edit button missing');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="修改").click()');
  await wait(()=>run('!!document.querySelector("textarea")'),'instruction editor textarea missing');
  await run(`(()=>{const e=document.querySelector("textarea");Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,"value").set.call(e,"未保存草稿A");e.dispatchEvent(new Event("input",{bubbles:true}));})()`);
  await wait(()=>run('[...document.querySelectorAll("[role=tab]")].some(e=>e.textContent.includes("请求快照"))'),'context tab missing');
  await run('[...document.querySelectorAll("[role=tab]")].find(e=>e.textContent.includes("请求快照")).click()');
  await wait(()=>run('[...document.querySelectorAll("summary")].some(e=>e.textContent==="当前上下文")'),'live context entry missing');
  await run('[...document.querySelectorAll("summary")].find(e=>e.textContent==="当前上下文").click()');
  await wait(()=>run('document.body.textContent.includes("Fictional current task") && document.body.textContent.includes("1234 tokens")'),'live context missing actual checkpoint and token evidence');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent.includes("fictional-snapshot-model")).click()');
  await wait(()=>run('document.body.textContent.includes("snap-step-2")'),'snapshot detail not loaded');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="第 1 轮").click()');
  await wait(()=>run('document.body.textContent.includes("snap-step-1")'),'snapshot step switch failed');
  await run(`document.querySelector('input[aria-label="说话方式"]').click()`);
  await wait(async()=>voiceStyle.enabled && await run('[...document.querySelectorAll("button")].some(b=>b.textContent==="结束断点"&&!b.disabled)'),
    'voice style save did not finish before checkpoint close');
  await run(`(()=>{const e=document.querySelector('[aria-label="说话方式正文"]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'stale voice draft');e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
  voiceStyle={...voiceStyle,text:'New voice from other device'};
  const voiceButton=label=>run(`[...document.querySelector('[aria-label="说话方式正文"]').closest('section').querySelectorAll('button')].find(b=>b.textContent===${JSON.stringify(label)}&&!b.disabled).click()`);
  for(let i=1;i<=2;i++){await voiceButton('保存');await wait(async()=>voiceWrites.length===i&&await run(`document.body.textContent.includes("别处更新，未覆盖") && [...document.querySelector('[aria-label="说话方式正文"]').closest('section').querySelectorAll('button')].some(b=>b.textContent==="保存"&&!b.disabled)`), 'voice conflict must reject every stale save');}
  assert.ok(voiceWrites.every(b=>b.previous_text==='Fictional speaking style'));assert.equal(voiceStyle.text,'New voice from other device');
  assert.equal(await run(`document.querySelector('[aria-label="说话方式正文"]').value`),'stale voice draft');await voiceButton('取消');
  await run('window.confirm=()=>true;[...document.querySelectorAll("button")].find(e=>e.textContent==="结束断点").click()');
  await wait(()=>checkpoint.status==='closed','checkpoint close did not use the real endpoint');
  // Diagnostics tab: time filter and trace across tab switches
  await run('[...document.querySelectorAll("[role=tab]")].find(e=>e.textContent.includes("系统诊断")).click()');
  await wait(()=>run('document.body.textContent.includes("fixture diagnostics unavailable")'),'diagnostics failure not displayed');
  assert.equal(await run('!document.body.textContent.includes("这段时间没有匹配的失败")'),true);
  diagnosticUnavailable=false;
  await run(`(()=>{const s=document.querySelector("select");s.value="168";s.dispatchEvent(new Event("change",{bubbles:true}));})()`);
  await wait(()=>run('document.body.textContent.includes("这段时间没有匹配的失败") && !document.body.textContent.includes("fixture diagnostics unavailable")'),'diagnostics empty state did not recover');
  await run(`(()=>{const s=document.querySelector("select");s.value="72";s.dispatchEvent(new Event("change",{bubbles:true}));})()`);
  await wait(()=>run('document.body.textContent.includes("异常-72h")'),'diagnostics issues not loaded');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="查看这一轮").click()');
  await wait(()=>run('document.body.textContent.includes("trace-tr-72")'),'diagnostics trace not loaded');
  assert.deepEqual(diagnosticTraces,[{request_id:'tr-72',run_id:'wake-72',call_id:'tool-call-72'}]);
  assert.equal(await run('document.body.textContent.includes("tool-call-72") && !document.body.textContent.includes("unrelated-tool-call")'),true);
  await run(`(()=>{const s=document.querySelector("select");s.value="24";s.dispatchEvent(new Event("change",{bubbles:true}));})()`);
  await wait(()=>run('document.body.textContent.includes("异常-24h") && !document.body.textContent.includes("trace-tr-72")'),'diagnostics time filter did not refresh or clear trace');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="查看这一轮").click()');
  await wait(()=>run('document.body.textContent.includes("trace-tr-24")'),'request-only diagnostics trace not loaded');
  assert.deepEqual(diagnosticTraces[1],{request_id:'tr-24'});
  const instructionReads=()=>requests.filter(([method,url])=>method==='GET'&&url==='/api/instructions').length;
  const previousReads=instructionReads();
  await run('[...document.querySelectorAll("[role=tab]")].find(e=>e.textContent.includes("指令集")).click()');
  assert.equal(await run('document.querySelector("textarea")?.value'),'未保存草稿A','instruction draft lost across 3-tab round-trip');
  // Wait for the entry refresh before clicking, then control the old response explicitly.
  const refreshReady=()=>run('document.querySelector("button[aria-label=刷新]")?.disabled===false');
  await wait(()=>instructionReads()>previousReads,'instruction re-entry request did not start');
  await wait(refreshReady,'instruction re-entry refresh did not finish');
  delayNextInstruction=true;
  await run('document.querySelector("button[aria-label=刷新]").click()');
  await wait(()=>typeof releaseInstruction==='function','slow instruction request did not start');
  await run('[...document.querySelectorAll("[role=tab]")].find(e=>e.textContent.includes("请求快照")).click()');
  await wait(()=>run('!![...document.querySelectorAll("[role=tab]")].find(e=>e.textContent.includes("请求快照")&&e.getAttribute("aria-selected")==="true")'),'snapshot tab did not activate');
  instructionPage.categories[0].entries[0].title='指令A（最新）';
  await run('[...document.querySelectorAll("[role=tab]")].find(e=>e.textContent.includes("指令集")).click()');
  await wait(()=>run('document.body.textContent.includes("指令A（最新）")'),'fresh instruction response was not rendered');
  releaseInstruction();
  await wait(refreshReady,'slow instruction request did not finish');
  assert.equal(await run('document.body.textContent.includes("指令A（最新）") && !document.body.textContent.includes("过期指令")'),true,'stale instruction response overwrote fresh list');
  assert.equal(await run('document.querySelector("textarea")?.value'),'未保存草稿A','instruction draft lost after stale refresh guard');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="保存").click()');
  await wait(()=>instructionWrites.length===1,'instruction save not sent');
  assert.deepEqual(instructionWrites[0],{id:'inst-a',text:'未保存草稿A',previous_text:'原文A'});
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent.includes("指令B")).click()');
  await run('window.confirm=()=>true;[...document.querySelectorAll("button")].find(b=>b.textContent.includes("恢复默认")).click()');
  await wait(()=>instructionWrites.length===2,'instruction reset not sent');
  assert.deepEqual(instructionWrites[1],{id:'inst-b',action:'reset',previous_text:'原文B'});
  await run(`document.querySelector('button[aria-label="聊天"]').click()`);
  await wait(()=>run(`!!document.querySelector('button[aria-label="聊天设置"]')`),'chat settings missing');
  await run(`document.querySelector('button[aria-label="聊天设置"]').click()`);
  const editSettingField=async(label,value)=>{
    const input=`document.querySelector('input[aria-label="'+${JSON.stringify(label)}+'"]')`;
    await wait(()=>run(`!!(${input})`),'setting field missing '+label);
    await run(`(()=>{const e=${input};Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(e,${JSON.stringify(value)});e.dispatchEvent(new Event("input",{bubbles:true}));})()`);
    await run(`(${input}).parentElement.querySelector('button').click()`);
  };
  await editSettingField('个性签名','Fictional signature');
  await wait(()=>relationship.user.signature==='Fictional signature','signature did not persist through API');
  await editSettingField('拍一拍','揉了揉{name}的脑袋');
  await wait(()=>relationship.user.pat_text==='揉了揉{name}的脑袋','pat text did not persist through API');
  await editSettingField('备注名','Fixture remark');
  await wait(()=>relationship.user.remark==='Fixture remark','remark did not persist from chat settings');
  await wait(()=>run(`!!document.querySelector('button[aria-label^="拉黑 "]') && !document.querySelector('button[aria-label^="拉黑 "]').disabled`),'block control not ready');
  await run(`document.querySelector('button[aria-label^="拉黑 "]').click()`);
  await wait(()=>run(`!!document.querySelector('[role=alertdialog]')`),'block confirmation dialog missing');
  await run(`[...document.querySelectorAll('[role=alertdialog] button')].find(b=>b.textContent.trim()==='确认拉黑').click()`);
  await wait(()=>relationship.user.blocked,'block not recorded');
  await wait(()=>run(`!!document.querySelector('button[aria-label^="解除拉黑 "]') && !document.querySelector('button[aria-label^="解除拉黑 "]').disabled`),'unblock control not ready');
  await run(`document.querySelector('button[aria-label^="解除拉黑 "]').click()`);
  await wait(()=>run(`!!document.querySelector('[role=alertdialog]')`),'unblock confirmation dialog missing');
  await run(`[...document.querySelectorAll('[role=alertdialog] button')].find(b=>b.textContent.trim()==='解除拉黑').click()`);
  await wait(()=>!relationship.user.blocked,'unblock not recorded');
  await run(`document.querySelector('[aria-label="关闭聊天设置"]').click()`);
  await run(`(()=>{const b=document.querySelector('button[aria-label$="双击拍一拍"]');b.click();b.click()})()`);
  await wait(()=>relationshipWrites.some(x=>x.action==='pat'),'pat did not use the API');
  const viewCalls=view=>hostCalls.filter(c=>c.entry?.includes('?view='+view+'&detached=1'));
  async function openView(view, route, text, railLabel){
    if (railLabel) {
      const target = `document.querySelector('[data-desktop-rail] button[aria-label="'+${JSON.stringify(railLabel)}+'"]')`;
      const open = async () => {
        await run(`(()=>{const b=${target},r=b.getBoundingClientRect();b.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,cancelable:true,button:2,clientX:r.left+20,clientY:r.top+20,screenX:screenX+r.left+20,screenY:screenY+r.top+20}));})()`);
        await wait(()=>run('!!document.querySelector("[popover]:popover-open [role=menuitem]")'),'rail context menu did not open');
      };
      await open();
      win.webContents.sendInputEvent({type:'keyDown',keyCode:'Escape'});
      win.webContents.sendInputEvent({type:'keyUp',keyCode:'Escape'});
      await wait(()=>run('!document.querySelector("[popover]:popover-open")'),'rail context menu did not dismiss via Escape');
      await open();
      assert.ok(await run('(()=>{const r=document.querySelector("[popover]:popover-open").getBoundingClientRect();return r.width>0&&r.left>=0&&r.top>=0&&r.right<=innerWidth&&r.bottom<=innerHeight})()'),'rail context menu clipped outside window');
      const outside = await run('(()=>{const r=document.querySelector("[data-desktop-rail] button[title=VEIL]").getBoundingClientRect();return {x:Math.round(r.left+20),y:Math.round(r.top+20)}})()');
      win.webContents.sendInputEvent({type:'mouseDown',button:'left',clickCount:1,...outside});
      win.webContents.sendInputEvent({type:'mouseUp',button:'left',clickCount:1,...outside});
      await wait(()=>run('!document.querySelector("[popover]:popover-open")'),'rail context menu did not dismiss via outside click');
      await open();
      await run('document.querySelector("[popover]:popover-open [role=menuitem]").click()');
    } else assert.equal(await run(`window.veilDesktop.detachView(${JSON.stringify(view)},{x:0,y:0})`),true);
    let detached;await wait(()=>{detached=BrowserWindow.getAllWindows().find(w=>w.webContents.getURL().endsWith('/ui/dist/index.html?view='+view+'&detached=1'));return !!detached},'detached '+view+' did not load');
    const call=s=>detached.webContents.executeJavaScript(s);
    await wait(()=>viewCalls(view).some(c=>c.path.split('?')[0]===route && c.status===200),'detached '+view+' failed '+route);
    if(text)await wait(()=>call(`document.body.textContent.includes(${JSON.stringify(text)})`),'detached '+view+' missing real fixture '+text);
    await wait(()=>call('!!document.querySelector("main")'),'detached page absent '+view);
    await checkChrome('detached '+view,detached,call);
    await new Promise(r=>setTimeout(r,200));
    assert.deepEqual(viewCalls(view).filter(c=>c.status!==200),[],'unexpected request failure in '+view);
    return {detached,call};
  }
  async function closeView(view,winData){
    await winData.call('window.veilDesktop.windowControl("close")');
    await wait(()=>winData.detached.isDestroyed(),'detached close failed '+view);
    assert.equal(win.isDestroyed(),false);
  }
  busy=true;
  const activity=await openView('activity','/api/pending-approvals','fixture-tool','自主活动');
  assert.equal(await activity.call('!!document.querySelector("[data-chat-scroll]")'),false);
  assert.equal(await activity.call('[...document.querySelectorAll("button")].some(b=>b.textContent.includes("\u505c\u6b62\u6267\u884c"))'),false);
  const blockedActivity = new Map([
    ['/api/health', null], ['/api/chat/together', null], ['/api/character-page', {action:'load_response_directive'}],
  ]);
  for (const [route, body] of blockedActivity) {
    assert.equal(await activity.call(`window.veilDesktop.request(${JSON.stringify(route)}, ${JSON.stringify(body)}).then(r=>r.status)`),403,route);
  }
  await activity.call('window.veilDesktop.windowControl("minimize")');await wait(()=>activity.detached.isMinimized(),'detached minimize did not affect source');assert.equal(win.isMinimized(),false);activity.detached.restore();
  await activity.call('document.querySelector("[aria-label=合回主窗口]").click()');
  await wait(()=>activity.detached.isDestroyed(),'merge-back did not close detached window');
  await wait(()=>run('document.body.textContent.includes("fixture-tool")'),'merge-back did not select activity in the main window');
  // PendingApprovals + AutonomousActivityView: approve card once, toggle switch, freeze/resume
  pendingApprovals=[{id:'ap-smoke',status:'pending',kind:'action',prompt:'允许执行测试动作'}];
  await run('document.querySelector("button[aria-label=刷新申请列表]").click()');
  await wait(()=>run('document.body.textContent.includes("允许执行测试动作")'),'pending approval card not rendered in activity');
  const approvalColor=()=>run('getComputedStyle(document.querySelector("[data-approval-id=ap-smoke]")).backgroundColor');
  const previousApprovalColor=await approvalColor();
  await run('document.querySelector("button[aria-label=统一配置]").click()');
  await wait(()=>run('[...document.querySelectorAll("button")].some(b=>b.textContent.trim()==="外观与偏好")'),'appearance tab missing');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent.trim()==="外观与偏好").click()');
  const surfaceSlider='[...document.querySelectorAll("label")].find(e=>e.textContent.includes("整体界面不透明度"))?.querySelector("input[type=range]")';
  await wait(()=>run(`!!(${surfaceSlider})`),'surface opacity slider missing');
  await run(`(()=>{const e=${surfaceSlider};Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(e,"55");e.dispatchEvent(new Event("input",{bubbles:true}));})()`);
  await wait(()=>run('JSON.parse(localStorage.getItem("veil.desktop.appearance")||"{}").surfaceOpacity===0.55'),'surface opacity setting did not update');
  await run('document.querySelector("button[aria-label=自主活动]").click()');
  await wait(()=>run('!!document.querySelector("[data-approval-id=ap-smoke]")'),'approval card missing after opacity change');
  assert.notEqual(await approvalColor(),previousApprovalColor,'approval card ignored desktop surface opacity');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="我同意").click()');
  await wait(()=>approvalWrites.length===1,'approval decision not posted');
  assert.deepEqual(approvalWrites,[{id:'ap-smoke',decision:'approved'}]);
  await wait(()=>run('!document.body.textContent.includes("允许执行测试动作")'),'approved card still visible');
  await run('document.querySelector("button[role=switch][aria-label=自主活动]").click()');
  await wait(()=>activityWrites.length===1,'activity toggle not posted');
  assert.deepEqual(activityWrites,[{enabled:true}]);
  await wait(()=>run('document.querySelector("button[role=switch][aria-label=自主活动]")?.getAttribute("aria-checked")==="true"'),'activity switch did not reflect enabled state from server');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="暂停").click()');
  await wait(()=>run('[...document.querySelectorAll("button")].some(b=>b.textContent==="继续")'),'terminal freeze toggle failed');
  await run('[...document.querySelectorAll("button")].find(b=>b.textContent==="继续").click()');
  busy=false;
  const context=await openView('context','/api/request-snapshots','fictional-snapshot-model');
  assert.ok(await context.call('document.body.textContent.includes("preflight-only · 已发起 0 次")'));
  assert.equal(await context.call('document.querySelectorAll("[role=tab]").length'),1);assert.equal(viewCalls('context').some(c=>c.path==='/api/instructions'),false);
  await context.call('[...document.querySelectorAll("summary")].find(e=>e.textContent==="当前上下文").click()');
  await wait(()=>context.call('document.body.textContent.includes("Fictional current task")'),'detached context lost actual read-only details');
  assert.equal(await context.call(`document.querySelector('textarea[aria-label="说话方式正文"]').readOnly`),true);
  assert.equal(await context.call(`!!document.querySelector('input[aria-label="说话方式"]')`),false);
  await closeView('context',context);
  const profile=await openView('peter','/api/character-page','Fictional persona');
  await profile.call(`([...document.querySelectorAll('h2')].find(h=>h.textContent==='个性').closest('section').querySelector('button')).click()`);
  await profile.call(`(()=>{const e=document.querySelector('[aria-label="个性"]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'stale persona draft');e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
  personaPage={...personaPage,persona:{text:'New persona from other device'}};
  const personaButton=label=>profile.call(`[...document.querySelector('[aria-label="个性"]').closest('section').querySelectorAll('button')].find(b=>b.textContent===${JSON.stringify(label)}&&!b.disabled).click()`);
  for(let i=1;i<=2;i++){await personaButton('保存');await wait(async()=>profileWrites.length===i&&await profile.call(`document.body.textContent.includes("别处更新，未覆盖") && [...document.querySelector('[aria-label="个性"]').closest('section').querySelectorAll('button')].some(b=>b.textContent==="保存"&&!b.disabled)`), 'persona conflict must reject every stale save');}
  assert.ok(profileWrites.every(b=>b.previous_text==='Fictional persona'));assert.equal(personaPage.persona.text,'New persona from other device');
  assert.equal(await profile.call(`document.querySelector('[aria-label="个性"]').value`),'stale persona draft');await personaButton('取消');personaPage={...personaPage,persona:{text:'Fictional persona'}};

  await profile.call(`(async()=>{ const c=document.createElement('canvas'); c.width=c.height=8; const ctx=c.getContext('2d'); ctx.fillStyle='#167da6';ctx.fillRect(0,0,8,8); const blob=await new Promise(resolve=>c.toBlob(resolve,'image/png')); const f=new File([blob],'synthetic-avatar.png',{type:'image/png'});const dt=new DataTransfer();dt.items.add(f);const input=document.querySelector('input[aria-label="更换头像"]');input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true})); })()`);
  await wait(()=>profile.call('!!document.querySelector("dialog[open] .primary-button") && !document.querySelector("dialog[open] .primary-button").disabled'),'shared avatar crop was not ready');
  await profile.call('document.querySelector("dialog[open] .primary-button").click()');
  await wait(()=>profile.call('!![...document.querySelectorAll("button")].find(b=>b.textContent==="恢复默认")'),'avatar save did not update detached profile');
  const savedAvatar=await profile.call('window.veilDesktop.getAvatar()');
  assert.ok(savedAvatar?.startsWith('data:image/png;base64,'));
  assert.deepEqual(await fs.readFile(path.join(temp,'avatar-ghost.png')),Buffer.from(savedAvatar.split(',')[1],'base64'));
  await wait(()=>run(`[...document.querySelectorAll("[data-desktop-rail] img")].some(img=>img.src===${JSON.stringify(savedAvatar)})`),'avatar did not sync to main rail');
  await profile.call('[...document.querySelectorAll("button")].find(b=>b.textContent==="恢复默认").click()');
  await wait(()=>profile.call('!Array.from(document.querySelectorAll("button")).some(b=>b.textContent==="恢复默认")'),'avatar reset did not update detached profile');
  await wait(()=>run(`![...document.querySelectorAll("[data-desktop-rail] img")].some(img=>img.src===${JSON.stringify(savedAvatar)})`),'avatar reset did not sync to main rail');
  assert.equal(await profile.call('window.veilDesktop.getAvatar()'),null);
  assert.deepEqual(await fs.readFile(path.join(temp,'avatar.png')),oldAvatar,'another role changed the historical default-role avatar');
  assert.equal(relationship.user.remark,'Fixture remark');
  assert.equal(await profile.call('window.veilDesktop.request("/api/character-page",{action:"load_response_directive"}).then(r=>r.status)'),200);
  await closeView('peter',profile);
  const me=await openView('me','/api/bookkeeping');await wait(()=>me.detached.webContents.mainFrame.frames.some(f=>f.url.includes('bookkeeping/dist/index.html?view=wallet')),'me must show wallet');await closeView('me',me);
  const userProfile=await openView('my-profile','/api/character-page','Fictional signature','我的主页');
  await wait(()=>userProfile.call('document.body.textContent.includes("Fictional user")'),'detached personal profile missing');
  assert.equal(await userProfile.call('!!document.querySelector("iframe")'),false);
  await closeView('my-profile',userProfile);
  const cog=await openView('brain-cognition','/api/character-page','Fictional uncertain relationship');
  const itemButton=(title,txt)=>cog.call(`[...([...document.querySelectorAll('p')].find(p=>p.textContent===${JSON.stringify(title)}).parentElement.querySelectorAll('button'))].find(b=>b.textContent.trim()===${JSON.stringify(txt)}).click()`);
  await itemButton('Fictional uncertain relationship','锁定');await wait(()=>cognition.learned.relationship.items[0].locked,'relationship lock not saved');
  await wait(()=>cog.call('document.body.textContent.includes("已锁定")'),'locked status not rendered');
  await itemButton('Fictional uncertain relationship','确认生效');await wait(()=>cognition.learned.relationship.items[0].status==='confirmed','relationship confirm not saved');
  await wait(()=>cog.call('!document.body.textContent.includes("确认生效")'),'confirmed status not rendered');
  await itemButton('Fictional old relationship','恢复为当前');await wait(()=>cog.call('document.body.textContent.includes("Fictional restored relationship")'),'restored relationship missing');
  await itemButton('Fictional completed item','重开');await wait(()=>cognition.learned.ongoing.items[0].status==='active','ongoing reopen not saved');
  await wait(()=>cog.call('!document.body.textContent.includes("重开")'),'ongoing reopen not rendered');
  await itemButton('Fictional completed item','编辑');await cog.call(`(()=>{const e=document.querySelector('[aria-label="进行中正文"]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,"value").set.call(e,"Fictional edited ongoing");e.dispatchEvent(new Event("input",{bubbles:true}));})()`);await cog.call('[...document.querySelectorAll("button")].find(b=>b.textContent==="保存").click()');await wait(()=>cog.call('document.body.textContent.includes("Fictional edited ongoing")'),'ongoing edit not rendered');
  await closeView('brain-cognition',cog);
  const mem=await openView('memory','/api/memory/library','Fictional memory title');
  await mem.call('[...document.querySelectorAll("button")].find(b=>b.textContent.includes("Fictional memory title")).click()');await wait(()=>viewCalls('memory').some(c=>c.path==='/api/memory/library?id=mem_fixture'&&c.status===200),'memory detail not loaded');await wait(()=>mem.call('document.body.textContent.includes("Fictional memory detail")'),'memory detail not visible');assert.deepEqual(viewCalls('memory').filter(c=>c.status!==200),[]);await mem.call(`[...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='体检').click()`);
  const visibleInMemory = text => wait(()=>mem.call('document.body.textContent.includes('+JSON.stringify(text)+')'),text);
  await visibleInMemory('Cover preview');
  await mem.call('document.querySelector(".exam-folder").click()');
  await visibleInMemory('Margin note');
  await mem.call('document.querySelector(".exam-resolve").click()');
  await visibleInMemory('✓ 已处理');
  await mem.call('document.querySelector(".exam-chat summary").click()');
  await visibleInMemory('Archive context');
  await mem.call(`(()=>{const s=document.querySelector('select[aria-label="对照期号"]');s.selectedIndex=1;s.dispatchEvent(new Event('change',{bubbles:true}));})()`);
  await visibleInMemory('Checkup 2027-01-01-001');
  assert.equal(await mem.call('document.querySelectorAll(".exam-compare .exam-art img").length'),2);
  await mem.call(`Promise.all([...document.querySelectorAll('.exam-art img')].map(img=>img.decode())).then(()=>true)`);
  assert.equal(await mem.call(`(()=>{
    document.querySelector('.exam-vault').style.width='360px';
    const pair=document.querySelector('.exam-compare');
    pair.scrollLeft=pair.scrollWidth;
    return pair.scrollLeft>0 && pair.lastElementChild.getBoundingClientRect().right<=pair.getBoundingClientRect().right+1;
  })()`),true);
  await closeView('memory',mem);
  for(const [view,route,text] of [
    ['workspace-events','/api/memory/events','Fictional event'],['brain-health','/api/brain/health','Fictional health status'],['brain-recall','/api/brain/recall-turns','fictional-recall-model'],['brain-cognition','/api/character-page','Fictional retained fact'],['life','/api/life',null],['chat','/api/events','Fictional saved history']
   ]){const current=await openView(view,route,text);
    if(view==='life'){
      await wait(()=>current.call('document.body.textContent.includes("Fictional user event") && document.body.textContent.includes("Fictional character event")'),'life list lost author records');
      await current.call(`[...document.querySelectorAll('button[role=tab]')].find(b=>b.textContent.trim()==="Ghost").click()`);
      await wait(()=>current.call('!document.body.textContent.includes("Fictional user event") && document.body.textContent.includes("Fictional character event")'),'life author filter not using canonical author');
      const weeklyRow=title=>`[...document.querySelectorAll('button')].find(b=>b.textContent.includes(${JSON.stringify(title)}))`;
      assert.ok(await current.call('document.body.textContent.includes("Fixture paused task")'));
      const progressToggle='[...document.querySelectorAll("summary")].find(b=>b.textContent.includes("计划进展（最近 1）"))';
      assert.ok(await current.call('document.body.textContent.includes("计划进展（1）")'));
      await current.call(progressToggle+'.click()');
      await wait(()=>current.call('document.body.textContent.includes("更早进展未能读取")'),'missing archive failure');
      await current.call(progressToggle+'.click()');
      await current.call(progressToggle+'.click()');
      await wait(()=>current.call('document.body.textContent.includes("Archived step") && !document.body.textContent.includes("更早进展未能读取")'),'progress retry');
      for(const [button,next] of [['恢复任务','暂停任务'],['暂停任务','恢复任务']]){
        await wait(()=>current.call(`!!${weeklyRow(button)} && !${weeklyRow(button)}.disabled`),button);
        await current.call(`${weeklyRow(button)}.click()`);
        await wait(()=>current.call(`!!${weeklyRow(next)}`),next);
      }
      assert.ok(await current.call(`${weeklyRow('Fictional cancelled weekly')}.textContent.includes('已取消本次')`));
      assert.ok(await current.call(`${weeklyRow('Fictional snoozed weekly')}.textContent.includes('推迟至')`));
      assert.equal(await current.call(`${weeklyRow('Fictional expired weekly')}.textContent.includes('推迟至')`),false);
      await current.call(`${weeklyRow('Fictional cancelled weekly')}.click()`);
      await current.call('[...document.querySelectorAll("button")].find(b=>b.textContent==="恢复待办").click()');
      await wait(()=>current.call(`!${weeklyRow('Fictional cancelled weekly')}.textContent.includes('已取消本次')`),'cancelled occurrence did not reopen');
      await current.call('document.querySelector("button[aria-label=关闭记录]").click()');
      const previousTitle=`${yesterday.getMonth()+1}月${yesterday.getDate()}日`;
      const previousCell=`[...document.querySelectorAll('button[title]')].find(b=>b.title.startsWith(${JSON.stringify(previousTitle)}))`;
      if(!await current.call(`!!${previousCell}`)) await current.call('document.querySelector("button[aria-label=上个月]").click()');
      await current.call(`${previousCell}.click()`);
      const check=`${weeklyRow('Fictional weekly check')}?.parentElement.querySelector('button[aria-pressed]')`;
      await wait(()=>current.call(`(${check})?.disabled===false && (${check})?.getAttribute('aria-pressed')==='false'`),'yesterday weekly check is not actionable');
      await current.call(`${check}.click()`);
      await wait(()=>current.call(`(${check})?.getAttribute('aria-pressed')==='true'`),'yesterday weekly completion not rendered from daily checks');
      await current.call(`${weeklyRow('Fictional weekly check')}.click()`);
      await wait(()=>current.call('[...document.querySelectorAll("button")].some(b=>b.textContent==="撤回完成")'),'yesterday weekly detail missing undo');
      await current.call('[...document.querySelectorAll("button")].find(b=>b.textContent==="撤回完成").click()');
      await wait(()=>current.call(`(${check})?.getAttribute('aria-pressed')==='false'`),'yesterday weekly undo not rendered');
      assert.deepEqual(lifeWrites, [
        { id: 'weekly-cancelled', state: 'active', occurrence_day: fixtureDay, expected_revision: 3 },
        { id: 'weekly-yesterday', state: 'completed', occurrence_day: fixtureYesterday, expected_revision: 3 },
        { id: 'weekly-yesterday', state: 'active', occurrence_day: fixtureYesterday, expected_revision: 4 },
      ]);
      await current.call('document.querySelector("button[aria-label=关闭记录]").click()');
      await current.call('[...document.querySelectorAll("button")].find(b=>b.textContent==="回到今天").click()');
      assert.equal(await current.call('window.veilDesktop.request("/api/chat/together",{since:"2000-01-01"}).then(r=>r.status)'),200);
      assert.equal(await current.call('window.veilDesktop.focusView("chat","date:2026-12-25\\n")'),false);
      assert.equal(await current.call('window.veilDesktop.focusView("chat","file:///forbidden")'),false);
      await wait(()=>current.call('[...document.querySelectorAll("button")].some(b=>b.textContent.trim()==="看当天聊天")'),'detached life lost date-to-chat entry');
      await current.call('[...document.querySelectorAll("button")].find(b=>b.textContent.trim()==="看当天聊天").click()');
      await wait(()=>hostCalls.some(c=>!c.entry.includes('detached=1')&&c.path.startsWith('/api/chat/search?')&&new URL(c.path,'http://test').searchParams.get('day')===fixtureDay&&c.status===200),'life chat date did not reach the main chat search');
    }
    await closeView(view,current);
  }
  const settingsPage=await openView('more','/api/events','Fixture Relay');
  const settingsCall=settingsPage.call;
  await settingsCall(`[...document.querySelectorAll('button')].find(b=>b.textContent.trim().startsWith('内置模型')).click()`);
  await wait(()=>settingsCall(`!!document.querySelector('button[aria-label="编辑内置模型"]')`),'built-in catalog not selected');
  await settingsCall(`document.querySelector('button[aria-label="刷新设置"]').click()`);
  await new Promise(r=>setTimeout(r,400));
  assert.equal(await settingsCall(`!!document.querySelector('button[aria-label="编辑内置模型"]')`),true,'settings refresh lost built-in selection');
  await settingsCall(`[...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='场景分配').click()`);
  await wait(()=>settingsCall(`!!document.querySelector('textarea[aria-label="请求参数 JSON"]')`),'model routing advanced options absent');
  await settingsCall(`[...document.querySelectorAll('summary')].find(b=>b.textContent.trim()==='请求参数').click()`);
  assert.equal(await settingsCall(`JSON.parse(document.querySelector('textarea[aria-label="请求参数 JSON"]').value).reasoning_effort`),'high');
  const modelSelector=`[...document.querySelectorAll('select')].find(e=>[...e.options].some(o=>o.value==='fixture-alt')&&e.value==='fixture')`;
  await settingsCall(`(()=>{const e=${modelSelector};e.focus();e.value='fixture-alt';e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
  await wait(()=>modelWrites.some(x=>x.role==='peter'&&x.model==='fixture-alt'),'model select did not send one explicit role/model write');
  await wait(()=>settingsCall(`JSON.parse(document.querySelector('textarea[aria-label="请求参数 JSON"]').value).reasoning_effort==='low'`),'switched model profile not refreshed');
  assert.deepEqual(modelWrites,[{role:'peter',model:'fixture-alt'}]);
  await wait(()=>settingsCall(`document.activeElement.tagName==='SELECT' && document.activeElement.value==='fixture-alt'`),'model selection lost keyboard focus');
  const settingButton=label=>settingsCall(`[...document.querySelectorAll('button')].find(b=>b.textContent.trim()===${JSON.stringify(label)})?.click()`);
  await settingButton('外观与偏好');
  assert.equal(await settingsCall("document.body.innerText.includes('可操作的软件')"), false);
  await closeView('more',settingsPage);
  const mcpPage=await openView('mcp','/api/mcp','fixture-first-tool');
  const mcpCall=mcpPage.call;
  const gardenButton=`[...document.querySelectorAll('button')].find(b=>b.querySelector('strong')?.textContent==='galatea_garden')`;
  await mcpCall(`(()=>{const e=${gardenButton};e.click();e.focus()})()`);
  await wait(()=>mcpCall('document.body.textContent.includes("fixture-garden-tool")'),'garden service not selected');
  await mcpCall(`document.querySelector('button[aria-label="刷新 MCP"]').click()`);
  await wait(()=>mcpCall('document.body.textContent.includes("fixture-garden-refreshed")'),'MCP refresh lost the selected service');
  assert.equal(await mcpCall(`document.activeElement===(${gardenButton})`),true,'selected MCP service lost keyboard focus');
  assert.equal(await mcpCall('window.veilDesktop.openMcpPage("https://fixture.invalid/")'),false);
  await mcpCall(`document.querySelector('a[href="https://galatea.abysslumina.com/"]').click()`);
  await wait(()=>external.includes('https://galatea.abysslumina.com/'),'MCP garden link did not open through host');
  assert.deepEqual(external,['https://galatea.abysslumina.com/']);
  await closeView('mcp',mcpPage);
  const views=['activity','context','peter','my-profile','me','memory','workspace-events','brain-health','brain-recall','brain-cognition','life','more','mcp','chat'];
  for(const view of views){
    const calls=viewCalls(view);
    const expectedConflict=c=>view==='peter' && c.status===409 && c.method==='POST'
      && c.path==='/api/character-page' && c.action==='save_persona';
    assert.equal(calls.filter(expectedConflict).length,view==='peter'?2:0);
    const unexpected=calls.filter(c=>{
      const probe=blockedActivity.get(c.path);
      const expectedDenial=view==='activity' && c.status===403 && blockedActivity.has(c.path)
        && c.method===(probe?'POST':'GET') && c.action===probe?.action;
      return c.status!==200 && !expectedDenial && !expectedConflict(c);
    });
    assert.deepEqual(unexpected,[],'unexpected API failure over entire detached lifetime: '+view);
    console.log(view+': '+[...new Set(calls.filter(c=>c.status===200).map(c=>c.path.split('?')[0]))].join(', '));
  }
  console.log('REACT SMOKE PASS: timeline, canonical send, same-service API forwarding, normal window, ledger frame and thirteen React detached views including cognition, model settings and MCP');
  assert.equal(await fs.readFile(path.join(temp,'chat-custom.css'),'utf8'),oldStyle);
  assert.deepEqual(await fs.readFile(path.join(temp,'appearance-background.png')),oldBackground);
  assert.equal(JSON.parse(await fs.readFile(path.join(temp,'desktop.json'),'utf8')).backgroundExt,'.png');
  const currentChat=()=>BrowserWindow.getAllWindows().find(w=>/ui\/dist\/index\.html$/.test(w.webContents.getURL()));
  const expectRole=async(role,history)=>{await wait(async()=>{const current=currentChat();if(!current)return false;win=current;return run(`document.body.textContent.includes(${JSON.stringify(history)})`);},role+' history not loaded');await wait(async()=>{try{return JSON.parse(await fs.readFile(path.join(temp,'desktop.json'),'utf8')).roleId===role;}catch{return false;}},role+' selection not saved');};
  // Before the first snapshot a detached profile must stay blank, not render chat controls.
  for(const profileView of ['peter','my-profile']){
    releaseProfile=null;delayProfile=true;assert.equal(await run(`window.veilDesktop.detachView(${JSON.stringify(profileView)},{x:0,y:0})`),true);
    let profileWindow;await wait(()=>{profileWindow=BrowserWindow.getAllWindows().find(w=>w.webContents.getURL().endsWith('/ui/dist/index.html?view='+profileView+'&detached=1'));return !!profileWindow&&!!releaseProfile;},profileView+' snapshot not paused');
    const profileCall=s=>profileWindow.webContents.executeJavaScript(s);
    await wait(()=>profileCall('!!document.querySelector("main")'),'profile loading shell was not rendered');assert.equal(await profileCall('!!document.querySelector("textarea")'),false,'cold profile showed chat input');
    releaseProfile();await wait(()=>profileCall('document.body.textContent.includes("Fictional persona") || document.body.textContent.includes("Fictional user")'),'profile did not load after snapshot');
    await closeView(profileView,{detached:profileWindow,call:profileCall});
  }
  assert.ok(trayTips.at(-1).includes('Ghost'));assert.ok(trayAssets.includes('veil.png'));assert.equal(trayAssets.includes('pep.png'),false);
  const saveCover=async (view,color)=>{
    await view.call(`(async()=>{const c=document.createElement('canvas');c.width=16;c.height=8;const ctx=c.getContext('2d');ctx.fillStyle=${JSON.stringify(color)};ctx.fillRect(0,0,16,8);const blob=await new Promise(resolve=>c.toBlob(resolve,'image/png'));const dt=new DataTransfer();dt.items.add(new File([blob],'cover.png',{type:'image/png'}));const input=document.querySelector('input[aria-label="\u4e0a\u4f20\u5c01\u9762"]');input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    await wait(()=>view.call('!!document.querySelector("dialog[open] .primary-button") && !document.querySelector("dialog[open] .primary-button").disabled'),'cover crop not ready');
    await view.call('document.querySelector("dialog[open] .primary-button").click()');
    await wait(()=>view.call(`!!document.querySelector('div[style*="background-image: url"]')`),'cover save not visible');
    return view.call(`document.querySelector('div[style*="background-image: url"]').style.backgroundImage`);
  };
  for(let i=hostCalls.length-1;i>=0;i--)if(hostCalls[i].entry?.includes('view=peter&detached=1'))hostCalls.splice(i,1);
  const ghostCoverPage=await openView('peter','/api/character-page','Fictional persona');const ghostCover=await saveCover(ghostCoverPage,'#d02331');await closeView('peter',ghostCoverPage);
  void run('window.veilDesktop.openAttachment("123456789012345678901234567890ab")').catch(()=>{});
  await wait(()=>attachmentSeen&&!!releaseAttachment,'attachment request did not start');
  void run('window.veilDesktop.request("/api/chat/search?id=pending-role")').catch(()=>{});await wait(()=>!!releaseRead,'pending ordinary read not started');
  delayExit=true;roleChoice=2;const oldGhost=win;void run('window.veilDesktop.chooseCharacter()').catch(()=>{});
  await wait(()=>!!releaseExit,'role exit was not reached');assert.equal(await run('window.veilDesktop.request("/api/health").then(r=>r.status)'),409);releaseExit();
  await expectRole('nova','Nova fictional history');assert.equal(oldGhost.isDestroyed(),true);assert.equal(await run('document.body.textContent.includes("Fictional saved history")'),false);
  releaseRead();await wait(()=>readResult?.status===409,'old ordinary read returned after role change');assert.equal('items' in readResult.data,false);
  releaseAttachment();await wait(()=>attachmentResult===false,'stale attachment was not cancelled');assert.deepEqual(openedAttachments,[],'closed role opened an attachment');assert.equal(requests.some(row=>row[1].startsWith('/media/123456789012345678901234567890ab')),false);
  const novaCoverPage=await openView('peter','/api/character-page','Fictional persona');assert.equal(await novaCoverPage.call(`!!document.querySelector('div[style*="background-image: url"]')`),false,'Nova inherited Ghost cover');const novaCover=await saveCover(novaCoverPage,'#2164b3');assert.notEqual(novaCover,ghostCover);
  await novaCoverPage.call(`[...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='\u6062\u590d\u9ed8\u8ba4').click()`);await wait(()=>novaCoverPage.call(`!document.querySelector('div[style*="background-image: url"]')`),'Nova cover not cleared');await closeView('peter',novaCoverPage);
  roleChoice=1;const oldNova=win;void run('window.veilDesktop.chooseCharacter()').catch(()=>{});
  await expectRole('ghost','Fictional saved history');assert.equal(oldNova.isDestroyed(),true);
  const restoredCoverPage=await openView('peter','/api/character-page','Fictional persona');assert.equal(await restoredCoverPage.call(`document.querySelector('div[style*="background-image: url"]').style.backgroundImage`),ghostCover);await closeView('peter',restoredCoverPage);
  roleChoice=2;failNextRole='nova';void run('window.veilDesktop.chooseCharacter()').catch(()=>{});
  await wait(()=>errors.includes('Fictional startup failure')&&!currentChat(),'failed startup retained stale chat');
  assert.ok(trayTips.at(-1).includes('\u672a\u8fde\u63a5'),'failed start left previous tray identity');
  roleChoice=1;assert.ok(roleClick);roleClick();await expectRole('ghost','Fictional saved history');assert.ok(trayTips.at(-1).includes('Ghost'));
  assert.deepEqual(exits,['ghost','nova','ghost']);
  roleChoice=3;void run('window.veilDesktop.chooseCharacter()').catch(()=>{});await expectRole('peter','Peter fictional history');assert.ok(trayTips.at(-1).includes('Peter'));assert.equal(trayAssets.at(-1),'pep.png');
  roleChoice=1;void run('window.veilDesktop.chooseCharacter()').catch(()=>{});await expectRole('ghost','Fictional saved history');assert.equal(trayAssets.at(-1),'veil.png');
  dropExitReply=true;roleChoice=2;const disconnected=win;const errorCount=errors.length;
  void run('window.veilDesktop.chooseCharacter()').catch(()=>{});
  await wait(()=>errors.length>errorCount&&disconnected.isDestroyed(),'lost exit reply retained the old chat');
  await releaseExit();
  openChatClick();await expectRole('ghost','Fictional saved history');
  assert.deepEqual(exits,['ghost','nova','ghost','ghost','peter','ghost']);
  console.log('ROLE SWITCH PASS: Ghost -> Nova -> Ghost, failed Nova startup, lost exit reply, tray recovery');
  clearTimeout(failsafe);server.close();app.exit(0);
})().catch(e=>{console.error(e);clearTimeout(failsafe);server?.close();app.exit(1)});
