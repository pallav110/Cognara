import React, { useEffect, useMemo } from 'react';
import { createPortal } from 'react-dom';
import { FileText, X, ChevronRight, PanelRight } from 'lucide-react';
import DocumentEvidenceSnippet from './DocumentEvidenceSnippet';
import { normalizeCitations, shortenFilename } from '../utils/documentCitations';

/**
 * Modal listing document answer sources / table-cell pins with page previews.
 * Mount via portal so chat overflow/clipping never hides it.
 *
 * Each citation row shows the extracted passage inline via DocumentEvidenceSnippet
 * — only the supporting text, never the full PDF page. "Open passage" routes
 * through `onOpenCitation` to the same side-panel drawer the inline pills use,
 * so clicking a row lands on the same page and highlight no matter which
 * surface was used. No document blob is fetched here, so opening the modal can
 * never trigger a second pipeline download or a repeated reload.
 *
 * When `onOpenCitation` is supplied, a row's "Open passage" routes through the
 * same navigation handler as the inline pills and the Sources chips — the
 * modal then lands on the same page and the same highlighted text.
 */
export default function DocumentSourcesModal({
  open,
  onClose,
  sources = [],
  tableCells = [],
  citations = [],
  connectionId = null,
  onOpenCitation = null,
  title = 'Sources & Evidence',
}) {
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (event) => {
      if (event.key === 'Escape') onClose?.();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  // Normalized once, so the row number, the page label and the navigation
  // target are all derived from the same object the chat's pills use.
  const rows = useMemo(
    () => normalizeCitations(citations, { connectionId }),
    [citations, connectionId],
  );

  const hasSources = Array.isArray(sources) && sources.length > 0;
  const hasCitations = rows.length > 0;
  const hasCells = Array.isArray(tableCells) && tableCells.length > 0;

  if (!open) return null;

  return createPortal(
    <div
      className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/60 backdrop-blur-sm p-4"
      onClick={onClose}
      role="presentation"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="document-sources-title"
        className="bg-[#1a1b22] rounded-2xl shadow-2xl w-full max-w-xl max-h-[min(85vh,640px)] flex flex-col border border-white/10"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="flex items-center justify-between gap-3 px-5 py-4 border-b border-white/10 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="p-1.5 rounded-lg bg-violet-500/15 text-violet-400 shrink-0">
              <FileText className="w-4 h-4" />
            </div>
            <h3 id="document-sources-title" className="text-sm font-semibold text-white truncate">
              {title}
            </h3>
            {(hasSources || hasCells) ? (
              <span className="px-2 py-0.5 rounded-full text-[11px] bg-white/10 text-gray-300 font-mono shrink-0">
                {sources.length + tableCells.length}
              </span>
            ) : null}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-gray-400 hover:text-white hover:bg-white/10 transition-colors"
            aria-label="Close sources"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="overflow-y-auto px-5 py-4 space-y-4">
          {!hasSources && !hasCells && !hasCitations ? (
            <p className="text-sm text-gray-400">No sources available for this answer.</p>
          ) : null}

          {/* Render structured citations if available */}
          {hasCitations ? (
            <div className="space-y-3">
              {rows.map((cite) => {
                const pLabel = cite.page_label;
                const canOpen = Boolean(onOpenCitation);

                // The whole card opens the passage, not just the small button
                // in its corner. A reader who clicks the number, the title
                // or the empty space expects the source to open -- a card
                // that only reacts in one 90px corner reads as broken.
                const openPassage = () => {
                  if (!canOpen) return;
                  onOpenCitation(cite);
                  onClose?.();
                };

                return (
                  <div
                    key={`cite-${cite.chunk_id || cite.citation || cite.label || cite.index}`}
                    role={canOpen ? 'button' : undefined}
                    tabIndex={canOpen ? 0 : undefined}
                    onClick={canOpen ? openPassage : undefined}
                    onKeyDown={canOpen ? (event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        openPassage();
                      }
                    } : undefined}
                    title={canOpen ? 'Open this passage in the side panel' : undefined}
                    className={`rounded-xl border border-white/10 bg-white/[0.03] p-3.5 transition-colors ${
                      canOpen ? 'cursor-pointer hover:border-violet-500/40 hover:bg-white/[0.06] focus:outline-none focus:ring-1 focus:ring-violet-500/50' : ''
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="w-5 h-5 rounded-full bg-violet-500/20 text-violet-300 flex items-center justify-center text-xs font-semibold shrink-0">
                          {cite.index}
                        </span>
                        <div className="min-w-0">
                          <span className="text-xs font-semibold text-gray-200 truncate block" title={cite.filename || cite.label}>
                            {shortenFilename(cite.filename || cite.label || 'Document')}
                          </span>
                          {pLabel && (
                            <span className="text-[11px] text-violet-400 font-mono">
                              {pLabel}
                            </span>
                          )}
                        </div>
                      </div>

                      <div className="flex items-center gap-1 shrink-0">
                        {canOpen && (
                          <span className="text-[11px] px-2.5 py-1 rounded-md bg-violet-600/30 text-violet-200 border border-violet-500/40 flex items-center gap-1 font-medium">
                            <PanelRight className="w-3 h-3" />
                            Open passage
                          </span>
                        )}
                      </div>
                    </div>

                    {cite.heading && (
                      <p className="mt-1.5 text-[11px] text-gray-400 font-medium">
                        {cite.heading}
                      </p>
                    )}

                    {/* Extracted passage — the evidence, not the full PDF page */}
                    <DocumentEvidenceSnippet
                      citation={cite}
                      connectionId={cite.connection_id || connectionId}
                      maxChars={400}
                      onOpenSources={null}
                      dark
                    />
                  </div>
                );
              })}
            </div>
          ) : hasSources ? (
            <ul className="space-y-2">
              {sources.map((label, index) => (
                <li
                  key={`${label}-${index}`}
                  className="flex items-start gap-2.5 rounded-lg border border-white/10 bg-white/[0.03] px-3.5 py-2.5"
                >
                  <FileText className="w-3.5 h-3.5 mt-0.5 text-violet-400 shrink-0" aria-hidden="true" />
                  <span className="text-xs leading-5 text-gray-200 break-words font-mono">{label}</span>
                </li>
              ))}
            </ul>
          ) : null}

          {hasCells ? (
            <div className="pt-2 border-t border-white/10">
              <div className="text-[11px] uppercase tracking-wide text-gray-400 font-semibold mb-2">
                Table cell references
              </div>
              <ul className="space-y-2">
                {tableCells.map((label, index) => (
                  <li
                    key={`cell-${label}-${index}`}
                    className="rounded-lg border border-white/10 bg-white/[0.03] px-3.5 py-2 text-xs text-gray-300 break-words font-mono"
                  >
                    {label}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </div>
      </div>
    </div>,
    document.body,
  );
}
