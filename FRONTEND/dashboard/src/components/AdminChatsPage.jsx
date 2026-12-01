import React, { useEffect, useMemo, useState } from 'react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { ArrowLeft, MessageSquare, User, Bot } from 'lucide-react';

// ─── Sessions List View ───────────────────────────────────────────────────────

const SessionsList = ({ onSelectSession }) => {
  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pages, setPages] = useState(1);
  const [search, setSearch] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const queryString = useMemo(() => {
    const params = new URLSearchParams();
    params.set('page', String(page));
    params.set('limit', '20');
    return params.toString();
  }, [page]);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError('');
      try {
        const data = await authenticatedFetchJson(
          `${API_BASE_URL}/admin/chat-sessions?${queryString}`
        );
        if (cancelled) return;
        setItems(Array.isArray(data?.items) ? data.items : []);
        setTotal(Number(data?.total || 0));
        setPage(Number(data?.page || 1));
        setPages(Number(data?.pages || 1));
      } catch (e) {
        if (cancelled) return;
        setError(String(e?.message || 'Failed to load chat sessions'));
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    load();
    return () => { cancelled = true; };
  }, [queryString]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return items;
    return items.filter(
      (s) =>
        (s.session_name || '').toLowerCase().includes(q) ||
        (s.user_name || '').toLowerCase().includes(q)
    );
  }, [items, search]);

  return (
    <div className="p-6 max-w-5xl mx-auto">
      <div className="flex items-start justify-between gap-4 mb-6">
        <div>
          <h1 className="text-2xl font-semibold text-gray-900">Admin Chats</h1>
          <p className="text-sm text-gray-600 mt-1">
            All user chat sessions. Click a row to see the full conversation.
          </p>
        </div>
        <div className="text-sm text-gray-600 shrink-0">
          Total: <span className="font-medium text-gray-900">{total}</span>
        </div>
      </div>

      {/* Search bar */}
      <div className="bg-white rounded-xl border border-gray-200 p-4 mb-4">
        <input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Filter by session name or user name…"
          className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm"
        />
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
                <th className="text-left font-medium px-4 py-3">Session</th>
                <th className="text-left font-medium px-4 py-3">User</th>
                <th className="text-center font-medium px-4 py-3">Messages</th>
                <th className="text-left font-medium px-4 py-3">Last updated</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200">
              {loading ? (
                <tr>
                  <td className="px-4 py-6 text-gray-600" colSpan={4}>
                    Loading…
                  </td>
                </tr>
              ) : filtered.length === 0 ? (
                <tr>
                  <td className="px-4 py-6 text-gray-600" colSpan={4}>
                    No sessions found.
                  </td>
                </tr>
              ) : (
                filtered.map((session) => (
                  <tr
                    key={session.id}
                    onClick={() => onSelectSession(session)}
                    className="cursor-pointer hover:bg-blue-50 transition-colors"
                  >
                    <td className="px-4 py-3">
                      <div className="flex items-center gap-2">
                        <MessageSquare className="w-4 h-4 text-blue-500 shrink-0" />
                        <span className="font-medium text-gray-900">
                          {session.session_name || `Session #${session.id}`}
                        </span>
                      </div>
                    </td>
                    <td className="px-4 py-3 text-gray-700">{session.user_name || '—'}</td>
                    <td className="px-4 py-3 text-center text-gray-700">
                      {session.message_count ?? '—'}
                    </td>
                    <td className="px-4 py-3 text-gray-700">
                      {session.updated_at
                        ? new Date(session.updated_at).toLocaleString()
                        : '—'}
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
              disabled={page <= 1 || loading}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
              className="rounded-md border border-gray-300 px-3 py-1.5 text-sm disabled:opacity-50 hover:bg-gray-50"
            >
              Prev
            </button>
            <button
              disabled={page >= pages || loading}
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

// ─── Message Bubble ───────────────────────────────────────────────────────────

const MessageBubble = ({ msg }) => {
  const isUser = msg.message_type === 'user';
  return (
    <div className={`flex gap-3 ${isUser ? 'justify-end' : 'justify-start'}`}>
      {!isUser && (
        <div className="w-8 h-8 rounded-full bg-blue-100 flex items-center justify-center shrink-0 mt-1">
          <Bot className="w-4 h-4 text-blue-600" />
        </div>
      )}
      <div
        className={`max-w-[75%] rounded-2xl px-4 py-3 text-sm whitespace-pre-wrap leading-relaxed ${
          isUser
            ? 'bg-blue-600 text-white rounded-br-sm'
            : 'bg-white border border-gray-200 text-gray-800 rounded-bl-sm'
        }`}
      >
        {msg.content || <span className="italic opacity-60">(no content)</span>}
      </div>
      {isUser && (
        <div className="w-8 h-8 rounded-full bg-gray-200 flex items-center justify-center shrink-0 mt-1">
          <User className="w-4 h-4 text-gray-600" />
        </div>
      )}
    </div>
  );
};

// ─── Session Messages View ────────────────────────────────────────────────────

const SessionMessages = ({ session, onBack }) => {
  const [messages, setMessages] = useState([]);
  const [sessionName, setSessionName] = useState(session.session_name || '');
  const [page, setPage] = useState(1);
  const [totalPages, setTotalPages] = useState(1);
  const [totalMessages, setTotalMessages] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError('');
      try {
        const data = await authenticatedFetchJson(
          `${API_BASE_URL}/admin/chat-sessions/${session.id}/messages?page=${page}&limit=30`
        );
        if (cancelled) return;
        setMessages(Array.isArray(data?.messages) ? data.messages : []);
        setSessionName(data?.session_name || session.session_name || '');
        setTotalPages(Number(data?.pagination?.total_pages || 1));
        setTotalMessages(Number(data?.pagination?.total_messages || 0));
        setPage(Number(data?.pagination?.page || 1));
      } catch (e) {
        if (cancelled) return;
        setError(String(e?.message || 'Failed to load messages'));
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    load();
    return () => { cancelled = true; };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session.id, page]);

  return (
    <div className="p-6 max-w-3xl mx-auto">
      {/* Header */}
      <div className="flex items-center gap-3 mb-6">
        <button
          onClick={onBack}
          className="flex items-center gap-1.5 text-sm text-gray-600 hover:text-gray-900 transition-colors"
        >
          <ArrowLeft className="w-4 h-4" />
          Back
        </button>
        <div className="h-4 w-px bg-gray-300" />
        <div>
          <h1 className="text-xl font-semibold text-gray-900">{sessionName}</h1>
          <p className="text-xs text-gray-500 mt-0.5">
            {session.user_name ? `by ${session.user_name} · ` : ''}
            {totalMessages} message{totalMessages !== 1 ? 's' : ''}
          </p>
        </div>
      </div>

      {error && (
        <div className="mb-4 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">
          {error}
        </div>
      )}

      {/* Messages */}
      <div className="space-y-4 mb-6">
        {loading ? (
          <div className="text-center text-sm text-gray-600 py-8">Loading messages…</div>
        ) : messages.length === 0 ? (
          <div className="text-center text-sm text-gray-600 py-8">No messages in this session.</div>
        ) : (
          messages.map((msg) => <MessageBubble key={msg.id} msg={msg} />)
        )}
      </div>

      {/* Pagination */}
      {totalPages > 1 && (
        <div className="flex items-center justify-between gap-3 bg-white rounded-xl border border-gray-200 px-4 py-3">
          <div className="text-sm text-gray-600">
            Page <span className="font-medium text-gray-900">{page}</span> of{' '}
            <span className="font-medium text-gray-900">{totalPages}</span>
          </div>
          <div className="flex items-center gap-2">
            <button
              disabled={page <= 1 || loading}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
              className="rounded-md border border-gray-300 px-3 py-1.5 text-sm disabled:opacity-50 hover:bg-gray-50"
            >
              Prev
            </button>
            <button
              disabled={page >= totalPages || loading}
              onClick={() => setPage((p) => p + 1)}
              className="rounded-md border border-gray-300 px-3 py-1.5 text-sm disabled:opacity-50 hover:bg-gray-50"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  );
};

// ─── Root Component ───────────────────────────────────────────────────────────

const AdminChatsPage = () => {
  const [selectedSession, setSelectedSession] = useState(null);

  if (selectedSession) {
    return (
      <SessionMessages
        session={selectedSession}
        onBack={() => setSelectedSession(null)}
      />
    );
  }

  return <SessionsList onSelectSession={setSelectedSession} />;
};

export default AdminChatsPage;
