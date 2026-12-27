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

function loadComponent(createImageJob, push) {
  const source = fs.readFileSync(path.join(__dirname, "../components/create-job-form.tsx"), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const module = { exports: {} };
  const mockedRequire = (name) => {
    if (name === "next/navigation") return { useRouter: () => ({ push }) };
    if (name === "@/lib/api") return { createImageJob };
    return require(name);
  };
  new Function("require", "module", "exports", compiled)(mockedRequire, module, module.exports);
  return module.exports.CreateJobForm;
}

async function mount(t, { strict = false, submitDuringFirstEffect = false } = {}) {
  const requests = [];
  const readers = [];
  const navigations = [];
  globalThis.FileReader = class {
    constructor() { readers.push(this); }
    readAsDataURL(file) { this.file = file; }
    resolve(value = "data:image/png;base64,cG5n") { this.result = value; this.onload(); }
    reject(error) { this.error = error; this.onerror(); }
  };
  const Component = loadComponent((payload) => {
    const request = { payload, ...deferred() };
    requests.push(request);
    return request.promise;
  }, (url) => navigations.push(url));
  const { createRoot } = require("react-dom/client");
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  let unmounted = false;
  // Start one continuation before Strict Mode retires and restarts effects on
  // this same instance. This catches a mounted flag that revives old work.
  function SubmitDuringFirstEffect() {
    const submitted = React.useRef(false);
    React.useEffect(() => {
      if (!submitted.current) {
        submitted.current = true;
        container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
      }
    }, []);
    return React.createElement(Component);
  }
  await act(async () => {
    const element = React.createElement(submitDuringFirstEffect ? SubmitDuringFirstEffect : Component);
    root.render(strict ? React.createElement(React.StrictMode, null, element) : element);
  });
  const setPrompt = async (value) => act(async () => {
    const textarea = container.querySelector("#prompt");
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set.call(textarea, value);
    textarea.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  const selectFile = async () => act(async () => {
    const input = container.querySelector("#input_image");
    Object.defineProperty(input, "files", { configurable: true, value: [new window.File(["png"], "reference.png", { type: "image/png" })] });
    input.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  const submit = async () => act(async () => {
    container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
  });
  const unmount = async () => {
    if (!unmounted) { await act(async () => root.unmount()); unmounted = true; }
  };
  t.after(async () => { await unmount(); container.remove(); });
  await setPrompt("A photographic still life");
  return { requests, readers, navigations, selectFile, submit, unmount, container };
}

test("a current submission creates one job and navigates once", async (t) => {
  const view = await mount(t);
  await view.submit();
  assert.equal(view.requests.length, 1);
  assert.equal(view.requests[0].payload.prompt, "A photographic still life");
  await act(async () => view.requests[0].resolve({ id: "created" }));
  assert.deepEqual(view.navigations, ["/images/created"]);
});

test("a current reference image is read before one job is created", async (t) => {
  const view = await mount(t);
  await view.selectFile();
  await view.submit();
  assert.equal(view.readers.length, 1);
  assert.equal(view.requests.length, 0);
  await act(async () => view.readers[0].resolve());
  assert.equal(view.requests.length, 1);
  assert.equal(view.requests[0].payload.input_image_base64, "cG5n");
  await act(async () => view.requests[0].resolve({ id: "with-reference" }));
  assert.deepEqual(view.navigations, ["/images/with-reference"]);
});

test("an accepted create response cannot navigate after the form is unmounted", async (t) => {
  const view = await mount(t);
  await view.submit();
  await view.unmount();
  await act(async () => view.requests[0].resolve({ id: "retired" }));
  assert.equal(view.requests.length, 1, "the request must never be replayed");
  assert.deepEqual(view.navigations, []);
});

test("a reference read cannot start a new job after the form is unmounted", async (t) => {
  const view = await mount(t);
  await view.selectFile();
  await view.submit();
  await view.unmount();
  await act(async () => view.readers[0].resolve());
  assert.equal(view.requests.length, 0);
  assert.deepEqual(view.navigations, []);
});

test("a current failed submission remains visible and can be retried manually", async (t) => {
  const view = await mount(t);
  await view.submit();
  await act(async () => view.requests[0].reject(new Error("Creation unavailable")));
  assert.match(view.container.querySelector(".error").textContent, /Creation unavailable/);
  await view.submit();
  await act(async () => view.requests[1].resolve({ id: "manual-retry" }));
  assert.equal(view.requests.length, 2);
  assert.deepEqual(view.navigations, ["/images/manual-retry"]);
});

test("a current submission works under Strict Mode", async (t) => {
  const view = await mount(t, { strict: true });
  await view.submit();
  await act(async () => view.requests[0].resolve({ id: "strict" }));
  assert.equal(view.requests.length, 1);
  assert.deepEqual(view.navigations, ["/images/strict"]);
});

for (const outcome of ["resolve", "reject"]) {
  test(`a retired create ${outcome} cannot affect a separately remounted form`, async (t) => {
    const old = await mount(t);
    await old.submit();
    await old.unmount();
    const current = await mount(t);
    await current.submit();
    if (outcome === "resolve") await act(async () => old.requests[0].resolve({ id: "old" }));
    else await act(async () => old.requests[0].reject(new Error("Old creation failed")));
    assert.deepEqual(old.navigations, []);
    assert.deepEqual(current.navigations, []);
    assert.equal(current.container.querySelector(".error"), null);
    assert.equal(current.container.querySelector('button[type="submit"]').disabled, true);
    assert.equal(old.requests.length, 1);
    assert.equal(current.requests.length, 1);
    await act(async () => current.requests[0].resolve({ id: "new" }));
    assert.deepEqual(current.navigations, ["/images/new"]);
  });
}

test("a retired reference read cannot submit while a remounted form is active", async (t) => {
  const old = await mount(t);
  await old.selectFile();
  await old.submit();
  await old.unmount();
  const current = await mount(t);
  await current.submit();
  await act(async () => old.readers[0].resolve());
  assert.equal(old.requests.length, 0);
  assert.equal(current.requests.length, 1);
  assert.equal(current.container.querySelector('button[type="submit"]').disabled, true);
  await act(async () => current.requests[0].resolve({ id: "new" }));
  assert.deepEqual(current.navigations, ["/images/new"]);
});

for (const outcome of ["resolve", "reject"]) {
  test(`an old ${outcome} remains retired after Strict Mode effect restart`, async (t) => {
    const view = await mount(t, { strict: true, submitDuringFirstEffect: true });
    assert.equal(view.requests.length, 1);
    assert.equal(view.container.querySelector('button[type="submit"]').disabled, false);
    await view.submit();
    assert.equal(view.requests.length, 2);
    if (outcome === "resolve") await act(async () => view.requests[0].resolve({ id: "retired-effect" }));
    else await act(async () => {
      view.requests[0].reject(new Error("Retired effect failed"));
      await Promise.resolve();
    });
    assert.deepEqual(view.navigations, []);
    assert.equal(view.container.querySelector(".error"), null);
    assert.equal(view.container.querySelector('button[type="submit"]').disabled, true);
    await act(async () => view.requests[1].resolve({ id: "current-effect" }));
    assert.deepEqual(view.navigations, ["/images/current-effect"]);
    assert.equal(view.container.querySelector('button[type="submit"]').disabled, false);
  });
}

test("a current failed reference read stays visible without creating a job", async (t) => {
  const view = await mount(t);
  await view.selectFile();
  await view.submit();
  await act(async () => view.readers[0].reject(new Error("Reference read failed")));
  assert.match(view.container.querySelector(".error").textContent, /Reference read failed/);
  assert.equal(view.requests.length, 0);
  assert.equal(view.container.querySelector('button[type="submit"]').disabled, false);
});
