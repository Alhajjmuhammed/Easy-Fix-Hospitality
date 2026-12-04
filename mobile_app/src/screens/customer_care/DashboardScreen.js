import React, { useEffect, useState, useCallback, useRef } from 'react';
import { ScrollView, View, StyleSheet, RefreshControl, Image } from 'react-native';
import {
  Text,
  Card,
  Button,
  Chip,
  ActivityIndicator,
  Snackbar,
  Banner,
  Divider,
  useTheme,
  Surface,
  Menu,
  Portal,
  Dialog,
  TextInput,
} from 'react-native-paper';
import NetInfo from '@react-native-community/netinfo';
import { resolveOnline, onlineForAction } from '../../utils/network';
import { apiOrdersWithCounts, apiCancelOrder, apiTransferTable } from '../../api/orders';
import { apiTables } from '../../api/tables';
import { apiBillRequests, apiCompleteBillRequest } from '../../api/billRequests';
import { getOrders, cacheOrders, getOfflinePendingOrders, deleteOfflineOrder, getSyncMeta, setSyncMeta } from '../../database/operations';

// The last bill requests seen online, shown again while offline (cleared at logout)
const BILL_CACHE_KEY = 'cc_bill_requests_cache';
const loadCachedBillRequests = async () => {
  try { return JSON.parse((await getSyncMeta(BILL_CACHE_KEY)) || '[]') || []; } catch { return []; }
};
import { useSyncStore } from '../../store/useSyncStore';
import SyncWarningsBanner from '../../components/SyncWarningsBanner';
import { useCurrency } from '../../hooks/useCurrency';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { useAuthStore } from '../../store/useAuthStore';
import { printReceipt, isPrinterUnreachable } from '../../utils/printer';
import { STATUS_COLORS } from '../../constants/statusColors';
import { useT } from '../../i18n';
import { useScreenPolling, useRefreshAfterSync } from '../../hooks/useScreenPolling';

/** The home screen's day figures for a list of orders. */
function countOrders(list = []) {
  return {
    total:     list.length,
    pending:   list.filter((o) => ['pending', 'confirmed'].includes(o.status)).length,
    completed: list.filter((o) => o.status === 'served' || o.status === 'delivered').length,
    cancelled: list.filter((o) => o.status === 'cancelled').length,
  };
}

function stringToColor(str = '') {
  const PALETTE = ['#2c3e50', '#AD1457', '#6A1B9A', '#00838F', '#2E7D32', '#E65100', '#4527A0', '#37474F'];
  let hash = 0;
  for (let i = 0; i < str.length; i++) hash = str.charCodeAt(i) + ((hash << 5) - hash);
  return PALETTE[Math.abs(hash) % PALETTE.length];
}

function nameInitials(name = '') {
  return name.split(' ').filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join('');
}

function getGreeting() {
  const h = new Date().getHours();
  if (h < 12) return 'Good morning';
  if (h < 17) return 'Good afternoon';
  return 'Good evening';
}

function RestaurantBanner() {
  const t = useT();
  const { user } = useAuthStore();
  const restaurantName = user?.restaurant_name || 'Restaurant';
  const logoUrl = user?.restaurant_logo_url || null;
  const staffFirstName = user?.first_name || user?.username || t('there');
  const color = stringToColor(restaurantName);
  const initials = nameInitials(restaurantName);
  const today = new Date().toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric' });

  return (
    <View style={[bannerStyles.wrapper, { backgroundColor: color }]}>
      {/* Decorative circles */}
      <View style={[bannerStyles.circle1, { backgroundColor: 'rgba(255,255,255,0.08)' }]} />
      <View style={[bannerStyles.circle2, { backgroundColor: 'rgba(255,255,255,0.06)' }]} />

      {/* Logo */}
      {logoUrl ? (
        <Image source={{ uri: logoUrl }} style={bannerStyles.logoImage} resizeMode="cover" />
      ) : (
        <View style={bannerStyles.logoCircle}>
          <Text style={bannerStyles.logoInitials}>{initials}</Text>
        </View>
      )}

      {/* Text */}
      <Text style={bannerStyles.restaurantName} numberOfLines={1}>{restaurantName}</Text>
      <Text style={bannerStyles.greeting}>{t(getGreeting())}, {staffFirstName}!</Text>
      <Text style={bannerStyles.date}>{today}</Text>
    </View>
  );
}

