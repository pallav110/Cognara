import React, { useEffect, useState, useMemo } from 'react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import '../styles/darkThemePurple.css';

const formatDate = (ts) => {
  if (!ts) return '—';
  return new Date(ts).toLocaleString(undefined, {
    year: 'numeric', month: 'short', day: 'numeric',
    hour: '2-digit', minute: '2-digit',
  });
};

const ACTION_COLORS = {
  CREATE: { bg: 'rgba(16,185,129,0.15)', color: '#10B981' },
  UPDATE: { bg: 'rgba(59,130,246,0.15)', color: '#3B82F6' },
  DELETE: { bg: 'rgba(239,68,68,0.15)', color: '#EF4444' },
};

const RESOURCE_LABELS = {
  dashboard: 'Dashboard',
  report: 'Report',
  widget: 'Widget',
  chart: 'Chart',
};

// ── Activity Feed ────────────────────────────────────────────────────────────

const ActivityFeed = () => {
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError('');
    authenticatedFetchJson(`${API_BASE_URL}/admin/resource-activity`)
      .then((data) => { if (!cancelled) setItems(Array.isArray(data) ? data : []); })
      .catch((e) => { if (!cancelled) setError(String(e?.message || 'Failed to load activity')); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, []);

  if (loading) {
    return <div style={{ color: 'var(--secondary-text)', padding: '24px' }}>Loading…</div>;
  }
  if (error) {
    return (
      <div style={{ color: 'var(--error-color)', background: 'rgba(239,68,68,0.1)', borderRadius: '8px', padding: '12px', fontSize: '13px' }}>
        {error}
      </div>
    );
  }
  if (!items.length) {
    return <div style={{ color: 'var(--secondary-text)', padding: '24px', fontSize: '13px' }}>No activity found.</div>;
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
      {items.map((item, i) => {
        const ac = ACTION_COLORS[item.action] || {};
        const resourceLabel = RESOURCE_LABELS[item.resource_type] || item.resource_type;
        return (
          <div
            key={i}
            style={{
              background: 'var(--card-bg)',
              border: '1px solid var(--border-color)',
              borderRadius: '8px',
              padding: '14px 16px',
              display: 'flex',
              alignItems: 'flex-start',
              gap: '14px',
            }}
          >
            <span
              style={{
                background: ac.bg,
                color: ac.color,
                borderRadius: '4px',
                padding: '2px 8px',
                fontSize: '11px',
                fontWeight: 600,
                flexShrink: 0,
                marginTop: '2px',
              }}
            >
              {item.action}
            </span>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ color: 'var(--primary-text)', fontSize: '14px', lineHeight: '1.4' }}>
                <span style={{ fontWeight: 600 }}>{item.user_name || 'Unknown user'}</span>
                {' '}{item.action === 'CREATE' ? 'created' : 'deleted'}{' '}
                {resourceLabel.toLowerCase()}{' '}
                <span style={{ fontStyle: 'italic', color: 'var(--accent-purple-light)' }}>
                  &ldquo;{item.resource_name || '—'}&rdquo;
                </span>
              </div>
              <div style={{ color: 'var(--muted-text)', fontSize: '12px', marginTop: '4px' }}>
                {formatDate(item.timestamp)}
              </div>
            </div>
            <span
              style={{
                background: 'var(--muted-bg)',
                color: 'var(--secondary-text)',
                borderRadius: '4px',
                padding: '2px 8px',
                fontSize: '11px',
                flexShrink: 0,
              }}
            >
              {resourceLabel}
            </span>
          </div>
        );
      })}
    </div>
  );
};

// ── Full Audit Log ───────────────────────────────────────────────────────────

