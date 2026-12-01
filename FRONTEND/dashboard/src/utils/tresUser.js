import { getStreamingEndpoint } from './sseStreamHandler';

/**
 * TRES users (IDs from VITE_TRES_ID) may have no database connection in the UI.
 * User IDs match those returned by /auth/login and /auth/me (stored on `user.id`).
 *
 * VITE_TRES_ID — comma-separated user IDs, e.g. "12,34,56"
 *
 * TRES users always query the fixed backend endpoint: /query/stream
 * No connection ID or extra env vars are required for them.
 */

const TRES_STREAM_PATH = '/connections/query/stream';

function parseListedIds() {
  const raw = import.meta.env.VITE_TRES_ID;
  if (raw == null || String(raw).trim() === '') return [];
  return String(raw)
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

function idsMatch(listedEntry, userId) {
  const a = String(listedEntry).trim();
  const b = String(userId).trim();
  if (a === '' || b === '') return false;
  if (a === b) return true;
  const na = Number(a);
  const nb = Number(b);
  return Number.isFinite(na) && Number.isFinite(nb) && na === nb;
}

/** Resolve id from AuthContext user or localStorage (same shape as login /auth/me persistence). */
export function getAuthUserId(userFromContext) {
  const u = userFromContext;
  const fromContext = u?.id ?? u?.user_id ?? u?.userId;
  if (fromContext != null && fromContext !== '') return fromContext;
  try {
    const raw = typeof localStorage !== 'undefined' ? localStorage.getItem('user') : null;
    if (!raw) return null;
    const stored = JSON.parse(raw);
    return stored?.id ?? stored?.user_id ?? stored?.userId ?? null;
  } catch {
    return null;
  }
}

export function isTresListedUser(userId) {
  if (userId === undefined || userId === null || userId === '') return false;
  const listed = parseListedIds();
  return listed.some((entry) => idsMatch(entry, userId));
}

export function buildTresStreamingUrl(apiBaseUrl, effectiveConnectionId, tresListedUser) {
  // TRES users always hit the fixed /query/stream endpoint — no connection ID needed
  if (tresListedUser) {
    return `${apiBaseUrl}${TRES_STREAM_PATH}`;
  }
  // Regular users need an active connection ID
  if (effectiveConnectionId != null && effectiveConnectionId !== '') {
    return `${apiBaseUrl}${getStreamingEndpoint(`/connections/${effectiveConnectionId}/query`)}`;
  }
  return null;
}
