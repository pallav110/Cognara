/**
 * Contract: an inline `[PDF + N]` marker must resolve to the passage the
 * backend meant.
 *
 * The backend numbers the Sources list, and the client resolves a marker
 * by indexing into that same list. Two lists had to stay in step:
 *
 * - the rendered Sources list (chunk citations plus table-cell pins)
 * - the structured `citations` array
 *
 * `citations` held only label strings, so the client could not recover the
 * page, score, chunk id or geometry -- it fell back to parsing the label
 * and every citation came out bare. A marker could then bind to a
 * table-cell pin that carries no chunk at all.
 *
 * The backend now sends `citation_details`: the structured citations in
 * Sources order. This test pins that alignment.
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { extractDocumentSourceEntries } from './documentConnection.js';
import { rewriteCitationMarkers, resolveCitationByIndex } from './documentCitations.js';

const MESSAGE = {
  content: [
    'The warranty is 24 months. [PDF + 1]',
    '',
    '**Sources**',
    '- a.pdf p.3',
    '- b.pdf p.9',
    '- a.pdf p.4 table:t0 r1c0',
  ].join('\n'),
  connectionId: 7,
  citations: ['a.pdf p.3', 'b.pdf p.9'],
  table_cell_citations: ['a.pdf p.4 table:t0 r1c0'],
  citation_details: [
    {
      citation: 'a.pdf p.3',
      filename: 'a.pdf',
      page_start: 3,
      page_end: 3,
      score: 1.25,
      chunk_id: 'job-a::chunk-0',
      connection_id: 11,
      text_preview: 'The warranty is 24 months.',
      block_ids: ['b1'],
      passages: [{ page_number: 3 }],
    },
    {
      citation: 'b.pdf p.9',
      filename: 'b.pdf',
      page_start: 9,
      page_end: 9,
      score: 0.8,
      chunk_id: 'job-b::chunk-1',
      connection_id: 12,
      text_preview: 'Support is available weekdays.',
      block_ids: [],
      passages: [],
    },
    {
      citation: 'a.pdf p.4 table:t0 r1c0',
      filename: 'a.pdf',
      page_start: null,
      page_end: null,
      score: null,
      chunk_id: null,
      connection_id: 11,
      is_table_cell_pin: true,
      table_cell_citations: ['a.pdf p.4 table:t0 r1c0'],
      text_preview: '',
      block_ids: [],
      passages: [],
    },
  ],
};

test('the sources list is the union of chunk citations and cell pins', () => {
  const { sources } = extractDocumentSourceEntries(MESSAGE);
  assert.equal(sources.length, 3);
  assert.equal(sources[0], 'a.pdf p.3');
  assert.equal(sources[1], 'b.pdf p.9');
  assert.equal(sources[2], 'a.pdf p.4 table:t0 r1c0');
});

test('each source resolves to its structured detail', () => {
  const { citations } = extractDocumentSourceEntries(MESSAGE);
  assert.equal(citations.length, 3);

  assert.equal(citations[0].page_start, 3);
  assert.equal(citations[0].score, 1.25);
  assert.equal(citations[0].chunk_id, 'job-a::chunk-0');
  assert.equal(citations[0].connection_id, 11);
  assert.deepEqual(citations[0].block_ids, ['b1']);

  assert.equal(citations[1].page_start, 9);
  assert.equal(citations[1].connection_id, 12);
});

test('the cell pin keeps its identity and is not given a fake page', () => {
  const { citations } = extractDocumentSourceEntries(MESSAGE);
  const pin = citations[2];
  assert.equal(pin.citation, 'a.pdf p.4 table:t0 r1c0');
  assert.equal(pin.page_start, null, 'a cell pin must not claim a page it does not have');
  assert.equal(pin.chunk_id, null, 'a cell pin has no chunk of its own');
  assert.equal(pin.score, null);
});

test('the marker index matches the sources position', () => {
  const { citations } = extractDocumentSourceEntries(MESSAGE);
  // `[PDF + 1]` must resolve to the first Sources entry.
  const resolved = resolveCitationByIndex(citations, 1);
  assert.ok(resolved);
  assert.equal(resolved.citation, 'a.pdf p.3');
  assert.equal(resolved.page_start, 3);
  assert.equal(resolved.chunk_id, 'job-a::chunk-0');
});

test('a marker beyond the sources list is left as literal text', () => {
  const { citations } = extractDocumentSourceEntries(MESSAGE);
  const out = rewriteCitationMarkers('Claim [PDF + 9]', citations.length);
  assert.equal(out, 'Claim [PDF + 9]');
});

test('a marker within range is rewritten', () => {
  const { citations } = extractDocumentSourceEntries(MESSAGE);
  const out = rewriteCitationMarkers('Claim [PDF + 2]', citations.length);
  assert.ok(out.includes('cite://2'));
});
