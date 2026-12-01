/**
 * The UI's upload allow-list must match the backend's.
 *
 * The dashboard once offered `.pdf, .docx, .xlsx, .pptx, .md, .markdown,
 * .csv, .txt` while the backend's `DOCUMENT_UPLOAD_EXTENSIONS` accepted only
 * `.pdf`, `.docx` and `.xlsx`. A user who picked a "supported" PPTX or
 * Markdown file got a server-side rejection at upload.
 *
 * The backend now derives its allow-list from the one citable-extension
 * tuple, so this test reads *that* list and compares it with the
 * frontend's, and the two cannot drift apart again.
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  DOCUMENT_ACCEPT,
  DOCUMENT_ALLOWED_EXTENSIONS,
  validateDocumentFile,
} from './documentConnection.js';

const dir = dirname(fileURLToPath(import.meta.url));
const backendRoot = join(dir, '../../../../BACKEND/api/backend');

function backendAllowedExtensions() {
  const src = readFileSync(
    join(backendRoot, 'document_intelligence/file_types.py'),
    'utf8',
  );
  // The allow-list is DERIVED from the citable-extension tuple:
  //   DOCUMENT_UPLOAD_EXTENSIONS = frozenset(f".{ext}" for ext in DOCUMENT_CITATION_EXTENSIONS)
  // so the tuple is what has to be read. The old test looked for a literal
  // `frozenset({...})` set, which no longer exists -- and it failed with
  // "could not read the backend upload allow-list" rather than telling
  // anyone the lists had diverged.
  const m = src.match(
    /DOCUMENT_CITATION_EXTENSIONS:\s*tuple\[str,\s*\.\.\.\]\s*=\s*\(([^)]*)\)/s,
  );
  assert.ok(m, 'could not read DOCUMENT_CITATION_EXTENSIONS from the backend');
  const derived = src.includes('DOCUMENT_UPLOAD_EXTENSIONS');
  assert.ok(derived, 'the backend must derive its upload list from the citable list');
  return [...m[1].matchAll(/"([a-z0-9]+)"/gi)].map((x) => `.${x[1]}`).sort();
}

describe('document upload extensions', () => {
  it('the frontend offers exactly the backend extensions', () => {
    const backend = backendAllowedExtensions();
    assert.deepEqual(
      [...DOCUMENT_ALLOWED_EXTENSIONS].sort(),
      backend,
      'the UI and the server must accept the same document types',
    );
  });

  it('DOCUMENT_ACCEPT matches the allowed list', () => {
    // It is used as the HTML `accept` attribute, so the dots stay.
    assert.equal(DOCUMENT_ACCEPT, DOCUMENT_ALLOWED_EXTENSIONS.join(','));
  });

  it('every offered type passes the client-side validation', () => {
    for (const ext of DOCUMENT_ALLOWED_EXTENSIONS) {
      const result = validateDocumentFile({ name: `a${ext}`, size: 10 });
      assert.equal(result.ok, true, `${ext} is offered but rejected by the validator`);
    }
  });

  it('a type the backend does not accept is rejected before upload', () => {
    // These are NOT in DOCUMENT_CITATION_EXTENSIONS, so the server would
    // refuse them; the client must refuse them first.
    for (const ext of ['.exe', '.zip', '.png', '.mp4']) {
      const result = validateDocumentFile({ name: `a${ext}`, size: 10 });
      assert.equal(result.ok, false, `${ext} is not accepted by the server`);
    }
  });
});
