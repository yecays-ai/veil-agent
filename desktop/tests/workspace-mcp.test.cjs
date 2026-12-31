"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { fixture } = require("./model-fallback-settings.test.cjs");
async function setup({
  mode = "desktop",
  service = {},
  enabled = true,
  allow = true,
  fail = false,
  conflict = false,
} = {}) {
  const sent = [];
  let state = {
    enabled,
    revision: 12,
    services: [
      {
        id: "sample",
        enabled: false,
        permission: "ask",
        status: "off",
        tools: ["echo"],
        ...service,
      },
      { id: "untouched", builtin: true, adapter: "fixture", enabled: true },
    ],
  };
  const f = fixture(
    "McpToolsView",
    async (path, body) => {
      if (path === "/api/mobile/nowhere")
        return {
          state: {
            pos: [1, 2],
            path: [
              { lat: 1, lon: 2 },
              { lat: 3, lon: 4 },
            ],
          },
          postcards: [
            { text: "fixture postcard", stamp: { place: "fixture island" } },
          ],
        };
      assert.ok(path.startsWith("/api/mcp"));
      if (!body) return state;
      sent.push(JSON.parse(JSON.stringify(body)));
      if (conflict && body.revision !== state.revision) throw Object.assign(Error("配置已更新，请核对后保存"), { status: 409 });
      assert.equal(body.revision, state.revision);
      if (fail) throw Error("fixture write failed");
      if (body.manifest) {
        const { id, ...metadata } = body.manifest;
        state = { ...state, revision: state.revision + 1, services: [
          ...state.services.filter(s=>s.id!==id),
          {id, package:{...metadata,sha256:"a".repeat(64)}, source:`workspace/mcp-local/${id}.py`, enabled:false,permission:"ask",status:"off",tools:[]}
        ] };
      } else state = { ...body, revision: state.revision + 1 };
      return state;
    },
    { mode },
    { window: { confirm: () => allow } },
  );
  await f.settle();
  return { f, sent, update: (change) => { state = { ...change(state), revision: state.revision + 1 }; } };
}
const switches = (f) =>
  f.all().filter((n) => n.props.role === "switch");
const isChecked = (n) => n.props["aria-checked"] ?? n.props.checked;
const toggle = (f) => {
  const sw = switches(f)[1];
  return sw.type === "input"
    ? f.act(sw, "onChange", { target: { checked: !sw.props.checked } })
    : f.act(sw, "onClick", { stopPropagation() {} });
};
test("trusted read grant sends only the explicitly selected descriptor after owner confirmation", async () => {
  const signature = "a".repeat(40);
  const service = { enabled: true, status: "connected", read_candidates: { echo: signature } };
  const denied = await setup({ service, allow: false });
  const button = f => f.find(n => n.props["aria-label"] === "确认为可信只读 echo");
  await denied.f.act(button(denied.f));
  assert.equal(denied.sent.length, 0);
  const { f, sent } = await setup({ service });
  await f.act(button(f));
  assert.deepEqual(sent[0].services[0].trusted_reads, { echo: signature });
  assert.equal(sent[0].services[0].permission, "ask");
  assert.equal(sent[0].services[1].trusted_reads, undefined);
  await f.act(f.find(n => n.props["aria-label"] === "撤销可信只读 echo"));
  assert.deepEqual(sent[1].services[0].trusted_reads, {});
  const phone = await setup({ mode: "mobile", service });
  assert.ok(!phone.f.all().some(n => n.props["aria-label"] === "确认为可信只读 echo"));
});

