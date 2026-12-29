"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { allowedChatRequest } = require("../api-allowlist.cjs");
const { fixture } = require("./model-fallback-settings.test.cjs");
const overview = (consolidation) => ({
  counts: { active: 12, archived: 3 },
  layers: [{
    id: "experience", name: "经历整理", enabled: true, toggle_key: "experience",
    tone: "warn", status_text: "整理失败 · 等待重试",
  }],
  growth: {},
  consolidation,
});
async function engine(tab, handler) {
  const f = fixture("MemoryEngineView", handler, {
    mode: "desktop",
    tab,
  });
  await f.settle();
  return f;
}
test("Brain overview shows authoritative consolidation state and manual run", async () => {
  let calls = [];
  const f = await engine("overview", async (p, b) => {
    calls.push([p, b]);
    if (p === "/api/brain/overview")
      return overview({
        available: true,
        settings: {enabled: false, interval_hours: 24}, settings_revision: 3,
        effective: {
          status_text: "fixture off",
          ...(calls.length > 1 && {last_status:"completed", last_run_at:"2026-12-29T08:00:00+08:00"}),
          runs_today: 0,
          pending_memories: 171, pending_autonomy: 553, model: "fixture", effort: "high",
        },
        budget: { spent_cny: "0", remaining_cny: "10" },
      });
    if (p === "/api/brain/consolidation/settings") return {ok:true};
    if (p === "/api/brain/consolidation/run")
      return { status: "running" };
    throw Error(p);
  });
  assert.ok(f.text(f.tree).includes("fixture off"));
  assert.match(f.text(f.tree), /171 条记忆、553 次自主活动/);
  assert.match(f.text(f.tree), /共享余额 ¥10/);
  assert.ok(f.text(f.tree).includes("整理失败 · 等待重试"));
  await f.act(f.button("开启自动整理"));
  assert.equal(calls[1][1].values.enabled, true);
  assert.equal(calls[1][1].expected_revision, 3);
  calls.splice(0, 2);
  await f.act(f.button("整理一次"));
  assert.equal(calls[1][1].action, "start");
  assert.ok(f.text(f.tree).includes("本次整理已完成"));
  assert.deepEqual(calls.map(([p]) => p), [
    "/api/brain/overview",
    "/api/brain/consolidation/run",
    "/api/brain/overview",
  ]);
});
test("Manual Dream reads the final receipt after starting, including empty work", async () => {
  let reason = "invalid_response";
  const f = await engine("overview", async (path) => {
    if (path === "/api/brain/overview") return overview({
      available: true,
      effective: { last_run_at: "2026-12-29T08:00:00+08:00", last_reason: reason },
      budget: { spent_cny: "0.12", remaining_cny: "9.88" },
    });
    assert.equal(path, "/api/brain/consolidation/run");
    reason = reason === "invalid_response" ? "output_truncated" : "no_new_material";
    return { status: "running" };
  });
  await f.act(f.button("整理一次"));
  assert.match(f.text(f.tree), /输出被截断/);
  await f.act(f.button("整理一次"));
  assert.match(f.text(f.tree), /没有新材料/);
  assert.doesNotMatch(f.text(f.tree), /输出被截断/);
  assert.match(f.text(f.tree), /今日 ¥0\.12/);
});
test("Brain overview shows budget unavailable instead of zero or NaN when ledger is unreadable", async () => {
  const f = await engine("overview", async (p) => {
    if (p === "/api/brain/overview")
      return overview({
        available: true,
        effective: {
          code: "budget_unavailable",
          status_text: "今日费用账本暂不可读（未统计为 0，发送前仍受预算上限约束）",
          runs_today: 0,
          pending_memories: 171, pending_autonomy: 553, model: "fixture", effort: "high",
        },
        budget: { spent_cny: null, pending_cny: null, remaining_cny: null, daily_cap_cny: "2", unavailable: true },
      });
    throw Error(p);
  });
  const text = f.text(f.tree);
  assert.ok(text.includes("今日账本暂不可读"));
  assert.ok(!text.includes("今日 ¥0"));
  assert.ok(!text.includes("NaN"));
});
test("Brain Health can run the first scan without an existing report", async () => {
  let calls = [];
  const f = await engine("health", async (p, b) => {
    calls.push([p, b]);
    if (p.includes("/api/brain/health/scan"))
      return {
        report: {
          summary: { status_label: "fixture scan complete" },
          checks: [],
        },
        settings: { enabled: false, schedule: "manual_only" },
      };
    return { settings: { enabled: false, schedule: "manual_only" } };
  });
  assert.ok(f.text(f.tree).includes("尚无检查结果"));
  await f.act(f.button("立即检查"));
  assert.ok(f.text(f.tree).includes("fixture scan complete"));
  assert.equal(calls.filter(([p]) => p === "/api/brain/health/scan").length, 1);
});
test("Brain Recall shows selected turn, model and actual report", async () => {
  let paths = [];
  const f = await engine("recall", async (p) => {
    paths.push(p);
    if (p.startsWith("/api/brain/recall-report"))
      return { markdown: "fixture diagnostic report" };
    return {
      items: [
        { request_id: "r1", summary: "fixture turn", model: "fixture model" },
      ],
      total: 1,
    };
  });
  const row = f.find(
    (n) => n.type === "button" && f.text(n).includes("fixture turn"),
  );
  await f.act(row);
  assert.ok(f.text(f.tree).includes("fixture model"));
  const report = f.find((n) => n.type === "button" && /报告/.test(f.text(n)));
  await f.act(report);
  assert.ok(f.text(f.tree).includes("fixture diagnostic report"));
  assert.ok(paths.some((p) => p.startsWith("/api/brain/recall-report")));
});
test("Electron api-allowlist allows active consolidation routes and rejects retired weights/experience routes", () => {
  const allowed = allowedChatRequest;
  assert.equal(allowed("/api/brain/consolidation", "GET"), true);
  assert.equal(allowed("/api/peter-page", "GET", "peter"), true);
  assert.equal(
    allowed("/api/peter-page?view=cognition", "GET", "peter"),
    false,
  );
  assert.equal(
    allowed("/api/peter-page?view=cognition", "GET", "brain-cognition"),
    true,
  );
  assert.equal(
    allowed("/api/peter-page?view=cognition&view=cognition", "GET"),
    false,
  );
  assert.equal(allowed("/api/brain/consolidation?limit=12", "GET"), true);
  assert.equal(allowed("/api/brain/consolidation?evil=1", "GET"), false);
  assert.equal(allowed("/api/brain/consolidation/settings", "POST"), true);
  assert.equal(allowed("/api/brain/consolidation/run", "POST"), true);
  assert.equal(allowed("/api/brain/experience-injection", "POST"), false);
  assert.equal(allowed("/api/brain/consolidation/experience", "POST"), false);
  assert.equal(allowed("/api/brain/consolidation/cognition", "POST"), false);
  assert.equal(allowed("/api/brain/memory-weights", "GET"), false);
  assert.equal(allowed("/api/brain/memory-weights", "POST"), false);
  assert.equal(allowed("/api/config/inventory", "GET"), false);
});

