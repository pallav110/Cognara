// API Configuration
const getWindowLocationDefaults = () => {
  if (typeof window !== 'undefined' && window.location) {
    return {
      protocol: window.location.protocol || 'https:',
      hostname: window.location.hostname || 'localhost',
      origin: window.location.origin || `${window.location.protocol}//${window.location.hostname}`,
    };
  }

  return {
    protocol: 'http:',
    hostname: 'localhost',
    origin: 'http://localhost:3000',
  };
};

const removeTrailingSlash = (value) => value.replace(/\/+$/, '');

const normalizeBackendUrl = (rawUrl) => {
  const trimmed = (rawUrl || '').trim();
  if (!trimmed) {
    return null;
  }

  const { protocol, hostname, origin } = getWindowLocationDefaults();

  if (/^https?:\/\//i.test(trimmed)) {
    return removeTrailingSlash(trimmed);
  }

  if (trimmed.startsWith('//')) {
    return removeTrailingSlash(`${protocol}${trimmed}`);
  }

  if (/^:\d+$/.test(trimmed)) {
    return `${protocol}//${hostname}${trimmed}`;
  }

  if (/^\d+$/.test(trimmed)) {
    return `${protocol}//${hostname}:${trimmed}`;
  }

  if (trimmed.startsWith('/')) {
    return `${origin}${trimmed}`;
  }

  // Treat bare domains or hosts (e.g. "api.example.com") as relative to current protocol
  return removeTrailingSlash(`${protocol}//${trimmed}`);
};

const getBackendUrl = () => {
  const backendURL = import.meta.env.VITE_BACKEND_URL;

  if (backendURL) {
    return normalizeBackendUrl(backendURL) || '/api';
  }

  console.warn('VITE_BACKEND_URL is not set, falling back to /api proxy');
  return '/api';
};

export const API_BASE_URL = getBackendUrl();

// Helper function to get full API URL for a specific endpoint
export const getApiUrl = (endpoint) => {
  const baseSafe = API_BASE_URL || '/api';
  const baseUrl = baseSafe.endsWith('/') ? baseSafe.slice(0, -1) : baseSafe;
  const cleanEndpoint = endpoint.startsWith('/') ? endpoint.slice(1) : endpoint;
  return `${baseUrl}/${cleanEndpoint}`;
};