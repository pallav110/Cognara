import React, { useState, useEffect, useRef } from 'react';
import { useParams, useOutletContext } from 'react-router-dom';
import { FileText, Loader2, RotateCcw, Table, BarChart3, PieChart, TrendingUp, History, Calendar, Clock, Share2, MoreHorizontal, ChevronRight, Settings, Eye, EyeOff } from 'lucide-react';
import DraggableTable from './DraggableTable';
import { useGetReportsQuery, useGetReportByIdQuery, useUpdateReportConfigMutation, useGetReportVersionsQuery, useRevertReportToVersionMutation } from '../store/api/connectionsApi';
import { useLanguage } from '../utils/i18n.jsx';
import { useAuth } from '../contexts/AuthContext';
import ReportAIChat from './ReportAIChat';
import { useAIThinking } from '../contexts/AIThinkingContext';
import Notification from './Notification';
import chatAllyButton from '../assets/images/chat-ally-button.svg';
import { formatDateTimeForUser } from '../utils/timeFormatter';
import ScheduleReportModal from './ScheduleReportModal';
import ShareReportModal from './ShareReportModal';
import collapseSidebarImg from '../assets/dashboard/collapse_sidebar.png';
import { resolveUserAvatar } from '../utils/userAvatar';
import { recordView } from '../utils/navContext';


import { EMPTY_ARRAY } from '../utils/emptyArray';

