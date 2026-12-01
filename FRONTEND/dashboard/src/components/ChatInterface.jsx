import React, { useState, useRef, useEffect, useLayoutEffect, useMemo, useCallback, startTransition } from 'react';
import { createPortal } from 'react-dom';
import { useParams, useOutletContext, useNavigate, useLocation } from 'react-router-dom';
import { useDispatch } from 'react-redux';
import { Send, Loader2, Database, ChevronDown, RefreshCw, Folder, FileText, Edit, Sliders, ArrowUp, Mic, MicOff, Plus, ThumbsUp, ThumbsDown, Download, Expand, X, Share2, TrendingUp, BarChart3, PieChart, Activity, Copy, Check, RotateCcw, Table, Brain, Search, Layers, Code2, ShieldCheck, GraduationCap, Sparkles, Info, Bug } from 'lucide-react';
import allySvg from '../assets/images/new_ally.png';
import tickIcon from '../assets/chat_interface/tick.png';
import SpeechRecognition, { useSpeechRecognition } from 'react-speech-recognition';
import MarkdownRenderer from './MarkdownRenderer';
import ChartRenderer from './ChartRenderer';
import ChartTypeToggle from './ChartTypeToggle';
import ClaimVerificationPanel from './ClaimVerificationPanel';
import NlSqlDebugDrawer from './NlSqlDebugDrawer';
import { authenticatedFetch, authenticatedFetchJson } from '../utils/authenticatedFetch';
import { summarizeMessageWithGemini } from '../utils/geminiSummarizer';
import { formatRelativeTime } from '../utils/timeFormatter';
import {
  buildClarificationAnswerSummary,
  asChatStreamMessage,
  dropConsecutiveDuplicateUserMessages,
  dropDuplicateUserMessages,
  dropOrphanControlReplies,
  extractClarificationAnswerText,
  sameUserReplyText,
  extractResumeAnswerText,
  isClientOptimisticMessageId,
  isPlanControlUserReply,
  interruptCardMarkdown,
  isPlaceholderClarificationText,
  isSkipInterruptReply,
  mergeClarificationPayload,
  normalizeChatMessageType,
  normalizeClarificationOptions,
  pickPersistedMessageId,
  sanitizeClarificationQuestions,
} from '../utils/clarificationUtils';
import { buildChatStreamForm, streamNlSql } from '../utils/nlSqlStreamHandler';
import { getNavContextPayload, setViewingContext, clearNavContext } from '../utils/navContext';
import { extractDebugTraceIds, isNlSqlDebugMode } from '../utils/nlSqlDebug';
import { isShopifyConnection, getShopDomainFromConnection } from '../utils/shopifyConnectionHelpers';
import { formatApiErrorDetail, parseMavenRestriction } from '../utils/apiErrorUtils';
import {
  attachFinalAnswerMeta,
  buildClaimVerificationTelemetry,
  normalizeClaimVerification,
} from '../utils/claimVerification';
import {
  FALLBACK_CAPTION,
  captionFromPayload,
  isMetricChartType,
  normalizeFollowUps,
  normalizePersistedChartData,
  resolveAnswerPresentation,
} from '../utils/answerPresentation';
import MavenRestrictionBanner from './MavenRestrictionBanner';
import DocumentSourcesModal from './DocumentSourcesModal';
import DocumentSourcesPopover from './DocumentSourcesPopover';
import DocumentCitationChip from './DocumentCitationChip';
import DocumentFigures from './DocumentFigures';
import DocumentPassageDrawer from './DocumentPassageDrawer';
import { normalizeCitations, citationTargetPage } from '../utils/documentCitations';
import { figuresFromThoughtProcess, normalizeFigures } from '../utils/documentFigures';
import { fetchDocumentPdfBlob, getCachedDocumentPdfBlob } from '../utils/pdfBlobCache';
import { ActivityTimeline } from './ActivityTimeline';
import {
  NODE_TO_PHASE,
  ensureGroup,
  updateGroup,
  upsertStep,
  completeStep,
  toggleGroup,
  toggleStep,
  buildThoughtProcess,
  sanitizeActivityText,
  appendNarration,
} from '../utils/activityTimeline';
import {
  DOCUMENT_ELABORATE_USER_TEXT,
  documentAnswerHasEmbeddedSources,
  documentMessageHasSources,
  extractDocumentSourceEntries,
  shouldShowDocumentElaborate,
  stripDocumentAnswerForElaborate,
  stripDocumentAnswerSources,
  getDocumentIngestStatus,
  isDocumentConnection,
  isDocumentIngestActive,
  isDocumentIngestComplete,
  isDocumentIngestFailed,
} from '../utils/documentIntelligenceApi';
import {
  formatPipelinePreview,
  isMongoConnectionType,
  queryPanelLabel,
} from '../utils/mongoConnection';

import {
  connectionsApi,
  useGetConnectionsQuery,
  useEstablishConnectionsMutation,
  useSaveChartMutation,
  useUpdateChartMutation,
  useGetChatSessionsQuery,
  useCreateChatSessionMutation,
  useGetSessionMessagesQuery,
  useLazyGetChatMessageContextQuery,
  useAddMessageMutation,
  useDeleteChatSessionMutation,
  useUpdateSessionNameMutation,

  useGetDashboardsQuery,
  useCreateDashboardMutation,
  useSaveToDashboardFromChatMutation,
  useUpdateDashboardMutation,
  useCreateReportMutation,
  useSendFeedbackMutation,
  useResolveFeedbackConflictMutation
} from '../store/api/connectionsApi';
import { API_BASE_URL } from '../config/api';
import { useAuth } from '../contexts/AuthContext';
import {
  getAuthUserId,
  isTresListedUser
} from '../utils/tresUser';
import { resolveUserAvatar } from '../utils/userAvatar';
import FeedbackConflictPicker, { buildResolveConflictBody, conflictDetailFromError } from './FeedbackConflictPicker';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const DEFAULT_USER_AVATAR_SRC = '/proactive.png';
const DEFAULT_WELCOME_BOT_MESSAGE = 'Hello! I\'m your AI assistant. I can help you with data analysis, SQL queries, and creating charts. What would you like to know?';

/** The citation block (if any) from a persisted document answer's thought_process. */
function citationBlockFromThoughtProcess(thoughtProcess) {
  if (!thoughtProcess || typeof thoughtProcess !== 'object') return null;
  const blocks = thoughtProcess.engine && Array.isArray(thoughtProcess.engine.blocks)
    ? thoughtProcess.engine.blocks
    : [];
  return blocks.find((b) => b && b.block_type === 'citation' && Array.isArray(b.citations)) || null;
}

/** Restore structured citations (with stored geometry) for a hydrated document answer. */
function citationListFromThoughtProcess(thoughtProcess) {
  const block = citationBlockFromThoughtProcess(thoughtProcess);
  return block && Array.isArray(block.citations) ? block.citations : null;
}

/**
 * The structured citation list for a hydrated document answer.
 *
 * `extractDocumentSourceEntries` reads `message.citation_details` -- the
 * authoritative list the backend sends for a live answer -- and falls back
 * to the label-only `citations` array. A reloaded chat has neither: the
 * citations live in `thought_process.engine.blocks`. Hydrating only
 * `citations` left the sources list with parsed labels, so a reloaded
 * citation had no page, no chunk id and no stored geometry: the drawer
 * opened on the wrong page and painted nothing.
 *
 * So the restored list is published under both names.
 */
function citationDetailsFromThoughtProcess(thoughtProcess) {
  const list = citationListFromThoughtProcess(thoughtProcess);
  return Array.isArray(list) && list.length ? list : null;
}

/** Restore structured table cell citations for a hydrated document answer. */
function tableCellCitationsFromThoughtProcess(thoughtProcess) {
  const block = citationBlockFromThoughtProcess(thoughtProcess);
  const cells = block && Array.isArray(block.table_cell_citations)
    ? block.table_cell_citations
    : null;
  if (cells) return cells;
  // Some older blocks carried cells under `citations` with `table_cell_citations` absent;
  // fall back to scanning citations for ones that look like table-cell references.
  const blockCitations = block && Array.isArray(block.citations) ? block.citations : [];
  const cellCitations = blockCitations.filter(
    (c) => c && typeof c === 'object' && c.is_table_cell
  );
  return cellCitations.length ? cellCitations : null;
}

/**
 * The figures that belong with a hydrated document answer.
 *
 * The backend persists a document answer's blocks in
 * `thought_process.engine.blocks`, and a figure block is one of them. Without
 * this, a reloaded chat lost every picture: the answer came back as prose
 * with no diagram next to it, which is exactly the state the figure feature
 * was built to leave behind.
 */
function figuresFromAnswerThoughtProcess(thoughtProcess) {
  const list = figuresFromThoughtProcess(thoughtProcess);
  return Array.isArray(list) && list.length ? list : null;
}

function appendDocumentCitations(content, aiResponse) {
  if (documentAnswerHasEmbeddedSources(content)) return content;
  const citations = Array.isArray(aiResponse?.citations) ? aiResponse.citations.filter(Boolean) : [];
  const cells = Array.isArray(aiResponse?.table_cell_citations)
    ? aiResponse.table_cell_citations.filter(Boolean)
    : [];
  if (!citations.length && !cells.length) return content;
  const parts = [content || ''];
  const citationToText = (c) => {
    if (!c) return '';
    if (typeof c === 'string') return c;
    if (typeof c === 'object') return c.citation || c.filename || c.label || '';
    return String(c);
  };
  if (citations.length) {
    parts.push(`**Citations**\n${citations.map((c) => `- ${citationToText(c)}`).join('\n')}`);
  }
  if (cells.length) {
    parts.push(`**Table cells**\n${cells.map((c) => `- ${citationToText(c)}`).join('\n')}`);
  }
  return parts.join('\n\n');
}
const CHART_TYPE_ICON_ASSETS = import.meta.glob('../assets/charts/*.{png,jpg,jpeg,webp,svg,avif}', {
  eager: true,
  import: 'default'
});

const getChartTypeAssetSrc = (type) => {
  const normalizedType = String(type || '').toLowerCase().trim();
  if (!normalizedType) return null;

  const fileMap = {
    line: '../assets/charts/line.png',
    bar: '../assets/charts/bar.png',
    pie: '../assets/charts/pie.png',
    scatter: '../assets/charts/scatter.png',
    column: '../assets/charts/column.png',
  };

  return CHART_TYPE_ICON_ASSETS[fileMap[normalizedType]] || null;
};

const getUserAvatarSrc = (authUser = null) => {
  try {
    const authRoles = Array.isArray(authUser?.roles) ? authUser.roles : [];
    const authIsSuperadmin = authRoles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
    if (authIsSuperadmin) return DEFAULT_USER_AVATAR_SRC;

    const resolved = resolveUserAvatar(authUser, DEFAULT_USER_AVATAR_SRC);
    if (resolved) return resolved;

    const raw = localStorage.getItem('user');
    const parsed = raw ? JSON.parse(raw) : null;
    const localUser = parsed?.user || parsed;
    const roles = Array.isArray(localUser?.roles) ? localUser.roles : [];
    const isSuperadmin = roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
    if (isSuperadmin) return DEFAULT_USER_AVATAR_SRC;
    return resolveUserAvatar(localUser, DEFAULT_USER_AVATAR_SRC);
  } catch (_) {
    return DEFAULT_USER_AVATAR_SRC;
  }
};

const getCanGiveFeedback = () => {
  try {
    const raw = localStorage.getItem('user');
    const parsed = raw ? JSON.parse(raw) : null;

    // Sometimes the whole auth payload is stored (with can_give_feedback at the root)
    if (typeof parsed?.can_give_feedback === 'boolean') {
      return parsed.can_give_feedback;
    }

    // Sometimes only the user object is stored
    if (typeof parsed?.user?.can_give_feedback === 'boolean') {
      return parsed.user.can_give_feedback;
    }

    // If not present, fall back to allowing feedback (old behavior)
    return true;
  } catch (_) {
    // On parse errors, also allow feedback
    return true;
  }
};

/** Collapsible SQL / Mongo pipeline preview under chat answers. */
const QueryPreviewPanel = ({ sqlQuery, connectionType, mongoCollection }) => {
  const [open, setOpen] = React.useState(false);
  if (!sqlQuery) return null;
  const isMongo = isMongoConnectionType(connectionType);
  const label = queryPanelLabel(connectionType);
  const preview = isMongo ? formatPipelinePreview(sqlQuery) : String(sqlQuery);

  return (
    <div className="rounded-2xl border border-white/10 bg-[#15161A] overflow-hidden w-full max-w-[95%]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-2 px-4 py-2.5 w-full text-left hover:bg-white/5 transition-colors"
      >
        <Code2 className="w-3.5 h-3.5 text-sky-400 flex-shrink-0" />
        <span className="text-xs font-medium text-gray-300 flex-1">
          {isMongo ? 'Mongo aggregation' : 'Generated SQL'}
          {mongoCollection ? (
            <span className="text-gray-500 font-normal"> · {mongoCollection}</span>
          ) : null}
        </span>
        <span className="text-[10px] text-gray-500 uppercase tracking-wide">{label}</span>
        <ChevronDown className={`w-3.5 h-3.5 text-gray-500 transition-transform ${open ? 'rotate-180' : ''}`} />
      </button>
      {open && (
        <pre className="border-t border-white/10 px-4 py-3 text-[11px] bg-[#0F1016] text-green-300 overflow-x-auto whitespace-pre-wrap break-words font-mono">
          {preview}
        </pre>
      )}
    </div>
  );
};

// ── Clarification interrupt card ─────────────────────────────────────────────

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
    <div className="mt-3 space-y-4">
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

// ── Plan approval card ────────────────────────────────────────────────────────

const PlanApprovalCard = ({ payload, onSubmit, disabled }) => {
  const [mode, setMode] = React.useState('view');
  const [comment, setComment] = React.useState('');
  const { plan_markdown = '', steps_summary = [], plan_changes_summary = [], revision_count = 0, max_revisions = 3 } = payload ?? {};
  const isLastRevision = revision_count === max_revisions - 1;

  return (
    <div className="mt-3 rounded-xl border border-white/10 bg-[#1B1C21] overflow-hidden">
      <div className="px-4 py-3 border-b border-white/10">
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
            <p className="text-xs text-amber-400">Last revision allowed — the next edit will auto-approve.</p>
          </div>
        )}

        <div
          style={{ fontFamily: "'Inter Tight', sans-serif", fontWeight: 500, color: '#F3F4F6' }}
          className="text-[15px]"
        >
          <MarkdownRenderer content={plan_markdown} className="chat-ai-markdown" />
        </div>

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

        {mode === 'view' ? (
          <div className="flex gap-2 pt-1">
            <button
              onClick={() => onSubmit({ action: 'approve' })}
              disabled={disabled}
              className="px-4 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 disabled:cursor-not-allowed text-sm text-white font-medium transition-colors"
            >
              Approve
            </button>
            <button
              onClick={() => setMode('edit')}
              disabled={disabled}
              className="px-4 py-1.5 rounded-full border border-white/20 hover:border-white/40 disabled:opacity-40 disabled:cursor-not-allowed text-sm text-slate-300 font-medium transition-colors"
            >
              Edit
            </button>
          </div>
        ) : (
          <div className="space-y-2 pt-1">
            <textarea
              value={comment}
              onChange={e => setComment(e.target.value)}
              placeholder="Describe the changes you'd like…"
              rows={3}
              className="w-full px-3 py-2 rounded-lg bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50 resize-none"
            />
            <div className="flex gap-2">
              <button
                onClick={() => onSubmit({ action: 'edit', comment })}
                disabled={disabled || !comment.trim()}
                className="px-4 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 disabled:cursor-not-allowed text-sm text-white font-medium transition-colors"
              >
                Send revision
              </button>
              <button
                onClick={() => setMode('view')}
                disabled={disabled}
                className="px-4 py-1.5 rounded-full border border-white/20 text-sm text-slate-400 hover:text-slate-200 transition-colors"
              >
                Cancel
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
};

// ── Inline interrupt — renders inside the bot message bubble ──────────────────
// isActive=true → interactive form; isActive=false → historical read-only view

const isStaleHintFreeText = (interruptType, interruptPayload) =>
  interruptType === 'stale_hint' && (interruptPayload?.options ?? []).length === 0;

const isInterruptMainInputEnabled = (interrupt) => {
  if (!interrupt || interrupt.resolved) return false;
  if (interrupt.interruptType === 'clarification' || interrupt.interruptType === 'grounding_empty') return true;
  // Allow typing "approved" / "approve" in the main box to accept a plan.
  if (interrupt.interruptType === 'plan_approval' || interrupt.interruptType === 'plan_preview') return true;
  return isStaleHintFreeText(interrupt.interruptType, interrupt.interruptPayload);
};

const buildMainInputInterruptResumeValue = (interruptType, answer) => {
  if (interruptType === 'stale_hint') return { choice: answer };
  if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
    const trimmed = String(answer || '').trim();
    if (/^(approved|approve|yes)$/i.test(trimmed)) return { action: 'approve' };
    // Free-text while a plan is showing = request changes.
    return { action: 'edit', comment: trimmed };
  }
  return answer;
};

// Every question text an interrupt payload asked, across all payload shapes:
// `question` (phase4/grounding), `questions[]` (structured), `clarification_questions[]` (planner).
const collectInterruptQuestions = (interruptPayload) => {
  if (!interruptPayload) return [];
  const collected = [
    ...sanitizeClarificationQuestions(interruptPayload.questions),
    ...sanitizeClarificationQuestions(interruptPayload.clarification_questions),
  ];
  if (collected.length === 0 && !isPlaceholderClarificationText(interruptPayload.question)) {
    collected.push(String(interruptPayload.question).trim());
  }
  return [...new Set(collected)];
};

// Options the user could pick from — `options` for clarification/stale_hint/intent,
// `choices` for conflict_detected, plus any per-question options on structured payloads.
const collectInterruptOptions = (interruptPayload) => {
  if (!interruptPayload) return [];
  const perQuestion = Array.isArray(interruptPayload.questions)
    ? interruptPayload.questions.flatMap((q) => (Array.isArray(q?.options) ? q.options : []))
    : [];
  return normalizeClarificationOptions([
    ...(Array.isArray(interruptPayload.options) ? interruptPayload.options : []),
    ...(Array.isArray(interruptPayload.choices) ? interruptPayload.choices : []),
    ...perQuestion,
  ]);
};

// What to store in `planner_payload` so a clarification can be rebuilt after a
// reload. Legacy `clarification` responses carry only question + option chips,
// which were previously dropped and made the question lose its choices.
const buildPersistablePlannerPayload = (aiResponse) => {
  if (aiResponse?.type === 'interrupt') return aiResponse.payload ?? null;
  if (aiResponse?.type !== 'clarification') return null;
  return {
    question: aiResponse.content ?? '',
    options: Array.isArray(aiResponse.options) ? aiResponse.options : [],
  };
};

const interruptFieldsFromAiResponse = (aiResponse) => {
  if (aiResponse?.type === 'interrupt') {
    return {
      interruptType: aiResponse.interrupt_type || 'clarification',
      interruptPayload: aiResponse.payload ?? null,
      streamSessionId: aiResponse.streamSessionId ?? null,
      originalQuery: aiResponse.originalQuery ?? null,
      isClarification:
        aiResponse.interrupt_type === 'clarification' ||
        aiResponse.interrupt_type === 'grounding_empty',
    };
  }
  if (aiResponse?.type === 'clarification') {
    return {
      interruptType: 'clarification',
      interruptPayload: {
        question: aiResponse.content ?? '',
        options: Array.isArray(aiResponse.options) ? aiResponse.options : [],
      },
      streamSessionId: null,
      originalQuery: null,
      isClarification: true,
    };
  }
  return {
    interruptType: null,
    interruptPayload: null,
    streamSessionId: null,
    originalQuery: null,
    isClarification: false,
  };
};

const interruptContentKey = (msg) => {
  const payload = msg?.interruptPayload || msg?.plannerPayload || {};
  const interruptType = msg?.interruptType || '';
  // Plan interrupts often differ in bubble `content` (BE placeholder vs FE copy) but
  // share the same markdown — key on that so BE+FE dual-write collapses to one card.
  if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
    const md = String(payload.plan_markdown || payload.markdown || '').replace(/\s+/g, ' ').trim();
    if (md) return `${interruptType}:md:${md.slice(0, 240)}`;
    return `${interruptType}:plan`;
  }
  const questions = collectInterruptQuestions(payload);
  const questionKey = questions.join('\n') || String(msg?.content || '').trim();
  return `${interruptType}:${questionKey}`;
};

const interruptPayloadRichness = (msg) => {
  const payload = msg?.interruptPayload || msg?.plannerPayload || {};
  const md = String(payload.plan_markdown || payload.markdown || '').length;
  const questions = collectInterruptQuestions(payload).length;
  const prompt = String(msg?.originalQuery || msg?.prompt || '').length;
  return md + questions * 50 + prompt;
};

/** Prefer payload that still has plan_markdown / questions — empty server stubs lose. */
const pickRicherInterruptPayload = (a, b) => {
  const score = (p) => {
    if (!p || typeof p !== 'object') return -1;
    const md = String(p.plan_markdown || p.markdown || '').length;
    const questions = collectInterruptQuestions(p).length;
    return md + questions * 50 + Object.keys(p).length;
  };
  const sa = score(a);
  const sb = score(b);
  if (sa < 0 && sb < 0) return a ?? b ?? null;
  return sa >= sb ? (a ?? b) : (b ?? a);
};

/** Prefer in-flight or completed document elaborate content over stale server rows. */
const mergeDocumentLocalOntoServer = (serverMsg, localMsg) => {
  if (!localMsg?.documentAnswer) return serverMsg;
  const localContent = String(localMsg?.content || '').trim();
  const serverContent = String(serverMsg?.content || '').trim();
  // A live (just-sent) document answer carries the full citation objects — including
  // stored geometry — while the server twin is often thinner. Never discard the local
  // citations/score/quote in favor of a row that lost them during persistence.
  return {
    ...serverMsg,
    content: localContent || serverContent,
    citations: localMsg?.citations ?? serverMsg?.citations,
    chunk_ids: localMsg?.chunk_ids ?? serverMsg?.chunk_ids,
    table_cell_citations: localMsg?.table_cell_citations ?? serverMsg?.table_cell_citations,
    // The figures live on the local (live) copy until the server row has
    // caught up. Dropping them here loses the picture for the rest of the
    // session, because the server row may never carry them.
    figures: localMsg?.figures ?? serverMsg?.figures,
    documentAnswer: true,
    documentQuery: localMsg?.documentQuery ?? serverMsg?.documentQuery ?? serverMsg?.prompt,
    documentDetailLevel: localMsg?.documentDetailLevel ?? serverMsg?.documentDetailLevel,
    documentElaborated: Boolean(localMsg?.documentElaborated || localMsg?.documentDetailLevel === 'elaborate'),
    documentElaborating: Boolean(localMsg?.documentElaborating),
  };
};

/** Keep local plan/clarification card fields when server row is a thin twin. */
const mergeInterruptLocalOntoServer = (serverMsg, localMsg) => {
  if (!localMsg?.interruptType && !localMsg?.interruptResolved && !localMsg?.interruptPayload && !localMsg?.plannerPayload) {
    return mergeDocumentLocalOntoServer(serverMsg, localMsg);
  }
  const bestPayload = pickRicherInterruptPayload(
    serverMsg?.interruptPayload || serverMsg?.plannerPayload,
    localMsg?.interruptPayload || localMsg?.plannerPayload,
  );
  const interruptType = serverMsg?.interruptType || localMsg?.interruptType || null;
  const payloadType = bestPayload?.type || serverMsg?.plannerPayload?.type || localMsg?.plannerPayload?.type;
  const isPlanClarification = interruptType === 'plan_clarification' || payloadType === 'plan_clarification';
  return {
    ...serverMsg,
    // Match live stream: no duplicate question bubble for plan_clarification.
    content: isPlanClarification ? '' : serverMsg?.content,
    interruptType,
    interruptPayload: bestPayload,
    plannerPayload: bestPayload ?? serverMsg?.plannerPayload ?? localMsg?.plannerPayload ?? null,
    originalQuery:
      serverMsg?.originalQuery
      || serverMsg?.prompt
      || localMsg?.originalQuery
      || localMsg?.prompt
      || null,
    prompt: serverMsg?.prompt || localMsg?.prompt || null,
    streamSessionId: serverMsg?.streamSessionId || localMsg?.streamSessionId || null,
    interruptResolved: Boolean(serverMsg?.interruptResolved || localMsg?.interruptResolved),
    interruptAnswer: serverMsg?.interruptAnswer || localMsg?.interruptAnswer || null,
    isClarification: Boolean(serverMsg?.isClarification || localMsg?.isClarification),
  };
};

const dedupeInterruptQuestionBubbles = (messages) => {
  const keepIndexByKey = new Map();
  messages.forEach((msg, index) => {
    if (normalizeChatMessageType(msg?.type) !== 'bot' || !msg?.interruptType) return;
    const key = interruptContentKey(msg);
    if (!key || key === ':' || key.endsWith(':')) return;
    const prevIndex = keepIndexByKey.get(key);
    if (prevIndex == null) {
      keepIndexByKey.set(key, index);
      return;
    }
    // Keep the richer twin (usually the FE row with prompt / full markdown payload).
    if (interruptPayloadRichness(msg) >= interruptPayloadRichness(messages[prevIndex])) {
      keepIndexByKey.set(key, index);
    }
  });
  const keep = new Set(keepIndexByKey.values());
  return messages.filter((msg, index) => {
    if (normalizeChatMessageType(msg?.type) !== 'bot' || !msg?.interruptType) return true;
    const key = interruptContentKey(msg);
    if (!key || key === ':' || key.endsWith(':')) return true;
    return keep.has(index);
  });
};

/**
 * The citations a persisted row carries, if any.
 *
 * A document answer's citations live in `thought_process.engine.blocks` where
 * `block_type === "citation"`.
 */
const persistedCitationCount = (msg) => {
  const tp = msg?.thought_process;
  let parsed = tp;
  if (typeof tp === 'string') {
    try {
      parsed = JSON.parse(tp);
    } catch {
      return 0;
    }
  }
  const blocks = parsed?.engine?.blocks;
  if (!Array.isArray(blocks)) return 0;
  const block = blocks.find((b) => b && b.block_type === 'citation' && Array.isArray(b.citations));
  return block?.citations?.length || 0;
};

// Backend persist_assistant_turn writes message_type=assistant (chart_spec only).
// Frontend also addMessage as message_type=bot (full chart rows). On refresh both
// load → twin bubbles. Drop assistant when a bot twin exists; keep orphan assistant.
//
// An `assistant` row that carries a document answer's citations is never
// dropped: the citations live only in that row, and dropping it left a
// reloaded chat with no page, no passage and no highlight.
const dropAssistantWhenBotTwinExists = (rawMessages = []) => {
  const botRunIds = new Set();
  const botContents = new Set();
  for (const msg of rawMessages) {
    if (String(msg?.message_type || '').toLowerCase() !== 'bot') continue;
    const runId = msg?.thought_process?.langsmith_run_id || msg?.langsmith_run_id;
    if (runId) botRunIds.add(String(runId));
    const content = String(msg?.content || '').trim();
    if (content) botContents.add(content);
  }
  return rawMessages.filter((msg) => {
    if (String(msg?.message_type || '').toLowerCase() !== 'assistant') return true;
    // The row with the evidence stays.
    if (persistedCitationCount(msg) > 0) return true;
    const runId = msg?.thought_process?.langsmith_run_id || msg?.langsmith_run_id;
    if (runId && botRunIds.has(String(runId))) return false;
    const content = String(msg?.content || '').trim();
    if (content && botContents.has(content)) return false;
    return true;
  });
};

/**
 * Keep the row that carries the evidence when a document answer has a twin.
 *
 * The backend persists a document answer twice: once as `message_type=bot`
 * (the bubble the reader sees) and once as `message_type=assistant` (the row
 * that carries the structured citations in `thought_process`). On a reload
 * both rows load, and `dropAssistantWhenBotTwinExists` drops the
 * `assistant` one -- taking the citations with it.
 *
 * The result was a reloaded chat whose Sources list read "No extracted
 * passage available for this citation", whose citation pill carried no page
 * and whose drawer opened on the wrong page with no highlight.
 *
 * So when only one of the twins carries the citations, that one is kept and
 * the other is dropped -- the reader still sees a single bubble.
 */
const dropTwinWithoutEvidence = (rawMessages = []) => {
  // The content of the twin that carries the citations, if any.
  const evidenceContent = new Set();
  for (const msg of rawMessages) {
    if (String(msg?.message_type || '').toLowerCase() !== 'assistant') continue;
    if (persistedCitationCount(msg) <= 0) continue;
    const content = String(msg?.content || '').trim();
    if (content) evidenceContent.add(content);
  }
  if (!evidenceContent.size) return rawMessages;

  // Drop the twin of an evidence-carrying row, and keep the evidence row.
  // The `assistant` row is kept here; `dropAssistantWhenBotTwinExists` runs
  // after this and would otherwise drop it -- so it is protected by the fact
  // that its `bot` twin is already gone.
  return rawMessages.filter((msg) => {
    const type = String(msg?.message_type || '').toLowerCase();
    if (type !== 'bot') return true;
    const content = String(msg?.content || '').trim();
    return !evidenceContent.has(content);
  });
};

// Last real user question — skip interrupt replies (clarification answers / "Approved").
const findLastUserQuery = (messages = []) => {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const msg = messages[i];
    if (normalizeChatMessageType(msg?.type) !== 'user') continue;
    if (msg?.interruptType || msg?.interruptReplyType || msg?.plannerAnswers != null) continue;
    const text = String(msg?.content || '').trim();
    if (!text || /^(approved|approve|yes)$/i.test(text)) continue;
    return text;
  }
  return '';
};

const resolveInterruptResumeQuery = (activeInterrupt, messages = []) => {
  const fromInterrupt = String(activeInterrupt?.originalQuery || '').trim();
  if (fromInterrupt) return fromInterrupt;
  const interruptMsg = messages.find((msg) => (
    String(msg?.id) === String(activeInterrupt?.botMessageId)
  )) || messages.find((msg) => (
    normalizeChatMessageType(msg?.type) === 'bot'
    && msg?.interruptType
    && !msg?.interruptResolved
  ));
  const fromMsg = String(
    interruptMsg?.originalQuery || interruptMsg?.prompt || '',
  ).trim();
  if (fromMsg) return fromMsg;
  return findLastUserQuery(messages);
};

// Readable answer text for a persisted/resolved interrupt. Accepts the raw
// `planner_answers` array from the DB or a plain string kept in local state.
const describeInterruptAnswer = (answeredWith) => {
  if (answeredWith == null) return '';
  if (typeof answeredWith === 'string') return answeredWith.trim();
  if (Array.isArray(answeredWith)) return buildClarificationAnswerSummary({ answers: answeredWith });
  return buildClarificationAnswerSummary(answeredWith);
};

