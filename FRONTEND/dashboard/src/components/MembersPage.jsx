import React, { useEffect, useMemo, useState, useRef } from 'react';
import {
  Shield, ChevronDown, ChevronLeft, ChevronRight, X, Check, Plus, Pencil,
  UserRoundCog, UserLock, Search, Download, Send,
  Users, UserX, ClipboardCopy,
} from 'lucide-react';
import { useAuth } from '../contexts/AuthContext';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson, authenticatedFetch } from '../utils/authenticatedFetch';
import '../styles/darkThemePurple.css';

const normalizeRole = (r) => String(r || '').trim().toLowerCase();

const canManageMembersFromRoles = (roles) => {
  if (!Array.isArray(roles)) return false;
  const set = new Set(roles.map(normalizeRole));
  return set.has('admin') || set.has('owner');
};

// ── Toggle switch ────────────────────────────────────────────────────────────
const Toggle = ({ checked, onChange, disabled }) => (
  <button
    type="button"
    onClick={() => !disabled && onChange(!checked)}
    disabled={disabled}
    className={`relative inline-flex h-6 w-11 flex-shrink-0 items-center rounded-full transition-colors focus:outline-none ${checked ? 'bg-[#8E51FF]' : 'bg-gray-600'
      } ${disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'}`}
  >
    <span
      className={`inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform ${checked ? 'translate-x-6' : 'translate-x-1'
        }`}
    />
  </button>
);

// ── Role badge style helper ──────────────────────────────────────────────────
const roleBadgeClass = (role) => {
  const r = normalizeRole(role);
  if (r === 'admin' || r === 'editor') {
    return 'border border-[#4ECDC4] text-[#4ECDC4]';
  }
  return 'border border-gray-600 text-gray-400';
};

// ── Status badge helper ──────────────────────────────────────────────────────
const statusInfo = (member) => {
  const s = member.status || (member.is_active === 0 ? 'inactive' : 'active');
  if (s === 'active') return { label: 'Active', cls: 'bg-green-900/30 border border-green-700/50 text-green-400' };
  if (s === 'inactive') return { label: 'Inactive', cls: 'bg-gray-700/50 border border-gray-600/60 text-gray-300' };
  if (s === 'invited') return { label: 'Invited', cls: 'bg-amber-900/30 border border-amber-700/50 text-amber-400' };
  return { label: 'Active', cls: 'bg-green-900/30 border border-green-700/50 text-green-400' };
};

// ── Permissions Modal ────────────────────────────────────────────────────────
const PERMISSION_OPTIONS_LIMIT = 10;

