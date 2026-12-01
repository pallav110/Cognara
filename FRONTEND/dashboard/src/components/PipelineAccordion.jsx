import React from 'react';
import { ChevronDown, Brain, Search, Layers, Code2, ShieldCheck, Sparkles } from 'lucide-react';
import { PHASE_LABELS, phaseLabel } from '../utils/activityTimeline';

// ── Legacy single-step accordion (used by ReportAIChat / DashboardAIChat) ─────

export const PHASE_TITLES = {
  table_scan: 'Identifying relevant tables',
  schema_read: 'Reading schema structure',
  sql_generation: 'Generating SQL query',
  synthesis: 'Composing analysis',
};

export const buildPhaseBadge = (phase, detail, runtimeMs) => {
  if (phase === 'synthesis') return runtimeMs != null ? `${runtimeMs}ms` : (detail || '');
  if (phase === 'sql_generation') {
    return detail
      ? `${detail}${runtimeMs != null ? ` · ${runtimeMs}ms` : ''}`
      : runtimeMs != null ? `${runtimeMs}ms` : '';
  }
  return detail || '';
};

export const PipelineAccordion = ({ phaseItem, isLive, onToggle }) => {
  const { phase, status, subtitle, thoughtText, badge, isOpen } = phaseItem;
  const title = PHASE_TITLES[phase] || phase;
  const isRunning = status === 'running';

  return (
    <div className="rounded-lg border border-[#383838] bg-[#15161A] overflow-hidden">
      <button
        onClick={onToggle}
        className="flex items-center gap-2 px-3 py-2 w-full text-left hover:bg-[#25262A] transition-colors"
      >
        {isRunning ? (
          <div className="flex space-x-0.5 flex-shrink-0">
            <div className="w-1.5 h-1.5 bg-[#8E51FF] rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
            <div className="w-1.5 h-1.5 bg-[#8E51FF] rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
            <div className="w-1.5 h-1.5 bg-[#8E51FF] rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
          </div>
        ) : (
          <div className="w-4 h-4 rounded-full bg-[#8E51FF]/20 flex items-center justify-center flex-shrink-0">
            <svg className="w-2.5 h-2.5 text-[#C4A7FF]" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
              <path d="M2 6l3 3 5-5" />
            </svg>
          </div>
        )}
        <span className="text-xs font-medium text-gray-400 flex-1 min-w-0 truncate">{title}</span>
        {badge && !isRunning && (
          <span className="text-[10px] text-gray-500 font-mono flex-shrink-0 mr-1">{badge}</span>
        )}
        <ChevronDown className={`w-3 h-3 text-gray-500 transition-transform duration-200 flex-shrink-0 ${isOpen ? 'rotate-180' : ''}`} />
      </button>
      {isOpen && (
        <div className="px-3 pb-3 border-t border-[#383838]">
          {thoughtText ? (
            <p className="text-xs text-gray-500 font-mono leading-relaxed break-words whitespace-pre-wrap pt-2">
              {thoughtText}
              {isLive && isRunning && <span className="animate-pulse">▌</span>}
            </p>
          ) : subtitle ? (
            <p className="text-[11px] text-gray-500 pt-2">{subtitle}</p>
          ) : (
            <p className="text-[11px] text-gray-500 pt-2 italic">Processing…</p>
          )}
        </div>
      )}
    </div>
  );
};

// ── Phase-group accordion (chat timeline + admin playground) ──────────────────
//
// State lives with the caller (see utils/activityTimeline). These components
// are presentational: they render what they are given and report clicks. That
// is what keeps a step's open state independent from its group's — there is no
// shared "expanded" flag to fight over.

export const PHASE_CONFIG = {
  analysis:      { label: PHASE_LABELS.analysis,      Icon: Brain },
  investigation: { label: PHASE_LABELS.investigation, Icon: Search },
  context:       { label: PHASE_LABELS.context,       Icon: Layers },
  generation:    { label: PHASE_LABELS.generation,    Icon: Code2 },
  sql_generation: { label: PHASE_LABELS.sql_generation, Icon: Code2 },
  validation:    { label: PHASE_LABELS.validation,    Icon: ShieldCheck },
  synthesis:     { label: PHASE_LABELS.synthesis,     Icon: Sparkles },
};

// Re-exported from the pure module so existing imports keep working.
export { NODE_TO_PHASE, ensureGroup, updateGroup } from '../utils/activityTimeline';

