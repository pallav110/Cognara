import React, { useState, useEffect } from 'react';
import { 
  useGetDashboardsQuery,
  useSaveDashboardMutation,
  useCreateDashboardMutation,
  useDeleteDashboardMutation,
  useUpdateDashboardMutation,
  useGetConnectionsQuery
} from '../store/api/connectionsApi';
import { 
  Save, 
  Plus, 
  Trash2, 
  Edit3, 
  Folder, 
  Settings,
  ChevronDown,
  Check,
  X,
  RefreshCw,
  MessageCircle
} from 'lucide-react';
import { useLanguage } from '../utils/i18n.jsx';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const DashboardManager = ({ 
  currentDashboard, 
  onDashboardChange, 
  onSaveDashboard, 
  isEditMode, 
  setIsEditMode, 
  dashboardTitle, 
  setDashboardTitle, 
  widgets, 
  layoutConfig, 
  onRefresh, 
  isRefreshing,
  onOpenAIChat 
}) => {
  const { t } = useLanguage();
  const [showDashboardDropdown, setShowDashboardDropdown] = useState(false);
  const [isEditingTitle, setIsEditingTitle] = useState(false);
  const [tempTitle, setTempTitle] = useState('');
  const [showSaveModal, setShowSaveModal] = useState(false);
  const [saveAsNew, setSaveAsNew] = useState(false);
  const [newDashboardName, setNewDashboardName] = useState('');

  // API hooks
  const { data: dashboards = EMPTY_ARRAY, isLoading: loadingDashboards, refetch: refetchDashboards } = useGetDashboardsQuery();
  const { data: connections = EMPTY_ARRAY } = useGetConnectionsQuery();
  const [saveDashboard, { isLoading: isSaving }] = useSaveDashboardMutation();
  const [createDashboard, { isLoading: isCreating }] = useCreateDashboardMutation();
  const [deleteDashboard, { isLoading: isDeleting }] = useDeleteDashboardMutation();
  const [updateDashboard, { isLoading: isUpdating }] = useUpdateDashboardMutation();


  // Add premade dashboards to the list if they don't exist
  const allDashboards = React.useMemo(() => {
    // All dashboards now come from the backend API with is_default flag
    // Filter: backend-generated defaults first, then user-created dashboards
    const defaultDashboards = dashboards.filter(d => d.is_default);
    const userDashboards = dashboards.filter(d => !d.is_default);
    
    return [...defaultDashboards, ...userDashboards];
  }, [dashboards]);

  // Update temp title when dashboard title changes
  useEffect(() => {
    setTempTitle(dashboardTitle);
  }, [dashboardTitle]);

  const handleSaveDashboard = async () => {
    console.log('🟡 DashboardManager handleSaveDashboard called');
    console.log('🟡 Current dashboard:', currentDashboard);
    console.log('🟡 Save as new:', saveAsNew);
    console.log('🟡 Dashboard title:', dashboardTitle);
    console.log('🟡 New dashboard name:', newDashboardName);
    
    if (!currentDashboard) {
      console.log('🟡 No current dashboard, returning');
      return;
    }

    try {
      const dashboardData = {
        dashboard_id: saveAsNew ? null : currentDashboard.id,
        name: saveAsNew ? newDashboardName : dashboardTitle,
        description: currentDashboard.description || '',
        layout_config: layoutConfig || {
          grid: "12-column",
          breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
        },
        widgets: Object.values(widgets).map(widget => ({
          chart_id: widget.chart?.id || null,
          widget_type: 'chart',
          title: widget.title,
          position_x: widget.position.x, // Use direct grid position (react-grid-layout already provides grid units)
          position_y: widget.position.y,
          width: widget.size.width, // Use direct grid units (react-grid-layout already provides grid units)
          height: widget.size.height,
          widget_config: {
            chart_type: widget.chart?.type || widget.chart?.chart_type || widget.chart?.plot_type || 'bar',
            show_legend: true,
            size_preset: widget.sizePreset,
            chart_data: widget.chart?.chart_data || widget.chart || null // Preserve chart data in widget_config
          }
        }))
      };

      console.log('🟡 Dashboard data to save:', dashboardData);
      console.log('🟡 Current dashboard ID:', currentDashboard.id);
      console.log('🟡 Save as new:', saveAsNew);
      console.log('🟡 Dashboard ID in data:', dashboardData.dashboard_id);
      console.log('🟡 Dashboard name:', dashboardData.name);
      console.log('🟡 Widget count:', dashboardData.widgets.length);

      console.log('🟡 Calling saveDashboard mutation...');
      const result = await saveDashboard(dashboardData).unwrap();
      console.log('🟡 Save successful, result:', result);
      
      // Refetch dashboards to ensure we have the latest data
      console.log('🟡 Refetching dashboards...');
      await refetchDashboards();
      
      if (saveAsNew) {
        console.log('🟡 Saving as new dashboard, updating current dashboard');
        onDashboardChange(result);
        setSaveAsNew(false);
        setNewDashboardName('');
      } else {
        console.log('🟡 Updating existing dashboard');
        // If we're updating an existing dashboard, make sure it's still the current one
        if (result.id === currentDashboard.id) {
          onDashboardChange(result);
        }
      }
      
      setShowSaveModal(false);
      onSaveDashboard && onSaveDashboard(result);
      console.log('🟡 Save process completed successfully');
    } catch (error) {
      console.error('🟡 Failed to save dashboard:', error);
      const detail = error?.data?.detail || error?.detail || error?.message || '';
      const isPermissionError = String(detail).toLowerCase().includes('insufficient permissions');
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: isPermissionError ? (detail || "You don't have permission to save this dashboard.") : 'Failed to save dashboard. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    }
  };

  const handleCreateDashboard = async () => {
    try {
      // Auto-assign the first available connection to the new dashboard
      const firstConnection = connections.length > 0 ? connections[0].id : null;
      
      const newDashboard = await createDashboard({
        name: 'New Dashboard',
        description: '',
        connection_id: firstConnection,
        layout_config: {
          grid: "12-column",
          breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
        }
      }).unwrap();
      
      onDashboardChange(newDashboard);
      setShowDashboardDropdown(false);
    } catch (error) {
      console.error('Failed to create dashboard:', error);
    }
  };

  const handleDeleteDashboard = async (dashboardId) => {
    if (!confirm('Are you sure you want to delete this dashboard?')) return;
    
    try {
      await deleteDashboard(dashboardId).unwrap();
      
      // If we deleted the current dashboard, clear it
      if (currentDashboard?.id === dashboardId) {
        onDashboardChange(null);
      }
    } catch (error) {
      console.error('Failed to delete dashboard:', error);
      const detail = error?.data?.detail || error?.detail || error?.message || '';
      const isPermissionError = String(detail).toLowerCase().includes('insufficient permissions');
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: isPermissionError ? (detail || "You don't have permission to delete this dashboard.") : 'Failed to delete dashboard. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    }
  };

  const handleTitleSave = async () => {
    if (!currentDashboard) return;
    
    try {
      await updateDashboard({
        id: currentDashboard.id,
        dashboard: { name: tempTitle }
      }).unwrap();
      
      setDashboardTitle(tempTitle);
      setIsEditingTitle(false);
    } catch (error) {
      console.error('Failed to update dashboard title:', error);
    }
  };

  const handleTitleCancel = () => {
    setTempTitle(dashboardTitle);
    setIsEditingTitle(false);
  };

  const loadDashboard = (dashboard) => {
    onDashboardChange(dashboard);
    setShowDashboardDropdown(false);
  };

  if (loadingDashboards) {
    return (
      <div className="flex items-center space-x-2 text-gray-600">
        <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-blue-600"></div>
        <span>Loading dashboards...</span>
      </div>
    );
  }

  return (
    <div className="flex items-center space-x-4">
      {/* Dashboard Selector */}
      <div className="relative">
        <button
          onClick={() => setShowDashboardDropdown(!showDashboardDropdown)}
          className="flex items-center space-x-2 px-2 py-1.5 bg-white border border-gray-300 rounded-lg hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-blue-500"
        >
          <Folder className="h-3 w-3" />
          <span className="font-medium text-sm">
            {currentDashboard?.name || 'Select Dashboard'}
          </span>
          <ChevronDown className="h-3 w-3" />
        </button>

        {showDashboardDropdown && (
          <div className="absolute top-full left-0 mt-1 w-64 bg-white border border-gray-300 rounded-lg shadow-lg z-50">
            <div className="p-2">
              {allDashboards.map((dashboard) => (
                <div
                  key={dashboard.id}
                  className="flex items-center justify-between p-2 hover:bg-gray-100 rounded cursor-pointer"
                  onClick={() => loadDashboard(dashboard)}
                >
                  <div className="flex items-center space-x-2">
                    <Folder className="h-4 w-4 text-gray-500" />
                    <span>
                      {dashboard.name}
                    </span>
                    {dashboard.is_default && (
                      <span className="text-xs bg-blue-100 text-blue-800 px-2 py-1 rounded">
                        Generated
                      </span>
                    )}
                  </div>
                  {currentDashboard?.id !== dashboard.id && !dashboard.is_default && (
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        handleDeleteDashboard(dashboard.id);
                      }}
                      className="text-red-500 hover:text-red-700"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  )}
                </div>
              ))}
              <div className="border-t pt-2 mt-2">
                <button
                  onClick={handleCreateDashboard}
                  className="flex items-center space-x-2 w-full p-2 text-blue-600 hover:bg-blue-50 rounded"
                >
                  <Plus className="h-4 w-4" />
                  <span>Create New Dashboard</span>
                </button>
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Dashboard Title */}
      <div className="flex items-center space-x-2">
        {isEditingTitle ? (
          <div className="flex items-center space-x-2">
            <input
              type="text"
              value={tempTitle}
              onChange={(e) => setTempTitle(e.target.value)}
              className="px-2 py-1 border border-gray-300 rounded focus:outline-none focus:ring-2 focus:ring-blue-500"
              onKeyPress={(e) => e.key === 'Enter' && handleTitleSave()}
              autoFocus
            />
            <button
              onClick={handleTitleSave}
              className="text-green-600 hover:text-green-800"
            >
              <Check className="h-4 w-4" />
            </button>
            <button
              onClick={handleTitleCancel}
              className="text-red-600 hover:text-red-800"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        ) : (
          <div className="flex items-center space-x-2">
            <h1 className="text-xl font-semibold text-gray-900">
              {dashboardTitle}
            </h1>
            <button
              onClick={() => setIsEditingTitle(true)}
              className="text-gray-500 hover:text-gray-700"
            >
              <Edit3 className="h-4 w-4" />
            </button>
          </div>
        )}
      </div>

             {/* Edit Mode Toggle */}
       <button
         onClick={() => setIsEditMode(!isEditMode)}
         className={`flex items-center space-x-2 px-2 py-1.5 rounded-lg transition-colors text-sm ${
           isEditMode
             ? 'bg-blue-600 text-white hover:bg-blue-700'
             : 'bg-gray-200 text-gray-700 hover:bg-gray-300'
         }`}
       >
         <Settings className="h-3 w-3" />
         <span>{isEditMode ? 'Exit Edit' : 'Edit Mode'}</span>
       </button>

             {/* Save Button */}
       <button
         onClick={() => setShowSaveModal(true)}
         disabled={isSaving || isCreating}
         className="flex items-center space-x-2 px-3 py-1.5 bg-green-600 text-white rounded-lg hover:bg-green-700 disabled:opacity-50 disabled:cursor-not-allowed text-sm"
       >
         {isSaving || isCreating ? (
           <div className="animate-spin rounded-full h-3 w-3 border-b-2 border-white"></div>
         ) : (
           <Save className="h-3 w-3" />
         )}
         <span>Save Dashboard</span>
       </button>

      {/* Simple Refresh Button with Loader */}
      {onRefresh && (
        <button
          onClick={onRefresh}
          disabled={isRefreshing}
          className="flex items-center space-x-2 px-3 py-1.5 bg-gray-600 text-white rounded-lg hover:bg-gray-700 disabled:opacity-50 disabled:cursor-not-allowed text-sm transition-colors"
          title="Refresh dashboard"
        >
          {isRefreshing ? (
            <div className="animate-spin rounded-full h-3 w-3 border-b-2 border-white"></div>
          ) : (
            <RefreshCw className="h-3 w-3" />
          )}
          <span>{isRefreshing ? 'Refreshing...' : 'Refresh'}</span>
        </button>
      )}

             {/* AI Assistant Button */}
       {currentDashboard && onOpenAIChat && (
         <button
           onClick={onOpenAIChat}
           className="flex items-center space-x-2 px-3 py-1.5 bg-green-600 text-white rounded-lg hover:bg-green-700 transition-colors text-sm"
           title="Ask AI about this dashboard"
         >
           <MessageCircle className="h-3 w-3" />
           <span>AI Assistant</span>
         </button>
       )}

      {/* Save Modal */}
      {showSaveModal && (
        <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
          <div className="bg-white rounded-lg p-6 w-96">
            <h3 className="text-lg font-semibold mb-4">Save Dashboard</h3>
            
            <div className="space-y-4">
              <div className="flex items-center space-x-2">
                <input
                  type="checkbox"
                  id="saveAsNew"
                  checked={saveAsNew}
                  onChange={(e) => setSaveAsNew(e.target.checked)}
                />
                <label htmlFor="saveAsNew">Save as new dashboard</label>
              </div>
              
              {saveAsNew && (
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Dashboard Name
                  </label>
                  <input
                    type="text"
                    value={newDashboardName}
                    onChange={(e) => setNewDashboardName(e.target.value)}
                    className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500"
                    placeholder="Enter dashboard name"
                  />
                </div>
              )}
            </div>
            
            <div className="flex justify-end space-x-3 mt-6">
              <button
                onClick={() => setShowSaveModal(false)}
                className="px-4 py-2 text-gray-600 hover:text-gray-800"
              >
                Cancel
              </button>
              <button
                onClick={handleSaveDashboard}
                disabled={isSaving || (saveAsNew && !newDashboardName.trim())}
                className="px-4 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:opacity-50"
              >
                {isSaving ? 'Saving...' : 'Save'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default DashboardManager; 