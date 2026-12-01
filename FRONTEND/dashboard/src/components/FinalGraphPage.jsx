import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { DataSet } from 'vis-data';
import { Network } from 'vis-network';
import { useAuth } from '../contexts/AuthContext';
import { authenticatedFetch, authenticatedFetchJson } from '../utils/authenticatedFetch';
import { showToast } from '../utils/toastUtils';
import { getApiUrl } from '../config/api';
import SchemaDiagramCanvas from './diagram/SchemaDiagramCanvas';
import { columnsFromDiagram, findDiagramTable } from './diagram/diagramModel';

const EDGE_COLOR = '#6b7280';
const JOIN_TYPES = ['INNER', 'LEFT', 'RIGHT'];
const EDGE_TYPES = ['FK', 'INFERRED', 'SEMANTIC'];
const EDIT_TABLES_PAGE_SIZE = 20;

const edgeColorForJoinType = (edgeType) => {
  const t = String(edgeType || 'fk').toLowerCase();
  return t === 'semantic' ? '#f59e0b' : EDGE_COLOR;
};

/**
 * vis-data's DataSet throws ("Cannot add item: item with id ... already exists")
 * when given an array containing duplicate ids. The backend can return joins that
 * share a join_id, so guard against it by keeping the first item for each id.
 */
const dedupeById = (items) => {
  const seen = new Set();
  const result = [];
  for (const item of items) {
    const id = item?.id;
    if (id == null || seen.has(id)) continue;
    seen.add(id);
    result.push(item);
  }
  return result;
};

const columnNamesFromTable = (table) => {
  const cols = Array.isArray(table?.columns) ? table.columns : [];
  return cols
    .map((c) => (typeof c === 'string' ? c : c?.name || c?.column_name || ''))
    .filter(Boolean);
};

/** Prefer diagram.columns (has names + data_type); fall back to legacy planner tables. */
const columnNamesForTable = (graphJson, tableName) => {
  const fromDiagram = columnsFromDiagram(graphJson?.diagram, tableName);
  if (fromDiagram.length > 0) {
    return fromDiagram.map((c) => c.name).filter(Boolean);
  }
  return columnNamesFromTable(graphJson?.tables?.[tableName]);
};

const columnsForTable = (graphJson, tableName) => {
  const fromDiagram = columnsFromDiagram(graphJson?.diagram, tableName);
  if (fromDiagram.length > 0) return fromDiagram;
  const legacy = graphJson?.tables?.[tableName];
  const cols = Array.isArray(legacy?.columns) ? legacy.columns : [];
  return cols.map((c) =>
    typeof c === 'string'
      ? { name: c, data_type: 'unknown' }
      : { ...c, name: c?.name || c?.column_name || '', data_type: c?.data_type || 'unknown' }
  );
};

const normalizeEdgeTypeForApi = (edgeType) => {
  const e = String(edgeType || 'fk').toLowerCase();
  if (e === 'semantic') return 'SEMANTIC';
  if (e === 'inferred') return 'INFERRED';
  return 'FK';
};

/** FastAPI: `detail` may be a string or an object (e.g. join compatibility warning). */
const parseApiErrorMessage = (body) => {
  if (!body || typeof body !== 'object') return 'Request could not be completed.';
  const d = body.detail;
  if (typeof d === 'string') return d;
  if (d && typeof d === 'object' && d.message) return d.message;
  if (body.message) return body.message;
  return 'Request could not be completed.';
};

/** Matches AdminQueryPlayground join handlers: message is nested under `detail`. */
const joinConflictMessage = (body) => {
  if (!body || typeof body !== 'object') return '';
  return body.detail?.message ?? body.message ?? '';
};

