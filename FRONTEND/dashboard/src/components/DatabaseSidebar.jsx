import React from 'react';
import { Database, RefreshCw, Table, ChevronDown, ChevronRight } from 'lucide-react';

const DatabaseSidebar = ({ 
  databases, 
  selectedDatabase, 
  selectedTable, 
  onDatabaseSelect, 
  onTableSelect, 
  onRefresh, 
  loading,
  showDatabaseDropdown,
  setShowDatabaseDropdown
}) => {
  return (
    <div className="w-64 bg-gray-50 border-r border-gray-200 flex flex-col">
      {/* Header */}
      <div className="p-4 border-b border-gray-200">
        <div className="flex items-center justify-between mb-2">
          <h3 className="font-medium text-gray-900">Temp Changes</h3>
          <button
            onClick={onRefresh}
            disabled={loading}
            className={`text-gray-600 hover:text-gray-800 transition-colors ${
              loading ? 'opacity-50 cursor-not-allowed' : ''
            }`}
            title="Refresh databases"
          >
            <RefreshCw size={16} className={loading ? 'animate-spin' : ''} />
          </button>
        </div>
        
        {/* Database Dropdown */}
        <div className="relative">
          <button
            onClick={() => setShowDatabaseDropdown(!showDatabaseDropdown)}
            className="w-full flex items-center justify-between p-2 bg-white border border-gray-300 rounded-md text-sm text-gray-700 hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-blue-500"
          >
            <div className="flex items-center">
              <Database size={14} className="text-blue-600 mr-2" />
              <span className="truncate">
                {selectedDatabase ? selectedDatabase.key : 'Select a database...'}
              </span>
            </div>
            <ChevronDown size={14} className={`text-gray-400 transition-transform ${showDatabaseDropdown ? 'rotate-180' : ''}`} />
          </button>
          
          {/* Dropdown Menu */}
          {showDatabaseDropdown && (
            <div className="absolute top-full left-0 right-0 mt-1 bg-white border border-gray-300 rounded-md shadow-lg z-10 max-h-60 overflow-y-auto">
              {databases.length === 0 ? (
                <div className="p-3 text-sm text-gray-500 text-center">
                  No databases available
                </div>
              ) : (
                databases.map((database) => (
                  <button
                    key={database.key}
                    onClick={() => onDatabaseSelect(database)}
                    className={`w-full text-left p-3 hover:bg-gray-50 border-b border-gray-100 last:border-b-0 ${
                      selectedDatabase?.key === database.key ? 'bg-blue-50 text-blue-700' : 'text-gray-700'
                    }`}
                  >
                    <div className="flex items-center">
                      <Database size={14} className="mr-2" />
                      <div className="flex-1 min-w-0">
                        <div className="truncate font-medium">{database.connection.name}</div>
                        <div className="text-xs text-gray-500 truncate">
                          {database.connection.database} • {database.connection.type}
                        </div>
                      </div>
                    </div>
                  </button>
                ))
              )}
            </div>
          )}
        </div>
        
        <p className="text-sm text-gray-500 mt-2">
          {databases.length} database{databases.length !== 1 ? 's' : ''} available
        </p>
      </div>

      {/* Tables List - Only show if database is selected */}
      {selectedDatabase && (
        <div className="flex-1 overflow-y-auto p-2">
          <div className="mb-2 px-2">
            <h4 className="text-sm font-medium text-gray-700 mb-2">Tables</h4>
          </div>
          
          {loading ? (
            <div className="p-4 text-center">
              <RefreshCw className="w-6 h-6 text-gray-400 mx-auto mb-2 animate-spin" />
              <p className="text-sm text-gray-500">Loading tables...</p>
            </div>
          ) : selectedDatabase.tables.length === 0 ? (
            <div className="p-4 text-center">
              <Table className="w-6 h-6 text-gray-400 mx-auto mb-2" />
              <p className="text-sm text-gray-500">No tables found</p>
            </div>
          ) : (
            <div className="space-y-1">
              {selectedDatabase.tables.map((table) => (
                <button
                  key={`${table.connectionId}-${table.name}`}
                  onClick={() => onTableSelect(table)}
                  className={`flex items-center w-full text-left p-2 rounded text-sm transition-colors ${
                    selectedTable && 
                    selectedTable.connectionId === table.connectionId && 
                    selectedTable.name === table.name
                      ? 'bg-blue-100 text-blue-700 border border-blue-200'
                      : 'hover:bg-gray-100 text-gray-700'
                  }`}
                  title={`${table.name} (${table.schema || 'default'})`}
                >
                  <Table size={14} className="mr-2 flex-shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="truncate font-medium">{table.name}</div>
                    <div className="text-xs text-gray-500 truncate">
                      {table.schema || 'default'} • {table.owner || table.databaseType || 'unknown'}
                      {table.documentCount !== undefined && (
                        <span className="ml-1">• {table.documentCount} docs</span>
                      )}
                    </div>
                  </div>
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Empty State - No database selected */}
      {!selectedDatabase && !loading && (
        <div className="flex-1 flex items-center justify-center">
          <div className="text-center">
            <Database className="w-8 h-8 text-gray-400 mx-auto mb-2" />
            <p className="text-sm text-gray-500">Select a database to view tables</p>
          </div>
        </div>
      )}

      {/* Empty State - No databases available */}
      {!loading && databases.length === 0 && (
        <div className="p-4 text-center">
          <Database className="w-8 h-8 text-gray-400 mx-auto mb-2" />
          <p className="text-sm text-gray-500">No databases found</p>
          <p className="text-xs text-gray-400">Create a connection to see databases</p>
        </div>
      )}
    </div>
  );
};

export default DatabaseSidebar; 