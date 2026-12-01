import React from 'react';
import { useNavigate, useOutletContext } from 'react-router-dom';
import { 
  Database, 
  BarChart3, 
  MessageSquare, 
  FileText, 
  TrendingUp, 
  Users,
  Zap,
  ArrowRight,
  Play,
  Plus,
  Activity,
  Clock
} from 'lucide-react';
import { useLanguage } from '../utils/i18n.jsx';
import { 
  useGetConnectionsQuery, 
  useGetDashboardsQuery, 
  useGetChartsQuery,
  useGetChatSessionsQuery
} from '../store/api/connectionsApi';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const WelcomePage = () => {
  const { t } = useLanguage();
  const navigate = useNavigate();
  const context = useOutletContext();
  const { onNavigate } = context || {};

  // Fetch dynamic data
  const { 
    data: connections = EMPTY_ARRAY, 
    isLoading: loadingConnections,
    error: connectionsError 
  } = useGetConnectionsQuery();
  
  const { 
    data: dashboards = EMPTY_ARRAY, 
    isLoading: loadingDashboards,
    error: dashboardsError 
  } = useGetDashboardsQuery();
  
  const { 
    data: charts = EMPTY_ARRAY, 
    isLoading: loadingCharts,
    error: chartsError 
  } = useGetChartsQuery();
  
  const { 
    data: chatSessions = EMPTY_ARRAY, 
    isLoading: loadingSessions,
    error: sessionsError 
  } = useGetChatSessionsQuery();

  const quickActions = [
    {
      icon: Database,
      title: t('connectDatabase'),
      description: t('exploreDatabases'),
      color: "bg-blue-500",
      action: t('connect'),
      onClick: () => onNavigate?.('sources')
    },
    {
      icon: BarChart3,
      title: t('dashboard'),
      description: t('viewDashboards'),
      color: "bg-green-500",
      action: t('view'),
      onClick: () => onNavigate?.('dashboard')
    },
    {
      icon: MessageSquare,
      title: t('chatTitle'),
      description: t('chatSubtitle'),
      color: "bg-purple-500",
      action: t('startChat'),
      onClick: () => onNavigate?.('chat')
    },
    {
      icon: FileText,
      title: t('reports'),
      description: t('createReports'),
      color: "bg-orange-500",
      action: t('create'),
      onClick: () => onNavigate?.('report')
    }
  ];

  // Generate recent activity from multiple sources
  const recentActivity = React.useMemo(() => {
    const activities = [];
    
    // Add recent chat sessions
    if (chatSessions && chatSessions.length > 0) {
      chatSessions.slice(0, 2).forEach(session => {
        activities.push({
          type: t('chat'),
          description: session.name || `Chat session ${session.id}`,
          time: formatTimeAgo(session.created_at),
          icon: MessageSquare
        });
      });
    }
    
    // Add recent dashboards
    if (dashboards && dashboards.length > 0) {
      dashboards.slice(0, 1).forEach(dashboard => {
        activities.push({
          type: t('dashboard'),
          description: dashboard.name || `Dashboard ${dashboard.id}`,
          time: formatTimeAgo(dashboard.created_at),
          icon: BarChart3
        });
      });
    }
    
    // Add recent charts
    if (charts && charts.length > 0) {
      charts.slice(0, 1).forEach(chart => {
        activities.push({
          type: t('chart'),
          description: chart.title || `Chart ${chart.id}`,
          time: formatTimeAgo(chart.created_at),
          icon: TrendingUp
        });
      });
    }
    
    // Sort by time (most recent first) and take first 3
    activities.sort((a, b) => new Date(b.time) - new Date(a.time));
    
    if (activities.length === 0) {
      return [
        { type: t('activity'), description: "No recent activity", time: "N/A", icon: Activity }
      ];
    }
    
    return activities.slice(0, 3);
  }, [chatSessions, dashboards, charts, t]);

  // Dynamic stats based on real data
  const stats = React.useMemo(() => [
    { 
      label: t('sources'), 
      value: loadingConnections ? "..." : connections.length.toString(), 
      icon: Database,
      loading: loadingConnections
    },
    { 
      label: t('dashboards'), 
      value: loadingDashboards ? "..." : dashboards.length.toString(), 
      icon: BarChart3,
      loading: loadingDashboards
    },
    { 
      label: t('charts'), 
      value: loadingCharts ? "..." : charts.length.toString(), 
      icon: TrendingUp,
      loading: loadingCharts
    },
    { 
      label: t('chatSessions'), 
      value: loadingSessions ? "..." : chatSessions.length.toString(), 
      icon: MessageSquare,
      loading: loadingSessions
    }
  ], [connections, dashboards, charts, chatSessions, loadingConnections, loadingDashboards, loadingCharts, loadingSessions, t]);

  // Helper function to format time ago
  function formatTimeAgo(dateString) {
    if (!dateString) return "Unknown";
    
    const now = new Date();
    const date = new Date(dateString);
    const diffInSeconds = Math.floor((now - date) / 1000);
    
    if (diffInSeconds < 60) return "Just now";
    if (diffInSeconds < 3600) return `${Math.floor(diffInSeconds / 60)} minutes ago`;
    if (diffInSeconds < 86400) return `${Math.floor(diffInSeconds / 3600)} hours ago`;
    return `${Math.floor(diffInSeconds / 86400)} days ago`;
  }

  return (
    <div className="flex-1 p-2 sm:p-4 md:p-8 min-h-full">
      <div className="">
        {/* Welcome Header */}
        <div className="mb-6 md:mb-8">
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between space-y-4 sm:space-y-0">
          <div>
              <h1 className="text-2xl sm:text-3xl font-bold text-gray-900 mb-2">
                {t('welcomeTitle')} 👋
              </h1>
              <p className="text-gray-600 text-base md:text-lg">
                {t('welcomeSubtitle')}
              </p>
            </div>
            <div className="flex items-center space-x-3">
              <div className="flex items-center space-x-2 text-xs md:text-sm text-green-600 bg-green-50 px-2 md:px-3 py-1 rounded-full">
                
              </div>
            </div>
          </div>
        </div>

        {/* Stats Cards */}
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 md:gap-6 mb-6 md:mb-8">
          {stats.map((stat, index) => (
            <div key={index} className="bg-white rounded-lg py-3 md:p-6 border border-gray-200">
              <div className="flex items-center justify-between">
                <div>
                  <p className="text-xs md:text-sm font-medium text-gray-600">{stat.label}</p>
                  <div className="flex items-center space-x-2">
                    <p className="text-lg md:text-2xl font-bold text-gray-900">{stat.value}</p>
                    {stat.loading && (
                      <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-blue-600"></div>
                    )}
                  </div>
                </div>
                <div className="p-2 md:p-3 bg-gray-100 rounded-lg">
                  <stat.icon className="w-4 h-4 md:w-6 md:h-6 text-gray-600" />
                </div>
              </div>
            </div>
          ))}
        </div>

        {/* Quick Actions */}
        <div className="mb-6 md:mb-8">
          <h2 className="text-lg md:text-xl font-semibold text-gray-900 mb-3 md:mb-4">{t('quickActions')}</h2>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 md:gap-4">
            {quickActions.map((action, index) => (
              <div key={index} className="bg-white rounded-lg p-4 md:p-6 border border-gray-200 hover:shadow-md transition-shadow">
                <div className="flex items-center space-x-2 md:space-x-3 mb-3 md:mb-4">
                  <div className={`p-1.5 md:p-2 rounded-lg ${action.color}`}>
                    <action.icon className="w-4 h-4 md:w-5 md:h-5 text-white" />
                  </div>
                  <div>
                    <h3 className="font-medium text-gray-900 text-sm md:text-base">{action.title}</h3>
                    <p className="text-xs md:text-sm text-gray-600">{action.description}</p>
                  </div>
                </div>
                <button 
                  onClick={action.onClick}
                  className="w-full bg-gray-100 text-gray-700 py-1.5 md:py-2 px-3 md:px-4 rounded-md hover:bg-gray-200 transition-colors flex items-center justify-center space-x-2 text-xs md:text-sm cursor-pointer"
                >
                  <span>{action.action}</span>
                  <ArrowRight className="w-3 h-3 md:w-4 md:h-4" />
                </button>
              </div>
            ))}
          </div>
        </div>

        {/* Recent Activity */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 md:gap-8">
          <div className="bg-white rounded-lg p-4 md:p-6 border border-gray-200">
            <h2 className="text-lg md:text-xl font-semibold text-gray-900 mb-3 md:mb-4">{t('recentActivity')}</h2>
            {loadingSessions ? (
              <div className="text-center py-6 md:py-8">
                <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-blue-600 mx-auto mb-3 md:mb-4"></div>
                <p className="text-gray-600 text-sm md:text-base">Loading recent activity...</p>
              </div>
            ) : (
              <div className="space-y-3 md:space-y-4">
                {recentActivity.map((activity, index) => (
                  <div key={index} className="flex items-center space-x-2 md:space-x-3">
                    <div className="flex-shrink-0">
                      {activity.icon ? (
                        <activity.icon className="w-4 h-4 text-blue-500" />
                      ) : (
                        <div className="w-1.5 h-1.5 md:w-2 md:h-2 bg-blue-500 rounded-full"></div>
                      )}
                    </div>
                    <div className="flex-1">
                      <p className="text-xs md:text-sm font-medium text-gray-900">{activity.type}</p>
                      <p className="text-xs md:text-sm text-gray-600">{activity.description}</p>
                    </div>
                    <span className="text-xs text-gray-500">{activity.time}</span>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="bg-white rounded-lg p-4 md:p-6 border border-gray-200">
            <h2 className="text-lg md:text-xl font-semibold text-gray-900 mb-3 md:mb-4">{t('recentConnections')}</h2>
            {loadingConnections ? (
              <div className="text-center py-6 md:py-8">
                <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-blue-600 mx-auto mb-3 md:mb-4"></div>
                <p className="text-gray-600 text-sm md:text-base">Loading connections...</p>
              </div>
            ) : connections.length === 0 ? (
              <div className="text-center py-6 md:py-8">
                <Database className="w-8 h-8 md:w-12 md:h-12 text-gray-400 mx-auto mb-3 md:mb-4" />
                <p className="text-gray-600 text-sm md:text-base">{t('noRecentConnections')}</p>
                <button 
                  onClick={() => onNavigate?.('sources')}
                  className="mt-3 md:mt-4 bg-blue-600 text-white px-3 md:px-4 py-1.5 md:py-2 rounded-md hover:bg-blue-700 transition-colors flex items-center space-x-2 mx-auto text-xs md:text-sm cursor-pointer"
                >
                  <Plus className="w-3 h-3 md:w-4 md:h-4" />
                  <span>{t('addNewSource')}</span>
                </button>
              </div>
            ) : (
              <div className="space-y-3 md:space-y-4">
                {connections.slice(0, 3).map((connection, index) => (
                  <div key={connection.id} className="flex items-center space-x-2 md:space-x-3">
                    <div className="w-1.5 h-1.5 md:w-2 md:h-2 bg-green-500 rounded-full"></div>
                    <div className="flex-1">
                      <p className="text-xs md:text-sm font-medium text-gray-900">{connection.name}</p>
                      <p className="text-xs md:text-sm text-gray-600">{connection.database_type} - {connection.host}</p>
                    </div>
                    <span className="text-xs text-gray-500">
                      {connection.status === 'connected' ? 'Online' : 'Offline'}
                    </span>
                  </div>
                ))}
                {connections.length > 3 && (
                  <div className="text-center pt-2">
                    <p className="text-xs text-gray-500">+{connections.length - 3} more connections</p>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};

export default WelcomePage; 