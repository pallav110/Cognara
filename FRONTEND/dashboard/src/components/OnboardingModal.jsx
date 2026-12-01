import React, { useState, useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  X, Upload, Loader2, FileText, Trash2, CheckCircle2, XCircle,
  RotateCcw, Sparkles, ChevronRight, Zap,
} from 'lucide-react';
import { useOnboarding } from '../context/OnboardingContext';
import { API_BASE_URL } from '../config/api';
import { getAuthHeader } from '../utils/tokenManager';
import {
  createKbRunAfterPreflight,
  classifyKbError,
  setActiveKbRun,
} from '../utils/kbPipelineApi';

// ─── helpers ────────────────────────────────────────────────────────────────

const fmtBytes = (b) => {
  if (!b) return '';
  if (b < 1024) return `${b} B`;
  if (b < 1048576) return `${(b / 1024).toFixed(0)} KB`;
  return `${(b / 1048576).toFixed(1)} MB`;
};

const STEP_LABELS = ['Upload Context Files', 'Configure Persona', 'Start Chatting'];

// ─── Step indicator ──────────────────────────────────────────────────────────

const StepDots = ({ current }) => (
  <div className="flex items-center gap-2 justify-center mb-6">
    {STEP_LABELS.map((label, i) => {
      const done = i < current;
      const active = i === current;
      return (
        <React.Fragment key={i}>
          <div className="flex flex-col items-center gap-1">
            <div className={`w-7 h-7 rounded-full flex items-center justify-center text-xs font-bold transition-colors
              ${done ? 'bg-[#8E51FF] text-white' : active ? 'bg-[#8E51FF]/20 border-2 border-[#8E51FF] text-[#B78AF7]' : 'bg-white/5 border border-white/10 text-white/30'}`}>
              {done ? <CheckCircle2 className="w-4 h-4" /> : i + 1}
            </div>
            <span className={`text-[10px] whitespace-nowrap ${active ? 'text-white' : done ? 'text-[#B78AF7]' : 'text-white/30'}`}>
              {label}
            </span>
          </div>
          {i < STEP_LABELS.length - 1 && (
            <div className={`h-px w-8 mb-4 transition-colors ${done ? 'bg-[#8E51FF]' : 'bg-white/10'}`} />
          )}
        </React.Fragment>
      );
    })}
  </div>
);

// ─── Step 1: Context Files ───────────────────────────────────────────────────

