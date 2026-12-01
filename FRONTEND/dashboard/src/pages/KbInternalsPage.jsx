import React, { useState, useEffect, useCallback, useRef } from 'react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch } from '../utils/authenticatedFetch';

const HITL = `${API_BASE_URL}/hitl`;

const hitlFetch = async (path, options = {}) => {
  const res = await authenticatedFetch(`${HITL}${path}`, options);
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`HTTP ${res.status}: ${text}`);
  }
  return res.json();
};

// ── Agent definitions ─────────────────────────────────────────────────────────

const AGENTS = [
  { id: 'agent1',  name: 'Tables' },
  { id: 'agent2',  name: 'Columns' },
  { id: 'agent3',  name: 'Joins' },
  { id: 'agent4',  name: 'Constraints' },
  { id: 'agent5',  name: 'Metrics' },
  { id: 'agent6',  name: 'Derived Logic' },
  { id: 'agent7',  name: 'Business Rules' },
  { id: 'agent8',  name: 'Role Mappings' },
  { id: 'agent9',  name: 'Flows' },
  { id: 'agent10', name: 'KPIs' },
  { id: 'agent11', name: 'Query Patterns' },
];

const AGENT_FIELDS = {
  agent1: [
    { name: 'tablename',      label: 'Table Name',               type: 'text',     required: true,  placeholder: 'e.g., customers' },
    { name: 'primarykey',     label: 'Primary Key',              type: 'text',     placeholder: 'e.g., id' },
    { name: 'pk_source',      label: 'PK Source',                type: 'select',   options: ['inferred','explicit','composite'], default: 'inferred' },
    { name: 'foreignkeys',    label: 'Foreign Keys (JSON)',       type: 'textarea', placeholder: '[{"column":"customer_id","ref_table":"customers","ref_column":"id"}]' },
    { name: 'tabletype',      label: 'Table Type',               type: 'select',   options: ['transactional','dimensional','reference','log_event','bridge'] },
    { name: 'hasstatuscolumn',label: 'Has Status Column',        type: 'checkbox' },
    { name: 'hastimecolumns', label: 'Has Time Columns',         type: 'checkbox' },
    { name: 'business_purpose',label:'Business Purpose',         type: 'textarea', placeholder: 'What is this table for?' },
    { name: 'confidence',     label: 'Confidence (0-1)',         type: 'number',   min: 0, max: 1, step: 0.01, default: 0.75 },
  ],
  agent2: [
    { name: 'table',       label: 'Table Name',          type: 'text',   required: true, placeholder: 'e.g., customers' },
    { name: 'column',      label: 'Column Name',         type: 'text',   required: true, placeholder: 'e.g., email' },
    { name: 'datatype',    label: 'Data Type',           type: 'text',   placeholder: 'e.g., VARCHAR(255)' },
    { name: 'role',        label: 'Role',                type: 'select', options: ['identifier','metric','temporal','regular'] },
    { name: 'aggregation', label: 'Aggregation',         type: 'select', options: ['SUM','AVG','COUNT','MIN','MAX','NONE'], default: 'NONE' },
    { name: 'nullable',    label: 'Nullable',            type: 'checkbox', default: true },
    { name: 'nullhandling',label: 'Null Handling',       type: 'select', options: ['STRICT','COALESCE','IGNORE'], default: 'STRICT' },
    { name: 'confidence',  label: 'Confidence (0-1)',    type: 'number', min: 0, max: 1, step: 0.01, default: 0.9 },
  ],
  agent3: [
    { name: 'left_table',  label: 'Left Table',          type: 'text',   required: true, placeholder: 'e.g., orders' },
    { name: 'left_column', label: 'Left Column',         type: 'text',   required: true, placeholder: 'e.g., customer_id' },
    { name: 'right_table', label: 'Right Table',         type: 'text',   required: true, placeholder: 'e.g., customers' },
    { name: 'right_column',label: 'Right Column',        type: 'text',   required: true, placeholder: 'e.g., id' },
    { name: 'jointype',    label: 'Join Type',           type: 'select', options: ['INNER','LEFT','RIGHT','FULL'], default: 'INNER' },
    { name: 'edgetype',    label: 'Edge Type',           type: 'select', options: ['FK','INFERRED','SEMANTIC'], default: 'FK' },
    { name: 'nullable',    label: 'Nullable',            type: 'checkbox' },
    { name: 'confidence',  label: 'Confidence (0-1)',    type: 'number', min: 0, max: 1, step: 0.01, default: 0.7 },
  ],
  agent4: [
    { name: 'table',              label: 'Table Name',           type: 'text',     required: true, placeholder: 'e.g., products' },
    { name: 'column',             label: 'Column Name',          type: 'text',     required: true, placeholder: 'e.g., price' },
    { name: 'operator',           label: 'Operator',             type: 'text',     placeholder: 'e.g., >, <, =, !=, BETWEEN' },
    { name: 'values',             label: 'Values (JSON array)',   type: 'textarea', placeholder: '["100","1000"]' },
    { name: 'description',        label: 'Description',          type: 'textarea', placeholder: 'What does this constraint do?' },
    { name: 'bound',              label: 'Bound',                type: 'checkbox' },
    { name: 'is_mandatory_filter',label: 'Is Mandatory Filter',  type: 'checkbox' },
    { name: 'confidence',         label: 'Confidence (0-1)',     type: 'number',   min: 0, max: 1, step: 0.01, default: 0.95 },
  ],
  agent5: [
    { name: 'metric_name', label: 'Metric Name',       type: 'text',     required: true, placeholder: 'e.g., total_revenue' },
    { name: 'description', label: 'Description',       type: 'textarea', placeholder: 'What does this metric measure?' },
    { name: 'table',       label: 'Table Name',        type: 'text',     required: true, placeholder: 'e.g., sales' },
    { name: 'column',      label: 'Column Name',       type: 'text',     required: true, placeholder: 'e.g., amount' },
    { name: 'aggregation', label: 'Aggregation',       type: 'select',   options: ['SUM','AVG','COUNT','MIN','MAX'] },
    { name: 'formula',     label: 'Formula',           type: 'textarea', placeholder: 'e.g., SUM(sales.amount)' },
    { name: 'null_handling',label:'Null Handling',     type: 'select',   options: ['STRICT','COALESCE','IGNORE'], default: 'STRICT' },
    { name: 'bound',       label: 'Bound',             type: 'checkbox' },
    { name: 'confidence',  label: 'Confidence (0-1)', type: 'number',   min: 0, max: 1, step: 0.01, default: 0.95 },
  ],
  agent6: [
    { name: 'description',     label: 'Description',             type: 'textarea', required: true, placeholder: 'What is this derived logic?' },
    { name: 'sql_case_when',   label: 'SQL CASE WHEN',           type: 'textarea', required: true, placeholder: 'CASE WHEN ... THEN ... END' },
    { name: 'affected_columns',label: 'Affected Columns (JSON)', type: 'textarea', placeholder: '["orders.status"]' },
    { name: 'output_column',   label: 'Output Column',           type: 'text',     placeholder: 'e.g., status_category' },
    { name: 'confidence',      label: 'Confidence (0-1)',        type: 'number',   min: 0, max: 1, step: 0.01, default: 0.95 },
  ],
  agent7: [
    { name: 'rule_id',         label: 'Rule ID',                 type: 'text',     required: true, placeholder: 'e.g., BR001' },
    { name: 'rule_type',       label: 'Rule Type',               type: 'text',     placeholder: 'e.g., validation' },
    { name: 'description',     label: 'Description',             type: 'textarea', required: true, placeholder: 'What is this rule?' },
    { name: 'affected_tables', label: 'Affected Tables (JSON)',  type: 'textarea', placeholder: '["orders","customers"]' },
    { name: 'affected_columns',label: 'Affected Columns (JSON)', type: 'textarea', placeholder: '["orders.total_amount"]' },
    { name: 'has_schema_binding',label:'Has Schema Binding',     type: 'checkbox' },
    { name: 'confidence',      label: 'Confidence (0-1)',        type: 'number',   min: 0, max: 1, step: 0.01, default: 0.98 },
  ],
  agent8: [
    { name: 'role_name',   label: 'Role Name',       type: 'text',     required: true, placeholder: 'e.g., admin' },
    { name: 'description', label: 'Description',     type: 'textarea', placeholder: 'What does this role do?' },
    { name: 'table',       label: 'Table Name',      type: 'text',     placeholder: 'e.g., users' },
    { name: 'column',      label: 'Column Name',     type: 'text',     placeholder: 'e.g., email' },
    { name: 'match_type',  label: 'Match Type',      type: 'text',     placeholder: 'e.g., exact, pattern, regex' },
    { name: 'bound',       label: 'Bound',           type: 'checkbox' },
    { name: 'confidence',  label: 'Confidence (0-1)',type: 'number',   min: 0, max: 1, step: 0.01, default: 0.62 },
  ],
  agent9: [
    { name: 'flow_name',       label: 'Flow Name',               type: 'text',     required: true, placeholder: 'e.g., order_processing' },
    { name: 'description',     label: 'Description',             type: 'textarea', placeholder: 'What is this flow?' },
    { name: 'stages',          label: 'Stages (JSON array)',      type: 'textarea', required: true, placeholder: '["pending","processing","completed"]' },
    { name: 'terminal_states', label: 'Terminal States (JSON)',   type: 'textarea', placeholder: '["completed","cancelled"]' },
    { name: 'primary_table',   label: 'Primary Table',           type: 'text',     placeholder: 'e.g., orders' },
    { name: 'status_column',   label: 'Status Column',           type: 'text',     placeholder: 'e.g., status' },
    { name: 'has_schema_binding',label:'Has Schema Binding',     type: 'checkbox' },
    { name: 'confidence',      label: 'Confidence (0-1)',        type: 'number',   min: 0, max: 1, step: 0.01, default: 0.9 },
  ],
  agent10: [
    { name: 'kpi_name',      label: 'KPI Name',            type: 'text',     required: true, placeholder: 'e.g., customer_lifetime_value' },
    { name: 'description',   label: 'Description',         type: 'textarea', placeholder: 'What does this KPI measure?' },
    { name: 'formula',       label: 'Formula',             type: 'textarea', required: true, placeholder: 'e.g., SUM(orders.total_amount)' },
    { name: 'table_context', label: 'Table Context',       type: 'text',     placeholder: 'e.g., orders' },
    { name: 'dependencies',  label: 'Dependencies (JSON)', type: 'textarea', placeholder: '["orders.total_amount"]' },
    { name: 'has_unresolved',label: 'Has Unresolved',      type: 'checkbox' },
    { name: 'confidence',    label: 'Confidence (0-1)',    type: 'number',   min: 0, max: 1, step: 0.01, default: 0.98 },
  ],
  agent11: [
    { name: 'pattern_name',      label: 'Pattern Name',              type: 'text',     required: true, placeholder: 'e.g., monthly_sales_report' },
    { name: 'pattern_type',      label: 'Pattern Type',              type: 'text',     placeholder: 'e.g., aggregation, join, filter' },
    { name: 'description',       label: 'Description',               type: 'textarea', placeholder: 'What is this pattern?' },
    { name: 'sql',               label: 'SQL Query',                 type: 'textarea', required: true, placeholder: 'SELECT ... FROM ...' },
    { name: 'referenced_tables', label: 'Referenced Tables (JSON)',  type: 'textarea', placeholder: '["orders","customers"]' },
    { name: 'referenced_columns',label: 'Referenced Columns (JSON)', type: 'textarea', placeholder: '["orders.id","customers.name"]' },
    { name: 'has_unresolved',    label: 'Has Unresolved',            type: 'checkbox' },
    { name: 'confidence',        label: 'Confidence (0-1)',          type: 'number',   min: 0, max: 1, step: 0.01, default: 0.56 },
  ],
};

