import React from 'react';
import { createPortal } from 'react-dom';
import { Check, X } from 'lucide-react';
import { hasClaimVerification, normalizeClaimVerification } from '../utils/claimVerification';

/**
 * Small "Verified" badge for Ask Data answers.
 * Answer prose stays authoritative — opening the popup only reveals whether
 * numbers matched the query results or were corrected to match them.
 *
 * @param {'dark' | 'light'} [tone='dark']
 */
export default function ClaimVerificationPanel({ claimVerification, tone = 'dark' }) {
  const [isOpen, setIsOpen] = React.useState(false);

  React.useEffect(() => {
    if (!isOpen) return undefined;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') setIsOpen(false);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [isOpen]);

  if (!hasClaimVerification(claimVerification)) return null;

  const normalized = normalizeClaimVerification(claimVerification);
  if (normalized.status !== 'verified' && normalized.status !== 'repaired') return null;

  const repairedCount = Number(normalized.claims_repaired) || 0;
  const removedCount = Number(normalized.unsupported_removed) || 0;
  const checkedCount = normalized.claims.length;
  const wasRepaired = normalized.status === 'repaired' || repairedCount > 0;
  const detail = wasRepaired
    ? 'Some numbers were corrected to match the query results.'
    : 'These numbers match the query results.';

  const isLight = tone === 'light';
  const badgeClass = isLight
    ? 'border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100'
    : 'border-emerald-400/30 bg-emerald-400/10 text-emerald-300 hover:bg-emerald-400/20';

  const stats = [
    checkedCount > 0 && { label: 'Numbers checked', value: checkedCount },
    repairedCount > 0 && { label: 'Corrected', value: repairedCount },
    removedCount > 0 && { label: 'Removed as unsupported', value: removedCount },
  ].filter(Boolean);

  const popup = (
    <div
      className="fixed inset-0 z-9999 flex items-center justify-center bg-black/60 p-4"
      onClick={() => setIsOpen(false)}
      role="presentation"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Answer verification"
        onClick={(e) => e.stopPropagation()}
        className={`w-full max-w-sm rounded-2xl border shadow-2xl ${
          isLight ? 'border-gray-200 bg-white' : 'border-white/10 bg-[#1B1C21]'
        }`}
      >
        <div className={`flex items-start justify-between gap-3 px-4 py-3 border-b ${isLight ? 'border-gray-100' : 'border-white/10'}`}>
          <div className="flex items-center gap-2">
            <span className={`grid place-items-center w-6 h-6 rounded-full ${isLight ? 'bg-emerald-50 text-emerald-600' : 'bg-emerald-400/15 text-emerald-300'}`}>
              <Check className="w-3.5 h-3.5" strokeWidth={2.5} aria-hidden="true" />
            </span>
            <h3 className={`text-sm font-semibold ${isLight ? 'text-gray-900' : 'text-white'}`}>
              {wasRepaired ? 'Numbers corrected' : 'Numbers verified'}
            </h3>
          </div>
          <button
            type="button"
            onClick={() => setIsOpen(false)}
            aria-label="Close"
            className={`shrink-0 transition-colors ${isLight ? 'text-gray-400 hover:text-gray-600' : 'text-gray-500 hover:text-gray-300'}`}
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="px-4 py-3 space-y-3">
          <p className={`text-[13px] leading-relaxed ${isLight ? 'text-gray-600' : 'text-slate-300'}`}>{detail}</p>
          {stats.length > 0 && (
            <dl className="space-y-1.5">
              {stats.map((stat) => (
                <div key={stat.label} className="flex items-center justify-between gap-3">
                  <dt className={`text-xs ${isLight ? 'text-gray-500' : 'text-slate-400'}`}>{stat.label}</dt>
                  <dd className={`text-xs font-medium ${isLight ? 'text-gray-800' : 'text-slate-200'}`}>{stat.value}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>
      </div>
    </div>
  );

  return (
    <>
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          setIsOpen(true);
        }}
        aria-haspopup="dialog"
        aria-expanded={isOpen}
        className={`inline-flex items-center gap-0.5 rounded-full border px-1.5 py-px text-[10px] font-medium leading-4 transition-colors ${badgeClass}`}
      >
        <Check className="h-2.5 w-2.5" strokeWidth={2.5} aria-hidden="true" />
        Verified
      </button>
      {isOpen && typeof document !== 'undefined' && createPortal(popup, document.body)}
    </>
  );
}
