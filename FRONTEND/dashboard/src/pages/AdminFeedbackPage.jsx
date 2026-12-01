import React, { useMemo, useState } from 'react';
import { Building2, FileText, GraduationCap, MessageSquare } from 'lucide-react';
import { LearningQueue } from '../components/LearningQueue';
import { FeedbackQueue } from '../components/AdminOverviewDashboard';
import FeedbackConnectionSummaryPanel from '../components/FeedbackConnectionSummaryPanel';
import { useAuth } from '../contexts/AuthContext';
import '../styles/darkThemePurple.css';

const SECTIONS = [
  { key: 'business-logic', label: 'Business Logic', icon: GraduationCap },
  { key: 'data-feedback',  label: 'Data Feedback',  icon: MessageSquare },
  { key: 'connection-summary', label: 'Connection Summary', icon: FileText },
];

const AdminFeedbackPage = () => {
  const { user } = useAuth();
  const [activeSection, setActiveSection] = useState('business-logic');
  const [companyCode, setCompanyCode] = useState('');

  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
  }, [user]);

  return (
    <div className="dark-theme-purple p-6 min-h-full space-y-4" style={{ background: 'var(--primary-bg)' }}>
      <div className="flex-shrink-0">
        <h1 className="text-2xl font-semibold" style={{ color: 'var(--primary-text)' }}>Feedback</h1>
        <p className="text-sm mt-1" style={{ color: 'var(--secondary-text)' }}>
          Review business logic learnings and data feedback.
        </p>
      </div>

      <div className="flex gap-2 overflow-x-auto flex-shrink-0" style={{ borderBottom: '1px solid var(--border-color)' }}>
        {SECTIONS.map(({ key, label, icon: Icon }) => {
          const active = activeSection === key;
          return (
            <button
              key={key}
              onClick={() => setActiveSection(key)}
              className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium whitespace-nowrap transition-colors duration-150"
              style={{
                color: active ? 'var(--accent-purple-light)' : 'var(--secondary-text)',
                borderBottom: active ? '2px solid var(--accent-purple)' : '2px solid transparent',
              }}
            >
              <Icon className="w-4 h-4" />
              {label}
            </button>
          );
        })}
      </div>

      {activeSection === 'business-logic' && (
        <div className="space-y-4">
          {isSuperadmin && (
            <div className="rounded-xl p-4 flex items-center gap-3 flex-wrap"
              style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
              <Building2 size={15} style={{ color: 'var(--accent-purple-light)' }} />
              <span className="text-xs font-medium" style={{ color: 'var(--secondary-text)' }}>
                Company code
              </span>
              <input
                value={companyCode}
                onChange={(e) => setCompanyCode(e.target.value.trim())}
                placeholder="e.g. MAVEN"
                className="px-2.5 py-1.5 rounded-lg text-xs outline-none uppercase"
                style={{ background: 'var(--hover-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)', width: 160 }} />
              {!companyCode && (
                <span className="text-xs" style={{ color: 'var(--muted-text)' }}>
                  Enter a company code to scope the learning queue.
                </span>
              )}
            </div>
          )}

          {(!isSuperadmin || companyCode) ? (
            <LearningQueue companyCode={companyCode} refetchTrigger={0} />
          ) : null}
        </div>
      )}

      {activeSection === 'data-feedback' && (
        <FeedbackQueue refetchTrigger={0} />
      )}

      {activeSection === 'connection-summary' && (
        <div className="space-y-4">
          {isSuperadmin && (
            <div className="rounded-xl p-4 flex items-center gap-3 flex-wrap"
              style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)' }}>
              <Building2 size={15} style={{ color: 'var(--accent-purple-light)' }} />
              <span className="text-xs font-medium" style={{ color: 'var(--secondary-text)' }}>
                Company code
              </span>
              <input
                value={companyCode}
                onChange={(e) => setCompanyCode(e.target.value.trim())}
                placeholder="e.g. MAVEN"
                className="px-2.5 py-1.5 rounded-lg text-xs outline-none uppercase"
                style={{ background: 'var(--hover-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)', width: 160 }} />
              {!companyCode && (
                <span className="text-xs" style={{ color: 'var(--muted-text)' }}>
                  Optional — leave blank to use your scoped company; set to override as superadmin.
                </span>
              )}
            </div>
          )}
          <FeedbackConnectionSummaryPanel companyCode={companyCode} />
        </div>
      )}
    </div>
  );
};

export default AdminFeedbackPage;
