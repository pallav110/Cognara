import React, { useState } from 'react';
import { Download, Loader2, Database, ChevronDown, ChevronRight } from 'lucide-react';
import Pagination from './Pagination';

const MongoDBDataViewer = ({ 
  data, 
  tableName, 
  connectionName, 
  isLoading, 
  error,
  pagination,
  onPageChange,
  onLimitChange
}) => {
  const [expandedRows, setExpandedRows] = useState(new Set());

  const toggleRow = (index) => {
    const newExpanded = new Set(expandedRows);
    if (newExpanded.has(index)) {
      newExpanded.delete(index);
    } else {
      newExpanded.add(index);
    }
    setExpandedRows(newExpanded);
  };

  const renderValue = (value) => {
    if (value === null || value === undefined) {
      return <span className="text-gray-400 italic">null</span>;
    }
    
    if (typeof value === 'object') {
      return <pre className="text-xs bg-gray-100 p-2 rounded overflow-auto">{JSON.stringify(value, null, 2)}</pre>;
    }
    
    return String(value);
  };

  const downloadJSON = () => {
    const dataStr = JSON.stringify(data, null, 2);
    const dataBlob = new Blob([dataStr], { type: 'application/json' });
    const url = URL.createObjectURL(dataBlob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${tableName}_data.json`;
    link.click();
    URL.revokeObjectURL(url);
  };


  return (
    <div className="bg-white border border-gray-200 rounded-lg h-full flex flex-col">
      <div className="flex justify-between items-center p-4 border-b border-gray-200 flex-shrink-0">
        <div className="flex items-center gap-4">
          <div>
            <h3 className="font-medium text-gray-900">{tableName || 'Collection Data'}</h3>
            {connectionName && (
              <p className="text-sm text-gray-500 flex items-center">
                <Database size={14} className="mr-1" />
                {connectionName}
              </p>
            )}
          </div>
          <button 
            onClick={downloadJSON}
            className="flex items-center gap-2 text-sm text-gray-600 hover:text-gray-800"
          >
            <Download size={16} />
            Download JSON
          </button>
        </div>
        {isLoading && (
          <div className="flex items-center gap-2 text-gray-600">
            <Loader2 className="w-4 h-4 animate-spin" />
            Loading...
          </div>
        )}
      </div>
    
      {error ? (
        <div className="flex-1 flex items-center justify-center">
          <div className="text-center">
            <p className="text-red-600 mb-4">{error}</p>
          </div>
        </div>
      ) : (
        <div className="flex-1 flex flex-col min-h-0">
          <div className="flex-1 overflow-y-auto">
            {data && data.length > 0 ? (
              <div className="divide-y divide-gray-200">
                {data.map((document, index) => (
                  <div key={index} className="p-4">
                    <div 
                      className="flex items-center cursor-pointer hover:bg-gray-50 p-2 rounded"
                      onClick={() => toggleRow(index)}
                    >
                      {expandedRows.has(index) ? (
                        <ChevronDown className="w-4 h-4 mr-2 text-gray-500" />
                      ) : (
                        <ChevronRight className="w-4 h-4 mr-2 text-gray-500" />
                      )}
                      <span className="font-mono text-sm text-gray-600">Document {index + 1}</span>
                      <span className="ml-2 text-xs text-gray-400">
                        ({Object.keys(document).length} fields)
                      </span>
                    </div>
                    
                    {expandedRows.has(index) && (
                      <div className="mt-2 ml-6">
                        <div className="grid grid-cols-1 gap-2">
                          {Object.entries(document).map(([key, value]) => (
                            <div key={key} className="flex border-b border-gray-100 pb-2">
                              <span className="font-mono text-sm text-blue-600 min-w-[120px] font-medium">{key}:</span>
                              <div className="flex-1 ml-2">
                                {renderValue(value)}
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            ) : (
              <div className="flex-1 flex items-center justify-center">
                <div className="text-center">
                  <p className="text-gray-500">No documents available in this collection</p>
                  {data && data.length === 0 && (
                    <p className="text-sm text-gray-400 mt-2">The collection is empty</p>
                  )}
                </div>
              </div>
            )}
          </div>
          
          {/* Pagination component */}
          {pagination && onPageChange && onLimitChange && (
            <div className="flex-shrink-0">
              <Pagination
                currentPage={pagination.page}
                totalPages={pagination.total_pages}
                totalRows={pagination.total_rows}
                limit={pagination.limit}
                onPageChange={onPageChange}
                onLimitChange={onLimitChange}
                isLoading={isLoading}
              />
            </div>
          )}
        </div>
      )}
    </div>
  );
};

export default MongoDBDataViewer; 