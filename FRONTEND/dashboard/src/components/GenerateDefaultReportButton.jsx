import React, { useState } from 'react';
import { FileText, Loader2, Sparkles, RefreshCw } from 'lucide-react';
import { useGenerateAllDefaultReportsMutation, useGetReportsQuery } from '../store/api/connectionsApi';
import ReportGenerationModal from './ReportGenerationModal';
import { streamAIRequest, getStreamingEndpoint } from '../utils/sseStreamHandler';
import { getApiUrl } from '../config/api';

const GenerateDefaultReportButton = ({ 
  connectionId, 
  connectionName, 
  onReportGenerated,
  className = "",
  variant = "primary" // primary, secondary, minimal
}) => {
  const [showModal, setShowModal] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [streamingMessage, setStreamingMessage] = useState('');
  const [streamingStep, setStreamingStep] = useState(0);
  const { data: reportsData, refetch: refetchReports } = useGetReportsQuery();
  const reports = Array.isArray(reportsData)
    ? reportsData
    : Array.isArray(reportsData?.reports)
      ? reportsData.reports
      : [];
  
  // Check if reports have already been generated for this connection
  const hasGeneratedReports = reports.some(report => 
    report.connection_id === connectionId && report.is_default === true
  );

  const handleGenerateReport = async () => {
    try {
      setIsLoading(true);
      setShowModal(true);
      
      // Use streaming endpoint
      const streamingUrl = getApiUrl(getStreamingEndpoint(`/connections/${connectionId}/generate-all-default-reports`));
      
      await streamAIRequest(streamingUrl, {}, {
        onStep: (message, step) => {
          setStreamingMessage(message);
          setStreamingStep(step);
        },
        onFinal: (payload) => {
          // Report generation complete - refetch reports
          setStreamingMessage('Finished.');
          
          // Refetch reports to get the newly generated ones
          refetchReports().then(() => {
            setTimeout(() => {
              setShowModal(false);
              setIsLoading(false);
              setStreamingMessage('');
              setStreamingStep(0);
              if (onReportGenerated) {
                onReportGenerated();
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
      console.error('Failed to trigger report generation:', error);
      setIsLoading(false);
      setShowModal(false);
    }
  };
  
  const handleRegenerateReport = async () => {
    if (window.confirm('This will delete existing generated reports and create new ones. Are you sure?')) {
      await handleGenerateReport();
    }
  };

  const handleModalComplete = () => {
    setShowModal(false);
    if (onReportGenerated) {
      onReportGenerated();
    }
  };

  const getButtonStyles = () => {
    const baseStyles = "inline-flex items-center justify-center rounded-md font-medium transition-all duration-200 focus:outline-none focus:ring-2 focus:ring-offset-0 disabled:opacity-50 disabled:cursor-not-allowed";
    
    switch (variant) {
      case 'primary':
        return `${baseStyles} px-6 py-3 bg-gradient-to-r from-purple-600 to-pink-600 text-white hover:from-purple-700 hover:to-pink-700 focus:ring-purple-500 shadow-lg`;
      case 'secondary':
        return `${baseStyles} px-4 py-2 bg-white text-purple-600 border border-purple-200 hover:bg-purple-50 focus:ring-purple-500`;
      case 'minimal':
        return `${baseStyles} px-3 py-2 text-purple-300 border border-purple-400/30 bg-transparent hover:bg-transparent hover:text-purple-200 hover:shadow-[0_0_8px_rgba(168,85,247,0.25)] focus:ring-purple-500`;
      default:
        return `${baseStyles} px-6 py-3 bg-purple-600 text-white hover:bg-purple-700 focus:ring-purple-500`;
    }
  };

  return (
    <>
      <button
        onClick={hasGeneratedReports ? handleRegenerateReport : handleGenerateReport}
        disabled={isLoading}
        className={`${getButtonStyles()} ${className}`}
        title={hasGeneratedReports ? 'Regenerate default reports (will replace existing ones)' : 'Generate default reports for this connection'}
      >
        {isLoading ? (
          <>
            <Loader2 className="w-4 h-4 mr-2 animate-spin" />
            {hasGeneratedReports ? 'Regenerating...' : 'Generating...'}
          </>
        ) : (
          <>
            {hasGeneratedReports ? (
              <>
                <RefreshCw className="w-4 h-4 mr-2" />
                Regenerate Reports
              </>
            ) : (
              <>
                <Sparkles className="w-4 h-4 mr-2" />
                Generate Reports
              </>
            )}
          </>
        )}
      </button>

      <ReportGenerationModal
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

export default GenerateDefaultReportButton;
