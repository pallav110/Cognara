/**
 * Unified SSE Stream Handler for AI-powered features.
 * Routes exclusively on step_type per the AgentStep spec.
 * NEVER inspect response_type for primary routing decisions.
 */
import { getTimezoneHeaders } from './timezoneHeaders';

const DEFAULT_STREAM_TIMEOUT_MS = 180_000;

/**
 * Handle AI streaming POST requests with real-time feedback.
 * All routing is done via step_type only.
 */
export async function handleAIStream(url, requestBody, token, onStep, onFinal, onError, options = {}) {
  const {
    timeoutMs = DEFAULT_STREAM_TIMEOUT_MS,
    totalTimeoutMs = timeoutMs,
    signal: externalSignal,
    // legacy
    onThought,
    onFollowup,
    // new step_type-based callbacks
    onPipelinePhase,
    onThoughtToken,
    onDirectAnswer,
    onStatus,
    onClarification,
  } = options;

  // Create an internal AbortController for timeout, merge with any external signal
  const controller = new AbortController();
  let timeoutId = setTimeout(() => controller.abort(), timeoutMs);
  const totalTimeoutId = setTimeout(() => controller.abort(), totalTimeoutMs);

  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort();
    } else {
      externalSignal.addEventListener('abort', () => controller.abort(), { once: true });
    }
  }

  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`,
        'Accept': 'text/event-stream',
        ...getTimezoneHeaders(),
      },
      body: JSON.stringify(requestBody),
      signal: controller.signal,
    });

    if (!response.ok) {
      let errorDetail = `HTTP error! status: ${response.status}`;
      try {
        const errorBody = await response.json();
        errorDetail = errorBody.detail || errorBody.message || errorBody.error || errorDetail;
      } catch { }
      throw new Error(errorDetail);
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    // Cached responses replay events with a `type` field instead of `step_type`.
    // Track phase context so streamed tokens can be attributed and accordions transition correctly.
    let cachedLastPhase = null;
    let cachedReasoningPhase = null;

    while (true) {
      const { done, value } = await reader.read();

      clearTimeout(timeoutId);
      if (!done) {
        timeoutId = setTimeout(() => controller.abort(), timeoutMs);
      }

      if (done) break;

      buffer += decoder.decode(value, { stream: true });

      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        if (!line.trim() || line.startsWith(':')) continue;

        if (line.startsWith('data: ')) {
          const dataStr = line.slice(6);

          try {
            const packet = JSON.parse(dataStr);

            // Interrupt / final events can arrive with or without step_type.
            // Handle them first so dashboard/report streams don't hang on
            // interrupt_request that would otherwise fall into the default branch.
            if (packet?.type === 'interrupt_request' || packet?.type === 'plan_clarification') {
              if (onClarification) onClarification(packet);
              continue;
            }
            if (packet?.type === 'final' || packet?.type === 'final_answer') {
              if (onFinal && (packet.payload || packet.content)) {
                onFinal(packet.payload || packet, packet);
              }
              continue;
            }

            // Primary routing is via step_type (AgentStep spec).
            // Legacy compatibility: some endpoints only send { is_final, payload } without step_type.
            const stepType = packet.step_type;

            // Legacy: if a packet is marked final, treat payload as the final answer.
            if ((stepType === undefined || stepType === null) && packet?.is_final === true) {
              if (onFinal && packet.payload) onFinal(packet.payload, packet);
              continue;
            }

            // Cached-response format: `type`-based events without `step_type`.
            // Translate to the same callbacks the live stream uses.
            if ((stepType === undefined || stepType === null) && packet?.type) {
              switch (packet.type) {
                case 'thinking':
                case 'step_start': {
                  const phase = packet.phase;
                  if (!phase) break;
                  if (cachedLastPhase && cachedLastPhase !== phase) {
                    if (onPipelinePhase) onPipelinePhase({ phase: cachedLastPhase, status: 'done' });
                  }
                  cachedLastPhase = phase;
                  const detail = packet.message ?? packet.description ?? packet.title ?? null;
                  if (onPipelinePhase) onPipelinePhase({ phase, status: 'running', detail });
                  if (onStep && detail) onStep(detail, packet.step ?? packet.step_id);
                  break;
                }
                case 'step_complete': {
                  // step_complete carries no phase; keep current accordion open with updated detail
                  // and let the next phase transition (or final_answer) close it.
                  const phase = packet.phase ?? cachedLastPhase;
                  const detail = packet.result_summary ?? packet.title ?? null;
                  if (phase && onPipelinePhase) {
                    onPipelinePhase({ phase, status: 'running', detail });
                  }
                  if (onStep && detail) onStep(detail, packet.step_id);
                  break;
                }
                case 'reasoning_start': {
                  const phase = packet.phase ?? packet.step ?? cachedLastPhase;
                  if (phase && cachedLastPhase && cachedLastPhase !== phase) {
                    if (onPipelinePhase) onPipelinePhase({ phase: cachedLastPhase, status: 'done' });
                  }
                  cachedReasoningPhase = phase;
                  if (phase) cachedLastPhase = phase;
                  break;
                }
                case 'token': {
                  const phase = cachedReasoningPhase ?? cachedLastPhase;
                  const content = packet.content;
                  if (!content) break;
                  if (phase && onThoughtToken) onThoughtToken({ phase, content });
                  if (onThought) onThought(content);
                  break;
                }
                case 'reasoning_complete': {
                  const phase = cachedReasoningPhase ?? packet.phase ?? cachedLastPhase;
                  if (phase && onPipelinePhase) onPipelinePhase({ phase, status: 'done' });
                  cachedReasoningPhase = null;
                  break;
                }
                case 'interrupt_request':
                  if (onClarification) onClarification(packet);
                  break;
                case 'final':
                  if (onFinal && packet.payload) onFinal(packet.payload, packet);
                  break;
                case 'alert_response':
                  if (onFinal) {
                    onFinal({
                      response_type: 'alert_response',
                      content: packet.message,
                      status: packet.status,
                      session_id: packet.session_id,
                    }, packet);
                  }
                  break;
                case 'interrupt_request':
                  if (onClarification) onClarification(packet);
                  break;
                case 'complete':
                  // Stream sentinel — EOF handles cleanup.
                  break;
                default:
                  break;
              }
              continue;
            }

            // step_type === null means a legacy internal tick — ignore entirely.
            if (stepType !== null && stepType !== undefined) {
              switch (stepType) {

                case 'pipeline_phase': {
                  // Your backend puts user-facing progress in `message` while `detail` is often null.
                  // Older UIs expect `detail`, and ChatInterface's pipeline accordion uses `detail`.
                  const normalizedDetail = packet.detail ?? packet.message ?? null;
                  const phasePacket = normalizedDetail !== packet.detail
                    ? { ...packet, detail: normalizedDetail }
                    : packet;

                  if (onPipelinePhase) onPipelinePhase(phasePacket);
                  // backward compat: older components (ReportAIChat, DashboardAIChat) use onStep
                  if (onStep && phasePacket.detail) onStep(phasePacket.detail, packet.step);
                  break;
                }

                case 'thought_token':
                  if (onThoughtToken) onThoughtToken(packet);
                  // backward compat
                  if (onThought && packet.content) onThought(packet.content);
                  break;

                case 'final_answer':
                case 'final':
                  if (onFinal && packet.payload) onFinal(packet.payload, packet);
                  break;

                case 'direct_answer':
                  if (onDirectAnswer) {
                    onDirectAnswer(packet);
                  } else if (onFinal) {
                    // backward compat: treat as final answer
                    onFinal(packet.payload || { content: packet.content, response_type: 'answer' }, packet);
                  }
                  break;

                case 'status':
                  if (onStatus) onStatus(packet);
                  break;

                case 'clarification_request':
                  if (onClarification) onClarification(packet);
                  break;

                case 'followup': {
                  const suggs = packet.payload?.suggestions ?? [];
                  if (onFollowup && Array.isArray(suggs)) onFollowup(suggs);
                  break;
                }

                default:
                  break;
              }
            }
          } catch (parseError) {
            console.error('Failed to parse SSE data:', parseError, dataStr);
          }
        }
      }
    }
  } catch (error) {
    if (error.name === 'AbortError') {
      const timeoutError = new Error('AI request timed out. Please try again.');
      if (onError) onError(timeoutError);
    } else {
      console.error('SSE Stream error:', error);
      if (onError) onError(error);
    }
  } finally {
    clearTimeout(timeoutId);
    clearTimeout(totalTimeoutId);
  }
}

/**
 * Simplified wrapper for AI streaming with automatic token retrieval.
 */
export async function streamAIRequest(url, requestBody, callbacks, options = {}) {
  const { getToken } = await import('./tokenManager');
  const token = getToken();

  if (!token) {
    const error = new Error('No authentication token found');
    if (callbacks.onError) callbacks.onError(error);
    throw error;
  }

  return handleAIStream(
    url,
    requestBody,
    token,
    callbacks.onStep,
    callbacks.onFinal,
    callbacks.onError,
    {
      ...options,
      onThought: callbacks.onThought,
      onFollowup: callbacks.onFollowup,
      onPipelinePhase: callbacks.onPipelinePhase,
      onThoughtToken: callbacks.onThoughtToken,
      onDirectAnswer: callbacks.onDirectAnswer,
      onStatus: callbacks.onStatus,
      onClarification: callbacks.onClarification,
    },
  );
}

/**
 * Create a streaming endpoint URL from a base endpoint.
 */
export function getStreamingEndpoint(endpoint) {
  if (endpoint.endsWith('/stream')) return endpoint;
  return `${endpoint}/stream`;
}
