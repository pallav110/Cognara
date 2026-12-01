import React, { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, CheckCircle, FileText, Loader2, RefreshCw } from 'lucide-react';
import { useGetConnectionsQuery } from '../store/api/connectionsApi';
import {
  useGetFeedbackConnectionSummaryQuery,
  useRebuildFeedbackConnectionSummaryMutation,
} from '../store/api/adminKnowledgeHealthApi';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const POLL_MS = 3000;
const POLL_CAP_MS = 90000;

const STATUS_STYLE = {
  ready: {
    label: 'Ready',
    color: '#34d399',
    bg: 'rgba(52,211,153,0.12)',
    border: 'rgba(52,211,153,0.3)',
  },
  pending: {
    label: 'Building',
    color: '#fbbf24',
    bg: 'rgba(251,191,36,0.12)',
    border: 'rgba(251,191,36,0.3)',
  },
  failed: {
    label: 'Failed',
    color: '#f87171',
    bg: 'rgba(248,113,113,0.12)',
    border: 'rgba(248,113,113,0.3)',
  },
  none: {
    label: 'Empty',
    color: 'var(--muted-text)',
    bg: 'var(--hover-bg)',
    border: 'var(--border-color)',
  },
};

function apiDetailMessage(err, fallback) {
  const detail = err?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg);
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
    return detail.message;
  }
  return err?.error || fallback;
}

function formatUpdated(value) {
  if (!value) return null;
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString();
}

/**
 * Admin read-only viewer for the connection-level feedback summary
 * (long-tail rollup of all live accepted rules).
 */
