/**
 * Centralized Timezone Headers Utility
 * Provides consistent user timezone context for all API requests.
 * Avoids duplicating Intl.DateTimeFormat logic across multiple files.
 */

/**
 * Get the user's IANA timezone string (e.g. "America/New_York").
 * Falls back to an empty string if detection fails.
 * @returns {string}
 */
export const getUserTimezone = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  } catch {
    return '';
  }
};

/**
 * Build a plain object of timezone-related headers that the backend expects.
 * Safe to spread into any fetch / XMLHttpRequest header bag.
 *
 * Headers:
 *  - X-User-Timezone    – IANA timezone (e.g. "Europe/London")
 *  - X-User-Localtime   – ISO 8601 timestamp of the client's current time
 *  - X-User-Offset-Minutes – minutes offset from UTC (getTimezoneOffset())
 *
 * @returns {Record<string, string>}
 */
export const getTimezoneHeaders = () => {
  try {
    return {
      'X-User-Timezone': getUserTimezone(),
      'X-User-Localtime': new Date().toISOString(),
      'X-User-Offset-Minutes': String(new Date().getTimezoneOffset()),
    };
  } catch {
    return {};
  }
};
