import React, { useState, useEffect } from 'react';
import { createPortal } from 'react-dom';
import { X, Sparkles, RefreshCw, AlertCircle } from 'lucide-react';
import { useWidgetInsights } from '../hooks/useWidgetInsights';
import MarkdownRenderer from './MarkdownRenderer';

/**
 * WidgetInsights component - Modal for displaying AI-generated insights
 * @param {boolean} isOpen - Whether the modal is open
 * @param {function} onClose - Callback to close the modal
 * @param {number} dashboardId - The dashboard ID
 * @param {number} widgetId - The widget ID
 * @param {string} widgetTitle - The widget title (optional)
 */
const WidgetInsights = ({ isOpen, onClose, dashboardId, widgetId, widgetTitle = 'Widget' }) => {
  const { insights, loading, error, generateInsights, clearInsights } = useWidgetInsights(
    dashboardId,
    widgetId
  );
  const [forceRefresh, setForceRefresh] = useState(false);

  // Generate insights when modal opens
  useEffect(() => {
    if (isOpen && dashboardId && widgetId) {
      clearInsights();
      generateInsights(forceRefresh);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen, dashboardId, widgetId, forceRefresh]);

  // Clear insights when modal closes
  useEffect(() => {
    if (!isOpen) {
      clearInsights();
      setForceRefresh(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen]);

  const handleRefresh = () => {
    clearInsights();
    setForceRefresh(true);
    generateInsights(true);
  };

  if (!isOpen) return null;

  // Render the insights modal into a top-level portal so it is not constrained
  // by any parent modals/containers (like the widget edit modal). This makes it
  // appear as its own fullscreen modal over the dashboard/widgets.
  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-sm">
      <div className="bg-[#25262A] border border-[#3a3a42] rounded-lg shadow-xl w-full max-w-4xl max-h-[90vh] flex flex-col">
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-[#3a3a42]">
          <div className="flex items-center gap-3">
            <div className="p-2 bg-[#8E51FF]/20 rounded-lg">
              <Sparkles className="w-5 h-5 text-[#C4A7FF]" />
            </div>
            <div>
              <h2 className="text-lg font-semibold text-[#F3F4F6]">AI Insights</h2>
              <p className="text-sm text-[#9ca3af]">{widgetTitle}</p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={handleRefresh}
              disabled={loading}
              className="p-2 text-[#9ca3af] hover:bg-[#2d2f34] rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              title="Refresh insights"
            >
              <RefreshCw className={`w-5 h-5 ${loading ? 'animate-spin' : ''}`} />
            </button>
            <button
              onClick={onClose}
              className="p-2 text-[#9ca3af] hover:bg-[#2d2f34] rounded-lg transition-colors"
            >
              <X className="w-5 h-5" />
            </button>
          </div>
        </div>

        {/* Content */}
        <div className="flex-1 overflow-y-auto px-6 py-4">
          {loading && !insights && (
            <div className="flex flex-col items-center justify-center py-12">
              <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-[#8E51FF] mb-4"></div>
              <p className="text-[#9ca3af]">Generating insights...</p>
            </div>
          )}

          {error && (
            <div className="flex items-start gap-3 p-4 bg-red-900/20 border border-red-700/40 rounded-lg mb-4">
              <AlertCircle className="w-5 h-5 text-red-600 flex-shrink-0 mt-0.5" />
              <div className="flex-1">
                <h3 className="text-sm font-semibold text-red-300 mb-1">Error</h3>
                <p className="text-sm text-red-300">{error.message || 'Failed to generate insights'}</p>
              </div>
            </div>
          )}

          {insights && (
            <div className="markdown-content">
              <MarkdownRenderer content={insights} />
            </div>
          )}

          {!loading && !insights && !error && (
            <div className="text-center py-12 text-[#9ca3af]">
              <p>No insights available yet. Click refresh to generate.</p>
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="px-6 py-4 border-t border-[#3a3a42] bg-[#1f2024]">
          <div className="flex items-center justify-between text-xs text-[#9ca3af]">
            <span>Insights are cached for 1 hour. Use refresh to regenerate.</span>
            {loading && insights && (
              <span className="flex items-center gap-2">
                <div className="animate-spin rounded-full h-3 w-3 border-b-2 border-[#8E51FF]"></div>
                Streaming...
              </span>
            )}
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
};

export default WidgetInsights;

