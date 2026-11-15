// Isolated browser regression: every gateway request is intercepted in memory.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const path = require("node:path");

const base = "http://127.0.0.1:4199";
const server = spawn(process.execPath, [path.resolve(__dirname, "../node_modules/vite/bin/vite.js"),
  "--host", "127.0.0.1", "--port", "4199", "--strictPort"], { cwd: path.resolve(__dirname, ".."), stdio: "pipe" });
const time = "2026-01-01T00:00:00Z";
const ref = (id, primary = false) => ({ reference_id: id, file_id: id, original_name: `${id}.png`,
  role: id, is_primary: primary, mime_type: "image/png", url: `/v1/files/${id}` });
const subject = (id) => ({ subject_id: id, kind: "character", name: id, description: "", fixed_traits: [],
  variable_traits: [], references: id === "A" ? [ref("one", true), ref("two")] : [], created_at: time, updated_at: time });
const subjects = [subject("A"), subject("B")];
const task = { task_id: "task-A", scene_id: "scene", scene_title: "Scene", generation_id: "generation",
  version_number: 1, status: "succeeded", asset_type: "image", provider: "fixture", model: "fixture", operation: "generate",
  created_at: time, updated_at: time, prompt: "test", resolution: "1:1", provider_options: {},
  subject_bindings: [{ subject_id: "A", role: "anchor", reference_file_ids: [] }],
  result: { local_image_urls: ["/fixture.png"] } };
const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=", "base64");
let browser;
let nextWrite;
const writes = [];
const delayWrite = () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  nextWrite = { gate, release };
  return nextWrite;
};
async function until(fn, label) {
  let error;
  for (let i = 0; i < 100; i++) {
    try { await fn(); return; } catch (e) { error = e; await new Promise(resolve => setTimeout(resolve, 50)); }
  }
  throw new Error(`${label}: ${error?.message}`);
}

