import assert from 'node:assert/strict';
import test from 'node:test';
import axios from '../node_modules/axios/index.js';

// Provide minimal browser globals before importing config.ts
const storage = new Map();
let reloadCount = 0;

globalThis.localStorage = {
  getItem: (key) => (storage.has(key) ? storage.get(key) : null),
  setItem: (key, value) => storage.set(key, String(value)),
  removeItem: (key) => storage.delete(key),
  clear: () => storage.clear(),
};

globalThis.window = {
  location: {
    hostname: 'www.thenexrevo.com',
    origin: 'https://www.thenexrevo.com',
    reload: () => {
      reloadCount += 1;
    },
  },
};

const config = await import('../src/config.ts');
const {
  CUSTOM_API_URL_KEY,
  PRIMARY_BACKEND_URL,
  PRIMARY_FRONTEND_URL,
  classifyApiError,
  getApiUrl,
  getDefaultApiUrl,
  hasCustomApiUrl,
  isFrontendUrl,
  normalizeApiUrl,
  setCustomApiUrl,
  validateBackendHealth,
} = config;

test('normalizeApiUrl normalizes valid URLs and rejects invalid ones', () => {
  assert.equal(normalizeApiUrl('  https://api.thenexrevo.com///  '), 'https://api.thenexrevo.com');
  assert.equal(normalizeApiUrl('api.thenexrevo.com'), 'https://api.thenexrevo.com');
  assert.equal(normalizeApiUrl('http://127.0.0.1:8000/'), 'http://127.0.0.1:8000');
  assert.equal(normalizeApiUrl('https://host.example.com/api///'), 'https://host.example.com/api');
  assert.equal(normalizeApiUrl('   '), '');
  assert.throws(() => normalizeApiUrl('ftp://example.com'), /Unsupported URL protocol/);
  assert.throws(() => normalizeApiUrl('javascript:alert(1)'), /Invalid backend URL format|Unsupported URL protocol/);
  assert.throws(() => normalizeApiUrl('https://not a url'), /Invalid backend URL format/);
});

test('isFrontendUrl matches frontend domains regardless of trailing slash or casing', () => {
  assert.equal(isFrontendUrl(PRIMARY_FRONTEND_URL), true);
  assert.equal(isFrontendUrl('https://www.thenexrevo.com/'), true);
  assert.equal(isFrontendUrl('HTTPS://THENEXREVO.COM///'), true);
  assert.equal(isFrontendUrl(PRIMARY_BACKEND_URL), false);
  assert.equal(isFrontendUrl('https://my-custom-api.example.com'), false);
});

test('getApiUrl prefers saved custom URL and supports reset to default', () => {
  storage.clear();
  reloadCount = 0;

  assert.equal(getDefaultApiUrl(), PRIMARY_BACKEND_URL);
  assert.equal(getApiUrl(), PRIMARY_BACKEND_URL);
  assert.equal(hasCustomApiUrl(), false);

  setCustomApiUrl('custom.example.com///');
  assert.equal(storage.get(CUSTOM_API_URL_KEY), 'https://custom.example.com');
  assert.equal(reloadCount, 1);
  assert.equal(hasCustomApiUrl(), true);
  assert.equal(getApiUrl(), 'https://custom.example.com');

  setCustomApiUrl('');
  assert.equal(storage.has(CUSTOM_API_URL_KEY), false);
  assert.equal(reloadCount, 2);
  assert.equal(getApiUrl(), PRIMARY_BACKEND_URL);
});

test('validateBackendHealth rejects blank, invalid, and frontend URLs without network calls', async () => {
  const origGet = axios.get;
  let called = false;
  axios.get = async () => {
    called = true;
    return { data: {} };
  };

  try {
    const emptyRes = await validateBackendHealth('   ');
    assert.equal(emptyRes.valid, false);
    assert.equal(emptyRes.errorKind, 'invalid_url');

    const badRes = await validateBackendHealth('ftp://api.example.com');
    assert.equal(badRes.valid, false);
    assert.equal(badRes.errorKind, 'invalid_url');

    const feRes = await validateBackendHealth('https://www.thenexrevo.com/');
    assert.equal(feRes.valid, false);
    assert.equal(feRes.errorKind, 'frontend_url');

    assert.equal(called, false);
  } finally {
    axios.get = origGet;
  }
});

test('validateBackendHealth verifies JSON health response and rejects HTML or unhealthy payloads', async () => {
  const origGet = axios.get;
  try {
    let requestedUrl = '';
    axios.get = async (url) => {
      requestedUrl = url;
      return { data: { status: 'healthy', database: 'connected', version: '4.0.0' } };
    };
    const okRes = await validateBackendHealth('api.example.com///');
    assert.equal(requestedUrl, 'https://api.example.com/health');
    assert.equal(okRes.valid, true);
    assert.equal(okRes.normalizedUrl, 'https://api.example.com');

    axios.get = async () => ({ data: '<!doctype html><html><body>SPA</body></html>' });
    const htmlRes = await validateBackendHealth('https://api.example.com');
    assert.equal(htmlRes.valid, false);
    assert.equal(htmlRes.errorKind, 'html_response');

    axios.get = async () => ({ data: { status: 'unhealthy', database: 'disconnected' } });
    const unhealthyRes = await validateBackendHealth('https://api.example.com');
    assert.equal(unhealthyRes.valid, false);
    assert.equal(unhealthyRes.errorKind, 'unhealthy');
  } finally {
    axios.get = origGet;
  }
});

test('classifyApiError distinguishes rate limit, server error, timeout, 404, and CORS/network errors', () => {
  const rateLimit = classifyApiError({ response: { status: 429 } }, PRIMARY_BACKEND_URL);
  assert.equal(rateLimit.kind, 'rate_limit');
  assert.match(rateLimit.message, /429/);

  const serverErr = classifyApiError({ response: { status: 503 } }, PRIMARY_BACKEND_URL);
  assert.equal(serverErr.kind, 'server_error');
  assert.match(serverErr.message, /503/);

  const notFound = classifyApiError({ response: { status: 404 } }, PRIMARY_BACKEND_URL);
  assert.equal(notFound.kind, 'not_found');

  const timeout = classifyApiError({ code: 'ECONNABORTED', message: 'timeout of 10000ms exceeded' }, PRIMARY_BACKEND_URL);
  assert.equal(timeout.kind, 'timeout');
  assert.match(timeout.message, /timed out/i);

  const corsOrNet = classifyApiError({ message: 'Network Error' }, PRIMARY_BACKEND_URL);
  assert.equal(corsOrNet.kind, 'cors_or_network');
  assert.match(corsOrNet.message, /https:\/\/api\.thenexrevo\.com/);
  assert.match(corsOrNet.message, /CORS/i);
  assert.match(corsOrNet.message, /DNS/i);
});
