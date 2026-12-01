import React, { memo } from 'react';
import { Handle, Position } from '@xyflow/react';
import {
  CARD_COLLAPSED,
  CARD_EXPANDED,
  CARD_STANDARD,
  TABLE_HANDLE_ID,
  formatDataType,
} from './diagramModel';

function KeyBadge({ column }) {
  if (column.is_primary_key) {
    return (
      <span
        className="shrink-0 rounded px-1 text-[8px] font-bold text-amber-200 bg-amber-500/25 border border-amber-400/30"
        title="Primary key"
      >
        PK
      </span>
    );
  }
  if (column.is_foreign_key) {
    return (
      <span
        className="shrink-0 rounded px-1 text-[8px] font-bold text-sky-200 bg-sky-500/25 border border-sky-400/30"
        title="Declared foreign key"
      >
        FK
      </span>
    );
  }
  if (column.is_foreign_key_candidate) {
    return (
      <span
        className="shrink-0 rounded px-1 text-[8px] font-semibold text-white/45 bg-white/5 border border-white/10"
        title="Foreign key candidate — not a declared database constraint"
      >
        FK?
      </span>
    );
  }
  return <span className="w-5 shrink-0" />;
}

const TableNode = ({ id, data, selected }) => {
  const {
    table,
    cardMode = CARD_COLLAPSED,
    color = '#4b5563',
    columns = [],
    muted = false,
    isFocus = false,
    onSetCardMode,
  } = data || {};

  const business = table?.business_name;
  const qualified = table?.qualified_name || table?.name || id;
  const sensitive = Boolean(table?.contains_sensitive_columns);
  const totalCols = table?.columns?.length || 0;
  const joinKeyCount = Array.isArray(table?.columns)
    ? table.columns.filter(
        (c) => c.is_primary_key || c.is_foreign_key || c.is_foreign_key_candidate || c.is_join_key
      ).length
    : 0;

  return (
    <div
      className="rounded-md border text-left"
      style={{
        background: '#151822',
        borderColor: selected || isFocus ? '#8E51FF' : 'rgba(255,255,255,0.12)',
        boxShadow: selected || isFocus ? '0 0 0 1px rgba(142,81,255,0.45)' : 'none',
        opacity: muted ? 0.22 : 1,
        width: 320,
        minWidth: 320,
        maxWidth: 320,
        overflow: 'hidden',
      }}
      role="group"
      aria-label={`Table ${qualified}`}
    >
      <Handle
        id={TABLE_HANDLE_ID}
        type="target"
        position={Position.Left}
        isConnectable={false}
        style={{
          top: 22,
          width: 6,
          height: 6,
          background: 'rgba(255,255,255,0.45)',
          border: 'none',
        }}
      />
      <Handle
        id={TABLE_HANDLE_ID}
        type="source"
        position={Position.Right}
        isConnectable={false}
        style={{
          top: 22,
          width: 6,
          height: 6,
          background: 'rgba(255,255,255,0.45)',
          border: 'none',
        }}
      />

      <div
        className="rounded-t-md px-2.5 py-2"
        style={{
          background: `${color}33`,
          borderBottom:
            cardMode !== CARD_COLLAPSED ? '1px solid rgba(255,255,255,0.08)' : 'none',
        }}
      >
        <div className="flex items-center gap-1.5">
          <span
            className="inline-block h-1.5 w-1.5 shrink-0 rounded-full"
            style={{ background: color }}
          />
          <span className="min-w-0 flex-1 truncate text-[11px] font-semibold text-white">
            {business || table?.name || id}
          </span>
          {sensitive && (
            <span className="shrink-0 text-[10px] text-rose-300" title="Contains sensitive columns">
              🔒
            </span>
          )}
          <span className="shrink-0 rounded border border-white/10 px-1 text-[8px] uppercase text-white/55">
            {(table?.table_type || 'unknown').slice(0, 4)}
          </span>
        </div>
        {business && (
          <div className="mt-0.5 truncate pl-3 text-[9px] text-white/45" title={qualified}>
            {qualified}
          </div>
        )}
        {!business && table?.description && (
          <div className="mt-0.5 line-clamp-2 pl-3 text-[9px] text-white/40">{table.description}</div>
        )}

        {/* Explicit expand steps — no mystery double-chevron */}
        <div className="nodrag nopan mt-1.5 flex flex-wrap items-center gap-1 pl-0.5">
          {cardMode === CARD_COLLAPSED && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onSetCardMode?.(id, CARD_STANDARD);
              }}
              className="rounded border border-white/15 bg-black/20 px-1.5 py-0.5 text-[9px] text-white/80 hover:border-[#8E51FF]/50 hover:bg-[#8E51FF]/20"
              title="Show primary keys and join columns"
            >
              Show keys{joinKeyCount ? ` (${joinKeyCount})` : ''} ▾
            </button>
          )}
          {cardMode === CARD_STANDARD && (
            <>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  onSetCardMode?.(id, CARD_EXPANDED);
                }}
                className="rounded border border-white/15 bg-black/20 px-1.5 py-0.5 text-[9px] text-white/80 hover:border-[#8E51FF]/50 hover:bg-[#8E51FF]/20"
                title="Show every column in this table"
              >
                Show all columns{totalCols ? ` (${totalCols})` : ''} ▾
              </button>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  onSetCardMode?.(id, CARD_COLLAPSED);
                }}
                className="rounded border border-white/10 bg-transparent px-1.5 py-0.5 text-[9px] text-white/55 hover:bg-white/10"
                title="Collapse card"
              >
                Collapse ▴
              </button>
            </>
          )}
          {cardMode === CARD_EXPANDED && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onSetCardMode?.(id, CARD_COLLAPSED);
              }}
              className="rounded border border-white/10 bg-transparent px-1.5 py-0.5 text-[9px] text-white/55 hover:bg-white/10"
              title="Collapse card"
            >
              Collapse ▴
            </button>
          )}
        </div>
      </div>

      {cardMode !== CARD_COLLAPSED && (
        <ul className="max-h-72 overflow-x-hidden overflow-y-auto py-0.5">
          {columns.length === 0 && (
            <li className="px-2.5 py-1 text-[10px] text-white/40">No columns in this view</li>
          )}
          {columns.map((col) => {
            const showHandle =
              col.is_join_key ||
              col.is_foreign_key ||
              col.is_primary_key ||
              col.is_foreign_key_candidate;
            return (
              <li
                key={col.id}
                className="relative flex items-center gap-1 px-2 py-0.5 text-[10px] text-white/80"
                style={{
                  background: showHandle ? 'rgba(142,81,255,0.08)' : 'transparent',
                }}
              >
                {showHandle && (
                  <>
                    <Handle
                      id={col.id}
                      type="target"
                      position={Position.Left}
                      isConnectable={false}
                      style={{
                        width: 5,
                        height: 5,
                        background: '#C4A7FF',
                        border: 'none',
                        top: '50%',
                      }}
                    />
                    <Handle
                      id={col.id}
                      type="source"
                      position={Position.Right}
                      isConnectable={false}
                      style={{
                        width: 5,
                        height: 5,
                        background: '#C4A7FF',
                        border: 'none',
                        top: '50%',
                      }}
                    />
                  </>
                )}
                <KeyBadge column={col} />
                {col.is_sensitive && (
                  <span className="shrink-0 text-[9px]" title="Sensitive column">
                    🔒
                  </span>
                )}
                <span className="min-w-0 flex-1 truncate" title={col.business_name || col.name}>
                  {col.name}
                  {col.business_name ? (
                    <span className="text-white/35"> · {col.business_name}</span>
                  ) : null}
                </span>
                <span className="shrink-0 text-[9px] text-white/40">
                  {formatDataType(col.data_type)}
                  {col.nullable === false ? '' : '?'}
                </span>
              </li>
            );
          })}
          {cardMode === CARD_STANDARD && totalCols > columns.length && (
            <li className="px-2.5 py-1 text-[9px] text-white/40">
              +{totalCols - columns.length} more — use “Show all columns”
            </li>
          )}
        </ul>
      )}
    </div>
  );
};

function areEqual(prev, next) {
  const a = prev.data || {};
  const b = next.data || {};
  return (
    prev.id === next.id &&
    prev.selected === next.selected &&
    a.cardMode === b.cardMode &&
    a.muted === b.muted &&
    a.isFocus === b.isFocus &&
    a.table === b.table &&
    a.columns === b.columns &&
    a.onSetCardMode === b.onSetCardMode
  );
}

export default memo(TableNode, areEqual);
