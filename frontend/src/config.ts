import axios from 'axios';

export const PRIMARY_BACKEND_URL = "https://api.thenexrevo.com";
export const PRIMARY_FRONTEND_URL = "https://www.thenexrevo.com";
export const CUSTOM_API_URL_KEY = "custom_api_url";

export type ApiErrorKind =
  | 'invalid_url'
  | 'frontend_url'
  | 'html_response'
  | 'timeout'
  | 'rate_limit'
  | 'cors_or_network'
  | 'not_found'
  | 'server_error'
  | 'auth_error'
  | 'unhealthy'
  | 'unknown';

export interface HealthCheckResult {
  valid: boolean;
  normalizedUrl: string;
  errorKind?: ApiErrorKind;
  message?: string;
  error?: string;
}

/**
 * Normalizes a user-supplied or configured backend API base URL.
 * Returns an empty string for blank input. Throws if the URL is malformed or uses a non-HTTP(S) scheme.
 */
export const normalizeApiUrl = (rawUrl: string): string => {
  const trimmed = (rawUrl || '').trim();
  if (!trimmed) return '';

  const withScheme = /^https?:\/\//i.test(trimmed)
    ? trimmed
    : trimmed.includes('://')
      ? trimmed
      : `https://${trimmed}`;

  let parsed: URL;
  try {
    parsed = new URL(withScheme);
  } catch {
    throw new Error(`Invalid backend URL format: "${trimmed}".`);
  }

  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`Unsupported URL protocol "${parsed.protocol}". Use http:// or https://.`);
  }

  const normalizedPath = parsed.pathname.replace(/\/+$/, '');
  return `${parsed.origin}${normalizedPath}`;
};

// Automatically clear legacy Netlify or malformed API URLs stored in client storage
const sanitizeStoredApiUrl = () => {
  if (typeof window === 'undefined') return;
  try {
    const stored = localStorage.getItem(CUSTOM_API_URL_KEY);
    if (!stored) return;

    const lower = stored.toLowerCase().trim();
    if (lower.includes('netlify') || lower.includes('agentkaruppu.netlify.app')) {
      console.log("[Config] Automatically purged legacy Netlify API URL from localStorage.");
      localStorage.removeItem(CUSTOM_API_URL_KEY);
      return;
    }

    const normalized = normalizeApiUrl(stored);
    if (!normalized) {
      localStorage.removeItem(CUSTOM_API_URL_KEY);
    } else if (normalized !== stored) {
      localStorage.setItem(CUSTOM_API_URL_KEY, normalized);
    }
  } catch {
    try {
      localStorage.removeItem(CUSTOM_API_URL_KEY);
    } catch {
      // Ignore storage access errors
    }
  }
};

// Run startup cleanup immediately
sanitizeStoredApiUrl();

const getEnvApiUrl = (): string => {
  const metaEnv = (import.meta as any).env || {};
  const envUrl =
    metaEnv.VITE_API_BASE_URL ||
    metaEnv.VITE_API_BASE ||
    metaEnv.VITE_API_URL ||
    metaEnv.API_BASE_URL ||
    metaEnv.BACKEND_URL ||
    metaEnv.NEXT_PUBLIC_API_URL ||
    metaEnv.REACT_APP_API_URL;
  if (!envUrl || !String(envUrl).trim()) return '';
  try {
    return normalizeApiUrl(String(envUrl));
  } catch {
    return '';
  }
};

export const getDefaultApiUrl = (): string => {
  const envUrl = getEnvApiUrl();
  if (envUrl) return envUrl;

  if (typeof window !== 'undefined') {
    const hostname = window.location.hostname;
    if (hostname === "localhost" || hostname === "127.0.0.1") {
      return "http://localhost:8000";
    }
  }

  return PRIMARY_BACKEND_URL;
};

export const hasCustomApiUrl = (): boolean => {
  if (typeof window === 'undefined') return false;
  try {
    return Boolean(localStorage.getItem(CUSTOM_API_URL_KEY)?.trim());
  } catch {
    return false;
  }
};

export const getApiUrl = (): string => {
  if (typeof window !== 'undefined') {
    // 1. User-configured custom backend endpoint from localStorage
    try {
      const customUrl = localStorage.getItem(CUSTOM_API_URL_KEY);
      if (customUrl && customUrl.trim()) {
        return normalizeApiUrl(customUrl);
      }
    } catch {
      // Fall through to env/default
    }
  }

  // 2. Env var -> localhost dev -> production default
  return getDefaultApiUrl();
};

export const setCustomApiUrl = (newUrl: string) => {
  if (typeof window !== 'undefined') {
    const normalized = normalizeApiUrl(newUrl);
    if (normalized) {
      localStorage.setItem(CUSTOM_API_URL_KEY, normalized);
    } else {
      localStorage.removeItem(CUSTOM_API_URL_KEY);
    }
    window.location.reload();
  }
};

export const isFrontendUrl = (url: string): boolean => {
  if (!url) return false;
  let normalized: string;
  try {
    normalized = normalizeApiUrl(url).toLowerCase();
  } catch {
    return false;
  }
  return normalized === 'https://www.thenexrevo.com' || normalized === 'https://thenexrevo.com';
};

