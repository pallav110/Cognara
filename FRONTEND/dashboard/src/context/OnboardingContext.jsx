import React, { createContext, useContext, useState } from 'react';

const OnboardingContext = createContext(null);

// Connection-setup modal state (used by NewConnectionPage / OnboardingModal
// to walk a user through context files -> persona -> KB training after they
// add a new connection). Unrelated to the org-level `has_onboarded` gate,
// which is handled directly in AppRouter via the backend flag.
export const OnboardingProvider = ({ children }) => {
  const [modalState, setModalState] = useState({ open: false, connectionId: null });

  const openOnboardingModal = (connectionId) =>
    setModalState({ open: true, connectionId: String(connectionId) });

  const closeOnboardingModal = () =>
    setModalState({ open: false, connectionId: null });

  const value = {
    ...modalState,
    openOnboardingModal,
    closeOnboardingModal,
  };

  return (
    <OnboardingContext.Provider value={value}>
      {children}
    </OnboardingContext.Provider>
  );
};

export const useOnboarding = () => {
  const ctx = useContext(OnboardingContext);
  if (!ctx) throw new Error('useOnboarding must be used inside OnboardingProvider');
  return ctx;
};
