/**
 * Authentication Service
 * Handles all authentication-related API calls
 */
import { API_BASE_URL } from '../config/api';
import { getToken, setToken, removeToken } from '../utils/tokenManager';

// Upper bound on the boot-time token validation probe. Without this, a request
// that never settles keeps AuthContext.isLoading === true forever, and the app
// renders its "Loading..." gate instead of the login page.
//
// 30 seconds, not 8: the API's first request after a restart imports the
// model stack and warms the connection pools, and that took 27 seconds in
// practice. An 8-second budget aborted a probe that was about to succeed.
const AUTH_ME_TIMEOUT_MS = 30_000;

class AuthService {
  constructor() {
    this.baseURL = API_BASE_URL;
  }

  /**
   * Login user with email and password
   * @param {string} email - User email
   * @param {string} password - User password
   * @returns {Promise<Object>} Login response with token and user data
   */
  async login(email, password) {
    try {
      const hostname = typeof window !== 'undefined' ? window.location.hostname : '';
      const hostParts = hostname.split('.');
      const isIpAddress = /^\d{1,3}(\.\d{1,3}){3}$/.test(hostname);
      const subdomain = hostname === 'localhost' || isIpAddress || hostParts.length < 3
        ? ''
        : hostParts[0];

      const response = await fetch(`${this.baseURL}/auth/login`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ email, password, subdomain }),
      });

      if (!response.ok) {
        let detail = '';
        try {
          const errorData = await response.json();
          const raw = errorData.detail ?? errorData.message ?? '';
          detail = typeof raw === 'string' ? raw : (raw?.message ?? raw?.msg ?? JSON.stringify(raw));
        } catch (_) {
          detail = '';
        }

        const detailLower = String(detail).toLowerCase();
        const isInactive = detailLower.includes('inactive');

        // Special case: inactive user coming from backend
        if (isInactive) {
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('alertNotification', {
              detail: {
                type: 'GENERIC_ERROR',
                data: {
                  message: 'Your account is inactive. Please contact your administrator to reactivate it.',
                  timestamp: new Date().toISOString(),
                },
              },
            }));
          }
          throw new Error('Your account is inactive. Please contact your administrator to reactivate it.');
        }

        // Provide more specific error messages
        if (response.status === 401) {
          // Invalid credentials
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('alertNotification', {
              detail: {
                type: 'GENERIC_ERROR',
                data: {
                  message: 'Email or password do not match. Please check your credentials and try again.',
                  timestamp: new Date().toISOString(),
                },
              },
            }));
          }
          throw new Error('Invalid email or password. Please check your credentials and try again.');
        } else if (response.status === 500) {
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('alertNotification', {
              detail: {
                type: 'GENERIC_ERROR',
                data: {
                  message: 'Server error. Please try again later.',
                  timestamp: new Date().toISOString(),
                },
              },
            }));
          }
          throw new Error('Server error. Please try again later.');
        } else {
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('alertNotification', {
              detail: {
                type: 'GENERIC_ERROR',
                data: {
                  message: detail || 'Login failed. Please try again.',
                  timestamp: new Date().toISOString(),
                },
              },
            }));
          }
          throw new Error(detail || 'Login failed. Please try again.');
        }
      }

      const data = await response.json();
      
      // Store token, user data and RBAC info in localStorage
      setToken(data.access_token);
      const userRoles = Array.isArray(data.user?.roles) ? data.user.roles : [];
      const topLevelRoles = Array.isArray(data.roles) ? data.roles : [];
      const roles = topLevelRoles.length ? topLevelRoles : userRoles;
      localStorage.setItem('roles', JSON.stringify(roles));
      localStorage.setItem('expires_in', String(data.expires_in ?? ''));

      // Persist sidebar permissions from login response.
      // Support both top-level `sidebar_permissions` and nested under `user`.
      const sidebarPermissions = Array.isArray(data.sidebar_permissions)
        ? data.sidebar_permissions
        : Array.isArray(data.user?.sidebar_permissions)
          ? data.user.sidebar_permissions
          : [];
      localStorage.setItem('sidebar_permissions', JSON.stringify(sidebarPermissions));
      
      // Keep a single "user" object for the UI that includes roles, sidebar permissions and can_give_feedback
      // Persist connections[] (incl. last_kb_run_id) from login when present at top-level or on user.
      const loginConnections = Array.isArray(data.connections)
        ? data.connections
        : Array.isArray(data.user?.connections)
          ? data.user.connections
          : undefined;
      localStorage.setItem(
        'user',
        JSON.stringify({
          ...(data.user || {}),
          ...(loginConnections ? { connections: loginConnections } : {}),
          roles,
          sidebar_permissions: sidebarPermissions,
          can_give_feedback: typeof data.can_give_feedback === 'boolean'
            ? data.can_give_feedback
            : typeof data.user?.can_give_feedback === 'boolean'
              ? data.user.can_give_feedback
              : undefined,
        })
      );
      
      // Clear any old Shopify sessionStorage keys from previous users
      try {
        const currentUserId = data.user.id || data.user.email || 'default';
        const currentSessionKey = `shopify_callback_processed_${currentUserId}`;
        
        // Clear all shopify_callback_processed keys that don't match current user
        Object.keys(sessionStorage).forEach(key => {
          if (key.startsWith('shopify_callback_processed') && key !== currentSessionKey) {
            sessionStorage.removeItem(key);
          }
        });
      } catch (e) {
        // Ignore sessionStorage errors
      }
      
      return data;
    } catch (error) {
      console.error('Login error:', error);
      throw error;
    }
  }

  /**
   * Get current user information
   * @returns {Promise<Object>} User information
   */
  async getCurrentUser() {
    try {
      const token = this.getToken();
      if (!token) {
        throw new Error('No authentication token found');
      }

      // Fail fast: a hung /auth/me (e.g. API mid-restart) must not leave the
      // app-level auth gate stuck on its loading spinner forever.
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), AUTH_ME_TIMEOUT_MS);

      let response;
      try {
        response = await fetch(`${this.baseURL}/auth/me`, {
          method: 'GET',
          headers: {
            'Authorization': `Bearer ${token}`,
            'Content-Type': 'application/json',
          },
          signal: controller.signal,
        });
      } finally {
        clearTimeout(timeoutId);
      }

      if (!response.ok) {
        const errorData = await response.json();
        const detail = errorData.detail || errorData.message || '';
        
        if (response.status === 401) {
          // Token expired or invalid
          this.logout();
          throw new Error('Session expired');
        }

        throw new Error('Failed to get user information');
      }

      const data = await response.json();

      // Preserve roles already persisted from login
      const persistedRoles = this.getRoles?.() || [];
      const currentRoles = Array.isArray(data.roles)
        ? data.roles
        : Array.isArray(data.user?.roles)
          ? data.user.roles
          : persistedRoles;

      // Sidebar permissions come from /auth/me (fallback to whatever is already stored).
      // Support both top-level `sidebar_permissions` and nested under `user`.
      const sidebarPermissionsFromApi = Array.isArray(data.sidebar_permissions)
        ? data.sidebar_permissions
        : Array.isArray(data.user?.sidebar_permissions)
          ? data.user.sidebar_permissions
          : [];
      let sidebarPermissions = sidebarPermissionsFromApi;
      if (!sidebarPermissionsFromApi.length) {
        try {
          const raw = localStorage.getItem('sidebar_permissions');
          const parsed = raw ? JSON.parse(raw) : [];
          if (Array.isArray(parsed)) {
            sidebarPermissions = parsed;
          }
        } catch (_) {
          sidebarPermissions = [];
        }
      }

      // Choose a "base user" object:
      // - If the API already nests under data.user, use that.
      // - Otherwise (like your /auth/me example), use the top-level data.
      const baseUser = data.user && typeof data.user === 'object' && Object.keys(data.user).length
        ? { ...data.user }
        : { ...data };

      // Persist normalized RBAC payload
      localStorage.setItem('roles', JSON.stringify(currentRoles));
      localStorage.setItem('sidebar_permissions', JSON.stringify(sidebarPermissions));
      // Persist connections[] with last_kb_run_id from /auth/me (top-level or nested).
      const meConnections = Array.isArray(data.connections)
        ? data.connections
        : Array.isArray(baseUser.connections)
          ? baseUser.connections
          : undefined;
      localStorage.setItem(
        'user',
        JSON.stringify({
          ...baseUser,
          ...(meConnections ? { connections: meConnections } : {}),
          roles: currentRoles,
          sidebar_permissions: sidebarPermissions,
          can_give_feedback: typeof data.can_give_feedback === 'boolean'
            ? data.can_give_feedback
            : typeof baseUser.can_give_feedback === 'boolean'
              ? baseUser.can_give_feedback
              : undefined,
        })
      );

      return {
        ...data,
        user: {
          ...baseUser,
          ...(meConnections ? { connections: meConnections } : {}),
          roles: currentRoles,
          sidebar_permissions: sidebarPermissions,
        },
        roles: currentRoles,
        sidebar_permissions: sidebarPermissions,
      };
    } catch (error) {
      // A timeout is NOT an invalid session.
      //
      // The API takes a while to answer its first request after a restart
      // (the model imports and the connection pools warm up), and the
      // reader saw "Session validation timed out; clearing local session"
      // and land on the login page even though their token was perfectly
      // valid. The old code called `this.logout()` here, which destroyed a
      // working session because the server was merely slow.
      //
      // So the token is kept. The caller already set the user as
      // authenticated from the stored profile before probing, so the app
      // stays usable; the RBAC fields simply keep their stored values
      // until the next successful probe.
      if (error?.name === 'AbortError') {
        console.warn('Session validation timed out; keeping the local session.');
        const timeoutError = new Error('Session validation timed out');
        timeoutError.name = 'SessionValidationTimeout';
        timeoutError.isTimeout = true;
        throw timeoutError;
      }
      console.error('Get current user error:', error);
      throw error;
    }
  }

  /**
   * Logout user
   */
  logout() {
    // Clear authentication tokens
    removeToken();
    localStorage.removeItem('user');
    localStorage.removeItem('roles');
    localStorage.removeItem('expires_in');
    localStorage.removeItem('sidebar_permissions');
    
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
  }

  /**
   * Get stored authentication token
   * @returns {string|null} Authentication token
   */
  getToken() {
    return getToken();
  }

  /**
   * Get stored user data
   * @returns {Object|null} User data
   */
  getUser() {
    const userStr = localStorage.getItem('user');
    return userStr ? JSON.parse(userStr) : null;
  }

  /**
   * Get stored roles (RBAC)
   * @returns {string[]} Roles array
   */
  getRoles() {
    const rolesStr = localStorage.getItem('roles');
    if (!rolesStr) return [];
    try {
      const parsed = JSON.parse(rolesStr);
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  /**
   * Get stored sidebar permissions for sidebar RBAC
   * @returns {string[]} Sidebar permission keys array
   */
  getSidebarPermissions() {
    const permsStr = localStorage.getItem('sidebar_permissions');
    if (!permsStr) return [];
    try {
      const parsed = JSON.parse(permsStr);
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  /**
   * Check if user is authenticated
   * @returns {boolean} Authentication status
   */
  isAuthenticated() {
    const token = this.getToken();
    const user = this.getUser();
    return !!(token && user);
  }

  /**
   * Make authenticated API request
   * @param {string} url - API endpoint
   * @param {Object} options - Fetch options
   * @returns {Promise<Response>} Fetch response
   */
  async authenticatedRequest(url, options = {}) {
    const token = this.getToken();
    
    if (!token) {
      throw new Error('No authentication token found');
    }

    const headers = {
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
      ...options.headers,
    };

    const response = await fetch(url, {
      ...options,
      headers,
    });

    if (response.status === 401) {
      // Token expired or invalid
      this.logout();
      throw new Error('Session expired');
    }

    return response;
  }

  /**
   * Migrate users table (for setup)
   * @returns {Promise<Object>} Migration result
   */
  async migrateUsersTable() {
    try {
      const response = await fetch(`${this.baseURL}/auth/migrate-users-table`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
      });

      if (!response.ok) {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Migration failed');
      }

      return await response.json();
    } catch (error) {
      console.error('Migration error:', error);
      throw error;
    }
  }

  /**
   * Create sample users (for testing)
   * @returns {Promise<Object>} Creation result
   */
  async createSampleUsers() {
    try {
      const response = await fetch(`${this.baseURL}/auth/create-sample-users`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
      });

      if (!response.ok) {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Failed to create sample users');
      }

      return await response.json();
    } catch (error) {
      console.error('Create sample users error:', error);
      throw error;
    }
  }
}

// Create and export a singleton instance
const authService = new AuthService();
export default authService;
