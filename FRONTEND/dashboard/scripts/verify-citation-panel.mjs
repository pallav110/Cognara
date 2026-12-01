/**
 * Verifies the citation side-panel behaviour end to end, in one pass:
 *
 *   1. The chat column scrolls before the drawer is opened.
 *   2. The panel is viewport-height and does NOT inflate the document.
 *   3. Exactly one page fills the panel (the runway holds full-width pages).
 *   4. The chat column still scrolls with the panel open.
 *   5. The passage highlight is painted from the stored geometry.
 *   6. No React hydration warning about a <div> inside a <p>.
 *   7. The panel header shows the shortened document name.
 *
 * Requires the dev server on :30036 and the API on :8002.
 *
 * Run with: node scripts/verify-citation-panel.mjs
 */
import { chromium } from 'playwright';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const CHAT_ID = process.env.CHAT_ID || '30';
const CITE_RE = process.env.CITE_RE || /pp\. 523.524/;
const outDir = process.env.SHOT_DIR || '/tmp/ui-fix';
mkdirSync(outDir, { recursive: true });

const results = [];
function check(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log(`${pass ? 'PASS' : 'FAIL'}  ${name}${detail ? `  — ${detail}` : ''}`);
}

const browser = await chromium.launch();
const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });

const loginRes = await context.request.post(`${API}/auth/login`, {
  data: { email: 'testadmin@testco.com', password: 'TestPass123!' },
  // The first login after an API restart pays the cold-start cost.
  timeout: 60_000,
});
if (!loginRes.ok()) {
  console.error(`login failed: ${loginRes.status()} ${await loginRes.text()}`);
  process.exit(2);
}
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

const hydrationWarnings = [];
page.on('console', (m) => {
  const text = m.text();
  if (/cannot be a descendant of|hydration|hydrated/i.test(text)) hydrationWarnings.push(text);
});
page.on('pageerror', (e) => hydrationWarnings.push(`pageerror: ${e.message}`));

