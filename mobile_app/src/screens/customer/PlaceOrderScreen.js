import React, { useState, useEffect, useRef } from 'react';
import { View, StyleSheet, ScrollView, Alert } from 'react-native';
import {
  Text,
  Button,
  TextInput,
  Snackbar,
  useTheme,
  Surface,
  Divider,
  Dialog,
  Portal,
  Checkbox,
  Chip,
} from 'react-native-paper';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { useCartStore } from '../../store/useCartStore';
import { useAuthStore } from '../../store/useAuthStore';
import { useSyncStore } from '../../store/useSyncStore';
import { apiPlaceOrder, apiAddItemsToOrder, apiStaffMealStaff } from '../../api/orders';
import { usePrinterStore } from '../../store/usePrinterStore';
import { printOrderTicket } from '../../utils/printer';
import { saveOfflineOrder, cacheOrders, markOfflineOrderLocallyPrinted, updateTableAvailability } from '../../database/operations';
import { isOnline, isNetworkError } from '../../utils/network';
import { useCurrency } from '../../hooks/useCurrency';
import { checkoutTotals } from '../../utils/checkoutTotals';
import { useT } from '../../i18n';

export default function PlaceOrderScreen({ navigation }) {
  const theme = useTheme();
  const t = useT();
  const { items, tableId, tableName, clearCart, getSubtotal, existingOrderId, orderType, deliveryAddress, deliveryPhone, deliveryLat, deliveryLng } = useCartStore();
  const { user, restaurantId } = useAuthStore();
  const { refreshPendingCount } = useSyncStore();
  const localKotBot = usePrinterStore((s) => s.localKotBot);
  const { format } = useCurrency();

  const [notes, setNotes] = useState('');
  const [loading, setLoading] = useState(false);
  const [snack, setSnack] = useState('');
  const [conflictDialog, setConflictDialog] = useState(null);
  const navTimer = useRef(null);
  useEffect(() => () => { if (navTimer.current) clearTimeout(navTimer.current); }, []);
  const mountedRef = useRef(true);
  useEffect(() => { return () => { mountedRef.current = false; }; }, []);
  // One id per checkout: if a request times out after the server saved the order,
  // retrying with the same id returns that order instead of creating a duplicate.
  // The same id is used for adding items (client_id) and for the offline-queue copy,
  // so an online attempt that really went through is never applied twice at sync.
  const checkoutIdRef = useRef(`chk-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`);

  const subtotal = getSubtotal();
  const isAddingToExisting = !!existingOrderId;

  // ── Staff meal (owner/manager, or cashier/customer care with the permission) ──
  // Food for the restaurant's own staff: prepared and taken from stock as usual, never paid,
  // not a sale. Only for a new order (not when adding items to an existing one).
  const canStaffMeal = !!user?.can_staff_meal && !isAddingToExisting;
  const [isStaffMeal, setIsStaffMeal] = useState(false);
  const [staffList, setStaffList] = useState([]);
  const [staffPick, setStaffPick] = useState(null);       // staff id, 'other' or null
  const [staffName, setStaffName] = useState('');
  const [staffRole, setStaffRole] = useState('');
  const [approvedBy, setApprovedBy] = useState('');
  useEffect(() => {
    if (!canStaffMeal) return undefined;
    let alive = true;
    const key = `staff_meal_staff_${restaurantId || 'own'}`;
    (async () => {
      try {
        const list = await apiStaffMealStaff();
        if (!alive) return;
        setStaffList(list);
        AsyncStorage.setItem(key, JSON.stringify(list)).catch(() => {});
      } catch (_) {
        // Offline: the list saved last time
        try {
          const saved = JSON.parse((await AsyncStorage.getItem(key)) || '[]');
          if (alive && Array.isArray(saved)) setStaffList(saved);
        } catch (__) {}
      }
    })();
    return () => { alive = false; };
  }, [canStaffMeal, restaurantId]);
  const staffMealActive = canStaffMeal && isStaffMeal;
  const pickedStaff = staffList.find((s) => s.id === staffPick) || null;
  const staffMealData = staffMealActive ? {
    staff_id: staffPick === 'other' ? null : staffPick,
    // the name is always sent: kept if this person leaves the list before an offline sync
    staff_name: staffPick === 'other' ? staffName.trim() : (pickedStaff?.name || ''),
    staff_role: staffRole.trim(),
    approved_by: approvedBy.trim(),
  } : null;
  // Same formula as CartScreen and the server. Adding items to an existing order never
  // charges a new delivery fee (the fee was fixed when that order was placed).
  const {
    fee: deliveryFee, total: cartTotal, rate: taxRate, isDelivery,
  } = checkoutTotals(subtotal, user, isAddingToExisting ? 'dine-in' : orderType);
  const deliveryFeeTaxed = !!(user?.delivery_fee_taxable && deliveryFee > 0);
  // A staff meal is worth its menu price only: no tax, no delivery fee
  const shownTotal = staffMealActive ? subtotal : cartTotal;

  const handleConfirmOrder = async () => {
    // Station-aware ticket helper — prints one ticket per station (KOT/BOT/etc.),
    // fire-and-forget. Items with no station default to 'kitchen'.
    // alwaysFire=true bypasses the localKotBot guard (used for offline orders —
    // kitchen/bar always needs tickets regardless of the user's online preference)
    // Resolves true only when every station ticket really printed.
    const fireTickets = (order, alwaysFire = false) => {
      if (!localKotBot && !alwaysFire) return Promise.resolve(false);
      const rName = user?.restaurant_name || '';
      const userFullName = [user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username || '';
      const orderedBy = order.ordered_by_name || userFullName;
      const allItems = order.items || order.order_items || [];
      // Default null/empty station to 'kitchen' so items always appear on a ticket
      const stations = [...new Set(allItems.map(i => i.station || 'kitchen'))];
      // One ticket per station (KOT / BOT / Buffet / Service); a staff meal also gets one
      // combined slip with every item and no prices (station = null)
      const jobs = order.is_staff_meal ? [...stations, null] : stations;
      return Promise.all(jobs.map((s) => printOrderTicket(order, rName, s, orderedBy)
        .then((ok) => ok !== false)
        .catch(() => false)))
        .then((results) => results.length > 0 && results.every(Boolean));
    };

    // Online + phone prints tickets: the server skipped the Print Client, so a failed
    // phone print must not go unnoticed (the order itself is saved and on the kitchen screen).
    const warnTicketsNotPrinted = (printed) => {
      if (!printed && localKotBot) {
        Alert.alert(
          t('Printer not reachable'),
          t('Kitchen/bar tickets did not print. The order is saved and shows on the kitchen screen. Check the Bluetooth printer, then print the ticket again from the station screen.'),
        );
      }
    };

    if (!items.length) return;
    if (staffMealActive && !(staffMealData.staff_id || staffMealData.staff_name)) {
      setSnack(t('Choose a staff member or enter the full name.'));
      return;
    }
    setLoading(true);
    const clientId = checkoutIdRef.current;
    try {
      const online = await isOnline();
      const isRemote = orderType === 'delivery' || orderType === 'pickup';
      const orderData = {
        ...(isRemote ? {} : { table_id: tableId }),
        items: items.map((i) => ({
          product_id: i.product.id,
          quantity: i.quantity,
          price: parseFloat(i.product.current_price),
        })),
        special_instructions: notes.trim(),
        restaurant_id: restaurantId,
        order_type: orderType || 'dine-in',
        delivery_address: deliveryAddress || '',
        delivery_phone: deliveryPhone || '',
        delivery_lat: deliveryLat != null ? parseFloat(Number(deliveryLat).toFixed(7)) : null,
        delivery_lng: deliveryLng != null ? parseFloat(Number(deliveryLng).toFixed(7)) : null,
        ...(staffMealData ? { staff_meal: staffMealData } : {}),
      };

      // Save on this phone; synced later with the same id as any online attempt.
      const queueOffline = async (afterNetworkError = false) => {
        const offlineId = await saveOfflineOrder({
          ...orderData,
          offline_id: clientId,
          user_id: user?.id,
          total_amount: shownTotal,
          tax_rate: staffMealActive ? 0 : taxRate,
          delivery_fee: staffMealActive ? 0 : deliveryFee,
          delivery_fee_taxed: staffMealActive ? false : deliveryFeeTaxed,
          // Set once the local ticket really printed (below): the sync endpoint then
          // skips its own print. If it did not print, the server prints it at sync.
          local_print_fired: false,
          // Link to the existing server order so the sync endpoint appends items
          // instead of creating a duplicate standalone order.
          ...(isAddingToExisting ? { existing_order_id: existingOrderId } : {}),
        });
        await refreshPendingCount();
        // Mark the table busy on this phone now (the server does it when the order syncs):
        // the table list used to show it free until then. Not for a staff meal (never holds a
        // table) or items added to an order that already holds it.
        if (!isRemote && tableId && !staffMealActive && !isAddingToExisting) {
          updateTableAvailability(tableId, false).catch(() => {});
        }

        // Print draft ticket from cart data (new items only).
        // Station is included so tickets split by station (KOT/BOT) exactly
        // like online orders. Always fired offline: the kitchen needs the ticket now.
        const draftOrder = {
          order_number: isAddingToExisting ? 'ADD-ITEMS' : 'OFFLINE',
          table_number: tableName,
          created_at:   new Date().toISOString(),
          items:        items.map((i) => ({
            product_name:  i.product.name,
            quantity:      i.quantity,
            special_notes: i.special_notes || '',
            station:       i.product.station || 'kitchen',
          })),
          special_instructions: notes.trim(),
          is_staff_meal: !!staffMealData,
          staff_meal: staffMealData,
        };
        fireTickets(draftOrder, true).then((printed) => {
          if (printed) markOfflineOrderLocallyPrinted(offlineId).catch(() => {});
        });

        clearCart();
        if (isAddingToExisting) {
          setSnack(afterNetworkError
            ? t('Connection lost – items saved on this phone and will be added when online')
            : t('Items saved – will be added to order when online'));
          navTimer.current = setTimeout(() => navigation.goBack(), 1500);
        } else {
          setSnack(afterNetworkError
            ? t('Connection lost – order saved on this phone and will sync automatically')
            : t('Order saved – will sync when online'));
          navTimer.current = setTimeout(() => {
            const resetTarget = (orderType === 'delivery' || orderType === 'pickup')
              ? 'RestaurantSelector'
              : 'TableSelection';
            navigation.reset({ index: 0, routes: [{ name: resetTarget }] });
          }, 1500);
        }
      };

      if (online) {
        try {
          if (isAddingToExisting) {
            // Add items to existing order
            const result = await apiAddItemsToOrder(existingOrderId, {
              items: orderData.items,
              special_instructions: orderData.special_instructions,
              client_id: clientId,
            }, localKotBot);
            // Cache immediately so the updated order is available offline
            cacheOrders([result.order]).catch(() => {});
            // Print ticket for ONLY the newly added items (not the full order)
            const newItemsOrder = {
              ...result.order,
              items: items.map((i) => ({
                product_name: i.product.name,
                quantity: i.quantity,
                special_notes: i.special_notes || '',
                station: i.product.station || 'kitchen',
              })),
            };
            clearCart();
            fireTickets(newItemsOrder).then(warnTicketsNotPrinted);
            navigation.replace('OrderConfirmation', { order: result.order });
          } else {
            const result = await apiPlaceOrder({ ...orderData, offline_id: clientId }, localKotBot);
            // Cache immediately so the order is available offline
            cacheOrders([result.order]).catch(() => {});
            clearCart();
            fireTickets(result.order).then(warnTicketsNotPrinted);
            navigation.replace('OrderConfirmation', { order: result.order });
          }
        } catch (err) {
          if (!mountedRef.current) return;
          if (isNetworkError(err)) {
            // Request dropped (no internet behind the Wi-Fi, timeout...). It may or may not
            // have reached the server: queue it with the SAME id, the server de-duplicates.
            await queueOffline(true);
            return;
          }
          if (err.response?.status === 409) {
            const { price_changes, unavailable_items } = err.response.data;
            if (unavailable_items?.length) {
              setSnack(
                t('Some items are no longer available: {items}', { items: unavailable_items.map(i => i.name || i).join(', ') })
              );
            }
            if (price_changes?.length) {
              setConflictDialog(price_changes);
            } else if (!unavailable_items?.length) {
              setSnack(err.response.data?.error || err.response.data?.detail || t('Order failed. Please try again.'));
            }
          } else {
            const friendlyMsg = err.response?.data?.error
              || err.response?.data?.detail
              || err.response?.data?.message
              || t('Please check your order and try again.');
            setSnack(friendlyMsg);
          }
        }
      } else {
        await queueOffline(false);
      }
    } catch (err) {
      if (mountedRef.current) setSnack(err.message || t('Something went wrong.'));
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  };

  const acceptPriceChanges = () => {
    // User accepts updated prices → update cart store prices, then retry
    const changes = conflictDialog;
    setConflictDialog(null);
    // Update prices in cart
    const { updateItemPrice } = useCartStore.getState();
    if (updateItemPrice) {
      changes.forEach(({ product_id, new_price }) => updateItemPrice(product_id, new_price));
    }
    setSnack(t('Prices updated – tap Confirm Order again to proceed.'));
  };

  return (
    <View style={styles.container}>
      {/* Table reminder chip */}
      <Surface style={styles.infoBanner} elevation={0}>
        <MaterialCommunityIcons name="information" size={16} color="#2c3e50" style={{ marginRight: 6 }} />
        <Text variant="bodySmall" style={styles.infoBannerText}>
          {isAddingToExisting
            ? t('{table} • Adding items to existing order', { table: tableName || t('Unknown table') })
            : orderType === 'delivery'
              ? t('Delivery to: {address}', { address: deliveryAddress || t('your address') })
              : orderType === 'pickup'
                ? t('Pickup order • Please review before confirming')
                : t('{table} • Please review your order before confirming', { table: tableName || t('Unknown table') })}
        </Text>
      </Surface>

      <ScrollView contentContainerStyle={styles.scroll} keyboardShouldPersistTaps="handled">
        {/* Special instructions — matches web's textarea */}
        <Text variant="titleSmall" style={styles.sectionTitle}>
          {t('Special Instructions (optional)')}
        </Text>
        <TextInput
          label={t('e.g. no onions, extra spicy…')}
          value={notes}
          onChangeText={setNotes}
          mode="outlined"
          multiline
          numberOfLines={3}
          style={styles.notesInput}
        />

        {canStaffMeal && (
          <Surface style={styles.staffMealCard} elevation={1}>
            <Checkbox.Item
              label={t('Staff meal (not paid, not a sale)')}
              status={isStaffMeal ? 'checked' : 'unchecked'}
              onPress={() => setIsStaffMeal((v) => !v)}
              position="leading"
              labelStyle={{ fontFamily: 'Poppins_600SemiBold', textAlign: 'left' }}
            />
            {isStaffMeal && (
              <View style={{ paddingHorizontal: 12, paddingBottom: 12 }}>
                <Text variant="bodySmall" style={{ marginBottom: 6, opacity: 0.7 }}>{t('Staff member')}</Text>
                <View style={styles.chipWrap}>
                  {staffList.map((s) => (
                    <Chip key={s.id} selected={staffPick === s.id} onPress={() => setStaffPick(s.id)} style={styles.staffChip}>
                      {s.role ? `${s.name} (${s.role})` : s.name}
                    </Chip>
                  ))}
                  <Chip icon="account-plus" selected={staffPick === 'other'} onPress={() => setStaffPick('other')} style={styles.staffChip}>
                    {t('Not in the list')}
                  </Chip>
                </View>
                {staffPick === 'other' && (
                  <TextInput label={t('Full name')} value={staffName} onChangeText={setStaffName}
                             mode="outlined" dense maxLength={150} style={{ marginTop: 8 }} />
                )}
                <TextInput label={t('Role (optional)')} value={staffRole} onChangeText={setStaffRole}
                           mode="outlined" dense maxLength={60} style={{ marginTop: 8 }} />
                <TextInput label={t('Approved by (optional)')} value={approvedBy} onChangeText={setApprovedBy}
                           mode="outlined" dense maxLength={150} style={{ marginTop: 8 }} />
                <Text variant="bodySmall" style={{ marginTop: 8, opacity: 0.7 }}>
                  {t('The food is prepared and stock goes down as usual. Nothing is charged, it is not counted in sales, and a staff meal slip without prices is printed.')}
                </Text>
              </View>
            )}
          </Surface>
        )}

        {/* Order summary — read-only, matches web's order summary table */}
        <Text variant="titleSmall" style={styles.sectionTitle}>
          {t('Order Summary')}
        </Text>
        <Surface style={styles.summaryCard} elevation={1}>
          {items.map((item, idx) => (
            <View key={item.product.id}>
              <View style={styles.summaryRow}>
                <Text variant="bodyMedium" style={[styles.summaryName, { fontFamily: 'Poppins_600SemiBold' }]}>
                  {item.product.name}
                </Text>
                <Text variant="bodyMedium">
                  {item.quantity} × {format(item.product.current_price)}
                </Text>
                <Text variant="bodyMedium" style={{ color: theme.colors.primary, minWidth: 64, textAlign: 'right' }}>
                  {format(parseFloat(item.product.current_price) * item.quantity)}
                </Text>
              </View>
              {idx < items.length - 1 && <Divider />}
            </View>
          ))}
          <Divider style={{ marginVertical: 8 }} />
          {isDelivery && !staffMealActive && (
            <View style={styles.summaryRow}>
              <Text variant="bodyMedium" style={[styles.summaryName, { fontFamily: 'Poppins_400Regular' }]}>
                {t('Delivery fee')}
              </Text>
              <Text variant="bodyMedium" style={{ color: deliveryFee > 0 ? undefined : '#2e7d32' }}>
                {deliveryFee > 0 ? format(deliveryFee) : t('Free')}
              </Text>
            </View>
          )}
          <View style={[styles.summaryRow, styles.totalRow]}>
            <Text variant="titleMedium" style={{ fontFamily: 'Poppins_700Bold', flex: 1 }}>
              {staffMealActive ? t('Staff meal value') : t('Total')}
            </Text>
            <Text
              variant="titleMedium"
              style={{ fontFamily: 'Poppins_700Bold', color: theme.colors.primary }}
            >
              {format(shownTotal)}
            </Text>
          </View>
        </Surface>
      </ScrollView>

      {/* Bottom action buttons — matches web's "Back to Cart" + "Confirm Order" */}
      <Surface style={styles.footer} elevation={4}>
        <View style={styles.btnRow}>
          <Button
            mode="outlined"
            onPress={() => navigation.goBack()}
            style={styles.backBtn}
            icon="arrow-left"
            disabled={loading}
          >
            {t('Back to Cart')}
          </Button>
          <Button
            mode="contained"
            onPress={handleConfirmOrder}
            loading={loading}
            disabled={loading}
            style={styles.confirmBtn}
            contentStyle={styles.confirmBtnContent}
            icon="check-circle"
          >
            {isAddingToExisting ? t('Add to Order') : t('Confirm Order')}
          </Button>
        </View>
      </Surface>

      {/* Price change conflict dialog */}
      <Portal>
        <Dialog visible={!!conflictDialog} onDismiss={() => setConflictDialog(null)}>
          <Dialog.Title>{t('Prices Have Changed')}</Dialog.Title>
          <Dialog.Content>
            {conflictDialog?.map((c) => (
              <Text key={c.product_id} variant="bodyMedium" style={{ fontFamily: 'Poppins_400Regular' }}>
                {c.name}: {format(c.old_price)} → {format(c.new_price)}
              </Text>
            ))}
            <Text variant="bodySmall" style={{ marginTop: 8, fontFamily: 'Poppins_400Regular' }}>
              {t('Accept updated prices to continue.')}
            </Text>
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setConflictDialog(null)}>{t('Cancel')}</Button>
            <Button onPress={acceptPriceChanges}>{t('Accept')}</Button>
          </Dialog.Actions>
        </Dialog>
      </Portal>

      <Snackbar visible={!!snack} onDismiss={() => setSnack('')} duration={3000}>
        {snack}
      </Snackbar>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  infoBanner: {
    flexDirection: 'row',
    alignItems: 'center',
    backgroundColor: '#e3f2fd',
    paddingHorizontal: 16,
    paddingVertical: 10,
  },
  infoBannerText: { flex: 1, color: '#2c3e50', fontFamily: 'Poppins_400Regular' },
  scroll: { padding: 16, paddingBottom: 8 },
  sectionTitle: { fontFamily: 'Poppins_700Bold', marginBottom: 8, marginTop: 8 },
  notesInput: { marginBottom: 16 },
  summaryCard: { borderRadius: 8, overflow: 'hidden', marginBottom: 16 },
  staffMealCard: { borderRadius: 12, marginTop: 12, marginBottom: 4, backgroundColor: '#FFF8E1' },
  chipWrap: { flexDirection: 'row', flexWrap: 'wrap' },
  staffChip: { marginRight: 6, marginBottom: 6 },
  summaryRow: {
    flexDirection: 'row',
    alignItems: 'center',
    padding: 10,
    gap: 8,
  },
  summaryName: { flex: 1 },
  totalRow: { paddingHorizontal: 10, paddingBottom: 10 },
  footer: {
    padding: 16,
    borderTopLeftRadius: 16,
    borderTopRightRadius: 16,
  },
  btnRow: { flexDirection: 'row', gap: 10 },
  backBtn: { flex: 1 },
  confirmBtn: { flex: 2, borderRadius: 8 },
  confirmBtnContent: { paddingVertical: 6 },
});
