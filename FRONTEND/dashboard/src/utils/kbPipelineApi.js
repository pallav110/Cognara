/**
 * Governed KB Pipeline API
 *
 *   POST /kb/runs?connection_id=                 — create + queue (Stage 1); returns run_id immediately
 *                                                 body may include priority + force_full_rebuild
 *                                                 (workflow_state=created, dispatch_status=accepted,
 *                                                  queue=kb_build, queued_at/last_progress_at server ts)
 *   GET  /kb/runs/{run_id}/status               — REST status (alias: GET /kb/runs/{run_id})
 *   GET  /kb/runs/{run_id}/events?poll_interval= — SSE (alias: .../status/stream)
 *   PATCH /kb/runs/{run_id}?priority=            — change priority while waiting
 *   GET  /kb/runs/{run_id}/hitl/pending?gate=
 *   POST /kb/runs/{run_id}/hitl/{gate}/answers
 *   GET  /kb/runs/{run_id}/review
 *   POST /kb/runs/{run_id}/review/submit         — decisions[{record_key,action,patch?}]
 *   POST /kb/runs/{run_id}/resume               — queued recovery + resume-after-cancel (empty body)
 *   POST /kb/runs/{run_id}/retry                — retryable failed run from safe checkpoint
 *   POST /kb/runs/{run_id}/vector-index/retry   — reset failed vector outbox + re-dispatch
 *   POST /kb/runs/{run_id}/cancel               — cancel active run (empty body)
 *
 * Tenant/company is derived from JWT — never send company_code or connection_id after create.
 * Do not use legacy: /hitl/answer, /publish, /kb/pipeline-retry, /kb/pipeline-cancel.
 *
 * Terminal lifecycle: relational `workflow_state=completed` is NOT enough.
 * SSE stays open until `is_terminal` (vector indexing terminal or not_required).
 * Cancel: keep SSE/REST until workflow_state=cancelled (or is_terminal).
 */

import { getApiUrl } from '../config/api';
import { authenticatedFetch, authenticatedFetchJson } from './authenticatedFetch';
import { getToken } from './tokenManager';
import { parseMavenRestriction } from './apiErrorUtils';
import { parseBackendTimestamp } from './timeFormatter';
import {
  KB_SETUP_PHASES,
  buildPreflightBlockedError,
  ensureKbPreflightReady,
  isPreflightSupportedKind,
  parsePreflightRequiredConflict,
  resolvePreflightConnectionKind,
} from './kbPreflight';
import {
  asyncSubmitJobKeyForGate,
  getAsyncSubmitJob,
  getDisplayRewriteStatus,
  isAsyncSubmitJobActive,
  shouldPollDisplayRewrite,
  shouldPollFinalReviewDisplayRewrite,
  shouldPollFinalReviewSnapshot,
  stripKbInternalFields,
} from './kbHitlReviewHelpers';

export {
  asyncSubmitJobKeyForGate,
  getAsyncSubmitJob,
  getDisplayRewriteStatus,
  isAsyncSubmitJobActive,
  finalReviewAsyncSubmitInFlight,
  formatFinalReviewSubmitEta,
  resolveFinalReviewSubmitPhaseLabel,
  resolveFinalReviewSubmitProgressPercent,
  reviewGroupsHaveItems,
  shouldPollDisplayRewrite,
  shouldPollFinalReviewDisplayRewrite,
  getFinalReviewDisplayRewriteStatus,
  stripKbInternalFields,
} from './kbHitlReviewHelpers';

export { KB_SETUP_PHASES } from './kbPreflight';

export const WORKFLOW_STATES = {
  CREATED: 'created',
  SEGMENT_A_RUNNING: 'segment_a_running',
  SEGMENT_A_EXECUTING: 'segment_a_executing',
  JOIN_CLARIFICATION: 'join_clarification',
  SEGMENT_B1_QUEUED: 'segment_b1_queued',
  SEGMENT_B1_RUNNING: 'segment_b1_running',
  SEGMENT_B1_EXECUTING: 'segment_b1_executing',
  SEMANTIC_CLARIFICATION: 'semantic_clarification',
  SEGMENT_B2_QUEUED: 'segment_b2_queued',
  SEGMENT_B2_RUNNING: 'segment_b2_running',
  SEGMENT_B2_EXECUTING: 'segment_b2_executing',
  FINAL_REVIEW: 'final_review',
  PUBLISH_QUEUED: 'publish_queued',
  PUBLISHING: 'publishing',
  CANCEL_REQUESTED: 'cancel_requested',
  CANCELLED: 'cancelled',
  COMPLETED: 'completed',
  FAILED: 'failed',
  EXPIRED: 'expired',
};

/** Stage 1 / dispatch_status values from create + status payloads. */
export const DISPATCH_STATUSES = {
  ACCEPTED: 'accepted',
  ENQUEUED: 'enqueued',
  FAILED: 'failed',
  DISPATCH_FAILED: 'dispatch_failed',
  NO_OP: 'no-op',
  VALUE_UPDATE: 'value_update',
  SKIPPED: 'skipped',
};

/** Status.next_action values from the governed API. */
export const NEXT_ACTIONS = {
  ANSWER_QUESTIONS: 'answer_questions',
  WAITING_FOR_QUESTIONS: 'waiting_for_questions',
  WAITING_FOR_WORKER: 'waiting_for_worker',
  PROCESSING: 'processing',
  REVIEW_AND_PUBLISH: 'review_and_publish',
  CANCELLING: 'cancelling',
  RESUME: 'resume',
  RETRY: 'retry',
  RETRY_SEARCH: 'retry_search',
  WAITING_FOR_SEARCH: 'waiting_for_search',
  COMPLETED: 'completed',
  FAILED: 'failed',
  EXPIRED: 'expired',
  NONE: 'none',
};

/** Stage 8 lease_status values from GET /kb/runs/{id}/status. */
export const LEASE_STATUSES = {
  ACTIVE: 'active',
  QUEUED: 'queued',
  REDISPATCH_DUE: 'redispatch_due',
  EXPIRED: 'expired',
  CANCELLING: 'cancelling',
  CANCELLATION_FINALIZE_DUE: 'cancellation_finalize_due',
  NONE: 'none',
};

/** Handbook lease labels — null means hide lease row. */
export const LEASE_STATUS_LABELS = {
  [LEASE_STATUSES.ACTIVE]: 'Worker is processing',
  [LEASE_STATUSES.QUEUED]: 'Waiting for an available worker',
  [LEASE_STATUSES.REDISPATCH_DUE]: 'Recovering interrupted work',
  [LEASE_STATUSES.EXPIRED]: 'Worker interruption detected',
  [LEASE_STATUSES.CANCELLING]: 'Cancellation in progress',
  [LEASE_STATUSES.CANCELLATION_FINALIZE_DUE]: 'Finalizing cancellation',
  [LEASE_STATUSES.NONE]: null,
};

/**
 * Unified UI build phase (Stage 0 setup + Stage 8 run lifecycle).
 * @typedef {'verifying_connection'|'connection_blocked'|'creating_run'|'running'|'action_required'|'recovering'|'published_search_pending'|'completed'|'failed'|'cancelled'} KbBuildPhase
 */
export const KB_BUILD_PHASES = {
  VERIFYING_CONNECTION: 'verifying_connection',
  CONNECTION_BLOCKED: 'connection_blocked',
  CREATING_RUN: 'creating_run',
  RUNNING: 'running',
  ACTION_REQUIRED: 'action_required',
  RECOVERING: 'recovering',
  PUBLISHED_SEARCH_PENDING: 'published_search_pending',
  COMPLETED: 'completed',
  FAILED: 'failed',
  CANCELLED: 'cancelled',
};

export const GATE_JOIN = 'join_clarification';
export const GATE_SEMANTIC = 'semantic_clarification';

/** True terminal outcomes — final_review is NOT terminal (human publish gate). */
export const TERMINAL_STATES = new Set([
  WORKFLOW_STATES.COMPLETED,
  WORKFLOW_STATES.FAILED,
  WORKFLOW_STATES.EXPIRED,
  WORKFLOW_STATES.CANCELLED,
]);

export const CLARIFICATION_STATES = new Set([
  WORKFLOW_STATES.JOIN_CLARIFICATION,
  WORKFLOW_STATES.SEMANTIC_CLARIFICATION,
]);

export const ACTION_REQUIRED_STATES = new Set([
  WORKFLOW_STATES.JOIN_CLARIFICATION,
  WORKFLOW_STATES.SEMANTIC_CLARIFICATION,
  WORKFLOW_STATES.FINAL_REVIEW,
]);

export const QUEUED_STATES = new Set([
  WORKFLOW_STATES.CREATED,
  WORKFLOW_STATES.SEGMENT_B1_QUEUED,
  WORKFLOW_STATES.SEGMENT_B2_QUEUED,
  WORKFLOW_STATES.PUBLISH_QUEUED,
]);

export const RUNNING_STATES = new Set([
  WORKFLOW_STATES.SEGMENT_A_RUNNING,
  WORKFLOW_STATES.SEGMENT_A_EXECUTING,
  WORKFLOW_STATES.SEGMENT_B1_RUNNING,
  WORKFLOW_STATES.SEGMENT_B1_EXECUTING,
  WORKFLOW_STATES.SEGMENT_B2_RUNNING,
  WORKFLOW_STATES.SEGMENT_B2_EXECUTING,
  WORKFLOW_STATES.PUBLISHING,
]);

/** Queue priority: higher number dequeued first. Backend default is 5. */
export const KB_PRIORITY_DEFAULT = 5;
export const KB_PRIORITY_MIN = 0;
export const KB_PRIORITY_MAX = 10;

/** States where PATCH priority is allowed (waiting / human gates). */
export const PRIORITY_MUTABLE_STATES = new Set([
  WORKFLOW_STATES.CREATED,
  WORKFLOW_STATES.JOIN_CLARIFICATION,
  WORKFLOW_STATES.SEMANTIC_CLARIFICATION,
  WORKFLOW_STATES.SEGMENT_B1_QUEUED,
  WORKFLOW_STATES.SEGMENT_B2_QUEUED,
  WORKFLOW_STATES.FINAL_REVIEW,
  WORKFLOW_STATES.PUBLISH_QUEUED,
  WORKFLOW_STATES.FAILED,
  WORKFLOW_STATES.CANCELLED,
]);

/** States where PATCH priority returns 409 (executing / terminal lock). */
export const PRIORITY_LOCKED_STATES = new Set([
  WORKFLOW_STATES.SEGMENT_A_RUNNING,
  WORKFLOW_STATES.SEGMENT_A_EXECUTING,
  WORKFLOW_STATES.SEGMENT_B1_RUNNING,
  WORKFLOW_STATES.SEGMENT_B1_EXECUTING,
  WORKFLOW_STATES.SEGMENT_B2_RUNNING,
  WORKFLOW_STATES.SEGMENT_B2_EXECUTING,
  WORKFLOW_STATES.PUBLISHING,
  WORKFLOW_STATES.CANCEL_REQUESTED,
  WORKFLOW_STATES.COMPLETED,
  WORKFLOW_STATES.EXPIRED,
]);

/** vector_indexing.status values from the governed API. */
export const VECTOR_INDEXING_STATUSES = {
  NOT_STARTED: 'not_started',
  NOT_REQUIRED: 'not_required',
  VECTOR_QUEUED: 'vector_queued',
  EMBEDDING: 'embedding',
  QDRANT_UPSERT: 'qdrant_upsert',
  VECTOR_COMPLETED: 'vector_completed',
  VECTOR_DEGRADED: 'vector_degraded',
  VECTOR_FAILED: 'vector_failed',
  PROVIDER_BLOCKED: 'provider_blocked',
  // Legacy aliases (pre-audit payloads)
  PENDING: 'pending',
  COMPLETED: 'completed',
  DEGRADED: 'degraded',
  FAILED: 'failed',
};

export const VECTOR_TERMINAL_STATUSES = new Set([
  VECTOR_INDEXING_STATUSES.VECTOR_COMPLETED,
  VECTOR_INDEXING_STATUSES.VECTOR_DEGRADED,
  VECTOR_INDEXING_STATUSES.VECTOR_FAILED,
  VECTOR_INDEXING_STATUSES.NOT_REQUIRED,
  // Legacy
  VECTOR_INDEXING_STATUSES.COMPLETED,
  VECTOR_INDEXING_STATUSES.DEGRADED,
  VECTOR_INDEXING_STATUSES.FAILED,
]);

export const VECTOR_IN_PROGRESS_STATUSES = new Set([
  VECTOR_INDEXING_STATUSES.NOT_STARTED,
  VECTOR_INDEXING_STATUSES.VECTOR_QUEUED,
  VECTOR_INDEXING_STATUSES.EMBEDDING,
  VECTOR_INDEXING_STATUSES.QDRANT_UPSERT,
  VECTOR_INDEXING_STATUSES.PENDING,
]);

export const VECTOR_UNHEALTHY_STATUSES = new Set([
  VECTOR_INDEXING_STATUSES.VECTOR_DEGRADED,
  VECTOR_INDEXING_STATUSES.VECTOR_FAILED,
  VECTOR_INDEXING_STATUSES.DEGRADED,
  VECTOR_INDEXING_STATUSES.FAILED,
  VECTOR_INDEXING_STATUSES.PROVIDER_BLOCKED,
]);

/** Vector statuses that may count as search_ready when knowledge is published. */
export const VECTOR_SEARCH_READY_STATUSES = new Set([
  VECTOR_INDEXING_STATUSES.VECTOR_COMPLETED,
  VECTOR_INDEXING_STATUSES.NOT_REQUIRED,
  VECTOR_INDEXING_STATUSES.COMPLETED,
]);

/** Human-readable labels for vector_indexing.status / phase */
export const VECTOR_INDEXING_LABELS = {
  [VECTOR_INDEXING_STATUSES.NOT_STARTED]: 'Search indexing not started',
  [VECTOR_INDEXING_STATUSES.NOT_REQUIRED]: 'Search indexing not required',
  [VECTOR_INDEXING_STATUSES.VECTOR_QUEUED]: 'Search indexing queued…',
  [VECTOR_INDEXING_STATUSES.EMBEDDING]: 'Generating embeddings…',
  [VECTOR_INDEXING_STATUSES.QDRANT_UPSERT]: 'Upserting search vectors…',
  [VECTOR_INDEXING_STATUSES.VECTOR_COMPLETED]: 'Search indexing complete',
  [VECTOR_INDEXING_STATUSES.VECTOR_DEGRADED]: 'Search indexing completed with failures',
  [VECTOR_INDEXING_STATUSES.VECTOR_FAILED]: 'Search indexing failed',
  [VECTOR_INDEXING_STATUSES.PROVIDER_BLOCKED]: 'Search provider blocked',
  [VECTOR_INDEXING_STATUSES.PENDING]: 'Search indexing in progress…',
  [VECTOR_INDEXING_STATUSES.COMPLETED]: 'Search indexing complete',
  [VECTOR_INDEXING_STATUSES.DEGRADED]: 'Search indexing completed with failures',
  [VECTOR_INDEXING_STATUSES.FAILED]: 'Search indexing failed',
};

/**
 * Handbook Stage 7 readiness matrix.
 * @returns {{ key: string, title: string, detail: string, invalid?: boolean }}
 */
export function resolveReadinessMatrix(knowledgePublished, searchReady) {
  const published = Boolean(knowledgePublished);
  const search = Boolean(searchReady);
  if (!published && !search) {
    return {
      key: 'not_published',
      title: 'Knowledge is not published',
      detail: 'Relational knowledge is not available yet.',
    };
  }
  if (published && !search) {
    return {
      key: 'published_search_pending',
      title: 'Knowledge published; search indexing pending',
      detail: 'Governed relational knowledge is available. Semantic search is not ready yet.',
    };
  }
  if (published && search) {
    return {
      key: 'ready',
      title: 'Knowledge and search are ready',
      detail: 'Relational knowledge and semantic search are both available.',
    };
  }
  return {
    key: 'invalid',
    title: 'Invalid readiness state',
    detail: 'search_ready is true while knowledge is not published. Showing fail-safe state.',
    invalid: true,
  };
}

/** Resolve lease_status → user label (or null to hide). */
export function resolveLeaseStatusLabel(leaseStatus) {
  if (leaseStatus == null || leaseStatus === '') return null;
  const key = String(leaseStatus);
  if (Object.prototype.hasOwnProperty.call(LEASE_STATUS_LABELS, key)) {
    return LEASE_STATUS_LABELS[key];
  }
  return null;
}

/**
 * Map setup_phase + Stage 8 status into a single BuildPhase.
 * @param {object|null} status mapped kbStatus (or raw with setup_phase)
 * @returns {string|null}
 */
export function resolveKbBuildPhase(status) {
  if (!status) return null;
  const setup = status.setup_phase;
  if (setup === KB_SETUP_PHASES.PREFLIGHT) return KB_BUILD_PHASES.VERIFYING_CONNECTION;
  if (setup === KB_SETUP_PHASES.BLOCKED) return KB_BUILD_PHASES.CONNECTION_BLOCKED;
  if (setup === KB_SETUP_PHASES.QUEUEING) return KB_BUILD_PHASES.CREATING_RUN;

  const state = String(status.workflow_state || '');
  if (isCancelledState(status) || state === WORKFLOW_STATES.CANCELLED) {
    return KB_BUILD_PHASES.CANCELLED;
  }
  if (state === WORKFLOW_STATES.FAILED || state === WORKFLOW_STATES.EXPIRED
    || status.status === 'failed' || status.status === 'expired') {
    return KB_BUILD_PHASES.FAILED;
  }

  const lease = status.lease_status != null ? String(status.lease_status) : null;
  if (
    lease === LEASE_STATUSES.REDISPATCH_DUE
    || lease === LEASE_STATUSES.EXPIRED
    || isCancellingState(status)
  ) {
    return KB_BUILD_PHASES.RECOVERING;
  }

  if (
    status.action_required
    || isActionRequiredState(state)
    || isClarificationState(state)
    || state === WORKFLOW_STATES.FINAL_REVIEW
  ) {
    return KB_BUILD_PHASES.ACTION_REQUIRED;
  }

  const published = Boolean(status.knowledge_published);
  const searchReady = Boolean(status.search_ready);
  if (state === WORKFLOW_STATES.COMPLETED || status.status === 'complete'
    || status.status === 'complete_with_warnings'
    || status.status === 'published_search_pending') {
    if (published && searchReady) return KB_BUILD_PHASES.COMPLETED;
    if (published && !searchReady) return KB_BUILD_PHASES.PUBLISHED_SEARCH_PENDING;
    return KB_BUILD_PHASES.PUBLISHED_SEARCH_PENDING;
  }

  if (!status.run_id && !state) return null;
  return KB_BUILD_PHASES.RUNNING;
}

