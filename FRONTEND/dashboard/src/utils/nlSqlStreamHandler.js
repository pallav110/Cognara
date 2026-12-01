/**
 * SSE Stream Handler for the NL-to-SQL pipeline.
 *
 * Handles the full event catalogue per the backend API spec:
 *   intent analysis → planning → grounding → KB execution → SQL gen/validation → answer
 *
 * Terminal events:
 *   - final_answer  detected by is_final=true OR step_type="final_answer" (no top-level `type`)
 *   - clarification_request  no `complete` follows — caller stops the loader
 *   - complete  marks stream end after final_answer
 */

import { getTimezoneHeaders } from './timezoneHeaders';
import { getToken } from './tokenManager';
import {
  enrichHttpError,
  formatApiErrorDetail,
  parseMavenRestriction,
} from './apiErrorUtils';

const DEFAULT_TIMEOUT_MS = 180_000;

/**
 * Stream an NL-to-SQL query.
 *
 * @param {string}   url       - Full URL to the nl-sql/stream endpoint.
 * @param {object|FormData} body - JSON payload for /new-nl-sql/stream, or FormData for /chat/stream.
 * @param {object}   callbacks - Event callbacks (all optional).
 * @param {object}  [options]  - { timeoutMs, signal }.
 *
 * Callbacks:
 *   onThinking(node, message, packet)
 *   onReasoningStart(node, step, packet)
 *   onReasoningToken(node, step, content, packet)      — covers all *_reasoning_token variants
 *   onToken(content, packet)
 *   onNodeComplete(node, packet)
 *   onPlanReady(steps, totalSteps, packet)
 *   onStepStart(stepId, description, packet)
 *   onStepComplete(stepId, resultSummary, packet)
 *   onValidationDecision(verdict, issues, packet)
 *   onInsightsStart(packet)
 *   onInsightsToken(content, packet)
 *   onMiniExplainerComplete(intent, route, packet)     — meta/conversational replies (e.g. intent="learning")
 *   onFinalAnswer(payload, packet)                     — ⚠️ primary result carrier (charts + text)
 *   onClarification(question, options, packet)         — legacy clarification_request event
 *   onInterruptRequest(interruptType, payload, packet) — new interrupt_request (clarification | plan_approval)
 *   onComplexityClassified(isComplex, reasoning, packet)
 *   onPlanMaxRevisions(packet)                         — plan_max_revisions_reached
 *   onPlanGenerationError(packet)                      — plan_generation_error
 *   onSession(packet)                                  — /chat/stream first frame
 *   onAnswerBlock(packet)                              — typed text | citation | analytical
 *   onRouteDecision(packet)                            — which sources were picked
 *   onComplete(packet)
 *   onError(error)                                     — error.status carries HTTP status code
 */
export function buildChatStreamForm({
  message,
  connectionId,
  groupId,
  sessionId,
  sessionName,
  detailLevel = null,
  priorAnswer = null,
  priorChunkIds = null,
  userMessage = null,
} = {}) {
  const form = new FormData();
  form.append('message', message == null ? '' : String(message));
  if (sessionId != null && String(sessionId).trim() !== '') {
    form.append('session_id', String(sessionId));
  }
  if (sessionName) form.append('session_name', String(sessionName));
  if (groupId != null && String(groupId).trim() !== '') {
    form.append('group_id', String(groupId));
  } else if (connectionId != null && String(connectionId).trim() !== '') {
    form.append('connection_id', String(connectionId));
  }
  if (detailLevel != null && String(detailLevel).trim() !== '') {
    form.append('detail_level', String(detailLevel).trim());
  }
  if (priorAnswer != null && String(priorAnswer).trim() !== '') {
    form.append('prior_answer', String(priorAnswer).trim());
  }
  if (Array.isArray(priorChunkIds) && priorChunkIds.length > 0) {
    form.append(
      'prior_chunk_ids',
      JSON.stringify(priorChunkIds.map((id) => String(id)).filter(Boolean)),
    );
  }
  if (userMessage != null && String(userMessage).trim() !== '') {
    form.append('user_message', String(userMessage).trim());
  }
  return form;
}

