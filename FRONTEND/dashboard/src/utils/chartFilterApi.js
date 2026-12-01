import { getApiUrl } from '../config/api';
import { authenticatedFetchJson } from './authenticatedFetch';

/**
 * Normalize various backend shapes into chart fields we can merge into ChartRenderer state.
 */
export function parseChartFilterResponse(json) {
  if (!json || typeof json !== 'object') return null;

  const nested =
    json.chart_data ||
    json.chartData ||
    json.chart ||
    (json.data !== undefined && json.type ? json : null);

  const source = nested && typeof nested === 'object' ? nested : json;

  if (source.data === undefined && !Array.isArray(source)) return null;

  const parsedData = source.data ?? source;
  const sampleRow =
    Array.isArray(parsedData) && parsedData.length > 0 && parsedData[0] && typeof parsedData[0] === 'object'
      ? parsedData[0]
      : null;

  const numericLike = (value) =>
    typeof value === 'number' ||
    (typeof value === 'string' && value.trim() !== '' && !Number.isNaN(Number(value)));

  let inferredXAxis = source.x_axis;
  let inferredYAxis = source.y_axis;

  if (sampleRow) {
    const keys = Object.keys(sampleRow);
    if (!inferredXAxis) {
      // Prefer backend drill metadata key when present (e.g. week from drilled_granularity)
      const granularityKey =
        typeof json.drilled_granularity === 'string' && keys.includes(json.drilled_granularity)
          ? json.drilled_granularity
          : null;
      inferredXAxis = granularityKey || keys.find((k) => !numericLike(sampleRow[k])) || keys[0];
    }
    if (!inferredYAxis) {
      inferredYAxis = keys.find((k) => k !== inferredXAxis && numericLike(sampleRow[k])) || keys[1];
    }
  }

  return {
    data: parsedData,
    type: source.type,
    x_axis: inferredXAxis,
    y_axis: inferredYAxis,
    title: source.title,
    sql_query: source.sql_query || json.sql_query,
    applied_filter: json.applied_filter,
    row_count: json.row_count,
    drilled_down: json.drilled_down,
    original_granularity: json.original_granularity,
    drilled_granularity: json.drilled_granularity,
    time_range: json.time_range,
  };
}

/**
 * Apply active filters in deterministic field order. Each step uses sql_query from the
 * previous response when the backend returns an updated query (multi-dimensional filters).
 */
export async function applyChartFiltersSequential({
  connectionId,
  baseSqlQuery,
  activeFilters,
  filterDefinitions,
}) {
  const byField = new Map(
    (filterDefinitions || []).map((f) => [f.field, f])
  );

  let sql = baseSqlQuery;
  let lastPatch = null;

  const entries = Object.entries(activeFilters).sort(([a], [b]) =>
    a.localeCompare(b)
  );

  for (const [field, value] of entries) {
    const def = byField.get(field);
    if (!def) continue;

    const body = {
      connection_id: Number(connectionId),
      sql_query: sql,
      filter_key: field,
      filter_value: String(value),
      filter_type: def.type,
    };

    const res = await authenticatedFetchJson(getApiUrl('charts/filter'), {
      method: 'POST',
      body: JSON.stringify(body),
    });

    const patch = parseChartFilterResponse(res);
    if (patch) lastPatch = patch;

    if (typeof res?.sql_query === 'string' && res.sql_query.trim()) {
      sql = res.sql_query;
    } else if (patch?.sql_query) {
      sql = patch.sql_query;
    }
  }

  return lastPatch;
}
