/**
 * Authentication Error Handler
 * Handles token expiration and automatic logout
 */
import { getToken, removeToken } from './tokenManager';

/**
 * Fired when the session expires.
 *
 * The app used to promise a redirect to the login page that never happened:
 * the token was cleared, but `AuthContext` only read the token once on
 * mount, so `isAuthenticated` stayed true and the user sat in a
 * fully-populated app whose every API call returned 401.
 *
 * The provider listens for this event and logs out properly.
 */
export const SESSION_EXPIRED_EVENT = 'proactive:session-expired';

export function notifySessionExpired() {
  try {
    window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT));
  } catch (e) {
    // A non-browser environment (tests) has no window.
  }
}

export const handleAuthError = (error, showNotification = true) => {
  // Check if it's a 401 error
  if (error?.status === 401 || error?.response?.status === 401) {
    console.warn('Authentication error detected, logging out user');

    if (showNotification) {
      showSessionExpiredNotification();
    }

    // Clear all authentication and user data.
    // NOTE: intentionally no window.location.reload() here — a full-page reload
    // was causing the PDF viewer / Sources hover reload loop. The provider
    // reacts to SESSION_EXPIRED_EVENT instead, which logs out without a
    // reload and without the promise of a redirect that never came.
    clearUserData();
    notifySessionExpired();

    return true; // Indicates that the error was handled
  }

  return false; // Error was not handled
};

/**
 * Show session expired notification
 */
const showSessionExpiredNotification = () => {
  // Remove any existing notifications
  const existingNotification = document.querySelector('.session-expired-notification');
  if (existingNotification) {
    existingNotification.remove();
  }
  
  // Create notification element
  const notification = document.createElement('div');
  notification.className = 'session-expired-notification';
  notification.style.cssText = `
    position: fixed;
    top: 20px;
    right: 20px;
    background: #fef3c7;
    border: 1px solid #f59e0b;
    border-radius: 8px;
    padding: 16px;
    box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1);
    z-index: 10000;
    max-width: 400px;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    animation: slideIn 0.3s ease-out;
  `;
  
  // Add CSS animation
  if (!document.querySelector('#session-expired-styles')) {
    const style = document.createElement('style');
    style.id = 'session-expired-styles';
    style.textContent = `
      @keyframes slideIn {
        from {
          transform: translateX(100%);
          opacity: 0;
        }
        to {
          transform: translateX(0);
          opacity: 1;
        }
      }
    `;
    document.head.appendChild(style);
  }
  
  notification.innerHTML = `
    <div style="display: flex; align-items: center; margin-bottom: 8px;">
      <div style="width: 20px; height: 20px; background: #f59e0b; border-radius: 50%; display: flex; align-items: center; justify-content: center; margin-right: 8px;">
        <span style="color: white; font-size: 12px;">⚠</span>
      </div>
      <strong style="color: #92400e;">Session Expired</strong>
    </div>
    <p style="color: #92400e; margin: 0; font-size: 14px;">
      Your session has expired. Please sign in again.
    </p>
  `;
  
  document.body.appendChild(notification);
  
  // Auto-remove after 3 seconds
  setTimeout(() => {
    if (notification.parentNode) {
      notification.style.animation = 'slideIn 0.3s ease-out reverse';
      setTimeout(() => {
        if (notification.parentNode) {
          notification.parentNode.removeChild(notification);
        }
      }, 300);
    }
  }, 3000);
};

/**
 * Clear all user data from localStorage
 */
export const clearUserData = () => {
  // Clear authentication data
  removeToken();
  localStorage.removeItem('user');

  // Revoke the cached document blobs. A blob URL holds the document bytes
  // in the page, so it must not outlive the permission that allowed
  // fetching it -- otherwise the next user of the tab could still read the
  // previous user's document from the cache.
  try {
    // Imported lazily so this module stays free of a cycle with the cache.
    // eslint-disable-next-line global-require
    const { clearDocumentPdfBlobCache } = require('./pdfBlobCache');
    clearDocumentPdfBlobCache();
  } catch (e) {
    // The cache is best-effort; a failure to clear it must not block logout.
  }

  // Clear all user-specific data
  const keysToRemove = [
    'activeConnectionId',
    'sidebarCollapsed',
    'lastSelectedDashboard',
    'dashboardLayout',
    'chatSessions',
    'selectedDashboardId',
    'userPreferences',
    'recentConnections',
    'cachedTables',
    'cachedCharts',
    'cachedReports',
    // Shopify-related items
    'shopify_oauth_state',
    'shopify_shop'
  ];
  
  keysToRemove.forEach(key => {
    localStorage.removeItem(key);
  });
  
  // Clear Shopify-related sessionStorage items
  try {
    sessionStorage.removeItem('shopify_callback_processed');
  } catch (e) {
    // Ignore sessionStorage errors
  }
  
  // Clear any other localStorage items that might contain user data
  Object.keys(localStorage).forEach(key => {
    if (key.startsWith('user_') || 
        key.startsWith('dashboard_') || 
        key.startsWith('connection_') ||
        key.startsWith('chat_') ||
        key.startsWith('report_') ||
        key.startsWith('shopify_')) {
      localStorage.removeItem(key);
    }
  });
  
};

/**
 * Check if user is authenticated
 */
export const isAuthenticated = () => {
  const token = getToken();
  const user = localStorage.getItem('user');
  return !!(token && user);
};

/**
 * Get current user from localStorage
 */
export const getCurrentUser = () => {
  try {
    const userStr = localStorage.getItem('user');
    return userStr ? JSON.parse(userStr) : null;
  } catch (error) {
    console.error('Error parsing user data:', error);
    return null;
  }
};

/**
 * Get authentication token
 */
export const getAuthToken = () => {
  return getToken();
};
