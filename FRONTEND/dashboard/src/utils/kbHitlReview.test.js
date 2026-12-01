import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  asyncSubmitJobKeyForGate,
  buildFinalReviewSubmitBody,
  countBulkRejectEligiblePending,
  countUndecidedReviewItems,
  getDisplayRewriteStatus,
  getFinalReviewDisplayRewriteStatus,
  isAsyncSubmitJobActive,
  pendingReviewItemNeedsDecision,
  shouldPollDisplayRewrite,
  shouldPollFinalReviewDisplayRewrite,
  stripKbInternalFields,
} from './kbHitlReviewHelpers.js';

describe('kbHitlReview helpers', () => {
  it('maps async submit job keys by gate', () => {
    assert.equal(asyncSubmitJobKeyForGate('join_clarification'), 'join_clarification');
    assert.equal(asyncSubmitJobKeyForGate('semantic_clarification'), 'semantic_clarification');
    assert.equal(asyncSubmitJobKeyForGate('final_review'), 'final_review');
  });

  it('reads display_rewrite status', () => {
    const data = {
      display_rewrite: {
        join_clarification: { status: 'building' },
      },
    };
    assert.equal(getDisplayRewriteStatus(data, 'join_clarification'), 'building');
    assert.equal(shouldPollDisplayRewrite('building'), true);
    assert.equal(shouldPollDisplayRewrite('ready'), false);
  });

  it('polls while final review snapshot display_rewrite is building', () => {
    const body = {
      snapshot: { status: 'ready', display_rewrite: { status: 'building' } },
    };
    assert.equal(getFinalReviewDisplayRewriteStatus(body), 'building');
    assert.equal(shouldPollFinalReviewDisplayRewrite(body), true);
    assert.equal(
      shouldPollFinalReviewDisplayRewrite({
        snapshot: { status: 'ready', display_rewrite: { status: 'ready' } },
      }),
      false,
    );
  });

  it('detects active async submit jobs', () => {
    assert.equal(isAsyncSubmitJobActive({ status: 'pending' }), true);
    assert.equal(isAsyncSubmitJobActive({ status: 'ready' }), false);
  });

  it('strips internal http status field', () => {
    assert.deepEqual(stripKbInternalFields({ a: 1, _httpStatus: 202 }), { a: 1 });
  });

  it('builds bulk reject submit body', () => {
    const body = buildFinalReviewSubmitBody(
      [{ item_id: 'item_entity_1', action: 'approve' }],
      {
        bulk_reject_pending: true,
        bulk_reject_confirmed: true,
        bulk_reject_reason: 'cleanup',
      },
    );
    assert.equal(body.decisions.length, 1);
    assert.equal(body.bulk_reject_pending, true);
    assert.equal(body.bulk_reject_confirmed, true);
  });

  it('counts undecided vs approved in UI state', () => {
    const items = [
      { pending: true, item_id: 'a' },
      { pending: true, item_id: 'b' },
    ];
    const decisions = { a: { action: 'approve' } };
    assert.equal(countUndecidedReviewItems(items, decisions), 1);
    assert.equal(countBulkRejectEligiblePending(items, decisions, false), 1);
  });

  it('bulk pending covers non-business rows', () => {
    const item = { pending: true, item_id: 'x', requires_business_confirmation: false };
    const bulk = {
      bulk_reject_pending: true,
      bulk_reject_confirmed: true,
      bulk_reject_exclude_business_confirmation: true,
    };
    assert.equal(pendingReviewItemNeedsDecision(item, {}, bulk), false);
    assert.equal(
      pendingReviewItemNeedsDecision(
        { ...item, requires_business_confirmation: true },
        {},
        bulk,
      ),
      true,
    );
  });
});
