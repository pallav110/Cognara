import React from 'react';
import ReactMarkdown, { defaultUrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import DocumentCitationChip from './DocumentCitationChip';
import CollapsedCitationGroup from './CollapsedCitationGroup';
import {
  CITATION_URL_RE,
  COLLAPSED_CITE_URL_RE,
  parseCitationHref,
  parseCollapsedCitationHref,
  rewriteCitationMarkers,
} from '../utils/documentCitations';

// Hoisted so identity is stable across renders.
const LIGHT_TEXT_COMPONENTS = {
  h1: ({ node, ...props }) => <h1 className="text-xl font-bold mb-2 mt-3 text-white" {...props} />,
  h2: ({ node, ...props }) => <h2 className="text-lg font-bold mb-2 mt-3 text-white" {...props} />,
  h3: ({ node, ...props }) => <h3 className="text-base font-semibold mb-1 mt-2 text-blue-200" {...props} />,
  h4: ({ node, ...props }) => <h4 className="text-sm font-semibold mb-1 mt-2 text-blue-200" {...props} />,
  p: ({ node, ...props }) => <p className="mb-2 leading-relaxed text-white" {...props} />,
  ul: ({ node, ...props }) => <ul className="list-disc mb-2 ml-4 space-y-1 text-white" {...props} />,
  ol: ({ node, ...props }) => <ol className="list-decimal mb-2 ml-4 space-y-1 text-white" {...props} />,
  li: ({ node, ...props }) => <li className="text-white" {...props} />,
  code: ({ node, inline, children, ...props }) => inline ? (
    <code className="bg-white/20 text-blue-100 px-1.5 py-0.5 rounded text-sm font-mono" {...props}>{children}</code>
  ) : (
    <code className="block bg-white/10 text-blue-100 p-3 rounded-lg overflow-x-auto text-sm font-mono mb-2" {...props}>{children}</code>
  ),
  pre: ({ node, ...props }) => <pre className="mb-2 overflow-x-auto" {...props} />,
  blockquote: ({ node, ...props }) => <blockquote className="border-l-4 border-blue-300 pl-3 italic my-2 text-blue-100 bg-white/5 rounded-r py-1" {...props} />,
  a: ({ node, ...props }) => <a className="text-blue-200 hover:text-white underline" target="_blank" rel="noopener noreferrer" {...props} />,
  strong: ({ node, ...props }) => <strong className="font-bold text-white" {...props} />,
  em: ({ node, ...props }) => <em className="italic text-blue-100" {...props} />,
  hr: ({ node, ...props }) => <hr className="my-3 border-blue-400/40" {...props} />,
  table: ({ node, ...props }) => <div className="overflow-x-auto mb-2"><table className="min-w-full border-collapse border border-blue-400/30" {...props} /></div>,
  thead: ({ node, ...props }) => <thead className="bg-white/10" {...props} />,
  th: ({ node, ...props }) => <th className="border border-blue-400/30 px-3 py-2 text-left font-semibold text-white" {...props} />,
  td: ({ node, ...props }) => <td className="border border-blue-400/30 px-3 py-2 text-blue-100" {...props} />,
};

const DARK_TEXT_COMPONENTS = {
  ...LIGHT_TEXT_COMPONENTS,
  h1: ({ node, ...props }) => <h1 className="text-xl font-bold mb-2 mt-3 text-[#F3F4F6]" {...props} />,
  h2: ({ node, ...props }) => <h2 className="text-lg font-bold mb-2 mt-3 text-[#F3F4F6]" {...props} />,
  h3: ({ node, ...props }) => <h3 className="text-base font-semibold mb-1 mt-2 text-[#E5E7EB]" {...props} />,
  h4: ({ node, ...props }) => <h4 className="text-sm font-semibold mb-1 mt-2 text-[#E5E7EB]" {...props} />,
  p: ({ node, ...props }) => <p className="mb-2 leading-relaxed text-[#D1D5DB]" {...props} />,
  ul: ({ node, ...props }) => <ul className="list-disc mb-2 ml-4 space-y-1 text-[#D1D5DB]" {...props} />,
  ol: ({ node, ...props }) => <ol className="list-decimal mb-2 ml-4 space-y-1 text-[#D1D5DB]" {...props} />,
  li: ({ node, ...props }) => <li className="text-[#D1D5DB]" {...props} />,
  blockquote: ({ node, ...props }) => <blockquote className="border-l-4 border-[#7B61FF]/50 pl-3 italic my-2 text-[#C4B5FD] bg-[#7B61FF]/5 rounded-r py-1" {...props} />,
};

/**
 * MarkdownRenderer with inline citation pills.
 *
 * Two source notations reach the renderer:
 *   - `[PDF + N]` — rendered by the backend from resolved evidence blocks. N is
 *     the 1-based index into the answer's Sources list.
 *   - `[N]` — a model-written evidence marker that the backend could not map.
 *     Those are left as literal text: they are not citations, and turning them
 *     into a pill would attach a random passage to the claim.
 *
 * A marker is only converted when it resolves to a real citation; anything out
 * of range stays as plain text rather than pointing at the wrong document.
 */

/**
 * react-markdown's default URL sanitizer only keeps http/https/mailto/tel and
 * blank URLs, so it rewrites `cite://3` to `""`. That silently dropped every
 * citation pill: the marker became a link with no href and the `a` override
 * never matched. Keeping the internal `cite://` scheme is safe — it is never
 * navigated to; the `a` override swaps it for a button.
 */
const urlTransform = (url) => (
  CITATION_URL_RE.test(url) || COLLAPSED_CITE_URL_RE.test(url)
    ? url
    : defaultUrlTransform(url)
);

const MarkdownRenderer = React.memo(function MarkdownRenderer({
  content,
  className = '',
  lightText = false,
  citations = null,
  onOpenPdf = null,
}) {
  let processedContent = (content || '').replace(/([^\n])\n([^\n])/g, '$1  \n$2');

  const hasCitations = Array.isArray(citations) && citations.length > 0;
  const components = hasCitations
    ? makeInlineComponents(citations, onOpenPdf, lightText ? LIGHT_TEXT_COMPONENTS : DARK_TEXT_COMPONENTS)
    : (lightText ? LIGHT_TEXT_COMPONENTS : DARK_TEXT_COMPONENTS);

  if (hasCitations) {
    processedContent = rewriteCitationMarkers(processedContent, citations.length);
  }

  return (
    <div className={`markdown-content ${className}`}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={components}
        urlTransform={hasCitations ? urlTransform : defaultUrlTransform}
      >
        {processedContent}
      </ReactMarkdown>
    </div>
  );
});

function makeInlineComponents(citations, onOpenPdf, base) {
  const baseA = base.a;
  return {
    ...base,
    a: ({ node, href, children, ...props }) => {
      // A collapsed run of chips: one marker standing for several sources.
      const group = parseCollapsedCitationHref(href);
      if (group) {
        // Pair each index with its citation *before* filtering. Filtering
        // first and indexing afterwards shifted every row after a missing
        // citation, so the popover showed the wrong page next to the number.
        const items = group
          .map((idx) => {
            const cite = citations[idx - 1];
            return cite ? { ...cite, index: idx } : null;
          })
          .filter(Boolean);
        if (items.length) {
          return (
            <CollapsedCitationGroup
              citations={items}
              onOpenPdf={onOpenPdf}
            />
          );
        }
      }
      const idx = parseCitationHref(href);
      if (idx != null) {
        const cite = citations[idx - 1];
        if (cite) {
          return (
            <DocumentCitationChip
              citation={{ ...cite, index: idx }}
              index={idx}
              inline
              onOpenPdf={onOpenPdf}
            />
          );
        }
      }
      return baseA({ node, href, children, ...props });
    },
  };
}

export default MarkdownRenderer;
