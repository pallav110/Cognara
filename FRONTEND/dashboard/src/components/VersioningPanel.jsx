import React, { useState, useEffect } from 'react';
import Notification from './Notification';
import { versioningApi } from '../services/versioningApi';
import { formatDateTimeForUser } from '../utils/timeFormatter';
import { 
  History, 
  RotateCcw, 
  Undo2, 
  GitCompare, 
  Trash2, 
  Settings, 
  ChevronDown, 
  ChevronRight,
  Clock,
  FileText,
  BarChart3,
  PieChart,
  TrendingUp,
  Table,
  AlertCircle,
  CheckCircle,
  Info
} from 'lucide-react';

const VersioningPanel = ({ reportId, isOpen, onClose, onVersionChange }) => {
  const [versions, setVersions] = useState([]);
  const [currentState, setCurrentState] = useState(null);
  const [canUndo, setCanUndo] = useState(false);
  const [versionStats, setVersionStats] = useState(null);
  const [loading, setLoading] = useState(false);
  const [selectedVersions, setSelectedVersions] = useState([]);
  const [showCompare, setShowCompare] = useState(false);
  const [compareResult, setCompareResult] = useState(null);
  const [expandedVersions, setExpandedVersions] = useState(new Set());

  // Fetch versions and current state
  useEffect(() => {
    if (isOpen && reportId) {
      fetchVersionData();
    }
  }, [isOpen, reportId]);

  const fetchVersionData = async () => {
    setLoading(true);
    try {
      // Fetch all data in parallel
      const [versionsData, currentStateData, canUndoData, statsData] = await Promise.all([
        versioningApi.getDetailedVersions(reportId),
        versioningApi.getCurrentState(reportId),
        versioningApi.canUndo(reportId),
        versioningApi.getVersionStats(reportId)
      ]);

      setVersions(versionsData.versions || []);
      setCurrentState(currentStateData);
      setCanUndo(canUndoData.can_undo);
      setVersionStats(statsData);
    } catch (error) {
      console.error('Error fetching version data:', error);
      showNotification('Failed to fetch version data', 'error');
    } finally {
      setLoading(false);
    }
  };

  const handleUndo = async () => {
    try {
      const result = await versioningApi.undoLastModification(reportId);
      onVersionChange(result);
      fetchVersionData(); // Refresh data
      showNotification('Last modification undone successfully!', 'success');
    } catch (error) {
      console.error('Error undoing modification:', error);
      showNotification('Failed to undo modification', 'error');
    }
  };

  const handleRevert = async (versionId) => {
    try {
      const result = await versioningApi.revertToVersion(versionId);
      onVersionChange(result);
      fetchVersionData(); // Refresh data
      showNotification('Report reverted successfully!', 'success');
    } catch (error) {
      console.error('Error reverting report:', error);
      showNotification('Failed to revert report', 'error');
    }
  };

  const handleCompareVersions = async () => {
    if (selectedVersions.length !== 2) {
      showNotification('Please select exactly 2 versions to compare', 'error');
      return;
    }

    try {
      const result = await versioningApi.compareVersions(reportId, selectedVersions[0], selectedVersions[1]);
      setCompareResult(result);
      setShowCompare(true);
    } catch (error) {
      console.error('Error comparing versions:', error);
      showNotification('Failed to compare versions', 'error');
    }
  };

  const handleCleanupVersions = async (keepCount = 10) => {
    try {
      const result = await versioningApi.cleanupVersions(reportId, keepCount);
      showNotification(result.message, 'success');
      fetchVersionData(); // Refresh data
    } catch (error) {
      console.error('Error cleaning up versions:', error);
      showNotification('Failed to cleanup versions', 'error');
    }
  };

  const handleDeleteVersion = async (versionId) => {
    if (!window.confirm('Are you sure you want to delete this version? This action cannot be undone.')) {
      return;
    }

    try {
      const result = await versioningApi.deleteReportVersion(reportId, versionId);
      showNotification(result.message || 'Version deleted successfully!', 'success');
      fetchVersionData(); // Refresh data
    } catch (error) {
      console.error('Error deleting version:', error);
      showNotification('Failed to delete version', 'error');
    }
  };

  const toggleVersionSelection = (versionId) => {
    setSelectedVersions(prev => {
      if (prev.includes(versionId)) {
        return prev.filter(id => id !== versionId);
      } else if (prev.length < 2) {
        return [...prev, versionId];
      } else {
        return [prev[1], versionId]; // Replace oldest selection
      }
    });
  };

  const toggleVersionExpansion = (versionId) => {
    setExpandedVersions(prev => {
      const newSet = new Set(prev);
      if (newSet.has(versionId)) {
        newSet.delete(versionId);
      } else {
        newSet.add(versionId);
      }
      return newSet;
    });
  };

  const getChartIcon = (chartType) => {
    switch (chartType) {
      case 'bar': return <BarChart3 size={16} className="text-blue-600" />;
      case 'pie': return <PieChart size={16} className="text-green-600" />;
      case 'line': return <TrendingUp size={16} className="text-purple-600" />;
      default: return <Table size={16} className="text-gray-600" />;
    }
  };

  const formatDate = (dateString) => formatDateTimeForUser(dateString);

  const [notification, setNotification] = useState(null);

  const showNotification = (message, type = 'info') => {
    setNotification({ message, type });
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-y-0 right-0 w-96 bg-white border-l border-gray-200 shadow-xl z-40 overflow-y-auto">
      <div className="p-4 border-b border-gray-200">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-gray-900 flex items-center gap-2">
            <History className="w-5 h-5 text-blue-600" />
            Version History
          </h2>
          <button
            onClick={onClose}
            className="text-gray-400 hover:text-gray-600"
          >
            ×
          </button>
        </div>
      </div>

      <div className="p-4 space-y-4">
        {/* Current State */}
        {currentState && (
          <div className="bg-blue-50 border border-blue-200 rounded-lg p-3">
            <div className="flex items-center gap-2 mb-2">
              <Info className="w-4 h-4 text-blue-600" />
              <span className="text-sm font-medium text-blue-900">Current State</span>
            </div>
            <div className="text-xs text-blue-700">
              <p>Last updated: {formatDate(currentState.last_updated)}</p>
              <p>Has versions: {currentState.has_versions ? 'Yes' : 'No'}</p>
            </div>
          </div>
        )}

        {/* Version Statistics */}
        {versionStats && (
          <div className="bg-gray-50 border border-gray-200 rounded-lg p-3">
            <div className="flex items-center gap-2 mb-2">
              <Settings className="w-4 h-4 text-gray-600" />
              <span className="text-sm font-medium text-gray-900">Version Stats</span>
            </div>
            <div className="text-xs text-gray-700 space-y-1">
              <p>Total versions: {versionStats.total_versions}</p>
              <p>Storage: {versionStats.storage_estimate}</p>
              {versionStats.can_cleanup && (
                <button
                  onClick={() => handleCleanupVersions(5)}
                  className="text-blue-600 hover:text-blue-800 underline"
                >
                  Clean up old versions
                </button>
              )}
            </div>
          </div>
        )}

        {/* Action Buttons */}
        <div className="flex gap-2">
          <button
            onClick={handleUndo}
            disabled={!canUndo || loading}
            className="flex-1 flex items-center justify-center gap-2 px-3 py-2 bg-orange-600 text-white rounded-md hover:bg-orange-700 disabled:bg-gray-400 disabled:cursor-not-allowed text-sm"
          >
            <Undo2 className="w-4 h-4" />
            Undo
          </button>
          <button
            onClick={handleCompareVersions}
            disabled={selectedVersions.length !== 2}
            className="flex-1 flex items-center justify-center gap-2 px-3 py-2 bg-purple-600 text-white rounded-md hover:bg-purple-700 disabled:bg-gray-400 disabled:cursor-not-allowed text-sm"
          >
            <GitCompare className="w-4 h-4" />
            Compare
          </button>
        </div>

        {/* Version Selection Info */}
        {selectedVersions.length > 0 && (
          <div className="text-xs text-gray-600">
            Selected: {selectedVersions.length}/2 versions
            {selectedVersions.length === 2 && (
              <span className="text-green-600 ml-2">Ready to compare</span>
            )}
          </div>
        )}

        {/* Versions List */}
        <div className="space-y-2">
          <h3 className="text-sm font-medium text-gray-900">Version History</h3>
          {loading ? (
            <div className="flex items-center justify-center py-4">
              <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-blue-600"></div>
            </div>
          ) : versions.length === 0 ? (
            <div className="text-center py-4 text-gray-500 text-sm">
              No versions available
            </div>
          ) : (
            versions.map((version) => (
              <div
                key={version.id}
                className={`border rounded-lg p-3 cursor-pointer transition-colors ${
                  selectedVersions.includes(version.id)
                    ? 'border-blue-500 bg-blue-50'
                    : 'border-gray-200 hover:border-gray-300'
                }`}
              >
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-2">
                    <input
                      type="checkbox"
                      checked={selectedVersions.includes(version.id)}
                      onChange={() => toggleVersionSelection(version.id)}
                      className="w-4 h-4 text-blue-600"
                    />
                    <span className="text-sm font-medium text-gray-900">
                      Version {version.version_number}
                    </span>
                  </div>
                  <div className="flex items-center gap-1">
                    <button
                      onClick={() => handleDeleteVersion(version.id)}
                      className="text-red-400 hover:text-red-600 p-1"
                      title="Delete version"
                    >
                      <Trash2 className="w-4 h-4" />
                    </button>
                    <button
                      onClick={() => toggleVersionExpansion(version.id)}
                      className="text-gray-400 hover:text-gray-600"
                    >
                      {expandedVersions.has(version.id) ? (
                        <ChevronDown className="w-4 h-4" />
                      ) : (
                        <ChevronRight className="w-4 h-4" />
                      )}
                    </button>
                  </div>
                </div>

                <div className="text-xs text-gray-600 mb-2">
                  <p>{formatDate(version.created_at)}</p>
                  {version.triggering_prompt && (
                    <p className="truncate" title={version.triggering_prompt}>
                      {version.triggering_prompt}
                    </p>
                  )}
                </div>

                {/* Expanded Version Details */}
                {expandedVersions.has(version.id) && (
                  <div className="mt-3 pt-3 border-t border-gray-200 space-y-2">
                    {version.chart_id && (
                      <div className="text-xs">
                        <span className="font-medium flex items-center gap-1">
                          <BarChart3 className="w-3 h-3" />
                          Chart ID: {version.chart_id}
                        </span>
                      </div>
                    )}
                    
                    {version.sql_query && (
                      <div className="text-xs">
                        <span className="font-medium">SQL:</span>
                        <div className="bg-gray-100 p-2 rounded mt-1 font-mono text-xs overflow-x-auto">
                          {version.sql_query}
                        </div>
                      </div>
                    )}
                    
                    {version.chart_data && (
                      <div className="text-xs">
                        <span className="font-medium">Chart Data:</span>
                        <div className="bg-gray-100 p-2 rounded mt-1 font-mono text-xs overflow-x-auto">
                          {JSON.stringify(JSON.parse(version.chart_data), null, 2)}
                        </div>
                      </div>
                    )}
                    
                    <div className="flex gap-2">
                      <button
                        onClick={() => handleRevert(version.id)}
                        className="flex-1 flex items-center justify-center gap-1 px-2 py-1 bg-blue-600 text-white rounded text-xs hover:bg-blue-700"
                      >
                        <RotateCcw className="w-3 h-3" />
                        Revert
                      </button>
                      <button
                        onClick={() => handleDeleteVersion(version.id)}
                        className="flex items-center justify-center gap-1 px-2 py-1 bg-red-600 text-white rounded text-xs hover:bg-red-700"
                      >
                        <Trash2 className="w-3 h-3" />
                        Delete
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      </div>

      {/* Version Comparison Modal */}
      {showCompare && compareResult && (
        <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center p-4 z-50">
          <div className="bg-white rounded-lg max-w-4xl w-full max-h-[80vh] overflow-y-auto">
            <div className="p-4 border-b border-gray-200">
              <div className="flex items-center justify-between">
                <h3 className="text-lg font-medium text-gray-900">Version Comparison</h3>
                <button
                  onClick={() => setShowCompare(false)}
                  className="text-gray-400 hover:text-gray-600"
                >
                  ×
                </button>
              </div>
            </div>
            
            <div className="p-4 space-y-4">
              <div className="grid grid-cols-2 gap-4">
                <div className="border rounded-lg p-3">
                  <h4 className="font-medium text-gray-900 mb-2">Version 1</h4>
                  <p className="text-sm text-gray-600">
                    {formatDate(compareResult.version1.created_at)}
                  </p>
                  {compareResult.version1.triggering_prompt && (
                    <p className="text-sm text-gray-700 mt-1">
                      {compareResult.version1.triggering_prompt}
                    </p>
                  )}
                </div>
                
                <div className="border rounded-lg p-3">
                  <h4 className="font-medium text-gray-900 mb-2">Version 2</h4>
                  <p className="text-sm text-gray-600">
                    {formatDate(compareResult.version2.created_at)}
                  </p>
                  {compareResult.version2.triggering_prompt && (
                    <p className="text-sm text-gray-700 mt-1">
                      {compareResult.version2.triggering_prompt}
                    </p>
                  )}
                </div>
              </div>

              <div className="border rounded-lg p-3">
                <h4 className="font-medium text-gray-900 mb-2">Changes Detected</h4>
                <div className="space-y-2 text-sm">
                  {compareResult.differences.sql_query_changed && (
                    <div className="flex items-center gap-2">
                      <AlertCircle className="w-4 h-4 text-orange-600" />
                      <span>SQL query changed</span>
                    </div>
                  )}
                  {compareResult.differences.chart_data_changed && (
                    <div className="flex items-center gap-2">
                      <AlertCircle className="w-4 h-4 text-orange-600" />
                      <span>Chart data changed</span>
                    </div>
                  )}
                  {compareResult.differences.triggering_prompt_changed && (
                    <div className="flex items-center gap-2">
                      <AlertCircle className="w-4 h-4 text-orange-600" />
                      <span>Triggering prompt changed</span>
                    </div>
                  )}
                  {!compareResult.differences.sql_query_changed && 
                   !compareResult.differences.chart_data_changed && 
                   !compareResult.differences.triggering_prompt_changed && (
                    <div className="flex items-center gap-2">
                      <CheckCircle className="w-4 h-4 text-green-600" />
                      <span>No changes detected</span>
                    </div>
                  )}
                </div>
              </div>

              {compareResult.differences.sql_query_1 && (
                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <h5 className="font-medium text-gray-900 mb-2">SQL Query 1</h5>
                    <div className="bg-gray-100 p-2 rounded font-mono text-xs overflow-x-auto">
                      {compareResult.differences.sql_query_1}
                    </div>
                  </div>
                  <div>
                    <h5 className="font-medium text-gray-900 mb-2">SQL Query 2</h5>
                    <div className="bg-gray-100 p-2 rounded font-mono text-xs overflow-x-auto">
                      {compareResult.differences.sql_query_2}
                    </div>
                  </div>
                </div>
              )}

              <div className="flex justify-end">
                <button
                  onClick={() => setShowCompare(false)}
                  className="px-4 py-2 bg-gray-600 text-white rounded-md hover:bg-gray-700"
                >
                  Close
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Notification */}
      <Notification
        notification={notification}
        onClose={() => setNotification(null)}
      />
    </div>
  );
};

export default VersioningPanel; 