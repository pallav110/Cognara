import React, { useEffect, useMemo, useState, useCallback } from 'react';
import {
  Loader2,
  RefreshCw,
  AlertTriangle,
  CheckCircle,
  XCircle,
  Table2,
  FileWarning,
  ChevronDown,
  ChevronRight,
  Play,
} from 'lucide-react';
import {
  useTriggerFileParseMutation,
  useRefreshFileMetadataMutation,
  useGetFileParseStatusQuery,
  useGetFileSheetsQuery,
  useGetDetectedFileTablesQuery,
  useGetFileWarningsQuery,
  usePostFileQueryPreviewMutation,
} from '../store/api/connectionsApi';

const statusRaw = (d) =>
  String(d?.status ?? d?.parse_status ?? '').toLowerCase();

const isTerminalParse = (d) => {
  if (!d) return false;
  const s = statusRaw(d);
  if (['completed', 'complete', 'success', 'succeeded', 'done', 'failed', 'error', 'failure'].includes(s)) {
    return true;
  }
  const err = d?.error_summary ?? d?.error ?? d?.message;
  if (err && String(err).trim()) return true;
  return false;
};

const isFailedParse = (d) => {
  if (!d) return false;
  const s = statusRaw(d);
  if (['failed', 'error', 'failure'].includes(s)) return true;
  if (d?.error_summary || d?.error) return true;
  return false;
};

const pct = (n) => (typeof n === 'number' && !Number.isNaN(n) ? `${Math.round(n * 100) / 100}%` : '—');

/** Backend may return A1 strings or structured range objects — React cannot render plain objects as text. */
const formatDisplayCell = (value) => {
  if (value == null || value === '') return '—';
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  if (typeof value === 'object') {
    if (Array.isArray(value)) {
      return value.map(formatDisplayCell).join(', ');
    }
    const sr = value.start_row ?? value.startRow;
    const er = value.end_row ?? value.endRow;
    const sc = value.start_col ?? value.startCol;
    const ec = value.end_col ?? value.endCol;
    if (sr != null && er != null && sc != null && ec != null) {
      return `rows ${sr}–${er}, cols ${sc}–${ec}`;
    }
    try {
      return JSON.stringify(value);
    } catch {
      return '—';
    }
  }
  return String(value);
};

