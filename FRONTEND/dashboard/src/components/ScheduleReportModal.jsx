import React, { useState, useEffect } from 'react';
import { createPortal } from 'react-dom';
import { X, Mail, Plus, XCircle, Send, Clock, Calendar, Edit, Trash2, History } from 'lucide-react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import authService from '../services/authService';
import Notification from './Notification';
import '../styles/darkThemePurple.css';

const ScheduleReportModal = ({ isOpen, onClose, report, dashboard, entityType = 'report', user }) => {
  const entity = dashboard || report;
  const entityLabel = entityType === 'dashboard' ? 'Dashboard' : 'Report';
  const apiBase = entityType === 'dashboard' ? 'dashboards' : 'reports';
  const entityIdKey = entityType === 'dashboard' ? 'dashboard_id' : 'report_id';
  const [activeTab, setActiveTab] = useState('new'); // 'new' or 'previous'
  
  // Previous schedules state
  const [previousSchedules, setPreviousSchedules] = useState([]);
  const [loadingSchedules, setLoadingSchedules] = useState(false);
  const [editingSchedule, setEditingSchedule] = useState(null);
  const [deletingScheduleId, setDeletingScheduleId] = useState(null);
  const [loadingScheduleDetails, setLoadingScheduleDetails] = useState(null); // Track which schedule is loading
  const [refreshKey, setRefreshKey] = useState(0); // Force re-render key
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [scheduleToDelete, setScheduleToDelete] = useState(null);
  
  const [recipientEmails, setRecipientEmails] = useState([]);
  const [newEmail, setNewEmail] = useState('');
  const [emailError, setEmailError] = useState('');
  const [customSubject, setCustomSubject] = useState('');
  const [customMessage, setCustomMessage] = useState('');
  const [includeSender, setIncludeSender] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [savedEmails, setSavedEmails] = useState([]);
  const [loadingEmails, setLoadingEmails] = useState(true);
  const [notification, setNotification] = useState(null);
  
  // Schedule options
  const [frequency, setFrequency] = useState('daily'); // daily, weekly, monthly
  const [time, setTime] = useState('9:00 AM'); // store time in 12-hour format
  const [timezone, setTimezone] = useState('Asia/Kolkata');
  const [commonTimezones, setCommonTimezones] = useState([]);
  const [allTimezones, setAllTimezones] = useState([]);
  const [timezoneMode, setTimezoneMode] = useState('common'); // 'common' | 'all'
  const [timezoneSearch, setTimezoneSearch] = useState('');
  const [loadingTimezones, setLoadingTimezones] = useState(false);
  const [timezonesError, setTimezonesError] = useState('');
  const [selectedDays, setSelectedDays] = useState([]); // For weekly: [0-6] (Sunday-Saturday)
  const [selectedDate, setSelectedDate] = useState(''); // For monthly: day of month (1-31)

  // Initialize timezone from browser (fallback to Asia/Kolkata)
  useEffect(() => {
    if (!isOpen) return;
    try {
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (tz) setTimezone(tz);
    } catch {
      // ignore and keep default
    }
  }, [isOpen]);

  // Load timezones (common + all) when modal opens
  useEffect(() => {
    if (!isOpen) return;

    const fetchTimezones = async () => {
      setLoadingTimezones(true);
      setTimezonesError('');
      try {
        const response = await authenticatedFetchJson(
          `${API_BASE_URL}/reports/scheduled-emails/timezones`
        );
        const common = Array.isArray(response?.common) ? response.common : [];
        const all = Array.isArray(response?.all) ? response.all : [];
        setCommonTimezones(common);
        setAllTimezones(all);
      } catch (error) {
        console.error('Failed to load timezones:', error);
        setTimezonesError('Failed to load timezone list. You can still type one.');
      } finally {
        setLoadingTimezones(false);
      }
    };

    fetchTimezones();
  }, [isOpen]);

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

  // Fetch previous schedules
  useEffect(() => {
    const fetchPreviousSchedules = async () => {
      if (!isOpen || !entity?.id) return;

      setLoadingSchedules(true);
      try {
        const response = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email`);
        if (response.success && Array.isArray(response.data)) {
          setPreviousSchedules(response.data);
        } else if (Array.isArray(response)) {
          setPreviousSchedules(response);
        } else {
          setPreviousSchedules([]);
        }
      } catch (error) {
        console.error('Failed to fetch previous schedules:', error);
        setPreviousSchedules([]);
      } finally {
        setLoadingSchedules(false);
      }
    };

    if (activeTab === 'previous') {
      fetchPreviousSchedules();
    }
  }, [isOpen, entity, activeTab, apiBase]);

  // Reset form when modal opens/closes
  useEffect(() => {
    if (isOpen && entity) {
      const defaultSubject = entity?.name || `${entityLabel} ${entity?.id}`;
      setCustomSubject(defaultSubject);
      setCustomMessage('');
      setIncludeSender(true);
      setEmailError('');
      setFrequency('daily');
      setTime('9:00 AM');
      // timezone is set via browser detection effect; keep current value
      setSelectedDays([]);
      setSelectedDate('');
      setActiveTab('new');
      setEditingSchedule(null);
    } else if (!isOpen) {
      // Reset when closing
      setRecipientEmails([]);
      setNewEmail('');
      setEmailError('');
      setCustomSubject('');
      setCustomMessage('');
      setIncludeSender(true);
      setFrequency('daily');
      setTime('9:00 AM');
      setTimezone('Asia/Kolkata');
      setCommonTimezones([]);
      setAllTimezones([]);
      setTimezoneMode('common');
      setTimezoneSearch('');
      setLoadingTimezones(false);
      setTimezonesError('');
      setSelectedDays([]);
      setSelectedDate('');
      setActiveTab('new');
      setEditingSchedule(null);
      setPreviousSchedules([]);
    }
  }, [isOpen, entity, entityLabel]);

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

  const handleDayToggle = (day) => {
    setSelectedDays(prev => 
      prev.includes(day) 
        ? prev.filter(d => d !== day)
        : [...prev, day]
    );
  };

  const weekDays = [
    { value: 0, label: 'Sun' },
    { value: 1, label: 'Mon' },
    { value: 2, label: 'Tue' },
    { value: 3, label: 'Wed' },
    { value: 4, label: 'Thu' },
    { value: 5, label: 'Fri' },
    { value: 6, label: 'Sat' }
  ];

  // Parse "h:MM AM/PM" into parts for the picker
  const getTimeParts = (timeStr) => {
    const match = (timeStr || '').trim().toUpperCase().match(/^(\d{1,2}):(\d{2})\s*(AM|PM)$/);
    if (!match) {
      return { hour: '9', minute: '00', ampm: 'AM' };
    }
    return { hour: match[1], minute: match[2], ampm: match[3] };
  };

  // Convert "HH:MM" (24-hour) or "HH:MM:SS" to "h:MM AM/PM"
  function formatTimeTo12Hour(timeStr) {
    if (!timeStr) return '';
    const [rawHour, rawMinute] = timeStr.split(':');
    let hour = parseInt(rawHour, 10);
    const minute = rawMinute ?? '00';
    if (Number.isNaN(hour)) return timeStr;
    const ampm = hour >= 12 ? 'PM' : 'AM';
    hour = hour % 12 || 12;
    return `${hour}:${minute}${minute.length === 1 ? '0' : ''} ${ampm}`;
  }

  // Convert "h:MM AM/PM" to "HH:MM" (24-hour) for API payloads
  function parse12HourTo24Hour(input) {
    if (!input) return '';
    const normalized = input.trim().toUpperCase();
    const match = normalized.match(/^(\d{1,2}):(\d{2})\s*(AM|PM)$/);
    if (!match) return '';
    let [, h, m, ampm] = match;
    let hour = parseInt(h, 10);
    if (Number.isNaN(hour)) return '';
    if (ampm === 'PM' && hour < 12) hour += 12;
    if (ampm === 'AM' && hour === 12) hour = 0;
    const hourStr = hour.toString().padStart(2, '0');
    return `${hourStr}:${m}`;
  }

  const handleSubmit = async (e) => {
    e.preventDefault();

    // Validate that at least one recipient email is provided
    if (recipientEmails.length === 0) {
      setEmailError('Please add at least one recipient email');
      return;
    }

    if (!entity?.id) {
      setEmailError(`${entityLabel} not found.`);
      return;
    }

    // Validate schedule options
    if (frequency === 'weekly' && selectedDays.length === 0) {
      setEmailError('Please select at least one day for weekly schedule');
      return;
    }

    if (frequency === 'monthly' && !selectedDate) {
      setEmailError('Please select a day of the month for monthly schedule');
      return;
    }

    // Validate time format (12-hour, e.g. "2:30 PM")
    const scheduleTime24 = parse12HourTo24Hour(time);
    if (!scheduleTime24) {
      setEmailError('Please enter time in 12-hour format, e.g. 2:30 PM');
      return;
    }

    setIsSaving(true);
    setEmailError('');

    try {
      const payload = {
        [entityIdKey]: entity.id,
        recipient_emails: recipientEmails,
        include_sender: includeSender,
        frequency: frequency,
        schedule_time: scheduleTime24,
        timezone,
        ...(customSubject && { custom_subject: customSubject }),
        ...(customMessage && { custom_message: customMessage }),
        ...(frequency === 'weekly' && { schedule_days: selectedDays }),
        ...(frequency === 'monthly' && { schedule_date: parseInt(selectedDate) })
      };

      const response = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });

      if (response.success) {
        const message = response.message || `${entityLabel} schedule has been created and will be sent to ${response.total_recipients || recipientEmails.length} recipient(s)`;
        setNotification({
          type: 'success',
          message: message
        });
        setTimeout(() => setNotification(null), 3000);

        if (activeTab === 'previous') {
          const schedulesResponse = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email`);
          if (schedulesResponse.success && Array.isArray(schedulesResponse.data)) {
            setPreviousSchedules(schedulesResponse.data);
          } else if (Array.isArray(schedulesResponse)) {
            setPreviousSchedules(schedulesResponse);
          }
        }
        setActiveTab('previous');
      } else {
        throw new Error(response.message || `Failed to schedule ${entityLabel.toLowerCase()}`);
      }
    } catch (error) {
      console.error(`Failed to schedule ${entityLabel.toLowerCase()}:`, error);

      let errorMessage = `Failed to schedule ${entityLabel.toLowerCase()}. Please try again.`;

      if (error.message) {
        const message = error.message.toLowerCase();
        if (message.includes('401') || message.includes('unauthorized') || message.includes('session expired')) {
          errorMessage = 'Your session has expired. Please log in again.';
        } else if (message.includes('403') || message.includes('forbidden')) {
          errorMessage = `You do not have permission to schedule this ${entityLabel.toLowerCase()}.`;
        } else if (message.includes('404') || message.includes('not found')) {
          errorMessage = `${entityLabel} not found.`;
        } else if (message.includes('500') || message.includes('server error')) {
          errorMessage = 'Server error. Please try again later.';
        } else if (message.includes('400') || message.includes('bad request')) {
          errorMessage = 'Invalid request. Please check your input and try again.';
        } else {
          errorMessage = error.message.length < 100 ? error.message : errorMessage;
        }
      }
      
      setEmailError(errorMessage);
    } finally {
      setIsSaving(false);
    }
  };

  const handleEditSchedule = async (schedule) => {
    if (!entity?.id) {
      setEmailError(`${entityLabel} not found.`);
      return;
    }

    setLoadingScheduleDetails(schedule.id);
    setEmailError('');

    try {
      let fullSchedule = schedule;

      try {
        const fullScheduleResponse = await authenticatedFetchJson(
          `${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email/${schedule.id}`
        );
        // Use the full schedule data if available
        fullSchedule = fullScheduleResponse.data || fullScheduleResponse || schedule;
      } catch (fetchError) {
        // If GET by ID doesn't exist, that's okay - we'll use the summary data
        console.log('Could not fetch full schedule details, using summary data');
      }
      
      setEditingSchedule(fullSchedule);
      
      // Populate form with schedule data for inline editing
      // Normalize emails to handle different formats (array, string, etc.)
      // Check multiple possible field names for emails
      const emails = fullSchedule.recipient_emails || fullSchedule.recipients || fullSchedule.emails || [];
      const normalizedEmails = normalizeEmails(emails);
      setRecipientEmails(normalizedEmails);
      setCustomSubject(fullSchedule.custom_subject || entity?.name || `${entityLabel} ${entity?.id || ''}`);
      setCustomMessage(fullSchedule.custom_message || '');
      setIncludeSender(fullSchedule.include_sender !== false);
      setFrequency(fullSchedule.frequency || 'daily');
      setTime(formatTimeTo12Hour(fullSchedule.schedule_time || '09:00'));
      setTimezone(fullSchedule.timezone || 'Asia/Kolkata');
      setSelectedDays(fullSchedule.schedule_days || []);
      setSelectedDate(fullSchedule.schedule_date ? String(fullSchedule.schedule_date) : '');
      
      // Show info message if no emails found (they'll need to add manually)
      if (normalizedEmails.length === 0) {
        setEmailError('Recipient emails not available. Please add them below.');
      } else {
        setEmailError('');
      }
    } catch (error) {
      console.error('Failed to load schedule for editing:', error);
      setEmailError('Failed to load schedule details. Please try again.');
    } finally {
      setLoadingScheduleDetails(null);
    }
  };

  const handleCancelEdit = () => {
    setEditingSchedule(null);
    // Reset form to defaults
    const defaultSubject = entity?.name || `${entityLabel} ${entity?.id}`;
    setCustomSubject(defaultSubject);
    setCustomMessage('');
    setIncludeSender(true);
    setEmailError('');
    setFrequency('daily');
    setTime('9:00 AM');
    setSelectedDays([]);
    setSelectedDate('');
    setRecipientEmails(savedEmails.length > 0 ? [...savedEmails] : []);
  };

  const handleUpdateSchedule = async (e) => {
    e.preventDefault();

    if (!editingSchedule) return;

    // Validate that at least one recipient email is provided
    if (recipientEmails.length === 0) {
      setEmailError('Please add at least one recipient email');
      return;
    }

    if (!entity?.id) {
      setEmailError(`${entityLabel} not found.`);
      return;
    }

    // Validate schedule options
    if (frequency === 'weekly' && selectedDays.length === 0) {
      setEmailError('Please select at least one day for weekly schedule');
      return;
    }

    if (frequency === 'monthly' && !selectedDate) {
      setEmailError('Please select a day of the month for monthly schedule');
      return;
    }

    // Validate time format (12-hour, e.g. "2:30 PM")
    const scheduleTime24 = parse12HourTo24Hour(time);
    if (!scheduleTime24) {
      setEmailError('Please enter time in 12-hour format, e.g. 2:30 PM');
      return;
    }

    setIsSaving(true);
    setEmailError('');

    try {
      const payload = {
        [entityIdKey]: entity.id,
        recipient_emails: recipientEmails,
        include_sender: includeSender,
        frequency: frequency,
        schedule_time: scheduleTime24,
        timezone,
        ...(customSubject && { custom_subject: customSubject }),
        ...(customMessage && { custom_message: customMessage }),
        ...(frequency === 'weekly' && { schedule_days: selectedDays }),
        ...(frequency === 'monthly' && { schedule_date: parseInt(selectedDate) })
      };

      const response = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email/${editingSchedule.id}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });

      if (response.success) {
        setNotification({
          type: 'success',
          message: response.message || 'Schedule updated successfully'
        });
        setTimeout(() => setNotification(null), 3000);
        setEditingSchedule(null);
        const schedulesResponse = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email`);
        if (schedulesResponse.success && Array.isArray(schedulesResponse.data)) {
          setPreviousSchedules(schedulesResponse.data);
        } else if (Array.isArray(schedulesResponse)) {
          setPreviousSchedules(schedulesResponse);
        }
        handleCancelEdit();
      } else {
        throw new Error(response.message || 'Failed to update schedule');
      }
    } catch (error) {
      console.error('Failed to update schedule:', error);

      let errorMessage = 'Failed to update schedule. Please try again.';

      if (error.message) {
        const message = error.message.toLowerCase();
        if (message.includes('401') || message.includes('unauthorized') || message.includes('session expired')) {
          errorMessage = 'Your session has expired. Please log in again.';
        } else if (message.includes('403') || message.includes('forbidden')) {
          errorMessage = 'You do not have permission to update this schedule.';
        } else if (message.includes('404') || message.includes('not found')) {
          errorMessage = 'Schedule not found.';
        } else if (message.includes('500') || message.includes('server error')) {
          errorMessage = 'Server error. Please try again later.';
        } else if (message.includes('400') || message.includes('bad request')) {
          errorMessage = 'Invalid request. Please check your input and try again.';
        } else {
          errorMessage = error.message.length < 100 ? error.message : errorMessage;
        }
      }
      
      setEmailError(errorMessage);
    } finally {
      setIsSaving(false);
    }
  };

  const handleDeleteClick = (schedule) => {
    setScheduleToDelete(schedule);
    setShowDeleteConfirm(true);
  };

  const handleConfirmDelete = async () => {
    if (!scheduleToDelete || !entity?.id) {
      setShowDeleteConfirm(false);
      setScheduleToDelete(null);
      return;
    }

    const scheduleId = scheduleToDelete.id;

    // If editing this schedule, cancel the edit
    if (editingSchedule?.id === scheduleId) {
      setEditingSchedule(null);
      handleCancelEdit();
    }

    setDeletingScheduleId(scheduleId);
    setShowDeleteConfirm(false);

    try {
      const response = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email/${scheduleId}`, {
        method: 'DELETE'
      });

      if (response.success === false) {
        throw new Error(response.message || 'Failed to delete schedule');
      } else {
        try {
          const schedulesResponse = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email?t=${Date.now()}`);
          
          // Match the exact pattern from the initial fetch
          if (schedulesResponse.success && Array.isArray(schedulesResponse.data)) {
            setPreviousSchedules(schedulesResponse.data);
          } else if (Array.isArray(schedulesResponse)) {
            setPreviousSchedules(schedulesResponse);
          } else {
            setPreviousSchedules([]);
          }
          // Force component re-render
          setRefreshKey(prev => prev + 1);
        } catch (fetchError) {
          console.error('Failed to refresh schedules after delete:', fetchError);
          // Set to empty on error
          setPreviousSchedules([]);
          setRefreshKey(prev => prev + 1);
        }
        // Show success message
        setNotification({
          type: 'success',
          message: response.message || 'Schedule deleted successfully'
        });
        setTimeout(() => setNotification(null), 3000);
      }
    } catch (error) {
      console.error('Failed to delete schedule:', error);
      setNotification({
        type: 'error',
        message: error.message || 'Failed to delete schedule. Please try again.'
      });
      setTimeout(() => setNotification(null), 3000);
      // Refresh to restore correct state
      try {
        const schedulesResponse = await authenticatedFetchJson(`${API_BASE_URL}/${apiBase}/${entity.id}/schedule-email?t=${Date.now()}`);
        if (schedulesResponse.success && Array.isArray(schedulesResponse.data)) {
          setPreviousSchedules(schedulesResponse.data);
        } else if (Array.isArray(schedulesResponse)) {
          setPreviousSchedules(schedulesResponse);
        }
        setRefreshKey(prev => prev + 1);
      } catch (refreshError) {
        console.error('Failed to refresh after delete error:', refreshError);
      }
    } finally {
      setDeletingScheduleId(null);
      setScheduleToDelete(null);
    }
  };

  const handleCancelDelete = () => {
    setShowDeleteConfirm(false);
    setScheduleToDelete(null);
  };

  const formatScheduleInfo = (schedule) => {
    const parts = [];
    
    if (schedule.frequency) {
      parts.push(schedule.frequency.charAt(0).toUpperCase() + schedule.frequency.slice(1));
    }
    
    if (schedule.schedule_time) {
      parts.push(`at ${formatTimeTo12Hour(schedule.schedule_time)}`);
    }
    
    if (schedule.frequency === 'weekly' && schedule.schedule_days && schedule.schedule_days.length > 0) {
      const dayLabels = weekDays.filter(d => schedule.schedule_days.includes(d.value)).map(d => d.label);
      parts.push(`on ${dayLabels.join(', ')}`);
    }
    
    if (schedule.frequency === 'monthly' && schedule.schedule_date) {
      const suffix = schedule.schedule_date === 1 ? 'st' : schedule.schedule_date === 2 ? 'nd' : schedule.schedule_date === 3 ? 'rd' : 'th';
      parts.push(`on the ${schedule.schedule_date}${suffix}`);
    }
    
    if (schedule.timezone) {
      parts.push(`(${schedule.timezone})`);
    }
    
    return parts.join(' ');
  };

  if (!isOpen) return null;

  return (
    <>
      {notification && createPortal(
        <Notification 
          notification={notification} 
          onClose={() => setNotification(null)}
          style={{ zIndex: 9999 }}
        />,
        document.body
      )}
      <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm">
      <div className="dark-theme-purple bg-[#15161A] border border-[#383838] rounded-xl shadow-xl w-full max-w-2xl mx-4 max-h-[90vh] flex flex-col overflow-hidden [&_button]:transform-gpu [&_button]:transition-all [&_button]:duration-200 [&_button]:ease-out [&_button]:hover:scale-[1.03] [&_button]:active:scale-95 [&_a]:transform-gpu [&_a]:transition-all [&_a]:duration-200 [&_a]:ease-out [&_a]:hover:scale-[1.02] [&_a]:active:scale-95">
        {/* Header */}
        <div className="flex items-center justify-between p-6 border-b border-[#383838] sticky top-0 z-10 bg-[#15161A] rounded-t-xl">
          <div className="flex items-center gap-3">
            <Calendar className="w-5 h-5 text-[#C4A7FF]" />
            <h2 className="text-xl font-semibold text-white">Schedule {entityLabel} Email</h2>
          </div>
          <button
            onClick={onClose}
            disabled={isSaving}
            className="text-gray-500 hover:text-gray-300 transition-colors disabled:opacity-50"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Tabs */}
        <div className="flex border-b border-[#383838] sticky top-[73px] z-10 bg-[#15161A]">
          <button
            type="button"
            onClick={() => {
              setActiveTab('new');
              setEditingSchedule(null);
            }}
            className={`flex-1 px-6 py-3 text-sm font-medium transition-colors ${
              activeTab === 'new'
                ? 'text-[#C4A7FF] border-b-2 border-[#8E51FF] bg-[#8E51FF]/10'
                : 'text-gray-400 hover:text-gray-200 hover:bg-[#25262A]'
            }`}
          >
            <div className="flex items-center justify-center gap-2">
              <Plus className="w-4 h-4" />
              New Schedule
            </div>
          </button>
          <button
            type="button"
            onClick={() => setActiveTab('previous')}
            className={`flex-1 px-6 py-3 text-sm font-medium transition-colors ${
              activeTab === 'previous'
                ? 'text-[#C4A7FF] border-b-2 border-[#8E51FF] bg-[#8E51FF]/10'
                : 'text-gray-400 hover:text-gray-200 hover:bg-[#25262A]'
            }`}
          >
            <div className="flex items-center justify-center gap-2">
              <History className="w-4 h-4" />
              Previous Schedules
            </div>
          </button>
        </div>

        <div className="overflow-y-auto flex-1">
        {/* New Schedule Form */}
        {activeTab === 'new' && (
          <form onSubmit={handleSubmit} className="p-6 space-y-5">
          {entity && (
            <div className="bg-[#8E51FF]/10 border border-[#8E51FF]/30 rounded-lg p-3">
              <p className="text-sm text-gray-400">{entityLabel}:</p>
              <p className="text-sm font-medium text-white">{entity.name || `${entityLabel} ${entity.id}`}</p>
            </div>
          )}


          {/* Recipient Emails */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-2">
              Recipient Emails <span className="text-red-400">*</span>
            </label>
            
            {/* Selected Emails */}
            {recipientEmails.length > 0 && (
              <div className="flex flex-wrap gap-2 mb-2">
                {recipientEmails.map((email, index) => (
                  <span
                    key={index}
                    className="inline-flex items-center gap-1 px-2 py-1 bg-[#8E51FF]/20 text-[#C4A7FF] border border-[#8E51FF]/40 rounded-md text-sm"
                  >
                    {email}
                    <button
                      type="button"
                      onClick={() => handleRemoveEmail(email)}
                      className="text-[#C4A7FF] hover:text-white"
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
                          ? 'bg-[#25262A] text-gray-600 border-[#383838] cursor-not-allowed'
                          : 'bg-[#25262A] text-gray-300 border-[#383838] hover:bg-[#383838] hover:text-white'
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
                className={`flex-1 px-3 py-2 border rounded-md focus:outline-none focus:ring-2 bg-[#25262A] text-white placeholder-gray-500 ${
                  emailError
                    ? 'border-red-500 focus:ring-red-500'
                    : 'border-[#383838] focus:ring-[#8E51FF]'
                }`}
                disabled={isSaving}
              />
              <button
                type="button"
                onClick={handleAddEmail}
                disabled={isSaving || !newEmail.trim()}
                className="px-4 py-2 bg-[#8E51FF] text-white rounded-md hover:bg-[#7c3aed] disabled:opacity-40 disabled:cursor-not-allowed transition-colors flex items-center gap-2"
              >
                <Plus className="w-4 h-4" />
                Add
              </button>
            </div>
            {emailError && (
              <p className="mt-1 text-sm text-red-400">{emailError}</p>
            )}
          </div>

          {/* Include Sender */}
          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              id="includeSender"
              checked={includeSender}
              onChange={(e) => setIncludeSender(e.target.checked)}
              className="w-4 h-4 accent-[#8E51FF] border-[#383838] rounded"
              disabled={isSaving}
            />
            <label htmlFor="includeSender" className="text-sm text-gray-300 cursor-pointer">
              Include myself as a recipient
            </label>
          </div>

          {/* Schedule Options */}
          <div className="border-t border-[#383838] pt-5">
            <h3 className="text-sm font-medium text-gray-300 mb-4 flex items-center gap-2">
              <Clock className="w-4 h-4" />
              Schedule Settings
            </h3>

            {/* Frequency Selection */}
            <div className="mb-4">
              <label className="block text-sm font-medium text-gray-300 mb-2">
                Frequency <span className="text-red-400">*</span>
              </label>
              <div className="grid grid-cols-3 gap-3">
                {['daily', 'weekly', 'monthly'].map((freq) => (
                  <button
                    key={freq}
                    type="button"
                    onClick={() => {
                      setFrequency(freq);
                      setSelectedDays([]);
                      setSelectedDate('');
                    }}
                    disabled={isSaving}
                    className={`px-4 py-2 rounded-md border transition-colors text-sm font-medium ${
                      frequency === freq
                        ? 'bg-[#8E51FF] text-white border-[#8E51FF]'
                        : 'bg-[#25262A] text-gray-300 border-[#383838] hover:bg-[#383838]'
                    } disabled:opacity-50 disabled:cursor-not-allowed capitalize`}
                  >
                    {freq}
                  </button>
                ))}
              </div>
            </div>

            {/* Time Selection */}
            <div className="mb-4">
              <label className="block text-sm font-medium text-gray-300 mb-2">
                Time <span className="text-red-400">*</span>
              </label>
              {(() => {
                const { hour, minute, ampm } = getTimeParts(time);
                const hours = Array.from({ length: 12 }, (_, i) => String(i + 1));
                const minutes = Array.from({ length: 60 }, (_, i) => String(i).padStart(2, '0'));
                return (
                  <div className="flex gap-2">
                    <select
                      className="flex-1 px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                      value={hour}
                      disabled={isSaving}
                      onChange={(e) => setTime(`${e.target.value}:${minute} ${ampm}`)}
                    >
                      {hours.map((h) => (
                        <option key={h} value={h}>
                          {h}
                        </option>
                      ))}
                    </select>
                    <select
                      className="flex-1 px-3 py-1 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white text-sm"
                      value={minute}
                      disabled={isSaving}
                      onChange={(e) => setTime(`${hour}:${e.target.value} ${ampm}`)}
                    >
                      {minutes.map((m) => (
                        <option key={m} value={m}>
                          {m}
                        </option>
                      ))}
                    </select>
                    <select
                      className="flex-1 px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                      value={ampm}
                      disabled={isSaving}
                      onChange={(e) => setTime(`${hour}:${minute} ${e.target.value}`)}
                    >
                      <option value="AM">AM</option>
                      <option value="PM">PM</option>
                    </select>
                  </div>
                );
              })()}
            </div>

            {/* Timezone */}
            <div className="mb-4">
              <label className="block text-sm font-medium text-gray-300 mb-2">
                Timezone <span className="text-red-400">*</span>
              </label>

              {/* If timezone list failed, fall back to simple text input */}
              {timezonesError && !loadingTimezones && !commonTimezones.length && !allTimezones.length ? (
                <input
                  type="text"
                  value={timezone}
                  onChange={(e) => setTimezone(e.target.value)}
                  placeholder="e.g. Asia/Kolkata"
                  className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                  disabled={isSaving}
                  required
                />
              ) : (
                <div className="space-y-2">
                  {/* Dropdown showing common timezones + "Others..." */}
                  <select
                    value={
                      timezoneMode === 'all'
                        ? '__OTHERS__'
                        : timezone || ''
                    }
                    onChange={(e) => {
                      const value = e.target.value;
                      if (value === '__OTHERS__') {
                        setTimezoneMode('all');
                        setTimezoneSearch('');
                      } else {
                        setTimezoneMode('common');
                        setTimezone(value);
                      }
                    }}
                    disabled={isSaving || loadingTimezones}
                    className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                    required
                  >
                    {!commonTimezones.length && (
                      <option value="">
                        {loadingTimezones ? 'Loading timezones...' : 'Select timezone'}
                      </option>
                    )}
                    {commonTimezones.map((tz) => (
                      <option key={tz} value={tz}>
                        {tz}
                      </option>
                    ))}
                    {/* If current timezone is not in common list, still show it */}
                    {timezone &&
                      !commonTimezones.includes(timezone) && (
                        <option value={timezone}>{timezone}</option>
                      )}
                    <option value="__OTHERS__">Others…</option>
                  </select>

                  {/* Expanded "Others" area: search over all timezones */}
                  {timezoneMode === 'all' && (
                    <div className="space-y-2 border border-[#383838] rounded-md p-2 bg-[#1a1b1f]">
                      <input
                        type="text"
                        value={timezoneSearch}
                        onChange={(e) => setTimezoneSearch(e.target.value)}
                        placeholder="Search all timezones (e.g. Europe/London)"
                        className="w-full px-2 py-1 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white text-sm"
                        disabled={isSaving}
                      />
                      <div className="max-h-40 overflow-y-auto mt-1">
                        {(() => {
                          const search = timezoneSearch.trim().toLowerCase();
                          const list = (allTimezones.length ? allTimezones : commonTimezones).filter((tz) =>
                            tz.toLowerCase().includes(search)
                          );

                          if (search && list.length === 0) {
                            return (
                              <p className="px-2 py-1 text-xs text-gray-500">
                                No timezone found
                              </p>
                            );
                          }

                          return list.map((tz) => (
                            <button
                              key={tz}
                              type="button"
                              onClick={() => {
                                setTimezone(tz);
                                setTimezoneMode('common');
                                setTimezoneSearch('');
                              }}
                              className="w-full text-left px-2 py-1 text-sm text-gray-300 hover:bg-[#383838] hover:text-white"
                              disabled={isSaving}
                            >
                              {tz}
                            </button>
                          ));
                        })()}
                      </div>
                    </div>
                  )}
                </div>
              )}

              <p className="mt-1 text-xs text-gray-500">
                Default is detected from your browser (IANA timezone name).
              </p>
              {timezonesError && (
                <p className="mt-1 text-xs text-red-500">{timezonesError}</p>
              )}
            </div>

            {/* Weekly Day Selection */}
            {frequency === 'weekly' && (
              <div className="mb-4">
                <label className="block text-sm font-medium text-gray-300 mb-2">
                  Select Days <span className="text-red-400">*</span>
                </label>
                <div className="flex flex-wrap gap-2">
                  {weekDays.map((day) => (
                    <button
                      key={day.value}
                      type="button"
                      onClick={() => handleDayToggle(day.value)}
                      disabled={isSaving}
                      className={`px-3 py-2 rounded-md border transition-colors text-sm font-medium ${
                        selectedDays.includes(day.value)
                          ? 'bg-[#8E51FF] text-white border-[#8E51FF]'
                          : 'bg-[#25262A] text-gray-300 border-[#383838] hover:bg-[#383838]'
                      } disabled:opacity-50 disabled:cursor-not-allowed`}
                    >
                      {day.label}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* Monthly Date Selection */}
            {frequency === 'monthly' && (
              <div className="mb-4">
                <label className="block text-sm font-medium text-gray-300 mb-2">
                  Day of Month <span className="text-red-400">*</span>
                </label>
                <select
                  value={selectedDate}
                  onChange={(e) => setSelectedDate(e.target.value)}
                  className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                  disabled={isSaving}
                  required
                >
                  <option value="">Select day</option>
                  {Array.from({ length: 31 }, (_, i) => i + 1).map((day) => (
                    <option key={day} value={day}>
                      {day}
                      {day === 1 && 'st'}
                      {day === 2 && 'nd'}
                      {day === 3 && 'rd'}
                      {day > 3 && 'th'}
                    </option>
                  ))}
                </select>
              </div>
            )}
          </div>

          {/* Custom Subject */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-1">
              Custom Subject <span className="text-gray-400">(Optional)</span>
            </label>
            <input
              type="text"
              value={customSubject}
              onChange={(e) => setCustomSubject(e.target.value)}
              placeholder="Enter email subject"
              className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
              disabled={isSaving}
            />
          </div>

          {/* Custom Message */}
          <div>
            <label className="block text-sm font-medium text-gray-300 mb-1">
              Custom Message <span className="text-gray-400">(Optional)</span>
            </label>
            <textarea
              value={customMessage}
              onChange={(e) => setCustomMessage(e.target.value)}
              placeholder="Enter your message or comments..."
              rows={4}
              className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white resize-none"
              disabled={isSaving}
            />
          </div>

          {/* Submit Button */}
          <div className="flex gap-3 pt-4 border-t border-[#383838]">
            <button
              type="button"
              onClick={onClose}
              disabled={isSaving}
              className="flex-1 px-4 py-2 border border-[#383838] text-gray-300 rounded-md hover:bg-[#25262A] disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={isSaving || recipientEmails.length === 0}
              className="flex-1 px-4 py-2 bg-[#8E51FF] text-white rounded-md hover:bg-[#7c3aed] disabled:opacity-40 disabled:cursor-not-allowed transition-colors flex items-center justify-center gap-2"
            >
              {isSaving ? (
                <>
                  <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                    <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                    <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                  </svg>
                  Scheduling...
                </>
              ) : (
                <>
                  <Calendar className="w-4 h-4" />
                  Schedule {entityLabel}
                </>
              )}
            </button>
          </div>
        </form>
        )}

        {/* Previous Schedules List */}
        {activeTab === 'previous' && (
          <div className="p-6">
            {entity && (
              <div className="bg-[#8E51FF]/10 border border-[#8E51FF]/30 rounded-lg p-3 mb-4">
                <p className="text-sm text-gray-400">{entityLabel}:</p>
                <p className="text-sm font-medium text-white">{entity.name || `${entityLabel} ${entity.id}`}</p>
              </div>
            )}

            {loadingSchedules ? (
              <div className="flex items-center justify-center py-12">
                <svg className="animate-spin h-8 w-8 text-[#8E51FF]" viewBox="0 0 24 24">
                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                </svg>
                <span className="ml-3 text-gray-400">Loading schedules...</span>
              </div>
            ) : previousSchedules.length === 0 ? (
              <div className="text-center py-12">
                <History className="w-12 h-12 text-gray-600 mx-auto mb-4" />
                <p className="text-gray-400">No previous schedules found.</p>
                <p className="text-sm text-gray-500 mt-2">Create a new schedule to get started.</p>
              </div>
            ) : (
              <div className="space-y-4" key={refreshKey}>
                {previousSchedules.map((schedule) => (
                  <div
                    key={`${schedule.id}-${refreshKey}`}
                    className={`border rounded-lg p-4 transition-shadow ${
                      editingSchedule?.id === schedule.id
                        ? 'border-[#8E51FF] bg-[#8E51FF]/10 shadow-md'
                        : 'border-[#383838] hover:border-[#555] hover:shadow-md bg-[#1f2024]'
                    }`}
                  >
                    {editingSchedule?.id === schedule.id ? (
                      // Edit Form
                      <form onSubmit={handleUpdateSchedule} className="space-y-4">
                        <div className="flex items-center justify-between mb-4">
                          <h3 className="text-sm font-semibold text-[#C4A7FF]">Editing Schedule</h3>
                          <button
                            type="button"
                            onClick={handleCancelEdit}
                            disabled={isSaving}
                            className="text-gray-500 hover:text-gray-300"
                          >
                            <X className="w-4 h-4" />
                          </button>
                        </div>

                        {/* Recipient Emails */}
                        <div>
                          <label className="block text-sm font-medium text-gray-300 mb-2">
                            Recipient Emails <span className="text-red-400">*</span>
                          </label>
                          
                          {recipientEmails.length > 0 && (
                            <div className="flex flex-wrap gap-2 mb-2">
                              {recipientEmails.map((email, index) => (
                                <span
                                  key={index}
                                  className="inline-flex items-center gap-1 px-2 py-1 bg-[#8E51FF]/20 text-[#C4A7FF] border border-[#8E51FF]/40 rounded-md text-sm"
                                >
                                  {email}
                                  <button
                                    type="button"
                                    onClick={() => handleRemoveEmail(email)}
                                    className="text-[#C4A7FF] hover:text-white"
                                  >
                                    <XCircle className="w-3 h-3" />
                                  </button>
                                </span>
                              ))}
                            </div>
                          )}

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
                                  : 'border-[#383838] focus:ring-[#8E51FF]'
                              }`}
                              disabled={isSaving}
                            />
                            <button
                              type="button"
                              onClick={handleAddEmail}
                              disabled={isSaving || !newEmail.trim()}
                              className="px-4 py-2 bg-[#8E51FF] text-white rounded-md hover:bg-[#7c3aed] disabled:opacity-40 disabled:cursor-not-allowed transition-colors flex items-center gap-2"
                            >
                              <Plus className="w-4 h-4" />
                              Add
                            </button>
                          </div>
                          {emailError && (
                            <p className="mt-1 text-sm text-red-400">{emailError}</p>
                          )}
                        </div>

                        {/* Include Sender */}
                        <div className="flex items-center gap-2">
                          <input
                            type="checkbox"
                            id={`includeSender-${schedule.id}`}
                            checked={includeSender}
                            onChange={(e) => setIncludeSender(e.target.checked)}
                            className="w-4 h-4 accent-[#8E51FF] border-[#383838] rounded"
                            disabled={isSaving}
                          />
                          <label htmlFor={`includeSender-${schedule.id}`} className="text-sm text-gray-300 cursor-pointer">
                            Include myself as a recipient
                          </label>
                        </div>

                        {/* Schedule Options */}
                        <div className="border-t border-[#383838] pt-4">
                          <h4 className="text-sm font-medium text-gray-300 mb-3 flex items-center gap-2">
                            <Clock className="w-4 h-4" />
                            Schedule Settings
                          </h4>

                          {/* Frequency */}
                          <div className="mb-3">
                            <label className="block text-sm font-medium text-gray-300 mb-2">
                              Frequency <span className="text-red-400">*</span>
                            </label>
                            <div className="grid grid-cols-3 gap-2">
                              {['daily', 'weekly', 'monthly'].map((freq) => (
                                <button
                                  key={freq}
                                  type="button"
                                  onClick={() => {
                                    setFrequency(freq);
                                    setSelectedDays([]);
                                    setSelectedDate('');
                                  }}
                                  disabled={isSaving}
                                  className={`px-3 py-2 rounded-md border transition-colors text-sm font-medium ${
                                    frequency === freq
                                      ? 'bg-[#8E51FF] text-white border-[#8E51FF]'
                                      : 'bg-[#25262A] text-gray-300 border-[#383838] hover:bg-[#383838]'
                                  } disabled:opacity-50 disabled:cursor-not-allowed capitalize`}
                                >
                                  {freq}
                                </button>
                              ))}
                            </div>
                          </div>

                          {/* Time */}
                          <div className="mb-3">
                            <label className="block text-sm font-medium text-gray-300 mb-2">
                              Time <span className="text-red-400">*</span>
                            </label>
                            {(() => {
                              const { hour, minute, ampm } = getTimeParts(time);
                              const hours = Array.from({ length: 12 }, (_, i) => String(i + 1));
                              const minutes = Array.from({ length: 60 }, (_, i) => String(i).padStart(2, '0'));
                              return (
                                <div className="flex gap-2">
                                  <select
                                    className="flex-1 px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                                    value={hour}
                                    disabled={isSaving}
                                    onChange={(e) => setTime(`${e.target.value}:${minute} ${ampm}`)}
                                  >
                                    {hours.map((h) => (
                                      <option key={h} value={h}>
                                        {h}
                                      </option>
                                    ))}
                                  </select>
                                  <select
                                    className="flex-1 px-3 py-1 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white text-sm"
                                    value={minute}
                                    disabled={isSaving}
                                    onChange={(e) => setTime(`${hour}:${e.target.value} ${ampm}`)}
                                  >
                                    {minutes.map((m) => (
                                      <option key={m} value={m}>
                                        {m}
                                      </option>
                                    ))}
                                  </select>
                                  <select
                                    className="flex-1 px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                                    value={ampm}
                                    disabled={isSaving}
                                    onChange={(e) => setTime(`${hour}:${minute} ${e.target.value}`)}
                                  >
                                    <option value="AM">AM</option>
                                    <option value="PM">PM</option>
                                  </select>
                                </div>
                              );
                            })()}
                          </div>

                          {/* Timezone */}
                          <div className="mb-3">
                            <label className="block text-sm font-medium text-gray-300 mb-2">
                              Timezone <span className="text-red-400">*</span>
                            </label>

                            {/* Same dropdown + "Others" behavior as new schedule */}
                            {timezonesError && !loadingTimezones && !commonTimezones.length && !allTimezones.length ? (
                              <input
                                type="text"
                                value={timezone}
                                onChange={(e) => setTimezone(e.target.value)}
                                placeholder="e.g. Asia/Kolkata"
                                className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                                disabled={isSaving}
                                required
                              />
                            ) : (
                              <div className="space-y-2">
                                <select
                                  value={
                                    timezoneMode === 'all'
                                      ? '__OTHERS__'
                                      : timezone || ''
                                  }
                                  onChange={(e) => {
                                    const value = e.target.value;
                                    if (value === '__OTHERS__') {
                                      setTimezoneMode('all');
                                      setTimezoneSearch('');
                                    } else {
                                      setTimezoneMode('common');
                                      setTimezone(value);
                                    }
                                  }}
                                  disabled={isSaving || loadingTimezones}
                                  className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                                  required
                                >
                                  {!commonTimezones.length && (
                                    <option value="">
                                      {loadingTimezones ? 'Loading timezones...' : 'Select timezone'}
                                    </option>
                                  )}
                                  {commonTimezones.map((tz) => (
                                    <option key={tz} value={tz}>
                                      {tz}
                                    </option>
                                  ))}
                                  {/* If current timezone is not in common list, still show it */}
                                  {timezone &&
                                    !commonTimezones.includes(timezone) && (
                                      <option value={timezone}>{timezone}</option>
                                    )}
                                  <option value="__OTHERS__">Others…</option>
                                </select>

                                {timezoneMode === 'all' && (
                                  <div className="space-y-2 border border-[#383838] rounded-md p-2 bg-[#1a1b1f]">
                                    <input
                                      type="text"
                                      value={timezoneSearch}
                                      onChange={(e) => setTimezoneSearch(e.target.value)}
                                      placeholder="Search all timezones (e.g. Europe/London)"
                                      className="w-full px-2 py-1 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white text-sm"
                                      disabled={isSaving}
                                    />
                                    <div className="max-h-40 overflow-y-auto mt-1">
                                      {(() => {
                                        const search = timezoneSearch.trim().toLowerCase();
                                        const list = (allTimezones.length ? allTimezones : commonTimezones).filter((tz) =>
                                          tz.toLowerCase().includes(search)
                                        );

                                        if (search && list.length === 0) {
                                          return (
                                            <p className="px-2 py-1 text-xs text-gray-500">
                                              No timezone found
                                            </p>
                                          );
                                        }

                                        return list.map((tz) => (
                                          <button
                                            key={tz}
                                            type="button"
                                            onClick={() => {
                                              setTimezone(tz);
                                              setTimezoneMode('common');
                                              setTimezoneSearch('');
                                            }}
                                            className="w-full text-left px-2 py-1 text-sm text-gray-300 hover:bg-[#383838] hover:text-white"
                                            disabled={isSaving}
                                          >
                                            {tz}
                                          </button>
                                        ));
                                      })()}
                                    </div>
                                  </div>
                                )}
                              </div>
                            )}
                          </div>

                          {/* Weekly Days */}
                          {frequency === 'weekly' && (
                            <div className="mb-3">
                              <label className="block text-sm font-medium text-gray-300 mb-2">
                                Select Days <span className="text-red-400">*</span>
                              </label>
                              <div className="flex flex-wrap gap-2">
                                {weekDays.map((day) => (
                                  <button
                                    key={day.value}
                                    type="button"
                                    onClick={() => handleDayToggle(day.value)}
                                    disabled={isSaving}
                                    className={`px-3 py-2 rounded-md border transition-colors text-sm font-medium ${
                                      selectedDays.includes(day.value)
                                        ? 'bg-[#8E51FF] text-white border-[#8E51FF]'
                                        : 'bg-[#25262A] text-gray-300 border-[#383838] hover:bg-[#383838]'
                                    } disabled:opacity-50 disabled:cursor-not-allowed`}
                                  >
                                    {day.label}
                                  </button>
                                ))}
                              </div>
                            </div>
                          )}

                          {/* Monthly Date */}
                          {frequency === 'monthly' && (
                            <div className="mb-3">
                              <label className="block text-sm font-medium text-gray-300 mb-2">
                                Day of Month <span className="text-red-400">*</span>
                              </label>
                              <select
                                value={selectedDate}
                                onChange={(e) => setSelectedDate(e.target.value)}
                                className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                                disabled={isSaving}
                                required
                              >
                                <option value="">Select day</option>
                                {Array.from({ length: 31 }, (_, i) => i + 1).map((day) => (
                                  <option key={day} value={day}>
                                    {day}
                                    {day === 1 && 'st'}
                                    {day === 2 && 'nd'}
                                    {day === 3 && 'rd'}
                                    {day > 3 && 'th'}
                                  </option>
                                ))}
                              </select>
                            </div>
                          )}
                        </div>

                        {/* Custom Subject */}
                        <div>
                          <label className="block text-sm font-medium text-gray-300 mb-1">
                            Custom Subject <span className="text-gray-400">(Optional)</span>
                          </label>
                          <input
                            type="text"
                            value={customSubject}
                            onChange={(e) => setCustomSubject(e.target.value)}
                            placeholder="Enter email subject"
                            className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white"
                            disabled={isSaving}
                          />
                        </div>

                        {/* Custom Message */}
                        <div>
                          <label className="block text-sm font-medium text-gray-300 mb-1">
                            Custom Message <span className="text-gray-400">(Optional)</span>
                          </label>
                          <textarea
                            value={customMessage}
                            onChange={(e) => setCustomMessage(e.target.value)}
                            placeholder="Enter your message or comments..."
                            rows={3}
                            className="w-full px-3 py-2 border border-[#383838] rounded-md focus:outline-none focus:ring-2 focus:ring-[#8E51FF] bg-[#25262A] text-white resize-none"
                            disabled={isSaving}
                          />
                        </div>

                        {/* Action Buttons */}
                        <div className="flex gap-2 pt-3 border-t border-[#383838]">
                          <button
                            type="button"
                            onClick={handleCancelEdit}
                            disabled={isSaving}
                            className="flex-1 px-4 py-2 border border-[#383838] text-gray-300 rounded-md hover:bg-[#25262A] disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                          >
                            Cancel
                          </button>
                          <button
                            type="submit"
                            disabled={isSaving || recipientEmails.length === 0}
                            className="flex-1 px-4 py-2 bg-[#8E51FF] text-white rounded-md hover:bg-[#7c3aed] disabled:opacity-40 disabled:cursor-not-allowed transition-colors flex items-center justify-center gap-2"
                          >
                            {isSaving ? (
                              <>
                                <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                                </svg>
                                Updating...
                              </>
                            ) : (
                              <>
                                <Edit className="w-4 h-4" />
                                Update Schedule
                              </>
                            )}
                          </button>
                        </div>
                      </form>
                    ) : (
                      // Display View
                      <div className="flex items-start justify-between">
                        <div className="flex-1">
                          <div className="flex items-center gap-2 mb-2">
                            <Clock className="w-4 h-4 text-gray-500" />
                            <span className="text-sm font-medium text-white">
                              {formatScheduleInfo(schedule)}
                            </span>
                          </div>
                          
                          {schedule.recipient_emails && schedule.recipient_emails.length > 0 && (
                            <div className="mb-2">
                              <p className="text-xs text-gray-500 mb-1">Recipients:</p>
                              <div className="flex flex-wrap gap-1">
                                {schedule.recipient_emails.map((email, idx) => (
                                  <span
                                    key={idx}
                                    className="inline-flex items-center px-2 py-0.5 bg-[#25262A] text-gray-300 border border-[#383838] rounded text-xs"
                                  >
                                    {email}
                                  </span>
                                ))}
                              </div>
                            </div>
                          )}

                          {schedule.custom_subject && (
                            <div className="mb-2">
                              <p className="text-xs text-gray-500 mb-1">Subject:</p>
                              <p className="text-sm text-gray-200">{schedule.custom_subject}</p>
                            </div>
                          )}

                          {schedule.custom_message && (
                            <div className="mb-2">
                              <p className="text-xs text-gray-500 mb-1">Message:</p>
                              <p className="text-sm text-gray-300">{schedule.custom_message}</p>
                            </div>
                          )}

                          {schedule.include_sender !== false && (
                            <p className="text-xs text-gray-500">Includes sender as recipient</p>
                          )}
                        </div>

                        <div className="flex items-center gap-2 ml-4">
                          <button
                            type="button"
                            onClick={() => handleEditSchedule(schedule)}
                            disabled={
                              deletingScheduleId === schedule.id || 
                              (editingSchedule && editingSchedule.id !== schedule.id) ||
                              loadingScheduleDetails === schedule.id
                            }
                            className="p-2 text-[#C4A7FF] hover:bg-[#8E51FF]/20 rounded-md transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                            title="Edit schedule"
                          >
                            {loadingScheduleDetails === schedule.id ? (
                              <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                              </svg>
                            ) : (
                              <Edit className="w-4 h-4" />
                            )}
                          </button>
                          <button
                            type="button"
                            onClick={() => handleDeleteClick(schedule)}
                            disabled={deletingScheduleId === schedule.id || editingSchedule?.id === schedule.id}
                            className="p-2 text-red-600 hover:bg-red-50 rounded-md transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                            title="Delete schedule"
                          >
                            {deletingScheduleId === schedule.id ? (
                              <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                              </svg>
                            ) : (
                              <Trash2 className="w-4 h-4" />
                            )}
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}

            <div className="mt-6 pt-4 border-t border-[#383838]">
              <button
                type="button"
                onClick={onClose}
                className="w-full px-4 py-2 border border-[#383838] text-gray-300 rounded-md hover:bg-[#25262A] transition-colors"
              >
                Close
              </button>
            </div>
          </div>
        )}
        </div>{/* end scrollable content */}
      </div>
    </div>

      {/* Delete Confirmation Modal */}
      {showDeleteConfirm && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 backdrop-blur-sm">
          <div className="bg-[#15161A] border border-[#383838] rounded-xl shadow-xl w-full max-w-md mx-4 p-6 [&_button]:transform-gpu [&_button]:transition-all [&_button]:duration-200 [&_button]:ease-out [&_button]:hover:scale-[1.03] [&_button]:active:scale-95">
            <h3 className="text-lg font-semibold text-white mb-3">Delete Schedule</h3>
            <p className="text-gray-400 mb-6">
              Are you sure you want to delete this schedule? This action cannot be undone.
            </p>
            
            {scheduleToDelete && (
              <div className="bg-[#25262A] border border-[#383838] rounded-lg p-3 mb-6">
                <p className="text-sm text-gray-400">Schedule:</p>
                <p className="text-sm font-medium text-white">{formatScheduleInfo(scheduleToDelete)}</p>
              </div>
            )}

            <div className="flex gap-3">
              <button
                type="button"
                onClick={handleCancelDelete}
                disabled={deletingScheduleId !== null}
                className="flex-1 px-4 py-2 border border-[#383838] text-gray-300 rounded-md hover:bg-[#25262A] disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={handleConfirmDelete}
                disabled={deletingScheduleId !== null}
                className="flex-1 px-4 py-2 bg-red-600 text-white rounded-md hover:bg-red-700 disabled:bg-gray-300 disabled:cursor-not-allowed transition-colors flex items-center justify-center gap-2"
              >
                {deletingScheduleId !== null ? (
                  <>
                    <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                      <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none"></circle>
                      <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                    </svg>
                    Deleting...
                  </>
                ) : (
                  <>
                    <Trash2 className="w-4 h-4" />
                    Yes, Delete
                  </>
                )}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
};

export default ScheduleReportModal;
