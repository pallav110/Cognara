/**
 * Drive the real dashboard: upload a document, wait for ingest, ask a
 * question, and screenshot the answer. One run per format.
 *
 * This is the same chain a user goes through. Nothing is stubbed.
 */
import { chromium } from 'playwright';
import { readFileSync } from 'node:fs';
import { basename, join } from 'node:path';

const BASE = 'http://localhost:30036';
const API = 'http://localhost:8002';
const OUT = '/tmp/ui-fix/fmt';

const DOCS = [
  ['pdf', '/tmp/ui-fix/docs/aurora_brief.pdf'],
  ['docx', '/tmp/ui-fix/docs/aurora_handbook.docx'],
  ['xlsx', '/tmp/ui-fix/docs/aurora_services.xlsx'],
  ['md', '/tmp/ui-fix/docs/aurora_runbook.md'],
  ['txt', '/tmp/ui-fix/docs/aurora_faq.txt'],
  ['csv', '/tmp/ui-fix/docs/aurora_metrics.csv'],
  ['json', '/tmp/ui-fix/docs/aurora_config.json'],
  ['html', '/tmp/ui-fix/docs/aurora_site.html'],
];

const QUESTION = 'What is the Zephyr Gateway rate limit?';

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
const consoleErrors = [];
page.on('console', (m) => {
  if (m.type() === 'error' && !/AnnotationLayer/.test(m.text())) {
    consoleErrors.push(m.text());
  }
});

const results = [];
for (const [label, path] of DOCS) {
  const filename = basename(path);
  process.stdout.write(`\n=== ${label}: ${filename}\n`);
  try {
    // 1. Upload through the real endpoint.
    const buffer = readFileSync(path);
    const up = await context.request.post(`${API}/document-sources/upload`, {
      multipart: {
        file: { name: filename, mimeType: 'application/octet-stream', buffer },
      },
      headers: { Authorization: `Bearer ${token}` },
      timeout: 180_000,
    });
    if (!up.ok()) throw new Error(`upload ${up.status()}: ${(await up.text()).slice(0, 200)}`);
    const upBody = await up.json();
    process.stdout.write(`    uploaded\n`);

    // 2. Create the document connection (starts ingest).
    const conn = await context.request.post(`${API}/connections`, {
      multipart: {
        connectionName: `ui-${label}-${Date.now()}`,
        type: 'document',
        host: upBody.fileUrl,
        port: '0',
        database: upBody.fileUrl,
        username: '__document__',
        password: '',
      },
      headers: { Authorization: `Bearer ${token}` },
      timeout: 180_000,
    });
    if (!conn.ok()) throw new Error(`connection ${conn.status()}: ${(await conn.text()).slice(0, 200)}`);
    const connBody = await conn.json();
    const cid = connBody.id;
    process.stdout.write(`    connection ${cid}\n`);

    // 3. Wait for ingest.
    let ready = false;
    for (let i = 0; i < 90; i += 1) {
      const c = await context.request.get(`${API}/connections/${cid}`, {
        headers: { Authorization: `Bearer ${token}` },
        timeout: 60_000,
      });
      const j = await c.json();
      if (j.ingest_status === 'completed') { ready = true; break; }
      if (j.ingest_status === 'failed') throw new Error(`ingest failed: ${j.error}`);
      await page.waitForTimeout(3000);
    }
    if (!ready) throw new Error('ingest timed out');
    process.stdout.write(`    ingested\n`);

    // 4. Open the chat and ask.
    //
    // The route /chat/{id} is a CHAT SESSION, not a connection. Opening
    // a connection id there renders "This conversation is an internal
    // branch, not a chat." and the question goes nowhere -- so the
    // session is created first, bound to this connection.
    const session = await context.request.post(`${API}/chat-sessions`, {
      data: {
        session_name: `fmt-${label}-${Date.now()}`,
        connection_id: cid,
      },
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
      },
      timeout: 60_000,
    });
    if (!session.ok()) throw new Error(`session ${session.status()}`);
    const sessionId = (await session.json()).id;
    process.stdout.write(`    session ${sessionId}\n`);

    await page.goto(`${BASE}/chat/${sessionId}`, { waitUntil: 'networkidle', timeout: 60_000 });
    await page.waitForTimeout(2500);
    await page.fill('textarea', QUESTION);
    await page.keyboard.press('Enter');
    await page.waitForTimeout(22_000);
    await page.screenshot({ path: join(OUT, `${label}-answer.png`), fullPage: false });

    // 5. What did the answer actually say?
    const text = await page.evaluate(() => {
      const bubbles = document.querySelectorAll('.chat-ai-markdown');
      return bubbles.length ? bubbles[bubbles.length - 1].innerText : '';
    });
    const ok = /750/.test(text);
    results.push({ label, filename, cid, ok, text: text.slice(0, 160) });
    process.stdout.write(`    ${ok ? 'PASS' : 'FAIL'} -> ${text.slice(0, 120).replace(/\n/g, ' ')}\n`);
  } catch (e) {
    results.push({ label, filename, cid: null, ok: false, text: String(e).slice(0, 200) });
    process.stdout.write(`    ERROR ${String(e).slice(0, 160)}\n`);
  }
  // One format at a time, with a pause. The ingest worker is a single
  // process and the answer path calls the model, so two formats at once
  // make the test flaky in a way that looks like a product bug.
  await page.waitForTimeout(12_000);
}

console.log('\n' + '='.repeat(60));
for (const r of results) {
  console.log(`${r.ok ? 'PASS' : 'FAIL'}  ${r.label.padEnd(6)} ${r.filename.padEnd(24)} conn=${r.cid}`);
}
console.log(`\nPASSED ${results.filter((r) => r.ok).length}/${results.length}`);
console.log(`console errors: ${consoleErrors.length}`);
for (const e of consoleErrors.slice(0, 5)) console.log('  ', e.slice(0, 140));

await browser.close();
