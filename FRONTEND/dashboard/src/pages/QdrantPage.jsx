import React, { useState, useEffect, useCallback, useRef } from 'react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch } from '../utils/authenticatedFetch';

const BASE = `${API_BASE_URL}/nl-sql/debug`;

// ── Fetch with spec-compliant error handling ──────────────────────────────────
const nlFetch = async (path) => {
  const res = await authenticatedFetch(`${BASE}${path}`);
  if (res.status === 403) throw new Error('__403__');
  if (res.status === 404) throw new Error('Not found. Check the ID.');
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try { const j = await res.json(); detail = j.detail || j.message || detail; } catch {}
    throw new Error(`Server error: ${detail}`);
  }
  return res.json();
};

// ── Palette ────────────────────────────────────────────────────────────────────
const C = {
  bg: '#0f1117', bg2: '#13161f', bg3: '#1a1d27', bg4: '#1e2235', bg5: '#252945',
  border: '#1e2235', border2: '#2d3148', border3: '#3d4166',
  text: '#e2e8f0', text2: '#94a3b8', text3: '#64748b', text4: '#475569',
  accent: '#7c3aed', accent2: '#a78bfa', accent3: '#2d1f5e', accent4: '#c4b5fd',
  green: '#4ade80', greenBg: '#052e16', red: '#f87171', redBg: '#2d0a0a',
  yellow: '#fbbf24', yellowBg: '#2d2008', blue: '#60a5fa', blueBg: '#0c1a2e',
  teal: '#2dd4bf', purple: '#c084fc', gold: '#f59e0b',
};

const STATUS_COLORS = {
  completed: C.green, complete: C.green, success: C.green,
  running: C.blue, pending: C.yellow, failed: C.red, error: C.red,
};

const TYPE_COLORS = {
  tables: '#60a5fa', columns: '#34d399', joins: '#fbbf24', metrics: '#f472b6',
  constraints: '#fb923c', derived_logic: '#a78bfa', query_patterns: '#2dd4bf',
  mandatory_filters: '#f87171',
};

const RECORD_TYPES = ['', 'table', 'column', 'join', 'metric', 'constraint',
  'derived_logic', 'query_pattern', 'mandatory_filter'];

