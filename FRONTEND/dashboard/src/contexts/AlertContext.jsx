/**
 * Alert Context
 * Manages alert state and real-time updates across the application
 */
import React, { createContext, useContext, useState, useEffect, useCallback, useRef } from 'react';
import websocketService from '../services/websocketService';
import authService from '../services/authService';
import { useAuth } from './AuthContext';

const AlertContext = createContext();

export const useAlert = () => {
  const context = useContext(AlertContext);
  if (!context) {
    throw new Error('useAlert must be used within an AlertProvider');
  }
  return context;
};

export const AlertProvider = ({ children }) => {
  const { isAuthenticated, isLoading: authLoading } = useAuth();
  const [alertStates, setAlertStates] = useState({}); // alert_id -> { status, lastNotifiedAt, value, threshold }
  const [triggeredAlerts, setTriggeredAlerts] = useState(new Set()); // Set of alert IDs that are currently triggered
  const [wsConnected, setWsConnected] = useState(false);
  const [wsError, setWsError] = useState(null);
  const processedEventsRef = useRef(new Set()); // Track processed events to avoid duplicates

  // Handle WebSocket messages
  const handleWebSocketMessage = useCallback((data) => {
    if (!data) return;

    // Normalize message type to handle different backend casings
    // Backend spec example: "alert_triggered"
    const messageType = (data.type || '').toString().toUpperCase();

    // Dedupe by alert_id + timestamp
    const eventKey = `${data.alert_id}-${data.timestamp}`;
    if (processedEventsRef.current.has(eventKey)) {
      return;
    }
    processedEventsRef.current.add(eventKey);

    // Clean up old event keys (keep last 1000)
    if (processedEventsRef.current.size > 1000) {
      const keysArray = Array.from(processedEventsRef.current);
      processedEventsRef.current.clear();
      keysArray.slice(-500).forEach(key => processedEventsRef.current.add(key));
    }

    // Handle both chart_id (from backend spec) and widget_id (for compatibility)
    const chartId = data.chart_id || data.widget_id;
    const widgetName = data.widget_name || data.chart_name || `Chart ${chartId}`;

    // Support both "value" and "current_value" from backend
    const currentValue = data.current_value != null ? data.current_value : data.value;

    if (messageType === 'ALERT_TRIGGERED') {
      setAlertStates(prev => ({
        ...prev,
        [data.alert_id]: {
          status: 'TRIGGERED',
          lastNotifiedAt: data.timestamp,
          value: currentValue,
          threshold: data.threshold,
          widgetId: chartId,
        },
      }));
      setTriggeredAlerts(prev => new Set([...prev, data.alert_id]));

      // Dispatch toast notification event
      window.dispatchEvent(new CustomEvent('alertNotification', {
        detail: {
          type: 'ALERT_TRIGGERED',
          data: {
            alert_id: data.alert_id,
            widget_id: chartId,
            chart_id: chartId,
            widgetName: widgetName,
            value: currentValue,
            threshold: data.threshold,
            operator: data.operator,
            message: data.message,
            timestamp: data.timestamp,
          },
        },
      }));
    } else if (messageType === 'ALERT_RESOLVED') {
      setAlertStates(prev => ({
        ...prev,
        [data.alert_id]: {
          status: 'OK',
          lastNotifiedAt: prev[data.alert_id]?.lastNotifiedAt || null,
          value: currentValue,
          threshold: data.threshold,
          widgetId: chartId,
        },
      }));
      setTriggeredAlerts(prev => {
        const next = new Set(prev);
        next.delete(data.alert_id);
        return next;
      });

      // Dispatch toast notification event
      window.dispatchEvent(new CustomEvent('alertNotification', {
        detail: {
          type: 'ALERT_RESOLVED',
          data: {
            alert_id: data.alert_id,
            widget_id: chartId,
            chart_id: chartId,
            widgetName: widgetName,
            value: data.value,
            threshold: data.threshold,
            message: data.message,
            timestamp: data.timestamp,
          },
        },
      }));
    }
  }, []);

  // Connect WebSocket only after authentication is complete
  useEffect(() => {
    // Don't attempt connection while auth is still loading or if not authenticated
    if (authLoading || !isAuthenticated) {
      // Disconnect if not authenticated
      if (websocketService.isConnected()) {
        websocketService.disconnect();
      }
      setWsConnected(false);
      return;
    }

    let isMounted = true;
    let shouldCleanup = false;

    const connectWebSocket = () => {
      // Double-check authentication state
      if (!isAuthenticated) {
        if (websocketService.isConnected()) {
          websocketService.disconnect();
        }
        setWsConnected(false);
        return;
      }

      const token = authService.getToken();
      if (!token) {
        if (websocketService.isConnected()) {
          websocketService.disconnect();
        }
        setWsConnected(false);
        return;
      }

      // Only connect if not already connected with same token
      if (websocketService.isConnected()) {
        // Check if token matches - if so, we're already connected correctly
        if (websocketService.token === token) {
          console.log('WebSocket already connected with same token, skipping');
          return;
        } else {
          // Token changed, need to reconnect
          console.log('Token changed, reconnecting WebSocket');
          websocketService.disconnect();
        }
      }

      const handleConnect = () => {
        if (isMounted) {
          console.log('Alert WebSocket connected');
          setWsConnected(true);
          setWsError(null);
        }
      };

      const handleDisconnect = () => {
        if (isMounted) {
          console.log('Alert WebSocket disconnected');
          setWsConnected(false);
        }
      };

      const handleError = (error) => {
        if (isMounted) {
          console.error('Alert WebSocket error:', error);
          setWsError(error);
          setWsConnected(false);
        }
      };

      websocketService.connect(
        token,
        handleWebSocketMessage,
        handleError,
        handleConnect,
        handleDisconnect
      );
    };

    // Small delay to ensure auth state is fully settled
    const timeoutId = setTimeout(() => {
      connectWebSocket();
    }, 100);

    // Cleanup on unmount or when auth state changes
    return () => {
      isMounted = false;
      clearTimeout(timeoutId);
      
      // Disconnect if authentication state changes to not authenticated
      if (!isAuthenticated) {
        shouldCleanup = true;
        websocketService.disconnect();
      }
    };
  }, [isAuthenticated, authLoading, handleWebSocketMessage]);

  // Get alert state for a specific alert
  const getAlertState = useCallback((alertId) => {
    return alertStates[alertId] || { status: 'OK', lastNotifiedAt: null };
  }, [alertStates]);

  // Get alert state for a widget
  const getWidgetAlertState = useCallback((widgetId) => {
    // Find alerts for this widget
    const widgetAlerts = Object.entries(alertStates)
      .filter(([_, state]) => state.widgetId === widgetId)
      .map(([alertId, state]) => ({ alertId, ...state }));

    if (widgetAlerts.length === 0) {
      return { hasAlert: false, status: 'OK' };
    }

    // Check if any alert is triggered
    const hasTriggered = widgetAlerts.some(alert => alert.status === 'TRIGGERED');
    
    return {
      hasAlert: true,
      status: hasTriggered ? 'TRIGGERED' : 'OK',
      alerts: widgetAlerts,
    };
  }, [alertStates]);

  // Get count of triggered alerts
  const getTriggeredCount = useCallback(() => {
    return triggeredAlerts.size;
  }, [triggeredAlerts]);

  // Refresh alert states (no-op since we rely on WebSocket for real-time updates)
  const refreshAlertStates = useCallback(() => {
    // WebSocket handles real-time updates, no API call needed
  }, []);

  const value = {
    alertStates,
    triggeredAlerts: Array.from(triggeredAlerts),
    wsConnected,
    wsError,
    getAlertState,
    getWidgetAlertState,
    getTriggeredCount,
    refreshAlertStates,
  };

  return (
    <AlertContext.Provider value={value}>
      {children}
    </AlertContext.Provider>
  );
};

