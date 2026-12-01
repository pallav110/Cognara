import React from 'react';
import {
  ChevronDown,
  ChevronRight,
  Clock,
  CheckCircle2,
  XCircle,
  Loader2,
  Brain,
  Search,
  Layers,
  Code2,
  ShieldCheck,
  Sparkles,
} from 'lucide-react';
import { phaseLabel, orderGroups } from '../utils/activityTimeline';

/**
 * ActivityTimeline — a premium, single-stream activity view for AI reasoning.
 *
 * Replaces the heavy nested-card accordion structure with one continuous
 * vertical timeline. Three levels of information:
 *
 *   1. Collapsed summary — a single header line with human-readable status.
 *   2. Activity timeline — every step in stream order, each with a status
 *      indicator, a concise title, and an expandable detail panel.
 *   3. Technical details — the step's narration (thoughtText), shown only when
 *      the user explicitly expands that step.
 *
 * Every step toggles independently: clicking a step's detail never collapses
 * its phase section or any sibling step. All interactive elements carry
 * aria-expanded and are keyboard-operable (Enter/Space on the step button,
 * Enter/Space on the phase header).
 */

const PHASE_ICONS = {
  analysis: Brain,
  investigation: Search,
  context: Layers,
  generation: Code2,
  sql_generation: Code2,
  validation: ShieldCheck,
  synthesis: Sparkles,
};

const STATUS_CONFIG = {
  pending: { label: 'Pending', dot: 'bg-gray-500', text: 'text-gray-500', ring: 'ring-gray-600/30' },
  running: { label: 'In progress', dot: 'bg-violet-500 animate-pulse', text: 'text-violet-400', ring: 'ring-violet-500/30' },
  done: { label: 'Completed', dot: 'bg-emerald-500', text: 'text-emerald-400', ring: 'ring-emerald-500/30' },
  warning: { label: 'Warning', dot: 'bg-orange-500', text: 'text-orange-400', ring: 'ring-orange-500/30' },
  error: { label: 'Failed', dot: 'bg-red-500', text: 'text-red-400', ring: 'ring-red-500/30' },
};

/** Overall timeline status from the steps' statuses. */
function computeOverallStatus(groups) {
  const steps = groups.flatMap((g) => g.steps);
  if (steps.length === 0) return 'pending';
  if (steps.some((s) => s.status === 'error')) return 'error';
  if (steps.some((s) => s.status === 'running')) return 'running';
  if (steps.some((s) => s.status === 'warning')) return 'warning';
  if (steps.every((s) => s.status === 'done')) return 'done';
  return 'pending';
}

/** The most "active" phase label to show in the header. */
function currentPhaseLabel(groups, connectionType) {
  const ordered = orderGroups(groups);
  // Prefer the last running step's phase, else the last group.
  let target = ordered[ordered.length - 1];
  for (let i = ordered.length - 1; i >= 0; i -= 1) {
    if (ordered[i].steps.some((s) => s.status === 'running')) {
      target = ordered[i];
      break;
    }
  }
  return phaseLabel(target.phaseKey, connectionType);
}

export const StatusDot = ({ status, size = 3 }) => {
  const config = STATUS_CONFIG[status] || STATUS_CONFIG.pending;
  const dotSize = size === 2 ? 'w-2 h-2' : size === 4 ? 'w-4 h-4' : 'w-3 h-3';
  return (
    <span
      aria-label={config.label}
      className={`inline-block ${dotSize} rounded-full flex-shrink-0 ${config.dot}`}
      aria-hidden="true"
    />
  );
};

