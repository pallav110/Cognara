/** Pure KB HITL / final-review helpers (no API imports — safe for node --test). */

import { parseBackendTimestamp } from './timeFormatter.js';

export function stripKbInternalFields(payload) {
  if (!payload || typeof payload !== 'object') return payload;
  const { _httpStatus, ...rest } = payload;
  return rest;
}

export function getDisplayRewriteStatus(data, gate = 'join_clarification') {
  const g = gate || 'join_clarification';
  const entry = data?.display_rewrite?.[g];
  return String(entry?.status || '').toLowerCase();
}

export function shouldPollDisplayRewrite(status) {
  return status === 'pending' || status === 'building';
}

export function asyncSubmitJobKeyForGate(gate) {
  const g = String(gate || 'join_clarification');
  if (g === 'semantic_clarification') {
    return 'semantic_clarification';
  }
  if (g === 'final_review') {
    return 'final_review';
  }
  return 'join_clarification';
}

export function getAsyncSubmitJob(statusPayload, gate) {
  const key = asyncSubmitJobKeyForGate(gate);
  return statusPayload?.async_submit_jobs?.[key] ?? null;
}

export function isAsyncSubmitJobActive(job) {
  const st = String(job?.status || '').toLowerCase();
  return st === 'pending' || st === 'building';
}

/** True while worker processes POST /review/submit (202 path). */
export function finalReviewAsyncSubmitInFlight(statusPayload) {
  return isAsyncSubmitJobActive(getAsyncSubmitJob(statusPayload, 'final_review'));
}

export function reviewGroupsHaveItems(groups) {
  if (!groups || typeof groups !== 'object') return false;
  return Object.values(groups).some((arr) => Array.isArray(arr) && arr.length > 0);
}

export function shouldPollFinalReviewSnapshot(body, httpStatus) {
  const snapStatus = String(body?.snapshot?.status || '').toLowerCase();
  if (snapStatus === 'failed') return false;
  if (httpStatus === 202) return true;
  return snapStatus === 'pending' || snapStatus === 'building';
}

/** Final review snapshot display_rewrite (two_phase API) on GET /review snapshot meta. */
export function getFinalReviewDisplayRewriteStatus(body) {
  const dr = body?.snapshot?.display_rewrite;
  if (!dr || typeof dr !== 'object') return '';
  return String(dr.status || '').toLowerCase();
}

export function shouldPollFinalReviewDisplayRewrite(body) {
  return shouldPollDisplayRewrite(getFinalReviewDisplayRewriteStatus(body));
}

const FINAL_REVIEW_SUBMIT_PHASE_LABELS = {
  prepare: 'Loading review data',
  validating: 'Validating decisions',
  applying: 'Applying decisions',
  finalizing: 'Finalizing publication',
};

/** Percent for async POST /review/submit worker (0–100) when backend reports submit_progress. */
export function resolveFinalReviewSubmitProgressPercent(job) {
  if (!job || typeof job !== 'object') return null;
  const sp = job.submit_progress;
  if (sp?.percent != null && !Number.isNaN(Number(sp.percent))) {
    return Math.max(0, Math.min(100, Number(sp.percent)));
  }
  return null;
}

export function resolveFinalReviewSubmitPhaseLabel(job) {
  const phase = String(job?.submit_progress?.phase || '').toLowerCase();
  return FINAL_REVIEW_SUBMIT_PHASE_LABELS[phase] || 'Processing review decisions';
}

/**
 * ETA only when backend reports monotonic submit_progress (rate from completed_units).
 * Returns null when estimate would be unreliable.
 */
export function formatFinalReviewSubmitEta(job, nowMs = Date.now()) {
  const sp = job?.submit_progress;
  if (!sp || typeof sp !== 'object') return null;
  const total = Number(sp.total_units) || Number(job?.total) || 0;
  const done = Number(sp.completed_units) || 0;
  const percent = Number(sp.percent);
  if (total <= 0 || done <= 0 || percent <= 0 || percent >= 98) return null;
  const startedAt = job.submitted_at;
  if (!startedAt) return null;
  const started = parseBackendTimestamp(startedAt);
  if (!started) return null;
  const elapsedMs = nowMs - started.getTime();
  if (elapsedMs < 15000 || done < 10) return null;
  const rate = done / elapsedMs;
  const remainingMs = (total - done) / rate;
  if (!Number.isFinite(remainingMs) || remainingMs < 0 || remainingMs > 6 * 60 * 60 * 1000) {
    return null;
  }
  const secs = Math.ceil(remainingMs / 1000);
  if (secs < 60) return `~${secs}s remaining`;
  const mins = Math.ceil(secs / 60);
  if (mins < 120) return `~${mins} min remaining`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins ? `~${hours}h ${remMins}m remaining` : `~${hours}h remaining`;
}

