/**
 * Loads each page of the app and reports every console error/warning.
 *
 * The reader's dev console showed: "Invalid DOM property 'class'",
 * "Invalid DOM property 'stroke-linecap'", "Maximum update depth exceeded",
 * plus CORS errors and session-validation timeouts. This reproduces them
 * against the running app so each one can be traced to its source.
 */
import { chromium } from 'playwright';
import { writeFileSync } from 'node:fs';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const PAGES = (process.env.PAGES || '/chat/37,/settings,/sources,/dashboards/all,/sql').split(',');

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

const report = [];
for (const p of PAGES) {
  const page = await context.newPage();
  const msgs = [];
  page.on('console', (m) => {
    const t = m.type();
    if (t === 'error' || t === 'warning') {
      const text = m.text();
      // Collapse React's component stack into a single line.
      msgs.push({ type: t, text: text.split('\n').slice(0, 4).join(' | ').slice(0, 400) });
    }
  });
  page.on('pageerror', (e) => msgs.push({ type: 'pageerror', text: e.message.slice(0, 300) }));
  try {
    await page.goto(`${BASE}${p}`, { waitUntil: 'networkidle', timeout: 30000 });
    await page.waitForTimeout(2500);
  } catch (e) {
    msgs.push({ type: 'navigation', text: String(e).slice(0, 200) });
  }
  report.push({ page: p, messages: msgs });
  await page.close();
}
await browser.close();

const out = report.map((r) => {
  const lines = [`=== ${r.page} — ${r.messages.length} message(s)`];
  for (const m of r.messages) lines.push(`  [${m.type}] ${m.text}`);
  return lines.join('\n');
}).join('\n\n');
writeFileSync('/tmp/console_report.txt', out + '\n');
console.log(out);
