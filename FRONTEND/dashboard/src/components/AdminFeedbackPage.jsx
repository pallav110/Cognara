import React, { useEffect, useMemo, useState } from 'react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';

const clampLimit = (value) => {
  const n = Number(value);
  if (!Number.isFinite(n)) return 20;
  return Math.max(1, Math.min(100, Math.floor(n)));
};

const AdminFeedbackPage = () => {
  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [limit, setLimit] = useState(20);
  const [pages, setPages] = useState(1);

  const [feedbackType, setFeedbackType] = useState(''); // "", "satisfied", "not_satisfied"
  const [connectionId, setConnectionId] = useState('');

  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const queryString = useMemo(() => {
    const params = new URLSearchParams();
    params.set('page', String(page));
    params.set('limit', String(clampLimit(limit)));
    if (feedbackType) params.set('feedback_type', feedbackType);
    if (String(connectionId || '').trim()) params.set('connection_id', String(connectionId).trim());
    return params.toString();
  }, [page, limit, feedbackType, connectionId]);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError('');
      try {
        const data = await authenticatedFetchJson(`${API_BASE_URL}/admin/feedback?${queryString}`);
        if (cancelled) return;
        setItems(Array.isArray(data?.items) ? data.items : []);
        setTotal(Number(data?.total || 0));
        setPage(Number(data?.page || 1));
        setLimit(Number(data?.limit || 20));
        setPages(Number(data?.pages || 1));
      } catch (e) {
        if (cancelled) return;
        const msg = String(e?.message || 'Failed to load admin feedback');
        setError(msg);
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    load();
    return () => {
      cancelled = true;
    };
  }, [queryString]);

  const canPrev = page > 1;
  const canNext = page < pages;

  return (
    <div className="p-6 max-w-7xl mx-auto">
      <div className="flex items-start justify-between gap-4 mb-6">
        <div>
          <h1 className="text-2xl font-semibold text-gray-900">Admin Feedback</h1>
          <p className="text-sm text-gray-600 mt-1">
            Browse thumbs up/down feedback, user comments, and learned rules.
          </p>
        </div>
        <div className="text-sm text-gray-600">
          Total: <span className="font-medium text-gray-900">{total}</span>
        </div>
      </div>

      <div className="bg-white rounded-xl border border-gray-200 p-4 mb-4">
        <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
          <div>
            <label className="block text-xs font-medium text-gray-600 mb-1">Feedback type</label>
            <select
              value={feedbackType}
              onChange={(e) => {
                setPage(1);
                setFeedbackType(e.target.value);
              }}
              className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm"
            >
              <option value="">All</option>
              <option value="satisfied">Satisfied</option>
              <option value="not_satisfied">Not satisfied</option>
            </select>
          </div>

          <div>
            <label className="block text-xs font-medium text-gray-600 mb-1">Connection ID</label>
            <input
              value={connectionId}
              onChange={(e) => {
                setPage(1);
                setConnectionId(e.target.value);
              }}
              placeholder="e.g. 3"
              className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm"
            />
          </div>

          <div>
            <label className="block text-xs font-medium text-gray-600 mb-1">Limit</label>
            <input
              type="number"
              min={1}
              max={100}
              value={limit}
              onChange={(e) => {
                setPage(1);
                setLimit(e.target.value);
              }}
              className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm"
            />
            <div className="text-xs text-gray-500 mt-1">Max 100</div>
          </div>

          <div className="flex items-end gap-2">
            <button
              onClick={() => {
                setPage(1);
                setLimit(20);
                setFeedbackType('');
                setConnectionId('');
              }}
              className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm hover:bg-gray-50"
            >
              Reset
            </button>
          </div>
        </div>
      </div>

      {error && (
        <div className="mb-4 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">
          {error}
        </div>
      )}

      <div className="bg-white rounded-xl border border-gray-200 overflow-hidden">
        <div className="overflow-x-auto">
          <table className="min-w-full text-sm">
            <thead className="bg-gray-50 text-gray-700">
              <tr>
                <th className="text-left font-medium px-4 py-3">ID</th>
                <th className="text-left font-medium px-4 py-3">User</th>
                <th className="text-left font-medium px-4 py-3">Type</th>
                <th className="text-left font-medium px-4 py-3">Connection</th>
                <th className="text-left font-medium px-4 py-3">Created</th>
                <th className="text-left font-medium px-4 py-3">Comment</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200">
              {loading ? (
                <tr>
                  <td className="px-4 py-6 text-gray-600" colSpan={6}>
                    Loading...
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td className="px-4 py-6 text-gray-600" colSpan={6}>
                    No feedback found for these filters.
                  </td>
                </tr>
              ) : (
                items.map((row) => (
                  <tr key={row.id} className="align-top">
                    <td className="px-4 py-3 text-gray-900">{row.id}</td>
                    <td className="px-4 py-3 text-gray-900">{row.user_name || '-'}</td>
                    <td className="px-4 py-3">
                      <span
                        className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ${
                          row.feedback_type === 'satisfied'
                            ? 'bg-green-100 text-green-700'
                            : 'bg-red-100 text-red-700'
                        }`}
                      >
                        {row.feedback_type}
                      </span>
                    </td>
                    <td className="px-4 py-3 text-gray-900">{row.connection_name || '-'}</td>
                    <td className="px-4 py-3 text-gray-700">
                      {row.created_at ? new Date(row.created_at).toLocaleString() : '-'}
                    </td>
                    <td className="px-4 py-3 text-gray-700">
                      {row.user_comment || <span className="text-gray-400">—</span>}
                      {row.rule_text ? (
                        <div className="mt-2 text-xs text-gray-600">
                          <div className="font-medium text-gray-700">Rule learned</div>
                          <div className="whitespace-pre-wrap">{row.rule_text}</div>
                        </div>
                      ) : null}
                      {row.original_sql ? (
                        <details className="mt-2">
                          <summary className="cursor-pointer text-xs text-blue-700">Original SQL</summary>
                          <pre className="mt-2 text-xs bg-gray-50 border border-gray-200 rounded-md p-2 overflow-x-auto">
                            {row.original_sql}
                          </pre>
                        </details>
                      ) : null}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="flex items-center justify-between gap-3 px-4 py-3 border-t border-gray-200">
          <div className="text-sm text-gray-600">
            Page <span className="font-medium text-gray-900">{page}</span> of{' '}
            <span className="font-medium text-gray-900">{pages}</span>
          </div>
          <div className="flex items-center gap-2">
            <button
              disabled={!canPrev || loading}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
              className="rounded-md border border-gray-300 px-3 py-1.5 text-sm disabled:opacity-50 hover:bg-gray-50"
            >
              Prev
            </button>
            <button
              disabled={!canNext || loading}
              onClick={() => setPage((p) => p + 1)}
              className="rounded-md border border-gray-300 px-3 py-1.5 text-sm disabled:opacity-50 hover:bg-gray-50"
            >
              Next
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default AdminFeedbackPage;

