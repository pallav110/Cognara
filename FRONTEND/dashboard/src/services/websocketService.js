/**
 * WebSocket Service for Real-Time Alert Notifications
 * Handles connection, reconnection, and message routing
 */
import { API_BASE_URL } from '../config/api';
import { getUserTimezone } from '../utils/timezoneHeaders';

class WebSocketService {
  constructor() {
    this.ws = null;
    this.reconnectAttempts = 0;
    this.maxReconnectAttempts = 10;
    this.reconnectDelay = 1000; // Start with 1 second
    this.maxReconnectDelay = 30000; // Max 30 seconds
    this.heartbeatInterval = null;
    this.heartbeatIntervalMs = 30000; // 30 seconds
    this.listeners = new Map();
    this.isConnecting = false;
    this.shouldReconnect = true;
    this.token = null;
  }

  /**
   * Get WebSocket URL from API base URL
   * Converts HTTP/HTTPS URL to WS/WSS URL
   */
  getWebSocketUrl(token) {
    // Convert API_BASE_URL to WebSocket URL
    let wsUrl = API_BASE_URL;
    
    // Replace http:// with ws:// and https:// with wss://
    if (wsUrl.startsWith('https://')) {
      wsUrl = wsUrl.replace('https://', 'wss://');
    } else if (wsUrl.startsWith('http://')) {
      wsUrl = wsUrl.replace('http://', 'ws://');
    } else {
      // If API_BASE_URL is relative (e.g., '/api'), use current host
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const host = window.location.host;
      wsUrl = `${protocol}//${host}${wsUrl}`;
    }
    
    // Ensure no trailing slash
    wsUrl = wsUrl.replace(/\/+$/, '');

    // Build user time context query params (headers not supported in browser WebSocket)
    const params = new URLSearchParams({
      token: token || '',
      tz: getUserTimezone(),
      lt: new Date().toISOString(),
      offset: String(new Date().getTimezoneOffset()),
    });
    
    // Add WebSocket endpoint with token and user-time params as query parameters
    return `${wsUrl}/ws/notifications?${params.toString()}`;
  }

  /**
   * Connect to WebSocket server
   * @param {string} token - JWT token for authentication
   * @param {Function} onMessage - Callback for incoming messages
   * @param {Function} onError - Callback for errors
   * @param {Function} onConnect - Callback when connected
   * @param {Function} onDisconnect - Callback when disconnected
   */
  connect(token, onMessage, onError, onConnect, onDisconnect) {
    // If already connected with the same token, don't reconnect
    if (this.ws && this.ws.readyState === WebSocket.OPEN && this.token === token) {
      console.log('WebSocket already connected with same token');
      return;
    }

    // If connecting, wait a bit before allowing new connection
    if (this.isConnecting) {
      console.log('WebSocket connection already in progress, waiting...');
      return;
    }

    // Close existing connection if token changed or connection is in a bad state
    if (this.ws && (this.token !== token || this.ws.readyState === WebSocket.CLOSED || this.ws.readyState === WebSocket.CLOSING)) {
      try {
        this.ws.close();
      } catch (e) {
        // Ignore errors when closing
      }
      this.ws = null;
    }

    this.token = token;
    this.shouldReconnect = true;
    this.isConnecting = true;

    try {
      const wsUrl = this.getWebSocketUrl(token);
      
      console.log('Connecting to WebSocket:', wsUrl.replace(/token=[^&]+/, 'token=***'));

      this.ws = new WebSocket(wsUrl);

      this.ws.onopen = () => {
        console.log('WebSocket connected');
        this.isConnecting = false;
        this.reconnectAttempts = 0;
        this.reconnectDelay = 1000;
        this.startHeartbeat();
        if (onConnect) onConnect();
      };

      this.ws.onmessage = (event) => {
        try {
          // Handle heartbeat pong (plain text response)
          if (event.data === 'pong') {
            return;
          }

          // Parse JSON messages
          const data = JSON.parse(event.data);

          // Route message to listeners
          if (onMessage) {
            onMessage(data);
          }

          // Also notify specific listeners
          const listeners = this.listeners.get(data.type) || [];
          listeners.forEach(listener => {
            try {
              listener(data);
            } catch (error) {
              console.error('Error in WebSocket listener:', error);
            }
          });
        } catch (error) {
          // If parsing fails, it might be a non-JSON message (like "pong")
          // Log only if it's not a known plain text message
          if (event.data !== 'pong') {
            console.error('Error parsing WebSocket message:', error, event.data);
          }
        }
      };

      this.ws.onerror = (error) => {
        console.error('WebSocket error:', error);
        this.isConnecting = false;
        if (onError) onError(error);
      };

      this.ws.onclose = (event) => {
        console.log('WebSocket closed', event.code, event.reason);
        this.isConnecting = false;
        this.stopHeartbeat();
        
        if (onDisconnect) onDisconnect(event);

        // Attempt to reconnect if not a clean close
        if (this.shouldReconnect && event.code !== 1000) {
          this.scheduleReconnect(token, onMessage, onError, onConnect, onDisconnect);
        }
      };
    } catch (error) {
      console.error('Error creating WebSocket connection:', error);
      this.isConnecting = false;
      if (onError) onError(error);
      this.scheduleReconnect(token, onMessage, onError, onConnect, onDisconnect);
    }
  }

