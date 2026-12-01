import React, { useState } from 'react';
import { ShoppingCart, ExternalLink, ArrowRight } from 'lucide-react';
import { API_BASE_URL } from '../config/api';

const generateState = () => {
  const array = new Uint8Array(16);
  window.crypto.getRandomValues(array);
  return Array.from(array).map((b) => b.toString(16).padStart(2, '0')).join('');
};

const INSTALL_LINK = 'https://admin.shopify.com/oauth/install_custom_app?client_id=96302d3ff3dd96c820b015b0ef863424&no_redirect=true&signature=eyJleHBpcmVzX2F0IjoxNzY1MjU4NzkyLCJwZXJtYW5lbnRfZG9tYWluIjoiZGJ0LXRlc3RpbmcubXlzaG9waWZ5LmNvbSIsImNsaWVudF9pZCI6Ijk2MzAyZDNmZjNkZDk2YzgyMGIwMTViMGVmODYzNDI0IiwicHVycG9zZSI6ImN1c3RvbV9hcHAiLCJtZXJjaGFudF9vcmdhbml6YXRpb25faWQiOjE5NDU0Nzk3MH0%3D--6329f6e6c230bb9c67e7719ccc2c79d3e9419ad3';

const ShopifyConnect = () => {
  const [step, setStep] = useState(1); // 1: install message, 2: shop input
  const [shopDomain, setShopDomain] = useState('');
  const [error, setError] = useState('');
  const [isRedirecting, setIsRedirecting] = useState(false);

  const handleConnect = () => {
    setError('');
    const normalized = shopDomain.trim().toLowerCase();
    if (!normalized) {
      setError('Enter your Shopify shop domain');
      return;
    }
    const hasSuffix = normalized.endsWith('.myshopify.com');
    const shop = hasSuffix ? normalized : `${normalized}.myshopify.com`;

    const callbackUrl = `${window.location.origin}/shopify/callback`;
    const state = generateState();
    try {
      localStorage.setItem('shopify_oauth_state', state);
      localStorage.setItem('shopify_shop', shop);
    } catch (e) {
      // ignore storage errors
    }

    // Backend should start OAuth with Shopify and redirect user to Shopify consent
    // Adjust the path if your backend differs
    const startUrl = `${API_BASE_URL}/shopify/auth?shop=${encodeURIComponent(shop)}&redirect_uri=${encodeURIComponent(callbackUrl)}&state=${encodeURIComponent(state)}`;
    setIsRedirecting(true);
    window.location.href = startUrl;
  };

  // Step 1: Show install message
  if (step === 1) {
    return (
      <div className="border border-gray-200 rounded-lg p-6 bg-white">
        <div className="flex items-start gap-3 mb-4">
          <div className="w-8 h-8 rounded-md bg-emerald-600 text-white flex items-center justify-center flex-shrink-0">
            <ShoppingCart size={18} />
          </div>
          <div className="flex-1">
            <h3 className="text-sm font-semibold text-gray-900 mb-2">Connect Your Shopify Store</h3>
            <p className="text-xs text-gray-600 mb-4">
              To get started, you need to install our app in your Shopify store. Click the button below to install the app, then come back here to complete the connection.
            </p>
            <div className="bg-blue-50 border border-blue-200 rounded-md p-3 mb-4">
              <p className="text-xs text-blue-800 font-medium mb-2">Installation Steps:</p>
              <ol className="text-xs text-blue-700 space-y-1 list-decimal list-inside">
                <li>Click the "Install App" button below</li>
                <li>Complete the installation in your Shopify admin</li>
                <li>Return here and click "Continue" to enter your shop details</li>
              </ol>
            </div>
            <div className="flex flex-col sm:flex-row gap-2">
              <a
                href={INSTALL_LINK}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center justify-center px-4 py-2 rounded-md text-sm text-white bg-emerald-600 hover:bg-emerald-700 transition-colors"
              >
                <ExternalLink size={14} className="mr-2" />
                Install App in Shopify
              </a>
              <button
                onClick={() => setStep(2)}
                className="inline-flex items-center justify-center px-4 py-2 rounded-md text-sm text-gray-700 bg-gray-100 hover:bg-gray-200 border border-gray-300 transition-colors"
                type="button"
              >
                Continue
                <ArrowRight size={14} className="ml-2" />
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  // Step 2: Show shop input form
  return (
    <div className="border border-gray-200 rounded-lg p-4 bg-white">
      <div className="flex items-start gap-3 mb-3">
        <div className="w-8 h-8 rounded-md bg-emerald-600 text-white flex items-center justify-center">
          <ShoppingCart size={18} />
        </div>
        <div className="flex-1">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-gray-900">Shopify</h3>
          </div>
          <p className="text-xs text-gray-600 mt-1">Enter your Shopify shop domain to complete the connection.</p>
        </div>
      </div>

      <div className="flex flex-col sm:flex-row gap-2 items-stretch sm:items-center">
        <div className="flex-1">
          <input
            type="text"
            value={shopDomain}
            onChange={(e) => setShopDomain(e.target.value)}
            placeholder="your-shop or your-shop.myshopify.com"
            className="w-full px-3 py-2 border border-gray-300 rounded-md text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            onKeyPress={(e) => {
              if (e.key === 'Enter') {
                handleConnect();
              }
            }}
          />
        </div>
        <button
          onClick={handleConnect}
          disabled={isRedirecting}
          className={`inline-flex items-center justify-center px-3 py-2 rounded-md text-sm text-white ${isRedirecting ? 'bg-gray-400 cursor-not-allowed' : 'bg-emerald-600 hover:bg-emerald-700'}`}
          title="Connect Shopify"
          type="button"
        >
          <ExternalLink size={14} className="mr-2" />
          {isRedirecting ? 'Redirecting…' : 'Connect'}
        </button>

      </div>
      {error && <p className="text-xs text-red-600 mt-2">{error}</p>}
    </div>
  );
};

export default ShopifyConnect;


