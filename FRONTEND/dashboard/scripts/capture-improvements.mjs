/**
 * Capture the improvements for the progress update.
 *
 * Shots:
 *   1. follow-ups   -- the "Ask a follow-up" chips under a document answer
 *   2. typo         -- a misspelt question still answers from the document
 *   3. sources      -- the Sources popover over an answer
 *   4. figure       -- the figure rendered under the answer (needs a doc whose
 *                      ingest wrote figures.json)
 *
 * The auth token is held in memory for this process and is never printed or
 * written to disk.
 */
import { chromium } from 'playwright';
import { mkdirSync } from 'node:fs';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE_URL || 'http://localhost:8002';
const OUT = process.env.SHOT_OUT || '/tmp/ui-fix/improvements';
const SESSION = process.argv[2] || '53';
const ONLY = process.argv[3] || '';

mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch();
const context = await browser.newContext({
  viewport: { width: 1500, height: 1100 },
  deviceScaleFactor: 2,
});
const login = await context.request.post(`${API}/auth/login`, {
  data: { email: 'testadmin@testco.com', password: 'TestPass123!' },
  timeout: 60_000,
});
const { access_token: token } = await login.json();
await context.addInitScript((t) => localStorage.setItem('access_token', t), token);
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
  if (m.type() === 'error' && !/AnnotationLayer/.test(m.text())) errors.push(m.text());
});

await page.goto(`${BASE}/chat/${SESSION}`, { waitUntil: 'networkidle', timeout: 60_000 });
await page.waitForTimeout(2500);

/** Dismiss the cookie banner so it does not sit in the corner of every shot. */
async function dismissCookieBanner() {
  for (const label of ['Accept', 'Reject']) {
    const btn = page.locator(`button:has-text("${label}")`).last();
    if (await btn.count()) {
      await btn.click();
      await page.waitForTimeout(600);
      console.log(`  cookie banner dismissed (${label})`);
      return;
    }
  }
  console.log('  no cookie banner');
}
await dismissCookieBanner();

/** Ask a question and wait for the answer to stop streaming. */
async function ask(question, label) {
  console.log(`\n=== ${label}: ${question}`);
  await page.fill('textarea', question);
  await page.keyboard.press('Enter');
  // The answer streams; wait for the follow-up row or the sources button.
  await page.waitForTimeout(30_000);
  const text = await page.evaluate(() => {
    const b = document.querySelectorAll('.chat-ai-markdown');
    return b.length ? b[b.length - 1].innerText : '';
  });
  console.log('  -> ' + text.slice(0, 320).replace(/\n/g, ' '));
  const chips = await page.evaluate(() => {
    // The LAST "Ask a follow-up" block belongs to the answer that was just
    // given. Taking the first one reports the opening answer's chips for
    // every question and hides whether suggestions are answer-specific.
    const blocks = [...document.querySelectorAll('p')]
      .filter((n) => n.textContent.trim() === 'Ask a follow-up');
    const p = blocks[blocks.length - 1];
    if (!p) return [];
    return [...p.parentElement.querySelectorAll('button')].map((b) => b.textContent.trim());
  });
  console.log(`  follow-ups: ${chips.length ? chips.join(' | ') : '(none)'}`);
  return { text, chips };
}

const SHOTS = [
  {
    name: 'followups',
    question: 'How does the rule generation pipeline work end to end?',
  },
  {
    name: 'typo',
    question: 'show me the architetcure diagras',
  },
  {
    name: 'figure',
    question: 'show me the architecture diagram',
  },
];

for (const shot of SHOTS) {
  if (ONLY && ONLY !== shot.name) continue;
  const { text } = await ask(shot.question, shot.name);
  if (!text) continue;

  await page.screenshot({ path: `${OUT}/${shot.name}.png` });

  // A close crop of the answer card, so the text is legible in a chat window.
  const card = page.locator('.chat-ai-markdown').last();
  if (await card.count()) {
    await card.scrollIntoViewIfNeeded();
    await page.waitForTimeout(400);
    const box = await card.boundingBox();
    if (box) {
      await page.screenshot({
        path: `${OUT}/${shot.name}-crop.png`,
        clip: {
          x: Math.max(0, box.x - 24),
          y: Math.max(0, box.y - 70),
          width: Math.min(1500 - Math.max(0, box.x - 24), box.width + 48),
          height: Math.min(1000, box.height + 130),
        },
      });
    }
  }

  // The Sources popover, so the citations are visible too.
  const btn = page.locator('button:has-text("Sources")').last();
  if (await btn.count()) {
    await btn.hover();
    await page.waitForTimeout(1200);
    await page.screenshot({ path: `${OUT}/${shot.name}-sources.png` });
  }
}

console.log(`\nconsole errors: ${errors.length}`);
for (const e of errors.slice(0, 5)) console.log('  ', e.slice(0, 160));
console.log(`\nshots in ${OUT}`);
await browser.close();
