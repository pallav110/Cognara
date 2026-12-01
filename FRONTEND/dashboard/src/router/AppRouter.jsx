import React, { Suspense, useEffect } from 'react';
import { BrowserRouter, Routes, Route, Navigate, useLocation, useNavigate } from 'react-router-dom';
import CookieBanner from '../components/CookieBanner';
import { OnboardingProvider } from '../context/OnboardingContext';
import OnboardingModal from '../components/OnboardingModal';
import { useAuth } from '../contexts/AuthContext';
import ErrorBoundary from '../components/ErrorBoundary';
import { API_BASE_URL } from '../config/api';
// superadmin and setting pages for persona
import SuperadminIndustriesPage from '../pages/superadmin/SuperadminIndustryPage';
import SuperadminConfigPage from '../pages/superadmin/SuperadminConfigPage';
import AdminFeedbackPage from '../components/AdminFeedbackPage';
import AdminChatsPage from '../components/AdminChatsPage';
import WorkspaceNotFoundPage from '../components/WorkspaceNotFoundPage';

// Eagerly loaded (always needed on first render)
import LoginPage from '../components/LoginPage';
import MainLayout from './MainLayout';

// Lazy-loaded route components for code splitting
const DashboardPage = React.lazy(() => import('../components/DashboardPage'));
const ChatInterface = React.lazy(() => import('../components/ChatInterface'));
const ReportsPage = React.lazy(() => import('../components/ReportsPage'));
const ForecastPage = React.lazy(() => import('../components/ForecastPage'));
const AlertsPage = React.lazy(() => import('../components/AlertsPage'));
const SourcesPage = React.lazy(() => import('../components/SourcesPage'));
const SQLConsolePage = React.lazy(() => import('../components/SQLConsolePage'));
const SettingsPage = React.lazy(() => import('../components/SettingsPage'));
const NewConnectionPage = React.lazy(() => import('../components/NewConnectionPage'));
const ShopifyCallback = React.lazy(() => import('../components/ShopifyCallback'));
const MembersPage = React.lazy(() => import('../components/MembersPage'));
const TrainingPage = React.lazy(() => import('../components/TrainingPage'));
const PlansPage = React.lazy(() => import('../components/PlansPage'));
const FinalGraphPage = React.lazy(() => import('../components/FinalGraphPage'));
const FinalGraphFlowPage = React.lazy(() => import('../components/FinalGraphFlowPage'));
const AdminOverviewLayout = React.lazy(() => import('../components/AdminOverviewLayout'));
const AdminOverviewDashboard = React.lazy(() => import('../components/AdminOverviewDashboard'));
const KbInternalsPage        = React.lazy(() => import('../pages/KbInternalsPage'));
const QdrantPage             = React.lazy(() => import('../pages/QdrantPage'));
const RequestLogsPage        = React.lazy(() => import('../pages/RequestLogsPage'));
const PersonaPage            = React.lazy(() => import('../pages/PersonaPage'));
const OnboardingSourcesPage  = React.lazy(() => import('../pages/OnboardingSourcesPage'));
const KnowledgeMigrationPage = React.lazy(() => import('../pages/KnowledgeMigrationPage'));
const SystemArchPage         = React.lazy(() => import('../pages/SystemArchPage'));
const AdminContributionsPage = React.lazy(() => import('../pages/AdminContributionsPage'));
const AdminConsoleFeedbackPage = React.lazy(() => import('../pages/AdminFeedbackPage'));
const AdminAuditLogsPage = React.lazy(() => import('../pages/AdminAuditLogsPage'));
const SuperadminCompaniesPage = React.lazy(() => import('../components/SuperadminCompaniesPage'));
const DashboardsListPage = React.lazy(() => import('../pages/DashboardsListPage'));
const ReportsListPage = React.lazy(() => import('../pages/ReportsListPage'));
const SuperadminCompanyMembersPage = React.lazy(() => import('../components/SuperadminCompanyMembersPage'));
const SuperadminSubscriptionPage = React.lazy(() => import('../pages/superadmin/SuperadminSubscriptionPage'));
const SuperadminConnectionHealthPage = React.lazy(() => import('../pages/superadmin/SuperadminConnectionHealthPage'));
// const SuperadminSettingsPage = React.lazy(() => import('../components/SuperadminSettingsPage'));

