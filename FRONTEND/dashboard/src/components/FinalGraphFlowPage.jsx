import React, { useCallback, useMemo, useState } from 'react';
import { ReactFlow, Background, Controls, MiniMap, useEdgesState, useNodesState } from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import finalGraph from '../assets/final_graph.json';

const NODE_COLORS = {
  transactional: '#16a34a',
  reference: '#2563eb',
  dimensional: '#7c3aed',
  log_event: '#d97706',
  unknown: '#4b5563',
};

const getPosition = (index, total) => {
  const columns = Math.max(1, Math.ceil(Math.sqrt(total)));
  const x = (index % columns) * 260;
  const y = Math.floor(index / columns) * 110;
  return { x, y };
};

const getNodeStyle = (color, muted = false, selected = false) => ({
  background: color,
  color: '#fff',
  border: selected
    ? '2px solid #f8fafc'
    : muted
      ? '1px solid rgba(255,255,255,0.08)'
      : '1px solid rgba(255,255,255,0.25)',
  borderRadius: '10px',
  fontSize: 11,
  padding: '8px 10px',
  minWidth: 160,
  opacity: muted ? 0.2 : 1,
  boxShadow: selected ? '0 0 0 2px rgba(142,81,255,0.45)' : 'none',
});

const getEdgeStyle = (edgeType, muted = false, selected = false) => ({
  stroke: edgeType === 'semantic' ? '#f59e0b' : '#6b7280',
  strokeOpacity: muted ? 0.08 : 0.8,
  strokeWidth: selected ? 2.2 : 1.2,
});