/** Safe blocking_reason display — mapped copy only, never raw codes/traces. */
export function formatKbBlockingReason(blockingReason, statusMessage = null) {
  if (blockingReason == null || blockingReason === '') return null;
  const code = String(blockingReason);
  if (KB_BLOCKING_REASON_LABELS[code]) return KB_BLOCKING_REASON_LABELS[code];
  if (typeof statusMessage === 'string' && statusMessage.trim()) return statusMessage.trim();
  return null;
}

/** Sanitize vector/search last_error for UI — strings only, no JSON dumps. */
export function formatKbVectorError(lastError) {
  if (lastError == null) return null;
  if (typeof lastError === 'string') {
    const t = lastError.trim();
    return t || null;
  }
  if (typeof lastError === 'object' && !Array.isArray(lastError)) {
    const msg = lastError.error_message || lastError.message;
    if (typeof msg === 'string' && msg.trim()) return msg.trim();
  }
  return 'Search indexing needs attention. Retry when ready.';
}

/** Format Stage progress_detail for users — never raw JSON / agent node ids. */
export function formatProgressDetail(detail, { statusMessage = null } = {}) {
  if (detail == null) return null;
  if (typeof detail === 'string') {
    const t = detail.trim();
    return t || null;
  }
  if (typeof detail !== 'object' || Array.isArray(detail)) return null;
  if (typeof detail.message === 'string' && detail.message.trim()) {
    return detail.message.trim();
  }
  if (typeof detail.detail === 'string' && detail.detail.trim()) {
    return detail.detail.trim();
  }
  const label = typeof detail.current_label === 'string' && detail.current_label.trim()
    ? detail.current_label.trim()
    : (typeof detail.label === 'string' && detail.label.trim() ? detail.label.trim() : null);
  const completed = detail.completed_nodes ?? detail.completed ?? null;
  const total = detail.total_nodes ?? detail.total ?? null;
  let line = null;
  if (label && completed != null && total != null) {
    line = `${label} (${Number(completed)}/${Number(total)})`;
  } else if (label) {
    line = label;
  } else if (completed != null && total != null) {
    line = `${Number(completed)} of ${Number(total)} steps`;
  }
  if (!line) return null;
  // Avoid duplicating status_message already shown above
  const msg = typeof statusMessage === 'string' ? statusMessage.trim() : '';
  if (msg && (msg === line || msg.includes(label || ''))) return null;
  return line;
}

/**
 * Prefer overall progress_percent; if missing, derive from progress_detail.fraction.
 */
export function resolveKbProgressPercent(status) {
  if (!status || typeof status !== 'object') return null;
  if (status.progress_percent != null && Number.isFinite(Number(status.progress_percent))) {
    return Math.max(0, Math.min(100, Math.round(Number(status.progress_percent))));
  }
  if (status.percent != null && Number.isFinite(Number(status.percent))) {
    return Math.max(0, Math.min(100, Math.round(Number(status.percent))));
  }
  const detail = status.progress_detail;
  if (detail && typeof detail === 'object' && detail.fraction != null) {
    const f = Number(detail.fraction);
    if (Number.isFinite(f)) return Math.max(0, Math.min(100, Math.round(f * 100)));
  }
  return null;
}

/** Format Stage 2 technical_discovery for business-readable UI. Additive fields only. */
export function formatTechnicalDiscovery(td) {
  if (!td || typeof td !== 'object') return null;
  const lines = [];
  const tables = td.tables_discovered;
  const columns = td.columns_discovered;
  if (tables != null || columns != null) {
    const parts = [];
    if (tables != null) parts.push(`${Number(tables).toLocaleString()} tables discovered`);
    if (columns != null) parts.push(`${Number(columns).toLocaleString()} columns reviewed`);
    lines.push(parts.join(' · '));
  }
  const cov = td.profile_coverage;
  if (cov && typeof cov === 'object') {
    const complete = cov.complete != null ? Number(cov.complete) : null;
    const partial = cov.partial != null ? Number(cov.partial) : null;
    const blocked = cov.blocked != null ? Number(cov.blocked) : null;
    if (complete != null || partial != null || blocked != null) {
      lines.push(
        `Profiling: ${complete ?? 0} complete · ${partial ?? 0} partial · ${blocked ?? 0} blocked`,
      );
    }
  }
  const rel = td.relationships_discovered;
  const keyBacked = td.key_backed_relationships;
  const inferred = td.inferred_relationships;
  if (rel != null || keyBacked != null || inferred != null) {
    const parts = [];
    if (rel != null) parts.push(`${Number(rel).toLocaleString()} relationships`);
    if (keyBacked != null) parts.push(`${Number(keyBacked).toLocaleString()} key-backed`);
    if (inferred != null) parts.push(`${Number(inferred).toLocaleString()} inferred`);
    lines.push(parts.join(' · '));
  }
  if (td.unresolved_identities != null && Number(td.unresolved_identities) > 0) {
    lines.push(`${Number(td.unresolved_identities).toLocaleString()} unresolved identities`);
  }
  if (td.sensitive_proposals != null && Number(td.sensitive_proposals) > 0) {
    lines.push('Sensitive fields were identified and excluded from value sampling.');
  }
  if (td.source_comments != null && Number(td.source_comments) > 0) {
    lines.push(`${Number(td.source_comments).toLocaleString()} source comments found`);
  }
  const message = typeof td.message === 'string' && td.message.trim() ? td.message.trim() : null;
  return {
    title: 'Understanding your database',
    lines,
    message,
    raw: td,
  };
}

/**
 * Authority-separated description fields (Stage 4 / final review).
 * Never promote AI text merely because source is missing.
 */
export function extractDescriptionAuthority(item = {}) {
  const av = item.authority_view && typeof item.authority_view === 'object'
    ? item.authority_view
    : {};
  const pf = item.proposed_fields && typeof item.proposed_fields === 'object'
    ? item.proposed_fields
    : {};
  const pick = (...keys) => {
    for (const k of keys) {
      const fromAv = av[k];
      if (typeof fromAv === 'string' && fromAv.trim()) return fromAv.trim();
      const fromPf = pf[k];
      if (typeof fromPf === 'string' && fromPf.trim()) return fromPf.trim();
      const fromItem = item[k];
      if (typeof fromItem === 'string' && fromItem.trim()) return fromItem.trim();
    }
    return null;
  };
  return {
    // Kept for internal/debug consumers — Final Review UI must not render this.
    technical_description: pick('technical_description'),
    source_description: pick(
      'source_fact',
      'source_description',
      'source_comment',
      'documentation',
    ),
    ai_proposed_description: pick(
      'ai_proposal',
      'ai_proposed_description',
      'ai_description',
      'proposed_description',
    ),
    business_description: pick('business_description'),
    approved_description: pick(
      'approved_value',
      'approved_description',
      'approved_definition',
    ),
    approved_glossary: pick('approved_glossary', 'glossary_definition'),
    approved_business_rule: pick('approved_business_rule', 'business_rule'),
    description_source: pick('description_source') || av.description_source || pf.description_source || null,
    description_confidence: av.description_confidence ?? pf.description_confidence ?? item.description_confidence ?? null,
    approval_status: av.approval_status || pf.approval_status || item.approval_status || null,
  };
}

/** Business-facing fields present on final-review metric DTOs (BE sanitizes technical SQL). */
const METRIC_REVIEW_CONTRACT_FIELDS = [
  { key: 'name', aliases: ['name', 'rule_name', 'metric_name', 'business_name'], label: 'name' },
  {
    key: 'base_entity',
    aliases: ['base_entity', 'entity', 'entity_name', 'business_entity'],
    label: 'base entity',
  },
  {
    key: 'entity_grain',
    aliases: ['entity_grain', 'grain', 'business_grain'],
    label: 'entity grain',
  },
  { key: 'time_field', aliases: ['time_field', 'date_field', 'time_basis'], label: 'time field / basis' },
];

/** Technical fields — BE keeps on DB; only required when caller opts in (HITL PROVIDE). */
const METRIC_TECHNICAL_CONTRACT_FIELDS = [
  { key: 'formula', aliases: ['formula', 'formula_sql', 'expression'], label: 'formula' },
  { key: 'aggregation', aliases: ['aggregation', 'agg', 'aggregate'], label: 'aggregation' },
  { key: 'null_handling', aliases: ['null_handling'], label: 'null handling' },
];

function readFieldPresent(obj, aliases) {
  if (!obj || typeof obj !== 'object') return false;
  for (const key of aliases) {
    const v = obj[key];
    if (v == null) continue;
    if (typeof v === 'string' && !v.trim()) continue;
    if (Array.isArray(v) && v.length === 0) continue;
    if (typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0) continue;
    return true;
  }
  return false;
}

function fieldsHaveTechnicalMetricKeys(fields) {
  return METRIC_TECHNICAL_CONTRACT_FIELDS.some((spec) => readFieldPresent(fields, spec.aliases));
}

/**
 * Missing required metric-contract fields. Empty array = approvable.
 * @param {object} fields — proposed_fields / structured_value / authority_view
 * @param {{ requireTechnical?: boolean | 'auto' }} [options]
 *   - requireTechnical true: HITL PROVIDE full contract (formula/agg/null)
 *   - false/omit: review DTO mode — business fields only (BE never ships formula here)
 *   - 'auto': require technical only when any technical key already present on fields
 */
export function getMetricContractGaps(fields = {}, options = {}) {
  const missing = [];
  for (const spec of METRIC_REVIEW_CONTRACT_FIELDS) {
    if (!readFieldPresent(fields, spec.aliases)) missing.push(spec.label);
  }
  const mode = options.requireTechnical;
  const needTechnical = mode === true
    || (mode === 'auto' && fieldsHaveTechnicalMetricKeys(fields));
  if (needTechnical) {
    for (const spec of METRIC_TECHNICAL_CONTRACT_FIELDS) {
      if (!readFieldPresent(fields, spec.aliases)) missing.push(spec.label);
    }
  }
  return missing;
}

/** Resolve metric gaps for a final-review item — prefer server flags over FE guessing. */
export function resolveReviewMetricContractGaps(item = {}) {
  if (Array.isArray(item.metric_contract_gaps)) return item.metric_contract_gaps;
  if (item.approve_blocked === false || item.structurally_unsafe === false) return [];
  if (item.approve_blocked === true) return ['incomplete contract'];
  return getMetricContractGaps({
    ...(item.proposed_fields || {}),
    ...(item.authority_view || {}),
  }, { requireTechnical: false });
}

/** True when review item must not be bulk-approved / default-approved. */
export function isStructurallyUnsafeReviewItem(item) {
  if (!item) return true;
  if (item.approve_blocked === true || item.structurally_unsafe === true) return true;
  if (item.needs_clarification) return true;
  if (String(item.status_label || '') === 'stale') return true;
  if (item.read_only || !(item.allowed_actions || []).length) return true;
  const domain = String(item.domain || item.record_kind || '').toLowerCase();
  const finding = String(item.validation?.finding_code || '').toLowerCase();
  if (
    finding.includes('semantic_key_mismatch')
    || finding.includes('missing_endpoint')
    || finding.includes('incompatible_type')
    || finding.includes('unsafe')
  ) {
    return true;
  }
  if (domain === 'relationship' || domain === 'join' || domain.includes('relation')) {
    const vs = String(item.validation?.status || '').toLowerCase();
    if (vs === 'clarification_required' || vs === 'rejected' || vs === 'blocked') return true;
  }
  if (domain === 'metric' || domain === 'kpi') {
    if (resolveReviewMetricContractGaps(item).length > 0) return true;
  }
  return false;
}

const LEGACY_VECTOR_STATUS_MAP = {
  pending: VECTOR_INDEXING_STATUSES.VECTOR_QUEUED,
  completed: VECTOR_INDEXING_STATUSES.VECTOR_COMPLETED,
  degraded: VECTOR_INDEXING_STATUSES.VECTOR_DEGRADED,
  failed: VECTOR_INDEXING_STATUSES.VECTOR_FAILED,
};

/** Human-readable progress labels per workflow_state */
export const WORKFLOW_STATE_LABELS = {
  [WORKFLOW_STATES.CREATED]: 'Queued — waiting for worker…',
  [WORKFLOW_STATES.SEGMENT_A_RUNNING]: 'Schema discovery starting…',
  [WORKFLOW_STATES.SEGMENT_A_EXECUTING]: 'Schema profiling & join candidates…',
  [WORKFLOW_STATES.JOIN_CLARIFICATION]: 'Join clarification needed',
  [WORKFLOW_STATES.SEGMENT_B1_QUEUED]: 'Semantic construction queued…',
  [WORKFLOW_STATES.SEGMENT_B1_RUNNING]: 'Semantic extraction starting…',
  [WORKFLOW_STATES.SEGMENT_B1_EXECUTING]: 'Semantic proposals generating & validating…',
  [WORKFLOW_STATES.SEMANTIC_CLARIFICATION]: 'Semantic clarification needed',
  [WORKFLOW_STATES.SEGMENT_B2_QUEUED]: 'Post-answer recompute queued…',
  [WORKFLOW_STATES.SEGMENT_B2_RUNNING]: 'Recompute starting…',
  [WORKFLOW_STATES.SEGMENT_B2_EXECUTING]: 'Affected knowledge recomputing…',
  [WORKFLOW_STATES.FINAL_REVIEW]: 'Final review — decisions required',
  [WORKFLOW_STATES.PUBLISH_QUEUED]: 'Publication queued…',
  [WORKFLOW_STATES.PUBLISHING]: 'Publishing relational, graph & search projections…',
  [WORKFLOW_STATES.CANCEL_REQUESTED]: 'Cancelling run…',
  [WORKFLOW_STATES.CANCELLED]: 'Run cancelled',
  [WORKFLOW_STATES.COMPLETED]: 'Relational knowledge published',
  [WORKFLOW_STATES.FAILED]: 'Pipeline failed',
  [WORKFLOW_STATES.EXPIRED]: 'Pipeline expired — start a new run',
};

/** Known blocking_reason codes → safe UI copy (never show raw codes). */
export const KB_BLOCKING_REASON_LABELS = {
  stage2_outputs_incomplete:
    'Technical discovery outputs are incomplete. Gate 1 will not open until discovery finishes safely.',
  preflight_stale: 'Connection verification expired. Verify again before continuing.',
  preflight_required: 'Connection verification is required before continuing.',
};

/**
 * Create-run `mode` values. Status GET does not currently return mode —
 * persist create response in the active-run store for schema-impact UI.
 */
export const KB_RUN_MODES = {
  FRESH: 'fresh',
  DDL_UPDATE: 'ddl_update',
  DOC_UPDATE: 'doc_update',
  VALUE_UPDATE: 'value_update',
  NO_OP: 'no_op',
  NO_OP_HYPHEN: 'no-op',
};

export const SCHEMA_IMPACT_BANNER =
  'Schema changes detected. Affected knowledge is being revalidated; unchanged approvals will be preserved.';

/** Suggested activity copy when create response mode is ddl_update (backend status_message still wins). */
export const DDL_UPDATE_WORKFLOW_STATE_LABELS = {
  [WORKFLOW_STATES.CREATED]: 'Checking schema changes and affected knowledge…',
  [WORKFLOW_STATES.SEGMENT_A_RUNNING]: 'Checking schema changes and affected knowledge…',
  [WORKFLOW_STATES.SEGMENT_A_EXECUTING]: 'Checking schema changes and affected knowledge…',
  [WORKFLOW_STATES.JOIN_CLARIFICATION]: 'Relationship review required',
  [WORKFLOW_STATES.SEGMENT_B1_QUEUED]: 'Rebuilding affected business knowledge…',
  [WORKFLOW_STATES.SEGMENT_B1_RUNNING]: 'Rebuilding affected business knowledge…',
  [WORKFLOW_STATES.SEGMENT_B1_EXECUTING]: 'Rebuilding affected business knowledge…',
  [WORKFLOW_STATES.SEMANTIC_CLARIFICATION]: 'Relationship review required',
  [WORKFLOW_STATES.SEGMENT_B2_QUEUED]: 'Rebuilding affected business knowledge…',
  [WORKFLOW_STATES.SEGMENT_B2_RUNNING]: 'Rebuilding affected business knowledge…',
  [WORKFLOW_STATES.SEGMENT_B2_EXECUTING]: 'Rebuilding affected business knowledge…',
  [WORKFLOW_STATES.FINAL_REVIEW]: 'Review updated or invalidated knowledge',
  [WORKFLOW_STATES.PUBLISH_QUEUED]: 'Publishing approved updates…',
  [WORKFLOW_STATES.PUBLISHING]: 'Publishing approved updates…',
  [WORKFLOW_STATES.COMPLETED]: 'Schema revalidation complete',
};

/** Final-review item status_label → badge copy (backend label remains authoritative key). */
export const REVIEW_STATUS_LABELS = {
  stale: 'Schema changed — review again',
  pending_review: 'Needs review',
  pending_approval: 'Needs review',
  pending_review_manual: 'Needs review',
  approved: 'Approved',
  rejected: 'Rejected',
};

const ACTIONABLE_REVIEW_STATUSES = new Set([
  'stale',
  'pending_review',
  'pending_approval',
  'pending_review_manual',
]);

/** Already decided — never treat as needing a new human decision. */
const RESOLVED_REVIEW_STATUSES = new Set([
  'approved',
  'rejected',
]);

export function isDdlUpdateMode(mode) {
  return String(mode || '') === KB_RUN_MODES.DDL_UPDATE;
}

export function normalizeKbRunMode(mode) {
  if (mode == null || mode === '') return null;
  const m = String(mode);
  if (m === KB_RUN_MODES.NO_OP_HYPHEN) return KB_RUN_MODES.NO_OP;
  return m;
}

/**
 * Prefer backend status_message; else ddl_update suggested labels when mode known.
 * Never infer ddl_update from workflow_state alone.
 */
export function resolveWorkflowActivityLabel(workflow_state, mode, statusMessage = null) {
  if (typeof statusMessage === 'string' && statusMessage.trim()) return statusMessage;
  if (isDdlUpdateMode(mode)) {
    return DDL_UPDATE_WORKFLOW_STATE_LABELS[workflow_state]
      || WORKFLOW_STATE_LABELS[workflow_state]
      || workflow_state
      || null;
  }
  return WORKFLOW_STATE_LABELS[workflow_state] || workflow_state || null;
}

export function formatReviewStatusLabel(statusLabel) {
  if (!statusLabel) return null;
  const key = String(statusLabel);
  return REVIEW_STATUS_LABELS[key] || key;
}

export function isActionableReviewStatus(statusLabel) {
  const key = String(statusLabel || '');
  if (RESOLVED_REVIEW_STATUSES.has(key)) return false;
  if (ACTIONABLE_REVIEW_STATUSES.has(key)) return true;
  if (key.startsWith('pending_')) return true;
  // Unknown/non-terminal labels in the review payload still need a decision.
  return true;
}

