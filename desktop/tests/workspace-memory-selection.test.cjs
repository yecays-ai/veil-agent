"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { fixture: baseFixture } = require("./model-fallback-settings.test.cjs");
function fixture(name,api,props,globals={}) {
  const target = new EventTarget();
  const window = {confirm:()=>true,...globals.window, addEventListener:target.addEventListener.bind(target),removeEventListener:target.removeEventListener.bind(target),dispatchEvent:target.dispatchEvent.bind(target)};
  const f=baseFixture(name,api,props,{...globals,Event,window});
  return Object.assign(f,{navigate:()=>window.dispatchEvent(new Event("veil:before-navigate",{cancelable:true}))});
}
const memory = (id) => ({
  memory_id: id,
  title: `fixture ${id}`,
  body: `body ${id}`,
  edit_revision: `rev-${id}`,
});
const deferred = () => {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
};
const row = (f, id) =>
  f.find((n) => n.type === "button" && f.text(n).includes(`fixture ${id}`));
const input = (f, label) => f.find((n) => n.props["aria-label"] === label);
async function setup(overrides = {}, confirm = () => false) {
  const writes = [];
  const f = fixture(
    "MemoryVaultView",
    async (path, body) => {
      const u = new URL(path, "https://fixture.invalid");
      const id = u.searchParams.get("id");
      if(u.pathname === "/api/memory/read" && overrides.raw)return overrides.raw(u);
      if (body) {
        writes.push([path, JSON.parse(JSON.stringify(body))]);
        return overrides.write
          ? overrides.write(path, body)
          : { message: "saved" };
      }
      if (id)
        return overrides.detail
          ? overrides.detail(id)
          : { items: [memory(id)] };
      if (u.pathname === "/api/memory/library")
        return overrides.list
          ? overrides.list(u)
          : { items: [memory("A"), memory("B")], filtered: 2 };
      throw Error("unexpected " + path);
    },
    { mode: "desktop", tab: "memories" },
    { window: { confirm } },
  );
  await f.settle();
  return { f, writes };
}
async function open(f, id) {
  await f.act(row(f, id));
}
async function edit(f) {
  await f.act(input(f, "编辑"));
}
async function change(f, label, value) {
  await f.act(input(f, label), "onChange", { target: { value } });
}
test("late detail A cannot replace a newer explicitly selected B", async () => {
  const a = deferred();
  const { f } = await setup({
    detail: (id) => (id === "A" ? a.promise : { items: [memory(id)] }),
  });
  await open(f, "A");
  await open(f, "B");
  assert.equal(row(f, "B").props["aria-current"], true);
  a.resolve({ items: [memory("A")] });
  await f.settle();
  assert.equal(row(f, "B").props["aria-current"], true);
});
test("edit uses original revision and only sends changed fields; canceled delete never writes", async () => {
  const { f, writes } = await setup();
  await open(f, "A");
  await f.act(f.button("删除"));
  assert.equal(writes.length, 0);
  await edit(f);
  await change(f, "记忆标题", "new fixture title");
  await f.act(f.button("保存"));
  assert.deepEqual(writes, [
    [
      "/api/memory/edit",
      {
        id: "A",
        changes: { title: "new fixture title" },
        expected_sha256: "rev-A",
      },
    ],
  ]);
});
test("failed edit preserves the actual unsaved text for conflict resolution", async () => {
  const { f } = await setup({
    write: () => {
      throw Error("fixture conflict");
    },
  });
  await open(f, "A");
  await edit(f);
  await change(f, "记忆正文", "unsaved fictional text");
  await f.act(f.button("保存"));
  assert.equal(input(f, "记忆正文").props.value, "unsaved fictional text");
  assert.ok(f.text(f.tree).includes("fixture conflict"));
});
test(
  "empty filter removes old detail controls and pending explicit reads must not revive them",
  async () => {
    const a = deferred();
    const { f } = await setup({
      detail: () => a.promise,
      list: (u) =>
        u.searchParams.get("q")
          ? { items: [], filtered: 0 }
          : { items: [memory("A")], filtered: 1 },
    });
    await open(f, "A");
    await change(f, "搜索记忆", "missing fixture");
    await f.act(
      f.find((n) => n.type === "form"),
      "onSubmit",
      { preventDefault() {} },
    );
    assert.ok(f.text(f.tree).includes("没有找到记忆"));
    a.resolve({ items: [memory("A")] });
    await f.settle();
    assert.ok(!f.all().some((n) => n.props["aria-label"] === "编辑"));
  },
);
test("switch growth range blocks stale exports and late reports",async()=>{const late=deferred(),growth=deferred();const f=fixture("MemoryGrowthPanel",async p=>p.includes("growth-report")?late.promise:growth.promise,{initialGrowth:{summary:{from_date:"2026-12-01",to_date:"2026-12-07"},days:[]}});await f.settle();await f.act(f.button("生成增长报告"));await f.act(f.button("30 天"));assert.equal(f.button("生成增长报告").props.disabled,true);late.resolve({markdown:"stale export"});growth.resolve({summary:{from_date:"2026-11-08",to_date:"2026-12-07"},days:[]});await f.settle();assert.doesNotMatch(f.text(f.tree),/stale export/);assert.equal(f.button("生成增长报告").props.disabled,false);});
test("growth date details/report latest user selection only",async()=>{const a=deferred(),b=deferred(),old=deferred(),latest=deferred();const f=fixture("MemoryGrowthPanel",async p=>p.includes("day-changes")?(p.includes("2026-12-01")?a.promise:b.promise):p.includes("format=summary")?old.promise:latest.promise,{initialGrowth:{summary:{from_date:"2026-12-01",to_date:"2026-12-02"},days:[{date:"2026-12-01",added:1,updated:2},{date:"2026-12-02",added:2,updated:1}]}});await f.settle();for(const d of ["2026-12-01","2026-12-02"])await f.act(f.find(n=>n.type==="button"&&n.props.title?.startsWith(d)));b.resolve({date:"2026-12-02",changes:[{title:"latest day"}]});await f.settle();a.resolve({date:"2026-12-01",changes:[{title:"stale day"}]});await f.settle();assert.match(f.text(f.tree),/latest day/);assert.doesNotMatch(f.text(f.tree),/stale day/);await f.act(f.button("生成摘要报告"));await f.act(f.button("生成增长报告"));latest.resolve({markdown:"latest report"});await f.settle();old.resolve({markdown:"stale report"});await f.settle();assert.match(f.text(f.tree),/latest report/);assert.doesNotMatch(f.text(f.tree),/stale report/);});
test("dirty memory draft guard cancels navigation and blocks pending write",async()=>{let approve=false, confirmations=0;const pending=deferred();const {f}=await setup({write:()=>pending.promise},()=>{confirmations++;return approve});await open(f,"A");await edit(f);assert.equal(f.navigate(),true);assert.equal(confirmations,0);await change(f,"记忆正文","local draft");assert.equal(f.navigate(),false);assert.equal(input(f,"记忆正文").props.value,"local draft");approve=true;assert.equal(f.navigate(),true);await f.act(f.button("保存"));assert.equal(f.navigate(),false);pending.resolve({message:"saved"});await f.settle();assert.equal(f.navigate(),true);});
test(
  "archive A refreshes list but keeps B open",
  async () => {
    const pending = deferred();
    const { f } = await setup({ write: () => pending.promise });
    await open(f, "A");
    await f.act(f.button("归档"));
    await open(f, "B");
    pending.resolve({ message: "archived" });
    await f.settle();
    assert.equal(row(f, "B").props["aria-current"], true);
  },
);
test("acknowledging an already applied draft disables duplicate write",async()=>{let fresh=false;const {f,writes}=await setup({detail:()=>({items:[{...memory("A"),body_exact:fresh?"Converged":"Before",edit_revision:fresh?"new":"old",bucket:"dynamic"}]}),write:()=>{fresh=true;throw Error("conflict");}});await open(f,"A");await edit(f);await change(f,"记忆正文","Converged");await f.act(f.button("保存"));await f.act(f.button("读取最新版本"));await f.act(f.button("已核对，继续编辑"));assert.equal(input(f,"记忆正文").props.value,"Converged");assert.equal(f.button("保存").props.disabled,true);assert.equal(writes.length,1);});
test("lock writes serialize without losing newer B selection", async()=>{
  const pending=deferred(), locked=new Set();
  const current=id=>({...memory(id),bucket:"dynamic",locked:locked.has(id)});
  const {f,writes}=await setup({detail:id=>({items:[current(id)]}),list:()=>({items:[current("A"),current("B")],filtered:2}),write:async(path,body)=>{if(body.id==="A")await pending.promise;locked.add(body.id);return {message:"locked"};}});
  await open(f,"A");await f.act(f.button("锁定"));assert.equal(writes.length,1);
  await open(f,"B");assert.equal(row(f,"B").props["aria-current"],true);assert.equal(f.button("锁定").props.disabled,true);
  await f.act(f.button("锁定"));assert.equal(writes.length,1);
  pending.resolve({message:"locked A"});await f.settle();assert.equal(row(f,"B").props["aria-current"],true);assert.equal(f.button("锁定").props.disabled,false);
  await f.act(f.button("锁定"));assert.deepEqual(writes.map(([path,body])=>[path,body.id,body.locked]),[["/api/memory/lock","A",true],["/api/memory/lock","B",true]]);assert.equal(row(f,"B").props["aria-current"],true);assert.ok(f.button("解锁"));
});
test("health schedule serializes save and scan, protects draft, renders returned settings",async()=>{
  const pending=deferred(),requests=[];
  const f=fixture("MemoryEngineView",async(p,b)=>{requests.push([p,b]);if(p==="/api/brain/health/settings")return pending.promise;if(p.includes("/api/brain/health"))return {settings:{enabled:true,schedule:"daily_night"},report:{checks:[]}};throw Error(p);},{mode:"desktop",tab:"health"});await f.settle();
  await change(f,"检查频率","every_6h");await f.act(f.button("保存"));assert.equal(requests.at(-1)[0],"/api/brain/health/settings");assert.equal(requests.at(-1)[1].schedule,"every_6h");assert.equal(input(f,"检查频率").props.value,"every_6h");assert.equal(input(f,"检查频率").props.disabled,true);
  assert.equal(f.button("立即检查").props.disabled,true);assert.equal(f.button("检查日期范围").props.disabled,true);assert.equal(f.button("运行与健康").props.disabled,true);assert.ok(!f.all().some(n=>n.type==="button"&&f.text(n).trim()==="重试"&&!n.props.disabled));const n=requests.length;await f.act(f.button("立即检查"));await f.act(f.button("检查日期范围"));await f.act(f.button("运行与健康"));assert.equal(requests.length,n);assert.equal(input(f,"检查频率").props.value,"every_6h");
  pending.resolve({settings:{enabled:true,schedule:"daily_night"}});await f.settle();assert.equal(input(f,"检查频率").props.value,"daily_night");assert.equal(input(f,"检查频率").props.disabled,false);assert.equal(f.button("立即检查").props.disabled,false);
});
test("shared clipboard rejection never reports success",async()=>{const f=fixture("MemoryGrowthPanel",async()=>({markdown:"fixture markdown"}),{initialGrowth:{summary:{from_date:"2026-12-01",to_date:"2026-12-02"},days:[]}},{copyText:async()=>{throw Error("denied")}});await f.settle();await f.act(f.button("生成增长报告"));await f.act(f.button("复制报告"));assert.match(f.text(f.tree),/denied/);assert.doesNotMatch(f.text(f.tree),/已复制/);});
test("overview refresh preserves displayed result until new response arrives", async () => {
  const pending = deferred();
  let reads = 0;
  const f = fixture(
    "MemoryEngineView",
    async (p) =>
      p === "/api/brain/overview"
        ? reads++
          ? pending.promise
          : { counts: { active: 53, archived: 6 }, layers: [] }
        : { available: false },
    { mode: "desktop", tab: "overview" },
  );
  await f.settle();
  assert.ok(f.text(f.tree).includes("53"));
  await f.act(f.button("健康检查"));
  await f.act(f.button("运行与健康"));
  assert.ok(f.text(f.tree).includes("53"));
  pending.resolve({ counts: { active: 54, archived: 6 }, layers: [] });
  await f.settle();
  assert.ok(f.text(f.tree).includes("54"));
});