const FinalGraphPage = ({ onNodeSelect, connectionId: connectionIdProp }) => {
  const { user } = useAuth();
  const [searchParams] = useSearchParams();
  const resolvedConnectionId = useMemo(() => {
    if (connectionIdProp != null && Number(connectionIdProp) > 0) return Number(connectionIdProp);
    const raw = searchParams.get('connection_id');
    const n = raw != null ? Number(raw) : NaN;
    return Number.isFinite(n) && n > 0 ? n : null;
  }, [connectionIdProp, searchParams]);

  const [graphJson, setGraphJson]       = useState(null);
  const [fetchError, setFetchError]     = useState(null); // { status?, message }
  const [fetchLoading, setFetchLoading] = useState(true);

  const loadGraph = useCallback(() => {
    if (!user?.company_id || !resolvedConnectionId) return Promise.resolve();
    const qs = new URLSearchParams({
      company_code: String(user.company_id),
      connection_id: String(resolvedConnectionId),
    });
    return authenticatedFetchJson(getApiUrl(`kb/graph?${qs}`)).then((data) => {
      setGraphJson(data ?? null);
      return data;
    });
  }, [user?.company_id, resolvedConnectionId]);

  useEffect(() => {
    if (!user?.company_id || !resolvedConnectionId) {
      setFetchLoading(false);
      setGraphJson(null);
      if (!resolvedConnectionId) setFetchError(null);
      return;
    }
    setFetchLoading(true);
    setFetchError(null);
    loadGraph()
      .catch((err) =>
        setFetchError({
          status: err?.status ?? err?.httpStatus ?? null,
          message: err?.message || 'Failed to load graph',
        })
      )
      .finally(() => setFetchLoading(false));
  }, [user?.company_id, resolvedConnectionId, loadGraph]);

  const containerRef = useRef(null);
  const networkRef = useRef(null);
  const nodesRef = useRef(null);
  const edgesRef = useRef(null);
  const initialSnapshotRef = useRef(null);
  const isolatedSnapshotRef = useRef(null);
  const historyRef = useRef({ past: [], future: [] });
  const addConnectionModeRef = useRef(false);
  const addConnectionSourceRef = useRef(null);
  const removeConnectionModeRef = useRef(false);
  const removeConnectionSourceRef = useRef(null);

  const [searchTerm, setSearchTerm] = useState('');
  const [selectedNode, setSelectedNode] = useState(null);
  const [diagramDetailSelection, setDiagramDetailSelection] = useState(null);
  const [showSearchSuggestions, setShowSearchSuggestions] = useState(false);
  const [isTypingInInput, setIsTypingInInput] = useState(false);
  const [isPhysicsEnabled, setIsPhysicsEnabled] = useState(true);
  const [layoutLocked, setLayoutLocked] = useState(false);
  const [isIsolatedView, setIsIsolatedView] = useState(false);
  /** Full KB graph vs table list + neighbourhood subgraph */
  const [graphViewMode, setGraphViewMode] = useState('graph');
  const isEditMode = graphViewMode === 'table';
  const isDiagramMode = graphViewMode === 'diagram';
  const isVisNetworkMode = graphViewMode === 'graph' || graphViewMode === 'table';
  const [isAddConnectionMode, setIsAddConnectionMode] = useState(false);
  const [addConnectionSourceNode, setAddConnectionSourceNode] = useState(null);
  const [addConnectionTargetInput, setAddConnectionTargetInput] = useState('');
  const [showAddTargetSuggestions, setShowAddTargetSuggestions] = useState(false);
  const [pendingAddConnection, setPendingAddConnection] = useState(null);
  const [isRemoveConnectionMode, setIsRemoveConnectionMode] = useState(false);
  const [removeConnectionSourceNode, setRemoveConnectionSourceNode] = useState(null);
  const [pendingRemoveConnection, setPendingRemoveConnection] = useState(null);
  const [pendingRemoveNode, setPendingRemoveNode] = useState(null);
  const [isGraphLoading, setIsGraphLoading] = useState(true);

  const joinsByIdRef = useRef(new Map());
  const isEditModeRef = useRef(false);

  const [joinCreateOpen, setJoinCreateOpen] = useState(false);
  const [joinCreatePair, setJoinCreatePair] = useState(null);
  const [joinCreateForm, setJoinCreateForm] = useState({
    left_column: '',
    right_column: '',
    join_type: 'INNER',
    edge_type: 'FK',
    join_desc: '',
  });
  const [joinCreateSaving, setJoinCreateSaving] = useState(false);
  const [joinCreateWarning, setJoinCreateWarning] = useState(null);

  const [joinEditContext, setJoinEditContext] = useState(null);
  const [joinEditForm, setJoinEditForm] = useState(null);
  const [joinEditSaving, setJoinEditSaving] = useState(false);
  const [joinEditWarning, setJoinEditWarning] = useState(null);

  const [deleteJoinPicker, setDeleteJoinPicker] = useState(null);
  const [deleteJoinSelectedId, setDeleteJoinSelectedId] = useState(null);
  const [deleteJoinSaving, setDeleteJoinSaving] = useState(false);

  /** Table view: paginated table picker + neighbourhood graph from /kb/graph/tables/.../joins */
  const [editTablesRows, setEditTablesRows] = useState([]);
  const [editTablesPage, setEditTablesPage] = useState(1);
  const [editTablesHasMore, setEditTablesHasMore] = useState(false);
  const [editTablesLoading, setEditTablesLoading] = useState(false);
  const [editTablesTotal, setEditTablesTotal] = useState(0);
  const [editTableSearchInput, setEditTableSearchInput] = useState('');
  const [editTableSearchQuery, setEditTableSearchQuery] = useState('');
  const [editFocusTable, setEditFocusTable] = useState(null);
  const [editNeighbourJoins, setEditNeighbourJoins] = useState(null);
  const [editJoinsLoading, setEditJoinsLoading] = useState(false);
  const [editJoinsError, setEditJoinsError] = useState(null);
  const editTablesListRef = useRef(null);
  const editTablesPageRef = useRef(1);
  /** After switching to Table view, select first row once list loads */
  const autoSelectFirstTablePendingRef = useRef(false);

  useEffect(() => {
    const t = setTimeout(() => setEditTableSearchQuery(editTableSearchInput.trim()), 350);
    return () => clearTimeout(t);
  }, [editTableSearchInput]);

  useEffect(() => {
    editTablesPageRef.current = editTablesPage;
  }, [editTablesPage]);

  const loadEditJoinsForTable = useCallback(
    async (tableName) => {
      if (!user?.company_id || !resolvedConnectionId || !tableName) return;
      setEditJoinsLoading(true);
      setEditJoinsError(null);
      try {
        const qs = new URLSearchParams({
          company_code: String(user.company_id),
          connection_id: String(resolvedConnectionId),
          direction: 'both',
        });
        const url = getApiUrl(
          `kb/graph/tables/${encodeURIComponent(tableName)}/joins?${qs}`
        );
        const data = await authenticatedFetchJson(url);
        setEditNeighbourJoins(Array.isArray(data.joins) ? data.joins : []);
      } catch (e) {
        setEditJoinsError(e?.message || 'Failed to load joins');
        setEditNeighbourJoins([]);
      } finally {
        setEditJoinsLoading(false);
      }
    },
    [user?.company_id, resolvedConnectionId]
  );

  const fetchEditTablesPage = useCallback(
    async (page, replace) => {
      if (!user?.company_id || !resolvedConnectionId) return;
      setEditTablesLoading(true);
      try {
        const qs = new URLSearchParams({
          company_code: String(user.company_id),
          connection_id: String(resolvedConnectionId),
          page: String(page),
          page_size: String(EDIT_TABLES_PAGE_SIZE),
        });
        const q = editTableSearchQuery.trim();
        if (q) qs.set('search', q);
        const data = await authenticatedFetchJson(getApiUrl(`kb/graph/tables?${qs}`));
        const rows = Array.isArray(data.tables) ? data.tables : [];
        setEditTablesRows((prev) => (replace ? rows : [...prev, ...rows]));
        setEditTablesHasMore(Boolean(data.has_more));
        setEditTablesPage(page);
        setEditTablesTotal(typeof data.total === 'number' ? data.total : 0);

        if (
          replace &&
          page === 1 &&
          autoSelectFirstTablePendingRef.current &&
          rows.length > 0 &&
          rows[0]?.table_name
        ) {
          autoSelectFirstTablePendingRef.current = false;
          const name = rows[0].table_name;
          setEditFocusTable(name);
          setEditNeighbourJoins(null);
          setSelectedNode(null);
          setEditJoinsError(null);
          if (networkRef.current) networkRef.current.unselectAll();
          void loadEditJoinsForTable(name);
        }
      } catch (e) {
        showToast('GENERIC_ERROR', e?.message || 'Failed to load tables');
        if (replace) {
          setEditTablesRows([]);
          setEditTablesHasMore(false);
          setEditTablesTotal(0);
        }
      } finally {
        setEditTablesLoading(false);
      }
    },
    [user?.company_id, resolvedConnectionId, editTableSearchQuery, loadEditJoinsForTable]
  );

  useEffect(() => {
    if (!isEditMode || !user?.company_id || !resolvedConnectionId) return;
    setEditTablesPage(1);
    setEditTablesRows([]);
    void fetchEditTablesPage(1, true);
  }, [isEditMode, editTableSearchQuery, user?.company_id, resolvedConnectionId, fetchEditTablesPage]);

  const handleEditTablesScroll = useCallback(
    (e) => {
      const el = e.currentTarget;
      if (editTablesLoading || !editTablesHasMore) return;
      if (el.scrollHeight - el.scrollTop - el.clientHeight > 100) return;
      const nextPage = editTablesPageRef.current + 1;
      void fetchEditTablesPage(nextPage, false);
    },
    [editTablesLoading, editTablesHasMore, fetchEditTablesPage]
  );

  const handleSelectEditTable = useCallback(
    (tableName) => {
      if (!tableName) return;
      setEditFocusTable(tableName);
      setEditNeighbourJoins(null);
      setSelectedNode(null);
      setEditJoinsError(null);
      if (networkRef.current) networkRef.current.unselectAll();
      void loadEditJoinsForTable(tableName);
    },
    [loadEditJoinsForTable]
  );

  const editTableMetaByName = useMemo(() => {
    const m = new Map();
    editTablesRows.forEach((row) => {
      if (row?.table_name) m.set(row.table_name, row);
    });
    return m;
  }, [editTablesRows]);

  useEffect(() => {
    isEditModeRef.current = isEditMode;
  }, [isEditMode]);

  useEffect(() => {
    addConnectionModeRef.current = isAddConnectionMode;
  }, [isAddConnectionMode]);

  useEffect(() => {
    addConnectionSourceRef.current = addConnectionSourceNode;
  }, [addConnectionSourceNode]);

  useEffect(() => {
    removeConnectionModeRef.current = isRemoveConnectionMode;
  }, [isRemoveConnectionMode]);

  useEffect(() => {
    removeConnectionSourceRef.current = removeConnectionSourceNode;
  }, [removeConnectionSourceNode]);

  const graphData = useMemo(() => {
    const tablesFull = graphJson?.tables || {};
    const randomSpreadX = 4200;
    const randomSpreadY = 2600;

    if (graphViewMode === 'diagram') {
      return { nodeItems: [], edgeItems: [] };
    }

    /** View mode: full KB graph from GET /kb/graph */
    if (!isEditMode) {
      const joins = Array.isArray(graphJson?.joins) ? graphJson.joins : [];
      const tableNames = Object.keys(tablesFull);

      const nodeItems = tableNames.map((tableName) => {
        const tableType = tablesFull[tableName]?.table_type || 'unknown';
        return {
          id: tableName,
          label: tableName,
          title: `Table: ${tableName}\nType: ${tableType}`,
          group: tableType,
          x: (Math.random() - 0.5) * randomSpreadX,
          y: (Math.random() - 0.5) * randomSpreadY,
          font: {
            color: '#ffffff',
            size: 22,
            face: 'Inter',
            vadjust: 26,
          },
        };
      });

      const edgeItems = joins
        .filter((join) => tablesFull[join.left_table] && tablesFull[join.right_table])
        .map((join, index) => ({
          id: join.join_id || `edge-${index}`,
          from: join.left_table,
          to: join.right_table,
          label: '',
          relationLabel: `${join.left_column} -> ${join.right_column}`,
          title: join.join_sql || `${join.left_table}.${join.left_column} = ${join.right_table}.${join.right_column}`,
          color: { color: edgeColorForJoinType(join.edge_type), opacity: 0.7 },
          width: 1.2,
          arrows: { to: { enabled: true, scaleFactor: 0.45 } },
          smooth: { enabled: true, type: 'dynamic' },
        }));

      return { nodeItems, edgeItems };
    }

    /** Table view: pick a table first; then neighbourhood from GET .../joins */
    if (!editFocusTable) {
      return { nodeItems: [], edgeItems: [] };
    }

    if (!Array.isArray(editNeighbourJoins)) {
      return { nodeItems: [], edgeItems: [] };
    }

    const joinsVisual = editNeighbourJoins.filter((j) => j.is_best_for_pair !== false);
    const tableNamesSet = new Set([editFocusTable]);
    joinsVisual.forEach((j) => {
      if (j.left_table) tableNamesSet.add(j.left_table);
      if (j.right_table) tableNamesSet.add(j.right_table);
    });
    const tableNames = Array.from(tableNamesSet);
    const gridColumns = Math.max(1, Math.ceil(Math.sqrt(tableNames.length)));
    const cellWidth = 280;
    const cellHeight = 130;

    const nodeItems = tableNames.map((tableName, index) => {
      const tableType =
        tablesFull[tableName]?.table_type ||
        editTableMetaByName.get(tableName)?.table_type ||
        'unknown';
      const x = (index % gridColumns) * cellWidth;
      const y = Math.floor(index / gridColumns) * cellHeight;
      return {
        id: tableName,
        label: tableName,
        title: `Table: ${tableName}\nType: ${tableType}`,
        group: tableType,
        x,
        y,
        fixed: { x: true, y: true },
        margin: { top: 8, right: 12, bottom: 8, left: 12 },
        font: {
          color: '#ffffff',
          size: 22,
          face: 'Inter',
          vadjust: 0,
        },
      };
    });

    const edgeItems = joinsVisual.map((join, index) => ({
      id: join.join_id || `edge-${index}`,
      from: join.left_table,
      to: join.right_table,
      label: '',
      relationLabel: `${join.left_column} -> ${join.right_column}`,
      title: join.join_sql || `${join.left_table}.${join.left_column} = ${join.right_table}.${join.right_column}`,
      color: { color: edgeColorForJoinType(join.edge_type), opacity: 0.7 },
      width: 1.2,
      arrows: { to: { enabled: true, scaleFactor: 0.45 } },
      smooth: { enabled: true, type: 'dynamic' },
    }));

    return { nodeItems, edgeItems };
  }, [graphViewMode, isEditMode, editFocusTable, editNeighbourJoins, editTableMetaByName, graphJson]);

  const effectiveJoins = useMemo(() => {
    if (isEditMode && editFocusTable && Array.isArray(editNeighbourJoins)) {
      return editNeighbourJoins;
    }
    return Array.isArray(graphJson?.joins) ? graphJson.joins : [];
  }, [isEditMode, editFocusTable, editNeighbourJoins, graphJson]);

  useEffect(() => {
    joinsByIdRef.current = new Map(
      effectiveJoins.filter((j) => j.join_id).map((j) => [j.join_id, j])
    );
  }, [effectiveJoins]);

  const nodeNameSuggestions = useMemo(
    () => graphData.nodeItems.map((n) => String(n.id)).sort((a, b) => a.localeCompare(b)),
    [graphData.nodeItems]
  );

  const filteredSearchSuggestions = useMemo(() => {
    const term = searchTerm.trim().toLowerCase();
    if (!term) return nodeNameSuggestions.slice(0, 12);
    return nodeNameSuggestions
      .filter((name) => name.toLowerCase().includes(term))
      .slice(0, 12);
  }, [nodeNameSuggestions, searchTerm]);

  const filteredAddTargetSuggestions = useMemo(() => {
    const term = addConnectionTargetInput.trim().toLowerCase();
    if (!term) return nodeNameSuggestions.slice(0, 12);
    return nodeNameSuggestions.filter((name) => name.toLowerCase().includes(term)).slice(0, 12);
  }, [nodeNameSuggestions, addConnectionTargetInput]);

  const selectedNodeDetails = useMemo(() => {
    if (!selectedNode) return null;
    const table = graphJson?.tables?.[selectedNode];
    const meta = editTableMetaByName.get(selectedNode);
    const diagramTable = findDiagramTable(graphJson?.diagram, selectedNode);
    if (!table && !meta && !diagramTable) return null;
    const columns = columnsForTable(graphJson, selectedNode);
    const relatedJoins = effectiveJoins.filter(
      (join) => join.left_table === selectedNode || join.right_table === selectedNode
    );
    return {
      tableType:
        diagramTable?.table_type || table?.table_type || meta?.table_type || 'unknown',
      columnCount: columns.length,
      columns,
      neighbours: Array.isArray(table?.neighbour_tables)
        ? table.neighbour_tables
        : Array.isArray(meta?.neighbour_tables)
          ? meta.neighbour_tables
          : Array.isArray(diagramTable?.neighbour_table_ids)
            ? diagramTable.neighbour_table_ids
            : [],
      joinCount: relatedJoins.length,
      primaryKey: Array.isArray(diagramTable?.primary_key)
        ? diagramTable.primary_key
        : Array.isArray(table?.primary_key)
          ? table.primary_key
          : [],
    };
  }, [selectedNode, graphJson, effectiveJoins, editTableMetaByName]);

  const selectedNodeJoins = useMemo(() => {
    if (!selectedNode) return [];
    return effectiveJoins.filter(
      (join) => join.left_table === selectedNode || join.right_table === selectedNode
    );
  }, [selectedNode, effectiveJoins]);

  useEffect(() => {
    if (!onNodeSelect) return;
    if (isDiagramMode) {
      const hasSelection = Boolean(
        diagramDetailSelection?.table
        || diagramDetailSelection?.relationship
        || diagramDetailSelection?.column,
      );
      onNodeSelect(hasSelection ? {
        mode: 'diagram',
        diagramDetail: diagramDetailSelection,
        name: diagramDetailSelection.table?.name
          || diagramDetailSelection.column?.name
          || null,
      } : null);
      return;
    }
    onNodeSelect(selectedNode ? { name: selectedNode, details: selectedNodeDetails, joins: selectedNodeJoins } : null);
  }, [
    isDiagramMode,
    diagramDetailSelection,
    selectedNode,
    selectedNodeDetails,
    selectedNodeJoins,
    onNodeSelect,
  ]);

  useEffect(() => {
    if (!isVisNetworkMode || !containerRef.current) return undefined;
    setIsGraphLoading(true);

    const nodes = new DataSet(dedupeById(graphData.nodeItems));
    const edges = new DataSet(dedupeById(graphData.edgeItems));
    nodesRef.current = nodes;
    edgesRef.current = edges;

    const network = new Network(
      containerRef.current,
      { nodes, edges },
      {
        autoResize: true,
        viewport: {
          scale: 1.25,
        },
        interaction: {
          hover: true,
          multiselect: false,
          dragView: true,
          dragNodes: true,
          hoverConnectedEdges: true,
          selectConnectedEdges: false,
          zoomView: true,
          navigationButtons: true,
          keyboard: { enabled: true, speed: { x: 12, y: 12, zoom: 0.03 } },
          zoomSpeed: 1.25,
        },
        physics: {
          enabled: !isEditMode,
          stabilization: isEditMode ? false : { iterations: 180, fit: true },
          barnesHut: {
            gravitationalConstant: -5200,
            springLength: 115,
            springConstant: 0.035,
            damping: 0.32,
            avoidOverlap: 0.35,
          },
        },
        groups: {
          transactional: { color: { background: '#16a34a', border: '#22c55e' } },
          reference: { color: { background: '#2563eb', border: '#60a5fa' } },
          dimensional: { color: { background: '#7c3aed', border: '#a78bfa' } },
          log_event: { color: { background: '#d97706', border: '#f59e0b' } },
          unknown: { color: { background: '#4b5563', border: '#9ca3af' } },
        },
        nodes: {
          shape: isEditMode ? 'box' : 'dot',
          borderWidth: 1.5,
          borderWidthSelected: 3,
          color: {
            highlight: {
              background: '#000000',
              border: '#ffffff',
            },
            hover: {
              background: '#000000',
              border: '#ffffff',
            },
          },
          ...(isEditMode ? { widthConstraint: { minimum: 220, maximum: 220 } } : {}),
          shadow: {
            enabled: true,
            color: 'rgba(0, 0, 0, 0.25)',
            size: 10,
            x: 0,
            y: 2,
          },
          scaling: {
            min: 8,
            max: 24,
            label: {
              enabled: true,
              min: 10,
              max: 18,
              drawThreshold: 1,
              maxVisible: 24,
            },
          },
        },
        edges: {
          selectionWidth: 2,
          hoverWidth: 1.5,
          font: { color: '#cbd5e1', size: 10, align: 'middle', strokeWidth: 0 },
        },
        manipulation: {
          enabled: false,
          initiallyActive: false,
          addNode: (nodeData, callback) => {
            const id = nodeData.id || `manual-node-${Date.now()}`;
            callback({
              ...nodeData,
              id,
              label: nodeData.label || id,
              group: nodeData.group || 'unknown',
              size: nodeData.size || 10,
              font: { color: '#ffffff', size: 22, face: 'Inter', vadjust: isEditMode ? 0 : 26 },
            });
            showToast('GENERIC_INFO', 'Node added. Drag to reposition.');
          },
          addEdge: (edgeData, callback) => {
            callback({
              ...edgeData,
              id: edgeData.id || `manual-${Date.now()}`,
              label: '',
              relationLabel: edgeData.label || 'manual join',
              title:
                edgeData.title ||
                `Manual edge: ${String(edgeData.from)} -> ${String(edgeData.to)}`,
              color: { color: '#8E51FF', opacity: 0.95 },
              arrows: { to: { enabled: true, scaleFactor: 0.45 } },
              width: 1.8,
            });
            showToast('GENERIC_INFO', 'Connection added. Select a node to view reference labels.');
          },
          editEdge: (edgeData, callback) => {
            callback({
              ...edgeData,
              label: '',
              relationLabel: edgeData.label || edgeData.relationLabel || 'manual join',
            });
            showToast('GENERIC_INFO', 'Connection updated.');
          },
          deleteNode: (_data, callback) => {
            callback(_data);
            setSelectedNode(null);
            showToast('GENERIC_INFO', 'Node deleted.');
          },
          deleteEdge: (_data, callback) => {
            callback(_data);
            showToast('GENERIC_INFO', 'Connection deleted.');
          },
        },
      }
    );

    networkRef.current = network;
    const lockCurrentLayout = () => {
      if (!networkRef.current || !nodesRef.current) return;
      const positions = networkRef.current.getPositions();
      const nodeUpdates = Object.keys(positions).map((id) => ({
        id,
        x: positions[id].x,
        y: positions[id].y,
        fixed: { x: true, y: true },
      }));
      nodesRef.current.update(nodeUpdates);
      networkRef.current.setOptions({ physics: { enabled: false } });
      setIsPhysicsEnabled(false);
      setLayoutLocked(true);
      // Keep reset aligned with page-refresh layout (stabilized + locked positions).
      initialSnapshotRef.current = {
        nodes: nodesRef.current.get(),
        edges: edgesRef.current?.get() || [],
      };
    };

    if (isEditMode) {
      // Grid mode skips stabilization, so explicitly finish loading.
      setTimeout(() => {
        lockCurrentLayout();
        setIsGraphLoading(false);
      }, 0);
    } else {
      network.once('stabilizationIterationsDone', () => {
        lockCurrentLayout();
        setIsGraphLoading(false);
      });
    }

    // Temporary snapshot before stabilization; replaced with locked layout snapshot above.
    initialSnapshotRef.current = {
      nodes: nodes.get(),
      edges: edges.get(),
    };

    const resetHighlight = () => {
      if (!nodesRef.current || !edgesRef.current) return;
      const allNodes = nodesRef.current.get();
      const allEdges = edgesRef.current.get();
      nodesRef.current.update(
        allNodes.map((node) => ({
          id: node.id,
          hidden: false,
          color: undefined,
          font: { ...node.font, color: '#ffffff' },
        }))
      );
      edgesRef.current.update(
        allEdges.map((edge) => ({
          id: edge.id,
          hidden: false,
          label: '',
          color: { ...(edge.color || {}), opacity: 0.7 },
          width: 1.2,
        }))
      );
    };

    network.on('selectNode', ({ nodes: selected }) => {
      const nodeId = selected[0];
      if (!nodeId || !nodesRef.current || !edgesRef.current) return;

      if (addConnectionModeRef.current && addConnectionSourceRef.current && nodeId !== addConnectionSourceRef.current) {
        setPendingAddConnection({ source: addConnectionSourceRef.current, target: nodeId });
        setIsAddConnectionMode(false);
        setAddConnectionSourceNode(null);
        setAddConnectionTargetInput('');
        setShowAddTargetSuggestions(false);
        return;
      }

      if (removeConnectionModeRef.current && removeConnectionSourceRef.current) {
        const sourceNodeId = removeConnectionSourceRef.current;
        if (nodeId === sourceNodeId) {
          showToast('GENERIC_INFO', 'Select a connected target node to remove this connection.');
          return;
        }

        const isConnected = edgesRef.current.get().some(
          (edge) =>
            (edge.from === sourceNodeId && edge.to === nodeId) ||
            (edge.from === nodeId && edge.to === sourceNodeId)
        );

        if (!isConnected) {
          showToast('GENERIC_INFO', 'Only directly connected nodes can be selected in remove mode.');
          if (networkRef.current) {
            networkRef.current.selectNodes([sourceNodeId]);
          }
          return;
        }

        setPendingRemoveConnection({ source: sourceNodeId, target: nodeId });
        setIsRemoveConnectionMode(false);
        setRemoveConnectionSourceNode(null);
        return;
      }

      setSelectedNode(nodeId || null);
      applySelectionHighlight(nodeId);
      if (nodeId && networkRef.current && !isEditModeRef.current) {
        networkRef.current.focus(nodeId, {
          scale: 1.25,
          animation: { duration: 350, easingFunction: 'easeInOutQuad' },
        });
      }
    });

    network.on('deselectNode', () => {
      setSelectedNode(null);
      resetHighlight();
    });

    network.on('click', (params) => {
      if (!isEditModeRef.current) return;
      if (params.nodes && params.nodes.length > 0) return;
      if (!params.edges || params.edges.length === 0) return;
      const edgeId = params.edges[0];
      if (String(edgeId).startsWith('manual-')) {
        showToast('GENERIC_INFO', 'This edge is a local preview only. Use Reset to discard unsaved graph edits.');
        return;
      }
      const join = joinsByIdRef.current.get(edgeId);
      if (!join) return;
      setJoinEditContext({ join });
      setJoinEditForm({
        right_table: join.right_table || '',
        left_column: join.left_column || '',
        right_column: join.right_column || '',
        join_type: String(join.join_type || 'INNER').toUpperCase(),
        edge_type: normalizeEdgeTypeForApi(join.edge_type),
        join_desc: join.join_desc || '',
      });
      setJoinEditWarning(null);
      if (networkRef.current) networkRef.current.unselectAll();
      setSelectedNode(null);
    });

    return () => {
      network.destroy();
      networkRef.current = null;
    };
  }, [graphData, isEditMode, isVisNetworkMode]);

  useEffect(() => {
    if (!networkRef.current) return;
    networkRef.current.setOptions({
      interaction: {
        keyboard: {
          enabled: !isTypingInInput,
          speed: { x: 12, y: 12, zoom: 0.03 },
        },
      },
    });
  }, [isTypingInInput]);

  useEffect(() => {
    if (!networkRef.current) return;
    networkRef.current.setOptions({
      manipulation: {
        enabled: false,
        initiallyActive: false,
      },
    });
  }, [isEditMode]);

  const snapshot = () => ({
    nodes: nodesRef.current?.get() || [],
    edges: edgesRef.current?.get() || [],
  });

  const applySnapshot = (snap) => {
    if (!nodesRef.current || !edgesRef.current || !snap) return;
    nodesRef.current.clear();
    edgesRef.current.clear();
    nodesRef.current.add(snap.nodes || []);
    edgesRef.current.add(snap.edges || []);
  };

  const runWithHistory = (action, successMessage = '') => {
    if (!nodesRef.current || !edgesRef.current) return;
    const prev = snapshot();
    action();
    historyRef.current.past.push(prev);
    historyRef.current.future = [];
    if (successMessage) showToast('GENERIC_SUCCESS', successMessage);
  };

  const applySelectionHighlight = (nodeId) => {
    if (!nodeId || !networkRef.current || !nodesRef.current || !edgesRef.current) return;
    const connectedNodes = new Set(networkRef.current.getConnectedNodes(nodeId));
    connectedNodes.add(nodeId);
    const connectedEdges = new Set(networkRef.current.getConnectedEdges(nodeId));

    const allNodes = nodesRef.current.get();
    const allEdges = edgesRef.current.get();

    nodesRef.current.update(
      allNodes.map((node) => ({
        id: node.id,
        hidden: isEditMode ? !connectedNodes.has(node.id) : false,
        color: node.id === nodeId
          ? (isEditMode
              ? { background: '#000000', border: '#ffffff' }
              : { border: '#ffffff' })
          : connectedNodes.has(node.id)
            ? undefined
            : { background: 'rgba(49,53,63,0.28)', border: 'rgba(55,65,81,0.45)' },
        font: {
          ...node.font,
          color: node.id === nodeId ? '#ffffff' : connectedNodes.has(node.id) ? '#ffffff' : 'rgba(107,114,128,0)',
          size: node.id === nodeId ? (isEditMode ? 26 : 24) : connectedNodes.has(node.id) ? 23 : 20,
        },
        borderWidth: node.id === nodeId ? (isEditMode ? 3.5 : 4) : connectedNodes.has(node.id) ? 2.8 : 0.8,
        shadow: node.id === nodeId
          ? { enabled: true, color: 'rgba(142, 81, 255, 0.55)', size: 26, x: 0, y: 0 }
          : connectedNodes.has(node.id)
            ? { enabled: true, color: 'rgba(255, 255, 255, 0.12)', size: 10, x: 0, y: 1 }
            : { enabled: false },
      }))
    );

    edgesRef.current.update(
      allEdges.map((edge) => ({
        id: edge.id,
        hidden: isEditMode ? !connectedEdges.has(edge.id) : false,
        label: connectedEdges.has(edge.id) ? edge.relationLabel || edge.label || '' : '',
        font: connectedEdges.has(edge.id)
          ? {
              color: '#ffffff',
              size: 13,
              align: 'middle',
              strokeWidth: 2,
              strokeColor: 'rgba(0,0,0,0.6)',
            }
          : {
              color: 'rgba(203,213,225,0)',
              size: 10,
              align: 'middle',
              strokeWidth: 0,
            },
        color: {
          ...(edge.color || {}),
          opacity: connectedEdges.has(edge.id) ? 1 : 0.04,
        },
        width: connectedEdges.has(edge.id) ? 3 : 0.35,
      }))
    );
  };

  const focusNodeBySearch = (searchValue = searchTerm) => {
    const term = String(searchValue || '').trim().toLowerCase();
    if (!term || !networkRef.current || !nodesRef.current) return;
    const target = nodesRef.current.get().find((n) => String(n.id).toLowerCase().includes(term));
    if (!target) return;

    setSelectedNode(target.id);
    networkRef.current.selectNodes([target.id]);
    applySelectionHighlight(target.id);
    networkRef.current.focus(target.id, {
      scale: 0.5,
      animation: { duration: 450, easingFunction: 'easeInOutQuad' },
    });
  };

  const resolveTargetNodeId = (inputTarget = '') => {
    const targetTerm = String(inputTarget).trim().toLowerCase();
    if (!targetTerm || !nodesRef.current) return null;
    const target = nodesRef.current.get().find((n) => String(n.id).toLowerCase().includes(targetTerm));
    return target?.id || null;
  };

  const restoreGraphVisibility = () => {
    if (nodesRef.current && edgesRef.current) {
      nodesRef.current.update(nodesRef.current.get().map((node) => ({ id: node.id, hidden: false })));
      edgesRef.current.update(edgesRef.current.get().map((edge) => ({ id: edge.id, hidden: false })));
    }
  };

  const findJoinsBetweenTables = (source, target) => {
    const joins = effectiveJoins;
    return joins.filter(
      (j) =>
        (j.left_table === source && j.right_table === target) ||
        (j.left_table === target && j.right_table === source)
    );
  };

  const submitJoinCreate = async (force = false) => {
    if (!resolvedConnectionId || !joinCreatePair) return;
    const { leftTable, rightTable } = joinCreatePair;
    const { left_column, right_column, join_type, edge_type, join_desc } = joinCreateForm;
    if (!left_column || !right_column) {
      showToast('GENERIC_ERROR', 'Pick both columns before saving.');
      return;
    }
    setJoinCreateSaving(true);
    try {
      const url = getApiUrl(
        `connections/${resolvedConnectionId}/table-preferences/${encodeURIComponent(leftTable)}/joins`
      );
      const body = {
        right_table: rightTable,
        left_column,
        right_column,
        join_type: join_type || 'INNER',
        edge_type: edge_type || 'FK',
        join_desc: join_desc ? String(join_desc) : null,
        force,
      };
      const resp = await authenticatedFetch(url, { method: 'POST', body: JSON.stringify(body) });
      const rawBody = await resp.json().catch(() => ({}));
      if (resp.status === 409) {
        const msg = joinConflictMessage(rawBody) || parseApiErrorMessage(rawBody);
        setJoinCreateWarning({ message: msg });
        return;
      }
      if (!resp.ok) {
        throw new Error(parseApiErrorMessage(rawBody) || `HTTP ${resp.status}`);
      }
      const result = rawBody;
      setJoinCreateOpen(false);
      setJoinCreatePair(null);
      setJoinCreateWarning(null);
      await loadGraph();
      if (isEditMode && editFocusTable) void loadEditJoinsForTable(editFocusTable);
      historyRef.current = { past: [], future: [] };
      showToast('GENERIC_SUCCESS', 'Join created');
      if (result?.storage?.graph_updated === false) {
        showToast(
          'GENERIC_INFO',
          'Join saved to preferences and Qdrant. Run the KB pipeline to refresh the network graph file.'
        );
      }
      if (result?.storage?.qdrant_error) {
        showToast('GENERIC_ERROR', `Join saved — Qdrant sync failed: ${result.storage.qdrant_error}`);
      }
      if (networkRef.current) networkRef.current.unselectAll();
      setSelectedNode(null);
    } catch (e) {
      showToast('GENERIC_ERROR', e?.message || 'Failed to create join');
    } finally {
      setJoinCreateSaving(false);
    }
  };

  const submitJoinEdit = async (force = false) => {
    if (!resolvedConnectionId || !joinEditContext?.join || !joinEditForm) return;
    const join = joinEditContext.join;
    setJoinEditSaving(true);
    try {
      const url = getApiUrl(
        `connections/${resolvedConnectionId}/table-preferences/${encodeURIComponent(join.left_table)}/joins/${encodeURIComponent(join.join_id)}`
      );
      const body = {
        right_table: joinEditForm.right_table || undefined,
        left_column: joinEditForm.left_column || undefined,
        right_column: joinEditForm.right_column || undefined,
        join_type: joinEditForm.join_type,
        edge_type: joinEditForm.edge_type,
        join_desc: joinEditForm.join_desc ? String(joinEditForm.join_desc) : null,
        force,
      };
      const resp = await authenticatedFetch(url, { method: 'PATCH', body: JSON.stringify(body) });
      const rawBody = await resp.json().catch(() => ({}));
      if (resp.status === 409) {
        const msg = joinConflictMessage(rawBody) || parseApiErrorMessage(rawBody);
        setJoinEditWarning({ message: msg });
        return;
      }
      if (!resp.ok) throw new Error(parseApiErrorMessage(rawBody) || `HTTP ${resp.status}`);
      const result = rawBody;
      setJoinEditContext(null);
      setJoinEditForm(null);
      setJoinEditWarning(null);
      await loadGraph();
      if (isEditMode && editFocusTable) void loadEditJoinsForTable(editFocusTable);
      historyRef.current = { past: [], future: [] };
      showToast('GENERIC_SUCCESS', 'Join updated');
      if (result?.storage?.graph_updated === false) {
        showToast(
          'GENERIC_INFO',
          'Join saved. Run the KB pipeline to refresh the network graph file.'
        );
      }
      if (result?.storage?.qdrant_error) {
        showToast('GENERIC_ERROR', `Join saved — Qdrant sync failed: ${result.storage.qdrant_error}`);
      }
      if (networkRef.current) networkRef.current.unselectAll();
    } catch (e) {
      showToast('GENERIC_ERROR', e?.message || 'Failed to update join');
    } finally {
      setJoinEditSaving(false);
    }
  };

  const executeDeleteJoin = async (join) => {
    if (!resolvedConnectionId || !join?.join_id || !join?.left_table) return;
    setDeleteJoinSaving(true);
    try {
      const url = getApiUrl(
        `connections/${resolvedConnectionId}/table-preferences/${encodeURIComponent(join.left_table)}/joins/${encodeURIComponent(join.join_id)}?confirm=true`
      );
      const resp = await authenticatedFetch(url, { method: 'DELETE' });
      const rawBody = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(parseApiErrorMessage(rawBody) || `HTTP ${resp.status}`);
      const result = rawBody;
      setDeleteJoinPicker(null);
      setDeleteJoinSelectedId(null);
      await loadGraph();
      if (isEditMode && editFocusTable) void loadEditJoinsForTable(editFocusTable);
      historyRef.current = { past: [], future: [] };
      showToast('GENERIC_SUCCESS', 'Join deleted');
      if (result?.graph_updated === false) {
        showToast(
          'GENERIC_INFO',
          'Join removed from preferences. Run the KB pipeline to refresh the network graph file.'
        );
      }
      if (networkRef.current) networkRef.current.unselectAll();
      setSelectedNode(null);
    } catch (e) {
      showToast('GENERIC_ERROR', e?.message || 'Failed to delete join');
    } finally {
      setDeleteJoinSaving(false);
    }
  };

  const confirmAddConnection = () => {
    if (!pendingAddConnection?.source || !pendingAddConnection?.target) return;
    if (!resolvedConnectionId) {
      showToast('GENERIC_ERROR', 'Missing connection id — cannot save join to the server.');
      setPendingAddConnection(null);
      return;
    }
    const { source, target } = pendingAddConnection;
    if (source === target) {
      setPendingAddConnection(null);
      showToast('GENERIC_ERROR', 'Source and target cannot be the same.');
      return;
    }
    if (!edgesRef.current) return;
    const exists = edgesRef.current.get().some(
      (edge) =>
        (edge.from === source && edge.to === target) ||
        (edge.from === target && edge.to === source)
    );
    if (exists) {
      showToast('GENERIC_INFO', 'A join already exists between these tables in the loaded graph.');
      setPendingAddConnection(null);
      return;
    }
    setJoinCreatePair({ leftTable: source, rightTable: target });
    setJoinCreateForm({
      left_column: '',
      right_column: '',
      join_type: 'INNER',
      edge_type: 'FK',
      join_desc: '',
    });
    setJoinCreateWarning(null);
    setJoinCreateOpen(true);
    setPendingAddConnection(null);
  };

  const cancelAddConnection = () => {
    setPendingAddConnection(null);
    showToast('GENERIC_INFO', 'Add connection cancelled.');
  };

  const confirmRemoveConnection = () => {
    if (!pendingRemoveConnection?.source || !pendingRemoveConnection?.target) return;
    if (!resolvedConnectionId) {
      showToast('GENERIC_ERROR', 'Missing connection id — cannot delete join on the server.');
      restoreGraphVisibility();
      setPendingRemoveConnection(null);
      return;
    }
    const { source, target } = pendingRemoveConnection;
    const matching = findJoinsBetweenTables(source, target);
    restoreGraphVisibility();
    setPendingRemoveConnection(null);
    if (matching.length === 0) {
      showToast('GENERIC_INFO', 'No server-side join exists between these tables in the current graph.');
      return;
    }
    if (matching.length === 1) {
      void executeDeleteJoin(matching[0]);
      return;
    }
    setDeleteJoinPicker({ source, target, joins: matching });
    setDeleteJoinSelectedId(matching[0].join_id);
  };

  const cancelRemoveConnection = () => {
    setPendingRemoveConnection(null);
    restoreGraphVisibility();
    setIsRemoveConnectionMode(false);
    setRemoveConnectionSourceNode(null);
    showToast('GENERIC_INFO', 'Remove connection cancelled.');
  };

  const handleAddConnection = () => {
    if (!resolvedConnectionId) {
      showToast(
        'GENERIC_INFO',
        'Select a connection (or add ?connection_id=… to the URL) to save joins.'
      );
      return;
    }
    if (!selectedNode) {
      showToast('GENERIC_INFO', 'Select a source node first.');
      return;
    }
    setIsRemoveConnectionMode(false);
    setRemoveConnectionSourceNode(null);
    setIsAddConnectionMode(true);
    setAddConnectionSourceNode(selectedNode);
    setAddConnectionTargetInput('');
    setShowAddTargetSuggestions(false);
    showToast(
      'GENERIC_INFO',
      `Add mode ON. Click a target node or search below to connect from "${selectedNode}".`
    );
  };

  const handleAddConnectionFromInput = () => {
    if (!addConnectionSourceNode) {
      showToast('GENERIC_INFO', 'Select a source node first.');
      return;
    }
    const targetId = resolveTargetNodeId(addConnectionTargetInput);
    if (!targetId) {
      showToast('GENERIC_ERROR', 'Enter a valid target node.');
      return;
    }
    setPendingAddConnection({ source: addConnectionSourceNode, target: targetId });
    setIsAddConnectionMode(false);
    setAddConnectionSourceNode(null);
    setAddConnectionTargetInput('');
    setShowAddTargetSuggestions(false);
  };

  const handleRemoveConnection = () => {
    if (!resolvedConnectionId) {
      showToast(
        'GENERIC_INFO',
        'Select a connection (or add ?connection_id=… to the URL) to save joins.'
      );
      return;
    }
    if (!selectedNode) {
      showToast('GENERIC_INFO', 'Select a source node first.');
      return;
    }
    setIsAddConnectionMode(false);
    setAddConnectionSourceNode(null);
    setAddConnectionTargetInput('');
    setShowAddTargetSuggestions(false);
    setIsRemoveConnectionMode(true);
    setRemoveConnectionSourceNode(selectedNode);
    if (nodesRef.current && edgesRef.current) {
      const connectedNodes = new Set([selectedNode]);
      const connectedEdgeIds = new Set();
      edgesRef.current.get().forEach((edge) => {
        if (edge.from === selectedNode || edge.to === selectedNode) {
          connectedNodes.add(edge.from);
          connectedNodes.add(edge.to);
          connectedEdgeIds.add(edge.id);
        }
      });

      nodesRef.current.update(
        nodesRef.current.get().map((node) => ({
          id: node.id,
          hidden: !connectedNodes.has(node.id),
        }))
      );
      edgesRef.current.update(
        edgesRef.current.get().map((edge) => ({
          id: edge.id,
          hidden: !connectedEdgeIds.has(edge.id),
        }))
      );
    }
    showToast(
      'GENERIC_INFO',
      `Remove mode ON. Click only a connected node for "${selectedNode}".`
    );
  };

  const cancelRemoveConnectionMode = () => {
    setIsRemoveConnectionMode(false);
    setRemoveConnectionSourceNode(null);
    restoreGraphVisibility();
    if (networkRef.current) {
      networkRef.current.unselectAll();
    }
    setSelectedNode(null);
    showToast('GENERIC_INFO', 'Remove connection mode cancelled.');
  };

  const handleRemoveSelectedNode = () => {
    if (!selectedNode || !nodesRef.current || !edgesRef.current) {
      showToast('GENERIC_INFO', 'Select a node to remove.');
      return;
    }
    setPendingRemoveNode(selectedNode);
  };

  const confirmRemoveNode = () => {
    if (!pendingRemoveNode || !nodesRef.current || !edgesRef.current) return;

    runWithHistory(() => {
      const connectedEdgeIds = edgesRef.current
        .get()
        .filter((edge) => edge.from === pendingRemoveNode || edge.to === pendingRemoveNode)
        .map((edge) => edge.id);
      edgesRef.current.remove(connectedEdgeIds);
      nodesRef.current.remove(pendingRemoveNode);
      setSelectedNode(null);
      if (networkRef.current) networkRef.current.unselectAll();
    }, 'Node removed.');

    // Return graph to normal mode after node removal.
    setIsAddConnectionMode(false);
    setAddConnectionSourceNode(null);
    setAddConnectionTargetInput('');
    setShowAddTargetSuggestions(false);
    setIsRemoveConnectionMode(false);
    setRemoveConnectionSourceNode(null);
    setPendingAddConnection(null);
    setPendingRemoveConnection(null);
    if (nodesRef.current && edgesRef.current) {
      nodesRef.current.update(nodesRef.current.get().map((node) => ({ id: node.id, hidden: false })));
      edgesRef.current.update(edgesRef.current.get().map((edge) => ({ id: edge.id, hidden: false })));
    }
    showToast('GENERIC_SUCCESS', 'Node removed. Graph returned to normal mode.');
    setPendingRemoveNode(null);
  };

  const cancelRemoveNode = () => {
    setPendingRemoveNode(null);
    showToast('GENERIC_INFO', 'Remove node cancelled.');
  };

  const handleUndo = () => {
    const prev = historyRef.current.past.pop();
    if (!prev) {
      showToast('GENERIC_INFO', 'Nothing to undo.');
      return;
    }
    const current = snapshot();
    historyRef.current.future.push(current);
    applySnapshot(prev);
    showToast('GENERIC_SUCCESS', 'Undid last change.');
  };

  const handleRedo = () => {
    const next = historyRef.current.future.pop();
    if (!next) {
      showToast('GENERIC_INFO', 'Nothing to redo.');
      return;
    }
    const current = snapshot();
    historyRef.current.past.push(current);
    applySnapshot(next);
    showToast('GENERIC_SUCCESS', 'Redid change.');
  };

  const handleResetGraph = () => {
    if (!initialSnapshotRef.current) return;
    runWithHistory(() => {
      applySnapshot(initialSnapshotRef.current);
      setSelectedNode(null);
      isolatedSnapshotRef.current = null;
      setIsIsolatedView(false);
      if (networkRef.current) {
        networkRef.current.unselectAll();
        networkRef.current.setOptions({ physics: { enabled: false } });
        networkRef.current.fit({ animation: { duration: 300 } });
      }
      setIsPhysicsEnabled(false);
      setLayoutLocked(true);
    }, 'Graph reset to refresh layout.');
  };

  const handleIsolateSelectedNodeNetwork = () => {
    if (!selectedNode || !networkRef.current || !nodesRef.current || !edgesRef.current) {
      showToast('GENERIC_INFO', 'Select a node first to isolate its network.');
      return;
    }
    if (isIsolatedView) return;

    const currentSnapshot = snapshot();
    isolatedSnapshotRef.current = currentSnapshot;

    const neighborNodes = new Set(networkRef.current.getConnectedNodes(selectedNode));
    neighborNodes.add(selectedNode);

    const filteredNodes = currentSnapshot.nodes.filter((node) => neighborNodes.has(node.id));
    const filteredEdges = currentSnapshot.edges.filter(
      (edge) => neighborNodes.has(edge.from) && neighborNodes.has(edge.to)
    );

    applySnapshot({ nodes: filteredNodes, edges: filteredEdges });
    setIsIsolatedView(true);
    showToast('GENERIC_INFO', `Showing "${selectedNode}" network only.`);

    if (networkRef.current) {
      networkRef.current.selectNodes([selectedNode]);
      networkRef.current.fit({ animation: { duration: 300 } });
    }
  };

  const handleRestoreFullNetwork = () => {
    if (!isIsolatedView || !isolatedSnapshotRef.current) return;
    applySnapshot(isolatedSnapshotRef.current);
    isolatedSnapshotRef.current = null;
    setIsIsolatedView(false);
    showToast('GENERIC_INFO', 'Restored full network.');
    if (networkRef.current) {
      networkRef.current.fit({ animation: { duration: 300 } });
    }
  };

  const handleZoomIn = () => {
    if (!networkRef.current) return;
    const currentScale = networkRef.current.getScale();
    networkRef.current.moveTo({
      scale: Math.min(currentScale * 1.2, 3),
      animation: { duration: 180, easingFunction: 'easeInOutQuad' },
    });
  };

  const handleZoomOut = () => {
    if (!networkRef.current) return;
    const currentScale = networkRef.current.getScale();
    networkRef.current.moveTo({
      scale: Math.max(currentScale / 1.2, 0.15),
      animation: { duration: 180, easingFunction: 'easeInOutQuad' },
    });
  };

  const handleFitView = () => {
    if (!networkRef.current) return;
    networkRef.current.fit({ animation: { duration: 260 } });
  };

  if (!resolvedConnectionId) {
    return (
      <div className="h-full w-full flex items-center justify-center bg-[#0f1116] p-6">
        <div className="max-w-md text-center space-y-3">
          <p className="text-white/90 text-sm font-medium">Connection required</p>
          <p className="text-white/55 text-sm leading-relaxed">
            Open the graph from the query playground with a connection selected, or add{' '}
            <code className="text-[#C4A7FF] text-xs">?connection_id=</code>
            <span className="text-[#C4A7FF]">YOUR_ID</span> to this page&apos;s URL.
          </p>
        </div>
      </div>
    );
  }

  if (fetchLoading) return (
    <div className="h-full w-full flex items-center justify-center bg-[#0f1116]">
      <div className="flex items-center gap-3 text-white/60">
        <div className="h-5 w-5 animate-spin rounded-full border-2 border-white/20 border-t-white/80" />
        <span className="text-sm">Loading graph…</span>
      </div>
    </div>
  );

  if (fetchError) {
    const status = fetchError.status;
    const msg = String(fetchError.message || '');
    const is403 = status === 403 || msg.includes('403');
    const is404 = status === 404 || msg.includes('404') || /not found/i.test(msg);
    const is500 = status === 500 || msg.includes('500');
    let title = msg;
    let detail = null;
    let showRetry = true;
    if (is403) {
      title = 'No access to this company or connection.';
      detail = 'You do not have permission to view this knowledge graph.';
      showRetry = false;
    } else if (is404) {
      title = 'No graph available.';
      detail = 'Run the KB pipeline for this connection to publish a graph.';
    } else if (is500) {
      title = 'Graph service error.';
      detail = msg.replace(/\s*\(500\)\s*$/, '') || 'Something went wrong loading the graph.';
    }
    return (
      <div className="h-full w-full flex items-center justify-center bg-[#0f1116] p-6">
        <div className="max-w-md text-center space-y-3">
          <p className="text-red-300 text-sm font-medium">{title}</p>
          {detail && <p className="text-white/50 text-xs leading-relaxed">{detail}</p>}
          {showRetry && (
            <button
              type="button"
              onClick={() => {
                setFetchLoading(true);
                setFetchError(null);
                loadGraph()
                  .catch((err) =>
                    setFetchError({
                      status: err?.status ?? null,
                      message: err?.message || 'Failed to load graph',
                    })
                  )
                  .finally(() => setFetchLoading(false));
              }}
              className="rounded-md border border-white/15 bg-white/5 px-3 py-1.5 text-xs text-white/85 hover:bg-white/10"
            >
              Retry
            </button>
          )}
        </div>
      </div>
    );
  }

  if (!graphJson) return (
    <div className="h-full w-full flex items-center justify-center bg-[#0f1116]">
      <p className="text-white/40 text-sm">No graph data available.</p>
    </div>
  );

  return (
    <div className="relative flex h-full w-full flex-col overflow-hidden bg-[#0f1116] text-white p-4 md:p-6">
      <div
        className={`flex min-h-0 flex-1 gap-4 ${isEditMode ? 'flex-col md:flex-row' : 'flex-col'}`}
      >
        {isEditMode && (
          <aside className="flex max-h-[38vh] shrink-0 flex-col overflow-hidden rounded-xl border border-white/10 bg-[#151822] md:h-auto md:max-h-none md:w-[min(100%,300px)]">
            <div className="shrink-0 border-b border-white/10 px-3 py-2">
              <p className="text-xs font-medium text-white/90">Tables</p>
              <p className="mt-0.5 text-[11px] text-white/45">
                {editTablesTotal > 0
                  ? `${editTablesRows.length} / ${editTablesTotal} shown`
                  : 'Most connected tables first · scroll for more'}
              </p>
            </div>
            <div className="shrink-0 border-b border-white/10 p-2">
              <input
                value={editTableSearchInput}
                onChange={(e) => setEditTableSearchInput(e.target.value)}
                placeholder="Search tables…"
                className="w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-xs text-white placeholder:text-white/35 focus:outline-none focus:border-[#8E51FF]"
              />
            </div>
            <div
              ref={editTablesListRef}
              onScroll={handleEditTablesScroll}
              className="min-h-0 flex-1 overflow-y-auto"
            >
              {editTablesRows.map((row) => (
                <button
                  key={row.table_name}
                  type="button"
                  onClick={() => handleSelectEditTable(row.table_name)}
                  className={`w-full border-b border-white/5 px-3 py-2.5 text-left transition-colors ${
                    editFocusTable === row.table_name
                      ? 'bg-[#8E51FF]/22'
                      : 'hover:bg-white/[0.06]'
                  }`}
                >
                  <div className="truncate text-sm font-medium text-white/95">{row.table_name}</div>
                  <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-white/50">
                    <span>{row.join_count ?? 0} joins</span>
                    <span className="rounded border border-white/10 px-1 capitalize">
                      {row.table_type || 'unknown'}
                    </span>
                  </div>
                </button>
              ))}
              {editTablesLoading && editTablesRows.length === 0 && (
                <div className="px-3 py-8 text-center text-sm text-white/45">Loading tables…</div>
              )}
              {!editTablesLoading && editTablesRows.length === 0 && (
                <div className="px-3 py-8 text-center text-sm text-white/45">No tables match.</div>
              )}
              {editTablesLoading && editTablesRows.length > 0 && (
                <div className="py-2 text-center text-[11px] text-white/40">Loading more…</div>
              )}
            </div>
            {editFocusTable && (
              <div className="shrink-0 border-t border-white/10 p-2">
                <p className="mb-2 truncate text-[11px] text-white/55">
                  Focus:{' '}
                  <span className="font-medium text-[#C4A7FF]">{editFocusTable}</span>
                </p>
                <button
                  type="button"
                  onClick={() => {
                    setEditFocusTable(null);
                    setEditNeighbourJoins(null);
                    setEditJoinsError(null);
                    setSelectedNode(null);
                    if (networkRef.current) networkRef.current.unselectAll();
                  }}
                  className="w-full rounded-md border border-white/15 bg-white/5 px-2 py-1.5 text-xs text-white/85 hover:bg-white/10"
                >
                  Clear table selection
                </button>
              </div>
            )}
          </aside>
        )}
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <div className="mb-4 shrink-0">
            <div className="mt-3 flex flex-wrap items-center gap-2">
          {graphViewMode === 'graph' && (
            <>
              <div className="relative w-72">
                <input
                  value={searchTerm}
                  onChange={(e) => {
                    setSearchTerm(e.target.value);
                    setShowSearchSuggestions(true);
                  }}
                  onFocus={() => {
                    setShowSearchSuggestions(true);
                    setIsTypingInInput(true);
                  }}
                  onBlur={() => {
                    setTimeout(() => setShowSearchSuggestions(false), 120);
                    setIsTypingInInput(false);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      focusNodeBySearch();
                      setShowSearchSuggestions(false);
                    }
                  }}
                  onClick={() => setIsTypingInInput(true)}
                  placeholder="Search table name and zoom..."
                  className="w-full px-3 py-2 rounded-md bg-[#1a1d27] border border-white/15 text-sm text-white placeholder:text-white/40 focus:outline-none focus:border-[#8E51FF]"
                />
                {showSearchSuggestions && filteredSearchSuggestions.length > 0 && (
                  <div className="absolute z-20 mt-1 w-full max-h-56 overflow-y-auto rounded-md border border-white/15 bg-[#171a24] shadow-xl">
                    {filteredSearchSuggestions.map((name) => (
                      <button
                        key={`search-suggestion-${name}`}
                        type="button"
                        onMouseDown={(e) => {
                          // Prevent input blur before selection applies
                          e.preventDefault();
                          setSearchTerm(name);
                          setShowSearchSuggestions(false);
                          setTimeout(() => focusNodeBySearch(name), 0);
                        }}
                        className="w-full text-left px-3 py-2 text-sm text-white/90 hover:bg-[#8E51FF]/18"
                      >
                        {name}
                      </button>
                    ))}
                  </div>
                )}
              </div>
              <button
                type="button"
                onClick={() => {
                  focusNodeBySearch();
                  setShowSearchSuggestions(false);
                }}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-[#8E51FF]/20 transition-colors text-sm"
              >
                Search Table
              </button>
            </>
          )}
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-white/10 bg-[#151822] px-2 py-1.5">
            <span className="inline-flex items-center gap-1 rounded border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-white/85">
              <span className="h-2 w-2 rounded-full bg-[#16a34a]" /> transactional
            </span>
            <span className="inline-flex items-center gap-1 rounded border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-white/85">
              <span className="h-2 w-2 rounded-full bg-[#2563eb]" /> reference
            </span>
            <span className="inline-flex items-center gap-1 rounded border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-white/85">
              <span className="h-2 w-2 rounded-full bg-[#7c3aed]" /> dimensional
            </span>
            <span className="inline-flex items-center gap-1 rounded border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-white/85">
              <span className="h-2 w-2 rounded-full bg-[#d97706]" /> log/event
            </span>
            <span className="inline-flex items-center gap-1 rounded border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-white/85">
              <span className="h-2 w-2 rounded-full bg-[#4b5563]" /> unknown type
            </span>
            <span className="mx-0.5 h-3 w-px bg-white/15" />
            <span className="inline-flex items-center gap-1 rounded border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-white/85">
              <span className="h-0.5 w-3 rounded-full bg-[#6b7280]" /> FK / inferred
            </span>
            <span className="inline-flex items-center gap-1 rounded border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-white/85">
              <span className="h-0.5 w-3 rounded-full bg-[#f59e0b]" /> semantic
            </span>
          </div>
          <div
            className="ml-auto inline-flex rounded-lg border border-white/15 bg-[#151822] p-1 gap-0.5"
            role="group"
            aria-label="Graph, table, or diagram view"
          >
            <button
              type="button"
              onClick={() => {
                if (graphViewMode === 'graph') return;
                autoSelectFirstTablePendingRef.current = false;
                setGraphViewMode('graph');
                setEditFocusTable(null);
                setEditNeighbourJoins(null);
                setEditTablesRows([]);
                setEditTablesPage(1);
                setEditTablesHasMore(false);
                setEditTablesTotal(0);
                setEditTableSearchInput('');
                setEditTableSearchQuery('');
                setEditJoinsError(null);
                setSelectedNode(null);
                if (networkRef.current) networkRef.current.unselectAll();
                if (nodesRef.current && edgesRef.current) {
                  nodesRef.current.update(
                    nodesRef.current.get().map((node) => ({ id: node.id, hidden: false }))
                  );
                  edgesRef.current.update(
                    edgesRef.current.get().map((edge) => ({ id: edge.id, hidden: false }))
                  );
                }
              }}
              className={`rounded-md px-3 py-2 text-sm transition-colors ${
                graphViewMode === 'graph'
                  ? 'bg-[#8E51FF]/40 text-white shadow-sm'
                  : 'text-white/65 hover:bg-white/[0.07] hover:text-white'
              }`}
            >
              Graph
            </button>
            <button
              type="button"
              onClick={() => {
                if (graphViewMode === 'table') return;
                autoSelectFirstTablePendingRef.current = true;
                setGraphViewMode('table');
                setSelectedNode(null);
                if (networkRef.current) networkRef.current.unselectAll();
                if (nodesRef.current && edgesRef.current) {
                  nodesRef.current.update(
                    nodesRef.current.get().map((node) => ({ id: node.id, hidden: false }))
                  );
                  edgesRef.current.update(
                    edgesRef.current.get().map((edge) => ({ id: edge.id, hidden: false }))
                  );
                }
              }}
              className={`rounded-md px-3 py-2 text-sm transition-colors ${
                graphViewMode === 'table'
                  ? 'bg-[#8E51FF]/40 text-white shadow-sm'
                  : 'text-white/65 hover:bg-white/[0.07] hover:text-white'
              }`}
            >
              Table
            </button>
            <button
              type="button"
              onClick={() => {
                if (graphViewMode === 'diagram') return;
                autoSelectFirstTablePendingRef.current = false;
                setGraphViewMode('diagram');
                setEditFocusTable(null);
                setEditNeighbourJoins(null);
                setEditTablesRows([]);
                setEditTablesPage(1);
                setEditTablesHasMore(false);
                setEditTablesTotal(0);
                setEditTableSearchInput('');
                setEditTableSearchQuery('');
                setEditJoinsError(null);
                setSelectedNode(null);
                setIsAddConnectionMode(false);
                setIsRemoveConnectionMode(false);
                setAddConnectionSourceNode(null);
                setRemoveConnectionSourceNode(null);
                if (networkRef.current) networkRef.current.unselectAll();
              }}
              className={`rounded-md px-3 py-2 text-sm transition-colors ${
                graphViewMode === 'diagram'
                  ? 'bg-[#8E51FF]/40 text-white shadow-sm'
                  : 'text-white/65 hover:bg-white/[0.07] hover:text-white'
              }`}
            >
              Diagram
            </button>
          </div>
          {isEditMode && selectedNode && (
            <>
              <button
                type="button"
                onClick={handleAddConnection}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-[#8E51FF]/20 transition-colors text-sm"
              >
                {isAddConnectionMode ? 'Select target table…' : 'Add join'}
              </button>
              <button
                type="button"
                onClick={handleRemoveConnection}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-[#8E51FF]/20 transition-colors text-sm"
              >
                {isRemoveConnectionMode ? 'Select connected table…' : 'Remove join'}
              </button>
            </>
          )}
          {isEditMode && isRemoveConnectionMode && (
            <button
              type="button"
              onClick={cancelRemoveConnectionMode}
              className="px-3 py-2 rounded-md border border-red-400/35 bg-red-500/10 hover:bg-red-500/20 text-red-200 transition-colors text-sm"
            >
              Cancel remove
            </button>
          )}
          
        </div>
        {isEditMode && isAddConnectionMode && addConnectionSourceNode && (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <div className="relative w-72">
              <input
                value={addConnectionTargetInput}
                onChange={(e) => {
                  setAddConnectionTargetInput(e.target.value);
                  setShowAddTargetSuggestions(true);
                }}
                onFocus={() => {
                  setShowAddTargetSuggestions(true);
                  setIsTypingInInput(true);
                }}
                onBlur={() => {
                  setTimeout(() => setShowAddTargetSuggestions(false), 120);
                  setIsTypingInInput(false);
                }}
                placeholder={`Search target for ${addConnectionSourceNode || 'selected node'}...`}
                className="w-full px-3 py-2 rounded-md bg-[#1a1d27] border border-white/15 text-sm text-white placeholder:text-white/40 focus:outline-none focus:border-[#8E51FF]"
              />
              {showAddTargetSuggestions && filteredAddTargetSuggestions.length > 0 && (
                <div className="absolute z-20 mt-1 w-full max-h-56 overflow-y-auto rounded-md border border-white/15 bg-[#171a24] shadow-xl">
                  {filteredAddTargetSuggestions.map((name) => (
                    <button
                      key={`add-target-suggestion-${name}`}
                      type="button"
                      onMouseDown={(e) => {
                        // Prevent input blur before selection applies
                        e.preventDefault();
                        setAddConnectionTargetInput(name);
                        setShowAddTargetSuggestions(false);
                      }}
                      className="w-full text-left px-3 py-2 text-sm text-white/90 hover:bg-[#8E51FF]/18"
                    >
                      {name}
                    </button>
                  ))}
                </div>
              )}
            </div>
            <button
              type="button"
              onClick={handleAddConnectionFromInput}
              className="px-3 py-2 rounded-md border border-[#8E51FF]/45 bg-[#8E51FF]/14 hover:bg-[#8E51FF]/24 transition-colors text-sm text-[#E9D9FF]"
            >
              Connect Searched Node
            </button>
            <button
              type="button"
              onClick={() => {
                setIsAddConnectionMode(false);
                setAddConnectionSourceNode(null);
                setAddConnectionTargetInput('');
                setShowAddTargetSuggestions(false);
                showToast('GENERIC_INFO', 'Add connection mode cancelled.');
              }}
              className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 transition-colors text-sm"
            >
              Cancel
            </button>
          </div>
        )}
          </div>

          <div className="relative flex-1 min-h-0">
            {isDiagramMode ? (
              <div className="relative h-full min-h-[480px]">
                <SchemaDiagramCanvas
                  diagram={graphJson?.diagram ?? null}
                  connectionId={resolvedConnectionId}
                  onRefresh={() => {
                    setFetchLoading(true);
                    loadGraph()
                      .catch((err) =>
                        setFetchError({
                          status: err?.status ?? null,
                          message: err?.message || 'Failed to load graph',
                        })
                      )
                      .finally(() => setFetchLoading(false));
                  }}
                  onTableSelect={(name) => setSelectedNode(name)}
                  externalDetailPanel={Boolean(onNodeSelect)}
                  onDetailSelectionChange={onNodeSelect ? setDiagramDetailSelection : undefined}
                />
              </div>
            ) : (
            <div className="relative h-full min-h-[480px]">
          <div
            ref={containerRef}
            className="graph-canvas rounded-xl border border-white/10 bg-[#151822] overflow-hidden h-full cursor-grab active:cursor-grabbing"
          />
          {isEditMode && !editFocusTable && (
            <div className="pointer-events-none absolute inset-0 z-[5] flex items-center justify-center rounded-xl bg-[#151822]/92">
              <p className="max-w-sm px-6 text-center text-sm text-white/55">
                Select a table from the list to load its joins and neighbourhood.
              </p>
            </div>
          )}
          {isEditMode && editFocusTable && editJoinsLoading && (
            <div className="absolute inset-0 z-[5] flex items-center justify-center rounded-xl bg-[#151822]/92">
              <div className="flex items-center gap-3 text-white/85">
                <div className="h-5 w-5 animate-spin rounded-full border-2 border-white/30 border-t-white" />
                <span className="text-sm">Loading joins…</span>
              </div>
            </div>
          )}
          {isEditMode && editFocusTable && editJoinsError && (
            <div className="absolute bottom-3 left-3 right-3 z-[6] rounded-md border border-red-400/35 bg-[#1f1018]/95 px-3 py-2 text-xs text-red-100">
              {editJoinsError}
            </div>
          )}
          {isGraphLoading && (
            <div className="absolute inset-0 z-10 flex items-center justify-center rounded-xl bg-[#151822]/95">
              <div className="flex items-center gap-3 text-white/80">
                <div className="h-5 w-5 animate-spin rounded-full border-2 border-white/30 border-t-white" />
                <span className="text-sm">Loading graph...</span>
              </div>
            </div>
          )}
          <div className="absolute right-4 top-4 z-20 flex flex-col gap-2">
            <button type="button" onClick={handleZoomIn}
              className="h-9 w-9 rounded-md border border-white/15 bg-[#111521]/90 hover:bg-[#8E51FF]/20 text-white text-lg leading-none"
              title="Zoom In">+</button>
            <button type="button" onClick={handleZoomOut}
              className="h-9 w-9 rounded-md border border-white/15 bg-[#111521]/90 hover:bg-[#8E51FF]/20 text-white text-lg leading-none"
              title="Zoom Out">-</button>
            {isEditMode && (
              <button type="button" onClick={handleResetGraph}
                className="h-9 w-9 rounded-md border border-white/15 bg-[#111521]/90 hover:bg-[#8E51FF]/20 text-white text-sm"
                title="Reset Graph">R</button>
            )}
            <button type="button" onClick={handleFitView}
              className="h-9 w-9 rounded-md border border-white/15 bg-[#111521]/90 hover:bg-[#8E51FF]/20 text-white text-sm"
              title="Fit View">F</button>
          </div>
            </div>
            )}
          </div>
        </div>
      </div>
      {pendingAddConnection && (
        <div className="absolute inset-0 z-40 flex items-center justify-center bg-black/50">
          <div className="w-full max-w-md rounded-xl border border-white/10 bg-[#151822] p-5 shadow-2xl">
            <h3 className="text-base font-semibold text-white">Add Connection</h3>
            <p className="mt-2 text-sm text-white/80">
              Do you want to add connection from
              <span className="text-[#C4A7FF]"> {pendingAddConnection.source} </span>
              to
              <span className="text-[#C4A7FF]"> {pendingAddConnection.target}</span>?
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={cancelAddConnection}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={confirmAddConnection}
                className="px-3 py-2 rounded-md border border-[#8E51FF]/45 bg-[#8E51FF]/14 hover:bg-[#8E51FF]/24 text-sm text-[#E9D9FF]"
              >
                Yes, Add Connection
              </button>
            </div>
          </div>
        </div>
      )}
      {pendingRemoveConnection && (
        <div className="absolute inset-0 z-40 flex items-center justify-center bg-black/50">
          <div className="w-full max-w-md rounded-xl border border-white/10 bg-[#151822] p-5 shadow-2xl">
            <h3 className="text-base font-semibold text-white">Remove Connection</h3>
            <p className="mt-2 text-sm text-white/80">
              Do you want to remove connection from
              <span className="text-[#C4A7FF]"> {pendingRemoveConnection.source} </span>
              to
              <span className="text-[#C4A7FF]"> {pendingRemoveConnection.target}</span>?
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={cancelRemoveConnection}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={confirmRemoveConnection}
                className="px-3 py-2 rounded-md border border-red-400/35 bg-red-500/10 hover:bg-red-500/20 text-sm text-red-200"
              >
                Yes, Remove
              </button>
            </div>
          </div>
        </div>
      )}
      {pendingRemoveNode && (
        <div className="absolute inset-0 z-40 flex items-center justify-center bg-black/50">
          <div className="w-full max-w-md rounded-xl border border-white/10 bg-[#151822] p-5 shadow-2xl">
            <h3 className="text-base font-semibold text-white">Remove Node</h3>
            <p className="mt-2 text-sm text-white/80">
              Do you want to remove the node
              <span className="text-[#C4A7FF]"> {pendingRemoveNode}</span>?
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={cancelRemoveNode}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={confirmRemoveNode}
                className="px-3 py-2 rounded-md border border-red-400/35 bg-red-500/10 hover:bg-red-500/20 text-sm text-red-200"
              >
                Yes, Remove Node
              </button>
            </div>
          </div>
        </div>
      )}
      {joinCreateOpen && joinCreatePair && (
        <div className="absolute inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
          <div
            className="w-full max-w-lg rounded-xl border border-white/10 bg-[#151822] p-5 shadow-2xl max-h-[90vh] overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-labelledby="join-create-title"
          >
            <h3 id="join-create-title" className="text-base font-semibold text-white">
              Define join
            </h3>
            <p className="mt-1 text-sm text-white/60">
              <span className="text-[#C4A7FF]">{joinCreatePair.leftTable}</span>
              <span className="mx-1 text-white/35">→</span>
              <span className="text-[#C4A7FF]">{joinCreatePair.rightTable}</span>
              <span className="text-white/40"> (saved as outgoing from the left table)</span>
            </p>
            <div className="mt-4 grid gap-3 sm:grid-cols-2">
              <label className="block text-xs text-white/55">
                Left column ({joinCreatePair.leftTable})
                <select
                  value={joinCreateForm.left_column}
                  onChange={(e) => setJoinCreateForm((f) => ({ ...f, left_column: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  <option value="">Select…</option>
                  {columnNamesForTable(graphJson, joinCreatePair.leftTable).map((c) => (
                    <option key={`jl-${c}`} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-white/55">
                Right column ({joinCreatePair.rightTable})
                <select
                  value={joinCreateForm.right_column}
                  onChange={(e) => setJoinCreateForm((f) => ({ ...f, right_column: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  <option value="">Select…</option>
                  {columnNamesForTable(graphJson, joinCreatePair.rightTable).map((c) => (
                    <option key={`jr-${c}`} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-white/55">
                Join type
                <select
                  value={joinCreateForm.join_type}
                  onChange={(e) => setJoinCreateForm((f) => ({ ...f, join_type: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  {JOIN_TYPES.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-white/55">
                Edge type
                <select
                  value={joinCreateForm.edge_type}
                  onChange={(e) => setJoinCreateForm((f) => ({ ...f, edge_type: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  {EDGE_TYPES.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <label className="mt-3 block text-xs text-white/55">
              Description (optional)
              <input
                value={joinCreateForm.join_desc}
                onChange={(e) => setJoinCreateForm((f) => ({ ...f, join_desc: e.target.value }))}
                className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                placeholder="Why this join exists…"
              />
            </label>
            <div className="mt-5 flex justify-end gap-2">
              <button
                type="button"
                disabled={joinCreateSaving}
                onClick={() => {
                  setJoinCreateOpen(false);
                  setJoinCreatePair(null);
                  setJoinCreateWarning(null);
                }}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={joinCreateSaving || !joinCreateForm.left_column || !joinCreateForm.right_column}
                onClick={() => void submitJoinCreate(false)}
                className="px-3 py-2 rounded-md border border-[#8E51FF]/45 bg-[#8E51FF]/14 hover:bg-[#8E51FF]/24 text-sm text-[#E9D9FF] disabled:opacity-50"
              >
                {joinCreateSaving ? 'Saving…' : 'Save join'}
              </button>
            </div>
          </div>
        </div>
      )}
      {joinCreateWarning && (
        <div className="absolute inset-0 z-[60] flex items-center justify-center bg-black/55 p-4">
          <div className="w-full max-w-md rounded-xl border border-amber-500/30 bg-[#1a1624] p-5 shadow-2xl">
            <h3 className="text-base font-semibold text-amber-100">Compatibility warning</h3>
            <p className="mt-2 text-sm text-amber-100/85 leading-relaxed">{joinCreateWarning.message}</p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setJoinCreateWarning(null)}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => {
                  setJoinCreateWarning(null);
                  void submitJoinCreate(true);
                }}
                className="px-3 py-2 rounded-md border border-amber-500/40 bg-amber-500/15 hover:bg-amber-500/25 text-sm text-amber-100"
              >
                Yes, save anyway
              </button>
            </div>
          </div>
        </div>
      )}
      {joinEditContext && joinEditForm && (
        <div className="absolute inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
          <div
            className="w-full max-w-lg rounded-xl border border-white/10 bg-[#151822] p-5 shadow-2xl max-h-[90vh] overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
          >
            <h3 className="text-base font-semibold text-white">Edit join</h3>
            <p className="mt-1 text-xs text-white/50 font-mono break-all">{joinEditContext.join?.join_id}</p>
            <p className="mt-2 text-sm text-white/60">
              Owner table: <span className="text-[#C4A7FF]">{joinEditContext.join.left_table}</span>
            </p>
            <div className="mt-4 grid gap-3 sm:grid-cols-2">
              <label className="block text-xs text-white/55 sm:col-span-2">
                Right table
                <select
                  value={joinEditForm.right_table}
                  onChange={(e) => setJoinEditForm((f) => ({ ...f, right_table: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  {nodeNameSuggestions.map((name) => (
                    <option key={`rt-${name}`} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-white/55">
                Left column
                <select
                  value={joinEditForm.left_column}
                  onChange={(e) => setJoinEditForm((f) => ({ ...f, left_column: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  {columnNamesForTable(graphJson, joinEditContext.join.left_table).map((c) => (
                    <option key={`el-${c}`} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-white/55">
                Right column
                <select
                  value={joinEditForm.right_column}
                  onChange={(e) => setJoinEditForm((f) => ({ ...f, right_column: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  {columnNamesForTable(graphJson, joinEditForm.right_table).map((c) => (
                    <option key={`er-${c}`} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-white/55">
                Join type
                <select
                  value={joinEditForm.join_type}
                  onChange={(e) => setJoinEditForm((f) => ({ ...f, join_type: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  {JOIN_TYPES.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-white/55">
                Edge type
                <select
                  value={joinEditForm.edge_type}
                  onChange={(e) => setJoinEditForm((f) => ({ ...f, edge_type: e.target.value }))}
                  className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
                >
                  {EDGE_TYPES.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <label className="mt-3 block text-xs text-white/55">
              Description
              <input
                value={joinEditForm.join_desc}
                onChange={(e) => setJoinEditForm((f) => ({ ...f, join_desc: e.target.value }))}
                className="mt-1 w-full rounded-md border border-white/15 bg-[#1a1d27] px-2 py-2 text-sm text-white"
              />
            </label>
            <div className="mt-5 flex justify-end gap-2">
              <button
                type="button"
                disabled={joinEditSaving}
                onClick={() => {
                  setJoinEditContext(null);
                  setJoinEditForm(null);
                  setJoinEditWarning(null);
                }}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={joinEditSaving}
                onClick={() => void submitJoinEdit(false)}
                className="px-3 py-2 rounded-md border border-[#8E51FF]/45 bg-[#8E51FF]/14 hover:bg-[#8E51FF]/24 text-sm text-[#E9D9FF] disabled:opacity-50"
              >
                {joinEditSaving ? 'Saving…' : 'Update join'}
              </button>
            </div>
          </div>
        </div>
      )}
      {joinEditWarning && (
        <div className="absolute inset-0 z-[60] flex items-center justify-center bg-black/55 p-4">
          <div className="w-full max-w-md rounded-xl border border-amber-500/30 bg-[#1a1624] p-5 shadow-2xl">
            <h3 className="text-base font-semibold text-amber-100">Compatibility warning</h3>
            <p className="mt-2 text-sm text-amber-100/85 leading-relaxed">{joinEditWarning.message}</p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setJoinEditWarning(null)}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => {
                  setJoinEditWarning(null);
                  void submitJoinEdit(true);
                }}
                className="px-3 py-2 rounded-md border border-amber-500/40 bg-amber-500/15 hover:bg-amber-500/25 text-sm text-amber-100"
              >
                Yes, save anyway
              </button>
            </div>
          </div>
        </div>
      )}
      {deleteJoinPicker && (
        <div className="absolute inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
          <div className="w-full max-w-lg rounded-xl border border-white/10 bg-[#151822] p-5 shadow-2xl">
            <h3 className="text-base font-semibold text-white">Choose join to remove</h3>
            <p className="mt-1 text-sm text-white/60">
              Multiple joins exist between{' '}
              <span className="text-[#C4A7FF]">{deleteJoinPicker.source}</span> and{' '}
              <span className="text-[#C4A7FF]">{deleteJoinPicker.target}</span>.
            </p>
            <ul className="mt-3 max-h-56 space-y-2 overflow-y-auto">
              {deleteJoinPicker.joins.map((j) => (
                <li key={j.join_id}>
                  <label className="flex cursor-pointer items-start gap-2 rounded-md border border-white/10 bg-white/5 p-2 text-sm hover:bg-white/10">
                    <input
                      type="radio"
                      name="pick-join-del"
                      checked={deleteJoinSelectedId === j.join_id}
                      onChange={() => setDeleteJoinSelectedId(j.join_id)}
                      className="mt-1"
                    />
                    <span className="text-white/85">
                      <span className="font-mono text-[11px] text-white/45">{j.join_id}</span>
                      <br />
                      {j.join_sql || `${j.left_table}.${j.left_column} = ${j.right_table}.${j.right_column}`}
                    </span>
                  </label>
                </li>
              ))}
            </ul>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                disabled={deleteJoinSaving}
                onClick={() => {
                  setDeleteJoinPicker(null);
                  setDeleteJoinSelectedId(null);
                }}
                className="px-3 py-2 rounded-md border border-white/15 bg-white/5 hover:bg-white/10 text-sm"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={deleteJoinSaving || !deleteJoinSelectedId}
                onClick={() => {
                  const j = deleteJoinPicker.joins.find((x) => x.join_id === deleteJoinSelectedId);
                  if (j) void executeDeleteJoin(j);
                }}
                className="px-3 py-2 rounded-md border border-red-400/35 bg-red-500/10 hover:bg-red-500/20 text-sm text-red-200 disabled:opacity-50"
              >
                {deleteJoinSaving ? 'Deleting…' : 'Delete selected'}
              </button>
            </div>
          </div>
        </div>
      )}
      <style>{`
        .graph-canvas .vis-network,
        .graph-canvas canvas {
          cursor: grab;
        }
        .graph-canvas:active .vis-network,
        .graph-canvas:active canvas {
          cursor: grabbing;
        }
      `}</style>
    </div>
  );
};

export default FinalGraphPage;