const InlineChatInterrupt = ({
  interruptType,
  interruptPayload,
  isActive,
  isLoading,
  onSubmit,
  answeredWith = null,
  bubbleText = '',
}) => {
  const [clarAnswer, setClarAnswer] = React.useState('');
  const [editComment, setEditComment] = React.useState('');
  const [editMode, setEditMode] = React.useState(false);

  // ── Historical read-only view ──
  if (!isActive) {
    if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
      const answerText = describeInterruptAnswer(answeredWith);
      const approvedLabel = answerText ? 'Approved' : 'Plan';
      // After approve, keep a compact stamp only — full plan body is noise once
      // execution finishes (and while the answer is streaming).
      if (answerText) {
        return (
          <div className="mt-3 rounded-xl border border-white/10 bg-[#1B1C21] px-4 py-2.5 flex items-center justify-between gap-3">
            <span className="text-xs font-semibold text-violet-400 uppercase tracking-wide">Query Plan</span>
            <span className="text-[11px] px-2 py-0.5 rounded-full font-medium bg-emerald-500/15 text-emerald-400">
              {approvedLabel}
            </span>
          </div>
        );
      }
      const { plan_markdown, markdown, steps_summary = [] } = interruptPayload ?? {};
      const resolvedMd = plan_markdown || markdown || '';
      return (
        <div className="mt-3 rounded-xl border border-white/10 bg-[#1B1C21] overflow-hidden">
          <div className="px-4 py-2.5 border-b border-white/10 flex items-center justify-between">
            <span className="text-xs font-semibold text-violet-400 uppercase tracking-wide">Query Plan</span>
            <span className="text-[11px] px-2 py-0.5 rounded-full font-medium bg-slate-500/20 text-slate-400">
              {approvedLabel}
            </span>
          </div>
          {resolvedMd && (
            <div className="px-4 py-3 text-[14px]" style={{ fontFamily: "'Inter Tight', sans-serif", color: '#F3F4F6' }}>
              <MarkdownRenderer content={resolvedMd} className="chat-ai-markdown" />
            </div>
          )}
          {steps_summary.length > 0 && (
            <div className="px-4 pb-3 space-y-1">
              {steps_summary.map((step, i) => (
                <div key={i} className="flex items-center gap-2 text-xs text-slate-400">
                  <span className="w-1.5 h-1.5 rounded-full bg-violet-400 flex-shrink-0" />
                  <span>{step.label}</span>
                  {step.tool && <span className="text-slate-600">· {step.tool}</span>}
                </div>
              ))}
            </div>
          )}
        </div>
      );
    }
  if (interruptType === 'plan_clarification') {
    const cleanedMarkdown = interruptCardMarkdown(interruptPayload);
    return (
      <div className="mt-3 rounded-xl border border-white/10 bg-[#1B1C21] px-4 py-3 space-y-2">
        <div className="flex items-center justify-between">
          <span className="text-xs font-semibold text-violet-400 uppercase tracking-wide">A few questions before I build your plan</span>
          <span className="text-[11px] px-2 py-0.5 rounded-full bg-slate-500/20 text-slate-400 font-medium">Answered</span>
        </div>
        {cleanedMarkdown && (
          <div className="rounded-lg border border-white/10 bg-[#0F1016] px-3 py-2">
            <MarkdownRenderer content={cleanedMarkdown} className="chat-ai-markdown text-sm text-slate-300" />
          </div>
        )}
      </div>
    );
  }
    // clarification / intent_clarification / conflict / stale_hint / commitment / grounding
    const allQuestions = collectInterruptQuestions(interruptPayload);
    const bubble = String(bubbleText || '').toLowerCase();
    const bubbleIsGeneric = /i need (a bit more|one more) (information|detail)|i found a conflict|stored rule references/i.test(bubble);
    // Repeat the question whenever the bubble didn't keep it (generic filler, or overlay-only).
    const askedQuestions = bubbleIsGeneric
      ? allQuestions
      : allQuestions.filter((q) => !bubble.includes(q.toLowerCase()));
    const offeredOptions = collectInterruptOptions(interruptPayload);
    const answerText = describeInterruptAnswer(answeredWith);
    if (askedQuestions.length === 0 && offeredOptions.length === 0 && !answerText) return null;
    return (
      <div className="mt-3 rounded-xl border border-white/10 bg-[#1B1C21] px-4 py-3 space-y-2">
        <div className="flex items-start justify-between gap-3">
          <span className="text-[11px] font-semibold text-slate-400 uppercase tracking-wide">
            {interruptType === 'conflict_detected' ? 'Conflict' : 'Clarification'}
          </span>
          <span className="text-[11px] px-2 py-0.5 rounded-full bg-slate-500/20 text-slate-400 font-medium flex-shrink-0">
            {answerText ? 'Answered' : 'Asked'}
          </span>
        </div>
        {askedQuestions.length > 0 && (
          <div className="space-y-1">
            {askedQuestions.map((q, i) => (
              <p key={i} className="text-sm text-slate-300 leading-snug">
                {askedQuestions.length > 1 ? `${i + 1}. ${q}` : q}
              </p>
            ))}
          </div>
        )}
        {offeredOptions.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            {offeredOptions.map((opt) => {
              const isChosen = answerText
                ? answerText.toLowerCase().includes(opt.label.toLowerCase())
                : false;
              return (
                <span
                  key={opt.optionId ?? opt.label}
                  className={`px-2.5 py-0.5 rounded-full border text-[12px] leading-5 ${
                    isChosen
                      ? 'border-violet-500/50 bg-violet-500/15 text-violet-200'
                      : 'border-white/10 bg-[#0F1016] text-slate-500'
                  }`}
                >
                  {opt.label}
                </span>
              );
            })}
          </div>
        )}
        {answerText && (
          <p className="text-sm text-slate-200 leading-snug border-t border-white/10 pt-2 whitespace-pre-wrap">
            <span className="text-slate-500">You answered: </span>
            {answerText}
          </p>
        )}
      </div>
    );
  }

  // ── Active interactive forms ──

  if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
    const { plan_markdown, markdown, steps_summary = [], plan_changes_summary = [], revision_count = 0, max_revisions = 3 } = interruptPayload ?? {};
    const resolvedPlanMarkdown = plan_markdown || markdown || '';
    const isLastRevision = revision_count === max_revisions - 1;
    return (
      <div className="mt-3 rounded-xl border border-violet-500/30 bg-[#1B1C21] overflow-hidden">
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
              <MarkdownRenderer content={resolvedPlanMarkdown} className="chat-ai-markdown" />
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
      <div className="mt-3 rounded-xl border border-violet-500/30 bg-[#1B1C21] px-4 py-3 space-y-2">
        <p className="text-[11px] font-semibold text-violet-400 uppercase tracking-wide">A few questions before I build your plan</p>
        {markdown ? (
          <div className="rounded-lg border border-white/10 bg-[#0F1016] px-3 py-2">
            <MarkdownRenderer content={markdown} className="chat-ai-markdown" />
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
        </div>
      </div>
    );
  }

  if (interruptType === 'intent_clarification') {
    const options = interruptPayload?.options ?? [];
    return (
      <div className="mt-3 flex flex-wrap gap-1.5">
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
      <div className="mt-3 flex flex-wrap gap-1.5">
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
        <div className="mt-3 space-y-1.5">
          {interruptPayload?.question && (
            <p className="text-sm text-slate-300 leading-snug">{interruptPayload.question}</p>
          )}
          <p className="text-[11px] text-slate-500 italic">Type a data source name in the chat box below and hit Send.</p>
          <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
        </div>
      );
    }
    return (
      <div className="mt-3 flex flex-wrap gap-1.5">
        {uniqueOptions.map((opt, i) => (
          <button key={i} onClick={() => onSubmit({ choice: opt })} disabled={isLoading}
            className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40">
            {opt}
          </button>
        ))}
      </div>
    );
  }

  // Structured multi-question clarification
  const questions = interruptPayload?.questions ?? [];
  if (questions.length > 0) {
    return (
      <div className="mt-3">
        <ClarificationInterruptCard payload={interruptPayload} onSubmit={onSubmit} disabled={isLoading} />
      </div>
    );
  }

  // Simple clarification — single question, free-text answer with optional shortcuts
  const clarificationQuestion = interruptPayload?.question ?? null;
  if (clarificationQuestion) {
    const suggestedAnswers = normalizeClarificationOptions(interruptPayload?.options);
    return (
      <div className="mt-3 rounded-xl border border-violet-500/30 bg-[#1B1C21] px-4 py-3 space-y-2">
        {suggestedAnswers.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            {suggestedAnswers.map((opt) => (
              <button key={opt.optionId ?? opt.value} onClick={() => onSubmit({ answers: [{ answer: opt.value }] })} disabled={isLoading}
                className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40">
                {opt.label}
              </button>
            ))}
          </div>
        )}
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

// ── Interrupt input overlay (renders above the chat input bar) ────────────────

const InterruptInputOverlay = ({ interrupt, onSubmit, inputValue, setInputValue, isLoading, onStateChange }) => {
  const { interruptType, interruptPayload } = interrupt;

  // Unified answers state keyed by question_id for all question types.
  const [answersByQuestionId, setAnswersByQuestionId] = React.useState(() => {
    const init = {};
    (interruptPayload?.questions ?? []).forEach(q => {
      init[q.question_id] = q.question_type === 'multi_choice' ? [] : '';
    });
    return init;
  });

  // Plan approval edit mode
  const [editMode, setEditMode] = React.useState(false);
  const [editComment, setEditComment] = React.useState('');

  // Plan clarification free-text answer
  const [clarAnswer, setClarAnswer] = React.useState('');

  React.useEffect(() => {
    const init = {};
    (interruptPayload?.questions ?? []).forEach(q => {
      init[q.question_id] = q.question_type === 'multi_choice' ? [] : '';
    });
    setAnswersByQuestionId(init);
  }, [interruptPayload]);

  const setAnswer = (qid, value) => {
    setAnswersByQuestionId((prev) => ({ ...prev, [qid]: value }));
  };

  const toggleMulti = (qid, opt) => {
    setAnswersByQuestionId(prev => {
      const curr = prev[qid] ?? [];
      return { ...prev, [qid]: curr.includes(opt) ? curr.filter(v => v !== opt) : [...curr, opt] };
    });
  };

  const submitAllAnswers = () => {
    const answers = (interruptPayload?.questions ?? []).map(q => ({
      question_id: q.question_id,
      question_text: q.question_text,
      answer: answersByQuestionId[q.question_id] ?? (q.question_type === 'multi_choice' ? [] : ''),
    }));
    onSubmit({ answers });
  };

  if (interruptType === 'intent_clarification') {
    const options = interruptPayload?.options ?? [];
    return (
      <div className="px-3 pb-2 space-y-2">
        <p className="text-xs text-slate-400 leading-snug">{interruptPayload?.question}</p>
        <div className="flex flex-wrap gap-1.5">
          {options.map((opt, i) => (
            <button
              key={i}
              onClick={() => onSubmit({ choice: opt })}
              disabled={isLoading}
              className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40"
            >
              {opt}
            </button>
          ))}
        </div>
        <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
      </div>
    );
  }

  if (interruptType === 'conflict_detected') {
    const choices = interruptPayload?.choices ?? [];
    return (
      <div className="px-3 pb-2 space-y-2">
        <p className="text-xs text-slate-400 leading-snug">{interruptPayload?.question}</p>
        <div className="flex flex-wrap gap-1.5">
          {choices.map((choice, i) => (
            <button
              key={i}
              onClick={() => onSubmit({ choice: String(i + 1) })}
              disabled={isLoading}
              className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40"
            >
              {choice}
            </button>
          ))}
        </div>
        <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
      </div>
    );
  }

  if (interruptType === 'stale_hint') {
    const options = interruptPayload?.options ?? [];
    const uniqueOptions = [...new Set(options)];
    if (uniqueOptions.length === 0) {
      return (
        <div className="px-3 pb-2 space-y-1.5">
          <p className="text-xs text-slate-300 leading-snug">{interruptPayload?.question}</p>
          <p className="text-[11px] text-slate-500 italic">Type a data source name in the chat box below and hit Send.</p>
          <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
        </div>
      );
    }
    return (
      <div className="px-3 pb-2 space-y-2">
        <p className="text-xs text-slate-400 leading-snug">{interruptPayload?.question}</p>
        <div className="flex flex-wrap gap-1.5">
          {uniqueOptions.map((opt, i) => (
            <button
              key={i}
              onClick={() => onSubmit({ choice: opt })}
              disabled={isLoading}
              className="px-3 py-1 rounded-full border border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200 text-sm transition-colors disabled:opacity-40"
            >
              {opt}
            </button>
          ))}
        </div>
        <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
      </div>
    );
  }

  if (interruptType === 'plan_clarification') {
    const markdown = interruptCardMarkdown(interruptPayload);
    const handleClarSubmit = () => {
      if (!clarAnswer.trim()) return;
      onSubmit({ message: clarAnswer.trim() });
    };
    return (
      <div className="px-3 pb-2 space-y-2">
        <p className="text-[11px] font-semibold text-violet-400 uppercase tracking-wide">A few questions before I build your plan</p>
        {markdown ? (
          <div className="rounded-lg border border-white/10 bg-[#0F1016] px-3 py-2">
            <MarkdownRenderer content={markdown} className="chat-ai-markdown" />
          </div>
        ) : (
          <p className="text-xs text-slate-500">No specific questions were returned. Type skip to continue.</p>
        )}
        <div className="flex items-center gap-2">
          <input
            type="text"
            value={clarAnswer}
            onChange={e => setClarAnswer(e.target.value)}
            placeholder="Type your answer..."
            autoFocus
            disabled={isLoading}
            className="flex-1 px-3 py-1.5 rounded-full bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50 disabled:opacity-50"
            onKeyDown={e => { if (e.key === 'Enter' && clarAnswer.trim()) handleClarSubmit(); }}
          />
          <button
            onClick={handleClarSubmit}
            disabled={!clarAnswer.trim() || isLoading}
            className="px-3.5 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors flex-shrink-0"
          >
            Send
          </button>
        </div>
        <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
      </div>
    );
  }

  if (interruptType === 'plan_approval') {
    return (
      <div className="px-3 pb-2 space-y-2">
        {!editMode ? (
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-xs text-slate-500 mr-1">Plan ready —</span>
            <button
              onClick={() => { const msg = inputValue?.trim(); if (msg) setInputValue(''); onSubmit({ action: 'approve', ...(msg && { message: msg }) }); }}
              disabled={isLoading}
              className="px-3.5 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors"
            >
              Approve
            </button>
            <button
              onClick={() => setEditMode(true)}
              disabled={isLoading}
              className="px-3.5 py-1.5 rounded-full border border-white/20 hover:border-white/40 disabled:opacity-40 text-sm text-slate-300 font-medium transition-colors"
            >
              Request changes
            </button>
          </div>
        ) : (
          <div className="flex items-center gap-2">
            <input
              type="text"
              value={editComment}
              onChange={e => setEditComment(e.target.value)}
              placeholder="What should be changed?"
              autoFocus
              className="flex-1 px-3 py-1.5 rounded-full bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50"
              onKeyDown={e => {
                if (e.key === 'Enter' && editComment.trim()) onSubmit({ action: 'edit', comment: editComment });
                if (e.key === 'Escape') setEditMode(false);
              }}
            />
            <button
              onClick={() => onSubmit({ action: 'edit', comment: editComment })}
              disabled={!editComment.trim() || isLoading}
              className="px-3.5 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors flex-shrink-0"
            >
              Send
            </button>
            <button
              onClick={() => setEditMode(false)}
              className="text-slate-500 hover:text-slate-300 text-sm transition-colors flex-shrink-0"
            >
              Cancel
            </button>
          </div>
        )}
      </div>
    );
  }

  if (interruptType === 'plan_preview') {
    const markdown = interruptCardMarkdown(interruptPayload);
    return (
      <div className="px-3 pb-2 space-y-2">
        {markdown && (
          <div className="max-h-64 overflow-y-auto rounded-lg border border-white/10 bg-[#0F1016] p-3">
            <MarkdownRenderer content={markdown} className="chat-ai-markdown" />
          </div>
        )}
        <div className="flex items-center gap-2 flex-wrap">
          <span className="text-xs text-slate-500 mr-1">Plan ready —</span>
          <button
            onClick={() => { const msg = inputValue?.trim(); if (msg) setInputValue(''); onSubmit({ action: 'approve', ...(msg && { message: msg }) }); }}
            disabled={isLoading}
            className="px-3.5 py-1.5 rounded-full bg-violet-600 hover:bg-violet-500 disabled:opacity-40 text-sm text-white font-medium transition-colors"
          >
            Approve
          </button>
        </div>
      </div>
    );
  }

  // Simple clarification (new endpoint): single question, user answers in main input
  const clarificationQuestion =
    interruptPayload?.question ||
    (interruptPayload?.questions?.length === 1 && interruptPayload.questions[0].question_text) ||
    null;
  const isSimpleClarification = (interruptType === 'clarification' || interruptType === 'grounding_empty') && clarificationQuestion;

  if (isSimpleClarification) {
    return (
      <div className="px-3 pb-2 space-y-1.5">
        <p className="text-xs text-slate-300 leading-snug">{clarificationQuestion}</p>
        <p className="text-[11px] text-slate-500 italic">Type your answer in the chat box below and hit Send.</p>
        <p className="text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
      </div>
    );
  }

  // Structured clarification questions (old planner format)
  const questions = interruptPayload?.questions ?? [];
  const hasPlannerQuestions = questions.length > 0;
  const allAnswersDone = questions.every((q) => {
    const value = answersByQuestionId[q.question_id];
    if (q.question_type === 'multi_choice') return Array.isArray(value) && value.length > 0;
    return String(value ?? '').trim().length > 0;
  });

  React.useEffect(() => {
    if (interruptType !== 'clarification') return;
    const answers = questions.map(q => ({
      question_id: q.question_id,
      question_text: q.question_text,
      answer: answersByQuestionId[q.question_id] ?? (q.question_type === 'multi_choice' ? [] : ''),
    }));
    onStateChange?.({
      canSubmit: allAnswersDone,
      resumeValue: { answers },
    });
  }, [interruptType, questions, answersByQuestionId, allAnswersDone, onStateChange]);

  return (
    <div className="px-3 pb-2 space-y-2.5">
      {questions.map(q => (
        <div key={q.question_id}>
          <p className="text-xs text-slate-400 mb-1.5 leading-snug">{q.question_text}</p>

          {q.question_type === 'single_choice' && (
            <div className="flex flex-wrap gap-1.5">
              {(q.options ?? []).map(opt => (
                <button
                  key={opt}
                  onClick={() => setAnswer(q.question_id, opt)}
                  disabled={isLoading}
                  className={`px-3 py-1 rounded-full border text-sm transition-colors ${
                    answersByQuestionId[q.question_id] === opt
                      ? 'border-violet-500 bg-violet-500/20 text-violet-300'
                      : 'border-white/20 bg-[#26272B] hover:border-violet-500/60 hover:bg-violet-500/10 text-slate-200'
                  } disabled:opacity-40`}
                >
                  {opt}
                </button>
              ))}
            </div>
          )}

          {q.question_type === 'multi_choice' && (
            <div className="flex flex-wrap gap-1.5">
              {(q.options ?? []).map(opt => {
                const selected = (answersByQuestionId[q.question_id] ?? []).includes(opt);
                return (
                  <button
                    key={opt}
                    onClick={() => toggleMulti(q.question_id, opt)}
                    disabled={isLoading}
                    className={`px-3 py-1 rounded-full border text-sm transition-colors ${
                      selected
                        ? 'border-violet-500 bg-violet-500/20 text-violet-300'
                        : 'border-white/20 bg-[#26272B] hover:border-violet-500/40 text-slate-200'
                    }`}
                  >
                    {opt}
                  </button>
                );
              })}
            </div>
          )}

          {q.question_type === 'free_text' && (
            <input
              type="text"
              value={answersByQuestionId[q.question_id] ?? ''}
              onChange={(e) => setAnswer(q.question_id, e.target.value)}
              disabled={isLoading}
              placeholder="Type your answer..."
              className="w-full px-3 py-2 rounded-lg bg-[#26272B] border border-white/10 text-sm text-slate-200 placeholder-slate-500 focus:outline-none focus:border-violet-500/50 disabled:opacity-50"
            />
          )}
        </div>
      ))}

      {hasPlannerQuestions && (
        <p className="text-[11px] text-slate-500 italic">
          Use the Send button to continue after all answers are selected.
        </p>
      )}
    </div>
  );
};

// ── Chart type toggle with jelly animated sliding pill ───────────────────────

const CHART_PILL_TYPES = ['line', 'bar', 'pie', 'area', 'table'];
const CHART_PILL_ICONS = { line: TrendingUp, bar: BarChart3, pie: PieChart, area: Activity, table: Table };

const CHART_PILL_JELLY_CSS = `
@keyframes chartPillJelly {
  0%   { transform: scaleX(1.22) scaleY(0.82); }
  35%  { transform: scaleX(0.80) scaleY(1.25); }
  55%  { transform: scaleX(1.14) scaleY(0.86); }
  72%  { transform: scaleX(0.92) scaleY(1.08); }
  86%  { transform: scaleX(1.04) scaleY(0.96); }
  100% { transform: scaleX(1)    scaleY(1);    }
}
`;

function ChartTypePill({ activeType, messageId, onTypeChange, getIconSrc }) {
  const buttonRefs = useRef({});
  const pillRef = useRef(null);
  const isFirstRender = useRef(true);

  useLayoutEffect(() => {
    const type = (activeType || '').toLowerCase();
    const btn = buttonRefs.current[type];
    const pill = pillRef.current;
    if (!btn || !pill) return;

    if (isFirstRender.current) {
      // Snap to position immediately on first mount — no animation
      pill.style.transition = 'none';
      pill.style.left = `${btn.offsetLeft}px`;
      pill.style.width = `${btn.offsetWidth}px`;
      isFirstRender.current = false;
      return;
    }

    // Slide with spring easing
    pill.style.transition = 'left 0.32s cubic-bezier(0.34,1.56,0.64,1), width 0.22s ease-out';
    pill.style.left = `${btn.offsetLeft}px`;
    pill.style.width = `${btn.offsetWidth}px`;

    // Re-trigger jelly keyframe (reset trick: clear then re-assign)
    pill.style.animation = 'none';
    pill.offsetHeight; // force reflow so the browser registers the reset
    pill.style.animation = 'chartPillJelly 0.55s ease-out forwards';
  }, [activeType]);

  return (
    <>
      <style>{CHART_PILL_JELLY_CSS}</style>
      <div className="relative inline-flex items-center gap-1 rounded-2xl border border-[#383838] bg-[#26272B] p-1">
        {/* Pill never unmounts — position & animation driven by DOM ref */}
        <div
          ref={pillRef}
          className="absolute top-1 bottom-1 rounded-xl bg-violet-500 pointer-events-none"
        />
        {CHART_PILL_TYPES.map((type) => {
          const isActive = (activeType || '').toLowerCase() === type;
          const iconSrc = getIconSrc(type);
          const Icon = CHART_PILL_ICONS[type];
          return (
            <button
              key={type}
              ref={(el) => { buttonRefs.current[type] = el; }}
              onClick={() => onTypeChange(messageId, type)}
              title={type}
              className={`relative z-10 px-2.5 py-1 text-[11px] rounded-xl transition-colors ${
                isActive ? 'text-white' : 'text-slate-300 hover:bg-white/10'
              }`}
            >
              {iconSrc ? (
                <img src={iconSrc} alt={`${type} chart`} className="w-3.5 h-3.5 object-contain" />
              ) : (
                <Icon className="w-3.5 h-3.5" />
              )}
            </button>
          );
        })}
      </div>
    </>
  );
}

// ──────────────────────────────────────────────────────────────────────────────

// Stable reference so non-active rows never see a new phaseGroups identity.
const EMPTY_PHASE_GROUPS = [];

function resolveMessageConnectionName(message, connectionNameById, fallbackConnectionId) {
  const rawId = message?.connectionId ?? message?.connection_id ?? fallbackConnectionId;
  if (rawId == null || rawId === '') return null;
  const mapped = connectionNameById?.[String(rawId)];
  if (mapped) return mapped;
  return null;
}

function AnswerDbInfo({ connectionName }) {
  const [open, setOpen] = React.useState(false);
  const wrapRef = React.useRef(null);

  React.useEffect(() => {
    if (!open) return undefined;
    const onDoc = (event) => {
      if (!wrapRef.current?.contains(event.target)) setOpen(false);
    };
    document.addEventListener('mousedown', onDoc);
    document.addEventListener('touchstart', onDoc);
    return () => {
      document.removeEventListener('mousedown', onDoc);
      document.removeEventListener('touchstart', onDoc);
    };
  }, [open]);

  if (!connectionName) return null;

  return (
    <div
      className="relative inline-flex items-center leading-none"
      ref={wrapRef}
      onMouseEnter={() => setOpen(true)}
      onMouseLeave={() => setOpen(false)}
    >
      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        className="inline-flex items-center justify-center leading-none hover:text-slate-200 transition-colors"
        aria-label="Database used"
        aria-expanded={open}
      >
        <Info className="w-4 h-4 block shrink-0" aria-hidden="true" />
      </button>
      {open && (
        <div className="absolute right-0 bottom-full mb-1.5 z-40 rounded-md border border-white/10 bg-[#10131d] px-2.5 py-1.5 text-[12px] leading-4 text-slate-200 shadow-lg whitespace-nowrap pointer-events-none">
          Connection Source : {connectionName}
        </div>
      )}
    </div>
  );
}

function isFeedbackEligible(message) {
  if (message.type !== 'bot') return false;
  if (message.isClarification) return false;
  if (message.interruptType === 'clarification') return false;
  if (Array.isArray(message.clarificationOptions) && message.clarificationOptions.length > 0) {
    return false;
  }
  const text = (message.content || '').trim();
  if (text.startsWith('Error:') || text.startsWith('No response from the server')) return false;
  return true;
}

const ChatMessageRow = React.memo(function ChatMessageRow({
  message,
  isLastBotMessage,
  isActiveInterruptMessage,
  phaseGroups,
  isPipelineOpen,
  pipelineDuration,
  feedbackStatus,
  resolvedChartType,
  isMetricType,
  activeInlineFilterMessageId,
  activeChartMoreMenuMessageId,
  isDownloadingPdf,
  canGiveFeedback,
  effectiveConnectionId,
  sessionConnectionId,
  connectionNameById,
  connectionType = null,
  isSavingChart,
  activeInterrupt,
  isLoading,
  // stable setState setters
  setIsPipelineOpen,
  setPhaseGroups,
  setActiveInlineFilterMessageId,
  setActiveChartMoreMenuMessageId,
  setExpandedChartMessage,
  setExpandedChartShowFilterControl,
  // stable proxied handlers
  handlers,
  copiedMsgId,
  connections,
  // PDF drawer
  onOpenPdf = null,
}) {
  const isLoadingFeedback = feedbackStatus === 'loading';
  const resolvedFeedbackType =
    feedbackStatus === 'satisfied' || feedbackStatus === 'not_satisfied'
      ? feedbackStatus
      : (message.feedback?.feedback_type === 'satisfied' || message.feedback?.feedback_type === 'not_satisfied'
          ? message.feedback.feedback_type
          : null);
  const feedbackCommentText =
    typeof message.feedback?.comment === 'string' && message.feedback.comment.trim()
      ? message.feedback.comment.trim()
      : null;
  // Local open/close state for the historical steps accordion (loaded from DB)
  const [isHistoricalPipelineOpen, setIsHistoricalPipelineOpen] = React.useState(false);
  const [historicalStepGroups, setHistoricalStepGroups] = React.useState(
    () => Array.isArray(message.stepsLog) ? message.stepsLog : []
  );
  const rowChartData = useMemo(
    () => message.chartData ? { ...message.chartData, type: resolvedChartType } : null,
    [message.chartData, resolvedChartType]
  );
  const isTableType = String(resolvedChartType || '').toLowerCase() === 'table';
  const hasResultRows = Array.isArray(message.chartData?.data) && message.chartData.data.length > 0;
  const payloadType = message.interruptPayload?.type || message.plannerPayload?.type;
  const isPlanClarification = message.interruptType === 'plan_clarification'
    || payloadType === 'plan_clarification'
    || (isActiveInterruptMessage && activeInterrupt?.interruptType === 'plan_clarification');
  // plan_clarification question is shown in the purple card markdown — hide bubble text
  // (covers live stream, history hydrate, and DB rows that still store question in content).
  const isDocumentElaborating = Boolean(message.documentElaborating);
  const captionText = isPlanClarification || isDocumentElaborating
    ? ''
    : ((message.content && String(message.content).trim())
      || (message.type === 'bot' && hasResultRows ? FALLBACK_CAPTION : ''));
  // Keep full caption for Elaborate prior_answer / source parsing; show body without Sources.
  const displayCaptionText = captionText ? stripDocumentAnswerSources(captionText) : '';
  const documentSourceEntries = React.useMemo(() => {
    const entries = extractDocumentSourceEntries(message);
    // Normalize once, here: `index` is the 1-based Sources position, which is
    // exactly what an inline `[PDF + N]` marker refers to. Everything that
    // renders or navigates a citation reads this normalized list.
    return {
      ...entries,
      citations: normalizeCitations(entries.citations, {
        connectionId: message.connectionId ?? sessionConnectionId ?? effectiveConnectionId,
      }),
    };
  }, [
    message.content,
    message.answer,
    message.citations,
    message.table_cell_citations,
    message.connectionId,
    sessionConnectionId,
    effectiveConnectionId,
  ]);

  // ── Blob-cache warming ─────────────────────────────────────────────────────
  // The document blob is large (a 500-page PDF is tens of MB), so it is
  // downloaded on *intent* -- when the user points at a citation or opens
  // the sources list -- rather than eagerly when the message renders.
  //
  // Warming on render meant every rendered document-answer bubble pulled
  // the whole file, whether or not the user ever clicked a citation, and
  // re-pulled it whenever the bubble re-rendered.
  const citationConnectionIds = (documentSourceEntries.citations || [])
    .map((c) => c?.connection_id || c?.connectionId)
    .filter(Boolean);
  const connectionIdForCitations =
    citationConnectionIds[0] ?? message.connectionId ?? sessionConnectionId ?? effectiveConnectionId;

  const warmDocumentBlob = React.useCallback(() => {
    const id = connectionIdForCitations;
    if (!id) return;
    if (getCachedDocumentPdfBlob(id)) return;
    fetchDocumentPdfBlob(id).catch(() => {
      // Swallow — the drawer surfaces its own error if the fetch genuinely fails.
    });
  }, [connectionIdForCitations]);

  const showDocumentSourcesButton = message.type === 'bot'
    && !message.documentStreaming
    && !isDocumentElaborating
    && documentMessageHasSources(message);

  React.useEffect(() => {
    if (!showDocumentSourcesButton) return undefined;
    // Warm on intent only: the sources list is the one surface where the
    // user is about to pick a document.
    const onIntent = () => warmDocumentBlob();
    window.addEventListener('pointerdown', onIntent, { once: true, capture: true });
    return () => window.removeEventListener('pointerdown', onIntent, { capture: true });
  }, [showDocumentSourcesButton, warmDocumentBlob]);

  const [documentSourcesOpen, setDocumentSourcesOpen] = React.useState(false);
  // The hover popover that replaced the row of source chips. It opens at the
  // pointer, so the list appears where the reader is looking.
  const [sourcesPopoverOpen, setSourcesPopoverOpen] = React.useState(false);
  const sourcesButtonRef = React.useRef(null);
  // Where the pointer was when it entered the button. The popover opens
  // there, so it appears under the cursor rather than in the middle of the
  // screen. A ref, not state: it changes on every mouse move and must not
  // re-render the message list.
  const sourcesPointerRef = React.useRef(null);
  // The hide is deferred so the pointer can travel from the button into the
  // panel. Without this the panel closed the moment the pointer left the
  // button, and its rows could never be clicked.
  const sourcesHideTimerRef = React.useRef(null);
  const showSourcesPopover = React.useCallback(() => {
    if (sourcesHideTimerRef.current) {
      clearTimeout(sourcesHideTimerRef.current);
      sourcesHideTimerRef.current = null;
    }
    setSourcesPopoverOpen(true);
  }, []);
  const hideSourcesPopover = React.useCallback(() => {
    if (sourcesHideTimerRef.current) {
      clearTimeout(sourcesHideTimerRef.current);
      sourcesHideTimerRef.current = null;
    }
    setSourcesPopoverOpen(false);
  }, []);
  const scheduleHideSourcesPopover = React.useCallback(() => {
    if (sourcesHideTimerRef.current) clearTimeout(sourcesHideTimerRef.current);
    sourcesHideTimerRef.current = setTimeout(() => {
      sourcesHideTimerRef.current = null;
      setSourcesPopoverOpen(false);
    }, 220);
  }, []);
  React.useEffect(() => () => {
    if (sourcesHideTimerRef.current) clearTimeout(sourcesHideTimerRef.current);
  }, []);
  // ── The bubble's one citation-navigation handler ──────────────────────────
  // Inline pill, compact source chip, Sources modal row and the hover popover's
  // "open in side panel" all call this. It fills in the document this bubble
  // belongs to when the citation does not name one, so every surface lands on
  // the same document, page and highlighted passage. `openCitation` above the
  // message list does the actual drawer update.
  const messageFallbackConnectionId = message.connectionId || sessionConnectionId || effectiveConnectionId;
  const openCitationForMessage = React.useCallback(
    (citation) => {
      if (!onOpenPdf) return;
      onOpenPdf(
        { ...citation, connection_id: citation?.connection_id || messageFallbackConnectionId },
        messageFallbackConnectionId,
      );
    },
    [onOpenPdf, messageFallbackConnectionId],
  );
  // The figures (diagrams, architecture pictures) that belong with this
  // answer. A live answer has them under `message.figures`; a reloaded one
  // has them restored from the persisted engine blocks.
  const documentFigures = React.useMemo(
    () => normalizeFigures(message.figures, { connectionId: messageFallbackConnectionId }),
    [message.figures, messageFallbackConnectionId],
  );
  // Opening a figure lands on the page the figure sits on, so the reader sees
  // the picture in the document rather than a crop of it.
  const openFigureInPdf = React.useCallback(
    (figure) => {
      if (!onOpenPdf) return;
      const connectionId = figure?.connection_id || messageFallbackConnectionId;
      if (!connectionId) return;
      const page = Number(figure?.page_start);
      onOpenPdf(
        {
          connection_id: connectionId,
          // The ingest job of the document the figure came from. A connection
          // can hold several documents, and the drawer must fetch the file
          // this figure belongs to.
          job_id: figure?.job_id || null,
          filename: figure?.filename || 'Document',
          page_start: Number.isFinite(page) ? page : null,
          page_end: figure?.page_end ?? null,
          heading: figure?.heading || '',
        },
        connectionId,
      );
    },
    [onOpenPdf, messageFallbackConnectionId],
  );
  const showDocumentElaborate = shouldShowDocumentElaborate(message, {
    connections,
    connectionId: message.connectionId ?? sessionConnectionId ?? effectiveConnectionId,
  });
  const hasBubbleBody = Boolean(
    displayCaptionText
    || isDocumentElaborating
    || message.claimVerification
    || message.chartSummary
    || message.chartData
    || (message.intent === 'learning')
    || (Array.isArray(message.followUps) && message.followUps.length > 0)
    || (Array.isArray(message.clarificationOptions) && message.clarificationOptions.length > 0)
    || showDocumentSourcesButton
  );
  const answerConnectionName = message.type === 'bot'
    ? resolveMessageConnectionName(
        message,
        connectionNameById,
        message.connectionId ?? sessionConnectionId ?? effectiveConnectionId
      )
    : null;
  const showAnswerDbInfo = Boolean(
    answerConnectionName
    && canGiveFeedback
    && isFeedbackEligible(message)
  );
  const showChartCanvas = Boolean(message.chartData) && !isMetricType && !isTableType;
  // Lazy-mount the chart only once its row is actually scrolled into view. Loading a page
  // of older messages otherwise mounts every ChartRenderer (a full Recharts tree) on it
  // synchronously in one commit — blocks the main thread long enough that scroll input
  // stops responding, and mid-mount you see Recharts' unstyled/partially-laid-out points
  // before layout settles.
  const chartContainerRef = React.useRef(null);
  const [isChartInView, setIsChartInView] = React.useState(false);
  React.useEffect(() => {
    if (isChartInView || !rowChartData) return;
    const el = chartContainerRef.current;
    if (!el) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting) {
          // Interruptible — lets React yield to a pending scroll/paint instead of
          // blocking on mounting the chart if the observer fires mid-scroll-gesture.
          startTransition(() => setIsChartInView(true));
          observer.disconnect();
        }
      },
      { rootMargin: '1500px 0px' }
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, [isChartInView, rowChartData]);
  const handleFilterControlClose = useCallback(
    () => setActiveInlineFilterMessageId(null),
    [setActiveInlineFilterMessageId]
  );


  return (
    <React.Fragment>
      <div
        id={`chat-message-${message.id}`}
        className={`flex ${message.type === 'user' ? 'justify-end' : 'justify-start'}`}
      >
        <div className={`flex items-start space-x-2 sm:space-x-3 max-w-[92%] w-auto ${message.type === 'user' ? 'flex-row-reverse space-x-reverse' : ''}`}>
          {message.type !== 'user' && (
            <div className="w-[38px] h-[38px] rounded-full flex items-center justify-center flex-shrink-0 overflow-hidden bg-[#1b2231]">
              <img src={allySvg} className="w-5 h-5" alt="AI Assistant" />
            </div>
          )}

          <div className="flex flex-col gap-1.5 max-w-full min-w-0">
            {isLastBotMessage && (
              <div className="rounded-2xl border border-white/10 bg-[#15161A] overflow-hidden w-full max-w-[95%]">
                <button
                  onClick={() => setIsPipelineOpen(prev => !prev)}
                  className="flex items-center gap-2 px-4 py-3 w-full text-left hover:bg-white/5 transition-colors"
                >
                  <span className="text-[15px] font-medium text-[#F9FAFB]">
                    {pipelineDuration != null ? `Thought for ${pipelineDuration} seconds` : 'Thought process'}
                  </span>
                  <ChevronDown
                    className={`w-4 h-4 text-[#9CA3AF] transition-transform duration-200 ml-auto ${isPipelineOpen ? 'rotate-180' : ''}`}
                  />
                </button>
                {isPipelineOpen && (
                  <div className="px-3 pb-3 pt-2 flex flex-col gap-2">
                    <ActivityTimeline
                      groups={phaseGroups}
                      isLive={false}
                      connectionType={connectionType}
                      collapsed={false}
                      onToggleStep={(stepId) => setPhaseGroups(prev => toggleStep(prev, stepId))}
                      onToggleGroup={(phaseKey) => setPhaseGroups(prev => toggleGroup(prev, phaseKey))}
                    />
                  </div>
                )}
              </div>
            )}

            {!isLastBotMessage && message.type === 'bot' && historicalStepGroups.length > 0 && (
              <div className="rounded-2xl border border-white/10 bg-[#15161A] overflow-hidden w-full max-w-[95%]">
                <button
                  onClick={() => setIsHistoricalPipelineOpen(prev => !prev)}
                  className="flex items-center gap-2 px-4 py-3 w-full text-left hover:bg-white/5 transition-colors"
                >
                  <span className="text-[15px] font-medium text-[#F9FAFB]">Thought process</span>
                  <ChevronDown
                    className={`w-4 h-4 text-[#9CA3AF] transition-transform duration-200 ml-auto ${isHistoricalPipelineOpen ? 'rotate-180' : ''}`}
                  />
                </button>
                {isHistoricalPipelineOpen && (
                  <div className="px-3 pb-3 pt-2 flex flex-col gap-2">
                    <ActivityTimeline
                      groups={historicalStepGroups}
                      isLive={false}
                      connectionType={connectionType}
                      collapsed={false}
                      onToggleStep={(stepId) => setHistoricalStepGroups(prev => toggleStep(prev, stepId))}
                      onToggleGroup={(phaseKey) => setHistoricalStepGroups(prev => toggleGroup(prev, phaseKey))}
                    />
                  </div>
                )}
              </div>
            )}

            {message.type === 'bot' && message.originalSql && (
              <QueryPreviewPanel
                sqlQuery={message.originalSql}
                connectionType={connectionType || message.connectionType}
                mongoCollection={message.mongoCollection}
              />
            )}

            {(message.type === 'user' || hasBubbleBody) && (
            <div className={`rounded-[16px] p-2 sm:p-3 md:p-4 max-w-full border ${message.type === 'user'
              ? 'bg-[#26272B] border-white/10 text-slate-100'
              : 'bg-[#1E1F24] border-white/10 text-slate-100'
              }`}>
              {message.type === 'bot' && message.claimVerification && !message.chartData && (
                <div className="mb-1.5 flex justify-end">
                  <ClaimVerificationPanel claimVerification={message.claimVerification} />
                </div>
              )}

              {message.type === 'bot' && message.chartData && (
              <div className={captionText || message.chartSummary ? 'mb-3' : ''}>
                {!isMetricType && (
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <ChartTypePill
                      activeType={resolvedChartType}
                      messageId={message.id}
                      onTypeChange={handlers.handleChartTypeChange}
                      getIconSrc={getChartTypeAssetSrc}
                    />
                    {message.claimVerification && (
                      <ClaimVerificationPanel claimVerification={message.claimVerification} />
                    )}
                  </div>
                )}
                {isMetricType && message.claimVerification && (
                  <div className="mb-2 flex justify-end">
                    <ClaimVerificationPanel claimVerification={message.claimVerification} />
                  </div>
                )}

                <div className={isMetricType ? 'max-w-[300px]' : ''}>
                <div className="rounded-2xl border border-[#383838] bg-[#25262A] overflow-hidden">
                  {(message.chartData.title || showChartCanvas) && (
                    <div className="h-11 px-3 flex items-center justify-between">
                      <span className="text-[15px] text-[#FFFFFF] font-medium truncate">
                        {message.chartData.title || message.prompt || 'Results'}
                      </span>
                      <div className="flex items-center gap-1">
                        <button
                          onClick={() => handlers.handleDownloadMessagePdf(message)}
                          className="w-8 h-8 inline-flex items-center justify-center rounded-md text-slate-400 hover:text-slate-200 hover:bg-white/5 transition-colors"
                          title="Download PDF"
                          aria-label="Download PDF"
                          disabled={!!isDownloadingPdf}
                        >
                          {isDownloadingPdf ? (
                            <Loader2 className="w-4 h-4 animate-spin" />
                          ) : (
                            <Download className="w-4 h-4" />
                          )}
                        </button>
                        {Array.isArray(message.chartData.available_filters) && message.chartData.available_filters.some(f => f && (f.type === 'category' || f.type === 'month')) && (
                          <button
                            type="button"
                            onClick={() => setActiveInlineFilterMessageId((prev) => prev === message.id ? null : message.id)}
                            className={`w-8 h-8 inline-flex items-center justify-center rounded-md transition-colors ${activeInlineFilterMessageId === message.id ? 'text-[#7B61FF] bg-[#7B61FF]/10' : 'text-slate-400 hover:text-slate-200 hover:bg-white/5'}`}
                            title="Filter"
                            aria-label="Filter"
                          >
                            <Sliders className="w-4 h-4" />
                          </button>
                        )}
                        <button
                          onClick={() => {
                            setExpandedChartMessage(message);
                            setExpandedChartShowFilterControl(false);
                          }}
                          className="w-8 h-8 inline-flex items-center justify-center rounded-md text-slate-400 hover:text-slate-200 hover:bg-white/5 transition-colors"
                          title="Expand chart"
                          aria-label="Expand chart"
                        >
                          <Expand className="w-4 h-4" />
                        </button>
                        <div className="relative chart-more-menu-container">
                          <button
                            type="button"
                            onClick={() => setActiveChartMoreMenuMessageId((prev) => prev === message.id ? null : message.id)}
                            className={`w-8 h-8 inline-flex items-center justify-center rounded-md transition-colors ${activeChartMoreMenuMessageId === message.id ? 'text-[#7B61FF] bg-[#7B61FF]/10' : 'text-slate-400 hover:text-slate-200 hover:bg-white/5'}`}
                            title="Add chart"
                            aria-label="Add chart"
                          >
                            <Plus className="w-4 h-4" />
                          </button>
                          {activeChartMoreMenuMessageId === message.id && (
                            <div className="absolute right-0 top-full mt-1 w-44 rounded-lg border border-white/10 bg-[#10131d] shadow-xl z-30 overflow-hidden">
                              <button
                                type="button"
                                onClick={() => {
                                  handlers.handleSaveChart({ ...message.chartData, chart_type: resolvedChartType, type: resolvedChartType }, 'dashboard');
                                  setActiveChartMoreMenuMessageId(null);
                                }}
                                className="w-full text-left px-3 py-2 text-xs text-slate-200 hover:bg-white/5 transition-colors"
                              >
                                Add to dashboard
                              </button>
                              {!isMetricType && (
                                <button
                                  type="button"
                                  onClick={() => {
                                    handlers.handleSaveChart({ ...message.chartData, chart_type: resolvedChartType, type: resolvedChartType }, 'report');
                                    setActiveChartMoreMenuMessageId(null);
                                  }}
                                  className="w-full text-left px-3 py-2 text-xs text-slate-200 hover:bg-white/5 transition-colors"
                                >
                                  Add to report
                                </button>
                              )}
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  )}

                  <div
                    ref={chartContainerRef}
                    className={`w-full chart-container${isMetricType || isTableType ? '' : ' p-3'}`}
                    style={{
                      maxWidth: '100%',
                      ...(showChartCanvas ? { minHeight: '320px' } : {})
                    }}
                  >
                    <div className={`${isMetricType || isTableType ? 'py-2' : 'rounded-xl border border-white/10 p-2 bg-gradient-to-b from-grey-400 to-grey-800 min-h-[300px]'}`}>
                      {isChartInView ? (
                        <ChartRenderer
                          chartData={rowChartData}
                          useExternalChatContainer={true}
                          widgetId={message.id}
                          onChartTypeChange={null}
                          onAxisLabelChange={handlers.handleChartAxesChange}
                          onSaveChart={null}
                          connectionId={effectiveConnectionId}
                          tableName={message.chartData.table_name || 'Metric Query'}
                          prompt={message.prompt || message.content}
                          isSaving={isSavingChart}
                          showFilterControlInExternal={activeInlineFilterMessageId === message.id}
                          onFilterControlClose={handleFilterControlClose}
                        />
                      ) : (
                        <div className={`w-full ${isMetricType ? 'h-[80px]' : isTableType ? 'h-[220px]' : 'h-[300px]'} rounded-xl bg-white/5 animate-pulse`} />
                      )}
                    </div>
                  </div>
                </div>
                </div>
              </div>
              )}

              {isDocumentElaborating ? (
                <div className="flex items-center gap-2 py-2 text-[14px] text-slate-400">
                  <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                  <span>Elaborating…</span>
                </div>
              ) : null}

              {(displayCaptionText || (captionText && message.documentStreaming)) && (
                <div className="text-[15px] font-medium">
                  {message.type === 'bot' ? (
                    <div
                      style={{
                        fontFamily: "'Inter Tight', sans-serif",
                        fontWeight: 500,
                        letterSpacing: '0',
                        verticalAlign: 'middle',
                        color: '#F3F4F6',
                      }}
                    >
                      <MarkdownRenderer
                        content={
                          message.documentStreaming
                            ? stripDocumentAnswerSources(captionText)
                            : displayCaptionText
                        }
                        className="chat-ai-markdown"
                        citations={documentSourceEntries.citations}
                        onOpenPdf={onOpenPdf ? openCitationForMessage : null}
                      />
                      {message.documentStreaming ? (
                        <span
                          className="inline-block w-[2px] h-[1em] ml-0.5 align-[-0.15em] bg-[#F9FAFB] animate-pulse"
                          aria-hidden="true"
                        />
                      ) : null}
                    </div>
                  ) : (
                    <div className="whitespace-pre-wrap">{captionText}</div>
                  )}
                </div>
              )}

              {/* The pictures that belong with this answer.
                  A reader who asked to *see* a diagram and got prose back
                  has been given a dead end. The figure is rendered as a
                  sibling of the markdown, not as markdown image syntax:
                  `react-markdown` blocks `data:` and `blob:` URLs, and the
                  PNG is fetched with the bearer token. */}
              {message.type === 'bot' && !message.documentStreaming && documentFigures.length ? (
                <DocumentFigures
                  figures={documentFigures}
                  onOpenPdf={onOpenPdf ? openFigureInPdf : null}
                />
              ) : null}

              {(showDocumentElaborate || showDocumentSourcesButton) ? (
                <div className="mt-3 border-t border-white/10 pt-2.5 flex flex-col gap-2.5">
                  <div className="flex flex-wrap items-center gap-2">
                    {/* The sources entry point.
                        The row of chips that used to sit here repeated the
                        document name next to every page, pushed the answer
                        down, and said exactly what the Sources list says.
                        Hovering this button opens the same list at the
                        pointer; clicking a row in it opens that passage. */}
                    {showDocumentSourcesButton ? (
                      <button
                        ref={sourcesButtonRef}
                        type="button"
                        aria-haspopup="menu"
                        aria-expanded={sourcesPopoverOpen}
                        onClick={(e) => {
                          // The list is a hover panel, not a modal. A click
                          // toggles it for readers who never use the mouse
                          // (and for touch, where there is no hover at all);
                          // the modal is one click away through
                          // "See all sources".
                          e.preventDefault();
                          if (sourcesPopoverOpen) hideSourcesPopover();
                          else showSourcesPopover();
                        }}
                        onMouseEnter={(e) => {
                          // Remember where the pointer is so the popover
                          // opens there rather than in the middle of the
                          // screen.
                          sourcesPointerRef.current = { x: e.clientX, y: e.clientY };
                          showSourcesPopover();
                        }}
                        onMouseMove={(e) => {
                          sourcesPointerRef.current = { x: e.clientX, y: e.clientY };
                        }}
                        // The leave is deferred: the pointer needs to be
                        // able to travel from the button into the panel
                        // without the panel vanishing on the way. The panel
                        // cancels the timer when the pointer arrives.
                        onMouseLeave={scheduleHideSourcesPopover}
                        onFocus={showSourcesPopover}
                        onBlur={scheduleHideSourcesPopover}
                        className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-white/15 bg-white/[0.04] text-[12px] leading-4 text-slate-300 hover:bg-white/[0.08] hover:text-white transition-colors"
                      >
                        <FileText className="w-3 h-3 text-[#C4B5FD]" aria-hidden="true" />
                        Sources
                        <span className="text-slate-500" aria-hidden="true">·</span>
                        <span className="text-slate-400 font-mono">
                          {documentSourceEntries.citations.length || (documentSourceEntries.sources.length + documentSourceEntries.tableCells.length)}
                        </span>
                      </button>
                    ) : null}
                    {showDocumentElaborate ? (
                      <button
                        type="button"
                        disabled={isLoading}
                        onClick={() => handlers.handleSendMessage(
                          DOCUMENT_ELABORATE_USER_TEXT,
                          {
                            documentDetailLevel: 'elaborate',
                            documentQuery: message.documentQuery || message.prompt,
                            markElaboratedMessageId: message.id,
                            priorDocumentAnswer: stripDocumentAnswerForElaborate(
                              captionText || message.content || '',
                            ),
                            priorDocumentChunkIds: Array.isArray(message.chunk_ids)
                              ? message.chunk_ids
                              : null,
                          },
                        )}
                        className={`px-2.5 py-1 rounded-full border text-[12px] leading-4 transition-colors ${
                          isLoading
                            ? 'border-white/10 bg-white/3 text-slate-500 cursor-not-allowed'
                            : 'border-[#8E51FF]/40 bg-[#8E51FF]/10 text-[#C4B5FD] hover:bg-[#8E51FF]/20'
                        }`}
                      >
                        Elaborate
                      </button>
                    ) : null}
                  </div>
                </div>
              ) : null}

              <DocumentSourcesModal
                open={documentSourcesOpen}
                onClose={() => setDocumentSourcesOpen(false)}
                sources={documentSourceEntries.sources}
                tableCells={documentSourceEntries.tableCells}
                citations={documentSourceEntries.citations}
                connectionId={message.connectionId}
                onOpenCitation={onOpenPdf ? openCitationForMessage : null}
              />

              <DocumentSourcesPopover
                open={sourcesPopoverOpen}
                anchorRef={sourcesButtonRef}
                pointerRef={sourcesPointerRef}
                citations={documentSourceEntries.citations}
                tableCells={documentSourceEntries.tableCells}
                onOpenCitation={onOpenPdf ? openCitationForMessage : null}
                onClose={hideSourcesPopover}
                onCancelHide={showSourcesPopover}
                onScheduleHide={scheduleHideSourcesPopover}
                onSeeAll={() => setDocumentSourcesOpen(true)}
              />

              {message.type === 'bot' && message.abstained && !documentAnswerHasEmbeddedSources(captionText) ? (
                <p className="mt-2 text-[12px] text-amber-300/90">Not enough evidence in the document to answer confidently.</p>
              ) : null}

              {message.type === 'bot' && message.chartSummary && (
                <div className="mt-2 text-[14px] text-slate-300">
                  <MarkdownRenderer content={message.chartSummary} className="chat-ai-markdown" />
                </div>
              )}

              {message.type === 'bot' && message.intent === 'learning' && (
                <div className="mt-2 inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-semibold"
                  style={{ background: 'rgba(245,158,11,0.12)', color: '#FBBF24', border: '1px solid rgba(245,158,11,0.3)' }}>
                  <GraduationCap size={12} /> Pending review
                </div>
              )}

              {message.type === 'bot' && Array.isArray(message.followUps) && message.followUps.length > 0 && (
                <div className="mt-3 border-t border-white/10 pt-2.5">
                  <p className="mb-1.5 flex items-center gap-1.5 text-[11px] text-slate-400">
                    <Sparkles className="w-3 h-3 text-[#8E51FF]" aria-hidden="true" />
                    Ask a follow-up
                  </p>
                  <div className="flex flex-wrap gap-1.5">
                    {message.followUps.map((followUp, i) => (
                      <button
                        key={`${followUp.query}-${i}`}
                        type="button"
                        disabled={isLoading}
                        onClick={() => handlers.handleSendMessage(followUp.query)}
                        title={followUp.query}
                        className={`px-2.5 py-1 rounded-full border text-[12px] leading-4 transition-colors ${
                          isLoading
                            ? 'border-white/10 bg-white/3 text-slate-500 cursor-not-allowed'
                            : 'border-white/15 bg-white/4 text-slate-300 hover:bg-[#8E51FF]/10 hover:border-[#8E51FF]/40 hover:text-white'
                        }`}
                      >
                        {followUp.label}
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {message.type === 'bot' && Array.isArray(message.clarificationOptions) && message.clarificationOptions.length > 0 && (
                <div className="mt-3 flex flex-wrap gap-2">
                  {normalizeClarificationOptions(message.clarificationOptions).map((opt) => {
                    const isSelected = message.selectedClarification === opt.value;
                    const isLocked = Boolean(message.clarificationLocked || message.selectedClarification);
                    return (
                      <button
                        key={opt.optionId ?? opt.value}
                        type="button"
                        disabled={isLocked}
                        onClick={() => handlers.handleSendMessage(opt.value)}
                        className={`px-3 py-1.5 rounded-full border text-sm shadow-sm transition-colors ${
                          isSelected
                            ? 'border-white/30 bg-[#3A3B42] text-white'
                            : isLocked
                              ? 'border-white/10 bg-[#0f1420] text-slate-400 cursor-default'
                              : 'border-white/20 bg-[#0f1420] text-slate-200 hover:bg-[#1a2435] hover:border-white/30'
                        }`}
                      >
                        {opt.label}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
            )}

            {message.type === 'bot' && isActiveInterruptMessage &&
              activeInterrupt.interruptType !== 'clarification' &&
              activeInterrupt.interruptType !== 'grounding_empty' && (
              <InlineChatInterrupt
                interruptType={activeInterrupt.interruptType}
                interruptPayload={activeInterrupt.interruptPayload}
                isActive={true}
                isLoading={isLoading}
                onSubmit={handlers.handleInterruptSubmit}
              />
            )}

            {message.type === 'bot' && isActiveInterruptMessage &&
              (activeInterrupt.interruptType === 'clarification' ||
               activeInterrupt.interruptType === 'grounding_empty') && (
              <p className="px-3 pb-2 text-[11px] text-slate-500 italic">type 'skip' to ask a new question</p>
            )}

            {/* Answered/historical interrupt. Covers every interrupt type so the question
                the agent asked stays in the transcript after it has been resolved.
                Plan cards must survive approve even when server omitted planner_payload. */}
            {message.type === 'bot' && !isActiveInterruptMessage && message.interruptType &&
              (message.interruptPayload || message.plannerPayload || message.interruptResolved) && (
              <InlineChatInterrupt
                interruptType={message.interruptType}
                interruptPayload={message.interruptPayload || message.plannerPayload}
                isActive={false}
                isLoading={false}
                onSubmit={null}
                answeredWith={message.interruptAnswer ?? message.plannerAnswers ?? null}
                bubbleText={message.content}
              />
            )}

            <div className="text-[13px] mt-2 flex items-center justify-between text-[#68696C]">
              <span>{formatRelativeTime(message.timestamp)}</span>

              {message.type === 'bot' && (
                <div className="flex items-center gap-2">
                  {showAnswerDbInfo && <AnswerDbInfo connectionName={answerConnectionName} />}
                  {canGiveFeedback && isFeedbackEligible(message) && (
                    <>
                      {isLoadingFeedback ? (
                        <Loader2 className="w-4 h-4 animate-spin" />
                      ) : resolvedFeedbackType ? (
                        <button
                          type="button"
                          disabled
                          className={`transition-colors cursor-default ${
                            resolvedFeedbackType === 'satisfied' ? 'text-green-500' : 'text-red-500'
                          }`}
                          title={
                            resolvedFeedbackType === 'satisfied'
                              ? 'Liked'
                              : (feedbackCommentText || 'Disliked')
                          }
                          aria-pressed="true"
                        >
                          {resolvedFeedbackType === 'satisfied' ? (
                            <ThumbsUp className="w-4 h-4 fill-current" />
                          ) : (
                            <ThumbsDown className="w-4 h-4 fill-current" />
                          )}
                        </button>
                      ) : (
                        <>
                          <button
                            onClick={() => { handlers.handleSubmitFeedback(message, 'satisfied'); }}
                            className="hover:text-green-500 transition-colors"
                            title="Like"
                          >
                            <ThumbsUp className="w-4 h-4" />
                          </button>
                          <button
                            onClick={() => handlers.openFeedbackModal(message)}
                            className="hover:text-red-500 transition-colors"
                            title="Dislike"
                          >
                            <ThumbsDown className="w-4 h-4" />
                          </button>
                        </>
                      )}
                    </>
                  )}

                  <button
                    onClick={() => handlers.handleCopyMessageContent(message.content, message.id)}
                    className="hover:text-slate-200 transition-colors"
                    title="Copy response"
                  >
                    {copiedMsgId === message.id ? (
                      <Check className="w-4 h-4 text-green-400" />
                    ) : (
                      <Copy className="w-4 h-4" />
                    )}
                  </button>

                  {isNlSqlDebugMode() && message.langsmithRunId && (
                    <button
                      type="button"
                      onClick={() => handlers.openNlSqlDebug?.(message)}
                      className="hover:text-violet-300 transition-colors"
                      title="Debug pipeline"
                    >
                      <Bug className="w-4 h-4" />
                    </button>
                  )}

                  <button
                    onClick={() => message.prompt && handlers.handleSendMessage(message.prompt)}
                    className="hover:text-slate-200 transition-colors disabled:opacity-40"
                    title="Regenerate"
                    disabled={!message.prompt}
                  >
                    <RotateCcw className="w-4 h-4" />
                  </button>
                </div>
              )}
            </div>
          </div>{/* end right column */}

        </div>
      </div>
    </React.Fragment>
  );
});

// ──────────────────────────────────────────────────────────────────────────────

const ChatInterface = ({
  editMode = false,
  initialQuery = '',
  chartToEdit = null,
  onChartUpdated = null
}) => {
  const SESSION_CACHE_QUEUE_LIMIT = 3;
  const { sessionId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const dispatch = useDispatch();
  const context = useOutletContext();
  const { user } = useAuth();
  const { activeConnectionId, setActiveConnectionId, activeGroupId, setActiveGroupId, currentSessionId, onNavigate, scrollContainerRef, onSidebarToggle } = context || {};

  const authUserId = useMemo(() => getAuthUserId(user), [user]);
  const tresListedUser = useMemo(() => isTresListedUser(authUserId), [authUserId]);
  const effectiveConnectionId = useMemo(() => {
    if (activeConnectionId !== null && activeConnectionId !== undefined && activeConnectionId !== '') {
      return activeConnectionId;
    }
    return null;
  }, [activeConnectionId, tresListedUser]);

  // Use route param as the source of truth for active session to avoid
  // stale context session flashes during new-session creation.
  const parsedRouteSessionId = sessionId ? parseInt(sessionId, 10) : null;
  const effectiveSessionId = Number.isFinite(parsedRouteSessionId) ? parsedRouteSessionId : null;

  // Chats must not share nav context: wipe when leaving a session (switch or new chat).
  const prevChatSessionIdRef = useRef(null);
  useEffect(() => {
    const prev = prevChatSessionIdRef.current;
    if (prev != null && prev !== effectiveSessionId) {
      clearNavContext();
    }
    prevChatSessionIdRef.current = effectiveSessionId;
  }, [effectiveSessionId]);

  // On Chat: current focus is Ask Data. Stale dashboard/report viewing must not
  // stay as viewing_context when dashboard is not open (still sent via recent_views).
  useEffect(() => {
    if (!location.pathname.startsWith('/chat')) return;
    setViewingContext({ type: 'ask_data', id: 'chat', name: 'Ask Data' });
  }, [location.pathname, effectiveSessionId]);

  // Speech recognition
  const { transcript, listening, resetTranscript, browserSupportsSpeechRecognition } = useSpeechRecognition();
  const silenceTimerRef = useRef(null);
  const lastTranscriptRef = useRef('');
  const voiceInputBaseRef = useRef('');

  const [messages, setMessages] = useState(() => {
    if (editMode && initialQuery) {
      return [
        {
          id: 1,
          type: 'user',
          content: initialQuery,
          timestamp: new Date()
        }
      ];
    }
    return [
      {
        id: 1,
        type: 'bot',
        content: DEFAULT_WELCOME_BOT_MESSAGE,
        timestamp: new Date()
      }
    ];
  });
  const [inputValue, setInputValue] = useState(editMode ? initialQuery : '');
  const [isLoading, setIsLoading] = useState(false);
  const [hasRenderedResponseForRequest, setHasRenderedResponseForRequest] = useState(false);
  const [showConnectionDropdown, setShowConnectionDropdown] = useState(false);
  const [pendingSourceChange, setPendingSourceChange] = useState(null); // { kind: 'connection'|'group', id }
  const [showConnectionChangeModal, setShowConnectionChangeModal] = useState(false);
  const [isConnectionChangeTransitioning, setIsConnectionChangeTransitioning] = useState(false);
  const chatLayoutRef = useRef(null);
  const [inputDockStyle, setInputDockStyle] = useState({ left: 0, width: 0 });

  // ── Passage drawer state ──────────────────────────────────────────────
  // `passageDrawer` is a navigation request: { connectionId, filename, page,
  // heading, citation, requestId }. Opening it renders only the cited pages
  // with the passage highlighted — never the full PDF document — and only
  // fetches the document blob once, cached for the life of the session.
  const [passageDrawer, setPassageDrawer] = useState(null);

  // The single navigation handler every citation surface uses (inline pill,
  // Sources list, hover popover). Route them all here so they always land on
  // the same document, page and highlighted passage.
  const openCitation = useCallback((citation, fallbackConnectionId = null) => {
    setPassageDrawer({
      connectionId: citation?.connection_id ?? fallbackConnectionId,
      // The ingest job of the cited document. A connection can hold several
      // documents, so the drawer must fetch the file this citation names --
      // not whichever file the connection row happens to point at.
      jobId: citation?.job_id || null,
      filename: citation?.filename || 'Document',
      page: citationTargetPage(citation) || 1,
      heading: citation?.heading || '',
      citation,
      requestId: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    });
  }, []);

  const closePassageDrawer = useCallback(() => {
    setPassageDrawer(null);
  }, []);

  // Escape closes the PDF drawer. The viewer's own handler only fires while a
  // page is fullscreen, so without this the side panel could only be dismissed
  // with the mouse. When the viewer is expanded, Escape belongs to that layer
  // (it collapses fullscreen first), so the event is left alone there.
  useEffect(() => {
    if (!passageDrawer?.connectionId) return undefined;
    const onKeyDown = (event) => {
      if (event.key !== 'Escape') return;
      if (document.querySelector('[data-pdf-expanded="true"]')) return;
      closePassageDrawer();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [passageDrawer?.connectionId, closePassageDrawer]);

  const [userAvatarSrc, setUserAvatarSrc] = useState(() => getUserAvatarSrc(user));
  const canGiveFeedback = useMemo(() => getCanGiveFeedback(), []);

  useEffect(() => {
    setUserAvatarSrc(getUserAvatarSrc(user));
  }, [user]);

  const handleUserAvatarError = useCallback((event) => {
    event.currentTarget.src = DEFAULT_USER_AVATAR_SRC;
    setUserAvatarSrc(DEFAULT_USER_AVATAR_SRC);
  }, []);

  // Voice input handlers
  const handleStartListening = () => {
    // Preserve existing input so new recording appends instead of replacing.
    voiceInputBaseRef.current = inputValue ? `${inputValue.trimEnd()} ` : '';
    resetTranscript();
    lastTranscriptRef.current = '';
    try {
      SpeechRecognition.startListening({
        continuous: true,
        language: 'en-US'
      });
    } catch (error) {
      console.error('❌ Error starting speech recognition:', error);
    }
  };

  const handleStopListening = () => {
    try {
      SpeechRecognition.stopListening();
    } catch (error) {
      console.error('❌ Error stopping speech recognition:', error);
    }
    if (silenceTimerRef.current) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
    // Return focus to chat input after voice capture stops.
    setTimeout(() => {
      if (inputRef.current) inputRef.current.focus();
    }, 0);
  };

  // Update input message with transcript and auto-stop on silence
  useEffect(() => {
    if (transcript) {
      setInputValue(`${voiceInputBaseRef.current}${transcript}`);

      // Auto-stop after 3 seconds of silence
      if (listening) {
        if (silenceTimerRef.current) {
          clearTimeout(silenceTimerRef.current);
        }

        if (transcript !== lastTranscriptRef.current) {
          lastTranscriptRef.current = transcript;

          silenceTimerRef.current = setTimeout(() => {
            if (listening) {
              handleStopListening();
            }
          }, 2000);
        }
      }
    }

  }, [transcript, listening]);
  const [notification, setNotification] = useState(null);
  const [copiedMsgId, setCopiedMsgId] = useState(null);
  const [nlSqlDebugTarget, setNlSqlDebugTarget] = useState(null);
  const [messageChartTypes, setMessageChartTypes] = useState({});
  const [showDashboardModal, setShowDashboardModal] = useState(false);
  const [selectedDashboard, setSelectedDashboard] = useState(null);
  const [chartToSave, setChartToSave] = useState(null);
  const [saveOption, setSaveOption] = useState('existing'); // 'existing' or 'new'
  const [newDashboardName, setNewDashboardName] = useState('');
  const [newDashboardDescription, setNewDashboardDescription] = useState('');
  const [showReportModal, setShowReportModal] = useState(false);
  const [reportName, setReportName] = useState('');
  const [reportDescription, setReportDescription] = useState('');
  const [expandedChartMessage, setExpandedChartMessage] = useState(null);
  const [expandedChartShowFilterControl, setExpandedChartShowFilterControl] = useState(false);
  const [activeChartMoreMenuMessageId, setActiveChartMoreMenuMessageId] = useState(null);
  const [activeInlineFilterMessageId, setActiveInlineFilterMessageId] = useState(null);
  const messagesEndRef = useRef(null);
  const previousMessagesRef = useRef(null);
  const inputRef = useRef(null);
  const [showSettings, setShowSettings] = useState(false);
  const textareaRef = useRef(null);
  const settingsRef = useRef(null);
  const isCreatingSessionRef = useRef(false);
  // Set to true right before navigate() after first-message session creation,
  // so the session-change effect skips wiping pipeline/followup state.
  const justCreatedSessionRef = useRef(false);
  const previousSessionIdRef = useRef(null);
  // Always mirrors effectiveSessionId so async callbacks can read the *current* session.
  const effectiveSessionIdRef = useRef(null);
  // Holds the session ID immediately after creation so queued messages find it
  // before React has re-rendered with the new URL param.
  const createdSessionIdRef = useRef(null);
  const [isTransitioningSession, setIsTransitioningSession] = useState(false);
  // Sticky source chosen during "change connection/group → new chat" so session-sync
  // can't overwrite it while the old session URL is still briefly mounted.
  // Shape: { kind: 'connection'|'group', id } | null
  const pendingNewChatSourceRef = useRef(null);
  // Pipeline accordions — each item: { phase, status, subtitle, thoughtText, badge, isOpen, runtimeMs }
  const [phaseGroups, setPhaseGroups] = useState([]);
  const pipelineStartRef = useRef(null);
  const activeStreamAbortControllerRef = useRef(null);
  const streamGenerationRef = useRef(0);
  const documentStreamBotIdRef = useRef(null);
  // UUID generated per prompt; reused across resume calls for the same conversation turn.
  const streamSessionIdRef = useRef(null);
  // Interrupt state lives outside messages so server refetches can't wipe it.
  // Shape: { botMessageId, interruptType, interruptPayload, streamSessionId, originalQuery, resolved }
  const [activeInterrupt, setActiveInterrupt] = useState(null);
  const [interruptSubmitState, setInterruptSubmitState] = useState({ canSubmit: false, resumeValue: null });
  const [mavenRestriction, setMavenRestriction] = useState(null);
  useEffect(() => {
    console.log('[activeInterrupt changed]', activeInterrupt);
  }, [activeInterrupt]);
  useEffect(() => {
    if (!activeInterrupt || activeInterrupt.resolved) {
      setInterruptSubmitState({ canSubmit: false, resumeValue: null });
    }
  }, [activeInterrupt]);
  const [pipelineDuration, setPipelineDuration] = useState(null);
  const [isPipelineOpen, setIsPipelineOpen] = useState(false);
  const [followupSuggestions, setFollowupSuggestions] = useState([]);
  const recentSessionQueueRef = useRef([]);
  // Message queue — allows user to type while AI is responding
  const [messageQueue, setMessageQueue] = useState([]);
  const messageQueueRef = useRef([]);
  const isProcessingRef = useRef(false);
  const isTabHiddenRef = useRef(typeof document !== 'undefined' ? document.hidden : false);
  const showBackgroundDoneNoticeRef = useRef(false);
  const userScrolledUpRef = useRef(false);
  const [showScrollTop, setShowScrollTop] = useState(false);
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const showScrollTopRef = useRef(false);
  const showScrollBottomRef = useRef(false);
  const [isAwaitingNewSessionMessages, setIsAwaitingNewSessionMessages] = useState(false);
  const [pendingNewSessionId, setPendingNewSessionId] = useState(null);
  const [pendingSkeletonUserMessage, setPendingSkeletonUserMessage] = useState('');
  const [pendingSkeletonUserAvatar, setPendingSkeletonUserAvatar] = useState(DEFAULT_USER_AVATAR_SRC);
  const messagesContainerRef = useRef(null);
  const prevScrollHeightRef = useRef(null);
  const isProgrammaticScrollRef = useRef(false);
  const hasMessages = messages.some((m) => m.type === 'user');
  const lockClarificationChoice = useCallback((msg, chosenText) => {
    if (msg?.type !== 'bot') return msg;
    if (!Array.isArray(msg?.clarificationOptions) || msg.clarificationOptions.length === 0) return msg;
    if (msg.clarificationLocked || msg.selectedClarification != null) return msg;
    const match = normalizeClarificationOptions(msg.clarificationOptions)
      .find((opt) => opt.value === chosenText)?.value ?? null;
    return {
      ...msg,
      clarificationLocked: true,
      selectedClarification: match,
    };
  }, []);
  const appendMessage = useCallback((message) => {
    setMessages((prev) => {
      const next = message?.type === 'user'
        ? [...prev.map((msg) => lockClarificationChoice(msg, message.content)), message]
        : [...prev, message];
      previousMessagesRef.current = next;
      return next;
    });
  }, [lockClarificationChoice]);
  // RTK Query hook for connections (+ active groups as type:"group")
  const {
    data: connectionRows = EMPTY_ARRAY,
    isLoading: loadingConnections,
    error: connectionsError,
    refetch: refetchConnections
  } = useGetConnectionsQuery();

  const connections = useMemo(
    () => (connectionRows || []).filter((c) => String(c?.type || '').toLowerCase() !== 'group'),
    [connectionRows]
  );
  const activeGroupsForPicker = useMemo(
    () =>
      (connectionRows || []).filter(
        (c) =>
          String(c?.type || '').toLowerCase() === 'group' &&
          (c.status == null || String(c.status).toLowerCase() === 'active')
      ),
    [connectionRows]
  );
  const activeGroup = useMemo(
    () => activeGroupsForPicker.find((g) => String(g.id) === String(activeGroupId)) || null,
    [activeGroupsForPicker, activeGroupId]
  );
  
  const [establishConnections] = useEstablishConnectionsMutation();
  const [saveChart, { isLoading: isSavingChart }] = useSaveChartMutation();
  const [updateChart, { isLoading: isUpdatingChart }] = useUpdateChartMutation();

  const [saveToDashboardFromChat] = useSaveToDashboardFromChatMutation();
  const [updateDashboard] = useUpdateDashboardMutation();
  const [createReport] = useCreateReportMutation();
  const [createDashboard] = useCreateDashboardMutation();

  // Chat History hooks
  const { data: sessions = EMPTY_ARRAY } = useGetChatSessionsQuery();
  const [createSession] = useCreateChatSessionMutation();
  const [addMessage] = useAddMessageMutation();
  const [deleteSession] = useDeleteChatSessionMutation();
  const [fetchChatMessageContext] = useLazyGetChatMessageContextQuery();

  const activeSessionName = useMemo(() => {
    const match = sessions?.find?.((s) => Number(s?.id) === Number(effectiveSessionId));
    return match?.session_name || match?.name || (effectiveSessionId ? 'Chat' : 'New Chat');
  }, [sessions, effectiveSessionId]);

  const handleShareSession = useCallback(() => {
    setIsShareModalOpen(true);
  }, []);

  const focusMessageIdRef = useRef(null);
  const isJumpingToMessageRef = useRef(false);
  const clearJumpTimeoutRef = useRef(null);

  // Dashboard hooks
  const { data: dashboardsData, isLoading: loadingDashboards } = useGetDashboardsQuery();
  const dashboards = Array.isArray(dashboardsData)
    ? dashboardsData
    : Array.isArray(dashboardsData?.dashboards)
      ? dashboardsData.dashboards
      : [];
  const customDashboards = dashboards.filter((dashboard) => !dashboard?.is_default);


  // Pagination state for chat messages
  const [currentPage, setCurrentPage] = useState(1);
  const [hasMoreMessages, setHasMoreMessages] = useState(false);
  const [isLoadingMore, setIsLoadingMore] = useState(false);

  const dedupeMessagesById = useCallback((items = []) => {
    const seenIds = new Set();
    const seenContent = new Set();
    return items.filter((item) => {
      const id = item?.id;
      const isTempId = id != null && typeof id === 'string' && (
        String(id).startsWith('user_') || String(id).startsWith('bot_') || String(id).startsWith('err_')
      );

      // For real DB ids (numeric), deduplicate strictly by id.
      if (!isTempId && id != null) {
        if (seenIds.has(id)) return false;
        seenIds.add(id);
        // Also register the content key so a later temp message with same content is dropped.
        const contentKey = `${item?.type}:${item?.content}`;
        seenContent.add(contentKey);
        return true;
      }

      // For temp ids, drop the message if a server-confirmed message with same type+content
      // has already been seen (the server message comes first in the merged array).
      const contentKey = `${item?.type}:${item?.content}`;
      if (seenContent.has(contentKey)) return false;
      if (id != null && seenIds.has(id)) return false;
      if (id != null) seenIds.add(id);
      seenContent.add(contentKey);
      return true;
    });
  }, []);

  const mergeServerAndLocalMessages = useCallback((serverMessages = [], previousMessages = []) => {
    if (!Array.isArray(previousMessages) || previousMessages.length === 0) {
      return serverMessages;
    }
    const remaining = [...serverMessages];
    const takeServerMatch = (prev) => {
      const prevType = normalizeChatMessageType(prev?.type);
      const prevContent = String(prev?.content || '').trim();
      const idx = remaining.findIndex((msg) => {
        if (String(msg?.id) === String(prev?.id)) return true;
        return (
          normalizeChatMessageType(msg?.type) === prevType
          && sameUserReplyText(String(msg?.content || '').trim(), prevContent)
        );
      });
      if (idx < 0) return null;
      const [hit] = remaining.splice(idx, 1);
      return hit;
    };

    const merged = [];
    for (const prev of previousMessages) {
      const hit = takeServerMatch(prev);
      if (hit) {
        // Server twin often drops plan_markdown — fold local interrupt card onto it.
        const mergedMsg = mergeInterruptLocalOntoServer(hit, prev);
        merged.push(mergeDocumentLocalOntoServer(mergedMsg, prev));
        continue;
      }
      const isWelcome = prev?.type === 'bot' && !prev.content && !prev.chartData && !prev.interruptType;
      if (isWelcome) continue;
      if (isClientOptimisticMessageId(prev?.id) || prev?.interruptType || prev?.interruptResolved) {
        merged.push(prev);
      }
    }
    merged.push(...remaining);
    return dropOrphanControlReplies(
      dropDuplicateUserMessages(
        dropConsecutiveDuplicateUserMessages(
          dedupeInterruptQuestionBubbles(dedupeMessagesById(merged)),
        ),
      ),
    );
  }, [dedupeMessagesById]);

  const appendMessageToState = useCallback((message) => {
    setMessages((prev) => {
      const next = [...prev, message];
      previousMessagesRef.current = next;
      return next;
    });
  }, []);

  const {
    data: sessionMessagesData,
    isLoading: isLoadingSessionMessages,
    isUninitialized: isSessionMessagesUninitialized,
    isFetching: isFetchingSessionMessages,
    isError: isSessionMessagesError,
    refetch: refetchSessionMessages
  } = useGetSessionMessagesQuery(
    { sessionId: effectiveSessionId, page: currentPage, limit: 30 },
    { skip: !effectiveSessionId, refetchOnMountOrArgChange: true }
  );

  useEffect(() => {
    const onVisibilityChange = () => {
      const hidden = document.hidden;
      isTabHiddenRef.current = hidden;
      if (hidden && isProcessingRef.current) {
        showBackgroundDoneNoticeRef.current = true;
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, []);

  useEffect(() => {
    if (!effectiveSessionId || editMode) return;

    const sessionKey = Number(effectiveSessionId);
    if (!Number.isFinite(sessionKey)) return;

    const previousQueue = recentSessionQueueRef.current;
    const wasInQueue = previousQueue.includes(sessionKey);
    const nextQueue = [...previousQueue.filter((id) => id !== sessionKey), sessionKey];
    let evictedSessionId = null;

    if (nextQueue.length > SESSION_CACHE_QUEUE_LIMIT) {
      evictedSessionId = nextQueue.shift();
    }

    recentSessionQueueRef.current = nextQueue;

    if (!wasInQueue) {
      refetchSessionMessages();
    }

    if (evictedSessionId != null) {
      dispatch(
        connectionsApi.util.invalidateTags([{ type: 'ChatMessages', id: evictedSessionId }])
      );
    }
  }, [effectiveSessionId, editMode, refetchSessionMessages, dispatch]);

  const getScrollTarget = useCallback(() => {
    return scrollContainerRef?.current || null;
  }, [scrollContainerRef]);

  const getPageScrollMetrics = useCallback(() => {
    const target = getScrollTarget();
    if (target) {
      return {
        scrollTop: target.scrollTop || 0,
        clientHeight: target.clientHeight || 0,
        scrollHeight: target.scrollHeight || 0,
      };
    }

    const doc = document.documentElement;
    const body = document.body;
    const scrollTop = window.pageYOffset || doc.scrollTop || 0;
    const clientHeight = window.innerHeight || doc.clientHeight || 0;
    const scrollHeight = Math.max(doc.scrollHeight || 0, body?.scrollHeight || 0);
    return { scrollTop, clientHeight, scrollHeight };
  }, [getScrollTarget]);

  const scrollToBottom = () => {
    const { scrollHeight } = getPageScrollMetrics();
    const target = getScrollTarget();
    if (target) {
      target.scrollTo({ top: scrollHeight, behavior: 'smooth' });
      return;
    }
    window.scrollTo({ top: scrollHeight, behavior: 'smooth' });
  };

  const scrollToTop = () => {
    const target = getScrollTarget();
    if (target) {
      target.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  // Triggered only by the "Load older messages" button — no scroll-position auto-trigger.
  const loadMoreMessages = useCallback(() => {
    const { scrollHeight } = getPageScrollMetrics();
    prevScrollHeightRef.current = scrollHeight;
    setIsLoadingMore(true);
    setCurrentPage(prev => prev + 1);
  }, [getPageScrollMetrics]);

  // Check scroll position to show/hide scroll indicators only — older-message loads are
  // button-triggered only (see loadMoreMessages), not auto-triggered on scroll-near-top.
  const handleScroll = useCallback(() => {
    const { scrollTop, scrollHeight, clientHeight } = getPageScrollMetrics();
    const isNearBottom = scrollTop + clientHeight >= scrollHeight - 100;

    const nextShowTop = scrollTop > 100;
    const nextShowBottom = !isNearBottom;

    if (showScrollTopRef.current !== nextShowTop) {
      showScrollTopRef.current = nextShowTop;
      setShowScrollTop(nextShowTop);
    }
    if (showScrollBottomRef.current !== nextShowBottom) {
      showScrollBottomRef.current = nextShowBottom;
      setShowScrollBottom(nextShowBottom);
    }

    if (!isProgrammaticScrollRef.current) {
      userScrolledUpRef.current = !isNearBottom;
    }
  }, [getPageScrollMetrics]);

  // feedback state
  const [feedbackStatusByMessageId, setFeedbackStatusByMessageId] = useState({});
  const [feedbackRuleByMessageId, setFeedbackRuleByMessageId] = useState({});
  const [isShareModalOpen, setIsShareModalOpen] = useState(false);
  const [isFeedbackModalOpen, setIsFeedbackModalOpen] = useState(false);
  const [feedbackModalMessage, setFeedbackModalMessage] = useState(null);
  const [feedbackComment, setFeedbackComment] = useState('');
  const [feedbackModalSubmitting, setFeedbackModalSubmitting] = useState(false);
  const [feedbackConflict, setFeedbackConflict] = useState(null); // { message, comment, detail } | null
  const [conflictChoice, setConflictChoice] = useState('use_new');
  const [conflictExistingId, setConflictExistingId] = useState(null);
  const [conflictReplacement, setConflictReplacement] = useState('');
  const [conflictSubmitting, setConflictSubmitting] = useState(false);
  const [downloadingPdfByMessageId, setDownloadingPdfByMessageId] = useState({});

  const closeExpandedChart = useCallback(() => {
    setExpandedChartMessage(null);
    setExpandedChartShowFilterControl(false);
  }, []);

  const openExpandedChartWithFilter = useCallback((message) => {
    setExpandedChartMessage(message);
    setExpandedChartShowFilterControl(true);
  }, []);

  useEffect(() => {
    if (!expandedChartMessage) return;

    const onKeyDown = (event) => {
      if (event.key === 'Escape') {
        closeExpandedChart();
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [expandedChartMessage, closeExpandedChart]);

  useEffect(() => {
    if (!activeChartMoreMenuMessageId) return;

    const handleOutsideClick = (event) => {
      if (!event.target.closest('.chart-more-menu-container')) {
        setActiveChartMoreMenuMessageId(null);
      }
    };

    document.addEventListener('mousedown', handleOutsideClick);
    return () => document.removeEventListener('mousedown', handleOutsideClick);
  }, [activeChartMoreMenuMessageId]);
  const [sendFeedback] = useSendFeedbackMutation();
  const [resolveFeedbackConflict] = useResolveFeedbackConflictMutation();
  useEffect(() => {
    const target = getScrollTarget();
    const onScroll = () => handleScroll();

    if (target) {
      target.addEventListener('scroll', onScroll, { passive: true });
    } else {
      window.addEventListener('scroll', onScroll, { passive: true });
    }

    setTimeout(handleScroll, 0);
    return () => {
      if (target) {
        target.removeEventListener('scroll', onScroll);
      } else {
        window.removeEventListener('scroll', onScroll);
      }
    };
  }, [handleScroll, getScrollTarget]);

  // useLayoutEffect (not useEffect) — the scroll-position correction below must land
  // before paint, otherwise the browser paints one frame at the old scrollTop and the
  // prepended messages visibly jump.
  useLayoutEffect(() => {
    const { scrollHeight } = getPageScrollMetrics();
    const target = getScrollTarget();

    if (prevScrollHeightRef.current) {
      const newTop = Math.max(scrollHeight - prevScrollHeightRef.current, 0);
      // Flag as programmatic — if the user's scroll gesture (trackpad/wheel momentum)
      // triggered this load and is still in flight when older messages land, the native
      // momentum scroll fights this forced scrollTo and visibly glitches. Re-asserting on
      // the next frame lets our correction win instead of losing to a mid-flight momentum tick.
      isProgrammaticScrollRef.current = true;
      if (target) {
        target.scrollTo({ top: newTop, behavior: 'auto' });
      } else {
        window.scrollTo({ top: newTop, behavior: 'auto' });
      }
      requestAnimationFrame(() => {
        if (target) {
          target.scrollTo({ top: newTop, behavior: 'auto' });
        } else {
          window.scrollTo({ top: newTop, behavior: 'auto' });
        }
        setTimeout(() => { isProgrammaticScrollRef.current = false; }, 200);
      });
      prevScrollHeightRef.current = null;
      setIsLoadingMore(false);
    } else {
      const shouldStickToBottom = !userScrolledUpRef.current || currentPage === 1;
      if (shouldStickToBottom) {
        isProgrammaticScrollRef.current = true;
        if (target) {
          target.scrollTo({ top: scrollHeight, behavior: 'auto' });
        } else {
          window.scrollTo({ top: scrollHeight, behavior: 'auto' });
        }
        setTimeout(() => { isProgrammaticScrollRef.current = false; }, 200);
      }
    }

    setTimeout(handleScroll, 100);
    // `currentPage` intentionally excluded — it changes synchronously on click/scroll-trigger,
    // before the older-messages fetch resolves. Depending on it here fired this effect (and
    // cleared prevScrollHeightRef/isLoadingMore) before `messages` actually updated, so the
    // real scroll-preservation branch below got skipped once the fetched messages landed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages, handleScroll, getPageScrollMetrics, getScrollTarget]);

  useEffect(() => {
    userScrolledUpRef.current = false;
    const raf = requestAnimationFrame(() => scrollToBottom());
    const timer = setTimeout(() => scrollToBottom(), 120);
    return () => {
      cancelAnimationFrame(raf);
      clearTimeout(timer);
    };
  }, []);

  useEffect(() => {
    if (currentPage !== 1 || isLoadingSessionMessages || isTransitioningSession) return;
    userScrolledUpRef.current = false;
    const raf = requestAnimationFrame(() => scrollToBottom());
    return () => cancelAnimationFrame(raf);
  }, [effectiveSessionId, currentPage, isLoadingSessionMessages, isTransitioningSession]);

  // Auto-select first connection if no active connection/group is set
  useEffect(() => {
    if (connections.length > 0 && !activeConnectionId && !activeGroupId && !loadingConnections) {
      if (typeof setActiveConnectionId === 'function') {
        setActiveConnectionId(connections[0].id);
      }
    }
  }, [connections, activeConnectionId, activeGroupId, loadingConnections, setActiveConnectionId]);

  // Auto-dismiss notifications
  useEffect(() => {
    if (notification && notification.duration) {
      const timer = setTimeout(() => {
        setNotification(null);
      }, notification.duration);

      return () => clearTimeout(timer);
    }
  }, [notification]);

  // Close dropdown when clicking outside
  useEffect(() => {
    const handleClickOutside = (event) => {
      if (showConnectionDropdown && !event.target.closest('.connection-dropdown')) {
        setShowConnectionDropdown(false);
      }
    };

    document.addEventListener('mousedown', handleClickOutside);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, [showConnectionDropdown]);

  const getCurrentConnection = () => connections.find(conn => conn.id === activeConnectionId);
  const currentConnection = getCurrentConnection();
  const isDocumentActive = isDocumentConnection(currentConnection);
  const [liveDocumentIngest, setLiveDocumentIngest] = useState(null);
  const [documentSessionExpired, setDocumentSessionExpired] = useState(false);

  useEffect(() => {
    if (!isDocumentActive || !currentConnection?.id) {
      setLiveDocumentIngest(null);
      setDocumentSessionExpired(false);
      return undefined;
    }
    const alreadyDone = isDocumentIngestComplete(currentConnection) && !isDocumentIngestActive(currentConnection);
    let cancelled = false;
    const tick = async ({ refetchOnTerminal = false } = {}) => {
      try {
        const status = await getDocumentIngestStatus(currentConnection.id);
        if (cancelled) return;
        if (status.sessionExpired) {
          setDocumentSessionExpired(true);
          setLiveDocumentIngest(null);
          return;
        }
        setDocumentSessionExpired(false);
        setLiveDocumentIngest(status);
        if (refetchOnTerminal && (status.status === 'completed' || status.status === 'failed')) {
          refetchConnections();
        }
      } catch {
        // keep last known list fields
      }
    };
    tick({ refetchOnTerminal: !alreadyDone });
    if (alreadyDone) {
      return () => { cancelled = true; };
    }
    const timer = setInterval(() => tick({ refetchOnTerminal: true }), 1500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [isDocumentActive, currentConnection?.id, currentConnection?.ingest_status, refetchConnections]);

  const documentIngest = liveDocumentIngest || (isDocumentActive
    ? {
      status: currentConnection?.ingest_status,
      percent: currentConnection?.ingest_percent,
      step: currentConnection?.ingest_step,
      error: currentConnection?.error,
    }
    : null);
  const documentReady = isDocumentActive
    ? isDocumentIngestComplete({ ...currentConnection, ingest_status: documentIngest?.status ?? currentConnection?.ingest_status, isConnected: currentConnection?.isConnected })
    : true;

  // Wait for connections fetch (and auto-select) before treating as "no connection"
  const isResolvingConnection = !tresListedUser && !activeConnectionId && !activeGroupId && (loadingConnections || connections.length > 0 || activeGroupsForPicker.length > 0);
  const needsConnectionSetup = !tresListedUser && !activeConnectionId && !activeGroupId && !loadingConnections && connections.length === 0 && activeGroupsForPicker.length === 0;

  const connectionNameById = useMemo(() => {
    const map = {};
    for (const conn of connections) {
      if (conn?.id == null) continue;
      map[String(conn.id)] = conn.connectionName || conn.connection_name || conn.name || null;
    }
    return map;
  }, [connections]);

  const sessionConnectionId = useMemo(() => {
    const match = sessions?.find?.((s) => Number(s?.id) === Number(effectiveSessionId));
    return match?.connection_id ?? match?.connectionId ?? null;
  }, [sessions, effectiveSessionId]);

  const sessionGroupId = useMemo(() => {
    const match = sessions?.find?.((s) => Number(s?.id) === Number(effectiveSessionId));
    return match?.group_id ?? match?.groupId ?? null;
  }, [sessions, effectiveSessionId]);

  // Once a chat session is active (or first message sent), connection is locked to that session.
  const isConnectionLocked = Boolean(effectiveSessionId) || hasMessages;

  // Clear stale group selection when it is missing from the unified connections list.
  useEffect(() => {
    if (!activeGroupId || loadingConnections) return;
    const stillThere = activeGroupsForPicker.some((g) => String(g.id) === String(activeGroupId));
    if (!stillThere && typeof setActiveGroupId === 'function') {
      setActiveGroupId(null);
    }
  }, [activeGroupId, activeGroupsForPicker, loadingConnections, setActiveGroupId]);

  // Keep picker in sync with the session's connection/group when opening an existing chat.
  // Skip while intentionally switching source → new chat (avoids racing old session).
  useEffect(() => {
    if (isConnectionChangeTransitioning || pendingNewChatSourceRef.current != null) return;
    if (!effectiveSessionId) return;

    if (sessionGroupId != null && sessionGroupId !== '') {
      if (String(sessionGroupId) !== String(activeGroupId) && typeof setActiveGroupId === 'function') {
        setActiveGroupId(sessionGroupId);
      }
      return;
    }

    if (sessionConnectionId == null || sessionConnectionId === '') return;
    if (String(sessionConnectionId) === String(activeConnectionId)) return;
    if (typeof setActiveConnectionId === 'function') {
      setActiveConnectionId(sessionConnectionId);
    }
  }, [
    effectiveSessionId,
    sessionConnectionId,
    sessionGroupId,
    activeConnectionId,
    activeGroupId,
    setActiveConnectionId,
    setActiveGroupId,
    isConnectionChangeTransitioning,
  ]);

  const applyPreferredSource = useCallback((preferred) => {
    if (!preferred || preferred.id == null) return;
    if (preferred.kind === 'group') {
      if (typeof setActiveGroupId === 'function') setActiveGroupId(preferred.id);
    } else if (typeof setActiveConnectionId === 'function') {
      setActiveConnectionId(preferred.id);
    }
  }, [setActiveConnectionId, setActiveGroupId]);

  const sourceMatchesPreferred = useCallback((preferred) => {
    if (!preferred || preferred.id == null) return true;
    if (preferred.kind === 'group') {
      return String(activeGroupId) === String(preferred.id);
    }
    return String(activeConnectionId) === String(preferred.id);
  }, [activeConnectionId, activeGroupId]);

  // Clear source-switch transition once new blank chat is ready.
  // Re-assert the source the user picked so auto-select / session sync can't win.
  useEffect(() => {
    if (!isConnectionChangeTransitioning) return;
    if (effectiveSessionId) return;
    if (hasMessages) return;

    const preferred = pendingNewChatSourceRef.current;
    if (preferred != null && !sourceMatchesPreferred(preferred)) {
      applyPreferredSource(preferred);
    }

    const t = window.setTimeout(() => {
      pendingNewChatSourceRef.current = null;
      setIsConnectionChangeTransitioning(false);
      setIsTransitioningSession(false);
    }, 350);
    return () => window.clearTimeout(t);
  }, [
    isConnectionChangeTransitioning,
    effectiveSessionId,
    hasMessages,
    sourceMatchesPreferred,
    applyPreferredSource,
  ]);

  // Failsafe: never leave the transition overlay stuck.
  useEffect(() => {
    if (!isConnectionChangeTransitioning) return;
    const t = window.setTimeout(() => {
      const preferred = pendingNewChatSourceRef.current;
      if (preferred != null && !sourceMatchesPreferred(preferred)) {
        applyPreferredSource(preferred);
      }
      pendingNewChatSourceRef.current = null;
      setIsConnectionChangeTransitioning(false);
      setIsTransitioningSession(false);
    }, 2000);
    return () => window.clearTimeout(t);
  }, [isConnectionChangeTransitioning, sourceMatchesPreferred, applyPreferredSource]);

  const isSourceSelected = useCallback((kind, id) => {
    if (kind === 'group') return String(activeGroupId) === String(id);
    return !activeGroupId && String(activeConnectionId) === String(id);
  }, [activeConnectionId, activeGroupId]);

  const handleSourceSelect = (kind, id) => {
    setShowConnectionDropdown(false);
    if (id == null || isSourceSelected(kind, id)) return;

    if (!isConnectionLocked) {
      applyPreferredSource({ kind, id });
      setMavenRestriction(null);
      return;
    }

    setPendingSourceChange({ kind, id });
    setShowConnectionChangeModal(true);
  };

  const handleCancelConnectionChange = () => {
    setShowConnectionChangeModal(false);
    setPendingSourceChange(null);
  };

  const handleConfirmConnectionChange = () => {
    const next = pendingSourceChange;
    setShowConnectionChangeModal(false);
    setPendingSourceChange(null);
    if (!next || next.id == null) return;

    pendingNewChatSourceRef.current = next;
    applyPreferredSource(next);
    setMavenRestriction(null);
    setIsTransitioningSession(true);
    setIsConnectionChangeTransitioning(true);
    window.dispatchEvent(new CustomEvent('chatNewChatRequested'));
    navigate('/chat');
  };

  const pendingConnectionChangeName = useMemo(() => {
    if (!pendingSourceChange) return null;
    if (pendingSourceChange.kind === 'group') {
      const match = activeGroupsForPicker.find((g) => String(g.id) === String(pendingSourceChange.id));
      return match?.connectionName || match?.name || `Group #${pendingSourceChange.id}`;
    }
    const match = connections.find((c) => String(c.id) === String(pendingSourceChange.id));
    return match?.connectionName || match?.connection_name || match?.name || 'this connection';
  }, [pendingSourceChange, connections, activeGroupsForPicker]);

  // Enhanced refresh function that also reconnects
  const handleRefreshConnections = useCallback(async () => {
    try {
      const { data: freshConnections } = await refetchConnections();
      const dbOnly = (freshConnections || []).filter(
        (c) => String(c?.type || '').toLowerCase() !== 'group'
      );

      if (dbOnly.length > 0) {
        await establishConnections().unwrap();
      }
    } catch (error) {
      console.error('Chat Interface: Error during enhanced refresh:', error);
    }
  }, [refetchConnections, establishConnections]);

  // Helper function to generate session name from user message using Gemini
  const generateSessionName = async (message) => {
    if (!message || !message.trim()) return 'New Chat';

    const summary = await summarizeMessageWithGemini(message);
    return summary;
  };

  // Update pagination flag whenever session messages change (outside useMemo to avoid setState-in-render)
  useEffect(() => {
    if (sessionMessagesData?.pagination) {
      const { page, total_pages } = sessionMessagesData.pagination;
      setHasMoreMessages(page < total_pages);
    }
  }, [sessionMessagesData]);

  useEffect(() => {
    if (!isAwaitingNewSessionMessages) return;
    if (!pendingNewSessionId) return;
    if (effectiveSessionId !== pendingNewSessionId) return;
    if (isSessionMessagesUninitialized) return;
    if (isFetchingSessionMessages) return;
    // Don't lift the guard on an empty fetch — the session was just created and
    // messages haven't been saved yet. Wait for the refetch that follows addMessage.
    if ((!sessionMessagesData || sessionMessagesData?.messages?.length === 0) && !isSessionMessagesError) return;

    setIsAwaitingNewSessionMessages(false);
    setPendingNewSessionId(null);
    setPendingSkeletonUserMessage('');
    setPendingSkeletonUserAvatar(DEFAULT_USER_AVATAR_SRC);
    setIsTransitioningSession(false);
  }, [
    isAwaitingNewSessionMessages,
    pendingNewSessionId,
    effectiveSessionId,
    isSessionMessagesUninitialized,
    isFetchingSessionMessages,
    sessionMessagesData,
    isSessionMessagesError
  ]);

  // Memoize formatted messages to prevent unnecessary re-renders
  const formattedSessionMessages = useMemo(() => {
    if (!effectiveSessionId || !Array.isArray(sessionMessagesData?.messages) || sessionMessagesData?.messages.length === 0) {
      return null;
    }

    // User interrupt replies persist `interrupt_type` + question `planner_payload` for
    // resume context, but must stay user bubbles. Forcing bot for any interrupt_type
    // remapped those replies → dedupe dropped them on refresh.
    // The evidence-carrying row is protected first: `dropAssistantWhenBotTwinExists`
    // drops an `assistant` row that has a `bot` twin, and for a document answer
    // it is the `assistant` row that carries the citations.
    const sourceMessages = dropAssistantWhenBotTwinExists(
      dropTwinWithoutEvidence(sessionMessagesData.messages),
    );
    const mapped = sourceMessages.map(msg => {
      const messageType = normalizeChatMessageType(msg.message_type);
      const isUser = messageType === 'user';
      // User interrupt replies keep interrupt_type for pairing only — bubble stays `user`.
      const rawInterruptType = msg.interrupt_type ?? msg.metadata?.interrupt_type ?? null;
      const interruptType = isUser ? null : rawInterruptType;
      const interruptReplyType = isUser ? rawInterruptType : null;
      const plannerPayload = isUser
        ? null
        : (msg.planner_payload ?? msg.metadata?.planner_payload ?? null);
      // Prefer explicit interrupt_type; fall back to payload.type for older rows.
      const resolvedInterruptType = interruptType
        || (!isUser && plannerPayload?.type ? String(plannerPayload.type) : null);
      // plan_clarification: question lives in purple-card markdown — drop bubble duplicate
      // so refresh/history matches live stream (empty content). Keep content when the
      // persisted payload has no card body (older stub rows).
      const isPlanClarificationRow = resolvedInterruptType === 'plan_clarification';
      const cardMarkdown = interruptCardMarkdown(plannerPayload);
      const displayContent = isPlanClarificationRow && cardMarkdown ? '' : msg.content;

      const msgConnectionId = msg.connection_id ?? msg.connectionId ?? msg.metadata?.connection_id ?? null;
      const msgConn = connections.find((c) => String(c.id) === String(
        msgConnectionId ?? sessionConnectionId ?? effectiveConnectionId,
      ));
      const thoughtProcess = (() => {
        const raw = msg.thought_process;
        if (raw && typeof raw === 'object') return raw;
        if (typeof raw === 'string' && raw.trim()) {
          try {
            return JSON.parse(raw);
          } catch {
            return {};
          }
        }
        return {};
      })();
      const answerKind = thoughtProcess.answer_kind
        || thoughtProcess.engine?.answer_kind
        || null;
      const isDocBotAnswer = !isUser
        && !resolvedInterruptType
        && !msg.chart_data
        && msgConn
        && isDocumentConnection(msgConn)
        && answerKind !== 'not_available'
        && answerKind !== 'clarification'
        && thoughtProcess.abstained !== true;

      return {
        id: msg.id,
        type: isUser ? 'user' : (resolvedInterruptType || messageType === 'bot' ? 'bot' : msg.message_type),
        content: displayContent,
        documentAnswer: isDocBotAnswer,
        documentQuery: isDocBotAnswer ? msg.prompt : null,
        documentDetailLevel: isDocBotAnswer
          ? (thoughtProcess.document_detail_level || null)
          : null,
        documentElaborated: isDocBotAnswer
          ? (
            thoughtProcess.document_elaborated === true
            || thoughtProcess.document_detail_level === 'elaborate'
          )
          : false,
        // Citations and table cell citations are NOT top-level DB columns — they live
        // inside `thought_process.engine.blocks` (block_type === 'citation'). Restore them
        // here so a document answer refetched from the server keeps its structured
        // citations (with stored geometry) instead of falling back to geometry-less
        // label parsing, which fabricates a "0%" score and paints no highlight.
        citations: isDocBotAnswer
          ? citationListFromThoughtProcess(thoughtProcess) || null
          : null,
        // The authoritative structured list. `extractDocumentSourceEntries`
        // reads this one; `citations` above is the label list, which cannot
        // carry a page, a chunk id or the stored geometry.
        citation_details: isDocBotAnswer
          ? citationDetailsFromThoughtProcess(thoughtProcess) || null
          : null,
        table_cell_citations: isDocBotAnswer
          ? tableCellCitationsFromThoughtProcess(thoughtProcess) || null
          : null,
        // The figures (diagrams, architecture pictures) that belong with this
        // answer. Like the citations, they are not a top-level DB column --
        // they live in `thought_process.engine.blocks` (block_type === 'figure').
        // Restoring them is what keeps a reloaded chat showing the diagram
        // instead of prose that talks about a diagram.
        figures: isDocBotAnswer
          ? figuresFromAnswerThoughtProcess(thoughtProcess) || null
          : null,
        answer_kind: answerKind,
        abstained: thoughtProcess.abstained === true || answerKind === 'not_available',
        chartData: msg.chart_data
          ? {
              ...normalizePersistedChartData(msg.chart_data),
              sql_query: msg.chart_data.sql_query || msg.thought_process?.sql || null
            }
          : null,
        chartSummary: msg.chart_summary ?? msg.metadata?.chart_summary ?? msg.thought_process?.chart_summary ?? null,
        claimVerification: normalizeClaimVerification(
          msg.claim_verification
            ?? msg.metadata?.claim_verification
            ?? msg.thought_process?.claim_verification,
        ),
        followUps: normalizeFollowUps(
          msg.follow_ups ?? msg.metadata?.follow_ups ?? msg.thought_process?.follow_ups,
        ),
        connectionId: msgConnectionId,
        originalSql: msg.thought_process?.sql || msg.chart_data?.sql_query || null,
        mongoCollection: msg.mongo_collection || msg.metadata?.mongo_collection || msg.thought_process?.mongo_collection || null,
        connectionType: msg.connection_type || msg.metadata?.connection_type || null,
        langsmithRunId: msg.thought_process?.langsmith_run_id || msg.langsmith_run_id || null,
        debugMessageId: msg.id ?? null,
        // Backend interrupt rows should carry the original user question in `prompt`
        // so plan approve / clarification resume survive a messages refetch.
        originalQuery: isUser ? null : (msg.prompt || msg.original_query || null),
        prompt: msg.prompt || null,
        plannerPayload,
        plannerAnswers: msg.planner_answers ?? msg.metadata?.planner_answers ?? null,
        // `planner_payload` is the persisted form of the live `interruptPayload`, so the
        // clarification card renders identically whether it came from the stream or the DB.
        interruptPayload: plannerPayload,
        interruptType: resolvedInterruptType,
        interruptReplyType,
        isClarification: ['clarification', 'grounding_empty'].includes(resolvedInterruptType),
        stepsLog: Array.isArray(msg.steps_log) && msg.steps_log.length > 0 ? msg.steps_log : null,
        feedback: msg.feedback && typeof msg.feedback === 'object'
          ? {
              feedback_type: msg.feedback.feedback_type === 'satisfied' || msg.feedback.feedback_type === 'not_satisfied'
                ? msg.feedback.feedback_type
                : null,
              comment: typeof msg.feedback.comment === 'string' ? msg.feedback.comment : null,
            }
          : null,
        timestamp: msg.created_at
      };
    });

    // Pair each interrupt with its own reply. Clarification answer "approved" must NOT
    // resolve a later plan_approval (that bug cleared the Query Plan card on refetch).
    const paired = dropOrphanControlReplies(
      dropConsecutiveDuplicateUserMessages(mapped),
    ).map((msg) => ({ ...msg }));
    const claimedUserIdx = new Set();

    // Pass 1: typed replies (interrupt_type stored on the user row).
    paired.forEach((msg, index) => {
      if (msg.type !== 'bot' || !msg.interruptType) return;
      for (let j = index + 1; j < paired.length; j += 1) {
        const later = paired[j];
        if (later.type !== 'user' || !later.interruptReplyType) continue;
        if (later.interruptReplyType !== msg.interruptType) continue;
        if (claimedUserIdx.has(j)) continue;
        claimedUserIdx.add(j);
        paired[index] = {
          ...msg,
          interruptResolved: true,
          interruptAnswer: later.plannerAnswers ?? later.content ?? null,
        };
        return;
      }
    });

    // Pass 2: legacy untyped replies — only the next user before another interrupt.
    paired.forEach((msg, index) => {
      if (msg.type !== 'bot' || !msg.interruptType || msg.interruptResolved) return;
      for (let j = index + 1; j < paired.length; j += 1) {
        const later = paired[j];
        if (later.type === 'bot' && later.interruptType) break;
        if (later.type !== 'user') continue;
        if (later.interruptReplyType || claimedUserIdx.has(j)) continue;
        claimedUserIdx.add(j);
        paired[index] = {
          ...msg,
          interruptResolved: true,
          interruptAnswer: later.plannerAnswers ?? later.content ?? null,
        };
        return;
      }
    });
    const withDocumentPrompts = paired.map((msg, index, list) => {
      if (!msg.documentAnswer || msg.documentQuery || msg.prompt) return msg;
      if (msg.abstained || msg.answer_kind === 'not_available') return msg;
      for (let j = index - 1; j >= 0; j -= 1) {
        const prior = list[j];
        if (prior?.type === 'user' && String(prior.content || '').trim()) {
          const userQuery = String(prior.content).trim();
          // Skip "Elaborate" bubbles — walk further for the real document question.
          if (/^elaborate$/i.test(userQuery)) continue;
          return { ...msg, documentQuery: userQuery, prompt: userQuery };
        }
        if (prior?.type === 'bot' && !prior?.interruptType) break;
      }
      return msg;
    });

    return dropOrphanControlReplies(dedupeInterruptQuestionBubbles(withDocumentPrompts));
  }, [sessionMessagesData, effectiveSessionId, connections, sessionConnectionId, effectiveConnectionId]);

  // Memoize welcome messages to prevent unnecessary re-renders
  const welcomeMessages = useMemo(() => ({
    session: {
      id: 1,
      type: 'bot',
      content: '',
      timestamp: new Date()
    },
    noSession: {
      id: 1,
      type: 'bot',
      content: '',
      timestamp: new Date()
    }
  }), []);

  // If we navigated here from sidebar search with a focus message,
  // call the context endpoint to get focus_page, then load the normal
  // paginated history for that page and scroll to focus_message_id.
  useEffect(() => {
    if (editMode) return;

    const focusMessageId = location?.state?.focusMessageId;
    const focusPageHint = location?.state?.focusPageHint;
    const useContext = location?.state?.useContext;
    const sessionIdFromRoute = sessionId ? parseInt(sessionId) : null;

    if (!useContext || !focusMessageId || !sessionIdFromRoute) return;

    let cancelled = false;
    isJumpingToMessageRef.current = true;
    focusMessageIdRef.current = focusMessageId;

    if (clearJumpTimeoutRef.current) {
      clearTimeout(clearJumpTimeoutRef.current);
      clearJumpTimeoutRef.current = null;
    }

    // Clear the navigation state so refresh/back doesn't keep re-triggering this.
    navigate(location.pathname, { replace: true, state: {} });

    (async () => {
      try {
        setIsTransitioningSession(true);
        const result = await fetchChatMessageContext({
          sessionId: sessionIdFromRoute,
          messageId: focusMessageId,
          before: 15,
          after: 15,
          page_size: 30,
        }).unwrap();

        if (cancelled) return;

        const nextFocusId = result?.focus_message_id ?? focusMessageId;
        const nextFocusPage = result?.focus_page ?? focusPageHint ?? 1;

        focusMessageIdRef.current = nextFocusId;
        setCurrentPage(nextFocusPage);

        // Safety: if scroll can't happen (pagination mismatch, etc), don't get stuck.
        clearJumpTimeoutRef.current = setTimeout(() => {
          isJumpingToMessageRef.current = false;
          focusMessageIdRef.current = null;
        }, 4500);
      } catch (e) {
        isJumpingToMessageRef.current = false;
        setIsTransitioningSession(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [editMode, fetchChatMessageContext, location, navigate, sessionId]);

  // After normal paginated history loads, scroll to the focused message.
  useEffect(() => {
    const focusId = focusMessageIdRef.current;
    if (!focusId) return;
    if (!Array.isArray(messages) || messages.length === 0) return;
    if (!messages.some((m) => m?.id === focusId)) return;

    // Mark as programmatic so scroll-based loaders don't hijack the position.
    isProgrammaticScrollRef.current = true;

    const el = document.getElementById(`chat-message-${focusId}`);
    if (el) {
      el.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }

    // Allow other scroll handlers to resume shortly after.
    setTimeout(() => {
      isProgrammaticScrollRef.current = false;
    }, 200);

    isJumpingToMessageRef.current = false;
    focusMessageIdRef.current = null;
    if (clearJumpTimeoutRef.current) {
      clearTimeout(clearJumpTimeoutRef.current);
      clearJumpTimeoutRef.current = null;
    }
  }, [messages]);

  // Listen for session change event from sidebar (immediate)
  useEffect(() => {
    const handleSessionChanging = (event) => {
      const nextSessionId = event?.detail?.sessionId;
      if (nextSessionId === effectiveSessionId) return;
      setIsTransitioningSession(true);
      setNlSqlDebugTarget(null);
    };

    window.addEventListener('chatSessionChanging', handleSessionChanging);
    return () => {
      window.removeEventListener('chatSessionChanging', handleSessionChanging);
    };
  }, [effectiveSessionId]);

  const resetTransientChatState = useCallback((options = {}) => {
    const { abortStream = true, clearMessages = false } = options;
    streamGenerationRef.current += 1;
    if (abortStream && activeStreamAbortControllerRef.current) {
      activeStreamAbortControllerRef.current.abort();
      activeStreamAbortControllerRef.current = null;
    }
    isProcessingRef.current = false;
    setIsLoading(false);
    setHasRenderedResponseForRequest(false);
    setActiveInterrupt(null);
    setPhaseGroups([]);
    setPipelineDuration(null);
    setIsPipelineOpen(false);
    setFollowupSuggestions([]);
    setMavenRestriction(null);
    messageQueueRef.current = [];
    setMessageQueue([]);
    if (pipelineStartRef.current != null) pipelineStartRef.current = null;
    if (clearMessages) {
      const blank = [welcomeMessages.noSession];
      setMessages(blank);
      previousMessagesRef.current = blank;
      setIsAwaitingNewSessionMessages(false);
      setPendingNewSessionId(null);
    }
  }, [welcomeMessages]);

  useEffect(() => {
    const handleNewChatRequested = () => {
      isCreatingSessionRef.current = false;
      justCreatedSessionRef.current = false;
      createdSessionIdRef.current = null;
      resetTransientChatState({ abortStream: true, clearMessages: true });
    };
    window.addEventListener('chatNewChatRequested', handleNewChatRequested);
    return () => {
      window.removeEventListener('chatNewChatRequested', handleNewChatRequested);
    };
  }, [resetTransientChatState]);

  // Detect session change immediately and show loader
  useEffect(() => {
    if (editMode) return;

    const isSelfCreateNavigate = justCreatedSessionRef.current
      && effectiveSessionId != null
      && String(effectiveSessionId) === String(createdSessionIdRef.current);

    if (!isSelfCreateNavigate) {
      if (activeStreamAbortControllerRef.current) {
        streamGenerationRef.current += 1;
        activeStreamAbortControllerRef.current.abort();
        activeStreamAbortControllerRef.current = null;
      }
      isProcessingRef.current = false;
      setIsLoading(false);
    }

    // If this session change was triggered by the first-message session creation,
    // skip wiping pipeline/followup state so the user sees their result uninterrupted.
    if (justCreatedSessionRef.current) {
      justCreatedSessionRef.current = false;
      previousSessionIdRef.current = effectiveSessionId;
      return;
    }

    if (effectiveSessionId !== previousSessionIdRef.current && previousSessionIdRef.current !== null) {
      setIsTransitioningSession(true);
    }
    previousSessionIdRef.current = effectiveSessionId;

    // Keep the ref in sync so async streaming callbacks can read the current session.
    effectiveSessionIdRef.current = effectiveSessionId;

    // Clear transient AI state whenever the session changes (including new chat)
    setPhaseGroups([]);
    setPipelineDuration(null);
    setIsPipelineOpen(false);
    setFollowupSuggestions([]);
    setActiveInterrupt(null);
    setNlSqlDebugTarget(null);
    setFeedbackStatusByMessageId({});
    if (!effectiveSessionId) {
      const blank = [welcomeMessages.noSession];
      setMessages(blank);
      previousMessagesRef.current = blank;
    }
  }, [effectiveSessionId, editMode, welcomeMessages]);

  // Load messages from session when session changes (but not in edit mode)
  useEffect(() => {
    if (editMode) {
      return;
    }

    // While waiting for the newly created session's first messages response,
    // keep showing skeleton and avoid interim state swaps.
    if (isAwaitingNewSessionMessages) {
      return;
    }

    let newMessages;
    if (effectiveSessionId && formattedSessionMessages) {
      if (currentPage === 1) {
        newMessages = mergeServerAndLocalMessages(
          formattedSessionMessages,
          Array.isArray(previousMessagesRef.current) ? previousMessagesRef.current : [],
        );
      } else if (sessionMessagesData?.pagination?.page === currentPage) {
        // When jumping from search, we just want the focused page window.
        // Otherwise, keep your existing "append older pages" behavior.
        if (isJumpingToMessageRef.current) {
          newMessages = formattedSessionMessages;
        } else {
          // Only merge when API response actually matches the page we requested
          const previousMessages = Array.isArray(previousMessagesRef.current)
            ? previousMessagesRef.current
            : [];
          newMessages = dropOrphanControlReplies(
            dropConsecutiveDuplicateUserMessages(
              dedupeMessagesById([...formattedSessionMessages, ...previousMessages]),
            ),
          );
        }
      } else {
        // API hasn't responded with the new page yet — wait, don't touch messages
        return;
      }
      setIsTransitioningSession(false);
    } else if (effectiveSessionId && !formattedSessionMessages && currentPage === 1) {
      if (isLoadingSessionMessages) {
        return;
      }
      newMessages = [welcomeMessages.session];
      setIsTransitioningSession(false);
    } else if (!effectiveSessionId) {
      newMessages = [welcomeMessages.noSession];
      setIsTransitioningSession(false);
    }

    if (newMessages && newMessages !== previousMessagesRef.current) {
      if (isProcessingRef.current) {
        return;
      }
      const previousMessages = Array.isArray(previousMessagesRef.current) ? previousMessagesRef.current : [];
      const hydratedMessages = newMessages.map((msg) => {
        // Transient UI fields (clarificationOptions, interrupt state) are not persisted in the DB.
        // When server messages replace local state, carry these fields over from the local copy.
        if (msg?.type !== 'bot') return msg;

        const priorMatchById = previousMessages.find((prev) => (
          prev?.type === 'bot' && String(prev.id) === String(msg.id)
        ));
        const priorMatch = priorMatchById || previousMessages.find((prev) => {
          if (prev?.type !== 'bot') return false;
          if (prev.content && prev.content === msg.content) return true;
          // Plan bubbles often differ in placeholder content between FE/BE — match on plan md.
          if (
            prev.interruptType
            && msg.interruptType
            && prev.interruptType === msg.interruptType
            && (prev.interruptType === 'plan_approval' || prev.interruptType === 'plan_preview')
            && interruptContentKey(prev) === interruptContentKey(msg)
            && interruptContentKey(prev) !== `${prev.interruptType}:plan`
          ) {
            return true;
          }
          return false;
        });
        if (!priorMatch) return msg;
        const sameMessageId = Boolean(priorMatchById);

        const patch = {};

        // Clarification option chips + selected state
        if (
          !Array.isArray(msg?.clarificationOptions) &&
          Array.isArray(priorMatch?.clarificationOptions) &&
          priorMatch.clarificationOptions.length > 0
        ) {
          patch.clarificationOptions = priorMatch.clarificationOptions;
        }
        if (priorMatch?.selectedClarification != null) {
          patch.selectedClarification = priorMatch.selectedClarification;
        }
        if (priorMatch?.clarificationLocked) {
          patch.clarificationLocked = true;
        }

        // Interrupt card state — never overwrite a good originalQuery with null from
        // a server row that only stored the plan text.
        if (priorMatch?.interruptType || priorMatch?.interruptPayload || priorMatch?.plannerPayload) {
          patch.interruptType = msg.interruptType || priorMatch.interruptType;
          patch.streamSessionId = msg.streamSessionId || priorMatch.streamSessionId;
          patch.originalQuery =
            msg.originalQuery
            || msg.prompt
            || priorMatch.originalQuery
            || priorMatch.prompt
            || null;
          patch.originalChatHistory = priorMatch.originalChatHistory;
          const bestPayload = pickRicherInterruptPayload(
            msg.interruptPayload || msg.plannerPayload,
            priorMatch.interruptPayload || priorMatch.plannerPayload,
          );
          if (bestPayload) {
            patch.interruptPayload = bestPayload;
            patch.plannerPayload = bestPayload;
          }
          // A resolution recorded on either side wins — the server derives it from the
          // reply that follows, the local copy from the submit that just happened.
          patch.interruptResolved = Boolean(msg.interruptResolved || priorMatch.interruptResolved);
          if (!msg.interruptAnswer && priorMatch.interruptAnswer) {
            patch.interruptAnswer = priorMatch.interruptAnswer;
          }
          const mergedType = patch.interruptType || bestPayload?.type;
          if (mergedType === 'plan_clarification') {
            patch.content = '';
          }
        } else if (!msg.originalQuery && (priorMatch?.originalQuery || priorMatch?.prompt)) {
          patch.originalQuery = priorMatch.originalQuery || priorMatch.prompt;
        }

        // Sticky clarification flag — survives option-chip clear + mid-session refetch
        if (priorMatch?.isClarification) {
          patch.isClarification = true;
        }

        // SQL captured during the live stream (not persisted for text answers)
        if (!msg.originalSql && priorMatch?.originalSql) {
          patch.originalSql = priorMatch.originalSql;
        }

        // Claim evidence UI — wiped on session refetch unless carried over / persisted
        if (!msg.claimVerification && priorMatch?.claimVerification) {
          patch.claimVerification = priorMatch.claimVerification;
        }
        if (!msg.chartSummary && priorMatch?.chartSummary) {
          patch.chartSummary = priorMatch.chartSummary;
        }
        if (!msg.followUps && priorMatch?.followUps) {
          patch.followUps = priorMatch.followUps;
        }

        if (priorMatch?.documentAnswer) {
          patch.documentAnswer = true;
        }
        if (!msg.documentQuery && priorMatch?.documentQuery) {
          patch.documentQuery = priorMatch.documentQuery;
        }
        if (priorMatch?.answer_kind && !msg.answer_kind) {
          patch.answer_kind = priorMatch.answer_kind;
        }
        if (priorMatch?.abstained && !msg.abstained) {
          patch.abstained = true;
        }
        // Only smear elaborate flags/content across the *same* message id.
        // Content-equality matches can otherwise rewrite an earlier short answer.
        if (sameMessageId && (priorMatch?.documentElaborating || priorMatch?.documentElaborated)) {
          if (priorMatch.content && priorMatch.content !== msg.content) {
            patch.content = priorMatch.content;
          }
          patch.citations = priorMatch.citations ?? msg.citations;
          patch.chunk_ids = priorMatch.chunk_ids ?? msg.chunk_ids;
          patch.table_cell_citations = priorMatch.table_cell_citations ?? msg.table_cell_citations;
          patch.figures = priorMatch.figures ?? msg.figures;
          patch.documentElaborated = priorMatch.documentElaborated ?? msg.documentElaborated;
          patch.documentDetailLevel = priorMatch.documentDetailLevel ?? msg.documentDetailLevel;
          patch.documentElaborating = priorMatch.documentElaborating ?? false;
        } else if (sameMessageId && priorMatch?.documentDetailLevel) {
          patch.documentDetailLevel = msg.documentDetailLevel ?? priorMatch.documentDetailLevel;
        }

        // Keep optimistic local feedback if the server payload hasn't caught up yet
        if (!msg.feedback && priorMatch?.feedback?.feedback_type) {
          patch.feedback = priorMatch.feedback;
        }

        return Object.keys(patch).length > 0 ? { ...msg, ...patch } : msg;
      });

      setMessages(hydratedMessages);
      previousMessagesRef.current = hydratedMessages;

      // Restore activeInterrupt only when needed. Never reopen a card the user already
      // answered, and never clear mid-submit (refetch races caused flicker / auto-resume).
      // Prefer last *pending* interrupt in the list — last message may be the user reply
      // ("approved") while plan_approval is still waiting further up / after merge.
      const lastPendingInterrupt = [...hydratedMessages].reverse().find((msg) => (
        msg?.type === 'bot'
        && msg?.interruptType
        && !msg?.interruptResolved
      ));
      const lastIsPendingInterrupt = Boolean(lastPendingInterrupt);

      setActiveInterrupt((prev) => {
        if (isProcessingRef.current) {
          // Mid resume — keep in-memory interrupt; only refresh originalQuery if missing.
          if (!prev) return prev;
          if (prev.originalQuery) return prev;
          const restoredQuery = String(
            lastPendingInterrupt?.originalQuery
            || lastPendingInterrupt?.prompt
            || findLastUserQuery(hydratedMessages)
            || '',
          ).trim();
          return restoredQuery ? { ...prev, originalQuery: restoredQuery } : prev;
        }

        if (prev?.resolved) {
          if (lastIsPendingInterrupt) {
            const sameId = String(prev.botMessageId) === String(lastPendingInterrupt.id);
            const sameCard = sameId || (
              prev.interruptType === lastPendingInterrupt.interruptType
              && String(prev.messageContent || '').trim() === String(lastPendingInterrupt.content || '').trim()
            );
            // Same card after id remap / refetch — keep resolved, sync id.
            if (sameCard) {
              return { ...prev, botMessageId: lastPendingInterrupt.id };
            }
            // New pending interrupt after the one the user already answered.
            return {
              botMessageId: lastPendingInterrupt.id,
              messageContent: lastPendingInterrupt.content,
              interruptType: lastPendingInterrupt.interruptType,
              interruptPayload: lastPendingInterrupt.interruptPayload ?? lastPendingInterrupt.plannerPayload,
              streamSessionId: lastPendingInterrupt.streamSessionId || null,
              originalQuery: String(
                lastPendingInterrupt.originalQuery
                || lastPendingInterrupt.prompt
                || prev.originalQuery
                || findLastUserQuery(hydratedMessages)
                || '',
              ).trim() || null,
              resolved: false,
            };
          }
          return null;
        }

        if (!lastIsPendingInterrupt) {
          return null;
        }

        const sameCard = prev
          && (
            String(prev.botMessageId) === String(lastPendingInterrupt.id)
            || (
              prev.interruptType === lastPendingInterrupt.interruptType
              && String(prev.messageContent || '').trim() === String(lastPendingInterrupt.content || '').trim()
            )
          );
        return {
          botMessageId: lastPendingInterrupt.id,
          messageContent: lastPendingInterrupt.content,
          interruptType: lastPendingInterrupt.interruptType,
          interruptPayload: lastPendingInterrupt.interruptPayload ?? lastPendingInterrupt.plannerPayload,
          streamSessionId: lastPendingInterrupt.streamSessionId || (sameCard ? prev?.streamSessionId : null),
          originalQuery: String(
            lastPendingInterrupt.originalQuery
            || lastPendingInterrupt.prompt
            || (sameCard ? prev?.originalQuery : '')
            || findLastUserQuery(hydratedMessages)
            || '',
          ).trim() || null,
          resolved: false,
        };
      });

      const newChartTypes = {};
      hydratedMessages.forEach(message => {
        if (message.chartData && message.chartData.type) {
          newChartTypes[message.id] = message.chartData.type;
        }
      });
      setMessageChartTypes(prev => ({ ...prev, ...newChartTypes }));
    }
  }, [
    formattedSessionMessages,
    sessionMessagesData,
    effectiveSessionId,
    editMode,
    welcomeMessages,
    currentPage,
    dedupeMessagesById,
    mergeServerAndLocalMessages,
    isLoadingSessionMessages,
    isAwaitingNewSessionMessages,
    pendingNewSessionId
  ]);

  // Reset previous messages ref when edit mode changes
  useEffect(() => {
    if (editMode) {
      previousMessagesRef.current = null;
    }
  }, [editMode]);

  // Reset loading state when session changes (but not during session creation)
  useEffect(() => {
    if (!isCreatingSessionRef.current && !isJumpingToMessageRef.current) {
      setIsLoading(false);
      setCurrentPage(1);
      setHasMoreMessages(false);
      userScrolledUpRef.current = false;
    }
  }, [effectiveSessionId]);

  const handleSaveChart = async (chartData, saveType = 'dashboard') => {
    setChartToSave(chartData);

    if (saveType === 'report') {
      const title = chartData.title || 'Untitled Report';
      setReportName(title);
      setShowReportModal(true);
    } else {
      setShowDashboardModal(true);
    }
  };

  const handleSaveAsReport = async (chartData) => {
    setChartToSave(chartData);
    const title = chartData.title || 'Untitled Report';
    setReportName(title);
    setShowReportModal(true);
  };

  const handleDownloadMessagePdf = async (message) => {
    const messageId = message?.id;
    if (!messageId || isClientOptimisticMessageId(messageId)) {
      setNotification({
        type: 'error',
        message: 'Wait until this answer finishes saving, then download the PDF.'
      });
      setTimeout(() => setNotification(null), 2500);
      return;
    }

    try {
      setDownloadingPdfByMessageId((prev) => ({ ...prev, [messageId]: true }));
      const response = await authenticatedFetch(
        `${API_BASE_URL}/chat-messages/${messageId}/export/pdf`,
        { method: 'GET' }
      );

      if (!response.ok) {
        throw new Error(`Failed to download PDF (${response.status})`);
      }

      const blob = await response.blob();
      const blobUrl = window.URL.createObjectURL(blob);
      const link = document.createElement('a');
      const defaultFilename = `chat-message-${messageId}.pdf`;

      link.href = blobUrl;
      link.download = defaultFilename;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      window.URL.revokeObjectURL(blobUrl);
    } catch (error) {
      console.error('Error downloading chat message PDF:', error);
      setNotification({
        type: 'error',
        message: error?.message || 'Failed to download chat PDF.'
      });
      setTimeout(() => setNotification(null), 3000);
    } finally {
      setDownloadingPdfByMessageId((prev) => ({ ...prev, [messageId]: false }));
    }
  };


  const handleConfirmSaveChart = async () => {
    if (saveOption === 'existing' && !selectedDashboard) {
      setNotification({
        type: 'error',
        message: 'Please select a dashboard to save the chart to.'
      });
      setTimeout(() => setNotification(null), 2000);
      return;
    }

    if (saveOption === 'new' && !newDashboardName.trim()) {
      setNotification({
        type: 'error',
        message: 'Please enter a name for the new dashboard.'
      });
      setTimeout(() => setNotification(null), 3000);
      return;
    }

    if (!chartToSave) {
      setNotification({
        type: 'error',
        message: 'No chart data to save.'
      });
      setTimeout(() => setNotification(null), 3000);
      return;
    }

    try {
      const validatedChartData = {
        prompt: chartToSave.prompt || chartToSave.title || 'Generated Chart',
        chart_type: chartToSave.chart_type || chartToSave.type || 'bar',
        chart_data: chartToSave.chart_data || chartToSave,
        connection_id: chartToSave.connection_id || effectiveConnectionId,
        table_name: chartToSave.table_name || '',
        title: chartToSave.title || chartToSave.prompt || 'Untitled Chart',
        sql_query: chartToSave.sql_query || null
      };

      if (!validatedChartData.connection_id) {
        setNotification({
          type: 'error',
          message: 'Connection ID is required to save the chart.'
        });
        setTimeout(() => setNotification(null), 2000);
        return;
      }

      const result = await saveChart(validatedChartData).unwrap();

      let targetDashboard = selectedDashboard;
      let isNewDashboard = false;

      if (saveOption === 'new') {
        try {
          const newDashboard = await createDashboard({
            name: newDashboardName.trim(),
            description: newDashboardDescription.trim() || '',
            layout_config: {
              grid: "12-column",
              breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
            }
          }).unwrap();

          targetDashboard = newDashboard;
          isNewDashboard = true;
        } catch (dashboardCreateError) {
          console.error('Failed to create new dashboard:', dashboardCreateError);
          setNotification({
            type: 'error',
            message: 'Failed to create new dashboard. Please try again.'
          });
          setTimeout(() => setNotification(null), 2000);
          return;
        }
      }

      try {
        const normalizedChartType = String(
          chartToSave.chart_type || (chartToSave.chart_data && chartToSave.chart_data.type) || 'bar'
        ).toLowerCase();
        const widgetType = (normalizedChartType === 'metric' || normalizedChartType === 'gauge')
          ? 'metric'
          : 'chart';

        const newWidget = {
          chart_id: result.id,
          widget_type: widgetType,
          title: chartToSave.title || chartToSave.prompt || 'Untitled Chart',
          position_x: 0,
          position_y: 0,
          width: widgetType === 'metric' ? 4 : 6,
          height: widgetType === 'metric' ? 2 : 4,
          widget_config: {
            chart_type: normalizedChartType,
            show_legend: true,
            size_preset: 'medium',
            chart_data: {
              sql_query: chartToSave.sql_query || null
            }
          }
        };

        const dashboardSaveRequest = {
          dashboard_id: targetDashboard.id,
          name: targetDashboard.name,
          description: targetDashboard.description || '',
          layout_config: targetDashboard.layout_config || {
            grid: "12-column",
            breakpoints: { lg: 1200, md: 996, sm: 768, xs: 480 }
          },
          widgets: [...(targetDashboard.widgets || []), newWidget]
        };

        await saveToDashboardFromChat(dashboardSaveRequest).unwrap();

        window.dispatchEvent(new CustomEvent('newWidgetFromChat', {
          detail: {
            type: 'NEW_WIDGET_FROM_CHAT',
            widgetData: newWidget
          }
        }));
      } catch (dashboardError) {
        console.error('Failed to add chart to dashboard:', dashboardError);
        const detail = dashboardError?.data?.detail || dashboardError?.detail || dashboardError?.message || '';
        const isPermissionError = String(detail).toLowerCase().includes('insufficient permissions');
        setNotification({
          type: 'error',
          message: isPermissionError ? (detail || "You don't have permission to add to this dashboard.") : 'Chart saved but could not add to dashboard. Please try again.'
        });
        setTimeout(() => setNotification(null), 3000);
        setShowDashboardModal(false);
        setSelectedDashboard(null);
        setChartToSave(null);
        setSaveOption('existing');
        setNewDashboardName('');
        setNewDashboardDescription('');
        return;
      }

      setNotification({
        type: 'success',
        message: `Chart saved and added to "${targetDashboard.name}" dashboard successfully! 🎉 ${isNewDashboard ? 'Redirecting to your new dashboard...' : 'You can now view it in your dashboard.'}`
      });

      setShowDashboardModal(false);
      setSelectedDashboard(null);
      setChartToSave(null);
      setSaveOption('existing');
      setNewDashboardName('');
      setNewDashboardDescription('');

      if (isNewDashboard && targetDashboard.id) {
        setTimeout(() => {
          navigate(`/dashboard/${targetDashboard.id}`);
        }, 1500);
      } else {
        setTimeout(() => setNotification(null), 2000);
      }
    } catch (error) {
      console.error('Error saving chart:', error);

      setNotification({
        type: 'error',
        message: 'Failed to save chart. Please try again.'
      });

      setTimeout(() => setNotification(null), 2000);
    }
  };

  const handleCancelSaveChart = () => {
    setShowDashboardModal(false);
    setSelectedDashboard(null);
    setChartToSave(null);
    setSaveOption('existing');
    setNewDashboardName('');
    setNewDashboardDescription('');
  };

  const handleConfirmSaveReport = async () => {
    if (!reportName.trim() || !chartToSave) {
      setNotification({
        type: 'error',
        message: 'Please provide a name for the report.'
      });
      setTimeout(() => setNotification(null), 2000);
      return;
    }

    try {
      const validatedChartData = {
        prompt: chartToSave.prompt || chartToSave.title || 'Generated Chart',
        chart_type: chartToSave.chart_type || chartToSave.type || 'bar',
        chart_data: chartToSave.chart_data || chartToSave,
        connection_id: chartToSave.connection_id || effectiveConnectionId,
        table_name: chartToSave.table_name || '',
        title: chartToSave.title || chartToSave.prompt || 'Untitled Chart',
        sql_query: chartToSave.sql_query || null
      };

      if (!validatedChartData.connection_id) {
        setNotification({
          type: 'error',
          message: 'Connection ID is required to save the chart.'
        });
        setTimeout(() => setNotification(null), 2000);
        return;
      }

      const chartResult = await saveChart(validatedChartData).unwrap();

      const reportData = {
        name: reportName.trim(),
        description: reportDescription.trim() || '',
        chart_id: chartResult.id
      };

      const reportResult = await createReport(reportData).unwrap();

      setNotification({
        type: 'success',
        message: `Report "${reportName}" created successfully! 🎉 You can now view it in the Reports section.`
      });

      setShowReportModal(false);
      setReportName('');
      setReportDescription('');
      setChartToSave(null);

      setTimeout(() => setNotification(null), 2000);
    } catch (error) {
      console.error('Error creating report:', error);

      setNotification({
        type: 'error',
        message: 'Failed to create report. Please try again.'
      });

      setTimeout(() => setNotification(null), 2000);
    }
  };

  const handleCancelSaveReport = () => {
    setShowReportModal(false);
    setReportName('');
    setReportDescription('');
    setChartToSave(null);
  };

  const remapOptimisticMessageId = (fromId, toId) => {
    if (fromId == null || toId == null || fromId === toId) return;
    setMessages((prev) => {
      const next = prev.map((m) => (m.id === fromId ? { ...m, id: toId } : m));
      previousMessagesRef.current = next;
      return next;
    });
    setMessageChartTypes((prev) => {
      if (!(fromId in prev) && !(String(fromId) in prev)) return prev;
      const next = { ...prev };
      const val = next[fromId] ?? next[String(fromId)];
      delete next[fromId];
      delete next[String(fromId)];
      next[toId] = val;
      return next;
    });
    setActiveInterrupt((prev) => (
      prev?.botMessageId === fromId ? { ...prev, botMessageId: toId } : prev
    ));
    setExpandedChartMessage((prev) => (
      prev?.id === fromId ? { ...prev, id: toId } : prev
    ));
    setDownloadingPdfByMessageId((prev) => {
      if (!(fromId in prev)) return prev;
      const next = { ...prev };
      next[toId] = next[fromId];
      delete next[fromId];
      return next;
    });
  };

  const handleChartTypeChange = async (messageId, newType) => {
    if (!messageId) return;

    const normalizedType = String(newType || '').trim().toLowerCase();
    if (!normalizedType) return;

    const previousType = messageChartTypes[messageId];

    // Optimistic UI update
    setMessageChartTypes(prev => ({
      ...prev,
      [messageId]: normalizedType
    }));

    if (!effectiveSessionId) return;
    if (isClientOptimisticMessageId(messageId)) {
      return;
    }

    try {
      await authenticatedFetchJson(
        `${API_BASE_URL}/chat-sessions/${effectiveSessionId}/messages/${messageId}/chart-type`,
        {
          method: 'PUT',
          body: JSON.stringify({ chart_type: normalizedType })
        }
      );
    } catch (error) {
      console.error('Failed to update chart type for chat message:', error);
      setMessageChartTypes(prev => ({
        ...prev,
        [messageId]: previousType || 'bar'
      }));
      setNotification({
        type: 'error',
        message: error?.message || 'Failed to update chart type.'
      });
      setTimeout(() => setNotification(null), 2500);
    }
  };

  const handleChartAxesChange = async (messageId, xAxis, yAxis) => {
    if (!messageId) return;

    const previousMessage = messages.find((msg) => msg.id === messageId);
    const previousChartData = previousMessage?.chartData || null;
    const previousXAxisLabel = previousChartData?.x_axis_label || previousChartData?.x_axis || '';
    const previousYAxisLabel = previousChartData?.y_axis_label || previousChartData?.y_axis || '';

    // Optimistic UI update
    setMessages((prev) =>
      prev.map((msg) =>
        msg.id === messageId && msg.chartData
          ? {
              ...msg,
              chartData: {
                ...msg.chartData,
                x_axis_label: xAxis || msg.chartData.x_axis_label || msg.chartData.x_axis,
                y_axis_label: yAxis || msg.chartData.y_axis_label || msg.chartData.y_axis
              }
            }
          : msg
      )
    );

    setExpandedChartMessage((prev) =>
      prev?.id === messageId && prev.chartData
        ? {
            ...prev,
            chartData: {
              ...prev.chartData,
              x_axis_label: xAxis || prev.chartData.x_axis_label || prev.chartData.x_axis,
              y_axis_label: yAxis || prev.chartData.y_axis_label || prev.chartData.y_axis
            }
          }
        : prev
    );

    if (!effectiveSessionId) return;
    if (isClientOptimisticMessageId(messageId)) {
      return;
    }

    try {
      const response = await authenticatedFetchJson(
        `${API_BASE_URL}/chat-sessions/${effectiveSessionId}/messages/${messageId}/chart-axes`,
        {
          method: 'PUT',
          body: JSON.stringify({
            x_axis: xAxis,
            y_axis: yAxis
          })
        }
      );

      if (response?.chart_data) {
        const updatedXAxisLabel = response.chart_data.x_axis_label ?? response.chart_data.x_axis ?? xAxis;
        const updatedYAxisLabel = response.chart_data.y_axis_label ?? response.chart_data.y_axis ?? yAxis;
        setMessages((prev) =>
          prev.map((msg) =>
            msg.id === messageId && msg.chartData
              ? {
                  ...msg,
                  chartData: {
                    ...msg.chartData,
                    x_axis_label: updatedXAxisLabel,
                    y_axis_label: updatedYAxisLabel
                  }
                }
              : msg
          )
        );

        setExpandedChartMessage((prev) =>
          prev?.id === messageId && prev.chartData
            ? {
                ...prev,
                chartData: {
                  ...prev.chartData,
                  x_axis_label: updatedXAxisLabel,
                  y_axis_label: updatedYAxisLabel
                }
              }
            : prev
        );
      }
    } catch (error) {
      console.error('Failed to update chart axes for chat message:', error);

      // Rollback optimistic update
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId && msg.chartData
            ? {
                ...msg,
                chartData: {
                  ...msg.chartData,
                x_axis_label: previousXAxisLabel,
                y_axis_label: previousYAxisLabel
                }
              }
            : msg
        )
      );
      setExpandedChartMessage((prev) =>
        prev?.id === messageId && prev.chartData
          ? {
              ...prev,
              chartData: {
                ...prev.chartData,
              x_axis_label: previousXAxisLabel,
              y_axis_label: previousYAxisLabel
              }
            }
          : prev
      );

      setNotification({
        type: 'error',
        message: error?.message || 'Failed to update chart axes.'
      });
      setTimeout(() => setNotification(null), 3000);
    }
  };

  const callBackendAPI = async (userMessage, resumeOptions = {}, attempt = 0) => {
    const {
      resumeAnswer = null,
      documentDetailLevel = 'standard',
      documentQuery = null,
      priorDocumentAnswer = null,
      priorDocumentChunkIds = null,
      markElaboratedMessageId = null,
      userMessageContent = null,
    } = resumeOptions;
    const retrievalQuery = String(documentQuery || userMessage || '').trim();

    try {
      if (!activeGroupId && (effectiveConnectionId == null || effectiveConnectionId === '')) {
        return { error: 'No active database connection. Please select a connection from the dropdown above.' };
      }

      const activeConn = connections.find((conn) => conn.id === effectiveConnectionId)
        || getCurrentConnection();
      if (isDocumentConnection(activeConn)) {
        const ingestStatus = liveDocumentIngest?.status ?? activeConn?.ingest_status;
        if (!isDocumentIngestComplete({ ...activeConn, ingest_status: ingestStatus })) {
          return {
            error: 'This document is still being processed. Wait until ingest completes before asking questions.',
          };
        }
      }

      const streamingUrl = `${API_BASE_URL}/chat/stream`;


      const streamSessionId = effectiveSessionId || createdSessionIdRef.current;
      streamSessionIdRef.current = streamSessionId;

      const isDocumentElaborate = String(documentDetailLevel || '').toLowerCase() === 'elaborate';
      const requestBody = buildChatStreamForm({
        message: asChatStreamMessage(resumeAnswer, userMessage),
        connectionId: activeGroupId ? null : effectiveConnectionId,
        groupId: activeGroupId || null,
        sessionId: streamSessionId,
        detailLevel: isDocumentElaborate ? 'elaborate' : null,
        priorAnswer: isDocumentElaborate ? priorDocumentAnswer : null,
        priorChunkIds: isDocumentElaborate ? priorDocumentChunkIds : null,
        userMessage: isDocumentElaborate
          ? (userMessageContent || DOCUMENT_ELABORATE_USER_TEXT)
          : null,
      });

      // Abort any existing stream and invalidate its generation so it cannot
      // auto-retry after we take over the abort controller.
      if (activeStreamAbortControllerRef.current) {
        streamGenerationRef.current += 1;
        activeStreamAbortControllerRef.current.abort();
        activeStreamAbortControllerRef.current = null;
      }
      activeStreamAbortControllerRef.current = new AbortController();
      const streamGen = streamGenerationRef.current;

      userScrolledUpRef.current = false;

      let finalPayload = null;
      let accumulatedAnswer = '';
      let accumulatedInsights = '';
      let answerBlocks = [];
      let receivedComplete = false;
      // Intent classified by the mini_explainer node (e.g. "learning"); used to
      // surface a "Pending review" badge on the rendered assistant message.
      let detectedIntent = null;
      const earlyAbortController = new AbortController();

      const closePipeline = () => {
        if (pipelineStartRef.current) {
          setPipelineDuration(Math.round((Date.now() - pipelineStartRef.current) / 1000));
        }
        setPhaseGroups(prev =>
          prev.map(g => ({
            ...g,
            isOpen: false,
            steps: g.steps.map(s => s.status === 'running' ? { ...s, status: 'done' } : s),
          }))
        );
      };

      const autoScroll = () => {
        if (userScrolledUpRef.current) return;
        isProgrammaticScrollRef.current = true;
        const { scrollHeight } = getPageScrollMetrics();
        const target = getScrollTarget();
        if (target) target.scrollTo({ top: scrollHeight, behavior: 'auto' });
        else window.scrollTo({ top: scrollHeight, behavior: 'auto' });
        setTimeout(() => { isProgrammaticScrollRef.current = false; }, 100);
      };

      await streamNlSql(streamingUrl, requestBody, {
        onSession: (packet) => {
          const sid = packet?.session_id;
          if (sid != null) {
            streamSessionIdRef.current = sid;
            if (!createdSessionIdRef.current) createdSessionIdRef.current = sid;
          }
        },
        onAnswerBlock: (packet) => {
          if (packet) answerBlocks.push(packet);
        },
        onThinking: (node, message, packet) => {
          if (!pipelineStartRef.current) pipelineStartRef.current = Date.now();
          const phaseKey = packet?.phase ?? (node ? NODE_TO_PHASE[node] : null);
          const title = packet?.title || message || '';
          if (!phaseKey || !title) { autoScroll(); return; }
          // Synthetic step id — stable per node so repeat thinking events just update
          const syntheticId = `thinking_${node}`;
          setPhaseGroups(prev => upsertStep(prev, phaseKey, {
            stepId: syntheticId,
            title: sanitizeActivityText(title),
            status: 'running',
            thoughtText: '',
            isOpen: false,
          }));
          autoScroll();
        },

        onReasoningStart: (node, _step, packet) => {
          if (!pipelineStartRef.current) pipelineStartRef.current = Date.now();
          const phaseKey = packet?.phase ?? (node ? NODE_TO_PHASE[node] : null);
          if (!phaseKey || !node) { autoScroll(); return; }
          // Proactively create the group and a placeholder step so tokens have somewhere to land
          const syntheticId = `thinking_${node}`;
          const title = packet?.title || '';
          setPhaseGroups(prev => upsertStep(prev, phaseKey, {
            stepId: syntheticId,
            title: sanitizeActivityText(title),
            status: 'running',
            thoughtText: '',
            isOpen: true,
          }));
          autoScroll();
        },

        onReasoningToken: (node, _step, content, _packet) => {
          // Stream the model's reasoning tokens into the matching node's step
          // so the thinking box shows real detail instead of generic milestones.
          if (!content || !node) { autoScroll(); return; }
          const syntheticId = `thinking_${node}`;
          setPhaseGroups(prev => appendNarration(prev, {
            syntheticId,
            content,
            open: true,
          }));
          autoScroll();
        },

        onToken: (content) => {
          accumulatedAnswer += content ?? '';
        },

        onInsightsToken: (content) => {
          accumulatedInsights += content ?? '';
        },

        onMiniExplainerComplete: (intent) => {
          detectedIntent = intent ?? null;
        },

        onStepStart: (stepId, description, packet) => {
          if (!pipelineStartRef.current) pipelineStartRef.current = Date.now();
          const phaseKey = packet?.phase ?? 'analysis';
          const title = packet?.title || description || '';
          setPhaseGroups(prev => upsertStep(prev, phaseKey, {
            stepId,
            title: sanitizeActivityText(title),
            status: 'running',
            thoughtText: '',
            isOpen: false,
          }));
          autoScroll();
        },

        onStepComplete: (stepId, resultSummary, packet) => {
          const title = packet?.title || resultSummary || '';
          const status = packet?.status === 'warning' || packet?.status === 'error' ? packet.status : 'done';
          setPhaseGroups(prev => completeStep(prev, stepId, {
            title: sanitizeActivityText(title),
            status,
          }));
        },

        onNodeComplete: (node, packet) => {
          const phaseKey = packet?.phase;
          const syntheticId = `thinking_${node}`;
          setPhaseGroups(prev => {
            let groups = prev;
            if (phaseKey && packet?.title) {
              // Backend sends node_complete (not thinking), so ensure the group exists here
              groups = upsertStep(groups, phaseKey, {
                stepId: syntheticId,
                title: sanitizeActivityText(packet.summary || packet.title),
                status: 'done',
                thoughtText: '',
                isOpen: false,
              });
              groups = updateGroup(groups, phaseKey, g => ({ ...g, subtitle: sanitizeActivityText(packet.title) }));
            } else if (node === 'sql_generator' && packet?.title) {
              groups = updateGroup(groups, 'generation', g => ({ ...g, subtitle: sanitizeActivityText(packet.title) }));
            }
            return groups.map(g => ({
              ...g,
              steps: g.steps.map(s => s.stepId === syntheticId ? { ...s, status: 'done' } : s),
            }));
          });
        },

        onGroundingComplete: (packet) => {
          if (packet?.title) {
            // investigation group may not exist yet when grounding_complete fires (before step_start)
            setPhaseGroups(prev => {
              const withGroup = ensureGroup(prev, 'investigation');
              return updateGroup(withGroup, 'investigation', g => ({ ...g, subtitle: sanitizeActivityText(packet.title) }));
            });
          }
        },

        onValidationDecision: (verdict, issues, packet) => {
          const phaseKey = packet?.phase ?? 'validation';
          const hasIssues = Array.isArray(issues) && issues.length > 0;
          setPhaseGroups(prev => {
            // validation group may not exist yet when validation_decision fires (before thinking for response_synthesizer)
            let groups = ensureGroup(prev, phaseKey);
            if (packet?.title) groups = updateGroup(groups, phaseKey, g => ({ ...g, subtitle: sanitizeActivityText(packet.title) }));
            return updateGroup(groups, phaseKey, g => {
              if (!g.steps.length) return g;
              return {
                ...g,
                steps: g.steps.map((s, idx) =>
                  idx === g.steps.length - 1 ? { ...s, status: hasIssues ? 'warning' : 'done' } : s
                ),
              };
            });
          });
        },

        // ⚠️ Primary result — carries the actual payload (text or chart).
        // claim_verification is optional metadata; status "repaired" is safe, not an error.
        onFinalAnswer: (payload, packet) => {
          // Normalize new endpoint field names to legacy field names used downstream.
          // New: response → content, query_result → data, chart_title → title
          // Prefer authoritative final payload content over streamed token buffer.
          const debugIds = extractDebugTraceIds(payload, packet);
          const allBlocks = [...answerBlocks, ...((packet?.blocks || payload?.blocks) || [])];
          const citationBlock = allBlocks
            .find((b) => b?.block_type === 'citation' || Array.isArray(b?.citations));
          // The figures that belong with this answer. They arrive either in the
          // payload (`figures`) or in a figure block on the stream -- and the
          // payload is the authoritative one when both are present.
          const figureBlock = allBlocks.find((b) => b?.block_type === 'figure' && Array.isArray(b?.figures));
          const resolvedFigures = normalizeFigures(
            payload?.figures || figureBlock?.figures || [],
          );
          const resolvedAnswerKind = packet?.answer_kind || payload?.answer_kind || null;
          const normalized = payload ? {
            ...payload,
            content: payload.content ?? payload.response ?? accumulatedAnswer,
            data: payload.data ?? payload.query_result,
            title: payload.title ?? payload.chart_title,
            claim_verification: normalizeClaimVerification(payload.claim_verification) ?? payload.claim_verification ?? {},
            chart_summary: payload.chart_summary ?? null,
            blocks: packet?.blocks || payload?.blocks || answerBlocks,
            answer_kind: resolvedAnswerKind,
            session_id: packet?.session_id || payload?.session_id,
            citations: payload.citations || citationBlock?.citations || [],
            figures: resolvedFigures,
            // The next questions the reader could ask about these documents.
            // Without them a document answer reads like a search result: the
            // text is there and there is nothing to click.
            follow_ups: normalizeFollowUps(payload?.follow_ups || payload?.followUps || []),
            documentAnswer: Boolean(isDocumentConnection(activeConn) || citationBlock),
            documentQuery: retrievalQuery || null,
            documentDetailLevel: documentDetailLevel || null,
            abstained: payload?.abstained === true
              || resolvedAnswerKind === 'not_available'
              || false,
            ...(debugIds.langsmithRunId ? { langsmith_run_id: debugIds.langsmithRunId } : {}),
            ...(debugIds.messageId != null ? { message_id: debugIds.messageId } : {}),
          } : payload;

          const insightsSection = accumulatedInsights
            ? `\n\n**Insights**\n\n${accumulatedInsights}`
            : '';

          if (normalized?.response_type === 'chart' || normalized?.response_type === 'table') {
            finalPayload = { ...normalized };
            if (insightsSection && finalPayload.content != null) {
              finalPayload.content = (finalPayload.content || '') + insightsSection;
            }
          } else {
            const payloadContent = normalized?.content ?? accumulatedAnswer;
            finalPayload = {
              response_type: 'answer',
              ...normalized,
              content: payloadContent + insightsSection,
            };
          }
          closePipeline();
        },

        onClarification: (question, options) => {
          finalPayload = { response_type: 'clarification', content: question, options: options ?? [] };
          closePipeline();
        },

        // New planner-agent interrupt (clarification form or plan approval)
        onInterruptRequest: (interruptType, payload, packet) => {
          console.log('[callBackendAPI] onInterruptRequest fired', { interruptType, payload, packet });

          // Keep payload as-is — overlay reads payload.question directly for simple clarification.
          const normalizedPayload = payload ?? {};

          finalPayload = {
            response_type: 'interrupt',
            interrupt_type: interruptType ?? 'clarification',
            payload: normalizedPayload,
            streamSessionId,
            originalQuery:
              packet?.original_query
              || normalizedPayload?.original_query
              || userMessage,
          };
          console.log('[callBackendAPI] finalPayload set to', finalPayload);
          closePipeline();
          earlyAbortController.abort();
        },

        onPlanMaxRevisions: () => {
          setNotification({ type: 'info', message: 'Maximum revisions reached — plan will auto-approve.' });
          setTimeout(() => setNotification(null), 4000);
        },

        onPlanGenerationError: () => {
          setNotification({ type: 'error', message: 'Plan revision failed. Please try again.' });
          setTimeout(() => setNotification(null), 4000);
        },

        onComplete: (packet) => {
          receivedComplete = true;
          const debugIds = extractDebugTraceIds(null, packet);
          if (finalPayload) {
            if (debugIds.langsmithRunId && !finalPayload.langsmith_run_id) {
              finalPayload.langsmith_run_id = debugIds.langsmithRunId;
            }
            if (debugIds.messageId != null && finalPayload.message_id == null) {
              finalPayload.message_id = debugIds.messageId;
            }
          } else {
            const fullContent = accumulatedInsights
              ? `${accumulatedAnswer}\n\n**Insights**\n\n${accumulatedInsights}`
              : accumulatedAnswer;
            finalPayload = {
              response_type: 'answer',
              content: fullContent,
              ...(debugIds.langsmithRunId ? { langsmith_run_id: debugIds.langsmithRunId } : {}),
              ...(debugIds.messageId != null ? { message_id: debugIds.messageId } : {}),
            };
          }
          closePipeline();
        },

        onError: (error) => {
          console.error('Streaming error:', error);
          const maven = parseMavenRestriction(error);
          if (maven) setMavenRestriction(maven);
          throw error;
        },
      }, {
        timeoutMs: isTabHiddenRef.current ? 15 * 60 * 1000 : 3 * 60 * 1000,
        signal: AbortSignal.any
          ? AbortSignal.any([earlyAbortController.signal, activeStreamAbortControllerRef.current.signal])
          : earlyAbortController.signal,
      });

      if (streamGen !== streamGenerationRef.current) {
        return { aborted: true };
      }

      const abortedByClient =
        earlyAbortController.signal.aborted
        || activeStreamAbortControllerRef.current?.signal?.aborted;

      // Network drop: stream closed with no finalPayload and no complete event.
      // Retry at most once. Never auto-retry Maven restrictions or client aborts
      // (interrupt early-stop, session switch, Stop, superseded request).
      if (!finalPayload && !receivedComplete && !mavenRestriction) {
        if (abortedByClient) {
          return { aborted: true };
        }
        if (attempt >= 1) {
          return { error: 'Connection lost before the answer arrived. Please try again.' };
        }
        return callBackendAPI(userMessage, resumeOptions, attempt + 1);
      }

      const resolvedPayload = finalPayload || {};
      if (detectedIntent && resolvedPayload.intent == null) {
        resolvedPayload.intent = detectedIntent;
      }
      return resolvedPayload;
    } catch (error) {
      const maven = parseMavenRestriction(error);
      if (maven) {
        setMavenRestriction(maven);
        return { error: maven.message, maven_restricted: true };
      }
      if (error?.noRetry || error?.error_code === 'MAVEN_DB_OFF_HOURS') {
        const msg = formatApiErrorDetail(error?.message || error?.detail, 'Request failed');
        return { error: msg };
      }
      if (error?.status === 422) {
        const detail = formatApiErrorDetail(
          error?.detail ?? error?.message ?? error,
          '',
        );
        const looksLikeMissingQuery = /query/i.test(String(detail || error?.detail || ''));
        return {
          error: looksLikeMissingQuery
            ? 'Could not resume — original question missing. Please send your question again.'
            : (detail || 'Request validation failed. Please try again.'),
        };
      }
      if (error?.status === 403) {
        return { error: 'Connection not available.' };
      }
      console.error('Error calling backend:', error);
      const errorMessage = formatApiErrorDetail(
        error?.detail ?? error?.message ?? error,
        'Unknown error occurred',
      );
      return { error: errorMessage };
    }
  };

  /**
   * Build a chart response object from a backend response.
   * Shared by response_type === 'chart', metric scalars, and real plot_type values.
   */
  const buildChartResponse = (backendResponse, _userMessage, presentation) => {
    const nestedChart =
      backendResponse.chart_data ||
      backendResponse.chartData ||
      backendResponse.chart ||
      {};
    const present = presentation || resolveAnswerPresentation(backendResponse);
    const chartType = present.visual === 'metric'
      ? 'metric'
      : (present.plotType || 'bar');

    const chartData = {
      type: chartType,
      x_axis: backendResponse.x_axis ?? nestedChart.x_axis,
      y_axis: backendResponse.y_axis ?? nestedChart.y_axis,
      x_axis_label: backendResponse.x_axis_label ?? nestedChart.x_axis_label,
      y_axis_label: backendResponse.y_axis_label ?? nestedChart.y_axis_label,
      column_labels: present.columnLabels ?? backendResponse.column_labels ?? nestedChart.column_labels,
      columns: present.columns,
      rows_count: present.rowsCount,
      // Prefer this-turn query_result/data only — do not reuse prior-turn rows.
      data: present.rows.length ? present.rows : (backendResponse.data ?? backendResponse.query_result ?? nestedChart.data),
      title: backendResponse.title || nestedChart.title || backendResponse.chart_title || null,
      sql_query: backendResponse.sql_query || nestedChart.sql_query || null,
      available_filters: Array.isArray(backendResponse.available_filters)
        ? backendResponse.available_filters
        : Array.isArray(nestedChart.available_filters)
          ? nestedChart.available_filters
          : null,
    };

    return {
      type: 'chart',
      chartData,
      content: captionFromPayload(backendResponse, true),
    };
  };

  /**
   * Build a table / raw-data response. SQL stays in the thought-process accordion.
   */
  const buildTableResponse = (backendResponse, presentation) => {
    const present = presentation || resolveAnswerPresentation(backendResponse);

    if (present.rows.length > 0) {
      return {
        type: 'chart',
        chartData: {
          type: 'table',
          data: present.rows,
          title: backendResponse.title || backendResponse.chart_title || 'Query Results',
          sql_query: backendResponse.sql_query || null,
          column_labels: present.columnLabels,
          columns: present.columns,
          rows_count: present.rowsCount,
          available_filters: Array.isArray(backendResponse.available_filters) ? backendResponse.available_filters : null,
        },
        content: captionFromPayload(backendResponse, true),
      };
    }

    return {
      type: 'text',
      content: captionFromPayload(backendResponse, false) || 'The query returned no results.',
    };
  };

  /**
   * Parse the backend response into a UI-friendly { type, content, chartData? } object.
   *
   * Design rules:
   *  1. Always prefer backendResponse.content for the explanation text.
   *  2. Empty result sets are valid answers — let the backend explain why.
   *  3. Never silently discard unknown response_type values.
   *  4. Error responses are surfaced verbatim.
   */
  const parseBackendResponse = (backendResponse, userMessage) => {
    if (!backendResponse) {
      return { type: 'text', content: 'No response from the server. Please try again.' };
    }
    if (backendResponse.aborted) {
      return { type: 'aborted' };
    }

    // --- Explicit error from the backend ---
    // claim_verification.status === "repaired" is NOT an error — only backendResponse.error is.
    if (backendResponse.error) {
      const errorText = String(backendResponse.error);
      return { type: 'text', content: errorText, error: errorText };
    }

    // --- Structured response_type (preferred path) ---
    if (backendResponse.response_type) {
      switch (backendResponse.response_type) {
        case 'answer':
        case 'chart':
        case 'table': {
          if (backendResponse.documentAnswer) {
            return attachFinalAnswerMeta(
              { type: 'text', content: backendResponse.content || '' },
              backendResponse,
            );
          }
          const presentation = resolveAnswerPresentation(backendResponse);
          if (presentation.visual === 'chart' || presentation.visual === 'metric') {
            return attachFinalAnswerMeta(buildChartResponse(backendResponse, userMessage, presentation), backendResponse);
          }
          if (presentation.visual === 'table') {
            return attachFinalAnswerMeta(buildTableResponse(backendResponse, presentation), backendResponse);
          }
          return attachFinalAnswerMeta(
            { type: 'text', content: backendResponse.content || '' },
            backendResponse,
          );
        }

        case 'clarification':
          return {
            type: 'clarification',
            content: backendResponse.content || 'I need one more detail to continue.',
            options: Array.isArray(backendResponse.options) ? backendResponse.options : [],
          };

        case 'error':
          return { type: 'text', content: backendResponse.content || 'Something went wrong. Please try again.' };

        case 'interrupt': {
          const mergedPayload = mergeClarificationPayload(backendResponse.payload);
          // Pull every asked question into the bubble text, whichever payload shape
          // it arrived in. This text is what gets persisted, so a multi-question
          // clarification must not degrade to generic filler.
          const askedQuestions = collectInterruptQuestions(mergedPayload);
          const askedQuestion = askedQuestions.length > 1
            ? askedQuestions.map((q, i) => `${i + 1}. ${q}`).join('\n')
            : (askedQuestions[0] ?? '');
          const fallbackContent =
            backendResponse.interrupt_type === 'conflict_detected'
              ? 'I found a conflict and need your input to continue.'
              : backendResponse.interrupt_type === 'stale_hint'
              ? 'A stored rule references a table that no longer exists — please select a replacement.'
              : 'I need a bit more information to build the right query.';
          // plan_clarification: question lives in the purple card markdown — do not
          // also dump it into the message bubble (avoids the duplicate grey box).
          const interruptContent =
            (backendResponse.interrupt_type === 'plan_approval' || backendResponse.interrupt_type === 'plan_preview')
              ? (askedQuestion || 'Here\'s my query plan — please review it before I proceed.')
              : backendResponse.interrupt_type === 'plan_clarification'
              ? ''
              : (askedQuestion || fallbackContent);
          return {
            type: 'interrupt',
            interrupt_type: backendResponse.interrupt_type,
            payload: mergedPayload,
            streamSessionId: backendResponse.streamSessionId,
            originalQuery: backendResponse.originalQuery,
            content: interruptContent,
          };
        }

        default: {
          const presentation = resolveAnswerPresentation(backendResponse);
          if (presentation.visual === 'chart' || presentation.visual === 'metric') {
            return attachFinalAnswerMeta(buildChartResponse(backendResponse, userMessage, presentation), backendResponse);
          }
          if (presentation.visual === 'table') {
            return attachFinalAnswerMeta(buildTableResponse(backendResponse, presentation), backendResponse);
          }
          return attachFinalAnswerMeta(
            { type: 'text', content: backendResponse.content || '' },
            backendResponse,
          );
        }
      }
    }

    // --- Legacy fallback: no response_type but has rows / plot_type ---
    const presentation = resolveAnswerPresentation(backendResponse);
    if (presentation.visual === 'chart' || presentation.visual === 'metric') {
      return attachFinalAnswerMeta(buildChartResponse(backendResponse, userMessage, presentation), backendResponse);
    }
    if (presentation.visual === 'table') {
      return attachFinalAnswerMeta(buildTableResponse(backendResponse, presentation), backendResponse);
    }

    // --- Catch-all: show whatever the backend sent instead of a generic message ---
    if (backendResponse.content) {
      return attachFinalAnswerMeta({ type: 'text', content: backendResponse.content }, backendResponse);
    }

    return { type: 'text', content: 'The query returned no results. Try rephrasing your question.' };
  };

  const simulateGeminiResponse = async (userMessage, resumeOptions = {}) => {
    const backendResponse = await callBackendAPI(userMessage, resumeOptions);
    console.log('[simulateGeminiResponse] backendResponse', backendResponse);
    const parsed = parseBackendResponse(backendResponse, userMessage);
    console.log('[simulateGeminiResponse] parsed aiResponse', parsed);
    if (backendResponse && backendResponse.sql_query) {
      parsed.sqlQuery = backendResponse.sql_query;
    }
    if (backendResponse && backendResponse.mongo_collection) {
      parsed.mongoCollection = backendResponse.mongo_collection;
    }
    if (backendResponse && backendResponse.intent) {
      parsed.intent = backendResponse.intent;
    }
    // Aggregate-only claim telemetry (no SQL / rows / evidence values / full prose).
    parsed.claimTelemetry = buildClaimVerificationTelemetry(
      backendResponse?.claim_verification,
      backendResponse?.response_type ?? parsed.type,
    );
    if (backendResponse?.citations) parsed.citations = backendResponse.citations;
    if (backendResponse?.chunk_ids) parsed.chunk_ids = backendResponse.chunk_ids;
    if (backendResponse?.table_cell_citations) {
      parsed.table_cell_citations = backendResponse.table_cell_citations;
    }
    // The figures (diagrams, architecture pictures) that belong with this
    // answer. Without this the picture never reached the bubble, and
    // "show me the diagram" produced prose and nothing to look at.
    if (backendResponse?.figures) {
      parsed.figures = normalizeFigures(backendResponse.figures);
    }
    // The document's next questions. These are what turn a document answer
    // into a helper rather than a lookup.
    if (backendResponse?.follow_ups || backendResponse?.followUps) {
      parsed.followUps = normalizeFollowUps(
        backendResponse.follow_ups || backendResponse.followUps,
      );
    }
    if (backendResponse?.abstained != null) parsed.abstained = backendResponse.abstained;
    if (backendResponse?.answer_kind) parsed.answer_kind = backendResponse.answer_kind;
    if (
      backendResponse?.answer_kind === 'not_available'
      || backendResponse?.abstained === true
    ) {
      parsed.abstained = true;
    }
    if (backendResponse?.documentAnswer) parsed.documentAnswer = true;
    if (backendResponse?.documentQuery) parsed.documentQuery = backendResponse.documentQuery;
    if (backendResponse?.documentDetailLevel) {
      parsed.documentDetailLevel = backendResponse.documentDetailLevel;
    }
    // The engine's terminal event carries the ids it actually persisted as
    // `session_id` and `message_id`. It never sent `persistedSessionId` /
    // `assistantMessageId`, so the check that decides "did the backend
    // already save the user row?" always said no -- and the chat wrote a
    // SECOND user row for every document answer. The chat showed the
    // question twice and the answer twice.
    //
    // Both spellings are accepted so the older document-answer endpoints
    // (which do send `persisted_session_id` / `assistant_message_id`) keep
    // working.
    const persistedSessionId =
      backendResponse?.persistedSessionId
      ?? backendResponse?.persisted_session_id
      ?? backendResponse?.session_id
      ?? null;
    if (persistedSessionId != null) {
      parsed.persistedSessionId = persistedSessionId;
    }
    const assistantMessageId =
      backendResponse?.assistantMessageId
      ?? backendResponse?.assistant_message_id
      ?? backendResponse?.message_id
      ?? null;
    if (assistantMessageId != null) {
      parsed.assistantMessageId = assistantMessageId;
    }
    return parsed;
  };

  const handleSendMessage = async (overrideMessage = null, options = {}) => {
    const userMessage = overrideMessage ?? inputValue.trim();
    const {
      documentDetailLevel = 'standard',
      documentQuery = null,
      markElaboratedMessageId = null,
      priorDocumentAnswer = null,
      priorDocumentChunkIds = null,
    } = options;
    const retrievalQuery = String(documentQuery || userMessage || '').trim();
    if (!userMessage) return;
    if (isDocumentActive && !documentReady) {
      setNotification({
        type: 'error',
        message: isDocumentIngestFailed(documentIngest)
          ? 'Document ingest failed. Retry from Connections, then ask again.'
          : 'Document is still being indexed. Wait until ingest completes.',
      });
      setTimeout(() => setNotification(null), 4000);
      return;
    }
    if (mavenRestriction) {
      setNotification({ type: 'error', message: mavenRestriction.message });
      setTimeout(() => setNotification(null), 4000);
      return;
    }
    if (activeInterrupt && !activeInterrupt.resolved) {
      // Clarification / stale_hint (no options): main input IS the answer — route directly to resume
      if (isInterruptMainInputEnabled(activeInterrupt)) {
        setInputValue('');
        handleInterruptSubmit(buildMainInputInterruptResumeValue(activeInterrupt.interruptType, userMessage));
        return;
      }
      setNotification({ type: 'info', message: 'Please answer the planner questions first.' });
      setTimeout(() => setNotification(null), 2500);
      return;
    }

    // Until we support true concurrent message handling, block additional sends.
    if (isProcessingRef.current) {
      setNotification({ type: 'info', message: 'Please wait for the current response to finish.' });
      setTimeout(() => setNotification(null), 2200);
      return;
    }

    isProcessingRef.current = true;
    // Use the ref as fallback for queued messages that fire before the component
    // re-renders with the new sessionId URL param.
    const resolvedSessionId = effectiveSessionId || createdSessionIdRef.current;
    const isStartingNewSession = !editMode && !resolvedSessionId;

    // Clear suggestion chips whenever a new query starts
    setFollowupSuggestions([]);

    const startTime = performance.now();
    const newUserMessage = {
      id: `user_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
      type: 'user',
      content: userMessage,
      avatarSrc: userAvatarSrc,
      timestamp: new Date()
    };

    if (markElaboratedMessageId) {
      setMessages((prev) => {
        const next = prev.map((msg) => (
          msg.id === markElaboratedMessageId
            ? { ...msg, documentElaborated: true, documentElaborating: false }
            : msg
        ));
        previousMessagesRef.current = next;
        return next;
      });
    }
    documentStreamBotIdRef.current = null;

    if (isStartingNewSession) {
      // Start skeleton immediately from first send for new chat flow.
      // It will stay until the newly created session's messages fetch completes.
      setIsAwaitingNewSessionMessages(true);
      setIsTransitioningSession(true);
      setPendingNewSessionId(null);
      setPendingSkeletonUserMessage(userMessage);
      setPendingSkeletonUserAvatar(userAvatarSrc || DEFAULT_USER_AVATAR_SRC);

      setMessages([newUserMessage]);
      previousMessagesRef.current = [newUserMessage];
      setCurrentPage(1);
      setHasMoreMessages(false);
    } else {
      appendMessage(newUserMessage);
      setCurrentPage(1);
      setHasMoreMessages(false);
    }
    userScrolledUpRef.current = false;
    isProgrammaticScrollRef.current = true;
    requestAnimationFrame(() => {
      scrollToBottom();
      setTimeout(() => { isProgrammaticScrollRef.current = false; }, 200);
    });
    setInputValue('');
    setIsLoading(true);
    setHasRenderedResponseForRequest(false);

    // Reset pipeline/thought-process state immediately so previous message's
    // accordions don't "flicker" or persist inside the skeleton of the new request.
    setPhaseGroups([]);
    setPipelineDuration(null);
    setIsPipelineOpen(false);
    setFollowupSuggestions([]);
    setActiveInterrupt(null);
    if (pipelineStartRef) {
      pipelineStartRef.current = null;
    }

    try {
      let sessionId = resolvedSessionId;
      if (isStartingNewSession) {
        try {
          isCreatingSessionRef.current = true;

          let sessionName = 'New Chat';
          try {
            sessionName = await generateSessionName(userMessage);
          } catch (geminiError) {
            console.error('❌ Gemini summarization failed:', geminiError);
            const cleanMessage = userMessage.trim().replace(/\s+/g, ' ');
            sessionName = cleanMessage.length > 20 ? cleanMessage.substring(0, 20) + '...' : cleanMessage;
          }

          const newSession = await createSession(
            activeGroupId
              ? { session_name: sessionName, group_id: Number(activeGroupId) }
              : { session_name: sessionName, connection_id: effectiveConnectionId }
          ).unwrap();
          sessionId = newSession.id;
          // Store immediately so queued messages can find this session ID
          // before the component re-renders with the new URL param.
          createdSessionIdRef.current = sessionId;

          setCurrentPage(1);
          setHasMoreMessages(false);
          setIsTransitioningSession(true);
          setPendingNewSessionId(sessionId);
          setIsAwaitingNewSessionMessages(true);
          justCreatedSessionRef.current = true;
          navigate(`/chat/${sessionId}`);
        } catch (error) {
          console.error('Error creating session:', error);
          setPendingNewSessionId(null);
          setIsAwaitingNewSessionMessages(false);
          setPendingSkeletonUserMessage('');
          setPendingSkeletonUserAvatar(DEFAULT_USER_AVATAR_SRC);
          setIsTransitioningSession(false);
          setNotification({
            type: 'error',
            message: error?.data?.detail || error?.message || 'Failed to create chat session.',
          });
          setTimeout(() => setNotification(null), 3500);
          isProcessingRef.current = false;
          return;
        }
      }

      const isFirstUserMessage = !editMode && sessionId &&
        messages.filter(msg => msg.type === 'user').length === 0;

      const aiResponse = await simulateGeminiResponse(retrievalQuery, {
        documentDetailLevel,
        documentQuery: retrievalQuery,
        priorDocumentAnswer,
        priorDocumentChunkIds,
        markElaboratedMessageId,
        userMessageContent: userMessage,
      });
      if (aiResponse?.type === 'aborted') {
        const streamBotId = documentStreamBotIdRef.current;
        if (streamBotId) {
          setMessages((prev) => {
            const next = prev.map((msg) => (
              msg.id === streamBotId ? { ...msg, documentStreaming: false } : msg
            ));
            previousMessagesRef.current = next;
            return next;
          });
        }
        documentStreamBotIdRef.current = null;
        return;
      }
      const endTime = performance.now();
      const totalTime = endTime - startTime;

      const interruptFields = interruptFieldsFromAiResponse(aiResponse);
      const streamBotId = documentStreamBotIdRef.current;
      const newBotMessage = {
        id: streamBotId || `bot_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
        type: 'bot',
        content: aiResponse.content,
        clarificationOptions: aiResponse.type === 'clarification' ? aiResponse.options : null,
        interruptType: interruptFields.interruptType,
        interruptPayload: interruptFields.interruptPayload,
        streamSessionId: interruptFields.streamSessionId,
        originalQuery: interruptFields.originalQuery || retrievalQuery || userMessage,
        interruptResolved: false,
        isClarification: interruptFields.isClarification,
        prompt: retrievalQuery || userMessage,
        chartData: aiResponse.type === 'chart' ? { ...aiResponse.chartData, requestTime: totalTime } : null,
        chartSummary: aiResponse.chartSummary || null,
        claimVerification: aiResponse.claimVerification || null,
        followUps: aiResponse.followUps || null,
        originalSql: aiResponse.sqlQuery || aiResponse.chartData?.sql_query || null,
        mongoCollection: aiResponse.mongoCollection || null,
        connectionType: getCurrentConnection()?.type || null,
        langsmithRunId: aiResponse.langsmithRunId || null,
        debugMessageId: aiResponse.debugMessageId || null,
        intent: aiResponse.intent ?? null,
        citations: aiResponse.citations || null,
        chunk_ids: aiResponse.chunk_ids || null,
        table_cell_citations: aiResponse.table_cell_citations || null,
        figures: aiResponse.figures || null,
        abstained: aiResponse.abstained === true,
        answer_kind: aiResponse.answer_kind || null,
        documentAnswer: aiResponse.documentAnswer === true,
        documentQuery: aiResponse.documentQuery || retrievalQuery || null,
        documentDetailLevel: aiResponse.documentDetailLevel || documentDetailLevel,
        documentElaborated: documentDetailLevel === 'elaborate' || undefined,
        documentStreaming: false,
        connectionId: effectiveConnectionId,
        timestamp: new Date()
      };

      console.log('[handleSendMessage] aiResponse.type =', aiResponse.type, '| newBotMessage.id =', newBotMessage.id);
      setHasRenderedResponseForRequest(true);
      if (streamBotId) {
        setMessages((prev) => {
          const next = prev.map((msg) => (msg.id === streamBotId ? { ...msg, ...newBotMessage } : msg));
          previousMessagesRef.current = next;
          return next;
        });
      } else {
        appendMessage(newBotMessage);
      }
      documentStreamBotIdRef.current = null;
      // Keep interrupt state in a standalone store so server refetches can't wipe it.
      if (interruptFields.interruptType) {
        const interruptState = {
          botMessageId: newBotMessage.id,
          messageContent: newBotMessage.content,
          interruptType: interruptFields.interruptType,
          interruptPayload: interruptFields.interruptPayload,
          streamSessionId: interruptFields.streamSessionId,
          originalQuery: interruptFields.originalQuery || userMessage,
        };
        console.log('[handleSendMessage] setting activeInterrupt', interruptState);
        setActiveInterrupt(interruptState);
      }
      // Stop thinking UI immediately once the response is rendered.
      // Persistence/network follow-up can continue without blocking the UX.
      setIsLoading(false);

      if (!editMode && sessionId) {
        // Backend persist_interrupt_turn already writes interrupt rows. Posting again
        // creates a second plan/clarification bubble (Approve only on the last one).
        const isInterruptPersist =
          aiResponse.type === 'interrupt'
          || aiResponse.type === 'clarification'
          || Boolean(interruptFields.interruptType);
        // SQL stream persist_user_turn writes the user row. Document answer does
        // the same when session_id is sent. If that persist is missing, POST user.
        if (aiResponse.documentAnswer && aiResponse.persistedSessionId) {
          if (aiResponse.assistantMessageId) {
            remapOptimisticMessageId(newBotMessage.id, aiResponse.assistantMessageId);
          }
        } else if (aiResponse.documentAnswer && !aiResponse.persistedSessionId) {
          try {
            await addMessage({
              sessionId: sessionId,
              message: {
                session_id: sessionId,
                message_type: 'user',
                content: userMessage,
                connection_id: effectiveConnectionId,
              },
            }).unwrap();
          } catch (messageError) {
            console.error('Error saving document user message:', messageError);
          }
        }
        if (!isInterruptPersist && !(aiResponse.documentAnswer && aiResponse.persistedSessionId)) {
          try {
            const saved = await addMessage({
              sessionId: sessionId,
              message: {
                session_id: sessionId,
                message_type: 'bot',
                content: appendDocumentCitations(aiResponse.content, aiResponse),
                prompt: retrievalQuery || userMessage,
                chart_data: aiResponse.type === 'chart' ? aiResponse.chartData : null,
                interrupt_type: null,
                planner_payload: null,
                steps_log: phaseGroups.length > 0 ? phaseGroups : null,
                connection_id: effectiveConnectionId,
                request_time: Math.round(totalTime),
                thought_process: buildThoughtProcess(
                  phaseGroups,
                  aiResponse.sqlQuery || aiResponse.chartData?.sql_query || null,
                  {
                    claimVerification: aiResponse.claimVerification || null,
                    chartSummary: aiResponse.chartSummary || null,
                    followUps: aiResponse.followUps || null,
                    langsmithRunId: aiResponse.langsmithRunId || null,
                  },
                )
              }
            }).unwrap();
            const persistedId = pickPersistedMessageId(saved);
            if (persistedId) remapOptimisticMessageId(newBotMessage.id, persistedId);
          } catch (messageError) {
            console.error('Error saving message to database:', messageError);
          }
        }
      }

      if (editMode && aiResponse.type === 'chart' && chartToEdit && onChartUpdated) {
        try {
          await updateChart({
            chartId: chartToEdit.id,
            chartData: {
              prompt: userMessage,
              chart_type: aiResponse.chartData.type,
              chart_data: aiResponse.chartData,
              connection_id: effectiveConnectionId,
              sql_query: aiResponse.chartData.sql_query || null
            }
          }).unwrap();

          onChartUpdated();
        } catch (error) {
          console.error('Error updating chart:', error);
          const errorMsg = error?.message || error?.toString() || 'Unknown error occurred';
          const errorMessage = {
            id: `err_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
            type: 'bot',
            content: `We faced an error: ${errorMsg}`,
            connectionId: effectiveConnectionId,
            timestamp: new Date()
          };
          appendMessage(errorMessage);
        }
      }
    } catch (error) {
      console.error('Error getting AI response:', error);
      const errorMsg = error?.message || error?.toString() || 'Unknown error occurred';
      const streamBotId = documentStreamBotIdRef.current;
      if (streamBotId) {
        setMessages((prev) => {
          const next = prev.map((msg) => (
            msg.id === streamBotId
              ? { ...msg, documentStreaming: false, content: `We faced an error: ${errorMsg}` }
              : msg
          ));
          previousMessagesRef.current = next;
          return next;
        });
        documentStreamBotIdRef.current = null;
      } else {
        const errorMessage = {
          id: `err_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
          type: 'bot',
          content: `We faced an error: ${errorMsg}`,
          connectionId: effectiveConnectionId,
          timestamp: new Date()
        };
        appendMessage(errorMessage);
      }
    } finally {
      setIsLoading(false);
      documentStreamBotIdRef.current = null;
      isProcessingRef.current = false;
      if (showBackgroundDoneNoticeRef.current && !isTabHiddenRef.current) {
        setNotification({ type: 'success', message: 'Your background response is ready.' });
        setTimeout(() => setNotification(null), 2200);
        showBackgroundDoneNoticeRef.current = false;
      }
      if (isCreatingSessionRef.current) {
        isCreatingSessionRef.current = false;
      }
      // Process next queued message if any
      if (messageQueueRef.current.length > 0) {
        const [next, ...remaining] = messageQueueRef.current;
        messageQueueRef.current = remaining;
        setMessageQueue(remaining);
        setTimeout(() => handleSendMessage(next), 0);
      } else {
        // Queue fully drained — clear the session ref so it doesn't interfere
        // if the user later navigates to a different chat.
        createdSessionIdRef.current = null;
      }
    }
  };

  // Resume streaming after an interrupt_request (clarification or plan_approval).
  // Reads from activeInterrupt state — not the message object — so it's safe across hydration.
  // Build a short, readable summary of what the user answered for the user bubble.
  const buildInterruptUserMessage = (interruptType, resumeValue) => {
    // resumeValue may be a plain string (new single-question clarification)
    if (typeof resumeValue === 'string') return resumeValue;

    // Any clarification variant (metric / fill-in-the-blank / structured) answers
    // through `answers[]`, so summarize it before the per-type branches below.
    if (Array.isArray(resumeValue?.answers)) {
      const summary = buildClarificationAnswerSummary(resumeValue);
      if (summary) return summary;
    }
    if (interruptType === 'plan_clarification') {
      return resumeValue?.message || resumeValue?.correction || String(resumeValue);
    }
    if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
      return resumeValue?.action === 'approve'
        ? 'Approved'
        : resumeValue?.comment || 'Edit requested';
    }
    if (interruptType === 'conflict_detected') {
      const idx = parseInt(resumeValue?.choice, 10) - 1;
      const choices = activeInterrupt?.interruptPayload?.choices ?? [];
      return choices[idx] ?? resumeValue;
    }
    if (interruptType === 'stale_hint' || interruptType === 'intent_clarification') {
      return resumeValue?.choice ?? buildClarificationAnswerSummary(resumeValue);
    }
    return buildClarificationAnswerSummary(resumeValue) || 'Continue';
  };

  // /chat/stream only accepts a string `message`. Never hand it an object.
  const extractResumeAnswer = (interruptType, resumeValue) => (
    extractResumeAnswerText(interruptType, resumeValue)
  );

  const handleInterruptSubmit = async (resumeValue, followupMessage = null) => {
    if (isProcessingRef.current || !activeInterrupt) return;
    isProcessingRef.current = true;

    const { interruptType, streamSessionId, botMessageId } = activeInterrupt;
    const messagesSnapshot = Array.isArray(previousMessagesRef.current)
      ? previousMessagesRef.current
      : messages;
    const originalQuery = resolveInterruptResumeQuery(activeInterrupt, messagesSnapshot);

    if (!String(originalQuery || '').trim()) {
      appendMessage({
        id: `err_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
        type: 'bot',
        content: 'Could not resume — original question missing. Please send your question again.',
        connectionId: effectiveConnectionId,
        timestamp: new Date(),
      });
      isProcessingRef.current = false;
      return;
    }

    // Mark resolved immediately so the form disappears and refetch cannot reopen it
    // or treat the clarification reply as a fresh main-input resume.
    setActiveInterrupt((prev) => (
      prev ? { ...prev, resolved: true, originalQuery } : null
    ));

    const userReplyContent = buildInterruptUserMessage(interruptType, resumeValue);

    // Stamp the question bubble as answered so the read-only card takes over.
    setMessages((prev) => {
      let targetId = botMessageId;
      if (!prev.some((msg) => msg.id === botMessageId)) {
        const fallback = [...prev].reverse().find((msg) => (
          msg.type === 'bot'
          && !msg.interruptResolved
          && (msg.interruptType === interruptType || msg.isClarification)
        ));
        if (fallback) targetId = fallback.id;
      }
      const next = prev.map((msg) => {
        if (msg.id !== targetId) return msg;
        const payload = pickRicherInterruptPayload(
          msg.interruptPayload || msg.plannerPayload,
          activeInterrupt?.interruptPayload,
        );
        return {
          ...msg,
          interruptType: msg.interruptType || interruptType,
          // Always keep richest plan body so Approved read-only card still shows markdown.
          interruptPayload: payload,
          plannerPayload: payload,
          originalQuery: msg.originalQuery || originalQuery,
          prompt: msg.prompt || originalQuery,
          interruptResolved: true,
          interruptAnswer: userReplyContent,
        };
      });
      previousMessagesRef.current = next;
      return next;
    });
    const userReplyMessage = {
      id: `user_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
      type: 'user',
      content: userReplyContent,
      avatarSrc: userAvatarSrc,
      timestamp: new Date(),
      // Keep reply typed so refetch pairing does not attach it to a later plan_approval.
      interruptReplyType: interruptType,
      plannerAnswers: resumeValue?.answers ?? [{ answer: userReplyContent }],
    };
    appendMessage(userReplyMessage);

    setIsLoading(true);
    setHasRenderedResponseForRequest(false);
    setPhaseGroups([]);
    setPipelineDuration(null);
    setIsPipelineOpen(false);
    setFollowupSuggestions([]);
    if (pipelineStartRef.current != null) pipelineStartRef.current = null;
    userScrolledUpRef.current = false;

    const resolvedSessionId = effectiveSessionId || createdSessionIdRef.current;

    // Persist user reply. Skip `skip` — backend already stores that interrupt reply.
    if (!editMode && resolvedSessionId && !isSkipInterruptReply(userReplyContent)) {
      try {
        await addMessage({
          sessionId: resolvedSessionId,
          message: {
            session_id: resolvedSessionId,
            message_type: 'user',
            content: userReplyContent,
            interrupt_type: interruptType,
            planner_answers: resumeValue?.answers ?? [{ answer: userReplyContent }],
            planner_payload: activeInterrupt?.interruptPayload ?? null,
            connection_id: effectiveConnectionId,
          }
        }).unwrap();
      } catch (msgErr) {
        console.error('Error saving interrupt user reply:', msgErr);
      }
    }

    try {
      const resumeAnswerStr = extractResumeAnswer(interruptType, resumeValue);
      const aiResponse = await simulateGeminiResponse(originalQuery, {
        resumeAnswer: resumeAnswerStr,
      });
      if (aiResponse?.type === 'aborted') {
        return;
      }
      if (aiResponse?.error) {
        // Re-open the interrupt so the user can retry after a failed resume.
        setActiveInterrupt((prev) => (
          prev
            ? { ...prev, resolved: false, originalQuery }
            : {
                botMessageId,
                interruptType,
                interruptPayload: activeInterrupt.interruptPayload,
                streamSessionId,
                originalQuery,
                resolved: false,
              }
        ));
        setMessages((prev) => {
          const next = prev.map((msg) => (
            msg.id === botMessageId
              ? { ...msg, interruptResolved: false, interruptAnswer: null }
              : msg
          ));
          previousMessagesRef.current = next;
          return next;
        });
        appendMessage({
          id: `err_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
          type: 'bot',
          content: aiResponse.error,
          connectionId: effectiveConnectionId,
          timestamp: new Date(),
        });
        return;
      }

      const interruptFields = interruptFieldsFromAiResponse(aiResponse);
      const resumedBotMessage = {
        id: `bot_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
        type: 'bot',
        content: aiResponse.content,
        clarificationOptions: aiResponse.type === 'clarification' ? aiResponse.options : null,
        interruptType: interruptFields.interruptType,
        interruptPayload: interruptFields.interruptPayload,
        streamSessionId: interruptFields.streamSessionId,
        originalQuery: interruptFields.originalQuery || originalQuery,
        interruptResolved: false,
        isClarification: interruptFields.isClarification,
        prompt: originalQuery,
        chartData: aiResponse.type === 'chart' ? aiResponse.chartData : null,
        chartSummary: aiResponse.chartSummary || null,
        claimVerification: aiResponse.claimVerification || null,
        followUps: aiResponse.followUps || null,
        originalSql: aiResponse.sqlQuery || aiResponse.chartData?.sql_query || null,
        mongoCollection: aiResponse.mongoCollection || null,
        connectionType: getCurrentConnection()?.type || null,
        langsmithRunId: aiResponse.langsmithRunId || null,
        debugMessageId: aiResponse.debugMessageId || null,
        connectionId: effectiveConnectionId,
        timestamp: new Date()
      };

      setHasRenderedResponseForRequest(true);
      appendMessage(resumedBotMessage);
      if (interruptFields.interruptType) {
        setActiveInterrupt({
          botMessageId: resumedBotMessage.id,
          messageContent: resumedBotMessage.content,
          interruptType: interruptFields.interruptType,
          interruptPayload: interruptFields.interruptPayload,
          streamSessionId: interruptFields.streamSessionId,
          originalQuery: interruptFields.originalQuery || originalQuery,
        });
      } else {
        setActiveInterrupt(null);
      }
      setIsLoading(false);

      if (!editMode && resolvedSessionId) {
        // Backend already persists interrupt turns; only save final (non-interrupt) answers here.
        const isInterruptPersist =
          aiResponse.type === 'interrupt'
          || aiResponse.type === 'clarification'
          || Boolean(interruptFields.interruptType);
        if (!isInterruptPersist) {
          try {
            const saved = await addMessage({
              sessionId: resolvedSessionId,
              message: {
                session_id: resolvedSessionId,
                message_type: 'bot',
                content: appendDocumentCitations(aiResponse.content, aiResponse),
                prompt: originalQuery,
                chart_data: aiResponse.type === 'chart' ? aiResponse.chartData : null,
                interrupt_type: null,
                planner_payload: null,
                steps_log: phaseGroups.length > 0 ? phaseGroups : null,
                connection_id: effectiveConnectionId,
                thought_process: buildThoughtProcess(
                  phaseGroups,
                  aiResponse.sqlQuery || aiResponse.chartData?.sql_query || null,
                  {
                    claimVerification: aiResponse.claimVerification || null,
                    chartSummary: aiResponse.chartSummary || null,
                    followUps: aiResponse.followUps || null,
                    langsmithRunId: aiResponse.langsmithRunId || null,
                  },
                )
              }
            }).unwrap();
            const persistedId = pickPersistedMessageId(saved);
            if (persistedId) remapOptimisticMessageId(resumedBotMessage.id, persistedId);
          } catch (msgErr) {
            console.error('Error saving resumed message:', msgErr);
          }
        }
      }
    } catch (error) {
      appendMessage({
        id: `err_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`,
        type: 'bot',
        content: `We faced an error: ${error?.message || error?.toString() || 'Unknown error occurred'}`,
        connectionId: effectiveConnectionId,
        timestamp: new Date()
      });
    } finally {
      setIsLoading(false);
      isProcessingRef.current = false;
      if (showBackgroundDoneNoticeRef.current && !isTabHiddenRef.current) {
        setNotification({ type: 'success', message: 'Your background response is ready.' });
        setTimeout(() => setNotification(null), 2200);
        showBackgroundDoneNoticeRef.current = false;
      }
      if (followupMessage && String(followupMessage).trim()) {
        setTimeout(() => handleSendMessage(String(followupMessage).trim()), 0);
      }
    }
  };

  const handleKeyPress = (e) => {
    if (e.key !== 'Enter') return;

    // Keep Enter as "send", but allow modifier+Enter to insert a newline.
    if (e.ctrlKey || e.metaKey || e.shiftKey) {
      e.preventDefault();
      const { selectionStart, selectionEnd, value } = e.target;
      const nextValue =
        value.slice(0, selectionStart) + '\n' + value.slice(selectionEnd);

      setInputValue(nextValue);

      requestAnimationFrame(() => {
        if (inputRef.current) {
          const nextCursorPosition = selectionStart + 1;
          inputRef.current.selectionStart = nextCursorPosition;
          inputRef.current.selectionEnd = nextCursorPosition;
        }
      });
      return;
    }

    e.preventDefault();
    if (activeInterrupt && !activeInterrupt.resolved && isInterruptMainInputEnabled(activeInterrupt)) {
      const answer = inputValue.trim();
      if (!answer) {
        setNotification({ type: 'info', message: 'Type your answer then hit Send.' });
        setTimeout(() => setNotification(null), 2000);
        return;
      }
      setInputValue('');
      handleInterruptSubmit(buildMainInputInterruptResumeValue(activeInterrupt.interruptType, answer));
      return;
    }
    handleSendMessage();
  };

  useEffect(() => {
    function handleClickOutside(event) {
      if (settingsRef.current && !settingsRef.current.contains(event.target)) {
        setShowSettings(false);
      }
    }

    document.addEventListener('mousedown', handleClickOutside);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, []);

  useEffect(() => {
    if (inputRef.current) {
      inputRef.current.style.height = 'auto';
      const maxHeight = 240; // matches max-h-60 (15rem = 240px)
      inputRef.current.style.height = Math.min(inputRef.current.scrollHeight, maxHeight) + 'px';
      inputRef.current.style.overflowY = inputRef.current.scrollHeight > maxHeight ? 'auto' : 'hidden';
    }
  }, [inputValue]);

  const handleSubmitFeedback = async (message, feedbackType, comment = null) => {
    if (!canGiveFeedback || !effectiveConnectionId) return { ok: false };
    const existingType = message?.feedback?.feedback_type;
    if (existingType === 'satisfied' || existingType === 'not_satisfied') return { ok: false };
    const normalizedType = feedbackType === 'satisfied' ? 'satisfied' : 'not_satisfied';
    setFeedbackStatusByMessageId(prev => ({
      ...prev,
      [message.id]: 'loading',
    }));
    const payload = {
      connectionId: effectiveConnectionId,
      feedback_type: normalizedType,
      comment,
      original_query: message.prompt || message.content || '',
      original_sql: message.originalSql || message.chartData?.sql_query || null,
      session_id: currentSessionId || null,
      message_id: isClientOptimisticMessageId(message.id) ? null : message.id,
    };
    try {
      const result = await sendFeedback(payload).unwrap();
      const nextFeedback = {
        feedback_type: normalizedType,
        comment: typeof comment === 'string' ? comment : null,
      };
      setMessages((prev) => {
        const next = prev.map((m) => (m.id === message.id ? { ...m, feedback: nextFeedback } : m));
        previousMessagesRef.current = next;
        return next;
      });
      setFeedbackStatusByMessageId(prev => {
        const next = { ...prev };
        delete next[message.id];
        return next;
      });
      if (result && result.rule_text) {
        setFeedbackRuleByMessageId(prev => ({
          ...prev,
          [message.id]: result.rule_text,
        }));
      }
      // Company-knowledge corrections that pass the relevance threshold are
      // stored as pending for admin review rather than applied immediately.
      if (result && result.review_status === 'pending') {
        setNotification({ type: 'info', message: 'Sent for admin review.' });
        setTimeout(() => setNotification(null), 3000);
      }
      return { ok: true, result };
    } catch (error) {
      setFeedbackStatusByMessageId(prev => {
        const next = { ...prev };
        delete next[message.id];
        return next;
      });
      const conflictDetail = conflictDetailFromError(error);
      if (conflictDetail) {
        setFeedbackConflict({ message, comment, detail: conflictDetail });
        setConflictChoice('use_new');
        setConflictExistingId(conflictDetail.existing?.[0]?.feedback_id ?? null);
        setConflictReplacement('');
        return { ok: false, conflict: true };
      }
      const status = Number(error?.status ?? error?.originalStatus);
      const detail = typeof error?.data?.detail === 'string' ? error.data.detail : '';
      if (status === 400) {
        // Comment-required, relevance-too-low, and other validation failures —
        // surface backend detail; do not treat as an unknown crash.
        const isCommentRequired = /comment is required/i.test(detail);
        setNotification({
          type: isCommentRequired ? 'error' : 'info',
          message: detail || "This feedback wasn't relevant enough to save as company knowledge.",
        });
        setTimeout(() => setNotification(null), 5000);
      } else if (status === 403) {
        setNotification({
          type: 'error',
          message: detail || 'You are not authorized to give feedback for this connection.',
        });
        setTimeout(() => setNotification(null), 4000);
      } else {
        setNotification({ type: 'error', message: 'Failed to send feedback. Please try again.' });
        setTimeout(() => setNotification(null), 3000);
      }
      return { ok: false };
    }
  };

  const clearFeedbackConflictState = () => {
    setFeedbackConflict(null);
    setConflictChoice('use_new');
    setConflictExistingId(null);
    setConflictReplacement('');
    setConflictSubmitting(false);
  };

  const handleCancelFeedbackConflict = async () => {
    const draftId = Number(feedbackConflict?.detail?.draft_id);
    const connectionId = effectiveConnectionId;
    clearFeedbackConflictState();
    if (Number.isInteger(draftId) && draftId > 0 && connectionId) {
      try {
        await resolveFeedbackConflict({
          connectionId,
          draftId,
          choice: 'cancel',
        }).unwrap();
      } catch (_) {
        // Ignore cancel API failure; picker already closed.
      }
    }
  };

  const handleConfirmFeedbackConflict = async () => {
    if (!feedbackConflict || !effectiveConnectionId || conflictSubmitting) return;
    const { message, comment, detail } = feedbackConflict;
    const draftId = Number(detail?.draft_id);
    const body = buildResolveConflictBody({
      choice: conflictChoice,
      existingId: conflictExistingId,
      replacement: conflictReplacement,
    });
    if (!Number.isInteger(draftId) || draftId <= 0 || !body) return;

    setConflictSubmitting(true);
    try {
      const result = await resolveFeedbackConflict({
        connectionId: effectiveConnectionId,
        draftId,
        ...body,
      }).unwrap();
      const nextFeedback = {
        feedback_type: 'not_satisfied',
        comment: typeof comment === 'string' ? comment : null,
      };
      setMessages((prev) => {
        const next = prev.map((m) => (m.id === message.id ? { ...m, feedback: nextFeedback } : m));
        previousMessagesRef.current = next;
        return next;
      });
      if (result?.rule_text) {
        setFeedbackRuleByMessageId((prev) => ({
          ...prev,
          [message.id]: result.rule_text,
        }));
      }
      setNotification({ type: 'info', message: 'Sent for admin review.' });
      setTimeout(() => setNotification(null), 3000);
      clearFeedbackConflictState();
    } catch (_) {
      setConflictSubmitting(false);
      setNotification({
        type: 'error',
        message: 'Failed to resolve feedback conflict. Please try again.',
      });
      setTimeout(() => setNotification(null), 4000);
    }
  };

  const openFeedbackModal = (message) => {
    // Extra safety: never open the modal if this user cannot give feedback
    if (!canGiveFeedback) {
      return;
    }
    const existingType = message?.feedback?.feedback_type;
    if (existingType === 'satisfied' || existingType === 'not_satisfied') {
      return;
    }
    setFeedbackModalMessage(message);
    setFeedbackComment('');
    setIsFeedbackModalOpen(true);
  };

  const closeFeedbackModal = () => {
    if (feedbackModalSubmitting) return;
    setIsFeedbackModalOpen(false);
    setFeedbackModalMessage(null);
    setFeedbackComment('');
  };

  const handleSubmitNotSatisfied = async () => {
    const comment = feedbackComment.trim();
    if (!feedbackModalMessage || feedbackModalSubmitting) return;
    if (!comment) {
      setNotification({ type: 'error', message: 'Please describe what went wrong.' });
      setTimeout(() => setNotification(null), 3000);
      return;
    }
    setFeedbackModalSubmitting(true);
    const outcome = await handleSubmitFeedback(
      feedbackModalMessage,
      'not_satisfied',
      comment
    );
    setFeedbackModalSubmitting(false);
    if (outcome?.conflict) {
      setIsFeedbackModalOpen(false);
      setFeedbackModalMessage(null);
      setFeedbackComment('');
      return;
    }
    if (!outcome?.ok) {
      // Leave comment modal open so user can retry.
      return;
    }
    setIsFeedbackModalOpen(false);
    setFeedbackModalMessage(null);
    setFeedbackComment('');
  };

  const handleCopyMessageContent = useCallback(async (text, msgId) => {
    const value = String(text || '').trim();
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      if (msgId) {
        setCopiedMsgId(msgId);
        setTimeout(() => setCopiedMsgId(null), 1500);
      } else {
        setNotification({ type: 'success', message: 'Copied to clipboard.' });
        setTimeout(() => setNotification(null), 1500);
      }
    } catch (_) {
      setNotification({ type: 'error', message: 'Failed to copy content.' });
      setTimeout(() => setNotification(null), 1800);
    }
  }, []);

  const openNlSqlDebug = useCallback((message) => {
    if (!isNlSqlDebugMode() || !message) return;
    setNlSqlDebugTarget({
      runId: message.langsmithRunId || null,
      messageId: message.debugMessageId || message.id || null,
      connectionId: message.connectionId ?? effectiveConnectionId ?? null,
    });
  }, [effectiveConnectionId]);

  useEffect(() => {
    const updateDockBounds = () => {
      if (!chatLayoutRef.current) return;
      const rect = chatLayoutRef.current.getBoundingClientRect();
      setInputDockStyle({
        left: rect.left,
        width: rect.width,
      });
    };

    updateDockBounds();

    const observer = new ResizeObserver(() => {
      updateDockBounds();
    });

    if (chatLayoutRef.current) {
      observer.observe(chatLayoutRef.current);
    }

    window.addEventListener('resize', updateDockBounds);

    return () => {
      observer.disconnect();
      window.removeEventListener('resize', updateDockBounds);
    };
  }, []);

  // Stable handler proxies — ChatMessageRow is memoized and needs stable function refs.
  // We store the latest handlers in a ref so the proxy wrappers never change identity.
  const _msgHandlersRef = useRef({});
  _msgHandlersRef.current = {
    handleSaveChart,
    handleDownloadMessagePdf,
    handleSubmitFeedback,
    openFeedbackModal,
    handleSendMessage,
    handleChartTypeChange,
    handleChartAxesChange,
    handleCopyMessageContent,
    handleInterruptSubmit,
    openNlSqlDebug,
  };
  const stableMsgHandlers = useMemo(() => ({
    handleSaveChart: (...a) => _msgHandlersRef.current.handleSaveChart(...a),
    handleDownloadMessagePdf: (...a) => _msgHandlersRef.current.handleDownloadMessagePdf(...a),
    handleSubmitFeedback: (...a) => _msgHandlersRef.current.handleSubmitFeedback(...a),
    openFeedbackModal: (...a) => _msgHandlersRef.current.openFeedbackModal(...a),
    handleSendMessage: (...a) => _msgHandlersRef.current.handleSendMessage(...a),
    handleChartTypeChange: (...a) => _msgHandlersRef.current.handleChartTypeChange(...a),
    handleChartAxesChange: (...a) => _msgHandlersRef.current.handleChartAxesChange(...a),
    handleCopyMessageContent: (...a) => _msgHandlersRef.current.handleCopyMessageContent(...a),
    handleInterruptSubmit: (...a) => _msgHandlersRef.current.handleInterruptSubmit(...a),
    openNlSqlDebug: (...a) => _msgHandlersRef.current.openNlSqlDebug(...a),
  }), []); // created once — never changes identity

  // Recomputed only when `messages` actually changes, not on every phaseGroups/pdf-state tick.
  const visibleMessages = useMemo(
    () => messages.filter((msg) => {
      if (msg.type === 'assistant' || msg.message_type === 'assistant') return false;
      // Plan card badge already says Approved — hide redundant approve/Approved bubbles.
      if (isPlanControlUserReply(msg)) return false;
      return Boolean(msg.content || msg.chartData || msg.interruptType);
    }),
    [messages]
  );
  const lastBotMessageId = useMemo(() => {
    for (let i = visibleMessages.length - 1; i >= 0; i--) {
      if (visibleMessages[i].type === 'bot') return visibleMessages[i].id;
    }
    return null;
  }, [visibleMessages]);

  const isWelcomeSkeletonVisible =
    !isAwaitingNewSessionMessages &&
    messages.length === 1 &&
    messages[0].type === 'bot' &&
    messages[0].content === DEFAULT_WELCOME_BOT_MESSAGE;

  return (
    <>
      <div className="flex min-h-screen bg-[#080c14] text-slate-100">
        {/* Main Chat Area — min-w-0 so debug sidebar can crush width */}
        <div ref={chatLayoutRef} className="flex-1 min-w-0 flex flex-col p-2 sm:p-3 md:p-4 lg:p-6 xl:p-8 bg-[#15161A] !pb-0 !pt-0 transition-all duration-300">
          <div className="w-full flex flex-col">
            {/* Chat Header (main chat area only) */}
            <div className="sticky top-0 z-20 -mx-2 sm:-mx-3 md:-mx-4 lg:-mx-6 xl:-mx-8 mb-2 sm:mb-3">
              <div className="px-2 sm:px-3 md:px-4 lg:px-6 xl:px-8 h-[66px] bg-[#15161A]/98 text-white border-b border-white/10 backdrop-blur-sm">
                <div className="w-full h-full relative flex items-center justify-center">
                  <button
                    type="button"
                    aria-label="Collapse sidebar"
                    onClick={onSidebarToggle}
                    className="absolute left-0 top-1/2 -translate-y-1/2 w-7 h-7 transition-opacity hover:opacity-90 flex items-center justify-center"
                  >
                    <span className="relative block w-4 h-3.5">
                      <span className="absolute left-0 top-0 h-[2px] w-4 rounded-full bg-slate-200" />
                      <span className="absolute left-0 top-1/2 -translate-y-1/2 h-[2px] w-4 rounded-full bg-slate-200" />
                      <span className="absolute left-0 bottom-0 h-[2px] w-4 rounded-full bg-slate-200" />
                      <span className="absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 w-5 h-5 rounded-full bg-white/10 blur-[1px]" />
                    </span>
                  </button>

                  <div className="absolute right-0 top-1/2 -translate-y-1/2 flex items-center gap-2">
                    <div className="relative">
                      <button
                        type="button"
                        onClick={handleShareSession}
                        className="w-7 h-7 rounded-full flex items-center justify-center bg-white/8 border border-white/10 hover:bg-white/15 transition-colors"
                        title="Share chat"
                      >
                        <Share2 className="w-3.5 h-3.5 text-slate-300" />
                      </button>
                      {isShareModalOpen && (
                        <>
                          <div className="fixed inset-0 z-40" onClick={() => setIsShareModalOpen(false)} />
                          <div className="absolute right-0 top-full mt-2 z-50 w-44 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl p-3 flex flex-col items-center gap-1.5">
                            <div className="absolute -top-1.5 right-2.5 w-3 h-3 bg-[#1f2024] border-l border-t border-[#383838] rotate-45" />
                            <Share2 className="w-4 h-4 text-[#C4A7FF]" />
                            <p className="text-xs font-semibold text-white">Coming Soon</p>
                            <p className="text-[11px] text-gray-400 text-center leading-4">Sharing will be available soon!</p>
                          </div>
                        </>
                      )}
                    </div>
                    <div className="w-7 h-7 rounded-full overflow-hidden bg-[#101a2b] border border-[#223049] flex items-center justify-center">
                      <img
                        src={userAvatarSrc || DEFAULT_USER_AVATAR_SRC}
                        alt="Avatar"
                        className="w-full h-full object-cover"
                        onError={handleUserAvatarError}
                      />
                    </div>
                  </div>

                  <div className="min-w-0 text-center px-16">
                    <div className="text-[15px] leading-none font-semibold truncate text-slate-100">{activeSessionName}</div>
                  </div>
                </div>
              </div>
            </div>

            <div className="max-w-6xl mx-auto w-full flex flex-col">
            {/* Notification */}
            {notification && (
              <div className={`mb-2 sm:mb-3 md:mb-4 p-2 sm:p-3 rounded-lg border ${notification.type === 'success'
                ? 'bg-emerald-500/10 border-emerald-400/30 text-emerald-200'
                : notification.type === 'error'
                  ? 'bg-red-500/10 border-red-400/30 text-red-200'
                  : 'bg-blue-500/10 border-blue-400/30 text-blue-200'
                }`}>
                <div className="flex items-center justify-between">
                  <span className="text-xs sm:text-sm font-medium">{notification.message}</span>
                  <button
                    onClick={() => setNotification(null)}
                    className="text-slate-400 hover:text-slate-200"
                  >
                    ×
                  </button>
                </div>
              </div>
            )}

            {/* Chat Messages */}
            <div className={"rounded-lg flex flex-col justify-center items-center relative" + (hasMessages ? " pb-32 " : isWelcomeSkeletonVisible ? "" : (needsConnectionSetup || isResolvingConnection ? " mt-[22vh]" : " mt-[30vh]"))}>
              <div
                ref={messagesContainerRef}
                className={"w-full space-y-2 sm:space-y-3 md:space-y-4" + (hasMessages ? " pb-[10%]" : "")}
              >
                {/* Load Older Messages Button / spinner — shared fixed-height slot so
                    swapping between them never shifts the messages below. */}
                {(hasMoreMessages || isLoadingMore) && effectiveSessionId && (
                  <div className="h-[68px] flex flex-col items-center justify-center">
                    {isLoadingMore ? (
                      <>
                        <Loader2 className="h-6 w-6 text-[#7B61FF] animate-spin" />
                        <p className="text-xs text-slate-400 mt-2">Loading older messages...</p>
                      </>
                    ) : (
                      <button
                        onClick={loadMoreMessages}
                        className="px-4 py-2 bg-blue-500/15 text-blue-200 border border-blue-400/30 rounded-full hover:bg-blue-500/25 transition-colors text-sm font-medium shadow-sm"
                      >
                        Load older messages
                      </button>
                    )}
                  </div>
                )}

                {isAwaitingNewSessionMessages && currentPage === 1 ? (
                  <div className="w-full space-y-4">
                    <div className="flex justify-end">
                      <div className="flex items-start space-x-2 sm:space-x-3 max-w-[92%] w-auto flex-row-reverse space-x-reverse">
                        <div className="w-[38px] h-[38px] rounded-full flex items-center justify-center flex-shrink-0 overflow-hidden bg-[#15161A] ml-3 mr-0">
                          <img src={pendingSkeletonUserAvatar || userAvatarSrc || DEFAULT_USER_AVATAR_SRC} className="w-full h-full object-cover rounded-full" alt="User" onError={handleUserAvatarError} />
                        </div>
                        <div className="flex flex-col gap-1.5 max-w-full min-w-0">
                          <div className="rounded-[16px] p-2 sm:p-3 md:p-4 max-w-full bg-[#26272B] text-slate-100 border border-white/10">
                            <div className="text-xs sm:text-sm md:text-base whitespace-pre-wrap">
                              {pendingSkeletonUserMessage || '...'}
                            </div>
                          </div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-start">
                      <div className="flex items-start space-x-2 sm:space-x-3 max-w-[92%] w-auto">
                        <div className="w-[38px] h-[38px] rounded-full flex items-center justify-center flex-shrink-0 bg-[#1b2231]">
                          <img src={allySvg} className="w-5 h-5 animate-spin" style={{ animationDuration: '2.5s', animationTimingFunction: 'ease-in-out' }} alt="AI Assistant" />
                        </div>
                        {isLoading ? (
                          <div className="rounded-2xl border border-white/10 bg-[#15161A] overflow-hidden max-w-[95%] flex-1">
                            <div className="flex items-center gap-2 px-4 py-3">
                              <span className="flex items-end gap-1 text-base font-medium text-[#F9FAFB] whitespace-nowrap">
                                Thinking
                                <span className="flex space-x-0.5 pb-1">
                                  <span className="w-1 h-1 bg-[#F9FAFB] rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
                                  <span className="w-1 h-1 bg-[#F9FAFB] rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
                                  <span className="w-1 h-1 bg-[#F9FAFB] rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
                                </span>
                              </span>
                            </div>
                            {phaseGroups.length > 0 && (
                              <ActivityTimeline
                                groups={phaseGroups}
                                isLive={true}
                                connectionType={getCurrentConnection()?.type || null}
                                collapsed={false}
                                onToggleStep={(stepId) => setPhaseGroups(prev => toggleStep(prev, stepId))}
                                onToggleGroup={(phaseKey) => setPhaseGroups(prev => toggleGroup(prev, phaseKey))}
                              />
                            )}
                          </div>
                        ) : (
                          <div className="flex flex-col gap-1.5 max-w-full min-w-0">
                            <div className="rounded-2xl p-2 sm:p-3 md:p-4 max-w-full bg-[#1E1F24] text-slate-100 border border-white/10">
                              <div className="space-y-2">
                                <div className="h-3 bg-slate-600/70 rounded animate-pulse w-24"></div>
                                <div className="h-4 bg-slate-600/70 rounded animate-pulse w-full"></div>
                                <div className="h-4 bg-slate-600/70 rounded animate-pulse w-5/6"></div>
                              </div>
                            </div>
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                ) : messages.length === 1 && messages[0].type === 'bot' && messages[0].content === DEFAULT_WELCOME_BOT_MESSAGE ? (
                  <div className="w-full space-y-4 py-4">
                    <div className="flex justify-end">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#15161A] border border-white/10">
                          <div className="h-4 bg-slate-500/60 rounded animate-pulse w-40 ml-auto"></div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-start">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#1E1F24] border border-white/10">
                          <div className="space-y-2">
                            <div className="h-3 bg-slate-600/70 rounded animate-pulse w-28"></div>
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-full"></div>
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-5/6"></div>
                          </div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-end">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#15161A] border border-white/10">
                          <div className="h-4 bg-slate-500/60 rounded animate-pulse w-2/3 ml-auto"></div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-start">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#1E1F24] border border-white/10">
                          <div className="space-y-2">
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-full"></div>
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-4/6"></div>
                          </div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-end">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#15161A] border border-white/10">
                          <div className="h-4 bg-slate-500/60 rounded animate-pulse w-1/2 ml-auto"></div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-start">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#1E1F24] border border-white/10">
                          <div className="space-y-2">
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-11/12"></div>
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-3/5"></div>
                          </div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-end">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#15161A] border border-white/10">
                          <div className="h-4 bg-slate-500/60 rounded animate-pulse w-3/4 ml-auto"></div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-start">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#1E1F24] border border-white/10">
                          <div className="space-y-2">
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-full"></div>
                            <div className="h-4 bg-slate-600/70 rounded animate-pulse w-2/3"></div>
                          </div>
                        </div>
                      </div>
                    </div>

                    <div className="flex justify-end">
                      <div className="w-[90%] max-w-full lg:max-w-6xl">
                        <div className="rounded-2xl p-2 sm:p-3 md:p-4 bg-[#15161A] border border-white/10">
                          <div className="h-4 bg-slate-500/60 rounded animate-pulse w-1/3 ml-auto"></div>
                        </div>
                      </div>
                    </div>
                  </div>
                ) : messages.length === 1 && messages[0].type === 'bot' && !messages[0].content && !(hasMessages || sessionId) ? (
                  isResolvingConnection ? (
                    <div className="flex flex-col items-center justify-center w-full px-4 py-8 gap-3">
                      <Loader2 className="w-7 h-7 text-[#7B61FF] animate-spin" />
                      <p className="text-sm text-slate-400">Loading connections...</p>
                    </div>
                  ) : needsConnectionSetup ? (
                    <div className="flex justify-center w-full px-4">
                      <div className="w-full max-w-[420px] rounded-2xl border border-[#7B61FF]/30 bg-[#1B1C21] p-5 sm:p-6 shadow-2xl">
                        <div className="flex items-center gap-3 mb-5">
                          <div className="w-10 h-10 rounded-xl bg-[#7B61FF]/15 border border-[#7B61FF]/25 flex items-center justify-center shrink-0">
                            <Database className="w-5 h-5 text-[#8586ef]" />
                          </div>
                          <div className="text-left min-w-0">
                            <h2 className="text-slate-100 text-[15px] sm:text-base font-semibold leading-snug">
                              Connect a database to get started
                            </h2>
                            <p className="text-slate-400 text-xs mt-0.5 leading-snug">
                              Required before Ally can analyze your data
                            </p>
                          </div>
                        </div>

                        <div className="space-y-2.5 mb-5">
                          {[
                            'Open Settings → Connections',
                            'Add your database connection',
                            'Return here to start chatting',
                          ].map((step, index) => (
                            <div
                              key={step}
                              className="flex items-center gap-3 rounded-xl bg-[#0F1016] border border-white/5 px-3 py-2.5"
                            >
                              <span className="w-6 h-6 rounded-full bg-[#7B61FF]/20 text-[#C4B5FF] text-[11px] font-semibold flex items-center justify-center shrink-0">
                                {index + 1}
                              </span>
                              <span className="text-sm text-slate-300 text-left leading-snug">{step}</span>
                            </div>
                          ))}
                        </div>

                        <button
                          type="button"
                          onClick={() => navigate('/settings?tab=connections')}
                          className="w-full inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-xl bg-[#7B61FF] hover:bg-[#6A52E8] text-white text-sm font-medium transition-colors"
                        >
                          Go to Connections
                        </button>
                      </div>
                    </div>
                  ) : (
                    <div className="flex justify-center w-full py-8">
                      <h2 className="text-slate-100 text-[30px] font-semibold mb-[15px]">
                        Ask me anything about your data...
                      </h2>
                    </div>
                  )
                ) : (
                  visibleMessages.map((message) => {
                      const feedbackStatus = feedbackStatusByMessageId[message.id] || 'none';
                      const isLastBotMsg = lastBotMessageId === message.id;
                      const isLastBotMessage =
                        isLastBotMsg &&
                        !isLoading &&
                        phaseGroups.length > 0;
                      // Prefer botMessageId so a pending plan stays interactive even when
                      // a user reply ("approved") is the chronologically last message.
                      const isActiveInterruptMessage = !!activeInterrupt && !activeInterrupt.resolved && (
                        activeInterrupt.botMessageId != null
                          ? String(message.id) === String(activeInterrupt.botMessageId)
                          : isLastBotMsg
                      );
                      const resolvedChartType = messageChartTypes[message.id] || message.chartData?.type;
                      const isMetricType = isMetricChartType(resolvedChartType);
                      // Only the active row's phaseGroups identity changes per stream chunk;
                      // every other row keeps the same empty-array reference so React.memo skips it.
                      const rowPhaseGroups = isLastBotMessage ? phaseGroups : EMPTY_PHASE_GROUPS;

                      return (
                        <ChatMessageRow
                          key={message.id}
                          message={message}
                          isLastBotMessage={isLastBotMessage}
                          isActiveInterruptMessage={isActiveInterruptMessage}
                          phaseGroups={rowPhaseGroups}
                          isPipelineOpen={isPipelineOpen}
                          pipelineDuration={pipelineDuration}
                          feedbackStatus={feedbackStatus}
                          resolvedChartType={resolvedChartType}
                          isMetricType={isMetricType}
                          activeInlineFilterMessageId={activeInlineFilterMessageId}
                          activeChartMoreMenuMessageId={activeChartMoreMenuMessageId}
                          isDownloadingPdf={!!downloadingPdfByMessageId[message.id]}
                          canGiveFeedback={canGiveFeedback}
                          effectiveConnectionId={effectiveConnectionId}
                          sessionConnectionId={sessionConnectionId}
                          connectionNameById={connectionNameById}
                          connectionType={getCurrentConnection()?.type || null}
                          isSavingChart={isSavingChart}
                          activeInterrupt={activeInterrupt}
                          isLoading={isLoading}
                          setIsPipelineOpen={setIsPipelineOpen}
                          setPhaseGroups={setPhaseGroups}
                          setActiveInlineFilterMessageId={setActiveInlineFilterMessageId}
                          setActiveChartMoreMenuMessageId={setActiveChartMoreMenuMessageId}
                          setExpandedChartMessage={setExpandedChartMessage}
                          setExpandedChartShowFilterControl={setExpandedChartShowFilterControl}
                          handlers={stableMsgHandlers}
                          copiedMsgId={copiedMsgId}
                          connections={connections}
                          onOpenPdf={openCitation}
                        />
                      );
                    })
                )}

                {/* Single outer accordion — live while loading */}
                {isLoading && !isAwaitingNewSessionMessages && !hasRenderedResponseForRequest && (
                  <div className="flex justify-start">
                    <div className="flex items-start space-x-2 sm:space-x-3 max-w-[92%] w-auto">
                      <div className="w-[38px] h-[38px] rounded-full flex items-center justify-center flex-shrink-0 bg-[#1b2231]">
                        <img src={allySvg} className="w-5 h-5 animate-spin" style={{ animationDuration: '2.5s', animationTimingFunction: 'ease-in-out' }} alt="AI Assistant" />
                      </div>
                      <div className="rounded-2xl border border-white/10 bg-[#15161A] overflow-hidden max-w-[95%] flex-1">
                        {/* Outer header — always visible, non-interactive while loading */}
                        <div className="flex items-center gap-2 px-4 py-3">
                          <span className="flex items-end gap-1 text-base font-medium text-[#F9FAFB] whitespace-nowrap">
                            Thinking
                            <span className="flex space-x-0.5 pb-1">
                              <span className="w-1 h-1 bg-[#F9FAFB] rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
                              <span className="w-1 h-1 bg-[#F9FAFB] rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
                              <span className="w-1 h-1 bg-[#F9FAFB] rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
                            </span>
                          </span>
                        </div>
                        {/* Phase groups stream in below the header */}
                        {phaseGroups.length > 0 && (
                          <ActivityTimeline
                            groups={phaseGroups}
                            isLive={true}
                            connectionType={getCurrentConnection()?.type || null}
                            collapsed={false}
                            onToggleStep={(stepId) => setPhaseGroups(prev => toggleStep(prev, stepId))}
                            onToggleGroup={(phaseKey) => setPhaseGroups(prev => toggleGroup(prev, phaseKey))}
                          />
                        )}
                      </div>
                    </div>
                  </div>
                )}


                {/* Follow-up suggestion chips */}
                {!isLoading && followupSuggestions.length > 0 && (
                  <div className="flex justify-start mb-2">
                    <div className="flex items-start max-w-[92%] w-auto">
                      <div className="w-[38px] flex-shrink-0" />
                      <div className="flex flex-wrap gap-2 pt-1">
                        {followupSuggestions.map((suggestion, i) => (
                          <button
                            key={i}
                            onClick={() => {
                              setInputValue('');
                              handleSendMessage(suggestion);
                            }}
                            className="px-3 py-1.5 rounded-full border border-white/20 bg-[#0f1420] text-sm text-slate-200 hover:bg-[#1a2435] hover:border-white/30 transition-colors shadow-sm"
                          >
                            {suggestion}
                          </button>
                        ))}
                      </div>
                    </div>
                  </div>
                )}

                <div ref={messagesEndRef} />
              </div>

            </div>

            {/* Input Area - Fixed Bottom */}
            {(tresListedUser || activeConnectionId || activeGroupId) && !isResolvingConnection && !needsConnectionSetup && (
            <div
              className={
                (hasMessages || sessionId)
                  ? "fixed bottom-0 z-20 pointer-events-none bg-transparent backdrop-blur-md pb-4"
                  : "w-full pointer-events-none"
              }
              style={
                (hasMessages || sessionId) && inputDockStyle.width > 0
                  ? { left: inputDockStyle.left, width: inputDockStyle.width }
                  : undefined
              }
            >
              <div className="max-w-full lg:max-w-6xl mx-auto pointer-events-auto">
                {mavenRestriction && (
                  <div className="mb-3 px-1">
                    <MavenRestrictionBanner
                      title={mavenRestriction.title}
                      message={mavenRestriction.message}
                      onDismiss={() => setMavenRestriction(null)}
                    />
                  </div>
                )}
                {isDocumentActive && !documentReady && (
                  <div className="mb-3 px-3 py-2 rounded-xl border border-amber-500/30 bg-amber-500/10 text-[12px] text-amber-200">
                    {documentSessionExpired ? (
                      'Session expired — please log in again to continue indexing this document.'
                    ) : isDocumentIngestFailed(documentIngest)
                      ? (documentIngest?.error || 'Document ingest failed. Retry from Connections.')
                      : `Indexing ${Array.isArray(documentIngest?.files) && documentIngest.files.length > 1 ? `${documentIngest.files.length} documents` : 'document'}${documentIngest?.percent != null ? ` · ${documentIngest.percent}%` : ''}${documentIngest?.step ? ` · ${documentIngest.step}` : ''}. Ask is disabled until complete.`}
                  </div>
                )}
                {/* Input Container */}
                <div className="bg-[#7B61FF1A] rounded-2xl border border-[#7B61FF]/40 shadow-2xl w-full min-w-0">
                  <div className="px-5 pt-4 pb-3">
                    <div className="mb-3">
                      <div className="connection-dropdown relative inline-flex">
                        <button
                          type="button"
                          onClick={() => {
                            if (tresListedUser) return;
                            setShowConnectionDropdown((prev) => !prev);
                          }}
                          className={[
                            'inline-flex items-center gap-2',
                            'text-[15px] font-large text-slate-200/90',
                            'hover:text-slate-100 transform-gpu transition-all duration-150 ease-out active:scale-90',
                            tresListedUser ? 'cursor-default' : 'cursor-pointer',
                          ].join(' ')}
                          title={
                            tresListedUser
                              ? undefined
                              : isConnectionLocked
                                ? 'Changing source starts a new chat'
                                : 'Select database connection or group'
                          }
                        >
                          <Database className="w-3.5 h-3.5 text-slate-300" />
                          <span className="truncate max-w-[240px]">
                            {activeGroupId
                              ? (activeGroup?.connectionName || activeGroup?.name || `Group #${activeGroupId}`)
                              : activeConnectionId
                                ? (getCurrentConnection()?.connectionName || 'Select Database')
                                : 'Select Database'}
                          </span>
                          {!tresListedUser && (
                            <ChevronDown className={`w-3.5 h-3.5 text-slate-400 transition-transform ${showConnectionDropdown ? 'rotate-180' : ''}`} />
                          )}
                        </button>

                        {!tresListedUser && showConnectionDropdown && (
                          <div className="absolute left-0 bottom-full mb-2 w-72 bg-[#0f1420] rounded-xl shadow-2xl border border-white/15 overflow-hidden z-30">
                            <div className="p-2 max-h-72 overflow-y-auto">
                              {loadingConnections ? (
                                <div className="flex items-center justify-center py-4">
                                  <Loader2 className="w-4 h-4 animate-spin text-[#8586ef]" />
                                  <span className="ml-2 text-slate-300 text-xs sm:text-sm">Loading connections...</span>
                                </div>
                              ) : connectionsError ? (
                                <div className="text-center py-4 text-red-300">
                                  <p className="text-xs sm:text-sm">Error loading connections</p>
                                  <button
                                    type="button"
                                    onClick={handleRefreshConnections}
                                    className="mt-2 text-xs text-[#8586ef] hover:underline"
                                  >
                                    Retry
                                  </button>
                                </div>
                              ) : connections.length === 0 && activeGroupsForPicker.length === 0 ? (
                                <div className="text-center py-4 text-slate-400">
                                  <p className="text-xs sm:text-sm">No connections available</p>
                                </div>
                              ) : (
                                <>
                                  {connections.length > 0 && (
                                    <div className="px-2 py-1 text-[10px] uppercase tracking-wide text-slate-500">
                                      Connections
                                    </div>
                                  )}
                                  {connections.map((connection) => (
                                    <button
                                      type="button"
                                      key={`conn-${connection.id}`}
                                      onClick={() => handleSourceSelect('connection', connection.id)}
                                      className="w-full text-left px-3 py-2 hover:bg-white/5 rounded-md transition-colors"
                                    >
                                      <div className="flex items-center justify-between gap-2">
                                        <span className="text-sm font-medium text-slate-100 truncate">
                                          {connection.connectionName || connection.connection_name || connection.name}
                                        </span>
                                        <div className="flex items-center gap-2 flex-shrink-0">
                                          {isDocumentConnection(connection) && connection.ingest_status && connection.ingest_status !== 'completed' ? (
                                            <span className="text-[10px] text-amber-300">
                                              {connection.ingest_status}
                                              {connection.ingest_percent != null ? ` ${connection.ingest_percent}%` : ''}
                                            </span>
                                          ) : null}
                                          {isSourceSelected('connection', connection.id) && (
                                            <div className="w-2 h-2 bg-[#8586ef] rounded-full" />
                                          )}
                                        </div>
                                      </div>
                                    </button>
                                  ))}
                                  {activeGroupsForPicker.length > 0 && (
                                    <div className="px-2 pt-2 pb-1 text-[10px] uppercase tracking-wide text-slate-500">
                                      Groups
                                    </div>
                                  )}
                                  {activeGroupsForPicker.map((group) => (
                                    <button
                                      type="button"
                                      key={`group-${group.id}`}
                                      onClick={() => handleSourceSelect('group', group.id)}
                                      className="w-full text-left px-3 py-2 hover:bg-white/5 rounded-md transition-colors"
                                    >
                                      <div className="flex items-center justify-between gap-2">
                                        <div className="min-w-0">
                                          <span className="text-sm font-medium text-slate-100 truncate block">
                                            {group.connectionName || group.name || `Group #${group.id}`}
                                          </span>
                                          <span className="text-[11px] text-slate-500 truncate block">
                                            {(group.members || [])
                                              .map((m) => m.connection_name || m.connection_id)
                                              .filter(Boolean)
                                              .join(' · ') || 'Multi-source'}
                                          </span>
                                        </div>
                                        {isSourceSelected('group', group.id) && (
                                          <div className="w-2 h-2 bg-[#8586ef] rounded-full ml-2 flex-shrink-0" />
                                        )}
                                      </div>
                                    </button>
                                  ))}
                                </>
                              )}
                            </div>
                          </div>
                        )}
                      </div>
                    </div>
                    {messageQueue.length > 0 && (
                      <div className="flex flex-col gap-1 px-3 pb-2">
                        {messageQueue.map((msg, i) => (
                          <div
                            key={i}
                            className="flex items-center gap-2 px-2.5 py-1.5 rounded-xl bg-[#7B61FF]/10 border border-[#7B61FF]/25"
                          >
                            <Loader2 className="w-3 h-3 animate-spin text-[#7B61FF] flex-shrink-0" />
                            <span className="flex-1 min-w-0 text-[12px] text-[#a99dff] truncate">{msg}</span>
                            <button
                              onClick={() => {
                                const updated = messageQueue.filter((_, idx) => idx !== i);
                                messageQueueRef.current = updated;
                                setMessageQueue(updated);
                              }}
                              className="flex-shrink-0 text-[#7B61FF]/50 hover:text-[#a99dff] transform-gpu transition-all duration-150 ease-out active:scale-75"
                              title="Cancel this queued message"
                            >
                              <X className="w-3 h-3" />
                            </button>
                          </div>
                        ))}
                      </div>
                    )}
                    <div className="min-h-[56px] max-h-60 rounded-2xl border border-[#7B61FF]/40 border-b-0 bg-[#7B61FF1A] px-3 py-2 overflow-hidden">
                      <div className="flex items-end gap-2 h-full">
                        <textarea
                          ref={inputRef}
                          value={inputValue}
                          onChange={(e) => setInputValue(e.target.value)}
                          onKeyDown={handleKeyPress}
                          disabled={isLoading || (isDocumentActive && !documentReady) || (activeInterrupt && !activeInterrupt.resolved && !isInterruptMainInputEnabled(activeInterrupt))}
                          placeholder={
                            isDocumentActive && !documentReady
                              ? (isDocumentIngestFailed(documentIngest)
                                ? 'Document ingest failed — retry from Connections'
                                : 'Document still indexing…')
                              : isDocumentActive
                                ? (Array.isArray(documentIngest?.files) && documentIngest.files.length > 1
                                  ? 'Ask about these documents'
                                  : 'Ask about this document')
                              : activeInterrupt && !activeInterrupt.resolved
                              ? isInterruptMainInputEnabled(activeInterrupt)
                                ? (isStaleHintFreeText(activeInterrupt.interruptType, activeInterrupt.interruptPayload)
                                  ? 'Type a data source name and hit Send...'
                                  : (activeInterrupt.interruptType === 'plan_approval'
                                      || activeInterrupt.interruptType === 'plan_preview')
                                    ? "Type 'approved' to accept, or describe changes…"
                                    : 'Type your answer and hit Send...')
                                : 'Respond in the chat above to continue...'
                              : 'Message Ally'
                          }
                          className="w-full bg-transparent text-grey-100 placeholder-grey-100 resize-none outline-none text-[15px] leading-6 overflow-y-auto disabled:opacity-60 disabled:cursor-not-allowed"
                          rows="1"
                          style={{ height: '24px' }}
                        />

                        <div className="flex items-center gap-2 pb-0.5">
                          {/* <button
                            type="button"
                            className="w-8 h-8 grid place-items-center text-slate-200 hover:text-white transition-colors"
                            title="Add"
                          >
                            <Plus className="w-5 h-5" />
                          </button> */}

                          {browserSupportsSpeechRecognition && (
                            <button
                              type="button"
                              onClick={listening ? handleStopListening : handleStartListening}
                              className="w-8 h-8 flex items-center justify-center rounded-full flex-shrink-0 transform-gpu transition-transform duration-150 ease-out active:scale-90"
                              title={listening ? 'Stop listening' : 'Start voice input'}
                              style={{ background: '#7B61FF' }}
                            >
                              <svg
                                xmlns="http://www.w3.org/2000/svg"
                                viewBox="0 0 24 24"
                                width="22"
                                height="22"
                                fill="none"
                                aria-hidden="true"
                              >
                                {/* Left bar — centered at x=7 */}
                                <rect
                                  x="6" y="8" width="2.5" height="10" rx="1.25" fill="white"
                                  style={listening ? { transformOrigin: '7.25px 13px', animation: 'barLeft 0.7s ease-in-out infinite' } : {}}
                                />
                                {/* Middle bar — centered at x=12 */}
                                <rect
                                  x="10.75" y="4" width="2.5" height="16" rx="1.25" fill="white"
                                  style={listening ? { transformOrigin: '12px 12px', animation: 'barMid 0.7s ease-in-out infinite 0.15s' } : {}}
                                />
                                {/* Right bar — centered at x=17 */}
                                <rect
                                  x="15.5" y="8" width="2.5" height="10" rx="1.25" fill="white"
                                  style={listening ? { transformOrigin: '16.75px 13px', animation: 'barRight 0.7s ease-in-out infinite 0.3s' } : {}}
                                />
                              </svg>
                              <style>{`
                                @keyframes barLeft {
                                  0%, 100% { transform: scaleY(1); }
                                  50% { transform: scaleY(1.5); }
                                }
                                @keyframes barMid {
                                  0%, 100% { transform: scaleY(1); }
                                  50% { transform: scaleY(0.6); }
                                }
                                @keyframes barRight {
                                  0%, 100% { transform: scaleY(1); }
                                  50% { transform: scaleY(1.5); }
                                }
                              `}</style>
                            </button>
                          )}

                          <button
                            type="button"
                            onClick={() => {
                              if (activeInterrupt && !activeInterrupt.resolved && isInterruptMainInputEnabled(activeInterrupt)) {
                                const answer = inputValue.trim();
                                if (!answer) return;
                                setInputValue('');
                                handleInterruptSubmit(buildMainInputInterruptResumeValue(activeInterrupt.interruptType, answer));
                                return;
                              }
                              handleSendMessage();
                            }}
                            disabled={
                              isLoading || !inputValue.trim() || (isDocumentActive && !documentReady) || (
                              activeInterrupt && !activeInterrupt.resolved
                                ? !isInterruptMainInputEnabled(activeInterrupt)
                                : false
                              )
                            }
                            className="w-8 h-8 flex items-center justify-center rounded-full bg-[#7B61FF] hover:bg-[#6a50ee] text-white transform-gpu transition-all duration-150 ease-out active:scale-90 disabled:opacity-40 disabled:cursor-not-allowed"
                            title={isLoading ? 'Waiting for current response' : 'Send message'}
                          >
                            <Send className="w-4 h-4" />
                          </button>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
            )}

            </div>

            {/* Feedback Modal for "Not Satisfied" */}
            {isFeedbackModalOpen && (
              <div
                className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm"
                onClick={closeFeedbackModal}
              >
                <div
                  className="bg-[#1f2024] rounded-lg shadow-xl w-full max-w-md p-4 border border-[#383838]"
                  onClick={(event) => event.stopPropagation()}
                >
                  <h3 className="text-sm font-semibold text-white mb-2">
                    What went wrong?
                  </h3>
                  <p className="text-xs text-gray-400 mb-3">
                    Tell us what was incorrect so we can improve future answers.
                    {' '}
                    <span className="text-gray-300 font-medium">Required</span>
                  </p>
                  <textarea
                    className="w-full border border-[#383838] rounded-md p-2 text-sm text-gray-200 bg-[#15161A] resize-y min-h-[80px] focus:outline-none focus:ring-1 focus:ring-[#8E51FF] placeholder:text-gray-500"
                    placeholder="e.g. It used the wrong table, or missed a filter..."
                    value={feedbackComment}
                    onChange={(e) => setFeedbackComment(e.target.value)}
                    disabled={feedbackModalSubmitting}
                  />
                  <div className="mt-4 flex justify-end gap-2">
                    <button
                      type="button"
                      onClick={closeFeedbackModal}
                      disabled={feedbackModalSubmitting}
                      className="px-3 py-1.5 text-xs rounded-md border border-[#383838] text-gray-300 hover:bg-[#2d2f34] disabled:opacity-50"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      onClick={handleSubmitNotSatisfied}
                      disabled={feedbackModalSubmitting || !feedbackComment.trim()}
                      className="px-3 py-1.5 text-xs rounded-md bg-[#8E51FF] text-white hover:bg-[#7c3aed] disabled:opacity-50 flex items-center gap-1"
                    >
                      {feedbackModalSubmitting && (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      )}
                      <span>Submit</span>
                    </button>
                  </div>
                </div>
              </div>
            )}

            {/* Connection change → new chat confirmation */}
            {showConnectionChangeModal && (
              <div
                className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm"
                onClick={handleCancelConnectionChange}
              >
                <div
                  className="bg-[#1f2024] rounded-lg shadow-xl w-full max-w-md p-4 border border-[#383838]"
                  onClick={(event) => event.stopPropagation()}
                >
                  <h3 className="text-sm font-semibold text-white mb-2">
                    Start a new chat?
                  </h3>
                  <p className="text-xs text-gray-400 mb-4 leading-relaxed">
                    Changing the data source will take you to a new chat session
                    {pendingConnectionChangeName ? (
                      <>
                        {' '}with <span className="text-gray-200 font-medium">{pendingConnectionChangeName}</span> selected
                      </>
                    ) : null}
                    . Your current chat stays as-is.
                  </p>
                  <div className="flex justify-end gap-2">
                    <button
                      type="button"
                      onClick={handleCancelConnectionChange}
                      className="px-3 py-1.5 text-xs rounded-md border border-[#383838] text-gray-300 hover:bg-[#2d2f34]"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      onClick={handleConfirmConnectionChange}
                      className="px-3 py-1.5 text-xs rounded-md bg-[#8E51FF] text-white hover:bg-[#7c3aed]"
                    >
                      Start new chat
                    </button>
                  </div>
                </div>
              </div>
            )}

            {/* Connection switch transition overlay */}
            {isConnectionChangeTransitioning && (
              <div className="fixed inset-0 z-40 flex items-center justify-center bg-[#15161A]/85 backdrop-blur-sm">
                <div className="flex flex-col items-center gap-3 px-6 py-5 rounded-xl border border-white/10 bg-[#1f2024] shadow-xl">
                  <Loader2 className="w-6 h-6 text-[#8E51FF] animate-spin" />
                  <p className="text-sm text-slate-200 font-medium">Opening new chat…</p>
                  {getCurrentConnection()?.connectionName ? (
                    <p className="text-xs text-slate-400">
                      Switching to {getCurrentConnection().connectionName}
                    </p>
                  ) : null}
                </div>
              </div>
            )}

            {/* Feedback conflict picker (409) */}
            {feedbackConflict && (
              <div
                className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm"
                onClick={() => {
                  if (!conflictSubmitting) handleCancelFeedbackConflict();
                }}
              >
                <div
                  className="bg-[#1f2024] rounded-lg shadow-xl w-full max-w-md p-4 border border-[#383838]"
                  onClick={(event) => event.stopPropagation()}
                >
                  <FeedbackConflictPicker
                    detail={feedbackConflict.detail}
                    choice={conflictChoice}
                    onChoice={setConflictChoice}
                    existingId={conflictExistingId}
                    onExistingId={setConflictExistingId}
                    replacement={conflictReplacement}
                    onReplacement={setConflictReplacement}
                    submitting={conflictSubmitting}
                    onConfirm={handleConfirmFeedbackConflict}
                    onCancel={handleCancelFeedbackConflict}
                    dark
                  />
                </div>
              </div>
            )}

            {expandedChartMessage?.chartData && createPortal(
              <div
                className="fixed inset-0 z-[9999] bg-black/75"
                onClick={closeExpandedChart}
              >
                <div
                  className="w-screen h-screen bg-[#15161A] text-slate-100 p-3 sm:p-4 overflow-hidden flex flex-col"
                  onClick={(event) => event.stopPropagation()}
                >
                  <div className="flex items-center justify-between mb-3 flex-shrink-0">
                    <h3 className="text-sm sm:text-base font-semibold text-slate-100">
                      {expandedChartMessage.chartData.title || expandedChartMessage.prompt || 'Expanded Chart'}
                    </h3>
                    <button
                      onClick={closeExpandedChart}
                      className="text-slate-400 hover:text-slate-200 transition-colors"
                      aria-label="Close fullscreen chart"
                    >
                      <X className="w-5 h-5" />
                    </button>
                  </div>
                  <div className="w-full flex-1 min-h-0">
                    <div className="w-full h-full">
                      <ChartRenderer
                        chartData={{
                          ...expandedChartMessage.chartData,
                          type: messageChartTypes[expandedChartMessage.id] || expandedChartMessage.chartData?.type
                        }}
                        useExternalChatContainer={true}
                        showFilterControlInExternal={expandedChartShowFilterControl}
                        widgetId={expandedChartMessage.id}
                        onChartTypeChange={handleChartTypeChange}
                        onAxisLabelChange={handleChartAxesChange}
                        onSaveChart={handleSaveChart}
                        connectionId={effectiveConnectionId}
                        tableName={expandedChartMessage.chartData.table_name || 'Metric Query'}
                        prompt={expandedChartMessage.prompt || expandedChartMessage.content}
                        isSaving={isSavingChart}
                      />
                    </div>
                  </div>
                  {expandedChartMessage.content && (
                    <div className="mt-3 border-t border-white/10 pt-3 px-1 flex-shrink-0 max-h-[35vh] overflow-auto">
                      <h4 className="text-xs sm:text-sm font-semibold text-slate-200 mb-2">
                        Summary
                      </h4>
                      <div className="text-xs sm:text-sm text-slate-200/90">
                        <MarkdownRenderer content={expandedChartMessage.content} className="chat-ai-markdown" />
                      </div>
                    </div>
                  )}
                </div>
              </div>,
              document.body
            )}
          </div>
        </div>

        {isNlSqlDebugMode() && (
          <NlSqlDebugDrawer
            isOpen={Boolean(nlSqlDebugTarget)}
            onClose={() => setNlSqlDebugTarget(null)}
            runId={nlSqlDebugTarget?.runId}
            messageId={nlSqlDebugTarget?.messageId}
            connectionId={nlSqlDebugTarget?.connectionId}
          />
        )}

        {/* ── Split-Screen Passage Drawer (flex sibling, pushes chat) ───────────────────────── */}
        {/* Shows ONLY the cited pages with the passage highlighted — no full-PDF
            chrome, no toolbar, no second document fetch (blob is cached once).
            Renders alongside the chat as a flex sibling so opening it resizes/pushes
            the chat content rather than overlaying it. */}
        {passageDrawer?.connectionId && (
          <div
            className="pdf-drawer-panel shrink-0 self-start sticky top-0 h-screen w-full sm:w-[52vw] lg:w-[46vw] xl:w-[42vw] bg-[#15161A] border-l border-white/15 shadow-2xl flex flex-col transition-all duration-300 overflow-hidden"
            role="complementary"
            aria-label="Document passage"
          >
            {/* The drawer renders its own header (filename, page label, score
                and the page pager). The wrapper only provides the panel
                chrome, so the two headers do not stack. */}
            <DocumentPassageDrawer
              key={`${passageDrawer.connectionId}::${passageDrawer.jobId || ''}`}
              citation={passageDrawer.citation || null}
              connectionId={passageDrawer.connectionId}
              jobId={passageDrawer.jobId || null}
              filename={passageDrawer.filename || 'Document'}
              onClose={closePassageDrawer}
              dark={true}
            />
          </div>
        )}

      </div >

      {/* Dashboard Selection Modal */}
      {
        showDashboardModal && (
          <div
            className="fixed inset-0 bg-black/70 backdrop-blur-sm flex items-center justify-center z-50"
            onClick={handleCancelSaveChart}
          >
            <div
              className="bg-[#15161A] border border-white/10 rounded-lg shadow-xl max-w-lg w-full mx-4 text-slate-100"
              onClick={(event) => event.stopPropagation()}
            >
              <div className="p-6">
                <div className="flex items-center justify-between mb-4">
                  <h3 className="text-lg font-semibold text-slate-100 flex items-center">
                    <Folder className="w-5 h-5 mr-2 text-[#8586ef]" />
                    Save Chart to Dashboard
                  </h3>
                  <button
                    onClick={handleCancelSaveChart}
                    className="text-slate-400 hover:text-slate-200 transition-colors"
                  >
                    <svg className="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                    </svg>
                  </button>
                </div>

                {/* Save Option Selector */}
                <div className="mb-4">
                  <p className="text-sm text-slate-300 mb-3">
                    Choose where to save this chart:
                  </p>
                  <div className="flex gap-3 mb-4">
                    <button
                      onClick={() => {
                        setSaveOption('existing');
                        setNewDashboardName('');
                        setNewDashboardDescription('');
                      }}
                      className={`flex-1 p-3 border rounded-lg transition-all ${saveOption === 'existing'
                        ? 'border-[#8586ef] bg-[#1b1d2a] text-[#c7c8ff]'
                        : 'border-white/15 hover:border-white/25 text-slate-300 bg-[#10131d]'
                        }`}
                    >
                      <div className="flex items-center justify-center mb-1">
                        <Folder className="w-5 h-5 mr-2" />
                        <span className="font-medium">Existing Dashboard</span>
                      </div>
                      <p className="text-xs text-slate-400">Add to an existing dashboard</p>
                    </button>
                    <button
                      onClick={() => {
                        setSaveOption('new');
                        setSelectedDashboard(null);
                      }}
                      className={`flex-1 p-3 border rounded-lg transition-all ${saveOption === 'new'
                        ? 'border-[#8586ef] bg-[#1b1d2a] text-[#c7c8ff]'
                        : 'border-white/15 hover:border-white/25 text-slate-300 bg-[#10131d]'
                        }`}
                    >
                      <div className="flex items-center justify-center mb-1">
                        <Plus className="w-5 h-5 mr-2" />
                        <span className="font-medium">New Dashboard</span>
                      </div>
                      <p className="text-xs text-slate-400">Create a new dashboard</p>
                    </button>
                  </div>
                </div>

                {/* Existing Dashboard Selection */}
                {saveOption === 'existing' && (
                  <div className="mb-4">
                    <p className="text-sm font-medium text-slate-300 mb-2">
                      Select Dashboard:
                    </p>

                    {loadingDashboards ? (
                      <div className="flex items-center justify-center py-8">
                        <Loader2 className="w-6 h-6 animate-spin text-[#8586ef]" />
                        <span className="ml-2 text-slate-300">Loading dashboards...</span>
                      </div>
                    ) : customDashboards.length === 0 ? (
                      <div className="text-center py-8 text-slate-400 border border-white/15 bg-[#10131d] rounded-lg">
                        <Folder className="w-12 h-12 mx-auto mb-2 text-slate-500" />
                        <p className="text-sm">No custom dashboards available.</p>
                        <p className="text-xs mt-1">Try creating a new dashboard instead.</p>
                      </div>
                    ) : (
                      <div className="space-y-2 max-h-60 overflow-y-auto">
                        {customDashboards.map((dashboard) => (
                          <div
                            key={dashboard.id}
                            onClick={() => setSelectedDashboard(dashboard)}
                            className={`p-3 border rounded-lg cursor-pointer transition-colors ${selectedDashboard?.id === dashboard.id
                              ? 'border-[#8586ef] bg-[#1b1d2a]'
                              : 'border-white/15 hover:border-white/25 hover:bg-[#111423]'
                              }`}
                          >
                            <div className="flex items-center justify-between">
                              <div>
                                <div className="font-medium text-slate-100">{dashboard.name}</div>
                                {dashboard.description && (
                                  <div className="text-sm text-slate-400 mt-1">{dashboard.description}</div>
                                )}
                              </div>
                              {selectedDashboard?.id === dashboard.id && (
                                <div className="w-5 h-5 bg-[#8586ef] rounded-full flex items-center justify-center">
                                  <svg className="w-3 h-3 text-white" fill="currentColor" viewBox="0 0 20 20">
                                    <path fillRule="evenodd" d="M16.707 5.293a1 1 0 010 1.414l-8 8a1 1 0 01-1.414 0l-4-4a1 1 0 011.414-1.414L8 12.586l7.293-7.293a1 1 0 011.414 0z" clipRule="evenodd" />
                                  </svg>
                                </div>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {/* New Dashboard Creation Form */}
                {saveOption === 'new' && (
                  <div className="mb-4">
                    <div className="space-y-4">
                      <div>
                        <label htmlFor="newDashboardName" className="block text-sm font-medium text-slate-300 mb-1">
                          Dashboard Name *
                        </label>
                        <input
                          id="newDashboardName"
                          type="text"
                          value={newDashboardName}
                          onChange={(e) => setNewDashboardName(e.target.value)}
                          placeholder="Enter dashboard name..."
                          className="w-full px-3 py-2 border border-white/15 bg-[#0f1220] text-slate-100 placeholder:text-slate-500 rounded-md focus:ring-2 focus:ring-[#8586ef] focus:border-transparent"
                          required
                        />
                      </div>

                      <div>
                        <label htmlFor="newDashboardDescription" className="block text-sm font-medium text-slate-300 mb-1">
                          Description (Optional)
                        </label>
                        <textarea
                          id="newDashboardDescription"
                          value={newDashboardDescription}
                          onChange={(e) => setNewDashboardDescription(e.target.value)}
                          placeholder="Enter dashboard description..."
                          rows={3}
                          className="w-full px-3 py-2 border border-white/15 bg-[#0f1220] text-slate-100 placeholder:text-slate-500 rounded-md focus:ring-2 focus:ring-[#8586ef] focus:border-transparent"
                        />
                      </div>
                    </div>
                  </div>
                )}

                <div className="flex justify-end space-x-3">
                  <button
                    onClick={handleCancelSaveChart}
                    className="px-4 py-2 text-slate-200 bg-white/10 hover:bg-white/15 rounded-md transition-colors"
                  >
                    Cancel
                  </button>
                  <button
                    onClick={handleConfirmSaveChart}
                    disabled={
                      (saveOption === 'existing' && !selectedDashboard) ||
                      (saveOption === 'new' && !newDashboardName.trim())
                    }
                    className="px-4 py-2 bg-[#8586ef] text-white rounded-md hover:bg-[#7779e9] disabled:bg-slate-700 disabled:text-slate-400 disabled:cursor-not-allowed transition-colors"
                  >
                    {saveOption === 'new' ? 'Create & Save' : 'Save Chart'}
                  </button>
                </div>
              </div>
            </div>
          </div>
        )
      }

      {/* Report Creation Modal */}
      {
        showReportModal && (
          <div
            className="fixed inset-0 bg-black/70 backdrop-blur-sm flex items-center justify-center z-50"
            onClick={handleCancelSaveReport}
          >
            <div
              className="bg-[#15161A] border border-white/10 rounded-lg shadow-xl max-w-md w-full mx-4 text-slate-100"
              onClick={(event) => event.stopPropagation()}
            >
              <div className="p-6">
                <div className="flex items-center justify-between mb-4">
                  <h3 className="text-lg font-semibold text-slate-100 flex items-center">
                    <FileText className="w-5 h-5 mr-2 text-[#8586ef]" />
                    Create New Report
                  </h3>
                  <button
                    onClick={handleCancelSaveReport}
                    className="text-slate-400 hover:text-slate-200 transition-colors"
                  >
                    <svg className="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                    </svg>
                  </button>
                </div>

                <div className="mb-4">
                  <p className="text-sm text-slate-300 mb-3">
                    Create a new report from this chart. Each report is independent and can be viewed in the Reports section.
                  </p>

                  <div className="space-y-4">
                    <div>
                      <label htmlFor="reportName" className="block text-sm font-medium text-slate-300 mb-1">
                        Report Name *
                      </label>
                      <input
                        id="reportName"
                        type="text"
                        value={reportName}
                        onChange={(e) => setReportName(e.target.value)}
                        placeholder="Enter report name..."
                        className="w-full px-3 py-2 border border-white/15 bg-[#0f1220] text-slate-100 placeholder:text-slate-500 rounded-md focus:ring-2 focus:ring-[#8586ef] focus:border-transparent"
                        required
                      />
                    </div>

                    <div>
                      <label htmlFor="reportDescription" className="block text-sm font-medium text-slate-300 mb-1">
                        Description (Optional)
                      </label>
                      <textarea
                        id="reportDescription"
                        value={reportDescription}
                        onChange={(e) => setReportDescription(e.target.value)}
                        placeholder="Enter report description..."
                        rows={3}
                        className="w-full px-3 py-2 border border-white/15 bg-[#0f1220] text-slate-100 placeholder:text-slate-500 rounded-md focus:ring-2 focus:ring-[#8586ef] focus:border-transparent"
                      />
                    </div>
                  </div>
                </div>

                <div className="flex justify-end space-x-3">
                  <button
                    onClick={handleCancelSaveReport}
                    className="px-4 py-2 text-slate-200 bg-white/10 hover:bg-white/15 rounded-md transition-colors"
                  >
                    Cancel
                  </button>
                  <button
                    onClick={handleConfirmSaveReport}
                    disabled={!reportName.trim()}
                    className="px-4 py-2 bg-[#8586ef] text-white rounded-md hover:bg-[#7779e9] disabled:bg-slate-700 disabled:text-slate-400 disabled:cursor-not-allowed transition-colors"
                  >
                    Create Report
                  </button>
                </div>
              </div>
            </div>
          </div>
        )
      }
    </>
  );
};

export default ChatInterface;
