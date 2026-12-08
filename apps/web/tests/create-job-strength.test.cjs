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

// Run the real form through React DOM, replacing only API and navigation boundaries.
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
  let reads = 0;
  const Component = loadComponent(async (payload) => {
    // The actual API client serializes requests to JSON; NaN/Infinity become null.
    requests.push(JSON.parse(JSON.stringify(payload)));
    return { id: "created-job" };
  }, (url) => navigations.push(url));
  const previousReader = globalThis.FileReader;
  globalThis.FileReader = class {
    readAsDataURL() {
      reads += 1;
      this.result = "data:image/png;base64,dGVzdA==";
      this.onload();
    }
  };
  const { createRoot } = require("react-dom/client");
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  t.after(async () => {
    await act(async () => root.unmount());
    container.remove();
    if (previousReader === undefined) delete globalThis.FileReader;
    else globalThis.FileReader = previousReader;
  });
  await act(async () => root.render(React.createElement(Component)));
  const fill = async (selector, value) => act(async () => {
    const element = container.querySelector(selector);
    const prototype = element.tagName === "TEXTAREA" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, "value").set.call(element, value);
    element.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  const selectImage = async (selected = true) => act(async () => {
    const input = container.querySelector("#input_image");
    Object.defineProperty(input, "files", {
      configurable: true,
      value: selected ? [new window.File(["test"], "reference.png", { type: "image/png" })] : [],
    });
    input.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  const submit = async () => act(async () => {
    container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
  });
  await fill("#prompt", "An offline regression test portrait");
  return { container, requests, navigations, fill, selectImage, submit, reads: () => reads };
}

for (const text of ["", "   ", "oops", "0.6oops", "NaN", "Infinity", "-Infinity", "1e309", "-0.1", "1.1"]) {
  test(`rejects reference strength ${JSON.stringify(text)} before reading an image or creating a job`, async (t) => {
    const view = await mount(t);
    await view.selectImage();
    await view.fill("#input_strength", text);
    await view.submit();
    assert.equal(view.reads(), 0);
    assert.deepEqual(view.requests, []);
    assert.deepEqual(view.navigations, []);
    assert.match(view.container.querySelector(".error").textContent, /Reference strength must be a number between 0 and 1/);
    assert.equal(view.container.querySelector("button[type=submit]").disabled, false);
  });
}

for (const [text, expected] of [["0", 0], ["1", 1], ["0.6", 0.6], [" 0.25 ", 0.25], ["1e-1", 0.1]]) {
  test(`submits reference strength ${JSON.stringify(text)} without replacing it`, async (t) => {
    const view = await mount(t);
    await view.selectImage();
    await view.fill("#input_strength", text);
    await view.submit();
    assert.equal(view.reads(), 1);
    assert.equal(view.requests.length, 1);
    assert.equal(view.requests[0].input_image_strength, expected);
    assert.equal(view.requests[0].input_image_base64, "dGVzdA==");
    assert.equal(view.requests[0].input_image_mime_type, "image/png");
    assert.deepEqual(view.navigations, ["/images/created-job"]);
    assert.equal(view.container.querySelector(".error"), null);
  });
}

test("the initial reference strength remains 0.6", async (t) => {
  const view = await mount(t);
  await view.selectImage();
  await view.submit();
  assert.equal(view.requests.length, 1);
  assert.equal(view.requests[0].input_image_strength, 0.6);
});

test("allows correcting a rejected reference strength", async (t) => {
  const view = await mount(t);
  await view.selectImage();
  await view.fill("#input_strength", "NaN");
  await view.submit();
  assert.equal(view.reads(), 0);
  assert.equal(view.requests.length, 0);
  await view.fill("#input_strength", "0");
  await view.submit();
  assert.equal(view.reads(), 1);
  assert.equal(view.requests.length, 1);
  assert.equal(view.requests[0].input_image_strength, 0);
  assert.equal(view.container.querySelector(".error"), null);
});

test("ignores reference strength after the selected image is removed", async (t) => {
  const view = await mount(t);
  await view.selectImage();
  await view.fill("#input_strength", "not a number");
  await view.selectImage(false);
  await view.submit();
  assert.equal(view.reads(), 0);
  assert.equal(view.requests.length, 1);
  assert.equal(Object.hasOwn(view.requests[0], "input_image_strength"), false);
  assert.equal(Object.hasOwn(view.requests[0], "input_image_base64"), false);
  assert.deepEqual(view.navigations, ["/images/created-job"]);
  assert.equal(view.container.querySelector(".error"), null);
});
