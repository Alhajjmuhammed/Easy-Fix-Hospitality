import NetInfo from '@react-native-community/netinfo';
import { API_BASE_URL } from '../config';

/*
 * Why our own server is asked too
 * -------------------------------
 * On Android, NetInfo's `isInternetReachable` is Android's own "validated" flag: the phone
 * checks a Google address. When that check fails (some Wi-Fi routers / networks block or slow
 * it) Android says "Connected, no internet" even though our server answers fine. Trusting that
 * flag alone made the app save orders on the phone instead of sending them, and stopped
 * syncing, while the internet worked.
 *
 * Rule now: not connected at all -> offline (unchanged). Connected and NetInfo says reachable
 * or still unknown -> online (unchanged). Only when NetInfo says "no internet" do we ask our
 * own server: if it answered recently, or answers a quick check now, the phone is online.
 */

const SERVER_ORIGIN = API_BASE_URL.replace(/\/api\/v1\/?$/, '');
const HEALTH_URL = `${SERVER_ORIGIN}/health-check/`;
const RECENT_OK_MS = 90 * 1000;   // a server answer this recent counts as "online"
const PROBE_TIMEOUT_MS = 5000;    // quick check: never keeps a screen waiting long
const PROBE_RETRY_MS = 20 * 1000; // after a failed check, wait before checking again

let _lastServerOk = 0;      // time of the last answer from our server (any HTTP status)
let _lastProbeFail = 0;     // time of the last failed quick check
let _probe = null;          // the quick check in progress (shared by all callers)

/** Any HTTP answer from our server (even 4xx/5xx) proves the connection works. */
export const markServerReached = () => {
  _lastServerOk = Date.now();
  _lastProbeFail = 0;
};

/** A request to our server got no answer at all (timeout, DNS, dropped connection). */
export const markServerUnreachable = () => {
  _lastServerOk = 0;
};

const serverReachedRecently = () => Date.now() - _lastServerOk < RECENT_OK_MS;

/** Asks our server's health check once; concurrent callers share the same check. */
const probeServer = () => {
  if (_probe) return _probe;
  _probe = (async () => {
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    let timer = null;
    // hard limit even if a fetch ignores the abort signal
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => {
        if (controller) controller.abort();
        reject(new Error('timeout'));
      }, PROBE_TIMEOUT_MS);
    });
    try {
      const res = await Promise.race([
        fetch(HEALTH_URL, {
          method: 'GET',
          cache: 'no-store',
          signal: controller ? controller.signal : undefined,
        }),
        timeout,
      ]);
      // Any answer from our server means the internet path works (a 503 means the
      // server is busy, not that the phone is offline: requests will say so themselves).
      if (res) markServerReached();
      return !!res;
    } catch {
      _lastProbeFail = Date.now();
      return false;
    } finally {
      clearTimeout(timer);
      _probe = null;
    }
  })();
  return _probe;
};

/** Starts a quick check in the background unless one failed a moment ago. */
const probeInBackground = () => {
  if (_probe || Date.now() - _lastProbeFail < PROBE_RETRY_MS) return;
  probeServer().catch(() => {});
};

/**
 * One rule for "online" across the app (instant answer, no waiting):
 * - not connected to any network -> offline;
 * - connected, internet reachable or not known yet (null) -> online;
 * - connected but NetInfo says "no internet" -> online only if our server answered in the
 *   last 90 s; otherwise offline for now, and a quick check of our server starts in the
 *   background so the next look (screen refresh, sync) sees the real answer.
 */
export const isOnlineState = (state) => {
  if (!state || !state.isConnected) return false;
  if (state.isInternetReachable !== false) return true;
  if (serverReachedRecently()) return true;
  probeInBackground();
  return false;
};

/**
 * Same rule, but when NetInfo says "no internet" it waits for a quick check of our server
 * (at most 5 s; not repeated within 20 s of a failed one). Use before sending something
 * important (placing an order, syncing).
 */
export const resolveOnline = async (state) => {
  if (isOnlineState(state)) return true;
  if (!state || !state.isConnected) return false;
  if (Date.now() - _lastProbeFail < PROBE_RETRY_MS && !_probe) return false;
  try {
    return await probeServer();
  } catch {
    return false;
  }
};

let _actionCheck = false;   // a button's server check is running

/**
 * For buttons (void, cancel, transfer...): like resolveOnline, but while one tap is waiting
 * for the server check, another tap returns null ("ignore this tap"). Only when NetInfo says
 * "no internet" is there any wait; otherwise the answer is instant, exactly as before.
 * A double tap during the wait used to send the action twice.
 */
export const onlineForAction = async (state) => {
  if (isOnlineState(state)) return true;
  if (!state || !state.isConnected) return false;
  if (_actionCheck) return null;
  _actionCheck = true;
  try {
    return await resolveOnline(state);
  } finally {
    _actionCheck = false;
  }
};

/** Current online state (false if NetInfo itself fails). */
export const isOnline = async () => {
  try {
    return await resolveOnline(await NetInfo.fetch());
  } catch {
    return false;
  }
};

/** An axios error without a server response: timeout, DNS, dropped connection. */
export const isNetworkError = (err) => !!err && !err.response;

/** A client-made id for an action, reused for its retries and its offline-queue copy
 *  so the server can recognise a repeat and never apply it twice. */
export const newClientId = (prefix) =>
  `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
