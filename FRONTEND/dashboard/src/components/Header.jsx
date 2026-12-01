import React, { useState, useEffect, useRef } from 'react';
import { Database, LogOut, User, Menu, ChevronDown, ChevronUp, Bell, AlertCircle, CheckCircle2 } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { useLanguage } from '../utils/i18n.jsx';
import { useAlert } from '../contexts/AlertContext';
import { useGetAlertsQuery } from '../store/api/connectionsApi';
import LanguageSelector from './LanguageSelector';
import { formatDateTimeForUser } from '../utils/timeFormatter';
import { resolveUserAvatar } from '../utils/userAvatar';

const Header = ({ user, onLogout, onMobileMenuToggle }) => {
  const { t } = useLanguage();
  const navigate = useNavigate();
  const { getTriggeredCount, alertStates } = useAlert();
  const { data: alertsData } = useGetAlertsQuery();
  const [isUserMenuOpen, setIsUserMenuOpen] = useState(false);
  const [isAlertsMenuOpen, setIsAlertsMenuOpen] = useState(false);
  const dropdownRef = useRef(null);
  const alertsDropdownRef = useRef(null);

  // Close dropdowns when clicking outside
  useEffect(() => {
    const handleClickOutside = (event) => {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target)) {
        setIsUserMenuOpen(false);
      }
      if (alertsDropdownRef.current && !alertsDropdownRef.current.contains(event.target)) {
        setIsAlertsMenuOpen(false);
      }
    };

    document.addEventListener('mousedown', handleClickOutside);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, []);

  const triggeredCount = getTriggeredCount();
  const alerts = alertsData || [];
  
  // Get triggered and recently resolved alerts
  const triggeredAlerts = alerts.filter(alert => {
    const state = alertStates[alert.id];
    return state && state.status === 'TRIGGERED';
  });

  const resolvedAlerts = alerts.filter(alert => {
    const state = alertStates[alert.id];
    return state && state.status === 'OK' && state.lastNotifiedAt;
  }).slice(0, 5); // Show last 5 resolved

  const getUserDisplayName = () => {
    if (user?.name) {
      return user.name;
    }
    if (user?.username) {
      return user.username;
    }
    if (user?.firstName && user?.lastName) {
      return `${user.firstName} ${user.lastName}`;
    }
    return user?.email || 'User';
  };

  const getUserEmail = () => {
    return user?.email || user?.username || '';
  };

  const getUserAvatar = () => {
    const identifier = user?.email || user?.username || '';
    if (identifier === 'tres@spxbiai.com') {
      return '/tres_av.png';
    }
    return resolveUserAvatar(user, '/proactive.png');
  };

  return (
    <div className="bg-white/50  border-b border-[#e5e7eb] responsive-header">
      <div className="flex items-center justify-between h-18 ml-5">
        {/* Left side - Mobile menu toggle and title */}
        <div className="flex items-center space-x-2 sm:space-x-4">
          {/* Mobile menu toggle */}
          <button
            onClick={onMobileMenuToggle}
            className="md:hidden p-2 rounded-md text-gray-600 hover:text-gray-800 hover:bg-gray-100 transition-colors duration-200"
            title="Toggle menu"
          >
            <Menu size={20} />
          </button>  
        </div>

        {/* Right side - Alerts Bell, Language Selector, User Info, and Logout */}
        {user && (
          <div className="flex items-center space-x-1 sm:space-x-2 md:space-x-3">
            {/* Alerts Bell */}
            <div className="relative" ref={alertsDropdownRef}>
              <button
                onClick={() => {
                  setIsAlertsMenuOpen(!isAlertsMenuOpen);
                  setIsUserMenuOpen(false);
                }}
                className="relative p-2 rounded-md text-gray-600 hover:text-gray-800 hover:bg-gray-100 transition-colors"
                title="Alerts"
              >
                <Bell className="w-5 h-5" />
                {triggeredCount > 0 && (
                  <span className="absolute top-0 right-0 flex h-4 w-4 items-center justify-center rounded-full bg-red-600 text-xs font-medium text-white">
                    {triggeredCount > 9 ? '9+' : triggeredCount}
                  </span>
                )}
              </button>

              {/* Alerts Dropdown */}
              {isAlertsMenuOpen && (
                <div className="absolute right-0 mt-2 w-80 bg-white rounded-md shadow-lg border border-gray-200 z-50 max-h-96 overflow-y-auto">
                  <div className="p-4 border-b border-gray-200">
                    <div className="flex items-center justify-between">
                      <h3 className="text-sm font-semibold text-gray-900">Alerts</h3>
                      <button
                        onClick={() => {
                          navigate('/alerts');
                          setIsAlertsMenuOpen(false);
                        }}
                        className="text-xs text-blue-600 hover:text-blue-700"
                      >
                        View All
                      </button>
                    </div>
                  </div>

                  {/* Active Alerts */}
                  {triggeredAlerts.length > 0 && (
                    <div className="p-4 border-b border-gray-200">
                      <h4 className="text-xs font-medium text-gray-500 uppercase mb-2">
                        Active ({triggeredAlerts.length})
                      </h4>
                      <div className="space-y-2">
                        {triggeredAlerts.slice(0, 5).map((alert) => {
                          const state = alertStates[alert.id];
                          return (
                            <div
                              key={alert.id}
                              className="flex items-start gap-2 p-2 rounded-md hover:bg-gray-50 cursor-pointer"
                              onClick={() => {
                                navigate('/alerts');
                                setIsAlertsMenuOpen(false);
                              }}
                            >
                              <AlertCircle className="w-4 h-4 text-red-600 mt-0.5 flex-shrink-0" />
                              <div className="flex-1 min-w-0">
                                <p className="text-sm font-medium text-gray-900 truncate">
                                  {alert.name || 'Unnamed Alert'}
                                </p>
                                <p className="text-xs text-gray-500 truncate">
                                  {alert.widget_name || `Widget ${alert.widget_id}`}
                                </p>
                                {state?.value !== null && (
                                  <p className="text-xs text-gray-400 mt-0.5">
                                    Value: {state.value} (threshold: {alert.threshold})
                                  </p>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {/* Recently Resolved */}
                  {resolvedAlerts.length > 0 && (
                    <div className="p-4">
                      <h4 className="text-xs font-medium text-gray-500 uppercase mb-2">
                        Recently Resolved
                      </h4>
                      <div className="space-y-2">
                        {resolvedAlerts.map((alert) => {
                          const state = alertStates[alert.id];
                          return (
                            <div
                              key={alert.id}
                              className="flex items-start gap-2 p-2 rounded-md hover:bg-gray-50 cursor-pointer"
                              onClick={() => {
                                navigate('/alerts');
                                setIsAlertsMenuOpen(false);
                              }}
                            >
                              <CheckCircle2 className="w-4 h-4 text-green-600 mt-0.5 flex-shrink-0" />
                              <div className="flex-1 min-w-0">
                                <p className="text-sm font-medium text-gray-900 truncate">
                                  {alert.name || 'Unnamed Alert'}
                                </p>
                                <p className="text-xs text-gray-500 truncate">
                                  {alert.widget_name || `Widget ${alert.widget_id}`}
                                </p>
                                {state?.lastNotifiedAt && (
                                  <p className="text-xs text-gray-400 mt-0.5">
                                    Resolved {formatDateTimeForUser(state.lastNotifiedAt)}
                                  </p>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {/* Empty State */}
                  {triggeredAlerts.length === 0 && resolvedAlerts.length === 0 && (
                    <div className="p-8 text-center">
                      <Bell className="w-8 h-8 text-gray-400 mx-auto mb-2" />
                      <p className="text-sm text-gray-500">No active alerts</p>
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Language Selector - hidden on very small screens */}
            <div className="hidden sm:block">
              <LanguageSelector />
            </div>
            
            {/* User Info - clickable dropdown */}
            <div className="relative" ref={dropdownRef}>
              <div 
                className="flex items-center space-x-2 sm:space-x-3 cursor-pointer hover:bg-gray-50 rounded-md p-1 transition-colors"
                onClick={() => setIsUserMenuOpen(!isUserMenuOpen)}
              >
                {/* User Avatar */}
                <div className="flex-shrink-0">
                  <img
                    src={getUserAvatar()}
                    alt="User Avatar"
                    className="w-8 h-8 rounded-full object-cover border-2 border-gray-200"
                    onError={(e) => {
                      const identifier = user?.email || user?.username || '';
                      e.target.src = identifier === 'tres@spxbiai.com' ? '/tres_av.png' : '/proactive.png';
                    }}
                  />
                </div>
                
                {/* User Name */}
                <div className="hidden sm:block text-left">
                  <div className="text-sm font-medium text-gray-900">
                    {getUserDisplayName()}
                  </div>
                </div>
                
                {/* Mobile: Just show name */}
                <div className="sm:hidden text-sm font-medium text-gray-900">
                  {getUserDisplayName().split(' ')[0]}
                </div>

                {/* Chevron Icon */}
                <div className="flex-shrink-0">
                  {isUserMenuOpen ? (
                    <ChevronUp className="w-4 h-4 text-gray-500" />
                  ) : (
                    <ChevronDown className="w-4 h-4 text-gray-500" />
                  )}
                </div>
              </div>

              {/* Dropdown Menu */}
              {isUserMenuOpen && (
                <div className="absolute right-0 mt-2 w-64 bg-white rounded-md shadow-lg border border-gray-200 z-50 animate-in slide-in-from-top-2 duration-200">
                  <div className="py-2">
                    {/* User Email */}
                    <div className="px-4 py-2 border-b border-gray-100">
                      <p className="text-sm text-gray-600">{getUserEmail()}</p>
                    </div>
                    
                    {/* Logout Button */}
                    <button
                      onClick={onLogout}
                      className="w-full flex items-center space-x-2 px-4 py-2 text-sm text-red-600 hover:bg-red-50 transition-colors"
                    >
                      <LogOut className="w-4 h-4" />
                      <span>{t('logout')}</span>
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
};

export default Header; 