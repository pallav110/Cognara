import React, { useState, useMemo, useRef, useEffect } from 'react';
import {
  Search,
  Filter,
  ChevronDown,
  CheckCircle2,
  MinusCircle,
  Clock,
  Pencil,
  MoreHorizontal,
  AlertTriangle,
  CircleDashed,
  X,
} from 'lucide-react';
import { useGetKnowledgeHealthContributionsQuery } from '../store/api/adminKnowledgeHealthApi';
import '../styles/darkThemePurple.css';

const toArray = (data, ...keys) => {
  for (const k of keys) {
    if (Array.isArray(data?.[k])) return data[k];
  }
  if (Array.isArray(data)) return data;
  return [];
};

const Skeleton = ({ h = 'h-4', w = 'w-full', className = '' }) => (
  <div
    className={`rounded animate-pulse ${h} ${w} ${className}`}
    style={{ background: 'var(--skeleton-bg)' }}
  />
);

const formatAbsolute = (iso) => {
  if (!iso) return '—';
  try {
    return new Date(iso).toLocaleString('en-US', {
      month: 'short',
      day: 'numeric',
      year: 'numeric',
      hour: 'numeric',
      minute: '2-digit',
    });
  } catch {
    return String(iso);
  }
};

const formatRelative = (iso) => {
  if (!iso) return '—';
  try {
    const now = new Date();
    const date = new Date(iso);
    const diffMs = now - date;
    const diffMins = Math.floor(diffMs / 60000);
    const diffHours = Math.floor(diffMs / 3600000);
    const diffDays = Math.floor(diffMs / 86400000);

    if (diffMins < 1) return 'Just now';
    if (diffMins < 60) return `${diffMins} min ago`;
    if (diffHours < 24) return `${diffHours} hour${diffHours > 1 ? 's' : ''} ago`;
    if (diffDays < 7) return `${diffDays} day${diffDays > 1 ? 's' : ''} ago`;
    return formatAbsolute(iso);
  } catch {
    return '—';
  }
};


const ROLE_STYLES = {
  admin: {
    border: 'rgba(150, 84, 244, 0.5)',
    color: '#C4B5FD',
    bg: 'rgba(98, 0, 238, 0.05)',
  },
  superadmin: {
    border: 'rgba(150, 84, 244, 0.5)',
    color: '#C4B5FD',
    bg: 'rgba(98, 0, 238, 0.05)',
  },
  editor: {
    border: 'rgba(150, 84, 244, 0.5)',
    color: '#A5B4FC',
    bg: 'rgba(98, 0, 238, 0.05)',
  },
  viewer: {
    border: '#4B5563',
    color: '#9CA3AF',
    bg: 'rgba(55, 65, 81, 0.25)',
  },
};

const roleStyle = (role) => {
  const key = String(role || '')
    .trim()
    .toLowerCase();
  return ROLE_STYLES[key] || ROLE_STYLES.viewer;
};

const avatarLetter = (name, email) => {
  const s = (name || email || '?').trim();
  return s.charAt(0).toUpperCase();
};

const MetricBar = ({ label, pct }) => (
  <div className="flex items-center gap-2 min-w-0">
    <span
      className="shrink-0 w-[72px]"
      style={{ fontFamily: '"Inter Tight", sans-serif', fontWeight: 600, fontSize: 13, lineHeight: '15px', color: '#fff', verticalAlign: 'middle', letterSpacing: 0 }}
    >
      {label}
    </span>
    <div
      className="flex-1 overflow-hidden"
      style={{ height: 10, background: 'rgba(75, 76, 80, 0.5)' }}
    >
      <div
        className="h-full"
        style={{ width: `${pct}%`, background: '#FFFFFF' }}
      />
    </div>
    <span
      className="tabular-nums w-9 text-right shrink-0"
      style={{ fontFamily: '"IBM Plex Mono", monospace', fontWeight: 500, fontSize: 15, lineHeight: '17px', color: '#FFFFFF', verticalAlign: 'middle', letterSpacing: 0 }}
    >
      {pct}%
    </span>
  </div>
);

const MetricGroup = ({ children }) => (
  <div
    style={{
      width: 224,
      height: 75,
      borderRadius: 8,
      border: '1px solid #2D2D2D',
      gap: 4,
      padding: '8px 12px',
      display: 'flex',
      flexDirection: 'column',
      justifyContent: 'center',
      boxSizing: 'border-box',
    }}
  >
    {children}
  </div>
);

/**
 * Contributions admin table — matches Members Contributions dashboard design.
 */