test("MCP shows server states, tools and connection errors", async () => {
  const { f } = await setup({
    enabled: false,
    service: { enabled: true, error: "fixture connection error" },
  });
  assert.equal(isChecked(switches(f)[0]), false);
  assert.equal(isChecked(switches(f)[1]), true);
  assert.ok(f.text(f.tree).includes("echo"));
  assert.ok(f.text(f.tree).includes("fixture connection error"));
  assert.ok(f.button("移除"));
});
test("service toggle preserves requested permission, revision and other services even when write fails", async () => {
  const { f, sent } = await setup({ fail: true });
  await toggle(f);
  assert.equal(sent[0].services[0].enabled, true);
  assert.equal(sent[0].services[0].permission, "ask");
  assert.equal(sent[0].services[1].adapter, "fixture");
  assert.equal(isChecked(switches(f)[1]), false);
  assert.ok(f.text(f.tree).includes("fixture write failed"));
});
test("MCP revision conflict reloads the displayed configuration but retains the unsaved edit", async () => {
  const { f, sent, update } = await setup({ conflict: true, service: { command: "original" } });
  await f.act(f.button("编辑"));
  await f.act(f.find(n => n.type === "input" && n.props.value === "original"), "onChange", { target: { value: "my draft" } });
  update(state => ({ ...state, services: state.services.map(s => s.id === "untouched" ? { ...s, enabled: false } : { ...s, permission: "direct" }) }));
  const submit = () => f.act(f.find(n => n.type === "form"), "onSubmit", { preventDefault() {} });
  await submit();
  assert.equal(sent[0].revision, 12);
  assert.equal(f.find(n => n.type === "input" && n.props.value === "my draft").props.value, "my draft");
  assert.ok(f.text(f.tree).includes("配置已更新，请核对后保存"));
  await submit();
  assert.equal(sent[1].revision, 13);
  assert.equal(sent[1].services[0].command, "my draft");
  assert.equal(sent[1].services[0].permission, "direct");
  assert.equal(sent[1].services[1].enabled, false);
});
test("desktop managed service requires assent and revokes the grant on disable", async () => {
  for (const [previous, allow, expected] of [
    [false, false, false],
    [false, true, true],
    [true, true, true],
  ]) {
    const { f, sent } = await setup({
      allow,
      service: {
        managed: "nowhere",
        enabled: previous,
        direct_grant: previous,
      },
    });
    await toggle(f);
    assert.equal(sent.length, Number(expected));
    if (expected) assert.equal(sent[0].services[0].direct_grant, !previous);
    else assert.equal(isChecked(switches(f)[1]), previous);
  }
});
test("phone has safe garden link and does not expose arbitrary MCP pages", async () => {
  const { f } = await setup({
    mode: "mobile",
    service: { id: "galatea_garden" },
  });
  const link = f.find((n) => n.type === "a");
  assert.equal(link.props.href, "https://galatea.abysslumina.com/");
  assert.equal(link.props.target, "_blank");
  assert.equal(link.props.rel, "noopener noreferrer");
  for (const id of ["printer", "github", "chrome_bridge"]) {
    const { f: q } = await setup({ mode: "mobile", service: { id } });
    assert.equal(q.all().filter((n) => n.type === "a").length, 0);
  }
});
test("phone managed service can inspect real journey data but cannot grant direct control", async () => {
  const { f, sent } = await setup({
    mode: "mobile",
    service: { managed: "nowhere", direct_grant: false },
  });
  await toggle(f);
  assert.equal(sent[0].services[0].direct_grant, false);
  await f.act(f.button("查看旅程地图"));
  assert.ok(f.text(f.tree).includes("fixture postcard"));
  assert.ok(f.find((n) => n.type === "polyline"));
  await toggle(f);
  assert.equal(sent[1].services[0].direct_grant, false);
});
test("phone keeps service switch and hides desktop add/edit/remove", async () => {
  const { f, sent } = await setup({ mode: "mobile" });
  assert.ok(
    !f
      .all()
      .some(
        (n) =>
          n.type === "button" &&
          ["添加服务", "编辑", "移除"].includes(f.text(n).trim()),
      ),
  );
  await toggle(f);
  assert.equal(sent[0].services[0].enabled, true);
});
// Real selection, refresh and keyboard focus are covered in react-smoke.cjs.

