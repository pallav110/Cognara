/**
 * Verifies that no react-pdf <Document>/<Page> can suspend.
 *
 * react-pdf defaults `suspense` to true. A suspending component throws a
 * promise, which unwinds to the nearest <Suspense> boundary -- and this app
 * has exactly one, at the route level. So a suspending PDF viewer replaces
 * the ENTIRE app with a full-screen "Loading…" spinner and remounts the
 * whole tree when the document resolves. That is the "the page reloads and
 * then the image appears" the reader reported.
 *
 * This checks the source of every file that renders react-pdf, plus loads
 * the real UI and asserts the chat column never blanks.
 */
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { chromium } from 'playwright';

const SRC = 'src';
const failures = [];
const passes = [];

/* ── 1. Source check: every <Document>/<Page> must set suspense={false} ── */
function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) { if (name !== 'node_modules') walk(p, out); }
    else if (p.endsWith('.jsx') || p.endsWith('.js')) {
      // Skip test files: their regex literals mention <Document>/<Page> as
      // text, not as real elements.
      if (/\.(test|spec|contract\.test)\.[jt]sx?$/.test(p)) continue;
      out.push(p);
    }
  }
  return out;
}

const offenders = [];
for (const file of walk(SRC)) {
  const text = readFileSync(file, 'utf8');
  // Find <Document ...> and <Page ...> opening tags and check for suspense.
  for (const tag of ['Document', 'Page']) {
    const re = new RegExp(`<${tag}\\b[^>]*>`, 'gs');
    let m;
    while ((m = re.exec(text)) !== null) {
      const opening = m[0];
      // A self-closing/opening tag for a *different* component with the
      // same prefix (e.g. <DocumentSourcesModal) is not react-pdf.
      if (new RegExp(`^<${tag}[A-Z]`).test(opening)) continue;
      if (!/suspense=\{false\}/.test(opening)) {
        offenders.push(`${file}: ${opening.replace(/\s+/g, ' ').slice(0, 120)}`);
      }
    }
  }
}
if (offenders.length) {
  failures.push(`react-pdf elements that can suspend:\n    ${offenders.join('\n    ')}`);
} else {
  passes.push('every react-pdf <Document>/<Page> sets suspense={false}');
}

/* ── 2. Runtime check: the chat column must never blank on a citation click ── */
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
await page.goto(`${BASE}/chat/${CHAT_ID}`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(2500);

// The route-level Suspense fallback is a full-screen "Loading…". Watch for
// it appearing at any point after a citation is clicked.
await page.evaluate(() => {
  window.__sawFallback = false;
  const obs = new MutationObserver(() => {
    const body = document.body.innerText || '';
    if (body.trim() === 'Loading…') window.__sawFallback = true;
  });
  obs.observe(document.body, { childList: true, subtree: true, characterData: true });
});

const chips = page.locator('button, [role="button"]').filter({ hasText: /pp\. 532.537/ });
const n = await chips.count();
if (!n) {
  failures.push('no citation chip found to click');
} else {
  await chips.nth(n - 1).scrollIntoViewIfNeeded();
  await chips.nth(n - 1).click();
  await page.waitForTimeout(3000);
  const sawFallback = await page.evaluate(() => window.__sawFallback);
  if (sawFallback) {
    failures.push('the route-level Suspense fallback flashed — the app remounted');
  } else {
    passes.push('no route-level Suspense fallback on a citation click');
  }
  const panel = await page.evaluate(() => {
    const inner = document.querySelector('[aria-label="Cited passage"]');
    const canvas = inner?.querySelector('canvas');
    return { hasCanvas: Boolean(canvas), text: (inner?.textContent || '').slice(0, 80) };
  });
  if (panel.hasCanvas) passes.push('the page canvas painted');
  else failures.push('the page canvas never painted');
}
await browser.close();

console.log('\n--- results ---');
for (const p of passes) console.log(`PASS  ${p}`);
for (const f of failures) console.log(`FAIL  ${f}`);
console.log(`\n${passes.length}/${passes.length + failures.length} checks passed`);
process.exit(failures.length ? 1 : 0);
