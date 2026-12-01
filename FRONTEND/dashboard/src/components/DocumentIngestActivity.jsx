import React, { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, Check, Loader2 } from 'lucide-react';
import {
  DOCUMENT_INGEST_STAGES,
  isDocumentIngestComplete,
  isDocumentIngestActive,
  isDocumentIngestFailed,
  resolveDocumentIngestStage,
  resolveFailedStageIndex,
  resolveParsePageNumber,
  humanizeSeconds,
} from '../utils/documentConnection';
import { formatElapsedDuration, parseBackendTimestamp } from '../utils/timeFormatter';

/**
 * Plain-language view of what a document ingest is doing right now.
 *
 * The raw status is a status word plus a percentage, which tells a non-technical
 * user nothing: a 777-page PDF sits at "parsing · 20%" for half an hour and looks
 * broken. This renders the same facts as a short activity log — what has already
 * happened, what is happening, how long it has been going — so progress is visible
 * without reading the API.
 *
 * Every line is derived from state the backend actually reports (status, step,
 * timestamps, page counts). Nothing here is simulated; an unknown step shows what
 * the backend said rather than a guess.
 */

const STALL_WARN_SECONDS = 90;

/** Clock time (e.g. "14:03") from a backend timestamp, or null. */
function clockTime(value) {
  const date = parseBackendTimestamp(value);
  if (!date) return null;
  try {
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch {
    return null;
  }
}

/**
 * Live-ticking elapsed seconds. Anchors on the server's `created_at` so a client
 * clock that is wrong cannot invent a duration, and falls back to the server's own
 * `elapsed_seconds` when timestamps are missing.
 */
function useLiveElapsed({ createdAt, serverElapsed, enabled }) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!enabled) return undefined;
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [enabled]);

  return useMemo(() => {
    if (createdAt) {
      const label = formatElapsedDuration(createdAt, nowMs);
      if (label) return label;
    }
    if (serverElapsed == null) return null;
    return humanizeSeconds(serverElapsed);
  }, [createdAt, serverElapsed, nowMs]);
}

const TONE = {
  done: (dark) => (dark ? 'text-emerald-300' : 'text-emerald-600'),
  active: (dark) => (dark ? 'text-violet-300' : 'text-violet-600'),
  pending: (dark) => (dark ? 'text-gray-600' : 'text-gray-400'),
  warn: (dark) => (dark ? 'text-amber-300' : 'text-amber-600'),
  failed: (dark) => (dark ? 'text-red-300' : 'text-red-600'),
};

/**
 * One line per pipeline stage: done (checked), active (spinner), or still to come.
 * `detail` replaces the stage wording while that stage is the active one.
 */
function ActivityLine({ tone, label, detail, meta, dark, compact }) {
  const sizing = compact ? 'text-[11px]' : 'text-xs';
  return (
    <li className={`flex items-start gap-2 ${sizing} ${TONE[tone](dark)}`}>
      <span className="mt-[1px] shrink-0">
        {tone === 'done' ? (
          <Check className={compact ? 'w-3 h-3' : 'w-3.5 h-3.5'} />
        ) : tone === 'active' ? (
          <Loader2 className={`${compact ? 'w-3 h-3' : 'w-3.5 h-3.5'} animate-spin`} />
        ) : tone === 'failed' ? (
          <AlertTriangle className={compact ? 'w-3 h-3' : 'w-3.5 h-3.5'} />
        ) : (
          <span
            className={`inline-block ${compact ? 'w-1.5 h-1.5 mt-[3px]' : 'w-1.5 h-1.5 mt-[4px]'} rounded-full ${
              dark ? 'bg-white/20' : 'bg-gray-300'
            }`}
          />
        )}
      </span>
      <span className="min-w-0">
        <span className={tone === 'active' ? 'font-medium' : ''}>{detail || label}</span>
        {meta ? (
          <span className={dark ? 'text-gray-500' : 'text-gray-400'}> · {meta}</span>
        ) : null}
      </span>
    </li>
  );
}

