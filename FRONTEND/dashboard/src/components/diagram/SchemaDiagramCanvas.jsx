import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Background,
  Controls,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  useEdgesState,
  useNodesState,
  useReactFlow,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import TableNode from './TableNode';
import DiagramSidebar from './DiagramSidebar';
import DiagramDetailPanel from './DiagramDetailPanel';
import {
  applyCardModeHandles,
  buildDiagramElements,
} from './buildDiagramElements';
import {
  CARD_COLLAPSED,
  DEFAULT_FILTERS,
  columnsForCardMode,
  expandNeighborhoodWithDeclared,
  filterRelationships,
  indexDiagram,
  loadSavedPositions,
  relationshipStroke,
  resolveVerticalOverlaps,
  savePositions,
  topTablesByRelationships,
} from './diagramModel';

const nodeTypes = { databaseTable: TableNode };

/** Cap canvas nodes for perf + readability; full diagram stays in memory. */
const CANVAS_TABLE_LIMIT = 20;

const SchemaDiagramInner = ({
  diagram,
  connectionId,
  connectionType = null,
  onRefresh,
  onTableSelect,
  externalDetailPanel = false,
  onDetailSelectionChange,
}) => {
  const { fitView, getNodes } = useReactFlow();
  const indexed = useMemo(() => indexDiagram(diagram), [diagram]);
  const {
    tables,
    relationships: allRelationships,
    warnings,
    source,
    summary,
    tablesById,
    knowledgeById,
    adjacency,
  } = indexed;

  const cardModesRef = useRef(new Map());
  const setCardModeRef = useRef(null);
  const positionsDirtyRef = useRef(false);
  const skipOverviewFitRef = useRef(false);

  const [search, setSearch] = useState('');
  const [filters, setFilters] = useState(DEFAULT_FILTERS);
  const [fullSchema, setFullSchema] = useState(false);
  /** When set, canvas shows this table's neighbourhood (capped) instead of global top-N. */
  const [focusTableId, setFocusTableId] = useState(null);
  const [selectedTableId, setSelectedTableId] = useState(null);
  const [selectedColumn, setSelectedColumn] = useState(null);
  const [selectedRelationship, setSelectedRelationship] = useState(null);
  const [showMiniMap, setShowMiniMap] = useState(false);

  const graphVersion = source.graph_version || source.graph_checksum || 'v';

  const topTwentyIds = useMemo(() => {
    return new Set(topTablesByRelationships(tables, CANVAS_TABLE_LIMIT).map((t) => t.id));
  }, [tables]);

  const filteredRels = useMemo(
    () => filterRelationships(allRelationships, filters),
    [allRelationships, filters]
  );

  const visibleTableIds = useMemo(() => {
    if (fullSchema) return null; // all tables

    // Focus mode: selected table + 1-hop neighbours, hard-capped at CANVAS_TABLE_LIMIT
    if (focusTableId && tablesById.has(focusTableId)) {
      const focus = tablesById.get(focusTableId);
      const neigh = expandNeighborhoodWithDeclared(focus, adjacency, 1);
      if (neigh.size <= CANVAS_TABLE_LIMIT) return neigh;
      // Prefer focus + highest-degree neighbours
      const ranked = [...neigh]
        .filter((id) => id !== focusTableId)
        .map((id) => ({
          id,
          count: adjacency.get(id)?.size || 0,
        }))
        .sort((a, b) => b.count - a.count)
        .slice(0, CANVAS_TABLE_LIMIT - 1)
        .map((x) => x.id);
      return new Set([focusTableId, ...ranked]);
    }

    // Default: top 20 most-connected tables
    return topTwentyIds;
  }, [fullSchema, focusTableId, tablesById, adjacency, topTwentyIds]);

  const savedPositions = useMemo(
    () => loadSavedPositions(connectionId, graphVersion),
    [connectionId, graphVersion]
  );

  const { builtNodes, builtEdges } = useMemo(() => {
    if (visibleTableIds && visibleTableIds.size === 0) {
      return { builtNodes: [], builtEdges: [] };
    }
    const posMap = new Map(Object.entries(savedPositions));
    const hasSaved = posMap.size > 0;
    const { nodes, edges } = buildDiagramElements({
      tables,
      relationships: filteredRels,
      cardModes: cardModesRef.current,
      visibleTableIds,
      positions: hasSaved ? posMap : null,
      focusTableId: focusTableId || null,
    });
    return { builtNodes: nodes, builtEdges: edges };
  }, [tables, filteredRels, visibleTableIds, focusTableId, savedPositions]);

  const [nodes, setNodes, onNodesChange] = useNodesState([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState([]);

  const withHandlers = useCallback(
    (list) =>
      list.map((n) => ({
        ...n,
        data: {
          ...n.data,
          onSetCardMode: (...args) => setCardModeRef.current?.(...args),
        },
      })),
    []
  );

  useEffect(() => {
    cardModesRef.current = new Map();
    setNodes(withHandlers(builtNodes));
    setEdges(builtEdges);
    setSelectedColumn(null);
    setSelectedRelationship(null);
    if (skipOverviewFitRef.current) {
      skipOverviewFitRef.current = false;
      return undefined;
    }
    const t = requestAnimationFrame(() => {
      const targetId = focusTableId || selectedTableId;
      if (targetId) {
        requestAnimationFrame(() => {
          const subset = getNodes().filter((n) => n.id === targetId);
          if (subset.length) {
            fitView({
              nodes: subset,
              padding: 0.12,
              duration: 280,
              maxZoom: 1.55,
              minZoom: 1.0,
            });
            return;
          }
          fitView({ padding: 0.22, duration: 220, maxZoom: 0.95, minZoom: 0.12 });
        });
        return;
      }
      fitView({ padding: 0.22, duration: 220, maxZoom: 0.95, minZoom: 0.12 });
    });
    return () => cancelAnimationFrame(t);
  }, [builtNodes, builtEdges, focusTableId, selectedTableId, setNodes, setEdges, fitView, withHandlers, getNodes]);

  const persistPositions = useCallback(() => {
    if (!positionsDirtyRef.current) return;
    const map = {};
    getNodes().forEach((n) => {
      map[n.id] = { x: n.position.x, y: n.position.y };
    });
    savePositions(connectionId, graphVersion, map);
    positionsDirtyRef.current = false;
  }, [connectionId, getNodes, graphVersion]);

  const onNodeDragStop = useCallback(() => {
    positionsDirtyRef.current = true;
    persistPositions();
  }, [persistPositions]);

  const zoomToTable = useCallback(
    (tableId) => {
      if (!tableId) return;
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          const subset = getNodes().filter((n) => n.id === tableId);
          if (!subset.length) return;
          fitView({
            nodes: subset,
            padding: 0.12,
            duration: 300,
            maxZoom: 1.55,
            minZoom: 1.0,
          });
        });
      });
    },
    [fitView, getNodes]
  );

  const centerOnIds = useCallback(
    (ids) => {
      if (ids.size === 1) {
        zoomToTable([...ids][0]);
        return;
      }
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          const subset = getNodes().filter((n) => ids.has(n.id));
          if (!subset.length) return;
          fitView({
            nodes: subset,
            padding: 0.35,
            duration: 300,
            maxZoom: 1.05,
            minZoom: 0.35,
          });
        });
      });
    },
    [fitView, getNodes, zoomToTable]
  );

  /** Fit all cards currently on the canvas (top 20 / focus set / full). */
  const fitCanvasOverview = useCallback(() => {
    const all = getNodes();
    if (!all.length) return;
    fitView({
      nodes: all,
      padding: 0.22,
      duration: 280,
      maxZoom: 0.95,
      minZoom: 0.12,
    });
  }, [fitView, getNodes]);

  /** Clear isolate styling, collapse cards, then overview-fit. */
  const handleFit = useCallback(() => {
    cardModesRef.current = new Map();
    setSelectedTableId(null);
    setSelectedColumn(null);
    setSelectedRelationship(null);
    setNodes((curr) => {
      const updated = curr.map((n) => ({
        ...n,
        selected: false,
        data: {
          ...n.data,
          muted: false,
          cardMode: CARD_COLLAPSED,
          columns: [],
          onSetCardMode: (...args) => setCardModeRef.current?.(...args),
        },
      }));
      return resolveVerticalOverlaps(updated, { gap: 32 });
    });
    setEdges((curr) => {
      const cleared = curr.map((e) => ({
        ...e,
        hidden: false,
        style: { ...relationshipStroke(e.data?.relationship), strokeOpacity: 0.85 },
      }));
      return applyCardModeHandles(cleared, cardModesRef.current);
    });
    onTableSelect?.(null);
    requestAnimationFrame(() => fitCanvasOverview());
  }, [fitCanvasOverview, onTableSelect, setEdges, setNodes]);

  const applyIsolate = useCallback(
    (tableId, { recenter = true } = {}) => {
      if (!tableId) {
        // Leaving focus → collapse every open card
        cardModesRef.current = new Map();
        setSelectedTableId(null);
        setSelectedColumn(null);
        setSelectedRelationship(null);
        setNodes((curr) => {
          const updated = curr.map((n) => ({
            ...n,
            selected: false,
            data: {
              ...n.data,
              muted: false,
              cardMode: CARD_COLLAPSED,
              columns: [],
              onSetCardMode: (...args) => setCardModeRef.current?.(...args),
            },
          }));
          return resolveVerticalOverlaps(updated, { gap: 32 });
        });
        setEdges((curr) => {
          const cleared = curr.map((e) => ({
            ...e,
            hidden: false,
            style: { ...relationshipStroke(e.data?.relationship), strokeOpacity: 0.85 },
          }));
          return applyCardModeHandles(cleared, cardModesRef.current);
        });
        onTableSelect?.(null);
        return;
      }

      const connectedNodes = new Set([tableId]);
      const connectedEdges = new Set();
      edges.forEach((e) => {
        if (e.source === tableId || e.target === tableId) {
          connectedNodes.add(e.source);
          connectedNodes.add(e.target);
          connectedEdges.add(e.id);
        }
      });

      setSelectedTableId(tableId);
      setSelectedColumn(null);
      setSelectedRelationship(null);
      setNodes((curr) =>
        curr.map((n) => ({
          ...n,
          selected: n.id === tableId,
          data: {
            ...n.data,
            muted: !connectedNodes.has(n.id),
            onSetCardMode: (...args) => setCardModeRef.current?.(...args),
          },
        }))
      );
      setEdges((curr) =>
        curr.map((e) => {
          const on = connectedEdges.has(e.id);
          const stroke = relationshipStroke(e.data?.relationship);
          return {
            ...e,
            hidden: !on,
            style: {
              ...stroke,
              strokeOpacity: on ? 0.95 : 0.05,
              strokeWidth: on ? 2 : stroke.strokeWidth,
            },
          };
        })
      );
      onTableSelect?.(tablesById.get(tableId)?.name || tableId);
      if (recenter) zoomToTable(tableId);
    },
    [onTableSelect, setEdges, setNodes, tablesById, zoomToTable]
  );

  const setCardMode = useCallback(
    (tableId, next) => {
      cardModesRef.current.set(tableId, next);

      const table = tablesById.get(tableId);
      setNodes((curr) => {
        const updated = curr.map((n) => {
          if (n.id !== tableId) return n;
          return {
            ...n,
            data: {
              ...n.data,
              cardMode: next,
              columns: columnsForCardMode(table, next),
              onSetCardMode: (...args) => setCardModeRef.current?.(...args),
            },
          };
        });
        return resolveVerticalOverlaps(updated, { gap: 32 });
      });
      setEdges((curr) => applyCardModeHandles(curr, cardModesRef.current));
      applyIsolate(tableId, { recenter: false });

      window.setTimeout(() => {
        setNodes((curr) => resolveVerticalOverlaps(curr, { gap: 32 }));
        zoomToTable(tableId);
        positionsDirtyRef.current = true;
        persistPositions();
      }, next === CARD_COLLAPSED ? 40 : 80);
    },
    [
      applyIsolate,
      persistPositions,
      setEdges,
      setNodes,
      tablesById,
      zoomToTable,
    ]
  );

  setCardModeRef.current = setCardMode;

  const selectFocusFromSidebar = useCallback(
    (tableId) => {
      setSelectedColumn(null);
      setSelectedRelationship(null);

      const onCanvas = visibleTableIds == null || visibleTableIds.has(tableId);
      if (!fullSchema && !onCanvas) {
        skipOverviewFitRef.current = true;
        setFocusTableId(tableId);
      }

      setSelectedTableId(tableId);
      onTableSelect?.(tablesById.get(tableId)?.name || tableId);

      // Isolate + zoom after nodes settle (focus change rebuilds canvas)
      window.setTimeout(() => {
        applyIsolate(tableId, { recenter: true });
      }, onCanvas ? 0 : 60);
    },
    [applyIsolate, fullSchema, onTableSelect, tablesById, visibleTableIds]
  );

  const onNodeClick = useCallback(
    (_e, node) => {
      applyIsolate(node.id, { recenter: true });
    },
    [applyIsolate]
  );

  const onNodeDoubleClick = useCallback((_e, node) => {
    setFullSchema(false);
    setFocusTableId(node.id);
    setSelectedTableId(node.id);
  }, []);

  const onEdgeClick = useCallback(
    (_e, edge) => {
      const rel = edge.data?.relationship;
      if (!rel) return;
      setSelectedRelationship(rel);
      setSelectedColumn(null);
      setSelectedTableId(null);
    },
    []
  );

  const onPaneClick = useCallback(() => {
    applyIsolate(null);
  }, [applyIsolate]);

  const selectedTable = selectedTableId ? tablesById.get(selectedTableId) : null;

  const detailActionsRef = useRef({});
  detailActionsRef.current = {
    selectColumn: (c) => {
      setSelectedColumn(c);
      setSelectedRelationship(null);
    },
    selectRelationship: (r) => {
      setSelectedRelationship(r);
      setSelectedColumn(null);
    },
    clearDetail: () => {
      setSelectedColumn(null);
      setSelectedRelationship(null);
      if (!selectedTableId) applyIsolate(null);
    },
  };

  useEffect(() => {
    if (!externalDetailPanel || !onDetailSelectionChange) return;
    onDetailSelectionChange({
      table: selectedRelationship && !selectedTable ? null : selectedTable,
      column: selectedColumn,
      relationship: selectedRelationship,
      relationships: filteredRels,
      knowledgeById,
      actions: detailActionsRef.current,
    });
  }, [
    externalDetailPanel,
    onDetailSelectionChange,
    selectedTable,
    selectedColumn,
    selectedRelationship,
    filteredRels,
    knowledgeById,
  ]);

  if (!diagram) {
    return (
      <div className="flex h-full items-center justify-center rounded-xl border border-white/10 bg-[#151822] p-6">
        <div className="max-w-md text-center space-y-2">
          <p className="text-sm font-medium text-white/90">No diagram contract</p>
          <p className="text-xs text-white/50 leading-relaxed">
            This graph response has no <code className="text-[#C4A7FF]">diagram</code> payload.
            Re-run the KB pipeline so the additive diagram contract is published.
          </p>
          {onRefresh && (
            <button
              type="button"
              onClick={onRefresh}
              className="mt-2 rounded-md border border-white/15 bg-white/5 px-3 py-1.5 text-xs text-white/85 hover:bg-white/10"
            >
              Refresh
            </button>
          )}
        </div>
      </div>
    );
  }

  if (tables.length === 0) {
    return (
      <div className="flex h-full items-center justify-center rounded-xl border border-white/10 bg-[#151822] p-6">
        <p className="text-sm text-white/55">KB graph contains no schema tables.</p>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 w-full flex-col gap-3">
      {/* Header */}
      <div className="flex shrink-0 flex-wrap items-center gap-2 text-xs text-white/70">
        <div className="min-w-0 flex-1">
          <p className="truncate text-sm font-semibold text-white">
            Database diagram
            {source.connection_name ? (
              <span className="font-normal text-white/55">
                {' '}
                · {source.connection_name}
                {source.schema_name ? ` / ${source.schema_name}` : ''}
              </span>
            ) : null}
          </p>
          <p className="mt-0.5 text-[11px] text-white/45">
            {summary.table_count ?? tables.length} tables ·{' '}
            {summary.relationship_count ?? allRelationships.length} relationships
            {summary.knowledge_item_count != null
              ? ` · ${summary.knowledge_item_count} knowledge`
              : ''}
            {source.pipeline_status ? ` · ${source.pipeline_status}` : ''}
            {source.updated_at
              ? ` · updated ${new Date(source.updated_at).toLocaleString()}`
              : ''}
          </p>
        </div>
        {focusTableId && !fullSchema && (
          <button
            type="button"
            onClick={() => {
              applyIsolate(null);
              setFocusTableId(null);
            }}
            className="rounded-md border border-[#8E51FF]/40 bg-[#8E51FF]/15 px-2.5 py-1.5 text-[#e9d9ff]"
          >
            Back to top {CANVAS_TABLE_LIMIT}
          </button>
        )}
        <button
          type="button"
          onClick={() => {
            if (!fullSchema && tables.length > CANVAS_TABLE_LIMIT) {
              const ok = window.confirm(
                `Show all ${tables.length} tables? Canvas stays at top ${CANVAS_TABLE_LIMIT} by default for speed.`
              );
              if (!ok) return;
            }
            setFullSchema((v) => !v);
            if (!fullSchema) setFocusTableId(null);
          }}
          className={`rounded-md border px-2.5 py-1.5 ${
            fullSchema
              ? 'border-amber-400/40 bg-amber-500/15 text-amber-100'
              : 'border-white/15 bg-white/5 text-white/85 hover:bg-white/10'
          }`}
        >
          {fullSchema ? 'Exit full schema' : 'Show all tables'}
        </button>
        <button
          type="button"
          onClick={handleFit}
          className="rounded-md border border-white/15 bg-white/5 px-2.5 py-1.5 text-white/85 hover:bg-white/10"
          title="Clear focus and fit all tables on the canvas"
        >
          Fit
        </button>
        <button
          type="button"
          onClick={() => {
            if (!selectedTableId) {
              fitCanvasOverview();
              return;
            }
            const connected = new Set([selectedTableId]);
            edges.forEach((e) => {
              if (e.source === selectedTableId || e.target === selectedTableId) {
                connected.add(e.source);
                connected.add(e.target);
              }
            });
            centerOnIds(connected);
          }}
          className="rounded-md border border-white/15 bg-white/5 px-2.5 py-1.5 text-white/85 hover:bg-white/10"
          title="Zoom to the selected table and its links"
        >
          Fit selected
        </button>
        <button
          type="button"
          onClick={() => setShowMiniMap((v) => !v)}
          className="rounded-md border border-white/15 bg-white/5 px-2.5 py-1.5 text-white/85 hover:bg-white/10"
        >
          {showMiniMap ? 'Hide map' : 'Map'}
        </button>
        {onRefresh && (
          <button
            type="button"
            onClick={onRefresh}
            className="rounded-md border border-white/15 bg-white/5 px-2.5 py-1.5 text-white/85 hover:bg-white/10"
          >
            Refresh
          </button>
        )}
        <span className="rounded-md border border-white/10 bg-white/5 px-2 py-1 text-white/50">
          {nodes.length}
          {!fullSchema ? ` / ${tables.length}` : ''} on canvas ·{' '}
          {edges.filter((e) => !e.hidden).length} edges
          {focusTableId && !fullSchema ? ' · focus' : !fullSchema ? ` · top ${CANVAS_TABLE_LIMIT}` : ' · full'}
        </span>
      </div>

      <div className="flex min-h-0 flex-1 gap-3">
        <DiagramSidebar
          tables={tables}
          search={search}
          onSearchChange={setSearch}
          filters={filters}
          onFiltersChange={setFilters}
          warnings={warnings}
          selectedTableId={selectedTableId}
          focusTableId={focusTableId}
          onSelectTable={selectFocusFromSidebar}
          resultCount={tables.length}
          canvasCount={nodes.length}
        />

        <div className="relative min-h-0 min-w-0 flex-1 overflow-hidden rounded-xl border border-white/10 bg-[#151822]">
          <ReactFlow
            nodes={nodes}
            edges={edges}
            nodeTypes={nodeTypes}
            colorMode="dark"
            minZoom={0.08}
            maxZoom={1.6}
            onlyRenderVisibleElements
            nodesDraggable
            nodesConnectable={false}
            elementsSelectable
            edgesFocusable
            nodesFocusable={false}
            panOnDrag
            zoomOnScroll
            zoomOnPinch
            elevateNodesOnSelect={false}
            onNodesChange={onNodesChange}
            onEdgesChange={onEdgesChange}
            onNodeClick={onNodeClick}
            onNodeDoubleClick={onNodeDoubleClick}
            onEdgeClick={onEdgeClick}
            onPaneClick={onPaneClick}
            onNodeDragStop={onNodeDragStop}
            proOptions={{ hideAttribution: true }}
            defaultEdgeOptions={{ type: 'straight' }}
          >
            {showMiniMap && nodes.length <= 120 && (
              <MiniMap
                pannable
                zoomable
                nodeStrokeWidth={1}
                nodeColor={(n) => n.data?.color || '#4b5563'}
                style={{ backgroundColor: '#0f131c', border: '1px solid rgba(255,255,255,0.12)' }}
                maskColor="rgba(8, 10, 16, 0.55)"
              />
            )}
            <Controls showInteractive={false} />
            <Background gap={24} size={1} color="#2a3040" />
          </ReactFlow>
          {focusTableId && !fullSchema && (
            <div className="pointer-events-none absolute left-3 top-3 rounded-md border border-[#8E51FF]/35 bg-[#151822]/90 px-2 py-1 text-[10px] text-[#e9d9ff]">
              Focus neighbourhood · capped at {CANVAS_TABLE_LIMIT}
            </div>
          )}
        </div>

        {!externalDetailPanel && (
          <DiagramDetailPanel
            table={selectedRelationship && !selectedTable ? null : selectedTable}
            column={selectedColumn}
            relationship={selectedRelationship}
            relationships={filteredRels}
            knowledgeById={knowledgeById}
            relationshipsApplicable={
              String(connectionType || source?.engine || '').toLowerCase() !== 'mongodb'
              && String(connectionType || source?.engine || '').toLowerCase() !== 'mongo'
            }
            onSelectColumn={(c) => {
              setSelectedColumn(c);
              setSelectedRelationship(null);
            }}
            onSelectRelationship={(r) => {
              setSelectedRelationship(r);
              setSelectedColumn(null);
            }}
            onClose={() => {
              setSelectedColumn(null);
              setSelectedRelationship(null);
              if (!selectedTableId) applyIsolate(null);
            }}
          />
        )}
      </div>

      <style>{`
        .react-flow__controls {
          background: #0f131c;
          border: 1px solid rgba(255, 255, 255, 0.12);
        }
        .react-flow__controls-button {
          background: #171c27;
          border-bottom: 1px solid rgba(255, 255, 255, 0.08);
          color: #e5e7eb;
        }
        .react-flow__edge-text {
          pointer-events: none;
        }
      `}</style>
    </div>
  );
};

const SchemaDiagramCanvas = (props) => (
  <ReactFlowProvider>
    <SchemaDiagramInner {...props} />
  </ReactFlowProvider>
);

export default SchemaDiagramCanvas;
