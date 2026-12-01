import React, { useState, useRef, useEffect, useMemo } from 'react';
import { MessageCircle, Send, X, Loader2, History, Settings, BarChart3, ChevronDown, RotateCcw, Trash2, Square, Store } from 'lucide-react';
import allySvg from '../assets/images/new_ally.png';
import SpeechRecognition, { useSpeechRecognition } from 'react-speech-recognition';
import MarkdownRenderer from './MarkdownRenderer';
import { 
  useDashboardAIAssistMutation,
  useCancelDashboardAIAssistMutation,
  useGetDashboardChatMessagesQuery,
  useGetDashboardVersionsQuery,
  useRevertDashboardToVersionMutation,
  useUndoDashboardModificationMutation,
  useCanUndoDashboardModificationQuery,
  useGetDashboardVersionStatsQuery,
  useCleanupDashboardVersionsMutation,
  useGetConnectionsQuery,
  useUpdateDashboardMutation
} from '../store/api/connectionsApi';
import { useAIThinking } from '../contexts/AIThinkingContext';
import { getApiUrl } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { formatRelativeTime, formatDateTimeForUser } from '../utils/timeFormatter';
import { streamAIRequest, getStreamingEndpoint } from '../utils/sseStreamHandler';
import {
  extractResumeAnswerText,
  interruptCardMarkdown,
  mergeClarificationPayload,
} from '../utils/clarificationUtils';
import { isShopifyConnection } from '../utils/shopifyConnectionHelpers';
import { useAuth } from '../contexts/AuthContext';
import { ActivityTimeline } from './ActivityTimeline';
import { buildPhaseBadge } from './PipelineAccordion';
import { legacyPipelineToGroups } from '../utils/activityTimeline';
import { resolveUserAvatar } from '../utils/userAvatar';

import { EMPTY_ARRAY } from '../utils/emptyArray';

// ── Clarification multi-choice card ──────────────────────────────────────────
const ClarificationInterruptCard = ({ payload, onSubmit, disabled }) => {
  const [answers, setAnswers] = React.useState(() =>
    (payload?.questions ?? []).map(q => ({
      question_id: q.question_id,
      question_text: q.question_text,
      answer: q.question_type === 'multi_choice' ? [] : '',
    }))
  );

  const updateAnswer = (qid, value) => {
    setAnswers(prev => prev.map(a => a.question_id === qid ? { ...a, answer: value } : a));
  };

  const allAnswered = answers.every(a =>
    Array.isArray(a.answer) ? a.answer.length > 0 : a.answer.trim() !== ''
  );

  return (
    <div className="mt-3 space-y-4 text-left">
      {(payload?.questions ?? []).map((q) => {
        const ans = answers.find(a => a.question_id === q.question_id);
        return (
          <div key={q.question_id} className="space-y-2">
            <p className="text-sm text-slate-200 font-medium">{q.question_text}</p>
            {q.question_type === 'single_choice' && (
              <div className="space-y-1.5">
                {(q.options ?? []).map(opt => (
                  <label key={opt} className="flex items-center gap-2.5 cursor-pointer group">
                    <input
                      type="radio"
                      name={q.question_id}
                      value={opt}
                      checked={ans?.answer === opt}
                      onChange={() => updateAnswer(q.question_id, opt)}
                      disabled={disabled}
                      className="accent-violet-500 w-3.5 h-3.5"
                    />
                    <span className="text-sm text-slate-300 group-hover:text-slate-100 transition-colors">{opt}</span>
                  </label>
                ))}
              </div>
            )}
            {q.question_type === 'multi_choice' && (
              <div className="space-y-1.5">
                {(q.options ?? []).map(opt => {
                  const checked = Array.isArray(ans?.answer) && ans.answer.includes(opt);
                  return (
                    <label key={opt} className="flex items-center gap-2.5 cursor-pointer group">
                      <input
                        type="checkbox"
                        value={opt}
                        checked={checked}
                        onChange={(e) => {
                          const curr = Array.isArray(ans?.answer) ? ans.answer : [];
                          updateAnswer(q.question_id, e.target.checked ? [...curr, opt] : curr.filter(v => v !== opt));
                        }}
                        disabled={disabled}
                        className="accent-violet-500 w-3.5 h-3.5"
                      />
                      <span className="text-sm text-slate-300 group-hover:text-slate-100 transition-colors">{opt}</span>
                    </label>
                  );
                })}
              </div>
            )}
            {q.question_type === 'free_text' && (
              <input
                type="text"
                value={ans?.answer || ''}
                onChange={e => updateAnswer(q.question_id, e.target.value)}
                disabled={disabled}
                placeholder="Type your answer…"
                className="w-full px-3 py-2 rounded-lg bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50 disabled:opacity-50"
              />
            )}
          </div>
        );
      })}
      <button
        onClick={() => onSubmit({ answers })}
        disabled={disabled || !allAnswered}
        className="px-4 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 disabled:cursor-not-allowed text-sm text-white font-medium transition-colors"
      >
        Continue
      </button>
    </div>
  );
};