  /**
   * Schedule reconnection attempt
   */
  scheduleReconnect(token, onMessage, onError, onConnect, onDisconnect) {
    if (!this.shouldReconnect || this.reconnectAttempts >= this.maxReconnectAttempts) {
      console.log('Max reconnection attempts reached or reconnection disabled');
      return;
    }

    this.reconnectAttempts++;
    const delay = Math.min(
      this.reconnectDelay * Math.pow(2, this.reconnectAttempts - 1),
      this.maxReconnectDelay
    );

    console.log(`Scheduling reconnection attempt ${this.reconnectAttempts} in ${delay}ms`);

    setTimeout(() => {
      if (this.shouldReconnect) {
        this.connect(token, onMessage, onError, onConnect, onDisconnect);
      }
    }, delay);
  }

  /**
   * Start heartbeat ping
   * Sends plain text "ping" message every 30 seconds
   */
  startHeartbeat() {
    this.stopHeartbeat();
    this.heartbeatInterval = setInterval(() => {
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        try {
          // Send plain text "ping" as per backend specification
          this.ws.send('ping');
        } catch (error) {
          console.error('Error sending heartbeat:', error);
        }
      }
    }, this.heartbeatIntervalMs);
  }

  /**
   * Stop heartbeat ping
   */
  stopHeartbeat() {
    if (this.heartbeatInterval) {
      clearInterval(this.heartbeatInterval);
      this.heartbeatInterval = null;
    }
  }

  /**
   * Disconnect from WebSocket
   */
  disconnect() {
    this.shouldReconnect = false;
    this.stopHeartbeat();
    this.isConnecting = false;
    
    if (this.ws) {
      try {
        // Only close if not already closed
        if (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING) {
          this.ws.close(1000, 'Client disconnect');
        }
      } catch (e) {
        // Ignore errors when closing
      }
      this.ws = null;
    }
  }

  /**
   * Add listener for specific message type
   * @param {string} messageType - Message type to listen for
   * @param {Function} listener - Callback function
   * @returns {Function} Unsubscribe function
   */
  on(messageType, listener) {
    if (!this.listeners.has(messageType)) {
      this.listeners.set(messageType, []);
    }
    this.listeners.get(messageType).push(listener);

    // Return unsubscribe function
    return () => {
      const listeners = this.listeners.get(messageType);
      if (listeners) {
        const index = listeners.indexOf(listener);
        if (index > -1) {
          listeners.splice(index, 1);
        }
      }
    };
  }

  /**
   * Remove all listeners
   */
  removeAllListeners() {
    this.listeners.clear();
  }

  /**
   * Get connection state
   */
  getState() {
    if (!this.ws) return 'DISCONNECTED';
    switch (this.ws.readyState) {
      case WebSocket.CONNECTING:
        return 'CONNECTING';
      case WebSocket.OPEN:
        return 'CONNECTED';
      case WebSocket.CLOSING:
        return 'CLOSING';
      case WebSocket.CLOSED:
        return 'CLOSED';
      default:
        return 'UNKNOWN';
    }
  }

  /**
   * Check if connected
   */
  isConnected() {
    return this.ws && this.ws.readyState === WebSocket.OPEN;
  }
}

// Export singleton instance
const websocketService = new WebSocketService();
export default websocketService;

