/**
 * Verifies the SQL console's table preview renders rows.
 *
 * The endpoint answers with `{ data, columns, page, limit, total_rows,
 * total_pages }` and no `success` flag, but the client checked
 * `if (data.success)` -- so the request succeeded and the preview still
 * showed "Failed to fetch data". This checks that rows actually render.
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
page.on('console', (m) => {
  if (m.type() === 'error' && /fetching table data/i.test(m.text())) {
    failures.push('the table preview reported an error');
  }
});
await page.goto(`${BASE}/sql`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(5000);

const state = await page.evaluate(() => {
  const tables = document.querySelectorAll('table');
  let rows = 0;
  let headers = [];
  for (const t of tables) {
    const body = t.querySelectorAll('tbody tr');
    if (body.length > rows) {
      rows = body.length;
      headers = [...t.querySelectorAll('thead th')].map((h) => h.textContent.trim());
    }
  }
  const body = document.body.innerText || '';
  return {
    tables: tables.length,
    rows,
    headers: headers.slice(0, 6),
    saysFailed: /Failed to fetch data/i.test(body),
  };
});
if (state.rows > 0) passes.push(`the table preview rendered ${state.rows} rows`);
else failures.push('the table preview rendered no rows');
if (state.headers.length) passes.push(`columns: ${state.headers.join(', ')}`);
if (!state.saysFailed) passes.push('no "Failed to fetch data" message');

await browser.close();
const out = [
  ...passes.map((p) => `PASS  ${p}`),
  ...failures.map((f) => `FAIL  ${f}`),
  '',
  `${passes.length}/${passes.length + failures.length} checks passed`,
].join('\n');
writeFileSync('/tmp/sqlpreview.txt', out + '\n');
console.log(out);
process.exit(failures.length ? 1 : 0);
