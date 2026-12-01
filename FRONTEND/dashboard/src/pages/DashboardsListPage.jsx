import React, { useState, useMemo, useRef, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Search, BarChart2, TrendingUp, Package, Users, Eye,
  LayoutDashboard, Plus, ChevronDown, Check, MoreVertical,
  Pin, PinOff, Share2, Trash2, ExternalLink, ArrowUpDown,
  Pencil, Download,
} from 'lucide-react';
import {
  useGetDashboardsQuery,
  useGetSharedDashboardsQuery,
  useCreateDashboardMutation,
  useDeleteDashboardMutation,
  usePinDashboardMutation,
  useUpdateDashboardMutation,
} from '../store/api/connectionsApi';
import { useAuth } from '../contexts/AuthContext';
import { getAuthHeader } from '../utils/tokenManager';
import { API_BASE_URL } from '../config/api';
import { showToast } from '../utils/toastUtils';
import ShareDashboardModal from '../components/ShareDashboardModal';
import '../styles/darkThemePurple.css';

import { EMPTY_ARRAY } from '../utils/emptyArray';

// ─── Constants ────────────────────────────────────────────────────────────────

const ICON_COLORS = ['#F97316', '#EC4899', '#8B5CF6', '#3B82F6', '#10B981', '#EAB308'];
const CARD_ICONS  = [BarChart2, TrendingUp, Package, Users, Eye, LayoutDashboard];

const SORT_OPTIONS = [
  { value: 'updated_at', label: 'Last Updated' },
  { value: 'created_at', label: 'Date Created' },
  { value: 'name',       label: 'Name (A–Z)' },
];

// ─── Helpers ──────────────────────────────────────────────────────────────────

function formatTimeAgo(iso) {
  if (!iso) return '—';
  const diff = Math.floor((Date.now() - new Date(iso)) / 1000);
  if (diff < 60)    return 'Just now';
  if (diff < 3600)  return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  const d = Math.floor(diff / 86400);
  return d === 1 ? 'Yesterday' : `${d}d ago`;
}