const bannerStyles = StyleSheet.create({
  wrapper: {
    marginHorizontal: -16,
    marginTop: -16,
    marginBottom: 20,
    paddingTop: 32,
    paddingBottom: 36,
    alignItems: 'center',
    borderBottomLeftRadius: 28,
    borderBottomRightRadius: 28,
    overflow: 'hidden',
  },
  circle1: {
    position: 'absolute', width: 180, height: 180, borderRadius: 90,
    top: -60, right: -40,
  },
  circle2: {
    position: 'absolute', width: 120, height: 120, borderRadius: 60,
    bottom: -30, left: -20,
  },
  logoImage: {
    width: 80, height: 80, borderRadius: 20,
    borderWidth: 3, borderColor: 'rgba(255,255,255,0.5)',
    marginBottom: 12,
  },
  logoCircle: {
    width: 80, height: 80, borderRadius: 20,
    backgroundColor: 'rgba(255,255,255,0.2)',
    borderWidth: 3, borderColor: 'rgba(255,255,255,0.5)',
    alignItems: 'center', justifyContent: 'center',
    marginBottom: 12,
  },
  logoInitials: {
    color: '#fff', fontFamily: 'Poppins_700Bold', fontSize: 30, lineHeight: 36,
  },
  restaurantName: {
    color: '#fff', fontFamily: 'Poppins_700Bold', fontSize: 22, lineHeight: 28, textAlign: 'center',
    paddingHorizontal: 24,
  },
  greeting: {
    color: 'rgba(255,255,255,0.85)', fontFamily: 'Poppins_400Regular',
    fontSize: 13, marginTop: 4, textAlign: 'center',
  },
  date: {
    color: 'rgba(255,255,255,0.65)', fontFamily: 'Poppins_400Regular',
    fontSize: 11, marginTop: 2, textAlign: 'center',
  },
});

