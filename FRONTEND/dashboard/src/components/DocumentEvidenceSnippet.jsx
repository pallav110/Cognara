import React, { useMemo, useState } from 'react';
import { FileText, ChevronRight, Quote, Image as ImageIcon, Copy } from 'lucide-react';
import {
  formatPageLabel,
  formatRetrievalScore,
  shortenFilename,
} from '../utils/documentCitations';
import { getCachedDocumentPdfBlob } from '../utils/pdfBlobCache';

/**
 * DocumentEvidenceSnippet — compact citation preview showing ONLY the extracted
 * passage, never the full PDF page.
 *
 * Reuses retrieval data the chat already has (quote, heading, page, score,
 * stored passage geometry). It never calls `fetchDocumentPdfBlob` itself, so
 * clicking a citation does not download the document a second time and cannot
 * repeatedly reload/remount the way the old "View Page" full-PDF path did.
 *
 * Optional image-based cropping: when the ingest recorded passage geometry
 * (`passages[].bbox`) AND the document blob is already cached, the snippet
 * notes that the region is recorded and can be opened in context. The
 * passage text itself is always rendered -- the crop is never substituted
 * for the evidence, and no rectangle is ever invented.
 *
 * Props:
 *   citation      — normalized citation object (from documentCitations.js)
 *   connectionId  — document connection id (only used to test cache presence)
 *   maxChars      — passage text truncation limit before expand/collapse
 *   onOpenSources — () => void, "View all sources" footer action
 *   dark          — theme variant
 */
export default function DocumentEvidenceSnippet({
  citation,
  connectionId = null,
  maxChars = 400,
  onOpenSources = null,
  dark = true,
}) {
  const cite = React.useMemo(() => citation || {}, [citation]);
  const [expanded, setExpanded] = useState(false);

  const filename = cite.filename || 'Document';
  const shortFilename = shortenFilename(filename);
  const pageLabel = cite.page_label || formatPageLabel(cite.page_start, cite.page_end);
  const heading = cite.heading || '';
  const passage = (cite.quote || '').trim();
  const scoreLabel = formatRetrievalScore(cite.score, { scoreIsProbability: cite.score_is_probability });

  // Stored geometry exists only when ingest recorded block boxes for this passage.
  const hasGeometry = useMemo(
    () =>
      Array.isArray(cite.passages) &&
      cite.passages.some(
        (p) =>
          p &&
          (Boolean(p.bbox) ||
            (Array.isArray(p.blocks) && p.blocks.some((b) => b && Boolean(b.bbox)))),
      ),
    [cite.passages],
  );

  // The passage text is the evidence. It is always rendered.
  //
  // There used to be a branch that swapped the text for a grey placeholder
  // box when the ingest had recorded geometry and the document blob
  // happened to be cached. The crop was never implemented, so that branch
  // showed *no* passage at all while claiming a precision the UI did not
  // deliver -- the opposite of what this component is for.
  //
  // The geometry is surfaced as a separate affordance instead, and the real
  // page crop is available by opening the passage drawer.
  const blobCached = Boolean(connectionId) && Boolean(getCachedDocumentPdfBlob(connectionId));
  const hasRegionGeometry = hasGeometry && blobCached;

  const truncated = passage.length > maxChars && !expanded;
  const displayText = truncated ? passage.slice(0, maxChars).trimEnd() + '…' : passage;

  const panelBg = dark ? 'bg-[#121319]' : 'bg-gray-50';
  const panelBorder = dark ? 'border-white/10' : 'border-gray-200';
  const mutedText = dark ? 'text-gray-400' : 'text-gray-500';
  const bodyText = dark ? 'text-gray-200' : 'text-gray-800';

  return (
    <div
      className={`rounded-xl border ${panelBorder} ${panelBg} overflow-hidden flex flex-col shadow-sm`}
      data-testid="document-evidence-snippet"
    >
      {/* ── HEADER ── */}
      <div className={`px-3.5 py-3 border-b ${panelBorder} shrink-0 flex items-start justify-between gap-2`}>
        <div className="flex items-center gap-2 min-w-0">
          <div className="p-1.5 rounded-lg bg-violet-500/15 text-violet-400 shrink-0">
            <FileText className="w-4 h-4" />
          </div>
          <div className="min-w-0">
            <p className="text-xs font-semibold text-white truncate block" title={filename}>
              {shortFilename}
            </p>
            {pageLabel ? (
              <p className="text-[10px] text-violet-300 font-mono">{pageLabel}</p>
            ) : null}
            {heading ? (
              <p className="text-[10px] text-gray-400 truncate block">{heading}</p>
            ) : null}
          </div>
        </div>
        {scoreLabel ? (
          <span className={`text-[10px] font-mono font-medium px-2 py-0.5 rounded bg-white/[0.06] border border-white/10 ${mutedText}`}>
            Retrieval {scoreLabel}
          </span>
        ) : null}
      </div>

      {/* ── BODY ── */}
      <div className="px-3.5 py-3.5 min-h-[80px] flex-1 flex flex-col">
        <div className="flex-1 leading-relaxed">
          {passage ? (
            <div className="flex flex-col">
              <div className={`mb-2 ${bodyText} leading-relaxed break-words whitespace-pre-wrap font-text`}>
                {displayText}
              </div>
              {truncated && (
                <button
                  type="button"
                  onClick={() => setExpanded(!expanded)}
                  className="text-[11px] font-medium text-violet-400 hover:text-violet-300 hover:underline transition-colors"
                >
                  {expanded ? 'Show less' : 'Show more'}
                </button>
              )}
              {hasRegionGeometry ? (
                <p className="mt-2 text-[10px] text-gray-500 flex items-center gap-1">
                  <ImageIcon className="w-3 h-3" aria-hidden="true" />
                  Passage region recorded on the page — open the passage to see it in context.
                </p>
              ) : null}
            </div>
          ) : (
            <div className={`text-[11px] ${mutedText} italic`}>
              No extracted passage available for this citation.
            </div>
          )}
        </div>
      </div>

      {/* ── FOOTER ── */}
      <div className={`px-3.5 py-2.5 border-t ${panelBorder} shrink-0 flex items-center justify-between gap-2`}>
        <div className="flex items-center gap-1.5 text-[10px] font-mono text-gray-500">
          <Copy className="w-3 h-3" aria-hidden="true" />
          {cite.page_start != null ? `Page ${cite.page_start}` : 'Page —'}
          {cite.chunk_id ? ` · ${cite.chunk_id.slice(0, 8)}…` : null}
        </div>
        {onOpenSources ? (
          <button
            type="button"
            onClick={onOpenSources}
            className="text-[11px] font-medium text-violet-400 hover:text-violet-300 hover:underline flex items-center gap-1 transition-colors"
          >
            View all sources <ChevronRight className="w-3 h-3" />
          </button>
        ) : null}
      </div>
    </div>
  );
}
