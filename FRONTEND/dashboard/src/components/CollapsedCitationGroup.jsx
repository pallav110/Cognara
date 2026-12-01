import React, { useRef, useState, useEffect } from 'react';
import { FileText } from 'lucide-react';

/**
 * CollapsedCitationGroup — one small marker standing in for a run of
 * citations.
 *
 * The model cites the same evidence block after every sentence it draws
 * from it, so a two-sentence answer produced
 * `[PDF + 1] [PDF + 2] [PDF + 3] [PDF + 4]` twice — eight pills for two
 * sentences. The answer read as duplicated and the prose broke into
 * fragments.
 *
 * The backend now collapses a run into a single marker carrying the whole
 * chip list. This renders that marker as one superscript:
 *
 *   - **hover** lists the sources it stands for, each with its page
 *   - **click** opens the first one, through the same handler every other
 *     citation uses, so it lands on the same page and the same highlight
 *
 * It is deliberately tiny. The point is to be findable, not to be read.
 */
export default function CollapsedCitationGroup({
  citations = [],
  onOpenPdf = null,
  onOpenFullModal = null,
}) {
  const [isOpen, setIsOpen] = useState(false);
  const containerRef = useRef(null);
  const closeTimeoutRef = useRef(null);

  const items = (Array.isArray(citations) ? citations : []).filter(Boolean);
  if (!items.length) return null;

  const handleMouseEnter = () => {
    if (closeTimeoutRef.current) {
      clearTimeout(closeTimeoutRef.current);
      closeTimeoutRef.current = null;
    }
    setIsOpen(true);
  };

  const handleMouseLeave = () => {
    closeTimeoutRef.current = setTimeout(() => setIsOpen(false), 160);
  };

  useEffect(() => {
    return () => {
      if (closeTimeoutRef.current) clearTimeout(closeTimeoutRef.current);
    };
  }, []);

  const openFirst = (e) => {
    e?.stopPropagation();
    const first = items[0];
    if (!first) return;
    if (onOpenPdf) onOpenPdf(first, first.index);
    else if (onOpenFullModal) onOpenFullModal();
  };

  const count = items.length;

  return (
    <span
      ref={containerRef}
      className="relative inline-block align-baseline"
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
    >
      <button
        type="button"
        onClick={openFirst}
        aria-label={`${count} sources: ${items.map((c) => c.page_label || c.filename).filter(Boolean).join(', ')}`}
        className="mx-0.5 inline-flex items-center justify-center align-super rounded-full border border-[#7B61FF]/30 bg-[#7B61FF]/10 px-[0.32em] py-[0.05em] text-[0.62em] font-medium leading-none text-[#C4B5FD] transition-colors hover:border-[#7B61FF]/60 hover:bg-[#7B61FF]/25 hover:text-white align-baseline"
      >
        {count}
      </button>

      {isOpen ? (
        <span
          className="absolute bottom-full left-0 z-50 mb-2 block w-[300px] max-w-[80vw] rounded-xl border border-white/10 bg-[#16171d] p-2.5 text-left shadow-2xl"
          role="tooltip"
        >
          <span className="mb-1.5 block text-[10px] uppercase tracking-wide text-gray-500 font-semibold">
            {count} {count === 1 ? 'source' : 'sources'}
          </span>
          <span className="block space-y-1">
            {items.map((cite) => (
              <span
                key={`cg-${cite.chunk_id || cite.citation || cite.index}`}
                className="flex items-center gap-2 rounded-lg px-2 py-1.5 text-[11px] text-gray-300 hover:bg-white/[0.06]"
              >
                <FileText className="h-3 w-3 shrink-0 text-violet-400" aria-hidden="true" />
                <span className="w-4 shrink-0 text-center font-mono text-violet-300">
                  {cite.index}
                </span>
                <span className="min-w-0 flex-1 truncate" title={cite.filename}>
                  {cite.filename || 'Document'}
                </span>
                {cite.page_label ? (
                  <span className="shrink-0 font-mono text-violet-400">
                    {cite.page_label}
                  </span>
                ) : null}
              </span>
            ))}
          </span>
        </span>
      ) : null}
    </span>
  );
}
