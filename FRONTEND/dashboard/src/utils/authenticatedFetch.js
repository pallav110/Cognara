/**
 * Utility function for making authenticated fetch requests
 * Automatically includes the Authorization header with Bearer token
 */
import { getToken, removeToken } from './tokenManager';
import { notifySessionExpired } from './authErrorHandler';
import { getTimezoneHeaders } from './timezoneHeaders';
import { enrichHttpError, formatApiErrorDetail, parseMavenRestriction } from './apiErrorUtils';

/**
 * Make an authenticated fetch request
 * @param {string} url - The URL to fetch
 * @param {Object} options - Fetch options (method, body, headers, etc.)
 * @returns {Promise<Response>} Fetch response
 */
export const authenticatedFetch = async (url, options = {}) => {
  const token = getToken();
  
  if (!token) {
    throw new Error('No authentication token found');
  }

  const isFormData =
    typeof FormData !== 'undefined' && options?.body instanceof FormData;

  const headers = {
    ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
    'Authorization': `Bearer ${token}`,
    ...getTimezoneHeaders(),
    ...options.headers,
  };

  const response = await fetch(url, {
    ...options,
    headers,
  });

  if (response.status === 401) {
    // Token expired or invalid. Do NOT redirect here — the caller decides how
    // to surface a session expiry (inline notification, login redirect, or a
    // silent retry). Clearing the stale token is still correct so the next
    // request doesn't keep sending it.
    removeToken();
    localStorage.removeItem('user');
    // Tell the app the session is over. Without this the provider kept
    // `isAuthenticated` true and the user sat in an app whose every
    // request returned 401.
    notifySessionExpired();
    const err = new Error('Session expired');
    err.status = 401;
    err.sessionExpired = true;
    throw err;
  }

  return response;
};

/**
 * Make an authenticated fetch request and return JSON
 * @param {string} url - The URL to fetch
 * @param {Object} options - Fetch options (method, body, headers, etc.)
 * @returns {Promise<Object>} Parsed JSON response
 */
export const authenticatedFetchJson = async (url, options = {}) => {
  const response = await authenticatedFetch(url, options);
  const acceptHttpStatuses = new Set(
    Array.isArray(options.acceptHttpStatuses) ? options.acceptHttpStatuses : [],
  );

  if (!response.ok && !acceptHttpStatuses.has(response.status)) {
    let errorDetail = `HTTP error! status: ${response.status}`;
    let rawDetail = null;
    let errorBody = null;
    try {
      errorBody = await response.json();
      // Prefer top-level message for restricted payloads (e.g. Maven 423)
      const raw = errorBody.message ?? errorBody.detail ?? errorBody.error;
      rawDetail = errorBody.detail !== undefined ? errorBody.detail : raw;
      errorDetail = formatApiErrorDetail(raw, errorDetail);
      const maven = parseMavenRestriction({
        status: response.status,
        body: errorBody,
        error_code: errorBody.error_code,
        message: errorDetail,
      });
      if (maven) {
        errorDetail = maven.message;
      } else {
        errorDetail = `${errorDetail} (${response.status})`;
      }
    } catch {
      // Response wasn't JSON — stick with the status code message
    }
    const err = new Error(errorDetail);
    enrichHttpError(err, { status: response.status, body: errorBody });
    err.detail = rawDetail ?? err.detail;
    throw err;
  }

  if (response.status === 204) {
    return {};
  }

  const body = await response.json();
  if (acceptHttpStatuses.has(response.status)) {
    return { ...body, _httpStatus: response.status };
  }
  return body;
};































