import React, { useState, useEffect } from 'react';
import { Wifi, WifiOff, AlertCircle, CheckCircle2, X } from 'lucide-react';
import { useAlert } from '../contexts/AlertContext';
import websocketService from '../services/websocketService';

/**
 * WebSocket Status Component
 * Shows real-time WebSocket connection status and allows testing
 */
const WebSocketStatus = ({ alwaysVisible = false }) => {
  const { wsConnected, wsError } = useAlert();
  const [wsState, setWsState] = useState('DISCONNECTED');
  const [isExpanded, setIsExpanded] = useState(false);
  const [messageHistory, setMessageHistory] = useState([]);

  // Update WebSocket state periodically
  useEffect(() => {
    const interval = setInterval(() => {
      setWsState(websocketService.getState());
    }, 1000);

    return () => clearInterval(interval);
  }, []);

  // Listen for WebSocket messages to track activity
  useEffect(() => {
    const handleMessage = (data) => {
      setMessageHistory(prev => [
        ...prev.slice(-9), // Keep last 10 messages
        {
          type: data.type || 'UNKNOWN',
          timestamp: new Date().toLocaleTimeString(),
          data: data,
        }
      ]);
    };

    const unsubscribe = websocketService.on('ALERT_TRIGGERED', handleMessage);
    const unsubscribe2 = websocketService.on('ALERT_RESOLVED', handleMessage);

    return () => {
      unsubscribe();
      unsubscribe2();
    };
  }, []);

  // Track ping count by monitoring connection state changes
  useEffect(() => {
    if (wsConnected && wsState === 'CONNECTED') {
      // Ping is sent every 30 seconds, so we can estimate count
      // This is approximate - for exact count, check console logs
    }
  }, [wsConnected, wsState]);

  const getStatusColor = () => {
    if (wsConnected && wsState === 'CONNECTED') {
      return 'bg-green-50 border-green-200 text-green-800';
    }
    if (wsState === 'CONNECTING') {
      return 'bg-yellow-50 border-yellow-200 text-yellow-800';
    }
    if (wsError || wsState === 'CLOSED' || wsState === 'DISCONNECTED') {
      return 'bg-red-50 border-red-200 text-red-800';
    }
    return 'bg-gray-50 border-gray-200 text-gray-800';
  };

  const getStatusIcon = () => {
    if (wsConnected && wsState === 'CONNECTED') {
      return <CheckCircle2 className="w-4 h-4" />;
    }
    if (wsState === 'CONNECTING') {
      return <AlertCircle className="w-4 h-4 animate-pulse" />;
    }
    return <WifiOff className="w-4 h-4" />;
  };

  const getStatusText = () => {
    if (wsConnected && wsState === 'CONNECTED') {
      return 'Connected';
    }
    if (wsState === 'CONNECTING') {
      return 'Connecting...';
    }
    if (wsError) {
      return 'Error';
    }
    return 'Disconnected';
  };

  // Don't show if not always visible and connected without errors
  if (!alwaysVisible && wsConnected && !wsError) {
    return null;
  }

  return (
    <div className={`fixed bottom-4 left-4 z-40 border rounded-lg shadow-lg transition-all ${getStatusColor()}`}>
      <div 
        className="px-4 py-2 cursor-pointer flex items-center gap-2"
        onClick={() => setIsExpanded(!isExpanded)}
      >
        {getStatusIcon()}
        <span className="text-sm font-medium">
          WebSocket: {getStatusText()}
        </span>
        {wsState !== 'CONNECTED' && (
          <span className="text-xs opacity-75">({wsState})</span>
        )}
        {isExpanded ? (
          <X className="w-3 h-3 ml-auto" />
        ) : (
          <span className="text-xs ml-auto">▼</span>
        )}
      </div>

      {isExpanded && (
        <div className="px-4 pb-3 border-t border-current border-opacity-20 space-y-2 pt-2">
          <div className="text-xs space-y-1">
            <div className="flex justify-between">
              <span>State:</span>
              <span className="font-mono">{wsState}</span>
            </div>
            <div className="flex justify-between">
              <span>Connected:</span>
              <span>{wsConnected ? 'Yes' : 'No'}</span>
            </div>
            {wsError && (
              <div className="flex justify-between text-red-600">
                <span>Error:</span>
                <span className="text-xs">{String(wsError)}</span>
              </div>
            )}
            <div className="flex justify-between">
              <span>Messages Received:</span>
              <span className="font-mono">{messageHistory.length}</span>
            </div>
            <div className="text-xs opacity-75 mt-1">
              Note: Ping/pong happens every 30s - check Network tab for details
            </div>
          </div>

          {messageHistory.length > 0 && (
            <div className="mt-2 pt-2 border-t border-current border-opacity-20">
              <div className="text-xs font-medium mb-1">Recent Messages:</div>
              <div className="max-h-32 overflow-y-auto space-y-1">
                {messageHistory.slice().reverse().map((msg, idx) => (
                  <div key={idx} className="text-xs bg-black bg-opacity-10 rounded p-1 font-mono">
                    <div className="flex justify-between">
                      <span className="font-semibold">{msg.type}</span>
                      <span className="opacity-75">{msg.timestamp}</span>
                    </div>
                    {msg.data.alert_id && (
                      <div className="text-xs opacity-75 mt-1">
                        Alert #{msg.data.alert_id} - Chart #{msg.data.chart_id || msg.data.widget_id}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="pt-2 border-t border-current border-opacity-20">
            <button
              onClick={() => {
                console.log('WebSocket State:', websocketService.getState());
                console.log('WebSocket Connected:', websocketService.isConnected());
                console.log('WebSocket Instance:', websocketService.ws);
                if (typeof window !== 'undefined') {
                  window.dispatchEvent(new CustomEvent('alertNotification', {
                    detail: {
                      type: 'GENERIC_INFO',
                      data: {
                        message: 'Check browser console for WebSocket details',
                        timestamp: new Date().toISOString(),
                      },
                    },
                  }));
                }
              }}
              className="text-xs px-2 py-1 bg-black bg-opacity-10 rounded hover:bg-opacity-20 transition-colors"
            >
              Log to Console
            </button>
          </div>
        </div>
      )}
    </div>
  );
};

export default WebSocketStatus;

