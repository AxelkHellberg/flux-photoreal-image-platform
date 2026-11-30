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

// Compile the actual form and replace only its API and Next routing boundaries.
// React state, DOM input events and submission run through React DOM.
function loadComponent(createImageJob, navigate) {
  const sourcePath = path.join(__dirname, "../components/create-job-form.tsx");
  const compiled = ts.transpileModule(fs.readFileSync(sourcePath, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const module = { exports: {} };
  const mockedRequire = (name) => {
    if (name === "next/navigation") return { useRouter: () => ({ push: navigate }) };
    if (name === "@/lib/api") return { createImageJob };
    return require(name);
  };
  new Function("require", "module", "exports", compiled)(mockedRequire, module, module.exports);
  return module.exports.CreateJobForm;
}

async function mount(t) {
  const requests = [];
  const navigations = [];
  const Component = loadComponent(async (payload) => {
    // Exercise the JSON boundary used by the real API client.
    requests.push(JSON.parse(JSON.stringify(payload)));
    return { id: "created-job" };
  }, (url) => navigations.push(url));
  const { createRoot } = require("react-dom/client");
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  t.after(async () => { await act(async () => root.unmount()); container.remove(); });
  await act(async () => root.render(React.createElement(Component)));
  const fill = async (selector, value) => act(async () => {
    const element = container.querySelector(selector);
    const prototype = element.tagName === "TEXTAREA" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, "value").set.call(element, value);
    element.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  const submit = async () => act(async () => {
    container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
  });
  await fill("#prompt", "An offline regression test portrait");
  return { container, requests, navigations, fill, submit };
}

for (const [text, expected] of [
  ["", undefined], ["   ", undefined], ["0", 0], ["42", 42], ["-42", -42],
  ["+42", 42], ["  -00042  ", -42],
  ["9007199254740991", Number.MAX_SAFE_INTEGER],
  ["-9007199254740991", Number.MIN_SAFE_INTEGER],
]) {
  test(`submits seed ${JSON.stringify(text)} without changing its integer value`, async (t) => {
    const view = await mount(t);
    await view.fill("#seed", text);
    assert.equal(view.container.querySelector("#seed").value, text);
    await view.submit();
    assert.equal(view.requests.length, 1);
    assert.equal(view.requests[0].seed, expected);
    assert.equal(Object.hasOwn(view.requests[0], "seed"), expected !== undefined);
    assert.deepEqual(view.navigations, ["/images/created-job"]);
    assert.equal(view.container.querySelector(".error"), null);
  });
}

for (const text of [
  "9007199254740992", "9007199254740993", "-9007199254740992",
  "9223372036854775807", "-9223372036854775808", "9".repeat(400),
  "1.5", "1e3", "-", "+", "NaN", "Infinity",
]) {
  const label = text.length > 30 ? `${text.length}-digit input` : JSON.stringify(text);
  test(`rejects seed ${label} before creating a job`, async (t) => {
    const view = await mount(t);
    await view.fill("#seed", text);
    await view.submit();
    assert.deepEqual(view.requests, []);
    assert.deepEqual(view.navigations, []);
    assert.match(view.container.querySelector(".error").textContent, /Seed must be a whole number between -9007199254740991 and 9007199254740991/);
    assert.equal(view.container.querySelector("button[type=submit]").disabled, false);
  });
}

test("validates the seed before reading a selected image and allows correction", async (t) => {
  const view = await mount(t);
  let reads = 0;
  const previousReader = globalThis.FileReader;
  globalThis.FileReader = class {
    readAsDataURL() {
      reads += 1;
      this.result = "data:image/png;base64,dGVzdA==";
      this.onload();
    }
  };
  t.after(() => { if (previousReader === undefined) delete globalThis.FileReader; else globalThis.FileReader = previousReader; });
  const file = new window.File(["test"], "reference.png", { type: "image/png" });
  await act(async () => {
    const input = view.container.querySelector("#input_image");
    Object.defineProperty(input, "files", { value: [file] });
    input.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  await view.fill("#seed", "9007199254740993");
  await view.submit();
  assert.equal(reads, 0);
  assert.equal(view.requests.length, 0);
  assert.match(view.container.querySelector(".error").textContent, /Seed must be/);
  await view.fill("#seed", "-17");
  await view.submit();
  assert.equal(reads, 1);
  assert.equal(view.requests.length, 1);
  assert.equal(view.requests[0].seed, -17);
  assert.equal(view.requests[0].input_image_base64, "dGVzdA==");
  assert.equal(view.container.querySelector(".error"), null);
});
