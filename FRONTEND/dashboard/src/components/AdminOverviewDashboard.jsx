import React, { useState, useMemo, useRef, useEffect } from 'react';
import {
  RefreshCw, Users, CheckCircle, Clock, BookOpen, FileCheck,
  ChevronDown, ChevronRight, Check, X, Search,
  AlertTriangle, Info, MessageSquare, Database, Loader,
} from 'lucide-react';
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer,
} from 'recharts';
import {
  useGetKnowledgeHealthOverviewQuery,
  useGetKnowledgeHealthFeedbackQuery,
  useReviewFeedbackMutation,
  useRegenerateFeedbackMutation,
} from '../store/api/adminKnowledgeHealthApi';
import '../styles/darkThemePurple.css';

// ─── Constants ───────────────────────────────────────────────────────────────

const LEVEL_COLOR = { low: '#EF4444', medium: '#F59E0B', high: '#10B981' };

const PRIORITY_STYLE = {
  high:   { bg: 'rgba(239,68,68,0.15)',  text: '#F87171', border: 'rgba(239,68,68,0.35)'  },
  medium: { bg: 'rgba(245,158,11,0.15)', text: '#FBBF24', border: 'rgba(245,158,11,0.35)' },
  low:    { bg: 'rgba(59,130,246,0.15)', text: '#60A5FA', border: 'rgba(59,130,246,0.35)' },
};

const STATUS_STYLE = {
  pending:  { bg: 'rgba(245,158,11,0.12)', text: '#FBBF24', border: 'rgba(245,158,11,0.3)' },
  accepted: { bg: 'rgba(16,185,129,0.12)', text: '#34d399',  border: 'rgba(16,185,129,0.3)' },
  declined: { bg: 'rgba(239,68,68,0.12)',  text: '#f87171',  border: 'rgba(239,68,68,0.3)'  },
};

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

// ─── Non-data (company-knowledge) feedback helpers ───────────────────────────
// Non-data items are corrections to company knowledge (terminology, definitions,
// policies) rather than SQL. There is no dedicated category field on the API, so
// we detect them heuristically (see FRONTEND_HANDBOOK.md §2):
//   - relevance_score is present (admin queue only), OR
//   - review_notes starts with [non_data] (admin queue only), OR
//   - no original_sql/proposed_sql but a rule_text is present.
const _hasText = (v) => typeof v === 'string' && v.trim().length > 0;

const isNonDataItem = (item) => {
  if (!item) return false;
  if (item.relevance_score != null) return true;
  if (typeof item.review_notes === 'string' && item.review_notes.trim().startsWith('[non_data]')) return true;
  const noSql = item.original_sql == null && item.proposed_sql == null;
  return noSql && _hasText(item.rule_text);
};

// Colour buckets for the 0..100 relevance score badge.
const RELEVANCE_STYLE = (score) => {
  const v = Number(score);
  if (v >= 80) return { bg: 'rgba(16,185,129,0.15)', text: '#34d399', border: 'rgba(16,185,129,0.4)' };
  if (v >= 65) return { bg: 'rgba(245,158,11,0.15)', text: '#FBBF24', border: 'rgba(245,158,11,0.4)' };
  return { bg: 'rgba(59,130,246,0.15)', text: '#60A5FA', border: 'rgba(59,130,246,0.35)' };
};

// ─── SQL pretty-printer ──────────────────────────────────────────────────────
// Tiny in-house formatter — no external dep. Breaks the SQL onto multiple lines
// at every top-level clause keyword and at each top-level comma in projection
// lists, preserves contents inside parentheses / quoted identifiers / strings.
// Good enough for read-only display in the feedback queue (cards + drawer).
const formatSQL = (sql) => {
  if (!sql) return '';
  // Collapse existing whitespace so re-formatting is deterministic.
  let s = String(sql).replace(/\s+/g, ' ').trim();
  const TOP_KW =
    '(SELECT DISTINCT|SELECT|FROM|LEFT\\s+OUTER\\s+JOIN|RIGHT\\s+OUTER\\s+JOIN|FULL\\s+OUTER\\s+JOIN|LEFT\\s+JOIN|RIGHT\\s+JOIN|INNER\\s+JOIN|CROSS\\s+JOIN|JOIN|WHERE|GROUP\\s+BY|HAVING|ORDER\\s+BY|LIMIT|OFFSET|UNION\\s+ALL|UNION|EXCEPT|INTERSECT|WITH|ON)';
  // Break BEFORE each top-level keyword.
  s = s.replace(new RegExp('\\s+' + TOP_KW + '\\b', 'gi'), '\n$1');
  // Break top-level commas (not inside parens or quoted identifiers).
  const out = [];
  let depth = 0, inStr = false, strCh = '', buf = '';
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (inStr) {
      if (ch === strCh) inStr = false;
      buf += ch; continue;
    }
    if (ch === "'" || ch === '"' || ch === '`') { inStr = true; strCh = ch; buf += ch; continue; }
    if (ch === '(') depth++;
    else if (ch === ')') depth--;
    if (ch === ',' && depth === 0) { buf += ','; out.push(buf); buf = ''; continue; }
    buf += ch;
  }
  if (buf) out.push(buf);
  s = out.map((line) => line.trim()).join('\n');
  // Light indent: lines starting with ON / AND / OR get 2-space prefix.
  return s.split('\n').map((l) => {
    const t = l.trim();
    if (!t) return null;
    if (/^(ON|AND|OR)\b/i.test(t)) return '  ' + t;
    return t;
  }).filter(Boolean).join('\n');
};

// ─── Loading skeleton ─────────────────────────────────────────────────────────

const Skeleton = ({ h = 'h-4', w = 'w-full', className = '' }) => (
  <div className={`rounded animate-pulse ${h} ${w} ${className}`}
    style={{ background: 'var(--skeleton-bg)' }} />
);

// ─── Summary Cards ────────────────────────────────────────────────────────────

const SummaryCard = ({ icon: Icon, label, value, color, loading }) => (
  <div className="rounded-xl p-4 flex items-center gap-3"
    style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
    <div className="w-9 h-9 rounded-lg flex items-center justify-center flex-shrink-0"
      style={{ background: `${color}20` }}>
      <Icon size={16} style={{ color }} />
    </div>
    <div className="min-w-0">
      <div className="text-xs" style={{ color: 'var(--muted-text)' }}>{label}</div>
      {loading
        ? <Skeleton h="h-5" w="w-12" className="mt-1" />
        : <div className="text-lg font-bold leading-tight" style={{ color: 'var(--primary-text)' }}>{value ?? '—'}</div>
      }
    </div>
  </div>
);

// ─── Quality Card ─────────────────────────────────────────────────────────────

const scoreColor = (s) => s >= 80 ? '#10B981' : s >= 50 ? '#F59E0B' : '#EF4444';

// Mini semicircle arc: cx=45 cy=46 r=36, spans (9,46)→(81,46), arc length = π*36
const MINI_ARC_LEN = Math.PI * 36;
const MINI_ARC_D   = 'M 9 46 A 36 36 0 0 1 81 46';

