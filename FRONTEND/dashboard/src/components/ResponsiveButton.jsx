import React from 'react';

const ResponsiveButton = ({ 
  children, 
  className = '',
  variant = 'primary', // primary, secondary, outline, ghost
  size = 'md', // xs, sm, md, lg, xl
  fullWidth = false,
  disabled = false,
  loading = false,
  icon = null,
  iconPosition = 'left', // left, right
  onClick,
  type = 'button',
  ...props 
}) => {
  const getVariantClasses = () => {
    const variants = {
      primary: 'bg-blue-600 hover:bg-blue-700 text-white disabled:bg-gray-300 disabled:text-gray-500',
      secondary: 'bg-gray-600 hover:bg-gray-700 text-white disabled:bg-gray-300 disabled:text-gray-500',
      outline: 'border border-gray-300 hover:bg-gray-50 text-gray-700 disabled:border-gray-200 disabled:text-gray-400',
      ghost: 'hover:bg-gray-100 text-gray-700 disabled:text-gray-400'
    };
    return variants[variant] || variants.primary;
  };

  const getSizeClasses = () => {
    const sizes = {
      xs: 'px-2 py-1 text-xs',
      sm: 'px-3 py-1.5 text-sm',
      md: 'px-4 py-2 text-sm sm:text-base',
      lg: 'px-6 py-3 text-base',
      xl: 'px-8 py-4 text-lg'
    };
    return sizes[size] || sizes.md;
  };

  const getWidthClass = () => {
    return fullWidth ? 'w-full' : '';
  };

  const getIconClasses = () => {
    if (!icon) return '';
    const iconSizes = {
      xs: 'w-3 h-3',
      sm: 'w-4 h-4',
      md: 'w-4 h-4 sm:w-5 sm:h-5',
      lg: 'w-5 h-5',
      xl: 'w-6 h-6'
    };
    return iconSizes[size] || iconSizes.md;
  };

  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled || loading}
      className={`
        inline-flex items-center justify-center font-medium rounded-lg
        transition-colors duration-200 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2
        disabled:cursor-not-allowed
        ${getVariantClasses()}
        ${getSizeClasses()}
        ${getWidthClass()}
        ${className}
      `}
      {...props}
    >
      {loading && (
        <svg className={`animate-spin -ml-1 mr-2 ${getIconClasses()}`} fill="none" viewBox="0 0 24 24">
          <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
          <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
        </svg>
      )}
      
      {!loading && icon && iconPosition === 'left' && (
        <span className={`mr-2 ${getIconClasses()}`}>
          {icon}
        </span>
      )}
      
      <span>{children}</span>
      
      {!loading && icon && iconPosition === 'right' && (
        <span className={`ml-2 ${getIconClasses()}`}>
          {icon}
        </span>
      )}
    </button>
  );
};

export default ResponsiveButton; 