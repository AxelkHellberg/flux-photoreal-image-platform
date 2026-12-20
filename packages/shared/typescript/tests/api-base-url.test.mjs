import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { pathToFileURL } from "node:url";

const requireWeb = createRequire(new URL("../../../../apps/web/package.json", import.meta.url));
const ts = requireWeb("typescript");

function compileModule(source) {
  return ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}

const moduleDirectory = await mkdtemp(join(tmpdir(), "image-api-test-"));
const sharedSource = await readFile(new URL("../src/index.ts", import.meta.url), "utf8");
const sharedModulePath = join(moduleDirectory, "shared.mjs");
await writeFile(sharedModulePath, compileModule(sharedSource));
const sharedModuleUrl = pathToFileURL(sharedModulePath).href;
const { apiFetch } = await import(sharedModuleUrl);
const webSource = await readFile(new URL("../../../../apps/web/lib/api.ts", import.meta.url), "utf8");
// Compile the actual web wrapper, resolving its workspace alias to the same
// shared source that Next.js uses. No API, queue, storage, or GPU is needed.
const webModule = compileModule(webSource).replaceAll(
  '"@image-platform/shared"', JSON.stringify(sharedModuleUrl),
);
const webModulePath = join(moduleDirectory, "web-api.mjs");
await writeFile(webModulePath, webModule);
const webModuleUrl = pathToFileURL(webModulePath).href;

let origin;
const server = createServer((request, response) => {
  const validPath = /^(?:\/gateway)?\/v1\/images(?:\/offline-job(?:\/retry|\/result)?)?(?:\?.*)?$/;
  response.writeHead(validPath.test(request.url) ? 200 : 404, { "Content-Type": "application/json" });
  response.end(JSON.stringify({ route: request.url, method: request.method }));
});

before(async () => {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  origin = `http://127.0.0.1:${server.address().port}`;
});

after(async () => {
  const closed = new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  server.closeAllConnections();
  await closed;
  await rm(moduleDirectory, { recursive: true, force: true });
});

async function loadWebApi(baseUrl) {
  const previous = process.env.NEXT_PUBLIC_API_BASE_URL;
  process.env.NEXT_PUBLIC_API_BASE_URL = baseUrl;
  try {
    return await import(`${webModuleUrl}#${encodeURIComponent(baseUrl)}`);
  } finally {
    if (previous === undefined) {
      delete process.env.NEXT_PUBLIC_API_BASE_URL;
    } else {
      process.env.NEXT_PUBLIC_API_BASE_URL = previous;
    }
  }
}

for (const prefix of ["", "/gateway"]) {
  for (const trailingSlashes of ["", "/", "///"]) {
    const label = `${prefix || "root"} with ${trailingSlashes.length} trailing slashes`;
    test(`shared client and web URLs preserve ${label}`, async () => {
      const base = `${origin}${prefix}${trailingSlashes}`;
      const route = `${prefix}/v1/images`;
      const response = await apiFetch(base, "/v1/images?limit=5");
      assert.equal(response.route, `${route}?limit=5`);

      const web = await loadWebApi(base);
      assert.equal((await web.fetchImageJobs("cursor+/=")).route, `${route}?cursor=cursor%2B%2F%3D`);
      assert.equal((await web.fetchImageJob("offline-job")).route, `${route}/offline-job`);
      const created = await web.createImageJob({ prompt: "A quiet lake", aspect_ratio: "1:1", mode: "photoreal" });
      assert.deepEqual(created, { route, method: "POST" });
      const retried = await web.retryImageJob("offline-job", { seed_strategy: "same" });
      assert.deepEqual(retried, { route: `${route}/offline-job/retry`, method: "POST" });
      assert.equal(web.imageResultUrl("offline-job"), `${origin}${route}/offline-job/result`);
      assert.equal((await fetch(web.imageResultUrl("offline-job"))).status, 200);
    });
  }
}
