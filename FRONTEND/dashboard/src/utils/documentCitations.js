/**
 * The one citation model the document UI speaks.
 *
 * A citation reaching the chat bubble can arrive in three shapes:
 *   1. a rich object from the document answer payload (preferred — it carries
 *      chunk id, page numbers and stored block geometry),
 *   2. a bare citation string such as `report.pdf p.12 l.3`,
 *   3. a parsed label that only looks like a citation.
 *
 * Everything downstream — inline pills, the Sources list, the hover popover,
 * the "View page" button — reads the same normalized object from here, so a
 * citation navigates to the same place no matter which surface was clicked.
 */

/** `report.pdf p.12-14 l.3` -> `{ filename, page_start: 12, page_end: 14 }`. */
const LABEL_PAGE_RE = /\bp\.(\d+)(?:\s*[-–]\s*(\d+))?/i;
const LABEL_FILE_RE = /^([^\s,;]+\.(?:pdf|docx|xlsx|txt|csv|md))/i;

export function parseCitationLabel(label) {
  const text = String(label || '').trim();
  if (!text) return { filename: '', page_start: null, page_end: null };
  const pageMatch = text.match(LABEL_PAGE_RE);
  const pageStart = pageMatch ? parseInt(pageMatch[1], 10) : null;
  const pageEnd = pageMatch && pageMatch[2] ? parseInt(pageMatch[2], 10) : pageStart;
  const fileMatch = text.match(LABEL_FILE_RE) || text.match(/^([^\s,;]+)/);
  return {
    filename: fileMatch ? fileMatch[1] : '',
    page_start: Number.isFinite(pageStart) ? pageStart : null,
    page_end: Number.isFinite(pageEnd) ? pageEnd : null,
  };
}

/**
 * Turn `page_start`/`page_end` into the label a reader understands.
 * A single page reads `p. 172`; a span reads `pp. 14–16` (en dash).
 */
export function formatPageLabel(pageStart, pageEnd) {
  const start = Number(pageStart);
  const end = Number(pageEnd);
  if (!Number.isFinite(start) || start <= 0) return '';
  if (!Number.isFinite(end) || end <= start) return `p. ${start}`;
  return `pp. ${start}–${end}`;
}

/**
 * Stored geometry for one citation, if the ingest pipeline recorded it.
 * `passages` is the per-page group `geometry.resolve_passages` returns; the
 * viewer paints these boxes directly. Anything missing stays missing — the
 * viewer falls back to text matching rather than inventing a rectangle.
 */
function normalizePassages(passages) {
  if (!Array.isArray(passages)) return [];
  const out = [];
  for (const passage of passages) {
    if (!passage || typeof passage !== 'object') continue;
    const blocks = Array.isArray(passage.blocks) ? passage.blocks.filter((b) => b && typeof b === 'object') : [];
    out.push({
      page_index: Number.isFinite(Number(passage.page_index)) ? Number(passage.page_index) : null,
      page_number: Number.isFinite(Number(passage.page_number)) ? Number(passage.page_number) : null,
      page_label: passage.page_label || '',
      bbox: passage.bbox && typeof passage.bbox === 'object' ? passage.bbox : null,
      text: typeof passage.text === 'string' ? passage.text : '',
      blocks,
    });
  }
  return out;
}

/**
 * Normalize one citation from any of the accepted shapes.
 *
 * `index` is the 1-based position in the answer's Sources list; it is the only
 * number the UI shows on a pill, and it always resolves back through
 * `resolveCitationByIndex`. Nothing here infers a page from the model's text.
 */
export function normalizeCitation(raw, { index = null, connectionId = null } = {}) {
  if (raw == null) return null;
  const base = typeof raw === 'object' ? raw : { citation: String(raw) };
  const label = typeof base.citation === 'string' ? base.citation : '';
  const parsed = parseCitationLabel(label);

  const passages = normalizePassages(base.passages);

  // `page_start`/`page_end` describe the *chunk* the citation was retrieved
  // from, and a chunk can cover pages the passage does not sit on. The stored
  // passages say exactly which pages carry the quoted text, so they are the
  // accurate range; the chunk's range is the fallback.
  const passagePages = Array.from(new Set(
    passages
      .map((p) => Number(p.page_number))
      .filter((n) => Number.isFinite(n) && n > 0),
  )).sort((a, b) => a - b);

  const chunkStart = Number.isFinite(Number(base.page_start))
    ? Number(base.page_start)
    : parsed.page_start;
  const chunkEnd = Number.isFinite(Number(base.page_end))
    ? Number(base.page_end)
    : (parsed.page_end ?? chunkStart);

  const pageStart = passagePages.length ? passagePages[0] : (chunkStart ?? null);
  const pageEnd = passagePages.length ? passagePages[passagePages.length - 1] : (chunkEnd ?? null);

  return {
    index: index ?? (Number.isFinite(Number(base.index)) ? Number(base.index) : null),
    citation: label,
    label: base.label || label,
    filename: base.filename || parsed.filename || 'Document',
    page_start: pageStart ?? null,
    page_end: pageEnd ?? null,
    page_label: formatPageLabel(pageStart, pageEnd),
    heading: base.heading || base.heading_text || '',
    quote: base.quote || base.text_preview || '',
    score: base.score != null && base.score !== '' && base.score !== false
      && Number.isFinite(Number(base.score)) ? Number(base.score) : null,
    // Only a calibrated probability may be shown as a percentage.
    score_is_probability: Boolean(base.score_is_probability),
    chunk_id: base.chunk_id || null,
    connection_id: base.connection_id ?? connectionId ?? null,
    // The ingest job of the cited document. A connection can hold several
    // documents, so the drawer needs the job to fetch the file this citation
    // names -- not whichever file the connection row happens to point at.
    // Dropping it here left the drawer on the wrong document.
    job_id: base.job_id ?? base.ingest_job_id ?? null,
    block_ids: Array.isArray(base.block_ids) ? base.block_ids : [],
    passages,
  };
}

