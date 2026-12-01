import React, { useMemo, useState } from 'react';
import DocumentPdfViewer from '../components/DocumentPdfViewer';
import { normalizeCitation } from '../utils/documentCitations';

/**
 * DEV-ONLY verification harness (not part of the product build).
 *
 * Mounts the real `DocumentPdfViewer` against the real ingested PDF and a real
 * template citation containing the stored Docling bboxes for page 247 of the
 * Goodfellow document. Only the transport is bypassed: `/connections/:id/document-content`
 * is served from `public/__devharness/goodfellow.pdf`, so the component's own
 * fetch, cache, lifecycle and highlight code paths run unchanged.
 *
 * The real answer path (SSE, citation payload, drawer) is exercised separately;
 * see the verification notes in the delivery report.
 */

// Copied verbatim from the real ingest artifacts:
//   index/geometry.json -> blocks["text-1671"], blocks["text-1672"]
//   chunks.json        -> chunk e55ed421ae99e7d5 (page_start 247, page_end 247)
// Job 6dd5f7f4-6eed-445a-b3b9-4f14a3641da7, attempt a1, Goodfellow 2016.
// Boxes are Docling BOTTOMLEFT PDF points; the page is 612 x 792.
const PAGE_247_BLOCKS = [
  {
    block_id: 'text-1671',
    page: 247,
    bbox: { l: 10.805000000000014, t: 404.34495, r: 275.78511227000007, b: 393.77673, coord_origin: 'BOTTOMLEFT' },
    text: '7.5.1 Injecting Noise at the Output Targets',
  },
  {
    block_id: 'text-1672',
    page: 247,
    bbox: { l: 10.415, t: 379.636301, r: 395.66001705708027, b: 139.663654, coord_origin: 'BOTTOMLEFT' },
    text: 'Most datasets have some number of mistakes in the y labels. It can be harmful to maximize log p(y | x) when y is a mistake. One way to prevent this is to explicitly model the noise on the labels. For example, we can assume that for some small constant ϵ, the training set label y ',
  },
];

const TEMPLATE_CITATION = {
  citation: 'doc_intel_02_DeepLearning_Goodfellow_2016_1790781573187222851.pdf p.247 l.1-2',
  filename: 'doc_intel_02_DeepLearning_Goodfellow_2016_1790781573187222851.pdf',
  page_start: 247,
  page_end: 247,
  connection_id: 'dev-harness',
  chunk_id: '6dd5f7f4-6eed-445a-b3b9-4f14a3641da7:e55ed421ae99e7d5',
  heading: '7.5.1 Injecting Noise at the Output Targets',
  quote: PAGE_247_BLOCKS[1].text,
  passages: [
    {
      page_index: 246,
      page_number: 247,
      page_label: 'p.247',
      // Union of the two block boxes, as _union_bbox() computes it.
      bbox: { l: 10.415, t: 404.34495, r: 395.66001705708027, b: 139.663654, coord_origin: 'BOTTOMLEFT' },
      text: PAGE_247_BLOCKS.map((b) => b.text).join('\n'),
      blocks: PAGE_247_BLOCKS,
    },
  ],
};

export default function PdfHarness() {
  const [mode, setMode] = useState('stored');
  const [clicks, setClicks] = useState(0);
  const [width, setWidth] = useState(400);

  const citation = useMemo(() => {
    if (mode === 'stored') return normalizeCitation(TEMPLATE_CITATION, { index: 1 });
    if (mode === 'text') {
      // No stored geometry: forces the text-layer matcher.
      return normalizeCitation(
        { ...TEMPLATE_CITATION, passages: [] },
        { index: 1 },
      );
    }
    if (mode === 'excerpt') {
      // Neither geometry nor text found on the page: the labeled-excerpt path.
      return normalizeCitation(
        {
          ...TEMPLATE_CITATION,
          quote: 'This sentence does not exist anywhere in the document.',
          passages: [{ page_index: 246, page_number: 247, page_label: 'p.247', text: '', blocks: [] }],
        },
        { index: 1 },
      );
    }
    return null;
  }, [mode]);

  // A fresh requestId per click is what the real drawer does, so a second click
  // on the same citation must repaint without duplicating overlays.
  const navigation = useMemo(() => {
    if (!citation) return null;
    return {
      connectionId: 'dev-harness',
      filename: citation.filename,
      page: 247,
      heading: citation.heading,
      citation,
      requestId: `harness-${clicks}-${mode}`,
    };
  }, [citation, clicks, mode]);

  return (
    <div style={{ padding: 16, background: '#0b0c10', minHeight: '100vh', color: '#e5e7eb' }}>
      <div style={{ display: 'flex', gap: 8, marginBottom: 12, flexWrap: 'wrap' }}>
        {['stored', 'text', 'excerpt', 'none'].map((m) => (
          <button
            key={m}
            type="button"
            data-testid={`mode-${m}`}
            onClick={() => setMode(m)}
            style={{
              padding: '6px 12px',
              borderRadius: 8,
              border: '1px solid rgba(255,255,255,0.2)',
              background: mode === m ? '#7B61FF' : '#15161a',
              color: '#fff',
              cursor: 'pointer',
            }}
          >
            {m}
          </button>
        ))}
        <button
          type="button"
          data-testid="reclick"
          onClick={() => setClicks((c) => c + 1)}
          style={{ padding: '6px 12px', borderRadius: 8, border: '1px solid #7B61FF', background: '#241a4d', color: '#C4B5FD', cursor: 'pointer' }}
        >
          Re-click citation ({clicks})
        </button>
        <button
          type="button"
          data-testid="resize"
          onClick={() => setWidth((w) => (w === 400 ? 340 : 400))}
          style={{ padding: '6px 12px', borderRadius: 8, border: '1px solid #22d3ee', background: '#0e2a30', color: '#a5f3fc', cursor: 'pointer' }}
        >
          Resize panel ({width}px)
        </button>
        <button
          type="button"
          data-testid="width-narrow"
          onClick={() => setWidth(300)}
          style={{ padding: '6px 12px', borderRadius: 8, border: '1px solid #22d3ee', background: '#0e2a30', color: '#a5f3fc', cursor: 'pointer' }}
        >
          Narrow panel (300px)
        </button>
      </div>

      <div style={{ height: 'calc(100vh - 90px)', display: 'flex' }}>
        {/* `maxWidth: 100%` mirrors the product drawer, which is `w-full` below
            the sm breakpoint: on a phone the viewer gets the viewport, not the
            desktop panel width. */}
        <div style={{ width: width + 120, maxWidth: '100%', height: '100%' }} data-testid="panel">
          <DocumentPdfViewer
            connectionId="dev-harness"
            filename={TEMPLATE_CITATION.filename}
            dark
            pageWidth={width}
            initialPage={247}
            citation={citation}
            navigation={navigation}
            autoOpen
          />
        </div>
      </div>
    </div>
  );
}
