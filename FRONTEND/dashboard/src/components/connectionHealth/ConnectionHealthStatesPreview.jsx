import React, { useState } from 'react';
import {
  CONNECTION_HEALTH_MOCKS,
  CONNECTION_HEALTH_STATUSES,
} from '../../utils/connectionHealth';
import { formatDateTimeForUser } from '../../utils/timeFormatter';
import ConnectionHealthStatusChip from './ConnectionHealthStatusChip';
import ChartStaleBanner from './ChartStaleBanner';
import {
  canPerformHealthAction,
  getSafePausedReason,
} from '../../utils/connectionHealth';

/**
 * Static mock gallery for handoff screenshots (Connected / Degraded / Auto-paused /
 * Manual-paused / Testing / Disconnected). Not routed by default — import temporarily
 * or render in Storybook-style reviews.
 */
const ConnectionHealthStatesPreview = () => {
  const [testingStatus, setTestingStatus] = useState(null);

  return (
    <div className="p-6 space-y-6 bg-[#11131A] text-white min-h-screen">
      <div>
        <h1 className="text-xl font-semibold mb-1">Connection health states</h1>
        <p className="text-sm text-gray-400">
          Mock gallery for FE handoff evidence. Uses typed fields only.
        </p>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {CONNECTION_HEALTH_STATUSES.map((status) => {
          const health = CONNECTION_HEALTH_MOCKS[status];
          const testing = testingStatus === status;
          const reason = getSafePausedReason(health);
          return (
            <div
              key={status}
              className="rounded-xl border border-white/10 bg-[#1B1C21] overflow-hidden"
              data-preview-status={status}
            >
              <div className="p-4 space-y-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-sm font-medium capitalize">{status.replace('_', ' ')}</span>
                  <ConnectionHealthStatusChip status={status} testing={testing} />
                </div>
                <div className="text-xs text-gray-400 space-y-1">
                  <div>
                    Last success:{' '}
                    <span className="text-gray-200">
                      {health.last_health_success_at
                        ? formatDateTimeForUser(health.last_health_success_at)
                        : '—'}
                    </span>
                  </div>
                  {health.next_refresh_retry_at && (
                    <div>
                      Next retry:{' '}
                      <span className="text-amber-200">
                        {formatDateTimeForUser(health.next_refresh_retry_at)}
                      </span>
                    </div>
                  )}
                  {reason && (
                    <div>
                      Reason: <span className="text-gray-200">{reason}</span>
                    </div>
                  )}
                </div>
                <div className="flex flex-wrap gap-2">
                  {canPerformHealthAction(health, 'test') && (
                    <button
                      type="button"
                      className="px-2.5 py-1 rounded-md text-xs border border-[#383838]"
                      onClick={() => {
                        setTestingStatus(status);
                        setTimeout(() => setTestingStatus(null), 1200);
                      }}
                    >
                      {testing ? 'Testing…' : 'Test'}
                    </button>
                  )}
                  {canPerformHealthAction(health, 'pause') && (
                    <button type="button" className="px-2.5 py-1 rounded-md text-xs border border-amber-500/40 text-amber-200">
                      Pause
                    </button>
                  )}
                  {canPerformHealthAction(health, 'resume') && (
                    <button type="button" className="px-2.5 py-1 rounded-md text-xs border border-emerald-500/40 text-emerald-200">
                      Resume
                    </button>
                  )}
                  {!health.allowed_actions?.length && (
                    <span className="text-xs text-gray-500">No manage actions (read-only)</span>
                  )}
                </div>
              </div>
              <ChartStaleBanner health={health} />
              <div className="p-4 text-xs text-gray-500 border-t border-white/5">
                Chart placeholder — last successful data stays visible when stale.
              </div>
            </div>
          );
        })}

        {/* Explicit Testing chip state */}
        <div className="rounded-xl border border-white/10 bg-[#1B1C21] p-4" data-preview-status="testing">
          <div className="flex items-center justify-between gap-2 mb-3">
            <span className="text-sm font-medium">Testing (FE local)</span>
            <ConnectionHealthStatusChip status="healthy" testing />
          </div>
          <p className="text-xs text-gray-400">
            Actions disabled while POST …/test or …/resume is in flight.
          </p>
        </div>

        {/* Read-only: allowed_actions empty */}
        <div className="rounded-xl border border-white/10 bg-[#1B1C21] p-4" data-preview-status="read-only">
          <div className="flex items-center justify-between gap-2 mb-3">
            <span className="text-sm font-medium">Read-only user</span>
            <ConnectionHealthStatusChip status="degraded" />
          </div>
          <p className="text-xs text-gray-400 mb-2">
            Status visible; Test / Pause / Resume hidden when allowed_actions is [].
          </p>
          <span className="text-xs text-gray-500">No manage actions (read-only)</span>
        </div>
      </div>
    </div>
  );
};

export default ConnectionHealthStatesPreview;