export default function CCDashboardScreen({ navigation }) {
  const t = useT();
  const theme = useTheme();
  const { format, decimals } = useCurrency();
  const { pendingCount, lastSyncTime } = useSyncStore();
  const { user } = useAuthStore();

  const mountedRef = useRef(true);
  useEffect(() => { return () => { mountedRef.current = false; }; }, []);

  const [loading, setLoading]           = useState(true);
  const [refreshing, setRefreshing]     = useState(false);
  const [billRequests, setBillRequests] = useState([]);
  const [recentOrders, setRecentOrders] = useState([]);
  const [stats, setStats]               = useState({ total: 0, pending: 0, completed: 0, cancelled: 0 });
  const [completing, setCompleting]     = useState(null);
  const [snack, setSnack]               = useState('');
  const [isOffline, setIsOffline]       = useState(false);
  const [printBillId, setPrintBillId]   = useState(null);

  // Per-card action menus
  const [menuOpenId, setMenuOpenId]       = useState(null);
  // Cancel dialog
  const [cancelDialog, setCancelDialog]   = useState(null);
  const [cancelReason, setCancelReason]   = useState('');
  const [cancelling, setCancelling]       = useState(false);
  // Transfer dialog
  const [transferDialog, setTransferDialog]     = useState(null);
  const [tables, setTables]                     = useState([]);
  const [targetTable, setTargetTable]           = useState(null);
  const [tableMenuVisible, setTableMenuVisible] = useState(false);
  const [transferring, setTransferring]         = useState(false);

  // "My Recent Orders" and "Today's Summary" are about today (same as the server's period=today)
  const isToday = (o) => {
    const d = new Date(o?.created_at || 0);
    const n = new Date();
    return d.getFullYear() === n.getFullYear() && d.getMonth() === n.getMonth() && d.getDate() === n.getDate();
  };

  const fetchAll = useCallback(async (silent = false) => {
    if (!silent && mountedRef.current) setLoading(true);
    try {
      const net = await NetInfo.fetch();
      if (!mountedRef.current) return;
      const offlinePending = await getOfflinePendingOrders();
      if (!mountedRef.current) return;

      if ((await resolveOnline(net))) {
        // Bill requests need the "Request Bill" permission: when it is off the server answers
        // 403. That must only leave this list empty — it used to fail the whole screen and
        // show "Offline" while the phone was online.
        const [ordersData, billData] = await Promise.all([
          apiOrdersWithCounts({ period: 'today' }),
          apiBillRequests().catch((e) => (e?.response ? { bill_requests: [] } : null)),
        ]);
        if (!mountedRef.current) return;
        const orders = Array.isArray(ordersData?.orders) ? ordersData.orders : [];
        const allOrders = [...offlinePending, ...orders];
        // no answer for bill requests (connection dropped): keep showing today's saved list
        setBillRequests(billData ? (billData.bill_requests || []) : (await loadCachedBillRequests()).filter(isToday));
        if (billData) {
          try { await setSyncMeta(BILL_CACHE_KEY, JSON.stringify(billData.bill_requests || [])); } catch { /* best-effort */ }
        }
        setRecentOrders(allOrders.slice(0, 10));
        // The server counts ALL of today's orders (also paid bills the restaurant hides after
        // X hours, and past the 100 it sends); orders still waiting on this phone are added
        const c = ordersData?.counts;
        const local = countOrders(offlinePending);
        setStats(c ? {
          total:     (c.total || 0)     + local.total,
          pending:   (c.pending || 0)   + local.pending,
          completed: (c.completed || 0) + local.completed,
          cancelled: (c.cancelled || 0) + local.cancelled,
        } : countOrders(allOrders));
        setIsOffline(false);
        try { await cacheOrders(orders); } catch { /* best-effort */ }
      } else {
        const cached = (await getOrders()).filter(isToday);   // saved orders of any day: today's only
        if (!mountedRef.current) return;
        const allOrders = [...offlinePending, ...cached];
        setRecentOrders(allOrders.slice(0, 10));
        setBillRequests((await loadCachedBillRequests()).filter(isToday));
        setStats(countOrders(allOrders));
        setIsOffline(true);
      }
    } catch (err) {
      try {
        const offlinePending = await getOfflinePendingOrders();
        const cached = (await getOrders()).filter(isToday);   // saved orders of any day: today's only
        if (!mountedRef.current) return;
        const allOrders = [...offlinePending, ...cached];
        setRecentOrders(allOrders.slice(0, 10));
        setBillRequests((await loadCachedBillRequests()).filter(isToday));
        setStats(countOrders(allOrders));
      } catch {
        if (mountedRef.current) { setRecentOrders([]); setBillRequests([]); }
      }
      // "Offline" only when the server could not be reached; an answer (even an error) means
      // the phone is online — the cached orders are still shown, without the offline banner.
      if (mountedRef.current) setIsOffline(!err?.response);
    } finally {
      if (mountedRef.current) { setLoading(false); setRefreshing(false); }
    }
  }, []);

  // Load now, refresh every 30 s while this screen is on top
  useScreenPolling(fetchAll, 30_000);
  // Re-fetch when a sync completes or a new offline order is placed (not again on open)
  useRefreshAfterSync(fetchAll, pendingCount, lastSyncTime);

  const handleComplete = async (id) => {
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack(t('No internet — connect to complete a bill request')); return; }
    setCompleting(id);
    try {
      await apiCompleteBillRequest(id);
      if (!mountedRef.current) return;
      setBillRequests((prev) => prev.filter((r) => r.id !== id));
      setSnack(t('Bill request marked as complete'));
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || err.response?.data?.detail || t('Could not complete request'));
    } finally {
      if (mountedRef.current) setCompleting(null);
    }
  };

  // ── Print bill ──────────────────────────────────────────────────────────────
  const handlePrintBill = async (order) => {
    if (mountedRef.current) setPrintBillId(order.id);
    const staffName = [user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username || '';
    try {
      const ok = await printReceipt({
        orderId: order._is_offline_pending ? undefined : order.id,
        order,
        restaurantName: user?.restaurant_name || 'Restaurant',
        currencySymbol: user?.currency_symbol || '',
        staffName,
        decimals,
      });
      if (isPrinterUnreachable(ok)) { if (mountedRef.current) setSnack(t('Printer not reachable')); return; }
      if (ok && mountedRef.current) setSnack(t('Bill sent to printer'));
    } catch (err) {
      if (mountedRef.current) setSnack(t('Print failed: {error}', { error: err.message || t('Unknown error') }));
    } finally {
      if (mountedRef.current) setPrintBillId(null);
    }
  };

  const handleDismissError = useCallback(async (offlineId) => {
    try {
      await useSyncStore.getState().deleteQueuedOrder(offlineId);
      if (mountedRef.current) fetchAll(true);
    } catch (e) {
      if (mountedRef.current) setSnack(e?.code === 'SYNC_IN_PROGRESS' ? 'Sync in progress – try again in a moment' : 'Could not dismiss order');
    }
  }, [fetchAll]);

  // ── Cancel order ────────────────────────────────────────────────────────────
  const openCancel = (order) => { setCancelDialog(order); setCancelReason(''); };

  const handleCancel = async () => {
    if (!cancelDialog) return;
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack(t('No internet — connect to cancel an order')); setCancelDialog(null); return; }
    setCancelling(true);
    try {
      await apiCancelOrder(cancelDialog.id, cancelReason.trim());
      if (!mountedRef.current) return;
      setCancelDialog(null);
      setSnack(t('Order cancelled'));
      fetchAll(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || err.response?.data?.detail || t('Cancel failed'));
    } finally {
      if (mountedRef.current) setCancelling(false);
    }
  };

  // ── Transfer table ───────────────────────────────────────────────────────────
  const openTransfer = async (order) => {
    setTransferDialog(order);
    setTargetTable(null);
    setTableMenuVisible(false);
    const currentTblNum = String(order.table_number ?? '');
    try {
      const list = await apiTables();
      if (!mountedRef.current) return;
      setTables((list || []).filter((tb) =>
        tb.is_available === true &&
        String(tb.table_number ?? tb.tbl_no) !== currentTblNum,
      ));
    } catch {
      setTables([]);
    }
  };

  const handleTransfer = async () => {
    if (!transferDialog || !targetTable) return;
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack(t('No internet — connect to transfer table')); setTransferDialog(null); return; }
    setTransferring(true);
    try {
      await apiTransferTable(transferDialog.id, targetTable.id);
      if (!mountedRef.current) return;
      setTransferDialog(null);
      setSnack(t('Table transferred'));
      fetchAll(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || err.response?.data?.detail || t('Transfer failed'));
    } finally {
      if (mountedRef.current) setTransferring(false);
    }
  };

  if (loading) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" />
      </View>
    );
  }

  return (
    <ScrollView
      contentContainerStyle={styles.container}
      refreshControl={
        <RefreshControl refreshing={refreshing} onRefresh={() => { setRefreshing(true); fetchAll(true); }} />
      }
    >
      {/* Offline / pending-sync banner */}
      <Banner
        visible={isOffline || pendingCount > 0}
        icon={isOffline ? 'wifi-off' : 'cloud-upload'}
        actions={[]}
        style={{ backgroundColor: isOffline ? '#FFF8E1' : '#E8F5E9', marginHorizontal: -16, marginTop: -16, marginBottom: 8 }}
      >
        {isOffline
          ? (pendingCount > 0
            ? t('Offline – showing cached orders. {n} queued for sync.', { n: pendingCount })
            : t('Offline – showing cached orders. Connect to sync latest data.'))
          : t('{n} order(s) queued – will sync automatically when internet is available.', { n: pendingCount })}
      </Banner>
      <SyncWarningsBanner />

      {/* Restaurant Banner */}
      <RestaurantBanner />

      {/* Stats Cards */}
      <Text variant="titleMedium" style={styles.sectionTitle}>{t("Today's Summary")}</Text>
      <View style={styles.statsRow}>
        <StatCard label={t('Total')}     value={stats.total}     color="#2c3e50" icon="clipboard-list-outline" />
        <StatCard label={t('Pending')}   value={stats.pending}   color="#FF8F00" icon="clock-outline" />
        <StatCard label={t('Done')}      value={stats.completed} color="#2E7D32" icon="check-circle-outline" />
        <StatCard label={t('Cancelled')} value={stats.cancelled} color="#C62828" icon="close-circle-outline" />
      </View>

      {/* Pending Bill Requests */}
      <View style={styles.sectionHeader}>
        <Text variant="titleMedium" style={styles.sectionTitle}>{t('Bill Requests')}</Text>
        <Chip icon="bell" mode="outlined" compact>
          {t('{n} pending', { n: billRequests.length })}
        </Chip>
      </View>

      {billRequests.length === 0 ? (
        <Card style={styles.emptyCard}>
          <Card.Content style={styles.emptyContent}>
            <Text variant="bodyMedium" style={{ opacity: 0.5 }}>{t('No pending bill requests')}</Text>
          </Card.Content>
        </Card>
      ) : (
        billRequests.map((req) => (
          <Card key={req.id} style={styles.card}>
            <Card.Content>
              <View style={styles.row}>
                <Text variant="titleMedium" style={{ fontFamily: 'Poppins_700Bold' }}>
                  {t('Table {n}', { n: req.table_number })}
                </Text>
                <Chip
                  mode="flat"
                  compact
                  style={{ backgroundColor: '#FFF9C4' }}
                  textStyle={{ fontSize: 11 }}
                >
                  {t('PENDING')}
                </Chip>
              </View>
              <Text variant="bodySmall" style={styles.meta}>
                {t('Requested at {time}', { time: new Date(req.created_at).toLocaleTimeString() })}
              </Text>
              {req.requested_by_name ? (
                <Text variant="bodySmall" style={styles.meta}>{t('By: {name}', { name: req.requested_by_name })}</Text>
              ) : null}
            </Card.Content>
            <Card.Actions>
              <Button mode="outlined" onPress={() => navigation.navigate('Payments')}>
                {t('Process Payment')}
              </Button>
              <Button
                mode="contained"
                loading={completing === req.id}
                disabled={completing === req.id}
                onPress={() => handleComplete(req.id)}
              >
                {t('Complete')}
              </Button>
            </Card.Actions>
          </Card>
        ))
      )}

      <Divider style={styles.divider} />

      {/* Recent Orders */}
      <View style={styles.sectionHeader}>
        <Text variant="titleMedium" style={styles.sectionTitle}>{t('My Recent Orders')}</Text>
        <Button compact mode="text" onPress={() => navigation.navigate('Payments')}>
          {t('View All')}
        </Button>
      </View>

      {recentOrders.length === 0 ? (
        <Card style={styles.emptyCard}>
          <Card.Content style={styles.emptyContent}>
            <Text variant="bodyMedium" style={{ opacity: 0.5 }}>{t('No orders today')}</Text>
          </Card.Content>
        </Card>
      ) : (
        recentOrders.map((order) => {
          const orderId    = order._is_offline_pending ? `offline_${order.offline_id}` : order.id;
          const isMenuOpen = menuOpenId === orderId;
          const isPaid = order.payment_status === 'paid';
          return (
            <Card key={orderId} style={styles.card}>
              <Card.Content>
                <View style={styles.row}>
                  <Text variant="titleSmall" style={{ fontFamily: 'Poppins_700Bold' }}>
                    #{order.order_number}
                  </Text>
                  <View style={{ flexDirection: 'row', alignItems: 'center' }}>
                    <Chip
                      mode="flat"
                      compact
                      style={{ backgroundColor: STATUS_COLORS[order.status] + '22' }}
                      textStyle={{ fontSize: 11, color: STATUS_COLORS[order.status] }}
                    >
                      {order.status?.toUpperCase()}
                    </Chip>
                    <Menu
                      visible={isMenuOpen}
                      onDismiss={() => setMenuOpenId(null)}
                      anchor={
                        <Button compact icon="dots-vertical" onPress={() => setMenuOpenId(isMenuOpen ? null : orderId)} />
                      }
                    >
                      <Menu.Item leadingIcon="printer" title={t('Print Bill')} disabled={printBillId === order.id} onPress={() => { setMenuOpenId(null); handlePrintBill(order); }} />
                      <Menu.Item leadingIcon="swap-horizontal" title={t('Transfer Table')} onPress={() => { setMenuOpenId(null); openTransfer(order); }} disabled={isPaid || order.status === 'cancelled' || order.order_type === 'delivery' || order.order_type === 'pickup'} />
                      {/* Customer care may cancel only pending orders (server rule) */}
                      {order.status === 'pending' && !isPaid && (
                        <>
                          <Divider />
                          <Menu.Item leadingIcon="close-circle-outline" title={t('Cancel Order')} titleStyle={{ color: '#E53935' }} onPress={() => { setMenuOpenId(null); openCancel(order); }} />
                        </>
                      )}
                    </Menu>
                  </View>
                </View>
                {order._is_sync_error && (
                  <>
                    <Chip
                      icon="alert-circle"
                      mode="flat"
                      compact
                      style={{ backgroundColor: '#FFEBEE', alignSelf: 'flex-start', marginBottom: 4 }}
                      textStyle={{ fontSize: 10, color: '#C62828' }}
                    >
                      {t('Sync Failed – re-take manually')}
                    </Chip>
                    {!!order.error_message && (
                      <Text variant="bodySmall" style={{ color: '#C62828', fontSize: 10, opacity: 0.8, marginBottom: 4 }}>
                        {order.error_message}
                      </Text>
                    )}
                  </>
                )}
                {order._is_offline_pending && !order._is_sync_error && (
                  <Chip
                    icon="cloud-upload"
                    mode="flat"
                    compact
                    style={{ backgroundColor: '#FFF3E0', alignSelf: 'flex-start', marginBottom: 4 }}
                    textStyle={{ fontSize: 10, color: '#E65100' }}
                  >
                    {t('Queued – syncs when online')}
                  </Chip>
                )}
                <Text variant="bodySmall" style={styles.meta}>
                  {order.order_type === 'delivery' ? `🚴 ${t('Delivery')}` : t('Table {n}', { n: order.table_number ?? '?' })} · {order.items_count !== 1
                    ? t('{n} items', { n: order.items_count })
                    : t('{n} item', { n: order.items_count })}
                </Text>
                <View style={styles.row}>
                  <Text variant="bodySmall">{t('Total')}: {format(order.total)}</Text>
                  <Text
                    variant="bodySmall"
                    style={{ color: isPaid ? '#2E7D32' : '#C62828', fontFamily: 'Poppins_700Bold' }}
                  >
                    {order.payment_status?.toUpperCase() || 'UNPAID'}
                  </Text>
                </View>
              </Card.Content>
              {order._is_offline_pending && !order._is_sync_error && (
                <Card.Actions>
                  <Button compact mode="outlined" icon="printer" disabled={printBillId === order.id} loading={printBillId === order.id} onPress={() => handlePrintBill(order)}>{t('Print')}</Button>
                  <Button compact mode="text" onPress={() => navigation.navigate('Payments')}>{t('Pay / Manage')}</Button>
                </Card.Actions>
              )}
              {order._is_sync_error && (
                <Card.Actions>
                  <Button
                    mode="outlined"
                    compact
                    textColor="#C62828"
                    onPress={() => handleDismissError(order.offline_id)}
                  >
                    {t('Dismiss')}
                  </Button>
                </Card.Actions>
              )}
            </Card>
          );
        })
      )}

      <Portal>
        {/* Cancel Order Dialog */}
        <Dialog visible={!!cancelDialog} onDismiss={() => setCancelDialog(null)}>
          <Dialog.Title>{t('Cancel Order')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 12, opacity: 0.7 }}>
              {t('Order #{number}', { number: cancelDialog?.order_number || cancelDialog?.id })} · {t('Table {n}', { n: cancelDialog?.table_number })}
            </Text>
            <TextInput label={t('Reason (optional)')} value={cancelReason}
              onChangeText={setCancelReason} mode="outlined" multiline numberOfLines={2} />
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setCancelDialog(null)}>{t('Back')}</Button>
            <Button mode="contained" buttonColor="#E53935" loading={cancelling} disabled={cancelling} onPress={handleCancel}>{t('Cancel Order')}</Button>
          </Dialog.Actions>
        </Dialog>

        {/* Transfer Table Dialog */}
        <Dialog visible={!!transferDialog} onDismiss={() => setTransferDialog(null)}>
          <Dialog.Title>{t('Transfer Table')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 12, opacity: 0.7 }}>
              {t('Move order #{number} from Table {table}', { number: transferDialog?.order_number || transferDialog?.id, table: transferDialog?.table_number })}
            </Text>
            <Menu
              visible={tableMenuVisible}
              onDismiss={() => setTableMenuVisible(false)}
              anchor={
                <Button mode="outlined" onPress={() => setTableMenuVisible(true)}
                  icon="table-chair" style={{ marginBottom: 4 }}>
                  {targetTable ? t('Table {n}', { n: targetTable.table_number ?? targetTable.tbl_no }) : t('Select available table')}
                </Button>
              }
            >
              {tables.map((tb) => (
                <Menu.Item key={tb.id} title={t('Table {n}', { n: tb.table_number ?? tb.tbl_no })}
                  onPress={() => { setTargetTable(tb); setTableMenuVisible(false); }} />
              ))}
              {tables.length === 0 && <Menu.Item title={t('No available tables')} disabled />}
            </Menu>
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setTransferDialog(null)}>{t('Cancel')}</Button>
            <Button mode="contained" loading={transferring} disabled={transferring || !targetTable} onPress={handleTransfer}>{t('Transfer')}</Button>
          </Dialog.Actions>
        </Dialog>
      </Portal>

      <Snackbar visible={!!snack} onDismiss={() => setSnack('')} duration={3000}>
        {t(snack)}
      </Snackbar>
    </ScrollView>
  );
}

