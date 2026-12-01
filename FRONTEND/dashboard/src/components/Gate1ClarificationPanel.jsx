import React, { useEffect, useMemo, useState } from 'react';
import {
  Check,
  CheckCheck,
  ChevronDown,
  ChevronUp,
  Loader2,
  Sparkles,
  ThumbsDown,
  XCircle,
} from 'lucide-react';
import {
  HITL_ACTIONS,
  buildHitlAnswerPayload,
  getHitlMetricContractGaps,
  isHitlAnswerValid,
  isNeedsBusinessReviewOptionId,
} from '../utils/kbPipelineApi';

const DOMAIN_LABELS = {
  relationship: 'Business relationship',
  identity: 'Business identity',
  metric: 'Metric',
  kpi: 'KPI',
  glossary: 'Business concept',
  business_rule: 'Business rule',
  semantic: 'Business definition',
};

export default function Gate1ClarificationPanel({
  questions = [],
  onSubmit,
  submitting = false,
  loading = false,
  error = null,
  gate = 'join_clarification',
  disabled = false,
}) {
  const isGate2 = gate === 'semantic_clarification';
  const [answers, setAnswers] = useState(() =>
    initAnswers(questions, { autoSelectRecommended: !isGate2 }),
  );

  const questionKey = useMemo(
    () => `${gate}|${questions.map((q) => q.question_id).join('|')}`,
    [questions, gate],
  );
  useEffect(() => {
    setAnswers(initAnswers(questions, { autoSelectRecommended: !isGate2 }));
  }, [questionKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const update = (questionId, patch) =>
    setAnswers((prev) =>
      prev.map((a) => (a.question_id === questionId ? { ...a, ...patch } : a)),
    );

  const applyBulk = (action) =>
    setAnswers((prev) =>
      prev.map((a) => {
        const q = questions.find((x) => x.question_id === a.question_id);
        const recommendedId =
          action === HITL_ACTIONS.CONFIRM_ALL
            ? resolveRecommendedOptionId(q)
            : undefined;
        return {
          ...a,
          action,
          mode: action,
          chosen_option_id: recommendedId,
          other_text: '',
          structured_value: null,
          structured_json: '',
          structured_error: null,
          rejected: [],
        };
      }),
    );

  const skipUnansweredCount = answers.filter((a) => {
    const q = questions.find((x) => x.question_id === a.question_id);
    return canSkipAsNeedsReview(q) && !isExplicitlyAnswered(a, q);
  }).length;

  const applySkipAllUnanswered = () =>
    setAnswers((prev) =>
      prev.map((a) => {
        const q = questions.find((x) => x.question_id === a.question_id);
        if (!canSkipAsNeedsReview(q) || isExplicitlyAnswered(a, q)) return a;
        return {
          ...a,
          action: HITL_ACTIONS.SELECT,
          mode: HITL_ACTIONS.SELECT,
          chosen_option_id: resolveSkipOptionId(q),
          other_text: '',
          structured_value: null,
          structured_json: '',
          structured_error: null,
          rejected: [],
        };
      }),
    );

  const allValid = answers.every((a) => {
    const q = questions.find((x) => x.question_id === a.question_id);
    return isGateAnswerComplete(a, q);
  });
  const answeredCount = answers.filter((a) => {
    const q = questions.find((x) => x.question_id === a.question_id);
    return isGateAnswerComplete(a, q);
  }).length;
  const remaining = questions.length - answeredCount;

  const handleSubmit = () => {
    if (!allValid || submitting || disabled) return;
    onSubmit?.(
      answers.map((a) => {
        const q = questions.find((x) => x.question_id === a.question_id);
        return buildHitlAnswerPayload(coerceGateAnswer(a, q), q);
      }),
    );
  };

  if (loading) {
    return (
      <div className="flex flex-col items-center justify-center py-20 gap-3 text-center px-8">
        <Loader2 className="w-6 h-6 text-[#8E51FF] animate-spin" />
        <p className="text-sm text-gray-300 font-medium">Loading clarification questions…</p>
        <p className="text-xs text-gray-500 max-w-sm">
          Preparing business decisions for this gate.
        </p>
      </div>
    );
  }

  if (!questions.length) {
    return (
      <div className="flex flex-col items-center justify-center py-20 gap-3 text-center px-8">
        <CheckCheck className="w-6 h-6 text-emerald-400" />
        <p className="text-sm text-gray-300 font-medium">No clarification questions</p>
        <p className="text-xs text-gray-500 max-w-sm">
          Nothing needs a business decision at this gate. Continue when the run advances,
          or close and watch progress.
        </p>
      </div>
    );
  }

  return (
    <div className="flex flex-col flex-1 min-h-0 bg-[#1a1b1e]">
      <div className="shrink-0 px-8 pt-8 pb-5">
        <div className="flex items-start justify-between gap-4">
          <div>
            <h2 className="text-lg font-semibold text-white">
              {isGate2 ? 'Metrics and definitions' : 'Business relationships'}
            </h2>
            <p className="text-sm text-gray-400 mt-1">
              {remaining > 0
                ? `${remaining} question${remaining === 1 ? '' : 's'} left to answer`
                : 'All questions answered — ready to submit'}
            </p>
          </div>

          <div className="flex items-center gap-1.5 pt-1 shrink-0">
            {questions.map((q, i) => {
              const ans = answers.find((a) => a.question_id === q.question_id);
              const done = isGateAnswerComplete(ans, q);
              return (
                <div
                  key={q.question_id}
                  title={`Q${i + 1}`}
                  className={`rounded-full transition-all duration-300 ${
                    done ? 'w-2.5 h-2.5 bg-[#8E51FF]' : 'w-2 h-2 bg-gray-200'
                  }`}
                />
              );
            })}
          </div>
        </div>

        {!isGate2 && questions.length > 1 && (
          <div className="flex items-center gap-2 mt-4">
            <span className="text-xs text-gray-400">Quick select:</span>
            <button
              type="button"
              disabled={submitting || disabled}
              onClick={() => applyBulk(HITL_ACTIONS.CONFIRM_ALL)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full text-xs font-medium bg-emerald-500/10 text-emerald-400 hover:bg-emerald-500/20 disabled:opacity-40 transition-colors border border-emerald-500/25"
            >
              <CheckCheck className="w-3.5 h-3.5" />
              Accept all recommendations
            </button>
            <button
              type="button"
              disabled={submitting || disabled}
              onClick={() => applyBulk(HITL_ACTIONS.REJECT_ALL)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full text-xs font-medium bg-[#1f2024] text-gray-600 hover:bg-white/10 disabled:opacity-40 transition-colors border border-white/10"
            >
              <XCircle className="w-3.5 h-3.5" />
              Mark all for review
            </button>
          </div>
        )}
      </div>

      <div className="flex-1 overflow-y-auto min-h-0 px-8 pb-4 space-y-6">
        {questions.map((q, idx) => {
          const ans = answers.find((a) => a.question_id === q.question_id);
          return (
            <QuestionCard
              key={q.question_id}
              index={idx + 1}
              total={questions.length}
              question={q}
              answer={ans}
              disabled={submitting || disabled}
              isGate2={isGate2}
              onChange={(patch) => update(q.question_id, patch)}
            />
          );
        })}
      </div>

      <div className="shrink-0 px-8 py-5 border-t border-white/10 bg-[#25262A] space-y-2.5">
        {error && (
          <p className="text-sm text-red-500 mb-1 bg-red-50 rounded-lg px-3 py-2">{error}</p>
        )}
        {skipUnansweredCount > 0 && (
          <button
            type="button"
            onClick={applySkipAllUnanswered}
            disabled={submitting || disabled}
            className="w-full flex items-center justify-center gap-2 px-5 py-2.5 rounded-xl border border-white/10 bg-[#1f2024] hover:bg-white/5 disabled:opacity-40 disabled:cursor-not-allowed text-gray-300 text-sm font-medium transition-colors"
          >
            <XCircle className="w-4 h-4 text-amber-400" />
            Skip all unanswered ({skipUnansweredCount})
          </button>
        )}
        <button
          type="button"
          onClick={handleSubmit}
          disabled={!allValid || submitting || disabled}
          className="w-full flex items-center justify-center gap-2 px-5 py-3 rounded-xl bg-[#8E51FF] hover:bg-[#7c3aed] disabled:opacity-40 disabled:cursor-not-allowed text-white text-sm font-semibold transition-colors shadow-sm"
        >
          {submitting ? (
            <Loader2 className="w-4 h-4 animate-spin" />
          ) : (
            <Check className="w-4 h-4" />
          )}
          {submitting
            ? 'Processing your answers…'
            : allValid
              ? 'Submit & continue'
              : `Answer ${remaining} more question${remaining === 1 ? '' : 's'} to continue`}
        </button>
      </div>
    </div>
  );
}

function QuestionCard({ index, total, question, answer, disabled, onChange, isGate2 }) {
  const [showMore, setShowMore] = useState(false);

  const domainLabel = DOMAIN_LABELS[question.domain] || 'Business definition';
  const options = question.options || [];
  const other = question.other || { enabled: true, label: 'Other', input_type: 'text', max_length: 1000 };
  const action = answer?.action || null;
  const metricGaps = getHitlMetricContractGaps(answer, question);
  const onlyReviewFallback = isOnlyReviewFallbackQuestion(question);
  const emptyMetricWritePath = isEmptyMetricWriteQuestion(question);
  const directWritePath = onlyReviewFallback || emptyMetricWritePath;
  const otherEnabled = other.enabled !== false;
  const skipOptionId = resolveSkipOptionId(question);
  const isSkipped = action === HITL_ACTIONS.SELECT
    && isNeedsBusinessReviewOptionId(answer?.chosen_option_id);
  const isBlankSkip = directWritePath && !action;
  // Visual “done” only after typed definition or explicit skip; blank still valid for submit.
  const isAnswered = directWritePath
    ? Boolean(action) && isGateAnswerComplete(answer, question)
    : (isHitlAnswerValid(answer, question) && metricGaps.length === 0);

  const questionText = question.question_text || 'Clarification required';
  const recommendationReason = question.recommendation_reason || null;
  const schemaRealityEntries = Object.entries(question.schema_reality || {});
  const hasContext = question.doc_claim || question.source_excerpt || schemaRealityEntries.length > 0;
  const [showContext, setShowContext] = useState(false);
  const definitionPlaceholder = usesMetricFormulaProvide(question)
    ? 'Write the corrected formula, e.g. COUNT(order_reviews.review_id)'
    : isGate2 && (question.domain === 'metric' || question.domain === 'kpi')
      ? 'Write the business definition or matching terms…'
      : 'Describe the correct business meaning…';
  const maxLen = other.max_length || 1000;
  const formulaText = getMetricFormulaDraft(answer);

  const setAction = (next, extra = {}) =>
    onChange({
      action: next,
      mode: next,
      chosen_option_id: undefined,
      other_text: '',
      structured_value: null,
      structured_json: '',
      structured_error: null,
      rejected: [],
      ...extra,
    });

  const handleDefinitionChange = (raw) => {
    const text = raw.slice(0, maxLen);
    if (!text.trim()) {
      setAction(null);
      return;
    }
    // Metric domain: wire as provide + corrected_formula_sql (not other/other_text).
    if (usesMetricFormulaProvide(question)) {
      setAction(HITL_ACTIONS.PROVIDE, {
        structured_value: { corrected_formula_sql: text },
      });
      return;
    }
    setAction(HITL_ACTIONS.OTHER, { other_text: text });
  };

  const handleSkip = () => {
    setAction(HITL_ACTIONS.SELECT, { chosen_option_id: skipOptionId });
  };

  const isRejecting = action === HITL_ACTIONS.REJECT;
  const isOther = action === HITL_ACTIONS.OTHER;
  const isProvidingFormula = action === HITL_ACTIONS.PROVIDE && Boolean(formulaText);

  return (
    <div className={`rounded-2xl border-2 transition-colors duration-200 bg-[#25262A] ${
      isAnswered ? 'border-[#8E51FF]/40' : 'border-white/10'
    }`}>
      <div className="px-6 pt-5 pb-4">
        <div className="flex items-start gap-3">
          <div className={`w-7 h-7 rounded-full shrink-0 flex items-center justify-center text-xs font-bold transition-all duration-300 mt-0.5 ${
            isAnswered
              ? 'bg-[#8E51FF] text-white scale-110'
              : 'bg-white/10 text-gray-500'
          }`}>
            {isAnswered ? <Check className="w-3.5 h-3.5" /> : index}
          </div>

          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 mb-1.5 flex-wrap">
              <span className="text-[11px] font-semibold text-[#8E51FF] uppercase tracking-wide">
                {domainLabel}
              </span>
              {total > 1 && (
                <span className="text-[11px] text-gray-400">{index} of {total}</span>
              )}
            </div>
            <p className="text-base font-medium text-white leading-snug">
              {questionText}
            </p>
            {recommendationReason && (
              <p className="text-xs text-gray-400 mt-2 leading-snug">
                {recommendationReason}
              </p>
            )}
          </div>
        </div>

        {hasContext && (
          <button
            type="button"
            onClick={() => setShowContext((v) => !v)}
            className="mt-3 ml-10 flex items-center gap-1 text-xs text-gray-400 hover:text-gray-600 transition-colors"
          >
            {showContext ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
            {showContext ? 'Hide context' : 'View context'}
          </button>
        )}

        {showContext && (
          <div className="mt-3 ml-10 space-y-2">
            {question.doc_claim && (
              <div className="rounded-lg bg-[#1f2024] px-3 py-2 text-xs text-gray-500 leading-relaxed border border-white/5">
                <span className="font-semibold text-gray-600">Background: </span>
                {question.doc_claim}
              </div>
            )}
            {question.source_excerpt && (
              <p className="text-xs text-gray-400 italic leading-relaxed border-l-2 border-white/10 pl-3 line-clamp-4">
                "{question.source_excerpt}"
              </p>
            )}
            {schemaRealityEntries.length > 0 && (
              <div className="rounded-lg bg-[#1f2024] px-3 py-2 border border-white/5">
                <p className="text-[10px] font-semibold text-gray-400 uppercase tracking-wide mb-1.5">Schema</p>
                {schemaRealityEntries.map(([k, v]) => (
                  <p key={k} className="text-xs text-gray-600 font-mono">
                    <span className="text-gray-400">{k}:</span>{' '}
                    {typeof v === 'object' ? JSON.stringify(v) : String(v)}
                  </p>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Direct-write metric path: textarea now, skip optional */}
      {directWritePath ? (
        <div className="px-6 pb-5 space-y-3">
          <textarea
            value={isSkipped ? '' : (formulaText || (isOther ? (answer?.other_text || '') : ''))}
            onChange={(e) => handleDefinitionChange(e.target.value)}
            disabled={disabled || isSkipped}
            rows={3}
            maxLength={maxLen}
            placeholder={definitionPlaceholder}
            className={`w-full px-3.5 py-3 text-sm rounded-xl border-2 text-gray-200 placeholder-gray-500 focus:outline-none resize-y transition-colors disabled:opacity-50 ${
              (isProvidingFormula || (isOther && String(answer?.other_text || '').trim()))
                ? 'border-[#8E51FF]/50 bg-[#1f2024]'
                : 'border-white/10 bg-[#1f2024] focus:border-[#8E51FF]/40'
            }`}
          />

          {isSkipped ? (
            <div className="flex items-center justify-between gap-3 px-3.5 py-2.5 rounded-xl bg-amber-500/10 border border-amber-500/25">
              <p className="text-sm text-amber-300">
                Skipped — kept unresolved for business review
              </p>
              <button
                type="button"
                disabled={disabled}
                onClick={() => setAction(null)}
                className="shrink-0 text-xs font-medium text-amber-200/80 hover:text-white transition-colors"
              >
                Undo
              </button>
            </div>
          ) : (
            <div className="flex items-center justify-between gap-3">
              <p className="text-[11px] text-gray-500">
                {isProvidingFormula
                  ? 'Formula ready — will submit as provide'
                  : isOther && String(answer?.other_text || '').trim()
                    ? 'Definition saved for this question'
                    : isBlankSkip
                      ? 'Blank → skipped on submit (kept unresolved)'
                      : 'Leave blank to skip, or write a corrected formula'}
              </p>
              <button
                type="button"
                disabled={disabled}
                onClick={handleSkip}
                className="shrink-0 inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg border border-white/10 bg-[#1f2024] text-xs font-medium text-gray-300 hover:text-white hover:border-white/20 transition-colors disabled:opacity-40"
              >
                Skip for now
              </button>
            </div>
          )}
        </div>
      ) : (
        <>
          {options.length > 0 && (
            <div className="px-6 pb-2 space-y-2">
              {options.map((opt) => {
                const isRec = opt.is_recommended || opt.option_id === question.recommended_option_id;
                const selected =
                  (action === HITL_ACTIONS.SELECT && answer?.chosen_option_id === opt.option_id)
                  || (action === HITL_ACTIONS.CONFIRM_ALL && (
                    answer?.chosen_option_id
                      ? answer.chosen_option_id === opt.option_id
                      : isRec
                  ));
                const label = opt.label || '';
                const optReason = opt.recommendation_reason || null;
                const valuePreview = opt.value != null
                  ? (typeof opt.value === 'string' ? opt.value : JSON.stringify(opt.value, null, 2))
                  : null;

                return (
                  <button
                    key={opt.option_id}
                    type="button"
                    disabled={disabled || action === HITL_ACTIONS.CONFIRM_ALL || action === HITL_ACTIONS.REJECT_ALL || isRejecting}
                    onClick={() => setAction(HITL_ACTIONS.SELECT, { chosen_option_id: opt.option_id })}
                    className={`w-full text-left flex items-start gap-3 px-4 py-3.5 rounded-xl border-2 transition-all duration-150 disabled:cursor-default group ${
                      selected
                        ? 'border-[#8E51FF] bg-[#8E51FF]/5 shadow-sm'
                        : isRec
                          ? 'border-emerald-500/30 bg-emerald-500/10 hover:border-emerald-500/50 hover:bg-emerald-500/15'
                          : 'border-white/5 hover:border-white/20 bg-[#25262A] hover:bg-[#1f2024]'
                    }`}
                  >
                    <div className={`w-5 h-5 rounded-full border-2 shrink-0 mt-0.5 flex items-center justify-center transition-all duration-150 ${
                      selected
                        ? 'border-[#8E51FF] bg-[#8E51FF]'
                        : 'border-gray-300 group-hover:border-gray-400'
                    }`}>
                      {selected && <Check className="w-3 h-3 text-white" />}
                    </div>

                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className={`text-sm font-medium leading-snug transition-colors ${
                          selected ? 'text-[#8E51FF]' : 'text-gray-100'
                        }`}>
                          {label}
                        </span>
                        {isRec && (
                          <span className="inline-flex items-center gap-1 text-[10px] font-semibold text-emerald-400 bg-emerald-500/15 px-2 py-0.5 rounded-full">
                            <Sparkles className="w-2.5 h-2.5" />
                            Recommended
                          </span>
                        )}
                      </div>
                      {isRec && optReason && (
                        <p className="mt-1 text-[11px] text-gray-400 leading-snug">{optReason}</p>
                      )}
                      {valuePreview && (
                        <pre className="mt-1.5 text-[11px] font-mono text-gray-400 whitespace-pre-wrap break-all max-h-20 overflow-y-auto">
                          {valuePreview}
                        </pre>
                      )}
                    </div>
                  </button>
                );
              })}
            </div>
          )}

          {options.length === 0 && otherEnabled && !isOther && !isRejecting && (
            <div className="px-6 pb-3">
              <p className="text-xs text-gray-400 mb-2 leading-snug">
                No choices were provided for this question. Add a business answer below.
              </p>
              <button
                type="button"
                disabled={disabled}
                onClick={() => setAction(HITL_ACTIONS.OTHER)}
                className="w-full text-left flex items-start gap-3 px-4 py-3.5 rounded-xl border-2 border-white/10 hover:border-[#8E51FF]/40 bg-[#1f2024] transition-all"
              >
                <div className="w-5 h-5 rounded-full border-2 border-gray-400 shrink-0 mt-0.5" />
                <span className="text-sm font-medium text-gray-100">
                  {other.label || 'Other'}
                </span>
              </button>
            </div>
          )}

          {action === HITL_ACTIONS.CONFIRM_ALL && (
            <div className="mx-6 mb-4 flex items-center gap-2 px-4 py-3 bg-emerald-500/10 border border-emerald-500/25 rounded-xl text-sm text-emerald-400">
              <CheckCheck className="w-4 h-4 shrink-0" />
              Recommendation accepted
            </div>
          )}
          {action === HITL_ACTIONS.REJECT_ALL && (
            <div className="mx-6 mb-4 flex items-center gap-2 px-4 py-3 bg-amber-500/10 border border-amber-500/25 rounded-xl text-sm text-amber-300">
              <XCircle className="w-4 h-4 shrink-0" />
              Marked for review — analysis not enabled yet
            </div>
          )}
          {isRejecting && (
            <div className="mx-6 mb-4 flex items-center gap-2 px-4 py-3 bg-amber-500/10 border border-amber-500/25 rounded-xl text-sm text-amber-300">
              <ThumbsDown className="w-4 h-4 shrink-0" />
              Needs review — do not enable this analysis yet
            </div>
          )}

          {isOther && (
            <div className="px-6 pb-4">
              {other.input_type === 'textarea' ? (
                <textarea
                  autoFocus
                  value={answer?.other_text || ''}
                  onChange={(e) => onChange({ other_text: e.target.value.slice(0, maxLen) })}
                  disabled={disabled}
                  rows={3}
                  maxLength={maxLen}
                  placeholder={definitionPlaceholder}
                  className="w-full px-3 py-2.5 text-sm rounded-xl border-2 border-white/10 text-gray-200 placeholder-gray-400 focus:outline-none focus:border-[#8E51FF]/50 resize-y disabled:opacity-50"
                />
              ) : (
                <input
                  autoFocus
                  type="text"
                  value={answer?.other_text || ''}
                  onChange={(e) => onChange({ other_text: e.target.value.slice(0, maxLen) })}
                  disabled={disabled}
                  maxLength={maxLen}
                  placeholder={definitionPlaceholder}
                  className="w-full px-3 py-2.5 text-sm rounded-xl border-2 border-white/10 text-gray-200 placeholder-gray-400 focus:outline-none focus:border-[#8E51FF]/50 disabled:opacity-50"
                />
              )}
            </div>
          )}

          <div className="px-6 pb-5">
            {!showMore && (
              <div className="flex items-center gap-3 flex-wrap pt-1">
                {!isRejecting && (
                  <button
                    type="button"
                    disabled={disabled}
                    onClick={() => setAction(HITL_ACTIONS.REJECT)}
                    className="text-xs text-gray-400 hover:text-amber-400 transition-colors flex items-center gap-1"
                  >
                    <ThumbsDown className="w-3 h-3" />
                    Needs review
                  </button>
                )}
                {isRejecting && (
                  <button
                    type="button"
                    disabled={disabled}
                    onClick={() => setAction(null)}
                    className="text-xs text-gray-400 hover:text-gray-600 transition-colors"
                  >
                    ← Back to options
                  </button>
                )}

                {otherEnabled && (
                  <button
                    type="button"
                    onClick={() => setShowMore((v) => !v)}
                    className="ml-auto text-xs text-gray-400 hover:text-gray-600 transition-colors flex items-center gap-1"
                  >
                    More options
                    <ChevronDown className="w-3 h-3" />
                  </button>
                )}
              </div>
            )}

            {showMore && (
              <div className="pt-2 border-t border-white/5 space-y-2">
                <div className="flex items-center justify-between mb-1">
                  <span className="text-[11px] font-semibold text-gray-400 uppercase tracking-wide">More options</span>
                  <button
                    type="button"
                    onClick={() => setShowMore(false)}
                    className="text-xs text-gray-400 hover:text-gray-600 transition-colors flex items-center gap-1"
                  >
                    <ChevronUp className="w-3 h-3" />
                    Hide
                  </button>
                </div>

                <div className="flex flex-wrap gap-2">
                  {!isGate2 && options.length > 1 && (
                    <>
                      <MoreBtn
                        active={action === HITL_ACTIONS.CONFIRM_ALL}
                        disabled={disabled}
                        onClick={() => {
                          setAction(HITL_ACTIONS.CONFIRM_ALL, {
                            chosen_option_id: resolveRecommendedOptionId(question),
                          });
                          setShowMore(false);
                        }}
                        icon={<CheckCheck className="w-3.5 h-3.5" />}
                        label="Accept recommendation"
                        tone="emerald"
                      />
                      <MoreBtn
                        active={action === HITL_ACTIONS.REJECT_ALL}
                        disabled={disabled}
                        onClick={() => { setAction(HITL_ACTIONS.REJECT_ALL); setShowMore(false); }}
                        icon={<XCircle className="w-3.5 h-3.5" />}
                        label="Needs review"
                        tone="amber"
                      />
                    </>
                  )}
                  <MoreBtn
                    active={isRejecting}
                    disabled={disabled}
                    onClick={() => { setAction(HITL_ACTIONS.REJECT); setShowMore(false); }}
                    icon={<ThumbsDown className="w-3.5 h-3.5" />}
                    label="Needs review"
                    tone="amber"
                  />
                  {other.enabled !== false && (
                    <MoreBtn
                      active={isOther}
                      disabled={disabled}
                      onClick={() => { setAction(HITL_ACTIONS.OTHER); setShowMore(false); }}
                      label={other.label || 'Other'}
                      tone="gray"
                    />
                  )}
                  {(action !== null) && (
                    <MoreBtn
                      active={false}
                      disabled={disabled}
                      onClick={() => {
                        onChange({
                          action: null,
                          mode: null,
                          chosen_option_id: undefined,
                          other_text: '',
                          structured_value: null,
                          structured_json: '',
                          structured_error: null,
                          rejected: [],
                        });
                        setShowMore(false);
                      }}
                      label="Clear answer"
                      tone="gray"
                    />
                  )}
                </div>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}

function isOnlyReviewFallbackQuestion(question) {
  const options = question?.options || [];
  const hasChoice = options.some((o) => !isNeedsBusinessReviewOptionId(o.option_id));
  const hasReview = options.some((o) => isNeedsBusinessReviewOptionId(o.option_id));
  return !hasChoice && hasReview;
}

function isMetricDomainQuestion(question) {
  const domain = String(question?.domain || '').toLowerCase();
  return domain === 'metric' || domain === 'kpi';
}

/** Metric formula correction → provide + structured_value.corrected_formula_sql */
function usesMetricFormulaProvide(question) {
  if (!isMetricDomainQuestion(question)) return false;
  const contract = question?.input_contract || {};
  return Boolean(contract.allow_structured_value)
    || contract.schema_name === 'MetricFormulaInput'
    || isOnlyReviewFallbackQuestion(question)
    || isEmptyMetricWriteQuestion(question);
}

function getMetricFormulaDraft(answer) {
  if (answer?.action === HITL_ACTIONS.PROVIDE) {
    return String(answer?.structured_value?.corrected_formula_sql || '');
  }
  return '';
}

function isEmptyMetricWriteQuestion(question) {
  const options = question?.options || [];
  const contract = question?.input_contract || {};
  return isMetricDomainQuestion(question)
    && options.length === 0
    && contract.allow_other !== false;
}

function canSkipAsNeedsReview(question) {
  return (question?.options || []).some((o) => isNeedsBusinessReviewOptionId(o.option_id))
    || isEmptyMetricWriteQuestion(question);
}

function resolveSkipOptionId(question) {
  return (question?.options || []).find((o) => isNeedsBusinessReviewOptionId(o.option_id))?.option_id
    || 'needs_business_review';
}

/** True when user already picked a real answer (definition / option / skip / reject). */
function isExplicitlyAnswered(answer, question) {
  if (!answer?.action) return false;
  if (answer.action === HITL_ACTIONS.OTHER) {
    return Boolean(String(answer.other_text || '').trim());
  }
  if (answer.action === HITL_ACTIONS.SELECT || answer.action === HITL_ACTIONS.ACCEPT_RECOMMENDATION) {
    return Boolean(answer.chosen_option_id);
  }
  if (answer.action === HITL_ACTIONS.REJECT
    || answer.action === HITL_ACTIONS.CONFIRM_ALL
    || answer.action === HITL_ACTIONS.REJECT_ALL
    || answer.action === HITL_ACTIONS.FLAG_WRONG) {
    return true;
  }
  if (answer.action === HITL_ACTIONS.PROVIDE) {
    if (String(answer?.structured_value?.corrected_formula_sql || '').trim()) return true;
    return isHitlAnswerValid(answer, question);
  }
  return false;
}

/** Blank direct-write metric questions count as skip (needs_business_review). */
function coerceGateAnswer(answer, question) {
  if (!(isOnlyReviewFallbackQuestion(question) || isEmptyMetricWriteQuestion(question))) {
    // Safety: metric other_text → provide formula patch
    if (usesMetricFormulaProvide(question)
      && answer?.action === HITL_ACTIONS.OTHER
      && String(answer.other_text || '').trim()) {
      return {
        ...answer,
        action: HITL_ACTIONS.PROVIDE,
        mode: HITL_ACTIONS.PROVIDE,
        other_text: '',
        structured_value: {
          corrected_formula_sql: String(answer.other_text).trim(),
        },
      };
    }
    return answer;
  }

  if (answer?.action === HITL_ACTIONS.PROVIDE
    && String(answer?.structured_value?.corrected_formula_sql || '').trim()) {
    return answer;
  }

  // Legacy/safety: other_text on metric → provide
  if (answer?.action === HITL_ACTIONS.OTHER && String(answer.other_text || '').trim()) {
    if (usesMetricFormulaProvide(question)) {
      return {
        ...answer,
        action: HITL_ACTIONS.PROVIDE,
        mode: HITL_ACTIONS.PROVIDE,
        other_text: '',
        structured_value: {
          corrected_formula_sql: String(answer.other_text).trim(),
        },
      };
    }
    return answer;
  }

  if (answer?.action === HITL_ACTIONS.SELECT
    && isNeedsBusinessReviewOptionId(answer.chosen_option_id)) {
    return answer;
  }

  // Blank or cleared → skip / keep unresolved
  if (!answer?.action
    || answer.action === HITL_ACTIONS.OTHER
    || (answer.action === HITL_ACTIONS.SELECT && !answer.chosen_option_id)
    || (answer.action === HITL_ACTIONS.PROVIDE
      && !String(answer?.structured_value?.corrected_formula_sql || '').trim())) {
    return {
      ...answer,
      action: HITL_ACTIONS.SELECT,
      mode: HITL_ACTIONS.SELECT,
      chosen_option_id: resolveSkipOptionId(question),
      other_text: '',
      structured_value: null,
      structured_json: '',
      structured_error: null,
      rejected: [],
    };
  }
  return answer;
}

function isGateAnswerComplete(answer, question) {
  if (isOnlyReviewFallbackQuestion(question) || isEmptyMetricWriteQuestion(question)) {
    // Blank left as-is → submit will send needs_business_review
    if (!answer?.action) return true;
    if (answer.action === HITL_ACTIONS.PROVIDE) {
      return Boolean(String(answer?.structured_value?.corrected_formula_sql || '').trim());
    }
    if (answer.action === HITL_ACTIONS.OTHER) {
      return Boolean(String(answer.other_text || '').trim());
    }
  }
  return isHitlAnswerValid(answer, question)
    && getHitlMetricContractGaps(answer, question).length === 0;
}

function MoreBtn({ active, disabled, onClick, icon, label, tone }) {
  const tones = {
    emerald: active ? 'bg-emerald-900/40 text-emerald-300 border-emerald-700' : 'bg-[#25262A] text-emerald-400 border-emerald-800 hover:bg-[#1f2024]',
    amber: active ? 'bg-amber-900/40 text-amber-300 border-amber-700' : 'bg-[#25262A] text-amber-400 border-amber-800 hover:bg-[#1f2024]',
    gray: active ? 'bg-white/10 text-gray-100 border-white/20' : 'bg-[#25262A] text-gray-400 border-white/10 hover:bg-[#1f2024]',
  };
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-xs font-medium transition-colors disabled:opacity-40 ${tones[tone] || tones.gray}`}
    >
      {icon}
      {label}
    </button>
  );
}

function resolveRecommendedOptionId(question) {
  if (!question) return undefined;
  const fromId = question.recommended_option_id;
  if (fromId && (question.options || []).some((o) => o.option_id === fromId)) {
    return fromId;
  }
  return (question.options || []).find((o) => o.is_recommended)?.option_id;
}

function initAnswers(questions, { autoSelectRecommended = true } = {}) {
  return (questions || []).map((q) => {
    if (!autoSelectRecommended) return emptyAnswer(q.question_id);
    const recommended = resolveRecommendedOptionId(q);
    if (recommended) {
      return emptyAnswer(q.question_id, {
        action: HITL_ACTIONS.SELECT,
        mode: HITL_ACTIONS.SELECT,
        chosen_option_id: recommended,
      });
    }
    return emptyAnswer(q.question_id);
  });
}

function emptyAnswer(questionId, extra = {}) {
  return {
    question_id: questionId,
    action: null,
    mode: null,
    chosen_option_id: undefined,
    other_text: '',
    structured_value: null,
    structured_json: '',
    structured_error: null,
    rejected: [],
    ...extra,
  };
}
