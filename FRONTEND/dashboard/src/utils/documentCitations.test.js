import test from 'node:test';
import assert from 'node:assert/strict';

import {
  normalizeCitation,
  normalizeCitations,
  resolveCitationByIndex,
  citationTargetPage,
  passagesForPage,
  formatPageLabel,
  formatRetrievalScore,
  parseCitationLabel,
  citationKey,
  rewriteCitationMarkers,
  parseCitationHref,
  parseCollapsedCitationHref,
  COLLAPSED_CITE_URL_RE,
  CITATION_URL_RE,
  shortenFilename,
} from './documentCitations.js';

test('formats single pages and spans', () => {
  assert.equal(formatPageLabel(172, 172), 'p. 172');
  assert.equal(formatPageLabel(14, 16), 'pp. 14–16');
  assert.equal(formatPageLabel(null, null), '');
  assert.equal(formatPageLabel(0, 0), '');
});

test('parses a citation label without inventing a page', () => {
  assert.deepEqual(parseCitationLabel('DeepLearning.pdf p.172 l.3'), {
    filename: 'DeepLearning.pdf',
    page_start: 172,
    page_end: 172,
  });
  assert.deepEqual(parseCitationLabel('Report.pdf p.14-16'), {
    filename: 'Report.pdf',
    page_start: 14,
    page_end: 16,
  });
  assert.equal(parseCitationLabel('no page here').page_start, null);
});

test('normalizes a rich citation and keeps stored geometry verbatim', () => {
  const passage = {
    page_index: 246,
    page_number: 247,
    page_label: 'p.247',
    bbox: { l: 10.4, t: 404.3, r: 395.6, b: 139.6, coord_origin: 'BOTTOMLEFT' },
    text: 'Injected noise',
    blocks: [{ block_id: 'text-1671', page: 247, bbox: { l: 10.4, t: 404.3, r: 395.6, b: 139.6 } }],
  };
  const c = normalizeCitation({
    citation: 'DeepLearning.pdf p.247 l.3',
    filename: 'DeepLearning.pdf',
    page_start: 247,
    page_end: 247,
    connection_id: 7,
    block_ids: ['text-1671'],
    passages: [passage],
  }, { index: 1 });

  assert.equal(c.index, 1);
  assert.equal(c.page_label, 'p. 247');
  assert.equal(c.connection_id, 7);
  assert.equal(c.block_ids[0], 'text-1671');
  assert.equal(c.passages.length, 1);
  assert.deepEqual(c.passages[0].bbox, passage.bbox);
  assert.equal(passagesForPage(c, 247).length, 1);
  assert.equal(passagesForPage(c, 248).length, 0);
});

test('a citation with no page stays pageless rather than defaulting to 1', () => {
  const c = normalizeCitation({ citation: 'indexed document', filename: 'x.pdf' }, { index: 3 });
  assert.equal(c.page_start, null);
  assert.equal(c.page_label, '');
  assert.equal(citationTargetPage(c), null);
});

test('resolveCitationByIndex is 1-based and bounds-checked', () => {
  const list = normalizeCitations([
    { citation: 'a.pdf p.1', page_start: 1 },
    { citation: 'b.pdf p.9', page_start: 9 },
  ]);
  assert.equal(resolveCitationByIndex(list, 1).filename, 'a.pdf');
  assert.equal(resolveCitationByIndex(list, 2).page_start, 9);
  assert.equal(resolveCitationByIndex(list, 3), null);
  assert.equal(resolveCitationByIndex(list, 0), null);
  assert.equal(resolveCitationByIndex(list, null), null);
});

test('citationKey distinguishes sources and ignores index', () => {
  const a = normalizeCitation({ citation: 'a.pdf p.1', connection_id: 2, chunk_id: 'c1' }, { index: 1 });
  const b = normalizeCitation({ citation: 'a.pdf p.1', connection_id: 2, chunk_id: 'c1' }, { index: 5 });
  const c = normalizeCitation({ citation: 'a.pdf p.2', connection_id: 2, chunk_id: 'c1' }, { index: 1 });
  assert.equal(citationKey(a), citationKey(b));
  assert.notEqual(citationKey(a), citationKey(c));
});

