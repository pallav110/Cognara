import React, { useState, useEffect, useRef } from 'react';
import { X, AlertCircle } from 'lucide-react';
import { useCreateAlertMutation } from '../store/api/connectionsApi';
import { useLanguage } from '../utils/i18n.jsx';

const OPERATORS = [
  { value: '>', label: 'Greater than (>)' },
  { value: '<', label: 'Less than (<)' },
  { value: '>=', label: 'Greater than or equal (>=)' },
  { value: '<=', label: 'Less than or equal (<=)' },
  { value: '==', label: 'Equal (==)' },
  { value: '!=', label: 'Not equal (!=)' },
];

const COOLDOWN_UNITS = [
  { value: 'seconds', label: 'Seconds' },
  { value: 'minutes', label: 'Minutes' },
  { value: 'hours', label: 'Hours' },
  { value: 'days', label: 'Days' },
  { value: 'weeks', label: 'Weeks' },
];

// Note: widgetId here is the dashboard widget ID; the backend alert API now expects widget_id.
// The backend will internally resolve the associated chart / data source from this widget_id.
const CreateAlertModal = ({ isOpen, onClose, widgetId, widgetName, onSuccess }) => {
  const { t } = useLanguage();
  const [createAlert, { isLoading }] = useCreateAlertMutation();

  const [formData, setFormData] = useState({
    operator: '>',
    threshold: '',
    cooldownValue: '5',
    cooldownUnit: 'minutes',
    name: '',
    description: '',
    emailEnabled: false,
  });
  const [recipientEmails, setRecipientEmails] = useState([]);
  const [emailInput, setEmailInput] = useState('');
  const emailInputRef = useRef(null);

  const [errors, setErrors] = useState({});

  useEffect(() => {
    if (isOpen) {
      // Reset form when modal opens
      setFormData({
        operator: '>',
        threshold: '',
        cooldownValue: '5',
        cooldownUnit: 'minutes',
        name: '',
        description: '',
        emailEnabled: false,
      });
      setRecipientEmails([]);
      setEmailInput('');
      setErrors({});
    }
  }, [isOpen]);

  const validateForm = () => {
    const newErrors = {};

    if (!formData.name || formData.name.trim() === '') {
      newErrors.name = 'Alert name is required';
    }

    if (!formData.threshold || isNaN(Number(formData.threshold))) {
      newErrors.threshold = 'Threshold must be a valid number';
    }

    if (!formData.cooldownValue || isNaN(Number(formData.cooldownValue)) || Number(formData.cooldownValue) <= 0) {
      newErrors.cooldownValue = 'Cooldown must be a positive number';
    }

    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const convertCooldownToSeconds = (value, unit) => {
    const numValue = Number(value);
    switch (unit) {
      case 'seconds':
        return numValue;
      case 'minutes':
        return numValue * 60;
      case 'hours':
        return numValue * 3600;
      case 'days':
        return numValue * 86400; // 24 * 60 * 60
      case 'weeks':
        return numValue * 604800; // 7 * 24 * 60 * 60
      default:
        return numValue * 60;
    }
  };

  const isValidEmail = (email) => email.includes('@') && email.trim().length > 0;

  const commitEmailInput = () => {
    const entries = emailInput.split(/[\s,]+/).map(e => e.trim()).filter(isValidEmail);
    if (entries.length) {
      setRecipientEmails(prev => [...new Set([...prev, ...entries])]);
    }
    setEmailInput('');
  };

  const handleEmailKeyDown = (e) => {
    if (e.key === 'Enter' || e.key === ',' || e.key === ' ') {
      e.preventDefault();
      commitEmailInput();
    } else if (e.key === 'Backspace' && emailInput === '' && recipientEmails.length > 0) {
      setRecipientEmails(prev => prev.slice(0, -1));
    }
  };

  const removeEmail = (email) => setRecipientEmails(prev => prev.filter(e => e !== email));

  const handleSubmit = async (e) => {
    e.preventDefault();

    if (!validateForm()) {
      return;
    }

    try {
      const cooldownSeconds = convertCooldownToSeconds(formData.cooldownValue, formData.cooldownUnit);

      // Commit any pending email input before building payload
      const pendingEntries = emailInput.split(/[\s,]+/).map(e => e.trim()).filter(isValidEmail);
      const finalEmails = [...new Set([...recipientEmails, ...pendingEntries])];

      const alertData = {
        widget_id: widgetId,
        operator: formData.operator,
        threshold: Number(formData.threshold),
        cooldown_seconds: cooldownSeconds,
        name: formData.name.trim(),
        description: formData.description || undefined,
        email_enabled: formData.emailEnabled ? 1 : 0,
        ...(formData.emailEnabled && finalEmails.length > 0 && { recipient_emails: finalEmails }),
      };

      const createdAlert = await createAlert(alertData).unwrap();

      // Fire a toast notification for successful alert creation
      try {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'ALERT_CREATED',
            data: {
              alert_id: createdAlert?.alert_id || createdAlert?.id,
              widget_id: widgetId,
              widgetName: widgetName,
              threshold: alertData.threshold,
              operator: alertData.operator,
              message: `Alert "${formData.name}" for ${widgetName || 'this chart'} was created successfully.`,
              timestamp: new Date().toISOString(),
            },
          },
        }));
      } catch (toastError) {
        // Fail silently if window is not available for any reason
        console.warn('Failed to dispatch alert creation toast:', toastError);
      }

      if (onSuccess) {
        onSuccess();
      }

      onClose();
    } catch (error) {
      console.error('Error creating alert:', error);
      setErrors({ submit: error?.data?.detail || 'Failed to create alert. Please try again.' });
    }
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm">
      <div className="bg-[#25262A] rounded-lg shadow-xl w-full max-w-md mx-4 max-h-[90vh] flex flex-col overflow-hidden border border-[#3a3a42]">
        {/* Header */}
        <div className="flex items-center justify-between p-6 border-b border-[#3a3a42] sticky top-0 z-10 bg-[#25262A] rounded-t-lg">
          <div className="flex items-center gap-3">
            <AlertCircle className="w-5 h-5 text-[#8E51FF]" />
            <h2 className="text-xl font-semibold text-[#F3F4F6]">Create Alert</h2>
          </div>
          <button
            onClick={onClose}
            className="text-[#9ca3af] hover:text-[#E5E7EB] transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Form */}
        <div className="overflow-y-auto flex-1">
        <form onSubmit={handleSubmit} className="p-6 space-y-5">
          {/* Widget Info */}
          {widgetName && (
            <div className="bg-[#1f2024] border border-[#3a3a42] rounded-lg p-3">
              <p className="text-sm text-[#9ca3af]">Widget:</p>
              <p className="text-sm font-medium text-[#F3F4F6]">{widgetName}</p>
            </div>
          )}

          {/* Alert Name */}
          <div>
            <label className="block text-sm font-medium text-[#D1D5DB] mb-1">
              Alert Name <span className="text-red-500">*</span>
            </label>
            <input
              type="text"
              value={formData.name}
              onChange={(e) => setFormData({ ...formData, name: e.target.value })}
              placeholder="e.g., High CPU Usage Alert"
              className={`w-full px-3 py-2 border rounded-md bg-[#1B1C21] text-white placeholder:text-gray-500 focus:outline-none focus:ring-2 ${
                errors.name
                  ? 'border-red-500 focus:ring-red-500 bg-[#1f2024] text-[#F3F4F6]'
                  : 'border-[#4b4d55] focus:ring-[#8E51FF] bg-[#1f2024] text-[#F3F4F6]'
              }`}
              required
            />
            {errors.name && (
              <p className="mt-1 text-sm text-red-600">{errors.name}</p>
            )}
          </div>

          {/* Operator */}
          <div>
            <label className="block text-sm font-medium text-[#D1D5DB] mb-1">
              Condition Operator <span className="text-red-500">*</span>
            </label>
            <select
              value={formData.operator}
              onChange={(e) => setFormData({ ...formData, operator: e.target.value })}
              className="w-full px-3 py-2 border border-[#4b4d55] bg-[#1f2024] text-[#F3F4F6] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF]"
              required
            >
              {OPERATORS.map(op => (
                <option key={op.value} value={op.value}>{op.label}</option>
              ))}
            </select>
          </div>

          {/* Threshold */}
          <div>
            <label className="block text-sm font-medium text-[#D1D5DB] mb-1">
              Threshold <span className="text-red-500">*</span>
            </label>
            <input
              type="number"
              step="any"
              value={formData.threshold}
              onChange={(e) => setFormData({ ...formData, threshold: e.target.value })}
              placeholder="120"
              className={`w-full px-3 py-2 border rounded-md bg-[#1B1C21] text-white placeholder:text-gray-500 focus:outline-none focus:ring-2 ${
                errors.threshold
                  ? 'border-red-500 focus:ring-red-500 bg-[#1f2024] text-[#F3F4F6]'
                  : 'border-[#4b4d55] focus:ring-[#8E51FF] bg-[#1f2024] text-[#F3F4F6]'
              }`}
              required
            />
            {errors.threshold && (
              <p className="mt-1 text-sm text-red-600">{errors.threshold}</p>
            )}
          </div>

          {/* Cooldown */}
          <div>
            <label className="block text-sm font-medium text-[#D1D5DB] mb-1">
              Cooldown Period <span className="text-red-500">*</span>
            </label>
            <div className="flex gap-2">
              <input
                type="number"
                min="1"
                value={formData.cooldownValue}
                onChange={(e) => setFormData({ ...formData, cooldownValue: e.target.value })}
                className={`flex-1 px-3 py-2 border rounded-md bg-[#1B1C21] text-white focus:outline-none focus:ring-2 ${
                  errors.cooldownValue
                    ? 'border-red-500 focus:ring-red-500 bg-[#1f2024] text-[#F3F4F6]'
                    : 'border-[#4b4d55] focus:ring-[#8E51FF] bg-[#1f2024] text-[#F3F4F6]'
                }`}
                required
              />
              <select
                value={formData.cooldownUnit}
                onChange={(e) => setFormData({ ...formData, cooldownUnit: e.target.value })}
                className="px-3 py-2 border border-[#4b4d55] bg-[#1f2024] text-[#F3F4F6] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF]"
              >
                {COOLDOWN_UNITS.map(unit => (
                  <option key={unit.value} value={unit.value}>{unit.label}</option>
                ))}
              </select>
            </div>
            {errors.cooldownValue && (
              <p className="mt-1 text-sm text-red-600">{errors.cooldownValue}</p>
            )}
            <p className="mt-1 text-xs text-[#9ca3af]">
              Alert will not trigger again until cooldown period expires
            </p>
          </div>

          {/* Description (Optional) */}
          <div>
            <label className="block text-sm font-medium text-[#D1D5DB] mb-1">
              Description <span className="text-[#9ca3af]">(Optional)</span>
            </label>
            <textarea
              value={formData.description}
              onChange={(e) => setFormData({ ...formData, description: e.target.value })}
              placeholder="Additional details about this alert..."
              rows={3}
              className="w-full px-3 py-2 border border-[#4b4d55] bg-[#1f2024] text-[#F3F4F6] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF]"
            />
          </div>

          {/* Notification Channels */}
          <div className="border-t border-[#3a3a42] pt-4">
            <label className="block text-sm font-medium text-[#D1D5DB] mb-3">
              Notification Channels
            </label>
            <div className="space-y-2">
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={true}
                  disabled
                  className="w-4 h-4 text-[#8E51FF] border-[#4b4d55] rounded focus:ring-[#8E51FF]"
                />
                <span className="text-sm text-[#E5E7EB]">Web (in-app) notifications</span>
                <span className="text-xs text-[#9ca3af]">(Always enabled)</span>
              </label>
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={formData.emailEnabled}
                  onChange={(e) => setFormData({ ...formData, emailEnabled: e.target.checked })}
                  className="w-4 h-4 text-[#8E51FF] border-[#4b4d55] rounded focus:ring-[#8E51FF]"
                />
                <span className="text-sm text-[#E5E7EB]">Email notifications</span>
              </label>

              {/* Recipient emails — shown only when email is enabled */}
              {formData.emailEnabled && (
                <div className="mt-3 ml-6">
                  <label className="block text-xs font-medium text-[#9ca3af] mb-1.5">
                    Recipients <span className="text-[#6b7280]">(optional — leave empty to use your account email)</span>
                  </label>
                  <div
                    className="flex flex-wrap gap-1.5 min-h-[38px] px-2 py-1.5 bg-[#1f2024] border border-[#4b4d55] rounded-md focus-within:ring-2 focus-within:ring-[#8E51FF] focus-within:border-[#8E51FF] cursor-text"
                    onClick={() => emailInputRef.current?.focus()}
                  >
                    {recipientEmails.map(email => (
                      <span
                        key={email}
                        className="flex items-center gap-1 px-2 py-0.5 bg-[#8E51FF]/20 text-[#C4A7FF] text-xs rounded-full"
                      >
                        {email}
                        <button
                          type="button"
                          onClick={(e) => { e.stopPropagation(); removeEmail(email); }}
                          className="hover:text-white transition-colors"
                        >
                          <X className="w-3 h-3" />
                        </button>
                      </span>
                    ))}
                    <input
                      ref={emailInputRef}
                      type="text"
                      value={emailInput}
                      onChange={(e) => setEmailInput(e.target.value)}
                      onKeyDown={handleEmailKeyDown}
                      onBlur={commitEmailInput}
                      placeholder={recipientEmails.length === 0 ? 'Type email and press Enter or comma...' : ''}
                      className="flex-1 min-w-[180px] bg-transparent text-xs text-[#E5E7EB] placeholder:text-[#6b7280] focus:outline-none"
                    />
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Submit Error */}
          {errors.submit && (
            <div className="bg-red-900/20 border border-red-700/50 rounded-md p-3">
              <p className="text-sm text-red-600">{errors.submit}</p>
            </div>
          )}

          {/* Actions */}
          <div className="flex gap-3 pt-4 border-t border-[#3a3a42]">
            <button
              type="button"
              onClick={onClose}
              className="flex-1 px-4 py-2 text-sm font-medium text-[#E5E7EB] bg-[#1f2024] border border-[#4b4d55] rounded-md hover:bg-[#2d2f34] transition-colors"
              disabled={isLoading}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="flex-1 px-4 py-2 text-sm font-medium text-white bg-[#8E51FF] rounded-md hover:bg-[#7c3aed] transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              disabled={isLoading}
            >
              {isLoading ? 'Creating...' : 'Create Alert'}
            </button>
          </div>
        </form>
        </div>{/* end scrollable content */}
      </div>
    </div>
  );
};

export default CreateAlertModal;

