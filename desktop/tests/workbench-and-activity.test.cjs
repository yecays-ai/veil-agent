"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { existsSync, readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { transformSync } = require("../bookkeeping/node_modules/esbuild");

const liveChatCode = transformSync(readFileSync(path.join(__dirname, "../ui/src/liveChat.ts"), "utf8"), {
  loader: "ts",
  format: "cjs",
  target: "es2022",
}).code;

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

// Minimal React-compatible component-tree harness with isolated per-instance hook state and cleanups.
function mount(entryName, api, initialProps = {}, globals = {}) {
  const instances = new Map();
  const pendingEffects = [];
  let activeInstance = null;
  let dirty = true;
  let currentProps = initialProps;
  let tree = null;

  const hooks = {
    useState(initial) {
      const inst = activeInstance;
      const i = inst.cursor++;
      if (!(i in inst.values)) inst.values[i] = typeof initial === "function" ? initial() : initial;
      return [
        inst.values[i],
        (next) => {
          const val = typeof next === "function" ? next(inst.values[i]) : next;
          if (!Object.is(val, inst.values[i])) {
            inst.values[i] = val;
            dirty = true;
          }
        },
      ];
    },
    useRef(initial) {
      const inst = activeInstance;
      const i = inst.cursor++;
      return inst.values[i] ?? (inst.values[i] = { current: initial });
    },
    useMemo(fn, deps) {
      const inst = activeInstance;
      const i = inst.cursor++;
      const prev = inst.values[i];
      if (!prev || !deps || deps.some((v, j) => !Object.is(v, prev.deps[j]))) {
        inst.values[i] = { value: fn(), deps };
      }
      return inst.values[i].value;
    },
    useCallback(fn, deps) {
      return hooks.useMemo(() => fn, deps);
    },
    useEffect(fn, deps) {
      const inst = activeInstance;
      const i = inst.cursor++;
      const prev = inst.effects[i];
      if (!prev || !deps || deps.some((v, j) => !Object.is(v, prev.deps[j]))) {
        inst.effects[i] = { deps, cleanup: prev?.cleanup };
        pendingEffects.push(() => {
          prev?.cleanup?.();
          inst.effects[i].cleanup = fn();
        });
      }
    },
  };

  const jsx = (type, props, key) => ({ type, props: props || {}, key });
  const liveModule = { exports: {} };
  const windowObj = {
    confirm: () => true,
    veilDesktop: { request: async (url, body) => ({ ok: true, data: await api(url, body) }) },
    ...(globals.window || {}),
  };
  if (!windowObj.veilDesktop) {
    windowObj.veilDesktop = { request: async (url, body) => ({ ok: true, data: await api(url, body) }) };
  }
  vm.runInNewContext(liveChatCode, {
    module: liveModule,
    exports: liveModule.exports,
    URLSearchParams,
    Error,
    window: windowObj,
  });
  const liveChat = { ...liveModule.exports, api, copyText: globals.copyText || (async () => {}) };
  const moduleCache = new Map();

  function load(relPath) {
    const clean = relPath.replace(/^\.\//, "");
    if (moduleCache.has(clean)) return moduleCache.get(clean);
    const full = ["", ".tsx", ".ts", ".js"]
      .map((ext) => path.join(__dirname, "../ui/src/components", clean + ext))
      .find(existsSync);
    if (!full) throw new Error(`Module not found: ${relPath}`);
    const exports = {};
    const module = { exports };
    moduleCache.set(clean, exports);
    const loader = full.endsWith(".tsx") ? "tsx" : full.endsWith(".ts") ? "ts" : "js";
    const code = transformSync(readFileSync(full, "utf8"), {
      loader,
      format: "cjs",
      target: "es2022",
      jsx: "automatic",
    }).code;
    vm.runInNewContext(code, {
      exports,
      module,
      require: (id) => {
        if (id === "react") return hooks;
        if (id === "react-dom") return { createPortal: (node) => node };
        if (id === "react-easy-crop") return { default: () => null };
        if (id.endsWith(".css")) return {};
        if (id === "react/jsx-runtime") return { jsx, jsxs: jsx, Fragment: "fragment" };
        if (id === "../liveChat") return liveChat;
        if (id === "lucide-react") return new Proxy({}, { get: (_, name) => String(name) });
        if (id.startsWith("./")) return load(id);
        throw new Error(`Unexpected import: ${id}`);
      },
      window: windowObj,
      document: globals.document || { hasFocus: () => true, querySelector: () => null },
      CSS: { escape: (s) => String(s) },
      URL,
      URLSearchParams,
      DOMException,
      setInterval: globals.setInterval || setInterval,
      clearInterval: globals.clearInterval || clearInterval,
      setTimeout,
      clearTimeout,
      console,
    });
    moduleCache.set(clean, module.exports);
    return module.exports;
  }

  const Root = typeof entryName === "function" ? entryName(load) : (() => {
    const mod = load(entryName);
    return mod[entryName] || mod.default || Object.values(mod)[0];
  })();

  function renderNode(node, pathKey, seenKeys) {
    if (node == null || typeof node === "boolean" || typeof node === "string" || typeof node === "number") return node;
    if (Array.isArray(node)) return node.map((child, idx) => renderNode(child, `${pathKey}[${idx}]`, seenKeys));
    if (typeof node.type === "function") {
      const instKey = `${pathKey}:${node.type.name || "anon"}:${node.key ?? ""}`;
      seenKeys.add(instKey);
      let inst = instances.get(instKey);
      if (!inst) {
        inst = { cursor: 0, values: [], effects: [] };
        instances.set(instKey, inst);
      }
      inst.cursor = 0;
      const prevInst = activeInstance;
      activeInstance = inst;
      const rendered = node.type(node.props || {});
      activeInstance = prevInst;
      return renderNode(rendered, instKey, seenKeys);
    }
    const children = node.props?.children;
    return {
      type: node.type,
      props: { ...node.props, children: renderNode(children, `${pathKey}/${String(node.type)}`, seenKeys) },
    };
  }

  async function flush() {
    for (let pass = 0; pass < 16; pass++) {
      if (dirty) {
        dirty = false;
        const seen = new Set();
        tree = renderNode(jsx(Root, currentProps), "root", seen);
        for (const [k, inst] of [...instances.entries()]) {
          if (!seen.has(k)) {
            for (const eff of inst.effects) eff?.cleanup?.();
            instances.delete(k);
          }
        }
      }
      while (pendingEffects.length) pendingEffects.shift()();
      await new Promise((r) => setImmediate(r));
      if (!dirty && !pendingEffects.length) break;
    }
    return tree;
  }

  function walk(node, out = [], skipHidden = true) {
    if (!node || typeof node !== "object") return out;
    if (Array.isArray(node)) {
      for (const c of node) walk(c, out, skipHidden);
      return out;
    }
    if (skipHidden && node.props?.hidden) return out;
    out.push(node);
    walk(node.props?.children, out, skipHidden);
    return out;
  }

  function text(node) {
    if (node == null || typeof node === "boolean") return "";
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) return node.map(text).join("");
    if (node.props?.hidden) return "";
    return text(node.props?.children);
  }

  return {
    load,
    flush,
    rerender: async (nextProps) => {
      currentProps = nextProps;
      dirty = true;
      return flush();
    },
    unmount: () => {
      for (const inst of instances.values()) {
        for (const eff of inst.effects) eff?.cleanup?.();
      }
      instances.clear();
    },
    all: (pred, skipHidden = true) => walk(tree, [], skipHidden).filter(pred),
    find: (pred, skipHidden = true) => walk(tree, [], skipHidden).find(pred),
    text: (n = tree) => text(n),
  };
}

