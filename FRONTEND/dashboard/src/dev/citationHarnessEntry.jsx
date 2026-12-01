import React from 'react';
import { createRoot } from 'react-dom/client';
import '../App.css';
import CitationHarness from './CitationHarness.jsx';

/**
 * DEV-ONLY entry point for the Part B inline-citation verification.
 * Reached at http://localhost:30036/__dev/citation-harness.html while
 * `npm run dev` is running. Never imported by the product entry.
 */
createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <CitationHarness />
  </React.StrictMode>,
);
