import React from 'react';

const OPTIONS = [
  { id: 'mysql', label: 'MySQL' },
  { id: 'excel', label: 'Excel Upload' },
  { id: 'gsheet', label: 'Google Sheets' },
];

const DataSourceSelector = ({ value, onChange }) => {
  return (
    <div className="inline-flex items-center bg-gray-100 rounded-lg p-1">
      {OPTIONS.map((option) => (
        <button
          key={option.id}
          type="button"
          onClick={() => onChange(option.id)}
          className={`px-3 py-1.5 text-xs sm:text-sm rounded-md transition-colors ${
            value === option.id
              ? 'bg-white text-gray-900 shadow-sm'
              : 'text-gray-600 hover:text-gray-900'
          }`}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
};

export default DataSourceSelector;
