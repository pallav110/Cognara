import React, { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowLeft, Loader2, CheckCircle, XCircle, Upload, AlertTriangle, MessageSquare, FileText, X } from 'lucide-react';
import { useCreateConnectionMutation, useUpdateConnectionMutation } from '../store/api/connectionsApi';
import { useAuth } from '../contexts/AuthContext';
import ConnectionSharingFields from './ConnectionSharingFields';
import DocumentChatModal from './DocumentChatModal';
import DocumentIngestActivity from './DocumentIngestActivity';
import DocumentPdfViewer from './DocumentPdfViewer';
import {
  DOCUMENT_ACCEPT,
  addDocumentsToConnection,
  appendPendingDocumentFiles,
  buildDocumentConnectionPayload,
  documentFileIdentity,
  formatDocumentFileSize,
  getDocumentIngestStatus,
  isDocumentIngestActive,
  isDocumentIngestComplete,
  retryDocumentIngest,
  uploadDocumentFile,
} from '../utils/documentIntelligenceApi';

const POLL_MS = 1000;

function DocumentFileBlock({ name, meta, onRemove, busy = false }) {
  return (
    <div className="flex items-center gap-3 px-3 py-2.5 rounded-lg border border-[#2D2D2D] bg-[#26272B]">
      <div className="w-8 h-8 rounded-md bg-violet-500/15 flex items-center justify-center shrink-0">
        <FileText className="w-4 h-4 text-violet-300" />
      </div>
      <div className="min-w-0 flex-1">
        <p className="text-sm font-medium text-gray-100 truncate">{name}</p>
        {meta ? <p className="text-xs text-gray-400 truncate">{meta}</p> : null}
      </div>
      {onRemove ? (
        <button
          type="button"
          onClick={onRemove}
          disabled={busy}
          className="p-1 rounded text-gray-500 hover:text-white hover:bg-white/10 disabled:opacity-40"
          aria-label={`Remove ${name}`}
        >
          <X className="w-4 h-4" />
        </button>
      ) : null}
    </div>
  );
}

/**
 * New Connection → Document: one connection, many files (type: "document").
 * First file: upload → POST /connections. Extras: POST /connections/{id}/documents.
 */
