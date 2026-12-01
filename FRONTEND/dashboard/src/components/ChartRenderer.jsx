import React, { useState, useEffect, useRef, useMemo } from 'react';
import { FixedSizeList } from 'react-window';
import {
  BarChart, Bar,
  LineChart, Line,
  AreaChart, Area,
  PieChart, Pie, Cell,
  ScatterChart, Scatter,
  XAxis, YAxis, CartesianGrid, Tooltip, Legend,
  ResponsiveContainer,
} from 'recharts';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Paper
} from '@mui/material';
import { 
  Move, 
  Coins, 
  ShoppingCart, 
  Users, 
  TrendingUp, 
  TrendingDown, 
  BarChart3,
  ArrowUpRight,
  ArrowDownRight,
  ArrowUpDown,
  ArrowUp,
  ArrowDown
} from 'lucide-react';
import ChartTypeDropdown from './ChartTypeDropdown';
import ChartContainer from './ChartContainer';
import MetricContainer from './MetricContainer';
import TopPerformingProductsTable from './TopPerformingProductsTable';
import WidgetInsights from './WidgetInsights';
import { useUpdateChartTitleMutation, useUpdateWidgetTitleMutation } from '../store/api/connectionsApi';
import { useSendFeedbackMutation, useResolveFeedbackConflictMutation } from '../store/api/connectionsApi';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch } from '../utils/authenticatedFetch';
import { showToast } from '../utils/toastUtils';
import { applyChartFiltersSequential } from '../utils/chartFilterApi';
import ChartFilterPopover from './ChartFilterPopover';
import FeedbackConflictPicker, { buildResolveConflictBody, conflictDetailFromError } from './FeedbackConflictPicker';
import {
  chartCategoryLabel,
  formatAnswerCell,
  formatRowCountLabel,
  mapRowsToChartPoints,
  resolveChartAxes,
} from '../utils/answerPresentation';

const COLORS = [
  '#3B82F6', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6',
  '#06B6D4', '#84CC16', '#F97316', '#EC4899', '#6366F1'
];
const THEME_ACCENT_COLOR = '#8E51FF';
const THEME_DARK_BG_COLOR = '#25262A';

const isMetricLikeType = (type) => {
  const t = String(type || '').toLowerCase().trim();
  return t === 'metric' || t === 'gauge' || t === 'scalar';
};

const coerceChartType = (type) => {
  const t = String(type || '').toLowerCase().trim();
  return t === 'scalar' ? 'metric' : (type || 'bar');
};

const normalizeChartData = (rawData, chartType, xAxis, yAxis) => {
  try {
    if (chartType === 'metric' || chartType === 'gauge' || chartType === 'scalar' || chartType === 'table') {
      return rawData;
    }

    if (rawData && rawData.labels && rawData.values) {
      if (chartType === 'pie' || chartType === 'donut') {
        return rawData.labels.map((label, index) => ({
          id: index,
          value: rawData.values[index],
          label: label
        }));
      }
      return rawData.labels.map((label, index) => ({
        x: label,
        y: rawData.values[index]
      }));
    }

    if (Array.isArray(rawData)) {
      const mapped = mapRowsToChartPoints(
        rawData,
        xAxis,
        yAxis,
        { pie: chartType === 'pie' || chartType === 'donut' },
      );
      if (mapped.length) return mapped;

      if (chartType === 'pie' || chartType === 'donut') {
        return rawData.map((item, index) => ({
          id: index,
          value: typeof item.value === 'number' ? item.value : parseFloat(item.value) || 0,
          label: chartCategoryLabel(item.label ?? item.name)
        }));
      }

      return rawData.map(item => ({
        x: chartCategoryLabel(item.label ?? item.name ?? item.x),
        y: typeof item.value === 'number' ? item.value : (typeof item.y === 'number' ? item.y : parseFloat(item.value ?? item.y) || 0)
      }));
    }

    if (typeof rawData === 'object') {
      const entries = Object.entries(rawData);
      if (chartType === 'pie' || chartType === 'donut') {
        return entries.map(([name, value], index) => ({
          id: index,
          value: typeof value === 'number' ? value : parseFloat(value) || 0,
          label: name
        }));
      }
      return entries.map(([name, value]) => ({
        x: name,
        y: typeof value === 'number' ? value : parseFloat(value) || 0
      }));
    }

    return [];
  } catch (error) {
    console.error('Error normalizing chart data:', error);
    return [];
  }
};

const DebouncedTooltipContent = React.memo(function DebouncedTooltipContent({
  active, payload, label, contentStyle, labelStyle, itemStyle, formatter,
}) {
  const [snap, setSnap] = useState({ active: false, payload: [], label: undefined });
  const timer = useRef(null);

  useEffect(() => {
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setSnap({ active, payload: payload ?? [], label }), 40);
    return () => clearTimeout(timer.current);
  }, [active, payload, label]);

  if (!snap.active || !snap.payload.length) return null;

  return (
    <div style={{
      backgroundColor: '#ffffff',
      border: '1px solid #e5e7eb',
      borderRadius: 8,
      padding: '8px 12px',
      fontSize: 12,
      pointerEvents: 'none',
      ...contentStyle,
    }}>
      {snap.label != null && (
        <p style={{ margin: '0 0 4px 0', fontWeight: 600, color: 'inherit', ...labelStyle }}>
          {String(snap.label)}
        </p>
      )}
      {snap.payload.map((entry, i) => {
        const [val, name] = formatter
          ? formatter(entry.value, entry.name)
          : [entry.value, entry.name];
        return (
          <p key={i} style={{ margin: '2px 0', color: entry.color ?? entry.stroke ?? 'inherit', ...itemStyle }}>
            <span style={{ fontWeight: 500 }}>{name}</span>: {typeof val === 'number' ? val.toLocaleString() : val}
          </p>
        );
      })}
    </div>
  );
});