const FinalGraphFlowPage = () => {
  const { initialNodes, initialEdges } = useMemo(() => {
    const tables = finalGraph?.tables || {};
    const joins = Array.isArray(finalGraph?.joins) ? finalGraph.joins : [];
    const tableNames = Object.keys(tables);

    const flowNodes = tableNames.map((tableName, index) => {
      const tableType = tables[tableName]?.table_type || 'unknown';
      const color = NODE_COLORS[tableType] || NODE_COLORS.unknown;

      return {
        id: tableName,
        position: getPosition(index, tableNames.length),
        data: { label: tableName, tableType, color },
        style: getNodeStyle(color),
      };
    });

    const flowEdges = joins
      .filter((join) => tables[join.left_table] && tables[join.right_table])
      .map((join, index) => ({
        id: join.join_id || `join-${index}`,
        source: join.left_table,
        target: join.right_table,
        animated: false,
        data: {
          edgeType: join.edge_type || 'inferred',
          confidence: Number(join.confidence || 0),
          isBestForPair: Boolean(join.is_best_for_pair),
        },
        style: getEdgeStyle(join.edge_type || 'inferred'),
        type: 'straight',
      }));

    return { initialNodes: flowNodes, initialEdges: flowEdges };
  }, []);

  const [selectedNodeId, setSelectedNodeId] = useState(null);
  const [showMiniMap, setShowMiniMap] = useState(false);
  const [zoomLevel, setZoomLevel] = useState(1);
  const [nodes, setNodes, onNodesChange] = useNodesState(initialNodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState(initialEdges);

  const lowDetailEdgeIds = useMemo(() => {
    return new Set(
      initialEdges
        .filter((edge) => {
          const edgeType = edge.data?.edgeType || 'inferred';
          const confidence = edge.data?.confidence || 0;
          const isBest = edge.data?.isBestForPair || false;
          return edgeType === 'semantic' || isBest || confidence >= 0.74;
        })
        .map((edge) => edge.id)
    );
  }, [initialEdges]);

  const resetHighlight = useCallback(() => {
    setSelectedNodeId(null);
    setNodes((current) =>
      current.map((node) => ({
        ...node,
        style: getNodeStyle(node.data?.color || NODE_COLORS.unknown),
      }))
    );
    setEdges((current) =>
      current.map((edge) => ({
        ...edge,
        style: getEdgeStyle(edge.data?.edgeType || 'inferred'),
      }))
    );
  }, [setEdges, setNodes]);

  const onNodeClick = useCallback(
    (_event, clickedNode) => {
      const connectedNodeIds = new Set([clickedNode.id]);
      const connectedEdgeIds = new Set();

      initialEdges.forEach((edge) => {
        if (edge.source === clickedNode.id || edge.target === clickedNode.id) {
          connectedNodeIds.add(edge.source);
          connectedNodeIds.add(edge.target);
          connectedEdgeIds.add(edge.id);
        }
      });

      setSelectedNodeId(clickedNode.id);
      setNodes((current) =>
        current.map((node) => {
          const isConnected = connectedNodeIds.has(node.id);
          const isSelected = node.id === clickedNode.id;
          return {
            ...node,
            style: getNodeStyle(node.data?.color || NODE_COLORS.unknown, !isConnected, isSelected),
          };
        })
      );
      setEdges((current) =>
        current.map((edge) => {
          const isConnected = connectedEdgeIds.has(edge.id);
          return {
            ...edge,
            style: getEdgeStyle(edge.data?.edgeType || 'inferred', !isConnected, isConnected),
          };
        })
      );
    },
    [initialEdges, setEdges, setNodes]
  );

  const onMoveEnd = useCallback((_event, viewport) => {
    setZoomLevel(viewport?.zoom || 1);
  }, []);

  const visibleEdges = useMemo(() => {
    if (selectedNodeId) return edges;
    if (zoomLevel >= 0.45) return edges;
    return edges.map((edge) => ({
      ...edge,
      hidden: !lowDetailEdgeIds.has(edge.id),
    }));
  }, [edges, lowDetailEdgeIds, selectedNodeId, zoomLevel]);

  return (
    <div className="h-full w-full bg-[#0f1116] text-white">
      <div className="px-4 pt-4 pb-3 md:px-6 border-b border-white/10 bg-[#121620]">
        <div className="flex flex-wrap items-center gap-3 justify-between">
          <div>
            <h1 className="text-lg md:text-xl font-semibold">Graph Network (React Flow)</h1>
            <p className="text-xs text-white/60 mt-1">
              Click a node to highlight only connected nodes. Click empty canvas to reset.
            </p>
          </div>
          <div className="text-xs text-white/75 bg-white/5 border border-white/10 rounded-md px-3 py-2">
            Nodes: {nodes.length} | Edges: {edges.length}
          </div>
        </div>
        <div className="mt-3 flex flex-wrap gap-2 text-xs">
          {Object.keys(NODE_COLORS).map((type) => (
            <span
              key={type}
              className="px-2 py-1 rounded-md border border-white/10"
              style={{ background: `${NODE_COLORS[type]}33` }}
            >
              {type}
            </span>
          ))}
          {selectedNodeId && (
            <span className="px-2 py-1 rounded-md border border-[#8E51FF]/50 bg-[#8E51FF]/20 text-[#e9d9ff]">
              Selected: {selectedNodeId}
            </span>
          )}
          <button
            type="button"
            onClick={() => setShowMiniMap((prev) => !prev)}
            className="px-2 py-1 rounded-md border border-white/15 bg-white/5 hover:bg-white/10"
          >
            {showMiniMap ? 'Hide MiniMap' : 'Show MiniMap'}
          </button>
          <span className="px-2 py-1 rounded-md border border-white/10 bg-white/5 text-white/70">
            Perf Mode: {zoomLevel < 0.45 && !selectedNodeId ? 'Low-detail edges' : 'Full edges'}
          </span>
        </div>
      </div>
      <div className="h-[calc(100%-92px)] w-full">
        <ReactFlow
          nodes={nodes}
          edges={visibleEdges}
          colorMode="dark"
          fitView
          minZoom={0.1}
          maxZoom={1.6}
          onlyRenderVisibleElements
          nodesDraggable={false}
          nodesConnectable={false}
          elementsSelectable
          nodesFocusable={false}
          edgesFocusable={false}
          panOnDrag
          zoomOnScroll
          zoomOnPinch
          selectionOnDrag={false}
          onNodesChange={onNodesChange}
          onEdgesChange={onEdgesChange}
          onNodeClick={onNodeClick}
          onPaneClick={resetHighlight}
          onMoveEnd={onMoveEnd}
          proOptions={{ hideAttribution: true }}
        >
          {showMiniMap && (
            <MiniMap
              nodeStrokeWidth={2}
              style={{ backgroundColor: '#0f131c', border: '1px solid rgba(255,255,255,0.12)' }}
              maskColor="rgba(8, 10, 16, 0.55)"
            />
          )}
          <Controls showInteractive={false} />
          <Background gap={20} size={1} color="#2a3040" />
        </ReactFlow>
      </div>
      <style>{`
        .react-flow__controls {
          background: #0f131c;
          border: 1px solid rgba(255, 255, 255, 0.12);
          box-shadow: 0 8px 20px rgba(0, 0, 0, 0.35);
        }
        .react-flow__controls-button {
          background: #171c27;
          border-bottom: 1px solid rgba(255, 255, 255, 0.08);
          color: #e5e7eb;
        }
        .react-flow__controls-button:hover {
          background: #232b39;
        }
        .react-flow__minimap {
          background: #0f131c;
        }
        .react-flow__edge,
        .react-flow__edge-path {
          cursor: default !important;
          pointer-events: none;
        }
      `}</style>
    </div>
  );
};

export default FinalGraphFlowPage;
