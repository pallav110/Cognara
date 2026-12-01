/**
 * Time a real question through the real dashboard, and capture what the
 * user sees while waiting. Answers the question "why is the chat answer so
 * slow" with the number the user actually experiences.
 */
import { chromium } from 'playwright';
import { join } from 'node:path';

const BASE = 'http://localhost:30036';
const API = 'http://localhost:8002';
const OUT = '/tmp/ui-fix';

const browser = await chromium.launch();
const context = await browser.newContext({ viewport: { width: 1500, height: 1000 } });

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

// Connection 4 is the Deep Learning book, already ingested.
const session = await context.request.post(`${API}/chat-sessions`, {
  data: { session_name: `speed-${Date.now()}`, connection_id: 4 },
  headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
  timeout: 60_000,
});
const sessionId = (await session.json()).id;
await page.goto(`${BASE}/chat/${sessionId}`, { waitUntil: 'networkidle', timeout: 60_000 });
await page.waitForTimeout(2500);

const QUESTIONS = [
  'what is dropout',
  'explain the softmax function',
  'what is a convolution',
];

const timings = [];
for (const q of QUESTIONS) {
  // Count the assistant bubbles BEFORE asking. Polling only the last bubble
  // latches onto the previous answer the moment it stops growing, which
  // reports ~2s for a question that has not even started.
  const before = await page.evaluate(() => document.querySelectorAll('.chat-ai-markdown').length);
  await page.fill('textarea', q);
  const t0 = Date.now();
  await page.keyboard.press('Enter');

  let last = '';
  let stableFor = 0;
  let elapsed = 0;
  let appeared = false;
  for (let i = 0; i < 300; i += 1) {
    await page.waitForTimeout(500);
    const { count, text } = await page.evaluate(() => {
      const bubbles = document.querySelectorAll('.chat-ai-markdown');
      return {
        count: bubbles.length,
        text: bubbles.length ? bubbles[bubbles.length - 1].innerText : '',
      };
    });
    elapsed = Date.now() - t0;
    if (count <= before) continue; // this question's bubble has not appeared yet
    appeared = true;
    if (text && text === last) {
      stableFor += 1;
      if (stableFor >= 3 && text.length > 40) break;
    } else {
      stableFor = 0;
    }
    last = text;
  }
  if (!appeared) process.stdout.write('  WARNING: no new bubble appeared\n');
  timings.push({ q, seconds: (elapsed / 1000).toFixed(1), chars: last.length });
  process.stdout.write(`${q.padEnd(30)} ${(elapsed / 1000).toFixed(1)}s  ${last.length} chars\n`);
  await page.waitForTimeout(2500);
}

await page.screenshot({ path: join(OUT, 'speed-final.png'), fullPage: false });

console.log('\n=== user-perceived answer time ===');
for (const t of timings) console.log(`${t.seconds.padStart(6)}s  ${t.q}`);
console.log(`console errors: ${errors.length}`);
for (const e of errors.slice(0, 3)) console.log('  ', e.slice(0, 120));

await browser.close();
