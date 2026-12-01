/**
 * DEV-ONLY browser verification for the citation -> PDF -> highlight flow.
 *
 * Runs the real `DocumentPdfViewer` (same code the drawer mounts) in a real
 * Chromium, against the real ingested Goodfellow PDF (777 pages, fetched from
 * public/__devharness/goodfellow.pdf), with the real stored Docling bboxes for
 * page 247. The only thing stubbed is the HTTP transport for
 * `/connections/dev-harness/document-content`, which is served from that local
 * file so no auth token has to be minted or printed.
 *
 * Run with:
 *   node scripts/verify-pdf-highlight.mjs
 *
 * Exits non-zero on the first failed assertion.
 */
import { chromium } from 'playwright';
import { fileURLToPath } from 'node:url';
import fs from 'node:fs';
import path from 'node:path';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
const PDF_PATH = path.join(ROOT, 'public/__devharness/goodfellow.pdf');
const PAGE_URL = process.env.HARNESS_URL || 'http://127.0.0.1:30036/__dev/pdf-harness.html';
const SHOT_DIR = process.env.SHOT_DIR || '/tmp/pdf-harness-shots';

let failures = 0;
const results = [];

function check(name, condition, detail = '') {
  const ok = Boolean(condition);
  if (!ok) failures += 1;
  results.push({ name, ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? `  — ${detail}` : ''}`);
  return ok;
}

const rectsOf = (page) =>
  page.evaluate(() =>
    Array.from(document.querySelectorAll('[data-highlight-rect]')).map((el) => ({
      kind: el.getAttribute('data-highlight-rect'),
      left: Number(el.getAttribute('data-rect-left')),
      top: Number(el.getAttribute('data-rect-top')),
      width: Number(el.getAttribute('data-rect-width')),
      height: Number(el.getAttribute('data-rect-height')),
    })),
  );

const statusOf = (page) =>
  page.evaluate(() => {
    const el = document.querySelector('[data-testid="highlight-status"]');
    return el ? { kind: el.getAttribute('data-highlight-kind'), text: el.textContent.trim() } : null;
  });

const pageBoxOf = (page) =>
  page.evaluate(() => {
    const wrap = document.querySelector('.react-pdf__Page');
    if (!wrap) return null;
    const r = wrap.getBoundingClientRect();
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  });

async function waitForStored(page) {
  await page.waitForFunction(
    () => {
      const el = document.querySelector('[data-testid="highlight-status"]');
      return el && el.getAttribute('data-highlight-kind') === 'stored';
    },
    { timeout: 60000 },
  );
}

async function main() {
  // The locally installed Playwright expects a headless-shell build that is not
  // present here; the full Chromium build that IS cached works fine, as does
  // /usr/bin/google-chrome. Prefer whichever exists.
  const candidates = [
    process.env.CHROME_PATH,
    path.join(process.env.HOME || '', '.cache/ms-playwright/chromium-1243/chrome-linux64/chrome'),
    '/usr/bin/google-chrome',
  ].filter(Boolean);
  const executablePath = candidates.find((p) => {
    try {
      return fs.existsSync(p);
    } catch {
      return false;
    }
  });
  console.log(`chromium: ${executablePath || '(playwright default)'}`);

  const browser = await chromium.launch({
    ...(executablePath ? { executablePath } : {}),
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  });
  const context = await browser.newContext({ viewport: { width: 1200, height: 900 } });
  const page = await context.newPage();

  const consoleErrors = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('pageerror', (err) => consoleErrors.push(`pageerror: ${err.message}`));

  // Serve the real PDF bytes on the real API path. No token, no network.
  await page.route('**/connections/dev-harness/document-content*', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/pdf',
      path: PDF_PATH,
    });
  });

  // `fetchDocumentPdfBlob` refuses to fetch without a token present (a real
  // product guard, left intact here). This placeholder satisfies that check
  // client-side only; the request it authorizes is intercepted above and never
  // leaves the browser. No credential is minted or read.
  await page.addInitScript(() => {
    try {
      localStorage.setItem('access_token', 'dev-harness-placeholder');
    } catch {
      /* storage may be unavailable; the check below will report it */
    }
  });

  console.log(`\n── loading ${PAGE_URL}`);
  await page.goto(PAGE_URL, { waitUntil: 'domcontentloaded' });

  // 1. Lifecycle terminates: the loading copy must disappear and a canvas appear.
  const loadingSeen = await page
    .locator('text=Loading document preview…')
    .isVisible()
    .catch(() => false);
  await page.waitForSelector('canvas', { timeout: 90000 });
  check('PDF renders to a canvas (loading terminates)', true, loadingSeen ? 'loading state shown then cleared' : '');
  check(
    'loading copy is gone once ready',
    !(await page.locator('text=Loading document preview…').isVisible().catch(() => false)),
  );

  // 2. Opens on the cited page, not page 1.
  const pageInputValue = await page.locator('input[aria-label="Current page number"]').inputValue();
  check('opens directly at the cited page', pageInputValue === '247', `input=${pageInputValue}`);

  // 3. Level 1: stored geometry paints rects and says so honestly.
  await waitForStored(page);
  const stored = await rectsOf(page);
  check('stored geometry paints highlight rects', stored.length >= 2, `${stored.length} rects`);
  const statusStored = await statusOf(page);
  check(
    'status copy is the exact-location wording',
    statusStored?.kind === 'stored' && statusStored.text.includes('Exact passage location'),
    JSON.stringify(statusStored),
  );

  // 4. Rects line up with the real page geometry, not just each other.
  //    Page 247 is 406.06 x 548.63 pt; the heading block spans y 393.78–404.34
  //    (BOTTOMLEFT), i.e. its top edge is 144.29 pt below the top of the page.
  const box = await pageBoxOf(page);
  const heading = stored.find((r) => r.kind === 'block');
  check('a block rect was produced', Boolean(heading));
  if (heading) {
    const scaleX = box.width / 406.06;
    const scaleY = box.height / 548.63;
    const expectedLeft = 10.805 * scaleX - 3; // padding from bboxToCssRect
    const expectedTop = (548.63 - 404.34495) * scaleY - 3;
    check(
      'rect left matches the stored x in page points',
      Math.abs(heading.left - expectedLeft) <= 3,
      `rect left ${heading.left}, expected ≈${expectedLeft.toFixed(1)}`,
    );
    check(
      'rect top matches the stored y in page points',
      Math.abs(heading.top - expectedTop) <= 3,
      `rect top ${heading.top}, expected ≈${expectedTop.toFixed(1)}`,
    );
    check(
      'rect lies fully inside the rendered page',
      heading.left >= -4 && heading.top >= -4 && heading.left + heading.width <= box.width + 4,
      `rect ${heading.left}+${heading.width} vs page ${Math.round(box.width)}`,
    );
  }

  await page.screenshot({ path: path.join(SHOT_DIR, '01-stored.png') });

  // 5. Re-clicking the citation repaints without duplicating overlays.
  const beforeReclick = stored.length;
  await page.click('[data-testid="reclick"]');
  await page.waitForTimeout(600);
  const afterReclick = (await rectsOf(page)).length;
  check(
    're-click does not duplicate highlight overlays',
    afterReclick === beforeReclick,
    `${beforeReclick} -> ${afterReclick}`,
  );

  // 6. Zooming rescales the rects in step with the page.
  const zoomBefore = await pageBoxOf(page);
  await page.click('button[aria-label="Zoom in"]');
  await page.waitForFunction(
    (w) => {
      const el = document.querySelector('.react-pdf__Page');
      return el && Math.abs(el.getBoundingClientRect().width - w) > 20;
    },
    Math.round(zoomBefore.width),
    { timeout: 20000 },
  );
  await page.waitForTimeout(500);
  const zoomAfter = await pageBoxOf(page);
  const rectsAfterZoom = await rectsOf(page);
  const scale = zoomAfter.width / zoomBefore.width;
  const headingAfter = rectsAfterZoom.find((r) => r.kind === 'block');
  check(
    'highlight survives zoom and rescales with the page',
    rectsAfterZoom.length === stored.length &&
      headingAfter &&
      Math.abs(headingAfter.left - Math.round(heading.left * scale)) <= 4,
    `scale ${scale.toFixed(3)}, rect left ${headingAfter?.left} vs ${Math.round(heading.left * scale)}`,
  );
  await page.click('button[title="Reset zoom (0)"]');
  await page.waitForTimeout(400);

  // 7. Resizing the panel reflows the page and keeps the highlight attached.
  await page.click('[data-testid="resize"]');
  await page.waitForFunction(
    (w) => {
      const el = document.querySelector('.react-pdf__Page');
      return el && Math.abs(el.getBoundingClientRect().width - w) > 10;
    },
    Math.round(box.width),
    { timeout: 20000 },
  );
  await page.waitForTimeout(500);
  const resized = await pageBoxOf(page);
  const rectsResized = await rectsOf(page);
  const resizedHeading = rectsResized.find((r) => r.kind === 'block');
  const resizeScale = resized.width / box.width;
  check(
    'highlight stays aligned after the panel is resized',
    rectsResized.length === stored.length &&
      resizedHeading &&
      Math.abs(resizedHeading.left - Math.round(heading.left * resizeScale)) <= 4,
    `${rectsResized.length} rects, left ${resizedHeading?.left} vs ${Math.round(heading.left * resizeScale)}`,
  );
  await page.click('[data-testid="resize"]');
  await page.waitForTimeout(400);

  // 8. Level 2: no stored geometry -> measured from the real text layer.
  await page.click('[data-testid="mode-text"]');
  await page.waitForFunction(
    () => {
      const el = document.querySelector('[data-testid="highlight-status"]');
      return el && el.getAttribute('data-highlight-kind') === 'text';
    },
    { timeout: 30000 },
  );
  const textRects = await rectsOf(page);
  check('text-layer matching paints rects', textRects.length > 0, `${textRects.length} rects`);
  check('text-layer rects are all inside the page', textRects.every((r) => r.top >= -2 && r.left >= -2));
  await page.screenshot({ path: path.join(SHOT_DIR, '02-text-layer.png') });

  // 9. Level 3: nothing findable -> no rect at all, excerpt instead.
  await page.click('[data-testid="mode-excerpt"]');
  await page.waitForFunction(
    () => {
      const el = document.querySelector('[data-testid="highlight-status"]');
      return el && el.getAttribute('data-highlight-kind') === 'excerpt';
    },
    { timeout: 30000 },
  );
  const excerptRects = await rectsOf(page);
  check('unpinned passage draws no false highlight', excerptRects.length === 0, `${excerptRects.length} rects`);
  check(
    'unpinned passage shows the excerpt and says so',
    await page.locator('text=Cited passage').isVisible(),
  );
  await page.screenshot({ path: path.join(SHOT_DIR, '03-excerpt.png') });

  // 10. No citation -> no highlight chrome at all.
  await page.click('[data-testid="mode-none"]');
  await page.waitForTimeout(1200);
  check('no citation means no highlight status chip', (await statusOf(page)) === null);
  check('no citation means no rects', (await rectsOf(page)).length === 0);

  // 11. Back to stored, then confirm the same viewer still works (no stuck state).
  await page.click('[data-testid="mode-stored"]');
  await waitForStored(page);
  check('returning to stored geometry repaints', (await rectsOf(page)).length >= 2);
  await page.screenshot({ path: path.join(SHOT_DIR, '04-back-to-stored.png') });

  // 12. A narrow panel: the page must fit the space it has, and the highlight
  //     must still be drawn on the page rather than pushed out of the scroll box.
  await page.setViewportSize({ width: 360, height: 780 });
  await page.click('[data-testid="width-narrow"]');
  await page.waitForTimeout(800);
  const narrowBox = await pageBoxOf(page);
  const narrowPanel = await page.evaluate(() => {
    const el = document.querySelector('[data-testid="panel"]');
    return el ? el.getBoundingClientRect().width : 0;
  });
  check(
    'on a narrow panel the page fits the available width',
    narrowBox && narrowPanel > 0 && narrowBox.width <= narrowPanel + 1,
    `page ${Math.round(narrowBox?.width || 0)}px in panel ${Math.round(narrowPanel)}px`,
  );
  const narrowRects = await rectsOf(page);
  check(
    'the highlight is still drawn after the panel narrows',
    narrowRects.length >= 2 &&
      narrowRects.every((r) => r.left >= -4 && r.left + r.width <= narrowBox.width + 4),
    `${narrowRects.length} rects inside ${Math.round(narrowBox?.width || 0)}px`,
  );
  await page.screenshot({ path: path.join(SHOT_DIR, '05-narrow.png') });
  await page.setViewportSize({ width: 1200, height: 900 });
  await page.waitForTimeout(500);

  // 13. A real error path terminates too: fail the fetch and require Retry.
  const errContext = await browser.newContext({ viewport: { width: 1200, height: 900 } });
  const errPage = await errContext.newPage();
  await errPage.addInitScript(() => {
    try {
      localStorage.setItem('access_token', 'dev-harness-placeholder');
    } catch {
      /* ignore */
    }
  });
  await errPage.route('**/connections/dev-harness/document-content*', (route) =>
    route.fulfill({ status: 500, body: 'boom' }),
  );
  await errPage.goto(PAGE_URL, { waitUntil: 'domcontentloaded' });
  // `locator.isVisible()` returns immediately and ignores its timeout, so wait
  // for the state explicitly instead of sampling too early.
  const errVisible = await errPage
    .locator('text=Could not load preview')
    .waitFor({ state: 'visible', timeout: 30000 })
    .then(() => true)
    .catch(() => false);
  check('a failed fetch shows a finite error state with Retry', errVisible);
  check(
    'the error state offers Retry',
    (await errPage.locator('button:has-text("Retry")').count()) === 1,
  );
  check(
    'the error state surfaces the real failure, not a generic spinner',
    (await errPage.locator('text=HTTP 500').count()) === 1,
  );
  check(
    'the loading spinner is not left running after an error',
    !(await errPage.locator('text=Loading document preview…').isVisible().catch(() => false)),
  );
  await errContext.close();

  // 13. No uncaught page errors from the component under test.
  const relevantErrors = consoleErrors.filter(
    (e) => !/Failed to load resource|500 \(Internal Server Error\)|net::ERR/.test(e),
  );
  check('no uncaught runtime errors', relevantErrors.length === 0, relevantErrors.slice(0, 3).join(' | '));

  await browser.close();

  const passed = results.filter((r) => r.ok).length;
  console.log(`\n${passed}/${results.length} checks passed`);
  console.log(`screenshots: ${SHOT_DIR}`);
  process.exit(failures ? 1 : 0);
}

main().catch((err) => {
  console.error('HARNESS ERROR', err);
  process.exit(2);
});
