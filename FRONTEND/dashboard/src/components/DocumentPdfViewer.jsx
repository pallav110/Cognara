import React, { useEffect, useRef, useState, useCallback } from 'react';
import { createPortal } from 'react-dom';
import {
  Loader2,
  AlertTriangle,
  FileText,
  Eye,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  ZoomIn,
  ZoomOut,
  Maximize2,
  Minimize2,
  ExternalLink,
  RotateCw,
  X,
  Search,
  Quote,
  Download,
} from 'lucide-react';
import { Document, Page, pdfjs } from 'react-pdf';
import 'react-pdf/dist/Page/TextLayer.css';
import 'react-pdf/dist/Page/AnnotationLayer.css';
import { fetchDocumentPdfBlob, getCachedDocumentPdfBlob } from '../utils/pdfBlobCache';
import {
  highlightRectsFromStoredGeometry,
  matchTextLayer,
  mergeLineRects,
} from '../utils/pdfHighlight';
import { passagesForPage } from '../utils/documentCitations';
import { fileExtension, isPdf, isTextFile } from '../utils/documentTypes';

// Match static worker served directly from public/
pdfjs.GlobalWorkerOptions.workerSrc = '/pdf.worker.min.mjs';

const DEFAULT_PAGE_WIDTH = 520;
const MODAL_PAGE_WIDTH = 800;
// Below this the page stops shrinking and the scroll box scrolls horizontally
// instead: text rendered narrower than this is not readable, so a horizontal
// scroll is the honest outcome rather than an illegible thumbnail.
const MIN_PAGE_WIDTH = 240;
const ZOOM_STEP = 0.15;
const MIN_ZOOM = 0.5;
const MAX_ZOOM = 2.5;

/**
 * DocumentPdfViewer
 *
 * The document surface behind every citation. Works for PDF (react-pdf),
 * text files (Markdown / CSV / TXT) and offers a download fallback for
 * binary office formats (DOCX / XLSX / PPTX) that react-pdf cannot render.
 *
 * Load state is explicit and finite:
 *
 *   idle -> (user asks, or a citation arrives) -> loading -> ready
 *                                                   \-> error (retry / cancel)
 *
 * `loading` can never outlive the request: the fetch has its own timeout in
 * `pdfBlobCache`, and `finally` clears it whatever happens. A document that is
 * already cached goes straight to `ready` with no second download.
 *
 * Highlighting paints the region the citation actually points at:
 *   1. stored block geometry (exact), else
 *   2. the page's real text layer (measured), else
 *   3. a labeled excerpt beside the page and no rectangle at all.
 *
 * Props:
 *   connectionId    - document connection id (used to fetch the document)
 *   filename        - display name for the document
 *   completedPages  - 1-based page currently being parsed (ingest status)
 *   totalPages      - total page count (ingest status pages_count)
 *   dark            - light/dark theme variant
 *   pageWidth       - default width in px
 *   initialPage     - page to open (1-based)
 *   citation        - normalized citation to highlight (see utils/documentCitations)
 *   navigation      - { requestId, page, citation } — a fresh click, even on the same page
 *   autoOpen        - start loading immediately instead of waiting for the button
 *   onPageChange    - (page) => void, fired when the reader turns a page
 */
