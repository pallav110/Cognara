import { configureStore } from '@reduxjs/toolkit';
import { setupListeners } from '@reduxjs/toolkit/query';
import { connectionsApi } from './api/connectionsApi';
import { industryApi } from './api/industryApi';
import { subscriptionApi } from './api/subscriptionApi';
import { adminKnowledgeHealthApi } from './api/adminKnowledgeHealthApi';
import { adminLearningApi } from './api/adminLearningApi';
import { knowledgeExportApi } from './api/knowledgeExportApi';
import { onboardingApi } from './api/onboardingApi';

export const store = configureStore({
  reducer: {
    [connectionsApi.reducerPath]: connectionsApi.reducer,
    [industryApi.reducerPath]: industryApi.reducer,
    [subscriptionApi.reducerPath]: subscriptionApi.reducer,
    [adminKnowledgeHealthApi.reducerPath]: adminKnowledgeHealthApi.reducer,
    [adminLearningApi.reducerPath]: adminLearningApi.reducer,
    [knowledgeExportApi.reducerPath]: knowledgeExportApi.reducer,
    [onboardingApi.reducerPath]: onboardingApi.reducer,
  },
  middleware: (getDefaultMiddleware) =>
    getDefaultMiddleware().concat(
      connectionsApi.middleware,
      industryApi.middleware,
      subscriptionApi.middleware,
      adminKnowledgeHealthApi.middleware,
      adminLearningApi.middleware,
      knowledgeExportApi.middleware,
      onboardingApi.middleware
    ),
  devTools: process.env.NODE_ENV !== 'production' || window.__REDUX_DEVTOOLS_EXTENSION_COMPOSE__,
});

// Enable refetchOnFocus / refetchOnReconnect behaviours
setupListeners(store.dispatch);
