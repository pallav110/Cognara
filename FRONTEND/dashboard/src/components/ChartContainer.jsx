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

const ChartContainer = ({
  canEdit = false,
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
  onGenerateInsights = null,
  // prop for chart type and save (chat) or extra toolbar controls (dashboard)
  headerActions = null,
  connectionHealth = null,
}) => {
  const [showRefreshDropdown, setShowRefreshDropdown] = useState(false);
  const refreshDropdownRef = useRef(null);
  const isStaleSource = isStaleHealthStatus(connectionHealth?.health_status);
  // Keep last successful chart_data when source is degraded/paused; never endless spinner for skipped refresh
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
      <div
        className="backdrop-blur-sm  overflow-hidden h-full transition-all duration-300 group !rounded-2xl"
        style={{
          background: 'linear-gradient(180deg, #2A2B30 0%, #15161A 100%)',
          borderImageSource: 'linear-gradient(180deg, #383838 0%, rgba(56, 56, 56, 0) 100%)',
          borderImageSlice: 1,
          borderRadius: '0 !important',
        }}
      >
        {/* Clean Header with Menu */}
        <div className="flex items-center justify-between px-4 py-3 card-wrap">
          <div className="flex items-center space-x-2 flex-1 min-w-0">
            {isEditingTitle && canEdit ? (
              <input
                ref={titleInputRef}
                type="text"
                value={editedTitle}
                onChange={(e) => setEditedTitle(e.target.value)}
                onBlur={onTitleSave}
                onKeyDown={onTitleKeyPress}
                className="text-sm text-gray-200 bg-[#2d2f34] border border-[#4b4b52] rounded px-2 py-1 flex-1 min-w-0 focus:outline-none focus:ring-2 focus:ring-[#8E51FF]/50 focus:border-[#8E51FF]"
                placeholder="Enter title..."
              />
            ) : (
              <span 
                className={`text-sm font-medium text-gray-200 ${canEdit ? 'cursor-text' : 'cursor-default'}`}
                onClick={canEdit ? onTitleEdit : undefined}
                // style={{ color: 'red' }}
                title={canEdit ? 'Click to edit title' : undefined}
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
                  <Sparkles className="w-4 h-4 text-purple-600" />
                </button>
              )}
              {headerActions && (
                <div className="flex items-center">{headerActions}</div>
              )}
              {/* Auto Refresh Button */}
              {canEdit && onUpdateWidgetRefreshInterval && (
                <div className="relative" ref={refreshDropdownRef}>
                  <button
                    onClick={(e) => { e.stopPropagation(); setShowRefreshDropdown(v => !v); }}
                    className="flex items-center gap-1 p-1 hover:bg-[#363840] rounded transition-colors"
                    title="Auto Refresh"
                  >
                    <svg className="w-3.5 h-3.5 text-gray-300" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                    {effectiveIntervalMinutes != null && (
                      <span className={`text-[10px] font-medium ${refreshIntervalMinutes != null ? 'text-[#8E51FF]' : 'text-gray-500'}`}>
                        {effectiveIntervalMinutes >= 60 ? `${effectiveIntervalMinutes / 60}h` : `${effectiveIntervalMinutes}m`}
                      </span>
                    )}
                  </button>
                  {showRefreshDropdown && (
                    <div className="absolute right-0 top-full mt-1 bg-[#25262A] border border-[#383838] rounded-lg shadow-lg py-1 min-w-[160px] z-[60]">
                      {refreshIntervalMinutes == null && effectiveIntervalMinutes != null && (
                        <div className="px-3 py-1.5 text-xs text-gray-500 border-b border-[#383838]">
                          Inherits dashboard: {effectiveIntervalMinutes >= 60 ? `${effectiveIntervalMinutes / 60}h` : `${effectiveIntervalMinutes}m`}
                        </div>
                      )}
                      {REFRESH_PRESETS.map(({ label, value }) => {
                        const isActive = refreshIntervalMinutes === value;
                        return (
                          <button
                            key={label}
                            onClick={() => {
                              onUpdateWidgetRefreshInterval(widgetId, value);
                              setShowRefreshDropdown(false);
                            }}
                            className={`w-full flex items-center justify-between px-3 py-1.5 text-xs hover:bg-[#32343a] ${isActive ? 'text-[#8E51FF]' : 'text-gray-200'}`}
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
                <div className={`widget-drag-handle w-6 h-6 bg-[#2d2f34] hover:bg-[#363840] border border-[#4b4b52] rounded-md cursor-move flex items-center justify-center transition-colors duration-200`}>
                  {draggableHandle}
                </div>
              )}
              {/* Chart Menu */}
              <div className="relative" ref={menuRef}>
                <button 
                  onClick={() => setShowMenu(!showMenu)}
                  className="p-1 hover:bg-[#363840] rounded transition-colors"
                >
                  <svg className="w-4 h-4 text-gray-300" fill="currentColor" viewBox="0 0 20 20">
                    <path d="M10 6a2 2 0 110-4 2 2 0 010 4zM10 12a2 2 0 110-4 2 2 0 010 4zM10 18a2 2 0 110-4 2 2 0 010 4z" />
                  </svg>
                </button>
                
                {/* Dropdown Menu */}
                {showMenu && (
                  <div className="absolute right-0 w-48 bg-[#25262A] border border-[#383838] rounded-lg shadow-lg z-50 top-full mt-1 max-h-40 overflow-y-auto">
                    <div className="py-1">
                      {onChartTypeChange && (
                        <>
                          <div className="px-3 py-1 text-xs font-medium text-gray-400 uppercase tracking-wide border-b border-[#383838]">
                            Chart Types
                          </div>
                          <button
                            onClick={() => {
                              handleChartTypeChange('bar');
                              setShowMenu(false);
                            }}
                            className="w-full text-left px-3 py-1.5 text-xs text-gray-200 hover:bg-[#32343a] flex items-center"
                          >
                            <svg className="w-3 h-3 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 7v10a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2H5a2 2 0 00-2-2z" />
                            </svg>
                            Bar
                          </button>
                          <button
                            onClick={() => {
                              handleChartTypeChange('line');
                              setShowMenu(false);
                            }}
                            className="w-full text-left px-3 py-1.5 text-xs text-gray-200 hover:bg-[#32343a] flex items-center"
                          >
                            <svg className="w-3 h-3 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M7 12l3-3 3 3 4-4M8 21l4-4 4 4M3 4h18M4 4h16v12a1 1 0 01-1 1H5a1 1 0 01-1-1V4z" />
                            </svg>
                            Line
                          </button>
                          <button
                            onClick={() => {
                              handleChartTypeChange('pie');
                              setShowMenu(false);
                            }}
                            className="w-full text-left px-3 py-1.5 text-xs text-gray-200 hover:bg-[#32343a] flex items-center"
                          >
                            <svg className="w-3 h-3 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M11 3.055A9.001 9.001 0 1020.945 13H11V3.055z" />
                            </svg>
                            Pie
                          </button>
                          <button
                            onClick={() => {
                              handleChartTypeChange('area');
                              setShowMenu(false);
                            }}
                            className="w-full text-left px-3 py-1.5 text-xs text-gray-200 hover:bg-[#32343a] flex items-center"
                          >
                            <svg className="w-3 h-3 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 7v10a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2H5a2 2 0 00-2-2z" />
                            </svg>
                            Area
                          </button>
                          <button
                            onClick={() => {
                              handleChartTypeChange('table');
                              setShowMenu(false);
                            }}
                            className="w-full text-left px-3 py-1.5 text-xs text-gray-200 hover:bg-[#32343a] flex items-center"
                          >
                            <svg className="w-3 h-3 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 10h16M4 14h16M4 18h16" />
                            </svg>
                            Table
                          </button>
                        </>
                      )}
                      {((canEdit && onEditChart) || onDeleteChart || onRefreshChart) && (
                        <div className="px-3 py-1 text-xs font-medium text-gray-400 uppercase tracking-wide border-b border-[#383838]">
                          Actions
                        </div>
                      )}
                      {onRefreshChart && (
                        <button
                          onClick={() => {
                            onRefreshChart();
                            setShowMenu(false);
                          }}
                          disabled={isChartRefreshing || isDashboardRefreshing}
                          className="w-full text-left px-3 py-1.5 text-xs text-gray-200 hover:bg-[#32343a] flex items-center disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          {isChartRefreshing ? (
                            <svg className="w-3 h-3 mr-2 text-[#8E51FF] animate-spin" fill="none" viewBox="0 0 24 24">
                              <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                              <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                            </svg>
                          ) : (
                            <svg className="w-3 h-3 mr-2 text-gray-300" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
                            </svg>
                          )}
                          Refresh
                        </button>
                      )}
                      {canEdit && onEditChart && (
                        <button
                          onClick={() => {
                            onEditChart(chartData);
                            setShowMenu(false);
                          }}
                          className="w-full text-left px-3 py-1.5 text-xs text-gray-200 hover:bg-[#32343a] flex items-center"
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
                          className="w-full text-left px-3 py-1.5 text-xs text-red-400 hover:bg-red-900/20 flex items-center"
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
        {/* Chart Content */}
        <div className="p-4" style={{ height: isStaleSource ? 'calc(100% - 92px)' : 'calc(100% - 60px)' }}>
          {showRefreshSkeleton ? (
            <div className="h-full w-full flex flex-col space-y-3">
              <div className="h-4 w-24 bg-[#35363b] rounded-full" />
              <div className="flex-1 grid grid-cols-6 gap-2 items-end pt-2">
                <div className="h-6 bg-[#35363b] rounded-lg col-span-1" />
                <div className="h-10 bg-[#35363b] rounded-lg col-span-1" />
                <div className="h-16 bg-[#35363b] rounded-lg col-span-1" />
                <div className="h-8 bg-[#35363b] rounded-lg col-span-1" />
                <div className="h-14 bg-[#35363b] rounded-lg col-span-1" />
                <div className="h-20 bg-[#35363b] rounded-lg col-span-1" />
              </div>
              <div className="h-3 w-full bg-[#35363b] rounded-full" />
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
    <div className="bg-white border border-gray-200 rounded-lg p-4 my-4">
      {/* Chart Type Toggle - Only show in chat mode */}
      <div className="mb-4 flex justify-between items-start">
        {title && (
          <div>
            <h4 className="text-lg font-semibold text-gray-800 capitalize">
              {title || 'Chart'}
            </h4>
          </div>
        )}
        {/* new right side for buttons */}
        {headerActions && (
          <div className="flex items-center space-x-2">
            {headerActions}
          </div>
        )}
      </div>
    
      {/* In chat mode, constrain chart height to prevent runaway auto-sizing (especially pie charts). */}
      <div className="w-full min-h-[280px] max-h-[420px] overflow-auto">
        {children}
      </div>
    </div>
  );
};

export default ChartContainer;