const FileIngestionReview = ({ connectionId, onBack, onDone, savedSummary }) => {
  const [expandedTables, setExpandedTables] = useState({});
  const [previewSql, setPreviewSql] = useState('SELECT 1');
  const [previewResult, setPreviewResult] = useState(null);
  const [previewError, setPreviewError] = useState('');
  /** Stops RTK polling once we have a terminal parse status (avoid referencing parse data inside query options). */
  const [parsePollingDone, setParsePollingDone] = useState(false);
  /**
   * A parse that could not be *started* used to be swallowed by an empty
   * catch, so the panel spun on "Starting…" forever with no error. The
   * status poll may also never leave `not_started`, so the user had no way
   * to tell that the parse had failed.
   */
  const [parseStartError, setParseStartError] = useState('');

  const [triggerParse, { isLoading: isParsing }] = useTriggerFileParseMutation();
  const [refreshFiles, { isLoading: isRefreshing }] = useRefreshFileMetadataMutation();
  const [runPreview, { isLoading: isPreviewLoading }] = usePostFileQueryPreviewMutation();

  const {
    data: parseStatus,
    error: parseStatusError,
    refetch: refetchParseStatus,
  } = useGetFileParseStatusQuery(connectionId, {
    skip: !connectionId,
    pollingInterval: connectionId && !parsePollingDone ? 1500 : 0,
  });

  useEffect(() => {
    setParsePollingDone(false);
  }, [connectionId]);

  useEffect(() => {
    if (parseStatus && isTerminalParse(parseStatus)) {
      setParsePollingDone(true);
    }
  }, [parseStatus]);

  const terminalSuccess = useMemo(
    () => parseStatus && isTerminalParse(parseStatus) && !isFailedParse(parseStatus),
    [parseStatus]
  );

  const { data: sheetsData, refetch: refetchSheets } = useGetFileSheetsQuery(connectionId, {
    skip: !connectionId || !terminalSuccess,
  });

  const { data: tablesData, refetch: refetchTables } = useGetDetectedFileTablesQuery(connectionId, {
    skip: !connectionId || !terminalSuccess,
  });

  const { data: warningsData, refetch: refetchWarnings } = useGetFileWarningsQuery(connectionId, {
    skip: !connectionId || !terminalSuccess,
  });

  const runInitialParse = useCallback(async () => {
    if (!connectionId) return;
    try {
      setParseStartError('');
      await triggerParse(connectionId).unwrap();
      await refetchParseStatus();
    } catch (err) {
      setParseStartError(
        err?.data?.detail
          || err?.message
          || 'Failed to start the parse. Please try again.',
      );
    }
  }, [connectionId, triggerParse, refetchParseStatus]);

  useEffect(() => {
    if (!connectionId) return;
    runInitialParse();
  }, [connectionId, runInitialParse]);

  const handleRefreshMetadata = async () => {
    if (!connectionId) return;
    setParsePollingDone(false);
    try {
      await refreshFiles(connectionId).unwrap();
      await triggerParse(connectionId).unwrap();
      await refetchParseStatus();
      if (terminalSuccess) {
        await refetchSheets();
        await refetchTables();
        await refetchWarnings();
      }
    } catch (err) {
      setParseStartError(
        err?.data?.detail
          || err?.message
          || 'Failed to refresh the file metadata. Please try again.',
      );
    }
  };

  const sheets = sheetsData?.sheets ?? sheetsData?.data ?? (Array.isArray(sheetsData) ? sheetsData : []);
  const tables = tablesData?.tables ?? tablesData?.data ?? (Array.isArray(tablesData) ? tablesData : []);
  const warnings = warningsData?.warnings ?? warningsData?.data ?? (Array.isArray(warningsData) ? warningsData : []);

  const handlePreviewRun = async () => {
    if (!connectionId || !previewSql.trim()) return;
    setPreviewError('');
    setPreviewResult(null);
    try {
      const res = await runPreview({ connectionId, sql: previewSql.trim() }).unwrap();
      setPreviewResult(res);
    } catch (err) {
      setPreviewError(err?.data?.detail || err?.message || 'Query failed');
    }
  };

  const requiresReview =
    parseStatus?.requires_review === true ||
    parseStatus?.requiresReview === true;

  return (
    <div className="flex-1 bg-white">
      <div className="mx-auto p-8 max-w-4xl">
        <div className="mb-6">
          <h2 className="text-2xl font-bold text-gray-900 mb-2">File ingestion</h2>
          <p className="text-sm text-gray-500">
            We scan your file for sheets and tables, then you can approve tables for chat and dashboards (same as database
            sources).
          </p>
          {savedSummary && (
            <p className="text-xs text-gray-600 mt-2">
              Saved: <span className="font-medium">{savedSummary}</span>
            </p>
          )}
        </div>

        {/* Parse status */}
        <div className="mb-6 p-4 border border-gray-200 rounded-lg bg-gray-50">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              {(isParsing ||
                (connectionId && !parsePollingDone && !isTerminalParse(parseStatus))) && (
                <Loader2 className="w-5 h-5 text-blue-600 animate-spin" />
              )}
              {parseStatus && isTerminalParse(parseStatus) && !isFailedParse(parseStatus) && (
                <CheckCircle className="w-5 h-5 text-green-600" />
              )}
              {isFailedParse(parseStatus) && <XCircle className="w-5 h-5 text-red-600" />}
              <span className="font-medium text-gray-900">Parse status</span>
              <span className="text-sm text-gray-600">
                {parseStartError
                  ? 'Could not start parse'
                  : parseStatus
                    ? statusRaw(parseStatus) || 'unknown'
                    : parseStatusError
                      ? 'Could not load status'
                      : 'Starting…'}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={handleRefreshMetadata}
                disabled={isRefreshing || isParsing}
                className="inline-flex items-center px-3 py-1.5 text-sm border border-gray-300 rounded-md hover:bg-white disabled:opacity-50"
              >
                <RefreshCw className={`w-4 h-4 mr-1.5 ${isRefreshing ? 'animate-spin' : ''}`} />
                Re-parse file
              </button>
            </div>
          </div>

          {parseStatus && (
            <dl className="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-1 text-xs text-gray-700">
              {parseStatus.parser_version != null && (
                <>
                  <dt className="text-gray-500">Parser version</dt>
                  <dd>{String(parseStatus.parser_version ?? parseStatus.parserVersion)}</dd>
                </>
              )}
              {(parseStatus.confidence != null || parseStatus.confidence_score != null) && (
                <>
                  <dt className="text-gray-500">Confidence</dt>
                  <dd>{pct(parseStatus.confidence ?? parseStatus.confidence_score)}</dd>
                </>
              )}
              <dt className="text-gray-500">Requires review</dt>
              <dd>{requiresReview ? 'Yes' : 'No'}</dd>
              {(parseStatus.warning_count != null || parseStatus.warningCount != null) && (
                <>
                  <dt className="text-gray-500">Warnings</dt>
                  <dd>{parseStatus.warning_count ?? parseStatus.warningCount}</dd>
                </>
              )}
              {(parseStatus.last_parsed_at || parseStatus.lastParsedAt) && (
                <>
                  <dt className="text-gray-500">Last parsed</dt>
                  <dd>{String(parseStatus.last_parsed_at ?? parseStatus.lastParsedAt)}</dd>
                </>
              )}
              {(parseStatus.last_refresh_at || parseStatus.lastRefreshAt) && (
                <>
                  <dt className="text-gray-500">Last refresh</dt>
                  <dd>{String(parseStatus.last_refresh_at ?? parseStatus.lastRefreshAt)}</dd>
                </>
              )}
            </dl>
          )}

          {(parseStatus?.error_summary || parseStatus?.error) && (
            <p className="mt-3 text-sm text-red-700 flex items-start gap-2">
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              <span>{String(parseStatus.error_summary || parseStatus.error)}</span>
            </p>
          )}
          {parseStatusError && (
            <p className="mt-3 text-sm text-red-700">
              {parseStatusError?.data?.detail || parseStatusError?.message || 'Failed to load parse status'}
            </p>
          )}
          {parseStartError && (
            <p className="mt-3 text-sm text-red-700 flex items-start gap-2">
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              <span>{parseStartError}</span>
            </p>
          )}
        </div>

        {requiresReview && (
          <div className="mb-4 p-3 bg-amber-50 border border-amber-200 rounded-md text-sm text-amber-900 flex gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <span>Parser flagged this file for review. Check warnings and detected tables before using in analytics.</span>
          </div>
        )}

        {/* Warnings */}
        {terminalSuccess && warnings.length > 0 && (
          <div className="mb-6">
            <h3 className="text-sm font-semibold text-gray-900 mb-2 flex items-center gap-2">
              <FileWarning className="w-4 h-4" />
              Warnings
            </h3>
            <ul className="space-y-2">
              {warnings.map((w, i) => {
                const level = String(w?.severity ?? w?.level ?? 'warning').toLowerCase();
                const isErr = level === 'error';
                return (
                  <li
                    key={w?.id ?? i}
                    className={`text-sm p-3 rounded-md border ${
                      isErr ? 'bg-red-50 border-red-200 text-red-900' : 'bg-amber-50 border-amber-200 text-amber-900'
                    }`}
                  >
                    <span className="font-medium capitalize">{level}</span>
                    {w?.message || w?.detail || w?.text ? `: ${w.message || w.detail || w.text}` : ''}
                  </li>
                );
              })}
            </ul>
          </div>
        )}

        {/* Sheets */}
        {terminalSuccess && (
          <div className="mb-6">
            <h3 className="text-sm font-semibold text-gray-900 mb-2 flex items-center gap-2">
              <Table2 className="w-4 h-4" />
              Sheets
            </h3>
            {sheets.length === 0 ? (
              <p className="text-sm text-gray-500">No sheet metadata yet.</p>
            ) : (
              <div className="overflow-x-auto border border-gray-200 rounded-md">
                <table className="min-w-full text-sm">
                  <thead className="bg-gray-50 text-left">
                    <tr>
                      <th className="px-3 py-2 font-medium text-gray-700">Name</th>
                      <th className="px-3 py-2 font-medium text-gray-700">Range</th>
                      <th className="px-3 py-2 font-medium text-gray-700">Tables</th>
                      <th className="px-3 py-2 font-medium text-gray-700">Confidence</th>
                    </tr>
                  </thead>
                  <tbody>
                    {sheets.map((s, idx) => (
                      <tr key={s.sheet_name ?? s.name ?? idx} className="border-t border-gray-100">
                        <td className="px-3 py-2">{s.sheet_name ?? s.name ?? '—'}</td>
                        <td className="px-3 py-2 text-gray-600">
                          {formatDisplayCell(s.used_range ?? s.range)}
                        </td>
                        <td className="px-3 py-2">{s.detected_table_count ?? s.table_count ?? '—'}</td>
                        <td className="px-3 py-2">{pct(s.confidence ?? s.confidence_score)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}

        {/* Detected tables */}
        {terminalSuccess && (
          <div className="mb-6">
            <h3 className="text-sm font-semibold text-gray-900 mb-2">Detected tables</h3>
            {tables.length === 0 ? (
              <p className="text-sm text-gray-500">No tables detected. Try re-parsing or check the file layout.</p>
            ) : (
              <div className="space-y-2">
                {tables.map((t, idx) => {
                  const key = t.table_name ?? t.name ?? String(idx);
                  const open = expandedTables[key];
                  const cols = t.columns ?? t.column_list ?? [];
                  return (
                    <div key={key} className="border border-gray-200 rounded-md overflow-hidden">
                      <button
                        type="button"
                        className="w-full flex items-center justify-between px-3 py-2 bg-white hover:bg-gray-50 text-left"
                        onClick={() =>
                          setExpandedTables((prev) => ({
                            ...prev,
                            [key]: !prev[key],
                          }))
                        }
                      >
                        <span className="font-medium text-gray-900">{key}</span>
                        <span className="flex items-center gap-2 text-xs text-gray-500">
                          {t.sheet_name && <span>{t.sheet_name}</span>}
                          {open ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
                        </span>
                      </button>
                      {open && (
                        <div className="px-3 pb-3 pt-0 text-xs text-gray-700 border-t border-gray-100 bg-gray-50">
                          <p className="mt-2">
                            <span className="text-gray-500">Range:</span>{' '}
                            {formatDisplayCell(t.range ?? t.table_range)}
                          </p>
                          <p>
                            <span className="text-gray-500">Header row:</span>{' '}
                            {t.header_row_index ?? t.header_row ?? '—'}
                          </p>
                          <p>
                            <span className="text-gray-500">Confidence:</span>{' '}
                            {pct(t.confidence ?? t.confidence_score)}
                          </p>
                          {cols.length > 0 && (
                            <div className="mt-2 overflow-x-auto">
                              <table className="min-w-full text-xs border border-gray-200 rounded bg-white">
                                <thead>
                                  <tr className="bg-gray-100">
                                    <th className="px-2 py-1 text-left">Query name</th>
                                    <th className="px-2 py-1 text-left">Source header</th>
                                    <th className="px-2 py-1 text-left">Type</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {cols.map((c, ci) => (
                                    <tr key={ci} className="border-t border-gray-100">
                                      <td className="px-2 py-1">{c.name ?? c.column_name ?? '—'}</td>
                                      <td className="px-2 py-1 text-gray-600">
                                        {formatDisplayCell(c.source_header_value ?? c.source_header)}
                                      </td>
                                      <td className="px-2 py-1">{c.type ?? c.inferred_type ?? '—'}</td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}

        {/* Optional SQL preview */}
        {terminalSuccess && (
          <div className="mb-8 p-4 border border-dashed border-gray-300 rounded-lg bg-white">
            <h3 className="text-sm font-semibold text-gray-900 mb-2">Preview query (optional)</h3>
            <p className="text-xs text-gray-500 mb-2">
              Read-only SQL against detected table names. For debugging — use chat/reports for normal analysis.
            </p>
            <textarea
              value={previewSql}
              onChange={(e) => setPreviewSql(e.target.value)}
              className="w-full font-mono text-xs px-3 py-2 border border-gray-300 rounded-md min-h-[80px]"
              placeholder="SELECT * FROM ..."
            />
            <div className="mt-2 flex items-center gap-2">
              <button
                type="button"
                onClick={handlePreviewRun}
                disabled={isPreviewLoading}
                className="inline-flex items-center px-3 py-1.5 text-sm bg-gray-900 text-white rounded-md hover:bg-gray-800 disabled:opacity-50"
              >
                {isPreviewLoading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4 mr-1" />}
                Run
              </button>
              {previewError && <span className="text-sm text-red-600">{previewError}</span>}
            </div>
            {previewResult != null && (
              <pre className="mt-3 text-xs bg-gray-900 text-gray-100 p-3 rounded-md overflow-x-auto max-h-64">
                {JSON.stringify(previewResult, null, 2)}
              </pre>
            )}
          </div>
        )}

        <div className="flex justify-between pt-2 border-t border-gray-200">
          <button
            type="button"
            onClick={onBack}
            className="px-4 py-2 text-gray-600 hover:text-gray-800 border border-gray-300 rounded-md hover:bg-gray-50"
          >
            Back
          </button>
          <button
            type="button"
            onClick={onDone}
            className="px-6 py-2 rounded-md bg-blue-600 text-white hover:bg-blue-700"
          >
            Done — choose tables in settings
          </button>
        </div>
        <p className="text-xs text-gray-500 mt-4">
          Next: open this connection in Settings → use table recommendations to approve which detected tables are used for
          chat and dashboards.
        </p>
      </div>
    </div>
  );
};

export default FileIngestionReview;
