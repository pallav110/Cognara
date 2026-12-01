import React, { useState, useRef, useEffect } from 'react';
import { Download, Upload, CheckCircle, AlertTriangle, ChevronDown, ChevronUp, PackageOpen, FileText, RefreshCw } from 'lucide-react';
import { API_BASE_URL } from '../config/api';
import { getAuthHeader } from '../utils/tokenManager';
import {
  useGetReadableExportStatusQuery,
  useRebuildReadableExportMutation,
} from '../store/api/knowledgeExportApi';

const C = {
  bg: '#0f1117', bg2: '#13161f', bg3: '#1a1d27', bg4: '#1e2235',
  border: '#1e2235', border2: '#2d3148',
  text: '#e2e8f0', text2: '#94a3b8', text3: '#64748b',
  accent: '#7c3aed', accent2: '#a78bfa', accentBg: '#1e1040',
  green: '#4ade80', greenBg: '#052e16',
  yellow: '#fbbf24', yellowBg: '#2d2008',
  red: '#f87171', redBg: '#2d0a0a',
};

const s = {
  page: { background: C.bg, minHeight: '100%', padding: '32px', fontFamily: 'inherit', color: C.text },
  header: { marginBottom: '32px' },
  title: { fontSize: '20px', fontWeight: 700, color: C.text, margin: 0, display: 'flex', alignItems: 'center', gap: '10px' },
  subtitle: { fontSize: '13px', color: C.text2, margin: '6px 0 0' },
  grid: { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '24px', maxWidth: '1100px' },
  panel: { background: C.bg2, border: `1px solid ${C.border2}`, borderRadius: '12px', padding: '24px' },
  panelTitle: { fontSize: '15px', fontWeight: 600, color: C.text, margin: '0 0 4px', display: 'flex', alignItems: 'center', gap: '8px' },
  panelDesc: { fontSize: '12px', color: C.text2, margin: '0 0 20px', lineHeight: 1.5 },
  label: { display: 'block', fontSize: '12px', fontWeight: 500, color: C.text2, marginBottom: '6px' },
  input: {
    width: '100%', boxSizing: 'border-box', background: C.bg3, border: `1px solid ${C.border2}`,
    borderRadius: '6px', color: C.text, fontSize: '13px', padding: '8px 12px', outline: 'none',
  },
  select: {
    width: '100%', boxSizing: 'border-box', background: C.bg3, border: `1px solid ${C.border2}`,
    borderRadius: '6px', color: C.text, fontSize: '13px', padding: '6px 10px', outline: 'none',
    cursor: 'pointer',
  },
  btn: (variant = 'primary') => ({
    display: 'inline-flex', alignItems: 'center', gap: '7px', padding: '8px 16px',
    borderRadius: '7px', fontSize: '13px', fontWeight: 600, cursor: 'pointer', border: 'none',
    background: variant === 'primary' ? C.accent : C.bg4,
    color: variant === 'primary' ? '#fff' : C.text2,
  }),
  divider: { border: 'none', borderTop: `1px solid ${C.border}`, margin: '20px 0' },
  stepLabel: { fontSize: '11px', fontWeight: 700, color: C.accent2, textTransform: 'uppercase', letterSpacing: '0.06em', marginBottom: '10px' },
  manifestBox: { background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: '8px', padding: '16px', marginBottom: '16px' },
  manifestRow: { display: 'flex', justifyContent: 'space-between', fontSize: '12px', padding: '3px 0' },
  tableHeader: { fontSize: '11px', fontWeight: 600, color: C.text3, textTransform: 'uppercase', letterSpacing: '0.05em', padding: '0 0 8px' },
  resultBox: (status) => ({
    background: status === 'ok' ? C.greenBg : C.yellowBg,
    border: `1px solid ${status === 'ok' ? C.green : C.yellow}`,
    borderRadius: '8px', padding: '16px', marginTop: '16px',
  }),
  errBox: { background: C.redBg, border: `1px solid ${C.red}`, borderRadius: '6px', padding: '12px', marginTop: '12px', fontSize: '12px', color: C.red },
  countSection: { marginTop: '10px' },
  countLabel: { fontSize: '11px', fontWeight: 700, color: C.text3, textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: '4px' },
  countItems: { fontSize: '12px', color: C.text, display: 'flex', flexWrap: 'wrap', gap: '8px' },
  countChip: { background: C.bg4, borderRadius: '4px', padding: '2px 8px', color: C.text2 },
  connCheckbox: {
    display: 'flex', alignItems: 'center', gap: '10px', padding: '8px 10px',
    borderRadius: '6px', cursor: 'pointer', fontSize: '13px',
    border: `1px solid ${C.border2}`, background: C.bg3, marginBottom: '6px',
  },
  readablePanel: {
    background: C.bg2, border: `1px solid ${C.border2}`, borderRadius: '12px',
    padding: '24px', marginTop: '24px', maxWidth: '1100px',
  },
  readableHeaderRow: {
    display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start',
    gap: '16px', marginBottom: '16px', flexWrap: 'wrap',
  },
  countsRow: {
    display: 'flex', gap: '8px', flexWrap: 'wrap', marginBottom: '16px',
  },
  countBox: {
    background: C.bg3, border: `1px solid ${C.border2}`, borderRadius: '8px',
    padding: '8px 14px', fontSize: '12px', color: C.text2,
    display: 'flex', alignItems: 'center', gap: '8px',
  },
  countNum: { color: C.text, fontWeight: 700, fontSize: '15px' },
  actionsRow: { display: 'flex', gap: '8px', flexWrap: 'wrap' },
  docTable: {
    width: '100%', borderCollapse: 'collapse', fontSize: '12px',
    marginTop: '4px',
  },
  docTableHead: {
    fontSize: '11px', fontWeight: 600, color: C.text3, textTransform: 'uppercase',
    letterSpacing: '0.05em', textAlign: 'left', padding: '8px 10px',
    borderBottom: `1px solid ${C.border2}`,
  },
  docTableCell: {
    padding: '10px', borderBottom: `1px solid ${C.border}`, color: C.text2,
    verticalAlign: 'top',
  },
  statusChip: (variant) => {
    const palette = {
      ready:       { bg: C.greenBg,  border: C.green,  fg: C.green },
      pending:     { bg: C.yellowBg, border: C.yellow, fg: C.yellow },
      failed:      { bg: C.redBg,    border: C.red,    fg: C.red },
      unsupported: { bg: C.bg4,      border: C.border2, fg: C.text3 },
      none:        { bg: C.bg4,      border: C.border2, fg: C.text3 },
    }[variant] || { bg: C.bg4, border: C.border2, fg: C.text3 };
    return {
      display: 'inline-block', padding: '2px 8px', borderRadius: '999px',
      background: palette.bg, border: `1px solid ${palette.border}`, color: palette.fg,
      fontSize: '11px', fontWeight: 600, textTransform: 'lowercase',
    };
  },
  toast: {
    background: C.greenBg, border: `1px solid ${C.green}`, color: C.green,
    borderRadius: '6px', padding: '8px 12px', fontSize: '12px', marginBottom: '12px',
  },
  emptyState: {
    background: C.bg3, border: `1px dashed ${C.border2}`, borderRadius: '8px',
    padding: '24px', textAlign: 'center', fontSize: '13px', color: C.text3,
  },
};

