/**
 * Screenshot the three document-answer shapes in the real chat:
 *   1. a fact question   -- prose with a superscript citation
 *   2. a guide question  -- the assistant explains the document
 *   3. a structural one  -- the outline, with an opening line
 *
 * Also hovers the Sources button so the popover is in the shot.
 */
import { chromium } from 'playwright';

const BASE = 'http://localhost:30036';
const API = 'http://localhost:8002';
const OUT = '/tmp/ui-fix/shapes';
// A CHAT SESSION id, not a connection id. The route /chat/{id} is a
// session, and a connection id there renders "This conversation is an
// internal branch, not a chat."
const SESSION = process.argv[2] || '40';

const browser = await chromium.launch();
const context = await browser.newContext({ viewport: { width: 1500, height: 1050 } });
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

const SHOTS = [
  ['fact', 'What is biasness'],
  ['guide', 'what can you tell me about this document, I want to understand it'],
  ['outline', 'what are the top 10 topics I should learn to ace my exams'],
];

await page.goto(`${BASE}/chat/${SESSION}`, { waitUntil: 'networkidle', timeout: 60_000 });
await page.waitForTimeout(3000);

for (const [name, question] of SHOTS) {
  console.log(`\n=== ${name}: ${question}`);
  await page.fill('textarea', question);
  await page.keyboard.press('Enter');
  await page.waitForTimeout(26_000);

  const text = await page.evaluate(() => {
    const b = document.querySelectorAll('.chat-ai-markdown');
    return b.length ? b[b.length - 1].innerText : '';
  });
  console.log('  -> ' + text.slice(0, 400).replace(/\n/g, ' '));
  await page.screenshot({ path: `${OUT}/${name}.png` });

  // Hover the Sources button so the popover shows in the shot.
  const btn = page.locator('button:has-text("Sources")').last();
  if (await btn.count()) {
    await btn.hover();
    await page.waitForTimeout(900);
    await page.screenshot({ path: `${OUT}/${name}-sources.png` });
  }
}

console.log(`\nconsole errors: ${errors.length}`);
for (const e of errors.slice(0, 5)) console.log('  ', e.slice(0, 140));
await browser.close();
