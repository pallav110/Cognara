/**
 * Opens a reloaded chat, clicks a citation and checks the passage drawer
 * still opens on the cited page with the highlight painted.
 *
 * This is the "reload the page and the evidence is still there" check, in
 * the browser rather than through the API.
 *
 * Run with: node scripts/verify-reloaded-drawer.mjs
 */
import { chromium } from 'playwright';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const CHAT_ID = process.env.CHAT_ID || '30';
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
await page.goto(`${BASE}/chat/${CHAT_ID}`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(2500);

// Every citation chip in the reloaded chat.
const chips = page.locator('button, [role="button"]').filter({ hasText: /^[^]*pp\.\s*\d+/ });
const count = await chips.count();
console.log(`citation chips in the reloaded chat: ${count}`);
if (!count) {
  console.log('FAIL  no citation chip found in the reloaded chat');
  await browser.close();
  process.exit(1);
}

await chips.nth(count - 1).scrollIntoViewIfNeeded();
await chips.nth(count - 1).click();
await page.waitForSelector('[aria-label="Cited passage"]', { timeout: 30000 }).catch(() => {});
await page.waitForTimeout(4000);

const state = await page.evaluate(() => {
  const inner = document.querySelector('[aria-label="Cited passage"]');
  const overlay = inner?.querySelector('div.pointer-events-none');
  const canvas = inner?.querySelector('canvas');
  const panel = document.querySelector('[aria-label="Document passage"]');
  const header = panel?.querySelector('p[title]');
  const pager = [...(panel?.querySelectorAll('span') || [])]
    .map((s) => s.textContent.trim())
    .find((t) => /^p\.\s*\d+\s+of\s*\d+$/.test(t));
  return {
    panelOpen: Boolean(panel),
    canvasPresent: Boolean(canvas),
    highlightRects: overlay ? overlay.children.length : 0,
    header: header?.textContent.trim() || null,
    pager: pager || null,
    passageText: (inner?.textContent || '').slice(0, 90).replace(/\s+/g, ' ').trim(),
  };
});

await page.screenshot({ path: join(outDir, 'reloaded-drawer.png') });

const checks = [
  ['the passage panel opens on a reloaded chat', state.panelOpen, null],
  ['the cited page renders', state.canvasPresent, null],
  ['the highlight is painted after a reload', state.highlightRects > 0, `${state.highlightRects} rect(s)`],
  ['the header names the document', Boolean(state.header), state.header],
  ['the pager shows the cited page', Boolean(state.pager), state.pager],
  ['the extracted passage is shown', state.passageText.length > 20, state.passageText],
];

let failed = 0;
console.log('');
for (const [name, pass, detail] of checks) {
  console.log(`${pass ? 'PASS' : 'FAIL'}  ${name}${detail ? `  — ${detail}` : ''}`);
  if (!pass) failed += 1;
}
console.log(`\n${checks.length - failed}/${checks.length} checks passed`);
await browser.close();
if (failed) process.exitCode = 1;
