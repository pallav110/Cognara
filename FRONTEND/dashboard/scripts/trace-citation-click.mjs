/**
 * Traces what happens when a citation pill is clicked, frame by frame.
 *
 * The reader reports that clicking an inline citation pill "reloads the page
 * and then the image appears". This records every network request, every
 * navigation and every console message from the click onwards, so the
 * reload can be attributed to something specific rather than guessed at.
 *
 * Run with: node scripts/trace-citation-click.mjs
 */
import { chromium } from 'playwright';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const CHAT_ID = process.env.CHAT_ID || '37';
const CITE_RE = new RegExp(process.env.CITE_RE || 'pp\\. 532.537');
const outDir = process.env.SHOT_DIR || '/tmp/ui-fix';
mkdirSync(outDir, { recursive: true });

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

const events = [];
let t0 = Date.now();
const stamp = () => String(Date.now() - t0).padStart(6, ' ');

page.on('request', (req) => {
  const url = req.url();
  if (!url.includes('localhost:8002')) return;
  events.push({ t: stamp(), kind: 'request', method: req.method(), url: url.replace(API, '') });
});
page.on('response', async (res) => {
  const url = res.url();
  if (!url.includes('localhost:8002')) return;
  events.push({ t: stamp(), kind: 'response', status: res.status(), url: url.replace(API, '') });
});
page.on('framenavigated', (frame) => {
  if (frame !== page.mainFrame()) return;
  events.push({ t: stamp(), kind: 'NAVIGATION', url: frame.url().replace(BASE, '') });
});
page.on('console', (m) => {
  const text = m.text();
  if (/reload|Location|refresh|navigat/i.test(text)) {
    events.push({ t: stamp(), kind: 'console', text: text.slice(0, 160) });
  }
});
page.on('pageerror', (e) => {
  events.push({ t: stamp(), kind: 'pageerror', text: e.message.slice(0, 200) });
});

await page.goto(`${BASE}/chat/${CHAT_ID}`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(3000);

events.length = 0;
t0 = Date.now();
events.push({ t: stamp(), kind: 'MARK', text: '--- clicking the citation pill ---' });

const chips = page.locator('button, [role="button"]').filter({ hasText: CITE_RE });
const n = await chips.count();
if (!n) {
  console.log('no chip found');
  await browser.close();
  process.exit(1);
}
await chips.nth(n - 1).scrollIntoViewIfNeeded();
await chips.nth(n - 1).click();

// A frame every 400ms, so the sequence is visible.
for (let i = 0; i < 25; i += 1) {
  await page.waitForTimeout(400);
  const state = await page.evaluate(() => {
    const panel = document.querySelector('[aria-label="Document passage"]');
    const canvas = document.querySelector('[aria-label="Cited passage"] canvas');
    const overlay = document.querySelector('[aria-label="Cited passage"] div.pointer-events-none');
    return {
      panel: Boolean(panel),
      canvas: Boolean(canvas),
      rects: overlay ? overlay.children.length : 0,
      scrollY: Math.round(window.scrollY),
      mainScrollTop: Math.round(document.querySelector('.responsive-main')?.scrollTop || 0),
      docHeight: document.documentElement.scrollHeight,
    };
  });
  events.push({ t: stamp(), kind: 'frame', ...state });
  await page.screenshot({ path: join(outDir, `click-frame-${String(i).padStart(2, '0')}.png`) });
}

console.log('\n--- timeline ---');
for (const e of events) {
  if (e.kind === 'frame') {
    console.log(`${e.t}ms FRAME panel=${e.panel} canvas=${e.canvas} rects=${e.rects} scrollY=${e.scrollY} mainScrollTop=${e.mainScrollTop}`);
  } else if (e.kind === 'request') {
    console.log(`${e.t}ms REQ  ${e.method} ${e.url}`);
  } else if (e.kind === 'response') {
    console.log(`${e.t}ms RES  ${e.status} ${e.url}`);
  } else {
    console.log(`${e.t}ms ${e.kind.toUpperCase()} ${e.text || e.url}`);
  }
}

await browser.close();
