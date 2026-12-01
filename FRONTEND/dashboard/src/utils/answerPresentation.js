/**
 * Chat answer presentation helpers.
 * Visual (grid/chart) is owned by the frontend; `content` is caption prose only.
 */

export const FALLBACK_CAPTION = "Here's what I found.";

export const REAL_CHART_PLOT_TYPES = new Set([
  'bar',
  'line',
  'pie',
  'donut',
  'area',
  'scatter',
]);

const COUNT_KEY_RE = /(^|_)(count|qty|quantity|orders|order_count)(_|$)/i;
const PERCENT_KEY_RE = /pct|percent|rate/i;
const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/;
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

export function getResultRows(payload) {
  if (!payload || typeof payload !== 'object') return [];
  for (const key of ['data', 'query_result', 'result', 'rows']) {
    const value = payload[key];
    if (Array.isArray(value) && value.length > 0) return value;
  }
  return [];
}

export function isRealChartPlotType(plotType) {
  if (plotType == null || plotType === '') return false;
  return REAL_CHART_PLOT_TYPES.has(String(plotType).toLowerCase().trim());
}

/**
 * Backend chart_spec often persists scalars as `{ type: "scalar", value }` with no
 * `data` array. Chat/ChartRenderer expect metric widgets with `type: "metric"` and
 * a one-row `data` array — map here so history reload matches live answers.
 */
export function normalizePersistedChartData(chartData) {
  if (!chartData || typeof chartData !== 'object') return chartData;
  const type = String(chartData.type || '').toLowerCase().trim();
  if (type !== 'scalar') return chartData;

  const hasData = Array.isArray(chartData.data) && chartData.data.length > 0;
  const value = chartData.value;
  const hasValue = value !== undefined && value !== null;

  return {
    ...chartData,
    type: 'metric',
    data: hasData ? chartData.data : (hasValue ? [{ value }] : chartData.data),
  };
}

export function isMetricChartType(plotType) {
  const t = String(plotType || '').toLowerCase().trim();
  return t === 'metric' || t === 'gauge' || t === 'scalar';
}

const TIME_KEY_RE = /date|month|year|timestamp|period|created_at|updated_at|week|day/i;

function isNumericValue(value) {
  if (typeof value === 'boolean' || value == null) return false;
  if (typeof value === 'number') return Number.isFinite(value);
  if (typeof value === 'string' && value.trim() !== '') {
    return Number.isFinite(Number(value.replace(/[$,%]/g, '')));
  }
  return false;
}

function normalizeAxisToken(value) {
  return String(value || '').trim().toLowerCase().replace(/[\s_\-]+/g, '');
}

function fuzzyMatchColumn(candidate, columns) {
  if (candidate == null || !Array.isArray(columns) || columns.length === 0) return null;
  const raw = String(candidate).trim();
  if (!raw) return null;
  if (columns.includes(raw)) return raw;
  const needle = normalizeAxisToken(raw);
  if (!needle) return null;
  const exact = columns.find((col) => normalizeAxisToken(col) === needle);
  if (exact) return exact;
  const partial = columns.filter((col) => {
    const token = normalizeAxisToken(col);
    return token.includes(needle) || needle.includes(token);
  });
  return partial.length === 1 ? partial[0] : null;
}

function inferChartAxes(columns, sampleRow) {
  if (!columns || columns.length < 2) return { xAxis: null, yAxis: null };
  const numericCols = columns.filter((col) => isNumericValue(sampleRow?.[col]));
  const nonNumeric = columns.filter((col) => !numericCols.includes(col));
  const timeCol = columns.find((col) => TIME_KEY_RE.test(col));
  const xAxis = timeCol || nonNumeric[0] || columns[0];
  const yAxis = numericCols.find((col) => col !== xAxis)
    || columns.find((col) => col !== xAxis)
    || null;
  if (xAxis && yAxis && xAxis !== yAxis) return { xAxis, yAxis };
  return { xAxis: null, yAxis: null };
}

/** Bind x/y to real row keys. Infer when backend sent null or a near-miss label. */
export function resolveChartAxes(rows, xAxis, yAxis) {
  const row = Array.isArray(rows) && rows[0] && typeof rows[0] === 'object' && !Array.isArray(rows[0])
    ? rows[0]
    : null;
  const columns = row ? Object.keys(row) : [];
  if (!columns.length) return { xAxis: null, yAxis: null };

  if (Array.isArray(yAxis)) {
    const x = fuzzyMatchColumn(xAxis, columns) || inferChartAxes(columns, row).xAxis;
    return { xAxis: x, yAxis };
  }

  let x = fuzzyMatchColumn(xAxis, columns);
  let y = fuzzyMatchColumn(yAxis, columns);
  if (!x || !y || x === y) {
    const inferred = inferChartAxes(columns, row);
    if (!x) x = inferred.xAxis;
    if (!y || y === x) y = inferred.yAxis !== x ? inferred.yAxis : null;
    if ((!x || !y || x === y) && inferred.xAxis && inferred.yAxis) {
      x = inferred.xAxis;
      y = inferred.yAxis;
    }
  }
  if (x && y && x !== y && columns.includes(x) && columns.includes(y)) {
    return { xAxis: x, yAxis: y };
  }
  return { xAxis: null, yAxis: null };
}

/** Category tick / legend text. Empty cells become an em dash, never "Unknown". */
export function chartCategoryLabel(value) {
  if (value === null || value === undefined || value === '') return '—';
  return String(value);
}

