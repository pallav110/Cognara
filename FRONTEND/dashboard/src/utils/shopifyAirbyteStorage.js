import { normalizeShopIdentifier } from './shopifyConnectionHelpers';

const STORAGE_KEY = 'shopify_airbyte_connections';

export const saveShopifyAirbyteConnection = (shopDomain, data) => {
  try {
    const existing = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
    const normalizedKey = normalizeShopIdentifier(shopDomain);
    const payload = {
      connectionId: data.connectionId,
      schema: data.schema,
      sourceId: data.sourceId,
      destinationId: data.destinationId,
      savedAt: new Date().toISOString(),
    };
    if (normalizedKey) {
      existing[normalizedKey] = payload;
    }
    if (!normalizedKey || normalizedKey !== shopDomain) {
      existing[shopDomain] = payload;
    }
    localStorage.setItem(STORAGE_KEY, JSON.stringify(existing));
  } catch (e) {
    // ignore storage errors
  }
};

export const getShopifyAirbyteConnection = (shopDomain) => {
  try {
    const existing = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
    const normalizedKey = normalizeShopIdentifier(shopDomain);
    return existing[shopDomain] || existing[normalizedKey] || null;
  } catch (e) {
    return null;
  }
};

export const getAllShopifyAirbyteConnections = () => {
  try {
    const existing = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
    return existing;
  } catch (e) {
    return {};
  }
};