// ── Formatters ────────────────────────────────────────────────────────────────
const fmtTime = (ts) => {
  if (!ts) return '—';
  try { return new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }); } catch { return ts; }
};
const fmtDate = (ts) => {
  if (!ts) return '—';
  try { return new Date(ts).toLocaleString(); } catch { return ts; }
};
const fmtUTC = (ts) => {
  if (!ts) return '';
  try { return new Date(ts).toISOString().replace('T', ' ').slice(0, 19) + ' UTC'; } catch { return ts; }
};
const relativeTime = (ts) => {
  if (!ts) return '';
  try {
    const diff = Date.now() - new Date(ts).getTime();
    const s = Math.floor(diff / 1000);
    if (s < 60) return `${s}s ago`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m} min ago`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h}h ago`;
    return new Date(ts).toLocaleDateString();
  } catch { return ''; }
};
const fmtDuration = (run) => {
  if (!run?.completed_at || !run?.started_at) return null;
  try {
    const ms = new Date(run.completed_at) - new Date(run.started_at);
    return ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(1)}s`;
  } catch { return null; }
};

const copyText = (text) => {
  navigator.clipboard?.writeText(text).catch(() => {});
};

// ── SQL keyword highlight (no external library) ───────────────────────────────
const SQL_KEYWORDS = /\b(SELECT|FROM|WHERE|JOIN|LEFT|RIGHT|INNER|OUTER|FULL|ON|GROUP BY|ORDER BY|HAVING|LIMIT|OFFSET|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|WITH|AS|AND|OR|NOT|IN|IS|NULL|DISTINCT|COUNT|SUM|AVG|MIN|MAX|CASE|WHEN|THEN|ELSE|END|UNION|ALL|EXISTS|BY|ASC|DESC|INTO|VALUES|SET|COALESCE|DATE_FORMAT|CONCAT|CAST|SUBSTRING|TRIM)\b/gi;

function SqlBlock({ sql, copyable = true }) {
  const [copied, setCopied] = useState(false);
  if (!sql) return null;
  const copy = () => { copyText(sql); setCopied(true); setTimeout(() => setCopied(false), 1500); };

  // Simple keyword coloring via spans
  const parts = sql.split(SQL_KEYWORDS);
  const matches = sql.match(SQL_KEYWORDS) || [];
  const nodes = [];
  parts.forEach((part, i) => {
    if (part) nodes.push(<span key={`p${i}`}>{part}</span>);
    if (matches[i]) nodes.push(<span key={`k${i}`} style={{ color: C.blue, fontWeight: 600 }}>{matches[i]}</span>);
  });

  return (
    <div style={{ position: 'relative', marginTop: 6 }}>
      <pre style={{
        margin: 0, padding: '10px 12px', borderRadius: 6,
        background: '#0a0d14', border: `1px solid ${C.border2}`,
        fontSize: 11, color: C.text2, fontFamily: "'Courier New', monospace",
        overflowX: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-word',
        lineHeight: 1.6,
      }}>
        {nodes}
      </pre>
      {copyable && (
        <button onClick={copy} style={{
          position: 'absolute', top: 6, right: 6,
          fontSize: 10, padding: '2px 7px', borderRadius: 4,
          background: copied ? C.green + '33' : C.bg4,
          color: copied ? C.green : C.text3,
          border: `1px solid ${copied ? C.green + '55' : C.border2}`,
          cursor: 'pointer',
        }}>
          {copied ? '✓ copied' : 'copy'}
        </button>
      )}
    </div>
  );
}

// ── Confidence bar ────────────────────────────────────────────────────────────
function ConfBar({ value }) {
  const pct = Math.min(1, Math.max(0, value || 0));
  const filled = Math.round(pct * 10);
  return (
    <span style={{ fontFamily: 'monospace', fontSize: 11, letterSpacing: 1 }}>
      <span style={{ color: pct > 0.7 ? C.green : pct > 0.4 ? C.yellow : C.red }}>{'█'.repeat(filled)}</span>
      <span style={{ color: C.text4 }}>{'░'.repeat(10 - filled)}</span>
      <span style={{ color: C.text3, marginLeft: 5, fontSize: 10 }}>{(pct * 100).toFixed(0)}%</span>
    </span>
  );
}

// ── Status badge ──────────────────────────────────────────────────────────────
function StatusBadge({ status }) {
  if (!status) return null;
  const s = String(status).toLowerCase();
  const color = STATUS_COLORS[s] || C.text3;
  const icon = s === 'completed' || s === 'complete' || s === 'success' ? '✅'
    : s === 'running' ? '🔄'
    : s === 'failed' || s === 'error' ? '❌'
    : s === 'pending' ? '⏳' : '●';
  return (
    <span style={{
      display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 11,
      padding: '2px 8px', borderRadius: 99, fontWeight: 600,
      background: color + '20', color, border: `1px solid ${color}44`,
    }}>
      {icon} {status}
    </span>
  );
}

// ── Shared atoms ──────────────────────────────────────────────────────────────
const Pill = ({ label, color, size = 11 }) => (
  <span style={{
    display: 'inline-block', padding: '2px 7px', borderRadius: 99, fontSize: size,
    fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.04em',
    background: (color || C.accent) + '22', color: color || C.accent2,
    border: `1px solid ${(color || C.accent) + '44'}`,
  }}>{label}</span>
);

const Tag = ({ label, color }) => (
  <span style={{
    display: 'inline-block', padding: '1px 6px', borderRadius: 4, fontSize: 10,
    background: (color || C.blue) + '22', color: color || C.blue,
    border: `1px solid ${(color || C.blue) + '33'}`,
  }}>{label}</span>
);

const Card = ({ children, style, onClick }) => (
  <div onClick={onClick} style={{
    background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 8,
    padding: '12px 14px', marginBottom: 10, cursor: onClick ? 'pointer' : undefined,
    transition: onClick ? 'border-color .12s, background .12s' : undefined,
    ...style,
  }}>
    {children}
  </div>
);

const SectionHeader = ({ children }) => (
  <div style={{
    fontSize: 11, fontWeight: 700, color: C.accent2, textTransform: 'uppercase',
    letterSpacing: '0.06em', marginBottom: 10, paddingBottom: 6,
    borderBottom: `1px solid ${C.border2}`,
  }}>
    {children}
  </div>
);

const ErrorBox = ({ msg }) => {
  if (!msg) return null;
  if (msg === '__403__') return (
    <div style={{ background: C.redBg, border: `1px solid ${C.red}44`, borderRadius: 8, padding: '12px 16px', color: C.red, fontSize: 12 }}>
      Debug tools are only available to admin users.
    </div>
  );
  return (
    <div style={{ background: C.redBg, border: `1px solid ${C.red}44`, borderRadius: 8, padding: '12px 16px', color: C.red, fontSize: 12 }}>
      {msg}
    </div>
  );
};

const Spinner = ({ label = 'Loading…' }) => (
  <div style={{ display: 'flex', alignItems: 'center', gap: 10, color: C.text3, fontSize: 12, padding: '16px 0' }}>
    <div style={{ width: 14, height: 14, border: `2px solid ${C.accent}`, borderTopColor: 'transparent', borderRadius: '50%', animation: 'qdrant-spin 0.7s linear infinite' }} />
    {label}
  </div>
);

const Empty = ({ icon = '—', msg }) => (
  <div style={{ textAlign: 'center', padding: '32px 0', color: C.text4 }}>
    <div style={{ fontSize: 26, marginBottom: 8 }}>{icon}</div>
    <div style={{ fontSize: 12 }}>{msg}</div>
  </div>
);

const Label = ({ children, required }) => (
  <label style={{ display: 'block', fontSize: 11, fontWeight: 700, color: C.text3, textTransform: 'uppercase', marginBottom: 5, letterSpacing: '0.04em' }}>
    {children}{required && <span style={{ color: C.red }}> *</span>}
  </label>
);

const inputCss = {
  padding: '7px 10px', borderRadius: 6, border: `1px solid ${C.border2}`,
  background: C.bg4, color: C.text, fontSize: 12, fontFamily: 'inherit',
  boxSizing: 'border-box', width: '100%', outline: 'none',
};
const selectCss = { ...inputCss, cursor: 'pointer' };

const PrimaryBtn = ({ onClick, disabled, loading, children }) => (
  <button onClick={onClick} disabled={disabled || loading} style={{
    padding: '7px 18px', borderRadius: 6, fontSize: 12, fontWeight: 600, flexShrink: 0,
    background: (disabled || loading) ? C.bg4 : C.accent,
    color: (disabled || loading) ? C.text4 : '#fff',
    border: 'none', cursor: (disabled || loading) ? 'not-allowed' : 'pointer',
    opacity: loading ? 0.7 : 1,
  }}>
    {loading ? 'Loading…' : children}
  </button>
);

const GhostBtn = ({ onClick, children, style }) => (
  <button onClick={onClick} style={{
    padding: '4px 11px', borderRadius: 6, fontSize: 11, fontWeight: 500,
    background: C.bg4, color: C.text3, border: `1px solid ${C.border2}`,
    cursor: 'pointer', ...style,
  }}>
    {children}
  </button>
);

function LastFetched({ ts, onRefresh }) {
  if (!ts) return null;
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 11, color: C.text4 }}>
      Last fetched: {fmtUTC(ts)}
      <GhostBtn onClick={onRefresh} style={{ padding: '2px 8px', fontSize: 10 }}>⟳ Refresh</GhostBtn>
    </div>
  );
}

// ── TAB 1: Memory Inspector ───────────────────────────────────────────────────

function MessageBubble({ msg }) {
  const isUser = msg.role === 'user';
  const [sqlOpen, setSqlOpen] = useState(false);
  const sql = msg.thought_process?.sql || msg.thought_process?.query;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', alignItems: isUser ? 'flex-end' : 'flex-start', marginBottom: 10 }}>
      <div style={{
        maxWidth: '80%', padding: '9px 12px', borderRadius: isUser ? '12px 12px 4px 12px' : '12px 12px 12px 4px',
        background: isUser ? C.accent3 : C.bg4, border: `1px solid ${isUser ? C.accent + '55' : C.border2}`,
        color: isUser ? C.accent4 : C.text,
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 4 }}>
          <span style={{ fontSize: 10, fontWeight: 700, textTransform: 'uppercase', color: isUser ? C.accent2 : C.teal }}>{msg.role}</span>
          {msg.has_chart_data && <span title="Has chart data" style={{ fontSize: 11 }}>📊</span>}
          {sql && (
            <button onClick={() => setSqlOpen(v => !v)} style={{ fontSize: 10, color: C.purple, background: 'none', border: 'none', cursor: 'pointer', padding: 0 }}>
              {sqlOpen ? '▲ SQL' : '▼ SQL'}
            </button>
          )}
          <span style={{ fontSize: 10, color: C.text4, marginLeft: 'auto' }}>{relativeTime(msg.created_at)}</span>
          {msg.id && <span style={{ fontSize: 10, color: C.text4, fontFamily: 'monospace' }}>#{msg.id}</span>}
        </div>
        <div style={{ fontSize: 12, lineHeight: 1.5, whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{msg.content}</div>
        {sqlOpen && sql && <SqlBlock sql={sql} />}
      </div>
    </div>
  );
}

function Tier1Card({ tier }) {
  if (!tier) return null;
  const msgs = tier.messages || [];
  return (
    <Card style={{ borderLeft: `3px solid ${C.green}` }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 14 }}>
        <span style={{ fontSize: 13, fontWeight: 700, color: C.text }}>Active Context</span>
        <span style={{ fontSize: 11, padding: '2px 8px', borderRadius: 99, background: C.green + '22', color: C.green, border: `1px solid ${C.green}44`, fontWeight: 700 }}>LIVE</span>
        <span style={{ fontSize: 12, color: C.text3 }}>{tier.count ?? msgs.length} of ? turns sent to LLM verbatim</span>
      </div>
      <div style={{ fontSize: 11, color: C.text4, marginBottom: 10, fontStyle: 'italic' }}>{tier.description}</div>
      {msgs.length === 0 ? <div style={{ color: C.text4, fontSize: 12 }}>No messages in this tier.</div> : msgs.map(m => <MessageBubble key={m.id} msg={m} />)}
    </Card>
  );
}

function Tier2Card({ tier }) {
  if (!tier) return null;
  const [oldOpen, setOldOpen] = useState(false);
  const olderMsgs = tier.older_messages || [];
  const hasSummary = !!tier.summary;
  if (!hasSummary && (tier.older_turn_count === 0 || !tier.older_turn_count)) return null;

  return (
    <Card style={{ borderLeft: `3px solid ${C.blue}` }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
        <span style={{ fontSize: 13, fontWeight: 700, color: C.text }}>Compacted Summary</span>
        <span style={{ fontSize: 11, padding: '2px 8px', borderRadius: 99, background: C.blue + '22', color: C.blue, border: `1px solid ${C.blue}44`, fontWeight: 700 }}>COMPACTED</span>
        <span style={{ fontSize: 12, color: C.text3 }}>{tier.older_turn_count ?? 0} older turns condensed</span>
      </div>
      {/* Redis info */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '6px 10px', borderRadius: 6, background: C.bg4, border: `1px solid ${C.border2}`, marginBottom: 12, flexWrap: 'wrap' }}>
        <span style={{ fontSize: 11, color: C.text3 }}>
          Redis key: <span style={{ fontFamily: 'monospace', color: C.text2 }}>{tier.redis_cache_key || '—'}</span>
        </span>
        {tier.cache_hit === true && (
          <span style={{ fontSize: 11, color: C.green, fontWeight: 700 }}>✓ Cache HIT</span>
        )}
        {tier.cache_hit === false && (
          <span style={{ fontSize: 11, color: C.yellow, fontWeight: 600 }}>⚠ Cache MISS — will regenerate</span>
        )}
        <span style={{ fontSize: 11, color: C.text4 }}>TTL: 24h</span>
      </div>
      {/* Summary */}
      {hasSummary ? (
        <blockquote style={{
          margin: '0 0 12px 0', padding: '10px 14px',
          background: C.blueBg, border: `1px solid ${C.blue}33`,
          borderLeft: `3px solid ${C.blue}`, borderRadius: '0 6px 6px 0',
          fontSize: 12, color: C.text2, lineHeight: 1.6, fontStyle: 'italic',
        }}>
          {tier.summary}
        </blockquote>
      ) : (
        <div style={{ color: C.text4, fontSize: 12, marginBottom: 12 }}>No summary yet (fewer than 11 turns total)</div>
      )}
      {/* Older messages collapsible */}
      {olderMsgs.length > 0 && (
        <div>
          <button onClick={() => setOldOpen(v => !v)} style={{ fontSize: 11, color: C.text3, background: 'none', border: 'none', cursor: 'pointer', padding: 0 }}>
            {oldOpen ? `▲ Hide older messages` : `▼ Show older messages (${olderMsgs.length})`}
          </button>
          {oldOpen && <div style={{ marginTop: 10 }}>{olderMsgs.map(m => <MessageBubble key={m.id} msg={m} />)}</div>}
        </div>
      )}
    </Card>
  );
}

function Tier3Card({ tier }) {
  if (!tier) return null;
  const queries = tier.sql_queries || [];
  return (
    <Card style={{ borderLeft: `3px solid ${C.purple}` }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
        <span style={{ fontSize: 13, fontWeight: 700, color: C.text }}>SQL History</span>
        <span style={{ fontSize: 11, padding: '2px 8px', borderRadius: 99, background: C.purple + '22', color: C.purple, border: `1px solid ${C.purple}44`, fontWeight: 700 }}>STRUCTURED</span>
        <span style={{ fontSize: 12, color: C.text3 }}>{tier.assistant_messages_with_sql ?? queries.length} queries embedded in thought_process</span>
      </div>
      <div style={{ fontSize: 11, color: C.text4, marginBottom: 12, fontStyle: 'italic' }}>{tier.description}</div>
      {queries.length === 0 ? (
        <div style={{ color: C.text4, fontSize: 12 }}>No SQL queries found in thought_process.</div>
      ) : (
        [...queries].reverse().map((q, i) => (
          <div key={i} style={{ marginBottom: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
              <span style={{ fontSize: 11, color: C.text4 }}>msg #{q.message_id}</span>
              <span style={{ fontSize: 11, color: C.text3 }}>·</span>
              <span style={{ fontSize: 11, color: C.text3 }}>{fmtDate(q.created_at)}</span>
            </div>
            <SqlBlock sql={q.sql} />
          </div>
        ))
      )}
    </Card>
  );
}

function SessionsList({ selectedId, onSelect }) {
  const [sessions, setSessions] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const res = await nlFetch('/sessions');
      const arr = Array.isArray(res) ? res : (res.sessions || res.items || []);
      setSessions(arr);
      setFetchedAt(new Date());
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, []);

  useEffect(() => { load(); }, [load]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '0 0 10px 0', flexShrink: 0 }}>
        <span style={{ fontSize: 11, fontWeight: 700, color: C.text3, textTransform: 'uppercase', letterSpacing: '0.05em' }}>
          Sessions {sessions ? `(${sessions.length})` : ''}
        </span>
        <GhostBtn onClick={load} style={{ padding: '2px 8px', fontSize: 10 }}>⟳</GhostBtn>
      </div>
      {loading && <Spinner />}
      {error && <ErrorBox msg={error} />}
      {sessions && sessions.length === 0 && <Empty icon="💬" msg="No sessions found" />}
      <div style={{ flex: 1, overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: 4 }}>
        {(sessions || []).map((s) => {
          const id = s.id ?? s.session_id;
          const isActive = String(selectedId) === String(id);
          return (
            <button key={id} onClick={() => onSelect(id)} style={{
              padding: '9px 11px', borderRadius: 7, cursor: 'pointer', textAlign: 'left',
              background: isActive ? C.accent3 : C.bg3,
              border: `1px solid ${isActive ? C.accent : C.border2}`,
              transition: 'all .12s', flexShrink: 0,
            }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 3 }}>
                <span style={{ fontSize: 12, fontWeight: 600, color: isActive ? C.accent4 : C.text }}>
                  #{id}
                </span>
                {s.message_count != null && (
                  <span style={{ fontSize: 10, padding: '1px 5px', borderRadius: 99, background: C.bg4, color: C.text4, border: `1px solid ${C.border2}` }}>
                    {s.message_count} msgs
                  </span>
                )}
              </div>
              {s.session_name && (
                <div style={{ fontSize: 11, color: C.text3, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: '100%' }}>
                  {s.session_name}
                </div>
              )}
              <div style={{ display: 'flex', gap: 6, marginTop: 3, flexWrap: 'wrap' }}>
                {s.connection_id && <span style={{ fontSize: 10, color: C.text4 }}>conn #{s.connection_id}</span>}
                <span style={{ fontSize: 10, color: C.text4, marginLeft: 'auto' }}>
                  {relativeTime(s.last_message_at || s.updated_at || s.created_at)}
                </span>
              </div>
            </button>
          );
        })}
      </div>
      {fetchedAt && (
        <div style={{ fontSize: 10, color: C.text4, paddingTop: 8, flexShrink: 0 }}>
          {fmtUTC(fetchedAt)}
        </div>
      )}
    </div>
  );
}

function TabMemory() {
  const [selectedId, setSelectedId] = useState(null);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);

  const loadMemory = useCallback(async (id) => {
    if (!id) return;
    setLoading(true); setError(null); setData(null);
    try {
      const res = await nlFetch(`/session/${encodeURIComponent(id)}/memory`);
      setData(res);
      setFetchedAt(new Date());
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, []);

  const handleSelect = (id) => {
    setSelectedId(id);
    loadMemory(id);
  };

  const sess = data?.session;
  const layers = data?.memory_layers || {};
  const totals = data?.totals || {};

  return (
    <div style={{ display: 'flex', gap: 16, minHeight: 600 }}>
      {/* Sessions list — left panel */}
      <div style={{
        flex: '0 0 240px', background: C.bg2, border: `1px solid ${C.border2}`,
        borderRadius: 10, padding: '12px 12px 12px 12px', display: 'flex', flexDirection: 'column', overflow: 'hidden',
      }}>
        <SessionsList selectedId={selectedId} onSelect={handleSelect} />
      </div>

      {/* Memory detail — right panel */}
      <div style={{ flex: 1, minWidth: 0 }}>
        {!selectedId && (
          <Empty icon="👈" msg="Select a session on the left to inspect its memory tiers" />
        )}
        {loading && <Spinner label="Fetching memory tiers…" />}
        {error && <ErrorBox msg={error} />}

        {data && !loading && (
          <>
            {/* Session info bar */}
            <div style={{
              display: 'flex', alignItems: 'center', gap: 10, padding: '8px 14px',
              background: C.bg4, border: `1px solid ${C.border2}`, borderRadius: 8,
              marginBottom: 16, flexWrap: 'wrap', fontSize: 12,
            }}>
              {sess?.id && <span style={{ color: C.text }}>Session <span style={{ fontWeight: 700, color: C.accent2 }}>#{sess.id}</span></span>}
              {sess?.connection_id && <span style={{ color: C.text3 }}>· Connection <span style={{ color: C.text2 }}>#{sess.connection_id}</span></span>}
              {totals.total_messages != null && <span style={{ color: C.text3 }}>· <span style={{ color: C.text2 }}>{totals.total_messages}</span> messages ({totals.user_messages}↑ {totals.assistant_messages}↓)</span>}
              {sess?.created_at && <span style={{ color: C.text4 }}>· Created {fmtDate(sess.created_at)}</span>}
              <div style={{ marginLeft: 'auto' }}><LastFetched ts={fetchedAt} onRefresh={() => loadMemory(selectedId)} /></div>
            </div>

            <Tier1Card tier={layers.tier_1_recent} />
            <Tier2Card tier={layers.tier_2_compacted} />
            <Tier3Card tier={layers.tier_3_structured} />

            {!layers.tier_1_recent && !layers.tier_2_compacted && !layers.tier_3_structured && (
              <Empty icon="🧠" msg="This session has no messages yet." />
            )}
          </>
        )}
      </div>
    </div>
  );
}

// ── TAB 2: KB Context Inspector ───────────────────────────────────────────────

// ── KB type metadata — covers both spec names and actual API names ─────────────
const TYPE_META = {
  table:            { icon: '🗄',  label: 'Tables',            color: '#60a5fa' },
  column:           { icon: '📋',  label: 'Columns',           color: '#34d399' },
  join:             { icon: '🔗',  label: 'Joins',             color: '#fbbf24' },
  metric:           { icon: '📊',  label: 'Metrics',           color: '#f472b6' },
  constraint:       { icon: '🛡',  label: 'Constraints',       color: '#fb923c' },
  derived_logic:    { icon: '⚙️',  label: 'Derived Logic',     color: '#a78bfa' },
  query_pattern:    { icon: '📝',  label: 'Query Patterns',    color: '#2dd4bf' },
  mandatory_filter: { icon: '🔒',  label: 'Mandatory Filters', color: '#f87171' },
  business_rule:    { icon: '📜',  label: 'Business Rules',    color: '#fb923c' },
  role_mapping:     { icon: '👤',  label: 'Role Mappings',     color: '#60a5fa' },
  flow:             { icon: '🔄',  label: 'Flows',             color: '#34d399' },
  kpi:              { icon: '🎯',  label: 'KPIs',              color: '#f59e0b' },
};

// ── Universal KB payload item — works for any type from records_by_type ───────

function sdTitle(type, sd) {
  if (!sd) return '—';
  return sd.role_name || sd.flow_name || sd.rule_id || sd.metric_name || sd.kpi_name
    || sd.pattern_name || sd.table_name || sd.tablename || sd.column || sd.column_name
    || sd.left_table || (sd.description ? sd.description.slice(0, 50) : null) || '—';
}

function FlowStages({ stages }) {
  if (!Array.isArray(stages) || stages.length === 0) return null;
  return (
    <div style={{ marginTop: 8 }}>
      <div style={{ fontSize: 10, fontWeight: 700, color: C.text4, textTransform: 'uppercase', marginBottom: 4 }}>Stages</div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
        {stages.map((s, i) => (
          <span key={i} style={{
            fontSize: 11, padding: '2px 8px', borderRadius: 99,
            background: s.is_terminal ? C.yellow + '22' : C.bg4,
            color: s.is_terminal ? C.yellow : C.text2,
            border: `1px solid ${s.is_terminal ? C.yellow + '44' : C.border2}`,
          }}>
            {i + 1}. {s.name || s}{s.is_terminal ? ' ⚑' : ''}
          </span>
        ))}
      </div>
    </div>
  );
}

function KbPayloadItem({ item }) {
  const [expanded, setExpanded] = useState(false);
  // item shape: { id: "uuid", payload: { type, confidence, status, tables, columns, structureddata, ... } }
  const payload = item.payload || item;
  const sd = payload.structureddata || {};
  const type = payload.type || '';
  const meta = TYPE_META[type] || {};
  const title = sdTitle(type, sd);

  const statusColor = payload.status === 'accepted' ? C.green
    : payload.status === 'pending' ? C.yellow
    : payload.status === 'rejected' ? C.red : C.text3;

  return (
    <Card style={{ marginBottom: 6 }}>
      {/* Header row */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8, flexWrap: 'wrap' }}>
        <span style={{ fontSize: 13, fontWeight: 700, color: C.text, flex: '1 1 120px', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {title}
        </span>
        {payload.confidence != null && <ConfBar value={payload.confidence} />}
        {payload.status && (
          <span style={{ fontSize: 10, padding: '2px 7px', borderRadius: 99, fontWeight: 700, background: statusColor + '22', color: statusColor, border: `1px solid ${statusColor}44`, flexShrink: 0 }}>
            {payload.status}
          </span>
        )}
        {payload.id && <span style={{ fontSize: 10, color: C.text4, fontFamily: 'monospace', flexShrink: 0 }}>{payload.id}</span>}
      </div>

      {/* Tables/columns tags */}
      {(payload.tables?.length > 0 || payload.columns?.length > 0) && (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, marginBottom: 8 }}>
          {(payload.tables || []).map(t => <Tag key={t} label={t} color={C.blue} />)}
          {(payload.columns || []).map(col => <Tag key={col} label={col} color={C.teal} />)}
        </div>
      )}

      {/* Description */}
      {sd.description && (
        <div style={{ fontSize: 12, color: C.text2, lineHeight: 1.5, marginBottom: 8 }}>{sd.description}</div>
      )}

      {/* Type-specific highlights */}
      {type === 'role_mapping' && (
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          {sd.table && <Tag label={sd.table} color={C.blue} />}
          {sd.match_type && <Tag label={sd.match_type} color={C.purple} />}
          {sd.bound != null && <Tag label={sd.bound ? 'bound' : 'unbound'} color={sd.bound ? C.green : C.text4} />}
        </div>
      )}

      {type === 'flow' && (
        <>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 4 }}>
            {sd.stage_count != null && <Tag label={`${sd.stage_count} stages`} color={C.teal} />}
            {sd.primary_table && <Tag label={sd.primary_table} color={C.blue} />}
            {sd.status_column && <Tag label={sd.status_column} color={C.text3} />}
            {sd.has_schema_binding != null && <Tag label={sd.has_schema_binding ? 'schema-bound' : 'unbound'} color={sd.has_schema_binding ? C.green : C.text4} />}
          </div>
          {Array.isArray(sd.terminal_states) && sd.terminal_states.length > 0 && (
            <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', marginBottom: 4 }}>
              <span style={{ fontSize: 10, color: C.text4, alignSelf: 'center' }}>terminals:</span>
              {sd.terminal_states.map(s => <Tag key={s} label={s} color={C.yellow} />)}
            </div>
          )}
          <FlowStages stages={sd.stages} />
        </>
      )}

      {type === 'business_rule' && (
        <>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: sd.sql_hint ? 8 : 0 }}>
            {sd.rule_type && <Tag label={sd.rule_type} color={C.purple} />}
            {sd.has_schema_binding != null && <Tag label={sd.has_schema_binding ? 'schema-bound' : 'unbound'} color={sd.has_schema_binding ? C.green : C.text4} />}
            {Array.isArray(sd.affected_tables) && sd.affected_tables.map(t => <Tag key={t} label={t} color={C.blue} />)}
          </div>
          {sd.sql_hint && <SqlBlock sql={sd.sql_hint} copyable />}
        </>
      )}

      {type === 'join' && sd.join_sql && <SqlBlock sql={sd.join_sql} copyable />}
      {type === 'metric' && sd.formula && <SqlBlock sql={sd.formula} copyable />}
      {type === 'query_pattern' && sd.example_sql && <SqlBlock sql={sd.example_sql} copyable />}
      {type === 'mandatory_filter' && sd.filter_sql && (
        <div style={{ padding: '6px 10px', borderRadius: 4, fontSize: 11, fontFamily: 'monospace', background: C.redBg, border: `1px solid ${C.red}33`, color: C.red }}>
          {sd.filter_sql}
        </div>
      )}

      {/* Expand for full structureddata */}
      <button onClick={() => setExpanded(v => !v)} style={{ fontSize: 11, color: C.accent2, background: 'none', border: 'none', cursor: 'pointer', padding: 0, marginTop: 8, display: 'block' }}>
        {expanded ? '▲ Hide fields' : `▶ All fields`}
      </button>
      {expanded && (
        <pre style={{ margin: '6px 0 0', padding: '8px 10px', fontSize: 10, color: C.text2, background: '#0a0d14', border: `1px solid ${C.border2}`, borderRadius: 6, overflowX: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-all', maxHeight: 240 }}>
          {JSON.stringify(sd, null, 2)}
        </pre>
      )}
    </Card>
  );
}

function DynamicKbSection({ typeName, section }) {
  const [open, setOpen] = useState(true);
  if (!section) return null;

  const count = section.count ?? section.items?.length ?? 0;
  const items = section.items || [];
  const meta = TYPE_META[typeName] || { icon: '📦', label: typeName, color: C.accent2 };
  const color = meta.color;
  const hasError = !!section.error;

  return (
    <div style={{ marginBottom: 10 }}>
      <button onClick={() => setOpen(v => !v)} style={{
        width: '100%', display: 'flex', alignItems: 'center', gap: 8,
        padding: '9px 12px', borderRadius: 7, cursor: 'pointer', textAlign: 'left',
        background: count > 0 ? color + '10' : C.bg3,
        border: `1px solid ${count > 0 ? color + '33' : C.border2}`,
        color: C.text,
      }}>
        <span style={{ fontSize: 14 }}>{meta.icon}</span>
        <span style={{ fontSize: 12, fontWeight: 700 }}>{meta.label}</span>
        <span style={{
          fontSize: 11, padding: '1px 7px', borderRadius: 99, fontWeight: 700,
          background: (count > 0 ? color : C.text4) + '22',
          color: count > 0 ? color : C.text4,
          border: `1px solid ${(count > 0 ? color : C.text4) + '33'}`,
        }}>
          {count}
        </span>
        {hasError && <span style={{ fontSize: 11, color: C.yellow }}>⚠ unavailable</span>}
        <span style={{ marginLeft: 'auto', fontSize: 11, color: C.text4 }}>{open ? '▲' : '▼'}</span>
      </button>

      {open && (
        <div style={{ padding: '8px 4px 0 4px' }}>
          {hasError && (
            <div style={{ background: C.yellowBg, border: `1px solid ${C.yellow}44`, borderRadius: 6, padding: '8px 12px', color: C.yellow, fontSize: 12, marginBottom: 8 }}>
              ⚠ KB unavailable: {section.error}
            </div>
          )}
          {!hasError && items.length === 0 && (
            <div style={{ color: C.text4, fontSize: 12, padding: '6px 4px' }}>No records for this type.</div>
          )}
          {items.map((item, i) => <KbPayloadItem key={item.id || i} item={item} />)}
        </div>
      )}
    </div>
  );
}

function TabKbContext() {
  const [query, setQuery] = useState('');
  const [company, setCompany] = useState('');
  const [tables, setTables] = useState('');
  const [limit, setLimit] = useState('20');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);

  const search = useCallback(async () => {
    setLoading(true); setError(null); setData(null);
    try {
      const qs = new URLSearchParams();
      if (query.trim()) qs.set('query', query.trim());
      if (company.trim()) qs.set('company_code', company.trim());
      if (tables.trim()) qs.set('tables', tables.trim());
      if (limit) qs.set('limit', limit);
      const res = await nlFetch(`/kb-context${qs.toString() ? `?${qs}` : ''}`);
      setData(res);
      setFetchedAt(new Date());
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, [query, company, tables, limit]);

  useEffect(() => { search(); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // Response uses records_by_type, not results
  const recordsByType = data?.records_by_type || {};
  const typeEntries = Object.entries(recordsByType);
  const totalRecords = data?.total_records ?? typeEntries.reduce((s, [, v]) => s + (v?.count ?? 0), 0);
  const isBrowseMode = data?.mode === 'browse_all' || !query.trim();

  return (
    <div>
      {/* Filter bar */}
      <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'flex-end', marginBottom: 16 }}>
        <div style={{ flex: '2 1 220px' }}>
          <Label>Query <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(optional — omit to browse all records)</span></Label>
          <input style={inputCss} value={query} onChange={e => setQuery(e.target.value)}
            onKeyDown={e => e.key === 'Enter' && search()} placeholder="e.g. total revenue last month" />
        </div>
        <div style={{ flex: '1 1 130px' }}>
          <Label>Company Code <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(auto from JWT)</span></Label>
          <input style={inputCss} value={company} onChange={e => setCompany(e.target.value)}
            onKeyDown={e => e.key === 'Enter' && search()} placeholder="override…" />
        </div>
        <div style={{ flex: '1 1 130px' }}>
          <Label>Tables</Label>
          <input style={inputCss} value={tables} onChange={e => setTables(e.target.value)} placeholder="orders,customers" />
        </div>
        <div style={{ flex: '0 0 90px' }}>
          <Label>Limit</Label>
          <select style={selectCss} value={limit} onChange={e => setLimit(e.target.value)}>
            <option value="">No limit</option>
            {[5, 10, 20, 50, 100].map(n => <option key={n} value={n}>{n}</option>)}
          </select>
        </div>
        <PrimaryBtn onClick={search} loading={loading}>
          {isBrowseMode ? 'Browse KB' : 'Search KB'}
        </PrimaryBtn>
      </div>

      {loading && <Spinner label={isBrowseMode ? 'Loading all KB records…' : 'Searching KB types…'} />}
      {error && <ErrorBox msg={error} />}

      {data && !loading && (
        <>
          {/* Summary bar */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 14, flexWrap: 'wrap' }}>
            <span style={{
              fontSize: 11, padding: '3px 9px', borderRadius: 99, fontWeight: 700,
              background: isBrowseMode ? C.teal + '22' : C.accent + '22',
              color: isBrowseMode ? C.teal : C.accent2,
              border: `1px solid ${isBrowseMode ? C.teal + '44' : C.accent + '44'}`,
            }}>
              {isBrowseMode ? '📂 Browse' : '🔍 Search'}
            </span>
            {data.company_code && <span style={{ fontSize: 11, color: C.text3 }}>company: <span style={{ color: C.text2, fontFamily: 'monospace' }}>{data.company_code}</span></span>}
            {data.query && <span style={{ fontSize: 12, color: C.text3, fontStyle: 'italic' }}>"{data.query}"</span>}
            <span style={{ fontSize: 12, fontWeight: 600, color: C.text }}>{totalRecords} records</span>
            {data.kb_collection && <span style={{ fontFamily: 'monospace', fontSize: 10, color: C.text4 }}>{data.kb_collection}</span>}
            <div style={{ marginLeft: 'auto' }}><LastFetched ts={fetchedAt} onRefresh={search} /></div>
          </div>

          {typeEntries.length === 0 && (
            <div style={{ background: C.yellowBg, border: `1px solid ${C.yellow}44`, borderRadius: 8, padding: '12px 16px', color: C.yellow, fontSize: 12 }}>
              No records found in KB. Has the KB pipeline been run for this company?
            </div>
          )}

          {/* Dynamic sections — one per type returned */}
          {typeEntries.map(([typeName, section]) => (
            <DynamicKbSection key={typeName} typeName={typeName} section={section} />
          ))}
        </>
      )}
    </div>
  );
}

// ── TAB 3: Persona Inspector ──────────────────────────────────────────────────

function PersonaLayerCard({ label, sublabel, obj, borderColor, priority = 'lowest' }) {
  if (!obj) return null;
  const hasContent = obj.general_prompt || obj.technical_prompt;
  const priorityLabel = priority === 'highest' ? { text: 'HIGHEST PRIORITY', color: C.gold }
    : priority === 'mid' ? { text: 'OVERRIDES INDUSTRY', color: C.blue }
    : { text: 'LOWEST PRIORITY', color: C.text3 };

  return (
    <Card style={{ borderLeft: `3px solid ${borderColor}`, marginBottom: 14 }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', marginBottom: 12 }}>
        <div>
          <div style={{ fontSize: 12, fontWeight: 700, color: borderColor, textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: 2 }}>{label}</div>
          {sublabel && <div style={{ fontSize: 11, color: C.text3 }}>{sublabel}</div>}
        </div>
        <span style={{ fontSize: 10, padding: '2px 7px', borderRadius: 99, fontWeight: 700, background: priorityLabel.color + '22', color: priorityLabel.color, border: `1px solid ${priorityLabel.color}33` }}>
          {priorityLabel.text}
        </span>
      </div>
      {!hasContent ? (
        <div style={{ fontSize: 12, color: C.text4, fontStyle: 'italic' }}>No overrides configured at this layer</div>
      ) : (
        <>
          <div style={{ marginBottom: 10 }}>
            <div style={{ fontSize: 11, fontWeight: 700, color: C.text4, textTransform: 'uppercase', marginBottom: 4 }}>General Prompt</div>
            {obj.general_prompt
              ? <div style={{ fontSize: 12, color: C.text2, lineHeight: 1.6, padding: '8px 10px', background: C.bg4, borderRadius: 6, border: `1px solid ${C.border2}` }}>{obj.general_prompt}</div>
              : <span style={{ fontSize: 11, color: C.text4 }}>—</span>
            }
          </div>
          <div>
            <div style={{ fontSize: 11, fontWeight: 700, color: C.text4, textTransform: 'uppercase', marginBottom: 4 }}>Technical Prompt</div>
            {obj.technical_prompt
              ? <pre style={{ margin: 0, fontSize: 11, color: C.text2, lineHeight: 1.6, padding: '8px 10px', background: C.bg4, borderRadius: 6, border: `1px solid ${C.border2}`, fontFamily: "'Courier New', monospace", whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{obj.technical_prompt}</pre>
              : <span style={{ fontSize: 11, color: C.text4 }}>—</span>
            }
          </div>
        </>
      )}
    </Card>
  );
}

function EffectivePromptBlock({ hierarchy }) {
  const lines = [];
  const addLayer = (name, obj) => {
    if (!obj) return;
    if (!obj.general_prompt && !obj.technical_prompt) return;
    lines.push(`${name} PROMPT CONTEXT:`);
    if (obj.general_prompt) lines.push(`- General: ${obj.general_prompt}`);
    if (obj.technical_prompt) lines.push(`- Technical: ${obj.technical_prompt}`);
    lines.push('');
  };
  addLayer('INDUSTRY', hierarchy?.industry);
  addLayer('COMPANY', hierarchy?.company);
  addLayer('USER', hierarchy?.user);
  const text = lines.join('\n').trim();

  const [copied, setCopied] = useState(false);
  const copy = () => { copyText(text); setCopied(true); setTimeout(() => setCopied(false), 1500); };

  return (
    <div style={{ border: `1px solid ${C.border2}`, borderRadius: 8, overflow: 'hidden' }}>
      <div style={{ background: C.bg4, padding: '8px 12px', display: 'flex', alignItems: 'center', justifyContent: 'space-between', borderBottom: `1px solid ${C.border2}` }}>
        <span style={{ fontSize: 12, fontWeight: 700, color: C.text2 }}>Effective Prompt Block</span>
        <span style={{ fontSize: 11, color: C.text4 }}>mirrors what the agent receives</span>
        <button onClick={copy} style={{ fontSize: 10, padding: '2px 8px', borderRadius: 4, background: copied ? C.green + '22' : C.bg3, color: copied ? C.green : C.text3, border: `1px solid ${copied ? C.green + '44' : C.border2}`, cursor: 'pointer' }}>
          {copied ? '✓ copied' : 'copy'}
        </button>
      </div>
      {text ? (
        <pre style={{ margin: 0, padding: '14px 16px', fontSize: 12, color: C.text2, background: C.bg2, fontFamily: "'Courier New', monospace", whiteSpace: 'pre-wrap', wordBreak: 'break-word', lineHeight: 1.7 }}>
          {text}
        </pre>
      ) : (
        <div style={{ padding: '14px 16px', fontSize: 12, color: C.text4, fontStyle: 'italic' }}>No prompt overrides at any layer.</div>
      )}
    </div>
  );
}

function TabPersona() {
  const [company, setCompany] = useState('');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);

  const load = useCallback(async () => {
    setLoading(true); setError(null); setData(null);
    try {
      const qs = company.trim() ? `?company_code=${encodeURIComponent(company.trim())}` : '';
      const res = await nlFetch(`/persona${qs}`);
      setData(res);
      setFetchedAt(new Date());
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, [company]);

  // Auto-load on mount — company auto-resolved from JWT
  useEffect(() => { load(); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const h = data?.persona_hierarchy || {};

  return (
    <div>
      <div style={{ display: 'flex', gap: 12, alignItems: 'flex-end', marginBottom: 20 }}>
        <div style={{ flex: 1 }}>
          <Label>Company Code <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(auto from JWT — override below)</span></Label>
          <input style={inputCss} value={company} onChange={e => setCompany(e.target.value)}
            onKeyDown={e => e.key === 'Enter' && load()} placeholder="leave blank to use your company" />
        </div>
        <PrimaryBtn onClick={load} loading={loading}>Reload Persona</PrimaryBtn>
      </div>

      {loading && <Spinner label="Resolving persona hierarchy…" />}
      {error && <ErrorBox msg={error} />}

      {data && !loading && (
        <>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
            <div style={{ fontSize: 12, color: C.text3 }}>
              {data.company_code && <span>Company: <span style={{ color: C.text2, fontFamily: 'monospace' }}>{data.company_code}</span></span>}
              {data.resolution_note && <span style={{ fontStyle: 'italic', color: C.text4, marginLeft: 8 }}>{data.resolution_note}</span>}
            </div>
            <LastFetched ts={fetchedAt} onRefresh={load} />
          </div>

          <PersonaLayerCard
            label={`User Layer — user_id: ${data.user_id ?? h.user?.id ?? '?'}`}
            sublabel="Specific to you"
            obj={h.user}
            borderColor={C.gold}
            priority="highest"
          />
          <PersonaLayerCard
            label={`Company Layer — ${h.company?.title || h.company?.company_code || data.company_code || '—'}`}
            sublabel={h.company?.industry_code ? `Industry: ${h.company.industry_code}` : undefined}
            obj={h.company}
            borderColor={C.blue}
            priority="mid"
          />
          <PersonaLayerCard
            label={`Industry Layer — ${h.industry?.name || h.industry?.code || '—'}`}
            sublabel="Baseline defaults"
            obj={h.industry}
            borderColor={C.border3}
            priority="lowest"
          />

          <div style={{ marginTop: 20 }}>
            <EffectivePromptBlock hierarchy={h} />
          </div>
        </>
      )}
    </div>
  );
}

// ── TAB 4: Qdrant Inspector ───────────────────────────────────────────────────

function CollectionsTable({ collections }) {
  return (
    <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
      <thead>
        <tr style={{ borderBottom: `1px solid ${C.border2}` }}>
          {['Collection Name', 'Points', 'Vectors', 'Status'].map(h => (
            <th key={h} style={{ padding: '8px 12px', textAlign: 'left', fontSize: 11, fontWeight: 700, color: C.text3, textTransform: 'uppercase', letterSpacing: '0.04em' }}>{h}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {collections.map((col, i) => {
          const name = col.name || col.collection_name || `Collection ${i + 1}`;
          const points = col.points_count ?? col.count ?? null;
          const vectors = col.indexed_vectors_count ?? col.vectors_count ?? null;
          const status = col.status || '';
          const isEmpty = points === 0;
          const isGreen = String(status).toUpperCase().includes('GREEN');
          const hasError = !!col.error;

          return (
            <tr key={i} style={{
              borderBottom: `1px solid ${C.border2}`,
              background: isEmpty ? C.redBg + '55' : hasError ? C.yellowBg : 'transparent',
            }}>
              <td style={{ padding: '10px 12px', fontFamily: 'monospace', color: hasError ? C.yellow : C.text }}>
                {name}
                {hasError && <div style={{ fontSize: 11, color: C.yellow, marginTop: 2 }}>⚠ {col.error}</div>}
              </td>
              <td style={{ padding: '10px 12px', color: isEmpty ? C.red : C.text, fontFamily: 'monospace', fontWeight: isEmpty ? 600 : 400 }}>
                {points != null ? points.toLocaleString() : '—'}
                {isEmpty && <span title="KB pipeline has not run or produced no records for this collection" style={{ cursor: 'help', marginLeft: 4 }}>⚠</span>}
              </td>
              <td style={{ padding: '10px 12px', color: C.text2, fontFamily: 'monospace' }}>{vectors != null ? vectors.toLocaleString() : '—'}</td>
              <td style={{ padding: '10px 12px' }}>
                {hasError
                  ? <span style={{ color: C.red }}>⛔ error</span>
                  : isGreen
                    ? <span style={{ color: C.green }}>🟢 GREEN</span>
                    : status
                      ? <span style={{ color: C.yellow }}>🟡 {status}</span>
                      : '—'}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function QdrantRecordCard({ record, index }) {
  const [expanded, setExpanded] = useState(false);
  const payload = record.payload || {};
  const type = payload.type || payload.record_type || '';
  const structured = payload.structureddata || payload.structured_data || {};
  const title = structured.table_name || structured.table || payload.tablename || payload.table
    || payload.metric_name || payload.column || `Record ${index + 1}`;
  const confidence = payload.confidence;
  const status = payload.status || '';
  const statusColor = status === 'accepted' ? C.green : status === 'pending' ? C.yellow : status === 'rejected' ? C.red : C.text3;

  return (
    <Card>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8, flexWrap: 'wrap' }}>
        <span style={{ fontSize: 13, fontWeight: 700, color: C.text, flex: '1 1 120px', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{title}</span>
        {type && <Pill label={type} color={TYPE_COLORS[type] || TYPE_COLORS[type + 's'] || C.accent2} />}
        {confidence != null && <ConfBar value={confidence} />}
        {status && (
          <span style={{ fontSize: 11, padding: '2px 8px', borderRadius: 99, fontWeight: 700, background: statusColor + '22', color: statusColor, border: `1px solid ${statusColor}44` }}>
            {status}
          </span>
        )}
        {record.id && <span style={{ fontSize: 10, color: C.text4, fontFamily: 'monospace', marginLeft: 'auto' }}>ID: {String(record.id).slice(0, 12)}</span>}
      </div>

      {/* Summary fields */}
      {payload.embeddingtext && (
        <div style={{ fontSize: 11, color: C.text3, marginBottom: 8, fontStyle: 'italic' }}>{payload.embeddingtext}</div>
      )}
      {structured.business_purpose && (
        <div style={{ fontSize: 12, color: C.text2, marginBottom: 4 }}>{structured.business_purpose}</div>
      )}

      <button onClick={() => setExpanded(v => !v)} style={{ fontSize: 11, color: C.accent2, background: 'none', border: 'none', cursor: 'pointer', padding: 0, marginTop: 4 }}>
        {expanded ? '▲ Hide full payload' : '▶ Show full payload'}
      </button>
      {expanded && (
        <pre style={{ margin: '8px 0 0', padding: '10px 12px', fontSize: 10, color: C.text2, background: '#0a0d14', border: `1px solid ${C.border2}`, borderRadius: 6, overflowX: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-all', maxHeight: 300 }}>
          {JSON.stringify(record.payload, null, 2)}
        </pre>
      )}
    </Card>
  );
}

function TabQdrant() {
  const [subView, setSubView] = useState('collections');
  // Collections state
  const [cols, setCols] = useState(null);
  const [colLoading, setColLoading] = useState(false);
  const [colError, setColError] = useState(null);
  const [colFetchedAt, setColFetchedAt] = useState(null);
  // Browse state
  const [company, setCompany] = useState('');
  const [collection, setCollection] = useState('');
  const [recType, setRecType] = useState('');
  const [browseLimit, setBrowseLimit] = useState('20');
  const [browse, setBrowse] = useState(null);
  const [browseLoading, setBrowseLoading] = useState(false);
  const [browseError, setBrowseError] = useState(null);
  const [browseFetchedAt, setBrowseFetchedAt] = useState(null);

  const loadCollections = useCallback(async () => {
    setColLoading(true); setColError(null);
    try {
      const res = await nlFetch('/qdrant/collections');
      const arr = Array.isArray(res) ? res : (res.collections || res.result || []);
      setCols({ list: arr, total: res.total_collections ?? arr.length, ts: res.timestamp });
      setColFetchedAt(new Date());
    } catch (e) { setColError(e.message); }
    finally { setColLoading(false); }
  }, []);

  useEffect(() => { if (subView === 'collections' && !cols) loadCollections(); }, [subView, cols, loadCollections]);
  useEffect(() => { if (subView === 'browse' && !browse) loadBrowse(); }, [subView]); // eslint-disable-line react-hooks/exhaustive-deps

  const loadBrowse = useCallback(async () => {
    setBrowseLoading(true); setBrowseError(null); setBrowse(null);
    try {
      const qs = new URLSearchParams();
      if (company.trim()) qs.set('company_code', company.trim());
      if (collection.trim()) qs.set('collection', collection.trim());
      if (recType) qs.set('record_type', recType);
      if (browseLimit) qs.set('limit', browseLimit);
      const res = await nlFetch(`/qdrant/search${qs.toString() ? `?${qs}` : ''}`);
      setBrowse(res);
      setBrowseFetchedAt(new Date());
    } catch (e) { setBrowseError(e.message); }
    finally { setBrowseLoading(false); }
  }, [company, collection, recType, browseLimit]);

  const browseResults = browse?.results || browse?.records || (Array.isArray(browse) ? browse : []);
  const resultCount = browse?.result_count ?? browseResults.length;

  return (
    <div>
      {/* Sub-view toggle */}
      <div style={{ display: 'flex', gap: 6, marginBottom: 20 }}>
        {[['collections', '🗂️ Collections'], ['browse', '🔍 Raw Record Browser']].map(([id, label]) => (
          <button key={id} onClick={() => setSubView(id)} style={{
            padding: '7px 16px', borderRadius: 7, fontSize: 12, fontWeight: subView === id ? 700 : 400,
            background: subView === id ? C.accent3 : C.bg3,
            color: subView === id ? C.accent4 : C.text3,
            border: `1px solid ${subView === id ? C.accent : C.border2}`,
            cursor: 'pointer',
          }}>
            {label}
          </button>
        ))}
      </div>

      {/* Collections sub-view */}
      {subView === 'collections' && (
        <div>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
            <div style={{ fontSize: 12, color: C.text3 }}>
              {cols && <span>{cols.total} collection{cols.total !== 1 ? 's' : ''}</span>}
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <LastFetched ts={colFetchedAt} onRefresh={loadCollections} />
            </div>
          </div>
          {colLoading && <Spinner label="Fetching collections…" />}
          {colError && <ErrorBox msg={colError} />}
          {cols && !colLoading && (
            cols.list.length === 0
              ? <Empty msg="No collections found" />
              : <div style={{ background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 8, overflow: 'hidden' }}>
                  <CollectionsTable collections={cols.list} />
                </div>
          )}
          {!cols && !colLoading && !colError && (
            <div style={{ textAlign: 'center', padding: '20px 0' }}>
              <PrimaryBtn onClick={loadCollections}>Load Collections</PrimaryBtn>
            </div>
          )}
        </div>
      )}

      {/* Browse sub-view */}
      {subView === 'browse' && (
        <div>
          <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'flex-end', marginBottom: 20 }}>
            <div style={{ flex: '1 1 130px' }}>
              <Label>Company <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(auto from JWT)</span></Label>
              <input style={inputCss} value={company} onChange={e => setCompany(e.target.value)}
                onKeyDown={e => e.key === 'Enter' && loadBrowse()} placeholder="override…" />
            </div>
            <div style={{ flex: '2 1 200px' }}>
              <Label>Collection (optional)</Label>
              <input style={inputCss} value={collection} onChange={e => setCollection(e.target.value)}
                placeholder="e.g. kb_layer1_knowledge_base" />
            </div>
            <div style={{ flex: '1 1 140px' }}>
              <Label>Type</Label>
              <select style={selectCss} value={recType} onChange={e => setRecType(e.target.value)}>
                {RECORD_TYPES.map(t => <option key={t} value={t}>{t || 'All'}</option>)}
              </select>
            </div>
            <div style={{ flex: '0 0 75px' }}>
              <Label>Limit</Label>
              <select style={selectCss} value={browseLimit} onChange={e => setBrowseLimit(e.target.value)}>
                {[10, 20, 50, 100].map(n => <option key={n} value={n}>{n}</option>)}
              </select>
            </div>
            <PrimaryBtn onClick={loadBrowse} loading={browseLoading}>Browse KB</PrimaryBtn>
          </div>

          {browseLoading && <Spinner label="Scrolling Qdrant payloads…" />}
          {browseError && <ErrorBox msg={browseError} />}

          {browse && !browseLoading && (
            <>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
                <div style={{ fontSize: 12, color: C.text3 }}>
                  {resultCount} record{resultCount !== 1 ? 's' : ''}
                  {browse.collection && <span style={{ fontFamily: 'monospace', marginLeft: 8, color: C.text4 }}>{browse.collection}</span>}
                </div>
                <LastFetched ts={browseFetchedAt} onRefresh={loadBrowse} />
              </div>
              {browseResults.length === 0 ? (
                <div style={{ background: C.yellowBg, border: `1px solid ${C.yellow}44`, borderRadius: 8, padding: '12px 16px', color: C.yellow, fontSize: 12 }}>
                  No records found. Check that the KB pipeline has run for company_code={company}.
                </div>
              ) : (
                browseResults.map((r, i) => <QdrantRecordCard key={r.id || i} record={r} index={i} />)
              )}
            </>
          )}
          {!browse && !browseLoading && !browseError && (
            <Empty icon="🗂️" msg="Loading Qdrant records…" />
          )}
        </div>
      )}
    </div>
  );
}

// ── TAB 5: Agent Run Logs ─────────────────────────────────────────────────────

const EVENT_TYPE_COLORS = {
  run_started: C.blue, response_synthesized: C.green,
  sql_executed: C.teal, reflection: C.yellow, error: C.red,
  graph: C.purple, grounding: C.accent2,
};

function EventTimeline({ runId, onClose }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true); setError(null); setData(null);
      try {
        const res = await nlFetch(`/agent-runs/${encodeURIComponent(runId)}/events`);
        if (!cancelled) setData(res);
      } catch (e) { if (!cancelled) setError(e.message); }
      finally { if (!cancelled) setLoading(false); }
    };
    load();
    return () => { cancelled = true; };
  }, [runId]);

  const events = data?.events || [];

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 16 }}>
        <button onClick={onClose} style={{ fontSize: 12, color: C.text3, background: 'none', border: 'none', cursor: 'pointer', padding: 0 }}>← Back</button>
        <div style={{ fontSize: 13, fontWeight: 700, color: C.text }}>Event Timeline</div>
        {data && <span style={{ fontSize: 11, color: C.text3 }}>Run #{runId}</span>}
        {data?.run_status && <StatusBadge status={data.run_status} />}
      </div>

      {loading && <Spinner label="Loading events…" />}
      {error && <ErrorBox msg={error} />}

      {data && !loading && (
        <>
          {data.run_prompt && (
            <div style={{ padding: '8px 12px', background: C.bg4, border: `1px solid ${C.border2}`, borderRadius: 6, fontSize: 12, color: C.text2, marginBottom: 16, fontStyle: 'italic' }}>
              "{data.run_prompt}"
            </div>
          )}
          {events.length === 0 ? (
            <div style={{ color: C.text4, fontSize: 12, padding: '10px 0' }}>
              No events logged for this run. It may have been created before event logging was wired up.
            </div>
          ) : (
            <div style={{ position: 'relative', paddingLeft: 28 }}>
              {/* Vertical line */}
              <div style={{ position: 'absolute', left: 10, top: 8, bottom: 8, width: 2, background: C.border2 }} />
              {events.map((ev, i) => {
                const type = ev.event_type || ev.type || ev.name || 'event';
                const color = EVENT_TYPE_COLORS[type] || C.text3;
                const payload = ev.payload || ev.data || {};
                const isSynthesized = type === 'response_synthesized';
                const [payloadOpen, setPayloadOpen] = useState(false);

                return (
                  <div key={i} style={{ position: 'relative', marginBottom: 16 }}>
                    {/* Dot */}
                    <div style={{
                      position: 'absolute', left: -22, top: 6,
                      width: 10, height: 10, borderRadius: '50%',
                      background: color, border: `2px solid ${C.bg}`,
                      boxShadow: `0 0 0 2px ${color}44`,
                    }} />
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4, flexWrap: 'wrap' }}>
                      <span style={{ fontSize: 10, color: C.text4, fontFamily: 'monospace', minWidth: 60 }}>{fmtTime(ev.created_at)}</span>
                      <Pill label={type} color={color} size={10} />
                      {ev.actor_type && <Tag label={ev.actor_type} color={C.text4} />}
                      {ev.message && <span style={{ fontSize: 11, color: C.text2 }}>{ev.message}</span>}
                    </div>
                    {/* Synthesized: show SQL + row count prominently */}
                    {isSynthesized && (
                      <div style={{ marginBottom: 6 }}>
                        {payload.sql && <SqlBlock sql={payload.sql} />}
                        {payload.row_count != null && (
                          <div style={{ fontSize: 11, color: C.green, marginTop: 4 }}>✓ {payload.row_count} rows returned</div>
                        )}
                        {payload.response_preview && (
                          <div style={{ fontSize: 11, color: C.text3, marginTop: 4, fontStyle: 'italic' }}>"{payload.response_preview}"</div>
                        )}
                      </div>
                    )}
                    {/* Other payloads */}
                    {!isSynthesized && Object.keys(payload).length > 0 && (
                      <>
                        <button onClick={() => setPayloadOpen(v => !v)} style={{ fontSize: 10, color: C.text4, background: 'none', border: 'none', cursor: 'pointer', padding: 0 }}>
                          {payloadOpen ? '▲' : '▶'} payload
                        </button>
                        {payloadOpen && (
                          <pre style={{ margin: '4px 0 0', padding: '8px 10px', fontSize: 10, color: C.text2, background: '#0a0d14', border: `1px solid ${C.border2}`, borderRadius: 6, overflowX: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-all', maxHeight: 200 }}>
                            {JSON.stringify(payload, null, 2)}
                          </pre>
                        )}
                      </>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}
    </div>
  );
}

function RunDetailPanel({ run, onViewEvents, onClose }) {
  if (!run) return null;
  const duration = fmtDuration(run);
  const tables = run.output?.grounded_tables || [];
  const sql = run.output?.sql || '';

  return (
    <div style={{ background: C.bg2, border: `1px solid ${C.border2}`, borderRadius: 10, padding: '16px 18px', marginTop: 12 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 14 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span style={{ fontSize: 14, fontWeight: 700, color: C.text }}>Query #{run.id}</span>
          <StatusBadge status={run.status} />
          {duration && <span style={{ fontSize: 12, color: C.text3 }}>in {duration}</span>}
        </div>
        <button onClick={onClose} style={{ fontSize: 12, color: C.text4, background: 'none', border: 'none', cursor: 'pointer' }}>✕</button>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '110px 1fr', gap: '8px 16px', fontSize: 12, marginBottom: 12 }}>
        <span style={{ color: C.text4 }}>Prompt</span>
        <span style={{ color: C.text2, fontStyle: 'italic' }}>"{run.prompt || run.input?.query || '—'}"</span>

        <span style={{ color: C.text4 }}>Tables</span>
        <span>{tables.length > 0 ? tables.map((t, i) => <Tag key={i} label={t} color={C.blue} />) : <span style={{ color: C.text4 }}>—</span>}</span>

        {run.output?.row_count != null && <>
          <span style={{ color: C.text4 }}>Rows</span>
          <span style={{ color: C.green, fontWeight: 600 }}>{run.output.row_count}</span>
        </>}

        {run.output?.reflection_count != null && <>
          <span style={{ color: C.text4 }}>Reflections</span>
          <span style={{ color: C.text2 }}>{run.output.reflection_count}</span>
        </>}

        {run.input?.db_session_id && <>
          <span style={{ color: C.text4 }}>Session</span>
          <span style={{ color: C.text2, fontFamily: 'monospace' }}>#{run.input.db_session_id}{run.input?.connection_id ? `, Connection #${run.input.connection_id}` : ''}</span>
        </>}
      </div>

      {sql && (
        <div style={{ marginBottom: 12 }}>
          <div style={{ fontSize: 11, fontWeight: 700, color: C.text4, textTransform: 'uppercase', marginBottom: 4 }}>SQL</div>
          <SqlBlock sql={sql} />
        </div>
      )}

      {run.error && Object.keys(run.error).length > 0 && (
        <div style={{ background: C.redBg, border: `1px solid ${C.red}33`, borderRadius: 6, padding: '8px 12px', fontSize: 11, color: C.red, marginBottom: 12 }}>
          {JSON.stringify(run.error)}
        </div>
      )}

      <button onClick={() => onViewEvents(run.id)} style={{
        padding: '6px 14px', borderRadius: 6, fontSize: 12, fontWeight: 600,
        background: C.accent3, color: C.accent4, border: `1px solid ${C.accent}55`,
        cursor: 'pointer',
      }}>
        View Events ▶
      </button>
    </div>
  );
}

