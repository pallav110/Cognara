import React, { useEffect } from 'react';
import { useGetShopifyIngestionsQuery, useGetShopifyInstallationsQuery } from '../store/api/connectionsApi';
import { formatDateTimeForUser } from '../utils/timeFormatter';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const statusColor = (status) => {
  switch ((status || '').toLowerCase()) {
    case 'active': return 'text-green-700 bg-green-50 border-green-200';
    case 'syncing':
    case 'initializing': return 'text-blue-700 bg-blue-50 border-blue-200';
    case 'failed': return 'text-red-700 bg-red-50 border-red-200';
    default: return 'text-gray-700 bg-gray-50 border-gray-200';
  }
};

const ShopifyStatus = () => {
  const { data: ingestions = EMPTY_ARRAY, refetch: refetchIngestions } = useGetShopifyIngestionsQuery(undefined, { pollingInterval: 10000 });
  const { data: installations = EMPTY_ARRAY, refetch: refetchInstallations } = useGetShopifyInstallationsQuery(undefined, { pollingInterval: 30000 });

  useEffect(() => {
    // kick an immediate fetch on mount
    refetchIngestions();
    refetchInstallations();
  }, [refetchIngestions, refetchInstallations]);

  return (
    <div className="bg-white border border-gray-200 rounded-lg p-4 mt-4">
      <div className="flex items-center justify-between mb-2">
        <h3 className="text-sm font-semibold text-gray-800">Shopify Sync Status</h3>
        <button
          onClick={() => { refetchIngestions(); refetchInstallations(); }}
          className="text-xs px-2 py-1 border border-gray-300 rounded-md hover:bg-gray-50"
        >Refresh</button>
      </div>
      <div className="space-y-3">
        {Array.isArray(ingestions) && ingestions.length > 0 ? (
          ingestions.map((row) => (
            <div key={row.id || row.shop} className={`text-xs border rounded-md p-3 ${statusColor(row.status)}`}>
              <div className="flex items-center justify-between">
                <div className="font-medium">{row.shop || row.schema_name}</div>
                <div className="capitalize">{row.status}</div>
              </div>
              {row.last_sync_at && (
                <div className="mt-1 text-gray-600">
                  Last sync: {formatDateTimeForUser(row.last_sync_at)}
                </div>
              )}
              {row.schema_name && (
                <div className="mt-1 text-gray-600">Schema: {row.schema_name}</div>
              )}
            </div>
          ))
        ) : (
          <div className="text-xs text-gray-500">No ingestions yet.</div>
        )}
      </div>

      {Array.isArray(installations) && installations.length > 0 && (
        <div className="mt-4">
          <div className="text-xs font-semibold text-gray-700 mb-2">Installations</div>
          <div className="space-y-2">
            {installations.map((ins) => (
              <div key={ins.id || ins.shop} className="text-xs border border-gray-200 rounded-md p-2">
                <div className="flex items-center justify-between">
                  <div>{ins.shop}</div>
                  <div className="text-gray-600">{ins.schema_name}</div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
};

export default ShopifyStatus;































