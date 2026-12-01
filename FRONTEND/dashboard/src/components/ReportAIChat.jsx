import React, { useState, useRef, useEffect, useMemo } from 'react';
import { MessageCircle, Send, X, Loader2, History, ChevronDown, Trash2, Square } from 'lucide-react';
import allySvg from '../assets/images/new_ally.png';
import SpeechRecognition, { useSpeechRecognition } from 'react-speech-recognition';
import MarkdownRenderer from './MarkdownRenderer';
import '../styles/darkThemePurple.css';
import { useReportAIAssistMutation, useGetReportChatMessagesQuery, useGetReportVersionsQuery, useRevertReportToVersionMutation } from '../store/api/connectionsApi';
import { useAIThinking } from '../contexts/AIThinkingContext';
import { useAuth } from '../contexts/AuthContext';
import { getApiUrl } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { formatRelativeTime, formatDateTimeForUser } from '../utils/timeFormatter';
import { streamAIRequest, getStreamingEndpoint } from '../utils/sseStreamHandler';
import { ActivityTimeline } from './ActivityTimeline';
import { buildPhaseBadge } from './PipelineAccordion';
import { legacyPipelineToGroups } from '../utils/activityTimeline';
import { resolveUserAvatar } from '../utils/userAvatar';

import { EMPTY_ARRAY } from '../utils/emptyArray';

// Builds the short, human-readable user bubble text shown after answering an interrupt.
const buildInterruptUserMessage = (resumeValue) =>
  typeof resumeValue === 'string' ? resumeValue : JSON.stringify(resumeValue);

