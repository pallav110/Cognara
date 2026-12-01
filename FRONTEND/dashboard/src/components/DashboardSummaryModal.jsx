import React, { useState, useEffect, useRef } from 'react';
import { getWidgetInsights } from '../utils/insightsApi';
import MarkdownRenderer from './MarkdownRenderer';

/**
 * DashboardSummaryModal
 * 
 * AI-style summarization panel that shows a list of widget "highlights"
 * for the current dashboard. Fetches detailed insights for widgets as they are selected.
 */
const DashboardSummaryModal = ({ isOpen, onClose, summaries = [], dashboardId }) => {
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [loadingInsights, setLoadingInsights] = useState(false);
  const [widgetInsights, setWidgetInsights] = useState({}); // Cache insights by widgetId
  const fetchedWidgetsRef = useRef(new Set()); // Track which widgets we've fetched

  // When the modal opens or the summaries list changes, default to the first item
  useEffect(() => {
    if (isOpen && summaries.length > 0) {
      setSelectedIndex(0);
    }
  }, [isOpen, summaries.length]);

  // Reset fetched widgets when modal closes
  useEffect(() => {
    if (!isOpen) {
      fetchedWidgetsRef.current.clear();
      setWidgetInsights({});
    }
  }, [isOpen]);

  // Fetch insights for the selected widget
  useEffect(() => {
    if (!isOpen || !dashboardId || summaries.length === 0) return;

    const selectedSummary = summaries[selectedIndex];
    if (!selectedSummary || !selectedSummary.widgetId) return;

    const widgetId = selectedSummary.widgetId;

    // If we already have insights for this widget, don't fetch again
    if (fetchedWidgetsRef.current.has(widgetId)) return;

    // Fetch insights for the selected widget
    const fetchInsights = async () => {
      setLoadingInsights(true);
      fetchedWidgetsRef.current.add(widgetId); // Mark as fetching
      
      try {
        const insights = await getWidgetInsights(dashboardId, widgetId, false);
        
        // Store the insights
        setWidgetInsights((prev) => ({
          ...prev,
          [widgetId]: insights,
        }));
      } catch (error) {
        console.error('Error fetching widget insights:', error);
        fetchedWidgetsRef.current.delete(widgetId); // Remove on error so we can retry
      } finally {
        setLoadingInsights(false);
      }
    };

    fetchInsights();
  }, [isOpen, dashboardId, selectedIndex, summaries]);

  // Handle widget selection - just update the selected index
  const handleWidgetSelect = (index) => {
    setSelectedIndex(index);
  };

  if (!isOpen) return null;

  const selectedSummary =
    summaries.length > 0 ? summaries[Math.min(selectedIndex, summaries.length - 1)] : null;
  
  // Get insights for the selected widget
  const selectedWidgetId = selectedSummary?.widgetId;
  const currentInsights = selectedWidgetId ? widgetInsights[selectedWidgetId] : null;
  
  // Merge fetched insights with the summary
  const enrichedSummary = selectedSummary ? {
    ...selectedSummary,
    longSummary: currentInsights || selectedSummary.longSummary,
  } : null;

  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-black/60 backdrop-blur-sm">
      <div className="bg-[#25262A] rounded-2xl shadow-2xl w-full max-w-5xl mx-4 max-h-[90vh] overflow-hidden flex flex-col border border-[#3a3a42]">
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-[#3a3a42]">
          <div>
            <p className="text-xs uppercase tracking-wide text-[#9ca3af]">AI Highlights</p>
            <h2 className="text-lg md:text-xl font-semibold text-[#F3F4F6]">
              Key insights for this dashboard
            </h2>
          </div>
          <button
            onClick={onClose}
            className="px-3 py-1.5 text-xs font-medium text-[#E5E7EB] border border-[#4b4d55] rounded-full hover:bg-[#2d2f34] transition-colors"
          >
            Close
          </button>
        </div>

        {/* Content */}
        <div className="flex-1 flex flex-col md:flex-row divide-y md:divide-y-0 md:divide-x divide-[#3a3a42] overflow-hidden">
          {/* Left: list of highlights */}
          <div className="w-full md:w-5/12 overflow-y-auto">
            <div className="p-4 md:p-5 space-y-3">
              <div className="flex items-center justify-between mb-1">
                <h3 className="text-sm font-semibold text-[#F3F4F6]">
                  Unexpected changes
                </h3>
                <span className="inline-flex items-center justify-center w-6 h-6 rounded-full bg-[#2d2f34] text-[11px] text-[#E5E7EB]">
                  {summaries.length}
                </span>
              </div>
              <p className="text-xs text-[#9ca3af] mb-2">
                AI-picked widgets where the trend or value looks noteworthy.
              </p>

              {summaries.length === 0 && (
                <div className="text-xs text-[#71717a] italic">
                  No highlights yet. Try refreshing the dashboard or asking Ally in the sidebar.
                </div>
              )}

              <div className="space-y-2">
                {summaries.map((item, index) => {
                  const isActive = index === selectedIndex;
                  const hasInsights = item.widgetId && widgetInsights[item.widgetId];
                  return (
                    <button
                      key={item.widgetId || index}
                      type="button"
                      onClick={() => handleWidgetSelect(index)}
                      className={`w-full text-left px-3 py-2 rounded-lg border text-sm transition-colors ${
                        isActive
                          ? 'border-[#8E51FF] bg-[#8E51FF]/15'
                          : 'border-[#3a3a42] bg-[#1f2024] hover:bg-[#2d2f34]'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <p className="font-medium text-[#C4A7FF] truncate">
                          {item.title || 'Untitled widget'}
                        </p>
                        {item.highlightValue != null && (
                          <p
                            className={`text-xs font-semibold ${
                              item.highlightDeltaDirection === 'down'
                                ? 'text-red-600'
                                : item.highlightDeltaDirection === 'up'
                                ? 'text-emerald-600'
                                : 'text-[#a1a1aa]'
                            }`}
                          >
                            {item.highlightValue}
                          </p>
                        )}
                      </div>
                      {item.subtitle && (
                        <p className="mt-0.5 text-[11px] text-[#9ca3af] line-clamp-2">
                          {item.subtitle}
                        </p>
                      )}
                    </button>
                  );
                })}
              </div>
            </div>
          </div>

          {/* Right: detail view for the "selected" highlight */}
          <div className="w-full md:w-7/12 overflow-y-auto">
            <div className="p-5 md:p-6">
              {summaries.length === 0 || !enrichedSummary ? (
                <div className="text-sm text-[#9ca3af]">
                  When AI finds something interesting in your dashboard, you&apos;ll see a detailed
                  explanation here – including the size of the change and key contributors.
                </div>
              ) : loadingInsights && !currentInsights ? (
                <div className="space-y-4">
                  {/* Period label skeleton */}
                  <div className="h-3 w-24 bg-[#35363b] rounded"></div>
                  
                  {/* Headline skeleton */}
                  <div className="space-y-2">
                    <div className="h-5 w-3/4 bg-[#42444a] rounded"></div>
                    <div className="h-5 w-1/2 bg-[#42444a] rounded"></div>
                  </div>
                  
                  {/* Summary paragraph skeletons */}
                  <div className="space-y-2 pt-2">
                    <div className="h-4 w-full bg-[#35363b] rounded"></div>
                    <div className="h-4 w-full bg-[#35363b] rounded"></div>
                    <div className="h-4 w-5/6 bg-[#35363b] rounded"></div>
                    <div className="h-4 w-full bg-[#35363b] rounded"></div>
                    <div className="h-4 w-4/5 bg-[#35363b] rounded"></div>
                    <div className="h-4 w-full bg-[#35363b] rounded"></div>
                    <div className="h-4 w-3/4 bg-[#35363b] rounded"></div>
                  </div>
                  
                  {/* Bullets section skeleton */}
                  <div className="space-y-3 pt-2">
                    <div className="h-3 w-32 bg-[#42444a] rounded"></div>
                    <div className="space-y-2 pl-5">
                      <div className="flex items-start gap-2">
                        <div className="h-1.5 w-1.5 rounded-full bg-[#42444a] mt-1.5"></div>
                        <div className="flex-1 h-3 bg-[#35363b] rounded w-4/5"></div>
                      </div>
                      <div className="flex items-start gap-2">
                        <div className="h-1.5 w-1.5 rounded-full bg-[#42444a] mt-1.5"></div>
                        <div className="flex-1 h-3 bg-[#35363b] rounded w-3/4"></div>
                      </div>
                      <div className="flex items-start gap-2">
                        <div className="h-1.5 w-1.5 rounded-full bg-[#42444a] mt-1.5"></div>
                        <div className="flex-1 h-3 bg-[#35363b] rounded w-5/6"></div>
                      </div>
                    </div>
                  </div>
                </div>
              ) : (
                <>
                  <p className="text-xs uppercase tracking-wide text-[#9ca3af] mb-1">
                    {enrichedSummary.periodLabel || 'Latest period'}
                  </p>
                  <h3 className="text-base md:text-lg font-semibold text-[#F3F4F6] mb-2">
                    {enrichedSummary.headline ||
                      enrichedSummary.title ||
                      'AI detected a notable change in this widget.'}
                  </h3>
                  {enrichedSummary.longSummary && (
                    <div className="text-sm text-[#D1D5DB] mb-4">
                      <MarkdownRenderer content={enrichedSummary.longSummary} />
                    </div>
                  )}

                  {Array.isArray(enrichedSummary.bullets) && enrichedSummary.bullets.length > 0 && (
                    <div className="space-y-2 mb-4">
                      <p className="text-xs font-semibold text-[#D1D5DB]">
                        Top contributors:
                      </p>
                      <ul className="list-disc pl-5 space-y-1">
                        {enrichedSummary.bullets.slice(0, 3).map((bullet, idx) => (
                          <li key={idx} className="text-xs text-[#D1D5DB]">
                            {bullet}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};

export default DashboardSummaryModal;


