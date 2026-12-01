/**
 * The one figure model the document chat speaks.
 *
 * A figure (a diagram, an architecture picture, a chart image) reaches the
 * chat bubble in one of two shapes:
 *   1. a rich object from the document answer payload -- it carries the
 *      figure id, the page it came from, the model's description and the URL
 *      the PNG is served from,
 *   2. nothing at all, when the document has no figures.
 *
 * The image itself is never inlined as a data URL: `react-markdown`'s
 * `defaultUrlTransform` blocks `data:` and `blob:` for good reason, and a
 * base64 PNG in the answer payload would bloat every message in the DB. So
 * the client fetches the PNG with an authenticated request and renders it
 * from a blob URL it owns.
 */

/**
 * Normalize one figure record from the answer payload.
 *
 * `url` is the server path (`/connections/{cid}/documents/{job}/figures/{fid}`).
 * It is stored as-is; `absoluteFigureUrl` turns it into something fetchable.
 */
export function normalizeFigure(raw, { connectionId = null } = {}) {
  if (!raw || typeof raw !== 'object') return null;
  const figureId = String(raw.figure_id || '').trim();
  if (!figureId) return null;

  const pageStart = Number.isFinite(Number(raw.page_start))
    ? Number(raw.page_start)
    : (Number.isFinite(Number(raw.page_number)) ? Number(raw.page_number) : null);
  const pageEnd = Number.isFinite(Number(raw.page_end))
    ? Number(raw.page_end)
    : pageStart;

  return {
    figure_id: figureId,
    page_start: pageStart,
    page_end: pageEnd,
    page_number: Number.isFinite(Number(raw.page_number)) ? Number(raw.page_number) : pageStart,
    kind: raw.kind || 'vector',
    source: raw.source || '',
    caption: raw.caption || '',
    heading: raw.heading || '',
    description: raw.description || '',
    url: raw.url || '',
    job_id: raw.job_id || null,
    connection_id: raw.connection_id ?? connectionId ?? null,
    filename: raw.filename || '',
  };
}

/** Normalize a whole answer's figure list, dropping anything unusable. */
export function normalizeFigures(list, { connectionId = null } = {}) {
  if (!Array.isArray(list)) return [];
  const out = [];
  const seen = new Set();
  list.forEach((item) => {
    const normalized = normalizeFigure(item, { connectionId });
    if (!normalized || seen.has(normalized.figure_id)) return;
    seen.add(normalized.figure_id);
    out.push(normalized);
  });
  return out;
}

/**
 * The absolute URL of a figure's PNG.
 *
 * The payload carries a server-relative path. Fetching it needs the API
 * origin and the bearer token, so the URL is only ever used as a fetch
 * target -- never as an `<img src>`, because the request is authenticated.
 */
export function absoluteFigureUrl(figure, apiBaseUrl) {
  const path = String(figure?.url || '').trim();
  if (!path) return '';
  if (/^https?:\/\//i.test(path)) return path;
  const base = String(apiBaseUrl || '').replace(/\/+$/, '');
  if (!base) return path;
  return `${base}${path.startsWith('/') ? '' : '/'}${path}`;
}

/**
 * The figures that belong with an answer, read from wherever the answer
 * carries them.
 *
 * A live answer has them under `figures`. A reloaded answer has them in the
 * persisted engine blocks, because the backend stores the blocks of a
 * document answer in `thought_process.engine.blocks`.
 */
export function figuresFromThoughtProcess(thoughtProcess) {
  if (!thoughtProcess || typeof thoughtProcess !== 'object') return [];
  const blocks = thoughtProcess.engine && Array.isArray(thoughtProcess.engine.blocks)
    ? thoughtProcess.engine.blocks
    : [];
  const out = [];
  for (const block of blocks) {
    if (!block || block.block_type !== 'figure') continue;
    if (Array.isArray(block.figures)) out.push(...block.figures);
  }
  return out;
}

/**
 * The page label for a figure, matching the citation vocabulary
 * (`p. 4` for one page, `pp. 4–6` for a span).
 */
export function figurePageLabel(figure) {
  const start = Number(figure?.page_start);
  if (!Number.isFinite(start) || start <= 0) return '';
  const end = Number(figure?.page_end);
  if (!Number.isFinite(end) || end <= start) return `p. ${start}`;
  return `pp. ${start}–${end}`;
}
