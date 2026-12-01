import React from 'react';
import { View, StyleSheet, ScrollView } from 'react-native';
import { Text, Button, Chip, useTheme } from 'react-native-paper';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { useCurrency } from '../../hooks/useCurrency';
import { useAuthStore } from '../../store/useAuthStore';
import { useCartStore } from '../../store/useCartStore';
import { useT } from '../../i18n';

export default function OrderConfirmationScreen({ route, navigation }) {
  const theme = useTheme();
  const t = useT();
  const { format } = useCurrency();
  const { setRestaurant, restaurantId } = useAuthStore();
  const { clearCart, setRemoteOrder } = useCartStore();
  const { order } = route.params || {};

  const isRemote = order?.order_type === 'delivery' || order?.order_type === 'pickup';

  const total = order?.total_amount ? format(order.total_amount) : format(0);

  const handleTrackOrder = () => {
    const orderId = order?.id;
    if (orderId) {
      navigation.replace('OrderTracking', { orderId });
    } else {
      goToOrdersTab();
    }
  };

  const handleOrderAgain = async () => {
    if (isRemote) {
      // Same rule as "Order Again" in My Orders: order again at the restaurant this
      // order belongs to, with the same order type. Unknown restaurant (older server):
      // let the customer choose it again.
      const rid = order?.restaurant_id ?? restaurantId;
      clearCart();
      if (rid === undefined || rid === null) {
        navigation.reset({ index: 0, routes: [{ name: 'RestaurantSelector' }] });
        return;
      }
      try { await setRestaurant(rid); } catch { /* ignore */ }
      setRemoteOrder(rid, order.order_type);
      navigation.reset({
        index: 1,
        routes: [
          { name: 'RestaurantSelector' },
          order.order_type === 'delivery'
            // Delivery always asks for a fresh address
            ? { name: 'DeliveryInfo', params: { restaurant: { id: rid }, orderType: 'delivery' } }
            : { name: 'Menu' },
        ],
      });
    } else {
      // Dine-in: go back to table selection to pick a table
      clearCart();
      navigation.reset({ index: 0, routes: [{ name: 'TableSelection' }] });
    }
  };

  // "View My Orders": customers, cashiers and managers have a My Orders tab; customer care
  // keeps its orders on the Dashboard ("My Recent Orders") and has no My Orders tab, so the
  // button did nothing for them. Go to whichever exists, and leave the order screens behind
  // so the Order tab starts fresh next time.
  const goToOrdersTab = () => {
    const tabs = navigation.getParent();
    const names = tabs?.getState?.()?.routeNames || [];
    const target = names.includes('MyOrders') ? 'MyOrders' : (names.includes('Dashboard') ? 'Dashboard' : null);
    if (!tabs || !target) return false;
    if (navigation.canGoBack?.()) navigation.popToTop();
    tabs.navigate(target);
    return true;
  };

  const handleViewOrders = () => {
    goToOrdersTab();
  };

  return (
    <ScrollView contentContainerStyle={styles.container}>
      {/* Success icon */}
      <MaterialCommunityIcons
        name="check-circle"
        size={96}
        color="#2e7d32"
        style={styles.icon}
      />

      <Text variant="headlineMedium" style={styles.heading}>
        {t('Order Confirmed!')}
      </Text>

      <Text variant="bodyMedium" style={styles.subtitle}>
        {t('Your order has been placed successfully')}
      </Text>

      {/* Order details card */}
      <View style={[styles.detailsCard, { backgroundColor: theme.colors.surface }]}>
        {order?.order_number && (
          <View style={styles.detailRow}>
            <Text variant="bodyMedium" style={styles.label}>{t('Order Number')}</Text>
            <Text variant="titleSmall" style={[styles.value, { fontFamily: 'Poppins_600SemiBold' }]}>
              #{order.order_number}
            </Text>
          </View>
        )}

        {order?.order_type === 'delivery' && order?.delivery_address ? (
          <View style={styles.detailRow}>
            <Text variant="bodyMedium" style={styles.label}>{t('Delivery to')}</Text>
            <Text
              variant="titleSmall"
              style={[styles.value, { fontFamily: 'Poppins_600SemiBold', flex: 1, textAlign: 'right' }]}
              numberOfLines={2}
            >
              {order.delivery_address}
            </Text>
          </View>
        ) : order?.order_type === 'pickup' ? (
          <View style={styles.detailRow}>
            <Text variant="bodyMedium" style={styles.label}>{t('Order Type')}</Text>
            <Text variant="titleSmall" style={[styles.value, { fontFamily: 'Poppins_600SemiBold' }]}>{t('Pickup')}</Text>
          </View>
        ) : order?.table_number && order.table_number !== 'N/A' ? (
          <View style={styles.detailRow}>
            <Text variant="bodyMedium" style={styles.label}>{t('Table')}</Text>
            <Text variant="titleSmall" style={[styles.value, { fontFamily: 'Poppins_600SemiBold' }]}>
              {t('Table {n}', { n: order.table_number })}
            </Text>
          </View>
        ) : null}

        <View style={styles.detailRow}>
          <Text variant="bodyMedium" style={styles.label}>{t('Total')}</Text>
          <Text variant="titleSmall" style={[styles.value, { color: theme.colors.primary, fontFamily: 'Poppins_700Bold' }]}>
            {total}
          </Text>
        </View>

        <View style={[styles.detailRow, { borderBottomWidth: 0 }]}>
          <Text variant="bodyMedium" style={styles.label}>{t('Status')}</Text>
          <Chip
            compact
            mode="flat"
            style={{ backgroundColor: '#FFF3CD' }}
            textStyle={{ color: '#856404', fontSize: 12 }}
          >
            {t('Pending')}
          </Chip>
        </View>
      </View>

      {/* Action buttons */}
      {isRemote && (
        <Button
          mode="contained"
          onPress={handleTrackOrder}
          style={styles.btn}
          contentStyle={styles.btnContent}
          icon="map-marker-path"
          buttonColor="#2e7d32"
        >
          {t('Track Order')}
        </Button>
      )}

      <Button
        mode="contained"
        onPress={handleViewOrders}
        style={styles.btn}
        contentStyle={styles.btnContent}
        icon="receipt"
      >
        {t('View My Orders')}
      </Button>

      <Button
        mode="outlined"
        onPress={handleOrderAgain}
        style={styles.btn}
        contentStyle={styles.btnContent}
        icon="silverware-fork-knife"
      >
        {isRemote ? t('Order Again') : t('New Order')}
      </Button>
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: {
    flexGrow: 1,
    justifyContent: 'center',
    alignItems: 'center',
    padding: 24,
    paddingBottom: 40,
  },
  icon:     { marginBottom: 16 },
  heading:  { fontFamily: 'Poppins_700Bold', textAlign: 'center', marginBottom: 8 },
  subtitle: { fontFamily: 'Poppins_400Regular', opacity: 0.7, textAlign: 'center', marginBottom: 24 },
  detailsCard: {
    width: '100%',
    borderRadius: 16,
    padding: 20,
    elevation: 2,
    marginBottom: 24,
  },
  detailRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    paddingVertical: 10,
    borderBottomWidth: 1,
    borderBottomColor: '#f0f0f0',
  },
  label: { opacity: 0.7, fontFamily: 'Poppins_400Regular' },
  value: { fontFamily: 'Poppins_600SemiBold' },
  btn:   { width: '100%', marginBottom: 12, borderRadius: 8 },
  btnContent: { paddingVertical: 6 },
});
