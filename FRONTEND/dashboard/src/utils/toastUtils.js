// Simple helper to fire a toast notification using the existing alertNotification system
export const showToast = (type, message) => {
  if (typeof window === 'undefined') return;

  window.dispatchEvent(
    new CustomEvent('alertNotification', {
      detail: {
        type,
        data: {
          message,
          timestamp: new Date().toISOString(),
        },
      },
    }),
  );
};