/** Normalize a whole answer's citation list, keeping original order. */
export function normalizeCitations(list, { connectionId = null } = {}) {
  if (!Array.isArray(list)) return [];
  const out = [];
  list.forEach((item, i) => {
    const normalized = normalizeCitation(item, { index: i + 1, connectionId });
    if (normalized) out.push(normalized);
  });
  return out;
}

/** Resolve a 1-based chip number back to its citation. Out-of-range -> null. */
export function resolveCitationByIndex(citations, index) {
  const n = Number(index);
  if (!Array.isArray(citations) || !Number.isFinite(n) || n < 1) return null;
  return citations[n - 1] || null;
}

/**
 * The page a citation should open on, as a safe 1-based integer.
 * Returns null when the citation carries no page at all, so the caller can
 * show the document without pretending to know where to jump.
 */
export function citationTargetPage(citation) {
  const start = Number(citation?.page_start);
  if (!Number.isFinite(start) || start < 1) return null;
  return Math.floor(start);
}

/**
 * Format a retrieval score for display, without blindly scaling.
 *
 * A score is a percentage only when the backend says it is a calibrated
 * probability (`score_is_probability`). BM25 and RRF are relevance
 * metrics: a BM25 score of 0.0 is a weak match, not "0% likely", and
 * showing it as a percent invents a confidence nobody computed.
 *
 * When the backend does not say, the value is shown raw. Null/missing
 * scores render nothing; the caller must not invent a "High/Low" label no
 * one measured.
 *
 * Returns null when there is no score to show, or a display string otherwise.
 */
export function formatRetrievalScore(score, options = {}) {
  if (score == null || score === '' || score === false) return null;
  const value = Number(score);
  if (!Number.isFinite(value)) return null;
  const isProbability =
    options && options.scoreIsProbability !== undefined
      ? Boolean(options.scoreIsProbability)
      : Boolean(options && options.isProbability);
  if (isProbability) return `${Math.round(value * 100)}%`;
  return value.toFixed(2);
}

/**
 * The stored passage groups worth painting on `page`, in reading order.
 * Empty when the ingest recorded no geometry for this passage.
 */
export function passagesForPage(citation, page) {
  const target = Number(page);
  if (!Number.isFinite(target)) return [];
  return (citation?.passages || []).filter(
    (p) => p && (p.page_number === target || p.page_index === target - 1)
  );
}

/**
 * A stable identity for a citation, used to dedupe highlights when the reader
 * clicks the same pill twice and to make "last click wins" decisions.
 */
export function citationKey(citation) {
  if (!citation) return '';
  return [
    citation.connection_id ?? '',
    citation.filename ?? '',
    citation.chunk_id ?? '',
    citation.page_start ?? '',
    citation.citation ?? '',
  ].join('|');
}

/**
 * A filename short enough for a pill, keeping the part that identifies it.
 *
 * Ingest prefixes (`doc_intel_02_`) and the long hashed numeric suffix that
 * our own pipeline appends carry no meaning for a reader, so they are dropped
 * first. Only if the name is still too long does it get middle-truncated —
 * CSS ellipsis alone cuts the distinguishing tail off ("doc_intel_02_Dee…"),
 * which leaves two different documents looking identical.
 *
 * The caller always keeps the full name in a tooltip; this is display only.
 */
export function shortenFilename(filename, max = 28) {
  const name = String(filename || '').trim();
  if (!name) return 'Document';
  if (name.length <= max) return name;

  const dot = name.lastIndexOf('.');
  const ext = dot > 0 ? name.slice(dot) : '';
  let stem = dot > 0 ? name.slice(0, dot) : name;

  // Strip our ingest prefix and the trailing content hash if present.
  stem = stem.replace(/^doc_intel_(?:\d+_)?/i, '');
  // A long all-digit tail is our content hash, not part of the name.
  stem = stem.replace(/[_-]\d{12,}$/, '');
  const short = stem + ext;
  if (short.length <= max) return short;

  // End-truncate: the beginning of a filename is what identifies it. Keeping a
  // tail would preserve a hash and cut the actual title.
  const keep = max - ext.length - 1;
  if (keep <= 4) return short.slice(0, max - 1) + '…';
  return `${stem.slice(0, keep)}…${ext}`;
}

