import React from 'react';

const ResponsiveCard = ({ 
  children, 
  className = '',
  padding = 'p-3 sm:p-4 md:p-6',
  shadow = 'shadow-sm hover:shadow-md',
  border = 'border border-gray-200',
  rounded = 'rounded-lg',
  hover = 'hover:shadow-lg transition-shadow duration-200',
  ...props 
}) => {
  return (
    <div 
      className={`bg-white ${padding} ${shadow} ${border} ${rounded} ${hover} ${className}`}
      {...props}
    >
      {children}
    </div>
  );
};

export default ResponsiveCard; 