async function readManifestFromZip(file) {
  const buffer = await file.arrayBuffer();
  const view = new DataView(buffer);
  const bytes = new Uint8Array(buffer);

  let eocdOffset = -1;
  for (let i = bytes.length - 22; i >= Math.max(0, bytes.length - 65558); i--) {
    if (view.getUint32(i, true) === 0x06054b50) { eocdOffset = i; break; }
  }
  if (eocdOffset === -1) throw new Error('Not a valid ZIP file');

  const cdOffset = view.getUint32(eocdOffset + 16, true);
  const cdEntries = view.getUint16(eocdOffset + 8, true);

  let offset = cdOffset;
  for (let i = 0; i < cdEntries; i++) {
    if (view.getUint32(offset, true) !== 0x02014b50) break;
    const compression = view.getUint16(offset + 10, true);
    const compressedSize = view.getUint32(offset + 20, true);
    const filenameLen = view.getUint16(offset + 28, true);
    const extraLen = view.getUint16(offset + 30, true);
    const commentLen = view.getUint16(offset + 32, true);
    const localHeaderOffset = view.getUint32(offset + 42, true);
    const filename = new TextDecoder().decode(bytes.slice(offset + 46, offset + 46 + filenameLen));

    if (filename === 'manifest.json') {
      const lhFilenameLen = view.getUint16(localHeaderOffset + 26, true);
      const lhExtraLen = view.getUint16(localHeaderOffset + 28, true);
      const dataStart = localHeaderOffset + 30 + lhFilenameLen + lhExtraLen;
      const compressed = bytes.slice(dataStart, dataStart + compressedSize);

      if (compression === 0) {
        return JSON.parse(new TextDecoder().decode(compressed));
      }
      if (compression === 8) {
        const ds = new DecompressionStream('deflate-raw');
        const writer = ds.writable.getWriter();
        writer.write(compressed);
        writer.close();
        const chunks = [];
        const reader = ds.readable.getReader();
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          chunks.push(value);
        }
        let total = 0;
        for (const c of chunks) total += c.length;
        const out = new Uint8Array(total);
        let pos = 0;
        for (const c of chunks) { out.set(c, pos); pos += c.length; }
        return JSON.parse(new TextDecoder().decode(out));
      }
      throw new Error('Unsupported ZIP compression method');
    }
    offset += 46 + filenameLen + extraLen + commentLen;
  }
  throw new Error('manifest.json not found in ZIP');
}

