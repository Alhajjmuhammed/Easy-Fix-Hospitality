/**
 * "Print Day Summary" button (Reports screens). Shown only to people allowed to print it:
 * owners, managers, and cashiers / customer care the owner allowed in Roles & Permissions
 * (the server tells the app with user.can_print_day_summary, and checks again on every print).
 * Prints today's orders with the total, paid and unpaid where this phone prints receipts.
 */
import React, { useState } from 'react';
import { Alert, StyleSheet } from 'react-native';
import { Button } from 'react-native-paper';
import client from '../api/client';
import { useAuthStore } from '../store/useAuthStore';
import { useCurrency } from '../hooks/useCurrency';
import { useT } from '../i18n';
import { printDaySummary } from '../utils/printer';

export default function DaySummaryButton({ style }) {
  const t = useT();
  const user = useAuthStore((s) => s.user);
  const { symbol } = useCurrency();
  const [busy, setBusy] = useState(false);

  if (!user?.can_print_day_summary) return null;

  const onPress = async () => {
    if (busy) return;
    setBusy(true);
    try {
      let res;
      try {
        res = await client.get('/reports/day-summary/');
      } catch (err) {
        const msg = err?.response?.data?.error || (err?.response ? 'Could not print the day summary.'
          : 'No internet connection. The day summary needs the internet.');
        Alert.alert(t('Day summary'), t(msg));
        return;
      }
      // Printers have plain letters only: a symbol such as € prints as the currency code
      const sym = /^[\x20-\x7E]*$/.test(symbol || '') ? (symbol || '') : `${user.currency_code || ''} `;
      const printedBy = [user.first_name, user.last_name].filter(Boolean).join(' ') || user.username || '';
      try {
        const result = await printDaySummary({ summary: res.data, currencySymbol: sym, printedBy });
        if (result?.message) Alert.alert(t('Day summary'), t(result.message));
        else if (result && result.ok === false && !result.cancelled) Alert.alert(t('Day summary'), t('Could not print the day summary.'));
      } catch (_) {   // the printer / print window failed (the numbers were fetched fine)
        Alert.alert(t('Day summary'), t('Could not print the day summary.'));
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <Button mode="contained" icon="printer" onPress={onPress} loading={busy} disabled={busy}
            style={[styles.btn, style]} buttonColor="#2C3E50">
      {t('Print Day Summary')}
    </Button>
  );
}

const styles = StyleSheet.create({
  btn: { marginHorizontal: 16, marginTop: 12, borderRadius: 10 },
});
