import React from 'react';
import { X, Clock, AlertCircle, CheckCircle2 } from 'lucide-react';
import { useGetAlertHistoryQuery } from '../store/api/connectionsApi';
import { formatDateTimeForUser } from '../utils/timeFormatter';

const AlertHistoryDrawer = ({ isOpen, onClose, alertId }) => {
  const { data: historyData, isLoading } = useGetAlertHistoryQuery(alertId, {
    skip: !isOpen || !alertId,
  });

  const history = historyData || [];

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex">
      {/* Backdrop */}
      <div
        className="fixed inset-0 bg-black/50 backdrop-blur-sm"
        onClick={onClose}
      />

      {/* Drawer */}
      <div className="fixed right-0 top-0 h-full w-full max-w-2xl bg-[#11131A] border-l border-white/10 shadow-xl overflow-y-auto">
        {/* Header */}
        <div className="sticky top-0 bg-[#11131A] border-b border-white/10 px-6 py-4 flex items-center justify-between z-10">
          <div className="flex items-center gap-3">
            <Clock className="w-5 h-5 text-gray-300" />
            <h2 className="text-xl font-semibold text-white">Alert History</h2>
          </div>
          <button
            onClick={onClose}
            className="text-gray-400 hover:text-white transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Content */}
        <div className="p-6">
          {isLoading ? (
            <div className="text-center py-12">
              <div className="inline-block animate-spin rounded-full h-8 w-8 border-b-2 border-blue-600"></div>
              <p className="mt-2 text-gray-400">Loading history...</p>
            </div>
          ) : history.length === 0 ? (
            <div className="text-center py-12">
              <Clock className="w-12 h-12 text-gray-500 mx-auto mb-4" />
              <p className="text-gray-400">No history available for this alert.</p>
            </div>
          ) : (
            <div className="space-y-4">
              {history.map((entry, index) => {
                const isTriggered = entry.state === 'TRIGGERED' || entry.state === 'triggered';
                
                return (
                  <div
                    key={entry.id || index}
                    className={`border rounded-lg p-4 ${
                      isTriggered
                        ? 'bg-red-500/15 border-red-400/30'
                        : 'bg-emerald-500/15 border-emerald-400/30'
                    }`}
                  >
                    <div className="flex items-start gap-3">
                      <div className="flex-shrink-0 mt-0.5">
                        {isTriggered ? (
                          <AlertCircle className="w-5 h-5 text-red-300" />
                        ) : (
                          <CheckCircle2 className="w-5 h-5 text-emerald-300" />
                        )}
                      </div>
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center justify-between mb-2">
                          <span
                            className={`inline-flex items-center px-2 py-1 rounded-full text-xs font-medium ${
                              isTriggered
                                ? 'bg-red-500/25 text-red-200 border border-red-400/40'
                                : 'bg-emerald-500/25 text-emerald-200 border border-emerald-400/40'
                            }`}
                          >
                            {isTriggered ? 'Triggered' : 'Resolved'}
                          </span>
                          <span className="text-sm text-gray-400">
                            {formatDateTimeForUser(entry.timestamp || entry.created_at)}
                          </span>
                        </div>
                        {entry.triggered_value !== null && entry.triggered_value !== undefined && (
                          <div className="text-sm text-gray-200">
                            <span className="font-medium">Value:</span>{' '}
                            <span className="font-mono">{entry.triggered_value}</span>
                          </div>
                        )}
                        {entry.threshold !== null && entry.threshold !== undefined && (
                          <div className="text-sm text-gray-200 mt-1">
                            <span className="font-medium">Threshold:</span>{' '}
                            <span className="font-mono">{entry.threshold}</span>
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

export default AlertHistoryDrawer;

