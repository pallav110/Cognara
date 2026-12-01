import React, { useEffect, useState } from 'react';
import { Image as ImageIcon, ChevronLeft, ChevronRight, AlertTriangle, Maximize2 } from 'lucide-react';
import { fetchFigureBlobUrl } from '../utils/figureBlobCache';
import { figurePageLabel, normalizeFigures } from '../utils/documentFigures';

/**
 * DocumentFigures — the pictures that belong with a document answer.
 *
 * "Show me the diagram" used to produce a paragraph of prose and no diagram,
 * which reads as a dead end: the reader asked to *see* something. This
 * component puts the picture next to the answer.
 *
 * The image is fetched with an authenticated request and rendered from a blob
 * URL the component owns. It is deliberately NOT rendered as markdown image
 * syntax: `react-markdown`'s `defaultUrlTransform` blocks `data:` and `blob:`
 * URLs, and inlining a base64 PNG into the answer text would bloat every
 * stored message.
 *
 * Props:
 *   figures    — the figure records (raw or already normalized)
 *   onOpenPdf  — (figure) => void, opens the document at the figure's page
 */
export default function DocumentFigures({ figures, onOpenPdf = null }) {
  const list = React.useMemo(() => normalizeFigures(figures), [figures]);
  const [activeIndex, setActiveIndex] = useState(0);
  const [blobUrl, setBlobUrl] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);

  const active = list[activeIndex] || null;

  // Fetch the active figure. The blob URL's lifetime belongs to the cache,
  // not to this component: the cache hands the same URL to every component
  // that shows the same figure, and revoking it here would break them all.
  useEffect(() => {
    if (!active?.url) {
      setBlobUrl(null);
      setError(null);
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchFigureBlobUrl(active.url)
      .then((url) => {
        if (cancelled) return;
        setBlobUrl(url);
        setLoading(false);
      })
      .catch((err) => {
        if (cancelled) return;
        setBlobUrl(null);
        setError(err?.message || 'The figure could not be loaded.');
        setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [active?.url]);

  // Keep the selection inside the list when the answer changes.
  useEffect(() => {
    setActiveIndex((idx) => (idx < list.length ? idx : 0));
  }, [list.length]);

  if (!list.length) return null;

  const pageLabel = figurePageLabel(active);
  const caption = active?.caption || active?.heading || '';
  const description = active?.description || '';
  const canPage = list.length > 1;

  return (
    <div className="mt-3 flex flex-col gap-2" data-testid="document-figures">
      <div className="flex items-center gap-2 text-[11px] font-medium text-gray-400">
        <ImageIcon className="w-3.5 h-3.5 text-violet-400" aria-hidden="true" />
        <span>
          {list.length === 1 ? '1 figure from this document' : `${list.length} figures from this document`}
        </span>
        {active?.filename ? (
          <span className="text-gray-500 truncate" title={active.filename}>
            · {active.filename}
          </span>
        ) : null}
      </div>

      <div className="rounded-xl border border-white/10 bg-[#121319] overflow-hidden">
        <div className="relative bg-[#0b0c10] flex items-center justify-center min-h-[140px]">
          {loading && !blobUrl ? (
            <div className="py-10 text-[12px] text-gray-500">Loading figure…</div>
          ) : null}

          {error ? (
            <div className="py-10 px-4 flex flex-col items-center gap-1.5 text-center">
              <AlertTriangle className="w-4 h-4 text-amber-400" aria-hidden="true" />
              <span className="text-[12px] text-gray-400">{error}</span>
            </div>
          ) : null}

          {blobUrl && !error ? (
            <img
              src={blobUrl}
              alt={caption || description || 'Figure from the document'}
              className="max-w-full h-auto object-contain"
              style={{ maxHeight: '420px' }}
              loading="lazy"
            />
          ) : null}

          {canPage ? (
            <>
              <button
                type="button"
                onClick={() => setActiveIndex((i) => (i - 1 + list.length) % list.length)}
                aria-label="Previous figure"
                className="absolute left-2 top-1/2 -translate-y-1/2 p-1.5 rounded-full bg-black/50 border border-white/10 text-gray-200 hover:bg-black/70 transition-colors"
              >
                <ChevronLeft className="w-4 h-4" />
              </button>
              <button
                type="button"
                onClick={() => setActiveIndex((i) => (i + 1) % list.length)}
                aria-label="Next figure"
                className="absolute right-2 top-1/2 -translate-y-1/2 p-1.5 rounded-full bg-black/50 border border-white/10 text-gray-200 hover:bg-black/70 transition-colors"
              >
                <ChevronRight className="w-4 h-4" />
              </button>
            </>
          ) : null}
        </div>

        {(caption || description || pageLabel) ? (
          <div className="px-3.5 py-2.5 border-t border-white/10 flex items-start justify-between gap-3">
            <div className="min-w-0">
              {caption ? (
                <p className="text-[12px] font-medium text-gray-200 truncate" title={caption}>
                  {caption}
                </p>
              ) : null}
              {description ? (
                <p className="text-[11px] text-gray-400 leading-relaxed line-clamp-3 mt-0.5">
                  {description}
                </p>
              ) : null}
            </div>
            <div className="flex items-center gap-2 shrink-0">
              {pageLabel ? (
                <span className="px-1.5 py-0.5 rounded text-[10px] bg-white/[0.06] text-violet-300/90 font-mono">
                  {pageLabel}
                </span>
              ) : null}
              {onOpenPdf && active?.connection_id ? (
                <button
                  type="button"
                  onClick={() => onOpenPdf(active)}
                  title="Open the document at this figure"
                  aria-label="Open the document at this figure"
                  className="p-1 rounded bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 text-gray-300 hover:text-white transition-colors"
                >
                  <Maximize2 className="w-3 h-3" />
                </button>
              ) : null}
            </div>
          </div>
        ) : null}

        {canPage ? (
          <div className="px-3.5 py-1.5 border-t border-white/10 flex items-center justify-center gap-1.5">
            {list.map((f, i) => (
              <button
                key={f.figure_id}
                type="button"
                onClick={() => setActiveIndex(i)}
                aria-label={`Show figure ${i + 1}`}
                aria-current={i === activeIndex}
                className={`w-1.5 h-1.5 rounded-full transition-colors ${
                  i === activeIndex ? 'bg-violet-400' : 'bg-white/20 hover:bg-white/40'
                }`}
              />
            ))}
          </div>
        ) : null}
      </div>
    </div>
  );
}
