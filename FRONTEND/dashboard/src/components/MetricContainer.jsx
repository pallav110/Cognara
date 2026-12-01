import React, { useState, useRef, useEffect } from 'react';
import { formatRelativeTime } from '../utils/timeFormatter';
import { Sparkles } from 'lucide-react';
import ChartStaleBanner from './connectionHealth/ChartStaleBanner';
import { isStaleHealthStatus } from '../utils/connectionHealth';

const REFRESH_PRESETS = [
  { label: 'Manual', value: null },
  { label: '15 min', value: 15 },
  { label: '30 min', value: 30 },
  { label: '1 hr', value: 60 },
  { label: '2 hr', value: 120 },
  { label: '6 hr', value: 360 },
  { label: '12 hr', value: 720 },
  { label: '24 hr', value: 1440 },
];

const MetricContainer = ({
  children,
  isDashboard = false,
  isEditMode = false,
  draggableHandle,
  title,
  isEditingTitle,
  onTitleEdit,
  onTitleSave,
  onTitleKeyPress,
  editedTitle,
  setEditedTitle,
  titleInputRef,
  showMenu,
  setShowMenu,
  menuRef,
  onChartTypeChange,
  handleChartTypeChange,
  onEditChart,
  onDeleteChart,
  widgetId,
  chartData,
  onSaveChart,
  connectionId,
  tableName,
  prompt,
  isSaving,
  currentChartType,
  isChartRefreshing = false,
  lastRefreshedAt = null,
  refreshIntervalMinutes = null,
  effectiveIntervalMinutes = null,
  lastRefreshError = null,
  onRefreshChart,
  onUpdateSchedule,
  onUpdateWidgetRefreshInterval = null,
  isDashboardRefreshing = false,
  alertBell = null,
  dashboardId = null,
  canEdit = false,
  onGenerateInsights = null,
  // Optional right-side actions in chat mode (e.g., kebab menu)
  headerActions = null,
  connectionHealth = null,
}) => {
  const [showRefreshDropdown, setShowRefreshDropdown] = useState(false);
  const refreshDropdownRef = useRef(null);
  const isStaleSource = isStaleHealthStatus(connectionHealth?.health_status);
  const showRefreshSkeleton =
    !isStaleSource && (isChartRefreshing || isDashboardRefreshing);

  useEffect(() => {
    if (!showRefreshDropdown) return;
    const handleClickOutside = (e) => {
      if (refreshDropdownRef.current && !refreshDropdownRef.current.contains(e.target)) {
        setShowRefreshDropdown(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [showRefreshDropdown]);

  // For dashboard mode, wrap in clean container with menu
  if (isDashboard) {
    return (
      <div className="bg-[#15161A] backdrop-blur-sm  border border-[#2D2D2D] overflow-hidden h-full transition-all duration-300 group  !rounded-2xl">
      {/* Clean Header with Menu */}
        <div className="flex items-center justify-between px-4 py-3 card-wrap">
          <div className="flex items-center space-x-2 flex-1 min-w-0">
            {isEditingTitle ? (
              <input
                ref={titleInputRef}
                type="text"
                value={editedTitle}
                onChange={(e) => setEditedTitle(e.target.value)}
                onBlur={onTitleSave}
                onKeyDown={onTitleKeyPress}
                className="text-sm text-[#E5E7EB] bg-[#1f2024] border border-[#4b4d55] rounded px-2 py-1 flex-1 min-w-0 focus:outline-none focus:ring-2 focus:ring-[#8E51FF] focus:border-[#8E51FF]"
                placeholder="Enter title..."
              />
            ) : (
              <span 
                className="text-sm font-medium text-[#D1D5DB] cursor-pointer hover:text-[#F3F4F6] transition-colors truncate block"
                onClick={onTitleEdit}
                title={editedTitle}
              >
                {editedTitle}
              </span>
            )}
          </div>
          <div className={`flex items-center space-x-2 transition-opacity duration-150 ${isEditMode || showMenu || isEditingTitle ? 'opacity-100' : 'opacity-0 group-hover:opacity-100'}`}>
              {/* Alert Bell */}
              {alertBell && (
                <div className="flex items-center">
                  {alertBell}
                </div>
              )}
              {/* Insights Button */}
              {onGenerateInsights && dashboardId && widgetId && (
                <button
                  onClick={(e) => { e.stopPropagation(); onGenerateInsights(); }}
                  className="p-1 hover:bg-[#8E51FF]/20 rounded transition-colors"
                  title="Generate Insights"
                >
                  <Sparkles className="w-4 h-4 text-[#C4A7FF]" />
                </button>
              )}
              {/* Auto Refresh Button */}
              {canEdit && onUpdateWidgetRefreshInterval && (
                <div className="relative" ref={refreshDropdownRef}>
                  <button
                    onClick={(e) => { e.stopPropagation(); setShowRefreshDropdown(v => !v); }}
                    className="flex items-center gap-1 p-1 hover:bg-[#2d2f34] rounded transition-colors"
                    title="Auto Refresh"
                  >
                    <svg className="w-3.5 h-3.5 text-[#9ca3af]" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                    {effectiveIntervalMinutes != null && (
                      <span className={`text-[10px] font-medium ${refreshIntervalMinutes != null ? 'text-[#8E51FF]' : 'text-gray-500'}`}>
                        {effectiveIntervalMinutes >= 60 ? `${effectiveIntervalMinutes / 60}h` : `${effectiveIntervalMinutes}m`}
                      </span>
                    )}
                  </button>
                  {showRefreshDropdown && (
                    <div className="absolute right-0 top-full mt-1 bg-[#25262A] border border-[#3a3a42] rounded-lg shadow-lg py-1 min-w-[160px] z-[60] max-h-30 overflow-y-auto ">
                      
                      {REFRESH_PRESETS.map(({ label, value }) => {
                        const isActive = refreshIntervalMinutes === value;
                        return (
                          <button
                            key={label}
                            onClick={() => {
                              onUpdateWidgetRefreshInterval(widgetId, value);
                              setShowRefreshDropdown(false);
                            }}
                            className={`w-full flex items-center justify-between px-3 py-1.5 text-xs hover:bg-[#2d2f34] ${isActive ? 'text-[#8E51FF]' : 'text-[#E5E7EB]'}`}
                          >
                            {label}
                            {isActive && <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" /></svg>}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
              {/* Drag Handle */}
              {isEditMode && (
                <div className={`widget-drag-handle w-6 h-6 bg-[#1f2024] hover:bg-[#2d2f34] border border-[#4b4d55] rounded-md cursor-move flex items-center justify-center transition-colors duration-200`}>
                  {draggableHandle}
                </div>
              )}
              {/* Metric Menu */}
              <div className="relative" ref={menuRef}>
                <button 
                  onClick={() => setShowMenu(!showMenu)}
                  className="p-1 hover:bg-[#2d2f34] rounded transition-colors"
                >
                  <svg className="w-4 h-4 text-[#9ca3af]" fill="currentColor" viewBox="0 0 20 20">
                    <path d="M10 6a2 2 0 110-4 2 2 0 010 4zM10 12a2 2 0 110-4 2 2 0 010 4zM10 18a2 2 0 110-4 2 2 0 010 4z" />
                  </svg>
                </button>
                
                {/* Dropdown Menu */}
                {showMenu && (
                  <div className="absolute right-0 w-48 bg-[#25262A] border border-[#3a3a42] rounded-lg shadow-lg z-50 top-full mt-1 max-h-48 overflow-y-auto flex flex-col">
                    <div className="py-1 overflow-y-auto overflow-x-hidden flex-1 max-h-20 scrollbar-thin custom-scrollbar-extra-thin">
                      {onRefreshChart && (
                        <button
                          onClick={() => {
                            onRefreshChart();
                            setShowMenu(false);
                          }}
                          disabled={isChartRefreshing || isDashboardRefreshing}
                          className="w-full text-left px-3 py-1.5 text-xs text-[#E5E7EB] hover:bg-[#2d2f34] flex items-center disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          {isChartRefreshing ? (
                            <svg className="w-3 h-3 mr-2 text-blue-600 animate-spin" fill="none" viewBox="0 0 24 24">
                              <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                              <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                            </svg>
                          ) : (
                            <svg className="w-3 h-3 mr-2 text-[#9ca3af]" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
                            </svg>
                          )}
                          Refresh
                        </button>
                      )}
                      {onEditChart && (
                        <button
                          onClick={() => {
                            onEditChart(chartData);
                            setShowMenu(false);
                          }}
                          className="w-full text-left px-3 py-1.5 text-xs text-[#E5E7EB] hover:bg-[#2d2f34] flex items-center"
                        >
                          <svg className="w-3 h-3 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M11 5H6a2 2 0 00-2 2v11a2 2 0 002 2h11a2 2 0 002-2v-5m-1.414-9.414a2 2 0 112.828 2.828L11.828 15H9v-2.828l8.586-8.586z" />
                          </svg>
                          Edit
                        </button>
                      )}
                      {onDeleteChart && (
                        <button
                          onClick={() => {
                            onDeleteChart(widgetId);
                            setShowMenu(false);
                          }}
                          className="w-full text-left px-3 py-1.5 text-xs text-red-300 hover:bg-red-900/30 flex items-center"
                        >
                          <svg className="w-3 h-3 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16" />
                          </svg>
                          Delete
                        </button>
                      )}
                    </div>
                  </div>
                )}
              </div>
            </div>
          
        </div>
        <ChartStaleBanner health={connectionHealth} />
        {/* Metric Content */}
        <div className="p-4" style={{ height: isStaleSource ? 'calc(100% - 92px)' : 'calc(100% - 60px)' }}>
          {showRefreshSkeleton ? (
            <div className="h-full w-full flex flex-col justify-center space-y-3">
              <div className="h-5 w-24 bg-[#35363b] rounded-full" />
              <div className="h-8 w-32 bg-[#35363b] rounded-lg" />
              <div className="h-2 w-full bg-[#35363b] rounded-full" />
            </div>
          ) : (
            children
          )}
        </div>
      </div>
    );
  }

  // For chat mode, use the original layout
  return (
    <div className="bg-gradient-to-br from-white to-gray-50 border border-gray-200 rounded-lg p-4 my-4 overflow-hidden">
      {/* Metric Type Toggle - Only show in chat mode */}
      <div className="mb-4 flex justify-between items-start">
        <div>
          <h4 className="text-lg font-semibold text-gray-800 capitalize">
            {title || 'Metric Widget'}
          </h4>
          
        </div>
        
        {/* Save functionality for chat mode */}
        <div className="flex items-center space-x-2">
          {headerActions}
          {onSaveChart ? (
            <button
              onClick={() => onSaveChart(chartData, 'dashboard')}
              disabled={isSaving}
              className="px-3 py-1.5 bg-blue-600 hover:bg-blue-700 disabled:bg-blue-400 text-white text-sm rounded-md transition-colors duration-200 flex items-center gap-2"
            >
              {isSaving ? (
                <svg className="animate-spin h-3 w-3" viewBox="0 0 24 24">
                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                </svg>
              ) : (
                <svg className="h-3 w-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 7H5a2 2 0 00-2 2v9a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-3m-1 4l-3 3m0 0l-3-3m3 3V4" />
                </svg>
              )}
              Save to Dashboard
            </button>
          ) : (
            <div className="text-xs text-gray-400 bg-yellow-100 p-2 rounded">
              Debug: onSaveChart={!!onSaveChart}, connectionId={connectionId}, tableName={tableName}, prompt={!!prompt}
            </div>
          )}
        </div>
      </div>
    
      {/* In chat mode, constrain chart height to prevent runaway auto-sizing (especially pie charts). */}
      <div className="w-full min-h-[280px] max-h-[420px] overflow-auto">
        {children}
      </div>
    </div>
  );
};

export default MetricContainer;
