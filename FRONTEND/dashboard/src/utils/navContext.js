/**
 * Client-side navigation context for Ask Data intent.
 *
 * Tracks what the user is looking at now + last 4 opened assets, and sends
 * them with /new-nl-sql/stream so the backend classifier knows where the user
 * came from (Metabase-style viewing_context + recent_views).
 */

const STORAGE_KEY = 'proactive_nav_context_v1';
const MAX_RECENT = 4;

/** @typedef {'dashboard'|'chart'|'report'|'table'|'ask_data'} ViewType */

/**
 * @typedef {Object} NavViewItem
 * @property {ViewType} type
 * @property {string|number} [id]
 * @property {string} [name]
 * @property {string} [description]
 * @property {string[]} [metrics]
 * @property {string[]} [dimensions]
 * @property {Object} [filters]
 * @property {string} [last_sql]
 */

/** @type {{ viewing: NavViewItem|null, recent: NavViewItem[] }} */
let memoryState = { viewing: null, recent: [] };

function readStorage() {
  try {
    if (typeof localStorage === 'undefined') return null;
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return null;
    return {
      viewing: parsed.viewing || null,
      recent: Array.isArray(parsed.recent) ? parsed.recent.slice(0, MAX_RECENT) : [],
    };
  } catch {
    return null;
  }
}

function writeStorage(state) {
  memoryState = state;
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    }
  } catch {
    // ignore quota / private mode
  }
}

function ensureLoaded() {
  if (memoryState.viewing || memoryState.recent.length) return memoryState;
  const stored = readStorage();
  if (stored) memoryState = stored;
  return memoryState;
}

function normalizeItem(item) {
  if (!item || !item.type) return null;
  const out = {
    type: item.type,
    ...(item.id != null && item.id !== '' ? { id: String(item.id) } : {}),
    ...(item.name ? { name: String(item.name) } : {}),
    ...(item.description ? { description: String(item.description) } : {}),
  };
  if (Array.isArray(item.metrics) && item.metrics.length) {
    out.metrics = item.metrics.map(String);
  }
  if (Array.isArray(item.dimensions) && item.dimensions.length) {
    out.dimensions = item.dimensions.map(String);
  }
  if (item.filters && typeof item.filters === 'object') {
    out.filters = item.filters;
  }
  if (item.last_sql) {
    out.last_sql = String(item.last_sql);
  }
  return out;
}

function sameAsset(a, b) {
  if (!a || !b) return false;
  return a.type === b.type && String(a.id ?? '') === String(b.id ?? '');
}

/**
 * Set current viewing context and push onto recent views (deduped, max 4).
 * @param {NavViewItem} item
 */
export function recordView(item) {
  const normalized = normalizeItem(item);
  if (!normalized) return;

  const state = ensureLoaded();
  const recent = [
    normalized,
    ...state.recent.filter((r) => !sameAsset(r, normalized)),
  ].slice(0, MAX_RECENT);

  writeStorage({ viewing: normalized, recent });
}

/**
 * Update viewing without changing recent order (e.g. rename in place).
 * @param {Partial<NavViewItem> & { type: ViewType }} patch
 */
export function setViewingContext(patch) {
  const state = ensureLoaded();
  const merged = normalizeItem({ ...(state.viewing || {}), ...patch });
  if (!merged) return;
  writeStorage({ viewing: merged, recent: state.recent });
}

/** Clear current focus (keep recent list). */
export function clearViewingContext() {
  const state = ensureLoaded();
  writeStorage({ viewing: null, recent: state.recent });
}

/** Wipe viewing + recent — use when switching chat sessions so chats do not share nav context. */
export function clearNavContext() {
  writeStorage({ viewing: null, recent: [] });
}

/** @returns {NavViewItem|null} */
export function getViewingContext() {
  return ensureLoaded().viewing;
}

/** @returns {NavViewItem[]} */
export function getRecentViews() {
  return ensureLoaded().recent.slice(0, MAX_RECENT);
}

/**
 * Payload fragment for /new-nl-sql/stream.
 * @returns {{ viewing_context?: NavViewItem, recent_views?: NavViewItem[] }}
 */
export function getNavContextPayload() {
  const state = ensureLoaded();
  const payload = {};
  if (state.viewing) {
    payload.viewing_context = state.viewing;
  }
  if (state.recent.length) {
    // Wire shape: type/id/name/description only for recents
    payload.recent_views = state.recent.slice(0, MAX_RECENT).map((r) => ({
      type: r.type,
      ...(r.id != null ? { id: r.id } : {}),
      ...(r.name ? { name: r.name } : {}),
      ...(r.description ? { description: r.description } : {}),
    }));
  }
  return payload;
}
