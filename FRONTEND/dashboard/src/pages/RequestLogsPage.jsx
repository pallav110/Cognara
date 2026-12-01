import React, { useState, useEffect, useCallback, useRef } from 'react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch } from '../utils/authenticatedFetch';

// ── Palette (matches QdrantPage) ───────────────────────────────────────────────
const C = {
  bg: '#0f1117', bg2: '#13161f', bg3: '#1a1d27', bg4: '#1e2235', bg5: '#252945',
  border: '#1e2235', border2: '#2d3148', border3: '#3d4166',
  text: '#e2e8f0', text2: '#94a3b8', text3: '#64748b', text4: '#475569',
  accent: '#7c3aed', accent2: '#a78bfa', accent3: '#2d1f5e', accent4: '#c4b5fd',
  green: '#4ade80', greenBg: '#052e16', red: '#f87171', redBg: '#2d0a0a',
  yellow: '#fbbf24', yellowBg: '#2d2008', blue: '#60a5fa', blueBg: '#0c1a2e',
  teal: '#2dd4bf', purple: '#c084fc',
};

// ── Fetch helper ───────────────────────────────────────────────────────────────
const apiFetch = async (path) => {
  const res = await authenticatedFetch(`${API_BASE_URL}${path}`);
  if (res.status === 403) throw new Error('You do not have permission to view request logs.');
  if (res.status === 404) throw new Error('Not found.');
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try { const j = await res.json(); detail = j.detail || j.message || detail; } catch {}
    throw new Error(detail);
  }
  return res.json();
};

