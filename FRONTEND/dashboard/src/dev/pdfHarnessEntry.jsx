import React from 'react';
import { createRoot } from 'react-dom/client';
import '../App.css';
import PdfHarness from './PdfHarness.jsx';

/**
 * DEV-ONLY entry point for the citation -> PDF -> highlight verification.
 * Reached at http://localhost:30036/__dev/pdf-harness.html while `npm run dev`
 * is running. Not referenced by the product entry (src/main.jsx), so it is
 * absent from the normal app and from `npm run build`'s index bundle.
 *
 * The PDF bytes are served from public/__devharness/goodfellow.pdf by a
 * Playwright route in scripts/verify-pdf-highlight.mjs; the component under
 * test uses its normal /connections/:id/document-content path.
 */
createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <PdfHarness />
  </React.StrictMode>,
);
