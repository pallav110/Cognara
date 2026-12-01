import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';
import { API_BASE_URL } from '../../config/api';
import { handleAuthError } from '../../utils/authErrorHandler';

// Mirrors adminLearningApi's auth/reauth wrapper, targets /admin/onboarding.
const baseQueryWithReauth = async (args, api, extraOptions) => {
  const body =
    args && typeof args === 'object' && 'body' in args ? args.body : undefined;
  const isFormDataBody = typeof FormData !== 'undefined' && body instanceof FormData;

  let result = await fetchBaseQuery({
    baseUrl: `${API_BASE_URL}/`,
    timeout: 60000,
    credentials: 'include',
    prepareHeaders: (headers) => {
      if (!isFormDataBody) headers.set('Content-Type', 'application/json');
      else headers.delete('Content-Type');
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

export const onboardingApi = createApi({
  reducerPath: 'onboardingApi',
  baseQuery: baseQueryWithReauth,
  tagTypes: ['OnboardingSources'],
  endpoints: (builder) => ({

    // POST /admin/onboarding/discover  body: { url }
    // Response field names have varied between backend revisions
    // (recommended_urls/other_urls vs recommended/other) - normalize both.
    discoverUrls: builder.mutation({
      query: (url) => ({
        url: 'admin/onboarding/discover',
        method: 'POST',
        body: { url },
      }),
      transformResponse: (response) => ({
        recommended_urls: response?.recommended_urls || response?.recommended || [],
        other_urls: response?.other_urls || response?.other || [],
      }),
    }),

    // POST /admin/onboarding/process  multipart/form-data
    // Response: { task_id, status }
    processIngestion: builder.mutation({
      query: ({ selectedUrls, files }) => {
        const form = new FormData();
        if (selectedUrls?.length) form.append('selected_urls', selectedUrls.join(','));
        (files || []).forEach((file) => form.append('files', file));
        return {
          url: 'admin/onboarding/process',
          method: 'POST',
          body: form,
        };
      },
    }),

    // GET /admin/onboarding/status/:task_id
    // Response: { status, percent, step, error, company_profile, glossary_preview }
    getIngestionStatus: builder.query({
      query: (taskId) => `admin/onboarding/status/${taskId}`,
      keepUnusedDataFor: 5,
    }),

    // GET /admin/onboarding/sources
    // Response: { sources: [{ source, source_type, doc_count }] }
    getSources: builder.query({
      query: () => 'admin/onboarding/sources',
      providesTags: ['OnboardingSources'],
    }),

    // DELETE /admin/onboarding/source  body: { source }
    deleteSource: builder.mutation({
      query: (source) => ({
        url: 'admin/onboarding/source',
        method: 'DELETE',
        body: { source },
      }),
      invalidatesTags: ['OnboardingSources'],
    }),

    // PUT /admin/onboarding/status  body: { has_onboarded }
    updateOnboardingStatus: builder.mutation({
      query: (has_onboarded) => ({
        url: 'admin/onboarding/status',
        method: 'PUT',
        body: { has_onboarded },
      }),
    }),
  }),
});

export const {
  useDiscoverUrlsMutation,
  useProcessIngestionMutation,
  useGetIngestionStatusQuery,
  useGetSourcesQuery,
  useDeleteSourceMutation,
  useUpdateOnboardingStatusMutation,
} = onboardingApi;