// Ledger default-off, frequency, cost and revision-bound save are exercised in react-smoke.cjs (real Electron iframe).
test("cognition evidence, tool-driven Dream changes, and full historical experience list retained", async () => {
  const requests=[];
  const f=fixture("MemoryCognitionPanel",async p=>{requests.push(p);return p.startsWith("/api/brain/consolidation?")?{available:true,experience_candidates:[{id:"second",trigger_condition:"second experience",guidance:"more details",evidence_refs:["second source"]}],experience_paging:{page:2,pages:2}}:{learned:{relationship:{items:[{text:"confirmed relationship",status:"confirmed",sources:["relationship evidence"]}]}},consolidation:{available:true,recent_runs:[{status:"completed",note:"整理了两条重复经历",changes:[{tool:"trace_mem",summary:"伞（已结案）",result:"Experience event closed"}],results:{cognition_updates:[{text:"prior thought",evidence_refs:["prior evidence"]}]}}],experience_candidates:[{id:"first",trigger_condition:"first experience",guidance:"first details"}],experience_paging:{page:1,pages:2,limit:1}}};});
  await f.settle();
  const out = f.text(f.tree);
  assert.match(out,/relationship evidence/);assert.match(out,/prior evidence/);assert.match(out,/first experience/);
  assert.match(out,/整理了两条重复经历/);assert.match(out,/trace_mem/);assert.match(out,/伞（已结案）/);
  await f.act(f.button("加载更多经验"));assert.match(f.text(f.tree),/first experience/);assert.match(f.text(f.tree),/second experience/);assert.match(f.text(f.tree),/second source/);assert.ok(requests.some(p=>p.includes("experience_page=2")));
});
// The legacy brain-cognition window reads and renders the real API response in react-smoke.cjs.
test("facts and growth post revision-bound text and keep a rejected draft", async () => {
  const posts = [];
  const sections = {
    facts: { text: "Existing fact", updated_at: "v1" },
    growth: { text: "Existing growth", updated_at: "v2" },
  };
  const f = fixture(
    "MemoryCognitionPanel",
    async (p, b) => {
      if (b) {
        posts.push(JSON.parse(JSON.stringify(b)));
        if (b.section === "facts") throw Error("fixture conflict");
        sections.growth = { text: b.text, updated_at: "v3" };
        return { ok: true };
      }
      return {
        learned: { sections },
        versions: [{ diff: ["fixture previous version"] }],
      };
    },
    { mode: "desktop" },
  );
  await f.settle();
  assert.ok(f.text(f.tree).includes("fixture previous version"));
  const field = (label) => f.find((n) => n.props["aria-label"] === label);
  await f.act(field("编辑他记的你"));
  await f.act(field("他记的你"), "onChange", { target: { value: "new fact" } });
  await f.act(f.button("保存"));
  assert.equal(field("他记的你").props.value, "new fact");
  assert.ok(f.text(f.tree).includes("fixture conflict"));
  await f.act(f.button("取消"));
  await f.act(field("编辑成长记录"));
  await f.act(field("成长记录"), "onChange", {
    target: { value: "new growth" },
  });
  await f.act(f.button("保存"));
  assert.deepEqual(posts, [
    {
      action: "save_learned",
      section: "facts",
      text: "new fact",
      expected_updated_at: "v1",
    },
    {
      action: "save_learned",
      section: "growth",
      text: "new growth",
      expected_updated_at: "v2",
    },
  ]);
  assert.ok(f.text(f.tree).includes("new growth"));
});
test("failed growth read distinguished from empty or dated growth",async()=>{for(const [value,expected] of [[null,"无法读取更新记录"],[{summary:{},days:[]},"暂无更新记录"],[{summary:{last_updated_at:"2026-01-02T03:04:05",history_incomplete:true,history_incomplete_reason:"fixture incomplete"},days:[]},"最后更新"]]){const f=fixture("MemoryGrowthPanel",async()=>assert.fail("unexpected request"),{initialGrowth:value});await f.settle();assert.match(f.text(f.tree),new RegExp(expected));if(value?.summary?.history_incomplete)assert.match(f.text(f.tree),/fixture incomplete/);}});
test("incomplete period card does not show unchecked zeros",async()=>{const f=await engine("health",async()=>({report:{period:{requested:true,status:"incomplete"},checks:[]},period_lines:["指定期间检查未完成，计数未统计。"]}));const output=f.text(f.tree);assert.match(output,/指定期间变化与异常/);assert.match(output,/计数未统计/);assert.doesNotMatch(output,/期间新增.*0/);});
test("one complete snapshot is unknown, not verified zero change",async()=>{const f=await engine("health",async()=>({report:{period:{requested:true,status:"available",historical_state:{delta_known:false,limit:"只有一条完整快照，变化未知"}},checks:[]},period_lines:["期间新增记忆：2 条"]}));const output=f.text(f.tree);assert.match(output,/变化未知/);assert.match(output,/新增记忆：2/);assert.doesNotMatch(output,/活跃记忆变化 0/);});

