/**
 * Centralized Token Manager
 * Single source of truth for authentication token access.
 * All modules should use this instead of direct localStorage calls.
 */

const TOKEN_KEY = 'access_token';

/**
 * Get the current authentication token
 * @returns {string|null} The JWT token or null if not authenticated
 */
export const getToken = () => {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
};

/**
 * Set the authentication token
 * @param {string} token - The JWT token to store
 */
export const setToken = (token) => {
  try {
    localStorage.setItem(TOKEN_KEY, token);
  } catch (e) {
    console.error('Failed to persist token:', e);
  }
};

/**
 * Remove the authentication token
 */
export const removeToken = () => {
  try {
    localStorage.removeItem(TOKEN_KEY);
  } catch {
    // Ignore removal errors
  }
};

/**
 * Check if a token exists (does NOT validate it)
 * @returns {boolean}
 */
export const hasToken = () => !!getToken();

/**
 * Build an Authorization header object for the current token.
 * Returns an empty object when no token is available so it can
 * be safely spread into a headers object.
 * @returns {{ Authorization?: string }}
 */
export const getAuthHeader = () => {
  const token = getToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
};