const PermissionsModal = ({
  isOpen, onClose, selectedDashboards, onSelectDashboards,
  selectedRoles, editSelectedRoles, memberId,
  sidebarOptions = [], selectedSidebarPermissions = [],
  onSelectSidebarPermissions, sidebarOptionsLoading = false,
  sidebarOptionsError = '', canGiveFeedback, onChangeCanGiveFeedback,
}) => {
  const [activeTab, setActiveTab] = useState('sidebar');
  const [dashboards, setDashboards] = useState([]);
  const [isLoading, setIsLoading] = useState(false);
  const [localSelected, setLocalSelected] = useState(selectedDashboards || {});
  const [loadingMore, setLoadingMore] = useState(false);
  const [nextCursor, setNextCursor] = useState(null);
  const [hasMore, setHasMore] = useState(false);
  const [total, setTotal] = useState(0);
  const scrollContainerRef = useRef(null);
  const [localSidebarPerms, setLocalSidebarPerms] = useState(
    Array.isArray(selectedSidebarPermissions) ? selectedSidebarPermissions : []
  );
  const roles = Array.isArray(selectedRoles) ? selectedRoles : [];

  useEffect(() => {
    if (!isOpen) return;
    let isMounted = true;
    setDashboards([]);
    setNextCursor(null);
    setHasMore(false);
    const fetchFirst = async () => {
      try {
        setIsLoading(true);
        const params = new URLSearchParams({ cursor: '0', limit: String(PERMISSION_OPTIONS_LIMIT) });
        if (roles.length > 0) params.set('roles', roles.join(','));
        if (memberId) params.set('member_id', String(memberId));
        const data = await authenticatedFetchJson(`${API_BASE_URL}/admin/dashboards/permission-options?${params}`, { method: 'GET' });
        if (!isMounted) return;
        const arr = Array.isArray(data?.dashboards) ? data.dashboards : [];
        setDashboards(arr);
        setLocalSelected(() => {
          const initial = {};
          arr.forEach((d) => {
            const perm = (d.current_permission || '').toLowerCase();
            if (perm === 'read') initial[d.id] = ['read'];
            else if (perm === 'edit') initial[d.id] = ['read', 'edit'];
            else if (perm === 'delete') initial[d.id] = ['read', 'edit', 'delete'];
          });
          if (selectedDashboards && typeof selectedDashboards === 'object') {
            Object.entries(selectedDashboards).forEach(([id, perms]) => { initial[id] = perms || []; });
          }
          return initial;
        });
        setNextCursor(data?.next_cursor ?? null);
        setHasMore(Boolean(data?.has_more));
        setTotal(typeof data?.total === 'number' ? data.total : 0);
      } catch (err) {
        if (!isMounted) return;
        setDashboards([]);
      } finally {
        if (isMounted) setIsLoading(false);
      }
    };
    fetchFirst();
    setLocalSidebarPerms(Array.isArray(selectedSidebarPermissions) ? selectedSidebarPermissions : []);
    return () => { isMounted = false; };
  }, [isOpen, memberId, selectedSidebarPermissions]);

  const loadMore = async () => {
    if (loadingMore || !hasMore || nextCursor == null) return;
    let isMounted = true;
    setLoadingMore(true);
    try {
      const params = new URLSearchParams({ cursor: String(nextCursor), limit: String(PERMISSION_OPTIONS_LIMIT) });
      if (roles.length > 0) params.set('roles', roles.join(','));
      if (memberId) params.set('member_id', String(memberId));
      const data = await authenticatedFetchJson(`${API_BASE_URL}/admin/dashboards/permission-options?${params}`, { method: 'GET' });
      if (!isMounted) return;
      const nextBatch = Array.isArray(data?.dashboards) ? data.dashboards : [];
      setDashboards((prev) => [...prev, ...nextBatch]);
      setLocalSelected((prev) => {
        const next = { ...(prev || {}) };
        nextBatch.forEach((d) => {
          if (next[d.id]) return;
          const perm = (d.current_permission || '').toLowerCase();
          if (perm === 'read') next[d.id] = ['read'];
          else if (perm === 'edit') next[d.id] = ['read', 'edit'];
          else if (perm === 'delete') next[d.id] = ['read', 'edit', 'delete'];
        });
        return next;
      });
      setNextCursor(data?.next_cursor ?? null);
      setHasMore(Boolean(data?.has_more));
    } catch (err) {
      // ignore
    } finally {
      if (isMounted) setLoadingMore(false);
    }
  };

  const handleScroll = () => {
    const el = scrollContainerRef.current;
    if (!el || loadingMore || !hasMore) return;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 80) loadMore();
  };

  const togglePermission = (dashboardId, permission) => {
    setLocalSelected((prev) => {
      const newState = { ...prev };
      const currentPerms = newState[dashboardId] || [];
      newState[dashboardId] = currentPerms.includes(permission)
        ? currentPerms.filter((p) => p !== permission)
        : [...currentPerms, permission];
      return newState;
    });
  };

  const hasPermission = (dashboardId, permission) => (localSelected[dashboardId] || []).includes(permission);

  const toggleSidebarPermission = (key) => {
    setLocalSidebarPerms((prev) => prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]);
  };

  const handleSave = () => {
    onSelectDashboards(localSelected);
    if (onSelectSidebarPermissions) onSelectSidebarPermissions(localSidebarPerms);
    onClose();
  };

  const handleSelectAll = (permission) => {
    const allSelected = dashboards.every((d) => hasPermission(d.id, permission));
    setLocalSelected((prev) => {
      const newState = { ...prev };
      dashboards.forEach((d) => {
        const cur = newState[d.id] || [];
        newState[d.id] = allSelected
          ? cur.filter((p) => p !== permission)
          : cur.includes(permission) ? cur : [...cur, permission];
      });
      return newState;
    });
  };

  const getTotalSelectedCount = () => Object.values(localSelected).reduce((sum, p) => sum + p.length, 0);

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-transparent backdrop-blur-sm">
      <div className="dark-theme-purple bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[80vh] flex flex-col">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-200">
          <h2 className="text-lg font-semibold text-gray-900">Select Dashboard Permissions</h2>
          <button onClick={onClose} className="text-gray-400 hover:text-gray-600 transition-colors"><X className="w-5 h-5" /></button>
        </div>
        <div className="px-6 pt-3 border-b border-gray-100 flex gap-4">
          {['sidebar', 'dashboard'].map((tab) => (
            <button key={tab} type="button" onClick={() => setActiveTab(tab)}
              className={`pb-2 text-sm font-medium border-b-2 capitalize transition-colors ${activeTab === tab ? 'border-[#8E51FF] text-[#8E51FF]' : 'border-transparent text-gray-500 hover:text-gray-700'}`}>
              {tab === 'sidebar' ? 'Sidebar options' : 'Dashboard options'}
            </button>
          ))}
        </div>
        <div ref={scrollContainerRef} onScroll={handleScroll} className="flex-1 overflow-y-auto px-6 py-4">
          {activeTab === 'sidebar' && (
            <div className="mb-6">
              <h3 className="text-sm font-semibold text-gray-900 mb-2">Sidebar Access</h3>
              {sidebarOptionsError && <div className="mb-2 text-xs text-red-600 bg-red-50 border border-red-200 rounded px-2 py-1">{sidebarOptionsError}</div>}
              {sidebarOptionsLoading ? (
                <div className="text-xs text-gray-500">Loading sidebar options...</div>
              ) : sidebarOptions.length > 0 ? (
                <div className="flex flex-col gap-2">
                  {sidebarOptions.map(({ key, label }) => (
                    <label key={key} className="flex items-start gap-3 px-3 py-2 rounded border border-gray-200 text-xs text-gray-700 cursor-pointer hover:bg-gray-50">
                      <div className="pt-0.5">
                        <input type="checkbox" className="w-3 h-3 text-[#8E51FF] border-gray-300 rounded"
                          checked={localSidebarPerms.includes(key)} onChange={() => toggleSidebarPermission(key)} />
                      </div>
                      <div className="flex flex-col">
                        <span className="text-xs font-medium text-gray-800">{label}</span>
                        <span className="text-[11px] text-gray-500 mt-0.5">Controls whether this member can see and open the &quot;{label}&quot; section in the sidebar.</span>
                      </div>
                    </label>
                  ))}
                </div>
              ) : (
                <div className="text-xs text-gray-500">No sidebar sections available. Members will inherit default access.</div>
              )}
              {typeof canGiveFeedback === 'boolean' && typeof onChangeCanGiveFeedback === 'function' && (
                <label className="mt-4 flex items-center gap-2 text-xs text-gray-700">
                  <input type="checkbox" checked={canGiveFeedback} onChange={(e) => onChangeCanGiveFeedback(e.target.checked)}
                    className="w-4 h-4 text-[#8E51FF] border-gray-300 rounded focus:ring-[#8E51FF]" />
                  <span>Can give AI feedback</span>
                </label>
              )}
            </div>
          )}
          {activeTab === 'dashboard' && (
            <>
              {isLoading ? (
                <div className="text-sm text-gray-500 py-8 text-center">Loading dashboards...</div>
              ) : dashboards.length === 0 ? (
                <div className="text-sm text-gray-500 py-8 text-center">No dashboards available</div>
              ) : (
                <>
                  <div className="mb-4 flex items-center gap-4">
                    <span className="text-sm text-gray-600 font-medium">Select all:</span>
                    <div className="flex gap-3">
                      {['read', 'edit', 'delete'].map((p) => (
                        <button key={p} onClick={() => handleSelectAll(p)} className="text-sm text-[#8E51FF] hover:text-[#7a16d6] font-medium capitalize">{p}</button>
                      ))}
                    </div>
                    {total > 0 && <span className="text-xs text-gray-400">{dashboards.length} of {total} loaded</span>}
                  </div>
                  <div className="space-y-3">
                    {dashboards.map((dashboard) => {
                      const dashboardPerms = localSelected[dashboard.id] || [];
                      const hasAny = dashboardPerms.length > 0;
                      return (
                        <div key={dashboard.id} className={`p-4 rounded-md border transition-colors ${hasAny ? 'border-[#8E51FF] bg-purple-50' : 'border-gray-200 hover:border-gray-300 hover:bg-gray-50'}`}>
                          <div className="flex items-start gap-3 mb-3">
                            <div className="flex-1 min-w-0">
                              <div className="text-sm font-medium text-gray-900">{dashboard.name || `Dashboard ${dashboard.id}`}</div>
                              {dashboard.description && <div className="text-xs text-gray-500 mt-1">{dashboard.description}</div>}
                            </div>
                          </div>
                          <div className="flex items-center gap-6 pl-1">
                            {['read', 'edit', 'delete'].map((perm) => (
                              <div key={perm} onClick={(e) => { e.stopPropagation(); togglePermission(dashboard.id, perm); }} className="flex items-center gap-2 cursor-pointer">
                                <div className={`flex-shrink-0 w-4 h-4 rounded border-2 flex items-center justify-center transition-colors ${hasPermission(dashboard.id, perm) ? 'border-[#8E51FF] bg-[#8E51FF]' : 'border-gray-300 bg-white hover:border-gray-400'}`}>
                                  {hasPermission(dashboard.id, perm) && <Check className="w-2.5 h-2.5 text-white" />}
                                </div>
                                <span className="text-sm text-gray-700 capitalize">{perm}</span>
                              </div>
                            ))}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                  {hasMore && (
                    <div className="py-4 text-center">
                      {loadingMore ? <span className="text-sm text-gray-500">Loading more...</span> : <span className="text-sm text-gray-400">Scroll for more</span>}
                    </div>
                  )}
                </>
              )}
            </>
          )}
        </div>
        <div className="flex items-center justify-end gap-3 px-6 py-4 border-t border-gray-200">
          <button onClick={onClose} className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 transition-colors">Cancel</button>
          <button onClick={handleSave} className="px-4 py-2 text-sm font-medium text-white bg-[#8E51FF] rounded-md hover:opacity-80 transition-colors">
            Save ({getTotalSelectedCount()} permission{getTotalSelectedCount() !== 1 ? 's' : ''} selected)
          </button>
        </div>
      </div>
    </div>
  );
};

// ── Dashboard Permissions View Modal ─────────────────────────────────────────
const DashboardPermissionsModal = ({ member, onClose }) => {
  const perms = member?.dashboard_permissions || [];
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-transparent backdrop-blur-sm">
      <div className="dark-theme-purple bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[80vh] flex flex-col">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-200">
          <h2 className="text-lg font-semibold text-gray-900">Dashboard Permissions</h2>
          <button onClick={onClose} className="text-gray-400 hover:text-gray-600 transition-colors"><X className="w-5 h-5" /></button>
        </div>
        <div className="px-6 py-4">
          {perms.length > 0 ? (
            <ul className="space-y-2">
              {perms.map((perm) => (
                <li key={perm.dashboard_id} className="flex justify-between text-sm py-1">
                  <span className="text-gray-700">{perm.dashboard_name}</span>
                  <span className="font-medium capitalize">{perm.permission}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-gray-500">No dashboard permissions found</p>
          )}
        </div>
      </div>
    </div>
  );
};

// ── Roles Dropdown (reusable for add + edit) ──────────────────────────────────
const RolesDropdown = ({
  selectedRoles, onToggleRole, availableRoles, rolesLoading, rolesError,
  roleSearchInput, onSearchChange, onCreateRole, creatingRole, isValidNewRoleName,
}) => {
  const searchLower = roleSearchInput.trim().toLowerCase();
  const filtered = searchLower ? availableRoles.filter((r) => r.name.toLowerCase().includes(searchLower)) : availableRoles;
  const canCreate = roleSearchInput.trim().length >= 2 && isValidNewRoleName(roleSearchInput) &&
    !availableRoles.some((r) => normalizeRole(r.name) === normalizeRole(roleSearchInput.trim()));

  return (
    <div className="absolute z-10 w-full mt-1 bg-white border border-gray-200 rounded-md shadow-lg max-h-72 overflow-hidden flex flex-col">
      <div className="p-2 border-b border-gray-100">
        <input type="text" placeholder="Search or create role" value={roleSearchInput}
          onChange={(e) => onSearchChange(e.target.value)}
          className="w-full border border-gray-300 rounded-md px-3 py-1.5 text-sm" autoFocus />
      </div>
      {rolesError && <div className="px-3 py-2 text-sm text-red-600 bg-red-50">{rolesError}</div>}
      <div className="overflow-y-auto max-h-48">
        {rolesLoading ? (
          <div className="px-3 py-4 text-sm text-gray-500 text-center">Loading roles…</div>
        ) : (
          <>
            {filtered.map((role) => {
              const isSelected = selectedRoles.includes(role.name);
              return (
                <div key={role.name} onClick={() => onToggleRole(role.name)}
                  className="flex items-center gap-2 px-3 py-2 hover:bg-gray-50 cursor-pointer transition-colors">
                  <div className={`flex-shrink-0 w-4 h-4 rounded border-2 flex items-center justify-center ${isSelected ? 'border-[#8E51FF] bg-[#8E51FF]' : 'border-gray-300 bg-white'}`}>
                    {isSelected && <Check className="w-2.5 h-2.5 text-white" />}
                  </div>
                  <span className="text-sm text-gray-700 capitalize">{role.name}</span>
                  {role.is_system && <span className="text-xs text-gray-400">default</span>}
                  {typeof role.member_count === 'number' && <span className="text-xs text-gray-400 ml-auto">{role.member_count}</span>}
                </div>
              );
            })}
            {canCreate && (
              <button type="button" onClick={() => onCreateRole(roleSearchInput)} disabled={creatingRole}
                className="w-full flex items-center gap-2 px-3 py-2 hover:bg-purple-50 cursor-pointer transition-colors text-left border-t border-gray-100 text-[#8E51FF] font-medium disabled:opacity-50">
                <Plus className="w-4 h-4" />
                Create role &quot;{roleSearchInput.trim()}&quot;{creatingRole && '…'}
              </button>
            )}
            {!rolesLoading && availableRoles.length === 0 && !canCreate && (
              <div className="px-3 py-4 text-sm text-gray-500 text-center">No roles yet. Type a name to create one.</div>
            )}
          </>
        )}
      </div>
    </div>
  );
};

// ── Filter Dropdown ───────────────────────────────────────────────────────────
const FilterDropdown = ({ label, value, options, onChange, dropdownRef }) => {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    const handler = (e) => { if (dropdownRef?.current && !dropdownRef.current.contains(e.target)) setOpen(false); };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open]);

  const display = value ? options.find((o) => o.value === value)?.label ?? label : label;

  return (
    <div className="relative" ref={dropdownRef}>
      <button type="button" onClick={() => setOpen((p) => !p)}
        className="flex items-center gap-2 px-3 py-2 text-sm text-gray-300 bg-[#25262E] border border-gray-700/60 rounded-lg hover:border-gray-600 transition-colors">
        <span>{display}</span>
        <ChevronDown className={`w-4 h-4 text-gray-500 transition-transform ${open ? 'rotate-180' : ''}`} />
      </button>
      {open && (
        <div className="absolute z-20 left-0 mt-1 min-w-[140px] bg-[#1C1D23] border border-gray-700 rounded-lg shadow-xl overflow-hidden">
          <div onClick={() => { onChange(''); setOpen(false); }}
            className={`px-3 py-2 text-sm cursor-pointer hover:bg-gray-700/50 transition-colors ${!value ? 'text-[#8E51FF]' : 'text-gray-300'}`}>
            {label}
          </div>
          {options.map((opt) => (
            <div key={opt.value} onClick={() => { onChange(opt.value); setOpen(false); }}
              className={`px-3 py-2 text-sm cursor-pointer hover:bg-gray-700/50 transition-colors ${value === opt.value ? 'text-[#8E51FF]' : 'text-gray-300'}`}>
              {opt.label}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

// ── Main Component ────────────────────────────────────────────────────────────
const MembersPage = () => {
  const { user } = useAuth();
  const canManageMembers = canManageMembersFromRoles(user?.roles);
  const sidebarPermissions = React.useMemo(() => {
    if (Array.isArray(user?.sidebar_permissions)) return user.sidebar_permissions;
    try {
      if (typeof window === 'undefined') return [];
      const raw = localStorage.getItem('sidebar_permissions');
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch { return []; }
  }, [user]);
  const canAccessMembersPage = canManageMembers && sidebarPermissions.includes('members');

  // ── State ──────────────────────────────────────────────────────────────────
  const [viewingPermsMembers, setViewingPermsMembers] = useState(null);
  const [members, setMembers] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [deletingIds, setDeletingIds] = useState(new Set());
  const [updatingIds, setUpdatingIds] = useState(new Set());
  const [creating, setCreating] = useState(false);
  const [showAddModal, setShowAddModal] = useState(false);
  const [showRolesDropdown, setShowRolesDropdown] = useState(false);
  const [showPermissionsModal, setShowPermissionsModal] = useState(false);
  const [editingMember, setEditingMember] = useState(null);
  const [showEditRolesDropdown, setShowEditRolesDropdown] = useState(false);
  const [showEditPermissionsModal, setShowEditPermissionsModal] = useState(false);
  const [editSelectedRoles, setEditSelectedRoles] = useState([]);
  const [editSelectedDashboards, setEditSelectedDashboards] = useState({});
  const editRolesDropdownRef = useRef(null);
  const [selectedRoles, setSelectedRoles] = useState([]);
  const [selectedDashboards, setSelectedDashboards] = useState({});
  const rolesDropdownRef = useRef(null);
  const [availableRoles, setAvailableRoles] = useState([]);
  const [rolesLoading, setRolesLoading] = useState(false);
  const [rolesError, setRolesError] = useState('');
  const [roleSearchInput, setRoleSearchInput] = useState('');
  const [creatingRole, setCreatingRole] = useState(false);
  const [newMember, setNewMember] = useState({ name: '', email: '', pass: '', roles: '', perms: 'dashboards:read', can_give_feedback: true });
  const [sidebarOptions, setSidebarOptions] = useState([]);
  const [sidebarOptionsLoading, setSidebarOptionsLoading] = useState(false);
  const [sidebarOptionsError, setSidebarOptionsError] = useState('');
  const [selectedSidebarPermissions, setSelectedSidebarPermissions] = useState([]);
  const [editSelectedSidebarPermissions, setEditSelectedSidebarPermissions] = useState([]);
  const [editCanGiveFeedback, setEditCanGiveFeedback] = useState(true);
  const [page, setPage] = useState(1);
  const [limit, setLimit] = useState(10);
  const [total, setTotal] = useState(0);
  const [pages, setPages] = useState(0);
  const [search, setSearch] = useState('');
  const [roleFilter, setRoleFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [feedbackFilter, setFeedbackFilter] = useState('');
  const [searchInput, setSearchInput] = useState('');
  const [refreshKey, setRefreshKey] = useState(0);
  const [selectedRows, setSelectedRows] = useState(new Set());

  // ── Bulk action state (must live before the roles-fetch effect that refs showBulkRoleDropdown) ──
  const [bulkUpdating, setBulkUpdating] = useState(false);
  const [showBulkRoleDropdown, setShowBulkRoleDropdown] = useState(false);
  const [showBulkAccessDropdown, setShowBulkAccessDropdown] = useState(false);
  const bulkRoleRef = useRef(null);
  const bulkAccessRef = useRef(null);

  // filter dropdown refs
  const rolesFilterRef = useRef(null);
  const statusFilterRef = useRef(null);
  const feedbackFilterRef = useRef(null);

  // ── Debounced search ───────────────────────────────────────────────────────
  useEffect(() => {
    const t = setTimeout(() => { setSearch(searchInput.trim()); setPage(1); }, 300);
    return () => clearTimeout(t);
  }, [searchInput]);

  // ── Fetch members ──────────────────────────────────────────────────────────
  useEffect(() => {
    let isMounted = true;
    const fetchMembers = async () => {
      try {
        setLoading(true);
        setError('');
        const params = new URLSearchParams();
        params.set('page', String(page));
        params.set('limit', String(limit));
        if (search.trim()) params.set('search', search.trim());
        if (roleFilter.trim()) params.set('role_filter', roleFilter.trim());
        if (statusFilter.trim()) params.set('status_filter', statusFilter.trim());
        const data = await authenticatedFetchJson(`${API_BASE_URL}/admin/members?${params}`, { method: 'GET' });
        if (!isMounted) return;
        setMembers(Array.isArray(data?.members) ? data.members : []);
        setTotal(typeof data?.total === 'number' ? data.total : 0);
        setPage(typeof data?.page === 'number' ? data.page : page);
        setPages(typeof data?.pages === 'number' ? data.pages : 0);
      } catch (err) {
        if (!isMounted) return;
        if (err.message?.includes('404')) { setMembers([]); setTotal(0); setPages(0); setError(''); }
        else { setError(err.message || 'Failed to load members'); setMembers([]); setTotal(0); setPages(0); }
      } finally {
        if (isMounted) setLoading(false);
      }
    };
    if (canAccessMembersPage) fetchMembers();
    else setLoading(false);
    return () => { isMounted = false; };
  }, [canAccessMembersPage, page, limit, search, roleFilter, statusFilter, refreshKey]);

  const tableRows = useMemo(() => {
    let rows = members;
    if (feedbackFilter === 'enabled') rows = rows.filter((m) => m.can_give_feedback !== false);
    if (feedbackFilter === 'disabled') rows = rows.filter((m) => m.can_give_feedback === false);
    return rows;
  }, [members, feedbackFilter]);

  // ── Close dropdowns on outside click ──────────────────────────────────────
  useEffect(() => {
    const handler = (e) => { if (rolesDropdownRef.current && !rolesDropdownRef.current.contains(e.target)) setShowRolesDropdown(false); };
    if (showRolesDropdown) document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [showRolesDropdown]);

  useEffect(() => {
    const handler = (e) => { if (editRolesDropdownRef.current && !editRolesDropdownRef.current.contains(e.target)) setShowEditRolesDropdown(false); };
    if (showEditRolesDropdown) document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [showEditRolesDropdown]);

  // ── Fetch roles when dropdown opens ───────────────────────────────────────
  useEffect(() => {
    if ((!showRolesDropdown && !showEditRolesDropdown && !showBulkRoleDropdown) || !canAccessMembersPage) return;
    let isMounted = true;
    setRolesLoading(true);
    setRolesError('');
    authenticatedFetchJson(`${API_BASE_URL}/admin/roles`, { method: 'GET' })
      .then((data) => { if (isMounted) setAvailableRoles(Array.isArray(data?.roles) ? data.roles : []); })
      .catch((err) => { if (isMounted) { setRolesError(err.message || 'Failed to load roles'); setAvailableRoles([]); } })
      .finally(() => { if (isMounted) setRolesLoading(false); });
    return () => { isMounted = false; };
  }, [showRolesDropdown, showEditRolesDropdown, showBulkRoleDropdown, canAccessMembersPage]);

  // ── Fetch sidebar options ──────────────────────────────────────────────────
  useEffect(() => {
    if (!canAccessMembersPage) return;
    let isMounted = true;
    setSidebarOptionsLoading(true);
    setSidebarOptionsError('');
    authenticatedFetchJson(`${API_BASE_URL}/admin/sidebar-options`, { method: 'GET' })
      .then((data) => {
        if (!isMounted) return;
        const sections = Array.isArray(data?.sections) ? data.sections : [];
        const EXTRA = [{ key: 'admin_playground', label: 'Admin Playground' }];
        setSidebarOptions([...sections, ...EXTRA.filter((o) => !sections.some((s) => s.key === o.key))]);
      })
      .catch((err) => { if (isMounted) { setSidebarOptionsError(err.message || 'Failed to load sidebar options'); setSidebarOptions([]); } })
      .finally(() => { if (isMounted) setSidebarOptionsLoading(false); });
    return () => { isMounted = false; };
  }, [canAccessMembersPage]);

  // ── Role helpers ───────────────────────────────────────────────────────────
  const isValidNewRoleName = (s) => /^[a-zA-Z0-9]{2,50}$/.test(String(s).trim());

  const toggleRole = (role) => {
    setSelectedRoles((prev) => {
      const next = prev.includes(role) ? prev.filter((r) => r !== role) : [...prev, role];
      setNewMember((p) => ({ ...p, roles: next.join(', ') }));
      return next;
    });
  };

  const toggleEditRole = (role) => {
    setEditSelectedRoles((prev) => prev.includes(role) ? prev.filter((r) => r !== role) : [...prev, role]);
  };

  const handleCreateRole = async (name) => {
    const trimmed = String(name).trim();
    if (!isValidNewRoleName(trimmed) || availableRoles.some((r) => normalizeRole(r.name) === normalizeRole(trimmed))) return;
    try {
      setCreatingRole(true);
      setRolesError('');
      const created = await authenticatedFetchJson(`${API_BASE_URL}/admin/roles`, { method: 'POST', body: JSON.stringify({ name: trimmed }) });
      setAvailableRoles((prev) => [...prev, created]);
      showEditRolesDropdown ? toggleEditRole(created.name) : toggleRole(created.name);
      setRoleSearchInput('');
    } catch (err) { setRolesError(err.message || 'Failed to create role'); }
    finally { setCreatingRole(false); }
  };

  const handleSelectDashboards = (dp) => {
    setSelectedDashboards(dp);
    const perms = Object.entries(dp).flatMap(([id, p]) => p.map((perm) => `dashboard:${id}:${perm}`));
    setNewMember((p) => ({ ...p, perms: perms.length > 0 ? perms.join(', ') : 'dashboards:read' }));
  };

  const handleEditSelectDashboards = (dp) => setEditSelectedDashboards(dp);

  const toggleSidebarPermission = (key) => {
    setSelectedSidebarPermissions((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]
    );
  };

  // ── Toggle feedback access in-table ───────────────────────────────────────
  const handleToggleFeedback = async (member) => {
    const newVal = !member.can_give_feedback;
    setMembers((prev) => prev.map((m) => m.id === member.id ? { ...m, can_give_feedback: newVal } : m));
    try {
      await authenticatedFetchJson(`${API_BASE_URL}/admin/members/${member.id}`, {
        method: 'PUT', body: JSON.stringify({ can_give_feedback: newVal }),
      });
    } catch (err) {
      setMembers((prev) => prev.map((m) => m.id === member.id ? { ...m, can_give_feedback: member.can_give_feedback } : m));
      setError(err.message || 'Failed to update feedback access');
    }
  };

  // ── Add member ─────────────────────────────────────────────────────────────
  const handleAddMember = async (e) => {
    e.preventDefault();
    if (!newMember.name.trim()) { setError('Name is required'); return; }
    if (!newMember.email.trim() || !newMember.pass.trim()) { setError('Email and password are required'); return; }
    if (newMember.pass.length < 6) { setError('Password must be at least 6 characters'); return; }
    if (selectedRoles.length === 0) { setError('Select at least one role'); return; }

    const order = { read: 1, edit: 2, delete: 3 };
    const dashboard_permissions = {};
    Object.entries(selectedDashboards).forEach(([id, perms]) => {
      if (!perms.length) { dashboard_permissions[Number(id)] = 'none'; return; }
      dashboard_permissions[Number(id)] = perms.reduce((a, p) => (order[p] > order[a] ? p : a), 'read');
    });

    try {
      setCreating(true);
      setError('');
      const created = await authenticatedFetchJson(`${API_BASE_URL}/admin/members`, {
        method: 'POST',
        body: JSON.stringify({
          email: newMember.email.trim(),
          password: newMember.pass,
          name: newMember.name.trim(),
          roles: selectedRoles,
          can_give_feedback: newMember.can_give_feedback ?? true,
          ...(Object.keys(dashboard_permissions).length > 0 && { dashboard_permissions }),
        }),
      });
      const createdId = created?.member?.id ?? created?.id;
      if (createdId) {
        await authenticatedFetchJson(`${API_BASE_URL}/admin/members/${createdId}/sidebar-permissions`, {
          method: 'PUT',
          body: JSON.stringify({ sidebar_permissions: Array.isArray(selectedSidebarPermissions) ? selectedSidebarPermissions : [] }),
        });
      }
      setPage(1);
      setRefreshKey((k) => k + 1);
      setNewMember({ name: '', email: '', pass: '', roles: '', perms: 'permissions:read', can_give_feedback: true });
      setSelectedRoles([]);
      setSelectedDashboards({});
      setSelectedSidebarPermissions([]);
      setShowAddModal(false);
    } catch (err) {
      setError(err.message?.includes('404')
        ? 'Members API endpoint is not available.'
        : err.message || 'Failed to add member');
    } finally { setCreating(false); }
  };

  // ── Edit member ────────────────────────────────────────────────────────────
  const handleEditMemberClick = async (member) => {
    if (!member?.id) return;
    setEditingMember(member);
    setEditSelectedRoles(Array.isArray(member.roles) ? [...member.roles] : []);
    setEditCanGiveFeedback(typeof member.can_give_feedback === 'boolean' ? member.can_give_feedback : true);
    try {
      const data = await authenticatedFetchJson(`${API_BASE_URL}/admin/members/${member.id}`, { method: 'GET' });
      const full = data?.member || data || member;
      setEditingMember(full);
      setEditSelectedRoles(Array.isArray(full.roles) ? [...full.roles] : []);
      setEditCanGiveFeedback(typeof full.can_give_feedback === 'boolean' ? full.can_give_feedback : true);
      const dashboards = {};
      if (full.dashboard_permissions && typeof full.dashboard_permissions === 'object') {
        Object.entries(full.dashboard_permissions).forEach(([id, perm]) => {
          if (perm === 'delete') dashboards[id] = ['read', 'edit', 'delete'];
          else if (perm === 'edit') dashboards[id] = ['read', 'edit'];
          else if (perm === 'read') dashboards[id] = ['read'];
        });
      }
      setEditSelectedDashboards(dashboards);
      setEditSelectedSidebarPermissions(Array.isArray(full.sidebar_permissions) ? full.sidebar_permissions : []);
    } catch (err) {
      setEditSelectedSidebarPermissions(Array.isArray(member.sidebar_permissions) ? member.sidebar_permissions : []);
      setError(err.message || 'Failed to load latest member details');
    }
  };

  const handleUpdateMember = async (e) => {
    e.preventDefault();
    if (!editingMember) return;
    const payload = {};
    const editName = e.target.querySelector('[name="edit-name"]')?.value?.trim();
    if (!editName) { setError('Name is required'); return; }
    if (editName !== editingMember.name) payload.name = editName;
    if (editSelectedRoles.length > 0 && JSON.stringify(editSelectedRoles.sort()) !== JSON.stringify((editingMember.roles || []).sort())) payload.roles = editSelectedRoles;
    const editIsActive = e.target.querySelector('[name="edit-is-active"]')?.checked ? 1 : 0;
    if (editIsActive !== editingMember.is_active) payload.is_active = editIsActive;
    const existingCGF = typeof editingMember.can_give_feedback === 'boolean' ? editingMember.can_give_feedback : true;
    if (editCanGiveFeedback !== existingCGF) payload.can_give_feedback = editCanGiveFeedback;

    const order = { read: 1, edit: 2, delete: 3 };
    const dp = {};
    const allIds = new Set([...Object.keys(editSelectedDashboards || {}), ...Object.keys(editingMember.dashboard_permissions || {})]);
    allIds.forEach((id) => {
      const perms = editSelectedDashboards?.[id] || [];
      dp[Number(id)] = !perms.length ? 'none' : perms.reduce((a, p) => (order[p] > order[a] ? p : a), 'read');
    });
    const existPerms = editingMember.dashboard_permissions || {};
    const permsChanged = JSON.stringify(Object.keys(existPerms).map(Number).sort()) !== JSON.stringify(Object.keys(dp).map(Number).sort()) ||
      Object.keys(dp).some((k) => existPerms[k] !== dp[k]);
    if (permsChanged) payload.dashboard_permissions = dp;

    const existSP = Array.isArray(editingMember.sidebar_permissions) ? editingMember.sidebar_permissions : [];
    const newSP = Array.isArray(editSelectedSidebarPermissions) ? editSelectedSidebarPermissions : [];
    const sidebarChanged = JSON.stringify([...existSP].sort()) !== JSON.stringify([...newSP].sort());

    if (!sidebarChanged && Object.keys(payload).length === 0) { setError('No changes to save'); return; }

    try {
      setUpdatingIds((prev) => new Set(prev).add(editingMember.id));
      setError('');
      if (Object.keys(payload).length > 0) {
        await authenticatedFetchJson(`${API_BASE_URL}/admin/members/${editingMember.id}`, { method: 'PUT', body: JSON.stringify(payload) });
      }
      if (sidebarChanged) {
        await authenticatedFetchJson(`${API_BASE_URL}/admin/members/${editingMember.id}/sidebar-permissions`, {
          method: 'PUT', body: JSON.stringify({ sidebar_permissions: newSP }),
        });
      }
      setEditingMember(null);
      setEditSelectedRoles([]);
      setEditSelectedDashboards({});
      setEditSelectedSidebarPermissions([]);
      setRefreshKey((k) => k + 1);
    } catch (err) { setError(err.message || 'Failed to update member'); }
    finally {
      setUpdatingIds((prev) => { const next = new Set(prev); next.delete(editingMember.id); return next; });
    }
  };

  const handleRemoveMember = async (id) => {
    if (!id) return;
    try {
      setDeletingIds((prev) => new Set(prev).add(id));
      await authenticatedFetch(`${API_BASE_URL}/admin/members/${id}`, { method: 'DELETE' });
      setRefreshKey((k) => k + 1);
    } catch (err) {
      setError(err.message?.includes('404') ? 'Members API endpoint is not available.' : err.message || 'Failed to deactivate member');
    } finally {
      setDeletingIds((prev) => { const next = new Set(prev); next.delete(id); return next; });
    }
  };

  // ── Bulk actions ──────────────────────────────────────────────────────────
  useEffect(() => {
    const handler = (e) => {
      if (bulkRoleRef.current && !bulkRoleRef.current.contains(e.target)) setShowBulkRoleDropdown(false);
    };
    if (showBulkRoleDropdown) document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [showBulkRoleDropdown]);

  useEffect(() => {
    const handler = (e) => {
      if (bulkAccessRef.current && !bulkAccessRef.current.contains(e.target)) setShowBulkAccessDropdown(false);
    };
    if (showBulkAccessDropdown) document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [showBulkAccessDropdown]);

  const handleBulkChangeRole = async (role) => {
    setShowBulkRoleDropdown(false);
    const ids = Array.from(selectedRows);
    if (!ids.length) return;
    try {
      setBulkUpdating(true);
      setError('');
      await authenticatedFetchJson(`${API_BASE_URL}/admin/members`, {
        method: 'PUT',
        body: JSON.stringify({ member_ids: ids, roles: [role] }),
      });
      setSelectedRows(new Set());
      setRefreshKey((k) => k + 1);
    } catch (err) {
      setError(err.message || 'Bulk role update failed');
    } finally {
      setBulkUpdating(false);
    }
  };

  const handleBulkSetAccess = async (isActive) => {
    setShowBulkAccessDropdown(false);
    const ids = Array.from(selectedRows);
    if (!ids.length) return;
    try {
      setBulkUpdating(true);
      setError('');
      await authenticatedFetchJson(`${API_BASE_URL}/admin/members`, {
        method: 'PUT',
        body: JSON.stringify({ member_ids: ids, is_active: isActive ? 1 : 0 }),
      });
      setSelectedRows(new Set());
      setRefreshKey((k) => k + 1);
    } catch (err) {
      setError(err.message || 'Bulk access update failed');
    } finally {
      setBulkUpdating(false);
    }
  };

  const handleBulkRemove = async () => {
    const ids = Array.from(selectedRows);
    if (!ids.length) return;
    try {
      setBulkUpdating(true);
      setError('');
      await authenticatedFetchJson(`${API_BASE_URL}/admin/members`, {
        method: 'DELETE',
        body: JSON.stringify({ member_ids: ids }),
      });
      setSelectedRows(new Set());
      setRefreshKey((k) => k + 1);
    } catch (err) {
      setError(err.message || 'Bulk remove failed');
    } finally {
      setBulkUpdating(false);
    }
  };

  // ── Export CSV ─────────────────────────────────────────────────────────────
  const handleExport = () => {
    const headers = ['Name', 'Email', 'Roles', 'Feedback Access', 'Status'];
    const rows = tableRows.map((m) => [
      m.name, m.email, (m.roles || []).join('; '),
      m.can_give_feedback === false ? 'Disabled' : 'Enabled',
      statusInfo(m).label,
    ]);
    const csv = [headers, ...rows].map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(',')).join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = 'members.csv'; a.click();
    URL.revokeObjectURL(url);
  };

  // ── Checkbox helpers ───────────────────────────────────────────────────────
  const toggleRow = (id) => setSelectedRows((prev) => { const next = new Set(prev); next.has(id) ? next.delete(id) : next.add(id); return next; });
  const allChecked = tableRows.length > 0 && tableRows.every((m) => selectedRows.has(m.id));
  const toggleAll = () => setSelectedRows(allChecked ? new Set() : new Set(tableRows.map((m) => m.id)));

  // ── Access denied view ─────────────────────────────────────────────────────
  if (!canAccessMembersPage) {
    return (
      <div className="p-6">
        <div className="max-w-3xl">
          <div className="flex items-center gap-2 mb-2">
            <Shield className="w-5 h-5 text-gray-700" />
            <h1 className="text-xl font-semibold text-gray-900">Members</h1>
          </div>
          <div className="bg-white border border-gray-200 rounded-lg p-5">
            <p className="text-sm text-gray-700">
              You don&apos;t have access to manage members. This page is visible only to users with roles
              <span className="font-semibold"> admin</span> or <span className="font-semibold">owner</span>.
            </p>
          </div>
        </div>
      </div>
    );
  }

  const roleFilterOptions = availableRoles.map((r) => ({ value: r.name, label: r.name.charAt(0).toUpperCase() + r.name.slice(1) }));

  // ── Render ─────────────────────────────────────────────────────────────────
  return (
    <div className="dark-theme-purple p-6 min-h-full bg-[#15161A] [&_button]:transform-gpu [&_button]:transition-transform [&_button]:duration-150 [&_button]:active:scale-95">
      <div className="max-w-6xl mx-auto space-y-5">

        {/* ── Header ── */}
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-2xl font-bold text-white">Members</h1>
            <p className="text-sm text-gray-400 mt-0.5">Manage team access, roles, and permissions.</p>
          </div>
          <div className="flex items-center gap-3">
            <button onClick={handleExport}
              className="flex items-center gap-2 px-4 py-2 text-sm font-medium text-white border border-gray-600 rounded-lg hover:bg-gray-800 transition-colors">
              <Download className="w-4 h-4" />
              Export
            </button>
            <button onClick={() => setShowAddModal(true)}
              className="flex items-center gap-2 px-4 py-2 text-sm font-medium text-white bg-[#8E51FF] rounded-lg hover:opacity-80 transition-colors">
              <Plus className="w-4 h-4" />
              Add Members
            </button>
          </div>
        </div>

        {/* ── Error banner ── */}
        {error && (
          <div className="bg-red-950/40 border border-red-800/60 text-red-400 text-sm rounded-lg px-4 py-3">
            {error}
          </div>
        )}

        {/* ── Filter bar ── */}
        <div className="bg-[#1C1D23] border border-gray-700/50 rounded-xl p-3 flex flex-wrap items-center gap-3">
          <div className="flex-1 min-w-[200px] relative">
            <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-500 pointer-events-none" />
            <input
              type="text"
              placeholder="Search dashboards..."
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              className="w-full bg-[#25262E] border border-gray-700/60 rounded-lg pl-9 pr-3 py-2 text-sm text-gray-200 placeholder-gray-500 focus:outline-none focus:border-[#8E51FF]/60 transition-colors"
            />
          </div>
          <FilterDropdown
            label="All Roles"
            value={roleFilter}
            options={roleFilterOptions}
            onChange={(v) => { setRoleFilter(v); setPage(1); }}
            dropdownRef={rolesFilterRef}
          />
          <FilterDropdown
            label="All Status"
            value={statusFilter}
            options={[{ value: 'active', label: 'Active' }, { value: 'inactive', label: 'Inactive' }, { value: 'invited', label: 'Invited' }]}
            onChange={(v) => { setStatusFilter(v); setPage(1); }}
            dropdownRef={statusFilterRef}
          />
          <FilterDropdown
            label="Feedback Access"
            value={feedbackFilter}
            options={[{ value: 'enabled', label: 'Enabled' }, { value: 'disabled', label: 'Disabled' }]}
            onChange={setFeedbackFilter}
            dropdownRef={feedbackFilterRef}
          />
        </div>

        {/* ── Table ── */}
        <div className="bg-[#1C1D23] border border-gray-700/50 rounded-xl overflow-hidden">
          {loading ? (
            <div className="px-6 py-10 text-sm text-gray-500 text-center">Loading members...</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="min-w-full text-sm">
                <thead>
                  <tr className="border-b border-gray-700/60">
                    <th className="px-4 py-3.5 w-10">
                      <div onClick={toggleAll}
                        className={`w-4 h-4 rounded border-2 flex items-center justify-center cursor-pointer transition-colors ${allChecked ? 'border-[#8E51FF] bg-[#8E51FF]' : 'border-gray-600 bg-transparent hover:border-gray-400'}`}>
                        {allChecked && <Check className="w-2.5 h-2.5 text-white" />}
                      </div>
                    </th>
                    {['Name', 'Roles', 'Status', 'Actions'].map((h) => (
                      <th key={h} className={`px-4 py-3.5 text-xs font-medium text-gray-400 ${h === 'Actions' ? 'text-right' : 'text-left'}`}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-700/40">
                  {tableRows.map((m) => {
                    const { label: statusLabel, cls: statusCls } = statusInfo(m);
                    const isChecked = selectedRows.has(m.id);
                    return (
                      <tr key={m.id} className={`transition-colors ${isChecked ? 'bg-[#8E51FF]/5' : 'hover:bg-gray-800/30'}`}>
                        {/* Checkbox */}
                        <td className="px-4 py-3.5">
                          <div onClick={() => toggleRow(m.id)}
                            className={`w-4 h-4 rounded border-2 flex items-center justify-center cursor-pointer transition-colors ${isChecked ? 'border-[#8E51FF] bg-[#8E51FF]' : 'border-gray-600 bg-transparent hover:border-gray-400'}`}>
                            {isChecked && <Check className="w-2.5 h-2.5 text-white" />}
                          </div>
                        </td>
                        {/* Name + Email */}
                        <td className="px-4 py-3.5">
                          <div className="flex items-center gap-3">
                            <div className="w-8 h-8 rounded-full bg-[#2A2B34] border border-gray-600/70 flex items-center justify-center text-sm font-semibold text-gray-100 shrink-0">
                              {m.name?.charAt(0)?.toUpperCase() || '?'}
                            </div>
                            <div>
                              <div className="text-gray-100 font-medium">{m.name}</div>
                              <div className="text-gray-400 text-xs">{m.email}</div>
                            </div>
                          </div>
                        </td>
                        {/* Roles */}
                        <td className="px-4 py-3.5">
                          <div className="flex flex-wrap gap-1.5">
                            {(m.roles || []).length > 0 ? (
                              (m.roles).map((role) => (
                                <span key={role} className={`inline-flex items-center px-2.5 py-1 rounded-md text-xs font-medium capitalize ${roleBadgeClass(role)}`}>
                                  {role}
                                </span>
                              ))
                            ) : (
                              <span className="text-gray-600">—</span>
                            )}
                          </div>
                        </td>
                        {/* Status */}
                        <td className="px-4 py-3.5">
                          <span className={`inline-flex items-center px-2.5 py-1 rounded-md text-xs font-medium ${statusCls}`}>
                            {statusLabel}
                          </span>
                        </td>
                        {/* Actions */}
                        <td className="px-4 py-3.5 text-right">
                          <div className="flex items-center justify-end gap-1">
                            <button onClick={() => handleEditMemberClick(m)} disabled={updatingIds.has(m.id)}
                              className="p-2 text-gray-400 rounded-lg bg-gray-800/60 hover:text-gray-200 hover:bg-gray-700/70 disabled:opacity-40 transition-colors"
                              title="Edit member">
                              <Users className="w-4 h-4" />
                            </button>
                            <button onClick={() => setViewingPermsMembers(m)}
                              className="p-2 text-gray-400 rounded-lg bg-gray-800/60 hover:text-gray-200 hover:bg-gray-700/70 transition-colors"
                              title="View permissions">
                              <UserRoundCog className="w-4 h-4" />
                            </button>
                            <button onClick={() => handleRemoveMember(m.id)} disabled={deletingIds.has(m.id)}
                              className="p-2 text-gray-400 rounded-lg bg-gray-800/60 hover:text-gray-200 hover:bg-gray-700/70 disabled:opacity-40 transition-colors"
                              title="Deactivate member">
                              <UserX className="w-4 h-4" />
                            </button>
                            <button
                              className="p-2 text-gray-400 rounded-lg bg-gray-800/60 hover:text-gray-200 hover:bg-gray-700/70 transition-colors"
                              title="Copy details">
                              <ClipboardCopy className="w-4 h-4" />
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                  {!loading && tableRows.length === 0 && (
                    <tr>
                      <td colSpan={5} className="px-6 py-10 text-center text-gray-500">No members found.</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          )}

          {/* Pagination */}
          {pages > 0 && (
            <div className="px-5 py-3.5 border-t border-gray-700/50 flex items-center justify-between">
              <span className="text-sm text-gray-400">
                Showing {Math.min((page - 1) * limit + 1, total)}-{Math.min(page * limit, total)} of {total} members
              </span>
              <div className="flex items-center gap-4">
                {/* Rows per page */}
                <div className="flex items-center gap-2">
                  <span className="text-sm text-gray-400">Rows per page</span>
                  <div className="relative">
                    <select
                      value={limit}
                      onChange={(e) => { setLimit(Number(e.target.value)); setPage(1); }}
                      className="appearance-none bg-[#25262E] text-sm text-gray-200 border border-gray-600 rounded-lg pl-3 pr-7 py-1.5 focus:outline-none focus:border-[#8E51FF]/60 cursor-pointer transition-colors"
                    >
                      {[10, 20, 50].map((v) => (
                        <option key={v} value={v}>{v}</option>
                      ))}
                    </select>
                    <ChevronDown className="w-3.5 h-3.5 text-gray-400 absolute right-2 top-1/2 -translate-y-1/2 pointer-events-none" />
                  </div>
                </div>
                {/* Page navigation */}
                <div className="flex items-center gap-1.5">
                  <button type="button" onClick={() => setPage((p) => Math.max(1, p - 1))} disabled={page <= 1 || loading}
                    className="w-8 h-8 flex items-center justify-center rounded-lg border border-gray-600 text-gray-400 hover:text-gray-200 hover:border-gray-500 disabled:opacity-30 disabled:cursor-not-allowed transition-colors">
                    <ChevronLeft className="w-4 h-4" />
                  </button>
                  {Array.from({ length: pages }, (_, i) => i + 1)
                    .filter((p) => p === 1 || p === pages || Math.abs(p - page) <= 1)
                    .reduce((acc, p, idx, arr) => {
                      if (idx > 0 && p - arr[idx - 1] > 1) acc.push('...');
                      acc.push(p);
                      return acc;
                    }, [])
                    .map((p, idx) =>
                      p === '...' ? (
                        <span key={`dots-${idx}`} className="w-8 h-8 flex items-center justify-center text-gray-500 text-sm">…</span>
                      ) : (
                        <button key={p} type="button" onClick={() => setPage(p)} disabled={loading}
                          className={`w-8 h-8 flex items-center justify-center rounded-lg text-sm font-medium transition-colors ${
                            p === page
                              ? 'bg-[#8E51FF] text-white border border-[#8E51FF]'
                              : 'text-gray-400 border border-gray-600 hover:text-gray-200 hover:border-gray-500'
                          }`}>
                          {p}
                        </button>
                      )
                    )}
                  <button type="button" onClick={() => setPage((p) => Math.min(pages, p + 1))} disabled={page >= pages || loading}
                    className="w-8 h-8 flex items-center justify-center rounded-lg border border-gray-600 text-gray-400 hover:text-gray-200 hover:border-gray-500 disabled:opacity-30 disabled:cursor-not-allowed transition-colors">
                    <ChevronRight className="w-4 h-4" />
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>
        {/* ── Bulk action bar ── */}
        {selectedRows.size > 0 && (
          <div className="fixed bottom-6 left-1/2 -translate-x-1/2 z-40 flex items-center gap-3 px-5 py-3 rounded-2xl bg-[#1C1D23] border border-gray-700/60 shadow-2xl">
            {/* Count badge */}
            <div className="flex items-center gap-2 pr-3 border-r border-gray-700">
              <span className="flex items-center justify-center w-6 h-6 rounded-full bg-[#8E51FF] text-white text-xs font-bold">
                {selectedRows.size}
              </span>
              <span className="text-sm text-gray-300 whitespace-nowrap">members selected</span>
            </div>

            {/* Change Role */}
            <div className="relative" ref={bulkRoleRef}>
              <button
                type="button"
                disabled={bulkUpdating}
                onClick={() => { setShowBulkRoleDropdown((p) => !p); setShowBulkAccessDropdown(false); }}
                className="flex items-center gap-2 px-3 py-1.5 text-sm text-gray-200 border border-gray-600/80 rounded-lg hover:border-gray-500 hover:bg-gray-700/40 transition-colors disabled:opacity-50"
              >
                <UserRoundCog className="w-4 h-4" />
                Change Role
                <ChevronDown className={`w-3.5 h-3.5 text-gray-400 transition-transform ${showBulkRoleDropdown ? 'rotate-180' : ''}`} />
              </button>
              {showBulkRoleDropdown && (
                <div className="absolute bottom-full mb-2 left-0 min-w-[160px] bg-[#1C1D23] border border-gray-700 rounded-xl shadow-xl overflow-hidden z-50">
                  {rolesLoading ? (
                    <div className="px-3 py-2 text-xs text-gray-500">Loading roles…</div>
                  ) : availableRoles.length === 0 ? (
                    <div className="px-3 py-2 text-xs text-gray-500">No roles found</div>
                  ) : (
                    availableRoles.map((r) => (
                      <button key={r.name} type="button" onClick={() => handleBulkChangeRole(r.name)}
                        className="w-full text-left px-3 py-2 text-sm text-gray-300 capitalize hover:bg-gray-700/60 transition-colors">
                        {r.name}
                      </button>
                    ))
                  )}
                </div>
              )}
            </div>


            {/* Remove Members */}
            <button
              type="button"
              disabled={bulkUpdating}
              onClick={handleBulkRemove}
              className="flex items-center gap-2 px-2 py-1.5 text-sm text-red-400 hover:text-red-300 transition-colors disabled:opacity-50"
            >
              <UserLock className="w-4 h-4" />
              {bulkUpdating ? 'Processing…' : 'Remove Members'}
            </button>

            {/* Dismiss */}
            <button
              type="button"
              onClick={() => setSelectedRows(new Set())}
              className="ml-2 p-1.5 text-gray-500 hover:text-gray-200 rounded-md hover:bg-gray-700/40 transition-colors"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        )}
      </div>



      {/* ── Add Member Drawer ── */}
      {showAddModal && (
        <div className="fixed right-0 top-0 z-50 h-full w-[380px] bg-[#1C1D23] border-l border-gray-700/60 flex flex-col shadow-2xl">
          {/* Purple gradient header */}
          <div className="relative px-6 pt-6 pb-8"
            style={{ background: 'linear-gradient(135deg, #2D1B69 0%, #3D1D8C 40%, #1C1D23 100%)' }}>
            <button onClick={() => setShowAddModal(false)}
              className="absolute top-4 right-4 p-1 text-gray-300 hover:text-white rounded-md transition-colors">
              <X className="w-5 h-5" />
            </button>
            <h2 className="text-2xl font-bold text-white">Add Member</h2>
            <p className="text-sm text-gray-400 mt-1">Invite a new member to your team.</p>
          </div>

          {/* Scrollable form body */}
          <form id="add-member-form" onSubmit={handleAddMember} className="flex-1 overflow-y-auto px-6 py-6 space-y-6">
            {error && (
              <div className="bg-red-950/40 border border-red-800/60 text-red-400 text-sm rounded-lg px-4 py-3">{error}</div>
            )}

            <div>
              <label className="block text-sm font-medium text-gray-400 mb-2">Full Name</label>
              <input
                className="w-full bg-[#25262E] border border-gray-600 rounded-lg px-3.5 py-3 text-sm text-white placeholder-gray-500 focus:outline-none focus:border-[#8E51FF]/70 transition-colors"
                placeholder="Enter full name"
                value={newMember.name}
                onChange={(e) => setNewMember((p) => ({ ...p, name: e.target.value }))}
                required
              />
            </div>

            <div>
              <label className="block text-sm font-medium text-gray-400 mb-2">Email</label>
              <input
                className="w-full bg-[#25262E] border border-gray-600 rounded-lg px-3.5 py-3 text-sm text-white placeholder-gray-500 focus:outline-none focus:border-[#8E51FF]/70 transition-colors"
                placeholder="Enter email address"
                type="email"
                value={newMember.email}
                onChange={(e) => setNewMember((p) => ({ ...p, email: e.target.value }))}
                required
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-400 mb-2">Password</label>
              <input
                className="w-full bg-[#25262E] border border-gray-600 rounded-lg px-3.5 py-3 text-sm text-white placeholder-gray-500 focus:outline-none focus:border-[#8E51FF]/70 transition-colors"
                placeholder="Enter password"
                type="password"
                value={newMember.pass}
                onChange={(e) => setNewMember((p) => ({ ...p, pass: e.target.value }))}
                required
              />
            </div>


            <div>
              <label className="block text-sm font-medium text-gray-400 mb-2">Role</label>
              <div className="relative" ref={rolesDropdownRef}>
                <button
                  type="button"
                  onClick={() => { setShowRolesDropdown(!showRolesDropdown); if (!showRolesDropdown) setRoleSearchInput(''); }}
                  className="w-full flex items-center justify-between bg-[#25262E] border border-gray-600 rounded-lg px-3.5 py-3 text-sm hover:border-gray-500 transition-colors"
                >
                  <span className={selectedRoles.length > 0 ? 'text-white capitalize' : 'text-gray-500'}>
                    {selectedRoles.length > 0 ? selectedRoles.join(', ') : 'Select a role'}
                  </span>
                  <ChevronDown className={`w-4 h-4 text-gray-500 transition-transform ${showRolesDropdown ? 'rotate-180' : ''}`} />
                </button>
                {showRolesDropdown && (
                  <RolesDropdown
                    selectedRoles={selectedRoles} onToggleRole={toggleRole}
                    availableRoles={availableRoles} rolesLoading={rolesLoading} rolesError={rolesError}
                    roleSearchInput={roleSearchInput} onSearchChange={setRoleSearchInput}
                    onCreateRole={handleCreateRole} creatingRole={creatingRole}
                    isValidNewRoleName={isValidNewRoleName}
                  />
                )}
              </div>
            </div>

            <div>
              <label className="block text-sm font-medium text-gray-400 mb-2">Permissions</label>
              {/* Dashboard permissions trigger */}
              <button
                type="button"
                onClick={() => setShowPermissionsModal(true)}
                className="w-full flex items-center justify-between bg-[#25262E] border border-gray-600 rounded-lg px-3.5 py-3 text-sm hover:border-gray-500 transition-colors mb-4"
              >
                <span className={Object.keys(selectedDashboards).length > 0 ? 'text-white' : 'text-gray-500'}>
                  {Object.keys(selectedDashboards).length > 0
                    ? `${Object.keys(selectedDashboards).length} dashboard${Object.keys(selectedDashboards).length > 1 ? 's' : ''} selected`
                    : 'Select permissions'}
                </span>
                <ChevronDown className="w-4 h-4 text-gray-500" />
              </button>
              {/* Sidebar permission checkboxes */}
              {sidebarOptionsLoading ? (
                <div className="text-xs text-gray-500 py-1">Loading options...</div>
              ) : (
                <div className="space-y-3.5">
                  {sidebarOptions.map(({ key, label }) => {
                    const checked = selectedSidebarPermissions.includes(key);
                    return (
                      <label key={key} className="flex items-center gap-3 cursor-pointer group">
                        <div
                          onClick={() => toggleSidebarPermission(key)}
                          className={`flex-shrink-0 w-5 h-5 rounded-full border-2 flex items-center justify-center transition-colors cursor-pointer ${checked ? 'border-[#8E51FF] bg-[#8E51FF]' : 'border-gray-600 bg-transparent group-hover:border-gray-400'
                            }`}
                        >
                          {checked && <Check className="w-3 h-3 text-white" />}
                        </div>
                        <span className="text-sm text-gray-200 select-none">{label}</span>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Info note */}
            <div className="flex items-start gap-2.5 bg-[#25262E] rounded-lg px-4 py-3.5 border border-gray-600/50">
              <span className="text-gray-400 text-sm leading-none mt-0.5">ⓘ</span>
              <p className="text-sm text-gray-400 leading-relaxed">User will receive an email to set their password.</p>
            </div>
          </form>

          {/* Footer buttons */}
          <div className="px-6 py-4 border-t border-gray-700/50 flex items-center gap-3">
            <button
              type="button"
              onClick={() => setShowAddModal(false)}
              className="flex-1 px-4 py-3 text-sm font-medium text-gray-300 bg-transparent border border-gray-600 rounded-lg hover:border-gray-500 hover:text-white transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="add-member-form"
              disabled={creating}
              className="flex-1 flex items-center justify-center gap-2 px-4 py-3 text-sm font-medium text-white bg-[#8E51FF] rounded-lg hover:opacity-80 transition disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <Send className="w-4 h-4" />
              {creating ? 'Sending...' : 'Send Invite'}
            </button>
          </div>
        </div>
      )}

      {/* ── Edit Member Modal ── */}
      {editingMember && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-transparent backdrop-blur-sm">
          <div className="dark-theme-purple bg-white rounded-xl shadow-2xl w-full max-w-lg max-h-[90vh] flex flex-col">
            <div className="flex items-center justify-between px-6 py-4 border-b border-gray-200">
              <h2 className="text-lg font-semibold text-gray-900">Edit Member</h2>
              <button onClick={() => { setEditingMember(null); setEditSelectedRoles([]); setEditSelectedDashboards({}); }}
                className="text-gray-400 hover:text-gray-600 transition-colors"><X className="w-5 h-5" /></button>
            </div>
            <form onSubmit={handleUpdateMember} className="flex-1 overflow-y-auto px-6 py-5 space-y-4">
              {error && <div className="bg-red-50 border border-red-200 text-red-700 text-sm rounded-md px-4 py-3">{error}</div>}
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Name</label>
                <input name="edit-name" type="text" defaultValue={editingMember.name || ''}
                  className="w-full border border-gray-300 rounded-md px-3 py-2 text-sm" placeholder="Name" />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Email</label>
                <input type="email" value={editingMember.email} disabled
                  className="w-full border border-gray-300 rounded-md px-3 py-2 text-sm bg-gray-50 text-gray-500" />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Roles</label>
                <div className="relative" ref={editRolesDropdownRef}>
                  <button type="button" onClick={() => { setShowEditRolesDropdown(!showEditRolesDropdown); if (!showEditRolesDropdown) setRoleSearchInput(''); }}
                    className="w-full flex items-center justify-between border border-gray-300 rounded-md px-3 py-2 text-sm bg-white hover:bg-gray-50 transition-colors">
                    <span className="text-gray-700">{editSelectedRoles.length > 0 ? `${editSelectedRoles.length} role${editSelectedRoles.length > 1 ? 's' : ''} selected` : 'Select roles'}</span>
                    <ChevronDown className={`w-4 h-4 text-gray-500 transition-transform ${showEditRolesDropdown ? 'rotate-180' : ''}`} />
                  </button>
                  {showEditRolesDropdown && (
                    <RolesDropdown selectedRoles={editSelectedRoles} onToggleRole={toggleEditRole} availableRoles={availableRoles}
                      rolesLoading={rolesLoading} rolesError={rolesError} roleSearchInput={roleSearchInput}
                      onSearchChange={setRoleSearchInput} onCreateRole={handleCreateRole} creatingRole={creatingRole}
                      isValidNewRoleName={isValidNewRoleName} />
                  )}
                </div>
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Permissions</label>
                <button type="button" onClick={() => setShowEditPermissionsModal(true)}
                  className="w-full flex items-center justify-between border border-gray-300 rounded-md px-3 py-2 text-sm bg-white hover:bg-gray-50 transition-colors text-left">
                  <span className="text-gray-700">{Object.keys(editSelectedDashboards).length > 0 ? `${Object.keys(editSelectedDashboards).length} dashboard${Object.keys(editSelectedDashboards).length > 1 ? 's' : ''} selected` : 'Select permissions'}</span>
                  <ChevronDown className="w-4 h-4 text-gray-500" />
                </button>
              </div>
              <div>
                <label className="flex items-center gap-2">
                  <input name="edit-is-active" type="checkbox"
                    defaultChecked={!(editingMember.is_active === 0 || editingMember.status === 'inactive')}
                    className="w-4 h-4 text-[#8E51FF] border-gray-300 rounded focus:ring-[#8E51FF]" />
                  <span className="text-sm font-medium text-gray-700">Active</span>
                </label>
              </div>
              <div className="flex items-center justify-end gap-3 pt-2 border-t border-gray-100">
                <button type="button" onClick={() => { setEditingMember(null); setEditSelectedRoles([]); setEditSelectedDashboards({}); }}
                  className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 transition-colors">Cancel</button>
                <button type="submit" disabled={updatingIds.has(editingMember.id)}
                  className="px-4 py-2 text-sm font-medium text-white bg-[#8E51FF] rounded-md hover:opacity-80 transition disabled:opacity-50 disabled:cursor-not-allowed">
                  {updatingIds.has(editingMember.id) ? 'Updating...' : 'Update Member'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* ── Permissions Modals ── */}
      <PermissionsModal isOpen={showPermissionsModal} onClose={() => setShowPermissionsModal(false)}
        selectedDashboards={selectedDashboards} onSelectDashboards={handleSelectDashboards}
        selectedRoles={selectedRoles} editSelectedRoles={editSelectedRoles}
        sidebarOptions={sidebarOptions} selectedSidebarPermissions={selectedSidebarPermissions}
        onSelectSidebarPermissions={setSelectedSidebarPermissions}
        sidebarOptionsLoading={sidebarOptionsLoading} sidebarOptionsError={sidebarOptionsError}
        canGiveFeedback={!!newMember.can_give_feedback}
        onChangeCanGiveFeedback={(val) => setNewMember((p) => ({ ...p, can_give_feedback: val }))} />

      <PermissionsModal isOpen={showEditPermissionsModal} onClose={() => setShowEditPermissionsModal(false)}
        selectedDashboards={editSelectedDashboards} onSelectDashboards={handleEditSelectDashboards}
        selectedRoles={editSelectedRoles} editSelectedRoles={editSelectedRoles}
        memberId={editingMember?.id} sidebarOptions={sidebarOptions}
        selectedSidebarPermissions={editSelectedSidebarPermissions}
        onSelectSidebarPermissions={setEditSelectedSidebarPermissions}
        sidebarOptionsLoading={sidebarOptionsLoading} sidebarOptionsError={sidebarOptionsError}
        canGiveFeedback={editCanGiveFeedback} onChangeCanGiveFeedback={setEditCanGiveFeedback} />

      {viewingPermsMembers && (
        <DashboardPermissionsModal member={viewingPermsMembers} onClose={() => setViewingPermsMembers(null)} />
      )}
    </div>
  );
};

export default MembersPage;
