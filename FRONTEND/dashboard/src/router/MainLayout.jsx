import React, { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { Outlet, useNavigate, useLocation, useParams } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import { useAIThinking } from '../contexts/AIThinkingContext';
import { useAlert } from '../contexts/AlertContext';
import { connectionsApi, useGetConnectionsQuery, useCloseConnectionMutation, useCancelDashboardAIAssistMutation } from '../store/api/connectionsApi';
import { store } from '../store';
import Sidebar from '../components/Sidebar';
import { ToastNotificationManager } from '../components/ToastNotification';
import { Square } from 'lucide-react';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const MainLayout = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const params = useParams();
  const { user, logout } = useAuth();
  const { isAIThinking, setAIThinking } = useAIThinking();
  useAlert(); // Initialize WebSocket connection for alerts
  const [cancelDashboardAIAssist] = useCancelDashboardAIAssistMutation();
  
  // Function to stop AI processing
  const handleStopAI = () => {
    // Get dashboard ID from URL params
    const dashboardId = params.dashboardId;
    if (dashboardId) {
      cancelDashboardAIAssist({ dashboardId: parseInt(dashboardId) });
    }
    setAIThinking(false);
  };

  // State management
  const [activeConnectionId, setActiveConnectionId] = useState(() => {
    const saved = localStorage.getItem('activeConnectionId');
    return saved ? parseInt(saved) : null;
  });
  const [activeGroupId, setActiveGroupId] = useState(() => {
    const saved = localStorage.getItem('activeGroupId');
    return saved ? parseInt(saved) : null;
  });
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => {
    const saved = localStorage.getItem('sidebarCollapsed');
    return saved ? JSON.parse(saved) : false;
  });
  const [desktopSidebarHidden, setDesktopSidebarHidden] = useState(false);
  const [desktopSidebarHoverOpen, setDesktopSidebarHoverOpen] = useState(false);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const outletScrollRef = useRef(null);

  // RTK Query hooks
  const [closeConnection] = useCloseConnectionMutation();

  // Fetch connections via RTK Query instead of raw fetch.
  // The cache is kept fresh by refetchOnFocus / refetchOnReconnect (configured at the API level).
  // Includes synthetic type:"group" rows for active connection groups.
  const { data: connectionRows = EMPTY_ARRAY } = useGetConnectionsQuery(undefined, {
    pollingInterval: 30000,
  });
  const connections = useMemo(
    () => (connectionRows || []).filter((c) => String(c?.type || '').toLowerCase() !== 'group'),
    [connectionRows]
  );
  const activeGroups = useMemo(
    () => (connectionRows || []).filter((c) => String(c?.type || '').toLowerCase() === 'group'),
    [connectionRows]
  );

  // Get current route info
  const currentPath = location.pathname;
  const activeTab = currentPath.split('/')[1] || 'home';
  const selectedDashboardId = params.dashboardId ? parseInt(params.dashboardId) : null;
  const selectedReportId = params.reportId ? parseInt(params.reportId) : null;
  const currentSessionId = params.sessionId ? parseInt(params.sessionId) : null;

  // Save active connection ID to localStorage
  useEffect(() => {
    if (activeConnectionId) {
      localStorage.setItem('activeConnectionId', activeConnectionId.toString());
    } else {
      localStorage.removeItem('activeConnectionId');
    }
  }, [activeConnectionId]);

  useEffect(() => {
    if (activeGroupId) {
      localStorage.setItem('activeGroupId', activeGroupId.toString());
    } else {
      localStorage.removeItem('activeGroupId');
    }
  }, [activeGroupId]);

  const handleSelectGroup = useCallback((groupId) => {
    setActiveGroupId(groupId);
    setActiveConnectionId(null);
  }, []);

  const handleSelectConnection = useCallback((connectionId) => {
    setActiveConnectionId(connectionId);
    setActiveGroupId(null);
  }, []);

  // Save sidebar collapsed state to localStorage
  useEffect(() => {
    localStorage.setItem('sidebarCollapsed', JSON.stringify(sidebarCollapsed));
  }, [sidebarCollapsed]);

  // Close mobile sidebar when screen size changes to desktop
  useEffect(() => {
    const handleResize = () => {
      if (window.innerWidth > 768) {
        setMobileSidebarOpen(false);
      }
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  // Auto-select first connection or validate active connection using RTK Query data.
  // Skip when a connection group is the active chat source (XOR with connection).
  useEffect(() => {
    if (connections.length === 0) {
      if (activeConnectionId) setActiveConnectionId(null);
      return;
    }
    if (activeGroupId) return;

    if (!activeConnectionId) {
      setActiveConnectionId(connections[0].id);
    } else {
      const exists = connections.some((conn) => String(conn.id) === String(activeConnectionId));
      if (!exists) {
        setActiveConnectionId(connections[0].id);
      }
    }
  }, [connections, activeConnectionId, activeGroupId]);

  // Drop stale group id (e.g. localStorage leftover) when not in the unified list.
  useEffect(() => {
    if (!activeGroupId) return;
    const exists = activeGroups.some((g) => String(g.id) === String(activeGroupId));
    if (!exists) {
      setActiveGroupId(null);
    }
  }, [activeGroups, activeGroupId]);

  // If both somehow set (legacy localStorage), prefer group and clear connection.
  useEffect(() => {
    if (activeGroupId && activeConnectionId) {
      setActiveConnectionId(null);
    }
  }, [activeGroupId, activeConnectionId]);

  // Navigation handlers – memoised to avoid unnecessary Sidebar re-renders
  const handleTabChange = useCallback((newTab) => {
    setMobileSidebarOpen(false);
    
    // Navigate to the appropriate route
    switch (newTab) {
      case 'dashboard':
        navigate('/dashboard');
        break;
      case 'chat':
        navigate('/chat');
        break;
      case 'report':
        navigate('/reports');
        break;
      case 'forecast':
        navigate('/forecast');
        break;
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
        navigate('/chat');
    }
  }, [navigate]);

  const handleDashboardSelect = useCallback((dashboardId) => {
    navigate(`/dashboard/${dashboardId}`);
    setMobileSidebarOpen(false);
  }, [navigate]);

  const handleReportSelect = useCallback((reportId) => {
    navigate(`/reports/${reportId}`);
    setMobileSidebarOpen(false);
  }, [navigate]);

  const handleSessionSelect = useCallback((sessionId) => {
    navigate(`/chat/${sessionId}`);
  }, [navigate]);

  const handleCreateNewSession = useCallback(() => {
    navigate('/chat');
  }, [navigate]);

  const handleNewConnection = useCallback(() => {
    navigate('/new-connection');
  }, [navigate]);

  const handleEditConnection = useCallback((connection) => {
    navigate(`/new-connection/${connection.id}`);
  }, [navigate]);

  const handleChatSidebarToggle = useCallback(() => {
    if (typeof window !== 'undefined' && window.innerWidth < 768) {
      setMobileSidebarOpen((prev) => !prev);
      return;
    }
    setDesktopSidebarHidden((prev) => {
      const next = !prev;
      if (!next) setDesktopSidebarHoverOpen(false);
      return next;
    });
  }, []);

  const handleLogout = useCallback(async () => {
    // Close all connections using the already-fetched RTK Query data
    for (const connection of connections) {
      try {
        await closeConnection(connection.id).unwrap();
      } catch (error) {
        console.error(`Error closing connection ${connection.id}:`, error);
      }
    }

    store.dispatch(connectionsApi.util.resetApiState());
    setActiveConnectionId(null);
    setSidebarCollapsed(false);
    setMobileSidebarOpen(false);
    logout();
    navigate('/chat');
  }, [connections, closeConnection, logout, navigate]);

  return (
    <div className="flex h-screen bg-[#15161A] overflow-hidden responsive-main relative">
      {/* Toast Notifications */}
      <ToastNotificationManager />
     
      {/* AI Thinking Overlay - Covers sidebar and main content, but not AI chat (hidden in print) */}
      {isAIThinking && (
          <div className="box-container-anim absolute top-0 left-0 bottom-0  bg-opacity-30 z-50 flex items-end justify-center no-print">
          <div className="bg-white rounded-lg shadow-xl  flex flex-col items-end space-y-4 mb-6">
            <button
              onClick={handleStopAI}
              className="flex items-center space-x-2 px-4 py-2 bg-gray-600 hover:bg-gray-800 text-white rounded-lg transition-colors"
            >
              <Square className="h-4 w-4" />
              <span>Stop Assistant</span>
            </button>
          </div>
        </div>
      )}
      
      {/* Desktop Sidebar (hidden in print) */}
      <div
        className={`hidden md:block responsive-sidebar relative z-10 no-print overflow-hidden transition-[width,transform] duration-300 ease-out ${
          desktopSidebarHidden && !desktopSidebarHoverOpen
            ? 'w-0 -translate-x-full'
            : 'w-64 translate-x-0'
        }`}
        onMouseLeave={() => {
          if (desktopSidebarHidden) setDesktopSidebarHoverOpen(false);
        }}
      >
        <Sidebar 
          activeTab={activeTab} 
          setActiveTab={handleTabChange} 
          showNewConnection={currentPath.includes('/new-connection')}
          collapsed={false}
          onToggleCollapse={() => setSidebarCollapsed(!sidebarCollapsed)}
          user={user}
          onDashboardSelect={handleDashboardSelect}
          selectedDashboardId={selectedDashboardId}
          onReportSelect={handleReportSelect}
          selectedReportId={selectedReportId}
          onLogout={handleLogout}
          currentSessionId={currentSessionId}
          onSessionSelect={handleSessionSelect}
          onCreateNewSession={handleCreateNewSession}
          activeConnectionId={activeConnectionId}
          onNewConnection={handleNewConnection}
          onEditConnection={handleEditConnection}
        />
      </div>
      {desktopSidebarHidden && !desktopSidebarHoverOpen && (
        <div
          className="hidden md:block fixed left-0 top-0 bottom-0 w-3 z-20 no-print bg-[#8E51FF]/35 hover:bg-[#8E51FF]/65 shadow-[0_0_14px_rgba(142,81,255,0.45)] transition-colors duration-200 cursor-ew-resize"
          onMouseEnter={() => setDesktopSidebarHoverOpen(true)}
          aria-hidden="true"
        />
      )}

      {/* Mobile Sidebar Overlay (hidden in print) */}
      {mobileSidebarOpen && (
        <div 
          className="md:hidden sidebar-mobile-overlay no-print"
          onClick={() => setMobileSidebarOpen(false)}
        />
      )}

      {/* Mobile Sidebar (hidden in print) */}
      <div className={`md:hidden sidebar-mobile responsive-sidebar no-print ${mobileSidebarOpen ? 'open' : ''}`}>
        <Sidebar 
          activeTab={activeTab} 
          setActiveTab={handleTabChange} 
          showNewConnection={currentPath.includes('/new-connection')}
          collapsed={false}
          onToggleCollapse={() => setSidebarCollapsed(!sidebarCollapsed)}
          onMobileClose={() => setMobileSidebarOpen(false)}
          user={user}
          onDashboardSelect={handleDashboardSelect}
          selectedDashboardId={selectedDashboardId}
          onReportSelect={handleReportSelect}
          selectedReportId={selectedReportId}
          onLogout={handleLogout}
          currentSessionId={currentSessionId}
          onSessionSelect={handleSessionSelect}
          onCreateNewSession={handleCreateNewSession}
          activeConnectionId={activeConnectionId}
          onNewConnection={handleNewConnection}
          onEditConnection={handleEditConnection}
        />
      </div>

      <div className="flex-1 flex flex-col min-h-0 responsive-main z-9">
        <div ref={outletScrollRef} className="flex-1 overflow-y-auto responsive-main">
          <Outlet context={{ 
            activeConnectionId, 
            setActiveConnectionId: handleSelectConnection,
            activeGroupId,
            setActiveGroupId: handleSelectGroup,
            selectedDashboardId,
            selectedReportId,
            currentSessionId,
            scrollContainerRef: outletScrollRef,
            onNavigate: handleTabChange,
            onBack: () => navigate(-1),
            onSidebarToggle: handleChatSidebarToggle
          }} />
        </div>
      </div>

    </div>
  );
};

export default MainLayout;
