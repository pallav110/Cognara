import React, { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { API_BASE_URL } from '../config/api';
import { saveShopifyAirbyteConnection } from '../utils/shopifyAirbyteStorage';
import { authenticatedFetchJson } from '../utils/authenticatedFetch';
import { getAuthHeader } from '../utils/tokenManager';

const ShopifyCallback = () => {
  const navigate = useNavigate();
  const [message, setMessage] = useState('Completing Shopify connection…');
  const [currentStep, setCurrentStep] = useState(0)
  const totalSteps = 13;
  const [error, setError] = useState('');
  const [isRetrying, setIsRetrying] = useState(false);
  const [showSuccessModal, setShowSuccessModal] = useState(false);
  const [showStreamErrorModal, setShowStreamErrorModal] = useState(false);
  const [successDetails, setSuccessDetails] = useState(null);
  const [syncTriggering, setSyncTriggering] = useState(false);
  const [syncFeedback, setSyncFeedback] = useState({ type: null, message: '' });

  const hasSubmittedRef = useRef(false);

  // Get user-specific sessionStorage key
  const getSessionStorageKey = () => {
    try {
      const userStr = localStorage.getItem('user');
      if (userStr) {
        const user = JSON.parse(userStr);
        return `shopify_callback_processed_${user.id || user.email || 'default'}`;
      }
    } catch (e) {
      // ignore
    }
    return 'shopify_callback_processed';
  };

  const complete = async () => {
    try { console.log('[ShopifyCallback] begin complete()'); } catch(_) {}
    const params = new URLSearchParams(window.location.search);
    const payload = {};
    params.forEach((value, key) => {
      payload[key] = value;
    });

    // include stored state/shop for validation/context
    let expectedState;
    try {
      expectedState = localStorage.getItem('shopify_oauth_state') || undefined;
      payload.shop = payload.shop || localStorage.getItem('shopify_shop') || undefined;
    } catch (e) {
      // ignore
    }

    if (expectedState && payload.state && payload.state !== expectedState) {
      setMessage('');
      setError('OAuth state mismatch. Please restart the Shopify connection.');
      return;
    }

    // Basic validation: ensure OAuth params are present
    if (!payload.shop && !payload.code) {
      setMessage('');
      setError('Missing OAuth parameters. Please restart the Shopify connection.');
      return;
    }

    try {
      hasSubmittedRef.current = true;
      const sessionKey = getSessionStorageKey();
      
      // POST callback details and handle streaming progress
      const controller = new AbortController();
      const detailsUrl = `${API_BASE_URL}/shopify-details-stream`;
      try { console.log('[ShopifyCallback] Streaming POST to', detailsUrl, { payload }); } catch (_) {}
      const payloadToSend = { ...payload };
      delete payloadToSend.expected_state;

      const resp = await fetch(detailsUrl, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Accept': 'text/event-stream',
          ...getAuthHeader(),
        },
        credentials: 'include',
        body: JSON.stringify(payloadToSend),
        signal: controller.signal,
      });
      if (resp.status === 401 || resp.status === 403) {
        throw new Error('Not authenticated');
      }
      if (!resp.ok || !resp.body) {
        let errMsg = `Failed to process Shopify details (${resp.status})`;
        try {
          const err = await resp.json();
          if (err?.detail) errMsg = err.detail;
        } catch (_) {}
        throw new Error(errMsg);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';
      let finalData = null;

      const processBuffer = () => {
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';
        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed) continue;
          if (trimmed.startsWith('data:')) {
            const jsonStr = trimmed.slice(5).trim();
            try {
              const evt = JSON.parse(jsonStr);
              if (typeof evt.step === 'number') {
                setCurrentStep(evt.step);
              }
              if (evt.message) {
                setMessage(evt.message);
              }
              if (evt.is_final) {
                if (evt.status === 'success') {
                  finalData = evt.data || {};
                } else if (evt.status === 'error') {
                  throw new Error(evt.message || 'Shopify setup failed');
                }
              }
            } catch (e) {
              try { console.warn('[ShopifyCallback] Failed to parse event line', e, jsonStr); } catch(_) {}
            }
          }
        }
      };

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        processBuffer();
      }
      buffer += decoder.decode();
      processBuffer();

      if (!finalData) {
        // Stream ended without final result - show error modal
        setShowStreamErrorModal(true);
        setMessage('');
        hasSubmittedRef.current = false; // Allow retry
        return;
      }

      // Standardize fields based on final data
      const shopDomain = finalData?.shop_domain || finalData?.shop || payload.shop;
      const schema =
        finalData?.schema_name ||
        finalData?.schema ||
        finalData?.schemaName;
      const connectionId =
        finalData?.connection_id ||
        finalData?.connectionId ||
        finalData?.airbyte_connection_id ||
        finalData?.airbyteConnectionId;
      const installationId =
        finalData?.installation_id ||
        finalData?.installationId ||
        finalData?.ingestion_id ||
        finalData?.ingestionId ||
        finalData?.connectionContext?.installation_id ||
        finalData?.connectionContext?.installationId;

      // Persist minimal context for later UI
      if (shopDomain && schema && connectionId) {
        try {
          saveShopifyAirbyteConnection(shopDomain, {
            connectionId,
            schema,
            sourceId: finalData?.source_id || finalData?.sourceId,
            destinationId: finalData?.destination_id || finalData?.destinationId,
          });
        } catch (_) {}
      }

      // Streaming flow handles provisioning; show success modal
      // cleanup
      try {
        localStorage.removeItem('shopify_oauth_state');
        localStorage.removeItem('shopify_shop');
        // Mark processed after success, then clear key
        sessionStorage.setItem(sessionKey, 'true');
        sessionStorage.removeItem(sessionKey);
      } catch (e) {}
      // Show success modal instead of redirecting
      setSuccessDetails({
        shopDomain,
        connectionId,
        installationId: installationId || finalData?.id,
      });
      setShowSuccessModal(true);
    } catch (err) {
      console.error('Shopify connection error:', err);
      const errorMessage = err.message || 'Failed to save Shopify details. Please try again.';
      setError(errorMessage);
      setMessage('');
      hasSubmittedRef.current = false; // Allow retry
    }
  };

  const handleRetry = () => {
    setError('');
    setMessage('Completing Shopify connection…');
    setIsRetrying(true);
    hasSubmittedRef.current = false;
    
    // Clear the sessionStorage flag to allow retry
    try {
      const sessionKey = getSessionStorageKey();
      sessionStorage.removeItem(sessionKey);
    } catch (e) {
      // ignore
    }
    
    complete().finally(() => {
      setIsRetrying(false);
    });
  };

  const handleSyncNow = async () => {
    if (!successDetails?.installationId || !successDetails?.connectionId) {
      setSyncFeedback({
        type: 'error',
        message: 'Missing installation information. Please open Connections to sync manually.',
      });
      return;
    }

    try {
      setSyncTriggering(true);
      setSyncFeedback({ type: null, message: '' });

      await authenticatedFetchJson(
        `${API_BASE_URL}/airbyte/sync/${successDetails.installationId}`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            jobType: 'sync',
            connectionId: successDetails.connectionId,
          }),
        }
      );

      setSyncFeedback({
        type: 'success',
        message: 'Sync started! You can monitor progress in Connections.',
      });
    } catch (err) {
      console.error('Failed to trigger sync:', err);
      setSyncFeedback({
        type: 'error',
        message: err?.data?.detail || err?.message || 'Failed to start sync. Try again from Connections.',
      });
    } finally {
      setSyncTriggering(false);
    }
  };

  useEffect(() => {
    // Guard against double-invocation in React 18 StrictMode (dev) and refreshes
    if (hasSubmittedRef.current && !isRetrying) {
      return;
    }
    
    const sessionKey = getSessionStorageKey();
    const alreadyProcessed = sessionStorage.getItem(sessionKey);
    if (alreadyProcessed === 'true' && !isRetrying) {
      return;
    }

    complete();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [navigate, isRetrying]);

  return (
    <>
      <div className="min-h-screen bg-gray-50 flex items-center justify-center p-4">
        <div className="bg-white border border-gray-200 rounded-lg p-6 w-full max-w-md text-center">
          {message && <p className="text-sm text-gray-700 mb-4">{message}</p>}
          {currentStep > 0 && (
            <div className="mb-4">
              <div className="w-full bg-gray-200 rounded-full h-2">
                <div
                  className="bg-blue-600 h-2 rounded-full transition-all"
                  style={{ width: `${Math.min(100, Math.round((currentStep / totalSteps) * 100))}%` }}
                />
              </div>
              <p className="mt-2 text-xs text-gray-500">
                Step {Math.min(currentStep, totalSteps)} of {totalSteps}
              </p>
            </div>
          )}
          {error && (
            <div className="space-y-3">
              <p className="text-sm text-red-600 mb-3">{error}</p>
              <button
                onClick={handleRetry}
                disabled={isRetrying}
                className={`px-4 py-2 rounded-md text-sm font-medium ${
                  isRetrying
                    ? 'bg-gray-300 text-gray-500 cursor-not-allowed'
                    : 'bg-blue-600 text-white hover:bg-blue-700'
                }`}
              >
                {isRetrying ? 'Retrying…' : 'Retry Connection'}
              </button>
              <button
                onClick={() => navigate('/settings')}
                className="ml-2 px-4 py-2 rounded-md text-sm font-medium text-gray-700 bg-gray-200 hover:bg-gray-300"
              >
                Go to Settings
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Success Modal */}
      {showSuccessModal && (
        <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 p-4">
          <div className="bg-white rounded-lg p-8 max-w-md w-full text-center shadow-xl">
            {/* Checkmark Icon */}
            <div className="mx-auto flex items-center justify-center h-16 w-16 rounded-full bg-green-100 mb-4">
              <svg
                className="h-10 w-10 text-green-600"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
                xmlns="http://www.w3.org/2000/svg"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M5 13l4 4L19 7"
                />
              </svg>
            </div>
            
            {/* Success Message */}
            <h2 className="text-xl font-semibold text-gray-900 mb-2">
              Shopify Connected Successfully!
            </h2>
            <p className="text-sm text-gray-600 mb-6">
              You can start your first sync now or manage it later from Connections.
            </p>
            
            {/* Action Buttons */}
            <div className="space-y-3">
              {successDetails?.installationId && successDetails?.connectionId && (
                <button
                  onClick={handleSyncNow}
                  disabled={syncTriggering}
                  className={`w-full px-4 py-2 rounded-md text-sm font-medium transition-colors ${
                    syncTriggering
                      ? 'bg-gray-300 text-gray-600 cursor-not-allowed'
                      : 'bg-green-600 text-white hover:bg-green-700'
                  }`}
                >
                  {syncTriggering ? 'Starting Sync…' : 'Sync Shopify Now'}
                </button>
              )}

              <button
                onClick={() => navigate('/settings')}
                className="w-full px-4 py-2 bg-blue-600 text-white rounded-md text-sm font-medium hover:bg-blue-700 transition-colors"
              >
                Go to Connections
              </button>
            </div>

            {syncFeedback.message && (
              <p
                className={`mt-4 text-sm ${
                  syncFeedback.type === 'success' ? 'text-green-600' : 'text-red-600'
                }`}
              >
                {syncFeedback.message}
              </p>
            )}
          </div>
        </div>
      )}

      {/* Stream Error Modal */}
      {showStreamErrorModal && (
        <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 p-4">
          <div className="bg-white rounded-lg p-8 max-w-md w-full text-center shadow-xl">
            {/* Red Cross Icon */}
            <div className="mx-auto flex items-center justify-center h-16 w-16 rounded-full bg-red-100 mb-4">
              <svg
                className="h-10 w-10 text-red-600"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
                xmlns="http://www.w3.org/2000/svg"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M6 18L18 6M6 6l12 12"
                />
              </svg>
            </div>
            
            {/* Error Message */}
            <h2 className="text-xl font-semibold text-gray-900 mb-3">
              Connection Setup Failed
            </h2>
            <div className="text-sm text-gray-600 mb-6 space-y-2">
              <p>
                Please check if the same connection is already being created.
              </p>
              <p>
                If not, please contact support for assistance.
              </p>
            </div>
            
            {/* Action Buttons */}
            <div className="space-y-2">
              <button
                onClick={() => {
                  setShowStreamErrorModal(false);
                  handleRetry();
                }}
                disabled={isRetrying}
                className={`w-full px-4 py-2 rounded-md text-sm font-medium ${
                  isRetrying
                    ? 'bg-gray-300 text-gray-500 cursor-not-allowed'
                    : 'bg-blue-600 text-white hover:bg-blue-700'
                } transition-colors`}
              >
                {isRetrying ? 'Retrying…' : 'Retry Connection'}
              </button>
              <button
                onClick={() => navigate('/settings')}
                className="w-full px-4 py-2 rounded-md text-sm font-medium text-gray-700 bg-gray-200 hover:bg-gray-300 transition-colors"
              >
                Go to Settings
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
};

export default ShopifyCallback;


