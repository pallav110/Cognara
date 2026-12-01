import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  PHASE_LABELS,
  NODE_TO_PHASE,
  resolvePhase,
  phaseLabel,
  sanitizeActivityText,
  ensureGroup,
  updateGroup,
  upsertStep,
  appendNarration,
  completeStep,
  toggleGroup,
  toggleStep,
  orderGroups,
  buildThoughtProcess,
} from './activityTimeline.js';

const step = (stepId, extra = {}) => ({
  stepId,
  title: stepId,
  status: 'running',
  thoughtText: '',
  isOpen: false,
  ...extra,
});

describe('phase resolution', () => {
  it('prefers the event phase over the node map', () => {
    assert.equal(resolvePhase('synthesis', 'doc_compose'), 'synthesis');
  });

  it('falls back to the node map when the event has no phase', () => {
    assert.equal(resolvePhase(undefined, 'intent_analyzer'), 'analysis');
    assert.equal(resolvePhase(null, 'doc_compose'), 'synthesis');
  });

  it('returns null for an unknown node with no phase instead of guessing', () => {
    assert.equal(resolvePhase(undefined, 'not_a_node'), null);
    assert.equal(resolvePhase(undefined, undefined), null);
  });

  it('labels every phase a backend can emit, never a raw key', () => {
    // Both real streams observed in this repo:
    //   proactive engine -> analysis | investigation | synthesis
    //   nlsql supervisor -> analysis | investigation | context | sql_generation | synthesis
    for (const key of ['analysis', 'investigation', 'context', 'generation', 'sql_generation', 'validation', 'synthesis']) {
      const label = phaseLabel(key);
      assert.ok(label && label !== key, `${key} must have a human label, got "${label}"`);
    }
    assert.equal(phaseLabel('analysis'), PHASE_LABELS.analysis);
  });

  it('uses the connection-aware label for the SQL phase', () => {
    assert.equal(phaseLabel('generation', 'mongodb'), 'Writing the aggregation pipeline');
    assert.equal(phaseLabel('generation', 'postgres'), 'Writing the SQL query');
    assert.equal(phaseLabel('sql_generation', 'mongo'), 'Writing the aggregation pipeline');
  });

  it('maps every node the stream observed to a real phase', () => {
    for (const [node, phase] of Object.entries(NODE_TO_PHASE)) {
      assert.ok(PHASE_LABELS[phase], `${node} -> unknown phase ${phase}`);
    }
  });
});

describe('activity text hygiene', () => {
  it('collapses whitespace and trims', () => {
    assert.equal(sanitizeActivityText('  Searching\n\n the   document '), 'Searching the document');
  });

  it('returns empty string for nullish input', () => {
    assert.equal(sanitizeActivityText(null), '');
    assert.equal(sanitizeActivityText(undefined), '');
  });

  it('caps a long narration at a sentence boundary', () => {
    const out = sanitizeActivityText('First sentence here. Second sentence here. '.repeat(10), { max: 60 });
    assert.ok(out.length <= 61, `got ${out.length} chars`);
    assert.ok(out.endsWith('.') || out.endsWith('…'));
  });

  it('hard-caps text with no sentence boundary', () => {
    const out = sanitizeActivityText('x'.repeat(500), { max: 100 });
    assert.equal(out.length, 101); // 100 chars + ellipsis
    assert.ok(out.endsWith('…'));
  });
});

describe('group helpers', () => {
  it('adds a group once and preserves stream order', () => {
    let groups = [];
    groups = ensureGroup(groups, 'analysis');
    groups = ensureGroup(groups, 'synthesis');
    groups = ensureGroup(groups, 'analysis');
    assert.deepEqual(groups.map((g) => g.phaseKey), ['analysis', 'synthesis']);
  });

  it('ignores a missing phase instead of creating an undefined group', () => {
    assert.deepEqual(ensureGroup([], null), []);
    assert.deepEqual(ensureGroup([], ''), []);
  });

  it('updates only the named group', () => {
    const before = [
      { phaseKey: 'analysis', subtitle: '', isOpen: true, steps: [] },
      { phaseKey: 'synthesis', subtitle: '', isOpen: true, steps: [] },
    ];
    const after = updateGroup(before, 'analysis', (g) => ({ ...g, subtitle: 'hi' }));
    assert.equal(after[0].subtitle, 'hi');
    assert.equal(after[1].subtitle, '');
    assert.equal(before[0].subtitle, '', 'input must not be mutated');
  });
});