const DocumentIngestActivity = ({
  status: statusProp,
  source,
  dark = true,
  compact = false,
  stallWarnSeconds = STALL_WARN_SECONDS,
  showLog = true,
}) => {
  const status = statusProp || source || {};
  const createdAt = status.created_at || null;
  const isActive = isDocumentIngestActive(status);
  const isComplete = isDocumentIngestComplete(status);
  const isFailed = isDocumentIngestFailed(status);

  const elapsedLabel = useLiveElapsed({
    createdAt,
    serverElapsed: status.elapsed_seconds,
    enabled: Boolean(isActive || isComplete),
  });

  const stage = resolveDocumentIngestStage(status);
  const percent = status.percent != null ? Math.min(100, Math.max(0, Number(status.percent))) : null;
  const displayPercent = isComplete ? 100 : percent;

  const totalPages = Number(status.pages_count);
  const isSingleFile = !Array.isArray(status.files) || status.files.length <= 1;
  const completedPages = status.completed_pages != null ? Number(status.completed_pages) : null;
  const pageNumber = isSingleFile
    ? (completedPages != null && Number.isFinite(completedPages)
        ? Math.min(totalPages, Math.max(0, completedPages))
        : resolveParsePageNumber(displayPercent, totalPages))
    : null;
  const hasPageData = stage.key === 'parsing' && pageNumber != null && !isComplete && !isFailed;

  // Where a failed run actually got to. -1 means it never reached a stage, so the log
  // shows the failure alone rather than ticking every stage done ahead of it.
  const failedAtIndex = isFailed
    ? resolveFailedStageIndex({ percent: status.percent, step: status.step })
    : -1;

  const stalled = isActive && status.stall_seconds != null
    && Number(status.stall_seconds) >= stallWarnSeconds;

  const timeInStep = humanizeSeconds(status.stall_seconds);

  // Where we are in the pipeline. A step the backend reports but we do not know
  // (a newer backend) still renders, appended at the end, rather than being hidden.
  const stages = stage.isKnown && stage.index >= 0
    ? DOCUMENT_INGEST_STAGES
    : [...DOCUMENT_INGEST_STAGES, { key: stage.key, human: stage.human || stage.label }];
  const activeIndex = stage.isKnown && stage.index >= 0
    ? stage.index
    : stages.length - 1;

  // The parse step is the one that takes minutes; say so on its own line.
  const detailFor = (key, fallback) => {
    if (isFailed && key === 'parsing') return stage.active;
    if (key !== stage.key) return fallback;
    if (hasPageData) return `Reading through the document — page ${pageNumber} of ${Math.round(totalPages)}`;
    return fallback;
  };

  if (!status.status && displayPercent == null) return null;

  return (
    <div className={compact ? 'space-y-1.5' : 'space-y-2'}>
      {/* Headline: what is happening, in words, with a live timer. */}
      <div className="flex items-center justify-between gap-2">
        <span className={`inline-flex items-center gap-1.5 ${compact ? 'text-[11px]' : 'text-xs'} ${
          isFailed ? TONE.failed(dark) : isComplete ? TONE.done(dark) : TONE.active(dark)
        }`}>
          {isActive ? <Loader2 className="w-3 h-3 animate-spin shrink-0" /> : null}
          {isFailed ? stage.active : isComplete ? 'Ready to answer questions' : (stage.human || stage.label)}
        </span>
        {elapsedLabel && !isFailed ? (
          <span className={`shrink-0 ${compact ? 'text-[10px]' : 'text-[11px]'} ${dark ? 'text-gray-500' : 'text-gray-400'}`}>
            {elapsedLabel}
          </span>
        ) : null}
      </div>

      {/* Bar: determinate once we have page counts, otherwise honestly indeterminate. */}
      {displayPercent != null ? (
        <div className="flex items-center gap-2">
          <div className={`relative flex-1 ${compact ? 'h-1.5' : 'h-2'} rounded-full overflow-hidden ${dark ? 'bg-white/10' : 'bg-gray-200'}`}>
            {isActive && stage.key === 'parsing' && !hasPageData ? (
              <div
                className={`absolute inset-y-0 w-1/3 rounded-full ${dark ? 'bg-violet-500/70' : 'bg-violet-500'} doc-ingest-indeterminate`}
                data-testid="ingest-indeterminate-bar"
              />
            ) : (
              <div
                className={`h-full rounded-full transition-all duration-500 ${
                  isComplete ? 'bg-emerald-500' : isFailed ? 'bg-red-500' : 'bg-violet-500'
                }`}
                style={{ width: `${displayPercent}%` }}
              />
            )}
          </div>
          <span className={`shrink-0 tabular-nums ${compact ? 'text-[10px]' : 'text-[11px]'} ${dark ? 'text-gray-400' : 'text-gray-500'}`}>
            {isActive && stage.key === 'parsing' && !hasPageData ? 'working' : `${displayPercent}%`}
          </span>
        </div>
      ) : null}

      {/* The activity log itself — worth showing only while work is happening. */}
      {showLog && (isActive || isFailed) ? (
        <ol className={`space-y-1 ${compact ? 'pt-0.5' : 'pt-1'}`}>
          {stages.map((s, index) => {
            if (isFailed) {
              // Completed work, then the stage the run died in, then nothing after it.
              // When percent is missing entirely the failure stands alone.
              if (failedAtIndex < 0) {
                return index === 0 ? (
                  <ActivityLine
                    key={s.key}
                    tone="failed"
                    label={stage.active}
                    detail={stage.active}
                    dark={dark}
                    compact={compact}
                  />
                ) : null;
              }
              const tone = index < failedAtIndex ? 'done' : index === failedAtIndex ? 'failed' : null;
              if (!tone) return null;
              return (
                <ActivityLine
                  key={s.key}
                  tone={tone}
                  label={s.human || s.key}
                  detail={tone === 'failed' ? stage.active : (s.human || s.key)}
                  meta={tone === 'failed' ? clockTime(status.updated_at) : null}
                  dark={dark}
                  compact={compact}
                />
              );
            }
            const tone = index < activeIndex ? 'done' : index === activeIndex ? 'active' : 'pending';
            const label = s.human || s.key;
            // Skip stages before "queued" bookkeeping noise; keep all real ones.
            const isCurrent = index === activeIndex;
            const meta = isCurrent && isActive && timeInStep ? `for ${timeInStep}` : null;
            return (
              <ActivityLine
                key={s.key}
                tone={tone}
                label={label}
                detail={detailFor(s.key, label)}
                meta={meta}
                dark={dark}
                compact={compact}
              />
            );
          })}
        </ol>
      ) : null}

      {/* Honest, calm note when a step is slow rather than broken. */}
      {stalled ? (
        <p className={`${compact ? 'text-[10px]' : 'text-[11px]'} ${TONE.warn(dark)} leading-relaxed`}>
          Taking longer than usual, but still working — large documents can take a while.
        </p>
      ) : null}

      {/* Failure explanation in the backend's own words (never hidden behind a label). */}
      {isFailed && status.error ? (
        <p className={`${compact ? 'text-[11px]' : 'text-xs'} ${TONE.failed(dark)} whitespace-pre-wrap break-words`}>
          {status.error}
        </p>
      ) : null}
    </div>
  );
};

export default DocumentIngestActivity;