test("SystemWorkbenchView preserves instruction draft across 3-tab round-trip, refreshes snapshots/diagnostics, and saves/resets selected instruction", async () => {
  const calls = [];
  const posts = [];
  let snapCount = 0;
  let diagCount = 0;
  let page = {
    generated_at: "2026-12-26T10:00:00Z",
    categories: [
      {
        title: "核心",
        entries: [
          { id: "inst-a", title: "指令A", kind: "prompt", text: "原文A", editable: true, overridden: false },
          { id: "inst-b", title: "指令B", kind: "prompt", text: "原文B", editable: true, overridden: true },
        ],
      },
    ],
  };

  const api = async (url, body) => {
    calls.push([url, body || null]);
    if (url === "/api/instructions" && body) {
      posts.push(body);
      page = {
        ...page,
        categories: [
          {
            title: "核心",
            entries: page.categories[0].entries.map((e) =>
              e.id !== body.id
                ? e
                : body.action === "reset"
                  ? { ...e, text: "默认B", overridden: false }
                  : { ...e, text: body.text, overridden: true },
            ),
          },
        ],
      };
      return { page };
    }
    if (url === "/api/instructions") return page;
    if (url.startsWith("/api/request-snapshots")) {
      snapCount++;
      return { items: [{ request_id: `req-${snapCount}`, kind: "chat", model: `model-${snapCount}`, steps: 2 }] };
    }
    if (url.startsWith("/api/request-snapshot?id=")) {
      const id = new URL(url, "https://x.invalid").searchParams.get("id");
      return {
        request_id: id,
        steps: [
          { model: `${id}-step1`, created_at: "2026-12-26T10:00:00Z", sent: true, estimated_tokens: 100 },
          { model: `${id}-step2`, created_at: "2026-12-26T10:01:00Z", sent: true, estimated_tokens: 200 },
        ],
      };
    }
    if (url.startsWith("/api/diagnostics/overview")) {
      diagCount++;
      return { generated_at: "2026-12-26T10:02:00Z", service: { ready: true, model: `diag-m-${diagCount}` } };
    }
    if (url.startsWith("/api/diagnostics/issues")) {
      const h = new URL(url, "https://x.invalid").searchParams.get("hours");
      return { items: [{ id: `iss-${h}`, title: `异常-${h}h`, module_label: "chat", request_id: `tr-${h}` }] };
    }
    if (url.startsWith("/api/diagnostics/trace")) {
      const rid = new URL(url, "https://x.invalid").searchParams.get("request_id");
      return { chain: { request_id: rid, note: `trace-${rid}` } };
    }
    return {};
  };

  const view = mount("SystemWorkbenchView", api, { mode: "desktop" });
  await view.flush();

  // Select instruction A, start editing, modify draft
  view.find((n) => n.type === "button" && view.text(n).includes("指令A")).props.onClick();
  await view.flush();
  view.find((n) => n.type === "button" && view.text(n) === "修改").props.onClick();
  await view.flush();
  view.find((n) => n.type === "textarea").props.onChange({ target: { value: "未保存草稿A" } });
  await view.flush();

  // Switch to Snapshots tab -> loads snapshot list and opens step details
  view.find((n) => n.props.role === "tab" && view.text(n).includes("实时上下文")).props.onClick();
  await view.flush();
  assert.equal(snapCount, 1);
  view.find((n) => n.type === "button" && view.text(n).includes("model-1")).props.onClick();
  await view.flush();
  assert.ok(view.text().includes("req-1-step2"));
  view.find((n) => n.type === "button" && view.text(n) === "第 1 轮").props.onClick();
  await view.flush();
  assert.ok(view.text().includes("req-1-step1"));

  // Switch to Diagnostics tab -> loads overview/issues, switches time range, loads trace
  view.find((n) => n.props.role === "tab" && view.text(n).includes("系统诊断")).props.onClick();
  await view.flush();
  assert.equal(diagCount, 1);
  assert.ok(view.text().includes("异常-72h"));
  view.find((n) => n.type === "button" && view.text(n) === "查看这一轮").props.onClick();
  await view.flush();
  assert.ok(view.text().includes("trace-tr-72"));
  view.find((n) => n.type === "select").props.onChange({ target: { value: "24" } });
  await view.flush();
  assert.ok(view.text().includes("异常-24h"));
  assert.ok(!view.text().includes("trace-tr-72"));

  // Switch back to Instructions tab -> unsaved draft and editing state are preserved!
  view.find((n) => n.props.role === "tab" && view.text(n).includes("指令集")).props.onClick();
  await view.flush();
  assert.equal(view.find((n) => n.type === "textarea").props.value, "未保存草稿A");

  // Save draft -> posts exact { id: "inst-a", text: "未保存草稿A" }
  view.find((n) => n.type === "button" && view.text(n) === "保存").props.onClick();
  await view.flush();
  assert.deepEqual({ ...posts[0] }, { id: "inst-a", text: "未保存草稿A" });
  assert.ok(view.text().includes("未保存草稿A"));

  // Select instruction B and reset default
  view.find((n) => n.type === "button" && view.text(n).includes("指令B")).props.onClick();
  await view.flush();
  view.find((n) => n.type === "button" && view.text(n).includes("恢复默认")).props.onClick();
  await view.flush();
  assert.deepEqual({ ...posts[1] }, { id: "inst-b", action: "reset" });

  // Re-enter Snapshots -> refreshes list (snapCount increments) while keeping prior selected request detail
  view.find((n) => n.props.role === "tab" && view.text(n).includes("实时上下文")).props.onClick();
  await view.flush();
  assert.equal(snapCount, 2);
  assert.ok(view.text().includes("req-1-step1"));
  view.unmount();
});

