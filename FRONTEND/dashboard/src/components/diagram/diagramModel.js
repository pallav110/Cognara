/** KB diagram contract helpers — use only response.diagram, never legacy tables/joins. */

export const TABLE_HANDLE_ID = 'table';
export const NODE_COLORS = {
  transactional: '#16a34a',
  reference: '#2563eb',
  dimensional: '#7c3aed',
  log_event: '#d97706',
  unknown: '#4b5563',
};

export const CARD_COLLAPSED = 'collapsed';
export const CARD_STANDARD = 'standard';
export const CARD_EXPANDED = 'expanded';

export const DEFAULT_FILTERS = {
  declaredFk: true,
  inferred: true,
  semantic: true,
  isolated: true,
  sensitive: false,
  missingDescription: false,
  tableTypes: [], // empty = all
};

/**
 * Normalize + index diagram payload for fast UI lookups.
 */
export function indexDiagram(diagram) {
  if (!diagram || typeof diagram !== 'object') {
    return {
      diagram: null,
      tables: [],
      relationships: [],
      knowledge: [],
      warnings: [],
      source: {},
      summary: {},
      tablesById: new Map(),
      relationshipsById: new Map(),
      knowledgeById: new Map(),
      columnsById: new Map(),
      adjacency: new Map(),
    };
  }

  const relationships = Array.isArray(diagram.relationships) ? diagram.relationships : [];
  const knowledge = Array.isArray(diagram.knowledge) ? diagram.knowledge : [];
  const warnings = Array.isArray(diagram.warnings) ? diagram.warnings : [];

  // Normalize column.data_type once — diagram contract is sole type source.
  const tables = (Array.isArray(diagram.tables) ? diagram.tables : []).map((table) => {
    const cols = Array.isArray(table?.columns) ? table.columns : [];
    return {
      ...table,
      columns: cols.map((col) => ({
        ...col,
        data_type: resolveColumnDataType(col),
      })),
    };
  });

  const tablesById = new Map();
  const columnsById = new Map();
  for (const table of tables) {
    if (!table?.id) continue;
    tablesById.set(table.id, table);
    for (const col of table.columns) {
      if (col?.id) columnsById.set(col.id, { ...col, tableId: table.id });
    }
  }

  const relationshipsById = new Map();
  const adjacency = new Map();
  const addAdj = (a, b) => {
    if (!a || !b || a === b) return;
    if (!adjacency.has(a)) adjacency.set(a, new Set());
    adjacency.get(a).add(b);
  };

  for (const rel of relationships) {
    if (!rel?.id) continue;
    relationshipsById.set(rel.id, rel);
    addAdj(rel.source?.table_id, rel.target?.table_id);
    addAdj(rel.target?.table_id, rel.source?.table_id);
  }

  const knowledgeById = new Map();
  for (const item of knowledge) {
    if (item?.id) knowledgeById.set(item.id, item);
  }

  return {
    diagram,
    tables,
    relationships,
    knowledge,
    warnings,
    source: diagram.source || {},
    summary: diagram.summary || {},
    tablesById,
    relationshipsById,
    knowledgeById,
    columnsById,
    adjacency,
  };
}

export function collectNeighborhood(focusTableId, adjacency, hops = 1) {
  const result = new Set();
  if (!focusTableId) return result;
  result.add(focusTableId);
  let frontier = [focusTableId];
  for (let h = 0; h < hops; h += 1) {
    const next = [];
    for (const id of frontier) {
      const neighbors = adjacency.get(id);
      if (!neighbors) continue;
      for (const n of neighbors) {
        if (!result.has(n)) {
          result.add(n);
          next.push(n);
        }
      }
    }
    frontier = next;
  }
  // Also include explicit neighbour_table_ids from the focus table when present
  return result;
}

export function expandNeighborhoodWithDeclared(focusTable, adjacency, hops = 1) {
  const base = collectNeighborhood(focusTable?.id, adjacency, hops);
  const declared = Array.isArray(focusTable?.neighbour_table_ids)
    ? focusTable.neighbour_table_ids
    : [];
  declared.forEach((id) => base.add(id));
  return base;
}

export function tableHasDeclaredFk(table) {
  if (table?.foreign_keys?.length) return true;
  const cols = Array.isArray(table?.columns) ? table.columns : [];
  return cols.some((c) => c.is_foreign_key);
}

