import React, { useEffect, useLayoutEffect, useRef, useState, useCallback, useMemo } from 'react';
import { X, FileText, ChevronLeft, ChevronRight } from 'lucide-react';
import { Document, Page, pdfjs } from 'react-pdf';
import 'react-pdf/dist/Page/TextLayer.css';
import {
  fetchDocumentPdfBlob,
  getCachedDocumentPdfBlob,
} from '../utils/pdfBlobCache';

const DRAWER_LOAD_TIMEOUT_MS = 30_000; // give up on the spinner after 30s
import {
  highlightRectsFromStoredGeometry,
  matchTextLayer,
  mergeLineRects,
} from '../utils/pdfHighlight';
import {
  passagesForPage,
  formatPageLabel,
  shortenFilename,
  formatRetrievalScore,
  citationTargetPage,
} from '../utils/documentCitations';
import { isPdf } from '../utils/documentTypes';

// Match static worker served directly from public/
pdfjs.GlobalWorkerOptions.workerSrc = '/pdf.worker.min.mjs';

/**
 * PassagePage — renders one cited page with the highlighted passage region
 * overlaid. Uses stored block geometry when available, falls back to
 * measuring the page's real text layer, and shows an unlabeled excerpt when
 * neither can position a rectangle.
 *
 * The page is rendered to fill the panel: its width is the panel width and
 * its height follows the document's own aspect ratio, so one page occupies
 * the whole panel at a time. The highlight overlay is measured against the
 * rendered size, so the rectangle still lands exactly on the passage.
 *
 * `blobUrl` must already be in the cache — this component never starts a new
 * download.
 */
