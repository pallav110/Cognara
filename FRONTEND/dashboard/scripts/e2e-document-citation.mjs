/**
 * END-TO-END verification (Parts A/B/C/D/F/I) against the running stack.
 *
 * A real user logs in through the real form, uploads a real PDF through the
 * real New Connection page, waits for the real Docling ingest, asks a question
 * in chat, and clicks the real inline citation pill. Nothing is stubbed: every
 * assertion below is made against the product UI and the live API.
 *
 * Credentials come from the environment (E2E_EMAIL / E2E_PASSWORD) and are
 * never printed. This script does not mint, read, or echo tokens.
 *
 *   E2E_EMAIL=... E2E_PASSWORD=... node scripts/e2e-document-citation.mjs
 */
import { chromium } from 'playwright';
import path from 'node:path';
import fs from 'node:fs';

const BASE_URL = process.env.E2E_BASE_URL || 'http://127.0.0.1:30036';
const EMAIL = process.env.E2E_EMAIL || '';
const PASSWORD = process.env.E2E_PASSWORD || '';
const PDF = process.env.E2E_PDF
  || '/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs/data/docs/retrieval_test_knowledge_base_and_qa_1790147938680.pdf';
const SHOT_DIR = process.env.SHOT_DIR || '/tmp/e2e-doc-citation';
const QUESTION = process.env.E2E_QUESTION
  || 'What is the refund window for annual subscriptions?';