function formatDate(iso) {
  if (!iso) return '—';
  return new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

// ─── Row 3-dot menu ───────────────────────────────────────────────────────────

function RowMenu({ items }) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);

  useEffect(() => {
    if (!open) return;
    const handler = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open]);

  return (
    <div ref={ref} className="relative" onClick={(e) => e.stopPropagation()}>
      <button
        onClick={() => setOpen((v) => !v)}
        className="p-1.5 rounded-lg transition-colors"
        style={{ color: 'var(--muted-text)' }}
        onMouseEnter={(e) => (e.currentTarget.style.background = 'var(--hover-bg)')}
        onMouseLeave={(e) => (e.currentTarget.style.background = 'transparent')}
      >
        <MoreVertical size={15} />
      </button>

      {open && (
        <div
          className="absolute right-0 mt-1 w-44 rounded-xl overflow-hidden shadow-2xl z-50"
          style={{ background: 'var(--secondary-bg)', border: '1px solid var(--border-color)' }}
        >
          {items.map(({ label, icon: Icon, onClick, danger, disabled }) => (
            <button
              key={label}
              onClick={() => { if (!disabled) { onClick(); setOpen(false); } }}
              disabled={disabled}
              className="w-full flex items-center gap-2.5 px-3 py-2.5 text-xs text-left transition-colors disabled:opacity-40"
              style={{ color: danger ? '#f87171' : 'var(--secondary-text)' }}
              onMouseEnter={(e) => { if (!disabled) e.currentTarget.style.background = 'var(--hover-bg)'; }}
              onMouseLeave={(e) => (e.currentTarget.style.background = 'transparent')}
            >
              <Icon size={13} />
              {label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// ─── Shared modal shell ────────────────────────────────────────────────────────

function Modal({ onClose, children }) {
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center"
      style={{ background: 'rgba(0,0,0,0.6)' }}
      onClick={onClose}
    >
      <div
        className="rounded-2xl p-6 w-full max-w-sm shadow-2xl"
        style={{ background: 'var(--secondary-bg)', border: '1px solid var(--border-color)' }}
        onClick={(e) => e.stopPropagation()}
      >
        {children}
      </div>
    </div>
  );
}

// ─── Page ─────────────────────────────────────────────────────────────────────

export default function DashboardsListPage() {
  const navigate = useNavigate();
  const { user } = useAuth();

  const [search,        setSearch]        = useState('');
  const [sortBy,        setSortBy]        = useState('updated_at');
  const [sortOpen,      setSortOpen]      = useState(false);
  const [deleteTarget,  setDeleteTarget]  = useState(null);
  const [shareTarget,   setShareTarget]   = useState(null);
  const [renameTarget,  setRenameTarget]  = useState(null);
  const [renameName,    setRenameName]    = useState('');
  const [downloading,   setDownloading]   = useState(new Set());
  const renameInputRef = useRef(null);

  const { data: dashboardsData, isLoading } = useGetDashboardsQuery();
  const { data: sharedDashboards = EMPTY_ARRAY }     = useGetSharedDashboardsQuery();
  const [createDashboard,  { isLoading: isCreating }]  = useCreateDashboardMutation();
  const [deleteDashboard,  { isLoading: isDeleting }]  = useDeleteDashboardMutation();
  const [updateDashboard,  { isLoading: isRenaming }]  = useUpdateDashboardMutation();
  const [pinDashboard]                                  = usePinDashboardMutation();

  const ownedDashboards = dashboardsData?.dashboards ?? [];

  const allDashboards = useMemo(() => {
    const ids = new Set();
    const merged = [];
    [...ownedDashboards, ...sharedDashboards].forEach((d) => {
      if (!ids.has(d.id)) { ids.add(d.id); merged.push(d); }
    });
    return merged;
  }, [ownedDashboards, sharedDashboards]);

  const filtered = useMemo(() => {
    const term = search.trim().toLowerCase();
    let list = term
      ? allDashboards.filter((d) => (d.name || '').toLowerCase().includes(term))
      : allDashboards;
    return [...list].sort((a, b) => {
      if (sortBy === 'name') return (a.name || '').localeCompare(b.name || '');
      return new Date(b[sortBy] || b.updated_at || 0) - new Date(a[sortBy] || a.updated_at || 0);
    });
  }, [allDashboards, search, sortBy]);

  // Focus rename input when modal opens
  useEffect(() => {
    if (renameTarget) setTimeout(() => renameInputRef.current?.focus(), 50);
  }, [renameTarget]);

  const handleCreateNew = async () => {
    try {
      const result = await createDashboard({ name: 'New Dashboard' }).unwrap();
      if (result?.id) navigate(`/dashboard/${result.id}`);
    } catch (err) { console.error(err); }
  };

  const handleDeleteConfirm = async () => {
    if (!deleteTarget) return;
    try { await deleteDashboard(deleteTarget.id).unwrap(); setDeleteTarget(null); }
    catch (err) { console.error(err); }
  };

  const handleRenameConfirm = async () => {
    if (!renameTarget || !renameName.trim()) return;
    try {
      await updateDashboard({
        id: renameTarget.id,
        dashboard: {
          name: renameName.trim(),
          description: renameTarget.description || '',
          layout_config: renameTarget.layout_config,
          widgets: renameTarget.widgets || [],
        },
      }).unwrap();
      setRenameTarget(null);
    } catch (err) { console.error(err); }
  };

  const handleDownloadDashboard = async (dashboard) => {
    setDownloading((prev) => new Set(prev).add(dashboard.id));
    showToast('GENERIC_INFO', 'Preparing PDF download…');
    const slowTimer = setTimeout(() => showToast('GENERIC_INFO', 'Still preparing PDF…'), 2500);
    try {
      const response = await fetch(`${API_BASE_URL}/dashboards/${dashboard.id}/export/pdf`, {
        method: 'GET',
        headers: { ...getAuthHeader() },
      });
      if (!response.ok) throw new Error(`PDF export failed (${response.status})`);

      const blob = await response.blob();
      const url  = URL.createObjectURL(blob);
      const name = (dashboard.name || 'dashboard').replace(/[^a-z0-9]/gi, '_').toLowerCase();
      const a    = document.createElement('a');
      a.href     = url;
      a.download = `${name}-${dashboard.id}.pdf`;
      a.style.visibility = 'hidden';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      showToast('GENERIC_SUCCESS', 'PDF downloaded successfully');
    } catch (err) {
      console.error('PDF download error:', err);
      showToast('GENERIC_ERROR', 'Failed to download PDF. Please try again.');
    } finally {
      clearTimeout(slowTimer);
      setDownloading((prev) => { const s = new Set(prev); s.delete(dashboard.id); return s; });
    }
  };

  const currentSortLabel = SORT_OPTIONS.find((o) => o.value === sortBy)?.label ?? 'Sort';

  return (
    <div
      className="dark-theme-purple min-h-full p-6 sm:p-8"
      style={{ background: 'var(--primary-bg)', color: 'var(--primary-text)' }}
    >
      {/* Header */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-xl font-bold">All Dashboards</h1>
          <p className="text-sm mt-0.5" style={{ color: 'var(--muted-text)' }}>
            {allDashboards.length} dashboard{allDashboards.length !== 1 ? 's' : ''}
          </p>
        </div>
        <button
          onClick={handleCreateNew}
          disabled={isCreating}
          className="flex items-center gap-2 px-4 py-2 rounded-xl text-sm font-medium transition-opacity disabled:opacity-60"
          style={{ background: 'var(--accent-purple)', color: '#fff' }}
        >
          <Plus size={15} />
          Create Dashboard
        </button>
      </div>

      {/* Toolbar */}
      <div className="flex gap-3 mb-5">
        <div className="relative flex-1">
          <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2" style={{ color: 'var(--muted-text)' }} />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search dashboards..."
            className="w-full pl-9 pr-4 py-2 text-sm rounded-xl focus:outline-none"
            style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)' }}
          />
        </div>
        <div className="relative">
          <button
            onClick={() => setSortOpen((v) => !v)}
            className="flex items-center gap-2 px-3 py-2 text-sm rounded-xl whitespace-nowrap"
            style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--secondary-text)' }}
          >
            <ArrowUpDown size={14} />
            {currentSortLabel}
            <ChevronDown size={13} style={{ transform: sortOpen ? 'rotate(180deg)' : 'none', transition: 'transform 0.2s' }} />
          </button>
          {sortOpen && (
            <div className="absolute right-0 mt-1 w-44 rounded-xl overflow-hidden shadow-2xl z-50"
              style={{ background: 'var(--secondary-bg)', border: '1px solid var(--border-color)' }}>
              {SORT_OPTIONS.map((opt) => (
                <button
                  key={opt.value}
                  onClick={() => { setSortBy(opt.value); setSortOpen(false); }}
                  className="w-full flex items-center justify-between px-4 py-2.5 text-sm transition-colors"
                  style={{ color: 'var(--secondary-text)' }}
                  onMouseEnter={(e) => (e.currentTarget.style.background = 'var(--hover-bg)')}
                  onMouseLeave={(e) => (e.currentTarget.style.background = 'transparent')}
                >
                  {opt.label}
                  {sortBy === opt.value && <Check size={13} style={{ color: 'var(--accent-purple)' }} />}
                </button>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Content */}
      {isLoading ? (
        <div className="flex items-center justify-center py-24">
          <div className="w-7 h-7 border-2 border-t-transparent rounded-full animate-spin"
            style={{ borderColor: 'var(--accent-purple)', borderTopColor: 'transparent' }} />
        </div>
      ) : filtered.length === 0 ? (
        <div className="flex flex-col items-center justify-center py-24">
          <LayoutDashboard size={40} className="mb-3" style={{ color: 'var(--border-color)' }} />
          <p className="text-sm" style={{ color: 'var(--muted-text)' }}>
            {search ? 'No dashboards match your search' : 'No dashboards yet'}
          </p>
        </div>
      ) : (
        <div className="rounded-xl overflow-hidden" style={{ border: '1px solid var(--border-color)' }}>
          {/* Table head */}
          <div
            className="grid items-center px-4 py-2.5 text-xs font-semibold uppercase tracking-wide"
            style={{
              gridTemplateColumns: '2fr 120px 130px 130px 44px',
              background: 'var(--secondary-bg)',
              color: 'var(--muted-text)',
              borderBottom: '1px solid var(--border-color)',
            }}
          >
            <span>Name</span>
            <span>Type</span>
            <span>Created</span>
            <span>Updated</span>
            <span />
          </div>

          {/* Rows */}
          {filtered.map((dashboard, index) => {
            const color     = ICON_COLORS[index % ICON_COLORS.length];
            const Icon      = CARD_ICONS[index % CARD_ICONS.length];
            const isDefault = dashboard.is_default;

            return (
              <div
                key={dashboard.id}
                className="grid items-center px-4 py-3 cursor-pointer transition-colors"
                style={{ gridTemplateColumns: '2fr 120px 130px 130px 44px', borderBottom: '1px solid var(--border-color)' }}
                onClick={() => navigate(`/dashboard/${dashboard.id}`)}
                onMouseEnter={(e) => (e.currentTarget.style.background = 'var(--hover-bg)')}
                onMouseLeave={(e) => (e.currentTarget.style.background = 'transparent')}
              >
                {/* Name */}
                <div className="flex items-center gap-3 min-w-0 pr-4">
                  <div className="w-8 h-8 rounded-lg flex items-center justify-center flex-shrink-0"
                    style={{ background: `${color}22` }}>
                    <Icon size={15} style={{ color }} />
                  </div>
                  <span className="text-sm font-medium truncate">{dashboard.name || 'Untitled'}</span>
                </div>

                {/* Type badge */}
                <div>
                  <span className="text-[11px] font-semibold px-2 py-0.5 rounded-full"
                    style={isDefault
                      ? { background: 'rgba(142,81,255,0.15)', color: '#c4a7ff', border: '1px solid rgba(142,81,255,0.3)' }
                      : { background: 'rgba(16,185,129,0.15)', color: '#34d399',  border: '1px solid rgba(16,185,129,0.3)' }
                    }>
                    {isDefault ? 'Pre-built' : 'User-built'}
                  </span>
                </div>

                {/* Created */}
                <span className="text-xs" style={{ color: 'var(--secondary-text)' }}>
                  {formatDate(dashboard.created_at)}
                </span>

                {/* Updated */}
                <span className="text-xs" style={{ color: 'var(--secondary-text)' }}>
                  {formatTimeAgo(dashboard.updated_at || dashboard.created_at)}
                </span>

                {/* 3-dot menu */}
                <div className="flex justify-end">
                  <RowMenu items={[
                    { label: 'Open',   icon: ExternalLink, onClick: () => navigate(`/dashboard/${dashboard.id}`) },
                    { label: 'Rename', icon: Pencil,       onClick: () => { setRenameTarget(dashboard); setRenameName(dashboard.name || ''); } },
                    { label: downloading.has(dashboard.id) ? 'Downloading…' : 'Download PDF', icon: Download, disabled: downloading.has(dashboard.id), onClick: () => handleDownloadDashboard(dashboard) },
                    { label: 'Share PDF', icon: Share2,    onClick: () => setShareTarget(dashboard) },
                    { label: dashboard.is_pinned ? 'Unpin' : 'Pin', icon: dashboard.is_pinned ? PinOff : Pin, onClick: () => pinDashboard(dashboard.id) },
                    { label: 'Delete', icon: Trash2,       danger: true, onClick: () => setDeleteTarget(dashboard) },
                  ]} />
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Rename modal */}
      {renameTarget && (
        <Modal onClose={() => setRenameTarget(null)}>
          <h3 className="text-base font-semibold mb-4">Rename Dashboard</h3>
          <input
            ref={renameInputRef}
            type="text"
            value={renameName}
            onChange={(e) => setRenameName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') handleRenameConfirm();
              if (e.key === 'Escape') setRenameTarget(null);
            }}
            className="w-full px-3 py-2 text-sm rounded-xl mb-4 focus:outline-none"
            style={{ background: 'var(--card-bg)', border: '1px solid var(--border-color)', color: 'var(--primary-text)' }}
          />
          <div className="flex gap-2 justify-end">
            <button onClick={() => setRenameTarget(null)}
              className="px-4 py-2 rounded-xl text-sm"
              style={{ background: 'var(--card-bg)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
              Cancel
            </button>
            <button onClick={handleRenameConfirm} disabled={isRenaming || !renameName.trim()}
              className="px-4 py-2 rounded-xl text-sm font-medium disabled:opacity-60"
              style={{ background: 'var(--accent-purple)', color: '#fff' }}>
              {isRenaming ? 'Saving…' : 'Save'}
            </button>
          </div>
        </Modal>
      )}

      {/* Delete confirm */}
      {deleteTarget && (
        <Modal onClose={() => setDeleteTarget(null)}>
          <h3 className="text-base font-semibold mb-2">Delete Dashboard</h3>
          <p className="text-sm mb-5" style={{ color: 'var(--secondary-text)' }}>
            Are you sure you want to delete{' '}
            <strong style={{ color: 'var(--primary-text)' }}>{deleteTarget.name}</strong>?
            This cannot be undone.
          </p>
          <div className="flex gap-2 justify-end">
            <button onClick={() => setDeleteTarget(null)}
              className="px-4 py-2 rounded-xl text-sm"
              style={{ background: 'var(--card-bg)', color: 'var(--secondary-text)', border: '1px solid var(--border-color)' }}>
              Cancel
            </button>
            <button onClick={handleDeleteConfirm} disabled={isDeleting}
              className="px-4 py-2 rounded-xl text-sm font-medium disabled:opacity-60"
              style={{ background: '#ef4444', color: '#fff' }}>
              {isDeleting ? 'Deleting…' : 'Delete'}
            </button>
          </div>
        </Modal>
      )}

      {/* Share PDF modal */}
      <ShareDashboardModal
        isOpen={!!shareTarget}
        onClose={() => setShareTarget(null)}
        dashboard={shareTarget}
        user={user}
      />
    </div>
  );
}
