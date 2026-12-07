const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { JSDOM } = require("jsdom");
const React = require("react");
const { act } = React;
const ts = require("typescript");

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const dom = new JSDOM("<!doctype html><html><body></body></html>", { url: "http://localhost" });
globalThis.window = dom.window;
globalThis.document = dom.window.document;
test.after(() => dom.window.close());

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function job(id) {
  return {
    id, status: "queued", prompt_original: `Prompt ${id}`,
    mode: "photoreal", aspect_ratio: "1:1", seed: 1,
    progress_percent: 0, progress_stage: "queued",
    created_at: "2026-01-01T00:00:00Z",
  };
}

// Exercise the actual component's hooks, events and DOM. Only routing and the
// network boundary are replaced; no provider, API server or model is used.
function loadComponent(fetchImageJobs) {
  const source = fs.readFileSync(path.join(__dirname, "../components/history-list.tsx"), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const module = { exports: {} };
  const mockedRequire = (name) => {
    if (name === "next/link") return { default: ({ children, ...props }) => React.createElement("a", props, children) };
    if (name === "@image-platform/shared") return { isTerminalStatus: (status) => status === "succeeded" || status === "failed" };
    if (name === "@/lib/api") return { fetchImageJobs, imageResultUrl: (id) => `/result/${id}` };
    return require(name);
  };
  new Function("require", "module", "exports", compiled)(mockedRequire, module, module.exports);
  return module.exports.HistoryList;
}

async function mount(t, { strict = false } = {}) {
  const requests = [];
  const Component = loadComponent((cursor) => {
    const request = { cursor, ...deferred() };
    requests.push(request);
    return request.promise;
  });
  const { createRoot } = require("react-dom/client");
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  t.after(async () => { await act(async () => root.unmount()); container.remove(); });
  await act(async () => {
    const element = React.createElement(Component);
    root.render(strict ? React.createElement(React.StrictMode, null, element) : element);
  });
  const button = (label) => [...container.querySelectorAll("button")].find((element) => element.textContent === label);
  const click = async (label, count = 1) => act(async () => {
    const target = button(label);
    assert.ok(target, `Missing ${label} button`);
    for (let index = 0; index < count; index++) target.click();
  });
  const resolve = async (request, items, next_cursor = null) => act(async () => request.resolve({ items, next_cursor }));
  const reject = async (request, error) => act(async () => request.reject(error));
  const cards = () => [...container.querySelectorAll(".job-card")].map((element) => element.getAttribute("href"));
  return { container, requests, button, click, resolve, reject, cards };
}

test("shows an empty history only after a successful empty response", async (t) => {
  const view = await mount(t);
  assert.match(view.container.textContent, /Loading history/);
  assert.doesNotMatch(view.container.textContent, /No generation jobs yet/);
  await view.resolve(view.requests[0], []);
  assert.match(view.container.textContent, /No generation jobs yet/);
  assert.equal(Boolean(view.container.querySelector(".error")), false);
  assert.equal(Boolean(view.button("Retry")), false);
});

for (const failure of [new Error("History is temporarily unavailable"), new Error(""), "offline"]) {
  const failureKind = failure instanceof Error ? (failure.message ? "Error" : "empty Error") : "non-Error";
  test(`recovers an initial ${failureKind} failure without claiming history is empty`, async (t) => {
    const view = await mount(t);
    await view.reject(view.requests[0], failure);
    assert.doesNotMatch(view.container.textContent, /No generation jobs yet/);
    assert.match(view.container.querySelector('[role="alert"]').textContent,
      failure instanceof Error && failure.message ? /History is temporarily unavailable/ : /Unable to load jobs/);
    await view.click("Retry");
    assert.equal(view.requests.length, 2);
    assert.equal(view.requests[1].cursor, undefined);
    assert.equal(view.button("Retry").disabled, true);
    await view.resolve(view.requests[1], [job("first")]);
    assert.deepEqual(view.cards(), ["/images/first"]);
    assert.equal(Boolean(view.container.querySelector(".error")), false);
    assert.doesNotMatch(view.container.textContent, /No generation jobs yet/);
  });
}

test("retries the failed pagination cursor and preserves earlier cards", async (t) => {
  const view = await mount(t);
  await view.resolve(view.requests[0], [job("first")], "page-two");
  await view.click("Load more");
  assert.equal(view.requests[1].cursor, "page-two");
  await view.reject(view.requests[1], new Error("Page unavailable"));
  assert.deepEqual(view.cards(), ["/images/first"]);
  assert.equal(Boolean(view.button("Load more")), false);
  await view.click("Retry");
  assert.equal(view.requests[2].cursor, "page-two");
  assert.deepEqual(view.cards(), ["/images/first"]);
  await view.resolve(view.requests[2], [job("second")]);
  assert.deepEqual(view.cards(), ["/images/first", "/images/second"]);
  assert.equal(Boolean(view.container.querySelector(".error")), false);
});

test("repeated retry clicks share one pending history request", async (t) => {
  const view = await mount(t);
  await view.reject(view.requests[0], new Error("Unavailable"));
  await view.click("Retry", 2);
  assert.equal(view.requests.length, 2);
  await view.click("Retry");
  assert.equal(view.requests.length, 2);
  await view.resolve(view.requests[1], []);
  assert.match(view.container.textContent, /No generation jobs yet/);
});

test("StrictMode effect replay shares the initial history load", async (t) => {
  const view = await mount(t, { strict: true });
  assert.equal(view.requests.length, 1);
  await view.reject(view.requests[0], new Error("Unavailable"));
  await view.click("Retry");
  await view.resolve(view.requests[1], [job("first")], "next");
  await view.click("Load more");
  await view.resolve(view.requests[2], []);
  assert.deepEqual(view.cards(), ["/images/first"]);
  assert.equal(Boolean(view.button("Load more")), false);
});
