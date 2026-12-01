/**
 * Clarification answer extraction — guards against raw JSON leaking into the
 * chat bubble or the resume payload sent back to the agent.
 * Run: npm run test:contract
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  buildClarificationAnswerSummary,
  clarificationOptionLabel,
  asChatStreamMessage,
  extractClarificationAnswerText,
  extractResumeAnswerText,
  flattenClarificationAnswers,
  dropConsecutiveDuplicateUserMessages,
  dropOrphanControlReplies,
  interruptCardMarkdown,
  isPlanControlUserReply,
  sameUserReplyText,
  isInterruptAiResponse,
  normalizeChatMessageType,
  normalizeClarificationOptions,
} from './clarificationUtils.js';

describe('clarification answers', () => {
  it('reads a fill-in-the-blank answer as plain text', () => {
    const resumeValue = { answers: [{ answer: 'open proposals' }] };
    assert.deepEqual(flattenClarificationAnswers(resumeValue), ['open proposals']);
    assert.equal(extractClarificationAnswerText(resumeValue), 'open proposals');
    assert.equal(buildClarificationAnswerSummary(resumeValue), 'open proposals');
  });

  it('labels multi-question answers and joins resume text with periods', () => {
    const resumeValue = {
      answers: [
        { question_id: 'q1', question_text: 'Which metric?', answer: 'Count distinct organisations' },
        { question_id: 'q2', question_text: 'Which period?', answer: ['Q1', 'Q2'] },
      ],
    };
    assert.equal(
      buildClarificationAnswerSummary(resumeValue),
      'Which metric?\nCount distinct organisations\n\nWhich period?\nQ1, Q2',
    );
    assert.equal(
      extractClarificationAnswerText(resumeValue),
      'Count distinct organisations. Q1, Q2',
    );
  });

  it('drops blank answers instead of emitting empty separators', () => {
    const resumeValue = { answers: [{ answer: '  ' }, { answer: 'vendor categories' }] };
    assert.equal(extractClarificationAnswerText(resumeValue), 'vendor categories');
  });

  it('falls back to other resume fields before giving up', () => {
    assert.equal(extractClarificationAnswerText({ choice: 'Count distinct organisations' }), 'Count distinct organisations');
    assert.equal(extractClarificationAnswerText({ message: 'use open status' }), 'use open status');
    assert.equal(extractClarificationAnswerText('typed directly'), 'typed directly');
  });

  it('labels commitment_choice binding options instead of stringifying them', () => {
    const options = [
      { table: 'oim_jobs_others_view', column: '', bind: 'on_subject', option_id: 'dimension:salesperson::oim_jobs_others_view::on_subject' },
      { table: 'sales_rep_monthly_targets', column: 'rep_name', bind: 'on_subject', option_id: 'dimension:salesperson::sales_rep_monthly_targets::on_subject' },
      { table: 'sales_rep_monthly_targets', column: 'rep_name', bind: 'on_subject', option_id: 'duplicate-should-be-dropped' },
    ];
    const normalized = normalizeClarificationOptions(options);
    assert.deepEqual(normalized.map((o) => o.label), [
      'oim_jobs_others_view',
      'sales_rep_monthly_targets.rep_name',
    ]);
    assert.equal(normalized[0].value, 'oim_jobs_others_view');
    assert.equal(normalized[0].optionId, 'dimension:salesperson::oim_jobs_others_view::on_subject');

    assert.equal(clarificationOptionLabel('plain string'), 'plain string');
    assert.equal(clarificationOptionLabel({ label: 'Preferred label', table: 'ignored' }), 'Preferred label');
    assert.equal(clarificationOptionLabel({ option_id: 'only:id' }), 'only:id');
    assert.equal(clarificationOptionLabel({}), '');
    assert.deepEqual(normalizeClarificationOptions(null), []);
  });

  it('plan preview approve is the word approve, never [object Object]', () => {
    assert.equal(extractResumeAnswerText('plan_preview', { action: 'approve' }), 'approve');
    assert.equal(extractResumeAnswerText('plan_preview', { approved: true }), 'approve');
    assert.equal(extractResumeAnswerText('plan_approval', { action: 'approve', message: 'go' }), 'approve');
    assert.equal(extractResumeAnswerText('plan_preview', { action: 'edit', comment: 'filter 2024' }), 'filter 2024');
    assert.equal(asChatStreamMessage({ approved: true }, 'number of orders'), 'approve');
    assert.equal(asChatStreamMessage({ action: 'approve' }, 'fallback'), 'approve');
    assert.notEqual(asChatStreamMessage({ approved: true }, 'x'), '[object Object]');
    assert.equal(asChatStreamMessage(null, 'number of orders'), 'number of orders');
  });

  it('never emits [object Object] for object-shaped answers', () => {
    const chosen = { table: 'sales_rep_monthly_targets', column: '', option_id: 'x' };
    assert.equal(extractClarificationAnswerText({ answers: [{ answer: chosen }] }), 'sales_rep_monthly_targets');
    assert.equal(buildClarificationAnswerSummary({ answers: [{ answer: chosen }] }), 'sales_rep_monthly_targets');
    assert.equal(extractClarificationAnswerText({ choice: chosen }), 'sales_rep_monthly_targets');
    assert.equal(extractClarificationAnswerText({ answers: [{ answer: [chosen] }] }), 'sales_rep_monthly_targets');
  });

  it('returns empty string when nothing readable is present', () => {
    for (const value of [null, undefined, {}, { answers: [] }, { answers: [{ answer: '' }] }]) {
      assert.equal(extractClarificationAnswerText(value), '');
      assert.equal(buildClarificationAnswerSummary(value), '');
    }
  });
});

describe('chat message type helpers', () => {
  it('maps assistant-side labels onto bot', () => {
    assert.equal(normalizeChatMessageType('assistant'), 'bot');
    assert.equal(normalizeChatMessageType('AI'), 'bot');
    assert.equal(normalizeChatMessageType('bot'), 'bot');
    assert.equal(normalizeChatMessageType('user'), 'user');
  });

  it('detects interrupt and legacy clarification responses', () => {
    assert.equal(isInterruptAiResponse({ type: 'interrupt' }), true);
    assert.equal(isInterruptAiResponse({ type: 'clarification' }), true);
    assert.equal(isInterruptAiResponse({ type: 'text' }), false);
  });
});

describe('interruptCardMarkdown', () => {
  it('prefers markdown over a generic question header', () => {
    assert.equal(
      interruptCardMarkdown({
        type: 'plan_clarification',
        question: 'A few questions before I build your plan',
        markdown: '- Which jobs?\n- Revenue or bookings?',
      }),
      '- Which jobs?\n- Revenue or bookings?',
    );
  });

  it('falls back to structured questions when markdown is missing', () => {
    assert.equal(
      interruptCardMarkdown({
        type: 'plan_clarification',
        question: 'A few questions before I build your plan',
        questions: [
          { question_text: 'Which jobs?' },
          { question_text: 'Revenue or bookings?' },
        ],
      }),
      '1. Which jobs?\n\n2. Revenue or bookings?',
    );
  });

  it('returns empty for a stub persist with only the header', () => {
    assert.equal(
      interruptCardMarkdown({
        type: 'plan_clarification',
        question: 'A few questions before I build your plan',
      }),
      '',
    );
  });
});

describe('dropConsecutiveDuplicateUserMessages', () => {
  it('keeps one of two back-to-back ok replies and prefers interrupt metadata', () => {
    const out = dropConsecutiveDuplicateUserMessages([
      { id: 1, type: 'bot', content: 'questions', interruptType: 'plan_clarification' },
      { id: 2, type: 'user', content: 'ok', interruptReplyType: 'plan_clarification' },
      { id: 3, type: 'user', content: 'ok' },
      { id: 4, type: 'bot', content: "You're welcome!" },
    ]);
    assert.equal(out.length, 3);
    assert.equal(out[1].id, 2);
    assert.equal(out[1].interruptReplyType, 'plan_clarification');
  });

  it('does not drop the same text after a bot answer', () => {
    const out = dropConsecutiveDuplicateUserMessages([
      { id: 1, type: 'user', content: 'ok' },
      { id: 2, type: 'bot', content: 'done' },
      { id: 3, type: 'user', content: 'ok' },
    ]);
    assert.equal(out.length, 3);
  });

  it('treats Approved and approve as the same consecutive reply', () => {
    const out = dropConsecutiveDuplicateUserMessages([
      { id: 1, type: 'user', content: 'Approved', interruptReplyType: 'plan_preview' },
      { id: 2, type: 'user', content: 'approve' },
    ]);
    assert.equal(out.length, 1);
    assert.equal(out[0].id, 1);
  });
});

describe('dropOrphanControlReplies', () => {
  it('drops approve after the answer when Approved already answered the plan', () => {
    const out = dropOrphanControlReplies([
      { id: 1, type: 'bot', content: 'plan', interruptType: 'plan_preview' },
      { id: 2, type: 'user', content: 'Approved', interruptReplyType: 'plan_preview' },
      { id: 3, type: 'bot', content: 'table' },
      { id: 4, type: 'user', content: 'approve' },
    ]);
    assert.equal(out.length, 3);
    assert.equal(out[1].content, 'Approved');
    assert.equal(out[2].content, 'table');
  });

  it('keeps approve for a later plan interrupt', () => {
    const out = dropOrphanControlReplies([
      { id: 1, type: 'bot', content: 'plan1', interruptType: 'plan_preview' },
      { id: 2, type: 'user', content: 'Approved' },
      { id: 3, type: 'bot', content: 'answer1' },
      { id: 4, type: 'bot', content: 'plan2', interruptType: 'plan_preview' },
      { id: 5, type: 'user', content: 'approve' },
    ]);
    assert.equal(out.length, 5);
    assert.equal(sameUserReplyText('Approved', 'approve'), true);
  });
});

describe('isPlanControlUserReply', () => {
  it('hides typed plan approve bubbles and bare approve twins', () => {
    assert.equal(
      isPlanControlUserReply({ type: 'user', content: 'Approved', interruptReplyType: 'plan_preview' }),
      true,
    );
    assert.equal(isPlanControlUserReply({ type: 'user', content: 'approve' }), true);
    assert.equal(isPlanControlUserReply({ type: 'user', content: 'Approved' }), true);
  });

  it('keeps normal answers and clarification yes/skip', () => {
    assert.equal(isPlanControlUserReply({ type: 'user', content: 'top 10 jobs' }), false);
    assert.equal(isPlanControlUserReply({ type: 'user', content: 'yes' }), false);
    assert.equal(
      isPlanControlUserReply({ type: 'user', content: 'skip', interruptReplyType: 'plan_clarification' }),
      false,
    );
  });
});
