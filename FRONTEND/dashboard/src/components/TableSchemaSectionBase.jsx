import React, { memo, useEffect, useRef } from 'react';
import { ChevronDown, ChevronRight, Check, Loader, RotateCw, Search } from 'lucide-react';
import { Button } from '@/components/ui/button';

const TableRow = memo(({
  table,
  schemaType,
  isExpanded,
  onToggle,
  onTableCheck,
  onColumnCheck,
  expandedMessages,
  onToggleMessage,
}) => {
  const columns = table.columns || [];
  const hasColumns = columns.length > 0;
  const isMessageExpanded = expandedMessages[table.id];
  const recommendation = (table.recommendation_reason || '').trim();
  const isFallbackRecommendation = recommendation.toLowerCase() === 'fallback recommendation based on available business tables';
  const visibleRecommendation = isFallbackRecommendation ? '' : recommendation;
  const canTruncate = visibleRecommendation.length > 80;
  const showTruncated = canTruncate && !isMessageExpanded;
  const displayText = showTruncated ? visibleRecommendation.substring(0, 80) + '...' : visibleRecommendation;

  return (
    <div className="border-b border-white/10 last:border-b-0">
      <div className="flex items-start gap-2 px-3 py-2 hover:bg-gray-700/30 transition-colors bg-[#11131A]">
        <button
          onClick={() => onToggle(table.id, schemaType)}
          disabled={!hasColumns || schemaType === 'recommended'}
          className="p-0 h-auto hover:bg-white/10 rounded flex-shrink-0 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {schemaType === 'original' && hasColumns ? (
            isExpanded ? (
              <ChevronDown className="w-4 h-4 text-blue-600" />
            ) : (
              <ChevronRight className="w-4 h-4 text-gray-300" />
            )
          ) : (
            <div className="w-4 h-4" />
          )}
        </button>

        <div className="flex-1 min-w-0">
          <div className="flex items-start gap-2">
            <input
              type="checkbox"
              checked={table.checked}
              onChange={() => onTableCheck(table.id, schemaType)}
              disabled={schemaType === 'original' || !table.is_available}
              className="w-4 h-4 rounded border-white/20 bg-[#1B1C21] text-blue-500 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed flex-shrink-0"
            />
            <div className="flex-1 min-w-0">
              <p className="font-semibold text-white text-sm">{table.name}</p>
              <p className="text-xs text-gray-400 font-mono">{table.fullName}</p>
              {table.description && (
                <p className="text-xs text-gray-300 mt-1 line-clamp-1">{table.description}</p>
              )}

              {hasColumns && !isExpanded && (
                <div className="mt-2 inline-block px-2 py-0.5 bg-white/10 text-gray-200 rounded text-xs font-medium border border-white/10">
                  {columns.length} columns
                </div>
              )}

              {schemaType === 'recommended' && table.is_recommended && visibleRecommendation && (
                <div className="mt-1 p-1.5 bg-blue-500/15 rounded border border-blue-400/30">
                  <div className="flex items-center gap-1">
                    <p
                      className="text-blue-200 text-xs leading-relaxed flex-1 cursor-pointer hover:underline"
                      onClick={() => onToggleMessage(table.id)}
                    >
                      {displayText}
                      {canTruncate && (
                        <span className="font-semibold"> {isMessageExpanded ? 'less' : 'more'}</span>
                      )}
                    </p>
                    {Number(table.relevance_score) > 0 && (
                      <span className="text-blue-300 text-xs font-semibold whitespace-nowrap">
                        {Math.round(table.relevance_score)}%
                      </span>
                    )}
                  </div>

                  {table.matched_terms && table.matched_terms.length > 0 && (
                    <div className="flex flex-wrap gap-1 mt-1">
                      {table.matched_terms.slice(0, 5).map((term, idx) => (
                        <span
                          key={idx}
                          className="inline-block px-2 py-0.5 bg-blue-500/25 text-blue-200 rounded text-xs font-medium border border-blue-400/30"
                        >
                          {term}
                        </span>
                      ))}
                      {table.matched_terms.length > 5 && (
                        <span className="inline-block px-2 py-0.5 bg-blue-500/25 text-blue-200 rounded text-xs font-medium border border-blue-400/30">
                          +{table.matched_terms.length - 5}
                        </span>
                      )}
                    </div>
                  )}
                </div>
              )}

            </div>
          </div>
        </div>
      </div>

      {schemaType === 'original' && isExpanded && hasColumns && (
        <div className="bg-[#1B1C21] border-t border-white/10 w-full">
          <div className="px-3 py-2">
            <p className="text-xs font-semibold text-gray-300 mb-2 uppercase tracking-wider">
              Columns ({columns.length})
            </p>

            <div className="flex items-center gap-2 overflow-x-auto scrollbar-columns pb-1">
              {columns.map((column) => (
                <div
                  key={column.id}
                  className="flex-shrink-0 flex items-center gap-1 px-2 py-1 bg-blue-500/15 border border-blue-400/30 rounded-full hover:bg-blue-500/25 transition-colors group"
                >
                  <span className="text-xs font-medium text-white whitespace-nowrap">{column.name}</span>
                  <span className="text-xs text-gray-300 whitespace-nowrap font-mono opacity-70" style={{ fontSize: '10px' }}>
                    {column.type}
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
});

TableRow.displayName = 'TableRow';

const TableSchemaSectionBase = memo(({
  title,
  tables,
  schemaType,
  expandedTables,
  toggleTableExpanded,
  handleTableCheckChange,
  handleColumnCheckChange,
  expandedMessages,
  onToggleMessage,
  onApprove,
  isApproving,
  onRefresh,
  isRefreshing,
  searchQuery,
  onSearchChange,
  hasMore,
  onLoadMore,
  isLoadingMore,
  onSelectAll,
  totalCount,
  isLoading,
}) => {
  const scrollContainerRef = useRef(null);
  const loadMoreSentinelRef = useRef(null);

  useEffect(() => {
    const sentinelEl = loadMoreSentinelRef.current;
    const rootEl = scrollContainerRef.current;
    if (!hasMore || !sentinelEl || !rootEl) return;

    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting && !isLoadingMore && hasMore) {
          onLoadMore?.();
        }
      },
      { root: rootEl, rootMargin: '100px', threshold: 0.1 }
    );

    observer.observe(sentinelEl);
    return () => observer.disconnect();
  }, [hasMore, isLoadingMore, onLoadMore, tables.length]);

  return (
    <div className="flex-1 flex flex-col overflow-hidden">
      <div className="px-4 py-3 border-b border-white/10 bg-[#1B1C21] sticky top-0 z-20">
        <div className="flex items-center justify-between gap-2 mb-3">
          <div className="flex-1">
            <h3 className="text-lg font-semibold text-white">{title}</h3>
            <p className="text-sm text-gray-400 mt-1">
              {tables.filter((t) => t.checked).length} of {totalCount || tables.length} selected
            </p>
          </div>
          <div className="flex items-center gap-2 flex-shrink-0">
            {schemaType === 'recommended' && (
              <>
                <Button
                  onClick={onSelectAll}
                  variant="outline"
                  size="sm"
                  className="flex items-center gap-2 border-white/15 bg-[#11131A] text-gray-200 hover:bg-white/10 hover:text-white"
                >
                  {tables.filter((t) => t.is_available).every((t) => t.checked) ? 'Deselect All' : 'Select All'}
                </Button>
                <Button
                  onClick={onRefresh}
                  disabled={isRefreshing}
                  variant="outline"
                  size="sm"
                  className="flex items-center gap-2 border-blue-400/40 bg-blue-500/15 text-blue-200 hover:bg-blue-500/25 hover:text-white"
                >
                  <RotateCw className={`w-4 h-4 ${isRefreshing ? 'animate-spin' : ''}`} />
                  {isRefreshing ? 'Refreshing...' : 'Refresh'}
                </Button>
                <Button
                  onClick={onApprove}
                  disabled={isApproving}
                  className="flex items-center gap-2 bg-emerald-500/25 text-emerald-200 border border-emerald-400/40 hover:bg-emerald-500/35 hover:text-white"
                  size="sm"
                >
                  {isApproving ? (
                    <>
                      <Loader className="w-4 h-4 animate-spin" />
                      Saving...
                    </>
                  ) : (
                    <>
                      <Check className="w-4 h-4" />
                      Approve
                    </>
                  )}
                </Button>
              </>
            )}
          </div>
        </div>

        <div className="relative">
          <Search className="absolute left-2 top-1/2 transform -translate-y-1/2 w-4 h-4 text-gray-500" />
          <input
            type="text"
            placeholder="Search tables..."
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
            className="w-full pl-8 pr-3 py-2 text-sm border border-white/10 bg-[#11131A] text-white rounded focus:outline-none focus:ring-2 focus:ring-blue-500 placeholder:text-gray-500"
          />
        </div>
      </div>

      {tables.length === 0 ? (
        <div className="flex items-center justify-center py-8">
          {isLoading ? (
            <div className="flex items-center gap-2 text-gray-300">
              <Loader className="w-4 h-4 animate-spin text-blue-600" />
              <span>Loading tables...</span>
            </div>
          ) : (
            <p className="text-gray-400">No tables available</p>
          )}
        </div>
      ) : (
        <div className="flex-1 overflow-y-auto" ref={scrollContainerRef}>
          {tables.map((table) => (
            <TableRow
              key={table.id}
              table={table}
              schemaType={schemaType}
              isExpanded={expandedTables[`${schemaType}_${table.id}`]}
              onToggle={toggleTableExpanded}
              onTableCheck={handleTableCheckChange}
              onColumnCheck={handleColumnCheckChange}
              expandedMessages={expandedMessages}
              onToggleMessage={onToggleMessage}
            />
          ))}

          {hasMore && (
            <div ref={loadMoreSentinelRef} className="py-4 flex justify-center">
              {isLoadingMore ? (
                <div className="flex items-center gap-2">
                  <Loader className="w-4 h-4 animate-spin text-blue-600" />
                  <span className="text-sm text-gray-300">Loading more tables...</span>
                </div>
              ) : (
                <span className="text-xs text-gray-500">Scroll for more</span>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
});

TableSchemaSectionBase.displayName = 'TableSchemaSectionBase';

export default TableSchemaSectionBase;