// ── Helpers ───────────────────────────────────────────────────────────────────

const recordLabel = (r) =>
  r.tablename || r.metric_name || r.pattern_name || r.flow_name ||
  r.kpi_name  || r.role_name  || r.rule_id        || r.id || '—';

const parseJsonField = (field, rawValue) => {
  const jsonNames = ['key','stages','columns','tables','dependencies','values','affected','states','references','foreignkeys'];
  const isJson = field.type === 'textarea' && jsonNames.some(n => field.name.includes(n));
  if (isJson && typeof rawValue === 'string' && (rawValue.startsWith('[') || rawValue.startsWith('{'))) {
    try { return JSON.parse(rawValue); } catch { /* keep as string */ }
  }
  return rawValue;
};

const displayValue = (v) => {
  if (v === null || v === undefined) return '—';
  if (typeof v === 'boolean') return v ? '✓ Yes' : '✗ No';
  if (Array.isArray(v) || typeof v === 'object') return JSON.stringify(v, null, 2);
  return String(v);
};

// ── Styles ────────────────────────────────────────────────────────────────────

const C = {
  bg:      '#0f1117', bg2: '#13161f', bg3: '#1a1d27', bg4: '#1e2235',
  border:  '#1e2235', border2: '#2d3148',
  text:    '#e2e8f0', text2: '#94a3b8', text3: '#64748b', text4: '#475569',
  accent:  '#7c3aed', accent2: '#a78bfa', accent3: '#2d1f5e', accent4: '#c4b5fd',
  green:   '#4ade80', red: '#f87171',
};

