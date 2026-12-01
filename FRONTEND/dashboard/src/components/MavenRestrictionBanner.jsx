import React from 'react';
import { AlertTriangle, X } from 'lucide-react';
import { MAVEN_RESTRICTION_TITLE } from '../utils/apiErrorUtils';

/**
 * Consistent Maven off-hours (HTTP 423 / SSE MAVEN_DB_OFF_HOURS) banner.
 */
export default function MavenRestrictionBanner({
  title = MAVEN_RESTRICTION_TITLE,
  message,
  onDismiss,
  className = '',
}) {
  if (!message) return null;

  return (
    <div
      role="alert"
      className={`flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 ${className}`}
    >
      <AlertTriangle className="w-4 h-4 text-amber-600 flex-shrink-0 mt-0.5" />
      <div className="min-w-0 flex-1">
        <p className="text-xs font-semibold text-amber-900">{title}</p>
        <p className="text-[11px] text-amber-800 mt-0.5 leading-relaxed whitespace-pre-wrap">
          {message}
        </p>
        <p className="text-[10px] text-amber-700/80 mt-1.5">
          Connection stays selected. Try again later — credentials are not invalid.
        </p>
      </div>
      {onDismiss && (
        <button
          type="button"
          onClick={onDismiss}
          className="p-0.5 rounded text-amber-700/70 hover:text-amber-900 hover:bg-amber-100 transition-colors flex-shrink-0"
          aria-label="Dismiss"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      )}
    </div>
  );
}
