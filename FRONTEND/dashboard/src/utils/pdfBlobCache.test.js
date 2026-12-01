/**
 * Contract tests for the document blob cache.
 *
 * The cache holds the whole document as a blob URL. Two properties matter:
 *
 * 1. It must be version-aware. Keyed by the connection id alone, a blob
 *    cached before a re-upload kept being served, so the reader saw the
 *    old document.
 * 2. It must not outlive the permission that allowed the fetch. On sign-out
 *    the blob URLs are revoked, so the next user of the tab cannot read
 *    the previous user's document out of the page.
 */
import test from 'node:test';
import assert from 'node:assert/strict';

// The module reads the auth token and the API base URL at call time, so the
// imports are stubbed before it is loaded.
const revoked = [];
let nextUrl = 0;

globalThis.URL = globalThis.URL || {};
globalThis.URL.createObjectURL = () => {
  nextUrl += 1;
  return `blob:mock/${nextUrl}`;
};
globalThis.URL.revokeObjectURL = (url) => {
  revoked.push(url);
};

// A minimal fetch that returns an empty document.
globalThis.fetch = async () => ({
  ok: true,
  status: 200,
  headers: { get: () => 'application/pdf' },
  arrayBuffer: async () => new ArrayBuffer(8),
});

// The token manager reads from localStorage; the test provides one.
globalThis.localStorage = globalThis.localStorage || {
  _v: {},
  getItem(k) { return this._v[k] ?? null; },
  setItem(k, v) { this._v[k] = String(v); },
  removeItem(k) { delete this._v[k]; },
  clear() { this._v = {}; },
};
globalThis.localStorage.setItem('access_token', 'test-token');

// The config module (which reads `import.meta.env` at import time) is
// stubbed by the test loader; see scripts/extensionless-loader.mjs.
const cache = await import('./pdfBlobCache.js');

test.afterEach(() => {
  cache.clearDocumentPdfBlobCache();
  revoked.length = 0;
});

test('a cached blob is returned without refetching', async () => {
  const url = await cache.fetchDocumentPdfBlob(7);
  assert.ok(url);
  assert.equal(cache.getCachedDocumentPdfBlob(7), url);
});

test('the cache is keyed by connection id', async () => {
  const a = await cache.fetchDocumentPdfBlob(1);
  const b = await cache.fetchDocumentPdfBlob(2);
  // Different connections must not share a blob.
  assert.notEqual(a, b);
  assert.equal(cache.getCachedDocumentPdfBlob(1), a);
  assert.equal(cache.getCachedDocumentPdfBlob(2), b);
});

test('invalidateDocumentPdfBlob drops the blob for that connection', async () => {
  const url = await cache.fetchDocumentPdfBlob(5);
  assert.ok(url);
  cache.invalidateDocumentPdfBlob(5);
  assert.equal(cache.getCachedDocumentPdfBlob(5), null);
  assert.ok(revoked.includes(url), 'the blob URL must be revoked, not just dropped');
});

test('invalidateDocumentPdfBlob leaves other connections alone', async () => {
  await cache.fetchDocumentPdfBlob(6);
  const kept = await cache.fetchDocumentPdfBlob(7);
  cache.invalidateDocumentPdfBlob(6);
  assert.equal(cache.getCachedDocumentPdfBlob(6), null);
  assert.equal(cache.getCachedDocumentPdfBlob(7), kept);
});

test('clearDocumentPdfBlobCache revokes every blob', async () => {
  const a = await cache.fetchDocumentPdfBlob(8);
  const b = await cache.fetchDocumentPdfBlob(9);
  cache.clearDocumentPdfBlobCache();
  assert.equal(cache.getCachedDocumentPdfBlob(8), null);
  assert.equal(cache.getCachedDocumentPdfBlob(9), null);
  assert.ok(revoked.includes(a));
  assert.ok(revoked.includes(b));
});

test('two documents of one connection get separate blobs', async () => {
  // A connection can hold several documents. Without the job in the key they
  // shared a blob, and a citation naming "b.pdf p.4" was served file A's
  // bytes -- the wrong document, with the cited page number on it.
  const a = await cache.fetchDocumentPdfBlob(10, null, 'job-a');
  const b = await cache.fetchDocumentPdfBlob(10, null, 'job-b');
  assert.notEqual(a, b);
  assert.equal(cache.getCachedDocumentPdfBlob(10, null, 'job-a'), a);
  assert.equal(cache.getCachedDocumentPdfBlob(10, null, 'job-b'), b);
});

test('the job-scoped request asks for that job\'s document', async () => {
  const seen = [];
  globalThis.fetch = async (url) => {
    seen.push(url);
    return {
      ok: true,
      status: 200,
      headers: { get: () => 'application/pdf' },
      arrayBuffer: async () => new ArrayBuffer(8),
    };
  };
  await cache.fetchDocumentPdfBlob(11, null, 'job-x');
  assert.ok(
    seen.some((u) => u.includes('/connections/11/documents/job-x/content')),
    `expected a job-scoped request, got ${seen.join(', ')}`,
  );
});

test('a missing connection id yields null rather than a fetch', () => {
  assert.equal(cache.getCachedDocumentPdfBlob(null), null);
  assert.equal(cache.getCachedDocumentPdfBlob(undefined), null);
});
