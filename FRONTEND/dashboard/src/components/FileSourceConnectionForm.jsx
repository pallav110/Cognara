import React, { useState, useRef, useMemo } from 'react';
import { ArrowLeft, Loader2, CheckCircle, XCircle, Link as LinkIcon, AlertTriangle, Upload } from 'lucide-react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch } from '../utils/authenticatedFetch';
import { useCreateConnectionMutation, useUpdateConnectionMutation } from '../store/api/connectionsApi';
import FileIngestionReview from './FileIngestionReview';
import { useAuth } from '../contexts/AuthContext';
import ConnectionSharingFields from './ConnectionSharingFields';

const ALLOWED_EXCEL_EXTS = new Set(['csv', 'xlsx']);
const MAX_CSV_SIZE_BYTES = 50 * 1024 * 1024;
const MAX_XLSX_SIZE_BYTES = 20 * 1024 * 1024 - 1;

const isValidGoogleSheetUrl = (value) => {
  if (!value) return false;
  try {
    const parsed = new URL(value);
    return parsed.hostname.includes('docs.google.com') && parsed.pathname.includes('/spreadsheets/');
  } catch {
    return false;
  }
};

const parseGidFromUrl = (value) => {
  try {
    const raw = (value || '').trim();
    if (!raw) return '';
    const parsed = new URL(raw);
    return parsed.searchParams.get('gid') || '';
  } catch {
    return '';
  }
};

const getExcelExt = (file) => {
  if (!file?.name) return '';
  const parts = String(file.name).split('.');
  return parts.length > 1 ? parts[parts.length - 1].toLowerCase() : '';
};

const looksLikeHttpUrl = (s) => {
  if (!s || typeof s !== 'string') return false;
  try {
    const u = new URL(s.trim());
    return u.protocol === 'http:' || u.protocol === 'https:';
  } catch {
    return false;
  }
};

/** Public .csv / .xlsx link — path should end with known extension. */
const isValidPublicExcelFileUrl = (value) => {
  if (!value?.trim()) return false;
  try {
    const u = new URL(value.trim());
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
    const path = u.pathname.toLowerCase();
    return path.endsWith('.csv') || path.endsWith('.xlsx');
  } catch {
    return false;
  }
};

/**
 * Try handbook order: POST /file-sources/upload, then POST /excel-sources.
 */
const uploadExcelFileToBackend = async (file) => {
  const fdPrimary = new FormData();
  fdPrimary.append('file', file);
  let res = await authenticatedFetch(`${API_BASE_URL}/file-sources/upload`, {
    method: 'POST',
    body: fdPrimary,
  });
  if (!res.ok && res.status === 404) {
    const fdAlt = new FormData();
    fdAlt.append('file', file);
    fdAlt.append('kind', 'excel_source');
    res = await authenticatedFetch(`${API_BASE_URL}/excel-sources`, {
      method: 'POST',
      body: fdAlt,
    });
  }
  return res;
};

