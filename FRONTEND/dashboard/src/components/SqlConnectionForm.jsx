import React, { useState, useEffect, useMemo } from 'react';
import { ArrowLeft, Book, Loader2, CheckCircle, XCircle, Activity, Wifi, WifiOff, RefreshCw } from 'lucide-react';
import { useCreateConnectionMutation, useUpdateConnectionMutation, useTestConnectionMutation } from '../store/api/connectionsApi';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { useAuth } from '../contexts/AuthContext';
import ConnectionSharingFields from './ConnectionSharingFields';
import ConnectionHealthPanel from './connectionHealth/ConnectionHealthPanel';
import MetaKBSyncPanel from './metakb/MetaKBSyncPanel';
import {
  isMongoConnectionType,
  isMongoUri,
  resolveMongoConnectionPort,
} from '../utils/mongoConnection';

const SqlConnectionForm = ({ selectedConnection, editingConnection, onBack, onSave, activeConnectionId = null }) => {
  const { user } = useAuth();
  const isAdminUser = useMemo(() => {
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    return roles.some((r) => ['admin', 'superadmin'].includes(String(r || '').trim().toLowerCase()));
  }, [user]);

  const dbType = editingConnection?.type || selectedConnection?.id || 'postgresql';
  const isMongo = isMongoConnectionType(dbType);

  const [visibility, setVisibility] = useState('personal');
  const [rolePermissions, setRolePermissions] = useState([]);

  const initialPort = () => {
    if (isMongoConnectionType(dbType)) {
      return resolveMongoConnectionPort(
        { ...editingConnection, type: dbType },
        editingConnection?.host,
      ) || '27017';
    }
    return editingConnection?.port?.toString() || getDefaultPort(dbType);
  };

  const [formData, setFormData] = useState({
    connectionName: editingConnection?.connectionName || '',
    host: editingConnection?.host || '',
    username: editingConnection?.username || '',
    password: '', // Don't populate password for security
    database: editingConnection?.database || '',
    port: initialPort(),
    schemaName: isMongo
      ? (editingConnection?.schema_name || editingConnection?.schemaName || '')
      : (editingConnection?.schema_name || editingConnection?.schemaName || 'default'),
    ssl_mode: editingConnection?.ssl_mode || 'prefer',
    is_read_only: editingConnection?.is_read_only != null
      ? Boolean(editingConnection.is_read_only)
      : true,
    statement_timeout_ms: editingConnection?.statement_timeout_ms != null
      ? String(editingConnection.statement_timeout_ms)
      : '30000',
  });

  const [connectionStatus, setConnectionStatus] = useState(null);
  const [checkingStatus, setCheckingStatus] = useState(false);
  const hostIsUri = isMongo && isMongoUri(formData.host);

  function getDefaultPort(type) {
    switch (type) {
      case 'postgresql':
        return '5432';
      case 'mysql':
        return '3306';
      case 'mongodb':
        return '27017';
      case 'dbt':
        return '5432';
      default:
        return '5432';
    }
  }

  const [testResult, setTestResult] = useState(null);
  const [error, setError] = useState('');
  const [createConnection, { isLoading: isCreating }] = useCreateConnectionMutation();
  const [updateConnection, { isLoading: isUpdating }] = useUpdateConnectionMutation();
  const [testConnection, { isLoading: isTestLoading }] = useTestConnectionMutation();

  const checkConnectionStatus = async (connection) => {
    try {
      await authenticatedFetchJson(`${API_BASE_URL}/connections/${connection.id}/tables`);
      return 'connected';
    } catch (err) {
      return 'not_connected';
    }
  };

  useEffect(() => {
    if (!editingConnection?.id && !editingConnection?.type) return;
    const resolvedType = editingConnection?.type || selectedConnection?.id || dbType;
    const mongo = isMongoConnectionType(resolvedType);
    setFormData((prev) => ({
      ...prev,
      connectionName: editingConnection.connectionName ?? prev.connectionName,
      host: editingConnection.host ?? prev.host,
      username: editingConnection.username ?? prev.username,
      database: editingConnection.database ?? prev.database,
      port: mongo
        ? (resolveMongoConnectionPort(
          { ...editingConnection, type: resolvedType },
          editingConnection.host ?? prev.host,
        ) || '27017')
        : (editingConnection.port?.toString() || prev.port || getDefaultPort(resolvedType)),
      schemaName: mongo
        ? (editingConnection.schema_name || editingConnection.schemaName || '')
        : (editingConnection.schema_name || editingConnection.schemaName || prev.schemaName || 'default'),
      ssl_mode: editingConnection.ssl_mode ?? prev.ssl_mode,
      is_read_only: editingConnection.is_read_only != null
        ? Boolean(editingConnection.is_read_only)
        : prev.is_read_only,
      statement_timeout_ms: editingConnection.statement_timeout_ms != null
        ? String(editingConnection.statement_timeout_ms)
        : prev.statement_timeout_ms,
    }));
  }, [editingConnection?.id, editingConnection?.type, editingConnection?.host, editingConnection?.port, selectedConnection?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (editingConnection) {
      setCheckingStatus(true);
      checkConnectionStatus(editingConnection).then(status => {
        setConnectionStatus(status);
        setCheckingStatus(false);
      }).catch(err => {
        console.error('SqlConnectionForm: Error checking status:', err);
        setConnectionStatus('not_connected');
        setCheckingStatus(false);
      });
    }
  }, [editingConnection]);

  const handleInputChange = (field, value) => {
    setFormData(prev => ({
      ...prev,
      [field]: value
    }));
    if (testResult) {
      setTestResult(null);
      setError('');
    }
  };

  const buildPayload = () => {
    const port = hostIsUri
      ? (formData.port?.trim() || '27017')
      : formData.port;
    return {
      type: dbType,
      connectionName: formData.connectionName.trim(),
      host: formData.host.trim(),
      port: String(port || getDefaultPort(dbType)),
      database: formData.database.trim(),
      username: formData.username.trim(),
      password: formData.password,
      schemaName: isMongo ? '' : (formData.schemaName?.trim() || 'default'),
      ssl_mode: formData.ssl_mode || 'prefer',
      is_read_only: Boolean(formData.is_read_only),
      statement_timeout_ms: Number(formData.statement_timeout_ms) || 30000,
      ...(isAdminUser && !editingConnection ? { visibility, role_permissions: rolePermissions } : {}),
    };
  };

  const validateForm = () => {
    if (!formData.connectionName.trim()) {
      setError('Please fill in all required fields: connectionName');
      return false;
    }
    if (!formData.host.trim()) {
      setError('Please fill in all required fields: host');
      return false;
    }
    if (!formData.database.trim()) {
      setError('Please fill in all required fields: database');
      return false;
    }

    if (isMongo) {
      // Local Docker often has no auth; Atlas needs username/password.
      if (!hostIsUri) {
        if (!formData.port || isNaN(formData.port) || parseInt(formData.port, 10) <= 0) {
          setError('Please enter a valid port number (default 27017)');
          return false;
        }
      }
    } else {
      const required = ['username', 'password'];
      const missing = required.filter(field => !formData[field].trim());
      if (missing.length > 0) {
        setError(`Please fill in all required fields: ${missing.join(', ')}`);
        return false;
      }
      if (!formData.port || isNaN(formData.port) || parseInt(formData.port, 10) <= 0) {
        setError('Please enter a valid port number');
        return false;
      }
    }

    const timeout = Number(formData.statement_timeout_ms);
    if (formData.statement_timeout_ms !== '' && (Number.isNaN(timeout) || timeout < 0)) {
      setError('Statement timeout must be a non-negative number (ms)');
      return false;
    }

    setError('');
    return true;
  };

  const handleTest = async () => {
    if (!validateForm()) return;

    setTestResult(null);
    setError('');

    try {
      const result = await testConnection(buildPayload()).unwrap();

      setTestResult({
        success: true,
        message: result.message,
        tables: result.tables,
        totalTables: result.total_tables,
        databaseType: result.database_type
      });
      return true;
    } catch (err) {
      const detail = err.data?.detail || err.error || 'Connection failed';
      const authHint = isMongo && /auth|credential|password|unauthorized/i.test(String(detail))
        ? ' Check username/password (required for Atlas; leave empty for local no-auth Docker).'
        : '';
      setTestResult({
        success: false,
        message: `${detail}${authHint}`
      });
      return false;
    }
  };

  const handleSave = async () => {
    if (!validateForm()) return;

    let ok = testResult?.success;
    if (!ok) {
      ok = await handleTest();
      if (!ok) return;
    }

    setError('');

    try {
      const connectionData = buildPayload();

      if (editingConnection) {
        await updateConnection({
          id: editingConnection.id,
          connection: connectionData
        }).unwrap();

        onSave({
          connection: formData,
          testResult: testResult,
          isUpdate: true,
          newConnectionId: editingConnection.id
        });
      } else {
        const result = await createConnection(connectionData).unwrap();

        onSave({
          connection: formData,
          testResult: testResult,
          isUpdate: false,
          newConnectionId: result.id
        });
      }
    } catch (err) {
      setError(err.data?.detail || err.error || `Failed to ${editingConnection ? 'update' : 'save'} connection`);
    }
  };

  const getStatusTag = () => {
    if (checkingStatus) {
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-gray-100 text-gray-800">
          <RefreshCw className="w-3 h-3 mr-1 animate-spin" />
          Checking...
        </span>
      );
    }

    const isActive = activeConnectionId === editingConnection?.id;

    if (connectionStatus === 'connected') {
      if (isActive) {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-green-100 text-green-800">
            <Activity className="w-3 h-3 mr-1" />
            Active
          </span>
        );
      }
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-blue-100 text-blue-800">
          <Wifi className="w-3 h-3 mr-1" />
          Connected
        </span>
      );
    }

    if (connectionStatus === 'not_connected') {
      if (isActive) {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-red-100 text-red-800">
            <Activity className="w-3 h-3 mr-1" />
            Active (Disconnected)
          </span>
        );
      }
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-red-100 text-red-800">
          <WifiOff className="w-3 h-3 mr-1" />
          Not Connected
        </span>
      );
    }

    if (editingConnection) {
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-gray-100 text-gray-800">
          <RefreshCw className="w-3 h-3 mr-1 animate-spin" />
          Checking...
        </span>
      );
    }

    return null;
  };

  return (
    <div className="flex-1 bg-[#11131A] text-white">
      <div className="mx-auto p-8">
        <div className="mb-8">
          <div className="flex items-center justify-between mb-2">
            <span className="text-sm font-medium text-gray-300">Choose a connection type</span>
            <span className="text-sm font-medium text-blue-300">Provide your connection details</span>
            <span className="text-sm text-gray-500">Save your connection</span>
          </div>
          <div className="w-full bg-white/10 rounded-full h-2">
            <div className="bg-blue-600 h-2 rounded-full" style={{ width: '66%' }}></div>
          </div>
        </div>

        <div className="w-full max-w-4xl">
          <div className="mb-6">
            <h2 className="text-2xl font-bold text-white mb-2">
              {editingConnection ? 'Edit' : 'Add'} {selectedConnection?.name || 'Database'} Connection
            </h2>
            <a href="#" className="flex items-center text-blue-300 hover:text-blue-200 text-sm">
              <Book className="w-4 h-4 mr-2" />
              Read the {selectedConnection?.name || 'Database'} Docs
            </a>
            {getStatusTag()}
          </div>

          {editingConnection?.id && (
            <div className="mb-6 space-y-4">
              <ConnectionHealthPanel connectionId={editingConnection.id} />
              <MetaKBSyncPanel
                connectionId={editingConnection.id}
                connectionType={editingConnection.type || dbType}
              />
            </div>
          )}

          {error && (
            <div className="mb-6 p-4 bg-red-500/15 border border-red-400/30 rounded-md">
              <div className="flex items-center">
                <XCircle className="w-5 h-5 text-red-500 mr-2" />
                <span className="text-red-200">{error}</span>
              </div>
            </div>
          )}

          {testResult && (
            <div className={`mb-6 p-4 rounded-md ${
              testResult.success
                ? 'bg-emerald-500/15 border border-emerald-400/30'
                : 'bg-red-500/15 border border-red-400/30'
            }`}>
              <div className="flex items-center">
                {testResult.success ? (
                  <CheckCircle className="w-5 h-5 text-green-500 mr-2" />
                ) : (
                  <XCircle className="w-5 h-5 text-red-500 mr-2" />
                )}
                <span className={testResult.success ? 'text-emerald-200' : 'text-red-200'}>
                  {testResult.message}
                </span>
              </div>
            </div>
          )}

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Connection Name *
            </label>
            <input
              type="text"
              value={formData.connectionName}
              onChange={(e) => handleInputChange('connectionName', e.target.value)}
              className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
              placeholder="Enter connection name"
            />
            <p className="text-sm text-gray-400 mt-1">
              How this connection is identified in Sparx AI Dashboard
            </p>
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Host *
            </label>
            <input
              type="text"
              value={formData.host}
              onChange={(e) => handleInputChange('host', e.target.value)}
              className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
              placeholder={isMongo
                ? '127.0.0.1 or mongodb://… / mongodb+srv://…'
                : 'localhost or your database host'}
            />
            {isMongo && (
              <p className="text-sm text-gray-400 mt-1">
                Hostname (use port below) or full URI. Port is ignored when host is a URI.
              </p>
            )}
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Port {isMongo && hostIsUri ? '(ignored for URI)' : '*'}
            </label>
            <input
              type="text"
              value={formData.port}
              onChange={(e) => handleInputChange('port', e.target.value)}
              disabled={hostIsUri}
              className={`w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500 ${hostIsUri ? 'opacity-50 cursor-not-allowed' : ''}`}
              placeholder={isMongo ? '27017' : '5432'}
            />
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Database *
            </label>
            <input
              type="text"
              value={formData.database}
              onChange={(e) => handleInputChange('database', e.target.value)}
              className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
              placeholder={isMongo ? 'e.g. proactive_pilot' : 'Enter database name'}
            />
            {isMongo && (
              <p className="text-sm text-gray-400 mt-1">
                MongoDB database name (collections are discovered after connect)
              </p>
            )}
          </div>

          {/* Schema — relational only */}
          {!isMongo && (
            <div className="mb-6">
              <label className="block text-sm font-medium text-gray-300 mb-2">
                Schema
              </label>
              <input
                type="text"
                value={formData.schemaName}
                onChange={(e) => handleInputChange('schemaName', e.target.value)}
                className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
                placeholder="default"
              />
              <p className="text-sm text-gray-400 mt-1">
                Leave blank to use the default schema
              </p>
            </div>
          )}

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Username {isMongo ? '' : '*'}
            </label>
            <input
              type="text"
              value={formData.username}
              onChange={(e) => handleInputChange('username', e.target.value)}
              className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
              placeholder={isMongo ? 'Optional for local no-auth Docker' : 'Enter username'}
            />
            {isMongo && (
              <p className="text-sm text-gray-400 mt-1">
                Auth against the admin database by default. Use a user with read access to this DB.
              </p>
            )}
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Password {isMongo ? '' : '*'}
            </label>
            <input
              type="password"
              value={formData.password}
              onChange={(e) => handleInputChange('password', e.target.value)}
              className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
              placeholder={isMongo ? 'Optional for local; required for Atlas' : 'Enter password'}
            />
          </div>

          <div className="mb-6 grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">
                SSL mode
              </label>
              <select
                value={formData.ssl_mode}
                onChange={(e) => handleInputChange('ssl_mode', e.target.value)}
                className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
              >
                <option value="prefer">prefer</option>
                <option value="require">require</option>
                {!isMongo && <option value="disable">disable</option>}
                {!isMongo && <option value="verify-ca">verify-ca</option>}
                {!isMongo && <option value="verify-full">verify-full</option>}
              </select>
              {isMongo && (
                <p className="text-sm text-gray-400 mt-1">Use require for Atlas TLS.</p>
              )}
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">
                Statement timeout (ms)
              </label>
              <input
                type="text"
                value={formData.statement_timeout_ms}
                onChange={(e) => handleInputChange('statement_timeout_ms', e.target.value)}
                className="w-full px-3 py-2 border border-white/10 bg-[#1B1C21] text-white rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
                placeholder="30000"
              />
              {isMongo && (
                <p className="text-sm text-gray-400 mt-1">Maps to aggregation maxTimeMS in chat.</p>
              )}
            </div>
          </div>

          <div className="mb-8">
            <label className="flex items-center gap-2 text-sm text-gray-300 cursor-pointer">
              <input
                type="checkbox"
                checked={Boolean(formData.is_read_only)}
                onChange={(e) => handleInputChange('is_read_only', e.target.checked)}
                className="rounded border-white/20 bg-[#1B1C21] text-blue-500 focus:ring-blue-500"
              />
              Read-only connection (recommended)
            </label>
          </div>

          {isAdminUser && !editingConnection && (
            <div className="mb-6 p-4 border border-white/10 bg-[#1B1C21] rounded-md">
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
              className="flex items-center px-4 py-2 text-gray-300 hover:text-white border border-white/10 rounded-md hover:bg-white/10"
            >
              <ArrowLeft className="w-4 h-4 mr-2" />
              Back
            </button>
            <div className="flex gap-3">
              <button
                onClick={handleTest}
                disabled={isTestLoading || isCreating || isUpdating}
                className={`px-6 py-2 rounded-md transition-colors flex items-center ${
                  isTestLoading || isCreating || isUpdating
                    ? 'bg-white/10 text-gray-500 cursor-not-allowed border border-white/10'
                    : 'bg-blue-500/20 text-blue-200 border border-blue-400/40 hover:bg-blue-500/30'
                }`}
              >
                {isTestLoading ? (
                  <>
                    <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                    Testing...
                  </>
                ) : (
                  'Test'
                )}
              </button>
              <button
                onClick={handleSave}
                disabled={isTestLoading || isCreating || isUpdating || !testResult?.success}
                className={`px-6 py-2 rounded-md transition-colors flex items-center ${
                  isTestLoading || isCreating || isUpdating || !testResult?.success
                    ? 'bg-white/10 text-gray-500 cursor-not-allowed border border-white/10'
                    : 'bg-emerald-500/25 text-emerald-200 border border-emerald-400/40 hover:bg-emerald-500/35'
                }`}
              >
                {isCreating || isUpdating ? (
                  <>
                    <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                    {editingConnection ? 'Updating...' : 'Saving...'}
                  </>
                ) : (
                  editingConnection ? 'Update' : 'Save'
                )}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};

export default SqlConnectionForm;
