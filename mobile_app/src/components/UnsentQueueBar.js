import React, { useEffect, useRef, useState } from 'react';
import { View, StyleSheet } from 'react-native';
import { Text, Button } from 'react-native-paper';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { useSyncStore } from '../store/useSyncStore';
import { useT } from '../i18n';
import { isOnline } from '../utils/network';

/**
 * Shown while orders/payments saved on this phone (no internet at the time) are still
 * waiting to be sent. Staff used to have no sign of it on the ordering screens, so an
 * order saved offline looked as if it had gone to the kitchen system.
 * "Send now" starts a sync at once (it checks the internet itself and does nothing offline).
 */
export default function UnsentQueueBar() {
  const t = useT();
  const pendingCount = useSyncStore((s) => s.pendingCount);
  const isSyncing = useSyncStore((s) => s.isSyncing);
  const triggerSync = useSyncStore((s) => s.triggerSync);
  const [checking, setChecking] = useState(false);
  const [noInternet, setNoInternet] = useState(false);
  const alive = useRef(true);
  const hideTimer = useRef(null);
  useEffect(() => () => { alive.current = false; clearTimeout(hideTimer.current); }, []);

  const sendNow = async () => {
    setChecking(true);
    const online = await isOnline();
    if (!alive.current) return;
    setChecking(false);
    if (!online) {
      // say why nothing happened (the sync itself stays quiet when offline)
      setNoInternet(true);
      clearTimeout(hideTimer.current);
      hideTimer.current = setTimeout(() => { if (alive.current) setNoInternet(false); }, 4000);
      return;
    }
    setNoInternet(false);
    triggerSync();
  };

  if (!pendingCount) return null;
  const busy = isSyncing || checking;
  return (
    <View style={styles.bar}>
      <MaterialCommunityIcons name="cloud-upload-outline" size={18} color="#E65100" />
      <Text variant="bodySmall" style={styles.text}>
        {noInternet
          ? t('No internet right now – they will be sent automatically later.')
          : t('{count} saved on this phone, not sent yet. They are sent automatically when the internet works.', { count: pendingCount })}
      </Text>
      <Button compact mode="text" loading={busy} disabled={busy} onPress={sendNow}>
        {t('Send now')}
      </Button>
    </View>
  );
}

const styles = StyleSheet.create({
  bar: {
    flexDirection: 'row', alignItems: 'center',
    paddingLeft: 12, paddingRight: 4, paddingVertical: 4,
    backgroundColor: '#FFF3E0',
  },
  text: { flex: 1, marginLeft: 8, color: '#4E342E' },
});
