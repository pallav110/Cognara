import React, { useMemo, useState } from 'react';
import {
  formatDataType,
  groupKnowledgeByKind,
  isUnknownDataType,
  knowledgeForTable,
  relationshipLabel,
  sortColumns,
} from './diagramModel';

const TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'columns', label: 'Columns' },
  { id: 'relationships', label: 'Joins' },
  { id: 'knowledge', label: 'Knowledge' },
  { id: 'quality', label: 'Quality' },
];

const panelTone = (tone) => (
  tone === 'light'
    ? {
        shell: 'bg-white text-gray-700',
        shellBorder: 'border-gray-200',
        muted: 'text-gray-400',
        body: 'text-gray-700',
        title: 'text-gray-900',
        subtitle: 'text-gray-500',
        tabActive: 'bg-[#8E51FF]/15 text-[#6d28d9]',
        tabIdle: 'text-gray-500 hover:bg-gray-50 hover:text-gray-800',
        tabBar: 'border-gray-200',
        fieldLabel: 'text-gray-400',
        fieldValue: 'text-gray-800',
        input: 'border-gray-200 bg-gray-50 text-gray-800 placeholder:text-gray-400 focus:border-[#8E51FF]',
        listItem: 'border-gray-100 bg-gray-50 hover:bg-gray-100',
        listItemAlt: 'border-gray-200 bg-white hover:bg-gray-50',
        accent: 'text-[#8E51FF]',
        closeBtn: 'border-gray-200 text-gray-500 hover:bg-gray-100',
        empty: 'text-gray-400',
        warn: 'border-amber-200 bg-amber-50 text-amber-800',
        ok: 'text-emerald-600',
        warnIcon: 'text-amber-500',
        soft: 'text-gray-400',
      }
    : {
        shell: 'bg-[#151822] text-white/80',
        shellBorder: 'border-white/10',
        muted: 'text-white/45',
        body: 'text-white/80',
        title: 'text-white',
        subtitle: 'text-white/45',
        tabActive: 'bg-[#8E51FF]/30 text-white',
        tabIdle: 'text-white/55 hover:bg-white/5 hover:text-white',
        tabBar: 'border-white/10',
        fieldLabel: 'text-white/40',
        fieldValue: 'text-white/85',
        input: 'border-white/15 bg-[#1a1d27] text-white placeholder:text-white/35 focus:border-[#8E51FF]',
        listItem: 'border-white/5 hover:bg-white/[0.06]',
        listItemAlt: 'border-white/10 bg-white/[0.03] hover:bg-white/[0.06]',
        accent: 'text-[#C4A7FF]',
        closeBtn: 'border-white/15 text-white/60 hover:bg-white/10',
        empty: 'text-white/45',
        warn: 'border-amber-400/30 bg-amber-500/10 text-amber-100/90',
        ok: 'text-emerald-400',
        warnIcon: 'text-amber-300',
        soft: 'text-white/40',
      }
);