// ── Formatters ─────────────────────────────────────────────────────────────────
const fmtDateTime = (ts) => {
  if (!ts) return '—';
  try {
    return new Date(ts).toLocaleString(undefined, {
      month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
  } catch { return ts; }
};

const fmtDuration = (ms) => {
  if (ms == null) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(2)}s`;
};

const relativeTime = (ts) => {
  if (!ts) return '';
  try {
    const diff = Date.now() - new Date(ts).getTime();
    const s = Math.floor(diff / 1000);
    if (s < 60) return `${s}s ago`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ago`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h}h ago`;
    return new Date(ts).toLocaleDateString();
  } catch { return ''; }
};

// ── Color helpers ──────────────────────────────────────────────────────────────
const statusColor = (s) => {
  if (!s) return C.text3;
  const code = typeof s === 'number' ? s : parseInt(s, 10);
  if (!isNaN(code)) {
    if (code >= 500) return C.red;
    if (code >= 400) return C.yellow;
    if (code >= 200) return C.green;
    return C.text3;
  }
  const lower = String(s).toLowerCase();
  if (lower === 'success') return C.green;
  if (lower === 'error') return C.red;
  return C.text3;
};

const methodColor = (m) => {
  const colors = { GET: C.green, POST: C.blue, PUT: C.yellow, PATCH: C.yellow, DELETE: C.red };
  return colors[String(m).toUpperCase()] || C.text3;
};

const nodeColor = (stageName) => {
  const map = {
    jwt_verification: C.teal,
    intent_analyzer: C.blue, clarification_agent: C.blue,
    planner: C.purple, plan_generator: C.purple, plan_approval_agent: C.purple,
    table_grounder: '#fb923c',
    dynamic_executor: C.accent2, reflector: C.accent2,
    sql_decomposer: C.yellow, sql_generator: C.yellow, sql_modifier: C.yellow, validator: C.yellow,
    response_synthesizer: C.green, meta_responder: C.green,
    learning_classifier: '#f472b6', learning_responder: '#f472b6',
  };
  return map[stageName] || C.text3;
};

// ── Reusable UI atoms ──────────────────────────────────────────────────────────
const Badge = ({ label, color }) => (
  <span style={{
    display: 'inline-flex', alignItems: 'center', padding: '2px 8px', borderRadius: 99,
    fontSize: 11, fontWeight: 600, background: (color || C.accent) + '22',
    color: color || C.accent2, border: `1px solid ${(color || C.accent) + '44'}`,
    whiteSpace: 'nowrap',
  }}>{label}</span>
);

const Spinner = ({ size = 20 }) => (
  <div style={{
    width: size, height: size, borderRadius: '50%',
    border: `2px solid ${C.border2}`, borderTopColor: C.accent2,
    animation: 'spin 0.7s linear infinite', display: 'inline-block',
  }} />
);

const ErrorBox = ({ msg }) => (
  <div style={{
    background: C.redBg, border: `1px solid ${C.red}44`, color: C.red,
    borderRadius: 8, padding: '10px 14px', fontSize: 13,
  }}>
    {msg}
  </div>
);

const Input = ({ value, onChange, placeholder, style, type = 'text' }) => (
  <input
    type={type}
    value={value}
    onChange={e => onChange(e.target.value)}
    placeholder={placeholder}
    style={{
      background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 6,
      color: C.text, fontSize: 12, padding: '5px 10px', outline: 'none',
      ...style,
    }}
  />
);

// ── Duration waterfall bar ─────────────────────────────────────────────────────
function DurationBar({ ms, maxMs, color }) {
  const pct = maxMs > 0 ? Math.min(100, (ms / maxMs) * 100) : 0;
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 120 }}>
      <div style={{ flex: 1, height: 6, background: C.bg4, borderRadius: 3, overflow: 'hidden' }}>
        <div style={{ width: `${pct}%`, height: '100%', background: color || C.accent2, borderRadius: 3, transition: 'width .3s' }} />
      </div>
      <span style={{ fontSize: 11, color: C.text3, minWidth: 44, textAlign: 'right', fontFamily: 'monospace' }}>
        {fmtDuration(ms)}
      </span>
    </div>
  );
}

// ── Expandable JSON viewer ─────────────────────────────────────────────────────
function JsonViewer({ label, data }) {
  const [open, setOpen] = useState(false);
  if (data == null) return null;
  const json = typeof data === 'string' ? data : JSON.stringify(data, null, 2);
  const preview = typeof data === 'object' ? Object.keys(data).join(', ') : String(data).slice(0, 60);
  return (
    <div style={{ marginTop: 4 }}>
      <button
        onClick={() => setOpen(o => !o)}
        style={{
          background: 'none', border: 'none', cursor: 'pointer',
          color: C.text3, fontSize: 11, padding: 0, display: 'flex', alignItems: 'center', gap: 4,
        }}
      >
        <span style={{ color: open ? C.accent2 : C.text4, fontSize: 10 }}>{open ? '▼' : '▶'}</span>
        <span style={{ color: C.text3, fontWeight: 600 }}>{label}</span>
        {!open && <span style={{ color: C.text4, fontStyle: 'italic' }}> — {preview}</span>}
      </button>
      {open && (
        <pre style={{
          margin: '4px 0 0 0', padding: '8px 10px', borderRadius: 6,
          background: '#0a0d14', border: `1px solid ${C.border2}`,
          fontSize: 11, color: C.text2, fontFamily: "'Courier New', monospace",
          overflowX: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-word',
          lineHeight: 1.6, maxHeight: 300, overflowY: 'auto',
        }}>
          {json}
        </pre>
      )}
    </div>
  );
}

// ── Event type label ───────────────────────────────────────────────────────────
const STAGE_LABELS = {
  jwt_verification: 'JWT Verification',
  intent_analyzer: 'Intent Analyzer', clarification_agent: 'Clarification Agent',
  planner: 'Planner', plan_generator: 'Plan Generator', plan_approval_agent: 'Plan Approval',
  table_grounder: 'Table Grounder',
  dynamic_executor: 'Dynamic Executor', reflector: 'Reflector',
  sql_decomposer: 'SQL Decomposer', sql_generator: 'SQL Generator',
  sql_modifier: 'SQL Modifier', validator: 'Validator',
  response_synthesizer: 'Response Synthesizer', meta_responder: 'Meta Responder',
  learning_classifier: 'Learning Classifier', learning_responder: 'Learning Responder',
};

const stageLabel = (name) => STAGE_LABELS[name] || name;

// ─────────────────────────────────────────────────────────────────────────────
// DETAIL VIEW
// ─────────────────────────────────────────────────────────────────────────────
function DetailView({ requestId, onBack }) {
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    setLoading(true);
    setError(null);
    apiFetch(`/request-logs/${requestId}`)
      .then(setDetail)
      .catch(e => setError(e.message))
      .finally(() => setLoading(false));
  }, [requestId]);

  const maxEventMs = detail?.events?.length
    ? Math.max(...detail.events.map(e => e.duration_ms || 0))
    : 0;

  return (
    <div style={{ fontFamily: 'system-ui, sans-serif', color: C.text }}>
      {/* Back button */}
      <button
        onClick={onBack}
        style={{
          background: C.bg3, border: `1px solid ${C.border2}`, color: C.text2,
          borderRadius: 6, padding: '6px 14px', fontSize: 12, cursor: 'pointer',
          display: 'flex', alignItems: 'center', gap: 6, marginBottom: 20,
        }}
      >
        ← Back to list
      </button>

      {loading && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, color: C.text3, fontSize: 13 }}>
          <Spinner /> Loading request details…
        </div>
      )}
      {error && <ErrorBox msg={error} />}

      {detail && (
        <>
          {/* Request summary card */}
          <div style={{
            background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 10,
            padding: '16px 18px', marginBottom: 20,
          }}>
            <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
              <div>
                <div style={{ fontSize: 11, color: C.text3, marginBottom: 4 }}>Request ID</div>
                <div style={{ fontSize: 13, fontFamily: 'monospace', color: C.accent4 }}>{detail.request_id}</div>
              </div>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                <Badge label={detail.method} color={methodColor(detail.method)} />
                <Badge label={String(detail.status_code)} color={statusColor(detail.status_code)} />
                <Badge label={fmtDuration(detail.duration_ms)} color={C.teal} />
              </div>
            </div>
            <div style={{ marginTop: 12, display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(180px, 1fr))', gap: '10px 20px' }}>
              {[
                ['Endpoint', detail.endpoint],
                ['User ID', detail.user_id ?? '—'],
                ['Company', detail.company_code ?? '—'],
                ['IP Address', detail.ip_address ?? '—'],
                ['Started', fmtDateTime(detail.start_time)],
                ['Finished', fmtDateTime(detail.end_time)],
              ].map(([label, value]) => (
                <div key={label}>
                  <div style={{ fontSize: 10, color: C.text4, textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: 2 }}>{label}</div>
                  <div style={{ fontSize: 12, color: C.text2, fontFamily: typeof value === 'string' && value.startsWith('/') ? 'monospace' : undefined }}>{value}</div>
                </div>
              ))}
            </div>
            {detail.query && (
              <div style={{ marginTop: 12, paddingTop: 12, borderTop: `1px solid ${C.border2}` }}>
                <div style={{ fontSize: 10, color: C.text4, textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: 4 }}>Query</div>
                <div style={{ fontSize: 13, color: C.text, fontStyle: 'italic' }}>"{detail.query}"</div>
              </div>
            )}
          </div>

          {/* Timeline */}
          <div style={{ fontSize: 12, fontWeight: 700, color: C.text3, textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: 12 }}>
            Execution Timeline — {detail.events?.length ?? 0} stages
          </div>

          {(!detail.events || detail.events.length === 0) && (
            <div style={{ color: C.text4, fontSize: 13 }}>No events recorded for this request.</div>
          )}

          {detail.events?.map((ev, idx) => {
            const color = ev.status === 'error' ? C.red : nodeColor(ev.stage_name);
            const isLast = idx === detail.events.length - 1;
            return (
              <div key={ev.id} style={{ display: 'flex', gap: 0 }}>
                {/* Left: dot + connector line */}
                <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', width: 24, flexShrink: 0 }}>
                  <div style={{
                    width: 10, height: 10, borderRadius: '50%', background: color,
                    border: `2px solid ${color}66`, flexShrink: 0, marginTop: 14,
                    boxShadow: `0 0 6px ${color}55`,
                  }} />
                  {!isLast && <div style={{ flex: 1, width: 2, background: C.border2, marginTop: 2, marginBottom: 2, minHeight: 12 }} />}
                </div>

                {/* Right: event card */}
                <div style={{
                  flex: 1, marginLeft: 10, marginBottom: isLast ? 0 : 8,
                  background: ev.status === 'error' ? C.redBg : C.bg3,
                  border: `1px solid ${ev.status === 'error' ? C.red + '44' : C.border2}`,
                  borderRadius: 8, padding: '10px 14px',
                }}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <span style={{ fontSize: 12, fontWeight: 600, color }}>
                        {stageLabel(ev.stage_name)}
                      </span>
                      <span style={{
                        fontSize: 10, padding: '1px 6px', borderRadius: 4,
                        background: ev.event_type === 'auth' ? C.teal + '22' : C.accent + '22',
                        color: ev.event_type === 'auth' ? C.teal : C.accent2,
                        border: `1px solid ${ev.event_type === 'auth' ? C.teal + '33' : C.accent + '33'}`,
                      }}>
                        {ev.event_type === 'auth' ? 'auth' : 'node'}
                      </span>
                      {ev.status === 'error' && (
                        <Badge label="error" color={C.red} />
                      )}
                    </div>
                    <DurationBar ms={ev.duration_ms || 0} maxMs={maxEventMs} color={color} />
                  </div>

                  {ev.error_message && (
                    <div style={{ marginTop: 6, fontSize: 11, color: C.red, fontFamily: 'monospace' }}>
                      {ev.error_message}
                    </div>
                  )}

                  <div style={{ marginTop: ev.input || ev.output ? 8 : 0 }}>
                    {ev.input && <JsonViewer label="Input" data={ev.input} />}
                    {ev.output && <JsonViewer label="Output" data={ev.output} />}
                  </div>
                </div>
              </div>
            );
          })}
        </>
      )}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// LIST VIEW
// ─────────────────────────────────────────────────────────────────────────────
const PAGE_SIZE = 50;

const EMPTY_FILTERS = { user_id: '', company_code: '', endpoint: '/nl-sql/stream', status_code: '', from_dt: '', to_dt: '' };

function ListView({ onSelect }) {
  const [logs, setLogs] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [pendingFilters, setPendingFilters] = useState(EMPTY_FILTERS);

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  const load = useCallback(async (pageNum, activeFilters) => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams({ page: pageNum, page_size: PAGE_SIZE });
      if (activeFilters.user_id) params.set('user_id', activeFilters.user_id);
      if (activeFilters.company_code) params.set('company_code', activeFilters.company_code);
      if (activeFilters.endpoint) params.set('endpoint', activeFilters.endpoint);
      if (activeFilters.status_code) params.set('status_code', activeFilters.status_code);
      if (activeFilters.from_dt) params.set('from_dt', activeFilters.from_dt);
      if (activeFilters.to_dt) params.set('to_dt', activeFilters.to_dt);
      const data = await apiFetch(`/request-logs?${params}`);
      setLogs(data.items || []);
      setTotal(data.total || 0);
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(page, filters); }, [page, filters, load]);

  const applyFilters = () => {
    setFilters(pendingFilters);
    setPage(1);
  };

  const clearFilters = () => {
    setPendingFilters(EMPTY_FILTERS);
    setFilters(EMPTY_FILTERS);
    setPage(1);
  };

  const hasActiveFilters = Object.values(filters).some(v => v !== '');

  const setP = (key) => (val) => setPendingFilters(f => ({ ...f, [key]: val }));

  return (
    <div style={{ fontFamily: 'system-ui, sans-serif', color: C.text }}>
      {/* Filter bar */}
      <div style={{
        background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 10,
        padding: '14px 16px', marginBottom: 16,
      }}>
        <div style={{ fontSize: 11, fontWeight: 700, color: C.text3, textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: 10 }}>
          Filters
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'flex-end' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
            <label style={{ fontSize: 10, color: C.text4 }}>From</label>
            <Input value={pendingFilters.from_dt} onChange={setP('from_dt')} placeholder="2026-05-01T00:00:00" style={{ width: 170 }} />
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
            <label style={{ fontSize: 10, color: C.text4 }}>To</label>
            <Input value={pendingFilters.to_dt} onChange={setP('to_dt')} placeholder="2026-05-13T23:59:59" style={{ width: 170 }} />
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
            <label style={{ fontSize: 10, color: C.text4 }}>Company</label>
            <Input value={pendingFilters.company_code} onChange={setP('company_code')} placeholder="e.g. MAVEN" style={{ width: 110 }} />
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
            <label style={{ fontSize: 10, color: C.text4 }}>Endpoint</label>
            <Input value={pendingFilters.endpoint} onChange={setP('endpoint')} placeholder="/nl-sql/stream" style={{ width: 140 }} />
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
            <label style={{ fontSize: 10, color: C.text4 }}>Status code</label>
            <Input value={pendingFilters.status_code} onChange={setP('status_code')} placeholder="200" style={{ width: 80 }} />
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
            <label style={{ fontSize: 10, color: C.text4 }}>User ID</label>
            <Input value={pendingFilters.user_id} onChange={setP('user_id')} placeholder="5" style={{ width: 70 }} />
          </div>
          <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
            <button
              onClick={applyFilters}
              style={{
                background: C.accent, border: 'none', color: '#fff',
                borderRadius: 6, padding: '6px 14px', fontSize: 12, cursor: 'pointer', fontWeight: 600,
              }}
            >
              Apply
            </button>
            {hasActiveFilters && (
              <button
                onClick={clearFilters}
                style={{
                  background: C.bg4, border: `1px solid ${C.border2}`, color: C.text3,
                  borderRadius: 6, padding: '6px 12px', fontSize: 12, cursor: 'pointer',
                }}
              >
                Clear
              </button>
            )}
          </div>
        </div>
      </div>

      {/* Status bar */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
        <div style={{ fontSize: 12, color: C.text3 }}>
          {loading ? 'Loading…' : `${total.toLocaleString()} request${total !== 1 ? 's' : ''}`}
          {hasActiveFilters && <span style={{ color: C.accent2, marginLeft: 6 }}>· filtered</span>}
        </div>
        {totalPages > 1 && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12 }}>
            <button
              onClick={() => setPage(p => Math.max(1, p - 1))}
              disabled={page === 1 || loading}
              style={{
                background: C.bg3, border: `1px solid ${C.border2}`, color: page === 1 ? C.text4 : C.text2,
                borderRadius: 5, padding: '4px 10px', fontSize: 12, cursor: page === 1 ? 'default' : 'pointer',
              }}
            >
              ←
            </button>
            <span style={{ color: C.text3 }}>Page {page} of {totalPages}</span>
            <button
              onClick={() => setPage(p => Math.min(totalPages, p + 1))}
              disabled={page === totalPages || loading}
              style={{
                background: C.bg3, border: `1px solid ${C.border2}`, color: page === totalPages ? C.text4 : C.text2,
                borderRadius: 5, padding: '4px 10px', fontSize: 12, cursor: page === totalPages ? 'default' : 'pointer',
              }}
            >
              →
            </button>
          </div>
        )}
      </div>

      {error && <ErrorBox msg={error} />}

      {loading && !logs.length && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, color: C.text3, fontSize: 13, padding: '20px 0' }}>
          <Spinner /> Loading logs…
        </div>
      )}

      {!loading && !error && logs.length === 0 && (
        <div style={{
          background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 10,
          padding: '40px 20px', textAlign: 'center', color: C.text4, fontSize: 13,
        }}>
          No requests found{hasActiveFilters ? ' matching these filters' : ''}.
        </div>
      )}

      {logs.length > 0 && (
        <div style={{ overflow: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ borderBottom: `1px solid ${C.border2}` }}>
                {['Time', 'Method', 'Endpoint', 'Query', 'User', 'Company', 'Status', 'Duration', 'Stages'].map(h => (
                  <th key={h} style={{
                    padding: '8px 10px', textAlign: 'left', color: C.text4, fontSize: 10,
                    fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.05em',
                    whiteSpace: 'nowrap',
                  }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {logs.map((log) => (
                <tr
                  key={log.id}
                  onClick={() => onSelect(log.request_id)}
                  style={{
                    borderBottom: `1px solid ${C.border}`,
                    cursor: 'pointer',
                    transition: 'background .1s',
                  }}
                  onMouseEnter={e => e.currentTarget.style.background = C.bg3}
                  onMouseLeave={e => e.currentTarget.style.background = 'transparent'}
                >
                  <td style={{ padding: '9px 10px', color: C.text3, whiteSpace: 'nowrap' }}>
                    <div>{fmtDateTime(log.start_time)}</div>
                    <div style={{ fontSize: 10, color: C.text4 }}>{relativeTime(log.start_time)}</div>
                  </td>
                  <td style={{ padding: '9px 10px' }}>
                    <Badge label={log.method} color={methodColor(log.method)} />
                  </td>
                  <td style={{ padding: '9px 10px', color: C.text2, fontFamily: 'monospace', fontSize: 11, maxWidth: 200 }}>
                    <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {log.endpoint}
                    </div>
                  </td>
                  <td style={{ padding: '9px 10px', color: C.text2, maxWidth: 220 }}>
                    {log.query
                      ? <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontStyle: 'italic', color: C.text3 }}>"{log.query}"</div>
                      : <span style={{ color: C.text4 }}>—</span>}
                  </td>
                  <td style={{ padding: '9px 10px', color: C.text3 }}>{log.user_id ?? '—'}</td>
                  <td style={{ padding: '9px 10px' }}>
                    {log.company_code
                      ? <Badge label={log.company_code} color={C.teal} />
                      : <span style={{ color: C.text4 }}>—</span>}
                  </td>
                  <td style={{ padding: '9px 10px' }}>
                    <Badge label={String(log.status_code)} color={statusColor(log.status_code)} />
                  </td>
                  <td style={{ padding: '9px 10px', color: C.text3, fontFamily: 'monospace', fontSize: 11, whiteSpace: 'nowrap' }}>
                    {fmtDuration(log.duration_ms)}
                  </td>
                  <td style={{ padding: '9px 10px', color: C.text3, textAlign: 'center' }}>
                    {log.event_count ?? '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* Bottom pagination */}
      {totalPages > 1 && (
        <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', gap: 6, marginTop: 14, fontSize: 12 }}>
          <button
            onClick={() => setPage(1)}
            disabled={page === 1 || loading}
            style={{
              background: C.bg3, border: `1px solid ${C.border2}`, color: page === 1 ? C.text4 : C.text2,
              borderRadius: 5, padding: '4px 10px', fontSize: 12, cursor: page === 1 ? 'default' : 'pointer',
            }}
          >
            First
          </button>
          <button
            onClick={() => setPage(p => Math.max(1, p - 1))}
            disabled={page === 1 || loading}
            style={{
              background: C.bg3, border: `1px solid ${C.border2}`, color: page === 1 ? C.text4 : C.text2,
              borderRadius: 5, padding: '4px 10px', fontSize: 12, cursor: page === 1 ? 'default' : 'pointer',
            }}
          >
            ←
          </button>
          <span style={{ color: C.text3, padding: '0 6px' }}>Page {page} of {totalPages}</span>
          <button
            onClick={() => setPage(p => Math.min(totalPages, p + 1))}
            disabled={page === totalPages || loading}
            style={{
              background: C.bg3, border: `1px solid ${C.border2}`, color: page === totalPages ? C.text4 : C.text2,
              borderRadius: 5, padding: '4px 10px', fontSize: 12, cursor: page === totalPages ? 'default' : 'pointer',
            }}
          >
            →
          </button>
          <button
            onClick={() => setPage(totalPages)}
            disabled={page === totalPages || loading}
            style={{
              background: C.bg3, border: `1px solid ${C.border2}`, color: page === totalPages ? C.text4 : C.text2,
              borderRadius: 5, padding: '4px 10px', fontSize: 12, cursor: page === totalPages ? 'default' : 'pointer',
            }}
          >
            Last
          </button>
        </div>
      )}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// ROOT PAGE
// ─────────────────────────────────────────────────────────────────────────────
export default function RequestLogsPage() {
  const [selectedRequestId, setSelectedRequestId] = useState(null);

  return (
    <>
      {/* Spin animation keyframe */}
      <style>{`@keyframes spin { to { transform: rotate(360deg); } }`}</style>

      <div style={{
        minHeight: '100vh', background: C.bg, color: C.text,
        fontFamily: 'system-ui, -apple-system, sans-serif',
        padding: '24px 28px',
      }}>
        {/* Page header */}
        <div style={{ marginBottom: 24 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 4 }}>
            {selectedRequestId && (
              <button
                onClick={() => setSelectedRequestId(null)}
                style={{
                  background: 'none', border: 'none', color: C.text4, cursor: 'pointer',
                  fontSize: 12, padding: 0,
                }}
              >
                Request Logs
              </button>
            )}
            {selectedRequestId && <span style={{ color: C.text4, fontSize: 12 }}>/</span>}
            <h1 style={{ margin: 0, fontSize: 20, fontWeight: 700, color: C.text }}>
              {selectedRequestId ? 'Request Detail' : 'Request Logs'}
            </h1>
          </div>
          <p style={{ margin: 0, fontSize: 13, color: C.text3 }}>
            {selectedRequestId
              ? 'Full lifecycle timeline for this request — auth, agent nodes, durations, and I/O.'
              : 'Every HTTP request processed by the API — filter, sort, and click any row to inspect its full lifecycle.'}
          </p>
        </div>

        {selectedRequestId
          ? <DetailView requestId={selectedRequestId} onBack={() => setSelectedRequestId(null)} />
          : <ListView onSelect={setSelectedRequestId} />
        }
      </div>
    </>
  );
}