export const StepStatusIndicator = ({ status }) => {
  if (status === 'running') {
    return (
      <span className="w-4 h-4 flex items-center justify-center flex-shrink-0" aria-label="In progress">
        <span className="w-2 h-2 rounded-full bg-violet-400 animate-pulse" />
      </span>
    );
  }
  if (status === 'done') {
    return (
      <span className="w-4 h-4 rounded-full bg-green-500/20 flex items-center justify-center flex-shrink-0" aria-label="Completed">
        <svg className="w-2.5 h-2.5 text-green-400" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
          <path d="M2 6l3 3 5-5" />
        </svg>
      </span>
    );
  }
  if (status === 'warning') {
    return (
      <span className="w-4 h-4 flex items-center justify-center flex-shrink-0" aria-label="Completed with a warning">
        <svg className="w-3.5 h-3.5 text-orange-400" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
          <path d="M8 2L1.5 14h13L8 2zm0 3l4.5 8h-9L8 5zm-.5 2.5h1v3h-1v-3zm0 4h1v1h-1v-1z" />
        </svg>
      </span>
    );
  }
  if (status === 'error') {
    return (
      <span className="w-4 h-4 rounded-full bg-red-500/20 flex items-center justify-center flex-shrink-0" aria-label="Failed">
        <svg className="w-2.5 h-2.5 text-red-400" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
          <path d="M2 2l8 8M10 2l-8 8" />
        </svg>
      </span>
    );
  }
  // Pending: neutral, not an error and not a completion.
  return (
    <span className="w-4 h-4 flex items-center justify-center flex-shrink-0" aria-label="Pending">
      <span className="w-1.5 h-1.5 rounded-full bg-gray-600" />
    </span>
  );
};

export const StepItem = ({ step, isLive, onToggle }) => {
  const hasDetail = Boolean(step.thoughtText);
  return (
    <div className="rounded-xl border border-white/[0.06] bg-[#0F1016] overflow-hidden">
      <button
        type="button"
        onClick={hasDetail ? onToggle : undefined}
        disabled={!hasDetail}
        aria-expanded={hasDetail ? Boolean(step.isOpen) : undefined}
        data-testid="activity-step"
        data-step-id={step.stepId}
        data-step-status={step.status || 'pending'}
        className={`flex items-center gap-2.5 px-3 py-2 w-full text-left ${
          hasDetail ? 'hover:bg-white/[0.04] cursor-pointer' : 'cursor-default'
        } transition-colors`}
      >
        <StepStatusIndicator status={step.status} />
        <span className={`text-[13px] flex-1 min-w-0 leading-tight ${step.status === 'pending' ? 'text-gray-500' : 'text-gray-300'}`}>
          {step.title}
        </span>
        {hasDetail && (
          <ChevronDown
            className={`w-3.5 h-3.5 text-gray-500 transition-transform duration-200 flex-shrink-0 ${step.isOpen ? 'rotate-180' : ''}`}
          />
        )}
      </button>
      {step.isOpen && hasDetail && (
        <div className="px-3 pb-2.5 border-t border-white/[0.06]">
          <p className="text-[11px] text-gray-500 font-mono leading-relaxed break-words whitespace-pre-wrap pt-2">
            {step.thoughtText}
            {isLive && step.status === 'running' && <span className="animate-pulse">▌</span>}
          </p>
        </div>
      )}
    </div>
  );
};

export const PhaseGroupAccordion = ({ group, isLive, onToggleGroup, onToggleStep, connectionType = null }) => {
  const label = phaseLabel(group.phaseKey, connectionType);
  const Icon = PHASE_CONFIG[group.phaseKey]?.Icon ?? null;
  const hasRunning = group.steps.some((s) => s.status === 'running');
  const doneCount = group.steps.filter((s) => s.status === 'done').length;

  return (
    <div className="rounded-2xl border border-white/10 bg-[#1B1C21] overflow-hidden" data-testid="activity-group" data-phase={group.phaseKey}>
      <button
        type="button"
        onClick={onToggleGroup}
        aria-expanded={Boolean(group.isOpen)}
        className="flex items-center gap-2.5 px-4 py-3 w-full text-left hover:bg-white/5 transition-colors"
      >
        {Icon && <Icon className="w-4 h-4 text-violet-400 flex-shrink-0" aria-hidden="true" />}
        <div className="flex-1 min-w-0">
          <p className="text-[15px] sm:text-base font-medium text-[#F3F4F6] leading-tight truncate">{label}</p>
          {group.subtitle && (
            <p className="text-[11px] text-gray-400 break-words mt-0.5">{group.subtitle}</p>
          )}
        </div>
        {group.steps.length > 0 && !hasRunning && (
          <span className="text-[10px] text-gray-500 font-mono flex-shrink-0">
            {doneCount}/{group.steps.length}
          </span>
        )}
        {hasRunning && (
          <div className="flex space-x-0.5 flex-shrink-0 mr-1" aria-label="Running">
            <div className="w-1.5 h-1.5 bg-violet-400 rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
            <div className="w-1.5 h-1.5 bg-violet-400 rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
            <div className="w-1.5 h-1.5 bg-violet-400 rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
          </div>
        )}
        <ChevronDown
          className={`w-4 h-4 text-[#6B7280] transition-transform duration-200 flex-shrink-0 ${group.isOpen ? 'rotate-180' : ''}`}
          aria-hidden="true"
        />
      </button>

      {group.isOpen && group.steps.length > 0 && (
        <div className="border-t border-white/10 px-3 pb-3 pt-2 flex flex-col gap-1.5">
          {group.steps.map((step) => (
            <StepItem
              key={step.stepId}
              step={step}
              isLive={isLive}
              onToggle={() => onToggleStep(step.stepId)}
            />
          ))}
        </div>
      )}
    </div>
  );
};
