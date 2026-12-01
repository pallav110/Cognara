import React, { useState, useMemo, useRef, useEffect } from 'react';
import {
  GraduationCap, Check, X, Search, AlertTriangle, CheckCircle,
  Database, User, RefreshCw, ChevronLeft, ChevronRight,
} from 'lucide-react';
import {
  useGetLearningItemsQuery,
  useReviewLearningMutation,
  useRemoveLearningMutation,
} from '../store/api/adminLearningApi';
import '../styles/darkThemePurple.css';

// ─── Constants ───────────────────────────────────────────────────────────────

const STATUS_STYLE = {
  pending:  { bg: 'rgba(245,158,11,0.12)', text: '#FBBF24', border: 'rgba(245,158,11,0.3)' },
  approved: { bg: 'rgba(16,185,129,0.12)', text: '#34d399', border: 'rgba(16,185,129,0.3)' },
  rejected: { bg: 'rgba(120,120,120,0.12)', text: '#94a3b8', border: 'rgba(120,120,120,0.3)' },
  removed:  { bg: 'rgba(239,68,68,0.12)',   text: '#f87171', border: 'rgba(239,68,68,0.3)' },
};

// learning_type enum + human labels (handbook §"learning_type values").
const LEARNING_TYPES = [
  { value: 'table_mapping',     label: 'Table mapping'     },
  { value: 'term_definition',   label: 'Term definition'   },
  { value: 'sort_rule',         label: 'Sort rule'         },
  { value: 'source_correction', label: 'Source correction' },
  { value: 'filter_rule',       label: 'Filter rule'       },
  { value: 'none',              label: 'Uncategorized'     },
];

const LEARNING_TYPE_LABEL = (value) =>
  LEARNING_TYPES.find((t) => t.value === value)?.label ?? (value || 'Uncategorized');

const TYPE_STYLE = { bg: 'rgba(142,81,255,0.12)', text: '#c4b5fd', border: 'var(--accent-purple-border)' };

const DEFAULT_LIMIT = 20;

// ─── Tiny helpers ─────────────────────────────────────────────────────────────

const fmtDate = (iso) => {
  if (!iso) return '—';
  try { return new Date(iso).toLocaleString(); } catch { return iso; }
};

const Badge = ({ label, style }) => (
  <span className="px-2 py-0.5 rounded-full text-xs font-semibold"
    style={{ background: style.bg, color: style.text, border: `1px solid ${style.border}` }}>
    {label}
  </span>
);

const Skeleton = ({ h = 'h-4', w = 'w-full', className = '' }) => (
  <div className={`rounded animate-pulse ${h} ${w} ${className}`}
    style={{ background: 'var(--skeleton-bg)' }} />
);

// Normalize the list response into an array regardless of envelope key.
const toArray = (data, ...keys) => {
  for (const k of keys) {
    if (Array.isArray(data?.[k])) return data[k];
  }
  if (Array.isArray(data)) return data;
  return [];
};

// ─── Review Modal (drawer) ────────────────────────────────────────────────────

