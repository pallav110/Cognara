/**
 * Measures how long the passage drawer takes to show the cited page.
 *
 * The reader's wait is: click the citation -> the document downloads ->
 * the page renders -> the highlight paints. This times each stage so a
 * regression is visible rather than inferred.
 *
 * Run with: node scripts/measure-drawer-latency.mjs
 */
import { chromium } from 'playwright';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const CHAT_ID = process.env.CHAT_ID || '30';

const browser = await chromium.launch();
const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
const loginRes = await context.request.post(`${API}/auth/login`, {
  data: { email: 'testadmin@testco.com', password: 'TestPass123!' },
  timeout: 60_000,
});
const { access_token: token } = await loginRes.json();
await context.addInitScript((t) => { localStorage.setItem('access_token', t); }, token);
await context.addInitScript(() => {
  localStorage.setItem('user', JSON.stringify({
    id: 1, email: 'testadmin@testco.com', roles: ['superadmin'],
    sidebar_permissions: ['admin_playground'], can_give_feedback: true,
    connections: [], has_onboarded: true,
  }));
});

const page = await context.newPage();

// Time the document download itself.
let downloadMs = null;
page.on('response', async (res) => {
  if (!/document-content|\/documents\/[^/]+\/content/.test(res.url())) return;
  const t0 = Date.now();
  try {
    await res.body();
    downloadMs = Date.now() - t0;
  } catch { /* the response may have been served from cache */ }
});

await page.goto(`${BASE}/chat/${CHAT_ID}`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(2500);

const chips = page.locator('button, [role="button"]').filter({ hasText: /pp\. 523.524/ });
const n = await chips.count();
if (!n) {
  console.log('no citation chip found');
  await browser.close();
  process.exit(1);
}

// Time from the click to the page canvas being on screen.
const t0 = Date.now();
await chips.nth(n - 1).scrollIntoViewIfNeeded();
await chips.nth(n - 1).click();

await page.waitForSelector('[aria-label="Cited passage"] canvas', { timeout: 60000 })
  .catch(() => {});
const firstPaintMs = Date.now() - t0;

// Time from the click to the highlight being painted.
await page.waitForFunction(() => {
  const inner = document.querySelector('[aria-label="Cited passage"]');
  const overlay = inner?.querySelector('div.pointer-events-none');
  return Boolean(overlay && overlay.children.length > 0);
}, null, { timeout: 60000 }).catch(() => {});
const highlightMs = Date.now() - t0;

const rects = await page.evaluate(() => {
  const inner = document.querySelector('[aria-label="Cited passage"]');
  const overlay = inner?.querySelector('div.pointer-events-none');
  return overlay ? overlay.children.length : 0;
});

console.log(JSON.stringify({
  documentDownloadMs: downloadMs,
  pageVisibleMs: firstPaintMs,
  highlightPaintedMs: highlightMs,
  highlightRects: rects,
}, null, 2));

await browser.close();
