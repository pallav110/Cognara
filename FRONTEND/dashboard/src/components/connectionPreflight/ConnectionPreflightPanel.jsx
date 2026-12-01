import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { AlertCircle, CheckCircle2, RefreshCw, Settings } from 'lucide-react';
import {
  getKbConnectionPreflight,
  getPreflightBlockingCopy,
  getPreflightDialectVersionLabel,
  getPreflightReadyMessage,
  getPreflightUnsupportedMessage,
  isPreflightSupportedKind,
  isReadyKbPreflight,
  PREFLIGHT_UI_STATES,
  resolvePreflightConnectionKind,
  resolvePreflightUiState,
  verifyKbConnection,
} from '../../utils/kbPreflight';

/**
 * Stage 0 capability preflight panel (Connections + Admin Playground).
 *
 * @param {{
 *   connectionId: number,
 *   connectionType?: string | null,
 *   compact?: boolean,
 *   onProfileChange?: (profile: object | null) => void,
 *   onVerified?: ((profile: object | null) => void) | null,
 *   onOpenSettings?: (() => void) | null,
 *   forceRefreshKey?: number,
 * }} props
 */
const ConnectionPreflightPanel = ({
  connectionId,
  connectionType = null,
  compact = false,
  onProfileChange,
  onVerified = null,
  onOpenSettings = null,
  forceRefreshKey = 0,
}) => {
  const id = Number(connectionId);
  const skip = !Number.isFinite(id) || id <= 0;

  const kind = useMemo(
    () => resolvePreflightConnectionKind(connectionType),
    [connectionType],
  );
  const supported = isPreflightSupportedKind(kind);

  const [profile, setProfile] = useState(null);
  const [loading, setLoading] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [error, setError] = useState(null);
  const [scheduleRestricted, setScheduleRestricted] = useState(null);
  const [loaded, setLoaded] = useState(false);

  // Parent often passes inline callbacks — must not retrigger GET effect
  const onProfileChangeRef = useRef(onProfileChange);
  onProfileChangeRef.current = onProfileChange;
  const onVerifiedRef = useRef(onVerified);
  onVerifiedRef.current = onVerified;

  const applyProfile = useCallback((next) => {
    setProfile(next);
    onProfileChangeRef.current?.(next);
  }, []);

  useEffect(() => {
    if (skip || !supported) {
      setProfile(null);
      setError(null);
      setScheduleRestricted(null);
      setLoaded(false);
      setLoading(false);
      return undefined;
    }

    let cancelled = false;
    setProfile(null);
    setError(null);
    setScheduleRestricted(null);
    setLoaded(false);
    setLoading(true);

    (async () => {
      try {
        const data = await getKbConnectionPreflight(id);
        if (cancelled) return;
        applyProfile(data);
        setError(null);
        setScheduleRestricted(null);
      } catch (e) {
        if (cancelled) return;
        if (e?.status === 404) {
          applyProfile(null);
          setError(null);
          setScheduleRestricted(null);
        } else if (e?.status === 403) {
          applyProfile(null);
          setScheduleRestricted(null);
          setError('You do not have permission to verify this connection.');
        } else if (e?.status === 423) {
          applyProfile(null);
          setError(null);
          setScheduleRestricted(e?.message || 'Source access is restricted by schedule.');
        } else {
          setScheduleRestricted(null);
          setError(e?.message || 'Unable to load verification status.');
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
          setLoaded(true);
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [id, supported, skip, forceRefreshKey, applyProfile]);

  const handleVerify = async () => {
    if (skip || !supported || verifying) return;
    setVerifying(true);
    setError(null);
    setScheduleRestricted(null);
    try {
      // HTTP 200 with status=blocking is success — still a recorded profile
      const data = await verifyKbConnection(id);
      applyProfile(data);
      onVerifiedRef.current?.(data);
    } catch (e) {
      if (e?.status === 403) {
        setError('You do not have permission to verify this connection.');
      } else if (e?.status === 423) {
        setScheduleRestricted(e?.message || 'Source access is restricted by schedule.');
      } else {
        setError(e?.message || 'Verification failed.');
      }
    } finally {
      setVerifying(false);
      setLoaded(true);
    }
  };

  if (skip) return null;

  if (!supported) {
    return (
      <div className={`rounded-lg border border-[#383838] bg-[#1a1b1f]/80 ${compact ? 'px-2.5 py-1.5' : 'px-3 py-2'}`}>
        <div className="flex items-start gap-2">
          <AlertCircle className="w-3.5 h-3.5 text-gray-500 shrink-0 mt-0.5" aria-hidden />
          <p className="text-[11px] text-gray-500 leading-snug">
            {getPreflightUnsupportedMessage(kind)}
          </p>
        </div>
      </div>
    );
  }

  const resolvedKind = profile?.kind || kind;
  const uiState = scheduleRestricted
    ? PREFLIGHT_UI_STATES.BLOCKING
    : resolvePreflightUiState({
      profile,
      loading,
      verifying,
      error,
      loaded,
    });
  const ready = uiState === PREFLIGHT_UI_STATES.READY && isReadyKbPreflight(profile);
  const blockingCopy = scheduleRestricted
    ? {
      title: 'Source access restricted by schedule',
      message: scheduleRestricted,
      action: null,
    }
    : getPreflightBlockingCopy(profile, resolvedKind);
  const dialectVersionLabel = getPreflightDialectVersionLabel(profile, resolvedKind);
  const busy = loading || verifying;
  const showOpenSettings = typeof onOpenSettings === 'function'
    && blockingCopy.action === 'open_settings';

  const borderClass = ready
    ? 'border-emerald-500/30 bg-emerald-500/5'
    : (uiState === PREFLIGHT_UI_STATES.BLOCKING || uiState === PREFLIGHT_UI_STATES.STALE)
      ? 'border-amber-500/30 bg-amber-500/5'
      : uiState === PREFLIGHT_UI_STATES.ERROR
        ? 'border-red-500/30 bg-red-500/5'
        : 'border-[#383838] bg-[#1a1b1f]/80';

  const verifyButton = (
    <button
      type="button"
      onClick={handleVerify}
      disabled={busy}
      aria-busy={verifying ? 'true' : 'false'}
      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[10px] font-medium text-gray-300 border border-[#383838] bg-[#15161A] hover:text-white hover:bg-[#25262A] transition-colors disabled:opacity-50 shrink-0"
      title="Run live connection verification"
    >
      <RefreshCw className={`w-3 h-3 ${verifying ? 'animate-spin' : ''}`} aria-hidden />
      {verifying
        ? 'Verifying…'
        : ready || uiState === PREFLIGHT_UI_STATES.STALE || uiState === PREFLIGHT_UI_STATES.BLOCKING
          ? 'Verify again'
          : 'Verify connection'}
    </button>
  );

  return (
    <div
      className={`rounded-lg border ${borderClass} ${compact ? 'px-2.5 py-1.5' : 'px-3 py-2'}`}
      role="status"
      aria-live="polite"
      aria-busy={busy ? 'true' : 'false'}
    >
      <div className="flex items-center justify-between gap-2 mb-1">
        <div className="min-w-0 flex items-center gap-1.5">
          {ready && (
            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 shrink-0" aria-hidden />
          )}
          {(uiState === PREFLIGHT_UI_STATES.BLOCKING
            || uiState === PREFLIGHT_UI_STATES.STALE
            || uiState === PREFLIGHT_UI_STATES.NOT_VERIFIED) && !verifying && loaded && (
            <AlertCircle className="w-3.5 h-3.5 text-amber-400 shrink-0" aria-hidden />
          )}
          {uiState === PREFLIGHT_UI_STATES.VERIFYING && (
            <RefreshCw className="w-3.5 h-3.5 text-blue-300 shrink-0 animate-spin" aria-hidden />
          )}
          <p className={`text-[11px] font-medium leading-snug truncate ${
            ready ? 'text-emerald-100'
              : (uiState === PREFLIGHT_UI_STATES.BLOCKING || uiState === PREFLIGHT_UI_STATES.STALE || uiState === PREFLIGHT_UI_STATES.NOT_VERIFIED)
                ? 'text-amber-100'
                : uiState === PREFLIGHT_UI_STATES.VERIFYING
                  ? 'text-blue-100'
                  : 'text-gray-400'
          }`}>
            {ready
              ? (dialectVersionLabel || 'Connection verified')
              : uiState === PREFLIGHT_UI_STATES.LOADING
                ? 'Loading verification status…'
                : uiState === PREFLIGHT_UI_STATES.VERIFYING
                  ? 'Verifying connection…'
                  : uiState === PREFLIGHT_UI_STATES.NOT_VERIFIED
                    ? 'Verification required'
                    : (uiState === PREFLIGHT_UI_STATES.BLOCKING || uiState === PREFLIGHT_UI_STATES.STALE)
                      ? blockingCopy.title
                      : uiState === PREFLIGHT_UI_STATES.ERROR
                        ? 'Verification error'
                        : 'Connection verification'}
          </p>
        </div>
        {verifyButton}
      </div>

      {uiState === PREFLIGHT_UI_STATES.VERIFYING && (
        <p className="text-[11px] text-blue-200/70 leading-snug">
          Checking reachability, read-only access and metadata permissions.
        </p>
      )}

      {error && uiState === PREFLIGHT_UI_STATES.ERROR && (
        <p className="text-[11px] text-red-300/90 leading-snug">{error}</p>
      )}

      {ready && (
        <p className="text-[11px] text-emerald-100/95 leading-snug w-full">
          {getPreflightReadyMessage()}
        </p>
      )}

      {(uiState === PREFLIGHT_UI_STATES.BLOCKING
        || uiState === PREFLIGHT_UI_STATES.STALE
        || uiState === PREFLIGHT_UI_STATES.NOT_VERIFIED) && !verifying && loaded && (
        <div className="w-full">
          <p className="text-[11px] text-amber-100/90 leading-snug">
            {uiState === PREFLIGHT_UI_STATES.NOT_VERIFIED
              ? 'Run verification before starting knowledge setup.'
              : blockingCopy.message}
          </p>
          {showOpenSettings && (
            <button
              type="button"
              onClick={onOpenSettings}
              className="mt-1 inline-flex items-center gap-1 text-[10px] font-medium text-amber-200 hover:text-white"
            >
              <Settings className="w-3 h-3" aria-hidden />
              Open connection settings
            </button>
          )}
        </div>
      )}
    </div>
  );
};

export default ConnectionPreflightPanel;