test("host MCP page IPC allows only known service pages and authorised windows", async () => {
  const source = require("node:fs").readFileSync(
    require("node:path").join(__dirname, "../main.cjs"),
    "utf8",
  );
  const start = source.indexOf("ipcMain.handle('chat:open-mcp-page'");
  const end = source.indexOf("ipcMain.handle('view:detach'", start);
  assert.ok(start >= 0 && end > start);
  const opened = [];
  let services = [
    { id: "galatea_garden" },
    { managed: "nowhere", observer_url: "http://127.0.0.1:18891/" },
  ];
  let handler,
    reads = 0;
  require("node:vm").runInNewContext(source.slice(start, end), {
    URL,
    ipcMain: {
      handle(name, fn) {
        assert.equal(name, "chat:open-mcp-page");
        handler = fn;
      },
    },
    fromChat: (e) => e === "chat",
    detachedViewFromEvent: (e) => e,
    endpointRequest: async (route) => {
      assert.equal(route, "/api/mcp");
      reads++;
      return { services };
    },
    shell: {
      openExternal: async (url) => {
        opened.push(url);
      },
    },
  });
  const garden = "https://galatea.abysslumina.com/",
    journey = "http://127.0.0.1:18891/";
  for (const [sender, address] of [
    ["memory", garden],
    ["chat", "https://evil.invalid/"],
    ["mcp", "http://127.0.0.1:18892/"],
    ["chat", "http://127.0.0.1:18891/private"],
    ["chat", "http://user@127.0.0.1:18891/"],
    ["chat", "file:///C:/Windows/"],
  ])
    assert.equal(await handler(sender, address), false);
  assert.equal(await handler("chat", garden), true);
  assert.equal(await handler("mcp", journey), true);
  services = [];
  assert.equal(await handler("chat", garden), false);
  assert.equal(await handler("chat", journey), false);
  assert.deepEqual(opened, [garden, journey]);
  assert.ok(reads >= 4);
});


test("local extension manifest stays disabled and uses the existing desktop controls", async () => {
  const { f, sent } = await setup();
  const manifest = {id:"self_packing",name:"Packing calculator",version:"1",description:"Read-only calculation"};
  const input=()=>f.find(n=>n.type==="input"&&n.props["aria-label"]==="导入扩展清单");
  await f.act(input(),"onChange",{currentTarget:{files:[{size:100,text:async()=>JSON.stringify(manifest)}],value:"a.json"}});
  assert.deepEqual(sent[0], {manifest, revision:12});
  assert.ok(f.text(f.tree).includes("Packing calculator"));
  assert.ok(f.text(f.tree).includes("workspace/mcp-local/self_packing.py"));
  const pkgSwitch=f.find(n=>n.props.role==="switch"&&n.props["aria-label"]==="启用 self_packing");
  assert.equal(isChecked(pkgSwitch),false);
  await f.act(pkgSwitch,"onClick",{stopPropagation(){}});
  assert.equal(sent[1].services.find(s=>s.id===manifest.id).enabled,true);
  assert.equal(sent[1].services.find(s=>s.id===manifest.id).permission,"ask");
  const update={...manifest,version:"2"};
  await f.act(input(),"onChange",{currentTarget:{files:[{size:100,text:async()=>JSON.stringify(update)}],value:"a.json"}});
  assert.deepEqual(sent[2], {manifest:update,revision:14});
  assert.equal(isChecked(f.find(n=>n.props.role==="switch"&&n.props["aria-label"]==="启用 self_packing")),false);
  await f.act(f.button("移除"));
  assert.equal(sent[3].services.some(s=>s.id===manifest.id),false);
});

test("phone shows package metadata but cannot import or first-enable a local extension", async () => {
  const {f,sent}=await setup({mode:"mobile",service:{package:{name:"Packing calculator",version:"1",description:"Read-only calculation"},source:"workspace/mcp-local/self_sample.py"}});
  assert.ok(f.text(f.tree).includes("Packing calculator"));
  assert.equal(f.all().some(n=>n.type==="input"&&n.props["aria-label"]==="导入扩展清单"),false);
  const sw=switches(f)[1];assert.equal(sw.props.disabled,true);assert.deepEqual(sent,[]);
});
