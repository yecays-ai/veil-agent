'use strict';
// Windows Electron smoke: exercise local desktop UI with fictional Agent APIs and media.
const { app, BrowserWindow } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const wait = async (predicate, message) => {
  const end = Date.now() + 20000;
  while (Date.now() < end) { if (await predicate()) return; await new Promise(r => setTimeout(r, 80)); }
  throw new Error(typeof message === 'function' ? await message() : message);
};
let temp, server, mediaPermission;
function wavFixture() {
  const rate=8000,count=8000,data=Buffer.alloc(count*2),wav=Buffer.alloc(44+data.length);
  for(let i=0;i<count;i++)data.writeInt16LE(Math.round(Math.sin(2*Math.PI*440*i/rate)*12000),i*2);
  wav.write('RIFF',0);wav.writeUInt32LE(36+data.length,4);wav.write('WAVEfmt ',8);wav.writeUInt32LE(16,16);
  wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);wav.writeUInt32LE(rate,24);wav.writeUInt32LE(rate*2,28);
  wav.writeUInt16LE(2,32);wav.writeUInt16LE(16,34);wav.write('data',36);wav.writeUInt32LE(data.length,40);data.copy(wav,44);
  return wav;
}
const failSafe = setTimeout(() => { console.error('SMOKE timeout'); app.exit(1); }, 70000);
(async () => {
  temp = await fs.mkdtemp(path.join(os.tmpdir(), 'veil-ui-smoke-'));
  app.setPath('userData', temp);
  await fs.writeFile(path.join(temp, 'desktop.json'), JSON.stringify({
    root: temp, size: 320, detachedViews: [],
    detachedBounds: { activity: { x: 40, y: 50, width: 500, height: 620 } },
  }));
  const token = 'fictional_token_123456789';
  let nextId = 3, pending = null, sends = 0, approvals = 0, images = 0, imageSendAttempts = 0, voices = 0, failVoiceUploadOnce = false;
  let finishQuotedSend;
  let relationshipPosted = null, releaseRelationship, failRelationshipOnce = true;
  let relationshipRows = [
    { id: 'fictional-rel-1', text: 'Fictional relation', status: 'uncertain', source: 'peter', stale_ref: true },
    { id: 'fictional-rel-2', text: 'Stale confirmed relation', status: 'confirmed', source: 'evidence', stale_ref: true },
  ];
  const relationshipRevision = '2026-12-01T12:00:00+00:00';
  const requests = [], approvalBodies = [], cards = [], probeUploads = [], probePosts = [];
  let releasePhoto;
  let contextMode='ready', instructionText='Fictional context instruction.', instructionOverridden=false;
  let mcpState = {enabled:false,services:[]};
  const modelFixture={use:{peter:'a',autonomy:'follow-chat',delegate:'',background:'a',glance:'follow-chat'},endpoints:[],
    models:[{id:'a',label:'Fixture Model',model:'model-one',builtin:true,key_set:true},
      {id:'b',label:'Fixture Model',model:'model-two',builtin:false,endpoint_name:'Test Channel',key_set:true}],
    output_limits:{chat:2048,tools:128},authorized_models:[],request_options:{peter:{temperature:0.8,top_p:0.7}}};
  const activitySwitches = {'/api/activity':false, '/api/glance':false, '/api/quiet-hours':false};
  let mcpRevision = 0;
  let voiceStyle = {available:true, enabled:false, text:'Fictional example.', samples:1, characters:18, limit:100};
  const media = new Map();
  const voiceFixture=wavFixture();
  const lifeDate = offset => {
    const clock = new Date();
    clock.setDate(clock.getDate() + offset);
    return new Date(clock.getTime() - clock.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  };
  const day = lifeDate(0), yesterday = lifeDate(-1), lifeWrites = [];
  let periods = [{start:lifeDate(-4), end:lifeDate(-3)}];
  const dailyChecks = {started:yesterday, days:{[yesterday]:{
    'fictional-daily':{state:'completed', at:yesterday+'T16:00:00', by:'Mira'}
  }}};
  const lifeRecords=[
    {id:'early',kind:'event',title:'Early fictional event',date:yesterday,time:'09:00',state:'active',owner:'共同'},
    {id:'late',kind:'event',title:'Late fictional event',date:yesterday,time:'14:00',state:'active',owner:'共同'},
    {id:'fictional-event',kind:'event',title:'Fictional afternoon walk',content:'Along the river',owner:'共同',date:day,state:'active',mood:'',repeat:'none'},
    {id:'fictional-todo',kind:'note',title:'Fictional send weekly note',content:'',owner:'Peter',date:day,state:'active',mood:'',repeat:'none'},
    {id:'fictional-daily',kind:'note',title:'Fictional daily stretch',content:'',owner:'共同',date:day,state:'active',mood:'',repeat:'daily'},
    {id:'fictional-plan',kind:'plan',title:'Fictional organize the studio',content:'',owner:'Peter',date:day,state:'active',mood:'',repeat:'none'}
  ];
  media.set('fictional-reply.wav',{id:'reply',filename:'fictional-reply.wav',type:'audio/wav',bytes:voiceFixture});
  const events = [
    { id: 1, message_id: 'fictional-history', request_id: 'fictional-history-request', kind: 'assistant', text: 'Fictional saved history', history: true, time: new Date().toISOString() },
    { id: 2, message_id: 'fictional-spoken-reply', request_id: 'fictional-reply-request', kind: 'assistant', text: 'Fictional spoken reply', media: { id: 'reply', filename: 'fictional-reply.wav', mime: 'audio/wav' }, history: true, time: new Date().toISOString() }
  ];
  const json = (res, value, status = 200) => { res.statusCode = status; res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify(value)); };
  const readBody = async req => { let raw = ''; for await (const part of req) raw += part; return JSON.parse(raw); };
  server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    requests.push(url.pathname);
    if (url.pathname.startsWith('/media/')) {
      assert.equal(url.searchParams.get('t'), token);
      const item = media.get(decodeURIComponent(url.pathname.slice('/media/'.length)));
      if (!item) { res.statusCode = 404; res.end(); return; }
      res.setHeader('Content-Type', item.type); res.end(item.bytes); return;
    }
    assert.equal(req.headers['x-token'], token, 'Agent API requests must keep the auth header');
    if (url.pathname === '/api/events') {
      json(res, { name: 'Ghost', character_name: 'Ghost', user_name: 'Mira', activity_enabled:activitySwitches['/api/activity'], glance_enabled:activitySwitches['/api/glance'],
        quiet_enabled:activitySwitches['/api/quiet-hours'], quiet_hours:'23:00–07:00', events: events.filter(e => e.id > Number(url.searchParams.get('after') || 0)),
        busy: false, ready: true, stopped: false, stopping: false, pending, models:modelFixture,
        live_context: { voice_style:voiceStyle, turns: [{ time: new Date().toISOString(), kind: 'chat', history_rounds: 20, memory_count: 1, background_count: 2,
          estimated_input_tokens: 9000, tools: [{ tool: 'send_message', state: '成功' }, { tool: 'send_message', state: '成功' }] }] } });
    } else if (url.pathname === '/api/chat/search' && url.searchParams.get('favorites') === '1') {
      json(res,{items:[{id:'archived-favorite',sender:'assistant',text:'Previously saved message',character_favorite:true}],more:false});
    } else if (url.pathname === '/api/voice-style') {
      voiceStyle = {...voiceStyle, ...(await readBody(req))};json(res,{voice_style:voiceStyle});
    } else if (url.pathname === '/api/request-snapshots') {
      if(contextMode==='error'){json(res,{error:'Fictional snapshot read failure'},500);return;}
      json(res,{items:contextMode==='empty'?[]:Array.from({length:10},(_,index)=>({request_id:'context-'+index,kind:'chat',model:'fake',steps:1}))});
    } else if (url.pathname === '/api/request-snapshot') {
      const id=url.searchParams.get('id');
      if(id==='missing'){json(res,{error:'Fictional missing snapshot'},404);return;}
      if(id==='context-0')await new Promise(resolve=>setTimeout(resolve,120));
      json(res,{request_id:id,steps:[{kind:'chat',model:'fake',sent:true,complete:true,tools_complete:true,
        comparison:{request_id:'previous',changes:['变化','未变'],removed:[],tools_changed:false},
        blocks:[{role:'system',label:'system.facts',title:'Fictional system instruction',text:instructionText,
          chars:instructionText.length,bytes:instructionText.length,source:instructionOverridden?'persona/instructions/system.facts.md':'veil/prompts/defaults/system.facts.md',instruction_id:'system.facts'},
          {role:'system',label:'memory.learned',title:'Fictional Brain memory',text:'Fictional memory',chars:16,source:'Brain',instruction_id:null}]}]});
    } else if (url.pathname === '/api/instructions') {
      if(contextMode==='error'){json(res,{error:'Fictional instruction read failure'},500);return;}
      if(req.method==='POST'){const body=await readBody(req);instructionText=body.text;instructionOverridden=true;}
      const page={categories:[{title:'Identity',entries:[{id:'system.facts',title:'Fictional system instruction',kind:'text',editable:true,text:instructionText,source:instructionOverridden?'persona/instructions/system.facts.md':'veil/prompts/defaults/system.facts.md',overridden:instructionOverridden}]}]};
      json(res,req.method==='POST'?{page}:page);
    } else if (url.pathname === '/api/config/overview') {
      assert.equal(req.method, 'GET');
      json(res, { schema_version: 1, entries: [{ label: 'Fictional background',
        configured: { status: 'known', value: 'builtin:next', source: 'saved' },
        effective: { status: 'known', value: 'builtin:current', source: 'startup' },
        apply_mode: 'restart', pending_restart: true, readiness: 'missing' }] });
    } else if (url.pathname === '/api/send') {
      const body = await readBody(req);
      if (body.text.includes('fictional quoted draft')) {
        assert.ok(body.text.includes('> Fictional saved history'), 'chosen quote did not reach the send API');
        await new Promise(resolve => { finishQuotedSend = resolve; });
        events.push({ id: nextId++, message_id: body.request_id, kind: 'user', text: body.text, request_id: body.request_id, time: new Date().toISOString() });
        json(res, {}); return;
      }
      if (body.media?.id?.startsWith('fictional-voice')) {
        assert.equal(body.text, '[voice message]', 'recording is submitted before transcription completes');
        assert.equal(body.request_id, `voice-send-${body.media.id}`);
      }
      if (body.media?.id?.startsWith('probe-')) {
        probePosts.push(body);
        if (body.media.id === 'probe-offline') { res.destroy(); return; }
        if (body.media.id === 'probe-storage') {
          json(res, {error:'media_storage', message:'测试：图片存储磁盘满了'}, 500); return;
        }
      }
      if (body.media?.id === 'fictional-image' && imageSendAttempts++ === 0) {
        events.push({ id: nextId++, kind: 'message_removed', message_id: body.request_id });
        json(res, { ok: true }); return;
      }
      if (body.text === 'fictional hello') {
        sends++; events.push({ id: nextId++, message_id: body.request_id, kind: 'user', text: body.text, request_id: body.request_id, time: new Date().toISOString() });
        pending = nextId; events.push({ id: nextId++, kind: 'approval', text: 'Fictional permission request', time: new Date().toISOString() });
      } else {
        sends++;
        const attached = body.media ? [...media.values()].find(x => x.id === body.media.id) : null;
        events.push({ id: nextId++, message_id: body.request_id, kind: 'user', text: body.text, request_id: body.request_id,
          media: attached?.eventMedia, time: new Date().toISOString() });
        if (body.media?.id?.startsWith('fictional-voice')) setTimeout(() => events.push({ id: nextId++, kind: 'voice_status',
          media: { ...attached.eventMedia, transcript: body.media.id === 'fictional-voice' ? 'fictional voice transcript' : 'fictional retry transcript' }, time: new Date().toISOString() }), 180);
      }
      json(res, {});
    } else if (url.pathname === '/api/approve') {
      const body = await readBody(req);
      approvalBodies.push(body); approvals++; pending = null; json(res, {});
    } else if (url.pathname === '/api/media') {
      const body = await readBody(req); assert.equal(body.mime, 'image/jpeg');
      images++;
      const id = body.name.startsWith('probe-') ? path.parse(body.name).name : 'fictional-image';
      const filename = id + '.jpg';
      if (id.startsWith('probe-')) probeUploads.push(id);
      if (id === 'probe-first') await new Promise(resolve => { releasePhoto = resolve; });
      const bytes=Buffer.from(body.data,'base64');assert.ok(bytes.length>0&&bytes.length<5*1024*1024);
      const entry = { id, filename, type: 'image/jpeg', bytes,
        eventMedia: { id, filename, mime: 'image/jpeg', kind: 'image', name: body.name } };
      media.set(filename, entry); json(res, { media: entry.eventMedia });
    } else if (url.pathname === '/api/voice') {
      const body = await readBody(req); assert.equal(body.mime, 'audio/wav'); assert.ok(body.data);
      assert.equal(body.send_first, true, 'desktop uploads must start background transcription after delivery');
      if (failVoiceUploadOnce) { failVoiceUploadOnce = false; json(res, { error: 'fictional upload failure' }, 500); return; }
      const id = voices === 0 ? 'fictional-voice' : 'fictional-voice-retry';
      voices++;
      const filename = id + '.wav';
      const entry = { id, filename, type: 'audio/wav', bytes: Buffer.from(body.data, 'base64'),
        eventMedia: { id, filename, mime: 'audio/wav', kind: 'voice', transcript: '' } };
      media.set(filename, entry); json(res, { media: entry.eventMedia }, 202);
    } else if (url.pathname === '/api/message/action') {
      const body = await readBody(req);
      if (body.action === 'memory') json(res, {items:['fictional-memory']});
      else if (['create_transfer', 'create_gift'].includes(body.action)) {
        cards.push(body);
        json(res, {ok:true});
      } else json(res, {error:'unsupported fictional action'}, 400);
    } else if (url.pathname === '/api/stickers') {
      json(res, {packs:[]});
    } else if (url.pathname === '/api/memory/read') {
      json(res, {version:'1',next_offset:null,text:'---\ncreated: 2026-10-26T12:30:00+08:00\ntags:\n- games\n- laughter\n---\nA fictional shared memory.'});
    } else if (url.pathname === '/api/life') {
      if(req.method==='POST'){
        const body = await readBody(req);
        lifeWrites.push(body);
        if (body.period) {
          const {previous, start, end} = body.period;
          periods = periods.filter(period => period.start !== previous).concat({start, end});
          json(res, {periods}); return;
        }
        const prior = lifeRecords.find(item => item.id === body.id);
        const record = prior || {id:body.create_id || 'fictional-'+lifeWrites.length, created_at:new Date().toISOString(),
          owner:'Mira', date:day, state:'active', repeat:'none'};
        Object.assign(record, body);
        if (!prior) lifeRecords.push(record);
        json(res, {record}); return;
      }
      json(res, {records:lifeRecords, periods, daily_checks:dailyChecks, folded:0});
    } else if (url.pathname === '/api/mcp') {
      if(req.method==='POST'){
        const body=await readBody(req);
        if(body.revision!==mcpRevision){json(res,{error:'revision conflict'},409);return}
        mcpState={enabled:body.enabled,services:body.services};mcpRevision++;
      }
      json(res,{...mcpState,revision:mcpRevision,services:mcpState.services.map(item=>({...item,status:mcpState.enabled&&item.enabled?'connected':'off',tools:mcpState.enabled&&item.enabled?['echo']:[],error:null}))});
    } else if (Object.hasOwn(activitySwitches,url.pathname)) {
      if(req.method==='POST')activitySwitches[url.pathname]=(await readBody(req)).enabled;
      json(res, { enabled: activitySwitches[url.pathname] });
    } else if (url.pathname === '/api/bookkeeping') {
      json(res,{accounts:[],categories:[],transactions:[],prefs:{bookName:'Fictional ledger',homeHeadline:'Fixture',monthStartDay:1,walletPrefs:{}},wallet:{pocket_cents:0,savings_cents:0,goal:null,goal_remaining_cents:null,transactions:[]}});
    } else if (url.pathname === '/api/budget/summary') {
      const totals = { spent_cny: '0.18', limit_cny: '30', remaining_cny: '29.82' };
      json(res, { schema_version: 1, day, month: day.slice(0, 7), daily: totals, monthly: { ...totals, limit_cny: '800', remaining_cny: '799.82' }, pending_cny: '0.00', ledger_unverified: false, categories: [{ id: 'autonomy', spent_cny: '0.18', pending_cny: '0.00', limit_cny: '10' }] });
    } else if (url.pathname === '/api/brain/overview') {
      json(res, {
        schema_version: 1, source: 'brain.db',
        counts: { active: 128, pinned: 14, archived: 9, tombstones: 2, pending_vector: 0, events_total: 18, events_pending_story: 1, events_pending_review: 0, week_added: 6, week_updated: 4 },
        trends: { '7d': [{ label: 'Mon', added: 1, updated: 0 }, { label: '今天', added: 2, updated: 1 }], '30d': [{ label: '第1周', added: 4, updated: 2 }] },
        layers: [{ id: 'core', name: 'Brain 核心存储', status_text: '已启用 · 就绪 · 运行中', tone: 'good' }, { id:'vector', name:'向量索引', status_text:'受保护 · 就绪', tone:'good', protected_reason:'异常时使用关键词检索' }],
        activities: [{ time: new Date().toISOString(), kind: 'write', title: '整理回忆 · 书店约定', detail: '示例活动轨迹', memory_id: 'fictional-mem-1' }],
        health_summary: { status: 'good', status_label: '系统健康，零异常', good_count: 9, warn_count: 0, error_count: 0 },
        health_scanned_at: new Date().toISOString(),
      });
    } else if (url.pathname === '/api/brain/recall-turns') {
      json(res, {items:[{request_id:'fixture', summary:'Fixture recall turn', model:'synthetic', purpose:'chat'}], total:1});
    } else if (url.pathname === '/api/memory/library') {
      json(res, { total: 1, filtered: 1, offset: 0, limit: 30, source: 'brain.db', items: [{ memory_id: 'fictional-mem-1', title: '周末书店散步', updated_at: new Date().toISOString(), kind: 'memory', bucket: 'dynamic', pinned: true, recalled: 3, version_count: 1, sha256: 'abc123456789', why: '约定周六去旧书店', body: '周五晚上约定去松风旧书店买手绘地图。', event: { event_id: 'fictional-ev-1', title: '书店与雨天' } }] });
    } else if (url.pathname === '/api/memory/events') {
      json(res, { events: [{ event_id: 'fictional-ev-1', title: '书店与雨天', summary: '约定下雨天逛松风旧书店。', first_at: new Date().toISOString(), last_at: new Date().toISOString() }] });
    } else if (url.pathname === '/api/memory/event') {
      json(res, { event: { event_id: 'fictional-ev-1', title: '书店与雨天', story: '两人约定下雨天去松风旧书店买地图。', first_at: new Date().toISOString(), last_at: new Date().toISOString() }, linked_memories: [{ memory_id: 'fictional-mem-1', title: '周末书店散步' }], stages: [{ stage_title: '起因', summary: '聊到下雨天喜欢看老地图。' }] });
    } else if (url.pathname === '/api/peter-page') {
      if (req.headers['x-token'] !== token) {
        json(res, { error: 'token' }, 403); return;
      }
      if (req.method === 'POST') {
        const body = await readBody(req);
        if (body.action === 'save_relationship') {
          relationshipPosted = body;
          if (failRelationshipOnce) {
            failRelationshipOnce = false;
            json(res, { error: '测试：关系已被另一窗口修改' }, 409);
            return;
          }
          if (!releaseRelationship) await new Promise(resolve => { releaseRelationship = resolve; });
          relationshipRows = body.items.map(row => row.id === 'fictional-rel-1'
            ? { ...row, source: 'lan', stale_ref: false }
            : row);
        }
      }
      json(res, {
        persona: { text: 'Fictional authenticated profile' }, background: { text: '' },
        user_persona: null,
        learned: { available: true, sections: { facts: { text: '' }, growth: { text: '' } },
          ongoing: { items: [] }, relationship: { updated_at: relationshipRevision, items: relationshipRows }, max_bytes: 6200 },
      });
    } else if (url.pathname === '/api/peter-page/versions') {
      json(res, { items: [{ time: new Date().toISOString(), reason: '确认周末出行偏好', diff: ['- 旧记录', '+ 新增旧书店偏好'] }] });
    } else if (url.pathname === '/api/diagnostics/trace') {
      json(res, { turns: [{ request_id: 'req-demo-1', model: 'fictional-model', time: new Date().toISOString(), retrieval_mode: 'hybrid', recall: { retrieval_mode: 'hybrid', relationship_base: ['关系底座'], opening: ['fictional-mem-1'], items: [{ memory_id: 'fictional-mem-1', title: '周末书店散步', score: 0.92 }] }, costs: { total_cost: '0.004' } }] });
    } else if (url.pathname === '/api/brain/health' || url.pathname === '/api/brain/health/scan') {
      json(res, {
        ...(url.searchParams.get('format') === 'markdown' ? {markdown: 'Fictional paired health report'} : {}),
        settings: { enabled: true, schedule: 'daily_night', idle_only: true },
        report: {
          schema_version: 1, scanned_at: new Date().toISOString(), duration_ms: 18, read_only: true,
          stats: { active_memories: 128, events_total: 18, vectors_total: 128 },
          summary: { status: 'good', status_label: '系统健康，零异常', total_checks: 9, good_count: 9, warn_count: 0, error_count: 0 },
          checks: [{ id: 'H-1', title: '结构规范与元数据完整性', severity: 'good', status_label: '全部规范', impact: '所有活跃记忆结构完整。', object: 'memories', basis: '确定性字段核对', source: 'brain.db (?mode=ro)', confidence: '高可信', evidences: [] }],
        },
      });
    } else if (url.pathname === '/api/brain/health/settings') {
      const body = await readBody(req);
      json(res, { ok: true, settings: body });
    } else if (url.pathname === '/api/brain/health/export') {
      json(res, { schema_version: 1, format: 'markdown', text: '# VEIL Brain 只读健康报告（预览示例）\n' });
    } else if (url.pathname === '/api/windows-apps') {
      json(res, { apps: [], candidates: [] });
    } else if (url.pathname === '/api/models/use') {
      const body=await readBody(req);modelFixture.use[body.role]=body.model;
      json(res,{models:modelFixture});
    } else if (url.pathname === '/api/models') {
      if(req.method==='POST'){const body=await readBody(req);modelFixture.request_options=body.request_options;}
      json(res, { ok: true, limits:{daily_cny:30,monthly_cny:800},models:modelFixture });
    } else if (url.pathname === '/api/diagnostics/overview') {
      json(res, {
        schema_version: 1,
        generated_at: new Date().toISOString(),
        runtime: { status: 'ready', version: 'P4-P5 Preview', mode: 'isolated' },
        modules: { brain: 'ok', mcp: 'ok', memory: 'ok', scheduler: 'ok' },
        config_checks: [],
        issues: [],
      });
    } else if (url.pathname === '/api/diagnostics/report' && url.searchParams.get('scope') === 'overview') {
      json(res, {text: 'Fictional diagnostics report via Electron IPC'});
    } else {
      json(res, { error: 'not found' }, 404);
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = `http://127.0.0.1:${server.address().port}`;
  const backend = require('../backend.cjs');
  backend.connect = async () => ({ url: `${origin}/?t=${token}`, origin, name:'Ghost', character_name:'Ghost', user_name:'Mira' });
  backend.validRoot = async () => true;
  mediaPermission = require('../main.cjs');
  app.setPath('userData', temp);
  app.setPath('sessionData', path.join(temp, 'session'));
  await app.whenReady();
  const output = path.join(__dirname, '../test-output');
  await fs.mkdir(output, {recursive:true});
  const screenshot = async (window, name) => fs.writeFile(path.join(output, name), (await window.webContents.capturePage()).toPNG());
  let pet;
  await wait(() => { pet = BrowserWindow.getAllWindows().find(w => w.webContents.getURL().endsWith('pet.html')); return pet?.isVisible(); }, 'pet not visible');
  assert.equal(pet.getBounds().width, 320);
  const prefs = pet.webContents.getLastWebPreferences();
  assert.equal(prefs.contextIsolation, true); assert.equal(prefs.sandbox, true); assert.equal(prefs.nodeIntegration, false);
  await wait(() => pet.webContents.executeJavaScript('document.querySelector("img").complete && document.querySelector("img").naturalWidth > 0'), 'Peter image missing');
  const toggle = () => pet.webContents.executeJavaScript('document.querySelector("#pet-toggle").dispatchEvent(new KeyboardEvent("keydown", {key:"Enter",bubbles:true}))');
  await toggle();
  let chat;
  await wait(() => { chat = BrowserWindow.getAllWindows().find(w => w !== pet); return chat?.isVisible(); }, 'chat not visible');
  chat.webContents.on('console-message', (_event, level, message, line, sourceId) => console.log(`CHAT CONSOLE level=${level} ${sourceId}:${line} ${message}`));
  chat.webContents.on('render-process-gone', (_event, details) => console.error('CHAT RENDER PROCESS GONE', JSON.stringify(details)));
  await wait(async () => {
    try { return await chat.webContents.executeJavaScript('document.body.textContent.includes("Fictional saved history")'); }
    catch { return false; }
  }, 'history missing');
  assert.equal(await chat.webContents.executeJavaScript('document.title'), 'Ghost');
  assert.equal(await pet.webContents.executeJavaScript('document.querySelector("img").alt'), 'Ghost');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("[data-life-owner=character]").textContent'), 'Ghost');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("[data-life-owner=user]").textContent'), 'Mira');
  if (process.env.VEIL_WORKSPACE_PREVIEW === '1') {
    clearTimeout(failSafe);
    app.once('will-quit', () => server?.close());
    await chat.webContents.executeJavaScript('document.querySelector("[data-workspace-page=brain-home]")?.click()');
    console.log('PREVIEW READY: keeping isolated workspace preview open until closed.');
    return;
  }
  // P2-2: use the workspace navigation, not the old sidebar click-only loader.
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("instructions")');
  await wait(()=>chat.webContents.executeJavaScript('document.querySelector("#instructions-list").textContent.includes("Fictional system instruction")'),'instructions stuck loading from workspace navigation');
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("context")');
  await wait(()=>chat.webContents.executeJavaScript('document.querySelectorAll("#snapshot-list button").length===10 && document.querySelector("#snapshot-detail").textContent.includes("context-0")'),'real-time context did not load');
  for(let index=0;index<10;index++){
    await chat.webContents.executeJavaScript(`document.querySelectorAll('#snapshot-list button')[${index}].click()`);
    await wait(()=>chat.webContents.executeJavaScript(`document.querySelector('#snapshot-detail').textContent.includes('请求 context-${index} ·')`),'snapshot did not finish loading');
  }
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll("#snapshot-detail .snap-block[open]").length'),0,'context modules should start collapsed');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll("#snapshot-detail .snap-block")[1].querySelector("button")===null'),true,'Brain memory must stay read-only');
  await chat.webContents.executeJavaScript('document.querySelector("#snapshot-detail .snap-block button").click()');
  await wait(()=>chat.webContents.executeJavaScript('!!document.querySelector(".instr-editor")'),'instruction edit link did not open existing editor');
  await chat.webContents.executeJavaScript('document.querySelector(".instr-editor").value="Fictional edited context instruction.";document.querySelector(".instr-editor").parentElement.querySelector("button").click()');
  await wait(()=>instructionOverridden,'instruction edit not saved');
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("context")');
  await wait(()=>chat.webContents.executeJavaScript('document.querySelector("#snapshot-detail").textContent.includes("persona/instructions/system.facts.md")'),'override provenance missing');
  if(process.env.VEIL_CONTEXT_SCREENSHOT)await fs.writeFile(process.env.VEIL_CONTEXT_SCREENSHOT,(await chat.webContents.capturePage()).toPNG());
  contextMode='empty';
  await chat.webContents.executeJavaScript('document.querySelector("#snapshots-refresh").click()');
  await wait(()=>chat.webContents.executeJavaScript('document.querySelector("#snapshot-list").textContent.includes("还没有")'),'snapshot empty state missing');
  contextMode='error';
  await chat.webContents.executeJavaScript('document.querySelector("#snapshots-refresh").click();window.veilWorkspace.go("instructions")');
  await wait(()=>chat.webContents.executeJavaScript('document.querySelector("#snapshot-list").textContent.includes("Fictional snapshot read failure") && document.querySelector("#instructions-list").textContent.includes("Fictional instruction read failure")'),'load errors did not replace loading placeholders');
  contextMode='ready';
  assert.equal(await chat.webContents.executeJavaScript('window.veilDesktop.detachView("context",{x:800,y:400})'),true);
  let snapshotWindow;
  await wait(()=>{snapshotWindow=BrowserWindow.getAllWindows().find(w=>w.webContents.getURL().includes('view=context'));return snapshotWindow?.webContents.executeJavaScript('document.querySelector("#snapshot-detail").textContent.includes("请求 context-0 ·")')},async()=> 'detached context did not load: '+await snapshotWindow?.webContents.executeJavaScript('JSON.stringify({page:document.body.dataset.currentPage,list:document.querySelector("#snapshot-list").textContent,detail:document.querySelector("#snapshot-detail").textContent})'));
  const clipboard = require('electron').clipboard, originalCopy = clipboard.writeText;
  let copiedWorkspace;
  clipboard.writeText = text => {copiedWorkspace = text;};
  try {
    await snapshotWindow.webContents.executeJavaScript('window.veilDesktop.copyText("Synthetic workspace clipboard")');
    assert.equal(copiedWorkspace, 'Synthetic workspace clipboard');
  } finally { clipboard.writeText = originalCopy; }
  assert.equal(await snapshotWindow.webContents.executeJavaScript('document.querySelector("#context-snapshots").scrollWidth<=document.querySelector("#context-snapshots").clientWidth'),true,'snapshot source summaries must fit the narrow window');
  await snapshotWindow.webContents.executeJavaScript('document.querySelector("#snapshot-detail .snap-block button").click()');
  let instructionsWindow;
  await wait(()=>{instructionsWindow=BrowserWindow.getAllWindows().find(w=>w.webContents.getURL().includes('view=instructions'));return instructionsWindow?.webContents.executeJavaScript('document.body.dataset.currentPage==="instructions" && document.querySelector("#instructions-list").textContent.includes("Fictional system instruction")')},'detached instruction editor did not load');
  await wait(()=>instructionsWindow?.webContents.executeJavaScript('!!document.querySelector("#instructions-list details[open] .instr-editor")'),'the detached instructions window did not open the chosen instruction');
  assert.equal(await instructionsWindow.webContents.executeJavaScript('document.querySelector("#instructions-list details[open] .instr-editor").value.includes("Fictional")'),true,'the detached window must edit the instruction the snapshot named');
  await instructionsWindow.webContents.executeJavaScript('setTimeout(()=>document.querySelector("#merge-view").click(),0);true');
  await wait(()=>instructionsWindow.isDestroyed(),'instructions window did not merge');
  await snapshotWindow.webContents.executeJavaScript('setTimeout(()=>document.querySelector("#merge-view").click(),0);true');
  await wait(()=>snapshotWindow.isDestroyed(),'context window did not merge');
  for (const [view, expected] of [['bookkeeping','?view=home'],['me','?view=wallet&member=lan']]) {
    assert.equal(await chat.webContents.executeJavaScript(`window.veilDesktop.detachView(${JSON.stringify(view)},{x:800,y:400})`),true);
    let detached;
    await wait(()=>{detached=BrowserWindow.getAllWindows().find(w=>w.webContents.getURL().includes('view='+view));
      return detached?.webContents.mainFrame.frames.find(f=>f.url.includes('bookkeeping/dist/index.html'+expected))?.executeJavaScript('!!document.querySelector("#root")?.children.length');},'detached ledger page did not mount: '+view);
    assert.equal(await detached.webContents.mainFrame.frames.find(f=>f.url.includes(expected)).executeJavaScript('Math.abs(document.querySelector("#root").clientWidth-innerWidth)<=2'),true,'detached ledger did not fill its frame');
    await detached.webContents.executeJavaScript('setTimeout(()=>document.querySelector("#merge-view").click(),0);true');
    await wait(()=>detached.isDestroyed(),'detached ledger page did not merge: '+view);
  }
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("chat")');
  assert.equal(await chat.webContents.executeJavaScript(`(() => {
    const input = document.querySelector('.chat-input-shell').getBoundingClientRect();
    const mic = document.querySelector('#voice-hold').getBoundingClientRect();
    return mic.left >= input.left && mic.right <= input.right &&
      Math.abs((mic.top + mic.bottom) - (input.top + input.bottom)) <= 2;
  })()`), true, 'voice-message control must sit centered inside the input field');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#voice-hold").getBoundingClientRect().width >= 30'), true, 'voice-message control must remain visible');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#voice-hold").parentElement.classList.contains("chat-input-shell")'),true,'voice-message control must stay attached to the text field');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll("select").length===document.querySelectorAll(".veil-select-trigger").length'),true,'every native select must have the consistent dropdown control');
  await chat.webContents.executeJavaScript('document.querySelector("#mcp-permission").previousElementSibling.querySelector(".veil-select-trigger").click()');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#mcp-permission").previousElementSibling.querySelector(".veil-select-trigger").getAttribute("aria-expanded")==="true" && document.querySelector(".veil-select-menu.open").children.length===2'),true,'custom dropdown must expose all options');
  await chat.webContents.executeJavaScript('document.querySelector(".veil-select-menu.open").dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:true}))');
  assert.equal(await chat.webContents.executeJavaScript('!document.querySelector(".veil-select-menu.open")'),true,'custom dropdown must close with Escape');
  assert.equal(await chat.webContents.executeJavaScript('window.veilDesktop.detachView("chat",{x:800,y:400})'),true,'chat should detach');
  let detachedChat;
  await wait(()=>{detachedChat=BrowserWindow.getAllWindows().find(w=>w!==pet&&w!==chat&&w.webContents.getURL().includes('view=chat'));return detachedChat?.isVisible()},'detached chat window missing');
  await wait(()=>detachedChat.webContents.executeJavaScript('document.querySelector("#detached-title").textContent === "Ghost · 聊天"'),'detached chat title did not update to the configured identity');
  detachedChat.setSize(360,460);
  await wait(()=>detachedChat.webContents.executeJavaScript('document.body.classList.contains("detached-window") && document.querySelector("#voice-hold").getBoundingClientRect().width>0'),'narrow detached chat did not finish rendering');
  assert.equal(await detachedChat.webContents.executeJavaScript('(()=>{const composer=document.querySelector(".composer").getBoundingClientRect(),shell=document.querySelector(".chat-input-shell").getBoundingClientRect(),mic=document.querySelector("#voice-hold").getBoundingClientRect(),send=document.querySelector("#send").getBoundingClientRect();return shell.width>100&&mic.left>=shell.left&&mic.right<=shell.right&&send.right<=composer.right&&Math.abs(mic.top+mic.bottom-shell.top-shell.bottom)<=2})()'),true,'narrow detached composer must keep the voice control inside its input');
  await detachedChat.webContents.executeJavaScript('document.querySelector("#composer-more").click()');
  assert.equal(await detachedChat.webContents.executeJavaScript('(()=>{const trayEl=document.querySelector("#composer-tray"),tray=trayEl.getBoundingClientRect(),shell=document.querySelector(".chat-input-shell").getBoundingClientRect(),mic=document.querySelector("#voice-hold").getBoundingClientRect(),reply=document.querySelector("#request-reply").getBoundingClientRect();const ok=tray.top>=shell.bottom&&mic.right<=shell.right&&reply.left>=shell.right&&trayEl.scrollWidth<=trayEl.clientWidth;if(ok)return true;return JSON.stringify({trayTop:Math.round(tray.top),shellBottom:Math.round(shell.bottom),micRight:Math.round(mic.right),shellRight:Math.round(shell.right),replyLeft:Math.round(reply.left),scrollWidth:trayEl.scrollWidth,clientWidth:trayEl.clientWidth,hidden:trayEl.hidden,replyPos:getComputedStyle(reply).position});})()'),true,'narrow detached composer must keep the tray below the input and reply outside it');
  await detachedChat.webContents.executeJavaScript('document.querySelector("#composer-more").click()');
  // Detached windows start pinned (settings default), so the first click unpins and the second re-pins.
  await wait(() => detachedChat.webContents.executeJavaScript('document.querySelector("#detached-pin").getAttribute("aria-pressed")==="true"'), 'detached pin should start pinned');
  await detachedChat.webContents.executeJavaScript('document.querySelector("#detached-pin").click()');
  await wait(() => detachedChat.webContents.executeJavaScript('document.querySelector("#detached-pin").getAttribute("aria-pressed")==="false"'), 'detached pin did not turn off');
  await detachedChat.webContents.executeJavaScript('document.querySelector("#detached-pin").click()');
  await wait(() => detachedChat.webContents.executeJavaScript('document.querySelector("#detached-pin").getAttribute("aria-pressed")==="true"'), 'detached pin did not persist back on');
  await detachedChat.webContents.executeJavaScript('document.querySelector("#detached-css").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#more-view").hidden && !!document.querySelector("#custom-css")'), 'detached CSS shortcut did not open the shared editor');

  await detachedChat.webContents.executeJavaScript('setTimeout(()=>document.querySelector("#merge-view").click(),0); true');
  await wait(()=>detachedChat.isDestroyed()&&chat.webContents.executeJavaScript('!document.body.dataset.detachedViews.includes("chat")'),'detached chat did not merge cleanly');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=more]").click();document.querySelector("#config-overview-refresh").click()');
  await wait(() => chat.webContents.executeJavaScript(`(() => {
    const rows=document.querySelector('#config-overview-rows');
    return rows.getClientRects().length>0 && ['builtin:next','builtin:current','待重启','缺少凭据'].every(text=>rows.textContent.includes(text));
  })()`), 'model config overview did not display its read-only runtime evidence');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=life]").click()');
  await wait(()=>chat.webContents.executeJavaScript('!document.querySelector("#life-view").hidden && document.querySelector(".life-overview .life-calendar") && document.querySelector(".life-agenda").textContent.includes("Fictional afternoon walk")'),'life calendar and agenda did not render');
  assert.equal(await chat.webContents.executeJavaScript('getComputedStyle(document.querySelector(".agenda-title")).fontSize'), '15px','life agenda text must remain readable at desktop size');
  await chat.webContents.executeJavaScript('document.querySelector("[data-life-owner=character]").click()');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll(".life-calendar-days button.has-record").length'),1,'Peter-owned todo must remain marked on the calendar');
  await chat.webContents.executeJavaScript('document.querySelector("[data-life-owner=user]").click()');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll(".life-calendar-days button.has-record").length'),0,'Peter-owned todo must be hidden for Lan');
  await chat.webContents.executeJavaScript('document.querySelector("[data-life-kind=note]").click()');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll(".life-sticky .sticky-add input").length'),2,'Lan needs daily and one-off add forms even with no existing notes');
  await chat.webContents.executeJavaScript('document.querySelector("[data-life-owner=all]").click();document.querySelector("[data-life-kind=all]").click()');
  // Real calendar UI across an actual date boundary, using the same isolated Hub.
  const lifeEffects = await chat.webContents.executeJavaScript(`(async () => {
    const q = selector => document.querySelector(selector);
    const button = label => [...document.querySelectorAll('#life-view button')].find(
      b => b.textContent === label || b.getAttribute('aria-label') === label);
    const choose = day => {
      const label = new Date(day + 'T12:00:00').toLocaleDateString('zh-CN', {year:'numeric', month:'long', day:'numeric'});
      let cell = [...document.querySelectorAll('.life-calendar-days button')].find(b => b.getAttribute('aria-label').split('，')[0] === label);
      if (!cell) {
        button(day < q('#life-day').value ? '上个月' : '下个月').click();
        cell = [...document.querySelectorAll('.life-calendar-days button')].find(b => b.getAttribute('aria-label').split('，')[0] === label);
      }
      cell.click();
      return cell;
    };
    const agenda = () => [...document.querySelectorAll('.life-agenda .agenda-title')].map(n => n.textContent);
    const fill = (selector, value) => { q(selector).value = value; };
    const waitFor = async (label, ready) => {
      for (let i=0; i<100; i++) {
        if (ready()) return;
        await new Promise(resolve => setTimeout(resolve, 25));
      }
      throw new Error(label);
    };
    const out = {};
    button('上个月').click();
    out.previous = q('#life-day').value;
    button('下个月').click();
    out.current = q('#life-day').value;
    choose('${yesterday}');
    out.agenda = agenda();
    const historic = button('那天完成了：Fictional daily stretch');
    out.historicReadOnly = historic.disabled;
    historic.click();
    [...document.querySelectorAll('.agenda-title')].find(x => x.textContent === 'Early fictional event').click();
    q('#life-edit').click();
    out.edit = [q('#lf-date').value, q('#lf-time').value];
    fill('#lf-title', 'Edited fictional event');
    q('#lf-save').click();
    await waitFor('calendar edit did not render', () => q('.detail-title')?.textContent === 'Edited fictional event');
    button('＋ 写一条待办').click();
    out.note = [q('#lf-kind').value, q('#lf-date').value];
    fill('#lf-title', 'New fictional todo');
    q('#lf-save').click();
    await waitFor('one-off to-do missing', () => agenda().includes('New fictional todo'));
    button('＋ 写一条待办').click();
    fill('#lf-title', 'Pack orders weekly');
    fill('#lf-repeat', 'weekly');
    q('#lf-save').click();
    await waitFor('weekly to-do not saved', () => q('.detail-title')?.textContent === 'Pack orders weekly');
    choose('${lifeDate(6)}');
    out.weekly = button('还没到这一天：Pack orders weekly')?.disabled;
    choose('${lifeDate(7)}');
    out.notOnOtherDay = !button('还没到这一天：Pack orders weekly');
    button('今天').click();
    out.today = q('#life-day').value;
    button('标记完成：Fictional daily stretch').click();
    await waitFor('daily completion not visible', () => button('改回未完成：Fictional daily stretch'));
    choose('${lifeDate(-3)}');
    out.cycle = q('.life-period-copy').textContent.includes('周期第 5 天');
    button('编辑经期').click();
    fill('#lp-end', '${lifeDate(-2)}');
    q('#lp-save').click();
    await waitFor('period update not rendered', () => !q('#life-detail').classList.contains('open'));
    choose('${lifeDate(-2)}');
    out.periodMarked = q('.life-calendar-days button.selected').classList.contains('calendar-period-day');
    button('＋ 添加截止日').click();
    out.deadline = [q('#lf-kind').value, q('#lf-remind-field').hidden];
    fill('#lf-title', 'Draft due');
    fill('#lf-date', '${lifeDate(20)}');
    q('#lf-save').click();
    await waitFor('deadline countdown missing', () => q('.life-deadlines')?.textContent.includes('还剩 20 天'));
    button('＋ 贴一张').click();
    fill('#ls-content', 'A note without a push');
    q('#ls-save').click();
    await waitFor('sticky note missing', () => q('.life-note-wall .wall-text')?.textContent === 'A note without a push');
    document.querySelector('[data-life-kind=event]').click();
    out.eventCalendar = Boolean(q('.life-calendar'));
    document.querySelector('[data-life-kind=note]').click();
    out.todoView = Boolean(q('.life-sticky'));
    document.querySelector('[data-life-kind=all]').click();
    return out;
  })()`);
  const firstOfMonth = offset => {
    const date = new Date();
    date.setDate(1);
    date.setMonth(date.getMonth() + offset);
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  };
  assert.deepEqual(lifeEffects, {
    previous:firstOfMonth(-1), current:firstOfMonth(0), agenda:['Early fictional event','Late fictional event','Fictional organize the studio'],
    historicReadOnly:true, edit:[yesterday,'09:00'], note:['note',yesterday], weekly:true, notOnOtherDay:true,
    today:day, cycle:true, periodMarked:true, deadline:['deadline',true], eventCalendar:true, todoView:true,
  });
  assert.equal(lifeWrites.length, 7, 'historical completion must not send a write');
  const [edit, note, weekly, tick, period, deadline, sticky] = lifeWrites;
  assert.deepEqual([edit.id, edit.title, note.date, note.kind, weekly.repeat], ['early','Edited fictional event',yesterday,'note','weekly']);
  assert.match(note.create_id, /^[0-9a-f]{32}$/);
  assert.deepEqual(tick, {id:'fictional-daily', state:'completed'});
  assert.deepEqual(period.period, {previous:lifeDate(-4), start:lifeDate(-4), end:lifeDate(-2)});
  assert.deepEqual([deadline.kind, deadline.date, deadline.remind, sticky.content],
    ['deadline',lifeDate(20),false,'A note without a push']);
  lifeRecords.find(row => row.kind === 'sticky').replies = [{at:new Date().toISOString(), content:'A quiet reply'}];
  await chat.webContents.executeJavaScript('loadLife()');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector(".life-note-wall .wall-reply")?.textContent.includes("A quiet reply")'),
    'the same Life view must read the stored reply');
  await screenshot(chat, 'life.png');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=chat]").click()');
  await chat.webContents.executeJavaScript(`(()=>{
    const button=document.querySelector('#sidebar-toggle');
    const initial=document.body.classList.contains('sidebar-collapsed');
    button.click();if(document.body.classList.contains('sidebar-collapsed')===initial)throw new Error('sidebar did not toggle');
    button.click();if(document.body.classList.contains('sidebar-collapsed')!==initial)throw new Error('sidebar did not restore');
    const status=document.querySelector('#activity-work-status'),count=document.querySelector('#activity-count'),dot=document.querySelector('#activity-work-dot');
    window.__railOriginal=[status.textContent,count.textContent,dot.className];
    status.textContent='Fictional rail update';count.textContent='7 条记录';dot.className='status-dot is-busy';
    const tab=document.querySelector('[data-page="context"]');tab.setPointerCapture=()=>{};
    tab.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,pointerId:71,button:0,screenX:100,screenY:100,clientX:100,clientY:100}));
    tab.dispatchEvent(new PointerEvent('pointermove',{bubbles:true,pointerId:71,button:0,screenX:145,screenY:145,clientX:innerWidth+20,clientY:145}));
  })()`);
  await wait(async () => {
    const detail = await chat.webContents.executeJavaScript(`(()=>{
      const status=document.querySelector('#activity-work-status'),count=document.querySelector('#activity-count'),dot=document.querySelector('#activity-work-dot');
      status.textContent='Fictional rail update';count.textContent='7 条记录';dot.className='status-dot is-busy';
      const rail=document.querySelector('#rail-activity-status').textContent, railCount=document.querySelector('#rail-activity-count').textContent, busy=document.querySelector('#rail-activity-dot').classList.contains('is-busy'), detached=document.body.dataset.detachedViews||'';
      if(rail==='Fictional rail update'&&railCount==='7 条记录'&&busy&&detached.includes('context'))return 'ok';
      return JSON.stringify({rail,railCount,busy,detached});
    })()`);
    if (detail === 'ok') return true;
    wait.reason = detail;
    return false;
  }, () => `sidebar drag, rail sync, or context detach failed: ${wait.reason || 'no detail'}`);
  const contextWindow = () => BrowserWindow.getAllWindows().find(w => w !== pet && w !== chat && w.webContents.getURL().includes('view=context'));
  await wait(() => { const win = contextWindow(); return win && !win.webContents.isLoading(); }, 'context tab did not finish loading after detach');
  const detachedContext = contextWindow();
  detachedContext.close();
  await wait(() => detachedContext.isDestroyed() && chat.webContents.executeJavaScript('!document.body.dataset.detachedViews.includes("context")'), 'drag-created context window did not close cleanly');
  await chat.webContents.executeJavaScript(`(()=>{const [status,count,dot]=window.__railOriginal;document.querySelector('#activity-work-status').textContent=status;document.querySelector('#activity-count').textContent=count;document.querySelector('#activity-work-dot').className=dot})()`);
  assert.ok(chat.webContents.getURL().startsWith('file:'), 'desktop chat must load its own local UI');
  const chatPrefs = chat.webContents.getLastWebPreferences();
  assert.equal(chatPrefs.contextIsolation, true); assert.equal(chatPrefs.sandbox, true); assert.equal(chatPrefs.nodeIntegration, false);
  const requestingUrl=chat.webContents.getURL();
  assert.equal(mediaPermission.canRequestChatMedia(chat.webContents,'media',{requestingUrl,mediaTypes:['audio']},chat),true);
  assert.equal(mediaPermission.canRequestChatMedia(chat.webContents,'media',{requestingUrl,mediaTypes:['video']},chat),false);
  assert.equal(mediaPermission.canRequestChatMedia(chat.webContents,'media',{requestingUrl,mediaTypes:[]},chat),false);
  assert.equal(mediaPermission.canRequestChatMedia(chat.webContents,'media',{mediaTypes:['audio']},chat),false);
  assert.equal(mediaPermission.canCheckChatMedia(chat.webContents,'media',{mediaType:'audio',requestingUrl,isMainFrame:true},chat),true);
  assert.equal(mediaPermission.canCheckChatMedia(chat.webContents,'media',{mediaType:'video',requestingUrl,isMainFrame:true},chat),false);
  assert.equal(mediaPermission.canCheckChatMedia(chat.webContents,'media',{requestingUrl,isMainFrame:true},chat),false);
  assert.equal(mediaPermission.canCheckChatMedia(null,'media',{mediaType:'audio',requestingUrl,isMainFrame:true},chat),false);
  assert.equal(await chat.webContents.executeJavaScript('typeof window.veilDesktop.request'), 'function');
  assert.equal(await chat.webContents.executeJavaScript('typeof require'), 'undefined');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#speech-toggle") === null'), true);
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=mcp]").click()');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#mcp-status").textContent.includes("0 个服务")'), 'MCP panel did not load');
  await chat.webContents.executeJavaScript('document.querySelector("#mcp-add").click();document.querySelector("#mcp-id").value="echo";document.querySelector("#mcp-command").value="python";document.querySelector("#mcp-form").requestSubmit()');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#mcp-list").textContent.includes("echo")'), 'MCP service was not added');
  await chat.webContents.executeJavaScript('document.querySelector("#mcp-enabled").click()');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#mcp-list").textContent.includes("已连接")'), 'MCP global switch did not update');
  if(process.env.VEIL_MCP_PREVIEW){
    await chat.webContents.executeJavaScript('document.querySelector("[data-visual-theme-pick=night]").click();[...document.querySelectorAll("#mcp-list button")].find(button=>button.textContent==="编辑").click()');
    await fs.writeFile(process.env.VEIL_MCP_PREVIEW,await chat.capturePage().then(image=>image.toPNG()));
    await chat.webContents.executeJavaScript('document.querySelector("#mcp-cancel").click()');
  }
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=chat]").click()');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#composer-footer > #chat-pending-approvals") !== null'), true, 'approval decisions must remain in the composer');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#image-button").disabled'), false);
  assert.equal(await chat.webContents.executeJavaScript('document.body.textContent.includes("Coming Soon")'), false);
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#speech-language")'), null, 'dictation language is detected automatically');
  await wait(() => chat.webContents.executeJavaScript('!!document.querySelector(".msg-voice audio")'), 'saved voice reply did not render');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#send").disabled'), 'send disabled');

  // One renderer path covers the real tray, focus, picker, and both card actions.
  await chat.webContents.executeJavaScript(`(() => {
    const $ = id => document.getElementById(id);
    const tray = $('composer-tray'), plus = $('composer-more'), stickers = $('sticker-panel');
    plus.click();
    if (tray.hidden || plus.getAttribute('aria-expanded') !== 'true') throw new Error('tools tray did not open');
    $('box').dispatchEvent(new PointerEvent('pointerdown',{bubbles:true})); $('box').focus();
    if (!tray.hidden || plus.getAttribute('aria-expanded') !== 'false') throw new Error('focus did not close the tools tray');
    plus.click();
    $('sticker-button').click();
    if (stickers.hidden || !tray.hidden) throw new Error('sticker panel did not replace the tools tray');
    $('log').click();
    if (!stickers.hidden) throw new Error('outside click did not close the sticker panel');
    let picker = false;
    $('image-file').addEventListener('click', event => { event.preventDefault(); picker = true; }, {once:true});
    plus.click();
    $('image-button').click();
    $('image-file').dispatchEvent(new Event('cancel'));
    if (!picker || !tray.hidden) throw new Error('photo picker did not replace the tools tray');
  })()`);
  for (const [kind, field, value] of [['transfer','amount','2.50'], ['gift','content','fixture gift']]) {
    const count = cards.length;
    await chat.webContents.executeJavaScript(`(() => {
      document.querySelector('#composer-more').click();
      document.querySelector('#${kind}-button').click();
      const dialog = document.querySelector('#virtual-card-dialog');
      const input = document.querySelector('#virtual-card-${field}');
      const amount = document.querySelector('#virtual-card-amount');
      if (!dialog.open || !input.required || amount.required !== ${kind === 'transfer'}) throw new Error('wrong card fields');
      input.value = ${JSON.stringify(value)};
      document.querySelector('#virtual-card-form').requestSubmit();
    })()`);
    await wait(() => cards.length === count + 1 &&
      chat.webContents.executeJavaScript('!document.querySelector("#virtual-card-dialog").open'), `"${kind}" was not sent`);
    assert.equal(cards[count].action, 'create_' + kind);
    assert.equal(cards[count].card[field], value);
  }

  await chat.webContents.executeJavaScript(`document.querySelector('[data-message-id="fictional-history"]').dispatchEvent(new MouseEvent('contextmenu',{bubbles:true}))`);
  assert.equal(await chat.webContents.executeJavaScript('!!document.querySelector(".chat-action-selected")'), true, 'selected message should float above the backdrop');
  await chat.webContents.executeJavaScript(`Array.from(document.querySelectorAll('.chat-action-item')).find(x=>x.textContent.includes('Memory')).click()`);
  await wait(() => chat.webContents.executeJavaScript('document.querySelector(".message-memory-entry")?.textContent.includes("A fictional shared memory.")'), 'memory card did not load');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector(".message-memory-entry").textContent.includes("fictional-memory")'), false, 'memory ID must not be displayed');
  assert.equal(await chat.webContents.executeJavaScript(`(() => {
    const btn = document.querySelector('.message-memory-dialog button');
    btn.dispatchEvent(new KeyboardEvent('keydown', {key:'Tab', bubbles:true}));
    return document.activeElement === btn;
  })()`), true, 'one-action memory dialog must keep keyboard focus until dismissed');
  await chat.webContents.executeJavaScript(`document.querySelector('.message-memory-dialog button').click();document.querySelector('[data-message-id="fictional-history"]').dispatchEvent(new MouseEvent('contextmenu',{bubbles:true}));Array.from(document.querySelectorAll('.chat-action-item')).find(x=>x.textContent.includes('Quote')).click()`);
  assert.equal(await chat.webContents.executeJavaScript('!document.querySelector("#quote-bar").hidden && document.querySelector("#quote-text").textContent === "Fictional saved history"'), true, 'quote should show the selected message');
  await chat.webContents.executeJavaScript('document.querySelector("#box").value="fictional quoted draft";document.querySelector("#send").click()');
  await wait(() => finishQuotedSend, 'quoted send did not start');
  assert.equal(await chat.webContents.executeJavaScript(`(() => {
    const box = document.querySelector("#box");
    const bubble = [...document.querySelectorAll("#log .msg.user")].find(node => node.textContent.includes("fictional quoted draft"));
    return box.value === "" && document.querySelector("#quote-bar").hidden && !!bubble?.textContent.includes("Fictional saved history");
  })()`), true, 'the sent quote should appear on the pending bubble, not stay in the composer');
  await chat.webContents.executeJavaScript('document.querySelector("#box").value="new draft"');
  finishQuotedSend();
  await wait(() => chat.webContents.executeJavaScript('!!document.querySelector("#log .msg.user[data-message-id]") && !document.querySelector("#send").disabled'), 'quoted send did not finish');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#box").value === "new draft" && document.querySelector("#quote-bar").hidden'), true, 'send confirmation must keep the new draft without reusing the old quote');
  await chat.webContents.executeJavaScript('document.querySelector("#quote-cancel").click();document.querySelector("#box").value=""');

  await chat.webContents.executeJavaScript('document.querySelector("#box").value="fictional hello"; document.querySelector("#send").click()');
  await wait(() => sends === 1, 'text message not delivered');
  await wait(() => chat.webContents.executeJavaScript('!!document.querySelector(".approval button:not(.yes)")'), 'approval missing');
  await chat.webContents.executeJavaScript('document.querySelector(".approval button:not(.yes)").click()');
  await wait(() => approvals === 1, `permission refusal was not delivered; requests=${requests.join(',')}; approval=${JSON.stringify(approvalBodies)}; card=${JSON.stringify(await chat.webContents.executeJavaScript('(()=>{const c=document.querySelector(".approval");return c&&{id:c.dataset.id,className:c.className,status:c.querySelector(".status").textContent,buttons:[...c.querySelectorAll("button")].map(b=>({text:b.textContent,disabled:b.disabled}))}})()'))}`);
  assert.equal(approvalBodies[0].answer, 'n'); assert.equal(approvalBodies[0].id, events.find(event => event.kind === 'approval').id);

  await chat.webContents.executeJavaScript(`(async()=>{const canvas=document.createElement('canvas');canvas.width=1800;canvas.height=1800;const ctx=canvas.getContext('2d');const pixels=ctx.createImageData(1800,1800);let n=0x13579bdf;for(let i=0;i<pixels.data.length;i+=4){n^=n<<13;n^=n>>>17;n^=n<<5;pixels.data[i]=n&255;pixels.data[i+1]=(n>>>8)&255;pixels.data[i+2]=(n>>>16)&255;pixels.data[i+3]=255}ctx.putImageData(pixels,0,0);const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));if(blob.size<=5*1024*1024)throw new Error('fixture must exceed 5 MB');const file=new File([blob],'fictional.png',{type:'image/png'});const input=document.querySelector('#image-file');Object.defineProperty(input,'files',{configurable:true,value:[file]});return input.onchange()})()`);
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#image-preview").hidden'), `image preview missing: ${JSON.stringify(await chat.webContents.executeJavaScript('(()=>({errors:[...document.querySelectorAll(".error")].map(e=>e.textContent),input:document.querySelector("#image-file").files?.[0]&&{name:document.querySelector("#image-file").files[0].name,type:document.querySelector("#image-file").files[0].type,size:document.querySelector("#image-file").files[0].size},preview:document.querySelector("#image-preview").textContent,hidden:document.querySelector("#image-preview").hidden}))()'))}`);
  const instantPhoto=await chat.webContents.executeJavaScript('(()=>{document.querySelector("#box").value="fictional image caption";document.querySelector("#send").click();return document.querySelector("#log .msg.user:not([data-message-id]) .msg-image")?.src||""})()');
  assert.match(instantPhoto,/^blob:/,'clicking send shows the photo immediately before the server confirms');
  await wait(() => images === 1, 'image was not uploaded');
  await wait(() => imageSendAttempts === 1 && chat.webContents.executeJavaScript('document.querySelector("#image-preview").hidden && document.querySelector("#box").value === ""'), 'budget-blocked image send did not clear its draft');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#log .msg.user:not([data-message-id]) .msg-image")'), 'a rejected photo remained in the timeline');
  await chat.webContents.executeJavaScript('document.querySelector("#send").click()');
  assert.equal(imageSendAttempts,1,'send button must not retry the photo');
  // A second send needs a deliberately selected new file.
  await chat.webContents.executeJavaScript(`(async()=>{const canvas=document.createElement('canvas');canvas.width=32;canvas.height=32;const ctx=canvas.getContext('2d');ctx.fillStyle='red';ctx.fillRect(0,0,32,32);const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));const input=document.querySelector('#image-file');Object.defineProperty(input,'files',{configurable:true,value:[new File([blob],'next.png',{type:'image/png'})]});input.onchange()})()`);
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#image-preview").hidden && !document.querySelector("#send").disabled'), 'new deliberate photo did not finish preparing');
  await chat.webContents.executeJavaScript('document.querySelector("#box").value="new photo caption";document.querySelector("#send").click()');
  await wait(() => imageSendAttempts === 2 && sends === 2, 'deliberately selected photo did not complete');
  await wait(() => chat.webContents.executeJavaScript('document.querySelectorAll("#log .msg.user .msg-image").length===1 && !!document.querySelector("#log .msg.user[data-message-id] .msg-image")'), 'the successful image must replace its preview exactly once');

  const voiceBase64=voiceFixture.toString('base64');
  await chat.webContents.executeJavaScript(`(()=>{
    const bytes=Uint8Array.from(atob('${voiceBase64}'),c=>c.charCodeAt(0));
    Object.defineProperty(navigator,'mediaDevices',{configurable:true,value:{getUserMedia:async()=>({getTracks:()=>[{stop(){}}]})}});
    class FixtureRecorder{constructor(){this.mimeType='audio/wav';this.state='inactive'}start(){this.state='recording'}stop(){this.state='inactive';this.ondataavailable({data:new Blob([bytes],{type:'audio/wav'})});this.onstop()}}
    FixtureRecorder.isTypeSupported=()=>false;Object.defineProperty(window,'MediaRecorder',{configurable:true,value:FixtureRecorder});
    document.querySelector('#voice-hold').click();
  })()`);
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#voice-hold").dataset.recording === "true"'), 'voice recording did not start');
  await chat.webContents.executeJavaScript(`document.querySelector('#voice-hold').dispatchEvent(new PointerEvent('pointerleave',{bubbles:true}))`);
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#voice-hold").dataset.recording'), 'true', 'moving the pointer away must not cancel recording');
  await chat.webContents.executeJavaScript(`document.querySelector('#voice-hold').click()`);
  await wait(() => voices === 1 && sends === 3, 'voice upload and transcript message were not delivered');
  const userVoiceText='.msg[data-media-id="fictional-voice"] .voice-transcript';
  const userVoiceWrap='.msg[data-media-id="fictional-voice"] .msg-voice';
  await wait(() => chat.webContents.executeJavaScript(`!!document.querySelector('${userVoiceWrap} .voice-transcript')`), 'voice bubble missing');
  assert.equal(await chat.webContents.executeJavaScript(`document.querySelector('${userVoiceText}').hidden`),true,'voice transcript must stay hidden by default');
  await wait(() => chat.webContents.executeJavaScript(`document.querySelector('${userVoiceText}').textContent === "fictional voice transcript"`), async () => 'background transcription status missing: ' + JSON.stringify(events) + await chat.webContents.executeJavaScript('document.body.textContent.slice(-700)'));
  await chat.webContents.executeJavaScript(`document.querySelector('${userVoiceWrap}').dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,clientX:80,clientY:80}))`);
  assert.deepEqual(await chat.webContents.executeJavaScript('[...document.querySelectorAll(".chat-message-actions .chat-action-item")].map(button=>button.textContent.trim())'),[
    'Transcribe','收藏','Download','This request','Delete','Recall'
  ]);
  await chat.webContents.executeJavaScript(`document.querySelector('.chat-message-actions .chat-action-item').click()`);
  assert.equal(await chat.webContents.executeJavaScript(`document.querySelector('${userVoiceText}').hidden`),false);

  failVoiceUploadOnce = true;
  await chat.webContents.executeJavaScript(`document.querySelector('#voice-hold').click()`);
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#voice-hold").dataset.recording === "true"'), 'retry voice recording did not start');
  await chat.webContents.executeJavaScript(`document.querySelector('#voice-hold').click()`);
  await wait(() => chat.webContents.executeJavaScript('!!document.querySelector(".msg[data-media-id^=local-] .voice-retry")'), 'failed voice upload was not retained for retry');
  await chat.webContents.executeJavaScript('document.querySelector(".msg[data-media-id^=local-] .voice-retry").click()');
  await wait(() => voices === 2 && sends === 4, 'retained voice was not delivered after retry');
  await wait(() => chat.webContents.executeJavaScript('!!document.querySelector(".msg[data-media-id=fictional-voice-retry] .msg-voice")'), 'retried voice message id was not updated');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector(".msg[data-media-id=fictional-voice-retry] .voice-retry")'), 'successful upload retry still shows an error');

  await chat.webContents.executeJavaScript('document.querySelector("[data-page=context]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#context-view").hidden && /send_message ×2/.test(document.querySelector("#context-turns").textContent)'), 'live context page did not render');
  await new Promise(resolve => setTimeout(resolve, 500));
  await screenshot(chat, 'context.png');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=memory]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#memory-view").hidden'), 'memory page did not open');
  // Ticket 427: Ombre's own dashboard entry is gone from the memory page.
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#memory-panel") === null'), true, 'Ombre dashboard entry must not exist');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector(".msg-image").complete && document.querySelector(".msg-image").naturalWidth > 0'), 'compressed image did not decode');
  await wait(() => chat.webContents.executeJavaScript('[...document.querySelectorAll(".msg-voice audio")].some(a=>a.readyState>=2)'), 'voice media did not load');
  const activityState = () => chat.webContents.executeJavaScript(`(() => {
    const rows = [...document.querySelectorAll('.chat-interaction-activity')]
      .filter(row => row.textContent.includes('Fictional sticker receipt'));
    return {count: rows.length, visible: rows.filter(row => getComputedStyle(row).display !== 'none').length,
      toasted: document.querySelector('#toasts').textContent.includes('Fictional sticker receipt')};
  })()`);
  const toggleReceipts = () => chat.webContents.executeJavaScript('document.querySelector("#show-interaction-activity").click()');
  events.push({ id: nextId++, kind: 'interaction_activity', text: 'Fictional sticker receipt', time: new Date().toISOString() });
  await wait(async () => (await activityState()).count === 1, 'live sticker receipt missing from chat history');
  assert.deepEqual(await activityState(), {count: 1, visible: 0, toasted: false});
  await toggleReceipts();
  assert.deepEqual(await activityState(), {count: 1, visible: 1, toasted: false});

  const historyReloaded = new Promise(resolve => chat.webContents.once('did-finish-load', resolve));
  chat.webContents.reload();
  await historyReloaded;
  await wait(async () => (await activityState()).count === 1, 'sticker receipt did not restore on reload');
  assert.deepEqual(await activityState(), {count: 1, visible: 1, toasted: false});
  await toggleReceipts();
  assert.deepEqual(await activityState(), {count: 1, visible: 0, toasted: false});
  await wait(() => chat.webContents.executeJavaScript('!!document.querySelector(".msg-image") && !!document.querySelector(".msg[data-media-id=fictional-voice] .msg-voice") && !!document.querySelector(".msg[data-media-id=fictional-voice-retry] .msg-voice")'), 'image and sent voice messages did not restore from history');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector(".msg[data-media-id=fictional-voice] .voice-transcript").hidden && document.querySelector(".msg[data-media-id=fictional-voice-retry] .voice-transcript").hidden'),true,'restored voice transcripts should remain hidden');
  await chat.webContents.executeJavaScript(`document.querySelector('.msg[data-media-id="fictional-voice"] .msg-voice').dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,clientX:80,clientY:80}))`);
  await chat.webContents.executeJavaScript(`document.querySelector('.chat-message-actions .chat-action-item').click()`);
  assert.equal(await chat.webContents.executeJavaScript('!document.querySelector(".msg[data-media-id=fictional-voice] .voice-transcript").hidden'),true,'transcription should appear only after choosing the menu item');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector(".msg-image").complete && document.querySelector(".msg-image").naturalWidth > 0'), 'restored image did not decode');
  await screenshot(pet, 'pet.png');
  await screenshot(chat, 'chat.png');

  chat.close(); assert.equal(chat.isDestroyed(), false); assert.equal(chat.isVisible(), false);
  await toggle(); await wait(() => chat.isVisible(), 'chat did not reopen');
  assert.equal(sends, 4); assert.equal(approvals, 1);
  const loadProbePhotos = async (...names) => {
    await chat.webContents.executeJavaScript(`(async () => {
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 32;
      const paint = canvas.getContext('2d');
      paint.fillStyle = 'red'; paint.fillRect(0, 0, 32, 32);
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
      const input = document.querySelector('#image-file');
      Object.defineProperty(input, 'files', {configurable:true, value:
        ${JSON.stringify(names)}.map(name => new File([blob], name+'.png', {type:'image/png'}))});
      return input.onchange();
    })()`);
    await wait(() => chat.webContents.executeJavaScript(
      `document.querySelectorAll('#image-preview .image-slot').length === ${names.length} && !document.querySelector('#send').disabled`),
      'photo selection did not finish');
  };
  const submitProbe = text => chat.webContents.executeJavaScript(`
    document.querySelector('#box').value = ${JSON.stringify(text)};
    document.querySelector('#send').click();
    document.querySelector('.msg.user:not([data-message-id]) .msg-image')?.src.startsWith('blob:') === true;
  `);
  for (const mode of ['offline','storage']) {
    await loadProbePhotos('probe-' + mode);
    assert.equal(await submitProbe('this caption must not remain'), true);
    await wait(() => probePosts.some(row => row.media.id === 'probe-' + mode) &&
      chat.webContents.executeJavaScript('document.querySelector("#image-preview").hidden && !document.querySelector("#box").value && !document.querySelector(".msg.user:not([data-message-id]) .msg-image")'),
      'failed photo must leave the composer');
    if (mode === 'storage') {
      assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#toasts").textContent.includes("图片存储磁盘满了")'), true, 'failed photo should show storage error');
    }
    const count = probePosts.length;
    await chat.webContents.executeJavaScript('document.querySelector("#send").click()');
    assert.equal(probePosts.length, count, 'a rejected photo must not retry automatically');
  }
  await loadProbePhotos('probe-first', 'probe-cancel', 'probe-last');
  assert.equal(await submitProbe('send the remaining photos'), true);
  await wait(() => releasePhoto, 'first upload did not reach isolated server');
  await chat.webContents.executeJavaScript('document.querySelectorAll("#image-preview .image-slot button")[1].click()');
  releasePhoto();
  await wait(() => probePosts.some(row => row.media.id === 'probe-last') &&
    chat.webContents.executeJavaScript('document.querySelector("#image-preview").hidden && !document.querySelector("#box").value'),
    'the two deliberately kept photos did not finish');
  assert.deepEqual(probeUploads, ['probe-offline','probe-storage','probe-first','probe-last']);
  assert.deepEqual(probePosts.slice(-2).map(row => row.text), ['[图片]', 'send the remaining photos']);
  assert.ok(probePosts.every(row => /^photo-[a-z0-9-]+_[a-z0-9-]+$/.test(row.request_id)));
  await pet.webContents.executeJavaScript('window.companion.menu()');
  let menuWindow;
  await wait(() => { menuWindow = BrowserWindow.getAllWindows().find(w => w !== pet && w !== chat); return menuWindow?.isVisible(); }, 'pet menu missing');
  const menuText = await menuWindow.webContents.executeJavaScript('document.body.textContent');
  assert.match(menuText, /展开 \/ 收起聊天/); assert.match(menuText, /外观设置/); assert.match(menuText, /查看自主活动/);
  assert.doesNotMatch(menuText, /Coming Soon/);
  await menuWindow.webContents.executeJavaScript('document.querySelector("[data-action=appearance]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#more-view").hidden'), 'appearance settings did not open');
  assert.equal(await chat.webContents.executeJavaScript('window.veilDesktop.detachView("mcp",{x:400,y:200})'),true);
  let detachedMCP;
  await wait(()=>{detachedMCP=BrowserWindow.getAllWindows().find(w=>w!==pet&&w!==chat&&w.webContents.getURL().includes('view=mcp'));return detachedMCP?.isVisible()},'MCP detached window missing');
  await wait(()=>detachedMCP.webContents.executeJavaScript('document.querySelector("#offline").style.display==="none"'),'detached MCP window lost Agent events');
  await wait(()=>detachedMCP.webContents.executeJavaScript('document.querySelector("#mcp-list").textContent.includes("echo")'),'detached MCP service list missing');
  assert.equal(await detachedMCP.webContents.executeJavaScript('!document.querySelector(".msg-voice audio[src], .msg-image[src], .msg-file-image[src], .msg-sticker[src]")'),true,'non-chat detached pages must not load hidden chat media');
  await detachedMCP.webContents.executeJavaScript('setTimeout(()=>document.querySelector("#merge-view").click(),0); true');
  await wait(()=>detachedMCP.isDestroyed(),'MCP detached window did not merge');
  // Stage 3 P4/P5 Brain, Themes, Detached Pin & Custom CSS E2E checks
  await chat.webContents.executeJavaScript('document.querySelector("[data-workspace-page=brain-home]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#brain-home-view")?.hidden && document.querySelector("#brain-home-view .kpi-card") && !document.querySelector("#subnav-shell")?.hidden && document.querySelector("#subnav-track [data-subnav-page=brain-home][aria-selected=true]")'), 'active Brain overview did not render');
  const overviewReads = requests.filter(p => p === '/api/brain/overview').length;
  await chat.webContents.executeJavaScript('document.querySelector("[data-workspace-page=brain-home]").click()');
  assert.equal(requests.filter(p => p === '/api/brain/overview').length, overviewReads, 'selected page must not fetch or rebuild again');
  assert.deepEqual(await chat.webContents.executeJavaScript('[...document.querySelectorAll("#subnav-track [data-subnav-page]:not([hidden])")].map(b => b.dataset.subnavPage)'),
    ['brain-home', 'memory', 'workspace-events', 'brain-health', 'brain-cognition', 'brain-recall']);
  assert.equal(await chat.webContents.executeJavaScript('(() => {const icon=document.querySelector("#brain-home-view .six-layer-grid .setting-help-button"), p=icon.nextElementSibling; const hidden=!p.getClientRects().length; icon.click(); const shown=!!p.getClientRects().length; icon.click(); return hidden && shown && !p.getClientRects().length && !!icon.closest(".layer-item").querySelector(".veil-pill").getClientRects().length;})()'),true,'Brain help should fold without hiding the live status');
  await chat.webContents.executeJavaScript('document.querySelector("[data-workspace-page=brain-health]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#brain-health-view")?.hidden && document.querySelector("#brain-health-view .health-summary-banner") && document.querySelector("#brain-health-view details.tech-evidence")'), 'brain-health did not render summary or collapsible evidence');
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("memory")');
  await wait(() => chat.webContents.executeJavaScript('!!document.querySelector("#memory-view .reader-title")'), 'memory reader did not mount');
  const beforeEventList = requests.filter(p => p === '/api/memory/events').length;
  const beforeEventDetail = requests.filter(p => p === '/api/memory/event').length;
  await chat.webContents.executeJavaScript('[...document.querySelectorAll("#memory-view button")].find(b=>b.textContent==="关联事件：书店与雨天").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#workspace-events-view").hidden && !!document.querySelector("#workspace-events-view .reader-title")'), 'memory associated event did not open');
  assert.equal(requests.filter(p => p === '/api/memory/events').length - beforeEventList, 1);
  assert.equal(requests.filter(p => p === '/api/memory/event').length - beforeEventDetail, 1);
  const beforeRecall = requests.filter(p => p === '/api/brain/recall-turns').length;
  await chat.webContents.executeJavaScript('window.veilDesktop.focusView("brain-recall", "fixture")');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#brain-recall-view").hidden && !!document.querySelector("#brain-recall-view .index-item[aria-current=true]")'), 'Electron target did not open selected recall');
  assert.equal(requests.filter(p => p === '/api/brain/recall-turns').length - beforeRecall, 1);
  await chat.webContents.executeJavaScript('document.querySelector("[data-workspace-page=workspace-events]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#workspace-events-view")?.hidden && document.querySelector("#workspace-events-view")?.textContent.includes("周末书店散步")'), 'workspace-events linked memories missing');
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("brain-cognition")');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#brain-cognition-view")?.hidden && [...document.querySelectorAll("#brain-cognition-view button")].some(button => button.textContent === "编辑关系")'), 'relationship editor entry missing');
  await chat.webContents.executeJavaScript('[...document.querySelectorAll("#brain-cognition-view button")].find(button => button.textContent === "编辑关系").click()');
  const confirmationButton = '[...document.querySelectorAll("#peter-relationship button")].find(button => button.textContent === "确认生效")';
  await wait(() => chat.webContents.executeJavaScript(`!document.querySelector("#peter-view")?.hidden && !!(${confirmationButton})`), 'relationship confirmation control did not load');
  await chat.webContents.executeJavaScript(`(${confirmationButton}).click()`);
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#peter-learned-error")?.textContent.includes("另一窗口修改")'), 'relationship conflict was not shown');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelector("#peter-relationship select")?.value'), 'uncertain', 'failed save falsely showed the relationship as confirmed');
  assert.match(await chat.webContents.executeJavaScript('document.querySelector("#peter-relationship").textContent'), /不能直接重新确认/);
  await chat.webContents.executeJavaScript(`(${confirmationButton}).click()`);
  await wait(() => releaseRelationship, 'relationship confirmation did not reach the local API');
  await chat.webContents.executeJavaScript(`(() => {
    const draft = document.querySelectorAll('#peter-relationship textarea')[1];
    draft.value = 'An edit while confirmation is saving';
    draft.dispatchEvent(new Event('input'));
  })()`);
  releaseRelationship();
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#peter-relationship select")?.value === "confirmed"'), 'accepted relationship confirmation did not render');
  assert.equal(relationshipPosted.action, 'save_relationship');
  assert.equal(relationshipPosted.expected_updated_at, relationshipRevision);
  assert.equal(relationshipPosted.items[0].status, 'confirmed');
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll("#peter-relationship textarea")[1].value'), 'An edit while confirmation is saving');
  await chat.webContents.executeJavaScript('document.querySelector("#peter-relationship-save").click()');
  await wait(() => relationshipRows[1].text === 'An edit while confirmation is saving' &&
    chat.webContents.executeJavaScript('!window.peterPageDirty()'), 'relationship draft did not save');
  assert.equal(relationshipRows[0].status, 'confirmed', 'saving a newer draft rolled back an accepted confirmation');
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("bookkeeping","api_budget")');
  const budgetFrame=()=>chat.webContents.mainFrame.frames.find(f=>f.url.includes('bookkeeping/dist/index.html?view=api_budget'));
  await wait(()=>budgetFrame()?.executeJavaScript(`!!document.querySelector('[aria-label="今日与本月 API 消耗"]') && document.body.textContent.includes('29.82')`),'native ledger API budget did not render real summary');
  assert.equal(await budgetFrame().executeJavaScript('[...document.querySelectorAll("button")].some(b=>b.textContent.includes("调上限")) && Math.abs(document.querySelector("#root").clientWidth-innerWidth)<=2'),true,'budget limit editor missing or frame width constrained');
  assert.equal(await chat.webContents.executeJavaScript(`!document.querySelector('[data-page-view="workspace-budget"]') && Math.abs(document.querySelector('#ledger-bookkeeping-host').clientWidth-document.querySelector('#bookkeeping-view').clientWidth)<=2`),true,'retired budget page or constrained ledger host');
  assert.equal(await chat.webContents.executeJavaScript('!!document.querySelector("#brain-health-view input[type=radio]") && !document.querySelector("#diag-cost")'),true,'health or diagnostics entry regressed');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=bookkeeping]").click()');
  await wait(()=>chat.webContents.mainFrame.frames.some(f=>f.url.includes('bookkeeping/dist/index.html?view=home')),'active bookkeeping nav did not return to ledger home');
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("diagnostics")');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#diagnostics-view")?.hidden'), 'diagnostics did not open');
  await chat.webContents.executeJavaScript('document.querySelector("#diag-copy").click()');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#veil-modal-body pre")?.textContent.includes("via Electron IPC")'), 'diagnostics report was refused by desktop IPC');
  await chat.webContents.executeJavaScript('document.querySelector("#veil-modal-close").click(); window.veilWorkspace.go("brain-health")');
  const healthReport = '[...document.querySelectorAll("#brain-health-view button")].find(button => button.textContent === "查看巡检报告")';
  await wait(() => chat.webContents.executeJavaScript('!!(' + healthReport + ')'), 'paired health report missing in Electron');
  await chat.webContents.executeJavaScript('(' + healthReport + ').click()');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#veil-modal-body pre")?.textContent.includes("Fictional paired health report")'), 'health report text was not paired with the open view');
  await chat.webContents.executeJavaScript('document.querySelector("#veil-modal-close").click()');
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("brain-home")');
  const memoryTab = 'document.querySelector("[data-subnav-page=memory]")';
  await wait(() => chat.webContents.executeJavaScript('!!(' + memoryTab + ')'), 'Brain navigation did not offer the memory library');
  await chat.webContents.executeJavaScript(memoryTab + '.click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#memory-view")?.hidden'), 'Brain navigation did not open the memory library');
  for (const theme of ['rose', 'gold', 'blue', 'night']) {
    await chat.webContents.executeJavaScript(`document.querySelector('[data-visual-theme-pick=${theme}]').click()`);
    await wait(() => chat.webContents.executeJavaScript(`document.documentElement.dataset.visualTheme === '${theme}' && document.documentElement.dataset.theme === '${theme === 'night' ? 'dark' : 'light'}'`), `visual theme ${theme} failed`);
    await wait(async () => {
      try {
        const saved = JSON.parse(await fs.readFile(path.join(temp, 'desktop.json'), 'utf8'));
        assert.ok(!saved.detachedViews.includes('activity'), 'closed Activity window must stay closed');
        assert.deepEqual(saved.detachedBounds.activity, { x: 40, y: 50, width: 500, height: 620 });
        return saved.visualTheme === theme;
      } catch (error) {
        if (error instanceof SyntaxError) return false; // the settings write is still in flight
        throw error;
      }
    }, `visual theme ${theme} did not persist to desktop settings`);
    if (process.env.VEIL_SLIM02_SCREENSHOT_DIR) {
      await fs.mkdir(process.env.VEIL_SLIM02_SCREENSHOT_DIR, { recursive: true });
      await fs.writeFile(path.join(process.env.VEIL_SLIM02_SCREENSHOT_DIR, `${theme}.png`), (await chat.capturePage()).toPNG());
    }
  }

  // Verify settings, MCP, and Peter profile cards span full workspace width cleanly (not collapsed strips)
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=more]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#more-view").hidden && (document.querySelector("#more-view .settings-section")?.getBoundingClientRect().width || 0) >= 500'), 'settings card collapsed narrow');
  assert.equal(await chat.webContents.executeJavaScript('!!document.querySelector("#model-advanced-body") && !!document.querySelector("#model-advanced-headers") && !!document.querySelector("#model-preset-chips") && !!document.querySelector("#endpoint-list") && !!document.querySelector("#builtin-model-max-output")'), true, 'model controls missing');
  await chat.webContents.executeJavaScript('document.querySelector("#open-budget-settings").click()');
  await wait(() => budgetFrame()?.executeJavaScript('document.body.textContent.includes("29.82")'), 'settings budget shortcut did not open native ledger page');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=more]").click()');
  await chat.webContents.executeJavaScript('document.querySelector("[data-setting-page=brain-home]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#brain-home-view").hidden'), 'settings Brain shortcut did not open');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=mcp]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#mcp-view").hidden && (document.querySelector("#mcp-view .mcp-master")?.getBoundingClientRect().width || 0) >= 500'), 'mcp master card collapsed narrow');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=peter]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#peter-view").hidden && (document.querySelector("#peter-view .peter-card")?.getBoundingClientRect().width || 0) >= 500'), 'peter profile card collapsed narrow');
  const profileGet = await chat.webContents.executeJavaScript('window.veilDesktop.request("/api/peter-page")');
  assert.equal(profileGet.ok, true, 'authenticated desktop GET did not succeed');
  assert.equal(profileGet.data.persona.text, 'Fictional authenticated profile');
  // Verify assistant turn avatar rendered on first bubble, voice play button centered cleanly, and activity 2-col switch layout
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=chat]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#log").hidden'), 'chat view did not reopen');
  const chatUiDiag = await chat.webContents.executeJavaScript('(()=>{const img=document.querySelector("#log .msg-assistant-head .msg-avatar-trigger img");const vp=document.querySelector("#log .voice-play");return {hasHead:Boolean(document.querySelector("#log .msg-assistant-head")),hasImg:Boolean(img),complete:Boolean(img?.complete),natW:img?.naturalWidth||0,rectW:img?Math.round(img.getBoundingClientRect().width):0,vpPad:vp?getComputedStyle(vp).paddingLeft:null,src:img?.getAttribute("src")}})()');
  assert.equal(chatUiDiag.hasImg && chatUiDiag.natW > 0 && chatUiDiag.rectW >= 30 && chatUiDiag.vpPad === '0px', true, 'assistant avatar or voice alignment failed: ' + JSON.stringify(chatUiDiag));
  assert.equal(await chat.webContents.executeJavaScript('[...document.querySelectorAll("#col .msg-assistant-head")].every(head=>head.parentElement.classList.contains("msg"))'),true,'assistant avatar must stay inside its message');
  await chat.webContents.executeJavaScript('document.querySelector("#favorites-filter").click()');
  await wait(() => chat.webContents.executeJavaScript('document.querySelector("#chat-search").open && document.querySelector("#chat-search-results").textContent.includes("Previously saved message")'), 'favorites must load persisted archive results');
  await chat.webContents.executeJavaScript('document.querySelector("#chat-search").close()');
  await chat.webContents.executeJavaScript('document.querySelector("[data-page=activity]").click()');
  await wait(() => chat.webContents.executeJavaScript('!document.querySelector("#activity-view").hidden && document.querySelectorAll("#activity-view .settings-group").length===1 && document.querySelectorAll("#activity-view .settings-group [role=switch]").length===3 && document.querySelectorAll("#activity-view .workspace-activity-aside").length===0'), 'activity switches must share one settings group');

  await chat.webContents.executeJavaScript('document.querySelector(\'[aria-label="自动翻译的说明"]\').scrollIntoView({block:"center"}); void 0');
  await new Promise(resolve=>setTimeout(resolve,240));
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("more")');
  const settings = await chat.webContents.executeJavaScript(`(() => {
    const info = document.querySelector('[aria-label="自动翻译的说明"]');
    const toggle = document.querySelector('#chat-auto-translate');
    const seen = () => !!info.nextElementSibling.getClientRects().length;
    const start = toggle.checked, closed = !seen();
    info.click();
    const opened = info.nextElementSibling.matches(':popover-open') && toggle.checked === start;
    if (!opened) console.error('popover fixture: '+JSON.stringify({inDOM:!!info.isConnected,target:info.popoverTargetElement?.id,panel:info.nextElementSibling.id,display:getComputedStyle(info).display,rect:info.getBoundingClientRect().toJSON(),shown:seen(),toggle:toggle.checked,start}));
    info.click();
    return {
      closed, opened, closedAgain: !seen(),
      noPhoneSwitch: !document.querySelector('#phone-web-push').getClientRects().length,
      sharedPhotoStack: typeof window.veilCreatePhotoStack === 'function',
    };
  })()`);
  assert.deepEqual(settings, {closed:true, opened:true, closedAgain:true, noPhoneSwitch:true, sharedPhotoStack:true});
  assert.equal(await chat.webContents.executeJavaScript('document.querySelectorAll(".appearance-card .setting-help-button").length'),0,'appearance labels should not get redundant help');
  const pickerDismiss = await chat.webContents.executeJavaScript(`(() => {
    const trigger = document.querySelector('#use-peter').nextElementSibling.querySelector('button');
    const sheet = document.querySelector('#model-picker'), close = sheet.querySelector('button'), input = document.querySelector('#model-picker-search');
    const before = document.querySelector('#use-peter').value;
    trigger.focus();
    trigger.click();
    const initial = document.activeElement === close && sheet.querySelectorAll('.model-picker-option:not([hidden])').length === 2;
    const y = close.getBoundingClientRect().top;
    input.focus();
    input.value = 'no such channel';
    input.dispatchEvent(new Event('input'));
    const closeStayed = close.getBoundingClientRect().top === y;
    close.click();
    const desktopClosed = !sheet.open && document.activeElement === trigger;
    return {initial,closeStayed,desktopClosed,unchanged:document.querySelector('#use-peter').value===before};
  })()`);
  assert.deepEqual(pickerDismiss,{initial:true,closeStayed:true,desktopClosed:true,unchanged:true});
  const phone = chat.webContents.debugger;
  phone.attach('1.3');
  try {
    await phone.sendCommand('Emulation.setDeviceMetricsOverride', {width:390,height:308,deviceScaleFactor:1,mobile:true});
    await chat.webContents.executeJavaScript(`(() => {
      document.documentElement.classList.add('mobile');
      document.querySelector('#use-peter').nextElementSibling.querySelector('button').click();
      document.querySelector('#model-picker-search').focus();
    })()`);
    const pickerFits = expected => chat.webContents.executeJavaScript(`(() => {
      const sheet = document.querySelector('#model-picker'), vp = window.visualViewport;
      const close = sheet.querySelector('button').getBoundingClientRect(), panel = sheet.getBoundingClientRect();
      return sheet.open && Math.abs(vp.height - ${expected}) <= 1 && close.top >= vp.offsetTop &&
        close.bottom <= vp.offsetTop + vp.height && Math.abs(panel.bottom - vp.offsetTop - vp.height) <= 1;
    })()`);
    await wait(() => pickerFits(308), 'picker must fit the actual short viewport');
    await phone.sendCommand('Emulation.setDeviceMetricsOverride', {width:390,height:205,deviceScaleFactor:1,mobile:true});
    await wait(() => pickerFits(205), 'picker must follow the second viewport size');
    assert.equal(await chat.webContents.executeJavaScript(`(() => {
      const sheet = document.querySelector('#model-picker');
      sheet.querySelector('button').click();
      return !sheet.open;
    })()`),true);
  } finally {
    await chat.webContents.executeJavaScript('document.documentElement.classList.remove("mobile")');
    await phone.sendCommand('Emulation.clearDeviceMetricsOverride');
    phone.detach();
  }
  await chat.webContents.executeJavaScript('document.querySelector("#use-peter").nextElementSibling.querySelector("button").click()');
  await wait(()=>chat.webContents.executeJavaScript('document.querySelector("#model-picker").open && document.querySelectorAll("#model-picker .model-picker-option").length===2'), 'model chooser did not open with both endpoints');
  await chat.webContents.executeJavaScript('(() => { const input=document.querySelector("#model-picker-search"); input.focus(); input.value="Test Channel"; input.dispatchEvent(new Event("input",{bubbles:true})); })()');
  await wait(()=>chat.webContents.executeJavaScript('document.querySelectorAll("#model-picker .model-picker-option:not([hidden])").length===1'), 'model picker did not filter by provider');
  await chat.webContents.executeJavaScript('document.querySelector("#model-picker .model-picker-option:not([hidden])").click()');
  await wait(()=>modelFixture.use.peter==='b', 'model picker saved the wrong same-name model');
  await chat.webContents.executeJavaScript('document.querySelector(".model-advanced-panel summary").click();document.querySelector("#model-default-top-p").click();document.querySelector("#model-advanced-save").click()');
  await wait(()=>modelFixture.request_options.peter?.top_p===undefined && modelFixture.request_options.peter?.temperature===.8, 'resetting Top P should omit it without changing temperature');
  const advancedRows=await chat.webContents.executeJavaScript(`(() => {
    document.querySelector('.model-advanced-panel details summary')?.click();
    const rect = id => document.getElementById(id).getBoundingClientRect();
    const body = rect('model-advanced-body'), headers = rect('model-advanced-headers');
    const chips = rect('model-preset-chips'), name = rect('model-advanced-preset-name');
    return {body:[body.width,body.top],headers:[headers.width,headers.top],chips:chips.width,name:name.width,width:innerWidth};
  })()`);
  assert.ok(advancedRows.body[0]>100 && Math.abs(advancedRows.body[0]-advancedRows.headers[0])<2 && Math.abs(advancedRows.body[1]-advancedRows.headers[1])<2 && advancedRows.chips>0 && advancedRows.name>100, 'advanced rows: '+JSON.stringify(advancedRows));
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("context")');
  for (const enabled of [true,false]) {
    await wait(()=>chat.webContents.executeJavaScript('!document.querySelector("#voice-style-block").hidden && !document.querySelector("#voice-style-toggle").disabled'), 'voice sample switch unavailable');
    await chat.webContents.executeJavaScript('document.querySelector("#voice-style-toggle").click()');
    await wait(()=>voiceStyle.enabled===enabled, 'voice sample switch did not save '+enabled);
  }
  await chat.webContents.executeJavaScript('window.veilWorkspace.go("activity")');
  for(const [id,route] of [['activity-toggle','/api/activity'],['glance-toggle','/api/glance'],['quiet-toggle','/api/quiet-hours']]){
    for(const enabled of [true,false]){
      await wait(()=>chat.webContents.executeJavaScript('!document.getElementById('+JSON.stringify(id)+').disabled'),id+' unavailable');
      await chat.webContents.executeJavaScript('document.getElementById('+JSON.stringify(id)+').click()');
      await wait(()=>activitySwitches[route]===enabled,id+' did not save '+enabled);
    }
  }
  const albumView = await chat.webContents.executeJavaScript(`(() => {
    const photo = id => ({id, mime:'image/png', filename:id+'.png'});
    showEvent({id:9001,kind:'user',source:'qq',text:'Fictional QQ album',message_id:'qq-fixture',
               media:{...photo('qq-one'),album:[photo('qq-two')]},time:new Date().toISOString()});
    const rows = document.querySelectorAll('#log .msg[data-message-id="qq-fixture"]');
    showEvent({id:9002,kind:'user',source:'qq',text:'Literal QQ',message_id:'qq-text-fixture',time:new Date().toISOString()});
    showEvent({id:9003,kind:'assistant',source:'qq',text:'A reply',message_id:'qq-reply-fixture',time:new Date().toISOString()});
    const text = id => document.querySelector('#log .msg[data-message-id="'+id+'"]')?.textContent;
    return [rows.length, rows[0]?.querySelectorAll('img').length,
            Boolean(rows[0]?.querySelector('.qq-source')), text('qq-text-fixture'), text('qq-reply-fixture')];
  })()`);
  assert.deepEqual(albumView, [1,2,false,'Literal QQ','A reply'],
    'QQ messages render as ordinary bubbles without a source label or changing literal text');
  console.log('SMOKE PASS: local dark chat, history, audio-only permissions, >5 MB image compression and decode, automatic-language dictation, send-first voice with hidden transcript and appearance settings, right-click menu, audio loading, activity controls, hide/reopen, sandbox');
  clearTimeout(failSafe);
  server.close(); app.exit(0);
})().catch(error => { console.error(error); clearTimeout(failSafe); server?.close(); app.exit(1); });
