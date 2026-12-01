import React, { useEffect, useMemo, useState } from 'react';
import { Check } from 'lucide-react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';

const SYSTEM_ROLES = new Set(['admin', 'superadmin', 'viewer']);

/**
 * Admin sharing controls: visibility toggle + role_permissions multi-select.
 * Mirrors dashboard visible_roles UX.
 */
const ConnectionSharingFields = ({
  visibility,
  rolePermissions = [],
  onVisibilityChange,
  onRolePermissionsChange,
  disabled = false,
  showVisibility = true,
}) => {
  const [availableRoles, setAvailableRoles] = useState([]);
  const [rolesLoading, setRolesLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await authenticatedFetchJson(`${API_BASE_URL}/roles`, { method: 'GET' });
        if (!cancelled) {
          const roles = Array.isArray(data?.roles) ? data.roles : [];
          setAvailableRoles(roles.filter((r) => !SYSTEM_ROLES.has(String(r || '').toLowerCase())));
        }
      } catch {
        if (!cancelled) setAvailableRoles([]);
      } finally {
        if (!cancelled) setRolesLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, []);

  const selectedSet = useMemo(() => new Set(rolePermissions), [rolePermissions]);

  const toggleRole = (role) => {
    if (disabled) return;
    const next = selectedSet.has(role)
      ? rolePermissions.filter((r) => r !== role)
      : [...rolePermissions, role];
    onRolePermissionsChange(next);
  };

  return (
    <div className="space-y-4">
      {showVisibility && (
        <div>
          <p className="text-sm font-medium text-white mb-2">Sharing</p>
          <div className="space-y-2">
            <label className={`flex items-start gap-2.5 p-3 rounded-lg border cursor-pointer transition-colors ${visibility === 'personal' ? 'border-[#8E51FF] bg-[#8E51FF]/10' : 'border-[#383838] bg-[#15161A]'} ${disabled ? 'opacity-60 cursor-not-allowed' : 'hover:border-[#4b4d55]'}`}>
              <input
                type="radio"
                name="connection-visibility"
                value="personal"
                checked={visibility === 'personal'}
                onChange={() => onVisibilityChange('personal')}
                disabled={disabled}
                className="mt-0.5"
              />
              <div>
                <span className="text-sm text-white">Personal</span>
                <p className="text-xs text-gray-400 mt-0.5">Only you and explicitly granted users/roles can access.</p>
              </div>
            </label>
            <label className={`flex items-start gap-2.5 p-3 rounded-lg border cursor-pointer transition-colors ${visibility === 'company_shared' ? 'border-[#8E51FF] bg-[#8E51FF]/10' : 'border-[#383838] bg-[#15161A]'} ${disabled ? 'opacity-60 cursor-not-allowed' : 'hover:border-[#4b4d55]'}`}>
              <input
                type="radio"
                name="connection-visibility"
                value="company_shared"
                checked={visibility === 'company_shared'}
                onChange={() => onVisibilityChange('company_shared')}
                disabled={disabled}
                className="mt-0.5"
              />
              <div>
                <span className="text-sm text-white">Company shared</span>
                <p className="text-xs text-gray-400 mt-0.5">All company members can query this connection (read).</p>
              </div>
            </label>
          </div>
        </div>
      )}

      <div>
        <p className="text-sm font-medium text-white mb-1">Role access</p>
        <p className="text-xs text-gray-400 mb-2">Optional narrowing — members with these roles get read access.</p>
        {rolesLoading ? (
          <p className="text-xs text-gray-500">Loading roles…</p>
        ) : availableRoles.length === 0 ? (
          <p className="text-xs text-gray-500">No custom roles available.</p>
        ) : (
          <div className="flex flex-wrap gap-2">
            {availableRoles.map((role) => {
              const isSelected = selectedSet.has(role);
              return (
                <button
                  key={role}
                  type="button"
                  onClick={() => toggleRole(role)}
                  disabled={disabled}
                  className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs border transition-colors ${
                    isSelected
                      ? 'border-[#8E51FF] bg-[#8E51FF]/15 text-[#c4b5fd]'
                      : 'border-[#383838] bg-[#15161A] text-gray-300 hover:border-[#4b4d55]'
                  } ${disabled ? 'opacity-60 cursor-not-allowed' : ''}`}
                >
                  <span className={`w-3.5 h-3.5 rounded flex items-center justify-center border ${isSelected ? 'bg-[#8E51FF] border-[#8E51FF]' : 'border-[#4b4d55]'}`}>
                    {isSelected && <Check className="w-2.5 h-2.5 text-white" />}
                  </span>
                  <span className="capitalize">{role}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
};

export default ConnectionSharingFields;
