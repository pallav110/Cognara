/**
 * Claim evidence gate contract helpers.
 * Run: node --test src/utils/claimVerification.test.js
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  attachFinalAnswerMeta,
  buildClaimVerificationTelemetry,
  getInspectableClaims,
  hasClaimVerification,
  normalizeClaimVerification,
  resolveEvidence,
} from './claimVerification.js';

const sample = {
  status: 'repaired',
  claims: [
    {
      text: '42',
      type: 'numeric',
      label: 'fact',
      status: 'verified',
      evidence_id: 'cell:0:orders',
    },
    {
      text: '99',
      type: 'numeric',
      label: 'fact',
      status: 'unsupported',
      evidence_id: null,
    },
    {
      text: '40',
      type: 'numeric',
      label: 'fact',
      status: 'repaired',
      evidence_id: 'cell:0:orders',
      replacement: '42',
    },
  ],
  evidence: [
    { id: 'cell:0:orders', kind: 'cell', row: 0, column: 'orders', value: 42 },
  ],
  unsupported_removed: 1,
  claims_repaired: 1,
};

describe('claim verification contract', () => {
  it('normalizes empty / missing as null', () => {
    assert.equal(normalizeClaimVerification(undefined), null);
    assert.equal(normalizeClaimVerification({}), null);
    assert.equal(hasClaimVerification(sample), true);
  });

  it('excludes unsupported claims from inspectable list', () => {
    assert.equal(getInspectableClaims(sample).length, 2);
  });

  it('resolves evidence by id', () => {
    assert.equal(resolveEvidence(sample, 'cell:0:orders')?.value, 42);
    assert.equal(resolveEvidence(sample, 'missing'), null);
  });

  it('telemetry stays aggregate-only', () => {
    const t = buildClaimVerificationTelemetry(sample, 'answer');
    assert.deepEqual(t, {
      verification_status: 'repaired',
      claim_count: 3,
      repaired_count: 1,
      unsupported_removed_count: 1,
      response_type: 'answer',
    });
    assert.equal(/orders|East|SELECT/i.test(JSON.stringify(t)), false);
  });

  it('attaches optional final-answer meta', () => {
    const parsed = attachFinalAnswerMeta(
      { type: 'text', content: 'East generated 42 orders.' },
      { claim_verification: sample, chart_summary: '  Summary  ' },
    );
    assert.equal(parsed.claimVerification.status, 'repaired');
    assert.equal(parsed.chartSummary, 'Summary');
  });
});
