import { getToken } from './tokenManager';
import { API_BASE_URL } from '../config/api';

const blobCache = new Map();
const inFlightRequests = new Map();

// 2 minutes — large textbooks (777+ pages) can take a while to download.
// The drawer never treats a timeout as fatal; it keeps showing the passage
// text and renders the page image as soon as the blob lands.
const BLOB_FETCH_TIMEOUT_MS = 120_000;

/**
 * The cache key for a document blob.
 *
 * The connection id alone is not enough: the same connection can hold a
 * different file after a re-upload, and a blob cached under the old
 * content would keep being served. The ETag the server sends is derived
 * from the file's content, so including it makes the cache version-aware.
 */
function cacheKey(connectionId, version, jobId) {
  const id = String(connectionId ?? '');
  // A connection can hold several documents, so the key includes the ingest
  // job when one is known. Without it, two documents of the same connection
  // shared a blob and a citation naming "b.pdf p.4" was served file A's bytes.
  const parts = [id];
  if (jobId) parts.push(`job:${jobId}`);
  if (version) parts.push(version);
  return parts.join('::');
}

/**
 * Lazily fetch and cache a document Blob URL for a document connection.
 * Keeps the server's content type so non-PDF files (docx, xlsx, pptx, md,
 * csv, txt) are served with their real MIME type instead of being forced
 * into application/pdf. Caches across components so hover previews share the
 * same downloaded document.
 *
 * Returns null when the connection id is missing; throws a non-401 error
 * so callers (ingest polls, hover previews) can surface an inline error
 * instead of redirecting the whole page.
 */
export async function fetchDocumentPdfBlob(connectionId, version, jobId) {
  if (!connectionId) return null;
  const key = cacheKey(connectionId, version, jobId);
  if (blobCache.has(key)) {
    return blobCache.get(key);
  }
  if (inFlightRequests.has(key)) {
    return inFlightRequests.get(key);
  }

  const promise = (async () => {
    try {
      const token = getToken();
      if (!token) throw new Error('No authentication token available.');
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), BLOB_FETCH_TIMEOUT_MS);
      // A job-scoped request serves the exact document a citation names.
      const endpoint = jobId
        ? `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}`
          + `/documents/${encodeURIComponent(jobId)}/content`
        : `${API_BASE_URL}/connections/${encodeURIComponent(connectionId)}/document-content`;
      const res = await fetch(endpoint, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      });
      clearTimeout(timeoutId);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const buffer = await res.arrayBuffer();
      const contentType = res.headers.get('content-type') || 'application/octet-stream';
      const blob = new Blob([buffer], { type: contentType });
      const url = URL.createObjectURL(blob);
      blobCache.set(key, url);
      return url;
    } catch (err) {
      // Re-throw AbortError so callers can distinguish a timeout from other
      // failures; the drawer keeps the passage text visible either way.
      if (err?.name === 'AbortError') throw err;
      throw err;
    } finally {
      inFlightRequests.delete(key);
    }
  })();

  inFlightRequests.set(key, promise);
  return promise;
}

export function getCachedDocumentPdfBlob(connectionId, version, jobId) {
  if (!connectionId) return null;
  // A version-aware lookup first, then the unversioned entry, so a caller
  // that does not know the version still benefits from a warm cache.
  return (
    blobCache.get(cacheKey(connectionId, version, jobId))
    || (jobId ? null : blobCache.get(cacheKey(connectionId, version, null)))
    || blobCache.get(cacheKey(connectionId, null, null))
    || null
  );
}

/**
 * Drop every cached blob for a connection.
 *
 * Used when a document is replaced, and on sign-out: a blob URL holds the
 * document bytes in the page, so it must not outlive the permission that
 * allowed fetching it.
 */
export function invalidateDocumentPdfBlob(connectionId) {
  const id = String(connectionId ?? '');
  for (const key of Array.from(blobCache.keys())) {
    if (key === id || key.startsWith(`${id}::`)) {
      const url = blobCache.get(key);
      if (url) {
        try {
          URL.revokeObjectURL(url);
        } catch {
          // A revoked URL is fine; the browser may already have dropped it.
        }
      }
      blobCache.delete(key);
    }
  }
}

/**
 * Revoke and clear every cached blob. Used on sign-out.
 */
export function clearDocumentPdfBlobCache() {
  for (const url of blobCache.values()) {
    try {
      URL.revokeObjectURL(url);
    } catch {
      // Best effort.
    }
  }
  blobCache.clear();
}
