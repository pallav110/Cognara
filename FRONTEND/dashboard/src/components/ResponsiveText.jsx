import React from 'react';

const ResponsiveText = ({ 
  children, 
  className = '',
  variant = 'body', // h1, h2, h3, h4, h5, h6, body, caption, small
  weight = 'normal', // light, normal, medium, semibold, bold
  color = 'text-gray-900',
  align = 'left', // left, center, right, justify
  truncate = false,
  ...props 
}) => {
  const getVariantClasses = () => {
    const variants = {
      h1: 'text-2xl sm:text-3xl md:text-4xl lg:text-5xl',
      h2: 'text-xl sm:text-2xl md:text-3xl lg:text-4xl',
      h3: 'text-lg sm:text-xl md:text-2xl lg:text-3xl',
      h4: 'text-base sm:text-lg md:text-xl lg:text-2xl',
      h5: 'text-sm sm:text-base md:text-lg lg:text-xl',
      h6: 'text-xs sm:text-sm md:text-base lg:text-lg',
      body: 'text-xs sm:text-sm md:text-base lg:text-lg',
      caption: 'text-xs sm:text-sm',
      small: 'text-xs'
    };
    return variants[variant] || variants.body;
  };

  const getWeightClasses = () => {
    const weights = {
      light: 'font-light',
      normal: 'font-normal',
      medium: 'font-medium',
      semibold: 'font-semibold',
      bold: 'font-bold'
    };
    return weights[weight] || weights.normal;
  };

  const getAlignClasses = () => {
    const aligns = {
      left: 'text-left',
      center: 'text-center',
      right: 'text-right',
      justify: 'text-justify'
    };
    return aligns[align] || aligns.left;
  };

  const getTruncateClass = () => {
    return truncate ? 'truncate' : '';
  };

  return (
    <div
      className={`
        ${getVariantClasses()}
        ${getWeightClasses()}
        ${color}
        ${getAlignClasses()}
        ${getTruncateClass()}
        ${className}
      `}
      {...props}
    >
      {children}
    </div>
  );
};

export default ResponsiveText; 