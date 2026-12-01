import React, { useMemo, useState, useCallback, useRef, useEffect } from 'react';
import { useLocation } from 'react-router-dom';
import {
  Terminal, BookOpen,
  PanelRightClose, PanelRightOpen,
  Upload, X, Plus, Loader2, FileText, Lock, Trash2, CheckCircle, XCircle, RotateCcw, Download,
} from 'lucide-react';
import AdminQueryPlayground, { QueryInsightsPanel } from './AdminQueryPlayground';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { getApiUrl, API_BASE_URL } from '../config/api';
import { getAuthHeader } from '../utils/tokenManager';
import { showToast } from '../utils/toastUtils';
import { useAuth } from '../contexts/AuthContext';
import { TRAINING_FOCUS_CONNECTION_KEY } from '../utils/kbPipelineApi';
import '../styles/darkThemePurple.css';

// ─── Org Context Files (persona config files managed from Context KB tab) ────

const fmtBytes = (bytes) => {
  if (!bytes) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
};

const OrgContextFiles = ({ connectionId, companyId }) => {
  const [files, setFiles] = useState([]);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [deletingId, setDeletingId] = useState(null);
  const inputRef = useRef(null);

  const refreshDependents = useCallback(() => {
    if (!connectionId) return;
    const qs = new URLSearchParams({ company_code: String(companyId), connection_id: String(connectionId) });
    Promise.all([
      authenticatedFetchJson(getApiUrl(`connections/${connectionId}/table-context`)).catch(() => {}),
      authenticatedFetchJson(getApiUrl(`kb/graph?${qs}`)).catch(() => {}),
    ]);
  }, [connectionId, companyId]);

  useEffect(() => {
    fetch(`${API_BASE_URL}/admin/organization-profile`, {
      credentials: 'include',
      headers: { ...getAuthHeader() },
    })
      .then(r => r.json())
      .then(p => setFiles(Array.isArray(p?.config_files) ? p.config_files : []))
      .catch(() => {})
      .finally(() => setLoading(false));
  }, []);

  const handleUpload = async (e) => {
    const selected = Array.from(e.target.files || []);
    if (!selected.length) return;
    setUploading(true);

    const uploadedNames = new Set(selected.map(f => f.name));
    const tempFiles = selected.map((f, i) => ({
      id: `temp-${Date.now()}-${i}`,
      file_name: f.name,
      file_size: f.size,
      context_status: 'processing',
      _temp: true,
    }));
    setFiles(prev => [...prev, ...tempFiles]);

    try {
      const body = new FormData();
      selected.forEach(f => body.append('config_files', f));
      const response = await fetch(`${API_BASE_URL}/admin/organization-profile`, {
        method: 'PUT', credentials: 'include',
        headers: { ...getAuthHeader() }, body,
      });
      if (!response.ok) throw new Error(`Upload failed: ${response.status}`);
      const updated = await response.json();
      const serverFiles = Array.isArray(updated?.config_files) ? updated.config_files : [];
      setFiles(serverFiles.map(f =>
        uploadedNames.has(f.file_name) && f.context_status !== 'failed'
          ? { ...f, context_status: 'ready' }
          : f
      ));
      showToast('GENERIC_SUCCESS', 'Files uploaded successfully');
      refreshDependents();
    } catch (err) {
      setFiles(prev =>
        prev.map(f => f._temp ? { ...f, context_status: 'failed' } : f)
      );
      showToast('GENERIC_ERROR', err.message || 'Upload failed');
    } finally {
      setUploading(false);
      e.target.value = '';
    }
  };

  const handleDelete = async (fileId) => {
    if (!fileId || deletingId) return;
    setDeletingId(fileId);
    try {
      const body = new FormData();
      body.append('remove_config_file_ids', fileId);
      const response = await fetch(`${API_BASE_URL}/admin/organization-profile`, {
        method: 'PUT', credentials: 'include',
        headers: { ...getAuthHeader() }, body,
      });
      if (!response.ok) throw new Error(`Delete failed: ${response.status}`);
      const updated = await response.json();
      setFiles(Array.isArray(updated?.config_files) ? updated.config_files : []);
      refreshDependents();
    } catch (err) {
      showToast('GENERIC_ERROR', err.message || 'Delete failed');
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Context Files</p>
        <label className={`flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-lg cursor-pointer transition-colors ${uploading ? 'bg-gray-100 text-gray-400' : 'bg-[#8E51FF] text-white hover:bg-[#7c3aed]'}`}>
          {uploading ? <Loader2 className="w-3 h-3 animate-spin" /> : <Upload className="w-3 h-3" />}
          {uploading ? 'Uploading…' : 'Upload Files'}
          <input ref={inputRef} type="file" multiple accept=".pdf,.docx,.doc,.txt,.csv,.json,.yaml,.yml,.xlsx,.txt" onChange={handleUpload} className="hidden" disabled={uploading} />
        </label>
      </div>
      <p className="text-xs text-gray-400">Upload files to provide the AI with general business context. Supports PDF, DOCX, TXT, CSV.</p>

      {loading ? (
        <div className="flex items-center gap-2 py-3">
          <Loader2 className="w-3.5 h-3.5 animate-spin text-gray-400" />
          <p className="text-xs text-gray-400">Loading files…</p>
        </div>
      ) : files.length === 0 ? (
        <p className="text-xs text-gray-400 py-2">No context files uploaded yet.</p>
      ) : (
        <div className="space-y-1.5">
          {files.map(f => {
            const isReady = f.context_status === 'ready';
            const isFailed = f.context_status === 'failed';
            const isPending = !isReady && !isFailed;
            return (
              <div key={f.id} className="grid items-center gap-2 px-3 py-2 bg-white border border-gray-200 rounded-lg" style={{ gridTemplateColumns: '1fr auto auto' }}>
                <div className="flex items-center gap-2 min-w-0">
                  <FileText className="w-3.5 h-3.5 text-[#8E51FF] flex-shrink-0" />
                  <div className="min-w-0">
                    <p className="text-xs font-medium text-gray-800 truncate">{f.file_name}</p>
                    <p className="text-[10px] text-gray-400">{fmtBytes(f.file_size)}</p>
                  </div>
                </div>
                <div className="flex justify-center px-4">
                  {isReady && <span className="flex items-center gap-1 text-xs font-medium text-green-500"><CheckCircle className="w-3.5 h-3.5" /> Processed</span>}
                  {isFailed && <span className="flex items-center gap-1 text-xs font-medium text-red-400"><XCircle className="w-3.5 h-3.5" /> Failed</span>}
                  {isPending && <span className="flex items-center gap-1 text-xs font-medium text-amber-400"><RotateCcw className="w-3.5 h-3.5 animate-spin" /> Processing</span>}
                </div>
                <div className="flex items-center gap-1">
                {f.file_url && !f._temp && (
                  <a
                    href={f.file_url}
                    download={f.file_name}
                    target="_blank"
                    rel="noreferrer"
                    className="p-0.5 text-gray-300 hover:text-[#8E51FF] transition-colors"
                  >
                    <Download className="w-3 h-3" />
                  </a>
                )}
                <button
                  onClick={() => f._temp
                    ? setFiles(prev => prev.filter(x => x.id !== f.id))
                    : handleDelete(f.id)
                  }
                  disabled={!f._temp && !!deletingId}
                  className="p-0.5 text-gray-300 hover:text-red-400 transition-colors disabled:opacity-40"
                >
                  {deletingId === f.id ? <Loader2 className="w-3 h-3 animate-spin" /> : <Trash2 className="w-3 h-3" />}
                </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
      <div className="border-b border-gray-100 pt-1" />
    </div>
  );
};

// ─── KB Panel (Knowledge Base) ────────────────────────────────────────────────

const ACCEPTED_TYPES = '.pdf,.docx,.txt,.md,.csv,.sql,.json,.yaml,.yml,.xlsx';

const fmtSize = (bytes) => {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB'];
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), u.length - 1);
  return `${(bytes / 1024 ** i).toFixed(i === 0 ? 0 : 1)} ${u[i]}`;
};

const KbPanel = ({ title, kbType, value, onChange, savedEntries = [], frozenFiles = [] }) => {
  const [uploading, setUploading] = useState(false);
  const [pendingFiles, setPendingFiles] = useState([]);
  const [newEntry, setNewEntry]   = useState('');
  const inputRef = useRef(null);

  const handleUpload = async (e) => {
    const files = Array.from(e.target.files || []);
    if (!files.length) return;
    setUploading(true);

    const pendingIds = files.map((f, i) => ({
      id: `${Date.now()}-${i}`,
      name: f.name,
      size: f.size,
      status: 'processing',
    }));
    setPendingFiles(prev => [...prev, ...pendingIds]);

    try {
      const form = new FormData();
      form.append('kb_type', kbType);
      files.forEach(f => form.append('files', f));
      const data = await authenticatedFetchJson(
        getApiUrl('admin/query-playground/knowledge-files/extract'),
        { method: 'POST', body: form }
      );
      setPendingFiles(prev => prev.filter(p => !pendingIds.find(pi => pi.id === p.id)));
      onChange({
        entries: [...value.entries, ...(data.entries ?? [])],
        files:   [...value.files,   ...(data.files   ?? [])],
      });
      showToast('GENERIC_SUCCESS', `Extracted ${data.entries?.length ?? 0} entries`);
    } catch (err) {
      setPendingFiles(prev =>
        prev.map(p => pendingIds.find(pi => pi.id === p.id) ? { ...p, status: 'failed' } : p)
      );
      showToast('GENERIC_ERROR', err.message || 'Upload failed');
    } finally {
      setUploading(false);
      e.target.value = '';
    }
  };

  const removeEntry = (idx) =>
    onChange({ ...value, entries: value.entries.filter((_, i) => i !== idx) });

  const removeFile = (idx) =>
    onChange({ ...value, files: value.files.filter((_, i) => i !== idx) });

  const addEntry = () => {
    const text = newEntry.trim();
    if (!text) return;
    onChange({ ...value, entries: [...value.entries, text] });
    setNewEntry('');
  };

  return (
    <div className="flex flex-col flex-1 min-h-0 gap-4 overflow-y-auto">

      {/* Frozen saved entries from approved training examples */}
      {savedEntries.length > 0 && (
        <div className="space-y-2">
          <div className="flex items-center gap-1.5">
            <Lock className="w-3 h-3 text-gray-400" />
            <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">
              Active in System ({savedEntries.length})
            </p>
          </div>
          <div className="space-y-1.5">
            {savedEntries.map((entry, i) => (
              <div key={i} className="flex items-start justify-between gap-2 px-3 py-2 bg-amber-50 border border-amber-200 rounded-lg">
                <p className="text-xs text-gray-700 flex-1 leading-relaxed">{entry.text}</p>
                {entry.source_label && (
                  <span className="text-[10px] text-amber-600 flex-shrink-0 whitespace-nowrap">
                    from: {entry.source_label}
                  </span>
                )}
              </div>
            ))}
          </div>
          <p className="text-[10px] text-gray-400">
            These entries are already active for this connection and cannot be edited here.
          </p>
        </div>
      )}

      {/* ── Frozen config files from org profile ── */}
      {frozenFiles.length > 0 && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5">
            <Lock className="w-3 h-3 text-gray-400" />
            <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Config Files</p>
            <span className="ml-auto text-[10px] text-gray-400 bg-gray-100 px-1.5 py-0.5 rounded">read-only</span>
          </div>
          {frozenFiles.map((f) => (
            <div key={f.document_id}
              className="flex items-center gap-2 px-3 py-2 bg-gray-50 border border-gray-200 rounded-lg opacity-80">
              <FileText className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
              <div className="flex-1 min-w-0">
                <p className="text-xs font-medium text-gray-700 truncate">{f.file_name}</p>
                <p className="text-[10px] text-gray-400 capitalize">{f.status}</p>
              </div>
              <Lock className="w-3 h-3 text-gray-300 flex-shrink-0" />
            </div>
          ))}
          <div className="border-b border-gray-100 pt-1" />
        </div>
      )}

      {/* Upload zone */}
      <label className={`flex flex-col items-center justify-center gap-2 border-2 border-dashed rounded-xl p-6 cursor-pointer transition-colors ${uploading ? 'border-[#8E51FF]/40 bg-[#8E51FF]/5' : 'border-gray-200 bg-gray-50 hover:border-[#8E51FF]/50 hover:bg-[#8E51FF]/5'}`}>
        {uploading
          ? <Loader2 className="w-5 h-5 animate-spin text-[#8E51FF]" />
          : <Upload className="w-5 h-5 text-gray-400" />}
        <p className="text-sm font-medium text-gray-600">
          {uploading ? 'Extracting…' : `Upload files for ${title}`}
        </p>
        <p className="text-xs text-gray-400">PDF, DOCX, TXT, MD, CSV, SQL, JSON, YAML, XLSX</p>
        <input ref={inputRef} type="file" multiple accept={ACCEPTED_TYPES}
          onChange={handleUpload} className="hidden" disabled={uploading} />
      </label>

      {/* File badges */}
      {(value.files.length > 0 || pendingFiles.length > 0) && (
        <div className="space-y-1.5">
          <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Uploaded Files</p>
          {pendingFiles.map((f) => (
            <div key={f.id} className="flex items-center gap-2 px-3 py-2 bg-white border border-gray-200 rounded-lg">
              <FileText className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
              <div className="flex-1 min-w-0">
                <p className="text-xs font-medium text-gray-800 truncate">{f.name}</p>
                {f.status === 'processing' ? (
                  <span className="flex items-center gap-1 text-[10px] text-amber-500">
                    <Loader2 className="w-2.5 h-2.5 animate-spin" /> Processing…
                  </span>
                ) : (
                  <span className="flex items-center gap-1 text-[10px] text-red-500">
                    <XCircle className="w-2.5 h-2.5" /> Failed
                  </span>
                )}
              </div>
              {f.status === 'failed' && (
                <button onClick={() => setPendingFiles(prev => prev.filter(p => p.id !== f.id))}
                  className="p-0.5 text-gray-300 hover:text-red-400 transition-colors">
                  <X className="w-3 h-3" />
                </button>
              )}
            </div>
          ))}
          {value.files.map((f, i) => (
            <div key={i} className="flex items-center gap-2 px-3 py-2 bg-white border border-gray-200 rounded-lg">
              <FileText className="w-3.5 h-3.5 text-[#8E51FF] flex-shrink-0" />
              <div className="flex-1 min-w-0">
                <p className="text-xs font-medium text-gray-800 truncate">{f.file_name}</p>
                <span className="flex items-center gap-1 text-[10px] text-green-600">
                  <CheckCircle className="w-2.5 h-2.5" /> Processed · {f.entry_count} entries · {fmtSize(f.file_size_bytes)}
                </span>
              </div>
              <button onClick={() => removeFile(i)} className="p-0.5 text-gray-300 hover:text-red-400 transition-colors">
                <X className="w-3 h-3" />
              </button>
            </div>
          ))}
        </div>
      )}

      {/* Extracted entries */}
      <div className="space-y-2">
        <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">
          Entries ({value.entries.length})
        </p>

        {/* Add manual entry */}
        <div className="flex gap-2">
          <input
            value={newEntry} onChange={e => setNewEntry(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); addEntry(); } }}
            placeholder={kbType === 'context' ? 'e.g. Revenue means booked sales only…' : 'e.g. orders joins customers via customer_id…'}
            className="flex-1 min-w-0 text-xs border border-gray-200 rounded-lg px-3 py-2 focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
          />
          <button onClick={addEntry} disabled={!newEntry.trim()}
            className="flex items-center gap-1 px-3 py-2 bg-[#8E51FF] text-white rounded-lg text-xs font-medium hover:bg-[#7c3aed] disabled:opacity-40 transition-colors">
            <Plus className="w-3 h-3" /> Add
          </button>
        </div>

        {value.entries.length === 0 ? (
          <p className="text-xs text-gray-400 py-2">No entries yet. Upload a file or add notes above.</p>
        ) : (
          <div className="space-y-1.5 max-h-64 overflow-y-auto">
            {value.entries.map((entry, i) => (
              <div key={i} className="flex items-start gap-2 px-3 py-2 bg-gray-50 border border-gray-100 rounded-lg group">
                <p className="text-xs text-gray-700 flex-1 leading-relaxed">{entry}</p>
                <button onClick={() => removeEntry(i)}
                  className="p-0.5 text-gray-300 hover:text-red-400 transition-colors opacity-0 group-hover:opacity-100 flex-shrink-0 mt-0.5">
                  <X className="w-3 h-3" />
                </button>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
};

// ─── Page ─────────────────────────────────────────────────────────────────────

const TrainingPage = () => {
  const { user } = useAuth();
  const location = useLocation();

  const initialConnectionId = useMemo(() => {
    const fromState = location.state?.connectionId;
    if (fromState != null && fromState !== '') {
      return Number(fromState) || fromState;
    }
    try {
      const stored = sessionStorage.getItem(TRAINING_FOCUS_CONNECTION_KEY);
      if (stored) return Number(stored) || stored;
    } catch { /* ignore */ }
    return null;
  }, [location.state?.connectionId, location.state?.kbBootstrapAt, location.key]);

  const initialRunId = useMemo(() => {
    const fromState = location.state?.runId;
    if (fromState) return String(fromState);
    return null;
  }, [location.state?.runId, location.state?.kbBootstrapAt]);

  useEffect(() => {
    if (location.state?.connectionId == null) return;
    try {
      sessionStorage.setItem(
        TRAINING_FOCUS_CONNECTION_KEY,
        String(location.state.connectionId),
      );
    } catch { /* ignore */ }
  }, [location.state?.connectionId, location.state?.kbBootstrapAt]);

  const sidebarPermissions = useMemo(() => {
    if (Array.isArray(user?.sidebar_permissions)) return user.sidebar_permissions;
    try {
      const raw = localStorage.getItem('sidebar_permissions');
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch { return []; }
  }, [user]);

  const hasAdminPlayground = sidebarPermissions.includes('admin_playground');

  const sections = useMemo(() => [
    { key: 'playground',     label: 'Playground',      icon: Terminal },
    { key: 'context-kb',     label: 'Knowledge Base',  icon: BookOpen },
  ], []);

  const [activeSection, setActiveSection] = useState(hasAdminPlayground ? 'playground' : 'context-kb');
  const [insightsOpen,  setInsightsOpen]  = useState(true);

  // KB state — lifted so playground can read it when sending queries
  const [contextKb,  setContextKb]  = useState({ entries: [], files: [] });
  const [databaseKb, setDatabaseKb] = useState({ entries: [], files: [] });

  // Playground insights lifted from AdminQueryPlayground
  const [insightsData, setInsightsData] = useState({
    previewResult: null, runResult: null, connectionId: null, associatedOutputs: null, question: null, thoughtText: null,
  });
  const [kbPanelData, setKbPanelData] = useState(null);
  const [retrainQuestion, setRetrainQuestion] = useState(null);
  const [approvedBump,    setApprovedBump]    = useState(0);
  const [savedKnowledge,  setSavedKnowledge]  = useState(null);

  useEffect(() => {
    const cid = insightsData.connectionId;
    if (!cid) { setSavedKnowledge(null); return; }
    authenticatedFetchJson(getApiUrl(`admin/query-playground/connections/${cid}/saved-knowledge`))
      .then(setSavedKnowledge)
      .catch(() => setSavedKnowledge(null));
  }, [insightsData.connectionId]);

  const handleInsightsChange = useCallback((previewResult, runResult, connectionId, associatedOutputs, question, thoughtText) => {
    setInsightsData({ previewResult, runResult, connectionId, associatedOutputs, question, thoughtText });
  }, []);

  const handleRetrain = useCallback(() => {
    setRetrainQuestion(insightsData.question ?? insightsData.previewResult?.question ?? null);
    setActiveSection('playground');
  }, [insightsData.previewResult?.question]);

  const handleApproved = useCallback(() => setApprovedBump(k => k + 1), []);

  return (
    <div className="dark-theme-purple h-full">
      <div className="grid items-stretch h-full transition-[grid-template-columns] duration-300"
        style={{ gridTemplateColumns: insightsOpen ? 'minmax(0,1fr) 360px' : 'minmax(0,1fr) 40px' }}>

        {/* ── Main content ── */}
        <div className="p-6 space-y-5 min-w-0 flex flex-col h-full overflow-hidden">
          <div className="flex-shrink-0">
            <h1 className="text-2xl font-semibold text-gray-900">Playground</h1>
            <p className="text-sm text-gray-600 mt-1">Test queries, manage knowledge sources and approve training examples.</p>
          </div>

          {/* Tabs */}
          <div className="border-b border-gray-200 flex gap-2 overflow-x-auto flex-shrink-0">
            {sections.filter(s => s.key !== 'playground' || hasAdminPlayground).map(({ key, label, icon: Icon }) => {
              const active = activeSection === key;
              return (
                <button key={key} onClick={() => setActiveSection(key)}
                  className={`inline-flex items-center gap-2 px-4 py-2 text-sm font-medium whitespace-nowrap border-b-2 transition-colors duration-150 active:scale-95 ${
                    active ? 'border-[#8E51FF] text-[#C4A7FF]' : 'border-transparent text-gray-600 hover:text-gray-800 hover:border-gray-300'
                  }`}>
                  <Icon className="w-4 h-4" />{label}
                </button>
              );
            })}
          </div>

          {/* Section card — all panels stay mounted to preserve state */}
          <div className="bg-white border border-gray-200 rounded-lg p-5 flex flex-col flex-1 min-h-0 overflow-hidden">
            {hasAdminPlayground && (
              <div style={{ display: activeSection === 'playground' ? 'flex' : 'none' }} className="flex-col flex-1 min-h-0 overflow-hidden">
                <AdminQueryPlayground
                  initialConnectionId={initialConnectionId}
                  initialRunId={initialRunId}
                  kbBootstrapAt={location.state?.kbBootstrapAt ?? null}
                  onInsightsChange={handleInsightsChange}
                  retrainQuestion={retrainQuestion}
                  onRetrainConsumed={() => setRetrainQuestion(null)}
                  approvedBump={approvedBump}
                  contextKb={contextKb}
                  databaseKb={databaseKb}
                  onKbPanelData={setKbPanelData}
                />
              </div>
            )}
            <div style={{ display: activeSection === 'context-kb' ? 'flex' : 'none' }} className="flex-col flex-1 min-h-0 overflow-y-auto gap-4">
              <OrgContextFiles connectionId={insightsData.connectionId} companyId={user?.company_id} />
              <KbPanel
                title="Knowledge Base"
                kbType="context"
                value={contextKb}
                onChange={setContextKb}
                savedEntries={savedKnowledge?.context_kb ?? []}
                frozenFiles={[]}
              />
            </div>
          </div>
        </div>

        {/* ── Right: Playground Insights ── */}
        {insightsOpen ? (
          <aside className="border-l border-gray-200 flex flex-col overflow-hidden h-full">
            <div className="px-6 pt-6 pb-3 border-b border-gray-200 flex items-center justify-between flex-shrink-0 bg-white">
              <h3 className="text-base font-semibold text-gray-900">
                Playground Insights
              </h3>
              <button onClick={() => setInsightsOpen(false)} className="p-1 text-gray-400 hover:text-gray-600">
                <PanelRightClose className="w-4 h-4" />
              </button>
            </div>
            <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
              <div className="flex-1 min-h-0 overflow-y-auto">
                  <QueryInsightsPanel
                    previewResult={insightsData.previewResult}
                    runResult={insightsData.runResult}
                    connectionId={insightsData.connectionId}
                    associatedOutputs={insightsData.associatedOutputs}
                    question={insightsData.question}
                    thoughtText={insightsData.thoughtText}
                    contextKb={contextKb}
                    databaseKb={databaseKb}
                    onApproved={handleApproved}
                    onRetrain={handleRetrain}
                    savedKnowledge={savedKnowledge}
                    notedRules={kbPanelData?.notedRules}
                    kbSessionId={kbPanelData?.sessionId}
                    kbResponseSummary={kbPanelData?.responseSummary}
                    onDeleteNotedRule={kbPanelData?.onDeleteRule}
                    onClearNotedRules={kbPanelData?.onClearRules}
                  />
              </div>
            </div>
          </aside>
        ) : (
          <aside className="border-l border-gray-200 flex flex-col items-center py-4">
            <button onClick={() => setInsightsOpen(true)} className="p-1.5 text-gray-400 hover:text-gray-600">
              <PanelRightOpen className="w-4 h-4" />
            </button>
            <div className="mt-4 flex-1 flex items-center">
              <span className="text-xs font-medium text-gray-400 uppercase tracking-widest"
                style={{ writingMode: 'vertical-rl', transform: 'rotate(180deg)' }}>
                Playground Insights
              </span>
            </div>
          </aside>
        )}
      </div>
    </div>
  );
};

export default TrainingPage;