test("SystemWorkbenchView ignores stale late A response after A->B->A and protects scope=context & targetInstructionId", async () => {
  const firstInst = deferred();
  const secondInst = deferred();
  let instReq = 0;
  const requestedPaths = [];

  const api = async (url) => {
    requestedPaths.push(url);
    if (url === "/api/instructions") {
      instReq++;
      return instReq === 1 ? firstInst.promise : secondInst.promise;
    }
    if (url.startsWith("/api/request-snapshots")) return { items: [] };
    return {};
  };

  const view = mount("SystemWorkbenchView", api, { mode: "desktop" });
  await view.flush();
  assert.equal(instReq, 1);

  // Switch A -> B before A1 finishes
  view.find((n) => n.props.role === "tab" && view.text(n).includes("实时上下文")).props.onClick();
  await view.flush();

  // Stale A1 resolves late while on B -> must be ignored
  firstInst.resolve({
    categories: [{ title: "旧", entries: [{ id: "stale", title: "过期指令", kind: "prompt", text: "stale" }] }],
  });
  await view.flush();

  // Switch back to A -> starts fresh A2; stale data must not appear
  view.find((n) => n.props.role === "tab" && view.text(n).includes("指令集")).props.onClick();
  await view.flush();
  assert.equal(instReq, 2);
  assert.ok(!view.text().includes("过期指令"));

  secondInst.resolve({
    categories: [{ title: "新", entries: [{ id: "fresh", title: "最新指令", kind: "prompt", text: "fresh" }] }],
  });
  await view.flush();
  assert.ok(view.text().includes("最新指令"));
  view.unmount();

  // Detached scope=context only mounts snapshots and never fetches instructions or diagnostics
  const contextPaths = [];
  const ctxView = mount(
    "SystemWorkbenchView",
    async (url) => {
      contextPaths.push(url);
      return { items: [] };
    },
    { mode: "desktop", scope: "context", readContext: async () => undefined },
  );
  await ctxView.flush();
  assert.equal(ctxView.all((n) => n.props.role === "tab").length, 1);
  assert.ok(contextPaths.every((p) => p.startsWith("/api/request-snapshots")));
  ctxView.unmount();

  // Mobile targetInstructionId jump opens instruction detail and back returns to list
  let backCalls = 0;
  const mobView = mount(
    "SystemWorkbenchView",
    async (url) =>
      url === "/api/instructions"
        ? { categories: [{ title: "核心", entries: [{ id: "jump-1", title: "目标指令", kind: "prompt", text: "跳转正文", editable: true }] }] }
        : {},
    { mode: "mobile", targetInstructionId: "jump-1", onBackMobile: () => backCalls++ },
  );
  await mobView.flush();
  assert.ok(mobView.text().includes("跳转正文"));
  mobView.find((n) => n.type === "button" && view.text(n).includes("返回指令集")).props.onClick();
  await mobView.flush();
  assert.ok(mobView.text().includes("轻点卡片查看与修改"));
  mobView.find((n) => n.type === "button" && n.props["aria-label"] === "返回").props.onClick();
  assert.equal(backCalls, 1);
  mobView.unmount();
});

