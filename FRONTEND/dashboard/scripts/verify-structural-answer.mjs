/**
 * Verifies the chat answers a structural question from the document's
 * outline instead of abstaining.
 *
 * "top 50 topics that i should learn by heart to ace my exams" was
 * answered with "Not enough evidence in the document to answer" --
 * the evidence was in the document's table of contents, but the
 * question was routed as a passage lookup.
 */
import { chromium } from 'playwright';
import { writeFileSync } from 'node:fs';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const QUESTION = process.env.QUESTION || 'top 50 topics that i should learn by heart to ace my exams';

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
await page.goto(`${BASE}/chat/37`, { waitUntil: 'networkidle', timeout: 30000 });
await page.waitForTimeout(2500);

// Ask the question through the API the chat uses, so the check is about
// the answer, not about the chat's streaming.
const res = await page.evaluate(async ({ api, question }) => {
  const r = await fetch(`${api}/connections/4/answer`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${localStorage.getItem('access_token')}`,
    },
    body: JSON.stringify({ query: question, mode: 'hybrid', generator: 'llm' }),
  });
  return r.json();
}, { api: API, question: QUESTION });

const failures = [];
const passes = [];
const answer = res.answer || '';

if (!res.abstained) passes.push('the question was answered, not abstained on');
else failures.push('the question was abstained on');

if (res.generator === 'structural_outline') passes.push('the answer came from the document outline');
else failures.push(`the answer came from the "${res.generator}" path, not the outline`);

const items = answer.match(/^\d+\.\s+\S/gm) || [];
if (items.length >= 10) passes.push(`the answer lists ${items.length} topics`);
else failures.push(`the answer lists only ${items.length} topics`);

const pages = answer.match(/\(p\.\s*\d+\)/g) || [];
if (pages.length >= 10) passes.push(`each topic carries its page (${pages.length} page references)`);
else failures.push(`only ${pages.length} topics carry a page`);

if (!/Not enough evidence/i.test(answer)) passes.push('the answer is not an abstention');
else failures.push('the answer still reads as an abstention');

// The topics must be the document's own section headings, numbered.
const numbered = answer.match(/^\d+\.\s+\d+\.\d+/gm) || [];
if (numbered.length >= 10) passes.push('the topics are the document\'s own numbered sections');
else failures.push(`only ${numbered.length} topics are numbered sections`);

await browser.close();
const out = [
  ...passes.map((p) => `PASS  ${p}`),
  ...failures.map((f) => `FAIL  ${f}`),
  '',
  '--- first lines of the answer ---',
  ...answer.split('\n').slice(0, 6).map((l) => '  ' + l),
  '',
  `${passes.length}/${passes.length + failures.length} checks passed`,
].join('\n');
writeFileSync('/tmp/structural.txt', out + '\n');
console.log(out);
process.exit(failures.length ? 1 : 0);
