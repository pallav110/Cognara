import { createApi, fetchBaseQuery, retry } from '@reduxjs/toolkit/query/react';
import { API_BASE_URL } from '../../config/api';
import { handleAuthError } from '../../utils/authErrorHandler';
import { getToken } from '../../utils/tokenManager';
import { getTimezoneHeaders } from '../../utils/timezoneHeaders';

// Store abort controllers for active AI requests
const abortControllers = new Map();

// Maximum number of retries for failed requests (non-mutation)
const MAX_RETRIES = 2;

// Base query with auth headers and timezone context
const rawBaseQuery = fetchBaseQuery({
  baseUrl: `${API_BASE_URL}/`,
  timeout: 60000,
  credentials: 'include',
  prepareHeaders: (headers) => {
    headers.set('Content-Type', 'application/json');
    headers.set('Accept', 'application/json');

    const token = getToken();
    if (token) {
      headers.set('Authorization', `Bearer ${token}`);
    }

    // Attach timezone context so the backend can localise responses
    const tzHeaders = getTimezoneHeaders();
    Object.entries(tzHeaders).forEach(([key, value]) => {
      if (value) headers.set(key, value);
    });

    return headers;
  },
});

// Wrap with automatic retry for transient failures (5xx, network errors).
// Mutations are NOT retried to avoid duplicate side-effects.
const baseQueryWithRetry = retry(rawBaseQuery, {
  maxRetries: MAX_RETRIES,
  backoff: async (attempt) => {
    // Exponential backoff: 300ms, 900ms, 2700ms ...
    await new Promise((resolve) => setTimeout(resolve, 300 * Math.pow(3, attempt)));
  },
});

// Custom base query with 401 error handling
const baseQueryWithReauth = async (args, api, extraOptions) => {
  // Skip retry for mutations to avoid duplicate side-effects
  const isMutation = api.type === 'mutation';
  const queryFn = isMutation ? rawBaseQuery : baseQueryWithRetry;

  const result = await queryFn(args, api, extraOptions);

  // If we get a 401, the token has expired
  if (result.error && result.error.status === 401) {
    handleAuthError(result.error, true);
  }

  return result;
};