const StepContextFiles = ({ onNext, onSkip }) => {
  const [files, setFiles] = useState([]);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [deletingId, setDeletingId] = useState(null);
  const inputRef = useRef(null);

  useEffect(() => {
    fetch(`${API_BASE_URL}/admin/organization-profile`, {
      credentials: 'include', headers: { ...getAuthHeader() },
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
      const res = await fetch(`${API_BASE_URL}/admin/organization-profile`, {
        method: 'PUT', credentials: 'include', headers: { ...getAuthHeader() }, body,
      });
      if (!res.ok) throw new Error();
      const updated = await res.json();
      const serverFiles = Array.isArray(updated?.config_files) ? updated.config_files : [];
      setFiles(serverFiles.map(f =>
        uploadedNames.has(f.file_name) && f.context_status !== 'failed'
          ? { ...f, context_status: 'ready' }
          : f
      ));
    } catch {
      setFiles(prev =>
        prev.map(f => f._temp ? { ...f, context_status: 'failed' } : f)
      );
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
      const res = await fetch(`${API_BASE_URL}/admin/organization-profile`, {
        method: 'PUT', credentials: 'include', headers: { ...getAuthHeader() }, body,
      });
      if (!res.ok) throw new Error();
      const updated = await res.json();
      setFiles(Array.isArray(updated?.config_files) ? updated.config_files : []);
    } catch {}
    finally { setDeletingId(null); }
  };

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h2 className="text-lg font-semibold text-white mb-1">Upload context files</h2>
        <p className="text-sm text-white/50">Give the AI context about your business — product docs, pricing sheets, glossaries, etc. You can always add more later.</p>
      </div>

      <label className={`flex items-center justify-center gap-2 border-2 border-dashed rounded-xl py-8 cursor-pointer transition-colors
        ${uploading ? 'border-white/10 bg-white/5' : 'border-[#8E51FF]/40 hover:border-[#8E51FF]/70 hover:bg-[#8E51FF]/5'}`}>
        {uploading ? <Loader2 className="w-5 h-5 text-[#B78AF7] animate-spin" /> : <Upload className="w-5 h-5 text-[#B78AF7]" />}
        <span className="text-sm text-[#B78AF7] font-medium">{uploading ? 'Uploading…' : 'Click to upload files'}</span>
        <span className="text-xs text-white/30">(PDF, DOCX, TXT, CSV, XLSX)</span>
        <input
          ref={inputRef} type="file" multiple className="hidden"
          accept=".pdf,.docx,.doc,.txt,.csv,.json,.yaml,.yml,.xlsx"
          onChange={handleUpload} disabled={uploading}
        />
      </label>

      {loading ? (
        <div className="flex items-center gap-2 py-2">
          <Loader2 className="w-4 h-4 animate-spin text-white/30" />
          <span className="text-sm text-white/30">Loading…</span>
        </div>
      ) : files.length > 0 && (
        <div className="space-y-2 max-h-48 overflow-y-auto pr-1">
          {files.map(f => {
            const isReady = f.context_status === 'ready';
            const isFailed = f.context_status === 'failed';
            return (
              <div key={f.id} className="flex items-center gap-3 px-3 py-2 bg-white/5 border border-white/10 rounded-lg">
                <FileText className="w-4 h-4 text-[#B78AF7] flex-shrink-0" />
                <div className="flex-1 min-w-0">
                  <p className="text-xs text-white truncate">{f.file_name}</p>
                  <p className="text-[10px] text-white/30">{fmtBytes(f.file_size)}</p>
                </div>
                {isReady && <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 flex-shrink-0" />}
                {isFailed && <XCircle className="w-3.5 h-3.5 text-red-400 flex-shrink-0" />}
                {!isReady && !isFailed && <RotateCcw className="w-3.5 h-3.5 text-amber-400 animate-spin flex-shrink-0" />}
                <button
                  onClick={() => f._temp
                    ? setFiles(prev => prev.filter(x => x.id !== f.id))
                    : handleDelete(f.id)
                  }
                  disabled={!f._temp && !!deletingId}
                  className="p-0.5 text-white/20 hover:text-red-400 transition-colors disabled:opacity-30"
                >
                  {deletingId === f.id ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Trash2 className="w-3.5 h-3.5" />}
                </button>
              </div>
            );
          })}
        </div>
      )}

      <div className="flex items-center justify-between pt-2">
        <button onClick={onSkip} className="text-sm text-white/30 hover:text-white/60 transition-colors px-2 py-1">
          Skip
        </button>
        <button
          onClick={onNext}
          className="flex items-center gap-1.5 px-4 py-2 text-sm font-medium text-white bg-[#8E51FF] rounded-lg hover:bg-[#7c3aed] transition-colors"
        >
          Next <ChevronRight className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
};

// ─── Step 2: Persona ─────────────────────────────────────────────────────────

const StepPersona = ({ onNext, onBack, onSkip }) => {
  const [generalPrompt, setGeneralPrompt] = useState('');
  const [technicalPrompt, setTechnicalPrompt] = useState('');
  const [technicalEnabled, setTechnicalEnabled] = useState(false);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(true);
  const [fillingGeneral, setFillingGeneral] = useState(false);
  const [fillingTechnical, setFillingTechnical] = useState(false);

  useEffect(() => {
    fetch(`${API_BASE_URL}/admin/organization-profile`, {
      credentials: 'include', headers: { ...getAuthHeader() },
    })
      .then(r => r.json())
      .then(p => {
        setGeneralPrompt(p?.general_prompt || '');
        setTechnicalPrompt(p?.technical_prompt || '');
        if (p?.technical_prompt) setTechnicalEnabled(true);
      })
      .catch(() => {})
      .finally(() => setLoading(false));
  }, []);

  const fillWithAI = async (type, setter, setFilling) => {
    setFilling(true);
    try {
      const res = await fetch(`${API_BASE_URL}/admin/organization-profile/suggest-prompt`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', ...getAuthHeader() },
        body: JSON.stringify({ type }),
      });
      if (!res.ok) throw new Error();
      const data = await res.json();
      setter(data.suggestion || '');
    } catch {}
    finally { setFilling(false); }
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      const body = new FormData();
      if (generalPrompt.trim()) body.append('general_prompt', generalPrompt.trim());
      if (technicalPrompt.trim() && technicalEnabled) body.append('technical_prompt', technicalPrompt.trim());
      await fetch(`${API_BASE_URL}/admin/organization-profile`, {
        method: 'PUT', credentials: 'include', headers: { ...getAuthHeader() }, body,
      });
    } catch {}
    finally {
      setSaving(false);
      onNext();
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-16">
        <Loader2 className="w-5 h-5 animate-spin text-[#B78AF7]" />
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h2 className="text-lg font-semibold text-white mb-1">Configure AI persona</h2>
        <p className="text-sm text-white/50">Define how the AI communicates and what rules it follows.</p>
      </div>

      {/* General instructions */}
      <div>
        <div className="flex items-center justify-between mb-2">
          <div className="flex items-center gap-1.5">
            <Sparkles className="w-3.5 h-3.5 text-[#B78AF7]" />
            <label className="text-xs font-semibold text-white/70 uppercase tracking-wide">General Instructions</label>
          </div>
          <button
            type="button"
            onClick={() => fillWithAI('general', setGeneralPrompt, setFillingGeneral)}
            disabled={fillingGeneral}
            className="flex items-center gap-1 px-2.5 py-1 text-xs font-medium text-[#B78AF7] border border-[#8E51FF]/30 rounded-lg hover:bg-[#8E51FF]/10 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {fillingGeneral ? <Loader2 className="w-3 h-3 animate-spin" /> : <Sparkles className="w-3 h-3" />}
            {fillingGeneral ? 'Generating…' : 'Fill with AI'}
          </button>
        </div>
        <textarea
          value={generalPrompt}
          onChange={e => setGeneralPrompt(e.target.value)}
          maxLength={2000}
          rows={5}
          placeholder="e.g. Respond in a friendly and professional tone. Keep answers concise."
          className="w-full bg-[#26272B] border border-[#383838] text-white rounded-xl px-4 py-3 text-sm placeholder:text-white/20 focus:outline-none resize-none focus:ring-1 focus:ring-[#8E51FF]"
        />
      </div>

      {/* Technical instructions */}
      <div>
        <div className="flex items-center justify-between mb-2">
          <label className="text-xs font-semibold text-white/70 uppercase tracking-wide">Technical Instructions</label>
          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => fillWithAI('technical', setTechnicalPrompt, setFillingTechnical)}
              disabled={fillingTechnical || !technicalEnabled}
              className="flex items-center gap-1 px-2.5 py-1 text-xs font-medium text-[#B78AF7] border border-[#8E51FF]/30 rounded-lg hover:bg-[#8E51FF]/10 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
            >
              {fillingTechnical ? <Loader2 className="w-3 h-3 animate-spin" /> : <Sparkles className="w-3 h-3" />}
              {fillingTechnical ? 'Generating…' : 'Fill with AI'}
            </button>
            <button
              type="button"
              onClick={() => setTechnicalEnabled(v => !v)}
              className={`relative w-9 h-5 rounded-full transition-colors flex-shrink-0 ${technicalEnabled ? 'bg-[#8E51FF]' : 'bg-white/10'}`}
            >
              <span className={`absolute top-0.5 left-0.5 w-4 h-4 bg-white rounded-full shadow transition-transform ${technicalEnabled ? 'translate-x-4' : 'translate-x-0'}`} />
            </button>
          </div>
        </div>
        <textarea
          value={technicalPrompt}
          onChange={technicalEnabled ? e => setTechnicalPrompt(e.target.value) : undefined}
          readOnly={!technicalEnabled}
          maxLength={2000}
          rows={5}
          placeholder="e.g. Always follow JSON format. Do not make assumptions."
          className={`w-full bg-[#26272B] border border-[#383838] text-white rounded-xl px-4 py-3 text-sm placeholder:text-white/20 focus:outline-none resize-none transition-opacity
            ${!technicalEnabled ? 'opacity-30 cursor-default' : 'focus:ring-1 focus:ring-[#8E51FF]'}`}
        />
      </div>

      <div className="flex items-center justify-between pt-2">
        <div className="flex items-center gap-3">
          <button onClick={onBack} className="text-sm text-white/30 hover:text-white/60 transition-colors px-2 py-1">
            ← Back
          </button>
          <button onClick={onSkip} className="text-sm text-white/30 hover:text-white/60 transition-colors px-2 py-1">
            Skip
          </button>
        </div>
        <button
          onClick={handleSave}
          disabled={saving}
          className="flex items-center gap-1.5 px-4 py-2 text-sm font-medium text-white bg-[#8E51FF] rounded-lg hover:bg-[#7c3aed] transition-colors disabled:opacity-50"
        >
          {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
          Save & Continue <ChevronRight className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
};

// ─── Step 3: Launch KB Pipeline ──────────────────────────────────────────────

const StepLaunchTraining = ({ connectionId, onDone, onRunReady }) => {
  const [statusLabel, setStatusLabel] = useState('Ready to build your knowledge base');
  const [launching, setLaunching] = useState(false);
  const [error, setError] = useState(null);

  const handleStartChatting = async () => {
    if (!connectionId || launching) return;
    setLaunching(true);
    setError(null);

    try {
      const { run } = await createKbRunAfterPreflight(connectionId, {
        onSetupStatus: ({ message }) => {
          if (message) setStatusLabel(message);
        },
      });
      const runId = run?.run_id;
      if (!runId) throw new Error('No run_id returned from POST /kb/runs');

      try {
        setActiveKbRun(connectionId, {
          run_id: runId,
          connection_id: connectionId,
          active: true,
        });
      } catch { /* ignore */ }

      onRunReady?.(runId);
      onDone?.(runId);
    } catch (err) {
      if (err?.preflightBlocked) {
        setError(err.message || 'Connection verification failed.');
        setStatusLabel(err.message || 'Connection verification failed.');
      } else {
        const classified = classifyKbError(err);
        const message = classified?.message || err?.message || 'Failed to start knowledge base build';
        setError(message);
        setStatusLabel(message);
      }
      setLaunching(false);
    }
  };

  return (
    <div className="flex flex-col gap-5">
      <div>
        <h2 className="text-lg font-semibold text-white mb-1">Building your knowledge base</h2>
        <p className="text-sm text-white/50">
          We&apos;ll start training in the background — you can chat right away while it builds.
        </p>
      </div>

      <div className="bg-[#26272B] border border-[#383838] rounded-xl p-4 flex items-center gap-3">
        <div className="w-9 h-9 rounded-lg bg-[#8E51FF]/20 flex items-center justify-center flex-shrink-0">
          {launching
            ? <Loader2 className="w-4.5 h-4.5 text-[#B78AF7] animate-spin" />
            : <Zap className="w-4.5 h-4.5 text-[#B78AF7]" />}
        </div>
        <div className="flex-1 min-w-0">
          <p className={`text-sm font-medium truncate ${error ? 'text-red-300' : 'text-white'}`}>
            {statusLabel}
          </p>
          <p className="text-xs text-white/30 mt-0.5">
            {launching ? 'Creating knowledge run…' : 'Training continues after you open chat'}
          </p>
        </div>
      </div>

      <div className="flex justify-end pt-1">
        <button
          type="button"
          onClick={handleStartChatting}
          disabled={launching || !connectionId}
          className="flex items-center gap-1.5 px-4 py-2 text-sm font-medium text-white bg-[#8E51FF] rounded-lg hover:bg-[#7c3aed] transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {launching ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
          Start Chatting
          <ChevronRight className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
};

// ─── Modal shell ─────────────────────────────────────────────────────────────

const OnboardingModal = () => {
  const { open, connectionId, closeOnboardingModal } = useOnboarding();
  const navigate = useNavigate();
  const [step, setStep] = useState(0);
  const [pipelineRunId, setPipelineRunId] = useState(null);

  useEffect(() => {
    if (open) {
      setStep(0);
      setPipelineRunId(null);
    }
  }, [open]);

  if (!open) return null;

  const goToChat = (runIdOverride = null) => {
    const runId = runIdOverride || pipelineRunId;
    if (connectionId && runId) {
      try {
        setActiveKbRun(connectionId, {
          run_id: runId,
          connection_id: connectionId,
          active: true,
        });
      } catch { /* ignore */ }
    }
    closeOnboardingModal();
    navigate('/chat');
  };

  const handleDone = (runIdFromStep) => goToChat(runIdFromStep);
  const handleClose = () => goToChat();

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      {/* Backdrop */}
      <div className="absolute inset-0 bg-black/70 backdrop-blur-sm" onClick={handleClose} />

      {/* Modal */}
      <div className="relative w-full max-w-2xl bg-[#1E1F23] border border-[#2d2f34] rounded-2xl shadow-2xl z-10 overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between px-6 pt-5 pb-4 border-b border-white/5">
          <div>
            <p className="text-xs text-[#B78AF7] font-semibold uppercase tracking-widest mb-0.5">Setup</p>
            <h1 className="text-base font-semibold text-white">Set up your workspace</h1>
          </div>
          <button
            onClick={handleClose}
            className="p-1.5 text-white/30 hover:text-white/70 hover:bg-white/5 rounded-lg transition-colors"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Body */}
        <div className="px-6 py-5 max-h-[80vh] overflow-y-auto">
          <StepDots current={step} />

          {step === 0 && (
            <StepContextFiles
              onNext={() => setStep(1)}
              onSkip={() => setStep(1)}
            />
          )}
          {step === 1 && (
            <StepPersona
              onNext={() => setStep(2)}
              onBack={() => setStep(0)}
              onSkip={() => setStep(2)}
            />
          )}
          {step === 2 && (
            <StepLaunchTraining
              connectionId={connectionId}
              onDone={handleDone}
              onRunReady={setPipelineRunId}
            />
          )}
        </div>
      </div>
    </div>
  );
};

export default OnboardingModal;