const FileSourceConnectionForm = ({ selectedConnection, editingConnection, onBack, onSave }) => {
  const { user } = useAuth();
  const isAdminUser = useMemo(() => {
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    return roles.some((r) => ['admin', 'superadmin'].includes(String(r || '').trim().toLowerCase()));
  }, [user]);

  const [visibility, setVisibility] = useState('personal');
  const [rolePermissions, setRolePermissions] = useState([]);

  const isGoogleSheet = selectedConnection?.id === 'gsheet';
  const isExcel = selectedConnection?.id === 'excel';

  const initialHost = editingConnection?.host || editingConnection?.database || editingConnection?.url || '';

  const [phase, setPhase] = useState('form');
  const [ingestionConnectionId, setIngestionConnectionId] = useState(null);
  const [ingestionSummary, setIngestionSummary] = useState('');

  const [excelEntryMode, setExcelEntryMode] = useState(() =>
    editingConnection && looksLikeHttpUrl(initialHost) ? 'url' : 'upload'
  );

  const [formData, setFormData] = useState({
    connectionName: editingConnection?.connectionName || '',
    url: initialHost,
    gid: editingConnection?.gid || '',
  });
  const [excelFile, setExcelFile] = useState(null);

  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [excelFileError, setExcelFileError] = useState('');
  const [isDragActive, setIsDragActive] = useState(false);

  const [createConnection, { isLoading: isCreating }] = useCreateConnectionMutation();
  const [updateConnection, { isLoading: isUpdating }] = useUpdateConnectionMutation();

  const handleInputChange = (field, value) => {
    setFormData((prev) => ({ ...prev, [field]: value }));
    setError('');
    setSuccess('');
  };

  const handleExcelFileSelect = (file) => {
    setExcelFile(file);
    setExcelFileError('');
    if (!file) {
      return;
    }

    const ext = getExcelExt(file);
    if (!ALLOWED_EXCEL_EXTS.has(ext)) {
      setExcelFileError('Unsupported file type. Only .csv and .xlsx are allowed.');
      return;
    }

    if (ext === 'csv' && file.size > MAX_CSV_SIZE_BYTES) {
      setExcelFileError('CSV is too large. Max size is 50MB.');
      return;
    }
    if (ext === 'xlsx' && file.size > MAX_XLSX_SIZE_BYTES) {
      setExcelFileError('XLSX is too large. Size must be strictly under 20MB.');
    }
  };

  const validateForm = () => {
    if (!formData.connectionName.trim()) {
      setError('Please enter a connection name');
      return false;
    }

    if (isGoogleSheet) {
      if (!isValidGoogleSheetUrl(formData.url.trim())) {
        setError('Please enter a valid Google Sheets URL');
        return false;
      }
      return true;
    }

    if (isExcel) {
      if (excelEntryMode === 'url') {
        if (!isValidPublicExcelFileUrl(formData.url.trim())) {
          setError('Enter a public https URL to a .csv or .xlsx file.');
          return false;
        }
        return true;
      }

      if (!excelFile && !editingConnection) {
        setError('Please upload a CSV/XLSX file or switch to public file link.');
        return false;
      }

      if (excelFile) {
        const ext = getExcelExt(excelFile);
        if (!ALLOWED_EXCEL_EXTS.has(ext)) {
          setError('Unsupported file type. Only .csv and .xlsx are allowed.');
          return false;
        }
      }

      if (excelFileError) {
        setError(excelFileError);
        return false;
      }

      return true;
    }

    return true;
  };

  const lastPayloadRef = useRef(null);

  const handleSave = async () => {
    if (!validateForm()) return;

    const basePayload = {
      type: selectedConnection?.id,
      connectionName: formData.connectionName.trim(),
    };

    try {
      let savedConnection = null;
      let payload = null;

      if (isExcel) {
        let fileUrl = null;

        if (excelEntryMode === 'url') {
          fileUrl = formData.url.trim();
        } else if (excelFile) {
          const uploadRes = await uploadExcelFileToBackend(excelFile);

          if (!uploadRes.ok) {
            let detail = `Upload failed (HTTP ${uploadRes.status})`;
            try {
              const body = await uploadRes.json();
              detail = body?.detail || body?.message || body?.error || detail;
            } catch {
              // keep fallback detail
            }
            throw new Error(detail);
          }

          const uploadJson = await uploadRes.json();
          fileUrl = uploadJson?.fileUrl ?? uploadJson?.file_url;
        } else {
          fileUrl = editingConnection?.host || editingConnection?.database || editingConnection?.url;
        }

        if (!fileUrl) {
          setError('Missing file URL. Upload a file or enter a public link.');
          return;
        }

        payload = {
          type: 'excel',
          connectionName: basePayload.connectionName,
          host: fileUrl,
          database: fileUrl,
          port: '0',
          username: '__duckdb__',
          password: '__duckdb__',
          ...(isAdminUser && !editingConnection ? { visibility, role_permissions: rolePermissions } : { role_permissions: [] }),
        };

        if (editingConnection) {
          savedConnection = await updateConnection({
            id: editingConnection.id,
            connection: payload,
          }).unwrap();
        } else {
          savedConnection = await createConnection(payload).unwrap();
        }
      } else {
        const parsedGid = parseGidFromUrl(formData.url);
        const effectiveGid = (formData.gid || parsedGid || '').trim();

        payload = {
          ...basePayload,
          host: formData.url.trim(),
          ...(effectiveGid ? { gid: effectiveGid } : {}),
          ...(isAdminUser && !editingConnection ? { visibility, role_permissions: rolePermissions } : {}),
        };

        if (editingConnection) {
          savedConnection = await updateConnection({
            id: editingConnection.id,
            connection: payload,
          }).unwrap();
        } else {
          savedConnection = await createConnection(payload).unwrap();
        }
      }

      lastPayloadRef.current = payload;

      const id = savedConnection?.id ?? editingConnection?.id;
      if (id == null) {
        setError('Connection saved but response had no id. Refresh the page and try again.');
        return;
      }

      setSuccess(`${selectedConnection?.name || 'Connection'} saved`);
      setIngestionConnectionId(id);
      setIngestionSummary(formData.connectionName.trim());
      setPhase('ingestion');
    } catch (err) {
      setError(err?.data?.detail || err?.message || 'Failed to save connection');
    }
  };

  const handleIngestionDone = () => {
    const payload = lastPayloadRef.current;
    const conn =
      ingestionConnectionId != null
        ? { id: ingestionConnectionId, ...(payload || {}) }
        : payload;

    onSave?.({
      connection: conn,
      testResult: { success: true, message: 'Connection saved and file parsed' },
      isUpdate: !!editingConnection,
      newConnectionId: ingestionConnectionId,
    });
  };

  const handleIngestionBack = () => {
    setPhase('form');
    setIngestionConnectionId(null);
  };

  if (phase === 'ingestion' && ingestionConnectionId != null) {
    return (
      <FileIngestionReview
        connectionId={ingestionConnectionId}
        savedSummary={ingestionSummary}
        onBack={handleIngestionBack}
        onDone={handleIngestionDone}
      />
    );
  }

  return (
    <div className="flex-1 bg-white">
      <div className="mx-auto p-8">
        <div className="w-full max-w-3xl">
          <div className="mb-6">
            <h2 className="text-2xl font-bold text-gray-900 mb-2">
              {editingConnection ? 'Edit' : 'Add'} {selectedConnection?.name} Connection
            </h2>
            <p className="text-sm text-gray-500">
              {isExcel
                ? 'Upload a file, paste a public CSV/XLSX link, or we will scan sheets after you save.'
                : 'Paste a shareable Google Sheet link. After save we parse metadata (not full sheet content to AI).'}
            </p>
          </div>

          {error && (
            <div className="mb-6 p-4 bg-red-50 border border-red-200 rounded-md flex items-center">
              <XCircle className="w-5 h-5 text-red-500 mr-2" />
              <span className="text-red-700">{error}</span>
            </div>
          )}

          {success && (
            <div className="mb-6 p-4 bg-green-50 border border-green-200 rounded-md flex items-center">
              <CheckCircle className="w-5 h-5 text-green-500 mr-2" />
              <span className="text-green-700">{success}</span>
            </div>
          )}

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-700 mb-2">Connection Name *</label>
            <input
              type="text"
              value={formData.connectionName}
              onChange={(e) => handleInputChange('connectionName', e.target.value)}
              className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
              placeholder={`My ${selectedConnection?.name || 'source'}`}
            />
          </div>

          {isGoogleSheet ? (
            <div className="mb-6">
              <label className="block text-sm font-medium text-gray-700 mb-2">Google Sheets URL *</label>
              <div className="relative">
                <LinkIcon className="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" />
                <input
                  type="url"
                  value={formData.url}
                  onChange={(e) => handleInputChange('url', e.target.value)}
                  className="w-full pl-10 pr-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="https://docs.google.com/spreadsheets/d/..."
                />
              </div>
              <p className="text-xs text-gray-500 mt-2">Sheet must be shared so the backend can export it.</p>

              <div className="mt-4">
                <label className="block text-sm font-medium text-gray-700 mb-2">Optional GID (sheet tab)</label>
                <input
                  type="text"
                  value={formData.gid}
                  onChange={(e) => handleInputChange('gid', e.target.value)}
                  placeholder="e.g. 0"
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
                <p className="text-xs text-gray-500 mt-1">If blank, we read `gid` from the URL when present.</p>
              </div>
            </div>
          ) : (
            <div className="mb-6">
              <div className="flex rounded-lg border border-gray-200 p-1 mb-4 bg-gray-50 w-fit">
                <button
                  type="button"
                  onClick={() => {
                    setExcelEntryMode('upload');
                    setError('');
                  }}
                  className={`px-4 py-1.5 text-sm rounded-md ${
                    excelEntryMode === 'upload' ? 'bg-white shadow text-gray-900' : 'text-gray-600'
                  }`}
                >
                  Upload file
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setExcelEntryMode('url');
                    setExcelFile(null);
                    setError('');
                  }}
                  className={`px-4 py-1.5 text-sm rounded-md ${
                    excelEntryMode === 'url' ? 'bg-white shadow text-gray-900' : 'text-gray-600'
                  }`}
                >
                  Public file link
                </button>
              </div>

              {excelEntryMode === 'url' ? (
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-2">Public CSV or XLSX URL *</label>
                  <div className="relative">
                    <LinkIcon className="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" />
                    <input
                      type="url"
                      value={formData.url}
                      onChange={(e) => handleInputChange('url', e.target.value)}
                      className="w-full pl-10 pr-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                      placeholder="https://example.com/data.csv"
                    />
                  </div>
                  <p className="text-xs text-gray-500 mt-2">Must be reachable by the backend (often a public HTTPS link).</p>
                </div>
              ) : (
                <>
                  <label className="block text-sm font-medium text-gray-700 mb-2">Upload Excel/CSV file *</label>

                  <div
                    className={`border-2 border-dashed rounded-lg p-4 text-sm cursor-pointer transition-colors ${
                      isDragActive
                        ? 'border-blue-500 bg-blue-50'
                        : 'border-gray-300 hover:border-blue-400 hover:bg-gray-50'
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
                      const file = e.dataTransfer.files?.[0] || null;
                      if (file) {
                        handleExcelFileSelect(file);
                      }
                    }}
                    onClick={() => {
                      const input = document.getElementById('excel-file-input');
                      if (input) input.click();
                    }}
                  >
                    <div className="flex flex-col items-center justify-center text-center space-y-2">
                      <div className="w-9 h-9 rounded-full bg-blue-50 flex items-center justify-center">
                        <Upload className="w-4 h-4 text-blue-600" />
                      </div>
                      <div>
                        <p className="text-sm font-medium text-gray-900">Click to upload or drag & drop</p>
                        <p className="text-xs text-gray-500">Excel (.xlsx) or CSV (.csv) files</p>
                      </div>
                    </div>
                  </div>

                  <input
                    id="excel-file-input"
                    type="file"
                    accept=".xlsx,.csv"
                    className="hidden"
                    onChange={(e) => {
                      const f = e.target.files?.[0] || null;
                      handleExcelFileSelect(f);
                    }}
                  />

                  {excelFile && (
                    <p className="mt-2 text-xs text-gray-600">
                      Selected: <span className="font-medium">{excelFile.name}</span> (
                      {(excelFile.size / (1024 * 1024)).toFixed(2)} MB)
                    </p>
                  )}

                  {excelFileError && (
                    <p className="mt-2 text-xs text-amber-700 flex items-center gap-1">
                      <AlertTriangle className="w-3 h-3" />
                      {excelFileError}
                    </p>
                  )}

                  <p className="text-xs text-gray-500 mt-2">
                    Allowed: .xlsx, .csv. Limits: CSV up to 50MB, XLSX strictly under 20MB.
                  </p>
                </>
              )}
            </div>
          )}

          {isAdminUser && !editingConnection && (
            <div className="mb-6 p-4 border border-gray-200 rounded-lg bg-gray-50">
              <ConnectionSharingFields
                visibility={visibility}
                rolePermissions={rolePermissions}
                onVisibilityChange={setVisibility}
                onRolePermissionsChange={setRolePermissions}
              />
            </div>
          )}

          <div className="flex justify-between">
            <button
              onClick={onBack}
              className="flex items-center px-4 py-2 text-gray-600 hover:text-gray-800 border border-gray-300 rounded-md hover:bg-gray-50"
            >
              <ArrowLeft className="w-4 h-4 mr-2" />
              Back
            </button>
            <button
              onClick={handleSave}
              disabled={isCreating || isUpdating}
              className={`px-6 py-2 rounded-md transition-colors flex items-center ${
                isCreating || isUpdating
                  ? 'bg-gray-300 text-gray-500 cursor-not-allowed'
                  : 'bg-blue-600 text-white hover:bg-blue-700'
              }`}
            >
              {isCreating || isUpdating ? (
                <>
                  <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                  {editingConnection ? 'Updating...' : 'Saving...'}
                </>
              ) : (
                editingConnection ? 'Save & parse' : 'Save & parse'
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default FileSourceConnectionForm;
