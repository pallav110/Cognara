import { MarkerType } from '@xyflow/react';
import {
  CARD_COLLAPSED,
  CARD_EXPANDED,
  CARD_STANDARD,
  NODE_COLORS,
  TABLE_HANDLE_ID,
  columnsForCardMode,
  layoutTableGrid,
  relationshipLabel,
  relationshipStroke,
} from './diagramModel';

export { TABLE_HANDLE_ID, NODE_COLORS, CARD_COLLAPSED, CARD_STANDARD, CARD_EXPANDED };

export function resolveHandles(relationship, cardModes) {
  const srcMode = cardModes.get(relationship.source?.table_id) || CARD_COLLAPSED;
  const tgtMode = cardModes.get(relationship.target?.table_id) || CARD_COLLAPSED;

  const sourceHandle =
    srcMode === CARD_COLLAPSED
      ? TABLE_HANDLE_ID
      : relationship.source?.column_id || TABLE_HANDLE_ID;
  const targetHandle =
    tgtMode === CARD_COLLAPSED
      ? TABLE_HANDLE_ID
      : relationship.target?.column_id || TABLE_HANDLE_ID;

  return { sourceHandle, targetHandle };
}

/**
 * Build React Flow nodes/edges from indexed diagram contract.
 */
export function buildDiagramElements({
  tables,
  relationships,
  cardModes = new Map(),
  visibleTableIds = null,
  positions = null,
  focusTableId = null,
}) {
  const visible = visibleTableIds
    ? tables.filter((t) => visibleTableIds.has(t.id))
    : tables;

  const visibleIds = new Set(visible.map((t) => t.id));
  const layout =
    positions ||
    layoutTableGrid(
      visible.map((t) => t.id),
      focusTableId
    );

  const nodes = visible.map((table) => {
    const tableType = table.table_type || 'unknown';
    const color = NODE_COLORS[tableType] || NODE_COLORS.unknown;
    const cardMode = cardModes.get(table.id) || CARD_COLLAPSED;
    const pos = layout.get?.(table.id) || layout[table.id] || { x: 0, y: 0 };

    return {
      id: table.id,
      type: 'databaseTable',
      position: pos,
      draggable: true,
      data: {
        table,
        cardMode,
        color,
        columns: columnsForCardMode(table, cardMode),
        muted: false,
        isFocus: focusTableId === table.id,
      },
    };
  });

  const edges = relationships
    .filter(
      (r) =>
        r?.source?.table_id &&
        r?.target?.table_id &&
        visibleIds.has(r.source.table_id) &&
        visibleIds.has(r.target.table_id)
    )
    .map((rel) => {
      const { sourceHandle, targetHandle } = resolveHandles(rel, cardModes);
      const stroke = relationshipStroke(rel);
      const isFk =
        rel.is_declared_foreign_key ||
        String(rel.constraint_kind || '').toLowerCase() === 'foreign_key';

      return {
        id: rel.id,
        source: rel.source.table_id,
        target: rel.target.table_id,
        sourceHandle,
        targetHandle,
        type: 'straight',
        animated: false,
        label: relationshipLabel(rel),
        labelStyle: { fill: '#94a3b8', fontSize: 9, fontWeight: 500 },
        labelBgStyle: { fill: '#151822', fillOpacity: 0.85 },
        labelBgPadding: [3, 5],
        data: { relationship: rel },
        style: {
          ...stroke,
          strokeOpacity: 0.85,
        },
        markerEnd: {
          type: MarkerType.ArrowClosed,
          width: 12,
          height: 12,
          color: stroke.stroke,
        },
        // Prefer showing labels only for FK / selected — canvas can hide via CSS density
        labelShowBg: isFk,
      };
    });

  return { nodes, edges };
}

/** Update only edge handles when card modes change. */
export function applyCardModeHandles(edges, cardModes) {
  return edges.map((edge) => {
    const rel = edge.data?.relationship;
    if (!rel) return edge;
    const { sourceHandle, targetHandle } = resolveHandles(rel, cardModes);
    if (edge.sourceHandle === sourceHandle && edge.targetHandle === targetHandle) return edge;
    return { ...edge, sourceHandle, targetHandle };
  });
}
