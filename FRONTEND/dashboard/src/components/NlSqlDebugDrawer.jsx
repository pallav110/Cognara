import React, { useEffect, useMemo, useState } from 'react';
import { Bug, ChevronDown, ChevronRight, Loader2, PanelRightClose } from 'lucide-react';
import { fetchNlSqlDebugTrace } from '../utils/nlSqlDebug';

function JsonBlock({ value, emptyLabel = '—' }) {
  if (value == null || (typeof value === 'object' && !Array.isArray(value) && Object.keys(value).length === 0)) {
    return <p className="text-xs text-gray-500 italic">{emptyLabel}</p>;
  }
  let text;
  try {
    text = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  } catch {
    text = String(value);
  }
  return (
    <pre className="text-[11px] leading-relaxed text-gray-200 bg-black/40 border border-white/10 rounded-md p-3 overflow-x-auto max-h-72 whitespace-pre-wrap break-words">
      {text}
    </pre>
  );
}

function CollapseSection({ title, defaultOpen = false, children, badge = null }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="border border-white/10 rounded-md overflow-hidden bg-black/20">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center gap-2 px-3 py-2 text-left hover:bg-white/5 transition-colors"
      >
        {open ? (
          <ChevronDown className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
        ) : (
          <ChevronRight className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
        )}
        <span className="text-[11px] uppercase tracking-wide text-gray-400 font-medium flex-1">
          {title}
        </span>
        {badge}
      </button>
      {open && <div className="px-3 pb-3 border-t border-white/10 pt-2">{children}</div>}
    </div>
  );
}

function ColumnRow({ column }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded-md border border-white/10 bg-white/[0.03]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center gap-2 px-2.5 py-1.5 text-left hover:bg-white/5 transition-colors"
      >
        {open ? (
          <ChevronDown className="w-3 h-3 text-gray-500 flex-shrink-0" />
        ) : (
          <ChevronRight className="w-3 h-3 text-gray-500 flex-shrink-0" />
        )}
        <span className="text-xs text-slate-200 font-mono truncate">{column.name}</span>
      </button>
      {open && (
        <div className="px-2.5 pb-2 border-t border-white/10 pt-1.5">
          <p className="text-[11px] text-gray-400 leading-relaxed">
            {column.description || 'No description stored'}
          </p>
        </div>
      )}
    </div>
  );
}

