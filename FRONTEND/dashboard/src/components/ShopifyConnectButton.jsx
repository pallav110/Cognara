import React, { useState } from 'react';
import { API_BASE_URL } from '../config/api';

const ShopifyConnectButton = () => {
  const [shop, setShop] = useState('');
  const [error, setError] = useState('');

  const handleStartInstall = () => {
    setError('');
    const normalized = (shop || '').trim().toLowerCase();
    if (!normalized) {
      setError('Enter your shop subdomain, e.g., my-store');
      return;
    }

    const shopDomain = normalized.endsWith('.myshopify.com') ? normalized : `${normalized}.myshopify.com`;
    const state = crypto.getRandomValues(new Uint32Array(4)).join('-');
    const redirectUri = `${window.location.origin}/shopify/callback`;

    try {
      localStorage.setItem('shopify_oauth_state', state);
      localStorage.setItem('shopify_shop', shopDomain);
    } catch (e) {}

    const authUrl = `${API_BASE_URL}/shopify/auth?shop=${encodeURIComponent(shopDomain)}&state=${encodeURIComponent(state)}&redirect_uri=${encodeURIComponent(redirectUri)}`;
    window.location.assign(authUrl);
  };

  return (
    <div className="bg-white border border-gray-200 rounded-lg p-4">
      <h3 className="text-sm font-semibold text-gray-800 mb-2">Shopify</h3>
      <p className="text-xs text-gray-600 mb-3">Connect your Shopify store via OAuth. We will provision an Airbyte sync automatically.</p>
      <div className="flex items-center gap-2">
        <input
          type="text"
          value={shop}
          onChange={(e) => setShop(e.target.value)}
          placeholder="your-shop (no https)"
          className="flex-1 px-3 py-2 text-sm border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
        <button
          onClick={handleStartInstall}
          className="px-3 py-2 text-sm bg-black text-white rounded-md hover:bg-gray-800"
        >
          Connect
        </button>
      </div>
      {error && <div className="text-xs text-red-600 mt-2">{error}</div>}
    </div>
  );
};

export default ShopifyConnectButton;