// ── Regression: inline pills must actually resolve ──────────────────────────
// Two bugs made every inline citation pill disappear in production:
//   1. react-markdown's URL sanitizer rewrote `cite://N` to "" unless the
//      renderer supplied a urlTransform that keeps the internal scheme.
//   2. The href prefix is 7 chars ("cite://") but the reader sliced 6, giving
//      "/1" -> NaN -> the citation looked up at index NaN -> undefined -> the
//      marker fell through to a bare anchor showing just a number.
test('rewriteCitationMarkers converts only resolvable markers', () => {
  const out = rewriteCitationMarkers('Claim. [PDF + 1] More. [PDF + 9]', 2);
  assert.equal(out, 'Claim. [1](cite://1) More. [PDF + 9]');
});

test('rewriteCitationMarkers leaves a bare model marker alone', () => {
  assert.equal(rewriteCitationMarkers('Unmapped [7] marker', 2), 'Unmapped [7] marker');
});

test('rewriteCitationMarkers is a no-op with no citations', () => {
  assert.equal(rewriteCitationMarkers('Claim. [PDF + 1]', 0), 'Claim. [PDF + 1]');
});

test('parseCitationHref reads the index after the full prefix', () => {
  assert.equal(parseCitationHref('cite://1'), 1);
  assert.equal(parseCitationHref('cite://12'), 12);
  // The exact shape the old off-by-one produced must never resolve.
  assert.equal(parseCitationHref('cite:///1'), null);
  assert.equal(parseCitationHref('https://example.com'), null);
  assert.equal(parseCitationHref('cite://'), null);
  assert.equal(parseCitationHref(undefined), null);
});

test('every rewritten marker round-trips back to its citation index', () => {
  const count = 4;
  const content = Array.from({ length: count }, (_, i) => `[PDF + ${i + 1}]`).join(' ');
  const rewritten = rewriteCitationMarkers(content, count);
  const indices = [...rewritten.matchAll(/\]\((cite:[^)]+)\)/g)].map((m) => parseCitationHref(m[1]));
  assert.deepEqual(indices, [1, 2, 3, 4]);
});

test('CITATION_URL_RE accepts only the internal numeric scheme', () => {
  assert.ok(CITATION_URL_RE.test('cite://3'));
  assert.ok(!CITATION_URL_RE.test('cite://3abc'));
  assert.ok(!CITATION_URL_RE.test('javascript:alert(1)'));
  assert.ok(!CITATION_URL_RE.test('https://evil.example'));
});

// ── Collapsed citation groups ───────────────────────────────────────────────
// The backend collapses a run of chips into one marker:
//   `[PDF + 1-4](cite://group/1,2,3,4)`
// Its *text* is also a marker, so the rewrite pass used to match it and
// replace the text with a single-chip link -- which left the href behind as
// literal text. The reader saw one pill followed by `(cite://group/1,2,3,4)`.
test('rewriteCitationMarkers leaves a collapsed group untouched', () => {
  const collapsed = 'Answer here [PDF + 1-4](cite://group/1,2,3,4) end.';
  assert.equal(rewriteCitationMarkers(collapsed, 4), collapsed);
});

