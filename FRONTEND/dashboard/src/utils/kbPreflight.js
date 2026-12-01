/**
 * Stage 0 — live connection capability preflight (KB pipeline gate).
 *
 *   GET  /kb/connections/{connection_id}/preflight — latest stored profile (no source contact)
 *   POST /kb/connections/{connection_id}/preflight — live verify + persist immutable profile
 */

import { getApiUrl } from '../config/api';
import { authenticatedFetchJson } from './authenticatedFetch';
import { formatDateTimeForUser, parseBackendTimestamp } from './timeFormatter';

export const PREFLIGHT_STATUSES = {
  READY: 'ready',
  BLOCKING: 'blocking',
};

/** UI state machine values (handbook). */
export const PREFLIGHT_UI_STATES = {
  LOADING: 'loading',
  NOT_VERIFIED: 'not_verified',
  VERIFYING: 'verifying',
  READY: 'ready',
  BLOCKING: 'blocking',
  STALE: 'stale',
  ERROR: 'error',
};

export const PREFLIGHT_CONNECTION_KINDS = {
  POSTGRESQL: 'postgresql',
  MYSQL: 'mysql',
  MARIADB: 'mariadb',
  MONGODB: 'mongodb',
  EXCEL: 'excel',
  GSHEET: 'gsheet',
  BIGQUERY: 'bigquery',
  SNOWFLAKE: 'snowflake',
  OTHER: 'other',
};

/** Codes that Stage 1 may return as 409 — route user back to verification. */
export const PREFLIGHT_CONFLICT_CODES = new Set([
  'preflight_required',
  'preflight_invalid',
  'preflight_stale',
  'preflight_stale_connection_changed',
  'preflight_blocking',
  'read_only_not_configured',
  'read_only_not_verified',
  'metadata_access_unavailable',
  'source_preflight_failed',
  'connection_changed_during_preflight',
  'unsupported_source_dialect',
]);

/** Default success copy (Stage 0 ready). */
export const PREFLIGHT_READY_MESSAGE =
  'Connection verified. ProactiveAI can read metadata and run bounded read-only queries. Knowledge setup is ready to start.';

const BLOCKING_REASON_COPY = {
  read_only_not_configured: {
    title: 'Read-only mode required',
    message: 'Enable read-only mode on this connection, then verify again.',
    action: 'open_settings',
  },
  source_preflight_failed: {
    title: 'Could not reach the source',
    message: 'Check host, credentials and network, then verify again.',
    action: 'retry',
  },
  read_only_not_verified: {
    title: 'Read-only access could not be verified',
    message: 'Correct database permissions so the session is read-only, then verify again.',
    action: 'retry',
  },
  metadata_access_unavailable: {
    title: 'Metadata access required',
    message: 'Grant metadata permissions (tables, columns, keys), then verify again.',
    action: 'retry',
  },
  unsupported_source_dialect: {
    title: 'Source type not supported',
    message: 'Choose a supported MySQL or PostgreSQL source.',
    action: 'open_settings',
  },
  connection_changed_during_preflight: {
    title: 'Connection changed during verification',
    message: 'Run verification again with the current settings.',
    action: 'retry',
  },
  preflight_stale_connection_changed: {
    title: 'Connection settings changed',
    message: 'Verification is stale. Run verification again before building knowledge.',
    action: 'retry',
  },
  preflight_stale: {
    title: 'Verification expired',
    message: 'Run verification again before starting knowledge setup.',
    action: 'retry',
  },
  preflight_required: {
    title: 'Verification required',
    message: 'Verify this connection before starting knowledge setup.',
    action: 'retry',
  },
  preflight_blocking: {
    title: 'Connection is not ready',
    message: 'Fix the blocking issue and verify again.',
    action: 'retry',
  },
  preflight_invalid: {
    title: 'Stored verification is invalid',
    message: 'Run verification again.',
    action: 'retry',
  },
};

