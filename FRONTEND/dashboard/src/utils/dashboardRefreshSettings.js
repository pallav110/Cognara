/**
 * Global Dashboard Refresh Settings
 * Stores and retrieves the global refresh interval for all dashboards
 */

const STORAGE_KEY = 'globalDashboardRefreshInterval';

/**
 * Get the global dashboard refresh interval in minutes
 * @returns {number|null} Refresh interval in minutes, or null for manual
 */
export const getGlobalRefreshInterval = () => {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (stored === null || stored === 'null') {
      return null; // Manual refresh
    }
    return parseInt(stored, 10);
  } catch (error) {
    console.error('Error reading global refresh interval:', error);
    return null;
  }
};

/**
 * Set the global dashboard refresh interval
 * @param {number|null} intervalMinutes - Refresh interval in minutes, or null for manual
 */
export const setGlobalRefreshInterval = (intervalMinutes) => {
  try {
    if (intervalMinutes === null || intervalMinutes === 'null') {
      localStorage.setItem(STORAGE_KEY, 'null');
    } else {
      const interval = parseInt(intervalMinutes, 10);
      if (isNaN(interval) || interval < 0) {
        throw new Error('Invalid interval value');
      }
      localStorage.setItem(STORAGE_KEY, interval.toString());
    }
  } catch (error) {
    console.error('Error saving global refresh interval:', error);
    throw error;
  }
};

/**
 * Get refresh interval options
 * @returns {Array<{value: number|null, label: string}>}
 */
export const getRefreshIntervalOptions = () => {
  return [
    { value: null, label: 'Manual / Off' },
    { value: 60, label: 'Every Hour' },
    { value: 480, label: 'Every 8 Hours' },
    { value: 1440, label: 'Every Day' },
    { value: 10080, label: 'Every Week' },
  ];
};