test('a collapsed group survives alongside a plain chip', () => {
  const out = rewriteCitationMarkers(
    'First [PDF + 1-4](cite://group/1,2,3,4) then [PDF + 2] end.',
    4,
  );
  assert.ok(out.includes('[PDF + 1-4](cite://group/1,2,3,4)'));
  assert.ok(out.includes('[2](cite://2)'));
  // The href must never be left orphaned as visible text. It is always
  // either a link target or gone -- never a bare `(cite://group/...)`.
  assert.equal(out.match(/\(cite:\/\/group\/1,2,3,4\)/g).length, 1);
  assert.equal(out.match(/\[PDF \+ 1-4\]/g).length, 1);
  assert.ok(!/\(cite:\/\/group\//.test(out.replace(/\]\(cite:\/\/group\/1,2,3,4\)/g, '')));
});

test('parseCollapsedCitationHref reads the chip list back out', () => {
  assert.deepEqual(parseCollapsedCitationHref('cite://group/1,2,3,4'), [1, 2, 3, 4]);
  assert.deepEqual(parseCollapsedCitationHref('cite://group/7'), [7]);
  assert.equal(parseCollapsedCitationHref('cite://1'), null);
  assert.equal(parseCollapsedCitationHref('cite://group/'), null);
  assert.equal(parseCollapsedCitationHref('cite://group/a,b'), null);
  assert.equal(parseCollapsedCitationHref(undefined), null);
});

test('COLLAPSED_CITE_URL_RE accepts only the internal group scheme', () => {
  assert.ok(COLLAPSED_CITE_URL_RE.test('cite://group/1,2'));
  assert.ok(!COLLAPSED_CITE_URL_RE.test('cite://group/1,2)'));
  assert.ok(!COLLAPSED_CITE_URL_RE.test('https://evil.example/group/1'));
  assert.ok(!COLLAPSED_CITE_URL_RE.test('javascript:alert(1)'));
});

// ── Pill labels ─────────────────────────────────────────────────────────────
test('shortenFilename drops our ingest prefix and the content hash', () => {
  const out = shortenFilename('doc_intel_02_DeepLearning_Goodfellow_2016_1790781573187222851.pdf');
  assert.ok(out.length <= 28, `got ${out.length}: ${out}`);
  assert.match(out, /DeepLearning/);
  assert.ok(!out.startsWith('doc_intel_'), out);
});

test('shortenFilename leaves an already-short name alone', () => {
  assert.equal(shortenFilename('Report.pdf'), 'Report.pdf');
});

test('shortenFilename never returns an empty label', () => {
  assert.equal(shortenFilename(''), 'Document');
  assert.equal(shortenFilename(null), 'Document');
});

test('shortenFilename keeps the extension so the type is still visible', () => {
  const out = shortenFilename('a'.repeat(80) + '.pdf');
  assert.ok(out.endsWith('.pdf'), out);
  assert.ok(out.includes('…'), out);
});

// ── Retrieval score display (no blind ×100 scaling) ──────────────────────────

test('formatRetrievalScore turns a declared probability into a percent', () => {
  assert.equal(formatRetrievalScore(0.87, { scoreIsProbability: true }), '87%');
  assert.equal(formatRetrievalScore(0.5, { scoreIsProbability: true }), '50%');
  assert.equal(formatRetrievalScore(1, { scoreIsProbability: true }), '100%');
  assert.equal(formatRetrievalScore(0, { scoreIsProbability: true }), '0%');
});

test('formatRetrievalScore does not present a relevance metric as a percent', () => {
  // BM25 and RRF are relevance metrics, not probabilities. A BM25 score of
  // 0.0 is a weak match, not "0% likely" -- so it is shown raw unless the
  // backend says it is a probability.
  assert.equal(formatRetrievalScore(0.87), '0.87');
  assert.equal(formatRetrievalScore(0.5), '0.50');
  assert.equal(formatRetrievalScore(0), '0.00');
  assert.equal(formatRetrievalScore(1), '1.00');
});

test('formatRetrievalScore shows a raw relevance metric as-is', () => {
  assert.equal(formatRetrievalScore(17.99), '17.99');
  assert.equal(formatRetrievalScore(1865), '1865.00');
  assert.equal(formatRetrievalScore(-3.5), '-3.50');
});

test('formatRetrievalScore returns null when there is no score', () => {
  assert.equal(formatRetrievalScore(null), null);
  assert.equal(formatRetrievalScore(undefined), null);
  assert.equal(formatRetrievalScore(''), null);
  assert.equal(formatRetrievalScore(false), null);
  assert.equal(formatRetrievalScore('not-a-number'), null);
});