// ── Inline interrupt form (Query Plan, Questions, etc) ─────────────────────────
const InlineChatInterrupt = ({ interruptType, interruptPayload, isActive, isLoading, onSubmit }) => {
  const [clarAnswer, setClarAnswer] = React.useState('');
  const [editComment, setEditComment] = React.useState('');
  const [editMode, setEditMode] = React.useState(false);

  if (!isActive) return null;

  if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
    const { plan_markdown, markdown, steps_summary = [], plan_changes_summary = [], revision_count = 0, max_revisions = 3 } = interruptPayload ?? {};
    const resolvedPlanMarkdown = plan_markdown || markdown || '';
    const isLastRevision = revision_count === max_revisions - 1;
    return (
      <div className="mt-3 rounded-xl border border-violet-500/30 bg-[#1B1C21] overflow-hidden text-left">
        <div className="px-4 py-2.5 border-b border-white/10">
          <span className="text-xs font-semibold text-violet-400 uppercase tracking-wide">Query Plan</span>
        </div>
        <div className="px-4 py-3 space-y-3">
          {revision_count > 0 && plan_changes_summary.length > 0 && (
            <div className="rounded-lg border border-yellow-500/20 bg-yellow-500/5 p-3">
              <p className="text-xs font-medium text-yellow-400 mb-1">Plan updated</p>
              <ul className="space-y-0.5">
                {plan_changes_summary.map((change, i) => (
                  <li key={i} className="text-xs text-yellow-300">• {change}</li>
                ))}
              </ul>
            </div>
          )}
          {isLastRevision && (
            <div className="rounded-lg border border-amber-500/20 bg-amber-500/5 px-3 py-2">
              <p className="text-xs text-amber-400">Last revision — next edit auto-approves.</p>
            </div>
          )}
          {resolvedPlanMarkdown && (
            <div style={{ fontFamily: "'Inter Tight', sans-serif", fontWeight: 500, color: '#F3F4F6' }} className="text-[15px]">
              <MarkdownRenderer content={resolvedPlanMarkdown} />
            </div>
          )}
          {steps_summary.length > 0 && (
            <div className="space-y-1 pt-1">
              {steps_summary.map((step, i) => (
                <div key={i} className="flex items-center gap-2 text-xs text-slate-400">
                  <span className="w-1.5 h-1.5 rounded-full bg-violet-400 flex-shrink-0" />
                  <span>{step.label}</span>
                  {step.tool && <span className="text-slate-600">· {step.tool}</span>}
                </div>
              ))}
            </div>
          )}
          {!editMode ? (
            <div className="flex gap-2 pt-1 flex-wrap">
              <button onClick={() => onSubmit({ action: 'approve' })} disabled={isLoading}
                className="px-4 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors">
                Approve
              </button>
              <button onClick={() => setEditMode(true)} disabled={isLoading}
                className="px-4 py-1.5 rounded-full border border-white/20 hover:border-white/40 disabled:opacity-40 text-sm text-slate-300 font-medium transition-colors">
                Request changes
              </button>
            </div>
          ) : (
            <div className="space-y-2 pt-1">
              <textarea value={editComment} onChange={e => setEditComment(e.target.value)} rows={3} autoFocus
                placeholder="Describe the changes you'd like…"
                className="w-full px-3 py-2 rounded-lg bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50 resize-none"
              />
              <div className="flex gap-2">
                <button onClick={() => onSubmit({ action: 'edit', comment: editComment })}
                  disabled={isLoading || !editComment.trim()}
                  className="px-4 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors">
                  Send revision
                </button>
                <button onClick={() => setEditMode(false)} disabled={isLoading}
                  className="px-4 py-1.5 rounded-full border border-white/20 text-sm text-slate-400 hover:text-slate-200 transition-colors">
                  Cancel
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    );
  }

  if (interruptType === 'plan_clarification') {
    const markdown = interruptCardMarkdown(interruptPayload);
    return (
      <div className="mt-3 rounded-xl border border-violet-500/30 bg-[#1B1C21] px-4 py-3 space-y-2 text-left">
        <p className="text-[11px] font-semibold text-violet-400 uppercase tracking-wide">A few questions before I build your plan</p>
        {markdown ? (
          <div className="rounded-lg border border-white/10 bg-[#0F1016] px-3 py-2">
            <MarkdownRenderer content={markdown} />
          </div>
        ) : (
          <p className="text-xs text-slate-500">No specific questions were returned. Type skip to continue.</p>
        )}
        <div className="flex items-center gap-2">
          <input type="text" value={clarAnswer} onChange={e => setClarAnswer(e.target.value)}
            placeholder="Type your answer…" autoFocus disabled={isLoading}
            className="flex-1 px-3 py-1.5 rounded-full bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50 disabled:opacity-50"
            onKeyDown={e => { if (e.key === 'Enter' && clarAnswer.trim()) onSubmit({ message: clarAnswer.trim() }); }}
          />
          <button onClick={() => onSubmit({ message: clarAnswer.trim() })} disabled={!clarAnswer.trim() || isLoading}
            className="px-3.5 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors flex-shrink-0">
            Send
          </button>
          <button
            type="button"
            onClick={() => onSubmit({ message: 'skip' })}
            disabled={isLoading}
            className="px-3.5 py-1.5 rounded-full border border-white/20 text-slate-300 hover:text-white disabled:opacity-40 text-sm font-medium transition-colors flex-shrink-0"
          >
            Skip
          </button>
        </div>
        <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
      </div>
    );
  }

  if (interruptType === 'intent_clarification') {
    const options = interruptPayload?.options ?? [];
    return (
      <div className="mt-3 flex flex-wrap gap-1.5 text-left">
        {options.map((opt, i) => (
          <button key={i} onClick={() => onSubmit({ choice: opt })} disabled={isLoading}
            className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40">
            {opt}
          </button>
        ))}
      </div>
    );
  }

  if (interruptType === 'conflict_detected') {
    const choices = interruptPayload?.choices ?? [];
    return (
      <div className="mt-3 flex flex-wrap gap-1.5 text-left">
        {choices.map((choice, i) => (
          <button key={i} onClick={() => onSubmit({ choice: String(i + 1) })} disabled={isLoading}
            className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40">
            {choice}
          </button>
        ))}
      </div>
    );
  }

  if (interruptType === 'stale_hint') {
    const uniqueOptions = [...new Set(interruptPayload?.options ?? [])];
    if (uniqueOptions.length === 0) {
      return (
        <div className="mt-3 space-y-1.5 text-left">
          {interruptPayload?.question && (
            <p className="text-sm text-slate-300 leading-snug">{interruptPayload.question}</p>
          )}
          <p className="text-[11px] text-slate-500 italic">Type a data source name in the chat box below and hit Send.</p>
          <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
        </div>
      );
    }
    return (
      <div className="mt-3 flex flex-wrap gap-1.5 text-left">
        {uniqueOptions.map((opt, i) => (
          <button key={i} onClick={() => onSubmit({ choice: opt })} disabled={isLoading}
            className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40">
            {opt}
          </button>
        ))}
      </div>
    );
  }

  const questions = interruptPayload?.questions ?? [];
  if (questions.length > 0) {
    return (
      <div className="mt-3">
        <ClarificationInterruptCard payload={interruptPayload} onSubmit={onSubmit} disabled={isLoading} />
      </div>
    );
  }

  const clarificationQuestion = interruptPayload?.question ?? null;
  if (clarificationQuestion) {
    return (
      <div className="mt-3 rounded-xl border border-violet-500/30 bg-[#1B1C21] px-4 py-3 space-y-2 text-left">
        <p className="text-sm text-slate-300 leading-snug">{clarificationQuestion}</p>
        <div className="flex items-center gap-2">
          <input type="text" value={clarAnswer} onChange={e => setClarAnswer(e.target.value)}
            placeholder="Type your answer…" autoFocus disabled={isLoading}
            className="flex-1 px-3 py-1.5 rounded-full bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50 disabled:opacity-50"
            onKeyDown={e => { if (e.key === 'Enter' && clarAnswer.trim()) onSubmit({ answers: [{ answer: clarAnswer.trim() }] }); }}
          />
          <button onClick={() => onSubmit({ answers: [{ answer: clarAnswer.trim() }] })}
            disabled={!clarAnswer.trim() || isLoading}
            className="px-3.5 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors flex-shrink-0">
            Send
          </button>
        </div>
      </div>
    );
  }

  return null;
};

// ── Translation helpers for resume value formatting ──────────────────────────
const buildInterruptUserMessage = (interruptType, resumeValue) => {
  if (typeof resumeValue === 'string') return resumeValue;
  if (interruptType === 'clarification') {
    const answers = Array.isArray(resumeValue?.answers) ? resumeValue.answers : [];
    if (answers.length === 1) {
      const a = answers[0];
      return Array.isArray(a.answer) ? a.answer.join(', ') : String(a.answer ?? a.value ?? '');
    }
    return answers
      .map(a => `${a.question_text}\n${Array.isArray(a.answer) ? a.answer.join(', ') : String(a.answer ?? a.value ?? '')}`)
      .join('\n\n');
  }
  if (interruptType === 'plan_clarification') {
    return resumeValue?.message || resumeValue?.correction || String(resumeValue);
  }
  if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
    return resumeValue?.action === 'approve'
      ? 'Approved'
      : resumeValue?.comment || 'Edit requested';
  }
  if (interruptType === 'stale_hint' || interruptType === 'intent_clarification' || interruptType === 'conflict_detected') {
    return resumeValue?.choice ?? JSON.stringify(resumeValue);
  }
  return JSON.stringify(resumeValue);
};

const extractResumeAnswer = (interruptType, resumeValue) => (
  extractResumeAnswerText(interruptType, resumeValue)
);