/** Poll GET /status (or SSE payload) until final_review snapshot is ready. */
export function shouldPollFinalReviewSnapshotFromStatus(statusPayload) {
  const snap = statusPayload?.final_review_snapshot;
  if (!snap || typeof snap !== 'object') return false;
  const st = String(snap.status || '').toLowerCase();
  return st === 'pending' || st === 'building';
}

export function getFinalReviewSnapshotFromStatus(statusPayload) {
  const snap = statusPayload?.final_review_snapshot;
  return snap && typeof snap === 'object' ? snap : null;
}

/** Decision map key — prefer stable item_id from GET /review. */
export function reviewDecisionKey(item) {
  return item?.item_id || item?.record_key || '';
}

/** Rows still pending in the UI with no Approve / Reject / Edit choice yet. */
export function countUndecidedReviewItems(pendingItems, decisions) {
  return (pendingItems || []).filter((item) => {
    const key = reviewDecisionKey(item);
    return !decisions?.[key]?.action;
  }).length;
}

/**
 * Rows eligible for server bulk_reject_pending (no UI decision yet; optional business filter).
 */
export function countBulkRejectEligiblePending(pendingItems, decisions, includeBusinessConfirmation = false) {
  return (pendingItems || []).filter((item) => {
    const key = reviewDecisionKey(item);
    if (decisions?.[key]?.action) return false;
    if (!includeBusinessConfirmation && item.requires_business_confirmation) return false;
    return true;
  }).length;
}

/**
 * Whether a pending row still needs an explicit UI decision before submit.
 * Server bulk reject can cover non–business-confirmation rows when armed.
 */
export function pendingReviewItemNeedsDecision(item, decisions, bulkConfig, selectedIds = []) {
  if (!item?.pending) return false;
  const key = reviewDecisionKey(item);
  const action = decisions?.[key]?.action;
  if (action) return false;

  const bulk = bulkConfig && typeof bulkConfig === 'object' ? bulkConfig : null;
  if (bulk?.bulk_reject_confirmed && bulk.bulk_reject_pending) {
    if (item.requires_business_confirmation && bulk.bulk_reject_exclude_business_confirmation !== false) {
      return true;
    }
    return false;
  }
  if (bulk?.bulk_reject_confirmed && Array.isArray(bulk.bulk_reject_item_ids) && bulk.bulk_reject_item_ids.length) {
    const id = String(item.item_id || '');
    if (id && bulk.bulk_reject_item_ids.map(String).includes(id)) return false;
  }
  if (Array.isArray(selectedIds) && selectedIds.length) {
    const id = String(item.item_id || '');
    if (id && selectedIds.map(String).includes(id)) return false;
  }
  return true;
}

/** Build POST /review/submit body with optional server-side bulk reject (§13). */
export function buildFinalReviewSubmitBody(explicitDecisions, bulkFields = {}) {
  const decisions = (explicitDecisions || []).filter((d) => d && d.action);
  const body = {
    decisions,
    ...(bulkFields.snapshot_built_at ? { snapshot_built_at: bulkFields.snapshot_built_at } : {}),
  };
  if (bulkFields.bulk_reject_confirmed) {
    body.bulk_reject_confirmed = true;
    if (bulkFields.bulk_reject_reason) body.bulk_reject_reason = bulkFields.bulk_reject_reason;
    if (bulkFields.bulk_reject_pending) body.bulk_reject_pending = true;
    if (bulkFields.bulk_reject_exclude_business_confirmation === false) {
      body.bulk_reject_exclude_business_confirmation = false;
    }
    if (Array.isArray(bulkFields.bulk_reject_exclude_item_ids) && bulkFields.bulk_reject_exclude_item_ids.length) {
      body.bulk_reject_exclude_item_ids = bulkFields.bulk_reject_exclude_item_ids;
    }
    if (Array.isArray(bulkFields.bulk_reject_item_ids) && bulkFields.bulk_reject_item_ids.length) {
      body.bulk_reject_item_ids = bulkFields.bulk_reject_item_ids;
    }
  }
  return body;
}
