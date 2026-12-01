import React, { useState, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Link as LinkIcon, ChevronDown, ChevronRight, Upload, X, Loader2,
  CheckCircle2, AlertTriangle, Trash2, Database, FileText, PartyPopper,
} from 'lucide-react';
import {
  useDiscoverUrlsMutation,
  useProcessIngestionMutation,
  useGetIngestionStatusQuery,
  useGetSourcesQuery,
  useDeleteSourceMutation,
  useUpdateOnboardingStatusMutation,
} from '../store/api/onboardingApi';
import { useAuth } from '../contexts/AuthContext';

const STEP_LABELS = {
  queued: 'Queued',
  extracting: 'Extracting content',
  mapping: 'Extracting facts',
  reducing: 'Synthesizing glossary',
  upserting: 'Saving to knowledge base',
  complete: 'Complete',
  failed: 'Failed',
};

const notify = (type, message) => {
  window.dispatchEvent(new CustomEvent('alertNotification', {
    detail: { type, data: { message, timestamp: new Date().toISOString() } },
  }));
};

const Card = ({ children, className = '' }) => (
  <div className={`bg-[#26272B] border border-[#383838] rounded-2xl p-5 ${className}`}>{children}</div>
);

const IngestionForm = ({ onSubmitted }) => {
  const [url, setUrl] = useState('');
  const [discovery, setDiscovery] = useState(null);
  const [selected, setSelected] = useState(new Set());
  const [otherOpen, setOtherOpen] = useState(false);
  const [files, setFiles] = useState([]);

  const [discoverUrls, { isLoading: isDiscovering, error: discoverError }] = useDiscoverUrlsMutation();
  const [processIngestion, { isLoading: isSubmitting }] = useProcessIngestionMutation();

  const handleDiscover = async () => {
    const trimmed = url.trim();
    if (!trimmed) return;
    try {
      const result = await discoverUrls(trimmed).unwrap();
      setDiscovery(result);
      setSelected(new Set(result.recommended_urls || []));
    } catch (err) {
      notify('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to discover URLs.');
    }
  };

  const toggle = (u) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(u)) next.delete(u); else next.add(u);
      return next;
    });
  };

  const handleFileChange = (e) => {
    const picked = Array.from(e.target.files || []);
    setFiles((prev) => [...prev, ...picked]);
    e.target.value = '';
  };

  const removeFile = (idx) => setFiles((prev) => prev.filter((_, i) => i !== idx));

  const handleSubmit = async () => {
    try {
      const result = await processIngestion({
        selectedUrls: Array.from(selected),
        files,
      }).unwrap();
      onSubmitted(result.task_id);
    } catch (err) {
      notify('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to start ingestion.');
    }
  };

  const hasRecommended = (discovery?.recommended_urls || []).length > 0;
  const hasOther = (discovery?.other_urls || []).length > 0;
  const noResults = discovery && !hasRecommended && !hasOther;

  return (
    <Card>
      <h2 className="text-[17px] font-semibold text-white mb-1">Add Sources</h2>
      <p className="text-[13px] text-[#98989A] mb-4">Enter your company homepage, review the pages found, and optionally attach documents.</p>

      <div className="flex gap-3 mb-2">
        <div className="relative flex-1">
          <LinkIcon className="w-4 h-4 text-gray-500 absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            type="url"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && handleDiscover()}
            placeholder="https://www.example.com/"
            className="w-full pl-10 pr-3 py-2.5 bg-[#1C1D21] border border-[#383838] text-white rounded-xl text-sm placeholder:text-gray-600 focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
          />
        </div>
        <button
          type="button"
          onClick={handleDiscover}
          disabled={isDiscovering || !url.trim()}
          className="global-button disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2 px-5"
        >
          {isDiscovering && <Loader2 className="w-4 h-4 animate-spin" />}
          {isDiscovering ? 'Discovering...' : 'Discover'}
        </button>
      </div>
      {discoverError && (
        <p className="text-sm text-red-300 mb-3">{discoverError?.data?.detail || 'Failed to discover URLs.'}</p>
      )}

      {noResults && (
        <p className="text-sm text-gray-500 mt-4">No pages found for this site. You can still upload documents below.</p>
      )}

      {hasRecommended && (
        <div className="mt-5">
          <p className="text-[13px] font-medium text-[#B78AF7] mb-2">Recommended pages</p>
          <div className="space-y-1.5">
            {discovery.recommended_urls.map((u) => (
              <label key={u} className="flex items-center gap-2 text-sm text-gray-200 cursor-pointer">
                <input type="checkbox" checked={selected.has(u)} onChange={() => toggle(u)}
                  className="accent-[#8E51FF] w-4 h-4" />
                <span className="truncate">{u}</span>
              </label>
            ))}
          </div>
        </div>
      )}

      {hasOther && (
        <div className="mt-4">
          <button type="button" onClick={() => setOtherOpen((v) => !v)}
            className="flex items-center gap-1.5 text-[13px] font-medium text-gray-400 mb-2">
            {otherOpen ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
            Other pages ({discovery.other_urls.length})
          </button>
          {otherOpen && (
            <div className="space-y-1.5 pl-1">
              <label className="flex items-center gap-2 text-sm text-gray-300 font-medium cursor-pointer pb-1 border-b border-[#383838] mb-1">
                <input
                  type="checkbox"
                  checked={discovery.other_urls.every((u) => selected.has(u))}
                  onChange={(e) => {
                    setSelected((prev) => {
                      const next = new Set(prev);
                      discovery.other_urls.forEach((u) => (e.target.checked ? next.add(u) : next.delete(u)));
                      return next;
                    });
                  }}
                  className="accent-[#8E51FF] w-4 h-4"
                />
                Select all
              </label>
              {discovery.other_urls.map((u) => (
                <label key={u} className="flex items-center gap-2 text-sm text-gray-400 cursor-pointer">
                  <input type="checkbox" checked={selected.has(u)} onChange={() => toggle(u)}
                    className="accent-[#8E51FF] w-4 h-4" />
                  <span className="truncate">{u}</span>
                </label>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="mt-5">
        <p className="text-[13px] font-medium text-[#B78AF7] mb-2">Upload documents (optional)</p>
        <label className="flex items-center gap-2 justify-center border-2 border-dashed border-[#383838] hover:border-[#8E51FF]/60 rounded-xl p-4 text-sm text-gray-400 cursor-pointer transition-colors">
          <Upload className="w-4 h-4" />
          Click to attach PDF, DOCX, or TXT files
          <input type="file" multiple accept=".pdf,.docx,.txt" className="hidden" onChange={handleFileChange} />
        </label>
        {files.length > 0 && (
          <div className="mt-2 space-y-1">
            {files.map((f, idx) => (
              <div key={`${f.name}-${idx}`} className="flex items-center justify-between text-xs text-gray-300 bg-[#1C1D21] rounded-lg px-3 py-1.5">
                <span className="truncate">{f.name}</span>
                <button type="button" onClick={() => removeFile(idx)} className="text-gray-500 hover:text-gray-300">
                  <X className="w-3.5 h-3.5" />
                </button>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="flex justify-end mt-5">
        <button
          type="button"
          onClick={handleSubmit}
          disabled={isSubmitting || (selected.size === 0 && files.length === 0)}
          className="global-button disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2 px-5"
        >
          {isSubmitting && <Loader2 className="w-4 h-4 animate-spin" />}
          {isSubmitting ? 'Submitting...' : 'Start Ingestion'}
        </button>
      </div>
    </Card>
  );
};

const IngestionStatus = ({ taskId, onRestart }) => {
  const [polling, setPolling] = useState(true);
  const { data, error } = useGetIngestionStatusQuery(taskId, {
    pollingInterval: polling ? 2000 : 0,
    skip: !taskId,
  });

  const status = data?.status;
  const percent = data?.percent ?? 0;

  React.useEffect(() => {
    if (status === 'complete' || status === 'failed') setPolling(false);
  }, [status]);

  if (error) {
    return (
      <Card>
        <p className="text-sm text-red-300">Failed to fetch ingestion status.</p>
        <button type="button" onClick={onRestart} className="mt-3 text-sm text-[#B78AF7]">Start over</button>
      </Card>
    );
  }

  if (data?.status === 'failed') {
    return (
      <Card>
        <div className="flex items-center gap-2 mb-3">
          <AlertTriangle className="w-5 h-5 text-red-400" />
          <h2 className="text-[17px] font-semibold text-white">Ingestion Failed</h2>
        </div>
        <p className="text-sm text-red-300 mb-4">{data.error || 'Unknown error occurred.'}</p>
        <button type="button" onClick={onRestart} className="global-button">Try Again</button>
      </Card>
    );
  }

  if (data?.status === 'complete') {
    return (
      <Card>
        <div className="flex items-center gap-2 mb-4">
          <CheckCircle2 className="w-5 h-5 text-green-400" />
          <h2 className="text-[17px] font-semibold text-white">Ingestion Complete</h2>
        </div>

        <div className="mb-5">
          <p className="text-[13px] font-medium text-[#B78AF7] mb-2">Company Profile</p>
          <textarea
            readOnly
            value={data.company_profile || ''}
            rows={6}
            className="w-full bg-[#1C1D21] border border-[#383838] text-white rounded-xl px-4 py-3 text-sm resize-none focus:outline-none"
          />
        </div>

        <div>
          <p className="text-[13px] font-medium text-[#B78AF7] mb-2">Glossary Terms</p>
          <div className="max-h-64 overflow-y-auto space-y-2 pr-1">
            {(data.glossary_preview || []).map((g) => (
              <div key={g.term} className="bg-[#1C1D21] border border-[#383838] rounded-lg px-3 py-2">
                <p className="text-sm font-medium text-white">{g.term}</p>
                <p className="text-xs text-gray-400 mt-0.5">{g.definition}</p>
              </div>
            ))}
            {(!data.glossary_preview || data.glossary_preview.length === 0) && (
              <p className="text-sm text-gray-500">No glossary terms generated.</p>
            )}
          </div>
        </div>

        <div className="flex justify-end mt-5">
          <button type="button" onClick={onRestart} className="text-sm text-[#B78AF7]">Ingest more content</button>
        </div>
      </Card>
    );
  }

  return (
    <Card>
      <h2 className="text-[17px] font-semibold text-white mb-1">Ingesting Content</h2>
      <p className="text-[13px] text-[#98989A] mb-4">{STEP_LABELS[status] || 'Processing'}...</p>
      <div className="w-full bg-[#1C1D21] rounded-full h-2.5 overflow-hidden">
        <div
          className="h-full bg-[#8E51FF] transition-all duration-300"
          style={{ width: `${Math.min(100, Math.max(0, percent))}%` }}
        />
      </div>
      <p className="text-xs text-gray-500 mt-2">{percent}%</p>
    </Card>
  );
};

const ManageSourcesTab = () => {
  const { data, isLoading, isFetching } = useGetSourcesQuery();
  const [deleteSource, { isLoading: isDeleting }] = useDeleteSourceMutation();
  const [pendingDelete, setPendingDelete] = useState(null);

  const sources = data?.sources || [];

  const confirmDelete = async () => {
    if (!pendingDelete) return;
    try {
      await deleteSource(pendingDelete).unwrap();
      notify('GENERIC_SUCCESS', 'Source removed.');
    } catch (err) {
      notify('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to delete source.');
    } finally {
      setPendingDelete(null);
    }
  };

  return (
    <Card>
      <h2 className="text-[17px] font-semibold text-white mb-1">Manage Sources</h2>
      <p className="text-[13px] text-[#98989A] mb-4">Active websites and documents in the knowledge base.</p>

      {isLoading ? (
        <p className="text-sm text-gray-500">Loading sources...</p>
      ) : sources.length === 0 ? (
        <p className="text-sm text-gray-500">No sources ingested yet.</p>
      ) : (
        <div className="space-y-2">
          {sources.map((s) => (
            <div key={s.source} className="flex items-center justify-between bg-[#1C1D21] border border-[#383838] rounded-lg px-3 py-2.5">
              <div className="flex items-center gap-3 min-w-0">
                {s.source_type === 'file' ? (
                  <FileText className="w-4 h-4 text-gray-500 flex-shrink-0" />
                ) : (
                  <Database className="w-4 h-4 text-gray-500 flex-shrink-0" />
                )}
                <div className="min-w-0">
                  <p className="text-sm text-gray-200 truncate">{s.source}</p>
                  <p className="text-xs text-gray-500">{s.source_type} · {s.doc_count} docs</p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setPendingDelete(s.source)}
                disabled={isDeleting}
                className="text-gray-500 hover:text-red-400 disabled:opacity-40 flex-shrink-0"
                title="Delete source"
              >
                <Trash2 className="w-4 h-4" />
              </button>
            </div>
          ))}
          {isFetching && <p className="text-xs text-gray-600">Refreshing...</p>}
        </div>
      )}

      {pendingDelete && (
        <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50" onClick={() => setPendingDelete(null)}>
          <div className="bg-[#26272B] border border-[#383838] rounded-2xl p-5 max-w-sm w-full mx-4" onClick={(e) => e.stopPropagation()}>
            <h3 className="text-white font-semibold mb-2">Delete this source?</h3>
            <p className="text-sm text-gray-400 mb-4 break-all">{pendingDelete}</p>
            <p className="text-xs text-gray-500 mb-5">This removes all its data from the knowledge base. This cannot be undone.</p>
            <div className="flex justify-end gap-3">
              <button type="button" onClick={() => setPendingDelete(null)} className="text-sm text-gray-400 hover:text-gray-200">Cancel</button>
              <button
                type="button"
                onClick={confirmDelete}
                disabled={isDeleting}
                className="px-4 py-2 text-sm font-medium text-white bg-red-600 hover:bg-red-700 rounded-lg disabled:opacity-50"
              >
                {isDeleting ? 'Deleting...' : 'Delete'}
              </button>
            </div>
          </div>
        </div>
      )}
    </Card>
  );
};

const FinishSetupBanner = () => {
  const { user, setUserData } = useAuth();
  const navigate = useNavigate();
  const [updateOnboardingStatus, { isLoading }] = useUpdateOnboardingStatusMutation();

  if (user?.has_onboarded !== false) return null;

  const isSuperadmin = Array.isArray(user?.roles) &&
    user.roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');

  const handleFinish = async () => {
    try {
      await updateOnboardingStatus(true).unwrap();
      setUserData({ has_onboarded: true });
      notify('GENERIC_SUCCESS', 'Setup complete!');
      navigate(isSuperadmin ? '/dashboard' : '/chat');
    } catch (err) {
      notify('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to finish setup.');
    }
  };

  return (
    <div className="flex items-center justify-between gap-4 bg-[#8E51FF]/10 border border-[#8E51FF]/40 rounded-2xl px-5 py-4 mb-5">
      <div className="flex items-center gap-3">
        <PartyPopper className="w-5 h-5 text-[#B78AF7] flex-shrink-0" />
        <div>
          <p className="text-sm font-medium text-white">Finish setup to continue</p>
          <p className="text-xs text-[#98989A]">Add sources now, or click Finish Setup to unlock the rest of the app.</p>
        </div>
      </div>
      <button
        type="button"
        onClick={handleFinish}
        disabled={isLoading}
        className="global-button disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2 px-5 flex-shrink-0"
      >
        {isLoading && <Loader2 className="w-4 h-4 animate-spin" />}
        {isLoading ? 'Finishing...' : 'Finish Setup'}
      </button>
    </div>
  );
};

const OnboardingSourcesPage = () => {
  const [tab, setTab] = useState('ingest'); // 'ingest' | 'manage'
  const [taskId, setTaskId] = useState(null);

  const tabs = useMemo(() => ([
    { id: 'ingest', label: 'Add Sources' },
    { id: 'manage', label: 'Manage Sources' },
  ]), []);

  return (
    <div className="p-6 mx-auto">
      <div className="mb-6">
        <h1 className="text-[24px] text-[#E9E9E9] leading-6 font-semibold">Company Knowledge Onboarding</h1>
        <p className="text-[13px] text-gray-600 mt-2">Crawl your website and upload documents to seed the knowledge base.</p>
      </div>

      <FinishSetupBanner />

      <div className="flex gap-1 mb-5 border-b border-[#383838]">
        {tabs.map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => setTab(t.id)}
            className={`px-4 py-2 text-sm font-medium border-b-2 transition-colors ${
              tab === t.id ? 'text-[#B78AF7] border-[#8E51FF]' : 'text-gray-500 border-transparent hover:text-gray-300'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === 'ingest' && (
        taskId
          ? <IngestionStatus taskId={taskId} onRestart={() => setTaskId(null)} />
          : <IngestionForm onSubmitted={setTaskId} />
      )}

      {tab === 'manage' && <ManageSourcesTab />}
    </div>
  );
};

export default OnboardingSourcesPage;
