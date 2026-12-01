import React from 'react';

// Matches FeedbackResolveConflictRequest.rule_text max_length on the backend.
const RULE_TEXT_MAX = 2000;

function asObject(value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) return value;
  if (typeof value === 'string' && value.trim().startsWith('{')) {
    try {
      const parsed = JSON.parse(value);
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
    } catch {
      return null;
    }
  }
  return null;
}

function positiveInt(value) {
  const n = Number(value);
  return Number.isInteger(n) && n > 0 ? n : null;
}

/**
 * FastAPI submit_feedback 409 body is { detail: { code, draft_id, new_rule, existing } }.
 * Resolve-conflict also uses 409 with a *string* detail — that must not open this picker.
 */
export function conflictDetailFromError(error) {
  const status = Number(error?.status ?? error?.originalStatus);
  if (status !== 409) return null;

  const data = asObject(error?.data);
  const raw = asObject(data?.detail) || (data?.code === 'feedback_conflict' ? data : null);
  if (!raw || raw.code !== 'feedback_conflict') return null;

  const draftId = positiveInt(raw.draft_id);
  if (draftId == null) return null;

  const existing = (Array.isArray(raw.existing) ? raw.existing : [])
    .map((item) => {
      const feedback_id = positiveInt(item?.feedback_id);
      if (feedback_id == null) return null;
      const rule_text = String(item?.rule_text || '').trim();
      if (!rule_text) return null;
      return {
        feedback_id,
        rule_text,
        source_question: String(item?.source_question || '').trim(),
        score: item?.score,
      };
    })
    .filter(Boolean);

  return {
    code: 'feedback_conflict',
    draft_id: draftId,
    new_rule: String(raw.new_rule || ''),
    existing,
  };
}

export function buildResolveConflictBody({ choice, existingId, replacement }) {
  if (choice === 'keep_existing') {
    const existing_feedback_id = positiveInt(existingId);
    if (existing_feedback_id == null) return null;
    return { choice, existing_feedback_id };
  }
  if (choice === 'use_new') return { choice };
  if (choice === 'replace_with_text') {
    const rule_text = String(replacement || '').trim();
    if (!rule_text || rule_text.length > RULE_TEXT_MAX) return null;
    return { choice, rule_text };
  }
  return null;
}

/**
 * Shared conflict picker for chat (dark) and Help Train (light).
 * Every choice stays pending — admin reviews before anything goes live.
 */
