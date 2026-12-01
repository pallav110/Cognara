import React from 'react';
import { Provider } from 'react-redux';
import { store } from './store';
import { LanguageProvider } from './utils/i18n.jsx';
import { AIThinkingProvider } from './contexts/AIThinkingContext';
import { AuthProvider } from './contexts/AuthContext';
import { AlertProvider } from './contexts/AlertContext';
import AppRouter from './router/AppRouter';

// Main App Component - Now just returns the router
const App = () => {
  return <AppRouter />;
};

// Wrap the app with Redux Provider and LanguageProvider
const AppWithProviders = () => (
  <Provider store={store}>
    <LanguageProvider>
      <AuthProvider>
        <AlertProvider>
          <AIThinkingProvider>
            <App />
          </AIThinkingProvider>
        </AlertProvider>
      </AuthProvider>
    </LanguageProvider>
  </Provider>
);

export default AppWithProviders;