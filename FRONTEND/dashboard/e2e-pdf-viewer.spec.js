import { test, expect } from 'playwright/test';

test('PDF viewer renders pages without reload loop', async ({ page, context }) => {
  // Authenticate via the API directly to get a token, then seed localStorage so we
  // bypass the login UI and go straight to the connections page.
  const loginRes = await context.request.post('http://localhost:8002/auth/login', {
    data: { email: 'testadmin@testco.com', password: 'TestPass123!' },
  });
  expect(loginRes.ok()).toBeTruthy();
  const body = await loginRes.json();
  const token = body.access_token || body.token;
  expect(token).toBeTruthy();

  // Seed the token + user into localStorage so isAuthenticated() returns true.
  await page.addInitScript((t) => {
    localStorage.setItem('access_token', t);
  }, token);
  await page.addInitScript(() => {
    const user = {
      id: 1,
      email: 'testadmin@testco.com',
      roles: ['superadmin'],
      sidebar_permissions: ['admin_playground'],
      can_give_feedback: true,
      connections: [],
      has_onboarded: true,
    };
    localStorage.setItem('user', JSON.stringify(user));
    localStorage.setItem('roles', JSON.stringify(['superadmin']));
    localStorage.setItem('sidebar_permissions', JSON.stringify(['admin_playground']));
  });

  // Track whether the page ever reloads (a full navigation back to login/settings).
  let reloadCount = 0;
  page.on('framenavigated', () => { reloadCount += 1; });

  // Go straight to settings (connections tab).
  const responses = [];
  page.on('response', (r) => {
    if (r.url().includes('/document-content')) {
      responses.push(r);
    }
  });

  await page.goto('http://localhost:30036/settings?tab=connections', {
    waitUntil: 'domcontentloaded',
  });

  // Wait for the connections card / viewer to appear (idle state shows "Preview document").
  const viewer = page.locator('[data-testid="document-pdf-viewer"]');
  await expect(viewer.first()).toBeVisible({ timeout: 30000 });

  // Click "Preview document" to trigger the blob fetch and viewer load.
  await viewer.first().locator('button').click();

  // Wait for either PDF canvas (react-pdf) or text content to render.
  // The blob fetch can take a while for large PDFs (777 pages).
  const pdfCanvas = page.locator('canvas').first();
  const textContent = page.locator('.font-mono, pre');
  await Promise.race([
    expect(pdfCanvas).toBeVisible({ timeout: 60000 }),
    expect(textContent.first()).toBeVisible({ timeout: 60000 }),
  ]);

  // Confirm document content was fetched successfully (HTTP 200, not a login redirect loop).
  const docResp = responses.find((r) => r.status() === 200);
  expect(docResp).toBeTruthy();

  // Confirm page counter text present (PDF renders page labels).
  const pageCounter = page.locator('text=/Page \\d+ of \\d+/');
  if (await pdfCanvas.isVisible()) {
    await expect(pageCounter).toBeVisible({ timeout: 10000 });
  }

  // Confirm no reload loop happened during the whole flow.
  expect(reloadCount).toBe(0);

  // Confirm we never saw the loader stuck indefinitely.
  await expect(
    page.locator('text=Loading document preview…')
  ).toBeHidden({ timeout: 5000 });

  // Capture a screenshot for evidence.
  await page.screenshot({ path: '/tmp/pdf-viewer-verified.png', fullPage: true });
});