const UNSUPPORTED_COPY = {
  [PREFLIGHT_CONNECTION_KINDS.EXCEL]:
    'Excel and CSV sources use file ingestion — SQL preflight does not apply.',
  [PREFLIGHT_CONNECTION_KINDS.GSHEET]:
    'Google Sheets sources use file ingestion — SQL preflight does not apply.',
  [PREFLIGHT_CONNECTION_KINDS.BIGQUERY]:
    'BigQuery preflight is not available on this path yet. Use a supported SQL connector.',
  [PREFLIGHT_CONNECTION_KINDS.SNOWFLAKE]:
    'Snowflake preflight is not available on this path yet. Use a supported SQL connector.',
  [PREFLIGHT_CONNECTION_KINDS.OTHER]:
    'Knowledge preflight is available for MySQL, MariaDB, PostgreSQL, and MongoDB only.',
};

/**
 * Normalize connection.type into a preflight kind bucket.
 * @param {string | null | undefined} type
 * @param {{ dialect?: string | null, server_version?: string | null }} [hints]
 */
export function resolvePreflightConnectionKind(type, hints = {}) {
  const dialect = String(hints.dialect || '').toLowerCase();
  if (dialect.includes('mariadb')) return PREFLIGHT_CONNECTION_KINDS.MARIADB;
  if (dialect.includes('postgres')) return PREFLIGHT_CONNECTION_KINDS.POSTGRESQL;
  if (dialect.includes('mysql')) return PREFLIGHT_CONNECTION_KINDS.MYSQL;

  const t = String(type || '').toLowerCase();
  if (t === 'postgresql' || t === 'postgres') return PREFLIGHT_CONNECTION_KINDS.POSTGRESQL;
  if (t === 'mysql') return PREFLIGHT_CONNECTION_KINDS.MYSQL;
  if (t === 'mariadb') return PREFLIGHT_CONNECTION_KINDS.MARIADB;
  if (t === 'mongodb') return PREFLIGHT_CONNECTION_KINDS.MONGODB;
  if (t === 'excel' || t === 'xlsx' || t === 'csv') return PREFLIGHT_CONNECTION_KINDS.EXCEL;
  if (t === 'gsheet' || t === 'google_sheets' || t === 'googlesheets') {
    return PREFLIGHT_CONNECTION_KINDS.GSHEET;
  }
  if (t === 'bigquery') return PREFLIGHT_CONNECTION_KINDS.BIGQUERY;
  if (t === 'snowflake') return PREFLIGHT_CONNECTION_KINDS.SNOWFLAKE;
  return PREFLIGHT_CONNECTION_KINDS.OTHER;
}

/** True when Stage 0 live preflight applies to this connector. */
export function isPreflightSupportedKind(kind) {
  return kind === PREFLIGHT_CONNECTION_KINDS.POSTGRESQL
    || kind === PREFLIGHT_CONNECTION_KINDS.MYSQL
    || kind === PREFLIGHT_CONNECTION_KINDS.MARIADB
    || kind === PREFLIGHT_CONNECTION_KINDS.MONGODB;
}

export function getPreflightUnsupportedMessage(kind) {
  return UNSUPPORTED_COPY[kind] || UNSUPPORTED_COPY[PREFLIGHT_CONNECTION_KINDS.OTHER];
}

/**
 * Handbook ready gate (UX only — backend revalidates on create).
 * @param {object | null | undefined} profile
 */
export function isReadyKbPreflight(profile) {
  if (!profile) return false;
  return String(profile.status || '').toLowerCase() === PREFLIGHT_STATUSES.READY
    && String(profile.connection_health || '').toLowerCase() === 'ready'
    && profile.is_stale === false;
}

/** @deprecated Prefer isReadyKbPreflight — kept for existing call sites. */
export function isPreflightProfileReady(profile) {
  return isReadyKbPreflight(profile);
}

/**
 * Resolve handbook UI state from profile + loading flags.
 */
export function resolvePreflightUiState({
  profile = null,
  loading = false,
  verifying = false,
  error = null,
  loaded = false,
} = {}) {
  if (verifying) return PREFLIGHT_UI_STATES.VERIFYING;
  if (loading && !loaded) return PREFLIGHT_UI_STATES.LOADING;
  if (error && !profile) return PREFLIGHT_UI_STATES.ERROR;
  if (!loaded) return PREFLIGHT_UI_STATES.LOADING;
  if (!profile) return PREFLIGHT_UI_STATES.NOT_VERIFIED;
  if (profile.is_stale) return PREFLIGHT_UI_STATES.STALE;
  if (isReadyKbPreflight(profile)) return PREFLIGHT_UI_STATES.READY;
  if (String(profile.status || '').toLowerCase() === PREFLIGHT_STATUSES.BLOCKING
    || profile.blocking_reason) {
    return PREFLIGHT_UI_STATES.BLOCKING;
  }
  if (error) return PREFLIGHT_UI_STATES.ERROR;
  return PREFLIGHT_UI_STATES.NOT_VERIFIED;
}

