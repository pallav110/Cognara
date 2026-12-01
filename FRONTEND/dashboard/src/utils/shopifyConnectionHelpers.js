/**
 * Utility functions for identifying and working with Shopify connections
 */

/**
 * Identifies if a connection is a Shopify connection
 * Shopify connections have names like "Shopify - myshop.myshopify.com"
 * 
 * @param {Object} connection - The connection object
 * @returns {boolean} - True if the connection is a Shopify connection
 */
export const normalizeShopIdentifier = (value) => {
  if (!value) return '';
  let normalized = String(value).trim().toLowerCase();
  normalized = normalized.replace(/^https?:\/\//, '');
  normalized = normalized.replace(/\/$/, '');
  normalized = normalized.replace(/^shop_/, '');
  normalized = normalized.replace(/\s+/g, '-');
  normalized = normalized.replace(/_/g, '-');
  if (!normalized) return '';
  if (!normalized.includes('.')) {
    normalized = `${normalized}.myshopify.com`;
  }
  return normalized;
};

const SHOP_DOMAIN_REGEX = /([a-z0-9][a-z0-9-]*\.myshopify\.com)/i;
const SHOP_SCHEMA_HINT_REGEX = /^shop[_-]/i;

const extractDomainFromName = (name = '') => {
  if (!name) return '';
  const cleaned = name.replace(/^Shopify\s*-\s*/i, '').trim();
  if (cleaned.endsWith('.myshopify.com')) {
    return normalizeShopIdentifier(cleaned);
  }
  const match = cleaned.match(SHOP_DOMAIN_REGEX);
  if (match?.[1]) {
    return normalizeShopIdentifier(match[1]);
  }
  return '';
};

const extractFromSchema = (connection) => {
  const schema = connection?.schema_name || connection?.schema;
  if (!schema) return '';
  const name = String(schema).trim();
  const type = String(connection?.type || '').toLowerCase();
  const hasExplicitType = type === 'shopify';
  const hasHint =
    SHOP_SCHEMA_HINT_REGEX.test(name) ||
    name.toLowerCase().includes('shopify') ||
    name.toLowerCase().includes('.myshopify');
  if (!hasExplicitType && !hasHint) {
    return '';
  }
  if (/\.myshopify\.com$/i.test(name)) {
    return normalizeShopIdentifier(name);
  }
  const withoutSuffix = name.replace(/_analytics$/i, '').replace(/_warehouse$/i, '');
  return normalizeShopIdentifier(withoutSuffix);
};

export const getShopDomainFromConnection = (connection) => {
  if (!connection) return null;
  if (connection.shopDomain) {
    const normalized = normalizeShopIdentifier(connection.shopDomain);
    if (normalized) return normalized;
  }
  const fromName = extractDomainFromName(connection.connectionName || connection.name || '');
  if (fromName) return fromName;
  const fromSchema = extractFromSchema(connection);
  if (fromSchema) return fromSchema;
  if (connection.metadata?.shopDomain) {
    const normalized = normalizeShopIdentifier(connection.metadata.shopDomain);
    if (normalized) return normalized;
  }
  return null;
};

export const isShopifyConnection = (connection) => {
  if (!connection) return false;
  if (connection.type && String(connection.type).toLowerCase() === 'shopify') {
    return true;
  }
  if (connection.connectionName && connection.connectionName.startsWith('Shopify -')) {
    return true;
  }
  const nameLower = (connection.connectionName || '').toLowerCase();
  if (nameLower.includes('.myshopify.com')) {
    return true;
  }
  if (connection.metadata?.platform === 'shopify' || connection.metadata?.source === 'shopify') {
    return true;
  }
  return !!getShopDomainFromConnection(connection);
};

/**
 * Sorts connections array with Shopify connections first, then others alphabetically
 * 
 * @param {Array} connections - Array of connection objects
 * @returns {Array} - Sorted array of connections
 */
export const sortConnectionsWithShopifyFirst = (connections) => {
  if (!Array.isArray(connections)) return [];
  
  return [...connections].sort((a, b) => {
    const aIsShopify = isShopifyConnection(a);
    const bIsShopify = isShopifyConnection(b);
    
    // Shopify connections come first
    if (aIsShopify && !bIsShopify) return -1;
    if (!aIsShopify && bIsShopify) return 1;
    
    // Within the same type, sort alphabetically by name
    return a.connectionName.localeCompare(b.connectionName);
  });
};

