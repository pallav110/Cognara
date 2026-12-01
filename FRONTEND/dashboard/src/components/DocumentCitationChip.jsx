import React, { useRef, useState, useEffect, useCallback } from 'react';
import { FileText, X, ChevronRight, PanelRight } from 'lucide-react';
import { createPortal } from 'react-dom';
import DocumentEvidenceSnippet from './DocumentEvidenceSnippet';
import {
  formatPageLabel,
  formatRetrievalScore,
  normalizeCitation,
  shortenFilename,
} from '../utils/documentCitations';

/**
 * The citation pill that appears inside an answer and in the Sources list.
 *
 * Both modes carry the same information and both open the PDF through the
 * `onOpenPdf` handler the chat builds from `openCitationInViewer`, so a click
 * here lands on the same page and the same highlighted passage as a click in
 * the Sources list.
 *
 * The `inline` variant is deliberately compact — `file.pdf · p. 172` — because
 * it sits inside a sentence. It shows the document and page, never a bare
 * number: a reader should not have to look up what "4" means.
 *
 * Clicking a citation no longer renders the full PDF page. The hover popover
 * now shows `DocumentEvidenceSnippet` — only the extracted passage, reusing
 * retrieval data already loaded (quote, heading, page, score, stored geometry).
 * No second document fetch, no repeated reload/remount.
 */
