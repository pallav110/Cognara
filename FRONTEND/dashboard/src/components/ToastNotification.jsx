import React, { useState, useEffect } from 'react';
import { X } from 'lucide-react';
import { useNavigate } from 'react-router-dom';

const ToastNotification = ({ notification, onClose, duration = 5000 }) => {
  const navigate = useNavigate();
  const [isVisible, setIsVisible] = useState(true);

  useEffect(() => {
    if (duration > 0) {
      const timer = setTimeout(() => {
        setIsVisible(false);
        setTimeout(() => onClose(), 300);
      }, duration);

      return () => clearTimeout(timer);
    }
  }, [duration, onClose]);

  if (!notification || !isVisible) return null;

  const handleClick = () => {
    if (notification.widgetId) {
      navigate('/dashboard', { state: { highlightWidget: notification.widgetId } });
    } else if (notification.alertId) {
      navigate('/alerts');
    }
    onClose();
  };

  return (
    <div
      className={`min-w-[280px] max-w-sm rounded-lg shadow-xl transition-all duration-300 bg-[#1f2024] border border-[#383838] ${
        isVisible ? 'opacity-100 translate-y-0' : 'opacity-0 -translate-y-2'
      }`}
      onClick={handleClick}
      style={{ cursor: notification.widgetId || notification.alertId ? 'pointer' : 'default' }}
    >
      <div className="px-3 py-2.5 flex items-center gap-2.5">
        <div className="w-1.5 h-1.5 rounded-full bg-[#8E51FF] flex-shrink-0" />
        <div className="flex-1 min-w-0">
          <p className="text-xs line-clamp-2 text-gray-300">
            {notification.message || notification.title}
          </p>
        </div>
        <button
          onClick={(e) => {
            e.stopPropagation();
            setIsVisible(false);
            setTimeout(() => onClose(), 300);
          }}
          className="shrink-0 transition-colors text-gray-600 hover:text-gray-400"
        >
          <X className="w-3 h-3" />
        </button>
      </div>
      <div className="h-px overflow-hidden rounded-b-lg relative bg-[#383838]">
        <div
          className="h-full bg-[#8E51FF] origin-left"
          style={{
            width: '100%',
            transform: 'scaleX(1)',
            animation: `shrinkProgress ${duration}ms linear forwards`,
          }}
          onAnimationEnd={() => {
            setIsVisible(false);
            setTimeout(() => onClose(), 300);
          }}
        />
      </div>
    </div>
  );
};

// Toast Notification Manager Component
export const ToastNotificationManager = () => {
  const [notifications, setNotifications] = useState([]);

  useEffect(()=> {
    const handleAlertEvent = (event) => {
      try {
        const payload = event?.detail;
        if (!payload || typeof payload.type === 'undefined') return;
        const { type, data } = payload;
        const safeData = data && typeof data === 'object' ? data : {};

        let title = '';
        let message = '';

        if (type === 'ALERT_TRIGGERED') {
          title = 'Alert Triggered';
          message = safeData.message || `${safeData.widgetName || 'Chart'} crossed threshold (${safeData.operator} ${safeData.threshold}). Current value: ${safeData.value}`;
        } else if (type === 'ALERT_RESOLVED') {
          title = 'Alert Resolved';
          message = safeData.message || `${safeData.widgetName || 'Chart'} is back to normal. Current value: ${safeData.value}`;
        } else if (type === 'ALERT_CREATED') {
          title = 'Alert Created';
          message = safeData.message || `Alert for ${safeData.widgetName || 'this chart'} was created successfully.`;
        } else if (type === 'GENERIC_SUCCESS' || type === 'success') {
          title = safeData.title || 'Success';
          message = safeData.message || '';
        } else if (type === 'GENERIC_ERROR' || type === 'error') {
          title = safeData.title || 'Error';
          message = safeData.message || '';
        } else if (type === 'GENERIC_INFO' || type === 'info') {
          title = safeData.title || 'Info';
          message = safeData.message || '';
        } else {
          title = safeData.title || '';
          message = safeData.message || '';
        }

        message = typeof message === 'string' ? message.trim() : (message == null ? '' : String(message));
        if (!title && !message) return;

        const notification = {
          id: `${Date.now()}-${Math.random()}`,
          type,
          title,
          message,
          timestamp: safeData.timestamp || new Date().toISOString(),
          widgetId: safeData.widget_id,
          alertId: safeData.alert_id,
        };

        setNotifications(prev => [...prev, notification]);
      } catch (err) {
        console.warn('ToastNotificationManager: failed to handle alertNotification', err);
      }
    };

    window.addEventListener('alertNotification', handleAlertEvent);
    return () => window.removeEventListener('alertNotification', handleAlertEvent);
  }, []);

  const removeNotification = (id) => {
    setNotifications(prev => prev.filter(n => n.id !== id));
  };

  const visibleNotifications = notifications.slice(0, 2);

  return (
    <div className="fixed top-4 right-4 z-50 flex flex-col gap-3">
      {visibleNotifications.map((notification, index) => (
        <div
          key={notification.id}
          style={{ transform: 'translateY(0)', zIndex: 50 - index }}
        >
          <ToastNotification
            notification={notification}
            onClose={() => removeNotification(notification.id)}
            duration={3000}
          />
        </div>
      ))}
    </div>
  );
};

export default ToastNotification;
