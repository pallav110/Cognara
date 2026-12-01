import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';
import { API_BASE_URL } from '../../config/api';
import { handleAuthError } from '../../utils/authErrorHandler';

// Mirrors adminKnowledgeHealthApi (same auth/reauth wrapper) but targets the
// admin learning review queue under /admin/learning-intents.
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

export const adminLearningApi = createApi({
  reducerPath: 'adminLearningApi',
  baseQuery: baseQueryWithReauth,
  tagTypes: ['Learning'],
  endpoints: (builder) => ({

    // GET /admin/learning-intents
    // params: { company_code, status, learning_type, connection_id,
    //           user_id, search, page, limit }
    // Superadmins may pass company_code; company admins are auto-scoped.
    // Response: { items: LearningIntentItem[], total, page, pages }
    getLearningItems: builder.query({
      query: (params = {}) => {
        const q = new URLSearchParams();
        if (params.company_code)   q.set('company_code', params.company_code);
        if (params.status)         q.set('status', params.status);
        if (params.learning_type)  q.set('learning_type', params.learning_type);
        if (params.connection_id)  q.set('connection_id', String(params.connection_id));
        if (params.user_id)        q.set('user_id', String(params.user_id));
        if (params.search)         q.set('search', params.search);
        if (params.page)           q.set('page', String(params.page));
        if (params.limit)          q.set('limit', String(params.limit));
        const qs = q.toString();
        return qs
          ? `admin/learning-intents?${qs}`
          : 'admin/learning-intents';
      },
      providesTags: ['Learning'],
      keepUnusedDataFor: 15,
    }),

    // GET /admin/learning-intents/{learning_intent_id}
    getLearningItem: builder.query({
      query: ({ learning_intent_id, company_code }) => {
        const q = new URLSearchParams();
        if (company_code) q.set('company_code', company_code);
        const qs = q.toString();
        return qs
          ? `admin/learning-intents/${learning_intent_id}?${qs}`
          : `admin/learning-intents/${learning_intent_id}`;
      },
      providesTags: ['Learning'],
    }),

    // PATCH /admin/learning-intents/{learning_intent_id}/review
    // body: { decision: 'accept'|'reject', extracted_rule?, learning_type?, review_notes? }
    // accept requires a non-empty extracted_rule (400 otherwise).
    reviewLearning: builder.mutation({
      query: ({ learning_intent_id, company_code, ...body }) => {
        const q = new URLSearchParams();
        if (company_code) q.set('company_code', company_code);
        const qs = q.toString();
        return {
          url: qs
            ? `admin/learning-intents/${learning_intent_id}/review?${qs}`
            : `admin/learning-intents/${learning_intent_id}/review`,
          method: 'PATCH',
          body,
        };
      },
      invalidatesTags: ['Learning'],
    }),

    // DELETE /admin/learning-intents/{learning_intent_id}
    // Only status=approved rows can be removed (backend 400s otherwise).
    // On 500 the KB delete failed and the row was NOT changed — caller must
    // not assume removal succeeded and should offer a retry.
    removeLearning: builder.mutation({
      query: ({ learning_intent_id, company_code }) => {
        const q = new URLSearchParams();
        if (company_code) q.set('company_code', company_code);
        const qs = q.toString();
        return {
          url: qs
            ? `admin/learning-intents/${learning_intent_id}?${qs}`
            : `admin/learning-intents/${learning_intent_id}`,
          method: 'DELETE',
        };
      },
      invalidatesTags: ['Learning'],
    }),
  }),
});

export const {
  useGetLearningItemsQuery,
  useGetLearningItemQuery,
  useReviewLearningMutation,
  useRemoveLearningMutation,
} = adminLearningApi;
