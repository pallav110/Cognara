/**
 * Numeric Claim Evidence Gate helpers (Task 2).
 * Backend verifies claims before SSE delivery; frontend renders payload as-is.
 */
import { normalizeFollowUps } from './answerPresentation.js';

export const CLAIM_LABEL_DISPLAY = {
  fact: 'Verified fact',
  estimate: 'Supported estimate',
  hypothesis: 'Evidence-linked hypothesis',
};

export const CLAIM_STATUS_DISPLAY = {
  verified: 'Verified',
  repaired: 'Corrected from query result',
  unsupported: 'Unsupported',
};

/** True when payload carries a non-empty claim_verification object. */
export function hasClaimVerification(cv) {
  return Boolean(cv && typeof cv === 'object' && !Array.isArray(cv) && Object.keys(cv).length > 0);
}

/**
 * Normalize optional final_answer claim_verification for UI.
 * Absent / {} → null (backward compatible).
 */
export function normalizeClaimVerification(cv) {
  if (!hasClaimVerification(cv)) return null;
  return {
    status: cv.status ?? 'not_applicable',
    claims: Array.isArray(cv.claims) ? cv.claims : [],
    evidence: Array.isArray(cv.evidence) ? cv.evidence : [],
    unsupported_removed: cv.unsupported_removed ?? 0,
    claims_repaired: cv.claims_repaired ?? 0,
  };
}

/** Claims safe to show in optional evidence UI (never reinsert unsupported into answer). */
export function getInspectableClaims(cv) {
  const normalized = normalizeClaimVerification(cv);
  if (!normalized) return [];
  return normalized.claims.filter((c) => c && c.status !== 'unsupported');
}

export function resolveEvidence(cv, evidenceId) {
  if (!evidenceId) return null;
  const normalized = normalizeClaimVerification(cv);
  if (!normalized) return null;
  return normalized.evidence.find((e) => e?.id === evidenceId) ?? null;
}

export function claimLabelText(label) {
  return CLAIM_LABEL_DISPLAY[label] ?? (label ? String(label) : 'Claim');
}

export function claimStatusText(status) {
  return CLAIM_STATUS_DISPLAY[status] ?? (status ? String(status) : '');
}

/**
 * Aggregate-only telemetry fields. Never include SQL, rows, evidence values, or prose.
 */
export function buildClaimVerificationTelemetry(cv, responseType) {
  const normalized = normalizeClaimVerification(cv);
  if (!normalized) {
    return {
      verification_status: null,
      claim_count: 0,
      repaired_count: 0,
      unsupported_removed_count: 0,
      response_type: responseType ?? null,
    };
  }
  return {
    verification_status: normalized.status,
    claim_count: normalized.claims.length,
    repaired_count: normalized.claims_repaired ?? normalized.claims.filter((c) => c?.status === 'repaired').length,
    unsupported_removed_count: normalized.unsupported_removed ?? 0,
    response_type: responseType ?? null,
  };
}

/** Attach optional claim / chart_summary / follow_ups fields onto a parsed UI response. */
export function attachFinalAnswerMeta(parsed, backendResponse) {
  if (!parsed || !backendResponse) return parsed;
  const cv = normalizeClaimVerification(backendResponse.claim_verification);
  if (cv) parsed.claimVerification = cv;
  const summary = backendResponse.chart_summary;
  if (typeof summary === 'string' && summary.trim()) {
    parsed.chartSummary = summary.trim();
  }
  const followUps = normalizeFollowUps(backendResponse.follow_ups);
  if (followUps) parsed.followUps = followUps;
  const langsmithRunId = String(backendResponse.langsmith_run_id || '').trim();
  if (langsmithRunId) parsed.langsmithRunId = langsmithRunId;
  if (backendResponse.message_id != null && backendResponse.message_id !== '') {
    parsed.debugMessageId = backendResponse.message_id;
  }
  return parsed;
}