export function getPreflightSectionTitle(kind) {
  switch (kind) {
    case PREFLIGHT_CONNECTION_KINDS.POSTGRESQL:
      return 'PostgreSQL verification';
    case PREFLIGHT_CONNECTION_KINDS.MYSQL:
      return 'MySQL verification';
    case PREFLIGHT_CONNECTION_KINDS.MARIADB:
      return 'MariaDB verification';
    case PREFLIGHT_CONNECTION_KINDS.MONGODB:
      return 'MongoDB verification';
    default:
      return 'Connection verification';
  }
}

/**
 * Ready body — always the product copy (ignore server message for display).
 */
export function getPreflightReadyMessage() {
  return PREFLIGHT_READY_MESSAGE;
}

/** First line: "MySQL 8.0.39" / "PostgreSQL 15.3" from measured profile. */
export function getPreflightDialectVersionLabel(profile, fallbackKind = null) {
  if (!profile && !fallbackKind) return null;
  const rawDialect = String(profile?.dialect || fallbackKind || '').trim();
  if (!rawDialect) return null;
  const label = rawDialect.charAt(0).toUpperCase() + rawDialect.slice(1);
  const version = profile?.server_version ? String(profile.server_version).trim() : '';
  return version ? `${label} ${version}` : label;
}

/** Dialect · version · read-only · metadata summary line (detail views). */
export function getPreflightCapabilitySummary(profile) {
  if (!profile) return null;
  const parts = [];
  const dialect = profile.dialect || profile.kind;
  const version = profile.server_version;
  if (dialect) {
    const label = String(dialect).charAt(0).toUpperCase() + String(dialect).slice(1);
    parts.push(version ? `${label} ${version}` : label);
  }
  if (profile.read_only_verified === true) parts.push('Read-only');
  else if (profile.read_only_verified === false) parts.push('Not read-only');

  const meta = profile.metadata_access;
  if (meta && typeof meta === 'object') {
    const ok = ['tables', 'columns', 'keys', 'comments'].filter((k) => meta[k] === true);
    if (ok.length) parts.push('Metadata available');
  } else if (profile.connection_health === 'ready') {
    parts.push('Metadata available');
  }

  if (profile.supports_statement_timeout === false
    && profile.timeout_strategy === 'application_timeout') {
    parts.push('App-level timeout protection');
  } else if (profile.supports_statement_timeout === true) {
    parts.push('Statement timeout');
  }

  return parts.length ? parts.join(' · ') : null;
}

/**
 * Blocking / stale copy for UI.
 * @returns {{ title: string, message: string, action: 'retry' | 'open_settings' | null }}
 */
export function getPreflightBlockingCopy(profile, kind = null) {
  if (!profile) {
    return {
      title: 'Verification required',
      message: 'Verify this connection before starting knowledge setup.',
      action: 'retry',
    };
  }
  if (profile.is_stale) {
    return {
      title: 'Verification expired',
      message: profile.message
        || 'Verification expired or connection settings changed. Run verification again.',
      action: 'retry',
    };
  }

  const code = profile.blocking_reason ? String(profile.blocking_reason) : null;
  const mapped = code ? BLOCKING_REASON_COPY[code] : null;
  if (mapped) {
    const isMongoMeta = code === 'metadata_access_unavailable'
      && kind === PREFLIGHT_CONNECTION_KINDS.MONGODB;
    return {
      title: mapped.title,
      message: (typeof profile.message === 'string' && profile.message.trim())
        || (isMongoMeta
          ? 'Grant metadata permissions (collections and fields), then verify again.'
          : mapped.message),
      action: mapped.action,
    };
  }

  if (typeof profile.message === 'string' && profile.message.trim()) {
    return {
      title: 'Connection needs attention',
      message: profile.message.trim(),
      action: 'retry',
    };
  }

  if (profile.read_only_verified === false) {
    return {
      title: 'Read-only access could not be verified',
      message: kind === PREFLIGHT_CONNECTION_KINDS.POSTGRESQL
        ? 'PostgreSQL session is not read-only. Enable read-only mode on this connection.'
        : 'Database session is not read-only. Enable read-only mode on this connection.',
      action: 'open_settings',
    };
  }

  return {
    title: 'Connection is not ready',
    message: 'Fix the issue and verify again.',
    action: 'retry',
  };
}

