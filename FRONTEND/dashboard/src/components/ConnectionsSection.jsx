import React, { useState, useEffect, useMemo, useRef, useCallback } from 'react';
import { Plus, Database, Trash2, Edit, RefreshCw, Wifi, WifiOff, Activity, X, Store, Brain, CheckCircle2, AlertCircle, Search, ChevronDown, MoreHorizontal, Share2, Lock, FileText } from 'lucide-react';
import { 
  useGetConnectionsQuery, 
  useGetSharedConnectionsQuery,
  useDeleteConnectionMutation,
  useGetConnectionStatusQuery,
  useEstablishConnectionsMutation,
  useRefreshConnectionSchemaMutation,
} from '../store/api/connectionsApi';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { useAuth } from '../contexts/AuthContext';
import { useNavigate } from 'react-router-dom';
import { startGovernedKbRun, WORKFLOW_STATES, isActiveRunState, classifyKbError, isMetadataMissingError, readKbFailureErrorMessage, TRAINING_FOCUS_CONNECTION_KEY, isDdlUpdateMode, resolveWorkflowActivityLabel } from '../utils/kbPipelineApi';
import { showToast } from '../utils/toastUtils';
import { isShopifyConnection, getShopDomainFromConnection, normalizeShopIdentifier } from '../utils/shopifyConnectionHelpers';
import { getShopifyAirbyteConnection } from '../utils/shopifyAirbyteStorage';
import GenerateDefaultDashboardButton from './GenerateDefaultDashboardButton';
import ConnectionPermissionsModal from './ConnectionPermissionsModal';
import {
  canEditConnectionCredentials,
  canManageConnectionSharing,
  isReadOnlyConnection,
} from '../utils/connectionPermissions';
import { useConnectionHealthMap } from '../hooks/useConnectionHealthMap';
import ConnectionHealthStatusChip from './connectionHealth/ConnectionHealthStatusChip';
import ConnectionPreflightPanel from './connectionPreflight/ConnectionPreflightPanel';
import MetaKBSyncPanel from './metakb/MetaKBSyncPanel';
import {
  isPreflightSupportedKind,
  isReadyKbPreflight,
  parsePreflightRequiredConflict,
  resolvePreflightConnectionKind,
} from '../utils/kbPreflight';
import PostgresIcon from '../assets/connections/postgresql.svg';
import ExcelIcon from '../assets/connections/excel.svg';
import {
  getDocumentIngestStatus,
  isDocumentConnection,
  isDocumentIngestActive,
  isDocumentIngestComplete,
  isDocumentIngestFailed,
  retryDocumentIngest,
} from '../utils/documentIntelligenceApi';
import DocumentIngestActivity from './DocumentIngestActivity';
import DocumentPdfViewer from './DocumentPdfViewer';
import { EMPTY_ARRAY } from '../utils/emptyArray';
const ACTIVE_SYNC_STATUSES = new Set(['running', 'pending', 'in_progress', 'queued']);
const TERMINAL_SYNC_STATUSES = new Set(['succeeded', 'success', 'failed', 'cancelled', 'error', 'stopped', 'completed']);

const KB_STORAGE_KEY = '_kb_statuses';

const loadKbStatuses = () => {
  try { return JSON.parse(localStorage.getItem(KB_STORAGE_KEY) || '{}'); } catch { return {}; }
};

