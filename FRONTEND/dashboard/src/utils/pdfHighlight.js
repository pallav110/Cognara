/**
 * Exact passage highlighting for the PDF viewer.
 *
 * Three strategies, in order of precision:
 *
 *   Level 1 — stored bounding boxes. The ingest pipeline already recorded real
 *             Docling geometry per block. If the citation carries it, the
 *             highlight is the true position of the passage, not an estimate.
 *   Level 2 — text-layer matching. When no boxes were stored, the passage text
 *             is located in the page's real text layer and the matching spans
 *             are measured from the DOM. Positions come from the browser's own
 *             layout, so they are correct without being stored.
 *   Level 3 — labeled excerpt. When neither works, no rectangle is drawn at
 *             all; the viewer shows the extracted excerpt beside the page and
 *             says it could not be pinned. A false highlight is worse than none.
 *
 * Everything here is pure except `matchTextLayer`, which reads a real text
 * layer element.
 */

const MIN_PASSAGE_CHARS = 12;

/**
 * Convert a stored Docling bbox into CSS pixels for a rendered page.
 *
 * Docling records PDF points with `coord_origin: BOTTOMLEFT` (y grows upward).
 * The viewer renders at some CSS width, so the scale is `renderedWidth /
 * pageWidthPt`. Callers pass the rendered width and the page's real point size
 * (react-pdf's `page.getViewport({ scale: 1 })`), never a guess.
 *
 * Returns `null` for anything that cannot be positioned — a missing box, a
 * non-finite number, an unsupported origin — so the caller falls back instead
 * of drawing at the wrong place.
 */
export function bboxToCssRect(bbox, { renderedWidth, renderedHeight, pageWidth, pageHeight, padding = 3 }) {
  if (!bbox || typeof bbox !== 'object') return null;
  const { l, t, r, b } = bbox;
  const nums = [l, t, r, b, renderedWidth, pageWidth, pageHeight];
  if (nums.some((v) => !Number.isFinite(Number(v)))) return null;
  if (Number(pageWidth) <= 0 || Number(pageHeight) <= 0) return null;

  const origin = String(bbox.coord_origin || 'BOTTOMLEFT').toUpperCase();
  const scaleX = Number(renderedWidth) / Number(pageWidth);
  const scaleY = Number(renderedHeight) / Number(pageHeight);

  const left = Math.min(Number(l), Number(r)) * scaleX;
  const right = Math.max(Number(l), Number(r)) * scaleX;

  let top;
  let bottom;
  if (origin === 'TOPLEFT') {
    top = Math.min(Number(t), Number(b)) * scaleY;
    bottom = Math.max(Number(t), Number(b)) * scaleY;
  } else if (origin === 'BOTTOMLEFT') {
    // y grows upward from the page bottom: the box's top edge is `t` above it.
    top = (Number(pageHeight) - Math.max(Number(t), Number(b))) * scaleY;
    bottom = (Number(pageHeight) - Math.min(Number(t), Number(b))) * scaleY;
  } else {
    return null;
  }

  const width = right - left;
  const height = bottom - top;
  if (!(width > 0) || !(height > 0)) return null;

  return {
    left: left - padding,
    top: top - padding,
    width: width + padding * 2,
    height: height + padding * 2,
  };
}

/**
 * Every highlight rectangle for one page, from stored geometry.
 *
 * One rect per stored block (so multi-line and multi-block passages light up
 * as they actually appear) plus the union box for the passage as a whole. The
 * union is only drawn when it adds area the block rects do not already cover,
 * which keeps a single-block passage from showing a doubled border.
 *
 * `blocks` may be missing bboxes; those blocks are skipped, never guessed.
 */
export function highlightRectsFromStoredGeometry(passages, viewport) {
  if (!Array.isArray(passages) || !passages.length) return [];
  if (!viewport || !Number.isFinite(Number(viewport.renderedWidth))) return [];

  const rects = [];
  const blockRects = [];
  for (const passage of passages) {
    for (const block of passage?.blocks || []) {
      const rect = bboxToCssRect(block?.bbox, viewport);
      if (rect) blockRects.push({ ...rect, blockId: block.block_id || '', kind: 'block' });
    }
  }
  rects.push(...blockRects);

  const union = passages
    .map((p) => bboxToCssRect(p?.bbox, viewport))
    .filter(Boolean);
  for (const rect of union) {
    const covered = blockRects.some(
      (b) =>
        Math.abs(b.left - rect.left) < 6 &&
        Math.abs(b.top - rect.top) < 6 &&
        Math.abs(b.width - rect.width) < 8 &&
        Math.abs(b.height - rect.height) < 8
    );
    if (!covered) rects.push({ ...rect, kind: 'union' });
  }
  return rects;
}

/**
 * Normalize text for matching without changing what is displayed.
 *
 * The DOM text layer and the extracted passage disagree on whitespace, smart
 * quotes, dashes and ligatures. Folding those is what lets `find` succeed; the
 * offsets this returns are into the *normalized* string, and `matchTextLayer`
 * maps them back through the same normalization of each span's own text — the
 * original positions are never reconstructed from normalized offsets.
 */