/** @deprecated Prefer getPreflightBlockingCopy */
export function getPreflightBlockingMessage(profile, kind) {
  return getPreflightBlockingCopy(profile, kind).message;
}

/** @param {object} raw */
export function normalizePreflightProfile(raw) {
  if (!raw || typeof raw !== 'object') return null;

  const kind = resolvePreflightConnectionKind(null, {
    dialect: raw.dialect,
    server_version: raw.server_version,
  });

  const expiresAt = raw.expires_at ?? raw.expiration_at ?? null;
  const verifiedAt = raw.verified_at ?? raw.verification_at ?? null;
  let isStale = raw.is_stale;
  if (typeof isStale !== 'boolean' && expiresAt) {
    const exp = parseBackendTimestamp(expiresAt);
    if (exp) isStale = exp.getTime() <= Date.now();
  }

  const profile = {
    ...raw,
    status: raw.status != null ? String(raw.status).toLowerCase() : null,
    dialect: raw.dialect ?? null,
    server_version: raw.server_version ?? null,
    read_only_verified: raw.read_only_verified != null
      ? Boolean(raw.read_only_verified)
      : null,
    connection_health: raw.connection_health != null
      ? String(raw.connection_health).toLowerCase()
      : null,
    blocking_reason: raw.blocking_reason ?? null,
    message: raw.message ?? null,
    diagnostic: raw.diagnostic ?? null,
    metadata_access: raw.metadata_access && typeof raw.metadata_access === 'object'
      ? raw.metadata_access
      : null,
    supports_statement_timeout: raw.supports_statement_timeout != null
      ? Boolean(raw.supports_statement_timeout)
      : null,
    timeout_strategy: raw.timeout_strategy ?? null,
    is_stale: Boolean(isStale),
    verified_at: verifiedAt,
    expires_at: expiresAt,
    profile_id: raw.profile_id ?? raw.id ?? null,
    profile_version: raw.profile_version ?? null,
    kind,
    ready: false,
  };

  profile.ready = isReadyKbPreflight(profile);
  return profile;
}

