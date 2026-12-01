import React, { useMemo } from 'react';
import { Outlet, useNavigate, useLocation } from 'react-router-dom';
import { LayoutDashboard, Users, CreditCard, Brain, UserCheck, Sparkles, PackageOpen, ScrollText, MessageSquare, UploadCloud } from 'lucide-react';
import { useAuth } from '../contexts/AuthContext';
import '../styles/darkThemePurple.css';

const ALL_NAV_ITEMS = [
  { id: 'dashboard',      label: 'Dashboard',       icon: LayoutDashboard, path: '/adminoverview/dashboard',      adminOnly: true  },
  { id: 'members',        label: 'Members',          icon: Users,           path: '/adminoverview/members',        adminOnly: true  },
  { id: 'contributions',  label: 'Contributions',    icon: UserCheck,       path: '/adminoverview/contributions',  adminOnly: true  },
  { id: 'feedback',       label: 'Feedback',         icon: MessageSquare,   path: '/adminoverview/feedback',       adminOnly: true  },
  { id: 'pricing',        label: 'Pricing',          icon: CreditCard,      path: '/adminoverview/pricing',        adminOnly: true  },
  { id: 'training',       label: 'Training',         icon: Brain,           path: '/adminoverview/training',       adminOnly: false },
  { id: 'persona',        label: 'Persona',          icon: Sparkles,        path: '/adminoverview/persona',        adminOnly: true  },
  { id: 'onboarding',     label: 'Onboarding',       icon: UploadCloud,     path: '/adminoverview/onboarding',     adminOnly: true  },
  { id: 'migration',      label: 'Migration',        icon: PackageOpen,     path: '/adminoverview/migration',      adminOnly: true  },
  { id: 'audit-logs',    label: 'Audit Logs',       icon: ScrollText,      path: '/adminoverview/audit-logs',     adminOnly: true  },
];

const AdminOverviewLayout = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const { user } = useAuth();

  const isAdminOrSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => ['admin', 'superadmin'].includes(String(r || '').trim().toLowerCase()));
  }, [user]);

  const hasAdminPlayground = useMemo(() => {
    if (Array.isArray(user?.sidebar_permissions)) return user.sidebar_permissions.includes('admin_playground');
    try {
      const raw = localStorage.getItem('sidebar_permissions');
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) && parsed.includes('admin_playground');
    } catch { return false; }
  }, [user]);

  const navItems = useMemo(() => ALL_NAV_ITEMS.filter(({ id, adminOnly }) => {
    if (id === 'training') return hasAdminPlayground;
    return adminOnly && isAdminOrSuperadmin;
  }), [isAdminOrSuperadmin, hasAdminPlayground]);

  return (
    <div className="dark-theme-purple flex flex-col h-full" style={{ background: 'var(--primary-bg)' }}>
      {/* Horizontal Top Navbar */}
      <div
        className="flex-shrink-0 border-b sticky top-0 z-10"
        style={{ borderColor: 'var(--border-color)', background: 'var(--secondary-bg)' }}
      >
        <div className="flex items-center gap-1 px-6 h-12">
          {navItems.map(({ id, label, icon: Icon, path }) => {
            const active = location.pathname === path || location.pathname.startsWith(path + '/');
            return (
              <button
                key={id}
                onClick={() => navigate(path)}
                className="flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-md transition-all duration-150"
                style={{
                  color: active ? 'var(--accent-purple-light)' : 'var(--secondary-text)',
                  background: active ? 'var(--accent-purple-bg)' : 'transparent',
                  borderBottom: active ? '2px solid var(--accent-purple)' : '2px solid transparent',
                  borderRadius: '6px 6px 0 0',
                }}
                onMouseEnter={(e) => {
                  if (!active) e.currentTarget.style.color = 'var(--primary-text)';
                }}
                onMouseLeave={(e) => {
                  if (!active) e.currentTarget.style.color = 'var(--secondary-text)';
                }}
              >
                <Icon size={15} />
                {label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Page Content */}
      <div className="flex-1 overflow-y-auto min-h-0">
        <Outlet />
      </div>
    </div>
  );
};

export default AdminOverviewLayout;