function PassagePage({ pageNumber, pageWidth, cite, blobUrl, dark, onPageLoaded }) {
  const pageWrapRef = useRef(null);
  const [viewport, setViewport] = useState(null);
  const [rects, setRects] = useState([]);
  const [kind, setKind] = useState('none');
  // Tracks whether this component instance is still mounted.
  //
  // React StrictMode mounts, unmounts and remounts every component in
  // development. A one-shot `useRef(true)` that is set to `false` in the
  // cleanup is therefore `false` for the whole of the *second* (the one the
  // reader sees) mount, so every guard that checked it short-circuited and
  // the page never reported its viewport -- no highlight, no page size.
  // The flag is reset to `true` on every mount instead.
  const mountedRef = useRef(true);
  // The page's own rendering finished. Until then the page area is a
  // skeleton, not a white rectangle.
  const [painted, setPainted] = useState(false);

  const onPageLoad = useCallback((page) => {
    if (!mountedRef.current) return;
    const v = page.getViewport?.({ scale: 1, rotation: 0 });
    if (v) setViewport({ width: v.width, height: v.height, rotation: 0 });
  }, []);

  // The canvas has painted. This is the signal to swap the skeleton out.
  const onRenderSuccess = useCallback(() => {
    if (!mountedRef.current) return;
    setPainted(true);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    setPainted(false);
    return () => { mountedRef.current = false; };
  }, []);

  // Compute highlights for this page whenever the viewport or citation changes.
  useEffect(() => {
    if (!viewport || !blobUrl || !mountedRef.current) return;

    const passages = passagesForPage(cite, pageNumber);
    const hadStoredGeometry = passages.some(
      (p) => p?.bbox || (p?.blocks || []).some((b) => b?.bbox)
    );
    const passageText = passages
      .map((p) => p.text)
      .filter(Boolean)
      .join('\n')
      .trim() || cite.quote || '';

    // Level 1 — stored geometry (exact position of the passage).
    if (hadStoredGeometry) {
      const renderedWidth = Math.round(pageWidth);
      const renderedHeight = (renderedWidth / viewport.width) * viewport.height;
      const computed = highlightRectsFromStoredGeometry(passages, {
        renderedWidth,
        renderedHeight,
        pageWidth: viewport.width,
        pageHeight: viewport.height,
      });
      if (computed.length) {
        setRects(computed);
        setKind('stored');
        return;
      }
    }

    // Level 2 — measure the real text layer. Retry briefly because the layer
    // renders asynchronously after the canvas.
    let attempts = 0;
    let timer = null;
    const tryLayer = () => {
      if (!mountedRef.current) return;
      const wrap = pageWrapRef.current;
      const layer = wrap?.querySelector('.react-pdf__Page__textContent');
      const computed = layer && passageText
        ? mergeLineRects(matchTextLayer(layer, wrap, passageText))
        : [];
      if (computed.length) {
        setRects(computed);
        setKind('text');
        return;
      }
      attempts += 1;
      if (attempts < 12) {
        timer = setTimeout(tryLayer, 120);
      } else {
        setRects([]);
        setKind(passageText ? 'excerpt' : 'none');
      }
    };
    tryLayer();

    return () => {
      if (timer) clearTimeout(timer);
    };
  }, [viewport, pageNumber, pageWidth, cite, blobUrl]);

  const panelBg = dark ? 'bg-[#0d0e12]' : 'bg-gray-50';
  const pageBorder = dark ? 'border-white/10' : 'border-gray-200';

  const renderedWidth = Math.round(pageWidth);
  const renderedHeight = viewport
    ? Math.round((renderedWidth / viewport.width) * viewport.height)
    : Math.round(pageWidth * 1.3);

  return (
    <div
      className={`relative w-full shrink-0 break-inside-avoid ${panelBg} ${pageBorder} overflow-hidden shadow-sm`}
      style={{ width: pageWidth }}
    >
      <div
        ref={pageWrapRef}
        className="relative"
        style={{ width: renderedWidth, height: renderedHeight }}
      >
        {/* The skeleton stands in for the page until the canvas has painted.
            react-pdf paints a white rectangle for the whole time it takes to
            rasterise the page, which reads as "the panel went blank" -- the
            single biggest cause of the "the page reloads" impression. */}
        {!painted && (
          <div
            className="absolute inset-0 z-30 flex flex-col items-center justify-center gap-2 bg-[#0f1016]"
            aria-hidden="true"
          >
            <div className="w-5 h-5 animate-spin text-violet-400">
              <svg className="animate-spin" fill="none" viewBox="0 0 24 24">
                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" />
              </svg>
            </div>
            <p className="text-[11px] text-gray-500">Rendering page {pageNumber}…</p>
          </div>
        )}
        {/* `suspense={false}` is load-bearing.
            react-pdf defaults `suspense` to true, which throws a promise and
            unwinds to the nearest <Suspense> boundary. The only boundary in
            the app is the route-level one in AppRouter, so opening the
            drawer replaced the ENTIRE app with a full-screen "Loading…"
            spinner and remounted the whole tree when the PDF resolved -- the
            "the page reloads and then the image appears" the reader
            reported. With suspense off, the page renders in place and the
            drawer's own skeleton covers the wait. */}
        <Document file={blobUrl} loading={null} error={null} suspense={false}>
          <Page
            pageNumber={pageNumber}
            width={renderedWidth}
            rotate={0}
            renderTextLayer
            suspense={false}
            onLoadSuccess={onPageLoad}
            onRenderSuccess={onRenderSuccess}
          />
        </Document>
        {/* Highlight overlay clipped to the page. */}
        <div
          className="absolute inset-0 pointer-events-none overflow-hidden"
          aria-hidden="true"
        >
          {rects.map((rect, i) => (
            <div
              key={`hl-${pageNumber}-${i}`}
              aria-hidden="true"
              style={{
                position: 'absolute',
                left: `${rect.left}px`,
                top: `${rect.top}px`,
                width: `${rect.width}px`,
                height: `${rect.height}px`,
                background: 'rgba(139, 92, 246, 0.22)',
                border: '1px solid rgba(167, 139, 250, 0.65)',
                borderRadius: '3px',
                pointerEvents: 'none',
                mixBlendMode: 'multiply',
                zIndex: 15,
              }}
            />
          ))}
          {kind === 'excerpt' && rects.length === 0 && (
            <div
              className="absolute bottom-2 left-2 right-2 z-20 rounded-lg border border-amber-400/30 bg-[#1a1b22]/95 backdrop-blur-sm p-2 text-[10px] text-gray-300 max-h-[40%] overflow-auto"
            >
              <p className="italic line-clamp-4">
                {String(cite.quote || '').slice(0, 400)}
              </p>
            </div>
          )}
        </div>
        <div className="absolute bottom-1 left-1/2 -translate-x-1/2 z-20 px-1.5 py-0.5 rounded bg-black/60 text-[10px] text-gray-300 border border-white/10 backdrop-blur">
          p. {pageNumber}
        </div>
      </div>
    </div>
  );
}