const FullAuditLog = () => {
  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const [resourceType, setResourceType] = useState('');
  const [actionType, setActionType] = useState('');
  const [fromTs, setFromTs] = useState('');
  const [toTs, setToTs] = useState('');
  const [page, setPage] = useState(1);
  const limit = 20;

  const [expandedId, setExpandedId] = useState(null);

  const queryString = useMemo(() => {
    const params = new URLSearchParams();
    params.set('limit', String(limit));
    params.set('offset', String((page - 1) * limit));
    if (resourceType) params.set('resource_type', resourceType);
    if (actionType) params.set('action_type', actionType);
    if (fromTs) params.set('from_ts', fromTs.replace('T', ' '));
    if (toTs) params.set('to_ts', toTs.replace('T', ' '));
    return params.toString();
  }, [page, resourceType, actionType, fromTs, toTs]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError('');
    authenticatedFetchJson(`${API_BASE_URL}/admin/audit-logs?${queryString}`)
      .then((data) => {
        if (!cancelled) {
          setItems(Array.isArray(data?.items) ? data.items : []);
          setTotal(Number(data?.total || 0));
        }
      })
      .catch((e) => { if (!cancelled) setError(String(e?.message || 'Failed to load audit logs')); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [queryString]);

  const totalPages = Math.max(1, Math.ceil(total / limit));

  const reset = () => {
    setPage(1);
    setResourceType('');
    setActionType('');
    setFromTs('');
    setToTs('');
  };

  const inputStyle = {
    background: 'var(--muted-bg)',
    border: '1px solid var(--border-color)',
    borderRadius: '6px',
    color: 'var(--primary-text)',
    padding: '6px 10px',
    fontSize: '13px',
    width: '100%',
    colorScheme: 'dark',
  };

  const labelStyle = {
    display: 'block',
    fontSize: '11px',
    color: 'var(--muted-text)',
    marginBottom: '4px',
    textTransform: 'uppercase',
    letterSpacing: '0.05em',
  };

  return (
    <div>
      {/* Filters */}
      <div
        style={{
          background: 'var(--card-bg)',
          border: '1px solid var(--border-color)',
          borderRadius: '10px',
          padding: '16px',
          marginBottom: '16px',
        }}
      >
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: '12px' }}>
          <div>
            <label style={labelStyle}>Resource type</label>
            <select value={resourceType} onChange={(e) => { setPage(1); setResourceType(e.target.value); }} style={inputStyle}>
              <option value="">All</option>
              <option value="dashboard">Dashboard</option>
              <option value="report">Report</option>
              <option value="widget">Widget</option>
              <option value="chart">Chart</option>
            </select>
          </div>
          <div>
            <label style={labelStyle}>Action</label>
            <select value={actionType} onChange={(e) => { setPage(1); setActionType(e.target.value); }} style={inputStyle}>
              <option value="">All</option>
              <option value="CREATE">Create</option>
              <option value="UPDATE">Update</option>
              <option value="DELETE">Delete</option>
            </select>
          </div>
          <div>
            <label style={labelStyle}>From</label>
            <input type="datetime-local" value={fromTs} onChange={(e) => { setPage(1); setFromTs(e.target.value); }} style={inputStyle} />
          </div>
          <div>
            <label style={labelStyle}>To</label>
            <input type="datetime-local" value={toTs} onChange={(e) => { setPage(1); setToTs(e.target.value); }} style={inputStyle} />
          </div>
          <div style={{ display: 'flex', alignItems: 'flex-end' }}>
            <button
              onClick={reset}
              style={{
                background: 'var(--hover-bg)',
                border: '1px solid var(--border-color)',
                borderRadius: '6px',
                color: 'var(--secondary-text)',
                padding: '6px 14px',
                fontSize: '13px',
                cursor: 'pointer',
                width: '100%',
              }}
            >
              Reset
            </button>
          </div>
        </div>
      </div>

      {error && (
        <div style={{ color: 'var(--error-color)', background: 'rgba(239,68,68,0.1)', borderRadius: '8px', padding: '12px', marginBottom: '12px', fontSize: '13px' }}>
          {error}
        </div>
      )}

      {/* Table */}
      <div style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', borderRadius: '10px', overflow: 'hidden' }}>
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
            <thead>
              <tr style={{ borderBottom: '1px solid var(--border-color)', background: 'var(--secondary-bg)' }}>
                {['ID', 'User ID', 'Action', 'Resource', 'Resource ID', 'Status', 'Timestamp', ''].map((h) => (
                  <th key={h} style={{ textAlign: 'left', padding: '10px 14px', color: 'var(--muted-text)', fontWeight: 500, whiteSpace: 'nowrap' }}>
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <tr>
                  <td colSpan={8} style={{ padding: '24px 14px', color: 'var(--secondary-text)' }}>Loading…</td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={8} style={{ padding: '24px 14px', color: 'var(--secondary-text)' }}>No logs found.</td>
                </tr>
              ) : (
                items.map((row) => {
                  const ac = ACTION_COLORS[row.action_type] || {};
                  const isExpanded = expandedId === row.id;
                  return (
                    <React.Fragment key={row.id}>
                      <tr
                        style={{ borderBottom: '1px solid var(--border-color)', cursor: 'pointer' }}
                        onClick={() => setExpandedId(isExpanded ? null : row.id)}
                      >
                        <td style={{ padding: '10px 14px', color: 'var(--muted-text)' }}>{row.id}</td>
                        <td style={{ padding: '10px 14px', color: 'var(--primary-text)' }}>{row.user_id ?? '—'}</td>
                        <td style={{ padding: '10px 14px' }}>
                          <span style={{ background: ac.bg, color: ac.color, borderRadius: '4px', padding: '2px 8px', fontSize: '11px', fontWeight: 600 }}>
                            {row.action_type}
                          </span>
                        </td>
                        <td style={{ padding: '10px 14px', color: 'var(--primary-text)' }}>
                          {RESOURCE_LABELS[row.resource_type] || row.resource_type}
                        </td>
                        <td style={{ padding: '10px 14px', color: 'var(--secondary-text)' }}>{row.resource_id}</td>
                        <td style={{ padding: '10px 14px' }}>
                          <span style={{
                            background: row.operation_status === 'SUCCESS' ? 'rgba(16,185,129,0.15)' : 'rgba(239,68,68,0.15)',
                            color: row.operation_status === 'SUCCESS' ? 'var(--success-color)' : 'var(--error-color)',
                            borderRadius: '4px', padding: '2px 8px', fontSize: '11px', fontWeight: 600,
                          }}>
                            {row.operation_status}
                          </span>
                        </td>
                        <td style={{ padding: '10px 14px', color: 'var(--secondary-text)', whiteSpace: 'nowrap' }}>
                          {formatDate(row.timestamp)}
                        </td>
                        <td style={{ padding: '10px 14px', color: 'var(--accent-purple-light)', fontSize: '12px', whiteSpace: 'nowrap' }}>
                          {isExpanded ? 'Hide ▲' : 'Details ▼'}
                        </td>
                      </tr>
                      {isExpanded && (
                        <tr style={{ borderBottom: '1px solid var(--border-color)', background: 'var(--secondary-bg)' }}>
                          <td colSpan={8} style={{ padding: '14px 16px' }}>
                            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '12px' }}>
                              <div>
                                <div style={{ color: 'var(--muted-text)', marginBottom: '6px', fontSize: '11px', fontWeight: 600, textTransform: 'uppercase', letterSpacing: '0.05em' }}>
                                  Before
                                </div>
                                {row.before_state ? (
                                  <pre style={{ background: 'var(--muted-bg)', border: '1px solid var(--border-color)', borderRadius: '6px', padding: '10px', color: 'var(--primary-text)', overflowX: 'auto', margin: 0, fontSize: '12px', lineHeight: 1.5 }}>
                                    {JSON.stringify(row.before_state, null, 2)}
                                  </pre>
                                ) : (
                                  <span style={{ color: 'var(--muted-text)', fontSize: '12px' }}>—</span>
                                )}
                              </div>
                              <div>
                                <div style={{ color: 'var(--muted-text)', marginBottom: '6px', fontSize: '11px', fontWeight: 600, textTransform: 'uppercase', letterSpacing: '0.05em' }}>
                                  After
                                </div>
                                {row.after_state ? (
                                  <pre style={{ background: 'var(--muted-bg)', border: '1px solid var(--border-color)', borderRadius: '6px', padding: '10px', color: 'var(--primary-text)', overflowX: 'auto', margin: 0, fontSize: '12px', lineHeight: 1.5 }}>
                                    {JSON.stringify(row.after_state, null, 2)}
                                  </pre>
                                ) : (
                                  <span style={{ color: 'var(--muted-text)', fontSize: '12px' }}>—</span>
                                )}
                              </div>
                            </div>
                            {row.error_message && (
                              <div style={{ marginTop: '10px', color: 'var(--error-color)', fontSize: '12px' }}>
                                <span style={{ fontWeight: 600 }}>Error: </span>{row.error_message}
                              </div>
                            )}
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        {/* Pagination */}
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '10px 14px', borderTop: '1px solid var(--border-color)' }}>
          <div style={{ color: 'var(--secondary-text)', fontSize: '13px' }}>
            {total} total &middot; Page{' '}
            <strong style={{ color: 'var(--primary-text)' }}>{page}</strong> of {totalPages}
          </div>
          <div style={{ display: 'flex', gap: '8px' }}>
            {[
              { label: 'Prev', disabled: page <= 1, onClick: () => setPage((p) => Math.max(1, p - 1)) },
              { label: 'Next', disabled: page >= totalPages, onClick: () => setPage((p) => p + 1) },
            ].map(({ label, disabled, onClick }) => (
              <button
                key={label}
                disabled={disabled || loading}
                onClick={onClick}
                style={{
                  background: 'var(--hover-bg)',
                  border: '1px solid var(--border-color)',
                  borderRadius: '6px',
                  color: disabled ? 'var(--muted-text)' : 'var(--primary-text)',
                  padding: '5px 12px',
                  fontSize: '13px',
                  cursor: disabled ? 'not-allowed' : 'pointer',
                  opacity: disabled ? 0.5 : 1,
                }}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
};

// ── Page ─────────────────────────────────────────────────────────────────────

const AdminAuditLogsPage = () => {
  const [tab, setTab] = useState('activity');

  return (
    <div className="dark-theme-purple" style={{ background: 'var(--primary-bg)', minHeight: '100%', padding: '24px' }}>
      <div style={{ maxWidth: '1200px', margin: '0 auto' }}>
        <div style={{ marginBottom: '20px' }}>
          <h1 style={{ fontSize: '20px', fontWeight: 600, color: 'var(--primary-text)', margin: 0 }}>Audit Logs</h1>
          <p style={{ color: 'var(--secondary-text)', fontSize: '13px', marginTop: '4px' }}>
            Track dashboard and report creation, deletion, and all platform changes.
          </p>
        </div>

        {/* Tabs */}
        <div style={{ display: 'flex', gap: '4px', borderBottom: '1px solid var(--border-color)', marginBottom: '20px' }}>
          {[
            { id: 'activity', label: 'Activity Feed' },
            { id: 'full', label: 'Full Audit Log' },
          ].map(({ id, label }) => (
            <button
              key={id}
              onClick={() => setTab(id)}
              style={{
                background: 'none',
                border: 'none',
                borderBottom: tab === id ? '2px solid var(--accent-purple)' : '2px solid transparent',
                padding: '8px 16px',
                marginBottom: '-1px',
                fontSize: '13px',
                fontWeight: tab === id ? 600 : 400,
                color: tab === id ? 'var(--accent-purple-light)' : 'var(--secondary-text)',
                cursor: 'pointer',
                transition: 'color 0.15s',
              }}
            >
              {label}
            </button>
          ))}
        </div>

        {tab === 'activity' ? <ActivityFeed /> : <FullAuditLog />}
      </div>
    </div>
  );
};

export default AdminAuditLogsPage;
