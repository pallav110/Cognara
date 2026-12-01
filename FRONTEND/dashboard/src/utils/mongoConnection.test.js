import { describe, expect, it } from 'vitest';
import {
  formatPipelinePreview,
  isMongoConnectionType,
  isMongoUri,
  parseMongoPortFromHost,
  queryPanelLabel,
  resolveMongoConnectionPort,
} from './mongoConnection';
import {
  METAKB_USER_STATES,
  isStructureChatReady,
  resolveMetaKBUserState,
} from './metakbStatus';

describe('mongoConnection', () => {
  it('parses port from mongodb URI host', () => {
    expect(parseMongoPortFromHost('mongodb://localhost:27017/mydb')).toBe('27017');
    expect(parseMongoPortFromHost('mongodb+srv://cluster.example.net/mydb')).toBe(null);
  });

  it('resolveMongoConnectionPort avoids SQL default 5432 on Mongo rows', () => {
    expect(resolveMongoConnectionPort({ type: 'mongodb', port: 5432, host: 'db.internal' })).toBe('27017');
    expect(resolveMongoConnectionPort({
      type: 'mongodb',
      port: 5432,
      host: 'mongodb://db.internal:27018/app',
    })).toBe('27018');
  });
  it('detects mongo types and URIs', () => {
    expect(isMongoConnectionType('mongodb')).toBe(true);
    expect(isMongoConnectionType('mongo')).toBe(true);
    expect(isMongoConnectionType('postgresql')).toBe(false);
    expect(isMongoUri('mongodb://localhost:27017')).toBe(true);
    expect(isMongoUri('mongodb+srv://cluster.example')).toBe(true);
    expect(isMongoUri('127.0.0.1')).toBe(false);
  });

  it('pretty-prints pipeline JSON and labels panels', () => {
    expect(formatPipelinePreview('[{"$match":{"a":1}}]')).toContain('$match');
    expect(formatPipelinePreview('not-json')).toBe('not-json');
    expect(queryPanelLabel('mongodb')).toBe('Pipeline');
    expect(queryPanelLabel('mysql')).toBe('SQL');
  });
});

describe('metakbStatus — governed KB + JEV Luna readiness', () => {
  // ── isStructureChatReady ─────────────────────────────────────────────
  describe('isStructureChatReady', () => {
    it('returns true when governed_kb_ready is set', () => {
      expect(isStructureChatReady({ governed_kb_ready: true, jev_structure_ready: false })).toBe(true);
    });

    it('returns true when jev_structure_ready is set', () => {
      expect(isStructureChatReady({ governed_kb_ready: false, jev_structure_ready: true })).toBe(true);
    });

    it('returns true when both are set', () => {
      expect(isStructureChatReady({ governed_kb_ready: true, jev_structure_ready: true })).toBe(true);
    });

    it('returns false when neither is set', () => {
      expect(isStructureChatReady({ governed_kb_ready: false, jev_structure_ready: false })).toBe(false);
    });

    it('returns false for null/undefined', () => {
      expect(isStructureChatReady(null)).toBe(false);
      expect(isStructureChatReady(undefined)).toBe(false);
    });
  });

  // ── resolveMetaKBUserState — READY ───────────────────────────────────
  describe('resolveMetaKBUserState — READY', () => {
    it('is READY when governed_kb_ready is true', () => {
      expect(
        resolveMetaKBUserState({
          enabled: true,
          supported: true,
          governed_kb_ready: true,
          jev_structure_ready: false,
        })
      ).toBe(METAKB_USER_STATES.READY);
    });

    it('is READY when jev_structure_ready is true', () => {
      expect(
        resolveMetaKBUserState({
          enabled: true,
          supported: true,
          governed_kb_ready: false,
          jev_structure_ready: true,
        })
      ).toBe(METAKB_USER_STATES.READY);
    });

    it('is READY when both governed_kb_ready and jev_structure_ready are true', () => {
      expect(
        resolveMetaKBUserState({
          enabled: true,
          supported: true,
          governed_kb_ready: true,
          jev_structure_ready: true,
        })
      ).toBe(METAKB_USER_STATES.READY);
    });

    it('does NOT use initial_sync_status for readiness', () => {
      // initial_sync_status=complete without governed_kb_ready / jev_structure_ready → not READY
      expect(
        resolveMetaKBUserState({
          enabled: true,
          supported: true,
          initial_sync_status: 'complete',
          completed_generation: 1,
          governed_kb_ready: false,
          jev_structure_ready: false,
        })
      ).not.toBe(METAKB_USER_STATES.READY);
    });
  });

  // ── resolveMetaKBUserState — SYNCING ─────────────────────────────────
  describe('resolveMetaKBUserState — SYNCING', () => {
    const syncingStatuses = ['compiling', 'pending', 'running', 'queued'];

    syncingStatuses.forEach((jevStatus) => {
      it(`is SYNCING when jev_snapshot_status="${jevStatus}"`, () => {
        expect(
          resolveMetaKBUserState({
            enabled: true,
            supported: true,
            governed_kb_ready: false,
            jev_structure_ready: false,
            jev_snapshot_status: jevStatus,
          })
        ).toBe(METAKB_USER_STATES.SYNCING);
      });
    });
  });

  // ── resolveMetaKBUserState — FAILED ──────────────────────────────────
  describe('resolveMetaKBUserState — FAILED', () => {
    it('is FAILED when jev_snapshot_status="failed"', () => {
      expect(
        resolveMetaKBUserState({
          enabled: true,
          supported: true,
          governed_kb_ready: false,
          jev_structure_ready: false,
          jev_snapshot_status: 'failed',
        })
      ).toBe(METAKB_USER_STATES.FAILED);
    });

    it('does NOT mark FAILED from MetaKB catalog fields (initial_sync_status=aborted)', () => {
      // MetaKB aborted alone must not surface as FAILED; JEV controls failure state
      const state = resolveMetaKBUserState({
        enabled: true,
        supported: true,
        governed_kb_ready: false,
        jev_structure_ready: false,
        initial_sync_status: 'aborted',
        safe_error_message: 'boom',
        jev_snapshot_status: 'ready', // JEV is fine
      });
      expect(state).not.toBe(METAKB_USER_STATES.FAILED);
    });
  });

  // ── resolveMetaKBUserState — guard states ────────────────────────────
  describe('resolveMetaKBUserState — guard states', () => {
    it('is LOADING for null', () => {
      expect(resolveMetaKBUserState(null)).toBe(METAKB_USER_STATES.LOADING);
    });

    it('is DISABLED when enabled=false', () => {
      expect(resolveMetaKBUserState({ enabled: false })).toBe(METAKB_USER_STATES.DISABLED);
    });

    it('is UNSUPPORTED when supported=false', () => {
      expect(resolveMetaKBUserState({ supported: false })).toBe(METAKB_USER_STATES.UNSUPPORTED);
    });

    it('is IDLE when neither ready nor actively compiling', () => {
      expect(
        resolveMetaKBUserState({
          enabled: true,
          supported: true,
          governed_kb_ready: false,
          jev_structure_ready: false,
          jev_snapshot_status: 'idle',
        })
      ).toBe(METAKB_USER_STATES.IDLE);
    });
  });
});
