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

function imageJob(id, status) {
  return {
    id, status, prompt_original: `Prompt ${id}`, prompt_final: `Prompt ${id}`,
    negative_prompt: "", mode: "photoreal", aspect_ratio: "1:1", seed: 1,
    progress_percent: status === "succeeded" ? 100 : 10,
    progress_stage: status, attempt_count: 1, max_attempts: 3,
    created_at: "2026-01-01T00:00:00Z", heartbeat_at: null, generation_params: {},
  };
}

// Compile the actual client component, replacing only Next routing and the API
// boundary. Hooks, effects, DOM events and cleanup run through React DOM.
function loadComponent(fetchImageJob, retryImageJob, push) {
  const sourcePath = path.join(__dirname, "../components/job-detail-screen.tsx");
  const compiled = ts.transpileModule(fs.readFileSync(sourcePath, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const module = { exports: {} };
  const mockedRequire = (name) => {
    if (name === "next/navigation") return { useRouter: () => ({ push }) };
    if (name === "next/link") return { default: ({ children, ...props }) => React.createElement("a", props, children) };
    if (name === "@image-platform/shared") return { isTerminalStatus: (status) => status === "succeeded" || status === "failed" };
    if (name === "@/lib/api") return { fetchImageJob, retryImageJob, imageResultUrl: (id) => `/result/${id}` };
    return require(name);
  };
  new Function("require", "module", "exports", compiled)(mockedRequire, module, module.exports);
  return module.exports.JobDetailScreen;
}

async function mount(t, { strict = false } = {}) {
  const timers = new Map();
  let timerId = 0;
  window.setTimeout = (callback) => { timers.set(++timerId, { callback, repeat: false }); return timerId; };
  window.setInterval = (callback) => { timers.set(++timerId, { callback, repeat: true }); return timerId; };
  window.clearTimeout = window.clearInterval = (id) => timers.delete(id);
  const requests = [];
  const retries = [];
  const navigations = [];
  const Component = loadComponent((id) => {
    const request = { id, ...deferred() };
    requests.push(request);
    return request.promise;
  }, (id, options) => {
    const request = { id, options, ...deferred() };
    retries.push(request);
    return request.promise;
  }, (url) => navigations.push(url));
  const { createRoot } = require("react-dom/client");
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  let unmounted = false;
  const render = async (jobId = "first") => act(async () => {
    const element = React.createElement(Component, { jobId });
    root.render(strict ? React.createElement(React.StrictMode, null, element) : element);
  });
  const settle = async (request, job) => act(async () => request.resolve(job));
  const reject = async (request, error) => act(async () => request.reject(error));
  const tick = async () => act(async () => {
    for (const [id, timer] of [...timers]) {
      if (!timer.repeat) timers.delete(id);
      timer.callback();
    }
  });
  const refresh = async () => act(async () => {
    [...container.querySelectorAll("button")].find((button) => button.textContent === "Refresh").click();
  });
  const retry = async (strategy) => act(async () => {
    [...container.querySelectorAll("button")].find((button) => button.textContent === `Retry ${strategy} seed`).click();
  });
  const unmount = async () => { if (!unmounted) { await act(async () => root.unmount()); unmounted = true; } };
  t.after(async () => { await unmount(); container.remove(); });
  await render();
  return { container, requests, retries, navigations, timers, render, settle, reject, tick, refresh, retry, unmount };
}

test("polls and repeated manual refreshes share the current request", async (t) => {
  const view = await mount(t);
  await view.settle(view.requests[0], imageJob("first", "running"));
  await view.tick();
  await view.tick();
  await view.refresh();
  await view.refresh();
  assert.equal(view.requests.length, 2);
  await view.settle(view.requests[1], imageJob("first", "succeeded"));
  assert.equal(view.timers.size, 0);
  await view.tick();
  assert.equal(view.requests.length, 2);
  assert.equal(view.container.querySelector("img").getAttribute("src"), "/result/first");
});

for (const outcome of ["resolve", "reject"]) {
  test(`ignores a retired job request that later ${outcome}s`, async (t) => {
    const view = await mount(t);
    const retired = view.requests[0];
    await view.render("second");
    assert.equal(view.requests[1].id, "second");
    await view.settle(view.requests[1], imageJob("second", "succeeded"));
    if (outcome === "resolve") await view.settle(retired, imageJob("first", "running"));
    else await view.reject(retired, new Error("Retired request failed"));
    assert.equal(view.container.querySelector("h1").textContent, "Prompt second");
    assert.equal(view.container.querySelector(".error"), null);
    assert.equal(view.timers.size, 0);
  });
}

test("clears the previous job immediately when the route changes", async (t) => {
  const view = await mount(t);
  await view.settle(view.requests[0], imageJob("first", "succeeded"));
  await view.render("second");
  assert.equal(view.container.querySelector("h1").textContent, "Loading job...");
  assert.equal(view.container.querySelector("img"), null);
});

test("retries an initial read error and clears it after recovery", async (t) => {
  const view = await mount(t);
  await view.reject(view.requests[0], new Error("Temporary read failure"));
  assert.match(view.container.textContent, /Temporary read failure/);
  assert.equal(view.timers.size, 1);
  await view.tick();
  await view.settle(view.requests[1], imageJob("first", "running"));
  assert.equal(view.container.querySelector(".error"), null);
  assert.equal(view.timers.size, 1);
});

test("manual refresh cancels the pending poll and can reload terminal jobs", async (t) => {
  const view = await mount(t);
  await view.settle(view.requests[0], imageJob("first", "running"));
  await view.refresh();
  assert.equal(view.timers.size, 0);
  await view.tick();
  assert.equal(view.requests.length, 2);
  await view.settle(view.requests[1], imageJob("first", "succeeded"));
  await view.refresh();
  await view.settle(view.requests[2], imageJob("first", "succeeded"));
  assert.equal(view.requests.length, 3);
  assert.equal(view.timers.size, 0);
});

test("unmount retires pending work without scheduling another poll", async (t) => {
  const view = await mount(t);
  await view.settle(view.requests[0], imageJob("first", "running"));
  await view.tick();
  await view.unmount();
  await view.settle(view.requests[1], imageJob("first", "running"));
  assert.equal(view.timers.size, 0);
  await view.tick();
  assert.equal(view.requests.length, 2);
});

test("Strict Mode ignores responses from the retired effect", async (t) => {
  const view = await mount(t, { strict: true });
  assert.equal(view.requests.length, 2);
  await view.settle(view.requests[1], imageJob("first", "running"));
  await view.settle(view.requests[0], imageJob("first", "succeeded"));
  assert.equal(view.container.querySelector("img"), null);
  assert.equal(view.timers.size, 1);
});

for (const strategy of ["same", "new"]) {
  test(`a current ${strategy}-seed retry navigates once to the returned job`, async (t) => {
    const view = await mount(t);
    await view.settle(view.requests[0], imageJob("first", "failed"));
    await view.retry(strategy);
    assert.equal(view.retries.length, 1);
    assert.equal(view.retries[0].id, "first");
    assert.deepEqual(view.retries[0].options, { seed_strategy: strategy });
    assert.equal([...view.container.querySelectorAll("button")].filter((button) => button.disabled).length, 2);
    await view.settle(view.retries[0], imageJob("retried-first", "queued"));
    assert.deepEqual(view.navigations, ["/images/retried-first"]);
    assert.equal(view.retries.length, 1);
  });

  for (const retirement of ["route change", "unmount"]) {
    test(`a ${strategy}-seed retry cannot navigate after ${retirement}`, async (t) => {
      const view = await mount(t);
      await view.settle(view.requests[0], imageJob("first", "failed"));
      await view.retry(strategy);
      if (retirement === "route change") {
        await view.render("second");
        await view.settle(view.requests[1], imageJob("second", "succeeded"));
      } else {
        await view.unmount();
      }
      await view.settle(view.retries[0], imageJob("retried-first", "queued"));
      assert.deepEqual(view.navigations, []);
      assert.equal(view.retries.length, 1, "retiring the view must not replay the POST");
      if (retirement === "route change") {
        assert.equal(view.container.querySelector("h1").textContent, "Prompt second");
      }
    });
  }
}

test("a failed retry stays visible and allows a manual retry", async (t) => {
  const view = await mount(t);
  await view.settle(view.requests[0], imageJob("first", "failed"));
  await view.retry("same");
  await view.reject(view.retries[0], new Error("Retry unavailable"));
  assert.match(view.container.querySelector(".error").textContent, /Retry unavailable/);
  assert.equal(view.retries.length, 1);
  assert.deepEqual(view.navigations, []);
  await view.retry("new");
  await view.settle(view.retries[1], imageJob("retried-first", "queued"));
  assert.deepEqual(view.navigations, ["/images/retried-first"]);
});

test("a retired retry failure does not affect the next job or its retry", async (t) => {
  const view = await mount(t);
  await view.settle(view.requests[0], imageJob("first", "failed"));
  await view.retry("same");
  await view.render("second");
  await view.settle(view.requests[1], imageJob("second", "failed"));
  await view.retry("new");
  await view.reject(view.retries[0], new Error("Old retry unavailable"));
  assert.equal(view.container.querySelector(".error"), null);
  assert.equal([...view.container.querySelectorAll("button")].filter((button) => button.disabled).length, 2);
  await view.settle(view.retries[1], imageJob("retried-second", "queued"));
  assert.deepEqual(view.navigations, ["/images/retried-second"]);
  assert.equal(view.retries.length, 2);
});

test("a current retry still works under Strict Mode", async (t) => {
  const view = await mount(t, { strict: true });
  await view.settle(view.requests[1], imageJob("first", "failed"));
  await view.retry("same");
  await view.settle(view.retries[0], imageJob("retried-first", "queued"));
  assert.deepEqual(view.navigations, ["/images/retried-first"]);
  assert.equal(view.retries.length, 1);
});
