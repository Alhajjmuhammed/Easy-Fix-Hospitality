import { create } from 'zustand';
import * as SecureStore from 'expo-secure-store';
import { apiLogin, apiLogout, apiMe, apiRegister } from '../api/auth';
import { setClientAuth, clearClientAuth } from '../api/client';
import { clearAllUserData, setQueueOwner } from '../database/operations';

// Device must go online at least once every 15 days to continue working offline.
// If the grace period lapses, the session is cleared and the user must log in
// with an internet connection to get a fresh 15-day window.
const OFFLINE_GRACE_MS = 15 * 24 * 60 * 60 * 1000;

export const useAuthStore = create((set, get) => ({
  token: null,
  user: null,
  restaurantId: null,
  isLoading: false,
  error: null,

  /** Called on app start – restores persisted token */
  loadToken: async () => {
    let token, userJson, restaurantId, lastOnlineAt;
    try {
      [token, userJson, restaurantId, lastOnlineAt] = await Promise.all([
        SecureStore.getItemAsync('auth_token'),
        SecureStore.getItemAsync('auth_user'),
        SecureStore.getItemAsync('restaurant_id'),
        SecureStore.getItemAsync('last_online_at'),
      ]);
    } catch (_) {
      // Keychain unavailable (locked device, corrupted storage) — start as logged out.
      return;
    }

    if (token && userJson) {
      const lastOnlineMs = Number(lastOnlineAt) || 0;
      const now = Date.now();

      // Clock-tamper guard: a future timestamp means the device clock was moved
      // forward. Treat it the same as an expired session to prevent bypass.
      const clockTampered = lastOnlineMs > now;

      // Enforce 15-day offline grace period
      if (lastOnlineAt && (clockTampered || now - lastOnlineMs > OFFLINE_GRACE_MS)) {
        clearClientAuth();
        await SecureStore.deleteItemAsync('auth_token');
        await SecureStore.deleteItemAsync('auth_user');
        await SecureStore.deleteItemAsync('restaurant_id');
        await SecureStore.deleteItemAsync('last_online_at');
        set({
          error:
            'Your session has expired after 15 days offline. ' +
            'Please connect to the internet and sign in again.',
        });
        return;
      }

      // First launch after this feature was added — stamp now so the 15-day
      // window starts from today rather than retroactively locking everyone out.
      if (!lastOnlineAt) {
        await SecureStore.setItemAsync('last_online_at', String(now));
      }

      // Parse cached user data — guard against corrupted SecureStore values.
      let parsedUser = null;
      try {
        parsedUser = JSON.parse(userJson);
      } catch (_) {
        // Corrupted JSON — clear everything and force re-login.
        clearClientAuth();
        await SecureStore.deleteItemAsync('auth_token');
        await SecureStore.deleteItemAsync('auth_user');
        await SecureStore.deleteItemAsync('restaurant_id');
        await SecureStore.deleteItemAsync('last_online_at');
        set({ error: 'Your session data was corrupted. Please sign in again.' });
        return;
      }

      // Queued offline rows are this user's (and untagged rows from older builds)
      setQueueOwner(parsedUser?.id, restaurantId);
      // Restore cached data immediately so the app can start
      set({
        token,
        user: parsedUser,
        restaurantId: restaurantId ? Number(restaurantId) : null,
      });
      // Populate in-memory auth cache so API calls skip SecureStore reads
      setClientAuth(token, restaurantId);
      // Then silently refresh user profile from server (picks up logo, name changes, etc.).
      // In the background: the app starts at once with the saved profile (as it already does
      // offline) instead of keeping the start-up spinner until the server answers — on a weak
      // connection that waited up to the 15 s request timeout.
      apiMe()
        .then(async (res) => {
          const freshUser = res.data;
          // Guard: logout() (or another person's login) may have happened while apiMe() was
          // in flight. Only apply it to the same session it was asked for.
          if (get().token === token) {
            await SecureStore.setItemAsync('auth_user', JSON.stringify(freshUser));
            await SecureStore.setItemAsync('last_online_at', String(Date.now()));
            set({ user: freshUser });
            require('./useLanguageStore').useLanguageStore.getState().syncToServer();
          }
        })
        .catch(() => {
          // Offline or token expired — keep cached data, logout will handle expiry
        });
    }
  },

  login: async (username, password) => {
    set({ isLoading: true, error: null });
    try {
      // The route from some networks to the server drops a connection now and then (it never
      // reached the server; the next try goes straight through). Retry only when there was
      // no answer at all: a wrong password or a blocked account answers, and is shown at once.
      let res;
      for (let attempt = 1; ; attempt++) {
        try {
          res = await apiLogin(username, password);
          break;
        } catch (e) {
          if (e?.response || attempt >= 3) throw e;
          await new Promise((r) => setTimeout(r, 1000 * attempt));
        }
      }
      const { token, user } = res.data;
      const restaurantId = res.data.restaurant_id ? Number(res.data.restaurant_id) : null;

      await SecureStore.setItemAsync('auth_token', token);
      await SecureStore.setItemAsync('auth_user', JSON.stringify(user));
      await SecureStore.setItemAsync('last_online_at', String(Date.now()));
      if (restaurantId) {
        await SecureStore.setItemAsync('restaurant_id', String(restaurantId));
      } else {
        await SecureStore.deleteItemAsync('restaurant_id');
      }

      setClientAuth(token, restaurantId);
      setQueueOwner(user?.id, restaurantId);
      // Clear any stale cart from a previous session that may not have been
      // cleaned up if the app crashed before logout was called.
      const { useCartStore } = require('./useCartStore');
      useCartStore.getState().clearCart();
      set({ token, user, restaurantId, isLoading: false });
      require('./useLanguageStore').useLanguageStore.getState().syncToServer();
      return { success: true, user };
    } catch (err) {
      let message;
      if (!err.response) {
        message = 'Cannot connect to server. Please check your internet connection.';
      } else {
        message = err.response?.data?.error || 'Login failed. Check your credentials.';
      }
      set({ isLoading: false, error: message });
      return { success: false, error: message };
    }
  },

  register: async (data) => {
    set({ isLoading: true, error: null });
    try {
      const res = await apiRegister(data);
      const { token, user } = res.data;
      const restaurantId = res.data.restaurant_id ? Number(res.data.restaurant_id) : null;
      await SecureStore.setItemAsync('auth_token', token);
      await SecureStore.setItemAsync('auth_user', JSON.stringify(user));
      await SecureStore.setItemAsync('last_online_at', String(Date.now()));
      if (restaurantId) await SecureStore.setItemAsync('restaurant_id', String(restaurantId));
      setClientAuth(token, restaurantId);
      setQueueOwner(user?.id, restaurantId);
      set({ token, user, restaurantId, isLoading: false });
      require('./useLanguageStore').useLanguageStore.getState().syncToServer();
      return { success: true };
    } catch (err) {
      const message = err.response?.data?.error || 'Registration failed. Please try again.';
      set({ isLoading: false, error: message });
      return { success: false, error: message };
    }
  },

  logout: async () => {
    // Stop a running sync first: it must not send this user's rows once the token is gone
    // or another user has logged in. It stops before its next request (no waiting: an
    // automatic logout is itself called from inside a sync request's 401). The sync lock
    // stays held until it has stopped, so the next user's sync runs after it, not alongside.
    const { useSyncStore } = require('./useSyncStore');
    useSyncStore.getState().reset();
    try { await apiLogout(); } catch (_) {}
    clearClientAuth();
    await SecureStore.deleteItemAsync('auth_token');
    await SecureStore.deleteItemAsync('auth_user');
    await SecureStore.deleteItemAsync('restaurant_id');
    await SecureStore.deleteItemAsync('last_online_at');
    // Clear lock PIN — on shared devices the next user must set their own PIN;
    // inheriting a previous user's PIN can lock them out of the app.
    try { await SecureStore.deleteItemAsync('app_lock_pin'); } catch (_) {}
    // Clear cart from AsyncStorage and in-memory state — prevents next user
    // on this device seeing previous user's cart (data breach fix)
    const { useCartStore } = require('./useCartStore');
    useCartStore.getState().clearCart();
    useCartStore.getState().setLastOrderMode(null);
    // Printer settings are KEPT: the Bluetooth printer belongs to this phone/counter, not to
    // the person. Wiping them on every logout (including automatic ones when a login expires)
    // silently sent receipts away from the Bluetooth printer until someone set it up again.
    // Clear the SQLite cache (menu, tables, cached orders) of the previous user's
    // restaurant. The offline queue is KEPT — this logout may be automatic (401/403) and
    // the unsent sales must survive it. Queued rows are tagged with their user and
    // restaurant and stay hidden until that user logs in again (see setQueueOwner).
    try { await clearAllUserData(); } catch (_) {}
    // Dropped last: anything queued while the logout was running is still tagged with
    // this user. After this, nothing can be queued until someone logs in.
    setQueueOwner(null, null);
    set({ token: null, user: null, restaurantId: null });
  },

  /** Customers call this after scanning a QR / selecting a restaurant */
  setRestaurant: async (restaurantId) => {
    if (restaurantId === null || restaurantId === undefined) {
      try { await SecureStore.deleteItemAsync('restaurant_id'); } catch (_) {}
      setClientAuth(get().token, null);
      setQueueOwner(get().user?.id, null);
      set({ restaurantId: null });
    } else {
      try { await SecureStore.setItemAsync('restaurant_id', String(restaurantId)); } catch (_) {}
      setClientAuth(get().token, restaurantId);
      setQueueOwner(get().user?.id, restaurantId);
      set({ restaurantId });
      // A cart holding another restaurant's products is emptied: they would be refused
      // there ("Product not found").
      try { require('./useCartStore').useCartStore.getState().ensureRestaurant(restaurantId); } catch (_) {}
      // Currency and tax rate in the profile are resolved per restaurant
      // (X-Restaurant-ID); refresh in the background so menu/cart show the
      // selected restaurant's values instead of the login-time defaults.
      get().refreshProfile();
    }
  },

  /** Silently re-fetch user profile from server — picks up restaurant name,
   *  logo, currency, tax rate changes without requiring a re-login.
   *  Goes through the axios client, so a 401 WILL trigger auto-logout via
   *  the response interceptor in client.js. Other errors are silently ignored.
   *  Returns true when the profile was refreshed (the device is really online). */
  refreshProfile: async () => {
    const token = get().token;
    if (!token) return false;
    try {
      const res = await apiMe();
      const freshUser = res.data;
      await SecureStore.setItemAsync('auth_user', JSON.stringify(freshUser));
      // Device is online — reset the 15-day offline grace period clock
      await SecureStore.setItemAsync('last_online_at', String(Date.now()));
      set({ user: freshUser });
      return true;
    } catch (_) {
      // 401 is handled by the client.js response interceptor (triggers full logout).
      // All other errors (network down, 500, etc.) — ignore silently.
      return false;
    }
  },

  clearError: () => set({ error: null }),

  isAuthenticated: () => !!get().token,
}));
