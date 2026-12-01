import React, { useEffect, useMemo, useState } from 'react';
import {
  BookOpen,
  Check,
  CheckCheck,
  ChevronDown,
  Clock,
  Database,
  GitMerge,
  Loader2,
  Pencil,
  Rocket,
  Route,
  Ruler,
  Shield,
  Users,
  X,
} from 'lucide-react';
import {
  formatReviewStatusLabel,
  getAsyncSubmitJob,
  resolveFinalReviewSubmitProgressPercent,
  resolveFinalReviewSubmitPhaseLabel,
  formatFinalReviewSubmitEta,
  finalReviewAsyncSubmitInFlight,
} from '../utils/kbPipelineApi';
import {
  businessAuthorityRows,
  businessMetricFields,
} from '../utils/safeBusinessCopy';
import { formatElapsedDuration, parseBackendTimestamp } from '../utils/timeFormatter';

/** Final Review groups — all normalized buckets including entities. */
const GROUP_META = [
  { key: 'tables', label: 'Business entities', icon: Database },
  { key: 'columns', label: 'Columns', icon: Database },
  { key: 'relationships', label: 'Business relationships', icon: GitMerge },
  { key: 'joins', label: 'Joins', icon: GitMerge },
  { key: 'metrics', label: 'Metrics', icon: Ruler },
  { key: 'kpi', label: 'KPIs', icon: Ruler },
  { key: 'flow_states', label: 'Workflows / statuses', icon: Route },
  { key: 'glossary', label: 'Business concepts', icon: BookOpen },
  { key: 'business_rules', label: 'Business rules', icon: BookOpen },
  { key: 'role_semantics', label: 'Role mappings', icon: Users },
  { key: 'derived_logic', label: 'Derived logic', icon: BookOpen },
  { key: 'mandatory_filter', label: 'Mandatory filters', icon: BookOpen },
  { key: 'constraint', label: 'Constraints', icon: Shield },
];

const PIPELINE_STEPS = [
  'Created',
  'Schema analysis',
  'Join detection',
  'Semantic enrichment',
  'Graph projection',
  'Final review',
  'Published',
];

/** Edit form — business fields only. No formula_sql / join_sql / table.column. */
const EDIT_FIELDS_BY_DOMAIN = {
  entity: [
    { key: 'business_name', label: 'Business name', type: 'text' },
    { key: 'business_description', label: 'Meaning', type: 'textarea' },
    { key: 'is_sensitive', label: 'Sensitive', type: 'boolean' },
  ],
  relationship: [
    { key: 'relationship', label: 'Relationship', type: 'textarea' },
  ],
  flow_state: [
    { key: 'name', label: 'Name', type: 'text' },
    { key: 'description', label: 'Meaning', type: 'textarea' },
  ],
  role_semantics: [
    { key: 'name', label: 'Role name', type: 'text' },
    { key: 'description', label: 'Meaning', type: 'textarea' },
    { key: 'synonyms', label: 'Also known as', type: 'text' },
  ],
  constraint: [
    { key: 'name', label: 'Name', type: 'text' },
    { key: 'description', label: 'Meaning', type: 'textarea' },
  ],
  metric: [
    { key: 'name', label: 'Name', type: 'text' },
    { key: 'description', label: 'Meaning', type: 'textarea' },
    { key: 'synonyms', label: 'Also known as', type: 'text' },
    { key: 'business_entity', label: 'Measures', type: 'text' },
    { key: 'business_grain', label: 'Counting level', type: 'text' },
    { key: 'valid_dimensions', label: 'Can be analyzed by', type: 'text' },
    { key: 'time_basis', label: 'Time basis', type: 'text' },
    { key: 'currency', label: 'Currency', type: 'text' },
    { key: 'unit', label: 'Unit', type: 'text' },
  ],
};

EDIT_FIELDS_BY_DOMAIN.kpi = EDIT_FIELDS_BY_DOMAIN.metric;
EDIT_FIELDS_BY_DOMAIN.kpi_target = EDIT_FIELDS_BY_DOMAIN.metric;
EDIT_FIELDS_BY_DOMAIN.business_rule = EDIT_FIELDS_BY_DOMAIN.metric;
EDIT_FIELDS_BY_DOMAIN.glossary = EDIT_FIELDS_BY_DOMAIN.metric;
EDIT_FIELDS_BY_DOMAIN.derived_logic = EDIT_FIELDS_BY_DOMAIN.metric;
EDIT_FIELDS_BY_DOMAIN.mandatory_filter = EDIT_FIELDS_BY_DOMAIN.metric;