const looksLikeHtml = (data: unknown): boolean => {
  if (typeof data !== 'string') return false;
  const lower = data.toLowerCase();
  return lower.includes('<!doctype') || lower.includes('<html');
};

export const classifyApiError = (
  err: any,
  targetUrl: string
): { kind: ApiErrorKind; message: string } => {
  if (err?.message === "HTML_RESPONSE_DETECTED" || looksLikeHtml(err?.response?.data)) {
    return {
      kind: 'html_response',
      message: `Received a webpage (HTML) instead of JSON from ${targetUrl}. This usually points to the frontend static site (${PRIMARY_FRONTEND_URL}) rather than the FastAPI backend (${PRIMARY_BACKEND_URL}).`
    };
  }

  const status: number | undefined = err?.response?.status;
  if (typeof status === 'number') {
    if (status === 429) {
      return {
        kind: 'rate_limit',
        message: `Rate limit exceeded (HTTP 429) from ${targetUrl}. The backend or hosting proxy is temporarily throttling requests. Wait a moment and try again.`
      };
    }
    if (status === 404) {
      return {
        kind: 'not_found',
        message: `Endpoint not found (HTTP 404) at ${targetUrl}. Verify that this URL points to the FastAPI backend server.`
      };
    }
    if (status === 401 || status === 403) {
      return {
        kind: 'auth_error',
        message: `Authentication or authorization rejected (HTTP ${status}) by ${targetUrl}.`
      };
    }
    if (status >= 500) {
      return {
        kind: 'server_error',
        message: `Backend server error (HTTP ${status}) at ${targetUrl}. Check backend logs, database connectivity, and hosting service status.`
      };
    }
    return {
      kind: 'unknown',
      message: `Unexpected HTTP ${status} response from ${targetUrl}.`
    };
  }

  const code = String(err?.code || '');
  const message = String(err?.message || '').toLowerCase();
  if (code === 'ECONNABORTED' || message.includes('timeout')) {
    return {
      kind: 'timeout',
      message: `Connection timed out reaching ${targetUrl}. The backend server may be cold-starting, overloaded, or unreachable.`
    };
  }

  return {
    kind: 'cors_or_network',
    message: `Could not complete request to ${targetUrl} (${err?.message || 'Network Error'}). Likely causes: host unreachable / DNS error, HTTPS/TLS issue, or a CORS rejection (note: hosting/proxy 429 or 5xx responses without CORS headers also appear as Network Error in the browser).`
  };
};

export const validateBackendHealth = async (targetUrl: string): Promise<HealthCheckResult> => {
  let normalized: string;
  try {
    normalized = normalizeApiUrl(targetUrl);
  } catch (err: any) {
    return {
      valid: false,
      normalizedUrl: (targetUrl || '').trim(),
      errorKind: 'invalid_url',
      error: `❌ ${err?.message || 'Invalid backend URL.'}`
    };
  }

  if (!normalized) {
    return {
      valid: false,
      normalizedUrl: '',
      errorKind: 'invalid_url',
      error: '❌ Please enter a backend API URL.'
    };
  }

  if (isFrontendUrl(normalized)) {
    return {
      valid: false,
      normalizedUrl: normalized,
      errorKind: 'frontend_url',
      error: `❌ ${normalized} is the frontend app, not the FastAPI backend. Enter your API URL (e.g. ${PRIMARY_BACKEND_URL}).`
    };
  }

  try {
    const res = await axios.get(`${normalized}/health`, {
      timeout: 10000,
      headers: { Accept: 'application/json' }
    });

    if (looksLikeHtml(res.data) || typeof res.data !== 'object' || res.data === null) {
      return {
        valid: false,
        normalizedUrl: normalized,
        errorKind: 'html_response',
        error: `❌ ${normalized}/health did not return a valid FastAPI JSON response.`
      };
    }

    if (res.data.status === "unhealthy") {
      return {
        valid: false,
        normalizedUrl: normalized,
        errorKind: 'unhealthy',
        error: `❌ Backend at ${normalized} is reachable but reported status "unhealthy" (database or service issue).`
      };
    }

    if (res.data.status === "healthy" || res.data.version) {
      return {
        valid: true,
        normalizedUrl: normalized,
        message: `✅ Connected to backend server at ${normalized}.`
      };
    }

    return {
      valid: false,
      normalizedUrl: normalized,
      errorKind: 'unhealthy',
      error: `❌ Unexpected /health payload from ${normalized}. Verify this URL points to the FastAPI backend.`
    };
  } catch (e: any) {
    const classified = classifyApiError(e, normalized);
    return {
      valid: false,
      normalizedUrl: normalized,
      errorKind: classified.kind,
      error: `❌ ${classified.message}`
    };
  }
};

export const API_URL = getApiUrl();
export const API_BASE = API_URL;
export const WS_URL = API_URL.replace(/^https:/, 'wss:').replace(/^http:/, 'ws:');
export const APP_URL = typeof window !== 'undefined' ? window.location.origin : PRIMARY_FRONTEND_URL;
export const REGISTRATION_URL = `${APP_URL}/signup`;
export const LOGIN_URL = `${APP_URL}/login`;