const S = {
  page:    { display:'flex', flexDirection:'column', height:'100vh', background:C.bg, color:C.text, fontFamily:"'Segoe UI',system-ui,sans-serif", overflow:'hidden' },
  header:  { background:C.bg3, borderBottom:`1px solid ${C.border2}`, padding:'10px 16px', display:'flex', alignItems:'center', gap:10, flexShrink:0 },
  main:    { display:'flex', flex:1, minHeight:0, overflow:'hidden' },
  sidebar: { width:220, borderRight:`1px solid ${C.border2}`, display:'flex', flexDirection:'column', overflow:'hidden' },
  sidebarInner: { display:'flex', flexDirection:'column', overflowY:'auto', padding:8, gap:4 },
  content: { flex:1, display:'flex', flexDirection:'column', overflow:'hidden' },
  toolbar: { padding:'8px 12px', borderBottom:`1px solid ${C.border2}`, display:'flex', gap:8, alignItems:'center', flexShrink:0, flexWrap:'wrap' },
  recView: { flex:1, display:'flex', overflow:'hidden' },
  recList: { width:260, borderRight:`1px solid ${C.border2}`, overflowY:'auto', padding:8, display:'flex', flexDirection:'column', gap:4 },
  recDetail:{ flex:1, padding:16, overflowY:'auto' },
  aiPanel: { width:320, borderLeft:`1px solid ${C.border2}`, display:'flex', flexDirection:'column', overflow:'hidden', background:C.bg2 },
  fieldGroup: { marginBottom:12 },
  label:   { display:'block', fontSize:11, fontWeight:700, color:C.text3, textTransform:'uppercase', marginBottom:4 },
  input:   { width:'100%', padding:'6px 8px', borderRadius:4, border:`1px solid ${C.border2}`, background:C.bg4, color:C.text, fontSize:12, fontFamily:'inherit', boxSizing:'border-box' },
  textarea:{ width:'100%', padding:'6px 8px', borderRadius:4, border:`1px solid ${C.border2}`, background:C.bg4, color:C.text, fontSize:12, fontFamily:"'Courier New',monospace", resize:'vertical', minHeight:60, boxSizing:'border-box' },
  select:  { width:'100%', padding:'6px 8px', borderRadius:4, border:`1px solid ${C.border2}`, background:C.bg4, color:C.text, fontSize:12, fontFamily:'inherit', cursor:'pointer', boxSizing:'border-box' },
  section: { marginBottom:20 },
  sectionTitle:{ fontSize:11, fontWeight:700, color:C.accent2, textTransform:'uppercase', marginBottom:12, paddingBottom:8, borderTop:`1px solid ${C.border2}`, paddingTop:8 },
};