const DocumentConnectionForm = ({ selectedConnection, editingConnection, onBack, onSave }) => {
  const { user } = useAuth();
  const isAdminUser = useMemo(() => {
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    return roles.some((r) => ['admin', 'superadmin'].includes(String(r || '').trim().toLowerCase()));
  }, [user]);

  const [visibility, setVisibility] = useState(editingConnection?.visibility || 'personal');
  const [rolePermissions, setRolePermissions] = useState(
    Array.isArray(editingConnection?.role_permissions) ? editingConnection.role_permissions : [],
  );
  const [connectionName, setConnectionName] = useState(editingConnection?.connectionName || '');
  const [pendingFiles, setPendingFiles] = useState([]);
  const [existingFiles, setExistingFiles] = useState([]);
  const [fileError, setFileError] = useState('');
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [isDragActive, setIsDragActive] = useState(false);

  const [phase, setPhase] = useState('form');
  const [savedConnection, setSavedConnection] = useState(editingConnection || null);
  const [ingest, setIngest] = useState(null);
  const [busy, setBusy] = useState(false);
  const [chatOpen, setChatOpen] = useState(false);

  const [createConnection, { isLoading: isCreating }] = useCreateConnectionMutation();
  const [updateConnection, { isLoading: isUpdating }] = useUpdateConnectionMutation();
  const lastPayloadRef = useRef(null);
  const fileInputRef = useRef(null);

  useEffect(() => {
    if (!editingConnection?.id) return undefined;
    let cancelled = false;
    getDocumentIngestStatus(editingConnection.id)
      .then((s) => {
        if (cancelled) return;
        setExistingFiles(Array.isArray(s.files) ? s.files : []);
        setIngest(s);
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [editingConnection?.id]);

  const addFiles = (fileList) => {
    const { files: next, added, errors } = appendPendingDocumentFiles(pendingFiles, fileList);
    setPendingFiles(next);
    setFileError(errors[0] || '');
    if (!connectionName.trim() && added[0]) {
      setConnectionName(added[0].name);
    }
    setError('');
  };

  const removePending = (index) => {
    setPendingFiles((prev) => prev.filter((_, i) => i !== index));
    setFileError('');
  };

  const seedIngest = (connection, filename) => ({
    connection_id: connection?.id,
    filename: filename || connection?.connectionName || connectionName.trim(),
    status: connection?.ingest_status || 'queued',
    percent: connection?.ingest_percent ?? 0,
    step: connection?.ingest_step || 'queued',
    chunk_count: connection?.chunk_count ?? null,
    error: connection?.error ?? null,
    files: connection?.files,
  });

  const applyExtraResults = (results) => {
    const failed = results.filter((r) => !r.ok);
    if (failed.length === 0) return '';
    return failed
      .map((r) => `${r.file?.name || 'file'}: ${r.error?.message || 'failed to add'}`)
      .join('\n');
  };

  const validateForm = () => {
    if (!connectionName.trim()) {
      setError('Please enter a connection name');
      return false;
    }
    if (!editingConnection && pendingFiles.length === 0) {
      setError('Upload at least one PDF, DOCX, or XLSX file.');
      return false;
    }
    if (fileError) {
      setError(fileError);
      return false;
    }
    return true;
  };

  const handleSave = async () => {
    if (!validateForm()) return;
    setBusy(true);
    setError('');
    setSuccess('');
    try {
      if (editingConnection?.id) {
        const payload = {
          type: 'document',
          connectionName: connectionName.trim(),
          host: editingConnection.host || editingConnection.database || '',
          database: editingConnection.database || editingConnection.host || '',
          ...(isAdminUser
            ? { visibility, role_permissions: rolePermissions }
            : { role_permissions: rolePermissions }),
        };
        lastPayloadRef.current = payload;
        const updated = await updateConnection({
          id: editingConnection.id,
          connection: payload,
        }).unwrap();
        setSavedConnection(updated || { ...editingConnection, ...payload });
        if (pendingFiles.length > 0) {
          const extraErr = applyExtraResults(
            await addDocumentsToConnection(editingConnection.id, pendingFiles),
          );
          setPendingFiles([]);
          setSuccess(extraErr ? 'Connection updated. Some files failed to add.' : 'Files added. Indexing…');
          if (extraErr) setError(extraErr);
          setPhase('ingest');
          setIngest(seedIngest(updated || editingConnection, connectionName.trim()));
          return;
        }
        setSuccess('Connection updated');
        onSave?.({
          connection: { id: editingConnection.id, type: 'document', ...payload },
          testResult: { success: true, message: 'Document connection updated' },
          isUpdate: true,
          newConnectionId: editingConnection.id,
        });
        return;
      }

      const [first, ...rest] = pendingFiles;
      const upload = await uploadDocumentFile(first);
      const fileUrl = upload.fileUrl;
      const payload = buildDocumentConnectionPayload({
        connectionName: connectionName.trim(),
        documentFilename: first.name || upload.fileName,
        fileUrl,
        visibility,
        role_permissions: rolePermissions,
        includeSharing: isAdminUser,
      });
      if (!isAdminUser) {
        payload.role_permissions = [];
      }
      lastPayloadRef.current = payload;
      const created = await createConnection(payload).unwrap();
      const id = created?.id;
      if (id == null) {
        setError('Connection saved but response had no id. Refresh and try again.');
        return;
      }
      let extraErr = '';
      if (rest.length > 0) {
        extraErr = applyExtraResults(await addDocumentsToConnection(id, rest));
      }
      setPendingFiles([]);
      setSavedConnection(created);
      setSuccess(extraErr ? 'Connection created. Some extra files failed to add.' : 'Document connection created. Indexing…');
      if (extraErr) setError(extraErr);
      setPhase('ingest');
      setIngest(seedIngest(created, created.connectionName || connectionName.trim()));
    } catch (err) {
      const detail = err?.data?.detail ?? err?.detail ?? err?.message;
      const message = typeof detail === 'string'
        ? detail
        : (detail?.message || 'Failed to save document connection');
      setError(message);
    } finally {
      setBusy(false);
    }
  };

  const connectionId = savedConnection?.id ?? editingConnection?.id;

  useEffect(() => {
    if (phase !== 'ingest' || connectionId == null) return undefined;
    let cancelled = false;
    const tick = async () => {
      try {
        const s = await getDocumentIngestStatus(connectionId);
        if (!cancelled) setIngest(s);
      } catch (e) {
        if (!cancelled) setError(e.message);
      }
    };
    tick();
    const status = ingest?.status;
    if (status === 'completed' || status === 'failed') return undefined;
    const timer = setInterval(tick, POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [phase, connectionId, ingest?.status]);

  const handleRetry = async () => {
    if (connectionId == null) return;
    setBusy(true);
    setError('');
    try {
      const s = await retryDocumentIngest(connectionId);
      setIngest(s);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const handleDone = () => {
    const payload = lastPayloadRef.current || {};
    onSave?.({
      connection: { id: connectionId, type: 'document', ...payload },
      testResult: { success: true, message: 'Document connection ready' },
      isUpdate: !!editingConnection,
      newConnectionId: connectionId,
    });
  };

  const ingestFiles = Array.isArray(ingest?.files) ? ingest.files : [];
  const fileCount = ingestFiles.length || pendingFiles.length || existingFiles.length || 1;

  if (phase === 'ingest' && connectionId != null) {
    const ready = isDocumentIngestComplete(ingest);
    return (
      <div className="flex-1 bg-[#11131A]">
        <div className="mx-auto p-8">
          <div className="w-full max-w-3xl">
            <h2 className="text-2xl font-bold text-white mb-2">
              {fileCount > 1 ? 'Indexing documents' : 'Indexing document'}
            </h2>
            <p className="text-sm text-gray-400 mb-1">
              {ingest?.filename || connectionName}. Ask questions after ingest completes.
            </p>
            <p className="text-sm text-gray-500 mb-6">
              We are reading through the document to make it searchable. Bigger documents take
              longer — you can safely leave this page and come back, it keeps working.
            </p>

            {error ? (
              <div className="mb-4 p-3 rounded-md bg-red-500/10 border border-red-500/30 text-red-300 text-sm flex items-start gap-2">
                <XCircle className="w-4 h-4 mt-0.5 shrink-0" />
                <span className="whitespace-pre-wrap">{error}</span>
              </div>
            ) : null}

            <div className="border border-[#2D2D2D] rounded-lg p-5 bg-[#1B1C21]">
              <DocumentIngestActivity source={ingest} dark compact />
            </div>

            <div className="mt-6 border border-[#2D2D2D] rounded-lg p-5 bg-[#1B1C21]">
              <h3 className="text-xs font-semibold text-gray-400 mb-3 uppercase tracking-wider">
                Document preview
              </h3>
              <DocumentPdfViewer
                connectionId={connectionId}
                filename={ingest?.filename || connectionName}
                completedPages={ingest?.completed_pages ?? null}
                totalPages={ingest?.pages_count}
                dark
              />
            </div>

            <div className="mt-6 flex items-center justify-between">
              <button
                type="button"
                onClick={() => {
                  setPhase('form');
                  setChatOpen(false);
                }}
                className="flex items-center px-4 py-2 text-gray-300 hover:text-white border border-[#383838] rounded-md hover:bg-white/5"
              >
                <ArrowLeft className="w-4 h-4 mr-2" />
                Back
              </button>
              <div className="flex items-center gap-2">
                {ready ? (
                  <button
                    type="button"
                    onClick={() => setChatOpen(true)}
                    className="inline-flex items-center gap-2 px-4 py-2 rounded-md text-sm font-medium text-violet-200 border border-violet-500/30 hover:bg-violet-500/10"
                  >
                    <MessageSquare className="w-4 h-4" />
                    Ask now
                  </button>
                ) : null}
                <button
                  type="button"
                  onClick={handleDone}
                  disabled={isDocumentIngestActive(ingest)}
                  className="px-6 py-2 rounded-md bg-[#8E51FF] text-white hover:bg-[#7c3aed] disabled:bg-white/10 disabled:text-gray-500"
                >
                  {ready ? 'Continue' : 'Continue later'}
                </button>
              </div>
            </div>
          </div>
        </div>

        {chatOpen && ready ? (
          <DocumentChatModal
            connectionId={connectionId}
            filename={ingest?.filename || connectionName}
            onClose={() => setChatOpen(false)}
          />
        ) : null}
      </div>
    );
  }

  const saving = busy || isCreating || isUpdating;

  return (
    <div className="flex-1 bg-[#11131A]">
      <div className="mx-auto p-8">
        <div className="w-full max-w-3xl">
          <div className="mb-6">
            <h2 className="text-2xl font-bold text-white mb-2">
              {editingConnection ? 'Edit' : 'Add'} {selectedConnection?.name || 'Document'} Connection
            </h2>
            <p className="text-sm text-gray-400">
              {editingConnection
                ? 'Rename, update sharing, or add more files to this connection.'
                : 'Upload one or more PDF, DOCX, or XLSX files. They share one document connection.'}
            </p>
          </div>

          {error ? (
            <div className="mb-6 p-4 bg-red-500/10 border border-red-500/30 rounded-md flex items-center">
              <XCircle className="w-5 h-5 text-red-400 mr-2 shrink-0" />
              <span className="text-red-300 whitespace-pre-wrap">{error}</span>
            </div>
          ) : null}

          {success ? (
            <div className="mb-6 p-4 bg-emerald-500/10 border border-emerald-500/30 rounded-md flex items-center">
              <CheckCircle className="w-5 h-5 text-emerald-400 mr-2" />
              <span className="text-emerald-300">{success}</span>
            </div>
          ) : null}

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-200 mb-2">Connection Name *</label>
            <input
              type="text"
              value={connectionName}
              onChange={(e) => {
                setConnectionName(e.target.value);
                setError('');
              }}
              className="w-full px-3 py-2 rounded-md bg-[#15161A] border border-[#383838] text-white placeholder:text-gray-500 focus:outline-none focus:ring-2 focus:ring-violet-500/50"
              placeholder="research_ppr.pdf"
            />
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-200 mb-2">
              {editingConnection ? 'Documents' : 'Upload documents *'}
            </label>

            {editingConnection && existingFiles.length > 0 ? (
              <div className="mb-3 space-y-2">
                {existingFiles.map((f, i) => (
                  <DocumentFileBlock
                    key={f.ingest_job_id || `${f.filename}-${i}`}
                    name={f.filename || `Document ${i + 1}`}
                    meta={[f.status, f.percent != null ? `${f.percent}%` : null].filter(Boolean).join(' · ')}
                  />
                ))}
              </div>
            ) : null}

            <div
              className={`border-2 border-dashed rounded-lg p-4 text-sm cursor-pointer transition-colors ${
                isDragActive
                  ? 'border-violet-500 bg-violet-500/10'
                  : 'border-[#383838] hover:border-violet-400 hover:bg-white/5'
              }`}
              onDragOver={(e) => {
                e.preventDefault();
                setIsDragActive(true);
              }}
              onDragLeave={(e) => {
                e.preventDefault();
                setIsDragActive(false);
              }}
              onDrop={(e) => {
                e.preventDefault();
                setIsDragActive(false);
                addFiles(e.dataTransfer.files);
              }}
              onClick={() => fileInputRef.current?.click()}
            >
              <div className="flex flex-col items-center justify-center text-center space-y-2">
                <div className="w-9 h-9 rounded-full bg-violet-500/15 flex items-center justify-center">
                  <Upload className="w-4 h-4 text-violet-300" />
                </div>
                <div>
                  <p className="text-sm font-medium text-white">Click to upload or drag & drop</p>
                  <p className="text-xs text-gray-400">
                    PDF, DOCX, or XLSX · max 100MB each · multiple files on one connection
                  </p>
                </div>
              </div>
            </div>
            <input
              ref={fileInputRef}
              id="document-file-input"
              type="file"
              accept={DOCUMENT_ACCEPT}
              multiple
              className="hidden"
              onChange={(e) => {
                addFiles(e.target.files);
                e.target.value = '';
              }}
            />

            {pendingFiles.length > 0 ? (
              <div className="mt-3 space-y-2">
                {pendingFiles.map((file, index) => (
                  <DocumentFileBlock
                    key={documentFileIdentity(file)}
                    name={file.name}
                    meta={formatDocumentFileSize(file.size)}
                    busy={saving}
                    onRemove={() => removePending(index)}
                  />
                ))}
              </div>
            ) : null}

            {fileError ? (
              <p className="mt-2 text-xs text-amber-300 flex items-center gap-1">
                <AlertTriangle className="w-3 h-3" />
                {fileError}
              </p>
            ) : null}
          </div>

          {isAdminUser ? (
            <div className="mb-6 p-4 border border-[#2D2D2D] rounded-lg bg-[#1B1C21]">
              <ConnectionSharingFields
                visibility={visibility}
                rolePermissions={rolePermissions}
                onVisibilityChange={setVisibility}
                onRolePermissionsChange={setRolePermissions}
              />
            </div>
          ) : null}

          <div className="flex justify-between">
            <button
              type="button"
              onClick={onBack}
              className="flex items-center px-4 py-2 text-gray-300 hover:text-white border border-[#383838] rounded-md hover:bg-white/5"
            >
              <ArrowLeft className="w-4 h-4 mr-2" />
              Back
            </button>
            <button
              type="button"
              onClick={handleSave}
              disabled={saving}
              className={`px-6 py-2 rounded-md transition-colors flex items-center ${
                saving
                  ? 'bg-white/10 text-gray-500 cursor-not-allowed'
                  : 'bg-[#8E51FF] text-white hover:bg-[#7c3aed]'
              }`}
            >
              {saving ? (
                <>
                  <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                  {editingConnection ? 'Updating...' : 'Uploading...'}
                </>
              ) : (
                editingConnection
                  ? (pendingFiles.length > 0 ? 'Save & add files' : 'Save')
                  : 'Save & index'
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default DocumentConnectionForm;