export function mapRowsToChartPoints(rows, xAxis, yAxis, { pie = false } = {}) {
  const resolved = resolveChartAxes(rows, xAxis, yAxis);
  if (!Array.isArray(rows) || !resolved.xAxis || !resolved.yAxis || Array.isArray(resolved.yAxis)) {
    return [];
  }
  return rows.map((item, index) => {
    const rawY = item?.[resolved.yAxis];
    const numericY = typeof rawY === 'number' ? rawY : parseFloat(rawY);
    const pointY = Number.isFinite(numericY) ? numericY : 0;
    const label = chartCategoryLabel(item?.[resolved.xAxis]);
    if (pie) return { id: index, value: pointY, label };
    return { x: label, y: pointY };
  });
}

function isScalarNumericRow(rows) {
  if (!Array.isArray(rows) || rows.length !== 1) return false;
  const row = rows[0];
  if (!row || typeof row !== 'object' || Array.isArray(row)) return false;
  const keys = Object.keys(row);
  if (keys.length !== 1) return false;
  return isNumericValue(row[keys[0]]);
}

export function resolveAnswerPresentation(payload) {
  const responseType = payload?.response_type
    ? String(payload.response_type).toLowerCase()
    : '';
  const plotTypeRaw = payload?.plot_type || payload?.chart_type || null;
  const plotType = plotTypeRaw ? String(plotTypeRaw).toLowerCase().trim() : null;
  const rows = getResultRows(payload);
  const rowsCount = Number.isFinite(Number(payload?.rows_count))
    ? Number(payload.rows_count)
    : rows.length;
  const columnLabels =
    payload?.column_labels && typeof payload.column_labels === 'object' && !Array.isArray(payload.column_labels)
      ? payload.column_labels
      : null;
  const columns = Array.isArray(payload?.columns) && payload.columns.length
    ? payload.columns
    : (rows[0] && typeof rows[0] === 'object' && !Array.isArray(rows[0])
      ? Object.keys(rows[0])
      : null);

  if (responseType === 'error') {
    return { visual: 'none', rows: [], plotType, rowsCount: 0, columnLabels, columns: null };
  }

  if (rows.length === 0) {
    return { visual: 'none', rows, plotType, rowsCount, columnLabels, columns };
  }

  if (isScalarNumericRow(rows) && !isRealChartPlotType(plotType)) {
    return { visual: 'metric', rows, plotType: 'metric', rowsCount, columnLabels, columns };
  }

  if (isRealChartPlotType(plotType)) {
    return { visual: 'chart', rows, plotType, rowsCount, columnLabels, columns };
  }

  return { visual: 'table', rows, plotType: 'table', rowsCount, columnLabels, columns };
}

export const MAX_FOLLOW_UPS = 4;

/** Suggested next questions from a final answer. Drops entries with no clickable query. */
export function normalizeFollowUps(followUps) {
  if (!Array.isArray(followUps)) return null;
  const cleaned = followUps
    .map((item) => {
      if (!item || typeof item !== 'object') return null;
      const query = typeof item.query === 'string' ? item.query.trim() : '';
      if (!query) return null;
      const label = typeof item.label === 'string' && item.label.trim() ? item.label.trim() : query;
      const kind = typeof item.kind === 'string' && item.kind.trim() ? item.kind.trim() : null;
      return { label, query, kind };
    })
    .filter(Boolean)
    .slice(0, MAX_FOLLOW_UPS);
  return cleaned.length > 0 ? cleaned : null;
}

export function captionFromPayload(payload, hasRows) {
  const raw = payload?.content ?? payload?.response;
  const text = typeof raw === 'string' ? raw.trim() : '';
  if (text) return raw;
  if (hasRows) return FALLBACK_CAPTION;
  return typeof raw === 'string' ? raw : '';
}

function formatIsoDate(value) {
  const [datePart, timeAndZone] = String(value).split(/[T ]/);
  const [year, month, day] = datePart.split('-').map(Number);
  if (!year || !month || !day || month < 1 || month > 12) return null;
  const dateLabel = `${day} ${MONTHS[month - 1]} ${year}`;
  if (!timeAndZone) return dateLabel;
  const timeMatch = timeAndZone.match(/^(\d{2}:\d{2})/);
  if (!timeMatch) return dateLabel;
  if (timeMatch[1] === '00:00' && !String(value).includes('T')) return dateLabel;
  return `${dateLabel}, ${timeMatch[1]}`;
}

function toFiniteNumber(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export function formatAnswerCell(columnKey, value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';

  const key = columnKey == null ? '' : String(columnKey);

  if (typeof value === 'string' && ISO_DATE_RE.test(value.trim())) {
    const formatted = formatIsoDate(value.trim());
    if (formatted) return formatted;
  }

  if (value !== null && typeof value === 'object') {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }

  const numeric = toFiniteNumber(value);
  if (numeric !== null) {
    if (PERCENT_KEY_RE.test(key)) {
      const digits = Number.isInteger(numeric) ? 0 : 1;
      return `${numeric.toLocaleString('en-US', { maximumFractionDigits: digits, minimumFractionDigits: 0 })}%`;
    }
    if (COUNT_KEY_RE.test(key)) {
      return Math.round(numeric).toLocaleString('en-US');
    }
    if (Number.isInteger(numeric)) return numeric.toLocaleString('en-US');
    return numeric.toLocaleString('en-US', { maximumFractionDigits: 2 });
  }

  return String(value);
}

export function formatRowCountLabel(shown, rowsCount) {
  const visible = Number(shown) || 0;
  const total = Number.isFinite(Number(rowsCount)) ? Number(rowsCount) : visible;
  if (total > visible) {
    return `Showing ${visible.toLocaleString('en-US')} of ${total.toLocaleString('en-US')}`;
  }
  return `${visible.toLocaleString('en-US')} ${visible === 1 ? 'row' : 'rows'}`;
}
