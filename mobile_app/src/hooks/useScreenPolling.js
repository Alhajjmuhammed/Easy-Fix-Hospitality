import { useEffect, useRef, useState } from 'react';
import { AppState } from 'react-native';
import { useIsFocused } from '@react-navigation/native';

/**
 * Load a screen's data now (and again whenever `load` changes, e.g. a new filter), then
 * refresh it every `ms` — but only while this screen is the one on top and the app is open.
 *
 * Before, every screen kept polling the server even when hidden behind another tab or page
 * (tabs and stacks keep screens alive), so one phone sent several full order lists every
 * 20 seconds and the shared server got slower for everyone. Coming back to the screen, or
 * back to the app, refreshes once straight away, so nothing is missed.
 *
 * `load(silent)` is called with silent=true for background refreshes.
 */
export function useScreenPolling(load, ms) {
  const isFocused = useIsFocused();
  const [appActive, setAppActive] = useState(AppState.currentState !== 'background');
  const loadRef = useRef(load);
  loadRef.current = load;

  useEffect(() => {
    const sub = AppState.addEventListener('change', (s) => setAppActive(s === 'active'));
    return () => sub.remove();
  }, []);

  // First load, and again when what to load changes
  useEffect(() => { load(); }, [load]);

  const visible = isFocused && appActive;
  const wasVisible = useRef(visible);
  useEffect(() => {
    if (!visible) {
      wasVisible.current = false;
      return undefined;
    }
    if (!wasVisible.current) loadRef.current(true);   // back on this screen / back in the app
    wasVisible.current = true;
    const id = setInterval(() => loadRef.current(true), ms);
    return () => clearInterval(id);
  }, [visible, ms]);
}

/**
 * Refresh after the offline queue or a sync changed something (pendingCount / lastSyncTime),
 * debounced. Skips the first render: the screen has just loaded already (this used to fetch
 * a second time on open and throw the first answer away).
 */
export function useRefreshAfterSync(load, pendingCount, lastSyncTime, delay = 300) {
  const loadRef = useRef(load);
  loadRef.current = load;
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return undefined;
    }
    const t = setTimeout(() => loadRef.current(true), delay);
    return () => clearTimeout(t);
  }, [pendingCount, lastSyncTime, delay]);
}