export async function streamNlSql(url, body, callbacks = {}, options = {}) {
  const {
    onThinking,
    onReasoningStart,
    onReasoningToken,
    onToken,
    onNodeComplete,
    onPlanReady,
    onStepStart,
    onStepComplete,
    onValidationDecision,
    onGroundingComplete,
    onInsightsStart,
    onInsightsToken,
    onMiniExplainerComplete,
    onFinalAnswer,
    onClarification,
    onInterruptRequest,
    onComplexityClassified,
    onPlanMaxRevisions,
    onPlanGenerationError,
    onComplete,
    onError,
    onSession,
    onAnswerBlock,
    onRouteDecision,
  } = callbacks;

  const { timeoutMs = DEFAULT_TIMEOUT_MS, signal: externalSignal } = options;

  // Reset inter-event cache so a prior run's plan data can't bleed into this stream
  streamNlSql._lastPlanData = null;

  const token = getToken();
  if (!token) {
    const err = new Error('No authentication token found. Please log in again.');
    onError?.(err);
    return;
  }

  const controller = new AbortController();
  let timeoutId = setTimeout(() => controller.abort(), timeoutMs);

  // Forward any external abort signal (e.g. from a "Stop" button)
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort();
    } else {
      externalSignal.addEventListener('abort', () => controller.abort(), { once: true });
    }
  }

  try {
    const isForm = typeof FormData !== 'undefined' && body instanceof FormData;
    const response = await fetch(url, {
      method: 'POST',
      headers: {
        ...(isForm ? {} : { 'Content-Type': 'application/json' }),
        'Authorization': `Bearer ${token}`,
        'Accept': 'text/event-stream',
        ...getTimezoneHeaders(),
      },
      body: isForm ? body : JSON.stringify(body),
      signal: controller.signal,
    });

    if (!response.ok) {
      const status = response.status;
      let errorBody = null;
      let detail = `Server error (${status})`;
      try {
        errorBody = await response.json();
        const maven = parseMavenRestriction({
          status,
          body: errorBody,
          error_code: errorBody?.error_code,
          message: errorBody?.message,
        });
        if (maven) {
          detail = maven.message;
        } else {
          detail = formatApiErrorDetail(
            errorBody?.message ?? errorBody?.detail ?? errorBody?.error,
            detail,
          );
        }
      } catch { /* ignore parse errors */ }
      const err = new Error(detail);
      enrichHttpError(err, { status, body: errorBody });
      throw err;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    // eslint-disable-next-line no-constant-condition
    while (true) {
      const { done, value } = await reader.read();

      // Reset timeout on each received chunk
      clearTimeout(timeoutId);
      if (!done) timeoutId = setTimeout(() => controller.abort(), timeoutMs);

      if (done) break;

      buffer += decoder.decode(value, { stream: true });

      // SSE lines are separated by '\n'; a message ends with '\n\n'.
      // We split on every '\n' and keep the incomplete tail in the buffer.
      const lines = buffer.split('\n');
      buffer = lines.pop() ?? '';

      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith(':')) continue;   // empty / comment
        if (!line.startsWith('data: ')) continue;

        const dataStr = line.slice(6);
        let packet;
        try {
          packet = JSON.parse(dataStr);
        } catch (parseErr) {
          console.warn('[nlSqlStream] Could not parse SSE data:', dataStr, parseErr);
          continue;
        }

        // Maven off-hours / restricted payload inside SSE data
        const maven = parseMavenRestriction(packet);
        if (maven) {
          const err = Object.assign(new Error(maven.message), {
            status: 423,
            error_code: maven.error_code,
            body: packet,
            noRetry: true,
          });
          onError?.(err);
          return;
        }

        // ⚠️ final_answer: new endpoint sends type:"final_answer"; old sends is_final:true or step_type:"final_answer".
        if (packet.type === 'final_answer' || packet.is_final === true || packet.step_type === 'final_answer') {
          onFinalAnswer?.(packet.payload ?? packet, packet);
          continue;
        }

        switch (packet.type) {
          case 'session':
            onSession?.(packet);
            break;

          case 'answer_block':
            onAnswerBlock?.(packet);
            break;

          case 'route_decision':
            onRouteDecision?.(packet);
            break;

          case 'upload_queued':
            break;

          // ── Thinking / reasoning ──────────────────────────────────────────
          case 'thinking':
            onThinking?.(packet.node, packet.message, packet);
            break;

          case 'reasoning_start':
            onReasoningStart?.(packet.node, packet.step, packet);
            break;

          // All *_reasoning_token variants normalised to a single callback.
          case 'reasoning_token':
          case 'intent_reasoning_token':
          case 'planner_reasoning_token':
          case 'step_reasoning_token':
            onReasoningToken?.(packet.node ?? packet.step_id, packet.step ?? packet.type, packet.content, packet);
            break;

          // ── Answer tokens ─────────────────────────────────────────────────
          case 'token':
            onToken?.(packet.content, packet);
            break;

          // ── Pipeline node lifecycle ───────────────────────────────────────
          case 'node_complete':
            onNodeComplete?.(packet.node, packet);
            break;

          // ── Planning ─────────────────────────────────────────────────────
          case 'plan_ready':
            onPlanReady?.(packet.steps, packet.total_steps, packet);
            break;

          // ── Step execution ────────────────────────────────────────────────
          case 'step_start':
            onStepStart?.(packet.step_id, packet.description, packet);
            break;

          case 'step_complete':
            onStepComplete?.(packet.step_id, packet.result_summary, packet);
            break;

          // ── SQL validation ────────────────────────────────────────────────
          case 'validation_start':
            // No specific callback needed — callers can use onThinking for visual feedback.
            break;

          case 'validation_decision':
            onValidationDecision?.(packet.verdict, packet.critical_issues, packet);
            break;

          // ── Table grounding ───────────────────────────────────────────────
          case 'grounding_start':
          case 'reflection_start':
          case 'reflection_decision':
            break;

          case 'grounding_complete':
            onGroundingComplete?.(packet);
            break;

          // ── Insights ──────────────────────────────────────────────────────
          case 'insights_start':
            onInsightsStart?.(packet);
            break;

          case 'insights_token':
            onInsightsToken?.(packet.content, packet);
            break;

          // ── Mini explainer (meta/conversational + learning replies) ───────
          // Confirmation text streams via `token` events; this event carries the
          // classified intent (e.g. "learning") and route once the reply ends.
          case 'mini_explainer_start':
            break;

          case 'mini_explainer_complete':
            onMiniExplainerComplete?.(packet.intent, packet.route, packet);
            break;

          // ── Clarification (legacy) ────────────────────────────────────────
          case 'clarification_request':
            onClarification?.(packet.question, packet.options, packet);
            break;

          // ── Plan ready for approval (fires before interrupt_request) ─────
          case 'plan_ready_for_approval':
            // Cache plan data so interrupt_request can merge it in if its own payload is empty
            streamNlSql._lastPlanData = {
              plan_markdown:        packet.plan_markdown        ?? '',
              steps_summary:        packet.steps_summary        ?? [],
              plan_changes_summary: packet.plan_changes_summary ?? [],
              revision_count:       packet.revision_count       ?? 0,
              max_revisions:        packet.max_revisions        ?? 3,
            };
            break;

          // ── Interrupt (new planner agent flow) ────────────────────────────
          case 'interrupt_request': {
            const rawPayload = packet.payload ?? {};
            const cachedPlan = streamNlSql._lastPlanData ?? {};
            streamNlSql._lastPlanData = null;
            // Merge: rawPayload wins on every field; fall back to cachedPlan only for fields
            // that are missing or empty in rawPayload (e.g. plan_markdown sent as "").
            const mergedPayload = {
              ...rawPayload,
              plan_markdown:        rawPayload.plan_markdown        || cachedPlan.plan_markdown        || '',
              steps_summary:        rawPayload.steps_summary?.length        ? rawPayload.steps_summary        : (cachedPlan.steps_summary        ?? []),
              plan_changes_summary: rawPayload.plan_changes_summary?.length ? rawPayload.plan_changes_summary : (cachedPlan.plan_changes_summary ?? []),
              revision_count:       rawPayload.revision_count       ?? cachedPlan.revision_count       ?? 0,
              max_revisions:        rawPayload.max_revisions         ?? cachedPlan.max_revisions         ?? 3,
            };
            console.log('[nlSqlStream] interrupt_request received', { interrupt_type: packet.interrupt_type, plan_markdown_len: mergedPayload.plan_markdown?.length });
            onInterruptRequest?.(packet.interrupt_type, mergedPayload, packet);
            break;
          }

          case 'plan_clarification': {
            onInterruptRequest?.(
              'plan_clarification',
              packet.payload ?? packet,
              packet,
            );
            break;
          }

          // ── Complexity classification (optional UI badge) ─────────────────
          case 'complexity_classified':
            onComplexityClassified?.(packet.is_complex, packet.reasoning, packet);
            break;

          // ── Plan edge cases ───────────────────────────────────────────────
          case 'plan_max_revisions_reached':
            onPlanMaxRevisions?.(packet);
            break;

          case 'plan_generation_error':
            onPlanGenerationError?.(packet);
            break;

          // ── Stream end ────────────────────────────────────────────────────
          case 'complete':
            onComplete?.(packet);
            break;

          default:
            // Unknown event types silently ignored for forward-compatibility.
            break;
        }
      }
    }
  } catch (error) {
    clearTimeout(timeoutId);
    if (error.name === 'AbortError') {
      if (!externalSignal?.aborted) {
        onError?.(new Error('Request timed out. Please try again.'));
      }
    } else {
      console.error('[nlSqlStream] Stream error:', error);
      onError?.(error);
    }
    return;
  }

  clearTimeout(timeoutId);
}
