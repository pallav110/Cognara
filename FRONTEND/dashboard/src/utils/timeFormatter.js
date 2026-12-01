/**
 * Parse a backend timestamp (usually UTC ISO string) into a Date,
 * normalising "naive" strings (without timezone info) as UTC.
 * This ensures we always start from the correct instant in time.
 */
export const parseBackendTimestamp = (timestamp) => {
  if (!timestamp) return null;

  let date = new Date(timestamp);

  // If timestamp doesn't have timezone info, treat it as UTC.
  // Do NOT append Z when the string already has an offset like +00:00 —
  // that produces an invalid Date and shows up as "NaNm NaNs".
  if (
    typeof timestamp === 'string' &&
    !timestamp.endsWith('Z') &&
    !timestamp.match(/[+-]\d{2}:?\d{2}$/)
  ) {
    date = new Date(timestamp + 'Z');
  }

  if (isNaN(date.getTime())) return null;
  return date;
};

/**
 * Elapsed duration label for live timers (e.g. "4m 12s").
 * Uses server start stamps; clamps negative diffs (client clock skew) to null —
 * never shows a negative timer.
 * Returns null when the start timestamp cannot be parsed.
 */
export const formatElapsedDuration = (startedAt, endedAt = null) => {
  const start = parseBackendTimestamp(startedAt);
  if (!start) return null;
  const end = endedAt ? parseBackendTimestamp(endedAt) : new Date();
  if (!end) return null;
  const secs = Math.floor((end.getTime() - start.getTime()) / 1000);
  if (!Number.isFinite(secs) || secs < 0) return null;
  if (secs < 60) return `${secs}s`;
  const mins = Math.floor(secs / 60);
  const rem = secs % 60;
  return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
};

/**
 * Get the user's timezone from the browser. Falls back to UTC.
 */
export const getUserTimeZone = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch (e) {
    return 'UTC';
  }
};

/**
 * Format an absolute timestamp into the user's local timezone.
 * Backend should send UTC; we convert that instant into the user's zone.
 * 
 * @param {Date|string} timestamp
 * @param {Intl.DateTimeFormatOptions} options
 */
export const formatDateTimeForUser = (
  timestamp,
  options = {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  }
) => {
  const date = parseBackendTimestamp(timestamp);
  if (!date) return '';

  const timeZone = getUserTimeZone();

  return new Intl.DateTimeFormat(undefined, {
    timeZone,
    ...options,
  }).format(date);
};

/**
 * Format timestamp to relative time (e.g., "just now", "2 hours ago", "3 days ago")
 * Uses the same UTC-normalised parsing so "now" vs message time is correct
 * regardless of where the backend runs.
 * @param {Date|string} timestamp - The timestamp to format
 * @returns {string} - Formatted relative time string
 */
export const formatRelativeTime = (timestamp) => {
  // Handle invalid timestamps
  const messageTime = parseBackendTimestamp(timestamp);
  if (!messageTime) {
    return 'just now';
  }

  const now = new Date();

  const diffInMs = now - messageTime;
  const diffInSeconds = Math.floor(diffInMs / 1000);
  const diffInMinutes = Math.floor(diffInSeconds / 60);
  const diffInHours = Math.floor(diffInMinutes / 60);
  const diffInDays = Math.floor(diffInHours / 24);

  // Just now (less than 2 minutes)
  if (diffInMinutes < 2) {
    return 'just now';
  }

  // Minutes ago (less than 1 hour)
  if (diffInMinutes < 60) {
    return `${diffInMinutes} ${diffInMinutes === 1 ? 'minute' : 'minutes'} ago`;
  }

  // Hours ago (less than 24 hours)
  if (diffInHours < 24) {
    return `${diffInHours} ${diffInHours === 1 ? 'hour' : 'hours'} ago`;
  }

  // Days ago (1 or more days)
  return `${diffInDays} ${diffInDays === 1 ? 'day' : 'days'} ago`;
};

