import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { Shield, Users, ChevronDown, Check, UserLock, Plus, Pencil, Eye, EyeOff } from 'lucide-react';
import { useAuth } from '../contexts/AuthContext';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch, authenticatedFetchJson } from '../utils/authenticatedFetch';

const normalizeRole = (r) => String(r || '').trim().toLowerCase();

const humanizeSidebarKey = (key) => {
  const raw = String(key || '');
  if (!raw) return '';
  const withSpaces = raw.replace(/[_-]+/g, ' ');
  return withSpaces.charAt(0).toUpperCase() + withSpaces.slice(1);
};

const isValidNewRoleName = (s) => /^[a-zA-Z0-9]{2,50}$/.test(String(s).trim());

const SuperadminCompanyMembersPage = () => {
  const { companyCode } = useParams();
  const navigate = useNavigate();
  const { user } = useAuth();

  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => normalizeRole(r) === 'superadmin');
  }, [user]);

  const [members, setMembers] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [page, setPage] = useState(1);
  const [limit] = useState(20);
  const [hasMore, setHasMore] = useState(false);
  const [total, setTotal] = useState(0);
  const [togglingIds, setTogglingIds] = useState(new Set());
  const [search, setSearch] = useState('');

  const [newMember, setNewMember] = useState({
    name: '',
    email: '',
    pass: '',
    // Mirror backend default true
    can_give_feedback: true,
  });
  const [creating, setCreating] = useState(false);

  const [availableRoles, setAvailableRoles] = useState([]);
  const [rolesLoading, setRolesLoading] = useState(false);
  const [rolesError, setRolesError] = useState('');
  const [roleSearchInput, setRoleSearchInput] = useState('');
  const [creatingRole, setCreatingRole] = useState(false);
  const [selectedRoles, setSelectedRoles] = useState([]);
  const [showRolesDropdown, setShowRolesDropdown] = useState(false);
  const rolesDropdownRef = useRef(null);

  const [editModal, setEditModal] = useState({
    open: false,
    saving: false,
    member: null,
    form: {
      name: '',
      email: '',
      password: '',
      roles: [],
      can_give_feedback: true,
      is_active: true,
    },
    error: '',
  });
  const [showEditPassword, setShowEditPassword] = useState(false);

  // Sidebar permissions management (Superadmin)
  const [sidebarModal, setSidebarModal] = useState({ open: false, member: null });
  const [sidebarOptions, setSidebarOptions] = useState([]);
  const [sidebarPerms, setSidebarPerms] = useState([]);
  const [sidebarLoading, setSidebarLoading] = useState(false);
  const [sidebarError, setSidebarError] = useState('');

  const fetchMembers = async () => {
    if (!companyCode) return;
    try {
      setLoading(true);
      setError('');
      const params = new URLSearchParams();
      params.set('page', String(page));
      params.set('limit', String(limit));
      const hasSearch = search.trim().length > 0;
      if (hasSearch) {
        params.set('q', search.trim());
      }
      const basePath = hasSearch
        ? `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(
            companyCode,
          )}/members/search`
        : `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(companyCode)}/members`;
      const url = `${basePath}?${params.toString()}`;
      const data = await authenticatedFetchJson(url, { method: 'GET' });
      const list = Array.isArray(data) ? data : [];
      setMembers(list);
      setTotal(list.length);
      setHasMore(list.length === limit);
    } catch (err) {
      console.error('Failed to load company members:', err);
      if (String(err.message || '').includes('404')) {
        setError('Company not found. Please check the company code.');
      } else {
        setError(err.message || 'Failed to load company members');
      }
      setMembers([]);
      setTotal(0);
      setHasMore(false);
    } finally {
      setLoading(false);
    }
  };

  const loadAvailableRoles = async () => {
    try {
      setRolesLoading(true);
      setRolesError('');
      const data = await authenticatedFetchJson(`${API_BASE_URL}/admin/roles`, { method: 'GET' });
      setAvailableRoles(Array.isArray(data?.roles) ? data.roles : []);
    } catch (err) {
      console.error('Failed to load roles:', err);
      setRolesError(err.message || 'Failed to load roles');
      setAvailableRoles([]);
    } finally {
      setRolesLoading(false);
    }
  };

  useEffect(() => {
    if (!isSuperadmin) {
      setLoading(false);
      return;
    }
    const t = setTimeout(() => {
      fetchMembers();
    }, 300);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isSuperadmin, companyCode, page, limit, search]);

  useEffect(() => {
    const handleClickOutside = (event) => {
      if (rolesDropdownRef.current && !rolesDropdownRef.current.contains(event.target)) {
        setShowRolesDropdown(false);
      }
    };

    if (showRolesDropdown) {
      document.addEventListener('mousedown', handleClickOutside);
    }

    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, [showRolesDropdown]);

  useEffect(() => {
    if (!showRolesDropdown || !isSuperadmin) return;
    loadAvailableRoles();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showRolesDropdown, isSuperadmin]);

  const toggleRole = (role) => {
    setSelectedRoles((prev) => {
      const exists = prev.includes(role);
      const next = exists ? prev.filter((r) => r !== role) : [...prev, role];
      return next;
    });
  };

  const toggleEditRole = (role) => {
    setEditModal((prev) => {
      const roles = Array.isArray(prev.form.roles) ? prev.form.roles : [];
      const exists = roles.includes(role);
      return {
        ...prev,
        form: {
          ...prev.form,
          roles: exists ? roles.filter((r) => r !== role) : [...roles, role],
        },
      };
    });
  };

  const handleCreateRole = async (name) => {
    const trimmed = String(name).trim();
    if (!isValidNewRoleName(trimmed)) return;
    if (availableRoles.some((r) => normalizeRole(r.name) === normalizeRole(trimmed))) return;
    try {
      setCreatingRole(true);
      setRolesError('');
      const created = await authenticatedFetchJson(`${API_BASE_URL}/admin/roles`, {
        method: 'POST',
        body: JSON.stringify({ name: trimmed }),
      });
      setAvailableRoles((prev) => [...prev, created]);
      toggleRole(created.name);
      setRoleSearchInput('');
    } catch (err) {
      console.error('Failed to create role:', err);
      setRolesError(err.message || 'Failed to create role');
    } finally {
      setCreatingRole(false);
    }
  };

  const handleAddMember = async (e) => {
    e.preventDefault();
    if (!companyCode) return;
    if (!newMember.name.trim()) {
      setError('Name is required');
      return;
    }
    if (!newMember.email.trim() || !newMember.pass.trim()) {
      setError('Email and password are required');
      return;
    }
    if (newMember.pass.length < 6) {
      setError('Password must be at least 6 characters');
      return;
    }
    if (selectedRoles.length === 0) {
      setError('Select at least one role');
      return;
    }

    const payload = {
      email: newMember.email.trim(),
      password: newMember.pass,
      name: newMember.name.trim(),
      roles: selectedRoles,
      can_give_feedback: newMember.can_give_feedback ?? true,
    };

    try {
      setCreating(true);
      setError('');
      await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(companyCode)}/members`,
        {
          method: 'POST',
          body: JSON.stringify(payload),
        },
      );

      setNewMember({
        name: '',
        email: '',
        pass: '',
        can_give_feedback: true,
      });
      setSelectedRoles([]);
      setPage(1);
      fetchMembers();
    } catch (err) {
      console.error('Failed to add member:', err);
      const msg = String(err.message || '');
      if (msg.includes('404')) {
        setError('Company not found. Please check the company code.');
      } else if (msg.includes('400')) {
        setError('Email already exists or is invalid');
      } else {
        setError(err.message || 'Failed to add member');
      }
    } finally {
      setCreating(false);
    }
  };

  const openEditModal = async (member) => {
    if (!member) return;
    setEditModal({
      open: true,
      saving: false,
      member,
      form: {
        name: member.name || '',
        email: member.email || '',
        password: '',
        roles: Array.isArray(member.roles) ? member.roles : [],
        can_give_feedback: member.can_give_feedback !== false,
        is_active: member.status !== 'inactive',
      },
      error: '',
    });
    setShowEditPassword(false);
    if (availableRoles.length === 0 && !rolesLoading) {
      await loadAvailableRoles();
    }
  };

  const closeEditModal = () => {
    setEditModal({
      open: false,
      saving: false,
      member: null,
      form: {
        name: '',
        email: '',
        password: '',
        roles: [],
        can_give_feedback: true,
        is_active: true,
      },
      error: '',
    });
    setShowEditPassword(false);
  };

  const handleSaveMemberEdit = async () => {
    const memberId = editModal.member?.id;
    if (!memberId || !companyCode) return;
    if (!String(editModal.form.name || '').trim()) {
      setEditModal((prev) => ({ ...prev, error: 'Name is required' }));
      return;
    }
    const email = String(editModal.form.email || '').trim();
    if (!email) {
      setEditModal((prev) => ({ ...prev, error: 'Email is required' }));
      return;
    }
    const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
    if (!emailRegex.test(email)) {
      setEditModal((prev) => ({ ...prev, error: 'Please enter a valid email address' }));
      return;
    }
    const password = String(editModal.form.password || '').trim();
    if (password && password.length < 6) {
      setEditModal((prev) => ({ ...prev, error: 'Password must be at least 6 characters' }));
      return;
    }
    if (!Array.isArray(editModal.form.roles) || editModal.form.roles.length === 0) {
      setEditModal((prev) => ({ ...prev, error: 'Select at least one role' }));
      return;
    }

    const payload = {
      email,
      name: String(editModal.form.name).trim(),
      roles: editModal.form.roles,
      is_active: editModal.form.is_active ? 1 : 0,
      can_give_feedback: !!editModal.form.can_give_feedback,
    };
    if (password) {
      payload.password = password;
    }

    try {
      setEditModal((prev) => ({ ...prev, saving: true, error: '' }));
      await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(
          companyCode,
        )}/users/${memberId}`,
        {
          method: 'PATCH',
          body: JSON.stringify(payload),
        },
      );
      closeEditModal();
      fetchMembers();
    } catch (err) {
      console.error('Failed to update member:', err);
      setEditModal((prev) => ({
        ...prev,
        saving: false,
        error: err.message || 'Failed to update member',
      }));
    }
  };

  // Open sidebar permissions modal for a given member
  const openSidebarModal = async (member) => {
    if (!member?.id || !companyCode) return;
    setSidebarModal({ open: true, member });
    setSidebarLoading(true);
    setSidebarError('');
    try {
      const data = await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(
          companyCode,
        )}/members/${member.id}/sidebar-permissions`,
        { method: 'GET' },
      );
      // API returns: { member_id, sidebar_permissions: string[], available_options: string[] }
      const optionsArray = Array.isArray(data?.available_options)
        ? data.available_options
        : [];
      const EXTRA_KEYS = ['admin_playground'];
      const merged = [...optionsArray, ...EXTRA_KEYS.filter(k => !optionsArray.includes(k))];
      const normalizedOptions = merged.map((k) =>
        k === 'admin_playground'
          ? { key: 'admin_playground', label: 'Admin Playground' }
          : { key: k, label: humanizeSidebarKey(k) }
      );
      const currentPerms = Array.isArray(data?.sidebar_permissions)
        ? data.sidebar_permissions
        : [];
      setSidebarOptions(normalizedOptions);
      setSidebarPerms(currentPerms);
    } catch (err) {
      console.error('Failed to load sidebar permissions:', err);
      setSidebarError(err.message || 'Failed to load sidebar permissions');
      setSidebarOptions([]);
      setSidebarPerms([]);
    } finally {
      setSidebarLoading(false);
    }
  };

  const closeSidebarModal = () => {
    setSidebarModal({ open: false, member: null });
    setSidebarOptions([]);
    setSidebarPerms([]);
    setSidebarError('');
  };

  const toggleSidebarPerm = (key) => {
    setSidebarPerms((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key],
    );
  };

  const handleSaveSidebarPerms = async () => {
    const member = sidebarModal.member;
    if (!member?.id || !companyCode) return;
    try {
      setSidebarLoading(true);
      setSidebarError('');
      await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(
          companyCode,
        )}/members/${member.id}/sidebar-permissions`,
        {
          method: 'PUT',
          body: JSON.stringify({
            // Always send array; empty array means revoke all sidebar access
            sidebar_permissions: Array.isArray(sidebarPerms) ? sidebarPerms : [],
          }),
        },
      );
      closeSidebarModal();
      // Refresh list so the table reflects updated sidebar_permissions if backend includes them
      fetchMembers();
    } catch (err) {
      console.error('Failed to save sidebar permissions:', err);
      setSidebarError(err.message || 'Failed to save sidebar permissions');
    } finally {
      setSidebarLoading(false);
    }
  };

  const [confirmModal, setConfirmModal] = useState({
    open: false,
    mode: 'deactivate',
    member: null,
  });

  const openToggleConfirm = (member, mode) => {
    setConfirmModal({
      open: true,
      mode,
      member,
    });
  };

  const closeToggleConfirm = () => {
    setConfirmModal({
      open: false,
      mode: 'deactivate',
      member: null,
    });
  };

  const handleConfirmToggleMember = async () => {
    const { member, mode } = confirmModal;
    if (!member || !companyCode) return;

    try {
      setTogglingIds((prev) => new Set(prev).add(member.id));
      setError('');

      if (mode === 'deactivate') {
        await authenticatedFetch(
          `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(
            companyCode,
          )}/members/${member.id}`,
          {
            method: 'DELETE',
          },
        );
      } else {
        await authenticatedFetchJson(`${API_BASE_URL}/admin/members/${member.id}`, {
          method: 'PUT',
          body: JSON.stringify({ is_active: 1 }),
        });
      }

      closeToggleConfirm();
      fetchMembers();
    } catch (err) {
      console.error('Failed to update member status:', err);
      const msg = String(err.message || '');
      if (msg.includes('404')) {
        setError('Member not found in this company');
      } else {
        setError(err.message || 'Failed to update member status');
      }
    } finally {
      setTogglingIds((prev) => {
        const next = new Set(prev);
        if (confirmModal.member?.id) {
          next.delete(confirmModal.member.id);
        }
        return next;
      });
    }
  };

  const showPagination = page > 1 || hasMore;

  if (!isSuperadmin) {
    return (
      <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
        <div className="max-w-3xl">
          <div className="flex items-center gap-2 mb-2">
            <Shield className="w-5 h-5 text-[#9ca3af]" />
            <h1 className="text-xl font-semibold text-[#8f1cf7]">Company members</h1>
          </div>
          <div className="bg-[#25262A] border border-[#383838] rounded-lg p-5">
            <p className="text-sm text-[#9ca3af]">
              You don&apos;t have access to manage company members. This page is visible only to users
              with the<span className="font-semibold"> superadmin</span> role.
            </p>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
      <div className="max-w-6xl mx-auto space-y-6">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Users className="w-5 h-5 text-[#9ca3af]" />
            <div>
              <h1 className="text-xl font-semibold text-[#8f1cf7]">
                Members for company: {companyCode || '—'}
              </h1>
              <p className="text-sm text-[#9ca3af]">
                Add or deactivate members in this company (superadmin only).
              </p>
            </div>
          </div>
          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => navigate('/superadmin/companies')}
              className="px-3 py-1.5 text-xs font-medium text-[#9ca3af] border border-[#383838] rounded-md hover:bg-[#2d2f34] transition-colors"
            >
              Back to companies
            </button>
          </div>
        </div>

        {error && (
          <div className="bg-red-900/20 border border-red-800/40 text-red-400 text-sm rounded-md px-4 py-3">
            {error}
          </div>
        )}

        <div className="bg-[#25262A] border border-[#383838] rounded-lg p-5">
          <h2 className="text-sm font-semibold text-[#E5E7EB] mb-4">Add member</h2>
          <form onSubmit={handleAddMember} className="grid grid-cols-1 md:grid-cols-6 gap-3">
            <input
              className="border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
              placeholder="Name"
              value={newMember.name}
              onChange={(e) => setNewMember((p) => ({ ...p, name: e.target.value }))}
              required
            />
            <input
              className="border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
              placeholder="Email"
              type="email"
              value={newMember.email}
              onChange={(e) => setNewMember((p) => ({ ...p, email: e.target.value }))}
              required
            />
            <input
              className="border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
              placeholder="Password (min 6 characters)"
              type="password"
              value={newMember.pass}
              onChange={(e) => setNewMember((p) => ({ ...p, pass: e.target.value }))}
              required
            />
            <div className="relative" ref={rolesDropdownRef}>
              <button
                type="button"
                onClick={() => {
                  setShowRolesDropdown(!showRolesDropdown);
                  if (!showRolesDropdown) setRoleSearchInput('');
                }}
                className="w-full flex items-center justify-between border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] hover:bg-[#2d2f34] transition-colors"
              >
                <span className="text-[#E5E7EB]">
                  {selectedRoles.length > 0
                    ? `${selectedRoles.length} role${selectedRoles.length > 1 ? 's' : ''} selected`
                    : 'Select roles'}
                </span>
                <ChevronDown
                  className={`w-4 h-4 text-[#9ca3af] transition-transform ${
                    showRolesDropdown ? 'transform rotate-180' : ''
                  }`}
                />
              </button>
              {showRolesDropdown && (
                <div className="absolute z-10 w-full mt-1 bg-[#25262A] border border-[#383838] rounded-md shadow-lg max-h-72 overflow-hidden flex flex-col">
                  <div className="p-2 border-b border-[#383838]">
                    <input
                      type="text"
                      placeholder="Search or create role"
                      value={roleSearchInput}
                      onChange={(e) => setRoleSearchInput(e.target.value)}
                      className="w-full border border-[#3a3a42] rounded-md px-3 py-1.5 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a]"
                      autoFocus
                    />
                  </div>
                  {rolesError && (
                    <div className="px-3 py-2 text-sm text-red-400 bg-red-900/20">{rolesError}</div>
                  )}
                  <div className="overflow-y-auto max-h-48">
                    {rolesLoading ? (
                      <div className="px-3 py-4 text-sm text-[#9ca3af] text-center">
                        Loading roles…
                      </div>
                    ) : (
                      <>
                        {(() => {
                          const searchLower = roleSearchInput.trim().toLowerCase();
                          const filtered = searchLower
                            ? availableRoles.filter((r) =>
                                r.name.toLowerCase().includes(searchLower),
                              )
                            : availableRoles;
                          const canCreate =
                            roleSearchInput.trim().length >= 2 &&
                            isValidNewRoleName(roleSearchInput) &&
                            !availableRoles.some(
                              (r) =>
                                normalizeRole(r.name) ===
                                normalizeRole(roleSearchInput.trim()),
                            );
                          return (
                            <>
                              {filtered.map((role) => {
                                const isSelected = selectedRoles.includes(role.name);
                                return (
                                  <div
                                    key={role.name}
                                    onClick={() => toggleRole(role.name)}
                                    className="flex items-center gap-2 px-3 py-2 hover:bg-[#2d2f34] cursor-pointer transition-colors"
                                  >
                                    <div
                                      className={`flex-shrink-0 w-4 h-4 rounded border-2 flex items-center justify-center ${
                                        isSelected
                                          ? 'border-[#8f1cf7] bg-[#8f1cf7]'
                                          : 'border-[#3a3a42] bg-[#1f2024]'
                                      }`}
                                    >
                                      {isSelected && (
                                        <Check className="w-2.5 h-2.5 text-white" />
                                      )}
                                    </div>
                                    <span className="text-sm text-[#E5E7EB] capitalize">
                                      {role.name}
                                    </span>
                                    {typeof role.member_count === 'number' && (
                                      <span className="text-xs text-[#71717a] ml-auto">
                                        {role.member_count}
                                      </span>
                                    )}
                                  </div>
                                );
                              })}
                              {canCreate && (
                                <button
                                  type="button"
                                  onClick={() => handleCreateRole(roleSearchInput)}
                                  disabled={creatingRole}
                                  className="w-full flex items-center gap-2 px-3 py-2 hover:bg-[#8f1cf7]/10 cursor-pointer transition-colors text-left border-t border-[#383838] text-[#8f1cf7] font-medium disabled:opacity-50"
                                >
                                  <Plus className="w-4 h-4" />
                                  Create role &quot;{roleSearchInput.trim()}&quot;
                                  {creatingRole && '…'}
                                </button>
                              )}
                              {!rolesLoading &&
                                availableRoles.length === 0 &&
                                !canCreate && (
                                  <div className="px-3 py-4 text-sm text-[#9ca3af] text-center">
                                    No roles yet. Type a name to create one.
                                  </div>
                                )}
                            </>
                          );
                        })()}
                      </>
                    )}
                  </div>
                </div>
              )}
            </div>
            <label className="flex items-center gap-2 text-xs md:text-sm text-gray-700">
              <input
                type="checkbox"
                checked={!!newMember.can_give_feedback}
                onChange={(e) =>
                  setNewMember((p) => ({ ...p, can_give_feedback: e.target.checked }))
                }
                className="w-4 h-4 text-[#8f1cf7] border-gray-300 rounded focus:ring-[#8f1cf7]"
              />
              <span className="text-[#9ca3af]">Can give AI feedback</span>
            </label>
            <div className="md:col-span-6 flex justify-end">
              <button
                type="submit"
                disabled={creating}
                className="px-4 py-2 text-sm font-medium text-white bg-[#8f1cf7] rounded-md hover:opacity-80 transition disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {creating ? 'Adding...' : 'Add member'}
              </button>
            </div>
          </form>
        </div>

        <div className="bg-[#25262A] border border-[#383838] rounded-lg overflow-hidden">
          <div className="px-5 py-4 border-b border-[#383838] flex flex-wrap items-center gap-3">
            <h2 className="text-sm font-semibold text-[#E5E7EB]">Members</h2>
            <input
              type="text"
              placeholder="Search by name, email, or role..."
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
              className="flex-1 min-w-[200px] max-w-sm border border-[#3a3a42] rounded-md px-3 py-1.5 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a]"
            />
          </div>
          <div className="overflow-x-auto">
            {loading ? (
              <div className="px-5 py-6 text-sm text-[#9ca3af]">Loading members...</div>
            ) : (
              <table className="min-w-full text-sm">
                <thead className="bg-[#1f2024] text-[#E5E7EB]">
                  <tr>
                    <th className="text-left font-medium px-5 py-3">Name</th>
                    <th className="text-left font-medium px-5 py-3">Email</th>
                    <th className="text-left font-medium px-5 py-3">Roles</th>
                    <th className="text-left font-medium px-5 py-3">Feedback access</th>
                    <th className="text-left font-medium px-5 py-3">Status</th>
                    <th className="text-right font-medium px-5 py-3">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#383838]">
                  {members.map((m) => (
                    <tr key={m.id} className="hover:bg-[#2d2f34]">
                      <td className="px-5 py-3 text-[#E5E7EB]">{m.name}</td>
                      <td className="px-5 py-3 text-[#9ca3af]">{m.email}</td>
                      <td className="px-5 py-3 text-[#9ca3af]">
                        {(m.roles || []).join(', ') || (
                          <span className="text-[#71717a]">—</span>
                        )}
                      </td>
                      <td className="px-5 py-3">
                        {m.can_give_feedback === false ? (
                          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-[#2c2d31] text-[#9ca3af]">
                            Disabled
                          </span>
                        ) : (
                          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-emerald-500/15 text-emerald-300">
                            Enabled
                          </span>
                        )}
                      </td>
                      <td className="px-5 py-3 text-[#9ca3af]">
                        {m.status === 'inactive' ? 'inactive' : 'active'}
                      </td>
                      <td className="px-5 py-3 text-right">
                        <div className="inline-flex items-center gap-2">
                          {(() => {
                            const isInactive = m.status === 'inactive';
                            const mode = isInactive ? 'activate' : 'deactivate';
                            const isBusy = togglingIds.has(m.id);
                            return (
                              <button
                                type="button"
                                onClick={() => openToggleConfirm(m, mode)}
                                disabled={isBusy}
                                className={`inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium border rounded-md transition-colors ${
                                  isInactive
                                    ? 'text-green-700 border-green-200 hover:bg-green-50'
                                    : 'text-red-600 border-red-200 hover:bg-red-50'
                                } disabled:opacity-50 disabled:cursor-not-allowed`}
                              >
                                <UserLock className="w-4 h-4" />
                                {isInactive ? 'Activate' : 'Deactivate'}
                              </button>
                            );
                          })()}
                          <button
                            type="button"
                            onClick={() => openEditModal(m)}
                            className="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium border border-[#383838] rounded-md text-[#9ca3af] !bg-transparent hover:bg-[#2d2f34] hover:text-[#E5E7EB] transition-colors"
                          >
                            <Pencil className="w-4 h-4" />
                            Edit
                          </button>
                          <button
                            type="button"
                            onClick={() => openSidebarModal(m)}
                            className="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium border border-[#383838] rounded-md text-[#9ca3af] !bg-transparent hover:bg-[#2d2f34] hover:text-[#E5E7EB] transition-colors"
                          >
                            Sidebar
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                  {!loading && members.length === 0 && (
                    <tr>
                      <td className="px-5 py-6 text-[#9ca3af]" colSpan={5}>
                        No members found.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            )}
          </div>
          {showPagination && (
            <div className="px-5 py-3 border-t border-[#383838] flex items-center justify-between">
              <span className="text-sm text-[#9ca3af]">
                Page {page} • Showing {members.length} of {total || members.length}
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  disabled={page <= 1 || loading}
                  className="px-3 py-1.5 text-sm font-medium text-[#9ca3af] bg-transparent border border-[#383838] rounded-md hover:bg-[#2d2f34] disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Previous
                </button>
                <button
                  type="button"
                  onClick={() => setPage((p) => p + 1)}
                  disabled={!hasMore || loading}
                  className="px-3 py-1.5 text-sm font-medium text-[#9ca3af] bg-transparent border border-[#383838] rounded-md hover:bg-[#2d2f34] disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </div>

        {confirmModal.open && confirmModal.member && (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-black bg-opacity-40">
            <div className="bg-[#25262A] border border-[#383838] rounded-lg shadow-xl w-full max-w-md text-[#E5E7EB]">
              <div className="px-5 py-4 border-b border-[#383838]">
                <h2 className="text-base font-semibold text-[#E5E7EB]">
                  {confirmModal.mode === 'deactivate' ? 'Deactivate member' : 'Activate member'}
                </h2>
              </div>
              <div className="px-5 py-4 space-y-2">
                <p className="text-sm text-[#9ca3af]">
                  {confirmModal.mode === 'deactivate'
                    ? 'Are you sure you want to deactivate this member in this company?'
                    : 'Are you sure you want to activate this member again in this company?'}
                </p>
                <p className="text-sm text-[#9ca3af]">
                  <span className="font-medium">{confirmModal.member.name}</span> (
                  {confirmModal.member.email})
                </p>
              </div>
              <div className="px-5 py-4 border-t border-[#383838] flex items-center justify-end gap-3 bg-[#1f2024]/60">
                <button
                  type="button"
                  onClick={closeToggleConfirm}
                  className="px-4 py-2 text-sm font-medium text-[#9ca3af] bg-transparent border border-[#383838] rounded-md hover:bg-[#2d2f34] transition-colors"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleConfirmToggleMember}
                  className={`px-4 py-2 text-sm font-medium text-white rounded-md transition-colors ${
                    confirmModal.mode === 'deactivate'
                      ? 'bg-red-600 hover:bg-red-700'
                      : 'bg-green-600 hover:bg-green-700'
                  }`}
                >
                  {confirmModal.mode === 'deactivate' ? 'Deactivate' : 'Activate'}
                </button>
              </div>
            </div>
          </div>
        )}

        {sidebarModal.open && sidebarModal.member && (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-black bg-opacity-40">
            <div className="bg-[#25262A] border border-[#383838] rounded-lg shadow-xl w-full max-w-md text-[#E5E7EB]">
              <div className="px-5 py-4 border-b border-[#383838] flex items-center justify-between">
                <div>
                  <h2 className="text-base font-semibold text-[#E5E7EB]">
                    Sidebar access
                  </h2>
                  <p className="text-xs text-[#9ca3af]">
                    {sidebarModal.member.name} ({sidebarModal.member.email})
                  </p>
                </div>
                <button
                  type="button"
                  onClick={closeSidebarModal}
                  className="text-[#9ca3af] hover:text-[#E5E7EB] transition-colors"
                >
                  <span className="sr-only">Close</span>
                  ×
                </button>
              </div>
              <div className="px-5 py-4 space-y-3">
                {sidebarError && (
                  <div className="text-xs text-red-400 bg-red-900/20 border border-red-800/40 rounded px-3 py-2">
                    {sidebarError}
                  </div>
                )}
                {sidebarLoading ? (
                  <div className="text-sm text-[#9ca3af]">Loading sidebar options...</div>
                ) : sidebarOptions.length > 0 ? (
                  <div className="flex flex-col gap-2">
                    {sidebarOptions.map(({ key, label }) => (
                      <label
                        key={key}
                        className="flex items-start gap-3 px-3 py-2 rounded border border-[#383838] text-xs text-[#9ca3af] cursor-pointer hover:bg-[#2d2f34]"
                      >
                        <div className="pt-0.5">
                          <input
                            type="checkbox"
                            className="w-3 h-3 text-[#8f1cf7] border-[#3a3a42] rounded"
                            checked={sidebarPerms.includes(key)}
                            onChange={() => toggleSidebarPerm(key)}
                          />
                        </div>
                        <div className="flex flex-col">
                          <span className="text-xs font-medium text-[#E5E7EB]">
                            {label ?? key}
                          </span>
                          <span className="text-[11px] text-[#71717a] mt-0.5">
                            Controls whether this member can see the &quot;{label ?? key}&quot; section in
                            the sidebar.
                          </span>
                        </div>
                      </label>
                    ))}
                  </div>
                ) : (
                  <div className="text-xs text-[#9ca3af]">
                    No sidebar sections available for configuration.
                  </div>
                )}
              </div>
              <div className="px-5 py-4 border-t border-[#383838] flex items-center justify-end gap-3 bg-[#1f2024]/60">
                <button
                  type="button"
                  onClick={closeSidebarModal}
                  className="px-4 py-2 text-sm font-medium text-[#9ca3af] bg-transparent border border-[#383838] rounded-md hover:bg-[#2d2f34] transition-colors"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleSaveSidebarPerms}
                  disabled={sidebarLoading}
                  className="px-4 py-2 text-sm font-medium text-white bg-[#8f1cf7] rounded-md hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                >
                  Save
                </button>
              </div>
            </div>
          </div>
        )}
        {editModal.open && editModal.member && (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-black bg-opacity-40">
            <div className="bg-[#25262A] border border-[#383838] rounded-lg shadow-xl w-full max-w-xl text-[#E5E7EB]">
              <div className="px-5 py-4 border-b border-[#383838] flex items-center justify-between">
                <div>
                  <h2 className="text-base font-semibold text-[#E5E7EB]">Edit member</h2>
                  <p className="text-xs text-[#9ca3af]">
                    {editModal.member.name} ({editModal.member.email})
                  </p>
                </div>
                <button
                  type="button"
                  onClick={closeEditModal}
                  className="text-[#9ca3af] hover:text-[#E5E7EB] transition-colors"
                >
                  <span className="sr-only">Close</span>
                  ×
                </button>
              </div>

              <div className="px-5 py-4 space-y-4">
                {editModal.error && (
                  <div className="text-xs text-red-400 bg-red-900/20 border border-red-800/40 rounded px-3 py-2">
                    {editModal.error}
                  </div>
                )}
                <div>
                  <label className="block text-xs font-medium text-[#9ca3af] mb-1">Name</label>
                  <input
                    type="text"
                    value={editModal.form.name}
                    onChange={(e) =>
                      setEditModal((prev) => ({
                        ...prev,
                        form: { ...prev.form, name: e.target.value },
                      }))
                    }
                    className="w-full border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB]"
                  />
                </div>

                <div>
                  <label className="block text-xs font-medium text-[#9ca3af] mb-1">Email</label>
                  <input
                    type="email"
                    value={editModal.form.email}
                    onChange={(e) =>
                      setEditModal((prev) => ({
                        ...prev,
                        form: { ...prev.form, email: e.target.value },
                      }))
                    }
                    className="w-full border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB]"
                  />
                </div>

                <div>
                  <label className="block text-xs font-medium text-[#9ca3af] mb-1">
                    Password (optional)
                  </label>
                  <div className="relative">
                    <input
                      type={showEditPassword ? 'text' : 'password'}
                      value={editModal.form.password}
                      onChange={(e) =>
                        setEditModal((prev) => ({
                          ...prev,
                          form: { ...prev.form, password: e.target.value },
                        }))
                      }
                      placeholder="Leave empty to keep current password"
                      className="w-full border border-[#3a3a42] rounded-md px-3 py-2 pr-10 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a]"
                    />
                    <button
                      type="button"
                      onClick={() => setShowEditPassword((v) => !v)}
                      className="absolute inset-y-0 right-0 px-3 text-[#9ca3af] hover:text-[#E5E7EB]"
                      aria-label={showEditPassword ? 'Hide password' : 'Show password'}
                      title={showEditPassword ? 'Hide password' : 'Show password'}
                    >
                      {showEditPassword ? (
                        <EyeOff className="w-4 h-4" />
                      ) : (
                        <Eye className="w-4 h-4" />
                      )}
                    </button>
                  </div>
                </div>

                <div>
                  <label className="block text-xs font-medium text-[#9ca3af] mb-1">Roles</label>
                  <div className="border border-[#383838] rounded-md p-2 max-h-40 overflow-y-auto space-y-1 bg-[#1f2024]">
                    {availableRoles.length === 0 ? (
                      <div className="text-xs text-[#9ca3af]">No roles loaded.</div>
                    ) : (
                      availableRoles.map((role) => {
                        const checked = editModal.form.roles.includes(role.name);
                        return (
                          <label
                            key={role.name}
                            className="flex items-center gap-2 text-sm text-[#9ca3af] cursor-pointer"
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={() => toggleEditRole(role.name)}
                              className="w-4 h-4 text-[#8f1cf7] border-[#3a3a42] rounded"
                            />
                            <span>{role.name}</span>
                          </label>
                        );
                      })
                    )}
                  </div>
                </div>

                <label className="flex items-center gap-2 text-sm text-[#9ca3af]">
                  <input
                    type="checkbox"
                    checked={!!editModal.form.can_give_feedback}
                    onChange={(e) =>
                      setEditModal((prev) => ({
                        ...prev,
                        form: { ...prev.form, can_give_feedback: e.target.checked },
                      }))
                    }
                    className="w-4 h-4 text-[#8f1cf7] border-[#3a3a42] rounded"
                  />
                  Can give AI feedback
                </label>

                <label className="flex items-center gap-2 text-sm text-[#9ca3af]">
                  <input
                    type="checkbox"
                    checked={!!editModal.form.is_active}
                    onChange={(e) =>
                      setEditModal((prev) => ({
                        ...prev,
                        form: { ...prev.form, is_active: e.target.checked },
                      }))
                    }
                    className="w-4 h-4 text-[#8f1cf7] border-[#3a3a42] rounded"
                  />
                  Active member
                </label>
              </div>

              <div className="px-5 py-4 border-t border-[#383838] flex items-center justify-end gap-3 bg-[#1f2024]/60">
                <button
                  type="button"
                  onClick={closeEditModal}
                  className="px-4 py-2 text-sm font-medium text-[#9ca3af] bg-transparent border border-[#383838] rounded-md hover:bg-[#2d2f34] transition-colors"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleSaveMemberEdit}
                  disabled={editModal.saving}
                  className="px-4 py-2 text-sm font-medium text-white bg-[#8f1cf7] rounded-md hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                >
                  {editModal.saving ? 'Saving...' : 'Save changes'}
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
};

export default SuperadminCompanyMembersPage;