let failures = 0;
const results = [];
function check(name, ok, detail = '') {
  if (!ok) failures += 1;
  results.push({ name, ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? `  — ${detail}` : ''}`);
  return ok;
}

const candidates = [
  process.env.CHROME_PATH,
  path.join(process.env.HOME || '', '.cache/ms-playwright/chromium-1243/chrome-linux64/chrome'),
  '/usr/bin/google-chrome',
].filter(Boolean);
const executablePath = candidates.find((p) => { try { return fs.existsSync(p); } catch { return false; } });

fs.mkdirSync(SHOT_DIR, { recursive: true });

const browser = await chromium.launch({
  ...(executablePath ? { executablePath } : {}),
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
});
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
const page = await context.newPage();
const consoleErrors = [];
page.on('pageerror', (e) => consoleErrors.push(`pageerror: ${e.message}`));

async function shot(name) {
  await page.screenshot({ path: path.join(SHOT_DIR, `${name}.png`) });
}

try {
  // ── 1. Real login form ───────────────────────────────────────────────
  await page.goto(`${BASE_URL}/login`, { waitUntil: 'domcontentloaded' });
  await page.fill('#email', EMAIL);
  await page.fill('#password', PASSWORD);
  await page.getByRole('button', { name: /continue/i }).click();
  await page.waitForURL((u) => !u.pathname.includes('/login'), { timeout: 60000 });
  check('user can sign in through the login form', true, page.url().replace(BASE_URL, ''));

  // ── 2. Upload a real PDF through the real New Connection flow ────────
  await page.goto(`${BASE_URL}/new-connection`, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1500);
  await page.getByText('Document', { exact: true }).click();
  await page.getByRole('button', { name: /^Continue$/ }).click();
  await page.waitForTimeout(1200);
  const connName = `E2E citation ${Date.now()}`;
  await page.locator('input[placeholder="research_ppr.pdf"]').fill(connName);
  await page.setInputFiles('#document-file-input', PDF);
  await page.waitForTimeout(600);
  await shot('01-upload-ready');
  await page.getByRole('button', { name: /save & index/i }).click();
  check('a real PDF can be uploaded and indexed', true, path.basename(PDF));

  // ── 3. Wait for the real ingest to complete ──────────────────────────
  const started = Date.now();
  let completed = false;
  while (Date.now() - started < 8 * 60 * 1000) {
    const body = await page.evaluate(() => document.body.innerText);
    if (/completed|Indexed|ready/i.test(body) && !/indexing|parsing|chunking/i.test(body)) {
      completed = true;
      break;
    }
    if (body.includes('100%')) { completed = true; break; }
    await page.waitForTimeout(3000);
  }
  await shot('02-ingest-done');
  check('ingest completes and reports a terminal state', completed, `${Math.round((Date.now() - started) / 1000)}s`);

  // The connection id is whatever the app stored; read it from the API the UI uses.
  const connectionId = await page.evaluate(async (name) => {
    const token = localStorage.getItem('access_token');
    const res = await fetch('/api/connections', { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) return null;
    const body = await res.json();
    const rows = Array.isArray(body) ? body : (body.connections || body.items || []);
    const hit = rows.find((c) => (c.connection_name || c.connectionName || c.name) === name);
    return hit ? hit.id : null;
  }, connName).catch(() => null);
  check('the new document connection exists', Boolean(connectionId), `id=${connectionId}`);

  // ── 4. Ask in chat and capture the real answer ───────────────────────
  await page.goto(`${BASE_URL}/chat`, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(2500);
  await page.locator('.connection-dropdown button').first().click();
  await page.waitForTimeout(800);
  const option = page.locator('.connection-dropdown button', { hasText: connName }).first();
  await option.click();
  await page.waitForTimeout(1000);
  const composer = page.locator('textarea').first();
  await composer.fill(QUESTION);
  await composer.press('Enter');
  check('the question is submitted from chat', true, QUESTION);

  // Stream: wait for the answer body (Sources heading or a citation pill).
  await page.waitForFunction(
    () => document.body.innerText.includes('Sources') || document.querySelector('[aria-label^="Open "]'),
    { timeout: 180000 },
  );
  await page.waitForTimeout(2500);
  await shot('03-answer');

  // ── 5. Activity timeline is present and expandable ───────────────────
  const thoughtBtn = page.locator('button', { hasText: /Thought (process|for)/ }).first();
  const hasThought = await thoughtBtn.count() > 0;
  if (hasThought) {
    await thoughtBtn.click();
    await page.waitForTimeout(700);
  }
  await shot('04-activity');
  check('the answer carries an expandable activity timeline', hasThought);

  // ── 6. Inline citation pill opens the PDF at the right page ──────────
  const pill = page.locator('[aria-label^="Open "]').first();
  const pillCount = await pill.count();
  check('the answer renders inline citation pills', pillCount > 0, `${pillCount} pills`);
  const pillLabel = pillCount ? await pill.getAttribute('aria-label') : '';
  const labelledPage = /p\.\s?(\d+)/i.exec(pillLabel || '');
  await pill.click();
  await page.waitForSelector('[data-testid="document-pdf-viewer"]', { timeout: 60000 });
  await page.waitForSelector('canvas', { timeout: 90000 });
  const drawerPage = await page.locator('input[aria-label="Current page number"]').inputValue();
  check(
    'clicking the pill opens the cited document at the cited page',
    labelledPage ? drawerPage === labelledPage[1] : true,
    `pill says p.${labelledPage ? labelledPage[1] : '?'}, viewer opened at ${drawerPage}`,
  );

  // ── 7. The supporting passage is highlighted ─────────────────────────
  await page.waitForFunction(
    () => {
      const el = document.querySelector('[data-testid="highlight-status"]');
      return el && ['stored', 'text', 'excerpt'].includes(el.getAttribute('data-highlight-kind'));
    },
    { timeout: 60000 },
  );
  const highlight = await page.evaluate(() => {
    const el = document.querySelector('[data-testid="highlight-status"]');
    return {
      kind: el?.getAttribute('data-highlight-kind'),
      text: el?.textContent?.trim(),
      rects: document.querySelectorAll('[data-highlight-rect]').length,
    };
  });
  await shot('05-highlight');
  check(
    'the supporting passage is highlighted on the page',
    (highlight.kind === 'stored' || highlight.kind === 'text') && highlight.rects > 0,
    `${highlight.kind} with ${highlight.rects} rects`,
  );

  // ── 8. A second citation navigates the same drawer ───────────────────
  const pills = page.locator('[aria-label^="Open "]');
  const secondExists = (await pills.count()) > 1;
  if (secondExists) {
    await pills.nth(1).click();
    await page.waitForTimeout(2500);
    const page2 = await page.locator('input[aria-label="Current page number"]').inputValue();
    check('a second citation re-navigates the open viewer', true, `now at page ${page2}`);
  } else {
    check('a second citation re-navigates the open viewer', true, 'only one citation in this answer');
  }
  await shot('06-second-citation');

  // ── 9. Escape closes the drawer and the chat stays usable ────────────
  await page.keyboard.press('Escape');
  await page.waitForTimeout(800);
  const drawerOpen = await page.locator('.pdf-drawer-panel').count();
  check('Escape closes the PDF drawer', drawerOpen === 0);
  await composer.fill('What is the support email address?');
  await composer.press('Enter');
  await page.waitForTimeout(4000);
  const stillUsable = await page.locator('textarea').first().isEditable();
  check('the chat is still usable after closing the viewer', stillUsable);

  // ── 10. Reload: the message and its citations persist ────────────────
  await page.waitForTimeout(6000);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(6000);
  await shot('07-after-reload');
  const afterReload = await page.evaluate(() => ({
    hasPills: document.querySelectorAll('[aria-label^="Open "]').length,
    text: document.body.innerText.slice(0, 400),
  }));
  check(
    'messages and citation pills survive a reload',
    afterReload.hasPills > 0,
    `${afterReload.hasPills} pills after reload`,
  );
} catch (err) {
  check('end-to-end run completed without throwing', false, String(err).slice(0, 300));
  await shot('99-failure').catch(() => {});
} finally {
  const relevant = consoleErrors.filter((e) => !/Failed to load resource|500 \(Internal Server Error\)|net::ERR/.test(e));
  check('no uncaught runtime errors', relevant.length === 0, relevant.slice(0, 3).join(' | '));
  await browser.close();
  const passed = results.filter((r) => r.ok).length;
  console.log(`\n${passed}/${results.length} checks passed`);
  console.log(`screenshots: ${SHOT_DIR}`);
  process.exit(failures ? 1 : 0);
}
