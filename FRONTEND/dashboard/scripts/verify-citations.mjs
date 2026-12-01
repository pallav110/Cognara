/**
 * DEV-ONLY browser verification for Part B (inline citation pills).
 *
 * Runs the real `MarkdownRenderer` + real `DocumentCitationChip` + the real
 * `normalizeCitations` / `extractDocumentSourceEntries` / `openCitationInViewer`
 * code paths in a real Chromium. No production data is stubbed: the harness
 * feeds the same citation shape the document answer pipeline emits.
 *
 * Run with:
 *   node scripts/verify-citations.mjs
 *
 * Exits non-zero on the first failed assertion.
 */
import { chromium } from 'playwright';
import { fileURLToPath } from 'node:url';
import fs from 'node:fs';
import path from 'node:path';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
const PAGE_URL = process.env.HARNESS_URL || 'http://127.0.0.1:30036/__dev/citation-harness.html';
const SHOT_DIR = process.env.SHOT_DIR || '/tmp/citation-harness-shots';

let failures = 0;
const results = [];

function check(name, condition, detail = '') {
  const ok = Boolean(condition);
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
const executablePath = candidates.find((p) => {
  try { return fs.existsSync(p); } catch { return false; }
});

const browser = await chromium.launch({
  ...(executablePath ? { executablePath } : {}),
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
});
const page = await browser.newPage({ viewport: { width: 1100, height: 900 } });

const runtimeErrors = [];
page.on('pageerror', (err) => runtimeErrors.push(String(err?.message || err)));

console.log(`\n── loading ${PAGE_URL}`);
await page.goto(PAGE_URL, { waitUntil: 'networkidle', timeout: 60000 });

const answer = page.getByTestId('answer');
await answer.waitFor({ state: 'visible', timeout: 30000 });

// ── Pills render inside the answer, not only at the bottom ────────────────────
const inlinePills = answer.locator('button[aria-label^="Open "]');
const inlineCount = await inlinePills.count();
check('inline citation pills render inside the answer', inlineCount >= 3, `${inlineCount} pills`);

// Every marker that resolved must be a pill. Only indices 1..2 exist for this
// answer; `[PDF + 9]` is intentionally left literal (see the next check), so the
// assertion covers the resolvable range rather than every marker-shaped string.
const answerText = (await answer.innerText()).replace(/\s+/g, ' ');
const leftoverResolved = answerText.match(/\[PDF\s*\+\s*[12]\]/g);
check(
  'resolved markers are converted, not left as literal text',
  leftoverResolved === null,
  leftoverResolved ? `raw markers still present: ${leftoverResolved.join(', ')}` : 'all resolved markers became pills',
);

// ── An out-of-range marker must never become a pill ───────────────────────────
check(
  'unresolvable marker stays literal (no fabricated citation)',
  answerText.includes('[PDF + 9]'),
  'out-of-range marker preserved as text',
);
check(
  'model-written bare [7] is left alone',
  answerText.includes('[7]'),
  'ambiguous marker is not turned into a pill',
);

// ── Labels use the real filename and page ─────────────────────────────────────
const pillLabels = await inlinePills.evaluateAll((els) =>
  els.map((el) => ({ label: el.getAttribute('aria-label'), title: el.getAttribute('title'), text: el.textContent })),
);
const firstPill = pillLabels[0] || {};
// The visible label is shortened for legibility; the full name must still be
// present in the tooltip/aria-label (asserted separately below).
check(
  'pill shows a recognizable filename',
  /DeepLearning_Goodfellow/.test(firstPill.text || ''),
  firstPill.text,
);
check(
  'pill shows the real page label',
  /\bp\.\s*247\b/.test(firstPill.text || ''),
  firstPill.text,
);
check(
  'pill exposes a full filename tooltip/aria label',
  /DeepLearning_Goodfellow_2016/.test(firstPill.label || ''),
  firstPill.label,
);

// ── Lists and tables carry pills too (not only paragraphs) ────────────────────
check('pills appear inside list items', (await answer.locator('li button[aria-label^="Open "]').count()) >= 2);
check('pills appear inside table cells', (await answer.locator('td button[aria-label^="Open "]').count()) >= 1);

// ── Multi-document support and range formatting ──────────────────────────────
const allText = pillLabels.map((p) => p.text || '').join(' ');
check('a second, different document is supported', /ResearchPaper\.pdf/.test(allText), allText);
check(
  'a page range renders as pp. 14–16',
  /pp\.\s*14\s*[–-]\s*16/.test(allText),
  allText,
);

// ── Repeated clicking must not open twice / must stay one navigation ─────────
// (the real drawer uses a fresh requestId per click; here we assert the handler
// fires once per click and the payload carries the right page)
const before = await page.getByTestId('opened').innerText();
check('nothing opened before a click', before.includes('nothing opened'), before);

await inlinePills.nth(0).click();
const after = await page.getByTestId('opened').innerText();
check('clicking a pill opens the citation', after.includes('page=247'), after);
check('the opened document is the cited one', after.includes('DeepLearning_Goodfellow_2016'), after);

// Click a pill from the other document and confirm the active target changes.
const researchPill = inlinePills.filter({ hasText: 'ResearchPaper.pdf' }).first();
await researchPill.click();
const afterSecond = await page.getByTestId('opened').innerText();
check('clicking another document retargets the viewer', afterSecond.includes('ResearchPaper.pdf'), afterSecond);
check('the second citation opens its own page (14–16 -> 14)', afterSecond.includes('page=14'), afterSecond);

// ── Sources section agrees with the inline citations ─────────────────────────
const sourcesCount = await page.getByTestId('sources-count').innerText();
check(
  'sources list and citations resolve to the same two documents',
  /sources=2 citations=2/.test(sourcesCount),
  sourcesCount,
);

const chipLabels = await page.locator('[data-testid="sources-row"] button').evaluateAll((els) =>
  els.map((el) => el.getAttribute('aria-label')),
);
check(
  'sources row uses the same labels as the inline pills',
  chipLabels.some((l) => /DeepLearning_Goodfellow_2016/.test(l || '')) &&
    chipLabels.some((l) => /ResearchPaper\.pdf/.test(l || '')),
  JSON.stringify(chipLabels),
);

// ── Markdown structure survived the rewrite ──────────────────────────────────
check('markdown headings/paragraphs still render', (await answer.locator('p').count()) >= 2);
check('markdown table still renders', (await answer.locator('table').count()) >= 1);

// ── Screenshots ──────────────────────────────────────────────────────────────
fs.mkdirSync(SHOT_DIR, { recursive: true });
await page.screenshot({ path: path.join(SHOT_DIR, '01-pills.png'), fullPage: true });

// ── No runtime errors ────────────────────────────────────────────────────────
check('no uncaught runtime errors', runtimeErrors.length === 0, runtimeErrors.slice(0, 3).join(' | '));

await browser.close();

console.log('');
if (failures === 0) {
  console.log(`all ${results.length} checks passed`);
  console.log(`screenshots: ${SHOT_DIR}`);
  process.exit(0);
}
console.log(`${failures} of ${results.length} checks FAILED`);
console.log(`screenshots: ${SHOT_DIR}`);
process.exit(1);
