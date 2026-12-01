import React from 'react';
import { PieChart, BarChart3, TrendingUp, Table } from 'lucide-react';
import { chartCategoryLabel, resolveChartAxes } from '../utils/answerPresentation';

const ChartTypeToggle = ({ 
  currentType, 
  onTypeChange, 
  chartData, 
  disabled = false 
}) => {
  // Function to determine if a chart type is suitable for the current data
  const isChartTypeSuitable = (chartType, data) => {
    if (!data || !Array.isArray(data) || data.length === 0) {
      return false;
    }

    const chartDataArray = transformDataForChart(data);
    
    switch (chartType) {
      case 'pie':
        // Pie charts work best with categorical data and reasonable number of categories
        // Disable if too many categories (>10) or if data is time-series
        if (chartDataArray.length > 10) return false;
        
        // Check if data looks like time series (dates, timestamps)
        const firstItem = chartDataArray[0];
        if (firstItem && firstItem.name) {
          const name = String(firstItem.name).toLowerCase();
          if (name.includes('date') || name.includes('time') || name.includes('year') || 
              name.includes('month') || name.includes('day') || name.includes('hour')) {
            return false;
          }
        }
        return true;
        
      case 'bar':
        // Bar charts work with most data types
        return chartDataArray.length > 0;
        
      case 'line':
        // Line charts work best with time-series or sequential data
        const firstItemLine = chartDataArray[0];
        if (firstItemLine && firstItemLine.name) {
          const name = String(firstItemLine.name).toLowerCase();
          if (name.includes('date') || name.includes('time') || name.includes('year') || 
              name.includes('month') || name.includes('day') || name.includes('hour')) {
            return true;
          }
        }
        // Also allow if data has a natural order (like categories with numeric values)
        return chartDataArray.length > 1;
        
      case 'table':
        // Tables can display any type of data
        return data.length > 0;
        
      default:
        return true;
    }
  };

  // Transform data for chart analysis (similar to ChartRenderer)
  const transformDataForChart = (data) => {
    if (!Array.isArray(data) || data.length === 0) {
      return [];
    }

    const { xAxis, yAxis } = resolveChartAxes(data, chartData?.x_axis, chartData?.y_axis);
    if (xAxis && yAxis) {
      return data.map(item => ({
        name: chartCategoryLabel(item[xAxis]),
        value: typeof item[yAxis] === 'number' ? item[yAxis] : parseFloat(item[yAxis]) || 0,
        ...item
      }));
    }

    // Fallback to old structure
    if (Array.isArray(data)) {
      return data.map(item => ({
        name: chartCategoryLabel(item.label ?? item.name),
        value: typeof item.value === 'number' ? item.value : parseFloat(item.value) || 0
      }));
    }
    
    // If data is an object, convert to array format
    if (typeof data === 'object') {
      return Object.entries(data).map(([name, value]) => ({
        name,
        value: typeof value === 'number' ? value : parseFloat(value) || 0
      }));
    }
    
    return [];
  };

  const chartTypes = [
    {
      type: 'pie',
      label: 'Pie',
      icon: PieChart,
      description: 'Shows proportions of a whole'
    },
    {
      type: 'bar',
      label: 'Bar',
      icon: BarChart3,
      description: 'Compares categories or values'
    },
    {
      type: 'line',
      label: 'Line',
      icon: TrendingUp,
      description: 'Shows trends over time'
    },
    {
      type: 'table',
      label: 'Table',
      icon: Table,
      description: 'Simple data table display'
    }
  ];

  const handleTypeChange = (newType) => {
    if (!disabled && isChartTypeSuitable(newType, chartData?.data)) {
      onTypeChange(newType);
    }
  };

  return (
    <div className="flex items-center space-x-1">
      {chartTypes.map((chartType) => {
        const Icon = chartType.icon;
        const isSuitable = isChartTypeSuitable(chartType.type, chartData?.data);
        const isActive = currentType === chartType.type;
        const isDisabled = disabled || !isSuitable;

        return (
          <button
            key={chartType.type}
            onClick={() => handleTypeChange(chartType.type)}
            disabled={isDisabled}
            className={`
              p-2 rounded-md border transition-all duration-200 relative
              ${isActive 
                ? 'bg-blue-500 text-white border-blue-500 shadow-sm' 
                : isDisabled
                  ? 'bg-gray-100 text-gray-400 border-gray-200 cursor-not-allowed'
                  : 'bg-white text-gray-600 border-gray-300 hover:bg-gray-50 hover:border-gray-400 hover:text-gray-800'
              }
              ${!isDisabled && !isActive ? 'hover:shadow-sm' : ''}
            `}
            title={isDisabled ? `Not suitable for this data: ${chartType.description}` : `${chartType.label} Chart - ${chartType.description}`}
          >
            <Icon className={`w-4 h-4 ${isDisabled ? 'opacity-50' : ''}`} />
            {isDisabled && (
              <div className="absolute -top-1 -right-1 w-2 h-2 bg-gray-400 rounded-full opacity-60"></div>
            )}
          </button>
        );
      })}
    </div>
  );
};

export default ChartTypeToggle; 