const FeedbackConnectionSummaryPanel = ({ companyCode = '' }) => {
  const [connectionId, setConnectionId] = useState('');
  const [toast, setToast] = useState('');
  const [errorMsg, setErrorMsg] = useState('');
  const [forcePoll, setForcePoll] = useState(false);

  const { data: connectionsRaw = EMPTY_ARRAY, isLoading: connectionsLoading } = useGetConnectionsQuery();
  const connections = useMemo(() => {
    const list = Array.isArray(connectionsRaw)
      ? connectionsRaw
      : Array.isArray(connectionsRaw?.connections)
        ? connectionsRaw.connections
        : [];
    return [...list].sort((a, b) =>
      String(a.connection_name || a.name || a.id).localeCompare(
        String(b.connection_name || b.name || b.id),
      ),
    );
  }, [connectionsRaw]);

  useEffect(() => {
    if (!connectionId && connections.length === 1) {
      setConnectionId(String(connections[0].id));
    }
  }, [connections, connectionId]);

  useEffect(() => {
    if (!forcePoll) return undefined;
    const t = window.setTimeout(() => setForcePoll(false), POLL_CAP_MS);
    return () => window.clearTimeout(t);
  }, [forcePoll]);

  const validCid = Number.isInteger(Number(connectionId)) && Number(connectionId) > 0
    ? Number(connectionId)
    : null;

  const [pollingInterval, setPollingInterval] = useState(0);

  const {
    data: summary,
    isLoading,
    isFetching,
    isError,
    error: loadError,
    refetch,
  } = useGetFeedbackConnectionSummaryQuery(
    { connection_id: validCid, company_code: companyCode || undefined },
    {
      skip: !validCid,
      pollingInterval,
      refetchOnMountOrArgChange: true,
    },
  );

  useEffect(() => {
    setPollingInterval(summary?.status === 'pending' || forcePoll ? POLL_MS : 0);
  }, [summary?.status, forcePoll]);

  const [rebuild, { isLoading: isRebuilding }] = useRebuildFeedbackConnectionSummaryMutation();

  const statusKey = (summary?.status || 'none').toLowerCase();
  const ss = STATUS_STYLE[statusKey] ?? STATUS_STYLE.none;

  const handleRebuild = async () => {
    if (!validCid) return;
    setErrorMsg('');
    setToast('');
    try {
      const result = await rebuild({
        connection_id: validCid,
        company_code: companyCode || undefined,
      }).unwrap();
      const dispatch = result?.dispatch_status || 'enqueued';
      setToast(
        dispatch === 'skipped'
          ? 'Rebuild skipped — missing company or connection scope.'
          : 'Rebuild queued. Summary will refresh when ready.',
      );
      setForcePoll(true);
      window.setTimeout(() => setToast(''), 5000);
      refetch();
    } catch (err) {
      setErrorMsg(apiDetailMessage(err, 'Rebuild failed'));
    }
  };

  return (
    <div
      className="rounded-xl p-5 space-y-4"
      style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}
    >
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div>
          <h3 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--primary-text)' }}>
            <FileText size={15} style={{ color: 'var(--accent-purple-light)' }} />
            Connection feedback summary
          </h3>
          <p className="text-xs mt-0.5" style={{ color: 'var(--muted-text)' }}>
            Read-only rollup of all live accepted feedback rules for one connection.
            Ask Data uses this alongside top-k search. Editing is not supported — rebuild from live rules.
          </p>
        </div>
      </div>

      <div className="flex items-center gap-2 flex-wrap">
        <label className="text-xs font-medium" style={{ color: 'var(--secondary-text)' }}>
          Connection
        </label>
        <select
          value={connectionId}
          onChange={(e) => {
            setConnectionId(e.target.value);
            setErrorMsg('');
            setToast('');
            setForcePoll(false);
          }}
          className="px-2.5 py-1.5 rounded-lg text-xs outline-none min-w-[200px]"
          style={{
            background: 'var(--hover-bg)',
            border: '1px solid var(--border-color)',
            color: 'var(--primary-text)',
          }}
          disabled={connectionsLoading}
        >
          <option value="">Select a connection…</option>
          {connections.map((c) => (
            <option key={c.id} value={c.id}>
              {c.connection_name || c.name || `Connection ${c.id}`}
            </option>
          ))}
        </select>

        <button
          type="button"
          onClick={() => validCid && refetch()}
          disabled={!validCid || isFetching}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium disabled:opacity-40"
          style={{
            background: 'var(--hover-bg)',
            border: '1px solid var(--border-color)',
            color: 'var(--secondary-text)',
          }}
        >
          <RefreshCw size={12} className={isFetching ? 'animate-spin' : ''} />
          Refresh
        </button>

        <button
          type="button"
          onClick={handleRebuild}
          disabled={!validCid || isRebuilding}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium disabled:opacity-40"
          style={{
            background: 'var(--accent-purple-bg)',
            border: '1px solid var(--accent-purple)',
            color: 'var(--accent-purple-light)',
          }}
        >
          {isRebuilding ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}
          Rebuild
        </button>
      </div>

      {toast && (
        <div
          className="rounded-lg px-3 py-2 text-xs"
          style={{
            background: 'rgba(52,211,153,0.1)',
            border: '1px solid rgba(52,211,153,0.25)',
            color: '#34d399',
          }}
        >
          {toast}
        </div>
      )}

      {(errorMsg || isError) && (
        <div
          className="rounded-lg px-3 py-2 text-xs flex items-center gap-2"
          style={{
            background: 'rgba(239,68,68,0.1)',
            border: '1px solid rgba(239,68,68,0.25)',
            color: '#f87171',
          }}
        >
          <AlertTriangle size={13} />
          {errorMsg || apiDetailMessage(loadError, 'Failed to load summary.')}
          {isError && (
            <button type="button" onClick={() => refetch()} className="underline ml-1">
              Retry
            </button>
          )}
        </div>
      )}

      {!validCid ? (
        <div className="py-10 text-center text-xs" style={{ color: 'var(--muted-text)' }}>
          Choose a connection to view its feedback summary.
        </div>
      ) : isLoading ? (
        <div className="py-10 flex justify-center" style={{ color: 'var(--muted-text)' }}>
          <Loader2 size={20} className="animate-spin" />
        </div>
      ) : (
        <div className="space-y-3">
          <div className="flex items-center gap-2 flex-wrap text-xs">
            <span
              className="inline-flex items-center px-2 py-0.5 rounded-md font-medium"
              style={{
                color: ss.color,
                background: ss.bg,
                border: `1px solid ${ss.border}`,
              }}
            >
              {ss.label}
            </span>
            <span style={{ color: 'var(--muted-text)' }}>
              {summary?.feedback_count ?? 0} live rule
              {(summary?.feedback_count ?? 0) === 1 ? '' : 's'}
            </span>
            {summary?.updated_at && (
              <span style={{ color: 'var(--muted-text)' }}>
                Updated {formatUpdated(summary.updated_at)}
              </span>
            )}
            {summary?.connection_name && (
              <span style={{ color: 'var(--secondary-text)' }}>{summary.connection_name}</span>
            )}
          </div>

          {Array.isArray(summary?.feedback_ids) && summary.feedback_ids.length > 0 && (
            <p className="text-xs" style={{ color: 'var(--muted-text)' }}>
              Feedback IDs: {summary.feedback_ids.slice(0, 40).join(', ')}
              {summary.feedback_ids.length > 40 ? '…' : ''}
            </p>
          )}

          {statusKey === 'failed' && summary?.error && (
            <div
              className="rounded-lg px-3 py-2 text-xs"
              style={{
                background: 'rgba(239,68,68,0.08)',
                border: '1px solid rgba(239,68,68,0.2)',
                color: '#f87171',
              }}
            >
              {summary.error}
            </div>
          )}

          {statusKey === 'pending' && (
            <div
              className="rounded-lg px-3 py-2 text-xs flex items-center gap-2"
              style={{
                background: 'rgba(251,191,36,0.08)',
                border: '1px solid rgba(251,191,36,0.25)',
                color: '#fbbf24',
              }}
            >
              <Loader2 size={12} className="animate-spin" />
              Summary is rebuilding. This panel refreshes automatically.
            </div>
          )}

          {statusKey === 'none' && (
            <div className="py-8 text-center rounded-xl" style={{ border: '1px solid var(--border-color)' }}>
              <CheckCircle size={28} className="mx-auto mb-2" style={{ color: 'var(--muted-text)', opacity: 0.4 }} />
              <p className="text-sm font-medium" style={{ color: 'var(--secondary-text)' }}>
                No summary yet
              </p>
              <p className="text-xs mt-1" style={{ color: 'var(--muted-text)' }}>
                Accept feedback for this connection, or hit Rebuild if live rules already exist.
              </p>
            </div>
          )}

          {summary?.summary_text && (
            <pre
              className="rounded-xl p-4 text-xs whitespace-pre-wrap overflow-auto max-h-[480px] font-mono leading-relaxed"
              style={{
                background: 'var(--secondary-bg)',
                border: '1px solid var(--border-color)',
                color: 'var(--primary-text)',
              }}
            >
              {summary.summary_text}
            </pre>
          )}

          {statusKey === 'ready' && !summary?.summary_text && (
            <p className="text-xs" style={{ color: 'var(--muted-text)' }}>
              Status is ready but summary text is empty.
            </p>
          )}
        </div>
      )}
    </div>
  );
};

export default FeedbackConnectionSummaryPanel;
