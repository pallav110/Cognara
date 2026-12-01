import React, { useRef, useState, useEffect, useCallback } from 'react';
import { FileText, ChevronRight } from 'lucide-react';
import { createPortal } from 'react-dom';

/**
 * DocumentSourcesPopover — the source list, opened by hovering "Sources".
 *
 * The answer used to carry a row of chips under it, one per citation, each
 * repeating the document name and the page. That row was the same
 * information as the Sources list, in a worse place: it pushed the answer
 * down, it was unreadable when there were many sources, and it repeated the
 * filename next to every page.
 *
 * So the chips are gone and the "Sources" button carries the list. Hovering
 * it opens this popover **at the pointer**, so it appears where the reader
 * is looking rather than in the middle of the screen. Clicking a row opens
 * that passage, through the same handler every other citation uses.
 *
 * The popover is a portal on <body>, so it is never clipped by the chat
 * column's overflow, and it is positioned with a flip so it opens upward
 * when there is no room below.
 *
 * Three things make it usable rather than decorative:
 *
 *   1. **It stays open while the pointer travels into it.** The button's
 *      leave is deferred, and the panel cancels that deferral when the
 *      pointer arrives. Without this the panel vanished the instant the
 *      pointer left the button, so the rows could never be clicked.
 *   2. **Every row is a real control.** It takes focus, it is reachable
 *      with the arrow keys, and Enter opens the passage.
 *   3. **Clicking the button never opens a modal.** The modal is a
 *      heavyweight overlay for a list of four rows; it is one click away
 *      through "See all sources" instead.
 */
const POPOVER_WIDTH = 320;
const GAP = 10;
const MAX_HEIGHT = 300;

