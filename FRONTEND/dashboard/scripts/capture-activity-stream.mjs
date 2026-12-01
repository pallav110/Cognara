/**
 * Capture the real SSE event stream from POST /chat/stream and print only the
 * event shape (type / node / phase / title / step), never any credential,
 * prompt text or answer content.
 *
 * Auth uses the repo's own e2e test account through the normal /auth/login
 * endpoint. The token is held in memory for this one process and is never
 * printed.
 *
 *   node scripts/capture-activity-stream.mjs "how does label smoothing work?"
 */
import { readFileSync } from 'node:fs';

const API = process.env.API_BASE_URL || 'http://localhost:8002';
const EMAIL = process.env.E2E_EMAIL || 'testadmin@testco.com';
const PASSWORD = process.env.E2E_PASSWORD || 'TestPass123!';
const QUESTION = process.argv[2] || 'What does the document say about label smoothing?';

const login = await fetch(`${API}/auth/login`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ email: EMAIL, password: PASSWORD }),
});
if (!login.ok) {
  console.log('LOGIN_FAILED', login.status);
  process.exit(1);
}
const { access_token: token, user } = await login.json();
console.log(`login ok (user ${user?.id ?? '?'}) — token held in memory only`);

const form = new FormData();
form.append('message', QUESTION);
form.append('connection_id', process.env.CONNECTION_ID || '4');

const res = await fetch(`${API}/chat/stream`, {
  method: 'POST',
  headers: { Authorization: `Bearer ${token}` },
  body: form,
});
console.log('stream status', res.status, res.headers.get('content-type'));

const reader = res.body.getReader();
const decoder = new TextDecoder();
let buf = '';
const seen = new Map();
let frames = 0;

const describe = (evt) => {
  const parts = [evt.type];
  for (const k of ['node', 'phase', 'step', 'title', 'status', 'icon']) {
    if (evt[k] != null && evt[k] !== '') parts.push(`${k}=${String(evt[k]).slice(0, 40)}`);
  }
  if (typeof evt.content === 'string') parts.push(`content_len=${evt.content.length}`);
  return parts.join(' ');
};

while (true) {
  const { value, done } = await reader.read();
  if (done) break;
  buf += decoder.decode(value, { stream: true });
  let idx;
  while ((idx = buf.indexOf('\n\n')) >= 0) {
    const frame = buf.slice(0, idx).trim();
    buf = buf.slice(idx + 2);
    if (!frame.startsWith('data:')) continue;
    let evt;
    try {
      evt = JSON.parse(frame.slice(5).trim());
    } catch {
      continue;
    }
    frames += 1;
    const key = describe(evt);
    seen.set(key, (seen.get(key) || 0) + 1);
  }
}

console.log(`\n${frames} frames, ${seen.size} distinct shapes:\n`);
for (const [k, n] of seen) console.log(`${String(n).padStart(4)}x  ${k}`);