const DocumentPdfViewer = ({
  connectionId,
  filename = 'Document',
  completedPages = null,
  totalPages = null,
  dark = true,
  pageWidth = DEFAULT_PAGE_WIDTH,
  initialPage = null,
  citation = null,
  navigation = null,
  autoOpen = false,
  onPageChange = null,
}) => {
  // ── Load lifecycle ────────────────────────────────────────────────────
  const [requested, setRequested] = useState(autoOpen || Boolean(navigation));
  const [blobUrl, setBlobUrl] = useState(() => getCachedDocumentPdfBlob(connectionId));
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [numPages, setPdfPages] = useState(totalPages || null);
  const [reloadNonce, setReloadNonce] = useState(0);

  // ── Navigation / chrome ───────────────────────────────────────────────
  const [pageNumber, setPageNumber] = useState(1);
  const [pageInput, setPageInput] = useState('1');
  const [zoom, setZoom] = useState(1.0);
  const [rotation, setRotation] = useState(0);
  const [autoFollow, setAutoFollow] = useState(true);
  const [isExpanded, setIsExpanded] = useState(false);
  const [isSearchOpen, setIsSearchOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');

  // ── Highlight state ──────────────────────────────────────────────────
  const [highlightRects, setHighlightRects] = useState([]);
  const [highlightKind, setHighlightKind] = useState('none');
  const [pageViewport, setPageViewport] = useState(null);
  const [showExcerpt, setShowExcerpt] = useState(false);
  // Text-content state for Markdown / CSV / TXT documents (fetched once).
  const [textContent, setTextContent] = useState(null);
  const [textFetched, setTextFetched] = useState(false);
  // Bumped on every citation click so a second click on the same page still
  // repaints, without duplicating rects.
  const [highlightNonce, setHighlightNonce] = useState(0);

  const containerRef = useRef(null);
  const modalContainerRef = useRef(null);
  const pageWrapRef = useRef(null);
  const modalPageWrapRef = useRef(null);
  const activeCitationRef = useRef(null);
  const lastNavIdRef = useRef(null);

  const total = numPages || totalPages || 0;
  const ext = fileExtension(filename);

  // ── Fetch text content for Markdown / CSV / TXT documents (once per blob) ─
  useEffect(() => {
    if (!isTextFile(filename) || !blobUrl || textFetched) return;
    let active = true;
    fetch(blobUrl)
      .then((res) => res.text())
      .then((text) => {
        if (!active) return;
        setTextContent(text);
        setTextFetched(true);
      })
      .catch(() => {
        if (!active) return;
        setTextFetched(true);
      });
    return () => { active = false; };
  }, [blobUrl, filename, textFetched]);

  // ── Fetch the document blob (once per connection, cached across mounts) ─
  useEffect(() => {
    if (!requested || !connectionId) return undefined;

    const cached = getCachedDocumentPdfBlob(connectionId);
    if (cached) {
      setBlobUrl(cached);
      setLoading(false);
      setError(null);
      return undefined;
    }

    let active = true;
    setLoading(true);
    setError(null);

    fetchDocumentPdfBlob(connectionId)
      .then((url) => {
        if (!active) return;
        setBlobUrl(url);
      })
      .catch((err) => {
        if (!active) return;
        setError(err?.message || 'Failed to load document preview.');
      })
      .finally(() => {
        // `finally` runs even when the component unmounted mid-flight, but the
        // guard keeps us from setting state on an unmounted tree.
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, [requested, connectionId, reloadNonce]);

  // Opening the viewer is a user-visible action; if a citation arrives for a
  // different document the viewer must load that one, not keep the old blob.
  const lastConnectionRef = useRef(connectionId);
  useEffect(() => {
    if (lastConnectionRef.current === connectionId) return;
    lastConnectionRef.current = connectionId;
    setBlobUrl(getCachedDocumentPdfBlob(connectionId) || null);
  }, [connectionId]);

  const onDocumentLoadSuccess = useCallback(({ numPages: loadedPages }) => {
    setPdfPages(loadedPages);
    setPageNumber((curr) => {
      // A pending citation navigation wins over the default opening page.
      const requested = navigation?.page ?? initialPage;
      const desired = Number(requested) > 0 ? Math.floor(Number(requested)) : curr;
      const initial = Math.min(Math.max(1, desired), loadedPages);
      setPageInput(String(initial));
      return initial;
    });
  }, [initialPage, navigation]);

  const onPageLoadSuccess = useCallback((page) => {
    // The unscaled viewport gives the page's real size in PDF points, which is
    // the unit stored bboxes are expressed in. Our own rotate prop is applied
    // on top of the page's own rotation, so the viewport must include both.
    const totalRotation = ((Number(page?.rotate) || 0) + rotation) % 360;
    const viewport = page?.getViewport?.({ scale: 1, rotation: totalRotation });
    if (viewport) {
      setPageViewport({
        width: viewport.width,
        height: viewport.height,
        rotation: totalRotation,
      });
    }
  }, [rotation]);

  // Page geometry differs from page to page; never paint against the previous
  // page's viewport while the new one is still loading.
  useEffect(() => {
    setPageViewport(null);
  }, [pageNumber]);

  // ── Follow ingest progress ────────────────────────────────────────────
  useEffect(() => {
    if (!autoFollow || completedPages == null || completedPages <= 0) return;
    const target = Math.floor(completedPages);
    const clamped = numPages ? Math.min(target, numPages) : target;
    setPageNumber(clamped);
    setPageInput(String(clamped));
  }, [completedPages, autoFollow, numPages]);

  // ── Navigation from a citation ────────────────────────────────────────
  // `navigation.requestId` is fresh per click, so re-clicking the same citation
  // re-runs this and re-paints the highlight without duplicating it.
  useEffect(() => {
    if (!navigation) return;
    const reqId = navigation.requestId || `${navigation.page ?? 1}`;
    if (lastNavIdRef.current === reqId) return;
    lastNavIdRef.current = reqId;
    activeCitationRef.current = navigation.citation || citation || null;
    setRequested(true);
    setAutoFollow(false);
    setHighlightNonce((n) => n + 1);
    const desiredPage = Number(navigation.page) > 0 ? Math.floor(Number(navigation.page)) : 1;
    const clamped = total > 0 ? Math.min(desiredPage, total) : desiredPage;
    setPageNumber(clamped);
    setPageInput(String(clamped));
  }, [navigation, citation, total]);

  // A citation supplied without a navigation request (e.g. restored from a
  // saved message) still highlights, but must not fight the reader's paging.
  // Clearing the prop must also clear the highlight — a stale passage from the
  // previous citation would otherwise stay painted on the page.
  useEffect(() => {
    if (navigation) return;
    activeCitationRef.current = citation || null;
  }, [citation, navigation]);

  // ── Compute highlights for the page on screen ─────────────────────────
  // Fullscreen and inline never mount at the same time, so whichever ref is
  // live is the only page that exists — never measure a hidden tree.
  const activePageWrap = () => (isExpanded ? modalPageWrapRef.current : pageWrapRef.current);
  const activeScrollBox = () => (isExpanded ? modalContainerRef.current : containerRef.current);

  // `pageWidth` is the *desired* width. On a narrow drawer (a phone, or the
  // side panel dragged small) a fixed 400px page would overflow its scroll box
  // and the citation highlight would sit off-screen, so the render width is
  // capped to the space actually available. Measured, not guessed: the value
  // starts at the requested width and is corrected after the first layout.
  const [availableWidth, setAvailableWidth] = useState(0);
  useEffect(() => {
    const box = isExpanded ? modalContainerRef.current : containerRef.current;
    if (!box || typeof ResizeObserver === 'undefined') return undefined;
    const measure = () => setAvailableWidth(Math.max(0, Math.floor(box.clientWidth)));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    return () => observer.disconnect();
  }, [requested, isExpanded, blobUrl]);
  // The scroll box carries p-3 (12px) / sm:p-5 (20px) of horizontal padding.
  const horizontalPadding = 40;
  const fittedPageWidth = availableWidth
    ? Math.max(MIN_PAGE_WIDTH, Math.min(pageWidth, availableWidth - horizontalPadding))
    : pageWidth;
  const effectivePageWidth = isExpanded ? MODAL_PAGE_WIDTH : fittedPageWidth;

  useEffect(() => {
    const active = activeCitationRef.current;
    if (!active) {
      setHighlightRects([]);
      setHighlightKind('none');
      setShowExcerpt(false);
      return undefined;
    }

    const passages = passagesForPage(active, pageNumber);
    const hadStoredGeometry = passages.some(
      (p) => p?.bbox || (p?.blocks || []).some((b) => b?.bbox)
    );
    const passageText = passages.map((p) => p.text).filter(Boolean).join('\n').trim()
      || active.quote
      || '';

    // Level 1 — stored boxes. They describe the page in its unrotated
    // orientation, so a rotated view must fall through to measurement.
    if (hadStoredGeometry && rotation % 360 === 0) {
      // The page's real point size arrives with react-pdf's load event; wait
      // for it rather than flashing a measured highlight and then replacing it.
      if (!pageViewport) return undefined;
      const renderedWidth = Math.round(effectivePageWidth * zoom);
      const rects = highlightRectsFromStoredGeometry(passages, {
        renderedWidth,
        renderedHeight: (renderedWidth / pageViewport.width) * pageViewport.height,
        pageWidth: pageViewport.width,
        pageHeight: pageViewport.height,
      });
      if (rects.length) {
        setHighlightRects(rects);
        setHighlightKind('stored');
        setShowExcerpt(false);
        return undefined;
      }
      // Geometry existed but produced no usable rects — fall through.
    }

    // Level 2 — measure the real text layer. It renders asynchronously after
    // the canvas, so retry briefly instead of concluding on the first frame.
    let cancelled = false;
    let attempts = 0;
    let timer = null;
    const tryTextLayer = () => {
      if (cancelled) return;
      const wrap = activePageWrap();
      const layer = wrap?.querySelector('.react-pdf__Page__textContent');
      const rects = layer && passageText
        ? mergeLineRects(matchTextLayer(layer, wrap, passageText))
        : [];
      if (rects.length) {
        setHighlightRects(rects);
        setHighlightKind('text');
        setShowExcerpt(false);
        return;
      }
      attempts += 1;
      if (attempts < 12) {
        timer = setTimeout(tryTextLayer, 120);
        return;
      }
      // Level 3 — no rectangle at all; show the excerpt and say it is unpinned.
      setHighlightRects([]);
      setHighlightKind(passageText ? 'excerpt' : 'none');
      setShowExcerpt(Boolean(passageText));
    };
    tryTextLayer();

    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pageNumber, pageViewport, fittedPageWidth, zoom, rotation, citation, navigation, blobUrl, isExpanded, highlightNonce]);

  // Keep the highlight visible: bring the first rect into view inside the
  // viewer's own scroll box (the page wrapper itself never scrolls).
  useEffect(() => {
    if (!highlightRects.length) return;
    const wrap = activePageWrap();
    const box = activeScrollBox();
    if (!wrap || !box) return;
    const wrapBox = wrap.getBoundingClientRect();
    const boxBox = box.getBoundingClientRect();
    // Offset of the page wrapper inside the scroll box's scrollable content.
    const wrapOffset = wrapBox.top - boxBox.top + box.scrollTop;
    const targetTop = wrapOffset + highlightRects[0].top - box.clientHeight / 3;
    box.scrollTo({ top: Math.max(0, targetTop), behavior: 'smooth' });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [highlightRects, isExpanded]);

  // ── Paging ────────────────────────────────────────────────────────────
  const goToPage = useCallback((num, userAction = true) => {
    const validTotal = total > 0 ? total : 999999;
    const clamped = Math.max(1, Math.min(num, validTotal));
    setPageNumber(clamped);
    setPageInput(String(clamped));
    if (userAction) setAutoFollow(false);
    if (onPageChange) onPageChange(clamped);
  }, [total, onPageChange]);

  const handlePrev = useCallback(() => goToPage(pageNumber - 1), [goToPage, pageNumber]);
  const handleNext = useCallback(() => goToPage(pageNumber + 1), [goToPage, pageNumber]);
  const handleFirst = useCallback(() => goToPage(1), [goToPage]);
  const handleLast = useCallback(() => {
    if (total > 0) goToPage(total);
  }, [goToPage, total]);

  const handlePageInputSubmit = (e) => {
    e.preventDefault();
    const parsed = parseInt(pageInput, 10);
    if (!Number.isNaN(parsed)) goToPage(parsed);
    else setPageInput(String(pageNumber));
  };

  // ── Zoom ──────────────────────────────────────────────────────────────
  const handleZoomIn = useCallback(() => setZoom((z) => Math.min(MAX_ZOOM, +(z + ZOOM_STEP).toFixed(2))), []);
  const handleZoomOut = useCallback(() => setZoom((z) => Math.max(MIN_ZOOM, +(z - ZOOM_STEP).toFixed(2))), []);
  const handleResetZoom = useCallback(() => setZoom(1.0), []);
  const handleRotate = useCallback(() => setRotation((r) => (r + 90) % 360), []);

  // ── Keyboard ──────────────────────────────────────────────────────────
  useEffect(() => {
    if (!isExpanded) return undefined;
    const onKey = (e) => {
      if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
      if (e.key === 'ArrowLeft' || e.key === 'k') handlePrev();
      else if (e.key === 'ArrowRight' || e.key === 'j') handleNext();
      else if (e.key === 'Escape') setIsExpanded(false);
      else if (e.key === '+' || e.key === '=') handleZoomIn();
      else if (e.key === '-') handleZoomOut();
      else if (e.key === '0') handleResetZoom();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [isExpanded, handlePrev, handleNext, handleZoomIn, handleZoomOut, handleResetZoom]);

  const retry = () => {
    setError(null);
    setBlobUrl(null);
    setRequested(true);
    setReloadNonce((n) => n + 1);
  };

  const isParsingActive = completedPages != null && completedPages > 0 && (!total || completedPages < total);
  const canFollowParsing = isParsingActive && (!autoFollow || pageNumber !== Math.floor(completedPages));

  // Theme tokens
  const panelBg = dark ? 'bg-[#121319]' : 'bg-gray-50';
  const panelBorder = dark ? 'border-white/10' : 'border-gray-200';
  const controlBg = dark ? 'bg-white/[0.05] hover:bg-white/[0.1] text-gray-200' : 'bg-gray-100 hover:bg-gray-200 text-gray-700';
  const mutedText = dark ? 'text-gray-400' : 'text-gray-500';

  // ── 1. IDLE: PREVIEW BUTTON ───────────────────────────────────────────
  if (!requested) {
    return (
      <div className="mt-2" data-testid="document-pdf-viewer">
        <button
          type="button"
          onClick={() => setRequested(true)}
          className={`w-full flex items-center justify-center gap-2 py-2 px-3.5 rounded-lg border text-xs font-medium transition-all shadow-sm ${
            dark
              ? 'border-white/10 bg-[#16171d] hover:bg-white/[0.08] hover:border-violet-500/40 text-gray-200'
              : 'border-gray-200 bg-white hover:bg-gray-50 hover:border-violet-400 text-gray-700'
          }`}
        >
          <Eye className="w-3.5 h-3.5 text-violet-400" />
          <span>Preview document</span>
          {isPdf(filename) && totalPages && (
            <span className="text-[11px] px-1.5 py-0.2 rounded bg-white/10 font-mono text-gray-300">
              {totalPages} pages
            </span>
          )}
        </button>
      </div>
    );
  }

  // ── 2. LOADING ────────────────────────────────────────────────────────
  if (loading && !blobUrl) {
    return (
      <div
        className={`mt-2 p-6 rounded-xl border ${panelBorder} ${panelBg} flex flex-col items-center justify-center gap-2 text-center`}
        data-testid="document-pdf-viewer"
      >
        <Loader2 className="w-5 h-5 animate-spin text-violet-400" />
        <p className="text-xs font-medium text-gray-200">Loading document preview…</p>
        <p className={`text-[11px] ${mutedText}`}>Fetching the file once; it stays cached afterwards.</p>
      </div>
    );
  }

  // ── 3. ERROR ──────────────────────────────────────────────────────────
  if (error) {
    return (
      <div className="mt-2 p-3.5 rounded-xl border border-red-500/30 bg-red-500/10 flex items-start gap-3" data-testid="document-pdf-viewer">
        <AlertTriangle className="w-4 h-4 text-red-400 shrink-0 mt-0.5" />
        <div className="flex-1 min-w-0">
          <p className="text-xs font-medium text-red-300">Could not load preview</p>
          <p className="text-[11px] text-red-300/80 mt-0.5">{error}</p>
          <div className="mt-2 flex items-center gap-2">
            <button
              type="button"
              onClick={retry}
              className="text-[11px] px-2.5 py-1 rounded bg-red-500/20 text-red-200 hover:bg-red-500/30 transition-colors"
            >
              Retry
            </button>
            <button
              type="button"
              onClick={() => setRequested(false)}
              className="text-[11px] text-gray-400 hover:text-white"
            >
              Cancel
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (!blobUrl) return null;

  // ── TOOLBAR ───────────────────────────────────────────────────────────
  const renderToolbar = (isModal = false) => (
    <div className={`flex flex-wrap items-center justify-between gap-2 px-3 py-2 border-b ${panelBorder} bg-[#161720]`}>
      <div className="flex items-center gap-2 min-w-0">
        <FileText className="w-3.5 h-3.5 text-violet-400 shrink-0" />
        <span className="text-xs font-semibold text-gray-200 truncate max-w-[160px] sm:max-w-[240px]" title={filename}>
          {filename}
        </span>
        {canFollowParsing && (
          <button
            type="button"
            onClick={() => {
              setAutoFollow(true);
              if (completedPages) goToPage(Math.floor(completedPages), false);
            }}
            className="flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-violet-500/20 text-violet-300 border border-violet-500/30 hover:bg-violet-500/30 transition-colors animate-pulse"
            title="Jump to the page currently being parsed by the indexer"
          >
            <span className="w-1.5 h-1.5 rounded-full bg-violet-400" />
            <span>Follow parsing (p.{Math.floor(completedPages)})</span>
          </button>
        )}
      </div>

      <div className="flex items-center gap-1">
        <button
          type="button"
          onClick={handleFirst}
          disabled={pageNumber <= 1}
          className={`p-1 rounded ${controlBg} disabled:opacity-30 disabled:pointer-events-none`}
          title="First page"
          aria-label="First page"
        >
          <ChevronsLeft className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={handlePrev}
          disabled={pageNumber <= 1}
          className={`p-1 rounded ${controlBg} disabled:opacity-30 disabled:pointer-events-none`}
          title="Previous page (Left arrow)"
          aria-label="Previous page"
        >
          <ChevronLeft className="w-3.5 h-3.5" />
        </button>

        <form onSubmit={handlePageInputSubmit} className="flex items-center gap-1 mx-1">
          <input
            type="text"
            value={pageInput}
            onChange={(e) => setPageInput(e.target.value)}
            onBlur={() => {
              const p = parseInt(pageInput, 10);
              if (!Number.isNaN(p)) goToPage(p);
              else setPageInput(String(pageNumber));
            }}
            className="w-10 text-center text-xs py-0.5 px-1 bg-black/40 border border-white/15 rounded text-white font-mono focus:border-violet-500 focus:outline-none"
            aria-label="Current page number"
          />
          <span className="text-[11px] text-gray-400 font-mono">
            / {total > 0 ? total : '—'}
          </span>
        </form>

        <button
          type="button"
          onClick={handleNext}
          disabled={total > 0 && pageNumber >= total}
          className={`p-1 rounded ${controlBg} disabled:opacity-30 disabled:pointer-events-none`}
          title="Next page (Right arrow)"
          aria-label="Next page"
        >
          <ChevronRight className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={handleLast}
          disabled={total <= 0 || pageNumber >= total}
          className={`p-1 rounded ${controlBg} disabled:opacity-30 disabled:pointer-events-none`}
          title="Last page"
          aria-label="Last page"
        >
          <ChevronsRight className="w-3.5 h-3.5" />
        </button>
      </div>

      <div className="flex items-center gap-1">
        <button
          type="button"
          onClick={() => setIsSearchOpen((v) => !v)}
          className={`p-1 rounded ${controlBg} ${isSearchOpen ? 'text-violet-300' : ''}`}
          title="Search this document"
          aria-label="Search this document"
          aria-pressed={isSearchOpen}
        >
          <Search className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={handleZoomOut}
          disabled={zoom <= MIN_ZOOM}
          className={`p-1 rounded ${controlBg} disabled:opacity-30`}
          title="Zoom out (-)"
          aria-label="Zoom out"
        >
          <ZoomOut className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={handleResetZoom}
          className={`px-1.5 py-0.5 rounded text-[11px] font-mono ${controlBg}`}
          title="Reset zoom (0)"
        >
          {Math.round(zoom * 100)}%
        </button>
        <button
          type="button"
          onClick={handleZoomIn}
          disabled={zoom >= MAX_ZOOM}
          className={`p-1 rounded ${controlBg} disabled:opacity-30`}
          title="Zoom in (+)"
          aria-label="Zoom in"
        >
          <ZoomIn className="w-3.5 h-3.5" />
        </button>

        <button
          type="button"
          onClick={handleRotate}
          className={`p-1 rounded ${controlBg}`}
          title="Rotate clockwise"
          aria-label="Rotate"
        >
          <RotateCw className="w-3.5 h-3.5" />
        </button>

        <a
          href={blobUrl}
          target="_blank"
          rel="noopener noreferrer"
          className={`p-1 rounded ${controlBg}`}
          title="Open in new browser tab"
          aria-label="Open in new tab"
        >
          <ExternalLink className="w-3.5 h-3.5" />
        </a>

        {!isModal ? (
          <button
            type="button"
            onClick={() => setIsExpanded(true)}
            className={`p-1 rounded ${controlBg} text-violet-300 hover:text-white`}
            title="Expand to fullscreen viewer"
            aria-label="Fullscreen"
          >
            <Maximize2 className="w-3.5 h-3.5" />
          </button>
        ) : (
          <button
            type="button"
            onClick={() => setIsExpanded(false)}
            className={`p-1 rounded ${controlBg} text-gray-300 hover:text-white`}
            title="Exit fullscreen (Esc)"
            aria-label="Exit fullscreen"
          >
            <Minimize2 className="w-3.5 h-3.5" />
          </button>
        )

        }

        <button
          type="button"
          onClick={() => {
            if (isModal) setIsExpanded(false);
            else setRequested(false);
          }}
          className="p-1 rounded text-gray-400 hover:text-white hover:bg-white/10"
          title="Close preview"
          aria-label="Close"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>
    </div>
  );

  // ── HIGHLIGHT OVERLAY ─────────────────────────────────────────────────
  const highlightStatusCopy = (() => {
    if (highlightKind === 'stored') return 'Exact passage location';
    if (highlightKind === 'text') return 'Passage located in the page text';
    if (highlightKind === 'excerpt') return 'Passage text — position could not be pinned';
    return '';
  })();

  const renderHighlightOverlay = (width) => (
    <>
      {highlightKind !== 'none' && highlightStatusCopy && (
        <div className="absolute top-2 right-2 z-20 flex items-center gap-1.5 px-2 py-1 rounded-md bg-[#121319]/90 border border-white/15 text-[10px] text-gray-300 backdrop-blur-sm pointer-events-none" data-testid="highlight-status" data-highlight-kind={highlightKind}>
          <span
            className={`w-1.5 h-1.5 rounded-full ${
              highlightKind === 'excerpt' ? 'bg-amber-400' : 'bg-violet-400'
            }`}
          />
          {highlightStatusCopy}
        </div>
      )}
      {highlightRects.map((rect, i) => (
        <div
          key={`hl-${i}-${rect.kind || 'r'}`}
          aria-hidden="true"
          data-highlight-rect={rect.kind || 'rect'}
          data-rect-left={Math.round(rect.left)}
          data-rect-top={Math.round(rect.top)}
          data-rect-width={Math.round(rect.width)}
          data-rect-height={Math.round(rect.height)}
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
      {showExcerpt && highlightKind === 'excerpt' && (
        <div
          className="absolute bottom-2 left-2 right-2 z-20 rounded-lg border border-amber-400/30 bg-[#1a1b22]/95 backdrop-blur-sm p-2.5 text-[11px] text-gray-200 max-h-[40%] overflow-auto"
          style={{ maxWidth: `${Math.max(220, width - 16)}px` }}
        >
          <div className="flex items-center gap-1.5 text-amber-300 mb-1">
            <Quote className="w-3 h-3" />
            <span className="font-medium">Cited passage</span>
            <span className="text-[10px] text-gray-400">(not pinned on the page)</span>
          </div>
          <p className="italic leading-relaxed text-gray-300 line-clamp-6">
            {String(activeCitationRef.current?.quote || '').slice(0, 600)}
          </p>
        </div>
      )}
    </>
  );

  // ── PAGE ──────────────────────────────────────────────────────────────
  // One page is rendered at a time, on demand. That is what keeps a 777-page
  // PDF from freezing the chat: opening at page 247 costs one page, not 777.
  const renderPdfContent = (targetWidth, containerRefTarget, pageWrapRefTarget, maxHeightClass) => {
    const renderedWidth = Math.round(targetWidth * zoom);
    return (
      <div
        ref={containerRefTarget}
        className={`overflow-auto flex items-start justify-center p-3 sm:p-5 bg-[#0d0e12] ${maxHeightClass} transition-all`}
      >
        <Document
          file={blobUrl}
          onLoadSuccess={onDocumentLoadSuccess}
          // `suspense={false}` is load-bearing: react-pdf defaults suspense
          // to true, which throws a promise and unwinds to the nearest
          // <Suspense> boundary. The app's only boundary is the route-level
          // one, so opening this viewer replaced the whole app with a
          // full-screen spinner and remounted the tree. The local `loading`
          // slot below covers the wait instead.
          suspense={false}
          loading={
            <div className="p-8 flex flex-col items-center gap-2 text-xs text-gray-400">
              <Loader2 className="w-5 h-5 animate-spin text-violet-400" />
              <span>Parsing PDF document…</span>
            </div>
          }
          error={
            <div className="p-4 text-xs text-red-400 text-center">
              Error rendering PDF file. The file may be corrupt or protected.
            </div>
          }
        >
          <div
            ref={pageWrapRefTarget}
            className="relative shadow-2xl rounded-lg border border-white/10 bg-white"
            style={{ width: renderedWidth }}
          >
            {isParsingActive && Math.floor(completedPages) === pageNumber && (
              <div className="absolute top-2 left-2 z-20 flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-violet-600/90 text-white text-[11px] font-semibold shadow-lg backdrop-blur-sm pointer-events-none">
                <span className="w-2 h-2 rounded-full bg-white animate-ping" />
                <span>Indexer reading this page</span>
              </div>
            )}
            <Page
              pageNumber={pageNumber}
              width={renderedWidth}
              rotate={rotation}
              renderTextLayer
              renderAnnotationLayer
              suspense={false}
              onLoadSuccess={onPageLoadSuccess}
              loading={
                <div
                  className="flex items-center justify-center bg-gray-900/60 text-xs text-gray-400"
                  style={{ width: renderedWidth, height: renderedWidth * 1.3 }}
                >
                  <Loader2 className="w-4 h-4 animate-spin text-violet-400 mr-2" />
                  Loading page {pageNumber}…
                </div>
              }
            />
            {/* Overlay is clipped by the page wrapper, not the scroll box. */}
            <div
              className="absolute inset-0 pointer-events-none overflow-hidden"
              aria-hidden="true"
            >
              {renderHighlightOverlay(renderedWidth)}
            </div>
          </div>
        </Document>
      </div>
    );
  };

  /** Render a text-based document (Markdown / CSV / TXT) fetched once. */

  const renderTextContent = () => {
    const escaped = String(textContent || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
    return (
      <div className="flex-1 min-h-0 overflow-auto p-4 bg-[#0d0e12]">
        <pre className="text-xs sm:text-sm font-mono text-gray-300 leading-relaxed whitespace-pre-wrap break-words">
          {escaped || '—'}
        </pre>
      </div>
    );
  };

  /** Render a fallback for binary office formats (DOCX / XLSX / PPTX). */
  const renderBinaryFallback = () => (
    <div className="flex flex-col items-center justify-center p-8 bg-[#0d0e12] rounded-xl border border-white/10 text-center">
      <FileText className="w-10 h-10 text-violet-400 mb-2" />
      <p className="text-sm font-medium text-gray-200 mb-1">{filename}</p>
      <p className="text-[11px] text-gray-500 mb-4">
        Preview not available for {ext.toUpperCase()} files — download to open in your app.
      </p>
      {blobUrl && (
        <a
          href={blobUrl}
          download={filename}
          target="_blank"
          rel="noopener noreferrer"
          className="text-xs font-medium text-violet-400 hover:text-violet-300 underline"
        >
          <Download className="w-3 h-3 mr-1" />
          Download {filename}
        </a>
      )}
    </div>
  );

  const searchBar = isSearchOpen ? (
    <div className={`flex items-center gap-2 px-3 py-2 border-b ${panelBorder} bg-[#0f1016]`}>
      <Search className="w-3.5 h-3.5 text-violet-400 shrink-0" />
      <input
        type="text"
        value={searchQuery}
        onChange={(e) => setSearchQuery(e.target.value)}
        placeholder="Search in document (use your browser's find for full-text)"
        className="flex-1 text-xs py-1 px-2 bg-black/40 border border-white/15 rounded text-white placeholder-gray-500 focus:border-violet-500 focus:outline-none"
        aria-label="Search in document"
      />
      <button
        type="button"
        onClick={() => { setIsSearchOpen(false); setSearchQuery(''); }}
        className="p-1 rounded text-gray-400 hover:text-white hover:bg-white/10"
        aria-label="Close search"
      >
        <X className="w-3.5 h-3.5" />
      </button>
    </div>
  ) : null;

  return (
    <>
      <div
        className={`flex flex-col rounded-xl border ${panelBorder} overflow-hidden shadow-lg ${panelBg} h-full`}
        data-testid="document-pdf-viewer"
      >
        {renderToolbar(false)}
        {searchBar}
        {isPdf(filename)
          ? renderPdfContent(fittedPageWidth, containerRef, pageWrapRef, 'flex-1 min-h-0')
          : isTextFile(filename)
            ? renderTextContent()
            : renderBinaryFallback()}
      </div>

      {isExpanded &&
        isPdf(filename) &&
        createPortal(
          <div
            className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/80 backdrop-blur-md p-2 sm:p-6 animate-in fade-in duration-150"
            onClick={() => setIsExpanded(false)}
            role="presentation"
          >
            <div
              role="dialog"
              aria-modal="true"
              aria-label="Expanded PDF Viewer"
              // Marks the fullscreen layer so the parent drawer's Escape handler
              // can leave the event to this layer instead of closing the panel.
              data-pdf-expanded="true"
              className="bg-[#121319] border border-white/15 rounded-2xl shadow-2xl w-full max-w-6xl h-[95vh] flex flex-col overflow-hidden"
              onClick={(e) => e.stopPropagation()}
            >
              {renderToolbar(true)}
              {renderPdfContent(MODAL_PAGE_WIDTH, modalContainerRef, modalPageWrapRef, 'flex-1 h-full')}
            </div>
          </div>,
          document.body
        )}
    </>
  );
};

export default DocumentPdfViewer;
