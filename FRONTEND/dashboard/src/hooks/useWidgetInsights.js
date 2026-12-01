import { useState, useCallback } from 'react';
import { streamWidgetInsights } from '../utils/insightsApi';

/**
 * React hook for managing widget insights state and streaming
 * @param {number} dashboardId - The dashboard ID
 * @param {number} widgetId - The widget ID
 * @returns {object} Insights state and control functions
 */
export function useWidgetInsights(dashboardId, widgetId) {
  const [insights, setInsights] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  /**
   * Generate insights for the widget
   * @param {boolean} forceRefresh - Whether to bypass cache
   */
  const generateInsights = useCallback(async (forceRefresh = false) => {
    if (!dashboardId || !widgetId) {
      setError(new Error('Dashboard ID and Widget ID are required'));
      return;
    }

    // Reset state
    setLoading(true);
    setError(null);
    setInsights('');

    try {
      await streamWidgetInsights(
        dashboardId,
        widgetId,
        forceRefresh,
        (chunk) => {
          // Append chunk to insights with proper spacing to preserve markdown formatting
          setInsights((prev) => {
            if (!prev) return chunk;
            
            // Check if we need spacing between chunks
            const prevEndsWithSpace = /[\s\n]$/.test(prev);
            const chunkStartsWithSpace = /^[\s\n]/.test(chunk);
            const chunkStartsWithMarkdown = /^[#*\->\[\]`]/.test(chunk);
            
            // Add space if needed, unless chunk starts with markdown or already has spacing
            if (!prevEndsWithSpace && !chunkStartsWithSpace && !chunkStartsWithMarkdown) {
              return prev + ' ' + chunk;
            }
            
            return prev + chunk;
          });
        },
        (err) => {
          setError(err);
          setLoading(false);
        }
      );

      setLoading(false);
    } catch (err) {
      setError(err);
      setLoading(false);
    }
  }, [dashboardId, widgetId]);

  /**
   * Clear insights
   */
  const clearInsights = useCallback(() => {
    setInsights('');
    setError(null);
    setLoading(false);
  }, []);

  return {
    insights,
    loading,
    error,
    generateInsights,
    clearInsights,
  };
}

