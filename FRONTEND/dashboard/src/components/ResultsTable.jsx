import React from 'react';
import { Download, Loader2, Database } from 'lucide-react';
import Pagination from './Pagination';

const ResultsTable = ({ 
  data, 
  tableName, 
  connectionName, 
  isLoading, 
  error,
  pagination,
  onPageChange,
  onLimitChange
}) => {
  // Get column names from the first row of data
  const columns = data.length > 0 ? Object.keys(data[0]) : [];

  return (
    <div className="bg-white border border-gray-200 rounded-lg h-full flex flex-col">
      <div className="flex justify-between items-center p-4 border-b border-gray-200 flex-shrink-0">
        <div className="flex items-center gap-4">
          <div>
            <h3 className="font-medium text-gray-900">{tableName || 'Table Data'}</h3>
            {connectionName && (
              <p className="text-sm text-gray-500 flex items-center">
                <Database size={14} className="mr-1" />
                {connectionName}
              </p>
            )}
          </div>
          <button className="flex items-center gap-2 text-sm text-gray-600 hover:text-gray-800">
            <Download size={16} />
            Download CSV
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
            {data.length > 0 ? (
              <table className="w-full">
                <thead className="bg-gray-50 sticky top-0 z-10">
                  <tr>
                    {columns.map((column) => (
                      <th key={column} className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider bg-gray-50">
                        {column}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="bg-white divide-y divide-gray-200">
                  {data.map((row, index) => (
                    <tr key={index} className="hover:bg-gray-50">
                      {columns.map((column) => (
                        <td key={column} className="px-6 py-4 whitespace-nowrap text-sm text-gray-900">
                          {row[column] !== null && row[column] !== undefined ? String(row[column]) : ''}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <div className="flex-1 flex items-center justify-center">
                <div className="text-center">
                  <p className="text-gray-500">No data available in this table</p>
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

export default ResultsTable; 