/**
 * The marker notation the document answer pipeline emits for a resolved
 * citation: `[PDF + N]`, where N is the 1-based index into the Sources list.
 *
 * The negative lookahead matters: a collapsed run arrives as
 * `[PDF + 1-4](cite://group/1,2,3,4)`, whose *text* is also a marker. Without
 * the guard the rewrite below replaced that text with a single-chip link and
 * left the href behind as literal text, so the reader saw one pill followed by
 * `(cite://group/1,2,3,4)`. The collapsed form is already a link; it must be
 * left alone.
 */
export const PDF_CHIP_RE = /\[PDF\s*\+\s*(\d+)(?:\s*-\s*(\d+))?\](?!\()/gi;

/**
 * A collapsed run of chips: `[PDF + 1-4](cite://group/1,2,3,4)`.
 *
 * The model cites the same evidence after every sentence it draws from it,
 * so a two-sentence answer produced eight pills where two sentences were.
 * The answer read as duplicated and the prose broke into fragments. The
 * backend now collapses a run into one marker, and the client renders it
 * as a single small superscript whose hover lists the sources.
 */
export const COLLAPSED_CITE_PREFIX = 'cite://group/';

/** The internal link scheme used to carry a chip index through Markdown. */
export const CITATION_URL_PREFIX = 'cite://';
export const CITATION_URL_RE = /^cite:\/\/\d+$/;
export const COLLAPSED_CITE_URL_RE = /^cite:\/\/group\/[\d,]+$/;

/**
 * Rewrite resolvable `[PDF + N]` markers into Markdown links the renderer can
 * turn into pills.
 *
 * Only markers whose N resolves to a real citation are rewritten. Anything out
 * of range stays literal text: a marker the backend could not ground must not
 * become a pill pointing at an arbitrary passage.
 */
export function rewriteCitationMarkers(content, citationCount) {
  const count = Number(citationCount);
  if (!Number.isFinite(count) || count < 1) return String(content || '');
  return String(content || '').replace(PDF_CHIP_RE, (match, rawIndex) => {
    const idx = parseInt(rawIndex, 10);
    return idx >= 1 && idx <= count ? `[${rawIndex}](${CITATION_URL_PREFIX}${idx})` : match;
  });
}

/**
 * Read the chip list back out of a collapsed `cite://group/1,2,3` href.
 *
 * Returns null for anything that is not a collapsed group.
 */
export function parseCollapsedCitationHref(href) {
  if (typeof href !== 'string') return null;
  if (!href.startsWith(COLLAPSED_CITE_PREFIX)) return null;
  const raw = href.slice(COLLAPSED_CITE_PREFIX.length);
  const indices = raw
    .split(',')
    .map((n) => parseInt(n, 10))
    .filter((n) => Number.isFinite(n) && n > 0);
  return indices.length ? indices : null;
}

/**
 * Read the chip index back out of a `cite://` href.
 *
 * The prefix is seven characters, not six. An off-by-one here produced "/1",
 * which parsed to NaN, so every inline citation silently fell through to a
 * plain anchor and the reader saw a bare number instead of a source pill.
 * Returns null for anything that is not a citation link.
 */
export function parseCitationHref(href) {
  if (typeof href !== 'string' || !CITATION_URL_RE.test(href)) return null;
  const idx = parseInt(href.slice(CITATION_URL_PREFIX.length), 10);
  return Number.isFinite(idx) && idx > 0 ? idx : null;
}

/**
 * Open a citation in the PDF surface.
 * Every clickable citation (inline pill, Sources row, hover popover's
 * "View page", excerpt) routes through the handler `ChatInterface` builds from
 * this: one code path, so the drawer always lands on the same page and
 * highlight no matter which control was used.
 *
 * `setDrawer` receives the full navigation request; the caller owns the state.
 */
export function openCitationInViewer(citation, { setDrawer, fallbackConnectionId = null } = {}) {
  const normalized = citation && typeof citation === 'object' ? citation : normalizeCitation(citation);
  if (!normalized || typeof setDrawer !== 'function') return;
  const connectionId = normalized.connection_id ?? fallbackConnectionId;
  if (!connectionId) return;
  setDrawer({
    connectionId,
    filename: normalized.filename || 'Document',
    page: citationTargetPage(normalized) || 1,
    heading: normalized.heading || '',
    // The request itself carries the citation, so the viewer can paint the
    // stored geometry without another round trip.
    citation: normalized,
    // A new request id lets the viewer know a fresh navigation happened even
    // when the page number is unchanged (repeated clicks must not duplicate).
    requestId: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
  });
}
