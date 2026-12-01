/**
 * MongoDB connection helpers (Phases 1–2 connector UI).
 */

export function isMongoConnectionType(type) {
  const t = String(type || '').trim().toLowerCase();
  return t === 'mongodb' || t === 'mongo';
}

/** Host field holds full URI when it starts with mongodb:// or mongodb+srv:// */
export function isMongoUri(host) {
  const h = String(host || '').trim().toLowerCase();
  return h.startsWith('mongodb://') || h.startsWith('mongodb+srv://');
}

/** Port from mongodb://host:27017/... (not mongodb+srv). */
export function parseMongoPortFromHost(host) {
  const h = String(host || '').trim();
  if (!isMongoUri(h) || h.toLowerCase().startsWith('mongodb+srv://')) return null;
  const withoutScheme = h.replace(/^mongodb:\/\//i, '');
  const hostPart = withoutScheme.split('/')[0].split('?')[0];
  const colon = hostPart.lastIndexOf(':');
  if (colon <= 0) return null;
  const port = hostPart.slice(colon + 1);
  return /^\d+$/.test(port) ? port : null;
}

/**
 * Display/save port for Mongo edit forms — avoid SQL default 5432 leaking into UI.
 * @param {{ type?: string, port?: number|string, host?: string }|null|undefined} connection
 * @param {string} [hostOverride]
 */
export function resolveMongoConnectionPort(connection, hostOverride) {
  if (!isMongoConnectionType(connection?.type)) return null;
  const host = hostOverride ?? connection?.host ?? '';
  const fromUri = parseMongoPortFromHost(host);
  if (fromUri) return fromUri;
  const raw = connection?.port;
  const n = raw != null && raw !== '' ? Number(raw) : NaN;
  if (Number.isFinite(n) && n > 0 && n !== 5432) return String(n);
  return '27017';
}

/**
 * Pretty-print pipeline JSON stored in the reused `sql_query` SSE field.
 * Falls back to raw string when not valid JSON.
 */
export function formatPipelinePreview(sqlQuery) {
  if (sqlQuery == null) return '';
  const raw = String(sqlQuery);
  try {
    const parsed = JSON.parse(raw);
    return JSON.stringify(parsed, null, 2);
  } catch {
    return raw;
  }
}

/** User-facing query label: SQL vs Mongo aggregation pipeline. */
export function queryPanelLabel(connectionType) {
  return isMongoConnectionType(connectionType) ? 'Pipeline' : 'SQL';
}

export function queryPanelEmptyHint(connectionType) {
  return isMongoConnectionType(connectionType)
    ? 'No aggregation pipeline generated — try rephrasing your question.'
    : 'No SQL generated — try rephrasing your question.';
}

export function generationPhaseLabel(connectionType) {
  return isMongoConnectionType(connectionType)
    ? 'Writing the aggregation pipeline'
    : 'Writing the SQL query';
}