export default function DocumentCitationChip({
  citation: rawCitation,
  index = 1,
  onOpenFullModal = null,
  onOpenPdf = null,
  inline = false,
  className = '',
}) {
  const citation = React.useMemo(() => normalizeCitation(rawCitation, { index }), [rawCitation, index]);
  const [isOpen, setIsOpen] = useState(false);
  // Where the popover goes. It is a portal on <body>, so it is never clipped
  // by the chat column's overflow and never disturbs the sentence it belongs
  // to. It opens above the marker when there is no room below.
  const [popoverStyle, setPopoverStyle] = useState(null);

  const containerRef = useRef(null);
  const popoverRef = useRef(null);
  const closeTimeoutRef = useRef(null);
  const hoverLoadTimeoutRef = useRef(null);

  const placePopover = useCallback(() => {
    const anchor = containerRef.current;
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const width = Math.min(384, window.innerWidth - 32);
    const estimatedHeight = 260;
    const below = rect.bottom + 8 + estimatedHeight <= window.innerHeight - 12;
    const top = below ? rect.bottom + 8 : Math.max(12, rect.top - 8 - estimatedHeight);
    let left = rect.left;
    // Keep the panel on screen: the marker can sit at either end of a line.
    left = Math.max(12, Math.min(left, window.innerWidth - width - 12));
    setPopoverStyle({ left, top, width });
  }, []);

  const filename = citation?.filename || 'Document';
  // Pills show a shortened name; the full one stays in the title/aria label so
  // two similarly-prefixed documents are never indistinguishable.
  const shortFilename = shortenFilename(filename);
  const pageLabel = citation?.page_label || formatPageLabel(citation?.page_start, citation?.page_end);
  const heading = citation?.heading || '';
  const connectionId = citation?.connection_id;

  const handleMouseEnter = () => {
    if (closeTimeoutRef.current) {
      clearTimeout(closeTimeoutRef.current);
      closeTimeoutRef.current = null;
    }
    placePopover();
    setIsOpen(true);
  };

  const handleMouseLeave = () => {
    if (hoverLoadTimeoutRef.current) {
      clearTimeout(hoverLoadTimeoutRef.current);
      hoverLoadTimeoutRef.current = null;
    }
    closeTimeoutRef.current = setTimeout(() => {
      setIsOpen(false);
    }, 200);
  };

  // One click path to the document — meaningfully the same one the Sources
  // list and the inline pill use. Falls back to "show all sources" only when
  // the chat supplied no navigation handler at all.
  const openDocument = (e) => {
    e?.stopPropagation();
    if (onOpenPdf) onOpenPdf(citation, index);
    else if (onOpenFullModal) onOpenFullModal();
    else setIsOpen((prev) => !prev);
  };

  useEffect(() => {
    return () => {
      if (closeTimeoutRef.current) clearTimeout(closeTimeoutRef.current);
      if (hoverLoadTimeoutRef.current) clearTimeout(hoverLoadTimeoutRef.current);
    };
  }, []);

  const accessibleLabel = pageLabel ? `${filename}, ${pageLabel}` : filename;

  // The inline variant is rendered by the markdown renderer *inside* a
  // paragraph, and a `<div>` is not a legal child of `<p>` -- React then
  // reports a hydration mismatch and the browser silently repairs the DOM.
  // An inline chip therefore uses a `<span>` wrapper; the block variant
  // (Sources list) keeps the `<div>`.
  const Wrapper = inline ? 'span' : 'div';

  return (
    <Wrapper
      ref={containerRef}
      className="relative inline-block align-baseline"
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
    >
      {/* Citation Pill */}
      <button
        type="button"
        onClick={openDocument}
        title={citation?.citation || accessibleLabel}
        aria-label={`Open ${accessibleLabel} at the cited passage`}
        className={
          inline
            ? `inline-flex items-center justify-center align-super rounded-full border border-[#7B61FF]/30 bg-[#7B61FF]/10 px-[0.34em] py-[0.05em] text-[0.62em] font-medium leading-none text-[#C4B5FD] transition-colors hover:border-[#7B61FF]/60 hover:bg-[#7B61FF]/25 hover:text-white align-baseline ${className}`
            : `inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-white/10 bg-[#16171d] hover:bg-white/[0.08] hover:border-violet-500/40 text-[12px] text-gray-300 transition-colors cursor-pointer group shadow-sm ${className}`
        }
      >
        {inline ? (
          // The inline marker is a superscript number, not a filename pill.
          //
          // It used to read `retrieval_test_knowledg….pdf · pp. 5–6` and sat
          // in the middle of a sentence, which broke the prose into fragments
          // and pushed the answer's shape around. The reader does not need
          // the filename in the sentence -- the Sources list right below
          // carries it, and the hover carries the passage. All the inline
          // marker has to do is say "this claim is sourced", and say which
          // source so a click lands on the right one.
          <span className="font-mono">{index}</span>
        ) : (
          <>
            <span className="w-4 h-4 rounded-full bg-violet-500/20 text-violet-300 flex items-center justify-center text-[10px] font-semibold shrink-0">
              {index}
            </span>
            <FileText className="w-3.5 h-3.5 text-violet-400 group-hover:text-violet-300 shrink-0" />
            <span className="max-w-[150px] truncate font-medium text-gray-200" title={filename}>{shortFilename}</span>
            {pageLabel && (
              <span className="px-1.5 py-0.5 rounded text-[10px] bg-white/[0.06] text-violet-300/90 font-mono">
                {pageLabel}
              </span>
            )}
          </>
        )}
      </button>

      {/* Hover Popover */}
      {isOpen && popoverStyle ? createPortal(
        <div
          ref={popoverRef}
          className="fixed z-[10000] w-80 sm:w-96 rounded-xl border border-white/15 bg-[#1a1b22] shadow-2xl p-3.5 text-left text-gray-200 backdrop-blur-md"
          style={{
            left: popoverStyle.left,
            top: popoverStyle.top,
            maxWidth: 'calc(100vw - 32px)',
          }}
        >
          {/* Header */}
          <div className="flex items-start justify-between gap-2 pb-2 border-b border-white/10">
            <div className="flex items-center gap-2 min-w-0">
              <div className="p-1.5 rounded-lg bg-violet-500/10 text-violet-400 shrink-0">
                <FileText className="w-4 h-4" />
              </div>
              <div className="min-w-0">
                <div className="text-xs font-semibold text-white truncate" title={filename}>
                  {filename}
                </div>
                {pageLabel && (
                  <div className="text-[11px] text-violet-400 font-mono">{pageLabel}</div>
                )}
              </div>
            </div>
            {connectionId && pageLabel && (
              <div className="flex items-center gap-1 shrink-0">
                {onOpenPdf && (
                  <button
                    type="button"
                    onClick={openDocument}
                    title="Open in side panel"
                    aria-label="Open in side panel"
                    className="p-1 rounded bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 text-gray-300 hover:text-white transition-colors"
                  >
                    <PanelRight className="w-3 h-3" />
                  </button>
                )}
              </div>
            )}
          </div>

          {/* Heading */}
          {heading && (
            <div className="mt-2 text-[11px] text-gray-400 font-medium truncate">
              {heading}
            </div>
          )}

          {/* Extracted passage — the evidence, not the full PDF */}
          <DocumentEvidenceSnippet
            citation={citation}
            connectionId={connectionId}
            maxChars={400}
            onOpenSources={onOpenFullModal || undefined}
            dark
          />

          {/* Footer action to open the full source list */}
          {onOpenFullModal && (
            <div className="mt-2.5 pt-2 border-t border-white/10 flex justify-between items-center text-[11px] text-gray-400">
              {/* Only a retrieval score the backend actually returned is shown.
                  There is no fallback text: inventing "High" would assert a
                  match strength nobody measured. */}
              {citation?.score != null ? (
                <span>Retrieval score: {formatRetrievalScore(citation.score, { scoreIsProbability: citation.score_is_probability })}</span>
              ) : (
                <span />
              )}
              <button
                type="button"
                onClick={onOpenFullModal}
                className="text-violet-400 hover:text-violet-300 flex items-center gap-0.5 hover:underline"
              >
                All sources <ChevronRight className="w-3 h-3" />
              </button>
            </div>
          )}
        </div>,
        document.body
      ) : null}
    </Wrapper>
  );
}