/**
 * DocumentPassageDrawer — side drawer showing ONLY the extracted pages with
 * highlighted text, like Gemini's citation UI. One page or a scrollable run of
 * 2–3 pages. No full-PDF chrome (no toolbar, zoom, or rotation), and only a
 * single document fetch — when opened, the blob is fetched once and cached;
 * if it is already cached there is no download at all. Falls back to a
 * text-only card for non-PDF documents or when the blob cannot be loaded.
 *
 * Props:
 *   citation   — normalized citation (page_start/page_end, passages, quote, …)
 *   connectionId — document connection id (used to fetch/cache the blob)
 *   jobId      — the ingest job of the cited document, so the right file is
 *                served when the connection holds several documents
 *   filename   — display name for the document
 *   onClose    — () => void, called when the drawer is dismissed
 *   dark       — theme variant
 */
export default function DocumentPassageDrawer({
  citation,
  connectionId = null,
  jobId = null,
  filename = 'Document',
  onClose = null,
  dark = true,
}) {
  const cite = useMemo(() => citation || {}, [citation]);
  // The blob is fetched per *document*, not per connection. A connection can
  // hold several documents, so keying on the connection alone served the
  // wrong file's bytes for a citation that named another document.
  const [blobUrl, setBlobUrl] = useState(
    () => getCachedDocumentPdfBlob(connectionId, null, jobId),
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const fetchStartedRef = useRef(false);

  // The runway holds one page at a time. Its width decides how wide a page
  // renders, so the page fills the panel instead of being a small fixed-size
  // thumbnail. Measured from the DOM because the panel width depends on the
  // viewport and on whether the drawer is open.
  const runwayRef = useRef(null);
  const [runwayWidth, setRunwayWidth] = useState(0);
  const [currentPageIndex, setCurrentPageIndex] = useState(0);

  // The pages the drawer shows.
  //
  // `page_start`/`page_end` describe the *chunk* the citation came from, and
  // a chunk can cover pages the highlighted passage does not sit on. The
  // stored passages say exactly which pages carry a highlight, so they win
  // when they are available; the chunk's range is the fallback.
  const uniquePassagePages = useMemo(() => {
    const pages = (cite.passages || [])
      .map((p) => Number(p?.page_number))
      .filter((n) => Number.isFinite(n) && n > 0);
    return Array.from(new Set(pages)).sort((a, b) => a - b);
  }, [cite.passages]);

  const chunkStart = citationTargetPage(cite);
  const chunkEnd =
    cite.page_end != null && cite.page_end >= (chunkStart || 1)
      ? cite.page_end
      : chunkStart || 1;

  const pages = useMemo(() => {
    if (uniquePassagePages.length) return uniquePassagePages;
    if (!chunkStart) return [];
    return Array.from({ length: chunkEnd - chunkStart + 1 }, (_, i) => chunkStart + i);
  }, [uniquePassagePages, chunkStart, chunkEnd]);

  const pageStart = pages.length ? pages[0] : chunkStart;
  const pageEnd = pages.length ? pages[pages.length - 1] : chunkEnd;

  const shortFilename = shortenFilename(filename);
  const pageLabel = cite.page_label || formatPageLabel(pageStart, pageEnd);
  const scoreLabel = formatRetrievalScore(cite.score, { scoreIsProbability: cite.score_is_probability });
  // The passage the reader sees.
  //
  // The stored passage text is the real thing -- the blocks the citation was
  // built from, joined. The `quote` is only a 240-character preview of the
  // chunk, so preferring it showed a sentence cut off mid-word and made the
  // reader unable to match what they saw on the page against what they read
  // above it. The preview is the fallback for a citation with no stored
  // passages.
  const storedPassageText = (cite.passages || [])
    .map((p) => p.text || '')
    .filter(Boolean)
    .join('\n')
    .trim();
  const passageText = storedPassageText || (cite.quote || '').trim();

  const mutedText = dark ? 'text-gray-400' : 'text-gray-500';
  const bodyText = dark ? 'text-gray-200' : 'text-gray-800';

  // Fetch the blob exactly once when the drawer opens. Reading from the cache
  // is free; a miss downloads the document one time and stores it so re-opening
  // the drawer (or re-clicking the same citation) never downloads again.
  useEffect(() => {
    if (!connectionId || fetchStartedRef.current) return;
    const cached = getCachedDocumentPdfBlob(connectionId, null, jobId);
    if (cached) {
      setBlobUrl(cached);
      setError(null);
      return;
    }
    fetchStartedRef.current = true;
    setLoading(true);
    console.log(
      '[DocumentPassageDrawer] fetching blob for connectionId:',
      connectionId,
      'jobId:',
      jobId,
    );
    let timer = null;
    fetchDocumentPdfBlob(connectionId, null, jobId)
      .then((url) => {
        console.log('[DocumentPassageDrawer] blob loaded:', url);
        if (timer) clearTimeout(timer);
        setBlobUrl(url);
        setLoading(false);
        setError(null);
      })
      .catch((err) => {
        if (timer) clearTimeout(timer);
        console.error('[DocumentPassageDrawer] blob fetch failed:', err);
        setLoading(false);
        // AbortError from our timeout — surface a clear timeout message.
        if (err?.name === 'AbortError') {
          setError('The document took too long to load. Please try again.');
        } else {
          setError(err?.message || 'Could not load the document page image.');
        }
      });
    timer = setTimeout(() => {
      console.error('[DocumentPassageDrawer] spinner watchdog: blob still loading after',
        DRAWER_LOAD_TIMEOUT_MS / 1000, 's');
      setLoading(false);
      setError('The document took too long to load. Please try again.');
    }, DRAWER_LOAD_TIMEOUT_MS);
    return () => {
      if (timer) clearTimeout(timer);
    };
  }, [connectionId, jobId]);

  const canRender =
    Boolean(blobUrl) && isPdf(filename) && pages.length > 0;

  // The page the drawer should open on.
  //
  // A citation covers a range of pages, and the passage usually sits on one
  // of them, not on the first: a chunk that starts with a section heading on
  // page 532 and continues on page 536 carries its quoted text on 536.
  // Opening on the first page showed the reader a heading and no highlight,
  // and they had to hunt for the passage themselves.
  //
  // The page with the most highlighted blocks wins; ties go to the earlier
  // page. When nothing carries a highlight, the first page is the honest
  // default.
  const openPageIndex = useMemo(() => {
    if (!pages.length) return 0;
    const counts = new Map();
    for (const p of cite.passages || []) {
      const page = Number(p?.page_number);
      if (!Number.isFinite(page)) continue;
      const index = pages.indexOf(page);
      if (index < 0) continue;
      const blocks = (p.blocks || []).filter((b) => b?.bbox).length;
      if (blocks > 0) counts.set(index, (counts.get(index) || 0) + blocks);
    }
    if (!counts.size) return 0;
    let best = 0;
    let bestCount = -1;
    for (const [index, count] of counts) {
      if (count > bestCount) {
        best = index;
        bestCount = count;
      }
    }
    return best;
  }, [pages, cite.passages]);

  // Measure the runway so a page can be rendered at the panel's own width.
  // Until the first measurement lands the page renders at a sane default
  // rather than at zero width.
  useEffect(() => {
    const node = runwayRef.current;
    if (!node) return undefined;
    const measure = () => {
      const width = Math.round(node.getBoundingClientRect().width);
      if (width > 0) setRunwayWidth(width);
    };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [canRender]);

  // Track which page is in view, so the pager and the page label agree with
  // what the reader is actually looking at.
  useEffect(() => {
    const node = runwayRef.current;
    if (!node) return undefined;
    const onScroll = () => {
      const width = node.clientWidth || 1;
      const index = Math.round(node.scrollLeft / width);
      setCurrentPageIndex(Math.min(Math.max(index, 0), Math.max(pages.length - 1, 0)));
    };
    node.addEventListener('scroll', onScroll, { passive: true });
    return () => node.removeEventListener('scroll', onScroll);
  }, [pages.length, canRender]);

  // Open on the page that carries the passage.
  //
  // The scroll position is measured in pixels, so it can only be set once
  // the runway has a width. A layout effect runs after the browser has
  // laid the pages out, which is when the width is known -- a passive
  // effect can run before it and silently do nothing.
  useLayoutEffect(() => {
    const node = runwayRef.current;
    if (!node || !canRender || openPageIndex <= 0) return;
    const width = node.clientWidth;
    if (!width) return;
    node.scrollTo({ left: openPageIndex * width, behavior: 'auto' });
    setCurrentPageIndex(openPageIndex);
  }, [canRender, openPageIndex, runwayWidth]);

  // Scroll the runway to a page. Used by the pager buttons and by the
  // keyboard shortcuts.
  const goToPage = useCallback((index) => {
    const node = runwayRef.current;
    if (!node) return;
    const clamped = Math.min(Math.max(index, 0), Math.max(pages.length - 1, 0));
    node.scrollTo({ left: clamped * (node.clientWidth || 0), behavior: 'smooth' });
  }, [pages.length]);

  // Arrow keys page through the cited pages. The drawer's own Escape handler
  // lives in ChatInterface, so this only claims the left/right arrows.
  useEffect(() => {
    if (pages.length < 2) return undefined;
    const onKeyDown = (event) => {
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      const target = event.target;
      const tag = String(target?.tagName || '').toLowerCase();
      // Never steal the arrow keys from a field the reader is typing in.
      if (tag === 'input' || tag === 'textarea' || target?.isContentEditable) return;
      event.preventDefault();
      goToPage(currentPageIndex + (event.key === 'ArrowRight' ? 1 : -1));
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [pages.length, currentPageIndex, goToPage]);

  return (
    <div
      className="flex-1 h-full bg-[#15161A] flex flex-col duration-300"
      role="complementary"
      aria-label="Cited passage"
    >
      {/* ── Header ── */}
      <div className="flex items-center justify-between gap-3 px-5 py-3 border-b border-white/10 shrink-0">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="p-1.5 rounded-lg bg-violet-500/15 text-violet-400 shrink-0">
            <FileText className="w-4 h-4" />
          </div>
          <div className="min-w-0">
            <p className="text-sm font-semibold text-slate-100 truncate block" title={filename}>
              {shortFilename}
            </p>
            {pageLabel && (
              <p className="text-[11px] text-slate-400 truncate font-mono block">
                {pageLabel}
              </p>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {scoreLabel ? (
            <span className={`text-[10px] font-mono font-medium px-2 py-0.5 rounded bg-white/[0.06] border border-white/10 ${mutedText}`}>
              Retrieval {scoreLabel}
            </span>
          ) : null}

          {/* Page pager. Only shown when the citation spans more than one
              page -- a single-page citation has nothing to page through. */}
          {pages.length > 1 ? (
            <div className="flex items-center gap-1">
              <button
                type="button"
                onClick={() => goToPage(currentPageIndex - 1)}
                disabled={currentPageIndex <= 0}
                className="p-1 rounded-md text-slate-300 hover:text-white hover:bg-white/10 transition-colors disabled:opacity-30 disabled:cursor-not-allowed disabled:hover:bg-transparent"
                aria-label="Previous page"
              >
                <ChevronLeft className="w-4 h-4" />
              </button>
              <span className="text-[11px] font-mono text-slate-400 px-1 tabular-nums">
                p. {pages[currentPageIndex] ?? pages[0]} of {pages[pages.length - 1]}
              </span>
              <button
                type="button"
                onClick={() => goToPage(currentPageIndex + 1)}
                disabled={currentPageIndex >= pages.length - 1}
                className="p-1 rounded-md text-slate-300 hover:text-white hover:bg-white/10 transition-colors disabled:opacity-30 disabled:cursor-not-allowed disabled:hover:bg-transparent"
                aria-label="Next page"
              >
                <ChevronRight className="w-4 h-4" />
              </button>
            </div>
          ) : null}

          <button
            type="button"
            onClick={onClose}
            className="w-7 h-7 rounded-full flex items-center justify-center bg-white/[0.08] border border-white/10 hover:bg-white/15 transition-colors shrink-0"
            aria-label="Close passage"
          >
            <X className="w-3.5 h-3.5 text-slate-300" />
          </button>
        </div>
      </div>

      {/* ── Body ── */}
      <div className="flex-1 min-h-0 flex flex-col overflow-hidden bg-[#0f1016]">
        {/* Extracted passage — instant, no fetch needed. Always shown first so
            the user can read while the page image downloads in the background.
            It is capped and scrollable so it cannot push the page image off
            the panel. */}
        {passageText && (
          <div className="shrink-0 px-5 pt-4 pb-3 border-b border-white/10">
            <div className={`max-h-28 overflow-y-auto text-[13px] ${bodyText} leading-relaxed whitespace-pre-wrap`}>
              {passageText}
            </div>
            <p className={`mt-1.5 text-[11px] ${mutedText}`}>Extracted passage</p>
          </div>
        )}

        {/* While the blob downloads, show a spinner (passage text above, if any,
            stays readable). The download was already warmed when the message
            rendered, so this is usually a short wait or already cached. */}
        {loading && !blobUrl && (
          <div className="flex flex-col items-center justify-center h-full text-center gap-2">
            <div className="w-5 h-5 animate-spin text-violet-400">
              <svg className="animate-spin" fill="none" viewBox="0 0 24 24">
                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" />
              </svg>
            </div>
            <p className="text-xs text-gray-400">Loading page image…</p>
          </div>
        )}

        {/* Blob ready → render the cited pages. Exactly ONE page is in view at
            a time, filling the panel: the runway is a horizontal flex row
            whose children are pinned to the full runway width with
            `min-w-full` + `flex-shrink-0`, so the next page sits off-screen
            to the right instead of being squeezed into a cramped strip. */}
        {canRender && !loading ? (
          <div className="flex-1 min-h-0 overflow-y-auto">
            <div
              ref={runwayRef}
              className="flex flex-row items-start gap-0 overflow-x-auto overflow-y-hidden scroll-smooth snap-x snap-mandatory w-full"
              role="group"
              aria-label="Cited pages"
            >
              {pages.map((p) => (
                <div key={p} className="min-w-full w-full shrink-0 snap-start">
                  <PassagePage
                    pageNumber={p}
                    pageWidth={runwayWidth || 400}
                    cite={cite}
                    blobUrl={blobUrl}
                    dark={dark}
                  />
                </div>
              ))}
            </div>
          </div>
        ) : null}

        {/* Download failed (or no passage text at all). Only shown when we know
            there's nothing to render — not while the blob is still fetching. */}
        {!loading && !blobUrl && !canRender && error ? (
          <div className="flex flex-col items-center justify-center h-full text-center">
            <div className="max-w-md flex flex-col gap-2">
              <p className={`text-[11px] ${mutedText}`}>
                No extracted passage available for this citation.
              </p>
              {passageText && (
                <p className={`text-[11px] ${mutedText}`}>
                  Page image unavailable — showing extracted passage only.
                </p>
              )}
              {error && (
                <p className={`text-[11px] text-red-400 mt-2`}>{error}</p>
              )}
            </div>
          </div>
        ) : null}
      </div>

      {/* ── Footer ── */}
      <div className="px-5 py-3 border-t border-white/10 shrink-0 flex items-center justify-between gap-2">
        <div className={`flex items-center gap-1.5 text-[10px] font-mono text-slate-400`}>
          {cite.page_start != null ? `Page ${cite.page_start}` : 'Page —'}
          {cite.chunk_id ? ` · ${cite.chunk_id.slice(0, 8)}…` : null}
        </div>
        <button
          type="button"
          onClick={onClose}
          className="text-[11px] font-medium text-violet-400 hover:text-violet-300 hover:underline transition-colors"
        >
          Close passage
        </button>
      </div>
    </div>
  );
}
