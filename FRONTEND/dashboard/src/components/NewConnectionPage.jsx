import React, { useState, useEffect } from 'react';
import { useParams, useOutletContext, useNavigate } from 'react-router-dom';
import { ArrowLeft, Database, Cloud, Server, FileText, Activity, Wifi, WifiOff, RefreshCw } from 'lucide-react';
import postgresqlIcon from '../assets/connections/postgresql.svg';
import SqlConnectionForm from './SqlConnectionForm';
import DbtConnectionForm from './DbtConnectionForm';
import ShopifyConnect from './ShopifyConnect';
import FileSourceConnectionForm from './FileSourceConnectionForm';
import DocumentConnectionForm from './DocumentConnectionForm';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { isDocumentIngestComplete } from '../utils/documentConnection';
import { useAuth } from '../contexts/AuthContext';
import { useOnboarding } from '../context/OnboardingContext';
import { isMongoConnectionType } from '../utils/mongoConnection';

const NewConnectionPage = ({ editingConnection: editingConnectionProp, onBack: onBackProp, activeConnectionId: activeConnectionIdProp }) => {
  const { connectionId } = useParams();
  const context = useOutletContext();
  const navigate = useNavigate();
  const { user } = useAuth();
  const { openOnboardingModal } = useOnboarding();
  const { activeConnectionId: contextActiveConnectionId, setActiveConnectionId, onBack: contextOnBack } = context || {};
  
  const [fetchedEditing, setFetchedEditing] = useState(null);
  const editingConnection = editingConnectionProp
    || fetchedEditing
    || (connectionId ? { id: parseInt(connectionId, 10) } : null);
  const activeConnectionId = activeConnectionIdProp || contextActiveConnectionId;
  const onBack = onBackProp || contextOnBack;
  const [selectedConnection, setSelectedConnection] = useState(null);
  const [currentStep, setCurrentStep] = useState(editingConnection ? 2 : 1); // 1: select type, 2: form
  const [connectionStatus, setConnectionStatus] = useState(null);
  const [checkingStatus, setCheckingStatus] = useState(false);

  useEffect(() => {
    if (editingConnectionProp?.type || !connectionId) return undefined;
    let cancelled = false;
    (async () => {
      try {
        const data = await authenticatedFetchJson(`${API_BASE_URL}/connections/${connectionId}`);
        if (!cancelled && data) setFetchedEditing(data);
      } catch {
        // keep id-only stub
      }
    })();
    return () => { cancelled = true; };
  }, [connectionId, editingConnectionProp]);

  const connectionTypes = [
    {
      id: 'postgresql',
      name: 'PostgreSQL',
      icon: Database,
      iconSrc: postgresqlIcon,
      iconBg: 'bg-blue-50',
      iconText: 'text-blue-600',
      description: 'Open source relational database',
      isAvailable: true
    },
    
    {
      id: 'mysql',
      name: 'MySQL',
      icon: Server,
      iconBg: 'bg-orange-50',
      iconText: 'text-orange-600',
      description: 'Popular relational database',
      isAvailable: true
    },
    {
      id: 'mongodb',
      name: 'MongoDB',
      icon: Database,
      iconBg: 'bg-green-50',
      iconText: 'text-green-600',
      description: 'NoSQL document database',
      isAvailable: true
    },
    {
      id: 'shopify',
      name: 'Shopify',
      icon: Cloud,
      iconBg: 'bg-emerald-50',
      iconText: 'text-emerald-600',
      description: 'Connect your Shopify shop via OAuth',
      isAvailable: true
    },
    {
      id: 'excel',
      name: 'Excel / CSV',
      icon: FileText,
      iconBg: 'bg-emerald-50',
      iconText: 'text-emerald-600',
      description: 'Upload Excel/CSV here (then query in chat)',
      isAvailable: true
    },
    {
      id: 'document',
      name: 'Document',
      icon: FileText,
      iconBg: 'bg-violet-50',
      iconText: 'text-violet-600',
      description: 'Upload PDF/DOCX/XLSX, parse, then ask questions',
      isAvailable: true
    },
    {
      id: 'gsheet',
      name: 'Google Sheets',
      icon: Cloud,
      iconBg: 'bg-green-50',
      iconText: 'text-green-600',
      description: 'Query data directly from Google Sheets',
      isAvailable: true
    },
    {
      id: 'sqlserver',
      name: 'SQL Server',
      icon: Server,
      iconBg: 'bg-indigo-50',
      iconText: 'text-indigo-600',
      description: 'Enterprise relational database',
      isAvailable: false
    },
    {
      id: 'bigquery',
      name: 'BigQuery',
      icon: Cloud,
      iconBg: 'bg-yellow-50',
      iconText: 'text-yellow-600',
      description: 'Google cloud data warehouse',
      isAvailable: false
    },
    {
      id: 'snowflake',
      name: 'Snowflake',
      icon: Cloud,
      iconBg: 'bg-sky-50',
      iconText: 'text-sky-600',
      description: 'Cloud data platform',
      isAvailable: false
    },
    {
      id: 'redshift',
      name: 'Redshift',
      icon: Cloud,
      iconBg: 'bg-red-50',
      iconText: 'text-red-600',
      description: 'AWS data warehouse',
      isAvailable: false
    },
    {
      id: 'mariadb',
      name: 'MariaDB',
      icon: Server,
      iconBg: 'bg-teal-50',
      iconText: 'text-teal-600',
      description: 'MySQL-compatible database',
      isAvailable: false
    },
    {
      id: 'oracle',
      name: 'Oracle',
      icon: Database,
      iconBg: 'bg-rose-50',
      iconText: 'text-rose-600',
      description: 'Enterprise database system',
      isAvailable: false
    },
    {
      id: 'databricks',
      name: 'Databricks',
      icon: Cloud,
      iconBg: 'bg-orange-50',
      iconText: 'text-orange-600',
      description: 'Lakehouse platform',
      isAvailable: false
    },
    {
      id: 'clickhouse',
      name: 'ClickHouse',
      icon: Database,
      iconBg: 'bg-gray-50',
      iconText: 'text-gray-600',
      description: 'Column-oriented database',
      isAvailable: false
    },
    {
      id: 'sqlanywhere',
      name: 'SQL Anywhere',
      icon: Server,
      iconBg: 'bg-slate-50',
      iconText: 'text-slate-600',
      description: 'SAP SQL database',
      isAvailable: false
    },
    {
      id: 'athena',
      name: 'Athena',
      icon: Cloud,
      iconBg: 'bg-amber-50',
      iconText: 'text-amber-600',
      description: 'AWS serverless query service',
      isAvailable: false
    },
    {
      id: 'dbt',
      name: 'Data Build Tool (DBT)',
      icon: FileText,
      iconBg: 'bg-purple-50',
      iconText: 'text-purple-600',
      description: 'Transform data in your warehouse',
      isAvailable: false
    }
  ];

  const handleConnectionSelect = (connection) => {
    setSelectedConnection(connection);
  };

  // Check connection status function
  const checkConnectionStatus = async (connection) => {
    if (String(connection?.type || '').toLowerCase() === 'document') {
      // The ingest status is authoritative. `isConnected` is the SQL pool /
      // refresh flag, and the refresh path writes the same column for a
      // document connection -- so a failed ingest could still read as
      // connected.
      return isDocumentIngestComplete(connection) ? 'connected' : 'not_connected';
    }
    try {
      await authenticatedFetchJson(`${API_BASE_URL}/connections/${connection.id}/tables`);
      return 'connected';
    } catch (err) {
      return 'not_connected';
    }
  };

  // Set selected connection when editing and check status
  React.useEffect(() => {
    if (editingConnection && editingConnection.type) {
      const normalizedType = String(editingConnection.type || '').toLowerCase();
      const connectionType = connectionTypes.find(
        (type) => type.id === editingConnection.type
          || (type.id === 'mongodb' && (normalizedType === 'mongodb' || normalizedType === 'mongo')),
      );
      if (connectionType) {
        setSelectedConnection(connectionType);
        setCurrentStep(2); // Go directly to form step when editing
      }
      
      // Check connection status only if we have a valid connection ID
      if (editingConnection.id) {
        setCheckingStatus(true);
        checkConnectionStatus(editingConnection).then(status => {
          setConnectionStatus(status);
          setCheckingStatus(false);
        }).catch(err => {
          console.error('NewConnectionPage: Error checking status:', err);
          setConnectionStatus('not_connected');
          setCheckingStatus(false);
        });
      }
    }
  }, [editingConnection]);

  const handleContinue = () => {
    if (selectedConnection) {
      setCurrentStep(2);
    }
  };

  const handleBackToSelection = () => {
    setCurrentStep(1);
  };

  const handleSaveConnection = (savedData) => {
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    // Admins, owners and superadmins all run the connection-setup onboarding
    // (upload context → persona → launch training) on a new connection.
    const isAdmin = roles.some((r) =>
      ['admin', 'owner', 'superadmin'].includes(String(r || '').trim().toLowerCase())
    );
    const savedType = selectedConnection?.id || editingConnection?.type;
    const isMongo = isMongoConnectionType(savedType);

    // Mongo Phase 1–2: MetaKB structure sync only — skip KB embedding onboarding.
    if (isMongo && savedData?.newConnectionId) {
      localStorage.setItem('playground_last_connection_id', String(savedData.newConnectionId));
      navigate(`/new-connection/${savedData.newConnectionId}`);
      return;
    }

    const isDocument = savedData?.connection?.type === 'document'
      || selectedConnection?.id === 'document';

    if (isDocument) {
      if (savedData?.newConnectionId && typeof setActiveConnectionId === 'function') {
        setActiveConnectionId(savedData.newConnectionId);
      }
      navigate('/chat');
      return;
    }

    if (isAdmin && !savedData?.isUpdate && savedData?.newConnectionId) {
      localStorage.setItem('playground_last_connection_id', String(savedData.newConnectionId));
      openOnboardingModal(savedData.newConnectionId);
      return;
    }

    if (isAdmin) {
      if (savedData?.newConnectionId) {
        localStorage.setItem('playground_last_connection_id', String(savedData.newConnectionId));
      }
      navigate('/training');
    } else {
      navigate('/chat');
    }
  };

  const connectionColorStyles = {
    'text-blue-600': {
      name: 'text-blue-200',
      icon: 'text-blue-300',
      hover: 'hover:border-blue-400 hover:bg-blue-500/10',
    },
    'text-orange-600': {
      name: 'text-orange-200',
      icon: 'text-orange-300',
      hover: 'hover:border-orange-400 hover:bg-orange-500/10',
    },
    'text-emerald-600': {
      name: 'text-emerald-200',
      icon: 'text-emerald-300',
      hover: 'hover:border-emerald-400 hover:bg-emerald-500/10',
    },
    'text-green-600': {
      name: 'text-green-200',
      icon: 'text-green-300',
      hover: 'hover:border-green-400 hover:bg-green-500/10',
    },
    'text-indigo-600': {
      name: 'text-indigo-200',
      icon: 'text-indigo-300',
      hover: 'hover:border-indigo-400 hover:bg-indigo-500/10',
    },
    'text-yellow-600': {
      name: 'text-yellow-200',
      icon: 'text-yellow-300',
      hover: 'hover:border-yellow-400 hover:bg-yellow-500/10',
    },
    'text-sky-600': {
      name: 'text-sky-200',
      icon: 'text-sky-300',
      hover: 'hover:border-sky-400 hover:bg-sky-500/10',
    },
    'text-red-600': {
      name: 'text-red-200',
      icon: 'text-red-300',
      hover: 'hover:border-red-400 hover:bg-red-500/10',
    },
    'text-teal-600': {
      name: 'text-teal-200',
      icon: 'text-teal-300',
      hover: 'hover:border-teal-400 hover:bg-teal-500/10',
    },
    'text-rose-600': {
      name: 'text-rose-200',
      icon: 'text-rose-300',
      hover: 'hover:border-rose-400 hover:bg-rose-500/10',
    },
    'text-gray-600': {
      name: 'text-gray-100',
      icon: 'text-gray-300',
      hover: 'hover:border-gray-400 hover:bg-gray-500/10',
    },
    'text-slate-600': {
      name: 'text-slate-200',
      icon: 'text-slate-300',
      hover: 'hover:border-slate-400 hover:bg-slate-500/10',
    },
    'text-amber-600': {
      name: 'text-amber-200',
      icon: 'text-amber-300',
      hover: 'hover:border-amber-400 hover:bg-amber-500/10',
    },
    'text-purple-600': {
      name: 'text-purple-200',
      icon: 'text-purple-300',
      hover: 'hover:border-purple-400 hover:bg-purple-500/10',
    },
    'text-violet-600': {
      name: 'text-violet-200',
      icon: 'text-violet-300',
      hover: 'hover:border-violet-400 hover:bg-violet-500/10',
    },
  };

  // Render status tag
  const getStatusTag = () => {
    
    if (checkingStatus) {
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-white/10 text-gray-200 border border-white/10">
          <RefreshCw className="w-3 h-3 mr-1 animate-spin" />
          Checking...
        </span>
      );
    }
    
    // Check if this is the active connection
    const isActive = activeConnectionId === editingConnection?.id;
    
    if (connectionStatus === 'connected') {
      if (isActive) {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-emerald-500/25 text-emerald-200 border border-emerald-400/40">
            <Activity className="w-3 h-3 mr-1" />
            Active
          </span>
        );
      } else {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-blue-500/25 text-blue-200 border border-blue-400/40">
            <Wifi className="w-3 h-3 mr-1" />
            Connected
          </span>
        );
      }
    }
    
    if (connectionStatus === 'not_connected') {
      if (isActive) {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-red-500/25 text-red-200 border border-red-400/40">
            <Activity className="w-3 h-3 mr-1" />
            Active (Disconnected)
          </span>
        );
      } else {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-red-500/25 text-red-200 border border-red-400/40">
            <WifiOff className="w-3 h-3 mr-1" />
            Not Connected
          </span>
        );
      }
    }
    
    // If we have an editingConnection but no status yet, show checking
    if (editingConnection) {
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-white/10 text-gray-200 border border-white/10">
          <RefreshCw className="w-3 h-3 mr-1 animate-spin" />
          Checking...
        </span>
      );
    }
    
    return null;
  };

  // Show connection form if we're on step 2
  if (currentStep === 2) {
    // Use DBT form for DBT connections, SQL form for others
    if (selectedConnection?.id === 'dbt') {
      return (
        <DbtConnectionForm
          selectedConnection={selectedConnection}
          editingConnection={editingConnection}
          onBack={handleBackToSelection}
          onSave={handleSaveConnection}
          activeConnectionId={activeConnectionId}
        />
      );
    } else if (selectedConnection?.id === 'shopify') {
      return (
        <div className="flex-1 bg-[#11131A]">
          <div className="mx-auto p-8">
            <div className="mb-4">
              <button
                onClick={handleBackToSelection}
                className="text-sm text-gray-300 hover:text-white"
                type="button"
              >
                ← Back
              </button>
            </div>
            <ShopifyConnect />
          </div>
        </div>
      );
    } else if (selectedConnection?.id === 'excel' || selectedConnection?.id === 'gsheet') {
      return (
        <FileSourceConnectionForm
          selectedConnection={selectedConnection}
          editingConnection={editingConnection}
          onBack={handleBackToSelection}
          onSave={handleSaveConnection}
        />
      );
    } else if (selectedConnection?.id === 'document') {
      return (
        <DocumentConnectionForm
          selectedConnection={selectedConnection}
          editingConnection={editingConnection}
          onBack={handleBackToSelection}
          onSave={handleSaveConnection}
        />
      );
    } else {
      return (
        <SqlConnectionForm
          selectedConnection={selectedConnection}
          editingConnection={editingConnection}
          onBack={handleBackToSelection}
          onSave={handleSaveConnection}
          activeConnectionId={activeConnectionId}
        />
      );
    }
  }

  // Show connection type selection if we're on step 1
  return (
    <div className="flex-1 bg-[#11131A]">
      <div className="mx-auto p-8">
        {/* Header - Removed duplicate header section */}

        {/* Simplified header */}
        <div className="mb-6 flex items-start justify-between gap-4">
          <div>
            <h2 className="text-xl font-semibold text-white">Choose a connection type</h2>
            <p className="text-sm text-gray-400">Select a source to connect. You can configure details in the next step.</p>
          </div>

          <button
            onClick={handleContinue}
            disabled={!selectedConnection}
            className={`px-6 py-2 rounded-md transition-colors whitespace-nowrap ${
              selectedConnection
                ? 'bg-blue-600 text-white hover:bg-blue-700'
                : 'bg-white/10 text-gray-500 cursor-not-allowed border border-white/10'
            }`}
          >
            Continue
          </button>
        </div>

        {/* Connection Types Grid */}
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4 mb-8">
          {connectionTypes.map((connection) => {
            const isDisabled = !connection.isAvailable;
            const colorStyle = connectionColorStyles[connection.iconText] || {
              name: 'text-white',
              icon: 'text-white',
              hover: 'hover:border-white/20 hover:bg-white/5',
            };
            return (
              <div
                key={connection.id}
                onClick={() => {
                  if (!isDisabled) {
                    handleConnectionSelect(connection);
                  }
                }}
                className={`group p-4 border rounded-lg transition-all duration-200 bg-[#1B1C21] ${
                  isDisabled
                    ? 'border-white/10 opacity-60 cursor-not-allowed'
                    : 'cursor-pointer ' +
                      (selectedConnection?.id === connection.id
                        ? 'border-blue-400 ring-2 ring-blue-500/30'
                        : `border-white/10 ${colorStyle.hover}`)
                }`}
              >
                <div className="flex flex-col items-center text-center gap-2">
                  <div className="w-10 h-10 rounded-lg flex items-center justify-center bg-[#11131A] border border-white/10">
                    {(() => {
                      if (connection.iconSrc) {
                        return <img src={connection.iconSrc} alt={connection.name} className="w-5 h-5" />;
                      }
                      const Icon = connection.icon;
                      return <Icon className={`w-5 h-5 ${colorStyle.icon}`} />;
                    })()}
                  </div>
                  <h3 className={`font-medium text-sm ${colorStyle.name}`}>{connection.name}</h3>
                  {!isDisabled && (
                    <p className="text-xs text-gray-400 opacity-0 group-hover:opacity-100 transition-opacity">
                      {connection.description}
                    </p>
                  )}
                  {isDisabled && (
                    <p className="text-xs text-gray-500 opacity-0 group-hover:opacity-100 transition-opacity">
                      Coming soon
                    </p>
                  )}
                </div>
              </div>
            );
          })}
        </div>

      </div>
    </div>
  );
};

export default NewConnectionPage; 