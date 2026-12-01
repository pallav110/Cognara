/**
 * Safe API error helpers — FastAPI detail shapes + Maven off-hours (423).
 */

export const MAVEN_DB_OFF_HOURS = 'MAVEN_DB_OFF_HOURS';

export const MAVEN_RESTRICTION_TITLE = 'Maven database is currently unavailable';

/**
 * Turn FastAPI `detail` (string | object | array) into a user-safe string.
 * Never returns "[object Object]".
 */
export function formatApiErrorDetail(detail, fallback = 'Something went wrong') {
  if (detail == null || detail === '') return fallback;
  if (typeof detail === 'string') {
    const t = detail.trim();
    return t && t !== '[object Object]' ? t : fallback;
  }
  if (Array.isArray(detail)) {
    const parts = detail
      .map((e) => {
        if (typeof e === 'string') return e;
        if (e && typeof e === 'object') {
          return e.msg || e.message || e.detail || null;
        }
        return null;
      })
      .filter(Boolean);
    return parts.length ? parts.join('; ') : fallback;
  }
  if (typeof detail === 'object') {
    const msg = detail.message || detail.detail || detail.msg || detail.error;
    if (typeof msg === 'string' && msg.trim() && msg !== '[object Object]') {
      return msg.trim();
    }
    try {
      const json = JSON.stringify(detail);
      if (json && json !== '{}' && json !== 'null') return json;
    } catch { /* ignore */ }
  }
  const asString = String(detail);
  return asString && asString !== '[object Object]' ? asString : fallback;
}

/**
 * Extract a normalized error payload from Response body, Error, or SSE packet.
 */
export function extractApiErrorPayload(source) {
  if (!source) return null;
  if (typeof source === 'string') {
    return { message: source, error_code: null, status: null, body: null };
  }

  const body = source.body
    || (source.detail && typeof source.detail === 'object' && !Array.isArray(source.detail) ? source.detail : null)
    || (source.error_code || source.status === 'restricted' ? source : null)
    || null;

  const errorCode = source.error_code
    || body?.error_code
    || (typeof source.detail === 'object' && !Array.isArray(source.detail) ? source.detail?.error_code : null)
    || null;

  const failureMsg = source.failure && typeof source.failure === 'object'
    ? source.failure.error_message
    : null;
  const message = formatApiErrorDetail(
    body?.message
      ?? body?.error_message
      ?? (typeof source.detail === 'string' ? source.detail : null)
      ?? (typeof source.detail === 'object' ? source.detail?.message || source.detail?.detail || source.detail?.error_message : null)
      ?? source.error_message
      ?? failureMsg
      ?? source.message
      ?? body?.detail,
    'Request failed',
  );

  return {
    message,
    error_code: errorCode ? String(errorCode) : null,
    status: source.status ?? body?.status ?? null,
    http_status: source.http_status ?? (typeof source.status === 'number' ? source.status : null),
    body: body || source,
  };
}

export function isMavenOffHoursPayload(source) {
  const payload = extractApiErrorPayload(source);
  if (!payload) return false;
  if (payload.error_code === MAVEN_DB_OFF_HOURS) return true;
  if (payload.http_status === 423 || payload.status === 423) return true;
  if (payload.status === 'restricted' && String(payload.message || '').toLowerCase().includes('maven')) {
    return true;
  }
  const raw = `${payload.message || ''} ${payload.error_code || ''}`.toLowerCase();
  return raw.includes('maven_db_off_hours')
    || raw.includes('maven database')
    || raw.includes('maven db access')
    || (raw.includes('maven') && raw.includes('off-hours'));
}

/**
 * @returns {{ title: string, message: string, error_code: string } | null}
 */
export function parseMavenRestriction(source) {
  if (!isMavenOffHoursPayload(source)) return null;
  const payload = extractApiErrorPayload(source);
  return {
    title: MAVEN_RESTRICTION_TITLE,
    message: payload?.message
      || 'Database access to the protected Maven source is temporarily disabled.',
    error_code: MAVEN_DB_OFF_HOURS,
  };
}

/**
 * Attach structured fields onto an Error from an HTTP JSON body.
 */
export function enrichHttpError(err, { status, body } = {}) {
  if (!err) return err;
  if (status != null) err.status = status;
  if (body != null) {
    err.body = body;
    err.error_code = body.error_code
      || (typeof body.detail === 'object' && !Array.isArray(body.detail) ? body.detail?.error_code : null)
      || err.error_code
      || null;
    if (body.detail !== undefined) err.detail = body.detail;
  }
  return err;
}