const ConnectionsSection = ({ onNewConnection, onConnectionSelect, onEditConnection, activeConnectionId }) => {
  const { user } = useAuth();
  const navigate = useNavigate();

  const isAdminUser = useMemo(() => {
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    return roles.some((r) => ['admin', 'superadmin'].includes(String(r || '').trim().toLowerCase()));
  }, [user]);

  const [connectionStatuses, setConnectionStatuses] = useState({});
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [deleteModalOpen, setDeleteModalOpen] = useState(false);
  const [connectionToDelete, setConnectionToDelete] = useState(null);
  const [notification, setNotification] = useState(null);
  const [shopifyInstallations, setShopifyInstallations] = useState([]);
  const [shopifyLoading, setShopifyLoading] = useState(true);
  const [shopifyError, setShopifyError] = useState(null);

  // Search / filter state
  const [searchQuery, setSearchQuery] = useState('');
  const [typeFilter, setTypeFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [typeDropdownOpen, setTypeDropdownOpen] = useState(false);
  const [statusDropdownOpen, setStatusDropdownOpen] = useState(false);
  const [listTab, setListTab] = useState('all');
  const [visibilityFilter, setVisibilityFilter] = useState('');
  const [permissionsModalConnection, setPermissionsModalConnection] = useState(null);

  const isAllTab = listTab === 'all';
  const {
    data: allConnections = EMPTY_ARRAY,
    isLoading: loadingAll,
    error: errorAll,
    refetch: refetchAll
  } = useGetConnectionsQuery(undefined, { skip: !isAllTab });

  const {
    data: sharedConnections = EMPTY_ARRAY,
    isLoading: loadingShared,
    error: errorShared,
    refetch: refetchShared,
  } = useGetSharedConnectionsQuery(undefined, { skip: isAllTab });

  // `EMPTY_ARRAY` and not an inline `= []`: an inline default creates a
  // brand-new array on every render while the query is skipped and its
  // `data` is `undefined`. `connections` then got a new identity on every
  // render, so the effects that depend on `[connections]` re-ran on every
  // render, each setting state, which rendered again -- React's "Maximum
  // update depth exceeded". The list was empty for 110 of 130 renders, so
  // the churn was invisible in the data.
  //
  // See utils/emptyArray.js.
  const connections = isAllTab ? allConnections : sharedConnections;
  const loading = isAllTab ? loadingAll : loadingShared;
  const error = isAllTab ? errorAll : errorShared;
  const refetch = isAllTab ? refetchAll : refetchShared;
  const [docIngestById, setDocIngestById] = useState({});
  const [retryingDocId, setRetryingDocId] = useState(null);

  // Seed ingest status from each document connection's own DB fields so progress
  // survives navigating away and back instead of showing a blank card until the
  // next poll lands. Live polling overwrites these with full status (incl. pages).
  useEffect(() => {
    const seed = {};
    for (const c of (connections || [])) {
      if (
        isDocumentConnection(c)
        && (c.ingest_status || c.ingest_percent != null || c.ingest_step || c.chunk_count != null)
      ) {
        seed[c.id] = {
          connection_id: c.id,
          filename: c.connectionName,
          status: c.ingest_status,
          percent: c.ingest_percent,
          step: c.ingest_step,
          error: c.error,
          chunk_count: c.chunk_count,
          pages_count: null,
          completed_pages: null,
          created_at: null,
          updated_at: null,
          step_started_at: null,
          elapsed_seconds: null,
          stall_seconds: null,
          files: [],
        };
      }
    }
    setDocIngestById(seed);
  }, [connections]);

  useEffect(() => {
    const docs = (connections || []).filter(isDocumentConnection);
    if (docs.length === 0) return undefined;
    const activeDocs = docs.filter((c) => isDocumentIngestActive(c));
    let cancelled = false;
    const load = async (targets, { refetchOnTerminal = false } = {}) => {
      await Promise.all(targets.map(async (c) => {
        try {
          const status = await getDocumentIngestStatus(c.id);
          if (cancelled) return;
          setDocIngestById((prev) => ({ ...prev, [c.id]: status }));
          if (refetchOnTerminal && (status.status === 'completed' || status.status === 'failed')) {
            refetch();
          }
        } catch {
          // keep list fields
        }
      }));
    };
    load(docs);
    if (activeDocs.length === 0) {
      return () => { cancelled = true; };
    }
    const timer = setInterval(() => load(activeDocs, { refetchOnTerminal: true }), 1500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [connections, refetch]);

  const sortedConnections = useMemo(() => {
    return connections.filter(
      (conn) => !isShopifyConnection(conn) && String(conn?.type || '').toLowerCase() !== 'group'
    );
  }, [connections]);

  const filteredConnections = useMemo(() => {
    return sortedConnections.filter((conn) => {
      const matchesSearch = !searchQuery || conn.connectionName?.toLowerCase().includes(searchQuery.toLowerCase());
      const matchesType = !typeFilter || conn.type?.toLowerCase() === typeFilter.toLowerCase();
      const isConnected = conn.isConnected === 1 || connectionStatuses[conn.id] === 'connected';
      const isActive = activeConnectionId === conn.id;
      const statusLabel = isActive ? 'active' : isConnected ? 'connected' : 'not connected';
      const matchesStatus = !statusFilter || statusLabel === statusFilter;
      const matchesVisibility = !visibilityFilter || conn.visibility === visibilityFilter;
      return matchesSearch && matchesType && matchesStatus && matchesVisibility;
    });
  }, [sortedConnections, searchQuery, typeFilter, statusFilter, visibilityFilter, connectionStatuses, activeConnectionId]);

  const visibleConnectionIds = useMemo(
    () => filteredConnections.map((c) => c.id),
    [filteredConnections],
  );
  const { healthByConnectionId, refetchOne: refetchConnectionHealth } = useConnectionHealthMap(visibleConnectionIds);

  const connectionTypes = useMemo(() => {
    return [...new Set(sortedConnections.map(c => c.type).filter(Boolean))];
  }, [sortedConnections]);

  const [deleteConnection] = useDeleteConnectionMutation();
  const [establishConnections] = useEstablishConnectionsMutation();
  const [refreshConnectionSchema] = useRefreshConnectionSchemaMutation();
  const [refreshingConnectionId, setRefreshingConnectionId] = useState(null);
  const [preflightReadyByConnId, setPreflightReadyByConnId] = useState({});
  const [preflightRefreshKeyByConnId, setPreflightRefreshKeyByConnId] = useState({});

  // ── KB Pipeline state (governed POST /kb/runs) ───────────────────────────────
  const [kbStatuses, setKbStatuses] = useState(loadKbStatuses);
  const kbStopRefs = useRef({});
  const kbStatusesRef = useRef(kbStatuses);
  kbStatusesRef.current = kbStatuses;

  const updateKbStatus = useCallback((connectionId, patch) => {
    setKbStatuses((prev) => {
      const next = {
        ...prev,
        [connectionId]: { status: 'idle', step: 0, totalSteps: 19, label: '', error: null, ...(prev[connectionId] || {}), ...patch },
      };
      try { localStorage.setItem(KB_STORAGE_KEY, JSON.stringify(next)); } catch { /* ignore */ }
      return next;
    });
  }, []);

  const handleBuildKb = useCallback(async (connection) => {
    const connId = connection.id;
    const current = kbStatusesRef.current[connId];
    if (current?.status === 'running' || current?.status === 'needs_clarification'
      || current?.status === 'final_review' || current?.starting) {
      return;
    }

    kbStopRefs.current[connId]?.();

    updateKbStatus(connId, {
      status: 'idle',
      starting: true,
      step: 0,
      totalSteps: 19,
      label: 'Verifying connection…',
      error: null,
      run_id: null,
      workflow_state: null,
      setup_phase: 'preflight',
    });

    const { stop, runId } = await startGovernedKbRun(connId, {
      onSetupStatus: ({ phase, message, profile }) => {
        if (profile) {
          setPreflightReadyByConnId((prev) => ({
            ...prev,
            [connId]: isReadyKbPreflight(profile),
          }));
        }
        updateKbStatus(connId, {
          status: 'idle',
          starting: true,
          label: message || (phase === 'queueing'
            ? 'Creating run…'
            : 'Verifying connection…'),
          setup_phase: phase,
          error: null,
        });
      },
      onProgress: (data) => {
        const isGate = data.workflow_state === WORKFLOW_STATES.JOIN_CLARIFICATION
          || data.workflow_state === WORKFLOW_STATES.SEMANTIC_CLARIFICATION;
        const isFinal = data.workflow_state === WORKFLOW_STATES.FINAL_REVIEW;
        const vectorPending = Boolean(data.vector_still_pending)
          && data.workflow_state === WORKFLOW_STATES.COMPLETED;
        const schemaImpact = isDdlUpdateMode(data.mode);
        const patch = {
          status: isFinal
            ? 'final_review'
            : (isGate ? 'needs_clarification' : 'running'),
          starting: false,
          step: data.step ?? data.current_round ?? 0,
          totalSteps: data.total_steps ?? 19,
          label: vectorPending
            ? (data.status_message || data.label || 'KB live — indexing search…')
            : (data.label
              || (isFinal
                ? (schemaImpact
                  ? 'Review updated knowledge — open Training'
                  : 'Final review — open Training to publish')
                : isGate
                  ? `${data.workflow_state === WORKFLOW_STATES.SEMANTIC_CLARIFICATION ? 'Semantic' : 'Join'} clarification — open Training`
                  : (resolveWorkflowActivityLabel(
                    data.workflow_state,
                    data.mode,
                    data.status_message,
                  ) || (schemaImpact ? 'Revalidating affected knowledge…' : 'Building…')))),
          percent: data.progress_percent ?? data.percent,
          run_id: data.run_id || runId,
          workflow_state: data.workflow_state,
          setup_phase: null,
          error: null,
        };
        if (data.mode != null) patch.mode = data.mode;
        updateKbStatus(connId, patch);
      },
      onGate1: ({ run_id }) => {
        updateKbStatus(connId, {
          status: 'needs_clarification',
          starting: false,
          label: 'Join clarification needed — open Training',
          run_id,
          workflow_state: WORKFLOW_STATES.JOIN_CLARIFICATION,
          setup_phase: null,
        });
      },
      onGate2: ({ run_id }) => {
        updateKbStatus(connId, {
          status: 'needs_clarification',
          starting: false,
          label: 'Semantic clarification needed — open Training',
          run_id,
          workflow_state: WORKFLOW_STATES.SEMANTIC_CLARIFICATION,
          setup_phase: null,
        });
      },
      onFinalReview: (data) => {
        const schemaImpact = isDdlUpdateMode(
          data?.mode || kbStatusesRef.current[connId]?.mode,
        );
        updateKbStatus(connId, {
          status: 'final_review',
          starting: false,
          label: schemaImpact
            ? 'Review updated knowledge — open Training'
            : 'Final review — open Training to publish',
          run_id: data?.run_id || runId,
          workflow_state: WORKFLOW_STATES.FINAL_REVIEW,
          setup_phase: null,
        });
      },
      onComplete: (data) => {
        if (data?.workflow_state === WORKFLOW_STATES.FINAL_REVIEW) {
          updateKbStatus(connId, {
            status: 'final_review',
            starting: false,
            label: 'Final review — open Training to publish',
            workflow_state: WORKFLOW_STATES.FINAL_REVIEW,
            run_id: data?.run_id || runId,
            setup_phase: null,
          });
          return;
        }
        // Post-publish vector still running — SSE should keep sending onProgress;
        // if complete fired early without is_terminal, show indexing label.
        if ((data?.vector_still_pending && !data?.is_terminal)
          || (data?.knowledge_published && !data?.search_ready)) {
          updateKbStatus(connId, {
            status: 'running',
            starting: false,
            label: data?.status_message || 'Knowledge published — indexing search…',
            workflow_state: data?.workflow_state || WORKFLOW_STATES.COMPLETED,
            run_id: data?.run_id || runId,
            knowledge_published: Boolean(data?.knowledge_published),
            search_ready: Boolean(data?.search_ready),
            setup_phase: null,
          });
          return;
        }
        const warnings = Boolean(data?.has_warnings);
        const bothReady = Boolean(data?.knowledge_published) && Boolean(data?.search_ready);
        updateKbStatus(connId, {
          status: 'done',
          starting: false,
          label: bothReady
            ? (warnings
              ? (data?.status_message || 'Knowledge and search ready (warnings)')
              : (data?.status_message || 'Knowledge and search ready'))
            : (data?.status_message || 'Knowledge published'),
          workflow_state: data?.workflow_state || WORKFLOW_STATES.COMPLETED,
          has_warnings: warnings,
          knowledge_published: Boolean(data?.knowledge_published),
          search_ready: Boolean(data?.search_ready),
          run_id: data?.run_id || runId,
          setup_phase: null,
        });
      },
      onError: (err) => {
        if (err?.preflightBlocked) {
          if (err.profile) {
            setPreflightReadyByConnId((prev) => ({
              ...prev,
              [connId]: isReadyKbPreflight(err.profile),
            }));
          } else {
            setPreflightReadyByConnId((prev) => ({ ...prev, [connId]: false }));
            setPreflightRefreshKeyByConnId((prev) => ({
              ...prev,
              [connId]: (prev[connId] || 0) + 1,
            }));
          }
          updateKbStatus(connId, {
            status: 'idle',
            starting: false,
            label: err.title || 'Verification required',
            error: err.message
              || err.blocking_reason
              || 'Verify this connection before starting knowledge setup.',
            workflow_state: null,
            setup_phase: 'blocked',
          });
          showToast(
            'GENERIC_ERROR',
            err.message || 'Verify this connection before starting knowledge setup.',
          );
          return;
        }
        const preflightConflict = parsePreflightRequiredConflict(err);
        if (preflightConflict) {
          setPreflightReadyByConnId((prev) => ({ ...prev, [connId]: false }));
          setPreflightRefreshKeyByConnId((prev) => ({
            ...prev,
            [connId]: (prev[connId] || 0) + 1,
          }));
          updateKbStatus(connId, {
            status: 'idle',
            starting: false,
            label: 'Verification required',
            error: preflightConflict.message
              || 'Verify this connection before starting knowledge setup.',
            workflow_state: null,
            setup_phase: 'blocked',
          });
          showToast(
            'GENERIC_ERROR',
            preflightConflict.message
              || 'Verify this connection before starting knowledge setup.',
          );
          return;
        }
        const classified = classifyKbError(err, err?.status);
        if (classified?.kind === 'maven_off_hours') {
          updateKbStatus(connId, {
            status: 'idle',
            starting: false,
            label: classified.title || 'Source access restricted by schedule',
            error: classified.message,
            workflow_state: null,
            setup_phase: null,
          });
          showToast('GENERIC_ERROR', classified.message);
          return;
        }
        if (isMetadataMissingError(classified)) {
          updateKbStatus(connId, {
            status: 'error',
            starting: false,
            label: '',
            error: classified.message,
            workflow_state: WORKFLOW_STATES.FAILED,
            metadata_missing: true,
            setup_phase: null,
          });
          try {
            localStorage.setItem(TRAINING_FOCUS_CONNECTION_KEY, String(connId));
          } catch { /* ignore */ }
          showToast('GENERIC_ERROR', classified.message);
          // Send user to connection/table inspection; retry KB after metadata discovered
          if (typeof onEditConnection === 'function') {
            onEditConnection({ id: connId });
          } else {
            navigate(`/new-connection/${connId}`);
          }
          return;
        }
        const expired = err?.status?.workflow_state === WORKFLOW_STATES.EXPIRED
          || /expired/i.test(err?.message || '')
          || classified?.kind === 'expired';
        const english = readKbFailureErrorMessage(err?.status?.failure)
          || classified?.message
          || err?.message
          || (expired ? 'Pipeline expired — start a new run' : 'Pipeline failed');
        updateKbStatus(connId, {
          status: 'error',
          starting: false,
          label: classified?.title || '',
          error: english,
          workflow_state: expired ? WORKFLOW_STATES.EXPIRED : WORKFLOW_STATES.FAILED,
          setup_phase: null,
        });
        showToast('GENERIC_ERROR', english);
      },
    }, { connectionType: connection.type, force_full_rebuild: true });

    kbStopRefs.current[connId] = stop;
    if (runId) {
      updateKbStatus(connId, { run_id: runId, starting: false, setup_phase: null });
    }
  }, [updateKbStatus, navigate, onEditConnection, refetchConnectionHealth]);

  // Abort all in-flight KB polls on unmount
  useEffect(() => {
    return () => { Object.values(kbStopRefs.current).forEach((stop) => stop?.()); };
  }, []);
  // ─────────────────────────────────────────────────────────────────────────────

  const [syncingInstallationId, setSyncingInstallationId] = useState(null);
  // Track which installations are being polled for sync status
  const [pollingInstallations, setPollingInstallations] = useState(new Set());
  // Track sync status for each installation
  const [syncStatuses, setSyncStatuses] = useState({});
  // Track visual sync progress for each installation (for progress bar)
  const [syncProgress, setSyncProgress] = useState({});
  const checkedInstallationsRef = useRef(new Set());

  // Find connection for a Shopify installation
  const findConnectionForShop = (shopDomain) => {
    if (!shopDomain) return null;
    const targetDomain = normalizeShopIdentifier(shopDomain);
    if (!targetDomain) return null;

    const targetShort = targetDomain.replace('.myshopify.com', '');
    const shopifyConnections = connections.filter((conn) => isShopifyConnection(conn));
    try {
      console.log('[ShopifyMatch] evaluating', {
        shopDomain,
        targetDomain,
        totalConnections: connections.length,
        shopifyConnections: shopifyConnections.length,
        firstConnection: connections[0],
      });
    } catch (_) {}
    if (shopifyConnections.length === 0) return null;

    const matchers = [
      (conn) => {
        const domain = getShopDomainFromConnection(conn);
        return domain && domain === targetDomain;
      },
      (conn) => {
        const nameValue = conn.connectionName?.replace(/^Shopify\s*-\s*/, '') || '';
        return normalizeShopIdentifier(nameValue) === targetDomain;
      },
      (conn) => normalizeShopIdentifier(conn.schema_name || '') === targetDomain,
    ];

    for (const matcher of matchers) {
      const match = shopifyConnections.find((conn) => matcher(conn));
      if (match) {
        try {
          console.log('[ShopifyMatch] matched connection', {
            shopDomain,
            targetDomain,
            matchedConnection: match.connectionName,
            connectionId: match.id,
          });
        } catch (_) {}
        return match;
      }
    }

    const fuzzyMatch = shopifyConnections.find((conn) => {
      const domain = getShopDomainFromConnection(conn);
      if (!domain) return false;
      const short = domain.replace('.myshopify.com', '');
      return domain.includes(targetShort) || targetShort.includes(short);
    });
    if (fuzzyMatch) {
      try {
        console.log('[ShopifyMatch] fuzzy matched connection', {
          shopDomain,
          targetDomain,
          matchedConnection: fuzzyMatch.connectionName,
          connectionId: fuzzyMatch.id,
        });
      } catch (_) {}
      return fuzzyMatch;
    }

    try {
      console.warn('[ShopifyMatch] no direct match, falling back to first Shopify connection', {
        shopDomain,
        targetDomain,
        fallback: shopifyConnections[0]?.connectionName,
      });
    } catch (_) {}
    return shopifyConnections[0];
  };

  // Handle syncing a Shopify installation
  const handleShopifySync = async (inst) => {
    try {
      setSyncingInstallationId(inst.id);
      
      // Try to get connection ID from stored data first
      const storedData = getShopifyAirbyteConnection(inst.shop);
      let connectionId = storedData?.connectionId;
      
      // If not in storage, try to find from connections
      if (!connectionId) {
        const connection = findConnectionForShop(inst.shop);
        connectionId = connection?.id;
      }
      
      if (!connectionId) {
        setNotification({
          type: 'error',
          message: `Connection ID not found for ${inst.shop}. Please try refreshing.`
        });
        setTimeout(() => setNotification(null), 4000);
        return;
      }

      if (!inst.id) {
        setNotification({
          type: 'error',
          message: `Installation ID not found for ${inst.shop}. Please try refreshing.`
        });
        setTimeout(() => setNotification(null), 4000);
        return;
      }
      
      // Initialize visual progress tracking
      setSyncProgress(prev => ({
        ...prev,
        [inst.id]: {
          startedAt: Date.now(),
          progress: 1,
        },
      }));

      // Call the endpoint with installation_id and payload
      const response = await authenticatedFetchJson(
        `${API_BASE_URL}/airbyte/sync/${inst.id}`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            jobType: 'sync',
            connectionId: connectionId
          })
        }
      );

      // Start polling for this installation
      setPollingInstallations(prev => new Set(prev).add(inst.id));
      setSyncStatuses(prev => ({
        ...prev,
        [inst.id]: { status: 'running', records_synced: 0 }
      }));

      setNotification({
        type: 'success',
        message: 'Sync triggered successfully. Check status shortly.'
      });
      setTimeout(() => setNotification(null), 4000);
    } catch (err) {
      console.error('Error triggering sync:', err);
      setNotification({
        type: 'error',
        message: err?.data?.detail || err?.message || 'Failed to trigger sync'
      });
      setTimeout(() => setNotification(null), 4000);
    } finally {
      setSyncingInstallationId(null);
    }
  };

  useEffect(() => {
    // Set up automatic refresh every 30 minutes
    const interval = setInterval(() => {
      handleFullRefresh();
    }, 30 * 60 * 1000); // 30 minutes

    return () => clearInterval(interval);
  }, []);

  // Load Shopify installations for current user
  useEffect(() => {
    const fetchInstallations = async () => {
      try {
        setShopifyLoading(true);
        const data = await authenticatedFetchJson(`${API_BASE_URL}/shopify/installations`);
        setShopifyInstallations(Array.isArray(data) ? data : []);
        setShopifyError(null);
      } catch (e) {
        console.error('Failed to fetch Shopify installations:', e);
        setShopifyError('Failed to load Shopify connections');
        setShopifyInstallations([]);
      } finally {
        setShopifyLoading(false);
      }
    };
    fetchInstallations();
  }, []);

  // Check connection status for each connection
  const checkConnectionStatuses = async () => {
    if (connections.length === 0) return;
    
    const statusPromises = connections.map(async (connection) => {
      try {
        const statusData = await authenticatedFetchJson(`${API_BASE_URL}/connection-status/${connection.id}`);
        return { id: connection.id, status: statusData.status };
      } catch (error) {
        console.error(`Error checking status for connection ${connection.id}:`, error);
      }
      return { id: connection.id, status: 'not_connected' };
    });

    const statuses = await Promise.all(statusPromises);
    const statusMap = {};
    statuses.forEach(({ id, status }) => {
      statusMap[id] = status;
    });
    setConnectionStatuses(statusMap);
  };

  // Full refresh that includes reconnecting
  const handleFullRefresh = async () => {
    setIsRefreshing(true);
    
    try {
      // First refresh the connections list
      await refetch();
      
      // Then attempt to re-establish all connections
      if (connections.length > 0) {
        const result = await establishConnections().unwrap();
      }
      
      // Finally check the status of all connections
      await checkConnectionStatuses();
      
    } catch (error) {
      console.error('Error during full refresh:', error);
    } finally {
      setIsRefreshing(false);
    }
  };

  // Manual refresh handler
  const handleManualRefresh = async () => {
    await handleFullRefresh();
  };

  // Handle individual connection schema refresh
  const handleConnectionRefresh = async (connectionId) => {
    setRefreshingConnectionId(connectionId);
    try {
      const result = await refreshConnectionSchema({ connectionId }).unwrap();
      setConnectionStatuses(prev => ({
        ...prev,
        [connectionId]: 'connected'
      }));
      setNotification({
        type: 'success',
        message: `Schema refreshed (${result?.metadata_status ?? 'done'})`
      });
      setTimeout(() => setNotification(null), 3000);
    } catch (error) {
      console.error(`Error refreshing schema for connection ${connectionId}:`, error);
      setConnectionStatuses(prev => ({
        ...prev,
        [connectionId]: 'not_connected'
      }));
      setNotification({
        type: 'error',
        message: error?.data?.detail || 'Schema refresh failed. Please verify the connection and retry.'
      });
      setTimeout(() => setNotification(null), 4000);
    } finally {
      setRefreshingConnectionId(null);
    }
  };

  // Check connection statuses when connections change
  useEffect(() => {
    if (connections.length > 0) {
      checkConnectionStatuses();
    }
  }, [connections]);

  // Initial sync status check when Shopify installations are available (e.g. when returning to this page)
  useEffect(() => {
    if (shopifyLoading || shopifyInstallations.length === 0) {
      return;
    }

    const installationsToCheck = shopifyInstallations.filter(
      (inst) => inst?.id && !checkedInstallationsRef.current.has(inst.id)
    );

    if (installationsToCheck.length === 0) {
      return;
    }

    let isCancelled = false;

    const initializeStatuses = async () => {
      const newStatuses = {};
      const runningInstallationIds = [];

      for (const inst of installationsToCheck) {
        try {
          const statusData = await authenticatedFetchJson(
            `${API_BASE_URL}/airbyte/sync/${inst.id}/latest-status`
          );

          if (statusData?.success) {
            const statusLower = (statusData.status || '').toLowerCase();

            newStatuses[inst.id] = {
              status: statusData.status,
              records_synced: statusData.records_synced || 0,
              job_id: statusData.job_id
            };

            if (ACTIVE_SYNC_STATUSES.has(statusLower)) {
              runningInstallationIds.push(inst.id);
            }
          }
        } catch (error) {
          console.error(`Error fetching sync status for installation ${inst.id}:`, error);
        } finally {
          checkedInstallationsRef.current.add(inst.id);
        }
      }

      if (isCancelled) return;

      if (Object.keys(newStatuses).length > 0) {
        setSyncStatuses((prev) => ({
          ...prev,
          ...newStatuses
        }));
      }

      if (runningInstallationIds.length > 0) {
        setPollingInstallations((prev) => {
          // Keep the same Set when every id is already being polled, so the
          // polling effect (which depends on this Set) does not restart.
          const isNew = runningInstallationIds.some((id) => !prev.has(id));
          if (!isNew) return prev;
          const next = new Set(prev);
          runningInstallationIds.forEach((id) => next.add(id));
          return next;
        });
      }
    };

    initializeStatuses();

    return () => {
      isCancelled = true;
    };
  }, [shopifyLoading, shopifyInstallations]);

  // Poll sync status for installations that are syncing
  useEffect(() => {
    if (pollingInstallations.size === 0) return;

    // Remove an installation from the polling set, keeping the SAME Set
    // object when nothing was actually removed.
    //
    // The effect depends on `pollingInstallations`, so returning a new Set
    // on every poll re-ran the effect, which polled again, which returned
    // another new Set -- an infinite render loop ("Maximum update depth
    // exceeded"). Returning `prev` unchanged when the id is not in it keeps
    // the identity stable, and the effect still fires when the set really
    // changes.
    const stopPolling = (installationId) => {
      setPollingInstallations((prev) => {
        if (!prev.has(installationId)) return prev;
        const next = new Set(prev);
        next.delete(installationId);
        return next;
      });
    };

    const pollStatus = async () => {
      const installationsToPoll = Array.from(pollingInstallations);
      for (const installationId of installationsToPoll) {
        try {
          const statusData = await authenticatedFetchJson(
            `${API_BASE_URL}/airbyte/sync/${installationId}/latest-status`
          );

          if (statusData && statusData.success) {
            setSyncStatuses(prev => ({
              ...prev,
              [installationId]: {
                status: statusData.status,
                records_synced: statusData.records_synced || 0,
                job_id: statusData.job_id
              }
            }));

            const statusLower = (statusData.status || '').toLowerCase();

            if (TERMINAL_SYNC_STATUSES.has(statusLower) || !ACTIVE_SYNC_STATUSES.has(statusLower)) {
              stopPolling(installationId);
            }
          }
        } catch (err) {
          console.error(`Error polling sync status for ${installationId}:`, err);
          // On error, stop polling for this installation
          stopPolling(installationId);
        }
      }
    };

    // Poll immediately, then every 10 seconds
    pollStatus();
    const interval = setInterval(pollStatus, 10000);

    return () => clearInterval(interval);
  }, [pollingInstallations]);

  // Time-based progress bar updater for Shopify syncs
  useEffect(() => {
    if (pollingInstallations.size === 0) return;

    // 20 minutes for first 60% of progress
    const MAX_TIME_MS_FOR_60 = 20 * 60 * 1000;

    const interval = setInterval(() => {
      const now = Date.now();

      setSyncProgress((prev) => {
        const next = { ...prev };

        pollingInstallations.forEach((installationId) => {
          const status = syncStatuses[installationId];
          const statusLower = (status?.status || '').toLowerCase();
          const isSuccess =
            statusLower === 'succeeded' ||
            statusLower === 'success' ||
            statusLower === 'completed';

          const current = next[installationId] || {
            startedAt: now,
            progress: 1,
          };

          let newProgress = current.progress || 1;

          if (!isSuccess) {
            const elapsed = now - (current.startedAt || now);
            const timeBasedProgress = Math.min(
              60,
              (elapsed / MAX_TIME_MS_FOR_60) * 60
            );
            if (timeBasedProgress > newProgress) {
              newProgress = timeBasedProgress;
            }
          } else {
            // When sync reports success, immediately fill remaining 40%
            newProgress = 100;
          }

          next[installationId] = {
            ...current,
            progress: newProgress,
          };
        });

        return next;
      });
    }, 1000);

    return () => clearInterval(interval);
  }, [pollingInstallations, syncStatuses]);


  const handleDeleteClick = (connection) => {
    console.log('Delete clicked for connection:', connection);
    setConnectionToDelete(connection);
    setDeleteModalOpen(true);
  };

  const handleDeleteConfirm = async () => {
    if (!connectionToDelete) return;

    try {
      await deleteConnection(connectionToDelete.id).unwrap();
      setDeleteModalOpen(false);
      setConnectionToDelete(null);
      // RTK Query will automatically refetch the connections list
      setNotification({
        type: 'success',
        message: 'Connection deleted successfully'
      });
      setTimeout(() => setNotification(null), 2000);
    } catch (err) {
      console.error('Error deleting connection:', err);
      setNotification({
        type: 'error',
        message: 'Failed to delete connection'
      });
      setTimeout(() => setNotification(null), 2000);
    }
  };

  const handleDeleteCancel = () => {
    setDeleteModalOpen(false);
    setConnectionToDelete(null);
  };

  const handleViewTables = (connection) => {
    onConnectionSelect && onConnectionSelect(connection);
  };

  const handleRetryDocumentIngest = async (connection) => {
    if (!connection?.id) return;
    setRetryingDocId(connection.id);
    try {
      const status = await retryDocumentIngest(connection.id);
      setDocIngestById((prev) => ({ ...prev, [connection.id]: status }));
      refetch();
    } catch (err) {
      setNotification({ type: 'error', message: err?.message || 'Retry failed' });
      setTimeout(() => setNotification(null), 3000);
    } finally {
      setRetryingDocId(null);
    }
  };


  const getDbIcon = (type) => {
    const t = (type || '').toLowerCase();
    if (t === 'postgresql' || t === 'postgres') return (
      <div>
        <img src={PostgresIcon} alt="PostgreSQL"/>
      </div>
    );
    if (t === 'mysql') return (
      <div className="w-9 h-9 rounded-xl bg-[#f29111]/15 border border-[#f29111]/25 flex items-center justify-center">
        <span className="text-[#f29111] font-bold text-xs">MY</span>
      </div>
    );
    if (t === 'mongodb' || t === 'mongo') return (
      <div className="w-9 h-9 rounded-xl bg-[#00ed64]/15 border border-[#00ed64]/25 flex items-center justify-center">
        <span className="text-[#00ed64] font-bold text-xs">MG</span>
      </div>
    );
    if (t === 'excel' || t === 'xlsx' || t === 'csv') return (
      <div className="w-9 h-9 rounded-xl bg-[#1d6f42]/20 border border-[#1d6f42]/30 flex items-center justify-center">
        <span className="text-[#1d9a57] font-bold text-xs">XL</span>
      </div>
    );
    if (t === 'bigquery') return (
      <div className="w-9 h-9 rounded-xl bg-[#4285f4]/15 border border-[#4285f4]/25 flex items-center justify-center">
        <span className="text-[#4285f4] font-bold text-xs">BQ</span>
      </div>
    );
    if (t === 'snowflake') return (
      <div className="w-9 h-9 rounded-xl bg-[#29b5e8]/15 border border-[#29b5e8]/25 flex items-center justify-center">
        <span className="text-[#29b5e8] font-bold text-xs">SF</span>
      </div>
    );
    if (t === 'gsheet' || t === 'google_sheets' || t === 'googlesheets') return (
      <div className="w-9 h-9 rounded-xl bg-[#34a853]/15 border border-[#34a853]/25 flex items-center justify-center">
        <span className="text-[#34a853] font-bold text-xs">GS</span>
      </div>
    );
    if (t === 'document') return (
      <div className="w-9 h-9 rounded-xl bg-violet-500/15 border border-violet-500/30 flex items-center justify-center">
        <FileText className="w-4 h-4 text-violet-300" />
      </div>
    );
    if (t === 'mongodb' || t === 'mongo') return (
      <div className="w-9 h-9 rounded-xl bg-[#00ed64]/15 border border-[#00ed64]/25 flex items-center justify-center">
        <span className="text-[#00ed64] font-bold text-xs">MG</span>
      </div>
    );
    return (
      <div className="w-9 h-9 rounded-xl bg-[#383838] border border-[#444] flex items-center justify-center">
        <Database className="w-4 h-4 text-gray-400" />
      </div>
    );
  };

  const getStatusBadge = (connection) => {
    if (isDocumentConnection(connection)) {
      const live = docIngestById[connection.id];
      const status = live?.status ?? connection.ingest_status;
      const percent = live?.percent ?? connection.ingest_percent;
      // The ingest status is authoritative. `isConnected` is the SQL pool /
      // refresh flag, and the refresh path writes the same column for a
      // document connection -- so a document whose ingest FAILED rendered
      // "Ready" and the "Failed" branch was unreachable.
      if (status === 'failed') {
        return <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-red-500/20 text-red-300 border border-red-500/30">Failed</span>;
      }
      if (status === 'completed') {
        return <span className="inline-flex items-center gap-1 py-[4px] px-[10px] rounded-[8px] text-[13px] font-medium text-emerald-300 bg-emerald-500/15">Ready</span>;
      }
      if (status === 'queued' || status === 'processing') {
        return (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-amber-500/20 text-amber-300 border border-amber-500/30">
            {status}{percent != null ? ` · ${percent}%` : ''}
          </span>
        );
      }
      if (connection.isConnected === 1) {
        return <span className="inline-flex items-center gap-1 py-[4px] px-[10px] rounded-[8px] text-[13px] font-medium text-emerald-300 bg-emerald-500/15">Ready</span>;
      }
      if (status === 'queued' || status === 'processing') {
        return (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-amber-500/20 text-amber-300 border border-amber-500/30">
            {status}{percent != null ? ` · ${percent}%` : ''}
          </span>
        );
      }
    }
    const connId = Number(connection.id);
    const health = healthByConnectionId[connId];
    // Prefer durable health when available (circuit state); fall back to pool status
    if (health?.health_status && health.health_status !== 'healthy' && health.health_status !== 'unknown') {
      return <ConnectionHealthStatusChip status={health.health_status} />;
    }
    const isActive = activeConnectionId === connection.id;
    const isConnected =
      health?.health_status === 'healthy' ||
      health?.is_connected === true ||
      connectionStatuses[connection.id] === 'connected' ||
      connectionStatuses[connId] === 'connected' ||
      connection.isConnected === 1;
    if (isActive && isConnected) return <span className="inline-flex items-center active-btn text-[#4ADE80] bg-[#15803D]/15 opacity-90">Active</span>;
    if (isActive) return <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[13px] font-medium bg-red-500/20 text-red-300 border border-red-500/30"><span className="w-1.5 h-1.5 rounded-full bg-red-400 inline-block" />Active (Disconnected)</span>;
    if (health?.health_status === 'unknown') {
      return <ConnectionHealthStatusChip status="unknown" />;
    }
    if (isConnected) return <span className="inline-flex items-center gap-1 py-[4px] px-[10px] rounded-[8px] text-[13px] font-medium  text-[#98989A] !bg-[#4B4C50]">Connected</span>;
    return <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-[#2d2f34] text-gray-400 border border-[#3a3a42]"><span className="w-1.5 h-1.5 rounded-full bg-gray-500 inline-block" />Not Connected</span>;
  };

  const getSharingBadge = (connection) => {
    if (connection.visibility === 'company_shared') {
      return (
        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-sky-500/15 text-sky-300 border border-sky-500/30">
          Org shared
        </span>
      );
    }
    if (connection.is_shared || isReadOnlyConnection(connection)) {
      return (
        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-amber-500/15 text-amber-300 border border-amber-500/30">
          Shared
        </span>
      );
    }
    return (
      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-medium bg-[#2d2f34] text-gray-400 border border-[#3a3a42]">
        Personal
      </span>
    );
  };

  const getStatusTag = (connection) => {
    const isActive = activeConnectionId === connection.id;
    const realTimeStatus = connectionStatuses[connection.id];
    const isConnected = realTimeStatus === 'connected' || connection.isConnected === 1;
    
    if (isActive) {
      if (isConnected) {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-emerald-500/25 text-emerald-200 border border-emerald-400/40">
            <Activity className="w-3 h-3 mr-1" />
            Active
          </span>
        );
      } else {
        return (
          <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-red-500/25 text-red-200 border border-red-400/40">
            <Activity className="w-3 h-3 mr-1" />
            Active (Disconnected)
          </span>
        );
      }
    }
    
    // For non-active connections, show real-time connection status
    if (isConnected) {
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-blue-500/25 text-blue-200 border border-blue-400/40">
          <Wifi className="w-3 h-3 mr-1" />
          Connected
        </span>
      );
    } else {
      return (
        <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-gray-500/25 text-gray-200 border border-white/20">
          <WifiOff className="w-3 h-3 mr-1" />
          Not Connected
        </span>
        );
    }
  };

  if (loading) {
    return (
      <div className="mb-8">
        <div className="flex justify-between items-center mb-6">
          <div>
            <h2 className="text-2xl font-bold text-white">Connections</h2>
            <p className="text-gray-400">Connect to an external database (User: adminUser)</p>
          </div>
          <div className="flex items-center gap-3">
            <button 
              onClick={handleManualRefresh}
              disabled={true}
              className="bg-white/10 text-gray-400 cursor-not-allowed flex items-center gap-2 px-3 py-2 rounded-lg transition-colors"
              title="Refresh connections and reconnect"
            >
              <RefreshCw size={16} className="animate-spin" />
              Refresh
            </button>
            <button 
              data-tour="add-connection"
              onClick={onNewConnection}
              className="bg-blue-600 text-white px-4 py-2 rounded-lg hover:bg-blue-700 transition-colors flex items-center gap-2"
            >
              <Plus size={16} />
              New Connection
            </button>
          </div>
        </div>
        <div className="bg-[#1B1C21] border border-white/10 rounded-lg p-8 text-center">
          <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-white mx-auto mb-4"></div>
          <p className="text-gray-300">Loading connections...</p>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="mb-8">
        <div className="flex justify-between items-center mb-6">
          <div>
            <h2 className="text-2xl font-bold text-white">Connections</h2>
            <p className="text-gray-400">Connect to an external database (User: adminUser)</p>
          </div>
          <div className="flex items-center gap-3">
                      <button 
            onClick={handleManualRefresh}
            disabled={loading || isRefreshing}
            className={`flex items-center gap-2 px-3 py-2 rounded-lg transition-colors ${
              loading || isRefreshing
                ? 'bg-white/10 text-gray-400 cursor-not-allowed' 
                : 'bg-blue-600 text-white hover:bg-blue-700'
            }`}
            title="Refresh connections and reconnect"
          >
            <RefreshCw size={16} className={loading || isRefreshing ? 'animate-spin' : ''} />
            {isRefreshing ? 'Reconnecting...' : 'Refresh'}
          </button>
            <button 
              data-tour="add-connection"
              onClick={onNewConnection}
              className="bg-blue-600 text-white px-4 py-2 rounded-lg hover:bg-blue-700 transition-colors flex items-center gap-2"
            >
              <Plus size={16} />
              New Connection
            </button>
          </div>
        </div>
        <div className="bg-[#1B1C21] border border-white/10 rounded-lg p-8 text-center">
          <p className="text-red-600 mb-4">{error?.data?.detail || error?.error || 'Failed to load connections'}</p>
          <button
            onClick={() => refetch()}
            className="bg-blue-600 text-white px-4 py-2 rounded-lg hover:bg-blue-700 transition-colors"
          >
            Try Again
          </button>
        </div>
      </div>
    );
  }

  return (
    <div>
      {/* Toast Notification */}
      {notification && (
        <div className="fixed top-4 right-4 z-50">
          <div className={`rounded-lg shadow-lg px-4 py-3 flex items-center gap-3 ${notification.type === 'success' ? 'bg-emerald-600' : 'bg-red-600'}`}>
            <span className="text-white text-sm font-medium">{notification.message}</span>
            <button onClick={() => setNotification(null)} className="text-white/70 hover:text-white"><X size={14} /></button>
          </div>
        </div>
      )}

      {/* ── Page header ── */}
      <div className="flex items-start justify-between mb-6">
        <div>
          <h1 className="text-[24px] text-[#E9E9E9] font-semibold">Connections</h1>
            <p className="text-sm text-gray-600 mb-1">Manage your data sources and integrations.</p>
        </div>
        <div className="flex items-center gap-3">
          <button
            onClick={handleManualRefresh}
            disabled={loading || isRefreshing}
            className="flex items-center gap-2 refresh-btn rounded-lg text-[15px] text-white hover:text-white transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            style={{
              border: '1px solid transparent',
              background:
                'linear-gradient(#15161A, #15161A) padding-box, linear-gradient(265.69deg, #00E5FF -4.26%, #7B5FFF 105.92%) border-box',
            }}
          >
            <RefreshCw size={14} className={loading || isRefreshing ? 'animate-spin' : ''} />
            {isRefreshing ? 'Refreshing...' : 'Refresh'}
          </button>
          <button
            data-tour="add-connection"
            onClick={onNewConnection}
            className="flex items-center gap-2 global-button"
            
          >
            Add Connections
            <span className="text-white/70">›</span>
          </button>
        </div>
      </div>

      <hr className="border-[#2d2f34] mb-6" />

      {/* ── List tabs ── */}
      <div className="flex items-center gap-2 mb-4">
        {[
          { id: 'all', label: 'All' },
          { id: 'shared', label: 'Shared with me' },
        ].map((tab) => (
          <button
            key={tab.id}
            type="button"
            onClick={() => setListTab(tab.id)}
            className={`px-4 py-1.5 rounded-lg text-sm transition-colors ${
              listTab === tab.id
                ? 'bg-[#8E51FF]/20 text-[#c4b5fd] border border-[#8E51FF]/40'
                : 'text-gray-400 border border-transparent hover:text-white hover:bg-[#25262A]'
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* ── Search + filters ── */}
      <div className="flex items-center gap-3 mb-6">
        <div className="relative flex-1 max-w-xs">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-500" />
          <input
            type="text"
            placeholder="Search connections..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="w-full pl-9 pr-3 py-2 br12 border border-[#383838] !bg-[#15161A] text-sm text-white placeholder-gray-500 focus:outline-none focus:border-[#8E51FF]"
            style={{ backgroundColor: '#15161A' }}
          />
        </div>

        {/* Type dropdown */}
        <div className="relative">
          <button
            onClick={() => { setTypeDropdownOpen(v => !v); setStatusDropdownOpen(false); }}
            className="flex items-center gap-2 px-4 py-2 br12 border border-[#383838] !bg-[#15161A] text-[13px] text-[#98989A] hover:text-white transition-colors"
          >
            {typeFilter || 'Type'}
            <ChevronDown className="w-3.5 h-3.5" />
          </button>
          {typeDropdownOpen && (
            <>
              <div className="fixed inset-0 z-10" onClick={() => setTypeDropdownOpen(false)} />
              <div className="absolute left-0 top-full mt-1 z-20 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl py-1 min-w-[140px]">
                <button onClick={() => { setTypeFilter(''); setTypeDropdownOpen(false); }} className="w-full text-left px-3 py-2 text-sm text-gray-300 hover:bg-[#2d2f34] hover:text-white">All</button>
                {connectionTypes.map(t => (
                  <button key={t} onClick={() => { setTypeFilter(t); setTypeDropdownOpen(false); }} className={`w-full text-left px-3 py-2 text-sm hover:bg-[#2d2f34] hover:text-white capitalize ${typeFilter === t ? 'text-[#8E51FF]' : 'text-gray-300'}`}>{t}</button>
                ))}
              </div>
            </>
          )}
        </div>

        {/* Status dropdown */}
        <div className="relative">
          <button
            onClick={() => { setStatusDropdownOpen(v => !v); setTypeDropdownOpen(false); }}
            className="flex items-center gap-2 px-4 py-2 br12 border border-[#383838] !bg-[#15161A] text-[13px] text-[#98989A] hover:text-white transition-colors"
          >
            {statusFilter ? statusFilter.charAt(0).toUpperCase() + statusFilter.slice(1) : 'Status'}
            <ChevronDown className="w-3.5 h-3.5" />
          </button>
          {statusDropdownOpen && (
            <>
              <div className="fixed inset-0 z-10" onClick={() => setStatusDropdownOpen(false)} />
              <div className="absolute left-0 top-full mt-1 z-20 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl py-1 min-w-[150px]">
                {['', 'active', 'connected', 'not connected'].map(s => (
                  <button key={s} onClick={() => { setStatusFilter(s); setStatusDropdownOpen(false); }} className={`w-full text-left px-3 py-2 text-sm hover:bg-[#2d2f34] hover:text-white capitalize ${statusFilter === s ? 'text-[#8E51FF]' : 'text-gray-300'}`}>{s || 'All'}</button>
                ))}
              </div>
            </>
          )}
        </div>

        {isAdminUser && isAllTab && (
          <div className="relative">
            <button
              onClick={() => setVisibilityFilter((v) => (v === 'company_shared' ? '' : 'company_shared'))}
              className={`flex items-center gap-2 px-4 py-2 br12 border text-[13px] transition-colors ${
                visibilityFilter === 'company_shared'
                  ? 'border-[#8E51FF] text-[#c4b5fd] !bg-[#8E51FF]/10'
                  : 'border-[#383838] !bg-[#15161A] text-[#98989A] hover:text-white'
              }`}
            >
              Org shared
            </button>
          </div>
        )}
      </div>

      {/* ── Shopify Installations list ── */}
      {!shopifyLoading && shopifyInstallations.length > 0 && (
        <div className="bg-[#1a1b1f] border border-[#2d2f34] rounded-2xl mb-6 overflow-hidden">
          <div className="flex items-center justify-between  border-b border-[#2d2f34] top-wrap">
            <span className="text-sm font-semibold text-white">Shopify Installations</span>
            <MoreHorizontal className="w-4 h-4 text-gray-500" />
          </div>
          {shopifyInstallations.map((inst, index) => {
            const storedConnectionData = getShopifyAirbyteConnection(inst.shop);
            const connection = findConnectionForShop(inst.shop);
            const resolvedConnectionId = storedConnectionData?.connectionId || connection?.id;
            const hasConnection = !!resolvedConnectionId;
            const syncStatus = syncStatuses[inst.id];
            const isPolling = pollingInstallations.has(inst.id);
            const statusLower = (syncStatus?.status || '').toLowerCase();
            const isFailedStatus = ['failed', 'error', 'cancelled'].includes(statusLower);
            const isPendingStatus = ['pending', 'in_progress', 'queued'].includes(statusLower);
            const isSyncRunning = ACTIVE_SYNC_STATUSES.has(statusLower);
            const isSyncInFlight = syncingInstallationId === inst.id;
            const syncButtonDisabled = isSyncInFlight || isPolling || isSyncRunning;
            const progressValue = syncProgress[inst.id]?.progress || 0;
            const isLastItem = index === shopifyInstallations.length - 1;

            return (
              <div key={inst.id}>
                <div className={`flex items-center justify-between top-bars bg-[#26272b] hover:bg-[#202126] transition-colors ${isLastItem ? '' : '!border-b !border-[#383838]'}`}>
                  <div className="flex items-center gap-3">
                    <div className="flex items-center justify-center flex-shrink-0 icon-svg">
                      <Store className="w-3.5 h-3.5 text-[#95BF47]" />
                    </div>
                    <span className="text-sm text-white">{inst.shop}</span>
                  </div>
                  <div className="flex items-center gap-3">
                    {syncStatus?.last_sync_at && (
                      <span className="text-xs text-gray-500">{new Date(syncStatus.last_sync_at).toLocaleString()}</span>
                    )}
                    {hasConnection ? (
                      <>
                        <button
                          onClick={(e) => { e.preventDefault(); e.stopPropagation(); handleShopifySync(inst); }}
                          disabled={syncButtonDisabled}
                          className={`flex items-center gap-1.5 px-2 py-1 text-sm rounded-[8px] border text-xs font-medium transition-colors ${
                            syncButtonDisabled ? 'border-[#059669] text-[13px] text-gray-500 cursor-not-allowed' :
                            isFailedStatus ? 'border-red-500/40 text-red-300 hover:bg-red-500/10' :
                            isPendingStatus ? 'border-amber-500/40 text-amber-300 hover:bg-amber-500/10' :
                            'border-[#059669] text-gray-200 hover:bg-[#2d2f34]'
                          }`}
                          type="button"
                        >
                          <RefreshCw size={11} className={syncButtonDisabled ? 'animate-spin' : ''} />
                          {syncButtonDisabled ? 'Syncing...' : 'Sync'}
                        </button>
                        {connection && (
                          <button
                            onClick={(e) => { e.preventDefault(); e.stopPropagation(); setConnectionToDelete(connection); setDeleteModalOpen(true); }}
                            className="w-7 h-7 flex items-center justify-center rounded-lg hover:bg-[#2d2f34] text-gray-500 hover:text-red-400 transition-colors delete-btn"
                            type="button"
                          >
                            <Trash2 size={13} />
                          </button>
                        )}
                      </>
                    ) : (
                      <span className="text-xs text-gray-500">Waiting for connection…</span>
                    )}
                  </div>
                </div>
                {(isPolling || isSyncRunning) && syncStatus && (
                  <div className="px-5 pb-3">
                    <div className="w-full bg-white/10 rounded-full h-1 overflow-hidden">
                      <div className="h-1 rounded-full bg-[#8E51FF] transition-all duration-500" style={{ width: `${Math.min(100, Math.max(5, progressValue))}%` }} />
                    </div>
                    <div className="mt-1 flex items-center gap-2 text-[11px] text-gray-400">
                      <span className="capitalize">{isSyncRunning ? 'Syncing data…' : syncStatus.status}</span>
                      <span>{Math.round(Math.min(100, progressValue))}%</span>
                      {syncStatus.records_synced > 0 && <span>· {syncStatus.records_synced.toLocaleString()} records</span>}
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* ── DB Connection cards ── */}
      {filteredConnections.length === 0 ? (
        <div className="text-center py-16 text-gray-500">
          <Database className="w-10 h-10 mx-auto mb-3 opacity-40" />
          <p className="text-sm">{searchQuery || typeFilter || statusFilter || visibilityFilter ? 'No connections match your filters.' : listTab === 'shared' ? 'No connections shared with you.' : 'No connections yet.'}</p>
        </div>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-4">
          {filteredConnections.map((connection) => {
            const kb = kbStatuses[connection.id] || { status: 'idle' };
            const kbRunning = kb.status === 'running' || kb.status === 'needs_clarification'
              || kb.status === 'final_review' || kb.starting
              || (kb.workflow_state && isActiveRunState(kb.workflow_state)
                && kb.workflow_state !== WORKFLOW_STATES.FAILED
                && kb.workflow_state !== WORKFLOW_STATES.EXPIRED
                && kb.status !== 'done' && kb.status !== 'error');
            const kbProgress = kb.percent != null
              ? Math.round(Number(kb.percent))
              : (kb.totalSteps > 0 ? Math.round((kb.step / kb.totalSteps) * 100) : 0);
            const lastSynced = connection.last_synced || connection.metadata?.last_synced || null;
            const readOnly = isReadOnlyConnection(connection);
            const canEdit = canEditConnectionCredentials(connection);
            const canShare = canManageConnectionSharing(connection);
            const isDocument = isDocumentConnection(connection);
            const liveIngest = docIngestById[connection.id];
            const docStatus = liveIngest?.status ?? connection.ingest_status;
            const docPercent = liveIngest?.percent ?? connection.ingest_percent;
            const docError = liveIngest?.error ?? connection.error;
            const docChunks = liveIngest?.chunk_count ?? connection.chunk_count;

            return (
              <div key={connection.id} className="bg-[#1a1b1f] border border-[#2D2D2D]  overflow-hidden flex flex-col hover:border-[#3a3a42] transition-colors p-2 br16">
                {/* Inner card */}
                <div className="bg-[#26272B] border border-[#2D2D2D] br12 p-4 flex-1">
                  <div className="flex items-start gap-3 mb-4">
                    {getDbIcon(connection.type)}
                    <div className="min-w-0">
                      <div className="text-[15px] text-white truncate ">{connection.connectionName}</div>
                      <div className="mt-1 flex flex-wrap items-center gap-1.5">
                        {getStatusBadge(connection)}
                        {getSharingBadge(connection)}
                      </div>
                    </div>
                    {/* KB badges top-right */}
                    <div className="ml-auto flex flex-col items-end gap-1 flex-shrink-0">
                      {kb.status === 'done' && <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-violet-500/20 text-violet-300"><Brain className="w-2.5 h-2.5" />KB</span>}
                      {kb.status === 'needs_clarification' && <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-amber-500/20 text-amber-300"><AlertCircle className="w-2.5 h-2.5" />Clarify</span>}
                      {kb.status === 'final_review' && <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-amber-500/20 text-amber-300"><AlertCircle className="w-2.5 h-2.5" />Review</span>}
                      {kb.status === 'error' && <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-red-500/20 text-red-300"><AlertCircle className="w-2.5 h-2.5" />KB Err</span>}
                    </div>
                  </div>

                  <hr className="border-[#2d2f34] mb-3" />

                  <div className="space-y-1.5 text-xs text-gray-400">
                    <div><span className="text-[15px] text-[#98989A]">Type: </span><span className="text-[15px] text-[#98989A]">{connection.type || '—'}</span></div>
                    {isDocument ? (
                      <>
                        <div>
                          <span className="text-[15px] text-[#98989A]">Chunks: </span>
                          <span className="text-gray-300">{docChunks != null ? docChunks : '—'}</span>
                        </div>
                        {Array.isArray(liveIngest?.files) && liveIngest.files.length > 0 ? (
                          <div>
                            <span className="text-[15px] text-[#98989A]">Files: </span>
                            <span className="text-gray-300">{liveIngest.files.length}</span>
                            <ul className="mt-1 space-y-0.5">
                              {liveIngest.files.map((f, i) => (
                                <li key={f.ingest_job_id || `${f.filename}-${i}`} className="text-[11px] text-gray-500 truncate">
                                  {f.filename || `Document ${i + 1}`}
                                  {f.status ? ` · ${f.status}` : ''}
                                  {f.percent != null ? ` ${f.percent}%` : ''}
                                </li>
                              ))}
                            </ul>
                          </div>
                        ) : null}
                      </>
                    ) : (
                      <div><span className="text-[15px] text-[#98989A]">Last Synced: </span><span className="text-gray-300">{lastSynced ? new Date(lastSynced).toLocaleString() : '—'}</span></div>
                    )}
                    {!isDocument && (connection.row_count != null || connection.column_count != null) && (
                      <div className="flex items-center gap-2 text-gray-400">
                        <span>Rows: <span className="text-gray-300">{connection.row_count?.toLocaleString() ?? '—'}</span></span>
                        <span className="text-[#383838]">|</span>
                        <span>Columns: <span className="text-gray-300">{connection.column_count?.toLocaleString() ?? '—'}</span></span>
                      </div>
                    )}
                  </div>

                  {isDocument && (isDocumentIngestActive({ ingest_status: docStatus }) || isDocumentIngestFailed({ ingest_status: docStatus }) || isDocumentIngestComplete({ ingest_status: docStatus })) && (
                    <div className="mt-3">
                      <DocumentIngestActivity
                        status={liveIngest || {
                          status: docStatus,
                          percent: docPercent,
                          step: connection.ingest_step,
                          error: docError,
                        }}
                        dark
                        compact
                      />
                      <DocumentPdfViewer
                        connectionId={connection.id}
                        filename={connection.connectionName}
                        completedPages={liveIngest?.completed_pages ?? null}
                        totalPages={liveIngest?.pages_count ?? connection.pages_count}
                        dark
                        pageWidth={480}
                      />
                      {isDocumentIngestFailed({ ingest_status: docStatus }) && canEdit && (
                        <button
                          type="button"
                          onClick={() => handleRetryDocumentIngest(connection)}
                          disabled={retryingDocId === connection.id}
                          className="mt-2 inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-[11px] text-amber-200 border border-amber-500/30 hover:bg-amber-500/10 disabled:opacity-50"
                        >
                          <RefreshCw size={11} className={retryingDocId === connection.id ? 'animate-spin' : ''} />
                          Retry ingest
                        </button>
                      )}
                    </div>
                  )}

                  {!isDocument && (
                  <div className="mt-2">
                    <ConnectionPreflightPanel
                      connectionId={connection.id}
                      connectionType={connection.type}
                      compact
                      forceRefreshKey={preflightRefreshKeyByConnId[connection.id] || 0}
                      onProfileChange={(profile) => {
                        setPreflightReadyByConnId((prev) => ({
                          ...prev,
                          [connection.id]: isReadyKbPreflight(profile),
                        }));
                      }}
                      onVerified={() => {
                        refetchConnectionHealth(connection.id);
                      }}
                      onOpenSettings={() => {
                        if (typeof onEditConnection === 'function') {
                          onEditConnection(connection);
                        } else {
                          navigate(`/new-connection/${connection.id}`);
                        }
                      }}
                    />
                  </div>
                  )}

                  <div className="mt-2">
                    <MetaKBSyncPanel
                      connectionId={connection.id}
                      connectionType={connection.type}
                      compact
                    />
                  </div>

                  {kb.status === 'error' && kb.error && (
                    <p className="mt-3 text-[11px] text-red-300/90 leading-relaxed break-words">
                      {kb.error}
                    </p>
                  )}

                  {/* KB progress / gate / final review notice */}
                  {(kb.status === 'running' || kb.status === 'needs_clarification' || kb.status === 'final_review') && (
                    <div className="mt-3">
                      {kb.status === 'running' && (
                        <div className="w-full bg-white/10 rounded-full h-1 overflow-hidden">
                          <div className="h-1 rounded-full bg-violet-500 transition-all duration-700" style={{ width: `${Math.max(2, kbProgress)}%` }} />
                        </div>
                      )}
                      <div className="mt-1 flex justify-between text-[10px] text-violet-300/70 gap-2">
                        <span className="truncate">{kb.label || 'Working…'}</span>
                        {kb.status === 'running' && <span>{kbProgress}%</span>}
                      </div>
                    </div>
                  )}
                </div>

                {/* Card footer */}
                <div className="mt-2 flex items-center gap-2">
                  {readOnly ? (
                    <span className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-gray-400 border border-[#383838] bg-[#1a1b1f]">
                      <Lock size={12} /> Read only
                    </span>
                  ) : (
                    <>
                      {canEdit && (
                        <button
                          onClick={() => onEditConnection && onEditConnection(connection)}
                          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-gray-300 border border-[#383838] bg-[#1a1b1f] hover:text-white hover:bg-[#25262A] transition-colors"
                          type="button"
                        >
                          <Edit size={12} /> Edit
                        </button>
                      )}
                      {canShare && (
                        <button
                          onClick={() => setPermissionsModalConnection(connection)}
                          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-gray-300 border border-[#383838] bg-[#1a1b1f] hover:text-white hover:bg-[#25262A] transition-colors"
                          type="button"
                        >
                          <Share2 size={12} /> Manage
                        </button>
                      )}
                    </>
                  )}

                  <div className="ml-auto flex items-center gap-2">
                    {!readOnly && !isDocument && (
                      <button
                        onClick={(e) => { e.stopPropagation(); handleConnectionRefresh(connection.id); }}
                        disabled={refreshingConnectionId === connection.id}
                        className="w-[32px] h-[30px] flex items-center justify-center rounded-[8px] text-gray-400 border border-[#383838] bg-[#1a1b1f] hover:text-white hover:bg-[#25262A] transition-colors disabled:opacity-40"
                        title="Refresh schema"
                        type="button"
                      >
                        <RefreshCw size={12} className={refreshingConnectionId === connection.id ? 'animate-spin' : ''} />
                      </button>
                    )}
                    {isAdminUser && !readOnly && !isDocument && (
                      <button
                        onClick={(e) => { e.stopPropagation(); handleBuildKb(connection); }}
                        disabled={kbRunning}
                        className={`w-[32px] h-[30px] flex items-center justify-center rounded-[8px] border border-[#383838] bg-[#1a1b1f] transition-colors disabled:opacity-40 ${kb.status === 'done' ? 'text-violet-400 hover:bg-violet-500/10' : kb.status === 'error' ? 'text-red-400 hover:bg-red-500/10' : 'text-gray-400 hover:text-violet-400 hover:bg-[#25262A]'}`}
                        title={
                          kb.status === 'done' ? 'Rebuild KB'
                            : kb.status === 'needs_clarification' ? 'Waiting for clarification in Training'
                              : kb.status === 'final_review' ? 'Final review — publish in Training'
                                : kb.starting && kb.setup_phase === 'preflight'
                                  ? 'Verifying connection…'
                                  : kb.starting && kb.setup_phase === 'queueing'
                                    ? 'Creating run…'
                                    : kb.status === 'running' || kb.starting
                                      ? (isDdlUpdateMode(kb.mode)
                                        ? 'Revalidating affected knowledge…'
                                        : 'Building KB…')
                                      : isPreflightSupportedKind(resolvePreflightConnectionKind(connection.type))
                                        && !preflightReadyByConnId[connection.id]
                                        ? 'Build will verify connection, then create run'
                                        : 'Build knowledge base'
                        }
                        type="button"
                      >
                        <Brain size={12} className={kbRunning ? 'animate-pulse' : ''} />
                      </button>
                    )}
                    {canEdit && (
                      <button
                        onClick={(e) => { e.stopPropagation(); handleDeleteClick(connection); }}
                        className="w-[32px] h-[30px] flex items-center justify-center rounded-[8px] text-gray-400 border border-[#383838] bg-[#1a1b1f] hover:text-red-400 hover:bg-red-500/10 transition-colors"
                        title="Delete connection"
                        type="button"
                      >
                        <Trash2 size={12} />
                      </button>
                    )}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {permissionsModalConnection && (
        <ConnectionPermissionsModal
          connection={permissionsModalConnection}
          onClose={() => setPermissionsModalConnection(null)}
          onSaved={() => {
            refetch();
            setNotification({ type: 'success', message: 'Sharing settings updated' });
          }}
        />
      )}

      {/* Delete Confirmation Modal */}
      {deleteModalOpen && (
        <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50">
          <div className="bg-[#1f2024] border border-[#383838] rounded-2xl p-6 max-w-md w-full mx-4">
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-base font-semibold text-white">Delete Connection</h3>
              <button onClick={handleDeleteCancel} className="text-gray-400 hover:text-white transition-colors"><X size={18} /></button>
            </div>
            <p className="text-sm text-gray-400 mb-3">Are you sure you want to delete this connection?</p>
            <div className="bg-[#15161A] border border-[#383838] rounded-xl p-3 mb-4">
              <p className="font-medium text-white text-sm">{connectionToDelete?.connectionName}</p>
              <p className="text-xs text-gray-400 mt-0.5">{connectionToDelete?.type}{connectionToDelete?.host ? ` · ${connectionToDelete.host}:${connectionToDelete.port}` : ''}</p>
            </div>
            <p className="text-xs text-red-400 mb-5">This action cannot be undone.</p>
            <div className="flex justify-end gap-3">
              <button onClick={handleDeleteCancel} className="px-4 py-2 text-sm text-white bg-[#25262A] border border-[#383838] rounded-lg hover:bg-[#2d2f34] transition-colors">Cancel</button>
              <button onClick={handleDeleteConfirm} className="px-4 py-2 text-sm text-white bg-red-600 rounded-lg hover:bg-red-700 transition-colors">Delete</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default ConnectionsSection; 