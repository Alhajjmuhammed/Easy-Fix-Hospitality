import React, { useEffect, useState, useRef, useMemo } from 'react';
import { View, ScrollView, StyleSheet } from 'react-native';
import {
  Text, Card, Button, TextInput, ActivityIndicator,
  Snackbar, Banner, useTheme, Divider,
} from 'react-native-paper';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import NetInfo from '@react-native-community/netinfo';
import { resolveOnline, onlineForAction } from '../../utils/network';
import { apiMenu } from '../../api/menu';
import { apiRecordWaste } from '../../api/waste';
import { getCategories } from '../../database/operations';
import { useT } from '../../i18n';

// ── Constants mirroring backend FoodWasteLog choices ───────────────────────
const WASTE_REASONS = [
  { value: 'customer_refused',    label: 'Customer Refused' },
  { value: 'customer_left',       label: 'Customer Left' },
  { value: 'wrong_order',         label: 'Wrong Order' },
  { value: 'quality_issue',       label: 'Quality Issue' },
  { value: 'kitchen_error',       label: 'Kitchen Error' },
  { value: 'overcooking',         label: 'Overcooked' },
  { value: 'undercooking',        label: 'Undercooked' },
  { value: 'contamination',       label: 'Contamination' },
  { value: 'equipment_failure',   label: 'Equipment Failure' },
  { value: 'ingredient_expired',  label: 'Expired Ingredients' },
  { value: 'staff_error',         label: 'Staff Error' },
  { value: 'customer_complaint',  label: 'Customer Complaint' },
  { value: 'other',               label: 'Other' },
];

const DISPOSAL_METHODS = [
  { value: 'waste_bin',          label: 'Waste Bin' },
  { value: 'staff_meal',         label: 'Staff Meal' },
  { value: 'compost',            label: 'Compost' },
  { value: 'donated',            label: 'Donated' },
  { value: 'returned_supplier',  label: 'Returned to Supplier' },
];

// ── Simple chip-style picker used for both reason and disposal ─────────────
function ChipPicker({ items, selected, onSelect }) {
  const t = useT();
  return (
    <View style={styles.chipGrid}>
      {items.map((item) => (
        <Button
          key={item.value}
          compact
          mode={selected === item.value ? 'contained' : 'outlined'}
          onPress={() => onSelect(item.value)}
          style={[styles.chip, selected === item.value && styles.chipSelected]}
          labelStyle={styles.chipLabel}
        >
          {t(item.label)}
        </Button>
      ))}
    </View>
  );
}

