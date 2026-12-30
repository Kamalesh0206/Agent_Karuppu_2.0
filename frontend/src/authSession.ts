export const SESSION_STORAGE_KEYS = ['token', 'username', 'role', 'status'] as const;
export const SESSION_EXPIRED_PATH = '/login?reason=session_expired';

type NavigateFn = (to: string, options?: { replace?: boolean; state?: Record<string, unknown> }) => void;

let registeredNavigate: NavigateFn | null = null;
let lastRedirectAt = 0;

export const registerNavigator = (navigate: NavigateFn | null) => {
  registeredNavigate = navigate;
};

/**
 * Clears only authentication session keys while preserving custom_api_url and preferences.
 */
export const clearAuthSession = (storage?: Pick<Storage, 'removeItem'>) => {
  const target = storage ?? (typeof localStorage !== 'undefined' ? localStorage : undefined);
  if (!target) return;
  for (const key of SESSION_STORAGE_KEYS) {
    target.removeItem(key);
  }
};

export const isAuthEndpoint = (url?: string): boolean => {
  if (!url) return false;
  let pathname = url;
  try {
    pathname = new URL(url, 'http://localhost').pathname;
  } catch {
    pathname = url.split('?')[0];
  }
  const normalized = pathname.toLowerCase().replace(/\/+$/, '');
  return [
    '/login',
    '/auth/login',
    '/api/login',
    '/api/auth/login',
    '/signup',
    '/register',
    '/auth/register',
    '/api/signup',
    '/api/register',
    '/api/auth/register',
  ].includes(normalized);
};

export const isAuthPage = (pathname?: string): boolean => {
  const current = (pathname ?? (typeof window !== 'undefined' ? window.location.pathname : '')).toLowerCase().replace(/\/+$/, '');
  return current === '/login' || current === '/signup';
};

/**
 * Handles a 401 response by clearing the expired session and routing client-side
 * to /login?reason=session_expired (avoiding a full-page reload that can 404 on static hosts).
 * Returns true if a redirect was triggered.
 */
export const handleUnauthorizedResponse = (error: any): boolean => {
  if (error?.response?.status !== 401) return false;

  const requestUrl: string | undefined = error?.config?.url;
  if (isAuthEndpoint(requestUrl) || isAuthPage()) {
    return false;
  }

  clearAuthSession();

  // Deduplicate simultaneous 401s (e.g. concurrent dashboard polling requests)
  const now = Date.now();
  if (now - lastRedirectAt < 500) {
    return false;
  }
  lastRedirectAt = now;

  if (registeredNavigate) {
    registeredNavigate(SESSION_EXPIRED_PATH, {
      replace: true,
      state: { sessionExpired: true },
    });
    return true;
  }

  if (typeof window !== 'undefined') {
    window.location.assign(SESSION_EXPIRED_PATH);
    return true;
  }

  return false;
};

/** Test helper to reset redirect debounce state. */
export const resetAuthRedirectState = () => {
  lastRedirectAt = 0;
};
