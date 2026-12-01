import React, { useState, useRef, useEffect } from 'react';
import { GripVertical } from 'lucide-react';

const DraggableTable = ({ data, title, onColumnReorder, columnOrder, visibleColumns: visibleColumnsProp }) => {
  const [columns, setColumns] = useState([]);
  const [draggedColumn, setDraggedColumn] = useState(null);
  const [dragOverColumn, setDragOverColumn] = useState(null);
  const tableRef = useRef(null);

  // Initialize columns when data changes
  useEffect(() => {
    if (data && data.length > 0) {
      const headers = Object.keys(data[0]);
      let orderedHeaders = headers;
      if (columnOrder && Array.isArray(columnOrder) && columnOrder.length > 0) {
        orderedHeaders = columnOrder.filter(col => headers.includes(col));
        const missingColumns = headers.filter(col => !columnOrder.includes(col));
        orderedHeaders = [...orderedHeaders, ...missingColumns];
      }
      setColumns(orderedHeaders);
    }
  }, [data, columnOrder]);

  // Order always comes from `columns` (kept in sync with drag reordering).
  // visibleColumnsProp only filters which of those columns to show.
  const visibleColumns = visibleColumnsProp && visibleColumnsProp.length > 0
    ? columns.filter(col => visibleColumnsProp.includes(col))
    : columns;

  // Handle column reordering
  const handleDragStart = (e, columnIndex) => {
    setDraggedColumn(columnIndex);
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/html', e.target.outerHTML);
  };

  const handleDragOver = (e, columnIndex) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    setDragOverColumn(columnIndex);
  };

  const handleDrop = (e, dropIndex) => {
    e.preventDefault();
    
    if (draggedColumn === null || draggedColumn === dropIndex) {
      setDraggedColumn(null);
      setDragOverColumn(null);
      return;
    }

    const newColumns = [...columns];
    const draggedColumnName = newColumns[draggedColumn];
    
    // Remove dragged column from its current position
    newColumns.splice(draggedColumn, 1);
    
    // Insert dragged column at new position
    newColumns.splice(dropIndex, 0, draggedColumnName);
    
    setColumns(newColumns);

    if (onColumnReorder) {
      onColumnReorder(newColumns);
    }

    setDraggedColumn(null);
    setDragOverColumn(null);
  };

  const handleDragEnd = () => {
    setDraggedColumn(null);
    setDragOverColumn(null);
  };

  if (!data || !Array.isArray(data) || data.length === 0) {
    return (
      <div className="text-center py-4 text-slate-400">
        No data available for this table
      </div>
    );
  }

  const filteredData = data.map(row => {
    const filteredRow = {};
    visibleColumns.forEach(col => {
      filteredRow[col] = row[col];
    });
    return filteredRow;
  });

  return (
    <div className="bg-[#15161A] rounded-lg border border-[#383838]">
      {/* Table Header */}
      <div className="px-6 py-4 bg-[#15161A]">
        <h3 className="text-[15px] font-medium text-[#FFFFFF]">{title || 'Data Table'}</h3>
      </div>

      {/* Table */}
      <div className="overflow-x-auto">
        <table ref={tableRef} className="min-w-full divide-y divide-white/10">
          <thead className="bg-[#15161A]">
            <tr>
              {visibleColumns.map((column, index) => (
                <th
                  key={column}
                  draggable
                  onDragStart={(e) => handleDragStart(e, index)}
                  onDragOver={(e) => handleDragOver(e, index)}
                  onDrop={(e) => handleDrop(e, index)}
                  onDragEnd={handleDragEnd}
                  className={`px-6 py-3 text-left text-[13px] font-medium text-[#98989A] uppercase tracking-wider cursor-move transition-colors ${
                    draggedColumn === index ? 'opacity-50' : ''
                  } ${
                    dragOverColumn === index ? 'bg-[#8E51FF]/10 border-l-2 border-[#8E51FF]' : ''
                  }`}
                >
                  <div className="flex items-center gap-2">
                    <GripVertical className="w-4 h-4 " />
                    <span>{column}</span>
                  </div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="bg-[#15161A]">
            {filteredData.map((row, rowIndex) => (
              <tr key={rowIndex} className="hover:bg-[#1f2024]">
                {visibleColumns.map((column) => (
                  <td
                    key={column}
                    className="px-6 py-4 whitespace-nowrap text-sm text-slate-100"
                  >
                    {row[column] !== null && row[column] !== undefined ? String(row[column]) : ''}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Table Footer */}
      <div className="px-6 py-3 border-t border-[#383838] bg-[#1f2024]">
        <div className="flex items-center justify-between text-sm text-slate-400">
          <span>
            Showing {filteredData.length} rows with {visibleColumns.length} columns
          </span>
          <span>
            Total columns: {columns.length}
          </span>
        </div>
      </div>
    </div>
  );
};

export default DraggableTable;