// Forces admin/owner/superadmin users whose org hasn't finished the
// knowledge-onboarding step (`user.has_onboarded === false`) to the
// Admin Console onboarding tab until they click "Finish Setup" there.
const ONBOARDING_PATH = '/adminoverview/onboarding';
const OnboardingGate = ({ needsOnboarding }) => {
  const location = useLocation();
  const navigate = useNavigate();

  useEffect(() => {
    if (!needsOnboarding) return;
    if (!location.pathname.startsWith(ONBOARDING_PATH)) {
      navigate(ONBOARDING_PATH, { replace: true });
    }
  }, [needsOnboarding, location, navigate]);

  return null;
};

// Shared loading fallback for lazy-loaded routes
const RouteFallback = () => (
  <div className="min-h-screen bg-[#15161A] flex items-center justify-center">
    <div className="text-center">
      <div className="animate-spin rounded-full h-10 w-10 border-b-2 border-[#8586ef] mx-auto mb-3"></div>
      <p className="text-white/70 text-sm">Loading…</p>
    </div>
  </div>
);


const AppRouter = () => {
  const { isAuthenticated, isLoading, user } = useAuth();
  const [isResolvingWorkspace, setIsResolvingWorkspace] = React.useState(true);
  const [isWorkspaceFound, setIsWorkspaceFound] = React.useState(true);

  React.useEffect(() => {
    let isCancelled = false;

    const resolveWorkspace = async () => {
      if (isLoading || isAuthenticated) {
        if (!isCancelled) {
          setIsResolvingWorkspace(false);
          setIsWorkspaceFound(true);
        }
        return;
      }

      try {
        setIsResolvingWorkspace(true);

        const hostname = typeof window !== 'undefined' ? window.location.hostname : '';
        const hostParts = hostname.split('.');
        const isIpAddress = /^\d{1,3}(\.\d{1,3}){3}$/.test(hostname);
        const subdomain = hostname === 'localhost' || isIpAddress || hostParts.length < 3
          ? ''
          : hostParts[0];

        const searchParams = typeof window !== 'undefined'
          ? new URLSearchParams(window.location.search)
          : new URLSearchParams();
        const email = (searchParams.get('email') || '').trim();

        const queryParams = new URLSearchParams();
        if (email) queryParams.set('email', email);
        if (subdomain) queryParams.set('subdomain', subdomain);

        if (!queryParams.toString()) {
          const isLocalHost =
            hostname === 'localhost' ||
            hostname === '127.0.0.1' ||
            hostname === '::1';

          if (!isCancelled) {
            // In local dev, missing resolver params should not block the login page.
            setIsWorkspaceFound(isLocalHost ? true : false);
          }
          return;
        }

        const response = await fetch(`${API_BASE_URL}/auth/workspace/resolve?${queryParams.toString()}`);
        if (!response.ok) {
          if (!isCancelled) {
            setIsWorkspaceFound(true);
          }
          return;
        }

        const data = await response.json();
        if (!isCancelled) {
          setIsWorkspaceFound(Boolean(data?.found) || data?.environment === 'development');
        }
      } catch (error) {
        console.warn('Workspace resolution failed:', error);
        if (!isCancelled) {
          setIsWorkspaceFound(true);
        }
      } finally {
        if (!isCancelled) {
          setIsResolvingWorkspace(false);
        }
      }
    };

    resolveWorkspace();

    return () => {
      isCancelled = true;
    };
  }, [isLoading, isAuthenticated]);

  const isSuperadmin = React.useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
  }, [user]);

  const isAdmin = React.useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => String(r || '').trim().toLowerCase() === 'admin');
  }, [user]);

  const isOwner = React.useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => String(r || '').trim().toLowerCase() === 'owner');
  }, [user]);

  const hasAdminPlayground = React.useMemo(() => {
    if (Array.isArray(user?.sidebar_permissions)) {
      return user.sidebar_permissions.includes('admin_playground');
    }
    try {
      const raw = localStorage.getItem('sidebar_permissions');
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) && parsed.includes('admin_playground');
    } catch { return false; }
  }, [user]);

  const defaultAuthedPath = isSuperadmin ? '/dashboard' : '/chat';
  const needsOnboarding = (isAdmin || isSuperadmin || isOwner) && user?.has_onboarded === false;

  const SuperadminOnly = ({ children }) => {
    if (isSuperadmin) return children;
    return <Navigate to="/dashboard" replace />;
  };

  const AdminOnly = ({ children }) => {
    // Treat superadmin as admin for access purposes
    if (isAdmin || isSuperadmin) return children;
    return <Navigate to={defaultAuthedPath} replace />;
  };

  // Allows admins/superadmins/owners OR users with admin_playground sidebar permission
  const AdminOrPlaygroundOnly = ({ children }) => {
    if (isAdmin || isSuperadmin || isOwner || hasAdminPlayground) return children;
    return <Navigate to={defaultAuthedPath} replace />;
  };

  // Show loading state while checking authentication
  if (isLoading || (!isAuthenticated && isResolvingWorkspace)) {
    return (
      <div className="min-h-screen bg-[#15161A] flex items-center justify-center">
        <div className="text-center">
          <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-[#8586ef] mx-auto mb-4"></div>
          <p className="text-white/70">Loading...</p>
        </div>
      </div>
    );
  }

  // Show authentication page if not authenticated
  if (!isAuthenticated) {
    if (!isWorkspaceFound) {
      return (
        <BrowserRouter>
          <Routes>
            <Route path="*" element={<WorkspaceNotFoundPage />} />
          </Routes>
        </BrowserRouter>
      );
    }

    return (
      <BrowserRouter>
        <Suspense fallback={<RouteFallback />}>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/shopify/callback" element={<ShopifyCallback />} />
            <Route path="/system-arch" element={<ErrorBoundary><SystemArchPage /></ErrorBoundary>} />
            <Route path="*" element={<Navigate to="/login" replace />} />
          </Routes>
        </Suspense>
      </BrowserRouter>
    );
  }

  // Main app routes for authenticated users
  return (
    <BrowserRouter>
      <CookieBanner />
      <OnboardingProvider>
      <OnboardingModal />
      <OnboardingGate needsOnboarding={needsOnboarding} />
      <Suspense fallback={<RouteFallback />}>
        <Routes>
          <Route path="/" element={<MainLayout />}>
            <Route index element={<Navigate to={defaultAuthedPath} replace />} />
            <Route path="dashboard" element={<ErrorBoundary><DashboardPage /></ErrorBoundary>} />
            <Route path="onboarding" element={<Navigate to={ONBOARDING_PATH} replace />} />
            <Route path="dashboard/:dashboardId" element={<ErrorBoundary><DashboardPage /></ErrorBoundary>} />
            <Route path="chat" element={<ErrorBoundary><ChatInterface /></ErrorBoundary>} />
            <Route path="chat/:sessionId" element={<ErrorBoundary><ChatInterface /></ErrorBoundary>} />
            <Route path="reports" element={<ErrorBoundary><ReportsPage /></ErrorBoundary>} />
            <Route path="reports/:reportId" element={<ErrorBoundary><ReportsPage /></ErrorBoundary>} />
            <Route path="dashboards/all" element={<ErrorBoundary><DashboardsListPage /></ErrorBoundary>} />
            <Route path="reports/all" element={<ErrorBoundary><ReportsListPage /></ErrorBoundary>} />
            <Route path="forecast" element={<ErrorBoundary><ForecastPage /></ErrorBoundary>} />
            <Route path="alerts" element={<ErrorBoundary><AlertsPage /></ErrorBoundary>} />
            <Route path="sources" element={<ErrorBoundary><SourcesPage /></ErrorBoundary>} />
            <Route path="sql" element={<ErrorBoundary><SQLConsolePage /></ErrorBoundary>} />
            <Route path="new-connection" element={<ErrorBoundary><NewConnectionPage /></ErrorBoundary>} />
            <Route path="new-connection/:connectionId" element={<ErrorBoundary><NewConnectionPage /></ErrorBoundary>} />
            <Route path="settings" element={<ErrorBoundary><SettingsPage /></ErrorBoundary>} />
            <Route path="members" element={<ErrorBoundary><MembersPage /></ErrorBoundary>} />
            <Route
              path="training"
              element={
                <AdminOnly>
                  <ErrorBoundary><TrainingPage /></ErrorBoundary>
                </AdminOnly>
              }
            />
            <Route
              path="plans"
              element={
                <AdminOnly>
                  <ErrorBoundary><PlansPage /></ErrorBoundary>
                </AdminOnly>
              }
            />
            <Route
              path="graph-network-flow"
              element={<ErrorBoundary><FinalGraphFlowPage /></ErrorBoundary>}
            />
            {/* ── Admin Overview (nested sub-routes) ── */}
            <Route
              path="adminoverview"
              element={
                <AdminOrPlaygroundOnly>
                  <ErrorBoundary><AdminOverviewLayout /></ErrorBoundary>
                </AdminOrPlaygroundOnly>
              }
            >
              <Route index element={<Navigate to={isAdmin || isSuperadmin ? 'dashboard' : 'training'} replace />} />
              <Route path="dashboard"      element={<ErrorBoundary><AdminOverviewDashboard /></ErrorBoundary>} />
              <Route path="members"        element={<ErrorBoundary><MembersPage /></ErrorBoundary>} />
              <Route path="contributions"  element={<ErrorBoundary><AdminContributionsPage /></ErrorBoundary>} />
              <Route path="feedback"       element={<ErrorBoundary><AdminConsoleFeedbackPage /></ErrorBoundary>} />
              <Route path="feedback-queue" element={<Navigate to="/adminoverview/feedback" replace />} />
              <Route path="learning-queue" element={<Navigate to="/adminoverview/feedback" replace />} />
              <Route path="pricing"        element={<ErrorBoundary><PlansPage /></ErrorBoundary>} />
              <Route path="training"       element={<ErrorBoundary><TrainingPage /></ErrorBoundary>} />
              <Route path="persona"        element={<ErrorBoundary><PersonaPage /></ErrorBoundary>} />
              <Route path="onboarding"     element={<AdminOnly><ErrorBoundary><OnboardingSourcesPage /></ErrorBoundary></AdminOnly>} />
              <Route path="migration"      element={<AdminOnly><ErrorBoundary><KnowledgeMigrationPage /></ErrorBoundary></AdminOnly>} />
              <Route path="audit-logs"    element={<AdminOnly><ErrorBoundary><AdminAuditLogsPage /></ErrorBoundary></AdminOnly>} />
            </Route>

            <Route
            path="adminFeedback"
            element={
              <AdminOnly>
                <AdminFeedbackPage />
              </AdminOnly>
            }
          />
          <Route
            path="adminChats"
            element={
              <AdminOnly>
                <AdminChatsPage />
              </AdminOnly>
            }
          />
          <Route
              path="superadmin/companies"
              element={
                <SuperadminOnly>
                  <SuperadminCompaniesPage />
                </SuperadminOnly>
              }
            />
            <Route
              path="superadmin/companies/:companyCode/members"
              element={
                <SuperadminOnly>
                  <SuperadminCompanyMembersPage />
                </SuperadminOnly>
              }
            />
            <Route
            path="superadmin/industries"
            element={
              <SuperadminOnly>
                <SuperadminIndustriesPage />
              </SuperadminOnly>
            }
          />
          <Route
            path="superadmin/config"
            element={
              <SuperadminOnly>
                <SuperadminConfigPage />
              </SuperadminOnly>
            }
          />
          <Route
            path="superadmin/subscriptions"
            element={
              <SuperadminOnly>
                <SuperadminSubscriptionPage />
              </SuperadminOnly>
            }
          />
          <Route
            path="superadmin/connection-health"
            element={
              <SuperadminOnly>
                <SuperadminConnectionHealthPage />
              </SuperadminOnly>
            }
          />
          <Route path="shopify/callback" element={<ShopifyCallback />} />
          </Route>

          {/* ── Network graph — full window, no app chrome ── */}
          <Route
            path="/graph-network"
            element={
              <ErrorBoundary>
                <div className="h-screen w-screen overflow-hidden bg-[#0f1116]">
                  <FinalGraphPage />
                </div>
              </ErrorBoundary>
            }
          />

          {/* ── Internal dev tool — no nav chrome, admin only ── */}
          <Route
            path="/kb-internals"
            element={
              <AdminOnly>
                <ErrorBoundary><KbInternalsPage /></ErrorBoundary>
              </AdminOnly>
            }
          />

          <Route
            path="/document-intelligence"
            element={<Navigate to="/new-connection" replace />}
          />

          <Route
            path="/qdrant"
            element={
              <AdminOnly>
                <ErrorBoundary><QdrantPage /></ErrorBoundary>
              </AdminOnly>
            }
          />

          <Route
            path="/request-logs"
            element={
              <AdminOnly>
                <ErrorBoundary><RequestLogsPage /></ErrorBoundary>
              </AdminOnly>
            }
          />

          <Route
            path="/system-arch"
            element={<ErrorBoundary><SystemArchPage /></ErrorBoundary>}
          />

          <Route path="/login" element={<Navigate to={defaultAuthedPath} replace />} />
          <Route path="*" element={<Navigate to={defaultAuthedPath} replace />} />
        </Routes>
      </Suspense>
      </OnboardingProvider>
    </BrowserRouter>
  );
};

export default AppRouter;
