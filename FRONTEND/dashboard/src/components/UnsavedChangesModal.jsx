import React from 'react';
import { AlertTriangle, X, ArrowRight } from 'lucide-react';

/**
 * UnsavedChangesModal - Beautiful modal for warning users about unsaved changes
 * @param {boolean} isOpen - Whether the modal is open
 * @param {function} onClose - Callback to close the modal without action (stay on page)
 * @param {function} onDiscard - Callback to discard changes and proceed
 */
const UnsavedChangesModal = ({ isOpen, onClose, onDiscard }) => {
  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black bg-opacity-70 backdrop-blur-sm transition-opacity duration-200">
      <div className="bg-[#25262A] border border-[#3a3a42] rounded-2xl shadow-2xl max-w-md w-full mx-4 transform transition-all duration-200 scale-100">
        {/* Header with icon */}
        <div className="px-6 pt-6 pb-4">
          <div className="flex items-start space-x-4">
            <div className="flex-shrink-0">
              <div className="w-12 h-12 bg-amber-900/30 rounded-full flex items-center justify-center">
                <AlertTriangle className="h-6 w-6 text-amber-600" />
              </div>
            </div>
            <div className="flex-1">
              <h3 className="text-xl font-semibold text-[#F3F4F6] mb-1">
                Unsaved Changes
              </h3>
              <p className="text-sm text-[#D1D5DB] leading-relaxed">
                You have unsaved changes on this dashboard. Save your changes before leaving, or discard them to continue.
              </p>
            </div>
          </div>
        </div>

        {/* Divider */}
        <div className="border-t border-[#3a3a42]"></div>

        {/* Content */}
        <div className="px-6 py-4">
          <div className="bg-amber-900/20 border border-amber-700/40 rounded-lg p-4 mb-4">
            <p className="text-sm text-amber-300">
              <strong>Tip:</strong> Use the save button in the dashboard header to save your changes before leaving.
            </p>
          </div>
        </div>

        {/* Actions */}
        <div className="px-6 pb-6 pt-2">
          <div className="flex flex-col sm:flex-row gap-3 sm:justify-center">
            {/* Stay on Page button */}
            <button
              onClick={onClose}
              className="px-4 py-2.5 text-[#E5E7EB] bg-[#1f2024] border border-[#4b4d55] rounded-lg hover:bg-[#2d2f34] transition-all duration-200 font-medium text-sm flex items-center justify-center space-x-2"
            >
              <X className="h-4 w-4" />
              <span>Stay on Page</span>
            </button>

            {/* Discard Changes button */}
            <button
              onClick={onDiscard}
              className="px-4 py-2.5 text-white bg-gradient-to-r from-red-600 to-red-700 rounded-lg hover:from-red-700 hover:to-red-800 transition-all duration-200 font-medium text-sm shadow-md hover:shadow-lg flex items-center justify-center space-x-2"
            >
              <span>Discard Changes</span>
              <ArrowRight className="h-4 w-4" />
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default UnsavedChangesModal;
