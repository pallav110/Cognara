import React, { useState } from 'react';
import { X } from 'lucide-react';
import ConnectionSharingFields from './ConnectionSharingFields';
import { useUpdateConnectionPermissionsMutation } from '../store/api/connectionsApi';

const ConnectionPermissionsModal = ({ connection, onClose, onSaved }) => {
  const [visibility, setVisibility] = useState(connection?.visibility || 'personal');
  const [rolePermissions, setRolePermissions] = useState(
    Array.isArray(connection?.role_permissions) ? connection.role_permissions : []
  );
  const [error, setError] = useState('');
  const [updatePermissions, { isLoading }] = useUpdateConnectionPermissionsMutation();

  const handleSave = async () => {
    setError('');
    try {
      await updatePermissions({
        id: connection.id,
        visibility,
        role_permissions: rolePermissions,
      }).unwrap();
      onSaved?.();
      onClose();
    } catch (err) {
      setError(err?.data?.detail || err?.error || 'Failed to update sharing settings');
    }
  };

  if (!connection) return null;

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50" onClick={onClose}>
      <div
        className="bg-[#1f2024] border border-[#383838] rounded-2xl p-6 max-w-lg w-full mx-4 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-4">
          <div>
            <h3 className="text-base font-semibold text-white">Sharing settings</h3>
            <p className="text-xs text-gray-400 mt-0.5">{connection.connectionName}</p>
          </div>
          <button onClick={onClose} className="text-gray-400 hover:text-white transition-colors">
            <X size={18} />
          </button>
        </div>

        <ConnectionSharingFields
          visibility={visibility}
          rolePermissions={rolePermissions}
          onVisibilityChange={setVisibility}
          onRolePermissionsChange={setRolePermissions}
        />

        {error && <p className="text-xs text-red-400 mt-3">{error}</p>}

        <div className="flex justify-end gap-3 mt-6">
          <button
            onClick={onClose}
            className="px-4 py-2 text-sm text-white bg-[#25262A] border border-[#383838] rounded-lg hover:bg-[#2d2f34] transition-colors"
          >
            Cancel
          </button>
          <button
            onClick={handleSave}
            disabled={isLoading}
            className="px-4 py-2 text-sm text-white bg-[#8E51FF] rounded-lg hover:bg-[#7c3aed] transition-colors disabled:opacity-50"
          >
            {isLoading ? 'Saving…' : 'Save'}
          </button>
        </div>
      </div>
    </div>
  );
};

export default ConnectionPermissionsModal;
