import { useEffect } from 'react';
import { Alert, Linking } from 'react-native';
import Constants from 'expo-constants';
import AsyncStorage from '@react-native-async-storage/async-storage';
import axios from 'axios';
import { API_BASE_URL } from '../config';
import { isOnline } from '../utils/network';
import { t } from '../i18n';

const ASKED_KEY = 'update_check_asked'; // {version, day}: ask about one version at most once a day

/** "1.10.0" > "1.9.3": compares number by number. */
export function isNewer(latest, current) {
  // "v1.3.3" or "1.3.3 (build 7)" count as 1.3.3
  const parts = (v) => (String(v || '').match(/\d+(\.\d+)*/) || ['0'])[0].split('.').map((n) => parseInt(n, 10) || 0);
  const a = parts(latest);
  const b = parts(current);
  for (let i = 0; i < Math.max(a.length, b.length); i += 1) {
    if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) > (b[i] || 0);
  }
  return false;
}

/**
 * Once after start (when online): if the system admin uploaded a newer staff app, offer to
 * download it. Never blocks the app and never asks twice a day about the same version.
 */
export function useUpdateCheck(enabled = true) {
  useEffect(() => {
    if (!enabled) return undefined;
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        if (cancelled || !(await isOnline())) return;
        const current = Constants.expoConfig?.version;
        const { data } = await axios.get(`${API_BASE_URL}/app/latest/`, { timeout: 10000 });
        if (cancelled || !data?.version || !data?.download_url || !isNewer(data.version, current)) return;
        const day = new Date().toISOString().slice(0, 10);
        const asked = JSON.parse((await AsyncStorage.getItem(ASKED_KEY)) || 'null');
        if (asked && asked.version === data.version && asked.day === day) return;
        await AsyncStorage.setItem(ASKED_KEY, JSON.stringify({ version: data.version, day }));
        Alert.alert(
          t('Update available'),
          t('Version {latest} of the app is ready (you have {current}). Download and install it now?',
            { latest: data.version, current: current || '?' }),
          [
            { text: t('Later'), style: 'cancel' },
            { text: t('Download'), onPress: () => Linking.openURL(data.download_url).catch(() => {}) },
          ],
        );
      } catch (_) {
        // no internet / server busy: try again next start
      }
    }, 8000); // after the first screen has loaded
    return () => { cancelled = true; clearTimeout(timer); };
  }, [enabled]);
}
