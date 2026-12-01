const PLACEHOLDER_RE = /^(none|null|n\/a|na|-)$/i;

export function isPlaceholderClarificationText(value) {
  if (value == null) return true;
  const s = String(value).trim();
  return s === '' || PLACEHOLDER_RE.test(s);
}

export function sanitizeClarificationQuestions(questions) {
  if (!Array.isArray(questions)) return [];
  return questions
    .map((q) => {
      if (typeof q === 'string') return q.trim();
      if (q && typeof q === 'object') {
        return String(q.question_text ?? q.question ?? q.text ?? '').trim();
      }
      return '';
    })
    .filter((q) => !isPlaceholderClarificationText(q));
}

export function stripPlaceholderClarificationMarkdown(markdown) {
  if (!markdown || typeof markdown !== 'string') return '';
  const cleaned = markdown
    .split('\n')
    .filter((line) => {
      const bullet = line.trim().replace(/^[-*]\s+/, '');
      return !isPlaceholderClarificationText(bullet);
    })
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
  return cleaned;
}

const GENERIC_INTERRUPT_HEADERS = /^(a few questions before i build your plan\.?|i need a bit more information to continue\.?|here'?s my query plan:?)$/i;

/**
 * Body copy for a plan_clarification / plan_preview card.
 * Prefers markdown, then structured questions, then a non-generic question string.
 */
export function interruptCardMarkdown(payload) {
  if (!payload || typeof payload !== 'object') return '';
  const fromMd = stripPlaceholderClarificationMarkdown(
    String(payload.markdown || payload.plan_markdown || ''),
  );
  if (fromMd) return fromMd;

  const questions = sanitizeClarificationQuestions(
    Array.isArray(payload.questions) && payload.questions.length
      ? payload.questions
      : payload.clarification_questions,
  );
  if (questions.length === 1) return questions[0];
  if (questions.length > 1) {
    return questions.map((q, i) => `${i + 1}. ${q}`).join('\n\n');
  }

  const q = String(payload.question || '').trim();
  if (q && !isPlaceholderClarificationText(q) && !GENERIC_INTERRUPT_HEADERS.test(q)) {
    return q;
  }
  return '';
}

export function mergeClarificationPayload(payload, fallback = null) {
  const rawQuestions = Array.isArray(payload?.clarification_questions) && payload.clarification_questions.length > 0
    ? payload.clarification_questions
    : fallback?.clarification_questions;
  let questions = sanitizeClarificationQuestions(rawQuestions);
  const questionText = String(payload?.question || fallback?.question || '').trim();
  // Phase4 / grounding interrupts send a single `question` string, not clarification_questions[].
  if (questions.length === 0 && !isPlaceholderClarificationText(questionText)) {
    questions = [questionText];
  }
  const markdown = stripPlaceholderClarificationMarkdown(
    payload?.markdown || payload?.plan_markdown || fallback?.markdown || fallback?.plan_markdown || ''
  );
  return {
    ...(fallback || {}),
    ...(payload || {}),
    question: questionText || payload?.question || fallback?.question,
    clarification_questions: questions,
    markdown,
    has_real_questions: questions.length > 0,
  };
}

const RESUME_TEXT_KEYS = ['message', 'correction', 'choice', 'answer', 'comment', 'value'];

const OPTION_LABEL_KEYS = ['label', 'text', 'title', 'name', 'choice', 'question_text'];

/**
 * Readable text for one clarification option. Options arrive either as plain
 * strings or as binding objects (commitment_choice sends
 * `{ table, column, bind, slot_id, option_id }`).
 * @returns {string} empty when the option carries no readable text
 */
export function clarificationOptionLabel(option) {
  if (option == null) return '';
  if (typeof option === 'string' || typeof option === 'number') return String(option).trim();
  if (typeof option !== 'object') return '';

  for (const key of OPTION_LABEL_KEYS) {
    const value = option[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  if (typeof option.value === 'string' && option.value.trim()) return option.value.trim();

  const table = String(option.table ?? '').trim();
  const column = String(option.column ?? '').trim();
  if (table && column) return `${table}.${column}`;
  if (table) return table;
  if (column) return column;

  const id = option.option_id ?? option.id;
  return typeof id === 'string' ? id.trim() : '';
}

/**
 * Deduplicated, renderable options. `value` is what gets sent back as the
 * answer; `optionId` is kept for callers that need the raw binding id.
 * @returns {{ label: string, value: string, optionId: string | null }[]}
 */
export function normalizeClarificationOptions(options) {
  if (!Array.isArray(options)) return [];
  const seen = new Set();
  const normalized = [];
  for (const option of options) {
    const label = clarificationOptionLabel(option);
    if (!label || seen.has(label)) continue;
    seen.add(label);
    const rawId = option && typeof option === 'object' ? option.option_id ?? option.id : null;
    normalized.push({
      label,
      value: label,
      optionId: typeof rawId === 'string' && rawId.trim() ? rawId.trim() : null,
    });
  }
  return normalized;
}

const answerToText = (answer) => {
  const raw = Array.isArray(answer?.answer)
    ? answer.answer.map(clarificationOptionLabel).filter(Boolean).join(', ')
    : (answer?.answer ?? answer?.value ?? '');
  if (raw !== null && typeof raw === 'object') return clarificationOptionLabel(raw);
  return String(raw ?? '').trim();
};

/** Plain answer strings from a `{ answers: [...] }` resume value, blanks dropped. */
export function flattenClarificationAnswers(resumeValue) {
  const answers = Array.isArray(resumeValue?.answers) ? resumeValue.answers : [];
  return answers.map(answerToText).filter(Boolean);
}

/**
 * Plain text the backend can resume on. Works for every clarification shape,
 * including free-text (fill-in-the-blank) payloads that carry no question_id.
 * @returns {string} empty when nothing readable is present
 */
export function extractClarificationAnswerText(resumeValue) {
  if (resumeValue == null) return '';
  if (typeof resumeValue === 'string') return resumeValue.trim();

  const fromAnswers = flattenClarificationAnswers(resumeValue);
  if (fromAnswers.length > 0) return fromAnswers.join('. ');

  for (const key of RESUME_TEXT_KEYS) {
    const value = resumeValue[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
    if (Array.isArray(value) && value.length > 0) {
      const joined = value.map(clarificationOptionLabel).filter(Boolean).join(', ');
      if (joined) return joined;
    }
    if (value !== null && typeof value === 'object') {
      const label = clarificationOptionLabel(value);
      if (label) return label;
    }
  }
  return '';
}

/**
 * Chat-bubble copy for a submitted clarification. Multi-question answers keep
 * their question text as a label; single answers show just the answer.
 * @returns {string} empty when nothing readable is present
 */
export function buildClarificationAnswerSummary(resumeValue) {
  if (typeof resumeValue === 'string') return resumeValue.trim();

  const answers = Array.isArray(resumeValue?.answers) ? resumeValue.answers : [];
  const labelled = answers
    .map((a) => {
      const text = answerToText(a);
      if (!text) return '';
      const label = String(a?.question_text ?? '').trim();
      return label ? `${label}\n${text}` : text;
    })
    .filter(Boolean);

  if (labelled.length > 1) return labelled.join('\n\n');
  if (labelled.length === 1) return answerToText(answers[0]) || labelled[0];

  return extractClarificationAnswerText(resumeValue);
}

export function isSkipInterruptReply(content) {
  return String(content ?? '').trim().toLowerCase() === 'skip';
}

/**
 * Plain-text resume for /chat/stream `message` (multipart string, not JSON).
 * Never returns "[object Object]".
 */
export function extractResumeAnswerText(interruptType, resumeValue) {
  if (resumeValue == null) return '';
  if (typeof resumeValue === 'string' || typeof resumeValue === 'number' || typeof resumeValue === 'boolean') {
    return String(resumeValue).trim();
  }
  if (typeof resumeValue !== 'object') return '';

  if (resumeValue.action === 'approve' || resumeValue.approved === true) {
    return 'approve';
  }

  if (Array.isArray(resumeValue.answers)) {
    const answerText = extractClarificationAnswerText(resumeValue);
    if (answerText) return answerText;
  }
  if (interruptType === 'plan_clarification') {
    const text = resumeValue.message || resumeValue.correction;
    return typeof text === 'string' ? text.trim() : '';
  }
  if (interruptType === 'plan_approval' || interruptType === 'plan_preview') {
    if (resumeValue.action === 'approve' || resumeValue.approved === true) {
      return 'approve';
    }
    const comment = resumeValue.comment || resumeValue.message || resumeValue.correction;
    return typeof comment === 'string' && comment.trim() ? comment.trim() : 'edit';
  }
  if (
    interruptType === 'conflict_detected'
    || interruptType === 'stale_hint'
    || interruptType === 'intent_clarification'
  ) {
    const choice = resumeValue.choice;
    if (typeof choice === 'string' || typeof choice === 'number') return String(choice);
    return extractClarificationAnswerText(resumeValue);
  }
  return extractClarificationAnswerText(resumeValue);
}

/** Form field for /chat/stream. Objects must never become "[object Object]". */
export function asChatStreamMessage(resumeAnswer, fallback) {
  if (resumeAnswer == null) return fallback;
  if (typeof resumeAnswer === 'string') return resumeAnswer;
  if (typeof resumeAnswer === 'number' || typeof resumeAnswer === 'boolean') {
    return String(resumeAnswer);
  }
  const text = extractResumeAnswerText(null, resumeAnswer);
  if (text && text !== '[object Object]') return text;
  try {
    const encoded = JSON.stringify(resumeAnswer);
    return encoded && encoded !== '{}' ? encoded : fallback;
  } catch {
    return fallback;
  }
}

export function normalizeChatMessageType(type) {
  const raw = String(type || '').trim().toLowerCase();
  if (raw === 'assistant' || raw === 'ai' || raw === 'agent' || raw === 'bot') return 'bot';
  return raw || 'user';
}

function userReplyRichness(msg) {
  let score = 0;
  if (msg?.interruptReplyType || msg?.interrupt_type) score += 2;
  if (msg?.plannerAnswers != null || msg?.planner_answers != null) score += 1;
  return score;
}

const USER_REPLY_ALIASES = {
  approve: '__approve__',
  approved: '__approve__',
  yes: '__approve__',
  skip: '__skip__',
};

const PLAN_INTERRUPT_TYPES = new Set(['plan_preview', 'plan_approval', 'plan_clarification']);

/** Same key for "Approved" (UI bubble) and "approve" (stream persist). */
export function normalizeUserReplyKey(text) {
  const raw = String(text || '').trim();
  if (!raw) return '';
  return USER_REPLY_ALIASES[raw.toLowerCase()] || raw;
}

export function sameUserReplyText(a, b) {
  const left = normalizeUserReplyKey(a);
  const right = normalizeUserReplyKey(b);
  return Boolean(left) && left === right;
}

/**
 * Drop a user bubble that repeats one already shown, even when an answer
 * sits between them.
 *
 * The document-answer path wrote the user row twice: once from the chat UI
 * and once from the backend's persist_user_turn. The two rows are not
 * adjacent -- the assistant's answer lands between them -- so
 * `dropConsecutiveDuplicateUserMessages` could not see them as a pair and
 * the reader saw their own question twice.
 *
 * The rule: a user bubble whose text matches the most recent user bubble
 * seen is a duplicate. An answer in between does not make it a new
 * question, because the reader typed it once.
 *
 * The richer row wins, so an interrupt reply that carries planner answers
 * is not replaced by a bare copy.
 */
export function dropDuplicateUserMessages(messages = []) {
  const out = [];
  let lastUserIndex = -1;
  let lastUserContent = '';
  for (const msg of messages) {
    const type = normalizeChatMessageType(msg?.type);
    const content = String(msg?.content || '').trim();
    if (type !== 'user') {
      out.push(msg);
      continue;
    }
    if (
      lastUserIndex >= 0
      && content
      && content === lastUserContent
      && !msg?.interruptType
      && !msg?.interruptReplyType
    ) {
      // The same question again. Keep whichever row carries more context.
      const previous = out[lastUserIndex];
      if (userReplyRichness(msg) > userReplyRichness(previous)) {
        out[lastUserIndex] = msg;
      }
      continue;
    }
    out.push(msg);
    lastUserIndex = out.length - 1;
    lastUserContent = content;
  }
  return out;
}

/**
 * Interrupt resume is written by the chat UI and again by persist_user_turn.
 * Collapse back-to-back user bubbles with the same text; keep the richer row.
 */
export function dropConsecutiveDuplicateUserMessages(messages = []) {
  const out = [];
  for (const msg of messages) {
    const prev = out[out.length - 1];
    const content = String(msg?.content || '').trim();
    const prevContent = String(prev?.content || '').trim();
    const sameUserTwin = (
      prev
      && normalizeChatMessageType(msg?.type) === 'user'
      && normalizeChatMessageType(prev?.type) === 'user'
      && sameUserReplyText(content, prevContent)
    );
    if (sameUserTwin) {
      if (userReplyRichness(msg) > userReplyRichness(prev)) {
        out[out.length - 1] = msg;
      }
      continue;
    }
    out.push(msg);
  }
  return out;
}

/**
 * Stream persist_user("approve") lands AFTER the bot answer. UI already showed
 * "Approved" as the interrupt reply. Drop the orphan control token unless a
 * new plan interrupt sits between the two.
 */
export function dropOrphanControlReplies(messages = []) {
  const out = [];
  let lastControlKey = null;
  let interruptSinceControl = false;
  for (const msg of messages) {
    const type = normalizeChatMessageType(msg?.type);
    if (type === 'bot' && PLAN_INTERRUPT_TYPES.has(String(msg?.interruptType || ''))) {
      interruptSinceControl = true;
      out.push(msg);
      continue;
    }
    if (type === 'user') {
      const key = normalizeUserReplyKey(String(msg?.content || '').trim());
      const isControl = key === '__approve__' || key === '__skip__';
      if (isControl && lastControlKey === key && !interruptSinceControl) {
        continue;
      }
      if (isControl) {
        lastControlKey = key;
        interruptSinceControl = false;
      }
    }
    out.push(msg);
  }
  return out;
}

const PLAN_REPLY_TYPES = new Set(['plan_preview', 'plan_approval']);

/**
 * True when a user bubble is only the plan control token (approve / Approved / skip).
 * Badge on the Query Plan card already shows status — bubble is noise after answer.
 */
export function isPlanControlUserReply(msg) {
  if (!msg || normalizeChatMessageType(msg.type) !== 'user') return false;
  const raw = String(msg.content || '').trim();
  if (!raw) return false;
  const replyType = String(msg.interruptReplyType || msg.interrupt_type || '').trim();
  if (PLAN_REPLY_TYPES.has(replyType)) {
    const key = normalizeUserReplyKey(raw);
    return key === '__approve__' || key === '__skip__';
  }
  // Untyped stream twin of plan approve — exact tokens only (not "yes"/clarification).
  const lower = raw.toLowerCase();
  return lower === 'approve' || lower === 'approved';
}

export function isInterruptAiResponse(aiResponse) {
  return aiResponse?.type === 'interrupt' || aiResponse?.type === 'clarification';
}

export function isClientOptimisticMessageId(id) {
  if (id == null) return true;
  const s = String(id);
  if (/^(user_|bot_|err_|temp_)/.test(s)) return true;
  const n = Number(s);
  return !Number.isInteger(n) || n <= 0;
}

export function pickPersistedMessageId(result) {
  const raw = result?.id ?? result?.message_id ?? result?.message?.id;
  const n = Number(raw);
  return Number.isInteger(n) && n > 0 ? n : null;
}
