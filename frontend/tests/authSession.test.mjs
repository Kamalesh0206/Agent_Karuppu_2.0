import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../..');

const storage = new Map();
let assignCalls = [];

globalThis.localStorage = {
  getItem: (key) => (storage.has(key) ? storage.get(key) : null),
  setItem: (key, value) => storage.set(key, String(value)),
  removeItem: (key) => storage.delete(key),
  clear: () => storage.clear(),
};

globalThis.window = {
  location: {
    pathname: '/dashboard',
    assign: (url) => assignCalls.push(url),
  },
};

const {
  SESSION_EXPIRED_PATH,
  clearAuthSession,
  handleUnauthorizedResponse,
  isAuthEndpoint,
  registerNavigator,
  resetAuthRedirectState,
} = await import('../src/authSession.ts');

test('401 on protected endpoint clears session only and navigates client-side', () => {
  storage.clear();
  assignCalls = [];
  resetAuthRedirectState();

  storage.set('token', 'jwt-123');
  storage.set('username', 'admin');
  storage.set('role', 'Super Admin');
  storage.set('status', 'Approved');
  storage.set('custom_api_url', 'https://api.thenexrevo.com');
  storage.set('campaign_draft', '{"caption":"hello"}');

  window.location.pathname = '/accounts';
  const navCalls = [];
  registerNavigator((to, options) => navCalls.push({ to, options }));

  const redirected = handleUnauthorizedResponse({
    response: { status: 401 },
    config: { url: 'https://api.thenexrevo.com/publish/status' },
  });

  assert.equal(redirected, true);
  assert.equal(storage.has('token'), false);
  assert.equal(storage.has('username'), false);
  assert.equal(storage.has('role'), false);
  assert.equal(storage.has('status'), false);
  assert.equal(storage.get('custom_api_url'), 'https://api.thenexrevo.com');
  assert.equal(storage.get('campaign_draft'), '{"caption":"hello"}');
  assert.equal(assignCalls.length, 0);
  assert.deepEqual(navCalls, [
    {
      to: SESSION_EXPIRED_PATH,
      options: { replace: true, state: { sessionExpired: true } },
    },
  ]);

  registerNavigator(null);
});

test('simultaneous 401s are debounced to a single redirect', () => {
  storage.clear();
  resetAuthRedirectState();
  window.location.pathname = '/';
  const navCalls = [];
  registerNavigator((to, options) => navCalls.push({ to, options }));

  const err = { response: { status: 401 }, config: { url: 'https://api.thenexrevo.com/publish/status' } };
  assert.equal(handleUnauthorizedResponse(err), true);
  assert.equal(handleUnauthorizedResponse(err), false);
  assert.equal(navCalls.length, 1);

  registerNavigator(null);
});

test('401 on login endpoint or while already on /login does not redirect', () => {
  storage.clear();
  assignCalls = [];
  resetAuthRedirectState();
  const navCalls = [];
  registerNavigator((to, options) => navCalls.push({ to, options }));

  window.location.pathname = '/dashboard';
  assert.equal(isAuthEndpoint('https://api.thenexrevo.com/login'), true);
  assert.equal(isAuthEndpoint('https://api.thenexrevo.com/auth/login'), true);
  assert.equal(isAuthEndpoint('https://api.thenexrevo.com/publish/status'), false);
  assert.equal(
    handleUnauthorizedResponse({
      response: { status: 401 },
      config: { url: 'https://api.thenexrevo.com/login' },
    }),
    false
  );

  window.location.pathname = '/login';
  storage.set('token', 'stale-token');
  assert.equal(
    handleUnauthorizedResponse({
      response: { status: 401 },
      config: { url: 'https://api.thenexrevo.com/accounts' },
    }),
    false
  );
  assert.equal(navCalls.length, 0);
  assert.equal(assignCalls.length, 0);

  registerNavigator(null);
});

test('non-401 errors preserve session and do not redirect', () => {
  storage.clear();
  resetAuthRedirectState();
  storage.set('token', 'jwt-live');
  window.location.pathname = '/accounts';
  const navCalls = [];
  registerNavigator((to, options) => navCalls.push({ to, options }));

  assert.equal(
    handleUnauthorizedResponse({ response: { status: 429 }, config: { url: 'https://api.thenexrevo.com/publish/status' } }),
    false
  );
  assert.equal(
    handleUnauthorizedResponse({ message: 'Network Error', config: { url: 'https://api.thenexrevo.com/publish/status' } }),
    false
  );
  assert.equal(storage.get('token'), 'jwt-live');
  assert.equal(navCalls.length, 0);

  registerNavigator(null);
});

test('fallback to window.location.assign when router navigator is unavailable', () => {
  storage.clear();
  assignCalls = [];
  resetAuthRedirectState();
  registerNavigator(null);
  window.location.pathname = '/history';
  storage.set('token', 'jwt-expired');

  const redirected = handleUnauthorizedResponse({
    response: { status: 401 },
    config: { url: 'https://api.thenexrevo.com/publish/history' },
  });

  assert.equal(redirected, true);
  assert.deepEqual(assignCalls, [SESSION_EXPIRED_PATH]);
  clearAuthSession();
});

test('SPA rewrite rules for /login are present in hosting config files', () => {
  const redirects = fs.readFileSync(path.join(repoRoot, 'frontend/public/_redirects'), 'utf8');
  assert.match(redirects, /\/\*\s+\/index\.html\s+200/);

  const rootNetlify = fs.readFileSync(path.join(repoRoot, 'netlify.toml'), 'utf8');
  assert.match(rootNetlify, /from\s*=\s*"\/\*"/);
  assert.match(rootNetlify, /to\s*=\s*"\/index\.html"/);

  const frontendNetlify = fs.readFileSync(path.join(repoRoot, 'frontend/netlify.toml'), 'utf8');
  assert.match(frontendNetlify, /from\s*=\s*"\/\*"/);
  assert.match(frontendNetlify, /to\s*=\s*"\/index\.html"/);

  const renderYaml = fs.readFileSync(path.join(repoRoot, 'render.yaml'), 'utf8');
  assert.match(renderYaml, /type:\s*rewrite/);
  assert.match(renderYaml, /source:\s*\/\*/);
  assert.match(renderYaml, /destination:\s*\/index\.html/);
});