function formatDuration(startedAt, endedAt) {
  return formatElapsedDuration(startedAt, endedAt);
}

function formatTime(ts) {
  if (!ts) return null;
  try {
    const date = parseBackendTimestamp(ts);
    if (!date) return null;
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch {
    return null;
  }
}

function reviewStatusBadgeClass(statusLabel) {
  const key = String(statusLabel || '');
  if (key === 'stale') return 'text-amber-300 bg-amber-500/15';
  if (key === 'approved') return 'text-emerald-300 bg-emerald-500/15';
  if (key === 'rejected') return 'text-red-300 bg-red-500/15';
  if (key === 'pending_review' || key === 'pending_approval' || key === 'pending_review_manual') {
    return 'text-sky-300 bg-sky-500/15';
  }
  return 'text-gray-400 bg-white/5';
}

function decisionKeyForItem(item) {
  return item.item_id || item.record_key;
}

function defaultDecisions(items) {
  const next = {};
  for (const item of items) {
    if (!item.pending) continue;
    next[decisionKeyForItem(item)] = { action: null, patch: {} };
  }
  return next;
}

function patchFieldsFor(item) {
  return EDIT_FIELDS_BY_DOMAIN[item.domain] || EDIT_FIELDS_BY_DOMAIN.metric;
}

function actionAllowed(item, action) {
  const allowed = item.allowed_actions;
  if (!Array.isArray(allowed) || allowed.length === 0) return false;
  return allowed.includes(action);
}

function AuthorityTriple({ authorityView, authority }) {
  const rows = businessAuthorityRows(authorityView, authority);
  if (!rows.length) return null;
}

function MetricBusinessFields({ proposedFields, display }) {
  const rows = businessMetricFields(proposedFields, display);
  if (!rows.length) return null;
  return (
    <div className="mt-2 grid gap-1.5">
      {rows.map((row) => (
        <div key={row.label} className="min-w-0">
          <p className="text-[10px] uppercase tracking-wide text-gray-500">{row.label}</p>
          <p className="text-xs text-gray-300 leading-snug">{row.value}</p>
        </div>
      ))}
    </div>
  );
}

function ReviewItemRow({
  item,
  decision,
  isEditing,
  disabled,
  canAct,
  onSetAction,
  onSetPatchField,
}) {
  const action = decision?.action;
  const fields = patchFieldsFor(item);
  const pf = item.proposed_fields || {};
  const display = item.display || {};
  const title = display.title || item.label || 'Untitled';
  const summary = display.summary
    || item.authority_view?.ai_proposal
    || item.description
    || null;
  const kind = item.display_kind || display.kind || item.domain || 'Item';
  const showMetricFields = item.domain === 'metric' || item.domain === 'kpi' || item.domain === 'kpi_target';
  const reviewReasons = item.review_reasons || [];
  const approveBlocked = item.structurally_unsafe || (item.metric_contract_gaps || []).length > 0;

  return (
    <div
      className={`border-b border-white/5 last:border-0 px-4 py-3 ${
        item.read_only ? 'opacity-60' : ''
      }`}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="text-[10px] font-semibold text-[#8E51FF] uppercase tracking-wide">
             
            </span>
            
            {item.read_only && (
              <span className="text-[10px] font-semibold text-gray-500 bg-white/5 px-1.5 py-0.5 rounded">
                read-only
              </span>
            )}
          </div>
          <p className="text-lg text-gray-400 font-medium mt-1 leading-snug">
            {title}
            {summary && summary !== title && (
              <span className="text-lg text-white font-normal"> :  {summary}</span>
            )}
          </p>
          
          <AuthorityTriple authorityView={item.authority_view} authority={item.authority} />
          {showMetricFields && (
            <MetricBusinessFields proposedFields={pf} display={display} />
          )}
        </div>

        {item.pending && canAct && (
          <div className="flex items-center gap-1 shrink-0">
            {actionAllowed(item, 'approve') && (
              <button
                type="button"
                disabled={disabled || approveBlocked}
                title={approveBlocked ? 'Incomplete or needs clarification' : undefined}
                onClick={() => {
                  if (approveBlocked) return;
                  onSetAction(decisionKeyForItem(item), 'approve');
                }}
                className={`px-2 py-1 rounded text-[11px] font-medium border transition-colors ${
                  action === 'approve'
                    ? 'bg-emerald-500/20 border-emerald-500/40 text-emerald-300'
                    : approveBlocked
                      ? 'border-white/5 text-gray-600 cursor-not-allowed opacity-40'
                      : 'border-white/10 text-gray-400 hover:bg-white/5'
                }`}
              >
                <span className="inline-flex items-center gap-1"><Check className="w-3 h-3" /> Approve</span>
              </button>
            )}
            {actionAllowed(item, 'edit') && (
              <button
                type="button"
                disabled={disabled}
                onClick={() => onSetAction(decisionKeyForItem(item), 'edit')}
                className={`px-2 py-1 rounded text-[11px] font-medium border transition-colors ${
                  action === 'edit'
                    ? 'bg-[#8E51FF]/20 border-[#8E51FF]/40 text-[#c4b5fd]'
                    : 'border-white/10 text-gray-400 hover:bg-white/5'
                }`}
              >
                <span className="inline-flex items-center gap-1"><Pencil className="w-3 h-3" /> Request change</span>
              </button>
            )}
            {actionAllowed(item, 'reject') && (
              <button
                type="button"
                disabled={disabled}
                onClick={() => onSetAction(decisionKeyForItem(item), 'reject')}
                className={`px-2 py-1 rounded text-[11px] font-medium border transition-colors ${
                  action === 'reject'
                    ? 'bg-red-500/20 border-red-500/40 text-red-300'
                    : 'border-white/10 text-gray-400 hover:bg-white/5'
                }`}
              >
                <span className="inline-flex items-center gap-1"><X className="w-3 h-3" /> Reject</span>
              </button>
            )}
          </div>
        )}
      </div>

      

      {isEditing && (
        <div className="mt-3 grid gap-2 rounded-lg border border-[#8E51FF]/20 bg-[#8E51FF]/5 p-3">
          {fields.map((field) => {
            const current = decision?.patch?.[field.key];
            const baseline = pf[field.key]
              ?? (field.key === 'name' ? pf.rule_name || pf.business_name : undefined)
              ?? (field.key === 'business_description' ? pf.business_description || pf.description || display.summary : undefined)
              ?? (field.key === 'relationship' ? pf.relationship || display.summary : undefined)
              ?? (field.key === 'business_entity' ? pf.business_entity || pf.base_entity : undefined)
              ?? (field.key === 'business_grain' ? pf.business_grain || pf.entity_grain : undefined);
            const value = current !== undefined ? current : (baseline ?? '');
            if (field.type === 'boolean') {
              return (
                <label key={field.key} className="flex items-center gap-2 text-xs text-gray-300">
                  <input
                    type="checkbox"
                    disabled={disabled}
                    checked={Boolean(value)}
                    onChange={(e) => onSetPatchField(decisionKeyForItem(item), field.key, e.target.checked)}
                  />
                  {field.label}
                </label>
              );
            }
            if (field.type === 'textarea') {
              return (
                <label key={field.key} className="block text-xs text-gray-400">
                  {field.label}
                  <textarea
                    disabled={disabled}
                    rows={2}
                    value={value ?? ''}
                    onChange={(e) => onSetPatchField(decisionKeyForItem(item), field.key, e.target.value)}
                    className="mt-1 w-full px-2 py-1.5 rounded-md bg-[#1a1b1e] border border-white/10 text-sm text-gray-200 focus:outline-none focus:border-[#8E51FF]/50"
                  />
                </label>
              );
            }
            return (
              <label key={field.key} className="block text-xs text-gray-400">
                {field.label}
                <input
                  type="text"
                  disabled={disabled}
                  value={Array.isArray(value) ? value.join(', ') : (value ?? '')}
                  onChange={(e) => onSetPatchField(decisionKeyForItem(item), field.key, e.target.value)}
                  className="mt-1 w-full px-2 py-1.5 rounded-md bg-[#1a1b1e] border border-white/10 text-sm text-gray-200 focus:outline-none focus:border-[#8E51FF]/50"
                />
              </label>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default function FinalReviewPanel({
  groups = {},
  loading = false,
  loadingMessage = null,
  publishing = false,
  error = null,
  runStatus = null,
  connection = null,
  reviewSummary = null,
  reviewBatch = null,
  canAct = true,
  ownershipMessage = null,
  onSubmitDecisions,
  onRefreshReview,
  onLoadReviewBatch,
}) {
  const flat = useMemo(
    () => GROUP_META.flatMap(({ key }) => (groups[key] || []).map((r) => ({ ...r, _group: key }))),
    [groups],
  );

  const pendingItems = useMemo(() => flat.filter((r) => r.pending), [flat]);
  const readOnlyItems = useMemo(() => flat.filter((r) => r.read_only || !r.pending), [flat]);

  const [decisions, setDecisions] = useState(() => defaultDecisions(pendingItems));
  const [showCandidates, setShowCandidates] = useState(true);
  const [editingKey, setEditingKey] = useState(null);
  const totalInSnapshot = reviewSummary?.total != null
    ? Number(reviewSummary.total)
    : pendingItems.length;
  const explicitRequired = reviewSummary?.explicit_required_estimate;

  const pendingKey = pendingItems.map((i) => decisionKeyForItem(i)).join('|');
  useEffect(() => {
    setDecisions(defaultDecisions(pendingItems));
    setEditingKey(null);
  }, [pendingKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const unapprovedRejectableCount = useMemo(
    () => pendingItems.filter((item) => {
      const d = decisions[decisionKeyForItem(item)];
      if (d?.action === 'approve') return false;
      return actionAllowed(item, 'reject');
    }).length,
    [pendingItems, decisions],
  );

  const explicitDecisionCount = useMemo(
    () => pendingItems.filter((item) => {
      const d = decisions[decisionKeyForItem(item)];
      return Boolean(d?.action);
    }).length,
    [pendingItems, decisions],
  );

  const frSubmitJob = getAsyncSubmitJob(runStatus, 'final_review');
  const submitAsyncActive = publishing || finalReviewAsyncSubmitInFlight(runStatus);
  const submitPct = submitAsyncActive
    ? resolveFinalReviewSubmitProgressPercent(frSubmitJob)
    : null;
  const submitPhaseLabel = submitAsyncActive
    ? resolveFinalReviewSubmitPhaseLabel(frSubmitJob)
    : null;
  const submitEta = submitAsyncActive ? formatFinalReviewSubmitEta(frSubmitJob) : null;
  const submitElapsed = submitAsyncActive
    ? formatElapsedDuration(frSubmitJob?.submitted_at)
    : null;

  const setAction = (recordKey, action) => {
    setDecisions((prev) => ({
      ...prev,
      [recordKey]: {
        action,
        patch: action === 'edit' ? (prev[recordKey]?.patch || {}) : {},
      },
    }));
    if (action === 'edit') setEditingKey(recordKey);
    else if (editingKey === recordKey) setEditingKey(null);
  };

  const setPatchField = (recordKey, field, value) => {
    setDecisions((prev) => ({
      ...prev,
      [recordKey]: {
        action: 'edit',
        patch: { ...(prev[recordKey]?.patch || {}), [field]: value },
      },
    }));
  };

  const applyBulkAction = (action) => {
    setDecisions((prev) => {
      const next = { ...prev };
      for (const item of pendingItems) {
        if (!item.pending) continue;
        if (!actionAllowed(item, action)) continue;
        if (action === 'approve') {
          const blocked = item.structurally_unsafe || (item.metric_contract_gaps || []).length > 0;
          if (blocked) continue;
        }
        next[decisionKeyForItem(item)] = { action, patch: {} };
      }
      return next;
    });
    setEditingKey(null);
  };

  /** Set Reject on every pending row that is not already Approved (e.g. after Approve all). */
  const applyRejectUnapproved = () => {
    setDecisions((prev) => {
      const next = { ...prev };
      for (const item of pendingItems) {
        if (!item.pending) continue;
        const key = decisionKeyForItem(item);
        if (prev[key]?.action === 'approve') continue;
        if (!actionAllowed(item, 'reject')) continue;
        next[key] = { action: 'reject', patch: {} };
      }
      return next;
    });
    setEditingKey(null);
  };

  const buildExplicitDecisions = () => pendingItems
    .map((item) => {
      const d = decisions[decisionKeyForItem(item)] || { action: null };
      if (!d.action) return null;
      const out = {
        item_id: item.item_id,
        record_key: item.record_key,
        action: d.action,
      };
      if (d.action === 'edit') out.patch = d.patch || {};
      return out;
    })
    .filter(Boolean);

  const submitReady = pendingItems.length === 0 || pendingItems.every((item) => {
    const d = decisions[decisionKeyForItem(item)];
    if (!d?.action) return false;
    if (d.action === 'approve') {
      const blocked = item.structurally_unsafe || (item.metric_contract_gaps || []).length > 0;
      return !blocked;
    }
    if (d.action === 'edit') return Object.keys(d.patch || {}).length > 0;
    return true;
  });

  const handleSubmit = () => {
    onSubmitDecisions?.(buildExplicitDecisions());
  };

  const progress = runStatus?.progress_percent ?? runStatus?.percent ?? 90;
  const step = runStatus?.progress_step ?? 6;
  const totalSteps = runStatus?.progress_total_steps ?? 7;
  const duration = formatDuration(runStatus?.started_at, runStatus?.updated_at);
  const startedTime = formatTime(runStatus?.started_at);
  const updatedTime = formatTime(runStatus?.updated_at);
  const hasItems = flat.length > 0;
  const hasGroupItems = GROUP_META.some(({ key }) => (groups[key] || []).length > 0);
  const disabled = publishing || loading || !canAct;

  if (loading && !hasGroupItems) {
    return (
      <div className="flex flex-col items-center justify-center py-20 gap-3 text-center">
        <Loader2 className="w-6 h-6 text-[#8E51FF] animate-spin" />
        <p className="text-sm text-gray-400">{loadingMessage || 'Preparing business review…'}</p>
      </div>
    );
  }

  return (
    <div className="flex flex-col flex-1 min-h-0 bg-[#1a1b1e]">
      <div className="flex-1 overflow-y-auto min-h-0">
        <div className="px-8 pt-8 pb-6 space-y-6">
          <div className="flex items-start gap-4">
            <div className="w-10 h-10 rounded-full bg-[#8E51FF]/10 flex items-center justify-center shrink-0 mt-0.5">
              <Rocket className="w-5 h-5 text-[#8E51FF]" />
            </div>
            <div>
              <h2 className="text-lg font-semibold text-white">Final review</h2>
              <p className="text-sm text-gray-500 mt-0.5">
                Approve, request a change, or reject each business definition before publishing.
              </p>
            </div>
          </div>

          <div className="rounded-xl border border-white/10 bg-[#25262A] p-4 space-y-3">
            <div className="flex items-center justify-between text-xs">
              <span className="font-medium text-gray-300">Pipeline progress</span>
              <span className="font-semibold text-[#8E51FF]">Step {step}/{totalSteps}</span>
            </div>
            <div className="w-full bg-[#8E51FF]/10 rounded-full h-2 overflow-hidden">
              <div
                className="h-full bg-[#8E51FF] rounded-full transition-all duration-700"
                style={{ width: `${progress}%` }}
              />
            </div>
            <div className="flex items-center justify-between gap-1 mt-1">
              {PIPELINE_STEPS.map((label, i) => {
                const done = i < step;
                const current = i === step - 1;
                return (
                  <div key={label} className="flex flex-col items-center gap-1 flex-1 min-w-0">
                    <div className={`w-2 h-2 rounded-full transition-colors ${
                      done ? 'bg-[#8E51FF]' : current ? 'bg-[#8E51FF]/40' : 'bg-gray-200'
                    }`} />
                    <span className={`text-[9px] leading-tight hidden sm:block truncate w-full text-center ${
                      current ? 'text-[#8E51FF] font-semibold' : done ? 'text-gray-500' : 'text-gray-300'
                    }`}>{label}</span>
                  </div>
                );
              })}
            </div>
          </div>

          <div className="rounded-xl border border-white/10 bg-[#25262A] divide-y divide-white/5">
            <div className="px-4 py-2.5 text-xs font-semibold text-gray-500 uppercase tracking-wide">Run details</div>
            {connection && (
              <div className="flex items-center gap-3 px-4 py-3">
                <Database className="w-4 h-4 text-gray-400 shrink-0" />
                <div className="flex-1 min-w-0">
                  <p className="text-xs font-medium text-gray-300">{connection.connection_name || connection.name || `Connection ${connection.id}`}</p>
                  {connection.db_type && <p className="text-[11px] text-gray-400 mt-0.5">{connection.db_type}</p>}
                </div>
              </div>
            )}
            {(startedTime || duration) && (
              <div className="flex items-center gap-3 px-4 py-3">
                <Clock className="w-4 h-4 text-gray-400 shrink-0" />
                <div className="flex-1 min-w-0">
                  <p className="text-xs font-medium text-gray-300">
                    {startedTime ? `Started at ${startedTime}` : 'Run timing'}
                    {updatedTime && updatedTime !== startedTime ? ` · reached review at ${updatedTime}` : ''}
                  </p>
                  {duration && <p className="text-[11px] text-gray-400 mt-0.5">Total elapsed: {duration}</p>}
                </div>
              </div>
            )}
          </div>

          {!canAct && ownershipMessage && (
            <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-sm text-amber-200">
              {ownershipMessage}
            </div>
          )}

          {hasGroupItems && (
            <div>
              <button
                type="button"
                onClick={() => setShowCandidates((v) => !v)}
                className="w-full flex items-center justify-between px-4 py-3 rounded-xl bg-[#1f2024] hover:bg-white/5 border border-white/10 transition-colors"
              >
                <div className="flex items-center gap-2">
                  <CheckCheck className="w-4 h-4 text-gray-400" />
                  <span className="text-sm font-medium text-gray-300">Business definitions</span>
                  <span className="text-xs text-gray-400">
                    {pendingItems.length} pending
                    {totalInSnapshot > pendingItems.length ? ` · ${totalInSnapshot} total in review` : ''}
                    {explicitRequired != null ? ` · ~${explicitRequired} need your judgment` : ''}
                    {readOnlyItems.length > 0 ? ` · ${readOnlyItems.length} read-only` : ''}
                  </span>
                </div>
                <ChevronDown className={`w-4 h-4 text-gray-400 transition-transform ${showCandidates ? 'rotate-180' : ''}`} />
              </button>

              {reviewBatch && reviewBatch.total_batches > 1 && onLoadReviewBatch && (
                <div className="mt-2 flex items-center justify-between gap-2 text-xs text-gray-400 px-1">
                  <span>
                    Batch {(reviewBatch.batch_index ?? 0) + 1} of {reviewBatch.total_batches}
                  </span>
                  <div className="flex gap-1">
                    <button
                      type="button"
                      disabled={(reviewBatch.batch_index ?? 0) <= 0 || disabled}
                      onClick={() => onLoadReviewBatch((reviewBatch.batch_index ?? 0) - 1)}
                      className="px-2 py-1 rounded border border-white/10 hover:bg-white/5 disabled:opacity-40"
                    >
                      Previous
                    </button>
                    <button
                      type="button"
                      disabled={(reviewBatch.batch_index ?? 0) >= reviewBatch.total_batches - 1 || disabled}
                      onClick={() => onLoadReviewBatch((reviewBatch.batch_index ?? 0) + 1)}
                      className="px-2 py-1 rounded border border-white/10 hover:bg-white/5 disabled:opacity-40"
                    >
                      Next
                    </button>
                  </div>
                </div>
              )}

              {showCandidates && (
                <div className="mt-3 space-y-2">
                  {GROUP_META.map(({ key, label, icon: Icon }) => {
                    const items = groups[key] || [];
                    if (!items.length) return null;
                    return (
                      <div key={key} className="rounded-xl border border-white/10 bg-[#25262A] overflow-hidden">
                        <div className="px-4 py-2.5 border-b border-white/5 bg-[#1f2024] flex items-center gap-2">
                          <Icon className="w-3.5 h-3.5 text-gray-400" />
                          <span className="text-xs font-semibold text-gray-300">{label}</span>
                          <span className="text-xs text-gray-400">{items.length}</span>
                        </div>
                        {items.map((item) => (
                          <ReviewItemRow
                            key={decisionKeyForItem(item)}
                            item={item}
                            decision={decisions[decisionKeyForItem(item)]}
                            isEditing={editingKey === decisionKeyForItem(item) && decisions[decisionKeyForItem(item)]?.action === 'edit'}
                            disabled={disabled}
                            canAct={canAct}
                            onSetAction={setAction}
                            onSetPatchField={setPatchField}
                          />
                        ))}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {!hasItems && error && (
            <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-6 text-center text-sm text-amber-100">
              The review list could not be loaded. Use Refresh below or ensure the KB worker is running, then try again.
            </div>
          )}
          {!hasItems && !error && (reviewSummary?.total > 0 || runStatus?.final_review_snapshot?.summary_total > 0) && (
            <div className="flex flex-col items-center justify-center py-12 gap-3 text-center">
              <Loader2 className="w-6 h-6 text-[#8E51FF] animate-spin" />
              <p className="text-sm text-gray-400">
                {loadingMessage || 'Loading business definitions…'}
              </p>
            </div>
          )}
          {!hasItems && !error
            && !(reviewSummary?.total > 0 || runStatus?.final_review_snapshot?.summary_total > 0) && (
            <div className="rounded-xl border border-white/10 bg-[#25262A] px-4 py-6 text-center text-sm text-gray-400">
              No business definitions require final approval.
            </div>
          )}
        </div>
      </div>

      <div className="shrink-0 px-8 py-6 border-t border-white/10 bg-[#25262A] space-y-3">
        {error && (
          <div className="text-sm text-red-300 bg-red-500/10 rounded-xl px-4 py-2.5 border border-red-500/30 space-y-2">
            <p>{error}</p>
            {onRefreshReview && (
              <button
                type="button"
                disabled={disabled}
                onClick={() => onRefreshReview()}
                className="text-xs font-medium text-amber-200 underline hover:text-amber-100 disabled:opacity-40"
              >
                Refresh review list
              </button>
            )}
          </div>
        )}
        {canAct && pendingItems.length > 0 && (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={disabled}
              onClick={() => applyBulkAction('approve')}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium border border-emerald-500/30 text-emerald-300 hover:bg-emerald-500/10 disabled:opacity-40 transition-colors"
            >
              <Check className="w-3.5 h-3.5" />
              Approve all
            </button>
            <button
              type="button"
              disabled={disabled || unapprovedRejectableCount === 0}
              title={
                unapprovedRejectableCount === 0
                  ? 'Every rejectable row is already approved'
                  : 'Sets Reject on each row that is not approved (your approvals stay)'
              }
              onClick={applyRejectUnapproved}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium border border-red-500/30 text-red-300 hover:bg-red-500/10 disabled:opacity-40 transition-colors"
            >
              <X className="w-3.5 h-3.5" />
              Reject unapproved{unapprovedRejectableCount > 0 ? ` (${unapprovedRejectableCount})` : ''}
            </button>
          </div>
        )}
        {submitAsyncActive && (
          <div className="rounded-xl border border-[#8E51FF]/30 bg-[#8E51FF]/10 px-4 py-3 space-y-2">
            <p className="text-xs text-gray-300">
              {submitPhaseLabel} ({frSubmitJob?.total ?? explicitDecisionCount ?? '…'} items). Do not submit again.
            </p>
            <div className="flex items-center justify-between gap-2 text-[11px] text-gray-400">
              <span>{submitEta || (submitElapsed ? `${submitElapsed} elapsed` : 'Working in background…')}</span>
              {submitPct != null && (
                <span className="font-medium text-[#c4b5fd]">{submitPct}%</span>
              )}
            </div>
            <div className="w-full bg-white/10 rounded-full h-1.5 overflow-hidden">
              {submitPct != null ? (
                <div
                  className="h-full bg-[#8E51FF] rounded-full transition-all duration-700"
                  style={{ width: `${submitPct}%` }}
                />
              ) : (
                <div className="h-full w-1/3 bg-[#8E51FF] rounded-full animate-pulse" />
              )}
            </div>
          </div>
        )}
        <button
          type="button"
          disabled={
            disabled
            || Boolean(error)
            || !hasGroupItems
            || (pendingItems.length > 0 && !submitReady)
            || submitAsyncActive
          }
          onClick={handleSubmit}
          className="w-full flex items-center justify-center gap-2 px-5 py-3 rounded-xl bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-40 disabled:cursor-not-allowed text-white text-sm font-semibold transition-colors shadow-sm"
        >
          {submitAsyncActive ? <Loader2 className="w-4 h-4 animate-spin" /> : <Rocket className="w-4 h-4" />}
          {submitAsyncActive
            ? 'Processing your decisions…'
            : `Submit decisions${explicitDecisionCount > 0 ? ` (${explicitDecisionCount})` : ''}`}
        </button>
      </div>
    </div>
  );
}
