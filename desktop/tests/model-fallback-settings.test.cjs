"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { existsSync, readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { transformSync } = require("esbuild");
const liveChatCode = transformSync(readFileSync(path.join(__dirname, "../ui/src/liveChat.ts"), "utf8"), {
  loader: "ts", format: "cjs", target: "es2022",
}).code;

// Execute the real component with deterministic hook/API test doubles. This covers
// handler payloads and rendered element state, not React/browser layout or focus.
function fixture(name, api, props = {}, globals = {}) {
  const window = Object.assign(new EventTarget(), { confirm: () => true }, globals.window);
  const values = [],
    effects = [];
  let cursor = 0,
    dirty = true,
    pending = [],
    tree;
  const hooks = {
    useState(initial) {
      const i = cursor++;
      if (!(i in values))
        values[i] = typeof initial === "function" ? initial() : initial;
      return [
        values[i],
        (next) => {
          const value = typeof next === "function" ? next(values[i]) : next;
          if (!Object.is(value, values[i])) {
            values[i] = value;
            dirty = true;
          }
        },
      ];
    },
    useRef(initial) {
      const i = cursor++;
      return values[i] ?? (values[i] = { current: initial });
    },
    useEffect(fn, deps) {
      const i = cursor++;
      const previous = effects[i];
      if (
        !previous ||
        !deps ||
        deps.some((v, j) => !Object.is(v, previous.deps[j]))
      ) {
        effects[i] = { deps, cleanup: previous?.cleanup };
        pending.push(() => {
          previous?.cleanup?.();
          effects[i].cleanup = fn();
        });
      }
    },
  };
  hooks.useLayoutEffect = hooks.useEffect;
  const jsx = (type, props) =>
    typeof type === "function" ? type(props || {}) : { type, props: props || {} };
  const liveModule = { exports: {} };
  vm.runInNewContext(liveChatCode, {
    module: liveModule, exports: liveModule.exports, URLSearchParams, Error,
    window: { veilDesktop: { request: async (url, body) => ({ ok: true, data: await api(url, body) }) } },
  });
  const liveChat = { ...liveModule.exports, api, copyText: globals.copyText || (async () => {}) };
  function load(moduleName) {
    const exports = {},
      module = { exports };
    const source = readFileSync(
      [".tsx", ".ts"].map(ext => path.join(__dirname, "../ui/src/components", moduleName + ext)).find(existsSync),
      "utf8",
    );
    const code = transformSync(source, {
      loader: "tsx",
      format: "cjs",
      target: "es2022",
      jsx: "automatic",
    }).code;
    vm.runInNewContext(code, {
      exports,
      module,
      require: (id) =>
        id === "react"
          ? hooks
          : id === "react/jsx-runtime"
            ? { jsx, jsxs: jsx, Fragment: "fragment" }
            : id === "../liveChat"
              ? liveChat
              : id === "../modelCatalog"
                ? load(id)
              : id === "lucide-react"
                ? new Proxy({}, { get: (_, id) => String(id) })
                : id === "react-easy-crop"
                  ? { default: "cropper" }
                  : id === "react-easy-crop/react-easy-crop.css"
                    ? {}
                    : [
                          "./MemoryCognitionPanel",
                          "./MemoryGrowthPanel",
                          "./MemoryEventsPanel",
                        ].includes(id)
                      ? { [id.slice(2)]: id.slice(2) }
                      : /^\.\/[A-Za-z]+$/.test(id) &&
                          [".tsx", ".ts"].some(ext => existsSync(path.join(__dirname, "../ui/src/components", id.slice(2) + ext)))
                        ? load(id.slice(2))
                        : assert.fail("unexpected import " + id),
      Event,
      URLSearchParams,
      Error,
      DOMException,
      console,
      setTimeout,
      clearTimeout,
      ...globals,
      window,
    });
    return module.exports;
  }
  const component = load(name)[name];
  if ("tab" in props) props.setTab = (tab) => {
    props.tab = tab;
    dirty = true;
  };
  async function settle() {
    for (let i = 0; i < 30; i++) {
      if (dirty) {
        dirty = false;
        cursor = 0;
        tree = component(props);
        const run = pending;
        pending = [];
        run.forEach((fn) => fn());
      }
      await new Promise((r) => setImmediate(r));
      if (!dirty && !pending.length) return;
    }
    throw Error("fixture did not settle");
  }
  function walk(node) {
    return Array.isArray(node)
      ? node.flatMap(walk)
      : node && typeof node === "object" && node.props
        ? [node, ...walk(node.props.children)]
        : [];
  }
  const all = (node = tree) => walk(node);
  function text(node) {
    return Array.isArray(node)
      ? node.map(text).join("")
      : node && typeof node === "object"
        ? text(node.props?.children)
        : typeof node === "string" || typeof node === "number"
          ? String(node)
          : "";
  }
  function find(pred) {
    const n = all().find(pred);
    assert.ok(n, "element not found");
    return n;
  }
  const button = (label) =>
    find((n) => n.type === "button" && text(n).trim() === label);
  async function act(node, event = "onClick", data = {}) {
    assert.equal(typeof node.props[event], "function");
    await node.props[event](data);
    await settle();
  }
  return {
    settle,
    navigate: () => window.dispatchEvent(new Event("veil:before-navigate", { cancelable: true })),
    all,
    text,
    find,
    button,
    act,
    get tree() {
      return tree;
    },
  };
}
module.exports = { fixture };
if (require.main === module) {
  const base = () => ({
    use: { peter: "a", autonomy: "b" },
    endpoints: [
      {
        id: "relay",
        name: "Fixture Relay",
        base_url: "https://relay.invalid/v1",
        key_set: true,
      },
    ],
    models: ["a", "b", "no-key"].map((id) => ({
      id,
      model: id,
      label: id,
      endpoint: "relay",
      endpoint_name: "Fixture Relay",
      key_set: id !== "no-key",
      builtin: false,
    })),
    authorized_models: ["b"],
    request_options: {
      autonomy: {
        temperature: 0.8,
        top_p: 0.7,
        max_tokens: 42,
        reasoning_effort: "high",
      },
    },
    presets: { 发散: { temperature: 1.1 } },
  });
  async function setup(mode = "desktop", override) {
    let view = base();
    const sent = [];
    const f = fixture(
      "UnifiedSettingsView",
      async (p, b) => {
        if (p.startsWith("/api/events")) return { models: view };
        sent.push([p, JSON.parse(JSON.stringify(b))]);
        if (override) {
          const result = override(p, b, view, sent);
          if (result) view = result;
          else return { models: view };
          return { models: view };
        }
        if (b.fallback)
          view = {
            ...view,
            authorized_models: b.fallback.enabled
              ? [...view.authorized_models, b.fallback.id]
              : view.authorized_models.filter((id) => id !== b.fallback.id),
          };
        else if (p === "/api/models/use")
          view = { ...view, use: { ...view.use, [b.role]: b.model } };
        else if (b.role_options) {
          const {role, values} = b.role_options;
          view = {...view, request_options: {...view.request_options, [role]: values}};
        } else view = { ...view, ...b };
        return { models: view };
      },
      { mode },
    );
    await f.settle();
    return { f, sent };
  }
  const change = (f, n, value) => f.act(n, "onChange", { target: { value } });
  test("switching an existing model to subscription removes all old prices", async () => {
    const view = base();
    const prices = { cny_per_call: "1", input_cny_per_million: "2", cached_input_cny_per_million: "1", output_cny_per_million: "3" };
    Object.assign(view.models[0], prices, { billing: "tokens", provider_output_tokens: 8192 });
    let saved;
    const f = fixture("UnifiedSettingsView", async (path, body) => {
      if (body) saved = body.models[0];
      return { models: view };
    });
    await f.settle();
    await f.act(f.find(n => n.props["aria-label"] === "编辑模型"));
    await change(f, f.find(n => n.type === "select" && n.props.value === "tokens"), "subscription");
    await f.act(f.find(n => n.type === "form"), "onSubmit", { preventDefault() {} });
    assert.equal(saved.billing, "subscription");
    assert.equal(saved.provider_output_tokens, 8192);
    for (const key of Object.keys(prices)) assert.ok(!(key in saved));
  });
  test("Dream selection and effort are independent until following chat again", async () => {
    const { f, sent } = await setup();
    await f.act(f.button("场景分配"));
    const route = () => f.find(n => n.props["aria-label"] === "Dream 认知整理");
    assert.equal(route().props.value, "follow-chat");
    await change(f, route(), "b");
    await change(f, f.find(n => n.props["aria-label"] === "Dream 推理强度"), "high");
    assert.deepEqual(sent.at(-1)[1].role_options, {role: "dream", model: "b", previous: {}, values: {reasoning_effort: "high"}});
    await change(f, route(), "follow-chat");
    assert.equal(route().props.value, "follow-chat");
  });
  test("backup list preserves order and excludes missing keys; saves only one backup action", async () => {
    const { f, sent } = await setup();
    await f.act(f.button("场景分配"));
    const select = f.find((n) => n.props["aria-label"] === "添加备用模型");
    assert.deepEqual(
      f
        .all(select)
        .filter((x) => x.type === "option")
        .map((x) => x.props.value),
      ["", "a"],
    );
    await change(f, select, "a");
    assert.deepEqual(sent, [
      ["/api/models", { fallback: { id: "a", enabled: true } }],
    ]);
    assert.equal(
      f.all().filter((n) => n.type === "button" && f.text(n) === "移除").length,
      2,
    );
  });
  test("mobile provider catalog, preset application, and request parameter reset are wired", async () => {
    const { f, sent } = await setup("mobile");
    assert.ok(f.text(f.tree).includes("Fixture Relay"));
    await f.act(f.button("场景分配"));
    await f.act(f.button("发散"));
    assert.deepEqual(sent[0], [
      "/api/models",
      {role_options: {role:"peter", model:"a", previous:{}, values:{temperature:1.1}}},
    ]);
    await f.act(f.button("恢复默认参数"));
    assert.deepEqual(sent.at(-1)[1], {
      role_options: {role:"peter", model:"a", previous:{temperature:1.1}, values:{}},
    });
    await f.act(f.find((n) => n.props["aria-label"] === "删除预设 发散"));
    assert.deepEqual(sent.at(-1)[1], { presets: {} });
  });
  test("subscription chat offers Dream without the retired calendar worker", async () => {
    const { f } = await setup("desktop", (_, __, view) => ({
      ...view,
      use: { ...view.use, peter: "b", background: "a" },
      models: view.models.map((m) => m.id === "b" ? { ...m, protocol: "chatgpt_plan", billing: "subscription" } : m),
    }));
    await f.act(f.button("场景分配"));
    assert.match(f.text(f.tree), /Dream 认知整理/);
    assert.doesNotMatch(f.text(f.tree), /日历自动记事|记忆后台/);
  });
  test("conflict replaces stale model catalog before another write", async () => {
    const { f, sent } = await setup("desktop", (p, b, view, requests) => {
      if (requests.length === 1)
        throw Object.assign(Error("conflict"), {
          status: 409,
          data: { models: { ...view, use: { ...view.use, peter: "b" } } },
        });
      return { ...view, ...b };
    });
    await f.act(f.button("场景分配"));
    await change(
      f,
      f.find((n) => n.type === "select" && n.props.value === "a"),
      "no-key",
    );
    assert.ok(f.text(f.tree).includes("conflict"));
    assert.equal(
      f.all().filter((n) => n.type === "select" && n.props.value === "b")
        .length,
      2,
    );
    assert.equal(sent.length, 1);
  });
  test("advanced model numeric zero is preserved through actual request options save", async () => {
    const { f, sent } = await setup("mobile");
    await f.act(f.button("场景分配"));
    const input = f.find((n) => n.props["aria-label"] === "请求参数 JSON");
    await change(
      f,
      input,
      JSON.stringify({
        temperature: 0,
        top_p: 0.7,
        max_tokens: 42,
        reasoning_effort: "high",
      }),
    );
    await f.act(f.button("保存参数"));
    assert.deepEqual(sent[0][1].role_options.values, {
      temperature: 0,
      top_p: 0.7,
      max_tokens: 42,
      reasoning_effort: "high",
    });
    await f.act(f.button("恢复默认参数"));
    assert.deepEqual(sent[1][1].role_options.values, {});
  });
  test("config overview loads only on demand; displays configured/effective timing and redacts sensitive values", async () => {
    const reads = [];
    let restart = true,
      valid = true;
    const f = fixture(
      "UnifiedSettingsView",
      async (route, body) => {
        if (route.startsWith("/api/events")) return { models: base() };
        assert.equal(route, "/api/config/overview");
        assert.equal(body, undefined);
        reads.push(route);
        return {
          schema_version: valid ? 1 : 0,
          entries: [
            {
              key: "fixture",
              label: "Fixture restart setting",
              configured: { status: "known", value: 5, source: "saved" },
              effective: {
                status: "known",
                value: restart ? 3 : 5,
                source: "startup",
              },
              apply_mode: "restart",
              pending_restart: restart,
              readiness: "missing",
            },
            {
              key: "private",
              label: "Fixture redacted value",
              configured: { status: "redacted", value: "fixture-hidden" },
              effective: {
                status: "known",
                value: "fixture-hidden",
                source: "runtime",
              },
              sensitive: true,
              apply_mode: "unknown",
            },
          ],
        };
      },
      { mode: "desktop" },
    );
    await f.settle();
    await f.act(f.button("外观与偏好"));
    assert.equal(reads.length, 0);
    await f.act(f.button("读取配置"));
    assert.equal(reads.length, 1);
    let content = f.text(f.tree);
    assert.ok(content.includes("配置：5（用户选择）"));
    assert.ok(content.includes("实际生效：3（启动时）"));
    assert.ok(content.includes("待重启"));
    assert.ok(content.includes("生效时机：重启"));
    assert.ok(content.includes("缺少凭据"));
    assert.ok(content.includes("不显示"));
    assert.ok(!content.includes("fixture-hidden"));
    restart = false;
    await f.act(f.button("刷新配置"));
    assert.equal(reads.length, 2);
    assert.ok(!f.text(f.tree).includes("待重启"));
    assert.ok(f.text(f.tree).includes("实际生效：5（启动时）"));
    valid = false;
    await f.act(f.button("刷新配置"));
    assert.ok(f.text(f.tree).includes("配置总览格式不受支持"));
    assert.ok(!f.text(f.tree).includes("Fixture restart setting"));
  });
  test("switching settings tabs preserves unsaved drafts and avoids duplicate API requests", async () => {
    const reads = [];
    const f = fixture(
      "UnifiedSettingsView",
      async (route) => {
        reads.push(route);
        if (route.startsWith("/api/events")) return { models: base() };
        throw Error("unexpected request " + route);
      },
      { mode: "desktop" },
    );
    await f.settle();
    assert.equal(reads.length, 1);

    await f.act(f.find((n) => n.props["aria-label"] === "添加中转站"));
    const nameInput = f.find((n) => n.type === "input" && n.props.required && n.props.value === "");
    await change(f, nameInput, "Unsaved Relay Draft");

    await f.act(f.button("场景分配"));
    const jsonInput = f.find((n) => n.props["aria-label"] === "请求参数 JSON");
    await change(f, jsonInput, '{"temperature": 0.42}');
    const presetInput = f.find((n) => n.props["aria-label"] === "预设名称");
    await change(f, presetInput, "draft-preset");

    await f.act(f.button("外观与偏好"));
    await f.act(f.button("场景分配"));
    assert.equal(f.find((n) => n.props["aria-label"] === "请求参数 JSON").props.value, '{"temperature": 0.42}');
    assert.equal(f.find((n) => n.props["aria-label"] === "预设名称").props.value, "draft-preset");

    await f.act(f.button("模型与中转站"));
    assert.ok(f.all().some((n) => n.type === "input" && n.props.value === "Unsaved Relay Draft"));
    assert.equal(reads.length, 1);
  });
  test("role switching saves the selected model once and blocks refresh until confirmed", async () => {
    const view = base();
    let finish;
    const sent = [];
    const f = fixture("UnifiedSettingsView", async (path, body) => {
      sent.push([path, body]);
      if (!body) return { models: view };
      return new Promise(resolve => {
        finish = () => resolve({ models: { ...view, use: { ...view.use, autonomy: "follow-chat" } } });
      });
    });
    await f.settle();
    await f.act(f.button("场景分配"));
    const select = f.find(n => n.type === "select" && n.props.value === "b");
    const pending = select.props.onChange({ target: { value: "follow-chat" } });
    await f.settle();
    const refresh = f.find(n => n.props["aria-label"] === "刷新设置");
    assert.equal(refresh.props.disabled, true);
    await f.act(refresh);
    assert.equal(sent.length, 2);
    assert.deepEqual(JSON.parse(JSON.stringify(sent[1])), ["/api/models/use", { role: "autonomy", model: "follow-chat" }]);
    finish();
    await pending;
    await f.settle();
    assert.ok(f.all().some(n => n.type === "select" && n.props.value === "follow-chat"));
    assert.equal(f.find(n => n.props["aria-label"] === "刷新设置").props.disabled, false);
  });
  test("stale /api/models/fetch response is ignored after switching to another endpoint", async () => {
    const view = {
      ...base(),
      endpoints: [
        ...base().endpoints,
        { id: "relay-b", name: "Second Relay", base_url: "https://relay-b.invalid/v1", key_set: true },
      ],
    };
    let resolveFetch;
    const f = fixture(
      "UnifiedSettingsView",
      async (route, body) => {
        if (route.startsWith("/api/events")) return { models: view };
        if (route === "/api/models/fetch") {
          assert.equal(body.endpoint_id, "relay");
          return new Promise((resolve) => {
            resolveFetch = resolve;
          });
        }
        throw Error("unexpected request " + route);
      },
      { mode: "desktop" },
    );
    await f.settle();
    await f.act(f.find((n) => n.props["aria-label"] === "添加模型"));
    const fetchBtn = f.button("获取模型列表");
    const pendingFetch = fetchBtn.props.onClick({});
    await f.settle();
    await f.act(f.find((n) => n.type === "button" && f.text(n).includes("Second Relay")));
    await f.act(f.find((n) => n.props["aria-label"] === "添加模型"));
    resolveFetch({ models: [{ id: "stale-model-from-first-relay" }] });
    await pendingFetch;
    await f.settle();
    assert.equal(f.all().some((n) => n.props["aria-label"] === "选择模型"), false);
    assert.equal(f.text(f.tree).includes("stale-model-from-first-relay"), false);
  });
  // Real model select, profile change and keyboard focus run in react-smoke.cjs;
  // this fixture covers the same model management controls in mobile mode.
}
