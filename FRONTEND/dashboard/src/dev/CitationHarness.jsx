import React, { useMemo, useState } from 'react';
import MarkdownRenderer from '../components/MarkdownRenderer';
import DocumentCitationChip from '../components/DocumentCitationChip';
import { normalizeCitations, openCitationInViewer, citationKey } from '../utils/documentCitations';
import { extractDocumentSourceEntries } from '../utils/documentConnection';

/**
 * DEV-ONLY verification harness for Part B (inline citation pills).
 *
 * Mounts the real answer renderer with real citation objects shaped exactly as
 * the document answer pipeline emits them (citation string + page_start/end +
 * chunk_id + stored passages), so the pill markup, index resolution and click
 * handler are the production ones. Nothing here is wired into the app.
 *
 * The answer text uses the backend's `[PDF + N]` marker notation, which is the
 * only notation `render_inline_citations` produces.
 */

const DEEP_LEARNING_CITATION = {
  citation: 'doc_intel_02_DeepLearning_Goodfellow_2016_1790781573187222851.pdf p.247 l.1-2',
  filename: 'doc_intel_02_DeepLearning_Goodfellow_2016_1790781573187222851.pdf',
  page_start: 247,
  page_end: 247,
  connection_id: 'dev-harness',
  chunk_id: '6dd5f7f4-6eed-445a-b3b9-4f14a3641da7:e55ed421ae99e7d5',
  heading: '7.5.1 Injecting Noise at the Output Targets',
  quote: 'Most datasets have some number of mistakes in the y labels.',
  score: 0.87,
  passages: [
    {
      page_index: 246,
      page_number: 247,
      page_label: 'p.247',
      bbox: { l: 10.415, t: 404.34495, r: 395.66001705708027, b: 139.663654, coord_origin: 'BOTTOMLEFT' },
      text: 'Most datasets have some number of mistakes in the y labels.',
      blocks: [],
    },
  ],
};

const SECOND_CITATION = {
  citation: 'ResearchPaper.pdf p.14-16 l.2',
  filename: 'ResearchPaper.pdf',
  page_start: 14,
  page_end: 16,
  connection_id: 'dev-harness',
  chunk_id: 'chunk-research-1',
  heading: 'Sequence architectures',
  quote: 'Recurrent architectures have been used for sequence-processing tasks.',
  passages: [],
};

const ANSWER_MD = [
  'Deep learning uses neural networks with multiple layers to learn increasingly complex representations. [PDF + 1]',
  '',
  '- Convolutional networks dominate image tasks. [PDF + 1]',
  '- Recurrent architectures handle sequences. [PDF + 2]',
  '',
  '| Claim | Evidence |',
  '| --- | --- |',
  '| Label noise hurts training | [PDF + 1] |',
  '',
  'An unsupported claim stays unsupported. [PDF + 9]',
  '',
  'A marker the backend could not resolve: [7]',
].join('\n');

export default function CitationHarness() {
  const [opened, setOpened] = useState(null);
  const [clicks, setClicks] = useState(0);

  const citations = useMemo(
    () => normalizeCitations([DEEP_LEARNING_CITATION, SECOND_CITATION], { connectionId: 'dev-harness' }),
    [],
  );

  // The same extraction the chat bubble uses to build its Sources list.
  const entries = useMemo(
    () => extractDocumentSourceEntries({ content: ANSWER_MD, citations, connectionId: 'dev-harness' }),
    [citations],
  );

  const handleOpen = (citation) => {
    setClicks((c) => c + 1);
    openCitationInViewer(citation, {
      fallbackConnectionId: 'dev-harness',
      setDrawer: (request) => setOpened({ ...request, key: citationKey(citation) }),
    });
  };

  return (
    <div style={{ padding: 16, background: '#0b0c10', minHeight: '100vh', color: '#e5e7eb', maxWidth: 900 }}>
      <h1 style={{ fontSize: 16, marginBottom: 8 }}>Part B — inline citation pills (dev harness)</h1>

      <div data-testid="answer" style={{ background: '#15161a', border: '1px solid rgba(255,255,255,0.1)', borderRadius: 12, padding: 16 }}>
        <MarkdownRenderer
          content={ANSWER_MD}
          className="chat-ai-markdown"
          citations={entries.citations}
          onOpenPdf={handleOpen}
        />
      </div>

      <div style={{ marginTop: 16 }} data-testid="sources-row">
        {entries.citations.map((cite) => (
          <DocumentCitationChip
            key={`chip-${cite.chunk_id || cite.citation || cite.index}`}
            citation={cite}
            index={cite.index}
            onOpenPdf={handleOpen}
          />
        ))}
      </div>

      <div data-testid="opened" style={{ marginTop: 16, fontFamily: 'monospace', fontSize: 12, color: '#a5f3fc' }}>
        {opened
          ? `opened ${opened.filename} page=${opened.page} key=${opened.key} clicks=${clicks}`
          : 'nothing opened'}
      </div>

      <div data-testid="sources-count" style={{ marginTop: 8, fontSize: 12, color: '#9ca3af' }}>
        sources={entries.sources.length} citations={entries.citations.length}
      </div>
    </div>
  );
}
