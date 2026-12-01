/**
 * Document-as-connection client.
 * Upload → POST /connections → poll /connections/{id}/ingest-status → POST /connections/{id}/answer.
 * Do not use job-scoped /document-intelligence/ingest* for chat, playground, or New Connection.
 */
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch } from './authenticatedFetch';
import { formatApiErrorDetail } from './apiErrorUtils';
import { normalizeIngestStatus, validateDocumentFile } from './documentConnection';

export {
  DOCUMENT_ACCEPT,
  DOCUMENT_MAX_BYTES,
  DOCUMENT_INGEST_ACTIVE,
  isDocumentConnection,
  isDocumentIngestComplete,
  isDocumentIngestActive,
  isDocumentIngestFailed,
  validateDocumentFile,
  formatDocumentFileSize,
  documentFileIdentity,
  appendPendingDocumentFiles,
  normalizeIngestFile,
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
  stripDocumentAnswerForElaborate,
  stripDocumentAnswerSources,
  extractDocumentSourceEntries,
  documentMessageHasSources,
} from './documentConnection';

export const DOCUMENT_ELABORATE_USER_TEXT = 'Elaborate';

async function readJson(res) {
  let body = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (!res.ok) {
    const detail = body?.detail ?? body?.message ?? `HTTP ${res.status}`;
    const err = new Error(formatApiErrorDetail(detail, `HTTP ${res.status}`));
    err.status = res.status;
    err.body = body;
    err.detail = detail;
    throw err;
  }
  return body;
}

/**
 * Preferred: POST /document-sources/upload.
 * Fallback: POST /file-sources/upload with kind=document.
 */
export async function uploadDocumentFile(file) {
  const form = new FormData();
  form.append('file', file);

  let res = await authenticatedFetch(`${API_BASE_URL}/document-sources/upload`, {
    method: 'POST',
    body: form,
  });
  if (!res.ok && (res.status === 404 || res.status === 405)) {
    const alt = new FormData();
    alt.append('file', file);
    alt.append('kind', 'document');
    res = await authenticatedFetch(`${API_BASE_URL}/file-sources/upload`, {
      method: 'POST',
      body: alt,
    });
  }
  const body = await readJson(res);
  const fileUrl = body?.fileUrl ?? body?.file_url ?? body?.fileKey ?? null;
  if (!fileUrl) {
    throw new Error('Upload succeeded but response had no file URL.');
  }
  return {
    ...body,
    fileUrl,
    file_url: body?.file_url ?? fileUrl,
    fileKey: body?.fileKey ?? null,
    fileName: body?.fileName ?? file.name,
    type: body?.type || 'document',
  };
}

export async function getDocumentIngestStatus(connectionId) {
  try {
    const res = await authenticatedFetch(
      `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}/ingest-status`,
    );
    return normalizeIngestStatus(await readJson(res), { id: connectionId });
  } catch (err) {
    // A 401 from the continuous ingest poll must never redirect the whole page.
    // Return a recoverable status so the caller can surface "session expired"
    // inline instead of reloading. Other errors propagate as before.
    if (err?.sessionExpired || err?.status === 401) {
      return {
        connection_id: connectionId,
        status: null,
        percent: null,
        step: null,
        error: null,
        files: [],
        sessionExpired: true,
      };
    }
    throw err;
  }
}

/** GET /connections/{id}/document-content — stream the uploaded document bytes for preview. */
export async function getDocumentContent(connectionId) {
  const res = await authenticatedFetch(
    `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}/document-content`,
  );
  return res;
}

export async function retryDocumentIngest(connectionId) {
  const res = await authenticatedFetch(
    `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}/ingest/retry`,
    { method: 'POST' },
  );
  return normalizeIngestStatus(await readJson(res), { id: connectionId });
}

/** POST /connections/{id}/documents — one extra file on an existing document connection. */
export async function addDocumentToConnection(connectionId, file) {
  const check = validateDocumentFile(file);
  if (!check.ok) {
    const err = new Error(check.error);
    err.status = 400;
    throw err;
  }
  const form = new FormData();
  form.append('file', file);
  const res = await authenticatedFetch(
    `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}/documents`,
    { method: 'POST', body: form },
  );
  return readJson(res);
}

export async function addDocumentsToConnection(connectionId, files) {
  const results = [];
  for (const file of Array.from(files || [])) {
    try {
      results.push({ file, ok: true, data: await addDocumentToConnection(connectionId, file) });
    } catch (error) {
      results.push({ file, ok: false, error });
    }
  }
  return results;
}

export function documentAnswerStreamUrl(connectionId) {
  return `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}/answer/stream`;
}

export function buildDocumentAnswerRequest({
  query,
  top_k = 5,
  mode = 'bm25',
  min_score = null,
  session_id = null,
  detail_level = 'standard',
  prior_answer = null,
  prior_chunk_ids = null,
  replace_assistant_message_id = null,
  user_message = null,
} = {}) {
  const payload = { query, top_k, mode, detail_level };
  if (min_score != null && min_score !== '') payload.min_score = Number(min_score);
  if (session_id != null && session_id !== '') payload.session_id = String(session_id);
  if (prior_answer != null && String(prior_answer).trim()) {
    payload.prior_answer = String(prior_answer).trim();
  }
  if (Array.isArray(prior_chunk_ids) && prior_chunk_ids.length > 0) {
    payload.prior_chunk_ids = prior_chunk_ids.map((id) => String(id)).filter(Boolean);
  }
  const replaceId = Number(replace_assistant_message_id);
  if (Number.isInteger(replaceId) && replaceId > 0) {
    payload.replace_assistant_message_id = replaceId;
  }
  if (user_message != null && String(user_message).trim()) {
    payload.user_message = String(user_message).trim();
  }
  return payload;
}

export async function answerDocumentConnection(connectionId, options = {}) {
  const payload = buildDocumentAnswerRequest(options);
  const res = await authenticatedFetch(
    `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}/answer`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
  );
  return readJson(res);
}

/** Poll until completed/failed or timeout. */
export async function waitForDocumentIngest(
  connectionId,
  { intervalMs = 1500, timeoutMs = 10 * 60 * 1000 } = {},
) {
  const start = Date.now();
  for (;;) {
    const status = await getDocumentIngestStatus(connectionId);
    if (status.status === 'completed' || status.status === 'failed') return status;
    if (Date.now() - start > timeoutMs) {
      const err = new Error(`Timed out waiting for ingest on connection ${connectionId}`);
      err.status = 408;
      err.lastStatus = status;
      throw err;
    }
    await new Promise((r) => setTimeout(r, intervalMs));
  }
}

// Back-compat aliases used by older callers / tests (connection-scoped now).
export const getIngestStatus = getDocumentIngestStatus;
export const retryIngest = retryDocumentIngest;
export const answerFromIngest = answerDocumentConnection;
export const waitForIngest = waitForDocumentIngest;
