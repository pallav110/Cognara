/**
 * NL-SQL debug sidepanel helpers.
 * Heavy LangSmith fetch only when user opens Debug — never on the stream path.
 */

export const isNlSqlDebugMode = () =>
  String(import.meta.env.VITE_NLSQL_DEBUG_MODE || '').toLowerCase() === 'true';

/**
 * Pull debug ids from a final_answer / complete SSE packet + payload.
 */
export function extractDebugTraceIds(payload, packet) {
  const fromPacket = packet && typeof packet === 'object' ? packet : {};
  const fromPayload = payload && typeof payload === 'object' ? payload : {};
  const langsmithRunId = String(
    fromPacket.langsmith_run_id
      ?? fromPayload.langsmith_run_id
      ?? '',
  ).trim() || null;
  const rawMessageId =
    fromPacket.message_id
    ?? fromPayload.message_id
    ?? null;
  const messageId =
    rawMessageId == null || rawMessageId === ''
      ? null
      : (Number.isFinite(Number(rawMessageId)) ? Number(rawMessageId) : String(rawMessageId));
  return { langsmithRunId, messageId };
}

/**
 * @param {{ runId?: string|null, messageId?: string|number|null, connectionId?: string|number|null }} args
 */
export async function fetchNlSqlDebugTrace({ runId, messageId, connectionId } = {}) {
  const { authenticatedFetchJson } = await import('./authenticatedFetch');
  const { API_BASE_URL } = await import('../config/api');

  const rid = String(runId || '').trim();
  const mid = messageId != null && messageId !== '' ? String(messageId) : '';

  if (rid) {
    const qs = connectionId != null && connectionId !== ''
      ? `?connection_id=${encodeURIComponent(String(connectionId))}`
      : '';
    return authenticatedFetchJson(`${API_BASE_URL}/new-nl-sql/debug-trace/${encodeURIComponent(rid)}${qs}`);
  }

  if (mid) {
    return authenticatedFetchJson(
      `${API_BASE_URL}/new-nl-sql/debug-trace/by-message/${encodeURIComponent(mid)}`,
    );
  }

  throw new Error('Missing langsmith_run_id and message_id for debug trace');
}
