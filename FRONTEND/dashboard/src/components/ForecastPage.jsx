import React, { useEffect, useMemo, useState } from 'react';
import {
  LineChart, Line,
  XAxis, YAxis, CartesianGrid, Tooltip, Legend,
  ResponsiveContainer,
} from 'recharts';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { API_BASE_URL } from '../config/api';

const StatCard = ({ label, value, change, positive = true }) => (
  <div className="bg-white rounded-lg shadow-sm p-4 border border-gray-100 text-[#374151]">
    <div className="text-sm font-medium text-muted-foreground ">{label}</div>
    <div className="mt-2 flex items-end justify-between">
      <div className="text-2xl font-bold text-foreground">{value}</div>
      <div className={`text-xs px-2 py-1 rounded-full ${positive ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700'}`}>
        {positive ? '+' : ''}{change}
      </div>
    </div>
  </div>
);

const Sparkline = ({ points }) => (
  <svg className="w-full h-16" viewBox="0 0 100 40" preserveAspectRatio="none">
    <polyline
      fill="none"
      stroke="#3b82f6"
      strokeWidth="2"
      points={points.map((p, i) => `${(i / (points.length - 1)) * 100},${40 - (p * 36)}`).join(' ')}
    />
  </svg>
);

const PredictionRow = ({ date, metric, actual, forecast, confidence }) => (
  <tr className="border-t border-gray-100">
    <td className="px-4 py-2 text-sm text-gray-700">{date}</td>
    <td className="px-4 py-2 text-sm text-gray-700">{metric}</td>
    <td className="px-4 py-2 text-sm text-gray-900 font-medium">{actual ?? '-'}</td>
    <td className="px-4 py-2 text-sm text-blue-700 font-medium">{forecast}</td>
    <td className="px-4 py-2 text-sm">
      <span className="bg-blue-50 text-blue-700 px-2 py-0.5 rounded-full text-xs">{confidence}%</span>
    </td>
  </tr>
);

