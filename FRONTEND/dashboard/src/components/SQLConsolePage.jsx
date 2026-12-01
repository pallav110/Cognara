import React, { useState, useEffect } from 'react';
import { Loader2, Database, RefreshCw, Table, ChevronDown } from 'lucide-react';
import ResultsTable from './ResultsTable';
import MongoDBDataViewer from './MongoDBDataViewer';
import { 
  useGetConnectionsQuery, 
  useGetAllTablesQuery,
  useEstablishConnectionsMutation
} from '../store/api/connectionsApi';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const SQLConsolePage = ({ onActiveConnectionChange, activeConnectionId }) => {
  
  const [tables, setTables] = useState([]);
  const [selectedTable, setSelectedTable] = useState(null);
  const [tableData, setTableData] = useState([]);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState(null);
  const [selectedDatabase, setSelectedDatabase] = useState(null);
  const [showDatabaseDropdown, setShowDatabaseDropdown] = useState(false);

  // RTK Query hooks
  const { 
    data: connections = EMPTY_ARRAY, 
    isLoading: loadingConnections, 
    error: connectionsError,
    refetch: refetchConnections 
  } = useGetConnectionsQuery();
  
  const {
    data: allTables = EMPTY_ARRAY,
    isLoading: loadingTables,
    error: tablesError,
    refetch: refetchTables
  } = useGetAllTablesQuery();
  
  const [establishConnections] = useEstablishConnectionsMutation();
  
  // Pagination state
  const [pagination, setPagination] = useState({
    page: 1,
    limit: 15,
    total_rows: 0,
    total_pages: 1
  });

  // Use the cached tables data instead of fetching separately
  useEffect(() => {
    if (allTables.length > 0) {
      setTables(allTables);
    }
  }, [allTables]);

  // Auto-select first table when database is selected
  useEffect(() => {
    if (selectedDatabase && tables.length > 0) {
      // Group tables by database to find tables for selected database
      const tablesByDatabase = tables.reduce((acc, table) => {
        const databaseKey = `${table.connectionName} (${table.database})`;
        if (!acc[databaseKey]) {
          acc[databaseKey] = {
            connection: {
              id: table.connectionId,
              name: table.connectionName,
              database: table.database,
              type: table.databaseType
            },
            tables: []
          };
        }
        acc[databaseKey].tables.push(table);
        return acc;
      }, {});

      const databaseTables = tablesByDatabase[selectedDatabase.key]?.tables || [];
      if (databaseTables.length > 0 && !selectedTable) {
        const firstTable = databaseTables[0];
        setSelectedTable(firstTable);
        // Load the first table's data
        handleTableSelect(firstTable, 1, 15);
      }
    }
  }, [selectedDatabase, tables, selectedTable]);

  // Auto-select database based on activeConnectionId or first available
  useEffect(() => {
    if (tables.length > 0 && !selectedDatabase) {
      // Group tables by database to find available databases
      const tablesByDatabase = tables.reduce((acc, table) => {
        const databaseKey = `${table.connectionName} (${table.database})`;
        if (!acc[databaseKey]) {
          acc[databaseKey] = {
            connection: {
              id: table.connectionId,
              name: table.connectionName,
              database: table.database,
              type: table.databaseType
            },
            tables: []
          };
        }
        acc[databaseKey].tables.push(table);
        return acc;
      }, {});
      
      const databaseList = Object.entries(tablesByDatabase).map(([key, value]) => ({
        key,
        ...value
      }));
      
      // If we have an active connection ID, try to select that database
      if (activeConnectionId) {
        const activeDatabase = databaseList.find(db => db.connection.id === activeConnectionId);
        if (activeDatabase) {
          setSelectedDatabase(activeDatabase);
          
          // Notify parent about the active connection (in case it wasn't set)
          if (onActiveConnectionChange) {
            onActiveConnectionChange(activeDatabase.connection.id);
          }
          return;
        }
      }
      
      // If no active connection or active connection not found, auto-select the first database
      if (databaseList.length > 0) {
        setSelectedDatabase(databaseList[0]);
        
        // Notify parent about the active connection
        if (onActiveConnectionChange) {
          onActiveConnectionChange(databaseList[0].connection.id);
        }
      }
    }
  }, [tables, activeConnectionId, selectedDatabase, onActiveConnectionChange]);

  const handleTableSelect = async (table, page = 1, limit = 15) => {
    setSelectedTable(table);
    setIsLoading(true);
    setError(null);
    
    try {
      const data = await authenticatedFetchJson(`${API_BASE_URL}/connections/${table.connectionId}/tables/${table.name}/sample?page=${page}&limit=${limit}`);

      // The endpoint answers with `{ data, columns, page, limit,
      // total_rows, total_pages }` -- there is no `success` flag. The old
      // `if (data.success)` check therefore always failed and the table
      // preview never rendered, even though the request had succeeded.
      if (data && Array.isArray(data.data)) {
        setTableData(data.data);

        // Update pagination state
        setPagination({
          page: data.page ?? page,
          limit: data.limit ?? limit,
          total_rows: data.total_rows ?? 0,
          total_pages: data.total_pages ?? 1,
        });
      } else {
        throw new Error(data?.message || 'Failed to fetch data');
      }
    } catch (err) {
      console.error('Error fetching table data:', err);
      setError(err.message);
      setTableData([]);
    } finally {
      setIsLoading(false);
    }
  };

  const handlePageChange = (newPage) => {
    if (selectedTable) {
      handleTableSelect(selectedTable, newPage, pagination.limit);
    }
  };

  const handleLimitChange = (newLimit) => {
    if (selectedTable) {
      // Reset to page 1 when changing limit
      handleTableSelect(selectedTable, 1, newLimit);
    }
  };

  const handleRefresh = async () => {
    try {
      // First refresh the connections list
      await refetchConnections();
      
      // Then attempt to re-establish all connections
      if (connections.length > 0) {
        const result = await establishConnections().unwrap();
      }
      
      // Finally refresh the tables
      await refetchTables();
    } catch (error) {
      console.error('SQL Console: Error during enhanced refresh:', error);
    }
  };


  const handleDatabaseSelect = (database) => {
    setSelectedDatabase(database);
    setShowDatabaseDropdown(false);
    
    // Notify parent about the active connection
    if (onActiveConnectionChange) {
      onActiveConnectionChange(database.connection.id);
    } else {
    }
  };

  // Group tables by database
  const tablesByDatabase = tables.reduce((acc, table) => {
    const databaseKey = `${table.connectionName} (${table.database})`;
    if (!acc[databaseKey]) {
      acc[databaseKey] = {
        connection: {
          id: table.connectionId,
          name: table.connectionName,
          database: table.database,
          type: table.databaseType
        },
        tables: []
      };
    }
    acc[databaseKey].tables.push(table);
    return acc;
  }, {});

  const databaseList = Object.entries(tablesByDatabase).map(([key, value]) => ({
    key,
    ...value
  }));

  // Get tables for selected database
  const selectedDatabaseTables = selectedDatabase 
    ? tablesByDatabase[selectedDatabase.key]?.tables || []
    : [];

  // Determine which viewer to use based on the selected table's database type
  const renderDataViewer = () => {
    if (!selectedTable) {
      return (
        <div className="flex-1 flex items-center justify-center">
          <div className="text-center">
            <h3 className="text-lg font-medium text-gray-900 mb-2">Loading table data...</h3>
            <p className="text-gray-500">The first table will be automatically selected</p>
          </div>
        </div>
      );
    }


    // Use MongoDB viewer for MongoDB collections, regular table for SQL databases
    if (selectedTable.databaseType === 'mongodb') {
      return (
        <MongoDBDataViewer
          data={tableData}
          tableName={selectedTable.name}
          connectionName={selectedTable.connectionName}
          isLoading={isLoading}
          error={error}
          pagination={pagination}
          onPageChange={handlePageChange}
          onLimitChange={handleLimitChange}
        />
      );
    } else {
      return (
        <ResultsTable
          data={tableData}
          tableName={selectedTable.name}
          connectionName={selectedTable.connectionName}
          isLoading={isLoading}
          error={error}
          pagination={pagination}
          onPageChange={handlePageChange}
          onLimitChange={handleLimitChange}
        />
      );
    }
  };

  return (
    <div className="flex h-full">
      <div className="w-64 md:w-80 border-r border-gray-200 bg-gray-50 flex flex-col">
        <div className="w-full bg-gray-50 border-r border-gray-200 flex flex-col h-full">
          {/* Header */}
          <div className="p-3 md:p-4 border-b border-gray-200 flex-shrink-0">
            <div className="flex items-center justify-between mb-2">
              <h3 className="font-medium text-gray-900 text-sm md:text-base">Select a database</h3>
              <div className="flex items-center gap-2">
                
                <button
                  onClick={handleRefresh}
                  disabled={loadingConnections}
                  className={`text-gray-600 hover:text-gray-800 transition-colors ${
                    loadingConnections ? 'opacity-50 cursor-not-allowed' : ''
                  }`}
                  title="Refresh databases"
                >
                  <RefreshCw size={14} className={loadingConnections ? 'animate-spin' : ''} />
                </button>
              </div>
            </div>
            
            {/* Database Dropdown */}
            <div className="relative">
              <button
                onClick={() => setShowDatabaseDropdown(!showDatabaseDropdown)}
                className="w-full flex items-center justify-between p-2 bg-white border border-gray-300 rounded-md text-xs md:text-sm text-gray-700 hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-blue-500"
              >
                <div className="flex items-center min-w-0 flex-1">
                  <Database size={12} className="text-blue-600 mr-2 flex-shrink-0" />
                  <span className="truncate">
                    {selectedDatabase ? selectedDatabase.key : 'Select a database...'}
                  </span>
                  
                </div>
                <ChevronDown size={12} className={`text-gray-400 transition-transform flex-shrink-0 ml-2 ${showDatabaseDropdown ? 'rotate-180' : ''}`} />
              </button>
              
              {/* Dropdown Menu */}
              {showDatabaseDropdown && (
                <div className="absolute top-full left-0 right-0 mt-1 bg-white border border-gray-300 rounded-md shadow-lg z-10 max-h-60 overflow-y-auto">
                  {databaseList.length === 0 ? (
                    <div className="p-3 text-sm text-gray-500 text-center">
                      No databases available
                    </div>
                  ) : (
                    databaseList.map((database) => (
                      <button
                        key={database.key}
                        onClick={() => handleDatabaseSelect(database)}
                        className={`w-full text-left p-3 hover:bg-gray-50 border-b border-gray-100 last:border-b-0 ${
                          selectedDatabase?.key === database.key ? 'bg-blue-50 text-blue-700' : 'text-gray-700'
                        }`}
                      >
                        <div className="flex items-center min-w-0">
                          <Database size={14} className="mr-2 flex-shrink-0" />
                          <div className="flex-1 min-w-0">
                            <div className="truncate font-medium">{database.connection.name}</div>
                            <div className="text-xs text-gray-500 truncate">
                              {database.connection.database} • {database.connection.type} • {database.tables.length} tables
                            </div>
                          </div>
                        </div>
                      </button>
                    ))
                  )}
                </div>
              )}
            </div>
            
            <p className="text-xs md:text-sm text-gray-500 mt-2">
              {databaseList.length} database{databaseList.length !== 1 ? 's' : ''} available
              
            </p>
          </div>

          {/* Tables List - Only show if database is selected */}
          {selectedDatabase && (
            <div className="flex-1 overflow-y-auto min-h-0">
              <div className="p-2">
                <div className="mb-2 px-2">
                  <h4 className="text-xs md:text-sm font-medium text-gray-700 mb-2">
                    Tables
                  </h4>
                </div>
                
                {loadingConnections ? (
                  <div className="p-3 md:p-4 text-center">
                    <RefreshCw className="w-5 h-5 md:w-6 md:h-6 text-gray-400 mx-auto mb-2 animate-spin" />
                    <p className="text-xs md:text-sm text-gray-500">Loading tables...</p>
                  </div>
                ) : selectedDatabaseTables.length === 0 ? (
                  <div className="p-3 md:p-4 text-center">
                    <Table className="w-5 h-5 md:w-6 md:h-6 text-gray-400 mx-auto mb-2" />
                    <p className="text-xs md:text-sm text-gray-500">No tables found</p>
                  </div>
                ) : (
                  <div className="space-y-1">
                    {selectedDatabaseTables.map((table) => (
                        <div
                          key={`${table.connectionId}-${table.name}`}
                          className={`flex items-center w-full p-2 rounded text-xs md:text-sm transition-colors ${
                            selectedTable && 
                            selectedTable.connectionId === table.connectionId && 
                            selectedTable.name === table.name
                              ? 'bg-blue-100 text-blue-700 border border-blue-200'
                              : 'hover:bg-gray-100 text-gray-700'
                          }`}
                        >
                          <button
                            onClick={() => handleTableSelect(table)}
                            className="flex items-center flex-1 text-left min-w-0"
                            title={`${table.name} (${table.schema || 'default'})`}
                          >
                            <Table size={12} className="mr-2 flex-shrink-0" />
                            <div className="flex-1 min-w-0">
                              <div className="truncate font-medium">
                                {table.name}
                              </div>
                              <div className="text-xs text-gray-500 truncate">
                                {table.schema || 'default'} • {table.owner || table.databaseType || 'unknown'}
                                {table.documentCount !== undefined && (
                                  <span className="ml-1">• {table.documentCount} docs</span>
                                )}
                              </div>
                            </div>
                          </button>
                        </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}

          {/* Empty State - No database selected */}
                      {!selectedDatabase && !loadingConnections && (
            <div className="flex-1 flex items-center justify-center">
              <div className="text-center">
                <Database className="w-6 h-6 md:w-8 md:h-8 text-gray-400 mx-auto mb-2" />
                <p className="text-xs md:text-sm text-gray-500">Select a database to view tables</p>
              </div>
            </div>
          )}

          {/* Empty State - No databases available */}
                      {!loadingConnections && databaseList.length === 0 && (
            <div className="p-3 md:p-4 text-center">
              <Database className="w-6 h-6 md:w-8 md:h-8 text-gray-400 mx-auto mb-2" />
              <p className="text-xs md:text-sm text-gray-500">No databases found</p>
              <p className="text-xs text-gray-400">Create a connection to see databases</p>
            </div>
          )}
        </div>
      </div>
      <div className="flex-1 flex flex-col min-h-0">
        <div className="flex-1 overflow-y-auto p-6 max-w-[990px]">
          {renderDataViewer()}
        </div>
      </div>
      
    </div>
  );
};

export default SQLConsolePage;  