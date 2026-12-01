import React, { useEffect, useRef, useState } from 'react';
import { X, Send, Loader2, FileText } from 'lucide-react';
import {
  answerDocumentConnection,
  documentMessageHasSources,
  extractDocumentSourceEntries,
  pickDocumentAnswerText,
  stripDocumentAnswerSources,
} from '../utils/documentIntelligenceApi';
import MarkdownRenderer from './MarkdownRenderer';
import DocumentSourcesModal from './DocumentSourcesModal';

/**
 * Modal Q&A against a completed document connection.
 */
const DocumentChatModal = ({ connectionId, filename, onClose }) => {
  const [query, setQuery] = useState('');
  const [answer, setAnswer] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const inputRef = useRef(null);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape') onClose?.();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const onAsk = async () => {
    if (!connectionId || !query.trim() || busy) return;
    setBusy(true);
    setError('');
    setAnswer(null);
    try {
      const out = await answerDocumentConnection(connectionId, { query: query.trim() });
      setAnswer(out);
    } catch (e) {
      setError(e.message || 'Failed to get answer');
    } finally {
      setBusy(false);
    }
  };

  if (!connectionId) return null;

  return (
    <div
      className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-labelledby="doc-chat-title"
    >
      <div
        className="bg-[#1f2024] border border-[#383838] rounded-2xl w-full max-w-2xl max-h-[85vh] flex flex-col shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between px-5 py-4 border-b border-[#383838] shrink-0">
          <div className="min-w-0">
            <h3 id="doc-chat-title" className="text-base font-semibold text-white truncate">
              Ask about document
            </h3>
            <p className="text-xs text-gray-400 mt-0.5 truncate">{filename || `connection ${connectionId}`}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-gray-400 hover:text-white transition-colors p-1"
            aria-label="Close"
          >
            <X size={18} />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-4 min-h-[200px]">
          {error ? (
            <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-red-300 text-sm">
              {error}
            </div>
          ) : null}

          {!answer && !busy && !error ? (
            <p className="text-sm text-gray-500">
              Ask a question about this document. Answers include page citations when available.
            </p>
          ) : null}

          {busy ? (
            <div className="flex items-center gap-2 text-sm text-gray-400">
              <Loader2 className="w-4 h-4 animate-spin" />
              Thinking…
            </div>
          ) : null}

          {answer ? (() => {
            const body = pickDocumentAnswerText(answer, { abstained: answer.abstained === true });
            const displayBody = stripDocumentAnswerSources(body);
            const sourceEntries = extractDocumentSourceEntries({
              content: body,
              citations: answer.citations,
              table_cell_citations: answer.table_cell_citations,
            });
            const hasSources = documentMessageHasSources({
              content: body,
              citations: answer.citations,
              table_cell_citations: answer.table_cell_citations,
            });
            return (
            <div className="space-y-3">
              <div className="text-[11px] text-gray-500 uppercase tracking-wide">
                {answer.generator}
                {answer.abstained ? ' · abstained' : ''}
                {answer.effective_mode ? ` · ${answer.effective_mode}` : ''}
              </div>
              <MarkdownRenderer
                content={displayBody}
                className="chat-ai-markdown text-sm"
              />
              {hasSources ? (
                <button
                  type="button"
                  onClick={() => setSourcesOpen(true)}
                  className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-white/15 bg-white/[0.04] text-[12px] leading-4 text-slate-300 hover:bg-white/[0.08] hover:text-white transition-colors"
                >
                  <FileText className="w-3 h-3 text-[#C4B5FD]" aria-hidden="true" />
                  Sources
                  <span className="text-slate-500">
                    {sourceEntries.sources.length + sourceEntries.tableCells.length}
                  </span>
                </button>
              ) : null}
              <DocumentSourcesModal
                open={sourcesOpen}
                onClose={() => setSourcesOpen(false)}
                sources={sourceEntries.sources}
                tableCells={sourceEntries.tableCells}
              />
            </div>
            );
          })() : null}
        </div>

        <div className="px-5 py-4 border-t border-[#383838] shrink-0">
          <div className="flex gap-2">
            <input
              ref={inputRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && !e.shiftKey && onAsk()}
              placeholder="Ask a question…"
              disabled={busy}
              className="flex-1 px-3 py-2.5 rounded-lg bg-[#11131A] border border-[#383838] text-sm text-white placeholder:text-gray-500 focus:outline-none focus:ring-2 focus:ring-violet-500/50 disabled:opacity-60"
            />
            <button
              type="button"
              onClick={onAsk}
              disabled={busy || !query.trim()}
              className="inline-flex items-center gap-1.5 px-4 py-2.5 rounded-lg bg-violet-600 text-white text-sm font-medium hover:bg-violet-500 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            >
              {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
              Ask
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default DocumentChatModal;
