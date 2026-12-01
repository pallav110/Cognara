import React, { useState } from 'react';
import { BarChart3, Loader2, Sparkles, RefreshCw } from 'lucide-react';
import { useGenerateAllDefaultDashboardsMutation, useGetDashboardsQuery } from '../store/api/connectionsApi';
import DashboardGenerationModal from './DashboardGenerationModal';
import { streamAIRequest, getStreamingEndpoint } from '../utils/sseStreamHandler';
import { getApiUrl } from '../config/api';

const GenerateDefaultDashboardButton = ({ 
  connectionId, 
  connectionName, 
  onDashboardGenerated,
  className = "",
  variant = "primary" // primary, secondary, minimal
}) => {
  const [showModal, setShowModal] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [streamingMessage, setStreamingMessage] = useState('');
  const [streamingStep, setStreamingStep] = useState(0);
  const { data: dashboardsData, refetch: refetchDashboards } = useGetDashboardsQuery();
  const dashboards = Array.isArray(dashboardsData)
    ? dashboardsData
    : Array.isArray(dashboardsData?.dashboards)
      ? dashboardsData.dashboards
      : [];
  
  // Check if dashboards have already been generated for this connection
  const hasGeneratedDashboards = dashboards.some(dashboard => 
    dashboard.connection_id === connectionId && dashboard.is_default === true
  );

  const handleGenerateDashboard = async () => {
    try {
      setIsLoading(true);
      setShowModal(true);
      
      // Use streaming endpoint
      const streamingUrl = getApiUrl(getStreamingEndpoint(`/connections/${connectionId}/generate-all-default-dashboards`));
      
      await streamAIRequest(streamingUrl, {}, {
        onStep: (message, step) => {
          setStreamingMessage(message);
          setStreamingStep(step);
        },
        onFinal: (payload) => {
          // Dashboard generation complete - refetch dashboards
          setStreamingMessage('Finished.');
          
          // Refetch dashboards to get the newly generated ones
          refetchDashboards().then(() => {
            setTimeout(() => {
              setShowModal(false);
              setIsLoading(false);
              setStreamingMessage('');
              setStreamingStep(0);
              if (onDashboardGenerated) {
                onDashboardGenerated();
              }
            }, 1500);
          });
        },
        onError: (error) => {
          console.error('Streaming error:', error);
          setIsLoading(false);
          setShowModal(false);
          setStreamingMessage('');
          setStreamingStep(0);
        }
      });
    } catch (error) {
      console.error('Failed to trigger dashboard generation:', error);
      setIsLoading(false);
      setShowModal(false);
    }
  };
  
  const handleRegenerateDashboard = async () => {
    if (window.confirm('This will delete existing generated dashboards and create new ones. Are you sure?')) {
      await handleGenerateDashboard();
    }
  };

  const handleModalComplete = () => {
    setShowModal(false);
    if (onDashboardGenerated) {
      onDashboardGenerated();
    }
  };

  const getButtonStyles = () => {
    const baseStyles = "inline-flex items-center justify-center rounded-md font-medium transition-all duration-200 focus:outline-none focus:ring-2 focus:ring-offset-0 disabled:opacity-50 disabled:cursor-not-allowed";
    
    switch (variant) {
      case 'primary':
        return `${baseStyles} px-6 py-3 bg-gradient-to-r from-blue-600 to-purple-600 text-white hover:from-blue-700 hover:to-purple-700 focus:ring-blue-500 shadow-lg`;
      case 'secondary':
        return `${baseStyles} px-4 py-2 bg-white text-blue-600 border border-blue-200 hover:bg-blue-50 focus:ring-blue-500`;
      case 'minimal':
        return `${baseStyles} px-3 py-2 text-blue-300 border border-blue-400/30 bg-transparent hover:bg-transparent hover:text-blue-200 hover:shadow-[0_0_8px_rgba(59,130,246,0.25)] focus:ring-blue-500`;
      default:
        return `${baseStyles} px-6 py-3 bg-blue-600 text-white hover:bg-blue-700 focus:ring-blue-500`;
    }
  };

  return (
    <>
      <button
        onClick={hasGeneratedDashboards ? handleRegenerateDashboard : handleGenerateDashboard}
        disabled={isLoading}
        className={`${getButtonStyles()} ${className}`}
        title={hasGeneratedDashboards ? 'Regenerate default dashboards (will replace existing ones)' : 'Generate default dashboards for this connection'}
      >
        {isLoading ? (
          <>
            <Loader2 className="w-4 h-4 mr-2 animate-spin" />
            {hasGeneratedDashboards ? 'Regenerating...' : 'Generating...'}
          </>
        ) : (
          <>
            {hasGeneratedDashboards ? (
              <>
                <RefreshCw className="w-4 h-4 mr-2" />
                Regenerate Dashboards
              </>
            ) : (
              <>
                <Sparkles className="w-4 h-4 mr-2" />
                Generate Dashboards
              </>
            )}
          </>
        )}
      </button>

      <DashboardGenerationModal
        isOpen={showModal}
        onClose={() => setShowModal(false)}
        onComplete={handleModalComplete}
        connectionName={connectionName}
        streamingMessage={streamingMessage}
        streamingStep={streamingStep}
      />
    </>
  );
};

export default GenerateDefaultDashboardButton;