function StatCard({ label, value, color, icon }) {
  return (
    <Surface style={[styles.statCard, { backgroundColor: color + '12' }]} elevation={0}>
      <View style={[styles.statIconWrap, { backgroundColor: color + '25' }]}>
        <MaterialCommunityIcons name={icon} size={20} color={color} />
      </View>
      <Text style={[styles.statValue, { color }]}>{value ?? 0}</Text>
      <Text style={styles.statLabel}>{label}</Text>
    </Surface>
  );
}

const styles = StyleSheet.create({
  container:     { padding: 16, paddingBottom: 32 },
  center:        { flex: 1, justifyContent: 'center', alignItems: 'center' },
  sectionTitle:  { fontFamily: 'Poppins_700Bold', marginBottom: 8 },
  sectionHeader: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 },
  statsRow:      { flexDirection: 'row', gap: 8, marginBottom: 20 },
  statCard:      {
    flex: 1,
    alignItems: 'center',
    paddingVertical: 14,
    paddingHorizontal: 6,
    borderRadius: 10,
  },
  statIconWrap:  {
    width: 40,
    height: 40,
    borderRadius: 20,
    alignItems: 'center',
    justifyContent: 'center',
    marginBottom: 8,
  },
  statValue:     { fontFamily: 'Poppins_700Bold', fontSize: 22, lineHeight: 28 },
  statLabel:     { fontFamily: 'Poppins_500Medium', fontSize: 10, opacity: 0.7, marginTop: 2, textAlign: 'center' },
  divider:       { marginVertical: 16 },
  card:          { marginBottom: 10, borderRadius: 10 },
  emptyCard:     { borderRadius: 10, marginBottom: 8 },
  emptyContent:  { alignItems: 'center', paddingVertical: 24 },
  row:           { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 },
  meta:          { opacity: 0.65, marginBottom: 2 },
});

