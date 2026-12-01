import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';
import { API_BASE_URL } from '../../config/api';
import { handleAuthError } from '../../utils/authErrorHandler';

// Custom base query with 401 error handling
const baseQueryWithReauth = async (args, api, extraOptions) => {
  let result = await fetchBaseQuery({ 
    baseUrl: `${API_BASE_URL}/`,
    timeout: 60000,
    credentials: 'include',
    prepareHeaders: (headers) => {
      headers.set('Content-Type', 'application/json');
      headers.set('Accept', 'application/json');
      
      const token = localStorage.getItem('access_token');
      if (token) {
        headers.set('Authorization', `Bearer ${token}`);
      }
      
      return headers;
    },
  })(args, api, extraOptions);

  // If we get a 401, the token has expired
  if (result.error && result.error.status === 401) {
    handleAuthError(result.error, true);
  }

  return result;
};

export const subscriptionApi = createApi({
  reducerPath: 'subscriptionApi',
  baseQuery: baseQueryWithReauth,
  tagTypes: ['Subscription', 'Subscriptions'],
  endpoints: (builder) => ({
    // Get all subscription tiers
    getSubscriptions: builder.query({
      query: () => 'superadmin/subscription-tiers',
      providesTags: ['Subscriptions'],
      keepUnusedDataFor: 60,
    }),

    // Create new subscription tier
    createSubscription: builder.mutation({
      query: (subscription) => ({
        url: 'superadmin/subscription-tiers',
        method: 'POST',
        body: subscription,
      }),
      invalidatesTags: ['Subscriptions'],
    }),

    // Update subscription tier
    updateSubscription: builder.mutation({
      query: ({ id, subscription }) => ({
        url: `superadmin/subscription-tiers/${id}`,
        method: 'PUT',
        body: subscription,
      }),
      invalidatesTags: (result, error, { id }) => [
        { type: 'Subscription', id },
        'Subscriptions'
      ],
    }),

    // Delete subscription tier
    deleteSubscription: builder.mutation({
      query: (id) => ({
        url: `superadmin/subscription-tiers/${id}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['Subscriptions'],
    }),
  }),
});

export const {
  useGetSubscriptionsQuery,
  useCreateSubscriptionMutation,
  useUpdateSubscriptionMutation,
  useDeleteSubscriptionMutation,
} = subscriptionApi;