export const connectionsApi = createApi({
  reducerPath: 'connectionsApi',
  baseQuery: baseQueryWithReauth,
  // Re-fetch stale data when the browser tab regains focus or reconnects
  refetchOnFocus: true,
  refetchOnReconnect: true,
  tagTypes: [
    'Connection',
    'Tables',
    'ConnectionStatus',
    'ConnectionHealth',
    'MetaKB',
    'Charts',
    'ChatSessions',
    'ChatMessages',
    'TableInfo',
    'SemanticLayer',
    'Dashboard',
    'DashboardChatMessages',
    'DashboardVersions',
    'Report',
    'ReportChatMessages',
    'ReportVersions',
    'Alert',
    'AlertHistory',
    'TableContext',
    'TableRecommendations',
    'FileIngestion',
    'ConnectionGroup',
  ],
  endpoints: (builder) => ({
    // Get all accessible connections for the current user
    getConnections: builder.query({
      query: () => 'connections',
      providesTags: ['Connection'],
      // Cache for 1 minute to allow for frequent refreshes
      keepUnusedDataFor: 60,
    }),

    // Get connection by ID
    getConnectionById: builder.query({
      query: (id) => `connections/${id}`,
      providesTags: (result, error, id) => [{ type: 'Connection', id }],
    }),

    // Create new connection
    createConnection: builder.mutation({
      query: (connection) => ({
        url: 'connections',
        method: 'POST',
        body: connection,
      }),
      invalidatesTags: ['Connection'],
    }),

    // Update connection
    updateConnection: builder.mutation({
      query: ({ id, connection }) => ({
        url: `connections/${id}`,
        method: 'PUT',
        body: connection,
      }),
      invalidatesTags: (result, error, { id }) => [
        { type: 'Connection', id },
        'Connection'
      ],
    }),

    // Delete connection
    deleteConnection: builder.mutation({
      query: (id) => ({
        url: `connections/${id}`,
        method: 'DELETE',
      }),
      invalidatesTags: (result, error, id) => [
        'Connection',
        { type: 'MetaKB', id },
        { type: 'ConnectionHealth', id },
      ],
    }),

    // Get shared connections (non-owned accessible connections)
    getSharedConnections: builder.query({
      query: () => 'connections/shared',
      providesTags: ['Connection'],
      keepUnusedDataFor: 60,
    }),

    // Update connection sharing settings
    updateConnectionPermissions: builder.mutation({
      query: ({ id, ...permissions }) => ({
        url: `connections/${id}/permissions`,
        method: 'PUT',
        body: permissions,
      }),
      invalidatesTags: ['Connection'],
    }),

    // Test connection (unsaved credentials / create flow only — not durable health)
    testConnection: builder.mutation({
      query: (connection) => ({
        url: 'test-connection',
        method: 'POST',
        body: connection,
      }),
    }),

    // Durable source health (circuit breaker) — use for health UI only
    getConnectionHealth: builder.query({
      query: (connectionId) => `connections/${connectionId}/health`,
      providesTags: (result, error, connectionId) => [
        { type: 'ConnectionHealth', id: connectionId },
        {
          type: 'ConnectionHealth',
          id: result?.health_version != null
            ? `${connectionId}-v${result.health_version}`
            : `${connectionId}-unknown`,
        },
      ],
      keepUnusedDataFor: 60,
    }),

    // Probe saved connection; does not fan out chart refresh from the browser
    testConnectionHealth: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/test`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'ConnectionHealth', id: connectionId },
      ],
    }),

    // MetaKB structure / catalog sync (SQL + Mongo) — not KB embeddings
    getMetaKBStatus: builder.query({
      query: (connectionId) => `connections/${connectionId}/metakb/status`,
      providesTags: (result, error, connectionId) => [
        { type: 'MetaKB', id: connectionId },
      ],
      keepUnusedDataFor: 30,
    }),

    triggerMetaKBSync: builder.mutation({
      query: ({ connectionId, mode } = {}) => ({
        url: `connections/${connectionId}/metakb/sync`,
        method: 'POST',
        params: mode ? { mode } : undefined,
      }),
      invalidatesTags: (result, error, { connectionId }) => [
        { type: 'MetaKB', id: connectionId },
      ],
    }),

    pauseConnectionRefresh: builder.mutation({
      query: ({ connectionId, reason }) => ({
        url: `connections/${connectionId}/refresh/pause`,
        method: 'POST',
        body: reason ? { reason } : {},
      }),
      invalidatesTags: (result, error, { connectionId }) => [
        { type: 'ConnectionHealth', id: connectionId },
      ],
    }),

    resumeConnectionRefresh: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/refresh/resume`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'ConnectionHealth', id: connectionId },
      ],
    }),

    // Get tables for a connection
    getTables: builder.query({
      query: (connectionId) => `connections/${connectionId}/tables`,
      providesTags: (result, error, connectionId) => [
        { type: 'Tables', id: connectionId }
      ],
      // Cache for 5 minutes
      keepUnusedDataFor: 300,
    }),

    // Get table sample data
    getTableSample: builder.query({
      query: ({ connectionId, tableName, page = 1, limit = 15 }) => ({
        url: `connections/${connectionId}/tables/${tableName}/sample`,
        params: { page, limit },
      }),
      providesTags: (result, error, { connectionId, tableName }) => [
        { type: 'Connection', id: connectionId, table: tableName }
      ],
    }),

    // Check connection status (for status checking)
    checkConnectionStatus: builder.query({
      query: (connectionId) => `connections/${connectionId}/tables`,
      providesTags: (result, error, connectionId) => [
        { type: 'ConnectionStatus', id: connectionId }
      ],
      // Cache for 2 minutes
      keepUnusedDataFor: 120,
    }),

    // Get connection pool status
    getConnectionStatus: builder.query({
      query: (connectionId) => `connection-status/${connectionId}`,
      providesTags: (result, error, connectionId) => [
        { type: 'ConnectionStatus', id: connectionId }
      ],
      // Cache for 1 minute
      keepUnusedDataFor: 60,
    }),

    // Get all connection statuses at once
    getAllConnectionStatuses: builder.query({
      query: () => 'all-connection-statuses',
      providesTags: ['ConnectionStatus'],
      // Cache for 1 minute
      keepUnusedDataFor: 60,
    }),

    // Get all tables for all accessible connections (optimized)
    getAllTables: builder.query({
      query: () => 'connections',
      async transformResponse(connections) {
        // Fetch tables for all connections in parallel
        //
        // Document connections are skipped: the backend deliberately
        // rejects `GET /connections/{id}/tables` for them (they have no SQL
        // schema), and the rejection came back as a 400 in the console for
        // every document the user had. A document connection is never
        // queryable from the SQL console, so asking for its tables is a
        // request that can only fail.
        const sqlConnections = connections.filter(
          (connection) => String(connection?.type || '').toLowerCase() !== 'document',
        );
        const tablePromises = sqlConnections.map(async (connection) => {
          try {
            const token = getToken();
            const response = await fetch(`${API_BASE_URL}/connections/${connection.id}/tables`, {
              credentials: 'include',
              headers: {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                ...(token ? { Authorization: `Bearer ${token}` } : {}),
              },
            });
            if (response.ok) {
              const tablesData = await response.json();
              if (tablesData.success && tablesData.tables) {
                return tablesData.tables.map(table => ({
                  ...table,
                  connectionId: connection.id,
                  connectionName: connection.connectionName,
                  databaseType: connection.type,
                  database: connection.database
                }));
              }
            }
            return [];
          } catch (error) {
            console.error(`Error fetching tables for connection ${connection.id}:`, error);
            return [];
          }
        });

        const allTables = await Promise.all(tablePromises);
        return allTables.flat();
      },
      providesTags: ['Tables'],
      // Cache for 5 minutes
      keepUnusedDataFor: 300,
    }),

    // Establish connections on login
    establishConnections: builder.mutation({
      query: () => ({
        url: 'establish-connections',
        method: 'POST',
      }),
    }),

    // Close a specific connection
    closeConnection: builder.mutation({
      query: (connectionId) => ({
        url: `close-connection/${connectionId}`,
        method: 'DELETE',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'ConnectionStatus', id: connectionId },
        'ConnectionStatus'
      ],
    }),

    // Reconnect a specific connection
    reconnectConnection: builder.mutation({
      query: (connectionId) => ({
        url: `reconnect-connection/${connectionId}`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'ConnectionStatus', id: connectionId },
        'ConnectionStatus'
      ],
    }),

    // Get table info for a connection
    getTableInfo: builder.query({
      query: (connectionId) => `table-info/${connectionId}`,
      providesTags: (result, error, connectionId) => [
        { type: 'TableInfo', id: connectionId }
      ],
    }),

    // Update table description
    updateTableDescription: builder.mutation({
      query: ({ tableInfoId, description }) => ({
        url: `table-info/${tableInfoId}/description`,
        method: 'PUT',
        body: { description },
      }),
      invalidatesTags: (result, error, { tableInfoId }) => [
        { type: 'TableInfo', id: tableInfoId }
      ],
    }),

      // Get table context with metadata and recommendations
    getTableContext: builder.query({
      query: ({ connectionId, forceRefresh = false, page = null, pageSize = 20, search = '' }) => {
        const params = forceRefresh ? { force_refresh: 'true' } : {};
        if (page !== null && page !== undefined) {
          params.page = page;
          params.page_size = pageSize;
        }
        if (search) {
          params.search = search;
        }
        return {
          url: `connections/${connectionId}/table-context`,
          params,
        };
      },
      providesTags: (result, error, { connectionId }) => [
        { type: 'TableContext', id: connectionId }
      ],
      keepUnusedDataFor: 0,
      refetchOnMountOrArgChange: true,
    }),

    // Stream table context with progress events
    getTableContextStream: builder.query({
      query: ({ connectionId, forceRefresh = false }) => ({
        url: `connections/${connectionId}/table-context/stream`,
        params: forceRefresh ? { force_refresh: 'true' } : {},
      }),
      providesTags: (result, error, { connectionId }) => [
        { type: 'TableContext', id: connectionId }
      ],
    }),

    // Get table recommendations
    getTableRecommendations: builder.query({
      query: (arg) => {
        if (typeof arg === 'number') {
          return `connections/${arg}/table-recommendations`;
        }

        const {
          connectionId,
          search = '',
          page = null,
          pageSize = 20,
        } = arg || {};

        const params = {};
        if (search) {
          params.search = search;
        }
        if (page !== null && page !== undefined) {
          params.page = page;
          params.page_size = pageSize;
        }

        return {
          url: `connections/${connectionId}/table-recommendations`,
          params,
        };
      },
      providesTags: (result, error, arg) => {
        const connectionId = typeof arg === 'number' ? arg : arg?.connectionId;
        return [{ type: 'TableRecommendations', id: connectionId }];
      },
      keepUnusedDataFor: 300, // Cache for 5 minutes
    }),

    // Refresh table recommendations
    refreshTableRecommendations: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/table-recommendations/refresh`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'TableRecommendations', id: connectionId },
        { type: 'TableContext', id: connectionId }
      ],
    }),

    // Update table selection preferences
    updateTableSelection: builder.mutation({
      query: ({ connectionId, selectedTables }) => ({
        url: `connections/${connectionId}/table-recommendations/selection`,
        method: 'PUT',
        body: { selected_tables: selectedTables },
      }),
      invalidatesTags: (result, error, { connectionId }) => [
        { type: 'TableRecommendations', id: connectionId },
        { type: 'TableContext', id: connectionId }
      ],
    }),

    // Refresh schema metadata from live source
    refreshConnectionSchema: builder.mutation({
      query: ({ connectionId, search, page, pageSize }) => {
        const params = {};
        if (search) params.search = search;
        if (page != null) params.page = page;
        if (pageSize != null) params.page_size = pageSize;
        return {
          url: `connections/${connectionId}/schema/refresh`,
          method: 'POST',
          params,
        };
      },
      invalidatesTags: (result, error, { connectionId }) => [
        { type: 'TableContext', id: connectionId },
        { type: 'TableRecommendations', id: connectionId },
        { type: 'TableInfo', id: connectionId },
        { type: 'MetaKB', id: connectionId },
      ],
    }),

    // --- File-backed sources (excel / gsheet): parse & inspection ---
    triggerFileParse: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/files/parse`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'FileIngestion', id: connectionId },
        { type: 'TableContext', id: connectionId },
        { type: 'TableRecommendations', id: connectionId },
      ],
    }),

    refreshFileMetadata: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/files/refresh`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'FileIngestion', id: connectionId },
        { type: 'TableContext', id: connectionId },
        { type: 'TableRecommendations', id: connectionId },
      ],
    }),

    getFileParseStatus: builder.query({
      query: (connectionId) => `connections/${connectionId}/files/parse-status`,
      providesTags: (result, error, connectionId) => [
        { type: 'FileIngestion', id: connectionId },
      ],
      keepUnusedDataFor: 0,
    }),

    getFileSheets: builder.query({
      query: (connectionId) => `connections/${connectionId}/files/sheets`,
      providesTags: (result, error, connectionId) => [
        { type: 'FileIngestion', id: connectionId },
      ],
      keepUnusedDataFor: 0,
    }),

    getDetectedFileTables: builder.query({
      query: (connectionId) => `connections/${connectionId}/files/tables`,
      providesTags: (result, error, connectionId) => [
        { type: 'FileIngestion', id: connectionId },
      ],
      keepUnusedDataFor: 0,
    }),

    getFileWarnings: builder.query({
      query: (connectionId) => `connections/${connectionId}/files/warnings`,
      providesTags: (result, error, connectionId) => [
        { type: 'FileIngestion', id: connectionId },
      ],
      keepUnusedDataFor: 0,
    }),

    postFileQueryPreview: builder.mutation({
      query: ({ connectionId, sql }) => ({
        url: `connections/${connectionId}/files/query`,
        method: 'POST',
        body: { sql, query: sql },
      }),
    }),

    // Save chart
    saveChart: builder.mutation({
      query: (chartData) => ({
        url: 'charts',
        method: 'POST',
        body: chartData,
      }),
      invalidatesTags: ['Charts'],
    }),

    // Update chart
    updateChart: builder.mutation({
      query: ({ chartId, chartData }) => ({
        url: `charts/${chartId}`,
        method: 'PUT',
        body: chartData,
      }),
      invalidatesTags: ['Charts'],
    }),

    // Update chart title
    updateChartTitle: builder.mutation({
      query: ({ chartId, title }) => ({
        url: `charts/${chartId}/title`,
        method: 'PUT',
        body: { title },
      }),
      invalidatesTags: (result, error, { chartId }) => [
        { type: 'Charts', id: chartId },
        'Charts'
      ],
    }),

    // Get user charts
    getCharts: builder.query({
      query: () => 'charts',
      providesTags: ['Charts'],
      keepUnusedDataFor: 60, // Reduced cache time for faster updates
      refetchOnMountOrArgChange: 30, // Refetch if data is older than 30 seconds
    }),

    // Get chart by ID
    getChartById: builder.query({
      query: (chartId) => `charts/${chartId}`,
      providesTags: (result, error, chartId) => [{ type: 'Charts', id: chartId }],
    }),

    // Queue refresh for a single chart
    refreshChart: builder.mutation({
      query: (chartId) => ({
        url: `charts/${chartId}/refresh`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, chartId) => [
        { type: 'Charts', id: chartId },
        'Charts',
      ],
    }),

    // Set or clear auto-refresh schedule for a chart
    updateChartSchedule: builder.mutation({
      query: ({ chartId, interval_minutes }) => ({
        url: `charts/${chartId}/schedule`,
        method: 'PUT',
        body: { interval_minutes },
      }),
      invalidatesTags: (result, error, { chartId }) => [
        { type: 'Charts', id: chartId },
        'Charts',
      ],
    }),

    // Set global/dashboard refresh schedule per connection
    updateConnectionSchedule: builder.mutation({
      query: ({ connectionId, frequency }) => ({
        url: `connections/${connectionId}/schedule`,
        method: 'PUT',
        body: { frequency }
      }),
      invalidatesTags: (result, error, { connectionId }) => [
        { type: 'Connection', id: connectionId },
        'Connection'
      ],
    }),

    // Delete chart
    deleteChart: builder.mutation({
      query: (chartId) => ({
        url: `charts/${chartId}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['Charts'],
    }),

    // Chat Sessions
    getChatSessions: builder.query({
      query: () => 'chat-sessions',
      providesTags: ['ChatSessions'],
      keepUnusedDataFor: 60,
    }),

    createChatSession: builder.mutation({
      query: (sessionData) => ({
        url: 'chat-sessions',
        method: 'POST',
        body: sessionData,
      }),
      invalidatesTags: ['ChatSessions'],
    }),

    deleteChatSession: builder.mutation({
      query: (sessionId) => ({
        url: `chat-sessions/${sessionId}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['ChatSessions'],
    }),

    updateSessionName: builder.mutation({
      query: ({ sessionId, sessionName }) => ({
        url: `chat-sessions/${sessionId}`,
        method: 'PUT',
        body: { session_name: sessionName },
      }),
      invalidatesTags: ['ChatSessions'],
    }),

    // Chat Messages with pagination
    getSessionMessages: builder.query({
      query: ({ sessionId, page = 1, limit = 30 }) => ({
        url: `chat-sessions/${sessionId}/messages`,
        params: { page, limit }
      }),
      providesTags: (result, error, { sessionId }) => [
        { type: 'ChatMessages', id: sessionId }
      ],
      // Keep unused chat pages briefly so quick back/forward remains fast,
      // while preventing long-lived buildup when many sessions are visited.
      keepUnusedDataFor: 10,
    }),

    // Chat session search (sessions + message matches)
    searchChatSessions: builder.query({
      query: ({ query, limit = 20, message_limit = 3, page_size = 30 } = {}) => ({
        url: 'chat-sessions/search',
        params: { query, limit, message_limit, page_size },
      }),
      keepUnusedDataFor: 15,
    }),

    // Message context window around a focus message
    getChatMessageContext: builder.query({
      query: ({ sessionId, messageId, before = 15, after = 15, page_size = 30 }) => ({
        url: `chat-sessions/${sessionId}/messages/${messageId}/context`,
        params: { before, after, page_size },
      }),
      keepUnusedDataFor: 15,
    }),

    addMessage: builder.mutation({
      query: ({ sessionId, message }) => ({
        url: `chat-sessions/${sessionId}/messages`,
        method: 'POST',
        body: message,
      }),
      invalidatesTags: (result, error, { sessionId }) => [
        { type: 'ChatMessages', id: sessionId },
        'ChatSessions'
      ],
    }),

    // Build semantic layer for a connection
    buildSemanticLayer: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/semantic-layer/build`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, connectionId) => [
        { type: 'SemanticLayer', id: connectionId }
      ],
    }),

    // Get semantic layer status for a connection
    getSemanticLayerStatus: builder.query({
      query: (connectionId) => `connections/${connectionId}/semantic-layer`,
      providesTags: (result, error, connectionId) => [
        { type: 'SemanticLayer', id: connectionId }
      ],
      // Cache for 30 seconds to allow frequent polling
      keepUnusedDataFor: 30,
    }),

    // DBT specific endpoints
    // Run DBT models
    runDbtModels: builder.mutation({
      query: ({ connectionId, models, target }) => ({
        url: `connections/${connectionId}/dbt/run`,
        method: 'POST',
        body: { models, target },
      }),
      invalidatesTags: (result, error, { connectionId }) => [
        { type: 'Tables', id: connectionId },
        'Tables'
      ],
    }),

    // Get DBT models
    getDbtModels: builder.query({
      query: (connectionId) => `connections/${connectionId}/dbt/models`,
      providesTags: (result, error, connectionId) => [
        { type: 'DbtModels', id: connectionId }
      ],
    }),

    // Test DBT connection
    testDbtConnection: builder.mutation({
      query: (connection) => ({
        url: 'test-dbt-connection',
        method: 'POST',
        body: connection,
      }),
    }),

    // Dashboard Management Endpoints
    // Get all dashboards — response is { pinned_dashboards: [], dashboards: [] }
    getDashboards: builder.query({
      query: () => 'dashboards',
      providesTags: ['Dashboard'],
      keepUnusedDataFor: 60,
      refetchOnMountOrArgChange: 30,
      refetchOnFocus: true,
      // Normalise to always return { pinned_dashboards, dashboards }
      // even if the backend still returns a flat array (backwards compat)
      transformResponse: (raw) => {
        if (Array.isArray(raw)) {
          return {
            pinned_dashboards: raw.filter((d) => d.is_pinned),
            dashboards: raw,
          };
        }
        return {
          pinned_dashboards: raw?.pinned_dashboards ?? [],
          dashboards: raw?.dashboards ?? [],
        };
      },
    }),

    // Toggle pin for a dashboard (POST /dashboards/{id}/pin)
    pinDashboard: builder.mutation({
      query: (id) => ({
        url: `dashboards/${id}/pin`,
        method: 'POST',
      }),
      async onQueryStarted(_id, { dispatch, queryFulfilled }) {
        try {
          const { data } = await queryFulfilled;
          const dashboardId = data?.dashboard_id;
          const isPinned = data?.is_pinned;

          if (dashboardId == null || typeof isPinned !== 'boolean') {
            return;
          }

          dispatch(
            connectionsApi.util.updateQueryData('getDashboards', undefined, (draft) => {
              const allOwned = Array.isArray(draft?.dashboards) ? draft.dashboards : [];

              allOwned.forEach((dashboard) => {
                if (dashboard.id === dashboardId) {
                  dashboard.is_pinned = isPinned;
                }
              });

              if (draft && Array.isArray(draft.pinned_dashboards)) {
                draft.pinned_dashboards = allOwned.filter((dashboard) => dashboard.is_pinned);
              }
            })
          );

          dispatch(
            connectionsApi.util.updateQueryData('getSharedDashboards', undefined, (draft) => {
              if (!Array.isArray(draft)) return;
              draft.forEach((dashboard) => {
                if (dashboard.id === dashboardId) {
                  dashboard.is_pinned = isPinned;
                }
              });
            })
          );
        } catch (error) {
          // Keep invalidation-based refresh as fallback if request fails.
          console.error('Pin dashboard cache update failed:', error);
        }
      },
      invalidatesTags: ['Dashboard'],
    }),

    // Get shared dashboards (non-owned accessible dashboards)
    getSharedDashboards: builder.query({
      query: () => 'dashboards/shared',
      providesTags: ['Dashboard'],
      keepUnusedDataFor: 60,
      refetchOnMountOrArgChange: 30,
      refetchOnFocus: true,
    }),

    // Get specific dashboard with full details (widgets, charts)
    getDashboardById: builder.query({
      query: (id) => `dashboards/${id}`,
      providesTags: (result, error, id) => [{ type: 'Dashboard', id }],
      keepUnusedDataFor: 60,
    }),

    // Create new dashboard
    createDashboard: builder.mutation({
      query: (dashboard) => ({
        url: 'dashboards',
        method: 'POST',
        body: dashboard,
      }),
      invalidatesTags: ['Dashboard'],
    }),

    // Save/update dashboard with widgets
    saveDashboard: builder.mutation({
      query: (dashboardData) => {
          return {
          url: 'dashboards/save',
          method: 'POST',
          body: dashboardData,
        };
      },
      invalidatesTags: ['Dashboard'],
    }),

    // Save to dashboard from chat (uses separate endpoint)
    saveToDashboardFromChat: builder.mutation({
      query: (dashboardData) => ({
        url: 'dashboards/save-to-dashboard',
        method: 'POST',
        body: dashboardData,
      }),
      invalidatesTags: ['Dashboard'],
    }),

    // Update dashboard properties
    updateDashboard: builder.mutation({
      query: ({ id, dashboard }) => ({
        url: `dashboards/${id}`,
        method: 'PUT',
        body: dashboard,
      }),
      invalidatesTags: (result, error, { id }) => [
        { type: 'Dashboard', id },
        'Dashboard'
      ],
    }),

    // Upload dashboard cover preview to S3 and get back a URL
    postDashboardCoverPreview: builder.mutation({
      query: (body) => ({
        url: 'dashboards/cover/preview',
        method: 'POST',
        body,
      }),
    }),

    // Persist the final cover URL on the dashboard row
    updateDashboardCover: builder.mutation({
      query: ({ dashboard_id, ...body }) => ({
        url: `dashboards/${dashboard_id}/cover`,
        method: 'PUT',
        body,
      }),
      invalidatesTags: (result, error, { dashboard_id }) => [
        { type: 'Dashboard', id: dashboard_id },
        'Dashboard',
      ],
    }),

    // Delete dashboard
    deleteDashboard: builder.mutation({
      query: (id) => ({
        url: `dashboards/${id}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['Dashboard'],
    }),

    // Queue refresh for an entire dashboard
    refreshDashboard: builder.mutation({
      query: (dashboardId) => ({
        url: `dashboards/${dashboardId}/refresh`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, dashboardId) => [
        { type: 'Dashboard', id: dashboardId },
        'Dashboard',
      ],
    }),

    // Get refresh settings for a dashboard and all its widgets
    getDashboardRefreshSettings: builder.query({
      query: (dashboardId) => `dashboards/${dashboardId}/refresh-settings`,
      providesTags: (result, error, dashboardId) => [
        { type: 'Dashboard', id: `${dashboardId}-refresh` },
      ],
    }),

    // Set or clear the dashboard-level refresh interval
    updateDashboardRefreshInterval: builder.mutation({
      query: ({ dashboardId, refresh_interval_minutes }) => ({
        url: `dashboards/${dashboardId}/refresh-interval`,
        method: 'PATCH',
        body: { refresh_interval_minutes },
      }),
      invalidatesTags: (result, error, { dashboardId }) => [
        { type: 'Dashboard', id: `${dashboardId}-refresh` },
      ],
    }),

    // Set or clear a per-widget refresh interval override
    updateWidgetRefreshInterval: builder.mutation({
      query: ({ dashboardId, widgetId, refresh_interval_minutes }) => ({
        url: `dashboards/${dashboardId}/widgets/${widgetId}/refresh-interval`,
        method: 'PATCH',
        body: { refresh_interval_minutes },
      }),
      invalidatesTags: (result, error, { dashboardId }) => [
        { type: 'Dashboard', id: `${dashboardId}-refresh` },
      ],
    }),

    // Delete widget from dashboard
    deleteWidget: builder.mutation({
      query: ({ dashboardId, widgetId }) => ({
        url: `dashboards/${dashboardId}/widgets/${widgetId}`,
        method: 'DELETE',
      }),
      invalidatesTags: (result, error, { dashboardId }) => [
        { type: 'Dashboard', id: dashboardId },
        'Dashboard'
      ],
    }),

    // Update widget title
    updateWidgetTitle: builder.mutation({
      query: ({ dashboardId, widgetId, title }) => ({
        url: `dashboards/${dashboardId}/widgets/${widgetId}/title`,
        method: 'PUT',
        body: { title },
      }),
      invalidatesTags: (result, error, { dashboardId }) => [
        { type: 'Dashboard', id: dashboardId },
        'Dashboard'
      ],
    }),

    // Dashboard AI Insights Endpoints
    // Get list of widgets eligible for AI insights
    getInsightsContext: builder.query({
      query: (dashboardId) => `dashboards/${dashboardId}/insights/context`,
      providesTags: (result, error, dashboardId) => [
        { type: 'Dashboard', id: dashboardId, insights: 'context' }
      ],
      keepUnusedDataFor: 300, // Cache for 5 minutes
    }),

    // Clear insights cache for a dashboard
    clearInsightsCache: builder.mutation({
      query: (dashboardId) => ({
        url: `dashboards/${dashboardId}/insights/cache`,
        method: 'DELETE',
      }),
      invalidatesTags: (result, error, dashboardId) => [
        { type: 'Dashboard', id: dashboardId, insights: 'cache' }
      ],
    }),

    // Analytics Endpoints - Add these missing endpoints
    // Get NPS analytics
    getNpsAnalytics: builder.query({
      query: (connectionId) => `analytics/nps?connection_id=${connectionId}`,
      providesTags: (result, error, connectionId) => [
        { type: 'Analytics', id: connectionId, metric: 'nps' }
      ],
    }),

    // Get CSAT analytics
    getCsatAnalytics: builder.query({
      query: (connectionId) => `analytics/csat?connection_id=${connectionId}`,
      providesTags: (result, error, connectionId) => [
        { type: 'Analytics', id: connectionId, metric: 'csat' }
      ],
    }),

    // Get all analytics metrics
    getAllAnalytics: builder.query({
      query: (connectionId) => `analytics/all-metrics?connection_id=${connectionId}`,
      providesTags: (result, error, connectionId) => [
        { type: 'Analytics', id: connectionId }
      ],
    }),

    // MongoDB AI Query Generation
    generateMongoDbQuery: builder.mutation({
      query: (request) => ({
        url: 'mongodb/generate-query',
        method: 'POST',
        body: request,
      }),
    }),

    // Test AI Agent
    testAiAgent: builder.mutation({
      query: (request) => ({
        url: 'test-ai-agent',
        method: 'POST',
        body: request,
      }),
    }),

    // Test Chart Prompt
    testChartPrompt: builder.mutation({
      query: () => ({
        url: 'test-chart-prompt',
        method: 'POST',
      }),
    }),

    // Debug endpoints - only available in development mode
    ...(import.meta.env.DEV ? {
      debugConnectionTables: builder.query({
        query: (connectionId) => `debug/connection-tables/${connectionId}`,
      }),

      debugConnectionPool: builder.query({
        query: () => 'debug/connection-pool',
      }),

      debugMongoDbTest: builder.query({
        query: (connectionId) => `debug/mongodb-test/${connectionId}`,
      }),

      debugMongoDbDocuments: builder.query({
        query: ({ connectionId, collectionName }) => `debug/mongodb/${connectionId}/${collectionName}`,
      }),
    } : {}),

    // Report endpoints
    createReport: builder.mutation({
      query: (reportData) => ({
        url: 'reports',
        method: 'POST',
        body: reportData,
      }),
      invalidatesTags: ['Report'],
    }),

    // Get all reports (lightweight list - no widgets/charts)
    getReports: builder.query({
      query: () => 'reports',
      providesTags: ['Report'],
      keepUnusedDataFor: 60,
      refetchOnMountOrArgChange: 30,
      transformResponse: (raw) => {
        // Handle both old flat array and new object shape
        if (Array.isArray(raw)) {
          return { pinned_reports: raw.filter(r => r.is_pinned), reports: raw };
        }
        return { pinned_reports: raw?.pinned_reports ?? [], reports: raw?.reports ?? [] };
      },
    }),

    // Toggle pin for a report (POST /reports/{id}/pin)
    pinReport: builder.mutation({
      query: (id) => ({
        url: `reports/${id}/pin`,
        method: 'POST',
      }),
      async onQueryStarted(_id, { dispatch, queryFulfilled }) {
        try {
          const { data } = await queryFulfilled;
          const reportId = data?.report_id;
          const isPinned = data?.is_pinned;

          if (reportId == null || typeof isPinned !== 'boolean') {
            return;
          }

          dispatch(
            connectionsApi.util.updateQueryData('getReports', undefined, (draft) => {
              const allReports = Array.isArray(draft?.reports) ? draft.reports : [];

              allReports.forEach((report) => {
                if (report.id === reportId) {
                  report.is_pinned = isPinned;
                }
              });

              if (draft && Array.isArray(draft.pinned_reports)) {
                draft.pinned_reports = allReports.filter((report) => report.is_pinned);
              }
            })
          );
        } catch (error) {
          console.error('Pin report cache update failed:', error);
        }
      },
      invalidatesTags: ['Report'],
    }),

    // Get specific report with full details (widgets, charts)
    getReportById: builder.query({
      query: (arg) => {
        const { id, page = 1, limit = 30 } = typeof arg === 'object'
          ? arg
          : { id: arg, page: 1, limit: 30 };

        return {
          url: `reports/${id}`,
          params: { page, limit }
        };
      },
      providesTags: (result, error, arg) => {
        const id = typeof arg === 'object' ? arg?.id : arg;
        return [{ type: 'Report', id }];
      },
      keepUnusedDataFor: 60,
    }),

    // Queue refresh for an entire report
    refreshReport: builder.mutation({
      query: (reportId) => ({
        url: `reports/${reportId}/refresh`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, reportId) => [
        { type: 'Report', id: reportId },
        'Report',
      ],
    }),

    deleteReport: builder.mutation({
      query: (id) => ({
        url: `reports/${id}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['Report'],
    }),

    // Report AI Assistant endpoint
    reportAIAssist: builder.mutation({
      query: ({ reportId, prompt }) => ({
        url: `reports/${reportId}/assist`,
        method: 'POST',
        body: { prompt },
      }),
      invalidatesTags: (result, error, { reportId }) => [
        'Report',
        { type: 'Report', id: reportId },
        { type: 'ReportChatMessages', id: reportId },
        { type: 'ReportVersions', id: reportId }
      ],
    }),

    // Get Report Chat Messages with pagination
    getReportChatMessages: builder.query({
      query: ({ reportId, page = 1, limit = 30 }) => ({
        url: `reports/${reportId}/chat-messages`,
        params: { page, limit }
      }),
      providesTags: (result, error, { reportId }) => [
        { type: 'ReportChatMessages', id: reportId }
      ],
    }),

    // Get Report Versions
    getReportVersions: builder.query({
      query: (reportId) => `reports/${reportId}/versions`,
      providesTags: (result, error, reportId) => [
        { type: 'ReportVersions', id: reportId }
      ],
    }),

    // Revert Report to Version
    revertReportToVersion: builder.mutation({
      query: (versionId) => ({
        url: `reports/revert/${versionId}`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, versionId) => [
        'Report',
        'ReportVersions'
      ],
    }),

    // Update Report Configuration (Column Order)
    updateReportConfig: builder.mutation({
      query: ({ reportId, columnOrder }) => ({
        url: `reports/${reportId}/config`,
        method: 'PUT',
        body: { column_order: columnOrder },
      }),
      invalidatesTags: (result, error, { reportId }) => [
        { type: 'Report', id: reportId },
        'Report'
      ],
    }),

    // Update Report (name and description)
    updateReport: builder.mutation({
      query: ({ reportId, name, description }) => ({
        url: `reports/${reportId}`,
        method: 'PUT',
        body: { name, description },
      }),
      invalidatesTags: (result, error, { reportId }) => [
        { type: 'Report', id: reportId },
        'Report'
      ],
    }),

    // Conversational AI Query endpoint (enhanced)
    conversationalQuery: builder.mutation({
      query: ({ connectionId, question, sessionId }) => ({
        url: `connections/${connectionId}/query`,
        method: 'POST',
        body: { 
          question,
          ...(sessionId && { session_id: String(sessionId) })
        },
      }),
      invalidatesTags: (result, error, { connectionId }) => [
        { type: 'ChatSessions', id: connectionId },
        'ChatSessions'
      ],
    }),

    // Chart editing query endpoint (does not create chat sessions)
    chartEditQuery: builder.mutation({
      query: ({ connectionId, question }) => ({
        url: `connections/${connectionId}/chart-edit-query`,
        method: 'POST',
        body: { 
          question,
          create_session: false // Explicitly prevent session creation
        },
      }),
      // Don't invalidate chat sessions since we're not creating any
    }),

    // Chart AI Assistant endpoint (new conversational chart editing)
    chartAIAssist: builder.mutation({
      query: ({ chartId, prompt, dashboardId }) => ({
        url: `charts/${chartId}/assist`,
        method: 'POST',
        body: { prompt },
        params: dashboardId ? { dashboard_id: dashboardId } : {},
      }),
      invalidatesTags: (result, error, { chartId, dashboardId }) => {
        const tags = [
          { type: 'Charts', id: chartId },
        ];
        if (dashboardId) {
          tags.push(
            { type: 'Dashboard', id: dashboardId },
            { type: 'DashboardChatMessages', id: dashboardId }
          );
        }
        return tags;
      },
    }),

    // Dashboard AI Assistant endpoint
    dashboardAIAssist: builder.mutation({
      query: ({ dashboardId, prompt }) => {
        // Create abort controller for this request
        const controller = new AbortController();
        abortControllers.set(dashboardId, controller);
        
        return {
          url: `dashboards/${dashboardId}/assist`,
          method: 'POST',
          body: { prompt },
          signal: controller.signal, // Pass abort signal
        };
      },
      invalidatesTags: (result, error, { dashboardId }) => [
        { type: 'Dashboard', id: dashboardId },
        { type: 'DashboardChatMessages', id: dashboardId },
        { type: 'DashboardVersions', id: dashboardId }
      ],
      // Clean up controller after request completes
      onQueryStarted: async ({ dashboardId }, { queryFulfilled }) => {
        try {
          await queryFulfilled;
        } catch (error) {
          // Request was cancelled or failed
          console.log('AI request cancelled or failed:', error);
        } finally {
          abortControllers.delete(dashboardId);
        }
      },
    }),

    // Cancel Dashboard AI Assistant request
    cancelDashboardAIAssist: builder.mutation({
      queryFn: ({ dashboardId }) => {
        const controller = abortControllers.get(dashboardId);
        if (controller) {
          controller.abort();
          abortControllers.delete(dashboardId);
          return { data: { cancelled: true } };
        }
        return { data: { cancelled: false, message: 'No active request found' } };
      },
    }),

    // Get dashboard chat messages with pagination
    getDashboardChatMessages: builder.query({
      query: ({ dashboardId, page = 1, limit = 30 }) => ({
        url: `dashboards/${dashboardId}/chat-messages`,
        params: { page, limit }
      }),
      providesTags: (result, error, { dashboardId }) => [
        { type: 'DashboardChatMessages', id: dashboardId }
      ],
      keepUnusedDataFor: 60, // Reduced cache time to 1 minute for more frequent updates
      // Add better error handling and retry logic
      async onQueryStarted(arg, { dispatch, queryFulfilled }) {
        try {
          await queryFulfilled;
        } catch (error) {
          console.error('Dashboard chat messages query failed:', error);
        }
      },
    }),

    // Generate all default dashboards for connection
    generateAllDefaultDashboards: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/generate-all-default-dashboards`,
        method: 'POST',
      }),
      invalidatesTags: ['Dashboard'],
    }),

    // Generate all default reports for connection
    generateAllDefaultReports: builder.mutation({
      query: (connectionId) => ({
        url: `connections/${connectionId}/generate-all-default-reports`,
        method: 'POST',
      }),
      invalidatesTags: ['Report'],
    }),

    // Dashboard Versioning Endpoints
    getDashboardVersions: builder.query({
      query: (dashboardId) => `dashboards/${dashboardId}/versions`,
      providesTags: (result, error, dashboardId) => [
        { type: 'DashboardVersions', id: dashboardId }
      ],
    }),

    getDetailedDashboardVersions: builder.query({
      query: (dashboardId) => `dashboards/${dashboardId}/versions/detailed`,
      providesTags: (result, error, dashboardId) => [
        { type: 'DashboardVersions', id: dashboardId }
      ],
    }),

    revertDashboardToVersion: builder.mutation({
      query: (versionId) => ({
        url: `dashboards/revert/${versionId}`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, versionId) => [
        'Dashboard',
        'DashboardVersions'
      ],
    }),

    undoDashboardModification: builder.mutation({
      query: (dashboardId) => ({
        url: `dashboards/${dashboardId}/undo`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, dashboardId) => [
        'Dashboard',
        { type: 'DashboardVersions', id: dashboardId }
      ],
    }),

    canUndoDashboardModification: builder.query({
      query: (dashboardId) => `dashboards/${dashboardId}/can-undo`,
      providesTags: (result, error, dashboardId) => [
        { type: 'DashboardVersions', id: dashboardId }
      ],
    }),

    getDashboardVersionStats: builder.query({
      query: (dashboardId) => `dashboards/${dashboardId}/versions/stats`,
      providesTags: (result, error, dashboardId) => [
        { type: 'DashboardVersions', id: dashboardId }
      ],
    }),

    cleanupDashboardVersions: builder.mutation({
      query: ({ dashboardId, keepVersions = 10 }) => ({
        url: `dashboards/${dashboardId}/versions/cleanup`,
        method: 'POST',
        params: { keep_versions: keepVersions },
      }),
      invalidatesTags: (result, error, { dashboardId }) => [
        { type: 'DashboardVersions', id: dashboardId }
      ],
    }),

    // Shopify + Airbyte endpoints
    getShopifyIngestions: builder.query({
      query: () => 'shopify/ingestions',
      keepUnusedDataFor: 5,
    }),

    getShopifyInstallations: builder.query({
      query: () => 'shopify/installations',
      keepUnusedDataFor: 5,
    }),

    submitShopifyDetails: builder.mutation({
      query: (payload) => ({
        url: 'shopify-details-stream',
        method: 'POST',
        body: payload,
      }),
    }),

    // New: Provision Shopify -> Airbyte -> Postgres and trigger first sync
    provisionShopifyAirbyte: builder.mutation({
      query: ({ shop_domain, access_token, start_date }) => ({
        url: 'integrations/shopify/airbyte/provision',
        method: 'POST',
        body: { shop_domain, access_token, start_date },
      }),
    }),

    // Legacy: Trigger manual re-sync on an existing Airbyte connection (old path)
    triggerAirbyteResync: builder.mutation({
      query: (connectionId) => ({
        url: `integrations/airbyte/connections/${connectionId}/sync`,
        method: 'POST',
      }),
    }),

    // New canonical endpoints per backend spec
    triggerAirbyteSync: builder.mutation({
      query: (connectionId) => ({
        url: `airbyte/sync/${connectionId}`,
        method: 'POST',
      }),
    }),
    getAirbyteJobStatus: builder.query({
      query: (jobId) => `airbyte/sync/${jobId}/status`,
      // short cache to allow polling
      keepUnusedDataFor: 5,
    }),
    getAirbyteSyncLatestStatus: builder.query({
      query: (connectionId) => `airbyte/sync/${connectionId}/latest-status`,
      // short cache to allow polling
      keepUnusedDataFor: 5,
    }),

    // Alert endpoints
    // Get all alerts for current user, optional chart filter (matches backend spec: GET /alerts?chart_id=123)
    getAlerts: builder.query({
      query: (chartId) => ({
        url: 'alerts',
        // Use chart_id per backend spec; keep backward compatibility if caller still passes widget_id as chartId
        params: chartId ? { chart_id: chartId } : {},
      }),
      providesTags: ['Alert'],
      keepUnusedDataFor: 30,
    }),

    // Get alerts for a specific chart (matches backend spec: GET /charts/{id}/alerts)
    getChartAlerts: builder.query({
      query: (chartId) => `charts/${chartId}/alerts`,
      providesTags: (result, error, chartId) => [
        { type: 'Alert', id: `CHART-${chartId}` },
        'Alert',
      ],
      keepUnusedDataFor: 30,
    }),

    createAlert: builder.mutation({
      query: (alertData) => ({
        url: 'alerts',
        method: 'POST',
        body: alertData,
      }),
      invalidatesTags: ['Alert'],
    }),

    updateAlert: builder.mutation({
      query: ({ id, ...alertData }) => ({
        url: `alerts/${id}`,
        method: 'PUT',
        body: alertData,
      }),
      invalidatesTags: (result, error, { id }) => [
        { type: 'Alert', id },
        'Alert',
      ],
    }),

    deleteAlert: builder.mutation({
      query: (id) => ({
        url: `alerts/${id}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['Alert'],
    }),

    getAlertHistory: builder.query({
      query: (alertId) => `alerts/${alertId}/history`,
      providesTags: (result, error, alertId) => [
        { type: 'AlertHistory', id: alertId },
      ],
    }),
    // Feedback endpoints
    // Send feedback for a connection
    sendFeedback: builder.mutation({
      query: ({connectionId, ...feedback}) => ({
        url: `connections/${connectionId}/feedback`,
        method: 'POST',
        body: feedback,
      }),
    }),
    // Resolve 409 conflict draft (keep_existing | use_new | replace_with_text | cancel)
    resolveFeedbackConflict: builder.mutation({
      query: ({ connectionId, draftId, existing_feedback_id, ...body }) => ({
        url: `connections/${Number(connectionId)}/feedback/${Number(draftId)}/resolve-conflict`,
        method: 'POST',
        body: {
          ...body,
          ...(existing_feedback_id != null
            ? { existing_feedback_id: Number(existing_feedback_id) }
            : {}),
        },
      }),
    }),
    // Get feedback for a connection
    listFeedback: builder.query({
      query: ({connectionId, limit=20, offset=null}) => ({
        url: `connections/${connectionId}/feedback`,
        params: { limit, ...(offset!==null ? { offset } : {} ) },
      }),
    }),
    // update feedback for a connection
    updateFeedback: builder.mutation({
      query: ({ pointId, ...updates }) => ({
        url: `feedback/${pointId}`,
        method: 'PATCH',
        body: updates, // e.g. { is_active, rule_text }
      }),
    }),
    // delete feedback for a connection

    // ── Connection Groups ──────────────────────────────────────────────
    getConnectionGroups: builder.query({
      query: () => 'connection-groups',
      providesTags: ['ConnectionGroup'],
      keepUnusedDataFor: 30,
    }),

    getConnectionGroupById: builder.query({
      query: (id) => `connection-groups/${id}`,
      providesTags: (result, error, id) => [{ type: 'ConnectionGroup', id }],
    }),

    createConnectionGroup: builder.mutation({
      query: (body) => ({
        url: 'connection-groups',
        method: 'POST',
        body,
      }),
      invalidatesTags: ['ConnectionGroup'],
    }),

    deleteConnectionGroup: builder.mutation({
      query: (id) => ({
        url: `connection-groups/${id}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['ConnectionGroup'],
    }),

    addConnectionGroupMember: builder.mutation({
      query: ({ groupId, connection_id, role = 'secondary' }) => ({
        url: `connection-groups/${groupId}/members`,
        method: 'POST',
        body: { connection_id, role },
      }),
      invalidatesTags: (result, error, { groupId }) => [
        'ConnectionGroup',
        { type: 'ConnectionGroup', id: groupId },
      ],
    }),

    removeConnectionGroupMember: builder.mutation({
      query: ({ groupId, connectionId }) => ({
        url: `connection-groups/${groupId}/members/${connectionId}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['ConnectionGroup'],
    }),

    // Renaming a group had no route and no UI, so a group could not be
    // renamed once created.
    updateConnectionGroup: builder.mutation({
      query: ({ groupId, name }) => ({
        url: `connection-groups/${groupId}`,
        method: 'PATCH',
        body: { name },
      }),
      invalidatesTags: (result, error, { groupId }) => [
        'ConnectionGroup',
        { type: 'ConnectionGroup', id: groupId },
      ],
    }),

    evaluateConnectionGroup: builder.mutation({
      query: (groupId) => ({
        url: `connection-groups/${groupId}/evaluate`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, groupId) => [
        'ConnectionGroup',
        { type: 'ConnectionGroup', id: groupId },
      ],
    }),

    ensureConnectionGroupMetakb: builder.mutation({
      query: (groupId) => ({
        url: `connection-groups/${groupId}/ensure-metakb`,
        method: 'POST',
      }),
      invalidatesTags: (result, error, groupId) => [
        'ConnectionGroup',
        { type: 'ConnectionGroup', id: groupId },
      ],
    }),

    confirmConnectionGroupEdge: builder.mutation({
      query: ({ groupId, edge_id }) => ({
        url: `connection-groups/${groupId}/edges/confirm`,
        method: 'POST',
        body: { edge_id },
      }),
      invalidatesTags: ['ConnectionGroup'],
    }),

    rejectConnectionGroupEdge: builder.mutation({
      query: ({ groupId, edge_id }) => ({
        url: `connection-groups/${groupId}/edges/reject`,
        method: 'POST',
        body: { edge_id },
      }),
      invalidatesTags: ['ConnectionGroup'],
    }),

    manualConnectionGroupEdge: builder.mutation({
      query: ({ groupId, ...body }) => ({
        url: `connection-groups/${groupId}/edges/manual`,
        method: 'POST',
        body,
      }),
      invalidatesTags: ['ConnectionGroup'],
    }),
  }),
});


export const {
  useGetConnectionsQuery,
  useGetConnectionByIdQuery,
  useCreateConnectionMutation,
  useUpdateConnectionMutation,
  useDeleteConnectionMutation,
  useGetSharedConnectionsQuery,
  useUpdateConnectionPermissionsMutation,
  useTestConnectionMutation,
  useGetConnectionHealthQuery,
  useLazyGetConnectionHealthQuery,
  useTestConnectionHealthMutation,
  useGetMetaKBStatusQuery,
  useTriggerMetaKBSyncMutation,
  usePauseConnectionRefreshMutation,
  useResumeConnectionRefreshMutation,
  useGetTablesQuery,
  useGetAllTablesQuery,
  useGetTableSampleQuery,
  useCheckConnectionStatusQuery,
  useGetConnectionStatusQuery,
  useGetAllConnectionStatusesQuery,
  useEstablishConnectionsMutation,
  useCloseConnectionMutation,
  useReconnectConnectionMutation,
  useGetTableInfoQuery,
  useUpdateTableDescriptionMutation,
  useSaveChartMutation,
  useUpdateChartMutation,
  useUpdateChartTitleMutation,
  useGetChartsQuery,
  useGetChartByIdQuery,
  useLazyGetChartByIdQuery,
  useRefreshChartMutation,
  useUpdateChartScheduleMutation,
  useUpdateConnectionScheduleMutation,
  useDeleteChartMutation,
  
  // Chat History exports
  useGetChatSessionsQuery,
  useCreateChatSessionMutation,
  useDeleteChatSessionMutation,
  useUpdateSessionNameMutation,
  useGetSessionMessagesQuery,
  useSearchChatSessionsQuery,
  useLazySearchChatSessionsQuery,
  useGetChatMessageContextQuery,
  useLazyGetChatMessageContextQuery,
  useAddMessageMutation,
  
  // Semantic Layer exports
  useBuildSemanticLayerMutation,
  useGetSemanticLayerStatusQuery,
  
  // DBT exports
  useRunDbtModelsMutation,
  useGetDbtModelsQuery,
  useTestDbtConnectionMutation,
  
  // Dashboard exports
  useGetDashboardsQuery,
  useGetSharedDashboardsQuery,
  useGetDashboardByIdQuery,
  useCreateDashboardMutation,
  useSaveDashboardMutation,
  useSaveToDashboardFromChatMutation,
  useUpdateDashboardMutation,
  useDeleteDashboardMutation,
  usePinDashboardMutation,
  useRefreshDashboardMutation,
  useGetDashboardRefreshSettingsQuery,
  useLazyGetDashboardRefreshSettingsQuery,
  useUpdateDashboardRefreshIntervalMutation,
  useUpdateWidgetRefreshIntervalMutation,
  useDeleteWidgetMutation,
  useUpdateWidgetTitleMutation,
  useGetInsightsContextQuery,
  useClearInsightsCacheMutation,

  // Analytics exports
  useGetNpsAnalyticsQuery,
  useGetCsatAnalyticsQuery,
  useGetAllAnalyticsQuery,

  // MongoDB AI exports
  useGenerateMongoDbQueryMutation,
  useTestAiAgentMutation,
  useTestChartPromptMutation,

  // Debug exports - only available in development mode
  useDebugConnectionTablesQuery,
  useDebugConnectionPoolQuery,
  useDebugMongoDbTestQuery,
  useDebugMongoDbDocumentsQuery,

  // Report exports
  useCreateReportMutation,
  useGetReportsQuery,
  usePinReportMutation,
  useGetReportByIdQuery,
  useLazyGetReportByIdQuery,
  useDeleteReportMutation,
  useRefreshReportMutation,
  useReportAIAssistMutation,
  useGetReportChatMessagesQuery,
  useGetReportVersionsQuery,
  useRevertReportToVersionMutation,
  useUpdateReportConfigMutation,
  useUpdateReportMutation,
  useConversationalQueryMutation,
  useChartEditQueryMutation,
  useChartAIAssistMutation,

  // Dashboard AI Assistant exports
  useDashboardAIAssistMutation,
  useCancelDashboardAIAssistMutation,
  useGetDashboardChatMessagesQuery,

  // Dashboard Versioning exports
  useGetDashboardVersionsQuery,
  useGetDetailedDashboardVersionsQuery,
  useRevertDashboardToVersionMutation,
  useUndoDashboardModificationMutation,
  useCanUndoDashboardModificationQuery,
  useGetDashboardVersionStatsQuery,
  useCleanupDashboardVersionsMutation,
  
  // Default Dashboard Generation export
  useGenerateAllDefaultDashboardsMutation,
  
  // Default Report Generation export
  useGenerateAllDefaultReportsMutation,
  
  // Shopify exports
  useGetShopifyIngestionsQuery,
  useGetShopifyInstallationsQuery,
  useSubmitShopifyDetailsMutation,
  useProvisionShopifyAirbyteMutation,
  useTriggerAirbyteResyncMutation,
  useTriggerAirbyteSyncMutation,
  useGetAirbyteJobStatusQuery,
  useGetAirbyteSyncLatestStatusQuery,

  // Alert exports
  useGetAlertsQuery,
  useGetChartAlertsQuery,
  useCreateAlertMutation,
  useUpdateAlertMutation,
  useDeleteAlertMutation,
  useGetAlertHistoryQuery,

  // Feedback exports
  useSendFeedbackMutation,
  useResolveFeedbackConflictMutation,
  useListFeedbackQuery,
  useUpdateFeedbackMutation,

  // Table Recommendations exports
  useGetTableContextQuery,
  useGetTableContextStreamQuery,
  useGetTableRecommendationsQuery,
  useRefreshTableRecommendationsMutation,
  useUpdateTableSelectionMutation,

  // Schema refresh export
  useRefreshConnectionSchemaMutation,

  // Connection Groups
  useGetConnectionGroupsQuery,
  useGetConnectionGroupByIdQuery,
  useCreateConnectionGroupMutation,
  useDeleteConnectionGroupMutation,
  useAddConnectionGroupMemberMutation,
  useRemoveConnectionGroupMemberMutation,
  useUpdateConnectionGroupMutation,
  useEvaluateConnectionGroupMutation,
  useEnsureConnectionGroupMetakbMutation,
  useConfirmConnectionGroupEdgeMutation,
  useRejectConnectionGroupEdgeMutation,
  useManualConnectionGroupEdgeMutation,

  // Dashboard cover preview / upload
  usePostDashboardCoverPreviewMutation,
  useUpdateDashboardCoverMutation,

  // File ingestion (excel / gsheet)
  useTriggerFileParseMutation,
  useRefreshFileMetadataMutation,
  useGetFileParseStatusQuery,
  useGetFileSheetsQuery,
  useGetDetectedFileTablesQuery,
  useGetFileWarningsQuery,
  usePostFileQueryPreviewMutation,
} = connectionsApi; 
