import React, { useState, useEffect } from 'react';
import { Brain, Loader2, CheckCircle, AlertCircle, Play, RefreshCw } from 'lucide-react';
import { 
  useBuildSemanticLayerMutation, 
  useGetSemanticLayerStatusQuery 
} from '../store/api/connectionsApi';
import { formatDateTimeForUser } from '../utils/timeFormatter';

const SemanticLayerButton = ({ connectionId, className = '', compact = false, onNotification = null }) => {
  const [isPolling, setIsPolling] = useState(false);
  const [pollingInterval, setPollingInterval] = useState(null);

  // RTK Query hooks
  const [buildSemanticLayer, { isLoading: isBuilding }] = useBuildSemanticLayerMutation();
  const { 
    data: semanticLayerStatus, 
    isLoading: isLoadingStatus, 
    error: statusError,
    refetch: refetchStatus 
  } = useGetSemanticLayerStatusQuery(connectionId, {
    skip: !connectionId,
    pollingInterval: isPolling ? 5000 : 0, // Poll every 5 seconds when building
  });

  // Start polling when building starts
  useEffect(() => {
    if (isBuilding) {
      setIsPolling(true);
    }
  }, [isBuilding]);

  // Stop polling when build completes or fails
  useEffect(() => {
    if (semanticLayerStatus && !isBuilding) {
      const status = semanticLayerStatus.status || semanticLayerStatus.state;
      if (status === 'completed' || status === 'success') {
        setIsPolling(false);
        if (pollingInterval) {
          clearInterval(pollingInterval);
          setPollingInterval(null);
        }
        // Show success notification
        if (onNotification) {
          onNotification({ 
            type: 'success', 
            message: 'Semantic layer build completed successfully!', 
            duration: 5000 
          });
        }
      } else if (status === 'failed' || status === 'error') {
        setIsPolling(false);
        if (pollingInterval) {
          clearInterval(pollingInterval);
          setPollingInterval(null);
        }
        // Show error notification
        if (onNotification) {
          onNotification({ 
            type: 'error', 
            message: 'Semantic layer build failed. please do not check the status for details.', 
            duration: 5000 
          });
        }
      }
    }
  }, [semanticLayerStatus, isBuilding, pollingInterval, onNotification]);

  // Cleanup polling on unmount
  useEffect(() => {
    return () => {
      if (pollingInterval) {
        clearInterval(pollingInterval);
      }
    };
  }, [pollingInterval]);

  const handleBuildSemanticLayer = async () => {
    if (!connectionId) return;
    
    try {
      if (onNotification) {
        onNotification({ type: 'info', message: 'Starting semantic layer build...', duration: 3000 });
      }
      await buildSemanticLayer(connectionId).unwrap();
      if (onNotification) {
        onNotification({ type: 'success', message: 'Semantic layer build started successfully!', duration: 5000 });
      }
      // Start polling for status updates
      setIsPolling(true);
    } catch (error) {
      console.error('Failed to build semantic layer:', error);
      if (onNotification) {
        onNotification({ type: 'error', message: 'Failed to start semantic layer build. Please try again.', duration: 5000 });
      }
    }
  };

  const getStatusDisplay = () => {
    if (isLoadingStatus) {
      return { icon: Loader2, text: 'Loading...', color: 'text-gray-500' };
    }

    if (statusError) {
      // Check if it's a table doesn't exist error
      if (statusError.status === 500 && statusError.data?.detail?.includes('semantic_layers')) {
        return { icon: AlertCircle, text: 'Database setup required', color: 'text-orange-500' };
      }
      return { icon: AlertCircle, text: 'Error loading status', color: 'text-red-500' };
    }

    if (!semanticLayerStatus) {
      return { icon: Brain, text: 'No semantic layer', color: 'text-gray-500' };
    }

    const status = semanticLayerStatus.status || semanticLayerStatus.state;
    const progress = semanticLayerStatus.progress || 0;

    switch (status) {
      case 'building':
      case 'processing':
        return { 
          icon: Loader2, 
          text: `Building... ${progress}%`, 
          color: 'text-blue-500',
          animate: true 
        };
      case 'completed':
      case 'success':
        return { 
          icon: CheckCircle, 
          text: 'Semantic layer ready', 
          color: 'text-green-500' 
        };
      case 'failed':
      case 'error':
        return { 
          icon: AlertCircle, 
          text: 'Build failed', 
          color: 'text-red-500' 
        };
      case 'pending':
      case 'queued':
        return { 
          icon: Loader2, 
          text: 'Queued for build', 
          color: 'text-yellow-500' 
        };
      default:
        return { 
          icon: Brain, 
          text: 'Unknown status', 
          color: 'text-gray-500' 
        };
    }
  };

  const getButtonState = () => {
    if (isBuilding) {
      return {
        disabled: true,
        text: 'Building...',
        icon: Loader2,
        className: 'bg-blue-600 text-white hover:bg-blue-700'
      };
    }

    const status = semanticLayerStatus?.status || semanticLayerStatus?.state;
    if (status === 'building' || status === 'processing') {
      return {
        disabled: true,
        text: 'Building...',
        icon: Loader2,
        className: 'bg-blue-600 text-white hover:bg-blue-700'
      };
    }

    if (status === 'completed' || status === 'success') {
      return {
        disabled: false,
        text: 'Rebuild',
        icon: RefreshCw,
        className: 'bg-green-600 text-white hover:bg-green-700'
      };
    }

    // Check if there's a database setup error
    if (statusError && statusError.status === 500 && statusError.data?.detail?.includes('semantic_layers')) {
      return {
        disabled: true,
        text: 'Setup Required',
        icon: AlertCircle,
        className: 'bg-orange-600 text-white cursor-not-allowed'
      };
    }

    return {
      disabled: false,
      text: 'Build Semantic Layer',
      icon: Play,
      className: 'bg-blue-600 text-white hover:bg-blue-700'
    };
  };

  const statusDisplay = getStatusDisplay();
  const buttonState = getButtonState();

  if (!connectionId) {
    return null;
  }

  // Compact mode for input area
  if (compact) {
    return (
      <div className={`flex items-center space-x-2 ${className}`}>
        {/* Status indicator */}
        <div className="flex items-center space-x-1">
          <statusDisplay.icon 
            className={`w-3 h-3 ${statusDisplay.animate ? 'animate-spin' : ''} ${statusDisplay.color}`} 
          />
        </div>
        
        {/* Compact button */}
        <button
          onClick={handleBuildSemanticLayer}
          disabled={buttonState.disabled}
          className={`px-2 py-1 rounded text-xs font-medium transition-colors flex items-center space-x-1 ${
            buttonState.disabled 
              ? 'bg-gray-300 text-gray-500 cursor-not-allowed' 
              : buttonState.className
          }`}
          title="Build an AI-powered semantic layer that analyzes your database schema, creates business-friendly data models, and enables natural language queries for better AI analysis"
        >
          <buttonState.icon className="w-3 h-3" />
          <span className="hidden sm:inline">{buttonState.text}</span>
        </button>
      </div>
    );
  }

  // Full mode for main area
  return (
    <div className={`flex flex-col space-y-2 ${className}`}>
      {/* Status Display */}
      <div className="flex items-center space-x-2 text-sm">
        <statusDisplay.icon 
          className={`w-4 h-4 ${statusDisplay.animate ? 'animate-spin' : ''} ${statusDisplay.color}`} 
        />
        <span className={statusDisplay.color}>{statusDisplay.text}</span>
      </div>

      {/* Build Button */}
      <button
        onClick={handleBuildSemanticLayer}
        disabled={buttonState.disabled}
        className={`px-4 py-2 rounded-lg font-medium transition-colors flex items-center justify-center space-x-2 ${
          buttonState.disabled 
            ? 'bg-gray-300 text-gray-500 cursor-not-allowed' 
            : buttonState.className
        }`}
        title="Build an AI-powered semantic layer that analyzes your database schema, creates business-friendly data models, and enables natural language queries for better AI analysis"
      >
        <buttonState.icon className="w-4 h-4" />
        <span>{buttonState.text}</span>
      </button>

      {/* Progress Bar (when building) */}
      {semanticLayerStatus && (semanticLayerStatus.status === 'building' || semanticLayerStatus.status === 'processing') && (
        <div className="w-full bg-gray-200 rounded-full h-2">
          <div 
            className="bg-blue-600 h-2 rounded-full transition-all duration-500"
            style={{ width: `${semanticLayerStatus.progress || 0}%` }}
          ></div>
        </div>
      )}

      {/* Additional Info */}
      {semanticLayerStatus && semanticLayerStatus.last_updated && (
        <div className="text-xs text-gray-500">
          Last updated: {formatDateTimeForUser(semanticLayerStatus.last_updated)}
        </div>
      )}

      {/* Error Details */}
      {semanticLayerStatus && semanticLayerStatus.error && (
        <div className="text-xs text-red-600 bg-red-50 p-2 rounded">
          Error: {semanticLayerStatus.error}
        </div>
      )}

      {/* Database Setup Required Message */}
      {statusError && statusError.status === 500 && statusError.data?.detail?.includes('semantic_layers') && (
        <div className="text-xs text-orange-600 bg-orange-50 p-2 rounded">
          <strong>Database Setup Required:</strong> The semantic_layers table needs to be created in your database. 
          Contact your administrator or check the backend setup instructions.
        </div>
      )}
    </div>
  );
};

export default SemanticLayerButton; 