(async () => {
  await until(async () => assert.equal((await fetch(base)).status, 200), "server startup");
  browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || "msedge", headless: true });
  const context = await browser.newContext();
  await context.addInitScript(() => localStorage.setItem("scenewords_gateway_settings_v1",
    JSON.stringify({ version: 4, state: { language: "en", gatewayToken: "token-A" } })));
  await context.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== base) return route.abort();
    const p = url.pathname;
    const json = (body, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (p === "/fixture.png" || p.startsWith("/v1/files/")) return route.fulfill({ contentType: "image/png", body: png });
    if (!p.startsWith("/v1/")) return route.continue();
    if (request.method() !== "GET") {
      const held = nextWrite;
      nextWrite = undefined;
      const write = { path: p, method: request.method(), token: request.headers().authorization, body: request.postDataJSON() };
      writes.push(write);
      if (held) { held.started = true; await held.gate; }
      if (held?.fail) return json({ detail: "Old request failed" }, 503);
      if (p.endsWith("/references/from-task")) return json({ ...subjects[0], references: [...subjects[0].references, ref("new")] });
      if (request.method() === "DELETE") return route.fulfill({ status: 204 });
      return json({ ...subjects[0], ...write.body });
    }
    if (p === "/v1/subjects") return json(subjects);
    if (p === "/v1/models") return json({ providers: [], routing_providers: [], max_upload_bytes: 10485760 });
    if (p === "/v1/scenes") return json([]);
    if (p === "/v1/tasks/summary") return json({});
    if (p.endsWith("/tasks")) return json(p.includes("/image/") ? [task] : []);
    if (p.includes("/tasks/")) return json(task);
    throw new Error(`Unexpected gateway request ${request.method()} ${p}`);
  });
  const page = await context.newPage();
  page.setDefaultTimeout(5000);
  await page.goto(`${base}/#/subjects`, { waitUntil: "domcontentloaded", timeout: 30000 });
  const open = async id => { await page.getByRole("button", { name: id, exact: true }).click(); await page.locator("dialog[open]").waitFor(); };
  const close = async () => { await page.locator("dialog").getByRole("button", { name: "Close", exact: true }).click(); };
  const dialog = page.locator("dialog");
  const name = dialog.locator('input[name="name"]');
  const save = dialog.getByRole("button", { name: /Save subject|Saving/ });
  const collect = dialog.getByRole("button", { name: "Add reference", exact: true });

  // Save, delete and collect finishing after opening another editor cannot close or alter it.
  for (const operation of ["save", "delete", "collect", "error"]) {
    await open("A");
    const held = delayWrite();
    if (operation === "save" || operation === "error") await save.click();
    if (operation === "delete") { page.once("dialog", d => d.accept()); await dialog.getByRole("button", { name: "Delete subject" }).click(); }
    if (operation === "collect") await collect.click();
    await until(() => assert.ok(held.started), `${operation} started`);
    await close();
    await open("B");
    await name.fill("B draft");
    held.fail = operation === "error";
    held.release();
    await page.waitForTimeout(200);
    assert.equal(await name.inputValue(), "B draft", `${operation} must not change editor B`);
    assert.equal(await dialog.getByRole("alert").count(), 0, `${operation} must not report into editor B`);
    assert.equal(await dialog.getByText("new.png").count(), 0, `${operation} must not add A's references to B`);
    assert.equal(await dialog.getByRole("button", { name: "Generate identity candidate" }).count(), 1);
    await close();
  }

  // Local role edits and removals survive collection; pending edits retain their primary.
  await open("A");
  await dialog.getByLabel("Angle or purpose").nth(0).fill("local role");
  await dialog.getByRole("button", { name: "Remove", exact: true }).nth(1).click();
  await dialog.getByLabel("Add reference images").setInputFiles({ name: "local.png", mimeType: "image/png", buffer: png });
  await dialog.getByRole("button", { name: "Set primary: local.png" }).click();
  const held = delayWrite();
  await collect.click();
  await until(() => assert.ok(held.started), "collect started");
  assert.equal(await save.isDisabled(), true);
  assert.equal(await dialog.getByRole("button", { name: "Delete subject" }).isDisabled(), true);
  await dialog.getByLabel("Angle or purpose").first().fill("edited while collecting");
  held.release();
  await until(async () => assert.equal(await dialog.getByLabel("Angle or purpose").count(), 3), "collection merged");
  assert.equal(await dialog.getByLabel("Angle or purpose").first().inputValue(), "edited while collecting");
  assert.equal(await dialog.getByText("two.png").count(), 0);
  assert.equal(await dialog.getByText("new.png").count(), 1);
  assert.equal(await dialog.getByRole("button", { name: "Set primary: one.png" }).getAttribute("aria-pressed"), "false");
  assert.equal(await dialog.getByRole("button", { name: "Set primary: local.png" }).getAttribute("aria-pressed"), "true");
  assert.equal(writes.at(-1).body.is_primary, false);
  await close();

  // Reopening after navigation while a write is in flight cannot issue a stale overwrite.
  await open("A");
  const lock = delayWrite();
  await collect.click();
  await until(() => assert.ok(lock.started), "locked collect started");
  await page.evaluate(() => { location.hash = "#/works"; });
  await page.locator("dialog[open]").waitFor({ state: "hidden" });
  await page.evaluate(() => { location.hash = "#/subjects"; });
  await open("A");
  assert.equal(await save.isDisabled(), true);
  lock.release();
  await page.waitForTimeout(200);
  assert.equal(await save.isDisabled(), true);
  assert.match(await dialog.getByRole("alert").innerText(), /close and reopen/);
  await close();

  // Even a synchronous token A -> B -> A transition invalidates the old request owner.
  await open("A");
  const tokens = delayWrite();
  await save.click();
  await until(() => assert.ok(tokens.started), "token save started");
  await page.evaluate(async () => {
    const { useAppSettingsStore } = await import("/static/src/state.ts");
    useAppSettingsStore.setState({ gatewayToken: "token-B" });
    useAppSettingsStore.setState({ gatewayToken: "token-A" });
  });
  await page.locator("dialog[open]").waitFor({ state: "hidden" });
  await open("B");
  await name.fill("token draft");
  tokens.release();
  await page.waitForTimeout(200);
  assert.equal(await name.inputValue(), "token draft");
  assert.equal(writes.at(-1).token, "Bearer token-A");
  await close();

  // The same subject ID in a different gateway is not locked by the old gateway's write.
  await open("A");
  const crossGateway = delayWrite();
  await save.click();
  await until(() => assert.ok(crossGateway.started), "cross-gateway save started");
  await page.evaluate(async () => {
    const { useAppSettingsStore } = await import("/static/src/state.ts");
    useAppSettingsStore.setState({ gatewayToken: "token-B" });
  });
  await page.locator("dialog[open]").waitFor({ state: "hidden" });
  await open("A");
  assert.equal(await save.isEnabled(), true);
  await name.fill("gateway B draft");
  crossGateway.release();
  await page.waitForTimeout(200);
  assert.equal(await name.inputValue(), "gateway B draft");
  await close();
  await page.evaluate(async () => {
    const { useAppSettingsStore } = await import("/static/src/state.ts");
    useAppSettingsStore.setState({ gatewayToken: "token-A" });
  });

  // The current editor still reports errors and can retry successfully.
  await open("A");
  const failure = delayWrite();
  failure.fail = true;
  await save.click();
  await until(() => assert.ok(failure.started), "current save started");
  failure.release();
  await dialog.getByRole("alert").filter({ hasText: "Old request failed" }).waitFor();
  await until(async () => assert.equal(await save.isEnabled(), true), "failed save unlocked");
  await save.click();
  await page.locator("dialog[open]").waitFor({ state: "hidden" });
  await context.close();
  console.log("Subjects ownership browser regression passed");
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(async () => {
  if (browser) await browser.close();
  server.kill();
});
