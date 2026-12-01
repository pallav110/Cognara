/** Pure helpers for document connections. No network. */

// The formats the backend actually accepts for a document connection
// The server's list (`DOCUMENT_UPLOAD_EXTENSIONS` in
// document_intelligence/file_types.py) is the source of truth. It used to
// be three extensions, and the UI offered more than the server accepted --
// so picking a "supported" file failed at upload. The server now accepts
// every format the citation layer already knew about (Docling parses them
// all), and the UI offers exactly that set.
export const DOCUMENT_ALLOWED_EXTENSIONS = [
  '.pdf',
  '.docx',
  '.doc',
  '.xlsx',
  '.xlsm',
  '.xls',
  '.pptx',
  '.ppt',
  '.txt',
  '.csv',
  '.md',
  '.markdown',
  '.json',
  '.jsonl',
  '.html',
  '.htm',
];
export const DOCUMENT_ACCEPT = DOCUMENT_ALLOWED_EXTENSIONS.join(',');
export const DOCUMENT_MAX_BYTES = 100 * 1024 * 1024;
export const DOCUMENT_INGEST_ACTIVE = new Set(['queued', 'processing']);

export function isDocumentConnection(connection) {
  return String(connection?.type || '').toLowerCase() === 'document';
}

export function isDocumentIngestComplete(connection) {
  if (!connection) return false;
  const status = connection.ingest_status ?? connection.status;
  // The ingest status is authoritative. `isConnected` is the SQL pool /
  // refresh flag, and the refresh path writes the same column for a
  // document connection -- so a document whose ingest FAILED still showed
  // "Ready" whenever a refresh had succeeded at some point. A failed
  // ingest is never complete.
  if (status === 'failed') return false;
  if (status === 'completed') return true;
  if (status === 'queued' || status === 'processing') return false;
  // No ingest status at all: fall back to the legacy flag.
  return connection.isConnected === 1 || connection.isConnected === true;
}

export function isDocumentIngestActive(connection) {
  const status = connection?.ingest_status ?? connection?.status;
  return DOCUMENT_INGEST_ACTIVE.has(status);
}

export function isDocumentIngestFailed(connection) {
  const status = connection?.ingest_status ?? connection?.status;
  return status === 'failed';
}

/**
 * Ingest stages in pipeline order. `parsing` is by far the longest — docling runs
 * the whole PDF through one convert() call — which is why the UI must show elapsed
 * time there rather than a percentage that cannot move.
 */
export const DOCUMENT_INGEST_STAGES = [
  { key: 'queued', label: 'Queued', active: 'Waiting to start…', human: 'Waiting in line to start' },
  { key: 'downloading', label: 'Downloading', active: 'Downloading…', human: 'Getting the file' },
  { key: 'parsing', label: 'Parsing', active: 'Parsing…', human: 'Reading through the document' },
  { key: 'chunking', label: 'Chunking', active: 'Chunking…', human: 'Splitting the text into pieces' },
  { key: 'indexing', label: 'Indexing', active: 'Indexing…', human: 'Making it searchable' },
  { key: 'completed', label: 'Ready', active: 'Ready', human: 'Ready to answer questions' },
];

/** Failure steps the backend writes, in plain words. All arrive as status=failed. */
const INGEST_FAILURE_REASONS = {
  dispatch_failed: "Couldn't start processing",
  stale_expired: 'Stopped after running too long',
  parse_failed: "Couldn't read the document",
  failed: 'Processing stopped',
};

const STAGE_BY_KEY = new Map(DOCUMENT_INGEST_STAGES.map((s) => [s.key, s]));

/**
 * Stage metadata for an ingest status. Single source of truth for the stage label —
 * the progress component used to hardcode "Parsing…" for every active step, so
 * chunking and indexing both claimed to be parsing.
 *
 * Unknown steps fall back to the raw step string rather than throwing.
 */
