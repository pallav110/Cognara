import React, { useState, useEffect, useLayoutEffect, useRef } from 'react';
import { useNavigate, useOutletContext, useSearchParams } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import { X, ChevronsUpDown, Mail, Settings as SettingsIcon, Database, ArrowLeft, Wand2, Store, RefreshCw, Bell, Info, Trash2, BarChart2, TrendingUp, Package, Users, Eye, LayoutDashboard, ArrowUpDown, MessageSquare, Upload, RotateCcw } from 'lucide-react';
import { resolveUserAvatar } from '../utils/userAvatar';
import { uploadAvatar as uploadAvatarRequest, deleteAvatar as deleteAvatarRequest } from '../services/userAvatarService';
import '../styles/darkThemePurple.css';
import ConnectionsSection from './ConnectionsSection';
import ConnectionGroupsSection from './ConnectionGroupsSection';
import NewConnectionPage from './NewConnectionPage';
import AlertsPage from './AlertsPage';
import GenerateDefaultDashboardButton from './GenerateDefaultDashboardButton';
import GenerateDefaultReportButton from './GenerateDefaultReportButton';
import { useGetConnectionsQuery, useGetDashboardsQuery, useListFeedbackQuery, useUpdateFeedbackMutation } from '../store/api/connectionsApi';
import { isShopifyConnection } from '../utils/shopifyConnectionHelpers';
import { getGlobalRefreshInterval, setGlobalRefreshInterval, getRefreshIntervalOptions } from '../utils/dashboardRefreshSettings';
import { API_BASE_URL } from '../config/api';
import authService from '../services/authService';
import { getAuthHeader } from '../utils/tokenManager';
import { getAuthUserId, isTresListedUser } from '../utils/tresUser';
import collapseSidebarImg from '../assets/dashboard/collapse_sidebar.png';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const REFRESH_PILL_CSS = `
/* no jelly keyframe — pure smooth slide */
`;

const STATUS_LABEL = {
  none: 'None', pending: 'Pending', ready: 'Ready', failed: 'Failed', unsupported: 'Unsupported',
};

const statusBadgeClass = (status) => {
  switch (status) {
    case 'ready':       return 'bg-green-900/30 text-green-400 border-green-700/40';
    case 'pending':     return 'bg-amber-900/30 text-amber-400 border-amber-700/40';
    case 'failed':      return 'bg-red-900/30 text-red-400 border-red-700/40';
    case 'unsupported': return 'bg-[#2d2f34] text-gray-400 border-[#383838]';
    default:            return 'bg-[#2d2f34] text-gray-400 border-[#383838]';
  }
};

const DASH_ICON_COLORS = ['#F97316', '#EC4899', '#8B5CF6', '#3B82F6', '#10B981', '#EAB308'];
const DASH_CARD_ICONS  = [BarChart2, TrendingUp, Package, Users, Eye, LayoutDashboard];

function formatTimeAgo(iso) {
  if (!iso) return '—';
  const diff = Math.floor((Date.now() - new Date(iso)) / 1000);
  if (diff < 60)    return 'Just now';
  if (diff < 3600)  return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  const d = Math.floor(diff / 86400);
  return d === 1 ? 'Yesterday' : `${d}d ago`;
}

