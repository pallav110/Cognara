import React, { useState, useEffect, useMemo } from 'react';
import { ArrowLeft, Book, Loader2, CheckCircle, XCircle, Activity, Wifi, WifiOff, RefreshCw, Folder, FileText, GitBranch, Database } from 'lucide-react';
import { useCreateConnectionMutation, useUpdateConnectionMutation, useTestConnectionMutation } from '../store/api/connectionsApi';
import DashboardGenerationModal from './DashboardGenerationModal';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { useAuth } from '../contexts/AuthContext';
import ConnectionSharingFields from './ConnectionSharingFields';
import ConnectionHealthPanel from './connectionHealth/ConnectionHealthPanel';

const DbtConnectionForm = ({ selectedConnection, editingConnection, onBack, onSave, activeConnectionId = null }) => {
  const { user } = useAuth();
  const isAdminUser = useMemo(() => {
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    return roles.some((r) => ['admin', 'superadmin'].includes(String(r || '').trim().toLowerCase()));
  }, [user]);

  const [visibility, setVisibility] = useState('personal');
  const [rolePermissions, setRolePermissions] = useState([]);

  const [formData, setFormData] = useState({
    connectionName: editingConnection?.connectionName || '',
    host: editingConnection?.host || '',
    username: editingConnection?.username || '',
    password: '', // Don't populate password for security
    database: editingConnection?.database || '',
    port: editingConnection?.port?.toString() || '5432',
    // DBT specific fields
    dbtProjectPath: editingConnection?.dbtProjectPath || '',
    dbtProfilesPath: editingConnection?.dbtProfilesPath || '',
    dbtTarget: editingConnection?.dbtTarget || 'dev',
    dbtModels: editingConnection?.dbtModels || '',
    dbtSchema: editingConnection?.dbtSchema || '',
    gitRepository: editingConnection?.gitRepository || '',
    gitBranch: editingConnection?.gitBranch || 'main'
  });

  const [connectionStatus, setConnectionStatus] = useState(null);
  const [checkingStatus, setCheckingStatus] = useState(false);

  const [testResult, setTestResult] = useState(null);
  const [error, setError] = useState('');
  // RTK Query hooks
  const [createConnection, { isLoading: isCreating }] = useCreateConnectionMutation();
  const [updateConnection, { isLoading: isUpdating }] = useUpdateConnectionMutation();
  const [testConnection, { isLoading: isTestLoading }] = useTestConnectionMutation();

  // Check connection status function
  const checkConnectionStatus = async (connection) => {
    try {
      await authenticatedFetchJson(`${API_BASE_URL}/connections/${connection.id}/tables`);
      return 'connected';
    } catch (err) {
      return 'not_connected';
    }
  };

  // Check connection status when editing
  useEffect(() => {
    if (editingConnection) {
      setCheckingStatus(true);
      checkConnectionStatus(editingConnection).then(status => {
        setConnectionStatus(status);
        setCheckingStatus(false);
      }).catch(err => {
        console.error('DbtConnectionForm: Error checking status:', err);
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
    // Clear previous test results when form changes
    if (testResult) {
      setTestResult(null);
      setError('');
    }
  };

  const validateForm = () => {
    const required = ['connectionName', 'host', 'username', 'password', 'database', 'dbtProjectPath'];
    const missing = required.filter(field => !formData[field].trim());
    
    if (missing.length > 0) {
      setError(`Please fill in all required fields: ${missing.join(', ')}`);
      return false;
    }
    
    if (!formData.port || isNaN(formData.port) || parseInt(formData.port) <= 0) {
      setError('Please enter a valid port number');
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
      const result = await testConnection({
        type: 'dbt',
        ...formData
      }).unwrap();

      setTestResult({ 
        success: true, 
        message: result.message,
        tables: result.tables,
        totalTables: result.total_tables,
        databaseType: result.database_type,
        dbtModels: result.dbt_models
      });
    } catch (err) {
      setTestResult({ 
        success: false,
        message: err.data?.detail || err.error || 'Connection failed' 
      });
    }
  };

  const handleSave = async () => {
    if (!validateForm()) return;
    
    // If test hasn't been run or failed, run it first
    if (!testResult || !testResult.success) {
      await handleTest();
      if (!testResult || !testResult.success) {
        return; // Don't save if test fails
      }
    }
    
    setError('');

    try {
      const connectionData = {
        type: 'dbt',
        ...formData,
        ...(isAdminUser && !editingConnection ? { visibility, role_permissions: rolePermissions } : {}),
      };

      if (editingConnection) {
        await updateConnection({ 
          id: editingConnection.id, 
          connection: connectionData 
        }).unwrap();
        
        onSave({
          connection: formData,
          testResult: testResult,
          isUpdate: !!editingConnection
        });
      } else {
        const result = await createConnection(connectionData).unwrap();

        onSave({
          connection: formData,
          testResult: testResult,
          isUpdate: !!editingConnection,
          newConnectionId: result.id
        });
      }
    } catch (err) {
      setError(err.data?.detail || err.error || `Failed to ${editingConnection ? 'update' : 'save'} connection`);
    }
  };


  // Render status tag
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
            <Wifi className="w-3 h-3 mr-1" />
            Active & Connected
          </span>
        );
      } else {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-blue-100 text-blue-800">
            <Wifi className="w-3 h-3 mr-1" />
            Connected
          </span>
        );
      }
    } else {
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-red-100 text-red-800">
          <WifiOff className="w-3 h-3 mr-1" />
          Not Connected
        </span>
      );
    }
  };

  return (
    <div className="flex-1 bg-white">
      <div className="mx-auto p-8">
        {/* Header - Removed duplicate header section */}

        {/* Progress Bar */}
        <div className="mb-8">
          <div className="flex items-center justify-between mb-2">
            <span className="text-sm font-medium text-gray-500">Choose a connection type</span>
            <span className="text-sm font-medium text-blue-600">Provide your connection details</span>
            <span className="text-sm text-gray-500">Save your connection</span>
          </div>
          <div className="w-full bg-gray-200 rounded-full h-2">
            <div className="bg-blue-600 h-2 rounded-full" style={{ width: '66%' }}></div>
          </div>
        </div>

        {editingConnection?.id && (
          <div className="mb-6">
            <ConnectionHealthPanel connectionId={editingConnection.id} />
          </div>
        )}

        {/* Error Display */}
        {error && (
          <div className="mb-6 p-4 bg-red-50 border border-red-200 rounded-lg">
            <div className="flex items-center">
              <XCircle className="w-5 h-5 text-red-500 mr-2" />
              <span className="text-red-700">{error}</span>
            </div>
          </div>
        )}

        {/* Test Result Display */}
        {testResult && (
          <div className={`mb-6 p-4 border rounded-lg ${
            testResult.success 
              ? 'bg-green-50 border-green-200' 
              : 'bg-red-50 border-red-200'
          }`}>
            <div className="flex items-center">
              {testResult.success ? (
                <CheckCircle className="w-5 h-5 text-green-500 mr-2" />
              ) : (
                <XCircle className="w-5 h-5 text-red-500 mr-2" />
              )}
              <span className={testResult.success ? 'text-green-700' : 'text-red-700'}>
                {testResult.message}
              </span>
            </div>
            {testResult.success && testResult.tables && (
              <div className="mt-2 text-sm text-green-600">
                Found {testResult.totalTables} tables/models
              </div>
            )}
          </div>
        )}

        {/* Form */}
        <div className="bg-white border border-gray-200 rounded-lg p-6">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            {/* Basic Connection Info */}
            <div className="space-y-4">
              <h3 className="text-lg font-semibold text-gray-800 flex items-center">
                <Database className="w-5 h-5 mr-2" />
                Database Connection
              </h3>
              
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Connection Name *
                </label>
                <input
                  type="text"
                  value={formData.connectionName}
                  onChange={(e) => handleInputChange('connectionName', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="My DBT Connection"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Host *
                </label>
                <input
                  type="text"
                  value={formData.host}
                  onChange={(e) => handleInputChange('host', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="localhost"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Port *
                </label>
                <input
                  type="number"
                  value={formData.port}
                  onChange={(e) => handleInputChange('port', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="5432"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Database *
                </label>
                <input
                  type="text"
                  value={formData.database}
                  onChange={(e) => handleInputChange('database', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="my_database"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Username *
                </label>
                <input
                  type="text"
                  value={formData.username}
                  onChange={(e) => handleInputChange('username', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="username"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Password *
                </label>
                <input
                  type="password"
                  value={formData.password}
                  onChange={(e) => handleInputChange('password', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="••••••••"
                />
              </div>
            </div>

            {/* DBT Configuration */}
            <div className="space-y-4">
              <h3 className="text-lg font-semibold text-gray-800 flex items-center">
                <FileText className="w-5 h-5 mr-2" />
                DBT Configuration
              </h3>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  DBT Project Path *
                </label>
                <input
                  type="text"
                  value={formData.dbtProjectPath}
                  onChange={(e) => handleInputChange('dbtProjectPath', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="/path/to/dbt/project"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  DBT Profiles Path
                </label>
                <input
                  type="text"
                  value={formData.dbtProfilesPath}
                  onChange={(e) => handleInputChange('dbtProfilesPath', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="/path/to/dbt/profiles.yml"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  DBT Target
                </label>
                <select
                  value={formData.dbtTarget}
                  onChange={(e) => handleInputChange('dbtTarget', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  <option value="dev">dev</option>
                  <option value="prod">prod</option>
                  <option value="staging">staging</option>
                  <option value="test">test</option>
                </select>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  DBT Schema
                </label>
                <input
                  type="text"
                  value={formData.dbtSchema}
                  onChange={(e) => handleInputChange('dbtSchema', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="dbt_schema"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Git Repository
                </label>
                <input
                  type="text"
                  value={formData.gitRepository}
                  onChange={(e) => handleInputChange('gitRepository', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="https://github.com/user/dbt-project"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Git Branch
                </label>
                <input
                  type="text"
                  value={formData.gitBranch}
                  onChange={(e) => handleInputChange('gitBranch', e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="main"
                />
              </div>
            </div>
          </div>

          {isAdminUser && !editingConnection && (
            <div className="mt-6 p-4 border border-gray-200 rounded-lg bg-gray-50">
              <ConnectionSharingFields
                visibility={visibility}
                rolePermissions={rolePermissions}
                onVisibilityChange={setVisibility}
                onRolePermissionsChange={setRolePermissions}
              />
            </div>
          )}

          {/* Action Buttons */}
          <div className="flex justify-end space-x-4 mt-8 pt-6 border-t border-gray-200">
            <button
              onClick={handleTest}
              disabled={isTestLoading}
              className="px-4 py-2 border border-gray-300 text-gray-700 rounded-md hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed flex items-center"
            >
              {isTestLoading ? (
                <Loader2 className="w-4 h-4 mr-2 animate-spin" />
              ) : (
                <Activity className="w-4 h-4 mr-2" />
              )}
              Test Connection
            </button>
            
            <button
              onClick={handleSave}
              disabled={isCreating || isUpdating}
              className="px-6 py-2 bg-blue-600 text-white rounded-md hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed flex items-center"
            >
              {isCreating || isUpdating ? (
                <Loader2 className="w-4 h-4 mr-2 animate-spin" />
              ) : (
                <Book className="w-4 h-4 mr-2" />
              )}
              {editingConnection ? 'Update' : 'Save'} Connection
            </button>
          </div>
        </div>

      </div>
    </div>
  );
};

export default DbtConnectionForm; 