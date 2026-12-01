import React, { useMemo } from 'react';
import { DEFAULT_FILTERS, matchesSearch } from './diagramModel';

const DiagramSidebar = ({
  tables,
  search,
  onSearchChange,
  filters,
  onFiltersChange,
  warnings = [],
  selectedTableId,
  onSelectTable,
  focusTableId,
  resultCount,
  canvasCount,
}) => {
  const f = { ...DEFAULT_FILTERS, ...filters };

  const listed = useMemo(() => {
    const term = search || '';
    return tables
      .filter((t) => matchesSearch(t, term))
      .filter((t) => {
        if (f.sensitive && !t.contains_sensitive_columns) return false;
        if (f.missingDescription && (t.description || '').trim()) return false;
        if (f.tableTypes?.length && !f.tableTypes.includes(t.table_type || 'unknown')) {
          return false;
        }
        return true;
      })
      .sort((a, b) =>
        String(a.business_name || a.name || '').localeCompare(String(b.business_name || b.name || ''))
      );
  }, [tables, search, f.sensitive, f.missingDescription, f.tableTypes]);

  const setFilter = (key, value) => {
    onFiltersChange?.({ ...f, [key]: value });
  };

  return (
    <aside
      className="flex h-full min-h-0 w-[min(100%,280px)] shrink-0 flex-col overflow-hidden rounded-xl border border-white/10 bg-[#151822]"
      aria-label="Diagram table list"
    >
      <div className="shrink-0 border-b border-white/10 p-2.5">
        <label className="sr-only" htmlFor="diagram-table-search">
          Search tables and columns
        </label>
        <input
          id="diagram-table-search"
          value={search}
          onChange={(e) => onSearchChange?.(e.target.value)}
          placeholder="Search tables, columns…"
          className="w-full rounded-md border border-white/15 bg-[#1a1d27] px-2.5 py-2 text-xs text-white placeholder:text-white/35 focus:border-[#8E51FF] focus:outline-none"
        />
        <p className="mt-1.5 text-[10px] text-white/45" aria-live="polite">
          {resultCount != null ? resultCount : listed.length} in catalog
          {canvasCount != null ? ` · ${canvasCount} on canvas` : ''}
          {focusTableId ? ' · focus view' : ''}
        </p>
      </div>

      <div className="shrink-0 space-y-1.5 border-b border-white/10 px-2.5 py-2">
        <p className="text-[10px] font-medium uppercase tracking-wide text-white/40">Filters</p>
        {[
          ['declaredFk', 'Declared FK'],
          ['inferred', 'Inferred joins'],
          ['semantic', 'Semantic joins'],
          ['isolated', 'Isolated tables'],
          ['sensitive', 'Sensitive only'],
          ['missingDescription', 'Missing description'],
        ].map(([key, label]) => (
          <label key={key} className="flex items-center gap-2 text-[11px] text-white/70">
            <input
              type="checkbox"
              checked={Boolean(f[key])}
              onChange={(e) => setFilter(key, e.target.checked)}
              className="rounded border-white/20"
            />
            {label}
          </label>
        ))}
      </div>

      {warnings.length > 0 && (
        <div className="shrink-0 border-b border-white/10 px-2.5 py-2">
          <p className="text-[10px] font-medium uppercase tracking-wide text-amber-200/80">
            Warnings ({warnings.length})
          </p>
          <ul className="mt-1 max-h-24 space-y-1 overflow-y-auto">
            {warnings.slice(0, 12).map((w, i) => {
              const text =
                typeof w === 'string' ? w : w?.message || w?.code || JSON.stringify(w);
              return (
                <li key={w?.id || i} className="text-[10px] text-amber-100/70">
                  {text}
                </li>
              );
            })}
          </ul>
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto" role="listbox" aria-label="Tables">
        {listed.map((table) => {
          const active = selectedTableId === table.id || focusTableId === table.id;
          return (
            <button
              key={table.id}
              type="button"
              role="option"
              aria-selected={active}
              onClick={() => onSelectTable?.(table.id)}
              className={`w-full border-b border-white/5 px-3 py-2 text-left transition-colors ${
                active ? 'bg-[#8E51FF]/22' : 'hover:bg-white/[0.06]'
              }`}
            >
              <div className="truncate text-xs font-medium text-white/95">
                {table.business_name || table.name}
              </div>
              <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-white/45">
                <span className="truncate">{table.qualified_name || table.name}</span>
                <span className="rounded border border-white/10 px-1 capitalize">
                  {table.table_type || 'unknown'}
                </span>
                {table.contains_sensitive_columns && <span title="Sensitive">🔒</span>}
              </div>
            </button>
          );
        })}
        {listed.length === 0 && (
          <div className="px-3 py-8 text-center text-xs text-white/45">No tables match.</div>
        )}
      </div>
    </aside>
  );
};

export default DiagramSidebar;