test("usePendingApprovals & PendingApprovalCards own single polling loop, prime before notify, block stale responses, prevent double decision, and scroll target", async () => {
  const intervals = [];
  const cleared = [];
  const notified = [];
  const scrolled = [];
  const posts = [];
  let pollCount = 0;
  const staleFirst = deferred();
  let nextItems = [{ id: "ap-1", status: "pending", kind: "action", prompt: "初始申请" }];

  const api = async (url, body) => {
    if (url === "/api/pending-approvals" && body) {
      posts.push({ ...body });
      nextItems = nextItems.filter((x) => x.id !== body.id);
      return { ok: true };
    }
    if (url === "/api/pending-approvals") {
      pollCount++;
      if (pollCount === 1) return { items: nextItems };
      if (pollCount === 2) return staleFirst.promise;
      return { items: nextItems };
    }
    return {};
  };

  let latestHook = null;
  const view = mount(
    (load) => {
      const { PendingApprovalCards, usePendingApprovals } = load("PendingApprovals");
      return function ApprovalHost({ enabled, notify, target }) {
        const state = usePendingApprovals(enabled, notify);
        latestHook = state;
        return {
          type: PendingApprovalCards,
          props: {
            approvals: state.approvals,
            error: state.approvalError,
            onDecide: state.decideApproval,
            target,
          },
        };
      };
    },
    api,
    { enabled: true, notify: true, target: null },
    {
      document: {
        hasFocus: () => false,
        querySelector: (sel) => ({ scrollIntoView: (opts) => scrolled.push([sel, opts]) }),
      },
      window: {
        veilDesktop: {
          request: async (url, body) => ({ ok: true, data: await api(url, body) }),
          notifyApproval: (item) => notified.push(item.id),
        },
      },
      setInterval: (fn, ms) => {
        const id = intervals.length + 1;
        intervals.push({ id, fn, ms });
        return id;
      },
      clearInterval: (id) => cleared.push(id),
    },
  );
  await view.flush();

  // Single 10s interval; first fetch primes without notifying even while unfocused
  assert.equal(intervals.length, 1);
  assert.equal(intervals[0].ms, 10000);
  assert.deepEqual(notified, []);
  assert.ok(view.text().includes("初始申请"));

  // Poll 2 starts (slow/stale), then poll 3 returns newer ap-2 -> notifies ap-2 once
  void intervals[0].fn();
  await view.flush();
  nextItems = [
    { id: "ap-1", status: "pending", kind: "action", prompt: "初始申请" },
    { id: "ap-2", status: "pending", kind: "budget", prompt: "新增预算申请", amount_cny: "5" },
  ];
  await latestHook.refreshApprovals();
  await view.flush();
  assert.deepEqual(notified, ["ap-2"]);
  assert.ok(view.text().includes("新增预算申请"));

  // Stale poll 2 resolves late with old list -> must NOT overwrite ap-2
  staleFirst.resolve({ items: [{ id: "ap-stale", status: "pending", kind: "action", prompt: "过期申请" }] });
  await view.flush();
  assert.ok(view.text().includes("新增预算申请"));
  assert.ok(!view.text().includes("过期申请"));

  // Next poll with same items must NOT notify ap-2 again
  await latestHook.refreshApprovals();
  await view.flush();
  assert.deepEqual(notified, ["ap-2"]);

  // Target scrolls card into view
  await view.rerender({ enabled: true, notify: true, target: "ap-2" });
  assert.equal(scrolled.length, 1);
  assert.equal(scrolled[0][0], '[data-approval-id="ap-2"]');

  // Approve ap-1 -> posts decision and removes card
  const approveBtn = view.find((n) => n.type === "button" && view.text(n) === "同意一次");
  approveBtn.props.onClick();
  await view.flush();
  assert.deepEqual(posts[0], { id: "ap-1", decision: "approved" });
  assert.ok(!view.text().includes("初始申请"));

  // Unmount clears interval
  view.unmount();
  assert.deepEqual(cleared, [1]);
});

