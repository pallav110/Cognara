import React, { memo } from 'react';
import TableSchemaSectionBase from './TableSchemaSectionBase';

const CurrentSchemaPanel = memo((props) => {
  return (
    <TableSchemaSectionBase
      title="Current Schema"
      schemaType="original"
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
      totalCount={props.totalCount}
      isLoading={props.isLoading}
    />
  );
});

CurrentSchemaPanel.displayName = 'CurrentSchemaPanel';

export default CurrentSchemaPanel;
