/**
 * Source-contract tests: the figure pipeline reaches the chat bubble.
 *
 * The feature this guards is "show me the diagram" -> the diagram appears.
 * It broke in three separate places before, each of which is checked here:
 *   1. the backend never sent the figures,
 *   2. the client never copied them onto the message,
 *   3. the bubble never rendered them.
 *
 * Run: node --test src/components/DocumentFigures.contract.test.js
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const dir = dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(join(dir, name), 'utf8');
const chat = read('ChatInterface.jsx');
const figures = read('DocumentFigures.jsx');
const utils = read('../utils/documentFigures.js');

describe('DocumentFigures', () => {
  it('is rendered by the chat bubble', () => {
    assert.match(chat, /import DocumentFigures from '\.\/DocumentFigures'/);
    assert.match(chat, /<DocumentFigures\b/);
  });

  it('is rendered as a sibling of the markdown, not as markdown image syntax', () => {
    // `react-markdown`'s defaultUrlTransform blocks `data:` and `blob:` URLs,
    // so a markdown `![](blob:...)` image never renders. The figure is a
    // React element next to the answer instead.
    assert.doesNotMatch(chat, /!\[[^\]]*\]\(blob:/);
    assert.doesNotMatch(figures, /!\[[^\]]*\]\(/);
  });

  it('fetches the PNG with the bearer token rather than as a plain img src', () => {
    assert.match(figures, /fetchFigureBlobUrl/);
    assert.match(read('../utils/figureBlobCache.js'), /Authorization: `Bearer \$\{token\}`/);
    // The <img> renders the blob URL the cache handed over.
    assert.match(figures, /<img[\s\S]*?src=\{blobUrl\}/);
  });

  it('shows the page the figure came from', () => {
    assert.match(figures, /figurePageLabel/);
    assert.match(utils, /figurePageLabel/);
  });

  it('keeps the figures on the message through the whole pipeline', () => {
    // 1. the final-answer payload
    assert.match(chat, /figures: resolvedFigures/);
    // 2. the non-streaming parse
    assert.match(chat, /parsed\.figures = normalizeFigures\(backendResponse\.figures\)/);
    // 3. the message object
    assert.match(chat, /figures: aiResponse\.figures \|\| null/);
  });

  it('restores the figures when a chat is reloaded from the database', () => {
    // The backend persists the answer blocks, so a reloaded answer has to
    // find its figures there.
    assert.match(chat, /figuresFromThoughtProcess/);
    assert.match(chat, /figuresFromAnswerThoughtProcess\(thoughtProcess\)/);
    assert.match(utils, /block_type !== 'figure'/);
  });

  it('keeps the figures when a live message is merged with its server twin', () => {
    assert.match(chat, /figures: localMsg\?\.figures \?\? serverMsg\?\.figures/);
  });
});
