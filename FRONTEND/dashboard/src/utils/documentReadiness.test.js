/**
 * Regression test: a document's ingest status is authoritative.
 *
 * `isConnected` is the SQL pool / refresh flag on the `Connection` row, and
 * the refresh path writes it for a document connection too. The UI ORed the
 * two signals, so a document whose ingest had FAILED still rendered
 * "Ready" whenever a refresh had once succeeded -- and the "Failed" branch
 * was unreachable.
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { isDocumentIngestComplete } from './documentConnection.js';

test('a completed ingest is complete', () => {
  assert.equal(isDocumentIngestComplete({ ingest_status: 'completed' }), true);
  assert.equal(
    isDocumentIngestComplete({ ingest_status: 'completed', isConnected: 0 }),
    true,
  );
});

test('a failed ingest is never complete', () => {
  assert.equal(
    isDocumentIngestComplete({ ingest_status: 'failed', isConnected: 1 }),
    false,
    'a failed ingest must not read as ready because a refresh succeeded once',
  );
});

test('an in-flight ingest is not complete', () => {
  assert.equal(isDocumentIngestComplete({ ingest_status: 'queued' }), false);
  assert.equal(isDocumentIngestComplete({ ingest_status: 'processing' }), false);
});

test('with no ingest status the legacy flag is used', () => {
  assert.equal(isDocumentIngestComplete({ isConnected: 1 }), true);
  assert.equal(isDocumentIngestComplete({ isConnected: 0 }), false);
  assert.equal(isDocumentIngestComplete({}), false);
  assert.equal(isDocumentIngestComplete(null), false);
});

test('the status field is honoured when there is no ingest_status', () => {
  assert.equal(isDocumentIngestComplete({ status: 'completed' }), true);
  assert.equal(isDocumentIngestComplete({ status: 'failed' }), false);
});