export default function DocumentSourcesPopover({
  open,
  anchorRef,
  pointerRef = null,
  citations = [],
  tableCells = [],
  onOpenCitation,
  onSeeAll,
  onClose,
  onCancelHide,
  onScheduleHide,
}) {
  const [position, setPosition] = useState(null);
  const [activeIndex, setActiveIndex] = useState(-1);
  const popoverRef = useRef(null);
  const rowRefs = useRef([]);

  const items = (Array.isArray(citations) ? citations : []).filter(Boolean);

  const place = useCallback(() => {
    const anchor = anchorRef?.current;
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const pointer = pointerRef?.current;
    // The pointer position when the reader moved over the button, so the
    // panel opens where they are looking. Fall back to the button's own
    // rect when the pointer is unknown (keyboard focus, touch).
    const anchorX = pointer?.x ?? rect.left + rect.width / 2;
    const anchorY = pointer?.y ?? rect.bottom;

    const width = Math.min(POPOVER_WIDTH, window.innerWidth - 24);
    // Keep the panel on screen horizontally.
    let left = anchorX - width / 2;
    left = Math.max(12, Math.min(left, window.innerWidth - width - 12));

    // Flip above the pointer when there is no room below.
    const estimatedHeight = Math.min(MAX_HEIGHT, 96 + items.length * 34);
    const below = anchorY + GAP + estimatedHeight <= window.innerHeight - 12;
    const top = below ? anchorY + GAP : Math.max(12, anchorY - GAP - estimatedHeight);

    setPosition({ left, top, width });
  }, [anchorRef, pointerRef, items.length]);

  useEffect(() => {
    if (!open) {
      setPosition(null);
      setActiveIndex(-1);
      return undefined;
    }
    place();
    const onScroll = () => place();
    window.addEventListener('scroll', onScroll, true);
    window.addEventListener('resize', onScroll);
    return () => {
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('resize', onScroll);
    };
  }, [open, place]);

  // A click anywhere outside the panel closes it. Without this the panel
  // would stay open after the reader moved on to something else.
  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event) => {
      if (popoverRef.current?.contains(event.target)) return;
      if (anchorRef?.current?.contains(event.target)) return;
      onClose?.();
    };
    window.addEventListener('pointerdown', onPointerDown, true);
    return () => window.removeEventListener('pointerdown', onPointerDown, true);
  }, [open, onClose, anchorRef]);

  const focusRow = useCallback((index) => {
    const clamped = Math.max(0, Math.min(index, items.length - 1));
    setActiveIndex(clamped);
    rowRefs.current[clamped]?.focus();
  }, [items.length]);

  const onPanelKeyDown = (event) => {
    if (event.key === 'Escape') {
      event.stopPropagation();
      onClose?.();
      anchorRef?.current?.focus();
      return;
    }
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      focusRow(activeIndex + 1);
      return;
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault();
      focusRow(activeIndex <= 0 ? 0 : activeIndex - 1);
      return;
    }
    if (event.key === 'Home') {
      event.preventDefault();
      focusRow(0);
    }
  };

  if (!open || !position) return null;

  const openCitation = (cite) => {
    onOpenCitation?.(cite);
    onClose?.();
  };

  return createPortal(
    <div
      ref={popoverRef}
      role="menu"
      aria-label="Sources"
      onKeyDown={onPanelKeyDown}
      onMouseEnter={() => onCancelHide?.()}
      onMouseLeave={() => onScheduleHide?.()}
      className="fixed z-[10000] rounded-xl border border-white/10 bg-[#16171d] p-2.5 shadow-2xl"
      style={{
        left: position.left,
        top: position.top,
        width: position.width,
      }}
    >
      <div className="mb-1.5 flex items-center justify-between px-1">
        <span className="text-[10px] font-semibold uppercase tracking-wide text-gray-500">
          {items.length} {items.length === 1 ? 'source' : 'sources'}
        </span>
        <span className="text-[10px] text-gray-600">hover to preview · click to open</span>
      </div>

      <div
        className="space-y-0.5 overflow-y-auto"
        style={{ maxHeight: MAX_HEIGHT }}
      >
        {items.map((cite, i) => (
          <button
            key={`pop-${cite.chunk_id || cite.citation || cite.index}`}
            ref={(el) => { rowRefs.current[i] = el; }}
            type="button"
            role="menuitem"
            tabIndex={i === activeIndex ? 0 : -1}
            onClick={() => openCitation(cite)}
            onFocus={() => setActiveIndex(i)}
            className="group flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-white/[0.07] focus:bg-white/[0.07] focus:outline-none focus:ring-1 focus:ring-[#7B61FF]/60"
          >
            <FileText className="h-3 w-3 shrink-0 text-violet-400" aria-hidden="true" />
            <span className="w-4 shrink-0 text-center font-mono text-[11px] text-violet-300">
              {cite.index}
            </span>
            <span className="min-w-0 flex-1 truncate text-[11px] text-gray-300 group-hover:text-gray-100">
              {cite.filename || 'Document'}
            </span>
            {cite.page_label ? (
              <span className="shrink-0 font-mono text-[11px] text-violet-400">
                {cite.page_label}
              </span>
            ) : null}
            <ChevronRight className="h-3 w-3 shrink-0 text-gray-600 opacity-0 transition-opacity group-hover:opacity-100" aria-hidden="true" />
          </button>
        ))}

        {Array.isArray(tableCells) && tableCells.length ? (
          <div className="mt-1.5 border-t border-white/10 pt-1.5">
            <div className="px-2 pb-1 text-[10px] uppercase tracking-wide text-gray-500">
              Table cells
            </div>
            {tableCells.map((cell, i) => (
              <div
                key={`pop-cell-${cell}-${i}`}
                className="truncate px-2 py-1 font-mono text-[10px] text-gray-400"
                title={cell}
              >
                {cell}
              </div>
            ))}
          </div>
        ) : null}
      </div>

      {onSeeAll ? (
        <button
          type="button"
          onClick={() => {
            onClose?.();
            onSeeAll();
          }}
          className="mt-2 flex w-full items-center justify-center gap-1 rounded-lg border border-white/10 bg-white/[0.04] py-1.5 text-[11px] text-violet-300 transition-colors hover:bg-white/[0.08] hover:text-violet-200"
        >
          See all sources
          <ChevronRight className="h-3 w-3" aria-hidden="true" />
        </button>
      ) : null}
    </div>,
    document.body,
  );
}
