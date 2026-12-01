import React, { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, Check, CheckCircle, Loader2 } from 'lucide-react';
import {
  DOCUMENT_INGEST_STAGES,
  isDocumentIngestActive,
  isDocumentIngestComplete,
  isDocumentIngestFailed,
  normalizeIngestStatus,
  resolveDocumentIngestStage,
  resolveParsePageNumber,
} from '../utils/documentIntelligenceApi';
import { formatElapsedDuration } from '../utils/timeFormatter';

/** Default "this step looks slow" threshold, in seconds. */
const STALL_WARN_SECONDS = 90;

const statusTone = (s, dark) => {
  if (s === 'completed') return dark ? 'text-emerald-300' : 'text-emerald-600';
  if (s === 'failed') return dark ? 'text-red-300' : 'text-red-600';
  if (s === 'processing' || s === 'queued') return dark ? 'text-amber-300' : 'text-amber-600';
  return dark ? 'text-gray-400' : 'text-gray-500';
};

/**
 * Live ticking elapsed label.
 *
 * Prefers the server's `elapsed_seconds` but keeps counting locally between polls so
 * the timer visibly moves even while a long parse holds the request. Anchors on the
 * server-provided `created_at` (never a client start time) and re-syncs whenever a
 * fresh status arrives.
 */
function useElapsedLabel({ created_at: createdAt, elapsed_seconds: elapsedSeconds }) {
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    if (elapsedSeconds == null && !createdAt) return undefined;
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [elapsedSeconds, createdAt]);

  return useMemo(() => {
    if (createdAt) {
      // Pass the tick as the end time so the memo genuinely depends on it. Letting
      // formatElapsedDuration default to new Date() would leave nowMs an "unused"
      // dependency, and reading the clock inside a memo defeats its caching.
      const label = formatElapsedDuration(createdAt, nowMs);
      if (label) return label;
    }
    if (elapsedSeconds == null) return null;
    const secs = Math.max(0, Math.floor(Number(elapsedSeconds)));
    if (!Number.isFinite(secs)) return null;
    if (secs < 60) return `${secs}s`;
    const mins = Math.floor(secs / 60);
    const rem = secs % 60;
    return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
  }, [createdAt, elapsedSeconds, nowMs]);
}

function StageLadder({ activeKey, dark, compact }) {
  const activeIndex = DOCUMENT_INGEST_STAGES.findIndex((s) => s.key === activeKey);
  return (
    <ol className={`flex flex-wrap items-center gap-x-3 gap-y-1 ${compact ? 'text-[10px]' : 'text-[11px]'}`}>
      {DOCUMENT_INGEST_STAGES.map((stage, index) => {
        const isDone = activeIndex > -1 && index < activeIndex;
        const isActive = index === activeIndex;
        const tone = isDone
          ? (dark ? 'text-emerald-300' : 'text-emerald-600')
          : isActive
            ? (dark ? 'text-amber-300' : 'text-amber-600')
            : (dark ? 'text-gray-600' : 'text-gray-400');
        return (
          <li key={stage.key} className={`inline-flex items-center gap-1 ${tone}`}>
            {isDone ? (
              <Check className={compact ? 'w-2.5 h-2.5' : 'w-3 h-3'} />
            ) : isActive ? (
              <Loader2 className={`${compact ? 'w-2.5 h-2.5' : 'w-3 h-3'} animate-spin`} />
            ) : (
              <span
                className={`${compact ? 'w-1.5 h-1.5' : 'w-2 h-2'} rounded-full ${dark ? 'bg-white/20' : 'bg-gray-300'}`}
              />
            )}
            <span className={isActive ? 'font-medium' : ''}>{stage.label}</span>
          </li>
        );
      })}
    </ol>
  );
}