export const HITL_ACTIONS = {
  SELECT: 'select',
  ACCEPT_RECOMMENDATION: 'accept_recommendation',
  PROVIDE: 'provide',
  REJECT: 'reject',
  CONFIRM_ALL: 'confirm_all',
  REJECT_ALL: 'reject_all',
  FLAG_WRONG: 'flag_wrong',
  OTHER: 'other',
};

export const GATE1_FINDING_LABELS = {
  multiple_valid_targets: 'Multiple valid join targets',
  type_incompatible: 'Incompatible column types',
  invalid_endpoint: 'Invalid table/column',
  invalid_endpoint_document_claim: 'Endpoint conflicts with document',
  declared_fk_valid: 'Declared FK is valid',
  document_claim_unverified: 'Document claim unverified',
  inferred_unique_pk_match: 'Inferred unique PK match',
  inferred_high_confidence: 'High-confidence inferred relationship',
  generic_key_without_discriminator: 'Generic key without discriminator',
  clarification_required: 'Clarification required',
  JOIN_AMBIGUITY: 'Join ambiguity',
};

export function isClarificationState(state) {
  return CLARIFICATION_STATES.has(String(state || ''));
}

export function isActionRequiredState(state) {
  return ACTION_REQUIRED_STATES.has(String(state || ''));
}

export function isTerminalState(state) {
  return TERMINAL_STATES.has(String(state || ''));
}

export function isQueuedState(state) {
  return QUEUED_STATES.has(String(state || ''));
}

export function isRunningState(state) {
  return RUNNING_STATES.has(String(state || ''));
}

/** Clamp / validate priority integer 0–10; invalid → fallback (default 5). */
export function normalizeKbPriority(value, fallback = KB_PRIORITY_DEFAULT) {
  const n = Number(value);
  if (!Number.isFinite(n) || !Number.isInteger(n)) return fallback;
  if (n < KB_PRIORITY_MIN || n > KB_PRIORITY_MAX) return fallback;
  return n;
}

/** True when value is a valid priority integer 0–10. */
export function isValidKbPriority(value) {
  const n = Number(value);
  return Number.isInteger(n) && n >= KB_PRIORITY_MIN && n <= KB_PRIORITY_MAX;
}

/** UI label for priority bands: Low / Normal / High. */
export function kbPriorityLabel(priority) {
  const n = normalizeKbPriority(priority);
  if (n <= 2) return 'Low';
  if (n <= 6) return 'Normal';
  return 'High';
}

export function isPriorityMutableState(state) {
  return PRIORITY_MUTABLE_STATES.has(String(state || ''));
}

export function isPriorityLockedState(state) {
  return PRIORITY_LOCKED_STATES.has(String(state || ''));
}

/**
 * Creator or company admin may change priority while run is waiting.
 * Same ownership model as cancel.
 */
export function canUpdateKbRunPriority(status, user, { isAdmin = false } = {}) {
  if (!status) return false;
  if (!isPriorityMutableState(status.workflow_state)) return false;
  return isKbRunOwner(status, user) || Boolean(isAdmin);
}

export function isCancellingState(stateOrStatus) {
  if (!stateOrStatus) return false;
  if (typeof stateOrStatus === 'object') {
    // Cancelled wins over stale next_action=cancelling from optimistic cancel
    if (isCancelledState(stateOrStatus)) return false;
    if (stateOrStatus.status === 'cancelling') return true;
    if (stateOrStatus.next_action === NEXT_ACTIONS.CANCELLING) return true;
    return String(stateOrStatus.workflow_state || '') === WORKFLOW_STATES.CANCEL_REQUESTED;
  }
  return String(stateOrStatus || '') === WORKFLOW_STATES.CANCEL_REQUESTED;
}

export function isCancelledState(stateOrStatus) {
  if (!stateOrStatus) return false;
  if (typeof stateOrStatus === 'object') {
    if (stateOrStatus.status === 'cancelled') return true;
    return String(stateOrStatus.workflow_state || '') === WORKFLOW_STATES.CANCELLED;
  }
  return String(stateOrStatus || '') === WORKFLOW_STATES.CANCELLED;
}

/** True when UI should show Gate 1/2 — aligned with workflow_state + next_action (av stale gate modal). */
export function kbStatusRequiresHitlUi(status) {
  if (!status || isCancellingState(status) || isCancelledState(status)) return false;
  if (!isClarificationState(status.workflow_state)) return false;
  const na = status.next_action;
  if (na === NEXT_ACTIONS.ANSWER_QUESTIONS || na === NEXT_ACTIONS.WAITING_FOR_QUESTIONS) {
    return true;
  }
  if (na === NEXT_ACTIONS.WAITING_FOR_WORKER || na === NEXT_ACTIONS.PROCESSING) {
    return false;
  }
  const pending = Boolean(status.has_pending_questions)
    || (Number(status.pending_questions_count) || 0) > 0;
  if (pending) {
    return !na || na === NEXT_ACTIONS.NONE || na === NEXT_ACTIONS.ANSWER_QUESTIONS;
  }
  if (!na || na === NEXT_ACTIONS.NONE) return true;
  return false;
}

export function kbStatusRequiresFinalReviewUi(status) {
  if (!status || isCancellingState(status) || isCancelledState(status)) return false;
  // Gate on workflow_state only — next_action can lag or be stale in cached payloads.
  return status.workflow_state === WORKFLOW_STATES.FINAL_REVIEW;
}

export function kbFinalReviewSnapshotReady(status) {
  if (!status) return false;
  if (status.final_review_ui_ready != null) return Boolean(status.final_review_ui_ready);
  const snap = status.final_review_snapshot;
  if (!snap || typeof snap !== 'object') return false;
  if (snap.ui_ready != null) return Boolean(snap.ui_ready);
  return String(snap.status || '').toLowerCase() === 'ready' && (
    Number(snap.count) > 0 || Number(snap.summary_total) > 0
  );
}

export function kbFinalReviewSnapshotBuilding(status) {
  return kbStatusRequiresFinalReviewUi(status) && !kbFinalReviewSnapshotReady(status);
}

export function kbStatusShowsFinalReviewPendingBanner(status) {
  return kbStatusRequiresFinalReviewUi(status) && kbFinalReviewSnapshotReady(status);
}

export function resolveFinalReviewBuildPercent(status) {
  const bp = status?.final_review_snapshot?.build_progress;
  if (bp?.percent != null && !Number.isNaN(Number(bp.percent))) {
    return Math.max(0, Math.min(100, Number(bp.percent)));
  }
  return null;
}

export function kbStatusRequiresHumanActionUi(status) {
  if (!status) return false;
  if (status.action_required != null) {
    return Boolean(status.action_required);
  }
  return kbStatusRequiresHitlUi(status) || kbStatusShowsFinalReviewPendingBanner(status);
}

export function isActiveRunState(state) {
  const s = String(state || '');
  return Boolean(s) && !isTerminalState(s);
}

/**
 * Show Cancel only when backend allows it (cancel_available !== false),
 * for non-terminal active runs. Creator or company admin may cancel.
 * Hide while already cancelling. Explicit cancel_available=false wins.
 */
export function canCancelKbRun(status, user, { isAdmin = false } = {}) {
  if (!status) return false;
  if (status.cancel_available === false) return false;
  const state = String(status.workflow_state || '');
  if (!state && status.status !== 'running' && status.status !== 'queued'
    && status.status !== 'needs_clarification' && status.status !== 'final_review') {
    return false;
  }
  if (isTerminalState(state) || isCancelledState(status)) return false;
  if (isCancellingState(status)) return false;
  if (status.status === 'idle' || status.status === 'complete'
    || status.status === 'complete_with_warnings'
    || status.status === 'published_search_pending'
    || status.status === 'failed'
    || status.status === 'expired' || status.status === 'metadata_missing') {
    return false;
  }
  const allowed = isKbRunOwner(status, user) || Boolean(isAdmin);
  if (!allowed) return false;
  // Stage 8: prefer explicit true; omit = legacy fallback after other gates
  if (status.cancel_available === true) return true;
  return status.cancel_available == null;
}

/** True when vector_indexing.status is a terminal outcome. */
export function isVectorTerminalStatus(status) {
  return VECTOR_TERMINAL_STATUSES.has(String(status || ''));
}

/** True when vector indexing is still running (post-publish). */
export function isVectorInProgressStatus(status) {
  return VECTOR_IN_PROGRESS_STATUSES.has(String(status || ''));
}

export function isVectorUnhealthyStatus(status) {
  return VECTOR_UNHEALTHY_STATUSES.has(String(status || ''));
}

/**
 * Run still needs SSE/REST watch: relational not done, OR completed but
 * vector indexing not yet terminal.
 */
export function isRunWatchActive(mapped) {
  if (!mapped) return false;
  if (mapped.workflow_state === WORKFLOW_STATES.FINAL_REVIEW) return false;
  if (mapped.is_terminal) return false;
  if (isClarificationState(mapped.workflow_state)) return false;
  return true;
}

export function gateForWorkflowState(state) {
  if (state === WORKFLOW_STATES.JOIN_CLARIFICATION) return GATE_JOIN;
  if (state === WORKFLOW_STATES.SEMANTIC_CLARIFICATION) return GATE_SEMANTIC;
  return null;
}

/** True when logged-in user owns the run (or created_by unknown → allow). */
export function isKbRunOwner(status, user) {
  const createdBy = status?.created_by;
  if (createdBy == null || createdBy === '') return true;
  const uid = user?.id ?? user?.user_id ?? user?.userId;
  if (uid == null || uid === '') return false;
  return Number(createdBy) === Number(uid) || String(createdBy) === String(uid);
}

/**
 * Parse 409 active-run conflict from createKbRun.
 * @returns {{ run_id: string, workflow_state?: string, status_endpoint?: string, events_endpoint?: string, message?: string } | null}
 */
export function parseActiveRunConflict(err) {
  if (!err || err.status !== 409) return null;
  let detail = err.detail;
  if (typeof detail === 'string') {
    try { detail = JSON.parse(detail); } catch { /* keep string */ }
  }
  if (detail && typeof detail === 'object' && detail.run_id) {
    return {
      run_id: String(detail.run_id),
      workflow_state: detail.workflow_state || null,
      status_endpoint: detail.status_endpoint || null,
      events_endpoint: detail.events_endpoint || null,
      message: detail.message || err.message || null,
    };
  }
  return null;
}

/**
 * User-facing copy from GET /kb/runs/{id}/status `failure.error_message`.
 */
export function readKbFailureErrorMessage(failure) {
  if (failure == null || failure === '') return null;
  if (typeof failure === 'string') {
    const t = failure.trim();
    return t || null;
  }
  if (typeof failure !== 'object' || Array.isArray(failure)) return null;
  const raw = failure.error_message;
  if (typeof raw === 'string' && raw.trim()) return raw.trim();
  return null;
}

/**
 * Classify API / pipeline errors into distinct user-facing messages.
 */
export function classifyKbError(err, status = null) {
  const http = typeof err?.status === 'number'
    ? err.status
    : (status?.http_status ?? null);
  const mappedStatus = status
    || (err?.status && typeof err.status === 'object' ? err.status : null)
    || null;
  const detailObj = err?.detail && typeof err.detail === 'object' && !Array.isArray(err.detail)
    ? err.detail
    : (err?.body && typeof err.body === 'object' ? err.body : null);
  const failureObj = mappedStatus?.failure
    || (typeof mappedStatus?.failure_json === 'object' ? mappedStatus.failure_json : null)
    || detailObj?.failure
    || null;
  const englishFailure = readKbFailureErrorMessage(failureObj);
  const maven = parseMavenRestriction(err)
    || parseMavenRestriction(mappedStatus)
    || parseMavenRestriction(failureObj)
    || parseMavenRestriction(detailObj);
  if (maven) {
    return {
      kind: 'maven_off_hours',
      title: maven.title,
      message: englishFailure || maven.message,
      error_code: maven.error_code,
    };
  }
  const raw = String(
    englishFailure
    || (typeof err?.detail === 'string' ? err.detail : null)
    || detailObj?.message
    || err?.message
    || mappedStatus?.failure?.message
    || mappedStatus?.status_message
    || '',
  ).toLowerCase();
  const failureCode = String(
    failureObj?.code
    || failureObj?.error_code
    || failureObj?.error_class
    || detailObj?.code
    || detailObj?.error_code
    || err?.error_code
    || '',
  ).toLowerCase();
  const combined = `${raw} ${failureCode}`;

  if (http === 403 || combined.includes('permission') || combined.includes('forbidden')
    || combined.includes('not allowed') || combined.includes('only the') || combined.includes('run creator')) {
    return {
      kind: 'permission_denied',
      title: 'Only the run creator can continue',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'Only the person who started this run can resume it.',
    };
  }
  if (http === 409 && detailObj?.run_id) {
    return {
      kind: 'active_run_conflict',
      title: 'Pipeline already active',
      message: detailObj.message
        || 'Another KB run is already active for this connection.',
      run_id: detailObj.run_id,
      workflow_state: detailObj.workflow_state,
    };
  }
  if (
    http === 409
    && (
      combined.includes('priority')
      || (
        (combined.includes('executing') || combined.includes('cannot change'))
        && !combined.includes('resume')
      )
    )
  ) {
    return {
      kind: 'priority_locked',
      title: 'Priority locked',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'Cannot change priority while the run is executing.',
    };
  }
  if (
    http === 409
    && (
      combined.includes('cancel_requested')
      || combined.includes('cancelling')
      || combined.includes('cancel in progress')
    )
  ) {
    return {
      kind: 'cancel_in_progress',
      title: 'Still cancelling',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'Cancellation is still in progress. Wait until the run is cancelled, then resume.',
    };
  }
  if (
    http === 409
    && (
      combined.includes('not resumable')
      || combined.includes('cannot be resumed')
      || combined.includes("can't be resumed")
      || combined.includes('missing checkpoint')
      || combined.includes('no checkpoint')
      || failureCode.includes('not_resumable')
    )
  ) {
    return {
      kind: 'not_resumable',
      title: 'Run cannot be resumed',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'This run can’t be resumed. Start a new run.',
    };
  }
  if (
    http === 409
    && (
      combined.includes('not waiting')
      || combined.includes('wrong live state')
      || combined.includes('not waiting for dispatch')
    )
  ) {
    return {
      kind: 'not_waiting_for_dispatch',
      title: 'Resume not needed',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'This run is already progressing. Resume is hidden while it is live.',
    };
  }
  // Table / schema metadata must exist before a governed run can start
  if (
    failureCode.includes('metadata')
    || combined.includes('metadata missing')
    || combined.includes('table metadata')
    || combined.includes('no tables discovered')
    || combined.includes('schema not discovered')
    || combined.includes('run schema discovery')
    || combined.includes('discover tables')
    || combined.includes('no table metadata')
  ) {
    return {
      kind: 'metadata_missing',
      title: 'Table metadata required',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'Connection table metadata is missing. Inspect tables / refresh schema, then retry the KB run.',
    };
  }
  if (http === 401) {
    return {
      kind: 'auth_expired',
      title: 'Authentication expired',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'Your session expired. Sign in again to continue.',
    };
  }
  if (http === 400) {
    return {
      kind: 'bad_request',
      title: 'Invalid request',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || englishFailure
        || 'Missing prerequisite or invalid input for this KB action.',
    };
  }
  if (http === 404) {
    return {
      kind: 'not_found',
      title: 'Not found',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || 'This connection or KB run was not found in your tenant scope.',
    };
  }
  if (http === 422) {
    const validation = Array.isArray(err?.detail)
      ? err.detail.map((d) => d?.msg || d?.message || JSON.stringify(d)).filter(Boolean).join('; ')
      : null;
    return {
      kind: 'validation_error',
      title: 'Invalid payload',
      message: validation
        || detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || englishFailure
        || 'Answer batch, review decisions, or edited contract failed validation.',
    };
  }
  if (http === 423) {
    return {
      kind: 'maven_off_hours',
      title: 'Source access restricted by schedule',
      message: detailObj?.message
        || (typeof err?.detail === 'string' ? err.detail : null)
        || englishFailure
        || 'Source access is restricted by schedule.',
    };
  }
  if (http === 503 || combined.includes('unavailable') || combined.includes('connection refused') || combined.includes('econnrefused')) {
    return {
      kind: 'api_unavailable',
      title: 'API unavailable',
      message: englishFailure
        || 'The knowledge base API is unreachable. Check network connectivity and try again.',
    };
  }
  if (
    combined.includes('worker')
    || combined.includes('queue not consumed')
    || combined.includes('broker')
    || combined.includes('celery')
    || combined.includes('no consumer')
  ) {
    return {
      kind: 'worker_unavailable',
      title: 'Worker unavailable',
      message: englishFailure
        || 'The pipeline queue is not being consumed. Resume after the worker recovers, or contact support.',
    };
  }
  if (
    combined.includes('ai provider')
    || combined.includes('openai')
    || combined.includes('llm')
    || combined.includes('model not configured')
    || failureCode.includes('ai_')
  ) {
    return {
      kind: 'ai_not_configured',
      title: 'AI provider not configured',
      message: englishFailure
        || 'Semantic enrichment requires an AI provider. Configure credentials before retrying.',
    };
  }
  if (
    combined.includes('vector')
    || combined.includes('embedding')
    || combined.includes('indexing incomplete')
  ) {
    return {
      kind: 'vector_incomplete',
      title: 'Vector indexing incomplete',
      message: englishFailure
        || 'Search projections did not finish indexing. The run may be usable with degraded search.',
    };
  }
  if (mappedStatus?.workflow_state === WORKFLOW_STATES.EXPIRED || combined.includes('expired')) {
    return {
      kind: 'expired',
      title: 'Pipeline expired',
      message: englishFailure
        || 'This run expired. Start a new run — do not resume the expired one.',
    };
  }
  // Failed runs can still send action_required=true (retry). Show failure.error_message,
  // not the generic status_message / HITL copy.
  const isFailedRun = mappedStatus?.workflow_state === WORKFLOW_STATES.FAILED
    || mappedStatus?.status === 'failed'
    || mappedStatus?.next_action === NEXT_ACTIONS.FAILED
    || Boolean(englishFailure);
  if (isFailedRun) {
    return {
      kind: 'pipeline_failed',
      title: 'Pipeline failed',
      message: englishFailure
        || failureObj?.message
        || failureObj?.detail
        || mappedStatus?.status_message
        || err?.message
        || 'The knowledge base pipeline failed.',
      failure: failureObj || mappedStatus?.failure || null,
      retryable: failureObj?.retryable === true
        || mappedStatus?.retryable === true,
    };
  }
  // Status-only (SSE/REST). When `err` is present, prefer the request error — stale
  // kbStatus can still have action_required=final_review during async submit.
  const errMessage = typeof err?.message === 'string' ? err.message.trim() : '';
  if (
    !errMessage
    && (mappedStatus?.action_required || isActionRequiredState(mappedStatus?.workflow_state))
  ) {
    return {
      kind: 'action_required',
      title: 'Human action required',
      message: englishFailure
        || mappedStatus?.status_message
        || 'Answer pending questions or complete final review to continue.',
    };
  }
  if (failureCode || combined.includes('pipeline failed')) {
    return {
      kind: 'pipeline_failed',
      title: 'Pipeline failed',
      message: englishFailure
        || failureObj?.message
        || failureObj?.detail
        || mappedStatus?.status_message
        || err?.message
        || 'The knowledge base pipeline failed.',
      failure: failureObj || mappedStatus?.failure || null,
      retryable: failureObj?.retryable === true
        || mappedStatus?.retryable === true,
    };
  }
  if (err) {
    return {
      kind: 'api_unavailable',
      title: 'API unavailable',
      message: englishFailure || err.message || 'Request failed.',
    };
  }
  return null;
}

