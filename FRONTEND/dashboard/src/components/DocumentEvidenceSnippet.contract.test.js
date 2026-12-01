/**
 * Source-contract tests: DocumentEvidenceSnippet shows only the extracted
 * passage, never the full PDF page, and never triggers a second document fetch.
 *
 * Run: node --test src/components/DocumentEvidenceSnippet.contract.test.js
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const dir = dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(join(dir, name), 'utf8');

describe('DocumentEvidenceSnippet', () => {
  const src = read('DocumentEvidenceSnippet.jsx');

  it('does not fetch the document blob (no second pipeline download)', () => {
    assert.doesNotMatch(src, /fetchDocumentPdfBlob\(/);
    assert.doesNotMatch(src, /getCachedDocumentPdfBlob\(connectionId\).*(then|await)/);
  });

  it('renders only the extracted passage, not react-pdf <Document><Page>', () => {
    assert.doesNotMatch(src, /from ['"]react-pdf['"]/);
    assert.doesNotMatch(src, /<Document\b/);
    // lucide-react's Page icon is fine; react-pdf's <Page ... pageNumber= is not.
    assert.doesNotMatch(src, /<Page[^>]*pageNumber/);
  });

  it('uses formatRetrievalScore for honest score display', () => {
    assert.match(src, /formatRetrievalScore/);
  });

  it('supports expand/collapse for long passages (maxChars)', () => {
    assert.match(src, /maxChars/);
    assert.match(src, /Show more|Show less/);
  });

  it('shows page, heading, filename, and score in the header/body/footer', () => {
    assert.match(src, /formatPageLabel/);
    assert.match(src, /shortenFilename/);
    assert.match(src, /Retrieval /);
  });

  it('always renders the passage, never substituting a crop placeholder', () => {
    // The crop was never implemented, so a branch that swapped the passage
    // for a grey box labelled "Exact passage region" showed *no* evidence
    // while claiming a precision the UI did not deliver. The passage text
    // is now unconditional; the recorded region is a separate note.
    assert.doesNotMatch(src, /showImageCrop/);
    assert.doesNotMatch(src, /Exact passage region/);
    assert.doesNotMatch(src, /Passage crop/);
    // The passage body must not be behind a conditional.
    assert.match(src, /\{passage \? \(/);
    assert.match(src, /\{displayText\}/);
  });

  it('notes the recorded region instead of drawing one', () => {
    assert.match(src, /hasGeometry/);
    assert.match(src, /blobCached/);
    assert.match(src, /hasRegionGeometry/);
  });
});