const DocumentIngestProgress = ({
  source,
  onRetry,
  busy = false,
  compact = false,
  showTiming = true,
  dark = true,
  stallWarnSeconds = STALL_WARN_SECONDS,
}) => {
  const status = normalizeIngestStatus(source, source);
  const elapsedLabel = useElapsedLabel(status);
  if (!status.status && status.percent == null) return null;

  const isComplete = isDocumentIngestComplete(status);
  const isActive = isDocumentIngestActive(status);
  const isFailed = isDocumentIngestFailed(status);
  const stage = resolveDocumentIngestStage(status);
  const percent = status.percent != null
    ? Math.min(100, Math.max(0, Number(status.percent)))
    : (isComplete ? 100 : null);
  const displayPercent = isComplete ? 100 : percent;

  // The parse stage is the one that can sit still for minutes. During it we show real
  // page progress when the worker has it, and an indeterminate bar when it does not —
  // never a percentage that cannot move.
  const isParsing = stage.key === 'parsing';
  const totalPages = Number(status.pages_count);
  // Only trust pages_count when it belongs to the document this status describes.
  const isSingleFile = !Array.isArray(status.files) || status.files.length <= 1;
  const pageNumber = isSingleFile ? resolveParsePageNumber(displayPercent, totalPages) : null;
  const hasPageData = isParsing && pageNumber != null && displayPercent != null && displayPercent < 50;
  const isIndeterminate = isActive && isParsing && !hasPageData && !isComplete;

  const stalled = isActive && !isComplete
    && status.stall_seconds != null
    && Number(status.stall_seconds) >= stallWarnSeconds;

  const timingParts = status.timing ? [
    status.timing.queue_wait_seconds != null && `queue ${status.timing.queue_wait_seconds}s`,
    status.timing.download_seconds != null && `download ${status.timing.download_seconds}s`,
    status.timing.parse_seconds != null && `parse ${status.timing.parse_seconds}s`,
    status.timing.chunk_seconds != null && `chunk ${status.timing.chunk_seconds}s`,
    status.timing.index_seconds != null && `index ${status.timing.index_seconds}s`,
    status.timing.total_seconds != null && `total ${status.timing.total_seconds}s`,
    status.timing.peak_rss_mb != null && `rss ${status.timing.peak_rss_mb}MB`,
    status.timing.failure_kind && `kind ${status.timing.failure_kind}`,
  ].filter(Boolean) : [];

  return (
    <div className={compact ? 'space-y-2' : 'space-y-3'}>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className={`${compact ? 'text-xs' : 'text-sm'} ${statusTone(status.status, dark)}`}>
            {status.status || 'unknown'}
            {stage.isKnown && status.step ? ` · ${stage.label.toLowerCase()}` : (status.step ? ` · ${status.step}` : '')}
            {status.chunk_count != null ? ` · ${status.chunk_count} chunks` : ''}
          </div>
        </div>
        {isFailed && typeof onRetry === 'function' ? (
          <button
            type="button"
            disabled={busy}
            onClick={onRetry}
            className={dark
              ? 'px-2.5 py-1 text-xs rounded-md border border-[#383838] text-gray-200 hover:bg-white/5 disabled:opacity-50'
              : 'px-2.5 py-1 text-xs rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50'}
          >
            Retry
          </button>
        ) : null}
      </div>

      {(isActive || isComplete || displayPercent != null) && (
        <div>
          <div className={`flex justify-between gap-2 ${compact ? 'text-[10px]' : 'text-xs'} ${dark ? 'text-gray-400' : 'text-gray-500'} mb-1`}>
            <span className="truncate">
              {isActive ? stage.active : 'Ingest progress'}
              {isActive && elapsedLabel ? ` · ${elapsedLabel} elapsed` : ''}
            </span>
            <span className="shrink-0">
              {isIndeterminate ? (hasPageData ? '' : '—') : (displayPercent != null ? `${displayPercent}%` : '—')}
            </span>
          </div>
          <div className={`relative ${compact ? 'h-1.5' : 'h-2'} rounded-full overflow-hidden ${dark ? 'bg-white/10' : 'bg-gray-200'}`}>
            {isIndeterminate ? (
              <div
                className={`absolute inset-y-0 w-1/3 rounded-full ${dark ? 'bg-violet-500/70' : 'bg-violet-500'} doc-ingest-indeterminate`}
                data-testid="ingest-indeterminate-bar"
              />
            ) : (
              <div
                className={`h-full rounded-full transition-all duration-500 ${
                  isComplete ? 'bg-emerald-500' : isFailed ? 'bg-red-500' : 'bg-violet-500'
                }`}
                style={{
                  width: `${displayPercent != null ? displayPercent : isActive ? 8 : 0}%`,
                }}
              />
            )}
          </div>
          {isParsing && hasPageData ? (
            <p className={`mt-1 ${compact ? 'text-[10px]' : 'text-[11px]'} ${dark ? 'text-gray-500' : 'text-gray-500'}`}>
              Parsing page {pageNumber} of {Math.round(totalPages)}
            </p>
          ) : null}
        </div>
      )}

      {isActive ? (
        <div className={`inline-flex items-center gap-1.5 ${compact ? 'text-[11px]' : 'text-sm'} ${statusTone('processing', dark)}`}>
          <Loader2 className={`${compact ? 'w-3' : 'w-3.5'} h-3.5 animate-spin`} />
          {stage.active}
        </div>
      ) : null}

      {isActive ? <StageLadder activeKey={stage.key} dark={dark} compact={compact} /> : null}

      {stalled ? (
        <div className={`flex items-start gap-2 ${compact ? 'text-[11px]' : 'text-xs'} ${dark ? 'text-amber-300' : 'text-amber-600'}`}>
          <AlertTriangle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          <span>
            No progress update for {Math.floor(Number(status.stall_seconds) / 60) >= 1
              ? `${Math.floor(Number(status.stall_seconds) / 60)} min`
              : `${Math.round(Number(status.stall_seconds))}s`} — still running.
          </span>
        </div>
      ) : null}

      {isComplete ? (
        <div className={`inline-flex items-center gap-1.5 ${compact ? 'text-[11px]' : 'text-sm'} ${dark ? 'text-emerald-300' : 'text-emerald-600'}`}>
          <CheckCircle className={`${compact ? 'w-3' : 'w-4'} h-4`} />
          Ready — {Array.isArray(status.files) && status.files.length > 1
            ? `${status.files.length} documents indexed`
            : 'document indexed'}
        </div>
      ) : null}

      {Array.isArray(status.files) && status.files.length > 0 ? (
        <ul className={`${compact ? 'space-y-1.5' : 'space-y-2'} pt-1`}>
          {status.files.map((file, index) => {
            const fileComplete = file.status === 'completed';
            const fileFailed = file.status === 'failed';
            const fileStage = resolveDocumentIngestStage(file);
            const filePercent = file.percent != null
              ? Math.min(100, Math.max(0, Number(file.percent)))
              : (fileComplete ? 100 : null);
            const rowClass = dark
              ? (fileFailed
                ? 'border-red-500/30 bg-red-500/10'
                : fileComplete
                  ? 'border-white/10 bg-[#26272B]'
                  : 'border-[#2D2D2D] bg-[#1a1b1f]')
              : (fileFailed
                ? 'border-red-200 bg-red-50'
                : fileComplete
                  ? 'border-emerald-200 bg-emerald-50/60'
                  : 'border-gray-200 bg-white');
            return (
              <li
                key={file.ingest_job_id || `${file.filename}-${index}`}
                className={`rounded-md border ${compact ? 'px-2 py-1.5' : 'px-3 py-2'} ${rowClass}`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className={`${compact ? 'text-[11px]' : 'text-xs'} font-medium truncate ${dark ? 'text-gray-100' : 'text-gray-800'}`}>
                    {file.filename || `Document ${index + 1}`}
                  </span>
                  <span className={`${compact ? 'text-[10px]' : 'text-[11px]'} ${statusTone(file.status, dark)} shrink-0`}>
                    {file.status || 'queued'}
                    {filePercent != null ? ` · ${filePercent}%` : ''}
                  </span>
                </div>
                {file.step && file.step !== file.status ? (
                  <p className={`${compact ? 'text-[10px]' : 'text-[11px]'} ${dark ? 'text-gray-500' : 'text-gray-500'} mt-0.5 truncate`}>
                    {fileStage.label}
                    {file.step !== fileStage.key ? ` · ${file.step}` : ''}
                  </p>
                ) : null}
                {filePercent != null ? (
                  <div className={`${compact ? 'h-1 mt-1' : 'h-1.5 mt-1.5'} rounded-full overflow-hidden ${dark ? 'bg-white/10' : 'bg-gray-200'}`}>
                    <div
                      className={`h-full rounded-full ${
                        fileComplete ? 'bg-emerald-500' : fileFailed ? 'bg-red-500' : 'bg-violet-500'
                      }`}
                      style={{ width: `${filePercent}%` }}
                    />
                  </div>
                ) : null}
                {file.error ? (
                  <p className={`${compact ? 'text-[10px]' : 'text-[11px]'} ${dark ? 'text-red-300' : 'text-red-600'} mt-1 whitespace-pre-wrap`}>
                    {file.error}
                  </p>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}

      {status.error ? (
        <div className={`flex items-start gap-2 ${compact ? 'text-[11px]' : 'text-sm'} ${dark ? 'text-red-300' : 'text-red-600'} whitespace-pre-wrap`}>
          <AlertTriangle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          {status.error}
        </div>
      ) : null}

      {/* Stage timings. Worth showing in compact layouts too — that is where the screen
          is used during a long index, and hiding it there is why it looked frozen. */}
      {showTiming && timingParts.length > 0 ? (
        <div className={`${compact ? 'text-[10px]' : 'text-[11px]'} leading-relaxed ${dark ? 'text-gray-500' : 'text-gray-500'}`}>
          {timingParts.join(' · ')}
        </div>
      ) : null}
    </div>
  );
};

export default DocumentIngestProgress;