test("CRLF baseline is compared as textarea text, no no-op write", async()=>{const {f,writes}=await setup({detail:()=>({items:[{...memory("A"),body_exact:"a\r\nb",bucket:"dynamic"}]})});await open(f,"A");await edit(f);await change(f,"记忆正文","a\nb");assert.equal(f.button("保存").props.disabled,true);assert.equal(writes.length,0);});

test("raw memory reads all pages using one historical revision",async()=>{const pages=[];const {f}=await setup({raw:u=>{pages.push(u.searchParams.toString());return u.searchParams.get("offset")==="0"?{text:"first ",version:"revision1",next_offset:6}:{text:"second",version:"revision1",next_offset:null};}});await open(f,"A");await f.act(f.find(n=>n.type==="details"&&f.text(n).includes("原始文件与来源")),"onToggle",{currentTarget:{open:true}});assert.match(f.text(f.tree),/first second/);assert.equal(pages.length,2);assert.match(pages[1],/version=revision1/);});
test("raw paging rejects changed revisions and stops after selecting another record",async()=>{
  const changed=await setup({raw:u=>u.searchParams.get("offset")==="0"?{text:"old ",version:"one",next_offset:4}:{text:"new",version:"two",next_offset:null}});
  await open(changed.f,"A");await changed.f.act(changed.f.find(n=>n.type==="details"&&changed.f.text(n).includes("原始文件与来源")),"onToggle",{currentTarget:{open:true}});
  assert.match(changed.f.text(changed.f.tree),/原始文件已变化或无法读取/);
  const first=deferred(),pages=[];
  const {f}=await setup({raw:u=>{pages.push(u.searchParams.toString());return first.promise}});
  await open(f,"A");await f.act(f.find(n=>n.type==="details"&&f.text(n).includes("原始文件与来源")),"onToggle",{currentTarget:{open:true}});
  await open(f,"B");first.resolve({text:"old",version:"one",next_offset:3});await f.settle();assert.equal(pages.length,1);
});
test("restricted scope suppresses cognition navigation and unauthorized reads",async()=>{const paths=[];const f=fixture("MemoryVaultView",async p=>{paths.push(p);return {items:[],filtered:0}},{mode:"desktop",scope:"memory",tab:"cognition"});await f.settle();assert.equal(paths.length,1);assert.match(paths[0],/memory\/library/);assert.doesNotMatch(f.text(f.tree),/习得认知/);});
test("event list resolves formal events/id and filters title or summary",async()=>{const paths=[];const f=fixture("MemoryEventsPanel",async p=>{paths.push(p);return p==="/api/memory/events"?{events:[{id:"e1",title:"fixture event",summary:"travel"}]}:{event_id:"e1",title:"fixture event",story:"event story"}},{mode:"desktop",onOpenMemory:()=>{}});await f.settle();assert.match(f.text(f.tree),/fixture event/);await f.act(input(f,"搜索经历"),"onChange",{target:{value:"missing"}});assert.doesNotMatch(f.text(f.tree),/fixture event/);await f.act(input(f,"搜索经历"),"onChange",{target:{value:"travel"}});await f.act(f.find(n=>n.type==="button"&&f.text(n).includes("fixture event")));assert.ok(paths.some(p=>p==="/api/memory/event?id=e1"));assert.match(f.text(f.tree),/event story/);});

