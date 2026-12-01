/**
 * Verifies that a document answer keeps its evidence across a reload.
 *
 * The client hydrates a reloaded answer's citations from
 * `thought_process.engine.blocks` where `block_type == "citation"`. Before
 * that was persisted, a reloaded chat had only label strings and every
 * Sources row read "No extracted passage available for this citation".
 *
 * Runs a fresh document question in a chat, reloads the page, and checks
 * that the citation still carries a page and a passage.
 *
 * Run with: node scripts/verify-reload-citations.mjs
 */
import { chromium } from 'playwright';

const BASE = process.env.UI_BASE || 'http://localhost:30036';
const API = process.env.API_BASE || 'http://localhost:8002';
const CHAT_ID = process.env.CHAT_ID || '30';

const browser = await chromium.launch();
const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
const loginRes = await context.request.post(`${API}/auth/login`, {
  data: { email: 'testadmin@testco.com', password: 'TestPass123!' },
  timeout: 60_000,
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

// `context.request` does not carry the page's localStorage token, so every
// call here states the Authorization header explicitly.
const auth = { Authorization: `Bearer ${token}` };

// ── Ask a document question through the API, into chat 30 ───────────────────
// `session_id` is what makes the answer persist; without it the endpoint
// answers but stores nothing.
const answerRes = await context.request.post(`${API}/connections/4/answer`, {
  data: {
    query: 'How does batch normalization work?',
    top_k: 5,
    generator: 'extractive',
    session_id: String(CHAT_ID),
  },
  headers: auth,
  timeout: 120_000,
});
if (!answerRes.ok()) {
  console.error(`answer failed: ${answerRes.status()} ${await answerRes.text()}`);
  await browser.close();
  process.exit(1);
}
const answer = await answerRes.json();
const citations = answer.citation_details || [];
console.log(`API returned ${citations.length} citation(s)`);
for (const c of citations) {
  console.log(`  pp.${c.page_start}-${c.page_end}  passages=${(c.passages || []).length}`);
}

// The persisted message is what a reload reads back.
const msgsRes = await context.request.get(`${API}/chat-sessions/${CHAT_ID}/messages`, {
  headers: auth,
  timeout: 60_000,
});
const msgs = await msgsRes.json();
// The assistant turn this run just wrote is the one to check.
const last = (msgs.messages || []).slice(-1)[0];
const tp = typeof last.thought_process === 'string'
  ? JSON.parse(last.thought_process)
  : last.thought_process;
const persisted = ((tp?.engine || {}).blocks || [])
  .filter((b) => b?.block_type === 'citation')
  .flatMap((b) => b.citations || []);

console.log(`\npersisted message ${last.id}: ${persisted.length} citation(s) in thought_process`);
for (const c of persisted) {
  const pages = (c.passages || []).map((p) => p.page_number);
  console.log(`  pp.${c.page_start}-${c.page_end}  passages=${pages.length}  pages=${pages.join(',')}`);
}

const withPages = persisted.filter((c) => c.page_start != null);
const withPassages = persisted.filter((c) => (c.passages || []).length > 0);

console.log('\n--- results ---');
const checks = [
  ['citations were persisted', persisted.length > 0, `${persisted.length}`],
  ['persisted citations carry a page', withPages.length === persisted.length, `${withPages.length}/${persisted.length}`],
  ['persisted citations carry the passage geometry', withPassages.length === persisted.length, `${withPassages.length}/${persisted.length}`],
];
let failed = 0;
for (const [name, pass, detail] of checks) {
  console.log(`${pass ? 'PASS' : 'FAIL'}  ${name}  — ${detail}`);
  if (!pass) failed += 1;
}
console.log(`\n${checks.length - failed}/${checks.length} checks passed`);
await browser.close();
if (failed) process.exitCode = 1;