function normalizeVectorIndexing(raw) {
  if (!raw || typeof raw !== 'object') {
    return {
      status: VECTOR_INDEXING_STATUSES.NOT_STARTED,
      phase: VECTOR_INDEXING_STATUSES.NOT_STARTED,
      total: 0,
      queued: 0,
      pending: 0,
      in_progress: 0,
      completed: 0,
      failed: 0,
      percent: 0,
      batches_completed: 0,
      batches_total: 0,
      last_progress_at: null,
      oldest_pending_age_seconds: null,
      retrying_count: 0,
      next_retry_at: null,
      last_error: null,
    };
  }

  const rawStatus = String(raw.status || VECTOR_INDEXING_STATUSES.NOT_STARTED);
  const status = LEGACY_VECTOR_STATUS_MAP[rawStatus] || rawStatus;
  const rawPhase = raw.phase != null ? String(raw.phase) : status;
  const phase = LEGACY_VECTOR_STATUS_MAP[rawPhase] || rawPhase;

  return {
    status,
    phase,
    total: Number(raw.total) || 0,
    queued: Number(raw.queued ?? raw.pending) || 0,
    pending: Number(raw.pending ?? raw.queued) || 0,
    in_progress: Number(raw.in_progress) || 0,
    completed: Number(raw.completed) || 0,
    failed: Number(raw.failed) || 0,
    percent: raw.percent != null ? Number(raw.percent) : null,
    batches_completed: Number(raw.batches_completed) || 0,
    batches_total: Number(raw.batches_total) || 0,
    last_progress_at: raw.last_progress_at ?? null,
    oldest_pending_age_seconds: raw.oldest_pending_age_seconds != null
      ? Number(raw.oldest_pending_age_seconds)
      : null,
    retrying_count: Number(raw.retrying_count) || 0,
    next_retry_at: raw.next_retry_at ?? null,
    last_error: formatVectorLastError(raw.last_error),
  };
}

/** Coerce last_error (string | {error_class,error_message,timestamp}) to display string. */
function formatVectorLastError(err) {
  if (err == null || err === '') return null;
  if (typeof err === 'string') return err;
  if (typeof err === 'object') {
    const msg = err.error_message || err.message || err.detail || null;
    const cls = err.error_class || err.code || null;
    if (msg && cls) return `${cls}: ${msg}`;
    if (msg) return String(msg);
    if (cls) return String(cls);
    try {
      return JSON.stringify(err);
    } catch {
      return 'Vector indexing error';
    }
  }
  return String(err);
}

function resolveIsTerminal(data, workflow_state, vector_indexing) {
  if (workflow_state === WORKFLOW_STATES.FINAL_REVIEW) return false;

  if (typeof data.is_terminal === 'boolean') {
    return data.is_terminal;
  }

  if (
    workflow_state === WORKFLOW_STATES.FAILED
    || workflow_state === WORKFLOW_STATES.EXPIRED
    || workflow_state === WORKFLOW_STATES.CANCELLED
  ) {
    return true;
  }

  if (workflow_state === WORKFLOW_STATES.COMPLETED) {
    const vs = vector_indexing.status;
    if (isVectorTerminalStatus(vs)) return true;
    // Empty / not started with no work → treat as done when server omitted is_terminal
    if (
      vs === VECTOR_INDEXING_STATUSES.NOT_STARTED
      && (vector_indexing.total || 0) === 0
      && (vector_indexing.pending || 0) === 0
    ) {
      return true;
    }
    return false;
  }

  return false;
}

/** Map a run-status payload into UI-friendly kbStatus fields. */
export function mapRunStatusToUi(data = {}) {
  const workflow_state = data.workflow_state || WORKFLOW_STATES.CREATED;
  const vector_indexing = normalizeVectorIndexing(data.vector_indexing);
  const vectorUnhealthy = isVectorUnhealthyStatus(vector_indexing.status)
    || (vector_indexing.total > 0 && vector_indexing.failed > 0);
  const vectorStillPending = workflow_state === WORKFLOW_STATES.COMPLETED
    && !vectorUnhealthy
    && (
      isVectorInProgressStatus(vector_indexing.status)
      || (
        !isVectorTerminalStatus(vector_indexing.status)
        && vector_indexing.pending > 0
      )
    );
  const has_warnings = Boolean(data.has_warnings) || vectorUnhealthy;

  const failureObj = data.failure
    ?? (data.failure_json && typeof data.failure_json === 'object' ? data.failure_json : null)
    ?? null;
  const failureMessage = (() => {
    const english = readKbFailureErrorMessage(failureObj);
    if (english) return english;
    if (failureObj && typeof failureObj === 'object') {
      return failureObj.message
        || failureObj.detail
        || failureObj.reason
        || (typeof data.failure_json === 'string' ? data.failure_json : null)
        || (typeof data.status_message === 'string' ? data.status_message : null)
        || null;
    }
    if (typeof data.failure_json === 'string') return data.failure_json;
    if (typeof data.status_message === 'string') return data.status_message;
    return null;
  })();

  const mode = normalizeKbRunMode(data.mode);
  const label = resolveWorkflowActivityLabel(
    workflow_state,
    mode,
    typeof data.status_message === 'string' ? data.status_message : null,
  ) || workflow_state;

  let status = 'running';
  if (workflow_state === WORKFLOW_STATES.COMPLETED) {
    if (vectorStillPending) {
      // Relational done; search still pending — not fully complete
      status = 'published_search_pending';
    } else {
      status = has_warnings ? 'complete_with_warnings' : 'complete';
    }
  } else if (workflow_state === WORKFLOW_STATES.FAILED) {
    status = 'failed';
  } else if (workflow_state === WORKFLOW_STATES.EXPIRED) {
    status = 'expired';
  } else if (workflow_state === WORKFLOW_STATES.CANCELLED) {
    status = 'cancelled';
  } else if (
    workflow_state === WORKFLOW_STATES.CANCEL_REQUESTED
    || data.next_action === NEXT_ACTIONS.CANCELLING
  ) {
    status = 'cancelling';
  } else if (workflow_state === WORKFLOW_STATES.FINAL_REVIEW) {
    status = 'final_review';
  } else if (isClarificationState(workflow_state)) {
    status = 'needs_clarification';
  } else if (isQueuedState(workflow_state)) {
    status = 'queued';
  }

  const progress_percent = data.progress_percent != null
    ? Number(data.progress_percent)
    : (data.percent != null ? Number(data.percent) : null);
  const progress_step = data.progress_step != null ? Number(data.progress_step)
    : (data.step != null ? Number(data.step) : null);
  const progress_total_steps = data.progress_total_steps != null ? Number(data.progress_total_steps)
    : (data.total_steps != null ? Number(data.total_steps) : null);

  const is_terminal = resolveIsTerminal(data, workflow_state, vector_indexing);

  // Handbook: never invent publish/search flags from workflow alone.
  // Prefer server booleans; only derive search_ready from vector status when
  // knowledge is published and server omitted search_ready.
  const knowledge_published = data.knowledge_published != null
    ? Boolean(data.knowledge_published)
    : Boolean(data.publication_complete);
  let search_ready = data.search_ready != null
    ? Boolean(data.search_ready)
    : false;
  if (data.search_ready == null && knowledge_published) {
    search_ready = VECTOR_SEARCH_READY_STATUSES.has(String(vector_indexing.status || ''));
  }
  // Invalid combination — fail closed (search cannot be ready without publish)
  if (!knowledge_published && search_ready) {
    search_ready = false;
  }

  // When relational completed but search not ready, keep UI out of "fully complete"
  if (
    workflow_state === WORKFLOW_STATES.COMPLETED
    && knowledge_published
    && !search_ready
    && status === 'complete'
  ) {
    status = 'published_search_pending';
  }

  const publication_complete = data.publication_complete != null
    ? Boolean(data.publication_complete)
    : knowledge_published;
  const post_publish_complete = data.post_publish_complete != null
    ? Boolean(data.post_publish_complete)
    : (knowledge_published && search_ready);

  const readiness = resolveReadinessMatrix(knowledge_published, search_ready);

  // Trust backend next_action. Do not invent resume on cancelled —
  // resume_available=false during dispatch grace must be respected.
  const next_action = data.next_action ?? null;

  const dispatch_status = data.dispatch_status != null
    ? String(data.dispatch_status)
    : null;

  const lease_status = data.lease_status != null && data.lease_status !== ''
    ? String(data.lease_status)
    : null;
  const lease_label = resolveLeaseStatusLabel(lease_status);

  const resume_available = data.resume_available == null
    ? null
    : Boolean(data.resume_available);
  const cancel_available = data.cancel_available == null
    ? null
    : Boolean(data.cancel_available);
  const retryable = data.retryable == null
    ? (failureObj?.retryable == null ? null : Boolean(failureObj.retryable))
    : Boolean(data.retryable);
  const last_safe_checkpoint = data.last_safe_checkpoint != null
    ? String(data.last_safe_checkpoint)
    : null;
  const recovery_attempt = data.recovery_attempt != null
    ? Number(data.recovery_attempt)
    : null;

  const mapped = {
    ...data,
    status,
    workflow_state,
    mode,
    label,
    message: failureMessage,
    failure: failureObj
      ?? (typeof data.failure_json === 'string' ? { message: data.failure_json } : null),
    is_ready: knowledge_published,
    knowledge_published,
    search_ready,
    readiness,
    technical_discovery: data.technical_discovery && typeof data.technical_discovery === 'object'
      ? data.technical_discovery
      : null,
    technical_discovery_ready: Boolean(data.technical_discovery_ready),
    blocking_reason: data.blocking_reason ?? null,
    queue: data.queue ?? null,
    queued_at: data.queued_at ?? null,
    last_progress_at: data.last_progress_at ?? null,
    is_terminal,
    publication_complete,
    post_publish_complete,
    action_required: data.action_required != null
      ? Boolean(data.action_required)
      : isActionRequiredState(workflow_state),
    final_review_ui_ready: data.final_review_ui_ready != null
      ? Boolean(data.final_review_ui_ready)
      : undefined,
    has_warnings,
    vector_indexing,
    vector_still_pending: vectorStillPending,
    run_id: data.run_id,
    created_by: data.created_by ?? null,
    has_pending_questions: Boolean(data.has_pending_questions)
      || (Number(data.pending_questions_count) || 0) > 0,
    pending_questions_count: Number(data.pending_questions_count) || 0,
    next_action,
    next_endpoint: data.next_endpoint
      ?? (next_action === NEXT_ACTIONS.RESUME && data.run_id
        ? `/kb/runs/${data.run_id}/resume`
        : null),
    current_gate: data.current_gate || gateForWorkflowState(workflow_state),
    current_round: data.current_round ?? null,
    progress_percent,
    progress_step,
    progress_total_steps,
    progress_detail: data.progress_detail ?? null,
    server_time: data.server_time ?? null,
    elapsed_seconds: data.elapsed_seconds != null ? Number(data.elapsed_seconds) : null,
    step: progress_step,
    total_steps: progress_total_steps,
    percent: progress_percent ?? data.percent ?? 0,
    dispatched: data.dispatched,
    dispatch_status,
    priority: data.priority != null && data.priority !== ''
      ? normalizeKbPriority(data.priority, KB_PRIORITY_DEFAULT)
      : KB_PRIORITY_DEFAULT,
    retry_attempt: data.retry_attempt != null ? Number(data.retry_attempt) : null,
    max_retry_attempts: data.max_retry_attempts != null ? Number(data.max_retry_attempts) : null,
    failed_state: data.failed_state ?? failureObj?.failed_state ?? null,
    lease_status,
    lease_label,
    resume_available,
    cancel_available,
    retryable,
    last_safe_checkpoint,
    recovery_attempt,
  };
  mapped.build_phase = resolveKbBuildPhase(mapped);
  return mapped;
}

/**
 * POST /kb/runs?connection_id= — only place that needs connection_id.
 * Optional body.priority (0–10); backend defaults to 5 when omitted.
 * Optional body.force_full_rebuild — full KB rebuild instead of incremental refresh.
 * @param {number|string} connectionId
 * @param {{ priority?: number, force_full_rebuild?: boolean }} [options]
 */
