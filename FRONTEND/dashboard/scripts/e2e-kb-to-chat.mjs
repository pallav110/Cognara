import { chromium } from 'playwright';
import fs from 'fs';
import path from 'path';

const BASE_URL = process.env.E2E_BASE_URL || 'http://localhost:30036';
const EMAIL = process.env.E2E_EMAIL || '';
const PASSWORD = process.env.E2E_PASSWORD || '';
const HEADED = process.env.E2E_HEADED !== '0';
const MANUAL_LOGIN_MS = Number(process.env.E2E_MANUAL_LOGIN_MS || '180000');
const KB_WAIT_MS = Number(process.env.E2E_KB_WAIT_MS || '600000');
const CHAT_WAIT_MS = Number(process.env.E2E_CHAT_WAIT_MS || '180000');
const CHAT_QUESTION = process.env.E2E_CHAT_QUESTION || 'How many orders are there?';
const SCREENSHOT_DIR = path.resolve('e2e-screenshots');

const results = [];

function log(step, status, detail = '') {
  const entry = { step, status, detail, at: new Date().toISOString() };
  results.push(entry);
  const suffix = detail ? ` — ${detail}` : '';
  console.log(`[${status.toUpperCase()}] ${step}${suffix}`);
}

async function screenshot(page, name) {
  fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });
  const file = path.join(SCREENSHOT_DIR, `${name}.png`);
  await page.screenshot({ path: file, fullPage: true });
  return file;
}

async function waitForAuthenticated(page) {
  await page.goto(`${BASE_URL}/login`, { waitUntil: 'domcontentloaded' });

  if (EMAIL && PASSWORD) {
    await page.locator('#email').fill(EMAIL);
    await page.locator('#password').fill(PASSWORD);
    await page.getByRole('button', { name: /continue/i }).click();
    await page.waitForURL((url) => !url.pathname.includes('/login'), { timeout: 60000 });
    log('login', 'pass', `signed in as ${EMAIL}`);
    return;
  }

  log('login', 'info', `no E2E_EMAIL/E2E_PASSWORD — complete login in the browser (${MANUAL_LOGIN_MS / 1000}s)`);
  await page.waitForURL((url) => !url.pathname.includes('/login'), { timeout: MANUAL_LOGIN_MS });
  log('login', 'pass', 'manual login detected');
}

async function runKbFromConnections(page) {
  await page.goto(`${BASE_URL}/settings?tab=connections`, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(2000);
  await screenshot(page, '01-connections');

  const connectionCards = page.locator('[class*="rounded"]').filter({ has: page.locator('button[title*="KB"], button[title*="knowledge"], button[title*="Rebuild"]') });
  const count = await connectionCards.count();
  if (count === 0) {
    throw new Error('No connections with KB controls found in Settings > Connections');
  }

  let target = connectionCards.first();
  for (let i = 0; i < count; i += 1) {
    const card = connectionCards.nth(i);
    const text = (await card.innerText()).toLowerCase();
    if (text.includes('olist')) {
      target = card;
      break;
    }
  }

  const connectionLabel = ((await target.innerText()).split('\n')[0] || 'connection').trim();
  log('connections', 'pass', `using connection "${connectionLabel}"`);

  const kbButton = target.locator('button[title*="KB"], button[title*="knowledge"], button[title*="Rebuild"]').first();
  const kbTitle = (await kbButton.getAttribute('title')) || '';
  if (/rebuild|build knowledge/i.test(kbTitle)) {
    await kbButton.click();
    log('kb-start', 'pass', `clicked "${kbTitle}"`);
  } else if (/building|clarification|review/i.test(kbTitle)) {
    log('kb-start', 'info', `KB already active: ${kbTitle}`);
  } else {
    await kbButton.click();
    log('kb-start', 'pass', `clicked KB control (${kbTitle || 'unknown'})`);
  }

  const started = Date.now();
  let lastLabel = '';
  while (Date.now() - started < KB_WAIT_MS) {
    await page.waitForTimeout(5000);
    const title = (await kbButton.getAttribute('title')) || '';
    if (title !== lastLabel) {
      lastLabel = title;
      log('kb-progress', 'info', title || 'running');
    }
    if (/rebuild kb/i.test(title)) {
      log('kb-complete', 'pass', title);
      await screenshot(page, '02-kb-done');
      return;
    }
    if (/clarification|final review/i.test(title)) {
      log('kb-complete', 'info', `${title} — open Training to continue manually`);
      await screenshot(page, '02-kb-gate');
      return;
    }
  }

  log('kb-complete', 'warn', `timed out after ${KB_WAIT_MS / 1000}s; last status: ${lastLabel || 'unknown'}`);
  await screenshot(page, '02-kb-timeout');
}

async function sendChatMessage(page) {
  await page.goto(`${BASE_URL}/chat`, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(2000);
  await screenshot(page, '03-chat-before');

  const input = page.locator('textarea[placeholder*="Message Ally"], textarea').last();
  await input.waitFor({ state: 'visible', timeout: 30000 });
  await input.fill(CHAT_QUESTION);
  await input.press('Enter');
  log('chat-send', 'pass', CHAT_QUESTION);

  const started = Date.now();
  let sawThinking = false;
  while (Date.now() - started < CHAT_WAIT_MS) {
    const body = (await page.locator('body').innerText()).toLowerCase();
    if (body.includes('thinking')) sawThinking = true;
    const hasAssistantContent = await page.locator('text=/\\d+[,\\d]*/').count() > 0
      || await page.locator('text=/order/i').count() > 2;
    if (sawThinking && !body.includes('thinking') && hasAssistantContent) {
      log('chat-response', 'pass', 'assistant response detected');
      await screenshot(page, '04-chat-answer');
      return;
    }
    if (sawThinking && !body.includes('thinking') && body.length > 0) {
      log('chat-response', 'pass', 'thinking finished');
      await screenshot(page, '04-chat-answer');
      return;
    }
    await page.waitForTimeout(3000);
  }

  log('chat-response', 'warn', `no final answer within ${CHAT_WAIT_MS / 1000}s`);
  await screenshot(page, '04-chat-timeout');
}

async function main() {
  const browser = await chromium.launch({
    headless: !HEADED,
    channel: process.env.E2E_BROWSER_CHANNEL || 'chrome',
    slowMo: HEADED ? 80 : 0,
  });

  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();

  page.on('pageerror', (err) => log('page-error', 'fail', err.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error') log('console-error', 'fail', msg.text());
  });

  try {
    await waitForAuthenticated(page);
    await runKbFromConnections(page);
    await sendChatMessage(page);
  } catch (error) {
    log('fatal', 'fail', error.message);
    await screenshot(page, '99-failure');
    process.exitCode = 1;
  } finally {
    const reportPath = path.join(SCREENSHOT_DIR, 'report.json');
    fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });
    fs.writeFileSync(reportPath, JSON.stringify({ baseUrl: BASE_URL, results }, null, 2));
    console.log(`\nReport: ${reportPath}`);
    console.log(`Screenshots: ${SCREENSHOT_DIR}`);
    await browser.close();
  }
}

main();
