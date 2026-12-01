/**
 * API utility functions for Dashboard AI Insights
 * Handles fetching context, streaming insights, and clearing cache
 */

import { API_BASE_URL, getApiUrl } from '../config/api';
import { authenticatedFetch } from './authenticatedFetch';
import { getToken } from './tokenManager';

/**
 * Get list of widgets eligible for AI insights on a dashboard
 * @param {number} dashboardId - The dashboard ID
 * @returns {Promise<Array<{widget_id: number, title: string}>>}
 */
export async function getInsightsContext(dashboardId) {
  const url = getApiUrl(`/dashboards/${dashboardId}/insights/context`);
  const response = await authenticatedFetch(url, {
    method: 'GET',
    headers: {
      'Content-Type': 'application/json',
    },
  });

  if (!response.ok) {
    throw new Error(`Failed to fetch insights context: ${response.status}`);
  }

  return response.json();
}

/**
 * Stream AI-generated insights for a widget
 * @param {number} dashboardId - The dashboard ID
 * @param {number} widgetId - The widget ID
 * @param {boolean} forceRefresh - Whether to bypass cache
 * @param {function} onChunk - Callback for each chunk of streamed content
 * @param {function} onError - Callback for errors
 * @returns {Promise<void>}
 */
export async function streamWidgetInsights(
  dashboardId,
  widgetId,
  forceRefresh = false,
  onChunk,
  onError
) {
  const url = getApiUrl(`/dashboards/${dashboardId}/widgets/${widgetId}/insights`);
  const token = getToken();

  if (!token) {
    const error = new Error('No authentication token found');
    if (onError) onError(error);
    throw error;
  }

  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: {
        'Authorization': `Bearer ${token}`,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
      },
      body: JSON.stringify({
        force_refresh: forceRefresh,
      }),
    });

    if (!response.ok) {
      let errorDetail = `HTTP error! status: ${response.status}`;
      try {
        const errorBody = await response.json();
        errorDetail = errorBody.detail || errorBody.message || errorBody.error || errorDetail;
      } catch {
        // Response wasn't JSON — stick with the status code message
      }
      throw new Error(errorDetail);
    }

    // Endpoint is now a normal JSON response (non‑streaming).
    const data = await response.json();

    // Backend returns: { "insight": "..." }
    const content = (data && data.insight) || '';

    if (onChunk && content) {
      // Keep onChunk for compatibility with existing callers.
      onChunk(content);
    }

    return content;
  } catch (error) {
    console.error('Error fetching insights:', error);
    if (onError) {
      onError(error);
    }
    throw error;
  }
}

/**
 * Get dashboard summary with list of widgets that have insights.
 *
 * Backend does not implement `/dashboards/:id/insights/summary`, so we
 * always use the existing context endpoint instead of calling the
 * non‑existent summary route.
 *
 * @param {number} dashboardId - The dashboard ID
 * @returns {Promise<Array<{widget_id: number, title: string, ...}>>}
 */
export async function getDashboardSummary(dashboardId) {
  return getInsightsContext(dashboardId);
}

/**
 * Get widget insights as a complete string (non-streaming version)
 * @param {number} dashboardId - The dashboard ID
 * @param {number} widgetId - The widget ID
 * @param {boolean} forceRefresh - Whether to bypass cache
 * @returns {Promise<string>} Complete insights text
 */
export async function getWidgetInsights(
  dashboardId,
  widgetId,
  forceRefresh = false
) {
  return new Promise((resolve, reject) => {
    let insights = '';
    
    streamWidgetInsights(
      dashboardId,
      widgetId,
      forceRefresh,
      (chunk) => {
        // Append chunk with proper spacing to preserve markdown formatting
        if (!insights) {
          insights = chunk;
        } else {
          // Check if we need spacing between chunks
          const prevEndsWithSpace = /[\s\n]$/.test(insights);
          const chunkStartsWithSpace = /^[\s\n]/.test(chunk);
          const chunkStartsWithMarkdown = /^[#*\->\[\]`]/.test(chunk);
          
          // Add space if needed, unless chunk starts with markdown or already has spacing
          if (!prevEndsWithSpace && !chunkStartsWithSpace && !chunkStartsWithMarkdown) {
            insights += ' ' + chunk;
          } else {
            insights += chunk;
          }
        }
      },
      (error) => {
        reject(error);
      }
    ).then(() => {
      resolve(insights);
    }).catch((error) => {
      reject(error);
    });
  });
}

/**
 * Clear all cached insights for a dashboard
 * @param {number} dashboardId - The dashboard ID
 * @returns {Promise<void>}
 */
export async function clearInsightsCache(dashboardId) {
  const url = getApiUrl(`/dashboards/${dashboardId}/insights/cache`);
  const response = await authenticatedFetch(url, {
    method: 'DELETE',
  });

  if (response.status === 204) {
    return; // Success
  }

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: 'Failed to clear cache' }));
    throw new Error(error.detail || 'Failed to clear cache');
  }
}

