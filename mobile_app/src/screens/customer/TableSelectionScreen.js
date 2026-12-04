import React, { useEffect, useState, useCallback, useRef } from 'react';
import { useCurrency } from '../../hooks/useCurrency';
import { FlatList, StyleSheet, View, Alert } from 'react-native';
import {
  Text,
  Card,
  Chip,
  ActivityIndicator,
  FAB,
  useTheme,
  Snackbar,
  Dialog,
  Button,
  Portal,
  Divider,
  List,
} from 'react-native-paper';
import NetInfo from '@react-native-community/netinfo';
import { resolveOnline } from '../../utils/network';
import { useFocusEffect } from '@react-navigation/native';
import { apiTables } from '../../api/tables';
import { getTables, saveTables, getUnsentOrderTableIds } from '../../database/operations';
import { useCartStore } from '../../store/useCartStore';
import { apiActiveOrdersForTable } from '../../api/orders';
import { useAuthStore } from '../../store/useAuthStore';
import { useT } from '../../i18n';
import UnsentQueueBar from '../../components/UnsentQueueBar';

export default function TableSelectionScreen({ navigation }) {
  const theme = useTheme();
  const t = useT();
  const { format } = useCurrency();
  const { setTable, clearCart, setExistingOrder } = useCartStore();
  const { setRestaurant, user, restaurantId } = useAuthStore();
  const isStaff = user?.role_name && user.role_name !== 'customer';
  const [tables, setTables] = useState([]);
  const [loading, setLoading] = useState(true);
  const [snack, setSnack] = useState('');
  const [occupiedTable, setOccupiedTable] = useState(null);
  const [showOccupiedDialog, setShowOccupiedDialog] = useState(false);
  const [activeOrders, setActiveOrders] = useState([]);
  const [showOrderPicker, setShowOrderPicker] = useState(false);
  const [loadingOrders, setLoadingOrders] = useState(false);

  const mountedRef = useRef(true);
  useEffect(() => { return () => { mountedRef.current = false; }; }, []);

  // Reloads when the selected restaurant changes (e.g. "Order Again" on another restaurant's
  // order while this screen is still in the stack) so its tables are never shown for the new one.
  // loadSeq drops a slower, older response that lands after a newer one.
  const loadSeq = useRef(0);
  // silent: a refresh when the screen is shown again or pulled down (no spinner, no notices)
  const loadTables = useCallback(async (silent = false) => {
    const seq = ++loadSeq.current;
    if (restaurantId === null || restaurantId === undefined) {
      // Restaurant being changed (Change Restaurant clears it) — nothing to load.
      if (mountedRef.current) setLoading(false);
      return;
    }
    if (!silent) setLoading(true);
    try {
      const net = await NetInfo.fetch();
      if (!mountedRef.current || seq !== loadSeq.current) return;
      if ((await resolveOnline(net))) {
        const data = await apiTables();
        if (!mountedRef.current || seq !== loadSeq.current) return;
        await saveTables(data);
        // a table held by an order saved on this phone (not sent yet) stays busy
        let held = new Set();
        try { held = await getUnsentOrderTableIds(); } catch { /* best-effort */ }
        if (!mountedRef.current || seq !== loadSeq.current) return;
        setTables(held.size ? data.map((tb) => (held.has(tb.id) ? { ...tb, is_available: false } : tb)) : data);
      } else {
        const local = await getTables();
        if (!mountedRef.current || seq !== loadSeq.current) return;
        setTables(local);
        if (!silent) setSnack('Offline – showing cached tables');
      }
    } catch {
      const local = await getTables();
      if (!mountedRef.current || seq !== loadSeq.current) return;
      setTables(local);
      if (!silent) setSnack('Could not refresh – showing cached data');
    } finally {
      if (mountedRef.current && seq === loadSeq.current) setLoading(false);
    }
  }, [restaurantId]);

  useEffect(() => {
    loadTables();
  }, [loadTables]);

  // The Order tab stays open in the background: refresh the tables every time it is shown
  // again, so a table paid / taken elsewhere is right (it used to keep the first list).
  const firstFocus = useRef(true);
  useFocusEffect(useCallback(() => {
    if (firstFocus.current) { firstFocus.current = false; return; }   // the load above covers the first show
    loadTables(true);
  }, [loadTables]));

  const [pulling, setPulling] = useState(false);
  const onPull = useCallback(async () => {
    setPulling(true);
    try { await loadTables(true); } finally { if (mountedRef.current) setPulling(false); }
  }, [loadTables]);

  const goToMenu = (table) => {
    const tNum = table.table_number ?? table.tbl_no ?? '?';
    setTable(table.id, `Table ${tNum}`, restaurantId);
    navigation.navigate('Menu', { tableId: table.id, tableName: `Table ${tNum}` });
  };

  const handleSelect = (table) => {
    if (!table.is_available) {
      setOccupiedTable(table);
      setShowOccupiedDialog(true);
      return;
    }
    goToMenu(table);
  };

  const handleNewOrder = () => {
    setShowOccupiedDialog(false);
    clearCart();
    goToMenu(occupiedTable);
  };

  const handleAddToExisting = async () => {
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    if (!(await resolveOnline(net))) {
      setSnack(t('Offline – cannot fetch active orders. Use "New Order" to continue offline.'));
      return;
    }
    setShowOccupiedDialog(false);
    setLoadingOrders(true);
    try {
      const orders = await apiActiveOrdersForTable(occupiedTable.id);
      if (!mountedRef.current) return;
      if (!orders || orders.length === 0) {
        setSnack(t('You have no active orders at Table {n}. Choose "New Order" to start one.', { n: occupiedTable.table_number ?? occupiedTable.tbl_no }));
        return;
      }
      setActiveOrders(orders);
      setShowOrderPicker(true);
    } catch {
      if (mountedRef.current) setSnack(t('Could not fetch orders. Please try again.'));
    } finally {
      if (mountedRef.current) setLoadingOrders(false);
    }
  };

  const handlePickOrder = (order) => {
    setShowOrderPicker(false);
    // Clear stale cart items before entering add-to-existing flow
    const tableName = `Table ${occupiedTable.table_number ?? occupiedTable.tbl_no}`;
    clearCart();
    setTable(occupiedTable.id, tableName, restaurantId);
    setExistingOrder(order.id);
    navigation.navigate('Menu', { tableId: occupiedTable.id, tableName });
  };

  if (loading) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" />
      </View>
    );
  }

  return (
    <View style={styles.container}>
      {/* Orders saved on this phone (no internet at the time) that are not sent yet */}
      <UnsentQueueBar />
      {/* Change restaurant banner — only shown for customers who scanned a QR code.
          CC/cashier staff have a fixed restaurant from user.get_owner() on the backend. */}
      {!isStaff && (
        <Button
          icon="swap-horizontal"
          mode="text"
          compact
          onPress={() => {
            // The cart holds this restaurant's products: they cannot be ordered elsewhere.
            const doChange = async () => {
              try {
                clearCart();
                await setRestaurant(null);
                navigation.replace('RestaurantSelector');
              } catch {
                setSnack(t('Could not change restaurant. Please try again.'));
              }
            };
            if (useCartStore.getState().items.length > 0) {
              Alert.alert(
                t('Change Restaurant'),
                t('Your cart will be emptied. Items from this restaurant cannot be ordered at another one.'),
                [
                  { text: t('Cancel'), style: 'cancel' },
                  { text: t('Empty cart'), style: 'destructive', onPress: doChange },
                ],
              );
            } else {
              doChange();
            }
          }}
          style={styles.changeRestaurantBtn}
          labelStyle={styles.changeRestaurantLabel}
        >
          {t('Change Restaurant')}
        </Button>
      )}

      <FlatList
        data={tables}
        keyExtractor={(item) => String(item.id)}
        numColumns={2}
        refreshing={pulling}
        onRefresh={onPull}
        contentContainerStyle={styles.list}
        renderItem={({ item }) => {
          const available = item.is_available;
          const cardBg  = available ? '#E8F5E9' : '#FFEBEE';
          const accent  = available ? '#2E7D32' : '#C62828';
          const chipBg  = available ? '#C8E6C9' : '#FFCDD2';
          return (
          <Card
            style={[styles.card, { backgroundColor: cardBg, borderColor: accent }]}
            onPress={() => handleSelect(item)}
          >
            <Card.Content style={styles.cardContent}>
              <Text variant="titleLarge" style={[styles.tableNum, { color: accent }]}>
                {item.table_number ?? item.tbl_no}
              </Text>
              <Chip
                mode="flat"
                style={[styles.chip, { backgroundColor: chipBg }]}
                textStyle={{ fontSize: 11, color: accent, fontFamily: 'Poppins_600SemiBold' }}
              >
                {available ? t('Available') : t('Occupied')}
              </Chip>
              {item.capacity ? (
                <Text variant="bodySmall" style={styles.capacity}>
                  {t('Seats {n}', { n: item.capacity })}
                </Text>
              ) : null}
            </Card.Content>
          </Card>
          );
        }}
      />

      <FAB icon="refresh" style={styles.fab} onPress={loadTables} />

      {/* Occupied table action dialog */}
      <Portal>
        <Dialog visible={showOccupiedDialog} onDismiss={() => setShowOccupiedDialog(false)}>
          <Dialog.Title>{t('Table Occupied')}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodyMedium" style={{ fontFamily: 'Poppins_400Regular' }}>
              {t('Table {n} is currently occupied. What would you like to do?', { n: occupiedTable?.table_number ?? occupiedTable?.tbl_no })}
            </Text>
          </Dialog.Content>
          <Dialog.Actions style={styles.dialogActions}>
            <Button onPress={() => setShowOccupiedDialog(false)}>{t('Cancel')}</Button>
            <Button loading={loadingOrders} onPress={handleAddToExisting}>{t('Add to Existing')}</Button>
            <Button mode="contained" onPress={handleNewOrder}>{t('New Order')}</Button>
          </Dialog.Actions>
        </Dialog>
      </Portal>

      {/* Order picker dialog — always shown when adding to existing (matches web) */}
      <Portal>
        <Dialog visible={showOrderPicker} onDismiss={() => setShowOrderPicker(false)}>
          <Dialog.Title>{t('Your Orders at Table {n}', { n: occupiedTable?.table_number ?? occupiedTable?.tbl_no })}</Dialog.Title>
          <Dialog.Content>
            <Text variant="bodySmall" style={{ marginBottom: 8, opacity: 0.7, fontFamily: 'Poppins_400Regular' }}>
              {t('Select the order you want to add items to:')}
            </Text>
            {activeOrders.map((order, idx) => (
              <View key={order.id}>
                {idx > 0 && <Divider style={{ marginVertical: 6 }} />}
                <List.Item
                  title={t('Order #{number}', { number: order.order_number || order.id })}
                  titleStyle={{ fontFamily: 'Poppins_600SemiBold' }}
                  description={() => (
                    <View style={{ marginTop: 4 }}>
                      <Text style={{ fontSize: 12, color: '#555', fontFamily: 'Poppins_400Regular' }}>
                        {(order.items || []).map((i) => `${i.product_name} ×${i.quantity}`).join(', ') || t('No items')}
                      </Text>
                      <Text style={{ fontSize: 12, color: '#888', marginTop: 2, fontFamily: 'Poppins_400Regular' }}>
                        {t('Total')}: {format(order.total_amount ?? 0)} · {order.status} · {order.payment_status}
                      </Text>
                    </View>
                  )}
                  left={(props) => <List.Icon {...props} icon="clipboard-list" />}
                  right={(props) => (
                    <Button {...props} compact mode="contained" onPress={() => handlePickOrder(order)}>
                      {t('Select')}
                    </Button>
                  )}
                />
              </View>
            ))}
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setShowOrderPicker(false)}>{t('Cancel')}</Button>
          </Dialog.Actions>
        </Dialog>
      </Portal>

      <Snackbar
        visible={!!snack}
        onDismiss={() => setSnack('')}
        duration={4500}
      >
        {t(snack)}
      </Snackbar>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  center: { flex: 1, justifyContent: 'center', alignItems: 'center' },
  changeRestaurantBtn:   { alignSelf: 'flex-end', marginRight: 8, marginTop: 4 },
  changeRestaurantLabel: { fontSize: 12, color: '#2c3e50', fontFamily: 'Poppins_600SemiBold' },
  list: { padding: 12 },
  card: {
    flex: 1,
    margin: 6,
    borderRadius: 12,
    borderWidth: 1,
  },
  cardContent: { alignItems: 'center', paddingVertical: 10 },
  tableNum: { fontFamily: 'Poppins_700Bold', marginBottom: 6 },
  chip: { marginBottom: 4 },
  capacity: { marginTop: 4, opacity: 0.7, fontFamily: 'Poppins_400Regular' },
  fab: { position: 'absolute', right: 16, bottom: 16 },
  dialogActions: { flexWrap: 'wrap', justifyContent: 'flex-end' },
});
