import React from 'react';
import { getAllShopifyAirbyteConnections } from '../utils/shopifyAirbyteStorage';
import { useTriggerAirbyteSyncMutation } from '../store/api/connectionsApi';

const ShopifyIntegrationActions = () => {
  const [triggerSync, { isLoading }] = useTriggerAirbyteSyncMutation();
  const entries = Object.entries(getAllShopifyAirbyteConnections());

  if (entries.length === 0) {
    return null;
  }

  const handleResync = async (connectionId) => {
    try {
      await triggerSync(connectionId).unwrap();
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_SUCCESS',
            data: {
              message: 'Resync triggered. Check status shortly.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    } catch (e) {
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: e?.data?.detail || e?.message || 'Failed to trigger sync',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    }
  };

  return (
    <div className="mb-6 border border-gray-200 rounded-lg p-4 bg-white">
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-sm font-semibold text-gray-800">Shopify → Airbyte</h3>
      </div>
      <div className="space-y-3">
        {entries.map(([shop, data]) => (
          <div key={shop} className="text-sm flex items-center justify-between">
            <div className="text-gray-700">
              <div className="font-medium">{shop}</div>
              <div className="text-xs text-gray-600">Schema: {data.schema}</div>
              <div className="text-xs text-gray-500">Connection: {data.connectionId}</div>
            </div>
            <button
              onClick={() => handleResync(data.connectionId)}
              disabled={isLoading}
              className={`px-3 py-1.5 rounded-md text-xs font-medium ${isLoading ? 'bg-gray-300 text-gray-500' : 'bg-blue-600 text-white hover:bg-blue-700'}`}
            >
              {isLoading ? 'Triggering…' : 'Resync'}
            </button>
          </div>
        ))}
      </div>
    </div>
  );
};

export default ShopifyIntegrationActions;







