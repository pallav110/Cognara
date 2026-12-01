import React, { useEffect, useState } from 'react';
import { Pause, Play, RefreshCw, Wifi } from 'lucide-react';
import {
  useGetConnectionHealthQuery,
  usePauseConnectionRefreshMutation,
  useResumeConnectionRefreshMutation,
  useTestConnectionHealthMutation,
} from '../../store/api/connectionsApi';
import { formatDateTimeForUser } from '../../utils/timeFormatter';
import { showToast } from '../../utils/toastUtils';
import {
  canPerformHealthAction,
  getHealthTestToast,
  getSafePausedReason,
  normalizeConnectionHealth,
} from '../../utils/connectionHealth';
import ConnectionHealthStatusChip from './ConnectionHealthStatusChip';

/**
 * Source health panel for connection detail / settings.
 * Drive actions from allowed_actions only.
 *
 * @param {{
 *   connectionId: number,
 *   className?: string,
 * }} props
 */
const ConnectionHealthPanel = ({ connectionId, className = '' }) => {
  const id = Number(connectionId);
  const skip = !Number.isFinite(id) || id <= 0;

  const {
    data: healthRaw,
    error,
    isLoading,
    isFetching,
  } = useGetConnectionHealthQuery(id, { skip });

  const [testHealth, { isLoading: isTesting }] = useTestConnectionHealthMutation();
  const [pauseRefresh, { isLoading: isPausing }] = usePauseConnectionRefreshMutation();
  const [resumeRefresh, { isLoading: isResuming }] = useResumeConnectionRefreshMutation();

  const [localHealth, setLocalHealth] = useState(null);
  const [confirmPause, setConfirmPause] = useState(false);
  const [actionError, setActionError] = useState(null);

  const health = localHealth || normalizeConnectionHealth(healthRaw);
  const busy = isTesting || isPausing || isResuming;
  const testingUi = isTesting || isResuming;

  useEffect(() => {
    const normalized = normalizeConnectionHealth(healthRaw);
    if (!normalized) return;
    setLocalHealth((prev) => {
      if (!prev) return normalized;
      // Prefer newer health_version from server revalidation
      if (normalized.health_version >= prev.health_version) return normalized;
      return prev;
    });
  }, [healthRaw]);

  if (skip) return null;

  if (error?.status === 404) {
    return (
      <div className={`rounded-lg border border-white/10 bg-[#1B1C21] p-4 ${className}`}>
        <p className="text-sm text-gray-400">Connection health unavailable (not found).</p>
      </div>
    );
  }

  if (error?.status === 403) {
    return (
      <div className={`rounded-lg border border-white/10 bg-[#1B1C21] p-4 ${className}`}>
        <div className="flex items-center justify-between gap-3 mb-2">
          <h3 className="text-sm font-semibold text-white">Source health</h3>
          {health && <ConnectionHealthStatusChip status={health.health_status} />}
        </div>
        <p className="text-sm text-gray-400">You can view status but cannot manage refresh for this source.</p>
      </div>
    );
  }

  if (error && error.status !== 403 && error.status !== 404) {
    return (
      <div className={`rounded-lg border border-red-400/30 bg-red-500/10 p-4 ${className}`}>
        <p className="text-sm text-red-200">Unable to load source health.</p>
      </div>
    );
  }

  if (isLoading && !health) {
    return (
      <div className={`rounded-lg border border-white/10 bg-[#1B1C21] p-4 ${className}`}>
        <div className="flex items-center gap-2 text-sm text-gray-400">
          <RefreshCw className="w-4 h-4 animate-spin" />
          Loading source health…
        </div>
      </div>
    );
  }

  if (!health) return null;

  const reason = getSafePausedReason(health);
  const showTest = canPerformHealthAction(health, 'test');
  const showPause = canPerformHealthAction(health, 'pause');
  const showResume = canPerformHealthAction(health, 'resume');

  const applyHealthFromResult = (payload) => {
    const next = normalizeConnectionHealth(payload?.health || payload);
    if (next) setLocalHealth(next);
    return next;
  };

  const handleTest = async () => {
    setActionError(null);
    try {
      const result = await testHealth(id).unwrap();
      applyHealthFromResult(result);
      const toast = getHealthTestToast(result);
      showToast(toast.type, toast.message);
    } catch (err) {
      const msg = err?.data?.detail || err?.data?.message || 'Health test failed';
      setActionError(typeof msg === 'string' ? msg : 'Health test failed');
      showToast('error', 'Health test failed');
    }
  };

  const handlePause = async () => {
    setActionError(null);
    setConfirmPause(false);
    try {
      const result = await pauseRefresh({
        connectionId: id,
        reason: 'Refresh paused by administrator',
      }).unwrap();
      applyHealthFromResult(result);
      showToast('success', 'Refresh paused');
    } catch (err) {
      const msg = err?.data?.detail || err?.data?.message || 'Failed to pause refresh';
      setActionError(typeof msg === 'string' ? msg : 'Failed to pause refresh');
      showToast('error', 'Failed to pause refresh');
    }
  };

  const handleResume = async () => {
    setActionError(null);
    try {
      const result = await resumeRefresh(id).unwrap();
      applyHealthFromResult(result);
      if (result.success) {
        showToast('success', 'Refresh scheduled');
      } else {
        const safe = getSafePausedReason(result.health) || result.message || 'Resume failed';
        showToast('error', safe);
        setActionError(safe);
      }
    } catch (err) {
      const msg = err?.data?.detail || err?.data?.message || 'Failed to resume refresh';
      setActionError(typeof msg === 'string' ? msg : 'Failed to resume refresh');
      showToast('error', 'Failed to resume refresh');
    }
  };

  return (
    <div
      className={`rounded-lg border border-white/10 bg-[#1B1C21] p-4 ${className}`}
      data-testid="connection-health-panel"
      data-health-version={health.health_version}
    >
      <div className="flex flex-wrap items-center justify-between gap-3 mb-3">
        <div className="flex items-center gap-2">
          <Wifi className="w-4 h-4 text-gray-400" />
          <h3 className="text-sm font-semibold text-white">Source health</h3>
          {(isFetching && !busy) && (
            <RefreshCw className="w-3.5 h-3.5 text-gray-500 animate-spin" />
          )}
        </div>
        <ConnectionHealthStatusChip status={health.health_status} testing={testingUi} />
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs text-gray-400 mb-3">
        <div>
          <div className="text-gray-500 mb-0.5">Last successful check</div>
          <div className="text-gray-200">
            {health.last_health_success_at
              ? formatDateTimeForUser(health.last_health_success_at)
              : '—'}
          </div>
        </div>
        <div>
          <div className="text-gray-500 mb-0.5">Last checked</div>
          <div className="text-gray-200">
            {health.last_health_checked_at
              ? formatDateTimeForUser(health.last_health_checked_at)
              : '—'}
          </div>
        </div>
        {health.health_status === 'degraded' && health.next_refresh_retry_at && (
          <div>
            <div className="text-gray-500 mb-0.5">Next retry</div>
            <div className="text-amber-200">
              {formatDateTimeForUser(health.next_refresh_retry_at)}
            </div>
          </div>
        )}
        {reason && (
          <div className="sm:col-span-2">
            <div className="text-gray-500 mb-0.5">Reason</div>
            <div className="text-gray-200">{reason}</div>
          </div>
        )}
      </div>

      {actionError && (
        <div className="mb-3 text-xs text-red-300">{actionError}</div>
      )}

      {(showTest || showPause || showResume) && (
        <div className="flex flex-wrap items-center gap-2">
          {showTest && (
            <button
              type="button"
              onClick={handleTest}
              disabled={busy}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-gray-200 border border-[#383838] bg-[#15161A] hover:bg-[#25262A] disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isTesting ? 'animate-spin' : ''}`} />
              {isTesting ? 'Testing…' : 'Test connection'}
            </button>
          )}
          {showPause && (
            <button
              type="button"
              onClick={() => setConfirmPause(true)}
              disabled={busy}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-amber-200 border border-amber-500/40 bg-amber-500/10 hover:bg-amber-500/20 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <Pause className="w-3.5 h-3.5" />
              Pause refresh
            </button>
          )}
          {showResume && (
            <button
              type="button"
              onClick={handleResume}
              disabled={busy}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-emerald-200 border border-emerald-500/40 bg-emerald-500/10 hover:bg-emerald-500/20 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <Play className={`w-3.5 h-3.5 ${isResuming ? 'animate-pulse' : ''}`} />
              {isResuming ? 'Testing…' : 'Resume refresh'}
            </button>
          )}
        </div>
      )}

      {confirmPause && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <div className="w-full max-w-sm rounded-xl border border-[#383838] bg-[#1B1C21] p-4 shadow-xl">
            <h4 className="text-sm font-semibold text-white mb-2">Pause refresh?</h4>
            <p className="text-xs text-gray-400 mb-4">
              Scheduled chart refresh for this source will stop until an admin resumes.
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setConfirmPause(false)}
                className="px-3 py-1.5 rounded-lg text-xs text-gray-300 border border-[#383838] hover:bg-[#25262A]"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={handlePause}
                className="px-3 py-1.5 rounded-lg text-xs text-amber-100 border border-amber-500/40 bg-amber-500/20 hover:bg-amber-500/30"
              >
                Pause refresh
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default ConnectionHealthPanel;
