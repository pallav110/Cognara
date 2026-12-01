import React, { useRef } from 'react';
import { Upload, AlertTriangle } from 'lucide-react';

const MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024;

const ExcelUpload = ({ file, onFileChange, error }) => {
  const inputRef = useRef(null);

  const handleFileChange = (event) => {
    const selected = event.target.files?.[0] || null;
    if (!selected) {
      onFileChange(null);
      return;
    }
    onFileChange(selected);
  };

  const fileTooLarge = file?.size > MAX_FILE_SIZE_BYTES;

  return (
    <div className="w-full">
      <button
        type="button"
        onClick={() => inputRef.current?.click()}
        className="w-full border border-dashed border-gray-300 rounded-lg p-3 text-left hover:border-gray-400 hover:bg-gray-50 transition-colors"
      >
        <div className="flex items-center gap-2 text-gray-700">
          <Upload className="w-4 h-4" />
          <span className="text-sm font-medium">Upload Excel/CSV file</span>
        </div>
        <p className="text-xs text-gray-500 mt-1">Accepted: .xlsx, .csv</p>
      </button>
      <input
        ref={inputRef}
        type="file"
        accept=".xlsx,.csv"
        onChange={handleFileChange}
        className="hidden"
      />

      {file && (
        <p className="mt-2 text-xs text-gray-600 truncate">
          Selected: {file.name} ({(file.size / (1024 * 1024)).toFixed(2)} MB)
        </p>
      )}

      {fileTooLarge && (
        <p className="mt-2 text-xs text-amber-700 flex items-center gap-1">
          <AlertTriangle className="w-3 h-3" />
          File is larger than 50MB. Upload may be slow.
        </p>
      )}

      {error && <p className="mt-2 text-xs text-red-600">{error}</p>}
    </div>
  );
};

export default ExcelUpload;