// Renders an active clarification interrupt inline in the chat (option buttons or free text).
const InlineChatInterrupt = ({ interruptPayload, isLoading, onSubmit }) => {
  const [freeText, setFreeText] = useState('');
  const question = interruptPayload?.question || interruptPayload?.markdown || interruptPayload?.content || '';
  const options = Array.isArray(interruptPayload?.options) ? interruptPayload.options : [];

  return (
    <div className="rounded-xl border border-[#8E51FF]/30 bg-[#1B1C21] px-4 py-3 space-y-3">
      {question && (
        <div className="text-sm text-slate-300 leading-snug">
          <MarkdownRenderer content={question} />
        </div>
      )}
      {options.length > 0 ? (
        <div className="flex flex-wrap gap-1.5">
          {options.map((opt, i) => (
            <button
              key={i}
              onClick={() => onSubmit(opt)}
              disabled={isLoading}
              className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-[#8E51FF]/60 hover:bg-[#8E51FF]/10 text-slate-200 text-sm transition-colors disabled:opacity-40"
            >
              {opt}
            </button>
          ))}
        </div>
      ) : (
        <div className="flex items-center gap-2">
          <input
            type="text"
            value={freeText}
            onChange={(e) => setFreeText(e.target.value)}
            placeholder="Type your answer…"
            autoFocus
            disabled={isLoading}
            onKeyDown={(e) => { if (e.key === 'Enter' && freeText.trim()) onSubmit(freeText.trim()); }}
            className="flex-1 px-3 py-1.5 rounded-full bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-[#8E51FF]/50 disabled:opacity-50"
          />
          <button
            onClick={() => onSubmit(freeText.trim())}
            disabled={!freeText.trim() || isLoading}
            className="px-3.5 py-1.5 rounded-full bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-40 text-sm text-white font-medium transition-colors flex-shrink-0"
          >
            Send
          </button>
        </div>
      )}
    </div>
  );
};

const ReportAIChat = ({ isOpen, onClose, reportData, onReportUpdate }) => {
  const { user } = useAuth();
  const roles = Array.isArray(user?.roles) ? user.roles : [];
  const isSuperadmin = roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
  const userAvatarSrc = isSuperadmin
    ? '/proactive.png'
    : resolveUserAvatar(user, '/proactive.png');
  const [messages, setMessages] = useState([]);
  const [inputMessage, setInputMessage] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [showVersionDropdown, setShowVersionDropdown] = useState(false);
  const [activeInterrupt, setActiveInterrupt] = useState(null);
  const messagesEndRef = useRef(null);
  const inputRef = useRef(null);
  const modalRef = useRef(null);
  const versionDropdownRef = useRef(null);
  const { setAIThinking } = useAIThinking();
  const [streamingMessage, setStreamingMessage] = useState('');
  const [streamingSteps, setStreamingSteps] = useState([]);
  const [pipelinePhases, setPipelinePhases] = useState([]);
  const pipelineStartRef = useRef(null);
  const [showScrollTop, setShowScrollTop] = useState(false);
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const messagesContainerRef = useRef(null);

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

  // Anchor the pipeline accordions above the latest assistant message,
  // so it doesn't disappear after the component refetches/saves chat history.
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
  
  // Voice input handlers
  const handleStartListening = () => {
    resetTranscript();
    lastTranscriptRef.current = '';
    try {
      SpeechRecognition.startListening({ 
        continuous: true,
        language: 'en-US' // Improves accuracy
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
  
  // Debug logging for progress stages
  
  const [reportAIAssist] = useReportAIAssistMutation();
  const [revertToVersion] = useRevertReportToVersionMutation();
  
  // Pagination state for chat messages
  const [currentPage, setCurrentPage] = useState(1);
  const [hasMoreMessages, setHasMoreMessages] = useState(false);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  
  // Load chat history for this report with pagination
  const { data: chatHistoryData, isLoading: loadingChatHistory, refetch: refetchChatHistory } = useGetReportChatMessagesQuery(
    { reportId: reportData?.id, page: currentPage, limit: 30 }, 
    { skip: !reportData?.id || !isOpen }
  );

  // Load report versions
  const { data: reportVersions = EMPTY_ARRAY, isLoading: loadingVersions, refetch: refetchVersions } = useGetReportVersionsQuery(
    reportData?.id,
    { skip: !reportData?.id || !isOpen }
  );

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

  // Handle deleting a specific version
  const handleDeleteVersion = async (versionId) => {
    if (!window.confirm('Are you sure you want to delete this version? This action cannot be undone.')) {
      return;
    }

    try {
      setIsLoading(true);
      
      const result = await authenticatedFetchJson(getApiUrl(`reports/${reportData.id}/versions/${versionId}`), {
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
    }
  };

  // Handle reverting to a specific version
  const handleRevertToVersion = async (versionId) => {
    try {
      setIsLoading(true);
      await revertToVersion(versionId).unwrap();
      
      // Close dropdown
      setShowVersionDropdown(false);
      
      // Show success message
      const successMessage = {
        id: Date.now(),
        type: 'assistant',
        content: '✅ Report has been successfully reverted to the selected version. The report data has been updated.',
        timestamp: new Date()
      };
      setMessages(prev => [...prev, successMessage]);
      
      // Refresh the report data
      if (onReportUpdate) {
        setTimeout(() => {
          onReportUpdate();
        }, 500);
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
    }
  };

  // Initialize messages with chat history when report data changes
  useEffect(() => {
    if (reportData && isOpen && chatHistoryData) {
      const { messages: newMessages, pagination } = chatHistoryData;
      
      if (newMessages && Array.isArray(newMessages) && newMessages.length > 0) {
        // Convert backend chat messages to frontend format
        const formattedMessages = newMessages.map(msg => ({
          id: msg.id,
          type: msg.message_type === 'user' ? 'user' : 'assistant',
          content: msg.content,
          // Keep raw backend timestamp string so relative time uses UTC correctly
          timestamp: msg.created_at
        }));
        
        if (currentPage === 1) {
          // First page - replace all messages
          setMessages(formattedMessages);
        } else {
          // Subsequent pages - prepend older messages
          setMessages(prev => [...formattedMessages, ...prev]);
        }
        
        // Check if there are more pages
        if (pagination) {
          setHasMoreMessages(pagination.page < pagination.total_pages);
        }
      } else if (currentPage === 1) {
        // Show welcome message if no chat history
        const welcomeMessage = {
          id: Date.now(),
          type: 'assistant',
          content: `Hello! I'm your AI assistant for the report "${reportData.name}". I can help you analyze the data, answer questions about the charts and tables, and even modify the report with natural language requests. What would you like to know or change about this report?`,
          timestamp: new Date()
        };
        setMessages([welcomeMessage]);
      }
    }
  }, [reportData, isOpen, chatHistoryData, currentPage]);

  const handleSendMessage = async (e) => {
    if (e && e.preventDefault) e.preventDefault();

    if (!inputMessage.trim() || isLoading || !reportData?.id) return;

    const userMessage = {
      id: Date.now(),
      type: 'user',
      content: inputMessage,
      timestamp: new Date()
    };

    setMessages(prev => [...prev, userMessage]);
    const currentInput = inputMessage;
    setInputMessage('');
    setIsLoading(true);
    // Reset pipeline accordion state for this run
    setPipelinePhases([]);
    pipelineStartRef.current = null;
    
    // Declare isModification outside try block for finally access
    let isModification = false;
    
    try {
      // Step 1: Call intent endpoint to check if this is a modification
      try {
        const intentUrl = getApiUrl(`/reports/${reportData.id}/assist/intent`);
        
        const intentResponse = await authenticatedFetchJson(intentUrl, {
          method: 'POST',
          body: JSON.stringify({
            prompt: currentInput
          })
        });
        
        isModification = intentResponse.is_modification || false;
      } catch (intentError) {
        console.error('Error calling intent endpoint:', intentError);
        // Default to non-modification (safe) and continue with streaming
        isModification = false;
      }

      // Step 2: if this is a modification, show the global AI thinking overlay
      if (isModification) {
        // Use a single simple message and no step list (match dashboard style)
        setAIThinking(true, 'AI is processing your request...', []);
      }
      
      // Reset streaming state
      setStreamingMessage('');
      setStreamingSteps([]);
      setPipelinePhases([]);
      pipelineStartRef.current = null;
      
      // Use streaming endpoint
      const streamingUrl = getApiUrl(getStreamingEndpoint(`/reports/${reportData.id}/assist`));
      
      let finalPayload = null;
      
      // Handle streaming response
      // Build request body with report context
      const streamRequestBody = {
        prompt: currentInput,
        connection_id: reportData?.connection_id || null
      };

      // Attach existing report context so the AI knows what it's modifying
      if (reportData) {
        streamRequestBody.report_context = {
          report_id: reportData.id,
          name: reportData.name,
          sql_query: reportData.sql_query || null,
          columns: reportData.columns || null
        };
      }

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
            interruptPayload: normalizedPayload,
            sessionId: packet?.session_id || reportData.id,
          });
        },
        onError: (error) => {
          console.error('Streaming error:', error);
          throw error;
        }
      });

      // Clear streaming state
      setStreamingMessage('');
      setStreamingSteps([]);

      // Only refresh report data if this was a modification request
      if (isModification) {
        if (onReportUpdate) {
          // Call immediately to refresh the report
          onReportUpdate();
        }
        // Refresh versions data
        refetchVersions();
      }

      let aiResponse = '';
      if (finalPayload?.response_type === 'error') {
        aiResponse = `❌ Error: ${finalPayload.content}`;
      } else if (finalPayload?.response_type === 'modification') {
        aiResponse = `✅ I've updated your report with the new query. The report now shows: ${finalPayload.content || 'updated data'}.`;
      } else if (finalPayload?.response_type === 'answer') {
        aiResponse = finalPayload.content || 'I understand your question. Let me analyze the report data for you.';
      } else if (finalPayload?.response_type === 'chart_update') {
        aiResponse = `✅ I've updated your chart with new data: ${finalPayload.content || 'updated chart'}.`;
      } else if (finalPayload?.response_type === 'clarification') {
        aiResponse = finalPayload.content || finalPayload.markdown || finalPayload.question || 'I need one more detail to continue.';
      } else {
        aiResponse = finalPayload?.content || 'I processed your request successfully.';
      }

      const aiMessage = {
        id: Date.now() + 1,
        type: 'assistant',
        content: aiResponse,
        timestamp: new Date()
      };
      setMessages(prev => [...prev, aiMessage]);

      // After updating local state, refresh from backend so history stays in sync
      try {
        await refetchChatHistory();
      } catch (e) {
        console.error('Error refetching report chat history:', e);
      }
    } catch (error) {
      console.error('Error calling Report AI Assistant:', error);
      setStreamingMessage('');
      setStreamingSteps([]);
      setPipelinePhases([]);
      pipelineStartRef.current = null;
      const errorMessage = {
        id: Date.now() + 1,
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



  // Submit the user's answer to an active clarification interrupt and resume the stream.
  const handleInterruptSubmit = async (resumeValue) => {
    if (isLoading || !activeInterrupt || !reportData?.id) return;

    const currentInterrupt = activeInterrupt;
    setActiveInterrupt(null);

    const userMessage = {
      id: Date.now(),
      type: 'user',
      content: buildInterruptUserMessage(resumeValue),
      timestamp: new Date()
    };
    setMessages(prev => [...prev, userMessage]);
    setIsLoading(true);
    setPipelinePhases([]);
    pipelineStartRef.current = null;

    try {
      const streamingUrl = getApiUrl(getStreamingEndpoint(`/reports/${reportData.id}/assist`));
      let finalPayload = null;

      const streamRequestBody = {
        prompt: buildInterruptUserMessage(resumeValue),
        connection_id: reportData?.connection_id || null,
        resume_answer: resumeValue,
        session_id: currentInterrupt.sessionId
      };

      if (reportData) {
        streamRequestBody.report_context = {
          report_id: reportData.id,
          name: reportData.name,
          sql_query: reportData.sql_query || null,
          columns: reportData.columns || null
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
              return [...prev, { phase, status: 'running', subtitle: detail || '', thoughtText: '', badge: '', isOpen: true, runtimeMs: null }];
            });
          } else if (status === 'done') {
            setPipelinePhases(prev =>
              prev.map(p =>
                p.phase === phase
                  ? { ...p, status: 'done', subtitle: detail || p.subtitle, badge: buildPhaseBadge(phase, detail, runtime_ms), isOpen: false, runtimeMs: runtime_ms }
                  : p
              )
            );
          }
        },
        onFinal: (payload) => {
          finalPayload = payload;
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
          finalPayload = normalizedPayload;
          setActiveInterrupt({
            interruptType: packet?.interrupt_type || rawPayload?.type || 'clarification',
            interruptPayload: normalizedPayload,
            sessionId: packet?.session_id || reportData.id,
          });
        },
        onError: (err) => { throw err; }
      });

      setStreamingMessage('');
      setStreamingSteps([]);

      let aiResponse = '';
      if (finalPayload?.response_type === 'error') {
        aiResponse = `❌ Error: ${finalPayload.content}`;
      } else if (finalPayload?.response_type === 'chart_update') {
        aiResponse = `✅ I've updated your report chart: ${finalPayload.content || 'updated chart'}.`;
        if (onReportUpdate) onReportUpdate();
        refetchVersions();
      } else if (finalPayload?.response_type === 'clarification') {
        aiResponse = finalPayload.content || finalPayload.markdown || finalPayload.question || 'I need one more detail to continue.';
      } else {
        aiResponse = finalPayload?.content || 'I processed your request successfully.';
      }

      setMessages(prev => [...prev, {
        id: Date.now() + 1,
        type: 'assistant',
        content: aiResponse,
        timestamp: new Date()
      }]);

      try {
        await refetchChatHistory();
      } catch (e) {
        console.error('Error refetching report chat history:', e);
      }
    } catch (error) {
      console.error('Error submitting interrupt response:', error);
      setStreamingMessage('');
      setStreamingSteps([]);
      setMessages(prev => [...prev, {
        id: Date.now() + 1,
        type: 'assistant',
        content: '❌ Failed to process the clarification. Please try again.',
        timestamp: new Date()
      }]);
    } finally {
      setIsLoading(false);
    }
  };

  const handleKeyPress = (e) => {
    if (e.key === 'Enter' && !e.ctrlKey) {
      e.preventDefault();
      handleSendMessage(e);
    }
  };

  return (
<div className="dark-theme-purple w-full h-full flex flex-col  [&_button]:transform-gpu [&_button]:transition-all [&_button]:duration-200 [&_button]:ease-out [&_button]:hover:scale-[1.03] [&_button]:active:scale-95 [&_a]:transform-gpu [&_a]:transition-all [&_a]:duration-200 [&_a]:ease-out [&_a]:hover:scale-[1.02] [&_a]:active:scale-95">
      {/* Chat Panel */}
      <div ref={modalRef} className="w-full h-full flex flex-col !bg-[#222326]">
        {/* Header */}
        <div className="flex items-center justify-between p-4  bg-[#222326]">
          <div className="flex items-center gap-3">
            <div className="w-8 h-8 bg-gray-200 rounded-full flex items-center justify-center">
              <img src={allySvg} className="w-4 h-4" alt="AI Assistant" />
            </div>
            <div>
              <h3 className="font-semibold text-[#E9E9E9] text-[13px]">
                {reportData?.name || 'Report Analysis'}
              </h3>
              {/* <p className="text-xs text-gray-500">
                {reportData?.name || 'Report Analysis'}
                <span className="ml-2 text-blue-600">
                  • {reportVersions?.length || 0} version{(reportVersions?.length || 0) !== 1 ? 's' : ''} available
                </span>
                {loadingVersions && <span className="ml-2 text-gray-500">(loading...)</span>}
              </p> */}
            </div>
          </div>
          <div className="flex items-center gap-2">
            {/* Temporarily show versions dropdown for debugging */}
            <div className="relative" ref={versionDropdownRef}>
              <button
                onClick={() => setShowVersionDropdown(!showVersionDropdown)}
                className="flex items-center gap-2 px-3 py-1.5 rounded-md hover:bg-[#8E51FF]/25 transition-colors text-xs font-medium"
                title="View report versions"
              >
                <History className="w-3 h-3" />
                
                <ChevronDown className={`w-3 h-3 transition-transform ${showVersionDropdown ? 'rotate-180' : ''}`} />
              </button>
              
              {showVersionDropdown && (
                <div className="absolute right-0 top-full mt-1 w-64 bg-white border border-gray-200 rounded-md shadow-lg z-10 max-h-60 overflow-y-auto">
                 
                  {loadingVersions ? (
                    <div className="p-3 text-center">
                      <Loader2 className="w-4 h-4 animate-spin mx-auto text-gray-400" />
                      <p className="text-xs text-gray-500 mt-1">Loading versions...</p>
                    </div>
                  ) : reportVersions && reportVersions.length > 0 ? (
                    <div className="py-1">
                      {reportVersions.map((version) => (
                        <div
                          key={version.id}
                          className="flex items-center justify-between p-3 hover:bg-gray-50 transition-colors border-b border-gray-100 last:border-b-0"
                        >
                          <button
                            onClick={() => handleRevertToVersion(version.id)}
                            className="flex-1 text-left min-w-0"
                            disabled={isLoading}
                          >
                            <div className="flex items-center justify-between">
                              <div className="flex-1 min-w-0">
                                <p className="text-sm font-medium text-gray-900 truncate">
                                  {version.triggering_prompt ? 
                                    version.triggering_prompt.substring(0, 40) + (version.triggering_prompt.length > 40 ? '...' : '') :
                                    'Version ' + version.id
                                  }
                                </p>
                                <p className="text-xs text-gray-500 mt-1">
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
                      <p className="text-xs text-gray-500">No versions available yet</p>
                      <p className="text-xs text-gray-400 mt-1">Versions will appear after you make changes to the report</p>
                    </div>
                  )}
                </div>
              )}
            </div>
            <button
              onClick={onClose}
              className="p-1 hover:bg-gray-200 rounded-md transition-colors"
            >
              <X className="w-5 h-5 text-gray-500" />
            </button>
          </div>
        </div>
          
        {/* Messages Container */}
        <div className="flex-1 overflow-y-auto p-4 space-y-4">
          
          {/* Load More Button */}
          {!loadingChatHistory && hasMoreMessages && messages.length > 0 && (
            <div className="text-center py-4 border-b border-gray-200">
              <button
                onClick={() => {
                  setIsLoadingMore(true);
                  setCurrentPage(prev => prev + 1);
                  setTimeout(() => setIsLoadingMore(false), 500);
                }}
                disabled={isLoadingMore}
                className="px-4 py-2 text-sm font-medium text-[#C4A7FF] hover:text-white hover:bg-[#8E51FF]/15 rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2 mx-auto"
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
          
          {/* Loading indicator for chat history */}
          {loadingChatHistory && currentPage === 1 && (
            <div className="flex justify-center py-4">
              <div className="flex items-center gap-2 text-gray-500">
                <Loader2 className="w-4 h-4 animate-spin" />
                <span className="text-sm">Loading chat history...</span>
              </div>
            </div>
          )}
          
          {displayMessages.map((message) => (
            <React.Fragment key={message.id}>
              <div className={`flex ${message.type === 'user' ? 'justify-end' : 'justify-start'}`}>
              <div
                className={`max-w-xs lg:max-w-md px-4 py-2 rounded-xl text-[15px] ${
                  message.type === 'user'
                    ? 'bg-[#383838] text-white border border-[#3a3a42] '
                    : 'bg-[#222326] text-white'
                }`}
              >
                <div className="flex items-start gap-2">
                  {message.type === 'assistant' && (
                    <div className="w-[30px] h-[30px] flex-none rounded-full bg-[#25262A] flex items-center justify-center p-[6px]">
                      <img src={allySvg} className="w-5 h-5  flex-shrink-0 object-contain" alt="AI Assistant" />
                    </div>
                  )}
                  <div className="text-sm">
                    {message.type === 'assistant' ? (
                      <>
                        {pipelinePhases.length > 0 && !isLoading && message.id === lastAssistantMessageId && (
                          <div className="mb-2">
                            <div className="text-xs font-medium text-gray-500 mb-2">Completed</div>
                            <div className="flex flex-col gap-1">
                              <ActivityTimeline
                                groups={legacyPipelineToGroups(pipelinePhases)}
                                isLive={false}
                                connectionType={null}
                                collapsed={false}
                              />
                            </div>
                          </div>
                        )}
                        <MarkdownRenderer content={message.content} />
                      </>
                    ) : (
                      <div className="whitespace-pre-wrap text-white">{message.content}</div>
                    )}
                  </div>
                  {message.type === 'user' && (
                    <div className="w-[30px] h-[30px] flex-none rounded-full  flex items-center justify-center p-[4px]">
                      <img
                        src={userAvatarSrc}
                        className="w-5 h-5 rounded-full flex-shrink-0 object-contain"
                        alt="User"
                        onError={(e) => {
                          e.target.src = '/proactive.png';
                        }}
                      />
                    </div>
                  )}
                </div>
                <div className="text-xs mt-1 text-gray-500">
                  {formatRelativeTime(message.timestamp)}
                </div>
              </div>
            </div>
          </React.Fragment>
          ))}
          
          {/* Loading indicator with streaming */}
          {isLoading && (
            <div className="flex justify-start">
              <div className="flex items-start space-x-2">
                <div className="w-[30px] h-[30px] flex-none rounded-full bg-[#25262A] flex items-center justify-center p-[6px]">
                  <img src={allySvg} className="w-5 h-5  flex-shrink-0 object-contain" alt="AI Assistant" />
                </div>

                <div className="rounded-lg border border-[#383838] bg-[#1f2024] overflow-hidden max-w-xs lg:max-w-md flex-1">
                  <div className="flex items-center gap-2 px-3 py-2">
                    <div className="flex space-x-0.5 flex-shrink-0">
                      <div className="w-1.5 h-1.5 bg-[#8E51FF] rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
                      <div className="w-1.5 h-1.5 bg-[#8E51FF] rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
                      <div className="w-1.5 h-1.5 bg-[#8E51FF] rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
                    </div>
                    <span className="text-xs font-medium text-gray-400">Thinking…</span>
                  </div>

                  {pipelinePhases.length > 0 && (
                    <ActivityTimeline
                      groups={legacyPipelineToGroups(pipelinePhases)}
                      isLive={true}
                      connectionType={null}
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
                interruptPayload={activeInterrupt.interruptPayload}
                isLoading={isLoading}
                onSubmit={handleInterruptSubmit}
              />
            </div>
          )}

          <div ref={messagesEndRef} />
        </div>

        {/* Scroll to Bottom Indicator - Above Input */}
        {showScrollBottom && (
          <div className="w-full flex justify-center py-2 border-t border-gray-200">
            <button
              onClick={scrollToBottom}
              className="bg-white shadow-lg rounded-full p-2 hover:bg-gray-50 transition-all border border-gray-200 animate-bounce"
              title="Scroll to bottom"
            >
              <svg className="w-5 h-5 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
              </svg>
            </button>
          </div>
        )}

        {/* Input */}
        <div className="p-3">
          <div
            className="rounded-2xl p-3"
            style={{
              background: 'linear-gradient(#2A2B30, #222326) padding-box, linear-gradient(180deg, #383838 0%, rgba(56,56,56,0) 100%) border-box',
              border: '1px solid transparent',
            }}
          >
            <textarea
              ref={inputRef}
              value={inputMessage}
              onChange={(e) => setInputMessage(e.target.value)}
              onKeyDown={handleKeyPress}
              placeholder="Describe changes to your report.."
              className="scrollbar-hide w-full !bg-transparent text-[#F3F4F6] placeholder-gray-500 resize-none outline-none focus:!outline-none focus:!ring-0 focus:!border-transparent text-sm leading-6 overflow-y-auto"
              style={{ minHeight: '36px', maxHeight: '200px', height: 'auto', backgroundColor: 'transparent' }}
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
                type="button"
                onClick={handleSendMessage}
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
    </div>
  );
};

export default ReportAIChat;          