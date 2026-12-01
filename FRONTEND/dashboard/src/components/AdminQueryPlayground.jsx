import React, { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { createPortal } from 'react-dom';
import {
  Database, ChevronDown, ChevronRight,
  Check, Edit2, Loader2, AlertCircle, RefreshCw, Copy,
  Play, BookOpen, CheckCircle2, ToggleLeft, ToggleRight,
  BarChart2, Table2, Lightbulb, GitMerge, FileText, RotateCcw,
  XCircle, MessageSquare, Sparkles, X, Brain,
  Plus, Trash2, AlertTriangle, Search, Layers, Code2, ShieldCheck,
} from 'lucide-react';
import MarkdownRenderer from './MarkdownRenderer';
import { authenticatedFetch, authenticatedFetchJson } from '../utils/authenticatedFetch';
import { getApiUrl } from '../config/api';
import { showToast } from '../utils/toastUtils';
import Gate1ClarificationPanel from './Gate1ClarificationPanel';
import FinalReviewPanel from './FinalReviewPanel';
import { useAuth } from '../contexts/AuthContext';
import { useNavigate } from 'react-router-dom';
import { streamNlSql } from '../utils/nlSqlStreamHandler';
import { ActivityTimeline } from './ActivityTimeline';
import { NODE_TO_PHASE, ensureGroup, updateGroup, sanitizeActivityText } from '../utils/activityTimeline';
import MavenRestrictionBanner from './MavenRestrictionBanner';
import { parseMavenRestriction } from '../utils/apiErrorUtils';
import {
  formatPipelinePreview,
  isMongoConnectionType,
  queryPanelEmptyHint,
  queryPanelLabel,
} from '../utils/mongoConnection';
import MetaKBSyncPanel from './metakb/MetaKBSyncPanel';
import { formatElapsedDuration } from '../utils/timeFormatter';
import {
  isPlaceholderClarificationText,
  mergeClarificationPayload,
  sanitizeClarificationQuestions,
  stripPlaceholderClarificationMarkdown,
} from '../utils/clarificationUtils';
import ClaimVerificationPanel from './ClaimVerificationPanel';
import { normalizeClaimVerification } from '../utils/claimVerification';
import {
  createKbRunAfterPreflight,
  getPendingHitl,
  submitHitlAnswers,
  normalizeHitlQuestion,
  getFinalReview,
  getFinalReviewBatchPage,
  mergeFinalReviewNormalized,
  normalizeFinalReviewPayload,
  parseMissingReviewDecisionKeys,
  mergeMissingReviewItems,
  submitFinalReview,
  getFinalReviewSubmitErrorCode,
  resumeKbRun,
  retryKbRun,
  retryKbVectorIndex,
  cancelKbRun,
  updateKbRunPriority,
  WORKFLOW_STATES,
  GATE_JOIN,
  getActiveKbRun,
  setActiveKbRun,
  clearActiveKbRun,
  subscribeToKbRunEvents,
  getKbRunStatus,
  mapRunStatusToUi,
  resolveKbRunId,
  isClarificationState,
  isQueuedState,
  isRunningState,
  isActiveRunState,
  isResumableState,
  isCancellingState,
  isCancelledState,
  canCancelKbRun,
  canUpdateKbRunPriority,
  shouldOfferKbResume,
  shouldOfferKbRetry,
  shouldOfferKbVectorRetry,
  shouldShowKbPriority,
  isDispatchAccepted,
  isDispatchFailed,
  resolveKbRunElapsedStart,
  resolveKbElapsedLabel,
  resolveKbQueuedAnchorMs,
  buildActiveRunPatch,
  isMetadataMissingError,
  isRunWatchActive,
  isVectorUnhealthyStatus,
  isKbRunOwner,
  parseActiveRunConflict,
  gateForWorkflowState,
  classifyKbError,
  formatKbFailureDetail,
  formatKbBlockingReason,
  formatKbVectorError,
  readKbFailureErrorMessage,
  normalizeKbPriority,
  kbPriorityLabel,
  KB_PRIORITY_DEFAULT,
  KB_PRIORITY_MIN,
  KB_PRIORITY_MAX,
  WORKFLOW_STATE_LABELS,
  VECTOR_INDEXING_LABELS,
  VECTOR_INDEXING_STATUSES,
  NEXT_ACTIONS,
  TRAINING_FOCUS_CONNECTION_KEY,
  isDdlUpdateMode,
  SCHEMA_IMPACT_BANNER,
  formatTechnicalDiscovery,
  formatProgressDetail,
  resolveKbProgressPercent,
  resolveReadinessMatrix,
  mergeKbStatusPreserveMode,
  resolveWorkflowActivityLabel,
  normalizeKbRunMode,
  kbStatusRequiresHitlUi,
  kbStatusRequiresFinalReviewUi,
  kbStatusRequiresHumanActionUi,
  kbFinalReviewSnapshotBuilding,
  kbFinalReviewSnapshotReady,
  kbStatusShowsFinalReviewPendingBanner,
  resolveFinalReviewBuildPercent,
  resolveFinalReviewSubmitProgressPercent,
  resolveFinalReviewSubmitPhaseLabel,
  formatFinalReviewSubmitEta,
  finalReviewAsyncSubmitInFlight,
  reviewGroupsHaveItems,
  getAsyncSubmitJob,
  isAsyncSubmitJobActive,
  pollAsyncSubmitJob,
} from '../utils/kbPipelineApi';
import {
  parsePreflightRequiredConflict,
  KB_SETUP_PHASES,
} from '../utils/kbPreflight';
import {
  answerDocumentConnection,
  getDocumentIngestStatus,
  isDocumentConnection,
  isDocumentIngestActive,
  isDocumentIngestComplete,
  isDocumentIngestFailed,
  pickDocumentAnswerText,
  retryDocumentIngest,
  stripDocumentAnswerSources,
  extractDocumentSourceEntries,
  documentMessageHasSources,
} from '../utils/documentIntelligenceApi';
import DocumentIngestActivity from './DocumentIngestActivity';
import DocumentSourcesModal from './DocumentSourcesModal';

// ─── Helpers ──────────────────────────────────────────────────────────────────

const DB_LABELS = { mysql: 'MySQL', postgresql: 'PostgreSQL', mongodb: 'MongoDB', gsheet: 'Google Sheet', excel: 'Excel', document: 'Document' };

/** Show progress while a governed run is processing (not waiting on HITL / final review). */
const kbShowsBuildingProgress = (kb) => {
  if (!kb) return false;
  if (isClarificationState(kb.workflow_state)) return false;
  if (kb.workflow_state === WORKFLOW_STATES.FINAL_REVIEW) return false;
  if (isCancellingState(kb) || isCancelledState(kb)) return false;
  if (kb.status === 'failed' || kb.status === 'cancelled' || kb.status === 'cancelling' || kb.status === 'complete'
    || kb.status === 'complete_with_warnings' || kb.status === 'published_search_pending'
    || kb.status === 'expired' || kb.status === 'final_review') {
    return false;
  }
  if (kb.status === 'running' || kb.status === 'queued') return true;
  if ([
    WORKFLOW_STATES.CREATED,
    WORKFLOW_STATES.SEGMENT_A_RUNNING,
    WORKFLOW_STATES.SEGMENT_A_EXECUTING,
    WORKFLOW_STATES.SEGMENT_B1_QUEUED,
    WORKFLOW_STATES.SEGMENT_B1_RUNNING,
    WORKFLOW_STATES.SEGMENT_B1_EXECUTING,
    WORKFLOW_STATES.SEGMENT_B2_QUEUED,
    WORKFLOW_STATES.SEGMENT_B2_RUNNING,
    WORKFLOW_STATES.SEGMENT_B2_EXECUTING,
    WORKFLOW_STATES.PUBLISH_QUEUED,
    WORKFLOW_STATES.PUBLISHING,
  ].includes(kb.workflow_state)) return true;
  return false;
};

const kbIsHitlGate = (kb) => kbStatusRequiresHitlUi(kb);
const kbIsFinalReview = (kb) => kbStatusRequiresFinalReviewUi(kb);

const KB_PRIORITY_OPTIONS = Array.from(
  { length: KB_PRIORITY_MAX - KB_PRIORITY_MIN + 1 },
  (_, i) => KB_PRIORITY_MIN + i,
);

/** Compact 0–10 priority select for create / edit while waiting. */
const KbPriorityControl = ({
  value,
  onChange,
  disabled = false,
  readOnly = false,
  label = 'Priority',
  tone = 'light',
}) => {
  const n = normalizeKbPriority(value);
  const band = kbPriorityLabel(n);
  const dark = tone === 'dark';
  if (readOnly) {
    return (
      <p className={`text-[11px] ${dark ? 'text-gray-400' : 'text-gray-500'}`}>
        {label}: <span className={`font-medium ${dark ? 'text-gray-200' : 'text-gray-700'}`}>{n}</span>
        <span className={dark ? 'text-gray-500' : 'text-gray-400'}> ({band})</span>
      </p>
    );
  }
  return (
    <label className={`flex items-center justify-between gap-2 text-[11px] ${dark ? 'text-gray-400' : 'text-gray-500'}`}>
      <span className="shrink-0">{label}</span>
      <select
        value={n}
        disabled={disabled}
        onChange={(e) => onChange?.(Number(e.target.value))}
        className={
          dark
            ? 'min-w-0 flex-1 max-w-[9.5rem] rounded-lg border border-[#383838] bg-[#15161A] px-2.5 py-1.5 text-[11px] text-gray-200 focus:outline-none focus:ring-1 focus:ring-[#8E51FF] focus:border-[#8E51FF] disabled:opacity-50'
            : 'min-w-0 flex-1 max-w-[9.5rem] rounded-md border border-gray-200 bg-white px-2 py-1 text-[11px] text-gray-700 focus:outline-none focus:ring-1 focus:ring-[#8E51FF] disabled:opacity-50'
        }
      >
        {KB_PRIORITY_OPTIONS.map((p) => (
          <option key={p} value={p} className={dark ? 'bg-[#15161A] text-gray-200' : undefined}>
            {p} — {kbPriorityLabel(p)}
            {p === KB_PRIORITY_DEFAULT ? ' (default)' : ''}
          </option>
        ))}
      </select>
    </label>
  );
};
const kbNeedsHumanAction = (kb) => kbStatusRequiresHumanActionUi(kb);

const QUEUED_STUCK_MS = 90_000;

const typeBadge = (type) => (
  <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium border flex-shrink-0 bg-[#8E51FF]/20 text-[#c4a0ff] border-[#8E51FF]/40">
    {DB_LABELS[type] ?? type}
  </span>
);

// ─── Connection Dropdown ──────────────────────────────────────────────────────

const LS_KEY = 'playground_last_connection_id';

/** Document RAG answer — same strip + Sources modal contract as main chat. */
function DocumentAnswerBubble({ msg }) {
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const sourceEntries = useMemo(
    () => extractDocumentSourceEntries({
      content: msg.rawBody || msg.answer,
      answer: msg.rawBody || msg.answer,
      citations: msg.citations,
      table_cell_citations: msg.table_cell_citations,
    }),
    [msg.rawBody, msg.answer, msg.citations, msg.table_cell_citations],
  );
  const hasSources = documentMessageHasSources({
    content: msg.rawBody || msg.answer,
    citations: msg.citations,
    table_cell_citations: msg.table_cell_citations,
  });

  return (
    <div className="max-w-[85%] px-4 py-3 bg-white border border-gray-200 rounded-xl space-y-2">
      <div className="text-[10px] uppercase tracking-wide text-gray-400">
        {msg.generator || 'document'}
        {msg.abstained ? ' · abstained' : ''}
        {msg.effective_mode ? ` · ${msg.effective_mode}` : ''}
      </div>
      <MarkdownRenderer content={msg.answer} className="text-sm text-gray-800" />
      {msg.abstained && !hasSources ? (
        <p className="text-[11px] text-amber-600">Not enough evidence in the document to answer confidently.</p>
      ) : null}
      {hasSources ? (
        <button
          type="button"
          onClick={() => setSourcesOpen(true)}
          className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-gray-200 bg-gray-50 text-[12px] text-gray-600 hover:bg-gray-100 transition-colors"
        >
          <FileText className="w-3 h-3 text-[#8E51FF]" aria-hidden="true" />
          Sources
          <span className="text-gray-400">
            {sourceEntries.sources.length + sourceEntries.tableCells.length}
          </span>
        </button>
      ) : null}
      <DocumentSourcesModal
        open={sourcesOpen}
        onClose={() => setSourcesOpen(false)}
        sources={sourceEntries.sources}
        tableCells={sourceEntries.tableCells}
      />
    </div>
  );
}

const ConnectionDropdown = ({
  selectedConnection,
  onSelect,
  onAutoSelect,
  disableAutoSelect,
  preferredConnectionId = null,
}) => {
  const [open, setOpen]       = useState(false);
  const [list, setList]       = useState([]);
  const [loading, setLoading] = useState(false);
  const [search, setSearch]   = useState('');
  const ref = useRef(null);
  const autoSelected = useRef(false);
  const lastPreferredRef = useRef(null);

  useEffect(() => {
    if (preferredConnectionId != null
      && String(preferredConnectionId) !== String(lastPreferredRef.current)) {
      autoSelected.current = false;
      lastPreferredRef.current = preferredConnectionId;
    }
  }, [preferredConnectionId]);

  useEffect(() => {
    const handler = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await authenticatedFetchJson(getApiUrl('admin/query-playground/connections'));
      const items = Array.isArray(data) ? data : data?.items ?? [];
      setList(items);
      if (!autoSelected.current && !disableAutoSelect && items.length > 0 && onAutoSelect) {
        autoSelected.current = true;
        const lastId = localStorage.getItem(LS_KEY);
        const preferred = preferredConnectionId != null
          ? items.find((c) => String(c.id) === String(preferredConnectionId))
          : null;
        const best = preferred
          || (lastId && items.find((c) => String(c.id) === lastId))
          || items[0];
        if (best) onAutoSelect(best);
      }
    } catch (e) { showToast('GENERIC_ERROR', e.message || 'Failed to load connections'); }
    finally { setLoading(false); }
  }, [onAutoSelect, disableAutoSelect, preferredConnectionId]);

  useEffect(() => { load(); }, [load]);

  const handleOpen = () => {
    const next = !open;
    setOpen(next);
    if (next && list.length === 0) load();
  };

  const filtered = list.filter(c =>
    !search || (c.connectionName ?? '').toLowerCase().includes(search.toLowerCase())
  );

  return (
    <div className="relative" ref={ref}>
      <button onClick={handleOpen}
        className="w-full flex items-center gap-2 px-3 py-2.5 border border-gray-200 rounded-lg bg-white hover:bg-gray-50 transition-colors text-left">
        <Database className="w-3.5 h-3.5 text-[#8E51FF] flex-shrink-0" />
        <div className="flex-1 min-w-0">
          {selectedConnection ? (
            <>
              <p className="text-xs font-semibold text-gray-900 truncate">{selectedConnection.connectionName}</p>
              <div className="flex items-center gap-1.5 mt-0.5">
                {typeBadge(selectedConnection.type)}
                <span className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${selectedConnection.isConnected ? 'bg-green-500' : 'bg-gray-300'}`} />
              </div>
            </>
          ) : (
            <p className="text-xs text-gray-400">Select a connection…</p>
          )}
        </div>
        <ChevronDown className={`w-3.5 h-3.5 text-gray-400 flex-shrink-0 transition-transform duration-150 ${open ? 'rotate-180' : ''}`} />
      </button>

      {open && (
        <div className="absolute top-full left-0 right-0 mt-1 z-50 bg-white border border-gray-200 rounded-lg shadow-lg">
          <div className="p-2 border-b border-gray-100">
            <input value={search} onChange={e => setSearch(e.target.value)}
              placeholder="Search…" autoFocus
              className="w-full text-xs border border-gray-200 rounded-md px-2.5 py-1.5 focus:outline-none focus:ring-1 focus:ring-[#8E51FF]" />
          </div>
          <div className="max-h-56 overflow-y-auto">
            {loading && <div className="flex justify-center py-4"><Loader2 className="w-4 h-4 animate-spin text-gray-400" /></div>}
            {!loading && filtered.length === 0 && <p className="text-xs text-gray-400 text-center py-4">No connections found</p>}
            {!loading && filtered.map(conn => (
              <button key={conn.id} onClick={() => { onSelect(conn); setOpen(false); setSearch(''); }}
                className={`w-full flex items-center gap-2.5 px-3 py-2.5 border-0 hover:bg-[#8E51FF]/5 text-left transition-colors ${selectedConnection?.id === conn.id ? 'bg-[#8E51FF]/5' : ''}`}>
                <Database className="w-3.5 h-3.5 text-[#8E51FF] flex-shrink-0" />
                <div className="flex-1 min-w-0">
                  <p className="text-xs font-medium text-gray-900 truncate">{conn.connectionName}</p>
                  <div className="flex items-center gap-1.5 mt-0.5">
                    {typeBadge(conn.type)}
                    {isDocumentConnection(conn) && conn.ingest_status && conn.ingest_status !== 'completed' ? (
                      <span className="text-[10px] text-amber-600">
                        {conn.ingest_status}{conn.ingest_percent != null ? ` · ${conn.ingest_percent}%` : ''}
                      </span>
                    ) : null}
                    {conn.approved_training_count > 0 && (
                      <span className="text-[10px] text-gray-400">{conn.approved_training_count} approved</span>
                    )}
                  </div>
                </div>
                {selectedConnection?.id === conn.id && <Check className="w-3.5 h-3.5 text-[#8E51FF] flex-shrink-0" />}
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
};

// ─── Inline Table Picker ──────────────────────────────────────────────────────

const normalizeJoins = (raw) => {
  if (!raw) return { outgoing: [], incoming: [] };
  if (Array.isArray(raw)) return { outgoing: raw, incoming: [] };
  return { outgoing: raw.outgoing ?? [], incoming: raw.incoming ?? [] };
};

const InlineTablePicker = ({
  connectionId,
  connectionType = null,
  selectedTables,
  onSelectionChange,
  onKbRefresh,
  kbRunning,
}) => {
  const isMongo = isMongoConnectionType(connectionType);
  const entityLabel = isMongo ? 'collection' : 'table';
  const entityLabelPlural = isMongo ? 'collections' : 'tables';
  const entityLabelCap = isMongo ? 'Collection' : 'Table';
  const entityLabelCapPlural = isMongo ? 'Collections' : 'Tables';

  const [tables, setTables]             = useState([]);
  const [loading, setLoading]           = useState(false);
  const [error, setError]               = useState(null);
  const [refreshing, setRefreshing]     = useState(false);
  const [search, setSearch]             = useState('');
  const [recommended, setRecommended]   = useState(new Map());
  const recommendedRef                  = useRef(new Map());
  /** Full table catalog — unaffected by the list search filter (used by join form). */
  const [allTableNames, setAllTableNames] = useState([]);
  const allRecommendedRef               = useRef(new Map());
  const [modalRec, setModalRec]         = useState(null);
  const [modalTab, setModalTab]         = useState('columns');
  const [tableDescEditing, setTableDescEditing] = useState(false);
  const [tableDescValue, setTableDescValue]     = useState('');
  const [tableDescSaving, setTableDescSaving]   = useState(false);
  const [editingCol, setEditingCol]             = useState(null);
  const [colDescValue, setColDescValue]         = useState('');
  const [colSaving, setColSaving]               = useState(false);
  const [savedSelection, setSavedSelection]     = useState(new Set());
  const [savingSelection, setSavingSelection]   = useState(false);

  // Join management (SQL only — hidden for Mongo)
  const [joinFormOpen, setJoinFormOpen]     = useState(false);
  const [editingJoin, setEditingJoin]       = useState(null);
  const EMPTY_JOIN_FORM = { right_table: '', left_column: '', right_column: '', join_type: 'INNER', edge_type: 'FK', join_desc: '' };
  const [joinForm, setJoinForm]             = useState(EMPTY_JOIN_FORM);
  const [joinSaving, setJoinSaving]         = useState(false);
  const [joinWarning, setJoinWarning]       = useState(null);
  const [deletingJoin, setDeletingJoin]     = useState(null);
  const [deleteWarning, setDeleteWarning]   = useState(null);
  const listRef       = useRef(null);
  const searchTimeout = useRef(null);

  // Reset description edit state whenever the modal target changes
  useEffect(() => {
    setTableDescEditing(false);
    setTableDescValue('');
    setEditingCol(null);
    setColDescValue('');
    setJoinFormOpen(false);
    setEditingJoin(null);
    setJoinForm(EMPTY_JOIN_FORM);
    setJoinWarning(null);
    setDeleteWarning(null);
  }, [modalRec?.name]); // eslint-disable-line react-hooks/exhaustive-deps

  const saveTableDesc = async () => {
    setTableDescSaving(true);
    try {
      await authenticatedFetchJson(
        getApiUrl(`connections/${connectionId}/table-preferences/${modalRec.name}`),
        { method: 'PATCH', body: JSON.stringify({ table_desc: tableDescValue }) }
      );
      const updated = { ...modalRec, table_desc: tableDescValue };
      setModalRec(updated);
      setRecommended(prev => {
        const m = new Map(prev);
        m.set(modalRec.name, { ...(m.get(modalRec.name) ?? {}), table_desc: tableDescValue });
        return m;
      });
      setTableDescEditing(false);
      showToast('GENERIC_SUCCESS', 'Table description updated');
    } catch (e) {
      showToast('GENERIC_ERROR', e.message || 'Failed to update description');
    } finally {
      setTableDescSaving(false);
    }
  };

  const saveColDesc = async (colName) => {
    setColSaving(true);
    try {
      await authenticatedFetchJson(
        getApiUrl(`connections/${connectionId}/table-preferences/${modalRec.name}/column/${colName}`),
        { method: 'PATCH', body: JSON.stringify({ description: colDescValue }) }
      );
      const existingCol = modalRec.columns[colName];
      const updatedCols = {
        ...modalRec.columns,
        [colName]: {
          ...(typeof existingCol === 'object' && existingCol !== null ? existingCol : { datatype: existingCol }),
          description: colDescValue,
        },
      };
      const updated = { ...modalRec, columns: updatedCols };
      setModalRec(updated);
      setRecommended(prev => {
        const m = new Map(prev);
        m.set(modalRec.name, { ...(m.get(modalRec.name) ?? {}), columns: updatedCols });
        return m;
      });
      setEditingCol(null);
      showToast('GENERIC_SUCCESS', 'Column description updated');
    } catch (e) {
      showToast('GENERIC_ERROR', e.message || 'Failed to update column description');
    } finally {
      setColSaving(false);
    }
  };

  const fetchAllTables = useCallback(async (searchVal) => {
    let allRows = [], pg = 1, more = true;
    while (more) {
      const qs = new URLSearchParams({
        page: String(pg), page_size: '200',
        ...(searchVal ? { search: searchVal } : {}),
      });
      const data = await authenticatedFetchJson(
        getApiUrl(`connections/${connectionId}/table-recommendations?${qs}`)
      );
      allRows = [...allRows, ...(data.tables ?? [])];
      more = !!data.has_more;
      pg++;
    }
    const names = [...new Set(allRows.map(t => t.table_name).filter(Boolean))];
    const preSelected = allRows.filter(t => t.is_selected).map(t => t.table_name).filter(Boolean);
    return { names, preSelected, tables: allRows };
  }, [connectionId]);
  const buildRecMap = (tables) => {
    const map = new Map();
    (tables ?? []).forEach(t => {
      if (!t.table_name) return;
      map.set(t.table_name, {
        relevance_score:       t.relevance_score       ?? null,
        recommendation_reason: t.recommendation_reason ?? null,
        matched_terms:         t.matched_terms         ?? [],
        table_comment:         t.table_comment         ?? null,
        table_desc:            t.table_desc            ?? null,
        is_recommended:        t.is_recommended        ?? false,
        is_selected:           t.is_selected           ?? false,
        columns:               t.columns               ?? {},
        joins:                 normalizeJoins(t.joins),
      });
    });
    return map;
  };

  const load = useCallback(async (searchVal = '', restoreSelection = false) => {
    if (!connectionId) return;
    setLoading(true); setError(null); setTables([]);
    try {
      const { names, preSelected, tables: allRows } = await fetchAllTables(searchVal);
      const map = buildRecMap(allRows);
      recommendedRef.current = map;
      setRecommended(map);
      setTables(names);
      if (!searchVal) {
        setAllTableNames(names);
        allRecommendedRef.current = map;
      }
      if (restoreSelection) {
        const selected = preSelected.length > 0
          ? preSelected
          : [...map.entries()].filter(([, info]) => info.is_selected).map(([name]) => name);
        onSelectionChange(new Set(selected));
        setSavedSelection(new Set(selected));
      }
    } catch (e) { setError(e.message || `Failed to load ${entityLabelPlural}`); }
    finally { setLoading(false); }
  }, [connectionId, fetchAllTables, entityLabelPlural]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    load('', true);
  }, [connectionId]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleSearch = (val) => {
    setSearch(val);
    clearTimeout(searchTimeout.current);
    searchTimeout.current = setTimeout(() => load(val, false), 300);
  };

  const handleSelectAll = () => {
    if (tables.length > 0 && tables.every(t => selectedTables.has(t))) {
      onSelectionChange(prev => { const n = new Set(prev); tables.forEach(t => n.delete(t)); return n; });
    } else {
      onSelectionChange(new Set(tables));
    }
  };


  const handleSelectRecommended = () => {
    const highConf = tables.filter(t => (recommended.get(t)?.relevance_score ?? 0) >= 70);
    if (highConf.length === 0) {
      showToast('GENERIC_ERROR', `No ${entityLabelPlural} meet the recommendation threshold (≥70).`);
      return;
    }
    const alreadySelected = highConf.every(t => selectedTables.has(t));
    if (alreadySelected) {
      showToast('GENERIC_SUCCESS', `Recommended ${entityLabelPlural} already selected.`);
      return;
    }
    onSelectionChange(prev => { const n = new Set(prev); highConf.forEach(t => n.add(t)); return n; });
    showToast('GENERIC_SUCCESS', `Selected ${highConf.length} recommended ${highConf.length === 1 ? entityLabel : entityLabelPlural}.`);
  };

  const handleRefresh = async () => {
    setRefreshing(true);
    try {
      await authenticatedFetchJson(
        getApiUrl(`admin/query-playground/connections/${connectionId}/schema/refresh`),
        { method: 'POST' }
      );
      showToast('GENERIC_SUCCESS', 'Schema refreshed');
      const { names, tables: allRows } = await fetchAllTables('');
      const fullMap = buildRecMap(allRows);
      setAllTableNames(names);
      allRecommendedRef.current = fullMap;
      await load(search, true);
    } catch (e) {
      const msg = String(e.message || '');
      if (e.status === 504 || msg.includes('504') || /timeout/i.test(msg)) {
        showToast('GENERIC_ERROR', 'Schema refresh timed out on this connection. Save table selection without refresh, or retry later.');
      } else {
        showToast('GENERIC_ERROR', e.message || 'Refresh failed');
      }
    }
    finally { setRefreshing(false); }
  };

  const toggle = (name) => {
    onSelectionChange(prev => {
      const n = new Set(prev); n.has(name) ? n.delete(name) : n.add(name); return n;
    });
  };

  // ── Join helpers ────────────────────────────────────────────────────────────

  const refreshTableJoins = async (tableName) => {
    const qs = new URLSearchParams({ page: '1', page_size: '200', search: tableName });
    const data = await authenticatedFetchJson(
      getApiUrl(`connections/${connectionId}/table-recommendations?${qs}`)
    );
    const row = (data.tables ?? []).find(t => t.table_name === tableName);
    if (!row) return;
    const joins = normalizeJoins(row.joins);
    setModalRec(prev => prev ? { ...prev, joins } : prev);
    setRecommended(prev => {
      const m = new Map(prev);
      m.set(tableName, { ...(m.get(tableName) ?? {}), joins });
      return m;
    });
    const allEntry = allRecommendedRef.current.get(tableName);
    if (allEntry) {
      allRecommendedRef.current = new Map(allRecommendedRef.current);
      allRecommendedRef.current.set(tableName, { ...allEntry, joins });
    }
  };

  const saveJoin = async (force = false) => {
    const isEdit = !!editingJoin;
    setJoinSaving(true);
    try {
      const url = isEdit
        ? getApiUrl(`connections/${connectionId}/table-preferences/${modalRec.name}/joins/${editingJoin.join_id}`)
        : getApiUrl(`connections/${connectionId}/table-preferences/${modalRec.name}/joins`);
      const body = isEdit
        ? { right_table: joinForm.right_table || undefined, left_column: joinForm.left_column || undefined, right_column: joinForm.right_column || undefined, join_type: joinForm.join_type, edge_type: joinForm.edge_type, join_desc: joinForm.join_desc || null, force }
        : { right_table: joinForm.right_table, left_column: joinForm.left_column, right_column: joinForm.right_column, join_type: joinForm.join_type || 'INNER', edge_type: joinForm.edge_type || 'FK', join_desc: joinForm.join_desc || null, force };
      const resp = await authenticatedFetch(url, { method: isEdit ? 'PATCH' : 'POST', body: JSON.stringify(body) });
      if (resp.status === 409) {
        const warn = await resp.json();
        setJoinWarning({ message: warn.detail?.message ?? warn.message });
        return;
      }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `Failed to ${isEdit ? 'update' : 'add'} join`);
      }
      const result = await resp.json();
      await refreshTableJoins(modalRec.name);
      setJoinFormOpen(false);
      setEditingJoin(null);
      setJoinWarning(null);
      showToast('GENERIC_SUCCESS', isEdit ? 'Join updated' : 'Join added');
      if (result?.storage?.qdrant_error) {
        showToast('GENERIC_ERROR', `Join saved — Qdrant sync failed: ${result.storage.qdrant_error}`);
      }
    } catch (e) {
      showToast('GENERIC_ERROR', e.message || `Failed to ${isEdit ? 'update' : 'add'} join`);
    } finally {
      setJoinSaving(false);
    }
  };

  const deleteJoin = async (joinId, confirmed = false) => {
    setDeletingJoin(joinId);
    try {
      const url = getApiUrl(`connections/${connectionId}/table-preferences/${modalRec.name}/joins/${joinId}${confirmed ? '?confirm=true' : ''}`);
      const resp = await authenticatedFetch(url, { method: 'DELETE' });
      if (resp.status === 409) {
        const warn = await resp.json();
        setDeleteWarning({ message: warn.detail?.message ?? warn.message, joinId });
        return;
      }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || 'Failed to delete join');
      }
      const newOutgoing = (modalRec.joins?.outgoing ?? []).filter(j => j.join_id !== joinId);
      const newIncoming = (modalRec.joins?.incoming ?? []).filter(j => j.join_id !== joinId);
      const joins = { outgoing: newOutgoing, incoming: newIncoming };
      setModalRec(prev => ({ ...prev, joins }));
      setRecommended(prev => {
        const m = new Map(prev);
        const key = modalRec.name;
        m.set(key, { ...(m.get(key) ?? {}), joins });
        return m;
      });
      setDeleteWarning(null);
      showToast('GENERIC_SUCCESS', 'Join deleted');
    } catch (e) {
      showToast('GENERIC_ERROR', e.message || 'Failed to delete join');
    } finally {
      setDeletingJoin(null);
    }
  };

  const isDirty = (() => {
    if (savedSelection.size !== selectedTables.size) return true;
    for (const t of selectedTables) { if (!savedSelection.has(t)) return true; }
    return false;
  })();

  const handleSaveSelection = async () => {
    setSavingSelection(true);
    try {
      const result = await authenticatedFetchJson(
        getApiUrl(`connections/${connectionId}/table-selection`),
        {
          method: 'PATCH',
          body: JSON.stringify({
            selected_tables: Array.from(selectedTables),
          }),
        }
      );
      const confirmed = new Set(result?.selected_tables ?? selectedTables);
      setSavedSelection(confirmed);
      onSelectionChange(confirmed);
      showToast('GENERIC_SUCCESS', 'Table selection saved');
    } catch (e) {
      showToast('GENERIC_ERROR', e.message || 'Failed to save selection');
    } finally {
      setSavingSelection(false);
    }
  };

  const allSelected = tables.length > 0 && tables.every(t => selectedTables.has(t));


  if (!connectionId) return (
    <p className="text-xs text-gray-400 text-center py-4">Select a connection first</p>
  );

  return (
    <div className="flex flex-col flex-1 min-h-0 gap-2">
      {/* Search + refresh */}
      <div className="flex items-center gap-1.5 flex-shrink-0">
        <input value={search} onChange={e => handleSearch(e.target.value)} placeholder={`Search ${entityLabelPlural}…`}
          className="flex-1 min-w-0 border border-gray-200 rounded-md px-2.5 py-1 text-xs focus:outline-none focus:ring-1 focus:ring-[#8E51FF]" />
        <button onClick={handleRefresh} disabled={refreshing || loading} title="Refresh schema"
          className="p-1.5 border border-gray-200 rounded-md text-gray-400 hover:text-gray-600 disabled:opacity-50 transition-colors">
          {refreshing ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
        </button>
        {onKbRefresh && (
          <button onClick={onKbRefresh} disabled={kbRunning} title="Rebuild knowledge base"
            className="p-1.5 border border-gray-200 rounded-md text-gray-400 hover:text-[#8E51FF] disabled:opacity-50 transition-colors">
            {kbRunning ? <Loader2 className="w-3 h-3 animate-spin" /> : <Brain className="w-3 h-3" />}
          </button>
        )}
      </div>

      {/* Count + actions */}
      {!loading && !error && tables.length > 0 && (
        <div className="flex flex-col gap-1.5 flex-shrink-0">
          <div className="flex items-center justify-between">
            <span className="text-[10px] text-gray-400">
              {selectedTables.size} / {tables.length} selected
            </span>
            <div className="flex items-center gap-2">
              <button onClick={handleSelectRecommended}
                className="flex items-center gap-1 px-2 py-0.5 rounded border text-[10px] font-medium transition-colors
                           border-[#8E51FF]/30 text-[#8E51FF] hover:border-[#8E51FF] hover:bg-[#8E51FF]/5 bg-white">
                Select recommended {entityLabelPlural}
              </button>
              <button onClick={handleSelectAll}
                className="flex items-center gap-1 px-2 py-0.5 rounded border text-[10px] font-medium transition-colors
                           border-gray-200 text-gray-500 hover:border-[#8E51FF] hover:text-[#8E51FF] bg-white">
                {allSelected ? 'Deselect all' : 'Select all'}
              </button>
            </div>
          </div>
          {isDirty && (
            <button
              onClick={handleSaveSelection}
              disabled={savingSelection}
              className="flex items-center justify-center gap-1.5 w-full px-2 py-1 rounded border text-[10px] font-semibold transition-colors disabled:opacity-50
                         border-[#8E51FF] bg-[#8E51FF] text-white hover:bg-[#7a40e0] hover:border-[#7a40e0]"
            >
              {savingSelection ? <Loader2 className="w-2.5 h-2.5 animate-spin" /> : <Check className="w-2.5 h-2.5" strokeWidth={3} />}
              {savingSelection ? 'Saving…' : 'Save selection'}
            </button>
          )}
        </div>
      )}

      {/* Table list */}
      <div className="border border-gray-200 rounded-lg overflow-hidden flex flex-col flex-1 min-h-0">
        {!loading && !error && tables.length > 0 && (
          <div className="flex items-center gap-2 px-3 h-6 border-b border-gray-100 bg-gray-50 flex-shrink-0">
            <div className="w-3.5 h-3.5 flex-shrink-0" />
            <span className="text-[10px] font-semibold uppercase tracking-wide text-gray-400 flex-1">{entityLabelCap} Name</span>
            <span className="text-[10px] font-semibold uppercase tracking-wide text-gray-400 flex-shrink-0">Conf.</span>
          </div>
        )}
        {loading && <div className="flex justify-center py-4"><Loader2 className="w-3.5 h-3.5 animate-spin text-gray-400" /></div>}
        {error && !loading && (
          <div className="flex flex-col items-center py-4 gap-1.5">
            <AlertCircle className="w-4 h-4 text-red-400" />
            <p className="text-[10px] text-red-500 text-center">{error}</p>
            <button onClick={() => load(search)} className="text-[10px] text-[#8E51FF] hover:underline">Retry</button>
          </div>
        )}
        {!loading && !error && tables.length === 0 && (
          <p className="text-xs text-gray-400 text-center py-4">No {entityLabelPlural} found</p>
        )}
        {!loading && !error && tables.length > 0 && (
          <div ref={listRef} className="flex-1 overflow-y-auto">
            {tables.map(name => {
              const rec = recommended.get(name);
              return (
                <div key={name}
                  className="flex items-start gap-2 px-3 py-2 hover:bg-[#8E51FF]/5 transition-colors border-b border-gray-100 last:border-0 cursor-pointer"
                  onClick={() => { setModalTab('columns'); setModalRec({ name, ...(rec ?? {}) }); }}>
                  <div
                    className={`mt-0.5 w-3.5 h-3.5 rounded flex items-center justify-center border flex-shrink-0 ${selectedTables.has(name) ? 'bg-[#8E51FF] border-[#8E51FF]' : 'border-gray-300 bg-white'}`}
                    onClick={e => { e.stopPropagation(); toggle(name); }}>
                    {selectedTables.has(name) && <Check className="w-2 h-2 text-white" strokeWidth={3} />}
                  </div>
                  <div className="flex-1 min-w-0">
                    <span className="text-xs text-gray-800 font-medium block truncate">{name}</span>
                    {rec?.recommendation_reason && (
                      <span className="text-[10px] text-gray-400 line-clamp-1 leading-tight">{rec.recommendation_reason}</span>
                    )}
                  </div>
                  {rec?.relevance_score != null && (
                    <span className={`text-[10px] font-semibold flex-shrink-0 mt-0.5 ${rec.relevance_score >= 70 ? 'text-emerald-500' : rec.relevance_score >= 40 ? 'text-amber-500' : 'text-red-400'}`}>
                      {rec.relevance_score}%
                    </span>
                  )}
                </div>
              );
            })}

          </div>
        )}
      </div>

      {/* Table detail modal */}
      {modalRec && (() => {
        const colCount   = modalRec.columns ? Object.keys(modalRec.columns).length : 0;
        const outgoingJoins = modalRec.joins?.outgoing ?? [];
        const incomingJoins = modalRec.joins?.incoming ?? [];
        const joinCount  = outgoingJoins.length + incomingJoins.length;
        const termCount  = modalRec.matched_terms?.length ?? 0;
        const score      = modalRec.relevance_score;
        return (
        <>
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-6" onClick={() => setModalRec(null)}>
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-4xl flex flex-col max-h-[88vh]" onClick={e => e.stopPropagation()}>

            {/* Header */}
            <div className="px-8 pt-7 pb-6 border-b border-gray-100 flex-shrink-0">
              <div className="flex items-start justify-between gap-6">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-3 flex-wrap">
                    <p className="text-lg font-semibold text-gray-900 font-mono break-all">{modalRec.name}</p>
                    {modalRec.is_recommended && (
                      <span className="text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-[#8E51FF]/10 text-[#8E51FF] border border-[#8E51FF]/20 flex-shrink-0">
                        Recommended
                      </span>
                    )}
                  </div>
                  <div className="mt-1.5">
                    {tableDescEditing ? (
                      <div className="flex flex-col gap-2">
                        <textarea
                          autoFocus
                          value={tableDescValue}
                          onChange={e => setTableDescValue(e.target.value)}
                          rows={3}
                          className="w-full text-sm text-gray-700 border border-gray-200 rounded-lg px-3 py-2 focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40 resize-none leading-relaxed"
                          placeholder={`Add a description for this ${entityLabel}...`}
                        />
                        <div className="flex items-center gap-2">
                          <button
                            onClick={saveTableDesc}
                            disabled={tableDescSaving}
                            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#8E51FF] text-white text-xs font-medium hover:bg-[#7a3fe0] disabled:opacity-50 transition-colors">
                            {tableDescSaving ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}
                            Save
                          </button>
                          <button
                            onClick={() => setTableDescEditing(false)}
                            className="px-3 py-1.5 rounded-lg text-xs font-medium text-gray-500 hover:bg-gray-100 transition-colors">
                            Cancel
                          </button>
                        </div>
                      </div>
                    ) : (
                      <div className="group flex items-start gap-2">
                        <p className="text-sm text-gray-500 leading-relaxed flex-1">
                          {modalRec.table_desc || modalRec.table_comment || <span className="text-gray-300 italic">No description</span>}
                        </p>
                        <button
                          onClick={() => { setTableDescValue(modalRec.table_desc || modalRec.table_comment || ''); setTableDescEditing(true); }}
                          className="opacity-0 group-hover:opacity-100 flex-shrink-0 p-1 rounded hover:bg-gray-100 text-gray-400 hover:text-gray-600 transition-all mt-0.5"
                          title="Edit description">
                          <Edit2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    )}
                  </div>
                </div>
                {score != null && (
                  <div className="flex-shrink-0 text-right">
                    <p className="text-[10px] font-semibold uppercase tracking-widest text-gray-400 mb-1">Relevance</p>
                    <span className={`text-2xl font-bold ${score >= 70 ? 'text-emerald-600' : score >= 40 ? 'text-amber-500' : 'text-red-500'}`}>
                      {score}
                    </span>
                    <span className="text-xs text-gray-400 ml-0.5">/ 100</span>
                  </div>
                )}
              </div>

              {/* Stats strip */}
              <div className="flex items-center gap-6 mt-5">
                {colCount > 0 && (
                  <div className="flex items-center gap-2 px-4 py-2.5 rounded-xl bg-gray-50 border border-gray-200">
                    <span className="text-xl font-bold text-gray-800">{colCount}</span>
                    <span className="text-xs text-gray-500 leading-tight">{isMongo ? 'Fields' : 'Columns'}</span>
                  </div>
                )}
                {!isMongo && joinCount > 0 && (
                  <div className="flex items-center gap-2 px-4 py-2.5 rounded-xl bg-gray-50 border border-gray-200">
                    <span className="text-xl font-bold text-gray-800">{joinCount}</span>
                    <span className="text-xs text-gray-500 leading-tight">Joins</span>
                  </div>
                )}
                {termCount > 0 && (
                  <div className="flex items-center gap-2 px-4 py-2.5 rounded-xl bg-[#8E51FF]/5 border border-[#8E51FF]/15">
                    <span className="text-xl font-bold text-[#8E51FF]">{termCount}</span>
                    <span className="text-xs text-[#8E51FF]/70 leading-tight">Matched terms</span>
                  </div>
                )}
                {modalRec.matched_terms?.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 ml-2">
                    {modalRec.matched_terms.map(term => (
                      <span key={term} className="px-2.5 py-1 rounded-full bg-[#8E51FF]/10 text-[#8E51FF] text-[11px] font-medium border border-[#8E51FF]/20">
                        {term}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            </div>

            {/* Tab navbar */}
            <div className="flex items-center gap-1 px-8 pt-4 border-b border-gray-100 flex-shrink-0">
              {modalRec.recommendation_reason && (
                <button
                  onClick={() => setModalTab('overview')}
                  className={`px-4 py-2.5 text-sm font-medium rounded-t-lg border-b-2 transition-colors ${modalTab === 'overview' ? 'border-[#8E51FF] text-[#8E51FF]' : 'border-transparent text-gray-400 hover:text-gray-600'}`}>
                  Overview
                </button>
              )}
              {colCount > 0 && (
                <button
                  onClick={() => setModalTab('columns')}
                  className={`px-4 py-2.5 text-sm font-medium rounded-t-lg border-b-2 transition-colors flex items-center gap-2 ${modalTab === 'columns' ? 'border-[#8E51FF] text-[#8E51FF]' : 'border-transparent text-gray-400 hover:text-gray-600'}`}>
                  {isMongo ? 'Fields' : 'Columns'}
                  <span className={`text-[11px] font-semibold px-1.5 py-0.5 rounded-full ${modalTab === 'columns' ? 'bg-[#8E51FF]/10 text-[#8E51FF]' : 'bg-gray-100 text-gray-400'}`}>{colCount}</span>
                </button>
              )}
              {!isMongo && (
                <button
                  onClick={() => setModalTab('joins')}
                  className={`px-4 py-2.5 text-sm font-medium rounded-t-lg border-b-2 transition-colors flex items-center gap-2 ${modalTab === 'joins' ? 'border-[#8E51FF] text-[#8E51FF]' : 'border-transparent text-gray-400 hover:text-gray-600'}`}>
                  Joins
                  {joinCount > 0 && (
                    <span className={`text-[11px] font-semibold px-1.5 py-0.5 rounded-full ${modalTab === 'joins' ? 'bg-[#8E51FF]/10 text-[#8E51FF]' : 'bg-gray-100 text-gray-400'}`}>{joinCount}</span>
                  )}
                </button>
              )}
            </div>

            {/* Scrollable body */}
            <div className="flex-1 overflow-y-auto px-8 py-6 min-h-0">

              {/* Overview tab */}
              {modalTab === 'overview' && modalRec.recommendation_reason && (
                <div className="rounded-xl bg-[#8E51FF]/5 border border-[#8E51FF]/15 px-5 py-4">
                  <p className="text-[10px] font-semibold uppercase tracking-widest text-[#8E51FF]/60 mb-1.5">Why recommended</p>
                  <p className="text-sm text-gray-700 leading-relaxed">{modalRec.recommendation_reason}</p>
                </div>
              )}

              {/* Columns tab */}
              {modalTab === 'columns' && colCount > 0 && (
                <div className="rounded-xl border border-gray-200 overflow-hidden">
                  <div className="grid grid-cols-[200px_140px_1fr] px-5 py-2.5 bg-gray-50 border-b border-gray-200">
                    <span className="text-[10px] font-semibold uppercase tracking-wider text-gray-400">Name</span>
                    <span className="text-[10px] font-semibold uppercase tracking-wider text-gray-400">Type</span>
                    <span className="text-[10px] font-semibold uppercase tracking-wider text-gray-400">Description</span>
                  </div>
                  {Object.entries(modalRec.columns).map(([colName, colInfo], i, arr) => {
                    const type = typeof colInfo === 'string' ? colInfo : (colInfo?.datatype ?? colInfo?.type ?? null);
                    const typeStr = type != null ? String(type) : null;
                    const typeLabel = typeStr == null ? '—' : typeStr.slice(0, 10) + (typeStr.length > 10 ? '...' : '');
                    const desc = typeof colInfo === 'object' && colInfo !== null ? colInfo.description : null;
                    const isEditingThis = editingCol === colName;
                    return (
                      <div key={colName} className={`grid grid-cols-[200px_140px_1fr] items-center px-5 py-3 ${i < arr.length - 1 ? 'border-b border-gray-100' : ''} group/row`}>
                        <span className="text-sm font-mono font-medium text-gray-800 truncate pr-4">{colName}</span>
                        <span
                          className="text-[11px] text-gray-400 bg-gray-100 px-2 py-0.5 rounded font-mono whitespace-nowrap w-fit"
                          title={typeStr ?? undefined}>
                          {typeLabel}
                        </span>
                        {isEditingThis ? (
                          <div className="flex items-center gap-1.5 pl-2">
                            <input
                              autoFocus
                              value={colDescValue}
                              onChange={e => setColDescValue(e.target.value)}
                              onKeyDown={e => { if (e.key === 'Enter') saveColDesc(colName); if (e.key === 'Escape') setEditingCol(null); }}
                              className="flex-1 text-sm text-gray-700 border border-gray-200 rounded px-2 py-1 focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40 min-w-0"
                              placeholder="Add description..."
                            />
                            <button
                              onClick={() => saveColDesc(colName)}
                              disabled={colSaving}
                              className="p-1 rounded hover:bg-gray-100 text-[#8E51FF] disabled:opacity-50 transition-colors flex-shrink-0"
                              title="Save">
                              {colSaving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
                            </button>
                            <button
                              onClick={() => setEditingCol(null)}
                              className="p-1 rounded hover:bg-gray-100 text-gray-400 transition-colors flex-shrink-0"
                              title="Cancel">
                              <X className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        ) : (
                          <div className="flex items-center gap-1.5 pl-2 group/cell">
                            <span className="text-sm text-gray-500 leading-relaxed flex-1">{desc || <span className="text-gray-300">—</span>}</span>
                            <button
                              onClick={() => { setEditingCol(colName); setColDescValue(desc || ''); }}
                              className="opacity-0 group-hover/row:opacity-100 p-1 rounded hover:bg-gray-100 text-gray-400 hover:text-gray-600 transition-all flex-shrink-0"
                              title="Edit description">
                              <Edit2 className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}

              {/* Joins tab (SQL only) */}
              {!isMongo && modalTab === 'joins' && (
                <div className="space-y-4">

                  {/* Add join button */}
                  <button
                    onClick={() => { setEditingJoin(null); setJoinForm(EMPTY_JOIN_FORM); setJoinFormOpen(true); }}
                    className="flex items-center gap-1.5 px-3 py-2 rounded-lg border border-dashed border-[#8E51FF]/40 text-[#8E51FF] text-sm font-medium hover:bg-[#8E51FF]/5 transition-colors w-full justify-center">
                    <Plus className="w-3.5 h-3.5" />
                    Add Join
                  </button>

                  {/* Outgoing joins */}
                  {outgoingJoins.length > 0 && (
                    <div>
                      <p className="text-[11px] font-semibold text-gray-400 uppercase tracking-wide mb-2">
                        Outgoing ({outgoingJoins.length})
                      </p>
                      <div className="space-y-2">
                        {outgoingJoins.map((j, i) => {
                          const sql = j.join_sql ?? j.on ?? (typeof j === 'string' ? j : JSON.stringify(j));
                          const isDeleting = !!j.join_id && deletingJoin === j.join_id;
                          return (
                            <div key={j.join_id ?? i} className="px-4 py-3 rounded-xl bg-gray-50 border border-gray-200 group/join">
                              <div className="flex items-start gap-2">
                                <GitMerge className="w-4 h-4 text-gray-400 flex-shrink-0 mt-0.5" />
                                <div className="flex-1 min-w-0">
                                  <span className="text-sm text-gray-800 font-mono leading-relaxed break-all">{sql}</span>
                                  <div className="flex items-center gap-2 mt-1.5 flex-wrap">
                                    {j.join_type && <span className="text-[10px] font-semibold bg-gray-200 text-gray-600 px-1.5 py-0.5 rounded">{j.join_type}</span>}
                                    {j.edge_type && <span className="text-[10px] font-semibold bg-[#8E51FF]/10 text-[#8E51FF] px-1.5 py-0.5 rounded">{j.edge_type}</span>}
                                    {j.source === 'user_defined' && <span className="text-[10px] font-semibold bg-emerald-50 text-emerald-600 border border-emerald-100 px-1.5 py-0.5 rounded">user defined</span>}
                                  </div>
                                  {j.join_desc && <p className="text-sm text-gray-500 mt-1.5 leading-relaxed">{j.join_desc}</p>}
                                </div>
                                <div className="flex items-center gap-1 opacity-0 group-hover/join:opacity-100 transition-opacity flex-shrink-0">
                                    <button
                                      onClick={() => { setEditingJoin(j); setJoinForm({ right_table: j.right_table ?? '', left_column: j.left_column ?? '', right_column: j.right_column ?? '', join_type: j.join_type ?? 'INNER', edge_type: j.edge_type ?? 'FK', join_desc: j.join_desc ?? '' }); setJoinFormOpen(true); setJoinWarning(null); }}
                                      className="p-1 rounded hover:bg-gray-200 text-gray-400 hover:text-gray-600 transition-colors"
                                      title="Edit join">
                                      <Edit2 className="w-3.5 h-3.5" />
                                    </button>
                                    <button
                                      onClick={() => deleteJoin(j.join_id)}
                                      disabled={isDeleting}
                                      className="p-1 rounded hover:bg-red-50 text-gray-400 hover:text-red-500 disabled:opacity-50 transition-colors"
                                      title="Delete join">
                                      {isDeleting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Trash2 className="w-3.5 h-3.5" />}
                                    </button>
                                </div>
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {/* Incoming joins */}
                  {incomingJoins.length > 0 && (
                    <div>
                      <p className="text-[11px] font-semibold text-gray-400 uppercase tracking-wide mb-2">
                        Incoming ({incomingJoins.length})
                      </p>
                      <div className="space-y-2">
                        {incomingJoins.map((j, i) => {
                          const sql = j.join_sql ?? j.on ?? (typeof j === 'string' ? j : JSON.stringify(j));
                          return (
                            <div key={j.join_id ?? i} className="px-4 py-3 rounded-xl bg-gray-50 border border-gray-200">
                              <div className="flex items-start gap-2">
                                <GitMerge className="w-4 h-4 text-gray-300 flex-shrink-0 mt-0.5" />
                                <div className="flex-1 min-w-0">
                                  <span className="text-sm text-gray-800 font-mono leading-relaxed break-all">{sql}</span>
                                  <div className="flex items-center gap-2 mt-1.5 flex-wrap">
                                    {j.join_type && <span className="text-[10px] font-semibold bg-gray-200 text-gray-600 px-1.5 py-0.5 rounded">{j.join_type}</span>}
                                    {j.edge_type && <span className="text-[10px] font-semibold bg-[#8E51FF]/10 text-[#8E51FF] px-1.5 py-0.5 rounded">{j.edge_type}</span>}
                                    {j.left_table && <span className="text-[10px] text-gray-400">from {j.left_table}</span>}
                                  </div>
                                  {j.join_desc && <p className="text-sm text-gray-500 mt-1.5 leading-relaxed">{j.join_desc}</p>}
                                </div>
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {/* Empty state */}
                  {outgoingJoins.length === 0 && incomingJoins.length === 0 && !joinFormOpen && (
                    <div className="flex flex-col items-center py-10 gap-2 text-center">
                      <GitMerge className="w-8 h-8 text-gray-200" />
                      <p className="text-sm text-gray-400">No joins defined for this table</p>
                      <p className="text-xs text-gray-300">Click "Add Join" above to connect this table to another</p>
                    </div>
                  )}

                </div>
              )}

            </div>

            {/* Footer */}
            <div className="flex items-center justify-end px-8 py-5 border-t border-gray-100 flex-shrink-0">
              <button onClick={() => setModalRec(null)}
                className="px-5 py-2.5 rounded-xl text-sm font-medium text-gray-500 hover:bg-gray-100 transition-colors">
                Close
              </button>
            </div>
          </div>
        </div>

        {/* Join form popup */}
        {joinFormOpen && (
          <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/40 p-4" onClick={() => { setJoinFormOpen(false); setEditingJoin(null); setJoinWarning(null); }}>
            <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6 space-y-4" onClick={e => e.stopPropagation()}>
              <div className="flex items-center justify-between">
                <p className="text-sm font-semibold text-gray-900">{editingJoin ? 'Edit Join' : 'New Join'}</p>
                <button onClick={() => { setJoinFormOpen(false); setEditingJoin(null); setJoinWarning(null); }}
                  className="p-1 rounded hover:bg-gray-100 text-gray-400 hover:text-gray-600 transition-colors">
                  <X className="w-4 h-4" />
                </button>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="text-[11px] font-semibold text-gray-500 uppercase tracking-wide mb-1 block">Right Table *</label>
                  <select value={joinForm.right_table} onChange={e => setJoinForm(f => ({ ...f, right_table: e.target.value }))}
                    className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40 bg-white">
                    <option value="">Select table…</option>
                    {(allTableNames.length ? allTableNames : tables)
                      .filter(t => t !== modalRec.name)
                      .map(t => <option key={t} value={t}>{t}</option>)}
                  </select>
                </div>
                <div />
                <div>
                  <label className="text-[11px] font-semibold text-gray-500 uppercase tracking-wide mb-1 block">Left Column *</label>
                  {Object.keys(modalRec.columns ?? {}).length > 0 ? (
                    <select value={joinForm.left_column} onChange={e => setJoinForm(f => ({ ...f, left_column: e.target.value }))}
                      className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40 bg-white">
                      <option value="">Select column…</option>
                      {Object.keys(modalRec.columns).map(c => <option key={c} value={c}>{c}</option>)}
                    </select>
                  ) : (
                    <input value={joinForm.left_column} onChange={e => setJoinForm(f => ({ ...f, left_column: e.target.value }))}
                      placeholder="Column name"
                      className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40" />
                  )}
                </div>
                <div>
                  <label className="text-[11px] font-semibold text-gray-500 uppercase tracking-wide mb-1 block">Right Column *</label>
                  {(() => {
                    const rightCols = Object.keys(
                      allRecommendedRef.current.get(joinForm.right_table)?.columns
                        ?? recommended.get(joinForm.right_table)?.columns
                        ?? {}
                    );
                    return rightCols.length > 0 ? (
                      <select value={joinForm.right_column} onChange={e => setJoinForm(f => ({ ...f, right_column: e.target.value }))}
                        className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40 bg-white">
                        <option value="">Select column…</option>
                        {rightCols.map(c => <option key={c} value={c}>{c}</option>)}
                      </select>
                    ) : (
                      <input value={joinForm.right_column} onChange={e => setJoinForm(f => ({ ...f, right_column: e.target.value }))}
                        placeholder="Column name"
                        className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40" />
                    );
                  })()}
                </div>
                <div>
                  <label className="text-[11px] font-semibold text-gray-500 uppercase tracking-wide mb-1 block">Join Type</label>
                  <select value={joinForm.join_type} onChange={e => setJoinForm(f => ({ ...f, join_type: e.target.value }))}
                    className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40 bg-white">
                    <option value="INNER">INNER</option>
                    <option value="LEFT">LEFT</option>
                    <option value="RIGHT">RIGHT</option>
                  </select>
                </div>
                <div>
                  <label className="text-[11px] font-semibold text-gray-500 uppercase tracking-wide mb-1 block">Edge Type</label>
                  <select value={joinForm.edge_type} onChange={e => setJoinForm(f => ({ ...f, edge_type: e.target.value }))}
                    className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40 bg-white">
                    <option value="FK">FK</option>
                    <option value="INFERRED">INFERRED</option>
                    <option value="SEMANTIC">SEMANTIC</option>
                  </select>
                </div>
                <div className="col-span-2">
                  <label className="text-[11px] font-semibold text-gray-500 uppercase tracking-wide mb-1 block">Description (optional)</label>
                  <input value={joinForm.join_desc} onChange={e => setJoinForm(f => ({ ...f, join_desc: e.target.value }))}
                    placeholder="Describe this join relationship…"
                    className="w-full border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/40" />
                </div>
              </div>

              <div className="flex items-center gap-2 justify-end pt-1">
                <button
                  onClick={() => { setJoinFormOpen(false); setEditingJoin(null); setJoinWarning(null); }}
                  className="px-4 py-2 rounded-lg text-sm font-medium text-gray-500 hover:bg-gray-100 transition-colors">
                  Cancel
                </button>
                <button
                  onClick={() => saveJoin(false)}
                  disabled={joinSaving || !joinForm.right_table || !joinForm.left_column || !joinForm.right_column}
                  className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-[#8E51FF] text-white text-sm font-medium hover:bg-[#7a3fe0] disabled:opacity-50 transition-colors">
                  {joinSaving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
                  {editingJoin ? 'Save Changes' : 'Add Join'}
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Delete confirmation popup */}
        {deleteWarning && (
          <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/40 p-4" onClick={() => setDeleteWarning(null)}>
            <div className="bg-white rounded-2xl shadow-2xl w-full max-w-sm p-6" onClick={e => e.stopPropagation()}>
              <div className="flex items-start gap-3 mb-4">
                <div className="w-9 h-9 rounded-full bg-red-100 flex items-center justify-center flex-shrink-0">
                  <AlertTriangle className="w-5 h-5 text-red-500" />
                </div>
                <div>
                  <p className="text-sm font-semibold text-gray-900 mb-1">Confirm Delete</p>
                  <p className="text-sm text-gray-600 leading-relaxed">{deleteWarning.message}</p>
                </div>
              </div>
              <div className="flex gap-2 justify-end">
                <button onClick={() => setDeleteWarning(null)}
                  className="px-4 py-2 rounded-lg text-sm font-medium text-gray-500 hover:bg-gray-100 transition-colors">
                  Cancel
                </button>
                <button
                  onClick={() => { const id = deleteWarning.joinId; setDeleteWarning(null); deleteJoin(id, true); }}
                  className="px-4 py-2 rounded-lg bg-red-500 text-white text-sm font-medium hover:bg-red-600 transition-colors">
                  Yes, delete
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Join compatibility warning popup */}
        {joinWarning && (
          <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/40 p-4" onClick={() => setJoinWarning(null)}>
            <div className="bg-white rounded-2xl shadow-2xl w-full max-w-sm p-6" onClick={e => e.stopPropagation()}>
              <div className="flex items-start gap-3 mb-4">
                <div className="w-9 h-9 rounded-full bg-amber-100 flex items-center justify-center flex-shrink-0">
                  <AlertTriangle className="w-5 h-5 text-amber-500" />
                </div>
                <div>
                  <p className="text-sm font-semibold text-gray-900 mb-1">Compatibility Warning</p>
                  <p className="text-sm text-gray-600 leading-relaxed">{joinWarning.message}</p>
                </div>
              </div>
              <div className="flex gap-2 justify-end">
                <button onClick={() => setJoinWarning(null)}
                  className="px-4 py-2 rounded-lg text-sm font-medium text-gray-500 hover:bg-gray-100 transition-colors">
                  Cancel
                </button>
                <button onClick={() => { setJoinWarning(null); saveJoin(true); }}
                  className="px-4 py-2 rounded-lg bg-amber-500 text-white text-sm font-medium hover:bg-amber-600 transition-colors">
                  Yes, proceed
                </button>
              </div>
            </div>
          </div>
        )}
        </>
        );
      })()}
    </div>
  );
};

// ─── Query Insights Panel (right sidebar) ────────────────────────────────────

const CONFIDENCE_CONFIG = {
  HIGH:   { color: 'text-[#7ee8a2]' },
  MEDIUM: { color: 'text-amber-400'  },
  LOW:    { color: 'text-red-400'    },
};

// Render a simple markdown ai_summary: bold **text** and bullet lines
const AiSummary = ({ text }) => {
  if (!text) return null;
  const lines = text.split('\n').filter(l => l.trim());
  return (
    <div className="space-y-1">
      {lines.map((line, i) => {
        const isBullet = line.trim().startsWith('- ') || line.trim().startsWith('* ');
        const isHeading = line.trim().startsWith('## ');
        const content = isHeading ? line.replace(/^##\s*/, '') : isBullet ? line.replace(/^[\-\*]\s*/, '') : line;
        // Inline bold: replace **text** with <strong>
        const parts = content.split(/(\*\*[^*]+\*\*)/g).map((p, j) =>
          p.startsWith('**') && p.endsWith('**')
            ? <strong key={j} className="text-gray-200 font-semibold">{p.slice(2, -2)}</strong>
            : p
        );
        if (isHeading) return <p key={i} className="text-[10px] font-semibold text-[#C4A7FF] uppercase tracking-wide mt-2">{parts}</p>;
        if (isBullet)  return <p key={i} className="text-[10px] text-gray-400 leading-relaxed flex gap-1.5"><span className="text-[#8E51FF] mt-0.5">•</span><span>{parts}</span></p>;
        return <p key={i} className="text-[10px] text-gray-400 leading-relaxed">{parts}</p>;
      })}
    </div>
  );
};

const QueryInsightsPanel = ({ previewResult, runResult, connectionId, associatedOutputs, contextKb, databaseKb, onApproved, onRetrain, question, thoughtText: thoughtTextProp, notedRules, kbSessionId, kbResponseSummary, onDeleteNotedRule, onClearNotedRules }) => {
  const [approving, setApproving]               = useState(false);
  const [approved, setApproved]                 = useState(false);
  const [showApprovalForm, setShowApprovalForm] = useState(false);
  const [label, setLabel]                       = useState('');
  const [approvalNotes, setApprovalNotes]       = useState('');
  const [confExpanded, setConfExpanded]         = useState(false);
  const [thoughtExpanded, setThoughtExpanded]   = useState(false);

  useEffect(() => {
    setApproved(false);
    setShowApprovalForm(false);
    setLabel('');
    setApprovalNotes('');
  }, [previewResult]);

  // Prefer runResult fields, fall back to previewResult for summary/explanation
  const { columns, data, row_count } = runResult ?? {};
  const result_summary = runResult?.result_summary ?? previewResult?.result_summary;
  const explanation    = runResult?.explanation    ?? previewResult?.explanation;
  const hasResult      = !!runResult;
  const confCfg        = CONFIDENCE_CONFIG[result_summary?.confidence_label] ?? CONFIDENCE_CONFIG.MEDIUM;

  // tables_used is now an array of enriched objects {table_name, description, role};
  // fall back to flat strings for older responses
  const rawTablesUsed = explanation?.tables_used ?? [];
  const isEnrichedTables = rawTablesUsed.length > 0 && typeof rawTablesUsed[0] === 'object';
  const enrichedTables = isEnrichedTables ? rawTablesUsed : [];
  const cleanTables = explanation?.context_size?.tables_used_in_query
    ?? (isEnrichedTables
      ? rawTablesUsed.map(t => t.table_name)
      : rawTablesUsed.filter(t => !t.includes("name='") && !t.includes('tool_call_id=')));

  // join_details: array of {table, condition, reason} objects or plain strings
  const joinDetails = (() => {
    const jd = explanation?.join_details;
    if (!jd) return null;
    if (Array.isArray(jd) && jd.length === 0) return null;
    if (Array.isArray(jd)) return jd;
    if (typeof jd === 'string') return [{ condition: jd }];
    return null;
  })();
  const joinFallbackText = !joinDetails ? (explanation?.join_reasoning ?? null) : null;

  // Pipeline steps for "Steps Taken" — only show completed phases
  const pipelineSteps = (previewResult?.steps ?? []).filter(
    s => s.step_type === 'pipeline_phase' && s.status === 'done'
  );

  // Thought tokens passed from the streaming message (no longer in steps)
  const thoughtText = thoughtTextProp?.trim() ?? '';

  const scopeSummary = result_summary?.context_size?.summary
    ?? previewResult?.context_for_connection?.scope_summary
    ?? null;

  const handleApprove = async () => {
    setApproving(true);
    try {
      const rc = row_count ?? data?.length ?? 0;
      const resolvedQuestion = question ?? previewResult?.question;
      const resolvedSql      = runResult?.sql_query ?? previewResult?.sql_query;
      const hasNl = !!resolvedQuestion && !!resolvedSql;
      const responseSummary = hasNl
        ? `${rc} rows returned`
        : (kbResponseSummary ?? undefined);
      await authenticatedFetchJson(getApiUrl('admin/query-playground/examples'), {
        method: 'POST',
        body: JSON.stringify({
          connection_id: connectionId,
          session_id: kbSessionId ?? undefined,
          response_summary: responseSummary,
          noted_rules: notedRules?.length ? notedRules : [],
          ...(hasNl ? {
            label: label || undefined,
            question: resolvedQuestion,
            sql_query: resolvedSql,
            context_kb:        contextKb?.entries  ?? [],
            database_kb:       databaseKb?.entries ?? [],
            context_kb_files:  contextKb?.files    ?? [],
            database_kb_files: databaseKb?.files   ?? [],
            associated_outputs: associatedOutputs ?? undefined,
            response_type: 'table',
            response_content: `${rc} rows returned`,
            response_payload: { columns, data },
            approval_notes: approvalNotes || undefined,
          } : {}),
        }),
      });
      setApproved(true);
      setShowApprovalForm(false);
      onClearNotedRules?.();
      showToast('GENERIC_SUCCESS', 'Added to memory — used as trusted SQL training context');
      onApproved?.();
    } catch (e) {
      showToast('GENERIC_ERROR', e.message || 'Failed to save');
    } finally {
      setApproving(false);
    }
  };


  return (
    <div className="flex flex-col flex-1 min-h-0 overflow-hidden" style={{ background: 'linear-gradient(160deg,#13101f 0%,#1c1530 100%)' }}>

      {/* ── Header ───────────────────────────────────────────── */}
      <div className="flex items-center gap-2 px-4 py-3 border-b border-white/5 flex-shrink-0">
        <BarChart2 className="w-4 h-4 text-[#C4A7FF]" />
        <span className="text-sm font-semibold text-white">Results</span>
      </div>

      <div className="flex-1 overflow-y-auto flex flex-col">


        {/* ── Empty state ──────────────────────────────────────── */}
        {!previewResult && (
          <div className="flex flex-col items-center justify-center flex-1 text-center gap-3 p-6">
            <BarChart2 className="w-8 h-8 opacity-20 text-[#C4A7FF]" />
            <p className="text-sm font-medium text-gray-500">Ask a question to see results</p>
          </div>
        )}

        {/* ── AI Thinking ──────────────────────────────────────── */}
        {thoughtText && (
          <div className="border-b border-white/5">
            <button
              onClick={() => setThoughtExpanded(v => !v)}
              className="w-full flex items-center gap-2 px-4 py-2.5 text-left hover:bg-white/5 transition-colors"
            >
              <span className="text-[10px] font-semibold text-gray-500 uppercase tracking-widest flex-1">AI Thinking</span>
              <ChevronDown className={`w-3 h-3 text-gray-500 transition-transform ${thoughtExpanded ? 'rotate-180' : ''}`} />
            </button>
            {thoughtExpanded && (
              <div className="px-4 pb-3">
                <p className="text-[11px] text-gray-400 leading-relaxed whitespace-pre-wrap font-mono bg-white/5 rounded-md p-3 max-h-48 overflow-y-auto">
                  {thoughtText}
                </p>
              </div>
            )}
          </div>
        )}

        {/* ── Steps Taken ──────────────────────────────────────── */}
        {pipelineSteps.length > 0 && (
          <div className="p-4 space-y-1.5 border-b border-white/5">
            <p className="text-[10px] font-semibold text-gray-500 uppercase tracking-widest mb-2">Steps Taken</p>
            {pipelineSteps.map((s, i) => (
              <div key={i} className="flex items-start gap-2">
                <CheckCircle2 className="w-3 h-3 text-[#8E51FF] flex-shrink-0 mt-0.5" />
                <div className="flex-1 min-w-0">
                  <p className="text-[11px] text-gray-300 leading-snug">{s.message}</p>
                  {s.detail && s.detail !== s.message && (
                    <p className="text-[10px] text-gray-500 mt-0.5">{s.detail}</p>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}

        {/* ── Confidence + table ───────────────────────────────── */}
        {hasResult && (
          <div className="p-4 space-y-3 border-b border-white/5">
            <div className="flex items-start justify-between">
              <p className="text-xs font-medium text-gray-400 mt-1">
                {result_summary?.title ?? 'Query Results'}
              </p>
              {result_summary?.confidence_score != null && (
                <button onClick={() => setConfExpanded(v => !v)} className="text-right group">
                  <p className={`text-3xl font-bold leading-none ${confCfg.color}`}>
                    {result_summary.confidence_score}
                  </p>
                  <p className={`text-[10px] font-semibold mt-0.5 uppercase tracking-wider ${confCfg.color}`}>
                    {result_summary.confidence_label} CONFIDENCE
                  </p>
                  <p className="text-[9px] text-gray-600 mt-0.5 group-hover:text-gray-400 transition-colors">
                    {confExpanded ? 'hide factors ▲' : 'show factors ▼'}
                  </p>
                </button>
              )}
            </div>

            {confExpanded && explanation?.confidence?.factors?.length > 0 && (
              <div className="space-y-1.5 rounded-lg border border-white/8 bg-white/3 p-3">
                {explanation.confidence.factors.map(factor => {
                  const awaitingExecution = factor.key === 'returned_data' && !hasResult;
                  return (
                    <div key={factor.key} className="flex items-start gap-2">
                      {awaitingExecution ? (
                        <span className="text-[10px] text-amber-400 mt-0.5 flex-shrink-0">⏳</span>
                      ) : factor.passed ? (
                        <Check className="w-3 h-3 text-emerald-400 mt-0.5 flex-shrink-0" />
                      ) : (
                        <XCircle className="w-3 h-3 text-red-400/70 mt-0.5 flex-shrink-0" />
                      )}
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center justify-between gap-2">
                          <p className="text-[10px] text-gray-300 leading-snug">{factor.label}</p>
                          <span className="text-[10px] text-gray-600 flex-shrink-0 tabular-nums">
                            {factor.points}/{factor.max_points}
                          </span>
                        </div>
                        {factor.note && (
                          <p className="text-[10px] text-gray-500 mt-0.5 leading-relaxed">
                            {awaitingExecution ? 'Awaiting execution' : factor.note}
                          </p>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {columns?.length > 0 && data?.length > 0 ? (
              <div className="rounded-lg overflow-hidden border border-white/10">
                <div className="overflow-x-auto max-h-48">
                  <table className="min-w-full text-xs">
                    <thead>
                      <tr className="border-b border-white/10" style={{ background: 'rgba(255,255,255,0.06)' }}>
                        {columns.map(c => (
                          <th key={c} className="px-3 py-2 text-left font-semibold text-gray-300 whitespace-nowrap">{c}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {data.map((row, i) => (
                        <tr key={i} className="border-b border-white/5 hover:bg-white/5 transition-colors">
                          {columns.map(c => (
                            <td key={c} className="px-3 py-2 text-gray-200 whitespace-nowrap">
                              {row[c] == null ? <span className="text-gray-600">—</span> : String(row[c])}
                            </td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : runResult ? (
              <p className="text-xs text-gray-500 italic">No data returned</p>
            ) : null}

            {row_count != null && (
              <p className="text-[10px] text-gray-500">{row_count} row{row_count !== 1 ? 's' : ''} returned</p>
            )}

            {scopeSummary && (
              <p className="text-[10px] text-gray-600 border-t border-white/5 pt-2">{scopeSummary}</p>
            )}
          </div>
        )}

        {/* ── Explanation ──────────────────────────────────────── */}
        {explanation && (
          <div className="p-4 space-y-4 border-b border-white/5">
            <p className="text-[10px] font-semibold text-gray-500 uppercase tracking-widest">Explanation</p>

            {(enrichedTables.length > 0 || cleanTables.length > 0) && (
              <div className="space-y-1.5">
                <div className="flex items-center gap-1.5">
                  <Table2 className="w-3 h-3 text-[#C4A7FF]" />
                  <p className="text-xs font-semibold text-[#C4A7FF]">Tables Used</p>
                </div>
                <div className="flex flex-col gap-1.5 pl-4">
                  {enrichedTables.length > 0 ? enrichedTables.map(t => (
                    <div key={t.table_name} className="flex items-start gap-2">
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <span className="text-[11px] font-semibold text-gray-200">{t.table_name}</span>
                          <span className={`inline-flex items-center px-1.5 py-0.5 rounded text-[9px] font-medium border ${
                            t.role === 'joined'
                              ? 'bg-[#8E51FF]/10 text-[#C4A7FF]/60 border-[#8E51FF]/15'
                              : 'bg-[#8E51FF]/20 text-[#C4A7FF] border-[#8E51FF]/30'
                          }`}>
                            {t.role}
                          </span>
                        </div>
                        {t.description != null ? (
                          <p className="text-[10px] text-gray-500 mt-0.5 leading-relaxed">{t.description}</p>
                        ) : (
                          <p className="text-[10px] text-gray-600 mt-0.5 italic">No description</p>
                        )}
                      </div>
                    </div>
                  )) : cleanTables.map(t => (
                    <span key={t} className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-medium bg-[#8E51FF]/15 text-[#C4A7FF] border border-[#8E51FF]/25">
                      {t}
                    </span>
                  ))}
                </div>
              </div>
            )}

            {explanation.logic_applied?.length > 0 && (
              <div className="space-y-1.5">
                <div className="flex items-center gap-1.5">
                  <Lightbulb className="w-3 h-3 text-[#C4A7FF]" />
                  <p className="text-xs font-semibold text-[#C4A7FF]">Logic Applied</p>
                </div>
                <p className="text-xs text-gray-400 leading-relaxed pl-4">
                  {explanation.logic_applied.join(' + ')}
                </p>
              </div>
            )}

            {(joinDetails || joinFallbackText) && (
              <div className="space-y-1.5">
                <div className="flex items-center gap-1.5">
                  <GitMerge className="w-3 h-3 text-[#C4A7FF]" />
                  <p className="text-xs font-semibold text-[#C4A7FF]">Join Reasoning</p>
                </div>
                {joinDetails ? (
                  <div className="pl-4 space-y-2">
                    {joinDetails.map((j, i) => (
                      <div key={i}>
                        {j.condition && (
                          <p className="text-[11px] font-mono text-gray-300 break-all">{j.condition}</p>
                        )}
                        {j.reason && (
                          <p className="text-[10px] text-gray-500 mt-0.5 leading-relaxed">{j.reason}</p>
                        )}
                      </div>
                    ))}
                  </div>
                ) : (
                  <p className="text-xs text-gray-400 leading-relaxed pl-4">{joinFallbackText}</p>
                )}
              </div>
            )}

            {explanation.documents_context_used?.length > 0 && (
              <div className="space-y-1.5">
                <div className="flex items-center gap-1.5">
                  <FileText className="w-3 h-3 text-[#C4A7FF]" />
                  <p className="text-xs font-semibold text-[#C4A7FF]">Documents / Context Used</p>
                </div>
                <p className="text-xs text-gray-400 leading-relaxed pl-4">
                  {explanation.documents_context_used.join(', ')}
                </p>
              </div>
            )}

            {explanation.ai_summary && (
              <div className="border-t border-white/5 pt-3">
                <AiSummary text={explanation.ai_summary} />
              </div>
            )}
          </div>
        )}

      </div>

      {/* ── Sticky: Improve the model ────────────────────────── */}
      {(hasResult || !!notedRules?.length) && (
        <div className="flex-shrink-0 border-t border-white/5 p-4 space-y-2.5">
          <p className="text-[10px] font-semibold text-gray-500 uppercase tracking-widest">Improve the model</p>

          {/* Noted rules list */}
          {!!notedRules?.length && (
            <div className="space-y-1.5">
              <div className="flex items-center gap-1.5">
                <Brain className="w-3 h-3 text-[#C4A7FF]" />
                <span className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide">Noted Rules</span>
                <span className="inline-flex items-center justify-center w-3.5 h-3.5 rounded-full bg-[#8E51FF] text-white text-[9px] font-bold">{notedRules.length}</span>
              </div>
              {notedRules.map((rule, idx) => (
                <div key={idx} className="flex items-start gap-2 bg-white/5 border border-white/10 rounded-lg px-2.5 py-2">
                  <p className="flex-1 text-xs text-gray-300 leading-relaxed">{rule.rule_text}</p>
                  <button onClick={() => onDeleteNotedRule?.(idx)} className="flex-shrink-0 text-gray-500 hover:text-red-400 transition-colors mt-0.5">
                    <X className="w-3 h-3" />
                  </button>
                </div>
              ))}
            </div>
          )}

          {showApprovalForm && !approved && (
            <div className="space-y-2 rounded-lg p-3 border border-white/10 bg-white/5">
              <div>
                <label className="text-[10px] font-semibold text-gray-500 uppercase tracking-wide block mb-1">Label (optional)</label>
                <input value={label} onChange={e => setLabel(e.target.value)}
                  placeholder="e.g. Regional sales by quarter"
                  className="w-full bg-white/5 border border-white/10 rounded-md px-2.5 py-1.5 text-xs text-gray-200 placeholder-gray-600 focus:outline-none focus:ring-1 focus:ring-[#8E51FF]" />
              </div>
              <div>
                <label className="text-[10px] font-semibold text-gray-500 uppercase tracking-wide block mb-1">Notes (optional)</label>
                <textarea value={approvalNotes} onChange={e => setApprovalNotes(e.target.value)} rows={2}
                  placeholder="Approved as the preferred pattern for…"
                  className="w-full bg-white/5 border border-white/10 rounded-md px-2.5 py-2 text-xs text-gray-200 placeholder-gray-600 focus:outline-none focus:ring-1 focus:ring-[#8E51FF] resize-none" />
              </div>
            </div>
          )}

          {approved ? (
            <div className="flex items-center gap-2 text-xs text-emerald-400 py-1">
              <CheckCircle2 className="w-3.5 h-3.5" /> Added to memory
            </div>
          ) : (
            <button
              onClick={showApprovalForm ? handleApprove : () => setShowApprovalForm(true)}
              disabled={approving}
              className="w-full flex items-center justify-center gap-2 px-3 py-2.5 bg-emerald-500 hover:bg-emerald-600 text-white rounded-xl text-sm font-semibold disabled:opacity-50 transition-colors">
              {approving
                ? <Loader2 className="w-4 h-4 animate-spin" />
                : <span className="text-base leading-none font-bold">+</span>}
              {showApprovalForm ? 'Confirm Add to Memory' : 'Add to Memory'}
            </button>
          )}

          <button onClick={onRetrain}
            className="w-full flex items-center justify-center gap-2 px-3 py-2.5 rounded-xl text-sm font-semibold text-gray-300 border border-white/10 hover:bg-white/5 transition-colors">
            <RotateCcw className="w-3.5 h-3.5" />
            Retrain
          </button>
        </div>
      )}
    </div>
  );
};

// ─── Training Library ("Approved" tab) ───────────────────────────────────────

const TrainingLibrary = ({ connectionId, refreshKey }) => {
  const [examples, setExamples] = useState([]);
  const [loading, setLoading]   = useState(true);
  const [error, setError]       = useState(null);
  const [expanded, setExpanded] = useState({});
  const [toggling, setToggling] = useState({});
  const [editing, setEditing]   = useState({});  // id → { question, sql_query, label }
  const [saving, setSaving]     = useState({});
  const [confirmDelete, setConfirmDelete] = useState({});
  const [deleting, setDeleting] = useState({});

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const base = connectionId
        ? `admin/query-playground/examples?connection_id=${connectionId}&active_only=false`
        : `admin/query-playground/examples?active_only=false`;
      const data = await authenticatedFetchJson(getApiUrl(base));
      setExamples((data?.items ?? []).filter(item => item.response_type === 'table'));
    } catch (e) { setError(e.message || 'Failed to load'); }
    finally { setLoading(false); }
  }, [connectionId]);

  useEffect(() => { load(); }, [load, refreshKey]);

  const handleToggleActive = async (ex) => {
    setToggling(t => ({ ...t, [ex.id]: true }));
    try {
      await authenticatedFetchJson(getApiUrl(`admin/query-playground/examples/${ex.id}`), {
        method: 'PATCH', body: JSON.stringify({ is_active: !ex.is_active }),
      });
      setExamples(prev => prev.map(e => e.id === ex.id ? { ...e, is_active: !e.is_active } : e));
    } catch (e) { showToast('GENERIC_ERROR', e.message || 'Failed to update'); }
    finally { setToggling(t => ({ ...t, [ex.id]: false })); }
  };

  const startEdit = (ex) => {
    setEditing(prev => ({ ...prev, [ex.id]: { question: ex.question ?? '', sql_query: ex.sql_query ?? '', label: ex.label ?? '' } }));
    setExpanded(e => ({ ...e, [ex.id]: true }));
  };

  const cancelEdit = (id) => setEditing(prev => { const n = { ...prev }; delete n[id]; return n; });

  const handleSave = async (ex) => {
    const draft = editing[ex.id];
    const body = {};
    if (draft.question !== ex.question) body.question = draft.question;
    if (draft.sql_query !== ex.sql_query) body.sql_query = draft.sql_query;
    if (draft.label !== (ex.label ?? '')) body.label = draft.label;
    if (!Object.keys(body).length) { cancelEdit(ex.id); return; }
    setSaving(s => ({ ...s, [ex.id]: true }));
    try {
      await authenticatedFetchJson(getApiUrl(`admin/query-playground/examples/${ex.id}`), {
        method: 'PATCH', body: JSON.stringify(body),
      });
      setExamples(prev => prev.map(e => e.id === ex.id ? { ...e, ...body } : e));
      cancelEdit(ex.id);
      showToast('GENERIC_SUCCESS', 'Saved');
    } catch (e) { showToast('GENERIC_ERROR', e.message || 'Failed to save'); }
    finally { setSaving(s => ({ ...s, [ex.id]: false })); }
  };

  const handleDelete = async (ex) => {
    setDeleting(d => ({ ...d, [ex.id]: true }));
    try {
      await authenticatedFetchJson(getApiUrl(`admin/query-playground/examples/${ex.id}`), {
        method: 'PATCH', body: JSON.stringify({ is_active: false }),
      });
      setExamples(prev => prev.filter(e => e.id !== ex.id));
      showToast('GENERIC_SUCCESS', 'Deleted');
    } catch (e) { showToast('GENERIC_ERROR', e.message || 'Failed to delete'); }
    finally { setDeleting(d => ({ ...d, [ex.id]: false })); setConfirmDelete(c => { const n = { ...c }; delete n[ex.id]; return n; }); }
  };

  if (loading) return <div className="flex items-center justify-center py-12 gap-2 text-sm text-gray-400"><Loader2 className="w-5 h-5 animate-spin" />Loading…</div>;
  if (error)   return <div className="flex flex-col items-center py-10 gap-2"><AlertCircle className="w-5 h-5 text-red-400" /><p className="text-sm text-red-500">{error}</p><button onClick={load} className="text-sm text-[#8E51FF] hover:underline">Retry</button></div>;
  if (examples.length === 0) return (
    <div className="flex flex-col items-center py-16 gap-2 text-gray-400">
      <BookOpen className="w-8 h-8" />
      <p className="text-sm font-medium">No approved examples yet</p>
      <p className="text-xs text-center max-w-64">Approve a response in the Playground to build trusted SQL training context.</p>
    </div>
  );

  return (
    <div className="space-y-2">
      {examples.map(ex => {
        const isOpen  = expanded[ex.id];
        const draft   = editing[ex.id];
        const isEditing = !!draft;
        const isConfirmingDelete = !!confirmDelete[ex.id];
        return (
          <div key={ex.id} className={`border rounded-xl overflow-hidden transition-opacity duration-150 ${ex.is_active ? 'border-gray-200' : 'border-gray-100 opacity-60'}`}>
            <div className="flex items-center gap-3 px-4 py-3 bg-white cursor-pointer hover:bg-gray-50 transition-colors"
              onClick={() => !isEditing && setExpanded(e => ({ ...e, [ex.id]: !e[ex.id] }))}>
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  {ex.label && <span className="text-sm font-semibold text-gray-900">{ex.label}</span>}
                  <span className={`inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium border ${ex.is_active ? 'bg-green-50 text-green-700 border-green-200' : 'bg-gray-100 text-gray-500 border-gray-200'}`}>
                    {ex.is_active ? 'Active' : 'Inactive'}
                  </span>
                </div>
                <p className="text-xs text-gray-500 mt-0.5 truncate">{ex.question}</p>
              </div>
              <div className="flex items-center gap-2 flex-shrink-0">
                <button onClick={e => { e.stopPropagation(); navigator.clipboard.writeText(ex.sql_query ?? '').then(() => showToast('GENERIC_SUCCESS', 'Copied')); }}
                  className="p-1.5 text-gray-400 hover:text-gray-600 border border-gray-200 rounded-md" title="Copy SQL">
                  <Copy className="w-3.5 h-3.5" />
                </button>
                <button onClick={e => { e.stopPropagation(); startEdit(ex); }}
                  className="p-1.5 text-gray-400 hover:text-[#8E51FF] border border-gray-200 rounded-md" title="Edit">
                  <Edit2 className="w-3.5 h-3.5" />
                </button>
                {isConfirmingDelete ? (
                  <>
                    <span className="text-[10px] text-red-500 font-medium">Delete?</span>
                    <button onClick={e => { e.stopPropagation(); handleDelete(ex); }} disabled={deleting[ex.id]}
                      className="px-2 py-1 text-[10px] font-medium bg-red-500 text-white rounded-md disabled:opacity-50" title="Confirm delete">
                      {deleting[ex.id] ? <Loader2 className="w-3 h-3 animate-spin" /> : 'Yes'}
                    </button>
                    <button onClick={e => { e.stopPropagation(); setConfirmDelete(c => { const n = { ...c }; delete n[ex.id]; return n; }); }}
                      className="px-2 py-1 text-[10px] font-medium bg-gray-100 text-gray-600 rounded-md">No</button>
                  </>
                ) : (
                  <button onClick={e => { e.stopPropagation(); setConfirmDelete(c => ({ ...c, [ex.id]: true })); }}
                    className="p-1.5 text-gray-400 hover:text-red-500 border border-gray-200 rounded-md" title="Delete">
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                )}
                <button onClick={e => { e.stopPropagation(); handleToggleActive(ex); }} disabled={toggling[ex.id]}
                  className="p-1.5 text-gray-400 hover:text-gray-600 border border-gray-200 rounded-md disabled:opacity-50" title={ex.is_active ? 'Deactivate' : 'Reactivate'}>
                  {toggling[ex.id] ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : ex.is_active ? <ToggleRight className="w-3.5 h-3.5 text-green-500" /> : <ToggleLeft className="w-3.5 h-3.5" />}
                </button>
                {isOpen ? <ChevronDown className="w-4 h-4 text-gray-400" /> : <ChevronRight className="w-4 h-4 text-gray-400" />}
              </div>
            </div>
            {isOpen && (
              <div className="border-t border-gray-100 px-4 py-3 space-y-3 bg-gray-50">
                {isEditing ? (
                  <>
                    <div>
                      <label className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Label</label>
                      <input value={draft.label} onChange={e => setEditing(prev => ({ ...prev, [ex.id]: { ...prev[ex.id], label: e.target.value } }))}
                        className="mt-1 w-full text-sm border border-gray-200 rounded-lg px-3 py-1.5 bg-white focus:outline-none focus:ring-1 focus:ring-[#8E51FF]" placeholder="Label (optional)" />
                    </div>
                    <div>
                      <label className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Question</label>
                      <textarea value={draft.question} onChange={e => setEditing(prev => ({ ...prev, [ex.id]: { ...prev[ex.id], question: e.target.value } }))}
                        rows={3} className="mt-1 w-full text-sm border border-gray-200 rounded-lg px-3 py-1.5 bg-white focus:outline-none focus:ring-1 focus:ring-[#8E51FF] resize-y" />
                    </div>
                    <div>
                      <label className="text-xs font-semibold text-gray-500 uppercase tracking-wide">SQL</label>
                      <textarea value={draft.sql_query} onChange={e => setEditing(prev => ({ ...prev, [ex.id]: { ...prev[ex.id], sql_query: e.target.value } }))}
                        rows={5} className="mt-1 w-full text-xs font-mono border border-gray-200 rounded-lg px-3 py-1.5 bg-gray-900 text-green-300 focus:outline-none focus:ring-1 focus:ring-[#8E51FF] resize-y" />
                    </div>
                    <div className="flex gap-2">
                      <button onClick={() => handleSave(ex)} disabled={saving[ex.id]}
                        className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-[#8E51FF] text-white hover:bg-[#7a3fe0] disabled:opacity-50 transition-colors">
                        {saving[ex.id] ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}Save
                      </button>
                      <button onClick={() => cancelEdit(ex.id)}
                        className="px-3 py-1.5 rounded-lg text-xs font-medium text-gray-500 border border-gray-200 hover:bg-gray-100">Cancel</button>
                    </div>
                  </>
                ) : (
                  <>
                    <div><p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-1">Question</p><p className="text-sm text-gray-800">{ex.question}</p></div>
                    {ex.sql_query && (
                      <div>
                        <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-1">SQL</p>
                        <pre className="text-xs bg-gray-900 text-green-300 rounded-lg p-3 overflow-x-auto whitespace-pre-wrap break-words">{ex.sql_query}</pre>
                      </div>
                    )}
                    {ex.approval_notes && <div><p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-1">Notes</p><p className="text-xs text-gray-600">{ex.approval_notes}</p></div>}
                    <div className="flex gap-4 text-xs text-gray-400">
                      {ex.approved_by && <span>By: <span className="text-gray-600">{ex.approved_by}</span></span>}
                      {ex.approved_at && <span>At: <span className="text-gray-600">{new Date(ex.approved_at).toLocaleString()}</span></span>}
                    </div>
                  </>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
};


// ─── Noted Rules Library ("Approved KB" tab) ─────────────────────────────────

const NotedRulesLibrary = ({ connectionId, refreshKey }) => {
  const [rules, setRules]       = useState([]);
  const [loading, setLoading]   = useState(true);
  const [error, setError]       = useState(null);
  const [expanded, setExpanded] = useState({});
  const [toggling, setToggling] = useState({});
  const [editing, setEditing]   = useState({});  // id → { question, label }
  const [saving, setSaving]     = useState({});
  const [confirmDelete, setConfirmDelete] = useState({});
  const [deleting, setDeleting] = useState({});

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const base = connectionId
        ? `admin/query-playground/examples?connection_id=${connectionId}&active_only=false`
        : `admin/query-playground/examples?active_only=false`;
      const data = await authenticatedFetchJson(getApiUrl(base));
      setRules((data?.items ?? []).filter(item => item.response_type === 'noted_rule'));
    } catch (e) { setError(e.message || 'Failed to load'); }
    finally { setLoading(false); }
  }, [connectionId]);

  useEffect(() => { load(); }, [load, refreshKey]);

  const handleToggleActive = async (rule) => {
    setToggling(t => ({ ...t, [rule.id]: true }));
    try {
      await authenticatedFetchJson(getApiUrl(`admin/query-playground/examples/${rule.id}`), {
        method: 'PATCH', body: JSON.stringify({ is_active: !rule.is_active }),
      });
      setRules(prev => prev.map(r => r.id === rule.id ? { ...r, is_active: !rule.is_active } : r));
    } catch (e) { showToast('GENERIC_ERROR', e.message || 'Failed to update'); }
    finally { setToggling(t => ({ ...t, [rule.id]: false })); }
  };

  const startEdit = (rule) => {
    setEditing(prev => ({ ...prev, [rule.id]: { question: rule.question ?? '', label: rule.label ?? '' } }));
    setExpanded(e => ({ ...e, [rule.id]: true }));
  };

  const cancelEdit = (id) => setEditing(prev => { const n = { ...prev }; delete n[id]; return n; });

  const handleSave = async (rule) => {
    const draft = editing[rule.id];
    const body = {};
    if (draft.question !== rule.question) body.question = draft.question;
    if (draft.label !== (rule.label ?? '')) body.label = draft.label;
    if (!Object.keys(body).length) { cancelEdit(rule.id); return; }
    setSaving(s => ({ ...s, [rule.id]: true }));
    try {
      await authenticatedFetchJson(getApiUrl(`admin/query-playground/examples/${rule.id}`), {
        method: 'PATCH', body: JSON.stringify(body),
      });
      setRules(prev => prev.map(r => r.id === rule.id ? { ...r, ...body } : r));
      cancelEdit(rule.id);
      showToast('GENERIC_SUCCESS', 'Saved');
    } catch (e) { showToast('GENERIC_ERROR', e.message || 'Failed to save'); }
    finally { setSaving(s => ({ ...s, [rule.id]: false })); }
  };

  const handleDelete = async (rule) => {
    setDeleting(d => ({ ...d, [rule.id]: true }));
    try {
      await authenticatedFetchJson(getApiUrl(`admin/query-playground/examples/${rule.id}`), {
        method: 'PATCH', body: JSON.stringify({ is_active: false }),
      });
      setRules(prev => prev.filter(r => r.id !== rule.id));
      showToast('GENERIC_SUCCESS', 'Deleted');
    } catch (e) { showToast('GENERIC_ERROR', e.message || 'Failed to delete'); }
    finally { setDeleting(d => ({ ...d, [rule.id]: false })); setConfirmDelete(c => { const n = { ...c }; delete n[rule.id]; return n; }); }
  };

  if (loading) return <div className="flex items-center justify-center py-12 gap-2 text-sm text-gray-400"><Loader2 className="w-5 h-5 animate-spin" />Loading…</div>;
  if (error)   return <div className="flex flex-col items-center py-10 gap-2"><AlertCircle className="w-5 h-5 text-red-400" /><p className="text-sm text-red-500">{error}</p><button onClick={load} className="text-sm text-[#8E51FF] hover:underline">Retry</button></div>;
  if (rules.length === 0) return (
    <div className="flex flex-col items-center py-16 gap-2 text-gray-400">
      <BookOpen className="w-8 h-8" />
      <p className="text-sm font-medium">No noted rules yet</p>
      <p className="text-xs text-center max-w-64">Noted rules captured from Playground sessions will appear here.</p>
    </div>
  );

  return (
    <div className="space-y-2">
      {rules.map(rule => {
        const isOpen = expanded[rule.id];
        const draft  = editing[rule.id];
        const isEditing = !!draft;
        const isConfirmingDelete = !!confirmDelete[rule.id];
        return (
          <div key={rule.id} className={`border rounded-xl overflow-hidden transition-opacity duration-150 ${rule.is_active ? 'border-gray-200' : 'border-gray-100 opacity-60'}`}>
            <div className="flex items-center gap-3 px-4 py-3 bg-white cursor-pointer hover:bg-gray-50 transition-colors"
              onClick={() => !isEditing && setExpanded(e => ({ ...e, [rule.id]: !e[rule.id] }))}>
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  {rule.label && <span className="text-sm font-semibold text-gray-900">{rule.label}</span>}
                  <span className={`inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium border ${rule.is_active ? 'bg-purple-50 text-purple-700 border-purple-200' : 'bg-gray-100 text-gray-500 border-gray-200'}`}>
                    {rule.is_active ? 'Active' : 'Inactive'}
                  </span>
                </div>
                <p className="text-xs text-gray-500 mt-0.5 truncate">{rule.question}</p>
              </div>
              <div className="flex items-center gap-2 flex-shrink-0">
                <button onClick={e => { e.stopPropagation(); startEdit(rule); }}
                  className="p-1.5 text-gray-400 hover:text-[#8E51FF] border border-gray-200 rounded-md" title="Edit">
                  <Edit2 className="w-3.5 h-3.5" />
                </button>
                {isConfirmingDelete ? (
                  <>
                    <span className="text-[10px] text-red-500 font-medium">Delete?</span>
                    <button onClick={e => { e.stopPropagation(); handleDelete(rule); }} disabled={deleting[rule.id]}
                      className="px-2 py-1 text-[10px] font-medium bg-red-500 text-white rounded-md disabled:opacity-50">
                      {deleting[rule.id] ? <Loader2 className="w-3 h-3 animate-spin" /> : 'Yes'}
                    </button>
                    <button onClick={e => { e.stopPropagation(); setConfirmDelete(c => { const n = { ...c }; delete n[rule.id]; return n; }); }}
                      className="px-2 py-1 text-[10px] font-medium bg-gray-100 text-gray-600 rounded-md">No</button>
                  </>
                ) : (
                  <button onClick={e => { e.stopPropagation(); setConfirmDelete(c => ({ ...c, [rule.id]: true })); }}
                    className="p-1.5 text-gray-400 hover:text-red-500 border border-gray-200 rounded-md" title="Delete">
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                )}
                <button onClick={e => { e.stopPropagation(); handleToggleActive(rule); }} disabled={toggling[rule.id]}
                  className="p-1.5 text-gray-400 hover:text-gray-600 border border-gray-200 rounded-md disabled:opacity-50" title={rule.is_active ? 'Deactivate' : 'Reactivate'}>
                  {toggling[rule.id] ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : rule.is_active ? <ToggleRight className="w-3.5 h-3.5 text-purple-500" /> : <ToggleLeft className="w-3.5 h-3.5" />}
                </button>
                {isOpen ? <ChevronDown className="w-4 h-4 text-gray-400" /> : <ChevronRight className="w-4 h-4 text-gray-400" />}
              </div>
            </div>
            {isOpen && (
              <div className="border-t border-gray-100 px-4 py-3 space-y-3 bg-gray-50">
                {isEditing ? (
                  <>
                    <div>
                      <label className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Label</label>
                      <input value={draft.label} onChange={e => setEditing(prev => ({ ...prev, [rule.id]: { ...prev[rule.id], label: e.target.value } }))}
                        className="mt-1 w-full text-sm border border-gray-200 rounded-lg px-3 py-1.5 bg-white focus:outline-none focus:ring-1 focus:ring-[#8E51FF]" placeholder="Label (optional)" />
                    </div>
                    <div>
                      <label className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Rule</label>
                      <textarea value={draft.question} onChange={e => setEditing(prev => ({ ...prev, [rule.id]: { ...prev[rule.id], question: e.target.value } }))}
                        rows={4} className="mt-1 w-full text-sm border border-gray-200 rounded-lg px-3 py-1.5 bg-white focus:outline-none focus:ring-1 focus:ring-[#8E51FF] resize-y" />
                    </div>
                    <div className="flex gap-2">
                      <button onClick={() => handleSave(rule)} disabled={saving[rule.id]}
                        className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-[#8E51FF] text-white hover:bg-[#7a3fe0] disabled:opacity-50 transition-colors">
                        {saving[rule.id] ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}Save
                      </button>
                      <button onClick={() => cancelEdit(rule.id)}
                        className="px-3 py-1.5 rounded-lg text-xs font-medium text-gray-500 border border-gray-200 hover:bg-gray-100">Cancel</button>
                    </div>
                  </>
                ) : (
                  <>
                    <div><p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-1">Rule</p><p className="text-sm text-gray-800">{rule.question}</p></div>
                    {rule.approval_notes && <div><p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-1">KB ID</p><p className="text-xs text-gray-500 font-mono">{rule.approval_notes}</p></div>}
                    <div className="flex gap-4 text-xs text-gray-400">
                      {rule.approved_by && <span>By: <span className="text-gray-600">{rule.approved_by}</span></span>}
                      {rule.approved_at && <span>At: <span className="text-gray-600">{new Date(rule.approved_at).toLocaleString()}</span></span>}
                    </div>
                  </>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
};


// ─── Interrupt form (planner clarification / plan preview) ─────────────────────
//
// Rendered when the planner pauses the graph and emits an `interrupt_request`.
// Two payload shapes are supported:
//   • plan_clarification — planner has questions; user types a free-text answer
//   • plan_preview       — planner proposes a plan; user approves or requests changes
// On submit, the parent re-calls the same query-preview endpoint with `resume_answer`.

const InterruptForm = ({ payload, disabled, onResume }) => {
  const [answer, setAnswer] = useState('');

  const isPreview =
    payload?.type === 'plan_preview'
    || payload?.type === 'plan_approval';
  const markdown = stripPlaceholderClarificationMarkdown(payload?.markdown || payload?.plan_markdown || '');
  const questions = sanitizeClarificationQuestions(
    payload?.clarification_questions?.length
      ? payload.clarification_questions
      : (isPlaceholderClarificationText(payload?.question) ? [] : [payload?.question])
  );
  const conflictNote = Array.isArray(payload?.context?.conflicts)
    ? payload.context.conflicts.find((c) => !isPlaceholderClarificationText(c))
    : null;
  const isClarification =
    !isPreview && (
      payload?.has_clarifications === true
      || payload?.type === 'plan_clarification'
      || payload?.type === 'clarification'
      || payload?.type === 'grounding_empty'
      || questions.length > 0
    );

  const handleApprove = () => { if (!disabled) onResume({ approved: true }); };
  const handleSubmit  = () => {
    const trimmed = answer.trim();
    if (!trimmed || disabled) return;
    // Clarifications resume with a plain text answer; previews resume with a correction dict.
    // Typing "approved" in the form (or main chat) should still approve the plan.
    if (isPreview && /^(approved|approve|yes)$/i.test(trimmed)) {
      onResume({ approved: true });
      return;
    }
    onResume(isPreview ? { correction: trimmed } : trimmed);
  };

  return (
    <div className="flex justify-start">
      <div className="max-w-[80%] w-full">
        <div className="flex items-start gap-2">
          <div className="w-6 h-6 rounded-full bg-[#8E51FF]/10 border border-[#8E51FF]/20 flex items-center justify-center flex-shrink-0 mt-0.5">
            <Sparkles className="w-3 h-3 text-[#8E51FF]" />
          </div>
          <div className="flex-1 rounded-xl border border-[#8E51FF]/30 bg-white shadow-sm overflow-hidden">
            <div className="px-4 py-2.5 border-b border-gray-100 bg-[#8E51FF]/5">
              <span className="text-[11px] font-semibold text-[#8E51FF] uppercase tracking-wide">
                {isPreview ? 'Review plan' : 'A few questions first'}
              </span>
            </div>

            <div className="px-4 py-3 space-y-3">
              {markdown && (
                <div className="text-sm text-gray-700 leading-relaxed">
                  <MarkdownRenderer content={markdown} />
                </div>
              )}

              {isClarification && !markdown && questions.length > 0 && (
                <div className="space-y-1">
                  {questions.length > 1 && (
                    <p className="text-xs font-medium text-gray-500">Please answer the following:</p>
                  )}
                  {questions.map((q, i) => (
                    <p key={i} className="text-sm text-gray-700">{questions.length > 1 ? `${i + 1}. ` : ''}{q}</p>
                  ))}
                </div>
              )}
              {isClarification && conflictNote && (
                <p className="text-xs text-amber-700 bg-amber-50 border border-amber-100 rounded-md px-2.5 py-1.5 leading-relaxed">
                  {conflictNote}
                </p>
              )}
              {isClarification && questions.length === 0 && !markdown && (
                <p className="text-xs text-gray-500">
                  No specific questions were returned. Type <span className="font-medium">skip</span> to continue, or add any extra context below.
                </p>
              )}

              <textarea
                value={answer}
                onChange={(e) => setAnswer(e.target.value)}
                disabled={disabled}
                placeholder={isPreview ? 'Request changes to the plan (optional)…' : 'Type your answer…'}
                rows={3}
                className="w-full px-3 py-2 text-sm rounded-lg border border-gray-200 text-gray-700 placeholder-gray-400 focus:outline-none focus:border-[#8E51FF]/50 resize-y disabled:opacity-50"
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) handleSubmit();
                }}
              />

              <div className="flex items-center gap-2">
                {isPreview && (
                  <button
                    onClick={handleApprove}
                    disabled={disabled}
                    className="flex items-center gap-1.5 px-4 py-1.5 rounded-lg bg-[#8E51FF] text-white text-xs font-medium hover:bg-[#7c3aed] disabled:opacity-50 transition-colors">
                    <Check className="w-3.5 h-3.5" />
                    Approve Plan
                  </button>
                )}
                <button
                  onClick={handleSubmit}
                  disabled={disabled || !answer.trim()}
                  className={`flex items-center gap-1.5 px-4 py-1.5 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 ${
                    isPreview
                      ? 'border border-gray-200 text-gray-600 hover:bg-gray-100'
                      : 'bg-[#8E51FF] text-white hover:bg-[#7c3aed]'
                  }`}>
                  {disabled && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                  {isPreview ? 'Suggest Changes' : 'Submit Answer'}
                </button>
                {isClarification && (
                  <button
                    type="button"
                    onClick={() => { if (!disabled) onResume('skip'); }}
                    disabled={disabled}
                    className="flex items-center gap-1.5 px-4 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-100 text-xs font-medium transition-colors disabled:opacity-50">
                    Skip
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};

// ─── Root ──────────────────────────────────────────────────────────────────────

let _msgId = 0;
const nextId = () => ++_msgId;

/** Build a short user-facing summary of an interrupt resume answer for the chat bubble. */
const summarizeResumeAnswer = (resumeAnswer) => {
  if (typeof resumeAnswer === 'string') return resumeAnswer;
  if (resumeAnswer?.approved === true) return 'Approved plan';
  if (resumeAnswer?.correction) return resumeAnswer.correction;
  return 'Submitted';
};

const LOADING_LABELS = {
  classifying: 'Classifying…',
  generating:  'Generating SQL…',
  chatting:    'Processing…',
  answering:   'Searching document…',
};

const AdminQueryPlayground = ({
  initialConnectionId = null,
  initialRunId = null,
  kbBootstrapAt = null,
  onInsightsChange,
  retrainQuestion,
  onRetrainConsumed,
  approvedBump,
  contextKb,
  databaseKb,
  onKbPanelData,
}) => {
  const [activeTab, setActiveTab] = useState('playground');
  const { user } = useAuth();
  const navigate = useNavigate();
  const isAdminUser = useMemo(() => {
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    return roles.some((r) => ['admin', 'superadmin'].includes(String(r || '').trim().toLowerCase()));
  }, [user]);

  // Connection
  const [connection, setConnection] = useState(null);
  const [documentIngest, setDocumentIngest] = useState(null);
  const [documentRetrying, setDocumentRetrying] = useState(false);
  const [userCleared, setUserCleared] = useState(false);
  // Sticky TRAINING_FOCUS / location.state must apply once — not after user picks another connection
  const initialFocusAppliedRef = useRef(false);
  const lastKbBootstrapAtRef = useRef(kbBootstrapAt);

  // KB pipeline — governed runs via /kb/runs + SSE events (REST /status fallback)
  const [kbStatus, setKbStatus] = useState(null); // null = not checked yet
  const kbWatchStopRef = useRef(null);
  const [kbRunId, setKbRunId] = useState(null);
  const [statusEpoch, setStatusEpoch] = useState(0);
  const [gateQuestions, setGateQuestions] = useState([]);
  const [gateLoading, setGateLoading] = useState(false);
  const [gateSubmitting, setGateSubmitting] = useState(false);
  const [gateError, setGateError] = useState(null);
  const [kbStarting, setKbStarting] = useState(false);
  const [kbResuming, setKbResuming] = useState(false);
  const [kbRetrying, setKbRetrying] = useState(false);
  const [kbVectorRetrying, setKbVectorRetrying] = useState(false);
  const [kbCancelling, setKbCancelling] = useState(false);
  const [kbCancelConfirmOpen, setKbCancelConfirmOpen] = useState(false);
  const [mavenRestriction, setMavenRestriction] = useState(null);
  const [finalReviewGroups, setFinalReviewGroups] = useState({});
  const [finalReviewSummary, setFinalReviewSummary] = useState(null);
  const [finalReviewBatch, setFinalReviewBatch] = useState(null);
  const [finalReviewBatchIndex, setFinalReviewBatchIndex] = useState(0);
  const [finalReviewLoading, setFinalReviewLoading] = useState(false);
  const [finalReviewPublishing, setFinalReviewPublishing] = useState(false);
  const [finalReviewError, setFinalReviewError] = useState(null);
  const [finalReviewStatusMessage, setFinalReviewStatusMessage] = useState(null);
  const finalReviewSnapshotBuiltAtRef = useRef(null);
  const finalReviewPrefetchRunRef = useRef(null);
  const finalReviewAutoOpenRunRef = useRef(null);
  const finalReviewGroupsRef = useRef({});
  const finalReviewAllBatchesLoadedRef = useRef(null);
  const [queuedSince, setQueuedSince] = useState(null);
  const [kbActionModalOpen, setKbActionModalOpen] = useState(false);
  const [kbCreatePriority, setKbCreatePriority] = useState(KB_PRIORITY_DEFAULT);
  const [kbPriorityUpdating, setKbPriorityUpdating] = useState(false);
  const [kbStartConfirmOpen, setKbStartConfirmOpen] = useState(false);
  const fetchingPendingRef = useRef(false);
  const fetchingReviewRef = useRef(false);
  const gateQuestionsRef = useRef([]);
  gateQuestionsRef.current = gateQuestions;
  const examplesCacheRefreshedForRunRef = useRef(null);

  // Tables
  const [selectedTables, setSelectedTables] = useState(new Set());

  // Chat history — each entry has a `type` + type-specific fields
  const [messages, setMessages]     = useState([]);
  const [inputText, setInputText]   = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [sessionId, setSessionId]   = useState(null);
  const [notedRules, setNotedRules] = useState([]);

  // Approved tab refresh
  const [libraryKey, setLibraryKey] = useState(0);

  const chatEndRef = useRef(null);
  const pendingPlannerClarificationRef = useRef(null);
  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages]);

  // When parent bumps approvedBump (e.g. after approving a training), refresh library + clear session
  useEffect(() => {
    if (approvedBump) {
      setLibraryKey(k => k + 1);
      setSessionId(null);
      setMessages([]);
      setNotedRules([]);
    }
  }, [approvedBump]);

  const stopKbWatch = useCallback(() => {
    kbWatchStopRef.current?.();
    kbWatchStopRef.current = null;
  }, []);

  const applyPendingHitlResponse = useCallback((runId, gate, data) => {
    const pending = (data?.questions || [])
      .filter((q) => !q.status || q.status === 'pending')
      .map(normalizeHitlQuestion);
    setGateQuestions(pending);
    setGateError(null);
    if (pending.length > 0) {
      setKbStatus((prev) => mapRunStatusToUi({
        ...prev,
        run_id: runId,
        workflow_state: gate || prev?.workflow_state || WORKFLOW_STATES.JOIN_CLARIFICATION,
        has_pending_questions: true,
        pending_questions_count: pending.length,
        action_required: true,
        status_message: WORKFLOW_STATE_LABELS[gate] || 'Clarification needed',
      }));
    } else {
      setKbStatus((prev) => mapRunStatusToUi({
        ...prev,
        run_id: runId,
        workflow_state: gate || prev?.workflow_state || WORKFLOW_STATES.JOIN_CLARIFICATION,
        has_pending_questions: false,
        pending_questions_count: 0,
        action_required: Boolean(prev?.action_required),
      }));
    }
    return pending;
  }, []);

  const fetchPendingForGate = useCallback(async (runId, gate, options = {}) => {
    if (!runId) return;
    if (fetchingPendingRef.current) {
      if (!gateQuestionsRef.current?.length) setGateLoading(true);
      return;
    }
    fetchingPendingRef.current = true;
    const blockUi = !gateQuestionsRef.current?.length;
    if (blockUi) setGateLoading(true);
    try {
      const data = await getPendingHitl(runId, gate || GATE_JOIN, {
        next_endpoint: options.next_endpoint,
        refresh_display: options.refresh_display === true,
        onDisplayRewritePoll: ({ data: pollData }) => {
          applyPendingHitlResponse(runId, gate, pollData);
          setGateLoading(false);
        },
      });
      const pending = applyPendingHitlResponse(runId, gate, data);
    } catch (e) {
      const classified = classifyKbError(e);
      setGateError(
        classified?.message
        || e?.message
        || 'We couldn’t prepare the business review. Please try again.',
      );
    } finally {
      setGateLoading(false);
      fetchingPendingRef.current = false;
    }
  }, [applyPendingHitlResponse]);

  const loadFinalReview = useCallback(async (runId, options = {}) => {
    if (!runId || fetchingReviewRef.current) return;
    const prefetchOnly = options.prefetchOnly === true;
    const forceFetch = options.refresh === true || options.forceFetch === true;
    const cache = finalReviewAllBatchesLoadedRef.current;
    if (
      !forceFetch
      && !prefetchOnly
      && cache?.runId === runId
      && reviewGroupsHaveItems(finalReviewGroupsRef.current)
    ) {
      setFinalReviewLoading(false);
      setFinalReviewStatusMessage(null);
      return;
    }
    fetchingReviewRef.current = true;
    if (!prefetchOnly) {
      setFinalReviewLoading(true);
    }
    setFinalReviewError(null);
    setFinalReviewStatusMessage(null);
    try {
      const batchIndex = options.batch_index ?? options.batchIndex ?? finalReviewBatchIndex;
      const explicitBatch = options.batch_index ?? options.batchIndex;
      const prefetchAll = options.prefetchAllBatches !== false
        && (explicitBatch == null || explicitBatch === 0);
      const raw = await getFinalReview(runId, {
        next_endpoint: options.next_endpoint,
        refresh: options.refresh === true,
        batch_index: batchIndex,
        batch_size: options.batch_size ?? options.batchSize,
        waitForSnapshot: options.waitForSnapshot,
        onPoll: (pollInfo) => {
          if (pollInfo?.phase === 'rewriting') {
            setFinalReviewStatusMessage('Polishing business wording…');
            return;
          }
          if (pollInfo?.phase === 'snapshot') {
            setFinalReviewStatusMessage('Preparing business definitions…');
            return;
          }
          setFinalReviewStatusMessage('Preparing business definitions…');
        },
      });
      let normalized = normalizeFinalReviewPayload(raw);
      const totalBatches = normalized.batch?.total_batches ?? 1;
      if (prefetchAll && totalBatches > 1) {
        for (let page = 1; page < totalBatches; page += 1) {
          setFinalReviewStatusMessage(
            `Loading business definitions (${page + 1}/${totalBatches})…`,
          );
          const pageRaw = await getFinalReviewBatchPage(runId, page, {
            next_endpoint: options.next_endpoint,
            batch_size: normalized.batch?.batch_size,
          });
          normalized = mergeFinalReviewNormalized(
            normalized,
            normalizeFinalReviewPayload(pageRaw),
          );
          setFinalReviewGroups(normalized.groups);
        }
        normalized = {
          ...normalized,
          batch: {
            ...(normalized.batch || {}),
            batch_index: 0,
            loaded_all_batches: true,
          },
        };
      }
      finalReviewSnapshotBuiltAtRef.current = normalized.snapshot_built_at ?? null;
      finalReviewGroupsRef.current = normalized.groups || {};
      finalReviewAllBatchesLoadedRef.current = {
        runId,
        builtAt: normalized.snapshot_built_at ?? null,
      };
      setFinalReviewGroups(normalized.groups);
      setFinalReviewSummary(normalized.summary ?? null);
      setFinalReviewBatch(normalized.batch ?? null);
      if (normalized.batch?.batch_index != null) {
        setFinalReviewBatchIndex(normalized.batch.batch_index);
      } else if (options.batch_index != null) {
        setFinalReviewBatchIndex(options.batch_index);
      }
      setFinalReviewStatusMessage(null);
    } catch (e) {
      // Handbook §5.7: GET /review 409 → refresh run status; do not bypass unresolved gates
      if (e?.status === 409) {
        try {
          const status = mapRunStatusToUi(await getKbRunStatus(runId));
          setKbStatus(status);
          setKbRunId(runId);
          if (connection?.id) {
            setActiveKbRun(connection.id, buildActiveRunPatch(status, {
              run_id: runId,
              connection_id: connection.id,
              active: isRunWatchActive(status),
            }));
          }
          if (isClarificationState(status.workflow_state)
            || status.has_pending_questions
            || status.next_action === NEXT_ACTIONS.ANSWER_QUESTIONS) {
            await fetchPendingForGate(
              runId,
              status.current_gate || gateForWorkflowState(status.workflow_state),
            );
            setKbActionModalOpen(true);
            setFinalReviewError('Final review is blocked until Gate 1 / Gate 2 answers are complete.');
            setFinalReviewGroups({});
            return;
          }
          if (status.workflow_state === WORKFLOW_STATES.FINAL_REVIEW
            || status.next_action === NEXT_ACTIONS.REVIEW_AND_PUBLISH) {
            const blocker = e?.detail?.message
              || e?.detail?.blocking_reason
              || e?.message
              || status.blocking_reason
              || status.status_message
              || 'Unresolved blockers remain. Publication is blocked until they are resolved.';
            setFinalReviewError(String(blocker));
          } else {
            setFinalReviewError(status.status_message || 'Review not available for current run state.');
            setKbActionModalOpen(false);
          }
          setFinalReviewGroups({});
          return;
        } catch (refreshErr) {
          const classified = classifyKbError(refreshErr);
          setFinalReviewError(classified?.message || refreshErr?.message || 'Failed to refresh run after review conflict');
          setFinalReviewGroups({});
          return;
        }
      }
      const classified = classifyKbError(e);
      const message = classified?.message || e?.message || 'We couldn’t prepare the business review. Please try again.';
      setFinalReviewError(message);
      setFinalReviewGroups({});
      setFinalReviewStatusMessage(null);
    } finally {
      if (!prefetchOnly) {
        setFinalReviewLoading(false);
      }
      fetchingReviewRef.current = false;
    }
  }, [connection?.id, fetchPendingForGate]);

  useEffect(() => {
    finalReviewGroupsRef.current = finalReviewGroups;
  }, [finalReviewGroups]);

  const dismissStaleKbHumanAction = useCallback((status) => {
    if (!kbStatusRequiresHumanActionUi(status)) {
      setKbActionModalOpen(false);
      setGateQuestions([]);
      setGateError(null);
    }
  }, []);

  const watchKbRun = useCallback((runId, connectionId) => {
    stopKbWatch();
    if (!runId) return;

    const { stop } = subscribeToKbRunEvents(runId, {
      onStatus: (data) => {
        if (connectionId != null) {
          setActiveKbRun(connectionId, buildActiveRunPatch(data, {
            run_id: runId,
            connection_id: connectionId,
          }));
        }
        if (isCancellingState(data)) {
          setKbCancelling(true);
          setKbActionModalOpen(false);
        } else if (isCancelledState(data)) {
          setKbCancelling(false);
          setKbActionModalOpen(false);
        }
        if (isQueuedState(data.workflow_state)) {
          setQueuedSince((prev) => resolveKbQueuedAnchorMs(data) ?? prev);
        } else {
          setQueuedSince(null);
        }
        const merged = mergeKbStatusPreserveMode(
          getActiveKbRun(connectionId),
          data,
          connectionId,
        );
        setKbStatus((prev) => {
          if (isClarificationState(prev?.workflow_state) && gateQuestionsRef.current.length > 0
            && isClarificationState(merged.workflow_state)
            && !isCancellingState(merged)) {
            return { ...prev, ...merged, label: merged.label || prev.label };
          }
          return merged;
        });
        dismissStaleKbHumanAction(merged);
        if (
          kbStatusRequiresFinalReviewUi(merged)
          && kbFinalReviewSnapshotReady(merged)
          && runId
          && finalReviewAutoOpenRunRef.current !== runId
        ) {
          finalReviewAutoOpenRunRef.current = runId;
          setKbActionModalOpen(true);
        }
        if (
          kbFinalReviewSnapshotReady(merged)
          && runId
          && finalReviewPrefetchRunRef.current !== runId
          && !fetchingReviewRef.current
        ) {
          finalReviewPrefetchRunRef.current = runId;
          loadFinalReview(runId, { prefetchOnly: true }).catch(() => {
            finalReviewPrefetchRunRef.current = null;
          });
        }
        // Schema-impact: refresh query-example libraries once after post_publish
        const modeForRefresh = data.mode
          || getActiveKbRun(connectionId)?.mode;
        if (
          data.post_publish_complete
          && data.workflow_state === WORKFLOW_STATES.COMPLETED
          && isDdlUpdateMode(modeForRefresh)
          && examplesCacheRefreshedForRunRef.current !== runId
        ) {
          examplesCacheRefreshedForRunRef.current = runId;
          setLibraryKey((k) => k + 1);
        }
      },
      onPendingQuestions: ({ gate, endpoint, payload }) => {
        if (payload?.workflow_state === WORKFLOW_STATES.FINAL_REVIEW
          || payload?.next_action === NEXT_ACTIONS.REVIEW_AND_PUBLISH) {
          setFinalReviewError(null);
          const merged = mapRunStatusToUi(payload || {});
          if (!kbFinalReviewSnapshotReady(merged)) {
            setFinalReviewLoading(false);
            return;
          }
          setFinalReviewLoading(true);
          setKbActionModalOpen(true);
          loadFinalReview(runId, { next_endpoint: endpoint || payload?.next_endpoint });
          return;
        }
        const pendingStatus = mergeKbStatusPreserveMode(
          getActiveKbRun(connectionId),
          payload || {},
          connectionId,
        );
        if (!kbStatusRequiresHitlUi(pendingStatus)) {
          dismissStaleKbHumanAction(pendingStatus);
          return;
        }
        setGateLoading(true);
        setGateQuestions([]);
        fetchPendingForGate(runId, gate, {
          next_endpoint: endpoint || payload?.next_endpoint,
        });
        setKbActionModalOpen(true);
      },
      onActionRequired: (data) => {
        const merged = mergeKbStatusPreserveMode(
          getActiveKbRun(connectionId),
          data,
          connectionId,
        );
        if (isCancellingState(merged) || isCancelledState(merged)) {
          setKbStatus(merged);
          setKbActionModalOpen(false);
          return;
        }
        setKbStatus(merged);
        if (merged.workflow_state === WORKFLOW_STATES.FINAL_REVIEW
          || merged.next_action === NEXT_ACTIONS.REVIEW_AND_PUBLISH) {
          setGateQuestions([]);
          if (!kbFinalReviewSnapshotReady(merged)) {
            setFinalReviewLoading(false);
            return;
          }
          setFinalReviewGroups({});
          setFinalReviewError(null);
          setFinalReviewLoading(true);
          setKbActionModalOpen(true);
          loadFinalReview(runId, { next_endpoint: merged.next_endpoint });
          return;
        }
        if (kbStatusRequiresHitlUi(merged)) {
          setGateLoading(true);
          setGateQuestions([]);
          fetchPendingForGate(
            runId,
            merged.current_gate || gateForWorkflowState(merged.workflow_state),
            { next_endpoint: merged.next_endpoint },
          );
          setKbActionModalOpen(true);
        } else if (kbStatusRequiresFinalReviewUi(merged)) {
          setGateQuestions([]);
          if (kbFinalReviewSnapshotReady(merged)) {
            setFinalReviewGroups({});
            setFinalReviewLoading(true);
            loadFinalReview(runId, { next_endpoint: merged.next_endpoint });
            setKbActionModalOpen(true);
          }
        } else {
          dismissStaleKbHumanAction(merged);
        }
      },
      onComplete: (data) => {
        const merged = mergeKbStatusPreserveMode(
          getActiveKbRun(connectionId),
          data,
          connectionId,
        );
        setKbStatus(merged);
        setQueuedSince(null);
        setKbCancelling(false);
        setKbActionModalOpen(false);
        if (merged.is_terminal && merged.workflow_state === WORKFLOW_STATES.COMPLETED) {
          if (connectionId != null) clearActiveKbRun(connectionId, WORKFLOW_STATES.COMPLETED);
          setGateQuestions([]);
          setFinalReviewGroups({});
          const modeForRefresh = merged.mode || getActiveKbRun(connectionId)?.mode;
          if (
            merged.post_publish_complete
            && isDdlUpdateMode(modeForRefresh)
            && examplesCacheRefreshedForRunRef.current !== runId
          ) {
            examplesCacheRefreshedForRunRef.current = runId;
            setLibraryKey((k) => k + 1);
          }
        }
        if (merged.workflow_state === WORKFLOW_STATES.FAILED
          || merged.workflow_state === WORKFLOW_STATES.EXPIRED
          || merged.workflow_state === WORKFLOW_STATES.CANCELLED) {
          if (connectionId != null) clearActiveKbRun(connectionId, merged.workflow_state);
        }
        // Cancel SSE often omits next_action=resume — refresh so Resume button appears
        if (merged.workflow_state === WORKFLOW_STATES.CANCELLED && runId) {
          getKbRunStatus(runId)
            .then((raw) => {
              const fresh = mergeKbStatusPreserveMode(
                { mode: merged.mode },
                mapRunStatusToUi(raw),
                connectionId,
              );
              setKbStatus(fresh);
              setKbRunId(runId);
              setKbCancelling(false);
            })
            .catch(() => { /* keep SSE cancelled payload */ });
        }
      },
      onError: (err) => {
        const status = err?.status && typeof err.status === 'object' ? err.status : null;
        if (status?.workflow_state === WORKFLOW_STATES.FAILED
          || status?.status === 'failed'
          || status?.failure) {
          setKbStatus(status);
          setQueuedSince(null);
          setKbCancelling(false);
          return;
        }
        if (runId && (err?.message?.includes('status_stream_failed')
          || err?.classified?.code === 'status_stream_failed')) {
          getKbRunStatus(runId)
            .then((raw) => {
              const mapped = mergeKbStatusPreserveMode(
                getActiveKbRun(connectionId),
                mapRunStatusToUi(raw),
                connectionId,
              );
              setKbStatus(mapped);
              setKbRunId(runId);
            })
            .catch(() => { /* SSE/REST watcher continues */ });
        }
        const maven = parseMavenRestriction(err) || parseMavenRestriction(err?.classified);
        if (maven) {
          setMavenRestriction(maven);
          showToast('GENERIC_ERROR', maven.message);
        }
      },
    });

    kbWatchStopRef.current = stop;
  }, [stopKbWatch, fetchPendingForGate, loadFinalReview, dismissStaleKbHumanAction]);

  /** Start SSE/REST watch; load review items only when snapshot is ui_ready (avoids GET /review storm). */
  const enterFinalReviewFlow = useCallback(async (runId, status, options = {}) => {
    if (!runId || !kbStatusRequiresFinalReviewUi(status)) return;
    const connectionId = connection?.id ?? connection?.connection_id ?? null;
    watchKbRun(runId, connectionId);
    if (!kbFinalReviewSnapshotReady(status)) {
      setFinalReviewLoading(false);
      return;
    }
    if (options.openModal !== false) {
      setKbActionModalOpen(true);
    }
    await loadFinalReview(runId, {
      next_endpoint: status.next_endpoint,
      ...(options.loadOptions || {}),
    });
  }, [connection?.id, connection?.connection_id, loadFinalReview, watchKbRun]);

  // Final review async submit: SSE is off in final_review — poll status for submit_progress.
  useEffect(() => {
    const runId = kbRunId || kbStatus?.run_id;
    const frJob = getAsyncSubmitJob(kbStatus, 'final_review');
    if (!runId || !isAsyncSubmitJobActive(frJob)) return undefined;
    const connectionId = connection?.id ?? connection?.connection_id ?? null;
    let cancelled = false;
    const tick = async () => {
      try {
        const raw = await getKbRunStatus(runId);
        if (cancelled) return;
        setKbStatus((prev) => mergeKbStatusPreserveMode(
          prev,
          mapRunStatusToUi(raw),
          connectionId,
        ));
      } catch {
        /* ignore transient poll errors */
      }
    };
    const id = setInterval(tick, 4000);
    tick();
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [
    kbRunId,
    kbStatus?.run_id,
    kbStatus?.async_submit_jobs?.final_review?.status,
    connection?.id,
    connection?.connection_id,
  ]);

  // On connection change: restore last run via GET /kb/runs/{run_id}/status
  useEffect(() => {
    let cancelled = false;
    stopKbWatch();
    setGateQuestions([]);
    setGateError(null);
    setFinalReviewGroups({});
    setFinalReviewError(null);
    setQueuedSince(null);
    setKbCancelling(false);
    setKbCancelConfirmOpen(false);
    setMavenRestriction(null);
    fetchingPendingRef.current = false;
    fetchingReviewRef.current = false;

    const connectionId = connection?.id ?? connection?.connection_id ?? null;
    if (connectionId == null || connectionId === '' || isDocumentConnection(connection)) {
      setKbRunId(null);
      setKbStatus(isDocumentConnection(connection)
        ? { status: 'idle', is_ready: false, percent: 0, label: 'Not applicable' }
        : null);
      return () => {
        cancelled = true;
        stopKbWatch();
      };
    }

    const restoredRunId = resolveKbRunId(connectionId, connection)
      || (initialRunId && String(connectionId) === String(initialConnectionId)
        ? String(initialRunId)
        : null);

    setKbRunId(restoredRunId || null);

    // No known run — idle immediately (do not leave kbStatus null / skip /status forever)
    if (!restoredRunId) {
      setKbStatus({
        status: 'idle',
        is_ready: false,
        percent: 0,
        label: 'Knowledge base not built',
      });
      return () => {
        cancelled = true;
        stopKbWatch();
      };
    }

    setActiveKbRun(connectionId, {
      run_id: restoredRunId,
      active: true,
    });

    const init = async () => {
      try {
        // Always hit GET /kb/runs/{run_id}/status — do not depend on a helper short-circuit
        const raw = await getKbRunStatus(restoredRunId);
        if (cancelled) return;
        const status = mapRunStatusToUi(raw);
        const withMode = mergeKbStatusPreserveMode(
          getActiveKbRun(connectionId),
          status,
          connectionId,
        );
        setKbStatus(withMode);
        setKbRunId(withMode.run_id || restoredRunId);
        if (isQueuedState(withMode.workflow_state)) {
          setQueuedSince(resolveKbQueuedAnchorMs(withMode));
        }
        if (isCancellingState(withMode)) setKbCancelling(true);

        if (isCancelledState(withMode) || withMode.workflow_state === WORKFLOW_STATES.CANCELLED) {
          clearActiveKbRun(connectionId, WORKFLOW_STATES.CANCELLED);
          return;
        }

        if (kbStatusRequiresFinalReviewUi(withMode)) {
          if (cancelled) return;
          await enterFinalReviewFlow(restoredRunId, withMode);
          if (kbFinalReviewSnapshotReady(withMode)) {
            finalReviewAutoOpenRunRef.current = restoredRunId;
          }
          return;
        }
        if (kbStatusRequiresHitlUi(withMode)) {
          await fetchPendingForGate(
            restoredRunId,
            withMode.current_gate || gateForWorkflowState(withMode.workflow_state),
            { next_endpoint: withMode.next_endpoint },
          );
          if (cancelled) return;
          setKbActionModalOpen(true);
        } else {
          dismissStaleKbHumanAction(withMode);
        }
        if (isRunWatchActive(withMode) || isCancellingState(withMode)) {
          watchKbRun(restoredRunId, connectionId);
        } else if (withMode.is_terminal && withMode.workflow_state === WORKFLOW_STATES.COMPLETED) {
          clearActiveKbRun(connectionId, WORKFLOW_STATES.COMPLETED);
          setKbRunId(withMode.run_id || restoredRunId);
        }
      } catch (_) {
        if (cancelled) return;
        // Stale / unknown run_id — treat as not built
        setKbStatus({
          status: 'idle',
          is_ready: false,
          percent: 0,
          label: 'Knowledge base not built',
          message: 'Previous run could not be loaded. Start a new pipeline run.',
        });
        setKbRunId(null);
      }
    };

    init();
    return () => {
      cancelled = true;
      stopKbWatch();
    };
  }, [connection?.id, connection?.connection_id, statusEpoch]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleGateSubmit = async (answers) => {
    if (!kbRunId) return;
    if (kbCancelling || isCancellingState(kbStatus) || isCancelledState(kbStatus)) {
      setGateError('This run is being cancelled. Actions are locked.');
      return;
    }
    if (!isKbRunOwner(kbStatus, user)) {
      setGateError('Only the user who started this run can submit answers.');
      return;
    }
    setGateSubmitting(true);
    setGateError(null);
    try {
      const gate = kbStatus?.current_gate
        || gateForWorkflowState(kbStatus?.workflow_state)
        || GATE_JOIN;
      const result = await submitHitlAnswers(kbRunId, gate, answers, {
        onPoll: () => {
          setGateError(null);
        },
      });
      setGateQuestions([]);
      // Gate 1 → normally segment_b1_queued; Gate 2 → normally segment_b2_queued
      const nextState = result?.state
        || result?.workflow_state
        || (gate === WORKFLOW_STATES.SEMANTIC_CLARIFICATION
          ? WORKFLOW_STATES.SEGMENT_B2_QUEUED
          : WORKFLOW_STATES.SEGMENT_B1_QUEUED);
      const dispatchFailed = result?.dispatch_status === 'failed';
      const mapped = mapRunStatusToUi({
        ...kbStatus,
        ...result,
        run_id: kbRunId,
        workflow_state: nextState,
        has_pending_questions: false,
        pending_questions_count: 0,
        action_required: false,
        status_message: dispatchFailed
          ? 'Answers saved, but worker dispatch failed. Use Resume when the worker is available.'
          : (result?.status_message
            || WORKFLOW_STATE_LABELS[nextState]
            || 'Answers accepted — work queued'),
      });
      setKbStatus(mapped);
      if (connection?.id) {
        setActiveKbRun(connection.id, { run_id: kbRunId, workflow_state: mapped.workflow_state });
      }
      if (dispatchFailed) {
        showToast('GENERIC_ERROR', 'Answers saved — resume when the worker recovers (do not resubmit)');
        setQueuedSince(resolveKbQueuedAnchorMs(mapped));
        setKbActionModalOpen(false);
        return;
      }
      showToast(
        'GENERIC_SUCCESS',
        result?.asyncAccepted
          ? 'Answers processed — reconnecting to pipeline'
          : 'Answers submitted — reconnecting to pipeline',
      );
      setKbActionModalOpen(false);
      watchKbRun(kbRunId, connection?.id);
    } catch (e) {
      const classified = classifyKbError(e);
      setGateError(classified?.message || e?.message || 'Failed to submit answers');
    } finally {
      setGateSubmitting(false);
    }
  };

  const handleReviewSubmit = async (submitPayload) => {
    if (!kbRunId) return;
    if (kbCancelling || isCancellingState(kbStatus) || isCancelledState(kbStatus)) {
      setFinalReviewError('This run is being cancelled. Actions are locked.');
      return;
    }
    if (!isKbRunOwner(kbStatus, user)) {
      setFinalReviewError('Only the user who started this run can submit final decisions.');
      return;
    }
    setFinalReviewPublishing(true);
    setFinalReviewError(null);
    try {
      const body = Array.isArray(submitPayload)
        ? { decisions: submitPayload }
        : (submitPayload && typeof submitPayload === 'object' ? { ...submitPayload } : { decisions: [] });
      if (!Array.isArray(body.decisions)) {
        body.decisions = [];
      }
      if (finalReviewSnapshotBuiltAtRef.current && body.snapshot_built_at == null) {
        body.snapshot_built_at = finalReviewSnapshotBuiltAtRef.current;
      }
      const result = await submitFinalReview(kbRunId, body, {
        snapshot_built_at: finalReviewSnapshotBuiltAtRef.current,
        onPoll: ({ raw, job }) => {
          const msg = raw?.status_message;
          if (msg) setFinalReviewStatusMessage(msg);
          if (raw && connection?.id != null) {
            setKbStatus((prev) => mergeKbStatusPreserveMode(
              prev,
              mapRunStatusToUi(raw),
              connection.id,
            ));
          } else if (job && kbStatus) {
            setKbStatus((prev) => ({
              ...prev,
              async_submit_jobs: {
                ...(prev.async_submit_jobs || {}),
                final_review: { ...(prev.async_submit_jobs?.final_review || {}), ...job },
              },
            }));
          }
        },
      });
      const nextState = result?.state || result?.workflow_state || WORKFLOW_STATES.PUBLISH_QUEUED;

      // Edit introduced ambiguity — Gate 2 reopened (batch not committed)
      if (nextState === WORKFLOW_STATES.SEMANTIC_CLARIFICATION) {
        const mapped = mapRunStatusToUi({
          ...kbStatus,
          ...result,
          run_id: kbRunId,
          workflow_state: WORKFLOW_STATES.SEMANTIC_CLARIFICATION,
          action_required: true,
          status_message: result?.message
            || 'Edit introduced ambiguity. Gate 2 semantic clarification reopened.',
        });
        setKbStatus(mapped);
        setFinalReviewGroups({});
        showToast('GENERIC_ERROR', result?.message || 'Edit reopened Gate 2 — answer clarification questions');
        await fetchPendingForGate(kbRunId, WORKFLOW_STATES.SEMANTIC_CLARIFICATION);
        return;
      }

      const dispatchFailed = result?.dispatch_status === 'failed';
      const mapped = mapRunStatusToUi({
        ...kbStatus,
        ...result,
        run_id: kbRunId,
        workflow_state: nextState,
        status_message: dispatchFailed
          ? 'Decisions saved, but publication dispatch failed. Use Resume when the worker is available.'
          : (result?.message
            || result?.status_message
            || WORKFLOW_STATE_LABELS[nextState]
            || 'Publication queued'),
        dispatch_status: result?.dispatch_status,
      });
      setKbStatus(mapped);
      setFinalReviewGroups({});
      finalReviewGroupsRef.current = {};
      finalReviewAllBatchesLoadedRef.current = null;
      if (connection?.id) {
        setActiveKbRun(connection.id, { run_id: kbRunId, workflow_state: mapped.workflow_state });
      }
      if (dispatchFailed) {
        showToast('GENERIC_ERROR', 'Decisions saved — resume when the worker recovers (do not resubmit)');
        setQueuedSince(resolveKbQueuedAnchorMs(mapped));
        setKbActionModalOpen(false);
        return;
      }
      showToast('GENERIC_SUCCESS', result?.message || 'Review submitted — watching publication');
      setKbActionModalOpen(false);
      watchKbRun(kbRunId, connection?.id);
    } catch (e) {
      if (e?.asyncSubmitFailed) {
        finalReviewAllBatchesLoadedRef.current = null;
        const errText = String(e?.message || e?.job?.error || '');
        const errCode = String(e?.job?.error_code || '').toLowerCase();
        if (/stale/i.test(errText) || errCode === 'stale_snapshot') {
          await loadFinalReview(kbRunId, { refresh: true, forceFetch: true });
          setFinalReviewError(
            'The review list changed while processing. Decisions were not applied — review the refreshed list and submit again.',
          );
          return;
        }
        try {
          const raw = await getKbRunStatus(kbRunId);
          setKbStatus((prev) => mergeKbStatusPreserveMode(
            prev,
            mapRunStatusToUi(raw),
            connection?.id,
          ));
        } catch { /* ignore */ }
        setFinalReviewError(errText || 'Submission processing failed. You can try submitting again.');
        return;
      }
      const submitCode = getFinalReviewSubmitErrorCode(e);
      if (submitCode === 'stale_snapshot') {
        await loadFinalReview(kbRunId, { refresh: true });
        setFinalReviewError(
          'The review list changed — decisions were reset. Review items and submit again.',
        );
        return;
      }
      if (e?.status === 409 && e?.detail?.code === 'final_review_submit_in_flight') {
        setFinalReviewError(
          e.detail?.message
            || 'Your previous submission is still processing. Wait for it to finish before submitting again.',
        );
        return;
      }
      const classified = classifyKbError(e, kbStatus);
      const message = e?.message
        || classified?.message
        || 'Failed to submit review';
      const missingKeys = [
        ...parseMissingReviewDecisionKeys(e),
        ...parseMissingReviewDecisionKeys(message),
      ].filter((k, i, arr) => arr.indexOf(k) === i);
      if (missingKeys.length > 0) {
        await loadFinalReview(kbRunId, { refresh: true });
        setFinalReviewGroups((prev) => mergeMissingReviewItems(prev, missingKeys));
        setFinalReviewError(
          `${missingKeys.length} items still need Approve / Reject (check Role meanings). Use Approve all, then submit again.`,
        );
        return;
      }
      setFinalReviewError(message);
    } finally {
      setFinalReviewPublishing(false);
    }
  };

  const handleKbResume = async (runIdOverride = null) => {
    const runId = runIdOverride || kbRunId;
    if (!runId || kbResuming) return;
    if (kbCancelling || isCancellingState(kbStatus)) {
      showToast('GENERIC_ERROR', 'Cannot resume while the run is cancelling');
      return;
    }
    // Creator-only (doc: not admin-by-default)
    if (!isKbRunOwner(kbStatus, user) && !runIdOverride) {
      showToast('GENERIC_ERROR', 'Only the person who started this run can resume it.');
      return;
    }
    if (
      !runIdOverride
      && !shouldOfferKbResume(kbStatus, {
        allowStuckQueuedFallback: true,
        queuedSince,
        stuckMs: QUEUED_STUCK_MS,
      })
    ) {
      showToast(
        'GENERIC_ERROR',
        isCancelledState(kbStatus)
          ? 'This cancelled run is not resumable. Start a new run.'
          : 'Resume is only when the run is waiting for a worker (queued recovery)',
      );
      return;
    }
    setKbResuming(true);
    try {
      const result = await resumeKbRun(runId, { next_endpoint: kbStatus?.next_endpoint });
      setMavenRestriction(null);
      // Clear cancel/error banner — failure wiped after cancel-resume
      const mapped = mapRunStatusToUi({
        ...kbStatus,
        ...result,
        run_id: result?.run_id || runId,
        workflow_state: result?.workflow_state || result?.state || kbStatus?.workflow_state,
        failure: null,
        failure_json: null,
        status_message: result?.message || result?.status_message || 'Run resumed…',
        is_terminal: false,
        next_action: result?.next_action ?? null,
        next_endpoint: result?.next_endpoint ?? null,
      });
      setKbRunId(runId);
      setKbCancelling(false);
      setKbStatus(mapped);
      setQueuedSince(
        isQueuedState(mapped.workflow_state) || isDispatchAccepted(mapped) || isDispatchAccepted(result)
          ? resolveKbQueuedAnchorMs(mapped)
          : null,
      );
      if (connection?.id) {
        setActiveKbRun(connection.id, buildActiveRunPatch(mapped, {
          run_id: runId,
          connection_id: connection.id,
          active: true,
        }));
      }

      // Resume into HITL / final review — no worker; open next screen
      if (kbStatusRequiresFinalReviewUi(mapped)) {
        await enterFinalReviewFlow(runId, mapped);
        return;
      }
      if (kbStatusRequiresHitlUi(mapped)) {
        await fetchPendingForGate(
          runId,
          mapped.current_gate || gateForWorkflowState(mapped.workflow_state),
        );
        setKbActionModalOpen(true);
        return;
      }

      watchKbRun(runId, connection?.id);
      if (result?.message) {
        showToast('GENERIC_SUCCESS', result.message);
      }
    } catch (e) {
      const maven = parseMavenRestriction(e);
      if (maven) {
        setMavenRestriction(maven);
        showToast('GENERIC_ERROR', maven.message);
        return;
      }
      const classified = classifyKbError(e, kbStatus);
      if (classified?.kind === 'cancel_in_progress') {
        setKbCancelling(true);
        showToast('GENERIC_ERROR', classified.message);
      } else if (classified?.kind === 'not_resumable') {
        showToast('GENERIC_ERROR', classified.message);
        // Leave cancelled panel showing Start new run (non-resumable)
        setKbStatus((prev) => ({
          ...prev,
          next_action: null,
          message: classified.message,
        }));
      } else if (classified?.kind === 'active_run_conflict' && classified.run_id) {
        showToast('GENERIC_ERROR', classified.message);
        setKbStatus((prev) => ({
          ...prev,
          message: classified.message,
          conflict_run_id: classified.run_id,
        }));
      } else {
        showToast('GENERIC_ERROR', classified?.message || e?.message || 'Resume failed');
        setKbStatus((prev) => ({
          ...prev,
          message: classified?.message || e?.message || 'Resume failed',
        }));
        if (e?.status === 409) {
          try {
            const fresh = mapRunStatusToUi(await getKbRunStatus(runId));
            setKbStatus(fresh);
          } catch { /* ignore */ }
        }
      }
    } finally {
      setKbResuming(false);
    }
  };

  const handleKbCheckpointRetry = async () => {
    const runId = kbRunId || kbStatus?.run_id;
    if (!runId || kbRetrying) return;
    if (!isKbRunOwner(kbStatus, user)) {
      showToast('GENERIC_ERROR', 'Only the user who started this run can retry it');
      return;
    }
    if (!shouldOfferKbRetry(kbStatus)) {
      showToast('GENERIC_ERROR', 'Retry is not available for this failure');
      return;
    }
    setKbRetrying(true);
    try {
      const result = await retryKbRun(runId, { next_endpoint: kbStatus?.next_endpoint });
      setMavenRestriction(null);
      const mapped = mapRunStatusToUi({
        ...kbStatus,
        ...result,
        run_id: result?.run_id || runId,
        workflow_state: result.workflow_state || result.state || kbStatus?.workflow_state,
        failure: result.failure === undefined ? null : result.failure,
        retry_attempt: result.retry_attempt,
        max_retry_attempts: result.max_retry_attempts,
        failed_state: result.failed_state ?? kbStatus?.failure?.failed_state,
        status_message: result.message
          || (result.retry_attempt != null && result.max_retry_attempts != null
            ? `Retry attempt ${result.retry_attempt} of ${result.max_retry_attempts}`
            : 'Retry started…'),
      });
      setKbRunId(runId);
      setKbStatus(mapped);
      setQueuedSince(resolveKbQueuedAnchorMs(mapped));
      if (connection?.id) {
        setActiveKbRun(connection.id, buildActiveRunPatch(mapped, {
          run_id: runId,
          connection_id: connection.id,
          active: true,
        }));
      }
      watchKbRun(runId, connection?.id);
      if (result.retry_attempt != null && result.max_retry_attempts != null) {
        showToast('GENERIC_SUCCESS', `Retry attempt ${result.retry_attempt} of ${result.max_retry_attempts}`);
      }
    } catch (e) {
      const maven = parseMavenRestriction(e);
      if (maven) {
        setMavenRestriction(maven);
        showToast('GENERIC_ERROR', maven.message);
        return;
      }
      const classified = classifyKbError(e, kbStatus);
      showToast('GENERIC_ERROR', classified?.message || e?.message || 'Retry failed');
      if (e?.status === 409) {
        try {
          const fresh = mapRunStatusToUi(await getKbRunStatus(runId));
          setKbStatus(fresh);
        } catch { /* ignore */ }
      }
    } finally {
      setKbRetrying(false);
    }
  };

  const reopenExistingRun = async (runId, connectionId) => {
    const status = mergeKbStatusPreserveMode(
      getActiveKbRun(connectionId),
      mapRunStatusToUi(await getKbRunStatus(runId)),
      connectionId,
    );
    setKbRunId(runId);
    setKbStatus(status);
    setActiveKbRun(connectionId, buildActiveRunPatch(status, {
      run_id: runId,
      connection_id: connectionId,
      active: isRunWatchActive(status),
    }));
    if (kbStatusRequiresFinalReviewUi(status)) {
      setFinalReviewGroups({});
      await enterFinalReviewFlow(runId, status);
      return;
    }
    if (kbStatusRequiresHitlUi(status)) {
      await fetchPendingForGate(
        runId,
        status.current_gate || gateForWorkflowState(status.workflow_state),
      );
      setKbActionModalOpen(true);
      return;
    }
    if (isQueuedState(status.workflow_state)) {
      setQueuedSince(resolveKbQueuedAnchorMs(status));
    }
    if (isRunWatchActive(status)) {
      watchKbRun(runId, connectionId);
    }
  };

  const handleKbVectorRetry = async () => {
    const runId = kbRunId || kbStatus?.run_id;
    if (!runId || kbVectorRetrying) return;
    if (!shouldOfferKbVectorRetry(kbStatus)) {
      showToast('GENERIC_ERROR', 'Search indexing retry is not available for this run');
      return;
    }
    if (kbCancelling || isCancellingState(kbStatus) || isCancelledState(kbStatus)) {
      showToast('GENERIC_ERROR', 'Cannot retry indexing while the run is cancelling');
      return;
    }
    if (!isKbRunOwner(kbStatus, user)) {
      showToast('GENERIC_ERROR', 'Only the user who started this run can retry search indexing');
      return;
    }
    setKbVectorRetrying(true);
    try {
      const result = await retryKbVectorIndex(runId, { next_endpoint: kbStatus?.next_endpoint });
      const mapped = result.mapped || mapRunStatusToUi({
        ...kbStatus,
        ...result,
        workflow_state: WORKFLOW_STATES.COMPLETED,
        is_terminal: false,
        publication_complete: true,
        post_publish_complete: false,
        has_warnings: false,
        vector_indexing: result.vector_indexing,
        status_message: result.message || kbStatus?.status_message,
      });
      setKbStatus(mapped);


      if (connection?.id) {
        setActiveKbRun(connection.id, buildActiveRunPatch(mapped, {
          run_id: runId,
          connection_id: connection.id,
          workflow_state: WORKFLOW_STATES.COMPLETED,
          active: true,
        }));
      }
      watchKbRun(runId, connection?.id);
      showToast('GENERIC_SUCCESS', result.message || 'Search indexing retry started');
    } catch (e) {
      showToast('GENERIC_ERROR', e?.message || 'Failed to retry search indexing');
    } finally {
      setKbVectorRetrying(false);
    }
  };

  const handleKbRetry = async (opts = {}) => {
    // Ignore React click events passed via onClick={handleKbRetry}
    const options = opts && typeof opts === 'object' && typeof opts.preventDefault !== 'function'
      ? opts
      : {};
    const { priorityConfirmed = false, priority: priorityOverride } = options;
    if (!connection?.id || kbStarting) return;

    // Prefer resume / watch existing active run — do not create duplicates
    const existing = getActiveKbRun(connection.id);
    if (existing?.run_id) {
      try {
        const status = mapRunStatusToUi(await getKbRunStatus(existing.run_id));
        // Relational active OR completed-but-vector-pending
        if (isActiveRunState(status.workflow_state) || isRunWatchActive(status)) {
          setKbStartConfirmOpen(false);
          setKbRunId(existing.run_id);
          setKbStatus(status);
          if (kbStatusRequiresFinalReviewUi(status)) {
            await enterFinalReviewFlow(existing.run_id, status, { openModal: false });
            return;
          }
          if (kbStatusRequiresHitlUi(status)) {
            await fetchPendingForGate(
              existing.run_id,
              status.current_gate || gateForWorkflowState(status.workflow_state),
            );
            return;
          }
          if (isQueuedState(status.workflow_state)) {
            await handleKbResume(existing.run_id);
            return;
          }
          if (isVectorUnhealthyStatus(status.vector_indexing?.status)) {
            setKbRunId(existing.run_id);
            setKbStatus(status);
            return;
          }
          watchKbRun(existing.run_id, connection.id);
          return;
        }
        if (status.workflow_state === WORKFLOW_STATES.EXPIRED) {
          clearActiveKbRun(connection.id, WORKFLOW_STATES.EXPIRED);
        }
      } catch (_) {
        clearActiveKbRun(connection.id);
      }
    }

    // New run: Stage 0 runs inside create (Build owns live preflight)
    // Priority modal first when not confirmed yet
    if (!priorityConfirmed) {
      setKbCreatePriority((p) => normalizeKbPriority(p));
      setKbStartConfirmOpen(true);
      return;
    }

    const priority = normalizeKbPriority(
      priorityOverride != null ? priorityOverride : kbCreatePriority,
    );
    setKbCreatePriority(priority);
    setKbStartConfirmOpen(false);
    setGateQuestions([]);
    setGateError(null);
    setFinalReviewGroups({});
    setFinalReviewError(null);
    stopKbWatch();
    examplesCacheRefreshedForRunRef.current = null;
    setKbStarting(true);
    // Pre-run phase — no run_id / SSE until create succeeds
    setKbStatus((prev) => ({
      ...(prev || {}),
      status: 'idle',
      setup_phase: KB_SETUP_PHASES.PREFLIGHT,
      message: 'Verifying connection…',
      label: 'Verifying connection',
      is_ready: false,
      knowledge_published: false,
    }));

    try {
      const { run } = await createKbRunAfterPreflight(connection.id, {
        priority,
        force_full_rebuild: true,
        connectionType: connection.type,
        onSetupStatus: ({ phase, message }) => {
          setKbStatus((prev) => ({
            ...(prev || {}),
            status: 'idle',
            setup_phase: phase,
            message: message || prev?.message,
            label: phase === KB_SETUP_PHASES.PREFLIGHT
              ? 'Verifying connection'
              : phase === KB_SETUP_PHASES.QUEUEING
                ? 'Creating run'
                : (prev?.label || 'Setup'),
            is_ready: false,
            knowledge_published: false,
          }));
        },
      });
      const runId = run?.run_id;
      if (!runId) throw new Error('No run_id returned from POST /kb/runs');

      // Store run_id immediately — every mode is durable + queued
      setKbRunId(runId);
      setQueuedSince(resolveKbQueuedAnchorMs(run));
      setActiveKbRun(connection.id, buildActiveRunPatch(run, {
        workflow_state: run?.workflow_state || WORKFLOW_STATES.CREATED,
        active: true,
        connection_id: connection.id,
        priority: run?.priority ?? priority,
      }));

      const dispatchFailed = isDispatchFailed(run);
      setKbStatus(mapRunStatusToUi({
        ...run,
        mode: normalizeKbRunMode(run.mode),
        priority: run?.priority ?? priority,
        status_message: run.status_message
          || resolveWorkflowActivityLabel(run.workflow_state, run.mode, null)
          || (dispatchFailed
            ? 'Run created — queue dispatch failed. Use Resume when the worker is available.'
            : (isDispatchAccepted(run)
              ? 'Pipeline queued on kb_build…'
              : 'Pipeline dispatched…')),
      }));

      if (dispatchFailed) {
        showToast(
          'GENERIC_ERROR',
          'Run was created but queue dispatch failed. Resume when the worker recovers — do not create another run.',
        );
        return;
      }

      if (kbStatusRequiresFinalReviewUi(mapRunStatusToUi(run))) {
        setFinalReviewGroups({});
        await enterFinalReviewFlow(runId, mapRunStatusToUi(run), { openModal: false });
        return;
      }
      if (isClarificationState(run.workflow_state)) {
        await fetchPendingForGate(
          runId,
          run.current_gate || gateForWorkflowState(run.workflow_state),
        );
        return;
      }
      watchKbRun(runId, connection.id);
    } catch (e) {
      if (e?.preflightBlocked) {
        const msg = e.message
          || e.blocking_reason
          || 'Connection verification failed.';
        setKbStatus((prev) => ({
          ...(prev || {}),
          status: 'idle',
          setup_phase: KB_SETUP_PHASES.BLOCKED,
          is_ready: false,
          knowledge_published: false,
          message: msg,
          label: e.title || 'Verification required',
          blocking_reason: e.blocking_reason || prev?.blocking_reason,
        }));
        showToast('GENERIC_ERROR', msg);
        return;
      }
      const preflightConflict = parsePreflightRequiredConflict(e);
      if (preflightConflict) {
        setKbStatus((prev) => ({
          ...(prev || {}),
          status: 'idle',
          setup_phase: KB_SETUP_PHASES.BLOCKED,
          is_ready: false,
          knowledge_published: false,
          message: preflightConflict.message
            || 'Run connection preflight before creating a knowledge-base run.',
          label: 'Verification required',
        }));
        showToast(
          'GENERIC_ERROR',
          preflightConflict.message
            || 'Verify this connection before starting knowledge setup.',
        );
        return;
      }
      const conflict = parseActiveRunConflict(e);
      if (conflict?.run_id) {
        showToast('GENERIC_SUCCESS', conflict.message || 'Reopening existing active pipeline run');
        try {
          await reopenExistingRun(conflict.run_id, connection.id);
          return;
        } catch (reopenErr) {
          const classified = classifyKbError(reopenErr);
          setKbStatus((prev) => ({
            ...prev,
            status: 'failed',
            workflow_state: WORKFLOW_STATES.FAILED,
            message: classified?.message || reopenErr?.message || 'Failed to reopen active run',
            label: classified?.title || 'Failed to reopen active run',
          }));
          return;
        }
      }
      const classified = classifyKbError(e);
      const maven = parseMavenRestriction(e) || (classified?.kind === 'maven_off_hours' ? classified : null);
      if (maven) {
        setMavenRestriction({
          title: maven.title,
          message: maven.message,
          error_code: maven.error_code,
        });
        setKbStatus((prev) => ({
          ...prev,
          status: 'idle',
          message: maven.message,
          label: maven.title,
        }));
        showToast('GENERIC_ERROR', maven.message);
        return;
      }
      if (isMetadataMissingError(classified)) {
        setKbStatus((prev) => ({
          ...prev,
          status: 'metadata_missing',
          workflow_state: WORKFLOW_STATES.FAILED,
          message: classified.message,
          label: classified.title,
          failure: e?.detail && typeof e.detail === 'object' ? e.detail : null,
        }));
        showToast('GENERIC_ERROR', classified.message);
        return;
      }
      setKbStatus((prev) => ({
        ...prev,
        status: 'failed',
        workflow_state: WORKFLOW_STATES.FAILED,
        message: classified?.message || e?.message || 'Failed to start pipeline',
        label: classified?.title || 'Failed to start',
      }));
      showToast('GENERIC_ERROR', classified?.message || e?.message || 'Failed to start pipeline');
    } finally {
      setKbStarting(false);
    }
  };

  const handleKbPriorityUpdate = async (nextPriority) => {
    const runId = kbRunId || kbStatus?.run_id;
    if (!runId || kbPriorityUpdating) return;
    if (!canUpdateKbRunPriority(kbStatus, user, { isAdmin: isAdminUser })) {
      showToast('GENERIC_ERROR', 'Only the run creator or an admin can change priority');
      return;
    }
    const priority = normalizeKbPriority(nextPriority);
    if (priority === normalizeKbPriority(kbStatus?.priority)) return;

    setKbPriorityUpdating(true);
    try {
      const result = await updateKbRunPriority(runId, priority);
      const mapped = mapRunStatusToUi(result);
      setKbStatus((prev) => mergeKbStatusPreserveMode(prev, mapped, connection?.id));
      if (connection?.id) {
        setActiveKbRun(connection.id, buildActiveRunPatch(mapped, {
          run_id: runId,
          connection_id: connection.id,
        }));
      }
      showToast('GENERIC_SUCCESS', `Priority updated to ${normalizeKbPriority(mapped.priority)}`);
    } catch (e) {
      const classified = classifyKbError(e);
      if (classified?.kind === 'priority_locked' || e?.status === 409) {
        showToast('GENERIC_ERROR', 'Cannot change priority while the run is executing');
        try {
          const status = mapRunStatusToUi(await getKbRunStatus(runId));
          setKbStatus((prev) => mergeKbStatusPreserveMode(prev, status, connection?.id));
        } catch { /* keep current */ }
        return;
      }
      showToast('GENERIC_ERROR', classified?.message || e?.message || 'Failed to update priority');
    } finally {
      setKbPriorityUpdating(false);
    }
  };

  const handleKbCancel = () => {
    const runId = kbRunId || kbStatus?.run_id;
    if (!runId || kbCancelling || isCancellingState(kbStatus) || isCancelledState(kbStatus)) return;
    if (!canCancelKbRun(kbStatus, user, { isAdmin: isAdminUser })) {
      showToast('GENERIC_ERROR', 'Only the run creator or an admin can cancel this run');
      return;
    }
    setKbCancelConfirmOpen(true);
  };

  const handleKbCancelConfirm = async () => {
    const runId = kbRunId || kbStatus?.run_id;
    if (!runId || kbCancelling || isCancellingState(kbStatus) || isCancelledState(kbStatus)) {
      setKbCancelConfirmOpen(false);
      return;
    }
    setKbCancelConfirmOpen(false);

    // Lock actions immediately; keep SSE/REST open until cancelled
    setKbCancelling(true);
    setKbActionModalOpen(false);
    setKbStatus((prev) => mapRunStatusToUi({
      ...prev,
      run_id: runId,
      workflow_state: WORKFLOW_STATES.CANCEL_REQUESTED,
      next_action: NEXT_ACTIONS.CANCELLING,
      status_message: 'Cancellation requested.',
      progress_percent: prev?.progress_percent ?? prev?.percent ?? 90,
      is_terminal: false,
    }));

    try {
      const result = await cancelKbRun(runId);
      const nextState = result?.workflow_state || WORKFLOW_STATES.CANCEL_REQUESTED;
      const mapped = mapRunStatusToUi({
        ...kbStatus,
        ...result,
        run_id: runId,
        workflow_state: nextState,
        // Cancel body often omits next_action; drop stale optimistic "cancelling"
        next_action: result?.next_action
          ?? (nextState === WORKFLOW_STATES.CANCELLED ? null : NEXT_ACTIONS.CANCELLING),
        next_endpoint: result?.next_endpoint ?? null,
        resume_available: result?.resume_available ?? null,
        cancel_available: result?.cancel_available ?? false,
        status_message: result?.message
          || WORKFLOW_STATE_LABELS[nextState]
          || 'Cancellation requested.',
        progress_percent: result?.progress_percent
          ?? kbStatus?.progress_percent
          ?? (nextState === WORKFLOW_STATES.CANCELLED ? 100 : 90),
        is_terminal: nextState === WORKFLOW_STATES.CANCELLED || Boolean(result?.is_terminal),
      });
      setKbStatus(mapped);

      if (isCancelledState(mapped) || mapped.workflow_state === WORKFLOW_STATES.CANCELLED) {
        setKbCancelling(false);
        if (connection?.id) clearActiveKbRun(connection.id, WORKFLOW_STATES.CANCELLED);
        stopKbWatch();
        // Authoritative status so Resume / next_action match backend
        try {
          const fresh = mapRunStatusToUi(await getKbRunStatus(runId));
          setKbStatus(fresh);
          setKbRunId(runId);
        } catch { /* keep mapped cancel state */ }
        return;
      }

      // Stay on the run screen and wait for SSE/status → cancelled
      if (!kbWatchStopRef.current) {
        watchKbRun(runId, connection?.id);
      }
    } catch (e) {
      if (e?.status === 409) {
        // Already terminal — refresh status and hide cancel
        try {
          const status = mapRunStatusToUi(await getKbRunStatus(runId));
          setKbStatus(status);
          setKbCancelling(false);
          if (status.is_terminal && connection?.id) {
            clearActiveKbRun(connection.id, status.workflow_state);
          }
          if (isRunWatchActive(status)) watchKbRun(runId, connection?.id);
          else stopKbWatch();
        } catch (_) {
          setKbCancelling(false);
        }
        return;
      }
      if (e?.status === 403) {
        setKbCancelling(false);
        const classified = classifyKbError(e);
        showToast('GENERIC_ERROR', classified?.message || 'You cannot cancel this run');
        return;
      }
      if (e?.status === 404) {
        setKbCancelling(false);
        setKbStatus({
          status: 'idle',
          is_ready: false,
          percent: 0,
          label: 'Knowledge base not built',
          message: 'Run not found. Start a new pipeline run.',
        });
        setKbRunId(null);
        if (connection?.id) clearActiveKbRun(connection.id);
        stopKbWatch();
        return;
      }
      setKbCancelling(false);
      const classified = classifyKbError(e);
      showToast('GENERIC_ERROR', classified?.message || e?.message || 'Failed to cancel run');
    }
  };

  const patchMsg = (id, patchOrFn) =>
    setMessages(prev => prev.map(m =>
      m.id === id ? { ...m, ...(typeof patchOrFn === 'function' ? patchOrFn(m) : patchOrFn) } : m
    ));

  // Lift the most recent SQL message's data up to the right panel
  useEffect(() => {
    const sqlMsgs = messages.filter(m => m.type === 'sql');
    const last    = sqlMsgs[sqlMsgs.length - 1];
    onInsightsChange?.(last?.previewData ?? null, last?.runResult ?? null, connection?.id, null, last?.question ?? null, last?.thoughtText ?? null);
  }, [messages, connection?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  // Retrain: pre-fill input from TrainingPage
  useEffect(() => {
    if (retrainQuestion) {
      setInputText(retrainQuestion);
      setActiveTab('playground');
      onRetrainConsumed?.();
    }
  }, [retrainQuestion]); // eslint-disable-line react-hooks/exhaustive-deps

  const removeMsg = (id) =>
    setMessages(prev => prev.filter(m => m.id !== id));

  const clearTrainingFocusSticky = useCallback(() => {
    initialFocusAppliedRef.current = true;
    try {
      sessionStorage.removeItem(TRAINING_FOCUS_CONNECTION_KEY);
    } catch { /* ignore */ }
  }, []);

  const handleConnectionSelect = (conn) => {
    if (conn == null) return;
    const nextId = conn.id ?? conn.connection_id;
    const prevId = connection?.id ?? connection?.connection_id;
    if (prevId != null && nextId != null && String(nextId) === String(prevId)) {
      // Same connection — still re-bootstrap status (run id / focus may have changed)
      setStatusEpoch((n) => n + 1);
      return;
    }
    localStorage.setItem(LS_KEY, String(nextId));

    // Leaving the focused/onboarding connection — never snap back to Maven (etc.)
    if (
      initialConnectionId != null
      && nextId != null
      && String(nextId) !== String(initialConnectionId)
    ) {
      clearTrainingFocusSticky();
    }

    setUserCleared(false);
    // Merge last_kb_run_id from /login|/me connections when playground list omits it
    let enriched = { ...conn, id: nextId };
    if (!enriched?.last_kb_run_id) {
      try {
        const fromMe = (user?.connections || []).find((c) => String(c.id) === String(nextId));
        if (fromMe?.last_kb_run_id) {
          enriched = { ...enriched, last_kb_run_id: fromMe.last_kb_run_id };
        }
      } catch { /* ignore */ }
    }
    stopKbWatch();
    setKbRunId(null);
    setKbStatus(null);
    setGateQuestions([]);
    setFinalReviewGroups({});
    setKbActionModalOpen(false);
    setConnection(enriched);
    setDocumentIngest(isDocumentConnection(enriched)
      ? {
        status: enriched.ingest_status,
        percent: enriched.ingest_percent,
        step: enriched.ingest_step,
        error: enriched.error,
        chunk_count: enriched.chunk_count,
        filename: enriched.connectionName,
      }
      : null);
    setSelectedTables(new Set());
    setMessages([]);
    setSessionId(null);
    setInputText('');
    setMavenRestriction(null);
    setKbCreatePriority(KB_PRIORITY_DEFAULT);
    setStatusEpoch((n) => n + 1);
  };

  useEffect(() => {
    if (!isDocumentConnection(connection) || !connection?.id) {
      return undefined;
    }
    const liveStatus = documentIngest?.status ?? connection.ingest_status;
    const done = isDocumentIngestComplete({ ...connection, ingest_status: liveStatus })
      && !isDocumentIngestActive({ ingest_status: liveStatus });
    if (done && Array.isArray(documentIngest?.files)) {
      return undefined;
    }
    let cancelled = false;
    const tick = async () => {
      try {
        const status = await getDocumentIngestStatus(connection.id);
        if (!cancelled) {
          setDocumentIngest(status);
          if (status.status === 'completed' || status.status === 'failed') {
            setConnection((prev) => (prev ? {
              ...prev,
              ingest_status: status.status,
              ingest_percent: status.percent,
              ingest_step: status.step,
              error: status.error,
              chunk_count: status.chunk_count,
              isConnected: status.status === 'completed' ? 1 : prev.isConnected,
            } : prev));
          }
        }
      } catch {
        // keep last known
      }
    };
    tick();
    if (done) {
      return () => { cancelled = true; };
    }
    const timer = setInterval(tick, 1500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [connection?.id, connection?.type, documentIngest?.status, documentIngest?.files, connection?.ingest_status]);

  // New navigation from Connections/Onboarding may re-focus a connection once
  useEffect(() => {
    if (kbBootstrapAt != null && kbBootstrapAt !== lastKbBootstrapAtRef.current) {
      lastKbBootstrapAtRef.current = kbBootstrapAt;
      initialFocusAppliedRef.current = false;
      setUserCleared(false);
    }
  }, [kbBootstrapAt]);

  // Onboarding → Training: select the connection that started the pipeline
  // Apply at most once per focus/bootstrap — do not override a later manual switch.
  useEffect(() => {
    if (!initialConnectionId || userCleared) return;
    if (initialFocusAppliedRef.current) return;
    let cancelled = false;
    (async () => {
      try {
        if (initialRunId) {
          setActiveKbRun(initialConnectionId, {
            run_id: String(initialRunId),
            connection_id: Number(initialConnectionId) || initialConnectionId,
            active: true,
          });
        }
        const data = await authenticatedFetchJson(getApiUrl('admin/query-playground/connections'));
        const items = Array.isArray(data) ? data : data?.items ?? [];
        const match = items.find((c) => String(c.id) === String(initialConnectionId));
        if (cancelled || !match) return;
        initialFocusAppliedRef.current = true;
        const enriched = initialRunId
          ? { ...match, last_kb_run_id: match.last_kb_run_id || String(initialRunId) }
          : match;
        if (String(match.id) !== String(connection?.id)) {
          handleConnectionSelect(enriched);
        } else {
          // Same connection already selected (e.g. from playground_last_connection_id).
          // Force status effect to re-run so Training attaches /status + SSE.
          if (initialRunId) {
            setConnection((prev) => (prev ? { ...prev, last_kb_run_id: prev.last_kb_run_id || String(initialRunId) } : enriched));
          }
          setStatusEpoch((n) => n + 1);
        }
      } catch {
        // ConnectionDropdown preferredConnectionId also handles first mount
        initialFocusAppliedRef.current = true;
        if (initialRunId) {
          setActiveKbRun(initialConnectionId, {
            run_id: String(initialRunId),
            connection_id: Number(initialConnectionId) || initialConnectionId,
            active: true,
          });
          setStatusEpoch((n) => n + 1);
        }
      }
    })();
    return () => { cancelled = true; };
  }, [initialConnectionId, initialRunId, kbBootstrapAt, userCleared]); // eslint-disable-line react-hooks/exhaustive-deps

  // ── Submit ─────────────────────────────────────────────────────────────────

  const handleSubmit = async () => {
    const text = inputText.trim();
    if (!connection || !text || submitting) return;
    if (mavenRestriction) {
      showToast('GENERIC_ERROR', mavenRestriction.message);
      return;
    }

    if (isDocumentConnection(connection)) {
      const ingestStatus = documentIngest?.status ?? connection.ingest_status;
      if (!isDocumentIngestComplete({ ...connection, ingest_status: ingestStatus })) {
        showToast('GENERIC_ERROR', isDocumentIngestFailed({ ingest_status: ingestStatus })
          ? 'Document ingest failed. Retry ingest first.'
          : 'Wait until document ingest completes before asking.');
        return;
      }
      setSubmitting(true);
      setInputText('');
      setMessages((prev) => [...prev, { id: nextId(), type: 'user', text }]);
      const loadId = nextId();
      setMessages((prev) => [...prev, { id: loadId, type: 'loading', stage: 'answering' }]);
      try {
        const out = await answerDocumentConnection(connection.id, {
          query: text,
          top_k: 5,
          mode: 'bm25',
        });
        removeMsg(loadId);
        const rawBody = pickDocumentAnswerText(out, { abstained: out?.abstained === true });
        const displayBody = stripDocumentAnswerSources(rawBody);
        setMessages((prev) => [...prev, {
          id: nextId(),
          type: 'document_answer',
          answer: displayBody,
          rawBody,
          citations: out?.citations || [],
          table_cell_citations: out?.table_cell_citations || [],
          abstained: out?.abstained === true,
          generator: out?.generator || null,
          effective_mode: out?.effective_mode || null,
        }]);
      } catch (e) {
        removeMsg(loadId);
        showToast('GENERIC_ERROR', e.message || 'Failed to answer from document');
      } finally {
        setSubmitting(false);
      }
      return;
    }

    // Pending planner interrupt: main chat answers it instead of starting a new query.
    // Fixes "approved" wiping / skipping the plan when typed in the chat box.
    const pendingInterrupt = [...messages].reverse().find(
      (m) => m.type === 'interrupt' && !m.resolved,
    );
    if (pendingInterrupt) {
      const payloadType = pendingInterrupt.payload?.type || pendingInterrupt.interruptType;
      const isPlan =
        payloadType === 'plan_preview' || payloadType === 'plan_approval';
      if (isPlan && /^(approved|approve|yes)$/i.test(text)) {
        setInputText('');
        await handleResume(pendingInterrupt.id, { approved: true });
        return;
      }
      if (isPlan) {
        setInputText('');
        await handleResume(pendingInterrupt.id, { correction: text });
        return;
      }
      setInputText('');
      await handleResume(pendingInterrupt.id, text);
      return;
    }

    setSubmitting(true);
    setInputText('');

    setMessages(prev => [...prev, { id: nextId(), type: 'user', text }]);

    const classifyId = nextId();
    setMessages(prev => [...prev, { id: classifyId, type: 'loading', stage: 'classifying' }]);

    try {
      const intentData = await authenticatedFetchJson(
        getApiUrl(`admin/query-playground/connections/${connection.id}/intent`),
        { method: 'POST', body: JSON.stringify({ message: text }) }
      );
      removeMsg(classifyId);

      if (intentData.intent === 'KB_CHAT') {
        await handleKbFlow(text);
      } else if (intentData.intent === 'SQL') {
        await handleSqlFlow(text);
      } else {
        // UNSURE — let the user disambiguate
        setMessages(prev => [...prev, { id: nextId(), type: 'unsure', text, resolved: false, choice: null }]);
      }
    } catch (e) {
      removeMsg(classifyId);
      const maven = parseMavenRestriction(e);
      if (maven) {
        setMavenRestriction(maven);
        showToast('GENERIC_ERROR', maven.message);
      } else {
        showToast('GENERIC_ERROR', e.message || 'Failed to classify message');
      }
    } finally {
      setSubmitting(false);
    }
  };

  // ── Unsure-intent disambiguation ───────────────────────────────────────────

  const handleUnsureChoice = async (msgId, text, choice) => {
    if (submitting) return;
    patchMsg(msgId, { resolved: true, choice });
    setSubmitting(true);
    try {
      if (choice === 'KB_CHAT') {
        await handleKbFlow(text);
      } else {
        await handleSqlFlow(text);
      }
    } finally {
      setSubmitting(false);
    }
  };

  // ── SQL flow (streaming SSE) ───────────────────────────────────────────────

  const handleSqlFlow = async (text, resumeAnswer = null) => {
    const genId = nextId();
    setMessages(prev => [...prev, {
      id: genId, type: 'streaming', phaseGroups: [],
    }]);

    const currentReasoningNode = { current: null };
    let localGroups = [];
    let finalPayload = null;
    let sessionNew = null;
    let interrupt = null;
    pendingPlannerClarificationRef.current = null;

    const flush = () => patchMsg(genId, { phaseGroups: [...localGroups] });

    const url = getApiUrl(`admin/query-playground/connections/${connection.id}/query-preview`);
    const body = { message: text, session_id: sessionId };
    if (selectedTables.size > 0) body.selected_tables = Array.from(selectedTables);
    // Resuming a paused graph: re-call the same endpoint with the planner's resume answer.
    if (resumeAnswer != null) body.resume_answer = resumeAnswer;

    await streamNlSql(url, body, {
      onReasoningStart: (node, _step, packet) => {
        currentReasoningNode.current = node ?? null;
        const phaseKey = packet?.phase ?? (node ? NODE_TO_PHASE[node] : null);
        if (!phaseKey || !node) return;
        const syntheticId = `thinking_${node}`;
        localGroups = ensureGroup(localGroups, phaseKey);
        localGroups = updateGroup(localGroups, phaseKey, g => {
          if (g.steps.find(s => s.stepId === syntheticId)) return g;
          return { ...g, steps: [...g.steps, { stepId: syntheticId, title: '', status: 'running', thoughtText: '', isOpen: false }] };
        });
        flush();
      },

      onReasoningToken: (node, _step, content) => {
        // This is the admin/training diagnostic surface, so reasoning detail is
        // kept here (it is not the user-facing chat timeline). The text is still
        // bounded so a long reasoning dump cannot blow up the panel.
        const effectiveNode = node ?? currentReasoningNode.current;
        if (!effectiveNode || !content) return;
        const phaseKey = NODE_TO_PHASE[effectiveNode];
        if (!phaseKey) return;
        const syntheticId = `thinking_${effectiveNode}`;
        localGroups = updateGroup(localGroups, phaseKey, g => ({
          ...g,
          steps: g.steps.map(s =>
            s.stepId === syntheticId
              ? { ...s, thoughtText: sanitizeActivityText((s.thoughtText || '') + content, { max: 4000 }), isOpen: true }
              : s
          ),
        }));
        flush();
      },

      onNodeComplete: (node, packet) => {
        const phaseKey = packet?.phase;
        const syntheticId = `thinking_${node}`;
        if (phaseKey && packet?.title) {
          localGroups = ensureGroup(localGroups, phaseKey);
          localGroups = updateGroup(localGroups, phaseKey, g => {
            const stepTitle = packet.summary || packet.title;
            const existing = g.steps.find(s => s.stepId === syntheticId);
            if (existing) {
              return { ...g, subtitle: packet.title, steps: g.steps.map(s => s.stepId === syntheticId ? { ...s, title: stepTitle, status: 'done' } : s) };
            }
            return { ...g, subtitle: packet.title, steps: [...g.steps, { stepId: syntheticId, title: stepTitle, status: 'done', thoughtText: '', isOpen: false }] };
          });
        }
        localGroups = localGroups.map(g => ({
          ...g,
          steps: g.steps.map(s => s.stepId === syntheticId ? { ...s, status: 'done' } : s),
        }));
        if (packet?.has_clarifications || Array.isArray(packet?.clarification_questions)) {
          pendingPlannerClarificationRef.current = {
            type: 'plan_clarification',
            has_clarifications: true,
            clarification_questions: packet.clarification_questions,
            markdown: packet.markdown || packet.payload?.markdown || pendingPlannerClarificationRef.current?.markdown,
            ...(packet.payload || {}),
          };
        }
        flush();
      },

      onGroundingComplete: (packet) => {
        if (packet?.title) {
          localGroups = ensureGroup(localGroups, 'investigation');
          localGroups = updateGroup(localGroups, 'investigation', g => ({ ...g, subtitle: packet.title }));
          flush();
        }
      },

      onPlanReady: (steps, totalSteps) => {
        localGroups = ensureGroup(localGroups, 'context');
        localGroups = updateGroup(localGroups, 'context', g => ({
          ...g, subtitle: `${totalSteps ?? steps?.length ?? 0} steps planned`,
        }));
        flush();
      },

      onStepStart: (stepId, description) => {
        localGroups = ensureGroup(localGroups, 'investigation');
        localGroups = updateGroup(localGroups, 'investigation', g => {
          if (g.steps.find(s => s.stepId === stepId)) return g;
          return { ...g, steps: [...g.steps, { stepId, title: description || stepId, status: 'running', thoughtText: '', isOpen: false }] };
        });
        flush();
      },

      onStepComplete: (stepId, resultSummary) => {
        localGroups = localGroups.map(g => ({
          ...g,
          steps: g.steps.map(s => s.stepId === stepId ? { ...s, status: 'done', title: resultSummary || s.title } : s),
        }));
        flush();
      },

      onValidationDecision: (verdict, issues, packet) => {
        const phaseKey = packet?.phase ?? 'validation';
        const hasIssues = Array.isArray(issues) && issues.length > 0;
        localGroups = ensureGroup(localGroups, phaseKey);
        if (packet?.title) {
          localGroups = updateGroup(localGroups, phaseKey, g => ({ ...g, subtitle: packet.title }));
        }
        localGroups = updateGroup(localGroups, phaseKey, g => {
          if (!g.steps.length) return g;
          return { ...g, steps: g.steps.map((s, idx) => idx === g.steps.length - 1 ? { ...s, status: hasIssues ? 'warning' : 'done' } : s) };
        });
        flush();
      },

      onFinalAnswer: (payload, packet) => {
        finalPayload = payload;
        sessionNew = payload?.session_id ?? packet?.session_id ?? null;
      },

      onInterruptRequest: (interruptType, payload, packet) => {
        // Planner paused the graph. The stream ends here (no complete / final_answer);
        // we surface an InterruptForm and resume via the same endpoint.
        const raw = {
          ...(payload || {}),
          type: payload?.type || interruptType || 'clarification',
          question: payload?.question || packet?.question,
        };
        const merged = mergeClarificationPayload(raw, pendingPlannerClarificationRef.current);
        interrupt = {
          interruptType: interruptType || merged.type || 'clarification',
          payload: merged,
          sessionId: packet?.session_id ?? merged?.session_id ?? payload?.session_id ?? null,
        };
      },

      onClarification: (question, options, packet) => {
        if (interrupt) return;
        const raw = {
          type: 'clarification',
          question: question || packet?.question,
          options: options ?? packet?.options ?? [],
          source: packet?.source,
          session_id: packet?.session_id,
        };
        interrupt = {
          interruptType: 'clarification',
          payload: mergeClarificationPayload(raw),
          sessionId: packet?.session_id ?? null,
        };
      },

      onComplete: () => {},

      onError: (err) => {
        removeMsg(genId);
        const maven = parseMavenRestriction(err);
        if (maven) {
          setMavenRestriction(maven);
          showToast('GENERIC_ERROR', maven.message);
          return;
        }
        showToast('GENERIC_ERROR', err.message || 'Preview failed');
      },
    });

    removeMsg(genId);

    if (!interrupt && !finalPayload && pendingPlannerClarificationRef.current) {
      const merged = mergeClarificationPayload(pendingPlannerClarificationRef.current);
      interrupt = {
        interruptType: 'plan_clarification',
        payload: merged,
        sessionId: sessionNew ?? sessionId,
      };
    }

    if (interrupt) {
      // session_id is required to resume the paused graph; persist whatever the backend gave us.
      if (interrupt.sessionId != null) setSessionId(interrupt.sessionId);
      setMessages(prev => [...prev, {
        id:            nextId(),
        type:          'interrupt',
        interruptType: interrupt.interruptType,
        payload:       interrupt.payload,
        originalQuery: text,
        phaseGroups:   localGroups,
        resolved:      false,
      }]);
      return;
    }

    if (!finalPayload) return;

    const sqlQuery = finalPayload?.sql_query || '';
    if (sessionNew != null) setSessionId(sessionNew);

    // SQL preview path has no query result → no claim verification.
    // Narrative / conversational answers use authoritative final content.
    const isPlainAnswer = !sqlQuery && finalPayload?.response_type !== 'sql';
    const answerContent = isPlainAnswer
      ? (finalPayload?.content ?? finalPayload?.response ?? null)
      : null;
    const claimVerification = isPlainAnswer
      ? normalizeClaimVerification(finalPayload?.claim_verification)
      : null;

    if (answerContent) {
      setMessages(prev => [...prev, {
        id: nextId(),
        type: 'direct_answer',
        text: answerContent,
        claimVerification,
      }]);
    } else {
      setMessages(prev => [...prev, {
        id:         nextId(),
        type:       'sql',
        question:   text,
        sql_query:  sqlQuery,
        mongo_collection: finalPayload?.mongo_collection || null,
        phaseGroups: localGroups,
        editedSql:  sqlQuery,
        editingSql: false,
        running:    false,
        runResult:  null,
        previewData: { sql_query: sqlQuery },
      }]);
    }
  };

  // ── Resume a paused graph after an interrupt ───────────────────────────────

  const handleResume = async (msgId, resumeAnswer) => {
    if (submitting) return;
    const msg = messages.find(m => m.id === msgId);
    if (!msg || msg.resolved) return;

    patchMsg(msgId, { resolved: true });
    setMessages(prev => [...prev, { id: nextId(), type: 'user', text: summarizeResumeAnswer(resumeAnswer) }]);

    setSubmitting(true);
    try {
      await handleSqlFlow(msg.originalQuery, resumeAnswer);
    } finally {
      setSubmitting(false);
    }
  };

  // ── KB-Chat flow (streaming SSE) ──────────────────────────────────────────

  // Strip the LLM's leaked ```json action block from reply text
  const stripKbActionBlock = (text) =>
    text.replace(/\n\n```(?:json)?\n[\s\S]*?```\s*$/g, '').replace(/\n\n```[\s\S]*$/g, '').trim();

  const handleKbFlow = async (text) => {
    const chatId = nextId();
    setMessages(prev => [...prev, { id: chatId, type: 'streaming_kb', replyText: '' }]);
    try {
      const response = await authenticatedFetch(
        getApiUrl(`admin/query-playground/connections/${connection.id}/kb-chat`),
        { method: 'POST', body: JSON.stringify({ message: text, session_id: sessionId }) }
      );

      if (!response.ok) {
        let errMsg = `HTTP ${response.status}`;
        try { const b = await response.json(); errMsg = b.detail || b.message || errMsg; } catch {}
        throw new Error(errMsg);
      }

      const reader  = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer        = '';
      let localReply    = '';
      let completeEvent = null;

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop();

        let dirty = false;
        for (const line of lines) {
          if (!line.startsWith('data: ')) continue;
          const jsonStr = line.slice(6).trim();
          if (!jsonStr) continue;
          let event;
          try { event = JSON.parse(jsonStr); } catch { continue; }

          if (event.type === 'token' && event.content) {
            localReply += event.content;
            dirty = true;
            continue;
          }

          if (event.type === 'complete') {
            completeEvent = event;
          }
        }

        // Strip action JSON from live display so user never sees the raw blob
        if (dirty) patchMsg(chatId, { replyText: stripKbActionBlock(localReply) });
      }

      removeMsg(chatId);

      if (!completeEvent) throw new Error('Stream ended without a complete event');

      // Prefer server's clean reply; fall back to stripped token accumulation
      const finalReply = completeEvent.reply?.trim()
        || stripKbActionBlock(localReply);

      const action = completeEvent.result?.action ?? 'none';

      if (action === 'error') {
        showToast('GENERIC_ERROR', finalReply || 'KB chat returned an error');
        return;
      }

      setMessages(prev => [...prev, {
        id:              nextId(),
        type:            'kb',
        reply:           finalReply,
        action,
        selected_tables: completeEvent.selected_tables ?? null,
        hitl_created:    completeEvent.hitl_created ?? null,
      }]);

      if (action === 'select_tables' && Array.isArray(completeEvent.selected_tables)) {
        setSelectedTables(new Set(completeEvent.selected_tables));
      }

      if (completeEvent.session_id != null) setSessionId(completeEvent.session_id);

      if (completeEvent.noted_rule) {
        setNotedRules(prev => [...prev, completeEvent.noted_rule]);
      }
    } catch (e) {
      removeMsg(chatId);
      const maven = parseMavenRestriction(e);
      if (maven) {
        setMavenRestriction(maven);
        showToast('GENERIC_ERROR', maven.message);
        return;
      }
      showToast('GENERIC_ERROR', e.message || 'KB chat failed');
    }
  };

  // ── Save noted rules to memory ─────────────────────────────────────────────

  // Push KB panel state (noted rules + last HITL) up to parent for rendering in right panel
  useEffect(() => {
    if (!onKbPanelData) return;
    const lastKbMsg = [...messages].reverse().find(m => m.type === 'kb');
    onKbPanelData({
      notedRules,
      sessionId,
      responseSummary: lastKbMsg?.reply?.slice(0, 400) ?? undefined,
      lastHitl: lastKbMsg?.hitl_created ?? null,
      onDeleteRule: (idx) => setNotedRules(prev => prev.filter((_, i) => i !== idx)),
      onClearRules: () => setNotedRules([]),
    });
  }, [notedRules, sessionId, messages]); // eslint-disable-line react-hooks/exhaustive-deps

  // ── Run SQL for a specific message ─────────────────────────────────────────

  const handleRun = async (msgId) => {
    const msg = messages.find(m => m.id === msgId);
    if (!msg || msg.running) return;
    const sqlToRun = (msg.editingSql ? msg.editedSql : msg.sql_query) ?? '';
    if (!sqlToRun.trim()) { showToast('GENERIC_ERROR', 'No SQL to run'); return; }

    patchMsg(msgId, { running: true, runResult: null });
    try {
      const data = await authenticatedFetchJson(
        getApiUrl(`admin/query-playground/connections/${connection.id}/run`),
        {
          method: 'POST',
          body: JSON.stringify({
            sql_query: sqlToRun,
            ai_steps: (msg.steps ?? []).map((s, i) => ({
              step:    s.step_id ?? s.step ?? i,
              message: s.result_summary ?? s.message ?? s.title ?? '',
            })),
          }),
        }
      );
      patchMsg(msgId, { running: false, runResult: data });
    } catch (e) {
      patchMsg(msgId, { running: false });
      const m = e.message || 'Run failed';
      const isReadOnly = m.toLowerCase().includes('read') || m.toLowerCase().includes('write') || m.toLowerCase().includes('non-read');
      showToast('GENERIC_ERROR', isReadOnly ? 'Only read-only SQL is allowed. Please remove any INSERT, UPDATE, DELETE or DDL statements.' : m);
    }
  };

  // ── Message renderers ──────────────────────────────────────────────────────

  const renderMessage = (msg) => {
    if (msg.type === 'user') {
      return (
        <div key={msg.id} className="flex justify-end">
          <div className="max-w-[75%] px-4 py-2.5 bg-[#8E51FF] text-white rounded-xl text-sm leading-relaxed">
            {msg.text}
          </div>
        </div>
      );
    }

    if (msg.type === 'document_answer') {
      return <DocumentAnswerBubble key={msg.id} msg={msg} />;
    }

    if (msg.type === 'loading') {
      return (
        <div key={msg.id} className="flex items-center gap-2 px-4 py-3 bg-white border border-gray-200 rounded-xl text-sm text-gray-500 w-fit">
          <Loader2 className="w-4 h-4 animate-spin text-[#8E51FF]" />
          {LOADING_LABELS[msg.stage] ?? 'Loading…'}
        </div>
      );
    }

    if (msg.type === 'streaming') {
      return (
        <div key={msg.id} className="w-full space-y-2">
          <div className="flex items-center gap-2 px-1">
            <div className="flex space-x-0.5">
              <div className="w-1.5 h-1.5 bg-violet-400 rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
              <div className="w-1.5 h-1.5 bg-violet-400 rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
              <div className="w-1.5 h-1.5 bg-violet-400 rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
            </div>
            <span className="text-xs text-gray-400">Thinking...</span>
          </div>
          {(msg.phaseGroups ?? []).length > 0 && (
            <ActivityTimeline
              groups={msg.phaseGroups ?? []}
              isLive={true}
              connectionType={connection?.type || null}
              collapsed={false}
              onToggleStep={(stepId) => patchMsg(msg.id, prev => ({
                phaseGroups: (prev.phaseGroups ?? []).map(g => {
                  const idx = g.steps.findIndex((s) => s.stepId === stepId);
                  if (idx === -1) return g;
                  return {
                    ...g,
                    steps: g.steps.map((s, i) =>
                      i === idx ? { ...s, isOpen: !s.isOpen } : s
                    ),
                  };
                }),
              }))}
              onToggleGroup={(phaseKey) => patchMsg(msg.id, prev => ({
                phaseGroups: (prev.phaseGroups ?? []).map(g =>
                  g.phaseKey === phaseKey ? { ...g, isOpen: !g.isOpen } : g
                ),
              }))}
            />
          )}
        </div>
      );
    }

    if (msg.type === 'direct_answer') {
      return (
        <div key={msg.id} className="flex justify-start">
          <div className="max-w-[80%] px-4 py-3 bg-white border border-gray-200 rounded-xl text-sm text-gray-700 leading-relaxed shadow-sm">
            <div className="whitespace-pre-wrap">{msg.text}</div>
            {msg.claimVerification && (
              <ClaimVerificationPanel claimVerification={msg.claimVerification} tone="light" />
            )}
          </div>
        </div>
      );
    }

    if (msg.type === 'interrupt') {
      if (msg.resolved) {
        const resolvedMd = msg.payload?.markdown || msg.payload?.plan_markdown || '';
        return (
          <div key={msg.id} className="flex justify-start">
            <div className="max-w-[80%]">
              <div className="flex items-start gap-2">
                <div className="w-6 h-6 rounded-full bg-gray-100 border border-gray-200 flex items-center justify-center flex-shrink-0 mt-0.5">
                  <Sparkles className="w-3 h-3 text-gray-400" />
                </div>
                <div className="rounded-xl border border-gray-200 bg-white shadow-sm overflow-hidden">
                  <div className="px-4 py-2 border-b border-gray-100 bg-gray-50 flex items-center justify-between gap-3">
                    <span className="text-[11px] font-semibold text-gray-400 uppercase tracking-wide">
                      {(msg.payload?.type === 'plan_preview' || msg.payload?.type === 'plan_approval')
                        ? 'Plan'
                        : 'Clarification'}
                    </span>
                    <span className="text-[10px] px-2 py-0.5 rounded-full bg-gray-100 text-gray-400 font-medium">Answered</span>
                  </div>
                  {resolvedMd && (
                    <div className="px-4 py-3 text-sm text-gray-500 leading-relaxed">
                      <MarkdownRenderer content={resolvedMd} />
                    </div>
                  )}
                </div>
              </div>
            </div>
          </div>
        );
      }
      return (
        <div key={msg.id}>
          <InterruptForm
            payload={msg.payload}
            disabled={submitting}
            onResume={(resumeAnswer) => handleResume(msg.id, resumeAnswer)}
          />
        </div>
      );
    }

    if (msg.type === 'sql') {
      const currentSql = msg.editingSql ? msg.editedSql : msg.sql_query;
      const hasThought = (msg.phaseGroups ?? []).length > 0;
      const isMongo = isMongoConnectionType(connection?.type);
      const panelTitle = isMongo ? `Generated ${queryPanelLabel(connection?.type)}` : 'Generated SQL';
      const displaySql = (!msg.editingSql && isMongo && currentSql)
        ? formatPipelinePreview(currentSql)
        : currentSql;
      return (
        <div key={msg.id} className="space-y-2 w-full">
          {/* Thought process accordion (collapsed by default) */}
          {hasThought && (
            <div className="rounded-2xl border border-white/10 bg-[#1B1C21] overflow-hidden">
              <button
                onClick={() => patchMsg(msg.id, prev => ({ thoughtOpen: !prev.thoughtOpen }))}
                className="flex items-center gap-2 px-4 py-2.5 w-full text-left hover:bg-white/5 transition-colors"
              >
                <Brain className="w-3.5 h-3.5 text-violet-400 flex-shrink-0" />
                <span className="text-xs font-medium text-gray-300 flex-1">Thought process</span>
                <ChevronDown className={`w-3.5 h-3.5 text-gray-500 transition-transform duration-200 flex-shrink-0 ${msg.thoughtOpen ? 'rotate-180' : ''}`} />
              </button>
              {msg.thoughtOpen && (
                <div className="border-t border-white/10 px-3 pb-3 pt-2 flex flex-col gap-1.5">
                  <ActivityTimeline
                    groups={msg.phaseGroups ?? []}
                    isLive={false}
                    connectionType={connection?.type || null}
                    collapsed={false}
                    onToggleStep={(stepId) => patchMsg(msg.id, prev => ({
                      phaseGroups: (prev.phaseGroups ?? []).map(g => {
                        const idx = g.steps.findIndex((s) => s.stepId === stepId);
                        if (idx === -1) return g;
                        return {
                          ...g,
                          steps: g.steps.map((s, i) =>
                            i === idx ? { ...s, isOpen: !s.isOpen } : s
                          ),
                        };
                      }),
                    }))}
                    onToggleGroup={(phaseKey) => patchMsg(msg.id, prev => ({
                      phaseGroups: (prev.phaseGroups ?? []).map(g =>
                        g.phaseKey === phaseKey ? { ...g, isOpen: !g.isOpen } : g
                      ),
                    }))}
                  />
                </div>
              )}
            </div>
          )}

          <div className="border border-gray-200 rounded-xl bg-white overflow-hidden">
          <div className="flex items-center justify-between px-4 py-2.5 border-b border-gray-100 bg-gray-50">
            <span className="text-xs font-semibold text-gray-600">
              {panelTitle}
              {msg.mongo_collection ? (
                <span className="ml-2 font-normal text-gray-400">· {msg.mongo_collection}</span>
              ) : null}
            </span>
            <div className="flex items-center gap-3">
              {!msg.editingSql && currentSql && (
                <button
                  onClick={() => navigator.clipboard.writeText(currentSql).then(() => showToast('GENERIC_SUCCESS', 'Copied'))}
                  className="flex items-center gap-1 text-[10px] text-gray-400 hover:text-gray-600">
                  <Copy className="w-3 h-3" /> Copy
                </button>
              )}
              {currentSql && (
                <button
                  onClick={() => patchMsg(msg.id, { editingSql: !msg.editingSql })}
                  className="flex items-center gap-1 text-[10px] text-gray-400 hover:text-gray-600">
                  <Edit2 className="w-3 h-3" /> {msg.editingSql ? 'Cancel edit' : 'Edit'}
                </button>
              )}
            </div>
          </div>

          {!currentSql ? (
            <p className="px-4 py-3 text-xs text-gray-400 italic">{queryPanelEmptyHint(connection?.type)}</p>
          ) : msg.editingSql ? (
            <textarea
              value={msg.editedSql}
              onChange={e => patchMsg(msg.id, { editedSql: e.target.value })}
              rows={6}
              className="w-full px-4 py-3 text-xs font-mono bg-gray-900 text-green-300 focus:outline-none resize-y" />
          ) : (
            <pre className="px-4 py-3 text-xs bg-gray-900 text-green-300 overflow-x-auto whitespace-pre-wrap break-words">{displaySql}</pre>
          )}

          <div className="flex items-center justify-between px-4 py-2.5 border-t border-gray-100 bg-gray-50">
            {msg.previewData?.context_for_connection ? (
              <span className="text-[10px] text-gray-400">
                {msg.previewData.context_for_connection.selected_tables?.length ?? 0} tables
                {' · '}
                {msg.previewData.context_for_connection.approved_training_count ?? 0} approved examples
              </span>
            ) : <span />}
            <button
              onClick={() => handleRun(msg.id)}
              disabled={msg.running || !currentSql?.trim()}
              className="flex items-center gap-1.5 px-4 py-1.5 bg-[#8E51FF] text-white rounded-lg text-xs font-medium hover:bg-[#7c3aed] disabled:opacity-50 transition-colors">
              {msg.running ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
              {msg.running ? 'Running…' : 'Run'}
            </button>
          </div>
        </div>
        </div>
      );
    }

    if (msg.type === 'unsure') {
      const sqlPicked = msg.resolved && msg.choice === 'SQL';
      const kbPicked  = msg.resolved && msg.choice === 'KB_CHAT';
      const btnBase   = 'flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors disabled:cursor-not-allowed';
      const btnIdle   = 'bg-[#8E51FF]/10 text-[#8E51FF] border border-[#8E51FF]/30 hover:bg-[#8E51FF]/20';
      const btnPicked = 'bg-[#8E51FF] text-white border border-[#8E51FF]';
      const btnDimmed = 'bg-gray-100 text-gray-400 border border-gray-200';
      return (
        <div key={msg.id} className="flex justify-start">
          <div className="max-w-[80%]">
            <div className="flex items-start gap-2">
              <div className="w-6 h-6 rounded-full bg-amber-100 border border-amber-200 flex items-center justify-center flex-shrink-0 mt-0.5">
                <AlertTriangle className="w-3 h-3 text-amber-600" />
              </div>
              <div className="px-4 py-3 bg-white border border-gray-200 rounded-xl text-sm text-gray-700 leading-relaxed shadow-sm">
                <p className="mb-3">Not sure what you meant — pick one:</p>
                <div className="flex flex-wrap gap-2">
                  <button
                    onClick={() => handleUnsureChoice(msg.id, msg.text, 'SQL')}
                    disabled={msg.resolved || submitting}
                    className={`${btnBase} ${sqlPicked ? btnPicked : msg.resolved ? btnDimmed : btnIdle}`}>
                    <Database className="w-3.5 h-3.5" />
                    Run as data query (SQL)
                  </button>
                  <button
                    onClick={() => handleUnsureChoice(msg.id, msg.text, 'KB_CHAT')}
                    disabled={msg.resolved || submitting}
                    className={`${btnBase} ${kbPicked ? btnPicked : msg.resolved ? btnDimmed : btnIdle}`}>
                    <MessageSquare className="w-3.5 h-3.5" />
                    Ask KB chat
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      );
    }

    if (msg.type === 'streaming_kb') {
      return (
        <div key={msg.id} className="flex justify-start">
          <div className="flex items-start gap-2 max-w-[80%]">
            <div className="w-6 h-6 rounded-full bg-[#8E51FF]/10 border border-[#8E51FF]/20 flex items-center justify-center flex-shrink-0 mt-0.5">
              <Sparkles className="w-3 h-3 text-[#8E51FF]" />
            </div>
            <div className="px-4 py-3 bg-white border border-gray-200 rounded-xl text-sm text-gray-700 leading-relaxed shadow-sm">
              {msg.replyText
                ? <><MarkdownRenderer content={msg.replyText} /><span className="inline-block w-1.5 h-3 bg-[#8E51FF]/60 ml-0.5 animate-pulse align-middle" /></>
                : <Loader2 className="w-4 h-4 animate-spin text-[#8E51FF]" />}
            </div>
          </div>
        </div>
      );
    }

    if (msg.type === 'kb') {
      return (
        <div key={msg.id} className="flex justify-start">
          <div className="max-w-[80%] space-y-2">
            <div className="flex items-start gap-2">
              <div className="w-6 h-6 rounded-full bg-[#8E51FF]/10 border border-[#8E51FF]/20 flex items-center justify-center flex-shrink-0 mt-0.5">
                <Sparkles className="w-3 h-3 text-[#8E51FF]" />
              </div>
              <div className="px-4 py-3 bg-white border border-gray-200 rounded-xl text-sm text-gray-700 leading-relaxed shadow-sm">
                <MarkdownRenderer content={msg.reply} />
              </div>
            </div>

            {msg.hitl_created && (
              <div className="ml-8 flex items-center gap-1.5 px-3 py-1.5 bg-emerald-50 border border-emerald-200 rounded-lg text-[11px] text-emerald-700">
                <CheckCircle2 className="w-3 h-3 flex-shrink-0" />
                HITL record created:&nbsp;
                <span className="font-mono font-semibold">{msg.hitl_created.id}</span>
              </div>
            )}

            {msg.selected_tables && msg.selected_tables.length > 0 && (
              <div className="ml-8 flex flex-wrap gap-1">
                {msg.selected_tables.map(t => (
                  <span key={t} className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-medium bg-[#8E51FF]/10 text-[#8E51FF] border border-[#8E51FF]/20">
                    {t}
                  </span>
                ))}
              </div>
            )}

            {msg.selected_tables && msg.selected_tables.length === 0 && (
              <p className="ml-8 text-[10px] text-gray-400 italic">All tables cleared.</p>
            )}
          </div>
        </div>
      );
    }

    return null;
  };

  // ── Render ─────────────────────────────────────────────────────────────────

  return (
    <div className="flex flex-col flex-1 min-h-0 relative">
      {/* Tab bar */}
      <div className="border-b border-gray-200 flex items-center flex-shrink-0">
        <div className="flex gap-0 flex-1">
          {(isDocumentConnection(connection)
            ? [{ key: 'playground', label: 'Playground' }]
            : [{ key: 'playground', label: 'Playground' }, { key: 'approved', label: 'Approved' }, { key: 'approved_kb', label: 'Approved KB' }]
          ).map(({ key, label }) => (
            <button key={key} onClick={() => setActiveTab(key)}
              className={`px-4 py-2 text-sm font-medium border-b-2 transition-colors duration-150 ${activeTab === key ? 'border-[#8E51FF] text-[#C4A7FF]' : 'border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300'}`}>
              {label}
            </button>
          ))}
        </div>
        {activeTab === 'playground' && (
          <button
            onClick={() => { setMessages([]); setSessionId(null); setNotedRules([]); }}
            disabled={submitting}
            className="flex items-center gap-1.5 px-3 py-1.5 mr-3 rounded-lg text-xs font-medium text-gray-500 border border-gray-200 hover:bg-gray-100 hover:text-gray-700 disabled:opacity-50 transition-colors">
            <Plus className="w-3 h-3" />
            New Session
          </button>
        )}
      </div>

      {activeTab === 'approved' ? (
        <div key="approved" className="flex-1 overflow-y-auto min-h-0 p-4">
          <TrainingLibrary connectionId={connection?.id} refreshKey={libraryKey} />
        </div>
      ) : activeTab === 'approved_kb' ? (
        <div key="approved_kb" className="flex-1 overflow-y-auto min-h-0 p-4">
          <NotedRulesLibrary connectionId={connection?.id} refreshKey={libraryKey} />
        </div>
      ) : (
        <div className="flex flex-1 min-h-0">

          {/* Left sidebar */}
          <div className="w-90 flex-shrink-0 border-r border-gray-200 flex flex-col min-h-0">
            {mavenRestriction
              && kbStatus?.status !== 'failed'
              && kbStatus?.workflow_state !== WORKFLOW_STATES.FAILED && (
              <div className="px-3 pt-3 flex-shrink-0">
                <MavenRestrictionBanner
                  title={mavenRestriction.title}
                  message={mavenRestriction.message}
                  onDismiss={() => setMavenRestriction(null)}
                />
              </div>
            )}
            {!connection ? (
              <div className="p-4 flex flex-col gap-3">
                <p className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide">Select Connection</p>
                <ConnectionDropdown
                  selectedConnection={connection}
                  onSelect={handleConnectionSelect}
                  onAutoSelect={handleConnectionSelect}
                  disableAutoSelect={userCleared}
                  preferredConnectionId={initialConnectionId}
                />
                <p className="text-xs text-gray-400 text-center mt-4">Choose a connection to view and select tables.</p>
              </div>
            ) : (
              <>
                <div className="px-3 py-2.5 border-b border-gray-200 flex-shrink-0 bg-gray-50 space-y-2">
                  <p className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide">Data source</p>
                  <ConnectionDropdown
                    selectedConnection={connection}
                    onSelect={handleConnectionSelect}
                    disableAutoSelect
                    preferredConnectionId={connection.id}
                  />
                </div>

                {isDocumentConnection(connection) ? (
                  <div className="flex flex-col flex-1 min-h-0 px-4 py-4 gap-4">
                    <p className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide">Document ingest</p>
                    <DocumentIngestActivity
                      source={documentIngest || connection}
                      dark={false}
                      compact
                      showLog={false}
                    />
                    <p className="text-[11px] text-gray-500 leading-snug">
                      Schema, SQL preview, table picker, and KB chat are not available for document connections. Use the answer box.
                    </p>
                  </div>
                ) : (
                  <>
                <div className="px-3 py-2 border-b border-gray-100 flex-shrink-0">
                  <MetaKBSyncPanel
                    connectionId={connection.id}
                    connectionType={connection.type}
                    compact
                    className="!bg-white !border-gray-200 [&_h3]:!text-gray-800 [&_p]:!text-gray-600"
                  />
                </div>

                {(() => {
                  const classified = classifyKbError(null, kbStatus);
                  const isOwner = isKbRunOwner(kbStatus, user);
                  const cancellingNow = kbCancelling || isCancellingState(kbStatus);
                  // Cancelled locks HITL/cancel, but Resume still offered when next_action=resume
                  const actionsLocked = cancellingNow || isCancelledState(kbStatus);
                  const showCancel = Boolean(kbRunId)
                    && canCancelKbRun(kbStatus, user, { isAdmin: isAdminUser })
                    && !actionsLocked;
                  const showResume = Boolean(kbRunId)
                    && isOwner
                    && !cancellingNow
                    && shouldOfferKbResume(kbStatus, {
                      allowStuckQueuedFallback: true,
                      queuedSince,
                      stuckMs: QUEUED_STUCK_MS,
                    });
                  const showCheckpointRetry = kbRunId
                    && isOwner
                    && shouldOfferKbRetry(kbStatus);
                  const showPriority = shouldShowKbPriority(kbStatus);
                  const canEditPriority = Boolean(kbRunId)
                    && canUpdateKbRunPriority(kbStatus, user, { isAdmin: isAdminUser });
                  const startDisabled = kbStarting
                    || mavenRestriction
                    || (kbRunId && isActiveRunState(kbStatus?.workflow_state)
                      && kbStatus?.workflow_state !== WORKFLOW_STATES.EXPIRED
                      && kbStatus?.workflow_state !== WORKFLOW_STATES.FAILED
                      && kbStatus?.workflow_state !== WORKFLOW_STATES.CANCELLED);
                  const setupPhase = kbStatus?.setup_phase;
                  const startButtonLabel = kbStarting
                    ? (setupPhase === KB_SETUP_PHASES.PREFLIGHT
                      ? 'Verifying…'
                      : setupPhase === KB_SETUP_PHASES.QUEUEING
                        ? 'Creating run…'
                        : 'Starting…')
                    : null;

                  // null = still checking
                  if (kbStatus === null) {
                    return (
                      <div className="flex flex-col flex-1 items-center justify-center px-4 py-8 gap-2">
                        <Loader2 className="w-4 h-4 text-[#8E51FF] animate-spin" />
                        <p className="text-[11px] text-gray-400">Checking knowledge base…</p>
                      </div>
                    );
                  }

                  // Cancelling (in progress)
                  if (isCancellingState(kbStatus) || kbStatus.status === 'cancelling') {
                    const progress = kbStatus.progress_percent ?? kbStatus.percent ?? 90;
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        <div className="flex flex-col gap-3">
                          <div className="flex items-center gap-2">
                            <Loader2 className="w-3.5 h-3.5 text-amber-500 animate-spin flex-shrink-0" />
                            <p className="text-xs font-semibold text-gray-700">Cancelling run…</p>
                          </div>
                          <div className="w-full bg-gray-100 rounded-full h-1.5 overflow-hidden">
                            <div
                              className="h-full bg-amber-400 rounded-full transition-all duration-700"
                              style={{ width: `${progress}%` }}
                            />
                          </div>
                          <p className="text-[11px] text-gray-500 leading-snug">
                            {kbStatus.label
                              || kbStatus.status_message
                              || 'Stopping the knowledge base build. This usually takes a few seconds.'}
                          </p>
                        </div>
                        <div className="flex items-center gap-2 border-t border-gray-100 pt-3">
                          <button
                            type="button"
                            disabled
                            className="flex-1 flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg border border-gray-200 text-gray-400 text-xs font-medium opacity-50 cursor-not-allowed">
                            <X className="w-3 h-3" />
                            Cancelling…
                          </button>
                        </div>
                      </div>
                    );
                  }

                  // Cancelled (terminal) — Resume primary when next_action=resume; else Start new run
                  if (isCancelledState(kbStatus) || kbStatus.status === 'cancelled'
                    || kbStatus.workflow_state === WORKFLOW_STATES.CANCELLED) {
                    const progress = kbStatus.progress_percent ?? kbStatus.percent ?? 100;
                    const detail = formatKbFailureDetail(kbStatus.failure)
                      || (typeof kbStatus.message === 'string' ? kbStatus.message : null);
                    const prevState = kbStatus.failure?.previous_state || null;
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        <div className="flex flex-col gap-3">
                          <div className="flex items-start gap-2.5">
                            <XCircle className="w-4 h-4 text-amber-500 flex-shrink-0 mt-0.5" />
                            <div>
                              <p className="text-xs font-semibold text-gray-700">Run cancelled</p>
                              <p className="text-[11px] text-gray-400 mt-1 leading-relaxed">
                                {showResume
                                  ? 'This build was stopped. Resume continues from the last segment boundary — plan and answers are kept.'
                                  : 'This build was stopped before completion. Your previously published knowledge base is unchanged.'}
                              </p>
                              {prevState && (
                                <p className="text-[10px] text-gray-400 mt-1">
                                  Stopped during: {WORKFLOW_STATE_LABELS[prevState] || prevState}
                                </p>
                              )}
                            </div>
                          </div>
                          <div className="w-full bg-gray-100 rounded-full h-1.5 overflow-hidden">
                            <div
                              className="h-full bg-amber-400 rounded-full transition-all duration-700"
                              style={{ width: `${progress}%` }}
                            />
                          </div>
                          {detail && (
                            <details className="rounded-lg border border-gray-100 bg-gray-50 px-3 py-2">
                              <summary className="text-[11px] text-gray-500 cursor-pointer select-none">
                                Details
                              </summary>
                              <p className="text-[11px] text-gray-600 mt-1.5 leading-relaxed whitespace-pre-wrap">
                                {detail}
                              </p>
                            </details>
                          )}
                        </div>
                        <div className="border-t border-gray-100 pt-3 flex flex-col gap-2">
                          {showResume ? (
                            <>
                              {showPriority && (
                                <KbPriorityControl
                                  value={kbStatus.priority}
                                  onChange={canEditPriority ? handleKbPriorityUpdate : undefined}
                                  disabled={kbPriorityUpdating}
                                  readOnly={!canEditPriority}
                                />
                              )}
                              <button
                                type="button"
                                onClick={() => handleKbResume()}
                                disabled={kbResuming || !isOwner || !!mavenRestriction}
                                className="w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-50 text-white text-xs font-medium transition-colors">
                                {kbResuming ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
                                {kbResuming ? 'Resuming…' : 'Resume'}
                              </button>
                            </>
                          ) : (
                            <button
                              type="button"
                              onClick={handleKbRetry}
                              disabled={startDisabled}
                              className="w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-50 text-white text-xs font-medium transition-colors">
                              {kbStarting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
                              {startButtonLabel || 'Start new run'}
                            </button>
                          )}
                          {!isOwner && (
                            <p className="text-[10px] text-gray-400 text-center">
                              Only the person who started this run can resume it.
                            </p>
                          )}
                        </div>
                      </div>
                    );
                  }

                  // idle — KB never built (or Stage 0 verification required / in progress)
                  if (kbStatus.status === 'idle' && !kbStatus.is_ready) {
                    const verifyingNow = kbStarting
                      && (kbStatus.setup_phase === KB_SETUP_PHASES.PREFLIGHT
                        || kbStatus.setup_phase === KB_SETUP_PHASES.QUEUEING);
                    const blockedSetup = kbStatus.setup_phase === KB_SETUP_PHASES.BLOCKED;
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        <div className="flex items-start gap-2.5">
                          {verifyingNow
                            ? <Loader2 className="w-4 h-4 text-[#8E51FF] flex-shrink-0 mt-0.5 animate-spin" />
                            : <AlertCircle className="w-4 h-4 text-gray-400 flex-shrink-0 mt-0.5" />}
                          <div>
                            <p className="text-xs font-semibold text-gray-700">
                              {verifyingNow
                                ? (kbStatus.label || 'Verifying connection')
                                : blockedSetup || kbStatus.label === 'Verification required'
                                  ? 'Verification required'
                                  : 'Knowledge base not built'}
                            </p>
                            <p className="text-[11px] text-gray-400 mt-1 leading-relaxed">
                              {kbStatus.message
                                || 'No knowledge base has been built for this connection yet.'}
                            </p>
                          </div>
                        </div>
                        <div className="border-t border-gray-100 pt-3">
                          {!verifyingNow && (
                            <p className="text-[11px] text-gray-400 leading-relaxed mb-3">
                              Run the pipeline to start building your knowledge base.
                            </p>
                          )}
                          <button
                            type="button"
                            onClick={handleKbRetry}
                            disabled={startDisabled}
                            className="w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-50 text-white text-xs font-medium transition-colors">
                            {kbStarting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
                            {startButtonLabel || 'Build knowledge base'}
                          </button>
                        </div>
                      </div>
                    );
                  }

                  // Final review — build progress, then "Pending tasks" when snapshot ready
                  if (kbIsFinalReview(kbStatus) && !kbShowsBuildingProgress(kbStatus)) {
                    const snapshotBuilding = kbFinalReviewSnapshotBuilding(kbStatus);
                    const snapshotReady = kbStatusShowsFinalReviewPendingBanner(kbStatus);
                    const buildPct = resolveFinalReviewBuildPercent(kbStatus);
                    const frSubmitJob = getAsyncSubmitJob(kbStatus, 'final_review');
                    const submitInFlight = snapshotReady && finalReviewAsyncSubmitInFlight(kbStatus);
                    const submitPct = submitInFlight
                      ? resolveFinalReviewSubmitProgressPercent(frSubmitJob)
                      : null;
                    const submitPhaseLabel = submitInFlight
                      ? resolveFinalReviewSubmitPhaseLabel(frSubmitJob)
                      : null;
                    const submitEta = submitInFlight ? formatFinalReviewSubmitEta(frSubmitJob) : null;
                    const submitElapsed = submitInFlight
                      ? formatElapsedDuration(frSubmitJob?.submitted_at)
                      : null;
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        {snapshotBuilding && (
                          <div className="flex flex-col gap-2">
                            <div className="flex items-center justify-between">
                              <p className="text-[11px] text-gray-500 truncate pr-2">
                                {kbStatus.status_message || 'Preparing business definitions…'}
                              </p>
                              {buildPct != null && (
                                <p className="text-[11px] font-medium text-[#8E51FF] flex-shrink-0">{buildPct}%</p>
                              )}
                            </div>
                            <div className="w-full bg-gray-100 rounded-full h-1.5 overflow-hidden">
                              {buildPct != null ? (
                                <div
                                  className="h-full bg-[#8E51FF] rounded-full transition-all duration-700"
                                  style={{ width: `${buildPct}%` }}
                                />
                              ) : (
                                <div className="h-full w-1/3 bg-[#8E51FF] rounded-full animate-pulse" />
                              )}
                            </div>
                          </div>
                        )}
                        <div className="flex items-start gap-2.5">
                          <ShieldCheck className="w-4 h-4 text-amber-500 flex-shrink-0 mt-0.5" />
                          <div>
                            <p className="text-xs font-semibold text-gray-700">
                              {snapshotReady ? 'Final review required' : 'Preparing final review'}
                            </p>
                            <p className="text-[11px] text-gray-400 mt-0.5 leading-relaxed">
                              {snapshotReady
                                ? 'Review and publish before knowledge is live.'
                                : 'Building your review list (entities, metrics, workflows, roles). Relationships are included when ready.'}
                            </p>
                          </div>
                        </div>
                        {submitInFlight && (
                          <div className="rounded-lg border border-[#8E51FF]/30 bg-[#8E51FF]/5 px-3 py-2.5 flex flex-col gap-2">
                            <p className="text-[11px] text-gray-600 leading-relaxed">
                              {submitPhaseLabel} ({frSubmitJob?.total ?? '…'} items).
                              Do not submit again.
                            </p>
                            <div className="flex items-center justify-between gap-2">
                              <p className="text-[10px] text-gray-500 truncate">
                                {submitEta || (submitElapsed ? `${submitElapsed} elapsed` : 'Working in background…')}
                              </p>
                              {submitPct != null && (
                                <p className="text-[10px] font-medium text-[#8E51FF] flex-shrink-0">{submitPct}%</p>
                              )}
                            </div>
                            <div className="w-full bg-gray-100 rounded-full h-1.5 overflow-hidden">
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
                        {snapshotReady && !finalReviewAsyncSubmitInFlight(kbStatus) && (
                        <button
                          onClick={() => {
                            setKbActionModalOpen(true);
                            if (
                              !fetchingReviewRef.current
                              && kbRunId
                              && !reviewGroupsHaveItems(finalReviewGroups)
                            ) {
                              loadFinalReview(kbRunId);
                            }
                          }}
                          disabled={actionsLocked}
                          className="w-full flex items-center justify-between gap-2 px-3 py-2.5 rounded-lg border border-amber-300 bg-amber-50 hover:bg-amber-100 transition-colors text-left disabled:opacity-50">
                          <div className="flex items-center gap-2 min-w-0">
                            <span className="w-2 h-2 rounded-full bg-amber-400 shrink-0 animate-pulse" />
                            <span className="text-xs font-semibold text-amber-800 truncate">Pending tasks from you</span>
                          </div>
                          <ChevronRight className="w-3.5 h-3.5 text-amber-600 shrink-0" />
                        </button>
                        )}
                        {showPriority && (
                          <KbPriorityControl
                            value={kbStatus.priority}
                            onChange={canEditPriority ? handleKbPriorityUpdate : undefined}
                            disabled={kbPriorityUpdating || actionsLocked}
                            readOnly={!canEditPriority}
                          />
                        )}
                        {showCancel && (
                          <div className="border-t border-gray-100 pt-3">
                            <button
                              type="button"
                              onClick={handleKbCancel}
                              className="w-full flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-100 text-xs font-medium transition-colors">
                              <X className="w-3 h-3" />
                              Cancel run
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  }

                  // running / queued — show progress
                  if (kbShowsBuildingProgress(kbStatus)) {
                    const elapsedLabel = resolveKbElapsedLabel(kbStatus);
                    const progress = resolveKbProgressPercent(kbStatus) ?? 0;
                    const schemaImpact = isDdlUpdateMode(kbStatus.mode);
                    const activityLabel = kbStatus.label
                      ?? resolveWorkflowActivityLabel(
                        kbStatus.workflow_state,
                        kbStatus.mode,
                        kbStatus.status_message,
                      )
                      ?? WORKFLOW_STATE_LABELS[kbStatus.workflow_state]
                      ?? 'Processing…';
                    const progressDetailLine = formatProgressDetail(kbStatus.progress_detail, {
                      statusMessage: activityLabel,
                    });
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        <div className="flex flex-col gap-3">
                          {schemaImpact && (
                            <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2">
                              <p className="text-[11px] text-amber-800 leading-snug">
                                {SCHEMA_IMPACT_BANNER}
                              </p>
                            </div>
                          )}
                          <div className="flex items-center justify-between">
                            <div className="flex items-center gap-2">
                              <Loader2 className="w-3.5 h-3.5 text-[#8E51FF] animate-spin flex-shrink-0" />
                              <p className="text-xs font-semibold text-gray-700">
                                {kbStatus.build_phase === 'recovering'
                                  || kbStatus.lease_status === 'redispatch_due'
                                  || kbStatus.lease_status === 'expired'
                                  ? 'Recovering knowledge run'
                                  : isQueuedState(kbStatus.workflow_state)
                                    ? 'Pipeline queued'
                                    : (schemaImpact
                                      ? 'Revalidating affected knowledge'
                                      : 'Building Knowledge Base')}
                              </p>
                            </div>
                            {elapsedLabel && (
                              <p className="text-[10px] text-gray-400 flex-shrink-0">{elapsedLabel}</p>
                            )}
                          </div>
                          <div className="w-full bg-gray-100 rounded-full h-1.5 overflow-hidden">
                            <div
                              className="h-full bg-[#8E51FF] rounded-full transition-all duration-700"
                              style={{ width: `${progress}%` }}
                            />
                          </div>
                          <div className="flex items-center justify-between">
                            <p className="text-[11px] text-gray-500 leading-snug truncate pr-2">
                              {activityLabel}
                            </p>
                            <p className="text-[11px] font-medium text-[#8E51FF] flex-shrink-0">
                              {progress}%
                            </p>
                          </div>
                          {progressDetailLine && (
                            <p className="text-[10px] text-gray-400 leading-snug">
                              {progressDetailLine}
                            </p>
                          )}
                          
                          {(() => {
                            const blockingCopy = formatKbBlockingReason(
                              kbStatus.blocking_reason,
                              kbStatus.status_message,
                            );
                            if (!blockingCopy) return null;
                            return (
                              <p className="text-[11px] text-amber-700 leading-snug">
                                {blockingCopy}
                              </p>
                            );
                          })()}
                          {(() => {
                            const discovery = formatTechnicalDiscovery(kbStatus.technical_discovery);
                            if (!discovery) return null;
                            return (
                              <div className="rounded-lg border border-gray-100 bg-gray-50 px-3 py-2 space-y-1">
                                <p className="text-[11px] font-semibold text-gray-700">{discovery.title}</p>
                                {discovery.lines.map((line) => (
                                  <p key={line} className="text-[11px] text-gray-500 leading-snug">{line}</p>
                                ))}
                                {discovery.message && (
                                  <p className="text-[11px] text-gray-500 leading-snug">{discovery.message}</p>
                                )}
                              </div>
                            );
                          })()}
                          {showResume && (
                            <p className="text-[11px] text-amber-600 leading-snug">
                              Still queued — worker may need a resume after recovery.
                            </p>
                          )}
                          {showPriority && (
                            <KbPriorityControl
                              value={kbStatus.priority}
                              onChange={canEditPriority ? handleKbPriorityUpdate : undefined}
                              disabled={kbPriorityUpdating || actionsLocked}
                              readOnly={!canEditPriority}
                            />
                          )}
                        </div>
                        <div className="flex items-center gap-2 border-t border-gray-100 pt-3">
                          {showCancel ? (
                            <button
                              type="button"
                              onClick={handleKbCancel}
                              disabled={actionsLocked}
                              className="flex-1 flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-100 text-xs font-medium transition-colors disabled:opacity-50">
                              <X className="w-3 h-3" />
                              Cancel run
                            </button>
                          ) : (
                            <button
                              type="button"
                              disabled
                              className="flex-1 flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg border border-gray-200 text-gray-400 text-xs font-medium opacity-50 cursor-not-allowed">
                              <X className="w-3 h-3" />
                              Cancel
                            </button>
                          )}
                          {showResume ? (
                            <button
                              onClick={() => handleKbResume()}
                              disabled={kbResuming || actionsLocked}
                              className="flex-1 flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] text-white text-xs font-medium transition-colors disabled:opacity-50">
                              {kbResuming ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
                              Resume
                            </button>
                          ) : (
                            <div className="flex-1 cursor-not-allowed">
                              <button
                                disabled
                                className="w-full flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#8E51FF] text-white text-xs font-medium transition-colors opacity-50 pointer-events-none">
                                <RefreshCw className="w-3 h-3" />
                                Retry
                              </button>
                            </div>
                          )}
                        </div>
                      </div>
                    );
                  }

                  // HITL gate — show progress + "Pending tasks" button
                  if (kbIsHitlGate(kbStatus)) {
                    const qCount = gateQuestions.length || kbStatus.pending_questions_count || 0;
                    const gateLabel = kbStatus.workflow_state === WORKFLOW_STATES.SEMANTIC_CLARIFICATION
                      ? 'Semantic clarification'
                      : 'Join clarification';
                    const progress = kbStatus.progress_percent ?? kbStatus.percent ?? null;
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        {/* Progress bar */}
                        {progress != null && (
                          <div className="flex flex-col gap-2">
                            <div className="flex items-center justify-between">
                              <p className="text-[11px] text-gray-500 truncate pr-2">
                                {kbStatus.label ?? WORKFLOW_STATE_LABELS[kbStatus.workflow_state] ?? 'Processing…'}
                              </p>
                              <p className="text-[11px] font-medium text-[#8E51FF] flex-shrink-0">{progress}%</p>
                            </div>
                            <div className="w-full bg-gray-100 rounded-full h-1.5 overflow-hidden">
                              <div
                                className="h-full bg-[#8E51FF] rounded-full transition-all duration-700"
                                style={{ width: `${progress}%` }}
                              />
                            </div>
                            {kbStatus.progress_step != null && kbStatus.progress_total_steps != null && (
                              <p className="text-[10px] text-gray-400">
                                Step {kbStatus.progress_step} of {kbStatus.progress_total_steps}
                              </p>
                            )}
                          </div>
                        )}
                        <div className="flex items-start gap-2.5">
                          <AlertCircle className="w-4 h-4 text-amber-500 flex-shrink-0 mt-0.5" />
                          <div>
                            <p className="text-xs font-semibold text-gray-700">{gateLabel}</p>
                            <p className="text-[11px] text-gray-400 mt-0.5 leading-relaxed">
                              Pipeline paused — answers required to continue.
                            </p>
                          </div>
                        </div>
                        <button
                          onClick={() => {
                            if (!gateQuestions.length && kbRunId) {
                              setGateLoading(true);
                              fetchPendingForGate(
                                kbRunId,
                                kbStatus.current_gate
                                  || gateForWorkflowState(kbStatus.workflow_state)
                                  || GATE_JOIN,
                              );
                            }
                            setKbActionModalOpen(true);
                          }}
                          disabled={actionsLocked}
                          className="w-full flex items-center justify-between gap-2 px-3 py-2.5 rounded-lg border border-amber-300 bg-amber-50 hover:bg-amber-100 transition-colors text-left disabled:opacity-50">
                          <div className="flex items-center gap-2 min-w-0">
                            <span className="w-2 h-2 rounded-full bg-amber-400 shrink-0 animate-pulse" />
                            <span className="text-xs font-semibold text-amber-800 truncate">
                              Pending tasks from you
                              {qCount > 0 && <span className="ml-1.5 text-[10px] text-amber-700">({qCount})</span>}
                            </span>
                          </div>
                          <ChevronRight className="w-3.5 h-3.5 text-amber-600 shrink-0" />
                        </button>
                        {showPriority && (
                          <KbPriorityControl
                            value={kbStatus.priority}
                            onChange={canEditPriority ? handleKbPriorityUpdate : undefined}
                            disabled={kbPriorityUpdating || actionsLocked}
                            readOnly={!canEditPriority}
                          />
                        )}
                        {showCancel && (
                          <div className="border-t border-gray-100 pt-3">
                            <button
                              type="button"
                              onClick={handleKbCancel}
                              className="w-full flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-100 text-xs font-medium transition-colors">
                              <X className="w-3 h-3" />
                              Cancel run
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  }

                  // expired — new run required
                  if (kbStatus.status === 'expired' || kbStatus.workflow_state === WORKFLOW_STATES.EXPIRED) {
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        <div className="flex items-start gap-2.5">
                          <AlertTriangle className="w-4 h-4 text-amber-500 flex-shrink-0 mt-0.5" />
                          <div>
                            <p className="text-xs font-semibold text-gray-700">Pipeline expired</p>
                            <p className="text-[11px] text-gray-400 mt-1 leading-relaxed">
                              {classified?.message || 'This run expired. Start a new run — do not resume the expired one.'}
                            </p>
                          </div>
                        </div>
                        <div className="border-t border-gray-100 pt-3">
                          <button
                            type="button"
                            onClick={handleKbRetry}
                            disabled={startDisabled}
                            className="w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-50 text-white text-xs font-medium transition-colors">
                            <Play className="w-3.5 h-3.5" />
                            Start new run
                          </button>
                        </div>
                      </div>
                    );
                  }

                  // metadata missing — send user to table inspection before retrying KB
                  if (kbStatus.status === 'metadata_missing' || classified?.kind === 'metadata_missing') {
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        <div className="flex items-start gap-2.5">
                          <AlertTriangle className="w-4 h-4 text-amber-500 flex-shrink-0 mt-0.5" />
                          <div>
                            <p className="text-xs font-semibold text-gray-700">
                              {kbStatus.label || 'Table metadata required'}
                            </p>
                            <p className="text-[11px] text-gray-400 mt-1 leading-relaxed">
                              {kbStatus.message
                                || 'Inspect tables and refresh schema for this connection, then retry the KB run.'}
                            </p>
                          </div>
                        </div>
                        <div className="flex items-center justify-between flex-shrink-0">
                          <p className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide">Tables</p>
                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              disabled={!connection?.id}
                              onClick={() => {
                                if (!connection?.id) return;
                                window.open(
                                  `/graph-network?connection_id=${connection.id}`,
                                  'network-graph',
                                  [
                                    'popup=yes',
                                    `width=${Math.min(1400, Math.max(960, window.screen.availWidth - 80))}`,
                                    `height=${Math.min(900, Math.max(700, window.screen.availHeight - 80))}`,
                                    `left=${Math.max(0, Math.round((window.screen.availWidth - 1400) / 2))}`,
                                    `top=${Math.max(0, Math.round((window.screen.availHeight - 900) / 2))}`,
                                    'menubar=no',
                                    'toolbar=no',
                                    'location=yes',
                                    'status=no',
                                    'resizable=yes',
                                    'scrollbars=yes',
                                  ].join(',')
                                );
                              }}
                              className="text-[10px] text-[#8E51FF] hover:underline disabled:opacity-40 disabled:no-underline"
                            >
                              View network graph
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                if (connection?.id) {
                                  try {
                                    localStorage.setItem(TRAINING_FOCUS_CONNECTION_KEY, String(connection.id));
                                  } catch { /* ignore */ }
                                }
                                navigate(`/new-connection/${connection?.id}`);
                              }}
                              className="text-[10px] text-[#8E51FF] hover:underline"
                            >
                              Open connection settings
                            </button>
                          </div>
                        </div>
                        <InlineTablePicker
                          connectionId={connection?.id}
                          connectionType={connection?.type}
                          selectedTables={selectedTables}
                          onSelectionChange={setSelectedTables}
                          onKbRefresh={handleKbRetry}
                          kbRunning={kbStarting}
                        />
                        <div className="border-t border-gray-100 pt-3">
                          <button
                            onClick={handleKbRetry}
                            disabled={kbStarting}
                            className="w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-50 text-white text-xs font-medium transition-colors">
                            <RefreshCw className="w-3.5 h-3.5" />
                            Retry KB after metadata ready
                          </button>
                        </div>
                      </div>
                    );
                  }

                  // failed
                  if (kbStatus.status === 'failed' || kbStatus.workflow_state === WORKFLOW_STATES.FAILED) {
                    const errorText = readKbFailureErrorMessage(kbStatus.failure)
                      || (typeof kbStatus.message === 'string' ? kbStatus.message : null)
                      || kbStatus.status_message
                      || 'The knowledge base pipeline did not complete successfully.';
                    return (
                      <div className="flex flex-col flex-1 min-h-0 px-4 py-5 gap-4">
                        <div className="flex items-start gap-2.5">
                          <XCircle className="w-4 h-4 text-red-400 flex-shrink-0 mt-0.5" />
                          <p className="text-[11px] text-gray-600 leading-relaxed whitespace-pre-wrap break-words">
                            {errorText}
                          </p>
                        </div>
                        <div className="border-t border-gray-100 pt-3 flex flex-col gap-2">
                          {showPriority && canEditPriority && (
                            <KbPriorityControl
                              label="Current priority"
                              value={kbStatus.priority}
                              onChange={handleKbPriorityUpdate}
                              disabled={kbPriorityUpdating}
                            />
                          )}
                          {showCheckpointRetry ? (
                            <button
                              type="button"
                              onClick={handleKbCheckpointRetry}
                              disabled={kbRetrying}
                              className="w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-50 text-white text-xs font-medium transition-colors">
                              {kbRetrying ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
                              Retry from checkpoint
                            </button>
                          ) : null}
                          <button
                            type="button"
                            onClick={handleKbRetry}
                            disabled={startDisabled}
                            className={`w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 ${
                              showCheckpointRetry
                                ? 'border border-gray-200 text-gray-700 hover:bg-gray-50'
                                : 'bg-[#8E51FF] hover:bg-[#7c3aed] text-white'
                            }`}>
                            <RefreshCw className="w-3.5 h-3.5" />
                            Start new run
                          </button>
                        </div>
                      </div>
                    );
                  }

                  // completed (optionally with warnings) — show summary + table picker
                  const withWarnings = kbStatus.status === 'complete_with_warnings' || kbStatus.has_warnings;
                  const vector = kbStatus.vector_indexing;
                  const vectorStatus = vector?.status;
                  const vectorPending = Boolean(kbStatus.vector_still_pending)
                    || kbStatus.next_action === NEXT_ACTIONS.WAITING_FOR_SEARCH
                    || (kbStatus.knowledge_published && !kbStatus.search_ready
                      && kbStatus.next_action !== NEXT_ACTIONS.RETRY_SEARCH);
                  const vectorUnhealthy = isVectorUnhealthyStatus(vectorStatus)
                    || (Number(vector?.failed) > 0 && kbStatus.is_terminal)
                    || kbStatus.next_action === NEXT_ACTIONS.RETRY_SEARCH;
                  const showVectorRetry = shouldOfferKbVectorRetry(kbStatus);
                  const vectorPhaseLabel = VECTOR_INDEXING_LABELS[vector?.phase]
                    || VECTOR_INDEXING_LABELS[vectorStatus]
                    || 'Search indexing';
                  const showVectorStrip = vectorPending || vectorUnhealthy || showVectorRetry;
                  const readiness = kbStatus.readiness
                    || resolveReadinessMatrix(kbStatus.knowledge_published, kbStatus.search_ready);
                  const bothReady = Boolean(kbStatus.knowledge_published) && Boolean(kbStatus.search_ready);
                  return (
                    <div className="flex flex-col flex-1 min-h-0 px-3 py-3 gap-3">
                      {showVectorStrip && (() => {
                        const done = vector?.completed ?? 0;
                        const total = vector?.total ?? 0;
                        const pct = vector?.percent != null
                          ? Math.round(Number(vector.percent))
                          : (total > 0 ? Math.round((done / total) * 100) : 0);
                        return (
                          <div className={`space-y-1.5 rounded-lg px-2.5 py-2 ${
                            vectorUnhealthy ? 'bg-amber-50 border border-amber-100' : 'bg-[#8E51FF]/08'
                          }`}>
                            <div className="flex items-center justify-between gap-2">
                              <div className="flex items-center gap-1.5 min-w-0">
                                {vectorPending ? (
                                  <Loader2 className="w-3 h-3 text-[#8E51FF] animate-spin shrink-0" />
                                ) : (
                                  <AlertTriangle className={`w-3 h-3 shrink-0 ${
                                    vectorStatus === VECTOR_INDEXING_STATUSES.VECTOR_FAILED
                                      ? 'text-red-500'
                                      : 'text-amber-500'
                                  }`} />
                                )}
                                <span className={`text-[11px] font-medium truncate ${
                                  vectorUnhealthy
                                    ? (vectorStatus === VECTOR_INDEXING_STATUSES.VECTOR_FAILED
                                      ? 'text-red-600'
                                      : 'text-amber-700')
                                    : 'text-[#8E51FF]'
                                }`}>
                                  {vectorPhaseLabel}
                                </span>
                              </div>
                              <span className={`text-[11px] shrink-0 ${
                                vectorUnhealthy ? 'text-amber-700' : 'text-[#8E51FF]'
                              }`}>
                                {total > 0 ? `${done}/${total}` : `${pct}%`}
                                {vector?.failed > 0 ? ` · ${vector.failed} failed` : ''}
                              </span>
                            </div>
                            {vectorPending && (
                              <div className="w-full bg-[#8E51FF]/15 rounded-full h-1 overflow-hidden">
                                <div
                                  className="h-full bg-[#8E51FF] rounded-full transition-all duration-700"
                                  style={{ width: `${Math.min(100, Math.max(0, pct))}%` }}
                                />
                              </div>
                            )}
                            {(() => {
                              const vectorErr = formatKbVectorError(vector?.last_error);
                              if (!vectorErr) return null;
                              return (
                                <p className="text-[10px] text-amber-800/80 leading-relaxed break-words">
                                  {vectorErr}
                                </p>
                              );
                            })()}
                            {showVectorRetry && isOwner && (
                              <button
                                type="button"
                                onClick={handleKbVectorRetry}
                                disabled={kbVectorRetrying}
                                className="w-full flex items-center justify-center gap-1.5 mt-1 px-2.5 py-1.5 rounded-md bg-white border border-amber-200 hover:bg-amber-50 disabled:opacity-50 text-amber-800 text-[11px] font-medium transition-colors"
                              >
                                {kbVectorRetrying
                                  ? <Loader2 className="w-3 h-3 animate-spin" />
                                  : <RefreshCw className="w-3 h-3" />}
                                Retry search indexing
                              </button>
                            )}
                            {showVectorRetry && !isOwner && (
                              <p className="text-[10px] text-amber-700/80 mt-1">
                                Only the run creator can retry search indexing.
                              </p>
                            )}
                          </div>
                        );
                      })()}
                      {readiness && (
                        <div className={`rounded-md px-2.5 py-1.5 ${
                          readiness.invalid
                            ? 'bg-red-500/10 border border-red-500/25'
                            : bothReady
                              ? 'bg-emerald-500/10 border border-emerald-500/25'
                              : kbStatus.knowledge_published
                                ? 'bg-amber-500/10 border border-amber-500/25'
                                : 'bg-[#25262A] border border-white/10'
                        }`}>
                          <p className={`text-[11px] font-medium leading-snug ${
                            readiness.invalid
                              ? 'text-red-400'
                              : bothReady
                                ? 'text-emerald-400'
                                : kbStatus.knowledge_published
                                  ? 'text-amber-300'
                                  : 'text-gray-300'
                          }`}>
                            {readiness.title}
                            {readiness.detail ? (
                              <span className="font-normal text-gray-400">
                                {' · '}
                                {readiness.detail}
                              </span>
                            ) : null}
                          </p>
                        </div>
                      )}
                      {(kbStatus.total_records > 0 || kbStatus.next_steps?.length > 0) && (
                        <details className="group bg-[#25262A] rounded-lg flex-shrink-0 overflow-hidden">
                          <summary className="flex items-center justify-between px-3 py-2.5 cursor-pointer list-none select-none">
                            <div className="flex items-center gap-2">
                              <span className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${
                                bothReady
                                  ? (withWarnings ? 'bg-amber-400' : 'bg-emerald-400')
                                  : kbStatus.knowledge_published
                                    ? 'bg-amber-400'
                                    : 'bg-gray-500'
                              }`} />
                              <span className="text-[11px] font-medium text-gray-200">
                                {readiness?.invalid
                                  ? 'Invalid readiness state'
                                  : readiness?.key === 'ready'
                                    ? (withWarnings ? 'Knowledge & search ready (warnings)' : 'Knowledge & search ready')
                                    : readiness?.key === 'published_search_pending'
                                      ? 'Knowledge published · search pending'
                                      : (readiness?.title || 'Knowledge setup')}
                              </span>
                              {kbStatus.total_records > 0 && (
                                <span className="text-[10px] text-gray-500">· {kbStatus.total_records.toLocaleString()} records</span>
                              )}
                            </div>
                            <ChevronDown className="w-3 h-3 text-gray-500 transition-transform group-open:rotate-180" />
                          </summary>
                          <div className="px-3 pb-3 flex flex-col gap-2.5 border-t border-white/5 pt-2.5">
                            {kbStatus.next_steps?.length > 0 && (
                              <>
                                <p className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide">What you can do now</p>
                                <ul className="flex flex-col gap-1.5">
                                  {kbStatus.next_steps.map((s, i) => (
                                    <li key={i} className="text-[11px] text-gray-300 flex items-start gap-2">
                                      <span className="mt-[3px] w-1 h-1 rounded-full bg-[#8E51FF] flex-shrink-0" />
                                      <span>{s}</span>
                                    </li>
                                  ))}
                                </ul>
                              </>
                            )}
                          </div>
                        </details>
                      )}
                      <div className="flex items-center justify-between flex-shrink-0">
                        <p className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide">Tables</p>
                        <button
                          type="button"
                          disabled={!connection?.id}
                          onClick={() => {
                            if (!connection?.id) return;
                            window.open(
                              `/graph-network?connection_id=${connection.id}`,
                              'network-graph',
                              [
                                'popup=yes',
                                `width=${Math.min(1400, Math.max(960, window.screen.availWidth - 80))}`,
                                `height=${Math.min(900, Math.max(700, window.screen.availHeight - 80))}`,
                                `left=${Math.max(0, Math.round((window.screen.availWidth - 1400) / 2))}`,
                                `top=${Math.max(0, Math.round((window.screen.availHeight - 900) / 2))}`,
                                'menubar=no',
                                'toolbar=no',
                                'location=yes',
                                'status=no',
                                'resizable=yes',
                                'scrollbars=yes',
                              ].join(',')
                            );
                          }}
                          className="text-[10px] text-[#8E51FF] hover:underline disabled:opacity-40 disabled:no-underline"
                        >
                          View network graph
                        </button>
                      </div>
                      <InlineTablePicker
                        connectionId={connection?.id}
                        connectionType={connection?.type}
                        selectedTables={selectedTables}
                        onSelectionChange={setSelectedTables}
                        onKbRefresh={handleKbRetry}
                        kbRunning={kbShowsBuildingProgress(kbStatus) || kbStarting}
                      />
                    </div>
                  );
                })()}
                  </>
                )}
              </>
            )}
          </div>

          {/* Center: chat thread */}
          <div className="flex flex-col flex-1 min-h-0 min-w-0">
            <>
              <div className="flex-1 overflow-y-auto min-h-0 p-4 space-y-4">
                {messages.length === 0 && (
                  <div className="flex flex-col items-center justify-center h-full text-center py-16 gap-3">
                    <div className="w-12 h-12 rounded-full bg-[#8E51FF]/10 flex items-center justify-center mb-1">
                      <Sparkles className="w-6 h-6 text-[#8E51FF]" />
                    </div>
                    <p className="text-base font-semibold text-gray-800">
                      Hello, I'm Ally
                      {user?.company_id ? ` from ${user.company_id.charAt(0).toUpperCase() + user.company_id.slice(1).toLowerCase()}` : ''}!
                    </p>
                    {user?.name && (
                      <p className="text-sm text-gray-500">
                        Welcome back, <span className="font-medium text-gray-700 capitalize">{user.name}</span>. What would you like to explore today?
                      </p>
                    )}
                  </div>
                )}
                {messages.map(renderMessage)}
                <div ref={chatEndRef} />
              </div>

              {/* Input pinned to bottom */}
              <div className="flex-shrink-0 p-4 border-t border-gray-200 flex gap-2 items-end">
                <textarea
                  value={inputText}
                  onChange={e => setInputText(e.target.value)}
                  onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); handleSubmit(); } }}
                  placeholder={
                    isDocumentConnection(connection)
                      ? ((documentIngest?.status ?? connection.ingest_status) === 'completed'
                        ? ((documentIngest?.files?.length > 1)
                          ? 'Ask about these documents… (Enter to send)'
                          : 'Ask about this document… (Enter to send)')
                        : 'Wait until document ingest completes…')
                      : connection ? 'Ask a question or manage tables… (Enter to send)' : 'Select a connection first…'
                  }
                  rows={2}
                  disabled={
                    submitting
                    || !connection
                    || !!mavenRestriction
                    || (isDocumentConnection(connection)
                      && !isDocumentIngestComplete({
                        ...connection,
                        ingest_status: documentIngest?.status ?? connection.ingest_status,
                      }))
                  }
                  className="flex-1 border border-gray-300 rounded-xl px-4 py-2.5 text-sm focus:outline-none focus:ring-1 focus:ring-[#8E51FF] resize-none disabled:bg-gray-50 disabled:text-gray-400" />
                <button
                  onClick={handleSubmit}
                  disabled={
                    submitting
                    || !connection
                    || !inputText.trim()
                    || !!mavenRestriction
                    || (isDocumentConnection(connection)
                      && !isDocumentIngestComplete({
                        ...connection,
                        ingest_status: documentIngest?.status ?? connection.ingest_status,
                      }))
                  }
                  className="flex items-center justify-center w-10 h-10 bg-[#8E51FF] text-white rounded-xl hover:bg-[#7c3aed] disabled:opacity-50 transition-colors flex-shrink-0">
                  {submitting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
                </button>
              </div>
            </>
          </div>

        </div>
      )}

      {/* KB human-action modal — near-fullscreen overlay */}
      {kbActionModalOpen && kbNeedsHumanAction(kbStatus) && createPortal(
        <>
          {/* Backdrop */}
          <div className="fixed inset-0 z-[200000] bg-black/40 backdrop-blur-sm" />
          {/* Modal */}
          <div className="fixed inset-0 z-[200001] flex flex-col bg-[#1a1b1e] overflow-hidden">
          {/* Modal header */}
          <div className="shrink-0 flex items-center justify-between px-6 py-4 border-b border-white/10 bg-[#25262A]">
            <div className="flex items-center gap-3">
              {kbIsFinalReview(kbStatus)
                ? <ShieldCheck className="w-5 h-5 text-amber-400" />
                : <AlertCircle className="w-5 h-5 text-amber-400" />}
              <div>
                <p className="text-sm font-semibold text-white">
                  {kbIsFinalReview(kbStatus)
                    ? (isDdlUpdateMode(kbStatus.mode)
                      ? 'Review updated or invalidated knowledge'
                      : 'Final review & publication')
                    : kbStatus.workflow_state === WORKFLOW_STATES.SEMANTIC_CLARIFICATION
                      ? 'Semantic clarification'
                      : (isDdlUpdateMode(kbStatus.mode)
                        ? 'Relationship review required'
                        : 'Join clarification')}
                </p>
                <p className="text-[11px] text-gray-400 mt-0.5">
                  {kbIsFinalReview(kbStatus)
                    ? (isDdlUpdateMode(kbStatus.mode)
                      ? 'Stale items need review again; unaffected approvals stay preserved.'
                      : 'Approve recommended records or select which ones to publish.')
                    : 'Answer every blocking question to continue the pipeline.'}
                </p>
              </div>
            </div>
            <div className="flex items-center gap-2">
              {kbIsFinalReview(kbStatus)
                && canCancelKbRun(kbStatus, user, { isAdmin: isAdminUser })
                && !(kbCancelling || isCancellingState(kbStatus)) && (
                <button
                  type="button"
                  onClick={handleKbCancel}
                  className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-white/15 text-gray-300 hover:bg-white/10 text-[11px] font-medium transition-colors"
                >
                  <X className="w-3 h-3" />
                  Cancel run
                </button>
              )}
              <button
                onClick={() => setKbActionModalOpen(false)}
                className="p-2 rounded-lg hover:bg-white/10 text-gray-400 hover:text-white transition-colors"
                title="Close">
                <X className="w-5 h-5" />
              </button>
            </div>
          </div>

          {isDdlUpdateMode(kbStatus?.mode) && (
            <div className="shrink-0 px-6 py-2.5 border-b border-amber-500/20 bg-amber-500/10">
              <p className="text-[11px] text-amber-200/90 leading-snug">{SCHEMA_IMPACT_BANNER}</p>
            </div>
          )}

          {/* Pipeline status strip */}
          {!kbIsFinalReview(kbStatus) && (
            <div className="shrink-0 px-6 py-3 border-b border-white/10 bg-[#1f2024] flex items-center gap-4">
              <div className="flex items-center gap-2 min-w-0 flex-1">
                <Loader2 className="w-3.5 h-3.5 text-[#8E51FF] animate-spin shrink-0" />
                <p className="text-xs text-gray-400 truncate">
                  {kbStatus?.label ?? WORKFLOW_STATE_LABELS?.[kbStatus?.workflow_state] ?? 'Pipeline paused'}
                </p>
              </div>
              {(kbStatus?.progress_percent != null || kbStatus?.percent != null) && (() => {
                const pct = kbStatus.progress_percent ?? kbStatus.percent ?? 0;
                return (
                  <div className="flex items-center gap-2 shrink-0">
                    <div className="w-24 bg-white/10 rounded-full h-1.5 overflow-hidden">
                      <div className="h-full bg-[#8E51FF] rounded-full transition-all duration-700" style={{ width: `${pct}%` }} />
                    </div>
                    <span className="text-[11px] font-medium text-[#8E51FF] w-8 text-right">{pct}%</span>
                  </div>
                );
              })()}
              {kbStatus?.progress_step != null && kbStatus?.progress_total_steps != null && (
                <span className="text-[11px] text-gray-400 shrink-0">
                  Step {kbStatus.progress_step}/{kbStatus.progress_total_steps}
                </span>
              )}
              {canCancelKbRun(kbStatus, user, { isAdmin: isAdminUser })
                && !(kbCancelling || isCancellingState(kbStatus)) && (
                <button
                  type="button"
                  onClick={handleKbCancel}
                  className="shrink-0 flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-white/15 text-gray-300 hover:bg-white/10 text-[11px] font-medium transition-colors"
                >
                  <X className="w-3 h-3" />
                  Cancel run
                </button>
              )}
            </div>
          )}

          {/* Scrollable body */}
          <div className="flex-1 min-h-0 overflow-y-auto">
            <div className="h-full flex flex-col">
              {kbIsFinalReview(kbStatus) ? (
                <FinalReviewPanel
                  groups={finalReviewGroups}
                  loading={finalReviewLoading}
                  loadingMessage={finalReviewStatusMessage}
                  publishing={finalReviewPublishing}
                  error={finalReviewError}
                  runStatus={kbStatus}
                  connection={connection}
                  reviewSummary={finalReviewSummary}
                  reviewBatch={finalReviewBatch}
                  canAct={isKbRunOwner(kbStatus, user)
                    && !(kbCancelling || isCancellingState(kbStatus) || isCancelledState(kbStatus))}
                  ownershipMessage="Only the user who started this pipeline run can submit final decisions."
                  onSubmitDecisions={handleReviewSubmit}
                  onRefreshReview={
                    kbRunId
                      ? () => loadFinalReview(kbRunId, { refresh: true })
                      : undefined
                  }
                  onLoadReviewBatch={
                    kbRunId
                      ? (index) => loadFinalReview(kbRunId, {
                        batch_index: index,
                        prefetchAllBatches: false,
                      })
                      : undefined
                  }
                />
              ) : (
                <Gate1ClarificationPanel
                  questions={gateQuestions}
                  loading={gateLoading}
                  onSubmit={handleGateSubmit}
                  submitting={gateSubmitting}
                  error={gateError || (!isKbRunOwner(kbStatus, user)
                    ? 'Only the user who started this run can submit answers.'
                    : (kbCancelling || isCancellingState(kbStatus)
                      ? 'This run is being cancelled. Actions are locked.'
                      : null))}
                  gate={kbStatus.workflow_state}
                  disabled={!isKbRunOwner(kbStatus, user)
                    || kbCancelling
                    || isCancellingState(kbStatus)
                    || isCancelledState(kbStatus)}
                />
              )}
            </div>
          </div>
          </div>
        </>,
        document.body,
      )}

      {/* Cancel KB run confirmation */}
      {kbCancelConfirmOpen && createPortal(
        <div
          className="fixed inset-0 z-[200010] flex items-center justify-center bg-black/50 backdrop-blur-sm p-4"
          onClick={() => !kbCancelling && setKbCancelConfirmOpen(false)}
        >
          <div
            className="bg-white rounded-2xl shadow-2xl w-full max-w-sm p-6"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-labelledby="kb-cancel-confirm-title"
          >
            <div className="flex items-start gap-3 mb-5">
              <div className="w-9 h-9 rounded-full bg-amber-100 flex items-center justify-center flex-shrink-0">
                <AlertTriangle className="w-5 h-5 text-amber-500" />
              </div>
              <div>
                <p id="kb-cancel-confirm-title" className="text-sm font-semibold text-gray-900 mb-1">
                  Cancel knowledge base build?
                </p>
                <p className="text-sm text-gray-600 leading-relaxed">
                  Stop this knowledge base build? Progress will be lost. Your previously published knowledge base stays unchanged.
                </p>
              </div>
            </div>
            <div className="flex gap-2 justify-end">
              <button
                type="button"
                onClick={() => setKbCancelConfirmOpen(false)}
                disabled={kbCancelling}
                className="px-4 py-2 rounded-lg text-sm font-medium text-gray-600 hover:bg-gray-100 transition-colors disabled:opacity-50"
              >
                Keep building
              </button>
              <button
                type="button"
                onClick={handleKbCancelConfirm}
                disabled={kbCancelling}
                className="px-4 py-2 rounded-lg bg-amber-500 text-white text-sm font-medium hover:bg-amber-600 transition-colors disabled:opacity-50"
              >
                {kbCancelling ? 'Cancelling…' : 'Stop build'}
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}

      {/* Priority selection before POST /kb/runs */}
      {kbStartConfirmOpen && createPortal(
        <div
          className="fixed inset-0 z-[200010] flex items-center justify-center bg-black/60 backdrop-blur-sm p-4"
          onClick={() => !kbStarting && setKbStartConfirmOpen(false)}
        >
          <div
            className="bg-[#1f2024] border border-[#383838] rounded-2xl shadow-2xl w-full max-w-sm p-6"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-labelledby="kb-start-priority-title"
          >
            <div className="flex items-start gap-3 mb-5">
              <div className="w-9 h-9 rounded-full bg-[#8E51FF]/15 border border-[#8E51FF]/25 flex items-center justify-center flex-shrink-0">
                <Brain className="w-4 h-4 text-[#8E51FF]" />
              </div>
              <div>
                <p id="kb-start-priority-title" className="text-sm font-semibold text-white mb-1">
                  Start knowledge base run
                </p>
                <p className="text-sm text-gray-400 leading-relaxed">
                  Choose queue priority before starting. Higher numbers are picked first when multiple runs wait.
                </p>
              </div>
            </div>
            <div className="mb-5 rounded-xl border border-[#383838] bg-[#15161A] px-3 py-3">
              <KbPriorityControl
                tone="dark"
                value={kbCreatePriority}
                onChange={setKbCreatePriority}
                disabled={kbStarting}
              />
              <p className="text-[11px] text-gray-500 mt-2.5">
                0–2 Low · 3–6 Normal (default {KB_PRIORITY_DEFAULT}) · 7–10 High
              </p>
            </div>
            <div className="flex gap-2 justify-end">
              <button
                type="button"
                onClick={() => setKbStartConfirmOpen(false)}
                disabled={kbStarting}
                className="px-4 py-2 rounded-lg text-sm font-medium text-gray-300 bg-[#25262A] border border-[#383838] hover:bg-[#2d2f34] transition-colors disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => handleKbRetry({
                  priorityConfirmed: true,
                  priority: kbCreatePriority,
                })}
                disabled={kbStarting || !!mavenRestriction}
                className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-[#8E51FF] hover:bg-[#7c3aed] text-white text-sm font-medium transition-colors disabled:opacity-50"
              >
                {kbStarting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
                {kbStarting
                  ? (kbStatus?.setup_phase === KB_SETUP_PHASES.PREFLIGHT
                    ? 'Verifying…'
                    : kbStatus?.setup_phase === KB_SETUP_PHASES.QUEUEING
                      ? 'Creating run…'
                      : 'Starting…')
                  : 'Start run'}
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
};

export { QueryInsightsPanel };
export default AdminQueryPlayground;