const MembersContributionsSection = ({ refetchTrigger = 0 }) => {
  const [search, setSearch] = useState('');
  const [feedbackOnly, setFeedbackOnly] = useState(false);
  const [pendingOnly, setPendingOnly] = useState(false);
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [filtersOpen, setFiltersOpen] = useState(false);
  const debounceRef = useRef(null);
  const filtersRef = useRef(null);

  const handleSearch = (v) => {
    setSearch(v);
    clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => setDebouncedSearch(v), 350);
  };

  useEffect(() => {
    const onDoc = (e) => {
      if (!filtersRef.current?.contains(e.target)) setFiltersOpen(false);
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, []);

  const params = useMemo(() => {
    const p = {};
    if (debouncedSearch) p.search = debouncedSearch;
    if (feedbackOnly) p.feedback_enabled = true;
    if (pendingOnly) p.has_pending = true;
    return p;
  }, [debouncedSearch, feedbackOnly, pendingOnly]);

  const { data, isLoading, isError, refetch } = useGetKnowledgeHealthContributionsQuery(params, {
    refetchOnMountOrArgChange: true,
  });

  useEffect(() => {
    if (refetchTrigger > 0) refetch();
  }, [refetchTrigger]); // eslint-disable-line react-hooks/exhaustive-deps

  const users = useMemo(() => data?.members ?? [], [data]);

  return (
    <div
      className="rounded-xl shadow-sm">
      {/* Header */}
      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between mb-6">
        <div>
          <h2 className="text-[24px] text-[#E9E9E9] font-semibold">
            Members Contributions
          </h2>
          <p className="text-sm mt-0.5 text-gray-400">
            Track feedback activity and contributor performance.
          </p>
        </div>

        <div className="flex flex-col gap-3 w-full lg:w-auto">
          <div className="flex flex-wrap items-center gap-3">
            <div className="relative flex-1 min-w-[200px]">
              <Search
                size={16}
                className="absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none text-gray-500"
              />
              <input
                value={search}
                onChange={(e) => handleSearch(e.target.value)}
                placeholder="Search members..."
                className="outline-none transition-colors"
                style={{
                  width: 256,
                  height: 40,
                  borderRadius: 12,
                  border: '1px solid #383838',
                  paddingTop: 8,
                  paddingBottom: 8,
                  paddingLeft: 36,
                  paddingRight: 12,
                  fontFamily: '"Inter Tight", sans-serif',
                  fontWeight: 500,
                  fontSize: 15,
                  lineHeight: '22px',
                  letterSpacing: 0,
                  verticalAlign: 'middle',
                  color: '#68696C',
                }}
              />
            </div>

            {pendingOnly && (
              <button
                type="button"
                onClick={() => setPendingOnly(false)}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium border transition-colors"
                style={{
                  background: 'rgba(245, 158, 11, 0.12)',
                  borderColor: 'rgba(245, 158, 11, 0.35)',
                  color: '#FBBF24',
                }}
              >
                Has Pending
                <X size={12} strokeWidth={2.5} />
              </button>
            )}
            {feedbackOnly && (
              <button
                type="button"
                onClick={() => setFeedbackOnly(false)}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium border transition-colors"
                style={{
                  background: 'rgba(142, 81, 255, 0.12)',
                  borderColor: 'rgba(142, 81, 255, 0.35)',
                  color: '#C4B5FD',
                }}
              >
                Feedback Enabled
                <X size={12} strokeWidth={2.5} />
              </button>
            )}

            <div className="relative shrink-0" ref={filtersRef}>
              <button
                type="button"
                onClick={() => setFiltersOpen((o) => !o)}
                className="inline-flex items-center gap-2 px-3 py-2 rounded-lg text-sm font-medium border transition-colors"
                style={{
                  
                  borderColor: '#383838',
                  color: '#98989A',
                }}
              >
                <Filter size={16} />
                Filters
                <ChevronDown size={16} className={filtersOpen ? 'rotate-180 transition-transform' : 'transition-transform'} />
              </button>
              {filtersOpen && (
                <div
                  className="absolute right-0 mt-2 z-30 rounded-xl py-2 min-w-[220px] shadow-xl"
                  style={{
                    background: '#1C1D23',
                    border: '1px solid rgba(75, 76, 80, 0.5)',
                  }}
                >
                  <label
                    className="flex items-center gap-3 px-4 py-2.5 cursor-pointer text-sm hover:bg-gray-800/30 text-gray-200"
                  >
                    <input
                      type="checkbox"
                      className="rounded border-gray-600 accent-[#8E51FF]"
                      checked={feedbackOnly}
                      onChange={(e) => setFeedbackOnly(e.target.checked)}
                    />
                    Feedback Enabled
                  </label>
                  <label
                    className="flex items-center gap-3 px-4 py-2.5 cursor-pointer text-sm hover:bg-gray-800/30 text-gray-200"
                  >
                    <input
                      type="checkbox"
                      className="rounded border-gray-600 accent-[#8E51FF]"
                      checked={pendingOnly}
                      onChange={(e) => setPendingOnly(e.target.checked)}
                    />
                    Has Pending
                  </label>
                </div>
              )}
            </div>
          </div>
        </div>
      </div>

      {isError && (
        <div
          className="rounded-lg px-4 py-3 text-sm flex items-center gap-2 mb-4 mx-5"
          style={{
            background: 'rgba(239, 68, 68, 0.1)',
            border: '1px solid rgba(239, 68, 68, 0.25)',
            color: '#f87171',
          }}
        >
          <AlertTriangle size={16} /> Failed to load members.{' '}
          <button type="button" onClick={refetch} className="underline ml-1">
            Retry
          </button>
        </div>
      )}

      <div className="overflow-x-auto border border-[#2D2D2D] rounded-[12px]">
        <table className="w-full text-sm border-collapse">
          <thead>
            <tr className="border-b border-gray-700/60">
              {['Member', 'Roles', 'Feedback / Activity', 'Performance', 'Last Active', 'Actions'].map((h, i) => (
                <th
                  key={h}
                  className={`text-left py-3.5 pr-4 whitespace-nowrap${i === 0 ? ' pl-4' : ''}`}
                  style={{
                    fontFamily: '"Inter Tight", sans-serif',
                    fontWeight: 500,
                    fontSize: 13,
                    lineHeight: '15px',
                    letterSpacing: 0,
                    verticalAlign: 'middle',
                    color: '#B9BABB',
                  }}
                >
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-700/40 bg-[#1C1D21]">
            {isLoading ? (
              [...Array(5)].map((_, i) => (
                <tr key={i}>
                  <td className="py-3.5 pr-4 pl-4">
                    <div className="flex items-center gap-3">
                      <Skeleton h="h-8" w="w-8" className="rounded-full" />
                      <div>
                        <Skeleton h="h-4" w="w-32" />
                        <Skeleton h="h-3" w="w-40" className="mt-2" />
                      </div>
                    </div>
                  </td>
                  <td className="py-3.5 pr-4">
                    <Skeleton h="h-6" w="w-16" />
                  </td>
                  <td className="py-3.5 pr-4">
                    <Skeleton h="h-7" w="w-24" />
                  </td>
                  <td className="py-3.5 pr-4">
                    <Skeleton h="h-16" w="w-44" />
                  </td>
                  <td className="py-3.5 pr-4">
                    <Skeleton h="h-4" w="w-24" />
                  </td>
                  <td className="py-3.5 pr-4">
                    <Skeleton h="h-4" w="w-16" />
                  </td>
                </tr>
              ))
            ) : users.length === 0 ? (
              <tr>
                <td colSpan={6} className="py-16 px-4 text-center text-gray-500">
                  No members found
                </td>
              </tr>
            ) : (
              <>
                {users.map((u) => {
                const accepted = u.accepted_feedback_count ?? 0;
                const pending = u.pending_feedback_count ?? 0;
                const declined = u.declined_feedback_count ?? 0;
                const sum = accepted + pending + declined;
                const pct = (n) => (sum === 0 ? 0 : Math.round((n / sum) * 100));
                const noActivity = sum === 0;
                const hasPendingCount = pending > 0;

                return (
                  <tr
                    key={u.user_id}
                    className="transition-colors hover:bg-[#6200EE]/[0.05]"
                  >
                    <td className="py-4 pr-4 pl-4 align-middle">
                      <div className="flex items-center gap-3 min-w-[200px]">
                        <div
                          className="rounded-full flex items-center justify-center shrink-0"
                          style={{
                            width: 36,
                            height: 36,
                            background: '#FFFFFF',
                            color: '#252631',
                            border: '1px solid rgba(255,255,255,0.07)',
                            fontFamily: '"Inter Tight", sans-serif',
                            fontWeight: 500,
                            fontSize: 15,
                            lineHeight: '17px',
                            letterSpacing: 0,
                            textAlign: 'center',
                          }}
                        >
                          {avatarLetter(u.name, u.email)}
                        </div>
                        <div className="min-w-0">
                          <div className="truncate" style={{ fontFamily: '"Inter Tight", sans-serif', fontWeight: 500, fontSize: 15, lineHeight: '17px', letterSpacing: 0, verticalAlign: 'middle', color: '#FFFFFF' }}>
                            {u.name ?? '—'}
                          </div>
                          <div className="truncate mt-1" style={{ fontFamily: '"Inter Tight", sans-serif', fontWeight: 500, fontSize: 13, lineHeight: '15px', letterSpacing: 0, verticalAlign: 'middle', color: '#B9BABB' }}>
                            {u.email ?? '—'}
                          </div>
                        </div>
                      </div>
                    </td>
                    <td className="py-4 pr-4 align-middle">
                      <div className="flex flex-wrap gap-1.5">
                        {(u.roles ?? []).length === 0 ? (
                          <span className="text-gray-600">—</span>
                        ) : (
                          (u.roles ?? []).map((r) => {
                            const st = roleStyle(r);
                            return (
                              <span
                                key={r}
                                className="inline-flex items-center capitalize"
                                style={{
                                  borderRadius: 8,
                                  border: `1px solid ${st.border}`,
                                  color: st.color,
                                  background: st.bg,
                                  padding: '8px 12px',
                                  fontFamily: '"Inter Tight", sans-serif',
                                  fontWeight: 500,
                                  fontSize: 13,
                                  lineHeight: '15px',
                                  letterSpacing: 0,
                                  verticalAlign: 'middle',
                                }}
                              >
                                {r}
                              </span>
                            );
                          })
                        )}
                      </div>
                    </td>
                    <td className="py-4 pr-4 align-middle">
                      <div className="flex flex-wrap gap-2">
                        {u.can_give_feedback ? (
                          <span
                            className="inline-flex items-center"
                            style={{
                              borderRadius: 8,
                              gap: 4,
                              padding: '8px',
                              background: '#15803D26',
                              color: '#4ADE80',
                              fontFamily: '"Inter Tight", sans-serif',
                              fontWeight: 600,
                              fontSize: 13,
                              lineHeight: '15px',
                              letterSpacing: 0,
                              verticalAlign: 'middle',
                            }}
                          >
                            <CheckCircle2 size={16} strokeWidth={2} />
                            Enabled
                          </span>
                        ) : (
                          <span
                            className="inline-flex items-center"
                            style={{
                              borderRadius: 8,
                              gap: 4,
                              padding: '8px',
                              background: '#4B4C5080',
                              color: '#E9E9E9',
                              fontFamily: '"Inter Tight", sans-serif',
                              fontWeight: 600,
                              fontSize: 13,
                              lineHeight: '15px',
                              letterSpacing: 0,
                              verticalAlign: 'middle',
                            }}
                          >
                            <MinusCircle size={16} />
                            Disabled
                          </span>
                        )}
                        {hasPendingCount && (
                          <span
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full text-xs font-medium"
                            style={{
                              background: 'rgba(245, 158, 11, 0.12)',
                              border: '1px solid rgba(245, 158, 11, 0.35)',
                              color: '#F59E0B',
                            }}
                          >
                            <Clock size={13} />
                            Has Pending
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="py-3 pr-6 align-middle">
                      {noActivity ? (
                        <div
                          className="flex items-center"
                          style={{
                            width: 225,
                            height: 64,
                            borderRadius: 8,
                            border: '1px solid #2D2D2D',
                            gap: 24,
                            padding: '20px 12px',
                            boxSizing: 'border-box',
                            color: '#98989A',
                            fontFamily: '"Inter Tight", sans-serif',
                            fontWeight: 600,
                            fontSize: 13,
                            lineHeight: '15px',
                            letterSpacing: 0,
                            verticalAlign: 'middle',
                          }}
                        >
                          <CircleDashed size={16} strokeWidth={1.5} style={{ flexShrink: 0 }} />
                          No activity yet
                        </div>
                      ) : (
                        <MetricGroup>
                          <MetricBar label="Accepted" pct={pct(accepted)} />
                          <MetricBar label="Pending" pct={pct(pending)} />
                          <MetricBar label="Declined" pct={pct(declined)} />
                        </MetricGroup>
                      )}
                    </td>
                    <td className="py-4 pr-4 align-middle whitespace-nowrap">
                      <div className="flex flex-col gap-0.5">
                        <div style={{ fontFamily: '"Inter Tight", sans-serif', fontWeight: 500, fontSize: 15, lineHeight: '20px', letterSpacing: 0, verticalAlign: 'middle', color: '#FFFFFF' }}>{formatRelative(u.last_feedback_at)}</div>
                        <div style={{ fontSize: 12, color: '#B9BABB' }}>{formatAbsolute(u.last_feedback_at)}</div>
                      </div>
                    </td>
                    <td className="py-3.5 pr-2 align-middle">
                      <div className="flex items-center gap-7">
                        <button
                          type="button"
                          title="Edit"
                          className="rounded-lg transition-colors hover:bg-gray-700/70"
                        >
                          <Pencil size={16} strokeWidth={1.75} color="#FFFFFF" />
                        </button>
                        <button
                          type="button"
                          title="More actions"
                          className="rounded-lg transition-colors hover:bg-gray-700/70"
                        >
                          <MoreHorizontal size={16} strokeWidth={1.75} color="#FFFFFF" />
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
              </>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};

export default MembersContributionsSection;
