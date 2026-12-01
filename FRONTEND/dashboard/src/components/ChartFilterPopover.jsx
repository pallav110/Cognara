import React, { useState, useRef, useEffect } from 'react';
import { Filter, ChevronDown, ChevronRight, X } from 'lucide-react';

const MVP_TYPES = new Set(['category', 'month']);

/**
 * Filter icon + popover: click label to expand and show value chips (chat + dashboard charts).
 *
 * When `controlledOpen` + `onOpenChange` are provided the component runs in
 * controlled mode and hides its own trigger button (the parent drives open/close).
 */
const ChartFilterPopover = ({
  filters = [],
  activeFilters = {},
  disabled = false,
  onSelectValue,
  onClearField,
  onClearAll,
  /** Slightly tighter styling for dashboard widget header */
  compact = false,
  /** Controlled open state — when provided the internal button is hidden */
  controlledOpen,
  /** Called with the next boolean when the popover wants to close itself */
  onOpenChange,
}) => {
  const [internalOpen, setInternalOpen] = useState(false);
  const [expandedField, setExpandedField] = useState(null);
  const wrapRef = useRef(null);

  const isControlled = controlledOpen !== undefined;
  const open = isControlled ? controlledOpen : internalOpen;
  const setOpen = (val) => {
    if (isControlled) {
      onOpenChange?.(val);
    } else {
      setInternalOpen(val);
    }
  };

  const visible = filters.filter((f) => f && MVP_TYPES.has(f.type));
  if (!visible.length) return null;

  useEffect(() => {
    if (!open) return;
    const close = (e) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target)) {
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', close);
    return () => document.removeEventListener('mousedown', close);
  }, [open]);

  const hasActive = Object.keys(activeFilters).some(
    (k) => activeFilters[k] != null && activeFilters[k] !== ''
  );

  const btnClass = compact
    ? 'relative p-1.5 rounded-md border border-white/10 text-slate-400 hover:text-slate-200 hover:bg-white/5 transition-colors disabled:opacity-50'
    : 'relative p-2 rounded-md border border-white/10 text-slate-400 hover:text-slate-200 hover:bg-white/5 transition-colors disabled:opacity-50';

  return (
    <div className="relative" ref={wrapRef}>
      {!isControlled && (
        <button
          type="button"
          onClick={() => setOpen((o) => !o)}
          disabled={disabled}
          className={btnClass}
          title="Filter chart"
          aria-expanded={open}
          aria-haspopup="true"
        >
          <Filter className={compact ? 'w-3.5 h-3.5' : 'w-4 h-4'} />
          {hasActive && (
            <span className="absolute top-0.5 right-0.5 w-2 h-2 bg-[#7B61FF] rounded-full border border-[#25262A]" />
          )}
        </button>
      )}
      {open && (
        <div
          className={`absolute right-0 mt-1 w-64 max-h-80 overflow-y-auto bg-[#1a1b20] border border-white/10 rounded-xl shadow-2xl z-[60] py-1 ${
            compact ? 'text-xs' : ''
          }`}
        >
          <div className="flex items-center justify-between px-3 py-2 border-b border-white/10">
            <span className="text-xs font-semibold text-slate-300">Filters</span>
            {hasActive && (
              <button
                type="button"
                className="text-xs text-slate-400 hover:text-slate-200 transition-colors"
                onClick={() => onClearAll?.()}
              >
                Clear all
              </button>
            )}
          </div>
          {visible.map((group) => {
            const field = group.field;
            const label = group.label || field;
            const values = Array.isArray(group.values) ? group.values : [];
            const expanded = expandedField === field;
            const selected = activeFilters[field];

            return (
              <div key={field} className="border-b border-white/5 last:border-0">
                <div className="flex items-stretch">
                  <button
                    type="button"
                    className="flex-1 flex items-center justify-between px-3 py-2 text-left text-sm text-slate-200 hover:bg-white/5 transition-colors min-w-0"
                    onClick={() =>
                      setExpandedField((f) => (f === field ? null : field))
                    }
                  >
                    <span className="flex items-center gap-2 min-w-0">
                      {expanded ? (
                        <ChevronDown className="w-4 h-4 flex-shrink-0 text-slate-500" />
                      ) : (
                        <ChevronRight className="w-4 h-4 flex-shrink-0 text-slate-500" />
                      )}
                      <span className="truncate">{label}</span>
                      {selected != null && selected !== '' && (
                        <span className="text-xs font-normal text-[#7B61FF] truncate">
                          ({selected})
                        </span>
                      )}
                    </span>
                  </button>
                  {selected != null && selected !== '' && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        onClearField(field);
                      }}
                      className="px-2 flex items-center text-slate-500 hover:text-slate-300 hover:bg-white/5 transition-colors"
                      title={`Clear ${label}`}
                      aria-label={`Clear ${label}`}
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  )}
                </div>
                {expanded && (
                  <div className="px-3 pb-2 pl-9 flex flex-wrap gap-1.5">
                    {values.map((v) => {
                      const isActive = selected === v;
                      return (
                        <button
                          key={String(v)}
                          type="button"
                          disabled={disabled}
                          onClick={() => onSelectValue(field, v, group.type)}
                          className={`px-2.5 py-1 text-xs rounded-full border transition-colors ${
                            isActive
                              ? 'bg-[#7B61FF] text-white border-[#7B61FF] shadow-sm'
                              : 'bg-white/5 text-slate-300 border-white/10 hover:bg-white/10 hover:text-slate-100'
                          } disabled:opacity-50`}
                        >
                          {v}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

export default ChartFilterPopover;
