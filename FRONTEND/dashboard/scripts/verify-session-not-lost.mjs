/**
 * Verifies that a slow API does not log the user out.
 *
 * The reader's dev console showed "Session validation timed out; clearing
 * local session" and they landed on the login page. The API's first request
 * after a restart takes ~27s (model imports + pool warm-up), which is
 * longer than the probe's budget, and the timeout path called logout() on a
 * perfectly valid token.
 *
 * This simulates the slow API: /auth/me never answers within the budget,
 * and the app must keep the session.
 */
import { chromium } from 'playwright';
import { writeFileSync } from 'node:fs';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';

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
const failures = [];
const passes = [];

// Make /auth/me hang, the way a cold API does.
await page.route('**/auth/me', async (route) => {
  await new Promise((r) => setTimeout(r, 45_000));
  await route.abort();
});

const warnings = [];
page.on('console', (m) => {
  const t = m.text();
  if (/Session validation timed out/i.test(t)) warnings.push(t);
});

await page.goto(`${BASE}/chat/37`, { waitUntil: 'domcontentloaded', timeout: 30000 });
// Wait past the (new) 30s budget so the timeout path actually runs.
await page.waitForTimeout(34_000);

const state = await page.evaluate(() => ({
  token: localStorage.getItem('access_token'),
  user: localStorage.getItem('user'),
  onLoginPage: /\/login/i.test(window.location.pathname),
  path: window.location.pathname,
}));

if (state.token) passes.push('the access token survived the timeout');
else failures.push('the access token was cleared by the timeout');
if (state.user) passes.push('the stored user survived the timeout');
else failures.push('the stored user was cleared by the timeout');
if (!state.onLoginPage) passes.push('the app did not bounce to the login page');
else failures.push('the app bounced to the login page');

const cleared = warnings.some((w) => /clearing local session/i.test(w));
if (!cleared) passes.push('nothing said it was clearing the local session');
else failures.push('it still says it is clearing the local session');

await browser.close();
const out = [
  ...passes.map((p) => `PASS  ${p}`),
  ...failures.map((f) => `FAIL  ${f}`),
  '',
  `warnings seen: ${warnings.length ? warnings.join(' | ') : '(none)'}`,
  '',
  `${passes.length}/${passes.length + failures.length} checks passed`,
].join('\n');
writeFileSync('/tmp/session.txt', out + '\n');
console.log(out);
process.exit(failures.length ? 1 : 0);
