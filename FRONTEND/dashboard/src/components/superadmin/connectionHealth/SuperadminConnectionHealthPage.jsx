import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Activity,
  ArrowLeft,
  Building2,
  Loader2,
  Pause,
  Play,
  RefreshCw,
  Search,
  Wifi,
} from 'lucide-react';
import { useAuth } from '../../../contexts/AuthContext';
import { API_BASE_URL } from '../../../config/api';
import { authenticatedFetchJson } from '../../../utils/authenticatedFetch';
import { showToast } from '../../../utils/toastUtils';
import { formatDateTimeForUser } from '../../../utils/timeFormatter';
import {
  getHealthTestToast,
  getSafePausedReason,
  getSuperadminForceHealthActions,
  normalizeConnectionHealth,
} from '../../../utils/connectionHealth';
import ConnectionHealthStatusChip from '../../connectionHealth/ConnectionHealthStatusChip';
import {
  useLazyGetConnectionHealthQuery,
  usePauseConnectionRefreshMutation,
  useResumeConnectionRefreshMutation,
  useTestConnectionHealthMutation,
} from '../../../store/api/connectionsApi';

const normalizeRole = (r) => String(r || '').trim().toLowerCase();
const HEALTH_CONCURRENCY = 3;
const PAUSE_REASON = 'Refresh paused by administrator';

/** Parse RTK / fetch errors without leaking hosts, stacks, credentials. */
function safeErrorMessage(err, fallback = 'Request failed') {
  const detail = err?.data?.detail ?? err?.detail ?? err?.data?.message ?? err?.message;
  if (typeof detail === 'string') {
    const lower = detail.toLowerCase();
    if (/password|stack|traceback|host=|@\d|\b\d{1,3}(\.\d{1,3}){3}\b/i.test(lower)) {
      return fallback;
    }
    return detail;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((e) => (typeof e === 'string' ? e : e?.msg))
      .filter(Boolean)
      .join('; ') || fallback;
  }
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
    return detail.message;
  }
  return fallback;
}

async function fetchCompanyConnections(companyCode) {
  const code = encodeURIComponent(companyCode);
  const candidates = [
    `${API_BASE_URL}/superadmin/companies/${code}/connections`,
    `${API_BASE_URL}/connections?company_code=${code}`,
  ];
  let lastErr = null;
  for (const url of candidates) {
    try {
      const data = await authenticatedFetchJson(url, { method: 'GET' });
      const list = Array.isArray(data)
        ? data
        : (Array.isArray(data?.connections) ? data.connections : Array.isArray(data?.data) ? data.data : null);
      if (list) return list;
    } catch (err) {
      lastErr = err;
      if (err?.status !== 404) throw err;
    }
  }
  throw lastErr || new Error('No connections endpoint available for this company');
}

