import React from 'react';
import { RefreshCw } from 'lucide-react';
import {
  getHealthStatusChipStyle,
  getHealthStatusLabel,
} from '../../utils/connectionHealth';

/**
 * @param {{
 *   status?: string | null,
 *   testing?: boolean,
 *   className?: string,
 * }} props
 */
const ConnectionHealthStatusChip = ({ status, testing = false, className = '' }) => {
  const displayStatus = testing ? 'testing' : status || 'unknown';
  const label = getHealthStatusLabel(displayStatus);
  const style = getHealthStatusChipStyle(displayStatus);

  return (
    <span
      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium border ${style} ${className}`}
      data-health-status={displayStatus}
    >
      {testing && <RefreshCw className="w-3 h-3 animate-spin" />}
      {label}
    </span>
  );
};

export default ConnectionHealthStatusChip;