export default function FeedbackConflictPicker({
  detail,
  choice,
  onChoice,
  existingId,
  onExistingId,
  replacement,
  onReplacement,
  submitting,
  onConfirm,
  onCancel,
  dark = false,
}) {
  const existing = Array.isArray(detail?.existing) ? detail.existing : [];
  const newRule = typeof detail?.new_rule === 'string' ? detail.new_rule : '';
  const replacementText = String(replacement || '');
  const replacementOk =
    Boolean(replacementText.trim()) && replacementText.trim().length <= RULE_TEXT_MAX;

  const canConfirm =
    (choice === 'keep_existing' && positiveInt(existingId) != null) ||
    (choice === 'use_new' && Boolean(newRule.trim())) ||
    (choice === 'replace_with_text' && replacementOk);

  const shell = dark
    ? {
        title: 'text-sm font-semibold text-white mb-2',
        helper: 'text-xs text-gray-400 mb-3',
        list: 'max-h-[320px] overflow-y-auto space-y-2 mb-4',
        card: (selected) =>
          `w-full text-left rounded-md border p-3 transition-colors ${
            selected
              ? 'border-[#8E51FF] bg-[#2a1f3d]'
              : 'border-[#383838] bg-[#15161A] hover:border-[#555]'
          }`,
        label: 'text-[10px] font-semibold uppercase tracking-wide text-[#a78bfa] mb-1',
        muted: 'text-xs text-gray-500 mb-1',
        body: 'text-sm text-gray-200 whitespace-pre-wrap break-words',
        textarea:
          'mt-2 w-full border border-[#383838] rounded-md p-2 text-sm text-gray-200 bg-[#1f2024] resize-y min-h-[72px] focus:outline-none focus:ring-1 focus:ring-[#8E51FF] placeholder:text-gray-500',
        hint: 'text-[11px] text-gray-500 mt-1',
        cancel:
          'px-3 py-1.5 text-xs rounded-md border border-[#383838] text-gray-300 hover:bg-[#2d2f34] disabled:opacity-50',
        confirm:
          'px-3 py-1.5 text-xs rounded-md bg-[#8E51FF] text-white hover:bg-[#7c3aed] disabled:opacity-50',
      }
    : {
        title: 'text-sm font-semibold text-gray-800 mb-2',
        helper: 'text-xs text-gray-500 mb-3',
        list: 'max-h-[320px] overflow-y-auto space-y-2 mb-4',
        card: (selected) =>
          `w-full text-left rounded-md border p-3 transition-colors ${
            selected
              ? 'border-blue-500 bg-blue-50'
              : 'border-gray-200 bg-white hover:border-gray-300'
          }`,
        label: 'text-[10px] font-semibold uppercase tracking-wide text-blue-600 mb-1',
        muted: 'text-xs text-gray-500 mb-1',
        body: 'text-sm text-gray-800 whitespace-pre-wrap break-words',
        textarea:
          'mt-2 w-full border border-gray-300 rounded-md p-2 text-sm text-gray-800 resize-y min-h-[72px] focus:outline-none focus:ring-1 focus:ring-blue-500',
        hint: 'text-[11px] text-gray-500 mt-1',
        cancel:
          'px-3 py-1.5 text-xs rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50',
        confirm:
          'px-3 py-1.5 text-xs rounded-md bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50',
      };

  return (
    <div>
      <h3 className={shell.title}>Similar feedback already exists</h3>
      <p className={shell.helper}>
        Pick an existing rule, keep yours, or write a new one. Admin reviews every choice before it goes live.
      </p>

      <div className={shell.list}>
        {existing.map((item) => {
          const id = item.feedback_id;
          const selected = choice === 'keep_existing' && Number(existingId) === id;
          return (
            <button
              key={id}
              type="button"
              disabled={submitting}
              onClick={() => {
                onChoice('keep_existing');
                onExistingId(id);
              }}
              className={shell.card(selected)}
            >
              <div className={shell.label}>Existing approved rule</div>
              {item.source_question ? (
                <div className={shell.muted}>{item.source_question}</div>
              ) : null}
              <div className={shell.body}>{item.rule_text}</div>
            </button>
          );
        })}

        <button
          type="button"
          disabled={submitting}
          onClick={() => onChoice('use_new')}
          className={shell.card(choice === 'use_new')}
        >
          <div className={shell.label}>Your new rule</div>
          <div className={shell.body}>{newRule || '—'}</div>
        </button>

        <div
          role="button"
          tabIndex={0}
          onClick={() => onChoice('replace_with_text')}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              onChoice('replace_with_text');
            }
          }}
          className={shell.card(choice === 'replace_with_text')}
        >
          <div className={shell.label}>Write a different rule</div>
          {choice === 'replace_with_text' && (
            <>
              <textarea
                className={shell.textarea}
                placeholder="WHEN … DO … / DO NOT …"
                value={replacementText}
                maxLength={RULE_TEXT_MAX}
                onChange={(e) => onReplacement(e.target.value)}
                onClick={(e) => e.stopPropagation()}
                disabled={submitting}
              />
              <div className={shell.hint}>
                {replacementText.trim().length}/{RULE_TEXT_MAX}
              </div>
            </>
          )}
        </div>
      </div>

      <div className="flex justify-end gap-2">
        <button type="button" onClick={onCancel} disabled={submitting} className={shell.cancel}>
          Cancel
        </button>
        <button
          type="button"
          onClick={onConfirm}
          disabled={submitting || !canConfirm}
          className={shell.confirm}
        >
          {submitting ? 'Sending...' : 'Send for admin review'}
        </button>
      </div>
    </div>
  );
}