export default function CashierWasteScreen() {
  const theme = useTheme();
  const t = useT();

  const mountedRef = useRef(true);
  useEffect(() => { return () => { mountedRef.current = false; }; }, []);

  // Products loaded from menu API
  const [products,        setProducts]        = useState([]);
  const [loadingProducts, setLoadingProducts] = useState(true);
  const [productSearch,   setProductSearch]   = useState('');
  const [selectedProduct, setSelectedProduct] = useState(null);
  const [productMenuOpen, setProductMenuOpen] = useState(false);

  // Form fields
  const [quantity,        setQuantity]        = useState('1');
  const [wasteReason,     setWasteReason]     = useState('other');
  const [disposalMethod,  setDisposalMethod]  = useState('waste_bin');
  const [notes,           setNotes]           = useState('');

  // Submission state
  const [submitting, setSubmitting] = useState(false);
  const [snack,      setSnack]      = useState('');
  const [snackColor, setSnackColor] = useState('#323232');
  const [isOffline,  setIsOffline]  = useState(false);

  // ── Load products once ────────────────────────────────────────────────────
  useEffect(() => {
    (async () => {
      try {
        const net = await NetInfo.fetch();
        if (!mountedRef.current) return;
        if (!(await resolveOnline(net))) {
          setIsOffline(true);
          // Fall back to SQLite cached menu
          const cached = await getCategories();
          if (!mountedRef.current) return;
          const flat = [];
          cached.forEach((cat) => {
            (cat.subcategories || []).forEach((sub) => {
              (sub.products || []).forEach((p) => flat.push(p));
            });
            (cat.products || []).forEach((p) => flat.push(p));
          });
          setProducts(flat);
          return;
        }
        const data = await apiMenu();
        if (!mountedRef.current) return;
        const flat = [];
        const categories = data || [];
        categories.forEach((cat) => {
          (cat.subcategories || []).forEach((sub) => {
            (sub.products || []).forEach((p) => flat.push(p));
          });
          (cat.products || []).forEach((p) => flat.push(p));
        });
        setProducts(flat);
      } catch {
        // Network error — try SQLite cache
        try {
          const cached = await getCategories();
          if (!mountedRef.current) return;
          const flat = [];
          cached.forEach((cat) => {
            (cat.subcategories || []).forEach((sub) => {
              (sub.products || []).forEach((p) => flat.push(p));
            });
            (cat.products || []).forEach((p) => flat.push(p));
          });
          if (mountedRef.current) {
            setIsOffline(true);
            setProducts(flat);
          }
        } catch {
          if (mountedRef.current) {
            setSnack('Could not load menu');
            setSnackColor('#E53935');
          }
        }
      } finally {
        if (mountedRef.current) setLoadingProducts(false);
      }
    })();
  }, []);

  const filteredProducts = useMemo(
    () => products.filter((p) =>
      (p.name || '').toLowerCase().includes(productSearch.toLowerCase())
    ),
    [products, productSearch]
  );

  // ── Submit ─────────────────────────────────────────────────────────────────
  const handleSubmit = async () => {
    if (!selectedProduct) { setSnack('Please select a product'); setSnackColor('#E53935'); return; }
    const qty = parseInt(quantity, 10);
    if (!qty || qty <= 0) { setSnack('Enter a valid quantity'); setSnackColor('#E53935'); return; }
    const net = await NetInfo.fetch();
    if (!mountedRef.current) return;
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to submit waste record'); setSnackColor('#E53935'); return; }

    setSubmitting(true);
    try {
      await apiRecordWaste({
        product_id:      selectedProduct.id,
        quantity_wasted: qty,
        waste_reason:    wasteReason,
        disposal_method: disposalMethod,
        notes:           notes.trim(),
      });
      if (!mountedRef.current) return;
      setSnack('Waste record saved');
      setSnackColor('#2E7D32');
      // Reset form
      setSelectedProduct(null);
      setProductSearch('');
      setQuantity('1');
      setWasteReason('other');
      setDisposalMethod('waste_bin');
      setNotes('');
    } catch (err) {
      if (mountedRef.current) {
        setSnack(err.response?.data?.error || 'Could not save waste record');
        setSnackColor('#E53935');
      }
    } finally {
      if (mountedRef.current) setSubmitting(false);
    }
  };

  if (loadingProducts) {
    return <View style={styles.center}><ActivityIndicator size="large" /></View>;
  }

  return (
    <ScrollView style={styles.container} contentContainerStyle={styles.content} keyboardShouldPersistTaps="handled">
      <Banner
        visible={isOffline}
        icon="wifi-off"
        actions={[]}
        style={{ backgroundColor: '#FFF8E1', marginHorizontal: -12, marginTop: -12, marginBottom: 12 }}
      >
        {t('Offline – showing cached menu. Connect to internet to submit a waste record.')}
      </Banner>

      {/* ── Product Selector ─────────────────────────────────────────── */}
      <Card style={styles.card}>
        <Card.Title
          title={t('Product')}
          left={() => <MaterialCommunityIcons name="food" size={22} color={theme.colors.primary} />}
        />
        <Card.Content>
          <TextInput
            label={t('Search product…')}
            value={productSearch}
            onChangeText={(v) => { setProductSearch(v); setProductMenuOpen(true); setSelectedProduct(null); }}
            mode="outlined"
            left={<TextInput.Icon icon="magnify" />}
            style={{ marginBottom: 8 }}
            onFocus={() => setProductMenuOpen(true)}
          />
          {selectedProduct ? (
            <View style={styles.selectedRow}>
              <MaterialCommunityIcons name="check-circle" size={18} color="#2E7D32" />
              <Text variant="bodyMedium" style={{ marginLeft: 8, flex: 1, fontFamily: 'Poppins_600SemiBold' }}>
                {selectedProduct.name}
              </Text>
              <Button compact onPress={() => { setSelectedProduct(null); setProductSearch(''); }}>
                {t('Change')}
              </Button>
            </View>
          ) : productMenuOpen && filteredProducts.length > 0 ? (
            <View style={styles.productList}>
              {filteredProducts.slice(0, 8).map((p) => (
                <Button
                  key={p.id}
                  mode="text"
                  onPress={() => { setSelectedProduct(p); setProductSearch(p.name); setProductMenuOpen(false); }}
                  style={styles.productRow}
                  contentStyle={{ justifyContent: 'flex-start' }}
                >
                  {p.name}
                </Button>
              ))}
            </View>
          ) : null}
        </Card.Content>
      </Card>

      {/* ── Quantity ──────────────────────────────────────────────────── */}
      <Card style={styles.card}>
        <Card.Title
          title={t('Quantity Wasted')}
          left={() => <MaterialCommunityIcons name="counter" size={22} color={theme.colors.primary} />}
        />
        <Card.Content>
          <TextInput
            label={t('Quantity')}
            value={quantity}
            onChangeText={setQuantity}
            keyboardType="number-pad"
            mode="outlined"
          />
        </Card.Content>
      </Card>

      {/* ── Waste Reason ─────────────────────────────────────────────── */}
      <Card style={styles.card}>
        <Card.Title
          title={t('Waste Reason')}
          left={() => <MaterialCommunityIcons name="alert-circle-outline" size={22} color={theme.colors.primary} />}
        />
        <Card.Content>
          <ChipPicker items={WASTE_REASONS} selected={wasteReason} onSelect={setWasteReason} />
        </Card.Content>
      </Card>

      {/* ── Disposal Method ──────────────────────────────────────────── */}
      <Card style={styles.card}>
        <Card.Title
          title={t('Disposal Method')}
          left={() => <MaterialCommunityIcons name="trash-can-outline" size={22} color={theme.colors.primary} />}
        />
        <Card.Content>
          <ChipPicker items={DISPOSAL_METHODS} selected={disposalMethod} onSelect={setDisposalMethod} />
        </Card.Content>
      </Card>

      {/* ── Notes ─────────────────────────────────────────────────────── */}
      <Card style={styles.card}>
        <Card.Title
          title={t('Notes (optional)')}
          left={() => <MaterialCommunityIcons name="note-text-outline" size={22} color={theme.colors.primary} />}
        />
        <Card.Content>
          <TextInput
            label={t('Additional notes…')}
            value={notes}
            onChangeText={setNotes}
            mode="outlined"
            multiline
            numberOfLines={3}
          />
        </Card.Content>
      </Card>

      <Divider style={{ marginVertical: 8 }} />

      <Button
        mode="contained"
        icon="check"
        onPress={handleSubmit}
        loading={submitting}
        disabled={submitting || isOffline}
        style={styles.submitBtn}
        contentStyle={{ paddingVertical: 6 }}
      >
        {isOffline ? t('Connect to Submit') : t('Record Waste')}
      </Button>

      <Snackbar
        visible={!!snack}
        onDismiss={() => setSnack('')}
        duration={3000}
        style={{ backgroundColor: snackColor }}
      >
        {t(snack)}
      </Snackbar>
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container:   { flex: 1, backgroundColor: '#F5F5F5' },
  content:     { padding: 12, paddingBottom: 32 },
  center:      { flex: 1, justifyContent: 'center', alignItems: 'center' },
  card:        { marginBottom: 12, borderRadius: 10 },
  selectedRow: { flexDirection: 'row', alignItems: 'center', backgroundColor: '#E8F5E9', padding: 10, borderRadius: 8 },
  productList: { borderWidth: 1, borderColor: '#ddd', borderRadius: 8, overflow: 'hidden' },
  productRow:  { borderBottomWidth: StyleSheet.hairlineWidth, borderBottomColor: '#eee' },
  chipGrid:    { flexDirection: 'row', flexWrap: 'wrap', gap: 6 },
  chip:        { borderRadius: 20, marginBottom: 2 },
  chipSelected: {},
  chipLabel:   { fontSize: 11 },
  submitBtn:   { marginTop: 8, borderRadius: 10 },
});