await page.goto(`${BASE}/chat/${CHAT_ID}`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(2500);

const scroller = '.responsive-main';

// ── 1. Baseline: the chat column scrolls before the drawer is opened ────────
const before = await page.evaluate((sel) => {
  // There can be several `.responsive-main` elements; only the live one
  // has scrollable content.
  const els = [...document.querySelectorAll(sel)].filter(
    (el) => el.scrollHeight > el.clientHeight + 5,
  );
  if (!els.length) {
    const any = document.querySelector(sel);
    return { found: false, scrollHeight: any?.scrollHeight, clientHeight: any?.clientHeight };
  }
  const el = els[0];
  el.scrollTop = 400;
  return { found: true, scrollTop: el.scrollTop, scrollHeight: el.scrollHeight };
}, scroller);
check(
  'chat column scrolls (drawer closed)',
  Boolean(before?.found) && before?.scrollTop > 0,
  JSON.stringify(before),
);

// ── Open the citation drawer ────────────────────────────────────────────────
const chips = page.locator('button, [role="button"]').filter({ hasText: CITE_RE });
const chipCount = await chips.count();
if (!chipCount) {
  check('citation chip found', false, `no chip matching ${CITE_RE}`);
} else {
  await chips.nth(chipCount - 1).scrollIntoViewIfNeeded();
  await chips.nth(chipCount - 1).click();
}
await page.waitForSelector('[aria-label="Cited pages"]', { timeout: 30000 }).catch(() => {});
await page.waitForTimeout(14000);

// ── 2. The panel is viewport-height and does not inflate the document ───────
const panel = await page.evaluate(() => {
  const el = document.querySelector('[aria-label="Document passage"]');
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return { height: Math.round(r.height), top: Math.round(r.top), viewport: window.innerHeight };
});
check(
  'panel height == viewport height (does not inflate the page)',
  Boolean(panel) && Math.abs(panel.height - panel.viewport) <= 4,
  JSON.stringify(panel),
);

// ── 3. One page fills the panel ────────────────────────────────────────────
const runway = await page.evaluate(() => {
  const el = document.querySelector('[aria-label="Cited pages"]');
  if (!el) return null;
  const rr = el.getBoundingClientRect();
  // Page offsets are measured from the runway's own left edge: the runway
  // scrolls horizontally, so viewport x would not say what is visible.
  const kids = [...el.children].map((c) => {
    const r = c.getBoundingClientRect();
    return {
      w: Math.round(r.width),
      relLeft: Math.round(r.left - rr.left),
      relRight: Math.round(r.right - rr.left),
    };
  });
  return { runwayWidth: Math.round(rr.width), kids };
});
const firstFills = runway && runway.kids.length
  && Math.abs(runway.kids[0].w - runway.runwayWidth) <= 2
  && Math.abs(runway.kids[0].relLeft) <= 2;
check(
  'first page fills the runway width (one enlarged page at a time)',
  Boolean(firstFills),
  JSON.stringify(runway),
);

const visiblePages = runway
  ? runway.kids.filter((k) => k.relRight > 0 && k.relLeft < runway.runwayWidth).length
  : 0;
check(
  'exactly one page visible in the runway',
  visiblePages === 1,
  `visible=${visiblePages} of ${runway?.kids?.length}`,
);

// ── 4. The chat column still scrolls with the panel open ───────────────────
const after = await page.evaluate((sel) => {
  const els = [...document.querySelectorAll(sel)].filter(
    (el) => el.scrollHeight > el.clientHeight + 5,
  );
  if (!els.length) return { found: false };
  const el = els[0];
  // Scroll to a known position first: the column may already be parked at
  // the bottom, where "+600" would be a no-op.
  el.scrollTop = 0;
  const reset = el.scrollTop;
  el.scrollTop = 600;
  return { found: true, reset, after: el.scrollTop, moved: el.scrollTop > reset };
}, scroller);
check(
  'chat column still scrolls with the drawer open',
  Boolean(after?.moved),
  JSON.stringify(after),
);

// ── 5. The highlight is painted ────────────────────────────────────────────
const hl = await page.evaluate(() => {
  const inner = document.querySelector('[aria-label="Cited passage"]');
  const overlay = inner?.querySelector('div.pointer-events-none');
  const kids = overlay ? [...overlay.children] : [];
  return {
    rectCount: kids.length,
    rects: kids.map((d) => {
      const r = d.getBoundingClientRect();
      return { w: Math.round(r.width), h: Math.round(r.height) };
    }),
  };
});
check(
  'passage highlight is painted from stored geometry',
  hl.rectCount > 0 && hl.rects.every((r) => r.w > 4 && r.h > 4),
  `${hl.rectCount} rect(s)`,
);

// ── 6. No hydration warning about a <div> inside a <p> ──────────────────────
const divInP = hydrationWarnings.filter((w) => /cannot be a descendant of <p>/i.test(w));
check(
  'no <div>-inside-<p> hydration warning',
  divInP.length === 0,
  divInP.length ? divInP[0].slice(0, 160) : 'none',
);

// ── 7. The panel header shows the shortened document name ──────────────────
const headerName = await page.evaluate(() => {
  const el = document.querySelector('[aria-label="Document passage"]');
  const title = el?.querySelector('p[title]');
  return title ? { text: title.textContent.trim(), title: title.getAttribute('title') } : null;
});
check(
  'panel header shows a shortened document name',
  Boolean(headerName?.text) && !/^doc_intel_/.test(headerName.text),
  JSON.stringify(headerName),
);

await page.locator('[aria-label="Document passage"]').screenshot({ path: join(outDir, 'verify-panel.png') });
await page.screenshot({ path: join(outDir, 'verify-full.png') });

const failed = results.filter((r) => !r.pass);
console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
if (failed.length) {
  console.log('failed:', failed.map((f) => f.name).join(', '));
  process.exitCode = 1;
}
await browser.close();
