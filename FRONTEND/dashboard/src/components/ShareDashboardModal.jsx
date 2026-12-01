import React, { useState, useEffect } from 'react';
import { X, Mail, Plus, XCircle, Send } from 'lucide-react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import authService from '../services/authService';

const ShareDashboardModal = ({ isOpen, onClose, dashboard, user }) => {
  const [recipientEmails, setRecipientEmails] = useState([]);
  const [newEmail, setNewEmail] = useState('');
  const [emailError, setEmailError] = useState('');
  const [customSubject, setCustomSubject] = useState('');
  const [customMessage, setCustomMessage] = useState('');
  const [includeSender, setIncludeSender] = useState(true);
  const [isSending, setIsSending] = useState(false);
  const [savedEmails, setSavedEmails] = useState([]);
  const [loadingEmails, setLoadingEmails] = useState(true);

  // Load saved notification emails from user settings
  useEffect(() => {
    const loadSavedEmails = async () => {
      if (!isOpen) return;
      
      setLoadingEmails(true);
      try {
        const freshUserData = await authService.getCurrentUser();
        const normalizedEmails = normalizeEmails(freshUserData.notification_email);
        setSavedEmails(normalizedEmails);
        
        // Pre-populate with saved emails if available
        if (normalizedEmails.length > 0) {
          setRecipientEmails([...normalizedEmails]);
        }
      } catch (error) {
        console.error('Failed to load saved emails:', error);
        // Fallback to user prop if available
        if (user?.notification_email) {
          const normalizedEmails = normalizeEmails(user.notification_email);
          setSavedEmails(normalizedEmails);
          if (normalizedEmails.length > 0) {
            setRecipientEmails([...normalizedEmails]);
          }
        }
      } finally {
        setLoadingEmails(false);
      }
    };

    loadSavedEmails();
  }, [isOpen, user]);

  // Reset form when modal opens/closes
  useEffect(() => {
    if (isOpen && dashboard) {
      // Set default subject
      const defaultSubject = dashboard?.name || `Dashboard ${dashboard?.id}`;
      setCustomSubject(defaultSubject);
      setCustomMessage('');
      setIncludeSender(true);
      setEmailError('');
    } else if (!isOpen) {
      // Reset when closing
      setRecipientEmails([]);
      setNewEmail('');
      setEmailError('');
      setCustomSubject('');
      setCustomMessage('');
      setIncludeSender(true);
    }
  }, [isOpen, dashboard]);

  const normalizeEmails = (value) => {
    if (!value) return [];
    if (Array.isArray(value)) {
      return Array.from(
        new Set(
          value
            .filter((email) => typeof email === 'string')
            .map((email) => email.trim())
            .filter(Boolean)
        )
      );
    }
    if (typeof value === 'string') {
      const trimmed = value.trim();
      return trimmed ? [trimmed] : [];
    }
    return [];
  };

  const isValidEmail = (email) => {
    const trimmed = (email || '').trim();
    const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
    return emailRegex.test(trimmed);
  };

  const emailExists = (email) => {
    const trimmedLower = (email || '').trim().toLowerCase();
    return recipientEmails.some((existing) => existing.toLowerCase() === trimmedLower);
  };

  const handleAddEmail = () => {
    const trimmedEmail = newEmail.trim();
    
    if (!trimmedEmail) {
      setEmailError('Please enter an email address');
      return;
    }

    if (!isValidEmail(trimmedEmail)) {
      setEmailError('Please enter a valid email address');
      return;
    }

    if (emailExists(trimmedEmail)) {
      setEmailError('This email is already added');
      return;
    }

    setRecipientEmails([...recipientEmails, trimmedEmail]);
    setNewEmail('');
    setEmailError('');
  };

  const handleRemoveEmail = (emailToRemove) => {
    setRecipientEmails(recipientEmails.filter((email) => email !== emailToRemove));
  };

  const handleSelectSavedEmail = (email) => {
    if (!emailExists(email)) {
      setRecipientEmails([...recipientEmails, email]);
    }
  };

  const handleKeyPress = (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleAddEmail();
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();

    // Validate that at least one recipient email is provided
    if (recipientEmails.length === 0) {
      setEmailError('Please add at least one recipient email');
      return;
    }

    setIsSending(true);
    setEmailError('');

    try {
      const payload = {
        dashboard_id: dashboard.id,
        recipient_emails: recipientEmails,
        include_sender: includeSender,
        ...(customSubject && { custom_subject: customSubject }),
        ...(customMessage && { custom_message: customMessage })
      };

      const response = await authenticatedFetchJson(`${API_BASE_URL}/dashboards/share-pdf`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });

      if (response.success) {
        // Show success message with details
        const message = response.message || `Dashboard PDF is being generated and will be sent to ${response.total_recipients || recipientEmails.length} recipient(s)`;
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('alertNotification', {
            detail: {
              type: 'GENERIC_SUCCESS',
              data: {
                message,
                timestamp: new Date().toISOString(),
              },
            },
          }));
        }
        onClose();
      } else {
        throw new Error(response.message || 'Failed to share dashboard');
      }
    } catch (error) {
      console.error('Failed to share dashboard:', error);
      
      // Provide more specific error messages
      let errorMessage = 'Failed to share dashboard. Please try again.';
      
      if (error.message) {
        // Check for specific error patterns in the message
        const message = error.message.toLowerCase();
        if (message.includes('401') || message.includes('unauthorized') || message.includes('session expired')) {
          errorMessage = 'Your session has expired. Please log in again.';
        } else if (message.includes('403') || message.includes('forbidden')) {
          errorMessage = 'You do not have permission to share this dashboard.';
        } else if (message.includes('404') || message.includes('not found')) {
          errorMessage = 'Dashboard not found.';
        } else if (message.includes('500') || message.includes('server error')) {
          errorMessage = 'Server error. Please try again later.';
        } else if (message.includes('400') || message.includes('bad request')) {
          errorMessage = 'Invalid request. Please check your input and try again.';
        } else {
          // Use the error message if it's user-friendly, otherwise use generic message
          errorMessage = error.message.length < 100 ? error.message : errorMessage;
        }
      }
      
      setEmailError(errorMessage);
    } finally {
      setIsSending(false);
    }
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm">
      <div className="bg-white rounded-lg shadow-xl w-full max-w-lg mx-4 max-h-[90vh] overflow-y-auto">
        {/* Header */}
        <div className="flex items-center justify-between p-6 border-b border-gray-200">
          <div className="flex items-center gap-3">
            <Mail className="w-5 h-5 text-blue-600" />
            <h2 className="text-xl font-semibold text-gray-900">Send PDF via Email</h2>
          </div>
          <button
            onClick={onClose}
            disabled={isSending}
            className="text-gray-400 hover:text-gray-600 transition-colors disabled:opacity-50"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Form */}
        <form onSubmit={handleSubmit} className="p-6 space-y-5">
          {/* Dashboard Info */}
          {dashboard && (
            <div className="bg-blue-50 border border-blue-200 rounded-lg p-3">
              <p className="text-sm text-gray-600">Dashboard:</p>
              <p className="text-sm font-medium text-gray-900">{dashboard.name || `Dashboard ${dashboard.id}`}</p>
            </div>
          )}

          {/* Recipient Emails */}
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-2">
              Recipient Emails <span className="text-red-500">*</span>
            </label>
            
            {/* Selected Emails */}
            {recipientEmails.length > 0 && (
              <div className="flex flex-wrap gap-2 mb-2">
                {recipientEmails.map((email, index) => (
                  <span
                    key={index}
                    className="inline-flex items-center gap-1 px-2 py-1 bg-blue-100 text-blue-800 rounded-md text-sm"
                  >
                    {email}
                    <button
                      type="button"
                      onClick={() => handleRemoveEmail(email)}
                      className="text-blue-600 hover:text-blue-800"
                    >
                      <XCircle className="w-3 h-3" />
                    </button>
                  </span>
                ))}
              </div>
            )}

            {/* Saved Emails (if available) */}
            {savedEmails.length > 0 && (
              <div className="mb-2">
                <p className="text-xs text-gray-500 mb-1">Saved emails:</p>
                <div className="flex flex-wrap gap-2">
                  {savedEmails.map((email, index) => (
                    <button
                      key={index}
                      type="button"
                      onClick={() => handleSelectSavedEmail(email)}
                      disabled={emailExists(email)}
                      className={`px-2 py-1 text-xs rounded-md border transition-colors ${
                        emailExists(email)
                          ? 'bg-gray-100 text-gray-400 border-gray-200 cursor-not-allowed'
                          : 'bg-white text-gray-700 border-gray-300 hover:bg-gray-50'
                      }`}
                    >
                      {email}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* Add Email Input */}
            <div className="flex gap-2">
              <input
                type="email"
                value={newEmail}
                onChange={(e) => {
                  setNewEmail(e.target.value);
                  setEmailError('');
                }}
                onKeyPress={handleKeyPress}
                placeholder="Enter email address"
                className={`flex-1 px-3 py-2 border rounded-md focus:outline-none focus:ring-2 ${
                  emailError
                    ? 'border-red-300 focus:ring-red-500'
                    : 'border-gray-300 focus:ring-blue-500'
                }`}
                disabled={isSending}
              />
              <button
                type="button"
                onClick={handleAddEmail}
                disabled={isSending || !newEmail.trim()}
                className="px-4 py-2 bg-blue-600 text-white rounded-md hover:bg-blue-700 disabled:bg-gray-300 disabled:cursor-not-allowed transition-colors flex items-center gap-2"
              >
                <Plus className="w-4 h-4" />
                Add
              </button>
            </div>
            {emailError && (
              <p className="mt-1 text-sm text-red-600">{emailError}</p>
            )}
          </div>

          {/* Include Sender */}
          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              id="includeSender"
              checked={includeSender}
              onChange={(e) => setIncludeSender(e.target.checked)}
              className="w-4 h-4 text-blue-600 border-gray-300 rounded focus:ring-blue-500"
              disabled={isSending}
            />
            <label htmlFor="includeSender" className="text-sm text-gray-700 cursor-pointer">
              Include myself as a recipient
            </label>
          </div>

          {/* Custom Subject */}
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">
              Custom Subject <span className="text-gray-400">(Optional)</span>
            </label>
            <input
              type="text"
              value={customSubject}
              onChange={(e) => setCustomSubject(e.target.value)}
              placeholder="Enter email subject"
              className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
              disabled={isSending}
            />
          </div>

          {/* Custom Message */}
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">
              Custom Message <span className="text-gray-400">(Optional)</span>
            </label>
            <textarea
              value={customMessage}
              onChange={(e) => setCustomMessage(e.target.value)}
              placeholder="Enter your message or comments..."
              rows={4}
              className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500 resize-none"
              disabled={isSending}
            />
          </div>

          {/* Submit Button */}
          <div className="flex gap-3 pt-4 border-t border-gray-200">
            <button
              type="button"
              onClick={onClose}
              disabled={isSending}
              className="flex-1 px-4 py-2 border border-gray-300 text-gray-700 rounded-md hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={isSending || recipientEmails.length === 0}
              className="flex-1 px-4 py-2 bg-blue-600 text-white rounded-md hover:bg-blue-700 disabled:bg-gray-300 disabled:cursor-not-allowed transition-colors flex items-center justify-center gap-2"
            >
              {isSending ? (
                <>
                  <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                    <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                    <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                  </svg>
                  Sending...
                </>
              ) : (
                <>
                  <Send className="w-4 h-4" />
                  Send
                </>
              )}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};

export default ShareDashboardModal;
