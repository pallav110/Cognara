/**
 * Contract tests locked to connection health types (handoff §4 / §7 / §8).
 * Run: npm run test:contract
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  CONNECTION_HEALTH_MOCKS,
  CONNECTION_HEALTH_STATUSES,
  HEALTH_STATUS_LABELS,
  PAUSED_REASON_SAFE_FALLBACK,
  canPerformHealthAction,
  getHealthStatusLabel,
  getHealthTestToast,
  getSafePausedReason,
  getStaleBannerMessage,
  isStaleHealthStatus,
  normalizeConnectionHealth,
} from './connectionHealth.js';

describe('connection health contract', () => {
  it('covers all five API statuses', () => {
    assert.deepEqual(CONNECTION_HEALTH_STATUSES, [
      'unknown',
      'healthy',
      'degraded',
      'auto_paused',
      'manual_paused',
    ]);
    for (const status of CONNECTION_HEALTH_STATUSES) {
      assert.ok(CONNECTION_HEALTH_MOCKS[status], `missing mock for ${status}`);
      assert.equal(CONNECTION_HEALTH_MOCKS[status].health_status, status);
      assert.ok(HEALTH_STATUS_LABELS[status], `missing label for ${status}`);
    }
  });

  it('maps health_status to UI labels', () => {
    assert.equal(getHealthStatusLabel('healthy'), 'Connected');
    assert.equal(getHealthStatusLabel('degraded'), 'Degraded');
    assert.equal(getHealthStatusLabel('auto_paused'), 'Auto-paused');
    assert.equal(getHealthStatusLabel('manual_paused'), 'Manually paused');
    assert.equal(getHealthStatusLabel('unknown'), 'Disconnected / Unknown');
    assert.equal(getHealthStatusLabel('testing'), 'Testing');
  });

  it('prefers paused_reason_safe and never requires raw code for UX', () => {
    const degraded = CONNECTION_HEALTH_MOCKS.degraded;
    assert.equal(getSafePausedReason(degraded), 'Source unavailable');
    assert.equal(
      getSafePausedReason({
        paused_reason_safe: null,
        paused_reason_code: 'AUTH_FAILED',
      }),
      'Credentials rejected',
    );
    for (const [code, msg] of Object.entries(PAUSED_REASON_SAFE_FALLBACK)) {
      assert.equal(typeof code, 'string');
      assert.equal(typeof msg, 'string');
      assert.ok(!/password|user@|:\d{2,5}|stack/i.test(msg));
    }
  });

  it('gates actions from allowed_actions only', () => {
    const healthy = CONNECTION_HEALTH_MOCKS.healthy;
    assert.equal(canPerformHealthAction(healthy, 'test'), true);
    assert.equal(canPerformHealthAction(healthy, 'pause'), true);
    assert.equal(canPerformHealthAction(healthy, 'resume'), false);

    const paused = CONNECTION_HEALTH_MOCKS.auto_paused;
    assert.equal(canPerformHealthAction(paused, 'resume'), true);
    assert.equal(canPerformHealthAction(paused, 'pause'), false);

    const readOnly = { ...healthy, allowed_actions: [] };
    assert.equal(canPerformHealthAction(readOnly, 'test'), false);
    assert.equal(canPerformHealthAction(readOnly, 'pause'), false);
    assert.equal(canPerformHealthAction(readOnly, 'resume'), false);
  });

  it('marks degraded/paused as stale for chart banner', () => {
    assert.equal(isStaleHealthStatus('healthy'), false);
    assert.equal(isStaleHealthStatus('unknown'), false);
    assert.equal(isStaleHealthStatus('degraded'), true);
    assert.equal(isStaleHealthStatus('auto_paused'), true);
    assert.equal(isStaleHealthStatus('manual_paused'), true);
  });

  it('builds safe banner copy with next retry for degraded', () => {
    const formatTime = (ts) => (ts ? `FMT(${ts})` : '');
    const degradedMsg = getStaleBannerMessage(CONNECTION_HEALTH_MOCKS.degraded, formatTime);
    assert.match(degradedMsg, /Source degraded/);
    assert.match(degradedMsg, /last successful data/);
    assert.match(degradedMsg, /FMT\(2026-08-03T12:10:00\)/);

    const autoMsg = getStaleBannerMessage(CONNECTION_HEALTH_MOCKS.auto_paused, formatTime);
    assert.match(autoMsg, /auto-paused/i);
    assert.match(autoMsg, /Credentials rejected/);
    assert.doesNotMatch(autoMsg, /AUTH_FAILED/);

    const manualMsg = getStaleBannerMessage(CONNECTION_HEALTH_MOCKS.manual_paused, formatTime);
    assert.match(manualMsg, /Refresh paused/);
    assert.equal(getStaleBannerMessage(CONNECTION_HEALTH_MOCKS.healthy, formatTime), null);
  });

  it('normalizes API payloads defensively', () => {
    const normalized = normalizeConnectionHealth({
      connection_id: '42',
      company_code: 'ACME',
      health_status: 'degraded',
      is_connected: 0,
      last_health_checked_at: '2026-08-03T10:15:00',
      last_health_success_at: '2026-08-03T09:00:00',
      consecutive_refresh_failures: '1',
      next_refresh_retry_at: '2026-08-03T10:20:00',
      paused_reason_code: 'HOST_UNREACHABLE',
      paused_reason_safe: 'Source unavailable',
      allowed_actions: ['test', 'pause', 'resume', 'hack'],
      health_version: '3',
    });
    assert.equal(normalized.connection_id, 42);
    assert.equal(normalized.is_connected, false);
    assert.deepEqual(normalized.allowed_actions, ['test', 'pause', 'resume']);
    assert.equal(normalized.health_version, 3);
    assert.equal(normalizeConnectionHealth(null), null);
  });

  it('never claims a paused source is healthy after a test', () => {
    const paused = getHealthTestToast({
      success: true,
      message: 'Connection healthy',
      health: CONNECTION_HEALTH_MOCKS.manual_paused,
    });
    assert.equal(paused.type, 'info');
    assert.equal(
      paused.message,
      'Source reachable, refresh paused: Refresh paused by administrator',
    );

    const healthy = getHealthTestToast({
      success: true,
      health: CONNECTION_HEALTH_MOCKS.healthy,
    });
    assert.deepEqual(healthy, { type: 'success', message: 'Connection healthy' });

    const failed = getHealthTestToast({ success: false, health: CONNECTION_HEALTH_MOCKS.auto_paused });
    assert.equal(failed.type, 'error');
    assert.equal(failed.message, 'Health test failed: Credentials rejected');
  });

  it('always produces toast copy, even for empty payloads', () => {
    for (const result of [null, undefined, {}, { success: true }, { success: true, health: {} }]) {
      const toast = getHealthTestToast(result);
      assert.ok(toast.message.trim().length > 0, `blank message for ${JSON.stringify(result)}`);
      assert.ok(['success', 'error', 'info'].includes(toast.type));
    }
  });

  it('mocks match frozen response field set', () => {
    const required = [
      'connection_id',
      'company_code',
      'health_status',
      'is_connected',
      'last_health_checked_at',
      'last_health_success_at',
      'consecutive_refresh_failures',
      'next_refresh_retry_at',
      'paused_reason_code',
      'paused_reason_safe',
      'allowed_actions',
      'health_version',
    ];
    for (const status of CONNECTION_HEALTH_STATUSES) {
      const mock = CONNECTION_HEALTH_MOCKS[status];
      for (const key of required) {
        assert.ok(key in mock, `${status} missing ${key}`);
      }
    }
  });
});
