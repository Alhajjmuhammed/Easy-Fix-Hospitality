import axios from 'axios';
import * as SecureStore from 'expo-secure-store';
import { API_BASE_URL } from '../config';
import { markServerReached, markServerUnreachable } from '../utils/network';

const client = axios.create({
  baseURL: API_BASE_URL,
  timeout: 15000,
  // X-App-Features: lets the server know this build shows the delivery fee at checkout
  headers: { 'Content-Type': 'application/json', 'X-App-Features': 'delivery-fee' },
});

// In-memory cache — avoids encrypted disk reads on every request (50-150ms each).
// Cleared on 401 so stale tokens are never used.
let _cachedToken = null;
let _cachedRestaurantId = null;

// Guard against two concurrent 401 responses both triggering logout() at the
// same time, which causes concurrent SQLite transactions and potential deadlock.
let _logoutInProgress = false;

export function setClientAuth(token, restaurantId) {
  _cachedToken = token;
  _cachedRestaurantId = restaurantId;
}

export function clearClientAuth() {
  _cachedToken = null;
  _cachedRestaurantId = null;
}

// Attach auth token to every request
client.interceptors.request.use(async (config) => {
  // Use in-memory cache first; fall back to SecureStore on first call
  if (!_cachedToken) {
    try {
      _cachedToken = await SecureStore.getItemAsync('auth_token');
      _cachedRestaurantId = await SecureStore.getItemAsync('restaurant_id');
    } catch {
      // SecureStore unavailable — proceed without auth; server will 401
    }
  }
  if (_cachedToken) {
    config.headers.Authorization = `Token ${_cachedToken}`;
  }
  if (_cachedRestaurantId) {
    config.headers['X-Restaurant-ID'] = _cachedRestaurantId;
  }
  return config;
});

// Global error interceptor
client.interceptors.response.use(
  (response) => {
    markServerReached();
    return response;
  },
  async (error) => {
    // Note whether our server answered: Android's own "no internet" flag can be wrong,
    // so the app's online check also trusts a recent answer from our server (utils/network).
    if (error?.response) markServerReached();
    else if (!axios.isCancel(error)) markServerUnreachable();
    if (error.response?.status === 401) {
      // Don't recurse: if logout itself returns 401 (no token), just reject.
      if (error.config?.url?.includes('/auth/logout/')) {
        return Promise.reject(error);
      }
      // Login failure (wrong credentials) returns 401 — not a session problem,
      // so don't wipe state; let the login screen show the error message.
      if (error.config?.url?.includes('/auth/login/')) {
        return Promise.reject(error);
      }
      // Token expired or invalid — clear in-memory cache immediately so no
      // further requests go out with a bad token.
      // This automatic logout never deletes the offline queue (unsent orders/payments):
      // logout() keeps it, tagged with this user, until the same user logs in again.
      clearClientAuth();
      // Guard: two concurrent 401 responses must not both trigger logout(),
      // which would run concurrent SQLite transactions and risk deadlock.
      if (!_logoutInProgress) {
        _logoutInProgress = true;
        try {
          const { useAuthStore } = require('../store/useAuthStore');
          await useAuthStore.getState().logout();
        } catch (_) {
          // Fallback: at minimum clear SecureStore so next app start re-auths
          await Promise.all([
            SecureStore.deleteItemAsync('auth_token'),
            SecureStore.deleteItemAsync('restaurant_id'),
          ]).catch(() => {});
        } finally {
          _logoutInProgress = false;
        }
      }
    }
    if (error.response?.status === 403) {
      // Restaurant blocked, subscription ended or branch switched off: the server answers
      // {error: 'access_blocked', message: <reason>} (older servers: an error text that
      // mentions the subscription). Log out and show the reason on the login screen.
      // The login request itself is left to the login screen, which shows its error.
      const data = error.response?.data || {};
      const errText = typeof data.error === 'string' ? data.error : '';
      const isBlocked = errText === 'access_blocked' || data.code === 'access_blocked'
        || /subscription/i.test(errText);
      const isLogin = error.config?.url?.includes('/auth/login/');
      if (isBlocked && !isLogin && !_logoutInProgress) {
        _logoutInProgress = true;
        clearClientAuth();
        const reason = (typeof data.message === 'string' && data.message)
          || (errText !== 'access_blocked' ? errText : '')
          || 'Your restaurant subscription has expired or is inactive';
        try {
          const { useAuthStore } = require('../store/useAuthStore');
          useAuthStore.getState().logout()
            .finally(() => {
              _logoutInProgress = false;
              // Shown (translated) under the login form
              useAuthStore.setState({ error: reason });
            });
        } catch (_) {
          _logoutInProgress = false;
        }
      }
    }
    return Promise.reject(error);
  },
);

export default client;
