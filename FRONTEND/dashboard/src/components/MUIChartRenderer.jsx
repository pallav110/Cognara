import React, { useState, useEffect, useRef } from 'react';
import {
  BarChart, Bar,
  LineChart, Line,
  AreaChart, Area,
  PieChart, Pie, Cell,
  ScatterChart, Scatter,
  XAxis, YAxis, CartesianGrid, Tooltip, Legend,
  ResponsiveContainer,
} from 'recharts';
import { Move } from 'lucide-react';
import ChartTypeDropdown from './ChartTypeDropdown';
import ChartContainer from './ChartContainer';
import MetricContainer from './MetricContainer';
import { useUpdateChartTitleMutation } from '../store/api/connectionsApi';
import { chartCategoryLabel, mapRowsToChartPoints, resolveChartAxes } from '../utils/answerPresentation';

const COLORS = [
  '#3B82F6', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6',
  '#06B6D4', '#84CC16', '#F97316', '#EC4899', '#6366F1'
];

const MUIChartRenderer = ({ 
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
  currentChartType: propCurrentChartType, 
  widgetId, 
  isEditMode = false, 
  draggableHandle 
}) => {
  const [updateChartTitle] = useUpdateChartTitleMutation();
  const [currentChartType, setCurrentChartType] = useState(propCurrentChartType || 'bar');
  const [showMenu, setShowMenu] = useState(false);
  const [showSaveDropdown, setShowSaveDropdown] = useState(false);
  const [isEditingTitle, setIsEditingTitle] = useState(false);
  const [editedTitle, setEditedTitle] = useState(chartData?.prompt || chartData?.title || 'Chart');
  const menuRef = useRef(null);
  const saveDropdownRef = useRef(null);
  const titleInputRef = useRef(null);
  const chatChartRef = useRef(null);

  useEffect(() => {
    setEditedTitle(chartData?.prompt || chartData?.title || 'Chart');
  }, [chartData?.prompt, chartData?.title]);

  useEffect(() => {
    const handleClickOutside = (event) => {
      if (menuRef.current && !menuRef.current.contains(event.target)) {
        setShowMenu(false);
      }
      if (saveDropdownRef.current && !saveDropdownRef.current.contains(event.target)) {
        setShowSaveDropdown(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  useEffect(() => {
    if (propCurrentChartType) {
      setCurrentChartType(propCurrentChartType);
    } else if (chartData?.type) {
      setCurrentChartType(chartData.type);
    }
  }, [propCurrentChartType, chartData?.type]);

  const handleTitleEdit = () => {
    setIsEditingTitle(true);
    setTimeout(() => titleInputRef.current?.focus(), 0);
  };

  const handleTitleSave = async () => {
    if (isDashboard) {
      setIsEditingTitle(false);
      return;
    }
    try {
      await updateChartTitle({
        chartId: widgetId,
        title: editedTitle
      }).unwrap();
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

  if (!chartData || typeof chartData !== 'object' || !chartData.type || !chartData.data) {
    return <div className="text-gray-500 p-4">No chart data available</div>;
  }

  const { type: originalType, data, x_axis, y_axis, requestTime } = chartData;
  const { xAxis: resolvedXAxis, yAxis: resolvedYAxis } = resolveChartAxes(data, x_axis, y_axis);

  const xAxisDisplay =
    chartData?.widget_config?.x_axis_label ||
    chartData?.x_axis_label ||
    chartData?.column_labels?.[resolvedXAxis] ||
    resolvedXAxis ||
    chartData?.x_axis ||
    '';
  const yAxisDisplay =
    chartData?.widget_config?.y_axis_label ||
    chartData?.y_axis_label ||
    chartData?.column_labels?.[resolvedYAxis] ||
    resolvedYAxis ||
    chartData?.y_axis ||
    '';

  const handleChartTypeChange = (newType) => {
    const currentIsMetricOrGauge = currentChartType === 'metric' || currentChartType === 'gauge';
    const newIsMetricOrGauge = newType === 'metric' || newType === 'gauge';
    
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
      const chartDataToSave = {
        prompt,
        chart_type: currentChartType,
        chart_data: { ...chartData, type: currentChartType },
        connection_id: connectionId,
        table_name: tableName,
        title: chartData.title || `Chart from ${prompt.substring(0, 30)}...`,
        sql_query: chartData.sql_query || null
      };
      onSaveChart(chartDataToSave, saveType);
      setShowSaveDropdown(false);
    } catch (error) {
      console.error('Error saving chart:', error);
    }
  };

  const normalizeChartData = (data, chartType, xAxis, yAxis) => {
    try {
      if (chartType === 'metric' || chartType === 'gauge' || chartType === 'table') {
        return data;
      }

      if (data && data.labels && data.values) {
        if (chartType === 'pie' || chartType === 'donut') {
          return data.labels.map((label, index) => ({
            id: index,
            value: data.values[index],
            label: label
          }));
        }
        return data.labels.map((label, index) => ({
          x: label,
          y: data.values[index]
        }));
      }

      if (Array.isArray(data)) {
        const mapped = mapRowsToChartPoints(
          data,
          xAxis,
          yAxis,
          { pie: chartType === 'pie' || chartType === 'donut' },
        );
        if (mapped.length) return mapped;

        if (chartType === 'pie' || chartType === 'donut') {
          return data.map((item, index) => ({
            id: index,
            value: typeof item.value === 'number' ? item.value : parseFloat(item.value) || 0,
            label: chartCategoryLabel(item.label ?? item.name)
          }));
        }

        return data.map(item => ({
          x: chartCategoryLabel(item.label ?? item.name ?? item.x),
          y: typeof item.value === 'number' ? item.value : (typeof item.y === 'number' ? item.y : parseFloat(item.value ?? item.y) || 0)
        }));
      }

      if (typeof data === 'object') {
        const entries = Object.entries(data);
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
      console.error('Error transforming chart data:', error);
      return [];
    }
  };

  const chartDataArray = normalizeChartData(
    data,
    currentChartType,
    resolvedXAxis ?? x_axis,
    resolvedYAxis ?? y_axis,
  );

  const renderMUIChart = () => {
    const containerHeight = isDashboard ? 200 : 400;
    const margin = isDashboard ? { top: 10, right: 15, left: 15, bottom: 10 } : { top: 20, right: 30, left: 20, bottom: 60 };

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
      case 'pie':
        return (
          <PieChart
            series={[{
              data: chartDataArray,
              highlightScope: { faded: 'global', highlighted: 'item' },
              faded: { innerRadius: 30, additionalRadius: -30, color: 'gray' },
            }]}
            skipAnimation
            height={containerHeight}
            colors={COLORS}
            margin={margin}
            slotProps={{
              legend: {
                direction: 'row',
                position: { vertical: 'bottom', horizontal: 'middle' },
                padding: 0,
              },
            }}
          />
        );

      case 'donut':
        return (
          <PieChart
            series={[{
              data: chartDataArray,
              innerRadius: isDashboard ? 30 : 60,
              outerRadius: isDashboard ? 60 : 120,
              paddingAngle: 2,
              cornerRadius: 5,
              highlightScope: { faded: 'global', highlighted: 'item' },
              faded: { innerRadius: 30, additionalRadius: -30, color: 'gray' },
            }]}
            skipAnimation
            height={containerHeight}
            colors={COLORS}
            margin={margin}
            slotProps={{
              legend: {
                direction: 'row',
                position: { vertical: 'bottom', horizontal: 'middle' },
                padding: 0,
              },
            }}
          />
        );

      case 'bar':
        const xAxisData = chartDataArray.map(item => item.x);
        const seriesData = chartDataArray.map(item => item.y);
        return (
          <BarChart
            xAxis={[{ 
              scaleType: 'band', 
              data: xAxisData,
              tickLabelStyle: {
                angle: isDashboard ? 0 : -45,
                textAnchor: 'end',
                fontSize: isDashboard ? 10 : 12,
              }
            }]}
            series={[{ 
              data: seriesData,
              color: COLORS[0]
            }]}
            skipAnimation
            height={containerHeight}
            margin={margin}
            grid={{ vertical: true, horizontal: true }}
          />
        );

      case 'column':
        const yAxisData = chartDataArray.map(item => item.x);
        const columnSeriesData = chartDataArray.map(item => item.y);
        return (
          <BarChart
            yAxis={[{ 
              scaleType: 'band', 
              data: yAxisData,
              tickLabelStyle: {
                fontSize: isDashboard ? 10 : 12,
              }
            }]}
            series={[{ 
              data: columnSeriesData,
              color: COLORS[0]
            }]}
            layout="horizontal"
            skipAnimation
            height={containerHeight}
            margin={margin}
            grid={{ vertical: true, horizontal: true }}
          />
        );

      case 'line':
        const lineXAxisData = chartDataArray.map(item => item.x);
        const lineSeriesData = chartDataArray.map(item => item.y);
        return (
          <LineChart
            xAxis={[{ 
              scaleType: 'band', 
              data: lineXAxisData,
              tickLabelStyle: {
                angle: isDashboard ? 0 : -45,
                textAnchor: 'end',
                fontSize: isDashboard ? 10 : 12,
              }
            }]}
            series={[{
              data: lineSeriesData,
              color: COLORS[0],
              curve: 'linear'
            }]}
            skipAnimation
            height={containerHeight}
            margin={margin}
            grid={{ vertical: true, horizontal: true }}
          />
        );

      case 'area':
        const areaXAxisData = chartDataArray.map(item => item.x);
        const areaSeriesData = chartDataArray.map(item => item.y);
        return (
          <LineChart
            xAxis={[{ 
              scaleType: 'band', 
              data: areaXAxisData,
              tickLabelStyle: {
                angle: isDashboard ? 0 : -45,
                textAnchor: 'end',
                fontSize: isDashboard ? 10 : 12,
              }
            }]}
            series={[{
              data: areaSeriesData,
              area: true,
              color: COLORS[0],
              curve: 'linear'
            }]}
            skipAnimation
            height={containerHeight}
            margin={margin}
            grid={{ vertical: true, horizontal: true }}
          />
        );

      case 'scatter':
        return (
          <ScatterChart
            series={[{
              data: chartDataArray.map(item => ({ x: item.x, y: item.y, id: item.x })),
              color: COLORS[0]
            }]}
            skipAnimation
            height={containerHeight}
            margin={margin}
            grid={{ vertical: true, horizontal: true }}
          />
        );

      case 'metric':
        return renderMetric(data);

      case 'gauge':
        return renderGauge(data);

      case 'table':
        return renderTable();

      default:
        return renderMUIChart();
    }
  };

  const renderMetric = (data) => {
    const { value, change, trend, title, target, comparison } = data;
    const isPositive = trend === 'up' || (change && change.includes('+'));
    const changeValue = change ? change.replace(/[+\-%]/g, '') : '0';
    const targetValue = target || 100;
    const currentValue = parseFloat(value?.toString().replace(/[,$]/g, '')) || 0;
    const progressPercentage = Math.min((currentValue / targetValue) * 100, 100);
    
    return (
      <div className="w-full h-full flex flex-col justify-between p-6">
        <div className="flex items-start justify-between mb-4">
          <div className="flex-1">
            <h3 className="text-sm font-medium text-gray-600 mb-1">{title || 'Metric'}</h3>
            <div className="text-2xl font-bold text-gray-900 mb-2">{value || 'N/A'}</div>
            {comparison && (
              <div className="text-sm text-gray-500">vs {comparison}</div>
            )}
          </div>
          {change && (
            <div className={`flex items-center space-x-1 px-2 py-1 rounded-full text-xs font-medium ${
              isPositive 
                ? 'bg-emerald-100 text-emerald-700' 
                : 'bg-red-100 text-red-700'
            }`}>
              <span className="text-xs">{isPositive ? '↗' : '↘'}</span>
              <span>{change}</span>
            </div>
          )}
        </div>
        
        {target && (
          <div className="space-y-2">
            <div className="flex justify-between text-xs text-gray-500">
              <span>Progress</span>
              <span>{progressPercentage.toFixed(1)}%</span>
            </div>
            <div className="w-full bg-gray-200 rounded-full h-2">
              <div 
                className={`h-2 rounded-full transition-all duration-1000 ease-out ${
                  progressPercentage >= 90 ? 'bg-emerald-500' : 
                  progressPercentage >= 70 ? 'bg-blue-500' : 
                  progressPercentage >= 50 ? 'bg-amber-500' : 'bg-red-500'
                }`}
                style={{ width: `${progressPercentage}%` }}
              ></div>
            </div>
            <div className="text-xs text-gray-400 text-right">
              Target: {target}
            </div>
          </div>
        )}
      </div>
    );
  };

  const renderGauge = (data) => {
    const { value, max, title } = data;
    const percentage = (value / max) * 100;
    
    return (
      <div className="w-full h-full flex flex-col justify-center items-center p-6">
        <h3 className="text-sm font-medium text-gray-600 mb-4">{title || 'Performance'}</h3>
        <Gauge
          value={value}
          valueMax={max}
          skipAnimation
          height={isDashboard ? 120 : 200}
          width={isDashboard ? 120 : 200}
          startAngle={-110}
          endAngle={110}
          innerRadius="70%"
          outerRadius="100%"
          text={({ value, valueMax }) => `${value} / ${valueMax}`}
        />
      </div>
    );
  };

  const renderTable = () => {
    let tableData = [];
    let columns = [];
    
    if (data && typeof data === 'object') {
      if (data.columns && data.rows && Array.isArray(data.columns) && Array.isArray(data.rows)) {
        columns = data.columns;
        tableData = data.rows;
      } else if (Array.isArray(data) && data.length > 0) {
        columns = Object.keys(data[0]);
        tableData = data;
      } else if (data.labels && data.values && Array.isArray(data.labels) && Array.isArray(data.values)) {
        columns = ['Category', 'Value'];
        tableData = data.labels.map((label, index) => [label, data.values[index]]);
      }
    }

    const columnLabels = {
      ...(typeof chartData?.x_axis === 'string' &&
      chartData.x_axis &&
      chartData.x_axis_label
        ? { [chartData.x_axis]: chartData.x_axis_label }
        : {}),
      ...(typeof chartData?.y_axis === 'string' &&
      chartData.y_axis &&
      chartData.y_axis_label
        ? { [chartData.y_axis]: chartData.y_axis_label }
        : {}),
      ...(typeof chartData?.column_labels === 'object' && chartData.column_labels !== null
        ? chartData.column_labels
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
          <div className="text-center">
            <div className="text-red-500 mb-2">No table data available</div>
          </div>
        </div>
      );
    }

    const MAX_DASHBOARD_TABLE_ROWS = 100;
    const isTableCapped = isDashboard && tableData.length > MAX_DASHBOARD_TABLE_ROWS;
    const maxRows = isDashboard ? Math.min(MAX_DASHBOARD_TABLE_ROWS, tableData.length) : tableData.length;
    const tableHeight = isDashboard ? "h-full overflow-y-auto" : "";
    
    return (
      <div className="w-full h-full">
        <div className={tableHeight}>
          <table className="min-w-full bg-white border border-gray-200 rounded-lg">
            <thead className="bg-gray-50 sticky top-0">
              <tr>
                {columns.map((column, index) => (
                  <th key={index} className={`${isDashboard ? 'px-2 py-1' : 'px-6 py-3'} text-left text-xs font-medium text-gray-500 uppercase tracking-wider border-b`}>
                    {headerLabel(column)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="bg-white divide-y divide-gray-200">
              {tableData.slice(0, maxRows).map((row, rowIndex) => (
                <tr key={rowIndex} className="hover:bg-gray-50">
                  {Array.isArray(row) ? 
                    row.map((cell, cellIndex) => (
                    <td key={cellIndex} className={`${isDashboard ? 'px-2 py-1' : 'px-6 py-4'} whitespace-nowrap text-sm text-gray-900 border-b`}>
                      {cell !== null && cell !== undefined ? String(cell) : ''}
                    </td>
                    ))
                    :
                    Object.values(row).map((cell, cellIndex) => (
                      <td key={cellIndex} className={`${isDashboard ? 'px-2 py-1' : 'px-6 py-4'} whitespace-nowrap text-sm text-gray-900 border-b`}>
                        {cell !== null && cell !== undefined ? String(cell) : ''}
                      </td>
                    ))
                  }
                </tr>
              ))}
            </tbody>
          </table>
          {isTableCapped && isDashboard && (
            <div className="text-center text-xs text-gray-500 py-1 bg-gray-50">
              Table exceeds 100 rows so limiting it to 100.
            </div>
          )}
        </div>
        {requestTime && !isDashboard && (
          <div className="text-center text-sm text-gray-500 mt-2">
            Time taken by request: {requestTime.toFixed(0)}ms
          </div>
        )}
      </div>
    );
  };

  // For dashboard mode, use appropriate container based on chart type
  if (isDashboard) {
    const isMetricOrGauge = currentChartType === 'metric' || currentChartType === 'gauge';
    
    if (isMetricOrGauge) {
      return (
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
        >
          {renderMUIChart()}
        </MetricContainer>
      );
    } else {
      return (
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
        >
          {renderMUIChart()}
        </ChartContainer>
      );
    }
  }

  // For chat mode, use appropriate container based on chart type
  const isMetricOrGauge = currentChartType === 'metric' || currentChartType === 'gauge';
  const normalizedType = String(currentChartType || '').toLowerCase().trim();

  const canCopyInChat = normalizedType === 'bar' || normalizedType === 'table';
  const canDownloadInChat =
    !!normalizedType &&
    !canCopyInChat &&
    !['metric', 'gauge'].includes(normalizedType);

  const copyTableAsExcel = async () => {
    try {
      const tableSource = chartData?.data;
      if (!tableSource) return;

      let header = [];
      let rows = [];

      const columnLabelsForExport = {
        ...(typeof chartData?.x_axis === 'string' &&
        chartData.x_axis &&
        chartData.x_axis_label
          ? { [chartData.x_axis]: chartData.x_axis_label }
          : {}),
        ...(typeof chartData?.y_axis === 'string' &&
        chartData.y_axis &&
        chartData.y_axis_label
          ? { [chartData.y_axis]: chartData.y_axis_label }
          : {}),
        ...(typeof chartData?.column_labels === 'object' && chartData.column_labels !== null
          ? chartData.column_labels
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
  
  if (isMetricOrGauge) {
    return (
      <MetricContainer
        isDashboard={false}
        title={chartData.title || (currentChartType === 'metric' ? 'Metric Widget' : 'Gauge Widget')}
        onSaveChart={onSaveChart}
        connectionId={connectionId}
        tableName={tableName}
        prompt={prompt}
        isSaving={isSaving}
        chartData={chartData}
        currentChartType={currentChartType}
        onChartTypeChange={onChartTypeChange}
        handleChartTypeChange={handleChartTypeChange}
      >
        <div className="w-full h-full" ref={chatChartRef}>
          {renderMUIChart()}
        </div>
      </MetricContainer>
    );
  } else {
    return (
      <ChartContainer
        isDashboard={false}
        title={chartData.title || (currentChartType === 'table' ? 'Data Table' : `${currentChartType} Chart`)}
      >
        {/* Chart Type Toggle - Only show in chat mode */}
        <div className="mb-4 flex justify-between items-start">
          <div>
            <p className="text-sm text-gray-600">
              {currentChartType === 'table' 
                ? 'Query results displayed as a table' 
                : (x_axis && y_axis ? `${yAxisDisplay} by ${xAxisDisplay}` : 'Generated from your query')
              }
            </p>
          </div>
          
          <div className="flex items-center space-x-2">
            {canCopyInChat && (
              <button
                type="button"
                onClick={handleCopyClick}
                className="p-2 rounded-md border border-gray-300 text-gray-600 hover:bg-gray-100 hover:text-gray-800 transition-colors text-xs"
                title={currentChartType === 'table' ? 'Copy as Excel' : 'Copy as Image'}
              >
                Copy
              </button>
            )}
            {canDownloadInChat && (
              <button
                type="button"
                onClick={downloadChartAsSvg}
                className="p-2 rounded-md border border-gray-300 text-gray-600 hover:bg-gray-100 hover:text-gray-800 transition-colors text-xs"
                title="Download as SVG"
              >
                Download
              </button>
            )}
            <ChartTypeDropdown
              currentType={currentChartType}
              onTypeChange={handleChartTypeChange}
              chartData={chartData}
              disabled={isSaving}
            />
            
            {/* Save Chart Button with Dropdown */}
            {onSaveChart && connectionId && tableName && prompt && (
              <div className="relative" ref={saveDropdownRef}>
                <button
                  onClick={() => setShowSaveDropdown(!showSaveDropdown)}
                  disabled={isSaving}
                  className="p-2 bg-blue-600 hover:bg-blue-700 disabled:bg-blue-400 text-white rounded-md transition-colors duration-200"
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
                    {!['metric', 'gauge'].includes(String(currentChartType || '').toLowerCase()) && (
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
        </div>
      
        <div className="w-full h-full" ref={chatChartRef}>
          {renderMUIChart()}
        </div>
      </ChartContainer>
    );
  }
};

export default MUIChartRenderer;
