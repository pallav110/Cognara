import { getToken } from './tokenManager';
import { API_BASE_URL } from '../config/api';

/**
 * A cache of figure PNGs, keyed by the figure's server URL.
 *
 * A figure PNG is small (a cropped diagram, not a page of a 700-page
 * textbook), so caching one is cheap and worth it: the chat re-renders a
 * bubble on every stream token, and re-fetching the picture on each render
 * would hammer the API.
 *
 * The blob URL is created here and revoked here. Nothing else in the app
 * holds a reference to it, so the cache owns its lifetime.
 */
const blobCache = new Map();
const inFlight = new Map();

const FIGURE_FETCH_TIMEOUT_MS = 30_000;

/**
 * Fetch a figure PNG and return a blob URL for it.
 *
 * Returns null when the figure has no URL. Throws on a non-OK response so
 * the caller can show the failure on the figure card rather than leaving a
 * blank rectangle.
 */
export async function fetchFigureBlobUrl(path) {
  const url = String(path || '').trim();
  if (!url) return null;

  if (blobCache.has(url)) return blobCache.get(url);
  if (inFlight.has(url)) return inFlight.get(url);

  const promise = (async () => {
    try {
      const token = getToken();
      if (!token) throw new Error('No authentication token available.');
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), FIGURE_FETCH_TIMEOUT_MS);
      const endpoint = /^https?:\/\//i.test(url)
        ? url
        : `${API_BASE_URL}${url.startsWith('/') ? '' : '/'}${url}`;
      const res = await fetch(endpoint, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      });
      clearTimeout(timeoutId);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const buffer = await res.arrayBuffer();
      const contentType = res.headers.get('content-type') || 'image/png';
      const blob = new Blob([buffer], { type: contentType });
      const objectUrl = URL.createObjectURL(blob);
      blobCache.set(url, objectUrl);
      return objectUrl;
    } finally {
      inFlight.delete(url);
    }
  })();

  inFlight.set(url, promise);
  return promise;
}

/** The cached blob URL for a figure, or null when it is not cached yet. */
export function getCachedFigureBlobUrl(path) {
  const url = String(path || '').trim();
  if (!url) return null;
  return blobCache.get(url) || null;
}

/**
 * Drop every cached figure.
 *
 * A blob URL holds the figure bytes in the page, so it must not outlive the
 * permission that allowed fetching it.
 */
export function clearFigureBlobCache() {
  for (const url of blobCache.values()) {
    try {
      URL.revokeObjectURL(url);
    } catch {
      // Best effort.
    }
  }
  blobCache.clear();
}
