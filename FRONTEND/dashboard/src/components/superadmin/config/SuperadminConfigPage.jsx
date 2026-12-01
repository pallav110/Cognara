import React, { useEffect, useMemo, useState } from 'react';
import { useAuth } from '../../../contexts/AuthContext';
import { API_BASE_URL } from '../../../config/api';
import { authenticatedFetchJson } from '../../../utils/authenticatedFetch';
import { Settings as SettingsIcon, Shield, Save, ChevronDown, X, Eye, EyeOff } from 'lucide-react';
import { showToast } from '../../../utils/toastUtils';

const normalizeRole = (r) => String(r || '').trim().toLowerCase();

const SuperadminConfigPage = () => {
  const { user } = useAuth();

  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => normalizeRole(r) === 'superadmin');
  }, [user]);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [settings, setSettings] = useState([]);

  // Accordion state (collapsed by default)
  const [openCategories, setOpenCategories] = useState({});

  // Per-key edit modal
  const [editModal, setEditModal] = useState({
    open: false,
    setting: null,
    draftValue: '',
  });

  // Legacy draft state (kept to avoid breaking existing helper functions)
  // The new UI edits values only inside the per-key modal.
  const [draftByKey, setDraftByKey] = useState({});
  const [originalValueByKey, setOriginalValueByKey] = useState({});
  const [savingCategory, setSavingCategory] = useState(null);

  const [savingKey, setSavingKey] = useState(null);
  const [showEditValue, setShowEditValue] = useState(false);

  const TRUNCATE_SIDE_MAX = 10;
  const ELLIPSIS_MID = '....';

  const truncateMiddle = (raw) => {
    const s = raw === null || raw === undefined ? '' : String(raw);
    if (!s) return '';

    // Keep it readable: if it's not long, don't truncate.
    if (s.length <= TRUNCATE_SIDE_MAX) return s;

    // Avoid overlap if the string is only "moderately" long.
    if (s.length <= TRUNCATE_SIDE_MAX * 2 + ELLIPSIS_MID.length) return s;

    const head = s.slice(0, TRUNCATE_SIDE_MAX);
    const tail = s.slice(-TRUNCATE_SIDE_MAX);
    return `${head}${ELLIPSIS_MID}${tail}`;
  };

  const getFullCurrentValue = (setting) => {
    if (!setting) return '';
    if (setting.is_secret) return setting.masked_value || '';
    return setting.value === null || setting.value === undefined ? '' : String(setting.value);
  };

  // For comparison in the edit modal (non-secret only).
  const getOriginalEditValueForComparison = (setting) => {
    if (!setting || setting.is_secret) return '';
    const v = setting.value;
    if (v === null || v === undefined) return '';
    if (setting.value_type === 'bool') return v ? 'true' : 'false';
    return String(v);
  };

  const isValidIntString = (raw) => {
    const s = String(raw ?? '').trim();
    if (!s) return false;
    const n = Number(s);
    return Number.isInteger(n);
  };

  const openEditModal = (setting) => {
    if (!setting) return;
    setShowEditValue(false);
    setEditModal({
      open: true,
      setting,
      draftValue: getOriginalEditValueForComparison(setting),
    });
  };

  const closeEditModal = () => {
    setShowEditValue(false);
    setEditModal({ open: false, setting: null, draftValue: '' });
  };

  const handleSaveKey = async () => {
    const setting = editModal.setting;
    if (!setting) return;

    const rawDraft = editModal.draftValue ?? '';
    const draft = String(rawDraft);
    const valueType = setting.value_type || 'string';

    let valueToSend;

    if (setting.is_secret) {
      const next = draft.trim();
      if (!next) {
        showToast('GENERIC_ERROR', 'Please paste a new value for this secret.');
        return;
      }
      valueToSend = next;
    } else if (valueType === 'bool') {
      if (draft !== 'true' && draft !== 'false') {
        showToast('GENERIC_ERROR', 'Please choose true or false.');
        return;
      }
      valueToSend = draft === 'true';
    } else if (valueType === 'int') {
      if (!isValidIntString(draft)) {
        showToast('GENERIC_ERROR', 'Value must be an integer.');
        return;
      }
      valueToSend = Number(draft.trim());
    } else {
      const next = draft.trim();
      if (!next) {
        showToast('GENERIC_ERROR', 'Please enter a value.');
        return;
      }
      valueToSend = next;
    }

    const key = setting.key;
    try {
      setSavingKey(key);
      await authenticatedFetchJson(`${API_BASE_URL}/superadmin/runtime-settings`, {
        method: 'PUT',
        body: JSON.stringify({ settings: [{ key, value: valueToSend }] }),
      });

      showToast('GENERIC_SUCCESS', `Saved ${setting.label || key}`);
      closeEditModal();
      await fetchRuntimeSettings();
    } catch (err) {
      console.error('Failed to save runtime setting:', err);
      showToast('GENERIC_ERROR', err?.message || `Failed to save ${setting.label || key}`);
    } finally {
      setSavingKey(null);
    }
  };

  const fetchRuntimeSettings = async () => {
    try {
      setLoading(true);
      setError('');

      const data = await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/runtime-settings`,
        { method: 'GET' },
      );

      const list = Array.isArray(data?.settings) ? data.settings : [];
      setSettings(list);
    } catch (err) {
      console.error('Failed to load runtime settings:', err);
      setError(err?.message || 'Failed to load runtime settings');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (!isSuperadmin) {
      setLoading(false);
      return;
    }
    // Small delay to avoid flashing if auth is still initializing.
    const t = setTimeout(() => fetchRuntimeSettings(), 200);
    return () => clearTimeout(t);
  }, [isSuperadmin]);

  const categories = useMemo(() => {
    const order = [];
    const map = new Map();
    settings.forEach((s) => {
      const cat = (s.category || 'general').trim();
      if (!map.has(cat)) {
        map.set(cat, []);
        order.push(cat);
      }
      map.get(cat).push(s);
    });
    return order.map((cat) => ({ category: cat, items: map.get(cat) || [] }));
  }, [settings]);

  const isNonSecretChanged = (setting) => {
    const key = setting.key;
    const original = originalValueByKey[key] ?? '';
    const draft = draftByKey[key] ?? '';
    // If user cleared the input (draft is empty), we treat it as "no change"
    // to avoid exposing an explicit "clear" control.
    if (String(draft).trim().length === 0) return false;
    return String(draft) !== String(original);
  };

  const isSecretChanged = (setting) => {
    const key = setting.key;
    const draft = draftByKey[key] ?? '';
    const hasNewValue = String(draft).trim().length > 0;
    return hasNewValue;
  };

  const categoryHasChanges = (catItems) => {
    return catItems.some((s) => (s.is_secret ? isSecretChanged(s) : isNonSecretChanged(s)));
  };

  const handleChangeDraft = (key, value) => {
    setDraftByKey((prev) => ({ ...prev, [key]: value }));
  };

  const buildCategoryPayload = (catItems) => {
    const payloadSettings = [];

    catItems.forEach((setting) => {
      const key = setting.key;

      if (setting.is_secret) {
        const nextVal = String(draftByKey[key] ?? '').trim();
        if (nextVal.length > 0) {
          payloadSettings.push({ key, value: nextVal });
        }
        return;
      }

      // Non-secret
      const nextVal = draftByKey[key] ?? '';
      const original = originalValueByKey[key] ?? '';
      const nextStr = String(nextVal ?? '');

      if (nextStr === original) return;
      if (nextStr.trim().length === 0) return;
      payloadSettings.push({ key, value: nextStr });
    });

    return { settings: payloadSettings };
  };

  const handleSaveCategory = async (catItems) => {
    const category = catItems?.[0]?.category || 'settings';

    if (!categoryHasChanges(catItems)) {
      return;
    }

    try {
      setSavingCategory(category);
      const body = buildCategoryPayload(catItems);

      const payloadCount = Array.isArray(body?.settings) ? body.settings.length : 0;
      if (payloadCount === 0) return;

      await authenticatedFetchJson(`${API_BASE_URL}/superadmin/runtime-settings`, {
        method: 'PUT',
        body: JSON.stringify(body),
      });

      showToast('GENERIC_SUCCESS', `Saved ${category} settings`);
      await fetchRuntimeSettings();
    } catch (err) {
      console.error('Failed to save runtime settings:', err);
      showToast('GENERIC_ERROR', err?.message || `Failed to save ${category} settings`);
    } finally {
      setSavingCategory(null);
    }
  };

  if (!isSuperadmin) {
    return (
      <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
        <div className="max-w-3xl">
          <div className="flex items-center gap-2 mb-2">
            <Shield className="w-5 h-5 text-[#9ca3af]" />
            <h1 className="text-xl font-semibold text-[#8f1cf7]">Config</h1>
          </div>
          <div className="bg-[#25262A] border border-[#383838] rounded-lg p-5">
            <p className="text-sm text-[#9ca3af]">
              You do not have access to runtime config. This page is visible only to users with the{' '}
              <span className="font-semibold"> superadmin</span> role.
            </p>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
      <div className="max-w-6xl mx-auto space-y-6">
        <div className="flex items-start justify-between gap-4">
          <div className="flex items-center gap-2">
            <SettingsIcon className="w-5 h-5 text-[#9ca3af]" />
            <div>
              <h1 className="text-xl font-semibold text-[#8f1cf7]">Runtime Config</h1>
              <p className="text-sm text-[#9ca3af]">Manage third-party integration settings (superadmin only).</p>
            </div>
          </div>
        </div>

        {loading && (
          <div className="text-sm text-[#9ca3af]">Loading runtime settings...</div>
        )}

        {error && (
          <div className="bg-red-900/20 border border-red-800/40 text-red-400 text-sm rounded-md px-4 py-3">
            {error}
          </div>
        )}

        {!loading && !error && categories.map((cat) => {
          const isOpen = openCategories[cat.category] === true;
          return (
            <div key={cat.category} className="bg-[#25262A] border border-[#383838] rounded-lg p-5">
              <div className="flex items-start justify-between gap-4 mb-4">
                <button
                  type="button"
                  onClick={() => {
                    setOpenCategories((prev) => ({
                      ...prev,
                      [cat.category]: !isOpen,
                    }));
                  }}
                  className="flex items-start gap-3 flex-1 text-left"
                >
                  <ChevronDown
                    className={`w-4 h-4 mt-1 text-[#9ca3af] transition-transform ${isOpen ? 'rotate-180' : ''}`}
                  />
                  <div>
                    <h2 className="text-sm font-semibold text-[#E5E7EB]">{cat.category}</h2>
                    <p className="text-xs text-[#9ca3af]">{cat.items.length} setting(s)</p>
                  </div>
                </button>
              </div>

              {isOpen && (
                <table className="min-w-full text-sm border border-[#383838] rounded-lg overflow-hidden bg-[#25262A]">
                  <tbody className="divide-y divide-[#383838]">
                  {cat.items.map((setting) => {
                  const key = setting.key;
                  const isSecret = !!setting.is_secret;
                  const fullCurrentVal = getFullCurrentValue(setting);
                  const currentDisplay = isSecret
                    ? (fullCurrentVal ? truncateMiddle(fullCurrentVal) : 'Not configured')
                    : (fullCurrentVal ? truncateMiddle(fullCurrentVal) : 'Not configured');

                  if (isSecret) {
                    return (
                      <tr key={key} className="bg-[#25262A] hover:bg-[#2d2f34] transition-colors">
                        <td className="px-4 py-3 align-top">
                          <div className="flex items-center gap-2">
                            <span className="text-xs font-medium text-[#E5E7EB]">{setting.label}</span>
                            <span className="text-[11px] px-2 py-0.5 rounded border border-[#383838] text-[#9ca3af] bg-[#1f2024]">
                              Secret
                            </span>
                          </div>
                          {setting.description ? (
                            <p className="text-xs text-[#9ca3af] mt-1">{setting.description}</p>
                          ) : null}
                        </td>
                        <td className="px-4 py-3 align-top">
                          <div className="flex items-center justify-between gap-3">
                            <div className="text-xs text-[#9ca3af]">
                              <span className="text-[#71717a] mr-2">Current:</span>
                              <span className="font-mono">{currentDisplay}</span>
                            </div>
                            <button
                              type="button"
                              onClick={() => openEditModal(setting)}
                              disabled={savingKey === key}
                              className="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium border border-[#383838] rounded-md text-[#9ca3af] !bg-transparent hover:bg-[#2d2f34] hover:text-[#E5E7EB] transition-colors disabled:opacity-50"
                            >
                              {savingKey === key ? 'Saving...' : 'Edit'}
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  }

                  // Non-secret
                  return (
                    <tr key={key} className="bg-[#25262A] hover:bg-[#2d2f34] transition-colors">
                      <td className="px-4 py-3 align-top">
                        <div className="flex items-center gap-2">
                          <span className="text-xs font-medium text-[#E5E7EB]">{setting.label}</span>
                        </div>
                        {setting.description ? (
                          <p className="text-xs text-[#9ca3af] mt-1">{setting.description}</p>
                        ) : null}
                      </td>
                      <td className="px-4 py-3 align-top">
                        <div className="flex items-center justify-between gap-3 text-xs text-[#9ca3af]">
                          <div>
                            <span className="text-[#71717a] mr-2">Current:</span>
                            <span className="font-mono">{currentDisplay}</span>
                          </div>
                          <button
                            type="button"
                            onClick={() => openEditModal(setting)}
                            disabled={savingKey === key}
                            className="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium border border-[#383838] rounded-md text-[#9ca3af] !bg-transparent hover:bg-[#2d2f34] hover:text-[#E5E7EB] transition-colors disabled:opacity-50"
                          >
                            {savingKey === key ? 'Saving...' : 'Edit'}
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                  })}
                  </tbody>
                </table>
              )}
            </div>
          );
        })}
      </div>

      {editModal.open && editModal.setting && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center">
          <div
            className="absolute inset-0 bg-black/40"
            onClick={closeEditModal}
          />
          <div className="relative w-full max-w-2xl bg-[#25262A] rounded-lg border border-[#383838] shadow-2xl text-[#E5E7EB]">
            <div className="flex items-center justify-between gap-4 px-4 py-3 border-b border-[#383838]">
              <div className="min-w-0">
                <div className="text-sm font-semibold text-[#E5E7EB] truncate">
                  {editModal.setting.label}
                </div>
                <div className="text-[11px] text-[#9ca3af] font-mono mt-0.5">
                  {editModal.setting.key}
                </div>
              </div>
              <button
                type="button"
                onClick={closeEditModal}
                className="p-2 rounded-md hover:bg-[#2d2f34] text-[#9ca3af]"
                aria-label="Close modal"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="px-4 py-4 space-y-4">
              <div>
                <div className="text-xs font-semibold text-[#9ca3af] mb-2">Current</div>
                <pre className="whitespace-pre-wrap break-words text-sm font-mono text-[#E5E7EB] bg-[#1f2024] border border-[#383838] rounded-md p-3">
                  {getFullCurrentValue(editModal.setting) || 'Not configured'}
                </pre>
              </div>

              {editModal.setting.is_secret ? (
                <div>
                  <label className="block text-xs font-semibold text-[#9ca3af] mb-2">
                    New value
                  </label>
                  <div className="relative">
                    <input
                      type={showEditValue ? 'text' : 'password'}
                      value={editModal.draftValue}
                      onChange={(e) => setEditModal((p) => ({ ...p, draftValue: e.target.value }))}
                      placeholder="Paste new secret value"
                      className="w-full border border-[#3a3a42] rounded-md pl-3 pr-10 py-2 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a] focus:outline-none focus:ring-2 focus:ring-[#8E51FF] focus:border-[#8E51FF]"
                    />
                    <button
                      type="button"
                      onClick={() => setShowEditValue((v) => !v)}
                      className="absolute inset-y-0 right-0 px-3 flex items-center text-[#9ca3af] hover:text-[#E5E7EB]"
                      aria-label={showEditValue ? 'Hide value' : 'Show value'}
                      title={showEditValue ? 'Hide' : 'Show'}
                    >
                      {showEditValue ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                    </button>
                  </div>
                </div>
              ) : editModal.setting.value_type === 'bool' ? (
                <div>
                  <label className="block text-xs font-semibold text-[#9ca3af] mb-2">
                    Set to
                  </label>
                  <select
                    value={editModal.draftValue}
                    onChange={(e) => setEditModal((p) => ({ ...p, draftValue: e.target.value }))}
                    className="w-full border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB] focus:outline-none focus:ring-2 focus:ring-[#8E51FF] focus:border-[#8E51FF]"
                  >
                    <option value="">Select...</option>
                    <option value="true">true</option>
                    <option value="false">false</option>
                  </select>
                </div>
              ) : editModal.setting.value_type === 'int' ? (
                <div>
                  <label className="block text-xs font-semibold text-[#9ca3af] mb-2">
                    New value
                  </label>
                  <input
                    type="number"
                    value={editModal.draftValue}
                    onChange={(e) => setEditModal((p) => ({ ...p, draftValue: e.target.value }))}
                    placeholder="Enter integer"
                    className="w-full border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a] focus:outline-none focus:ring-2 focus:ring-[#8E51FF] focus:border-[#8E51FF]"
                  />
                </div>
              ) : (
                <div>
                  <label className="block text-xs font-semibold text-[#9ca3af] mb-2">
                    New value
                  </label>
                  <input
                    type="text"
                    value={editModal.draftValue}
                    onChange={(e) => setEditModal((p) => ({ ...p, draftValue: e.target.value }))}
                    placeholder="Enter value"
                    className="w-full border border-[#3a3a42] rounded-md px-3 py-2 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a] focus:outline-none focus:ring-2 focus:ring-[#8E51FF] focus:border-[#8E51FF]"
                  />
                </div>
              )}
            </div>

            <div className="px-4 py-4 border-t border-[#383838] flex items-center justify-end gap-3 bg-[#1f2024]/60">
              <button
                type="button"
                onClick={closeEditModal}
                className="px-3 py-2 text-sm font-medium text-[#9ca3af] bg-transparent border border-[#383838] rounded-md hover:bg-[#2d2f34]"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={handleSaveKey}
                disabled={
                  savingKey === editModal.setting.key ||
                  (editModal.setting.is_secret
                    ? String(editModal.draftValue ?? '').trim().length === 0
                    : editModal.setting.value_type === 'bool'
                      ? !(editModal.draftValue === 'true' || editModal.draftValue === 'false')
                      : editModal.setting.value_type === 'int'
                        ? !isValidIntString(editModal.draftValue)
                        : String(editModal.draftValue ?? '').trim().length === 0) ||
                  (!editModal.setting.is_secret &&
                    editModal.draftValue === getOriginalEditValueForComparison(editModal.setting))
                }
                className={`px-4 py-2 text-sm font-medium rounded-md text-white ${
                  savingKey === editModal.setting.key
                    ? 'bg-[#8f1cf7]/70 cursor-not-allowed'
                    : 'bg-[#8f1cf7] hover:bg-[#7a15d4]'
                }`}
              >
                {savingKey === editModal.setting.key ? 'Saving...' : 'Save'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default SuperadminConfigPage;