export const StatusBadge = ({ status }) => {
  const config = STATUS_CONFIG[status] || STATUS_CONFIG.pending;
  return (
    <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium ${config.text} border ${config.ring}`}>
      <StatusDot status={status} size={2} />
      {config.label}
    </span>
  );
};

/** One phase section header within the timeline. */
export const PhaseHeader = ({ group, isOpen, onToggle, connectionType }) => {
  const Icon = PHASE_ICONS[group.phaseKey] ?? null;
  const label = phaseLabel(group.phaseKey, connectionType);
  const doneCount = group.steps.filter((s) => s.status === 'done').length;
  const runningCount = group.steps.filter((s) => s.status === 'running').length;

  return (
    <button
      type="button"
      onClick={onToggle}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onToggle();
        }
      }}
      aria-expanded={isOpen}
      aria-controls={`activity-phase-${group.phaseKey}`}
      className="flex items-center gap-2 px-3 py-2.5 w-full text-left hover:bg-white/5 transition-colors focus:outline-none"
    >
      {Icon && (
        <Icon className="w-3.5 h-3.5 text-violet-400 flex-shrink-0" aria-hidden="true" />
      )}
      <span className="text-xs font-medium text-[#F3F4F6] flex-1 min-w-0 truncate leading-tight">
        {label}
      </span>
      {group.steps.length > 0 && (
        <span className="text-[10px] text-gray-500 font-mono flex-shrink-0 shrink-0">
          {doneCount}/{group.steps.length}
        </span>
      )}
      {runningCount > 0 && (
        <div className="flex space-x-0.5 flex-shrink-0 shrink-0" aria-label="Running steps">
          {[0, 1, 2].map((i) => (
            <div
              key={i}
              className="w-1.5 h-1.5 bg-violet-400 rounded-full animate-bounce"
              style={{ animationDelay: `${i * 150}ms` }}
              aria-hidden="true"
            />
          ))}
        </div>
      )}
      <ChevronDown
        className={`w-3.5 h-3.5 text-[#6B7280] transition-transform duration-200 flex-shrink-0 shrink-0 ${isOpen ? 'rotate-180' : ''}`}
        aria-hidden="true"
      />
    </button>
  );
};

/** One step row in the continuous timeline. */
export const TimelineStep = ({ step, isLive, onToggle }) => {
  const hasDetail = Boolean(step.thoughtText && step.thoughtText.trim());
  const isRunning = step.status === 'running';

  return (
    <div className="group" data-testid="activity-step" data-step-id={step.stepId} data-step-status={step.status || 'pending'}>
      <button
        type="button"
        onClick={hasDetail ? onToggle : undefined}
        onKeyDown={(e) => {
          if (hasDetail && (e.key === 'Enter' || e.key === ' ')) {
            e.preventDefault();
            onToggle();
          }
        }}
        disabled={!hasDetail}
        aria-expanded={hasDetail ? Boolean(step.isOpen) : undefined}
        aria-haspopup={hasDetail ? 'true' : undefined}
        className={`flex items-center gap-2.5 px-3 py-2 w-full text-left transition-colors focus:outline-none ${
          hasDetail
            ? 'hover:bg-white/[0.03] cursor-pointer'
            : 'cursor-default opacity-60'
        }`}
      >
        <StatusDot status={step.status} size={3} />
        <span
          className={`text-[13px] flex-1 min-w-0 leading-tight ${
            step.status === 'pending' ? 'text-gray-500' : 'text-gray-300'
          } truncate`}
          title={step.title}
        >
          {step.title}
        </span>
        {isRunning && (
          <span className="text-[10px] text-violet-500 flex-shrink-0 shrink-0 animate-pulse">●</span>
        )}
        {!isRunning && step.status !== 'pending' && (
          <StatusDot status={step.status} size={2} />
        )}
        {hasDetail && (
          <ChevronRight
            className={`w-3.5 h-3.5 text-gray-600 transition-transform duration-200 flex-shrink-0 shrink-0 ${step.isOpen ? 'rotate-90' : ''}`}
            aria-hidden="true"
          />
        )}
      </button>
      {step.isOpen && hasDetail && (
        <div className="border-t border-white/[0.06] bg-white/[0.02] px-3 pb-3 pt-2">
          <p
            className="text-[11px] text-gray-400 leading-relaxed break-words whitespace-pre-wrap"
            data-testid="activity-step-detail"
          >
            {step.thoughtText}
            {isLive && step.status === 'running' && <span className="animate-pulse ml-0.5">▌</span>}
          </p>
        </div>
      )}
    </div>
  );
};

/**
 * ActivityTimeline — the premium single-stream activity view.
 *
 * `groups` are phase groups as produced by `activityTimeline.js` (upsertStep,
 * appendNarration, completeStep, etc.). They are rendered in canonical pipeline
 * order, and every step inside a group renders in stream order — one continuous
 * vertical list, no nested cards.
 *
 * Three levels of information:
 *   1. Collapsed summary — the header bar (always visible), clickable to expand/collapse.
 *   2. Activity timeline — every step in stream order, each with a status
 *      indicator, concise title, and an expandable detail panel.
 *   3. Technical details — the step's narration (thoughtText), shown only when
 *      the user explicitly expands that step.
 *
 * Every step toggles independently: clicking a step's detail never collapses
 * its phase section or any sibling step. All interactive elements carry
 * aria-expanded and are keyboard-operable (Enter/Space).
 *
 * Props:
 *   groups            — phase groups (required)
 *   isLive            — whether this is the live (currently streaming) row
 *   connectionType    — connection type for phase labels (e.g. 'postgres'/'mongodb')
 *   onToggleStep      — (groups, stepId) => groups  — called when a step is toggled
 *   onToggleGroup     — (groups, phaseKey) => groups  — called when a phase header is toggled
 *   onCollapseToggle  — () => void                  — called when the header is clicked
 *   headerStatus      — optional override for the header status text
 *   headerElapsed     — optional elapsed-time string shown in the header
 *   collapsed         — when true, only the header is shown (level 1: collapsed summary)
 */
export const ActivityTimeline = ({
  groups,
  isLive = false,
  connectionType = null,
  onToggleStep,
  onToggleGroup,
  onCollapseToggle,
  headerStatus,
  headerElapsed,
  collapsed = false,
}) => {
  const ordered = orderGroups(groups);
  const overall = headerStatus || computeOverallStatus(groups);
  const currentPhase = currentPhaseLabel(ordered, connectionType);
  const totalSteps = ordered.reduce((sum, g) => sum + g.steps.length, 0);
  const doneSteps = ordered.reduce((sum, g) => sum + g.steps.filter((s) => s.status === 'done').length, 0);

  if (ordered.length === 0) return null;

  return (
    <div className="rounded-xl border border-white/[0.06] bg-[#0F1016] overflow-hidden flex flex-col">
      {/* Level 1: collapsed summary header — always visible, clickable to expand/collapse */}
      <button
        type="button"
        onClick={onCollapseToggle}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onCollapseToggle?.();
          }
        }}
        aria-expanded={!collapsed}
        aria-controls="activity-timeline-steps"
        className="flex items-center gap-2 px-3 py-2.5 w-full text-left hover:bg-white/[0.03] transition-colors focus:outline-none"
      >
        <StatusDot status={overall} size={3} />
        <span className="text-xs font-medium text-[#F3F4F6] flex-1 min-w-0 truncate leading-tight">
          {currentPhase}
        </span>
        <StatusBadge status={overall} />
        {headerElapsed && (
          <span className="text-[10px] text-gray-500 flex-shrink-0 shrink-0">{headerElapsed}</span>
        )}
        {totalSteps > 0 && (
          <span className="text-[10px] text-gray-500 flex-shrink-0 shrink-0">
            {doneSteps}/{totalSteps} steps
          </span>
        )}
        <ChevronDown
          className={`w-3.5 h-3.5 text-[#6B7280] transition-transform duration-200 flex-shrink-0 shrink-0 ${!collapsed ? 'rotate-180' : ''}`}
          aria-hidden="true"
        />
      </button>

      {/* Levels 2 & 3: activity timeline + optional technical details */}
      {!collapsed && (
        <div id="activity-timeline-steps" className="divide-y divide-white/[0.06]">
          {ordered.map((group) => (
            <div key={group.phaseKey} data-testid="activity-group" data-phase={group.phaseKey}>
              <PhaseHeader
                group={group}
                isOpen={group.isOpen}
                onToggle={() => onToggleGroup(group.phaseKey)}
                connectionType={connectionType}
              />
              {group.isOpen && group.steps.length > 0 && (
                <div className="px-2 pb-2 pt-1">
                  {group.steps.map((step) => (
                    <TimelineStep
                      key={step.stepId}
                      step={step}
                      isLive={isLive}
                      onToggle={() => onToggleStep(step.stepId)}
                    />
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

export default ActivityTimeline;