export function resolveDocumentIngestStage(source) {
  const status = source?.status ?? source?.ingest_status ?? null;
  const rawStep = source?.step ?? source?.ingest_step ?? null;
  const step = rawStep ? String(rawStep) : null;

  // A failed job keeps its specific reason: "couldn't start" reads very differently
  // from "it ran too long", and the backend distinguishes them via `step`.
  if (status === 'failed' || (step && INGEST_FAILURE_REASONS[step])) {
    const reason = (step && INGEST_FAILURE_REASONS[step]) || INGEST_FAILURE_REASONS.failed;
    return {
      key: 'failed',
      label: 'Failed',
      active: reason,
      human: reason,
      failureStep: step || 'failed',
      isKnown: true,
      index: -1,
    };
  }
  if (status === 'completed' || step === 'completed') {
    const stage = STAGE_BY_KEY.get('completed');
    return { ...stage, key: 'completed', isKnown: true, index: DOCUMENT_INGEST_STAGES.length - 1 };
  }
  if (step && STAGE_BY_KEY.has(step)) {
    const stage = STAGE_BY_KEY.get(step);
    return {
      ...stage,
      key: step,
      isKnown: true,
      index: DOCUMENT_INGEST_STAGES.findIndex((s) => s.key === step),
    };
  }
  // Unknown / new backend step: show it verbatim, never mislabel it as parsing.
  return {
    key: step || status || 'unknown',
    label: step || status || 'Working',
    active: step ? `${step}…` : 'Working…',
    isKnown: false,
    index: -1,
  };
}

/**
 * Percent each stage is entered at, mirroring the backend's own checkpoints
 * (queued 0, downloading 5, parsing 20, chunking 55, indexing 75, completed 100).
 */
const STAGE_FLOOR_PCT = {
  queued: 0,
  downloading: 5,
  parsing: 20,
  chunking: 55,
  indexing: 75,
  completed: 100,
};

/**
 * Which stage a failed ingest had reached, as an index into DOCUMENT_INGEST_STAGES.
 *
 * Failure paths never write `percent`, so it still holds the pipeline position the
 * job died at — the only positional signal that survives a failure. A floor lookup
 * (not equality) is required because the parse heartbeat climbs percent *within* the
 * parsing stage, so any value in 20..54 still means "died while parsing".
 *
 * Returning the stage the run died *in* is deliberate: `percent=20` is written when
 * parsing begins, so it means parsing did not finish and must not be ticked green.
 *
 * Returns -1 when there is nothing to go on, and the caller then shows the failure
 * alone rather than ticking every stage done ahead of it — that would read as "it
 * finished, then broke".
 */
export function resolveFailedStageIndex({ percent } = {}) {
  if (percent == null) return -1;
  const pct = Number(percent);
  if (!Number.isFinite(pct)) return -1;
  let reached = -1;
  for (let i = 0; i < DOCUMENT_INGEST_STAGES.length; i += 1) {
    const floor = STAGE_FLOOR_PCT[DOCUMENT_INGEST_STAGES[i].key];
    if (floor != null && pct >= floor) reached = i;
  }
  return reached;
}

/** Progress range the backend reserves for parsing (20 = start, 55 = chunking). */
export const PARSE_PCT_START = 20;
export const PARSE_PCT_SPAN = 30;

/**
 * Turn a parse percent back into a page number.
 *
 * Only meaningful for a single document: the connection rollup averages `percent`
 * across files while `pages_count` is per-file, so pairing them would be nonsense.
 * Returns null when there is nothing trustworthy to show.
 */
export function resolveParsePageNumber(percent, totalPages) {
  if (percent == null) return null;
  const total = Number(totalPages);
  if (!Number.isFinite(total) || total <= 0) return null;
  const done = Math.round(((Number(percent) - PARSE_PCT_START) / PARSE_PCT_SPAN) * total);
  return Math.min(total, Math.max(0, done));
}

