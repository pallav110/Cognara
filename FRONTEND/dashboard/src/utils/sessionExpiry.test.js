/**
 * Regression test: a session expiry must actually log the user out.
 *
 * The auth error handler cleared the token and showed a toast promising a
 * redirect to the login page -- but nothing redirected, and `AuthContext`
 * only read the token once on mount. The user was left in a
 * fully-populated app whose every API call returned 401.
 *
 * The handler now raises `SESSION_EXPIRED_EVENT`, and the provider listens
 * for it.
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  SESSION_EXPIRED_EVENT,
  handleAuthError,
  notifySessionExpired,
} from './authErrorHandler.js';

function withWindow(fn) {
  const had = Object.getOwnPropertyDescriptor(globalThis, 'window');
  const listeners = new Map();
  const store = {};
  globalThis.localStorage = {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
    clear: () => { Object.keys(store).forEach((k) => delete store[k]); },
  };
  globalThis.sessionStorage = globalThis.localStorage;
  globalThis.window = {
    addEventListener: (type, fn2) => {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn2);
    },
    removeEventListener: (type, fn2) => {
      const arr = listeners.get(type) || [];
      const i = arr.indexOf(fn2);
      if (i >= 0) arr.splice(i, 1);
    },
    dispatchEvent: (event) => {
      const arr = listeners.get(event.type) || [];
      arr.forEach((fn2) => fn2(event));
      return true;
    },
  };
  globalThis.CustomEvent = class {
    constructor(type) { this.type = type; }
  };
  try {
    return fn({ listeners });
  } finally {
    if (had) Object.defineProperty(globalThis, 'window', had);
    else delete globalThis.window;
    delete globalThis.CustomEvent;
    delete globalThis.localStorage;
    delete globalThis.sessionStorage;
  }
}

test('a 401 raises the session-expired event', () => {
  withWindow(() => {
    let fired = 0;
    globalThis.window.addEventListener(SESSION_EXPIRED_EVENT, () => { fired += 1; });
    const handled = handleAuthError({ status: 401 }, false);
    assert.equal(handled, true);
    assert.equal(fired, 1, 'a 401 must tell the app the session is over');
  });
});

test('a non-401 does not raise the event', () => {
  withWindow(() => {
    let fired = 0;
    globalThis.window.addEventListener(SESSION_EXPIRED_EVENT, () => { fired += 1; });
    assert.equal(handleAuthError({ status: 403 }, false), false);
    assert.equal(handleAuthError({ status: 500 }, false), false);
    assert.equal(fired, 0);
  });
});

test('the event name is stable', () => {
  assert.equal(SESSION_EXPIRED_EVENT, 'proactive:session-expired');
});

test('notifySessionExpired is safe without a window', () => {
  // A non-browser environment (tests, SSR) must not throw.
  const had = Object.getOwnPropertyDescriptor(globalThis, 'window');
  delete globalThis.window;
  try {
    assert.doesNotThrow(() => notifySessionExpired());
  } finally {
    if (had) Object.defineProperty(globalThis, 'window', had);
  }
});
