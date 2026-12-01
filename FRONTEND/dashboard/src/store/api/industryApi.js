import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';
import { API_BASE_URL } from '../../config/api';
import { handleAuthError } from '../../utils/authErrorHandler';

// Custom base query with 401 error handling and FormData support
const baseQueryWithReauth = async (args, api, extraOptions) => {
  const body =
    args && typeof args === 'object' && 'body' in args
      ? args.body
      : undefined;
  const isFormDataBody = typeof FormData !== 'undefined' && body instanceof FormData;

  let result = await fetchBaseQuery({ 
    baseUrl: `${API_BASE_URL}/`,
    timeout: 60000,
    credentials: 'include',
    prepareHeaders: (headers, { getState }) => {
      // Don't set Content-Type for FormData - let the browser set it
      if (!isFormDataBody) {
        headers.set('Content-Type', 'application/json');
      } else {
        headers.delete('Content-Type');
      }
      headers.set('Accept', 'application/json');
      headers.set('Origin', window.location.origin);
      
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

export const industryApi = createApi({
  reducerPath: 'industryApi',
  baseQuery: baseQueryWithReauth,
  tagTypes: ['Industry', 'Industries'],
  endpoints: (builder) => ({
    // Get all industries/categories
    getIndustries: builder.query({
      query: () => ({
        url: 'personas/categories',
      }),
      providesTags: ['Industries'],
      keepUnusedDataFor: 60,
    }),

    // Get industry by ID
    getIndustryById: builder.query({
      query: (id) => `personas/categories/${id}`,
      providesTags: (result, error, id) => [{ type: 'Industry', id }],
    }),

    // Create new industry/category (JSON payload)
    createIndustry: builder.mutation({
      query: (formData) => ({
        url: 'personas/categories',
        method: 'POST',
        body: formData,
      }),
      invalidatesTags: ['Industries'],
    }),

    // Update industry/category (JSON payload)
    updateIndustry: builder.mutation({
      query: ({ id, formData }) => ({
        url: `personas/categories/${id}`,
        method: 'PATCH',
        body: formData,
      }),
      invalidatesTags: (result, error, { id }) => [
        { type: 'Industry', id },
        'Industries'
      ],
    }),

    // Delete industry/category
    deleteIndustry: builder.mutation({
      query: (id) => ({
        url: `personas/categories/${id}`,
        method: 'DELETE',
      }),
      invalidatesTags: ['Industries'],
    }),
  }),
});

export const {
  useGetIndustriesQuery,
  useGetIndustryByIdQuery,
  useCreateIndustryMutation,
  useUpdateIndustryMutation,
  useDeleteIndustryMutation,
} = industryApi;