const DiagramDetailPanel = ({
  table,
  column,
  relationship,
  relationships = [],
  knowledgeById,
  onSelectColumn,
  onSelectRelationship,
  onClose,
  tone = 'dark',
  embedded = false,
  relationshipsApplicable = true,
}) => {
  const t = panelTone(tone);
  const shellClass = embedded
    ? `flex h-full min-h-0 w-full flex-col overflow-hidden ${t.shell}`
    : `flex h-full min-h-0 w-[min(100%,300px)] shrink-0 flex-col overflow-hidden rounded-xl border ${t.shellBorder} ${t.shell}`;
  const [tab, setTab] = useState('overview');
  const [colSearch, setColSearch] = useState('');

  const knowledgeItems = useMemo(
    () => (table ? knowledgeForTable(table, knowledgeById || new Map()) : []),
    [table, knowledgeById]
  );
  const knowledgeGroups = useMemo(() => groupKnowledgeByKind(knowledgeItems), [knowledgeItems]);

  const tableRels = useMemo(() => {
    if (!table) return [];
    return relationships.filter(
      (r) => r.source?.table_id === table.id || r.target?.table_id === table.id
    );
  }, [table, relationships]);

  const columns = useMemo(() => {
    const cols = sortColumns(table?.columns);
    const q = colSearch.trim().toLowerCase();
    if (!q) return cols;
    return cols.filter(
      (c) =>
        c.name?.toLowerCase().includes(q) ||
        c.business_name?.toLowerCase().includes(q) ||
        c.description?.toLowerCase().includes(q)
    );
  }, [table, colSearch]);

  if (!table && !relationship && !column) {
    return (
      <aside className={embedded ? shellClass : `${shellClass} p-4`}>
        <p className={`text-xs ${t.muted}`}>
          Select a table, column, or relationship to see business meaning, joins, and knowledge.
        </p>
      </aside>
    );
  }

  // Relationship selection (from canvas edge or joins list)
  if (relationship && !column) {
    const rel = relationship;
    return (
      <aside className={shellClass}>
        <Header title="Relationship" onClose={onClose} tone={t} />
        <div className={`min-h-0 flex-1 space-y-3 overflow-y-auto p-3 text-xs ${t.body}`}>
          <Field label="Type" value={relationshipLabel(rel)} tone={t} />
          <Field label="Constraint" value={rel.constraint_kind || rel.edge_type || '—'} tone={t} />
          <Field
            label="Declared FK"
            value={rel.is_declared_foreign_key ? 'Yes' : 'No'}
            tone={t}
          />
          <Field label="Join type" value={rel.join_type || '—'} tone={t} />
          <Field label="Condition" value={rel.condition || rel.join_sql || '—'} mono tone={t} />
          <Field label="Reason" value={rel.reason || '—'} tone={t} />
          <Field label="Origin" value={rel.origin || '—'} tone={t} />
          <Field
            label="Confidence"
            value={
              typeof rel.confidence === 'number'
                ? `${(rel.confidence * 100).toFixed(0)}%`
                : '—'
            }
            tone={t}
          />
          <Field
            label="From"
            value={`${rel.source?.table_name}.${rel.source?.column_name}`}
            mono
            tone={t}
          />
          <Field
            label="To"
            value={`${rel.target?.table_name}.${rel.target?.column_name}`}
            mono
            tone={t}
          />
          {rel.governance && Object.keys(rel.governance).length > 0 && (
            <Field label="Governance" value={JSON.stringify(rel.governance)} mono tone={t} />
          )}
        </div>
      </aside>
    );
  }

  // Column detail overlay within table context
  if (column) {
    return (
      <aside className={shellClass}>
        <Header
          title={column.name}
          subtitle={table?.qualified_name || table?.name}
          onClose={onClose}
          tone={t}
        />
        <div className={`min-h-0 flex-1 space-y-3 overflow-y-auto p-3 text-xs ${t.body}`}>
          <Field label="Business name" value={column.business_name || '—'} tone={t} />
          <Field label="Description" value={column.description || '—'} tone={t} />
          <Field label="Data type" value={formatDataType(column.data_type)} tone={t} />
          <Field label="Nullable" value={column.nullable ? 'Yes' : 'No'} tone={t} />
          <Field
            label="Keys"
            value={[
              column.is_primary_key && 'PK',
              column.is_foreign_key && 'FK',
              column.is_foreign_key_candidate && 'FK?',
              column.is_join_key && 'Join key',
            ]
              .filter(Boolean)
              .join(', ') || '—'}
            tone={t}
          />
          <Field
            label="Semantic roles"
            value={(column.semantic_roles || []).join(', ') || column.role || '—'}
            tone={t}
          />
          <Field label="Aggregation" value={column.aggregation || '—'} tone={t} />
          <Field label="Null handling" value={column.null_handling || '—'} tone={t} />
          <Field label="Sensitive" value={column.is_sensitive ? 'Yes' : 'No'} tone={t} />
          {column.values_redacted && (
            <p className={`rounded-md border px-2 py-1.5 text-[11px] ${t.warn}`}>
              Categorical values exist but were redacted by the API. They are not shown here.
            </p>
          )}
          {!column.values_redacted &&
            Array.isArray(column.categorical_values) &&
            column.categorical_values.length > 0 && (
              <Field
                label="Categorical values"
                value={column.categorical_values.slice(0, 40).join(', ')}
                tone={t}
              />
            )}
          {Array.isArray(column.foreign_key_references) &&
            column.foreign_key_references.length > 0 && (
              <div>
                <p className={`mb-1 text-[10px] uppercase ${t.fieldLabel}`}>FK references</p>
                <ul className="space-y-1">
                  {column.foreign_key_references.map((ref, i) => (
                    <li key={ref.relationship_id || i} className={`font-mono text-[10px] ${t.body}`}>
                      → {ref.table_name}.{ref.column_name} ({ref.status || '—'})
                    </li>
                  ))}
                </ul>
              </div>
            )}
        </div>
      </aside>
    );
  }

  return (
    <aside className={shellClass} aria-label="Table details">
      <Header
        title={table.business_name || table.name}
        subtitle={table.qualified_name || table.name}
        onClose={onClose}
        tone={t}
      />
      <div className={`flex shrink-0 gap-0.5 overflow-x-auto border-b ${t.tabBar} px-1.5 py-1`} role="tablist">
        {TABS.map((tabDef) => (
          <button
            key={tabDef.id}
            type="button"
            role="tab"
            aria-selected={tab === tabDef.id}
            onClick={() => setTab(tabDef.id)}
            className={`rounded px-2 py-1 text-[10px] whitespace-nowrap ${
              tab === tabDef.id ? t.tabActive : t.tabIdle
            }`}
          >
            {tabDef.label}
          </button>
        ))}
      </div>

      <div className={`min-h-0 flex-1 overflow-y-auto p-3 text-xs ${t.body}`}>
        {tab === 'overview' && (
          <div className="space-y-3">
            <Field label="Description" value={table.description || '—'} tone={t} />
            <Field label="Table type" value={table.table_type || 'unknown'} tone={t} />
            <Field
              label="Row grain"
              value={
                table.row_grain
                  ? `${table.row_grain.kind || '—'}${
                      table.row_grain.key_columns?.length
                        ? ` (${table.row_grain.key_columns.join(', ')})`
                        : ''
                    }`
                  : '—'
              }
              tone={t}
            />
            <Field
              label="Confidence"
              value={
                typeof table.confidence === 'number'
                  ? `${(table.confidence * 100).toFixed(0)}%`
                  : '—'
              }
              tone={t}
            />
            <Field
              label="Governance"
              value={
                table.governance?.governance_state ||
                table.governance?.approval_status ||
                '—'
              }
              tone={t}
            />
            <Field label="Source" value={table.source || '—'} tone={t} />
            <Field
              label="Primary key"
              value={(table.primary_key || []).join(', ') || '—'}
              mono
              tone={t}
            />
          </div>
        )}

        {tab === 'columns' && (
          <div className="space-y-2">
            <input
              value={colSearch}
              onChange={(e) => setColSearch(e.target.value)}
              placeholder="Filter columns…"
              className={`w-full rounded-md border px-2 py-1.5 text-[11px] focus:outline-none ${t.input}`}
            />
            <ul className="space-y-1">
              {columns.map((c) => (
                <li key={c.id}>
                  <button
                    type="button"
                    onClick={() => onSelectColumn?.(c)}
                    className={`w-full rounded-md border px-2 py-1.5 text-left ${t.listItem}`}
                  >
                    <div className="flex items-center gap-1">
                      {c.is_primary_key && (
                        <span className="text-[8px] font-bold text-amber-500">PK</span>
                      )}
                      {c.is_foreign_key && (
                        <span className="text-[8px] font-bold text-sky-500">FK</span>
                      )}
                      {c.is_foreign_key_candidate && (
                        <span className={`text-[8px] ${t.muted}`}>FK?</span>
                      )}
                      {c.is_sensitive && <span className="text-[9px]">🔒</span>}
                      <span className={`truncate font-medium ${t.title}`}>{c.name}</span>
                      <span className={`ml-auto shrink-0 text-[9px] ${t.muted}`}>
                        {formatDataType(c.data_type)}
                      </span>
                    </div>
                    {c.description && (
                      <p className={`mt-0.5 line-clamp-2 text-[10px] ${t.muted}`}>
                        {c.description}
                      </p>
                    )}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}

        {tab === 'relationships' && (
          <ul className="space-y-2">
            {!relationshipsApplicable && (
              <li className={t.empty}>Not applicable for MongoDB.</li>
            )}
            {relationshipsApplicable && tableRels.length === 0 && (
              <li className={t.empty}>No relationships for this table.</li>
            )}
            {relationshipsApplicable && tableRels.map((r) => {
              const outgoing = r.source?.table_id === table.id;
              return (
                <li key={r.id}>
                  <button
                    type="button"
                    onClick={() => onSelectRelationship?.(r)}
                    className={`w-full rounded-md border px-2 py-2 text-left ${t.listItemAlt}`}
                  >
                    <div className={`text-[10px] ${t.accent}`}>
                      {relationshipLabel(r)}
                      {outgoing ? ' · out' : ' · in'}
                    </div>
                    <div className={`mt-0.5 font-mono text-[10px] ${t.body}`}>
                      {r.source?.table_name}.{r.source?.column_name}
                      {' → '}
                      {r.target?.table_name}.{r.target?.column_name}
                    </div>
                    {(r.condition || r.join_sql) && (
                      <div className={`mt-1 truncate text-[9px] ${t.muted}`}>
                        {r.condition || r.join_sql}
                      </div>
                    )}
                  </button>
                </li>
              );
            })}
          </ul>
        )}

        {tab === 'knowledge' && (
          <div className="space-y-4">
            {knowledgeItems.length === 0 && (
              <p className={t.empty}>No linked metrics, KPIs, or rules.</p>
            )}
            {Object.entries(knowledgeGroups).map(([kind, items]) => {
              if (!items.length) return null;
              return (
                <div key={kind}>
                  <p className={`mb-1 text-[10px] font-medium uppercase tracking-wide ${t.fieldLabel}`}>
                    {kind}s
                  </p>
                  <ul className="space-y-2">
                    {items.map((item) => (
                      <li
                        key={item.id}
                        className={`rounded-md border px-2 py-2 ${t.listItemAlt}`}
                      >
                        <div className={`font-medium ${t.title}`}>{item.name}</div>
                        {item.description && (
                          <p className={`mt-0.5 text-[10px] ${t.muted}`}>{item.description}</p>
                        )}
                        {item.formula_sql && (
                          <p className={`mt-1 font-mono text-[9px] ${t.muted}`}>{item.formula_sql}</p>
                        )}
                        {item.business_context && (
                          <p className={`mt-0.5 text-[10px] ${t.muted}`}>{item.business_context}</p>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              );
            })}
          </div>
        )}

        {tab === 'quality' && (
          <ul className="space-y-2 text-[11px]">
            <QualityItem
              ok={Boolean((table.description || '').trim())}
              label="Table description"
              tone={t}
            />
            <QualityItem
              ok={(table.primary_key || []).length > 0}
              label="Primary key defined"
              tone={t}
            />
            <QualityItem
              ok={!sortColumns(table.columns).some((c) => isUnknownDataType(c.data_type))}
              label="All column types known"
              tone={t}
            />
            <QualityItem
              ok={table.governance?.is_current !== false}
              label="Governance current"
              tone={t}
            />
            <QualityItem
              ok={!table.contains_sensitive_columns}
              label="No sensitive columns"
              soft
              tone={t}
            />
            {sortColumns(table.columns)
              .filter((c) => isUnknownDataType(c.data_type))
              .slice(0, 8)
              .map((c) => (
                <li key={c.id} className={t.warnIcon}>
                  Unknown type: {c.name}
                </li>
              ))}
          </ul>
        )}
      </div>
    </aside>
  );
};

function Header({ title, subtitle, onClose, tone: t }) {
  return (
    <div className={`flex shrink-0 items-start gap-2 border-b ${t.tabBar} px-3 py-2.5`}>
      <div className="min-w-0 flex-1">
        <h3 className={`truncate text-sm font-semibold ${t.title}`}>{title}</h3>
        {subtitle && <p className={`truncate text-[10px] ${t.subtitle}`}>{subtitle}</p>}
      </div>
      {onClose && (
        <button
          type="button"
          onClick={onClose}
          className={`rounded border px-1.5 py-0.5 text-[10px] ${t.closeBtn}`}
          aria-label="Close details"
        >
          ✕
        </button>
      )}
    </div>
  );
}

function Field({ label, value, mono, tone: t }) {
  return (
    <div>
      <p className={`text-[10px] uppercase tracking-wide ${t.fieldLabel}`}>{label}</p>
      <p className={`mt-0.5 break-words ${t.fieldValue} ${mono ? 'font-mono text-[10px]' : ''}`}>
        {value}
      </p>
    </div>
  );
}

function QualityItem({ ok, label, soft, tone: t }) {
  return (
    <li className="flex items-center gap-2">
      <span className={ok ? t.ok : soft ? t.soft : t.warnIcon}>
        {ok ? '✓' : '•'}
      </span>
      <span className={ok ? t.body : t.muted}>{label}</span>
    </li>
  );
}

export default DiagramDetailPanel;
