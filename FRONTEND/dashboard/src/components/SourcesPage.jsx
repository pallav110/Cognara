import React, { useState } from 'react';
import { Plus, Upload, X, ArrowLeft } from 'lucide-react';
import ConnectionsSection from './ConnectionsSection';
import ShopifyConnectButton from './ShopifyConnectButton';
import ShopifyStatus from './ShopifyStatus';
import SourcesTable from './SourcesTable';

const SourcesPage = ({ activeConnectionId }) => {
  const [selectedConnection, setSelectedConnection] = useState(null);
  const [testResults, setTestResults] = useState(null);

  const handleConnectionSelect = (connection) => {
    setSelectedConnection(connection);
    // Clear any previous test results when selecting a new connection
    setTestResults(null);
  };

  const handleClearSelection = () => {
    setSelectedConnection(null);
    setTestResults(null);
  };

  const handleNewConnectionSaved = (savedData) => {
    // This will be called when a new connection is saved with test results
    if (savedData.testResult && savedData.testResult.success) {
      setTestResults(savedData.testResult);
      setSelectedConnection(savedData.connection);
    }
  };

  return (
    <div className="flex-1 p-2 sm:p-4 md:p-8">
      <div className="mb-8">
        <h2 className="text-2xl font-bold text-gray-800 mb-2">Sources</h2>
        <p className="text-gray-600">View your data connections. Manage connections in Settings.</p>
      </div>
      <ConnectionsSection 
        onNewConnection={() => {}}
        onConnectionSelect={handleConnectionSelect}
        onEditConnection={() => {}}
        activeConnectionId={activeConnectionId}
      />

      {/* Shopify + Airbyte */}
      <div className="mt-6 grid grid-cols-1 md:grid-cols-2 gap-4">
        <ShopifyConnectButton />
        <ShopifyStatus />
      </div>
      
      {/* Show tables when a connection is selected */}
      {selectedConnection && (
        <div className="mt-8">
          <div className="mb-4 flex items-center justify-between">
            <div className="flex items-center gap-3">
              <button
                onClick={handleClearSelection}
                className="text-gray-600 hover:text-gray-900 transition-colors flex items-center gap-2"
              >
                <ArrowLeft size={16} />
                <span className="text-sm">Back to connections</span>
              </button>
            </div>
            <div className="text-sm text-gray-600">
              Viewing tables from: <span className="font-medium text-gray-900">{selectedConnection.connectionName}</span>
            </div>
          </div>
          <SourcesTable 
            selectedConnection={selectedConnection}
            testResults={testResults}
          />
        </div>
      )}
    </div>
  );
};

export default SourcesPage; 