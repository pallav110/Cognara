import React from 'react';

const ResponsiveGrid = ({ 
  children, 
  className = '',
  columns = {
    xs: 1,    // 320px+
    sm: 2,    // 576px+
    md: 3,    // 768px+
    lg: 4,    // 992px+
    xl: 5,    // 1200px+
    '2xl': 6  // 1400px+
  },
  gap = 'gap-2 sm:gap-3 md:gap-4 lg:gap-6',
  ...props 
}) => {
  const getGridColumns = () => {
    const gridCols = {
      'grid-cols-1': 'grid-cols-1',
      'sm:grid-cols-2': 'sm:grid-cols-2',
      'md:grid-cols-3': 'md:grid-cols-3',
      'lg:grid-cols-4': 'lg:grid-cols-4',
      'xl:grid-cols-5': 'xl:grid-cols-5',
      '2xl:grid-cols-6': '2xl:grid-cols-6'
    };

    return Object.entries(columns)
      .map(([breakpoint, cols]) => {
        if (breakpoint === 'xs') {
          return `grid-cols-${cols}`;
        }
        return `${breakpoint}:grid-cols-${cols}`;
      })
      .join(' ');
  };

  return (
    <div 
      className={`grid ${getGridColumns()} ${gap} ${className}`}
      {...props}
    >
      {children}
    </div>
  );
};

export default ResponsiveGrid; 