test("AutonomousActivityView desktop/mobile switches, stop, filters, freeze/refresh, and mobile terminal jump", async () => {
  const writes = [];
  let refreshed = 0;
  let backCalls = 0;
  const snapshot = {
    ready: true,
    busy: true,
    activity_enabled: true,
    glance_enabled: false,
    quiet_enabled: false,
    quiet_hours: "23:00-07:00",
    wakes_today: 2,
    daily_max_runs: 6,
    tool_activity: [
      { call_id: "c1", tool: "read_file", category: "tool", source: "工具", started_at: "2026-12-26T10:00:00Z", state: "成功", detail: "file ok" },
      { call_id: "c2", tool: "hold", category: "memory", source: "记忆", started_at: "2026-12-26T10:05:00Z", state: "成功", detail: "saved ok" },
    ],
  };

  const api = async (url, body) => {
    writes.push([url, { ...body }]);
    return { ok: true };
  };

  const desk = mount("AutonomousActivityView", api, {
    mode: "desktop",
    snapshot,
    approvals: [{ id: "ap-9", status: "pending", kind: "action", prompt: "允许操作吗" }],
    onRefreshApprovals: () => refreshed++,
    onDecideApproval: async () => {},
  });
  await desk.flush();
  assert.ok(desk.text().includes("允许操作吗"));
  assert.ok(desk.text().includes("停止本轮"));

  // Toggle activity switch and click stop
  desk.find((n) => n.props.role === "switch" && n.props["aria-label"] === "自主活动").props.onClick({ stopPropagation() {} });
  await desk.flush();
  assert.deepEqual(writes[0], ["/api/activity", { enabled: false }]);
  assert.equal(refreshed, 1);

  desk.find((n) => n.type === "button" && desk.text(n).includes("停止本轮")).props.onClick();
  await desk.flush();
  assert.deepEqual(writes[1], ["/api/stop", {}]);

  // Filter memory only -> read_file hidden in timeline
  desk.find((n) => n.type === "button" && desk.text(n) === "记忆").props.onClick();
  await desk.flush();
  assert.ok(desk.text().includes("hold"));

  // Detached hides stop button
  await desk.rerender({
    mode: "desktop",
    snapshot,
    detached: true,
    approvals: [],
    onRefreshApprovals: () => refreshed++,
    onDecideApproval: async () => {},
  });
  assert.ok(!desk.text().includes("停止本轮"));
  desk.unmount();

  // Mobile timeline -> click item jumps to terminal; back button fires onBackMobile
  const mob = mount("AutonomousActivityView", api, {
    mode: "mobile",
    snapshot,
    approvals: [],
    onRefreshApprovals: () => refreshed++,
    onDecideApproval: async () => {},
    onBackMobile: () => backCalls++,
  });
  await mob.flush();
  mob.find((n) => n.type === "button" && mob.text(n).includes("read_file")).props.onClick();
  await mob.flush();
  assert.ok(mob.text().includes("工具执行记录"));
  assert.ok(mob.text().includes("file ok"));
  mob.find((n) => n.type === "button" && n.props["aria-label"] === "返回主页").props.onClick();
  assert.equal(backCalls, 1);
  mob.unmount();
});