const QualityBar = ({ title, score = 0, level = 'low', detail, numerator, denominator, breakdown = [], loading }) => {
  const color = LEVEL_COLOR[level] ?? '#6B7280';
  const pct   = Math.round(Math.min(1, Math.max(0, score)) * 100);

  const [ready,      setReady]      = useState(false);
  const [displayPct, setDisplayPct] = useState(0);

  useEffect(() => {
    if (loading) { setReady(false); setDisplayPct(0); return; }
    const t = setTimeout(() => {
      setReady(true);
      const duration = 800;
      const start = performance.now();
      const tick = (now) => {
        const elapsed  = now - start;
        const progress = Math.min(elapsed / duration, 1);
        const eased    = 1 - Math.pow(1 - progress, 3);
        setDisplayPct(Math.round(eased * pct));
        if (progress < 1) requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    }, 150);
    return () => clearTimeout(t);
  }, [pct, loading]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className="rounded-2xl p-5 flex flex-col gap-4 h-full"
      style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>

      {/* Top row: title + mini arc gauge */}
      <div className="flex items-start justify-between gap-4">

        {/* Left: title + ratio */}
        <div className="min-w-0 pt-1">
          <div className="flex items-center gap-1.5">
            <span className="text-base font-semibold" style={{ color: 'var(--primary-text)' }}>{title}</span>
            {detail && (
              <div className="relative group flex-shrink-0">
                <Info size={13} style={{ color: 'var(--muted-text)' }} className="cursor-pointer" />
                <div className="absolute left-0 top-5 z-20 hidden group-hover:block w-64 rounded-xl p-3 text-xs leading-relaxed shadow-2xl"
                  style={{ background: 'var(--secondary-bg)', border: '1px solid var(--border-color)', color: 'var(--secondary-text)' }}>
                  {detail}
                </div>
              </div>
            )}
          </div>
          {numerator != null && denominator != null && (
            <p className="text-sm mt-1" style={{ color: 'var(--muted-text)' }}>
              <span style={{ color: 'var(--secondary-text)', fontWeight: 600 }}>{numerator}</span>
              {' / '}{denominator}
            </p>
          )}
        </div>

        {/* Right: mini semicircle + % + badge */}
        <div className="flex-shrink-0 flex flex-col items-center">
          {loading ? (
            <Skeleton h="h-10" w="w-20" className="rounded-xl" />
          ) : (
            <>
              <svg viewBox="0 0 90 50" width="88" height="48">
                <path d={MINI_ARC_D} fill="none" stroke="#2d3748" strokeWidth="8" strokeLinecap="round" />
                <path d={MINI_ARC_D} fill="none" stroke={color} strokeWidth="8" strokeLinecap="round"
                  strokeDasharray={MINI_ARC_LEN}
                  strokeDashoffset={ready ? MINI_ARC_LEN * (1 - pct / 100) : MINI_ARC_LEN}
                  style={{ transition: 'stroke-dashoffset 0.9s cubic-bezier(0.25, 1, 0.5, 1)' }}
                />
              </svg>
              <div className="text-2xl font-bold tabular-nums -mt-1 leading-none" style={{ color }}>{displayPct}%</div>
              <div className="text-xs font-semibold mt-1.5 px-2 py-0.5 rounded"
                style={{ background: `${color}22`, color }}>
                {level}
              </div>
            </>
          )}
        </div>
      </div>

      {/* Breakdown legend */}
      {!loading && breakdown.length > 0 && (
        <div className="flex flex-col gap-2.5 pt-3 border-t mt-auto" style={{ borderColor: 'var(--border-color)' }}>
          <span className="text-xs font-semibold uppercase tracking-wide" style={{ color: 'var(--muted-text)' }}>Breakdown</span>
          {breakdown.map((b) => {
            const bc = scoreColor(b.score ?? 0);
            return (
              <div key={b.key} className="flex items-center justify-between gap-3">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="w-2 h-2 rounded-full flex-shrink-0" style={{ background: bc }} />
                  <span className="text-sm truncate" style={{ color: 'var(--secondary-text)' }} title={b.label}>
                    {b.label}
                  </span>
                </div>
                <div className="flex items-center gap-2.5 flex-shrink-0">
                  {b.numerator != null && b.denominator != null && (
                    <span className="text-sm tabular-nums" style={{ color: 'var(--muted-text)' }}>
                      {b.numerator}/{b.denominator}
                    </span>
                  )}
                  <span className="text-sm font-bold tabular-nums w-10 text-right" style={{ color: bc }}>
                    {b.score ?? 0}%
                  </span>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {loading && (
        <div className="flex flex-col gap-2.5 pt-3 border-t" style={{ borderColor: 'var(--border-color)' }}>
          <Skeleton h="h-4" w="w-20" />
          <Skeleton h="h-4" /><Skeleton h="h-4" /><Skeleton h="h-4" />
        </div>
      )}
    </div>
  );
};

// ─── Chart Tooltip ────────────────────────────────────────────────────────────

const ChartTooltip = ({ active, payload, label }) => {
  if (!active || !payload?.length) return null;
  return (
    <div className="rounded-lg px-3 py-2 text-xs shadow-lg"
      style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)' }}>
      <p className="mb-1 font-semibold">{label}</p>
      {payload.map((p) => (
        <p key={p.dataKey} style={{ color: p.color }}>{p.name}: {p.value}%</p>
      ))}
    </div>
  );
};

// ─── SQL Block ────────────────────────────────────────────────────────────────

const SQL_VARIANTS = {
  default: { bg: '#0d0e11',                         color: '#a5b4fc', border: 'var(--border-color)' },
  red:     { bg: 'rgba(239,68,68,0.07)',             color: '#fca5a5', border: 'rgba(239,68,68,0.35)' },
  green:   { bg: 'rgba(16,185,129,0.07)',            color: '#6ee7b7', border: 'rgba(16,185,129,0.35)' },
};

const SQLBlock = ({ code, label, labelColor, variant = 'default', maxHeight = 240, format = true }) => {
  const v = SQL_VARIANTS[variant] ?? SQL_VARIANTS.default;
  const display = code ? (format ? formatSQL(code) : code) : '';
  return (
    <div className="flex flex-col gap-1">
      {label && (
        <span className="text-xs font-semibold" style={{ color: labelColor ?? 'var(--muted-text)' }}>
          {label}
        </span>
      )}
      <pre className="text-xs rounded-lg p-3 overflow-auto leading-relaxed"
        style={{
          background: v.bg,
          border: `1px solid ${v.border}`,
          color: v.color,
          fontFamily: "'Fira Code', 'JetBrains Mono', monospace",
          whiteSpace: 'pre',
          wordBreak: 'normal',
          maxHeight,
          tabSize: 2,
        }}>
        {display || '—'}
      </pre>
    </div>
  );
};

// ─── Assumptions block (always visible on SQL candidates) ────────────────────

const AssumptionsBlock = ({ assumptions }) => {
  const items = Array.isArray(assumptions) ? assumptions.filter((a) => typeof a === 'string' && a.trim()) : [];
  return (
    <div
      className="mt-2 rounded-md p-2.5"
      style={{
        background: 'rgba(245,158,11,0.06)',
        border: '1px solid rgba(245,158,11,0.28)',
      }}
    >
      <div
        className="text-[11px] font-semibold uppercase tracking-wide mb-1.5"
        style={{ color: '#FBBF24' }}
      >
        Assumptions
      </div>
      {items.length > 0 ? (
        <ul className="list-disc pl-4 space-y-1 text-[12px] leading-snug" style={{ color: 'var(--secondary-text)' }}>
          {items.map((a, i) => (
            <li key={i}>{a}</li>
          ))}
        </ul>
      ) : (
        <div className="text-[12px] leading-snug flex items-start gap-1.5" style={{ color: '#FBBF24' }}>
          <AlertTriangle size={12} className="mt-0.5 shrink-0" />
          <span>No assumptions declared — review SQL carefully</span>
        </div>
      )}
    </div>
  );
};

// ─── Review Modal (full detail popup) ────────────────────────────────────────

// Helper: feedback rows now carry proposed_sql as an array of candidate objects
// (REGEN_PLAN.md §3.2). Coerce to a single string for the legacy Review Modal
// textarea — we surface the chosen candidate (or the highest-confidence one).
const _proposedSqlAsString = (raw, acceptedIdx) => {
  if (raw == null || raw === '') return '';
  if (typeof raw === 'string') return raw;
  if (!Array.isArray(raw)) return '';
  if (typeof acceptedIdx === 'number' && raw[acceptedIdx]?.sql) return raw[acceptedIdx].sql;
  const first = raw[0];
  if (first && typeof first === 'object') return first.sql || '';
  if (typeof first === 'string') return first;
  return '';
};

const ReviewModal = ({ item, onClose, onSubmit, isSubmitting, onRegenerate, isRegenerating }) => {
  const candidates = useMemo(() => (Array.isArray(item?.proposed_sql) ? item.proposed_sql : []), [item]);
  const [selectedIdx, setSelectedIdx] = useState(item?.accepted_sql_index ?? null);
  const [ruleText,    setRuleText]    = useState(item?.rule_text ?? '');
  const [notes,       setNotes]       = useState('');
  const [assistantOpen, setAssistantOpen] = useState(false);
  // Map<idx, {editing: bool, value: string}> — per-candidate admin edit state.
  // Edit values pre-populate from the candidate's current SQL when opened, so
  // admins start from the LLM output and tweak from there.
  const [edits, setEdits] = useState({});

  useEffect(() => {
    setSelectedIdx(item?.accepted_sql_index ?? null);
    setRuleText(item?.rule_text ?? '');
    setNotes('');
    setEdits({});
  }, [item]);

  const _origSql = (idx) => (candidates[idx]?.sql || '');
  const _isEditing = (idx) => Boolean(edits[idx]?.editing);
  // Buffer value persists across Done — only Reset wipes it. So dirty check
  // compares buffer vs server, regardless of editing flag.
  const _editValue = (idx) => (edits[idx]?.value !== undefined ? edits[idx].value : _origSql(idx));
  const _isDirty = (idx) => (edits[idx]?.value !== undefined) && (edits[idx].value.trim() !== _origSql(idx).trim()) && edits[idx].value.trim().length > 0;
  const _toggleEdit = (idx) => {
    const wasEditing = _isEditing(idx);
    setEdits((p) => ({
      ...p,
      [idx]: { editing: !(p[idx]?.editing), value: p[idx]?.value ?? _origSql(idx) },
    }));
    const fid = item?.feedback_id;
    if (wasEditing) {
      console.log(`[EDIT DONE] feedback_id=${fid} candidate=${idx} dirty=${_isDirty(idx)} length=${_editValue(idx).length}`);
    } else {
      console.log(`[EDIT START] feedback_id=${fid} candidate=${idx} original_length=${_origSql(idx).length}`);
    }
  };
  const _setEditValue = (idx, value) => setEdits((p) => ({
    ...p,
    [idx]: { editing: true, value },
  }));
  const _resetEdit = (idx) => {
    setEdits((p) => {
      const next = { ...p };
      delete next[idx];
      return next;
    });
    console.log(`[EDIT RESET] feedback_id=${item?.feedback_id} candidate=${idx} reverted to LLM SQL`);
  };

  if (!item) return null;

  const priorityStyle = PRIORITY_STYLE[item.priority?.toLowerCase()] ?? PRIORITY_STYLE.medium;
  const statusStyle   = STATUS_STYLE[item.review_status]              ?? STATUS_STYLE.pending;
  const isPending     = item.review_status === 'pending';
  const regenStatus   = item.regeneration_status;
  const regenInFlight = regenStatus === 'pending' || regenStatus === 'running';
  const nonData       = isNonDataItem(item);

  const submit = (decision) => {
    const payload = {
      feedback_id:  item.feedback_id,
      decision,
      rule_text:    ruleText.trim()    || undefined,
      review_notes: notes.trim()       || undefined,
    };
    if (decision === 'accept' && candidates.length > 0) {
      payload.selected_sql_index = selectedIdx;
      if (selectedIdx != null && _isDirty(selectedIdx)) {
        payload.edited_sql = _editValue(selectedIdx).trim();
        console.log(
          `[ACCEPT WITH EDIT] feedback_id=${item.feedback_id} ` +
          `candidate=${selectedIdx} edited_length=${payload.edited_sql.length} ` +
          `original_length=${_origSql(selectedIdx).length}`
        );
      } else {
        console.log(
          `[ACCEPT] feedback_id=${item.feedback_id} candidate=${selectedIdx} (no edit)`
        );
      }
    } else if (decision === 'decline') {
      console.log(`[DECLINE] feedback_id=${item.feedback_id}`);
    }
    onSubmit(payload);
  };

  const acceptDisabled =
    isSubmitting
    || regenInFlight
    || (candidates.length > 0 && (selectedIdx == null || selectedIdx < 0 || selectedIdx >= candidates.length));

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      {/* Backdrop */}
      <div className="fixed inset-0 bg-black/70 backdrop-blur-sm" onClick={onClose} />

      {/* Modal */}
      <div className="relative w-full max-w-2xl max-h-[90vh] flex flex-col rounded-2xl shadow-2xl overflow-hidden"
        style={{ background: 'var(--secondary-bg)', border: '1px solid var(--border-color)' }}>

        {/* Header */}
        <div className="flex-shrink-0 flex items-center justify-between px-5 py-4 border-b"
          style={{ borderColor: 'var(--border-color)' }}>
          <div className="flex items-center gap-3">
            <BookOpen size={16} style={{ color: 'var(--accent-purple-light)' }} />
            <span className="font-semibold text-sm" style={{ color: 'var(--primary-text)' }}>Review Feedback</span>
            <Badge label={item.priority ?? 'medium'} style={priorityStyle} />
            <Badge label={item.review_status ?? 'pending'} style={statusStyle} />
            {nonData && <Badge label="Company knowledge" style={RELEVANCE_STYLE(100)} />}
            {item.relevance_score != null && (
              <Badge label={`Relevance: ${item.relevance_score}%`} style={RELEVANCE_STYLE(item.relevance_score)} />
            )}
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
          <div className="grid grid-cols-3 gap-3">
            <div className="rounded-lg p-3" style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
              <div className="text-xs mb-1" style={{ color: 'var(--muted-text)' }}>Member</div>
              <div className="text-sm font-medium truncate" style={{ color: 'var(--primary-text)' }}>{item.user_name ?? '—'}</div>
              <div className="text-xs mt-0.5 truncate" style={{ color: 'var(--muted-text)' }}>{item.user_email ?? ''}</div>
            </div>
            <div className="rounded-lg p-3" style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
              <div className="text-xs mb-1" style={{ color: 'var(--muted-text)' }}>Connection</div>
              <div className="text-sm font-medium flex items-center gap-1.5 truncate" style={{ color: 'var(--primary-text)' }}>
                <Database size={12} />{item.connection_name ?? '—'}
              </div>
            </div>
            <div className="rounded-lg p-3" style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
              <div className="text-xs mb-1" style={{ color: 'var(--muted-text)' }}>Type</div>
              <div className="text-sm font-medium truncate" style={{ color: 'var(--primary-text)' }}>
                {item.improvement_type ?? item.feedback_type ?? '—'}
              </div>
            </div>
          </div>

          {/* User question */}
          <div>
            <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--secondary-text)' }}>User Question</div>
            <div className="rounded-lg p-3 text-sm leading-relaxed"
              style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)' }}>
              {item.original_query ?? '—'}
            </div>
          </div>

          {/* SQL sections are only relevant for SQL corrections. Non-data
              (company-knowledge) items have no SQL and no regeneration. */}
          {!nonData && (
          <>
          {/* Original SQL — read-only red, auto-formatted */}
          <SQLBlock code={item.original_sql} label="Original SQL — AI's query" labelColor="#fca5a5" variant="red" maxHeight={220} />

          {/* Proposed SQL — N candidates, radio-select, formatted */}
          <div>
            <div className="text-xs font-semibold mb-2 flex items-center gap-2" style={{ color: '#6ee7b7' }}>
              Proposed SQL Candidates
              {regenStatus && (
                <span className="px-1.5 py-0.5 rounded text-[10px] font-medium"
                  style={{ background: 'rgba(255,255,255,0.05)', color: 'var(--muted-text)', border: '1px solid var(--border-color)' }}>
                  {regenStatus}
                </span>
              )}
              {isPending && candidates.length > 0 && (
                <span className="ml-auto font-normal text-[11px]" style={{ color: 'var(--muted-text)' }}>
                  Pick one then click Accept
                </span>
              )}
            </div>

            {regenInFlight ? (
              <div className="rounded-lg p-3 flex items-center gap-2 text-xs"
                style={{ background: 'rgba(245,158,11,0.07)', border: '1px solid rgba(245,158,11,0.25)', color: '#fbbf24' }}>
                <Loader size={13} className="animate-spin" />
                Regenerating SQL candidates… this drawer will refresh automatically.
              </div>
            ) : regenStatus === 'failed' ? (
              <div className="rounded-lg p-3 text-xs flex items-start gap-2 justify-between"
                style={{ background: 'rgba(239,68,68,0.07)', border: '1px solid rgba(239,68,68,0.25)', color: '#f87171' }}>
                <div className="flex items-start gap-2">
                  <AlertTriangle size={13} className="mt-0.5" />
                  <div>
                    <div className="font-semibold mb-0.5">Regeneration failed</div>
                    {item.regeneration_error && (<div className="opacity-80 break-all">{item.regeneration_error}</div>)}
                  </div>
                </div>
                {onRegenerate && (
                  <button
                    onClick={() => onRegenerate(item)}
                    disabled={isRegenerating}
                    className="flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-semibold whitespace-nowrap"
                    style={{ background: 'rgba(142,81,255,0.12)', color: 'var(--accent-purple-light)', border: '1px solid var(--accent-purple-border)' }}>
                    <RefreshCw size={11} /> Retry
                  </button>
                )}
              </div>
            ) : candidates.length > 0 ? (
              <div className="flex flex-col gap-2">
                {candidates.map((cand, idx) => {
                  const cb = CONFIDENCE_BUCKET(cand?.confidence);
                  const checked = selectedIdx === idx;
                  const editing = _isEditing(idx);
                  const dirty = _isDirty(idx);
                  const editedTag = cand?.edited_by_admin;
                  return (
                    <div key={idx}
                      className="rounded-lg p-3 transition-all"
                      style={{
                        background: checked ? 'rgba(16,185,129,0.12)' : 'rgba(16,185,129,0.04)',
                        border: `1px solid ${checked ? 'rgba(16,185,129,0.6)' : 'rgba(16,185,129,0.2)'}`,
                      }}>
                      <div className="flex items-center gap-2 mb-2 flex-wrap">
                        <input
                          type="radio"
                          name={`modal-cand-${item.feedback_id}`}
                          checked={checked}
                          onChange={() => setSelectedIdx(idx)}
                          disabled={!isPending}
                          style={{ accentColor: '#34d399' }}
                        />
                        <span className="text-[11px] font-semibold uppercase tracking-wide cursor-pointer"
                          style={{ color: '#6ee7b7' }}
                          onClick={() => isPending && setSelectedIdx(idx)}>
                          Candidate #{idx + 1}
                        </span>
                        {cand?.strategy && (
                          <span className="text-[10px] px-1.5 py-0.5 rounded"
                            style={{ background: 'rgba(255,255,255,0.06)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
                            {cand.strategy}
                          </span>
                        )}
                        <Badge label={`${cb.label}${typeof cand?.confidence === 'number' ? ' · ' + (cand.confidence * 100).toFixed(0) + '%' : ''}`} style={cb} />
                        {(editedTag || dirty) && (
                          <span className="text-[10px] px-1.5 py-0.5 rounded"
                            style={{ background: 'rgba(142,81,255,0.15)', color: 'var(--accent-purple-light)', border: '1px solid var(--accent-purple-border)' }}>
                            {dirty ? 'edited (unsaved)' : 'edited by admin'}
                          </span>
                        )}
                        {isPending && (
                          <div className="ml-auto flex items-center gap-1">
                            {editing && (
                              <button type="button"
                                onClick={() => _resetEdit(idx)}
                                className="text-[11px] px-2 py-0.5 rounded transition-colors"
                                style={{ background: 'rgba(255,255,255,0.04)', color: 'var(--muted-text)', border: '1px solid var(--border-color)' }}>
                                Reset
                              </button>
                            )}
                            <button type="button"
                              onClick={() => _toggleEdit(idx)}
                              className="text-[11px] px-2 py-0.5 rounded transition-colors"
                              style={{
                                background: editing ? 'rgba(16,185,129,0.15)' : 'rgba(142,81,255,0.10)',
                                color: editing ? '#34d399' : 'var(--accent-purple-light)',
                                border: `1px solid ${editing ? 'rgba(16,185,129,0.4)' : 'var(--accent-purple-border)'}`,
                              }}>
                              {editing ? 'Done' : 'Edit'}
                            </button>
                          </div>
                        )}
                      </div>
                      {editing ? (
                        <textarea
                          value={_editValue(idx)}
                          onChange={(e) => _setEditValue(idx, e.target.value)}
                          onFocus={() => isPending && setSelectedIdx(idx)}
                          spellCheck={false}
                          rows={Math.min(20, Math.max(8, _editValue(idx).split('\n').length))}
                          className="w-full text-xs leading-relaxed rounded p-2 resize-y outline-none"
                          style={{
                            color: '#6ee7b7',
                            fontFamily: "'Fira Code','JetBrains Mono',monospace",
                            whiteSpace: 'pre',
                            background: 'rgba(0,0,0,0.35)',
                            border: '1px solid rgba(142,81,255,0.4)',
                            tabSize: 2,
                          }}
                        />
                      ) : (() => {
                        // Show edit-buffer value when admin has typed something,
                        // otherwise show server SQL. Without this, clicking Done
                        // would visually revert to LLM-generated SQL even though
                        // the edit is preserved in state.
                        const effective = (edits[idx]?.value !== undefined) ? edits[idx].value : (cand?.sql || '');
                        const fmt = effective ? formatSQL(effective) : '';
                        const stub = _isStubSQL(fmt);
                        return (
                          <pre className="text-xs leading-relaxed overflow-auto rounded p-2 cursor-pointer"
                            onClick={() => isPending && setSelectedIdx(idx)}
                            style={{
                              color: '#6ee7b7',
                              fontFamily: "'Fira Code','JetBrains Mono',monospace",
                              whiteSpace: stub ? 'pre-wrap' : 'pre',
                              wordBreak: stub ? 'break-word' : 'normal',
                              maxHeight: 240,
                              background: 'rgba(0,0,0,0.25)',
                              border: '1px solid rgba(16,185,129,0.15)',
                              tabSize: 2,
                            }}>
                            {fmt || '—'}
                          </pre>
                        );
                      })()}
                      <AssumptionsBlock assumptions={cand?.assumptions} />
                      {cand?.rationale && (
                        <div className="text-[12px] mt-1.5 opacity-85" style={{ color: 'var(--secondary-text)' }}>
                          {cand.rationale}
                        </div>
                      )}
                      {cand?.exec_error && (
                        <div className="text-[11px] mt-1.5 flex items-center gap-1" style={{ color: '#f87171' }}>
                          <AlertTriangle size={11} /> {cand.exec_error}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="rounded-lg p-3 text-xs"
                style={{ background: 'var(--card-bg)', border: '1px dashed var(--border-color)', color: 'var(--muted-text)' }}>
                No candidates available
                {regenStatus === 'skipped' && ' — original feedback had no SQL or comment to regenerate from.'}
              </div>
            )}
          </div>
          </>
          )}

          {/* User comment */}
          {item.user_comment && (
            <div>
              <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--secondary-text)' }}>User Comment</div>
              <div className="rounded-lg p-3 text-sm leading-relaxed italic"
                style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--secondary-text)' }}>
                "{item.user_comment}"
              </div>
            </div>
          )}

          {/* Assistant response (collapsible) */}
          {item.assistant_response && (
            <div>
              <button onClick={() => setAssistantOpen((p) => !p)}
                className="flex items-center gap-1.5 text-xs font-semibold mb-1"
                style={{ color: 'var(--secondary-text)' }}>
                {assistantOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                <MessageSquare size={12} /> Assistant Response
              </button>
              {assistantOpen && (
                <div className="rounded-lg p-3 text-xs leading-relaxed"
                  style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--secondary-text)' }}>
                  {item.assistant_response}
                </div>
              )}
            </div>
          )}

          {/* Rule text */}
          <div>
            <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--accent-purple-light)' }}>
              Rule Text
              <span className="ml-1.5 font-normal" style={{ color: 'var(--muted-text)' }}>(editable before accepting)</span>
            </div>
            <textarea
              value={ruleText}
              onChange={(e) => setRuleText(e.target.value)}
              rows={3}
              placeholder="WHEN …, DO …"
              className="w-full rounded-lg p-3 text-sm resize-none outline-none"
              style={{
                background: 'var(--card-bg)', border: '1px solid var(--border-color)',
                color: 'var(--primary-text)', fontFamily: 'inherit',
              }}
              onFocus={(e) => (e.target.style.borderColor = 'var(--accent-purple)')}
              onBlur={(e)  => (e.target.style.borderColor = 'var(--border-color)')}
            />
          </div>

          {/* Review notes */}
          <div>
            <div className="text-xs font-semibold mb-1.5" style={{ color: 'var(--secondary-text)' }}>
              Review Notes <span className="font-normal" style={{ color: 'var(--muted-text)' }}>(optional)</span>
            </div>
            <textarea
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              rows={2}
              placeholder="Add internal notes…"
              className="w-full rounded-lg p-3 text-sm resize-none outline-none"
              style={{
                background: 'var(--card-bg)', border: '1px solid var(--border-color)',
                color: 'var(--primary-text)', fontFamily: 'inherit',
              }}
              onFocus={(e) => (e.target.style.borderColor = 'var(--accent-purple)')}
              onBlur={(e)  => (e.target.style.borderColor = 'var(--border-color)')}
            />
          </div>
        </div>

        {/* Footer */}
        <div className="flex-shrink-0 flex items-center justify-end gap-3 px-5 py-4 border-t"
          style={{ borderColor: 'var(--border-color)' }}>
          <button onClick={onClose} disabled={isSubmitting}
            className="px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-50 mr-auto"
            style={{ background: 'var(--hover-bg)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
            Cancel
          </button>
          {onRegenerate && !nonData && (
            <button
              onClick={() => onRegenerate(item)}
              disabled={isRegenerating || regenInFlight}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-sm font-semibold hover:opacity-90 disabled:opacity-50"
              style={{ background: 'rgba(142,81,255,0.10)', color: 'var(--accent-purple-light)', border: '1px solid var(--accent-purple-border)' }}>
              <RefreshCw size={13} className={isRegenerating ? 'animate-spin' : ''} /> Regenerate
            </button>
          )}
          <button onClick={() => submit('decline')} disabled={isSubmitting}
            className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold hover:opacity-90 disabled:opacity-50"
            style={{ background: 'rgba(239,68,68,0.12)', color: '#f87171', border: '1px solid rgba(239,68,68,0.35)' }}>
            {isSubmitting ? <RefreshCw size={13} className="animate-spin" /> : <X size={13} />} Decline
          </button>
          <button onClick={() => submit('accept')} disabled={acceptDisabled}
            className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold hover:opacity-90 disabled:opacity-50"
            style={{ background: 'rgba(16,185,129,0.15)', color: '#34d399', border: '1px solid rgba(16,185,129,0.4)' }}>
            {isSubmitting ? <RefreshCw size={13} className="animate-spin" /> : <Check size={13} />} Accept
          </button>
        </div>
      </div>
    </div>
  );
};

// ─── Section: Overview ────────────────────────────────────────────────────────

const OverviewSection = ({ onRunAnalysis, isRunning, refetchTrigger }) => {
  const { data, isLoading, isError, refetch } = useGetKnowledgeHealthOverviewQuery(undefined, {
    refetchOnMountOrArgChange: true,
  });

  useEffect(() => {
    if (refetchTrigger > 0) refetch();
  }, [refetchTrigger]); // eslint-disable-line react-hooks/exhaustive-deps

  // ── Summary: map actual backend field names ──
  const summary = data?.summary ?? {};
  const summaryCards = [
    { icon: Users,      label: 'Members',              value: summary.member_count,                  color: '#8E51FF' },
    { icon: CheckCircle,label: 'Feedback Enabled',     value: summary.feedback_enabled_member_count, color: '#10B981' },
    { icon: Clock,      label: 'Pending Review',       value: summary.pending_feedback_count,        color: '#F59E0B' },
    { icon: BookOpen,   label: 'Active Learned Rules', value: summary.active_rule_count,             color: '#3B82F6' },
    { icon: FileCheck,  label: 'Ready Knowledge Files',value: summary.ready_knowledge_file_count,    color: '#84cc16' },
  ];

  // ── Gauges: backend returns an array; find by key; score is 0–100 → divide by 100 for SVG ──
  const gaugeByKey = useMemo(() => {
    const arr = Array.isArray(data?.gauges) ? data.gauges : [];
    return Object.fromEntries(arr.map((g) => [g.key, g]));
  }, [data]);

  // ── Chart: uses `label` for x-axis; scores already 0–100 ──
  const chartData = useMemo(() =>
    (data?.performance_over_time ?? []).map((pt) => ({
      label:            pt.label,
      knowledgeQuality: pt.knowledge_quality ?? 0,
      contextQuality:   pt.context_quality   ?? 0,
      schemaQuality:    pt.schema_quality    ?? 0,
    })),
  [data]);

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex items-center justify-between">
        <h2 className="text-lg font-semibold" style={{ color: 'var(--primary-text)' }}>
          Knowledge Health
        </h2>
        <div className="flex items-center gap-3">
          {data?.last_analyzed_at && (
            <span className="text-xs" style={{ color: 'var(--muted-text)' }}>
              Last analysis:&nbsp;{fmtDate(data.last_analyzed_at)}
            </span>
          )}
          <button onClick={() => { onRunAnalysis(); refetch(); }} disabled={isRunning}
            className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium transition-all duration-200 disabled:opacity-60"
            style={{ background: 'var(--accent-purple)', color: '#fff' }}
            onMouseEnter={(e) => { if (!isRunning) e.currentTarget.style.background = 'var(--accent-purple-dark)'; }}
            onMouseLeave={(e) => { e.currentTarget.style.background = 'var(--accent-purple)'; }}>
            <RefreshCw size={14} className={isRunning ? 'animate-spin' : ''} />
            Run Analysis
          </button>
        </div>
      </div>

      {isError && (
        <div className="rounded-lg px-4 py-3 text-sm flex items-center gap-2"
          style={{ background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.25)', color: '#f87171' }}>
          <AlertTriangle size={14} /> Failed to load overview. <button onClick={refetch} className="underline ml-1">Retry</button>
        </div>
      )}

      {/* Summary cards */}
      <div className="grid grid-cols-5 gap-3">
        {summaryCards.map((c) => (
          <SummaryCard key={c.label} {...c} loading={isLoading} />
        ))}
      </div>

      {/* Quality bars — full-width 3-col row */}
      <div className="grid grid-cols-3 gap-4 items-stretch">
        {['knowledge_quality', 'context_quality', 'schema_quality'].map((key) => {
          const g = gaugeByKey[key] ?? {};
          return (
            <QualityBar
              key={key}
              title={g.label ?? key.replace(/_/g, ' ')}
              score={(g.score ?? 0) / 100}
              level={g.level ?? 'low'}
              detail={g.detail}
              numerator={g.numerator}
              denominator={g.denominator}
              breakdown={g.breakdown ?? []}
              loading={isLoading}
            />
          );
        })}
      </div>

      {/* Performance chart — full width */}
      <div className="rounded-2xl p-5"
        style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
        <div className="mb-1">
          <h3 className="text-sm font-semibold" style={{ color: 'var(--primary-text)' }}>Performance Over Time</h3>
          <p className="text-xs mt-0.5" style={{ color: 'var(--muted-text)' }}>How domain health has changed over time.</p>
        </div>
        {isLoading ? (
          <div className="mt-3 space-y-2"><Skeleton h="h-40" /><Skeleton h="h-4" w="w-40" /></div>
        ) : chartData.length === 0 ? (
          <div className="flex items-center justify-center h-40 text-xs" style={{ color: 'var(--muted-text)' }}>No data yet</div>
        ) : (
          <div className="mt-3" style={{ height: 240 }}>
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={chartData} margin={{ top: 8, right: 24, left: 0, bottom: 12 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#2d2f34" />
                <XAxis dataKey="label"
                  tick={{ fill: '#9ca3af', fontSize: 11 }} axisLine={{ stroke: '#374151' }} tickLine={{ stroke: '#374151' }} />
                <YAxis domain={[0, 100]} tickFormatter={(v) => `${v}%`}
                  tick={{ fill: '#9ca3af', fontSize: 11 }} axisLine={{ stroke: '#374151' }} tickLine={{ stroke: '#374151' }} />
                <Tooltip content={<ChartTooltip />} />
                <Legend verticalAlign="bottom" height={32} iconType="circle"
                  wrapperStyle={{ fontSize: 12, color: '#9ca3af', paddingTop: 6 }} />
                <Line type="monotone" dataKey="knowledgeQuality" name="Knowledge Quality"
                  stroke="#8E51FF" strokeWidth={2.5} dot={{ fill: '#8E51FF', r: 4 }} activeDot={{ r: 6 }} />
                <Line type="monotone" dataKey="contextQuality" name="Context Quality"
                  stroke="#3B82F6" strokeWidth={2.5} dot={{ fill: '#3B82F6', r: 4 }} activeDot={{ r: 6 }} />
                <Line type="monotone" dataKey="schemaQuality" name="Schema Quality"
                  stroke="#84cc16" strokeWidth={2.5} dot={{ fill: '#84cc16', r: 4 }} activeDot={{ r: 6 }} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
      </div>
    </div>
  );
};

// ─── Shared normalise helper ──────────────────────────────────────────────────

const toArray = (data, ...keys) => {
  for (const k of keys) {
    if (Array.isArray(data?.[k])) return data[k];
  }
  if (Array.isArray(data)) return data;
  return [];
};

// ─── Section: Feedback Review Queue ──────────────────────────────────────────

// Confidence bucket → color (matches REGEN_PLAN.md §4.5)
const CONFIDENCE_BUCKET = (c) => {
  const v = typeof c === 'number' ? c : (c == null ? 0 : Number(c) || 0);
  if (v >= 0.8) return { label: 'high',    bg: 'rgba(16,185,129,0.15)',  text: '#34d399', border: 'rgba(16,185,129,0.4)'  };
  if (v >= 0.55) return { label: 'medium', bg: 'rgba(245,158,11,0.15)',  text: '#FBBF24', border: 'rgba(245,158,11,0.4)' };
  if (v > 0)    return { label: 'low',     bg: 'rgba(239,68,68,0.15)',   text: '#f87171', border: 'rgba(239,68,68,0.4)'  };
  return            { label: 'invalid',    bg: 'rgba(120,120,120,0.15)', text: '#94a3b8', border: 'rgba(120,120,120,0.4)' };
};

// Heuristic: a candidate that has no top-level SQL keywords (FROM/JOIN/WHERE/...)
// in formatted output is a string-literal stub. Backend now rejects these via
// batch_validator, but UI still soft-wraps them in case any older row slipped
// through.
const _isStubSQL = (formatted) => {
  if (!formatted) return false;
  return !/\b(FROM|JOIN|WHERE|GROUP\s+BY|ORDER\s+BY|HAVING)\b/i.test(formatted);
};

const FeedbackQueue = ({ refetchTrigger }) => {
  const [reviewStatus, setReviewStatus]   = useState('pending');
  const [feedbackType, setFeedbackType]   = useState('');
  const [connection, setConnection]       = useState('');
  const [search, setSearch]               = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [drawerItem, setDrawerItem]       = useState(null);
  // Map<feedback_id, candidateIndex> — admin-selected candidate per feedback row.
  // Required input to PATCH /review when accepting a not_satisfied row that has
  // regenerated candidates (see REGEN_PLAN.md §1).
  const [selectedIdx, setSelectedIdx]     = useState({});
  const debounceRef = useRef(null);

  const [reviewFeedback, { isLoading: isSubmitting }] = useReviewFeedbackMutation();
  const [regenerateFeedback, { isLoading: isRegenLoading }] = useRegenerateFeedbackMutation();

  const handleSearch = (v) => {
    setSearch(v);
    clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => setDebouncedSearch(v), 350);
  };

  const params = useMemo(() => {
    const p = {};
    if (reviewStatus)    p.review_status  = reviewStatus;
    if (feedbackType)    p.feedback_type   = feedbackType;
    if (connection)      p.connection      = connection;
    if (debouncedSearch) p.search          = debouncedSearch;
    return p;
  }, [reviewStatus, feedbackType, connection, debouncedSearch]);

  const { data, isLoading, isError, refetch } = useGetKnowledgeHealthFeedbackQuery(params, {
    refetchOnMountOrArgChange: true,
  });

  // Re-fetch when parent Run Analysis fires
  useEffect(() => {
    if (refetchTrigger > 0) refetch();
  }, [refetchTrigger]); // eslint-disable-line react-hooks/exhaustive-deps

  const items = useMemo(() =>
    toArray(data, 'feedback', 'feedback_items', 'items', 'data', 'results'),
  [data]);

  // Auto-refresh while any item is regenerating. Backend WS publish is best-effort;
  // polling is the durable source of truth for the admin queue UI.
  useEffect(() => {
    const anyInFlight = items.some(
      (it) => it.regeneration_status === 'pending' || it.regeneration_status === 'running'
    );
    if (!anyInFlight) return undefined;
    const t = setInterval(() => { refetch(); }, 3000);
    return () => clearInterval(t);
  }, [items, refetch]);

  const handleReview = async (payload) => {
    try {
      await reviewFeedback(payload).unwrap();
      setDrawerItem(null);
      refetch();
    } catch (err) {
      console.error('Review failed:', err);
    }
  };

  const quickReview = async (item, decision) => {
    try {
      const body = { feedback_id: item.feedback_id, decision };
      if (decision === 'accept') {
        const idx = selectedIdx[item.feedback_id];
        const candidates = Array.isArray(item.proposed_sql) ? item.proposed_sql : [];
        if (candidates.length > 0) {
          if (idx == null) {
            console.warn('Accept blocked: no candidate selected');
            return;
          }
          body.selected_sql_index = idx;
        }
      }
      await reviewFeedback(body).unwrap();
      refetch();
    } catch (err) {
      console.error('Quick review failed:', err);
    }
  };

  const triggerRegenerate = async (item) => {
    try {
      await regenerateFeedback({ feedback_id: item.feedback_id }).unwrap();
      refetch();
    } catch (err) {
      console.error('Regenerate failed:', err);
    }
  };

  const STATUS_TABS = ['pending', 'accepted', 'declined', ''];

  return (
    <>
      <div className="rounded-xl p-5"
        style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
        {/* Header */}
        <div className="mb-4">
          <h3 className="text-sm font-semibold" style={{ color: 'var(--primary-text)' }}>Feedback Review Queue</h3>
          <p className="text-xs mt-0.5" style={{ color: 'var(--muted-text)' }}>
            Review each recommendation and accept or decline it to improve domain accuracy.
          </p>
        </div>

        {/* Filters */}
        <div className="flex items-center gap-2 mb-4 flex-wrap">
          {/* Status tabs */}
          <div className="flex rounded-lg overflow-hidden border" style={{ borderColor: 'var(--border-color)' }}>
            {[
              { value: 'pending',  label: 'Pending'  },
              { value: 'accepted', label: 'Accepted' },
              { value: 'declined', label: 'Declined' },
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

          {/* Feedback type filter */}
          <select value={feedbackType} onChange={(e) => setFeedbackType(e.target.value)}
            className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
            style={{ background: 'var(--hover-bg)', border: '1px solid var(--border-color)', color: 'var(--secondary-text)' }}>
            <option value="">All types</option>
            <option value="not_satisfied">Not satisfied</option>
            <option value="helpful">Helpful</option>
          </select>

          {/* Connection filter */}
          <input value={connection} onChange={(e) => setConnection(e.target.value)}
            placeholder="Connection…"
            className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
            style={{ background: 'var(--hover-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)', width: 130 }} />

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
            <AlertTriangle size={13} /> Failed to load feedback. <button onClick={refetch} className="underline ml-1">Retry</button>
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
                <div className="grid grid-cols-3 gap-2">
                  <Skeleton h="h-16" /><Skeleton h="h-16" /><Skeleton h="h-16" />
                </div>
              </div>
            ))
          ) : items.length === 0 ? (
            <div className="py-12 text-center rounded-xl" style={{ border: '1px solid var(--border-color)' }}>
              <CheckCircle size={32} className="mx-auto mb-3" style={{ color: 'var(--muted-text)', opacity: 0.4 }} />
              <p className="text-sm font-medium" style={{ color: 'var(--secondary-text)' }}>
                {reviewStatus === 'pending' ? 'No pending items — queue is clear!' : 'No items found'}
              </p>
            </div>
          ) : (
            items.map((item) => {
              const ps = PRIORITY_STYLE[item.priority?.toLowerCase()] ?? PRIORITY_STYLE.medium;
              const ss = STATUS_STYLE[item.review_status] ?? STATUS_STYLE.pending;
              const isPending = item.review_status === 'pending';
              const nonData = isNonDataItem(item);

              return (
                <div key={item.feedback_id ?? item.id}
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
                    <Badge label={item.priority ?? 'medium'} style={ps} />
                    <Badge label={item.review_status ?? 'pending'} style={ss} />
                    {nonData && <Badge label="Company knowledge" style={RELEVANCE_STYLE(100)} />}
                    {item.relevance_score != null && (
                      <Badge label={`Relevance: ${item.relevance_score}%`} style={RELEVANCE_STYLE(item.relevance_score)} />
                    )}
                    {(item.improvement_type || item.feedback_type) && (
                      <span className="text-xs ml-auto truncate" style={{ color: 'var(--muted-text)' }}>
                        {item.improvement_type ?? item.feedback_type}
                      </span>
                    )}
                  </div>

                  {nonData ? (
                    /* Non-data (company-knowledge) correction: rule-only card,
                       no SQL sections / candidate pickers / regeneration state. */
                    <div className="px-4 pb-3 cursor-pointer" onClick={() => setDrawerItem(item)}>
                      <div className="rounded-lg p-2.5 mb-2"
                        style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
                        <div className="text-[10px] font-semibold mb-1 uppercase tracking-wide" style={{ color: 'var(--muted-text)' }}>
                          User Question
                        </div>
                        <p className="text-xs leading-relaxed line-clamp-3" style={{ color: 'var(--primary-text)' }}>
                          {item.original_query || <span style={{ color: 'var(--muted-text)' }}>—</span>}
                        </p>
                      </div>
                      {item.user_comment && (
                        <div className="rounded-lg p-2.5 mb-2"
                          style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
                          <div className="text-[10px] font-semibold mb-1 uppercase tracking-wide" style={{ color: 'var(--muted-text)' }}>
                            User Comment
                          </div>
                          <p className="text-xs leading-relaxed italic line-clamp-3" style={{ color: 'var(--secondary-text)' }}>
                            "{item.user_comment}"
                          </p>
                        </div>
                      )}
                      <div className="rounded-lg p-2.5"
                        style={{ background: 'rgba(142,81,255,0.06)', border: '1px solid var(--accent-purple-border)' }}>
                        <div className="text-[10px] font-semibold mb-1 uppercase tracking-wide" style={{ color: 'var(--accent-purple-light)' }}>
                          Company Knowledge Rule
                        </div>
                        <p className="text-xs leading-relaxed line-clamp-4" style={{ color: 'var(--primary-text)' }}>
                          {item.rule_text || <span style={{ color: 'var(--muted-text)' }}>—</span>}
                        </p>
                      </div>
                    </div>
                  ) : (
                  <>
                  {/* Top row: User Question + Original SQL */}
                  <div className="grid grid-cols-2 gap-2 px-4 pb-3 cursor-pointer"
                    onClick={() => setDrawerItem(item)}>
                    {/* User Question */}
                    <div className="rounded-lg p-2.5 min-h-[72px] hover:brightness-110 transition-all"
                      style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
                      <div className="text-[10px] font-semibold mb-1 uppercase tracking-wide" style={{ color: 'var(--muted-text)' }}>
                        User Question
                      </div>
                      <p className="text-xs leading-relaxed line-clamp-3" style={{ color: 'var(--primary-text)' }}>
                        {item.original_query || <span style={{ color: 'var(--muted-text)' }}>—</span>}
                      </p>
                    </div>

                    {/* Original SQL (red) */}
                    <div className="rounded-lg p-2.5 min-h-[72px] hover:brightness-110 transition-all"
                      style={{ background: 'rgba(239,68,68,0.07)', border: '1px solid rgba(239,68,68,0.25)' }}>
                      <div className="text-[10px] font-semibold mb-1 uppercase tracking-wide" style={{ color: '#fca5a5' }}>
                        Original SQL
                      </div>
                      <pre className="text-xs leading-relaxed overflow-auto"
                        style={{ color: '#fca5a5', fontFamily: "'Fira Code','JetBrains Mono',monospace", whiteSpace: 'pre', maxHeight: 140 }}>
                        {item.original_sql ? formatSQL(item.original_sql) : (<span style={{ opacity: 0.4 }}>—</span>)}
                      </pre>
                    </div>
                  </div>

                  {/* Proposed SQL — switched on regeneration_status (REGEN_PLAN.md card UI table) */}
                  <div className="px-4 pb-3">
                    <div className="text-[10px] font-semibold mb-2 uppercase tracking-wide flex items-center gap-2"
                      style={{ color: '#6ee7b7' }}>
                      Proposed SQL Candidates
                      {item.regeneration_status && (
                        <span className="px-1.5 py-0.5 rounded text-[9px] font-medium"
                          style={{ background: 'rgba(255,255,255,0.05)', color: 'var(--muted-text)', border: '1px solid var(--border-color)' }}>
                          {item.regeneration_status}
                        </span>
                      )}
                    </div>

                    {(item.regeneration_status === 'pending' || item.regeneration_status === 'running') ? (
                      <div className="rounded-lg p-3 flex items-center gap-2 text-xs"
                        style={{ background: 'rgba(245,158,11,0.07)', border: '1px solid rgba(245,158,11,0.25)', color: '#fbbf24' }}>
                        <Loader size={13} className="animate-spin" />
                        Regenerating SQL candidates… this card will update automatically.
                      </div>
                    ) : item.regeneration_status === 'failed' ? (
                      <div className="rounded-lg p-3 text-xs flex items-start gap-2 justify-between"
                        style={{ background: 'rgba(239,68,68,0.07)', border: '1px solid rgba(239,68,68,0.25)', color: '#f87171' }}>
                        <div className="flex items-start gap-2">
                          <AlertTriangle size={13} className="mt-0.5" />
                          <div>
                            <div className="font-semibold mb-0.5">Regeneration failed</div>
                            {item.regeneration_error && (
                              <div className="opacity-80">{item.regeneration_error}</div>
                            )}
                          </div>
                        </div>
                        <button
                          onClick={() => triggerRegenerate(item)}
                          disabled={isRegenLoading}
                          className="flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-semibold whitespace-nowrap"
                          style={{ background: 'rgba(142,81,255,0.12)', color: 'var(--accent-purple-light)', border: '1px solid var(--accent-purple-border)' }}>
                          <RefreshCw size={11} /> Retry
                        </button>
                      </div>
                    ) : (Array.isArray(item.proposed_sql) && item.proposed_sql.length > 0) ? (
                      <div className="flex flex-col gap-2">
                        {item.proposed_sql.map((cand, idx) => {
                          const cb = CONFIDENCE_BUCKET(cand?.confidence);
                          const checked = selectedIdx[item.feedback_id] === idx
                            || (selectedIdx[item.feedback_id] == null && item.accepted_sql_index === idx);
                          return (
                            <label key={idx}
                              className="rounded-lg p-2.5 cursor-pointer transition-all hover:brightness-110"
                              style={{
                                background: checked ? 'rgba(16,185,129,0.10)' : 'rgba(16,185,129,0.04)',
                                border: `1px solid ${checked ? 'rgba(16,185,129,0.55)' : 'rgba(16,185,129,0.2)'}`,
                              }}>
                              <div className="flex items-center gap-2 mb-1.5 flex-wrap">
                                <input
                                  type="radio"
                                  name={`cand-${item.feedback_id}`}
                                  checked={checked}
                                  onChange={() => setSelectedIdx((prev) => ({ ...prev, [item.feedback_id]: idx }))}
                                  disabled={!isPending}
                                  style={{ accentColor: '#34d399' }}
                                />
                                <span className="text-[10px] font-semibold uppercase tracking-wide" style={{ color: '#6ee7b7' }}>
                                  Candidate #{idx + 1}
                                </span>
                                {cand?.strategy && (
                                  <span className="text-[10px] px-1.5 py-0.5 rounded"
                                    style={{ background: 'rgba(255,255,255,0.06)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
                                    {cand.strategy}
                                  </span>
                                )}
                                <Badge label={`${cb.label} ${typeof cand?.confidence === 'number' ? '· ' + (cand.confidence * 100).toFixed(0) + '%' : ''}`} style={cb} />
                              </div>
                              {(() => {
                                const fmt = cand?.sql ? formatSQL(cand.sql) : '';
                                const stub = _isStubSQL(fmt);
                                return (
                                  <pre className="text-xs leading-relaxed overflow-auto"
                                    style={{
                                      color: '#6ee7b7',
                                      fontFamily: "'Fira Code','JetBrains Mono',monospace",
                                      whiteSpace: stub ? 'pre-wrap' : 'pre',
                                      wordBreak: stub ? 'break-word' : 'normal',
                                      maxHeight: 240,
                                      tabSize: 2,
                                    }}>
                                    {fmt || <span style={{ opacity: 0.4 }}>—</span>}
                                  </pre>
                                );
                              })()}
                              <AssumptionsBlock assumptions={cand?.assumptions} />
                              {cand?.rationale && (
                                <div className="text-[11px] mt-1.5 opacity-80" style={{ color: 'var(--secondary-text)' }}>
                                  {cand.rationale}
                                </div>
                              )}
                              {cand?.exec_error && (
                                <div className="text-[11px] mt-1.5 flex items-center gap-1" style={{ color: '#f87171' }}>
                                  <AlertTriangle size={11} /> {cand.exec_error}
                                </div>
                              )}
                            </label>
                          );
                        })}
                      </div>
                    ) : (
                      <div className="rounded-lg p-3 text-xs"
                        style={{ background: 'var(--card-bg)', border: '1px dashed var(--border-color)', color: 'var(--muted-text)' }}>
                        No candidates available
                        {item.regeneration_status === 'skipped' && ' — original feedback had no SQL or comment to regenerate from.'}
                      </div>
                    )}
                  </div>
                  </>
                  )}

                  {/* Card footer: actions */}
                  <div className="flex items-center justify-end gap-2 px-4 py-2.5 border-t"
                    style={{ borderColor: 'var(--border-color)' }}>
                    {!nonData && (
                      <button
                        onClick={() => triggerRegenerate(item)}
                        disabled={isRegenLoading || item.regeneration_status === 'pending' || item.regeneration_status === 'running'}
                        className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90 disabled:opacity-50"
                        style={{ background: 'rgba(142,81,255,0.10)', color: 'var(--accent-purple-light)', border: '1px solid var(--accent-purple-border)' }}>
                        <RefreshCw size={12} /> Regenerate
                      </button>
                    )}
                    {isPending ? (
                      <>
                        <button
                          onClick={() => quickReview(item, 'decline')}
                          disabled={isSubmitting}
                          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90 disabled:opacity-50"
                          style={{ background: 'rgba(239,68,68,0.12)', color: '#f87171', border: '1px solid rgba(239,68,68,0.35)' }}>
                          <X size={12} /> Decline
                        </button>
                        <button
                          onClick={() => quickReview(item, 'accept')}
                          disabled={
                            isSubmitting
                            || item.regeneration_status === 'pending'
                            || item.regeneration_status === 'running'
                            || (
                              Array.isArray(item.proposed_sql)
                              && item.proposed_sql.length > 0
                              && selectedIdx[item.feedback_id] == null
                            )
                          }
                          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90 disabled:opacity-50"
                          style={{ background: 'rgba(16,185,129,0.15)', color: '#34d399', border: '1px solid rgba(16,185,129,0.4)' }}>
                          <Check size={12} /> Accept
                        </button>
                      </>
                    ) : (
                      <button
                        onClick={() => setDrawerItem(item)}
                        className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:opacity-90"
                        style={{ background: 'rgba(142,81,255,0.12)', color: 'var(--accent-purple-light)', border: '1px solid var(--accent-purple-border)' }}>
                        View
                      </button>
                    )}
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* Review Modal */}
      {drawerItem && (
        <ReviewModal
          item={(items.find((it) => it.feedback_id === drawerItem.feedback_id)) || drawerItem}
          onClose={() => setDrawerItem(null)}
          onSubmit={handleReview}
          isSubmitting={isSubmitting}
          onRegenerate={triggerRegenerate}
          isRegenerating={isRegenLoading}
        />
      )}
    </>
  );
};

// ─── Root Page ────────────────────────────────────────────────────────────────

const AdminOverviewDashboard = () => {
  const [isRunning, setIsRunning]       = useState(false);
  const [refetchTrigger, setRefetchTrigger] = useState(0);

  const handleRunAnalysis = () => {
    setIsRunning(true);
    // Increment trigger — all three sections watch this and call refetch()
    setRefetchTrigger((t) => t + 1);
    setTimeout(() => setIsRunning(false), 2000);
  };

  return (
    <div className="dark-theme-purple p-6 space-y-8 min-h-full" style={{ background: 'var(--primary-bg)' }}>
      <OverviewSection
        onRunAnalysis={handleRunAnalysis}
        isRunning={isRunning}
        refetchTrigger={refetchTrigger}
      />
    </div>
  );
};

export { FeedbackQueue };
export default AdminOverviewDashboard;
