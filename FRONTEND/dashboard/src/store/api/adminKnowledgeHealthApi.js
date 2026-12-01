import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';
import { API_BASE_URL } from '../../config/api';
import { handleAuthError } from '../../utils/authErrorHandler';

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

export const adminKnowledgeHealthApi = createApi({
  reducerPath: 'adminKnowledgeHealthApi',
  baseQuery: baseQueryWithReauth,
  tagTypes: ['KHOverview', 'KHUsers', 'KHFeedback', 'KHFeedbackSummary'],
  endpoints: (builder) => ({

    // GET /admin/knowledge-health/overview
    getKnowledgeHealthOverview: builder.query({
      query: () => 'admin/knowledge-health/overview',
      providesTags: ['KHOverview'],
      keepUnusedDataFor: 30,
    }),

    // GET /admin/knowledge-health/users
    // params: { search, feedback_enabled, has_pending }
    getKnowledgeHealthUsers: builder.query({
      query: (params = {}) => {
        const q = new URLSearchParams();
        if (params.search)           q.set('search', params.search);
        if (params.feedback_enabled) q.set('feedback_enabled', 'true');
        if (params.has_pending)      q.set('has_pending', 'true');
        const qs = q.toString();
        return qs
          ? `admin/knowledge-health/users?${qs}`
          : 'admin/knowledge-health/users';
      },
      providesTags: ['KHUsers'],
      keepUnusedDataFor: 30,
    }),

    // GET /admin/knowledge-health/contributions (combined members + feedbacks)
    // params: { search, page, limit }
    getKnowledgeHealthContributions: builder.query({
      query: (params = {}) => {
        const q = new URLSearchParams();
        if (params.search) q.set('search', params.search);
        if (params.page)   q.set('page', String(params.page));
        if (params.limit)  q.set('limit', String(params.limit));
        const qs = q.toString();
        return qs
          ? `admin/knowledge-health/contributions?${qs}`
          : 'admin/knowledge-health/contributions';
      },
      providesTags: ['KHUsers'],
      keepUnusedDataFor: 30,
    }),

    // GET /admin/knowledge-health/feedback
    // params: { review_status, feedback_type, connection, member_id, search }
    getKnowledgeHealthFeedback: builder.query({
      query: (params = {}) => {
        const q = new URLSearchParams();
        if (params.review_status) q.set('review_status', params.review_status);
        if (params.feedback_type) q.set('feedback_type', params.feedback_type);
        if (params.connection)    q.set('connection', params.connection);
        if (params.member_id)     q.set('member_id', params.member_id);
        if (params.search)        q.set('search', params.search);
        const qs = q.toString();
        return qs
          ? `admin/knowledge-health/feedback?${qs}`
          : 'admin/knowledge-health/feedback';
      },
      providesTags: ['KHFeedback'],
      keepUnusedDataFor: 15,
    }),

    // GET /admin/knowledge-health/connections/{connection_id}/feedback-summary
    // params: { connection_id, company_code? }
    getFeedbackConnectionSummary: builder.query({
      query: ({ connection_id, company_code } = {}) => {
        const q = new URLSearchParams();
        const scoped = String(company_code || '').trim();
        if (scoped) q.set('company_code', scoped);
        const qs = q.toString();
        const base = `admin/knowledge-health/connections/${Number(connection_id)}/feedback-summary`;
        return qs ? `${base}?${qs}` : base;
      },
      providesTags: (result, error, arg) => [
        { type: 'KHFeedbackSummary', id: arg?.connection_id ?? 'unknown' },
      ],
      keepUnusedDataFor: 15,
    }),

    // POST /admin/knowledge-health/connections/{connection_id}/feedback-summary/rebuild
    rebuildFeedbackConnectionSummary: builder.mutation({
      query: ({ connection_id, company_code } = {}) => {
        const q = new URLSearchParams();
        const scoped = String(company_code || '').trim();
        if (scoped) q.set('company_code', scoped);
        const qs = q.toString();
        const base = `admin/knowledge-health/connections/${Number(connection_id)}/feedback-summary/rebuild`;
        return {
          url: qs ? `${base}?${qs}` : base,
          method: 'POST',
        };
      },
      invalidatesTags: (result, error, arg) => [
        { type: 'KHFeedbackSummary', id: arg?.connection_id ?? 'unknown' },
      ],
    }),

    // PATCH /admin/knowledge-health/feedback/{feedback_id}/review
    // body: { decision: 'accept'|'decline', rule_text?, review_notes?, selected_sql_index? }
    // selected_sql_index is required when accepting a not_satisfied row that has
    // regenerated candidates — the admin chooses which candidate becomes the
    // canonical correction in the per-company KB.
    reviewFeedback: builder.mutation({
      query: ({ feedback_id, ...body }) => ({
        url: `admin/knowledge-health/feedback/${feedback_id}/review`,
        method: 'PATCH',
        body,
      }),
      invalidatesTags: ['KHOverview', 'KHFeedback', 'KHFeedbackSummary'],
    }),

    // POST /admin/knowledge-health/feedback/{feedback_id}/regenerate
    // No body — server clears prior state and dispatches the regeneration job.
    // Allowed in any state (pending/accepted/declined/failed/skipped) with no cap.
    regenerateFeedback: builder.mutation({
      query: ({ feedback_id }) => ({
        url: `admin/knowledge-health/feedback/${feedback_id}/regenerate`,
        method: 'POST',
      }),
      invalidatesTags: ['KHOverview', 'KHFeedback', 'KHFeedbackSummary'],
    }),
  }),
});

export const {
  useGetKnowledgeHealthOverviewQuery,
  useGetKnowledgeHealthUsersQuery,
  useGetKnowledgeHealthContributionsQuery,
  useGetKnowledgeHealthFeedbackQuery,
  useGetFeedbackConnectionSummaryQuery,
  useRebuildFeedbackConnectionSummaryMutation,
  useReviewFeedbackMutation,
  useRegenerateFeedbackMutation,
} = adminKnowledgeHealthApi;
