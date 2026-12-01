/**
 * Structure sync status helpers — governed KB + JEV Luna only.
 * Shared by SQL + Mongo connection UI (structure sync — not KB embeddings).
 *
 * Readiness signals (from GET /connections/{id}/metakb/status):
 *   governed_kb_ready   — KB published  → KB chat
 *   jev_structure_ready — JEV snapshot  → JEV Luna / pre-publish fallback
 *
 * Fields intentionally ignored:
 *   initial_sync_status, sync_active, sync_pending,
 *   safe_error_*, latest_run, metakb_structure_ready, completed_generation
 */

export const METAKB_USER_STATES = {
  UNSUPPORTED: 'unsupported',
  DISABLED: 'disabled',
  LOADING: 'loading',
  SYNCING: 'syncing',
  READY: 'ready',
  FAILED: 'failed',
  IDLE: 'idle',
};

/**
 * True when either readiness signal is set — structure is available for chat.
 * @param {object|null|undefined} status
 * @returns {boolean}
 */
export function isStructureChatReady(status) {
  if (!status) return false;
  return !!(status.governed_kb_ready || status.jev_structure_ready);
}

/**
 * Map status response → user-facing state.
 *
 * Ready:   governed_kb_ready OR jev_structure_ready
 * Syncing: jev_snapshot_status is in a compiling/pending state
 * Failed:  jev_snapshot_status === 'failed'
 * Idle:    neither ready nor actively compiling
 */
export function resolveMetaKBUserState(status) {
  if (!status) return METAKB_USER_STATES.LOADING;
  if (status.enabled === false) return METAKB_USER_STATES.DISABLED;
  if (status.supported === false) return METAKB_USER_STATES.UNSUPPORTED;

  // Ready takes priority — at least one source is available for chat
  if (isStructureChatReady(status)) {
    return METAKB_USER_STATES.READY;
  }

  const jevStatus = String(status.jev_snapshot_status || '').toLowerCase();

  // JEV snapshot explicitly failed
  if (jevStatus === 'failed') {
    return METAKB_USER_STATES.FAILED;
  }

  // JEV snapshot is actively building
  if (
    jevStatus === 'compiling'
    || jevStatus === 'pending'
    || jevStatus === 'running'
    || jevStatus === 'queued'
  ) {
    return METAKB_USER_STATES.SYNCING;
  }

  return METAKB_USER_STATES.IDLE;
}

/**
 * Returns the user-facing label for the state chip.
 *
 * When ready, the label reflects the active chat source
 * (governed KB vs JEV Luna) via chat_structure_source.
 *
 * @param {string} userState  One of METAKB_USER_STATES
 * @param {object} status     Raw API status object (used for chat_structure_source)
 * @param {{ isMongo?: boolean }} opts
 */
export function getMetaKBStateLabel(userState, status, { isMongo = false } = {}) {
  switch (userState) {
    case METAKB_USER_STATES.READY: {
      const source = String(status?.chat_structure_source || '').toLowerCase();
      if (source === 'kb_chat') return 'KB chat ready';
      if (source === 'jev_luna') return 'JEV structure ready';
      // Fallback when source is not yet populated
      if (status?.governed_kb_ready) return 'KB chat ready';
      return 'JEV structure ready';
    }
    case METAKB_USER_STATES.SYNCING:
      return isMongo ? 'Indexing collections…' : 'Syncing structure…';
    case METAKB_USER_STATES.FAILED:
      return 'Structure sync failed';
    case METAKB_USER_STATES.DISABLED:
      return 'Structure sync disabled';
    case METAKB_USER_STATES.UNSUPPORTED:
      return 'Structure sync not supported';
    case METAKB_USER_STATES.LOADING:
      return 'Checking structure sync…';
    default:
      return 'Structure not synced yet';
  }
}

/**
 * Hint text for the structure sync card.
 * Prefers the API-provided structure_note; falls back to hardcoded copy.
 *
 * @param {{ status?: object, isMongo?: boolean, userState?: string }} opts
 */
export function getStructureSyncHint({ status, isMongo = false, userState } = {}) {
  // API-supplied note always wins
  if (status?.structure_note) return status.structure_note;

  if (isMongo) {
    if (userState === METAKB_USER_STATES.SYNCING || userState === METAKB_USER_STATES.IDLE) {
      return 'Building structure snapshot for your database. No AI embeddings required.';
    }
    if (userState === METAKB_USER_STATES.READY) {
      const source = String(status?.chat_structure_source || '').toLowerCase();
      if (source === 'kb_chat') return 'Collection structure is published to the governed KB for KB chat.';
      return 'Collection structure snapshot is ready for JEV Luna chat.';
    }
  }

  if (userState === METAKB_USER_STATES.SYNCING) {
    return 'Structure sync in progress. Chat is available once the snapshot is ready.';
  }
  if (userState === METAKB_USER_STATES.READY) {
    const source = String(status?.chat_structure_source || '').toLowerCase();
    if (source === 'kb_chat') return 'Database structure is published to the governed KB for KB chat.';
    return 'Database structure snapshot is ready for JEV Luna chat.';
  }
  return null;
}

/**
 * Error text for the structure sync card.
 * Only surfaces errors for JEV snapshot failures — MetaKB catalog errors are ignored.
 *
 * @param {object|null|undefined} status
 */
export function getStructureSyncError(status) {
  if (!status) return null;
  // Only show an error when JEV snapshot explicitly failed
  const jevStatus = String(status.jev_snapshot_status || '').toLowerCase();
  if (jevStatus !== 'failed') return null;
  // Return API-supplied message if present
  const msg = status.jev_snapshot_error || status.structure_note;
  return msg ? String(msg) : 'JEV structure snapshot failed. Try syncing again.';
}