export function normalizeForMatch(text) {
  return String(text || '')
    .replace(/[ﬀ-ﬆ]/g, (m) => ({ 'ﬀ': 'ff', 'ﬁ': 'fi', 'ﬂ': 'fl', 'ﬃ': 'ffi', 'ﬄ': 'ffl', 'ﬅ': 'st', 'ﬆ': 'st' }[m] || m))
    .replace(/[‘’‚‛]/g, "'")
    .replace(/[“”„‟]/g, '"')
    .replace(/[‐‑‒–—―]/g, '-')
    .replace(/…/g, '...')
    .replace(/[\u00A0\u2007\u202F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase();
}

/**
 * Find the page text that best matches `passageText`.
 *
 * Chunks overlap and a chunk may span pages, so the stored passage is only
 * *part* of what a page shows. This walks the page's spans, normalizes them,
 * and looks for the longest contiguous run of the passage that appears in the
 * page — preferring the whole passage, then shrinking from both ends. Returns
 * `{ start, end }` offsets into the concatenated normalized page text, or
 * `null` when nothing long enough matched.
 */
export function findPassageInPage(pageText, passageText, { minChars = MIN_PASSAGE_CHARS } = {}) {
  const page = normalizeForMatch(pageText);
  const target = normalizeForMatch(passageText);
  if (!page || !target || target.length < minChars) return null;
  if (page.includes(target)) {
    const start = page.indexOf(target);
    return { start, end: start + target.length };
  }

  // Progressively smaller prefixes of the passage: a chunk that starts
  // mid-page still has most of its opening sentence on the page.
  const maxPrefix = Math.min(target.length, 400);
  for (let len = maxPrefix; len >= minChars; len -= 8) {
    const idx = page.indexOf(target.slice(0, len));
    if (idx >= 0) return { start: idx, end: idx + len };
  }
  // A chunk that ends mid-page: its tail is on this page, its head is not.
  const maxSuffix = Math.min(target.length, 400);
  for (let len = maxSuffix; len >= minChars; len -= 8) {
    const idx = page.indexOf(target.slice(target.length - len));
    if (idx >= 0) return { start: idx, end: idx + target.length };
  }
  return null;
}

/**
 * Level 2: measure the matching spans of a rendered text layer in CSS pixels.
 *
 * `textLayerEl` is react-pdf's `.react-pdf__Page__textContent` element; it
 * holds one span per text item, each positioned by the browser exactly where
 * the glyphs are drawn. Concatenating their normalized text with a separator
 * and searching that reproduces `findPassageInPage`'s offsets, so a match maps
 * straight back to the spans that produced it.
 *
 * Returns rects relative to `containerEl` (the element the overlay is drawn
 * in), or `[]` when the layer is absent or the passage is not on this page.
 */
export function matchTextLayer(textLayerEl, containerEl, passageText) {
  if (!textLayerEl || !containerEl) return [];
  const spans = Array.from(textLayerEl.querySelectorAll('span'));
  if (!spans.length) return [];

  // Spans are joined with a single space, not a sentinel: the passage is
  // normalized the same way (whitespace collapsed), so a paragraph that runs
  // across many spans matches as one run and every contributing span gets
  // highlighted. A sentinel would stop the match at the first span boundary.
  const SEP = ' ';
  let pageText = '';
  const ranges = [];
  for (const span of spans) {
    const text = normalizeForMatch(span.textContent);
    if (!text) continue;
    if (pageText) pageText += SEP;
    ranges.push({ span, start: pageText.length, end: pageText.length + text.length });
    pageText += text;
  }
  if (!pageText) return [];

  const hit = findPassageInPage(pageText, passageText);
  if (!hit) return [];

  const containerBox = containerEl.getBoundingClientRect();
  const rects = [];
  for (const { span, start, end } of ranges) {
    if (end <= hit.start || start >= hit.end) continue;
    const box = span.getBoundingClientRect();
    if (!box.width || !box.height) continue;
    rects.push({
      kind: 'text',
      left: box.left - containerBox.left,
      top: box.top - containerBox.top,
      width: box.width,
      height: box.height,
    });
  }
  return rects;
}

/**
 * Merge per-line rects that share a line box into one rect per line, so a
 * paragraph highlights as three thin bars rather than forty overlapping ones.
 * Tolerance is in CSS pixels; a few px absorbs sub-pixel baseline drift.
 */
export function mergeLineRects(rects, { tolerance = 3 } = {}) {
  if (!Array.isArray(rects) || rects.length < 2) return Array.isArray(rects) ? rects : [];
  const sorted = [...rects].sort((a, b) => (a.top - b.top) || (a.left - b.left));
  const out = [];
  for (const rect of sorted) {
    const last = out[out.length - 1];
    if (
      last &&
      Math.abs(last.top - rect.top) <= tolerance &&
      Math.abs(last.height - rect.height) <= tolerance * 2
    ) {
      const right = Math.max(last.left + last.width, rect.left + rect.width);
      const left = Math.min(last.left, rect.left);
      const top = Math.min(last.top, rect.top);
      const bottom = Math.max(last.top + last.height, rect.top + rect.height);
      last.left = left;
      last.width = right - left;
      last.top = top;
      last.height = bottom - top;
      continue;
    }
    out.push({ ...rect });
  }
  return out;
}

/**
 * Decide which strategy produced the highlights, for honest UI copy.
 * Never reports `stored` or `text` unless rects were actually produced.
 */
export function highlightStatus({ rects, hadStoredGeometry, hadPassageText }) {
  if (Array.isArray(rects) && rects.length) {
    return hadStoredGeometry ? 'stored' : 'text';
  }
  if (hadPassageText) return 'excerpt';
  return 'none';
}