function TableRow({ table, columns }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded-md border border-white/10 bg-white/5">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center gap-2 px-3 py-2 text-left hover:bg-white/5 transition-colors"
      >
        {open ? (
          <ChevronDown className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
        ) : (
          <ChevronRight className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
        )}
        <span className="text-sm text-white font-medium truncate flex-1">{table.name}</span>
        {columns.length > 0 && (
          <span className="text-[10px] text-gray-500 flex-shrink-0">{columns.length} cols</span>
        )}
      </button>
      {open && (
        <div className="px-3 pb-3 space-y-2 border-t border-white/10 pt-2">
          <p className="text-xs text-gray-400 leading-relaxed">
            {table.description || 'No description stored'}
          </p>
          {columns.length > 0 && (
            <div className="space-y-1.5">
              <p className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">Columns</p>
              {columns.map((c) => (
                <ColumnRow key={`${c.table}.${c.name}`} column={c} />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function EnrichmentBlock({ enrichment }) {
  const tables = Array.isArray(enrichment?.tables) ? enrichment.tables : [];
  const columns = Array.isArray(enrichment?.columns) ? enrichment.columns : [];

  const grouped = useMemo(() => {
    const byTable = new Map();
    for (const t of tables) {
      const key = String(t.name || '').toLowerCase();
      if (!key) continue;
      byTable.set(key, { table: t, columns: [] });
    }
    for (const c of columns) {
      const key = String(c.table || '').toLowerCase();
      if (!key) continue;
      if (!byTable.has(key)) {
        byTable.set(key, { table: { name: c.table, description: '' }, columns: [] });
      }
      byTable.get(key).columns.push(c);
    }
    return Array.from(byTable.values());
  }, [tables, columns]);

  if (!grouped.length) return null;

  return (
    <div className="space-y-2">
      <p className="text-[11px] uppercase tracking-wide text-gray-400 font-medium">Grounded tables</p>
      {grouped.map(({ table, columns: cols }) => (
        <TableRow key={table.name} table={table} columns={cols} />
      ))}
    </div>
  );
}

function StepAccordion({ step, defaultOpen = false }) {
  const [open, setOpen] = useState(defaultOpen);
  const title = step?.title || step?.name || 'Step';
  const latency = step?.latency_ms != null ? `${step.latency_ms} ms` : null;

  return (
    <div className="border border-white/10 rounded-lg overflow-hidden bg-[#161821]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center gap-2 px-4 py-3 text-left hover:bg-white/5 transition-colors"
      >
        {open ? (
          <ChevronDown className="w-4 h-4 text-gray-400 flex-shrink-0" />
        ) : (
          <ChevronRight className="w-4 h-4 text-gray-400 flex-shrink-0" />
        )}
        <div className="flex-1 min-w-0">
          <p className="text-sm text-white font-medium truncate">{title}</p>
          <p className="text-[11px] text-gray-500 mt-0.5">
            {step?.name}
            {latency ? ` · ${latency}` : ''}
            {step?.status ? ` · ${step.status}` : ''}
          </p>
        </div>
      </button>
      {open && (
        <div className="px-4 pb-4 space-y-3 border-t border-white/10 pt-3">
          <CollapseSection title="Input">
            <JsonBlock value={step?.input} emptyLabel="No input captured" />
          </CollapseSection>
          <CollapseSection title="Output">
            <JsonBlock value={step?.output} emptyLabel="No output captured" />
          </CollapseSection>
          {step?.name === 'grounding' && <EnrichmentBlock enrichment={step?.enrichment} />}
          {step?.error && (
            <CollapseSection title="Error" defaultOpen>
              <JsonBlock value={step.error} />
            </CollapseSection>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * Push sidebar (not overlay) — parent flex row shrinks chat when open.
 */
const NlSqlDebugDrawer = ({ isOpen, onClose, runId, messageId, connectionId }) => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [trace, setTrace] = useState(null);

  useEffect(() => {
    if (!isOpen) return undefined;
    let cancelled = false;

    const load = async () => {
      setLoading(true);
      setError(null);
      setTrace(null);
      try {
        const data = await fetchNlSqlDebugTrace({ runId, messageId, connectionId });
        if (!cancelled) setTrace(data);
      } catch (err) {
        if (!cancelled) setError(err?.message || String(err));
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    load();
    return () => {
      cancelled = true;
    };
  }, [isOpen, runId, messageId, connectionId]);

  if (!isOpen) return null;

  const steps = Array.isArray(trace?.steps) ? trace.steps : [];

  return (
    <aside
      className="flex-shrink-0 w-[min(420px,42vw)] min-w-[280px] h-screen sticky top-0 border-l border-white/10 bg-[#11131A] flex flex-col"
      aria-label="NL-SQL debug sidebar"
    >
      <div className="flex-shrink-0 border-b border-white/10 px-4 py-3 flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Bug className="w-4 h-4 text-violet-300 flex-shrink-0" />
          <div className="min-w-0">
            <h2 className="text-sm font-semibold text-white truncate">NL-SQL Debug</h2>
            <p className="text-[10px] text-gray-500 truncate">
              {trace?.langsmith_run_id || runId || (messageId ? `message ${messageId}` : '—')}
              {trace?.latency_ms != null ? ` · ${trace.latency_ms} ms` : ''}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-1 flex-shrink-0">
          <button
            type="button"
            onClick={onClose}
            className="text-gray-400 hover:text-white transition-colors p-1"
            title="Collapse debug panel"
          >
            <PanelRightClose className="w-4 h-4" />
          </button>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-4">
        {loading && (
          <div className="text-center py-12">
            <Loader2 className="w-7 h-7 animate-spin text-violet-400 mx-auto" />
            <p className="mt-3 text-gray-400 text-sm">Loading LangSmith trace…</p>
          </div>
        )}

        {!loading && error && (
          <div className="rounded-lg border border-red-400/30 bg-red-500/10 px-3 py-2 text-sm text-red-200">
            {error}
          </div>
        )}

        {!loading && !error && steps.length === 0 && (
          <div className="text-center py-12">
            <Bug className="w-9 h-9 text-gray-500 mx-auto mb-3" />
            <p className="text-gray-400 text-sm">No accordion steps found in this trace.</p>
          </div>
        )}

        {!loading && !error && steps.length > 0 && (
          <div className="space-y-2.5">
            {steps.map((step, idx) => (
              <StepAccordion
                key={step.run_id || `${step.name}-${idx}`}
                step={step}
                defaultOpen={idx === 0}
              />
            ))}
          </div>
        )}
      </div>
    </aside>
  );
};

export default NlSqlDebugDrawer;