function TabAgentRuns() {
  const [limit, setLimit] = useState('20');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);
  const [selectedRun, setSelectedRun] = useState(null);
  const [eventRunId, setEventRunId] = useState(null);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const res = await nlFetch(`/agent-runs?limit=${limit}`);
      setData(res);
      setFetchedAt(new Date());
      setSelectedRun(null); setEventRunId(null);
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, [limit]);

  useEffect(() => { load(); }, []);  // eslint-disable-line react-hooks/exhaustive-deps

  const runs = data?.runs || (Array.isArray(data) ? data : []);

  if (eventRunId !== null) {
    return <EventTimeline runId={eventRunId} onClose={() => setEventRunId(null)} />;
  }

  const truncateSql = (sql) => sql && sql.length > 40 ? sql.slice(0, 40) + '…' : sql;

  return (
    <div>
      <div style={{ display: 'flex', gap: 10, alignItems: 'flex-end', marginBottom: 16 }}>
        <div style={{ width: 80 }}>
          <Label>Limit</Label>
          <select style={selectCss} value={limit} onChange={e => setLimit(e.target.value)}>
            {[10, 20, 50, 100].map(n => <option key={n} value={n}>{n}</option>)}
          </select>
        </div>
        <PrimaryBtn onClick={load} loading={loading}>Load Runs</PrimaryBtn>
        <div style={{ marginLeft: 'auto' }}><LastFetched ts={fetchedAt} onRefresh={load} /></div>
      </div>

      {loading && <Spinner label="Fetching agent runs…" />}
      {error && <ErrorBox msg={error} />}

      {data && !loading && (
        <>
          <div style={{ fontSize: 12, color: C.text3, marginBottom: 12 }}>
            {data.total ?? runs.length} runs · pipeline: <span style={{ fontFamily: 'monospace', color: C.text2 }}>{data.pipeline_key || 'nl_sql'}</span>
          </div>

          {runs.length === 0 ? <Empty icon="📋" msg="No agent runs found" /> : (
            <div style={{ background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 10, overflow: 'hidden' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
                <thead>
                  <tr style={{ borderBottom: `1px solid ${C.border2}` }}>
                    {['#', 'Query', 'Status', 'Tables Used', 'SQL', 'Duration', 'Time'].map(h => (
                      <th key={h} style={{ padding: '9px 12px', textAlign: 'left', fontSize: 11, fontWeight: 700, color: C.text3, textTransform: 'uppercase', whiteSpace: 'nowrap' }}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {runs.map((run, i) => {
                    const isSelected = selectedRun?.id === run.id;
                    const tables = run.output?.grounded_tables || [];
                    const sql = run.output?.sql || '';
                    const duration = fmtDuration(run);

                    return (
                      <tr key={run.id || i}
                        onClick={() => setSelectedRun(isSelected ? null : run)}
                        style={{
                          borderBottom: `1px solid ${C.border2}`, cursor: 'pointer',
                          background: isSelected ? C.accent3 : i % 2 === 0 ? 'transparent' : C.bg4 + '88',
                          transition: 'background .1s',
                        }}>
                        <td style={{ padding: '10px 12px', fontFamily: 'monospace', color: C.text4 }}>{run.id}</td>
                        <td style={{ padding: '10px 12px', color: isSelected ? C.accent4 : C.text, maxWidth: 200, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {run.prompt || run.input?.query || '—'}
                        </td>
                        <td style={{ padding: '10px 12px' }}><StatusBadge status={run.status} /></td>
                        <td style={{ padding: '10px 12px', color: C.text2 }}>
                          {tables.length > 0 ? tables.join(', ') : <span style={{ color: C.text4 }}>—</span>}
                        </td>
                        <td style={{ padding: '10px 12px', fontFamily: 'monospace', color: C.text3, maxWidth: 180 }}>
                          <span title={sql || ''} style={{ overflow: 'hidden', textOverflow: 'ellipsis', display: 'block', whiteSpace: 'nowrap' }}>
                            {truncateSql(sql) || <span style={{ color: C.text4 }}>—</span>}
                          </span>
                        </td>
                        <td style={{ padding: '10px 12px', color: C.text3, whiteSpace: 'nowrap' }}>{duration || '—'}</td>
                        <td style={{ padding: '10px 12px', color: C.text4, whiteSpace: 'nowrap' }}>{relativeTime(run.created_at)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {selectedRun && (
            <RunDetailPanel
              run={selectedRun}
              onViewEvents={(id) => setEventRunId(id)}
              onClose={() => setSelectedRun(null)}
            />
          )}
        </>
      )}

      {!data && !loading && !error && (
        <Empty icon="⚙️" msg="Click Load Runs to fetch agent run history" />
      )}
    </div>
  );
}

// ── TAB: Connections ─────────────────────────────────────────────────────────

const DB_TYPE_COLORS = {
  mysql: '#f87171', postgresql: '#60a5fa', postgres: '#60a5fa',
  sqlite: '#34d399', mssql: '#fbbf24', mongodb: '#4ade80',
};

function TabConnections() {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const res = await nlFetch('/connections');
      setData(res);
      setFetchedAt(new Date());
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, []);

  useEffect(() => { load(); }, [load]);

  const conns = data?.connections || (Array.isArray(data) ? data : []);

  return (
    <div>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
        <div style={{ fontSize: 12, color: C.text3 }}>
          {data && <span><span style={{ color: C.text2, fontWeight: 600 }}>{data.total ?? conns.length}</span> connections</span>}
        </div>
        <LastFetched ts={fetchedAt} onRefresh={load} />
      </div>

      {loading && <Spinner label="Fetching connections…" />}
      {error && <ErrorBox msg={error} />}

      {conns.length > 0 && (
        <div style={{ background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: 10, overflow: 'hidden' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ borderBottom: `1px solid ${C.border2}` }}>
                {['#', 'Name', 'Type', 'Host', 'Database', 'Schema Cache', 'Tables', 'Last Refreshed'].map(h => (
                  <th key={h} style={{ padding: '9px 12px', textAlign: 'left', fontSize: 11, fontWeight: 700, color: C.text3, textTransform: 'uppercase', whiteSpace: 'nowrap' }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {conns.map((c, i) => {
                const typeColor = DB_TYPE_COLORS[c.type?.toLowerCase()] || C.text3;
                const cached = c.schema_cached;
                return (
                  <tr key={c.connection_id} style={{ borderBottom: `1px solid ${C.border2}`, background: i % 2 === 0 ? 'transparent' : C.bg4 + '88' }}>
                    <td style={{ padding: '10px 12px', color: C.text4, fontFamily: 'monospace' }}>{c.connection_id}</td>
                    <td style={{ padding: '10px 12px', fontWeight: 600, color: C.text }}>
                      {c.connection_name}
                      {!c.is_connected && <span style={{ fontSize: 10, color: C.red, marginLeft: 6 }}>⚠ disconnected</span>}
                    </td>
                    <td style={{ padding: '10px 12px' }}>
                      <span style={{ fontSize: 11, padding: '2px 7px', borderRadius: 99, fontWeight: 700, textTransform: 'uppercase', background: typeColor + '22', color: typeColor, border: `1px solid ${typeColor}44` }}>
                        {c.type}
                      </span>
                    </td>
                    <td style={{ padding: '10px 12px', color: C.text3, fontFamily: 'monospace', fontSize: 11 }}>
                      {c.host}{c.port ? `:${c.port}` : ''}
                    </td>
                    <td style={{ padding: '10px 12px', color: C.text2, fontFamily: 'monospace', fontSize: 11 }}>
                      {c.database}{c.schema_name ? `.${c.schema_name}` : ''}
                    </td>
                    <td style={{ padding: '10px 12px' }}>
                      {cached
                        ? <span style={{ color: C.green, fontWeight: 700, fontSize: 11 }}>✓ cached</span>
                        : <span style={{ color: C.red, fontSize: 11 }}>✗ not cached</span>}
                    </td>
                    <td style={{ padding: '10px 12px', color: cached ? C.text2 : C.text4, fontFamily: 'monospace', fontSize: 11 }}>
                      {c.cached_table_count ?? '—'}
                    </td>
                    <td style={{ padding: '10px 12px', color: C.text4, fontSize: 11, whiteSpace: 'nowrap' }}>
                      {c.last_refreshed_at ? relativeTime(c.last_refreshed_at) : '—'}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {!loading && !error && conns.length === 0 && (
        <Empty icon="🔌" msg="No connections found" />
      )}
    </div>
  );
}

// ── TAB: Schema ───────────────────────────────────────────────────────────────

function TabSchema() {
  const [connections, setConnections] = useState([]);
  const [connId, setConnId] = useState('');
  const [tableFilter, setTableFilter] = useState('');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);
  const [selectedTable, setSelectedTable] = useState(null);

  // Load connections for the dropdown
  useEffect(() => {
    nlFetch('/connections').then(res => {
      const arr = Array.isArray(res) ? res : (res.connections || []);
      setConnections(arr);
      if (arr.length > 0 && !connId) setConnId(String(arr[0].connection_id));
    }).catch(() => {});
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const load = useCallback(async () => {
    setLoading(true); setError(null); setData(null); setSelectedTable(null);
    try {
      const qs = new URLSearchParams();
      if (connId) qs.set('connection_id', connId);
      if (tableFilter.trim()) qs.set('table_filter', tableFilter.trim());
      const res = await nlFetch(`/schema${qs.toString() ? `?${qs}` : ''}`);
      setData(res);
      setFetchedAt(new Date());
      // Auto-select first table
      const schemas = res.schemas || {};
      const firstKey = Object.keys(schemas)[0];
      if (firstKey) setSelectedTable(firstKey);
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, [connId, tableFilter]);

  useEffect(() => { if (connId) load(); }, [connId]); // eslint-disable-line react-hooks/exhaustive-deps

  const schemas = data?.schemas || {};
  const tableNames = data?.table_names || Object.keys(schemas);
  const selectedSchema = selectedTable ? schemas[selectedTable] : null;

  return (
    <div>
      {/* Controls */}
      <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'flex-end', marginBottom: 16 }}>
        <div style={{ flex: '1 1 200px' }}>
          <Label>Connection</Label>
          <select style={selectCss} value={connId} onChange={e => setConnId(e.target.value)}>
            <option value="">Auto</option>
            {connections.map(c => (
              <option key={c.connection_id} value={c.connection_id}>
                #{c.connection_id} {c.connection_name} ({c.type})
              </option>
            ))}
          </select>
        </div>
        <div style={{ flex: '1 1 200px' }}>
          <Label>Table Filter <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(comma-separated)</span></Label>
          <input style={inputCss} value={tableFilter} onChange={e => setTableFilter(e.target.value)}
            onKeyDown={e => e.key === 'Enter' && load()} placeholder="Orders,Customers" />
        </div>
        <PrimaryBtn onClick={load} loading={loading}>Load Schema</PrimaryBtn>
        <div style={{ marginLeft: 'auto', alignSelf: 'flex-end' }}><LastFetched ts={fetchedAt} onRefresh={load} /></div>
      </div>

      {loading && <Spinner label="Loading schema DDL…" />}
      {error && <ErrorBox msg={error} />}

      {data && !loading && (
        <>
          {/* Meta bar */}
          <div style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '8px 12px', background: C.bg4, border: `1px solid ${C.border2}`, borderRadius: 8, marginBottom: 16, flexWrap: 'wrap', fontSize: 12 }}>
            <span style={{ color: C.text, fontWeight: 600 }}>{data.connection_name}</span>
            {data.type && <Tag label={data.type} color={DB_TYPE_COLORS[data.type?.toLowerCase()] || C.text3} />}
            <span style={{ color: C.text3 }}>·</span>
            <span style={{ color: C.text3 }}>{data.database}</span>
            <span style={{ color: C.text3 }}>·</span>
            <span style={{ color: data.cache_status === 'warm' ? C.green : C.yellow, fontWeight: 600 }}>
              {data.cache_status === 'warm' ? '✓ warm cache' : `⚠ ${data.cache_status}`}
            </span>
            <span style={{ color: C.text3 }}>·</span>
            <span style={{ color: C.text2 }}>{data.schemas_loaded}/{data.total_tables} tables loaded</span>
            {data.schemas_missing > 0 && (
              <span style={{ color: C.yellow }}>⚠ {data.schemas_missing} missing</span>
            )}
          </div>

          {/* Two-panel: table list left, DDL right */}
          <div style={{ display: 'flex', gap: 12, minHeight: 500 }}>
            {/* Table list */}
            <div style={{ flex: '0 0 180px', background: C.bg2, border: `1px solid ${C.border2}`, borderRadius: 8, padding: 10, display: 'flex', flexDirection: 'column', gap: 3, overflowY: 'auto' }}>
              <div style={{ fontSize: 11, fontWeight: 700, color: C.text3, textTransform: 'uppercase', marginBottom: 6 }}>
                Tables ({tableNames.length})
              </div>
              {tableNames.map(name => {
                const inSchemas = !!schemas[name];
                const isSelected = selectedTable === name;
                return (
                  <button key={name} onClick={() => inSchemas && setSelectedTable(name)} style={{
                    padding: '6px 9px', borderRadius: 5, textAlign: 'left', cursor: inSchemas ? 'pointer' : 'default',
                    background: isSelected ? C.accent3 : 'transparent',
                    border: `1px solid ${isSelected ? C.accent : 'transparent'}`,
                    color: isSelected ? C.accent4 : inSchemas ? C.text : C.text4,
                    fontSize: 12, fontFamily: 'monospace',
                  }}>
                    {name}
                    {!inSchemas && <span style={{ color: C.red, marginLeft: 4, fontSize: 10 }}>✗</span>}
                  </button>
                );
              })}
            </div>

            {/* DDL panel */}
            <div style={{ flex: 1, minWidth: 0 }}>
              {!selectedTable && <Empty icon="📐" msg="Select a table to view its DDL" />}
              {selectedSchema && (
                <div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
                    <span style={{ fontSize: 14, fontWeight: 700, color: C.text, fontFamily: 'monospace' }}>{selectedTable}</span>
                    {selectedSchema.column_count != null && (
                      <span style={{ fontSize: 11, color: C.text3 }}>{selectedSchema.column_count} columns</span>
                    )}
                    <button onClick={() => copyText(selectedSchema.ddl || '')} style={{ fontSize: 10, padding: '2px 8px', borderRadius: 4, background: C.bg4, color: C.text3, border: `1px solid ${C.border2}`, cursor: 'pointer', marginLeft: 'auto' }}>
                      copy DDL
                    </button>
                  </div>
                  <pre style={{
                    margin: 0, padding: '14px 16px', fontSize: 11, color: C.text2,
                    background: '#0a0d14', border: `1px solid ${C.border2}`, borderRadius: 8,
                    fontFamily: "'Courier New', monospace", whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word', lineHeight: 1.6, overflowY: 'auto', maxHeight: 520,
                  }}>
                    {selectedSchema.ddl || 'No DDL available'}
                  </pre>
                </div>
              )}
            </div>
          </div>
        </>
      )}

      {!data && !loading && !error && (
        <Empty icon="📐" msg="Select a connection to browse schema DDL" />
      )}
    </div>
  );
}

// ── TAB: Full Context (THE KEY ONE) ──────────────────────────────────────────

function FullContextLayer({ number, label, sublabel, color, badge, badgeColor, children }) {
  const [collapsed, setCollapsed] = useState(false);
  return (
    <div style={{ marginBottom: 14, border: `1px solid ${color}33`, borderLeft: `3px solid ${color}`, borderRadius: 8, overflow: 'hidden' }}>
      {/* Layer header */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '10px 14px', background: color + '0d', cursor: 'pointer' }}
        onClick={() => setCollapsed(v => !v)}>
        <span style={{ fontSize: 11, fontWeight: 700, color: color, fontFamily: 'monospace', minWidth: 22 }}>L{number}</span>
        <span style={{ fontSize: 13, fontWeight: 700, color: C.text }}>{label}</span>
        {sublabel && <span style={{ fontSize: 11, color: C.text3 }}>{sublabel}</span>}
        {badge && (
          <span style={{ fontSize: 10, padding: '2px 7px', borderRadius: 99, fontWeight: 700, background: (badgeColor || color) + '22', color: badgeColor || color, border: `1px solid ${(badgeColor || color) + '44'}` }}>
            {badge}
          </span>
        )}
        <span style={{ marginLeft: 'auto', fontSize: 11, color: C.text4 }}>{collapsed ? '▼' : '▲'}</span>
      </div>
      {!collapsed && (
        <div style={{ padding: '12px 14px', background: C.bg3 }}>
          {children}
        </div>
      )}
    </div>
  );
}

function PromptText({ label, value }) {
  if (!value) return (
    <div style={{ marginBottom: 10 }}>
      <div style={{ fontSize: 11, fontWeight: 700, color: C.text4, textTransform: 'uppercase', marginBottom: 3 }}>{label}</div>
      <span style={{ fontSize: 12, color: C.text4, fontStyle: 'italic' }}>—</span>
    </div>
  );
  return (
    <div style={{ marginBottom: 10 }}>
      <div style={{ fontSize: 11, fontWeight: 700, color: C.text4, textTransform: 'uppercase', marginBottom: 3 }}>{label}</div>
      <div style={{ fontSize: 12, color: C.text2, lineHeight: 1.6, padding: '8px 10px', background: C.bg4, borderRadius: 6, border: `1px solid ${C.border2}` }}>{value}</div>
    </div>
  );
}

function TabFullContext() {
  const [connections, setConnections] = useState([]);
  const [query, setQuery] = useState('');
  const [connId, setConnId] = useState('');
  const [sessionId, setSessionId] = useState('');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [fetchedAt, setFetchedAt] = useState(null);

  // Load connections for dropdown
  useEffect(() => {
    nlFetch('/connections').then(res => {
      const arr = Array.isArray(res) ? res : (res.connections || []);
      setConnections(arr);
    }).catch(() => {});
  }, []);

  const load = useCallback(async () => {
    setLoading(true); setError(null); setData(null);
    try {
      const qs = new URLSearchParams();
      if (query.trim()) qs.set('query', query.trim());
      if (connId) qs.set('connection_id', connId);
      if (sessionId.trim()) qs.set('session_id', sessionId.trim());
      const res = await nlFetch(`/full-context${qs.toString() ? `?${qs}` : ''}`);
      setData(res);
      setFetchedAt(new Date());
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, [query, connId, sessionId]);

  // Auto-load on mount — zero required params
  useEffect(() => { load(); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const persona = data?.persona || {};
  const docs = data?.company_documents || {};
  const kb = data?.kb_context || {};
  const schema = data?.schema || {};
  const memory = data?.chat_memory || {};

  const kbEntries = Object.entries(kb);
  const kbTotal = kbEntries.reduce((s, [, v]) => s + (v?.count ?? 0), 0);
  const tier1 = memory.tier1_recent_turns || [];

  return (
    <div>
      {/* Optional filter bar */}
      <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'flex-end', marginBottom: 16 }}>
        <div style={{ flex: '2 1 220px' }}>
          <Label>Query <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(optional — triggers KB semantic search)</span></Label>
          <input style={inputCss} value={query} onChange={e => setQuery(e.target.value)}
            onKeyDown={e => e.key === 'Enter' && load()} placeholder="e.g. show revenue by region" />
        </div>
        <div style={{ flex: '1 1 200px' }}>
          <Label>Connection <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(auto)</span></Label>
          <select style={selectCss} value={connId} onChange={e => setConnId(e.target.value)}>
            <option value="">Auto</option>
            {connections.map(c => (
              <option key={c.connection_id} value={c.connection_id}>
                #{c.connection_id} {c.connection_name}
              </option>
            ))}
          </select>
        </div>
        <div style={{ flex: '1 1 160px' }}>
          <Label>Session <span style={{ fontSize: 10, color: C.text4, fontWeight: 400, textTransform: 'none' }}>(auto)</span></Label>
          <input style={inputCss} value={sessionId} onChange={e => setSessionId(e.target.value)}
            onKeyDown={e => e.key === 'Enter' && load()} placeholder="override session ID" />
        </div>
        <PrimaryBtn onClick={load} loading={loading}>Reload</PrimaryBtn>
      </div>

      {loading && <Spinner label="Assembling full agent context…" />}
      {error && <ErrorBox msg={error} />}

      {data && !loading && (
        <>
          {/* Context header bar */}
          {(() => {
            const ri = data.resolved_inputs || data;
            return (
              <div style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '8px 14px', background: C.bg4, border: `1px solid ${C.border2}`, borderRadius: 8, marginBottom: 16, flexWrap: 'wrap', fontSize: 12 }}>
                {ri.company_code && <span style={{ color: C.text }}>Company: <span style={{ fontWeight: 700, color: C.accent2 }}>{ri.company_code}</span></span>}
                {ri.user_id && <span style={{ color: C.text3 }}>· user_id: <span style={{ color: C.text2 }}>{ri.user_id}</span></span>}
                {(ri.connection_id || ri.connection_name) && <span style={{ color: C.text3 }}>· conn: <span style={{ color: C.text2 }}>{ri.connection_name ? `${ri.connection_name} (#${ri.connection_id})` : `#${ri.connection_id}`}</span></span>}
                {(ri.session_id || ri.session_name) && <span style={{ color: C.text3 }}>· session: <span style={{ color: C.text2 }}>{ri.session_name ? `${ri.session_name} (#${ri.session_id})` : `#${ri.session_id}`}</span></span>}
                {ri.query && <span style={{ color: C.text3 }}>· query: <span style={{ color: C.text2, fontStyle: 'italic' }}>"{ri.query}"</span></span>}
                {ri.kb_mode && <span style={{ color: C.text3 }}>· kb_mode: <span style={{ color: C.text2 }}>{ri.kb_mode}</span></span>}
                <div style={{ marginLeft: 'auto' }}><LastFetched ts={fetchedAt} onRefresh={load} /></div>
              </div>
            );
          })()}

          {/* ── Layer 1: Persona ── */}
          <FullContextLayer number={1} label="Persona" sublabel="System prompt injected before every query"
            color={C.gold}
            badge={persona.resolution_order?.join(' → ')}
            badgeColor={C.gold}>
            <PromptText label="General Prompt" value={persona.general_prompt} />
            <PromptText label="Technical Prompt" value={persona.technical_prompt} />
            {persona.prompt && persona.prompt !== persona.general_prompt && (
              <PromptText label="Resolved Prompt" value={persona.prompt} />
            )}
          </FullContextLayer>

          {/* ── Layer 2: Company Documents ── */}
          <FullContextLayer number={2} label="Company Documents" sublabel="Org context injected alongside persona"
            color={C.blue}
            badge={docs.organization_description ? 'has content' : 'empty'}
            badgeColor={docs.organization_description ? C.green : C.text4}>
            {docs.organization_description
              ? <div style={{ fontSize: 12, color: C.text2, lineHeight: 1.6, padding: '8px 10px', background: C.bg4, borderRadius: 6, border: `1px solid ${C.border2}` }}>{docs.organization_description}</div>
              : <div style={{ fontSize: 12, color: C.text4, fontStyle: 'italic' }}>No organization description configured.</div>
            }
          </FullContextLayer>

          {/* ── Layer 3: KB Context ── */}
          <FullContextLayer number={3} label="KB Context" sublabel="Relevant knowledge retrieved from Qdrant for this query"
            color={C.purple}
            badge={kbTotal > 0 ? `${kbTotal} records matched` : (data.resolved_inputs?.kb_mode || query) ? (kbTotal === 0 ? '0 matched' : null) : 'provide query for semantic search'}
            badgeColor={kbTotal > 0 ? C.green : C.text4}>
            {kbTotal === 0 && !query && (
              <div style={{ fontSize: 12, color: C.text4, fontStyle: 'italic', marginBottom: 10 }}>
                Enter a query above to trigger semantic KB search and see which records the agent would retrieve.
              </div>
            )}
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {kbEntries.map(([type, sec]) => {
                const count = sec?.count ?? 0;
                const meta = TYPE_META[type] || { icon: '📦', label: type, color: C.accent2 };
                return (
                  <div key={type} style={{
                    display: 'flex', alignItems: 'center', gap: 6, padding: '5px 10px',
                    background: count > 0 ? meta.color + '18' : C.bg4,
                    border: `1px solid ${count > 0 ? meta.color + '44' : C.border2}`,
                    borderRadius: 7, fontSize: 12,
                  }}>
                    <span>{meta.icon}</span>
                    <span style={{ color: count > 0 ? meta.color : C.text3, fontWeight: count > 0 ? 600 : 400 }}>{meta.label}</span>
                    <span style={{ fontWeight: 700, color: count > 0 ? meta.color : C.text4 }}>{count}</span>
                  </div>
                );
              })}
            </div>
            {kbTotal > 0 && (
              <div style={{ marginTop: 12 }}>
                {kbEntries.filter(([, v]) => v?.count > 0).map(([type, sec]) => (
                  <div key={type} style={{ marginBottom: 8 }}>
                    <div style={{ fontSize: 11, fontWeight: 700, color: (TYPE_META[type] || {}).color || C.accent2, textTransform: 'uppercase', marginBottom: 4 }}>{type} ({sec.count})</div>
                    {(sec.items || []).map((item, i) => <KbPayloadItem key={item.id || i} item={item} />)}
                  </div>
                ))}
              </div>
            )}
          </FullContextLayer>

          {/* ── Layer 4: Schema ── */}
          <FullContextLayer number={4} label="Schema / Table List" sublabel="Tables the agent can query for this connection"
            color={C.green}
            badge={schema.table_count != null ? `${schema.table_count} tables` : null}
            badgeColor={C.green}>
            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 10 }}>
              {(schema.table_names || []).map(t => (
                <span key={t} style={{ fontSize: 11, padding: '2px 8px', borderRadius: 5, fontFamily: 'monospace', background: C.bg4, color: C.text2, border: `1px solid ${C.border2}` }}>{t}</span>
              ))}
            </div>
            {schema.note && (
              <div style={{ fontSize: 11, color: C.text4, fontStyle: 'italic' }}>ℹ {schema.note}</div>
            )}
          </FullContextLayer>

          {/* ── Layer 5: Chat Memory ── */}
          <FullContextLayer number={5} label="Chat Memory" sublabel="Conversation history injected as context"
            color={C.teal}
            badge={memory.total_turns != null ? `${memory.total_turns} total turns` : null}
            badgeColor={C.teal}>
            {/* Tier 1 */}
            <div style={{ marginBottom: 14 }}>
              <div style={{ fontSize: 11, fontWeight: 700, color: C.green, textTransform: 'uppercase', marginBottom: 8 }}>
                Tier 1 — {tier1.length} recent turns (verbatim to LLM)
              </div>
              {tier1.length === 0
                ? <div style={{ fontSize: 12, color: C.text4, fontStyle: 'italic' }}>No recent turns.</div>
                : tier1.map((msg, i) => <MessageBubble key={i} msg={msg} />)
              }
            </div>
            {/* Tier 2 */}
            <div>
              <div style={{ fontSize: 11, fontWeight: 700, color: C.blue, textTransform: 'uppercase', marginBottom: 8 }}>
                Tier 2 — Redis LLM Summary
              </div>
              {memory.tier2_compacted_summary
                ? <blockquote style={{ margin: 0, padding: '10px 14px', background: C.blueBg, border: `1px solid ${C.blue}33`, borderLeft: `3px solid ${C.blue}`, borderRadius: '0 6px 6px 0', fontSize: 12, color: C.text2, lineHeight: 1.6, fontStyle: 'italic' }}>
                    {memory.tier2_compacted_summary}
                  </blockquote>
                : <div style={{ fontSize: 12, color: C.text4, fontStyle: 'italic' }}>
                    {memory.tier2_note || 'No summary yet — fewer than 11 turns or not yet compacted.'}
                  </div>
              }
            </div>
          </FullContextLayer>
        </>
      )}

      {!data && !loading && !error && (
        <Empty icon="⚡" msg="Loading full agent context…" />
      )}
    </div>
  );
}

// ── Tab definitions ───────────────────────────────────────────────────────────
const TABS = [
  { id: 'fullctx',     label: 'Full Context',  icon: '⚡', component: TabFullContext },
  { id: 'connections', label: 'Connections',   icon: '🔌', component: TabConnections },
  { id: 'schema',      label: 'Schema',        icon: '📐', component: TabSchema },
  { id: 'memory',      label: 'Memory',        icon: '🧠', component: TabMemory },
  { id: 'kb',          label: 'KB Context',    icon: '📚', component: TabKbContext },
  { id: 'persona',     label: 'Persona',       icon: '🎭', component: TabPersona },
  { id: 'qdrant',      label: 'Qdrant',        icon: '🗂️', component: TabQdrant },
  { id: 'runs',        label: 'Runs',          icon: '⚙️', component: TabAgentRuns },
];

// ── Page shell ────────────────────────────────────────────────────────────────
export default function QdrantPage() {
  const [activeTab, setActiveTab] = useState('fullctx');
  const [downloading, setDownloading] = useState(false);
  const ActiveComponent = TABS.find(t => t.id === activeTab)?.component || TabMemory;

  const handleDownloadJson = async () => {
    setDownloading(true);
    try {
      const res = await authenticatedFetch('https://newspxbiai-apin.devsparxit.com/kb/download?company_code=MAVEN');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'kb_MAVEN.json';
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      alert(`Download failed: ${e.message}`);
    } finally {
      setDownloading(false);
    }
  };

  return (
    <div style={{ minHeight: '100vh', background: C.bg, color: C.text, fontFamily: "'Segoe UI', system-ui, sans-serif", boxSizing: 'border-box' }}>
      {/* Header */}
      <div style={{ background: C.bg3, borderBottom: `1px solid ${C.border2}`, padding: '14px 28px', display: 'flex', alignItems: 'center', gap: 12 }}>
        <span style={{ fontSize: 18, fontWeight: 700, color: C.accent2 }}>AI Debug Inspector</span>
        <span style={{ fontSize: 11, padding: '2px 8px', borderRadius: 99, background: C.accent3, color: C.accent4, border: `1px solid ${C.accent}44` }}>admin</span>
        <span style={{ fontSize: 11, color: C.text4, marginLeft: 4 }}>Read-only · Point-in-time</span>
        <div style={{ marginLeft: 'auto' }}>
          <button
            onClick={handleDownloadJson}
            disabled={downloading}
            style={{
              display: 'flex', alignItems: 'center', gap: 6,
              padding: '7px 14px', fontSize: 13, fontWeight: 600,
              background: downloading ? C.bg4 : C.accent, color: '#fff',
              border: 'none', borderRadius: 6, cursor: downloading ? 'not-allowed' : 'pointer',
              opacity: downloading ? 0.7 : 1, transition: 'opacity .15s',
            }}
          >
            {downloading ? '⏳ Downloading…' : '⬇ Download JSON'}
          </button>
        </div>
      </div>

      {/* Tabs */}
      <div style={{ background: C.bg2, borderBottom: `1px solid ${C.border2}`, padding: '0 28px', display: 'flex', overflowX: 'auto' }}>
        {TABS.map(tab => {
          const active = tab.id === activeTab;
          return (
            <button key={tab.id} onClick={() => setActiveTab(tab.id)} style={{
              padding: '12px 18px', fontSize: 13, fontWeight: active ? 600 : 400,
              color: active ? C.accent2 : C.text3,
              background: 'none', border: 'none', cursor: 'pointer', whiteSpace: 'nowrap',
              borderBottom: `2px solid ${active ? C.accent : 'transparent'}`,
              transition: 'all .12s',
            }}>
              {tab.icon} {tab.label}
            </button>
          );
        })}
      </div>

      {/* Content */}
      <div style={{ padding: '28px', maxWidth: 1100 }}>
        <ActiveComponent key={activeTab} />
      </div>

      <style>{`
        @keyframes qdrant-spin { to { transform: rotate(360deg); } }
        input:focus, select:focus { outline: none; border-color: ${C.accent} !important; box-shadow: 0 0 0 2px ${C.accent}22; }
      `}</style>
    </div>
  );
}
