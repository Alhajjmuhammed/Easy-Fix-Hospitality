import React, { useEffect, useState, useCallback, useRef } from 'react';
import { View, FlatList, StyleSheet, RefreshControl, Alert, ScrollView } from 'react-native';
import {
  Text, Card, Button, TextInput, Dialog, Portal, Chip,
  ActivityIndicator, Snackbar, Banner, useTheme, SegmentedButtons, FAB, Divider, Menu,
  List, RadioButton,
} from 'react-native-paper';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import NetInfo from '@react-native-community/netinfo';
import { isOnline, isNetworkError, newClientId, resolveOnline, onlineForAction } from '../../utils/network';
import { apiOrders, apiUpdateOrderStatus, apiCancelOrder, apiTransferTable } from '../../api/orders';
import { apiProcessPayment, apiVoidPayment } from '../../api/payments';
import { apiTables } from '../../api/tables';
import { apiRidersList, apiAssignRider, apiAutoAssign } from '../../api/delivery';
import { getOrders, cacheOrders, getOfflinePendingOrders, deleteOfflineOrder, saveOfflinePayment, saveOfflinePaymentForOfflineOrder, getTables } from '../../database/operations';
import { useSyncStore } from '../../store/useSyncStore';
import { usePrinterStore } from '../../store/usePrinterStore';
import { useCurrency } from '../../hooks/useCurrency';
import { useAuthStore } from '../../store/useAuthStore';
import { printReceipt, isPrinterUnreachable } from '../../utils/printer';
import { STATUS_COLORS } from '../../constants/statusColors';
import { IN_PROGRESS_STATUSES, FINISHED_STATUSES, isActiveOrder, isLocalToday, mergeOrders } from '../../utils/orderFilters';
import { useT } from '../../i18n';
import { useScreenPolling, useRefreshAfterSync } from '../../hooks/useScreenPolling';
import LoyaltyPayBox from '../../components/LoyaltyPayBox';
import MobileMoneyBox from '../../components/MobileMoneyBox';
import SyncWarningsBanner from '../../components/SyncWarningsBanner';

const PAYMENT_METHODS = [
  { value: 'cash',    label: 'Cash' },
  { value: 'card',    label: 'Card' },
  { value: 'digital', label: 'Digital' },
  { value: 'voucher', label: 'Voucher' },
];

// Names for every payment method the server may return (void picker)
const METHOD_LABELS = {
  cash: 'Cash', card: 'Card', digital: 'Digital', voucher: 'Voucher',
  loyalty: 'Loyalty points', mobile: 'Mobile money',
};

const STATUS_NEXT = {
  pending:   'confirmed',
  confirmed: 'preparing',
  preparing: 'ready',
  ready:     'served',
};