const btn = (variant = 'primary', extra = {}) => ({
  padding:'5px 11px', borderRadius:6, fontSize:12, fontWeight:500, cursor:'pointer', border:'none',
  background: variant === 'ghost' ? C.bg4 : C.accent,
  color: variant === 'ghost' ? C.text2 : '#fff',
  border: variant === 'ghost' ? `1px solid ${C.border2}` : 'none',
  ...extra,
});

// ── Sub-components ────────────────────────────────────────────────────────────

function FieldValue({ value }) {
  return (
    <div style={{ padding:'7px 9px', background:C.bg4, borderRadius:4, border:`1px solid ${C.border2}`, fontSize:12, wordBreak:'break-all', whiteSpace:'pre-wrap', fontFamily:"'Courier New',monospace" }}>
      {displayValue(value)}
    </div>
  );
}

function FieldInput({ field, value, onChange }) {
  const inputStyle = field.type === 'textarea' ? S.textarea : (field.type === 'select' ? S.select : S.input);
  if (field.type === 'checkbox') {
    return (
      <div style={{ display:'flex', alignItems:'center', gap:8, marginTop:4 }}>
        <input type="checkbox" checked={!!value} onChange={e => onChange(e.target.checked)} style={{ cursor:'pointer' }} />
        <span style={{ fontSize:12, color:C.text2 }}>{field.label}</span>
      </div>
    );
  }
  if (field.type === 'select') {
    return (
      <select style={inputStyle} value={value ?? ''} onChange={e => onChange(e.target.value)}>
        <option value="">-- Select --</option>
        {field.options.map(o => <option key={o} value={o}>{o}</option>)}
      </select>
    );
  }
  if (field.type === 'textarea') {
    return <textarea style={inputStyle} value={value ?? ''} onChange={e => onChange(e.target.value)} placeholder={field.placeholder || ''} />;
  }
  if (field.type === 'number') {
    return <input type="number" style={S.input} value={value ?? ''} min={field.min} max={field.max} step={field.step} onChange={e => onChange(e.target.value === '' ? '' : parseFloat(e.target.value))} />;
  }
  return <input type="text" style={S.input} value={value ?? ''} onChange={e => onChange(e.target.value)} placeholder={field.placeholder || ''} />;
}

// ── Main component ─────────────────────────────────────────────────────────────

