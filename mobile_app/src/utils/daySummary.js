/**
 * Day summary slip (Print Day Summary permission): the day's orders with the total, what was
 * paid and what is still unpaid. Same layout as the server's slip (orders/day_summary.py),
 * used for Bluetooth and for the phone's print window.
 */
import * as Print from 'expo-print';

const money = (v, sym = '') => {
  const n = parseFloat(v);
  return `${sym}${(isNaN(n) ? 0 : n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};

export function daySummaryLines(s, width = 32, currency = '', printedBy = '') {
  const pad = (l, r) => {
    const right = String(r);
    // A very large amount: shorten the words on the left so the line never wraps
    const left = String(l).slice(0, Math.max(0, width - right.length - 1));
    return left + ' '.repeat(Math.max(1, width - left.length - right.length)) + right;
  };
  const center = (t) => {
    const text = String(t).slice(0, width);
    const left = Math.floor((width - text.length) / 2);
    return ' '.repeat(Math.max(0, left)) + text;
  };
  const line = '-'.repeat(width);
  const [y, m, d] = String(s.date || '').split('-');
  const marks = { paid: 'PAID', partial: 'PART', unpaid: 'UNPAID' };
  const out = [center(String(s.restaurant_name || '').toUpperCase()), center('DAY SUMMARY'),
    center(d ? `${d}/${m}/${y}` : ''), line];
  (s.orders || []).forEach((r) => {
    const num = String(r.order_number || '').slice(-8);
    const place = String(r.table ?? '').slice(0, width > 40 ? 10 : 6);
    out.push(pad(`${r.time} #${num} ${place}`, marks[r.payment_status] || ''));
    out.push(pad(`  ${String(r.taken_by || '').slice(0, Math.max(4, width - 16))}`, money(r.total)));
    if (r.payment_status === 'partial') out.push(pad('  still owed:', money(r.balance)));
  });
  if (!(s.orders || []).length) out.push(center('No orders yet today.'));
  out.push(line, pad('Orders:', String(s.order_count || 0)),
    pad(`Paid ${s.paid_count || 0} / Part ${s.partial_count || 0} / Unpaid ${s.unpaid_count || 0}`, ''),
    line,
    pad('TOTAL SALES:', money(s.total, currency)),
    pad('PAID:', money(s.paid, currency)),
    pad('UNPAID:', money(s.unpaid, currency)));
  if ((s.by_method || []).length) {
    out.push(line);
    s.by_method.forEach((mth) => out.push(pad(`  ${mth.label}:`, money(mth.amount, currency))));
  }
  if (s.cancelled_count || s.staff_meal_count) {
    out.push(line);
    if (s.cancelled_count) out.push(pad('Cancelled (not counted):', String(s.cancelled_count)));
    if (s.staff_meal_count) out.push(pad(`Staff meals (${s.staff_meal_count}):`, money(s.staff_meal_value)));
  }
  const now = new Date();
  const two = (n) => String(n).padStart(2, '0');
  out.push(line, `Printed: ${two(now.getDate())}/${two(now.getMonth() + 1)}/${now.getFullYear()} ${two(now.getHours())}:${two(now.getMinutes())}`);
  if (printedBy) out.push(`By: ${printedBy}`);
  return out;
}

/** Phone print window (any printer the phone can reach). */
export async function printDaySummaryLocal({ summary, currencySymbol = '', printedBy = '' }) {
  const esc = (t) => String(t).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
  const text = daySummaryLines(summary, 42, currencySymbol, printedBy).map(esc).join('\n');
  const html = `<!DOCTYPE html><html><head><meta charset="utf-8"><style>
    body { margin: 0; padding: 8px; color: #000; background: #fff; }
    pre { font-family: 'Courier New', monospace; font-size: 12px; line-height: 1.35; margin: 0; white-space: pre; }
  </style></head><body><pre>${text}</pre></body></html>`;
  try {
    await Print.printAsync({ html, base64: false });
    return true;
  } catch (err) {
    if (err?.message?.includes('cancel') || err?.message?.includes('Cancel')) return false;
    throw err;
  }
}