describe('upsertStep — one step lives in exactly one group', () => {
  it('creates the group and the step', () => {
    const groups = upsertStep([], 'analysis', step('thinking_doc_understand'));
    assert.equal(groups.length, 1);
    assert.equal(groups[0].steps.length, 1);
  });

  it('updates in place rather than duplicating on a repeat event', () => {
    let groups = upsertStep([], 'analysis', step('thinking_x', { title: 'First' }));
    groups = upsertStep(groups, 'analysis', step('thinking_x', { title: 'Second' }));
    assert.equal(groups[0].steps.length, 1);
    assert.equal(groups[0].steps[0].title, 'Second');
  });

  it('moves a step to its corrected phase instead of painting it twice', () => {
    // The real regression: the proactive engine announces doc_understand as
    // `thinking` (default phase investigation), then as `reasoning_start`
    // with phase analysis. Both used the synthetic id thinking_doc_understand.
    let groups = upsertStep([], 'investigation', step('thinking_doc_understand', { title: 'Understanding the question' }));
    groups = upsertStep(groups, 'analysis', step('thinking_doc_understand', { title: 'Understanding your question' }));

    const holders = groups.filter((g) => g.steps.some((s) => s.stepId === 'thinking_doc_understand'));
    assert.equal(holders.length, 1, 'the step must exist in exactly one group');
    assert.equal(holders[0].phaseKey, 'analysis', 'the last event wins the phase');
    assert.equal(holders[0].steps.length, 1);
  });

  it('is a no-op for a missing phase or step id', () => {
    const groups = [{ phaseKey: 'analysis', subtitle: '', isOpen: true, steps: [] }];
    assert.equal(upsertStep(groups, null, step('a')), groups);
    assert.equal(upsertStep(groups, 'analysis', { title: 'no id' }), groups);
  });
});

describe('appendNarration', () => {
  const base = () => upsertStep([], 'analysis', step('thinking_planner'));

  it('appends to the explicit step id', () => {
    const groups = appendNarration(base(), { stepId: 'thinking_planner', content: 'Looking at the plan. ' });
    assert.equal(groups[0].steps[0].thoughtText, 'Looking at the plan.');
  });

  it('appends to the node-derived synthetic id', () => {
    const groups = appendNarration(base(), { syntheticId: 'thinking_planner', content: 'More.' });
    assert.equal(groups[0].steps[0].thoughtText, 'More.');
  });

  it('falls back to the last running step when no id matches', () => {
    const groups = appendNarration(base(), { stepId: 'nope', syntheticId: 'nope', content: 'Fallback text.' });
    assert.equal(groups[0].steps[0].thoughtText, 'Fallback text.');
  });

  it('drops narration when there is no step to hold it', () => {
    assert.deepEqual(appendNarration([], { content: 'orphan' }), []);
  });

  it('ignores empty content', () => {
    const before = base();
    assert.equal(appendNarration(before, { stepId: 'thinking_planner', content: '' }), before);
  });

  it('keeps accumulated narration bounded', () => {
    let groups = base();
    for (let i = 0; i < 40; i += 1) {
      groups = appendNarration(groups, { stepId: 'thinking_planner', content: 'A sentence of narration. ' });
    }
    assert.ok(groups[0].steps[0].thoughtText.length <= 601);
  });
});

