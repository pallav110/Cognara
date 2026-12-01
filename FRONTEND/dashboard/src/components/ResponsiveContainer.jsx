import React from 'react';

const ResponsiveContainer = ({ 
  children, 
  className = '', 
  maxWidth = 'max-w-7xl',
  padding = 'p-2 sm:p-3 md:p-4 lg:p-6',
  margin = 'mx-auto',
  ...props 
}) => {
  return (
    <div 
      className={`w-full ${maxWidth} ${padding} ${margin} ${className}`}
      {...props}
    >
      {children}
    </div>
  );
};

export default ResponsiveContainer; 