import React, { useState } from 'react';

const STORAGE_KEY = 'cookie_consent';

const CookieBanner = () => {
  const [visible, setVisible] = useState(() => !localStorage.getItem(STORAGE_KEY));

  if (!visible) return null;

  const handleDecision = (decision) => {
    localStorage.setItem(STORAGE_KEY, decision);
    setVisible(false);
  };

  return (
    <div
      style={{
        position: 'fixed',
        bottom: '20px',
        right: '20px',
        zIndex: 9999,
        backgroundColor: 'var(--card-bg, #25262A)',
        border: '1px solid var(--border-color, #383838)',
        borderRadius: '8px',
        padding: '14px 16px',
        width: '280px',
        boxShadow: '0 4px 20px rgba(0,0,0,0.4)',
        display: 'flex',
        flexDirection: 'column',
        gap: '12px',
        fontSize: '12px',
        color: 'var(--secondary-text, #9ca3af)',
      }}
    >
      <span style={{ lineHeight: '1.5' }}>
        This website uses cookies to analyze our traffic and share that information with our analytics partners.
      </span>
      <div style={{ display: 'flex', gap: '8px' }}>
        <button
          onClick={() => handleDecision('accepted')}
          style={{
            flex: 1,
            padding: '6px 0',
            backgroundColor: 'var(--accent-purple, #8E51FF)',
            color: '#fff',
            border: 'none',
            borderRadius: '4px',
            cursor: 'pointer',
            fontWeight: 600,
            fontSize: '12px',
          }}
        >
          Accept
        </button>
        <button
          onClick={() => handleDecision('rejected')}
          style={{
            flex: 1,
            padding: '6px 0',
            backgroundColor: 'transparent',
            color: 'var(--secondary-text, #9ca3af)',
            border: '1px solid var(--border-color, #383838)',
            borderRadius: '4px',
            cursor: 'pointer',
            fontSize: '12px',
          }}
        >
          Reject
        </button>
      </div>
    </div>
  );
};

export default CookieBanner;