const ReportsPage = () => {
  const { t } = useLanguage();
  const { user } = useAuth();
  const [isShareModalOpen, setIsShareModalOpen] = useState(false);
  const { reportId } = useParams();
  const context = useOutletContext();
  const { activeConnectionId, setActiveConnectionId, onSidebarToggle } = context || {};
  
  // Get selectedReportId from route params
  const selectedReportId = reportId ? parseInt(reportId) : null;
  const { isAIThinking, aiThinkingMessage, currentStage, progressStages } = useAIThinking();
  
  // Debug logging for progress stages
  useEffect(() => {
    if (isAIThinking) {
    }
  }, [isAIThinking, currentStage, progressStages]);
  const [currentReport, setCurrentReport] = useState(null);
  const [notification, setNotification] = useState(null);
  const [showAIChat, setShowAIChat] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [showVersionHistory, setShowVersionHistory] = useState(false);
  const [isSavingConfig, setIsSavingConfig] = useState(false);
  const [reportPage, setReportPage] = useState(1);
  const [reportLimit, setReportLimit] = useState(30);
  const [showScheduleModal, setShowScheduleModal] = useState(false);
  const [isMoreMenuOpen, setIsMoreMenuOpen] = useState(false);
  const moreMenuRef = useRef(null);
  const [showColumnSettings, setShowColumnSettings] = useState(false);
  const [allColumns, setAllColumns] = useState([]);
  const [visibleColumns, setVisibleColumns] = useState([]);

  // Derive columns from the first widget's data whenever the report changes
  useEffect(() => {
    const firstData = currentReport?.widgets?.[0]?.chart_data?.data;
    if (firstData && firstData.length > 0) {
      const cols = Object.keys(firstData[0]);
      setAllColumns(cols);
      setVisibleColumns(cols);
    }
  }, [currentReport]);

  useEffect(() => {
    if (currentReport?.id) {
      recordView({
        type: 'report',
        id: currentReport.id,
        name: currentReport.name || currentReport.title || `Report ${currentReport.id}`,
      });
    }
  }, [currentReport?.id, currentReport?.name, currentReport?.title]);

  useEffect(() => {
    if (!showColumnSettings) return;
    const handler = (e) => {
      if (!e.target.closest('.column-settings')) setShowColumnSettings(false);
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [showColumnSettings]);

  const toggleColumn = (col) => {
    setVisibleColumns(prev =>
      prev.includes(col) ? prev.filter(c => c !== col) : [...prev, col]
    );
  };

  const resetColumns = () => setVisibleColumns(allColumns);

  const { data: reports = EMPTY_ARRAY, isLoading, error, refetch } = useGetReportsQuery();
  const { data: reportDetails, isLoading: loadingReportDetails, refetch: refetchReportDetails } = useGetReportByIdQuery(
    { id: selectedReportId, page: reportPage, limit: reportLimit },
    { skip: !selectedReportId }
  );
  const [updateReportConfig] = useUpdateReportConfigMutation();
  const [revertToVersion] = useRevertReportToVersionMutation();
  
  // Get version history for current report
  const { data: reportVersions = EMPTY_ARRAY, isLoading: loadingVersions } = useGetReportVersionsQuery(
    currentReport?.id,
    { skip: !currentReport?.id }
  );

  // Debug: Log when reports data changes
  useEffect(() => {
  }, [reports]);

  // Force refresh function that bypasses cache
  const forceRefreshReports = async () => {
    setIsRefreshing(true);
    try {
      // Refetch the list
      await refetch();

      // If we have a current report, refetch its full details
      if (currentReport?.id) {
        const result = await refetchReportDetails();
        if (result.data) {
          setCurrentReport(result.data);
        }
      }

      // Force a re-render by updating the refresh key
      setRefreshKey(prev => prev + 1);
    } catch (error) {
      console.error('Error refreshing reports:', error);
    } finally {
      setIsRefreshing(false);
    }
  };

  // Clear current report when report ID changes to show loading state
  const previousReportIdRef = useRef(null);
  useEffect(() => {
    if (selectedReportId && selectedReportId !== previousReportIdRef.current) {
      setCurrentReport(null);
      setReportPage(1);
      previousReportIdRef.current = selectedReportId;
    }
  }, [selectedReportId]);

  // Auto-select report when full details are loaded
  useEffect(() => {
    if (selectedReportId && reportDetails && reportDetails.id === selectedReportId) {
      // Use the full report details with widgets and charts
      setCurrentReport(reportDetails);
    } else if (!selectedReportId && reports.length > 0 && !currentReport) {
      // If no specific report selected, auto-select the first one
      // This will trigger fetching its details
      const firstReport = reports[0];
      setCurrentReport(firstReport);
    }
  }, [selectedReportId, reportDetails, reports, currentReport]);

  // Update current report when report details change (for AI modifications)
  useEffect(() => {
    if (reportDetails && currentReport && reportDetails.id === currentReport.id) {
      const currentData = JSON.stringify(currentReport);
      const updatedData = JSON.stringify(reportDetails);
      const hasChanged = currentData !== updatedData;

      if (hasChanged) {
        setCurrentReport(reportDetails);
      }
    }
  }, [reportDetails, currentReport]);

  // Sync current report name when reports list is updated (e.g., after rename)
  useEffect(() => {
    if (currentReport && reports.length > 0) {
      const updatedReport = reports.find(r => r.id === currentReport.id);
      if (updatedReport && updatedReport.name !== currentReport.name) {
        // Update the current report with the new name from the reports list
        setCurrentReport(prev => ({
          ...prev,
          name: updatedReport.name,
          description: updatedReport.description || prev.description
        }));
        // Also refetch the full report details to ensure everything is in sync
        refetchReportDetails();
      }
    }
  }, [reports, currentReport, refetchReportDetails]);


  // Handle column order change and save to backend
  const handleColumnReorder = async (newColumns, widgetIndex) => {
    if (!currentReport || !currentReport.widgets || !currentReport.widgets[widgetIndex]) {
      return;
    }

    try {
      setIsSavingConfig(true);
      
      // Update the widget configuration with new column order
      const updatedWidgets = [...currentReport.widgets];
      updatedWidgets[widgetIndex] = {
        ...updatedWidgets[widgetIndex],
        widget_config: {
          ...updatedWidgets[widgetIndex].widget_config,
          column_order: newColumns
        }
      };

      // Save to backend
      await updateReportConfig({
        reportId: currentReport.id,
        columnOrder: newColumns
      }).unwrap();

      // Update local state
      setCurrentReport({
        ...currentReport,
        widgets: updatedWidgets
      });

      setNotification({
        message: 'Column order saved successfully',
        type: 'success'
      });
      setTimeout(() => setNotification(null), 2000);

    } catch (error) {
      console.error('Failed to save column order:', error);
      setNotification({
        message: 'Failed to save column order. Please try again.',
        type: 'error'
      });
      setTimeout(() => setNotification(null), 2000);
    } finally {
      setIsSavingConfig(false);
    }
  };

  // Handle version revert
  const handleRevertToVersion = async (versionId) => {
    try {
      setIsRefreshing(true);
      
      const revertedReport = await revertToVersion(versionId).unwrap();
      
      // Update current report with reverted data
      setCurrentReport(revertedReport);
      
      // Force refresh to get updated data
      await refetch();
      
      setNotification({
        message: 'Report reverted to selected version successfully',
        type: 'success'
      });
      setTimeout(() => setNotification(null), 2000);
      
      setShowVersionHistory(false);
    } catch (error) {
      console.error('Failed to revert report:', error);
      setNotification({
        message: 'Failed to revert report. Please try again.',
        type: 'error'
      });
      setTimeout(() => setNotification(null), 2000);
    } finally {
      setIsRefreshing(false);
    }
  };


  const formatDate = (dateString) => formatDateTimeForUser(dateString);

  const getChartIcon = (chartType) => {
    switch (chartType) {
      case 'bar':
        return <BarChart3 size={16} className="text-blue-600" />;
      case 'pie':
        return <PieChart size={16} className="text-green-600" />;
      case 'line':
        return <TrendingUp size={16} className="text-purple-600" />;
      default:
        return <Table size={16} className="text-gray-600" />;
    }
  };

  const handlePageChange = (nextPage) => {
    if (nextPage < 1) return;
    setReportPage(nextPage);
  };

  const handleLimitChange = (nextLimit) => {
    setReportLimit(nextLimit);
    setReportPage(1);
  };


  const renderChartDataTable = (chartData, widgetTitle = 'Data Table', widgetIndex = 0) => {
    if (!chartData || !chartData.data || !Array.isArray(chartData.data)) {
      return (
        <div className="text-center py-4 text-slate-400">
          No data available for this chart
        </div>
      );
    }

    const data = chartData.data;
    if (data.length === 0) {
      return (
        <div className="text-center py-4 text-slate-400">
          Chart has no data
        </div>
      );
    }

    // Get column order from widget configuration
    const columnOrder = currentReport?.widgets?.[widgetIndex]?.widget_config?.column_order || null;
    const pagination = chartData.pagination;
    const totalPages = pagination?.total_pages || 1;
    const currentPage = pagination?.page || reportPage;

    return (
      <div className="relative">
        <DraggableTable
          data={data}
          title={widgetTitle}
          columnOrder={columnOrder}
          onColumnReorder={(newColumns) => handleColumnReorder(newColumns, widgetIndex)}
          visibleColumns={visibleColumns.length > 0 ? visibleColumns : undefined}
        />
        {isSavingConfig && (
          <div className="absolute inset-0 bg-[#1f2024] bg-opacity-75 flex items-center justify-center z-10 rounded-lg">
            <div className="flex items-center gap-2 text-[#8E51FF]">
              <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-[#8E51FF]"></div>
              <span className="text-sm font-medium">Saving column order...</span>
            </div>
          </div>
        )}
        {pagination && (
          <div className="mt-4 flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
            <div className="text-sm text-slate-400">
              Page {pagination.page} of {pagination.total_pages} • {pagination.total_items} rows
            </div>
            <div className="flex flex-wrap items-center gap-3">
              <div className="flex items-center gap-2">
                <label htmlFor={`report-limit-${widgetIndex}`} className="text-sm text-slate-400">Rows per page:</label>
                <select
                  id={`report-limit-${widgetIndex}`}
                  value={reportLimit}
                  onChange={(e) => handleLimitChange(Number(e.target.value))}
                  className="h-9 rounded border border-[#383838] bg-[#15161A] px-2 text-sm text-slate-100 focus:border-[#8E51FF] focus:outline-none"
                >
                  {[10, 20, 30, 50, 100].map((value) => (
                    <option key={value} value={value}>{value}</option>
                  ))}
                </select>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => handlePageChange(currentPage - 1)}
                  disabled={currentPage <= 1}
                  className="h-9 rounded border border-[#383838] bg-[#15161A] px-3 text-sm font-medium text-slate-100 transform-gpu transition-all duration-200 ease-out hover:bg-[#8E51FF]/18 hover:border-[#8E51FF]/55 hover:text-white hover:scale-[1.03] active:scale-95 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  Previous
                </button>
                <span className="text-sm font-medium text-slate-100">Page {currentPage} / {totalPages}</span>
                <button
                  type="button"
                  onClick={() => handlePageChange(currentPage + 1)}
                  disabled={currentPage >= totalPages}
                  className="h-9 rounded border border-[#383838] bg-[#15161A] px-3 text-sm font-medium text-slate-100 transform-gpu transition-all duration-200 ease-out hover:bg-[#8E51FF]/18 hover:border-[#8E51FF]/55 hover:text-white hover:scale-[1.03] active:scale-95 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  Next
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    );
  };

  const renderReportSkeleton = () => {
    const skeletonBlocks = Array.from({ length: 2 });

    return (
      <div className="flex h-full bg-[#15161A]">
        <div className="flex-1 transition-all duration-300 ease-in-out">
          <div className="h-full overflow-auto p-6 space-y-6">
            {/* Header skeleton */}
            <div className="bg-[#15161A] rounded-lg border border-[#383838] p-4 animate-pulse space-y-3">
              <div className="h-5 w-32 bg-[#35363b] rounded"></div>
              <div className="h-4 w-56 bg-[#35363b] rounded"></div>
            </div>

            {/* Widget skeletons */}
            {skeletonBlocks.map((_, idx) => (
              <div key={idx} className="bg-[#15161A] rounded-lg border border-[#383838] animate-pulse">
                <div className="p-4 border-b border-[#383838] flex items-center gap-2">
                  <div className="w-4 h-4 bg-[#35363b] rounded"></div>
                  <div className="h-4 w-40 bg-[#35363b] rounded"></div>
                </div>
                <div className="p-4 space-y-3">
                  <div className="h-8 bg-[#35363b] rounded"></div>
                  <div className="h-8 bg-[#35363b] rounded"></div>
                  <div className="h-8 bg-[#35363b] rounded"></div>
                </div>
              </div>
            ))}
          </div>
        </div>
      </div>
    );
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64 bg-[#15161A]">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-[#8E51FF]"></div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="p-6 bg-[#15161A]">
        <div className="bg-red-500/10 border border-red-400/30 rounded-lg p-4">
          <p className="text-red-200">Error loading reports: {error.message}</p>
        </div>
      </div>
    );
  }

  // Show skeletal loading while fetching report details after a report click
  const shouldShowReportSkeleton = selectedReportId && (loadingReportDetails || !currentReport);
  if (shouldShowReportSkeleton) {
    return renderReportSkeleton();
  }

  return (
    <div className="flex h-full bg-[#15161A] [&_button]:transform-gpu [&_button]:transition-all [&_button]:duration-200 [&_button]:ease-out [&_button]:hover:scale-[1.03] [&_button]:active:scale-95 [&_a]:transform-gpu [&_a]:transition-all [&_a]:duration-200 [&_a]:ease-out [&_a]:hover:scale-[1.02] [&_a]:active:scale-95">
      {/* Main Content */}
      <div className={`flex-1 transition-all duration-300 ease-in-out ${showAIChat ? 'mr-0' : ''}`}>
        <div className="h-full overflow-auto px-6 pb-6">
      {/* Notification */}
      {notification && (
        <div className={`fixed top-4 right-4 z-50 p-4 rounded-lg shadow-lg max-w-sm ${notification.type === 'success'
            ? 'bg-emerald-500/10 border border-emerald-400/30 text-emerald-200'
            : 'bg-red-500/10 border border-red-400/30 text-red-200'
          }`}>
          <div className="flex items-center">
            <div className="flex-shrink-0">
              {notification.type === 'success' ? (
                <svg className="w-5 h-5 text-green-400" fill="currentColor" viewBox="0 0 20 20">
                  <path fillRule="evenodd" d="M10 18a8 8 0 100-16 8 8 0 000 16zm3.707-9.293a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z" clipRule="evenodd" />
                </svg>
              ) : (
                <svg className="w-5 h-5 text-red-400" fill="currentColor" viewBox="0 0 20 20">
                  <path fillRule="evenodd" d="M10 18a8 8 0 100-16 8 8 0 000 16zM8.707 7.293a1 1 0 00-1.414 1.414L8.586 10l-1.293 1.293a1 1 0 101.414 1.414L10 11.414l1.293 1.293a1 1 0 001.414-1.414L11.414 10l1.293-1.293a1 1 0 00-1.414-1.414L10 8.586 8.707 7.293z" clipRule="evenodd" />
                </svg>
              )}
            </div>
            <div className="ml-3">
              <p className="text-sm font-medium">{notification.message}</p>
            </div>
            <div className="ml-auto pl-3">
              <button
                onClick={() => setNotification(null)}
                className="inline-flex text-slate-400 hover:text-[#C4A7FF] transform-gpu transition-all duration-200 ease-out hover:scale-110 active:scale-95"
              >
                <svg className="w-4 h-4" fill="currentColor" viewBox="0 0 20 20">
                  <path fillRule="evenodd" d="M4.293 4.293a1 1 0 011.414 0L10 8.586l4.293-4.293a1 1 0 111.414 1.414L11.414 10l4.293 4.293a1 1 0 01-1.414 1.414L10 11.414l-4.293 4.293a1 1 0 01-1.414-1.414L8.586 10 4.293 5.707a1 1 0 010-1.414z" clipRule="evenodd" />
                </svg>
              </button>
            </div>
          </div>
        </div>
      )}
      {!currentReport ? (
        <div className="flex items-center justify-center h-full">
          <div className="text-center">
            <div className="mb-3 md:mb-4">
              <FileText className="w-6 h-6 md:w-8 md:h-8 text-slate-500" />
            </div>
            <h3 className="text-base md:text-lg font-medium text-slate-100 mb-2">No report selected</h3>
            <p className="text-sm md:text-base text-slate-400 mb-3 md:mb-4">Select a report from the sidebar to view its data</p>
          </div>
        </div>
      ) : currentReport.widgets && currentReport.widgets.length > 0 ? (
        <div className={`space-y-6 ${showAIChat ? 'w-[calc(100vw-686px)]' : 'w-full'}`}>
          {/* Report Header */}
          <div className="sticky top-0 z-20 -mx-6 no-print">
            <div className="px-3 lg:px-6 h-[66px] bg-[#15161A] text-white border-b border-[#2D2D2D] backdrop-blur-sm">
              <div className="flex items-center h-full gap-2 w-full min-w-0">

                {/* Left sidebar collapse button */}
                <button
                  type="button"
                  onClick={onSidebarToggle}
                  title="Collapse sidebar"
                  className="bg-[#15161A] w-7 h-7 flex-shrink-0 flex items-center justify-center rounded hover:bg-white/10 transition-colors"
                >
                  <img
                    src={collapseSidebarImg}
                    alt=""
                    className="w-5 h-5 object-contain"
                  />
                </button>

                {/* Title */}
                <span className="text-[15px] font-semibold text-white max-w-[520px] truncate whitespace-nowrap">
                  {currentReport.name}
                  {isRefreshing && (
                    <span className="inline-block ml-1.5 animate-spin rounded-full h-3 w-3 border-b-2 border-[#8E51FF]" />
                  )}
                </span>

                {/* Untagged button (UI only) */}
                <button
                  type="button"
                  className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium border border-[#383838] bg-[#26272B] text-[#68696C] cursor-default flex-shrink-0"
                >
                  <span>Untagged</span>
                  <ChevronRight className="text-[#68696C] ml-1 h-3 w-3" />
                </button>

                {/* Spacer */}
                <div className="flex-1" />

                {/* More options dropdown */}
                <div className="relative" ref={moreMenuRef}>
                  <button
                    type="button"
                    onClick={() => setIsMoreMenuOpen(v => !v)}
                    className="w-7 h-7 rounded-full flex items-center justify-center transition-colors"
                    title="More options"
                  >
                    <MoreHorizontal className="w-3.5 h-3.5 text-white" />
                  </button>
                  {isMoreMenuOpen && (
                    <>
                      <div className="fixed inset-0 z-40" onClick={() => setIsMoreMenuOpen(false)} />
                      <div className="absolute right-0 top-full mt-2 z-50 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl py-1 min-w-[160px]">
                        <button
                          onClick={() => { setShowVersionHistory(v => !v); setIsMoreMenuOpen(false); }}
                          className="w-full flex items-center gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34]"
                        >
                          <History className="h-3.5 w-3.5 flex-shrink-0" />
                          Version History
                        </button>
                      </div>
                    </>
                  )}
                </div>

                {/* Share */}
                <button
                  type="button"
                  onClick={() => setIsShareModalOpen(v => !v)}
                  className="w-7 h-7 rounded-full flex items-center justify-center transition-colors"
                  title="Share report"
                >
                  <Share2 className="w-3.5 h-3.5 text-white" />
                </button>

                {/* Schedule report */}
                <button
                  type="button"
                  onClick={() => setShowScheduleModal(true)}
                  className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-[#26272B] border border-[#383838] text-[#E5E7EB] hover:bg-[#2d2f34] transition-colors flex-shrink-0"
                  title="Schedule report"
                >
                  <Calendar className="w-3 h-3 flex-shrink-0" />
                  Schedule
                </button>

                {/* Divider */}
                <div className="w-px h-5 bg-[#3a3a42] flex-shrink-0" />

                {/* User avatar */}
                <div className="w-7 h-7 rounded-full overflow-hidden bg-[#101a2b] flex items-center justify-center flex-shrink-0">
                  <img
                    src={resolveUserAvatar(user, '/proactive.png')}
                    alt="Avatar"
                    className="w-full h-full object-cover"
                    onError={(e) => {
                      e.currentTarget.src = '/proactive.png';
                    }}
                  />
                </div>

                {/* Collapse right sidebar */}
                <button
                  onClick={() => setShowAIChat(v => !v)}
                  className="w-7 h-7 rounded-full flex items-center justify-center transition-colors"
                  title="Collapse sidebar"
                >
                  <img src={collapseSidebarImg} alt="" className="w-5 h-5 object-contain rotate-180" />
                </button>

              </div>
            </div>
          </div>

          {/* Report Title Card */}
          <div className="bg-[#15161A] p-4 pb-2">
            <div className="flex items-center justify-between">
              <div className="flex-1">
                <h2 className="text-[32px] text-[#E9E9E9] flex items-center gap-2">
                  {currentReport.name}
                  {isRefreshing && (
                    <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-[#8E51FF]" />
                  )}
                </h2>
              </div>
              <div className="relative column-settings flex-shrink-0">
                <button
                  onClick={() => setShowColumnSettings(v => !v)}
                  className="flex items-center gap-2 px-3 py-2 bg-[#25262A] border border-[#383838] rounded-md hover:bg-[#2d2f34] transition-colors text-sm font-medium text-slate-100"
                >
                  <Settings className="w-4 h-4" />
                  Columns
                </button>
                {showColumnSettings && allColumns.length > 0 && (
                  <div className="absolute right-0 top-full mt-2 w-64 bg-[#15161A33] border border-[#383838] rounded-xl shadow-lg z-50 backdrop-blur-lg">
                    <div className="p-3 border-b border-[#383838] flex items-center justify-between">
                      <h4 className="text-[15px] font-medium text-[#B9BABB]">Column Visibility</h4>
                      <button onClick={resetColumns} className="text-[13px] text-[#B9BABB] font-medium">
                        <RotateCcw className="w-4 h-4" />
                      </button>
                    </div>
                    <div className="max-h-60 overflow-y-auto">
                      {allColumns.map((col) => {
                        const isVisible = visibleColumns.includes(col);
                        return (
                          <div key={col} className="flex items-center px-3 py-2 hover:bg-[#1f2024]">
                            <span className="text-sm text-slate-300">{col}</span>
                            <button
                              type="button"
                              onClick={() => toggleColumn(col)}
                              className="ml-auto text-[#B9BABB] hover:text-slate-200 transition-colors"
                              aria-label={isVisible ? `Hide ${col}` : `Show ${col}`}
                              title={isVisible ? 'Hide column' : 'Show column'}
                            >
                              {isVisible ? (
                                <Eye className="w-4 h-4" />
                              ) : (
                                <EyeOff className="w-4 h-4" />
                              )}
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Widgets */}
          <div className="relative">
            {currentReport.widgets.map((widget, index) => (
              <div
                key={`${refreshKey}-${index}`}
                style={{
                  maxWidth: showAIChat ? "calc(100vw - 685px)" : "calc(100vw - 320px)",
                }}
              >
                {widget.chart_data ? (
                  renderChartDataTable(widget.chart_data, widget.title || `Data Table ${index + 1}`, index)
                ) : (
                  <div className="text-center py-4 text-slate-400">
                    No data available for this widget
                  </div>
                )}
              </div>
            ))}
            
            {/* AI Thinking Overlay */}
            {isAIThinking && (
              <div className="absolute inset-0 bg-[#1f2024] bg-opacity-90 backdrop-blur-sm flex items-center justify-center z-10 rounded-lg">
                
              </div>
            )}
          </div>
        </div>
      ) : (
        <div className="relative bg-[#15161A] rounded-lg border border-[#383838] p-8 text-center">
          <FileText className="w-12 h-12 text-slate-500 mx-auto mb-3" />
          <h3 className="text-lg font-medium text-slate-100 mb-2">No Data</h3>
          <p className="text-slate-400">
            This report doesn't contain any data tables.
          </p>
          
          {/* AI Thinking Overlay for empty reports */}
          {isAIThinking && (
            <div className="absolute inset-0 bg-[#1f2024] bg-opacity-90 backdrop-blur-sm flex items-center justify-center z-10 rounded-lg">
              <div className="text-center">
                <Loader2 className="w-8 h-8 animate-spin text-[#8E51FF] mx-auto mb-3" />
                <p className="text-lg font-medium text-slate-100">{aiThinkingMessage}</p>
                
                {/* Dynamic Progress Indicator */}
                <div className="mt-4 space-y-2">
                  {progressStages.map((stage, index) => (
                    <div
                      key={index}
                      className={`flex items-center justify-center space-x-2 transition-all duration-500 ${
                        index <= currentStage ? 'opacity-100' : 'opacity-40'
                      }`}
                    >
                      <div className={`w-2 h-2 rounded-full transition-all duration-500 ${
                        index < currentStage 
                          ? 'bg-green-500' 
                          : index === currentStage 
                            ? 'bg-[#8E51FF] animate-pulse' 
                            : 'bg-slate-600'
                      }`} />
                      <span className={`text-sm font-medium transition-all duration-500 ${
                        index <= currentStage ? 'text-slate-100' : 'text-slate-400'
                      }`}>
                        {stage}
                      </span>
                      {index < currentStage && (
                        <svg className="w-4 h-4 text-green-500" fill="currentColor" viewBox="0 0 20 20">
                          <path fillRule="evenodd" d="M16.707 5.293a1 1 0 010 1.414l-8 8a1 1 0 01-1.414 0l-4-4a1 1 0 011.414-1.414L8 12.586l7.293-7.293a1 1 0 011.414 0z" clipRule="evenodd" />
                        </svg>
                      )}
                    </div>
                  ))}
                </div>
                
                <p className="text-sm text-slate-400 mt-3">Please wait while AI processes your request...</p>
              </div>
            </div>
          )}
        </div>
      )}


      {/* Version History Modal */}
      {showVersionHistory && (
        <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center p-4 z-50">
          <div className="bg-[#15161A] rounded-lg max-w-2xl w-full max-h-[80vh] overflow-hidden border border-[#383838]">
            <div className="px-6 py-4 border-b border-[#383838] bg-[#1f2024]">
              <div className="flex items-center justify-between">
                <h3 className="text-lg font-medium text-slate-100 flex items-center gap-2">
                  <History className="w-5 h-5" />
                  Version History
                </h3>
                <button
                  onClick={() => setShowVersionHistory(false)}
                  className="text-slate-400 hover:text-[#C4A7FF] transform-gpu transition-all duration-200 ease-out hover:scale-110 active:scale-95"
                >
                  <svg className="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                  </svg>
                </button>
              </div>
            </div>
            
            <div className="p-6 max-h-96 overflow-y-auto">
              {loadingVersions ? (
                <div className="flex items-center justify-center py-8">
                  <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-[#8E51FF]"></div>
                </div>
              ) : reportVersions.length === 0 ? (
                <div className="text-center py-8 text-slate-400">
                  <Clock className="w-12 h-12 mx-auto mb-3 text-slate-600" />
                  <p>No version history available</p>
                </div>
              ) : (
                <div className="space-y-3">
                  {reportVersions.map((version, index) => (
                    <div
                      key={version.id}
                      className={`p-4 border rounded-lg cursor-pointer transform-gpu transition-all duration-200 ease-out hover:scale-[1.01] ${
                        index === 0 
                          ? 'border-[#8E51FF] bg-[#1f2024]' 
                          : 'border-[#383838] hover:border-[#8E51FF]/55 hover:bg-[#8E51FF]/10'
                      }`}
                      onClick={() => handleRevertToVersion(version.id)}
                    >
                      <div className="flex items-center justify-between">
                        <div className="flex-1">
                          <div className="flex items-center gap-2 mb-1">
                            <span className="text-sm font-medium text-slate-100">
                              Version {reportVersions.length - index}
                            </span>
                            {index === 0 && (
                              <span className="px-2 py-1 text-xs bg-[#8E51FF]/20 text-[#8E51FF] rounded-full">
                                Current
                              </span>
                            )}
                          </div>
                          <p className="text-sm text-slate-400 mb-1">
                            {version.triggering_prompt || 'Initial report creation'}
                          </p>
                          <p className="text-xs text-slate-500">
                            {formatDateTimeForUser(version.created_at)}
                          </p>
                        </div>
                        {index > 0 && (
                          <button
                            onClick={(e) => {
                              e.stopPropagation();
                              handleRevertToVersion(version.id);
                            }}
                            className="px-3 py-1 text-sm bg-[#2d2f34] text-[#E5E7EB] rounded transform-gpu transition-all duration-200 ease-out hover:bg-[#8E51FF]/22 hover:text-white hover:scale-[1.03] active:scale-95"
                          >
                            Revert
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
      </div>

      {/* AI Chat Sidebar */}
      {showAIChat && (
        <div className="w-4/12 lg:w-96 bg-[#383838]  shadow-xl flex-shrink-0 h-full overflow-hidden fixed right-0 top-0">
          <ReportAIChat
            isOpen={showAIChat}
            onClose={() => setShowAIChat(false)}
            reportData={currentReport}
            onReportUpdate={forceRefreshReports}
          />
        </div>
      )}

      {/* Schedule Report Modal */}
      <ScheduleReportModal
        isOpen={showScheduleModal}
        onClose={() => {
          setShowScheduleModal(false);
        }}
        report={currentReport}
        user={null}
      />

      {/* Share Report Modal */}
      <ShareReportModal
        isOpen={isShareModalOpen}
        onClose={() => setIsShareModalOpen(false)}
        report={currentReport}
        user={user}
      />
    </div>
    </div>
  );
};

export default ReportsPage; 