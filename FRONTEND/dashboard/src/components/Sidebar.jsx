import React, { useState, useEffect, useRef, useMemo } from 'react';
import ReactDOM from 'react-dom';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import {
  Home,
  Database,
  Terminal,
  MessageCircle,
  Settings,
  BarChart3,
  ChevronLeft,
  MoreHorizontal,
  LayoutDashboard,
  FileUser,
  X,
  FileText,
  ChevronDown,
  ChevronUp,
  Plus,
  Trash2,
  TrendingUp,
  Users,
  Coins,
  Package,
  Clipboard,
  Download,
  Share2,
  Brain,
  Eye,
  Box,
  ShoppingCart,
  Truck,
  Activity,
  RotateCcw,
  Edit,
  MoreVertical,
  Building2,
  FolderTree,
  Search,
  CreditCard,
  LogOut,
  Pin,
  PinOff,
  UserCog,
} from 'lucide-react';
import NavItem from './NavItem';
import ProjectsSection from './ProjectsSection';
import ShareDashboardModal from './ShareDashboardModal';
import ShareReportModal from './ShareReportModal';
import SidebarHoverPanel from './SidebarHoverPanel';
// import sidebarBackground from '../assets/sidebar/background.png';
import dataSourcesIcon from '../assets/icons/Frame1.png';
import workspaceSettingsIcon from '../assets/icons/Frame2.png';
import { useLanguage } from '../utils/i18n.jsx';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch } from '../utils/authenticatedFetch';
import { resolveUserAvatar } from '../utils/userAvatar';
import {
  useGetDashboardsQuery,
  useGetSharedDashboardsQuery,
  useCreateDashboardMutation,
  useDeleteDashboardMutation,
  useUpdateDashboardMutation,
  usePinDashboardMutation,
  useGetReportsQuery,
  usePinReportMutation,
  useGetChatSessionsQuery,
  useCreateChatSessionMutation,
  useDeleteChatSessionMutation,
  useUpdateSessionNameMutation,
  useSearchChatSessionsQuery,
  useGetConnectionsQuery,
  useDeleteReportMutation,
  useUpdateReportMutation
} from '../store/api/connectionsApi';

import { EMPTY_ARRAY } from '../utils/emptyArray';

// Dashboard mapping - single source of truth for dashboard name mappings
const DASHBOARD_MAPPING = {
  'overview': 'Overview',
  'sales': 'Advanced Sales Analytics',
  'product': 'Product Performance',
  'inventory': 'Inventory Intelligence',
  'order-management': 'Order Management',
  'customer': 'Customer Dashboard',
  'revenue': 'Revenue Dashboard',
  'order-fulfillment': 'Order Fulfillment Dashboard',
  'return-management': 'Return Management'
};

