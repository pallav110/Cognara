import React from 'react';
import { ChevronDown, ChevronRight, ChevronUp, ChevronLeft } from 'lucide-react';

const NavItem = ({ 
  icon: Icon, 
  label, 
  isActive, 
  onClick, 
  collapsed = false, 
  hasSubmenu = false, 
  isSubmenuOpen = false 
}) => (
  <button 
    onClick={onClick}
    className={`group w-full flex items-center p-2 sm:p-3 rounded-lg transform-gpu transition-all duration-200 ease-out hover:scale-[1.015] hover:-translate-y-[1px] active:scale-[0.99] ${
      collapsed ? 'justify-center' : 'space-x-2 sm:space-x-3'
    } ${
      isActive ? 'bg-blue-50 text-blue-700' : 'text-gray-700 hover:bg-gray-100'
    }`}
    title={collapsed ? label : undefined}
  >
    <Icon size={18} className="sm:w-5 sm:h-5 transition-transform duration-200 ease-out group-hover:scale-105" />
    {!collapsed && (
      <>
        <span className="font-medium text-xs sm:text-sm flex-1">{label}</span>
        {hasSubmenu && (
          isSubmenuOpen ? 
            <ChevronLeft size={16} className="text-gray-500" /> : 
            <ChevronRight size={16} className="text-gray-500" />
        )}
      </>
    )}
  </button>
);

export default NavItem; 