const ChartRenderer = React.memo(function ChartRenderer({
  canEdit = false,
  canDelete = false,
  useExternalChatContainer = false,
  showFilterControlInExternal = false,
  onFilterControlClose,
  chartData, 
  onSaveChart, 
  connectionId, 
  tableName, 
  prompt, 
  isSaving = false, 
  isDashboard = false, 
  onEditChart, 
  onDeleteChart, 
  onChartTypeChange, 
  onAxisLabelChange,
  currentChartType: propCurrentChartType, 
  widgetId, 
  isEditMode = false, 
  draggableHandle,
  dashboardId,
  chartMeta,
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
  connectionHealth = null,
}) {
  const [updateChartTitle] = useUpdateChartTitleMutation();
  const [updateWidgetTitle] = useUpdateWidgetTitleMutation();
  const [sendFeedback] = useSendFeedbackMutation();
  const [resolveFeedbackConflict] = useResolveFeedbackConflictMutation();
  const [currentChartType, setCurrentChartType] = useState(
    coerceChartType(propCurrentChartType || chartData?.type || 'bar')
  );
  const [axisLabels, setAxisLabels] = useState({
    x: chartData?.widget_config?.x_axis_label || chartData?.x_axis_label || chartData?.x_axis || 'X Axis',
    y: chartData?.widget_config?.y_axis_label || chartData?.y_axis_label || chartData?.y_axis || 'Y Axis'
  });
  const [editingAxis, setEditingAxis] = useState(null); // 'x' | 'y' | null
  const [axisInputValue, setAxisInputValue] = useState('');
  const [showMenu, setShowMenu] = useState(false);
  const [showSaveDropdown, setShowSaveDropdown] = useState(false);
  const [isEditingTitle, setIsEditingTitle] = useState(false);
  const [showInsightsModal, setShowInsightsModal] = useState(false);
  const [showChatMenu, setShowChatMenu] = useState(false);
  const [isHelpTrainOpen, setIsHelpTrainOpen] = useState(false);
  const [helpTrainText, setHelpTrainText] = useState('');
  const [helpTrainSubmitting, setHelpTrainSubmitting] = useState(false);
  const [helpTrainError, setHelpTrainError] = useState('');
  const [helpTrainConflict, setHelpTrainConflict] = useState(null);
  const [helpConflictChoice, setHelpConflictChoice] = useState('use_new');
  const [helpConflictExistingId, setHelpConflictExistingId] = useState(null);
  const [helpConflictReplacement, setHelpConflictReplacement] = useState('');
  const [helpConflictSubmitting, setHelpConflictSubmitting] = useState(false);
  const [filterDataOverride, setFilterDataOverride] = useState(null);
  const [activeFilters, setActiveFilters] = useState({});
  const [filterLoading, setFilterLoading] = useState(false);
  const filterResetKeyRef = useRef(null);
  const filterReqIdRef = useRef(0);
  const initialTitle =
    chartData?.title ||
    chartMeta?.title ||
    chartData?.prompt ||
    'Chart';
  const [editedTitle, setEditedTitle] = useState(initialTitle);
  const menuRef = useRef(null);
  const saveDropdownRef = useRef(null);
  const titleInputRef = useRef(null);
  const containerRef = useRef(null);
  const chatChartRef = useRef(null);
  const chatMenuRef = useRef(null);
  const clamp = (n, min, max) => Math.max(min, Math.min(max, n));
  const [height, setHeight] = useState(isDashboard ? 200 : (useExternalChatContainer ? 520 : 360));
  const [chatTableSort, setChatTableSort] = useState({
    columnIndex: null,
    direction: 'asc'
  });
  const chartMetaData = chartMeta || {};
  const effectiveIsRefreshing = isChartRefreshing || chartMetaData.is_refreshing === 1;
  const effectiveLastRefreshedAt = lastRefreshedAt ?? chartMetaData.last_refreshed_at ?? chartMetaData.lastRefreshedAt ?? null;
  const effectiveRefreshInterval = refreshIntervalMinutes ?? chartMetaData.refresh_interval_minutes ?? null;
  const effectiveLastError = lastRefreshError ?? chartMetaData.last_refresh_error ?? null;
  const isDashboardDarkTheme = isDashboard;
  const isDarkChartTheme = (useExternalChatContainer && !isDashboard) || isDashboardDarkTheme;

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const observer = new ResizeObserver(entries => {
      for (let entry of entries) {
        const measuredHeight = entry.contentRect.height || 0;

        if (useExternalChatContainer && !isDashboard) {
          // In chat/expanded mode, use the real available container height
          // so the chart fills the panel instead of staying compact.
          setHeight(Math.max(280, measuredHeight));
          continue;
        }

        const maxH = isDashboard ? 700 : 420;
        const minH = isDashboard ? 180 : 280;
        const next = clamp(measuredHeight, minH, maxH);
        setHeight(next);
      }
    });

    observer.observe(el);
    return () => observer.disconnect();
  }, [isDashboard]);

  useEffect(() => {
    setEditedTitle(
      chartData?.title ||
      chartMeta?.title ||
      chartData?.prompt ||
      'Chart'
    );
  }, [chartData?.prompt, chartData?.title, chartMeta?.title]);

  useEffect(() => {
    const { xAxis: xKey, yAxis: yKey } = resolveChartAxes(chartData?.data, chartData?.x_axis, chartData?.y_axis);
    const columnLabels = chartData?.column_labels || {};
    setAxisLabels({
      x: chartData?.widget_config?.x_axis_label || chartData?.x_axis_label || columnLabels[xKey] || xKey || 'X Axis',
      y: chartData?.widget_config?.y_axis_label || chartData?.y_axis_label || columnLabels[yKey] || yKey || 'Y Axis'
    });
  }, [chartData?.data, chartData?.x_axis, chartData?.y_axis, chartData?.x_axis_label, chartData?.y_axis_label, chartData?.widget_config?.x_axis_label, chartData?.widget_config?.y_axis_label, chartData?.column_labels]);

  useEffect(() => {
    // Frontend-only sort state: reset when chart data changes.
    setChatTableSort({ columnIndex: null, direction: 'asc' });
  }, [chartData?.data]);

  useEffect(() => {
    const handleClickOutside = (event) => {
      if (menuRef.current && !menuRef.current.contains(event.target)) {
        setShowMenu(false);
      }
      if (saveDropdownRef.current && !saveDropdownRef.current.contains(event.target)) {
        setShowSaveDropdown(false);
      }
      if (chatMenuRef.current && !chatMenuRef.current.contains(event.target)) {
        setShowChatMenu(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  useEffect(() => {
    if (propCurrentChartType) {
      setCurrentChartType(coerceChartType(propCurrentChartType));
    } else if (chartData?.type) {
      setCurrentChartType(coerceChartType(chartData.type));
    }
  }, [propCurrentChartType, chartData?.type]);

  useEffect(() => {
    const key = `${widgetId ?? ''}:${chartData?.chart_id ?? chartData?.id ?? ''}:${chartData?.sql_query ?? ''}`;
    if (filterResetKeyRef.current !== key) {
      filterResetKeyRef.current = key;
      setFilterDataOverride(null);
      setActiveFilters({});
    }
  }, [widgetId, chartData?.chart_id, chartData?.id, chartData?.sql_query]);

  const handleTitleEdit = () => {
    setIsEditingTitle(true);
    setTimeout(() => titleInputRef.current?.focus(), 0);
  };

  const handleTitleSave = async () => {
    try {
      if (isDashboard && dashboardId && widgetId) {
        await updateWidgetTitle({
          dashboardId: dashboardId,
          widgetId: widgetId,
          title: editedTitle
        }).unwrap();
      } else if (widgetId) {
        await updateChartTitle({
          chartId: widgetId,
          title: editedTitle
        }).unwrap();
      }
      setIsEditingTitle(false);
    } catch (error) {
      setEditedTitle(chartData?.prompt || chartData?.title || 'Chart');
      setIsEditingTitle(false);
      console.error('Error updating title:', error);
    }
  };

  const handleTitleKeyPress = (e) => {
    if (e.key === 'Enter') {
      handleTitleSave();
    } else if (e.key === 'Escape') {
      setEditedTitle(chartData?.prompt || chartData?.title || 'Chart');
      setIsEditingTitle(false);
    }
  };

  // Backend may persist `{ type: "scalar", value }` with no `data` rows.
  const resolvedChartData = (() => {
    if (!chartData || typeof chartData !== 'object') return chartData;
    const t = String(chartData.type || '').toLowerCase().trim();
    const hasData = Array.isArray(chartData.data) && chartData.data.length > 0;
    const hasValue = chartData.value !== undefined && chartData.value !== null;
    if (t === 'scalar') {
      return {
        ...chartData,
        type: 'metric',
        data: hasData ? chartData.data : (hasValue ? [{ value: chartData.value }] : chartData.data),
      };
    }
    if ((t === 'metric' || t === 'gauge') && !hasData && hasValue) {
      return { ...chartData, data: [{ value: chartData.value }] };
    }
    return chartData;
  })();

  const isEmptyChartData =
    !resolvedChartData ||
    typeof resolvedChartData !== 'object' ||
    !resolvedChartData.type ||
    !resolvedChartData.data;

  const displayChartData =
    filterDataOverride !== null
      ? { ...resolvedChartData, ...filterDataOverride }
      : resolvedChartData;
  const resolvedAxes = useMemo(
    () => resolveChartAxes(displayChartData?.data, displayChartData?.x_axis, displayChartData?.y_axis),
    [displayChartData?.data, displayChartData?.x_axis, displayChartData?.y_axis]
  );

  if (isEmptyChartData) {
    if (isDashboard || isDashboardRefreshing || effectiveIsRefreshing || isSaving) {
      return null;
    }
    return <div className="text-gray-500 p-4">No chart data available</div>;
  }

  const effectiveSqlQuery = resolvedChartData?.sql_query || chartMeta?.sql_query;
  const effectiveConnectionId = connectionId ?? resolvedChartData?.connection_id ?? chartMeta?.connection_id;
  const rawAvailableFilters = resolvedChartData?.available_filters ?? chartMeta?.available_filters;

  const { type: originalType, data, x_axis, y_axis, requestTime } = displayChartData;
  const resolvedXAxis = resolvedAxes.xAxis;
  const resolvedYAxis = resolvedAxes.yAxis;

  const runFiltersFor = async (nextActive) => {
    const keys = Object.keys(nextActive);
    if (keys.length === 0) {
      setFilterDataOverride(null);
      return true;
    }
    if (!effectiveSqlQuery?.trim() || effectiveConnectionId == null) return false;

    const defs = Array.isArray(rawAvailableFilters) ? rawAvailableFilters : [];
    const reqId = ++filterReqIdRef.current;
    setFilterLoading(true);
    try {
      const patch = await applyChartFiltersSequential({
        connectionId: effectiveConnectionId,
        baseSqlQuery: effectiveSqlQuery,
        activeFilters: nextActive,
        filterDefinitions: defs,
      });
      if (reqId !== filterReqIdRef.current) return true;
      if (patch) {
        setFilterDataOverride({
          ...patch,
          type: patch.type ?? chartData.type,
          x_axis: patch.x_axis ?? chartData.x_axis,
          y_axis: patch.y_axis ?? chartData.y_axis,
        });
        return true;
      }
      showToast('GENERIC_ERROR', 'Failed to apply filter');
      return false;
    } catch (e) {
      console.error('Chart filter failed', e);
      showToast('GENERIC_ERROR', 'Failed to apply filter');
      return false;
    } finally {
      if (reqId === filterReqIdRef.current) setFilterLoading(false);
    }
  };

  const handleFilterSelect = async (field, value, _filterType) => {
    const prev = { ...activeFilters };
    const next = { ...activeFilters };
    if (next[field] === value) {
      delete next[field];
    } else {
      next[field] = value;
    }
    setActiveFilters(next);
    const ok = await runFiltersFor(next);
    if (!ok) setActiveFilters(prev);
  };

  const handleClearFilterField = async (field) => {
    const prev = { ...activeFilters };
    const next = { ...activeFilters };
    delete next[field];
    setActiveFilters(next);
    const ok = await runFiltersFor(next);
    if (!ok) setActiveFilters(prev);
  };

  const handleClearAllFilters = async () => {
    const prev = { ...activeFilters };
    setActiveFilters({});
    const ok = await runFiltersFor({});
    if (!ok) setActiveFilters(prev);
  };

  const isChartFilterTarget = !isMetricLikeType(currentChartType);
  const hasFilterDefs =
    Array.isArray(rawAvailableFilters) &&
    rawAvailableFilters.some(
      (f) => f && (f.type === 'category' || f.type === 'month')
    );
  const showFilterUi =
    isChartFilterTarget &&
    hasFilterDefs &&
    typeof effectiveSqlQuery === 'string' &&
    effectiveSqlQuery.trim() !== '' &&
    effectiveConnectionId != null &&
    !Number.isNaN(Number(effectiveConnectionId));

  const chartFilterControl =
    showFilterUi ? (
      <ChartFilterPopover
        filters={rawAvailableFilters}
        activeFilters={activeFilters}
        disabled={filterLoading}
        onSelectValue={handleFilterSelect}
        onClearField={handleClearFilterField}
        onClearAll={handleClearAllFilters}
        compact={isDashboard}
      />
    ) : null;

  const beginAxisEdit = (axis) => {
    if (!widgetId) return;
    const isChatCartesian = !isDashboard && ['bar', 'line', 'area', 'scatter', 'column'].includes(String(currentChartType || '').toLowerCase());
    if (!isDashboard && !isChatCartesian) return;
    const currentLabel = axis === 'x' ? axisLabels.x : axisLabels.y;
    setEditingAxis(axis);
    setAxisInputValue(currentLabel || '');
  };

  const commitAxisEdit = async () => {
    if (!editingAxis) return;
    const trimmed = axisInputValue.trim();
    if (!trimmed) {
      setEditingAxis(null);
      return;
    }

    const updatedLabels = {
      ...axisLabels,
      [editingAxis]: trimmed
    };

    setAxisLabels(updatedLabels);
    const axis = editingAxis;
    setEditingAxis(null);

    if (onAxisLabelChange && widgetId) {
      onAxisLabelChange(widgetId, updatedLabels.x, updatedLabels.y);
    }

    if (!isDashboard || !dashboardId) return;

    try {
      await authenticatedFetch(`${API_BASE_URL}/dashboards/${dashboardId}/widgets/${widgetId}`, {
        method: 'PUT',
        body: JSON.stringify({
          x_axis_label: updatedLabels.x,
          y_axis_label: updatedLabels.y
        })
      });
    } catch (error) {
      console.error('Failed to save axis labels:', error);
    }
  };

  const cancelAxisEdit = () => {
    setEditingAxis(null);
    setAxisInputValue('');
  };

  const handleChartTypeChange = (newType) => {
    const currentIsMetricOrGauge = isMetricLikeType(currentChartType);
    const newIsMetricOrGauge = isMetricLikeType(newType);
    
    if (currentIsMetricOrGauge !== newIsMetricOrGauge) {
      console.warn('Cannot convert between chart types and metric/gauge types');
      return;
    }
    
    setCurrentChartType(newType);
    if (onChartTypeChange && widgetId) {
      onChartTypeChange(widgetId, newType);
    }
  };

  const handleSave = (saveType) => {
    try {
      if (!connectionId) {
        console.error('Connection ID is required for saving charts');
        return;
      }
      
      if (!currentChartType) {
        console.error('Chart type is required for saving charts');
        return;
      }
      
      if (!chartData) {
        console.error('Chart data is required for saving charts');
        return;
      }

      const safePrompt = prompt || chartData?.prompt || chartData?.title || 'Generated Chart';
      
      const chartDataToSave  = {
        prompt: safePrompt,
        chart_type: currentChartType,
        chart_data: { ...chartData, type: currentChartType },
        connection_id: connectionId,
        table_name: tableName || '',
        title: chartData.title || chartData.prompt || `Chart from ${safePrompt.substring(0, 30)}...`,
        sql_query: chartData.sql_query || null
      };
      
      console.log('Saving chart data:', chartDataToSave);
      
      onSaveChart(chartDataToSave, saveType);
      setShowSaveDropdown(false);
    } catch (error) {
      console.error('Error saving chart:', error);
    }
  };

  const chartDataArray = useMemo(
    () => normalizeChartData(data, currentChartType, resolvedXAxis ?? x_axis, resolvedYAxis ?? y_axis),
    [data, currentChartType, resolvedXAxis, resolvedYAxis, x_axis, y_axis]
  );
  const yTooltipLabel = axisLabels?.y || (typeof (resolvedYAxis ?? y_axis) === 'string' ? (resolvedYAxis ?? y_axis) : 'Y Axis');
  const xTooltipLabel = axisLabels?.x || (typeof (resolvedXAxis ?? x_axis) === 'string' ? (resolvedXAxis ?? x_axis) : 'X Axis');

  const tooltipValueFormatter = (value, name) => {
    if (name === 'y') return [value, yTooltipLabel];
    if (name === 'x') return [value, xTooltipLabel];
    return [value, name];
  };

  // Shared editable axis label overlay (dashboard + chat cartesian charts)
  const renderAxisLabelOverlay = () => {
    // Temporarily hidden per request (do not delete this block).
    // To re-enable, remove the early return and uncomment the JSX below.
    return null;

    /*
    if (!axisLabels.x || !axisLabels.y) return null;

    const isCartesian = ['bar', 'line', 'area', 'scatter', 'column'].includes(
      String(currentChartType || '').toLowerCase()
    );
    if (!isCartesian) return null;
    if (!isDashboard && !widgetId) return null;

    return (
      <>
        <div
          className="absolute bottom-2 left-1/2 -translate-x-1/2 z-20 flex items-center justify-center cursor-text"
          style={{ minWidth: '80px', maxWidth: '70%' }}
          onDoubleClick={() => beginAxisEdit('x')}
          title="Double-click to edit X axis label"
        >
          {editingAxis === 'x' ? (
            <input
              autoFocus
              value={axisInputValue}
              onChange={(e) => setAxisInputValue(e.target.value)}
              onBlur={commitAxisEdit}
              onKeyDown={(e) => {
                if (e.key === 'Enter') commitAxisEdit();
                if (e.key === 'Escape') cancelAxisEdit();
              }}
              className="px-1 py-0.5 text-[11px] border border-gray-300 rounded bg-white shadow-sm focus:outline-none focus:ring-1 focus:ring-blue-400"
            />
          ) : (
            <span className="text-[11px] font-semibold text-gray-800 select-none">
              {axisLabels.x}
            </span>
          )}
        </div>
        <div
          className="absolute top-1/2 left-1 -translate-y-1/2 -rotate-90 origin-left z-20 cursor-text"
          style={{ minWidth: '80px' }}
          onDoubleClick={() => beginAxisEdit('y')}
          title="Double-click to edit Y axis label"
        >
          {editingAxis === 'y' ? (
            <input
              autoFocus
              value={axisInputValue}
              onChange={(e) => setAxisInputValue(e.target.value)}
              onBlur={commitAxisEdit}
              onKeyDown={(e) => {
                if (e.key === 'Enter') commitAxisEdit();
                if (e.key === 'Escape') cancelAxisEdit();
              }}
              className="px-1 py-0.5 text-[11px] border border-gray-300 rounded bg-white shadow-sm focus:outline-none focus:ring-1 focus:ring-blue-400"
            />
          ) : (
            <span className="text-[11px] font-semibold text-gray-800 select-none">
              {axisLabels.y}
            </span>
          )}
        </div>
      </>
    );
    */
  };

  const renderMUIChart = () => {
    const margin = isDashboard
      ? { top: 10, right: 15, left: 15, bottom: 10 }
      : { top: 20, right: 30, left: 20, bottom: 60 };
    const showGrid = !isDarkChartTheme;
    const primarySeriesColor = isDarkChartTheme ? THEME_ACCENT_COLOR : COLORS[0];
    const gridStroke = isDarkChartTheme ? 'rgba(148, 163, 184, 0.25)' : '#e5e7eb';
    const axisTickFill = isDarkChartTheme ? '#94A3B8' : '#6B7280';
    const axisLineStroke = isDarkChartTheme ? 'rgba(148, 163, 184, 0.35)' : '#d1d5db';
    const tooltipProps = isDarkChartTheme
      ? {
          contentStyle: {
            backgroundColor: '#0b1220',
            border: '1px solid rgba(148,163,184,0.35)',
            borderRadius: '8px',
            color: '#E2E8F0',
          },
          labelStyle: { color: '#E2E8F0' },
          itemStyle: { color: '#E2E8F0' },
        }
      : {};

    if (!chartDataArray || chartDataArray.length === 0) {
      return (
        <div className="w-full h-full flex items-center justify-center">
          <div className="text-center">
            <div className="text-red-500 mb-2">No data available for chart</div>
          </div>
        </div>
      );
    }

    switch (currentChartType.toLowerCase()) {

      case 'pie': {
        const pieData = chartDataArray.map(item => ({
          name: chartCategoryLabel(item.label ?? item.name),
          value: item.value,
        }));
        return (
          <div ref={containerRef} style={{ width: '100%', height: '100%', display: 'flex', alignItems: 'center' }}>
            <div style={{ flex: isDashboard ? '1 1 100%' : '0 0 60%', height: height }}>
              <ResponsiveContainer width="100%" height="100%">
                <PieChart margin={margin}>
                  <Pie
                    data={pieData}
                    dataKey="value"
                    nameKey="name"
                    cx="50%"
                    cy="50%"
                    isAnimationActive={false}
                  >
                    {pieData.map((_, index) => (
                      <Cell key={`cell-${index}`} fill={COLORS[index % COLORS.length]} />
                    ))}
                  </Pie>
                  <Tooltip content={DebouncedTooltipContent} {...tooltipProps} />
                </PieChart>
              </ResponsiveContainer>
            </div>
            {!isDashboard && (
              <div style={{
                width: '40%',
                maxHeight: height,
                overflowY: 'auto',
                paddingLeft: 8,
                paddingRight: 4,
                display: 'flex',
                flexDirection: 'column',
                gap: 4,
                scrollbarWidth: 'thin',
                scrollbarColor: isDarkChartTheme ? '#475569 #1e293b' : '#cbd5e1 #f1f5f9',
              }}>
                {pieData.map((entry, index) => (
                  <div key={`legend-${index}`} style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                    <span style={{
                      display: 'inline-block',
                      width: 10,
                      height: 10,
                      borderRadius: '50%',
                      flexShrink: 0,
                      backgroundColor: COLORS[index % COLORS.length],
                    }} />
                    <span style={{
                      fontSize: 12,
                      color: isDarkChartTheme ? '#CBD5E1' : '#374151',
                      whiteSpace: 'nowrap',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                    }} title={entry.name}>
                      {entry.name}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        );
      }

      case 'donut': {
        const donutData = chartDataArray.map(item => ({
          name: chartCategoryLabel(item.label ?? item.name),
          value: item.value,
        }));
        return (
          <div ref={containerRef} style={{ width: '100%', height: '100%', display: 'flex', alignItems: 'center' }}>
            <div style={{ flex: isDashboard ? '1 1 100%' : '0 0 60%', height: height }}>
              <ResponsiveContainer width="100%" height="100%">
                <PieChart margin={margin}>
                  <Pie
                    data={donutData}
                    dataKey="value"
                    nameKey="name"
                    cx="50%"
                    cy="50%"
                    innerRadius={isDashboard ? 30 : 60}
                    outerRadius={isDashboard ? 60 : 120}
                    paddingAngle={2}
                    isAnimationActive={false}
                  >
                    {donutData.map((_, index) => (
                      <Cell key={`cell-${index}`} fill={COLORS[index % COLORS.length]} />
                    ))}
                  </Pie>
                  <Tooltip content={DebouncedTooltipContent} {...tooltipProps} />
                </PieChart>
              </ResponsiveContainer>
            </div>
            {!isDashboard && (
              <div style={{
                width: '40%',
                maxHeight: height,
                overflowY: 'auto',
                paddingLeft: 8,
                paddingRight: 4,
                display: 'flex',
                flexDirection: 'column',
                gap: 4,
                scrollbarWidth: 'thin',
                scrollbarColor: isDarkChartTheme ? '#475569 #1e293b' : '#cbd5e1 #f1f5f9',
              }}>
                {donutData.map((entry, index) => (
                  <div key={`legend-${index}`} style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                    <span style={{
                      display: 'inline-block',
                      width: 10,
                      height: 10,
                      borderRadius: '50%',
                      flexShrink: 0,
                      backgroundColor: COLORS[index % COLORS.length],
                    }} />
                    <span style={{
                      fontSize: 12,
                      color: isDarkChartTheme ? '#CBD5E1' : '#374151',
                      whiteSpace: 'nowrap',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                    }} title={entry.name}>
                      {entry.name}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        );
      }

      case 'bar': {
        const xAxisData = chartDataArray.map(item => item.x);
        const dataCount = xAxisData.length;
        const avgLabelLength = xAxisData.reduce((sum, label) => sum + String(label).length, 0) / (dataCount || 1);
        const maxLabelChars = isDashboard ? (dataCount > 6 ? 8 : 12) : (avgLabelLength > 12 ? 10 : 16);
        const barTickFormatter = (val) => {
          const s = String(val);
          return s.length > maxLabelChars ? s.slice(0, maxLabelChars) + '…' : s;
        };
        return (
          <div
            ref={containerRef}
            style={{ width: '100%', height: '100%' }}
            className="relative"
          >
            <ResponsiveContainer width="100%" height={height}>
              <BarChart data={chartDataArray} margin={margin}>
                {showGrid && <CartesianGrid stroke={gridStroke} strokeDasharray="3 3" />}
                <XAxis
                  dataKey="x"
                  angle={0}
                  textAnchor="middle"
                  height={30}
                  tickFormatter={barTickFormatter}
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  label={undefined}
                />
                <YAxis
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  width={isDashboard ? 40 : 60}
                  label={undefined}
                />
                <Tooltip
                  content={DebouncedTooltipContent}
                  formatter={tooltipValueFormatter}
                  cursor={isDarkChartTheme ? { fill: 'rgba(142, 81, 255, 0.12)' } : true}
                  {...tooltipProps}
                />
                <Bar
                  dataKey="y"
                  fill={primarySeriesColor}
                  activeBar={isDarkChartTheme ? { fill: '#A780FF' } : undefined}
                  isAnimationActive={false}
                />
              </BarChart>
            </ResponsiveContainer>
            {renderAxisLabelOverlay()}
          </div>
        );
      }

      case 'column': {
        return (
          <div
            ref={containerRef}
            style={{ width: '100%', height: '100%' }}
            className="relative"
          >
            <ResponsiveContainer width="100%" height={height}>
              <BarChart
                layout="vertical"
                data={chartDataArray}
                margin={margin}
              >
                {showGrid && <CartesianGrid stroke={gridStroke} strokeDasharray="3 3" />}
                <XAxis
                  type="number"
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  label={undefined}
                />
                <YAxis
                  dataKey="x"
                  type="category"
                  width={100}
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  label={undefined}
                />
                <Tooltip content={DebouncedTooltipContent} formatter={tooltipValueFormatter} {...tooltipProps} />
                <Bar dataKey="y" fill={primarySeriesColor} isAnimationActive={false} />
              </BarChart>
            </ResponsiveContainer>
            {renderAxisLabelOverlay()}
          </div>
        );
      }

      case 'line': {
        // Detect numeric fields for multi-line support
        let numericFields = [];

        if (Array.isArray(y_axis)) {
          numericFields = y_axis;
        } else if (Array.isArray(data) && data.length > 0) {
          const firstItem = data[0];
          const allKeys = Object.keys(firstItem);
          numericFields = allKeys.filter(key => {
            if (key === resolvedXAxis || key === x_axis) return false;
            const value = firstItem[key];
            return typeof value === 'number' || !isNaN(parseFloat(value));
          });
          const yKey = resolvedYAxis || y_axis;
          if (yKey && numericFields.includes(yKey)) {
            numericFields = [yKey, ...numericFields.filter(f => f !== yKey)];
          } else if (yKey) {
            numericFields = [yKey, ...numericFields];
          }
        } else {
          numericFields = y_axis ? [y_axis] : [];
        }

        const hasMultipleLines = numericFields.length > 1;

        // For multi-series: merge all y fields into each data point
        let lineData;
        if (hasMultipleLines && Array.isArray(data) && data.length > 0) {
          lineData = data.map(item => {
            const point = { x: chartCategoryLabel(item[resolvedXAxis] ?? item[x_axis]) };
            numericFields.forEach(field => {
              const v = item[field];
              point[field] = typeof v === 'number' ? v : parseFloat(v) || 0;
            });
            return point;
          });
        } else {
          lineData = chartDataArray;
        }

        return (
          <div
            ref={containerRef}
            style={{ width: '100%', height: '100%' }}
            className="relative"
          >
            <ResponsiveContainer width="100%" height={height}>
              <LineChart data={lineData} margin={margin}>
                {showGrid && <CartesianGrid stroke={gridStroke} strokeDasharray="3 3" />}
                <XAxis
                  dataKey="x"
                  angle={0}
                  textAnchor="middle"
                  height={30}
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  label={undefined}
                />
                <YAxis
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  width={isDashboard ? 40 : 60}
                  label={undefined}
                />
                <Tooltip content={DebouncedTooltipContent} formatter={tooltipValueFormatter} {...tooltipProps} />
                {hasMultipleLines && (
                  <Legend
                    layout="horizontal"
                    verticalAlign="top"
                    align="right"
                    wrapperStyle={{ paddingBottom: 10, paddingRight: 10, fontSize: 12, color: isDarkChartTheme ? '#CBD5E1' : undefined }}
                  />
                )}
                {hasMultipleLines
                  ? numericFields.map((field, index) => (
                      <Line
                        key={field}
                        type={isDarkChartTheme ? 'monotone' : 'linear'}
                        dataKey={field}
                        stroke={COLORS[index % COLORS.length]}
                        dot={false}
                        isAnimationActive={false}
                      />
                    ))
                  : (
                    <Line
                      type={isDarkChartTheme ? 'monotone' : 'linear'}
                      dataKey="y"
                      stroke={primarySeriesColor}
                      dot={false}
                      isAnimationActive={false}
                    />
                  )
                }
              </LineChart>
            </ResponsiveContainer>
            {renderAxisLabelOverlay()}
          </div>
        );
      }

      case 'area': {
        return (
          <div
            ref={containerRef}
            style={{ width: '100%', height: '100%' }}
            className="relative"
          >
            <ResponsiveContainer width="100%" height={height}>
              <AreaChart data={chartDataArray} margin={margin}>
                <defs>
                  <linearGradient id="areaColorY" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor={primarySeriesColor} stopOpacity={isDarkChartTheme ? 0.45 : 0.4} />
                    <stop offset="95%" stopColor={primarySeriesColor} stopOpacity={isDarkChartTheme ? 0.08 : 0.05} />
                  </linearGradient>
                </defs>
                {showGrid && <CartesianGrid stroke={gridStroke} strokeDasharray="3 3" />}
                <XAxis
                  dataKey="x"
                  angle={0}
                  textAnchor="middle"
                  height={30}
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  label={undefined}
                />
                <YAxis
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  width={isDashboard ? 40 : 60}
                  label={undefined}
                />
                <Tooltip content={DebouncedTooltipContent} formatter={tooltipValueFormatter} {...tooltipProps} />
                <Area
                  type={isDarkChartTheme ? 'monotone' : 'linear'}
                  dataKey="y"
                  stroke={primarySeriesColor}
                  fill="url(#areaColorY)"
                  isAnimationActive={false}
                />
              </AreaChart>
            </ResponsiveContainer>
            {renderAxisLabelOverlay()}
          </div>
        );
      }

      case 'scatter': {
        // Parse x values as numbers for scatter (fallback to index if non-numeric)
        const scatterData = chartDataArray.map((item, index) => ({
          x: typeof item.x === 'number' ? item.x : (parseFloat(item.x) || index),
          y: item.y,
        }));
        return (
          <div
            ref={containerRef}
            style={{ width: '100%', height: '100%' }}
            className="relative"
          >
            <ResponsiveContainer width="100%" height={height}>
              <ScatterChart margin={margin}>
                {showGrid && <CartesianGrid stroke={gridStroke} strokeDasharray="3 3" />}
                <XAxis
                  dataKey="x"
                  type="number"
                  name={xTooltipLabel}
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  label={undefined}
                />
                <YAxis
                  dataKey="y"
                  type="number"
                  name={yTooltipLabel}
                  tick={{ fontSize: isDashboard ? 10 : 12, fill: axisTickFill }}
                  tickLine={{ stroke: axisLineStroke }}
                  axisLine={{ stroke: axisLineStroke }}
                  width={isDashboard ? 40 : 60}
                  label={undefined}
                />
                <Tooltip content={DebouncedTooltipContent} cursor={{ stroke: gridStroke, strokeDasharray: '3 3' }} formatter={tooltipValueFormatter} {...tooltipProps} />
                <Scatter
                  data={scatterData}
                  fill={primarySeriesColor}
                  isAnimationActive={false}
                />
              </ScatterChart>
            </ResponsiveContainer>
            {renderAxisLabelOverlay()}
          </div>
        );
      }

      case 'metric':
      case 'scalar':
        return renderMetric(data);

      case 'gauge':
        return renderGauge(data);

      case 'table':
        return renderTable();

      case 'top_products_table':
        return <TopPerformingProductsTable isDashboard={isDashboard} />;

      default:
        return (
          <div className="text-gray-500 p-4 text-sm">
            Unsupported chart type: {currentChartType}
          </div>
        );
    }
  };

  const renderChartArea = () => {
    const inner = renderMUIChart();
    const isChatDarkOverlay = isDarkChartTheme;
    if (!filterLoading || !showFilterUi) return inner;
    return (
      <div className="relative w-full h-full min-h-[100px]">
        <div
          className={`absolute inset-0 z-40 flex items-center justify-center rounded-md ${isChatDarkOverlay ? 'bg-[#0f172a]/65' : 'bg-white/60'}`}
          aria-busy="true"
          aria-live="polite"
        >
          <svg className={`animate-spin h-7 w-7 ${isChatDarkOverlay ? 'text-violet-400' : 'text-blue-600'}`} fill="none" viewBox="0 0 24 24">
            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
            <path
              className="opacity-75"
              fill="currentColor"
              d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
            />
          </svg>
        </div>
        <div className="opacity-70 pointer-events-none">{inner}</div>
      </div>
    );
  };

  const renderMetric = (metricData) => {
    const isChatPurpleMetric = isDarkChartTheme;
    let metricValue = null;
    let metricKey = null;
    let metricTitle = chartData?.title || '';
    const pickMetricValue = (obj) => {
      if (!obj || typeof obj !== 'object') return { key: null, value: null };
      const keys = Object.keys(obj);
      const numericKey = keys.find(key => typeof obj[key] === 'number' || !isNaN(parseFloat(obj[key])));
      if (numericKey) return { key: numericKey, value: obj[numericKey] };
      const textKey = keys.find(key => obj[key] !== null && obj[key] !== undefined && String(obj[key]).trim() !== '');
      return textKey ? { key: textKey, value: obj[textKey] } : { key: null, value: null };
    };
    
    if (metricData && metricData.data && Array.isArray(metricData.data) && metricData.data.length > 0) {
      const picked = pickMetricValue(metricData.data[0]);
      metricValue = picked.value;
      metricKey = picked.key;
    } else if (Array.isArray(metricData) && metricData.length > 0) {
      const picked = pickMetricValue(metricData[0]);
      metricValue = picked.value;
      metricKey = picked.key;
    } else if (metricData && typeof metricData === 'object') {
      const { value, change, trend, title, target, comparison } = metricData;
      if (value !== undefined) {
        metricValue = value;
        metricKey = 'value';
        metricTitle = title || metricTitle;
      } else {
        const picked = pickMetricValue(metricData);
        metricValue = picked.value;
        metricKey = picked.key;
      }
    }
    
    const formatMetricValue = (val) => {
      if (val === null || val === undefined) return 'N/A';
      if (typeof val === 'string' && val.trim() === '') return 'N/A';
      return formatAnswerCell(metricKey || metricTitle, val);
    };
    
    const displayValue = formatMetricValue(metricValue);
    const displayTitle = (() => {
      const title = String(metricTitle || '').trim();
      if (!title) return '';
      if (/^metric(\s+widget)?$/i.test(title)) return '';
      return title;
    })();
    
    const getMetricIcon = (title) => {
      const titleLower = title.toLowerCase();
      if (titleLower.includes('revenue') || titleLower.includes('sales') || titleLower.includes('total') || titleLower.includes('money')) {
        return Coins;
      }
      if (titleLower.includes('order') || titleLower.includes('count') || titleLower.includes('quantity')) {
        return ShoppingCart;
      }
      if (titleLower.includes('user') || titleLower.includes('customer') || titleLower.includes('people')) {
        return Users;
      }
      if (titleLower.includes('rate') || titleLower.includes('conversion') || titleLower.includes('percentage')) {
        return TrendingUp;
      }
      if (titleLower.includes('product') || titleLower.includes('item')) {
        return ShoppingCart;
      }
      if (titleLower.includes('growth') || titleLower.includes('increase')) {
        return TrendingUp;
      }
      if (titleLower.includes('profit') || titleLower.includes('margin')) {
        return Coins;
      }
      if (titleLower.includes('time') || titleLower.includes('duration')) {
        return TrendingUp;
      }
      return BarChart3;
    };
    
    const MetricIcon = getMetricIcon(metricTitle);
    
    let progressValue = 50;
    if (metricData && typeof metricData === 'object') {
      if (metricData.progress !== undefined) {
        progressValue = parseFloat(metricData.progress) || 50;
      } else if (metricData.percentage !== undefined) {
        progressValue = parseFloat(metricData.percentage) || 50;
      } else if (metricData.completion !== undefined) {
        progressValue = parseFloat(metricData.completion) || 50;
      }
    }
    progressValue = Math.max(0, Math.min(100, progressValue));
    
    let changePercentage = null;
    let isPositiveChange = true;
    if (metricData && typeof metricData === 'object') {
      if (metricData.change !== undefined) {
        changePercentage = parseFloat(metricData.change);
        isPositiveChange = changePercentage >= 0;
      } else if (metricData.growth !== undefined) {
        changePercentage = parseFloat(metricData.growth);
        isPositiveChange = changePercentage >= 0;
      } else if (metricData.trend !== undefined) {
        changePercentage = parseFloat(metricData.trend);
        isPositiveChange = changePercentage >= 0;
      } else {
        const titleHash = metricTitle.split('').reduce((a, b) => {
          a = ((a << 5) - a) + b.charCodeAt(0);
          return a & a;
        }, 0);
        changePercentage = ((Math.abs(titleHash) % 20) + 1) / 10;
        isPositiveChange = titleHash % 2 === 0;
      }
    }
  
    const changeDisplay = changePercentage !== null 
      ? `${isPositiveChange ? '+' : ''}${changePercentage.toFixed(1)}%`
      : '+5.2%';
    
    return (
      <div className="w-full h-full flex flex-col justify-center items-center py-5 px-4">
        <div className={`text-4xl  leading-tight tracking-tight ${isChatPurpleMetric ? 'text-white' : 'text-gray-900'}`}>
          {displayValue}
        </div>
        {displayTitle && (
          <div className={`text-[13px] mt-1 ${isChatPurpleMetric ? 'text-white' : 'text-gray-600'}`}>
            {displayTitle}
          </div>
        )}
      </div>
    );
  };

  // Custom SVG arc gauge replacing the former MUI Gauge component.
  // The arc opens at the bottom (like a speedometer) spanning 220°.
  const renderGauge = (gaugeData) => {
    const isChatPurpleGauge = isDarkChartTheme;
    const { value, max = 100, title } = gaugeData || {};
    const safeValue = typeof value === 'number' ? value : (parseFloat(value) || 0);
    const safeMax = typeof max === 'number' ? max : (parseFloat(max) || 100);
    const pct = Math.max(0, Math.min(1, safeValue / safeMax));

    const size = isDashboard ? 120 : 200;
    const cx = size / 2;
    const cy = size / 2 + 10;
    const r = isDashboard ? 44 : 78;
    const strokeWidth = isDashboard ? 8 : 14;

    // Arc goes from 160° to 20° clockwise (220° total, opening at bottom).
    // In SVG, 0° = right (3 o'clock), angles increase clockwise.
    const toRad = (deg) => (deg * Math.PI) / 180;
    const START_DEG = 160;
    const TOTAL_SWEEP = 220;
    const END_DEG = (START_DEG + TOTAL_SWEEP) % 360; // 20

    const polarToXY = (deg) => ({
      x: cx + r * Math.cos(toRad(deg)),
      y: cy + r * Math.sin(toRad(deg)),
    });

    const buildArcPath = (fromDeg, toDeg, sweepDeg) => {
      const start = polarToXY(fromDeg);
      const end = polarToXY(toDeg);
      const largeArc = sweepDeg > 180 ? 1 : 0;
      return `M ${start.x.toFixed(2)} ${start.y.toFixed(2)} A ${r} ${r} 0 ${largeArc} 1 ${end.x.toFixed(2)} ${end.y.toFixed(2)}`;
    };

    const trackPath = buildArcPath(START_DEG, END_DEG, TOTAL_SWEEP);

    const currentSweep = TOTAL_SWEEP * pct;
    const currentDeg = (START_DEG + currentSweep) % 360;
    const valuePath = pct > 0.005 ? buildArcPath(START_DEG, currentDeg, currentSweep) : null;

    return (
      <div className="w-full h-full flex flex-col justify-center items-center p-6">
        <h3 className="text-sm font-medium text-gray-600 mb-4">{title || 'Performance'}</h3>
        <svg
          width={size}
          height={Math.round(size * 0.85)}
          viewBox={`0 0 ${size} ${Math.round(size * 0.85)}`}
          overflow="visible"
        >
          <path d={trackPath} stroke={isChatPurpleGauge ? '#334155' : '#e5e7eb'} strokeWidth={strokeWidth} fill="none" strokeLinecap="round" />
          {valuePath && (
            <path d={valuePath} stroke={isChatPurpleGauge ? THEME_ACCENT_COLOR : '#3B82F6'} strokeWidth={strokeWidth} fill="none" strokeLinecap="round" />
          )}
          <text
            x={cx}
            y={cy + 10}
            textAnchor="middle"
            dominantBaseline="middle"
            fill={isChatPurpleGauge ? '#E2E8F0' : '#111827'}
            fontSize={isDashboard ? 12 : 18}
            fontWeight="600"
          >
            {safeValue} / {safeMax}
          </text>
        </svg>
      </div>
    );
  };

  const renderTable = () => {
    const isChatDarkTable = isDarkChartTheme;
    let tableData = [];
    let columns = [];
    
    if (data && typeof data === 'object') {
      if (data.columns && data.rows && Array.isArray(data.columns) && Array.isArray(data.rows)) {
        columns = data.columns;
        tableData = data.rows;
      } else if (Array.isArray(data) && data.length > 0) {
        columns = Array.isArray(displayChartData?.columns) && displayChartData.columns.length
          ? displayChartData.columns
          : Object.keys(data[0]);
        tableData = data;
      } else if (data.labels && data.values && Array.isArray(data.labels) && Array.isArray(data.values)) {
        columns = ['Category', 'Value'];
        tableData = data.labels.map((label, index) => [label, data.values[index]]);
      }
    }

    const columnLabels = {
      ...(typeof displayChartData?.x_axis === 'string' &&
      displayChartData.x_axis &&
      displayChartData.x_axis_label
        ? { [displayChartData.x_axis]: displayChartData.x_axis_label }
        : {}),
      ...(typeof displayChartData?.y_axis === 'string' &&
      displayChartData.y_axis &&
      displayChartData.y_axis_label
        ? { [displayChartData.y_axis]: displayChartData.y_axis_label }
        : {}),
      ...(typeof displayChartData?.column_labels === 'object' && displayChartData.column_labels !== null
        ? displayChartData.column_labels
        : {}),
      ...(data &&
      typeof data === 'object' &&
      !Array.isArray(data) &&
      typeof data.column_labels === 'object' &&
      data.column_labels !== null
        ? data.column_labels
        : {}),
    };
    const headerLabel = (col) => columnLabels[col] ?? col;
    
    if (tableData.length === 0) {
      return (
        <div className="w-full h-full flex items-center justify-center">
          <div className="text-center text-gray-500">
            No table data available
          </div>
        </div>
      );
    }

    const formatCellValue = (cell, columnKey, maxLength = 30) => {
      const formatted = formatAnswerCell(columnKey, cell);
      if (isDashboard && formatted.length > maxLength) {
        return formatted.substring(0, maxLength - 3) + '...';
      }
      return formatted;
    };

    const getRowValueByColumnIndex = (row, columnIndex) => {
      const columnKey = columns[columnIndex];
      if (Array.isArray(row)) return row[columnIndex];
      if (row && typeof row === 'object') return row[columnKey];
      return undefined;
    };

    const compareSortableValues = (left, right) => {
      const leftEmpty = left === null || left === undefined || left === '';
      const rightEmpty = right === null || right === undefined || right === '';
      if (leftEmpty && rightEmpty) return 0;
      if (leftEmpty) return 1;
      if (rightEmpty) return -1;

      const leftNumber = typeof left === 'number' ? left : parseFloat(left);
      const rightNumber = typeof right === 'number' ? right : parseFloat(right);
      const bothNumeric = Number.isFinite(leftNumber) && Number.isFinite(rightNumber);
      if (bothNumeric) return leftNumber - rightNumber;

      return String(left).localeCompare(String(right), undefined, { numeric: true, sensitivity: 'base' });
    };

    const sortedTableData =
      !isDashboard && chatTableSort.columnIndex !== null
        ? [...tableData].sort((a, b) => {
            const left = getRowValueByColumnIndex(a, chatTableSort.columnIndex);
            const right = getRowValueByColumnIndex(b, chatTableSort.columnIndex);
            const base = compareSortableValues(left, right);
            return chatTableSort.direction === 'asc' ? base : -base;
          })
        : tableData;

    const MAX_DASHBOARD_TABLE_ROWS = 100;
    let displayData = sortedTableData;
    const isTableCapped = isDashboard && tableData.length > MAX_DASHBOARD_TABLE_ROWS;
    if (isTableCapped) {
      displayData = sortedTableData.slice(0, MAX_DASHBOARD_TABLE_ROWS);
    }
    const rowCountLabel = formatRowCountLabel(tableData.length, displayChartData?.rows_count);
    const tableViewportHeight = isDashboard ? '100%' : 400;

    // Chat tables aren't row-capped like dashboard ones — past a few hundred rows,
    // a plain <table> dumps every row into the DOM at once. Switch to a virtualized
    // (windowed) layout so only visible rows are ever mounted, regardless of table size.
    const VIRTUALIZE_ROW_THRESHOLD = 150;
    if (!isDashboard && displayData.length > VIRTUALIZE_ROW_THRESHOLD) {
      const ROW_HEIGHT = 40;
      const HEADER_HEIGHT = 40;
      const LIST_HEIGHT = 400 - HEADER_HEIGHT;
      const COLUMN_WIDTH = 180;
      const totalWidth = Math.max(columns.length * COLUMN_WIDTH, 1);
      const borderColor = isChatDarkTable ? 'rgba(142,81,255,0.20)' : '#e5e7eb';
      const cellBase = {
        width: COLUMN_WIDTH,
        flexShrink: 0,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '8px 12px',
        whiteSpace: 'nowrap',
        overflow: 'hidden',
        textOverflow: 'ellipsis',
        boxSizing: 'border-box',
      };

      const VirtualRow = ({ index, style }) => {
        const row = displayData[index];
        return (
          <div
            style={{
              ...style,
              display: 'flex',
              backgroundColor: isChatDarkTable ? '#25262A' : '#ffffff',
              borderBottom: `1px solid ${borderColor}`,
            }}
          >
            {columns.map((column, cellIndex) => {
              const cell = Array.isArray(row) ? row[cellIndex] : row?.[column];
              return (
              <div
                key={column}
                title={String(cell ?? '')}
                style={{
                  ...cellBase,
                  fontSize: '0.8125rem',
                  color: isChatDarkTable ? '#E5E7EB' : '#374151',
                  fontWeight: typeof cell === 'number' ? 500 : 400,
                  borderRight: cellIndex < columns.length - 1 ? `1px solid ${isChatDarkTable ? 'rgba(142,81,255,0.20)' : '#f3f4f6'}` : 'none',
                }}
              >
                {formatCellValue(cell, column, 30)}
              </div>
              );
            })}
          </div>
        );
      };

      return (
        <div className="w-full h-full flex flex-col overflow-hidden">
          <div className="flex-1" style={{ overflowX: 'auto', overflowY: 'hidden' }}>
            <div style={{ width: totalWidth, minWidth: '100%' }}>
              <div
                style={{
                  display: 'flex',
                  backgroundColor: isChatDarkTable ? '#25262A' : '#f1f5f9',
                  borderBottom: `1px solid ${borderColor}`,
                }}
              >
                {columns.map((column, index) => (
                  <div
                    key={index}
                    title={String(headerLabel(column))}
                    onClick={() => {
                      setChatTableSort((prev) => {
                        if (prev.columnIndex === index) {
                          return { columnIndex: index, direction: prev.direction === 'asc' ? 'desc' : 'asc' };
                        }
                        return { columnIndex: index, direction: 'asc' };
                      });
                    }}
                    style={{
                      ...cellBase,
                      justifyContent: 'flex-start',
                      cursor: 'pointer',
                      color: isChatDarkTable ? THEME_ACCENT_COLOR : '#64748b',
                      fontWeight: 600,
                      fontSize: '0.8125rem',
                      borderRight: index < columns.length - 1 ? `1px solid ${isChatDarkTable ? 'rgba(142,81,255,0.25)' : '#e2e8f0'}` : 'none',
                    }}
                  >
                    <span className="inline-flex items-center gap-1">
                      {headerLabel(column)}
                      {chatTableSort.columnIndex === index ? (
                        chatTableSort.direction === 'asc' ? (
                          <ArrowUp className={`w-3 h-3 ${isChatDarkTable ? 'text-[#8E51FF]' : 'text-blue-600'}`} />
                        ) : (
                          <ArrowDown className={`w-3 h-3 ${isChatDarkTable ? 'text-[#8E51FF]' : 'text-blue-600'}`} />
                        )
                      ) : (
                        <ArrowUpDown className={`w-3 h-3 ${isChatDarkTable ? 'text-slate-500' : 'text-gray-400'}`} />
                      )}
                    </span>
                  </div>
                ))}
              </div>
              <FixedSizeList
                height={LIST_HEIGHT}
                width={totalWidth}
                itemCount={displayData.length}
                itemSize={ROW_HEIGHT}
              >
                {VirtualRow}
              </FixedSizeList>
            </div>
          </div>

          <div className={`px-3 py-1.5 border-t text-xs flex-shrink-0 ${isChatDarkTable ? 'bg-[#25262A] text-[#8E51FF]' : 'bg-gray-50 border-gray-200 text-gray-600'}`}
            style={isChatDarkTable ? { borderColor: 'rgba(142,81,255,0.25)' } : undefined}>
            {rowCountLabel}{tableData.length > VIRTUALIZE_ROW_THRESHOLD ? ' (virtualized)' : ''}
            {requestTime && ` • ${requestTime.toFixed(0)}ms`}
          </div>
        </div>
      );
    }

    return (
      <div className="w-full h-full flex flex-col overflow-hidden">
        <TableContainer 
          component={Paper} 
          sx={{ 
            height: tableViewportHeight,
            width: '100%',
            boxShadow: 'none',
            border: 'none',
            backgroundColor: isChatDarkTable ? '#25262A' : '#ffffff',
            overflowX: 'auto',
            overflowY: 'auto',
            '&::-webkit-scrollbar': { width: '6px', height: '6px' },
            '&::-webkit-scrollbar-track': { background: isChatDarkTable ? '#25262A' : '#f1f1f1', borderRadius: '3px' },
            '&::-webkit-scrollbar-thumb': { background: isChatDarkTable ? THEME_ACCENT_COLOR : '#c1c1c1', borderRadius: '3px', '&:hover': { background: isChatDarkTable ? '#A780FF' : '#a8a8a8' } },
          }}
          className='text-left'
        >
          <Table stickyHeader size={isDashboard ? 'small' : 'medium'}>
            <TableHead>
              <TableRow>
                {columns.map((column, index) => (
                  <TableCell
                    key={index}
                    align="center"
                    sx={{
                      backgroundColor: isChatDarkTable ? '#25262A' : '#f1f5f9',
                      color: isChatDarkTable ? THEME_ACCENT_COLOR : '#64748b',
                      fontWeight: 600,
                      fontSize: isDashboard ? '0.75rem' : '0.8125rem',
                      borderRight: index < columns.length - 1 ? `1px solid ${isChatDarkTable ? 'rgba(142,81,255,0.25)' : '#e2e8f0'}` : 'none',
                      borderBottom: `1px solid ${isChatDarkTable ? 'rgba(142,81,255,0.25)' : '#e2e8f0'}`,
                      whiteSpace: 'nowrap',
                      minWidth: isDashboard ? '80px' : '100px',
                      maxWidth: isDashboard ? '200px' : '300px',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                    }}
                    className='!text-left !px-2 !py-2 !first:pl-3 !last:pr-3'
                    title={String(headerLabel(column))}
                    onClick={() => {
                      if (isDashboard) return;
                      setChatTableSort((prev) => {
                        if (prev.columnIndex === index) {
                          return {
                            columnIndex: index,
                            direction: prev.direction === 'asc' ? 'desc' : 'asc'
                          };
                        }
                        return { columnIndex: index, direction: 'asc' };
                      });
                    }}
                  >
                    <span className={isDashboard ? '' : 'inline-flex items-center gap-1 cursor-pointer'}>
                      {isDashboard && String(headerLabel(column)).length > 20 
                        ? String(headerLabel(column)).substring(0, 17) + '...' 
                        : headerLabel(column)}
                      {!isDashboard && (
                        chatTableSort.columnIndex === index ? (
                          chatTableSort.direction === 'asc' ? (
                          <ArrowUp className={`w-3 h-3 ${isChatDarkTable ? 'text-[#8E51FF]' : 'text-blue-600'}`} />
                          ) : (
                          <ArrowDown className={`w-3 h-3 ${isChatDarkTable ? 'text-[#8E51FF]' : 'text-blue-600'}`} />
                          )
                        ) : (
                          <ArrowUpDown className={`w-3 h-3 ${isChatDarkTable ? 'text-slate-500' : 'text-gray-400'}`} />
                        )
                      )}
                    </span>
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {displayData.map((row, rowIndex) => (
                <TableRow
                  key={rowIndex}
                  hover
                  sx={{
                    backgroundColor: isChatDarkTable ? '#25262A' : '#ffffff',
                    '&:hover': { backgroundColor: isChatDarkTable ? '#2d2f34' : '#e0f2fe' },
                    '&:last-child td': { borderBottom: 0 }
                  }}
                >
                  {columns.map((column, cellIndex) => {
                    const cell = Array.isArray(row) ? row[cellIndex] : row?.[column];
                    return (
                      <TableCell
                        key={column}
                        align="center"
                        sx={{
                          fontSize: isDashboard ? '0.75rem' : '0.8125rem',
                          color: isChatDarkTable ? '#E5E7EB' : '#374151',
                          fontWeight: typeof cell === 'number' ? 500 : 400,
                          borderRight: cellIndex < columns.length - 1 ? `1px solid ${isChatDarkTable ? 'rgba(142,81,255,0.20)' : '#f3f4f6'}` : 'none',
                          borderBottom: `1px solid ${isChatDarkTable ? 'rgba(142,81,255,0.20)' : '#e5e7eb'}`,
                          whiteSpace: 'nowrap',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          maxWidth: isDashboard ? '200px' : '300px',
                        }}
                        className='!text-left !px-2 !py-2 !first:pl-3 !last:pr-3'
                        title={String(cell ?? '')}
                      >
                        {formatCellValue(cell, column, isDashboard ? 25 : 30)}
                      </TableCell>
                    );
                  })}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
        
        {isTableCapped && isDashboard && (
          <div className="px-3 py-1.5 bg-[#1E1F24] text-xs text-white flex-shrink-0">
            Table exceeds 100 rows so limiting it to 100.
          </div>
        )}
        
        {!isDashboard && tableData.length > 0 && (
          <div className={`px-3 py-1.5 border-t text-xs flex-shrink-0 ${isChatDarkTable ? 'bg-[#25262A] text-[#8E51FF]' : 'bg-gray-50 border-gray-200 text-gray-600'}`}
            style={isChatDarkTable ? { borderColor: 'rgba(142,81,255,0.25)' } : undefined}>
            {rowCountLabel}
            {requestTime && ` • ${requestTime.toFixed(0)}ms`}
          </div>
        )}
      </div>
    );
  };

  // ── Dashboard mode ─────────────────────────────────────────────────────────
  if (isDashboard) {
    const isMetricOrGauge = isMetricLikeType(currentChartType);
    
    if (isMetricOrGauge) {
      return (
        <>
          <MetricContainer
            isDashboard={isDashboard}
            isEditMode={isEditMode}
            draggableHandle={<Move className="w-3 h-3 text-gray-600" />}
            title={editedTitle}
            isEditingTitle={isEditingTitle}
            onTitleEdit={handleTitleEdit}
            onTitleSave={handleTitleSave}
            onTitleKeyPress={handleTitleKeyPress}
            editedTitle={editedTitle}
            setEditedTitle={setEditedTitle}
            titleInputRef={titleInputRef}
            showMenu={showMenu}
            setShowMenu={setShowMenu}
            menuRef={menuRef}
            onChartTypeChange={onChartTypeChange}
            handleChartTypeChange={handleChartTypeChange}
            onEditChart={onEditChart}
            onDeleteChart={onDeleteChart}
            widgetId={widgetId}
            chartData={chartData}
            isChartRefreshing={effectiveIsRefreshing}
            lastRefreshedAt={effectiveLastRefreshedAt}
            refreshIntervalMinutes={effectiveRefreshInterval}
            effectiveIntervalMinutes={effectiveIntervalMinutes}
            lastRefreshError={effectiveLastError}
            onRefreshChart={onRefreshChart}
            onUpdateSchedule={onUpdateSchedule}
            onUpdateWidgetRefreshInterval={onUpdateWidgetRefreshInterval}
            isDashboardRefreshing={isDashboardRefreshing}
            alertBell={alertBell}
            dashboardId={dashboardId}
            canEdit={canEdit}
            onGenerateInsights={() => setShowInsightsModal(true)}
            connectionHealth={connectionHealth}
          >
            {renderMUIChart()}
          </MetricContainer>
          {dashboardId && widgetId && (
            <WidgetInsights
              isOpen={showInsightsModal}
              onClose={() => setShowInsightsModal(false)}
              dashboardId={dashboardId}
              widgetId={widgetId}
              widgetTitle={editedTitle}
            />
          )}
        </>
      );
    } else {
      return (
        <>
          <ChartContainer
            isDashboard={isDashboard}
            isEditMode={isEditMode}
            draggableHandle={<Move className="w-3 h-3 text-gray-600" />}
            title={editedTitle}
            isEditingTitle={isEditingTitle}
            onTitleEdit={handleTitleEdit}
            onTitleSave={handleTitleSave}
            onTitleKeyPress={handleTitleKeyPress}
            editedTitle={editedTitle}
            setEditedTitle={setEditedTitle}
            titleInputRef={titleInputRef}
            showMenu={showMenu}
            setShowMenu={setShowMenu}
            menuRef={menuRef}
            onChartTypeChange={onChartTypeChange}
            handleChartTypeChange={handleChartTypeChange}
            onEditChart={onEditChart}
            onDeleteChart={onDeleteChart}
            widgetId={widgetId}
            chartData={chartData}
            isChartRefreshing={effectiveIsRefreshing}
            lastRefreshedAt={effectiveLastRefreshedAt}
            refreshIntervalMinutes={effectiveRefreshInterval}
            effectiveIntervalMinutes={effectiveIntervalMinutes}
            lastRefreshError={effectiveLastError}
            onRefreshChart={onRefreshChart}
            onUpdateSchedule={onUpdateSchedule}
            onUpdateWidgetRefreshInterval={onUpdateWidgetRefreshInterval}
            isDashboardRefreshing={isDashboardRefreshing}
            alertBell={alertBell}
            dashboardId={dashboardId}
            onGenerateInsights={() => setShowInsightsModal(true)}
            canEdit={canEdit}
            canDelete={canDelete}
            headerActions={chartFilterControl}
            connectionHealth={connectionHealth}
          >
            {renderChartArea()}
          </ChartContainer>
          {dashboardId && widgetId && (
            <WidgetInsights
              isOpen={showInsightsModal}
              onClose={() => setShowInsightsModal(false)}
              dashboardId={dashboardId}
              widgetId={widgetId}
              widgetTitle={editedTitle}
            />
          )}
        </>
      );
    }
  }

  // ── Chat mode ──────────────────────────────────────────────────────────────
  const isMetricOrGauge = isMetricLikeType(currentChartType);
  const normalizedType = String(currentChartType || '').toLowerCase().trim();

  // ChatInterface can provide its own outer card/header/chips and
  // request raw chart content only.
  if (useExternalChatContainer && !isDashboard) {
    const externalFilterControl = showFilterUi ? (
      <ChartFilterPopover
        filters={rawAvailableFilters}
        activeFilters={activeFilters}
        disabled={filterLoading}
        onSelectValue={handleFilterSelect}
        onClearField={handleClearFilterField}
        onClearAll={handleClearAllFilters}
        compact={false}
        controlledOpen={showFilterControlInExternal}
        onOpenChange={(val) => { if (!val) onFilterControlClose?.(); }}
      />
    ) : null;
    return (
      <div className="w-full h-full relative" ref={chatChartRef}>
        {showFilterControlInExternal && externalFilterControl && (
          <div className="absolute top-2 right-2 z-20">
            {externalFilterControl}
          </div>
        )}
        {isMetricOrGauge ? renderMUIChart() : renderChartArea()}
      </div>
    );
  }

  const canCopyInChat = normalizedType === 'bar' || normalizedType === 'table';
  const canDownloadInChat =
    !!normalizedType &&
    !canCopyInChat &&
    !['metric', 'gauge', 'scalar', 'top_products_table'].includes(normalizedType);

  const copyTableAsExcel = async () => {
    try {
      const tableSource = displayChartData?.data;
      if (!tableSource) return;

      let header = [];
      let rows = [];

      const columnLabelsForExport = {
        ...(typeof displayChartData?.x_axis === 'string' &&
        displayChartData.x_axis &&
        displayChartData.x_axis_label
          ? { [displayChartData.x_axis]: displayChartData.x_axis_label }
          : {}),
        ...(typeof displayChartData?.y_axis === 'string' &&
        displayChartData.y_axis &&
        displayChartData.y_axis_label
          ? { [displayChartData.y_axis]: displayChartData.y_axis_label }
          : {}),
        ...(typeof displayChartData?.column_labels === 'object' && displayChartData.column_labels !== null
          ? displayChartData.column_labels
          : {}),
        ...(typeof tableSource?.column_labels === 'object' && tableSource.column_labels !== null
          ? tableSource.column_labels
          : {}),
      };

      if (tableSource.columns && tableSource.rows) {
        header = tableSource.columns;
        rows = tableSource.rows.map((row) =>
          Array.isArray(row) ? row : Object.values(row)
        );
      } else if (Array.isArray(tableSource) && tableSource.length > 0) {
        header = Object.keys(tableSource[0]);
        rows = tableSource.map((row) => header.map((key) => row[key]));
      } else if (
        tableSource.labels &&
        tableSource.values &&
        Array.isArray(tableSource.labels) &&
        Array.isArray(tableSource.values)
      ) {
        header = ['Category', 'Value'];
        rows = tableSource.labels.map((label, index) => [
          label,
          tableSource.values[index]
        ]);
      } else {
        return;
      }

      const escapeCell = (cell) => {
        if (cell === null || cell === undefined) return '';
        const str = String(cell);
        if (str.includes('\t') || str.includes('\n') || str.includes('"')) {
          return `"${str.replace(/"/g, '""')}"`;
        }
        return str;
      };

      const displayHeader = header.map((h) => columnLabelsForExport[h] ?? h);

      const lines = [];
      if (header.length) {
        lines.push(displayHeader.map(escapeCell).join('\t'));
      }
      rows.forEach((row) => {
        lines.push(row.map(escapeCell).join('\t'));
      });

      const tsv = lines.join('\n');
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(tsv);
      }
    } catch (error) {
      console.error('Failed to copy table as Excel:', error);
    }
  };

  const copyChartAsImage = async () => {
    try {
      const element = chatChartRef.current;
      if (!element) return;

      const svgElements = element.querySelectorAll('svg');
      if (!svgElements || svgElements.length === 0) return;

      let svg = null;
      let maxArea = 0;
      svgElements.forEach((node) => {
        const rect = node.getBoundingClientRect();
        const area = (rect.width || 0) * (rect.height || 0);
        if (area > maxArea) {
          maxArea = area;
          svg = node;
        }
      });
      if (!svg) return;

      const serializer = new XMLSerializer();
      const svgString = serializer.serializeToString(svg);

      const svgBlob = new Blob([svgString], {
        type: 'image/svg+xml;charset=utf-8'
      });
      const url = URL.createObjectURL(svgBlob);

      await new Promise((resolve, reject) => {
        const img = new Image();
        img.onload = () => {
          try {
            const rect = svg.getBoundingClientRect();
            const width = rect.width || 600;
            const height = rect.height || 400;

            const canvas = document.createElement('canvas');
            canvas.width = width;
            canvas.height = height;
            const ctx = canvas.getContext('2d');
            if (!ctx) {
              reject(new Error('Canvas 2D context not available'));
              return;
            }
            ctx.fillStyle = '#ffffff';
            ctx.fillRect(0, 0, width, height);
            ctx.drawImage(img, 0, 0, width, height);

            canvas.toBlob(
              async (blob) => {
                if (!blob) {
                  reject(new Error('Failed to create PNG blob'));
                  return;
                }

                const clipboardSupported =
                  navigator.clipboard &&
                  typeof navigator.clipboard.write === 'function' &&
                  'ClipboardItem' in window;

                if (clipboardSupported) {
                  try {
                    const item = new ClipboardItem({ 'image/png': blob });
                    await navigator.clipboard.write([item]);
                    resolve(null);
                    return;
                  } catch (err) {
                    console.warn('Clipboard PNG write failed, falling back to download:', err);
                  }
                }

                const pngUrl = URL.createObjectURL(blob);
                const link = document.createElement('a');
                link.href = pngUrl;
                link.download = 'chart.png';
                document.body.appendChild(link);
                link.click();
                document.body.removeChild(link);
                URL.revokeObjectURL(pngUrl);
                resolve(null);
              },
              'image/png',
              1.0
            );
          } catch (err) {
            reject(err);
          } finally {
            URL.revokeObjectURL(url);
          }
        };
        img.onerror = (e) => {
          URL.revokeObjectURL(url);
          reject(e);
        };
        img.src = url;
      });
    } catch (error) {
      console.error('Failed to copy chart image:', error);
    }
  };

  const downloadChartAsSvg = () => {
    try {
      const element = chatChartRef.current;
      if (!element) return;

      const svgElements = element.querySelectorAll('svg');
      if (!svgElements || svgElements.length === 0) return;

      let svg = null;
      let maxArea = 0;
      svgElements.forEach((node) => {
        const rect = node.getBoundingClientRect();
        const area = (rect.width || 0) * (rect.height || 0);
        if (area > maxArea) {
          maxArea = area;
          svg = node;
        }
      });
      if (!svg) return;

      const serializer = new XMLSerializer();
      let svgString = serializer.serializeToString(svg);

      if (!svgString.match(/^<svg[^>]+xmlns="/)) {
        svgString = svgString.replace(
          /^<svg/,
          '<svg xmlns="http://www.w3.org/2000/svg"'
        );
      }

      const blob = new Blob([svgString], {
        type: 'image/svg+xml;charset=utf-8'
      });
      const url = URL.createObjectURL(blob);

      const link = document.createElement('a');
      link.href = url;
      link.download = 'chart.svg';
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);
    } catch (error) {
      console.error('Failed to download chart SVG:', error);
    }
  };

  const handleCopyClick = () => {
    if (currentChartType === 'table') {
      copyTableAsExcel();
    } else {
      copyChartAsImage();
    }
  };

  const openHelpTrain = () => {
    setHelpTrainError('');
    setHelpTrainText('');
    setHelpTrainConflict(null);
    setHelpConflictChoice('use_new');
    setHelpConflictExistingId(null);
    setHelpConflictReplacement('');
    setHelpConflictSubmitting(false);
    setIsHelpTrainOpen(true);
    setShowChatMenu(false);
  };

  const clearHelpTrainConflictState = () => {
    setHelpTrainConflict(null);
    setHelpConflictChoice('use_new');
    setHelpConflictExistingId(null);
    setHelpConflictReplacement('');
    setHelpConflictSubmitting(false);
  };

  const closeHelpTrain = async () => {
    if (helpTrainSubmitting || helpConflictSubmitting) return;
    const draftId = Number(helpTrainConflict?.draft_id);
    if (Number.isInteger(draftId) && draftId > 0 && connectionId) {
      clearHelpTrainConflictState();
      setIsHelpTrainOpen(false);
      setHelpTrainText('');
      setHelpTrainError('');
      try {
        await resolveFeedbackConflict({
          connectionId,
          draftId,
          choice: 'cancel',
        }).unwrap();
      } catch (_) {
        // Ignore cancel API failure; modal already closed.
      }
      return;
    }
    setIsHelpTrainOpen(false);
    setHelpTrainText('');
    setHelpTrainError('');
    clearHelpTrainConflictState();
  };

  const submitHelpTrain = async () => {
    const text = helpTrainText.trim();
    if (!text) {
      setHelpTrainError('Please write a rule before sending.');
      return;
    }
    if (!connectionId) {
      setHelpTrainError('No connection selected.');
      return;
    }

    setHelpTrainSubmitting(true);
    setHelpTrainError('');

    const payload = {
      connectionId,
      feedback_type: 'not_satisfied',
      comment: text,
      original_query: prompt || chartData?.prompt || chartData?.title || '',
      original_sql: chartData?.sql_query || null,
      session_id: null,
      message_id: null,
    };

    try {
      await sendFeedback(payload).unwrap();
      setHelpTrainSubmitting(false);
      setIsHelpTrainOpen(false);
      setHelpTrainText('');
      clearHelpTrainConflictState();
      showToast('GENERIC_SUCCESS', 'Sent for admin review.');
    } catch (e) {
      setHelpTrainSubmitting(false);
      const conflictDetail = conflictDetailFromError(e);
      if (conflictDetail) {
        setHelpTrainConflict(conflictDetail);
        setHelpConflictChoice('use_new');
        setHelpConflictExistingId(conflictDetail.existing?.[0]?.feedback_id ?? null);
        setHelpConflictReplacement('');
        setHelpTrainError('');
        return;
      }
      const status = Number(e?.status ?? e?.originalStatus);
      const detail = typeof e?.data?.detail === 'string' ? e.data.detail : '';
      if (status === 400) {
        // Company-knowledge correction wasn't relevant enough to save.
        setHelpTrainError(detail || "This feedback wasn't relevant enough to save as company knowledge.");
      } else if (status === 403) {
        setHelpTrainError(detail || 'You are not authorized to give feedback for this connection.');
      } else {
        setHelpTrainError('Failed to send. Please try again.');
      }
    }
  };

  const confirmHelpTrainConflict = async () => {
    if (!helpTrainConflict || !connectionId || helpConflictSubmitting) return;
    const draftId = Number(helpTrainConflict.draft_id);
    const body = buildResolveConflictBody({
      choice: helpConflictChoice,
      existingId: helpConflictExistingId,
      replacement: helpConflictReplacement,
    });
    if (!Number.isInteger(draftId) || draftId <= 0 || !body) return;

    setHelpConflictSubmitting(true);
    try {
      await resolveFeedbackConflict({
        connectionId,
        draftId,
        ...body,
      }).unwrap();
      setIsHelpTrainOpen(false);
      setHelpTrainText('');
      setHelpTrainError('');
      clearHelpTrainConflictState();
      showToast('GENERIC_SUCCESS', 'Sent for admin review.');
    } catch (_) {
      setHelpConflictSubmitting(false);
      showToast('GENERIC_ERROR', 'Failed to resolve feedback conflict. Please try again.');
    }
  };

  const renderHelpTrainModal = () => {
    if (!isHelpTrainOpen) return null;
    return (
      <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40">
        <div className="bg-white rounded-lg shadow-xl w-full max-w-md p-4">
          {helpTrainConflict ? (
            <FeedbackConflictPicker
              detail={helpTrainConflict}
              choice={helpConflictChoice}
              onChoice={setHelpConflictChoice}
              existingId={helpConflictExistingId}
              onExistingId={setHelpConflictExistingId}
              replacement={helpConflictReplacement}
              onReplacement={setHelpConflictReplacement}
              submitting={helpConflictSubmitting}
              onConfirm={confirmHelpTrainConflict}
              onCancel={closeHelpTrain}
              dark={false}
            />
          ) : (
            <>
              <h3 className="text-sm font-semibold text-gray-800 mb-2">Help Train Ally</h3>
              <p className="text-xs text-gray-500 mb-3">
                Write a rule to help Ally respond better next time.
              </p>
              <textarea
                className="w-full border border-gray-300 rounded-md p-2 text-sm text-gray-800 resize-y min-h-[100px] focus:outline-none focus:ring-1 focus:ring-blue-500"
                placeholder="e.g. When asked about revenue, always filter by paid orders..."
                value={helpTrainText}
                onChange={(e) => setHelpTrainText(e.target.value)}
                disabled={helpTrainSubmitting}
              />
              {helpTrainError && (
                <div className="mt-2 text-xs text-red-600">{helpTrainError}</div>
              )}
              <div className="mt-4 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={closeHelpTrain}
                  disabled={helpTrainSubmitting}
                  className="px-3 py-1.5 text-xs rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={submitHelpTrain}
                  disabled={helpTrainSubmitting}
                  className="px-3 py-1.5 text-xs rounded-md bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50"
                >
                  {helpTrainSubmitting ? 'Sending...' : 'Send'}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    );
  };
  
  if (isMetricOrGauge) {
    return (
      <>
        <MetricContainer
          isDashboard={false}
          title={chartData.title || (isMetricLikeType(currentChartType) && String(currentChartType).toLowerCase() !== 'gauge' ? 'Metric Widget' : 'Gauge Widget')}
          onSaveChart={onSaveChart ? (_chartData, saveType) => handleSave(saveType) : null}
          connectionId={connectionId}
          tableName={tableName}
          prompt={prompt}
          isSaving={isSaving}
          chartData={chartData}
          currentChartType={currentChartType}
          onChartTypeChange={onChartTypeChange}
          handleChartTypeChange={handleChartTypeChange}
          headerActions={
            <div className="relative" ref={chatMenuRef}>
              <button
                type="button"
                onClick={() => setShowChatMenu((v) => !v)}
                className="p-2 rounded-md border border-gray-300 text-gray-600 hover:bg-gray-100 hover:text-gray-800 transition-colors"
                title="More"
              >
                <svg className="w-4 h-4" fill="currentColor" viewBox="0 0 20 20">
                  <path d="M10 6a2 2 0 110-4 2 2 0 010 4zM10 12a2 2 0 110-4 2 2 0 010 4zM10 18a2 2 0 110-4 2 2 0 010 4z" />
                </svg>
              </button>
              {showChatMenu && (
                <div className="absolute right-0 mt-2 w-48 bg-white border border-gray-200 rounded-lg shadow-lg z-50">
                  <div className="py-1">
                    <button
                      type="button"
                      onClick={openHelpTrain}
                      className="w-full text-left px-3 py-2 text-xs text-gray-700 hover:bg-gray-100"
                    >
                      Help Train Ally
                    </button>
                  </div>
                </div>
              )}
            </div>
          }
        >
          <div className="w-full h-full" ref={chatChartRef}>
            {renderMUIChart()}
          </div>
        </MetricContainer>

        {renderHelpTrainModal()}
      </>
    );
  } else {
    return (
      <>
        <ChartContainer
          isDashboard={false}
          title={chartData.title || (currentChartType === 'table' ? 'Data Table' : `${currentChartType} Chart`)}
          headerActions={
            <div className="flex items-center space-x-2">
              <div className="relative" ref={chatMenuRef}>
                <button
                  type="button"
                  onClick={() => setShowChatMenu((v) => !v)}
                  className="p-2 rounded-md border border-gray-300 text-gray-600 hover:bg-gray-100 hover:text-gray-800 transition-colors"
                  title="More"
                >
                  <svg className="w-4 h-4" fill="currentColor" viewBox="0 0 20 20">
                    <path d="M10 6a2 2 0 110-4 2 2 0 010 4zM10 12a2 2 0 110-4 2 2 0 010 4zM10 18a2 2 0 110-4 2 2 0 010 4z" />
                  </svg>
                </button>
                {showChatMenu && (
                  <div className="absolute right-0 mt-2 w-48 bg-white border border-gray-200 rounded-lg shadow-lg z-50">
                    <div className="py-1">
                      {canCopyInChat && (
                        <button
                          type="button"
                          onClick={() => {
                            handleCopyClick();
                            setShowChatMenu(false);
                          }}
                          className="w-full text-left px-3 py-2 text-xs text-gray-700 hover:bg-gray-100"
                        >
                          Copy
                        </button>
                      )}
                      {canDownloadInChat && (
                        <button
                          type="button"
                          onClick={() => {
                            downloadChartAsSvg();
                            setShowChatMenu(false);
                          }}
                          className="w-full text-left px-3 py-2 text-xs text-gray-700 hover:bg-gray-100"
                        >
                          Download
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={openHelpTrain}
                        className="w-full text-left px-3 py-2 text-xs text-gray-700 hover:bg-gray-100"
                      >
                        Help Train Ally
                      </button>
                    </div>
                  </div>
                )}
              </div>

              <ChartTypeDropdown
                currentType={currentChartType}
                onTypeChange={handleChartTypeChange}
                chartData={chartData}
                disabled={isSaving}
              />

              {chartFilterControl}

              {onSaveChart && connectionId && tableName && prompt && (
                <div className="relative" ref={saveDropdownRef}>
                  <button
                    onClick={() => setShowSaveDropdown(!showSaveDropdown)}
                    disabled={isSaving}
                    className=" p-2 bg-blue-600 hover:bg-blue-700 disabled:bg-blue-400 text-white rounded-md transition-colors duration-200"
                    title="Save Chart"
                  >
                    {isSaving ? (
                      <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                        <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                        <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                      </svg>
                    ) : (
                      <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 7H5a2 2 0 00-2 2v9a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-3m-1 4l-3 3m0 0l-3-3m3 3V4" />
                      </svg>
                    )}
                  </button>
                  
                  {showSaveDropdown && (
                    <div className="absolute right-0 mt-2 w-48 bg-white rounded-md shadow-lg py-1 z-10 border border-gray-200">
                      <button
                        onClick={() => handleSave('dashboard')}
                        className="w-full text-left px-4 py-2 text-sm text-gray-700 hover:bg-gray-100 flex items-center gap-2"
                      >
                        <svg className="w-4 h-4 text-blue-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 7H5a2 2 0 00-2 2v9a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-3m-1 4l-3 3m0 0l-3-3m3 3V4" />
                        </svg>
                        Save to Dashboard
                      </button>
                      {!isMetricLikeType(currentChartType) && (
                        <button
                          onClick={() => handleSave('report')}
                          className="w-full text-left px-4 py-2 text-sm text-gray-700 hover:bg-gray-100 flex items-center gap-2"
                        >
                          <svg className="w-4 h-4 text-green-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
                          </svg>
                          Save as Report
                        </button>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          }
        >
          <div className="w-full h-full" ref={chatChartRef}>
            {renderChartArea()}
          </div>
        </ChartContainer>

        {renderHelpTrainModal()}
      </>
    );
  }
});

export default ChartRenderer;
