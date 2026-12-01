import React from 'react';
import { AlertTriangle } from 'lucide-react';
import { formatDateTimeForUser } from '../../utils/timeFormatter';
import {
  getStaleBannerMessage,
  isStaleHealthStatus,
} from '../../utils/connectionHealth';

/**
 * Keep last chart_data visible; banner only when parent connection is stale.
 * @param {{
 *   health?: import('../../types/connectionHealth').ConnectionHealth | null,
 *   className?: string,
 * }} props
 */
const ChartStaleBanner = ({ health, className = '' }) => {
  if (!health || !isStaleHealthStatus(health.health_status)) return null;

  const message = getStaleBannerMessage(health, formatDateTimeForUser);
  if (!message) return null;

  return (
    <div
      role="status"
      data-testid="chart-stale-banner"
      data-health-status={health.health_status}
      className={`flex items-start gap-2 px-3 py-2 text-xs border-b border-amber-500/30 bg-amber-500/10 text-amber-100 ${className}`}
    >
      <AlertTriangle className="w-3.5 h-3.5 mt-0.5 shrink-0 text-amber-300" />
      <span className="leading-snug">{message}</span>
    </div>
  );
};

export default ChartStaleBanner;