const SuperadminConnectionHealthPage = () => {
  const { user } = useAuth();
  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => normalizeRole(r) === 'superadmin');
  }, [user]);

  const [companies, setCompanies] = useState([]);
  const [companiesLoading, setCompaniesLoading] = useState(true);
  const [companySearch, setCompanySearch] = useState('');
  const [selectedCompany, setSelectedCompany] = useState(null);

  const [connections, setConnections] = useState([]);
  const [connectionsLoading, setConnectionsLoading] = useState(false);
  const [connectionsError, setConnectionsError] = useState('');
  const [connSearch, setConnSearch] = useState('');

  const [healthById, setHealthById] = useState({});
  const [healthLoading, setHealthLoading] = useState(false);
  const [rowBusy, setRowBusy] = useState({});
  const [confirmPauseId, setConfirmPauseId] = useState(null);

  const [triggerHealth] = useLazyGetConnectionHealthQuery();
  const [testHealth] = useTestConnectionHealthMutation();
  const [pauseRefresh] = usePauseConnectionRefreshMutation();
  const [resumeRefresh] = useResumeConnectionRefreshMutation();

  const loadCompanies = useCallback(async () => {
    try {
      setCompaniesLoading(true);
      const data = await authenticatedFetchJson(`${API_BASE_URL}/superadmin/companies`, { method: 'GET' });
      setCompanies(Array.isArray(data) ? data : []);
    } catch (err) {
      showToast('GENERIC_ERROR', safeErrorMessage(err, 'Failed to load companies'));
      setCompanies([]);
    } finally {
      setCompaniesLoading(false);
    }
  }, []);

  useEffect(() => {
    if (isSuperadmin) loadCompanies();
  }, [isSuperadmin, loadCompanies]);

  const filteredCompanies = useMemo(() => {
    const q = companySearch.trim().toLowerCase();
    if (!q) return companies;
    return companies.filter((c) => {
      const code = String(c.code || c.company_code || '').toLowerCase();
      const name = String(c.name || c.company_name || '').toLowerCase();
      return code.includes(q) || name.includes(q);
    });
  }, [companies, companySearch]);

  const loadHealthForConnections = useCallback(async (list) => {
    const ids = list
      .map((c) => Number(c.id ?? c.connection_id))
      .filter((id) => Number.isFinite(id) && id > 0);
    if (!ids.length) {
      setHealthById({});
      return;
    }
    setHealthLoading(true);
    const next = {};
    let index = 0;
    const workers = Array.from({ length: Math.min(HEALTH_CONCURRENCY, ids.length) }, async () => {
      while (index < ids.length) {
        const id = ids[index++];
        try {
          const raw = await triggerHealth(id, true).unwrap();
          const normalized = normalizeConnectionHealth(raw);
          if (normalized) next[id] = normalized;
        } catch (err) {
          next[id] = {
            _error: true,
            status: err?.status,
            message: safeErrorMessage(err, 'Health unavailable'),
          };
        }
      }
    });
    await Promise.all(workers);
    setHealthById(next);
    setHealthLoading(false);
  }, [triggerHealth]);

  const selectCompany = async (company) => {
    const code = company.code || company.company_code;
    setSelectedCompany(company);
    setConnections([]);
    setHealthById({});
    setConnectionsError('');
    setConnSearch('');
    if (!code) return;
    try {
      setConnectionsLoading(true);
      const list = await fetchCompanyConnections(code);
      setConnections(list);
      await loadHealthForConnections(list);
    } catch (err) {
      setConnectionsError(safeErrorMessage(err, 'Failed to load company connections'));
      setConnections([]);
    } finally {
      setConnectionsLoading(false);
    }
  };

  const filteredConnections = useMemo(() => {
    const q = connSearch.trim().toLowerCase();
    if (!q) return connections;
    return connections.filter((c) => {
      const name = String(c.connectionName || c.connection_name || c.name || '').toLowerCase();
      const type = String(c.type || c.db_type || '').toLowerCase();
      const id = String(c.id ?? c.connection_id ?? '');
      return name.includes(q) || type.includes(q) || id.includes(q);
    });
  }, [connections, connSearch]);

  const setBusy = (id, value) => {
    setRowBusy((prev) => ({ ...prev, [id]: value }));
  };

  const applyHealth = (id, payload) => {
    const normalized = normalizeConnectionHealth(payload?.health || payload);
    if (normalized) {
      setHealthById((prev) => ({ ...prev, [id]: normalized }));
    }
  };

  const handleTest = async (connectionId) => {
    setBusy(connectionId, 'test');
    try {
      const result = await testHealth(connectionId).unwrap();
      applyHealth(connectionId, result);
      const toast = getHealthTestToast(result);
      showToast(toast.type, toast.message);
    } catch (err) {
      showToast('GENERIC_ERROR', safeErrorMessage(err, 'Health test failed'));
    } finally {
      setBusy(connectionId, null);
    }
  };

  const handlePause = async (connectionId) => {
    setConfirmPauseId(null);
    setBusy(connectionId, 'pause');
    try {
      const result = await pauseRefresh({
        connectionId,
        reason: PAUSE_REASON,
      }).unwrap();
      applyHealth(connectionId, result);
      showToast('GENERIC_SUCCESS', 'Refresh paused');
    } catch (err) {
      showToast('GENERIC_ERROR', safeErrorMessage(err, 'Failed to pause refresh'));
    } finally {
      setBusy(connectionId, null);
    }
  };

  const handleResume = async (connectionId) => {
    setBusy(connectionId, 'resume');
    try {
      const result = await resumeRefresh(connectionId).unwrap();
      applyHealth(connectionId, result);
      // Backend schedules charts once — do not fan out chart refresh from FE
      if (result.success) {
        showToast('GENERIC_SUCCESS', 'Refresh scheduled');
      } else {
        const safe = getSafePausedReason(result.health) || result.message || 'Resume failed';
        showToast('GENERIC_ERROR', safe);
      }
    } catch (err) {
      showToast('GENERIC_ERROR', safeErrorMessage(err, 'Failed to resume refresh'));
    } finally {
      setBusy(connectionId, null);
    }
  };

  const refreshAllHealth = async () => {
    if (!connections.length) return;
    await loadHealthForConnections(connections);
  };

  if (!isSuperadmin) {
    return (
      <div className="p-8 text-gray-300">
        Superadmin access required.
      </div>
    );
  }

  const companyCode = selectedCompany?.code || selectedCompany?.company_code;
  const companyName = selectedCompany?.name || selectedCompany?.company_name || companyCode;

  return (
    <div className="flex-1 min-h-0 overflow-auto bg-[#11131A] text-white p-6 md:p-8">
      <div className="max-w-6xl mx-auto">
        <div className="flex flex-wrap items-start justify-between gap-4 mb-6">
          <div>
            <h1 className="text-2xl font-semibold text-[#E9E9E9]">Connection health</h1>
            <p className="text-sm text-gray-400 mt-1">
              Pick a company, then Test / Pause / Resume source refresh for its connections.
              Chart refresh after Resume is handled by the backend — FE does not fan out.
            </p>
          </div>
          {selectedCompany && (
            <button
              type="button"
              onClick={() => {
                setSelectedCompany(null);
                setConnections([]);
                setHealthById({});
                setConnectionsError('');
              }}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm text-gray-300 border border-[#383838] hover:bg-[#25262A]"
            >
              <ArrowLeft className="w-4 h-4" />
              All companies
            </button>
          )}
        </div>

        {!selectedCompany ? (
          <div className="rounded-xl border border-[#2D2D2D] bg-[#1a1b1f] overflow-hidden">
            <div className="p-4 border-b border-[#2D2D2D] flex items-center gap-3">
              <Building2 className="w-4 h-4 text-gray-400" />
              <div className="relative flex-1">
                <Search className="w-3.5 h-3.5 text-gray-500 absolute left-3 top-1/2 -translate-y-1/2" />
                <input
                  value={companySearch}
                  onChange={(e) => setCompanySearch(e.target.value)}
                  placeholder="Search companies…"
                  className="w-full pl-9 pr-3 py-2 rounded-lg bg-[#15161A] border border-[#383838] text-sm text-white placeholder:text-gray-500 focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
                />
              </div>
            </div>
            {companiesLoading ? (
              <div className="p-10 flex items-center justify-center gap-2 text-gray-400 text-sm">
                <Loader2 className="w-4 h-4 animate-spin" /> Loading companies…
              </div>
            ) : filteredCompanies.length === 0 ? (
              <div className="p-10 text-center text-sm text-gray-500">No companies found.</div>
            ) : (
              <ul className="divide-y divide-[#2D2D2D]">
                {filteredCompanies.map((c) => {
                  const code = c.code || c.company_code;
                  const name = c.name || c.company_name || code;
                  return (
                    <li key={code}>
                      <button
                        type="button"
                        onClick={() => selectCompany(c)}
                        className="w-full text-left px-4 py-3 hover:bg-[#25262A] flex items-center justify-between gap-3"
                      >
                        <div>
                          <div className="text-sm font-medium text-white">{name}</div>
                          <div className="text-xs text-gray-500 mt-0.5">{code}</div>
                        </div>
                        <Activity className="w-4 h-4 text-gray-500" />
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        ) : (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="text-lg font-medium text-white">{companyName}</div>
                <div className="text-xs text-gray-500">{companyCode}</div>
              </div>
              <div className="flex items-center gap-2">
                <div className="relative">
                  <Search className="w-3.5 h-3.5 text-gray-500 absolute left-3 top-1/2 -translate-y-1/2" />
                  <input
                    value={connSearch}
                    onChange={(e) => setConnSearch(e.target.value)}
                    placeholder="Filter connections…"
                    className="pl-9 pr-3 py-2 rounded-lg bg-[#15161A] border border-[#383838] text-sm text-white placeholder:text-gray-500 focus:outline-none focus:ring-1 focus:ring-[#8E51FF] w-56"
                  />
                </div>
                <button
                  type="button"
                  onClick={refreshAllHealth}
                  disabled={healthLoading || connectionsLoading}
                  className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-sm text-gray-200 border border-[#383838] hover:bg-[#25262A] disabled:opacity-50"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${healthLoading ? 'animate-spin' : ''}`} />
                  Refresh health
                </button>
              </div>
            </div>

            {connectionsLoading ? (
              <div className="rounded-xl border border-[#2D2D2D] bg-[#1a1b1f] p-10 flex items-center justify-center gap-2 text-gray-400 text-sm">
                <Loader2 className="w-4 h-4 animate-spin" /> Loading connections…
              </div>
            ) : connectionsError ? (
              <div className="rounded-xl border border-red-400/30 bg-red-500/10 p-4 text-sm text-red-200">
                {connectionsError}
                <p className="text-xs text-red-200/70 mt-2">
                  Tried <code className="text-red-100">/superadmin/companies/…/connections</code> then{' '}
                  <code className="text-red-100">/connections?company_code=…</code>.
                </p>
              </div>
            ) : filteredConnections.length === 0 ? (
              <div className="rounded-xl border border-[#2D2D2D] bg-[#1a1b1f] p-10 text-center text-sm text-gray-500">
                No connections for this company.
              </div>
            ) : (
              <div className="space-y-3">
                {filteredConnections.map((conn) => {
                  const id = Number(conn.id ?? conn.connection_id);
                  const name = conn.connectionName || conn.connection_name || conn.name || `Connection ${id}`;
                  const type = conn.type || conn.db_type || '—';
                  const health = healthById[id];
                  const busy = rowBusy[id];
                  const testingUi = busy === 'test' || busy === 'resume';
                  const status = health?._error ? 'unknown' : health?.health_status;
                  const forceActions = getSuperadminForceHealthActions(status);
                  const reason = health && !health._error ? getSafePausedReason(health) : null;

                  return (
                    <div
                      key={id}
                      className="rounded-xl border border-[#2D2D2D] bg-[#1a1b1f] p-4"
                      data-connection-id={id}
                      data-health-version={health?.health_version}
                    >
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex items-center gap-2 flex-wrap">
                            <Wifi className="w-4 h-4 text-gray-400 shrink-0" />
                            <span className="text-sm font-medium text-white truncate">{name}</span>
                            <span className="text-[11px] text-gray-500">#{id}</span>
                            <span className="text-[11px] text-gray-500 uppercase">{type}</span>
                          </div>
                          <div className="mt-2 flex flex-wrap items-center gap-2">
                            {healthLoading && !health ? (
                              <span className="text-xs text-gray-500 inline-flex items-center gap-1">
                                <Loader2 className="w-3 h-3 animate-spin" /> Loading health…
                              </span>
                            ) : health?._error ? (
                              <span className="text-xs text-red-300">{health.message}</span>
                            ) : (
                              <ConnectionHealthStatusChip status={status} testing={Boolean(testingUi)} />
                            )}
                          </div>
                        </div>

                        {!health?._error && health && (
                          <div className="flex flex-wrap gap-2">
                            {forceActions.includes('test') && (
                              <button
                                type="button"
                                disabled={Boolean(busy)}
                                onClick={() => handleTest(id)}
                                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-gray-200 border border-[#383838] bg-[#15161A] hover:bg-[#25262A] disabled:opacity-50"
                              >
                                <RefreshCw className={`w-3.5 h-3.5 ${busy === 'test' ? 'animate-spin' : ''}`} />
                                {busy === 'test' ? 'Testing…' : 'Test'}
                              </button>
                            )}
                            {forceActions.includes('pause') && (
                              <button
                                type="button"
                                disabled={Boolean(busy)}
                                onClick={() => setConfirmPauseId(id)}
                                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-amber-200 border border-amber-500/40 bg-amber-500/10 hover:bg-amber-500/20 disabled:opacity-50"
                              >
                                <Pause className="w-3.5 h-3.5" />
                                Pause refresh
                              </button>
                            )}
                            {forceActions.includes('resume') && (
                              <button
                                type="button"
                                disabled={Boolean(busy)}
                                onClick={() => handleResume(id)}
                                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-emerald-200 border border-emerald-500/40 bg-emerald-500/10 hover:bg-emerald-500/20 disabled:opacity-50"
                              >
                                <Play className={`w-3.5 h-3.5 ${busy === 'resume' ? 'animate-pulse' : ''}`} />
                                {busy === 'resume' ? 'Testing…' : 'Resume refresh'}
                              </button>
                            )}
                          </div>
                        )}
                      </div>

                      {health && !health._error && (
                        <div className="mt-3 grid grid-cols-1 sm:grid-cols-3 gap-2 text-xs text-gray-400">
                          <div>
                            <div className="text-gray-500">Last success</div>
                            <div className="text-gray-200">
                              {health.last_health_success_at
                                ? formatDateTimeForUser(health.last_health_success_at)
                                : '—'}
                            </div>
                          </div>
                          <div>
                            <div className="text-gray-500">Next retry</div>
                            <div className="text-amber-200">
                              {health.next_refresh_retry_at
                                ? formatDateTimeForUser(health.next_refresh_retry_at)
                                : '—'}
                            </div>
                          </div>
                          <div>
                            <div className="text-gray-500">Reason</div>
                            <div className="text-gray-200">{reason || '—'}</div>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </div>

      {confirmPauseId != null && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <div className="w-full max-w-sm rounded-xl border border-[#383838] bg-[#1B1C21] p-4 shadow-xl">
            <h4 className="text-sm font-semibold text-white mb-2">Pause refresh?</h4>
            <p className="text-xs text-gray-400 mb-4">
              Scheduled chart refresh for this source will stop until Resume.
              Reason: “{PAUSE_REASON}”.
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setConfirmPauseId(null)}
                className="px-3 py-1.5 rounded-lg text-xs text-gray-300 border border-[#383838] hover:bg-[#25262A]"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => handlePause(confirmPauseId)}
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

export default SuperadminConnectionHealthPage;