const SettingsPage = ({ user: userProp, activeConnectionId: activeConnectionIdProp, selectedDashboardId: selectedDashboardIdProp, onClose: onCloseProp, initialTab: initialTabProp }) => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const outletCtx = useOutletContext() || {};
  const { user: authUser, setUserData } = useAuth();
  const avatarInputRef = useRef(null);
  const [pendingAvatarFile, setPendingAvatarFile] = useState(null);
  const [pendingAvatarReset, setPendingAvatarReset] = useState(false);
  const [pendingAvatarPreview, setPendingAvatarPreview] = useState(null);

  const user = userProp || authUser;
  const activeConnectionId = activeConnectionIdProp ?? outletCtx.activeConnectionId;
  const activeGroupId = outletCtx.activeGroupId;
  const setActiveGroupId = outletCtx.setActiveGroupId;
  const selectedDashboardId = selectedDashboardIdProp ?? outletCtx.selectedDashboardId;
  const onSidebarToggle = outletCtx.onSidebarToggle;
  const onClose = onCloseProp || (() => navigate('/chat'));
  // Derive active tab from URL so the address bar updates on every tab click
  const activeTab = searchParams.get('tab') || initialTabProp || 'general';
  const setActiveTab = (tabId) => navigate(`/settings?tab=${tabId}`, { replace: true });
  const [showConnectionForm, setShowConnectionForm] = useState(false);
  const [editingConnection, setEditingConnection] = useState(null);
  const [refreshingDashboards, setRefreshingDashboards] = useState({});
  const [globalRefreshInterval, setGlobalRefreshIntervalState] = useState(null);
  const [dashboardRefreshFrequency, setDashboardRefreshFrequency] = useState(null);
  const [loadingFrequency, setLoadingFrequency] = useState(true);
  const [nameValue, setNameValue] = useState('');
  const [isEditingProfile, setIsEditingProfile] = useState(false);
  const [pendingRefreshInterval, setPendingRefreshInterval] = useState(null);
  const [isSavingGeneral, setIsSavingGeneral] = useState(false);
  const [emailNotificationsEnabled, setEmailNotificationsEnabled] = useState(false);
  const [loadingEmailSettings, setLoadingEmailSettings] = useState(true);
  const [notificationEmails, setNotificationEmails] = useState([]);
  const [savedNotificationEmails, setSavedNotificationEmails] = useState([]);
  const refreshButtonRefs = useRef({});
  const refreshPillRef = useRef(null);
  const refreshIsFirstRender = useRef(true);

  const navPillRef = useRef(null);
  const navButtonRefs = useRef({});
  const navIsFirstRender = useRef(true);

  const [newNotificationEmail, setNewNotificationEmail] = useState('');
  const [emailInputError, setEmailInputError] = useState('');
  const [isEditingNotificationEmail, setIsEditingNotificationEmail] = useState(false);
  const [isSavingNotificationEmail, setIsSavingNotificationEmail] = useState(false);
  const { data: dashboardsData } = useGetDashboardsQuery();
  const MAX_NOTIFICATION_EMAILS = 5;
  
  // Get owned connections for generation buttons
  const { data: connections = EMPTY_ARRAY } = useGetConnectionsQuery();

  // Feedback rules state
  const [feedbackConnectionId, setFeedbackConnectionId] = useState(null);
  const [feedbackLimit] = useState(50);
  const [feedbackOffset, setFeedbackOffset] = useState(null);
  const {
    data: feedbackData,
    isLoading: isLoadingFeedbackRules,
    isFetching: isFetchingFeedbackRules,
    refetch: refetchFeedbackRules,
  } = useListFeedbackQuery(
    feedbackConnectionId
      ? { connectionId: feedbackConnectionId, limit: feedbackLimit, offset: feedbackOffset }
      : { connectionId: activeConnectionId || null, limit: feedbackLimit, offset: feedbackOffset },
    {
      // Only fetch when the Feedback tab is active and we have a connection id
      skip: activeTab !== 'feedback' || !(feedbackConnectionId || activeConnectionId),
    }
  );
  const [updateFeedbackRule, { isLoading: isUpdatingFeedbackRule }] = useUpdateFeedbackMutation();
  const authUserId = getAuthUserId(user);
  const isTresUser = isTresListedUser(authUserId);
  const isAdmin = Array.isArray(user?.roles)
    ? user.roles.some((r) => String(r || '').trim().toLowerCase() === 'admin')
    : false;

  // Load global refresh interval on mount
  useEffect(() => {
    setGlobalRefreshIntervalState(getGlobalRefreshInterval());
  }, []);

  // Initialize dashboard refresh frequency from authenticated user
  // GET /auth/me now returns `dashboard_refresh_frequency` along with name and email
  useEffect(() => {
    const frequency = user?.dashboard_refresh_frequency;
    let interval = null;

    if (!frequency || frequency === 'manual') {
      setDashboardRefreshFrequency('manual');
      interval = null;
    } else {
      setDashboardRefreshFrequency(frequency);
      const parsed = parseInt(frequency, 10);
      interval = Number.isNaN(parsed) ? null : parsed;
    }

    // Keep the dropdown (minutes value) in sync with the value from /auth/me
    setGlobalRefreshIntervalState(interval);
    setPendingRefreshInterval(interval);
    setNameValue(user?.name || '');
    setLoadingFrequency(false);
  }, [user]);

  const getUserEmail = () => {
    return user?.email || user?.username || 'Not available';
  };

  const normalizeNotificationEmails = (value) => {
    if (!value) return [];

    if (Array.isArray(value)) {
      return Array.from(
        new Set(
          value
            .filter((email) => typeof email === 'string')
            .map((email) => email.trim())
            .filter(Boolean)
        )
      );
    }

    if (typeof value === 'string') {
      const trimmed = value.trim();
      return trimmed ? [trimmed] : [];
    }

    return [];
  };

  const isValidEmail = (email) => {
    const trimmed = (email || '').trim();
    const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
    return emailRegex.test(trimmed);
  };

  const emailExists = (email) => {
    const trimmedLower = (email || '').trim().toLowerCase();
    return notificationEmails.some((existing) => existing.toLowerCase() === trimmedLower);
  };

  const displayEmails = notificationEmails.length > 0 ? notificationEmails : [getUserEmail()];

  // Fetch fresh user data from /auth/me when settings page opens
  useEffect(() => {
    const fetchFreshUserData = async () => {
      try {
        setLoadingEmailSettings(true);
        const freshUserData = await authService.getCurrentUser();
        
        // Update notification emails from fresh data
        const normalizedEmails = normalizeNotificationEmails(freshUserData.notification_email);
        setNotificationEmails(normalizedEmails);
        setSavedNotificationEmails(normalizedEmails);
        
        // Update email notifications enabled
        if (freshUserData.email_notifications_enabled !== undefined) {
          setEmailNotificationsEnabled(freshUserData.email_notifications_enabled === true);
        } else {
          setEmailNotificationsEnabled(normalizedEmails.length > 0);
        }
        
        // Update dashboard refresh frequency
        const frequency = freshUserData.dashboard_refresh_frequency;
        if (frequency) {
          if (frequency === 'manual') {
            setDashboardRefreshFrequency('manual');
            setGlobalRefreshIntervalState(null);
            setPendingRefreshInterval(null);
          } else {
            setDashboardRefreshFrequency(frequency);
            const parsed = parseInt(frequency, 10);
            const interval = Number.isNaN(parsed) ? null : parsed;
            setGlobalRefreshIntervalState(interval);
            setPendingRefreshInterval(interval);
          }
        }
        if (freshUserData.name) setNameValue(freshUserData.name);
        setLoadingFrequency(false);
      } catch (error) {
        console.error('Failed to fetch fresh user data:', error);
        // Fallback to prop data if fetch fails
        if (user) {
          const normalizedEmails = normalizeNotificationEmails(user.notification_email);
          setNotificationEmails(normalizedEmails);
          setSavedNotificationEmails(normalizedEmails);
          if (user.email_notifications_enabled !== undefined) {
            setEmailNotificationsEnabled(user.email_notifications_enabled === true);
          } else {
            setEmailNotificationsEnabled(normalizedEmails.length > 0);
          }
        }
      } finally {
        setLoadingEmailSettings(false);
      }
    };

    fetchFreshUserData();
  }, []); // Run once when component mounts

  useEffect(() => {
    if (isTresUser && activeTab === 'connections') {
      setActiveTab('general');
    }
  }, [isTresUser, activeTab]);

  const handleEmailNotificationsToggle = async (enabled) => {
    setEmailNotificationsEnabled(enabled);
    
    try {
      const response = await fetch(`${API_BASE_URL}/auth/settings`, {
        method: 'PUT',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          ...getAuthHeader(),
        },
        body: JSON.stringify({ email_notifications_enabled: enabled }),
      });

      if (!response.ok) {
        throw new Error(`Failed to update email settings: ${response.status}`);
      }
    } catch (error) {
      console.error('Failed to update email settings:', error);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: 'Failed to save email notification settings. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
      // Revert on error
      setEmailNotificationsEnabled(!enabled);
    }
  };

  const tryAddNotificationEmail = (rawEmail, applyState = true) => {
    const trimmedEmail = (rawEmail || '').trim();

    if (!trimmedEmail) {
      return false;
    }

    if (!isValidEmail(trimmedEmail)) {
      setEmailInputError('Please enter a valid email address (example@domain.com).');
      return false;
    }

    if (emailExists(trimmedEmail)) {
      setEmailInputError('This email is already added.');
      return false;
    }

    if (notificationEmails.length >= MAX_NOTIFICATION_EMAILS) {
      setEmailInputError(`You can add up to ${MAX_NOTIFICATION_EMAILS} emails.`);
      return false;
    }

    const nextEmails = [...notificationEmails, trimmedEmail];

    if (applyState) {
      setNotificationEmails(nextEmails);
      setNewNotificationEmail('');
      setEmailInputError('');
    }

    return nextEmails;
  };

  const handleNotificationEmailKeyDown = (event) => {
    if ((event.key === 'Enter' || event.key === ',') && isEditingNotificationEmail) {
      event.preventDefault();
      tryAddNotificationEmail(newNotificationEmail);
    }
  };

  const handleRemoveNotificationEmail = (emailToRemove) => {
    if (!isEditingNotificationEmail) return;
    setNotificationEmails((prev) => prev.filter((email) => email !== emailToRemove));
  };

  const handleSaveNotificationEmail = async () => {
    // If there's pending text, attempt to add it before saving
    let emailsToSave = notificationEmails;
    if (newNotificationEmail.trim()) {
      const nextEmails = tryAddNotificationEmail(newNotificationEmail);
      if (!nextEmails) return;
      emailsToSave = nextEmails;
    }

    setIsSavingNotificationEmail(true);

    try {
      const response = await fetch(`${API_BASE_URL}/auth/settings`, {
        method: 'PUT',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          ...getAuthHeader(),
        },
        // Always keep email notifications enabled when a notification email is saved
        body: JSON.stringify({
          email_notifications_enabled: true,
          notification_email: emailsToSave,
        }),
      });

      if (!response.ok) {
        throw new Error(`Failed to update email settings: ${response.status}`);
      }

      setEmailNotificationsEnabled(true);
      setNotificationEmails(emailsToSave);
      setSavedNotificationEmails(emailsToSave);
      setNewNotificationEmail('');
      setEmailInputError('');
      setIsEditingNotificationEmail(false);
    } catch (error) {
      console.error('Failed to update notification email:', error);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: 'Failed to save notification email. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    } finally {
      setIsSavingNotificationEmail(false);
    }
  };

  const getUserName = () => {
    if (user?.name) {
      return user.name;
    }
    if (user?.username) {
      return user.username;
    }
    return 'User';
  };

  const formatRefreshFrequency = (frequency) => {
    if (!frequency || frequency === 'manual') {
      return 'Manual';
    }
    
    const frequencyMap = {
      '60': 'Every Hour',
      '480': 'Every 8 Hours',
      '1440': 'Every Day',
      '10080': 'Every Week'
    };
    
    return frequencyMap[frequency] || `${frequency} minutes`;
  };

  const navigationItems = [
    { id: 'general', label: 'General', icon: SettingsIcon },
    { id: 'connections', label: 'Connections', icon: Database },
    { id: 'generation', label: 'Generation', icon: Wand2 },
    { id: 'alerts', label: 'Alerts', icon: Bell },
    { id: 'feedback', label: 'Feedback Rules', icon: Info },
  ].filter((item) => !(isTresUser && item.id === 'connections'));

  const handleRefreshDashboard = async (dashboardId) => {
    if (!dashboardId) return;

    setRefreshingDashboards(prev => ({ ...prev, [dashboardId]: true }));
    const controller = new AbortController();
    let completed = false;

    try {
      const response = await fetch(`${API_BASE_URL}/dashboards/${dashboardId}/refresh/stream`, {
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
              completed = true;
              controller.abort();
              break;
            }
          } catch (err) {
            console.warn('SettingsPage: Failed to parse refresh stream message', err, part);
          }
        }

        if (controller.signal.aborted) {
          break;
        }
      }

      if (buffer.trim() && !completed) {
        try {
          const payload = JSON.parse(buffer.trim());
          if (payload?.type === 'complete') {
            completed = true;
          }
        } catch (err) {
          console.warn('SettingsPage: Failed to parse trailing refresh stream message', err, buffer);
        }
      }

      const dashboardName = dashboardsData?.dashboards?.find(d => d.id === dashboardId)?.name || `Dashboard #${dashboardId}`;
      if (completed) {
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('alertNotification', {
            detail: {
              type: 'GENERIC_SUCCESS',
              data: {
                message: `${dashboardName} refresh completed!`,
                timestamp: new Date().toISOString(),
              },
            },
          }));
        }
      } else {
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('alertNotification', {
            detail: {
              type: 'GENERIC_INFO',
              data: {
                message: `${dashboardName} refresh stream ended before completion. Data may be stale.`,
                timestamp: new Date().toISOString(),
              },
            },
          }));
        }
      }
    } catch (error) {
      console.error('Error refreshing dashboard:', error);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: 'Failed to refresh dashboard. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    } finally {
      controller.abort();
      setRefreshingDashboards(prev => ({ ...prev, [dashboardId]: false }));
    }
  };

  const handleRefreshAllDashboards = () => {
    dashboards.forEach((d) => handleRefreshDashboard(d.id));
  };

  useLayoutEffect(() => {
    const key = String(pendingRefreshInterval ?? 'null');
    const btn = refreshButtonRefs.current[key];
    const pill = refreshPillRef.current;
    if (!btn || !pill) return;

    if (refreshIsFirstRender.current) {
      pill.style.transition = 'none';
      pill.style.left = `${btn.offsetLeft}px`;
      pill.style.width = `${btn.offsetWidth}px`;
      refreshIsFirstRender.current = false;
      return;
    }

    pill.style.transition = 'left 0.35s cubic-bezier(0.4, 0, 0.2, 1), width 0.35s cubic-bezier(0.4, 0, 0.2, 1)';
    pill.style.left = `${btn.offsetLeft}px`;
    pill.style.width = `${btn.offsetWidth}px`;
  }, [pendingRefreshInterval]);

  useLayoutEffect(() => {
    const btn = navButtonRefs.current[activeTab];
    const pill = navPillRef.current;
    if (!btn || !pill) return;

    if (navIsFirstRender.current) {
      pill.style.transition = 'none';
      pill.style.top = `${btn.offsetTop}px`;
      pill.style.height = `${btn.offsetHeight}px`;
      navIsFirstRender.current = false;
      return;
    }

    pill.style.transition = 'top 0.35s cubic-bezier(0.4, 0, 0.2, 1), height 0.35s cubic-bezier(0.4, 0, 0.2, 1)';
    pill.style.top = `${btn.offsetTop}px`;
    pill.style.height = `${btn.offsetHeight}px`;
  }, [activeTab]);

  const handleGlobalRefreshIntervalChange = (value) => {
    const interval = value === null || value === '' || value === 'null' ? null : parseInt(value, 10);
    setPendingRefreshInterval(interval);
  };

  const notifyAvatarError = (message) => {
    window.dispatchEvent(new CustomEvent('alertNotification', {
      detail: {
        type: 'GENERIC_ERROR',
        data: { message, timestamp: new Date().toISOString() },
      },
    }));
  };

  const notifyAvatarSuccess = (message) => {
    window.dispatchEvent(new CustomEvent('alertNotification', {
      detail: {
        type: 'GENERIC_SUCCESS',
        data: { message, timestamp: new Date().toISOString() },
      },
    }));
  };

  const handleAvatarPick = () => {
    avatarInputRef.current?.click();
  };

  const handleAvatarFileChange = (event) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    setPendingAvatarPreview((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return URL.createObjectURL(file);
    });
    setPendingAvatarFile(file);
    setPendingAvatarReset(false);
  };

  const handleAvatarReset = () => {
    setPendingAvatarPreview((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return null;
    });
    setPendingAvatarFile(null);
    setPendingAvatarReset(true);
  };

  const clearPendingAvatar = () => {
    setPendingAvatarPreview((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return null;
    });
    setPendingAvatarFile(null);
    setPendingAvatarReset(false);
  };

  useEffect(() => () => {
    if (pendingAvatarPreview) URL.revokeObjectURL(pendingAvatarPreview);
  }, [pendingAvatarPreview]);

  const hasPersonalAvatar = !!user?.avatar && user.avatar !== '/avatar.png';
  const avatarPreviewSrc = pendingAvatarPreview
    || (pendingAvatarReset
      ? (user?.company_avatar_url || user?.companyAvatarUrl || '/proactive.png')
      : resolveUserAvatar(user));

  const handleSaveGeneralSettings = async () => {
    setIsSavingGeneral(true);
    try {
      const frequency = pendingRefreshInterval === null ? 'manual' : String(pendingRefreshInterval);
      const response = await fetch(`${API_BASE_URL}/auth/settings`, {
        method: 'PUT',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          ...getAuthHeader(),
        },
        body: JSON.stringify({
          name: nameValue.trim() || undefined,
          dashboard_refresh_frequency: frequency,
        }),
      });

      if (!response.ok) {
        throw new Error(`Failed to save settings: ${response.status}`);
      }

      if (pendingAvatarFile) {
        try {
          const updated = await uploadAvatarRequest(pendingAvatarFile);
          setUserData(updated);
        } catch (avatarError) {
          notifyAvatarError(avatarError?.message || 'Failed to upload avatar.');
          throw avatarError;
        }
      } else if (pendingAvatarReset) {
        try {
          const updated = await deleteAvatarRequest();
          setUserData(updated);
        } catch (avatarError) {
          notifyAvatarError(avatarError?.message || 'Failed to reset avatar.');
          throw avatarError;
        }
      }
      clearPendingAvatar();

      setGlobalRefreshInterval(pendingRefreshInterval);
      setGlobalRefreshIntervalState(pendingRefreshInterval);
      setDashboardRefreshFrequency(frequency);
      setIsEditingProfile(false);
      window.dispatchEvent(new CustomEvent('globalRefreshIntervalChanged', {
        detail: { interval: pendingRefreshInterval },
      }));
      window.dispatchEvent(new CustomEvent('alertNotification', {
        detail: {
          type: 'GENERIC_SUCCESS',
          data: { message: 'General settings saved successfully.', timestamp: new Date().toISOString() },
        },
      }));
    } catch (error) {
      console.error('Failed to save general settings:', error);
      window.dispatchEvent(new CustomEvent('alertNotification', {
        detail: {
          type: 'GENERIC_ERROR',
          data: { message: 'Failed to save settings. Please try again.', timestamp: new Date().toISOString() },
        },
      }));
    } finally {
      setIsSavingGeneral(false);
    }
  };

  const dashboards = dashboardsData?.dashboards || [];
  const refreshOptions = getRefreshIntervalOptions();

  return (
    <div className="h-full flex flex-col bg-[#15161A] overflow-hidden dark-theme-purple [&_button]:transform-gpu [&_button]:transition-all [&_button]:duration-150 [&_button]:ease-out [&_button]:active:scale-90 [&_a]:transform-gpu [&_a]:transition-all [&_a]:duration-150 [&_a]:ease-out [&_a]:active:scale-90">

      {/* Full-width Header */}
      <div className="flex-shrink-0 z-20 no-print">
        <div className="px-3 lg:px-6 h-[66px] bg-[#15161A] text-white border-b border-[#2D2D2D]">
          <div className="flex items-center h-full gap-2 w-full min-w-0">
            <button
              type="button"
              onClick={onSidebarToggle}
              title="Collapse sidebar"
              className="bg-[#15161A] w-7 h-7 mr-2 flex-shrink-0 flex items-center justify-center rounded hover:bg-white/10 transition-colors"
            >
              <img src={collapseSidebarImg} alt="" className="w-5 h-5 object-contain" />
            </button>
            <SettingsIcon className="w-4 h-4 text-white flex-shrink-0" />
            <span className="text-[15px] font-semibold text-white flex-shrink-0">Settings</span>
            <div className="flex-1" />
            <div className="w-px h-5 bg-[#3a3a42] flex-shrink-0" />
            <div className="w-7 h-7 rounded-full overflow-hidden bg-[#101a2b] flex items-center justify-center flex-shrink-0">
              <img
                src={resolveUserAvatar(user)}
                alt="Avatar"
                className="w-full h-full object-cover"
                onError={(e) => { e.currentTarget.src = '/proactive.png'; }}
              />
            </div>
          </div>
        </div>
      </div>

      {/* Body: Settings sidebar + content */}
      <div className="flex flex-1 min-h-0 overflow-hidden">

        {/* Sidebar Navigation */}
        <div className="w-64 bg-[#15161A] flex flex-col border-r border-[#2D2D2D] py-1.5 px-2">
          <nav className="relative space-y-1">
            <div
              ref={navPillRef}
              className="absolute left-0 right-0 rounded-lg bg-[#6200EE]/15 border-l-2 border-l-[#8133F1] pointer-events-none"
            />
            {navigationItems.map((item) => (
              <button
                key={item.id}
                ref={(el) => { navButtonRefs.current[item.id] = el; }}
                onClick={() => setActiveTab(item.id)}
                className={`relative z-10 w-full flex items-center gap-3 px-2 py-2 rounded-lg mb-0 text-left !active:scale-100 ${
                  activeTab === item.id
                    ? 'text-[#C4B5FD]'
                    : '!text-gray-300 hover:!text-[#E1DBFF] hover:bg-[#4b4c50]/30'
                }`}
              >
                <item.icon className={`w-4 h-4 ${activeTab === item.id ? 'text-[#C4A7FF]' : 'text-gray-400'}`} />
                <span className="text-sm">{item.label}</span>
              </button>
            ))}
          </nav>
        </div>

        {/* Main Content Area */}
        <div className="flex-1 overflow-y-auto">
          <div className="p-8">
            {/* General Tab */}
            {activeTab === 'general' && (
              <div>
                <div className="flex items-center justify-between">
                  <h1 className="text-[24px] text-[#E9E9E9] font-semibold">General Settings</h1>
                  <button
                    type="button"
                    onClick={handleSaveGeneralSettings}
                    disabled={isSavingGeneral}
                    className="flex items-center gap-2 global-button disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    {isSavingGeneral ? (
                      <span className="inline-block w-4 h-4 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                    ) : (
                      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" xmlns="http://www.w3.org/2000/svg">
                        <path d="M10.5858 2H7.33333C4.81917 2 3.5621 2 2.78105 2.78105C2 3.5621 2 4.81917 2 7.33333V8.66667C2 11.1808 2 12.4379 2.78105 13.2189C3.5621 14 4.81917 14 7.33333 14H8.66667C11.1808 14 12.4379 14 13.2189 13.2189C14 12.4379 14 11.1808 14 8.66667V5.41421C14 5.10983 14 4.95764 13.9839 4.8116C13.9283 4.30887 13.7309 3.83231 13.4147 3.43753C13.3229 3.32285 13.2152 3.21523 13 3C12.7848 2.78477 12.6771 2.67715 12.5625 2.5853C12.1677 2.26911 11.6911 2.07171 11.1884 2.01614C11.0423 2 10.8902 2 10.5858 2Z" stroke="white" strokeLinecap="round" strokeLinejoin="round"/>
                        <path d="M11.3327 2.33334V2.66668C11.3327 3.92376 11.3327 4.5523 10.9421 4.94282C10.5516 5.33334 9.92308 5.33334 8.66602 5.33334H7.33268C6.0756 5.33334 5.44706 5.33334 5.05654 4.94282C4.66602 4.5523 4.66602 3.92376 4.66602 2.66668V2.33334" stroke="white" strokeLinecap="round" strokeLinejoin="round"/>
                        <path d="M11.3327 13.6667V11.3333C11.3327 10.0763 11.3327 9.44772 10.9421 9.05719C10.5516 8.66666 9.92308 8.66666 8.66602 8.66666H7.33268C6.0756 8.66666 5.44706 8.66666 5.05654 9.05719C4.66602 9.44772 4.66602 10.0763 4.66602 11.3333V13.6667" stroke="white" strokeLinecap="round" strokeLinejoin="round"/>
                      </svg>
                    )}
                    {isSavingGeneral ? 'Saving...' : 'Save Changes'}
                  </button>
                </div>

                <p className="text-sm text-gray-600 mb-6">
                  Manage your account and dashboard behavior.
                </p>  
                <div className="space-y-6">

                  {/* Avatar */}
                  <div className="bg-[#26272B] border border-[#2d2f34] rounded-2xl p-4 mb-4">
                    <p className="text-sm font-medium !text-white text-[15px] mb-1">Avatar</p>
                    <p className="mb-3 text-[13px] text-[#98989A]">
                      Upload a personal avatar. If none is set, your company avatar is used.
                    </p>
                    <div className="flex items-center gap-4 border-t border-[#383838] pt-[12px]">
                      <div className="w-16 h-16 rounded-full overflow-hidden bg-[#1f2024] border border-[#383838] flex items-center justify-center flex-shrink-0">
                        <img
                          src={avatarPreviewSrc}
                          alt="Your avatar"
                          className="w-full h-full object-cover"
                          onError={(e) => { e.currentTarget.src = '/proactive.png'; }}
                        />
                      </div>
                      <div className="flex items-center gap-2">
                        <input
                          ref={avatarInputRef}
                          type="file"
                          accept="image/png, image/jpeg, image/webp"
                          className="hidden"
                          onChange={handleAvatarFileChange}
                        />
                        <button
                          type="button"
                          onClick={handleAvatarPick}
                          disabled={isSavingGeneral}
                          className="flex items-center gap-2 edit-btn disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          <Upload className="w-4 h-4" />
                          Upload Avatar
                        </button>
                        <button
                          type="button"
                          onClick={handleAvatarReset}
                          disabled={isSavingGeneral || (!hasPersonalAvatar && !pendingAvatarFile)}
                          className="flex items-center gap-2 edit-btn disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          <RotateCcw className="w-4 h-4" />
                          Reset to Company Default
                        </button>
                      </div>
                    </div>
                    <p className="text-xs text-gray-500 mt-2">
                      PNG, JPG, or WEBP.
                      {(pendingAvatarFile || pendingAvatarReset) && (
                        <span className="ml-2 text-[#C4A7FF]">
                          Pending — click Save Changes to apply.
                        </span>
                      )}
                    </p>
                  </div>

                  {/* Name & Email Fields */}
                  <div className="bg-[#26272B] border border-[#2d2f34] rounded-2xl p-4 mb-4">
                    <div className="flex items-center justify-between">
                    <p className="text-sm font-medium !text-white text-[15px] -mt-[18px]">Profile Information</p>
                    <button
                      type="button"
                      onClick={() => setIsEditingProfile(true)}
                      className="flex items-center gap-2 edit-btn"
                    >
                      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" xmlns="http://www.w3.org/2000/svg">
                        <path d="M10.1421 3.98825L11.0765 3.05374C11.5927 2.53763 12.4295 2.53763 12.9456 3.05374C13.4617 3.56985 13.4617 4.40664 12.9456 4.92275L12.0111 5.85726M10.1421 3.98825L4.65284 9.47752C3.95597 10.1744 3.60752 10.5228 3.37026 10.9474C3.133 11.372 2.89428 12.3746 2.66602 13.3333C3.62474 13.1051 4.62734 12.8663 5.05194 12.6291C5.47654 12.3918 5.82498 12.0434 6.52185 11.3465L12.0111 5.85726M10.1421 3.98825L12.0111 5.85726" stroke="white" strokeLinecap="round" strokeLinejoin="round"/>
                        <path d="M7.33398 13.3333H11.334" stroke="white" strokeLinecap="round" strokeLinejoin="round"/>
                      </svg>
                      Edit Profile
                    </button>
                    </div>
                  <p className="mb-3 text-[13px] text-[#98989A] -mt-[18px]">Update your personal information  and account details.</p>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 border-t border-[#383838] pt-[10px]">
                      <div>
                        <label className="block text-sm font-medium text-gray-300 mb-2">
                          Name
                        </label>
                        {isEditingProfile ? (
                          <input
                            type="text"
                            value={nameValue}
                            onChange={(e) => setNameValue(e.target.value)}
                            autoFocus
                            className="w-full px-4 py-2.5 bg-[#1f2024] border border-[#7B5FFF] rounded-lg text-white text-sm focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
                            placeholder="Your display name"
                          />
                        ) : (
                          <div className="w-full px-4 py-2.5 bg-[#1f2024] border border-[#383838] rounded-lg text-white text-sm">
                            {nameValue || getUserName()}
                          </div>
                        )}
                        <p className="text-xs text-gray-500 mt-2">This is your display name.</p>
                      </div>

                      <div>
                        <label className="block text-sm font-medium text-gray-300 mb-2">
                          Email
                        </label>
                        <div className="w-full px-4 py-2.5 bg-[#1f2024] border border-[#383838] rounded-lg text-gray-400 text-sm">
                          {getUserEmail()}
                        </div>
                        <p className="text-xs text-gray-500 mt-2">Email address cannot be changed.</p>
                      </div>
                    </div>
                  </div>

                  {/* Dashboard Refresh Frequency — pill/segmented selector */}
                  <div className="bg-[#26272B] border border-[#2d2f34] rounded-2xl p-4 mb-4">
                    <div><p className="text-sm font-medium !text-white text-[15px] mb-1">Dashboard Settings</p>
                    <p className="text-gray-600 mb-4 text-[13px]">Configure dashboard refresh behavior and manage dashboards.</p>
                    </div>
                    <div className="flex items-center gap-2 mb-0 border-t border-[#383838] pt-[12px]">
                      <label className="text-sm font-medium text-white text-[15px]">Auto Refresh</label>
                      <Info className="w-3.5 h-3.5 text-gray-500" />
                    </div>
                    <p className="mb-3 text-[13px] text-[#98989A]">
                      Frequency at which all dashboards refresh automatically.
                    </p>
                    <div className="relative flex items-center gap-1 bg-[#1f2024] rounded-xl w-[50%] border border-[#383838] p-1">
                      <style>{REFRESH_PILL_CSS}</style>
                      {loadingFrequency ? (
                        <span className="text-xs text-gray-500 px-3 py-1.5">Loading…</span>
                      ) : (
                        <>
                          <div
                            ref={refreshPillRef}
                            className="absolute top-1 bottom-1 rounded-lg bg-[#7B5FFF26] border border-[#7B5FFF] shadow-[0px_0px_4px_0px_#7B5FFF4D] pointer-events-none"
                          />
                          {refreshOptions.map((option) => {
                            const isActive = (pendingRefreshInterval ?? null) === (option.value ?? null);
                            const key = String(option.value ?? 'null');
                            return (
                              <button
                                key={key}
                                ref={(el) => { refreshButtonRefs.current[key] = el; }}
                                onClick={() => handleGlobalRefreshIntervalChange(option.value ?? null)}
                                className={`relative z-10 flex-1 font-medium px-3 py-1.5 rounded-lg text-[13px] click-tb transition-colors ease-out select-none !active:scale-100 ${
                                  isActive
                                    ? 'text-white'
                                    : 'text-gray-500 hover:text-gray-300'
                                }`}
                              >
                                {option.label}
                              </button>
                            );
                          })}
                        </>
                      )}
                    </div>
                   

                    {/* Manual Refresh — table layout */}
                    {dashboards.length > 0 && (
                      <div className="mt-3">
                        <div className="flex items-center justify-between mb-1">
                          <p className="text-sm font-medium !text-white text-[15px]">Manual Refresh</p>
                          <button
                            onClick={handleRefreshAllDashboards}
                            disabled={Object.values(refreshingDashboards).some(Boolean)}
                            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-[#6d28d9] text-[#a78bfa] hover:bg-[#6d28d9]/10 disabled:opacity-50 disabled:cursor-not-allowed text-xs font-medium transition-colors text-white text-[15px] border border-[#383838] refresh-btn"
                          >
                            <RefreshCw className="w-3 h-3" />
                            Refresh All
                          </button>
                        </div>
                        <p className="mb-3 text-[13px] text-[#98989A] -mt-2.5">Refresh dashboards manually to get the latest data</p>
                        <div className="rounded-xl overflow-hidden border border-[#2d2f34] bg-[#18181b]">
                          {/* Table header */}

                          <div className="grid items-center center-bar border-b border-[#2d2f34] bg-[#1e1e24] "
                            style={{ gridTemplateColumns: '490px auto auto' }}>
                            <div className="flex items-center gap-1 text-xs text-gray-500 text-[15px] !text-white">
                              Dashboard Name <ChevronsUpDown className="w-3 h-5" />
                            </div>
                            <div className="flex items-center justify-center gap-1 text-xs text-gray-500 text-[15px] !text-white">
                              Last Updated <ChevronsUpDown className="w-3 h-3" />
                            </div>
                            <span className="flex items-center justify-end mr-[60px] gap-1 text-xs text-gray-500 text-[15px] !text-white">Action</span>
                          </div>
                          {/* Table rows */}
                          <div className="max-h-[550px] overflow-y-auto custom-scroll">
                            {dashboards.map((dashboard, index) => {
                              const color = DASH_ICON_COLORS[index % DASH_ICON_COLORS.length];
                              const DashIcon = DASH_CARD_ICONS[index % DASH_CARD_ICONS.length];
                              const isRefreshing = refreshingDashboards[dashboard.id];
                              return (
                                <div
                                  key={dashboard.id}
                                  className="grid items-center center-bar border-t border-[#383838] bg-[#26272b] justify-between"
                                  style={{ gridTemplateColumns: '180px auto auto'  }}
                                >
                                  <div className="flex items-center gap-3 min-w-0 pr-4">
                                    <div className="w-9 h-9 rounded-xl flex items-center justify-center flex-shrink-0"
                                      style={{ background: `${color}22` }}>
                                      <DashIcon size={16} style={{ color }} />
                                    </div>
                                    <span className="text-sm text-white truncate">
                                      {dashboard.name}
                                      {selectedDashboardId === dashboard.id && (
                                        <span className="ml-2 text-[11px] text-[#8E51FF]">(Current)</span>
                                      )}
                                    </span>
                                  </div>
                                  <span className="text-xs text-gray-500 text-center text-[13px] text-[#68696C]">
                                    {formatTimeAgo(dashboard.updated_at || dashboard.created_at)}
                                  </span>
                                  <button
                                    onClick={() => handleRefreshDashboard(dashboard.id)}
                                    disabled={isRefreshing}
                                    className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-transparent border border-[#383838] text-gray-300 disabled:cursor-not-allowed text-xs font-medium transition-colors text-[15px] !text-white justify-center"
                                  >
                                    {isRefreshing ? (
                                      <div className="animate-spin rounded-full h-3 w-3 border-b-2 border-current" />
                                    ) : (
                                      <RefreshCw className="w-3 h-3" />
                                    )}
                                    Refresh
                                  </button>
                                </div>
                              );
                            })}
                          </div>
                        </div>
                      </div>
                    )}
                  </div>

                  {/* Email Notifications */}
                  <div className="bg-[#26272B] border border-[#2d2f34] rounded-2xl p-4">
                    <div className="flex items-center justify-between">
                    <label className="text-sm font-medium !text-white text-[15px] -mt-[18px] mb-1">
                      Email Notifications
                    </label>
                    {!isEditingNotificationEmail ? (
                          <button
                            type="button"
                            onClick={() => setIsEditingNotificationEmail(true)}
                            disabled={loadingEmailSettings}
                            className="flex items-center gap-2 edit-btn hover:bg-[#2d2f34] disabled:opacity-50 disabled:cursor-not-allowed"
                          >
                            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M10.1421 3.98825L11.0765 3.05374C11.5927 2.53763 12.4295 2.53763 12.9456 3.05374C13.4617 3.56985 13.4617 4.40664 12.9456 4.92275L12.0111 5.85726M10.1421 3.98825L4.65284 9.47752C3.95597 10.1744 3.60752 10.5228 3.37026 10.9474C3.133 11.372 2.89428 12.3746 2.66602 13.3333C3.62474 13.1051 4.62734 12.8663 5.05194 12.6291C5.47654 12.3918 5.82498 12.0434 6.52185 11.3465L12.0111 5.85726M10.1421 3.98825L12.0111 5.85726" stroke="white" strokeLinecap="round" strokeLinejoin="round"></path><path d="M7.33398 13.3333H11.334" stroke="white" strokeLinecap="round" strokeLinejoin="round"></path></svg>
                            Edit Recipients
                          </button>
                        ) : (
                          <div className="flex sm:self-start items-center gap-2">
                            <button
                              type="button"
                              onClick={handleSaveNotificationEmail}
                              disabled={isSavingNotificationEmail || loadingEmailSettings}
                              className="inline-flex py-2 px-5 h-auto rounded-xl items-center justify-center px-3 text-sm font-medium text-white bg-[#8E51FF] rounded-lg hover:bg-[#7c3aed] disabled:opacity-50 disabled:cursor-not-allowed"
                            >
                              {isSavingNotificationEmail ? 'Saving...' : 'Save'}
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setNotificationEmails(savedNotificationEmails);
                                setNewNotificationEmail('');
                                setEmailInputError('');
                                setIsEditingNotificationEmail(false);
                              }}
                              disabled={isSavingNotificationEmail}
                              className="inline-flex py-2 px-5 h-auto rounded-xl items-center justify-center px-3 text-sm font-medium text-gray-200 border border-[#383838] bg-[#1f2024] rounded-lg hover:bg-[#2d2f34] disabled:opacity-50 disabled:cursor-not-allowed"
                            >
                              Cancel
                            </button>
                          </div>
                        )}
                    </div>
                    <p className="mb-3 text-[13px] text-[#98989A] -mt-[18px]">Manage Recipients for important alerts and updates.</p>
                    
                        
                    <div className="space-y-3">
                      <div className="flex flex-col sm:flex-row sm:items-start gap-3 mb-0">
                        <div className="flex-1">
                          <div className="flex flex-wrap items-center gap-2 mb-3 min-h-[42px]">
                            {notificationEmails.map((email) => (
                              <span
                                key={email}
                                className="email-wrap"
                              >
                                {email}
                                {isEditingNotificationEmail && (
                                  <button
                                    type="button"
                                    onClick={() => handleRemoveNotificationEmail(email)}
                                    className="text-[#C4A7FF] hover:text-white"
                                    aria-label={`Remove ${email}`}
                                  >
                                    <X className="w-3 h-3" />
                                  </button>
                                )}
                              </span>
                            ))}

                            {isEditingNotificationEmail && notificationEmails.length < MAX_NOTIFICATION_EMAILS && (
                              <input
                                type="email"
                                value={newNotificationEmail}
                                onChange={(e) => {
                                  setNewNotificationEmail(e.target.value);
                                  setEmailInputError('');
                                }}
                                onKeyDown={handleNotificationEmailKeyDown}
                                disabled={loadingEmailSettings || isSavingNotificationEmail}
                                className="flex-1 min-w-[160px] email-input text-sm text-white bg-transparent placeholder:text-gray-500 focus:outline-none"
                                placeholder="Type email and press Enter or comma"
                              />
                            )}

                            {!isEditingNotificationEmail && notificationEmails.length === 0 && (
                              <span className="text-xs text-gray-500">No notification email set (falls back to account email)</span>
                            )}
                          </div>

                          {emailInputError && (
                            <p className="text-xs text-red-400 mt-1">{emailInputError}</p>
                          )}
                          {notificationEmails.length >= MAX_NOTIFICATION_EMAILS && isEditingNotificationEmail && (
                            <p className="text-xs text-gray-400 mt-1">Maximum of {MAX_NOTIFICATION_EMAILS} emails.</p>
                          )}
                        </div>
                        
                      </div>

                      <div className="bg-transparent border-0 rounded-none p-0 border-t border-[#383838] pt-[10px]">
                        <div className="flex items-start gap-2">
                          <Mail className="hidden w-4 h-4 text-[#C4A7FF] mt-0.5 flex-shrink-0" />
                          <div className="flex-1">

                            <div className="flex items-start gap-2 text-xs text-gray-500">
                              <Info className="w-3 h-3 mt-0.5 flex-shrink-0 text-gray-500" />
                              <p>
                                Delivery may be delayed due to provider throttling. Email notifications are sent when alerts are
                                triggered or resolved.
                              </p>
                            </div>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Generation Tab */}
            {activeTab === 'generation' && (
              <div>
                <h1 className="text-[32px] text-[#E9E9E9] mb-2">Generation</h1>
                <p className="text-sm text-gray-600 mb-8">
                  Generate dashboards and reports for your connections
                </p>
                
                {connections.length > 0 ? (
                  <div className="space-y-3">
                    {connections.map((connection) => (
                      <div 
                        key={connection.id} 
                        className="border border-[#383838] rounded-lg p-4"
                      >
                        <div className="flex items-center justify-between mb-3">
                          <div className="flex items-center gap-2">
                            <Database className="w-4 h-4 text-white" />
                            <div className="flex items-center gap-2">
                              <span className="text-sm font-medium text-white">{connection.connectionName}</span>
                            </div>
                            
                          </div>
                        </div>

                        <div className="flex gap-2">
                          <GenerateDefaultDashboardButton
                            connectionId={connection.id}
                            connectionName={connection.connectionName}
                            variant="minimal"
                            className="text-xs"
                          />
                          <GenerateDefaultReportButton
                            connectionId={connection.id}
                            connectionName={connection.connectionName}
                            variant="minimal"
                            className="text-xs"
                          />
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="border border-[#383838] rounded-lg p-8 text-center">
                    <Database className="w-8 h-8 text-gray-300 mx-auto mb-2" />
                    <p className="text-sm text-gray-600 mb-3">
                      No connections available
                    </p>
                    {!isTresUser && (
                      <button
                        onClick={() => setActiveTab('connections')}
                        className="text-sm text-[#C4A7FF] hover:text-white"
                      >
                        Go to Connections
                      </button>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* Alerts Tab */}
            {activeTab === 'alerts' && (
              <div>
                <div className="mb-6">
                  <h1 className="text-[32px] text-[#E9E9E9]">Alerts</h1>
                  <p className="text-sm text-gray-600 mt-1">
                    Manage your alerts and view their status.
                  </p>
                </div>
                <div className="-mx-8">
                  <AlertsPage />
                </div>
              </div>
            )}

            {/* Feedback Rules Tab */}
            {activeTab === 'feedback' && (
              <div>
                <div className="mb-6">
                  <h1 className="text-[32px] text-[#E9E9E9]">Feedback Rules</h1>
                  <p className="text-sm text-gray-600 mt-1">
                    View and manage AI correction rules learned from user feedback for each connection.
                  </p>
                </div>

                {/* Connection selector for feedback rules */}
                <div className="mb-4 flex flex-wrap items-center gap-3">
                  <label className="text-xs font-medium text-gray-300">
                    Connection
                  </label>
                  <select
                    className="text-sm border border-[#383838] rounded-md px-2 py-1 bg-[#1f2024] text-white focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
                    value={feedbackConnectionId || activeConnectionId || ''}
                    onChange={(e) => {
                      const value = e.target.value ? Number(e.target.value) : null;
                      setFeedbackConnectionId(value);
                      setFeedbackOffset(null);
                    }}
                  >
                    <option value="">
                      {activeConnectionId
                        ? 'Use active connection'
                        : 'Select a connection'}
                    </option>
                    {connections.map((conn) => (
                      <option key={conn.id} value={conn.id}>
                        {conn.connectionName || `Connection ${conn.id}`}
                      </option>
                    ))}
                  </select>
                  {isLoadingFeedbackRules || isFetchingFeedbackRules ? (
                    <span className="text-xs text-gray-500 flex items-center gap-1">
                      <RefreshCw className="w-3 h-3 animate-spin" />
                      Loading rules...
                    </span>
                  ) : null}
                </div>

                {/* Feedback rules table */}
                {!feedbackData || !feedbackData.feedback || feedbackData.feedback.length === 0 ? (
                  <div className="border border-dashed border-[#383838] rounded-lg p-6 text-center text-sm text-gray-400 bg-[#1f2024]">
                    No feedback rules found for this connection yet.
                  </div>
                ) : (
                  <div className="border border-[#383838] rounded-lg overflow-hidden bg-[#15161A]">
                    <table className="min-w-full divide-y divide-white/10">
                      <thead className="bg-[#1f2024]">
                        <tr>
                          <th className="px-3 py-2 text-left text-xs font-semibold text-gray-300">
                            User Comment
                          </th>
                          <th className="px-3 py-2 text-left text-xs font-semibold text-gray-300">
                            Distilled Rule Text
                          </th>
                          <th className="px-3 py-2 text-left text-xs font-semibold text-gray-300">
                            Active
                          </th>
                          <th className="px-3 py-2 text-left text-xs font-semibold text-gray-300">
                            Created Date
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-white/10 bg-[#15161A]">
                        {feedbackData.feedback.map((rule) => (
                          <tr key={rule.id}>
                            <td className="px-3 py-2 align-top">
                              <div className="text-xs text-gray-200 whitespace-pre-line">
                                {rule.user_comment || '—'}
                              </div>
                            </td>
                            <td className="px-3 py-2 align-top">
                              <div className="text-xs text-gray-200">
                                <textarea
                                  className="w-full border border-[#383838] bg-[#1f2024] rounded-md p-1 text-xs text-white resize-y min-h-[40px] focus:outline-none focus:ring-1 focus:ring-[#8E51FF]"
                                  defaultValue={rule.rule_text || ''}
                                  placeholder="WHEN ... (distilled rule)"
                                  disabled={isUpdatingFeedbackRule}
                                  onBlur={async (e) => {
                                    const nextText = e.target.value.trim() || null;
                                    if (nextText === (rule.rule_text || null)) {
                                      return;
                                    }
                                    try {
                                      await updateFeedbackRule({
                                        pointId: rule.id,
                                        rule_text: nextText,
                                      }).unwrap();
                                      await refetchFeedbackRules();
                                    } catch (err) {
                                      console.error('Failed to update feedback rule text', err);
                                    }
                                  }}
                                />
                              </div>
                            </td>
                            <td className="px-3 py-2 align-top">
                              <label className="inline-flex items-center gap-2 cursor-pointer">
                                <input
                                  type="checkbox"
                                  className="h-3 w-3 accent-[#8E51FF]"
                                  checked={rule.is_active}
                                  onChange={async (e) => {
                                    const nextActive = e.target.checked;
                                    try {
                                      await updateFeedbackRule({
                                        pointId: rule.id,
                                        is_active: nextActive,
                                      }).unwrap();
                                      await refetchFeedbackRules();
                                    } catch (err) {
                                      console.error('Failed to update feedback rule', err);
                                    }
                                  }}
                                  disabled={isUpdatingFeedbackRule}
                                />
                                <span className="text-[11px] text-gray-300">
                                  {rule.is_active ? 'Active' : 'Inactive'}
                                </span>
                              </label>
                            </td>
                            <td className="px-3 py-2 align-top">
                              <div className="text-[11px] text-gray-400">
                                {rule.created_at
                                  ? new Date(rule.created_at).toLocaleString()
                                  : '—'}
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                    {/* Simple pagination: show "More" if next_offset present */}
                    {feedbackData.next_offset && (
                      <div className="border-t border-[#383838] px-3 py-2 flex justify-end">
                        <button
                          type="button"
                          onClick={() => setFeedbackOffset(feedbackData.next_offset)}
                          className="text-xs text-[#C4A7FF] hover:text-white flex items-center gap-1"
                          disabled={isFetchingFeedbackRules}
                        >
                          {isFetchingFeedbackRules && (
                            <RefreshCw className="w-3 h-3 animate-spin" />
                          )}
                          <span>Load more</span>
                        </button>
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}


            {/* Connections Tab */}
            {!isTresUser && activeTab === 'connections' && (
              <div>
                {showConnectionForm ? (
                  <div>
                    <button
                      onClick={() => {
                        setShowConnectionForm(false);
                        setEditingConnection(null);
                      }}
                      className="flex items-center text-white hover:text-gray-300 mb-4 transition-colors"
                    >
                      <ArrowLeft className="w-4 h-4 mr-2" />
                      Back to Connections
                    </button>
                    <NewConnectionPage
                      onBack={(savedData) => {
                        setShowConnectionForm(false);
                        setEditingConnection(null);
                        // Optionally handle saved data
                      }}
                      editingConnection={editingConnection}
                      activeConnectionId={activeConnectionId}
                    />
                  </div>
                ) : (
                  <div className="space-y-10">
                    <ConnectionsSection
                      onNewConnection={() => {
                        setShowConnectionForm(true);
                        setEditingConnection(null);
                      }}
                      onEditConnection={(connection) => {
                        setShowConnectionForm(true);
                        setEditingConnection(connection);
                      }}
                      activeConnectionId={activeConnectionId}
                    />
                    <ConnectionGroupsSection
                      activeGroupId={activeGroupId}
                      onGroupSelect={(groupId) => {
                        // Same as chat dropdown: XOR source via MainLayout handleSelectGroup
                        if (typeof setActiveGroupId === 'function') {
                          setActiveGroupId(groupId);
                        }
                        navigate('/chat');
                      }}
                    />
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
export default SettingsPage;    