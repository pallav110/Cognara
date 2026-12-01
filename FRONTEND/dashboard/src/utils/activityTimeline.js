/**
 * The one activity-timeline model the chat UI speaks.
 *
 * Every activity step lives in a phase group, and every group has its own
 * open/closed state; a step's open state is independent of its group's, so
 * clicking a step never collapses the group around it and vice versa.
 *
 * What this module will NOT do: put model chain-of-thought in the timeline.
 * Steps carry a short user-facing title and, at most, a concise narration the
 * backend already wrote for display. Raw model reasoning is never accepted
 * here — see `sanitizeActivityText`, which is applied on every write path.
 *
 * Deliberately free of React and icon imports: the state transitions are pure
 * and are unit-tested directly with `node --test`.
 */

import { generationPhaseLabel } from './mongoConnection.js';

// Display labels for every phase the backends emit. A phase missing here would
// render as a raw key (e.g. "synthesis") in the accordion.
export const PHASE_LABELS = {
  analysis: 'Analyzing your request',
  investigation: 'Researching your data',
  context: 'Building query context',
  generation: 'Writing the SQL query',
  sql_generation: 'Writing the SQL query',
  validation: 'Checking the results',
  synthesis: 'Synthesizing response',
};

// Maps pipeline node names to their display phase when the event carries no
// `phase` field of its own.
export const NODE_TO_PHASE = {
  mini_explainer:    'analysis',
  phase1:            'analysis',
  intent_analyzer:   'analysis',
  planner:           'analysis',
  doc_understand:    'analysis',
  grounding:         'context',
  phase3:            'context',
  context_assembler: 'context',
  sql_decomposer:    'context',
  group_hop_plan:    'context',
  phase4:            'validation',
  sql_generator:     'generation',
  sql_modifier:      'sql_generation',
  validator:         'validation',
  group_hop_exec:    'generation',
  group_hop:         'generation',
  executer:          'generation',
  doc_research:      'investigation',
  doc_compose:       'synthesis',
  engine_branch:     'investigation',
  engine_parallel:   'investigation',
  engine_compose:    'synthesis',
  synthesiser:       'synthesis',
  explainer:         'synthesis',
  meta_agent:        'synthesis',
};

/** The display label for a phase, connection-type aware for the SQL phase. */
export function phaseLabel(phaseKey, connectionType = null) {
  if (phaseKey === 'generation' || phaseKey === 'sql_generation') {
    return generationPhaseLabel(connectionType);
  }
  return PHASE_LABELS[phaseKey] ?? String(phaseKey || 'Working');
}

/** Resolve the phase for an event: explicit `phase` wins, else the node map. */
export function resolvePhase(phase, node) {
  return phase || (node ? NODE_TO_PHASE[node] : null) || null;
}

const MAX_TITLE_CHARS = 500;
const MAX_NARRATION_CHARS = 600;

export { MAX_NARRATION_CHARS };

/**
 * Trim a step title / narration to something a reader can scan.
 *
 * A title is a label, not a paragraph: the first sentence, collapsed
 * whitespace, hard-capped. This is presentation hygiene, not censorship — the
 * backend is responsible for never sending raw chain-of-thought, and this keeps
 * a stray reasoning dump from turning the timeline into a wall of text.
 */
export function sanitizeActivityText(value, { max = MAX_TITLE_CHARS } = {}) {
  const text = String(value ?? '').replace(/\s+/g, ' ').trim();
  if (!text) return '';
  if (text.length <= max) return text;
  const cut = text.slice(0, max);
  const lastBreak = Math.max(cut.lastIndexOf('. '), cut.lastIndexOf('? '), cut.lastIndexOf('! '));
  return (lastBreak > max * 0.5 ? cut.slice(0, lastBreak + 1) : cut.trimEnd()) + '…';
}

/** Add a group only if it is not already present, preserving stream order. */
export const ensureGroup = (prev, phaseKey) => {
  if (!phaseKey) return prev;
  if (prev.find((g) => g.phaseKey === phaseKey)) return prev;
  return [...prev, { phaseKey, subtitle: '', isOpen: true, steps: [] }];
};

/** Apply an updater to one group; every other group passes through unchanged. */
export const updateGroup = (groups, phaseKey, updater) =>
  groups.map((g) => (g.phaseKey === phaseKey ? updater(g) : g));

/**
 * Upsert one step by id, ensuring it lives in exactly one group.
 *
 * The bug this exists for: the backend can announce the same node under two
 * phases (a `thinking` frame with the default phase, then a `reasoning_start`
 * with the real one). Keying by step id alone would paint the same step twice,
 * once in each group. Whichever event arrives last wins the phase, and the
 * step is removed from every other group first.
 */
export function upsertStep(groups, phaseKey, step) {
  if (!phaseKey || !step?.stepId) return groups;
  const withoutStep = groups.map((g) =>
    g.steps.some((s) => s.stepId === step.stepId)
      ? { ...g, steps: g.steps.filter((s) => s.stepId !== step.stepId) }
      : g
  );
  const withGroup = ensureGroup(withoutStep, phaseKey);
  return updateGroup(withGroup, phaseKey, (g) => {
    const existing = g.steps.find((s) => s.stepId === step.stepId);
    return {
      ...g,
      steps: existing
        ? g.steps.map((s) => (s.stepId === step.stepId ? { ...s, ...step } : s))
        : [...g.steps, step],
    };
  });
}

/**
 * Append streamed narration to the step it belongs to.
 *
 * Resolution order is explicit id first, then the node-derived id, then the
 * last running step — the same order the stream guarantees, so a token with no
 * node can still land in the right place instead of creating a new step.
 */
