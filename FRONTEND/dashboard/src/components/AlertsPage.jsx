import React, { useState } from 'react';
import {
  Bell,
  Trash2,
  Eye,
  Power,
  PowerOff,
  Clock,
  Search,
  X,
  Mail,
  MailX
} from 'lucide-react';
import alertEmptyImage from '../assets/alert/Frame 432.svg';
import { 
  useGetAlertsQuery, 
  useDeleteAlertMutation, 
  useUpdateAlertMutation,
  useGetAlertHistoryQuery 
} from '../store/api/connectionsApi';
import { useAlert } from '../contexts/AlertContext';
import AlertHistoryDrawer from './AlertHistoryDrawer';
import { formatDateTimeForUser } from '../utils/timeFormatter';
import { useLanguage } from '../utils/i18n.jsx';



const AlertsPage = () => {
  const { t } = useLanguage();
  const { alertStates, getAlertState } = useAlert();
  const [selectedAlertId, setSelectedAlertId] = useState(null);
  const [showHistory, setShowHistory] = useState(false);
  const [filter, setFilter] = useState('all'); // 'all', 'has_alerts', 'triggered'
  const [searchQuery, setSearchQuery] = useState('');

  const { data: alertsData, isLoading, refetch } = useGetAlertsQuery();
  const [deleteAlert, { isLoading: isDeleting }] = useDeleteAlertMutation();
  const [updateAlert, { isLoading: isUpdating }] = useUpdateAlertMutation();
  const [showAlertDetail, setShowAlertDetail] = useState(false);
  const [selectedAlert, setSelectedAlert] = useState(null);

  const alerts = alertsData || [];

  // Filter alerts
  const filteredAlerts = alerts.filter(alert => {
    // Search filter
    if (searchQuery) {
      const query = searchQuery.toLowerCase();
      const matchesName = alert.name?.toLowerCase().includes(query);
      const matchesWidget = alert.widget_name?.toLowerCase().includes(query);
      const matchesChart = alert.chart_name?.toLowerCase().includes(query);
      if (!matchesName && !matchesWidget && !matchesChart) return false;
    }

    // Status filter
    if (filter === 'triggered') {
      const state = getAlertState(alert.id);
      if (state.status !== 'TRIGGERED') return false;
    } else if (filter === 'has_alerts') {
      // Show all alerts (they all have alerts by definition)
      return true;
    }
    // 'all' shows everything
    return true;
  });

  // component for showing detail of an alert
  

  const handleDelete = async (alertId) => {
    if (window.confirm('Are you sure you want to delete this alert?')) {
      try {
        await deleteAlert(alertId).unwrap();
        refetch();
      } catch (error) {
        console.error('Error deleting alert:', error);
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('alertNotification', {
            detail: {
              type: 'GENERIC_ERROR',
              data: {
                message: 'Failed to delete alert. Please try again.',
                timestamp: new Date().toISOString(),
              },
            },
          }));
        }
      }
    }
  };

  const handleToggleEnabled = async (alert) => {
    try {
      await updateAlert({
        id: alert.id,
        enabled: !alert.enabled,
      }).unwrap();
      refetch();
    } catch (error) {
      console.error('Error updating alert:', error);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: 'Failed to update alert. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    }
  };

  
  const handleViewHistory = (alertId) => {
    setSelectedAlertId(alertId);
    setShowHistory(true);
  };
  const shortFormatCondition = (alert) => {
    const operatorMap = {
      '==': '=',
      '!=': '!=',
      '>': '>',
      '<': '<',
      '>=': '>=',
      '<=': '<=',
    }
    return `${operatorMap[alert.operator]} ${alert.threshold}`;
  };

  const formatCondition = (alert) => {
    if(alert.operator == '=='){
      return `Value is equal to ${alert.threshold}`;
    }
    else if(alert.operator == '!='){
      return `Value not equal to ${alert.threshold}`;
    }
    else if(alert.operator == '>'){
      return `Value greater than ${alert.threshold}`;
    }
    else if(alert.operator == '<'){
      return `Value less than ${alert.threshold}`;
    }
    else if(alert.operator == '>='){
      return `Value greater than or equal to ${alert.threshold}`;
    }
    else if(alert.operator == '<='){
      return `Value less than or equal to ${alert.threshold}`;
    }
    else {
      return `${alert.operator} ${alert.threshold}`;
    }
  };

  // component for showing detail of an alert
  const AlertDetail = ({ alert, onClose }) => {
    return (
      <>
        <div className="w-xl max-w-xl bg-[#11131A] rounded-2xl shadow-2xl border border-white/10 overflow-hidden">
          {/* Header */}
          <div className="flex items-start justify-between px-6 py-4 border-b border-white/10">
            <div>
              <p className="text-xs font-semibold tracking-wide text-blue-300 uppercase">
                Alert details
              </p>
              <h2 className="mt-1 text-lg font-semibold text-white">
                {alert.name}
              </h2>
              {alert.description && (
                <p className="mt-1 text-sm text-gray-400">
                  {alert.description}
                </p>
              )}
            </div>

            <button
              onClick={onClose}
              className="p-1 text-gray-400 hover:text-white transition-colors"
            >
              <X className="w-5 h-5" />
            </button>
          </div>

          {/* Body */}
          <div className="px-6 py-4 space-y-3 bg-[#1B1C21]">
            <div className="flex justify-between items-center">
              <span className="text-sm text-gray-400">Condition</span>
              <span className="text-sm font-mono text-white">
                {formatCondition(alert)}
              </span>
            </div>

            <div className="flex justify-between items-center">
              <span className="text-sm text-gray-400">Status</span>
              <div className="ml-2">
                {getStatusBadge(alert)}
              </div>
            </div>

            <div className="flex justify-between items-center">
              <span className="text-sm text-gray-400">Cooldown</span>
              <span className="text-sm text-white">
                {getCooldownTime(alert) || '—'}
              </span>
            </div>

            <div className="flex justify-between items-start">
              <span className="text-sm text-gray-400">Email notifications</span>
              {alert.send_email ? (
                <div className="flex flex-col items-end gap-1.5">
                  <span className="flex items-center gap-1 text-sm text-emerald-400">
                    <Mail className="w-3.5 h-3.5" /> Enabled
                  </span>
                  {alert.recipient_emails && alert.recipient_emails.length > 0 ? (
                    <div className="flex flex-col items-end gap-1">
                      {alert.recipient_emails.map((email) => (
                        <span
                          key={email}
                          className="px-2 py-0.5 bg-[#8E51FF]/15 text-[#C4A7FF] text-xs rounded-full border border-[#8E51FF]/20"
                        >
                          {email}
                        </span>
                      ))}
                    </div>
                  ) : (
                    <span className="text-xs text-gray-500">Owner's email</span>
                  )}
                </div>
              ) : (
                <span className="flex items-center gap-1 text-sm text-gray-500">
                  <MailX className="w-3.5 h-3.5" /> Disabled
                </span>
              )}
            </div>
          </div>

          {/* Footer */}
          <div className="px-6 py-3 bg-[#11131A] border-t border-white/10 flex justify-end">
            <button
              onClick={onClose}
              className="px-4 py-2 text-sm font-medium text-white bg-white/10 border border-white/10 rounded-lg hover:bg-white/20 transition"
            >
              Close
            </button>
          </div>
        </div>
      </>
    );
  };

  const formatCooldown = (seconds) => {
    if (seconds < 60) return `${seconds}s`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
    return `${Math.floor(seconds / 3600)}h`;
  };

  const getStatusBadge = (alert) => {
    const state = getAlertState(alert.id);
    const status = state.status || 'OK';
    
    if (status === 'TRIGGERED') {
      return (
        <span className="inline-flex items-center gap-1 px-2 py-1 rounded-full text-xs font-medium bg-red-500/25 text-red-200 border border-red-400/40">
          <span className="w-2 h-2 bg-red-300 rounded-full"></span>
          Triggered
        </span>
      );
    }
    return (
      <span className="inline-flex items-center gap-1 px-2 py-1 rounded-full text-xs font-medium bg-emerald-500/25 text-emerald-200 border border-emerald-400/40">
        <span className="w-2 h-2 bg-emerald-300 rounded-full"></span>
        OK
      </span>
    );
  };

  const getCooldownTime = (alert) => {
    if (!alert.cooldown_seconds) {
      return null;
    }
    return formatCooldown(alert.cooldown_seconds);
  };

  return (
    <div className="p-6">
      <div className="max-w-7xl alerts-wrap">
        

        {/* Filters and Search */}
        <div className={`flex flex-col sm:flex-row gap-4 mb-6 ${alerts.length === 0 ? 'hidden' : ''}`}>
          <div className="flex-1 relative">
            <Search className="absolute left-4 top-1/2 transform -translate-y-1/2 w-4 h-4 text-gray-500" />
            <input
              type="text"
              placeholder="Search alerts..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="w-full pl-10 pr-10 py-2.5 border border-[#383838] bg-[#1B1C21] text-white rounded-full focus:outline-none focus:ring-1 focus:ring-[#8E51FF] placeholder:text-gray-500 text-sm"
            />
            {searchQuery && (
              <button
                onClick={() => setSearchQuery('')}
                className="absolute right-3 top-1/2 transform -translate-y-1/2 text-gray-500 hover:text-white"
              >
                <X className="w-4 h-4" />
              </button>
            )}
          </div>
          <div className="flex items-center border border-[#383838] rounded-lg overflow-hidden bg-[#1B1C21]">
            <button
              onClick={() => setFilter('all')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                filter === 'all'
                  ? 'text-white'
                  : 'text-gray-400 hover:text-gray-200'
              }`}
            >
              All
            </button>
            <div className="w-px h-5 bg-[#383838]" />
            <button
              onClick={() => setFilter('has_alerts')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                filter === 'has_alerts'
                  ? 'text-white'
                  : 'text-gray-400 hover:text-gray-200'
              }`}
            >
              Active
            </button>
            <div className="w-px h-5 bg-[#383838]" />
            <button
              onClick={() => setFilter('triggered')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                filter === 'triggered'
                  ? 'text-white'
                  : 'text-gray-400 hover:text-gray-200'
              }`}
            >
              Triggered
            </button>
            <div className="w-px h-5 bg-[#383838]" />
            <button
              onClick={() => setFilter('paused')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                filter === 'paused'
                  ? 'text-white'
                  : 'text-gray-400 hover:text-gray-200'
              }`}
            >
              Paused
            </button>
          </div>
        </div>

        {/* Alerts Table */}
        {isLoading ? (
          <div className="text-center py-12">
            <div className="inline-block animate-spin rounded-full h-8 w-8 border-b-2 border-blue-600"></div>
            <p className="mt-2 text-gray-400">Loading alerts...</p>
          </div>
        ) : filteredAlerts.length === 0 ? (
          <div className="rounded-lg  p-12 text-center flex flex-col items-center">
            {searchQuery || filter !== 'all' ? (
              <>
                <Bell className="w-12 h-12 text-gray-500 mx-auto mb-4" />
                <p className="text-gray-400 mb-2">No alerts match your filters.</p>
              </>
            ) : (
              <>
                <img src={alertEmptyImage} alt="No alerts" className="w-full mb-8" />
                <p className="text-[24px] font-medium text-white mb-1">No alerts yet</p>
                <p className="text-[15px] text-[#98989A]">Create alerts to monitor key metrics and get notified when thresholds are crossed.</p>
              </>
            )}
          </div>
        ) : (
          <div className="rounded-lg border border-white/10 overflow-hidden">
            <div className="overflow-hidden">
              <table className="w-full">
                <thead className="border-b border-white/10">
                  <tr>
                    <th className="px-6 py-3 text-left text-xs font-medium text-gray-400 uppercase tracking-wider">
                      Alert Name
                    </th>
                    
                    <th className="px-6 py-3 text-left text-xs font-medium text-gray-400 uppercase tracking-wider">
                      Condition
                    </th>
                    <th className="px-6 py-3 text-left text-xs font-medium text-gray-400 uppercase tracking-wider">
                      Status
                    </th>
                    <th className="px-6 py-3 text-left text-xs font-medium text-gray-400 uppercase tracking-wider">
                      Cooldown
                    </th>
                    
                    <th className="px-6 py-3 text-left text-xs font-medium text-gray-400 uppercase tracking-wider">
                      Email
                    </th>
                    <th className="px-6 py-3 text-right text-xs font-medium text-gray-400 uppercase tracking-wider">
                      Actions
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-white/10">
                  {filteredAlerts.map((alert) => {
                    const state = getAlertState(alert.id);
                    const cooldownTime = getCooldownTime(alert);

                    return (
                      <tr key={alert.id} className="hover:bg-white/5">
                        <td className="px-6 py-4 whitespace-nowrap">
                          <div className="text-sm font-medium text-white">
                            {alert.name.slice(0,8) + (alert.name.length > 8 ? '...' : '') || 'Unnamed'}
                          </div>
                          {alert.description && (
                            <div className="text-xs text-gray-400 mt-1">
                              {alert.description}
                            </div>
                          )}
                        </td>
                        
                        <td className="px-6 py-4 whitespace-nowrap">
                          <div className="text-sm text-gray-200 font-mono">
                            {shortFormatCondition(alert)}
                          </div>
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap">
                          {getStatusBadge(alert)}
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap">
                          {cooldownTime ? (
                            <div className="flex items-center gap-1 text-sm text-gray-300">
                              <Clock className="w-4 h-4" />
                              {cooldownTime}
                            </div>
                          ) : (
                            <span className="text-sm text-gray-500">—</span>
                          )}
                        </td>
                        
                        <td className="px-6 py-4">
                          {alert.send_email ? (
                            <div className="flex flex-col gap-1">
                              <div className="flex items-center gap-1.5 text-xs text-emerald-400">
                                <Mail className="w-3.5 h-3.5 flex-shrink-0" />
                                <span>On</span>
                              </div>
                              {alert.recipient_emails && alert.recipient_emails.length > 0 && (
                                <div className="flex flex-wrap gap-1 mt-0.5">
                                  {alert.recipient_emails.map((email) => (
                                    <span
                                      key={email}
                                      className="px-1.5 py-0.5 bg-[#8E51FF]/15 text-[#C4A7FF] text-[10px] rounded-full border border-[#8E51FF]/20 truncate max-w-[140px]"
                                      title={email}
                                    >
                                      {email}
                                    </span>
                                  ))}
                                </div>
                              )}
                            </div>
                          ) : (
                            <div className="flex items-center gap-1.5 text-xs text-gray-500">
                              <MailX className="w-3.5 h-3.5 flex-shrink-0" />
                              <span>Off</span>
                            </div>
                          )}
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap text-right text-sm font-medium">
                          <div className="flex items-center justify-end gap-2">
                            <button
                              onClick={() => {

                                setSelectedAlert(alert);
                                setShowAlertDetail(true);
                              }}
                              className="text-blue-300 hover:text-blue-200 p-1"
                              title="View History"
                            >
                              <Eye className="w-4 h-4" />
                            </button>
                            
                            {/* <button
                              onClick={() => handleToggleEnabled(alert)}
                              className={`p-1 ${
                                alert.enabled !== false
                                  ? 'text-green-600 hover:text-green-700'
                                  : 'text-gray-400 hover:text-gray-600'
                              }`}
                              title={alert.enabled !== false ? 'Disable' : 'Enable'}
                              disabled={isUpdating}
                            >
                              {alert.enabled !== false ? (
                                <Power className="w-4 h-4" />
                              ) : (
                                <PowerOff className="w-4 h-4" />
                              )}
                            </button> */}
                            <button
                              onClick={() => handleDelete(alert.id)}
                              className="text-red-300 hover:text-red-200 p-1"
                              title="Delete"
                              disabled={isDeleting}
                            >
                              <Trash2 className="w-4 h-4" />
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
          
        )}
        {showAlertDetail && selectedAlert && (
          <div className="fixed inset-0 bg-black/60 backdrop-blur-sm flex justify-center items-center">
            <div>
              <AlertDetail 
                alert={selectedAlert}
                onClose={() => {
                  setShowAlertDetail(false);
                  setSelectedAlert(null);
                }}
              />
            </div>
          </div>
        )}
      </div>

      {/* Alert History Drawer */}
      {showHistory && selectedAlertId && (
        <AlertHistoryDrawer
          isOpen={showHistory}
          onClose={() => {
            setShowHistory(false);
            setSelectedAlertId(null);
          }}
          alertId={selectedAlertId}
        />
      )}
    </div>
  );
};

export default AlertsPage;