export default function KbInternalsPage() {
  const [agent, setAgent]           = useState('agent1');
  const [records, setRecords]       = useState([]);
  const [total, setTotal]           = useState(0);
  const [page, setPage]             = useState(1);
  const [activeRecord, setActiveRecord] = useState(null); // full loaded record
  const [detailMode, setDetailMode] = useState('view'); // 'view' | 'edit' | 'create'
  const [formData, setFormData]     = useState({});
  const [view, setView]             = useState('records');
  const [activity, setActivity]     = useState([]);
  const [versions, setVersions]     = useState([]);
  const [versionPage, setVersionPage]   = useState(1);
  const [versionTotal, setVersionTotal] = useState(0);
  const [versionAgent, setVersionAgent] = useState('');
  const [health, setHealth]         = useState(null);
  const [statsText, setStatsText]   = useState(null);
  const [loading, setLoading]       = useState(false);
  const [saving, setSaving]         = useState(false);
  const [error, setError]           = useState(null);
  const [aiMessages, setAiMessages] = useState([]);
  const [aiInput, setAiInput]       = useState('');
  const [aiLoading, setAiLoading]   = useState(false);
  const aiEndRef = useRef(null);
  const PAGE_SIZE = 50;

  // Health check
  const checkHealth = useCallback(async () => {
    try {
      const data = await hitlFetch('/health');
      setHealth(data.api === 'ok' ? 'ok' : 'error');
    } catch { setHealth('error'); }
  }, []);

  useEffect(() => { checkHealth(); const t = setInterval(checkHealth, 30000); return () => clearInterval(t); }, [checkHealth]);

  // Load records
  const loadRecords = useCallback(async (agentId = agent, pg = page) => {
    setLoading(true); setError(null);
    try {
      const data = await hitlFetch(`/${agentId}/records?page=${pg}&page_size=${PAGE_SIZE}`);
      setRecords(data.items || []);
      setTotal(data.total || 0);
    } catch (e) { setError(e.message); }
    finally { setLoading(false); }
  }, [agent, page]);

  useEffect(() => { loadRecords(agent, page); }, [agent, page]); // eslint-disable-line react-hooks/exhaustive-deps

  // Load activity
  const loadActivity = useCallback(async () => {
    try {
      const data = await hitlFetch('/activity?limit=100');
      setActivity(Array.isArray(data) ? data : []);
    } catch { setActivity([]); }
  }, []);

  // Load version history
  const loadVersions = useCallback(async (pg = 1, agentFilter = versionAgent) => {
    try {
      const qs = new URLSearchParams({ page: pg, page_size: 50, ...(agentFilter ? { agent: agentFilter } : {}) });
      const data = await hitlFetch(`/versions?${qs}`);
      setVersions(data.items || []);
      setVersionTotal(data.total || 0);
      setVersionPage(pg);
    } catch { setVersions([]); }
  }, [versionAgent]);

  const switchAgent = (id) => {
    setAgent(id); setPage(1);
    setActiveRecord(null); setDetailMode('view'); setFormData({});
  };

  const switchView = (v) => {
    setView(v);
    if (v === 'activity') loadActivity();
    if (v === 'versions') loadVersions(1, versionAgent);
  };

  // Select record
  const selectRecord = async (id) => {
    setDetailMode('view'); setFormData({});
    try {
      const rec = await hitlFetch(`/${agent}/records/${id}`);
      setActiveRecord(rec);
    } catch (e) { setError(e.message); }
  };

  // Start create
  const startCreate = () => {
    const defaults = {};
    (AGENT_FIELDS[agent] || []).forEach(f => { if (f.default !== undefined) defaults[f.name] = f.default; });
    setFormData(defaults); setActiveRecord(null); setDetailMode('create');
  };

  // Start edit
  const startEdit = () => {
    if (!activeRecord) return;
    const fd = {};
    (AGENT_FIELDS[agent] || []).forEach(f => {
      const v = activeRecord[f.name];
      fd[f.name] = Array.isArray(v) ? JSON.stringify(v, null, 2) : (v ?? '');
    });
    setFormData(fd); setDetailMode('edit');
  };

  const setField = (name, value) => setFormData(prev => ({ ...prev, [name]: value }));

  // Save (create or update)
  const save = async () => {
    const fields = AGENT_FIELDS[agent] || [];
    const data = {};
    const errors = [];
    fields.forEach(f => {
      let v = formData[f.name];
      if (f.type === 'checkbox') { data[f.name] = !!v; return; }
      if (v === '' || v === null || v === undefined) {
        if (f.required) errors.push(`${f.label} is required`);
        return;
      }
      data[f.name] = parseJsonField(f, v);
    });
    if (errors.length) { alert(errors.join('\n')); return; }

    setSaving(true);
    try {
      if (detailMode === 'create') {
        const res = await hitlFetch(`/${agent}/records`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
        });
        alert(`Created: ${res.id}`);
      } else {
        await hitlFetch(`/${agent}/records/${activeRecord.id}`, {
          method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
        });
        alert('Saved');
      }
      await loadRecords(agent, page);
      setDetailMode('view'); setFormData({});
      if (detailMode === 'edit') await selectRecord(activeRecord.id);
    } catch (e) { alert(`Error: ${e.message}`); }
    finally { setSaving(false); }
  };

  const deleteRecord = async (id) => {
    if (!confirm('Delete this record?')) return;
    try {
      await hitlFetch(`/${agent}/records/${id}`, { method: 'DELETE' });
      setActiveRecord(null); setDetailMode('view');
      await loadRecords(agent, page);
    } catch (e) { alert(`Error: ${e.message}`); }
  };

  const exportRecords = async () => {
    try {
      const res = await authenticatedFetch(`${HITL}/${agent}/export`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a'); a.href = url; a.download = `${agent}_export.json`; a.click();
      URL.revokeObjectURL(url);
    } catch (e) { alert(`Export failed: ${e.message}`); }
  };

  const loadFromQdrant = async () => {
    try { await hitlFetch(`/load-from-qdrant`, { method: 'POST' }); alert('Loaded from Qdrant'); await loadRecords(); }
    catch (e) { alert(`Error: ${e.message}`); }
  };

  const syncToQdrant = async () => {
    try { await hitlFetch(`/sync-to-qdrant`, { method: 'POST' }); alert('Synced to Qdrant'); }
    catch (e) { alert(`Error: ${e.message}`); }
  };

  const showStats = async () => {
    try {
      const data = await hitlFetch('/stats/agents');
      setStatsText(JSON.stringify(data, null, 2));
    } catch (e) { setStatsText(`Error: ${e.message}`); }
  };

  // AI chat
  useEffect(() => { aiEndRef.current?.scrollIntoView({ behavior: 'smooth' }); }, [aiMessages]);

  const sendAiMessage = async () => {
    const text = aiInput.trim();
    if (!text || aiLoading) return;
    setAiInput('');
    setAiMessages(prev => [...prev, { role: 'user', text }]);
    setAiLoading(true);
    try {
      const data = await hitlFetch('/ai/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message: text, agent, record_id: activeRecord?.id }),
      });
      setAiMessages(prev => [...prev, { role: 'assistant', text: data.reply || data.message || JSON.stringify(data) }]);
    } catch (e) {
      setAiMessages(prev => [...prev, { role: 'assistant', text: `Error: ${e.message}` }]);
    } finally { setAiLoading(false); }
  };

  // ── Render helpers ──────────────────────────────────────────────────────────

  const totalPages = Math.ceil(total / PAGE_SIZE);
  const fields = AGENT_FIELDS[agent] || [];

  const renderDetailView = () => {
    if (detailMode === 'create' || detailMode === 'edit') {
      const isCreate = detailMode === 'create';
      return (
        <div>
          <div style={{ display:'flex', justifyContent:'space-between', alignItems:'center', marginBottom:16 }}>
            <div>
              <div style={{ fontSize:14, fontWeight:700, color:C.accent2 }}>{isCreate ? '+ Create Record' : '✎ Edit Record'}</div>
              {!isCreate && activeRecord && <div style={{ fontSize:11, color:C.text3, marginTop:2 }}>ID: {activeRecord.id}</div>}
            </div>
          </div>
          {groupFields(fields).map(([section, sFields]) => sFields.length > 0 && (
            <div key={section} style={S.section}>
              <div style={S.sectionTitle}>{section}</div>
              {sFields.map(f => (
                <div key={f.name} style={S.fieldGroup}>
                  {f.type !== 'checkbox' && (
                    <label style={S.label}>{f.label}{f.required && <span style={{ color:C.red }}> *</span>}</label>
                  )}
                  <FieldInput field={f} value={formData[f.name]} onChange={v => setField(f.name, v)} />
                </div>
              ))}
            </div>
          ))}
          <div style={{ display:'flex', gap:8, paddingTop:12, borderTop:`1px solid ${C.border2}` }}>
            <button style={btn('primary')} onClick={save} disabled={saving}>{saving ? 'Saving…' : (isCreate ? '✓ Create' : '✓ Save')}</button>
            <button style={btn('ghost')} onClick={() => { setDetailMode('view'); setFormData({}); }}>✕ Cancel</button>
          </div>
        </div>
      );
    }

    if (!activeRecord) {
      return (
        <div style={{ display:'flex', alignItems:'center', justifyContent:'center', height:'100%', color:C.text4, flexDirection:'column', gap:8 }}>
          <div style={{ fontSize:24 }}>📋</div>
          <div style={{ fontSize:13 }}>Select a record to view details</div>
        </div>
      );
    }

    return (
      <div>
        <div style={{ display:'flex', justifyContent:'space-between', alignItems:'center', marginBottom:16 }}>
          <div>
            <div style={{ fontSize:14, fontWeight:700, color:C.accent2 }}>
              {AGENTS.find(a => a.id === agent)?.name} Record
            </div>
            <div style={{ fontSize:11, color:C.text3, marginTop:2 }}>ID: {activeRecord.id}</div>
          </div>
          <div style={{ display:'flex', gap:8 }}>
            <button style={btn('primary', { fontSize:11 })} onClick={startEdit}>✎ Edit</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={() => deleteRecord(activeRecord.id)}>🗑 Delete</button>
          </div>
        </div>
        {groupFields(fields).map(([section, sFields]) => sFields.length > 0 && (
          <div key={section} style={S.section}>
            <div style={S.sectionTitle}>{section}</div>
            {sFields.map(f => (
              <div key={f.name} style={{ marginBottom:10 }}>
                <div style={{ fontSize:11, fontWeight:600, color:C.text3, marginBottom:4 }}>{f.label}</div>
                <FieldValue value={activeRecord[f.name]} />
              </div>
            ))}
          </div>
        ))}
      </div>
    );
  };

  return (
    <div style={S.page}>
      {/* Header */}
      <div style={S.header}>
        <span style={{ fontSize:16, fontWeight:700, color:C.accent2 }}>⬡ HITL KB Manager</span>
        <span style={{ fontSize:11, padding:'3px 8px', borderRadius:99, background:C.bg4, border:`1px solid ${C.border2}`, color: health === 'ok' ? C.green : health === 'error' ? C.red : C.text3 }}>
          {health === 'ok' ? '● API' : health === 'error' ? '✕ API' : '○ API'}
        </span>
        <span style={{ fontSize:11, padding:'3px 8px', borderRadius:99, background:C.bg4, border:`1px solid ${C.border2}`, color:C.text3 }}>
          {total} records
        </span>
        <div style={{ marginLeft:'auto', display:'flex', gap:8 }}>
          <button style={btn('ghost', { fontSize:11 })} onClick={() => loadRecords(agent, page)}>⟳ Refresh</button>
        </div>
      </div>

      <div style={S.main}>
        {/* Sidebar */}
        <div style={S.sidebar}>
          <div style={{ padding:'8px 12px', fontSize:11, fontWeight:700, color:C.text3, textTransform:'uppercase', borderBottom:`1px solid ${C.border2}`, flexShrink:0 }}>Agents</div>
          <div style={S.sidebarInner}>
            {AGENTS.map(a => (
              <button key={a.id} onClick={() => switchAgent(a.id)}
                style={{ padding:'8px 12px', borderRadius:6, cursor:'pointer', fontSize:12, textAlign:'left', border:`1px solid ${a.id === agent ? C.accent : C.border2}`, background: a.id === agent ? C.accent3 : C.bg4, color: a.id === agent ? C.accent4 : C.text3, transition:'all .15s' }}>
                {a.name}
              </button>
            ))}
          </div>
        </div>

        {/* Main content */}
        <div style={S.content}>
          {/* Toolbar */}
          <div style={S.toolbar}>
            <button style={btn('primary', { fontSize:11 })} onClick={startCreate}>+ New</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={() => switchView('records')}>Records</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={() => switchView('activity')}>Activity</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={() => switchView('versions')}>Versions</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={exportRecords}>Export</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={loadFromQdrant} title="Load from Qdrant → SQLite">⬇ Qdrant</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={syncToQdrant} title="Sync SQLite → Qdrant">⬆ Sync</button>
            <button style={btn('ghost', { fontSize:11 })} onClick={showStats}>Stats</button>
          </div>

          {/* Records view */}
          {view === 'records' && (
            <div style={S.recView}>
              {/* List */}
              <div style={S.recList}>
                {loading && <div style={{ color:C.text3, fontSize:12, padding:8 }}>Loading…</div>}
                {error   && <div style={{ color:C.red,   fontSize:12, padding:8 }}>Error: {error}</div>}
                {!loading && !error && records.length === 0 && (
                  <div style={{ color:C.text4, fontSize:12, padding:8 }}>No records</div>
                )}
                {records.map(r => (
                  <button key={r.id} onClick={() => selectRecord(r.id)}
                    style={{ padding:'8px 10px', borderRadius:4, cursor:'pointer', fontSize:12, textAlign:'left', background: activeRecord?.id === r.id ? C.accent3 : C.bg4, color: activeRecord?.id === r.id ? C.accent4 : C.text, border:`1px solid ${activeRecord?.id === r.id ? C.accent : C.border2}`, transition:'all .15s' }}>
                    <div style={{ fontWeight:500, overflow:'hidden', textOverflow:'ellipsis', whiteSpace:'nowrap' }}>{recordLabel(r)}</div>
                    <div style={{ fontSize:10, color:C.text4, marginTop:2 }}>ID: {String(r.id).substring(0, 12)}…</div>
                  </button>
                ))}
                {/* Pagination */}
                {totalPages > 1 && (
                  <div style={{ display:'flex', gap:6, alignItems:'center', justifyContent:'center', padding:8, marginTop:'auto', borderTop:`1px solid ${C.border2}` }}>
                    <button style={btn('ghost', { fontSize:11, padding:'3px 7px' })} disabled={page <= 1} onClick={() => setPage(p => p - 1)}>‹</button>
                    <span style={{ fontSize:11, color:C.text3 }}>{page} / {totalPages}</span>
                    <button style={btn('ghost', { fontSize:11, padding:'3px 7px' })} disabled={page >= totalPages} onClick={() => setPage(p => p + 1)}>›</button>
                  </div>
                )}
              </div>
              {/* Detail */}
              <div style={S.recDetail}>{renderDetailView()}</div>
            </div>
          )}

          {/* Activity view */}
          {view === 'activity' && (
            <div style={{ flex:1, overflowY:'auto', padding:16 }}>
              <div style={{ fontSize:14, fontWeight:600, marginBottom:12 }}>Activity Log</div>
              {activity.length === 0 && <div style={{ color:C.text4 }}>No activity yet</div>}
              {activity.map((log, i) => (
                <div key={i} style={{ padding:8, borderBottom:`1px solid ${C.border2}`, marginBottom:8 }}>
                  <div style={{ fontWeight:500, fontSize:12 }}>
                    <span style={{ color:C.accent }}>{String(log.action || '').toUpperCase()}</span>
                    {log.entry_name ? ` – ${log.entry_name}` : ''}
                  </div>
                  {log.detail && <div style={{ fontSize:11, color:C.text3, marginTop:2 }}>{log.detail}</div>}
                  <div style={{ fontSize:10, color:C.text4, marginTop:2 }}>
                    {log.timestamp ? new Date(log.timestamp).toLocaleString() : ''}
                    {log.edited_by ? ` by ${log.edited_by}` : ''}
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Versions view */}
          {view === 'versions' && (
            <div style={{ flex:1, overflowY:'auto', padding:16 }}>
              <div style={{ display:'flex', justifyContent:'space-between', alignItems:'center', marginBottom:12 }}>
                <div style={{ fontSize:14, fontWeight:600 }}>Version History</div>
                <div style={{ display:'flex', gap:8 }}>
                  <select style={{ ...S.select, width:'auto', fontSize:11 }} value={versionAgent} onChange={e => { setVersionAgent(e.target.value); loadVersions(1, e.target.value); }}>
                    <option value="">All Agents</option>
                    {AGENTS.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
                  </select>
                  <button style={btn('ghost', { fontSize:11 })} onClick={() => loadVersions(1, versionAgent)}>🔄</button>
                </div>
              </div>
              {versions.length === 0 && <div style={{ color:C.text4 }}>No versions found</div>}
              {versions.map((v, i) => (
                <div key={i} style={{ padding:8, borderBottom:`1px solid ${C.border2}`, marginBottom:8, fontSize:12 }}>
                  <div style={{ fontWeight:500 }}>{v.entry_name || v.id}</div>
                  <div style={{ fontSize:11, color:C.text3, marginTop:2 }}>{v.action} — {v.agent}</div>
                  <div style={{ fontSize:10, color:C.text4, marginTop:2 }}>{v.timestamp ? new Date(v.timestamp).toLocaleString() : ''}</div>
                </div>
              ))}
              {/* Pagination */}
              {Math.ceil(versionTotal / 50) > 1 && (
                <div style={{ display:'flex', gap:6, justifyContent:'center', marginTop:12 }}>
                  <button style={btn('ghost', { fontSize:11 })} disabled={versionPage <= 1} onClick={() => loadVersions(versionPage - 1, versionAgent)}>‹</button>
                  <span style={{ fontSize:11, color:C.text3, alignSelf:'center' }}>{versionPage} / {Math.ceil(versionTotal / 50)}</span>
                  <button style={btn('ghost', { fontSize:11 })} disabled={versionPage >= Math.ceil(versionTotal / 50)} onClick={() => loadVersions(versionPage + 1, versionAgent)}>›</button>
                </div>
              )}
            </div>
          )}
        </div>

        {/* AI Panel */}
        <div style={S.aiPanel}>
          <div style={{ padding:'10px 12px', borderBottom:`1px solid ${C.border2}`, fontWeight:600, fontSize:12, flexShrink:0 }}>🤖 AI Assistant</div>
          <div style={{ flex:1, overflowY:'auto', padding:12, display:'flex', flexDirection:'column', gap:8 }}>
            {aiMessages.map((m, i) => (
              <div key={i} style={{ padding:'7px 10px', borderRadius:6, fontSize:11, lineHeight:1.4, background: m.role === 'user' ? C.accent3 : C.bg4, color: m.role === 'user' ? C.accent4 : C.text2, marginLeft: m.role === 'user' ? 20 : 0, marginRight: m.role === 'user' ? 0 : 20 }}>
                {m.text}
              </div>
            ))}
            {aiLoading && <div style={{ color:C.text3, fontSize:11, padding:4 }}>Thinking…</div>}
            <div ref={aiEndRef} />
          </div>
          <div style={{ padding:10, borderTop:`1px solid ${C.border2}`, display:'flex', gap:6, flexShrink:0 }}>
            <input style={{ ...S.input, fontSize:11 }} value={aiInput} onChange={e => setAiInput(e.target.value)} placeholder="Ask about the data…" onKeyDown={e => e.key === 'Enter' && sendAiMessage()} />
            <button style={btn('primary', { fontSize:11, padding:'5px 9px', flexShrink:0 })} onClick={sendAiMessage} disabled={aiLoading}>Send</button>
          </div>
        </div>
      </div>

      {/* Stats modal */}
      {statsText && (
        <div style={{ position:'fixed', inset:0, background:'rgba(0,0,0,0.7)', display:'flex', alignItems:'center', justifyContent:'center', zIndex:999 }} onClick={() => setStatsText(null)}>
          <div style={{ background:C.bg3, border:`1px solid ${C.border2}`, borderRadius:8, padding:20, maxWidth:600, width:'90%', maxHeight:'70vh', overflow:'auto' }} onClick={e => e.stopPropagation()}>
            <div style={{ display:'flex', justifyContent:'space-between', marginBottom:12 }}>
              <div style={{ fontWeight:700, color:C.accent2 }}>Agent Stats</div>
              <button style={btn('ghost', { fontSize:11 })} onClick={() => setStatsText(null)}>✕</button>
            </div>
            <pre style={{ fontSize:11, color:C.text2, whiteSpace:'pre-wrap', fontFamily:"'Courier New',monospace" }}>{statsText}</pre>
          </div>
        </div>
      )}
    </div>
  );
}

// ── Field grouping ─────────────────────────────────────────────────────────────

const BASIC  = ['tablename','table','column','metric_name','flow_name','kpi_name','pattern_name','role_name','rule_id','left_table','right_table'];
const ADV    = ['confidence','embed_status','bound','has_unresolved','has_schema_binding'];
const DETAIL = ['description','business_purpose','sql','formula','sql_case_when'];

function groupFields(fields) {
  const sections = { 'Basic Info': [], 'Details': [], 'Configuration': [], 'Advanced': [] };
  fields.forEach(f => {
    if (BASIC.includes(f.name))       sections['Basic Info'].push(f);
    else if (ADV.includes(f.name))    sections['Advanced'].push(f);
    else if (DETAIL.includes(f.name)) sections['Details'].push(f);
    else                               sections['Configuration'].push(f);
  });
  return Object.entries(sections);
}
