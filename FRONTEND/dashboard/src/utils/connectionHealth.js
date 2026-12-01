/**
 * Connection source health helpers — typed fields only; never infer from logs.
 */

/** @typedef {import('../types/connectionHealth').ConnectionHealth} ConnectionHealth */
/** @typedef {import('../types/connectionHealth').ConnectionHealthStatus} ConnectionHealthStatus */
/** @typedef {import('../types/connectionHealth').PausedReasonCode} PausedReasonCode */
/** @typedef {import('../types/connectionHealth').HealthAction} HealthAction */

export const CONNECTION_HEALTH_STATUSES = [
  'unknown',
  'healthy',
  'degraded',
  'auto_paused',
  'manual_paused',
];

export const HEALTH_ACTIONS = ['test', 'pause', 'resume'];

/** UI labels for health_status (and FE-local Testing). */
export const HEALTH_STATUS_LABELS = {
  unknown: 'Disconnected / Unknown',
  healthy: 'Connected',
  degraded: 'Degraded',
  auto_paused: 'Auto-paused',
  manual_paused: 'Manually paused',
  testing: 'Testing',
};

/** Chip styles keyed by status (dashboard dark theme). */
export const HEALTH_STATUS_CHIP_STYLES = {
  unknown: 'bg-gray-500/25 text-gray-200 border-white/20',
  healthy: 'bg-emerald-500/25 text-emerald-200 border-emerald-400/40',
  degraded: 'bg-amber-500/25 text-amber-200 border-amber-400/40',
  auto_paused: 'bg-red-500/25 text-red-200 border-red-400/40',
  manual_paused: 'bg-orange-500/25 text-orange-200 border-orange-400/40',
  testing: 'bg-blue-500/25 text-blue-200 border-blue-400/40',
};

/** Fallback only when paused_reason_safe is null. Prefer API safe text. */
export const PAUSED_REASON_SAFE_FALLBACK = {
  AUTH_FAILED: 'Credentials rejected',
  HOST_UNREACHABLE: 'Source unavailable',
  NETWORK_TIMEOUT: 'Source timed out',
  PROXY_UNAVAILABLE: 'Proxy unavailable',
  CONNECTION_LOST: 'Connection lost',
  POOL_UNAVAILABLE: 'Connection pool unavailable',
  MANUAL_PAUSE: 'Refresh paused by administrator',
  UNKNOWN_CONNECTION: 'Source unavailable',
};

export const STALE_HEALTH_STATUSES = new Set(['degraded', 'auto_paused', 'manual_paused']);

/**
 * @param {ConnectionHealthStatus | 'testing' | string | null | undefined} status
 * @returns {string}
 */
export function getHealthStatusLabel(status) {
  if (!status) return HEALTH_STATUS_LABELS.unknown;
  return HEALTH_STATUS_LABELS[status] || HEALTH_STATUS_LABELS.unknown;
}

/**
 * @param {ConnectionHealthStatus | 'testing' | string | null | undefined} status
 * @returns {string}
 */
export function getHealthStatusChipStyle(status) {
  if (!status) return HEALTH_STATUS_CHIP_STYLES.unknown;
  return HEALTH_STATUS_CHIP_STYLES[status] || HEALTH_STATUS_CHIP_STYLES.unknown;
}

/**
 * User-visible reason only. Never surface paused_reason_code as primary copy.
 * @param {Pick<ConnectionHealth, 'paused_reason_safe' | 'paused_reason_code'> | null | undefined} health
 * @returns {string | null}
 */
export function getSafePausedReason(health) {
  if (!health) return null;
  if (health.paused_reason_safe) return health.paused_reason_safe;
  const code = health.paused_reason_code;
  if (code && PAUSED_REASON_SAFE_FALLBACK[code]) {
    return PAUSED_REASON_SAFE_FALLBACK[code];
  }
  return null;
}

/**
 * @param {string | null | undefined} status
 * @returns {boolean}
 */
export function isStaleHealthStatus(status) {
  return STALE_HEALTH_STATUSES.has(status);
}

/**
 * @param {ConnectionHealth | null | undefined} health
 * @param {HealthAction} action
 * @returns {boolean}
 */
export function canPerformHealthAction(health, action) {
  if (!health || !Array.isArray(health.allowed_actions)) return false;
  return health.allowed_actions.includes(action);
}

/**
 * Superadmin ops: ignore allowed_actions; still pick sensible buttons by state.
 * Always allow Test. Pause when not already paused. Resume when degraded/paused.
 * @param {import('../types/connectionHealth').ConnectionHealthStatus | string | null | undefined} status
 * @returns {import('../types/connectionHealth').HealthAction[]}
 */
export function getSuperadminForceHealthActions(status) {
  const actions = ['test'];
  if (status === 'auto_paused' || status === 'manual_paused') {
    actions.push('resume');
    return actions;
  }
  if (status === 'degraded') {
    actions.push('pause', 'resume');
    return actions;
  }
  // healthy / unknown / other
  actions.push('pause');
  return actions;
}

/**
 * Banner copy for chart/widget stale states.
 * @param {ConnectionHealth | null | undefined} health
 * @param {(ts: string|null) => string} formatTime
 * @returns {string | null}
 */
