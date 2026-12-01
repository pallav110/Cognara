import React, { memo } from 'react';
import TableSchemaSectionBase from './TableSchemaSectionBase';

const RecommendedSchemaPanel = memo((props) => {
  return (
    <TableSchemaSectionBase
      title="AI-Recommended"
      schemaType="recommended"
      tables={props.tables}
      expandedTables={props.expandedTables}
      toggleTableExpanded={props.toggleTableExpanded}
      handleTableCheckChange={props.handleTableCheckChange}
      handleColumnCheckChange={props.handleColumnCheckChange}
      expandedMessages={props.expandedMessages}
      onToggleMessage={props.onToggleMessage}
      onApprove={props.onApprove}
      isApproving={props.isApproving}
      onRefresh={props.onRefresh}
      isRefreshing={props.isRefreshing}
      searchQuery={props.searchQuery}
      onSearchChange={props.onSearchChange}
      hasMore={props.hasMore}
      onLoadMore={props.onLoadMore}
      isLoadingMore={props.isLoadingMore}
      onSelectAll={props.onSelectAll}
      totalCount={props.totalCount}
      isLoading={props.isLoading}
    />
  );
});

RecommendedSchemaPanel.displayName = 'RecommendedSchemaPanel';

export default RecommendedSchemaPanel;