test("health range scan sends actual selected dates and exposes returned evidence",async()=>{const requests=[];const f=await engine("health",async(p,b)=>{requests.push([p,b]);return {report:{checks:[{severity:"warn",title:"fixture issue",source:"evidence-file",evidences:[{label:"fixture label",note:"proof"}]}]},settings:{enabled:false,schedule:"manual_only"}}});const field=label=>f.find(n=>n.props["aria-label"]===label);await f.act(field("巡检开始日期"),"onChange",{target:{value:"2026-12-20"}});await f.act(field("巡检结束日期"),"onChange",{target:{value:"2026-12-22"}});await f.act(f.button("检查日期范围"));assert.equal(requests.at(-1)[0],"/api/brain/health/scan");assert.equal(requests.at(-1)[1].from,"2026-12-20");assert.equal(requests.at(-1)[1].to,"2026-12-22");assert.match(f.text(f.tree),/evidence-file/);assert.match(f.text(f.tree),/proof/);});
test("recall hit and miss filters use authoritative query", async()=>{const paths=[];const f=await engine("recall",async p=>{paths.push(p);return {items:[],total:0}});await f.act(f.find(n=>n.props["aria-label"]==="召回状态"),"onChange",{target:{value:"miss"}});await f.act(f.find(n=>n.type==="form"),"onSubmit",{preventDefault(){}});assert.ok(paths.some(p=>p.includes("status=miss")));});
test("detached memory window only uses the library and cannot run brain actions", () => {
  assert.equal(allowedChatRequest("/api/memory/library", "GET", "memory"), true);
  assert.equal(allowedChatRequest("/api/brain/growth", "GET", "memory"), false);
  assert.equal(allowedChatRequest("/api/brain/layer-toggle", "POST", "memory"), false);
  assert.equal(allowedChatRequest("/api/brain/health/scan", "POST", "memory"), false);
});

test("dirty cognition guard cancels navigation without losing text",async()=>{let approve=false;const f=fixture("MemoryCognitionPanel",async()=>({learned:{sections:{facts:{text:"original",updated_at:"r"}}}}),{}, {window:{confirm:()=>approve}});await f.settle();await f.act(f.find(n=>n.props["aria-label"]==="编辑他记的你"));assert.equal(f.navigate(),true);await f.act(f.find(n=>n.props["aria-label"]==="他记的你"),"onChange",{target:{value:"new facts"}});assert.equal(f.navigate(),false);assert.match(f.text(f.tree),/他记的你/);approve=true;assert.equal(f.navigate(),true);});