const LearningReviewModal = ({
  item, companyCode, onClose, onSubmit, isSubmitting,
  onRemove, isRemoving, removeError, confirmingRemove, onConfirmRemove, onCancelRemove,
}) => {
  const [extractedRule, setExtractedRule] = useState(item?.extracted_rule ?? '');
  const [learningType,  setLearningType]  = useState(item?.learning_type ?? 'none');
  const [notes,         setNotes]         = useState(item?.review_notes ?? '');

  useEffect(() => {
    setExtractedRule(item?.extracted_rule ?? '');
    setLearningType(item?.learning_type ?? 'none');
    setNotes(item?.review_notes ?? '');
  }, [item]);

  if (!item) return null;

  const statusStyle = STATUS_STYLE[item.status] ?? STATUS_STYLE.pending;
  const isPending   = item.status === 'pending';
  const isApproved  = item.status === 'approved';
  // accept requires a non-empty extracted_rule (backend returns 400 otherwise).
  const acceptDisabled = isSubmitting || extractedRule.trim().length === 0;

  const submit = (decision) => {
    const payload = {
      learning_intent_id: item.id,
      decision,
      ...(companyCode ? { company_code: companyCode } : {}),
    };
    if (decision === 'accept') {
      payload.extracted_rule = extractedRule.trim();
      payload.learning_type  = learningType;
    }
    if (notes.trim()) payload.review_notes = notes.trim();
    onSubmit(payload);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      {/* Backdrop */}
      <div className="fixed inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />

      {/* Modal */}
      <div className="relative w-full max-w-xl max-h-[90vh] flex flex-col rounded-2xl shadow-2xl overflow-hidden"
        style={{ background: 'var(--secondary-bg)', border: '1px solid var(--border-color)' }}>

        {/* Header */}
        <div className="flex-shrink-0 flex items-center justify-between px-5 py-4 border-b"
          style={{ borderColor: 'var(--border-color)' }}>
          <div className="flex items-center gap-3">
            <GraduationCap size={16} style={{ color: 'var(--accent-purple-light)' }} />
            <span className="font-semibold text-sm" style={{ color: 'var(--primary-text)' }}>Review Learning Rule</span>
            <Badge label={item.status ?? 'pending'} style={statusStyle} />
            {item.learning_type && <Badge label={LEARNING_TYPE_LABEL(item.learning_type)} style={TYPE_STYLE} />}
          </div>
          <button onClick={onClose} className="p-1 rounded-md transition-colors"
            style={{ color: 'var(--muted-text)' }}
            onMouseEnter={(e) => e.currentTarget.style.color = 'var(--primary-text)'}
            onMouseLeave={(e) => e.currentTarget.style.color = 'var(--muted-text)'}>
            <X size={16} />
          </button>
        </div>

        {/* Scrollable body */}
        <div className="flex-1 overflow-y-auto p-5 space-y-4">

          {/* Meta row */}
          <div className="grid grid-cols-2 gap-3">
            <div className="rounded-lg p-3" style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
              <div className="text-xs mb-1" style={{ color: 'var(--muted-text)' }}>Submitted by</div>
              <div className="text-sm font-medium flex items-center gap-1.5 truncate" style={{ color: 'var(--primary-text)' }}>
                <User size={12} />{item.user_name ?? '—'}
              </div>
              {item.user_email && (
                <div className="text-xs mt-0.5 truncate" style={{ color: 'var(--muted-text)' }}>{item.user_email}</div>
              )}
            </div>
            <div className="rounded-lg p-3" style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
              <div className="text-xs mb-1" style={{ color: 'var(--muted-text)' }}>Connection</div>
              <div className="text-sm font-medium flex items-center gap-1.5 truncate" style={{ color: 'var(--primary-text)' }}>
                <Database size={12} />{item.connection_name ?? '—'}
              </div>
              <div className="text-xs mt-0.5" style={{ color: 'var(--muted-text)' }}>{fmtDate(item.created_at)}</div>
            </div>
          </div>

          {/* Original message (read-only) */}
          <div>
            <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--secondary-text)' }}>
              Original Message <span className="font-normal" style={{ color: 'var(--muted-text)' }}>(what the user typed)</span>
            </div>
            <div className="rounded-lg p-3 text-sm leading-relaxed"
              style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)' }}>
              {item.original_query || '—'}
            </div>
          </div>

          {/* Extracted rule (editable) */}
          <div>
            <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--accent-purple-light)' }}>
              Extracted Rule
              <span className="ml-1.5 font-normal" style={{ color: 'var(--muted-text)' }}>(editable — required to accept)</span>
            </div>
            <textarea
              value={extractedRule}
              onChange={(e) => setExtractedRule(e.target.value)}
              disabled={!isPending}
              rows={3}
              placeholder="When user asks about …, …"
              className="w-full rounded-lg p-3 text-sm resize-y outline-none disabled:opacity-70"
              style={{
                background: 'var(--card-bg)', border: '1px solid var(--border-color)',
                color: 'var(--primary-text)', fontFamily: 'inherit',
              }}
              onFocus={(e) => (e.target.style.borderColor = 'var(--accent-purple)')}
              onBlur={(e)  => (e.target.style.borderColor = 'var(--border-color)')}
            />
            {isPending && extractedRule.trim().length === 0 && (
              <div className="text-[11px] mt-1 flex items-center gap-1" style={{ color: '#fbbf24' }}>
                <AlertTriangle size={11} /> A rule is required before accepting.
              </div>
            )}
          </div>

          {/* Learning type */}
          <div>
            <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--secondary-text)' }}>Learning Type</div>
            <select
              value={learningType}
              onChange={(e) => setLearningType(e.target.value)}
              disabled={!isPending}
              className="w-full px-3 py-2 rounded-lg text-sm outline-none disabled:opacity-70"
              style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)' }}>
              {LEARNING_TYPES.map(({ value, label }) => (
                <option key={value} value={value}>{label}</option>
              ))}
            </select>
          </div>

          {/* Review notes */}
          <div>
            <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--secondary-text)' }}>
              Review Notes <span className="font-normal" style={{ color: 'var(--muted-text)' }}>(optional)</span>
            </div>
            <textarea
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              disabled={!isPending}
              rows={2}
              placeholder="Add internal notes…"
              className="w-full rounded-lg p-3 text-sm resize-none outline-none disabled:opacity-70"
              style={{
                background: 'var(--card-bg)', border: '1px solid var(--border-color)',
                color: 'var(--primary-text)', fontFamily: 'inherit',
              }}
              onFocus={(e) => (e.target.style.borderColor = 'var(--accent-purple)')}
              onBlur={(e)  => (e.target.style.borderColor = 'var(--border-color)')}
            />
          </div>

          {/* Reviewed/removed-by trail for non-pending items */}
          {!isPending && (item.reviewed_by_name || item.reviewed_at) && (
            <div className="text-xs" style={{ color: 'var(--muted-text)' }}>
              {item.status === 'removed' ? 'Removed' : 'Reviewed'}
              {item.reviewed_by_name ? ` by ${item.reviewed_by_name}` : ''}
              {item.reviewed_at ? ` · ${fmtDate(item.reviewed_at)}` : ''}
            </div>
          )}

          {removeError && (
            <div className="rounded-lg px-3 py-2 text-xs flex items-center gap-2"
              style={{ background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.25)', color: '#f87171' }}>
              <AlertTriangle size={13} /> Failed to remove — please try again.
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex-shrink-0 flex items-center justify-end gap-3 px-5 py-4 border-t"
          style={{ borderColor: 'var(--border-color)' }}>
          <button onClick={onClose} disabled={isSubmitting || isRemoving}
            className="px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-50 mr-auto"
            style={{ background: 'var(--hover-bg)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
            Close
          </button>
          {isPending && (
            <>
              <button onClick={() => submit('reject')} disabled={isSubmitting}
                className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold hover:opacity-90 disabled:opacity-50"
                style={{ background: 'rgba(239,68,68,0.12)', color: '#f87171', border: '1px solid rgba(239,68,68,0.35)' }}>
                {isSubmitting ? <RefreshCw size={13} className="animate-spin" /> : <X size={13} />} Reject
              </button>
              <button onClick={() => submit('accept')} disabled={acceptDisabled}
                title={extractedRule.trim().length === 0 ? 'Enter a rule before accepting' : undefined}
                className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold hover:opacity-90 disabled:opacity-50"
                style={{ background: 'rgba(16,185,129,0.15)', color: '#34d399', border: '1px solid rgba(16,185,129,0.4)' }}>
                {isSubmitting ? <RefreshCw size={13} className="animate-spin" /> : <Check size={13} />} Accept
              </button>
            </>
          )}
          {isApproved && !confirmingRemove && (
            <button onClick={onConfirmRemove} disabled={isRemoving}
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold hover:opacity-90 disabled:opacity-50"
              style={{ background: 'rgba(239,68,68,0.12)', color: '#f87171', border: '1px solid rgba(239,68,68,0.35)' }}>
              <X size={13} /> Remove
            </button>
          )}
          {isApproved && confirmingRemove && (
            <>
              <span className="text-xs" style={{ color: 'var(--muted-text)' }}>Remove this active rule?</span>
              <button onClick={onCancelRemove} disabled={isRemoving}
                className="px-3 py-2 rounded-lg text-sm font-medium disabled:opacity-50"
                style={{ background: 'var(--hover-bg)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
                Cancel
              </button>
              <button onClick={onRemove} disabled={isRemoving}
                className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold hover:opacity-90 disabled:opacity-50"
                style={{ background: 'rgba(239,68,68,0.15)', color: '#f87171', border: '1px solid rgba(239,68,68,0.4)' }}>
                {isRemoving ? <RefreshCw size={13} className="animate-spin" /> : <X size={13} />} Confirm Remove
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

// ─── Learning Review Queue ─────────────────────────────────────────────────────

const LearningQueue = ({ companyCode = '', refetchTrigger = 0 }) => {
  const [reviewStatus, setReviewStatus] = useState('pending');
  const [learningType, setLearningType] = useState('');
  const [connection,   setConnection]   = useState('');
  const [search,       setSearch]       = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [page,         setPage]         = useState(1);
  const [drawerItem,   setDrawerItem]   = useState(null);
  const [confirmingRemoveId, setConfirmingRemoveId] = useState(null);
  const [removeError, setRemoveError] = useState(false);
  const debounceRef = useRef(null);

  const [reviewLearning, { isLoading: isSubmitting }] = useReviewLearningMutation();
  const [removeLearning, { isLoading: isRemoving }] = useRemoveLearningMutation();

  const handleSearch = (v) => {
    setSearch(v);
    clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => { setDebouncedSearch(v); setPage(1); }, 350);
  };

  // Reset to first page whenever a filter changes.
  useEffect(() => { setPage(1); }, [reviewStatus, learningType, connection]);

  const params = useMemo(() => {
    const p = { page, limit: DEFAULT_LIMIT };
    if (companyCode)     p.company_code  = companyCode;
    if (reviewStatus)    p.status        = reviewStatus;
    if (learningType)    p.learning_type = learningType;
    if (connection)      p.connection_id = connection;
    if (debouncedSearch) p.search        = debouncedSearch;
    return p;
  }, [companyCode, reviewStatus, learningType, connection, debouncedSearch, page]);

  const { data, isLoading, isError, refetch } = useGetLearningItemsQuery(params, {
    refetchOnMountOrArgChange: true,
  });

  useEffect(() => {
    if (refetchTrigger > 0) refetch();
  }, [refetchTrigger]); // eslint-disable-line react-hooks/exhaustive-deps

  const items = useMemo(() => toArray(data, 'items', 'learning', 'results', 'data'), [data]);
  const totalPages = data?.pages ?? 1;
  const total = data?.total ?? items.length;

  const handleReview = async (payload) => {
    try {
      await reviewLearning(payload).unwrap();
      setDrawerItem(null);
      refetch();
    } catch (err) {
      console.error('Learning review failed:', err);
    }
  };

  const handleRemove = async (itemId) => {
    setRemoveError(false);
    try {
      await removeLearning({
        learning_intent_id: itemId,
        ...(companyCode ? { company_code: companyCode } : {}),
      }).unwrap();
      setConfirmingRemoveId(null);
      setDrawerItem(null);
      refetch();
    } catch (err) {
      console.error('Remove learning rule failed:', err);
      setRemoveError(true);
    }
  };

  const quickReview = async (item, decision) => {
    // Quick reject is always safe; quick accept needs a stored rule, otherwise
    // open the drawer so the admin can enter one (backend 400s on empty rule).
    if (decision === 'accept' && !(item.extracted_rule && item.extracted_rule.trim())) {
      setDrawerItem(item);
      return;
    }
    try {
      const payload = {
        learning_intent_id: item.id,
        decision,
        ...(companyCode ? { company_code: companyCode } : {}),
      };
      if (decision === 'accept') {
        payload.extracted_rule = item.extracted_rule.trim();
        if (item.learning_type) payload.learning_type = item.learning_type;
      }
      await reviewLearning(payload).unwrap();
      refetch();
    } catch (err) {
      console.error('Quick review failed:', err);
    }
  };

  return (
    <>
      <div className="rounded-xl p-5"
        style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
        {/* Header */}
        <div className="mb-4">
          <h3 className="text-sm font-semibold" style={{ color: 'var(--primary-text)' }}>Learning Review Queue</h3>
          <p className="text-xs mt-0.5" style={{ color: 'var(--muted-text)' }}>
            Rules users teach in chat. Accept to make them live for future queries, or decline to discard.
          </p>
        </div>

        {/* Filters */}
        <div className="flex items-center gap-2 mb-4 flex-wrap">
          {/* Status tabs */}
          <div className="flex rounded-lg overflow-hidden border" style={{ borderColor: 'var(--border-color)' }}>
            {[
              { value: 'pending',  label: 'Pending'  },
              { value: 'approved', label: 'Approved' },
              { value: 'rejected', label: 'Rejected' },
              { value: 'removed',  label: 'Removed'  },
              { value: '',         label: 'All'      },
            ].map(({ value, label }) => (
              <button key={value} onClick={() => setReviewStatus(value)}
                className="px-3 py-1.5 text-xs font-medium transition-all"
                style={{
                  background: reviewStatus === value ? 'var(--accent-purple-bg)' : 'transparent',
                  color: reviewStatus === value ? 'var(--accent-purple-light)' : 'var(--secondary-text)',
                  borderRight: '1px solid var(--border-color)',
                }}>
                {label}
              </button>
            ))}
          </div>

          {/* Learning type filter */}
          <select value={learningType} onChange={(e) => setLearningType(e.target.value)}
            className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
            style={{ background: 'var(--hover-bg)', border: '1px solid var(--border-color)', color: 'var(--secondary-text)' }}>
            <option value="">All types</option>
            {LEARNING_TYPES.map(({ value, label }) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>

          {/* Connection filter */}
          <input value={connection} onChange={(e) => setConnection(e.target.value.replace(/[^0-9]/g, ''))}
            placeholder="Connection ID…"
            inputMode="numeric"
            className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
            style={{ background: 'var(--hover-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)', width: 120 }} />

          {/* Search */}
          <div className="relative ml-auto">
            <Search size={12} className="absolute left-2.5 top-1/2 -translate-y-1/2" style={{ color: 'var(--muted-text)' }} />
            <input value={search} onChange={(e) => handleSearch(e.target.value)}
              placeholder="Search…"
              className="pl-7 pr-3 py-1.5 rounded-lg text-xs outline-none"
              style={{ background: 'var(--hover-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)', width: 160 }} />
          </div>
        </div>

        {isError && (
          <div className="rounded-lg px-4 py-3 text-xs flex items-center gap-2 mb-3"
            style={{ background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.25)', color: '#f87171' }}>
            <AlertTriangle size={13} /> Failed to load learning rules. <button onClick={refetch} className="underline ml-1">Retry</button>
          </div>
        )}

        {/* Cards */}
        <div className="flex flex-col gap-3">
          {isLoading ? (
            [...Array(3)].map((_, i) => (
              <div key={i} className="rounded-xl p-4 space-y-3" style={{ border: '1px solid var(--border-color)', background: 'var(--secondary-bg)' }}>
                <div className="flex items-center gap-3">
                  <Skeleton h="h-4" w="w-32" /><Skeleton h="h-4" w="w-20" /><Skeleton h="h-4" w="w-16" />
                </div>
                <Skeleton h="h-12" />
              </div>
            ))
          ) : items.length === 0 ? (
            <div className="py-12 text-center rounded-xl" style={{ border: '1px solid var(--border-color)' }}>
              <CheckCircle size={32} className="mx-auto mb-3" style={{ color: 'var(--muted-text)', opacity: 0.4 }} />
              <p className="text-sm font-medium" style={{ color: 'var(--secondary-text)' }}>
                {reviewStatus === 'pending' ? 'No pending rules — queue is clear!' : 'No learning rules found'}
              </p>
            </div>
          ) : (
            items.map((item) => {
              const ss = STATUS_STYLE[item.status] ?? STATUS_STYLE.pending;
              const isPending = item.status === 'pending';

              return (
                <div key={item.id}
                  className="rounded-xl overflow-hidden transition-all duration-200"
                  style={{ border: '1px solid var(--border-color)', background: 'var(--secondary-bg)' }}>

                  {/* Card header */}
                  <div className="flex items-center gap-2 px-4 pt-3 pb-2 flex-wrap">
                    <span className="text-sm font-semibold truncate max-w-[200px]" style={{ color: 'var(--primary-text)' }}>
                      {item.user_name ?? '—'}
                    </span>
                    {item.connection_name && (
                      <span className="flex items-center gap-1 text-xs" style={{ color: 'var(--muted-text)' }}>
                        <Database size={11} />{item.connection_name}
                      </span>
                    )}
                    <Badge label={item.status ?? 'pending'} style={ss} />
                    {item.learning_type && <Badge label={LEARNING_TYPE_LABEL(item.learning_type)} style={TYPE_STYLE} />}
                    <span className="text-xs ml-auto" style={{ color: 'var(--muted-text)' }}>{fmtDate(item.created_at)}</span>
                  </div>

                  {/* Body: original message + extracted rule */}
                  <div className="grid grid-cols-2 gap-2 px-4 pb-3 cursor-pointer" onClick={() => setDrawerItem(item)}>
                    <div className="rounded-lg p-2.5 min-h-[64px] hover:brightness-110 transition-all"
                      style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
                      <div className="text-[10px] font-semibold mb-1 uppercase tracking-wide" style={{ color: 'var(--muted-text)' }}>
                        Original Message
                      </div>
                      <p className="text-xs leading-relaxed line-clamp-3" style={{ color: 'var(--primary-text)' }}>
                        {item.original_query || <span style={{ color: 'var(--muted-text)' }}>—</span>}
                      </p>
                    </div>
                    <div className="rounded-lg p-2.5 min-h-[64px] hover:brightness-110 transition-all"
                      style={{ background: 'rgba(142,81,255,0.06)', border: '1px solid var(--accent-purple-border)' }}>
                      <div className="text-[10px] font-semibold mb-1 uppercase tracking-wide" style={{ color: 'var(--accent-purple-light)' }}>
                        Extracted Rule
                      </div>
                      <p className="text-xs leading-relaxed line-clamp-3" style={{ color: 'var(--primary-text)' }}>
                        {item.extracted_rule || <span style={{ color: 'var(--muted-text)' }}>— (add one before accepting)</span>}
                      </p>
                    </div>
                  </div>

                  {/* Footer: actions */}
                  <div className="flex items-center justify-end gap-2 px-4 py-2.5 border-t"
                    style={{ borderColor: 'var(--border-color)' }}>
                    {isPending ? (
                      <>
                        <button
                          onClick={() => quickReview(item, 'reject')}
                          disabled={isSubmitting}
                          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90 disabled:opacity-50"
                          style={{ background: 'rgba(239,68,68,0.12)', color: '#f87171', border: '1px solid rgba(239,68,68,0.35)' }}>
                          <X size={12} /> Reject
                        </button>
                        <button
                          onClick={() => quickReview(item, 'accept')}
                          disabled={isSubmitting}
                          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90 disabled:opacity-50"
                          style={{ background: 'rgba(16,185,129,0.15)', color: '#34d399', border: '1px solid rgba(16,185,129,0.4)' }}>
                          <Check size={12} /> Accept
                        </button>
                      </>
                    ) : (
                      <>
                        {item.status === 'approved' && (
                          <button
                            onClick={() => { setDrawerItem(item); setConfirmingRemoveId(item.id); setRemoveError(false); }}
                            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90"
                            style={{ background: 'rgba(239,68,68,0.12)', color: '#f87171', border: '1px solid rgba(239,68,68,0.35)' }}>
                            <X size={12} /> Remove
                          </button>
                        )}
                        <button
                          onClick={() => setDrawerItem(item)}
                          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90"
                          style={{ background: 'rgba(142,81,255,0.12)', color: 'var(--accent-purple-light)', border: '1px solid var(--accent-purple-border)' }}>
                          View
                        </button>
                      </>
                    )}
                  </div>
                </div>
              );
            })
          )}
        </div>

        {/* Pagination */}
        {!isLoading && items.length > 0 && totalPages > 1 && (
          <div className="flex items-center justify-between mt-4 pt-3 border-t" style={{ borderColor: 'var(--border-color)' }}>
            <span className="text-xs" style={{ color: 'var(--muted-text)' }}>
              Page {page} of {totalPages} · {total} total
            </span>
            <div className="flex items-center gap-2">
              <button
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                disabled={page <= 1}
                className="flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs font-medium transition-all disabled:opacity-40"
                style={{ background: 'var(--hover-bg)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
                <ChevronLeft size={13} /> Prev
              </button>
              <button
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                disabled={page >= totalPages}
                className="flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs font-medium transition-all disabled:opacity-40"
                style={{ background: 'var(--hover-bg)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
                Next <ChevronRight size={13} />
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Review Modal */}
      {drawerItem && (
        <LearningReviewModal
          item={items.find((it) => it.id === drawerItem.id) || drawerItem}
          companyCode={companyCode}
          onClose={() => { setDrawerItem(null); setConfirmingRemoveId(null); setRemoveError(false); }}
          onSubmit={handleReview}
          isSubmitting={isSubmitting}
          isRemoving={isRemoving}
          removeError={removeError}
          confirmingRemove={confirmingRemoveId === drawerItem.id}
          onConfirmRemove={() => { setConfirmingRemoveId(drawerItem.id); setRemoveError(false); }}
          onCancelRemove={() => setConfirmingRemoveId(null)}
          onRemove={() => handleRemove(drawerItem.id)}
        />
      )}
    </>
  );
};

export { LearningQueue };
export default LearningQueue;