export async function createKbRun(connectionId, options = {}) {
  const id = Number(connectionId);
  if (!Number.isFinite(id)) throw new Error('connection_id is required');

  const body = { connection_id: id };
  if (options.priority != null && options.priority !== '') {
    if (!isValidKbPriority(options.priority)) {
      throw new Error('priority must be an integer from 0 to 10');
    }
    body.priority = Number(options.priority);
  }
  if (options.force_full_rebuild === true) {
    body.force_full_rebuild = true;
  }

  const qs = new URLSearchParams({ connection_id: String(id) });
  return authenticatedFetchJson(getApiUrl(`kb/runs?${qs}`), {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

/**
 * Stage 0 then Stage 1: live preflight → POST /kb/runs.
 * On 409 preflight_required (stale/expired between calls): re-verify once, create once.
 *
 * @param {number|string} connectionId
 * @param {{
 *   priority?: number,
 *   force_full_rebuild?: boolean,
 *   connectionType?: string | null,
 *   skipPreflight?: boolean,
 *   onSetupStatus?: (status: {
 *     phase: string,
 *     message: string,
 *     profile?: object | null,
 *   }) => void,
 * }} [options]
 * @returns {Promise<{ run: object, profile: object | null, preflightRetried: boolean }>}
 */
export async function createKbRunAfterPreflight(connectionId, options = {}) {
  const {
    priority,
    force_full_rebuild = false,
    connectionType = null,
    skipPreflight = false,
    onSetupStatus = null,
  } = options;

  const kind = resolvePreflightConnectionKind(connectionType);
  const needsPreflight = !skipPreflight
    && (connectionType == null || isPreflightSupportedKind(kind));

  let profile = null;

  if (needsPreflight) {
    onSetupStatus?.({
      phase: KB_SETUP_PHASES.PREFLIGHT,
      message: 'Verifying connection…',
    });
    const gate = await ensureKbPreflightReady(connectionId, { connectionType });
    profile = gate.profile;
    if (!gate.ready) {
      onSetupStatus?.({
        phase: KB_SETUP_PHASES.BLOCKED,
        message: gate.message || 'Connection verification failed.',
        profile,
      });
      throw buildPreflightBlockedError(gate);
    }
    onSetupStatus?.({
      phase: KB_SETUP_PHASES.QUEUEING,
      message: 'Connection verified. Creating knowledge run…',
      profile,
    });
  } else {
    onSetupStatus?.({
      phase: KB_SETUP_PHASES.QUEUEING,
      message: 'Creating knowledge run…',
    });
  }

  const tryCreate = () => createKbRun(connectionId, {
    priority,
    ...(force_full_rebuild ? { force_full_rebuild: true } : {}),
  });

  try {
    const run = await tryCreate();
    return { run, profile, preflightRetried: false };
  } catch (e) {
    const conflict = parsePreflightRequiredConflict(e);
    // Defensive one-shot: profile expired / connection changed between verify and create
    if (!conflict || !needsPreflight) throw e;

    onSetupStatus?.({
      phase: KB_SETUP_PHASES.PREFLIGHT,
      message: 'Verification expired. Re-verifying connection…',
    });
    const gate = await ensureKbPreflightReady(connectionId, { connectionType });
    profile = gate.profile;
    if (!gate.ready) {
      onSetupStatus?.({
        phase: KB_SETUP_PHASES.BLOCKED,
        message: gate.message || 'Connection verification failed.',
        profile,
      });
      throw buildPreflightBlockedError(gate, { preflightConflict: conflict });
    }
    onSetupStatus?.({
      phase: KB_SETUP_PHASES.QUEUEING,
      message: 'Connection verified. Creating knowledge run…',
      profile,
    });
    const run = await tryCreate();
    return { run, profile, preflightRetried: true };
  }
}

/**
 * PATCH /kb/runs/{run_id}?priority=N — change queue priority while waiting.
 * Creator or company admin only. 409 when run is executing.
 */
export async function updateKbRunPriority(runId, priority) {
  if (!isValidKbPriority(priority)) {
    throw new Error('priority must be an integer from 0 to 10');
  }
  const qs = new URLSearchParams({ priority: String(Number(priority)) });
  return authenticatedFetchJson(
    getApiUrl(`kb/runs/${encodeURIComponent(runId)}?${qs}`),
    { method: 'PATCH' },
  );
}

/** GET /kb/runs/{run_id}/status — REST poll fallback (run_id only). */
export async function getKbRunStatus(runId) {
  return authenticatedFetchJson(
    getApiUrl(`kb/runs/${encodeURIComponent(runId)}/status`),
  );
}

const KB_HITL_POLL_INTERVAL_MS = 4000;
const KB_FINAL_REVIEW_POLL_INTERVAL_MS = 4000;
/** Default page size for GET /review (matches backend KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE). */
export const KB_DEFAULT_REVIEW_BATCH_SIZE = 150;
/** Final review snapshot + display rewrite poll cap (matches async submit max). */
const KB_PIPELINE_POLL_MAX_MS = 30 * 60 * 1000;

function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Poll GET /status until async_submit_jobs.<gate> is ready or failed (Issue 2).
 * @param {string} runId
 * @param {string} gate
 * @param {{ intervalMs?: number, maxMs?: number, onPoll?: Function }} [options]
 */
export async function pollAsyncSubmitJob(runId, gate, options = {}) {
  const key = asyncSubmitJobKeyForGate(gate);
  const intervalMs = options.intervalMs ?? KB_HITL_POLL_INTERVAL_MS;
  const maxMs = options.maxMs ?? 30 * 60 * 1000;
  const started = Date.now();
  while (Date.now() - started <= maxMs) {
    const raw = await getKbRunStatus(runId);
    const job = raw?.async_submit_jobs?.[key];
    const st = String(job?.status || '').toLowerCase();
    options.onPoll?.({ job, status: st, raw });
    if (st === 'ready') {
      return { ok: true, job, status: raw };
    }
    if (st === 'failed') {
      const err = new Error(job?.error || 'Submission processing failed');
      err.asyncSubmitFailed = true;
      err.job = job;
      throw err;
    }
    await sleepMs(intervalMs);
  }
  const err = new Error(
    'Timed out waiting for submission to finish. Your decisions may still be processing in the background — '
    + 'check the pipeline status before submitting again.',
  );
  err.code = 'async_submit_timeout';
  throw err;
}

export async function fetchFinalReviewOnce(runId, options = {}) {
  const fallback = `kb/runs/${encodeURIComponent(runId)}/review`;
  const query = {};
  if (options.refresh) query.refresh = 1;
  if (options.batch_index != null && options.batch_index !== '') {
    query.batch_index = options.batch_index;
  }
  if (options.batch_size != null && options.batch_size !== '') {
    query.batch_size = options.batch_size;
  }
  const url = withKbQueryParams(
    resolveKbNextEndpointUrl(options.next_endpoint, fallback),
    Object.keys(query).length ? query : null,
  );
  const raw = await authenticatedFetchJson(url, { acceptHttpStatuses: [202] });
  const httpStatus = raw._httpStatus ?? 200;
  return { body: stripKbInternalFields(raw), httpStatus };
}

/** GET /kb/runs/{run_id}/hitl/pending?gate= — optional display_rewrite poll (Issue 1). */
export async function getPendingHitl(runId, gate = GATE_JOIN, options = {}) {
  const qs = new URLSearchParams();
  if (gate) qs.set('gate', gate);
  if (options.refresh_display) qs.set('refresh_display', 'true');
  const suffix = qs.toString() ? `?${qs}` : '';
  const fallback = `kb/runs/${encodeURIComponent(runId)}/hitl/pending${suffix}`;
  const url = resolveKbNextEndpointUrl(options.next_endpoint, fallback);

  const pollDisplay = options.pollDisplayRewrite !== false;
  const started = Date.now();

  while (true) {
    const data = await authenticatedFetchJson(url);
    const rwStatus = getDisplayRewriteStatus(data, gate);
    const hasRewriteBlock = data?.display_rewrite
      && Object.keys(data.display_rewrite).length > 0
      && rwStatus;

    if (!pollDisplay || !hasRewriteBlock || !shouldPollDisplayRewrite(rwStatus)) {
      return data;
    }

    options.onDisplayRewritePoll?.({ status: rwStatus, data });

    if (Date.now() - started > KB_PIPELINE_POLL_MAX_MS) {
      return data;
    }
    await sleepMs(KB_HITL_POLL_INTERVAL_MS);
  }
}

/**
 * POST /kb/runs/{run_id}/hitl/{gate}/answers
 * @param {string} runId
 * @param {string} gate — join_clarification | semantic_clarification
 * @param {object[]} answers
 * @param {{ next_endpoint?: string }} [options]
 */
export async function submitHitlAnswers(runId, gate, answers, options = {}) {
  const resolvedGate = gate || GATE_JOIN;
  // Back-compat: older callers passed (runId, answers)
  if (Array.isArray(gate) && answers == null) {
    return submitHitlAnswers(runId, GATE_JOIN, gate);
  }
  const fallback = `kb/runs/${encodeURIComponent(runId)}/hitl/${encodeURIComponent(resolvedGate)}/answers`;
  const result = await authenticatedFetchJson(
    resolveKbNextEndpointUrl(options.next_endpoint, fallback),
    {
      method: 'POST',
      body: JSON.stringify({ answers }),
      acceptHttpStatuses: [202],
    },
  );
  const httpStatus = result._httpStatus ?? 200;
  const body = stripKbInternalFields(result);
  if (httpStatus === 202) {
    const polled = await pollAsyncSubmitJob(runId, resolvedGate, options);
    return { ...body, ...polled.status, asyncAccepted: true };
  }
  return body;
}

/** Append query params to a resolved KB API URL. */
function withKbQueryParams(url, params = {}) {
  if (!url || !params || typeof params !== 'object') return url;
  const entries = Object.entries(params).filter(([, v]) => v != null && v !== false);
  if (!entries.length) return url;
  const qs = entries.map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`).join('&');
  return `${url}${url.includes('?') ? '&' : '?'}${qs}`;
}

async function fetchFinalReviewMetaOnce(runId, options = {}) {
  const query = {};
  if (options.batch_size != null && options.batch_size !== '') {
    query.batch_size = options.batch_size;
  }
  const url = withKbQueryParams(
    getApiUrl(`kb/runs/${encodeURIComponent(runId)}/review/meta`),
    Object.keys(query).length ? query : null,
  );
  const raw = await authenticatedFetchJson(url, { acceptHttpStatuses: [202] });
  const httpStatus = raw._httpStatus ?? 200;
  return { body: stripKbInternalFields(raw), httpStatus };
}

/** GET /kb/runs/{run_id}/review/meta — snapshot status without items. */
export async function getFinalReviewMeta(runId, options = {}) {
  const { body, httpStatus } = await fetchFinalReviewMetaOnce(runId, options);
  return { ...body, _httpStatus: httpStatus };
}

/** Poll lightweight meta until snapshot.status is ready (or failed). */
export async function waitForFinalReviewSnapshotReady(runId, options = {}) {
  const started = Date.now();
  while (true) {
    const { body, httpStatus } = await fetchFinalReviewMetaOnce(runId, options);
    const snapStatus = String(body?.snapshot?.status || '').toLowerCase();
    if (snapStatus === 'failed') {
      const err = new Error(
        body?.snapshot?.error || 'Final review snapshot failed. Try syncing structure or refresh the review list.',
      );
      err.snapshotFailed = true;
      err.detail = body?.snapshot;
      throw err;
    }
    if (snapStatus === 'ready' || (httpStatus !== 202 && snapStatus !== 'pending' && snapStatus !== 'building')) {
      return body;
    }
    options.onPoll?.({ httpStatus, snapshot: body?.snapshot, summary: body?.summary });
    if (Date.now() - started > KB_PIPELINE_POLL_MAX_MS) {
      const err = new Error(
        'Timed out preparing business review. Ensure the KB worker (kb_build queue) is running, then use Refresh review list.',
      );
      err.code = 'review_meta_poll_timeout';
      throw err;
    }
    await sleepMs(KB_FINAL_REVIEW_POLL_INTERVAL_MS);
  }
}

/** Fetch one review batch page (snapshot must already be ready). */
export async function getFinalReviewBatchPage(runId, batchIndex, options = {}) {
  const batchSize = options.batch_size ?? options.batchSize ?? KB_DEFAULT_REVIEW_BATCH_SIZE;
  const { body } = await fetchFinalReviewOnce(runId, {
    next_endpoint: options.next_endpoint,
    batch_index: batchIndex,
    batch_size: options.fullList === true ? 0 : batchSize,
  });
  return body;
}

/**
 * GET /kb/runs/{run_id}/review — polls while snapshot is building (Issue 3).
 * Pass refresh: true only for explicit user/admin refresh (not automatic load).
 */
export async function getFinalReview(runId, options = {}) {
  const useRefresh = options.refresh === true;
  const started = Date.now();
  let passRefresh = useRefresh;
  const batchIndex = options.batch_index ?? options.batchIndex ?? 0;
  const explicitBatchSize = options.batch_size ?? options.batchSize;
  const resolvedBatchSize = explicitBatchSize != null && explicitBatchSize !== ''
    ? explicitBatchSize
    : (options.fullList === true ? 0 : KB_DEFAULT_REVIEW_BATCH_SIZE);

  while (true) {
    const { body: metaBody, httpStatus: metaHttp } = await fetchFinalReviewMetaOnce(runId, {
      batch_size: resolvedBatchSize,
    });
    const snapStatus = String(metaBody?.snapshot?.status || '').toLowerCase();
    if (snapStatus === 'failed') {
      const err = new Error(
        metaBody?.snapshot?.error || 'Final review snapshot failed. Try syncing structure or refresh the review list.',
      );
      err.snapshotFailed = true;
      err.detail = metaBody?.snapshot;
      throw err;
    }

    const snapshotBuilding = shouldPollFinalReviewSnapshot(metaBody, metaHttp);
    if (snapshotBuilding) {
      options.onPoll?.({ httpStatus: metaHttp, snapshot: metaBody?.snapshot, phase: 'snapshot' });
      if (Date.now() - started > KB_PIPELINE_POLL_MAX_MS) {
        const err = new Error(
          'Timed out preparing business review. Ensure the KB worker (kb_build queue) is running, then use Refresh review list.',
        );
        err.code = 'review_meta_poll_timeout';
        throw err;
      }
      await sleepMs(KB_FINAL_REVIEW_POLL_INTERVAL_MS);
      continue;
    }

    const { body, httpStatus } = await fetchFinalReviewOnce(runId, {
      next_endpoint: options.next_endpoint,
      refresh: passRefresh,
      batch_index: batchIndex,
      batch_size: options.fullList === true ? 0 : resolvedBatchSize,
    });
    passRefresh = false;

    const reviewSnapStatus = String(body?.snapshot?.status || '').toLowerCase();
    if (reviewSnapStatus === 'failed') {
      const err = new Error(
        body?.snapshot?.error || 'Final review snapshot failed. Try syncing structure or refresh the review list.',
      );
      err.snapshotFailed = true;
      err.detail = body?.snapshot;
      throw err;
    }

    const displayRewriting = options.pollDisplayRewrite !== false
      && shouldPollFinalReviewDisplayRewrite(body);

    if (!shouldPollFinalReviewSnapshot(body, httpStatus) && !displayRewriting) {
      return body;
    }

    if (displayRewriting) {
      options.onPoll?.({
        httpStatus,
        snapshot: body?.snapshot,
        phase: 'rewriting',
        display_rewrite: body?.snapshot?.display_rewrite,
      });
    } else {
      options.onPoll?.({ httpStatus, snapshot: body?.snapshot, items: body?.items, phase: 'snapshot' });
    }

    if (Date.now() - started > KB_PIPELINE_POLL_MAX_MS) {
      const err = new Error(
        'Timed out preparing business review. The snapshot may still be building — ensure the KB worker (kb_build queue) is running, then use Refresh review list.',
      );
      err.code = 'review_poll_timeout';
      throw err;
    }
    await sleepMs(KB_FINAL_REVIEW_POLL_INTERVAL_MS);
  }
}

/** Parse missing record_keys from incomplete final-review submit errors. */
export function parseMissingReviewDecisionKeys(messageOrErr) {
  const text = typeof messageOrErr === 'string'
    ? messageOrErr
    : [
      messageOrErr?.message,
      typeof messageOrErr?.detail === 'string' ? messageOrErr.detail : null,
      messageOrErr?.detail?.message,
      messageOrErr?.detail?.detail,
    ].filter(Boolean).join(' ');
  const match = String(text || '').match(/missing explicit decisions[^[]*\[([^\]]*)\]/i);
  if (!match) return [];
  return match[1]
    .split(',')
    .map((part) => part.trim().replace(/^['"]|['"]$/g, ''))
    .filter(Boolean);
}

const DEFAULT_REVIEW_ACTIONS = ['approve', 'edit', 'reject'];

function reviewGroupKeyForDomain(domain) {
  switch (String(domain || '')) {
    case 'entity': return 'tables';
    case 'relationship': return 'relationships';
    case 'metric': return 'metrics';
    case 'kpi': return 'kpi';
    case 'kpi_target': return 'kpi';
    case 'flow_state': return 'flow_states';
    case 'glossary': return 'glossary';
    case 'role_semantics': return 'role_semantics';
    case 'derived_logic': return 'derived_logic';
    case 'mandatory_filter': return 'mandatory_filter';
    case 'constraint': return 'constraint';
    case 'business_rule': return 'business_rules';
    default: return 'business_rules';
  }
}

/** Human-readable title from rule:{type}:{name}:table:column keys. */
function titleFromReviewRecordKey(recordKey) {
  const key = String(recordKey || '');
  const m = key.match(/^rule:[^:]+:([^:]+)/);
  if (m?.[1] && m[1] !== '-') {
    return m[1].replace(/\b\w/g, (c) => c.toUpperCase());
  }
  return 'Business definition';
}

/**
 * Build a pending review row when backend requires a decision but GET /review
 * omitted the item or marked it read-only.
 */
export function buildSyntheticReviewItem(recordKey, overrides = {}) {
  const key = String(recordKey || '');
  const domain = inferReviewDomain(key, overrides.domain || null);
  const title = overrides.title
    || overrides.display?.title
    || titleFromReviewRecordKey(key);
  const kindLabel = ({
    role_semantics: 'Role meaning',
    flow_state: 'Status lifecycle',
    constraint: 'Constraint',
    kpi_target: 'KPI target',
    kpi: 'KPI',
    metric: 'Metric',
    glossary: 'Business concept',
    business_rule: 'Business rule',
    derived_logic: 'Derived logic',
    mandatory_filter: 'Mandatory filter',
  }[domain] || 'Business definition');
  return {
    record_key: key,
    item_id: overrides.item_id || null,
    domain,
    record_kind: overrides.record_kind || domain,
    display: {
      title,
      summary: overrides.summary
        || overrides.display?.summary
        || 'Confirm this business definition.',
      kind: kindLabel,
      ...(overrides.display || {}),
    },
    display_kind: kindLabel,
    proposed_fields: overrides.proposed_fields || { name: title },
    authority_view: overrides.authority_view || {},
    authority: overrides.authority || {},
    evidence_claims: [],
    validation: {},
    resolution_history: {},
    allowed_actions: DEFAULT_REVIEW_ACTIONS,
    status_label: 'pending_approval',
    status_label_display: formatReviewStatusLabel('pending_approval'),
    read_only: false,
    pending: true,
    needs_clarification: false,
    structurally_unsafe: false,
    metric_contract_gaps: Array.isArray(overrides.metric_contract_gaps)
      ? overrides.metric_contract_gaps
      : [],
    review_reasons: overrides.review_reasons || ['new_record'],
    changed_fields: [],
    label: title,
    description: overrides.description || null,
    recommended: true,
    evidence: null,
    type: domain,
    raw: overrides,
    _synthetic: true,
  };
}

/**
 * Ensure backend-required record_keys appear as actionable pending rows.
 * Forces pending on existing matches; injects synthetic rows when absent.
 */
export function mergeMissingReviewItems(groups = {}, missingKeys = []) {
  const next = { ...(groups || {}) };
  const ensureBucket = (bucket) => {
    if (!Array.isArray(next[bucket])) next[bucket] = [];
  };

  for (const rawKey of missingKeys || []) {
    const recordKey = String(rawKey || '').trim();
    if (!recordKey) continue;

    let found = false;
    for (const bucket of Object.keys(next)) {
      const arr = next[bucket];
      if (!Array.isArray(arr)) continue;
      next[bucket] = arr.map((item) => {
        if (String(item?.record_key) !== recordKey) return item;
        found = true;
        const allowed = Array.isArray(item.allowed_actions) && item.allowed_actions.length
          ? item.allowed_actions
          : DEFAULT_REVIEW_ACTIONS;
        return {
          ...item,
          allowed_actions: allowed,
          read_only: false,
          pending: true,
          status_label: isActionableReviewStatus(item.status_label)
            ? (item.status_label || 'pending_approval')
            : 'pending_approval',
          status_label_display: formatReviewStatusLabel(
            isActionableReviewStatus(item.status_label)
              ? (item.status_label || 'pending_approval')
              : 'pending_approval',
          ),
        };
      });
    }

    if (!found) {
      const synthetic = buildSyntheticReviewItem(recordKey);
      const bucket = reviewGroupKeyForDomain(synthetic.domain);
      ensureBucket(bucket);
      next[bucket] = [...next[bucket], synthetic];
    }
  }
  return next;
}

/**
 * POST /kb/runs/{run_id}/review/submit
 * Body: { snapshot_built_at?, decisions: [{ item_id, record_key?, action, patch? }] }
 * record_key is copied verbatim from GET when present — never derive in the browser.
 */
export async function submitFinalReview(runId, payload, options = {}) {
  const body = Array.isArray(payload)
    ? { decisions: payload }
    : (payload && typeof payload === 'object' ? { ...payload } : { decisions: [] });
  if (options.snapshot_built_at && body.snapshot_built_at == null) {
    body.snapshot_built_at = options.snapshot_built_at;
  }
  const result = await authenticatedFetchJson(
    getApiUrl(`kb/runs/${encodeURIComponent(runId)}/review/submit`),
    {
      method: 'POST',
      body: JSON.stringify(body),
      acceptHttpStatuses: [202],
    },
  );
  const httpStatus = result._httpStatus ?? 200;
  const parsed = stripKbInternalFields(result);
  if (httpStatus === 202) {
    const polled = await pollAsyncSubmitJob(runId, WORKFLOW_STATES.FINAL_REVIEW, options);
    return { ...parsed, ...polled.status, asyncAccepted: true };
  }
  return parsed;
}

/** Extract structured review submit error code from a failed POST. */
export function getFinalReviewSubmitErrorCode(err) {
  const detail = err?.detail;
  if (detail && typeof detail === 'object' && detail.code) {
    return String(detail.code);
  }
  if (typeof detail === 'string') return null;
  return null;
}

/** @deprecated Bulk-approve is unsafe — prefer explicit per-item decisions. */
export function buildApproveAllDecisions(items = []) {
  return (items || [])
    .filter((item) => item?.pending
      && Array.isArray(item.allowed_actions)
      && item.allowed_actions.includes('approve')
      && !isStructurallyUnsafeReviewItem(item))
    .map((item) => ({
      item_id: item.item_id || null,
      record_key: item.record_key,
      action: 'approve',
    }));
}

/**
 * @deprecated Legacy /publish removed. Always use submitFinalReview.
 */
export async function publishKbRun() {
  throw new Error(
    'Legacy /publish is no longer used. Call submitFinalReview(runId, decisions) instead.',
  );
}

/**
 * POST /kb/runs/{run_id}/resume — empty body; do not send connection_id.
 * Covers: queued waiting_for_worker recovery + resume-after-cancel
 * (workflow_state=cancelled, next_action=resume). Creator-only.
 * Do not call during cancel_requested or live executing states.
 */
export async function resumeKbRun(runId, options = {}) {
  const fallback = `kb/runs/${encodeURIComponent(runId)}/resume`;
  return authenticatedFetchJson(
    resolveKbNextEndpointUrl(options.next_endpoint, fallback),
    { method: 'POST' },
  );
}

/**
 * POST /kb/runs/{run_id}/cancel — empty body; do not send connection_id.
 * Response may be cancel_requested (in progress) or cancelled (already done).
 * Keep SSE/REST until workflow_state === cancelled / is_terminal.
 * Do NOT use legacy POST /kb/pipeline-cancel.
 */
export async function cancelKbRun(runId) {
  return authenticatedFetchJson(
    getApiUrl(`kb/runs/${encodeURIComponent(runId)}/cancel`),
    { method: 'POST' },
  );
}

/**
 * POST /kb/runs/{run_id}/retry — checkpoint retry for retryable failures.
 * Only when next_action === "retry" and failure.retryable.
 */
export async function retryKbRun(runId, options = {}) {
  const fallback = `kb/runs/${encodeURIComponent(runId)}/retry`;
  return authenticatedFetchJson(
    resolveKbNextEndpointUrl(options.next_endpoint, fallback),
    { method: 'POST' },
  );
}

/**
 * POST /kb/runs/{run_id}/vector-index/retry
 * Reset failed vector outbox rows and re-dispatch indexing without re-running Segment C.
 */
export async function retryKbVectorIndex(runId, options = {}) {
  const fallback = `kb/runs/${encodeURIComponent(runId)}/vector-index/retry`;
  const result = await authenticatedFetchJson(
    resolveKbNextEndpointUrl(options.next_endpoint, fallback),
    { method: 'POST', body: JSON.stringify({}) },
  );
  const vector_indexing = normalizeVectorIndexing(result?.vector_indexing);
  return {
    ...result,
    vector_indexing,
    // Surface a status-shaped object for mapRunStatusToUi callers
    mapped: mapRunStatusToUi({
      run_id: result?.run_id || runId,
      workflow_state: WORKFLOW_STATES.COMPLETED,
      is_terminal: false,
      publication_complete: true,
      post_publish_complete: false,
      has_warnings: false,
      status_message: result?.message || null,
      vector_indexing: result?.vector_indexing,
    }),
  };
}

export const RESUMABLE_STATES = new Set([
  WORKFLOW_STATES.CREATED,
  WORKFLOW_STATES.SEGMENT_B1_QUEUED,
  WORKFLOW_STATES.SEGMENT_B1_RUNNING, // redispatch when next_action=waiting_for_worker
  WORKFLOW_STATES.SEGMENT_B2_QUEUED,
  WORKFLOW_STATES.SEGMENT_B2_RUNNING, // redispatch when next_action=waiting_for_worker
  WORKFLOW_STATES.PUBLISH_QUEUED,
  WORKFLOW_STATES.CANCELLED,
]);

export function isResumableState(state) {
  return RESUMABLE_STATES.has(String(state || ''));
}

/**
 * Server timestamp for live elapsed UI.
 * Prefer Stage 1 queued_at / last_progress_at; never invent a client start time.
 */
export function resolveKbRunElapsedStart(status) {
  if (!status || typeof status !== 'object') return null;
  return status.queued_at
    || status.last_progress_at
    || status.started_at
    || status.created_at
    || null;
}

/**
 * Elapsed label from server `elapsed_seconds` or start stamp vs `server_time`.
 * Never uses a bare client clock as the start anchor.
 */
export function resolveKbElapsedLabel(status) {
  if (!status || typeof status !== 'object') return null;
  if (status.elapsed_seconds != null && Number.isFinite(Number(status.elapsed_seconds))) {
    const secs = Math.max(0, Math.floor(Number(status.elapsed_seconds)));
    if (secs < 60) return `${secs}s`;
    const mins = Math.floor(secs / 60);
    const rem = secs % 60;
    return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
  }
  const start = resolveKbRunElapsedStart(status);
  if (!start) return null;
  return formatElapsedDuration(start, status.server_time || null);
}

/**
 * Resolve a backend `next_endpoint` to a full API URL when it is a /kb path.
 * Falls back to the canonical path builder.
 */
export function resolveKbNextEndpointUrl(nextEndpoint, fallbackPath) {
  if (typeof nextEndpoint === 'string' && nextEndpoint.trim()) {
    let path = nextEndpoint.trim();
    if (path.startsWith('/')) path = path.slice(1);
    if (path.startsWith('kb/')) return getApiUrl(path);
  }
  return getApiUrl(fallbackPath);
}

/**
 * Epoch ms from server queue/progress stamps only.
 * Returns null when absent or unparseable — callers must not substitute Date.now().
 */
export function resolveKbQueuedAnchorMs(status) {
  const iso = resolveKbRunElapsedStart(status);
  if (!iso) return null;
  const parsed = parseBackendTimestamp(iso);
  return parsed ? parsed.getTime() : null;
}

/**
 * Offer Resume when:
 * - resume_available !== false (Stage 8; false during dispatch grace)
 * - cancelled + next_action=resume (resume-after-cancel)
 * - queued / stalled worker + next_action=waiting_for_worker
 * Optional stuck-queue fallback when next_action absent from older payloads.
 * Never during cancel_requested. Creator gate is UI/API (not admin-by-default).
 */
export function shouldOfferKbResume(status, options = {}) {
  if (!status) return false;
  if (status.resume_available === false) return false;

  const {
    allowStuckQueuedFallback = false,
    queuedSince = null,
    stuckMs = 90_000,
  } = options;

  if (isCancellingState(status)) return false;

  // Explicit Stage 8 flag wins when true (still require sensible state)
  if (status.resume_available === true) {
    if (isClarificationState(status.workflow_state)) return false;
    if (status.workflow_state === WORKFLOW_STATES.FINAL_REVIEW) return false;
    if (status.workflow_state === WORKFLOW_STATES.FAILED) return false;
    if (status.workflow_state === WORKFLOW_STATES.EXPIRED) return false;
    return true;
  }

  // Legacy / omitted resume_available — trust next_action
  if (status.next_action === NEXT_ACTIONS.RESUME) {
    return true;
  }

  const state = String(status.workflow_state || '');

  // Resume-after-cancel: only when next_action=resume (handled above)
  if (isCancelledState(status) || state === WORKFLOW_STATES.CANCELLED) {
    return false;
  }

  if (isClarificationState(state) || state === WORKFLOW_STATES.FINAL_REVIEW) return false;
  if (state === WORKFLOW_STATES.FAILED || state === WORKFLOW_STATES.EXPIRED) return false;

  if (status.next_action === NEXT_ACTIONS.WAITING_FOR_WORKER) {
    return isResumableState(state);
  }

  if (
    allowStuckQueuedFallback
    && isResumableState(state)
    && state !== WORKFLOW_STATES.CANCELLED
    && (status.next_action == null || status.next_action === '' || status.next_action === NEXT_ACTIONS.NONE)
  ) {
    const anchorMs = resolveKbQueuedAnchorMs(status)
      ?? (queuedSince != null && Number.isFinite(Number(queuedSince)) ? Number(queuedSince) : null);
    if (anchorMs == null) return false;
    const elapsed = Date.now() - anchorMs;
    // Clock skew: server ahead of client → do not treat as stuck / never negative timer
    if (elapsed < 0) return false;
    return elapsed > stuckMs;
  }

  return false;
}

/**
 * Show Retry only when backend says next_action=retry and retryable is not false.
 * Prefer explicit retryable=true (top-level or failure); legacy omit + next_action=retry OK.
 */
export function shouldOfferKbRetry(status) {
  if (!status) return false;
  if (String(status.workflow_state || '') !== WORKFLOW_STATES.FAILED) return false;
  if (status.next_action === NEXT_ACTIONS.FAILED) return false;
  if (status.next_action !== NEXT_ACTIONS.RETRY) return false;
  if (status.retryable === false || status.failure?.retryable === false) return false;
  if (status.retryable === true || status.failure?.retryable === true) return true;
  return status.retryable == null && status.failure?.retryable == null;
}

/**
 * Vector index retry only when knowledge published, search not ready,
 * and next_action === retry_search.
 */
export function shouldOfferKbVectorRetry(status) {
  if (!status) return false;
  if (!status.knowledge_published) return false;
  if (status.search_ready) return false;
  return status.next_action === NEXT_ACTIONS.RETRY_SEARCH;
}

/** Render failure.error_message (preferred) or detail/message safely — never raw JSON. */
export function formatKbFailureDetail(failure) {
  if (!failure) return null;
  const english = readKbFailureErrorMessage(failure);
  if (english) return english;
  const detail = failure.detail ?? failure.message ?? null;
  if (detail == null) return null;
  if (typeof detail === 'string') {
    const t = detail.trim();
    return t || null;
  }
  return 'The knowledge base pipeline failed. Retry from checkpoint if available, or start a new run.';
}

/** True when classifyKbError (or pre-classified object) is metadata_missing. */
export function isMetadataMissingError(errOrClassified) {
  if (!errOrClassified) return false;
  if (errOrClassified.kind === 'metadata_missing') return true;
  return classifyKbError(errOrClassified)?.kind === 'metadata_missing';
}

/**
 * Fields to persist from POST /kb/runs (and status) for the full journey.
 * Mode comes from create-run only today — omit when unknown so status polls
 * do not wipe a previously stored ddl_update flag.
 */
export function buildActiveRunPatch(runOrStatus, extras = {}) {
  if (!runOrStatus || typeof runOrStatus !== 'object') return { ...extras };
  const patch = {
    run_id: runOrStatus.run_id ?? extras.run_id ?? null,
    connection_id: runOrStatus.connection_id ?? extras.connection_id ?? null,
    workflow_state: runOrStatus.workflow_state ?? extras.workflow_state ?? null,
    dispatch_status: runOrStatus.dispatch_status ?? extras.dispatch_status ?? null,
    queue: runOrStatus.queue ?? extras.queue ?? null,
    queued_at: runOrStatus.queued_at ?? extras.queued_at ?? null,
    last_progress_at: runOrStatus.last_progress_at ?? extras.last_progress_at ?? null,
    knowledge_published: runOrStatus.knowledge_published ?? extras.knowledge_published ?? null,
    search_ready: runOrStatus.search_ready ?? extras.search_ready ?? null,
    blocking_reason: runOrStatus.blocking_reason ?? extras.blocking_reason ?? null,
    ...extras,
  };
  if (runOrStatus.priority != null || extras.priority != null) {
    patch.priority = normalizeKbPriority(
      runOrStatus.priority ?? extras.priority,
      KB_PRIORITY_DEFAULT,
    );
  }
  const mode = normalizeKbRunMode(runOrStatus.mode ?? extras.mode);
  if (mode != null) patch.mode = mode;
  return patch;
}

/**
 * Merge a mapped status update onto prior UI state, preserving create-run mode
 * when GET /status omits it (current API contract).
 */
export function mergeKbStatusPreserveMode(prev, next, connectionId = null) {
  const mapped = next && typeof next === 'object' ? next : {};
  const storedMode = connectionId != null
    ? normalizeKbRunMode(getActiveKbRun(connectionId)?.mode)
    : null;
  const mode = normalizeKbRunMode(mapped.mode)
    ?? normalizeKbRunMode(prev?.mode)
    ?? storedMode
    ?? null;
  const withMode = mode != null ? { ...mapped, mode } : { ...mapped, mode: null };
  // Re-resolve label when status_message absent so ddl_update copy applies
  if (!withMode.status_message || !String(withMode.status_message).trim()) {
    withMode.label = resolveWorkflowActivityLabel(
      withMode.workflow_state,
      mode,
      withMode.status_message,
    ) || withMode.label;
  }
  return withMode;
}

/**
 * Legacy inline-complete detection — Stage 1 is queue-only.
 * Always false; kept so older call sites compile until removed.
 */
export function isInlineCompleteDispatch(_run) {
  return false;
}

/** Priority control available for all durable queued runs. */
export function shouldShowKbPriority(runOrStatus) {
  return Boolean(runOrStatus);
}

/** Stage 1 create accepted onto kb_build (or legacy enqueued). */
export function isDispatchAccepted(runOrStatus) {
  if (!runOrStatus) return false;
  const ds = String(runOrStatus.dispatch_status || '').toLowerCase();
  return ds === DISPATCH_STATUSES.ACCEPTED || ds === DISPATCH_STATUSES.ENQUEUED;
}

/** Durable run persisted but broker dispatch failed — keep run_id, offer recovery. */
export function isDispatchFailed(runOrStatus) {
  if (!runOrStatus) return false;
  const ds = String(runOrStatus.dispatch_status || '').toLowerCase();
  return ds === DISPATCH_STATUSES.DISPATCH_FAILED || ds === DISPATCH_STATUSES.FAILED;
}

/**
 * Subscribe to GET /kb/runs/{run_id}/events (SSE with JWT).
 * Falls back to REST status polling with increasing intervals.
 *
 * Events: status | action_required | complete | error
 * Keep-alive comments (": …") are ignored.
 */
export function subscribeToKbRunEvents(runId, callbacks = {}, options = {}) {
  const {
    onStatus,
    onActionRequired,
    onPendingQuestions,
    onComplete,
    onError,
  } = callbacks;
  const {
    pollInterval = 2.0,
    restPollMs = 2000,
    restPollMaxMs = 15000,
    preferRest = false,
  } = options;

  let stopped = false;
  let abortController = null;
  let restTimer = null;
  let restDelay = restPollMs;
  let lastFingerprint = '';
  let usingRest = false;

  const stop = () => {
    stopped = true;
    abortController?.abort();
    abortController = null;
    if (restTimer) clearTimeout(restTimer);
    restTimer = null;
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibility);
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener('online', onVisibility);
    }
  };

  const onVisibility = () => {
    if (stopped) return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    // Tab wake / network change — pull fresh status via REST
    getKbRunStatus(runId)
      .then((data) => {
        if (stopped) return;
        const mapped = mapRunStatusToUi(data);
        if (mapped.is_terminal) {
          handlePayload(mapped, 'complete');
        } else if (mapped.action_required && isActionRequiredState(mapped.workflow_state)) {
          handlePayload(mapped, 'action_required');
        } else {
          handlePayload(mapped, 'status');
          if (!usingRest && !stopped) {
            // keep SSE; status already applied
          }
        }
      })
      .catch(() => { /* ignore; SSE/REST loop continues */ });
  };

  const emitStatus = (data) => {
    const v = data.vector_indexing || {};
    const frSnap = data.final_review_snapshot;
    const frBuild = frSnap?.build_progress;
    const fp = [
      data.workflow_state,
      data.next_action,
      data.action_required,
      data.pending_questions_count,
      data.progress_percent,
      data.updated_at,
      data.status_message,
      data.has_warnings,
      data.post_publish_complete,
      data.is_terminal,
      data.final_review_ui_ready,
      frSnap?.status,
      frSnap?.ui_ready,
      frSnap?.fingerprint,
      frBuild?.percent,
      frBuild?.phase,
      data.failure?.error_message,
      data.failure?.retryable,
      data.retry_attempt,
      v.status,
      v.percent,
      v.completed,
      v.failed,
      v.pending,
      v.in_progress,
    ].join('|');
    if (fp !== lastFingerprint) {
      lastFingerprint = fp;
      onStatus?.(data);
    }
  };

  const maybeOpenGate = (data) => {
    if (isCancellingState(data) || isCancelledState(data)) return;
    // Stage 2 incomplete — never open Gate 1 from a local guess
    if (String(data.blocking_reason || '') === 'stage2_outputs_incomplete') return;
    if (
      data.next_action === NEXT_ACTIONS.REVIEW_AND_PUBLISH
      || data.workflow_state === WORKFLOW_STATES.FINAL_REVIEW
    ) {
      if (data.workflow_state === WORKFLOW_STATES.FINAL_REVIEW && !data.final_review_ui_ready) {
        return;
      }
      onPendingQuestions?.({
        gate: null,
        endpoint: data.next_endpoint,
        payload: data,
      });
      return;
    }
    // Handbook: open Gate 1/2 when clarification state + answer_questions (or pending count)
    if (
      isClarificationState(data.workflow_state)
      && (
        data.next_action === NEXT_ACTIONS.ANSWER_QUESTIONS
        || data.has_pending_questions
        || (Number(data.pending_questions_count) || 0) > 0
      )
    ) {
      onPendingQuestions?.({
        gate: data.current_gate || gateForWorkflowState(data.workflow_state) || GATE_JOIN,
        endpoint: data.next_endpoint,
        payload: data,
      });
    }
  };

  const handlePayload = (raw, eventName = 'status') => {
    if (stopped || !raw) return;
    const data = mapRunStatusToUi(raw);

    // Cancel in progress / done — never open HITL/review from these events
    if (isCancellingState(data) || isCancelledState(data)) {
      emitStatus(data);
      if (isCancelledState(data) || data.is_terminal || eventName === 'complete') {
        onComplete?.(data);
        stop();
      }
      return;
    }

    if (eventName === 'action_required') {
      emitStatus(data);
      maybeOpenGate(data);
      onActionRequired?.(data);
      stop();
      return;
    }

    if (eventName === 'complete') {
      emitStatus(data);
      onComplete?.(data);
      // Relational completed is not enough — keep watching until is_terminal
      if (data.is_terminal) stop();
      return;
    }

    if (eventName === 'error') {
      emitStatus(data);
      if (data.is_terminal
        || data.workflow_state === WORKFLOW_STATES.FAILED
        || data.workflow_state === WORKFLOW_STATES.EXPIRED) {
        onComplete?.(data);
        stop();
        return;
      }
      const msg = readKbFailureErrorMessage(data.failure)
        || data.message
        || data.status_message
        || 'SSE error event';
      onError?.(Object.assign(new Error(msg), {
        status: data,
        classified: classifyKbError(null, data),
      }));
      return;
    }

    // status (default)
    emitStatus(data);
    maybeOpenGate(data);

    // Relational completed is not enough — wait for vector terminal (is_terminal)
    if (data.is_terminal) {
      onComplete?.(data);
      stop();
      return;
    }

    // action_required may arrive as a status field without the event name
    if (data.action_required && isActionRequiredState(data.workflow_state)) {
      onActionRequired?.(data);
      stop();
    }
  };

  const startRestPolling = () => {
    if (stopped || restTimer) return;
    usingRest = true;

    const tick = async () => {
      if (stopped) return;
      try {
        const data = await getKbRunStatus(runId);
        const mapped = mapRunStatusToUi(data);
        handlePayload(mapped, mapped.action_required && isActionRequiredState(mapped.workflow_state)
          ? 'action_required'
          : (mapped.is_terminal ? 'complete' : 'status'));
        if (!stopped) {
          restDelay = Math.min(restDelay * 1.5, restPollMaxMs);
          restTimer = setTimeout(tick, restDelay);
        }
      } catch (err) {
        if (!stopped) {
          onError?.(err);
          restDelay = Math.min(restDelay * 1.5, restPollMaxMs);
          restTimer = setTimeout(tick, restDelay);
        }
      }
    };

    restDelay = restPollMs;
    tick();
  };

  const startSse = async () => {
    const token = getToken();
    const qs = new URLSearchParams({
      poll_interval: String(pollInterval),
    });
    const url = getApiUrl(`kb/runs/${encodeURIComponent(runId)}/events?${qs}`);

    abortController = new AbortController();
    try {
      const response = await authenticatedFetch(url, {
        method: 'GET',
        headers: {
          Accept: 'text/event-stream',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        signal: abortController.signal,
      });

      if (!response.ok) {
        throw Object.assign(new Error(`SSE failed (${response.status})`), { status: response.status });
      }
      if (!response.body) {
        throw new Error('SSE response has no body');
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let eventName = 'message';

      while (!stopped) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() ?? '';

        for (const line of lines) {
          const trimmed = line.replace(/\r$/, '');
          if (!trimmed) {
            eventName = 'message';
            continue;
          }
          // Keep-alive comments — not progress
          if (trimmed.startsWith(':')) continue;
          if (trimmed.startsWith('event:')) {
            eventName = trimmed.slice(6).trim();
            continue;
          }
          if (!trimmed.startsWith('data:')) continue;

          const rawData = trimmed.slice(5).trim();
          if (!rawData) continue;

          let packet;
          try {
            packet = JSON.parse(rawData);
          } catch {
            continue;
          }

          // Maven off-hours can arrive as a data payload (not only HTTP 423)
          const maven = parseMavenRestriction(packet);
          if (maven) {
            const err = Object.assign(new Error(maven.message), {
              status: 423,
              error_code: maven.error_code,
              body: packet,
              classified: {
                kind: 'maven_off_hours',
                title: maven.title,
                message: maven.message,
                error_code: maven.error_code,
              },
            });
            onError?.(err);
            if (!stopped) startRestPolling();
            return;
          }

          if (eventName === 'error') {
            if (packet?.error === 'status_stream_failed') {
              getKbRunStatus(runId)
                .then((raw) => {
                  if (stopped) return;
                  handlePayload(mapRunStatusToUi(raw), 'status');
                })
                .catch(() => { /* REST loop below */ });
              if (!stopped) startRestPolling();
              return;
            }
            handlePayload(packet, 'error');
            if (!stopped) startRestPolling();
            return;
          }
          if (eventName === 'action_required') {
            handlePayload(packet, 'action_required');
            return;
          }
          if (eventName === 'complete') {
            // Do not read data.final_state — field does not exist
            handlePayload(packet, 'complete');
            return;
          }
          // status or unnamed data
          handlePayload(packet, eventName === 'status' ? 'status' : 'status');
        }
      }

      // Stream ended without terminal — fall back to REST if still open
      if (!stopped) startRestPolling();
    } catch (err) {
      if (stopped || err?.name === 'AbortError') return;
      startRestPolling();
      onError?.(err);
    }
  };

  if (preferRest) {
    startRestPolling();
  } else {
    startSse();
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibility);
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('online', onVisibility);
  }

  return { stop };
}

/**
 * Create run + watch via SSE (REST status fallback).
 * Stage 0 preflight runs before POST /kb/runs; SSE starts only after run_id.
 * Does not treat final_review as completed.
 * @param {number|string} connectionId
 * @param {object} [callbacks] — includes optional onSetupStatus({ phase, message, profile? })
 * @param {{
 *   priority?: number,
 *   force_full_rebuild?: boolean,
 *   connectionType?: string | null,
 *   skipPreflight?: boolean,
 * }} [options]
 */
export async function startGovernedKbRun(connectionId, callbacks = {}, options = {}) {
  const {
    onProgress,
    onGate1,
    onGate2,
    onFinalReview,
    onActionRequired,
    onPendingQuestions,
    onComplete,
    onError,
    onSetupStatus,
  } = callbacks;

  let runId = null;
  let watcher = { stop: () => {} };

  const stop = () => watcher.stop?.();

  const openActionUi = async (data) => {
    onActionRequired?.(data);
    if (data.workflow_state === WORKFLOW_STATES.FINAL_REVIEW) {
      onFinalReview?.(data);
      return;
    }
    const gate = data.current_gate || gateForWorkflowState(data.workflow_state);
    if (!gate || !runId) return;
    try {
      const pending = await getPendingHitl(runId, gate);
      const questions = (pending?.questions || [])
        .filter((q) => !q.status || q.status === 'pending')
        .map(normalizeHitlQuestion);
      const info = { run_id: runId, gate, questions, raw: pending, payload: data };
      if (gate === GATE_SEMANTIC) onGate2?.(info);
      else onGate1?.(info);
    } catch (err) {
      onError?.(err);
    }
  };

  try {
    const { run } = await createKbRunAfterPreflight(connectionId, {
      priority: options.priority,
      force_full_rebuild: options.force_full_rebuild,
      connectionType: options.connectionType,
      skipPreflight: options.skipPreflight,
      onSetupStatus,
    });
    runId = run?.run_id || null;
    if (!runId) throw new Error('No run_id returned from POST /kb/runs');

    // Store durable run_id immediately — every mode is queued to kb_build
    const initial = mapRunStatusToUi(run);

    setActiveKbRun(connectionId, buildActiveRunPatch(run, {
      workflow_state: initial.workflow_state || WORKFLOW_STATES.CREATED,
      active: true,
      connection_id: connectionId,
    }));

    onProgress?.(mapRunStatusToUi({
      ...run,
      status_message: run.status_message
        || resolveWorkflowActivityLabel(
          initial.workflow_state,
          run.mode,
          null,
        )
        || (isDispatchFailed(run)
          ? 'Run created — queue dispatch failed. Use Resume when the worker is available.'
          : WORKFLOW_STATE_LABELS[WORKFLOW_STATES.CREATED]),
    }));

    // Already waiting on a human gate from create response
    if (isActionRequiredState(initial.workflow_state)) {
      await openActionUi(initial);
      return { runId, stop };
    }

    watcher = subscribeToKbRunEvents(runId, {
      onStatus: (data) => {
        setActiveKbRun(connectionId, buildActiveRunPatch(data, {
          run_id: runId,
          connection_id: connectionId,
        }));
        onProgress?.(mergeKbStatusPreserveMode(
          { mode: normalizeKbRunMode(run.mode) || getActiveKbRun(connectionId)?.mode },
          data,
          connectionId,
        ));
      },
      onPendingQuestions: async ({ gate, endpoint, payload }) => {
        onPendingQuestions?.({ gate, endpoint, payload, run_id: runId });
        if (!runId || !gate) return;
        if (payload?.workflow_state === WORKFLOW_STATES.FINAL_REVIEW) {
          onFinalReview?.(payload);
          return;
        }
        try {
          const pending = await getPendingHitl(runId, gate);
          const questions = (pending?.questions || [])
            .filter((q) => !q.status || q.status === 'pending')
            .map(normalizeHitlQuestion);
          const info = { run_id: runId, gate, questions, raw: pending, payload };
          if (gate === GATE_SEMANTIC) onGate2?.(info);
          else onGate1?.(info);
        } catch (err) {
          onError?.(err);
        }
      },
      onActionRequired: (data) => {
        const merged = mergeKbStatusPreserveMode(
          { mode: normalizeKbRunMode(run.mode) || getActiveKbRun(connectionId)?.mode },
          data,
          connectionId,
        );
        setActiveKbRun(connectionId, buildActiveRunPatch(merged, {
          run_id: runId,
          connection_id: connectionId,
        }));
        onProgress?.(merged);
        openActionUi(merged);
      },
      onComplete: (data) => {
        const merged = mergeKbStatusPreserveMode(
          { mode: normalizeKbRunMode(run.mode) || getActiveKbRun(connectionId)?.mode },
          data,
          connectionId,
        );
        if (merged.workflow_state === WORKFLOW_STATES.FAILED
          || merged.workflow_state === WORKFLOW_STATES.EXPIRED
          || merged.workflow_state === WORKFLOW_STATES.CANCELLED) {
          clearActiveKbRun(connectionId, merged.workflow_state);
          if (merged.workflow_state === WORKFLOW_STATES.CANCELLED) {
            onComplete?.(merged);
            return;
          }
          const classified = classifyKbError(null, merged);
          onError?.(Object.assign(
            new Error(
              readKbFailureErrorMessage(merged.failure)
              || classified?.message
              || merged.status_message
              || 'Pipeline failed',
            ),
            { classified, status: merged },
          ));
          return;
        }
        // Only clear when fully terminal (vector indexing done too)
        if (merged.is_terminal && merged.workflow_state === WORKFLOW_STATES.COMPLETED) {
          clearActiveKbRun(connectionId, WORKFLOW_STATES.COMPLETED);
        }
        onComplete?.(merged);
      },
      onError,
    });
  } catch (e) {
    if (e?.preflightBlocked) {
      onError?.(e);
      return { runId: null, stop };
    }
    const conflict = parseActiveRunConflict(e);
    if (conflict?.run_id) {
      runId = conflict.run_id;
      setActiveKbRun(connectionId, {
        run_id: runId,
        connection_id: connectionId,
        workflow_state: conflict.workflow_state || WORKFLOW_STATES.CREATED,
        active: true,
      });
      try {
        const status = mergeKbStatusPreserveMode(
          getActiveKbRun(connectionId),
          mapRunStatusToUi(await getKbRunStatus(runId)),
          connectionId,
        );
        setActiveKbRun(connectionId, buildActiveRunPatch(status, {
          run_id: runId,
          connection_id: connectionId,
          active: isRunWatchActive(status),
        }));
        onProgress?.(status);
        if (isActionRequiredState(status.workflow_state)) {
          await openActionUi(status);
          return { runId, stop };
        }
        if (isRunWatchActive(status)) {
          watcher = subscribeToKbRunEvents(runId, {
            onStatus: (data) => {
              const merged = mergeKbStatusPreserveMode(
                getActiveKbRun(connectionId),
                data,
                connectionId,
              );
              setActiveKbRun(connectionId, buildActiveRunPatch(merged, {
                run_id: runId,
                connection_id: connectionId,
              }));
              onProgress?.(merged);
            },
            onPendingQuestions: async ({ gate, endpoint, payload }) => {
              onPendingQuestions?.({ gate, endpoint, payload, run_id: runId });
              if (!runId || !gate) return;
              if (payload?.workflow_state === WORKFLOW_STATES.FINAL_REVIEW) {
                onFinalReview?.(payload);
                return;
              }
              try {
                const pending = await getPendingHitl(runId, gate);
                const questions = (pending?.questions || [])
                  .filter((q) => !q.status || q.status === 'pending')
                  .map(normalizeHitlQuestion);
                const info = { run_id: runId, gate, questions, raw: pending, payload };
                if (gate === GATE_SEMANTIC) onGate2?.(info);
                else onGate1?.(info);
              } catch (err) {
                onError?.(err);
              }
            },
            onActionRequired: (data) => {
              const merged = mergeKbStatusPreserveMode(
                getActiveKbRun(connectionId),
                data,
                connectionId,
              );
              setActiveKbRun(connectionId, buildActiveRunPatch(merged, {
                run_id: runId,
                connection_id: connectionId,
              }));
              onProgress?.(merged);
              openActionUi(merged);
            },
            onComplete: (data) => {
              const merged = mergeKbStatusPreserveMode(
                getActiveKbRun(connectionId),
                data,
                connectionId,
              );
              if (merged.workflow_state === WORKFLOW_STATES.FAILED
                || merged.workflow_state === WORKFLOW_STATES.EXPIRED
                || merged.workflow_state === WORKFLOW_STATES.CANCELLED) {
                clearActiveKbRun(connectionId, merged.workflow_state);
                if (merged.workflow_state === WORKFLOW_STATES.CANCELLED) {
                  onComplete?.(merged);
                  return;
                }
                const classified = classifyKbError(null, merged);
                onError?.(Object.assign(
                  new Error(
                    readKbFailureErrorMessage(merged.failure)
                    || classified?.message
                    || merged.status_message
                    || 'Pipeline failed',
                  ),
                  { classified, status: merged },
                ));
                return;
              }
              if (merged.is_terminal && merged.workflow_state === WORKFLOW_STATES.COMPLETED) {
                clearActiveKbRun(connectionId, WORKFLOW_STATES.COMPLETED);
              }
              onComplete?.(merged);
            },
            onError,
          });
          return { runId, stop };
        }
        onComplete?.(status);
        return { runId, stop };
      } catch (statusErr) {
        onError?.(statusErr);
        return { runId, stop };
      }
    }
    onError?.(e);
    return { runId: null, stop };
  }

  return { runId, stop };
}

// ── Question normalize / answer builders ─────────────────────────────────────

function safeParsePayload(payloadJson) {
  if (payloadJson == null) return null;
  if (typeof payloadJson === 'object') return payloadJson;
  if (typeof payloadJson !== 'string') return null;
  try {
    return JSON.parse(payloadJson);
  } catch {
    return null;
  }
}

export function normalizeHitlQuestion(row) {
  const parsed = row?.parsed_question ?? safeParsePayload(row?.payload_json);

  if (!parsed) {
    return {
      question_id: row?.question_id,
      gate: row?.gate || GATE_JOIN,
      status: row?.status || 'pending',
      finding_code: 'clarification_required',
      question_text: 'Unable to parse question payload.',
      options: [],
      other: { enabled: true, label: 'Other', input_type: 'text', max_length: 1000 },
      input_contract: { allow_other: true, allow_structured_value: false, allow_option_ids: [] },
      recommended_option_id: null,
      id: row?.id,
      raw: row,
    };
  }

  const contractIn = parsed.input_contract ?? {};
  const input_contract = {
    allow_option_ids: Array.isArray(contractIn.allow_option_ids) ? contractIn.allow_option_ids : [],
    allow_structured_value: Boolean(contractIn.allow_structured_value),
    schema_name: contractIn.schema_name ?? null,
    allow_other: contractIn.allow_other !== false,
    other_input_type: contractIn.other_input_type === 'textarea' ? 'textarea' : 'text',
    other_max_length: Number.isFinite(Number(contractIn.other_max_length))
      ? Number(contractIn.other_max_length)
      : 1000,
  };

  const other = parsed.other ?? {
    enabled: input_contract.allow_other,
    label: 'Other',
    input_type: input_contract.other_input_type,
    max_length: input_contract.other_max_length,
  };

  let options = Array.isArray(parsed.options) ? parsed.options : [];
  if (input_contract.allow_option_ids.length > 0) {
    const allow = new Set(input_contract.allow_option_ids);
    options = options.filter((o) => allow.has(o.option_id));
  }
  options = [...options].sort((a, b) => (Number(a.rank) || 0) - (Number(b.rank) || 0));

  return {
    question_id: parsed.question_id || row?.question_id,
    run_id: parsed.run_id || row?.run_id,
    gate: parsed.gate || row?.gate || GATE_JOIN,
    status: row?.status || parsed.status || 'pending',
    created_at: row?.created_at || parsed.created_at,
    round: parsed.round ?? 1,
    domain: parsed.domain || 'relationship',
    // Internal only — Gate UI must never render subject_key / linked ids / schema.
    subject_key: parsed.subject_key || '',
    claim_id: parsed.claim_id ?? null,
    linked_kind: parsed.linked_kind ?? null,
    linked_id: parsed.linked_id ?? null,
    linked_ids: parsed.linked_ids ?? null,
    blocking: parsed.blocking !== false,
    finding_code: parsed.finding_code || 'clarification_required',
    question_text: parsed.question_text || '',
    why_this_matters: parsed.why_this_matters ?? null,
    doc_claim: parsed.doc_claim ?? null,
    source_excerpt: parsed.source_excerpt ?? null,
    schema_reality: parsed.schema_reality && typeof parsed.schema_reality === 'object'
      ? parsed.schema_reality
      : {},
    recommended_option_id: parsed.recommended_option_id ?? null,
    recommendation_source: parsed.recommendation_source ?? null,
    recommendation_confidence: parsed.recommendation_confidence ?? null,
    recommendation_reason: parsed.recommendation_reason ?? null,
    options,
    input_contract,
    other: {
      enabled: other.enabled !== false && input_contract.allow_other,
      label: other.label || 'Other',
      input_type: other.input_type === 'textarea' ? 'textarea' : 'text',
      max_length: other.max_length ?? input_contract.other_max_length,
    },
    id: row?.id,
    raw: row,
  };
}

export function buildHitlAnswerPayload(answerState, question) {
  const { question_id, action } = answerState;
  let resolvedAction = action;

  // Gate 2 must submit an explicitly selected option or validated structured value.
  // Never send accept_recommendation for Gate 2 — unknown/wrong actions return 422.
  const isGate2 = (question?.gate || '') === GATE_SEMANTIC
    || question?.domain === 'semantic'
    || question?.domain === 'metric'
    || question?.domain === 'glossary'
    || question?.domain === 'business_rule';

  if (isGate2 && resolvedAction === HITL_ACTIONS.ACCEPT_RECOMMENDATION) {
    resolvedAction = HITL_ACTIONS.SELECT;
  }

  // Gate 1 only: selecting the recommended option → accept_recommendation
  if (
    !isGate2
    && action === HITL_ACTIONS.SELECT
    && question?.recommended_option_id
    && answerState.chosen_option_id === question.recommended_option_id
  ) {
    resolvedAction = HITL_ACTIONS.ACCEPT_RECOMMENDATION;
  }

  const out = { question_id, action: resolvedAction };

  switch (resolvedAction) {
    case HITL_ACTIONS.SELECT:
    case HITL_ACTIONS.ACCEPT_RECOMMENDATION:
      out.chosen_option_id = answerState.chosen_option_id;
      break;
    case HITL_ACTIONS.PROVIDE:
      out.structured_value = answerState.structured_value;
      break;
    case HITL_ACTIONS.OTHER:
      out.other_text = String(answerState.other_text || '').trim();
      break;
    case HITL_ACTIONS.FLAG_WRONG:
      out.rejected = Array.isArray(answerState.rejected) ? answerState.rejected : [];
      break;
    default:
      break;
  }

  return out;
}

export function isHitlAnswerValid(answerState, question = null) {
  if (!answerState?.action || !answerState?.question_id) return false;
  switch (answerState.action) {
    case HITL_ACTIONS.SELECT:
    case HITL_ACTIONS.ACCEPT_RECOMMENDATION:
      return Boolean(answerState.chosen_option_id);
    case HITL_ACTIONS.PROVIDE: {
      const v = answerState.structured_value;
      if (v == null || typeof v !== 'object' || Array.isArray(v)) return false;
      const hasAny = Object.values(v).some((x) => {
        if (x == null) return false;
        if (typeof x === 'string') return x.trim().length > 0;
        if (typeof x === 'object') return Object.keys(x).length > 0;
        return true;
      });
      if (!hasAny) return false;
      const domain = String(question?.domain || '').toLowerCase();
      if (domain === 'metric' || domain === 'kpi') {
        // Formula correction patch — backend metric patcher reads corrected_formula_sql.
        if (String(v.corrected_formula_sql || '').trim()) return true;
        return getMetricContractGaps(v, { requireTechnical: true }).length === 0;
      }
      return true;
    }
    case HITL_ACTIONS.OTHER:
      return Boolean(String(answerState.other_text || '').trim());
    case HITL_ACTIONS.FLAG_WRONG:
      return Array.isArray(answerState.rejected) && answerState.rejected.length > 0;
    case HITL_ACTIONS.REJECT:
    case HITL_ACTIONS.CONFIRM_ALL:
    case HITL_ACTIONS.REJECT_ALL:
      return true;
    default:
      return false;
  }
}

/** True when option means “leave unresolved / needs owner review”. */
export function isNeedsBusinessReviewOptionId(optionId) {
  const id = String(optionId || '').toLowerCase();
  return id === 'needs_business_review'
    || id.includes('needs_business_review')
    || id.endsWith('_business_review')
    || id.includes('needs_review');
}

/** Gaps for a HITL answer when question is a metric (empty = ok). */
export function getHitlMetricContractGaps(answerState, question) {
  const domain = String(question?.domain || '').toLowerCase();
  if (domain !== 'metric' && domain !== 'kpi') return [];

  const action = answerState?.action;
  // Reject / other / bulk-review paths do not require a complete metric contract.
  if (action === HITL_ACTIONS.REJECT
    || action === HITL_ACTIONS.REJECT_ALL
    || action === HITL_ACTIONS.FLAG_WRONG
    || action === HITL_ACTIONS.OTHER
    || action === HITL_ACTIONS.CONFIRM_ALL) {
    return [];
  }

  // Explicit “keep unresolved” option — valid without formula fields.
  if ((action === HITL_ACTIONS.SELECT || action === HITL_ACTIONS.ACCEPT_RECOMMENDATION)
    && isNeedsBusinessReviewOptionId(answerState?.chosen_option_id)) {
    return [];
  }

  // Option-only SELECT: backend owns payload on that option_id.
  // Only validate when the option embeds metric fields (partial → still gaps).
  if (action === HITL_ACTIONS.SELECT || action === HITL_ACTIONS.ACCEPT_RECOMMENDATION) {
    const opt = (question?.options || []).find(
      (o) => o.option_id === answerState?.chosen_option_id,
    );
    const embedded = {
      ...(opt?.value && typeof opt.value === 'object' && !Array.isArray(opt.value) ? opt.value : {}),
      ...(opt?.structured_value && typeof opt.structured_value === 'object'
        ? opt.structured_value
        : {}),
    };
    if (Object.keys(embedded).length === 0) return [];
    // Business-only option payloads (review-shaped) must not demand formula/SQL.
    return getMetricContractGaps(embedded, { requireTechnical: 'auto' });
  }

  // PROVIDE: formula correction patch is enough; else require full metric contract.
  if (action === HITL_ACTIONS.PROVIDE) {
    const sv = answerState?.structured_value || {};
    if (String(sv.corrected_formula_sql || '').trim()) return [];
    return getMetricContractGaps({
      ...(question?.parsed_question?.metric || {}),
      ...(question?.metric || {}),
      ...sv,
    }, { requireTechnical: true });
  }

  return [];
}

/** Normalize final-review API payload into typed record groups. */
function inferReviewDomain(recordKey, domainHint = null) {
  const domain = String(domainHint || '').toLowerCase();
  const key = String(recordKey || '');
  // Prefer record_key prefixes over generic domain:"rule"
  // kpi_target before kpi — key "rule:kpi_target:…" also startsWith "rule:kpi:"
  if (key.startsWith('rule:role_semantics:')) return 'role_semantics';
  if (key.startsWith('rule:flow_state:')) return 'flow_state';
  if (key.startsWith('rule:kpi_target:')) return 'kpi_target';
  if (key.startsWith('rule:metric:')) return 'metric';
  if (key.startsWith('rule:kpi:')) return 'kpi';
  if (key.startsWith('rule:glossary:')) return 'glossary';
  if (key.startsWith('rule:business_rule:')) return 'business_rule';
  if (key.startsWith('rule:derived_logic:')) return 'derived_logic';
  if (key.startsWith('rule:mandatory_filter:')) return 'mandatory_filter';
  if (key.startsWith('rule:constraint:')) return 'constraint';
  if (key.startsWith('entity:column:')) return 'entity';
  if (key.startsWith('entity:table:')) return 'entity';
  if (domain === 'role_semantics' || domain.includes('role_semantic')) return 'role_semantics';
  if (domain === 'kpi_target') return 'kpi_target';
  if (domain === 'constraint') return 'constraint';
  if (domain && domain !== 'rule') return domain;
  if (key.startsWith('rule:')) return 'business_rule';
  return domain || 'entity';
}

export function normalizeFinalReviewPayload(raw = {}) {
  const groups = {
    tables: [],
    columns: [],
    relationships: [],
    joins: [],
    metrics: [],
    kpi: [],
    flow_states: [],
    glossary: [],
    business_rules: [],
    role_semantics: [],
    derived_logic: [],
    mandatory_filter: [],
    constraint: [],
  };

  const mapItem = (item, fallbackDomain = null) => {
    const record_key = item.record_key || item.key || item.id || item.candidate_key;
    if (!record_key) return null;
    const pf = item.proposed_fields && typeof item.proposed_fields === 'object'
      ? item.proposed_fields
      : {};
    const display = item.display && typeof item.display === 'object' ? item.display : {};
    const status_label = item.status_label || 'pending_approval';
    const domain = inferReviewDomain(record_key, item.domain || fallbackDomain || 'entity');
    let allowed = Array.isArray(item.allowed_actions)
      ? item.allowed_actions.filter((a) => ['approve', 'edit', 'reject'].includes(a))
      : [...DEFAULT_REVIEW_ACTIONS];
    // Backend may require a decision while sending empty allowed_actions.
    if (isActionableReviewStatus(status_label) && allowed.length === 0) {
      allowed = [...DEFAULT_REVIEW_ACTIONS];
    }
    // Prefer business display object — never build table.column join labels for UI.
    const label = display.title
      || pf.name
      || pf.business_name
      || pf.rule_name
      || item.label
      || item.name
      || item.title
      || 'Business definition';
    const validation = item.validation && typeof item.validation === 'object' ? item.validation : {};
    const needs_clarification = String(validation.status || '').toLowerCase() === 'clarification_required';
    const authority_view = item.authority_view && typeof item.authority_view === 'object'
      ? item.authority_view
      : {};
    const authority = extractDescriptionAuthority({ ...item, proposed_fields: pf, authority_view });
    // Never promote AI text as the primary description when source/approved absent
    const description = display.summary
      || authority_view.ai_proposal
      || authority.approved_description
      || authority.approved_glossary
      || authority.approved_business_rule
      || authority.business_description
      || authority.source_description
      || pf.description
      || item.summary
      || null;
    const actionable = isActionableReviewStatus(status_label) && allowed.length > 0;
    const review_reasons = Array.isArray(item.review_reasons)
      ? item.review_reasons
      : (item.review_reason ? [item.review_reason] : []);
    const changed_fields = Array.isArray(item.changed_fields)
      ? item.changed_fields
      : (item.changed_fields && typeof item.changed_fields === 'object'
        ? Object.keys(item.changed_fields)
        : []);
    const metric_contract_gaps = Array.isArray(item.metric_contract_gaps)
      ? item.metric_contract_gaps
      : ((domain === 'metric' || domain === 'kpi' || domain === 'kpi_target')
        ? resolveReviewMetricContractGaps({
          ...item,
          proposed_fields: pf,
          authority_view,
        })
        : []);
    const finding = String(validation.finding_code || '').toLowerCase();
    const statusLower = String(status_label || '').toLowerCase();
    const structurally_unsafe = item.structurally_unsafe === true
      || item.approve_blocked === true
      || needs_clarification
      || statusLower === 'stale'
      || metric_contract_gaps.length > 0
      || finding.includes('semantic_key_mismatch')
      || finding.includes('missing_endpoint')
      || finding.includes('incompatible_type')
      || finding.includes('unsafe');

    const kindLabel = display.kind
      || ({
        relationship: 'Business relationship',
        metric: 'Metric',
        kpi: 'KPI',
        kpi_target: 'KPI target',
        business_rule: 'Business rule',
        role_semantics: 'Role meaning',
        flow_state: 'Status lifecycle',
        glossary: 'Business concept',
        derived_logic: 'Derived logic',
        mandatory_filter: 'Mandatory filter',
        constraint: 'Constraint',
        entity: 'Business entity',
      }[domain] || 'Business definition');

    return {
      record_key: String(record_key),
      item_id: item.item_id || null,
      domain,
      record_kind: item.record_kind || domain,
      display,
      display_kind: kindLabel,
      proposed_fields: pf,
      authority_view,
      authority,
      evidence_claims: Array.isArray(item.evidence_claims) ? item.evidence_claims : [],
      validation,
      resolution_history: item.resolution_history && typeof item.resolution_history === 'object'
        ? item.resolution_history
        : {},
      allowed_actions: allowed,
      status_label,
      status_label_display: formatReviewStatusLabel(status_label),
      read_only: allowed.length === 0,
      pending: actionable,
      needs_clarification: needs_clarification && actionable,
      structurally_unsafe,
      metric_contract_gaps,
      review_reasons,
      changed_fields,
      requires_business_confirmation: Boolean(item.requires_business_confirmation),
      provenance: item.provenance || null,
      label: String(label),
      description,
      recommended: !needs_clarification
        && !structurally_unsafe
        && item.recommended !== false
        && item.is_recommended !== false,
      evidence: item.evidence || item.source_excerpt || pf.reason || validation.reason || null,
      type: domain,
      raw: item,
    };
  };

  const pushMapped = (mapped) => {
    if (!mapped) return;
    const { domain, proposed_fields: pf } = mapped;
    if (domain === 'entity') {
      if (pf.entity_type === 'column' || pf.column_name) groups.columns.push(mapped);
      else groups.tables.push(mapped);
      return;
    }
    if (domain === 'relationship') {
      groups.relationships.push(mapped);
      return;
    }
    if (domain === 'metric') { groups.metrics.push(mapped); return; }
    if (domain === 'kpi' || domain === 'kpi_target') { groups.kpi.push(mapped); return; }
    if (domain === 'glossary') { groups.glossary.push(mapped); return; }
    if (domain === 'flow_state') { groups.flow_states.push(mapped); return; }
    if (domain === 'business_rule') { groups.business_rules.push(mapped); return; }
    if (domain === 'role_semantics') { groups.role_semantics.push(mapped); return; }
    if (domain === 'derived_logic') { groups.derived_logic.push(mapped); return; }
    if (domain === 'mandatory_filter') { groups.mandatory_filter.push(mapped); return; }
    if (domain === 'constraint') { groups.constraint.push(mapped); return; }
    // legacy type strings
    const type = String(mapped.type || domain || '').toLowerCase();
    if (type.includes('column')) groups.columns.push(mapped);
    else if (type.includes('relationship') || type.includes('relation')) groups.relationships.push(mapped);
    else if (type.includes('join')) groups.joins.push(mapped);
    else if (type.includes('metric')) groups.metrics.push(mapped);
    else if (type.includes('kpi')) groups.kpi.push(mapped);
    else if (type.includes('glossary') || type.includes('term')) groups.glossary.push(mapped);
    else if (type.includes('flow_state') || type.includes('lifecycle') || type.includes('flow')) {
      groups.flow_states.push(mapped);
    } else if (type.includes('role_semantic') || type.includes('role_semantics')) {
      groups.role_semantics.push(mapped);
    } else if (type.includes('constraint')) {
      groups.constraint.push(mapped);
    } else if (type.includes('rule') || type.includes('business')) groups.business_rules.push(mapped);
    else if (type.includes('derived')) groups.derived_logic.push(mapped);
    else if (type.includes('filter')) groups.mandatory_filter.push(mapped);
    else groups.tables.push(mapped);
  };

  if (Array.isArray(raw.items)) {
    for (const item of raw.items) pushMapped(mapItem(item));
  } else {
    const candidates = raw.candidates || raw.approved_candidates || raw.records || raw;
    if (Array.isArray(candidates)) {
      for (const item of candidates) {
        const type = String(item.type || item.kind || item.record_type || item.domain || 'entity').toLowerCase();
        pushMapped(mapItem(item, type));
      }
    } else if (candidates && typeof candidates === 'object') {
      const pushLegacy = (key, domainHint) => {
        const arr = candidates[key];
        if (!Array.isArray(arr)) return;
        for (const item of arr) pushMapped(mapItem(item, domainHint));
      };
      pushLegacy('tables', 'entity');
      pushLegacy('table', 'entity');
      pushLegacy('columns', 'entity');
      pushLegacy('column', 'entity');
      pushLegacy('relationships', 'relationship');
      pushLegacy('relations', 'relationship');
      pushLegacy('joins', 'relationship');
      pushLegacy('join', 'relationship');
      pushLegacy('metrics', 'metric');
      pushLegacy('metric', 'metric');
      pushLegacy('kpi', 'kpi');
      pushLegacy('kpi_target', 'kpi_target');
      pushLegacy('kpi_targets', 'kpi_target');
      pushLegacy('glossary', 'glossary');
      pushLegacy('glossary_entries', 'glossary');
      pushLegacy('terms', 'glossary');
      pushLegacy('business_rules', 'business_rule');
      pushLegacy('rules', 'business_rule');
      pushLegacy('role_semantics', 'role_semantics');
      pushLegacy('role_semantic', 'role_semantics');
      pushLegacy('flow_states', 'flow_state');
      pushLegacy('flow_state', 'flow_state');
      pushLegacy('derived_logic', 'derived_logic');
      pushLegacy('mandatory_filter', 'mandatory_filter');
      pushLegacy('constraint', 'constraint');
      pushLegacy('constraints', 'constraint');
    }
  }

  const all = Object.values(groups).flat();
  // Deduplicate by record_key (entity may land in tables+columns only once each)
  const seen = new Set();
  const unique = [];
  for (const item of all) {
    if (seen.has(item.record_key)) continue;
    seen.add(item.record_key);
    unique.push(item);
  }
  const snapshot = raw.snapshot && typeof raw.snapshot === 'object' ? raw.snapshot : null;
  const summary = raw.summary && typeof raw.summary === 'object' ? raw.summary : null;
  const batch = raw.batch && typeof raw.batch === 'object' ? raw.batch : null;
  return {
    groups,
    all: unique,
    raw,
    snapshot,
    summary,
    batch,
    snapshot_built_at: snapshot?.built_at ?? raw.snapshot_built_at ?? null,
  };
}

/** Merge normalized review pages (batched GET /review) for submit + bulk actions. */
export function mergeFinalReviewNormalized(base, extra) {
  if (!extra) return base;
  const groups = { ...(base?.groups || {}) };
  for (const key of Object.keys(extra.groups || {})) {
    const existing = Array.isArray(groups[key]) ? groups[key] : [];
    const incoming = Array.isArray(extra.groups[key]) ? extra.groups[key] : [];
    const seen = new Set(existing.map((item) => item?.record_key).filter(Boolean));
    const merged = [...existing];
    for (const item of incoming) {
      const rk = item?.record_key;
      if (!rk || seen.has(rk)) continue;
      seen.add(rk);
      merged.push(item);
    }
    groups[key] = merged;
  }
  const baseTotal = Number(base?.summary?.total) || 0;
  const extraTotal = Number(extra?.summary?.total) || 0;
  return {
    ...base,
    groups,
    summary: extraTotal >= baseTotal ? (extra.summary || base.summary) : base.summary,
    batch: extra.batch || base.batch,
    snapshot: extra.snapshot || base.snapshot,
    snapshot_built_at: extra.snapshot_built_at || base.snapshot_built_at,
  };
}

// ── Active / last-known run persistence ──────────────────────────────────────
// Always keep the latest run_id for a connection so GET /kb/runs/{run_id}/status
// can answer "is pipeline complete?" — never use legacy /kb/completion-status.

const KB_ACTIVE_RUNS_KEY = '_kb_active_runs';

/** Set when navigating onboarding → Training so playground picks the right connection. */
export const TRAINING_FOCUS_CONNECTION_KEY = 'training_focus_connection_id';
export const PLAYGROUND_LAST_CONNECTION_KEY = 'playground_last_connection_id';

export function getActiveKbRun(connectionId) {
  try {
    const all = JSON.parse(localStorage.getItem(KB_ACTIVE_RUNS_KEY) || '{}');
    return all[String(connectionId)] || null;
  } catch {
    return null;
  }
}

export function setActiveKbRun(connectionId, patch) {
  try {
    const all = JSON.parse(localStorage.getItem(KB_ACTIVE_RUNS_KEY) || '{}');
    const key = String(connectionId);
    all[key] = {
      ...(all[key] || {}),
      ...patch,
      connection_id: connectionId,
      updated_at: new Date().toISOString(),
    };
    localStorage.setItem(KB_ACTIVE_RUNS_KEY, JSON.stringify(all));
  } catch { /* ignore */ }
}

/**
 * Keep run_id but mark the run inactive/terminal.
 * Prefer this over deleting — status checks need the run_id.
 */
export function clearActiveKbRun(connectionId, terminalState = null) {
  try {
    const all = JSON.parse(localStorage.getItem(KB_ACTIVE_RUNS_KEY) || '{}');
    const key = String(connectionId);
    const existing = all[key];
    if (!existing?.run_id) {
      delete all[key];
    } else {
      all[key] = {
        ...existing,
        active: false,
        workflow_state: terminalState || existing.workflow_state,
        updated_at: new Date().toISOString(),
      };
    }
    localStorage.setItem(KB_ACTIVE_RUNS_KEY, JSON.stringify(all));
  } catch { /* ignore */ }
}

/**
 * Load pipeline readiness for a connection via GET /kb/runs/{run_id}/status.
 * Resolves run_id from localStorage, connection.last_kb_run_id, or /me connections.
 * Returns null when no run_id is known.
 */
export async function getConnectionKbStatus(connectionId, connectionOrRunId = null) {
  const runId = resolveKbRunId(connectionId, connectionOrRunId);
  if (!runId) return null;

  const raw = await getKbRunStatus(runId);
  const mapped = mapRunStatusToUi(raw);
  const existing = getActiveKbRun(connectionId);
  const withMode = mergeKbStatusPreserveMode(existing, mapped, connectionId);
  setActiveKbRun(connectionId, buildActiveRunPatch(withMode, {
    run_id: runId,
    connection_id: connectionId,
    active: !withMode.is_terminal && withMode.workflow_state !== WORKFLOW_STATES.FINAL_REVIEW,
  }));
  return withMode;
}

/**
 * Prefer localStorage run_id, then connection.last_kb_run_id / explicit id,
 * then connections[] persisted from login /auth/me.
 */
export function resolveKbRunId(connectionId, connectionOrRunId = null) {
  if (connectionId == null && connectionOrRunId == null) return null;

  const saved = connectionId != null ? getActiveKbRun(connectionId) : null;
  if (saved?.run_id) return saved.run_id;

  if (typeof connectionOrRunId === 'string' && connectionOrRunId) {
    return connectionOrRunId;
  }
  if (connectionOrRunId && typeof connectionOrRunId === 'object') {
    const fromConn = connectionOrRunId.last_kb_run_id || connectionOrRunId.run_id || null;
    if (fromConn) return fromConn;
  }

  try {
    const user = JSON.parse(localStorage.getItem('user') || 'null');
    const conns = user?.connections;
    if (Array.isArray(conns) && connectionId != null) {
      const match = conns.find((c) => String(c.id) === String(connectionId));
      if (match?.last_kb_run_id) return match.last_kb_run_id;
    }
  } catch { /* ignore */ }

  return null;
}
