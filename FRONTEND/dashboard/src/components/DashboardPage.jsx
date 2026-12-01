import React, { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { toCanvas } from 'html-to-image';
import { useParams, useOutletContext, useNavigate, useLocation } from 'react-router-dom';
import { Responsive, WidthProvider } from 'react-grid-layout';
import {
  useGetChartsQuery,
  useDeleteChartMutation,
  useGetDashboardsQuery,
  useGetDashboardByIdQuery,
  useUpdateDashboardMutation,
  useSaveDashboardMutation,
  useDeleteWidgetMutation,
  useRefreshChartMutation,
  useUpdateChartScheduleMutation,
  useLazyGetChartByIdQuery,
  usePostDashboardCoverPreviewMutation,
  useUpdateDashboardCoverMutation,
  usePinDashboardMutation,
  useLazyGetDashboardRefreshSettingsQuery,
  useUpdateDashboardRefreshIntervalMutation,
  useUpdateWidgetRefreshIntervalMutation,
} from '../store/api/connectionsApi';
import { showToast } from '../utils/toastUtils';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { getToken, getAuthHeader } from '../utils/tokenManager';
import { useConnectionHealthMap } from '../hooks/useConnectionHealthMap';
import { recordView } from '../utils/navContext';
import ChartRenderer from './ChartRenderer';
import WidgetConfigPanel from './WidgetConfigPanel';
import ChartTypeDropdown from './ChartTypeDropdown';
import ChatInterface from './ChatInterface';
import ChartEditInterface from './ChartEditInterface';
import DashboardAIChat from './DashboardAIChat';
import DashboardSummaryModal from './DashboardSummaryModal';
import { ecommerceDashboardData as ecommerceDashboardConfig, buildEcommerceWidgets } from '../data/ecommerceDashboardConfig';
import TopPerformingProductsTable from './TopPerformingProductsTable';
import { getDashboardSummary } from '../utils/insightsApi';
import { 
  Trash2, 
  Move,
  Maximize2, 
  Edit3, 
  Save, 
  RotateCcw,
  Grid3X3,
  Type,
  Square,
  SquareIcon,
  Maximize,
  Minimize,
  Plus,
  Download,
  Upload,
  ChevronRight,
  MessageCircle,
  RefreshCw,
  Check,
  X,
  Bell,
  Zap,
  Star,
  SaveIcon,
  Pin,
  PinOff,
  Share2,
  MoreHorizontal,
  PanelRightClose,
  PanelRightOpen,
  RefreshCcw,
  History,
  Clock,
  Calendar,
  LayoutDashboard as LayoutDashboardIcon,
} from 'lucide-react';
import { useLanguage } from '../utils/i18n.jsx';  
import { useAuth } from '../contexts/AuthContext';
import { useAIThinking } from '../contexts/AIThinkingContext';
import { useAlert } from '../contexts/AlertContext';
import { useGetAlertsQuery } from '../store/api/connectionsApi';
import { resolveUserAvatar } from '../utils/userAvatar';
import CreateAlertModal from './CreateAlertModal';
import UnsavedChangesModal from './UnsavedChangesModal';
import ScheduleReportModal from './ScheduleReportModal';
import chatAllyButton from '../assets/images/chat-ally-button.svg';
import collapseSidebarImg from '../assets/dashboard/collapse_sidebar.png';
import editButtonImg from '../assets/dashboard/edit_button.png';
import saveImg from '../assets/images/save.svg';
import refreshImg from '../assets/images/refresh.svg';
import editImg from '../assets/images/edit.svg';
import deleteImg from '../assets/images/delete.svg';
import fullscreenImg from '../assets/images/fullscreen.svg';

// Create the responsive grid layout component
const ResponsiveGridLayout = WidthProvider(Responsive);

// ── Dashboard Activity Log Modal ──────────────────────────────────────────────
const DASH_ACTION_COLORS = {
  dashboard_created:               { dot: 'bg-green-400',  badge: 'bg-green-900/30 border-green-700/50 text-green-400' },
  dashboard_updated:               { dot: 'bg-blue-400',   badge: 'bg-blue-900/30 border-blue-700/50 text-blue-400' },
  dashboard_deleted:               { dot: 'bg-red-400',    badge: 'bg-red-900/30 border-red-700/50 text-red-400' },
  widget_added:                    { dot: 'bg-green-400',  badge: 'bg-green-900/30 border-green-700/50 text-green-400' },
  widget_removed:                  { dot: 'bg-red-400',    badge: 'bg-red-900/30 border-red-700/50 text-red-400' },
  widget_updated:                  { dot: 'bg-blue-400',   badge: 'bg-blue-900/30 border-blue-700/50 text-blue-400' },
  widget_config_updated:           { dot: 'bg-blue-400',   badge: 'bg-blue-900/30 border-blue-700/50 text-blue-400' },
  widget_ai_updated:               { dot: 'bg-[#8E51FF]',  badge: 'bg-purple-900/30 border-purple-700/50 text-purple-400' },
  permissions_updated:             { dot: 'bg-yellow-400', badge: 'bg-yellow-900/30 border-yellow-700/50 text-yellow-400' },
  dashboard_reverted:              { dot: 'bg-purple-400', badge: 'bg-purple-900/30 border-purple-700/50 text-purple-400' },
  dashboard_refresh_interval_set:  { dot: 'bg-gray-400',   badge: 'bg-gray-700/40 border-gray-600/50 text-gray-400' },
  widget_refresh_interval_set:     { dot: 'bg-gray-400',   badge: 'bg-gray-700/40 border-gray-600/50 text-gray-400' },
};

const DASH_FILTER_CHIPS = [
  { value: '',          label: 'All' },
  { value: 'dashboard', label: 'Dashboard' },
  { value: 'widget',    label: 'Widget' },
  { value: 'permissions_updated', label: 'Permissions' },
];

const fmtTs = (ts) => {
  if (!ts) return '—';
  try {
    return new Intl.DateTimeFormat(navigator.language, {
      dateStyle: 'medium',
      timeStyle: 'short',
      timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    }).format(new Date(ts));
  } catch { return ts; }
};

const StateDiffDisplay = ({ before, after }) => {
  const allKeys = Array.from(new Set([
    ...Object.keys(before ?? {}),
    ...Object.keys(after ?? {}),
  ]));
  if (allKeys.length === 0) return null;
  return (
    <div className="mt-1 rounded-lg border border-gray-700/30 bg-[#15161b] divide-y divide-gray-700/20 text-xs">
      {allKeys.map((key) => {
        const oldVal = before?.[key];
        const newVal = after?.[key];
        const isCreate = before === null;
        const isDelete = after === null;
        return (
          <div key={key} className="flex items-center gap-2 px-3 py-2 flex-wrap">
            <span className="text-gray-500 flex-shrink-0">{key}:</span>
            {isCreate ? (
              <span className="bg-green-950/60 text-green-300 px-1.5 py-0.5 rounded">{String(newVal ?? '')}</span>
            ) : isDelete ? (
              <span className="bg-red-950/60 text-red-300 px-1.5 py-0.5 rounded line-through">{String(oldVal ?? '')}</span>
            ) : (
              <>
                <span className="bg-red-950/60 text-red-300 px-1.5 py-0.5 rounded line-through">{String(oldVal ?? '')}</span>
                <span className="text-gray-600 flex-shrink-0">→</span>
                <span className="bg-green-950/60 text-green-300 px-1.5 py-0.5 rounded">{String(newVal ?? '')}</span>
              </>
            )}
          </div>
        );
      })}
    </div>
  );
};

const ActivityLogModal = ({ dashboardId, dashboardName, onClose }) => {
  const [logs, setLogs] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [filterChip, setFilterChip] = useState('');
  const [expandedIds, setExpandedIds] = useState(new Set());

  useEffect(() => {
    if (!dashboardId) return;
    let alive = true;
    setLoading(true);
    setError('');
    authenticatedFetchJson(`${API_BASE_URL}/dashboards/${dashboardId}/logs`, { method: 'GET' })
      .then((data) => {
        if (!alive) return;
        setLogs(Array.isArray(data?.logs) ? data.logs : []);
      })
      .catch((err) => { if (alive) setError(err.message || 'Failed to load activity log'); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [dashboardId]);

  const filtered = filterChip
    ? logs.filter((l) => l.action?.startsWith(filterChip))
    : logs;

  const toggleExpand = (id) => setExpandedIds((prev) => {
    const next = new Set(prev);
    next.has(id) ? next.delete(id) : next.add(id);
    return next;
  });

  return (
    <div className="fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/60 backdrop-blur-sm" onClick={onClose}>
      <div
        className="bg-[#1C1D23] border border-gray-700/60 rounded-xl shadow-2xl w-full max-w-xl max-h-[80vh] flex flex-col sm:mx-4"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-5 py-4 border-b border-gray-700/50 flex-shrink-0">
          <div className="flex items-center gap-3">
            <div className="p-1.5 rounded-lg bg-[#8E51FF]/10">
              <History className="w-4 h-4 text-[#8E51FF]" />
            </div>
            <div>
              <h2 className="text-sm font-semibold text-gray-100">Activity Log</h2>
              {dashboardName && <p className="text-xs text-gray-500 truncate max-w-[220px]">{dashboardName}</p>}
            </div>
          </div>
          <button onClick={onClose} className="text-gray-500 hover:text-gray-300 transition-colors p-1">
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Filter chips */}
        <div className="px-5 py-2.5 border-b border-gray-700/30 flex items-center gap-1.5 flex-wrap flex-shrink-0">
          {DASH_FILTER_CHIPS.map(({ value, label }) => (
            <button
              key={value}
              onClick={() => setFilterChip(value)}
              className={`px-2.5 py-1 rounded-md text-xs font-medium border transition-colors ${
                filterChip === value
                  ? 'bg-[#8E51FF]/20 border-[#8E51FF]/50 text-[#8E51FF]'
                  : 'border-gray-700/50 text-gray-400 hover:border-gray-600 hover:text-gray-300'
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-5 py-4 min-h-0">
          {loading && (
            <div className="flex items-center justify-center py-12 text-gray-500 text-sm gap-2">
              <Clock className="w-4 h-4 animate-spin" />
              Loading activity…
            </div>
          )}
          {!loading && error && (
            <div className="flex items-center justify-center py-12 text-red-400 text-sm text-center">{error}</div>
          )}
          {!loading && !error && filtered.length === 0 && (
            <div className="flex flex-col items-center justify-center py-12 gap-2 text-gray-500">
              <Clock className="w-8 h-8 text-gray-600" />
              <span className="text-sm">No activity yet</span>
            </div>
          )}
          {!loading && !error && filtered.length > 0 && (
            <div className="relative">
              <div className="absolute left-3 top-2 bottom-2 w-px bg-gray-700/50" />
              <div className="space-y-4 pl-8">
                {filtered.map((log) => {
                  const colors = DASH_ACTION_COLORS[log.action] ?? { dot: 'bg-gray-400', badge: 'bg-gray-700/40 border-gray-600/50 text-gray-400' };
                  const isExpanded = expandedIds.has(log.id);
                  const hasDiff = log.before_state !== undefined || log.after_state !== undefined;
                  return (
                    <div key={log.id} className="relative">
                      <div className={`absolute -left-5 top-1.5 w-2 h-2 rounded-full ${colors.dot} ring-2 ring-[#1C1D23]`} />
                      <div className="flex flex-col gap-1">
                        <div className="flex items-start justify-between gap-2">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span className={`inline-flex items-center px-2 py-0.5 rounded border text-xs font-medium ${colors.badge}`}>
                              {log.action_label ?? log.action}
                            </span>
                            {log.triggered_by === 'ai' && (
                              <span className="inline-flex items-center px-1.5 py-0.5 rounded border text-xs font-medium bg-[#8E51FF]/10 border-[#8E51FF]/40 text-[#8E51FF]">
                                AI
                              </span>
                            )}
                          </div>
                          <span className="text-xs text-gray-500 whitespace-nowrap shrink-0">{fmtTs(log.created_at)}</span>
                        </div>
                        {log.triggered_by === 'ai' && log.prompt && (
                          <p className="text-xs text-gray-500 italic truncate max-w-xs">"{log.prompt}"</p>
                        )}
                        {hasDiff && (
                          <button
                            onClick={() => toggleExpand(log.id)}
                            className="flex items-center gap-1 text-xs text-gray-500 hover:text-gray-400 transition-colors w-fit"
                          >
                            <ChevronRight className={`w-3 h-3 transition-transform ${isExpanded ? 'rotate-90' : ''}`} />
                            {isExpanded ? 'Hide details' : 'View details'}
                          </button>
                        )}
                        {isExpanded && (
                          <StateDiffDisplay before={log.before_state} after={log.after_state} />
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>

        {/* Footer */}
        {!loading && !error && logs.length > 0 && (
          <div className="px-5 py-2.5 border-t border-gray-700/30 text-xs text-gray-500 flex-shrink-0">
            {filtered.length} {filtered.length === 1 ? 'entry' : 'entries'}
          </div>
        )}
      </div>
    </div>
  );
};

// Utility function to clean up localStorage
const cleanupOldDashboardHistory = () => {
  try {
    const lastDashboardInfo = localStorage.getItem('lastSelectedDashboard');
    if (lastDashboardInfo) {
      const { timestamp } = JSON.parse(lastDashboardInfo);
      // Remove if older than 30 days
      if (Date.now() - timestamp > 30 * 24 * 60 * 60 * 1000) {
        localStorage.removeItem('lastSelectedDashboard');
      }
    }
  } catch (error) {
    console.error('DashboardPage: Error cleaning up localStorage:', error);
    localStorage.removeItem('lastSelectedDashboard');
  }
};

const SuperadminOverview = () => {
  const [adminData, setAdminData] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    const fetchAdminData = async () => {
      try {
        setIsLoading(true);
        const response = await fetch(`${API_BASE_URL}/admin/overview`, {
          credentials: 'include',
          headers: {
            'Content-Type': 'application/json',
            ...getAuthHeader(),
          },
        });
        if (!response.ok) throw new Error(`Failed to fetch admin data: ${response.status}`);
        const data = await response.json();
        setAdminData(data);
      } catch (err) {
        console.error('SuperadminOverview: Failed to fetch data:', err);
        setError(err.message);
      } finally {
        setIsLoading(false);
      }
    };
    fetchAdminData();
  }, []);

  if (isLoading) {
    return (
      <div className="p-6 space-y-6">
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          {[1, 2, 3].map((i) => (
            <div key={i} className="bg-white rounded-xl shadow-sm p-5 border border-gray-100 animate-pulse">
              <div className="h-4 bg-gray-200 rounded w-1/3 mb-4" />
              <div className="h-8 bg-gray-200 rounded w-1/2" />
            </div>
          ))}
        </div>
      </div>
    );
  }

  if (error || !adminData) {
    return (
      <div className="p-6">
        <div className="bg-white rounded-xl shadow-sm p-8 border border-gray-100 text-center">
          <div className="text-gray-500 text-sm">
            {error ? `Unable to load admin overview: ${error}` : 'No admin data available.'}
          </div>
          <p className="text-gray-400 text-xs mt-2">
            Ensure the backend provides a GET /admin/overview endpoint.
          </p>
        </div>
      </div>
    );
  }

  const d = adminData;
  return (
    <div className="p-6 space-y-6">
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <div className="bg-white rounded-xl shadow-sm p-5 border border-gray-100">
          <div className="text-sm font-medium text-gray-500">Total Users</div>
          <div className="mt-2 text-3xl font-bold text-gray-900">
            {(d.totalUsers || 0).toLocaleString()}
          </div>
          <div className="mt-3 h-1.5 rounded-full bg-gray-100 overflow-hidden">
            <div className="h-full w-3/4 bg-gradient-to-r from-purple-500 to-indigo-500" />
          </div>
        </div>
        <div className="bg-white rounded-xl shadow-sm p-5 border border-gray-100">
          <div className="text-sm font-medium text-gray-500">Total Companies</div>
          <div className="mt-2 text-3xl font-bold text-gray-900">
            {(d.totalCompanies || 0).toLocaleString()}
          </div>
          <div className="mt-3 h-1.5 rounded-full bg-gray-100 overflow-hidden">
            <div className="h-full w-2/3 bg-gradient-to-r from-emerald-500 to-teal-500" />
          </div>
        </div>
        <div className="bg-white rounded-xl shadow-sm p-5 border border-gray-100">
          <div className="text-sm font-medium text-gray-500">Total Prompts Used</div>
          <div className="mt-2 text-3xl font-bold text-gray-900">
            {(d.totalPromptsUsed || 0).toLocaleString()}
          </div>
          <div className="mt-3 h-1.5 rounded-full bg-gray-100 overflow-hidden">
            <div className="h-full w-4/5 bg-gradient-to-r from-sky-500 to-blue-600" />
          </div>
        </div>
      </div>

      {Array.isArray(d.companies) && d.companies.length > 0 && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="bg-white rounded-xl shadow-sm p-5 border border-gray-100">
            <div className="text-sm font-medium text-gray-500 mb-4">Users by company</div>
            <div className="space-y-3">
              {d.companies.map((c) => (
                <div key={c.name}>
                  <div className="flex justify-between text-xs text-gray-500 mb-1">
                    <span>{c.name}</span>
                    <span>{c.users} users</span>
                  </div>
                  <div className="h-1.5 rounded-full bg-gray-100 overflow-hidden">
                    <div
                      className="h-full bg-gradient-to-r from-emerald-500 to-teal-500"
                      style={{ width: `${(c.users / (d.totalUsers || 1)) * 100}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>
          </div>
          <div className="bg-white rounded-xl shadow-sm p-5 border border-gray-100">
            <div className="text-sm font-medium text-gray-500 mb-4">Prompts by company</div>
            <div className="space-y-3">
              {d.companies.map((c) => (
                <div key={c.name}>
                  <div className="flex justify-between text-xs text-gray-500 mb-1">
                    <span>{c.name}</span>
                    <span>{(c.prompts || 0).toLocaleString()} prompts</span>
                  </div>
                  <div className="h-1.5 rounded-full bg-gray-100 overflow-hidden">
                    <div
                      className="h-full bg-gradient-to-r from-purple-500 to-indigo-500"
                      style={{ width: `${(c.prompts / (d.totalPromptsUsed || 1)) * 100}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

const DashboardPage = () => {
  const { t } = useLanguage();
  const { user } = useAuth();
  const { dashboardId } = useParams();
  const roles = Array.isArray(user?.roles) ? user.roles : [];
  const isSuperadmin = roles.some(
    (r) => String(r || '').trim().toLowerCase() === 'superadmin'
  );
  const workspaceAvatarUrl = user?.company_avatar_url || user?.companyAvatarUrl || user?.avatar || '';
  const navigate = useNavigate();
  const location = useLocation();
  const context = useOutletContext();
  const { activeConnectionId, setActiveConnectionId, onSidebarToggle } = context || {};
  const { isAIThinking } = useAIThinking();
  const { getWidgetAlertState } = useAlert();
  // Fetch all alerts; backend returns alerts keyed by chart_id
  const { data: alertsData } = useGetAlertsQuery();
  const [showCreateAlertModal, setShowCreateAlertModal] = useState(false);
  const [selectedWidgetForAlert, setSelectedWidgetForAlert] = useState(null);
  const [isShareModalOpen, setIsShareModalOpen] = useState(false);
  const [isActivityLogOpen, setIsActivityLogOpen] = useState(false);
  const [showScheduleEmailModal, setShowScheduleEmailModal] = useState(false);
  
  // Get selectedDashboardId from route params or context
  const selectedDashboardId = dashboardId ? parseInt(dashboardId) : null;
  
  // Dashboard state - Move all useState declarations to the top
  const [currentDashboard, setCurrentDashboard] = useState(null);
  const [dashboardTitle, setDashboardTitle] = useState('My Dashboard');
  const [isEditingTitle, setIsEditingTitle] = useState(false);
  const [tempTitle, setTempTitle] = useState('');
  const [isEditMode, setIsEditMode] = useState(false);
  const [selectedWidget, setSelectedWidget] = useState(null);
  const [showConfigPanel, setShowConfigPanel] = useState(false);
  const [showAdvancedConfig, setShowAdvancedConfig] = useState(false);
  const [notification, setNotification] = useState(null);
  const [showAIChat, setShowAIChat] = useState(true);
  const [isAIChatCollapsed, setIsAIChatCollapsed] = useState(false);
  const [isMoreMenuOpen, setIsMoreMenuOpen] = useState(false);
  const [showDashboardRefreshSubmenu, setShowDashboardRefreshSubmenu] = useState(false);
  const moreMenuRef = useRef(null);
  const dashboardRefreshSubmenuRef = useRef(null);
  const [aiChatPrefilledMessage, setAiChatPrefilledMessage] = useState('');
  const [showAISummary, setShowAISummary] = useState(false);
  const [aiSummaries, setAiSummaries] = useState([]);
  const [isLoadingSummary, setIsLoadingSummary] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [refreshProgress, setRefreshProgress] = useState(null);
  const [refreshStatusText, setRefreshStatusText] = useState('');
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [dashboardRefreshSettings, setDashboardRefreshSettings] = useState(null);
  const [isDownloadingPdf, setIsDownloadingPdf] = useState(false);
  const downloadDashboardPdfRef = useRef(null);
  const [visibleRoles,setVisibleRoles] = useState([]);

  //permission state
  const userPermission = currentDashboard?.current_user_permission || 'view';
  const canDelete = userPermission === 'delete';
  const canEdit = userPermission === 'edit' || userPermission === 'delete';
  const isViewOnly = userPermission === 'view';
  
  // Widget state
  const [widgets, setWidgets] = useState({});
  const widgetConnectionIds = useMemo(() => {
    return Object.values(widgets).map(
      (w) => w?.chart?.connection_id || w?.connection_id || currentDashboard?.connection_id,
    );
  }, [widgets, currentDashboard?.connection_id]);
  const { healthByConnectionId } = useConnectionHealthMap(widgetConnectionIds);
  const [widgetChartTypes, setWidgetChartTypes] = useState({});
  const [editingChart, setEditingChart] = useState(null);
  const [hasUnsavedChanges, setHasUnsavedChanges] = useState(false);
  const [chartUpdateCounter, setChartUpdateCounter] = useState(0);
  const [positionsModified, setPositionsModified] = useState(false);
  const [isLayoutReady, setIsLayoutReady] = useState(false);
  const [showUnsavedChangesModal, setShowUnsavedChangesModal] = useState(false);
  const [pendingNavigation, setPendingNavigation] = useState(null);
  const [isSaving, setIsSaving] = useState(false);
  const isInitialLoadRef = useRef(true);
  // Dashboard tags state
  const [dashboardTags, setDashboardTags] = useState([]);
  const [isTagDropdownOpen, setIsTagDropdownOpen] = useState(false);
  const [newTagInput, setNewTagInput] = useState('');
  const [availableRoles, setAvailableRoles] = useState([]);
  // Grid system state - react-grid-layout configuration
  const [gridConfig, setGridConfig] = useState({
    columns: 12,
    rowHeight: 100,
    margin: [16, 16],
    containerPadding: [16, 16]
  });

  // Layout templates for different dashboard types
  const layoutTemplates = {
    default: {
      name: 'Grid',
      description: 'Standard 12-column grid layout',
      columns: 12,
      rowHeight: 100,
      margin: [16, 16],
      containerPadding: [16, 16],
      widgetSizes: {
        small: { w: 3, h: 2 },
        medium: { w: 4, h: 3 },
        large: { w: 6, h: 4 },
        xlarge: { w: 9, h: 4 }
      }
    },
    compact: {
      name: 'Compact Layout',
      description: 'Dense layout for more widgets',
      columns: 16,
      rowHeight: 80,
      margin: [12, 12],
      containerPadding: [12, 12],
      widgetSizes: {
        small: { w: 3, h: 2 },
        medium: { w: 4, h: 3 },
        large: { w: 8, h: 4 },
        xlarge: { w: 12, h: 4 }
      }
    },
    wide: {
      name: 'Wide Layout',
      description: 'Wide layout for better chart visibility',
      columns: 8,
      rowHeight: 120,
      margin: [20, 20],
      containerPadding: [20, 20],
      widgetSizes: {
        small: { w: 2, h: 2 },
        medium: { w: 3, h: 3 },
        large: { w: 4, h: 4 },
        xlarge: { w: 6, h: 4 }
      }
    }
  };

  // Current layout template - default to grid layout
  const [currentLayout, setCurrentLayout] = useState('default');
  
  // Quick arrange selection - default to grid
  const [quickArrangeSelection, setQuickArrangeSelection] = useState('grid');

  // Suggested tags (merged with any existing dashboard tags)
  const availableTags = useMemo(() => {
    return Array.isArray(availableRoles) ? availableRoles : [];
  }, [availableRoles]);

  const toggleTagSelection = (tag) => {
    setDashboardTags((prev) => {
      if (!prev) return [tag];
      if (prev.includes(tag)) {
        return prev.filter((t) => t !== tag);
      }
      return [...prev, tag];
    });
    setHasUnsavedChanges(true);
  };

  const handleAddNewTag = async () => {
    if (!currentDashboard || !currentDashboard.id) return;
    const trimmed = newTagInput.trim();
    if (!trimmed) return;
    const updatedTags = (()=>{
      const prev = dashboardTags || [];
      if (prev.includes(trimmed)) return prev;
      return [...prev, trimmed];
    })();
    setDashboardTags(updatedTags);
    setNewTagInput('');
    setHasUnsavedChanges(true);
    const savedId = currentDashboard.id;
    await authenticatedFetchJson(`${API_BASE_URL}/dashboards/${savedId}/permissions`, {
      method:'PUT',
      body: JSON.stringify({
        visible_roles:updatedTags
      })
    });
  };

  // Clean up old localStorage entries on component mount
  useEffect(() => {
    cleanupOldDashboardHistory();
    
    // Cleanup timeout on unmount
    return () => {
      if (layoutInitTimeout.current) {
        clearTimeout(layoutInitTimeout.current);
      }
    };
  }, []);

  // Update temp title when dashboard title changes
  useEffect(() => {
    setTempTitle(dashboardTitle);
  }, [dashboardTitle]);

  // Close tag dropdown when clicking outside
  useEffect(() => {
    const handleClickOutside = (event) => {
      const insideFirst = tagDropdownRef.current && tagDropdownRef.current.contains(event.target);
      const insideSecond = tagDropdownRef2.current && tagDropdownRef2.current.contains(event.target);
      if (!insideFirst && !insideSecond) {
        setIsTagDropdownOpen(false);
      }
    };

    if (isTagDropdownOpen) {
      document.addEventListener('mousedown', handleClickOutside);
    }

    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, [isTagDropdownOpen]);

  // Close Auto Refresh submenu when clicking outside
  useEffect(() => {
    const handleClickOutside = (event) => {
      if (
        dashboardRefreshSubmenuRef.current &&
        !dashboardRefreshSubmenuRef.current.contains(event.target)
      ) {
        setShowDashboardRefreshSubmenu(false);
      }
    };

    if (showDashboardRefreshSubmenu) {
      document.addEventListener('mousedown', handleClickOutside);
      document.addEventListener('touchstart', handleClickOutside);
    }

    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('touchstart', handleClickOutside);
    };
  }, [showDashboardRefreshSubmenu]);

  // Function to apply a quick layout pattern with horizontal-first approach
  const applyQuickLayout = (pattern) => {
    const existingWidgets = Object.values(widgets);
    if (existingWidgets.length === 0) return;
    
    const template = layoutTemplates[currentLayout];
    const repositionedWidgets = {};
    const widgetWidth = template.widgetSizes.medium.w;
    const widgetHeight = template.widgetSizes.medium.h;
    
    switch (pattern) {
      case 'grid':
        // Arrange widgets in a horizontal-first grid pattern
        existingWidgets.forEach((widget, index) => {
          const widgetsPerRow = Math.floor(template.columns / widgetWidth);
          const row = Math.floor(index / widgetsPerRow);
          const col = index % widgetsPerRow;
          
          repositionedWidgets[widget.id] = {
            ...widget,
            position: {
              x: col * widgetWidth,
              y: row * widgetHeight
            },
            size: { width: widgetWidth, height: widgetHeight }
          };
        });
        break;
        
      case 'rows':
        // Arrange widgets in horizontal rows (fill row first, then next row)
        existingWidgets.forEach((widget, index) => {
          const widgetsPerRow = Math.floor(template.columns / widgetWidth);
          const row = Math.floor(index / widgetsPerRow);
          const col = index % widgetsPerRow;
          
          repositionedWidgets[widget.id] = {
            ...widget,
            position: {
              x: col * widgetWidth,
              y: row * widgetHeight
            },
            size: { width: widgetWidth, height: widgetHeight }
          };
        });
        break;
        
      case 'columns':
        // Arrange widgets in columns
        existingWidgets.forEach((widget, index) => {
          repositionedWidgets[widget.id] = {
            ...widget,
            position: {
              x: index * (template.widgetSizes.medium.width + template.gap) + template.gap,
              y: template.gap
            },
            size: template.widgetSizes.medium
          };
        });
        break;
        
      default:
        // Use grid layout as default
        return applyQuickLayout('grid');
    }
    
    setWidgets(repositionedWidgets);
    
    // Save positions after applying layout
    setTimeout(() => {
      if (currentDashboard && currentDashboard.id) {
        try {
          // Convert current widgets to dashboard format with positions
          const updatedWidgets = Object.values(repositionedWidgets).map(widget => {
            const chartType = widgetChartTypes[widget.id] || widget.chart?.chart_type || 'bar';
            const widgetType = ['metric', 'gauge'].includes(String(chartType).toLowerCase()) ? 'metric' : 'chart';
            return ({
            id: widget.id,
            chart_id: widget.chart?.id,
            widget_type: widgetType,
            title: widget.title,
            position_x: widget.position.x, // Use direct grid position (react-grid-layout already provides grid units)
            position_y: widget.position.y,
            width: widget.size.width, // Use direct grid units (react-grid-layout already provides grid units)
            height: widget.size.height,
            z_index: widget.zIndex,
            widget_config: {
              chart_type: chartType,
              size_preset: widget.sizePreset,
              show_legend: true
            }
          })});
          
          const dashboardUpdateRequest = {
            id: currentDashboard.id,
            dashboard: {
              name: currentDashboard.name,
              description: currentDashboard.description || '',
              layout_config: currentDashboard.layout_config || {
                template: currentLayout,
                grid: `${template.columns}-column`,
                breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
              },
              widgets: updatedWidgets
            }
          };
          
          updateDashboard(dashboardUpdateRequest).unwrap();
        } catch (error) {
          console.error('Failed to save widget positions:', error);
        }
      }
    }, 500);
  };


  // Function to save widget positions to dashboard
  const saveWidgetPositions = async () => {
    if (!currentDashboard || !currentDashboard.id) {
      console.error('Cannot save: No current dashboard or dashboard ID', { currentDashboard });
      setNotification({
        type: 'error',
        message: 'Cannot save dashboard - no valid dashboard ID found'
      });
      setTimeout(() => setNotification(null), 3000);
      return;
    }
    
    try {
      // Convert current widgets to dashboard format with positions
      const updatedWidgets = Object.values(widgets).map(widget => {
        const chartType = widgetChartTypes[widget.id] || widget.chart?.chart_type || 'bar';
        const widgetType = ['metric', 'gauge'].includes(String(chartType).toLowerCase()) ? 'metric' : 'chart';
        console.log('💾 Saving widget:', { 
          widgetId: widget.id, 
          chartType, 
          fromWidgetChartTypes: widgetChartTypes[widget.id],
          fromWidgetChart: widget.chart?.chart_type 
        });
        
        return {
          id: widget.id,
          chart_id: widget.chart?.id,
          widget_type: widgetType,
          title: widget.title,
          position_x: widget.position.x,
          position_y: widget.position.y,
          width: widget.size.width, // react-grid-layout uses grid units directly
          height: widget.size.height, // react-grid-layout uses grid units directly
          z_index: widget.zIndex,
          widget_config: {
            chart_type: chartType,
            size_preset: widget.sizePreset,
            show_legend: true
          }
        };
      });
      
      const dashboardUpdateRequest = {
        id: currentDashboard.id,
        dashboard: {
          name: currentDashboard.name,
          description: currentDashboard.description || '',
          layout_config: currentDashboard.layout_config || {
            template: currentLayout,
            grid: `${layoutTemplates[currentLayout].columns}-column`,
            breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
          },
          widgets: updatedWidgets
        }
      };
      
      await updateDashboard(dashboardUpdateRequest).unwrap();
      
      // Reset positions modified flag after successful save
      setPositionsModified(false);
      setHasUnsavedChanges(false);
    } catch (error) {
      console.error('Failed to save widget positions:', error);
    }
  };


  // Layout template change handler - DISABLED
  // No automatic layout changes - only load saved data
  const handleLayoutTemplateChange = async (newLayout) => {
    // Disabled - no automatic layout changes
  };

  // Unified save function for dashboard (used by both manual save and unsaved changes modal)
  const performSaveDashboard = async () => {
    if (!currentDashboard || !currentDashboard.id) {
      console.error('Cannot save: No current dashboard or dashboard ID', { currentDashboard });
      setNotification({
        type: 'error',
        message: 'Cannot save dashboard - no valid dashboard ID found'
      });
      setTimeout(() => setNotification(null), 3000);
      return false;
    }

    try {
      setIsSaving(true);
      
      // Convert current widgets to dashboard format with positions
      const updatedWidgets = Object.values(widgets).map(widget => {
        const chartType = widgetChartTypes[widget.id] || widget.chart?.chart_type || 'bar';
        const widgetType = ['metric', 'gauge'].includes(String(chartType).toLowerCase()) ? 'metric' : 'chart';
        
        return {
          id: widget.id,
          chart_id: widget.chart?.id,
          widget_type: widgetType,
          title: widget.title,
          position_x: widget.position.x,
          position_y: widget.position.y,
          width: widget.size.width,
          height: widget.size.height,
          z_index: widget.zIndex,
          widget_config: {
            chart_type: chartType,
            size_preset: widget.sizePreset,
            show_legend: true,
            chart_data: widget.chart?.chart_data || widget.chart || null,
            ...(widget.widget_config?.x_axis_label && { x_axis_label: widget.widget_config.x_axis_label }),
            ...(widget.widget_config?.y_axis_label && { y_axis_label: widget.widget_config.y_axis_label })
          }
        };
      });

      const dashboardData = {
        dashboard_id: currentDashboard.id,
        name: dashboardTitle || currentDashboard.name,
        description: currentDashboard.description || '',
        layout_config: currentDashboard.layout_config || {
          template: currentLayout,
          grid: `${layoutTemplates[currentLayout].columns}-column`,
          breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
        },
        widgets: updatedWidgets
      };

      const result = await saveDashboard(dashboardData).unwrap();

      //new endpoint for put roles
      const savedId = result.dashboard_id || currentDashboard.id;
      
      // Update widgetChartTypes with new widget IDs from the response
      if (result.widgets && result.widgets.length > 0) {
        const newChartTypes = {};
        result.widgets.forEach((widget) => {
          if (widget.widget_config?.chart_type) {
            newChartTypes[widget.id] = widget.widget_config.chart_type;
          }
        });
        setWidgetChartTypes(newChartTypes);
      }
      
      handleSaveDashboard(result);
      setPositionsModified(false);
      setHasUnsavedChanges(false);
      
      setNotification({
        type: 'success',
        message: 'Dashboard saved successfully!'
      });
      setTimeout(() => setNotification(null), 3000);
      
      return true;
    } catch (error) {
      console.error('Failed to save dashboard:', error);
      const detail = error?.data?.detail || error?.detail || error?.message || '';
      const isPermissionError = String(detail).toLowerCase().includes('insufficient permissions');
      setNotification({
        type: 'error',
        message: isPermissionError ? (detail || "You don't have permission to save this dashboard.") : 'Failed to save dashboard. Please try again.'
      });
      setTimeout(() => setNotification(null), 3000);
      return false;
    } finally {
      setIsSaving(false);
    }
  };

  // Track previous location to detect navigation attempts
  const previousLocationRef = useRef(location.pathname);
  const pendingNavigationRef = useRef(null);
  const isNavigatingRef = useRef(false);
  const blockedPathRef = useRef(null);
  const lastDashboardIdRef = useRef(null);

  // Update location ref when dashboard changes
  useEffect(() => {
    if (currentDashboard?.id) {
      const currentPath = `/dashboard/${currentDashboard.id}`;
      const dashboardId = currentDashboard.id;
      
      // Only reset if this is actually a different dashboard
      if (lastDashboardIdRef.current !== dashboardId) {
        // Reset unsaved changes tracking when switching to a different dashboard
        setHasUnsavedChanges(false);
        setPositionsModified(false);
        lastDashboardIdRef.current = dashboardId;
      }
      
      // Always update location ref to match current path
      previousLocationRef.current = currentPath;
    }
  }, [currentDashboard?.id]);

  // Check if navigation should be blocked
  const shouldBlockNavigation = useCallback((currentPath, targetPath) => {
    if (!hasUnsavedChanges) return false;
    
    // Extract dashboard IDs from paths
    const currentDashboardMatch = currentPath.match(/^\/dashboard(?:\/(\d+))?$/);
    const targetDashboardMatch = targetPath.match(/^\/dashboard(?:\/(\d+))?$/);
    
    const currentDashboardId = currentDashboardMatch ? currentDashboardMatch[1] : null;
    const targetDashboardId = targetDashboardMatch ? targetDashboardMatch[1] : null;
    
    // Don't block if navigating to the same dashboard (e.g., /dashboard -> /dashboard/739)
    if (currentDashboardId === null && targetDashboardId && 
        parseInt(targetDashboardId) === lastDashboardIdRef.current) {
      return false;
    }
    
    // Don't block if navigating within the same dashboard
    if (currentDashboardId && targetDashboardId && currentDashboardId === targetDashboardId) {
      return false;
    }
    
    // Block if leaving dashboard route entirely
    if (currentPath.startsWith('/dashboard') && !targetPath.startsWith('/dashboard')) {
      return true;
    }
    
    // Block if switching to a different dashboard
    if (currentDashboardId && targetDashboardId && currentDashboardId !== targetDashboardId) {
      return true;
    }
    
    return false;
  }, [hasUnsavedChanges]);

  // Intercept location changes to detect navigation attempts
  useEffect(() => {
    const currentPath = location.pathname;
    const previousPath = previousLocationRef.current;

    // Skip if paths are the same
    if (currentPath === previousPath) {
      return;
    }

    // Skip if we're already handling a navigation (to prevent loops)
    if (isNavigatingRef.current) {
      previousLocationRef.current = currentPath;
      isNavigatingRef.current = false;
      // When navigation completes, ensure unsaved changes are cleared if we're on a new dashboard
      const currentDashboardMatch = currentPath.match(/^\/dashboard(?:\/(\d+))?$/);
      const currentDashboardId = currentDashboardMatch ? currentDashboardMatch[1] : null;
      if (currentDashboardId && parseInt(currentDashboardId) !== lastDashboardIdRef.current) {
        setHasUnsavedChanges(false);
        setPositionsModified(false);
      }
      return;
    }

    // Check if this navigation should be blocked
    if (shouldBlockNavigation(previousPath, currentPath)) {
      // Store the target path we're blocking
      blockedPathRef.current = currentPath;
      
      // Show modal immediately without reverting navigation first
      // This way the dashboard state isn't affected until user makes a choice
      setShowUnsavedChangesModal(true);
      
      // Store what to do when user chooses to discard
      pendingNavigationRef.current = () => {
        // Clear unsaved changes and let navigation proceed (it already happened)
        setHasUnsavedChanges(false);
        setPositionsModified(false);
        blockedPathRef.current = null;
        // Navigation already happened, just update refs
        previousLocationRef.current = currentPath;
      };
      
      // Revert navigation AFTER showing modal (so dashboard isn't affected by revert)
      // Use a small delay to let modal render first
      setTimeout(() => {
        isNavigatingRef.current = true;
        navigate(previousPath, { replace: true });
        previousLocationRef.current = previousPath;
      }, 0);
    } else {
      // Navigation allowed, update previous location
      previousLocationRef.current = currentPath;
      
      // If navigating to a different dashboard, clear unsaved changes
      const currentDashboardMatch = currentPath.match(/^\/dashboard(?:\/(\d+))?$/);
      const previousDashboardMatch = previousPath.match(/^\/dashboard(?:\/(\d+))?$/);
      const currentDashboardId = currentDashboardMatch ? currentDashboardMatch[1] : null;
      const previousDashboardId = previousDashboardMatch ? previousDashboardMatch[1] : null;
      
      if (currentDashboardId && previousDashboardId && currentDashboardId !== previousDashboardId) {
        // Switching to a different dashboard - clear unsaved changes
        setHasUnsavedChanges(false);
        setPositionsModified(false);
      }
    }
  }, [location.pathname, shouldBlockNavigation, navigate]);

  // Reset navigation flag and update location when modal closes or dashboard changes
  useEffect(() => {
    if (!showUnsavedChangesModal) {
      // Update previous location to current location when modal closes
      previousLocationRef.current = location.pathname;
    }
  }, [showUnsavedChangesModal, location.pathname]);

  // Handlers for unsaved changes modal
  const handleSaveAndLeave = async () => {
    const saved = await performSaveDashboard();
    if (saved) {
      // Get the target path before clearing refs
      const targetPath = blockedPathRef.current;
      
      // Clear all state BEFORE navigation
      setHasUnsavedChanges(false);
      setPositionsModified(false);
      setShowUnsavedChangesModal(false);
      
      // Update location ref to prevent false blocking on new dashboard
      if (targetPath) {
        previousLocationRef.current = targetPath;
      }
      
      // Clear refs
      const proceed = pendingNavigationRef.current;
      pendingNavigationRef.current = null;
      blockedPathRef.current = null;
      
      // Proceed with navigation
      if (proceed && targetPath) {
        // Small delay to ensure state updates are processed
        setTimeout(() => {
          isNavigatingRef.current = true;
          proceed();
        }, 50);
      }
    }
  };

  const handleDiscardAndLeave = () => {
    // Get the target path before clearing refs
    const targetPath = blockedPathRef.current;
    
    // Close modal first
    setShowUnsavedChangesModal(false);
    
    // Clear all unsaved changes state
    setHasUnsavedChanges(false);
    setPositionsModified(false);
    
    // Clear refs
    const proceed = pendingNavigationRef.current;
    pendingNavigationRef.current = null;
    blockedPathRef.current = null;
    
    // Navigate to the target path (navigation was reverted, so we need to navigate again)
    if (targetPath) {
      isNavigatingRef.current = true;
      previousLocationRef.current = targetPath;
      navigate(targetPath);
    } else if (proceed) {
      // If we have a proceed function, use it
      proceed();
    }
  };

  const handleStayOnPage = () => {
    // User wants to stay on the page - navigation was already reverted
    // Just clear refs and close modal, keep everything as is
    pendingNavigationRef.current = null;
    blockedPathRef.current = null;
    
    // Close the modal
    setShowUnsavedChangesModal(false);
    
    // Reset navigation flag - navigation was already reverted, so we're staying put
    isNavigatingRef.current = false;
    
    // Update location ref to current to prevent re-triggering
    previousLocationRef.current = location.pathname;
    
    // The unsaved changes remain intact - nothing was changed
    // The dashboard state is preserved because navigation was reverted
  };

  // Tag input key down handler
  const handleTagInputKeyDown = (e)=>{
    if(e.key!=='Enter') return;
    e.preventDefault();
    const trimmed = newTagInput.trim();
    if(!trimmed) return;
    const exists = availableTags.some(
      (tag) => tag.toLowerCase() === trimmed.toLowerCase()
    );
    if(!exists){
      setDashboardTags((prev)=>
        prev.includes(trimmed)?prev:
        [...prev, trimmed]
      );
    }
      setNewTagInput('');
      setHasUnsavedChanges(true);
  }
  const filterTags = useMemo(()=>{
    const q = newTagInput.trim().toLowerCase();
    if(!q) return availableTags;
    return availableTags.filter(
      (tag) => tag.toLowerCase().includes(q)
    );
  }, [newTagInput, availableTags]);
  // Save permissions handler

  const handleSavePermissions = async () => {
    if (!currentDashboard || !currentDashboard.id) return;
  
    try {
      const savedId = currentDashboard.id;
      await authenticatedFetchJson(`${API_BASE_URL}/dashboards/${savedId}/permissions`, {
        method: 'PUT',
        body: JSON.stringify({
          visible_roles: dashboardTags,
        }),
      });
  
      setNotification({
        type: 'success',
        message: 'Permissions saved successfully',
      });
      setTimeout(() => setNotification(null), 3000);
      setHasUnsavedChanges(false);
    } catch (error) {
      console.error('Failed to save permissions:', error);
      setNotification({
        type: 'error',
        message: 'Failed to save permissions',
      });
    }
  };

  // Handle browser beforeunload event (closing tab, refreshing page)
  useEffect(() => {
    const handleBeforeUnload = (e) => {
      if (hasUnsavedChanges) {
        e.preventDefault();
        e.returnValue = ''; // Chrome requires returnValue to be set
        return ''; // Some browsers require return value
      }
    };

    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => {
      window.removeEventListener('beforeunload', handleBeforeUnload);
    };
  }, [hasUnsavedChanges]);

  // Listen for new widgets from chat interface
  useEffect(() => {
    const handleNewWidget = (event) => {
      if (event.detail && event.detail.type === 'NEW_WIDGET_FROM_CHAT') {
        handleNewWidgetFromChat(event.detail.widgetData);
        // Refresh the dashboard data to get the latest widgets
        if (currentDashboard) {
          setNotification({
            type: 'info',
            message: 'New chart added! Positioning widgets in grid layout...'
          });
          // Trigger a refresh of the dashboard data
          setTimeout(() => {
            handleRefresh();
            setNotification({
              type: 'success',
              message: 'Chart successfully added to dashboard with proper positioning!'
            });
            setTimeout(() => setNotification(null), 3000);
          }, 1000); // Small delay to ensure backend has processed the save
        }
      }
    };

    window.addEventListener('newWidgetFromChat', handleNewWidget);
    return () => {
      window.removeEventListener('newWidgetFromChat', handleNewWidget);
    };
  }, [currentLayout, widgets, currentDashboard]);
  
  // available roles hook
  useEffect(() => {
    const fetchAvailableRoles = async () => {
      const data = await authenticatedFetchJson(`${API_BASE_URL}/roles`, { method: 'GET' });
      setAvailableRoles(Array.isArray(data?.roles) ? data.roles : []);
    };
    fetchAvailableRoles();
  }, []);

  

  // React Grid Layout state
  const [layouts, setLayouts] = useState({});
  const [breakpoints, setBreakpoints] = useState({
    lg: 1200,
    md: 996,
    sm: 768,
    xs: 480,
    xxs: 0
  });
  const [cols, setCols] = useState({
    lg: 12,
    md: 10,
    sm: 6,
    xs: 4,
    xxs: 2
  });
  
  // API hooks - Only load charts when a dashboard is selected
  const { data: chartsData, isLoading, error, refetch } = useGetChartsQuery(undefined, {
    skip: !selectedDashboardId // Only load charts when a dashboard is selected
  });
  const { data: dashboardsData, isLoading: loadingDashboards, error: dashboardError, refetch: refetchDashboards } = useGetDashboardsQuery();
  const { data: dashboardDetails, isLoading: loadingDashboardDetails, error: dashboardDetailsError, refetch: refetchDashboardDetails } = useGetDashboardByIdQuery(
    selectedDashboardId,
    { skip: !selectedDashboardId }
  );

  // (Debug logging removed)
  const [deleteChart] = useDeleteChartMutation();
  const [updateDashboard] = useUpdateDashboardMutation();
  const [saveDashboard] = useSaveDashboardMutation();
  const [postDashboardCoverPreview] = usePostDashboardCoverPreviewMutation();
  const [updateDashboardCover] = useUpdateDashboardCoverMutation();
  const [pinDashboard] = usePinDashboardMutation();
  const [deleteWidget] = useDeleteWidgetMutation();
  const [refreshChart] = useRefreshChartMutation();
  const [updateChartSchedule] = useUpdateChartScheduleMutation();
  const [triggerChartStatus] = useLazyGetChartByIdQuery();
  const [fetchDashboardRefreshSettings] = useLazyGetDashboardRefreshSettingsQuery();
  const [updateDashboardRefreshInterval] = useUpdateDashboardRefreshIntervalMutation();
  const [updateWidgetRefreshInterval] = useUpdateWidgetRefreshIntervalMutation();

  // Refs - must be declared before handleDashboardChange
  const dashboardRef = useRef(null);
  const gridPreviewRef = useRef(null); // ref to the grid-only area for cover preview capture
  const positionsInitialized = useRef(false);
  const loadingDashboardRef = useRef(false); // prevent re-entrant dashboard loads
  const previousSelectedDashboardIdRef = useRef(null);
  const lastLayoutRef = useRef(null);
  const layoutInitTimeout = useRef(null);
  const inputRef = useRef(null);
  const chartPollingRefs = useRef({});
  const dashboardPollingRef = useRef(null);
  const refreshStreamAbortRef = useRef(null);
  const refreshStreamReaderRef = useRef(null);
  const tagDropdownRef = useRef(null);
  const tagDropdownRef2 = useRef(null);

  // Track fullscreen change (so we react to ESC or browser UI)
  useEffect(() => {
    const handleFullscreenChange = () => {
      setIsFullscreen(!!document.fullscreenElement);
    };

    document.addEventListener('fullscreenchange', handleFullscreenChange);
    return () => {
      document.removeEventListener('fullscreenchange', handleFullscreenChange);
    };
  }, []);

  // Cleanup polling timers on unmount
  useEffect(() => {
    return () => {
      Object.values(chartPollingRefs.current).forEach((timerId) => {
        if (timerId) {
          clearInterval(timerId);
        }
      });
      if (dashboardPollingRef.current) {
        clearInterval(dashboardPollingRef.current);
      }
      if (refreshStreamAbortRef.current) {
        refreshStreamAbortRef.current.abort();
        refreshStreamAbortRef.current = null;
      }
      if (refreshStreamReaderRef.current) {
        try {
          refreshStreamReaderRef.current.cancel();
        } catch (err) {
          console.warn('DashboardPage: Failed to cancel refresh stream reader during cleanup', err);
        }
        refreshStreamReaderRef.current = null;
      }
    };
  }, []);

  // Download dashboard as PDF from backend endpoint
  useEffect(() => {
    const downloadDashboardPdf = async () => {
      if (!currentDashboard || !currentDashboard.id) {
        setNotification({
          type: 'error',
          message: 'No dashboard selected to download.'
        });
        setTimeout(() => setNotification(null), 3000);
        return;
      }

      let slowToastTimer = null;
      try {
        setIsDownloadingPdf(true);
        // Tell the user immediately (API may take time to generate the PDF)
        setNotification({ type: 'info', message: 'Preparing PDF download…' });
        slowToastTimer = setTimeout(() => {
          setNotification({ type: 'info', message: 'Still preparing PDF…' });
        }, 2500);
        
        // Call the backend PDF export endpoint
        const url = `${API_BASE_URL}/dashboards/${currentDashboard.id}/export/pdf`;
        // For blob responses, we need to fetch directly without Content-Type header
        const response = await fetch(url, {
          method: 'GET',
          headers: {
            ...getAuthHeader(),
          },
        });

        if (response.status === 401) {
          // Token expired or invalid. Do not reload — surface session expiry
          // inline so the caller can show a message instead of redirecting.
          localStorage.removeItem('access_token');
          localStorage.removeItem('user');
          const err = new Error('Session expired');
          err.status = 401;
          err.sessionExpired = true;
          throw err;
        }

        if (!response.ok) {
          throw new Error(`Failed to generate PDF: ${response.status} ${response.statusText}`);
        }

        // Get the PDF blob
        const blob = await response.blob();
        
        // Sanitize dashboard name for filename (remove invalid characters)
        const sanitizeFilename = (name) => {
          return name.replace(/[^a-z0-9]/gi, '_').toLowerCase();
        };
        const dashboardName = currentDashboard.name 
          ? sanitizeFilename(currentDashboard.name) 
          : 'dashboard';
        
        // Create a download link
        const blobUrl = window.URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = blobUrl;
        link.download = `${dashboardName}-${currentDashboard.id}.pdf`;
        document.body.appendChild(link);
        link.click();
        
        // Cleanup
        document.body.removeChild(link);
        window.URL.revokeObjectURL(blobUrl);
        
        setNotification({
          type: 'success',
          message: 'Dashboard PDF downloaded successfully!'
        });
        setTimeout(() => setNotification(null), 3000);
      } catch (error) {
        console.error('Error downloading dashboard PDF:', error);
        setNotification({
          type: 'error',
          message: error.message || 'Failed to download dashboard PDF. Please try again.'
        });
        setTimeout(() => setNotification(null), 3000);
      } finally {
        // best-effort cleanup if we timed out into the "still preparing" message
        try { if (slowToastTimer) clearTimeout(slowToastTimer); } catch {}
        setIsDownloadingPdf(false);
      }
    };

    downloadDashboardPdfRef.current = downloadDashboardPdf;
    if (typeof window !== 'undefined') {
      window.downloadDashboardPdf = downloadDashboardPdf;
    }

    return () => {
      if (typeof window !== 'undefined' && window.downloadDashboardPdf === downloadDashboardPdf) {
        delete window.downloadDashboardPdf;
      }
    };
  }, [currentDashboard]);

  // Show skeleton immediately when a new dashboard is clicked from the sidebar
  useEffect(() => {
    if (!selectedDashboardId) return;

    if (previousSelectedDashboardIdRef.current !== selectedDashboardId) {
      previousSelectedDashboardIdRef.current = selectedDashboardId;
      positionsInitialized.current = false;
      loadingDashboardRef.current = false;
      setIsLayoutReady(false);
      setWidgets({});
      setWidgetChartTypes({});
    }
  }, [selectedDashboardId]);

  // Fetch per-dashboard refresh settings whenever the active dashboard changes
  useEffect(() => {
    if (!selectedDashboardId) return;
    fetchDashboardRefreshSettings(selectedDashboardId)
      .then(({ data }) => { if (data) setDashboardRefreshSettings(data); })
      .catch(() => {});
  }, [selectedDashboardId]);

  // Handle dashboard change - defined after all refs and state
  const handleDashboardChange = useCallback((dashboard) => {

    if (!dashboard || !dashboard.id) {
      console.error('DashboardPage: Invalid dashboard object:', dashboard);
      return;
    }
    
    // Guard against overlapping dashboard loads
    loadingDashboardRef.current = true;
    
    // console.log('DashboardPage: Loading dashboard:', dashboard.name, 'Widgets:', dashboard.widgets?.length || 0);
    
    // Create a mutable copy of the dashboard (RTK Query returns immutable objects)
    const mutableDashboard = {
      ...dashboard,
      widgets: dashboard.widgets ? [...dashboard.widgets] : []
    };
    setVisibleRoles(Array.isArray(dashboard.visible_roles) ? dashboard.visible_roles : []);
    setCurrentDashboard(mutableDashboard);
    setDashboardTitle(dashboard.name);
    setVisibleRoles(Array.isArray(dashboard.visible_roles)? dashboard.visible_roles : []);
    // Initialize dashboard tags from layout_config if present
    if (dashboard.visible_roles && Array.isArray(dashboard.visible_roles)) {
      setDashboardTags(dashboard.visible_roles);
    } else {
      setDashboardTags([]);
    }

    recordView({
      type: 'dashboard',
      id: dashboard.id,
      name: dashboard.name,
    });
    
    // Reset unsaved changes when loading a new dashboard
    setHasUnsavedChanges(false);
    setPositionsModified(false);
    
    // Store last selected dashboard in localStorage
    try {
      const dashboardInfo = {
        id: dashboard.id,
        name: dashboard.name,
        timestamp: Date.now()
      };
      localStorage.setItem('lastSelectedDashboard', JSON.stringify(dashboardInfo));
    } catch (error) {
      console.error('DashboardPage: Failed to store last selected dashboard in localStorage:', error);
    }
    // Reset positions initialized flag when switching dashboards
    positionsInitialized.current = false;
    // Set layout as not ready IMMEDIATELY to show skeleton
    setIsLayoutReady(false);
    // Mark as initial load to prevent false unsaved changes during widget initialization
    isInitialLoadRef.current = true;
    
    // Always default to Grid layout
    if (dashboard.layout_config && dashboard.layout_config.template) {
      // Use saved layout template if it exists
      setCurrentLayout(dashboard.layout_config.template);
    } else {
      // Always default to Grid layout
      setCurrentLayout('default');
    }
    
    // Check if it's a premade dashboard - Overview now loads from backend like other dashboards
    // Removed hardcoded createOverviewDashboard() to fix save issues
    
    if (dashboard.name === 'E-Commerce') {
      loadingDashboardRef.current = false;
      createEcommerceDashboard();
      return;
    }
    
    // Clear existing widgets first and ensure skeleton shows
    setWidgets({});
    setIsLayoutReady(false);
    
    // Load widgets from dashboard if they exist - use saved positions exactly as they are
    if (dashboard.widgets && dashboard.widgets.length > 0) {
      const loadedWidgets = {};
      
      dashboard.widgets.forEach((widget, index) => {
        // Use chart data from multiple possible locations
        const chartDataApi = widget.chart_data;
        const chartDataInConfig = widget.widget_config?.chart_data;
        const chartTypeInConfig = widget.widget_config?.chart_type;
        const chartTitleInConfig = widget.title;
        const baseChart = widget.chart || {};
        const primaryChartData = chartDataApi || chartDataInConfig;

        // If chart_data is null, try to find the chart in chartsData using chart_id
        let finalChartData = primaryChartData;
        if (!finalChartData && widget.chart_id && chartsData?.charts) {
          const foundChart = chartsData.charts.find(chart => chart.id === widget.chart_id);
          if (foundChart) {
            finalChartData = foundChart.chart_data; // Use the chart_data from the found chart
          }
        }
        
        const resolvedChartType = finalChartData?.type || chartTypeInConfig || baseChart.chart_type || baseChart.type || 'bar';
        const resolvedChartTitle = chartTitleInConfig || baseChart.title || baseChart.prompt || finalChartData?.title || 'Chart';
        
        // Use saved size or default size - no automatic sizing
        const savedWidth = widget.width || 4;
        const savedHeight = widget.height || 4;
        const savedSizePreset = widget.widget_config?.size_preset || 'medium';
        
        // Create widget with EXACT saved positions - no automatic positioning
        loadedWidgets[widget.id || `widget-${index}`] = {
          id: widget.id || `widget-${index}`,
          chart: {
            ...baseChart,
            id: widget.chart_id || baseChart.id,
            chart_type: resolvedChartType,
            type: resolvedChartType,
            chart_data: finalChartData || baseChart.chart_data || { data: [], x_axis: '', y_axis: '' },
            prompt: resolvedChartTitle,
            title: resolvedChartTitle,
            last_refreshed_at: baseChart.last_refreshed_at ?? null,
            refresh_interval_minutes: baseChart.refresh_interval_minutes ?? widget.widget_config?.refresh_interval_minutes ?? null,
            is_refreshing: baseChart.is_refreshing ?? 0,
            last_refresh_error: baseChart.last_refresh_error ?? null
          },
          position: {
            x: widget.position_x || 0,
            y: widget.position_y || 0
          },
          size: {
            width: savedWidth,
            height: savedHeight
          },
          title: resolvedChartTitle,
          isCustomTitle: true,
          sizePreset: savedSizePreset,
          zIndex: widget.z_index || 1,
          // Also store chart_data at widget root for renderer priority
          chart_data: finalChartData || baseChart.chart_data || undefined,
          // Preserve widget_config so axis labels can be accessed
          widget_config: widget.widget_config || {}
        };
      });
      
      // Set widgets with a delay to ensure skeleton shows first
      setTimeout(() => {
        setWidgets(loadedWidgets);
        
        // Mark layout as ready after widgets are set
        // Use a delay to ensure React Grid Layout has time to initialize
        if (layoutInitTimeout.current) {
          clearTimeout(layoutInitTimeout.current);
        }
        layoutInitTimeout.current = setTimeout(() => {
          setIsLayoutReady(true);
          // Mark initial load as complete after a short delay to allow all widgets to initialize
          setTimeout(() => {
            isInitialLoadRef.current = false;
          }, 500);
          positionsInitialized.current = true;
          loadingDashboardRef.current = false;
        }, 150);
      }, 50);
      
      // Initialize widgetChartTypes with saved chart types from widget_config
      const initialChartTypes = {};
      dashboard.widgets.forEach((widget) => {
        if (widget.widget_config?.chart_type) {
          initialChartTypes[widget.id] = widget.widget_config.chart_type;
        }
      });
      setWidgetChartTypes(initialChartTypes);
    } else {
      // For new dashboards or dashboards with no widgets, don't load any charts
      // This ensures a fresh start
      setWidgets({});
      setWidgetChartTypes({});
      setIsLayoutReady(true);
      loadingDashboardRef.current = false;
      // Mark initial load as complete
      setTimeout(() => {
        isInitialLoadRef.current = false;
      }, 500);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chartsData]);

  // Handle selected dashboard from sidebar - fetch full details
  useEffect(() => {
    // Don't reload dashboard if we're reverting navigation to stay on the same dashboard with unsaved changes
    // But allow loading if the dashboard isn't ready yet
    const isRevertingToSameDashboard = isNavigatingRef.current && 
                                       showUnsavedChangesModal && 
                                       currentDashboard?.id === selectedDashboardId &&
                                       isLayoutReady; // Only prevent if already loaded
    
    if (isRevertingToSameDashboard) {
      return; // Skip reload when reverting to the same already-loaded dashboard
    }
    
    if (!selectedDashboardId || !dashboardDetails || dashboardDetails.id !== selectedDashboardId) {
      return;
    }

    // RTK Query may provide a partial dashboard object before the widgets field
    // is attached. In that case, wait for the next update where widgets exists.
    const hasWidgetsField = Object.prototype.hasOwnProperty.call(dashboardDetails, 'widgets');
    if (!hasWidgetsField) {
      return;
    }

    if (selectedDashboardId && dashboardDetails && dashboardDetails.id === selectedDashboardId) {
      // Only reload if this is actually a different dashboard than the current one
      if (currentDashboard?.id !== selectedDashboardId) {
        // console.log('DashboardPage: Dashboard details loaded:', {
        //   name: dashboardDetails.name,
        //   id: dashboardDetails.id,
        //   widgets: dashboardDetails.widgets,
        //   widgetCount: dashboardDetails.widgets?.length || 0
        // });
        // Use the full dashboard details with widgets and charts
        handleDashboardChange(dashboardDetails);
      } else if (currentDashboard?.id === selectedDashboardId && !isLayoutReady) {
        // If it's the same dashboard but not loaded yet, allow it to load
        // This handles the case where the dashboard is still loading
        if (!loadingDashboardRef.current) {
          handleDashboardChange(dashboardDetails);
        }
      }
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedDashboardId, dashboardDetails, loadingDashboardDetails, isLayoutReady]);

  // (Extra debug logging removed)

  // E-Commerce API hooks - REMOVED (using static data instead)

  // React Grid Layout event handlers
  const handleLayoutChange = (layout, layouts) => {
    setLayouts(layouts);
    
    // Only update positions if edit mode is enabled AND not during initial load
    if (isEditMode && !isInitialLoadRef.current) {
      // Update widget positions based on new layout
      const updatedWidgets = { ...widgets };
      layout.forEach(item => {
        if (updatedWidgets[item.i]) {
          updatedWidgets[item.i] = {
            ...updatedWidgets[item.i],
            position: { x: item.x, y: item.y },
            size: { width: item.w, height: item.h }
          };
        }
      });
      setWidgets(updatedWidgets);
      
      // Mark as having unsaved changes and positions modified
      setHasUnsavedChanges(true);
      setPositionsModified(true);
      
      // Don't auto-save - let user explicitly save when ready
    }
    // When edit mode is disabled, do nothing - positions stay locked
  };

  const handleBreakpointChange = (breakpoint, cols) => {
    setCols(prev => ({ ...prev, [breakpoint]: cols }));
  };

  // Handle edit mode toggle
  const handleEditModeToggle = () => {
    const newEditMode = !isEditMode;
    setIsEditMode(newEditMode);
    
    // Reset positions modified flag when exiting edit mode
    if (!newEditMode) {
      setPositionsModified(false);
    }
  };

  // Widget size presets
  const widgetSizes = {
    small: { width: 300, height: 200 },
    medium: { width: 450, height: 300 },
    large: { width: 600, height: 400 }
  };

  // E-Commerce Dashboard Data - imported from ecommerceDashboardConfig
  const ecommerceDashboardData = ecommerceDashboardConfig;

  // Removed createOverviewDashboard function - Overview now loads from backend like other default dashboards

  // Function to create E-Commerce dashboard with comprehensive static data
  const createEcommerceDashboard = () => {
    const newWidgets = {};
    const widgets = buildEcommerceWidgets();

    widgets.forEach((widget) => {
      newWidgets[widget.id] = {
        id: widget.id,
        chart: {
          id: widget.id,
          chart_type: widget.chart_type,
          chart_data: widget.data,
          prompt: widget.title
        },
        position: {
          x: widget.position.x,
          y: widget.position.y
        },
        size: widget.size,
        title: widget.title,
        isCustomTitle: true,
        sizePreset: widget.size.width > 500 ? 'large' : widget.size.width > 350 ? 'medium' : 'small',
        zIndex: 1
      };
    });
    setWidgets(newWidgets);
    setDashboardTitle('E-Commerce');
  };

  // Grid positioning logic with improved horizontal-first algorithm
  const findAvailableGridPosition = (widgetSize, existingWidgets) => {
    const template = layoutTemplates[currentLayout];
    const { columns } = template;
    
    // Determine widget size based on available space and number of widgets
    let widgetWidth, widgetHeight;
    const totalWidgets = existingWidgets.length + 1;
    
    // Use smaller widgets if there are many widgets to better utilize horizontal space
    if (totalWidgets > 6) {
      widgetWidth = template.widgetSizes.small.w;
      widgetHeight = template.widgetSizes.small.h;
    } else if (totalWidgets > 3) {
      widgetWidth = template.widgetSizes.medium.w;
      widgetHeight = template.widgetSizes.medium.h;
    } else {
      widgetWidth = template.widgetSizes.large.w;
      widgetHeight = template.widgetSizes.large.h;
    }
    
    // If no existing widgets, always start at (0,0)
    if (existingWidgets.length === 0) {
      return { x: 0, y: 0 };
    }
    
    // First, try to find a spot in the first row (y=0) - horizontal-first approach
    for (let col = 0; col <= columns - widgetWidth; col++) {
      const wouldOverlap = existingWidgets.some(existingWidget => {
        const exX = existingWidget.position.x;
        const exY = existingWidget.position.y;
        const exW = existingWidget.size.width;
        const exH = existingWidget.size.height;
        
        return (
          col < exX + exW &&
          col + widgetWidth > exX &&
          0 < exY + exH &&
          widgetHeight > exY
        );
      });
      
      if (!wouldOverlap) {
        return { x: col, y: 0 };
      }
    }
    
    // If no space in first row, find the next available position
    for (let row = 1; row < 20; row++) {
      for (let col = 0; col <= columns - widgetWidth; col++) {
        const wouldOverlap = existingWidgets.some(existingWidget => {
          const exX = existingWidget.position.x;
          const exY = existingWidget.position.y;
          const exW = existingWidget.size.width;
          const exH = existingWidget.size.height;
          
          return (
            col < exX + exW &&
            col + widgetWidth > exX &&
            row < exY + exH &&
            row + widgetHeight > exY
          );
        });
        
        if (!wouldOverlap) {
          return { x: col, y: row };
        }
      }
    }
    
    // If no position found, place at the bottom
    const maxY = Math.max(...existingWidgets.map(w => w.position.y + w.size.height), 0);
    return { x: 0, y: maxY + 1 };
  };

  // Update widget positioning to use react-grid-layout with improved horizontal-first algorithm
  const addWidgetToGrid = (widget) => {
    const template = layoutTemplates[currentLayout];
    const existingWidgets = Object.values(widgets);
    
    // Determine widget size based on available space and number of widgets
    let widgetWidth, widgetHeight;
    const totalWidgets = existingWidgets.length + 1;
    
    // Use smaller widgets if there are many widgets to better utilize horizontal space
    if (totalWidgets > 6) {
      widgetWidth = template.widgetSizes.small.w;
      widgetHeight = template.widgetSizes.small.h;
    } else if (totalWidgets > 3) {
      widgetWidth = template.widgetSizes.medium.w;
      widgetHeight = template.widgetSizes.medium.h;
    } else {
      widgetWidth = template.widgetSizes.large.w;
      widgetHeight = template.widgetSizes.large.h;
    }
    
    // If no existing widgets, always start at (0,0)
    if (existingWidgets.length === 0) {
      return {
        ...widget,
        position: { x: 0, y: 0 },
        size: { width: widgetWidth, height: widgetHeight }
      };
    }
    
    // First, try to find a spot in the first row (y=0)
    for (let col = 0; col <= template.columns - widgetWidth; col++) {
      const wouldOverlap = existingWidgets.some(existingWidget => {
        const exX = existingWidget.position.x;
        const exY = existingWidget.position.y;
        const exW = existingWidget.size.width;
        const exH = existingWidget.size.height;
        
        return (
          col < exX + exW &&
          col + widgetWidth > exX &&
          0 < exY + exH &&
          widgetHeight > exY
        );
      });
      
      if (!wouldOverlap) {
        return {
          ...widget,
          position: { x: col, y: 0 },
          size: { width: widgetWidth, height: widgetHeight }
        };
      }
    }
    
    // If no space in first row, find the next available position
    let x = 0, y = 0;
    let found = false;
    
    // Try each row starting from y=1
    for (let row = 1; row < 20 && !found; row++) {
      for (let col = 0; col <= template.columns - widgetWidth && !found; col++) {
        const wouldOverlap = existingWidgets.some(existingWidget => {
          const exX = existingWidget.position.x;
          const exY = existingWidget.position.y;
          const exW = existingWidget.size.width;
          const exH = existingWidget.size.height;
          
          return (
            col < exX + exW &&
            col + widgetWidth > exX &&
            row < exY + exH &&
            row + widgetHeight > exY
          );
        });
        
        if (!wouldOverlap) {
          x = col;
          y = row;
          found = true;
        }
      }
    }
    
    return {
      ...widget,
      position: { x, y },
      size: { width: widgetWidth, height: widgetHeight }
    };
  };

  // Function to position multiple widgets at once (for batch operations) with horizontal-first approach
  const positionWidgetsInGrid = (widgetsToPosition) => {
    const template = layoutTemplates[currentLayout];
    const positionedWidgets = {};
    const existingWidgets = Object.values(widgets);
    
    // Find the highest z-index to place new charts in front
    const maxZIndex = Math.max(
      ...existingWidgets.map(w => w.zIndex || 1),
      ...widgetsToPosition.map(w => w.zIndex || 1),
      1
    );
    
    // Determine widget size based on total number of widgets
    const totalWidgets = existingWidgets.length + widgetsToPosition.length;
    let widgetWidth, widgetHeight;
    
    if (totalWidgets > 6) {
      widgetWidth = template.widgetSizes.small.w;
      widgetHeight = template.widgetSizes.small.h;
    } else if (totalWidgets > 3) {
      widgetWidth = template.widgetSizes.medium.w;
      widgetHeight = template.widgetSizes.medium.h;
    } else {
      widgetWidth = template.widgetSizes.large.w;
      widgetHeight = template.widgetSizes.large.h;
    }
    
    // Position widgets one by one using horizontal-first approach
    widgetsToPosition.forEach((widget, index) => {
      const tempWidgets = [
        ...existingWidgets,
        ...Object.values(positionedWidgets).filter(w => w.id !== widget.id)
      ];
      const availablePosition = findAvailableGridPosition(widget.size, tempWidgets);
      
      positionedWidgets[widget.id] = {
        ...widget,
        position: availablePosition,
        size: { 
          width: widgetWidth, 
          height: widgetHeight 
        },
        zIndex: maxZIndex + index + 1
      };
    });
    
    return positionedWidgets;
  };

  // Convert widgets to react-grid-layout format
  const convertWidgetsToLayout = (widgets) => {
    return Object.values(widgets).map(widget => ({
      i: widget.id,
      x: widget.position?.x || 0,
      y: widget.position?.y || 0,
      w: widget.size?.width || 4,
      h: widget.size?.height || 1.5,
      minW: 2,
      minH: 1.5,
      maxW: 12,
      maxH: 8
    }));
  };

  // Initialize widgets when charts are loaded (fallback) - DISABLED
  // No automatic widget positioning - only load saved dashboards
  // useEffect(() => {
  //   // Disabled automatic widget positioning
  // }, [chartsData, currentDashboard]);



  // Set current dashboard when dashboards data is loaded
  useEffect(() => {
    
    // All dashboards now come from the backend API with is_default flag
    // No more hardcoded premade dashboards
    
    if (dashboardsData && dashboardsData.length > 0 && !currentDashboard) {
      // First, try to load last selected dashboard from localStorage
      let selectedDashboard = null;
      
      try {
        const lastDashboardInfo = localStorage.getItem('lastSelectedDashboard');
        if (lastDashboardInfo) {
          const { id: lastDashboardId, timestamp } = JSON.parse(lastDashboardInfo);
          
          // Check if the stored dashboard is less than 30 days old
          const isRecent = Date.now() - timestamp < 30 * 24 * 60 * 60 * 1000; // 30 days
          
          if (isRecent) {
            // Try to find the last selected dashboard
            selectedDashboard = dashboardsData.find(d => d.id === lastDashboardId);
            if (selectedDashboard) {
            } else {
            }
          } else {
            localStorage.removeItem('lastSelectedDashboard');
          }
        }
      } catch (error) {
        console.error('DashboardPage: Error loading last selected dashboard from localStorage:', error);
        localStorage.removeItem('lastSelectedDashboard');
      }
      
      // If no last selected dashboard found, use priority-based selection
      if (!selectedDashboard) {
        
        // Sort dashboards by priority: Overview first, then E-Commerce, then default, then by creation date (newest first)
        const sortedDashboards = [...dashboardsData].sort((a, b) => {
          // Overview dashboard gets highest priority
          if (a.name === 'Overview' && b.name !== 'Overview') return -1;
          if (b.name === 'Overview' && a.name !== 'Overview') return 1;
          
          // E-Commerce dashboard gets second priority
          if (a.name === 'E-Commerce' && b.name !== 'E-Commerce') return -1;
          if (b.name === 'E-Commerce' && a.name !== 'E-Commerce') return 1;
          
          
          // Sort by creation date (newest first)
          const dateA = new Date(a.created_at || 0);
          const dateB = new Date(b.created_at || 0);
          return dateB - dateA;
        });
        
        selectedDashboard = sortedDashboards[0];
      }
      
      // Dashboards returned by useGetDashboardsQuery are lightweight and typically
      // do NOT include the widgets array. If we pass such an object into
      // handleDashboardChange, it will be treated as an empty dashboard.
      // So only call handleDashboardChange here if widgets is actually present;
      // otherwise wait for the full dashboardDetails payload (getDashboardById).
      const hasWidgetsField = selectedDashboard && Object.prototype.hasOwnProperty.call(selectedDashboard, 'widgets');
      if (hasWidgetsField) {
        handleDashboardChange(selectedDashboard);
      }
    } else if (dashboardsData && dashboardsData.length > 0 && currentDashboard) {
    } else if (!dashboardsData || dashboardsData.length === 0) {
    }
  }, [dashboardsData, selectedDashboardId]); // Added selectedDashboardId to handle premade dashboards

  // Disabled: dashboardsData is lightweight (no widgets), so this was causing widgets to clear
  // We now use dashboardDetails from getDashboardById which has full widget data
  // useEffect(() => {
  //   if (dashboardsData && currentDashboard) {
  //     const updatedDashboard = dashboardsData.find(d => d.id === currentDashboard.id);
  //     if (updatedDashboard && updatedDashboard.widgets) {
  //       handleDashboardChange(updatedDashboard);
  //     }
  //   }
  // }, [dashboardsData, currentDashboard?.id]);

  // Handle case where chartsData loads after dashboard is set but widgets haven't been loaded
  useEffect(() => {
    // Prevent unnecessary re-positioning if layout hasn't actually changed
    const currentLayoutKey = `${currentDashboard?.id || 'unknown'}-${currentLayout}`;
    if (lastLayoutRef.current === currentLayoutKey && Object.keys(widgets).length > 0) {
      return;
    }
    
    // ONLY reload if we truly have no widgets AND it's the initial load (not after AI updates)
    // AND we're not in the middle of an AI operation
    if (currentDashboard && chartsData && Object.keys(widgets).length === 0 && !positionsInitialized.current && !loadingDashboardRef.current) {
      // Only reload if the dashboard actually has widgets
      if (currentDashboard.widgets && currentDashboard.widgets.length > 0) {
        handleDashboardChange(currentDashboard);
      }
    } else if (Object.keys(widgets).length > 0) {
      // Don't reload if we already have widgets (prevents clearing AI-added widgets)
    }
  }, [chartsData, currentDashboard]); // Removed isLocalUpdateInProgress dependency



  // Mouse event handlers


  // Widget management functions
  const handleDeleteWidget = async (widgetId) => {
    try {
      // Check if we have a current dashboard and it's not a backend-generated default dashboard
      if (currentDashboard && currentDashboard.id && !currentDashboard.is_default) {
        // Use the new delete widget endpoint for real dashboards
        await deleteWidget({ 
          dashboardId: currentDashboard.id, 
          widgetId: widgetId 
        }).unwrap();
        
        // Show success notification
        setNotification({
          type: 'success',
          message: 'Widget deleted successfully!'
        });
        setTimeout(() => setNotification(null), 3000);
        
        // Refresh dashboard data to get updated widget list
        refetchDashboards();
      } else {
        // For premade dashboards or when no dashboard is selected, just remove from local state
        console.log('Removing widget from local state (premade dashboard)');
      }
      
      // Always remove from local state immediately for better UX
      setWidgets(prev => {
        const newWidgets = { ...prev };
        delete newWidgets[widgetId];
        return newWidgets;
      });
      setSelectedWidget(null);
      setHasUnsavedChanges(false);
      
    } catch (error) {
      console.error('Error deleting widget:', error);
      const detail = error?.data?.detail || error?.detail || error?.message || '';
      const isPermissionError = String(detail).toLowerCase().includes('insufficient permissions');
      setNotification({
        type: 'error',
        message: isPermissionError ? (detail || "You don't have permission to delete this widget.") : `Failed to delete widget: ${detail || error?.message || 'Unknown error'}`
      });
      setTimeout(() => setNotification(null), 5000);
    }
  };

  const handleWidgetTitleEdit = (widgetId, newTitle) => {
    setWidgets(prev => ({
      ...prev,
      [widgetId]: {
        ...prev[widgetId],
        title: newTitle,
        isCustomTitle: true
      }
    }));
  };

  const handleSizeChange = (widgetId, sizePreset) => {
    const template = layoutTemplates[currentLayout];
    setWidgets(prev => ({
      ...prev,
      [widgetId]: {
        ...prev[widgetId],
        size: template.widgetSizes[sizePreset] || template.widgetSizes.medium,
        sizePreset
      }
    }));
  };

  const handleUpdateWidget = (widgetId, config) => {
    const template = layoutTemplates[currentLayout];
    setWidgets(prev => ({
      ...prev,
      [widgetId]: {
        ...prev[widgetId],
        title: config.title,
        size: config.customSize || template.widgetSizes[config.sizePreset] || template.widgetSizes.medium,
        sizePreset: config.sizePreset,
        config: {
          showHeader: config.showHeader,
          showBorder: config.showBorder,
          backgroundColor: config.backgroundColor,
          textColor: config.textColor,
          fontSize: config.fontSize
        }
      }
    }));
  };

  const handleBringToFront = (widgetId) => {
    const maxZIndex = Math.max(...Object.values(widgets).map(w => w.zIndex));
    setWidgets(prev => ({
      ...prev,
      [widgetId]: {
        ...prev[widgetId],
        zIndex: maxZIndex + 1
      }
    }));
  };

  const handleChartTypeChange = (widgetId, newType) => {
    console.log('📊 Chart type change:', { widgetId, newType });
    setWidgetChartTypes(prev => {
      const updated = {
        ...prev,
        [widgetId]: newType
      };
      console.log('📊 Updated widgetChartTypes:', updated);
      return updated;
    });
    
    // Mark as having unsaved changes
    setHasUnsavedChanges(true);
    setPositionsModified(true);
  };

  const handleAxisLabelChange = (widgetId, xAxisLabel, yAxisLabel) => {
    console.log('📊 Axis label change:', { widgetId, xAxisLabel, yAxisLabel });
    // Update widget state immediately so cache reflects new values
    setWidgets(prev => {
      const widget = prev[widgetId];
      if (!widget) return prev;
      
      return {
        ...prev,
        [widgetId]: {
          ...widget,
          widget_config: {
            ...(widget.widget_config || {}),
            x_axis_label: xAxisLabel,
            y_axis_label: yAxisLabel
          }
        }
      };
    });
  };

  const handleEditChart = (chart) => {
    // Instead of opening edit interface, open AI assistant with pre-filled message
    const widgetId = chart.widget_id || chart.id;
    const chartTitle = chart.prompt || chart.title || 'this chart';
    const prefilledMessage = `Update the chart with widget ID ${widgetId} titled "${chartTitle}"`;

    // Ensure the AI chat sidebar is open
    setIsAIChatCollapsed(false);

    // Clear the message first to ensure the useEffect triggers even if chat is already open
    setAiChatPrefilledMessage('');

    // Then set the new message after a brief delay
    setTimeout(() => {
      setAiChatPrefilledMessage(prefilledMessage);
      setShowAIChat(true);
    }, 10);
  };

  const handleCloseEditChart = () => {
    setEditingChart(null);
    // Force refetch and reload dashboard with fresh data
    refetchDashboards().then((result) => {
      if (result.data && currentDashboard) {
        const updatedDashboard = result.data.find(d => d.id === currentDashboard.id);
        if (updatedDashboard) {
          console.log('Reloading dashboard with fresh data after closing edit interface');
          
          // Clear the lastLayoutRef to force handleDashboardChange to reload
          lastLayoutRef.current = null;
          
          // Force reload the dashboard with fresh widget data
          handleDashboardChange(updatedDashboard);
          
          // Increment chart update counter to force re-render
          setChartUpdateCounter(prev => prev + 1);
        }
      }
    });
  };

  const handleChartReplaced = (updatedChart) => {
    console.log('handleChartReplaced called with:', updatedChart);
    
    // Force refetch and reload dashboard with fresh data from backend
    // This ensures we get the latest chart_data that was updated by the AI
    refetchDashboards().then((result) => {
      if (result.data && currentDashboard) {
        const updatedDashboard = result.data.find(d => d.id === currentDashboard.id);
        if (updatedDashboard) {
          console.log('Reloading dashboard with fresh data after AI chart update');
          
          // Clear the lastLayoutRef to force handleDashboardChange to reload
          lastLayoutRef.current = null;
          
          // Force reload the dashboard with fresh widget data
          handleDashboardChange(updatedDashboard);
          
          // Increment chart update counter to force re-render
          setChartUpdateCounter(prev => prev + 1);
          
          // Show success notification
          setNotification({
            type: 'success',
            message: 'Chart updated successfully!'
          });
          setTimeout(() => setNotification(null), 3000);
        }
      }
    });
  };

  const handleSaveDashboard = (savedDashboard) => {
    console.log('🔵 handleSaveDashboard called with:', savedDashboard);
    console.log('🔵 Setting current dashboard to:', savedDashboard);
    console.log('🔵 Setting dashboard title to:', savedDashboard.name);

    // Preserve current_user_permission if save response doesn't include it (avoids losing edit/delete after save)
    setCurrentDashboard((prev) => ({
      ...savedDashboard,
      current_user_permission: savedDashboard.current_user_permission ?? prev?.current_user_permission,
    }));
    setDashboardTitle(savedDashboard.name);
    setHasUnsavedChanges(false); // Clear unsaved changes flag
    setVisibleRoles(Array.isArray(savedDashboard.visible_roles) ? savedDashboard.visible_roles : []);
    console.log('🔵 handleSaveDashboard completed');
  };

  // Title editing functions
  const handleTitleSave = async () => {
    if (!currentDashboard) return;
    
    // Validate title - trim whitespace and check if it's not empty
    const trimmedTitle = tempTitle.trim();
    
    if (!trimmedTitle || trimmedTitle.length === 0) {
      setNotification({
        type: 'error',
        message: 'Dashboard name cannot be empty'
      });
      setTimeout(() => setNotification(null), 3000);
      return;
    }
    
    try {
      await updateDashboard({
        id: currentDashboard.id,
        dashboard: { name: trimmedTitle }
      }).unwrap();
      
      setDashboardTitle(trimmedTitle);
      setTempTitle(trimmedTitle);
      setIsEditingTitle(false);
      
      setNotification({
        type: 'success',
        message: 'Dashboard name updated successfully'
      });
      setTimeout(() => setNotification(null), 3000);
    } catch (error) {
      console.error('Failed to update dashboard title:', error);
      setNotification({
        type: 'error',
        message: 'Failed to update dashboard name'
      });
      setTimeout(() => setNotification(null), 3000);
    }
  };

  const handleTitleCancel = () => {
    setTempTitle(dashboardTitle);
    setIsEditingTitle(false);
  };

  // --- Refresh & Polling Helpers ---
  const stopChartPolling = (chartId) => {
    if (chartPollingRefs.current[chartId]) {
      clearInterval(chartPollingRefs.current[chartId]);
      delete chartPollingRefs.current[chartId];
    }
  };

  const updateWidgetChartFromServer = (chartId, widgetId, chartPayload) => {
    if (!chartPayload) return;
    const normalizedChart = chartPayload.chart || chartPayload;
    if (!normalizedChart) return;

    setWidgets((prevWidgets) => {
      const nextWidgets = { ...prevWidgets };
      const targetWidgetId = widgetId || Object.keys(nextWidgets).find((id) => {
        const widget = nextWidgets[id];
        return widget?.chart?.id === chartId;
      });

      if (!targetWidgetId || !nextWidgets[targetWidgetId]) {
        return prevWidgets;
      }

      const widget = nextWidgets[targetWidgetId];
      const updatedChartData = normalizedChart.chart_data || normalizedChart.data || widget.chart_data;

      nextWidgets[targetWidgetId] = {
        ...widget,
        chart: {
          ...widget.chart,
          ...normalizedChart,
          chart_data: updatedChartData || widget.chart?.chart_data,
          last_refreshed_at: normalizedChart.last_refreshed_at ?? widget.chart?.last_refreshed_at ?? null,
          refresh_interval_minutes: normalizedChart.refresh_interval_minutes ?? widget.chart?.refresh_interval_minutes ?? null,
          // Default to 0 if backend omits the field to avoid stuck "refreshing"
          is_refreshing: normalizedChart.is_refreshing ?? 0,
          last_refresh_error: normalizedChart.last_refresh_error ?? widget.chart?.last_refresh_error ?? null
        },
        chart_data: updatedChartData || widget.chart_data
      };

      return nextWidgets;
    });
  };

  const pollChartStatus = async (chartId, widgetId) => {
    if (!chartId) return;
    try {
      const result = await triggerChartStatus(chartId, true).unwrap();
      updateWidgetChartFromServer(chartId, widgetId, result);

      const normalizedChart = result?.chart || result;
      if (normalizedChart && normalizedChart.is_refreshing === 0) {
        stopChartPolling(chartId);
        const refreshedDashboard = await refetchDashboardDetails();
        if (refreshedDashboard?.data) {
          handleDashboardChange(refreshedDashboard.data);
        }
      }
    } catch (err) {
      console.error('Error polling chart status:', err);
      stopChartPolling(chartId);
    }
  };

  const startChartPolling = (chartId, widgetId) => {
    stopChartPolling(chartId);
    chartPollingRefs.current[chartId] = setInterval(() => {
      pollChartStatus(chartId, widgetId);
    }, 4000);
  };

  const startDashboardPolling = () => {
    if (dashboardPollingRef.current) {
      clearInterval(dashboardPollingRef.current);
    }

    let pollCount = 0;
    dashboardPollingRef.current = setInterval(async () => {
      try {
        pollCount += 1;
        const result = await refetchDashboardDetails();
        const data = result?.data;
        if (data) {
          const hasRefreshing = data.widgets?.some(
            (widget) => widget?.chart?.is_refreshing === 1
          );

          if (!hasRefreshing || pollCount >= 30) { // safety stop after ~2 minutes
            clearInterval(dashboardPollingRef.current);
            dashboardPollingRef.current = null;
            handleDashboardChange(data);
            setIsRefreshing(false);
          }
        }
      } catch (err) {
        console.error('Error polling dashboard refresh status:', err);
        if (dashboardPollingRef.current) {
          clearInterval(dashboardPollingRef.current);
          dashboardPollingRef.current = null;
        }
        setIsRefreshing(false);
      }
    }, 4000);
  };

  const clearWidgetRefreshingFlags = useCallback(() => {
    setWidgets((prev) => {
      const next = { ...prev };
      Object.keys(next).forEach((id) => {
        const widget = next[id];
        next[id] = widget
          ? {
              ...widget,
              chart: widget.chart
                ? {
                    ...widget.chart,
                    is_refreshing: 0,
                  }
                : widget.chart,
            }
          : widget;
      });
      return next;
    });
  }, []);

  const stopRefreshStream = useCallback((reason = 'cleanup') => {
    if (refreshStreamReaderRef.current) {
      try {
        refreshStreamReaderRef.current.cancel(reason);
      } catch (err) {
        console.warn('DashboardPage: Failed to cancel refresh stream reader', err);
      }
      refreshStreamReaderRef.current = null;
    }
    if (refreshStreamAbortRef.current) {
      refreshStreamAbortRef.current.abort();
      refreshStreamAbortRef.current = null;
    }
  }, []);

  const finalizeRefreshFromStream = useCallback(async () => {
    try {
      const result = await refetchDashboardDetails();
      if (result?.data) {
        handleDashboardChange(result.data);
      }
    } catch (error) {
      console.error('Error refetching dashboard after refresh stream:', error);
      setNotification({
        type: 'error',
        message: 'Failed to load dashboard after refresh'
      });
      setTimeout(() => setNotification(null), 3000);
    } finally {
      setIsRefreshing(false);
      setRefreshProgress(null);
      setRefreshStatusText('');
      clearWidgetRefreshingFlags();
    }
  }, [clearWidgetRefreshingFlags, handleDashboardChange, refetchDashboardDetails]);

  const handleRefreshStreamEvent = useCallback(async (event) => {
    if (!event || !event.type) return;

    if (event.type === 'start') {
      setRefreshStatusText(event.message || 'Refreshing...');
      setRefreshProgress(0);
      return;
    }

    if (event.type === 'progress') {
      const percent = Number(event.percent);
      if (!Number.isNaN(percent)) {
        const clamped = Math.max(0, Math.min(100, percent));
        setRefreshProgress(clamped);
        setRefreshStatusText(event.message || `Refreshing... ${Math.round(clamped)}%`);
      } else if (event.message) {
        setRefreshStatusText(event.message);
      }
      return;
    }

    if (event.type === 'complete') {
      setRefreshProgress(100);
      setRefreshStatusText(event.message || 'Refresh complete');
      stopRefreshStream('complete');
      await finalizeRefreshFromStream();
    }
  }, [finalizeRefreshFromStream, stopRefreshStream]);

  // Simplified refresh function - fetch dashboard by ID to get fresh data
  const handleRefresh = async () => {
    if (!selectedDashboardId) {
      console.warn('⚠️ No dashboard ID available for refresh');
      return;
    }

    if (isRefreshing) return;

    setIsRefreshing(true);
    setRefreshProgress(0);
    setRefreshStatusText('Refreshing...');

    // Reset layout state so the canvas behaves like first load
    positionsInitialized.current = false;
    lastLayoutRef.current = null;
    setIsLayoutReady(false);
    setSelectedWidget(null);
    setWidgets({});

    // Optimistically mark widgets as refreshing
    setWidgets((prev) => {
      const next = { ...prev };
      Object.keys(next).forEach((id) => {
        next[id] = {
          ...next[id],
          chart: {
            ...next[id].chart,
            is_refreshing: 1,
            last_refresh_error: null
          }
        };
      });
      return next;
    });

    try {
      stopRefreshStream('restart');

      const controller = new AbortController();
      refreshStreamAbortRef.current = controller;

      const response = await fetch(`${API_BASE_URL}/dashboards/${selectedDashboardId}/refresh/stream`, {
        method: 'GET',
        credentials: 'include',
        headers: {
          Accept: 'text/event-stream, application/json',
          ...getAuthHeader(),
        },
        signal: controller.signal,
      });

      if (!response.ok || !response.body) {
        throw new Error(`Refresh stream failed with status ${response.status}`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let streamCompleted = false;
      refreshStreamReaderRef.current = reader;

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const parts = buffer.split('\n');
        buffer = parts.pop() || '';

        for (const part of parts) {
          const trimmed = part.trim();
          if (!trimmed) continue;
          try {
            const payload = JSON.parse(trimmed);
            if (payload?.type === 'complete') {
              streamCompleted = true;
            }
            await handleRefreshStreamEvent(payload);
          } catch (err) {
            console.warn('DashboardPage: Failed to parse refresh stream message', err, part);
          }
        }
      }

      // Process any trailing message
      if (buffer.trim()) {
        try {
          const payload = JSON.parse(buffer.trim());
          if (payload?.type === 'complete') {
            streamCompleted = true;
          }
          await handleRefreshStreamEvent(payload);
        } catch (err) {
          console.warn('DashboardPage: Failed to parse trailing refresh stream message', err, buffer);
        }
      }

      if (!streamCompleted) {
        setIsRefreshing(false);
        setRefreshProgress(null);
        setRefreshStatusText('');
        clearWidgetRefreshingFlags();
      }
    } catch (error) {
      if (refreshStreamAbortRef.current?.signal?.aborted || error?.name === 'AbortError') {
        return;
      }
      console.error('Error during dashboard refresh:', error);
      setIsRefreshing(false);
      setRefreshProgress(null);
      setRefreshStatusText('');
      clearWidgetRefreshingFlags();
      setNotification({
        type: 'error',
        message: 'Failed to start dashboard refresh'
      });
      setTimeout(() => setNotification(null), 3000);
    } finally {
      stopRefreshStream('refresh-finished');
    }
  };

  const handleRefreshChartWidget = async (widgetId, chartId) => {
    if (!chartId) {
      console.warn('No chart ID provided for refresh');
      return;
    }

    // Optimistic UI: mark chart as refreshing
    setWidgets((prev) => ({
      ...prev,
      [widgetId]: prev[widgetId]
        ? {
            ...prev[widgetId],
            chart: {
              ...prev[widgetId].chart,
              is_refreshing: 1,
              last_refresh_error: null
            }
          }
        : prev[widgetId]
    }));

    try {
      await refreshChart(chartId).unwrap();
      startChartPolling(chartId, widgetId);
    } catch (error) {
      console.error('Error refreshing chart:', error);
      setWidgets((prev) => ({
        ...prev,
        [widgetId]: prev[widgetId]
          ? {
              ...prev[widgetId],
              chart: {
                ...prev[widgetId].chart,
                is_refreshing: 0,
                last_refresh_error: error?.data?.message || 'Refresh failed'
              }
            }
          : prev[widgetId]
      }));
    }
  };

  const handleScheduleChange = async (widgetId, chartId, intervalMinutes) => {
    if (!chartId) return;

    try {
      await updateChartSchedule({
        chartId,
        interval_minutes: intervalMinutes
      }).unwrap();

      setWidgets((prev) => ({
        ...prev,
        [widgetId]: prev[widgetId]
          ? {
              ...prev[widgetId],
              chart: {
                ...prev[widgetId].chart,
                refresh_interval_minutes: intervalMinutes
              }
            }
          : prev[widgetId]
      }));

      setNotification({
        type: 'success',
        message:
          intervalMinutes === null
            ? 'Auto-refresh disabled'
            : `Auto-refresh set to every ${intervalMinutes} minutes`
      });
      setTimeout(() => setNotification(null), 2500);
    } catch (error) {
      console.error('Failed to update schedule:', error);
      setNotification({
        type: 'error',
        message: 'Failed to update schedule'
      });
      setTimeout(() => setNotification(null), 2500);
    }
  };

  const handleDashboardRefreshIntervalChange = async (intervalMinutes) => {
    if (!currentDashboard?.id) return;
    try {
      const result = await updateDashboardRefreshInterval({
        dashboardId: currentDashboard.id,
        refresh_interval_minutes: intervalMinutes,
      }).unwrap();
      setDashboardRefreshSettings((prev) => prev
        ? { ...prev, dashboard_refresh_interval_minutes: result.refresh_interval_minutes, dashboard_next_refresh_at: result.next_refresh_at }
        : prev
      );
      showToast('success', result.message || (intervalMinutes === null ? 'Scheduled refresh disabled' : `Dashboard refreshes every ${intervalMinutes} min`));
    } catch (error) {
      const msg = error?.data?.detail || 'Failed to update dashboard refresh interval';
      showToast('error', msg);
    }
  };

  const handleWidgetRefreshIntervalChange = async (widgetId, intervalMinutes) => {
    if (!currentDashboard?.id) return;
    try {
      const result = await updateWidgetRefreshInterval({
        dashboardId: currentDashboard.id,
        widgetId,
        refresh_interval_minutes: intervalMinutes,
      }).unwrap();
      setDashboardRefreshSettings((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          widgets: prev.widgets.map((w) =>
            w.widget_id === widgetId
              ? { ...w, refresh_interval_minutes: result.refresh_interval_minutes, effective_interval_minutes: result.effective_interval_minutes, next_refresh_at: result.next_refresh_at }
              : w
          ),
        };
      });
      showToast('success', result.message || (intervalMinutes === null ? 'Widget override removed' : `Widget refreshes every ${intervalMinutes} min`));
    } catch (error) {
      const msg = error?.data?.detail || 'Failed to update widget refresh interval';
      showToast('error', msg);
    }
  };

  const toggleFullscreen = () => {
    const target = dashboardRef.current;
    if (!target) return;

    if (!document.fullscreenElement) {
      // Enter fullscreen on the main dashboard container so controls stay visible
      target.requestFullscreen?.().catch((error) => {
        console.error('Failed to enter fullscreen:', error);
      });
    } else {
      document.exitFullscreen?.().catch((error) => {
        console.error('Failed to exit fullscreen:', error);
      });
    }
  };



  // Light refresh for background sync (doesn't clear local state)
  const lightRefreshDashboard = () => {
    if (!currentDashboard) {
      return;
    }
    
    


    // Force invalidation of dashboard-related caches in RTK Query
    // Removed refetchDashboards to prevent repositioning
    
    // Also refetch charts data in case new charts were created
    if (refetch) {
      refetch();
    }
    
    // DON'T clear widgets or reset positions - just refresh cache
  };



  const handleDashboardUpdate = async (updatedWidgetData) => {
    console.log('🔴 handleDashboardUpdate called with:', updatedWidgetData);
    console.log('🔴 Response type:', updatedWidgetData?.response_type);
    console.log('🔴 Current widgets:', Object.keys(widgets));
    
    // Handle updates from the AI assistant
    if (updatedWidgetData && currentDashboard?.id) {
      // Always refetch dashboard after any AI assist call to ensure we have the latest data
      // This handles widget updates, additions, and any other modifications
      console.log('🟡 AI assist completed, refreshing dashboard...');
      
      try {
        setIsRefreshing(true);
        
        // Clear widgets to show skeleton loading state (like refresh button does)
        setWidgets({});
        setIsLayoutReady(false);
        positionsInitialized.current = false;
        lastLayoutRef.current = null;
        
        // Refetch dashboard details by ID - this gets all widgets and chart data (like refresh button)
        const result = await refetchDashboardDetails();
        
        if (result.data) {
          console.log('✅ Dashboard refreshed successfully after AI modification:', result.data);
          // Manually trigger handleDashboardChange with the fresh data
          handleDashboardChange(result.data);
          
          // Force re-render
          setChartUpdateCounter(prev => prev + 1);
        } else {
          console.error('❌ No data returned from dashboard refresh after AI modification');
          setIsLayoutReady(true);
          // Mark initial load as complete after a short delay to allow all widgets to initialize
          setTimeout(() => {
            isInitialLoadRef.current = false;
          }, 500);
        }
      } catch (error) {
        console.error('Error refreshing dashboard after AI modification:', error);
        setIsLayoutReady(true);
      } finally {
        setIsRefreshing(false);
      }
      
    }
  };

  // Superadmin overview - placed after all hooks to avoid React hooks ordering violation
  if (isSuperadmin && !selectedDashboardId) {
    return <SuperadminOverview />;
  }

  // If loading the specific dashboard fails (e.g. 403), show a clear message instead of skeletons
  if (dashboardDetailsError) {
    const status = dashboardDetailsError.status;
    const rawMessage = dashboardDetailsError?.data?.detail || dashboardDetailsError?.error || dashboardDetailsError?.message || '';
    const messageText = String(rawMessage || '').toLowerCase();
    const isForbidden =
      status === 403 ||
      messageText.includes('403') ||
      messageText.includes('forbidden') ||
      messageText.includes('access denied') ||
      messageText.includes('permission');

    if (isForbidden) {
      return (
        <div className="flex items-center justify-center h-full">
          <div className="text-center max-w-md">
            <h3 className="text-lg font-semibold mb-2 text-gray-900">Access denied</h3>
            <p className="text-sm text-gray-600">
              You don&apos;t have permission to view this dashboard. Please contact your administrator if you think this is a mistake.
            </p>
          </div>
        </div>
      );
    }
  }

  if (error || dashboardError) {
    // Check if it's a CORS error
    const currentError = error || dashboardError;
    const isCorsError = currentError.status === 'FETCH_ERROR' || 
                       currentError.message?.includes('CORS') || 
                       currentError.message?.includes('Access-Control-Allow-Origin');
    
    return (
      <div className="flex items-center justify-center h-full">
        <div className="text-center max-w-md">
          <div className="text-red-600 mb-4">
            <h3 className="text-lg font-semibold mb-2">
              {isCorsError ? 'CORS Error' : 'Error loading charts'}
            </h3>
            <p className="text-sm">
              {isCorsError 
                ? 'The API server is not configured to allow requests from this domain. Please contact your administrator to configure CORS settings.'
                : currentError.message || 'An unexpected error occurred'
              }
            </p>
            {isCorsError && (
              <div className="mt-3 p-3 bg-yellow-50 border border-yellow-200 rounded-md">
                <p className="text-xs text-yellow-800">
                  <strong>Technical Details:</strong> The backend API at {API_BASE_URL} needs to include 
                  'Access-Control-Allow-Origin' headers for {window.location.origin}
                </p>
              </div>
            )}
          </div>
          <button
            onClick={handleRefresh}
            className="bg-blue-600 hover:bg-blue-700 text-white px-4 py-2 rounded-md"
          >
            Retry
          </button>
        </div>
      </div>
    );
  }

  const widgetList = Object.values(widgets);

  // Determine when the dashboard (structure + charts) is still loading.
  // While this is true we want to show only skeletons – no "No dashboards" or "No charts" states.
  const isInitialDashboardLoading =
    !!selectedDashboardId &&
    (
      loadingDashboardDetails ||
      loadingDashboards ||
      isLoading ||
      !isLayoutReady
    );

  // (Debug logging removed)

  // Function to add a new chart to the dashboard with intelligent sizing
  const handleAddChart = (chart) => {
    const template = layoutTemplates[currentLayout];
    // Find the highest z-index to place new chart in front
    const maxZIndex = Object.values(widgets).reduce((max, widget) => 
      Math.max(max, widget.zIndex || 1), 1
    );
    
    // Determine optimal size based on chart type and data
    let sizePreset = 'medium';
    let size = template.widgetSizes.medium;
    
    // Adjust size based on chart type
    if (chart.chart_type === 'table' || chart.chart_type === 'metric') {
      sizePreset = 'small';
      size = template.widgetSizes.small;
    } else if (chart.chart_type === 'line' || chart.chart_type === 'area') {
      sizePreset = 'large';
      size = template.widgetSizes.large;
    } else if (chart.chart_type === 'pie' || chart.chart_type === 'doughnut') {
      sizePreset = 'small';
      size = template.widgetSizes.small;
    }
    
    const newWidget = {
      id: `widget-${Date.now()}`,
      chart: {
        chart_type: chart.chart_type || 'bar',
        chart_data: chart.chart_data || { data: [], x_axis: '', y_axis: '' },
        prompt: chart.prompt || 'New Chart'
      },
      position: { x: template.gap, y: template.gap }, // Simple positioning
      size: size,
      title: chart.title || 'New Chart',
      isCustomTitle: false,
      sizePreset: sizePreset,
      zIndex: maxZIndex + 1 // Place in front of existing charts
    };

    setWidgets(prev => ({
      ...prev,
      [newWidget.id]: newWidget
    }));
  };

  // Function to handle new widgets from chat interface (with chart_id)
  const handleNewWidgetFromChat = (widgetData) => {
    const template = layoutTemplates[currentLayout];
    const existingWidgets = Object.values(widgets);
    
    // Find the highest z-index
    const maxZIndex = existingWidgets.reduce((max, widget) => 
      Math.max(max, widget.zIndex || 1), 1
    );
    
    // Determine optimal size based on chart type
    let sizePreset = widgetData.widget_config?.size_preset || 'medium';
    let size = template.widgetSizes[sizePreset] || template.widgetSizes.medium;
    
    // Adjust size based on chart type if not specified
    if (!widgetData.widget_config?.size_preset) {
      const chartType = widgetData.widget_config?.chart_type || 'bar';
      if (chartType === 'table' || chartType === 'metric') {
        sizePreset = 'small';
        size = template.widgetSizes.small;
      } else if (chartType === 'line' || chartType === 'area') {
        sizePreset = 'large';
        size = template.widgetSizes.large;
      } else if (chartType === 'pie' || chartType === 'doughnut') {
        sizePreset = 'small';
        size = template.widgetSizes.small;
      }
    }
    
    // Find the next available position at the end of the layout
    const findNextAvailablePosition = () => {
      if (existingWidgets.length === 0) {
        return { x: 0, y: 0 };
      }
      
      // Find the bottom-most widget position
      const maxY = existingWidgets.reduce((max, widget) => 
        Math.max(max, (widget.position?.y || 0) + (widget.size?.height || widget.size?.h || template.widgetSizes.medium.h)), 0
      );
      
      // Try to place the new widget in the next row
      let newX = 0;
      let newY = maxY;
      
      // Check if we can fit the widget in the current row by looking for gaps
      const widgetWidth = size.w || size.width || template.widgetSizes.medium.w;
      const widgetHeight = size.h || size.height || template.widgetSizes.medium.h;
      
      // If there are existing widgets, try to place it at the end of the last row first
      if (existingWidgets.length > 0) {
        // Find widgets in the bottom row
        const bottomRowWidgets = existingWidgets.filter(widget => {
          const widgetY = widget.position?.y || 0;
          const widgetHeight = widget.size?.height || widget.size?.h || template.widgetSizes.medium.h;
          return widgetY + widgetHeight >= maxY - widgetHeight;
        });
        
        if (bottomRowWidgets.length > 0) {
          // Find the rightmost position in the bottom row
          const maxX = bottomRowWidgets.reduce((max, widget) => 
            Math.max(max, (widget.position?.x || 0) + (widget.size?.width || widget.size?.w || template.widgetSizes.medium.w)), 0
          );
          
          // Check if new widget fits in the same row
          if (maxX + widgetWidth <= template.columns) {
            newX = maxX;
            newY = maxY - widgetHeight; // Place in the same row as bottom widgets
          } else {
            // Start new row
            newX = 0;
            newY = maxY;
          }
        }
      }
      
      return { x: newX, y: newY };
    };
    
    const position = findNextAvailablePosition();
    
    const newWidget = {
      id: widgetData.chart_id || `widget-${Date.now()}`,
      chart: {
        id: widgetData.chart_id,
        chart_type: widgetData.widget_config?.chart_type || 'bar',
        chart_data: widgetData.chart_data || { data: [], x_axis: '', y_axis: '' },
        prompt: widgetData.title || 'New Chart'
      },
      position: position,
      size: size,
      title: widgetData.title || 'New Chart',
      isCustomTitle: true,
      sizePreset: sizePreset,
      zIndex: maxZIndex + 1
    };

    setWidgets(prev => ({
      ...prev,
      [newWidget.id]: newWidget
    }));
  };

  // Function to resize widget in grid
  const handleResizeWidget = (widgetId, newSize) => {
    setWidgets(prev => {
      const updatedWidgets = { ...prev };
      if (updatedWidgets[widgetId]) {
        updatedWidgets[widgetId] = {
          ...updatedWidgets[widgetId],
          size: newSize
        };
        
        // Keep the widget in its current position instead of repositioning
        // This avoids the dependency on addWidgetToGrid
      }
      return updatedWidgets;
    });
  };

  // Quick arrange function to automatically arrange all widgets in a clean grid
  const quickArrangeGrid = () => {
    const widgetList = Object.values(widgets);
    if (widgetList.length === 0) return;

    const template = layoutTemplates[currentLayout];
    const cols = template.columns;
    const arrangedWidgets = {};
    let currentRow = 0;
    let currentCol = 0;

    // Sort widgets by type for better organization
    const sortedWidgets = widgetList.sort((a, b) => {
      const aType = a.chart?.chart_data?.type || a.chart?.chart_type || 'bar';
      const bType = b.chart?.chart_data?.type || b.chart?.chart_type || 'bar';
      
      // Prioritize metrics and gauges first, then charts
      const typeOrder = { 'metric': 0, 'gauge': 1, 'table': 2, 'pie': 3, 'bar': 4, 'line': 5, 'area': 6 };
      return (typeOrder[aType] || 99) - (typeOrder[bType] || 99);
    });

    sortedWidgets.forEach((widget, index) => {
      const widgetSize = widget.size || template.widgetSizes.medium;
      const widgetWidth = widgetSize.w;
      
      // Check if widget fits in current row
      if (currentCol + widgetWidth > cols) {
        currentRow += Math.max(...sortedWidgets.slice(0, index).map(w => (w.size || template.widgetSizes.medium).h));
        currentCol = 0;
      }

      arrangedWidgets[widget.id] = {
        ...widget,
        position: {
          x: currentCol,
          y: currentRow
        }
      };

      currentCol += widgetWidth;
    });

    setWidgets(arrangedWidgets);
    
    setNotification({
      type: 'success',
      message: 'Widgets arranged in grid layout!'
    });
    setTimeout(() => setNotification(null), 3000);
  };


  // If we're editing a chart, show the chart edit interface
  if (editingChart) {
    return (
      <ChartEditInterface
        chartToEdit={editingChart}
        onClose={handleCloseEditChart}
        onChartReplaced={handleChartReplaced}
        dashboardId={currentDashboard?.id}
      />
    );
  }



  return (
    <div className="flex h-full bg-[#15161A]">
      {/* Main Content */}
      <div
        ref={dashboardRef}
        className={`flex-1 transition-all duration-300 ease-in-out ${showAIChat ? 'mr-0' : ''} ${isFullscreen ? 'bg-[#15161A]' : 'bg-[#15161A]'}`}
      >
        <div className="!pt-0 p-2 sm:p-3 md:p-4 lg:p-6 pr-0 md:pr-0 lg:pr-0 h-full overflow-y-auto pr-0">
      {/* Notification */}
      {notification && (
        <div className={`fixed top-4 right-4 z-50 p-3 sm:p-4 rounded-lg shadow-lg max-w-xs sm:max-w-sm ${
          notification.type === 'success' ? 'bg-green-500 text-white' :
          notification.type === 'error' ? 'bg-red-500 text-white' :
          notification.type === 'info' ? 'bg-blue-500 text-white' :
          'bg-gray-500 text-white'
        }`}>
          <div className="flex items-center gap-2">
            <span className="text-xs sm:text-sm font-medium">{notification.message}</span>
            <button
              onClick={() => {
                console.log('🔵 Notification close button clicked');
                setNotification(null);
              }}
              className="ml-auto text-white hover:text-gray-200"
            >
              ×
            </button>
          </div>
        </div>
      )}
      {/* Dashboard Header */}
      <div className="sticky top-0 z-20 -mx-2 sm:-mx-3 md:-mx-4 lg:-mx-6 xl:-mx-8 no-print pr-3">
        <div className="px-3 lg:px-6 h-[66px] bg-[#15161A] text-white border-b border-[#2D2D2D] backdrop-blur-sm">
          <div className="flex items-center h-full gap-2 w-full min-w-0">

            {/* Left sidebar collapse button */}
            <button
              type="button"
              onClick={onSidebarToggle}
              title="Collapse sidebar"
              className="bg-[#15161A] w-7 h-7 flex-shrink-0 flex items-center justify-center rounded hover:bg-white/10 transition-colors"
            >
              <img
                src={collapseSidebarImg}
                alt=""
                className="w-5 h-5 object-contain"
              />
            </button>

            {/* Title */}
            {isEditingTitle ? (
              <div className="flex items-center gap-1.5 flex-shrink-0">
                <input
                  ref={inputRef}
                  type="text"
                  value={tempTitle}
                  onChange={(e) => setTempTitle(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') handleTitleSave();
                    if (e.key === 'Escape') handleTitleCancel();
                  }}
                  className="text-[16px] font-semibold text-white border-b border-[#8E51FF] focus:outline-none bg-transparent max-w-[200px]"
                  maxLength={100}
                  autoFocus
                />
                <button onClick={handleTitleSave} className="text-green-500 hover:text-green-400">
                  <Check className="h-3.5 w-3.5" />
                </button>
                <button onClick={handleTitleCancel} className="text-red-500 hover:text-red-400">
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            ) : (
              <button
                onClick={() => canEdit && setIsEditingTitle(true)}
                className={`text-[15px] font-semibold text-white max-w-[520px] truncate whitespace-nowrap ${canEdit ? 'hover:text-slate-300' : 'cursor-default'}`}
                title={dashboardTitle}
              >
                {dashboardTitle}
              </button>
            )}

            {/* Tags */}
            <div className="relative flex-shrink-0" ref={tagDropdownRef}>
              <button
                type="button"
                onClick={() => setIsTagDropdownOpen(open => !open)}
                className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium border border-[#383838] bg-[#26272B] hover:bg-[#2d2f34] text-[#E5E7EB]"
              >
                {dashboardTags && dashboardTags.length > 0 ? (
                  <span className="truncate max-w-[80px]">{dashboardTags.join(', ')}</span>
                ) : (
                  <span className="text-[#68696C]">Untagged</span>
                )}
                <ChevronRight className={`text-[#68696C] ml-1 h-3 w-3 transition-transform ${isTagDropdownOpen ? 'rotate-90' : ''}`} />
              </button>
              {isTagDropdownOpen && (
                <div className="absolute z-50 mt-2 w-64 rounded-xs bg-[#26272B] shadow-lg border border-[#26272B] p-2">
                  <div className="mb-2">
                    <input
                      type="text"
                      value={newTagInput}
                      onChange={(e) => setNewTagInput(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') { e.preventDefault(); handleAddNewTag(); }
                      }}
                      placeholder="Search or add role..."
                      className="w-full px-2 py-1.5 border border-[#3a3a42] bg-[#1f2024] text-[#E5E7EB] rounded text-xs focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
                      disabled={!canEdit}
                    />
                  </div>
                  {dashboardTags.length > 0 && (
                    <div className="mb-2 pb-2 border-b border-[#3a3a42]">
                      <div className="text-xs text-[#9ca3af] mb-1">Selected:</div>
                      <div className="flex flex-wrap gap-1.5">
                        {dashboardTags.map((tag) => (
                          <div
                            key={tag}
                            onClick={() => {canEdit && toggleTagSelection(tag)}}
                            className={`flex items-center gap-2 px-2 py-1.5 rounded text-xs ${canEdit ? 'cursor-pointer hover:bg-[#2d2f34]' : 'cursor-not-allowed opacity-60'}`}
                          >
                            <div className="w-3 h-3 bg-purple-600 rounded flex items-center justify-center">
                              <Check className="w-2 h-2 text-white" />
                            </div>
                            <span className="text-[#E5E7EB] capitalize">{tag}</span>
                            {canEdit && (
                              <button
                                type="button"
                                onClick={(e) => {e.stopPropagation(); toggleTagSelection(tag)}}
                                className="text-[#9ca3af] hover:text-[#E5E7EB] ml-0.5"
                              >
                                <X className="w-3 h-3" />
                              </button>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                  <div className="max-h-32 overflow-y-auto mb-2">
                    {filterTags.map((tag) => {
                      const isSelected = dashboardTags.includes(tag);
                      return (
                        <div
                          key={tag}
                          onClick={() => canEdit && toggleTagSelection(tag)}
                          className={`flex items-center gap-2 px-2 py-1.5 rounded text-xs ${canEdit ? 'cursor-pointer hover:bg-[#2d2f34]' : 'cursor-not-allowed opacity-60'}`}
                        >
                          <div className={`w-3 h-3 border-2 rounded flex items-center justify-center ${isSelected ? 'bg-purple-600 border-purple-600' : 'border-[#4b4d55] bg-[#1f2024]'}`}>
                            {isSelected && <Check className="w-2 h-2 text-white" />}
                          </div>
                          <span className="text-[#E5E7EB] capitalize flex-1">{tag}</span>
                        </div>
                      );
                    })}
                  </div>
                  <button
                    type="button"
                    onClick={handleSavePermissions}
                    className={`w-full mt-2 px-3 py-1.5 rounded text-xs font-medium ${canEdit ? 'bg-[#8E51FF] text-white hover:bg-[#7c3aed]' : 'bg-[#2d2f34] text-[#71717a] cursor-not-allowed'}`}
                    disabled={!canEdit}
                  >
                    {canEdit ? 'Save Permissions' : 'No permissions to save'}
                  </button>
                </div>
              )}
            </div>

            {/* Spacer */}
            <div className="flex-1" />

            {/* More options dropdown */}
            <div className="relative" ref={moreMenuRef}>
              <button
                type="button"
                onClick={() => setIsMoreMenuOpen(v => !v)}
                className="w-7 h-7 rounded-full flex items-center justify-center transition-colors"
                title="More options"
              >
                <MoreHorizontal className="w-3.5 h-3.5 text-white" />
              </button>
              {isMoreMenuOpen && (
                <>
                  <div className="fixed inset-0 z-40" onClick={() => { setIsMoreMenuOpen(false); setShowDashboardRefreshSubmenu(false); }} />
                  <div className="absolute right-0 top-full mt-2 z-50 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl py-1 min-w-[200px]">
                    {canEdit && (
                      <button
                        onClick={() => { handleRefresh(); setIsMoreMenuOpen(false); setShowDashboardRefreshSubmenu(false); }}
                        disabled={isRefreshing}
                        className="w-full flex items-center gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34] disabled:opacity-50"
                      >
                        {isRefreshing
                          ? <div className="animate-spin rounded-full h-3.5 w-3.5 border-b-2 border-white flex-shrink-0" />
                          : <RefreshCcw className="h-3.5 w-3.5 flex-shrink-0" />
                        }
                        Refresh
                      </button>
                    )}
                    {canEdit && (
                      <div className="relative" ref={dashboardRefreshSubmenuRef}>
                        <button
                          onClick={() => setShowDashboardRefreshSubmenu(v => !v)}
                          className="w-full flex items-center justify-between gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34]"
                        >
                          <div className="flex items-center gap-2.5">
                            <svg className="h-3.5 w-3.5 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                            Auto Refresh
                          </div>
                          <div className="flex items-center gap-1">
                            {dashboardRefreshSettings?.dashboard_refresh_interval_minutes != null && (
                              <span className="text-xs text-[#8E51FF]">
                                {dashboardRefreshSettings.dashboard_refresh_interval_minutes >= 60
                                  ? `${dashboardRefreshSettings.dashboard_refresh_interval_minutes / 60}h`
                                  : `${dashboardRefreshSettings.dashboard_refresh_interval_minutes}m`}
                              </span>
                            )}
                            <svg className="h-3 w-3 text-[#9ca3af]" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" /></svg>
                          </div>
                        </button>
                        {showDashboardRefreshSubmenu && (
                          <div className="absolute right-full top-0 mr-1 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl py-1 min-w-[150px] z-60">
                            {[
                              { label: 'Manual', value: null },
                              { label: '15 min', value: 15 },
                              { label: '30 min', value: 30 },
                              { label: '1 hr', value: 60 },
                              { label: '2 hr', value: 120 },
                              { label: '6 hr', value: 360 },
                              { label: '12 hr', value: 720 },
                              { label: '24 hr', value: 1440 },
                            ].map(({ label, value }) => {
                              const current = dashboardRefreshSettings?.dashboard_refresh_interval_minutes ?? null;
                              const isActive = current === value;
                              return (
                                <button
                                  key={label}
                                  onClick={() => {
                                    handleDashboardRefreshIntervalChange(value);
                                    setShowDashboardRefreshSubmenu(false);
                                    setIsMoreMenuOpen(false);
                                  }}
                                  className={`w-full flex items-center justify-between px-3 py-2 text-sm hover:bg-[#2d2f34] ${isActive ? 'text-[#8E51FF]' : 'text-[#E5E7EB]'}`}
                                >
                                  {label}
                                  {isActive && <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" /></svg>}
                                </button>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    )}
                    {currentDashboard && (
                      <button
                        onClick={async () => {
                          try {
                            await pinDashboard(currentDashboard.id).unwrap();
                            showToast('success', currentDashboard.is_pinned ? 'Dashboard unpinned' : 'Dashboard pinned');
                          } catch {
                            showToast('error', 'Failed to update pin');
                          }
                          setIsMoreMenuOpen(false);
                        }}
                        className="w-full flex items-center gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34]"
                      >
                        {currentDashboard.is_pinned
                          ? <PinOff className="h-3.5 w-3.5 text-[#8E51FF] flex-shrink-0" strokeWidth={1.5} />
                          : <Pin className="h-3.5 w-3.5 rotate-45 text-white/60 flex-shrink-0" strokeWidth={1.5} />
                        }
                        {currentDashboard.is_pinned ? 'Unpin' : 'Pin'}
                      </button>
                    )}
                    {canEdit && currentDashboard && (
                      <button
                        onClick={async () => {
                          setIsMoreMenuOpen(false);
                          const dashboardData = {
                            dashboard_id: currentDashboard.id,
                            name: dashboardTitle,
                            description: currentDashboard.description || '',
                            layout_config: {
                              ...(currentDashboard.layout_config || {
                                template: currentLayout,
                                grid: `${layoutTemplates[currentLayout].columns}-column`,
                                breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
                              }),
                            },
                            widgets: Object.values(widgets).map(widget => {
                              const chartType = widgetChartTypes[widget.id] || widget.chart?.type || widget.chart?.chart_type || widget.chart?.plot_type || 'bar';
                              const widgetType = ['metric', 'gauge'].includes(String(chartType).toLowerCase()) ? 'metric' : 'chart';
                              return ({
                                chart_id: widget.chart?.id || null,
                                widget_type: widgetType,
                                title: widget.title,
                                position_x: widget.position.x,
                                position_y: widget.position.y,
                                width: widget.size.width,
                                height: widget.size.height,
                                widget_config: {
                                  chart_type: chartType,
                                  show_legend: true,
                                  size_preset: widget.sizePreset,
                                  chart_data: widget.chart?.chart_data || widget.chart || null,
                                  ...(widget.widget_config?.x_axis_label && { x_axis_label: widget.widget_config.x_axis_label }),
                                  ...(widget.widget_config?.y_axis_label && { y_axis_label: widget.widget_config.y_axis_label })
                                }
                              });
                            })
                          };
                          try {
                            const result = await saveDashboard(dashboardData).unwrap();
                            if (result.widgets && result.widgets.length > 0) {
                              const newChartTypes = {};
                              result.widgets.forEach((widget) => {
                                if (widget.widget_config?.chart_type) newChartTypes[widget.id] = widget.widget_config.chart_type;
                              });
                              setWidgetChartTypes(newChartTypes);
                            }
                            handleSaveDashboard(result);
                            const savedDashboardId = result.id ?? currentDashboard.id;
                            ;(async () => {
                              const cleanupStyle = document.createElement('style');
                              cleanupStyle.id = 'cover-preview-cleanup';
                              cleanupStyle.textContent = `.cover-preview-capture .react-grid-item{background:transparent!important;border:none!important;outline:none!important;box-shadow:none!important}.cover-preview-capture .react-resizable-handle,.cover-preview-capture button,.cover-preview-capture [class*="no-print"]{display:none!important}`;
                              const el = gridPreviewRef.current;
                              if (!el) return;
                              document.head.appendChild(cleanupStyle);
                              el.classList.add('cover-preview-capture');
                              const captureW = el.scrollWidth || el.offsetWidth;
                              const captureH = el.scrollHeight || el.offsetHeight;
                              const canvas = await toCanvas(el, { backgroundColor: '#000000', pixelRatio: 1, skipFonts: true, width: captureW, height: captureH, style: { height: `${captureH}px`, overflow: 'visible' } });
                              const dataUrl = canvas.toDataURL('image/png');
                              el.classList.remove('cover-preview-capture');
                              document.head.removeChild(cleanupStyle);
                              if (!dataUrl || !dataUrl.startsWith('data:image/')) return;
                              const { dashboard_cover_url } = await postDashboardCoverPreview({ dashboard_cover: dataUrl }).unwrap();
                              await updateDashboardCover({ dashboard_id: savedDashboardId, dashboard_cover: dashboard_cover_url }).unwrap();
                            })();
                            setPositionsModified(false);
                            setHasUnsavedChanges(false);
                            if (typeof window !== 'undefined') {
                              window.dispatchEvent(new CustomEvent('alertNotification', { detail: { type: 'GENERIC_SUCCESS', data: { message: 'Dashboard saved successfully!', timestamp: new Date().toISOString() } } }));
                            }
                          } catch (error) {
                            const detail = error?.data?.detail || error?.detail || error?.message || '';
                            const isPermissionError = String(detail).toLowerCase().includes('insufficient permissions');
                            if (typeof window !== 'undefined') {
                              window.dispatchEvent(new CustomEvent('alertNotification', { detail: { type: 'GENERIC_ERROR', data: { message: isPermissionError ? (detail || "You don't have permission to save this dashboard.") : 'Failed to save dashboard. Please try again.', timestamp: new Date().toISOString() } } }));
                            }
                          }
                        }}
                        className="w-full flex items-center gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34]"
                      >
                        <Save className="h-3.5 w-3.5 flex-shrink-0" />
                        Save
                      </button>
                    )}
                    <button
                      onClick={() => { downloadDashboardPdfRef.current?.(); setIsMoreMenuOpen(false); }}
                      disabled={isDownloadingPdf}
                      className="w-full flex items-center gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34] disabled:opacity-50"
                    >
                      <Download className="h-3.5 w-3.5 flex-shrink-0" />
                      Download PDF
                    </button>
                    <button
                      onClick={() => { toggleFullscreen(); setIsMoreMenuOpen(false); }}
                      className="w-full flex items-center gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34]"
                    >
                      {isFullscreen
                        ? <Minimize className="h-3.5 w-3.5 flex-shrink-0" strokeWidth={1.5} />
                        : <Maximize className="h-3.5 w-3.5 flex-shrink-0" strokeWidth={1.5} />
                      }
                      {isFullscreen ? 'Exit Fullscreen' : 'Fullscreen'}
                    </button>
                    {currentDashboard && (
                      <button
                        onClick={async () => {
                          setIsMoreMenuOpen(false);
                          if (!selectedDashboardId) return;
                          setIsLoadingSummary(true);
                          setShowAISummary(true);
                          try {
                            const summaryData = await getDashboardSummary(selectedDashboardId);
                            const summaries = Array.isArray(summaryData)
                              ? summaryData.map((item) => ({
                                  widgetId: item.widget_id || item.widgetId || item.id,
                                  title: item.title || 'Untitled widget',
                                  subtitle: item.subtitle || item.description || '',
                                  periodLabel: item.period_label || item.periodLabel,
                                  headline: item.headline || item.title,
                                  longSummary: item.long_summary || item.longSummary || item.summary,
                                  bullets: item.bullets || item.top_contributors || [],
                                  highlightValue: item.highlight_value || item.highlightValue,
                                  highlightDeltaDirection: item.highlight_delta_direction || item.highlightDeltaDirection,
                                }))
                              : [];
                            setAiSummaries(summaries);
                          } catch {
                            setAiSummaries(Object.values(widgets || {}).map((w) => ({
                              widgetId: w.id,
                              title: w.title || w.chart?.title || w.chart_data?.title || 'Untitled widget',
                              subtitle: w.description || w.chart?.prompt || 'AI will generate a narrative summary for this widget.',
                            })));
                          } finally {
                            setIsLoadingSummary(false);
                          }
                        }}
                        disabled={isLoadingSummary}
                        className="w-full flex items-center gap-2.5 px-3 py-2 text-sm text-[#E5E7EB] hover:bg-[#2d2f34] disabled:opacity-50"
                      >
                        <Star className="h-3.5 w-3.5 flex-shrink-0" />
                        AI Summary
                      </button>
                    )}
                  </div>
                </>
              )}
            </div>
            {/* Activity Log */}
            <button
              type="button"
              onClick={() => setIsActivityLogOpen(true)}
              className="w-7 h-7 rounded-full flex items-center justify-center transition-colors hover:bg-white/10"
              title="Activity log"
            >
              <History className="w-3.5 h-3.5 text-white" />
            </button>

            {/* Schedule Email */}
            {canEdit && (
              <button
                type="button"
                onClick={() => setShowScheduleEmailModal(true)}
                className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-[#26272B] border border-[#383838] text-[#E5E7EB] hover:bg-[#2e2f34] transition-colors"
                title="Schedule dashboard email"
              >
                <Calendar className="w-3 h-3 flex-shrink-0" />
                Schedule
              </button>
            )}

            {/* Share */}
            <div className="relative">
              <button
                type="button"
                onClick={() => setIsShareModalOpen((v) => !v)}
                className="w-7 h-7 rounded-full flex items-center justify-center transition-colors"
                title="Share dashboard"
              >
                <Share2 className="w-3.5 h-3.5 text-white" />
              </button>
              {isShareModalOpen && (
                <>
                  <div className="fixed inset-0 z-40" onClick={() => setIsShareModalOpen(false)} />
                  <div className="absolute right-0 top-full mt-2 z-50 w-44 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl p-3 flex flex-col items-center gap-1.5">
                    <div className="absolute -top-1.5 right-2.5 w-3 h-3 bg-[#1f2024] border-l border-t border-[#383838] rotate-45" />
                    <Share2 className="w-4 h-4 text-[#C4A7FF]" />
                    <p className="text-xs font-semibold text-white">Coming Soon</p>
                    <p className="text-[11px] text-gray-400 text-center leading-4">Sharing will be available soon!</p>
                  </div>
                </>
              )}
            </div>

            

            {/* Edit mode toggle */}
            {canEdit && (
              <button
                onClick={handleEditModeToggle}
                className={`w-7 h-7 rounded-full flex items-center justify-center transition-colors ${
                  isEditMode
                    ? ' text-[#8E51FF]'
                    : ' text-white'
                }`}
                title={isEditMode ? 'Exit edit mode' : 'Edit mode'}
              >
                <img src={editButtonImg} alt="Edit mode" className="w-3.5 h-3.5 object-contain" />
              </button>
            )}

            {/* Divider */}
            <div className="w-px h-5 bg-[#3a3a42] flex-shrink-0" />
            

            {/* User avatar */}
            <div className="w-7 h-7 rounded-full overflow-hidden bg-[#101a2b] flex items-center justify-center flex-shrink-0">
              <img
                src={resolveUserAvatar(user, '/proactive.png')}
                alt="Avatar"
                className="w-full h-full object-cover"
                onError={(e) => {
                  e.currentTarget.src = '/proactive.png';
                }}
              />
            </div>
            
            {/* collapse sidebar button */}
            <button
              onClick={() => setIsAIChatCollapsed(v => !v)}
              className="w-7 h-7 rounded-full flex items-center justify-center transition-colors"
              title="Collapse sidebar"
            >
              <img src={collapseSidebarImg} alt="" className="w-5 h-5 object-contain rotate-180" />
            </button>

          </div>
        </div>
      </div>
      {/* Dashboard Title */}
      <div className="mt-7 mb-3 pr-2 sm:pr-3 md:pr-4 lg:pr-6 no-print">
        <h1 className="text-[32px] font text-white truncate max-w-md" title={dashboardTitle}>
          {dashboardTitle}
        </h1>
      </div>

      {/* Dashboard Controls - REMOVED: toolbar moved to header */}
      <div className="hidden">
        <div className="flex items-center justify-between mb-4">
          {/* Dashboard Title with Edit Functionality */}
          <div className="flex items-center space-x-2">
            {isEditingTitle ? (
              <div className="flex items-center space-x-2">
                <input
                  ref={inputRef}
                  type="text"
                  value={tempTitle}
                  onChange={(e) => setTempTitle(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') handleTitleSave();
                    if (e.key === 'Escape') handleTitleCancel();
                  }}
                  className="text-[32px] font-bold text-white border-b-2 border-[#8E51FF] focus:outline-none bg-transparent max-w-md"
                  placeholder="Enter dashboard name"
                  maxLength={100}
                  autoFocus
                />
                <button
                  onClick={handleTitleSave}
                  className="text-green-600 hover:text-green-800"
                  title="Save title"
                >
                  <Check className="h-4 w-4" />
                </button>
                <button
                  onClick={handleTitleCancel}
                  className="text-red-600 hover:text-red-800"
                  title="Cancel editing"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            ) : (
              <div className="flex items-center space-x-4">
                <div className="flex items-center space-x-2">
                  <h1
                    className="text-[32px] font-semibold text-white truncate max-w-md"
                    title={dashboardTitle}
                  >
                    {dashboardTitle}
                  </h1>
                  {canEdit && (
                    <button
                    onClick={() => setIsEditingTitle(true)}
                    className="text-gray-500 hover:text-gray-700"
                    title="Edit dashboard title"
                  >
                    <Edit3 className="h-4 w-4" />
                  </button>
                  )}
                </div>

                {/* Dashboard Tags */}

                <div className="relative" ref={tagDropdownRef2}>
                  <button
                    type="button"
                    onClick={() => setIsTagDropdownOpen((open) => !open)}
                    className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium border border-[#3a3a42] bg-[#25262A] hover:bg-[#2d2f34] text-[#E5E7EB]"
                  >
                    {dashboardTags && dashboardTags.length > 0 ? (
                      <span className="truncate max-w-xs">
                        {dashboardTags.join(', ')}
                      </span>
                    ) : (
                      <span className="text-[#9ca3af]">Untagged</span>
                    )}
                    <ChevronRight className={`ml-1 h-3 w-3 transition-transform ${isTagDropdownOpen ? 'rotate-90' : ''}`} />
                  </button>

                  {isTagDropdownOpen && (
                    <div className="absolute z-50 mt-2 w-64 rounded-md bg-[#25262A] shadow-lg border border-[#3a3a42] p-2">
                      {/* Search input */}
                      <div className="mb-2">
                        <input
                          type="text"
                          value={newTagInput}
                          onChange={(e) => setNewTagInput(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault();
                              handleAddNewTag();
                            }
                          }}
                          placeholder="Search or add role..."
                          className="w-full px-2 py-1.5 border border-[#3a3a42] bg-[#1f2024] text-[#E5E7EB] rounded text-xs focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
                          disabled={!canEdit}
                        />
                      </div>

                      {/* Selected tags as chips */}
                      {dashboardTags.length > 0 && (
                        <div className="mb-2 pb-2 border-b border-[#3a3a42]">
                          <div className="text-xs text-[#9ca3af] mb-1">Selected:</div>
                          <div className="flex flex-wrap gap-1.5">
                            {dashboardTags.map((tag) => (
                              <div
                              key={tag}
                              onClick={() =>{canEdit && toggleTagSelection(tag)}}
                              className={`flex items-center gap-2 px-2 py-1.5 rounded text-xs
                                ${canEdit ? 'cursor-pointer hover:bg-[#2d2f34]' : 'cursor-not-allowed opacity-60'}
                              `}
                            >
                            
                                <div className="w-3 h-3 bg-purple-600 rounded flex items-center justify-center">
                                  <Check className="w-2 h-2 text-white" />
                                </div>
                                <span className="text-[#E5E7EB] capitalize">{tag}</span>
                                {canEdit && (
                                  <button
                                  type="button"
                                  onClick={(e) =>{e.stopPropagation(); toggleTagSelection(tag)}}
                                  className="text-[#9ca3af] hover:text-[#E5E7EB] ml-0.5"
                                >
                                  <X className="w-3 h-3" />
                                </button>
                                )}
                              </div>
                            ))}
                          </div>
                        </div>
                      )}

                      {/* Available tags list (filtered) */}
                      <div className="max-h-32 overflow-y-auto mb-2">
                        {filterTags.map((tag) => {
                          const isSelected = dashboardTags.includes(tag);
                          return (
                            <div
                              key={tag}
                              onClick={() => canEdit && toggleTagSelection(tag)}
                              className={`flex items-center gap-2 px-2 py-1.5 rounded text-xs
                                ${canEdit ? 'cursor-pointer hover:bg-[#2d2f34]' : 'cursor-not-allowed opacity-60'}
                              `}
                            >
                              <div className={`w-3 h-3 border-2 rounded flex items-center justify-center ${
                                isSelected 
                                  ? 'bg-purple-600 border-purple-600' 
                                  : 'border-[#4b4d55] bg-[#1f2024]'
                              }`}>
                                {isSelected && <Check className="w-2 h-2 text-white" />}
                              </div>
                              <span className="text-[#E5E7EB] capitalize flex-1">{tag}</span>
                            </div>
                          );
                        })}
                      </div>

                      {/* Save Permissions button */}
                      <button
                        type="button"
                        onClick={handleSavePermissions}
                        className={
                          `w-full mt-2 px-3 py-1.5 rounded text-xs font-medium
                          ${canEdit
                            ? 'bg-[#8E51FF] text-white hover:bg-[#7c3aed]'
                            : 'bg-[#2d2f34] text-[#71717a] cursor-not-allowed'
                        }`}
                        disabled={!canEdit}

                      >
                        {canEdit ? 'Save Permissions' : 'No permissions to save'}
                      </button>
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>

          {/* Action Buttons */}
          <div className="flex items-center space-x-3">
            {/* Edit Mode Toggle */}
            {canEdit && (
              <button
              onClick={handleEditModeToggle}
              className={`flex items-center space-x-2 rounded-lg transition-opacity text-sm border border-[#3a3a42] bg-[#25262A] hover:bg-[#2d2f34] ${
                isEditMode
                  ? 'bg-transparent'
                  : 'bg-transparent'
              }`}
            >
              <img src={editImg} alt="" width={45} className="brightness-0 invert" />
              {/* <span>{isEditMode ? 'Exit Edit' : 'Edit Mode'}</span> */}
            </button>
            )}
            {/* Refresh Dashboard (instant) */}
            {canEdit && (
              <button
              onClick={handleRefresh}
              disabled={isRefreshing}
              className="flex items-center space-x-2 text-white border border-[#3a3a42] bg-[#25262A] rounded-lg hover:bg-[#2d2f34] disabled:cursor-not-allowed text-sm transition-opacity"
              title="Refresh dashboard now"
            >
              {isRefreshing ? (
                <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-white"></div>
              ) : (
                <img src={refreshImg} alt="" width={45} className="brightness-0 invert" />
              )}
            </button>

            )}
            {/* Fullscreen Toggle */}
            <button
              onClick={toggleFullscreen}
              className="border border-white p-1 flex items-center space-x-2 text-[#E5E7EB] bg-[#25262A] rounded-lg hover:bg-[#2d2f34] transition-colors text-sm"
              title={isFullscreen ? 'Exit fullscreen' : 'Enter fullscreen'}
            >
              {isFullscreen ? (
                <Minimize className="h-6 w-8 text-[#E5E7EB]" strokeWidth={1.5} />
              ) : (
                <Maximize className="h-6 w-8 text-[#E5E7EB]" strokeWidth={1.5} />
              )}
            </button>


            {/* Pin Dashboard Button */}
            {currentDashboard && (
              <button
                onClick={async () => {
                  try {
                    await pinDashboard(currentDashboard.id).unwrap();
                    showToast('success', currentDashboard.is_pinned ? 'Dashboard unpinned' : 'Dashboard pinned');
                  } catch {
                    showToast('error', 'Failed to update pin');
                  }
                }}
                className="flex items-center border border-white bg-[#25262A] rounded-lg hover:bg-[#2d2f34] transition-colors p-2"
                title={currentDashboard.is_pinned ? 'Unpin dashboard' : 'Pin dashboard'}
              >
                {currentDashboard.is_pinned
                  ? <PinOff className="h-5 w-5 text-[#8E51FF]" strokeWidth={1.5} />
                  : <Pin className="h-5 w-5 rotate-45 text-white/60" strokeWidth={1.5} />
                }
              </button>
            )}

            {/* Save Dashboard Button */}
            {canEdit && (
              currentDashboard && (
                <button
                  onClick={async () => {
                    console.log('🔵 Save button clicked');
                    console.log('🔵 Current dashboard:', currentDashboard);
                    console.log('🔵 Dashboard title:', dashboardTitle);
                    console.log('🔵 Widgets count:', Object.keys(widgets).length);
                    
                    // Trigger save through the existing save mechanism
                    const dashboardData = {
                      dashboard_id: currentDashboard.id,
                      name: dashboardTitle,
                      description: currentDashboard.description || '',
                      layout_config: {
                        ...(currentDashboard.layout_config || {
                          template: currentLayout,
                          grid: `${layoutTemplates[currentLayout].columns}-column`,
                          breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
                        }),
                        // Persist dashboard-level tags in layout_config
                        // tags: dashboardTags || []
                      },
                      widgets: Object.values(widgets).map(widget => {
                        const chartType = widgetChartTypes[widget.id] || widget.chart?.type || widget.chart?.chart_type || widget.chart?.plot_type || 'bar';
                        const widgetType = ['metric', 'gauge'].includes(String(chartType).toLowerCase()) ? 'metric' : 'chart';
                        return ({
                        chart_id: widget.chart?.id || null,
                        widget_type: widgetType,
                        title: widget.title,
                        position_x: widget.position.x,
                        position_y: widget.position.y,
                        width: widget.size.width,
                        height: widget.size.height,
                        widget_config: {
                          chart_type: chartType,
                          show_legend: true,
                          size_preset: widget.sizePreset,
                          chart_data: widget.chart?.chart_data || widget.chart || null,
                          // Preserve axis labels if they exist
                          ...(widget.widget_config?.x_axis_label && { x_axis_label: widget.widget_config.x_axis_label }),
                          ...(widget.widget_config?.y_axis_label && { y_axis_label: widget.widget_config.y_axis_label })
                        }
                      })})
                    };
                    
                    console.log('🔵 Dashboard data to save:', dashboardData);

                    try {
                      console.log('🔵 Calling saveDashboard mutation...');
                      const result = await saveDashboard(dashboardData).unwrap();
                      console.log('🔵 Save successful, result:', result);
                      console.log('🔵 Result data:', result.data);
                      console.log('🔵 Result meta:', result.meta);
                      console.log('🔵 Result keys:', Object.keys(result));
                      console.log('🔵 Full result structure:', JSON.stringify(result, null, 2));
                      
                      // Update widgetChartTypes with new widget IDs from the response
                      if (result.widgets && result.widgets.length > 0) {
                        const newChartTypes = {};
                        result.widgets.forEach((widget) => {
                          if (widget.widget_config?.chart_type) {
                            newChartTypes[widget.id] = widget.widget_config.chart_type;
                          }
                        });
                        setWidgetChartTypes(newChartTypes);
                        console.log('🔵 Updated widgetChartTypes with new IDs:', newChartTypes);
                      }
                      
                      handleSaveDashboard(result);
                      console.log('🔵 handleSaveDashboard called');

                      // Capture viewport preview and upload cover (fire-and-forget, non-blocking)
                      const savedDashboardId = result.id ?? currentDashboard.id;
                      ;(async () => {
                        const cleanupStyle = document.createElement('style');
                        cleanupStyle.id = 'cover-preview-cleanup';
                        cleanupStyle.textContent = `
                          /* grid item: kill the white background and any border */
                          .cover-preview-capture .react-grid-item {
                            background: transparent !important;
                            border: none !important;
                            outline: none !important;
                            box-shadow: none !important;
                          }
                          /* widget container div (rounded-2xl border border-white/60) */
                          .cover-preview-capture .react-grid-item > div:first-child {
                            border: none !important;
                            outline: none !important;
                            box-shadow: none !important;
                          }
                          /* ChartContainer inner wrapper */
                          .cover-preview-capture .react-grid-item .rounded-2xl {
                            border: none !important;
                            outline: none !important;
                            box-shadow: none !important;
                          }
                          /* hide all buttons, resize & drag handles */
                          .cover-preview-capture button,
                          .cover-preview-capture .react-resizable-handle,
                          .cover-preview-capture .widget-drag-handle {
                            display: none !important;
                          }
                        `;
                        try {
                          const el = gridPreviewRef.current;
                          if (!el) return;
                          document.head.appendChild(cleanupStyle);
                          el.classList.add('cover-preview-capture');
                          const rect = el.getBoundingClientRect();
                          const captureW = el.scrollWidth || el.offsetWidth;
                          const captureH = el.scrollHeight || el.offsetHeight;
                          const canvas = await toCanvas(el, {
                            backgroundColor: '#000000',
                            pixelRatio: 1,
                            skipFonts: true,
                            width: captureW,
                            height: captureH,
                            style: { height: `${captureH}px`, overflow: 'visible' },
                          });
                          const dataUrl = canvas.toDataURL('image/png');
                          el.classList.remove('cover-preview-capture');
                          document.head.removeChild(cleanupStyle);
                          if (!dataUrl || !dataUrl.startsWith('data:image/')) {
                            throw new Error(`capture returned invalid data URL: "${dataUrl?.slice(0, 80)}"`);
                          }
                          const { dashboard_cover_url } = await postDashboardCoverPreview({ dashboard_cover: dataUrl }).unwrap();
                          await updateDashboardCover({ dashboard_id: savedDashboardId, dashboard_cover: dashboard_cover_url }).unwrap();
                        } catch (coverErr) {
                          console.warn('🟡 Cover preview upload failed:', coverErr);
                          gridPreviewRef.current?.classList.remove('cover-preview-capture');
                          if (document.getElementById('cover-preview-cleanup')) {
                            document.head.removeChild(cleanupStyle);
                          }
                          showToast('GENERIC_ERROR', 'Preview image generation failed');
                        }
                      })();

                      // Reset positions modified flag after successful save
                      setPositionsModified(false);
                      setHasUnsavedChanges(false);
                      
                      // Simple success feedback
                      if (typeof window !== 'undefined') {
                        window.dispatchEvent(new CustomEvent('alertNotification', {
                          detail: {
                            type: 'GENERIC_SUCCESS',
                            data: {
                              message: 'Dashboard saved successfully!',
                              timestamp: new Date().toISOString(),
                            },
                          },
                        }));
                      }
                    } catch (error) {
                      console.error('🔴 Failed to save dashboard:', error);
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
                  }}
                  className="flex items-center space-x-2 text-white border border-[#3a3a42] bg-[#25262A] rounded-lg hover:bg-[#2d2f34] transition-colors text-sm"
                  title="Save dashboard"
                >
                  <img src={saveImg} alt="" width={45} className="brightness-0 invert" />
                </button>
              ))}


            {/* AI Summary Button */}
            {currentDashboard && (
              <button
                onClick={async () => {
                  if (!selectedDashboardId) return;
                  
                  setIsLoadingSummary(true);
                  setShowAISummary(true);
                  
                  try {
                    const summaryData = await getDashboardSummary(selectedDashboardId);
                    
                    // Transform the response to match the expected format
                    const summaries = Array.isArray(summaryData) 
                      ? summaryData.map((item) => ({
                          widgetId: item.widget_id || item.widgetId || item.id,
                          title: item.title || 'Untitled widget',
                          subtitle: item.subtitle || item.description || '',
                          periodLabel: item.period_label || item.periodLabel,
                          headline: item.headline || item.title,
                          longSummary: item.long_summary || item.longSummary || item.summary,
                          bullets: item.bullets || item.top_contributors || [],
                          highlightValue: item.highlight_value || item.highlightValue,
                          highlightDeltaDirection: item.highlight_delta_direction || item.highlightDeltaDirection,
                        }))
                      : [];
                    
                    setAiSummaries(summaries);
                  } catch (error) {
                    console.error('Error fetching dashboard summary:', error);
                    // Fallback to widget list if summary endpoint fails
                    const summaries = Object.values(widgets || {}).map((w) => ({
                      widgetId: w.id,
                      title: w.title || w.chart?.title || w.chart_data?.title || 'Untitled widget',
                      subtitle:
                        w.description ||
                        w.chart?.prompt ||
                        'AI will generate a narrative summary for this widget.',
                    }));
                    setAiSummaries(summaries);
                  } finally {
                    setIsLoadingSummary(false);
                  }
                }}
                className="border border-white p-1 flex items-center space-x-2 text-[#E5E7EB] bg-[#25262A] rounded-lg hover:bg-[#2d2f34] transition-colors text-sm"
                title="AI highlights for this dashboard"
                disabled={isLoadingSummary}
              >
                <Star className="h-6 w-8 text-[#E5E7EB]" strokeWidth={1.5} />
              </button>
            )}

            {/* AI Assistant Button */}
            {currentDashboard && (
              <button
                onClick={() => setShowAIChat(true)}
                className="flex items-center space-x-2 hover:opacity-60 bg-transparent text-white rounded-lg transition-opacity text-sm"
                title="Ask AI about this dashboard"
              >
                <img src={chatAllyButton} width={156} alt="" />
              </button>
            )}
          </div>
        </div>
      </div>

      {/* Advanced Configuration Panel */}
      {showAdvancedConfig && selectedWidget && (
        <WidgetConfigPanel
          widget={widgets[selectedWidget]}
          onUpdateWidget={handleUpdateWidget}
          onClose={() => setShowAdvancedConfig(false)}
          widgetSizes={widgetSizes}
        />
      )}



      {/* Dashboard Canvas */}
      {isInitialDashboardLoading ? (
        // While the dashboard and its charts are loading, always show skeletons first
        <div
          className="relative w-full min-h-[calc(100vh-100px)] pb-2 overflow-hidden"
        >
          <div
            className="w-full h-full"
            style={{
              padding: `${layoutTemplates[currentLayout].containerPadding[1]}px ${layoutTemplates[currentLayout].containerPadding[0]}px`
            }}
          >
            <div
              className="grid gap-4 w-full"
              style={{
                gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))',
                gridAutoRows: '300px',
                gap: '16px'
              }}
            >
              {(widgetList.length > 0 ? widgetList.slice(0, 9) : Array(6).fill(null)).map((widget, index) => (
                <div
                  key={`initial-skeleton-${widget?.id || index}-${index}`}
                  className="bg-[#25262A] rounded-2xl border border-[#383838] overflow-hidden shadow-sm"
                >
                  {/* Skeleton Header */}
                  <div className="p-4 border-b border-[#383838]">
                    <div className="h-5 bg-[#35363b] rounded w-1/2"></div>
                  </div>

                  {/* Skeleton Content */}
                  <div className="p-4 h-full">
                    <div className="space-y-3 h-full flex flex-col">
                      <div className="h-4 bg-[#35363b] rounded w-3/4"></div>
                      <div className="h-4 bg-[#35363b] rounded w-full"></div>
                      <div className="h-4 bg-[#35363b] rounded w-5/6"></div>
                      <div className="flex-1 bg-[#2c2d31] rounded mt-4"></div>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      ) : !currentDashboard ? (
        <div className="flex items-center justify-center h-48 md:h-64">
          <div className="text-center px-4">
            <div className="w-12 h-12 md:w-16 md:h-16 bg-gray-100 rounded-full flex items-center justify-center mx-auto mb-3 md:mb-4">
              <Grid3X3 className="w-6 h-6 md:w-8 md:h-8 text-gray-400" />
            </div>
            <h3 className="text-base md:text-lg font-medium text-gray-900 mb-2">No dashboards found</h3>
            <p className="text-sm md:text-base text-gray-500 mb-3 md:mb-4">Create a dashboard to get started</p>
          </div>
        </div>
      ) : !isInitialDashboardLoading &&
          widgetList.length === 0 && 
          (!dashboardDetails || !Array.isArray(dashboardDetails.widgets) || dashboardDetails.widgets.length === 0) ? (
        <div className="flex items-center justify-center h-48 md:h-64">
          <div className="text-center px-4">
            <div className="w-20 h-20 md:w-24 md:h-24 bg-[#1e1f25] border border-[#383838] rounded-full flex items-center justify-center mx-auto mb-3 md:mb-4">
              <Grid3X3 className="w-10 h-10 md:w-12 md:h-12 text-[#7B61FF]" />
            </div>
            <h3 className="text-base md:text-lg font-medium text-gray-200 mb-2">No charts yet</h3>
            <p className="text-sm md:text-base text-gray-500 mb-3 md:mb-4">Create and save charts from the Chat or Database Explorer to see them here</p>
          </div>
        </div>
      ) : (
        <div
          className={`relative w-full min-h-[calc(100vh-100px)] pb-16 ${
            isRefreshing ? 'overflow-hidden' : ''
          }`}
        >
          {/* Simple loading overlay for dashboard refresh */}
          {isRefreshing && (
            <div className="absolute inset-0 bg-[#0b0b0f]/80 flex items-center justify-center z-50 rounded-xl">
              <div className="flex flex-col items-center">
                <div className="animate-spin rounded-full h-10 w-10 border-b-2 border-[#8E51FF] mb-3"></div>
                <p className="text-sm font-medium text-gray-200">
                  {refreshStatusText || 'Refreshing dashboard...'}
                </p>
              </div>
            </div>
          )}
          
          {/* Skeleton Loading - shown while dashboard is refreshing */}
          {isRefreshing && (
            <div className="absolute inset-0 bg-black z-40" style={{ 
              padding: `${layoutTemplates[currentLayout].containerPadding[1]}px ${layoutTemplates[currentLayout].containerPadding[0]}px`
            }}>
              <div className="grid gap-4 w-full" style={{
                gridTemplateColumns: `repeat(auto-fit, minmax(300px, 1fr))`,
                gridAutoRows: '300px',
                gap: '16px'
              }}>
                {/* Show skeleton for existing widgets or default placeholders */}
                {(widgetList.length > 0 ? widgetList.slice(0, 9) : Array(6).fill(null)).map((widget, index) => (
                  <div
                    key={`skeleton-${widget?.id || index}-${index}`}
                    className="bg-[#25262A] !rounded-2xl border border-[#383838] overflow-hidden shadow-sm bashboard-box"
                  >
                    {/* Skeleton Header */}
                    <div className="p-4 border-b border-[#383838]">
                      <div className="h-5 bg-[#35363b] rounded w-1/2"></div>
                    </div>
                    
                    {/* Skeleton Content */}
                    <div className="p-4 h-full">
                      <div className="space-y-3 h-full flex flex-col">
                        <div className="h-4 bg-[#35363b] rounded w-3/4"></div>
                        <div className="h-4 bg-[#35363b] rounded w-full"></div>
                        <div className="h-4 bg-[#35363b] rounded w-5/6"></div>
                        <div className="flex-1 bg-[#2c2d31] rounded mt-4"></div>
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
          
          {!isRefreshing && (
          <div ref={gridPreviewRef} className='pranayclass' style={{
            opacity: isLayoutReady ? 1 : 0,
            transition: 'opacity 200ms ease-in',
            visibility: isLayoutReady ? 'visible' : 'hidden'
          }}>
          <ResponsiveGridLayout
            className="layout !h-auto"
            layouts={layouts}
            breakpoints={breakpoints}
            cols={cols}
            rowHeight={layoutTemplates[currentLayout].rowHeight}
            margin={layoutTemplates[currentLayout].margin}
            containerPadding={layoutTemplates[currentLayout].containerPadding}
            onLayoutChange={handleLayoutChange}
            onBreakpointChange={handleBreakpointChange}
            isDraggable={isEditMode}
            isResizable={isEditMode}
            draggableHandle=".widget-drag-handle"
            resizeHandles={['se', 'sw', 'ne', 'nw', 'n', 's', 'e', 'w']}
          >
            {widgetList.filter(widget => {
              if (!widget || !widget.id) {
                console.warn('DashboardPage: Found invalid widget:', widget);
                return false;
              }
              if (!widget.chart) {
                console.warn(`DashboardPage: Widget ${widget.id} missing chart property:`, widget);
                return false;
              }
              return true;
            }).map((widget) => {
            // Determine if this is a metric widget
            const isMetricWidget = widget.chart?.chart_type === 'metric' || 
                                   widget.chart?.type === 'metric' ||
                                   widgetChartTypes[widget.id] === 'metric';
            
            return (
              <div
                key={widget.id}
                data-grid={{
                  x: widget.position?.x || 0,
                  y: widget.position?.y || 0,
                  w: widget.size?.width || 4,
                  h: widget.size?.height || 1.5,
                  minW: isMetricWidget ? 2 : 2,
                  minH: isMetricWidget ? 1.42 : 3,
                  maxW: 12,
                  maxH: 8
                }}
                className={`!rounded-2xl border overflow-hidden transition-all duration-300 bashboard-box relative ${
                  isEditMode ? 'hover:scale-[1]' : ''
                } ${
                  selectedWidget === widget.id
                    ? 'border-[#383838]'
                    : isEditMode
                      ? 'border-[#383838] hover:border-[#4a4a52]'
                      : 'border-[#383838]'
                }`}
                style={{
                  backgroundColor: '#25262A',
                  color: '#E5E7EB',
                  borderColor: widget.config?.showBorder !== false ? '#383838' : 'transparent',
                  fontSize: widget.config?.fontSize === 'small' ? '0.875rem' : widget.config?.fontSize === 'large' ? '1.125rem' : '1rem'
                }}
                onClick={(e) => {
                  e.stopPropagation();
                  setSelectedWidget(widget.id);
                }}
              >
                {/* Widget Content */}
                <div className="p-0 h-full overflow-hidden card-dashboard " style={{ height: '100%' }}>
                  {(() => {
                    const fallbackChartData =
                      widget.chart_data || widget.chart?.chart_data || widget.chart?.data || {};
                    const chartDataForRenderer = {
                      type: (() => {
                        // Prioritize widget.chart_data.type (from AI updates) over other sources
                        const chartType = widget.chart_data?.type || widgetChartTypes[widget.id] || widget.chart?.chart_type || widget.chart?.type || 'bar';
                        return chartType;
                      })(),
                      // Debug info
                      widget_debug: {
                        widget_keys: Object.keys(widget),
                        widget_connection_id: widget.connection_id,
                        chart_connection_id: widget.chart?.connection_id,
                        dashboard_connection_id: currentDashboard?.connection_id,
                        widget_id: widget.id
                      },
                      data: (() => {
                        // Handle metric charts differently
                        const chartType = widget.chart_data?.type || widgetChartTypes[widget.id] || widget.chart?.chart_type || widget.chart?.type || 'bar';
                        if (chartType === 'metric') {
                          // For metric charts, pass the data directly
                          return widget.chart_data || widget.chart?.chart_data || widget.chart?.data || {};
                        }
                        
                        // Ensure data is properly structured for other chart types
                        // Prioritize widget.chart_data (from AI updates) over widget.chart.chart_data
                        const chartData = widget.chart_data || widget.chart?.chart_data || widget.chart?.data;
                        if (!chartData) {
                          return [];
                        }
                        
                        // If chartData is the actual data array/object, use it directly
                        if (Array.isArray(chartData) || (typeof chartData === 'object' && !chartData.data)) {
                          // If it's an array of objects and x/y axis are provided, normalize to {name, value}
                          // IMPORTANT: Use original column names (x_axis, y_axis) for data mapping, NOT display labels (x_axis_label, y_axis_label)
                          if (Array.isArray(chartData) && chartData.length > 0 && typeof chartData[0] === 'object') {
                            // Use original column names from chart_data, not the display labels
                            const xKey = widget.chart_data?.x_axis || widget.chart?.chart_data?.x_axis || fallbackChartData?.x_axis;
                            const yKey = widget.chart_data?.y_axis || widget.chart?.chart_data?.y_axis || fallbackChartData?.y_axis;
                            if (xKey && yKey) {
                              const normalized = chartData.map(item => ({
                                name: item[xKey],
                                value: typeof item[yKey] === 'number' ? item[yKey] : parseFloat(item[yKey]) || 0
                              }));
                              return normalized;
                            }
                          }
                          return chartData;
                        }
                        
                        // Handle different data structures
                        if (Array.isArray(chartData)) {
                          return chartData;
                        } else if (chartData.data && Array.isArray(chartData.data)) {
                          return chartData.data;
                        } else if (typeof chartData === 'object') {
                          // Convert object to array if needed
                          return Object.entries(chartData).map(([key, value]) => ({
                            name: key,
                            value: typeof value === 'number' ? value : parseFloat(value) || 0
                          }));
                        }
                        return [];
                      })(),
                      // IMPORTANT: x_axis and y_axis must be the ORIGINAL column names for data mapping
                      // Do NOT use display labels (x_axis_label, y_axis_label) here - those are only for display
                      x_axis: widget.chart_data?.x_axis || widget.chart?.chart_data?.x_axis || fallbackChartData?.x_axis || '',
                      y_axis: widget.chart_data?.y_axis || widget.chart?.chart_data?.y_axis || fallbackChartData?.y_axis || '',
                      // Display labels (for axis label display only, not data mapping)
                      x_axis_label: widget.widget_config?.x_axis_label || widget.chart_data?.x_axis_label || widget.chart?.chart_data?.x_axis_label || widget.chart_data?.x_axis || widget.chart?.chart_data?.x_axis || '',
                      y_axis_label: widget.widget_config?.y_axis_label || widget.chart_data?.y_axis_label || widget.chart?.chart_data?.y_axis_label || widget.chart_data?.y_axis || widget.chart?.chart_data?.y_axis || '',
                      prompt: widget.chart_data?.title || widget.chart?.prompt || widget.title || 'Untitled Widget',
                      title: widget.title || 'Untitled Widget',
                      // Include IDs for chart editing
                      id: widget.chart?.id || widget.id,
                      chart_id: widget.chart?.id,
                      widget_id: widget.id,
                      connection_id: widget.chart?.connection_id || widget.connection_id,
                      sql_query:
                        widget.chart?.sql_query ||
                        widget.sql_query ||
                        widget.chart_data?.sql_query ||
                        widget.chart?.chart_data?.sql_query ||
                        null,
                      available_filters:
                        widget.available_filters ??
                        widget.chart?.available_filters ??
                        widget.chart_data?.available_filters ??
                        widget.chart?.chart_data?.available_filters ??
                        widget.widget_config?.available_filters ??
                        null,
                      // Include merged widget config so ChartRenderer can access labels + appearance theme.
                      widget_config: {
                        ...(widget.widget_config || {}),
                        ...(widget.config || {})
                      }
                    };
                    
                    const chartKey = `${widget.id}-${chartUpdateCounter}-${JSON.stringify(widget.chart_data || widget.chart?.chart_data)}`;
                    
                    // Create alert bell component
                    const alertState = getWidgetAlertState(widget.id);
                    const hasAlert = alertState.hasAlert;
                    const isTriggered = alertState.status === 'TRIGGERED';
                    // Match alerts for this widget:
                    // - Prefer chart_id (backend spec: alerts are tied to chart_id)
                    // - Fall back to widget_id for backward compatibility
                    const widgetAlerts = (alertsData || []).filter(a => {
                      const alertChartId = a.chart_id;
                      const alertWidgetId = a.widget_id;
                      const widgetChartId = widget.chart?.id;
                      return (alertChartId != null && widgetChartId != null && alertChartId === widgetChartId)
                        || (alertWidgetId != null && alertWidgetId === widget.id);
                    });
                    const hasHighPriority = widgetAlerts.some(a => a.is_high_priority);
                    
                    const alertBell = (
                      <div className="flex items-center gap-1">
                        {hasHighPriority && (
                          <div 
                            className="px-2 py-1 bg-yellow-100 text-yellow-800 rounded-md text-xs font-medium flex items-center gap-1"
                            title="This widget refreshes every 60s due to active alerts"
                          >
                            <Zap className="w-3 h-3" />
                            Fast Lane
                          </div>
                        )}
                        <button
                          onClick={(e) => {
                            e.stopPropagation();
                            setSelectedWidgetForAlert(widget.id);
                            setShowCreateAlertModal(true);
                          }}
                          className={`p-1.5 rounded-md transition-colors ${
                            isTriggered
                              ? 'bg-red-900/30 text-red-300 hover:bg-red-900/45'
                              : hasAlert
                              ? 'bg-[#8E51FF]/20 text-[#C4A7FF] hover:bg-[#8E51FF]/30'
                              : 'bg-[#2d2f34] text-[#A1A1AA] hover:bg-[#383a42]'
                          }`}
                          title={
                            isTriggered 
                              ? 'Alert triggered - Click to manage' 
                              : hasAlert 
                              ? 'Alert configured - Click to manage'
                              : 'No alert configured - Click to create'
                          }
                        >
                          <Bell className={`w-4 h-4 ${isTriggered ? 'fill-current' : ''}`} />
                        </button>
                      </div>
                    );
                    
                    return (
                      <ChartRenderer
                        key={chartKey}
                        canEdit={canEdit}
                        canDelete={canDelete}
                        chartData={chartDataForRenderer}
                        onSaveChart={null}
                        isDashboard={true}
                        onEditChart={handleEditChart}
                        onDeleteChart={handleDeleteWidget}
                        onChartTypeChange={handleChartTypeChange}
                        onAxisLabelChange={handleAxisLabelChange}
                        currentChartType={widgetChartTypes[widget.id] || widget.widget_config?.chart_type || widget.chart_data?.type || widget.chart?.chart_type || 'bar'}
                        widgetId={widget.id}
                        dashboardId={currentDashboard?.id}
                        chartMeta={widget.chart}
                        isChartRefreshing={widget.chart?.is_refreshing === 1}
                        lastRefreshedAt={widget.chart?.last_refreshed_at}
                        refreshIntervalMinutes={dashboardRefreshSettings?.widgets?.find(w => w.widget_id === widget.id)?.refresh_interval_minutes ?? null}
                        effectiveIntervalMinutes={dashboardRefreshSettings?.widgets?.find(w => w.widget_id === widget.id)?.effective_interval_minutes ?? null}
                        lastRefreshError={widget.chart?.last_refresh_error}
                        onRefreshChart={() => handleRefreshChartWidget(widget.id, widget.chart?.id)}
                        onUpdateSchedule={null}
                        onUpdateWidgetRefreshInterval={canEdit ? handleWidgetRefreshIntervalChange : null}
                        isDashboardRefreshing={isRefreshing}
                        isEditMode={isEditMode}
                        draggableHandle=".widget-drag-handle"
                        alertBell={alertBell}
                        connectionHealth={
                          healthByConnectionId[
                            widget.chart?.connection_id ||
                              widget.connection_id ||
                              currentDashboard?.connection_id
                          ] || null
                        }
                      />
                    );
                  })()}
                </div>
                
              </div>
            );
          })}
          </ResponsiveGridLayout>
          </div>
          )}
          
          <style>{`
          .react-grid-layout {
            position: relative;
          }
          
          .react-grid-item {
            transition: ${isLayoutReady ? 'all 300ms cubic-bezier(0.4, 0, 0.2, 1)' : 'none'};
            transition-property: ${isLayoutReady ? 'left, top, transform' : 'none'};
           
            border: none !important;
            border-radius: 0 !important;
            
          }
          
          .react-grid-item.cssTransforms {
            transition-property: ${isLayoutReady ? 'transform' : 'none'};
            transition: ${isLayoutReady ? 'transform 300ms cubic-bezier(0.4, 0, 0.2, 1)' : 'none'};
          }
          
          .react-grid-item.react-grid-item--initial {
            transition: none !important;
          }
          
          .react-grid-item > .react-resizable-handle {
            position: absolute;
            background: rgba(59, 130, 246, 0.3);
            border: 1px solid rgba(59, 130, 246, 0.6);
            box-sizing: border-box;
            opacity: 0;
            transition: opacity 0.2s ease;
          }
          
          .react-grid-item:hover > .react-resizable-handle {
            opacity: ${isEditMode ? '1' : '0'};
          }
          
          /* Individual handle positions */
          .react-grid-item > .react-resizable-handle-se {
            bottom: 0;
            right: 0;
            width: 20px;
            height: 20px;
            cursor: se-resize;
            background: url('data:image/svg+xml;base64,PHN2ZyB3aWR0aD0iNiIgaGVpZ2h0PSI2IiB2aWV3Qm94PSIwIDAgNiA2IiBmaWxsPSJub25lIiB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciPgo8ZG90cyBmaWxsPSIjOTk5IiBkPSJtNiAwaC02djZoNnoiLz4KPC9zdmc+');
            background-position: bottom right;
            padding: 0 3px 3px 0;
            background-repeat: no-repeat;
            background-origin: content-box;
          }
          
          .react-grid-item > .react-resizable-handle-sw {
            bottom: 0;
            left: 0;
            width: 20px;
            height: 20px;
            cursor: sw-resize;
          }
          
          .react-grid-item > .react-resizable-handle-ne {
            top: 0;
            right: 0;
            width: 20px;
            height: 20px;
            cursor: ne-resize;
          }
          
          .react-grid-item > .react-resizable-handle-nw {
            top: 0;
            left: 0;
            width: 20px;
            height: 20px;
            cursor: nw-resize;
          }
          
          .react-grid-item > .react-resizable-handle-n {
            top: 0;
            left: 0;
            right: 0;
            height: 10px;
            cursor: n-resize;
          }
          
          .react-grid-item > .react-resizable-handle-s {
            bottom: 0;
            left: 0;
            right: 0;
            height: 10px;
            cursor: s-resize;
          }
          
          .react-grid-item > .react-resizable-handle-e {
            top: 0;
            right: 0;
            bottom: 0;
            width: 10px;
            cursor: e-resize;
          }
          
          .react-grid-item > .react-resizable-handle-w {
            top: 0;
            left: 0;
            bottom: 0;
            width: 10px;
            cursor: w-resize;
          }
          
          .react-grid-item.react-grid-placeholder {
            background: rgba(59, 130, 246, 0.2);
            opacity: 0.3;
            transition: all 200ms cubic-bezier(0.4, 0, 0.2, 1);
            z-index: 2;
            -webkit-user-select: none;
            -moz-user-select: none;
            -ms-user-select: none;
            -o-user-select: none;
            user-select: none;
            border: 2px dashed rgba(59, 130, 246, 0.5);
            border-radius: 8px;
          }
          
          .react-grid-item.react-draggable-dragging {
            transition: none;
            z-index: 1000;
            will-change: transform;
            box-shadow: 0 8px 25px rgba(0, 0, 0, 0.15);
            transform: rotate(1deg);
          }
          
          .react-grid-item.dropping {
            visibility: hidden;
          }
          
          .react-grid-item.react-grid-placeholder {
            background: rgba(59, 130, 246, 0.2);
            border: 2px dashed rgba(59, 130, 246, 0.5);
            border-radius: 16px;
          }
          
          /* Modern Analytics Dashboard Styles */
          .pranayclass {
            min-height: 100%;
            padding: 0;
            border-radius: 1rem;
          }
          
          .pranayclass .react-grid-layout {
            background: transparent;
          }
          
          .pranayclass .react-grid-item {
            background: transparent;
            border-radius: 10px;
            transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
          }
          
          .pranayclass .react-grid-item:hover {
            transform: ${isEditMode ? 'translateY(-2px)' : 'none'};
            // box-shadow: ${isEditMode ? '0 12px 40px rgba(0, 0, 0, 0.15)' : 'none'};
            border-color: ${isEditMode ? 'rgba(59, 130, 246, 0.3)' : 'inherit'};
          }
          
          .pranayclass .react-grid-item.react-draggable-dragging {
            box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.25);
            border-color: rgba(59, 130, 246, 0.5);
            z-index: 1000;
            transform: rotate(2deg);
          }
          
          .pranayclass .react-grid-item.react-resizable-resizing {
            box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.25);
            border-color: rgba(59, 130, 246, 0.5);
            z-index: 1000;
          }
          
          
          @keyframes pulse {
            0% {
              box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7);
            }
            70% {
              box-shadow: 0 0 0 10px rgba(16, 185, 129, 0);
            }
            100% {
              box-shadow: 0 0 0 0 rgba(16, 185, 129, 0);
            }
          }
          
          /* Analytics Dashboard Specific Styles */
          .analytics-card {
            background: #25262A;
            border: 1px solid #383838;
            border-radius: 16px;
            box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.4), 0 2px 4px -1px rgba(0, 0, 0, 0.3);
            transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
          }
          
          .analytics-card:hover {
            transform: ${isEditMode ? 'translateY(-2px)' : 'none'};
            box-shadow: ${isEditMode ? '0 12px 40px rgba(0, 0, 0, 0.15)' : 'none'};
            border-color: ${isEditMode ? 'rgba(59, 130, 246, 0.3)' : 'inherit'};
          }
          
          .metric-value {
            font-size: 1.875rem;
            font-weight: 700;
            color: rgb(17, 24, 39);
            line-height: 1.2;
          }
          
          .metric-label {
            font-size: 0.875rem;
            font-weight: 500;
            color: rgb(107, 114, 128);
            margin-bottom: 0.5rem;
          }
          
          .metric-comparison {
            font-size: 0.75rem;
            color: rgb(156, 163, 175);
            margin-top: 0.25rem;
          }
          
          /* Status Badge Styles */
          .status-badge {
            display: inline-flex;
            align-items: center;
            padding: 0.25rem 0.75rem;
            border-radius: 9999px;
            font-size: 0.75rem;
            font-weight: 500;
            line-height: 1;
          }
          
          .status-excellent {
            background-color: rgba(16, 185, 129, 0.1);
            color: rgb(5, 150, 105);
          }
          
          .status-good {
            background-color: rgba(245, 158, 11, 0.1);
            color: rgb(180, 83, 9);
          }
          
          .status-warning {
            background-color: rgba(239, 68, 68, 0.1);
            color: rgb(185, 28, 28);
          }
          
          /* Progress Bar Styles */
          .progress-bar {
            width: 100%;
            height: 0.5rem;
            background-color: rgba(229, 231, 235, 0.5);
            border-radius: 9999px;
            overflow: hidden;
          }
          
          .progress-fill {
            height: 100%;
            border-radius: 9999px;
            transition: width 1s ease-out;
          }
          
          .progress-emerald {
            background: linear-gradient(90deg, #10B981, #059669);
          }
          
          .progress-blue {
            background: linear-gradient(90deg, #3B82F6, #1D4ED8);
          }
          
          .progress-amber {
            background: linear-gradient(90deg, #F59E0B, #D97706);
          }
          
          .progress-red {
            background: linear-gradient(90deg, #EF4444, #DC2626);
          }
          
          /* Trend Indicator Styles */
          .trend-indicator {
            display: inline-flex;
            align-items: center;
            gap: 0.25rem;
            padding: 0.25rem 0.5rem;
            border-radius: 0.375rem;
            font-size: 0.75rem;
            font-weight: 500;
          }
          
          .trend-up {
            background-color: rgba(16, 185, 129, 0.1);
            color: rgb(5, 150, 105);
          }
          
          .trend-down {
            background-color: rgba(239, 68, 68, 0.1);
            color: rgb(185, 28, 28);
          }
          
          .trend-neutral {
            background-color: rgba(107, 114, 128, 0.1);
            color: rgb(75, 85, 99);
          }
          
          /* Responsive adjustments */
          @media (max-width: 768px) {
            .pranayclass {
              padding: 0.75rem;
            }
            
            .pranayclass .react-grid-item {
              border-radius: 12px;
            }
            
            .metric-value {
              font-size: 1.5rem;
            }
          }
          
          @media (max-width: 480px) {
            .pranayclass {
              padding: 0.5rem;
            }
            
            .pranayclass .react-grid-item {
              border-radius: 8px;
            }
            
            .metric-value {
              font-size: 1.25rem;
            }
          }
        `}</style>
        </div>
      )}
      </div>
      </div>
      
      {/* AI Chat Sidebar - always rendered, collapsible */}
      <div
        className={`bg-[#1f2024] border-l border-[#3a3a42] shadow-xl flex-shrink-0 h-full overflow-hidden transition-all duration-300 ease-in-out ${
          isAIChatCollapsed ? 'w-0 border-l-0' : 'w-80 lg:w-96'
        }`}
      >
        {!isAIChatCollapsed && (
          <DashboardAIChat
            isOpen={true}
            onClose={() => {
              if (!isAIThinking) {
                setAiChatPrefilledMessage('');
              }
            }}
            dashboardData={currentDashboard}
            onDashboardUpdate={handleDashboardUpdate}
            prefilledMessage={aiChatPrefilledMessage}
          />
        )}
      </div>

      {/* Activity Log Modal */}
      {isActivityLogOpen && (
        <ActivityLogModal
          dashboardId={selectedDashboardId}
          dashboardName={currentDashboard?.name || dashboardTitle}
          onClose={() => setIsActivityLogOpen(false)}
        />
      )}

      {/* AI Summary Modal */}
      <DashboardSummaryModal
        isOpen={showAISummary}
        onClose={() => setShowAISummary(false)}
        summaries={aiSummaries}
        dashboardId={selectedDashboardId}
      />

      {/* Create Alert Modal */}
      {showCreateAlertModal && selectedWidgetForAlert && (
        <CreateAlertModal
          isOpen={showCreateAlertModal}
          onClose={() => {
            setShowCreateAlertModal(false);
            setSelectedWidgetForAlert(null);
          }}
          widgetId={selectedWidgetForAlert}
          widgetName={(() => {
            // Find the widget - widgets is an object keyed by widget.id
            const widget = widgets[selectedWidgetForAlert] || widgetList.find(w => w.id === selectedWidgetForAlert);
            if (!widget) return `Widget ${selectedWidgetForAlert}`;
            
            // Try multiple sources for widget name/title
            return widget.title || 
                   widget.chart?.title || 
                   widget.chart_data?.title || 
                   widget.chart?.prompt ||
                   widget.chartData?.title ||
                   `Widget ${selectedWidgetForAlert}`;
          })()}
          onSuccess={() => {
            // Alert will be refreshed via AlertContext and WebSocket
          }}
        />
      )}

      {/* Unsaved Changes Modal */}
      <UnsavedChangesModal
        isOpen={showUnsavedChangesModal}
        onClose={handleStayOnPage}
        onDiscard={handleDiscardAndLeave}
      />

      {/* Schedule Dashboard Email Modal */}
      <ScheduleReportModal
        isOpen={showScheduleEmailModal}
        onClose={() => setShowScheduleEmailModal(false)}
        dashboard={currentDashboard}
        entityType="dashboard"
        user={user}
      />
    </div>
  );
}
  

export default DashboardPage;