describe('completeStep', () => {
  it('marks the step done and renames it', () => {
    const groups = upsertStep([], 'analysis', step('s1'));
    const after = completeStep(groups, 's1', { title: 'Query understood' });
    assert.equal(after[0].steps[0].status, 'done');
    assert.equal(after[0].steps[0].title, 'Query understood');
  });

  it('preserves a warning or error status verbatim', () => {
    const groups = upsertStep([], 'analysis', step('s1'));
    const after = completeStep(groups, 's1', { status: 'warning' });
    assert.equal(after[0].steps[0].status, 'warning');
  });

  it('does not touch an unknown step', () => {
    const groups = upsertStep([], 'analysis', step('s1'));
    const after = completeStep(groups, 'other', { status: 'done' });
    assert.equal(after[0].steps[0].status, 'running');
  });
});

describe('independent nesting', () => {
  const nested = () => {
    let groups = upsertStep([], 'analysis', step('s1', { isOpen: true }));
    groups[0] = { ...groups[0], isOpen: true };
    return groups;
  };

  it('toggling a child step does not collapse its parent group', () => {
    const before = nested();
    const after = toggleStep(before, 's1');
    assert.equal(after[0].isOpen, true, 'parent stays open');
    assert.equal(after[0].steps[0].isOpen, false, 'child toggled');
  });

  it('toggling a parent group does not change any child state', () => {
    const before = nested();
    const after = toggleGroup(before, 'analysis');
    assert.equal(after[0].isOpen, false, 'parent toggled');
    assert.equal(after[0].steps[0].isOpen, true, 'child state preserved');
  });

  it('toggles are independent across sibling groups', () => {
    let groups = upsertStep([], 'analysis', step('s1', { isOpen: true }));
    groups = upsertStep(groups, 'synthesis', step('s2', { isOpen: true }));
    const after = toggleStep(groups, 's1');
    assert.equal(after[0].steps[0].isOpen, false);
    assert.equal(after[1].steps[0].isOpen, true, 'the other group is untouched');
  });

  it('never mutates the input tree', () => {
    const before = nested();
    const snapshot = JSON.stringify(before);
    toggleStep(before, 's1');
    toggleGroup(before, 'analysis');
    assert.equal(JSON.stringify(before), snapshot);
  });
});

describe('orderGroups', () => {
  it('sorts into canonical pipeline order and is stable within a phase', () => {
    const ordered = orderGroups([
      { phaseKey: 'synthesis', steps: [] },
      { phaseKey: 'analysis', steps: [] },
      { phaseKey: 'investigation', steps: [] },
      { phaseKey: 'context', steps: [] },
    ]);
    assert.deepEqual(
      ordered.map((g) => g.phaseKey),
      ['analysis', 'investigation', 'context', 'synthesis'],
    );
  });

  it('keeps unknown phases last without dropping them', () => {
    const ordered = orderGroups([
      { phaseKey: 'mystery', steps: [] },
      { phaseKey: 'analysis', steps: [] },
    ]);
    assert.deepEqual(ordered.map((g) => g.phaseKey), ['analysis', 'mystery']);
  });
});

describe('buildThoughtProcess', () => {
  it('returns null when there is nothing worth persisting', () => {
    assert.equal(buildThoughtProcess([], null), null);
  });

  it('persists SQL even with no activity', () => {
    const out = buildThoughtProcess([], 'SELECT 1');
    assert.equal(out.sql, 'SELECT 1');
  });

  it('serialises groups into a readable summary using human labels', () => {
    const groups = upsertStep([], 'analysis', step('s1', { title: 'Understood', thoughtText: 'Because reasons.' }));
    const out = buildThoughtProcess(groups, null);
    assert.match(out.summary, /\[Analyzing your request\]/);
    assert.match(out.summary, /Understood/);
  });

  it('carries optional metadata only when present', () => {
    const out = buildThoughtProcess([], 'SELECT 1', { langsmithRunId: 'run-1' });
    assert.equal(out.langsmith_run_id, 'run-1');
    assert.ok(!('claim_verification' in out));
  });
});
