import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';
import { API_BASE_URL } from '../../config/api';
import { handleAuthError } from '../../utils/authErrorHandler';

const baseQueryWithReauth = async (args, api, extraOptions) => {
  const result = await fetchBaseQuery({
    baseUrl: `${API_BASE_URL}/`,
    timeout: 60000,
    credentials: 'include',
    prepareHeaders: (headers) => {
      headers.set('Content-Type', 'application/json');
      headers.set('Accept', 'application/json');
      headers.set('Origin', window.location.origin);
      const token = localStorage.getItem('access_token');
      if (token) headers.set('Authorization', `Bearer ${token}`);
      return headers;
    },
  })(args, api, extraOptions);

  if (result.error && result.error.status === 401) handleAuthError(result.error, true);
  return result;
};

export const knowledgeExportApi = createApi({
  reducerPath: 'knowledgeExportApi',
  baseQuery: baseQueryWithReauth,
  tagTypes: ['ReadableExportStatus'],
  endpoints: (builder) => ({
    // GET /admin/knowledge/export-readable/status
    getReadableExportStatus: builder.query({
      query: () => 'admin/knowledge/export-readable/status',
      providesTags: ['ReadableExportStatus'],
      keepUnusedDataFor: 10,
    }),

    // POST /admin/knowledge/export-readable/rebuild
    rebuildReadableExport: builder.mutation({
      query: () => ({
        url: 'admin/knowledge/export-readable/rebuild',
        method: 'POST',
      }),
      invalidatesTags: ['ReadableExportStatus'],
    }),
  }),
});

export const {
  useGetReadableExportStatusQuery,
  useRebuildReadableExportMutation,
} = knowledgeExportApi;
