import React, { useEffect, useMemo, useState } from 'react';
import { AlertCircle, CheckCircle2, Database, Loader2, RefreshCw } from 'lucide-react';
import {
  useGetMetaKBStatusQuery,
  useRefreshConnectionSchemaMutation,
} from '../../store/api/connectionsApi';
import { isMongoConnectionType } from '../../utils/mongoConnection';
import {
  METAKB_USER_STATES,
  getMetaKBStateLabel,
  getStructureSyncError,
  getStructureSyncHint,
  resolveMetaKBUserState,
} from '../../utils/metakbStatus';

/**
 * Structure sync card (governed KB + JEV Luna). Shared by SQL + Mongo.
 * Not the governed KB embedding pipeline.
 *
 * Poll: GET /connections/{id}/metakb/status
 * Sync: POST /connections/{id}/schema/refresh  (always — never metakb/sync)
 *
 * @param {{
 *   connectionId: number,
 *   connectionType?: string | null,
 *   compact?: boolean,
 *   className?: string,
 *   pollWhileSyncing?: boolean,
 * }} props
 */
const MetaKBSyncPanel = ({
  connectionId,
  connectionType = null,
  compact = false,
  className = '',
  pollWhileSyncing = true,
}) => {
  const id = Number(connectionId);
  const skip = !Number.isFinite(id) || id <= 0;
  const isMongo = isMongoConnectionType(connectionType);

  const [polling, setPolling] = useState(false);

  const {
    data: status,
    error,
    isLoading,
    isFetching,
    refetch,
  } = useGetMetaKBStatusQuery(id, {
    skip,
    pollingInterval: polling && pollWhileSyncing ? 4000 : 0,
  });

  const [refreshSchema, { isLoading: isSyncing }] = useRefreshConnectionSchemaMutation();
  const [actionError, setActionError] = useState(null);

  const userState = useMemo(() => resolveMetaKBUserState(status), [status]);

  useEffect(() => {
    setPolling(userState === METAKB_USER_STATES.SYNCING);
  }, [userState]);

  if (skip) return null;

  if (error?.status === 404) {
    return (
      <div className={`rounded-lg border border-white/10 bg-[#1B1C21] p-3 ${className}`}>
        <p className="text-xs text-gray-400">Structure sync status unavailable.</p>
      </div>
    );
  }

  if (error?.status === 403) {
    // A 403 used to fall through to the "nothing to render" branch, so the
    // panel disappeared with no explanation at all. Say what happened.
    return (
      <div className={`rounded-lg border border-amber-400/30 bg-amber-500/10 p-3 ${className}`}>
        <p className="text-xs text-amber-200">
          You do not have permission to view structure sync status for this connection.
        </p>
      </div>
    );
  }

  if (error) {
    return (
      <div className={`rounded-lg border border-red-400/30 bg-red-500/10 p-3 ${className}`}>
        <p className="text-xs text-red-200">Unable to load structure sync status.</p>
      </div>
    );
  }

  if (isLoading && !status) {
    return (
      <div className={`rounded-lg border border-white/10 bg-[#1B1C21] p-3 ${className}`}>
        <div className="flex items-center gap-2 text-xs text-gray-400">
          <RefreshCw className="w-3.5 h-3.5 animate-spin" />
          Checking structure sync…
        </div>
      </div>
    );
  }

  if (!status || userState === METAKB_USER_STATES.UNSUPPORTED) {
    return null;
  }

  if (userState === METAKB_USER_STATES.DISABLED) {
    return (
      <div className={`rounded-lg border border-white/10 bg-[#1B1C21] p-3 ${className}`}>
        <p className="text-xs text-gray-400">Structure sync is disabled on this environment.</p>
      </div>
    );
  }

  const label = getMetaKBStateLabel(userState, status, { isMongo });
  const hint = getStructureSyncHint({ status, isMongo, userState });
  const syncError = getStructureSyncError(status);
  const canManualSync = userState !== METAKB_USER_STATES.SYNCING && error?.status !== 403;

  const handleSync = async () => {
    setActionError(null);
    try {
      await refreshSchema({ connectionId: id }).unwrap();
      setPolling(true);
      refetch();
    } catch (err) {
      setActionError(err?.data?.detail || err?.error || 'Could not start structure sync');
    }
  };

  const stateChip = (() => {
    if (userState === METAKB_USER_STATES.READY) {
      return (
        <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-emerald-500/20 text-emerald-300 border border-emerald-500/30">
          <CheckCircle2 className="w-2.5 h-2.5" /> Ready
        </span>
      );
    }
    if (userState === METAKB_USER_STATES.SYNCING) {
      return (
        <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-sky-500/20 text-sky-300 border border-sky-500/30">
          <Loader2 className="w-2.5 h-2.5 animate-spin" /> Syncing
        </span>
      );
    }
    if (userState === METAKB_USER_STATES.FAILED) {
      return (
        <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-red-500/20 text-red-300 border border-red-500/30">
          <AlertCircle className="w-2.5 h-2.5" /> Failed
        </span>
      );
    }
    return (
      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-[#2d2f34] text-gray-400 border border-[#3a3a42]">
        Pending
      </span>
    );
  })();

  return (
    <div className={`rounded-lg border border-white/10 bg-[#1B1C21] ${compact ? 'p-3' : 'p-4'} ${className}`}>
      <div className="flex items-start justify-between gap-2 mb-1.5">
        <div className="flex items-center gap-2 min-w-0">
          <Database className="w-3.5 h-3.5 text-sky-400 flex-shrink-0" />
          <h3 className={`font-semibold text-white truncate ${compact ? 'text-xs' : 'text-sm'}`}>
            Structure sync
          </h3>
          {stateChip}
        </div>
        <div className="flex items-center gap-1 flex-shrink-0">
          <button
            type="button"
            onClick={() => refetch()}
            disabled={isFetching}
            className="w-7 h-7 flex items-center justify-center rounded-md text-gray-400 hover:text-white hover:bg-white/5 transition-colors disabled:opacity-40"
            title="Refresh status"
          >
            <RefreshCw className={`w-3 h-3 ${isFetching ? 'animate-spin' : ''}`} />
          </button>
          {canManualSync && (
            <button
              type="button"
              onClick={handleSync}
              disabled={isSyncing}
              className="px-2 py-1 rounded-md text-[10px] font-medium border border-sky-500/40 text-sky-200 hover:bg-sky-500/10 disabled:opacity-40"
            >
              {isSyncing ? 'Starting…' : 'Sync structure'}
            </button>
          )}
        </div>
      </div>

      <p className={`text-gray-300 ${compact ? 'text-[11px]' : 'text-xs'}`}>{label}</p>

      {hint && (
        <p className={`mt-1 text-gray-500 leading-relaxed ${compact ? 'text-[10px]' : 'text-[11px]'}`}>
          {hint}
        </p>
      )}

      {isMongo && userState === METAKB_USER_STATES.READY && (
        <p className={`mt-1 text-gray-500 ${compact ? 'text-[10px]' : 'text-[11px]'}`}>
          Relationships / FK graph: not applicable for MongoDB.
        </p>
      )}

      {syncError && (
        <p className={`mt-2 text-red-300/90 leading-relaxed break-words ${compact ? 'text-[10px]' : 'text-[11px]'}`}>
          {syncError}
        </p>
      )}

      {actionError && (
        <p className={`mt-2 text-red-300/90 ${compact ? 'text-[10px]' : 'text-[11px]'}`}>{actionError}</p>
      )}
    </div>
  );
};

export default MetaKBSyncPanel;