export function tableHasInferredRel(table, relationshipsById) {
  const ids = Array.isArray(table?.relationship_ids) ? table.relationship_ids : [];
  return ids.some((id) => {
    const r = relationshipsById.get(id);
    return r && (r.constraint_kind === 'inferred_join' || r.edge_type === 'inferred');
  });
}

export function tableHasSemanticRel(table, relationshipsById) {
  const ids = Array.isArray(table?.relationship_ids) ? table.relationship_ids : [];
  return ids.some((id) => {
    const r = relationshipsById.get(id);
    return r && (r.constraint_kind === 'semantic_join' || r.edge_type === 'semantic');
  });
}

export function isIsolatedTable(table, adjacency) {
  if (typeof table?.relationship_ids?.length === 'number' && table.relationship_ids.length === 0) {
    return true;
  }
  const neighbors = adjacency.get(table?.id);
  return !neighbors || neighbors.size === 0;
}

export function matchesSearch(table, term) {
  if (!term) return true;
  const q = term.trim().toLowerCase();
  if (!q) return true;
  const hay = [
    table.name,
    table.schema_name,
    table.qualified_name,
    table.business_name,
    table.description,
    ...(Array.isArray(table.columns)
      ? table.columns.flatMap((c) => [c.name, c.business_name, c.description])
      : []),
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
  return hay.includes(q);
}

/**
 * Filter tables for sidebar list (always full list filtered — not limited to canvas).
 */
export function filterTables(tables, { search, filters, relationshipsById, adjacency }) {
  const f = { ...DEFAULT_FILTERS, ...filters };
  return tables.filter((table) => {
    if (!matchesSearch(table, search)) return false;

    if (f.tableTypes?.length && !f.tableTypes.includes(table.table_type || 'unknown')) {
      return false;
    }
    if (f.sensitive && !table.contains_sensitive_columns) return false;
    if (f.missingDescription && (table.description || '').trim()) return false;
    if (f.isolated && !isIsolatedTable(table, adjacency) && !f.declaredFk && !f.inferred) {
      // when isolated-only toggle used alone elsewhere — handled below
    }

    // Relationship-oriented filters: table must match at least one enabled category
    // when any of declared/inferred/semantic/isolated are selectively off.
    const wantsRelFilter =
      !f.declaredFk || !f.inferred || !f.semantic || !f.isolated;

    if (wantsRelFilter) {
      const isolated = isIsolatedTable(table, adjacency);
      const declared = tableHasDeclaredFk(table);
      const inferred = tableHasInferredRel(table, relationshipsById);
      const semantic = tableHasSemanticRel(table, relationshipsById);

      let ok = false;
      if (f.isolated && isolated) ok = true;
      if (f.declaredFk && declared) ok = true;
      if (f.inferred && inferred) ok = true;
      if (f.semantic && semantic) ok = true;
      // Tables with only other kinds still show if all relationship toggles on
      if (!f.declaredFk && !f.inferred && !f.semantic && !f.isolated) ok = true;
      if (!isolated && !declared && !inferred && !semantic && f.declaredFk && f.inferred && f.semantic) {
        ok = true;
      }
      if (!ok) return false;
    }

    return true;
  });
}

/** Simpler filter used by UI: AND of active constraint toggles on relationships shown. */
export function filterRelationships(relationships, filters) {
  const f = { ...DEFAULT_FILTERS, ...filters };
  return relationships.filter((r) => {
    const kind = String(r.constraint_kind || r.edge_type || '').toLowerCase();
    if (kind === 'foreign_key' || kind === 'fk' || r.is_declared_foreign_key) {
      return f.declaredFk !== false;
    }
    if (kind === 'semantic_join' || kind === 'semantic') {
      return f.semantic !== false;
    }
    // inferred_join / inferred / other
    return f.inferred !== false;
  });
}

export function sortColumns(columns) {
  return [...(columns || [])].sort(
    (a, b) => (a.ordinal_position ?? 0) - (b.ordinal_position ?? 0)
  );
}

export function columnsForCardMode(table, cardMode) {
  const cols = sortColumns(table?.columns);
  if (cardMode === CARD_COLLAPSED) return [];
  if (cardMode === CARD_EXPANDED) return cols;
  // standard: join keys / PK / FK
  return cols.filter(
    (c) => c.is_primary_key || c.is_foreign_key || c.is_foreign_key_candidate || c.is_join_key
  );
}

export function topTablesByRelationships(tables, limit = 24) {
  return [...tables]
    .map((t) => ({
      table: t,
      count: Array.isArray(t.relationship_ids) ? t.relationship_ids.length : 0,
    }))
    .sort((a, b) => b.count - a.count)
    .slice(0, limit)
    .map((x) => x.table);
}

export function layoutTableGrid(tableIds, focusId = null) {
  const COLLAPSED_W = 320;
  const COLLAPSED_H = 56;
  const GAP_X = 72;
  const GAP_Y = 72;
  const ids = [...tableIds];
  if (focusId && ids.includes(focusId)) {
    ids.splice(ids.indexOf(focusId), 1);
    ids.unshift(focusId);
  }
  const cols = Math.max(1, Math.ceil(Math.sqrt(ids.length)));
  const positions = new Map();
  ids.forEach((id, index) => {
    positions.set(id, {
      x: (index % cols) * (COLLAPSED_W + GAP_X),
      y: Math.floor(index / cols) * (COLLAPSED_H + GAP_Y),
    });
  });
  return positions;
}

const CARD_HEADER_H = 52;
const CARD_ROW_H = 22;
const CARD_FOOTER_H = 22;
const CARD_MAX_BODY = 288; // matches max-h-72

/** Approximate card height before React Flow measures DOM. */
export function estimateCardHeight(cardMode, columnCount = 0) {
  if (cardMode === CARD_COLLAPSED) return CARD_HEADER_H;
  const rows = Math.max(columnCount, 1);
  const body = Math.min(rows * CARD_ROW_H + CARD_FOOTER_H, CARD_MAX_BODY);
  return CARD_HEADER_H + body;
}

/**
 * Push nodes down so expanded cards do not overlap neighbors in the same column band.
 * Uses measured height when available, else estimate from cardMode + columns.
 */
export function resolveVerticalOverlaps(nodes, { gap = 28, defaultWidth = 320 } = {}) {
  if (!Array.isArray(nodes) || nodes.length < 2) return nodes;

  const items = nodes.map((n) => {
    const mode = n.data?.cardMode || CARD_COLLAPSED;
    const colCount = Array.isArray(n.data?.columns) ? n.data.columns.length : 0;
    const h = n.measured?.height || n.height || estimateCardHeight(mode, colCount);
    const w = n.measured?.width || n.width || defaultWidth;
    return {
      id: n.id,
      x: n.position.x,
      y: n.position.y,
      w,
      h,
    };
  });

  // Multiple passes so cascading pushes settle
  for (let pass = 0; pass < items.length; pass += 1) {
    items.sort((a, b) => a.y - b.y || a.x - b.x);
    let moved = false;
    for (let i = 0; i < items.length; i += 1) {
      for (let j = 0; j < items.length; j += 1) {
        if (i === j) continue;
        const a = items[i];
        const b = items[j];
        // Only push nodes that sit below-or-overlapping and share X band
        const xOverlap = a.x < b.x + b.w && a.x + a.w > b.x;
        if (!xOverlap) continue;
        if (b.y + 1 < a.y) continue; // b is clearly above a
        const aBottom = a.y + a.h + gap;
        if (b.y < aBottom && b.y + b.h > a.y) {
          // overlapping — push the lower-starting one down
          const lower = b.y >= a.y ? b : a;
          const upper = lower === b ? a : b;
          const needY = upper.y + upper.h + gap;
          if (lower.y < needY) {
            lower.y = needY;
            moved = true;
          }
        }
      }
    }
    if (!moved) break;
  }

  const byId = new Map(items.map((it) => [it.id, it]));
  return nodes.map((n) => {
    const it = byId.get(n.id);
    if (!it || (it.x === n.position.x && it.y === n.position.y)) return n;
    return { ...n, position: { x: it.x, y: it.y } };
  });
}

export function positionStorageKey(connectionId, graphVersion) {
  return `kb-diagram:${connectionId || 'na'}:${graphVersion || 'unknown'}`;
}

export function loadSavedPositions(connectionId, graphVersion) {
  try {
    const raw = localStorage.getItem(positionStorageKey(connectionId, graphVersion));
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

export function savePositions(connectionId, graphVersion, positionsMap) {
  try {
    const obj =
      positionsMap instanceof Map
        ? Object.fromEntries(positionsMap)
        : positionsMap || {};
    localStorage.setItem(positionStorageKey(connectionId, graphVersion), JSON.stringify(obj));
  } catch {
    // ignore quota
  }
}

export function knowledgeForTable(table, knowledgeById) {
  const ids = Array.isArray(table?.knowledge_ids) ? table.knowledge_ids : [];
  return ids.map((id) => knowledgeById.get(id)).filter(Boolean);
}

export function groupKnowledgeByKind(items) {
  const groups = {
    metric: [],
    kpi: [],
    rule: [],
    constraint: [],
    flow: [],
    other: [],
  };
  for (const item of items) {
    const kind = String(item.kind || 'other').toLowerCase();
    if (groups[kind]) groups[kind].push(item);
    else groups.other.push(item);
  }
  return groups;
}

/**
 * Prefer diagram column `data_type`; accept common aliases if a producer varies.
 * Returns lowercase-normalized "unknown" when missing / explicit unknown.
 */
export function resolveColumnDataType(col) {
  if (col == null) return 'unknown';
  if (typeof col === 'string') {
    const s = col.trim();
    return s ? s : 'unknown';
  }
  const raw =
    col.data_type ??
    col.dataType ??
    col.sql_type ??
    col.column_type ??
    col.dtype ??
    (typeof col.type === 'string' ? col.type : col.type?.name ?? col.type?.data_type);
  if (raw == null || raw === '') return 'unknown';
  const s = String(raw).trim();
  if (!s || s.toLowerCase() === 'unknown') return 'unknown';
  return s;
}

export function isUnknownDataType(dataType) {
  return !dataType || String(dataType).toLowerCase() === 'unknown';
}

export function formatDataType(dataType) {
  if (isUnknownDataType(dataType)) return 'Unknown type';
  return String(dataType);
}

/** Columns for a physical table name from response.diagram (not legacy tables). */
export function findDiagramTable(diagram, tableName) {
  if (!diagram || !tableName) return null;
  const tables = Array.isArray(diagram.tables) ? diagram.tables : [];
  const want = String(tableName);
  return (
    tables.find((t) => t?.name === want) ||
    tables.find((t) => t?.qualified_name === want) ||
    tables.find((t) => {
      const q = String(t?.qualified_name || '');
      return q.endsWith(`.${want}`);
    }) ||
    null
  );
}

export function columnsFromDiagram(diagram, tableName) {
  const table = findDiagramTable(diagram, tableName);
  const cols = Array.isArray(table?.columns) ? table.columns : [];
  return cols.map((col) => ({
    ...col,
    data_type: resolveColumnDataType(col),
  }));
}

export function relationshipStroke(rel) {
  const kind = String(rel?.constraint_kind || rel?.edge_type || '').toLowerCase();
  if (kind === 'foreign_key' || kind === 'fk' || rel?.is_declared_foreign_key) {
    return { stroke: '#94a3b8', strokeWidth: 1.6, strokeDasharray: undefined };
  }
  if (kind === 'semantic_join' || kind === 'semantic') {
    return { stroke: '#f59e0b', strokeWidth: 1.3, strokeDasharray: '2 4' };
  }
  // inferred
  return { stroke: '#6b7280', strokeWidth: 1.2, strokeDasharray: '6 4' };
}

export function relationshipLabel(rel) {
  const kind = String(rel?.constraint_kind || rel?.edge_type || '').toLowerCase();
  const conf =
    typeof rel?.confidence === 'number' ? ` ${(rel.confidence * 100).toFixed(0)}%` : '';
  if (kind === 'foreign_key' || kind === 'fk' || rel?.is_declared_foreign_key) {
    return rel.cardinality || rel.relationship_type || 'FK';
  }
  if (kind === 'semantic_join' || kind === 'semantic') return `Semantic${conf}`;
  return `Inferred${conf}`;
}

export function shouldUseNeighborhood(summary, tables) {
  const count = summary?.table_count ?? tables?.length ?? 0;
  return count > 50;
}