const DashboardAIChat = ({ isOpen, onClose, dashboardData, onDashboardUpdate, prefilledMessage = '' }) => {
  // console.log('user:', user);
  const { user } = useAuth();
  const roles = Array.isArray(user?.roles) ? user.roles : [];
  const isSuperadmin = roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
  const userAvatarSrc = isSuperadmin
    ? '/proactive.png'
    : resolveUserAvatar(user, '/proactive.png');
  const [messages, setMessages] = useState([]);
  const [activeInterrupt, setActiveInterrupt] = useState(null);
  const [inputMessage, setInputMessage] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [showSuggestions, setShowSuggestions] = useState(true);
  const [showVersionDropdown, setShowVersionDropdown] = useState(false);
  const [showVersionStats, setShowVersionStats] = useState(false);
  const messagesEndRef = useRef(null);
  const inputRef = useRef(null);
  const versionDropdownRef = useRef(null);
  const { setAIThinking, currentStage, progressStages } = useAIThinking();
  const [streamingMessage, setStreamingMessage] = useState('');
  const [streamingSteps, setStreamingSteps] = useState([]);
  const [pipelinePhases, setPipelinePhases] = useState([]);
  const pipelineStartRef = useRef(null);
  const [showScrollTop, setShowScrollTop] = useState(false);
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const messagesContainerRef = useRef(null);
  const [showConnectionSelector, setShowConnectionSelector] = useState(false);
  const [selectedConnectionId, setSelectedConnectionId] = useState(dashboardData?.connection_id || null);

  // Safety: always render messages in ASC order (oldest -> newest),
  // even if the backend returns DESC or pagination merges get messy.
  const displayMessages = useMemo(() => {
    const toSortable = (v) => (v instanceof Date ? v.toISOString() : String(v ?? ''));
    return [...messages].sort((a, b) => {
      const t = toSortable(a.timestamp ?? a.created_at).localeCompare(toSortable(b.timestamp ?? b.created_at));
      if (t !== 0) return t;
      return (Number(a.id) || 0) - (Number(b.id) || 0);
    });
  }, [messages]);

  // When the pipeline finishes, we want the accordion to sit right above the
  // latest assistant reply (even if ids change after refetch/save).
  const lastAssistantMessageId = useMemo(() => {
    for (let i = displayMessages.length - 1; i >= 0; i -= 1) {
      const m = displayMessages[i];
      if (m?.type !== 'user') return m.id;
    }
    return null;
  }, [displayMessages]);
  
  // Speech recognition
  const { transcript, listening, resetTranscript, browserSupportsSpeechRecognition } = useSpeechRecognition();
  const silenceTimerRef = useRef(null);
  const lastTranscriptRef = useRef('');
  
  // Dashboard AI Assistant mutation
  const [dashboardAIAssist] = useDashboardAIAssistMutation();
  const [cancelDashboardAIAssist] = useCancelDashboardAIAssistMutation();


  // Pagination state for chat messages
  const [currentPage, setCurrentPage] = useState(1);
  const [allMessages, setAllMessages] = useState([]);
  const [hasMoreMessages, setHasMoreMessages] = useState(false);
  const [isLoadingMore, setIsLoadingMore] = useState(false);

  // Get dashboard chat messages with pagination
  const { data: chatHistoryData, isLoading: isLoadingHistory, error: chatHistoryError, refetch: refetchChatHistory } = useGetDashboardChatMessagesQuery(
    { dashboardId: dashboardData?.id, page: currentPage, limit: 30 },
    { skip: !isOpen || !dashboardData?.id }
  );

  // Dashboard Versioning queries and mutations
  const { data: dashboardVersions = EMPTY_ARRAY, isLoading: loadingVersions, refetch: refetchVersions } = useGetDashboardVersionsQuery(
    dashboardData?.id,
    { skip: !dashboardData?.id || !isOpen }
  );

  const { data: canUndoData } = useCanUndoDashboardModificationQuery(
    dashboardData?.id,
    { skip: !dashboardData?.id || !isOpen }
  );

  const { data: versionStats } = useGetDashboardVersionStatsQuery(
    dashboardData?.id,
    { skip: !dashboardData?.id || !isOpen }
  );

  const [revertToVersion] = useRevertDashboardToVersionMutation();
  const [undoModification] = useUndoDashboardModificationMutation();
  const [cleanupVersions] = useCleanupDashboardVersionsMutation();

  // Get connections for connection selector
  const { data: connectionsData = EMPTY_ARRAY } = useGetConnectionsQuery();
  const connections = connectionsData;
  const connection = useMemo(
    () => connections.find((c) => c.id === selectedConnectionId || c.id === dashboardData?.connection_id) || null,
    [connections, selectedConnectionId, dashboardData?.connection_id]
  );

  // Update dashboard mutation
  const [updateDashboard] = useUpdateDashboardMutation();


  // Handle clicks outside the version dropdown
  useEffect(() => {
    const handleClickOutside = (event) => {
      if (versionDropdownRef.current && !versionDropdownRef.current.contains(event.target)) {
        setShowVersionDropdown(false);
      }
    };

    if (showVersionDropdown) {
      document.addEventListener('mousedown', handleClickOutside);
    }

    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, [showVersionDropdown]);

  // Load chat history when component opens or chat history changes
  useEffect(() => {
    if (chatHistoryData && isOpen) {
      const { messages: newMessages, pagination } = chatHistoryData;
      
      if (newMessages && Array.isArray(newMessages)) {
        const formattedMessages = newMessages.map(msg => ({
          id: msg.id,
          type: msg.message_type === 'user' ? 'user' : 'assistant',
          content: msg.content,
          // Preserve the raw backend-created timestamp string so our
          // time formatter can interpret it as UTC and display correctly.
          timestamp: msg.created_at || new Date(),
          responseType: msg.message_type === 'assistant' ? 'answer' : undefined,
          widgetId: undefined,
          widgetData: undefined
        }));
        
        if (currentPage === 1) {
          // First page - replace all messages
          setMessages(formattedMessages);
          setAllMessages(formattedMessages);
        } else {
          // Subsequent pages - prepend older messages
          setMessages(prev => [...formattedMessages, ...prev]);
          setAllMessages(prev => [...formattedMessages, ...prev]);
        }
        
        // Check if there are more pages
        if (pagination) {
          setHasMoreMessages(pagination.page < pagination.total_pages);
        }
        
        setShowSuggestions(formattedMessages.length === 0 && currentPage === 1);
      }
    } else if (isOpen && dashboardData?.id && !chatHistoryData) {
      // If we're open but don't have data, try to refetch
      refetchChatHistory();
    }
  }, [chatHistoryData, isOpen, dashboardData?.id, currentPage, refetchChatHistory]);

  // Reset messages only when dashboard changes, not when reopening
  useEffect(() => {
    if (dashboardData?.id) {
      setMessages([]);
      setActiveInterrupt(null);
      setStreamingMessage('');
      setStreamingSteps([]);
      setPipelinePhases([]);
      pipelineStartRef.current = null;
      setInputMessage('');
      setShowSuggestions(false);
      setCurrentPage(1); // Reset to first page
      setAllMessages([]);
      setHasMoreMessages(false);
      // Clear edit chart mode after sending
      setIsEditChartMessage(false);
      setEditChartTitle('');
      setEditChartContext('');
      // Force refetch for new dashboard
      if (isOpen) {
        refetchChatHistory();
      }
    }
  }, [dashboardData?.id, refetchChatHistory]); // Removed isOpen dependency to prevent reset on reopen

  // Force refetch when chat opens, but don't reset messages
  useEffect(() => {
    if (isOpen && dashboardData?.id) {
      // Only refetch if we don't have messages or if the data is stale
      if (messages.length === 0 || !chatHistoryData) {
        // Add a small delay to ensure the component is fully mounted
        const timer = setTimeout(() => {
          refetchChatHistory();
        }, 100);
        return () => clearTimeout(timer);
      } else {
      }
    }
  }, [isOpen, dashboardData?.id, refetchChatHistory, messages.length, chatHistoryData]);

  // Force refetch when dashboard data changes
  useEffect(() => {
    if (isOpen && dashboardData?.id) {
      refetchChatHistory();
    }
  }, [dashboardData, isOpen, refetchChatHistory]);

  // State persistence - save messages to localStorage when they change
  useEffect(() => {
    if (dashboardData?.id && messages.length > 0) {
      const storageKey = `dashboard_chat_${dashboardData.id}`;
      try {
        localStorage.setItem(storageKey, JSON.stringify({
          messages,
          timestamp: Date.now()
        }));
      } catch (error) {
        console.error('DashboardAIChat: Failed to save messages to localStorage:', error);
      }
    }
  }, [messages, dashboardData?.id]);

  // Load messages from localStorage when component mounts or dashboard changes
  useEffect(() => {
    if (dashboardData?.id && messages.length === 0) {
      const storageKey = `dashboard_chat_${dashboardData.id}`;
      try {
        const stored = localStorage.getItem(storageKey);
        if (stored) {
          const { messages: storedMessages, timestamp } = JSON.parse(stored);
          // Only use stored messages if they're less than 1 hour old
          const isRecent = Date.now() - timestamp < 60 * 60 * 1000;
          if (isRecent && storedMessages && storedMessages.length > 0) {
            setMessages(storedMessages);
            setShowSuggestions(false);
          } else if (!isRecent) {
            localStorage.removeItem(storageKey);
          }
        }
      } catch (error) {
        console.error('DashboardAIChat: Failed to load messages from localStorage:', error);
        localStorage.removeItem(storageKey);
      }
    }
  }, [dashboardData?.id, messages.length]);

  // Manual refresh function that can be called from parent
  const manualRefresh = async () => {
    if (dashboardData?.id) {
      setIsRefreshing(true);
      try {
        await refetchChatHistory();
      } finally {
        setIsRefreshing(false);
      }
    }
  };

  // Expose refresh function to parent component
  useEffect(() => {
    if (window.dashboardAIChatRefresh) {
      window.dashboardAIChatRefresh = manualRefresh;
    }
    return () => {
      if (window.dashboardAIChatRefresh) {
        delete window.dashboardAIChatRefresh;
      }
    };
  }, [dashboardData?.id]);

  // Auto-scroll to bottom when new messages are added
  const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  };

  const scrollToTop = () => {
    messagesContainerRef.current?.scrollTo({ top: 0, behavior: 'smooth' });
  };

  // Check scroll position to show/hide scroll indicators
  const handleScroll = () => {
    if (messagesContainerRef.current) {
      const { scrollTop, scrollHeight, clientHeight } = messagesContainerRef.current;
      
      // Show scroll up arrow if not at top
      setShowScrollTop(scrollTop > 100);
      
      // Show scroll down arrow if not at bottom
      setShowScrollBottom(scrollTop + clientHeight < scrollHeight - 100);
    }
  };

  useEffect(() => {
    scrollToBottom();
    // Check scroll position after messages update
    setTimeout(handleScroll, 100);
  }, [messages]);

  // Focus input when chat opens
  useEffect(() => {
    if (isOpen && inputRef.current) {
      setTimeout(() => inputRef.current.focus(), 100);
    }
  }, [isOpen]);

  // Track if current message is from edit chart
  const [isEditChartMessage, setIsEditChartMessage] = useState(false);
  const [editChartTitle, setEditChartTitle] = useState('');
  const [editChartContext, setEditChartContext] = useState(''); // Store the full context for backend
  
  // Function to stop AI processing
  const handleStopAI = () => {
    // Cancel the API request
    if (dashboardData?.id) {
      cancelDashboardAIAssist({ dashboardId: dashboardData.id });
    }
    setIsLoading(false);
    setPipelinePhases([]);
    pipelineStartRef.current = null;
    setAIThinking(false);
  };
  
  // Voice input handlers
  const handleStartListening = () => {
    resetTranscript();
    lastTranscriptRef.current = '';
    try {
      SpeechRecognition.startListening({ 
        continuous: true,
        language: 'en-US'
      });
    } catch (error) {
      console.error('Error starting speech recognition:', error);
    }
  };
  
  const handleStopListening = () => {
    try {
      SpeechRecognition.stopListening();
    } catch (error) {
      console.error('Error stopping speech recognition:', error);
    }
    if (silenceTimerRef.current) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
  };
  
  // Update input message with transcript and auto-stop on silence
  useEffect(() => {
    if (transcript) {
      setInputMessage(transcript);
      
      // Auto-stop after 2 seconds of silence
      if (listening) {
        // Clear existing timer
        if (silenceTimerRef.current) {
          clearTimeout(silenceTimerRef.current);
        }
        
        // Check if transcript has changed
        if (transcript !== lastTranscriptRef.current) {
          lastTranscriptRef.current = transcript;
          
          // Set new timer for 2 seconds
          silenceTimerRef.current = setTimeout(() => {
            if (listening) {
              SpeechRecognition.stopListening();
            }
          }, 2000);
        }
      }
    }
  }, [transcript, listening]);

  // Set prefilled message when provided
  useEffect(() => {
    if (prefilledMessage && isOpen) {
      // Check if this is an edit chart message
      const isEditMode = prefilledMessage.includes('Update the chart with widget ID');
      setIsEditChartMessage(isEditMode);
      
      if (isEditMode) {
        // Extract chart title from the prefilled message
        const titleMatch = prefilledMessage.match(/titled "([^"]+)"/);
        const chartTitle = titleMatch ? titleMatch[1] : 'this chart';
        setEditChartTitle(chartTitle);
        // Store the full context for backend
        setEditChartContext(prefilledMessage);
        // Clear the input - user will type their own message
        setInputMessage('');
      } else {
        setInputMessage(prefilledMessage);
      }
      
      setShowSuggestions(false);
      // Focus input after setting message
      setTimeout(() => {
        if (inputRef.current) {
          inputRef.current.focus();
        }
      }, 150);
    }
  }, [prefilledMessage, isOpen]);



  // Handle reverting to a specific version
  const handleRevertToVersion = async (versionId) => {
    try {
      setIsLoading(true);
      setAIThinking(true, 'AI is reverting dashboard to previous version...', [
        'Preparing Revert',
        'Loading Previous Version',
        'Applying Changes',
        'Finalizing Revert'
      ]);
      
      const revertResult = await revertToVersion(versionId).unwrap();
      
      // Close dropdown
      setShowVersionDropdown(false);
      
      // Show success message
      const successMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '✅ Dashboard has been successfully reverted to the selected version. The dashboard layout has been updated.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, successMessage]);
      
      // Signal dashboard update for version revert with the actual reverted data
      if (onDashboardUpdate) {
        // Pass the reverted dashboard data immediately for local state update
        // Try to extract dashboard data from the response
        let dashboardData = null;
        if (revertResult.dashboard) {
          dashboardData = revertResult.dashboard;
        } else if (revertResult.data) {
          dashboardData = revertResult.data;
        } else if (revertResult.widgets) {
          dashboardData = revertResult; // Response is the dashboard data itself
        }
        
        onDashboardUpdate({ 
          response_type: 'version_revert', 
          version_id: versionId,
          dashboard_data: dashboardData
        });
      }
      
      // Refresh versions data immediately
      setTimeout(() => {
        refetchVersions();
      }, 1000);
    } catch (error) {
      console.error('Error reverting to version:', error);
      const errorMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '❌ Failed to revert to the selected version. Please try again.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, errorMessage]);
    } finally {
      setIsLoading(false);
      setTimeout(() => {
        setAIThinking(false);
      }, 2000); // Keep modal visible for 2 seconds to show progress
    }
  };

  // Handle deleting a specific version
  const handleDeleteVersion = async (versionId) => {
    if (!window.confirm('Are you sure you want to delete this version? This action cannot be undone.')) {
      return;
    }

    try {
      setIsLoading(true);
      setAIThinking(true, 'AI is deleting the selected version...', [
        'Preparing Delete',
        'Removing Version',
        'Updating History',
        'Finalizing Delete'
      ]);
      
      const result = await authenticatedFetchJson(getApiUrl(`dashboards/${dashboardData.id}/versions/${versionId}`), {
        method: 'DELETE',
      });
      
      // Close dropdown
      setShowVersionDropdown(false);
      
      // Show success message
      const successMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '✅ Version has been successfully deleted from the history.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, successMessage]);
      
      // Refresh versions data immediately
      setTimeout(() => {
        refetchVersions();
      }, 1000);
    } catch (error) {
      console.error('Error deleting version:', error);
      const errorMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '❌ Failed to delete the version. Please try again.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, errorMessage]);
    } finally {
      setIsLoading(false);
      setTimeout(() => {
        setAIThinking(false);
      }, 2000);
    }
  };

  // Handle undoing last modification
  const handleUndoModification = async () => {
    try {
      setIsLoading(true);
      setAIThinking(true, 'AI is undoing the last modification...', [
        'Preparing Undo',
        'Loading Previous State',
        'Applying Changes',
        'Finalizing Undo'
      ]);
      
      const undoResult = await undoModification(dashboardData.id).unwrap();
      
      // Show success message
      const successMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '✅ Last modification has been undone successfully. The dashboard has been restored to its previous state.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, successMessage]);
      
      // Signal dashboard update for undo with the actual reverted data
      if (onDashboardUpdate) {
        // Try to extract dashboard data from the undo response
        let dashboardData = null;
        if (undoResult.dashboard) {
          dashboardData = undoResult.dashboard;
        } else if (undoResult.data) {
          dashboardData = undoResult.data;
        } else if (undoResult.widgets) {
          dashboardData = undoResult; // Response is the dashboard data itself
        }
        
        onDashboardUpdate({ 
          response_type: 'undo_modification',
          dashboard_data: dashboardData
        });
      }
      
      // Refresh versions data immediately
      setTimeout(() => {
        refetchVersions();
      }, 1000);
    } catch (error) {
      console.error('Error undoing modification:', error);
      const errorMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '❌ Failed to undo the last modification. Please try again.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, errorMessage]);
    } finally {
      setIsLoading(false);
      setTimeout(() => {
        setAIThinking(false);
      }, 2000);
    }
  };

  // Handle cleaning up old versions
  const handleCleanupVersions = async () => {
    try {
      setIsLoading(true);
      setAIThinking(true, 'AI is cleaning up old versions...', [
        'Analyzing Versions',
        'Identifying Old Versions',
        'Removing Old Data',
        'Finalizing Cleanup'
      ]);
      
      const result = await cleanupVersions({ dashboardId: dashboardData.id, keepVersions: 10 }).unwrap();
      
      // Show success message
      const successMessage = {
        id: Date.now(),
        type: 'assistant',
        content: `✅ Version cleanup completed successfully. ${result.message}`,
        timestamp: new Date()
      };
      setMessages(prev => [...prev, successMessage]);
      
      // Refresh versions data
      setTimeout(() => {
        refetchVersions();
      }, 1000);
    } catch (error) {
      console.error('Error cleaning up versions:', error);
      const errorMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '❌ Failed to cleanup old versions. Please try again.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, errorMessage]);
    } finally {
      setIsLoading(false);
      setTimeout(() => {
        setAIThinking(false);
      }, 2000);
    }
  };

  // Handle sending a message
  const handleSendMessage = async () => {
    if (!inputMessage.trim() || !dashboardData?.id) return;
    
    // If in edit chart mode, prepend the context to the user's message for backend
    const messageToSend = isEditChartMessage && editChartContext 
      ? `${editChartContext}. User request: ${inputMessage}`
      : inputMessage;
    
    const userMessage = {
      id: Date.now(),
      type: 'user',
      content: inputMessage, // Display only user's message in UI
      timestamp: new Date(),
      isEditChart: isEditChartMessage
    };

    setMessages(prev => [...prev, userMessage]);
    setInputMessage('');
    setShowSuggestions(false);
    // Clear edit chart mode after sending
    setIsEditChartMessage(false);
    setEditChartTitle('');
    setEditChartContext('');
    setIsLoading(true);
    // Reset pipeline accordion state for this run
    setPipelinePhases([]);
    pipelineStartRef.current = null;
    
    // Declare isModification outside try block for finally access
    let isModification = false;
    
    try {
      // Step 1: Call intent endpoint to check if this is a modification
      try {
        const intentUrl = getApiUrl(`/dashboards/${dashboardData.id}/assist/intent`);
        const connectionToUse = selectedConnectionId || dashboardData.connection_id || null;
        
        const intentResponse = await authenticatedFetchJson(intentUrl, {
          method: 'POST',
          body: JSON.stringify({
            prompt: messageToSend,
            connection_id: connectionToUse
          })
        });
        
        isModification = intentResponse.is_modification || false;
        const userPerm = dashboardData.current_user_permission;
        // console.log('userPerm:', dashboardData.current_user_permission);
        // console.log('isModification:', isModification);
        // console.log('🔍 Intent classification:', { isModification, intent: intentValue || undefined, prompt: intentResponse.prompt });

        // Viewer users can only proceed if intent is "information".
        // If backend doesn't send an intent string, fall back to: non-modification == "information".

        if (userPerm === "read" && isModification) {
          // send message of no permission
          const noPermissionMessage = {
            id: Date.now(),
            type: 'assistant',
            content: 'You do not have permission to modify this dashboard. Please contact your administrator.',
            timestamp: new Date()
          };
          setMessages(prev => [...prev, noPermissionMessage]);
          return;
        }
      } catch (intentError) {
        console.error('Error calling intent endpoint:', intentError);
        // Default to non-modification (safe) and continue with streaming
        isModification = false;
      }
      
      // Step 2: Show AI thinking overlay only if modification is true
      if (isModification) {
        setAIThinking(true, 'AI is processing your request...', [
          'Understanding Request',
          'Analyzing Dashboard',
          'Generating Changes',
          'Applying Updates'
        ]);
      }
      
      // Reset streaming state
      setStreamingMessage('');
      setStreamingSteps([]);
      setPipelinePhases([]);
      pipelineStartRef.current = null;
      
      // Use streaming endpoint
      const streamingUrl = getApiUrl(getStreamingEndpoint(`/dashboards/${dashboardData.id}/assist`));
      
      let finalPayload = null;
      
      // Use selected connection if available, otherwise use dashboard's connection
      const connectionToUse = selectedConnectionId || dashboardData.connection_id || null;
      
      // Build request body with dashboard widget context so the AI
      // knows the current state of the dashboard it's modifying.
      const streamRequestBody = { 
        prompt: messageToSend,
        connection_id: connectionToUse,
        ...(activeInterrupt && {
          resume_answer: messageToSend,
          session_id: activeInterrupt.sessionId
        })
      };

      // Attach current widget configurations for context
      if (dashboardData?.widgets && Array.isArray(dashboardData.widgets)) {
        streamRequestBody.widget_context = dashboardData.widgets.map(w => ({
          widget_id: w.id,
          title: w.title || w.name,
          chart_type: w.chart_type || w.type,
          sql_query: w.sql_query || null
        }));

        // Canvas layout snapshot so the backend can place new widgets intelligently
        streamRequestBody.canvas_layout = {
          grid_cols: 12,
          widgets: dashboardData.widgets.map(w => ({
            id: w.id,
            title: w.title || w.name || '',
            type: w.chart_type || w.type || 'chart',
            x: w.position_x ?? w.position?.x ?? 0,
            y: w.position_y ?? w.position?.y ?? 0,
            w: w.width ?? w.size?.width ?? 6,
            h: w.height ?? w.size?.height ?? 4,
          }))
        };
      }

      // Handle streaming response
      await streamAIRequest(streamingUrl, streamRequestBody, {
        onStep: (message, step) => {
          // Update streaming message for real-time feedback
          setStreamingMessage(message);
          setStreamingSteps(prev => {
            const next = [...prev, { step, message }];
            return next.length > 50 ? next.slice(-50) : next;
          });
        },
        onPipelinePhase: (event) => {
          const { phase, status, detail, runtime_ms } = event || {};
          if (!phase || !status) return;

          if (!pipelineStartRef.current) pipelineStartRef.current = Date.now();

          if (status === 'running') {
            setPipelinePhases(prev => {
              const exists = prev.find(p => p.phase === phase);
              if (exists) {
                return prev.map(p =>
                  p.phase === phase ? { ...p, status: 'running', subtitle: detail || p.subtitle } : p
                );
              }
              return [
                ...prev,
                {
                  phase,
                  status: 'running',
                  subtitle: detail || '',
                  thoughtText: '',
                  badge: '',
                  isOpen: true,
                  runtimeMs: null
                }
              ];
            });
          } else if (status === 'done') {
            setPipelinePhases(prev =>
              prev.map(p =>
                p.phase === phase
                  ? {
                      ...p,
                      status: 'done',
                      subtitle: detail || p.subtitle,
                      badge: buildPhaseBadge(phase, detail, runtime_ms),
                      isOpen: false,
                      runtimeMs: runtime_ms
                    }
                  : p
              )
            );
          }
        },
        onThoughtToken: (event) => {
          if (!event?.content) return;
          if (!pipelineStartRef.current) pipelineStartRef.current = Date.now();

          const { phase, content } = event;
          if (!phase) return;

          setPipelinePhases(prev => {
            const exists = prev.find(p => p.phase === phase);
            if (exists) {
              return prev.map(p =>
                p.phase === phase ? { ...p, thoughtText: p.thoughtText + content } : p
              );
            }
            // Thought token arrived before its pipeline_phase running event.
            return [
              ...prev,
              {
                phase,
                status: 'running',
                subtitle: '',
                thoughtText: content,
                badge: '',
                isOpen: true,
                runtimeMs: null
              }
            ];
          });
        },
        onFinal: (payload) => {
          finalPayload = payload;
          setActiveInterrupt(null);
        },
        onClarification: (packet) => {
          const rawPayload = packet?.payload ?? packet ?? {};
          const normalizedPayload = {
            ...rawPayload,
            response_type: 'clarification',
            options: Array.isArray(rawPayload?.options)
              ? rawPayload.options
              : (Array.isArray(packet?.options) ? packet.options : []),
          };

          const rawContent = normalizedPayload?.content;
          if (typeof rawContent === 'string') {
            const match = rawContent.match(/content='([\s\S]*?)'\s*name=/);
            if (match?.[1]) normalizedPayload.content = match[1];
          }

          finalPayload = normalizedPayload;
          setActiveInterrupt({
            interruptType: packet?.interrupt_type || rawPayload?.type || 'clarification',
            question: packet?.question || normalizedPayload?.content || normalizedPayload?.question,
            options: normalizedPayload.options || [],
            sessionId: packet?.session_id || dashboardData.id,
            interruptPayload: mergeClarificationPayload(rawPayload),
          });
        },
        onError: (error) => {
          console.error('Streaming error:', error);
          if (finalPayload) return;
          throw error;
        }
      }, { timeoutMs: 120_000, totalTimeoutMs: 120_000 });
      
      // Clear streaming state
      setStreamingMessage('');
      setStreamingSteps([]);

      if (!finalPayload) {
        throw new Error('The dashboard assistant ended without a result. Please try again.');
      }

      const clarificationOptions = Array.isArray(finalPayload?.options) ? finalPayload.options : [];
      const clarificationContent = finalPayload?.content || 'I need one more detail to continue.';
      const formattedClarification = clarificationOptions.length > 0
        ? `${clarificationContent}\n\nPlease choose one option:\n${clarificationOptions.map((opt, idx) => `${idx + 1}. ${opt}`).join('\n')}`
        : clarificationContent;

      const aiMessage = {
        id: `temp_${Date.now() + 1}`,
        type: 'assistant',
        content: finalPayload?.response_type === 'clarification'
          ? formattedClarification
          : (finalPayload?.content || 'I could not generate a widget from that request. Please try again.'),
        responseType: finalPayload?.response_type,
        widgetId: finalPayload?.widget_id,
        widgetData: finalPayload?.widget_data,
        timestamp: new Date()
      };

      setMessages(prev => [...prev, aiMessage]);

      // Refresh dashboard if intent classifier flagged a modification, or the
      // final payload itself indicates a widget was created/changed (covers
      // cases where the pre-stream intent check missed it).
      const changedWidgets = ['widget_add', 'widget_update', 'widget_delete'].includes(finalPayload?.response_type)
        || Boolean(finalPayload?.widget_id);
      if ((isModification || changedWidgets) && onDashboardUpdate && finalPayload) {
        const payload = {
          ...finalPayload.widget_data,
          widget_id: finalPayload.widget_id,
          response_type: finalPayload.response_type
        };

        try {
          onDashboardUpdate(payload);
        } catch (error) {
          console.error('Error calling onDashboardUpdate:', error);
        }
      }

      // Refresh chat history to get the actual saved messages with proper IDs
      // This will trigger the useEffect and update the messages with real IDs from the database

    } catch (error) {
      console.error('Dashboard AI Assistant error:', error);
      setStreamingMessage('');
      setStreamingSteps([]);
      setPipelinePhases([]);
      pipelineStartRef.current = null;
      const errorMessage = {
        id: `temp_${Date.now() + 1}`,
        type: 'assistant',
        content: 'Sorry, I encountered an error while processing your request. Please try again.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, errorMessage]);
    } finally {
      setIsLoading(false);
      // Only hide overlay if it was shown (when isModification was true)
      if (isModification) {
        setAIThinking(false);
      }
    }
  };

  const handleInterruptSubmit = async (resumeValue) => {
    if (isLoading || !activeInterrupt) return;

    const currentInterrupt = activeInterrupt;
    const userReplyContent = buildInterruptUserMessage(currentInterrupt.interruptType, resumeValue);
    const resumeAnswer = extractResumeAnswer(currentInterrupt.interruptType, resumeValue);

    const userReplyMessage = {
      id: `user_${Date.now()}`,
      type: 'user',
      content: userReplyContent,
      timestamp: new Date(),
    };
    setMessages(prev => [...prev, userReplyMessage]);

    setActiveInterrupt(null);

    setIsLoading(true);
    setPipelinePhases([]);
    pipelineStartRef.current = null;

    try {
      setAIThinking(true, 'AI is processing plan response...', [
        'Resuming Graph',
        'Executing Logic',
        'Validating Output',
        'Updating Widget'
      ]);

      setStreamingMessage('');
      setStreamingSteps([]);

      const streamingUrl = getApiUrl(getStreamingEndpoint(`/dashboards/${dashboardData.id}/assist`));
      let finalPayload = null;
      const connectionToUse = selectedConnectionId || dashboardData.connection_id || null;

      const streamRequestBody = {
        prompt: userReplyContent,
        connection_id: connectionToUse,
        resume_answer: resumeAnswer,
        session_id: currentInterrupt.sessionId
      };

      if (dashboardData?.widgets && Array.isArray(dashboardData.widgets)) {
        streamRequestBody.widget_context = dashboardData.widgets.map(w => ({
          widget_id: w.id,
          title: w.title || w.name,
          chart_type: w.chart_type || w.type,
          sql_query: w.sql_query || null
        }));

        streamRequestBody.canvas_layout = {
          grid_cols: 12,
          widgets: dashboardData.widgets.map(w => ({
            id: w.id,
            title: w.title || w.name || '',
            type: w.chart_type || w.type || 'chart',
            x: w.position_x ?? w.position?.x ?? 0,
            y: w.position_y ?? w.position?.y ?? 0,
            w: w.width ?? w.size?.width ?? 6,
            h: w.height ?? w.size?.height ?? 4,
          }))
        };
      }

      await streamAIRequest(streamingUrl, streamRequestBody, {
        onStep: (message, step) => {
          setStreamingMessage(message);
          setStreamingSteps(prev => {
            const next = [...prev, { step, message }];
            return next.length > 50 ? next.slice(-50) : next;
          });
        },
        onPipelinePhase: (event) => {
          const { phase, status, detail, runtime_ms } = event || {};
          if (!phase || !status) return;

          if (!pipelineStartRef.current) pipelineStartRef.current = Date.now();

          if (status === 'running') {
            setPipelinePhases(prev => {
              const exists = prev.find(p => p.phase === phase);
              if (exists) {
                return prev.map(p =>
                  p.phase === phase ? { ...p, status: 'running', subtitle: detail || p.subtitle } : p
                );
              }
              return [
                ...prev,
                {
                  phase,
                  status: 'running',
                  subtitle: detail || '',
                  thoughtText: '',
                  badge: '',
                  isOpen: true,
                  runtimeMs: null
                }
              ];
            });
          } else if (status === 'done') {
            setPipelinePhases(prev =>
              prev.map(p =>
                p.phase === phase
                  ? {
                      ...p,
                      status: 'done',
                      subtitle: detail || p.subtitle,
                      badge: buildPhaseBadge(phase, detail, runtime_ms),
                      isOpen: false,
                      runtimeMs: runtime_ms
                    }
                  : p
              )
            );
          }
        },
        onThoughtToken: (event) => {
          if (!event?.content) return;
          if (!pipelineStartRef.current) pipelineStartRef.current = Date.now();

          const { phase, content } = event;
          if (!phase) return;

          setPipelinePhases(prev => {
            const exists = prev.find(p => p.phase === phase);
            if (exists) {
              return prev.map(p =>
                p.phase === phase ? { ...p, thoughtText: p.thoughtText + content } : p
              );
            }
            return [
              ...prev,
              {
                phase,
                status: 'running',
                subtitle: '',
                thoughtText: content,
                badge: '',
                isOpen: true,
                runtimeMs: null
              }
            ];
          });
        },
        onFinal: (payload) => {
          finalPayload = payload;
          setActiveInterrupt(null);
        },
        onClarification: (packet) => {
          const rawPayload = packet?.payload ?? packet ?? {};
          const normalizedPayload = {
            ...rawPayload,
            response_type: 'clarification',
            options: Array.isArray(rawPayload?.options)
              ? rawPayload.options
              : (Array.isArray(packet?.options) ? packet.options : []),
          };

          const rawContent = normalizedPayload?.content;
          if (typeof rawContent === 'string') {
            const match = rawContent.match(/content='([\s\S]*?)'\s*name=/);
            if (match?.[1]) normalizedPayload.content = match[1];
          }

          finalPayload = normalizedPayload;
          setActiveInterrupt({
            interruptType: packet?.interrupt_type || rawPayload?.type || 'clarification',
            question: packet?.question || normalizedPayload?.content || normalizedPayload?.question,
            options: normalizedPayload.options || [],
            sessionId: packet?.session_id || dashboardData.id,
            interruptPayload: mergeClarificationPayload(rawPayload),
          });
        },
        onError: (error) => {
          console.error('Streaming error resuming:', error);
          if (finalPayload) return;
          throw error;
        }
      }, { timeoutMs: 120_000, totalTimeoutMs: 120_000 });

      setStreamingMessage('');
      setStreamingSteps([]);

      if (!finalPayload) {
        throw new Error('The dashboard assistant ended without a result. Please try again.');
      }

      const clarificationOptions = Array.isArray(finalPayload?.options) ? finalPayload.options : [];
      const clarificationContent = finalPayload?.content || 'I need one more detail to continue.';
      const formattedClarification = clarificationOptions.length > 0
        ? `${clarificationContent}\n\nPlease choose one option:\n${clarificationOptions.map((opt, idx) => `${idx + 1}. ${opt}`).join('\n')}`
        : clarificationContent;

      const aiMessage = {
        id: `temp_${Date.now() + 1}`,
        type: 'assistant',
        content: finalPayload?.response_type === 'clarification'
          ? formattedClarification
          : (finalPayload?.content || 'I could not generate a widget from that request. Please try again.'),
        responseType: finalPayload?.response_type,
        widgetId: finalPayload?.widget_id,
        widgetData: finalPayload?.widget_data,
        timestamp: new Date()
      };

      setMessages(prev => [...prev, aiMessage]);

      if (onDashboardUpdate && finalPayload) {
        const payload = {
          ...finalPayload.widget_data,
          widget_id: finalPayload.widget_id,
          response_type: finalPayload.response_type
        };
        try {
          onDashboardUpdate(payload);
        } catch (error) {
          console.error('Error calling onDashboardUpdate:', error);
        }
      }

    } catch (error) {
      console.error('Dashboard AI Assistant error:', error);
      setStreamingMessage('');
      setStreamingSteps([]);
      setPipelinePhases([]);
      pipelineStartRef.current = null;
      const errorMessage = {
        id: `temp_${Date.now() + 1}`,
        type: 'assistant',
        content: 'Sorry, I encountered an error while processing your request. Please try again.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, errorMessage]);
    } finally {
      setIsLoading(false);
      setAIThinking(false);
    }
  };

  // Handle key press in input
  const handleKeyPress = (e) => {
    if (e.key === 'Enter' && !e.ctrlKey) {
      e.preventDefault();
      handleSendMessage();
    }
  };

  // Quick suggestions for common dashboard tasks
  const quickSuggestions = [
    'Add a new chart widget',
    'Change chart types',
    'Rearrange widgets',
    'Update widget titles',
    'Modify chart colors',
    'Add data filters'
  ];

  const handleQuickSuggestion = (suggestion) => {
    setInputMessage(suggestion);
    setShowSuggestions(false);
  };

  // Render message content with special handling for widget updates
  const renderMessageContent = (message) => {
    if (message.responseType === 'widget_update' || message.responseType === 'widget_add') {
      return (
        <div className="space-y-2">
          <div className="text-sm">
            <MarkdownRenderer content={message.content} lightText={message.type === 'user'} />
          </div>
          {message.widgetData && (
            <div className="bg-blue-50 border border-blue-200 rounded-lg p-3">
              <div className="flex items-center space-x-2 text-blue-800">
                <BarChart3 className="h-4 w-4" />
                <span className="font-medium">Widget Updated</span>
              </div>
              <div className="text-sm text-blue-700 mt-1">
                {message.widgetData.title} has been modified
              </div>
            </div>
          )}
        </div>
      );
    }
    return (
      <div className="text-sm">
        <MarkdownRenderer content={message.content} lightText={message.type === 'user'} />
      </div>
    );
  };

  if (!isOpen) return null;

  return (
    <div className="h-full flex flex-col bg-[#222326] text-white">
      {/* Header */}
      <div className="flex items-center justify-between p-4 border-b border-[#3a3a42]">
        <div className="flex items-center space-x-3">
          <div>
            <h3 className="text-lg font-semibold text-[#F3F4F6]">Dashboard AI Assistant</h3>
          
          </div>
        </div>
        <div className="flex items-center gap-2">
          {/* Refresh Button */}
          
          {/* Version Management Buttons */}
          <div className="relative" ref={versionDropdownRef}>
            <button
              onClick={() => setShowVersionDropdown(!showVersionDropdown)}
              className="flex items-center gap-2 px-3 py-1.5 text-white transition-colors text-[13px]"
              title="View dashboard versions"
            >
              <History className="w-3 h-3" />
              {/* Versions */}
              {/* <ChevronDown className={`w-3 h-3 transition-transform ${showVersionDropdown ? 'rotate-180' : ''}`} /> */}
            </button>
            
            {showVersionDropdown && (
              <div className="absolute right-0 top-full mt-1 w-80 bg-[#25262A] border border-[#3a3a42] rounded-md shadow-lg z-10 max-h-80 overflow-y-auto">
                {/* Version Stats Header */}
                <div className="p-3 bg-[#1f2024] border-b border-[#3a3a42]">
                  <div className="flex items-center justify-between">
                    <h4 className="text-sm font-medium text-[#F3F4F6]">Version History</h4>
                    <button
                      onClick={() => setShowVersionStats(!showVersionStats)}
                      className="text-xs text-[#A78BFA] hover:text-[#C4B5FD]"
                    >
                      {showVersionStats ? 'Hide' : 'Show'} Stats
                    </button>
                  </div>
                  {showVersionStats && versionStats && (
                    <div className="mt-2 text-xs text-[#9ca3af] space-y-1">
                      <div>Total: {versionStats.total_versions}</div>
                      <div>Frequency: {versionStats.version_frequency}</div>
                      <div>Storage: {versionStats.storage_estimate}</div>
                    </div>
                  )}
                </div>

                {/* Version List */}
                {loadingVersions ? (
                  <div className="p-3 text-center">
                    <Loader2 className="w-4 h-4 animate-spin mx-auto text-[#9ca3af]" />
                    <p className="text-xs text-[#9ca3af] mt-1">Loading versions...</p>
                  </div>
                ) : dashboardVersions && dashboardVersions.length > 0 ? (
                  <div className="py-1">
                    {dashboardVersions.map((version) => (
                      <div
                        key={version.id}
                        className="flex items-center justify-between p-3 hover:bg-[#2d2f34] transition-colors border-b border-[#3a3a42] last:border-b-0"
                      >
                        <button
                          onClick={() => handleRevertToVersion(version.id)}
                          className="flex-1 text-left min-w-0"
                          disabled={isLoading}
                        >
                          <div className="flex items-center justify-between">
                            <div className="flex-1 min-w-0">
                              <p className="text-sm font-medium text-[#F3F4F6] truncate">
                                {version.triggering_prompt ? 
                                  version.triggering_prompt.substring(0, 50) + (version.triggering_prompt.length > 50 ? '...' : '') :
                                  'Version ' + version.id
                                }
                              </p>
                              <p className="text-xs text-[#9ca3af] mt-1">
                                {formatDateTimeForUser(version.created_at)}
                              </p>
                            </div>
                            {isLoading && (
                              <Loader2 className="w-4 h-4 animate-spin text-blue-600 ml-2" />
                            )}
                          </div>
                        </button>
                        <button
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDeleteVersion(version.id);
                          }}
                          className="ml-2 p-1 text-red-400 hover:text-red-600 transition-colors"
                          title="Delete version"
                          disabled={isLoading}
                        >
                          <Trash2 className="w-4 h-4" />
                        </button>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="p-3 text-center">
                    <p className="text-xs text-[#9ca3af]">No versions available yet</p>
                    <p className="text-xs text-[#71717a] mt-1">Versions will appear after you make changes to the dashboard</p>
                  </div>
                )}

                {/* Action Buttons */}
                <div className="p-3 border-t border-[#3a3a42] space-y-2">
                  {canUndoData?.can_undo && (
                    <button
                      onClick={handleUndoModification}
                      disabled={isLoading}
                      className="w-full flex items-center justify-center gap-2 px-3 py-2 bg-yellow-900/30 text-yellow-300 rounded-md hover:bg-yellow-900/45 transition-colors text-xs font-medium disabled:opacity-50"
                    >
                      <RotateCcw className="w-3 h-3" />
                      Undo Last Change
                    </button>
                  )}
                  
                  {versionStats?.can_cleanup && (
                    <button
                      onClick={handleCleanupVersions}
                      disabled={isLoading}
                      className="w-full flex items-center justify-center gap-2 px-3 py-2 bg-red-900/30 text-red-300 rounded-md hover:bg-red-900/45 transition-colors text-xs font-medium disabled:opacity-50"
                    >
                      <Trash2 className="w-3 h-3" />
                      Cleanup Old Versions
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>

          
        </div>
      </div>

      {/* Messages Area */}
      <div className="flex-1 overflow-y-auto p-4 space-y-4">
        {/* Load More Button */}
        {hasMoreMessages && !isLoadingMore && (
          <div className="text-center pb-4">
            <button
              onClick={() => {
                setIsLoadingMore(true);
                setCurrentPage(prev => prev + 1);
                setTimeout(() => setIsLoadingMore(false), 1000);
              }}
              className="px-4 py-2 bg-[#8E51FF]/20 text-[#C4A7FF] border border-[#8E51FF]/35 rounded-md hover:bg-[#8E51FF]/30 transition-colors text-sm font-medium"
            >
              Load Older Messages
            </button>
          </div>
        )}
        
        {/* Loading More Messages */}
        {isLoadingMore && (
          <div className="text-center py-4">
            <Loader2 className="h-6 w-6 text-blue-500 mx-auto animate-spin" />
            <p className="text-xs text-[#9ca3af] mt-2">Loading older messages...</p>
          </div>
        )}
        
        {/* Error Display */}
        {chatHistoryError && (
          <div className="text-center py-4 px-4 bg-red-900/20 border border-red-700/40 rounded-lg">
            <p className="text-sm text-red-700 mb-2">Error loading chat history</p>
            <p className="text-xs text-red-600 mb-3">{chatHistoryError?.data?.message || chatHistoryError?.error || 'Unknown error'}</p>
            <button
              onClick={() => refetchChatHistory()}
              className="px-3 py-1 bg-red-900/30 text-red-300 rounded text-xs hover:bg-red-900/45"
            >
              Retry
            </button>
          </div>
        )}
        
        {/* Loading State */}
        {isLoadingHistory && currentPage === 1 && (
          <div className="text-center py-8">
            <Loader2 className="h-8 w-8 text-blue-500 mx-auto mb-4 animate-spin" />
            <p className="text-sm text-[#9ca3af]">Loading chat history...</p>
          </div>
        )}
        
        {/* Load More Button */}
        {!isLoadingHistory && hasMoreMessages && messages.length > 0 && (
          <div className="text-center py-4 border-b border-[#3a3a42]">
            <button
              onClick={() => {
                setIsLoadingMore(true);
                setCurrentPage(prev => prev + 1);
                setTimeout(() => setIsLoadingMore(false), 500);
              }}
              disabled={isLoadingMore}
              className="px-4 py-2 text-sm font-medium text-[#A78BFA] hover:text-[#C4B5FD] hover:bg-[#8E51FF]/10 rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2 mx-auto"
            >
              {isLoadingMore ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Loading...
                </>
              ) : (
                <>
                  <History className="h-4 w-4" />
                  Load More Messages
                </>
              )}
            </button>
          </div>
        )}
        
        {!isLoadingHistory && !chatHistoryError && messages.length === 0 && showSuggestions && (
          <div className="text-center py-8">
            <img src={allySvg} className="h-12 w-12 mx-auto mb-4" alt="AI Assistant" />
            <h4 className="text-lg font-medium text-[#F3F4F6] mb-2">
              How can I help you with your dashboard?
            </h4>
            <p className="text-sm text-[#9ca3af] mb-6">
              I can help you modify widgets, add new charts, rearrange layouts, and more.
            </p>
            <div className="grid grid-cols-2 gap-2">
              {quickSuggestions.map((suggestion, index) => (
                <button
                  key={index}
                  onClick={() => handleQuickSuggestion(suggestion)}
                  className="text-left p-3 text-sm bg-[#25262A] hover:bg-[#2d2f34] rounded-lg border border-[#3a3a42] transition-colors"
                >
                  {suggestion}
                </button>
              ))}
            </div>
          </div>
        )}
        
        {displayMessages.map((message) => (
          <React.Fragment key={message.id}>
            <div className={`flex ${message.type === 'user' ? 'justify-end' : 'justify-start'}`}>
            <div
              className={`max-w-[80%] rounded-lg p-3 ${
                message.type === 'user'
                  ? message.isEditChart
                    ? 'bg-[#8E51FF]/20 text-white border border-[#8E51FF]/50 shadow-lg'
                    : 'bg-[#383838] text-white border border-[#3a3a42]'
                  : 'bg-[#222326] text-white '
              }`}
            >
              <div className="flex items-center space-x-2 mb-2">
                {message.type === 'user' ? (
                  message.isEditChart ? (
                    <div className="flex items-center gap-1">
                      <BarChart3 className="h-4 w-4" />
                      <span className="text-xs font-semibold">Edit Chart</span>
                    </div>
                  ) : (
                    <div className="w-[30px] h-[30px] flex-none rounded-full flex items-center justify-center p-[4px]">
                      <img
                        src={userAvatarSrc}
                        className="w-5 h-5 rounded-full flex-shrink-0 object-contain"
                        alt="User"
                        onError={(e) => {
                          e.target.src = '/proactive.png';
                        }}
                      />
                    </div>
                    // <img src={avatarPng} className="h-4 w-4 rounded-full" alt="User" />
                  )
                ) : (
                  <div className="w-[30px] h-[30px] flex-none rounded-full bg-[#35363b] flex items-center justify-center p-[6px]">
                    <img src={allySvg} className="w-5 h-5  flex-shrink-0 object-contain" alt="AI Assistant" />
                  </div>
                  // <img src={allySvg} className="h-4 w-4" alt="AI Assistant" />
                )}
                <span className="text-xs opacity-75">{formatRelativeTime(message.timestamp)}</span>
              </div>
              {message.type !== 'user' && !isLoading && pipelinePhases.length > 0 && message.id === lastAssistantMessageId && (
                <div className="mt-2">
                  <div className="text-xs font-medium text-[#9ca3af] mb-2">Completed</div>
                  <div className="flex flex-col gap-1">
                    {pipelinePhases.length > 0 && (
                      <ActivityTimeline
                        groups={legacyPipelineToGroups(pipelinePhases)}
                        isLive={false}
                        connectionType={connection?.type || null}
                        collapsed={false}
                      />
                    )}
                  </div>
                </div>
              )}
              {renderMessageContent(message)}
            </div>
          </div>
          </React.Fragment>
        ))}
        
        {isLoading && (
          <div className="flex justify-start">
            <div className="flex items-start space-x-2">
              <div className="w-[30px] h-[30px] flex-none rounded-full bg-[#35363b] flex items-center justify-center p-[6px]">
                <img src={allySvg} className="w-5 h-5  flex-shrink-0 object-contain" alt="AI Assistant" />
              </div>

              <div className="rounded-lg border border-[#3a3a42] bg-[#25262A] overflow-hidden max-w-[80%] flex-1">
                <div className="flex items-center gap-2 px-3 py-2">
                  <div className="flex space-x-0.5 flex-shrink-0">
                    <div className="w-1.5 h-1.5 bg-blue-400 rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
                    <div className="w-1.5 h-1.5 bg-blue-400 rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
                    <div className="w-1.5 h-1.5 bg-blue-400 rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
                  </div>
                  <span className="text-xs font-medium text-[#9ca3af]">Thinking...</span>
                </div>

                {pipelinePhases.length > 0 && (
                  <ActivityTimeline
                    groups={legacyPipelineToGroups(pipelinePhases)}
                    isLive={true}
                    connectionType={connection?.type || null}
                    collapsed={false}
                  />
                )}
              </div>
            </div>
          </div>
        )}
        
        {activeInterrupt && (
          <div className="mb-3 px-1">
            <InlineChatInterrupt
              interruptType={activeInterrupt.interruptType}
              interruptPayload={activeInterrupt.interruptPayload}
              isActive={true}
              isLoading={isLoading}
              onSubmit={handleInterruptSubmit}
            />
          </div>
        )}
        
        <div ref={messagesEndRef} />
      </div>

      {/* Scroll to Bottom Indicator - Above Input */}
      {showScrollBottom && (
        <div className="w-full flex justify-center py-2 border-t border-[#3a3a42]">
          <button
            onClick={scrollToBottom}
            className="bg-[#25262A] shadow-lg rounded-full p-2 hover:bg-[#2d2f34] transition-all border border-[#3a3a42] animate-bounce"
            title="Scroll to bottom"
          >
            <svg className="w-5 h-5 text-[#9ca3af]" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
            </svg>
          </button>
        </div>
      )}

      {/* Input Area */}
      <div className=" p-4">
        {/* Connection Selector - Show only when dashboard is empty and no connection is set */}
        {!selectedConnectionId && !dashboardData?.connection_id && (!dashboardData?.widgets || dashboardData.widgets.length === 0) && (
          <div className="mb-3 p-3 bg-yellow-900/20 border border-yellow-700/40 rounded-lg">
            <div className="flex items-center justify-between mb-2">
              <div className="flex items-center gap-2 text-yellow-300">
                <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z" />
                </svg>
                <span className="text-sm font-semibold">Select a data source to continue</span>
              </div>
            </div>
            <div className="space-y-2">
              {connections.length === 0 ? (
                <p className="text-sm text-yellow-300">No connections available. Please add a connection in Settings in the Connections section.</p>
              ) : (
                <>
                  <p className="text-xs text-yellow-300 mb-2">Choose a database connection for this dashboard:</p>
                  <div className="space-y-1 max-h-40 overflow-y-auto">
                    {connections.map((connection) => (
                      <button
                        key={connection.id}
                        onClick={async () => {
                          setSelectedConnectionId(connection.id);
                          // Update the dashboard with the selected connection
                          try {
                            await updateDashboard({
                              id: dashboardData.id,
                              dashboard: { connection_id: connection.id }
                            }).unwrap();
                          } catch (error) {
                            console.error('Failed to update dashboard connection:', error);
                          }
                        }}
                        className="w-full text-left p-2 bg-[#25262A] hover:bg-[#2d2f34] rounded border border-[#a16207]/40 transition-colors"
                      >
                        <div className="flex items-center gap-2">
                          {isShopifyConnection(connection) ? (
                            <Store className="w-4 h-4 text-green-600" />
                          ) : (
                            <svg className="w-4 h-4 text-blue-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 7v10c0 2.21 3.582 4 8 4s8-1.79 8-4V7M4 7c0 2.21 3.582 4 8 4s8-1.79 8-4M4 7c0-2.21 3.582-4 8-4s8 1.79 8 4" />
                            </svg>
                          )}
                          <div className="flex-1">
                            <div className="flex items-center gap-2">
                              <span className="text-sm font-medium text-[#F3F4F6]">{connection.connectionName}</span>
                              {isShopifyConnection(connection) && (
                                <span className="inline-flex items-center px-1.5 py-0.5 rounded text-xs font-medium bg-green-100 text-green-800">
                                  Shopify
                                </span>
                              )}
                            </div>
                            <div className="text-xs text-[#9ca3af]">
                              {isShopifyConnection(connection) ? 'Shopify Store' : `${connection.type} • ${connection.database}`}
                              {connection.schema_name && (
                                <span className="ml-1 font-mono">• {connection.schema_name}</span>
                              )}
                            </div>
                          </div>
                        </div>
                      </button>
                    ))}
                  </div>
                </>
              )}
            </div>
          </div>
        )}
        
        {isEditChartMessage && editChartTitle && (
          <div className="mb-3 px-3 py-2 bg-purple-900/20 border-l-4 border-[#8E51FF] rounded">
            <div className="flex items-center gap-2 text-[#C4A7FF]">
              <BarChart3 className="h-4 w-4" />
              <span className="text-sm font-semibold">{editChartTitle}</span>
            </div>
          </div>
        )}
        <div
          className="rounded-2xl p-3"
          style={isEditChartMessage
            ? { background: '#2b233a', border: '1px solid rgba(142,81,255,0.6)' }
            : {
                background: 'linear-gradient(#2A2B30, #222326) padding-box, linear-gradient(180deg, #383838 0%, rgba(56,56,56,0) 100%) border-box',
                border: '1px solid transparent',
              }
          }
        >
          <textarea
            ref={inputRef}
            value={inputMessage}
            onChange={(e) => setInputMessage(e.target.value)}
            onKeyDown={handleKeyPress}
            placeholder="Describe changes to your dashboard.."
            className="scrollbar-hide w-full bg-transparent text-[#F3F4F6] placeholder-gray-500 resize-none outline-none text-sm leading-6 overflow-y-auto"
            style={{ minHeight: '36px', maxHeight: '200px', height: 'auto' }}
            rows={1}
            onInput={(e) => {
              e.target.style.height = 'auto';
              e.target.style.height = Math.min(e.target.scrollHeight, 200) + 'px';
            }}
            disabled={isLoading}
          />
          <div className="flex justify-end items-center gap-2 mt-3">
            {/* Voice input button */}
            {browserSupportsSpeechRecognition && (
              <button
                type="button"
                onClick={listening ? handleStopListening : handleStartListening}
                disabled={isLoading}
                className="w-10 h-10 flex items-center justify-center rounded-full flex-shrink-0 transform-gpu transition-transform duration-150 ease-out active:scale-90 disabled:opacity-50 disabled:cursor-not-allowed"
                title={listening ? 'Stop listening' : 'Start voice input'}
                style={{ background: '#7B61FF' }}
              >
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="22" height="22" fill="none" aria-hidden="true">
                  <rect x="6" y="8" width="2.5" height="10" rx="1.25" fill="white"
                    style={listening ? { transformOrigin: '7.25px 13px', animation: 'barLeft 0.7s ease-in-out infinite' } : {}} />
                  <rect x="10.75" y="4" width="2.5" height="16" rx="1.25" fill="white"
                    style={listening ? { transformOrigin: '12px 12px', animation: 'barMid 0.7s ease-in-out infinite 0.15s' } : {}} />
                  <rect x="15.5" y="8" width="2.5" height="10" rx="1.25" fill="white"
                    style={listening ? { transformOrigin: '16.75px 13px', animation: 'barRight 0.7s ease-in-out infinite 0.3s' } : {}} />
                </svg>
                <style>{`
                  @keyframes barLeft { 0%,100%{transform:scaleY(1)} 50%{transform:scaleY(1.5)} }
                  @keyframes barMid  { 0%,100%{transform:scaleY(1)} 50%{transform:scaleY(0.6)} }
                  @keyframes barRight{ 0%,100%{transform:scaleY(1)} 50%{transform:scaleY(1.5)} }
                `}</style>
              </button>
            )}
            {/* Send / Stop button */}
            <button
              onClick={isLoading ? handleStopAI : handleSendMessage}
              disabled={!isLoading && !inputMessage.trim()}
              className={`w-10 h-10 flex items-center justify-center rounded-full flex-shrink-0 transition-colors disabled:opacity-30 disabled:cursor-not-allowed ${
                isLoading ? 'bg-[#2d2f34] hover:bg-[#383838]' : 'bg-[#8E51FF] hover:bg-[#7c3aed]'
              }`}
              title={isLoading ? 'Stop' : 'Send (Enter)'}
            >
              {isLoading ? <Square className="h-4 w-4 text-white" /> : <Send className="h-4 w-4 text-white" />}
            </button>
          </div>
        </div>
      </div>


    </div>
  );
};

export default DashboardAIChat;