export function appendNarration(groups, { stepId, syntheticId, content, open = true }) {
  const text = String(content ?? '');
  if (!text) return groups;

  const targetId = (stepId && groups.some((g) => g.steps.some((s) => s.stepId === stepId)))
    ? stepId
    : (syntheticId && groups.some((g) => g.steps.some((s) => s.stepId === syntheticId)))
      ? syntheticId
      : null;

  if (targetId) {
    return groups.map((g) => ({
      ...g,
      steps: g.steps.map((s) =>
        s.stepId === targetId
          ? {
              ...s,
              thoughtText: sanitizeActivityText(
                `${s.thoughtText ? s.thoughtText.trimEnd() + ' ' : ''}${text}`,
                { max: MAX_NARRATION_CHARS },
              ),
              isOpen: open || s.isOpen,
            }
          : s
      ),
    }));
  }

  // Fallback: the last running step in the last group that has steps.
  const lastGroup = [...groups].reverse().find((g) => g.steps.length > 0);
  if (!lastGroup) return groups;
  const lastStep = [...lastGroup.steps].reverse().find((s) => s.status === 'running');
  if (!lastStep) return groups;
  return updateGroup(groups, lastGroup.phaseKey, (g) => ({
    ...g,
    steps: g.steps.map((s) =>
      s.stepId === lastStep.stepId
        ? {
            ...s,
            thoughtText: sanitizeActivityText(
              `${s.thoughtText ? s.thoughtText.trimEnd() + ' ' : ''}${text}`,
              { max: MAX_NARRATION_CHARS },
            ),
            isOpen: open || s.isOpen,
          }
        : s
    ),
  }));
}

/** Mark a step finished, by id. */
export function completeStep(groups, stepId, { title = '', status = 'done' } = {}) {
  if (!stepId) return groups;
  return groups.map((g) => ({
    ...g,
    steps: g.steps.map((s) =>
      s.stepId === stepId ? { ...s, title: sanitizeActivityText(title) || s.title, status } : s
    ),
  }));
}

/** Toggle one group without touching any group's steps or any step's state. */
export const toggleGroup = (groups, phaseKey) =>
  groups.map((g) => (g.phaseKey === phaseKey ? { ...g, isOpen: !g.isOpen } : g));

/**
 * Toggle one step without touching the group's open state.
 * This is the independent-nesting requirement: a child click must not collapse
 * its parent, and a parent click must not close its children's state.
 */
export const toggleStep = (groups, stepId) =>
  groups.map((g) => ({
    ...g,
    steps: g.steps.map((s) => (s.stepId === stepId ? { ...s, isOpen: !s.isOpen } : s)),
  }));

/**
 * Sort groups by the canonical pipeline order so the timeline reads the same
 * way whether it was built live or restored from storage.
 */
export const PHASE_ORDER = {
  analysis: 0,
  investigation: 1,
  context: 1,
  generation: 2,
  sql_generation: 2,
  validation: 3,
  synthesis: 4,
};

export function orderGroups(groups) {
  return [...groups]
    .map((g, i) => ({ g, i }))
    .sort((a, b) => {
      const oa = PHASE_ORDER[a.g.phaseKey] ?? 9;
      const ob = PHASE_ORDER[b.g.phaseKey] ?? 9;
      return oa - ob || a.i - b.i;
    })
    .map(({ g }) => g);
}

/**
 * Build the persisted `thought_process` payload for a bot message.
 *
 * Stored as an object so the SQL survives a reload for every answer type, and
 * so the accordion can be restored from the same data it was rendered from.
 */
export function buildThoughtProcess(phaseGroups, sqlQuery, meta = {}) {
  const summary = Array.isArray(phaseGroups) && phaseGroups.length > 0
    ? phaseGroups
        .map((g) => {
          const label = phaseLabel(g.phaseKey);
          const steps = g.steps
            .map((s) => `  - ${s.title}${s.thoughtText ? '\n' + s.thoughtText : ''}`)
            .join('\n');
          return `[${label}]${g.subtitle ? ' ' + g.subtitle : ''}${steps ? '\n' + steps : ''}`;
        })
        .join('\n\n')
    : null;
  const claimVerification = meta.claimVerification ?? null;
  const chartSummary = meta.chartSummary ?? null;
  const followUps = meta.followUps ?? null;
  const langsmithRunId = meta.langsmithRunId ?? null;
  if (!sqlQuery && !summary && !claimVerification && !chartSummary && !followUps && !langsmithRunId) {
    return null;
  }
  return {
    sql: sqlQuery || null,
    summary,
    ...(claimVerification ? { claim_verification: claimVerification } : {}),
    ...(chartSummary ? { chart_summary: chartSummary } : {}),
    ...(followUps ? { follow_ups: followUps } : {}),
    ...(langsmithRunId ? { langsmith_run_id: langsmithRunId } : {}),
  };
}

/**
 * Adapter: convert the legacy `pipelinePhases` shape used by DashboardAIChat
 * and ReportAIChat into the phase-group shape `ActivityTimeline` consumes.
 *
 * Legacy item: { phase, status, subtitle, thoughtText, badge, isOpen, runtimeMs }
 *
 * This keeps both consumers on one shared component while letting them keep
 * building pipelinePhases exactly as they do today.
 */
export function legacyPipelineToGroups(pipelinePhases) {
  if (!Array.isArray(pipelinePhases)) return [];
  return pipelinePhases.map((item) => ({
    phaseKey: item.phase,
    subtitle: item.subtitle || '',
    isOpen: Boolean(item.isOpen),
    steps: [
      {
        stepId: `legacy_${item.phase}`,
        title: item.phase,
        status: item.status || 'pending',
        thoughtText: item.thoughtText || '',
        isOpen: false,
        badge: item.badge ?? '',
        runtimeMs: item.runtimeMs ?? null,
      },
    ],
  }));
}
