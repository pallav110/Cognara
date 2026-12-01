import test from 'node:test';
import assert from 'node:assert/strict';

import {
  bboxToCssRect,
  highlightRectsFromStoredGeometry,
  normalizeForMatch,
  findPassageInPage,
  mergeLineRects,
  highlightStatus,
} from './pdfHighlight.js';

// The real stored box for page 247 of the Goodfellow PDF, and the page's real
// point size (US Letter). Exercises the BOTTOMLEFT conversion end to end.
const REAL_BBOX = { l: 10.415, t: 404.34495, r: 395.66, b: 139.66, coord_origin: 'BOTTOMLEFT' };
const PAGE = { pageWidth: 612, pageHeight: 792 };
const VIEW = { ...PAGE, renderedWidth: 612, renderedHeight: 792 };

test('bottom-left bbox converts to the correct top-down css rect', () => {
  const rect = bboxToCssRect(REAL_BBOX, VIEW);
  assert.ok(rect);
  // y grows upward from the bottom, so top = pageHeight - t.
  assert.equal(Math.round(rect.top + 3), Math.round(792 - 404.34495));
  assert.equal(Math.round(rect.height - 6), Math.round(404.34495 - 139.663654));
  assert.equal(Math.round(rect.left + 3), 10);
});

test('scale follows the rendered width, not the point size', () => {
  const at2x = bboxToCssRect(REAL_BBOX, { ...PAGE, renderedWidth: 1224, renderedHeight: 1584 });
  const at1x = bboxToCssRect(REAL_BBOX, VIEW);
  // Padding is a fixed 3px inset on every side, so remove it before comparing:
  // the underlying box must scale exactly with the rendered width.
  assert.ok(Math.abs((at2x.width - 6) - (at1x.width - 6) * 2) < 0.01);
  assert.ok(Math.abs((at2x.left + 3) - (at1x.left + 3) * 2) < 0.01);
  assert.ok(Math.abs((at2x.height - 6) - (at1x.height - 6) * 2) < 0.01);
});

test('top-left origin is honored rather than assumed', () => {
  const rect = bboxToCssRect(
    { l: 10, t: 100, r: 200, b: 130, coord_origin: 'TOPLEFT' },
    VIEW
  );
  assert.equal(Math.round(rect.top + 3), 100);
  assert.equal(Math.round(rect.height - 6), 30);
});

test('impossible geometry yields null, never a placeholder rect', () => {
  assert.equal(bboxToCssRect(null, VIEW), null);
  assert.equal(bboxToCssRect({ l: 1, t: 2 }, VIEW), null);
  assert.equal(bboxToCssRect({ l: 10, t: 10, r: 10, b: 10 }, VIEW), null); // zero area
  assert.equal(bboxToCssRect(REAL_BBOX, { ...VIEW, renderedWidth: NaN }), null);
  assert.equal(bboxToCssRect({ ...REAL_BBOX, coord_origin: 'SIDEWAYS' }, VIEW), null);
});

test('stored geometry yields one rect per block plus an uncovered union', () => {
  const passages = [{
    page_number: 247,
    bbox: { l: 10, t: 300, r: 400, b: 100, coord_origin: 'BOTTOMLEFT' },
    blocks: [
      { block_id: 'a', bbox: { l: 10, t: 300, r: 400, b: 200, coord_origin: 'BOTTOMLEFT' } },
      { block_id: 'b', bbox: { l: 10, t: 200, r: 400, b: 100, coord_origin: 'BOTTOMLEFT' } },
    ],
  }];
  const rects = highlightRectsFromStoredGeometry(passages, VIEW);
  assert.equal(rects.filter((r) => r.kind === 'block').length, 2);
  assert.equal(rects.filter((r) => r.kind === 'union').length, 1);
});

test('a single-block passage does not double-draw a union box', () => {
  const only = { l: 10, t: 300, r: 400, b: 200, coord_origin: 'BOTTOMLEFT' };
  const rects = highlightRectsFromStoredGeometry(
    [{ page_number: 1, bbox: only, blocks: [{ block_id: 'a', bbox: only }] }],
    VIEW
  );
  assert.equal(rects.length, 1);
  assert.equal(rects[0].kind, 'block');
});

test('blocks without bboxes contribute nothing', () => {
  const rects = highlightRectsFromStoredGeometry(
    [{ page_number: 1, bbox: null, blocks: [{ block_id: 'a', bbox: null }, { block_id: 'b' }] }],
    VIEW
  );
  assert.deepEqual(rects, []);
});

test('normalization folds quotes, dashes and whitespace but not words', () => {
  assert.equal(
    normalizeForMatch('  The “model”  uses  —  noise.\n'),
    'the "model" uses - noise.'
  );
  assert.equal(normalizeForMatch('cat'), 'cat');
  assert.notEqual(normalizeForMatch('cat'), 'dog');
});

test('finds a whole passage and a prefix of a chunk that starts mid-page', () => {
  const page = 'Some preceding text. Injecting noise at the output targets can be harmful. More text follows.';
  const whole = findPassageInPage(page, 'Injecting noise at the output targets can be harmful.');
  assert.ok(whole);
  assert.equal(whole.end - whole.start, 'Injecting noise at the output targets can be harmful.'.length);

  const prefix = findPassageInPage(
    page,
    'More text follows. This tail belongs to the next page entirely.'
  );
  assert.ok(prefix, 'a chunk spanning two pages must still match its visible part');
});

test('a passage that is not on the page returns null, not a guess', () => {
  assert.equal(findPassageInPage('unrelated content here', 'a completely different passage'), null);
  assert.equal(findPassageInPage('', 'anything at all'), null);
  assert.equal(findPassageInPage('short', 'short'), null); // below minChars
});

test('normalized offsets are not reused as original positions', () => {
  // The page has doubled spaces, so a normalized-offset would point at the
  // wrong character in the original string. matchTextLayer maps each span by
  // its own text, which is why that offset is only ever used on normalized text.
  const page = 'Alpha   Beta    Gamma and delta';
  const hit = findPassageInPage(page, 'Beta Gamma and delta');
  assert.ok(hit);
  assert.equal(normalizeForMatch(page).slice(hit.start, hit.end), 'beta gamma and delta');
  assert.notEqual(page.slice(hit.start, hit.end), 'Beta Gamma and delta');
});

test('mergeLineRects collapses same-line fragments and keeps separate lines', () => {
  const merged = mergeLineRects([
    { left: 10, top: 100, width: 50, height: 12 },
    { left: 62, top: 100, width: 40, height: 12 },
    { left: 10, top: 120, width: 90, height: 12 },
  ]);
  assert.equal(merged.length, 2);
  assert.equal(Math.round(merged[0].width), 92);
  assert.equal(merged[1].top, 120);
});

test('highlight status never claims stored geometry without rects', () => {
  assert.equal(highlightStatus({ rects: [], hadStoredGeometry: true, hadPassageText: true }), 'excerpt');
  assert.equal(highlightStatus({ rects: [{ left: 0 }], hadStoredGeometry: true, hadPassageText: true }), 'stored');
  assert.equal(highlightStatus({ rects: [{ left: 0 }], hadStoredGeometry: false, hadPassageText: true }), 'text');
  assert.equal(highlightStatus({ rects: [], hadStoredGeometry: false, hadPassageText: false }), 'none');
});