export function getStaleBannerMessage(health, formatTime = () => '') {
  if (!health || !isStaleHealthStatus(health.health_status)) return null;

  const reason = getSafePausedReason(health);
  const nextRetry = health.next_refresh_retry_at
    ? formatTime(health.next_refresh_retry_at)
    : null;

  switch (health.health_status) {
    case 'degraded': {
      const retryPart = nextRetry ? ` Next retry: ${nextRetry}.` : '';
      return `Source degraded. Showing last successful data.${retryPart}`;
    }
    case 'auto_paused': {
      const reasonPart = reason ? ` ${reason}.` : '';
      return `Refresh auto-paused.${reasonPart} Admin can Test & Resume.`;
    }
    case 'manual_paused': {
      const reasonPart = reason ? ` ${reason}.` : '';
      return `Refresh paused.${reasonPart}`;
    }
    default:
      return null;
  }
}

/**
 * Toast copy for a POST connections/:id/test result.
 * The API reports success whenever the source is reachable, even while refresh
 * is paused, so the status decides the wording rather than result.message.
 * @param {{ success?: boolean, message?: string, health?: any } | null | undefined} result
 * @returns {{ type: 'success' | 'error' | 'info', message: string }}
 */
export function getHealthTestToast(result) {
  const health = normalizeConnectionHealth(result?.health || result);
  const reason = getSafePausedReason(health);
  const reasonPart = reason ? `: ${reason}` : '';

  if (!result?.success) {
    return {
      type: 'error',
      message: reason ? `Health test failed: ${reason}` : 'Health test failed',
    };
  }

  switch (health?.health_status) {
    case 'healthy':
      return { type: 'success', message: 'Connection healthy' };
    case 'degraded':
      return { type: 'info', message: `Source reachable but degraded${reasonPart}` };
    case 'auto_paused':
      return { type: 'info', message: `Source reachable, refresh auto-paused${reasonPart}` };
    case 'manual_paused':
      return { type: 'info', message: `Source reachable, refresh paused${reasonPart}` };
    default:
      return {
        type: 'info',
        message: health?.is_connected ? 'Connection reachable' : 'Connection state unknown',
      };
  }
}

/**
 * Normalize API payload into ConnectionHealth shape (defensive).
 * @param {any} raw
 * @returns {ConnectionHealth | null}
 */
export function normalizeConnectionHealth(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const status = CONNECTION_HEALTH_STATUSES.includes(raw.health_status)
    ? raw.health_status
    : 'unknown';

  const allowed = Array.isArray(raw.allowed_actions)
    ? raw.allowed_actions.filter((a) => HEALTH_ACTIONS.includes(a))
    : [];

  return {
    connection_id: Number(raw.connection_id),
    company_code: raw.company_code ?? null,
    health_status: status,
    is_connected: Boolean(raw.is_connected),
    last_health_checked_at: raw.last_health_checked_at ?? null,
    last_health_success_at: raw.last_health_success_at ?? null,
    consecutive_refresh_failures: Number(raw.consecutive_refresh_failures) || 0,
    next_refresh_retry_at: raw.next_refresh_retry_at ?? null,
    paused_reason_code: raw.paused_reason_code ?? null,
    paused_reason_safe: raw.paused_reason_safe ?? null,
    allowed_actions: allowed,
    health_version: Number(raw.health_version) || 0,
  };
}

/** Section 7 mocks — build UI without backend. */
/** @type {Record<ConnectionHealthStatus, ConnectionHealth>} */
export const CONNECTION_HEALTH_MOCKS = {
  unknown: {
    connection_id: 1,
    company_code: 'ACME',
    health_status: 'unknown',
    is_connected: false,
    last_health_checked_at: null,
    last_health_success_at: null,
    consecutive_refresh_failures: 0,
    next_refresh_retry_at: null,
    paused_reason_code: null,
    paused_reason_safe: null,
    allowed_actions: ['test', 'pause'],
    health_version: 0,
  },
  healthy: {
    connection_id: 1,
    company_code: 'ACME',
    health_status: 'healthy',
    is_connected: true,
    last_health_checked_at: '2026-08-03T12:00:00',
    last_health_success_at: '2026-08-03T12:00:00',
    consecutive_refresh_failures: 0,
    next_refresh_retry_at: null,
    paused_reason_code: null,
    paused_reason_safe: null,
    allowed_actions: ['test', 'pause'],
    health_version: 4,
  },
  degraded: {
    connection_id: 1,
    company_code: 'ACME',
    health_status: 'degraded',
    is_connected: false,
    last_health_checked_at: '2026-08-03T12:05:00',
    last_health_success_at: '2026-08-03T11:00:00',
    consecutive_refresh_failures: 1,
    next_refresh_retry_at: '2026-08-03T12:10:00',
    paused_reason_code: 'HOST_UNREACHABLE',
    paused_reason_safe: 'Source unavailable',
    allowed_actions: ['test', 'pause', 'resume'],
    health_version: 5,
  },
  auto_paused: {
    connection_id: 1,
    company_code: 'ACME',
    health_status: 'auto_paused',
    is_connected: false,
    last_health_checked_at: '2026-08-03T12:20:00',
    last_health_success_at: '2026-08-03T11:00:00',
    consecutive_refresh_failures: 3,
    next_refresh_retry_at: null,
    paused_reason_code: 'AUTH_FAILED',
    paused_reason_safe: 'Credentials rejected',
    allowed_actions: ['test', 'resume'],
    health_version: 7,
  },
  manual_paused: {
    connection_id: 1,
    company_code: 'ACME',
    health_status: 'manual_paused',
    is_connected: false,
    last_health_checked_at: '2026-08-03T12:30:00',
    last_health_success_at: '2026-08-03T11:00:00',
    consecutive_refresh_failures: 0,
    next_refresh_retry_at: null,
    paused_reason_code: 'MANUAL_PAUSE',
    paused_reason_safe: 'Refresh paused by administrator',
    allowed_actions: ['test', 'resume'],
    health_version: 8,
  },
};