function fmtUTC(ts) {
  if (!ts) return '—';
  try { return new Date(ts).toISOString().replace('T', ' ').slice(0, 19) + ' UTC'; } catch { return ts; }
}

function CountsTable({ counts }) {
  if (!counts) return null;
  return (
    <div style={s.countSection}>
      {Object.entries(counts).map(([section, entries]) => (
        <div key={section} style={{ marginBottom: '10px' }}>
          <div style={s.countLabel}>{section}</div>
          <div style={s.countItems}>
            {Object.entries(entries).map(([k, v]) => (
              <span key={k} style={s.countChip}>{k}: <strong style={{ color: C.text }}>{v}</strong></span>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

export default function KnowledgeMigrationPage() {
  // ── Shared: available connections ─────────────────────────────────────────
  const [connections, setConnections] = useState([]);
  const [connectionsLoading, setConnectionsLoading] = useState(true);

  useEffect(() => {
    (async () => {
      try {
        const res = await fetch(`${API_BASE_URL}/connections`, {
          credentials: 'include',
          headers: { ...getAuthHeader() },
        });
        if (res.ok) {
          const data = await res.json();
          setConnections(data);
        }
      } catch {}
      finally { setConnectionsLoading(false); }
    })();
  }, []);

  // ── Export state ──────────────────────────────────────────────────────────
  const [exportSelected, setExportSelected] = useState(new Set()); // Set of connection ids (numbers)
  const [exportLoading, setExportLoading] = useState(false);
  const [exportError, setExportError] = useState('');

  const toggleExportConnection = (id) => {
    setExportSelected(prev => {
      const next = new Set(prev);
      next.has(id) ? next.delete(id) : next.add(id);
      return next;
    });
  };

  const toggleSelectAll = () => {
    if (exportSelected.size === connections.length) {
      setExportSelected(new Set());
    } else {
      setExportSelected(new Set(connections.map(c => c.id)));
    }
  };

  // ── Import state ──────────────────────────────────────────────────────────
  const [file, setFile] = useState(null);
  const [manifest, setManifest] = useState(null);
  const [manifestError, setManifestError] = useState('');
  const [manifestLoading, setManifestLoading] = useState(false);
  const [connectionMap, setConnectionMap] = useState({}); // { srcId: targetId (number | '') }
  const [importLoading, setImportLoading] = useState(false);
  const [importResult, setImportResult] = useState(null);
  const [importError, setImportError] = useState('');
  const [errorsOpen, setErrorsOpen] = useState(false);

  const fileInputRef = useRef(null);

  // ── Export ────────────────────────────────────────────────────────────────
  const handleExport = async () => {
    setExportLoading(true);
    setExportError('');
    try {
      const ids = [...exportSelected];

      const res = await fetch(`${API_BASE_URL}/admin/knowledge/export`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', ...getAuthHeader() },
        body: JSON.stringify({ connection_ids: ids }),
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try { const j = await res.json(); detail = j.detail || j.message || detail; } catch {}
        throw new Error(detail);
      }
      const blob = await res.blob();
      const cd = res.headers.get('content-disposition');
      const match = cd?.match(/filename[^;=\n]*=((['"]).*?\2|[^;\n]*)/);
      const filename = match ? match[1].replace(/['"]/g, '') : 'knowledge_export.zip';
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (err) {
      setExportError(err.message || 'Export failed');
    } finally {
      setExportLoading(false);
    }
  };

  // ── File selection & manifest parse ───────────────────────────────────────
  const handleFileChange = async (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    setFile(f);
    setManifest(null);
    setManifestError('');
    setImportResult(null);
    setImportError('');
    setConnectionMap({});
    setManifestLoading(true);
    try {
      const mf = await readManifestFromZip(f);
      setManifest(mf);
      // Default all source IDs to unset
      const ids = mf.connection_ids ?? [];
      const initial = {};
      for (const id of ids) initial[String(id)] = '';
      setConnectionMap(initial);
    } catch (err) {
      setManifestError(err.message || 'Could not read manifest.json from ZIP');
    } finally {
      setManifestLoading(false);
    }
  };

  // ── Import ────────────────────────────────────────────────────────────────
  const handleImport = async () => {
    if (!file) return;
    setImportLoading(true);
    setImportError('');
    setImportResult(null);
    try {
      const mapObj = {};
      for (const [src, tgt] of Object.entries(connectionMap)) {
        if (tgt === '' || tgt === null || tgt === undefined) {
          throw new Error(`Please select a target connection for source ID ${src}`);
        }
        const t = parseInt(tgt, 10);
        if (isNaN(t)) throw new Error(`Invalid target connection for source ${src}`);
        mapObj[src] = t;
      }
      const formData = new FormData();
      formData.append('file', file);
      formData.append('connection_id_map', JSON.stringify(mapObj));

      const res = await fetch(`${API_BASE_URL}/admin/knowledge/import`, {
        method: 'POST',
        credentials: 'include',
        headers: { ...getAuthHeader() },
        body: formData,
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try { const j = await res.json(); detail = j.detail || j.message || detail; } catch {}
        throw new Error(detail);
      }
      const data = await res.json();
      setImportResult(data);
    } catch (err) {
      setImportError(err.message || 'Import failed');
    } finally {
      setImportLoading(false);
    }
  };

  const connectionIds = manifest?.connection_ids ?? [];
  const hasErrors = importResult && Object.keys(importResult.errors ?? {}).length > 0;
  const allSelected = connections.length > 0 && exportSelected.size === connections.length;

  // ── Readable summary state ────────────────────────────────────────────────
  const [readablePollingInterval, setReadablePollingInterval] = useState(0);
  const {
    data: readableStatus,
    isLoading: readableStatusLoading,
    isFetching: readableStatusFetching,
  } = useGetReadableExportStatusQuery(undefined, { pollingInterval: readablePollingInterval });

  useEffect(() => {
    const pending = readableStatus?.pending_count ?? 0;
    setReadablePollingInterval(pending > 0 ? 5000 : 0);
  }, [readableStatus?.pending_count]);

  const [rebuildReadable, { isLoading: rebuildLoading }] = useRebuildReadableExportMutation();
  const [readableToast, setReadableToast] = useState('');
  const [readableError, setReadableError] = useState('');
  const [readableDownloading, setReadableDownloading] = useState(false);

  const handleReadableDownload = async () => {
    setReadableDownloading(true);
    setReadableError('');
    try {
      const res = await fetch(`${API_BASE_URL}/admin/knowledge/export-readable`, {
        method: 'POST',
        credentials: 'include',
        headers: { ...getAuthHeader() },
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try { const j = await res.json(); detail = j.detail || j.message || detail; } catch {}
        throw new Error(detail);
      }
      const blob = await res.blob();
      const cd = res.headers.get('content-disposition');
      const match = cd?.match(/filename[^;=\n]*=((['"]).*?\2|[^;\n]*)/);
      const filename = match
        ? match[1].replace(/['"]/g, '')
        : `knowledge_summary_${readableStatus?.company_code ?? 'export'}.md`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (err) {
      setReadableError(err.message || 'Download failed');
    } finally {
      setReadableDownloading(false);
    }
  };

  const handleReadableRebuild = async () => {
    setReadableError('');
    try {
      const result = await rebuildReadable().unwrap();
      const n = result?.summaries_enqueued ?? 0;
      setReadableToast(
        n === 0
          ? 'Aggregate rebuilt — all summaries were already up to date.'
          : `Queued ${n} document${n === 1 ? '' : 's'} for summarization. Refresh shortly to download the updated summary.`
      );
      window.setTimeout(() => setReadableToast(''), 6000);
    } catch (err) {
      setReadableError(err?.data?.detail || err?.error || 'Rebuild failed');
    }
  };

  return (
    <div style={s.page}>
      <div style={s.header}>
        <h1 style={s.title}><PackageOpen size={20} /> Environment Migration</h1>
        <p style={s.subtitle}>Move all AI learning — KB schema, feedback rules, training examples, personas, and vectors — between environments.</p>
      </div>

      <div style={s.grid}>
        {/* ── Export Panel ── */}
        <div style={s.panel}>
          <p style={s.panelTitle}><Download size={15} /> Export Knowledge</p>
          <p style={s.panelDesc}>
            Downloads your company's full AI learning as a portable ZIP. Leave all connections unselected to export all.
          </p>

          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
            <label style={{ ...s.label, margin: 0 }}>
              Connections to export
            </label>
            {connections.length > 0 && (
              <button
                style={{ ...s.btn('secondary'), padding: '3px 10px', fontSize: '11px' }}
                onClick={toggleSelectAll}
              >
                {allSelected ? 'Deselect all' : 'Select all'}
              </button>
            )}
          </div>

          {connectionsLoading ? (
            <div style={{ fontSize: '12px', color: C.text3, padding: '10px 0' }}>Loading connections…</div>
          ) : connections.length === 0 ? (
            <div style={{ fontSize: '12px', color: C.text3, padding: '10px 0' }}>No connections found.</div>
          ) : (
            <div style={{ maxHeight: '220px', overflowY: 'auto', marginBottom: '16px' }}>
              {connections.map(conn => {
                const checked = exportSelected.has(conn.id);
                return (
                  <div
                    key={conn.id}
                    style={{
                      ...s.connCheckbox,
                      borderColor: checked ? C.accent : C.border2,
                      background: checked ? C.accentBg : C.bg3,
                    }}
                    onClick={() => toggleExportConnection(conn.id)}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => {}}
                      style={{ accentColor: C.accent, cursor: 'pointer' }}
                    />
                    <span style={{ color: C.text, flex: 1 }}>{conn.connectionName}</span>
                    <span style={{ color: C.text3, fontSize: '11px' }}>#{conn.id}</span>
                  </div>
                );
              })}
            </div>
          )}

          <button style={s.btn('primary')} onClick={handleExport} disabled={exportLoading || connectionsLoading || exportSelected.size === 0}>
            <Download size={14} />
            {exportLoading ? 'Exporting…' : exportSelected.size > 0 ? `Export ${exportSelected.size} connection${exportSelected.size > 1 ? 's' : ''}` : 'Export'}
          </button>

          {exportError && <div style={{ ...s.errBox, marginTop: '12px' }}>{exportError}</div>}
        </div>

        {/* ── Import Panel ── */}
        <div style={s.panel}>
          <p style={s.panelTitle}><Upload size={15} /> Import Knowledge</p>
          <p style={s.panelDesc}>
            Upload a ZIP exported from another environment. Map source connections to your connections, then confirm to import.
          </p>

          {/* Step 1 — Upload */}
          <div style={s.stepLabel}>Step 1 — Upload ZIP</div>
          <div
            style={{
              border: `2px dashed ${C.border2}`, borderRadius: '8px', padding: '20px',
              textAlign: 'center', cursor: 'pointer', marginBottom: '16px',
              background: file ? C.accentBg : C.bg3,
            }}
            onClick={() => fileInputRef.current?.click()}
          >
            <input
              ref={fileInputRef}
              type="file"
              accept=".zip"
              style={{ display: 'none' }}
              onChange={handleFileChange}
            />
            {file ? (
              <div>
                <div style={{ fontSize: '13px', color: C.accent2, fontWeight: 600 }}>{file.name}</div>
                <div style={{ fontSize: '11px', color: C.text3, marginTop: '3px' }}>
                  {(file.size / 1024 / 1024).toFixed(1)} MB — click to replace
                </div>
              </div>
            ) : (
              <div style={{ color: C.text3, fontSize: '13px' }}>Click to select a .zip file</div>
            )}
          </div>

          {manifestLoading && (
            <div style={{ fontSize: '12px', color: C.text3, marginBottom: '12px' }}>Reading manifest…</div>
          )}

          {manifestError && (
            <div style={{ ...s.errBox, marginBottom: '12px' }}>{manifestError}</div>
          )}

          {/* Manifest preview */}
          {manifest && (
            <div style={s.manifestBox}>
              <div style={{ ...s.manifestRow, marginBottom: '8px', borderBottom: `1px solid ${C.border}`, paddingBottom: '8px' }}>
                <span style={{ color: C.text3 }}>Source company</span>
                <span style={{ color: C.text, fontWeight: 600 }}>{manifest.source_company ?? '—'}</span>
              </div>
              <div style={s.manifestRow}>
                <span style={{ color: C.text3 }}>Exported at</span>
                <span style={{ color: C.text2 }}>{fmtUTC(manifest.exported_at)}</span>
              </div>
              {manifest.counts && (
                <>
                  <hr style={{ ...s.divider, margin: '10px 0' }} />
                  <CountsTable counts={manifest.counts} />
                </>
              )}
              {connectionIds.length > 0 && (
                <div style={{ marginTop: '10px', fontSize: '12px', color: C.text2 }}>
                  Connections in export:{' '}
                  {(manifest.connections ?? connectionIds.map(id => ({ id, name: null }))).map((c, i, arr) => (
                    <span key={c.id}>
                      <span style={{ color: C.accent2, fontWeight: 600 }}>{c.name ?? `ID ${c.id}`}</span>
                      {i < arr.length - 1 ? ', ' : ''}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Step 2 — Map connection IDs */}
          {connectionIds.length > 0 && (
            <>
              <div style={s.stepLabel}>Step 2 — Map Connections</div>
              <div style={{ marginBottom: '16px' }}>
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 24px 1fr', gap: '6px', alignItems: 'center', marginBottom: '6px' }}>
                  <div style={s.tableHeader}>Source (exported)</div>
                  <div />
                  <div style={s.tableHeader}>Target (this env)</div>
                </div>
                {connectionIds.map(srcId => {
                  const srcConn = (manifest.connections ?? []).find(c => c.id === srcId);
                  return (
                  <div key={srcId} style={{ display: 'grid', gridTemplateColumns: '1fr 24px 1fr', gap: '6px', alignItems: 'center', marginBottom: '8px' }}>
                    <div style={{ background: C.bg4, borderRadius: '5px', padding: '6px 10px', fontSize: '13px', color: C.text2, textAlign: 'center' }}>
                      {srcConn?.name ?? `ID ${srcId}`}
                      {srcConn && <div style={{ fontSize: '10px', color: C.text3, marginTop: '1px' }}>#{srcId}</div>}
                    </div>
                    <div style={{ textAlign: 'center', color: C.text3, fontSize: '14px' }}>→</div>
                    <select
                      style={s.select}
                      value={connectionMap[String(srcId)] ?? ''}
                      onChange={e => setConnectionMap(prev => ({ ...prev, [String(srcId)]: e.target.value }))}
                    >
                      <option value="">— select connection —</option>
                      {connectionsLoading ? (
                        <option disabled>Loading…</option>
                      ) : (
                        connections.map(conn => (
                          <option key={conn.id} value={String(conn.id)}>
                            {conn.connectionName} (#{conn.id})
                          </option>
                        ))
                      )}
                    </select>
                  </div>
                  );
                })}
              </div>
            </>
          )}

          {/* Import button */}
          {file && !manifestLoading && (
            <button style={s.btn('primary')} onClick={handleImport} disabled={importLoading}>
              <Upload size={14} />
              {importLoading ? 'Importing…' : 'Import'}
            </button>
          )}

          {importError && <div style={{ ...s.errBox, marginTop: '12px' }}>{importError}</div>}

          {/* Import result */}
          {importResult && (
            <div style={s.resultBox(importResult.status)}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '8px' }}>
                {importResult.status === 'ok'
                  ? <CheckCircle size={16} color={C.green} />
                  : <AlertTriangle size={16} color={C.yellow} />
                }
                <span style={{ fontSize: '14px', fontWeight: 700, color: importResult.status === 'ok' ? C.green : C.yellow }}>
                  {importResult.status === 'ok' ? 'Import complete' : 'Import completed with errors'}
                </span>
              </div>
              {importResult.target_company && (
                <div style={{ fontSize: '12px', color: C.text2, marginBottom: '8px' }}>
                  {importResult.source_company} → {importResult.target_company}
                </div>
              )}
              <CountsTable counts={importResult.counts} />

              {hasErrors && (
                <div style={{ marginTop: '12px' }}>
                  <button
                    style={{ ...s.btn('secondary'), padding: '4px 10px', fontSize: '12px' }}
                    onClick={() => setErrorsOpen(o => !o)}
                  >
                    {errorsOpen ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
                    {errorsOpen ? 'Hide errors' : 'Show errors'}
                  </button>
                  {errorsOpen && (
                    <div style={{ marginTop: '8px', background: C.redBg, borderRadius: '6px', padding: '10px', fontSize: '11px', color: C.red, whiteSpace: 'pre-wrap', fontFamily: 'monospace' }}>
                      {JSON.stringify(importResult.errors, null, 2)}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {/* ── Readable Summary Panel ── */}
      <div style={s.readablePanel}>
        <div style={s.readableHeaderRow}>
          <div>
            <p style={s.panelTitle}><FileText size={15} /> Readable Knowledge Summary</p>
            <p style={{ ...s.panelDesc, marginBottom: 0 }}>
              Download a plain-English markdown summary of every document your team has uploaded. Built for managers and new team members — describes what each document says, not how the system stores it.
            </p>
          </div>
          <div style={s.actionsRow}>
            <button
              style={s.btn('secondary')}
              onClick={handleReadableRebuild}
              disabled={rebuildLoading}
              title="Backfill missing summaries and regenerate the aggregate"
            >
              <RefreshCw size={13} />
              {rebuildLoading ? 'Rebuilding…' : 'Rebuild'}
            </button>
            <button
              style={s.btn('primary')}
              onClick={handleReadableDownload}
              disabled={readableDownloading || (readableStatus?.total_count ?? 0) === 0}
            >
              <Download size={14} />
              {readableDownloading ? 'Downloading…' : 'Download .md'}
            </button>
          </div>
        </div>

        {readableToast && <div style={s.toast}>{readableToast}</div>}
        {readableError && <div style={s.errBox}>{readableError}</div>}

        {readableStatusLoading ? (
          <div style={{ fontSize: '12px', color: C.text3, padding: '10px 0' }}>Loading status…</div>
        ) : (readableStatus?.total_count ?? 0) === 0 ? (
          <div style={s.emptyState}>
            Upload knowledge documents in the admin panel to generate a summary.
          </div>
        ) : (
          <>
            <div style={s.countsRow}>
              <div style={s.countBox}>
                <span>Total</span>
                <span style={s.countNum}>{readableStatus.total_count}</span>
              </div>
              <div style={s.countBox}>
                <span style={{ color: C.green }}>Ready</span>
                <span style={{ ...s.countNum, color: C.green }}>{readableStatus.ready_count}</span>
              </div>
              <div style={s.countBox}>
                <span style={{ color: C.yellow }}>Pending</span>
                <span style={{ ...s.countNum, color: C.yellow }}>{readableStatus.pending_count}</span>
              </div>
              {readablePollingInterval > 0 && (
                <div style={{ ...s.countBox, color: C.text3, fontSize: '11px' }}>
                  Auto-refreshing every 5s…
                </div>
              )}
              {readableStatusFetching && readablePollingInterval === 0 && (
                <div style={{ ...s.countBox, color: C.text3, fontSize: '11px' }}>Refreshing…</div>
              )}
            </div>

            <div style={{ overflowX: 'auto' }}>
              <table style={s.docTable}>
                <thead>
                  <tr>
                    <th style={s.docTableHead}>File</th>
                    <th style={s.docTableHead}>Status</th>
                    <th style={s.docTableHead}>Last update</th>
                    <th style={s.docTableHead}>Notes</th>
                  </tr>
                </thead>
                <tbody>
                  {(readableStatus.documents ?? []).map((doc) => (
                    <tr key={doc.id}>
                      <td style={{ ...s.docTableCell, color: C.text }}>{doc.file_name}</td>
                      <td style={s.docTableCell}>
                        <span style={s.statusChip(doc.summary_status)}>{doc.summary_status}</span>
                      </td>
                      <td style={s.docTableCell}>{fmtUTC(doc.summary_updated_at)}</td>
                      <td style={{ ...s.docTableCell, maxWidth: '320px' }}>
                        {doc.summary_error ? (
                          <span style={{ color: C.red, fontSize: '11px' }} title={doc.summary_error}>
                            {doc.summary_error.length > 80
                              ? doc.summary_error.slice(0, 80) + '…'
                              : doc.summary_error}
                          </span>
                        ) : (
                          <span style={{ color: C.text3 }}>—</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div style={{ marginTop: '12px', fontSize: '11px', color: C.text3 }}>
              The download is served from a precomputed summary — no extraction or model call happens at request time. Use Rebuild after uploading new documents if you want to refresh the aggregate before the next download.
            </div>
          </>
        )}
      </div>
    </div>
  );
}
