/**
 * Answer presentation contract.
 * Run: node --test src/utils/answerPresentation.test.js
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  FALLBACK_CAPTION,
  captionFromPayload,
  chartCategoryLabel,
  formatAnswerCell,
  formatRowCountLabel,
  getResultRows,
  isMetricChartType,
  isRealChartPlotType,
  mapRowsToChartPoints,
  normalizeFollowUps,
  normalizePersistedChartData,
  resolveAnswerPresentation,
  resolveChartAxes,
} from './answerPresentation.js';

const regionRows = [
  { region: 'West', revenue: 120400.5 },
  { region: 'East', revenue: 98200 },
];

describe('getResultRows', () => {
  it('prefers data over query_result', () => {
    assert.equal(getResultRows({ data: [{ a: 1 }], query_result: [{ a: 2 }] })[0].a, 1);
  });

  it('falls back to query_result', () => {
    assert.equal(getResultRows({ query_result: regionRows }).length, 2);
  });

  it('returns empty for missing / empty arrays', () => {
    assert.deepEqual(getResultRows({ query_result: [] }), []);
    assert.deepEqual(getResultRows({}), []);
  });
});

describe('resolveAnswerPresentation', () => {
  it('answer + 2 rows → table even without response_type chart/table', () => {
    const p = resolveAnswerPresentation({ response_type: 'answer', query_result: regionRows });
    assert.equal(p.visual, 'table');
    assert.equal(p.rows.length, 2);
  });

  it('answer + 1 row many keys → table', () => {
    const p = resolveAnswerPresentation({
      response_type: 'answer',
      query_result: [{ region: 'West', revenue: 1 }],
    });
    assert.equal(p.visual, 'table');
  });

  it('answer + 1 row 1 numeric col → metric', () => {
    const p = resolveAnswerPresentation({
      response_type: 'answer',
      query_result: [{ revenue: 120400 }],
    });
    assert.equal(p.visual, 'metric');
  });

  it('empty rows → no visual (greeting / empty state)', () => {
    const p = resolveAnswerPresentation({ response_type: 'answer', content: 'Hi!' });
    assert.equal(p.visual, 'none');
  });

  it('error never shows a grid', () => {
    const p = resolveAnswerPresentation({
      response_type: 'error',
      query_result: regionRows,
      content: 'Could not run that.',
    });
    assert.equal(p.visual, 'none');
    assert.equal(p.rows.length, 0);
  });

  it('chart + bar plot → chart', () => {
    const p = resolveAnswerPresentation({
      response_type: 'chart',
      plot_type: 'bar',
      data: regionRows,
    });
    assert.equal(p.visual, 'chart');
    assert.equal(p.plotType, 'bar');
  });

  it('chart with missing/table plot_type → grid only', () => {
    assert.equal(
      resolveAnswerPresentation({ response_type: 'chart', query_result: regionRows }).visual,
      'table',
    );
    assert.equal(
      resolveAnswerPresentation({
        response_type: 'chart',
        plot_type: 'table',
        query_result: regionRows,
      }).visual,
      'table',
    );
    assert.equal(
      resolveAnswerPresentation({
        response_type: 'chart',
        plot_type: 'scalar',
        query_result: [{ revenue: 1 }],
      }).visual,
      'metric',
    );
  });

  it('uses column_labels and rows_count when present', () => {
    const p = resolveAnswerPresentation({
      response_type: 'table',
      query_result: regionRows,
      column_labels: { region: 'Region', revenue: 'Revenue' },
      rows_count: 1240,
    });
    assert.equal(p.columnLabels.revenue, 'Revenue');
    assert.equal(p.rowsCount, 1240);
  });
});

describe('resolveChartAxes', () => {
  const jobRows = [
    { job_name: 'Install', revenue: 500 },
    { job_name: 'Repair', revenue: 300 },
  ];

  it('infers job_name / revenue when axes are null', () => {
    assert.deepEqual(resolveChartAxes(jobRows, null, null), {
      xAxis: 'job_name',
      yAxis: 'revenue',
    });
  });

  it('fuzzy-matches Month / Revenue against month / revenue', () => {
    const rows = [{ month: 'Jan', revenue: 120 }, { month: 'Feb', revenue: 140 }];
    assert.deepEqual(resolveChartAxes(rows, 'Month', 'Revenue'), {
      xAxis: 'month',
      yAxis: 'revenue',
    });
  });

  it('keeps exact keys when they already match', () => {
    assert.deepEqual(resolveChartAxes(regionRows, 'region', 'revenue'), {
      xAxis: 'region',
      yAxis: 'revenue',
    });
  });

  it('returns null axes for a single non-plottable column', () => {
    assert.deepEqual(resolveChartAxes([{ name: 'A' }, { name: 'B' }], null, null), {
      xAxis: null,
      yAxis: null,
    });
  });
});

describe('mapRowsToChartPoints', () => {
  it('never emits Unknown when row keys exist and axes are null', () => {
    const points = mapRowsToChartPoints(
      [{ job_name: 'Install', revenue: 500 }, { job_name: 'Repair', revenue: 0 }],
      null,
      null,
    );
    assert.deepEqual(points, [
      { x: 'Install', y: 500 },
      { x: 'Repair', y: 0 },
    ]);
    assert.equal(points.some((p) => p.x === 'Unknown' || p.y === 'Unknown'), false);
  });

  it('uses an em dash for empty category cells, not Unknown', () => {
    assert.equal(chartCategoryLabel(null), '—');
    assert.equal(chartCategoryLabel(''), '—');
    assert.equal(chartCategoryLabel(0), '0');
    const points = mapRowsToChartPoints(
      [{ job_name: null, revenue: 10 }],
      'job_name',
      'revenue',
    );
    assert.equal(points[0].x, '—');
  });
});

describe('formatAnswerCell', () => {
  it('formats percent / counts / dates / booleans / empty without currency prefix', () => {
    assert.equal(formatAnswerCell('revenue', 1248573), '1,248,573');
    assert.equal(formatAnswerCell('amount', 120400.5), '120,400.5');
    assert.equal(formatAnswerCell('growth_rate', 12.4), '12.4%');
    assert.equal(formatAnswerCell('orders', 1240), '1,240');
    assert.equal(formatAnswerCell('order_date', '2024-08-01'), '1 Aug 2024');
    assert.equal(formatAnswerCell('created_at', '2024-08-01T14:03:00Z'), '1 Aug 2024, 14:03');
    assert.equal(formatAnswerCell('active', true), 'Yes');
    assert.equal(formatAnswerCell('active', false), 'No');
    assert.equal(formatAnswerCell('note', null), '—');
    assert.equal(formatAnswerCell('note', ''), '—');
  });

  it('formats total_orders as a plain count', () => {
    assert.equal(formatAnswerCell('total_orders', 1240), '1,240');
  });

  it('stringifies nested json instead of crashing', () => {
    assert.equal(formatAnswerCell('meta', { a: 1 }), '{"a":1}');
  });
});

describe('caption / row counts', () => {
  it('uses fallback caption when content is empty and rows exist', () => {
    assert.equal(captionFromPayload({ content: '' }, true), FALLBACK_CAPTION);
    assert.equal(captionFromPayload({ content: 'Here’s revenue by region.' }, true), 'Here’s revenue by region.');
    assert.equal(captionFromPayload({ content: '' }, false), '');
  });

  it('shows truncated row counts', () => {
    assert.equal(formatRowCountLabel(50, 1240), 'Showing 50 of 1,240');
    assert.equal(formatRowCountLabel(2, 2), '2 rows');
    assert.equal(formatRowCountLabel(1, 1), '1 row');
  });
});

describe('normalizeFollowUps', () => {
  it('keeps label / query / kind and falls back to the query as label', () => {
    const followUps = normalizeFollowUps([
      { label: 'Today', query: 'proposals today', kind: 'refine' },
      { query: 'proposals by status' },
    ]);
    assert.deepEqual(followUps, [
      { label: 'Today', query: 'proposals today', kind: 'refine' },
      { label: 'proposals by status', query: 'proposals by status', kind: null },
    ]);
  });

  it('drops entries without a query and returns null when nothing is usable', () => {
    assert.equal(normalizeFollowUps([{ label: 'Today' }, null, 'nope']), null);
    assert.equal(normalizeFollowUps(undefined), null);
    assert.equal(normalizeFollowUps([]), null);
  });

  it('caps the number of suggestions', () => {
    const many = Array.from({ length: 9 }, (_, i) => ({ label: `q${i}`, query: `q${i}` }));
    assert.equal(normalizeFollowUps(many).length, 4);
  });
});

describe('isRealChartPlotType', () => {
  it('accepts bar/line/pie and rejects table/scalar/empty', () => {
    assert.equal(isRealChartPlotType('bar'), true);
    assert.equal(isRealChartPlotType('table'), false);
    assert.equal(isRealChartPlotType('scalar'), false);
    assert.equal(isRealChartPlotType(''), false);
    assert.equal(isRealChartPlotType(null), false);
  });
});

describe('normalizePersistedChartData', () => {
  it('maps scalar value payload to metric with one-row data', () => {
    const out = normalizePersistedChartData({ type: 'scalar', value: '10000' });
    assert.equal(out.type, 'metric');
    assert.deepEqual(out.data, [{ value: '10000' }]);
    assert.equal(out.value, '10000');
  });

  it('keeps existing data when present', () => {
    const out = normalizePersistedChartData({
      type: 'scalar',
      value: '10000',
      data: [{ total_customers: 10000 }],
    });
    assert.equal(out.type, 'metric');
    assert.deepEqual(out.data, [{ total_customers: 10000 }]);
  });

  it('passes through non-scalar chart data', () => {
    const input = { type: 'bar', data: [{ x: 'a', y: 1 }] };
    assert.equal(normalizePersistedChartData(input), input);
  });
});

describe('isMetricChartType', () => {
  it('treats metric/gauge/scalar as metric widgets', () => {
    assert.equal(isMetricChartType('metric'), true);
    assert.equal(isMetricChartType('gauge'), true);
    assert.equal(isMetricChartType('scalar'), true);
    assert.equal(isMetricChartType('bar'), false);
  });
});
