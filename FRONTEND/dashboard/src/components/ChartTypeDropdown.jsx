import React, { useState, useRef, useEffect } from 'react';
import { 
  PieChart, 
  BarChart3, 
  TrendingUp, 
  ChevronDown,
  BarChart,
  Layers,
  Activity,
  Table,
  Circle,
  AreaChart,
  ScatterChart,
  TrendingDown,
  Grid3X3,
  Square,
  Funnel,
  MapPin,
  Globe
} from 'lucide-react';
import { chartCategoryLabel, resolveChartAxes } from '../utils/answerPresentation';

const ChartTypeDropdown = ({ 
  currentType, 
  onTypeChange, 
  chartData, 
  disabled = false 
}) => {
  const [isOpen, setIsOpen] = useState(false);
  const [dropdownPosition, setDropdownPosition] = useState('below');
  const dropdownRef = useRef(null);
  const buttonRef = useRef(null);

  // Close dropdown when clicking outside
  useEffect(() => {
    const handleClickOutside = (event) => {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target)) {
        setIsOpen(false);
      }
    };

    document.addEventListener('mousedown', handleClickOutside);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, []);

  // Calculate dropdown position when opening
  const handleToggleDropdown = () => {
    if (!isOpen && buttonRef.current) {
      const buttonRect = buttonRef.current.getBoundingClientRect();
      const viewportHeight = window.innerHeight;
      const spaceBelow = viewportHeight - buttonRect.bottom;
      const spaceAbove = buttonRect.top;
      
      // If there's more space above than below, show dropdown above
      if (spaceAbove > spaceBelow && spaceAbove > 320) { // 320px = max-h-80
        setDropdownPosition('above');
      } else {
        setDropdownPosition('below');
      }
    }
    setIsOpen(!isOpen);
  };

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
      icon: BarChart,
      description: 'Horizontal bars for comparing values'
    },
    {
      type: 'line',
      label: 'Line',
      icon: TrendingUp,
      description: 'Shows trends over time'
    },
    {
      type: 'column',
      label: 'Column',
      icon: BarChart3,
      description: 'Vertical bars for comparing values'
    },
    // {
    //   type: 'stacked_column',
    //   label: 'Stacked Column',
    //   icon: Layers,
    //   description: 'Vertical bars with stacked segments'
    // },
    {
      type: 'table',
      label: 'Table',
      icon: Table,
      description: 'Simple data table display'
    },
    // {
    //   type: 'pivot_table',
    //   label: 'Pivot Table',
    //   icon: Table,
    //   description: 'Interactive data table with pivoting'
    // },
    {
      type: 'donut',
      label: 'Donut',
      icon: Circle,
      description: 'Pie chart with center cutout'
    },
    // {
    //   type: 'stacked_bar',
    //   label: 'Stacked Bar',
    //   icon: Layers,
    //   description: 'Horizontal bars with stacked segments'
    // },
    // {
    //   type: 'line_column',
    //   label: 'Line Column',
    //   icon: TrendingUp,
    //   description: 'Combines line and column charts'
    // },
    {
      type: 'area',
      label: 'Area',
      icon: AreaChart,
      description: 'Filled area under the line'
    },
    // {
    //   type: 'stacked_area',
    //   label: 'Stacked Area',
    //   icon: Layers,
    //   description: 'Multiple filled areas stacked'
    // },  
    // {
    //   type: 'line_stacked_column',
    //   label: 'Line Stacked Column',
    //   icon: TrendingUp,
    //   description: 'Line chart with stacked columns'
    // },
    {
      type: 'scatter',
      label: 'Scatter',
      icon: ScatterChart,
      description: 'Shows correlation between variables'
    },
    // {
    //   type: 'bubble',
    //   label: 'Bubble',
    //   icon: Circle,
    //   description: 'Scatter plot with size dimension'
    // },
    // {
    //   type: 'waterfall',
    //   label: 'Waterfall',
    //   icon: TrendingDown,
    //   description: 'Shows cumulative effect of values'
    // },
    // {
    //   type: 'heatmap',
    //   label: 'Heatmap',
    //   icon: Grid3X3,
    //   description: 'Color-coded grid showing data density'
    // },
    // {
    //   type: 'treemap',
    //   label: 'Treemap',
    //   icon: Square,
    //   description: 'Hierarchical data as nested rectangles'
    // },
    // {
    //   type: 'funnel',
    //   label: 'Funnel',
    //   icon: Funnel,
    //   description: 'Shows process flow and conversion'
    // },
    // {
    //   type: 'geo_bubble',
    //   label: 'Geo Bubble',
    //   icon: MapPin,
    //   description: 'Geographic bubble chart'
    // },
    // {
    //   type: 'geo_heatmap',
    //   label: 'Geo Heatmap',
    //   icon: Globe,
    //   description: 'Geographic heatmap'
    // },
    // {
    //   type: 'geo_area',
    //   label: 'Geo Area',
    //   icon: Globe,
    //   description: 'Geographic area chart'
    // }
  ];

  const handleTypeChange = (newType) => {
    if (!disabled && isChartTypeSuitable(newType, chartData?.data)) {
      onTypeChange(newType);
      setIsOpen(false);
    }
  };

  const currentChartType = chartTypes.find(ct => ct.type === currentType) || chartTypes[1]; // Default to bar
  const CurrentIcon = currentChartType.icon;

  return (
    <div className="relative" ref={dropdownRef}>
      <button
        onClick={handleToggleDropdown}
        disabled={disabled}
        className={`
          flex items-center space-x-1.5 px-2.5 py-1.5 rounded-lg border transition-all duration-200 text-xs font-medium
          ${disabled
            ? 'bg-gray-100 text-gray-400 border-gray-200 cursor-not-allowed'
            : 'bg-white text-gray-600 border-gray-300 hover:bg-gray-50 hover:border-gray-400 hover:text-gray-800 shadow-sm hover:shadow-md'
          }
        `}
        title="Change chart type"
        ref={buttonRef}
      >
        <CurrentIcon className="w-3.5 h-3.5" />
        <ChevronDown className={`w-3.5 h-3.5 transition-transform duration-200 ${isOpen ? 'rotate-180' : ''}`} />
      </button>
      
      {isOpen && (
        <div className={`absolute ${dropdownPosition === 'above' ? 'bottom-full right-0 mb-1' : 'top-full right-0 mt-1'} bg-white pb-18 border border-gray-200 rounded-xl shadow-xl z-20 min-w-40 max-h-80 overflow-y-auto scrollbar-thin scrollbar-thumb-gray-300 scrollbar-track-gray-100 backdrop-blur-sm animate-in fade-in-0 zoom-in-95 duration-200`}>
          {/* Scroll indicator at top if positioned above */}
          {dropdownPosition === 'above' && (
            <div className="sticky top-0 bg-gradient-to-b from-white to-transparent h-2 pointer-events-none"></div>
          )}
          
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
                  w-full flex items-center space-x-3 px-4 py-3 text-left text-sm transition-all duration-200 rounded-lg mx-1 my-0.5
                  ${isActive 
                    ? 'bg-gradient-to-r from-blue-50 to-blue-100 text-blue-700 border-l-4 border-blue-500 shadow-sm' 
                    : isDisabled
                      ? 'text-gray-400 cursor-not-allowed opacity-60'
                      : 'text-gray-700 hover:bg-gradient-to-r hover:from-gray-50 hover:to-gray-100 hover:shadow-sm'
                  }
                `}
                title={isDisabled ? `Not suitable for this data: ${chartType.description}` : chartType.description}
              >
                <Icon className={`w-4 h-4 ${isDisabled ? 'opacity-50' : ''}`} />
                <span className="font-medium">{chartType.label}</span>
                {isActive && (
                  <div className="ml-auto w-2 h-2 bg-blue-500 rounded-full shadow-sm"></div>
                )}
              </button>
            );
          })}
          
          {/* Scroll indicator at bottom if positioned below */}
          {dropdownPosition === 'below' && (
            <div className="sticky bottom-0 bg-gradient-to-t from-white to-transparent h-2 pointer-events-none"></div>
          )}
        </div>
      )}
    </div>
  );
};

export default ChartTypeDropdown; 