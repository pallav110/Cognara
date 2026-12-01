/**
 * @deprecated This service duplicates functionality already available via RTK Query hooks
 * in connectionsApi.js. Prefer using the following RTK Query hooks instead:
 *
 * Report Versioning:
 *   useGetReportVersionsQuery, useRevertReportToVersionMutation
 *
 * Dashboard Versioning:
 *   useGetDashboardVersionsQuery, useGetDetailedDashboardVersionsQuery,
 *   useRevertDashboardToVersionMutation, useUndoDashboardModificationMutation,
 *   useCanUndoDashboardModificationQuery, useGetDashboardVersionStatsQuery,
 *   useCleanupDashboardVersionsMutation
 *
 * These hooks provide automatic caching, cache invalidation, and loading/error states
 * via RTK Query, whereas this service requires manual state management.
 */
import { API_BASE_URL } from '../config/api'; 
import { authenticatedFetchJson } from '../utils/authenticatedFetch';

const API_BASE = API_BASE_URL;

export const versioningApi = {
  // Get detailed versions for a report
  getDetailedVersions: async (reportId) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/${reportId}/versions/detailed`);
  },

  // Get current state of a report
  getCurrentState: async (reportId) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/${reportId}/current-state`);
  },

  // Check if undo is possible
  canUndo: async (reportId) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/${reportId}/can-undo`);
  },

  // Get version statistics
  getVersionStats: async (reportId) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/${reportId}/versions/stats`);
  },

  // Undo last modification
  undoLastModification: async (reportId) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/${reportId}/undo`, {
      method: 'POST',
    });
  },

  // Revert to a specific version
  revertToVersion: async (versionId) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/revert/${versionId}`, {
      method: 'POST',
    });
  },

  // Compare two versions
  compareVersions: async (reportId, version1Id, version2Id) => {
    return await authenticatedFetchJson(
      `${API_BASE}/reports/${reportId}/versions/compare?version1_id=${version1Id}&version2_id=${version2Id}`
    );
  },

  // Clean up old versions
  cleanupVersions: async (reportId, keepVersions = 10) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/${reportId}/versions/cleanup?keep_versions=${keepVersions}`, {
      method: 'POST',
    });
  },

  // Dashboard Versioning Methods
  // Get detailed versions for a dashboard
  getDetailedDashboardVersions: async (dashboardId) => {
    return await authenticatedFetchJson(`${API_BASE}/dashboards/${dashboardId}/versions/detailed`);
  },

  // Check if dashboard undo is possible
  canUndoDashboard: async (dashboardId) => {
    return await authenticatedFetchJson(`${API_BASE}/dashboards/${dashboardId}/can-undo`);
  },

  // Get dashboard version statistics
  getDashboardVersionStats: async (dashboardId) => {
    return await authenticatedFetchJson(`${API_BASE}/dashboards/${dashboardId}/versions/stats`);
  },

  // Undo last dashboard modification
  undoDashboardModification: async (dashboardId) => {
    return await authenticatedFetchJson(`${API_BASE}/dashboards/${dashboardId}/undo`, {
      method: 'POST',
    });
  },

  // Revert dashboard to a specific version
  revertDashboardToVersion: async (versionId) => {
    return await authenticatedFetchJson(`${API_BASE}/dashboards/revert/${versionId}`, {
      method: 'POST',
    });
  },

  // Compare dashboard versions
  compareDashboardVersions: async (dashboardId, version1Id, version2Id) => {
    return await authenticatedFetchJson(
      `${API_BASE}/dashboards/${dashboardId}/versions/compare?version1_id=${version1Id}&version2_id=${version2Id}`
    );
  },

  // Clean up old dashboard versions
  cleanupDashboardVersions: async (dashboardId, keepVersions = 10) => {
    return await authenticatedFetchJson(`${API_BASE}/dashboards/${dashboardId}/versions/cleanup?keep_versions=${keepVersions}`, {
      method: 'POST',
    });
  },

  // Delete a specific report version
  deleteReportVersion: async (reportId, versionId) => {
    return await authenticatedFetchJson(`${API_BASE}/reports/${reportId}/versions/${versionId}`, {
      method: 'DELETE',
    });
  },

  // Delete a specific dashboard version
  deleteDashboardVersion: async (dashboardId, versionId) => {
    return await authenticatedFetchJson(`${API_BASE}/dashboards/${dashboardId}/versions/${versionId}`, {
      method: 'DELETE',
    });
  }
};  