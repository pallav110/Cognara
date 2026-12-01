/**
 * Reproduces the "Maximum update depth exceeded" error the reader's dev
 * console showed, and reports which page and which interaction triggers it.
 *
 * The error is a React render-loop: a state update inside an effect that
 * depends on a value the update itself changes. The chat's citation click
 * and the passage drawer are the interactions the reader was performing
 * when it appeared.
 */
import { chromium } from 'playwright';
import { writeFileSync } from 'node:fs';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const CHAT_ID = process.env.CHAT_ID || '37';

const browser = await chromium.launch();
const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
const loginRes = await context.request.post(`${API}/auth/login`, {
  data: { email: 'testadmin@testco.com', password: 'TestPass123!' }, timeout: 60_000,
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
const errors = [];
page.on('console', (m) => {
  const t = m.text();
  if (/Maximum update depth/i.test(t)) {
    errors.push(t.split('\n').slice(0, 12).join('\n'));
  }
});
page.on('pageerror', (e) => {
  if (/Maximum update depth/i.test(e.message)) errors.push('pageerror: ' + e.message);
});

await page.goto(`${BASE}/chat/${CHAT_ID}`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(3000);
const afterLoad = errors.length;

// Open a citation drawer.
const chips = page.locator('button, [role="button"]').filter({ hasText: /pp\./ });
const n = await chips.count();
if (n) {
  await chips.nth(n - 1).scrollIntoViewIfNeeded();
  await chips.nth(n - 1).click();
  await page.waitForTimeout(3000);
}
const afterClick = errors.length;

// The render loop lived on the sources list: a query result destructured
// with an inline `= []` default produced a new array on every render,
// which re-triggered the effects that depend on it. Walk every page that
// renders a connection list.
for (const p of ['/sources', '/settings', '/dashboards/all']) {
  const probe = await context.newPage();
  const pageErrors = [];
  probe.on('console', (m) => {
    if (/Maximum update depth/i.test(m.text())) pageErrors.push(p);
  });
  try {
    await probe.goto(`${BASE}${p}`, { waitUntil: 'networkidle', timeout: 30000 });
    await probe.waitForTimeout(4000);
  } catch (e) { /* navigation error is reported by the console check */ }
  if (pageErrors.length) errors.push(`render loop on ${p}`);
  await probe.close();
}
const afterPages = errors.length;

// Page through the drawer.
for (let i = 0; i < 3; i += 1) {
  await page.keyboard.press('ArrowRight');
  await page.waitForTimeout(700);
}
const afterArrows = errors.length;

// Close and reopen.
await page.keyboard.press('Escape');
await page.waitForTimeout(1000);
if (n) {
  await chips.nth(n - 1).scrollIntoViewIfNeeded();
  await chips.nth(n - 1).click();
  await page.waitForTimeout(2000);
}
const afterReopen = errors.length;

await browser.close();
const out = [
  `after page load:      ${afterLoad}`,
  `after other pages:    ${afterPages}`,
  `after citation click: ${afterClick}`,
  `after arrow paging:   ${afterArrows}`,
  `after close + reopen: ${afterReopen}`,
  '',
  errors.length ? 'TRIGGERS:\n' + errors.join('\n---\n') : 'no "Maximum update depth exceeded" error',
].join('\n');
writeFileSync('/tmp/update_depth.txt', out + '\n');
console.log(out);
process.exit(errors.length ? 1 : 0);
