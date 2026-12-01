/**
 * Authentication Context
 * Provides authentication state and methods throughout the app
 */
import React, { createContext, useContext, useState, useEffect } from 'react';
import authService from '../services/authService';
import { SESSION_EXPIRED_EVENT, clearUserData } from '../utils/authErrorHandler';

const AuthContext = createContext();

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
};

export const AuthProvider = ({ children }) => {
  const [user, setUser] = useState(null);
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState(null);

  // Initialize authentication state on app load
  useEffect(() => {
    const initializeAuth = async () => {
      try {
        setIsLoading(true);
        
        // Check if user is already authenticated
        if (authService.isAuthenticated()) {
          const storedUser = authService.getUser();
          // storedUser may already contain roles and sidebar_permissions (preferred)
          // but keep a fallback to separately stored RBAC fields for safety
          const storedRoles = authService.getRoles?.() || [];
          const storedSidebarPerms = authService.getSidebarPermissions?.() || [];
          const mergedStoredUser = storedUser
            ? {
                ...storedUser,
                roles: Array.isArray(storedUser?.roles) ? storedUser.roles : storedRoles,
                sidebar_permissions: Array.isArray(storedUser?.sidebar_permissions)
                  ? storedUser.sidebar_permissions
                  : storedSidebarPerms,
              }
            : null;
          setUser(mergedStoredUser);
          setIsAuthenticated(true);
          
          // Verify token is still valid by fetching current user (also refresh RBAC fields)
          try {
            const currentUser = await authService.getCurrentUser();
            const persistedRoles = authService.getRoles?.() || [];
            const persistedSidebarPerms = authService.getSidebarPermissions?.() || [];
            const base = currentUser?.user || currentUser || {};
            // Preserve any profile fields (name, email, etc.) that /auth/me does not return
            const mergedUser = {
              ...(storedUser || {}),
              ...base,
              roles: Array.isArray(currentUser?.roles)
                ? currentUser.roles
                : Array.isArray(currentUser?.user?.roles)
                  ? currentUser.user.roles
                  : persistedRoles,
              sidebar_permissions: Array.isArray(currentUser?.sidebar_permissions)
                ? currentUser.sidebar_permissions
                : Array.isArray(currentUser?.user?.sidebar_permissions)
                  ? currentUser.user.sidebar_permissions
                  : persistedSidebarPerms,
              // Prefer fresh connections[] from /auth/me (carries last_kb_run_id)
              connections: Array.isArray(currentUser?.connections)
                ? currentUser.connections
                : Array.isArray(currentUser?.user?.connections)
                  ? currentUser.user.connections
                  : Array.isArray(base.connections)
                    ? base.connections
                    : storedUser?.connections,
            };
            setUser(mergedUser);
            try {
              localStorage.setItem('user', JSON.stringify(mergedUser));
            } catch { /* ignore */ }
          } catch (error) {
            // A timeout means the API was slow, not that the token is bad.
            // The user was already set as authenticated from the stored
            // profile above, so the session stays and the RBAC fields keep
            // their stored values until the next successful probe. Only a
            // real rejection (401, or a malformed response) ends the
            // session.
            if (error?.isTimeout || error?.name === 'SessionValidationTimeout') {
              console.warn('Token validation timed out; keeping the session.');
              return;
            }
            // Token is invalid, logout
            console.warn('Token validation failed:', error);
            logout();
          }
        }
      } catch (error) {
        console.error('Auth initialization error:', error);
        setError(error.message);
      } finally {
        setIsLoading(false);
      }
    };

    initializeAuth();
  }, []);

  /**
   * Login user
   * @param {string} email - User email
   * @param {string} password - User password
   */
  const login = async (email, password) => {
    try {
      setIsLoading(true);
      setError(null);

      const response = await authService.login(email, password);
      
      // Merge roles and sidebar permissions into the user object
      const topLevelRoles = Array.isArray(response?.roles) ? response.roles : [];
      const userRoles = Array.isArray(response?.user?.roles) ? response.user.roles : [];
      const roles = topLevelRoles.length ? topLevelRoles : userRoles;
      const sidebarPerms = Array.isArray(response?.sidebar_permissions)
        ? response.sidebar_permissions
        : Array.isArray(response?.user?.sidebar_permissions)
          ? response.user.sidebar_permissions
          : authService.getSidebarPermissions?.() || [];

      // connections[] (w/ last_kb_run_id) often top-level on /auth/login
      const loginConnections = Array.isArray(response?.connections)
        ? response.connections
        : Array.isArray(response?.user?.connections)
          ? response.user.connections
          : undefined;

      const loginUser = {
        ...(response.user || {}),
        ...(loginConnections ? { connections: loginConnections } : {}),
        roles,
        sidebar_permissions: sidebarPerms,
      };
      setUser(loginUser);
      try {
        localStorage.setItem('user', JSON.stringify(loginUser));
      } catch { /* ignore */ }
      setIsAuthenticated(true);
      
      return response;
    } catch (error) {
      setError(error.message);
      throw error;
    } finally {
      setIsLoading(false);
    }
  };

  /**
   * React to a session expiry raised anywhere in the app.
   *
   * The auth error handler clears the token, but this provider only read it
   * once on mount -- so `isAuthenticated` stayed true and the user was left
   * in an app whose every API call returned 401.
   */
  useEffect(() => {
    const onExpired = () => {
      console.warn('Session expired; logging out');
      setUser(null);
      setIsAuthenticated(false);
      setError(null);
    };
    window.addEventListener(SESSION_EXPIRED_EVENT, onExpired);
    return () => window.removeEventListener(SESSION_EXPIRED_EVENT, onExpired);
  }, []);

  /**
   * Logout user
   */
  const logout = () => {
    // Clear all authentication data
    authService.logout();
    
    // Use the centralized user data clearing function
    clearUserData();
    
    setUser(null);
    setIsAuthenticated(false);
    setError(null);
  };

  /**
   * Get current user information
   */
  const getCurrentUser = async () => {
    try {
      const currentUser = await authService.getCurrentUser();
      const persistedRoles = authService.getRoles?.() || [];
      const persistedSidebarPerms = authService.getSidebarPermissions?.() || [];
      const previousUser = authService.getUser?.() || user || {};

      const base = currentUser?.user || currentUser || {};
      const meConnections = Array.isArray(currentUser?.connections)
        ? currentUser.connections
        : Array.isArray(currentUser?.user?.connections)
          ? currentUser.user.connections
          : Array.isArray(base.connections)
            ? base.connections
            : previousUser?.connections;
      const mergedUser = {
        ...previousUser,
        ...base,
        roles: Array.isArray(currentUser?.roles)
          ? currentUser.roles
          : Array.isArray(currentUser?.user?.roles)
            ? currentUser.user.roles
            : persistedRoles,
        sidebar_permissions: Array.isArray(currentUser?.sidebar_permissions)
          ? currentUser.sidebar_permissions
          : Array.isArray(currentUser?.user?.sidebar_permissions)
            ? currentUser.user.sidebar_permissions
            : persistedSidebarPerms,
        ...(meConnections ? { connections: meConnections } : {}),
      };

      setUser(mergedUser);
      try {
        localStorage.setItem('user', JSON.stringify(mergedUser));
      } catch { /* ignore */ }
      return mergedUser;
    } catch (error) {
      console.error('Get current user error:', error);
      throw error;
    }
  };

  /**
   * Merge a partial user payload into auth state and persist it. Used after
   * endpoints that return a fresh UserResponse (e.g. avatar upload/reset) so
   * the rest of the app sees the new value without re-fetching /auth/me.
   */
  const setUserData = (partial) => {
    if (!partial || typeof partial !== 'object') return null;
    const stored = authService.getUser?.() || {};
    const base = partial.user && typeof partial.user === 'object' ? partial.user : partial;
    const merged = { ...stored, ...(user || {}), ...base };
    setUser(merged);
    try {
      localStorage.setItem('user', JSON.stringify(merged));
    } catch (e) {
      console.warn('Failed to persist user to localStorage:', e);
    }
    return merged;
  };

  /**
   * Make authenticated API request
   * @param {string} url - API endpoint
   * @param {Object} options - Fetch options
   */
  const authenticatedRequest = async (url, options = {}) => {
    try {
      return await authService.authenticatedRequest(url, options);
    } catch (error) {
      if (error.message === 'Session expired') {
        logout();
      }
      throw error;
    }
  };

  /**
   * Clear error message
   */
  const clearError = () => {
    setError(null);
  };

  const value = {
    user,
    isAuthenticated,
    isLoading,
    error,
    login,
    logout,
    getCurrentUser,
    setUserData,
    authenticatedRequest,
    clearError,
  };

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  );
};