const ForecastPage = () => {
  const [actuals, setActuals] = useState([]);
  const [forecast, setForecast] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [forecastLoading, setForecastLoading] = useState(false);
  const [forecastError, setForecastError] = useState(null);
  const [timeScale, setTimeScale] = useState('weekly'); // 'weekly' | 'monthly'

  useEffect(() => {
    let isMounted = true;
    const fetchActuals = async () => {
      setLoading(true);
      setError(null);
      try {
        const url = `${API_BASE_URL}/sales/historical`;
        const json = await authenticatedFetchJson(url);
        if (!isMounted) return;
        // Expecting array of { Date: 'YYYY-MM-DD', Weekly_Sales: number } for historical data
        const cleaned = Array.isArray(json)
          ? json
              .filter((item) => item && item.Date)
              .map((item) => {
                const raw = item.Weekly_Sales ?? item.Sales ?? item.Actual_Sales ?? item.actual ?? item.Value ?? item.value;
                const parsed = typeof raw === 'number' ? raw : parseFloat(raw);
                return {
                  Date: item.Date,
                  Sales: Number.isFinite(parsed) ? parsed : null,
                };
              })
              .filter((item) => item.Sales !== null)
          : [];
        cleaned.sort((a, b) => new Date(a.Date) - new Date(b.Date));
        setActuals(cleaned);
      } catch (e) {
        if (!isMounted) return;
        setError(e.message || 'Failed to load actuals');
      } finally {
        if (isMounted) setLoading(false);
      }
    };
    fetchActuals();
    return () => { isMounted = false; };
  }, []);

  // Dynamically detect years from data
  const actualYears = useMemo(() => {
    const years = new Set();
    actuals.forEach(item => years.add(new Date(item.Date).getFullYear()));
    return Array.from(years).sort((a, b) => a - b);
  }, [actuals]);

  const forecastYears = useMemo(() => {
    const years = new Set();
    forecast.forEach(item => years.add(new Date(item.Date).getFullYear()));
    return Array.from(years).sort((a, b) => a - b);
  }, [forecast]);

  // Map actual years to display years (2024→2023, 2025→2024)
  const year1Actual = actualYears[0]; // First actual year (e.g., 2024)
  const year2Actual = actualYears[1]; // Second actual year (e.g., 2025)
  const year1Display = year1Actual ? year1Actual  : null; // Display as 2023
  const year2Display = year2Actual ? year2Actual : null; // Display as 2024
  const forecastYear = forecastYears[0]; // Forecast year (e.g., 2025)

  // Convert dates to day of year (1-365)
  const getDayOfYear = (dateString) => {
    const date = new Date(dateString);
    const start = new Date(date.getFullYear(), 0, 0);
    const diff = date - start;
    const oneDay = 1000 * 60 * 60 * 24;
    return Math.floor(diff / oneDay);
  };

  // Get actual data points with day of year for 2024
  const data2024ByDay = useMemo(() => {
    return actuals
      .filter(item => new Date(item.Date).getFullYear() === 2024)
      .map(item => ({
        day: getDayOfYear(item.Date),
        value: item.Sales
      }))
      .sort((a, b) => a.day - b.day);
  }, [actuals]);

  // Get actual data points with day of year for 2025
  const data2025HistoricalByDay = useMemo(() => {
    return actuals
      .filter(item => new Date(item.Date).getFullYear() === 2025)
      .map(item => ({
        day: getDayOfYear(item.Date),
        value: item.Sales
      }))
      .sort((a, b) => a.day - b.day);
  }, [actuals]);

  // Get forecast data points with day of year for 2025
  const data2025ForecastByDay = useMemo(() => {
    return forecast
      .filter(item => new Date(item.Date).getFullYear() === 2025)
      .map(item => ({
        day: getDayOfYear(item.Date),
        value: item.Predicted_Sales
      }))
      .sort((a, b) => a.day - b.day);
  }, [forecast]);

  const kpis = useMemo(() => {
    const sum1 = actuals
      .filter((d) => year1Actual ? new Date(d.Date).getFullYear() === year1Actual : false)
      .reduce((sum, d) => sum + (Number.isFinite(d.Sales) ? d.Sales : 0), 0);
    const sum2 = actuals
      .filter((d) => year2Actual ? new Date(d.Date).getFullYear() === year2Actual : false)
      .reduce((sum, d) => sum + (Number.isFinite(d.Sales) ? d.Sales : 0), 0);
    const sumForecast = forecast
      .filter((d) => forecastYear ? new Date(d.Date).getFullYear() === forecastYear : true)
      .reduce((sum, d) => sum + (Number.isFinite(d.Predicted_Sales) ? d.Predicted_Sales : 0), 0);
    
    return [
      { label: `2024 Jan-Dec`, value: sum1 ? `$${sum1.toLocaleString(undefined, { maximumFractionDigits: 0 })}` : '-', change: '', positive: true },
      { label: `2025 Jan-Oct`, value: sum2 ? `$${sum2.toLocaleString(undefined, { maximumFractionDigits: 0 })}` : '-', change: '', positive: true },
      { label: `Predicted 2025 Nov-Dec`, value: sumForecast ? `$${sumForecast.toLocaleString(undefined, { maximumFractionDigits: 0 })}` : '-', change: '', positive: true }
    ];
  }, [actuals, forecast, year1Actual, year2Actual, forecastYear]);

  const handleFetchForecast = async () => {
    setForecastLoading(true);
    setForecastError(null);
    try {
      const url = `${API_BASE_URL}/sales/forecast`;
      const json = await authenticatedFetchJson(url);
      const cleaned = Array.isArray(json)
        ? json
            .filter(item => item && item.Date)
            .map(item => {
              const raw = item.Predicted_Sales ?? item.Weekly_Sales ?? item.Forecast ?? item.Value ?? item.value;
              const parsed = typeof raw === 'number' ? raw : parseFloat(raw);
              return {
                Date: item.Date,
                Predicted_Sales: Number.isFinite(parsed) ? parsed : null
              };
            })
            .filter(item => item.Predicted_Sales !== null)
        : [];
      cleaned.sort((a, b) => new Date(a.Date) - new Date(b.Date));
      setForecast(cleaned);
    } catch (e) {
      setForecastError(e.message || 'Failed to load forecast');
    } finally {
      setForecastLoading(false);
    }
  };

  const monthsLabels = useMemo(() => ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'], []);

  const series1Monthly = useMemo(() => {
    const buckets = Array.from({ length: 12 }, () => []);
    for (const item of actuals) {
      const date = new Date(item.Date);
      if (year1Actual && date.getFullYear() !== year1Actual) continue;
      const monthIdx = date.getUTCMonth();
      const value = item.Sales;
      if (Number.isFinite(value)) buckets[monthIdx].push(value);
    }
    return buckets.map((arr) => (arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : null));
  }, [actuals, year1Actual]);

  const series2Monthly = useMemo(() => {
    const buckets = Array.from({ length: 12 }, () => []);
    for (const item of actuals) {
      const date = new Date(item.Date);
      if (year2Actual && date.getFullYear() !== year2Actual) continue;
      const monthIdx = date.getUTCMonth();
      const value = item.Sales;
      if (Number.isFinite(value)) buckets[monthIdx].push(value);
    }
    return buckets.map((arr) => (arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : null));
  }, [actuals, year2Actual]);

  const seriesForecastMonthly = useMemo(() => {
    const buckets = Array.from({ length: 12 }, () => []);
    for (const item of forecast) {
      const date = new Date(item.Date);
      if (forecastYear && date.getFullYear() !== forecastYear) continue;
      const monthIdx = date.getUTCMonth();
      const value = item.Predicted_Sales;
      if (Number.isFinite(value)) buckets[monthIdx].push(value);
    }
    return buckets.map((arr) => (arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : null));
  }, [forecast, forecastYear]);

  const getISOWeek = (dateString) => {
    const [y, m, d] = dateString.split('-').map((s) => parseInt(s, 10));
    const date = new Date(Date.UTC(y, m - 1, d));
    const day = date.getUTCDay() || 7;
    date.setUTCDate(date.getUTCDate() + 4 - day);
    const yearStart = new Date(Date.UTC(date.getUTCFullYear(), 0, 1));
    const weekNo = Math.ceil(((date - yearStart) / 86400000 + 1) / 7);
    return weekNo;
  };

  const weeks = useMemo(() => Array.from({ length: 52 }, (_, i) => i + 1), []);

  const weekly1Map = useMemo(() => {
    const map = new Map();
    for (const item of actuals) {
      const year = new Date(item.Date).getFullYear();
      if (year1Actual && year !== year1Actual) continue;
      const w = getISOWeek(item.Date);
      if (w >= 1 && w <= 52 && Number.isFinite(item.Sales)) {
        map.set(w, (map.get(w) ?? 0) + item.Sales);
      }
    }
    return map;
  }, [actuals, year1Actual]);

  const weekly2Map = useMemo(() => {
    const map = new Map();
    for (const item of actuals) {
      const year = new Date(item.Date).getFullYear();
      if (year2Actual && year !== year2Actual) continue;
      const w = getISOWeek(item.Date);
      if (w >= 1 && w <= 52 && Number.isFinite(item.Sales)) {
        map.set(w, (map.get(w) ?? 0) + item.Sales);
      }
    }
    return map;
  }, [actuals, year2Actual]);

  const weeklyForecastMap = useMemo(() => {
    const map = new Map();
    for (const item of forecast) {
      const year = new Date(item.Date).getFullYear();
      if (forecastYear && year !== forecastYear) continue;
      const w = getISOWeek(item.Date);
      const value = item.Predicted_Sales;
      // Shift forecast back by 1 week to align with historical data
      const adjustedWeek = w + 1;
      if (adjustedWeek >= 1 && adjustedWeek <= 52 && Number.isFinite(value)) {
        map.set(adjustedWeek, (map.get(adjustedWeek) ?? 0) + value);
      }
    }
    return map;
  }, [forecast, forecastYear]);

  const series1Weekly = useMemo(() => weeks.map((w) => (weekly1Map.has(w) ? weekly1Map.get(w) : null)), [weeks, weekly1Map]);
  const series2Weekly = useMemo(() => weeks.map((w) => (weekly2Map.has(w) ? weekly2Map.get(w) : null)), [weeks, weekly2Map]);
  const seriesForecastWeekly = useMemo(() => weeks.map((w) => (weeklyForecastMap.has(w) ? weeklyForecastMap.get(w) : null)), [weeks, weeklyForecastMap]);

  const maxForecastValue = useMemo(() => {
    const values = forecast
      .map((d) => d.Predicted_Sales)
      .filter((v) => Number.isFinite(v));
    return values.length ? Math.max(...values) : 0;
  }, [forecast]);

  const monthlyRows = useMemo(() => {
    return monthsLabels.map((label, idx) => {
      const v1 = series1Monthly[idx];
      const v2 = series2Monthly[idx];
      const vForecast = seriesForecastMonthly[idx];
      return { monthIdx: idx, monthLabel: label, v1, v2, vForecast, isPredicted: Number.isFinite(vForecast) };
    });
  }, [monthsLabels, series1Monthly, series2Monthly, seriesForecastMonthly]);

  return (
    <div className="p-4 sm:p-6">
      <div className="mb-6">
        <h1 className="text-xl sm:text-2xl font-semibold text-gray-900">Sales Forecast</h1>
        <p className="text-sm text-gray-500 mt-1">
          {forecastYear ? `${timeScale === 'weekly' ? 'Weekly' : 'Monthly'} predicted sales for ${forecastYear}` : 'Historical and predicted sales data'}
        </p>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-4">
        {kpis.map((kpi) => (
          <StatCard key={kpi.label} {...kpi} />
        ))}
      </div>

      <div className="mt-6 grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="bg-white rounded-lg shadow-sm p-4 border border-gray-100 lg:col-span-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-gray-900">Actuals and Forecast</h2>
            {loading && <span className="text-xs text-gray-500">Loading…</span>}
            {!loading && error && <span className="text-xs text-red-600">{error}</span>}
          </div>
          {!error && (
            <div className="mt-2 flex items-center justify-between gap-2 flex-wrap">
              <div className="flex items-center gap-2 text-xs">
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-green-50 text-green-700">
                  <span className="h-2 w-2 rounded-full" style={{ backgroundColor: '#10b981' }} />
                  2024 Historical
                </span>
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-blue-50 text-blue-700">
                  <span className="h-2 w-2 rounded-full" style={{ backgroundColor: '#3b82f6' }} />
                  2025 Historical
                </span>
                {forecast.length > 0 && (
                  <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-red-50 text-red-700">
                    <span className="h-2 w-2 rounded-full" style={{ backgroundColor: '#ef4444' }} />
                    2025 Forecast
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2">
                {/* Time Scale Toggle */}
                <div className="flex items-center gap-1 bg-gray-100 rounded-md p-0.5">
                  <button
                    className={`text-xs px-3 py-1 rounded transition-colors ${
                      timeScale === 'weekly'
                        ? 'bg-white text-gray-900 shadow-sm'
                        : 'text-gray-600 hover:text-gray-900'
                    }`}
                    onClick={() => setTimeScale('weekly')}
                  >
                    Weekly
                  </button>
                  <button
                    className={`text-xs px-3 py-1 rounded transition-colors ${
                      timeScale === 'monthly'
                        ? 'bg-white text-gray-900 shadow-sm'
                        : 'text-gray-600 hover:text-gray-900'
                    }`}
                    onClick={() => setTimeScale('monthly')}
                  >
                    Monthly
                  </button>
                </div>
                <button
                  className="text-xs px-3 py-1 rounded-md bg-red-600 text-white hover:bg-red-700 disabled:opacity-60"
                  onClick={handleFetchForecast}
                  disabled={forecastLoading}
                  title="Fetch forecast for 2025"
                >
                  {forecastLoading ? 'Fetching…' : (forecast.length ? 'Refresh Forecast' : 'Show Forecast')}
                </button>
              </div>
            </div>
          )}
          <div className="mt-2">
            {error ? (
              <div className="text-sm text-red-600">{error}</div>
            ) : (
              <div className="w-full">
                {timeScale === 'weekly' ? (
                  <ResponsiveContainer width="100%" height={400}>
                    <LineChart
                      data={weeks.map((w, i) => ({
                        week: `W${w}`,
                        hist2024: series1Weekly[i] != null ? series1Weekly[i] / 1_000_000 : null,
                        hist2025: series2Weekly[i] != null ? series2Weekly[i] / 1_000_000 : null,
                        forecast: seriesForecastWeekly[i] != null ? seriesForecastWeekly[i] / 1_000_000 : null,
                      }))}
                      margin={{ top: 20, right: 30, left: 20, bottom: 40 }}
                    >
                      <CartesianGrid strokeDasharray="3 3" />
                      <XAxis
                        dataKey="week"
                        tick={{ fontSize: 10 }}
                        label={{ value: 'Week', position: 'insideBottom', offset: -15 }}
                      />
                      <YAxis
                        tick={{ fontSize: 10 }}
                        tickFormatter={(v) => `${Math.round(v)}`}
                        label={{ value: 'Sales (Millions)', angle: -90, position: 'insideLeft', offset: 10 }}
                      />
                      <Tooltip formatter={(v) => v != null ? `${v.toFixed(2)}M` : '-'} />
                      <Line type="monotone" dataKey="hist2024" name="2024 Historical" stroke="#10b981" dot={false} isAnimationActive={false} connectNulls />
                      <Line type="monotone" dataKey="hist2025" name="2025 Historical" stroke="#3b82f6" dot={false} isAnimationActive={false} connectNulls />
                      {forecast.length > 0 && (
                        <Line type="monotone" dataKey="forecast" name="2025 Forecast" stroke="#ef4444" dot={false} isAnimationActive={false} connectNulls />
                      )}
                    </LineChart>
                  </ResponsiveContainer>
                ) : (
                  <ResponsiveContainer width="100%" height={400}>
                    <LineChart
                      data={monthsLabels.map((label, i) => ({
                        month: label,
                        hist2024: series1Monthly[i] != null ? series1Monthly[i] / 1_000_000 : null,
                        hist2025: series2Monthly[i] != null ? series2Monthly[i] / 1_000_000 : null,
                        forecast: seriesForecastMonthly[i] != null ? seriesForecastMonthly[i] / 1_000_000 : null,
                      }))}
                      margin={{ top: 20, right: 30, left: 20, bottom: 40 }}
                    >
                      <CartesianGrid strokeDasharray="3 3" />
                      <XAxis
                        dataKey="month"
                        tick={{ fontSize: 10 }}
                        label={{ value: 'Month', position: 'insideBottom', offset: -15 }}
                      />
                      <YAxis
                        tick={{ fontSize: 10 }}
                        tickFormatter={(v) => `${Math.round(v)}`}
                        label={{ value: 'Sales (Millions)', angle: -90, position: 'insideLeft', offset: 10 }}
                      />
                      <Tooltip formatter={(v) => v != null ? `${v.toFixed(2)}M` : '-'} />
                      <Line type="monotone" dataKey="hist2024" name="2024 Historical" stroke="#10b981" dot={true} isAnimationActive={false} connectNulls />
                      <Line type="monotone" dataKey="hist2025" name="2025 Historical" stroke="#3b82f6" dot={true} isAnimationActive={false} connectNulls />
                      {forecast.length > 0 && (
                        <Line type="monotone" dataKey="forecast" name="2025 Forecast" stroke="#ef4444" dot={true} isAnimationActive={false} connectNulls />
                      )}
                    </LineChart>
                  </ResponsiveContainer>
                )}
              </div>
            )}
          </div>
        </div>
      </div>

      <div className="mt-6 bg-white rounded-lg shadow-sm border border-gray-100 overflow-hidden">
        <div className="p-4 border-b border-gray-100">
          <h2 className="text-sm font-semibold text-gray-900">
            Monthly Comparison ({year1Display || ''} vs {year2Display || ''} vs {forecastYear || 'Forecast'})
          </h2>
        </div>
        <div className="overflow-x-auto">
          <table className="min-w-full">
            <thead>
              <tr className="text-left text-xs text-gray-500 uppercase tracking-wide sticky top-0 bg-gray-50 z-10">
                <th className="px-4 py-2">Month</th>
                <th className="px-4 py-2">{year1Display || ''}</th>
                <th className="px-4 py-2">{year2Display || ''}</th>
                <th className="px-4 py-2">{forecastYear || 'Forecast'}</th>
                <th className="px-4 py-2">Change vs {year2Display || ''}</th>
                <th className="px-4 py-2">Relative</th>
              </tr>
            </thead>
            <tbody>
              {monthsLabels.map((_, idx) => {
                const row = monthlyRows[idx];
                const v1 = row.v1;
                const v2 = row.v2;
                const vForecast = row.vForecast;
                const diff = Number.isFinite(v2) && Number.isFinite(vForecast) ? vForecast - v2 : null;
                const isPositive = typeof diff === 'number' ? diff >= 0 : null;
                const isNegative = typeof diff === 'number' ? diff < 0 : null;
                const percent = Number.isFinite(diff) && v2 !== 0 ? (diff / v2) * 100 : null;
                const maxVal = Math.max(
                  ...monthlyRows.map(r => (Number.isFinite(r.v1) ? r.v1 : 0)),
                  ...monthlyRows.map(r => (Number.isFinite(r.v2) ? r.v2 : 0)),
                  ...monthlyRows.map(r => (Number.isFinite(r.vForecast) ? r.vForecast : 0))
                );
                const currentMax = Math.max(
                  Number.isFinite(v1) ? v1 : 0,
                  Number.isFinite(v2) ? v2 : 0,
                  Number.isFinite(vForecast) ? vForecast : 0
                );
                const relativeWidth = maxVal ? Math.min(100, Math.max(0, (currentMax / maxVal) * 100)) : 0;
                return (
                  <tr key={row.monthLabel} className="border-t border-gray-100 odd:bg-white even:bg-gray-50 hover:bg-gray-100 transition-colors">
                    <td className="px-4 py-2 text-sm text-gray-700 whitespace-nowrap">{row.monthLabel}</td>
                    <td className="px-4 py-2 text-sm text-gray-900 font-medium whitespace-nowrap">{Number.isFinite(v1) ? `$${Math.round(v1).toLocaleString()}` : '—'}</td>
                    <td className="px-4 py-2 text-sm font-medium whitespace-nowrap" style={{ color: '#3b82f6' }}>{Number.isFinite(v2) ? `$${Math.round(v2).toLocaleString()}` : '—'}</td>
                    <td className="px-4 py-2 text-sm font-medium whitespace-nowrap" style={{ color: '#ef4444' }}>{Number.isFinite(vForecast) ? `$${Math.round(vForecast).toLocaleString()}` : '—'}</td>
                    <td className="px-4 py-2 text-sm whitespace-nowrap">
                      {typeof diff === 'number' ? (
                        <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs ${isPositive ? 'bg-green-50 text-green-700' : isNegative ? 'bg-red-50 text-red-700' : 'bg-gray-50 text-gray-600'}`}>
                          <span>{isPositive ? '▲' : isNegative ? '▼' : '•'}</span>
                          <span>{`${(isPositive ? '+' : isNegative ? '' : '')}${Math.round(diff).toLocaleString()}`}</span>
                          {percent !== null && Number.isFinite(percent) && (
                            <span className="text-[10px] opacity-70">{`(${(isPositive ? '+' : '')}${percent.toFixed(1)}%)`}</span>
                          )}
                        </span>
                      ) : (
                        <span className="text-gray-400 text-xs">—</span>
                      )}
                    </td>
                    <td className="px-4 py-2">
                      <div className="w-32 h-2 bg-gray-200 rounded-full overflow-hidden">
                        <div
                          className="h-2 rounded-full"
                          style={{ width: `${relativeWidth}%`, backgroundColor: Number.isFinite(vForecast) ? '#ef4444' : Number.isFinite(v2) ? '#3b82f6' : '#10b981' }}
                        />
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};

export default ForecastPage;