/** Human-readable duration ("38s", "12m 4s", "2h 5m") from whole seconds, or null. */
export function humanizeSeconds(seconds) {
  // Number(null) and Number('') are both 0, which would render a bogus "0s" wherever
  // the backend simply had nothing to report. Only real numbers get a label.
  if (seconds == null || seconds === '') return null;
  const secs = Number(seconds);
  if (!Number.isFinite(secs) || secs < 0) return null;
  const whole = Math.floor(secs);
  if (whole < 60) return `${whole}s`;
  const mins = Math.floor(whole / 60);
  const rem = whole % 60;
  if (mins < 60) return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hours}h ${remMins}m` : `${hours}h`;
}

export function validateDocumentFile(file) {
  if (!file) return { ok: false, error: 'Select a document file (PDF, DOCX, or XLSX).' };
  const name = String(file.name || '');
  const ext = name.includes('.') ? `.${name.split('.').pop().toLowerCase()}` : '';
  if (!DOCUMENT_ALLOWED_EXTENSIONS.includes(ext)) {
    return {
      ok: false,
      error: `Unsupported file type. Allowed: ${DOCUMENT_ALLOWED_EXTENSIONS
        .map((e) => e.replace('.', ''))
        .join(', ')}.`,
    };
  }
  if (file.size > DOCUMENT_MAX_BYTES) {
    return { ok: false, error: 'File is too large. Max size is 100MB.' };
  }
  return { ok: true, error: '', extension: ext };
}

export function formatDocumentFileSize(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export function documentFileIdentity(file) {
  return `${file?.name || ''}::${file?.size || 0}::${file?.lastModified || 0}`;
}

/** Merge incoming FileList into pending chips. Skip dups. Collect first-pass errors. */
export function appendPendingDocumentFiles(existing, incoming) {
  const next = Array.isArray(existing) ? [...existing] : [];
  const errors = [];
  const added = [];
  for (const file of Array.from(incoming || [])) {
    const check = validateDocumentFile(file);
    if (!check.ok) {
      errors.push(`${file?.name || 'file'}: ${check.error}`);
      continue;
    }
    const id = documentFileIdentity(file);
    if (next.some((f) => documentFileIdentity(f) === id)) continue;
    next.push(file);
    added.push(file);
  }
  return { files: next, added, errors };
}

export function normalizeIngestFile(raw) {
  if (!raw || typeof raw !== 'object') return null;
  return {
    filename: raw.filename || raw.fileName || raw.name || '',
    status: raw.status ?? raw.ingest_status ?? null,
    percent: raw.percent ?? raw.ingest_percent ?? null,
    step: raw.step ?? raw.ingest_step ?? null,
    ingest_job_id: raw.ingest_job_id ?? raw.job_id ?? null,
    error: raw.error ?? null,
    chunk_count: raw.chunk_count ?? null,
    pages_count: raw.pages_count ?? null,
    completed_pages: raw.completed_pages ?? null,
    created_at: raw.created_at ?? null,
    updated_at: raw.updated_at ?? null,
    step_started_at: raw.step_started_at ?? null,
    elapsed_seconds: raw.elapsed_seconds ?? null,
    stall_seconds: raw.stall_seconds ?? null,
  };
}

function pickIngestFiles(raw, fallback, rollup) {
  const source = Array.isArray(raw?.files)
    ? raw.files
    : (Array.isArray(fallback?.files) ? fallback.files : []);
  const files = source.map(normalizeIngestFile).filter(Boolean);
  if (files.length > 0) return files;
  const filename = raw?.filename || fallback?.filename || fallback?.connectionName || '';
  if (!filename) return [];
  return [{
    filename,
    status: rollup.status,
    percent: rollup.percent,
    step: rollup.step,
    ingest_job_id: rollup.ingest_job_id,
    error: rollup.error,
    chunk_count: rollup.chunk_count,
    pages_count: rollup.pages_count,
    completed_pages: rollup.completed_pages,
    created_at: rollup.created_at,
    updated_at: rollup.updated_at,
    step_started_at: rollup.step_started_at,
    elapsed_seconds: rollup.elapsed_seconds,
    stall_seconds: rollup.stall_seconds,
  }];
}

export function normalizeIngestStatus(raw, fallback = {}) {
  if (!raw || typeof raw !== 'object') {
    const status = fallback.ingest_status ?? fallback.status ?? null;
    const percent = fallback.ingest_percent ?? fallback.percent ?? null;
    const step = fallback.ingest_step ?? fallback.step ?? null;
    const rollup = {
      status,
      percent,
      step,
      ingest_job_id: fallback.ingest_job_id ?? null,
      error: fallback.error ?? null,
      chunk_count: fallback.chunk_count ?? null,
      pages_count: fallback.pages_count ?? null,
      completed_pages: fallback.completed_pages ?? null,
      created_at: fallback.created_at ?? null,
      updated_at: fallback.updated_at ?? null,
      step_started_at: fallback.step_started_at ?? null,
      elapsed_seconds: fallback.elapsed_seconds ?? null,
      stall_seconds: fallback.stall_seconds ?? null,
    };
    return {
      connection_id: fallback.id ?? fallback.connection_id ?? null,
      filename: fallback.filename || fallback.connectionName || '',
      ...rollup,
      timing: fallback.timing ?? null,
      files: pickIngestFiles(null, fallback, rollup),
    };
  }
  const status = raw.status ?? raw.ingest_status ?? fallback.ingest_status ?? null;
  const percent = raw.percent ?? raw.ingest_percent ?? fallback.ingest_percent ?? null;
  const step = raw.step ?? raw.ingest_step ?? fallback.ingest_step ?? null;
  const rollup = {
    status,
    percent,
    step,
    ingest_job_id: raw.ingest_job_id ?? fallback.ingest_job_id ?? null,
    error: raw.error ?? fallback.error ?? null,
    chunk_count: raw.chunk_count ?? fallback.chunk_count ?? null,
    pages_count: raw.pages_count ?? fallback.pages_count ?? null,
    completed_pages: raw.completed_pages ?? fallback.completed_pages ?? null,
    created_at: raw.created_at ?? fallback.created_at ?? null,
    updated_at: raw.updated_at ?? fallback.updated_at ?? null,
    step_started_at: raw.step_started_at ?? fallback.step_started_at ?? null,
    elapsed_seconds: raw.elapsed_seconds ?? fallback.elapsed_seconds ?? null,
    stall_seconds: raw.stall_seconds ?? fallback.stall_seconds ?? null,
  };
  return {
    connection_id: raw.connection_id ?? fallback.id ?? fallback.connection_id ?? null,
    filename: raw.filename || fallback.filename || fallback.connectionName || '',
    ...rollup,
    timing: raw.timing ?? null,
    request_id: raw.request_id ?? null,
    pages_count: raw.pages_count ?? fallback.pages_count ?? null,
    completed_pages: raw.completed_pages ?? fallback.completed_pages ?? null,
    created_at: raw.created_at ?? fallback.created_at ?? null,
    completed_at: raw.completed_at ?? null,
    files: pickIngestFiles(raw, fallback, rollup),
  };
}

const ABSTAIN_COPY = 'Not enough evidence in the document to answer.';

/** Prefer `content`, fall back to `answer`. Same caption contract as NL→SQL. */
export function pickDocumentAnswerText(payload, { abstained = false } = {}) {
  const content = typeof payload?.content === 'string' ? payload.content : '';
  const answer = typeof payload?.answer === 'string' ? payload.answer : '';
  if (content.trim()) return content;
  if (answer.trim()) return answer;
  if (abstained || payload?.abstained === true) return ABSTAIN_COPY;
  return '';
}

export function documentAnswerHasEmbeddedSources(text) {
  return /\*\*\s*Sources\s*\*\*/i.test(String(text || ''));
}

/** Strip trailing Sources/Citations blocks before sending prior_answer to elaborate. */
export function stripDocumentAnswerForElaborate(text) {
  return String(text || '')
    .replace(/\*\*\s*Sources\s*\*\*[\s\S]*$/i, '')
    .replace(/\*\*\s*Citations\s*\*\*[\s\S]*$/i, '')
    .replace(/\*\*\s*Table cells\s*\*\*[\s\S]*$/i, '')
    .trim();
}

/** Alias — same strip used for chat bubble display. */
export const stripDocumentAnswerSources = stripDocumentAnswerForElaborate;

function _citationLabel(item) {
  if (item == null) return '';
  if (typeof item === 'string') return item.trim();
  if (typeof item === 'object') {
    return String(item.citation || item.label || item.text || item.filename || item.quote || '').trim();
  }
  return String(item).trim();
}

export function parseCitationDetails(label) {
  if (!label || typeof label !== 'string') return {};
  // En dash as well as hyphen: real citations read `p.14–16`.
  const pageMatch = label.match(/\bp\.(\d+)(?:\s*[-–]\s*(\d+))?/i);
  const page_start = pageMatch ? parseInt(pageMatch[1], 10) : null;
  const page_end = pageMatch && pageMatch[2] ? parseInt(pageMatch[2], 10) : page_start;
  const fileMatch = label.match(/^([^\s,;]+\.(?:pdf|docx|xlsx|txt|csv|md))/i) || label.match(/^([^\s,;]+)/i);
  const filename = fileMatch ? fileMatch[1] : '';
  return { filename, page_start, page_end };
}

function _parseMarkdownBulletSection(text, headingRe) {
  const match = String(text || '').match(
    new RegExp(`\\*\\*\\s*${headingRe}\\s*\\*\\*\\s*([\\s\\S]*?)(?=\\n\\*\\*|$)`, 'i'),
  );
  if (!match) return [];
  const out = [];
  for (const line of match[1].split('\n')) {
    const item = line.replace(/^\s*[-*•]\s*/, '').trim();
    if (!item || item === '(none)') continue;
    out.push(item);
  }
  return out;
}

/**
 * Collect source labels for the Sources modal.
 * Prefers embedded **Sources** markdown; falls back to structured citation fields.
 */
export function extractDocumentSourceEntries(message = {}) {
  const content = String(message.content || message.answer || '');
  const sources = _parseMarkdownBulletSection(content, 'Sources');
  const fromCitationsHeading = _parseMarkdownBulletSection(content, 'Citations');
  const tableCells = _parseMarkdownBulletSection(content, 'Table cells');

  const seen = new Set(sources.map((s) => s.toLowerCase()));
  const pushUnique = (label, bucket) => {
    const key = label.toLowerCase();
    if (!label || seen.has(key)) return;
    seen.add(key);
    bucket.push(label);
  };

  for (const item of fromCitationsHeading) pushUnique(item, sources);
  for (const item of Array.isArray(message.citations) ? message.citations : []) {
    pushUnique(_citationLabel(item), sources);
  }
  for (const item of Array.isArray(message.table_cell_citations) ? message.table_cell_citations : []) {
    pushUnique(_citationLabel(item), tableCells);
  }

  // Build rich structured citation entries for preview popovers.
  // Order matters: index i here is the number shown on the inline [PDF + N]
  // chip, which the backend derives from this same Sources list.
  // `block_ids` / `passages` are the stored ingest geometry the PDF viewer
  // paints; they are passed through verbatim and never synthesised here.
  //
  // `citation_details` is the backend's structured list, in the same order
  // as the Sources list. It is authoritative: the label-only `citations`
  // array cannot carry the page, score, chunk id or geometry, so falling
  // back to it alone left every citation with nothing but a parsed label.
  const structuredList = Array.isArray(message.citation_details) && message.citation_details.length
    ? message.citation_details
    : (Array.isArray(message.citations) ? message.citations : []);
  const citations = sources.map((srcLabel, srcIndex) => {
    const found = structuredList.find(
      (c) => c && typeof c === 'object' && (_citationLabel(c) === srcLabel || c.citation === srcLabel)
    )
      // The backend emits the structured list in Sources order, so the
      // positional match is the same entry the `[PDF + N]` marker refers to.
      || (structuredList[srcIndex] && typeof structuredList[srcIndex] === 'object'
        && _citationLabel(structuredList[srcIndex]) === srcLabel
        ? structuredList[srcIndex]
        : null);
    if (found && typeof found === 'object') {
      return {
        label: srcLabel,
        filename: found.filename || '',
        citation: found.citation || srcLabel,
        page_start: found.page_start ?? null,
        page_end: found.page_end ?? null,
        heading: found.heading || found.heading_text || '',
        quote: found.quote || found.text_preview || '',
        score: found.score ?? null,
        // Only a calibrated probability may be shown as a percentage. BM25
        // and RRF are relevance metrics, so the backend says which it is.
        score_is_probability: Boolean(found.score_is_probability),
        connection_id: found.connection_id || message.connectionId || null,
        chunk_id: found.chunk_id || null,
        job_id: found.job_id || null,
        source_key: found.source_key || '',
        block_ids: Array.isArray(found.block_ids) ? found.block_ids : [],
        passages: Array.isArray(found.passages) ? found.passages : [],
      };
    }
    const parsed = parseCitationDetails(srcLabel);
    return {
      label: srcLabel,
      filename: parsed.filename || '',
      citation: srcLabel,
      page_start: parsed.page_start ?? null,
      page_end: parsed.page_end ?? null,
      heading: '',
      quote: '',
      score: null,
      connection_id: message.connectionId || null,
      chunk_id: null,
      source_key: '',
      block_ids: [],
      passages: [],
    };
  });

  return { sources, tableCells, citations };
}

export function documentMessageHasSources(message = {}) {
  const { sources, tableCells } = extractDocumentSourceEntries(message);
  return sources.length > 0 || tableCells.length > 0;
}

const _DOC_GREETING_REPLY_RE = /^(hello!|you're welcome)/i;
const _DOC_ABSTAIN_PHRASE_RE = /the document does not state this/i;
const _DOC_NOT_AVAILABLE_RE =
  /isn't available in any of the attached knowledge|couldn't get an answer from .+ right now|still being processed|no searchable documents|not enough evidence in the document/i;
const _DOC_ELABORATE_BLOCKED_KINDS = new Set([
  'not_available',
  'clarification',
  'error',
  'pending',
]);

export function documentAnswerIsAbstainPhrase(text) {
  const body = String(text || '').replace(/\*\*Sources\*\*[\s\S]*$/i, '').trim();
  return _DOC_ABSTAIN_PHRASE_RE.test(body);
}

/** True when bot reply is a knowledge miss / pending / abstain — no Elaborate. */
export function documentAnswerIsNonElaborateReply(text) {
  const body = String(text || '')
    .replace(/\*\*\s*Sources\s*\*\*[\s\S]*$/i, '')
    .replace(/\*\*\s*Citations\s*\*\*[\s\S]*$/i, '')
    .trim();
  if (!body) return true;
  if (_DOC_GREETING_REPLY_RE.test(body)) return true;
  if (_DOC_NOT_AVAILABLE_RE.test(body)) return true;
  if (documentAnswerIsAbstainPhrase(body)) return true;
  return false;
}

/** Whether to show the Elaborate chip on a bot message in document chat. */
export function shouldShowDocumentElaborate(
  message,
  { connections = [], connectionId = null } = {},
) {
  if (!message || message.type !== 'bot') return false;
  if (message.abstained) return false;
  if (message.documentStreaming) return false;
  if (message.documentElaborated || message.documentElaborating) return false;
  if (message.documentDetailLevel === 'elaborate') return false;
  if (message.chartData || message.interruptType) return false;

  const answerKind = String(message.answer_kind || message.answerKind || '').toLowerCase();
  if (answerKind && _DOC_ELABORATE_BLOCKED_KINDS.has(answerKind)) return false;

  const query = String(message.documentQuery || message.prompt || '').trim();
  if (!query) return false;
  if (/^elaborate$/i.test(query)) return false;

  const connId = message.connectionId ?? connectionId;
  const conn = connections.find((c) => String(c.id) === String(connId));
  const onDocumentConnection = Boolean(conn && isDocumentConnection(conn));
  if (!onDocumentConnection && !message.documentAnswer) return false;

  const body = String(message.content || '').trim();
  if (documentAnswerIsNonElaborateReply(body)) return false;

  return true;
}

/** JSON body for POST /connections — no dummy SQL fields. */
export function buildDocumentConnectionPayload({
  connectionName,
  fileUrl,
  documentFilename = null,
  visibility = 'personal',
  role_permissions = [],
  includeSharing = true,
}) {
  const payload = {
    type: 'document',
    connectionName,
    host: fileUrl,
    database: fileUrl,
  };
  if (documentFilename) payload.document_filename = documentFilename;
  if (includeSharing) {
    payload.visibility = visibility;
    payload.role_permissions = role_permissions;
  }
  return payload;
}
