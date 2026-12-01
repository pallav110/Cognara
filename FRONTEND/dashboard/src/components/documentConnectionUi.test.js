/**
 * Source-contract tests: document UI must stay connection-scoped.
 * Run: node --test src/components/documentConnectionUi.test.js
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const dir = dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(join(dir, name), 'utf8');

describe('document connection UI contract', () => {
  it('DocumentConnectionForm creates type=document connections, not job ingest', () => {
    const src = read('DocumentConnectionForm.jsx');
    assert.match(src, /uploadDocumentFile/);
    assert.match(src, /addDocumentsToConnection/);
    assert.match(src, /buildDocumentConnectionPayload|type: 'document'/);
    assert.match(src, /getDocumentIngestStatus/);
    assert.match(src, /retryDocumentIngest/);
    assert.match(src, /multiple/);
    assert.match(src, /Remove /);
    assert.doesNotMatch(src, /listIngestJobs/);
    assert.doesNotMatch(src, /\/document-intelligence\/ingest/);
    assert.doesNotMatch(src, /__duckdb__/);
  });

  it('DocumentChatModal answers by connection id', () => {
    const src = read('DocumentChatModal.jsx');
    assert.match(src, /answerDocumentConnection/);
    assert.match(src, /connectionId/);
    assert.doesNotMatch(src, /jobId/);
    assert.doesNotMatch(src, /\/document-intelligence/);
  });

  it('ChatInterface streams document answers and treats Elaborate as a chat turn', () => {
    const src = read('ChatInterface.jsx');
    assert.match(src, /isDocumentConnection/);
    assert.match(src, /\/chat\/stream/);
    assert.doesNotMatch(src, /\/new-nl-sql\/stream/);
    assert.match(src, /DOCUMENT_ELABORATE_USER_TEXT/);
    assert.match(src, /markElaboratedMessageId/);
    assert.match(src, /detailLevel:\s*isDocumentElaborate/);
    assert.match(src, /priorAnswer:\s*isDocumentElaborate/);
    assert.match(src, /DocumentSourcesModal/);
    assert.match(src, /showDocumentSourcesButton/);
    assert.doesNotMatch(src, /skipUserBubble:\s*true/);
    assert.doesNotMatch(src, /replaceBotMessageId/);
  });

  it('ConnectionsSection shows ingest + retry, hides schema refresh for documents', () => {
    const src = read('ConnectionsSection.jsx');
    assert.match(src, /retryDocumentIngest/);
    assert.match(src, /isDocumentConnection/);
    assert.match(src, /Retry ingest/);
  });

  it('AdminQueryPlayground uses answer API and skips schema for documents', () => {
    const src = read('AdminQueryPlayground.jsx');
    assert.match(src, /answerDocumentConnection/);
    assert.match(src, /isDocumentConnection/);
    assert.match(src, /document_answer/);
    assert.match(src, /Schema, SQL preview/);
  });
});
