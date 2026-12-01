import React, { useState, useEffect } from 'react';
import { MoreHorizontal, Database, Eye, Download, RefreshCw } from 'lucide-react';
import { useGetConnectionsQuery, useGetTablesQuery } from '../store/api/connectionsApi';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const SourcesTable = ({ selectedConnection, testResults }) => {
  const [tables, setTables] = useState([]);
  const [error, setError] = useState('');
  const [notification, setNotification] = useState(null);

  // RTK Query hooks
  const { 
    data: connections = EMPTY_ARRAY, 
    isLoading: loading, 
    error: connectionsError,
    refetch: refetchConnections 
  } = useGetConnectionsQuery();

  useEffect(() => {
    // If we have test results, display those tables
    if (testResults && testResults.success && testResults.tables) {
      const formattedTables = testResults.tables.map(table => ({
        ...table,
        connectionId: selectedConnection?.id || 'test',
        connectionName: selectedConnection?.connectionName || 'Test Connection',
        database: selectedConnection?.database || 'Test Database'
      }));
      setTables(formattedTables);
      setError('');
    } else if (selectedConnection && connections.length > 0) {
      // If we have a selected connection but no test results, fetch tables for that connection
      fetchTablesForConnection(selectedConnection);
    } else if (connections.length > 0) {
      // Default behavior - fetch all connections and their tables
      fetchConnectionsAndTables();
    }
  }, [selectedConnection, testResults, connections]);

  const fetchConnectionsAndTables = async () => {
    setError('');

    try {
      // Fetch tables from each connection
      const allTables = [];
      for (const connection of connections) {
        try {
          const tablesData = await authenticatedFetchJson(`${API_BASE_URL}/connections/${connection.id}/tables`);
          const connectionTables = tablesData.tables.map(table => ({
            ...table,
            connectionId: connection.id,
            connectionName: connection.connectionName,
            database: connection.database
          }));
          allTables.push(...connectionTables);
        } catch (err) {
          console.error(`Error fetching tables for connection ${connection.connectionName}:`, err);
        }
      }

      setTables(allTables);
    } catch (err) {
      console.error('Error fetching data:', err);
      setError('Failed to load sources. Please check your connections.');
    }
  };

  const fetchTablesForConnection = async (connection) => {
    setError('');

    try {
      // Use the connection ID endpoint to get tables
      const result = await authenticatedFetchJson(`${API_BASE_URL}/connections/${connection.id}/tables`);

      if (result.success) {
        const formattedTables = result.tables.map(table => ({
          ...table,
          connectionId: connection.id,
          connectionName: connection.connectionName,
          database: connection.database
        }));
        setTables(formattedTables);
      } else {
        setError(result.message || 'Failed to fetch tables for this connection');
      }
    } catch (err) {
      console.error('Error fetching tables for connection:', err);
      setError('Failed to load tables for this connection');
    } finally {
      setLoading(false);
    }
  };

  const handleRefresh = () => {
    refetchConnections();
  };

  const handleViewTable = async (connectionId, tableName) => {
    try {
      const data = await authenticatedFetchJson(`${API_BASE_URL}/api/connections/${connectionId}/tables/${tableName}/sample?limit=5`);
      // Show table info in notification
      setNotification({
        type: 'success',
        message: `Table: ${tableName} | Columns: ${data.columns.join(', ')} | Rows: ${data.totalRows}`
      });
      setTimeout(() => setNotification(null), 2000);
    } catch (err) {
      console.error('Error fetching sample data:', err);
      setNotification({
        type: 'error',
        message: 'Failed to fetch table data'
      });
      setTimeout(() => setNotification(null), 2000);
    }
  };

  if (loading) {
    return (
      <div className="bg-white border border-gray-200 rounded-lg p-8 text-center">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-gray-900 mx-auto mb-4"></div>
        <p className="text-gray-500">Loading sources...</p>
      </div>
    );
  }

  if (error) {
    return (
      <div className="bg-white border border-gray-200 rounded-lg p-8 text-center">
        <p className="text-red-600 mb-4">{error}</p>
        <button
          onClick={handleRefresh}
          className="bg-blue-600 text-white px-4 py-2 rounded-lg hover:bg-blue-700 transition-colors"
        >
          Try Again
        </button>
      </div>
    );
  }

  if (selectedConnection && tables.length === 0 && !loading) {
    return (
      <div className="bg-white border border-gray-200 rounded-lg p-8 text-center">
        <Database className="w-12 h-12 text-gray-400 mx-auto mb-4" />
        <p className="text-gray-500 mb-2">No tables found in {selectedConnection.connectionName}.</p>
        <p className="text-sm text-gray-400">This database doesn't have any tables or you don't have permission to view them.</p>
        <button
          onClick={() => fetchTablesForConnection(selectedConnection)}
          className="mt-4 bg-blue-600 text-white px-4 py-2 rounded-lg hover:bg-blue-700 transition-colors flex items-center mx-auto"
        >
          <RefreshCw className="w-4 h-4 mr-2" />
          Refresh Tables
        </button>
      </div>
    );
  }

  if (connections.length === 0 && !selectedConnection) {
    return (
      <div className="bg-white border border-gray-200 rounded-lg p-8 text-center">
        <Database className="w-12 h-12 text-gray-400 mx-auto mb-4" />
        <p className="text-gray-500 mb-2">No connections found.</p>
        <p className="text-sm text-gray-400">Create a connection to see your database tables here.</p>
      </div>
    );
  }

  if (tables.length === 0) {
    return (
      <div className="bg-white border border-gray-200 rounded-lg p-8 text-center">
        <Database className="w-12 h-12 text-gray-400 mx-auto mb-4" />
        <p className="text-gray-500 mb-2">No tables found.</p>
        <p className="text-sm text-gray-400">Your connected databases don't have any tables or you don't have permission to view them.</p>
        <button
          onClick={handleRefresh}
          className="mt-4 bg-blue-600 text-white px-4 py-2 rounded-lg hover:bg-blue-700 transition-colors flex items-center mx-auto"
        >
          <RefreshCw className="w-4 h-4 mr-2" />
          Refresh
        </button>
      </div>
    );
  }

  return (
    <div className="bg-white border border-gray-200 rounded-lg">
      {/* Toast Notification */}
      {notification && (
        <div className="fixed top-4 right-4 z-50 animate-slide-in">
          <div className={`rounded-lg shadow-lg p-4 flex items-center space-x-3 max-w-md ${
            notification.type === 'success' ? 'bg-green-500' : 'bg-red-500'
          }`}>
            <span className="text-white font-medium text-sm">{notification.message}</span>
            <button
              onClick={() => setNotification(null)}
              className="ml-auto text-white hover:text-gray-200"
            >
              ×
            </button>
          </div>
        </div>
      )}
      
      <div className="flex justify-between items-center p-4 border-b border-gray-200">
        <div>
          <h3 className="text-lg font-medium text-gray-900">
            {selectedConnection ? `Tables in ${selectedConnection.connectionName}` : 'Database Tables'}
          </h3>
          {selectedConnection && (
            <p className="text-sm text-gray-500">
              {selectedConnection.database} • {selectedConnection.host}:{selectedConnection.port}
            </p>
          )}
        </div>
        <button
          onClick={handleRefresh}
          className="flex items-center text-gray-600 hover:text-gray-800 transition-colors"
          title="Refresh tables"
        >
          <RefreshCw className="w-4 h-4 mr-2" />
          Refresh
        </button>
      </div>
      
      <table className="w-full">
        <thead className="bg-gray-50">
          <tr>
            <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
              <input type="checkbox" className="mr-3" />
              Table Name
            </th>
            <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">Connection</th>
            <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">Database</th>
            <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">Schema</th>
            <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">Owner</th>
            <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">Actions</th>
          </tr>
        </thead>
        <tbody className="bg-white divide-y divide-gray-200">
          {tables.map((table) => (
            <tr key={`${table.connectionId}-${table.name}`} className="hover:bg-gray-50">
              <td className="px-6 py-4 whitespace-nowrap">
                <input type="checkbox" className="mr-3" />
                <span className="text-sm font-mono text-gray-900">{table.name}</span>
              </td>
              <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900">
                <div className="flex items-center">
                  <Database className="w-4 h-4 text-blue-600 mr-2" />
                  {table.connectionName}
                </div>
              </td>
              <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900">
                {table.database}
              </td>
              <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900">
                {table.schema}
              </td>
              <td className="px-6 py-4 whitespace-nowrap text-sm text-gray-900">
                {table.owner}
              </td>
              <td className="px-6 py-4 whitespace-nowrap text-sm font-medium">
                <div className="flex items-center space-x-2">
                  <button
                    onClick={() => handleViewTable(table.connectionId, table.name)}
                    className="text-blue-600 hover:text-blue-800 transition-colors"
                    title="View sample data"
                  >
                    <Eye size={16} />
                  </button>
                  <button
                    className="text-gray-400 hover:text-gray-600 transition-colors"
                    title="Download data"
                  >
                    <Download size={16} />
                  </button>
                  <button className="text-gray-400 hover:text-gray-600 transition-colors">
                    <MoreHorizontal size={16} />
                  </button>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      
      <div className="px-6 py-3 bg-gray-50 border-t border-gray-200">
        <p className="text-sm text-gray-500">
          Showing {tables.length} tables from {connections.length} connection{connections.length !== 1 ? 's' : ''}
        </p>
      </div>
    </div>
  );
};

export default SourcesTable; 