test("event stage selection guard asks before navigation",async()=>{let approve=false;const f=fixture("MemoryEventsPanel",async p=>p==="/api/memory/events"?{events:[{id:"e",title:"story"}]}:{event_id:"e",title:"story",stages:[{stage_id:"stage",text:"fixture stage"}]},{mode:"desktop",onOpenMemory:()=>{}},{window:{confirm:()=>approve}});await f.settle();await f.act(f.find(n=>n.type==="button"&&f.text(n).includes("story")));assert.equal(f.navigate(),true);await f.act(f.find(n=>n.type==="input"&&n.props.type==="checkbox"),"onChange",{target:{checked:true}});assert.equal(f.navigate(),false);approve=true;assert.equal(f.navigate(),true);});

test("rejected health settings write retains chosen draft for retry",async()=>{const f=fixture("MemoryEngineView",async(p)=>{if(p==="/api/brain/health/settings")throw Error("fixture save rejected");return {settings:{enabled:true,schedule:"daily_night"},report:{checks:[]}};},{mode:"desktop",tab:"health"});await f.settle();await change(f,"检查频率","every_6h");await f.act(f.button("保存"));assert.match(f.text(f.tree),/fixture save rejected/);assert.equal(input(f,"检查频率").props.value,"every_6h");assert.equal(input(f,"检查频率").props.disabled,false);});
