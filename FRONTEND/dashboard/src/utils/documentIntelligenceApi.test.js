/**
 * Contract tests for document-as-connection helpers.
 * Run: node --test src/utils/documentIntelligenceApi.test.js
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import {
  isDocumentConnection,
  isDocumentIngestComplete,
  isDocumentIngestActive,
  validateDocumentFile,
  appendPendingDocumentFiles,
  normalizeIngestStatus,
  resolveDocumentIngestStage,
  DOCUMENT_INGEST_STAGES,
  resolveFailedStageIndex,
  resolveParsePageNumber,
  humanizeSeconds,
  buildDocumentConnectionPayload,
  pickDocumentAnswerText,
  documentAnswerHasEmbeddedSources,
  documentAnswerIsAbstainPhrase,
  documentAnswerIsNonElaborateReply,
  shouldShowDocumentElaborate,
  extractDocumentSourceEntries,
  documentMessageHasSources,
  stripDocumentAnswerSources,
} from './documentConnection.js';

const __dirname = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(__dirname, 'documentIntelligenceApi.js'), 'utf8');

describe('documentIntelligenceApi routes', () => {
  it('targets connection-scoped ingest + answer, not job ingest list', () => {
    assert.match(src, /\/document-sources\/upload/);
    assert.match(src, /\/file-sources\/upload/);
    assert.match(src, /\/connections\/\$\{/);
    assert.match(src, /ingest-status/);
    assert.match(src, /ingest\/retry/);
    assert.match(src, /\/answer/);
    assert.match(src, /\/answer\/stream/);
    assert.match(src, /export function documentAnswerStreamUrl/);
    assert.match(src, /export function buildDocumentAnswerRequest/);
    assert.match(src, /\/documents/);
    assert.match(src, /export async function addDocumentToConnection/);
    assert.doesNotMatch(src, /\/document-intelligence\/ingest\?/);
    assert.doesNotMatch(src, /port: ['"]0['"]/);
    assert.doesNotMatch(src, /__duckdb__/);
  });

  it('exports waitForDocumentIngest for callers that need blocking poll', () => {
    assert.match(src, /export async function waitForDocumentIngest/);
    assert.match(src, /export const waitForIngest = waitForDocumentIngest/);
  });

  it('builds answer payload with user_message for chat-style Elaborate', () => {
    assert.match(src, /payload\.user_message/);
    assert.match(src, /DOCUMENT_ELABORATE_USER_TEXT/);
  });
});

describe('document connection helpers', () => {
  it('branches on type === document', () => {
    assert.equal(isDocumentConnection({ type: 'document' }), true);
    assert.equal(isDocumentConnection({ type: 'excel' }), false);
    assert.equal(isDocumentConnection({ type: 'postgresql' }), false);
  });

  it('treats completed ingest as ready', () => {
    assert.equal(isDocumentIngestComplete({ ingest_status: 'completed' }), true);
    assert.equal(isDocumentIngestComplete({ ingest_status: 'queued' }), false);
    assert.equal(isDocumentIngestComplete({ isConnected: 1 }), true);
    assert.equal(isDocumentIngestActive({ ingest_status: 'processing' }), true);
    assert.equal(isDocumentIngestActive({ status: 'queued' }), true);
  });

  it('rejects bad extensions and files over 100MB', () => {
    assert.equal(validateDocumentFile({ name: 'a.pdf', size: 10 }).ok, true);
    assert.equal(validateDocumentFile({ name: 'a.docx', size: 10 }).ok, true);
    assert.equal(validateDocumentFile({ name: 'a.xlsx', size: 10 }).ok, true);
    // The UI must offer exactly what the backend accepts. Docling parses
    // every format on the backend's list, so these are accepted now --
    // they used to be refused because the server's list was narrower.
    assert.equal(validateDocumentFile({ name: 'a.md', size: 10 }).ok, true);
    assert.equal(validateDocumentFile({ name: 'a.csv', size: 10 }).ok, true);
    assert.equal(validateDocumentFile({ name: 'a.pptx', size: 10 }).ok, true);
    // A format neither side accepts is still refused.
    assert.equal(validateDocumentFile({ name: 'a.exe', size: 10 }).ok, false);
    assert.equal(validateDocumentFile({ name: 'a.zip', size: 10 }).ok, false);
    assert.equal(validateDocumentFile({ name: 'a.pdf', size: 101 * 1024 * 1024 }).ok, false);
  });

  it('shows Elaborate for document bot answers with prompt', () => {
    const connections = [{ id: 42, type: 'document', connectionName: 'papers' }];
    const message = {
      type: 'bot',
      prompt: 'what is bert about?',
      content: 'Summary\nBERT uses MLM.',
      connectionId: 42,
    };
    assert.equal(shouldShowDocumentElaborate(message, { connections, connectionId: 42 }), true);
    assert.equal(
      shouldShowDocumentElaborate(
        { ...message, content: "Hello! I can answer questions about the documents on this connection." },
        { connections, connectionId: 42 },
      ),
      false,
    );
    assert.equal(shouldShowDocumentElaborate({ ...message, abstained: true }, { connections }), false);
    assert.equal(
      shouldShowDocumentElaborate({ ...message, documentDetailLevel: 'elaborate' }, { connections }),
      false,
    );
    assert.equal(
      shouldShowDocumentElaborate({ ...message, documentStreaming: true }, { connections, connectionId: 42 }),
      false,
    );
    assert.equal(
      shouldShowDocumentElaborate(
        {
          ...message,
          content: "I checked try 1, but this information isn't available in any of the attached knowledge.",
        },
        { connections, connectionId: 42 },
      ),
      false,
    );
    assert.equal(
      shouldShowDocumentElaborate(
        { ...message, answer_kind: 'not_available' },
        { connections, connectionId: 42 },
      ),
      false,
    );
    assert.equal(
      shouldShowDocumentElaborate({ ...message, content: '' }, { connections, connectionId: 42 }),
      false,
    );
    assert.equal(documentAnswerIsAbstainPhrase('The document does not state this.'), true);
    assert.equal(
      documentAnswerIsNonElaborateReply(
        "I checked try 1, but this information isn't available in any of the attached knowledge.",
      ),
      true,
    );
  });

  it('prefers content over answer and detects embedded Sources', () => {
    const md = 'NovaPhone X2: **39,999**, 1-year warranty.\n\n**Sources**\n- source.pdf p.8 l.6-7';
    assert.equal(pickDocumentAnswerText({ content: md, answer: 'ignored' }), md);
    assert.equal(pickDocumentAnswerText({ answer: 'fallback only' }), 'fallback only');
    assert.equal(documentAnswerHasEmbeddedSources(md), true);
    assert.equal(documentAnswerHasEmbeddedSources('plain'), false);
  });

  it('extracts Sources for modal and strips them from display body', () => {
    const md = [
      'BERT uses masked language modeling.',
      '',
      '**Sources**',
      '- bert_pretraining.pdf p.3-4',
      '- attention_is_all_you_need.pdf p.5 l.8-11',
      '',
      '**Table cells**',
      '- sheet:QA Prompts table:table-1 r0c0-r10c3',
    ].join('\n');
    assert.equal(
      stripDocumentAnswerSources(md),
      'BERT uses masked language modeling.',
    );
    const entries = extractDocumentSourceEntries({ content: md });
    assert.deepEqual(entries.sources, [
      'bert_pretraining.pdf p.3-4',
      'attention_is_all_you_need.pdf p.5 l.8-11',
    ]);
    assert.deepEqual(entries.tableCells, [
      'sheet:QA Prompts table:table-1 r0c0-r10c3',
    ]);
    assert.equal(documentMessageHasSources({ content: md }), true);
    assert.equal(documentMessageHasSources({ content: 'plain answer' }), false);
    assert.equal(
      documentMessageHasSources({ content: 'plain', citations: ['doc.pdf p.1'] }),
      true,
    );
  });

  it('appends pending files, skips dups, rejects bad types', () => {
    const a = { name: 'a.pdf', size: 10, lastModified: 1 };
    const dup = { name: 'a.pdf', size: 10, lastModified: 1 };
    const bad = { name: 'a.exe', size: 10, lastModified: 2 };
    const b = { name: 'b.docx', size: 20, lastModified: 3 };
    const out = appendPendingDocumentFiles([a], [dup, bad, b]);
    assert.equal(out.files.length, 2);
    assert.equal(out.files[1].name, 'b.docx');
    assert.equal(out.errors.length, 1);
    assert.match(out.errors[0], /exe|unsupported/i);
  });

  it('normalizes ingest files[] and synthesizes one file when missing', () => {
    const multi = normalizeIngestStatus({
      connection_id: 42,
      filename: '2 documents',
      status: 'processing',
      percent: 40,
      files: [
        { filename: 'a.pdf', status: 'completed', percent: 100 },
        { filename: 'b.docx', status: 'processing', percent: 40, ingest_job_id: 'j2' },
      ],
    });
    assert.equal(multi.files.length, 2);
    assert.equal(multi.files[1].ingest_job_id, 'j2');

    const single = normalizeIngestStatus({
      connection_id: 7,
      filename: 'solo.pdf',
      status: 'queued',
      percent: 0,
    });
    assert.equal(single.files.length, 1);
    assert.equal(single.files[0].filename, 'solo.pdf');
    assert.equal(single.files[0].status, 'queued');
  });

  it('carries ingest liveness stamps through normalizeIngestStatus and per-file rows', () => {
    const status = normalizeIngestStatus({
      connection_id: 3,
      filename: 'big.pdf',
      status: 'processing',
      percent: 35,
      step: 'parsing',
      pages_count: 777,
      created_at: '2026-10-19T07:48:21+00:00',
      updated_at: '2026-10-19T08:05:00+00:00',
      step_started_at: '2026-10-19T08:04:55+00:00',
      elapsed_seconds: 1000,
      stall_seconds: 5,
      files: [{
        filename: 'big.pdf',
        status: 'processing',
        percent: 35,
        step: 'parsing',
        pages_count: 777,
        updated_at: '2026-10-19T08:05:00+00:00',
        elapsed_seconds: 1000,
        stall_seconds: 5,
      }],
    });
    assert.equal(status.updated_at, '2026-10-19T08:05:00+00:00');
    assert.equal(status.step_started_at, '2026-10-19T08:04:55+00:00');
    assert.equal(status.elapsed_seconds, 1000);
    assert.equal(status.stall_seconds, 5);
    // Files must carry them too — the multi-file list is where a stall is visible.
    assert.equal(status.files[0].elapsed_seconds, 1000);
    assert.equal(status.files[0].updated_at, '2026-10-19T08:05:00+00:00');
    assert.equal(status.files[0].stall_seconds, 5);
  });

  it('resolves a distinct stage label per step (regression: all steps said "Parsing…")', () => {
    const labelFor = (step) => resolveDocumentIngestStage({ status: 'processing', step }).active;

    assert.equal(labelFor('parsing'), 'Parsing…');
    assert.equal(labelFor('chunking'), 'Chunking…');
    assert.equal(labelFor('indexing'), 'Indexing…');
    assert.equal(labelFor('downloading'), 'Downloading…');

    // Every known step must map to its own label — never a shared "Parsing…".
    const labels = DOCUMENT_INGEST_STAGES
      .filter((s) => s.key !== 'completed')
      .map((s) => labelFor(s.key));
    assert.equal(new Set(labels).size, labels.length, `labels collided: ${labels.join(', ')}`);

    assert.equal(resolveDocumentIngestStage({ status: 'completed', step: 'completed' }).key, 'completed');
    assert.equal(resolveDocumentIngestStage({ status: 'failed', step: 'failed' }).key, 'failed');
  });

  it('falls back to the raw step for an unknown backend stage instead of mislabeling it', () => {
    const stage = resolveDocumentIngestStage({ status: 'processing', step: 'enriching' });
    assert.equal(stage.isKnown, false);
    assert.equal(stage.key, 'enriching');
    assert.match(stage.active, /enriching/);
    assert.doesNotMatch(stage.active, /Parsing/);
  });

  it('gives every stage a plain-language description a non-technical user can read', () => {
    for (const stage of DOCUMENT_INGEST_STAGES) {
      assert.ok(stage.human, `${stage.key} is missing a human label`);
      // Never leak the raw identifier into user-facing copy.
      assert.doesNotMatch(stage.human, /[_-]/, `${stage.key} human copy looks technical`);
    }
  });

  it('explains a failed ingest in words instead of showing the raw step', () => {
    const dispatch = resolveDocumentIngestStage({ status: 'failed', step: 'dispatch_failed' });
    assert.equal(dispatch.key, 'failed');
    assert.doesNotMatch(dispatch.active, /dispatch_failed/);
    assert.match(dispatch.active, /start/i);

    const stale = resolveDocumentIngestStage({ status: 'failed', step: 'stale_expired' });
    assert.doesNotMatch(stale.active, /stale_expired/);
    assert.match(stale.active, /too long/i);

    // A failure with no known step still says something human.
    const bare = resolveDocumentIngestStage({ status: 'failed', step: null });
    assert.doesNotMatch(bare.active, /null|undefined/);
  });

  it('maps a parse percent back to a page number, and refuses when it cannot', () => {
    // 20% is "parse started", 50% is "every page read" (55 belongs to chunking).
    assert.equal(resolveParsePageNumber(20, 777), 0);
    assert.equal(resolveParsePageNumber(35, 100), 50);
    assert.equal(resolveParsePageNumber(50, 777), 777);
    // Never overshoot the document, and never go negative.
    assert.equal(resolveParsePageNumber(55, 100), 100);
    assert.equal(resolveParsePageNumber(10, 100), 0);
    // No trustworthy inputs -> no page number (the UI must then stay indeterminate).
    assert.equal(resolveParsePageNumber(null, 100), null);
    assert.equal(resolveParsePageNumber(35, 0), null);
    assert.equal(resolveParsePageNumber(35, null), null);
    assert.equal(resolveParsePageNumber(35, 'abc'), null);
  });

  it('humanizes durations without showing raw seconds counts', () => {
    assert.equal(humanizeSeconds(0), '0s');
    assert.equal(humanizeSeconds(38), '38s');
    assert.equal(humanizeSeconds(60), '1m');
    assert.equal(humanizeSeconds(724), '12m 4s');
    assert.equal(humanizeSeconds(3600), '1h');
    assert.equal(humanizeSeconds(7500), '2h 5m');
    assert.equal(humanizeSeconds(null), null);
    assert.equal(humanizeSeconds(-5), null);
    assert.equal(humanizeSeconds('nope'), null);
  });

  it('places a failed ingest at the stage it died in, and never past it', () => {
    // percent is written when a stage *begins*, so the stage it points at did not
    // finish — it is the failure, not a completed step.
    assert.equal(resolveFailedStageIndex({ percent: 0 }), 0);   // died before starting
    assert.equal(resolveFailedStageIndex({ percent: 5 }), 1);   // died downloading
    assert.equal(resolveFailedStageIndex({ percent: 20 }), 2);  // died parsing (parse floor)
    assert.equal(resolveFailedStageIndex({ percent: 35 }), 2);  // mid-parse heartbeat
    assert.equal(resolveFailedStageIndex({ percent: 54 }), 2);  // last parse value
    assert.equal(resolveFailedStageIndex({ percent: 55 }), 3);  // died chunking
    assert.equal(resolveFailedStageIndex({ percent: 75 }), 4);  // died indexing
    // Indexing is the furthest a run can die and still be reported failed; completed
    // ingests are never routed through the failure branch.
    assert.equal(resolveFailedStageIndex({ percent: 100 }), 5);

    // No percent -> no position. The caller must then show the failure alone rather
    // than ticking every stage done ahead of it.
    assert.equal(resolveFailedStageIndex({ percent: null }), -1);
    assert.equal(resolveFailedStageIndex({}), -1);
    assert.equal(resolveFailedStageIndex({ percent: 'abc' }), -1);
  });

  it('create payload has type document and no dummy SQL fields', () => {
    const payload = buildDocumentConnectionPayload({
      connectionName: 'research_ppr.pdf',
      fileUrl: 'https://example.com/doc.pdf',
      visibility: 'personal',
      role_permissions: [],
    });
    assert.equal(payload.type, 'document');
    assert.equal(payload.host, 'https://example.com/doc.pdf');
    assert.equal(payload.database, payload.host);
    assert.equal('port' in payload, false);
    assert.equal('username' in payload, false);
    assert.equal('password' in payload, false);
  });
});
