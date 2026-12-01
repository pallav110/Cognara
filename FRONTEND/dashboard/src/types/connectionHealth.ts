/** Frozen FE contract for connection source health / chart refresh circuit breaker. */

export type ConnectionHealthStatus =
  | 'unknown'
  | 'healthy'
  | 'degraded'
  | 'auto_paused'
  | 'manual_paused';

export type HealthAction = 'test' | 'pause' | 'resume';

export type PausedReasonCode =
  | 'AUTH_FAILED'
  | 'HOST_UNREACHABLE'
  | 'NETWORK_TIMEOUT'
  | 'PROXY_UNAVAILABLE'
  | 'CONNECTION_LOST'
  | 'POOL_UNAVAILABLE'
  | 'MANUAL_PAUSE'
  | 'UNKNOWN_CONNECTION';

export interface ConnectionHealth {
  connection_id: number;
  company_code: string | null;
  health_status: ConnectionHealthStatus;
  is_connected: boolean;
  last_health_checked_at: string | null;
  last_health_success_at: string | null;
  consecutive_refresh_failures: number;
  next_refresh_retry_at: string | null;
  paused_reason_code: PausedReasonCode | string | null;
  paused_reason_safe: string | null;
  allowed_actions: HealthAction[];
  health_version: number;
}

export interface ConnectionHealthTestResult {
  success: boolean;
  message: string;
  health: ConnectionHealth;
}
