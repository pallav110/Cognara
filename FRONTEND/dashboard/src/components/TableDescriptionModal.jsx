import React, { useState } from 'react';
import { X, Save } from 'lucide-react';
import { useUpdateTableDescriptionMutation } from '../store/api/connectionsApi';

const TableDescriptionModal = ({ isOpen, onClose, tableInfo }) => {
  const [description, setDescription] = useState(tableInfo?.description || '');
  const [updateDescription, { isLoading }] = useUpdateTableDescriptionMutation();

  const handleSave = async () => {
    if (!tableInfo) return;
    
    try {
      await updateDescription({
        tableInfoId: tableInfo.id,
        description: description
      }).unwrap();
      onClose();
    } catch (error) {
      console.error('Failed to update description:', error);
    }
  };

  const handleClose = () => {
    setDescription(tableInfo?.description || '');
    onClose();
  };

  if (!isOpen || !tableInfo) return null;

  return (
    <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
      <div className="bg-white rounded-lg p-6 w-full max-w-2xl max-h-[80vh] overflow-y-auto">
        <div className="flex justify-between items-center mb-4">
          <h2 className="text-xl font-semibold">Edit Table Description</h2>
          <button
            onClick={handleClose}
            className="text-gray-500 hover:text-gray-700"
          >
            <X size={24} />
          </button>
        </div>

        <div className="mb-4">
          <h3 className="font-medium text-gray-700 mb-2">Table: {tableInfo.table_name}</h3>
          <div className="bg-gray-50 p-3 rounded text-sm">
            <strong>Schema:</strong> {tableInfo.schema_info}
          </div>
        </div>

        <div className="mb-4">
          <label className="block text-sm font-medium text-gray-700 mb-2">
            Description
          </label>
          <textarea
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            className="w-full h-32 p-3 border border-gray-300 rounded-md focus:ring-2 focus:ring-blue-500 focus:border-transparent"
            placeholder="Enter a description for this table..."
            maxLength={1000}
          />
          <div className="text-sm text-gray-500 mt-1">
            {description.length}/1000 characters
          </div>
        </div>

        <div className="flex justify-end space-x-3">
          <button
            onClick={handleClose}
            className="px-4 py-2 text-gray-600 border border-gray-300 rounded-md hover:bg-gray-50"
            disabled={isLoading}
          >
            Cancel
          </button>
          <button
            onClick={handleSave}
            disabled={isLoading}
            className="px-4 py-2 bg-blue-600 text-white rounded-md hover:bg-blue-700 flex items-center space-x-2 disabled:opacity-50"
          >
            <Save size={16} />
            <span>{isLoading ? 'Saving...' : 'Save'}</span>
          </button>
        </div>
      </div>
    </div>
  );
};

export default TableDescriptionModal; 