export default function CashierDashboardScreen({ navigation }) {
  const theme = useTheme();
  const t = useT();
  const { format, decimals } = useCurrency();
  const { pendingCount, lastSyncTime } = useSyncStore();
  const { user } = useAuthStore();

  const mountedRef = useRef(true);
  useEffect(() => { return () => { mountedRef.current = false; }; }, []);

  const [orders,          setOrders]          = useState([]);
  const [loading,         setLoading]         = useState(true);
  const [refreshing,      setRefreshing]      = useState(false);
  const [filter,          setFilter]          = useState('active');
  const [updatingStatus,  setUpdatingStatus]  = useState(null);
  const [snack,           setSnack]           = useState('');
  const [isOffline,       setIsOffline]       = useState(false);
  const [printBillId,     setPrintBillId]     = useState(null);
  // expanded offline order detail view (inline)
  const [expandedId,      setExpandedId]      = useState(null);

  // Pay dialog
  const [payDialog,  setPayDialog]  = useState(null);
  const [amount,     setAmount]     = useState('');
  const [method,     setMethod]     = useState('cash');
  const [loyaltyCode, setLoyaltyCode] = useState('');
  const [reference,  setReference]  = useState('');
  const [paying,     setPaying]     = useState(false);

  // Void dialog
  const [voidDialog,    setVoidDialog]    = useState(null);
  const [voidReason,    setVoidReason]    = useState('');
  const [voiding,       setVoiding]       = useState(false);

  // Payment picker (for orders with multiple payments — choose which to void)
  const [paymentPickerOrder,   setPaymentPickerOrder]   = useState(null);
  const [paymentPickerVisible, setPaymentPickerVisible] = useState(false);

  // Cancel dialog
  const [cancelDialog,  setCancelDialog]  = useState(null);
  const [cancelReason,  setCancelReason]  = useState('');
  const [cancelError,   setCancelError]   = useState('');
  const [cancelling,    setCancelling]    = useState(false);

  // Transfer dialog
  const [transferDialog, setTransferDialog] = useState(null);
  const [tables,          setTables]         = useState([]);
  const [targetTable,     setTargetTable]    = useState(null);
  const [transferring,    setTransferring]   = useState(false);
  const [tableMenuVisible, setTableMenuVisible] = useState(false);

  // Assign rider dialog
  const [assignDialog,    setAssignDialog]    = useState(null);
  const [riderOptions,    setRiderOptions]    = useState([]);
  const [selectedRider,   setSelectedRider]   = useState(null);
  const [assigning,       setAssigning]       = useState(false);
  const [autoAssigning,   setAutoAssigning]   = useState(false);

  // Per-card action menus
  const [menuOpenId, setMenuOpenId] = useState(null);

  // Same rules as the online filters, applied to the cached orders
  const filterCached = useCallback((cached) => (
    filter === 'active'
      ? cached.filter(isActiveOrder)
      : cached.filter((o) => isLocalToday(o.created_at))
  ), [filter]);

  const fetchSeq = useRef(0);
  const fetchOrders = useCallback(async (silent = false) => {
    // A slower, older request (e.g. the two-request "Active" load) must not overwrite the
    // list of a newer one (the user switched filter meanwhile).
    const seq = ++fetchSeq.current;
    const stale = () => !mountedRef.current || seq !== fetchSeq.current;
    if (!silent && mountedRef.current) setLoading(true);
    try {
      const net = await NetInfo.fetch();
      if (stale()) return;
      const offlinePending = await getOfflinePendingOrders();
      if (stale()) return;

      if ((await resolveOnline(net))) {
        // The server ANDs its filters, so "Active" takes two requests: orders in progress,
        // plus served/delivered orders that are not fully paid yet.
        // "All Today" = every order created today.
        const listOf = (data) => (Array.isArray(data) ? data : data?.results || []);
        let fetched;
        if (filter === 'active') {
          const [inProgress, openBills] = await Promise.all([
            apiOrders({ status: IN_PROGRESS_STATUSES.join(',') }),
            apiOrders({ status: FINISHED_STATUSES.join(','), payment_status: 'unpaid,partial' }),
          ]);
          fetched = mergeOrders(listOf(inProgress), listOf(openBills));
        } else {
          fetched = listOf(await apiOrders({ period: 'today' }));
        }
        if (stale()) return;
        setOrders([...offlinePending, ...fetched]);
        setIsOffline(false);
        try { await cacheOrders(fetched); } catch { /* best-effort */ }
      } else {
        const cached = await getOrders(null);
        if (stale()) return;
        setOrders([...offlinePending, ...filterCached(cached)]);
        setIsOffline(true);
      }
    } catch {
      try {
        const offlinePending = await getOfflinePendingOrders();
        const cached = await getOrders(null);
        if (stale()) return;
        setOrders([...offlinePending, ...filterCached(cached)]);
      } catch {
        if (!stale()) setOrders([]);
      }
      if (!stale()) setIsOffline(true);
    } finally {
      if (!stale()) { setLoading(false); setRefreshing(false); }
    }
  }, [filter, filterCached]);

  // Load now (and on a filter change), refresh every 20 s while this screen is on top
  useScreenPolling(fetchOrders, 20_000);
  // Re-fetch when a sync completes or a new offline order is placed (not again on open)
  useRefreshAfterSync(fetchOrders, pendingCount, lastSyncTime);

  // ── Status advance ─────────────────────────────────────────────────────────
  const handleStatusAdvance = async (order) => {
    const next = STATUS_NEXT[order.status];
    if (!next) return;
    if (order._is_offline_pending) {
      // Not on the server yet: a status change here would never be sent. The buttons are
      // hidden for these orders ("Waiting to sync"); this guards any other caller.
      setSnack('Waiting to sync – the status can be changed once the order is sent');
      return;
    }
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to update order status'); return; }
    setUpdatingStatus(order.id);
    try {
      await apiUpdateOrderStatus(order.id, next);
      if (!mountedRef.current) return;
      fetchOrders(true);
    } catch {
      if (mountedRef.current) setSnack('Could not update status');
    } finally {
      if (mountedRef.current) setUpdatingStatus(null);
    }
  };

  // ── Payment ────────────────────────────────────────────────────────────────
  // One id per pay dialog: sent with the online payment and reused for its offline-queue
  // copy, so a payment the server already recorded is never recorded twice.
  const payIdRef = useRef(null);
  const openPayment = (order) => {
    setPayDialog(order);
    payIdRef.current = newClientId('pay');
    setAmount(String(order.balance_due > 0 ? order.balance_due : order.total ?? ''));
    setMethod('cash');
    setReference('');
  };

  const handlePayment = async () => {
    if (!payDialog || !amount) return;
    const parsed = parseFloat(amount);
    if (isNaN(parsed) || parsed <= 0) { setSnack('Enter a valid amount'); return; }
    if (paying) return;              // a second tap while this payment is being made
    setPaying(true);                 // before the connection check (up to 5 s): no second payment
    if (method === 'loyalty') {
      // Points are checked and taken by the server, so they can't be used offline
      const onlineNow = await isOnline();
      if (payDialog._is_offline_pending || !onlineNow) {
        if (mountedRef.current) setPaying(false);
        setSnack('Loyalty points need an internet connection');
        return;
      }
    }
    try {
      if (payDialog._is_offline_pending) {
        await saveOfflinePaymentForOfflineOrder({
          offline_id:        payIdRef.current,
          offline_order_ref: payDialog.offline_id,
          order_number:      payDialog.order_number,
          amount:            parsed,
          payment_method:    method,
          reference_number:  reference.trim(),
          notes:             '',
        });
        await useSyncStore.getState().refreshPendingCount();
        if (!mountedRef.current) return;
        setOrders((prev) =>
          prev.map((o) => {
            if (o.offline_id !== payDialog.offline_id) return o;
            const newPaid = (o.total_paid ?? 0) + parsed;
            const newDue  = Math.max(0, (o.balance_due ?? o.total ?? 0) - parsed);
            const newStatus = newDue <= 0 ? 'paid' : newPaid > 0 ? 'partial' : o.payment_status;
            return { ...o, total_paid: newPaid, balance_due: newDue, payment_status: newStatus };
          })
        );
        const paidOrder   = payDialog;
        const payForPrint = { payment_method: method, amount: parsed, created_at: new Date().toISOString(), id: null };
        const staffName   = [user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username || '';
        setPayDialog(null);
        setSnack('Payment queued – will sync when online');
        if (usePrinterStore.getState().autoPrintAfterPayment) {
          printReceipt({ order: paidOrder, payment: payForPrint, restaurantName: user?.restaurant_name || 'Restaurant', currencySymbol: user?.currency_symbol || '', staffName, decimals }).then((ok) => { if (isPrinterUnreachable(ok) && mountedRef.current) setSnack(t('Printer not reachable')); }).catch(() => { if (mountedRef.current) setSnack('Auto-print failed — check printer settings'); });
        }
        return;
      }

      const online = await isOnline();
      if (!mountedRef.current) return;
      // Save on this phone with the dialog's payment id — the same id the online attempt
      // sends — so a payment the server already took is not recorded twice at sync.
      const queuePayment = async (doneMessage) => {
        await saveOfflinePayment({
          offline_id:       payIdRef.current,
          order_id:         payDialog.id,
          order_number:     payDialog.order_number,
          amount:           parsed,
          payment_method:   method,
          reference_number: reference.trim(),
          notes:            '',
        });
        await useSyncStore.getState().refreshPendingCount();
        if (!mountedRef.current) return;
        setOrders((prev) =>
          prev.map((o) => {
            if (o.id !== payDialog.id) return o;
            const newPaid = (o.total_paid ?? 0) + parsed;
            const newDue  = Math.max(0, (o.balance_due ?? o.total ?? 0) - parsed);
            const newStatus = newDue <= 0 ? 'paid' : newPaid > 0 ? 'partial' : o.payment_status;
            return { ...o, total_paid: newPaid, balance_due: newDue, payment_status: newStatus };
          })
        );
        const paidOrder   = payDialog;
        const payForPrint = { payment_method: method, amount: parsed, created_at: new Date().toISOString(), id: null };
        const staffName   = [user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username || '';
        setPayDialog(null);
        setSnack(doneMessage);
        if (usePrinterStore.getState().autoPrintAfterPayment) {
          printReceipt({ order: paidOrder, payment: payForPrint, restaurantName: user?.restaurant_name || 'Restaurant', currencySymbol: user?.currency_symbol || '', staffName, decimals }).then((ok) => { if (isPrinterUnreachable(ok) && mountedRef.current) setSnack(t('Printer not reachable')); }).catch(() => { if (mountedRef.current) setSnack('Auto-print failed — check printer settings'); });
        }
      };
      if (!online) {
        if (method === 'loyalty') { setSnack('Loyalty points need an internet connection'); return; }
        await queuePayment('No internet – payment saved and will sync automatically');
        return;
      }
      let payRes;
      try {
        // Loyalty is redeemed online only (the server refuses it with an offline_id).
        payRes = await apiProcessPayment({ order_id: payDialog.id, amount: parsed, payment_method: method, reference_number: reference.trim(), ...(method === 'loyalty' ? { loyalty_code: loyaltyCode } : { offline_id: payIdRef.current }) });
      } catch (err) {
        // Dropped request: it may have reached the server. Queue it with the same id —
        // the server returns the earlier payment instead of taking the money twice.
        if (isNetworkError(err) && method !== 'loyalty') {
          await queuePayment('Connection lost – payment saved on this phone and will sync automatically');
          return;
        }
        throw err;
      }
      if (!mountedRef.current) return;
      const paidOrder   = payDialog;
      const payForPrint = { payment_method: method, amount: parsed, created_at: new Date().toISOString(), id: payRes?.payment?.id ?? null };
      const staffName   = [user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username || '';
      setPayDialog(null);
      setSnack('Payment recorded');
      if (usePrinterStore.getState().autoPrintAfterPayment) {
        printReceipt({ order: paidOrder, payment: payForPrint, restaurantName: user?.restaurant_name || 'Restaurant', currencySymbol: user?.currency_symbol || '', staffName, decimals }).then((ok) => { if (isPrinterUnreachable(ok) && mountedRef.current) setSnack(t('Printer not reachable')); }).catch(() => { if (mountedRef.current) setSnack('Auto-print failed — check printer settings'); });
      }
      fetchOrders(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || err.response?.data?.detail || 'Payment failed');
    } finally {
      if (mountedRef.current) setPaying(false);
    }
  };

  // ── Void ───────────────────────────────────────────────────────────────────
  const openVoid = (order) => {
    if (order.payments?.length > 1) {
      setPaymentPickerOrder(order);
      setPaymentPickerVisible(true);
    } else {
      const payment = order.payments?.[0];
      if (!payment) { setSnack('No payment found to void'); return; }
      setVoidDialog({ order, paymentId: payment.id });
      setVoidReason('');
    }
  };

  const handleVoid = async () => {
    if (!voidDialog) return;
    // The server refuses a void without a reason
    if (!voidReason.trim()) { setSnack('Enter a reason for the void'); return; }
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to void a payment'); setVoidDialog(null); return; }
    setVoiding(true);
    try {
      await apiVoidPayment(voidDialog.paymentId, voidReason.trim());
      if (!mountedRef.current) return;
      setVoidDialog(null);
      setSnack('Payment voided');
      fetchOrders(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || err.response?.data?.detail || 'Void failed');
    } finally {
      if (mountedRef.current) setVoiding(false);
    }
  };

  // ── Cancel order ───────────────────────────────────────────────────────────
  const openCancel = (order) => {
    setCancelDialog(order);
    setCancelReason('');
    setCancelError('');
  };

  const handleCancel = async () => {
    if (!cancelDialog) return;
    if (!cancelReason || cancelReason.trim() === '') {
      setCancelError('Reason is required');
      return;
    }
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to cancel an order'); setCancelDialog(null); return; }
    setCancelling(true);
    try {
      await apiCancelOrder(cancelDialog.id, cancelReason.trim());
      if (!mountedRef.current) return;
      setCancelDialog(null);
      setSnack('Order cancelled');
      fetchOrders(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || err.response?.data?.detail || 'Cancel failed');
    } finally {
      if (mountedRef.current) setCancelling(false);
    }
  };

  // ── Transfer table ─────────────────────────────────────────────────────────
  const openTransfer = async (order) => {
    setTransferDialog(order);
    setTargetTable(null);
    setTableMenuVisible(false);
    const currentTblNum = String(order.table_number ?? '');
    try {
      const t = await apiTables();
      if (!mountedRef.current) return;
      setTables((t || []).filter((tb) =>
        tb.is_available === true &&
        String(tb.table_number ?? tb.tbl_no) !== currentTblNum,
      ));
    } catch {
      try {
        const t = await getTables();
        if (!mountedRef.current) return;
        setTables(t.filter((tb) =>
          tb.is_available &&
          String(tb.table_number ?? tb.tbl_no) !== currentTblNum,
        ));
      } catch {
        if (mountedRef.current) setTables([]);
      }
    }
  };

  const handleTransfer = async () => {
    if (!transferDialog || !targetTable) return;
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to transfer table'); setTransferDialog(null); return; }
    setTransferring(true);
    try {
      await apiTransferTable(transferDialog.id, targetTable.id);
      if (!mountedRef.current) return;
      setTransferDialog(null);
      setSnack('Table transferred');
      fetchOrders(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || err.response?.data?.detail || 'Transfer failed');
    } finally {
      if (mountedRef.current) setTransferring(false);
    }
  };

  // ── Print bill ─────────────────────────────────────────────────────────────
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
      if (ok && mountedRef.current) setSnack('Bill sent to printer');
    } catch (err) {
      if (mountedRef.current) setSnack(t('Print failed: {error}', { error: err.message || t('unknown error') }));
    } finally {
      if (mountedRef.current) setPrintBillId(null);
    }
  };

  const handleDismissError = useCallback(async (offlineId) => {
    try {
      await useSyncStore.getState().deleteQueuedOrder(offlineId);
      if (mountedRef.current) fetchOrders(true);
    } catch (e) {
      if (mountedRef.current) setSnack(e?.code === 'SYNC_IN_PROGRESS' ? 'Sync in progress – try again in a moment' : 'Could not dismiss order');
    }
  }, [fetchOrders]);

  // ── Assign rider ────────────────────────────────────────────────────────────
  const openAssignRider = async (order) => {
    setAssignDialog(order);
    setSelectedRider(null);
    try {
      const riders = await apiRidersList(true, true);
      if (!mountedRef.current) return;
      setRiderOptions(riders || []);
    } catch {
      if (mountedRef.current) { setSnack('Could not load riders'); setAssignDialog(null); }
    }
  };

  const handleAutoAssign = async () => {
    if (!assignDialog) return;
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to auto-assign a rider'); setAssignDialog(null); return; }
    setAutoAssigning(true);
    try {
      const res = await apiAutoAssign(assignDialog.id);
      if (!mountedRef.current) return;
      setAssignDialog(null);
      const label = res.is_cross_restaurant
        ? t('Assigned to {name} ({restaurant}) from global pool', { name: res.rider_name, restaurant: res.rider_restaurant })
        : t('Assigned to {name}', { name: res.rider_name });
      setSnack(label);
      fetchOrders(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || 'Auto-assign failed');
    } finally {
      if (mountedRef.current) setAutoAssigning(false);
    }
  };

  const handleAssignRider = async () => {
    if (!assignDialog || !selectedRider) return;
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to assign a rider'); setAssignDialog(null); return; }
    setAssigning(true);
    try {
      await apiAssignRider(assignDialog.id, selectedRider);
      if (!mountedRef.current) return;
      setAssignDialog(null);
      setSnack('Rider assigned!');
      fetchOrders(true);
    } catch (err) {
      if (mountedRef.current) setSnack(err.response?.data?.error || 'Could not assign rider');
    } finally {
      if (mountedRef.current) setAssigning(false);
    }
  };

  if (loading) {
    return <View style={styles.center}><ActivityIndicator size="large" /></View>;
  }

  return (
    <View style={[styles.container, { backgroundColor: theme.colors.background }]}>
      <Banner
        visible={isOffline || pendingCount > 0}
        icon={isOffline ? 'wifi-off' : 'cloud-upload'}
        actions={[]}
        style={{ backgroundColor: isOffline ? '#FFF8E1' : '#E8F5E9' }}
      >
        {isOffline
          ? (pendingCount > 0
            ? t('Offline – showing cached orders. {count} order(s) queued for sync.', { count: pendingCount })
            : t('Offline – showing cached orders. Changes require connection.'))
          : t('{count} order(s) queued – will sync automatically when internet is available.', { count: pendingCount })}
      </Banner>
      <SyncWarningsBanner />
      <SegmentedButtons
        value={filter}
        onValueChange={setFilter}
        buttons={[
          { value: 'active', label: t('Active') },
          { value: 'all',    label: t('All Today') },
        ]}
        style={styles.filterBtns}
      />

      <FlatList
        data={orders}
        keyExtractor={(o, index) => String(o.offline_id || o.id || index)}
        contentContainerStyle={styles.list}
        refreshControl={
          <RefreshControl refreshing={refreshing} onRefresh={() => { setRefreshing(true); fetchOrders(true); }} />
        }
        ListEmptyComponent={() => (
          <View style={styles.center}>
            <MaterialCommunityIcons name="clipboard-text-off-outline" size={48} color="#ccc" />
            <Text variant="bodyLarge" style={{ opacity: 0.4, marginTop: 8 }}>{t('No orders')}</Text>
          </View>
        )}
        renderItem={({ item: order }) => {
          const isDelivery    = order.order_type === 'delivery';
          const statusColor   = STATUS_COLORS[order.status] || theme.colors.primary;
          const nextStatus    = STATUS_NEXT[order.status];
          const showAssign    = isDelivery && order.status === 'ready';
          const effectiveNext = showAssign ? null : nextStatus;
          const isPaid        = order.payment_status === 'paid' || order.payment_status === 'staff_meal';  // staff meal: never paid
          const hasPay        = order.balance_due > 0 || (!isPaid && order.status !== 'cancelled');
          const hasPayment    = order.payments && order.payments.length > 0;
          const orderId       = order._is_offline_pending ? `offline_${order.offline_id}` : order.id;
          const isMenuOpen    = menuOpenId === orderId;

          const isExpanded = expandedId === orderId;

          return (
            <Card style={styles.card}>
              <Card.Content>
                <View style={styles.row}>
                  <Text variant="titleMedium" style={{ fontFamily: 'Poppins_700Bold' }}>
                    #{order.order_number || order.id}
                  </Text>
                  <View style={styles.row}>
                    <Chip mode="flat" style={{ backgroundColor: statusColor + '22' }} textStyle={{ color: statusColor, fontSize: 11 }}>
                      {t(order.status)?.toUpperCase()}
                    </Chip>
                    <Menu
                      visible={isMenuOpen}
                      onDismiss={() => setMenuOpenId(null)}
                      anchor={
                        <Button compact icon="dots-vertical" onPress={() => setMenuOpenId(isMenuOpen ? null : orderId)} />
                      }
                    >
                      <Menu.Item
                        leadingIcon="eye"
                        title={t('View Order')}
                        onPress={() => {
                          setMenuOpenId(null);
                          if (order._is_offline_pending) {
                            setExpandedId(isExpanded ? null : orderId);
                          } else {
                            navigation.navigate('OrderDetail', { orderId: order.id });
                          }
                        }}
                      />
                      <Divider />
                      <Menu.Item leadingIcon="printer" title={t('Print Bill')} disabled={printBillId === order.id} onPress={() => { setMenuOpenId(null); handlePrintBill(order); }} />
                      <Menu.Item
                        leadingIcon="swap-horizontal"
                        title={t('Transfer Table')}
                        onPress={() => { setMenuOpenId(null); openTransfer(order); }}
                        disabled={isPaid || order.status === 'cancelled' || order._is_offline_pending
                          || order.order_type === 'delivery' || order.order_type === 'pickup'}
                      />
                      {hasPayment && !order._is_offline_pending && (
                        <Menu.Item leadingIcon="cancel" title={t('Void Payment')} onPress={() => { setMenuOpenId(null); openVoid(order); }} />
                      )}
                      <Divider />
                      <Menu.Item
                        leadingIcon="close-circle-outline"
                        title={order._is_offline_pending ? t('Delete Queued Order') : t('Cancel Order')}
                        titleStyle={{ color: '#E53935' }}
                        onPress={() => {
                          setMenuOpenId(null);
                          if (order._is_offline_pending) {
                            Alert.alert(
                              t('Delete Queued Order'),
                              t('This order has not synced yet. Deleting it is permanent and cannot be undone.'),
                              [
                                { text: t('Keep'), style: 'cancel' },
                                { text: t('Delete'), style: 'destructive', onPress: () => handleDismissError(order.offline_id) },
                              ],
                            );
                          } else {
                            openCancel(order);
                          }
                        }}
                        disabled={!order._is_offline_pending && (order.status === 'cancelled' || isPaid)}
                      />
                    </Menu>
                  </View>
                </View>
                {order._is_sync_error && (
                  <>
                    <Chip icon="alert-circle" mode="flat" compact
                      style={{ backgroundColor: '#FFEBEE', alignSelf: 'flex-start', marginBottom: 4 }}
                      textStyle={{ fontSize: 10, color: '#C62828' }}>
                      {t('Sync Failed – tap ··· to delete')}
                    </Chip>
                    {!!order.error_message && (
                      <Text variant="bodySmall" style={{ color: '#C62828', fontSize: 10, opacity: 0.8, marginBottom: 4 }}>
                        {order.error_message}
                      </Text>
                    )}
                  </>
                )}
                {order._is_offline_pending && !order._is_sync_error && (
                  <Chip icon="cloud-upload" mode="flat" compact
                    style={{ backgroundColor: '#FFF3E0', alignSelf: 'flex-start', marginBottom: 4 }}
                    textStyle={{ fontSize: 10, color: '#E65100' }}>
                    {t('Queued – syncs when online')}
                  </Chip>
                )}
                <Text variant="bodySmall" style={styles.meta}>
                  {isDelivery ? `🚴 ${t('Delivery')}` : t('Table {n}', { n: order.table_number ?? '' })} · {(order.items_count ?? order.items?.length ?? 0) !== 1 ? t('{n} items', { n: order.items_count ?? order.items?.length ?? '?' }) : t('{n} item', { n: order.items_count ?? order.items?.length ?? '?' })} · {t('Total')}: {format(order.total)}
                </Text>
                {!!order.ordered_by_name && (
                  <Text variant="bodySmall" style={styles.meta}>
                    👤 {order.ordered_by_name}{order.ordered_by_role ? ` · ${order.ordered_by_role}` : ''}
                    {order.entered_by_name ? `  ${t('(entered by {name})', { name: order.entered_by_name })}` : ''}
                  </Text>
                )}
                {order.balance_due > 0 && (
                  <Text variant="bodySmall" style={{ color: theme.colors.error, fontFamily: 'Poppins_600SemiBold' }}>
                    {t('Due: {amount}', { amount: format(order.balance_due) })}
                  </Text>
                )}
                {isPaid && (
                  <Text variant="bodySmall" style={{ color: '#2E7D32', fontFamily: 'Poppins_600SemiBold' }}>✓ {t('Fully Paid')}</Text>
                )}

                {/* Inline item list for offline-pending orders */}
                {isExpanded && order._is_offline_pending && (
                  <View style={{ marginTop: 8, borderTopWidth: 1, borderTopColor: '#eee', paddingTop: 8 }}>
                    {(order.items || []).map((item, i) => (
                      <View key={i} style={{ flexDirection: 'row', justifyContent: 'space-between', marginBottom: 2 }}>
                        <Text variant="bodySmall" style={{ flex: 1 }}>{item.quantity}× {item.name || t('Item #{id}', { id: item.product_id })}</Text>
                        <Text variant="bodySmall" style={{ fontFamily: 'Poppins_600SemiBold' }}>{format((parseFloat(item.price) || 0) * (item.quantity || 0))}</Text>
                      </View>
                    ))}
                    {order.subtotal > 0 && (
                      <View style={{ flexDirection: 'row', justifyContent: 'space-between', marginTop: 6, paddingTop: 4, borderTopWidth: 1, borderTopColor: '#eee' }}>
                        <Text variant="bodySmall" style={{ opacity: 0.6 }}>{t('Subtotal')}</Text>
                        <Text variant="bodySmall">{format(order.subtotal)}</Text>
                      </View>
                    )}
                    {order.tax_amount > 0 && (
                      <View style={{ flexDirection: 'row', justifyContent: 'space-between', marginBottom: 2 }}>
                        <Text variant="bodySmall" style={{ opacity: 0.6 }}>{t('Tax')}</Text>
                        <Text variant="bodySmall">{format(order.tax_amount)}</Text>
                      </View>
                    )}
                    {order.delivery_fee > 0 && (
                      <View style={{ flexDirection: 'row', justifyContent: 'space-between', marginBottom: 2 }}>
                        <Text variant="bodySmall" style={{ opacity: 0.6 }}>{t('Delivery fee')}</Text>
                        <Text variant="bodySmall">{format(order.delivery_fee)}</Text>
                      </View>
                    )}
                    {!!order.special_instructions && (
                      <Text variant="bodySmall" style={{ opacity: 0.6, marginTop: 4 }}>{t('Note:')} {order.special_instructions}</Text>
                    )}
                  </View>
                )}
              </Card.Content>
              <Card.Actions>
                {order._is_offline_pending ? (
                  <>
                    {/* Status can change only once the order is on the server */}
                    <Text variant="bodySmall" style={{ color: '#E65100', paddingHorizontal: 8 }}>{t('Waiting to sync')}</Text>
                    {!isPaid && (
                      <Button mode="contained" compact onPress={() => openPayment(order)}>
                        {t('Pay')}
                      </Button>
                    )}
                    {isPaid && (
                      <Text variant="bodySmall" style={{ color: '#2E7D32', paddingHorizontal: 8 }}>✓ {t('Paid (queued)')}</Text>
                    )}
                  </>
                ) : (
                  <>
                    {effectiveNext && (
                      <Button mode="outlined" compact loading={updatingStatus === order.id}
                        disabled={updatingStatus === order.id} onPress={() => handleStatusAdvance(order)}>
                        → {t(effectiveNext)}
                      </Button>
                    )}
                    {showAssign && (
                      <Button mode="outlined" compact icon="moped" onPress={() => openAssignRider(order)}>
                        {t('Assign Rider')}
                      </Button>
                    )}
                    {hasPay && !isPaid && order.status !== 'cancelled' && (
                      <Button mode="contained" compact onPress={() => openPayment(order)}>
                        {t('Pay')}
                      </Button>
                    )}
                  </>
                )}
              </Card.Actions>
            </Card>
          );
        }}
      />

      {/* ── Pay Dialog ─────────────────────────────────────────────────── */}
      <Portal>
        <Dialog visible={!!payDialog} onDismiss={() => setPayDialog(null)}>
          <Dialog.Title>{t('Process Payment')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 8, opacity: 0.7 }}>
              {t('Order #{number}', { number: payDialog?.order_number || payDialog?.id || '' })} · {t('Table {n}', { n: payDialog?.table_number ?? '' })}
            </Text>
            <Text variant="bodyMedium" style={{ marginBottom: 12, fontFamily: 'Poppins_700Bold' }}>
              {t('Balance Due')}: {format(payDialog?.balance_due ?? payDialog?.total ?? 0)}
            </Text>
            <TextInput label={t('Amount')} value={amount} onChangeText={setAmount}
              keyboardType="decimal-pad" mode="outlined" style={{ marginBottom: 12 }}
              autoFocus returnKeyType="done" onSubmitEditing={handlePayment} />
            {!payDialog?._is_offline_pending && (
              <MobileMoneyBox orderId={payDialog?.id} amount={amount} onMessage={setSnack}
                onPaid={() => { setPayDialog(null); setSnack('Mobile money payment received'); fetchOrders(true); }} />
            )}
            <LoyaltyPayBox order={payDialog} balanceDue={payDialog?.balance_due ?? payDialog?.total ?? 0} format={format}
              onMessage={setSnack} onCode={setLoyaltyCode} onUsePoints={(amt, code) => { setAmount(amt); setLoyaltyCode(code); setMethod('loyalty'); }} />
            {method === 'loyalty' && (
              <Text variant="bodySmall" style={{ marginBottom: 8, color: '#C2185B' }}>{t('Paying with loyalty points. Choose another method below to change.')}</Text>
            )}
            <Text variant="labelMedium" style={{ marginBottom: 6 }}>{t('Payment Method')}</Text>
            <SegmentedButtons value={method} onValueChange={setMethod}
              buttons={PAYMENT_METHODS.map((m) => ({ ...m, label: t(m.label) }))} style={{ marginBottom: 12 }} />
            {method !== 'cash' && (
              <TextInput label={t('Reference / Approval Code')} value={reference}
                onChangeText={setReference} mode="outlined" />
            )}
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setPayDialog(null)}>{t('Cancel')}</Button>
            <Button mode="contained" loading={paying} disabled={paying} onPress={handlePayment}>{t('Confirm')}</Button>
          </Dialog.Actions>
        </Dialog>

        {/* ── Payment Picker Dialog (multi-payment void) ─────────────────── */}
        <Dialog visible={paymentPickerVisible} onDismiss={() => setPaymentPickerVisible(false)}>
          <Dialog.Title>{t('Select Payment to Void')}</Dialog.Title>
          <Dialog.Content>
            {paymentPickerOrder?.payments?.map(p => (
              <List.Item
                key={p.id}
                title={`${METHOD_LABELS[p.payment_method] ? t(METHOD_LABELS[p.payment_method]) : (p.payment_method || '')} — ${format(p.amount)}`}
                onPress={() => {
                  setPaymentPickerVisible(false);
                  setVoidReason('');
                  setVoidDialog({ order: paymentPickerOrder, paymentId: p.id });
                }}
              />
            ))}
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setPaymentPickerVisible(false)}>{t('Cancel')}</Button>
          </Dialog.Actions>
        </Dialog>

        {/* ── Void Dialog ────────────────────────────────────────────────── */}
        <Dialog visible={!!voidDialog} onDismiss={() => setVoidDialog(null)}>
          <Dialog.Title>{t('Void Payment')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 12, opacity: 0.7 }}>
              {t('Order #{number}', { number: voidDialog?.order?.order_number || voidDialog?.order?.id || '' })}
            </Text>
            <TextInput label={t('Void Reason (required)')} value={voidReason}
              onChangeText={setVoidReason} mode="outlined" multiline numberOfLines={2} autoFocus />
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setVoidDialog(null)}>{t('Cancel')}</Button>
            <Button mode="contained" buttonColor="#E53935" loading={voiding} disabled={voiding || !voidReason.trim()} onPress={handleVoid}>{t('Void')}</Button>
          </Dialog.Actions>
        </Dialog>

        {/* ── Cancel Dialog ──────────────────────────────────────────────── */}
        <Dialog visible={!!cancelDialog} onDismiss={() => setCancelDialog(null)}>
          <Dialog.Title>{t('Cancel Order')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 12, opacity: 0.7 }}>
              {t('Order #{number}', { number: cancelDialog?.order_number || cancelDialog?.id || '' })} · {t('Table {n}', { n: cancelDialog?.table_number ?? '' })}
            </Text>
            <TextInput label={t('Reason')} value={cancelReason}
              onChangeText={(text) => { setCancelReason(text); setCancelError(''); }} mode="outlined" multiline numberOfLines={2} autoFocus />
            {!!cancelError && (
              <Text variant="bodySmall" style={{ color: theme.colors.error, marginTop: 4 }}>{t(cancelError)}</Text>
            )}
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setCancelDialog(null)}>{t('Back')}</Button>
            <Button mode="contained" buttonColor="#E53935" loading={cancelling} disabled={cancelling} onPress={handleCancel}>{t('Cancel Order')}</Button>
          </Dialog.Actions>
        </Dialog>

        {/* ── Transfer Table Dialog ──────────────────────────────────────── */}
        <Dialog visible={!!transferDialog} onDismiss={() => setTransferDialog(null)}>
          <Dialog.Title>{t('Transfer Table')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 12, opacity: 0.7 }}>
              {t('Move order #{number} from Table {table}', { number: transferDialog?.order_number || transferDialog?.id || '', table: transferDialog?.table_number ?? '' })}
            </Text>
            <Menu
              visible={tableMenuVisible}
              onDismiss={() => setTableMenuVisible(false)}
              anchor={
                <Button mode="outlined" onPress={() => setTableMenuVisible(true)}
                  icon="table-chair" style={{ marginBottom: 4 }}>
                  {targetTable ? t('Table {n}', { n: targetTable.table_number ?? targetTable.tbl_no ?? '' }) : t('Select available table')}
                </Button>
              }
            >
              {tables.length === 0 && <Menu.Item title={t('No available tables')} disabled />}
              {tables.map((tb) => (
                <Menu.Item key={tb.id} title={t('Table {n}', { n: tb.table_number ?? tb.tbl_no ?? '' })}
                  onPress={() => { setTargetTable(tb); setTableMenuVisible(false); }} />
              ))}
            </Menu>
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setTransferDialog(null)}>{t('Cancel')}</Button>
            <Button mode="contained" loading={transferring} disabled={!targetTable || transferring} onPress={handleTransfer}>{t('Transfer')}</Button>
          </Dialog.Actions>
        </Dialog>

        {/* ── Assign Rider Dialog ────────────────────────────────────────── */}
        <Dialog visible={!!assignDialog} onDismiss={() => setAssignDialog(null)}>
          <Dialog.Title>{t('Assign Delivery Rider')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 10, opacity: 0.7 }}>
              {t('Order #{number}', { number: assignDialog?.order_number || assignDialog?.id || '' })}
            </Text>

            {/* Auto-assign button */}
            <Button
              mode="contained"
              icon="auto-fix"
              loading={autoAssigning}
              disabled={autoAssigning || assigning}
              onPress={handleAutoAssign}
              style={{ marginBottom: 12, borderRadius: 8 }}
              buttonColor="#1565C0"
            >
              {t('Auto-Assign Best Available')}
            </Button>

            <Text variant="labelSmall" style={{ textAlign: 'center', color: '#9E9E9E', marginBottom: 8 }}>
              {t('— or choose manually —')}
            </Text>

            {riderOptions.length === 0 ? (
              <Text variant="bodyMedium" style={{ color: '#757575', marginVertical: 4 }}>
                {t('No available riders right now.')}
              </Text>
            ) : (
              <ScrollView style={{ maxHeight: 220 }}>
                <RadioButton.Group
                  onValueChange={(v) => setSelectedRider(Number(v))}
                  value={selectedRider ? String(selectedRider) : ''}
                >
                  {riderOptions.map((r) => (
                    <List.Item
                      key={r.id}
                      title={r.name}
                      description={
                        r.is_local
                          ? `${r.vehicle_display} · ${r.phone || t('No phone')}`
                          : `${r.vehicle_display} · ${r.restaurant}`
                      }
                      left={() => <RadioButton value={String(r.id)} />}
                      right={() =>
                        !r.is_local ? (
                          <Text style={{ fontSize: 10, color: '#1565C0', alignSelf: 'center', marginRight: 4 }}>
                            🌐 {t('Global')}
                          </Text>
                        ) : null
                      }
                      onPress={() => setSelectedRider(r.id)}
                      style={{ paddingLeft: 0 }}
                    />
                  ))}
                </RadioButton.Group>
              </ScrollView>
            )}
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setAssignDialog(null)}>{t('Cancel')}</Button>
            <Button
              mode="outlined"
              loading={assigning}
              disabled={assigning || autoAssigning || !selectedRider}
              onPress={handleAssignRider}
            >
              {t('Assign Selected')}
            </Button>
          </Dialog.Actions>
        </Dialog>
      </Portal>

      <Snackbar visible={!!snack} onDismiss={() => setSnack('')} duration={4000}>{t(snack)}</Snackbar>

      <FAB icon="refresh" style={styles.fab} size="small" onPress={() => fetchOrders(true)} />
    </View>
  );
}

const styles = StyleSheet.create({
  container:   { flex: 1 },
  center:      { flex: 1, justifyContent: 'center', alignItems: 'center', padding: 32 },
  filterBtns:  { margin: 12 },
  list:        { padding: 12, paddingBottom: 80 },
  card:        { marginBottom: 10, borderRadius: 10 },
  row:         { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 },
  meta:        { opacity: 0.65, marginBottom: 2 },
  fab:         { position: 'absolute', right: 16, bottom: 16, backgroundColor: '#2c3e50' },
});