export function formatPreflightVerifiedAt(profile) {
  if (!profile?.verified_at) return null;
  return formatDateTimeForUser(profile.verified_at, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function formatPreflightExpiresAt(profile) {
  if (!profile?.expires_at) return null;
  return formatDateTimeForUser(profile.expires_at, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

/** GET /kb/connections/{connection_id}/preflight */
export async function getKbConnectionPreflight(connectionId) {
  const id = Number(connectionId);
  if (!Number.isFinite(id)) throw new Error('connection_id is required');
  const raw = await authenticatedFetchJson(
    getApiUrl(`kb/connections/${encodeURIComponent(String(id))}/preflight`),
  );
  return normalizePreflightProfile(raw);
}

/** POST /kb/connections/{connection_id}/preflight — live verify */
export async function verifyKbConnection(connectionId) {
  const id = Number(connectionId);
  if (!Number.isFinite(id)) throw new Error('connection_id is required');
  const raw = await authenticatedFetchJson(
    getApiUrl(`kb/connections/${encodeURIComponent(String(id))}/preflight`),
    { method: 'POST' },
  );
  return normalizePreflightProfile(raw);
}

/** @deprecated Prefer verifyKbConnection */
export async function runKbConnectionPreflight(connectionId) {
  return verifyKbConnection(connectionId);
}

/**
 * Parse Stage 1 / Stage 0 errors that require verification.
 * @returns {{
 *   code?: string,
 *   message?: string,
 *   reason?: string,
 *   connection_id?: number,
 *   preflight_endpoint?: string,
 * } | null}
 */
export function parsePreflightRequiredConflict(err) {
  if (!err) return null;
  const http = err.status;
  let detail = err.detail;
  if (typeof detail === 'string') {
    try { detail = JSON.parse(detail); } catch { /* keep string */ }
  }

  const fromObj = (obj) => {
    if (!obj || typeof obj !== 'object') return null;
    // Prefer explicit conflict code; `reason` is a secondary field (e.g. missing_or_stale)
    const code = obj.code || obj.error_code || null;
    const reason = obj.reason != null ? String(obj.reason) : null;
    const message = obj.message || (typeof obj.detail === 'string' ? obj.detail : null) || null;
    const connectionId = obj.connection_id != null ? Number(obj.connection_id) : undefined;
    const preflightEndpoint = obj.preflight_endpoint
      || obj.next_endpoint
      || (obj.connection_id != null
        ? `/kb/connections/${obj.connection_id}/preflight`
        : null);
    const codeStr = code ? String(code) : (reason && PREFLIGHT_CONFLICT_CODES.has(reason) ? reason : '');
    const listed = (codeStr && PREFLIGHT_CONFLICT_CODES.has(codeStr))
      || (reason && PREFLIGHT_CONFLICT_CODES.has(reason));
    const looksPreflight = listed
      || /preflight/i.test(codeStr)
      || (message && /preflight|verification|capability profile/i.test(String(message)))
      || Boolean(preflightEndpoint);
    if (!looksPreflight) return null;
    return {
      code: codeStr || undefined,
      reason: reason || undefined,
      message: message ? String(message) : undefined,
      connection_id: Number.isFinite(connectionId) ? connectionId : undefined,
      preflight_endpoint: preflightEndpoint ? String(preflightEndpoint) : undefined,
    };
  };

  if (http === 404 || http === 409) {
    if (detail && typeof detail === 'object') {
      const parsed = fromObj(detail);
      if (parsed) return parsed;
      if (detail.code === 'preflight_required' || detail.reason === 'missing_or_stale') {
        return {
          code: detail.code || 'preflight_required',
          reason: detail.reason != null ? String(detail.reason) : undefined,
          message: detail.message || 'Connection preflight has not been run.',
          connection_id: detail.connection_id != null ? Number(detail.connection_id) : undefined,
          preflight_endpoint: detail.preflight_endpoint,
        };
      }
    }
    if (typeof err.detail === 'string' && /preflight/i.test(err.detail)) {
      return { message: err.detail };
    }
  }

  if (detail && typeof detail === 'object') {
    return fromObj(detail);
  }
  return null;
}

/** Pre-run setup phases (before run_id / SSE). */
export const KB_SETUP_PHASES = {
  PREFLIGHT: 'preflight',
  BLOCKED: 'blocked',
  QUEUEING: 'queueing',
};

/**
 * Live Stage 0 verify. Returns ready gate + copy for UI.
 * Unsupported kinds skip (ready=true, skipped=true) when connectionType provided.
 *
 * @param {number|string} connectionId
 * @param {{ connectionType?: string | null }} [options]
 */
export async function ensureKbPreflightReady(connectionId, options = {}) {
  const { connectionType = null } = options;
  const kind = resolvePreflightConnectionKind(connectionType);

  if (connectionType != null && !isPreflightSupportedKind(kind)) {
    return {
      skipped: true,
      ready: true,
      profile: null,
      blocking_reason: null,
      title: null,
      message: null,
    };
  }

  const profile = await verifyKbConnection(connectionId);
  if (isReadyKbPreflight(profile) || profile?.ready === true) {
    return {
      skipped: false,
      ready: true,
      profile,
      blocking_reason: null,
      title: null,
      message: null,
    };
  }

  const copy = getPreflightBlockingCopy(profile, kind);
  return {
    skipped: false,
    ready: false,
    profile,
    blocking_reason: profile?.blocking_reason ?? null,
    title: copy.title,
    message: copy.message || profile?.blocking_reason || 'Connection verification failed.',
  };
}

/**
 * Build a blocked-setup Error for callers (no run created).
 * @param {Awaited<ReturnType<typeof ensureKbPreflightReady>>} result
 * @param {object} [extra]
 */
export function buildPreflightBlockedError(result, extra = {}) {
  return Object.assign(
    new Error(result?.message || 'Connection verification failed.'),
    {
      setupPhase: KB_SETUP_PHASES.BLOCKED,
      preflightBlocked: true,
      profile: result?.profile ?? null,
      blocking_reason: result?.blocking_reason ?? null,
      title: result?.title || 'Verification required',
      ...extra,
    },
  );
}
