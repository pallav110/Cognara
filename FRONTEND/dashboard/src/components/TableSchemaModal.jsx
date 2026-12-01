import React, { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import { AlertCircle, Loader, GripVertical } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import CurrentSchemaPanel from './CurrentSchemaPanel';
import RecommendedSchemaPanel from './RecommendedSchemaPanel';
import { API_BASE_URL } from '../config/api';
import { getToken } from '../utils/tokenManager';
import { getTimezoneHeaders } from '../utils/timezoneHeaders';
import { 
  useUpdateTableSelectionMutation,
  useRefreshTableRecommendationsMutation 
} from '../store/api/connectionsApi';

const PAGE_SIZE = 20;

const buildTableKey = ({ database_name, schema_name, table_name }) => (
  `${database_name || ''}|${schema_name || ''}|${table_name || ''}`.toLowerCase()
);

const TableSchemaModal = ({ open, onClose, connection }) => {
  const [leftRecommendedTopTables, setLeftRecommendedTopTables] = useState([]);
  const [recommendedTopTables, setRecommendedTopTables] = useState([]);
  const [expandedTables, setExpandedTables] = useState({});
  const [expandedMessages, setExpandedMessages] = useState({});
  const [isApproving, setIsApproving] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [dividerPos, setDividerPos] = useState(30);
  const [isDragging, setIsDragging] = useState(false);
  const [searchOriginalInput, setSearchOriginalInput] = useState('');
  const [searchRecommendedInput, setSearchRecommendedInput] = useState('');
  const [searchOriginal, setSearchOriginal] = useState('');
  const [searchRecommended, setSearchRecommended] = useState('');
  const containerRef = useRef(null);
  
  // Pagination state for original tables (left panel)
  const [originalPageNum, setOriginalPageNum] = useState(1);
  const [originalHasMore, setOriginalHasMore] = useState(false);
  const [originalIsLoadingMore, setOriginalIsLoadingMore] = useState(false);
  const [originalTotalCount, setOriginalTotalCount] = useState(0);
  const [originalAllTablesByPage, setOriginalAllTablesByPage] = useState({});
  const [isLoadingContext, setIsLoadingContext] = useState(false);
  const [contextError, setContextError] = useState(null);
  const [leftReloadKey, setLeftReloadKey] = useState(0);
  const [hasLoadedLeftOnce, setHasLoadedLeftOnce] = useState(false);

  // Pagination state for recommended tables (right panel)
  const [recommendedPageNum, setRecommendedPageNum] = useState(1);
  const [recommendedHasMore, setRecommendedHasMore] = useState(false);
  const [recommendedIsLoadingMore, setRecommendedIsLoadingMore] = useState(false);
  const [recommendedTotalCount, setRecommendedTotalCount] = useState(0);
  const [recommendedContextTablesByPage, setRecommendedContextTablesByPage] = useState({});
  const [isLoadingRecommendedContext, setIsLoadingRecommendedContext] = useState(false);
  const [recommendedContextError, setRecommendedContextError] = useState(null);
  const [rightReloadKey, setRightReloadKey] = useState(0);
  const [hasLoadedRightOnce, setHasLoadedRightOnce] = useState(false);
  const [selectedTableKeys, setSelectedTableKeys] = useState({});
  const [tableNameByKey, setTableNameByKey] = useState({});

  // Inject scrollbar styles for columns
  useEffect(() => {
    const style = document.createElement('style');
    style.textContent = `
      .scrollbar-columns::-webkit-scrollbar {
        height: 6px;
      }
      .scrollbar-columns::-webkit-scrollbar-track {
        background: #f1f5f9;
        border-radius: 3px;
      }
      .scrollbar-columns::-webkit-scrollbar-thumb {
        background: #cbd5e1;
        border-radius: 3px;
      }
      .scrollbar-columns::-webkit-scrollbar-thumb:hover {
        background: #94a3b8;
      }
    `;
    document.head.appendChild(style);
    return () => style.remove();
  }, []);

  // Mutation to update table selection
  const [updateTableSelection, { isLoading: isUpdating }] = useUpdateTableSelectionMutation();

  // Mutation to refresh table recommendations
  const [refreshTableRecommendations, { isLoading: isRefreshingRecommendations }] = useRefreshTableRecommendationsMutation();

  const refetchTableContext = useCallback(() => {
    setLeftReloadKey((prev) => prev + 1);
  }, []);

  const refetchRecommendedContext = useCallback(() => {
    setRightReloadKey((prev) => prev + 1);
  }, []);

  useEffect(() => {
    if (!open || !connection?.id) return;

    const controller = new AbortController();
    const loadLeftContext = async () => {
      try {
        if (originalPageNum === 1) {
          setIsLoadingContext(true);
        }

        const token = getToken();
        const params = new URLSearchParams();
        params.set('page', String(originalPageNum));
        params.set('page_size', String(PAGE_SIZE));
        if (searchOriginal) {
          params.set('search', searchOriginal);
        }

        const response = await fetch(
          `${API_BASE_URL}/connections/${connection.id}/table-context?${params.toString()}`,
          {
            method: 'GET',
            credentials: 'include',
            signal: controller.signal,
            headers: {
              'Content-Type': 'application/json',
              Accept: 'application/json',
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
              ...getTimezoneHeaders(),
            },
          }
        );

        if (!response.ok) {
          throw new Error(`Failed to load table context (${response.status})`);
        }

        const payload = await response.json();
        const responsePage = Number(payload?.page) || originalPageNum;

        if (Array.isArray(payload?.recommendations)) {
          const seen = new Set();
          const mappedLeftRecommendations = payload.recommendations
            .filter((rec) => {
              const tableKey = buildTableKey(rec);
              if (!tableKey || seen.has(tableKey)) return false;
              seen.add(tableKey);
              return true;
            })
            .map((rec) => {
              const tableKey = buildTableKey(rec);
              return {
                id: `left-rec-${tableKey}`,
                tableKey,
                name: rec.table_name || 'Unknown',
                fullName: `${rec.database_name || '?'}.${rec.schema_name || '?'}.${rec.table_name || '?'}`,
                database_name: rec.database_name || '',
                schema_name: rec.schema_name || '',
                description: rec.table_comment || rec.description || '',
                checked: true,
                is_available: false,
                is_recommended: true,
                relevance_score: rec.relevance_score ?? null,
                recommendation_reason: rec.recommendation_reason || null,
                matched_terms: Array.isArray(rec.matched_terms) ? rec.matched_terms : [],
                columns: [],
              };
            });

          setLeftRecommendedTopTables(mappedLeftRecommendations);
        } else if (responsePage === 1) {
          setLeftRecommendedTopTables([]);
        }

        const mappedTables = Array.isArray(payload?.tables)
          ? payload.tables.map((table, idx) => ({
              id: `tbl-original-${responsePage}-${idx}`,
              name: table.table_name || 'Unknown',
              fullName: `${table.database_name || '?'}.${table.schema_name || '?'}.${table.table_name || '?'}`,
              database_name: table.database_name || '',
              schema_name: table.schema_name || '',
              description: table.table_comment || table.description || '',
              checked: true,
              is_available: true,
              is_recommended: false,
              relevance_score: null,
              recommendation_reason: null,
              matched_terms: [],
              columns: table.schema_info?.columns
                ? table.schema_info.columns.map((col, colIdx) => ({
                    id: `col-original-${responsePage}-${idx}-${colIdx}`,
                    name: col.name || 'Unknown',
                    type: col.type || 'VARCHAR',
                    description: col.comment || '',
                    nullable: col.nullable ?? false,
                    default: col.default || null,
                    checked: true,
                  }))
                : [],
            }))
          : [];

        setOriginalAllTablesByPage((prev) => {
          const base = responsePage === 1 ? {} : prev;
          return {
            ...base,
            [responsePage]: mappedTables,
          };
        });

        if (typeof payload?.total_table_count === 'number') {
          setOriginalTotalCount(payload.total_table_count);
        } else if (typeof payload?.total === 'number') {
          setOriginalTotalCount(payload.total);
        }

        if (typeof payload?.has_more === 'boolean') {
          setOriginalHasMore(payload.has_more);
        } else if (typeof payload?.total_table_count === 'number') {
          setOriginalHasMore((responsePage * PAGE_SIZE) < payload.total_table_count);
        } else if (typeof payload?.total === 'number') {
          setOriginalHasMore((responsePage * PAGE_SIZE) < payload.total);
        } else {
          setOriginalHasMore(mappedTables.length >= PAGE_SIZE);
        }

        setContextError(null);
        setHasLoadedLeftOnce(true);
      } catch (error) {
        if (error?.name === 'AbortError') return;
        setContextError(error);
        setOriginalHasMore(false);
        setHasLoadedLeftOnce(true);
      } finally {
        setIsLoadingContext(false);
        setOriginalIsLoadingMore(false);
      }
    };

    loadLeftContext();

    return () => {
      controller.abort();
    };
  }, [open, connection?.id, originalPageNum, searchOriginal, leftReloadKey]);

  const originalTables = useMemo(() => {
    const rows = [];
    Object.keys(originalAllTablesByPage)
      .map(Number)
      .sort((a, b) => a - b)
      .forEach((pageNum) => {
        rows.push(...originalAllTablesByPage[pageNum]);
      });
    return rows;
  }, [originalAllTablesByPage]);

  useEffect(() => {
    if (!open || !connection?.id) return;

    const controller = new AbortController();
    const loadRightContext = async () => {
      try {
        if (recommendedPageNum === 1) {
          setIsLoadingRecommendedContext(true);
        }

        const token = getToken();
        const params = new URLSearchParams();
        params.set('page', String(recommendedPageNum));
        params.set('page_size', String(PAGE_SIZE));
        if (searchRecommended) {
          params.set('search', searchRecommended);
        }

        const response = await fetch(
          `${API_BASE_URL}/connections/${connection.id}/table-context?${params.toString()}`,
          {
            method: 'GET',
            credentials: 'include',
            signal: controller.signal,
            headers: {
              'Content-Type': 'application/json',
              Accept: 'application/json',
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
              ...getTimezoneHeaders(),
            },
          }
        );

        if (!response.ok) {
          throw new Error(`Failed to load table context (${response.status})`);
        }

        const payload = await response.json();
        const responsePage = Number(payload?.page) || recommendedPageNum;

        if (Array.isArray(payload?.recommendations)) {
          const seenKeys = new Set();
          const nextNameMap = {};
          const nextDefaultSelection = {};

          const topRows = payload.recommendations
            .filter((rec) => {
              const tableKey = buildTableKey(rec);
              if (!tableKey || seenKeys.has(tableKey)) return false;
              seenKeys.add(tableKey);
              return true;
            })
            .map((rec) => {
              const tableKey = buildTableKey(rec);
              nextNameMap[tableKey] = rec.table_name || 'Unknown';
              nextDefaultSelection[tableKey] = Boolean(rec.is_selected);

              return {
                id: `rec-${tableKey}`,
                tableKey,
                name: rec.table_name || 'Unknown',
                fullName: `${rec.database_name || '?'}.${rec.schema_name || '?'}.${rec.table_name || '?'}`,
                database_name: rec.database_name || '',
                schema_name: rec.schema_name || '',
                description: rec.table_comment || rec.description || '',
                checked: Boolean(rec.is_selected),
                is_recommended: rec.is_recommended || false,
                is_available: rec.is_available !== false,
                relevance_score: rec.relevance_score ?? null,
                recommendation_reason: rec.recommendation_reason || null,
                matched_terms: Array.isArray(rec.matched_terms) ? rec.matched_terms : [],
                selection_source: rec.selection_source || null,
                columns: [],
              };
            });

          setRecommendedTopTables(topRows);

          if (Object.keys(nextNameMap).length > 0) {
            setTableNameByKey((prev) => ({ ...prev, ...nextNameMap }));
          }

          if (Object.keys(nextDefaultSelection).length > 0) {
            setSelectedTableKeys((prev) => {
              const next = { ...prev };
              Object.entries(nextDefaultSelection).forEach(([key, value]) => {
                if (typeof next[key] !== 'boolean') {
                  next[key] = value;
                }
              });
              return next;
            });
          }
        } else if (responsePage === 1) {
          setRecommendedTopTables([]);
        }

        const nextNameMap = {};
        const pageRows = Array.isArray(payload?.tables)
          ? payload.tables
              .filter((table) => {
                const tableKey = buildTableKey(table);
                return Boolean(tableKey);
              })
              .map((table) => {
                const tableKey = buildTableKey(table);
                nextNameMap[tableKey] = table.table_name || 'Unknown';
                return {
                  id: `ctx-${tableKey}`,
                  tableKey,
                  name: table.table_name || 'Unknown',
                  fullName: `${table.database_name || '?'}.${table.schema_name || '?'}.${table.table_name || '?'}`,
                  database_name: table.database_name || '',
                  schema_name: table.schema_name || '',
                  description: table.table_comment || table.description || '',
                  checked: false,
                  is_available: true,
                  is_recommended: false,
                  relevance_score: null,
                  recommendation_reason: null,
                  matched_terms: [],
                  columns: [],
                };
              })
          : [];

        setRecommendedContextTablesByPage((prev) => ({
          ...(responsePage === 1 ? {} : prev),
          [responsePage]: pageRows,
        }));

        if (Object.keys(nextNameMap).length > 0) {
          setTableNameByKey((prev) => ({ ...prev, ...nextNameMap }));
        }

        if (typeof payload?.total_table_count === 'number') {
          setRecommendedTotalCount(payload.total_table_count);
        } else if (typeof payload?.total === 'number') {
          setRecommendedTotalCount(payload.total);
        }

        if (typeof payload?.has_more === 'boolean') {
          setRecommendedHasMore(payload.has_more);
        } else if (typeof payload?.total_table_count === 'number') {
          setRecommendedHasMore((responsePage * PAGE_SIZE) < payload.total_table_count);
        } else if (typeof payload?.total === 'number') {
          setRecommendedHasMore((responsePage * PAGE_SIZE) < payload.total);
        } else {
          setRecommendedHasMore(pageRows.length >= PAGE_SIZE);
        }

        setRecommendedContextError(null);
        setHasLoadedRightOnce(true);
      } catch (error) {
        if (error?.name === 'AbortError') return;
        setRecommendedContextError(error);
        setRecommendedHasMore(false);
        setHasLoadedRightOnce(true);
      } finally {
        setIsLoadingRecommendedContext(false);
        setRecommendedIsLoadingMore(false);
      }
    };

    loadRightContext();

    return () => {
      controller.abort();
    };
  }, [open, connection?.id, recommendedPageNum, searchRecommended, rightReloadKey]);

  const recommendedContextTables = useMemo(() => {
    const rows = [];
    Object.keys(recommendedContextTablesByPage)
      .map(Number)
      .sort((a, b) => a - b)
      .forEach((pageNum) => {
        rows.push(...recommendedContextTablesByPage[pageNum]);
      });
    return rows;
  }, [recommendedContextTablesByPage]);

  const recommendedTables = useMemo(() => {
    const topKeys = new Set(recommendedTopTables.map((t) => t.tableKey));

    const top = recommendedTopTables
      .map((row) => ({
        ...row,
        checked: Boolean(selectedTableKeys[row.tableKey]),
      }));

    const contextRows = recommendedContextTables
      .filter((row) => !topKeys.has(row.tableKey))
      .map((row) => ({
        ...row,
        checked: Boolean(selectedTableKeys[row.tableKey]),
      }));

    return [...top, ...contextRows];
  }, [recommendedTopTables, recommendedContextTables, selectedTableKeys]);

  const currentSchemaTables = useMemo(() => {
    const recommendedTopForCurrent = leftRecommendedTopTables.map((row) => ({
      ...row,
      id: `orig-rec-${row.tableKey}`,
      checked: true,
      is_available: false,
      columns: [],
    }));

    const recommendedKeys = new Set(recommendedTopForCurrent.map((row) => row.tableKey));

    const dedupedOriginal = originalTables.filter((row) => {
      const tableKey = buildTableKey(row);
      return !recommendedKeys.has(tableKey);
    });

    return [...recommendedTopForCurrent, ...dedupedOriginal];
  }, [leftRecommendedTopTables, originalTables]);

  // Setup resize listener
  useEffect(() => {
    const handleMouseUp = () => {
      setIsDragging(false);
    };

    const handleMouseMove = (e) => {
      if (!isDragging || !containerRef.current) return;

      const container = containerRef.current;
      const rect = container.getBoundingClientRect();
      const newPos = ((e.clientX - rect.left) / rect.width) * 100;

      if (newPos > 20 && newPos < 80) {
        setDividerPos(newPos);
      }
    };

    document.addEventListener('mouseup', handleMouseUp);
    document.addEventListener('mousemove', handleMouseMove);

    return () => {
      document.removeEventListener('mouseup', handleMouseUp);
      document.removeEventListener('mousemove', handleMouseMove);
    };
  }, [isDragging]);

  const handleTableCheckChange = useCallback((tableId, schemaType) => {
    if (schemaType === 'original') {
      setOriginalAllTablesByPage((prev) => {
        const updated = {};
        Object.keys(prev).forEach((pageKey) => {
          updated[pageKey] = prev[pageKey].map((table) =>
            table.id === tableId ? { ...table, checked: !table.checked } : table
          );
        });
        return updated;
      });
    } else {
      const tableKey = tableId.startsWith('rec-') || tableId.startsWith('ctx-')
        ? tableId.substring(4)
        : tableId;
      setSelectedTableKeys((prev) => ({
        ...prev,
        [tableKey]: !prev[tableKey],
      }));
    }
  }, []);

  const handleColumnCheckChange = useCallback((tableId, columnId, schemaType) => {
    if (schemaType === 'original') {
      setOriginalAllTablesByPage((prev) => {
        const updated = {};
        Object.keys(prev).forEach((pageKey) => {
          updated[pageKey] = prev[pageKey].map((table) =>
            table.id === tableId
              ? {
                  ...table,
                  columns: table.columns.map((col) =>
                    col.id === columnId ? { ...col, checked: !col.checked } : col
                  ),
                }
              : table
          );
        });
        return updated;
      });
    }
  }, []);

  const toggleTableExpanded = useCallback((tableId, schemaType) => {
    const key = `${schemaType}_${tableId}`;
    setExpandedTables((prev) => ({
      ...prev,
      [key]: !prev[key],
    }));
  }, []);

  const handleApprove = async () => {
    try {
      setIsApproving(true);
      
      if (!connection || !connection.id) {
        console.error('No connection available');
        return;
      }

      const selectedTableNames = Object.keys(selectedTableKeys)
        .filter((key) => selectedTableKeys[key])
        .map((key) => tableNameByKey[key] || key.split('|')[2] || '')
        .filter(Boolean);

      await updateTableSelection({
        connectionId: connection.id,
        selectedTables: selectedTableNames,
      }).unwrap();

      await Promise.all([
        refetchTableContext(),
        refetchRecommendedContext(),
      ]);

      // Close modal on success
      onClose();
    } catch (error) {
      console.error('Error updating table selection:', error);
    } finally {
      setIsApproving(false);
    }
  };

  const handleRefresh = async () => {
    try {
      setIsRefreshing(true);

      if (!connection || !connection.id) {
        console.error('No connection available');
        return;
      }

      await refreshTableRecommendations(connection.id).unwrap();
      await Promise.all([
        refetchTableContext(),
        refetchRecommendedContext(),
      ]);
      // Data will be automatically refetched and updated due to invalidation
    } catch (error) {
      console.error('Error refreshing recommendations:', error);
    } finally {
      setIsRefreshing(false);
    }
  };

  const handleMouseDown = () => {
    setIsDragging(true);
  };

  const handleToggleMessage = useCallback((tableId) => {
    setExpandedMessages((prev) => ({
      ...prev,
      [tableId]: !prev[tableId],
    }));
  }, []);

  const handleSelectAll = useCallback(async () => {
    const availableKeys = recommendedTables
      .filter((table) => table.is_available)
      .map((table) => table.tableKey)
      .filter(Boolean);

    const allChecked = availableKeys.length > 0 && availableKeys.every((key) => selectedTableKeys[key]);

    if (allChecked) {
      setSelectedTableKeys((prev) => {
        const next = { ...prev };
        availableKeys.forEach((key) => {
          next[key] = false;
        });
        return next;
      });
      return;
    }

    if (!connection?.id) {
      return;
    }

    try {
      setIsLoadingRecommendedContext(true);

      const token = getToken();
      const params = new URLSearchParams();
      if (searchRecommended) {
        params.set('search', searchRecommended);
      }

      const response = await fetch(
        `${API_BASE_URL}/connections/${connection.id}/table-context?${params.toString()}`,
        {
          method: 'GET',
          credentials: 'include',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
            ...getTimezoneHeaders(),
          },
        }
      );

      if (!response.ok) {
        throw new Error(`Failed to load full table context (${response.status})`);
      }

      const payload = await response.json();

      const nextNameMap = {};
      const nextSelected = {};

      if (Array.isArray(payload?.recommendations)) {
        const seenKeys = new Set();
        const topRows = payload.recommendations
          .filter((rec) => {
            const tableKey = buildTableKey(rec);
            if (!tableKey || seenKeys.has(tableKey)) return false;
            seenKeys.add(tableKey);
            return true;
          })
          .map((rec) => {
            const tableKey = buildTableKey(rec);
            nextNameMap[tableKey] = rec.table_name || 'Unknown';
            if (rec.is_available !== false) {
              nextSelected[tableKey] = true;
            }
            return {
              id: `rec-${tableKey}`,
              tableKey,
              name: rec.table_name || 'Unknown',
              fullName: `${rec.database_name || '?'}.${rec.schema_name || '?'}.${rec.table_name || '?'}`,
              database_name: rec.database_name || '',
              schema_name: rec.schema_name || '',
              description: rec.table_comment || rec.description || '',
              checked: true,
              is_recommended: rec.is_recommended || false,
              is_available: rec.is_available !== false,
              relevance_score: rec.relevance_score ?? null,
              recommendation_reason: rec.recommendation_reason || null,
              matched_terms: Array.isArray(rec.matched_terms) ? rec.matched_terms : [],
              selection_source: rec.selection_source || null,
              columns: [],
            };
          });

        setRecommendedTopTables(topRows);
      }

      if (Array.isArray(payload?.tables)) {
        const pageRows = payload.tables
          .filter((table) => Boolean(buildTableKey(table)))
          .map((table) => {
            const tableKey = buildTableKey(table);
            nextNameMap[tableKey] = table.table_name || 'Unknown';
            nextSelected[tableKey] = true;
            return {
              id: `ctx-${tableKey}`,
              tableKey,
              name: table.table_name || 'Unknown',
              fullName: `${table.database_name || '?'}.${table.schema_name || '?'}.${table.table_name || '?'}`,
              database_name: table.database_name || '',
              schema_name: table.schema_name || '',
              description: table.table_comment || table.description || '',
              checked: true,
              is_available: true,
              is_recommended: false,
              relevance_score: null,
              recommendation_reason: null,
              matched_terms: [],
              columns: [],
            };
          });

        setRecommendedContextTablesByPage({ 1: pageRows });
        setRecommendedPageNum(1);
        setRecommendedHasMore(false);

        if (typeof payload?.total_table_count === 'number') {
          setRecommendedTotalCount(payload.total_table_count);
        } else if (typeof payload?.total === 'number') {
          setRecommendedTotalCount(payload.total);
        } else {
          setRecommendedTotalCount(pageRows.length);
        }
      }

      setTableNameByKey((prev) => ({ ...prev, ...nextNameMap }));
      setSelectedTableKeys((prev) => ({ ...prev, ...nextSelected }));
      setRecommendedContextError(null);
    } catch (error) {
      console.error('Error selecting all recommended tables:', error);
    } finally {
      setIsLoadingRecommendedContext(false);
      setRecommendedIsLoadingMore(false);
    }
  }, [recommendedTables, selectedTableKeys, connection?.id, searchRecommended]);

  // Handle loading more original tables (infinite scroll)
  const handleLoadMoreOriginalTables = useCallback(() => {
    const nextPage = originalPageNum + 1;
    if (
      originalHasMore &&
      !originalIsLoadingMore &&
      !isLoadingContext &&
      !originalAllTablesByPage[nextPage]
    ) {
      setOriginalIsLoadingMore(true);
      setOriginalPageNum(nextPage);
    }
  }, [originalHasMore, originalIsLoadingMore, isLoadingContext, originalPageNum, originalAllTablesByPage]);

  // Handle loading more recommended tables (infinite scroll)
  const handleLoadMoreRecommendedTables = useCallback(() => {
    const nextPage = recommendedPageNum + 1;
    if (
      recommendedHasMore &&
      !recommendedIsLoadingMore &&
      !isLoadingRecommendedContext &&
      !recommendedContextTablesByPage[nextPage]
    ) {
      setRecommendedIsLoadingMore(true);
      setRecommendedPageNum(nextPage);
    }
  }, [recommendedHasMore, recommendedIsLoadingMore, isLoadingRecommendedContext, recommendedPageNum, recommendedContextTablesByPage]);

  // Debounce search headers
  useEffect(() => {
    const t = setTimeout(() => {
      setSearchOriginal(searchOriginalInput.trim());
    }, 300);
    return () => clearTimeout(t);
  }, [searchOriginalInput]);

  useEffect(() => {
    const t = setTimeout(() => {
      setSearchRecommended(searchRecommendedInput.trim());
    }, 300);
    return () => clearTimeout(t);
  }, [searchRecommendedInput]);

  // Reset pagination when search changes
  useEffect(() => {
    setOriginalPageNum(1);
    setOriginalHasMore(false);
    setOriginalIsLoadingMore(false);
    setOriginalTotalCount(0);
    setOriginalAllTablesByPage({});
    setLeftRecommendedTopTables([]);
    if (searchOriginal === '' && open && connection?.id) {
      refetchTableContext();
    }
  }, [searchOriginal, open, connection?.id, refetchTableContext]);

  // Reset recommendations pagination when search changes
  useEffect(() => {
    setRecommendedPageNum(1);
    setRecommendedHasMore(false);
    setRecommendedIsLoadingMore(false);
    setRecommendedTotalCount(0);
    setRecommendedContextTablesByPage({});
    setRecommendedTopTables([]);
    if (searchRecommended === '' && open && connection?.id) {
      refetchRecommendedContext();
    }
  }, [searchRecommended, open, connection?.id, refetchRecommendedContext]);

  // Reset pagination when modal closes/opens
  useEffect(() => {
    if (open) {
      setSelectedTableKeys({});

      setOriginalPageNum(1);
      setOriginalHasMore(false);
      setOriginalAllTablesByPage({});
      setLeftRecommendedTopTables([]);
      setHasLoadedLeftOnce(false);

      setRecommendedPageNum(1);
      setRecommendedHasMore(false);
      setRecommendedContextTablesByPage({});
      setRecommendedTopTables([]);
      setTableNameByKey({});
      setHasLoadedRightOnce(false);

      if (connection?.id) {
        refetchTableContext();
        refetchRecommendedContext();
      }
    }
  }, [open, connection?.id, refetchTableContext, refetchRecommendedContext]);

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="!w-[95vw] !h-[90vh] !max-w-full p-0 overflow-hidden flex flex-col bg-[#11131A] border border-white/10 text-white [&>button]:bg-transparent [&>button]:text-gray-300 [&>button]:opacity-90 [&>button:hover]:bg-transparent [&>button:hover]:text-white [&>button[data-state=open]]:bg-transparent">
        {(() => {
          const showInitialLoader =
            (isLoadingContext || isLoadingRecommendedContext) &&
            (!hasLoadedLeftOnce || !hasLoadedRightOnce);

          const showErrorState =
            (contextError || recommendedContextError) &&
            !showInitialLoader;

          const showNormalRender = !showInitialLoader && !showErrorState;

          return (
            <>
        {/* Loading state */}
        {showInitialLoader && (
          <>
            <DialogHeader className="px-6 py-4 border-b border-white/10">
              <DialogTitle className="text-xl font-semibold text-white">
                Table Schema Mapping
              </DialogTitle>
            </DialogHeader>
            <div className="flex-1 flex items-center justify-center">
              <div className="flex flex-col items-center gap-3">
                <Loader className="w-8 h-8 animate-spin text-blue-600" />
                <p className="text-gray-300">Loading table data...</p>
              </div>
            </div>
          </>
        )}

        {/* Error state */}
        {showErrorState && (
          <>
            <DialogHeader className="px-6 py-4 border-b border-white/10">
              <DialogTitle className="text-xl font-semibold text-white">
                Table Schema Mapping
              </DialogTitle>
            </DialogHeader>
            <div className="flex-1 flex items-center justify-center">
              <div className="flex flex-col items-center gap-3 px-4 max-w-md">
                <AlertCircle className="w-12 h-12 text-red-500" />
                <p className="text-center text-gray-300">
                  Failed to load table data. Please try again.
                </p>
                <Button onClick={onClose} variant="outline">
                  Close
                </Button>
              </div>
            </div>
          </>
        )}

        {/* Normal render */}
        {showNormalRender && (
          <>
            <DialogHeader className="px-6 py-4 border-b border-white/10 flex flex-row items-start justify-between">
              <div className="flex-1">
                <DialogTitle className="text-xl font-semibold text-white">
                  Table Schema Mapping - Compare & Select
                </DialogTitle>
                {connection && (
                  <p className="text-sm text-gray-400 mt-1">
                    Connection: <span className="font-medium">{connection.connectionName}</span> •{' '}
                    <span className="text-xs">
                      {originalTables.length} current, {recommendedTables.length} recommended
                    </span>
                  </p>
                )}
              </div>
            </DialogHeader>

            {/* Two Column Schema View with Resizable Divider */}
            <div className="flex-1 flex overflow-hidden border-t border-white/10" ref={containerRef}>
              {/* Original Schema */}
              <div style={{ width: `${dividerPos}%` }} className="flex overflow-hidden flex-col">
                <CurrentSchemaPanel
                  tables={currentSchemaTables} 
                  expandedTables={expandedTables}
                  toggleTableExpanded={toggleTableExpanded}
                  handleTableCheckChange={handleTableCheckChange}
                  handleColumnCheckChange={handleColumnCheckChange}
                  expandedMessages={expandedMessages}
                  onToggleMessage={handleToggleMessage}
                  onApprove={handleApprove}
                  isApproving={isApproving || isUpdating}
                  onRefresh={handleRefresh}
                  isRefreshing={isRefreshing || isRefreshingRecommendations}
                  searchQuery={searchOriginalInput}
                  onSearchChange={setSearchOriginalInput}
                  hasMore={originalHasMore}
                  onLoadMore={handleLoadMoreOriginalTables}
                  isLoadingMore={originalIsLoadingMore}
                  totalCount={originalTotalCount}
                  isLoading={isLoadingContext}
                />
              </div>

              {/* Resizable Divider */}
              <div
                onMouseDown={handleMouseDown}
                className={`w-1 bg-white/10 hover:bg-blue-500 cursor-col-resize transition-colors flex items-center justify-center group ${
                  isDragging ? 'bg-blue-500' : ''
                }`}
                style={{ userSelect: 'none' }}
              >
                <div className="opacity-0 group-hover:opacity-100 group-active:opacity-100 transition-opacity">
                  <GripVertical className="w-4 h-4 text-white" />
                </div>
              </div>

              {/* Recommended Schema */}
              <div style={{ width: `${100 - dividerPos}%` }} className="flex overflow-hidden flex-col">
                <RecommendedSchemaPanel
                  tables={recommendedTables} 
                  expandedTables={expandedTables}
                  toggleTableExpanded={toggleTableExpanded}
                  handleTableCheckChange={handleTableCheckChange}
                  handleColumnCheckChange={handleColumnCheckChange}
                  expandedMessages={expandedMessages}
                  onToggleMessage={handleToggleMessage}
                  onApprove={handleApprove}
                  isApproving={isApproving || isUpdating}
                  onRefresh={handleRefresh}
                  isRefreshing={isRefreshing || isRefreshingRecommendations}
                  searchQuery={searchRecommendedInput}
                  onSearchChange={setSearchRecommendedInput}
                  hasMore={recommendedHasMore}
                  onLoadMore={handleLoadMoreRecommendedTables}
                  isLoadingMore={recommendedIsLoadingMore}
                  onSelectAll={handleSelectAll}
                  totalCount={recommendedTotalCount}
                  isLoading={isLoadingRecommendedContext}
                />
              </div>
            </div>
          </>
        )}
            </>
          );
        })()}
      </DialogContent>
    </Dialog>
  );
};

export default TableSchemaModal;
