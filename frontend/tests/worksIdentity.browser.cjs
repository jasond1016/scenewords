// Isolated component regression: all API and media traffic is intercepted.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const path = require("node:path");

const base = "http://127.0.0.1:43179";
const server = spawn(process.execPath, [path.resolve(__dirname, "../node_modules/vite/bin/vite.js"), "--host", "127.0.0.1", "--port", "43179", "--strictPort", "--base", "/"], { cwd: path.resolve(__dirname, ".."), stdio: "pipe" });
const task = (id, version, status = "succeeded") => ({ task_id: id, scene_id: null, generation_id: "gen", version_number: version,
  status, asset_type: "image", provider: "fixture", model: "fixture", operation: "generate", created_at: `2026-01-${String(version).padStart(2, "0")}T00:00:00Z`, updated_at: "2026-01-01T00:00:00Z",
  prompt: id, resolution: "1:1", provider_options: {}, result: status === "succeeded" ? { local_image_urls: [`/media/${id}-0`, `/media/${id}-1`] } : null });
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
async function waitServer() {
  for (let i = 0; i < 100; i++) { try { if ((await fetch(base)).ok) return; } catch {} await delay(100); }
  throw new Error("Vite did not start");
}

(async () => {
  let browser;
  try {
    await waitServer();
    browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || "msedge", headless: true });
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", error => { errors.push(error.message); console.error(error); });
    let hold = null;
    let release;
    let requests = [];
    await page.route("**/*", async route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.origin !== base) return route.abort();
      if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: '<html><head><script type="module">import RefreshRuntime from "/@react-refresh"; RefreshRuntime.injectIntoGlobalHook(window); window.$RefreshReg$ = () => {}; window.$RefreshSig$ = () => type => type; window.__vite_plugin_react_preamble_installed__ = true;</script><script type="module" src="/@vite/client"></script></head><body><div id="header"></div><div id="root"></div></body></html>' });
      if (url.pathname.startsWith("/media/")) return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>' });
      if (!url.pathname.startsWith("/v1/")) return route.continue();
      requests.push({ path: url.pathname, token: req.headers().authorization, method: req.method() });
      const json = (body, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
      if (hold && hold.match(url, req)) {
        const current = hold;
        hold = null;
        await new Promise(resolve => { release = resolve; current.started(); });
        return json(current.body, current.status);
      }
      if (url.pathname === "/v1/models") return json({ providers: [], routing_providers: [] });
      if (url.pathname.endsWith("/tasks")) return json([]);
      if (url.pathname.includes("/tasks/")) return json({});
      return json({});
    });
    await page.goto(base);
    await page.evaluate(async () => {
      window.IntersectionObserver = class { observe() {} disconnect() {} unobserve() {} };
      const source = await (await fetch('/src/pages/WorksPage.tsx')).text();
      const version = source.match(/@tanstack_react-query\.js\?v=([\w]+)/)[1];
      const dep = name => import(`/node_modules/.vite/deps/${name}.js?v=${version}`);
      const { default: React } = await dep('react');
      const { default: { createRoot } } = await dep('react-dom_client');
      const { QueryClient, QueryClientProvider } = await dep('@tanstack_react-query');
      const { MemoryRouter, useNavigate } = await dep('react-router-dom');
      const { HeaderSlotProvider } = await import('/src/components/AppTopBar.tsx');
      const { WorksPage } = await import('/src/pages/WorksPage.tsx');
      const { WorkDetailOverlay } = await import('/src/components/WorkDetailOverlay.tsx');
      const { useAppSettingsStore } = await import('/src/state.ts');
      useAppSettingsStore.getState().setSettings({ gatewayToken: 'A', language: 'en' });
      const root = createRoot(document.getElementById('root'));
      const query = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      window.invalidations = [];
      const invalidate = query.invalidateQueries.bind(query);
      query.invalidateQueries = options => { window.invalidations.push(options.queryKey); return invalidate(options); };
      const h = React.createElement;
      function Harness() {
        const [tasks, setTasks] = React.useState([]);
        const [mode, setMode] = React.useState('works');
        const navigate = useNavigate();
        window.setTasks = setTasks;
        window.setMode = setMode;
        window.go = navigate;
        window.token = value => useAppSettingsStore.getState().setSettings({ gatewayToken: value });
        return mode === 'works' ? h(WorksPage, { tasks, loading: false }) : h(WorkDetailOverlay, { tasks, initialTaskId: 'one', initialItemKey: 'one_img_7', onClose: () => { window.closed = true; } });
      }
      root.render(h(React.StrictMode, null, h(QueryClientProvider, { client: query }, h(MemoryRouter, null, h(HeaderSlotProvider, { value: { header: document.getElementById('header'), mobileMenu: null } }, h(Harness))))));
    });
    await page.waitForFunction(() => window.setTasks);
    const one = task('one', 1), two = task('two', 2), failed = task('failed', 3, 'failed');
    one.result = { image_outputs: [{ index: 2, local_url: '/media/one-0' }, { index: 7, local_url: '/media/one-1' }] };
    await page.evaluate(tasks => window.setTasks(tasks), [one, two, failed]);
    await page.getByRole('button', { name: 'Recent' }).click();
    await page.getByRole('menuitemradio', { name: 'Oldest' }).click();
    await page.evaluate(() => window.go('/works?taskId=two'));
    await page.locator('.media-detail-version[aria-current=true]').waitFor();
    assert.match(await page.locator('.media-detail-version[aria-current=true]').innerText(), /V2/);
    await page.evaluate(tasks => window.setTasks([tasks[2], tasks[1], tasks[0]]), [one, two, failed]);
    assert.match(await page.locator('.media-detail-version[aria-current=true]').innerText(), /V2/);
    await page.locator('.media-detail-version', { hasText: 'V3' }).click();
    assert.match(await page.locator('.media-detail-version[aria-current=true]').innerText(), /V3/);
    await page.evaluate(() => window.setMode('detail'));
    await page.waitForFunction(() => document.querySelector('.media-detail-version[aria-current=true]')?.textContent.includes('V1'));
    assert.match(await page.locator('.media-detail-version[aria-current=true]').innerText(), /V1/);
    await page.waitForFunction(() => document.querySelector('.yarl__slide_current img')?.getAttribute('src') === '/media/one-1');
    await page.locator('.yarl__container').focus();
    await page.keyboard.press('ArrowLeft');
    await page.waitForFunction(() => document.querySelector('.yarl__slide_current img')?.getAttribute('src') === '/media/one-0');
    await page.keyboard.press('ArrowRight');
    await page.waitForFunction(() => document.querySelector('.yarl__slide_current img')?.getAttribute('src') === '/media/one-1');
    await page.evaluate(tasks => window.setTasks([{ ...tasks[0], result: { image_outputs: [{ index: 2, local_url: '/media/updated-0' }, { index: 7, local_url: '/media/updated-1' }] } }, tasks[2], tasks[1]]), [one, two, failed]);
    await page.waitForFunction(() => document.querySelector('.yarl__slide_current img')?.getAttribute('src') === '/media/updated-1');
    await page.locator('.media-detail-version', { hasText: 'V2' }).click();
    await page.evaluate(tasks => window.setTasks([tasks[2], { ...tasks[1], result: { local_image_urls: ['/media/new-0', '/media/new-1'] } }, tasks[0]]), [one, two, failed]);
    assert.match(await page.locator('.media-detail-version[aria-current=true]').innerText(), /V2/);
    assert.equal(await page.evaluate(() => !!window.closed), false);

    await page.evaluate(() => { window.setMode('works'); window.go('/works'); });
    const many = Array.from({ length: 50 }, (_, i) => ({ ...one, task_id: `item${i}`, prompt: `item${i}` }));
    await page.evaluate(tasks => window.setTasks(tasks), many);
    const startHold = (match, body, status = 200) => new Promise(resolve => { hold = { match, body, status, started: resolve }; });
    const switchAwayAndBack = async (batched = false) => {
      if (batched) {
        await page.evaluate(() => { window.token('B'); window.token('A'); });
      } else {
        await page.evaluate(() => window.token('B')); await delay(100);
        await page.evaluate(() => window.token('A'));
      }
      await delay(100);
    };
    for (const status of [200, 503]) {
      const started = startHold((url, req) => url.pathname === '/v1/image/tasks' && req.method() === 'GET', status === 200 ? [task('stale', 4)] : { detail: 'stale page error' }, status);
      await page.getByRole('button', { name: 'Load More' }).click(); await started;
      await switchAwayAndBack(status === 503); release(); await delay(300);
      assert.equal(await page.getByText('stale page error').count(), 0);
      assert.equal(await page.locator('.asset-tile').count(), 50);
      assert.equal(await page.getByRole('button', { name: 'Load More' }).count(), 1);
    }
    const freshPage = startHold((url, req) => url.pathname === '/v1/image/tasks' && req.method() === 'GET', [task('fresh', 4)]);
    await page.getByRole('button', { name: 'Load More' }).click(); await freshPage; release();
    await page.waitForFunction(() => document.querySelectorAll('.asset-tile').length === 51);
    assert.equal(await page.getByRole('button', { name: 'Load More' }).count(), 0);
    for (const status of [200, 503]) {
      if (status === 503) {
        await switchAwayAndBack();
        const freshAgain = startHold((url, req) => url.pathname === '/v1/image/tasks' && req.method() === 'GET', [task('fresh', 4)]);
        await page.getByRole('button', { name: 'Load More' }).click(); await freshAgain; release();
        await page.getByRole('button', { name: 'fresh', exact: true }).waitFor();
      }
      await page.getByRole('button', { name: 'Select', exact: true }).click();
      await page.getByRole('button', { name: 'fresh', exact: true }).click();
      const started = startHold((url, req) => url.pathname === '/v1/image/tasks/fresh' && req.method() === 'DELETE', status === 200 ? {} : { detail: 'stale delete error' }, status);
      page.once('dialog', dialog => dialog.accept());
      await page.getByRole('button', { name: 'Delete', exact: true }).click(); await started;
      const releaseDelete = release;
      await switchAwayAndBack(status === 503);
      const freshAgain = startHold((url, req) => url.pathname === '/v1/image/tasks' && req.method() === 'GET', [task('fresh', 4)]);
      await page.getByRole('button', { name: 'Load More' }).click(); await freshAgain; release();
      await page.getByRole('button', { name: 'fresh', exact: true }).waitFor();
      await page.getByRole('button', { name: 'Select', exact: true }).click();
      await page.getByRole('button', { name: 'item49', exact: true }).click();
      releaseDelete(); await delay(300);
      assert.equal(await page.getByText('1 selected').count(), 1);
      assert.equal(await page.getByText(/stale delete error|Deleted 1 items/).count(), 0);
      assert.equal(await page.getByRole('button', { name: 'fresh', exact: true }).count(), status === 200 ? 0 : 1);
      assert.deepEqual((await page.evaluate(() => window.invalidations)).slice(-2), [['tasks', 'A'], ['task-cost-summary', 'A']]);
      await page.getByRole('button', { name: 'Done', exact: true }).click();
    }
    assert.equal(requests.filter(request => request.method === 'DELETE').length, 2);
    assert.ok(requests.filter(request => request.method === 'DELETE').every(request => request.token === 'Bearer A'));
    await page.evaluate(() => { window.invalidations = []; });
    await page.getByRole('button', { name: 'Select', exact: true }).click();
    await page.locator('.asset-tile').first().click();
    page.once('dialog', dialog => dialog.accept());
    await page.getByRole('button', { name: 'Delete', exact: true }).click();
    await page.waitForFunction(() => window.invalidations.length === 2);
    assert.deepEqual(await page.evaluate(() => window.invalidations), [['tasks', 'A'], ['task-cost-summary', 'A']]);
    assert.equal(await page.getByText('Deleted 1 items.').count(), 1);
    assert.deepEqual(errors, []);
    console.log('works identity and A→B→A regression passed');
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