const Sidebar = ({
  activeTab,
  setActiveTab,
  showNewConnection,
  collapsed: collapsedProp = false,
  onToggleCollapse,
  onMobileClose,
  user = null,
  onDashboardSelect = null,
  selectedDashboardId = null,
  onReportSelect = null,
  selectedReportId = null,
  onLogout = null,
  currentSessionId = null,
  onSessionSelect = null,
  onCreateNewSession = null,
  activeConnectionId = null,
  onNewConnection = null,
  onEditConnection = null
}) => {
  const [isHoverExpanded, setIsHoverExpanded] = useState(false);
  const hoverCollapseTimeoutRef = useRef(null);
  const collapsed = collapsedProp && !isHoverExpanded;

  const getLogoSrc = () => {
    const identifier = user?.email || user?.username || '';
    if (identifier === 'tres@spxbiai.com') {
      return '/tres.png';
    }
    return '/logo.png';
  };
  const location = useLocation();
  const navigate = useNavigate();
  const { t } = useLanguage();
  const canManageMembers = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => {
      const normalized = String(r || '').trim().toLowerCase();
      return normalized === 'admin' || normalized === 'owner';
    });
  }, [user]);
  const isAdmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => String(r || '').trim().toLowerCase() === 'admin');
  }, [user]);
  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
  }, [user]);

  const companyLogoUrl = user?.company_logo_url || user?.companyLogoUrl || '';
  const sidebarLogoSrc = isSuperadmin ? '/logo.png' : (companyLogoUrl || '/logo.png');
  const sidebarPermissions = useMemo(() => {
    if (Array.isArray(user?.sidebar_permissions)) {
      return user.sidebar_permissions;
    }
    try {
      if (typeof window === 'undefined') return [];
      const raw = localStorage.getItem('sidebar_permissions');
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }, [user]);

  // Sidebar visibility is now controlled strictly by `sidebar_permissions`
  // for all roles (including admin/owner/superadmin).
  // Alias map: if user has ANY of the listed keys, access is granted.
  const SECTION_ALIASES = {
    dashboards: ['dashboards', 'dashboard', 'user_Dashboard', 'user_dashboards'],
    reports: ['reports', 'report', 'user_Report', 'user_reports'],
  };
  const hasSidebarAccess = (sectionKey) => {
    if (!sectionKey) return false;
    const keys = SECTION_ALIASES[sectionKey] ?? [sectionKey];
    return keys.some((k) => sidebarPermissions.includes(k));
  };
  const [mainDashboardsExpanded, setMainDashboardsExpanded] = useState(false);
  const [customDashboardsExpanded, setCustomDashboardsExpanded] = useState(false);
  const [sharedDashboardsExpanded, setSharedDashboardsExpanded] = useState(false);
  const [customReportsExpanded, setCustomReportsExpanded] = useState(false);
  const [salesReportsExpanded, setSalesReportsExpanded] = useState(false);
  const [customerReportsExpanded, setCustomerReportsExpanded] = useState(false);
  const [financialReportsExpanded, setFinancialReportsExpanded] = useState(false);
  const [operationalReportsExpanded, setOperationalReportsExpanded] = useState(false);
  const [inventoryReportsExpanded, setInventoryReportsExpanded] = useState(false);
  const [deleteConfirmOpen, setDeleteConfirmOpen] = useState(false);
  const [dashboardToDelete, setDashboardToDelete] = useState(null);
  const [mainReportsExpanded, setMainReportsExpanded] = useState(false);
  const [chatSessionsExpanded, setChatSessionsExpanded] = useState(false);
  const [isChatSectionHovered, setIsChatSectionHovered] = useState(false);
  const [editingSessionId, setEditingSessionId] = useState(null);
  const [editingSessionName, setEditingSessionName] = useState('');
  const [sessionMenuOpen, setSessionMenuOpen] = useState(null);
  const [hoveredSessionId, setHoveredSessionId] = useState(null);
  const [chatNameTooltip, setChatNameTooltip] = useState({ visible: false, text: '', top: 0, left: 0 });
  const [dashboardMenuOpen, setDashboardMenuOpen] = useState(null);
  const [reportMenuOpen, setReportMenuOpen] = useState(null);
  const [editingReportId, setEditingReportId] = useState(null);
  const [editingReportName, setEditingReportName] = useState('');
  const [lastReportTapTime, setLastReportTapTime] = useState(0);
  const [downloadingReports, setDownloadingReports] = useState(new Set());
  const [reportToDelete, setReportToDelete] = useState(null);
  const [showDeleteReportModal, setShowDeleteReportModal] = useState(false);
  const [isDeletingReport, setIsDeletingReport] = useState(false);
  const [editingDashboardId, setEditingDashboardId] = useState(null);
  const [editingDashboardName, setEditingDashboardName] = useState('');
  const [shareModalOpen, setShareModalOpen] = useState(false);
  const [dashboardToShare, setDashboardToShare] = useState(null);
  const [shareReportModalOpen, setShareReportModalOpen] = useState(false);
  const [reportToShare, setReportToShare] = useState(null);
  const [dashboardSearchInput, setDashboardSearchInput] = useState('');
  const [sharedDashboardSearchInput, setSharedDashboardSearchInput] = useState('');
  const [reportSearchInput, setReportSearchInput] = useState('');
  const [chatSearchInput, setChatSearchInput] = useState('');
  const [debouncedChatSearchInput, setDebouncedChatSearchInput] = useState('');
  const [chatSearchModalOpen, setChatSearchModalOpen] = useState(false);
  const [searchAccordion, setSearchAccordion] = useState({ chats: false, dashboards: false, reports: false });
  const [showWorkspaceSettingsPopup, setShowWorkspaceSettingsPopup] = useState(false);
  // Hover flyout panel state
  const [hoveredPanel, setHoveredPanel] = useState(null); // 'dashboard' | 'report' | null
  const [isHoverPanelVisible, setIsHoverPanelVisible] = useState(false);
  const [panelAnchorRect, setPanelAnchorRect] = useState(null);
  const hoverHideTimeoutRef = useRef(null);
  const hoverUnmountTimeoutRef = useRef(null);
  const dashboardBtnRef = useRef(null);
  const reportBtnRef = useRef(null);
  const editInputRef = useRef(null);
  const editReportInputRef = useRef(null);
  const editDashboardInputRef = useRef(null);
  const menuRef = useRef(null);
  const dashboardMenuRef = useRef(null);
  const reportMenuRef = useRef(null);
  const workspaceSettingsPopupRef = useRef(null);

  useEffect(() => {
    return () => {
      if (hoverCollapseTimeoutRef.current) {
        clearTimeout(hoverCollapseTimeoutRef.current);
      }
    };
  }, []);

  const getUserDisplayName = () => {
    if (user?.name) return user.name;
    if (user?.username) return user.username;
    return 'User';
  };

  const getUserEmail = () => user?.email || user?.username || '';

  const getUserAvatar = () => {
    const identifier = user?.email || user?.username || '';
    if (identifier === 'tres@spxbiai.com') {
      return '/tres_av.png';
    }
    return resolveUserAvatar(user, '/proactive.png');
  };

  const getUserInitial = () => getUserDisplayName().charAt(0).toUpperCase();
  // Fetch dashboards and reports
  const { data: dashboardsData, isLoading: loadingDashboards, refetch: refetchDashboards } = useGetDashboardsQuery(undefined, {
    refetchOnFocus: false,
    refetchOnReconnect: false,
    refetchOnMountOrArgChange: false,
  });
  // New API shape: { pinned_dashboards: [], dashboards: [] }
  const dashboards = dashboardsData?.dashboards ?? [];
  const pinnedDashboards = dashboardsData?.pinned_dashboards ?? [];
  const { data: sharedDashboards = EMPTY_ARRAY, isLoading: loadingSharedDashboards } = useGetSharedDashboardsQuery(undefined, {
    refetchOnFocus: false,
    refetchOnReconnect: false,
    refetchOnMountOrArgChange: false,
  });
  const isDashboardTabSelected = Boolean(
    mainDashboardsExpanded ||
    location.pathname === '/dashboard' ||
    location.pathname.startsWith('/dashboards/all') ||
    dashboards.some((dashboard) => dashboard.id === selectedDashboardId) ||
    pinnedDashboards.some((dashboard) => dashboard.id === selectedDashboardId)
  );
  const isSharedWithMeTabSelected = Boolean(
    sharedDashboardsExpanded ||
    sharedDashboards.some((dashboard) => dashboard.id === selectedDashboardId)
  );
  const isReportsTabSelected = Boolean(
    mainReportsExpanded ||
    location.pathname === '/reports' ||
    location.pathname.startsWith('/reports/all') ||
    selectedReportId
  );
  const { data: reportsData, isLoading: loadingReports, refetch: refetchReports } = useGetReportsQuery(undefined, {
    refetchOnFocus: false,
    refetchOnReconnect: false,
    refetchOnMountOrArgChange: false,
  });
  const reports = reportsData?.reports ?? [];
  const pinnedReports = reportsData?.pinned_reports ?? [];
  const [pinReport] = usePinReportMutation();
  const { data: connections = EMPTY_ARRAY } = useGetConnectionsQuery(undefined, {
    refetchOnFocus: false,
    refetchOnReconnect: false,
    refetchOnMountOrArgChange: false,
  });

  const [createDashboard, { isLoading: isCreating }] = useCreateDashboardMutation();
  const [deleteDashboard, { isLoading: isDeleting }] = useDeleteDashboardMutation();
  const [updateDashboard] = useUpdateDashboardMutation();
  const [pinDashboard] = usePinDashboardMutation();

  // Fetch chat sessions
  const { data: sessions = EMPTY_ARRAY, refetch: refetchSessions } = useGetChatSessionsQuery(undefined, {
    refetchOnFocus: false,
    refetchOnReconnect: false,
    refetchOnMountOrArgChange: false,
  });

  const [createSession] = useCreateChatSessionMutation();
  const [deleteSession] = useDeleteChatSessionMutation();
  const [updateSessionName] = useUpdateSessionNameMutation();
  const [deleteReport] = useDeleteReportMutation();
  const [updateReport] = useUpdateReportMutation();

  // Sort sessions by creation time (newest first) and filter out empty sessions
  const sortedSessions = useMemo(() => {
    return [...sessions]
      .filter(session => session.message_count > 0) // Only show sessions with messages
      .sort((a, b) => {
        const dateA = new Date(a.created_at || 0);
        const dateB = new Date(b.created_at || 0);
        return dateB - dateA; // Newest first
      });
  }, [sessions]);

  // Debounce chat search input (avoid firing on every keystroke)
  useEffect(() => {
    const handle = setTimeout(() => {
      setDebouncedChatSearchInput(chatSearchInput.trim());
      setSearchAccordion({ chats: false, dashboards: false, reports: false });
    }, 250);
    return () => clearTimeout(handle);
  }, [chatSearchInput]);

  const {
    data: chatSearchData,
    isFetching: isFetchingChatSearch,
    error: chatSearchError,
  } = useSearchChatSessionsQuery(
    debouncedChatSearchInput
      ? { query: debouncedChatSearchInput, limit: 20, message_limit: 3, page_size: 30 }
      : undefined,
    { skip: !debouncedChatSearchInput }
  );

  const chatSearchResults = useMemo(() => {
    const raw =
      chatSearchData?.results ||
      chatSearchData?.sessions ||
      chatSearchData?.data ||
      [];
    return Array.isArray(raw) ? raw : [];
  }, [chatSearchData]);

  const chatSearchDashboards = useMemo(() => {
    const raw = chatSearchData?.dashboards || [];
    return Array.isArray(raw) ? raw : [];
  }, [chatSearchData]);

  const chatSearchReports = useMemo(() => {
    const raw = chatSearchData?.reports || [];
    return Array.isArray(raw) ? raw : [];
  }, [chatSearchData]);

  const renderHighlightedHtml = (html, fallbackText = '') => {
    const safe = typeof html === 'string' && html.trim().length > 0 ? html : '';
    if (!safe) return <span className="truncate">{fallbackText}</span>;
    return (
      <span
        className="truncate"
        dangerouslySetInnerHTML={{ __html: safe }}
      />
    );
  };

  const handleJumpToSearchResult = (sessionId, messageId, focusPageHint = null) => {
    if (!sessionId || !messageId) return;
    window.dispatchEvent(new CustomEvent('chatSessionChanging', { detail: { sessionId } }));
    navigate(`/chat/${sessionId}`, {
      state: { focusMessageId: messageId, focusPageHint, useContext: true },
    });
    setChatSearchModalOpen(false);
    if (onMobileClose) onMobileClose();
  };

  // No longer needed since we removed dropdowns

  // No longer needed since we removed dropdowns

  const navigationItems = [
    { id: 'chat', icon: MessageCircle, label: t('chat') },
    // { id: 'forecast', icon: Activity, label: 'Forecast' }
    // Dashboard sections will be handled separately
    // Report sections will be handled separately
  ];

  // Filter dashboards for user dashboards section (exclude default dashboards)
  const allDashboards = React.useMemo(() => {
    // Only show user-created dashboards that are not backend-generated defaults
    const userDashboards = dashboards.filter(d => !d.is_default);

    return userDashboards;
  }, [dashboards]);

  const filteredDashboards = React.useMemo(() => {
    const term = dashboardSearchInput.trim().toLowerCase();
    if (!term) return allDashboards;
    return allDashboards.filter((d) =>
      (d.name || '').toLowerCase().includes(term)
    );
  }, [allDashboards, dashboardSearchInput]);

  const canCreateDashboardFromSearch = React.useMemo(() => {
    const term = dashboardSearchInput.trim();
    if (term.length < 2) return false;
    const lower = term.toLowerCase();
    return !allDashboards.some(
      (d) => (d.name || '').toLowerCase() === lower
    );
  }, [dashboardSearchInput, allDashboards]);

  // Group reports by section based on the prefix before ':' in the name (e.g., "Sales : Category Sales")
  // Fallback to the report.category field if present. Anything else goes to 'custom'.
  // Default reports (is_default: true) go to their respective sections
  // User reports (is_default: false or undefined) go to 'custom' section
  const groupedReports = React.useMemo(() => {
    const sectionKeys = ['sales', 'customer', 'inventory', 'financial', 'operational'];
    const groups = {
      sales: [],
      customer: [],
      inventory: [],
      financial: [],
      operational: [],
      custom: [],
    };

    const norm = (s) => (s || '').toString().trim().toLowerCase();

    // First, deduplicate default reports by name, keeping only the latest one
    const defaultReportsMap = new Map();
    const customReports = [];

    reports.forEach((r) => {
      const isDefaultReport = r.is_default === true;

      if (!isDefaultReport) {
        customReports.push(r);
      } else {
        const reportName = r?.name || '';
        const existing = defaultReportsMap.get(reportName);

        // Keep the report with the latest ID (assuming higher ID = newer)
        // Or use created_at/updated_at if available
        if (!existing || r.id > existing.id) {
          defaultReportsMap.set(reportName, r);
        }
      }
    });

    // Add custom reports to groups
    customReports.forEach((r) => {
      const rawName = r?.name || '';
      groups.custom.push({ ...r, displayName: rawName });
    });

    // Add deduplicated default reports to their respective groups
    defaultReportsMap.forEach((r) => {
      const rawName = r?.name || '';
      const parts = rawName.split(':');
      const prefix = norm(parts[0]);
      const remainder = parts.slice(1).join(':').trim();
      const cat = norm(r?.category);

      // For default reports, categorize them based on prefix or category
      let key = null;
      if (sectionKeys.includes(prefix)) {
        key = prefix;
      } else if (sectionKeys.includes(cat)) {
        key = cat;
      }

      if (key) {
        groups[key].push({ ...r, displayName: remainder || rawName });
      } else {
        // Default reports without a clear category still go to custom
        groups.custom.push({ ...r, displayName: rawName });
      }
    });

    return groups;
  }, [reports]);

  const filteredCustomReports = React.useMemo(() => {
    const term = reportSearchInput.trim().toLowerCase();
    const list = groupedReports.custom || [];
    if (!term) return list;
    return list.filter((r) =>
      (r.displayName || r.name || '').toLowerCase().includes(term)
    );
  }, [groupedReports, reportSearchInput]);

  // Helper function to check if a default dashboard exists
  const hasDefaultDashboard = (dashboardName) => {
    const actualDashboardName = DASHBOARD_MAPPING[dashboardName.toLowerCase()] || dashboardName;

    return dashboards.some(d =>
      d.name.toLowerCase() === actualDashboardName.toLowerCase() &&
      d.is_default === true
    );
  };

  // Helper to get the actual default dashboard object for a logical key (overview, sales, etc.)
  const getDefaultDashboardForKey = (key) => {
    const lowerKey = key.toLowerCase();

    // Special handling where multiple backend names might map to the same logical dashboard
    if (lowerKey === 'sales') {
      const mappedName = DASHBOARD_MAPPING[lowerKey] || 'Advanced Sales Analytics';
      const primary = dashboards.find(
        d =>
          d.name.toLowerCase() === mappedName.toLowerCase() &&
          d.is_default === true
      );
      if (primary) return primary;

      // Fallback: some installs might use "E-Commerce" as the name
      const fallback = dashboards.find(
        d =>
          d.name.toLowerCase() === 'e-commerce' &&
          d.is_default === true
      );
      return fallback || null;
    }

    const mappedName = DASHBOARD_MAPPING[lowerKey] || key;
    return (
      dashboards.find(
        d =>
          d.name.toLowerCase() === mappedName.toLowerCase() &&
          d.is_default === true
      ) || null
    );
  };

  // No longer needed since we removed dropdowns

  const handleNavClick = (tabId) => {
    // Close mobile sidebar when item is clicked
    if (onMobileClose) {
      onMobileClose();
    }

    // Navigate using React Router
    switch (tabId) {
      case 'home':
        navigate('/home');
        break;
      case 'chat':
        navigate('/chat');
        break;
      case 'members':
        navigate('/members');
        break;
      case 'training':
        navigate('/training');
        break;
      case 'plans':
        navigate('/plans');
        break;
      case 'adminoverview':
        navigate(isAdmin || isSuperadmin ? '/adminoverview/dashboard' : '/adminoverview/training');
        break;
      case 'superadmin-companies':
        navigate('/superadmin/companies');
        break;
      // case 'forecast':
      //   navigate('/forecast');
      //   break;
      // case 'alerts':
      //   navigate('/alerts');
      //   break;
      case 'sources':
        navigate('/settings?tab=connections');
        break;
      case 'sql':
        navigate('/sql');
        break;
      case 'settings':
        navigate('/settings');
        break;
      default:
        navigate('/home');
    }
  };

  const handleDashboardSubClick = (dashboardId) => {
    let actualDashboardId = dashboardId;

    // Check if this is a mapped dashboard type
    const mappedName = DASHBOARD_MAPPING[dashboardId];
    if (mappedName) {
      const foundDashboard = dashboards.find(d =>
        d.name.toLowerCase() === mappedName.toLowerCase() &&
        d.is_default === true
      );
      if (foundDashboard) {
        actualDashboardId = foundDashboard.id;
      }
    }

    // Navigate to dashboard route
    navigate(`/dashboard/${actualDashboardId}`);

    // Close mobile sidebar when item is clicked
    if (onMobileClose) {
      onMobileClose();
    }
  };

  const handleCreateNewDashboard = async (nameOverride) => {
    try {
      // Auto-assign the first available connection to the new dashboard
      const firstConnection = connections.length > 0 ? connections[0].id : null;

      const newDashboard = await createDashboard({
        name: nameOverride?.trim() || 'New Dashboard',
        description: '',
        connection_id: firstConnection,
        layout_config: {
          grid: "12-column",
          breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
        }
      }).unwrap();

      // Refetch dashboards to update the list
      await refetchDashboards();

      // If this was created via the search bar, clear the search input
      if (nameOverride && nameOverride.trim()) {
        setDashboardSearchInput('');
      }

      // Navigate to the newly created dashboard
      navigate(`/dashboard/${newDashboard.id}`);

      // Close mobile sidebar when item is clicked
      if (onMobileClose) {
        onMobileClose();
      }
    } catch (error) {
      console.error('Failed to create dashboard:', error);
    }
  };

  const handleDeleteClick = (e, dashboard) => {
    e.stopPropagation(); // Prevent dashboard selection
    setDashboardToDelete(dashboard);
    setDeleteConfirmOpen(true);
  };

  const handleDeleteSharedDashboardClick = (e, dashboard) => {
    e.stopPropagation();
    e.preventDefault();

    const permission = (dashboard?.permission || '').toLowerCase();
    if (permission !== 'delete') {
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: "You don't have permission to delete this dashboard.",
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
      return;
    }

    handleDeleteClick(e, dashboard);
  };

  const handleDownloadDashboard = (dashboard) => {
    setDashboardMenuOpen(null);

    const triggerDownload = () => {
      if (typeof window !== 'undefined' && window.downloadDashboardPdf) {
        window.downloadDashboardPdf();
      } else {
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('alertNotification', {
            detail: {
              type: 'GENERIC_INFO',
              data: {
                message: 'Open the dashboard first to download.',
                timestamp: new Date().toISOString(),
              },
            },
          }));
        }
      }
    };

    if (dashboard.id !== selectedDashboardId) {
      navigate(`/dashboard/${dashboard.id}`);
      setTimeout(triggerDownload, 900);
    } else {
      triggerDownload();
    }
  };

  // Hover panel helpers
  const openHoverPanel = (type, btnRef) => {
    if (hoverHideTimeoutRef.current) {
      clearTimeout(hoverHideTimeoutRef.current);
      hoverHideTimeoutRef.current = null;
    }
    if (hoverUnmountTimeoutRef.current) {
      clearTimeout(hoverUnmountTimeoutRef.current);
      hoverUnmountTimeoutRef.current = null;
    }
    if (btnRef?.current) {
      setPanelAnchorRect(btnRef.current.getBoundingClientRect());
    }
    setHoveredPanel(type);
    if (!isHoverPanelVisible) {
      requestAnimationFrame(() => setIsHoverPanelVisible(true));
    }
  };

  const scheduleCloseHoverPanel = (gracePeriod = 460) => {
    if (hoverHideTimeoutRef.current) clearTimeout(hoverHideTimeoutRef.current);
    if (hoverUnmountTimeoutRef.current) clearTimeout(hoverUnmountTimeoutRef.current);
    hoverHideTimeoutRef.current = setTimeout(() => {
      setIsHoverPanelVisible(false);
      hoverUnmountTimeoutRef.current = setTimeout(() => {
        setHoveredPanel(null);
        setPanelAnchorRect(null);
      }, 200);
    }, gracePeriod);
  };

  const cancelCloseHoverPanel = () => {
    if (hoverHideTimeoutRef.current) {
      clearTimeout(hoverHideTimeoutRef.current);
      hoverHideTimeoutRef.current = null;
    }
    if (hoverUnmountTimeoutRef.current) {
      clearTimeout(hoverUnmountTimeoutRef.current);
      hoverUnmountTimeoutRef.current = null;
    }
    setIsHoverPanelVisible(true);
  };

  const handleHoverTriggerLeave = (e) => {
    const nextTarget = e?.relatedTarget;
    if (
      nextTarget instanceof Element &&
      nextTarget.closest('[data-sidebar-hover-panel-root="true"]')
    ) {
      return;
    }
    scheduleCloseHoverPanel();
  };

  const handlePinDashboard = async (dashboard) => {
    try {
      await pinDashboard(dashboard.id).unwrap();
    } catch (err) {
      console.error('Failed to toggle pin:', err);
    }
  };

  const handlePinReport = async (report) => {
    try {
      await pinReport(report.id).unwrap();
    } catch (err) {
      console.error('Failed to toggle report pin:', err);
    }
  };

  const handleShareDashboard = (dashboard) => {
    setDashboardMenuOpen(null);

    if (!dashboard?.id) return;

    setDashboardToShare(dashboard);
    setShareModalOpen(true);
  };

  const handleDeleteConfirm = async () => {
    if (!dashboardToDelete) return;

    try {
      await deleteDashboard(dashboardToDelete.id).unwrap();

      // Decide where to navigate next before refetching,
      // using the current in-memory lists of dashboards.
      const allDashboards = [...dashboards, ...sharedDashboards];
      const remainingDashboards = allDashboards.filter(
        (d) => d.id !== dashboardToDelete.id
      );

      if (selectedDashboardId === dashboardToDelete.id) {
        if (remainingDashboards.length > 0) {
          const nextDashboard = remainingDashboards[0];
          navigate(`/dashboard/${nextDashboard.id}`);
        } else {
          navigate('/chat');
        }
      }

      // Refetch dashboards to update the list
      await refetchDashboards();

      setDeleteConfirmOpen(false);
      setDashboardToDelete(null);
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

  const handleDeleteCancel = () => {
    setDeleteConfirmOpen(false);
    setDashboardToDelete(null);
  };

  // Dashboard rename handlers
  const handleEditDashboardName = (dashboard) => {
    setEditingDashboardId(dashboard.id);
    setEditingDashboardName(dashboard.name);
    setDashboardMenuOpen(null);

    setTimeout(() => {
      if (editDashboardInputRef.current) {
        editDashboardInputRef.current.focus();
        editDashboardInputRef.current.select();
      }
    }, 100);
  };

  const handleSaveDashboardName = async () => {
    if (!editingDashboardId || !editingDashboardName.trim()) {
      setEditingDashboardId(null);
      setEditingDashboardName('');
      return;
    }

    try {
      const dashboard = dashboards.find(d => d.id === editingDashboardId);
      if (!dashboard) return;

      await updateDashboard({
        id: editingDashboardId,
        dashboard: {
          name: editingDashboardName.trim(),
          description: dashboard.description || '',
          layout_config: dashboard.layout_config,
          widgets: dashboard.widgets || []
        }
      }).unwrap();

      // Refetch dashboards to update the list immediately
      await refetchDashboards();

      setEditingDashboardId(null);
      setEditingDashboardName('');
    } catch (error) {
      console.error('Error updating dashboard name:', error);
    }
  };

  const handleCancelDashboardEdit = () => {
    setEditingDashboardId(null);
    setEditingDashboardName('');
  };

  const handleDashboardEditKeyPress = (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleSaveDashboardName();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      handleCancelDashboardEdit();
    }
  };

  // Chat session handlers
  const handleCreateNewChatSession = async () => {
    window.dispatchEvent(new CustomEvent('chatNewChatRequested'));
    navigate('/chat');

    // Close mobile sidebar when creating new session
    if (onMobileClose) {
      onMobileClose();
    }
  };

  const handleSelectChatSession = (sessionId) => {
    // If the selected session is already active, do nothing to avoid a stuck loading state
    if (currentSessionId === sessionId) {
      return;
    }
    // Dispatch event to trigger loading state immediately
    window.dispatchEvent(new CustomEvent('chatSessionChanging', { detail: { sessionId } }));

    // Navigate to specific chat session
    navigate(`/chat/${sessionId}`);

    // Close mobile sidebar when selecting session
    if (onMobileClose) {
      onMobileClose();
    }
  };

  const handleDeleteChatSession = async (sessionId) => {
    try {
      await deleteSession(sessionId).unwrap();

      // Refetch sessions to update the list immediately
      await refetchSessions();

      if (currentSessionId === sessionId) {
        navigate('/chat');
      }
    } catch (error) {
      console.error('Error deleting session:', error);
    }
  };

  const handleEditSessionName = (sessionId, sessionName) => {
    setEditingSessionId(sessionId);
    setEditingSessionName(sessionName);

    setTimeout(() => {
      if (editInputRef.current) {
        editInputRef.current.focus();
        editInputRef.current.select();
      }
    }, 100);
  };

  const handleSaveSessionName = async () => {
    if (!editingSessionName.trim() || editingSessionName === sessions.find(s => s.id === editingSessionId)?.session_name) {
      setEditingSessionId(null);
      setEditingSessionName('');
      return;
    }

    try {
      await updateSessionName({
        sessionId: editingSessionId,
        sessionName: editingSessionName.trim()
      }).unwrap();

      // Refetch sessions to update the list immediately
      await refetchSessions();

      setEditingSessionId(null);
      setEditingSessionName('');
    } catch (error) {
      console.error('Error updating session name:', error);
    }
  };

  const handleCancelEdit = () => {
    setEditingSessionId(null);
    setEditingSessionName('');
  };

  const handleEditKeyPress = (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleSaveSessionName();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      handleCancelEdit();
    }
  };

  // Report handlers
  const handleEditReportName = (report) => {
    setEditingReportId(report.id);
    setEditingReportName(report.name);
    setReportMenuOpen(null);

    setTimeout(() => {
      if (editReportInputRef.current) {
        editReportInputRef.current.focus();
        editReportInputRef.current.select();
      }
    }, 100);
  };

  const handleSaveReportName = async () => {
    if (!editingReportId || !editingReportName.trim()) {
      setEditingReportId(null);
      setEditingReportName('');
      return;
    }

    try {
      await updateReport({
        reportId: editingReportId,
        name: editingReportName.trim(),
        description: reports.find(r => r.id === editingReportId)?.description
      }).unwrap();

      // Refetch reports to update the list immediately
      await refetchReports();

      setEditingReportId(null);
      setEditingReportName('');
    } catch (error) {
      console.error('Error updating report name:', error);
    }
  };

  const handleCancelReportEdit = () => {
    setEditingReportId(null);
    setEditingReportName('');
  };

  const handleReportEditKeyPress = (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleSaveReportName();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      handleCancelReportEdit();
    }
  };

  const handleDeleteReport = (report) => {
    setReportToDelete(report);
    setShowDeleteReportModal(true);
    setReportMenuOpen(null);
  };

  const confirmDeleteReport = async () => {
    if (!reportToDelete) return;

    try {
      setIsDeletingReport(true);
      await deleteReport(reportToDelete.id).unwrap();

      // Refetch reports to update the list immediately
      await refetchReports();

      setShowDeleteReportModal(false);
      setReportToDelete(null);

      // Navigate away if we're on the deleted report's page
      if (selectedReportId === reportToDelete.id) {
        navigate('/reports');
      }
    } catch (error) {
      console.error('Failed to delete report:', error);
    } finally {
      setIsDeletingReport(false);
    }
  };

  const handleDownloadReport = async (report) => {
    setDownloadingReports(prev => new Set(prev).add(report.id));
    setReportMenuOpen(null);

    try {
      const response = await authenticatedFetch(`${API_BASE_URL}/reports/${report.id}/export-csv`, {
        method: 'GET'
      });

      if (!response.ok) {
        throw new Error(`Failed to download report (status ${response.status})`);
      }

      const blob = await response.blob();
      const link = document.createElement('a');
      const url = URL.createObjectURL(blob);

      // Try to derive filename from response headers; fallback to safe name
      const contentDisposition = response.headers.get('content-disposition');
      let filename = '';
      if (contentDisposition && contentDisposition.includes('filename=')) {
        const match = contentDisposition.match(/filename="?([^"]+)"?/);
        filename = match?.[1] || '';
      }

      const safeFileName = filename || (report?.name || report.displayName || 'report')
        .replace(/[^a-z0-9]/gi, '_')
        .toLowerCase();

      link.setAttribute('href', url);
      link.setAttribute('download', safeFileName.endsWith('.csv') ? safeFileName : `${safeFileName}.csv`);
      link.style.visibility = 'hidden';
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);
    } catch (error) {
      console.error('Error downloading CSV:', error);
    } finally {
      setDownloadingReports(prev => {
        const newSet = new Set(prev);
        newSet.delete(report.id);
        return newSet;
      });
    }
  };

  const handleShareReport = (report) => {
    setReportMenuOpen(null);

    if (!report?.id) return;

    setReportToShare(report);
    setShareReportModalOpen(true);
  };

  const truncateReportName = (name) => {
    const label = name || 'Untitled Report';
    return label.length > 20 ? `${label.slice(0, 20)}…` : label;
  };

  const renderReportListItem = (report, options = {}) => {
    const {
      allowRename = false,
      allowDelete = false,
      dense = false,
    } = options;

    const isEditing = allowRename && editingReportId === report.id;
    const isSelected = selectedReportId === report.id;
    const basePadding = dense ? 'px-3 py-1.5' : 'px-3 py-2';
    const rowClasses = `flex items-center gap-2 text-sm rounded-md transition-colors ${basePadding} pr-2 ${isSelected ? 'bg-[#383838] text-white' : 'text-white/90 hover:bg-[#383838]'
      }`;
    const displayName = report.displayName || report.name || 'Untitled Report';
    const truncatedName = truncateReportName(displayName);

    // Determine button classes based on which buttons are shown
    const hasRename = allowRename;
    const hasDelete = allowDelete;

    // Share button: top rounded if no rename, otherwise no top rounding
    const shareButtonClasses = [
      'w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]',
      !hasRename ? 'rounded-t-md' : '',
    ].filter(Boolean).join(' ');

    // Download button: bottom rounded if no delete button
    const downloadButtonClasses = [
      'w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31] disabled:opacity-50 disabled:cursor-not-allowed',
      !hasDelete ? 'rounded-b-md' : '',
    ].filter(Boolean).join(' ');

    return (
      <div
        key={report.id}
        className={rowClasses}
      >
        {isEditing ? (
          <div className="flex-1 px-2 py-1">
            <input
              ref={editReportInputRef}
              type="text"
              value={editingReportName}
              onChange={(e) => setEditingReportName(e.target.value)}
              onKeyDown={handleReportEditKeyPress}
              // onBlur={handleSaveReportName}
              className="w-full px-2 py-1 text-xs border border-blue-300 rounded focus:outline-none focus:ring-2 focus:ring-blue-500"
              placeholder="Enter report name..."
            />
          </div>
        ) : (
          <Link
            to={`/reports/${report.id}`}
            onClick={() => {
              if (onMobileClose) onMobileClose();
            }}
            className="flex-1 min-w-0 text-left block"
          >
            <div className="text-sm truncate">
              {truncatedName}
            </div>
          </Link>
        )}

        <div className="relative ml-auto flex-shrink-0" ref={reportMenuOpen === report.id ? reportMenuRef : null}>
          <button
            onClick={(e) => {
              e.stopPropagation();
              setReportMenuOpen(reportMenuOpen === report.id ? null : report.id);
            }}
            className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
            title="More options"
          >
            <MoreVertical className="w-4 h-4" />
          </button>
          {reportMenuOpen === report.id && (
            <div className="absolute right-0 mt-1 w-40 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
              <button
                onClick={(e) => { e.stopPropagation(); handlePinReport(report); setReportMenuOpen(null); }}
                className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31] rounded-t-md"
              >
                {report.is_pinned ? <PinOff className="w-3 h-3" /> : <Pin className="w-3 h-3" />}
                <span>{report.is_pinned ? 'Unpin' : 'Pin'}</span>
              </button>
              {allowRename && (
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    handleEditReportName(report);
                  }}
                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                >
                  <Edit className="w-3 h-3" />
                  <span>Rename</span>
                </button>
              )}
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  handleShareReport(report);
                }}
                className={shareButtonClasses}
              >
                <Share2 className="w-3 h-3" />
                <span>Share</span>
              </button>
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  handleDownloadReport(report);
                }}
                disabled={downloadingReports.has(report.id)}
                className={downloadButtonClasses}
              >
                {downloadingReports.has(report.id) ? (
                  <div className="animate-spin rounded-full h-3 w-3 border-b border-gray-600"></div>
                ) : (
                  <Download className="w-3 h-3" />
                )}
                <span>{downloadingReports.has(report.id) ? 'Downloading...' : 'Download'}</span>
              </button>
              {allowDelete && (
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    handleDeleteReport(report);
                  }}
                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-red-400 hover:bg-[#2A2B31] rounded-b-md"
                >
                  <Trash2 className="w-3 h-3" />
                  <span>Delete</span>
                </button>
              )}
            </div>
          )}
        </div>
      </div>
    );
  };

  // Cleanup hover timeout on unmount
  useEffect(() => {
    return () => {
      if (hoverHideTimeoutRef.current) clearTimeout(hoverHideTimeoutRef.current);
      if (hoverUnmountTimeoutRef.current) clearTimeout(hoverUnmountTimeoutRef.current);
    };
  }, []);

  // Close menu when clicking outside
  useEffect(() => {
    const handleClickOutside = (event) => {
      if (menuRef.current && !menuRef.current.contains(event.target)) {
        setSessionMenuOpen(null);
      }
      if (dashboardMenuRef.current && !dashboardMenuRef.current.contains(event.target)) {
        setDashboardMenuOpen(null);
      }
      if (reportMenuRef.current && !reportMenuRef.current.contains(event.target)) {
        setReportMenuOpen(null);
      }
      if (workspaceSettingsPopupRef.current && !workspaceSettingsPopupRef.current.contains(event.target)) {
        setShowWorkspaceSettingsPopup(false);
      }
    };

    document.addEventListener('mousedown', handleClickOutside);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, []);

  return (
    <>
      <div
        className={`flex flex-col h-screen bg-[#222326] pr-[10px] sticky top-0 box-border pt-[10px] pb-[10px] pl-[10px] pr-0 transition-all duration-300 ease-in-out responsive-sidebar overflow-visible no-print text-white [&_*]:text-white [&_*::placeholder]:text-white/70 [&_*]:text-[15px] [&_button]:transform-gpu [&_button]:transition-all [&_button]:duration-150 [&_button]:ease-out [&_a]:transform-gpu [&_a]:transition-all [&_a]:duration-150 [&_a]:ease-out ${collapsed ? 'w-16 min-w-[64px] max-w-[64px]' : 'w-[250px] min-w-[250px] max-w-[250px]'
          }`}
        onMouseEnter={() => {
          if (!collapsedProp) return;
          if (hoverCollapseTimeoutRef.current) {
            clearTimeout(hoverCollapseTimeoutRef.current);
          }
          setIsHoverExpanded(true);
        }}
        onMouseLeave={() => {
          if (!collapsedProp) return;
          hoverCollapseTimeoutRef.current = setTimeout(() => {
            setIsHoverExpanded(false);
          }, 80);
        }}
      // style={{
      //   backgroundImage: `url(${sidebarBackground})`,
      //   backgroundSize: 'cover',
      //   backgroundPosition: 'center bottom',
      //   backgroundRepeat: 'no-repeat'
      // }}
      >
        {/* Header */}
        <div className={`flex-shrink-0 ${collapsed ? 'p-2 h-16 pt-3' : 'pr-0'}`}>
          <div className={`flex items-center ${collapsed ? 'justify-center' : 'justify-center'}`}>
            <div
              className={`${collapsed ? '' : 'w-full max-w-[234px] h-[30px] mx-auto'} flex items-center justify-between`}
              style={!collapsed ? { opacity: 1 } : undefined}
            >
              {/* Logo on left */}
              <div
                className="flex items-center justify-start"
                style={{ width: '120px', height: '30px', opacity: 1 }}
              >
                <img
                  src={sidebarLogoSrc}
                  alt="Proactive AI Logo"
                  className="w-full h-full object-contain"
                  onError={(e) => {
                    e.target.src = '/logo.png';
                  }}
                />
              </div>

              {/* Search icon on right */}
              {!collapsed && (
                <button
                  onClick={() => setChatSearchModalOpen(true)}
                  className="self-end w-8 h-8 flex items-end justify-center pb-0.5 rounded-[4px] transition-colors duration-200 focus:bg-[#BCAFFF33] active:bg-[#BCAFFF33] flex-shrink-0"
                  title="Search chats"
                >
                  <Search className="w-4 h-4 text-gray-200" />
                </button>
              )}

              {/* Mobile close button */}
              <div className="md:hidden ms-auto">
                <button
                  onClick={onMobileClose}
                  className="p-1 hover:bg-white/10 rounded transition-colors duration-200 flex-shrink-0"
                  title="Close sidebar"
                >
                  <X className="w-4 h-4 text-gray-600" />
                </button>
              </div>
            </div>
          </div>

          {/* Fixed New Chat button below logo (non-superadmin only) */}
          {!collapsed && !isSuperadmin && hasSidebarAccess('chat') && (
            <div className="w-full max-w-[234px] mx-auto mt-[20px] mb-[16px]">
              <button
                onClick={handleCreateNewChatSession}
                className="w-full h-[32px] mx-auto flex items-center justify-center gap-[6px] text-white rounded-[8px] border border-transparent bg-transparent hover:bg-white/5 transition-colors"
                style={{
                  border: '1px solid transparent',
                  borderRadius: '8px',
                  background: 'linear-gradient(#222326, #222326) padding-box, linear-gradient(265.69deg, #00E5FF, #7B5FFF) border-box'
                }}
              >
                <Plus className="w-[16px] h-[16px] text-white" strokeWidth={2} />
                <span className="font-medium text-[15px] leading-[18px]">New Chat</span>
              </button>
            </div>
          )}
        </div>

        {/* Navigation */}
        <nav
          className="flex-1 w-full min-w-0 overflow-y-auto overflow-x-hidden pr-0 custom-scrollbar"
          style={{ scrollbarGutter: 'stable' }}
        >
          <div className={`space-y-1 sm:space-y-2 relative ${collapsed ? '' : 'w-full max-w-[234px] mx-auto pl-0 pr-[5px]'}`}>
            {isSuperadmin && (
              <>
                <button
                  onClick={() => navigate('/dashboard')}
                  className={`w-full max-w-[234px] h-[33px] mx-auto flex items-center gap-2 px-3 text-sm rounded-md transition-colors ${location.pathname.startsWith('/dashboard')
                    ? 'bg-[#383838] text-white'
                    : 'text-gray-300 hover:bg-white/10'
                    }`}
                >
                  {!collapsed && <span className="font-medium">Dashboard</span>}
                </button>
                <button
                  onClick={() => navigate('/superadmin/companies')}
                  className={`w-full max-w-[234px] h-[33px] mx-auto flex items-center gap-2 px-3 text-sm rounded-md transition-colors ${location.pathname.startsWith('/superadmin/companies')
                    ? 'bg-[#383838] text-white'
                    : 'text-gray-300 hover:bg-white/10'
                    }`}
                >
                  {!collapsed && <span className="font-medium">Companies</span>}
                </button>
                <button
                  onClick={() => navigate('/superadmin/industries')}
                  className={`w-full max-w-[234px] h-[33px] mx-auto flex items-center gap-2 px-3 text-sm rounded-md transition-colors ${location.pathname.startsWith('/superadmin/industries')
                    ? 'bg-[#383838] text-white'
                    : 'text-gray-300 hover:bg-white/10'
                    }`}
                >
                  {!collapsed && <span className="font-medium">Industry</span>}
                </button>
                <button
                  onClick={() => navigate('/superadmin/config')}
                  className={`w-full max-w-[234px] h-[34px] mx-auto flex items-center gap-2 px-3 text-sm rounded-md transition-colors ${location.pathname.startsWith('/superadmin/config')
                    ? 'bg-[#383838] text-white'
                    : 'text-gray-300 hover:bg-white/10'
                    }`}
                >
                  {!collapsed && (
                    <span
                      className="inline-flex items-center uppercase"
                      style={{
                        fontFamily: 'Inter Tight',
                        fontWeight: 500,
                        fontSize: '12px',
                        lineHeight: '16px',
                        letterSpacing: '0.05em',
                        textAlign: 'center',
                        verticalAlign: 'middle',
                        backgroundColor: '#68696C',
                      }}
                    >
                      CONFIGURATION
                    </span>
                  )}
                </button>
                <button
                  onClick={() => navigate('/superadmin/subscriptions')}
                  className={`w-full max-w-[234px] h-[33px] mx-auto flex items-center gap-2 px-3 text-sm rounded-md transition-colors ${location.pathname.startsWith('/superadmin/subscriptions')
                    ? 'bg-[#383838] text-white'
                    : 'text-gray-300 hover:bg-white/10'
                    }`}
                >
                  {!collapsed && <span className="font-medium">Subscriptions</span>}
                </button>
                <button
                  onClick={() => navigate('/superadmin/connection-health')}
                  className={`w-full max-w-[234px] h-[33px] mx-auto flex items-center gap-2 px-3 text-sm rounded-md transition-colors ${location.pathname.startsWith('/superadmin/connection-health')
                    ? 'bg-[#383838] text-white'
                    : 'text-gray-300 hover:bg-white/10'
                    }`}
                >
                  {!collapsed && <span className="font-medium">Connection Health</span>}
                </button>
              </>
            )}
            {!isSuperadmin && (
              <>
                <div className="flex flex-col gap-[12px]">
                  {/* Main tabs container */}
                  <div className="flex flex-col gap-0 [&_button]:rounded-[8px]">

                    {/* Chat Tab with Sessions Accordion (chat permission) */}
                    {!collapsed && hasSidebarAccess('chat') && (
                      <div
                        className="order-4"
                        onMouseEnter={() => setIsChatSectionHovered(true)}
                        onMouseLeave={() => setIsChatSectionHovered(false)}
                      >
                        <button
                          onClick={() => {
                            refetchSessions();
                            setChatSessionsExpanded(!chatSessionsExpanded);
                          }}
                          className="relative icon-rotate overflow-hidden w-full max-w-[234px] h-[33px] mx-auto flex items-center justify-start gap-[2px] py-[8px] px-[8px] text-sm rounded-[8px] border-2 border-transparent transition-colors text-white/90 hover:text-[#E1DBFF] mt-[12px]"
                        >
                          <span className='font-medium'>Chats</span>
                          <ChevronDown
                            className={`!w-4 !h-4 !text-white transition-all ${(!chatSessionsExpanded || isChatSectionHovered) ? 'opacity-100' : 'opacity-0'} ${chatSessionsExpanded ? 'rotate-90' : ''}`}
                          />
                        </button>

                        {/* Chat Sessions List */}
                        {chatSessionsExpanded && (
                          <div className="py-[8px] rounded-[16px]  pl-0 pr-0">
                            {sessions.length === 0 ? (
                              <div className="px-3 py-2 text-xs text-gray-500">
                                No chat sessions yet
                              </div>
                            ) : (
                              sortedSessions.map((session) => (
                                <div
                                  key={session.id}
                                  onMouseEnter={(e) => {
                                    setHoveredSessionId(session.id);
                                    const labelEl = e.currentTarget.querySelector('[data-chat-session-name="true"]');
                                    const isTruncated = labelEl
                                      ? labelEl.scrollWidth > labelEl.clientWidth
                                      : false;
                                    if (!isTruncated) {
                                      setChatNameTooltip((prev) => ({ ...prev, visible: false }));
                                      return;
                                    }
                                    const rect = e.currentTarget.getBoundingClientRect();
                                    setChatNameTooltip({
                                      visible: true,
                                      text: session.session_name,
                                      top: rect.top + rect.height / 2,
                                      left: rect.right + 8,
                                    });
                                  }}
                                  onMouseLeave={() => {
                                    setHoveredSessionId((prev) => (prev === session.id ? null : prev));
                                    setChatNameTooltip((prev) => ({ ...prev, visible: false }));
                                  }}
                                  className={`[&:has(.child-dropdown)]:z-[99] group relative overflow-visible rounded-lg border-l-2 h-[33px] px-[8px] mx-[8px] transform-gpu transition-all duration-200 ease-out ${session.id === currentSessionId
                                    ? 'bg-[#7B5FFF1A] border-l-[#7B5FFF]'
                                    : 'hover:bg-[#4B4C5066] border-l-transparent'
                                    }`}
                                >
                                  {editingSessionId === session.id ? (
                                    <div className="p-2 space-y-2">
                                      <input
                                        ref={editInputRef}
                                        type="text"
                                        value={editingSessionName}
                                        onChange={(e) => setEditingSessionName(e.target.value)}
                                        onKeyDown={handleEditKeyPress}
                                        // onBlur={handleSaveSessionName}
                                        className="w-full px-2 py-1 text-xs border border-[#383838] bg-[#15161A] text-white rounded focus:outline-none focus:ring-1 focus:ring-[#7B5FFF]"
                                        placeholder="Enter session name..."
                                      />
                                      <div className="flex items-center gap-1">
                                        <button
                                          onClick={handleSaveSessionName}
                                          className="px-2 py-1 text-xs bg-[#7B5FFF] text-white rounded hover:bg-[#6a4fe0]"
                                        >
                                          Save
                                        </button>
                                        <button
                                          onClick={handleCancelEdit}
                                          className="px-2 py-1 text-xs bg-[#25262A] text-gray-300 rounded hover:bg-[#2d2f34]"
                                        >
                                          Cancel
                                        </button>
                                      </div>
                                    </div>
                                  ) : (
                                    <div className="flex h-full w-full items-center pr-1">
                                      <button
                                        onClick={() => handleSelectChatSession(session.id)}
                                        className="bgcustom1 flex h-full min-w-0 flex-1 items-center text-left"
                                      >
                                        <div className="flex min-w-0 items-center gap-2">
                                          <div className="relative min-w-0">
                                            <div
                                              data-chat-session-name="true"
                                              className={`peer min-w-0 truncate capitalize transition-colors ${session.id === currentSessionId
                                                ? '!text-[#E1DBFF]'
                                                : '!text-[#B9BABB] group-hover:!text-[#E1DBFF]'
                                                }`}
                                              style={{
                                                fontFamily: 'Inter Tight',
                                                fontWeight: 500,
                                                fontSize: '15px',
                                                lineHeight: '17px',
                                                letterSpacing: '0',
                                                verticalAlign: 'middle',
                                              }}
                                            >
                                              {session.session_name}
                                            </div>
                                          </div>
                                        </div>
                                      </button>
                                      <div className="bgcustom2 relative flex-shrink-0" ref={sessionMenuOpen === session.id ? menuRef : null}>
                                        {(session.id === currentSessionId || sessionMenuOpen === session.id || hoveredSessionId === session.id) && (
                                          <span
                                            onClick={(e) => {
                                              e.stopPropagation();
                                              setSessionMenuOpen(sessionMenuOpen === session.id ? null : session.id);
                                            }}
                                            className={`inline-flex h-[20px] w-[20px] items-center justify-center rounded-[4px] transition-all ${sessionMenuOpen === session.id ? 'bg-[#BCAFFF33]' : 'hover:bg-[#BCAFFF33]'
                                              }`}
                                            title="More options"
                                            role="button"
                                            tabIndex={0}
                                            onKeyDown={(e) => {
                                              if (e.key === 'Enter' || e.key === ' ') {
                                                e.preventDefault();
                                                e.stopPropagation();
                                                setSessionMenuOpen(sessionMenuOpen === session.id ? null : session.id);
                                              }
                                            }}
                                          >
                                            <MoreHorizontal className="!w-4 !h-4 !text-white/50" />
                                          </span>
                                        )}
                                        {sessionMenuOpen === session.id && (
                                          <div className="absolute child-dropdown right-0 mt-1 w-32 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-[100002]">
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                handleEditSessionName(session.id, session.session_name);
                                                setSessionMenuOpen(null);
                                              }}
                                              className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                            >
                                              <Edit className="w-3 h-3" />
                                              <span>Rename</span>
                                            </button>
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                handleDeleteChatSession(session.id);
                                                setSessionMenuOpen(null);
                                              }}
                                              className="w-full flex items-center gap-2 px-3 py-2 text-xs text-red-400 hover:bg-[#2A2B31]"
                                            >
                                              <Trash2 className="w-3 h-3" />
                                              <span>Delete</span>
                                            </button>
                                          </div>
                                        )}
                                      </div>
                                    </div>
                                  )}
                                </div>
                              ))
                            )}
                            {chatNameTooltip.visible && ReactDOM.createPortal(
                              <span
                                className="pointer-events-none fixed z-[100001] -translate-y-1/2 whitespace-nowrap rounded-[8px] py-[8px] px-[8px] text-white border border-[#4B4C50]"
                                style={{
                                  top: chatNameTooltip.top,
                                  left: chatNameTooltip.left,
                                  background: 'rgba(75, 76, 80, 0.5)',
                                  backdropFilter: 'blur(15px)',
                                  WebkitBackdropFilter: 'blur(24px)',
                                  fontFamily: 'Inter Tight',
                                  fontWeight: 500,
                                  fontSize: '12px',
                                  lineHeight: '13px',
                                  letterSpacing: '0',
                                  verticalAlign: 'middle',
                                }}
                              >
                                {chatNameTooltip.text}
                              </span>,
                              document.body
                            )}
                          </div>
                        )}
                      </div>
                    )}

                    {/* Forecast Tab */}
                    {/* <button
              onClick={() => handleNavClick('forecast')}
              className={`w-full flex items-center gap-2 px-3 py-2 text-sm rounded-md transition-colors ${
                activeTab === 'forecast'
                  ? 'bg-gray-200 text-gray-900'
                  : 'text-gray-300 hover:bg-white/10'
              }`}
            >
              <Activity className="w-4 h-4" />
              {!collapsed && <span className='font-medium'>Forecast</span>}
            </button> */}

                    {/* Admin Feedback Nav (admin only)
            {(isAdmin || isSuperadmin) && (
              <button
                onClick={() => navigate('/adminFeedback')}
                className={`w-full flex items-center gap-2 px-3 py-2 text-sm rounded-md transition-colors ${
                  location.pathname.startsWith('/adminFeedback')
                    ? 'bg-gray-200 text-gray-900'
                    : 'text-gray-300 hover:bg-white/10'
                }`}
              >
                <Clipboard className="w-4 h-4" />
                {!collapsed && <span className="font-medium">Admin Feedback</span>}
              </button>
            )} */}

                    {/* Admin Chats Nav (admin only)
            {(isAdmin || isSuperadmin) && (
              <button
                onClick={() => navigate('/adminChats')}
                className={`w-full flex items-center gap-2 px-3 py-2 text-sm rounded-md transition-colors ${
                  location.pathname.startsWith('/adminChats')
                    ? 'bg-gray-200 text-gray-900'
                    : 'text-gray-300 hover:bg-white/10'
                }`}
              >
                <MessageCircle className="w-4 h-4" />
                {!collapsed && <span className="font-medium">Admin Chats</span>}
              </button>
            )} */}

                    {/* Dashboards Section – built-in dashboards only (requires 'dashboards') */}
                    {!collapsed && hasSidebarAccess('dashboards') && (
                      <div className="order-1">
                        {/* <div className="px-3 py-2 text-xs font-semibold text-gray-500 uppercase tracking-wide">
                  Dashboards
                </div> */}
                        <button
                          ref={dashboardBtnRef}
                          className={`group relative overflow-hidden flex w-full max-w-[234px] h-[33px] mx-auto items-center justify-between py-[8px] px-[8px] text-sm rounded-[8px] border-l-2 transition-colors cursor-pointer ${isDashboardTabSelected || hoveredPanel === 'dashboard'
                            ? 'bg-[#7B5FFF1A] !text-[#E1DBFF] border-l-[#7B5FFF]'
                            : '!text-gray-300 hover:!text-[#E1DBFF] hover:bg-[#7B5FFF1A] border-l-transparent hover:border-l-[#7B5FFF]'
                            }`}
                        >
                          <div className="flex items-center">
                            <span className={`font-medium ${isDashboardTabSelected || hoveredPanel === 'dashboard'
                              ? '!text-[#E1DBFF]'
                              : '!text-gray-300 group-hover:!text-[#E1DBFF]'
                              }`}>Dashboards</span>
                          </div>
                          <span
                            className={`ml-2 inline-flex h-[20px] w-[20px] items-center justify-center rounded-[4px] transition-all ${hoveredPanel === 'dashboard'
                              ? 'opacity-100 pointer-events-auto bg-[#BCAFFF33]'
                              : 'opacity-0 pointer-events-none group-hover:opacity-100 group-hover:pointer-events-auto'
                              }`}
                            onMouseEnter={() => openHoverPanel('dashboard', dashboardBtnRef)}
                            onMouseLeave={handleHoverTriggerLeave}
                          >
                            <MoreHorizontal className="!w-4 !h-4 !text-white/50" />
                          </span>
                        </button>
                        {/* Dashboard Categories */}
                        <div className="space-y-1">
                          {/* {loadingDashboards ? (
                          <div className="px-3 py-2 text-sm text-gray-500">
                            Loading dashboards...
                          </div>
                        ) : <><div>yrr</div> <div>yrr</div></>
                        
                        } */}
                          {/* Overview & default dashboards (require 'dashboards' permission) */}
                          {mainDashboardsExpanded && hasSidebarAccess('dashboards') && (
                            <>
                              {loadingDashboards ? (
                                <div className="px-3 py-2 text-sm text-gray-500">
                                  Loading dashboards...
                                </div>
                              ) : (
                                <>
                                  {/* Overview */}
                                  {(() => {
                                    const key = 'overview';
                                    const defaultDashboard = getDefaultDashboardForKey(key);
                                    const isAvailable = hasDefaultDashboard(key);
                                    const isSelected = selectedDashboardId === key;

                                    return (
                                      <div
                                        className={`w-full flex items-center justify-between px-3 py-2 text-sm rounded-md transition-colors ${isSelected
                                          ? 'bg-[#383838] text-white'
                                          : isAvailable
                                            ? 'text-white/90 hover:bg-[#383838]'
                                            : 'text-gray-400 cursor-not-allowed'
                                          }`}
                                      >
                                        <button
                                          onClick={() => handleDashboardSubClick(key)}
                                          disabled={!isAvailable}
                                          title={!isAvailable ? 'Generate dashboards from a connection to enable this' : ''}
                                          className="flex items-center gap-2 flex-1 text-left"
                                        >
                                          <span>Overview</span>
                                        </button>
                                        {defaultDashboard && (
                                          <div
                                            className="relative ml-1"
                                            ref={dashboardMenuOpen === defaultDashboard.id ? dashboardMenuRef : null}
                                          >
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setDashboardMenuOpen(
                                                  dashboardMenuOpen === defaultDashboard.id ? null : defaultDashboard.id
                                                );
                                              }}
                                              className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                              title="More options"
                                            >
                                              <MoreVertical className="w-4 h-4" />
                                            </button>
                                            {dashboardMenuOpen === defaultDashboard.id && (
                                              <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleDownloadDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Download className="w-3 h-3" />
                                                  <span>Download PDF</span>
                                                </button>
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleShareDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Share2 className="w-3 h-3" />
                                                  <span>Share PDF</span>
                                                </button>
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })()}

                                  {/* Sales Dashboard */}
                                  {(() => {
                                    const key = 'sales';
                                    const defaultDashboard = getDefaultDashboardForKey(key);
                                    const isAvailable = hasDefaultDashboard('sales') || hasDefaultDashboard('e-commerce');
                                    const isSelected = selectedDashboardId === key;

                                    return (
                                      <div
                                        className={`w-full flex items-center justify-between px-3 py-2 text-sm rounded-md transition-colors ${isSelected
                                          ? 'bg-[#383838] text-white'
                                          : isAvailable
                                            ? 'text-white/90 hover:bg-[#383838]'
                                            : 'text-gray-400 cursor-not-allowed'
                                          }`}
                                      >
                                        <button
                                          onClick={() => handleDashboardSubClick(key)}
                                          disabled={!isAvailable}
                                          title={
                                            !isAvailable ? 'Generate dashboards from a connection to enable this' : ''
                                          }
                                          className="flex items-center gap-2 flex-1 text-left"
                                        >
                                          <span>Sales Dashboard</span>
                                        </button>
                                        {defaultDashboard && (
                                          <div
                                            className="relative ml-1"
                                            ref={dashboardMenuOpen === defaultDashboard.id ? dashboardMenuRef : null}
                                          >
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setDashboardMenuOpen(
                                                  dashboardMenuOpen === defaultDashboard.id ? null : defaultDashboard.id
                                                );
                                              }}
                                              className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                              title="More options"
                                            >
                                              <MoreVertical className="w-4 h-4" />
                                            </button>
                                            {dashboardMenuOpen === defaultDashboard.id && (
                                              <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleDownloadDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Download className="w-3 h-3" />
                                                  <span>Download PDF</span>
                                                </button>
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleShareDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Share2 className="w-3 h-3" />
                                                  <span>Share PDF</span>
                                                </button>
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })()}

                                  {/* Customer Dashboard */}
                                  {(() => {
                                    const key = 'customer';
                                    const defaultDashboard = getDefaultDashboardForKey(key);
                                    const isAvailable = hasDefaultDashboard(key);
                                    const isSelected = selectedDashboardId === key;

                                    return (
                                      <div
                                        className={`w-full flex items-center justify-between px-3 py-2 text-sm rounded-md transition-colors ${isSelected
                                          ? 'bg-[#383838] text-white'
                                          : isAvailable
                                            ? 'text-white/90 hover:bg-[#383838]'
                                            : 'text-gray-400 cursor-not-allowed'
                                          }`}
                                      >
                                        <button
                                          onClick={() => handleDashboardSubClick(key)}
                                          disabled={!isAvailable}
                                          title={!isAvailable ? 'Generate dashboards from a connection to enable this' : ''}
                                          className="flex items-center gap-2 flex-1 text-left"
                                        >
                                          <span>Customer Dashboard</span>
                                        </button>
                                        {defaultDashboard && (
                                          <div
                                            className="relative ml-1"
                                            ref={dashboardMenuOpen === defaultDashboard.id ? dashboardMenuRef : null}
                                          >
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setDashboardMenuOpen(
                                                  dashboardMenuOpen === defaultDashboard.id ? null : defaultDashboard.id
                                                );
                                              }}
                                              className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                              title="More options"
                                            >
                                              <MoreVertical className="w-4 h-4" />
                                            </button>
                                            {dashboardMenuOpen === defaultDashboard.id && (
                                              <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleDownloadDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Download className="w-3 h-3" />
                                                  <span>Download PDF</span>
                                                </button>
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleShareDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Share2 className="w-3 h-3" />
                                                  <span>Share PDF</span>
                                                </button>
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })()}

                                  {/* Product Dashboard */}
                                  {(() => {
                                    const key = 'product';
                                    const defaultDashboard = getDefaultDashboardForKey(key);
                                    const isAvailable = hasDefaultDashboard(key);
                                    const isSelected = selectedDashboardId === key;

                                    return (
                                      <div
                                        className={`w-full flex items-center justify-between px-3 py-2 text-sm rounded-md transition-colors ${isSelected
                                          ? 'bg-[#383838] text-white'
                                          : isAvailable
                                            ? 'text-white/90 hover:bg-[#383838]'
                                            : 'text-gray-400 cursor-not-allowed'
                                          }`}
                                      >
                                        <button
                                          onClick={() => handleDashboardSubClick(key)}
                                          disabled={!isAvailable}
                                          title={!isAvailable ? 'Generate dashboards from a connection to enable this' : ''}
                                          className="flex items-center gap-2 flex-1 text-left"
                                        >
                                          <span>Product Dashboard</span>
                                        </button>
                                        {defaultDashboard && (
                                          <div
                                            className="relative ml-1"
                                            ref={dashboardMenuOpen === defaultDashboard.id ? dashboardMenuRef : null}
                                          >
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setDashboardMenuOpen(
                                                  dashboardMenuOpen === defaultDashboard.id ? null : defaultDashboard.id
                                                );
                                              }}
                                              className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                              title="More options"
                                            >
                                              <MoreVertical className="w-4 h-4" />
                                            </button>
                                            {dashboardMenuOpen === defaultDashboard.id && (
                                              <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleDownloadDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Download className="w-3 h-3" />
                                                  <span>Download PDF</span>
                                                </button>
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleShareDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Share2 className="w-3 h-3" />
                                                  <span>Share PDF</span>
                                                </button>
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })()}

                                  {/* Revenue Dashboard */}
                                  {(() => {
                                    const key = 'revenue';
                                    const defaultDashboard = getDefaultDashboardForKey(key);
                                    const isAvailable = hasDefaultDashboard(key);
                                    const isSelected = selectedDashboardId === key;

                                    return (
                                      <div
                                        className={`w-full flex items-center justify-between px-3 py-2 text-sm rounded-md transition-colors ${isSelected
                                          ? 'bg-[#383838] text-white'
                                          : isAvailable
                                            ? 'text-white/90 hover:bg-[#383838]'
                                            : 'text-gray-400 cursor-not-allowed'
                                          }`}
                                      >
                                        <button
                                          onClick={() => handleDashboardSubClick(key)}
                                          disabled={!isAvailable}
                                          title={!isAvailable ? 'Generate dashboards from a connection to enable this' : ''}
                                          className="flex items-center gap-2 flex-1 text-left"
                                        >
                                          <span>Revenue Dashboard</span>
                                        </button>
                                        {defaultDashboard && (
                                          <div
                                            className="relative ml-1"
                                            ref={dashboardMenuOpen === defaultDashboard.id ? dashboardMenuRef : null}
                                          >
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setDashboardMenuOpen(
                                                  dashboardMenuOpen === defaultDashboard.id ? null : defaultDashboard.id
                                                );
                                              }}
                                              className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                              title="More options"
                                            >
                                              <MoreVertical className="w-4 h-4" />
                                            </button>
                                            {dashboardMenuOpen === defaultDashboard.id && (
                                              <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleDownloadDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Download className="w-3 h-3" />
                                                  <span>Download PDF</span>
                                                </button>
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleShareDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Share2 className="w-3 h-3" />
                                                  <span>Share PDF</span>
                                                </button>
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })()}

                                  {/* Inventory Dashboard */}
                                  {(() => {
                                    const key = 'inventory';
                                    const defaultDashboard = getDefaultDashboardForKey(key);
                                    const isAvailable = hasDefaultDashboard(key);
                                    const isSelected = selectedDashboardId === key;

                                    return (
                                      <div
                                        className={`w-full flex items-center justify-between px-3 py-2 text-sm rounded-md transition-colors ${isSelected
                                          ? 'bg-[#383838] text-white'
                                          : isAvailable
                                            ? 'text-white/90 hover:bg-[#383838]'
                                            : 'text-gray-400 cursor-not-allowed'
                                          }`}
                                      >
                                        <button
                                          onClick={() => handleDashboardSubClick(key)}
                                          disabled={!isAvailable}
                                          title={!isAvailable ? 'Generate dashboards from a connection to enable this' : ''}
                                          className="flex items-center gap-2 flex-1 text-left"
                                        >
                                          <span>Inventory Dashboard</span>
                                        </button>
                                        {defaultDashboard && (
                                          <div
                                            className="relative ml-1"
                                            ref={dashboardMenuOpen === defaultDashboard.id ? dashboardMenuRef : null}
                                          >
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setDashboardMenuOpen(
                                                  dashboardMenuOpen === defaultDashboard.id ? null : defaultDashboard.id
                                                );
                                              }}
                                              className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                              title="More options"
                                            >
                                              <MoreVertical className="w-4 h-4" />
                                            </button>
                                            {dashboardMenuOpen === defaultDashboard.id && (
                                              <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleDownloadDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Download className="w-3 h-3" />
                                                  <span>Download PDF</span>
                                                </button>
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleShareDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Share2 className="w-3 h-3" />
                                                  <span>Share PDF</span>
                                                </button>
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })()}

                                  {/* Order Management */}
                                  {(() => {
                                    const key = 'order-management';
                                    const defaultDashboard = getDefaultDashboardForKey(key);
                                    const isAvailable = hasDefaultDashboard('order management');
                                    const isSelected = selectedDashboardId === key;

                                    return (
                                      <div
                                        className={`w-full flex items-center justify-between px-3 py-2 text-sm rounded-md transition-colors ${isSelected
                                          ? 'bg-[#383838] text-white'
                                          : isAvailable
                                            ? 'text-white/90 hover:bg-[#383838]'
                                            : 'text-gray-400 cursor-not-allowed'
                                          }`}
                                      >
                                        <button
                                          onClick={() => handleDashboardSubClick(key)}
                                          disabled={!isAvailable}
                                          title={!isAvailable ? 'Generate dashboards from a connection to enable this' : ''}
                                          className="flex items-center gap-2 flex-1 text-left"
                                        >
                                          <span>Order Management</span>
                                        </button>
                                        {defaultDashboard && (
                                          <div
                                            className="relative ml-1"
                                            ref={dashboardMenuOpen === defaultDashboard.id ? dashboardMenuRef : null}
                                          >
                                            <button
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setDashboardMenuOpen(
                                                  dashboardMenuOpen === defaultDashboard.id ? null : defaultDashboard.id
                                                );
                                              }}
                                              className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                              title="More options"
                                            >
                                              <MoreVertical className="w-4 h-4" />
                                            </button>
                                            {dashboardMenuOpen === defaultDashboard.id && (
                                              <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleDownloadDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Download className="w-3 h-3" />
                                                  <span>Download PDF</span>
                                                </button>
                                                <button
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleShareDashboard(defaultDashboard);
                                                  }}
                                                  className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                >
                                                  <Share2 className="w-3 h-3" />
                                                  <span>Share PDF</span>
                                                </button>
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })()}

                                  {/* Note: Order Fulfillment and Return Management remain hidden/commented */}
                                </>
                              )}
                            </>
                          )}



                          {/* MOVED: user_dashboards and shared_with_me are rendered outside this block */}
                          {false && (
                            <div className="my-2">
                              <button
                                onClick={() => setCustomDashboardsExpanded(!customDashboardsExpanded)}
                                className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-300 hover:bg-white/10 rounded-md transition-colors"
                              >
                                <div className="flex items-center gap-2">
                                  <BarChart3 className="w-4 h-4" />
                                  <span className='font-medium'>User Dashboards</span>
                                </div>
                                <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${customDashboardsExpanded ? 'rotate-180' : ''}`} />
                              </button>

                              {customDashboardsExpanded && (
                                <div className="space-y-1 max-h-[20vh] overflow-y-auto custom-scrollbar">
                                  <div className="sticky top-0 bg-[#1f232d]/85 backdrop-blur-md z-10 px-3 pt-2 pb-2 space-y-2 border-b border-white/10">
                                    <input
                                      type="text"
                                      value={dashboardSearchInput}
                                      onChange={(e) => setDashboardSearchInput(e.target.value)}
                                      placeholder="Search dashboards..."
                                      className="w-full px-2 py-1 text-xs border border-gray-300 rounded-md focus:outline-none focus:ring-1 focus:ring-blue-500"
                                    />
                                    {canCreateDashboardFromSearch && (
                                      <button
                                        onClick={() => handleCreateNewDashboard(dashboardSearchInput.trim())}
                                        disabled={isCreating}
                                        className="w-full flex items-center gap-2 px-2 py-1 text-xs text-blue-600 hover:bg-blue-50 rounded-md transition-colors disabled:opacity-50 disabled:cursor-not-allowed border border-dashed border-blue-300 hover:border-blue-400"
                                      >
                                        {isCreating ? (
                                          <>
                                            <div className="animate-spin rounded-full h-3 w-3 border-b-2 border-blue-600"></div>
                                            <span>Creating...</span>
                                          </>
                                        ) : (
                                          <>
                                            <Plus className="h-3 w-3" />
                                            <span>
                                              Create dashboard &quot;{dashboardSearchInput.trim()}&quot;
                                            </span>
                                          </>
                                        )}
                                      </button>
                                    )}
                                  </div>

                                  {/* Dashboard List */}
                                  {loadingDashboards ? (
                                    <div className="px-3 py-2 text-sm text-gray-500">
                                      Loading dashboards...
                                    </div>
                                  ) : filteredDashboards.length > 0 ? (
                                    filteredDashboards.map((dashboard) => (
                                      <div
                                        key={dashboard.id}
                                        className={`flex items-center justify-between  text-sm rounded-md transition-colors ${selectedDashboardId === dashboard.id
                                          ? 'bg-[#383838] text-white pr-2'
                                          : 'text-white/90 hover:bg-[#383838] pr-2'
                                          }`}
                                      >
                                        {editingDashboardId === dashboard.id ? (
                                          <div className="flex-1 p-2 space-y-2">
                                            <input
                                              ref={editDashboardInputRef}
                                              type="text"
                                              value={editingDashboardName}
                                              onChange={(e) => setEditingDashboardName(e.target.value)}
                                              onKeyDown={handleDashboardEditKeyPress}
                                              // onBlur={handleSaveDashboardName}
                                              className="w-full px-2 py-1 text-xs border border-[#383838] bg-[#15161A] text-white rounded focus:outline-none focus:ring-1 focus:ring-[#7B5FFF]"
                                              placeholder="Enter dashboard name..."
                                            />
                                            <div className="flex items-center gap-1">
                                              <button
                                                onClick={handleSaveDashboardName}
                                                className="px-2 py-1 text-xs bg-[#7B5FFF] text-white rounded hover:bg-[#6a4fe0]"
                                              >
                                                Save
                                              </button>
                                              <button
                                                onClick={handleCancelDashboardEdit}
                                                className="px-2 py-1 text-xs bg-[#25262A] text-gray-300 rounded hover:bg-[#2d2f34]"
                                              >
                                                Cancel
                                              </button>
                                            </div>
                                          </div>
                                        ) : (
                                          <>
                                            <Link
                                              to={`/dashboard/${dashboard.id}`}
                                              onClick={() => {
                                                if (onMobileClose) onMobileClose();
                                              }}
                                              className="flex-1 text-left px-3 py-2 block"
                                            >
                                              <div className="">
                                                {dashboard.name.length > 20
                                                  ? `${dashboard.name.substring(0, 20)}...`
                                                  : dashboard.name}
                                              </div>
                                            </Link>
                                            <div className="relative" ref={dashboardMenuOpen === dashboard.id ? dashboardMenuRef : null}>
                                              <button
                                                onClick={(e) => {
                                                  e.stopPropagation();
                                                  setDashboardMenuOpen(dashboardMenuOpen === dashboard.id ? null : dashboard.id);
                                                }}
                                                className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                                title="More options"
                                              >
                                                <MoreVertical className="w-4 h-4" />
                                              </button>
                                              {dashboardMenuOpen === dashboard.id && (
                                                <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                  <button
                                                    onClick={(e) => {
                                                      e.stopPropagation();
                                                      handleDownloadDashboard(dashboard);
                                                    }}
                                                    className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                  >
                                                    <Download className="w-3 h-3" />
                                                    <span>Download PDF</span>
                                                  </button>
                                                  <button
                                                    onClick={(e) => {
                                                      e.stopPropagation();
                                                      handleShareDashboard(dashboard);
                                                    }}
                                                    className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                  >
                                                    <Share2 className="w-3 h-3" />
                                                    <span>Share PDF</span>
                                                  </button>
                                                  {!dashboard.is_default && (
                                                    <button
                                                      onClick={(e) => {
                                                        e.stopPropagation();
                                                        handleEditDashboardName(dashboard);
                                                        setDashboardMenuOpen(null);
                                                      }}
                                                      className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                    >
                                                      <Edit className="w-3 h-3" />
                                                      <span>Rename</span>
                                                    </button>
                                                  )}
                                                  {!dashboard.is_default && (
                                                    <button
                                                      onClick={(e) => {
                                                        e.stopPropagation();
                                                        handleDeleteClick(e, dashboard);
                                                        setDashboardMenuOpen(null);
                                                      }}
                                                      disabled={isDeleting}
                                                      className="w-full flex items-center gap-2 px-3 py-2 text-xs text-red-400 hover:bg-[#2A2B31] rounded-b-md disabled:opacity-50 disabled:cursor-not-allowed"
                                                    >
                                                      <Trash2 className="w-3 h-3" />
                                                      <span>Delete</span>
                                                    </button>
                                                  )}
                                                </div>
                                              )}
                                            </div>
                                          </>
                                        )}
                                      </div>
                                    ))
                                  ) : (
                                    <div className="px-3 py-2 text-sm text-gray-500">
                                      No user generated dashboards yet
                                    </div>
                                  )}
                                </div>
                              )}
                            </div>
                          )}

                          {/* MOVED: shared_with_me is rendered outside this block */}
                          {false && (
                            <div className="my-2">
                              <button
                                onClick={() => setSharedDashboardsExpanded(!sharedDashboardsExpanded)}
                                className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-300 hover:bg-white/10 rounded-md transition-colors"
                              >
                                <div className="flex items-center gap-2">
                                  <Share2 className="w-4 h-4" />
                                  <span className="font-medium">Shared with Me</span>
                                </div>
                                <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${sharedDashboardsExpanded ? 'rotate-180' : ''}`} />
                              </button>

                              {sharedDashboardsExpanded && (
                                <div className="space-y-1">
                                  <div className="px-3 pt-2">
                                    <input
                                      type="text"
                                      value={sharedDashboardSearchInput}
                                      onChange={(e) => setSharedDashboardSearchInput(e.target.value)}
                                      placeholder="Search shared dashboards..."
                                      className="w-full px-2 py-1 text-xs border border-gray-300 rounded-md focus:outline-none focus:ring-1 focus:ring-blue-500"
                                    />
                                  </div>
                                  {loadingSharedDashboards ? (
                                    <div className="px-3 py-2 text-sm text-gray-500">
                                      Loading shared dashboards...
                                    </div>
                                  ) : sharedDashboards.length > 0 ? (
                                    sharedDashboards
                                      .filter((dashboard) => {
                                        const term = sharedDashboardSearchInput.trim().toLowerCase();
                                        if (!term) return true;
                                        return (dashboard.name || '').toLowerCase().includes(term);
                                      })
                                      .map((dashboard) => {
                                        const isReadOnly = (dashboard.permission || '').toLowerCase() === 'read';
                                        return (
                                          <div
                                            key={dashboard.id}
                                            className={`flex items-center justify-between text-sm rounded-md transition-colors ${selectedDashboardId === dashboard.id
                                              ? 'bg-[#383838] text-white pr-2'
                                              : 'text-white/90 hover:bg-[#383838] pr-2'
                                              }`}
                                          >
                                            <Link
                                              to={`/dashboard/${dashboard.id}`}
                                              onClick={() => {
                                                if (onMobileClose) onMobileClose();
                                              }}
                                              className="flex-1 flex items-center gap-2 text-left px-3 py-2 min-w-0"
                                            >
                                              <span className="truncate">
                                                {dashboard.name?.length > 20
                                                  ? `${dashboard.name.substring(0, 20)}...`
                                                  : dashboard.name || 'Unnamed'}
                                              </span>
                                            </Link>
                                            <div
                                              className="relative flex items-center"
                                              ref={dashboardMenuOpen === dashboard.id ? dashboardMenuRef : null}
                                            >
                                              <button
                                                type="button"
                                                onClick={(e) => {
                                                  e.stopPropagation();
                                                  e.preventDefault();
                                                  setDashboardMenuOpen(dashboardMenuOpen === dashboard.id ? null : dashboard.id);
                                                }}
                                                className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                                title="More options"
                                              >
                                                <MoreVertical className="w-4 h-4" />
                                              </button>
                                              {dashboardMenuOpen === dashboard.id && (
                                                <div className="absolute right-0 mt-1 w-36 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                                  <button
                                                    type="button"
                                                    onClick={(e) => {
                                                      e.stopPropagation();
                                                      e.preventDefault();
                                                      handleDownloadDashboard(dashboard);
                                                      setDashboardMenuOpen(null);
                                                    }}
                                                    className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                  >
                                                    <Download className="w-3 h-3" />
                                                    <span>Download PDF</span>
                                                  </button>
                                                  <button
                                                    type="button"
                                                    onClick={(e) => {
                                                      e.stopPropagation();
                                                      e.preventDefault();
                                                      handleShareDashboard(dashboard);
                                                      setDashboardMenuOpen(null);
                                                    }}
                                                    className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]"
                                                  >
                                                    <Share2 className="w-3 h-3" />
                                                    <span>Share</span>
                                                  </button>
                                                  <button
                                                    type="button"
                                                    onClick={(e) => {
                                                      handleDeleteSharedDashboardClick(e, dashboard);
                                                      setDashboardMenuOpen(null);
                                                    }}
                                                    className="w-full flex items-center gap-2 px-3 py-2 text-xs text-red-400 hover:bg-[#2A2B31] rounded-b-md"
                                                    title={isReadOnly ? "You don't have permission to delete" : 'Delete'}
                                                  >
                                                    <Trash2 className="w-3 h-3" />
                                                    <span>Delete</span>
                                                  </button>
                                                </div>
                                              )}
                                            </div>
                                          </div>
                                        );
                                      })
                                  ) : (
                                    <div className="px-3 py-2 text-sm text-gray-500">
                                      No shared dashboards
                                    </div>
                                  )}
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                      </div>
                    )}

                    {/* ── Independent sections: 1-to-1 permission mapping ── */}

                    {/* User Dashboards removed — accessible via Dashboard modal */}

                    {/* PLACEHOLDER_KEEP_STRUCTURE */}
                    {false && (
                      <div className="my-5">
                        <div className="flex items-center justify-between px-3 py-2">
                          <div className="flex items-center gap-2">
                            <BarChart3 className="w-4 h-4" />
                            <span className="font-medium">User Dashboards</span>
                          </div>
                          <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${customDashboardsExpanded ? 'rotate-180' : ''}`} />
                        </div>
                        {customDashboardsExpanded && (
                          <div className="space-y-1 max-h-[20vh] overflow-y-auto custom-scrollbar">
                            <div className="sticky top-0 bg-[#1f232d]/85 backdrop-blur-md z-10 px-3 pt-2 pb-2 space-y-2 border-b border-white/10">
                              <input
                                type="text"
                                value={dashboardSearchInput}
                                onChange={(e) => setDashboardSearchInput(e.target.value)}
                                placeholder="Search dashboards..."
                                className="w-full px-2 py-1 text-xs border border-gray-300 rounded-md focus:outline-none focus:ring-1 focus:ring-blue-500"
                              />
                              {canCreateDashboardFromSearch && (
                                <button
                                  onClick={() => handleCreateNewDashboard(dashboardSearchInput.trim())}
                                  disabled={isCreating}
                                  className="w-full flex items-center gap-2 px-2 py-1 text-xs text-blue-600 rounded-md transition-colors disabled:opacity-50 disabled:cursor-not-allowed border border-dashed border-blue-300"
                                >
                                  {isCreating ? (
                                    <><div className="animate-spin rounded-full h-3 w-3 border-b-2 border-blue-600"></div><span>Creating...</span></>
                                  ) : (
                                    <><Plus className="h-3 w-3" /><span>Create &quot;{dashboardSearchInput.trim()}&quot;</span></>
                                  )}
                                </button>
                              )}
                            </div>
                            {loadingDashboards ? (
                              <div className="px-3 py-2 text-sm text-gray-500">Loading dashboards...</div>
                            ) : filteredDashboards.length > 0 ? (
                              filteredDashboards.map((dashboard) => (
                                <div
                                  key={dashboard.id}
                                  className={`flex items-center justify-between text-sm rounded-md transition-colors ${selectedDashboardId === dashboard.id ? 'bg-[#383838] text-white pr-2' : 'text-white/90 hover:bg-[#383838] pr-2'
                                    }`}
                                >
                                  <Link
                                    to={`/dashboard/${dashboard.id}`}
                                    onClick={() => { if (onMobileClose) onMobileClose(); }}
                                    className="flex-1 text-left px-3 py-2 block truncate"
                                  >
                                    {dashboard.name?.length > 20 ? `${dashboard.name.substring(0, 20)}...` : dashboard.name || 'Untitled'}
                                  </Link>
                                  <div className="relative" ref={dashboardMenuOpen === dashboard.id ? dashboardMenuRef : null}>
                                    <button
                                      onClick={(e) => { e.stopPropagation(); setDashboardMenuOpen(dashboardMenuOpen === dashboard.id ? null : dashboard.id); }}
                                      className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90"
                                    >
                                      <MoreVertical className="w-4 h-4" />
                                    </button>
                                    {dashboardMenuOpen === dashboard.id && (
                                      <div className="absolute right-0 mt-1 w-40 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                        <button onClick={(e) => { e.stopPropagation(); handlePinDashboard(dashboard); setDashboardMenuOpen(null); }} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]">
                                          {dashboard.is_pinned ? <PinOff className="w-3 h-3" /> : <Pin className="w-3 h-3" />}
                                          <span>{dashboard.is_pinned ? 'Unpin' : 'Pin'}</span>
                                        </button>
                                        <button onClick={(e) => { e.stopPropagation(); handleDownloadDashboard(dashboard); }} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]">
                                          <Download className="w-3 h-3" /><span>Download PDF</span>
                                        </button>
                                        <button onClick={(e) => { e.stopPropagation(); handleShareDashboard(dashboard); }} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]">
                                          <Share2 className="w-3 h-3" /><span>Share PDF</span>
                                        </button>
                                        {!dashboard.is_default && (
                                          <>
                                            <button onClick={(e) => { e.stopPropagation(); handleEditDashboardName(dashboard); setDashboardMenuOpen(null); }} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]">
                                              <Edit className="w-3 h-3" /><span>Rename</span>
                                            </button>
                                            <button onClick={(e) => { e.stopPropagation(); handleDeleteClick(e, dashboard); setDashboardMenuOpen(null); }} disabled={isDeleting} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-red-400 hover:bg-[#2A2B31] rounded-b-md disabled:opacity-50">
                                              <Trash2 className="w-3 h-3" /><span>Delete</span>
                                            </button>
                                          </>
                                        )}
                                      </div>
                                    )}
                                  </div>
                                </div>
                              ))
                            ) : (
                              <div className="px-3 py-2 text-sm text-gray-500">No user generated dashboards yet</div>
                            )}
                          </div>
                        )}
                      </div>
                    )}

                    {/* Shared with Me (shared_with_me) */}
                    {!collapsed && hasSidebarAccess('shared_with_me') && (
                      <div className="order-2">
                        <button
                          onClick={() => setSharedDashboardsExpanded(!sharedDashboardsExpanded)}
                          className={`group relative overflow-hidden w-full max-w-[234px] h-[33px] mx-auto flex items-center justify-between py-[8px] px-[8px] text-sm rounded-[8px] border-l-2 transition-colors ${isSharedWithMeTabSelected
                            ? 'bg-[#7B5FFF1A] !text-[#E1DBFF] border-l-[#7B5FFF]'
                            : '!text-gray-300 hover:!text-[#E1DBFF] hover:bg-[#7B5FFF1A] border-l-transparent hover:border-l-[#7B5FFF]'
                            }`}
                        >
                          <div className="flex items-center">
                            <span className={`font-medium ${isSharedWithMeTabSelected
                              ? '!text-[#E1DBFF]'
                              : '!text-gray-300 group-hover:!text-[#E1DBFF]'
                              }`}>Shared with Me</span>
                          </div>
                          <span className="ml-2 inline-flex h-[20px] w-[20px] items-center justify-center rounded-[4px] opacity-0 pointer-events-none transition-all group-hover:opacity-100 group-hover:pointer-events-auto hover:bg-[#BCAFFF33]">
                            <MoreHorizontal className="!w-4 !h-4 !text-white/50" />
                          </span>
                        </button>
                        {sharedDashboardsExpanded && (
                          <div className="space-y-1">
                            <div className="px-3 pt-2">
                              <input
                                type="text"
                                value={sharedDashboardSearchInput}
                                onChange={(e) => setSharedDashboardSearchInput(e.target.value)}
                                placeholder="Search shared dashboards..."
                                className="w-full px-2 py-1 text-xs border border-gray-300 rounded-md focus:outline-none focus:ring-1 focus:ring-blue-500"
                              />
                            </div>
                            {loadingSharedDashboards ? (
                              <div className="px-3 py-2 text-sm text-gray-500">Loading shared dashboards...</div>
                            ) : sharedDashboards.filter((d) => {
                              const term = sharedDashboardSearchInput.trim().toLowerCase();
                              return !term || (d.name || '').toLowerCase().includes(term);
                            }).length > 0 ? (
                              sharedDashboards
                                .filter((d) => { const term = sharedDashboardSearchInput.trim().toLowerCase(); return !term || (d.name || '').toLowerCase().includes(term); })
                                .map((dashboard) => {
                                  const isReadOnly = (dashboard.permission || '').toLowerCase() === 'read';
                                  return (
                                    <div
                                      key={dashboard.id}
                                      className={`flex items-center justify-between text-sm rounded-md transition-colors ${selectedDashboardId === dashboard.id ? 'bg-[#383838] text-white pr-2' : 'text-white/90 hover:bg-[#383838] pr-2'
                                        }`}
                                    >
                                      <Link
                                        to={`/dashboard/${dashboard.id}`}
                                        onClick={() => { if (onMobileClose) onMobileClose(); }}
                                        className="flex-1 flex items-center gap-2 text-left px-3 py-2 min-w-0"
                                      >
                                        <span className="truncate">{dashboard.name?.length > 20 ? `${dashboard.name.substring(0, 20)}...` : dashboard.name || 'Unnamed'}</span>
                                      </Link>
                                      <div className="relative flex items-center" ref={dashboardMenuOpen === dashboard.id ? dashboardMenuRef : null}>
                                        <button type="button" onClick={(e) => { e.stopPropagation(); e.preventDefault(); setDashboardMenuOpen(dashboardMenuOpen === dashboard.id ? null : dashboard.id); }} className="p-1 text-white/70 hover:bg-[#7B5FFF]/20 rounded transform-gpu transition-all duration-200 ease-out hover:scale-125 active:scale-90">
                                          <MoreVertical className="w-4 h-4" />
                                        </button>
                                        {dashboardMenuOpen === dashboard.id && (
                                          <div className="absolute right-0 mt-1 w-40 bg-[#1f2024] rounded-md shadow-lg border border-[#383838] z-50">
                                            <button onClick={(e) => { e.stopPropagation(); handlePinDashboard(dashboard); setDashboardMenuOpen(null); }} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]">
                                              {dashboard.is_pinned ? <PinOff className="w-3 h-3" /> : <Pin className="w-3 h-3" />}
                                              <span>{dashboard.is_pinned ? 'Unpin' : 'Pin'}</span>
                                            </button>
                                            <button onClick={(e) => { e.stopPropagation(); handleDownloadDashboard(dashboard); }} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]">
                                              <Download className="w-3 h-3" /><span>Download PDF</span>
                                            </button>
                                            <button onClick={(e) => { e.stopPropagation(); handleShareDashboard(dashboard); }} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-gray-300 hover:bg-[#2A2B31]">
                                              <Share2 className="w-3 h-3" /><span>Share PDF</span>
                                            </button>
                                            {!isReadOnly && (
                                              <button onClick={(e) => { e.stopPropagation(); handleDeleteClick(e, dashboard); setDashboardMenuOpen(null); }} disabled={isDeleting} className="w-full flex items-center gap-2 px-3 py-2 text-xs text-red-400 hover:bg-[#2A2B31] rounded-b-md disabled:opacity-50">
                                                <Trash2 className="w-3 h-3" /><span>Remove</span>
                                              </button>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    </div>
                                  );
                                })
                            ) : (
                              <div className="px-3 py-2 text-sm text-gray-500">No shared dashboards</div>
                            )}
                          </div>
                        )}
                      </div>
                    )}

                    {/* Reports Section – built-in report groups only (requires 'reports') */}
                    {!collapsed && hasSidebarAccess('reports') && (
                      <div className="order-3">
                        {/* <div className="px-3 py-2 text-xs font-semibold text-gray-500 uppercase tracking-wide">
                  Reports
                </div> */}
                        <button
                          ref={reportBtnRef}
                          className={`group relative overflow-hidden flex w-full max-w-[234px] h-[33px] mx-auto items-center justify-between py-[8px] px-[8px] text-sm rounded-[8px] border-l-2 transition-colors cursor-pointer ${isReportsTabSelected || hoveredPanel === 'report'
                            ? 'bg-[#7B5FFF1A] !text-[#E1DBFF] border-l-[#7B5FFF]'
                            : '!text-gray-300 hover:!text-[#E1DBFF] hover:bg-[#7B5FFF1A] border-l-transparent hover:border-l-[#7B5FFF]'
                            }`}
                        >
                          <div className="flex items-center">
                            <span className={`font-medium ${isReportsTabSelected || hoveredPanel === 'report'
                              ? '!text-[#E1DBFF]'
                              : '!text-gray-300 group-hover:!text-[#E1DBFF]'
                              }`}>Reports</span>
                          </div>
                          <span
                            className={`ml-2 inline-flex h-[20px] w-[20px] items-center justify-center rounded-[4px] transition-all ${hoveredPanel === 'report'
                              ? 'opacity-100 pointer-events-auto bg-[#BCAFFF33]'
                              : 'opacity-0 pointer-events-none group-hover:opacity-100 group-hover:pointer-events-auto'
                              }`}
                            onMouseEnter={() => openHoverPanel('report', reportBtnRef)}
                            onMouseLeave={handleHoverTriggerLeave}
                          >
                            <MoreHorizontal className="!w-4 !h-4 !text-white/50" />
                          </span>
                        </button>

                        {/* Sales Reports and other default report groups (require 'reports' permission) */}
                        {mainReportsExpanded && hasSidebarAccess('reports') && (
                          <>
                            <div className="space-y-1">
                              <button
                                onClick={() => setSalesReportsExpanded(!salesReportsExpanded)}
                                className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-400 hover:bg-white/10 rounded-md transform-gpu transition-all duration-200 ease-out hover:scale-[1.01]"
                              >
                                <div className="flex items-center">
                                  <span>Sales Reports</span>
                                </div>
                                <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${salesReportsExpanded ? 'rotate-180' : ''}`} />
                              </button>

                              {salesReportsExpanded && (
                                <div className="ml-6 space-y-1">
                                  {groupedReports.sales.length > 0 ? (
                                    groupedReports.sales.map((report) => renderReportListItem(report, { dense: true }))
                                  ) : (
                                    <div className="px-3 py-2 text-sm text-gray-500">No sales reports</div>
                                  )}
                                </div>
                              )}
                            </div>

                            {/* Customer Reports */}
                            <div className="space-y-1">
                              <button
                                onClick={() => setCustomerReportsExpanded(!customerReportsExpanded)}
                                className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-400 hover:bg-white/10 rounded-md transition-colors"
                              >
                                <div className="flex items-center">
                                  <span>Customer Reports</span>
                                </div>
                                <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${customerReportsExpanded ? 'rotate-180' : ''}`} />
                              </button>
                              {customerReportsExpanded && (
                                <div className="ml-6 space-y-1">
                                  {groupedReports.customer.length > 0 ? (
                                    groupedReports.customer.map((report) => renderReportListItem(report, { dense: true }))
                                  ) : (
                                    <div className="px-3 py-2 text-sm text-gray-500">No customer reports</div>
                                  )}
                                </div>
                              )}
                            </div>

                            {/* Financial Reports */}
                            <div className="space-y-1">
                              <button
                                onClick={() => setFinancialReportsExpanded(!financialReportsExpanded)}
                                className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-400 hover:bg-white/10 rounded-md transition-colors"
                              >
                                <div className="flex items-center">
                                  <span>Financial Reports</span>
                                </div>
                                <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${financialReportsExpanded ? 'rotate-180' : ''}`} />
                              </button>
                              {financialReportsExpanded && (
                                <div className="ml-6 space-y-1">
                                  {groupedReports.financial.length > 0 ? (
                                    groupedReports.financial.map((report) => renderReportListItem(report, { dense: true }))
                                  ) : (
                                    <div className="px-3 py-2 text-sm text-gray-500">No financial reports</div>
                                  )}
                                </div>
                              )}
                            </div>

                            {/* Operational Reports */}
                            <div className="space-y-1">
                              <button
                                onClick={() => setOperationalReportsExpanded(!operationalReportsExpanded)}
                                className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-400 hover:bg-white/10 rounded-md transition-colors"
                              >
                                <div className="flex items-center">
                                  <span>Operational Reports</span>
                                </div>
                                <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${operationalReportsExpanded ? 'rotate-180' : ''}`} />
                              </button>
                              {operationalReportsExpanded && (
                                <div className="ml-6 space-y-1">
                                  {groupedReports.operational.length > 0 ? (
                                    groupedReports.operational.map((report) => renderReportListItem(report, { dense: true }))
                                  ) : (
                                    <div className="px-3 py-2 text-sm text-gray-500">No operational reports</div>
                                  )}
                                </div>
                              )}
                            </div>

                            {/* Inventory Reports */}
                            <div className="space-y-1">
                              <button
                                onClick={() => setInventoryReportsExpanded(!inventoryReportsExpanded)}
                                className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-400 hover:bg-white/10 rounded-md transition-colors"
                              >
                                <div className="flex items-center">
                                  <span>Inventory Reports</span>
                                </div>
                                <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${inventoryReportsExpanded ? 'rotate-180' : ''}`} />
                              </button>
                              {inventoryReportsExpanded && (
                                <div className="ml-6 space-y-1">
                                  {groupedReports.inventory.length > 0 ? (
                                    groupedReports.inventory.map((report) => renderReportListItem(report, { dense: true }))
                                  ) : (
                                    <div className="px-3 py-2 text-sm text-gray-500">No inventory reports</div>
                                  )}
                                </div>
                              )}
                            </div>
                          </>
                        )}
                        {/* MOVED: user_reports is rendered outside this block */}
                        {false && (
                          <div className="mt-2 space-y-1">
                            <button
                              onClick={() => setCustomReportsExpanded(!customReportsExpanded)}
                              className="w-full flex items-center justify-between px-3 py-2 text-sm text-gray-300 hover:bg-white/10 rounded-md transition-colors"
                            >
                              <div className="flex items-center gap-2">

                                <FileUser className="w-4 h-4" />
                                <span className='font-medium'>User Reports</span>
                              </div>
                              <ChevronDown className={`ml-2 !inline-block !w-4 !h-4 !text-white transition-transform ${customReportsExpanded ? 'rotate-180' : ''}`} />
                            </button>

                            {customReportsExpanded && (
                              <div className="space-y-1 max-h-[20vh] overflow-y-auto custom-scrollbar">
                                <div className="sticky top-0 bg-[#1f232d]/85 backdrop-blur-md z-10 px-3 pt-2 pb-2 border-b border-white/10">
                                  <input
                                    type="text"
                                    value={reportSearchInput}
                                    onChange={(e) => setReportSearchInput(e.target.value)}
                                    placeholder="Search reports..."
                                    className="w-full px-2 py-1 text-xs border border-gray-300 rounded-md focus:outline-none focus:ring-1 focus:ring-blue-500"
                                  />
                                </div>
                                {loadingReports ? (
                                  <div className="px-3 py-2 text-sm text-gray-500">
                                    Loading reports...
                                  </div>
                                ) : filteredCustomReports.length > 0 ? (
                                  filteredCustomReports.map((report) =>
                                    renderReportListItem(report, { allowRename: true, allowDelete: true })
                                  )
                                ) : (
                                  <div className="px-3 py-2 text-sm text-gray-500">
                                    {reportSearchInput.trim()
                                      ? 'No reports match your search. New reports are created from charts using "Create New Report".'
                                      : 'No user generated reports yet'}
                                  </div>
                                )}
                              </div>
                            )}
                          </div>
                        )}

                      </div>
                    )}

                  </div>
                  {/* User Reports removed — accessible via Reports modal */}

                </div>
              </>
            )}

          </div>

          {/* <ProjectsSection /> */}
        </nav>

        {!collapsed && (
          <div className="pr-[10px]" ref={workspaceSettingsPopupRef}>
            <div className="w-full h-[1px] bg-[#383838] my-[16px] max-w-[218px] mx-auto"></div>

            {/* Admin Console (admin/superadmin only) */}
            {(isAdmin || isSuperadmin) && (
              <button
                onClick={() => handleNavClick('adminoverview')}
                className="w-full flex items-center gap-[12px] px-[20px] mb-[12px] text-left !text-[#B9BABB] hover:!text-[#FFFFFF] transform-gpu transition-all duration-200"
                style={{ fontFamily: 'Inter Tight', fontWeight: 500, fontSize: '15px', lineHeight: '17px' }}
              >
                <UserCog className="w-[18px] h-[18px] flex-shrink-0 opacity-80" />
                Admin Console
              </button>
            )}

            {/* Settings */}
            {!isSuperadmin && (
              <button
                onClick={() => handleNavClick('settings')}
                className="w-full flex items-center gap-[12px] px-[20px] mb-[16px] text-left !text-[#B9BABB] hover:!text-[#FFFFFF] transform-gpu transition-all duration-200"
                style={{ fontFamily: 'Inter Tight', fontWeight: 500, fontSize: '15px', lineHeight: '17px' }}
              >
                <img src={workspaceSettingsIcon} alt="" className="w-[18px] h-[18px] flex-shrink-0 opacity-80" />
                Settings
              </button>
            )}

            {/* User profile card */}
            <div className="relative mx-[5px] mb-[16px]">
              <button
                onClick={() => setShowWorkspaceSettingsPopup((prev) => !prev)}
                className="w-full flex items-center gap-[10px] px-[12px] py-[10px] rounded-[10px] border border-[#383838] hover:bg-white/5 transform-gpu transition-all duration-200 text-left"
              >
                <div className="w-8 h-8 rounded-full bg-purple-600 flex items-center justify-center flex-shrink-0 overflow-hidden">
                  <img
                    src={getUserAvatar()}
                    alt="User Avatar"
                    className="w-full h-full object-cover"
                    onError={(e) => {
                      e.target.style.display = 'none';
                      e.target.nextSibling.style.display = 'flex';
                    }}
                  />
                  <div className="w-full h-full bg-purple-600 rounded-full flex items-center justify-center" style={{ display: 'none' }}>
                    <span className="text-white font-semibold text-sm">{getUserInitial()}</span>
                  </div>
                </div>
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-white truncate">{getUserDisplayName()}</p>
                  <p className="text-xs text-white/60 truncate">{getUserEmail()}</p>
                </div>
                <ChevronDown className={`w-4 h-4 text-white/60 transition-transform ${showWorkspaceSettingsPopup ? 'rotate-180' : ''}`} />
              </button>

              {/* Popup — Logout only, anchored to the profile card */}
              {showWorkspaceSettingsPopup && (
                <div className="absolute z-20 left-0 bottom-full mb-2 w-full rounded-xl shadow-2xl border border-white/15 bg-[#1f232d]/95 backdrop-blur-md overflow-hidden">
                  <button
                    className="w-[calc(100%-1rem)] mx-2 my-1 flex items-center px-3 py-2 rounded-md hover:bg-[#383838] transform-gpu transition-all duration-200 ease-out text-left"
                    onClick={() => {
                      setShowWorkspaceSettingsPopup(false);
                      onLogout && onLogout();
                    }}
                  >
                    <div className="flex items-center gap-3">
                      <LogOut className="w-5 h-5 text-white/80" />
                      <span className="text-white text-sm">Logout</span>
                    </div>
                  </button>
                </div>
              )}
            </div>
          </div>
        )}
      </div>



      {/* Delete Dashboard Confirmation Modal */}
      {deleteConfirmOpen && (
        <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
          <div className="bg-white rounded-lg p-6 max-w-md w-full mx-4">
            <div className="flex items-center space-x-3 mb-4">
              <div className="flex-shrink-0">
                <div className="w-10 h-10 bg-red-100 rounded-full flex items-center justify-center">
                  <Trash2 className="h-5 w-5 text-red-600" />
                </div>
              </div>
              <div>
                <h3 className="text-lg font-medium text-gray-900">Delete Dashboard</h3>
                <p className="text-sm text-gray-500">
                  Are you sure you want to delete <span className="font-bold text-gray-900">{dashboardToDelete?.name}</span>? This action cannot be undone.
                </p>
              </div>
            </div>

            <div className="flex justify-end space-x-3">
              <button
                onClick={handleDeleteCancel}
                disabled={isDeleting}
                className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
              >
                Cancel
              </button>
              <button
                onClick={handleDeleteConfirm}
                disabled={isDeleting}
                className="px-4 py-2 text-sm font-medium text-white bg-red-600 border border-transparent rounded-md hover:bg-red-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-red-500 disabled:opacity-50 disabled:cursor-not-allowed flex items-center space-x-2"
              >
                {isDeleting ? (
                  <>
                    <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-white"></div>
                    <span>Deleting...</span>
                  </>
                ) : (
                  <>
                    <Trash2 className="h-4 w-4" />
                    <span>Delete</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Chat Search Modal */}
      {chatSearchModalOpen && ReactDOM.createPortal(
        <div
          className="fixed inset-0 bg-black/50 backdrop-blur-sm flex items-center justify-center z-[60] p-4"
          onClick={() => setChatSearchModalOpen(false)}
        >
          <div
            className="bg-[#1f2024] rounded-lg w-full max-w-3xl h-[min(82vh,760px)] flex flex-col shadow-xl border border-[#383838]"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between px-4 py-3 border-b border-[#383838]">
              <div className="flex items-center gap-2">
                <h3 className="text-sm font-semibold text-white">Search Chats</h3>
                <button
                  onClick={() => {
                    setChatSearchModalOpen(false);
                    handleCreateNewChatSession();
                  }}
                  className="inline-flex items-center gap-1 px-2 py-1 text-xs text-gray-300 hover:bg-[#2d2f34] rounded-md border border-[#383838]"
                >
                  <Plus className="w-3.5 h-3.5" />
                  <span>New Chat</span>
                </button>
              </div>
              <button
                onClick={() => setChatSearchModalOpen(false)}
                className="p-1 rounded hover:bg-[#2d2f34] text-gray-400"
                title="Close"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="p-4 border-b border-[#383838]">
              <input
                type="text"
                value={chatSearchInput}
                onChange={(e) => setChatSearchInput(e.target.value)}
                placeholder="Search chats..."
                className="w-full px-3 py-2 text-sm border border-[#383838] rounded-md bg-[#15161A] text-white placeholder:text-gray-500 focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
                autoFocus
              />
            </div>

            <div className="p-4 overflow-y-auto flex-1 space-y-2">
              {!debouncedChatSearchInput && (
                <div className="text-sm text-gray-500">Type to search by session name or message content.</div>
              )}

              {debouncedChatSearchInput && isFetchingChatSearch && (
                <div className="text-sm text-gray-400">Searching...</div>
              )}

              {debouncedChatSearchInput && !isFetchingChatSearch && chatSearchError && (
                <div className="text-sm text-red-400">Search failed. Please try again.</div>
              )}

              {debouncedChatSearchInput && !isFetchingChatSearch && !chatSearchError && chatSearchResults.length === 0 && chatSearchDashboards.length === 0 && chatSearchReports.length === 0 && (
                <div className="text-sm text-gray-500">No matches found.</div>
              )}

              {debouncedChatSearchInput && !isFetchingChatSearch && !chatSearchError && chatSearchResults.length > 0 && (
                <div className="rounded-md border border-[#383838] overflow-hidden">
                  <button
                    onClick={() => setSearchAccordion((s) => ({ ...s, chats: !s.chats }))}
                    className="w-full flex items-center justify-between px-3 py-2 bg-[#25262A] hover:bg-[#2d2f34] transition-colors"
                  >
                    <span className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Chats</span>
                    <div className="flex items-center gap-1.5">
                      <span className="text-xs text-gray-500">{chatSearchResults.length}</span>
                      {searchAccordion.chats ? <ChevronUp className="w-3.5 h-3.5 text-gray-400" /> : <ChevronDown className="w-3.5 h-3.5 text-gray-400" />}
                    </div>
                  </button>
                  {searchAccordion.chats && (
                    <div className="p-2 space-y-2">
                      {chatSearchResults.map((session) => {
                        const sessionId = session?.session_id ?? session?.id;
                        const highlightedName = session?.highlighted_session_name;
                        const plainName = session?.session_name || (sessionId ? `Session #${sessionId}` : 'Session');
                        const matchedMessages =
                          session?.matched_messages ||
                          session?.messages ||
                          session?.matches ||
                          [];
                        const messageList = Array.isArray(matchedMessages) ? matchedMessages : [];

                        return (
                          <div key={`chat-modal-search-${sessionId || plainName}`} className="rounded border border-[#383838] bg-[#15161A] overflow-hidden">
                            <button
                              onClick={() => {
                                if (!sessionId) return;
                                setChatSearchModalOpen(false);
                                handleSelectChatSession(sessionId);
                              }}
                              className="w-full px-3 py-2 text-left text-sm font-medium text-gray-200 hover:bg-[#25262A] border-b border-[#383838]"
                              title={plainName}
                            >
                              {renderHighlightedHtml(highlightedName, plainName)}
                            </button>

                            {messageList.length > 0 && (
                              <div className="p-2 space-y-1.5">
                                {messageList.map((m) => {
                                  const messageId = m?.message_id ?? m?.id;
                                  const highlightedExcerpt = m?.highlighted_excerpt ?? m?.highlighted_content;
                                  const fallbackExcerpt = (m?.excerpt || m?.content || '').toString();
                                  return (
                                    <button
                                      key={`chat-modal-search-msg-${sessionId}-${messageId || fallbackExcerpt}`}
                                      onClick={() => handleJumpToSearchResult(sessionId, messageId, m?.message_page ?? null)}
                                      className="w-full text-left text-xs text-gray-400 hover:text-gray-200 hover:bg-[#25262A] rounded px-2 py-1 border border-transparent hover:border-[#383838] transition-colors"
                                      title="Jump to match"
                                    >
                                      {renderHighlightedHtml(highlightedExcerpt, fallbackExcerpt)}
                                    </button>
                                  );
                                })}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}

              {debouncedChatSearchInput && !isFetchingChatSearch && !chatSearchError && chatSearchDashboards.length > 0 && (
                <div className="rounded-md border border-[#383838] overflow-hidden">
                  <button
                    onClick={() => setSearchAccordion((s) => ({ ...s, dashboards: !s.dashboards }))}
                    className="w-full flex items-center justify-between px-3 py-2 bg-[#25262A] hover:bg-[#2d2f34] transition-colors"
                  >
                    <span className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Dashboards</span>
                    <div className="flex items-center gap-1.5">
                      <span className="text-xs text-gray-500">{chatSearchDashboards.length}</span>
                      {searchAccordion.dashboards ? <ChevronUp className="w-3.5 h-3.5 text-gray-400" /> : <ChevronDown className="w-3.5 h-3.5 text-gray-400" />}
                    </div>
                  </button>
                  {searchAccordion.dashboards && (
                    <div className="p-2 space-y-2">
                      {chatSearchDashboards.map((dashboard) => {
                        const dashboardId = dashboard?.dashboard_id;
                        const plainName = dashboard?.dashboard_name || `Dashboard #${dashboardId}`;
                        const highlightedName = dashboard?.highlighted_dashboard_name;
                        const matchedWidgets = Array.isArray(dashboard?.matched_widgets) ? dashboard.matched_widgets : [];

                        return (
                          <div key={`search-dashboard-${dashboardId}`} className="rounded border border-[#383838] bg-[#15161A] overflow-hidden">
                            <button
                              onClick={() => {
                                if (!dashboardId) return;
                                setChatSearchModalOpen(false);
                                navigate(`/dashboard/${dashboardId}`);
                              }}
                              className="w-full px-3 py-2 text-left text-sm font-medium text-gray-200 hover:bg-[#25262A] border-b border-[#383838]"
                              title={plainName}
                            >
                              {renderHighlightedHtml(highlightedName, plainName)}
                            </button>

                            {matchedWidgets.length > 0 && (
                              <div className="p-2 space-y-1.5">
                                {matchedWidgets.map((w) => {
                                  const widgetId = w?.widget_id;
                                  const plainWidget = w?.widget_title || '';
                                  const highlightedWidget = w?.highlighted_widget_title;
                                  return (
                                    <div
                                      key={`search-dashboard-widget-${dashboardId}-${widgetId}`}
                                      className="text-xs text-gray-400 px-2 py-1"
                                    >
                                      {renderHighlightedHtml(highlightedWidget, plainWidget)}
                                    </div>
                                  );
                                })}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}

              {debouncedChatSearchInput && !isFetchingChatSearch && !chatSearchError && chatSearchReports.length > 0 && (
                <div className="rounded-md border border-[#383838] overflow-hidden">
                  <button
                    onClick={() => setSearchAccordion((s) => ({ ...s, reports: !s.reports }))}
                    className="w-full flex items-center justify-between px-3 py-2 bg-[#25262A] hover:bg-[#2d2f34] transition-colors"
                  >
                    <span className="text-xs font-semibold text-gray-400 uppercase tracking-wider">Reports</span>
                    <div className="flex items-center gap-1.5">
                      <span className="text-xs text-gray-500">{chatSearchReports.length}</span>
                      {searchAccordion.reports ? <ChevronUp className="w-3.5 h-3.5 text-gray-400" /> : <ChevronDown className="w-3.5 h-3.5 text-gray-400" />}
                    </div>
                  </button>
                  {searchAccordion.reports && (
                    <div className="p-2 space-y-2">
                      {chatSearchReports.map((report) => {
                        const reportId = report?.report_id;
                        const plainName = report?.report_name || `Report #${reportId}`;
                        const highlightedName = report?.highlighted_report_name;
                        const matchedWidgets = Array.isArray(report?.matched_widgets) ? report.matched_widgets : [];

                        return (
                          <div key={`search-report-${reportId}`} className="rounded border border-[#383838] bg-[#15161A] overflow-hidden">
                            <button
                              onClick={() => {
                                if (!reportId) return;
                                setChatSearchModalOpen(false);
                                navigate(`/reports/${reportId}`);
                              }}
                              className="w-full px-3 py-2 text-left text-sm font-medium text-gray-200 hover:bg-[#25262A] border-b border-[#383838]"
                              title={plainName}
                            >
                              {renderHighlightedHtml(highlightedName, plainName)}
                            </button>

                            {matchedWidgets.length > 0 && (
                              <div className="p-2 space-y-1.5">
                                {matchedWidgets.map((w) => {
                                  const widgetId = w?.widget_id;
                                  const plainWidget = w?.widget_title || '';
                                  const highlightedWidget = w?.highlighted_widget_title;
                                  return (
                                    <div
                                      key={`search-report-widget-${reportId}-${widgetId}`}
                                      className="text-xs text-gray-400 px-2 py-1"
                                    >
                                      {renderHighlightedHtml(highlightedWidget, plainWidget)}
                                    </div>
                                  );
                                })}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        </div>
        , document.body)}

      {/* Delete Report Confirmation Modal */}
      {showDeleteReportModal && (
        <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
          <div className="bg-white rounded-lg p-6 max-w-md w-full mx-4">
            <div className="flex items-center space-x-3 mb-4">
              <div className="flex-shrink-0">
                <div className="w-10 h-10 bg-red-100 rounded-full flex items-center justify-center">
                  <Trash2 className="h-5 w-5 text-red-600" />
                </div>
              </div>
              <div>
                <h3 className="text-lg font-medium text-gray-900">Delete Report</h3>
                <p className="text-sm text-gray-500">
                  Are you sure you want to delete <span className="font-bold text-gray-900">{reportToDelete?.name}</span>? This action cannot be undone.
                </p>
              </div>
            </div>

            <div className="flex justify-end space-x-3">
              <button
                onClick={() => {
                  setShowDeleteReportModal(false);
                  setReportToDelete(null);
                }}
                disabled={isDeletingReport}
                className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 disabled:opacity-50 disabled:cursor-not-allowed"
              >
                Cancel
              </button>
              <button
                onClick={confirmDeleteReport}
                disabled={isDeletingReport}
                className="px-4 py-2 text-sm font-medium text-white bg-red-600 border border-transparent rounded-md hover:bg-red-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-red-500 disabled:opacity-50 disabled:cursor-not-allowed flex items-center space-x-2"
              >
                {isDeletingReport ? (
                  <>
                    <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-white"></div>
                    <span>Deleting...</span>
                  </>
                ) : (
                  <>
                    <Trash2 className="h-4 w-4" />
                    <span>Delete</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Share Dashboard Modal */}
      <ShareDashboardModal
        isOpen={shareModalOpen}
        onClose={() => {
          setShareModalOpen(false);
          setDashboardToShare(null);
        }}
        dashboard={dashboardToShare}
        user={user}
      />

      {/* Share Report Modal */}
      <ShareReportModal
        isOpen={shareReportModalOpen}
        onClose={() => {
          setShareReportModalOpen(false);
          setReportToShare(null);
        }}
        report={reportToShare}
        user={user}
      />

      {/* Sidebar Hover Panel (Dashboard / Report flyout) */}
      {hoveredPanel && panelAnchorRect && (
        <SidebarHoverPanel
          type={hoveredPanel}
          isVisible={isHoverPanelVisible}
          pinnedItems={
            hoveredPanel === 'dashboard'
              ? pinnedDashboards.slice(0, 3)
              : pinnedReports.slice(0, 3)
          }
          recentItems={
            hoveredPanel === 'dashboard'
              ? dashboards.slice(0, 3)
              : [...reports].sort((a, b) => new Date(b.updated_at || b.created_at || 0) - new Date(a.updated_at || a.created_at || 0)).slice(0, 3)
          }
          anchorRect={panelAnchorRect}
          onClose={() => scheduleCloseHoverPanel(80)}
          onPanelEnter={cancelCloseHoverPanel}
          onCreateNew={hoveredPanel === 'dashboard' ? handleCreateNewDashboard : undefined}
          onItemClick={(item) => {
            setHoveredPanel(null);
            setPanelAnchorRect(null);
            if (hoveredPanel === 'dashboard') {
              navigate(`/dashboard/${item.id}`);
            } else {
              navigate(`/reports/${item.id}`);
            }
            if (onMobileClose) onMobileClose();
          }}
          onMenuAction={(action, item, panelType) => {
            if (panelType === 'dashboard') {
              if (action === 'pin') handlePinDashboard(item);
              if (action === 'share') handleShareDashboard(item);
              if (action === 'download') handleDownloadDashboard(item);
              if (action === 'rename') handleEditDashboardName(item);
              if (action === 'delete') handleDeleteClick({ stopPropagation: () => { } }, item);
            } else {
              if (action === 'pin') handlePinReport(item);
              if (action === 'share') handleShareReport(item);
              if (action === 'download') handleDownloadReport(item);
              if (action === 'rename') handleEditReportName(item);
              if (action === 'delete') { setReportToDelete(item); setShowDeleteReportModal(true); }
            }
          }}
        />
      )}
    </>
  );
};

export default Sidebar;