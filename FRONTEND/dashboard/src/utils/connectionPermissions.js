/** Effective permission for the current user on a connection row. */
export function getConnectionPermission(connection) {
  if (connection?.permission === 'read' || connection?.permission === 'delete') {
    return connection.permission;
  }
  return connection?.is_shared ? 'read' : 'delete';
}

export function canEditConnectionCredentials(connection) {
  return getConnectionPermission(connection) === 'delete' && !connection?.is_shared;
}

export function canManageConnectionSharing(connection) {
  return getConnectionPermission(connection) === 'delete';
}

export function isReadOnlyConnection(connection) {
  return getConnectionPermission(connection) === 'read';
}
