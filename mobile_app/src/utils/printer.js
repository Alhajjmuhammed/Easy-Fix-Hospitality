/**
 * printer.js — Universal Print Engine
 * =====================================
 * Supports ALL printing scenarios with automatic smart fallback.
 *
 *  Mode 'auto'      → BT Classic SPP → Network → System dialog
 *  Mode 'bluetooth' → BT Classic SPP → (fail) returns false, NO system dialog
 *  Mode 'network'   → Server/Print Client → (fail) System dialog
 *  Mode 'system'    → Native OS print dialog (any paired printer, always works)
 *
 * Bluetooth Classic SPP (silent auto-print, no dialog):
 *   - Requires: npx expo prebuild  (bare workflow, NOT Expo Go)
 *   - Works with: any thermal POS printer paired via Android Bluetooth settings
 *   - iOS: BT Classic blocked by Apple → auto-falls back to system dialog
 *
 * System dialog:
 *   - Works everywhere: Expo Go, custom builds, Android, iOS
 *   - User selects any paired BT/WiFi/USB printer from the OS list
 *   - No driver needed — just pair the printer in device Settings
 *
 * Network:
 *   - Sends job to Django server → Print Client picks up → prints on Windows PC
 *   - Requires WiFi + Print Client running on a Windows machine
 */

import { Platform, PermissionsAndroid } from 'react-native';
import client from '../api/client';
import { printReceiptLocal, printTicketLocal } from './printReceipt';
import { daySummaryLines, printDaySummaryLocal } from './daySummary';
import { usePrinterStore, settingsReadyPromise } from '../store/usePrinterStore';
import { useAuthStore } from '../store/useAuthStore';

// ─── BT Classic SPP helpers ──────────────────────────────────────────────────

// Module-level cache: undefined = not tried yet, null = unavailable, object = loaded
let _btModuleCache;

/**
 * Safely load react-native-bluetooth-escpos-printer.
 * In Expo Go the native modules are null — the library throws TypeError on init.
 * We cache the result so require() is only attempted ONCE; all subsequent calls
 * return the cached value instantly without triggering another throw.
 */
function loadBtEscPos() {
  if (_btModuleCache !== undefined) return _btModuleCache;
  try {
    const mod = require('@brooons/react-native-bluetooth-escpos-printer');
    // Guard: verify native modules actually loaded (not null stubs from Expo Go)
    if (!mod || !mod.BluetoothManager || !mod.BluetoothEscposPrinter) {
      _btModuleCache = null;
      return null;
    }
    _btModuleCache = mod;
    return mod;
  } catch (_) {
    // Expected in Expo Go — silently falls back to system dialog
    _btModuleCache = null;
    return null;
  }
}

/**
 * Check whether BT Classic printing is available on this device/build.
 */
export function isBtClassicAvailable() {
  const mod = loadBtEscPos();
  if (!mod) return false;
  try {
    return typeof mod.BluetoothManager?.scanDevices === 'function';
  } catch (_) {
    return false;
  }
}

/**
 * Request Bluetooth runtime permissions required on Android 12+ (API 31+).
 * On older Android, requests ACCESS_FINE_LOCATION which is needed for BT scanning.
 * On iOS, permissions are declared in Info.plist — no runtime request needed.
 * Returns true if permissions are granted, false otherwise.
 */
async function requestBluetoothPermissions() {
  if (Platform.OS !== 'android') return true;

  try {
    if (Platform.Version >= 31) {
      // Android 12+ — BLUETOOTH_SCAN and BLUETOOTH_CONNECT are runtime permissions
      const results = await PermissionsAndroid.requestMultiple([
        'android.permission.BLUETOOTH_SCAN',
        'android.permission.BLUETOOTH_CONNECT',
      ]);
      const scanGranted    = results['android.permission.BLUETOOTH_SCAN']    === PermissionsAndroid.RESULTS.GRANTED;
      const connectGranted = results['android.permission.BLUETOOTH_CONNECT'] === PermissionsAndroid.RESULTS.GRANTED;
      return scanGranted && connectGranted;
    } else {
      // Android 6–11 — location permission required for BT discovery
      const result = await PermissionsAndroid.request(
        PermissionsAndroid.PERMISSIONS.ACCESS_FINE_LOCATION,
      );
      return result === PermissionsAndroid.RESULTS.GRANTED;
    }
  } catch (_) {
    return false;
  }
}

// Messages thrown to the screens (translated there with t()).
export const BT_MSG_OFF    = 'Bluetooth is off. Turn on Bluetooth and try again.';
export const BT_MSG_NO_CONNECT = 'Could not connect to the printer. Make sure it is switched on, has paper and is close to the phone.';
export const BT_MSG_DENIED = 'Bluetooth permission denied. Allow Nearby Devices in phone Settings → Apps → Easy Fix → Permissions.';

// ─── Text the printer can print ───────────────────────────────────────────────
// Thermal printers reliably print plain ASCII only. A box-drawing line ('─'), accents or
// curly quotes come out as garbage on many printers (80 mm ones printed "-ñ-ñ-ñ").
export function printableText(text) {
  return String(text ?? '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')               // e-acute -> e
    .replace(/[\u2018\u2019]/g, "'").replace(/[\u201C\u201D]/g, '"')
    .replace(/[\u2010-\u2015\u2212\u2500-\u257F]/g, '-')             // dashes and box lines -> -
    .replace(/\u2026/g, '.')                                 // one letter for one: lines keep their width
    .replace(/[\u00a0\u2007\u2009\u202f]/g, ' ')                      // phone time "3:45 PM" uses a special space
    .replace(/[^\x20-\x7E\n\r\t]/g, '?');                           // anything else the printer lacks
}

/**
 * Print one line. { bold } = real bold (same letter size, so lines keep their width).
 * { big } = double width and height: only half as many letters fit, so text longer than
 * that is printed bold instead (a big line that does not fit breaks in the middle).
 * (The library's `fonttype: 1` is the printer's SMALL font, not bold: it was used for
 * "bold" and made big lines wrap and right columns miss the edge.)
 */
function makeSay(P, width) {
  const setBold = async (on) => { try { await P.setBlob(on ? 1 : 0); } catch (_) { /* optional */ } };
  return async (text, o = {}) => {
    const t = printableText(text);
    const big = !!o.big && t.replace(/[\n\r]/g, '').length <= Math.floor(width / 2);
    const bold = !!o.bold || (!!o.big && !big);
    if (bold) await setBold(true);
    try {
      await P.printText(t, big ? { widthtimes: 1, heigthtimes: 1 } : {});
    } finally {
      if (bold) await setBold(false);
    }
  };
}

/** A currency symbol the printer can print: plain ones as they are, others as the code. */
function asciiCurrency(symbol) {
  const sym = symbol || '';
  if (/^[\x20-\x7E]*$/.test(sym)) return sym;
  const code = useAuthStore.getState?.()?.user?.currency_code;
  return code ? `${code} ` : '';
}

/** Characters on one line: 32 on 58 mm paper, 48 on 80 mm paper (Printer Settings). */
export function lineWidth() {
  return usePrinterStore.getState().paperWidth === 80 ? 48 : 32;
}


// One Bluetooth job at a time: the library keeps a single pending connect, so two prints
// at once (e.g. kitchen + bar tickets) could hang or interleave on the paper.
let _btQueue = Promise.resolve();
function runBtJob(fn) {
  const run = _btQueue.then(fn, fn);
  _btQueue = run.catch(() => {});
  return run;
}
const BT_CONNECT_TIMEOUT_MS = 15000;
function withTimeout(promise, ms, message) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(message)), ms); }),
  ]).finally(() => clearTimeout(timer));
}
/** Connect to the printer; an already-open connection to it is fine. */
async function connectOrThrow(BluetoothManager, address) {
  try {
    await withTimeout(BluetoothManager.connect(address), BT_CONNECT_TIMEOUT_MS, '__bt_timeout__');
  } catch (e) {
    const msg = String(e?.message || e).toLowerCase();
    if (msg.includes('already') || (msg.includes('connected') && !msg.includes('unable'))) return;
    if (msg.includes('__bt_timeout__')) {
      // Stop the half-open attempt now: otherwise its late failure would reject the NEXT
      // print's connect (the library keeps only one pending connect).
      try { await BluetoothManager.disconnect(address); } catch (_) {}
      await new Promise((r) => setTimeout(r, 500));
    }
    throw new Error(BT_MSG_NO_CONNECT);
  }
}

/** Library results come as JSON strings or objects; return [{ address, name }]. */
function normalizeDevices(list) {
  const out = [];
  (Array.isArray(list) ? list : []).forEach((d) => {
    let o = d;
    if (typeof d === 'string') { try { o = JSON.parse(d); } catch (_) { o = null; } }
    if (o && o.address) out.push({ address: o.address, name: o.name || o.address });
  });
  return out;
}

/** Merge device lists, first occurrence wins, no duplicate addresses. */
export function mergeDevices(...lists) {
  const map = new Map();
  lists.flat().forEach((d) => { if (d && d.address && !map.has(d.address)) map.set(d.address, d); });
  return Array.from(map.values());
}

/**
 * Printers already paired in the phone's Bluetooth settings.
 * Needs no device search and no Location, so it works on every phone. A thermal
 * printer is normally paired once in phone Settings → Bluetooth (PIN 0000 or 1234).
 * Turns Bluetooth on first (Android asks the user).
 */
export async function getPairedPrinters() {
  const mod = loadBtEscPos();
  if (!mod) throw new Error('Bluetooth Classic not available on this build. Run: npx expo prebuild');
  if (!(await requestBluetoothPermissions())) throw new Error(BT_MSG_DENIED);
  let list;
  try {
    // Resolves with the paired devices once Bluetooth is on; rejects if the user keeps it off.
    list = await mod.BluetoothManager.enableBluetooth();
  } catch (_) {
    throw new Error(BT_MSG_OFF);
  }
  return normalizeDevices(list);
}

/**
 * Search for nearby printers that are not paired yet. Optional extra: Android only lets
 * the search start when Location is on and allowed (otherwise the library reports
 * "NOT_STARTED"). Never throws — returns { devices, started }.
 */
export async function discoverNearbyPrinters() {
  const mod = loadBtEscPos();
  if (!mod) return { devices: [], started: false };
  if (Platform.OS === 'android') {
    try {
      const loc = PermissionsAndroid.PERMISSIONS.ACCESS_FINE_LOCATION;
      if (!(await PermissionsAndroid.check(loc))) await PermissionsAndroid.request(loc);
    } catch (_) { /* optional */ }
  }
  try {
    // Not in the print queue (a connect cancels the search itself). Android stops a search
    // by itself after ~12 s; the timeout only guards against a lost callback.
    const result = await withTimeout(mod.BluetoothManager.scanDevices(), 25000, 'scan timeout');
    const parsed = typeof result === 'string' ? JSON.parse(result) : (result || {});
    return { devices: mergeDevices(normalizeDevices(parsed.paired), normalizeDevices(parsed.found)), started: true };
  } catch (_) {
    return { devices: [], started: false };
  }
}

/**
 * Paired printers plus any nearby ones. Only fails when Bluetooth itself is
 * unavailable, off or not allowed — a failed nearby search just returns the paired list.
 */
export async function scanBluetoothDevices() {
  const paired = await getPairedPrinters();
  const { devices } = await discoverNearbyPrinters();
  return mergeDevices(paired, devices);
}

/**
 * True when this phone itself should print (Bluetooth printer / system dialog) instead of
 * sending the job to the server's Windows Print Client — used by the Reprint and station
 * Print buttons, online or offline. Network and Auto keep the Print Client for these
 * (Auto has the PC as its fallback when the Bluetooth printer is unreachable).
 */
export function prefersPhonePrinter() {
  const { mode } = usePrinterStore.getState();
  return mode === 'bluetooth' || mode === 'system';
}

/**
 * Connect to a BT Classic printer by MAC address.
 */
export function connectBluetoothPrinter(address) {
  return runBtJob(() => _connectBluetoothPrinterNow(address));
}

async function _connectBluetoothPrinterNow(address) {
  const mod = loadBtEscPos();
  if (!mod) throw new Error('Bluetooth Classic not available on this build.');

  // Runtime permissions required before connecting on Android 12+
  if (!(await requestBluetoothPermissions())) throw new Error(BT_MSG_DENIED);
  try {
    await mod.BluetoothManager.enableBluetooth();
  } catch (_) {
    throw new Error(BT_MSG_OFF);
  }
  await connectOrThrow(mod.BluetoothManager, address);
}

/**
 * Send a formatted receipt to a BT Classic ESC/POS printer silently.
 */
function printBtClassic(opts) {
  return runBtJob(() => _printBtClassicNow(opts));
}

async function _printBtClassicNow({ order, payment, restaurantName, currencySymbol, staffName = '', decimals = 2, copy = false, noDrawer = false }) {
  const mod = loadBtEscPos();
  if (!mod) throw new Error('BT Classic module not loaded');

  const { BluetoothEscposPrinter, BluetoothManager } = mod;
  const { bluetoothDevice } = usePrinterStore.getState();

  if (!bluetoothDevice?.address) {
    throw new Error('No Bluetooth printer selected. Go to Settings → Printer Settings to choose a printer.');
  }

  // Connect (an already-open connection is fine; gives up after 15 s)
  await connectOrThrow(BluetoothManager, bluetoothDevice.address);

  // Printers have plain letters only: a symbol such as € or ₦ prints as the currency code
  const sym = asciiCurrency(currencySymbol);
  const fmt = (v) => { const n = parseFloat(v); return isNaN(n) ? (0).toFixed(decimals) : n.toFixed(decimals); };
  const W   = lineWidth();   // 32 on 58 mm, 48 on 80 mm (Printer Settings)
  const pad = (l, r, w = W) => l + ' '.repeat(Math.max(1, w - l.length - r.length)) + r;
  const dash = '-'.repeat(W);

  const items    = order.items || order.order_items || [];
  const total    = parseFloat(order.total ?? order.total_amount ?? 0);
  const subtotal = parseFloat(order.subtotal ?? total);
  const tax      = parseFloat(order.tax_amount ?? 0);
  const discount = parseFloat(order.discount_amount ?? 0);

  const isBill = !payment;
  const A = BluetoothEscposPrinter.ALIGN;
  const say = makeSay(BluetoothEscposPrinter, W);

  await BluetoothEscposPrinter.printerInit();

  // Header
  await BluetoothEscposPrinter.printerAlign(A.CENTER);
  if (copy) {
    // A receipt printed again: a copy, never a second original
    await say('*** REPRINT - COPY ***\n\r', { bold: true });
  }
  await say(restaurantName.toUpperCase() + '\n\r', { bold: true, big: true });
  await say((isBill ? '** BILL **' : 'RECEIPT / TAX INVOICE') + '\n\r', { bold: true });
  await BluetoothEscposPrinter.printerAlign(A.LEFT);
  await say(dash + '\n\r', {});

  // Order reference line
  const orderNum = order.order_number || order.id || '';
  const tableNo  = order.table_number ?? order.table_no ?? 'Takeaway';
  const dateStr  = new Date((payment?.created_at || order.created_at || Date.now())).toLocaleString();
  await BluetoothEscposPrinter.printerAlign(A.CENTER);
  if (!isBill) {
    const receiptRef = payment?.id
      ? `RECEIPT #${String(payment.id).padStart(6, '0')}`
      : `RECEIPT #------`;
    await say(`${receiptRef}\n\r`, { bold: true });
  } else {
    await say(`ORDER #${orderNum}\n\r`, { bold: true });
  }
  await BluetoothEscposPrinter.printerAlign(A.LEFT);
  await say(pad('Order:', `#${orderNum}`) + '\n\r', {});
  await say(pad('Table:', String(tableNo)) + '\n\r', {});
  await say(`Date : ${dateStr}\n\r`, {});
  if (staffName) await say(pad('Staff:', staffName) + '\n\r', {});
  await say(dash + '\n\r', {});

  // Items
  await say(pad('ITEM', 'PRICE') + '\n\r', { bold: true });
  for (const item of items) {
    const name   = String(item.product_name || item.name || '');
    const qty    = item.quantity || 1;
    const price  = parseFloat(
      item.total_price ??
      (item.unit_price != null ? item.unit_price * qty : null) ??
      (item.price != null ? item.price * qty : 0)
    ) || 0;
    const left = `${qty}x ${name}`;
    const right = `${sym}${fmt(price)}`;
    if (left.length + right.length + 1 <= W) {
      await say(pad(left, right) + '\n\r', {});
    } else {              // long name: the whole name, then the price at the right edge
      await say(left + '\n\r', {});
      await say(pad('', right) + '\n\r', {});
    }
  }
  await say(dash + '\n\r', {});

  // Totals
  await say(pad('Subtotal:', `${sym}${fmt(subtotal)}`) + '\n\r', {});
  if (discount > 0) await say(pad('Discount:', `-${sym}${fmt(discount)}`) + '\n\r', {});
  if (tax > 0)      await say(pad('Tax:', `${sym}${fmt(tax)}`) + '\n\r', {});
  const deliveryFee = parseFloat(order.delivery_fee ?? 0);
  if (deliveryFee > 0) await say(pad('Delivery fee:', `${sym}${fmt(deliveryFee)}`) + '\n\r', {});

  // Bill: partial payment rows
  const totalPaid = parseFloat(order.total_paid || 0);
  if (isBill && totalPaid > 0) {
    await say(pad('Amount Paid:', `${sym}${fmt(totalPaid)}`) + '\n\r', {});
    await say(pad('BALANCE DUE:', `${sym}${fmt(Math.max(0, total - totalPaid))}`) + '\n\r', { bold: true });
  }

  await say(dash + '\n\r', {});
  const totalLabel = isBill ? 'TOTAL DUE:' : 'TOTAL:';
  // Big letters: half as many fit on a line, so the TOTAL line is laid out on half the width
  const bigTotal = pad(totalLabel, `${sym}${fmt(total)}`, Math.floor(W / 2));
  if (bigTotal.length <= Math.floor(W / 2)) await say(bigTotal + '\n\r', { bold: true, big: true });
  else await say(pad(totalLabel, `${sym}${fmt(total)}`) + '\n\r', { bold: true });   // too long for big letters

  // Receipt: payment section
  if (!isBill && payment) {
    await say(dash + '\n\r', {});
    const METHOD_LABELS = { cash: 'Cash', card: 'Card', digital: 'Digital', voucher: 'Voucher', loyalty: 'Loyalty points' };
    const methodLabel = METHOD_LABELS[payment.payment_method] || payment.payment_method || '';
    const amtPaid = parseFloat(payment.amount || 0);
    const change  = amtPaid > total ? amtPaid - total : 0;
    await say(pad('Payment:', methodLabel) + '\n\r', {});
    await say(pad('Amount Paid:', `${sym}${fmt(amtPaid)}`) + '\n\r', { bold: true });
    if (change > 0) await say(pad('Change:', `${sym}${fmt(change)}`) + '\n\r', {});
  }

  // Footer
  await say(dash + '\n\r', {});
  await BluetoothEscposPrinter.printerAlign(A.CENTER);
  if (isBill) {
    await say('*** THIS IS NOT A RECEIPT ***\n\r', { bold: true });
    await say('Payment required\n\r', {});
    await say('Thank you for dining with us!\n\r', {});
  } else {
    await say('Thank you for dining with us!\n\r', {});
    await say('Please come again\n\r', {});
  }
  await say('\n\r\n\r\n\r', {});

  await BluetoothEscposPrinter.printAndFeed(3);
  try { await BluetoothEscposPrinter.cutOnePoint(); } catch (_) {}

  // Cash drawer kick after a receipt (ESC p 0 25 250) — never for a reprinted copy (no money
  // changes hands). The library's openDrawer sends the exact bytes; printText re-encoded 0xFA.
  if (!isBill && !copy && !noDrawer) {   // noDrawer: Test Print
    try {
      if (typeof BluetoothEscposPrinter.openDrawer === 'function') {
        await BluetoothEscposPrinter.openDrawer(0, 25, 250);
      } else {
        const ESC_P = `\x1B\x70\x00\x19\xFA`;
        await BluetoothEscposPrinter.printText(ESC_P, {});
      }
    } catch (_) { /* cash drawer is optional */ }
  }
}

// ─── Network printing ─────────────────────────────────────────────────────────

/**
 * Print through the restaurant's Print Client (server queue).
 *  - receipt copy (Receipts screens): /payments/<id>/reprint/ — marked "REPRINT - COPY"
 *  - receipt right after a payment: the server already printed it when the payment was
 *    saved, so nothing more is sent (asking again opened the phone's print window)
 *  - bill (no payment yet): /orders/<id>/print-bill/
 */
async function printViaServer({ orderId, payment, copy }) {
  if (payment && payment.id) {
    if (!copy) return;  // already printed by the server at payment time
    const { data } = await client.post(`/payments/${payment.id}/reprint/`);
    if (data && data.success === false) throw new Error(data.message || 'Print failed');
    return;
  }
  if (!orderId) throw new Error('Nothing to print');
  await printNetwork(orderId);
}

async function printNetwork(orderId) {
  const { data } = await client.post(`/orders/${orderId}/print-bill/`);
  if (data && data.success === false) throw new Error(data.message || 'Print failed');
}

// ─── Public API ───────────────────────────────────────────────────────────────

/**
 * Print a receipt using the user's selected mode + smart fallback.
 *
 * Fallback chain:
 *   'auto'      → BT Classic SPP → Network (if orderId) → System dialog
 *   'bluetooth' → BT Classic SPP → (fail) returns false, NO system dialog
 *   'network'   → Network → System dialog
 *   'system'    → System dialog (no fallback needed)
 *
 * @param {{
 *   orderId?: number,
 *   order: object,
 *   payment?: object,
 *   restaurantName?: string,
 *   currencySymbol?: string,
 * }} params
 * @returns {Promise<boolean>} true = printed successfully, false = user cancelled dialog
 */
export async function printReceipt({
  orderId,
  order,
  payment        = null,
  restaurantName = '',
  currencySymbol = '',
  staffName      = '',
  decimals       = 2,
  copy           = false,   // true = printed again from Receipts: marked "REPRINT - COPY"
  noDrawer       = false,   // true = Test Print: never opens the cash drawer
} = {}) {
  // A staff meal has no bill: "Print Bill" prints its slip (all items, no prices)
  if (order?.is_staff_meal && !payment) {
    return printOrderTicket(order, restaurantName, null, staffName);
  }
  // Ensure persisted settings are applied before reading mode/device (cold-start race guard)
  await settingsReadyPromise;
  const { mode } = usePrinterStore.getState();

  // System dialog — works everywhere, use directly
  if (mode === 'system') {
    return printReceiptLocal({ order, payment, restaurantName, currencySymbol, staffName, copy });
  }

  // Network mode — try server, fall back to system dialog
  if (mode === 'network') {
    if (orderId || payment?.id) {
      try {
        await printViaServer({ orderId, payment, copy });
        return true;
      } catch (netErr) {
        if (__DEV__) console.warn('[Printer] Network failed → system dialog:', netErr?.message);
      }
    }
    return printReceiptLocal({ order, payment, restaurantName, currencySymbol, staffName, copy });
  }

  // Bluetooth or Auto mode — try BT Classic SPP first
  if (mode === 'bluetooth' || mode === 'auto') {
    if (isBtClassicAvailable()) {
      try {
        await printBtClassic({ order, payment, restaurantName, currencySymbol, staffName, decimals, copy, noDrawer });
        return true;
      } catch (btErr) {
        if (__DEV__) console.warn('[Printer] BT Classic failed → fallback:', btErr?.message);
      }
    } else {
      if (__DEV__) console.warn('[Printer] BT Classic not available (Expo Go or module missing)');
    }

    // Auto: also try network before giving up
    if (mode === 'auto' && (orderId || payment?.id)) {
      try {
        await printViaServer({ orderId, payment, copy });
        return true;
      } catch (_) {}
    }

    // Strict bluetooth mode: never show native OS dialog — caller must handle failure
    if (mode === 'bluetooth') {
      if (__DEV__) console.warn('[Printer] Bluetooth mode: refusing native dialog fallback');
      return false;
    }

    return printReceiptLocal({ order, payment, restaurantName, currencySymbol, staffName, copy });
  }

  // Catch-all fallback
  return printReceiptLocal({ order, payment, restaurantName, currencySymbol, staffName, copy });
}

/**
 * True when a printReceipt() result means the printer could not be reached: strict
 * Bluetooth mode resolves false instead of opening the system dialog. In the other
 * modes false only means the user closed the system print dialog (nothing to report).
 */
export function isPrinterUnreachable(result) {
  return result === false && usePrinterStore.getState().mode === 'bluetooth';
}

// ─── BT Classic ticket (KOT/BOT — no prices, no cash drawer) ────────────────

function _printTicketBtClassic(opts) {
  return runBtJob(() => _printTicketBtClassicNow(opts));
}

async function _printTicketBtClassicNow({ order, restaurantName, stationFilter = null, orderedBy = '' }) {
  const mod = loadBtEscPos();
  if (!mod) throw new Error('BT Classic module not loaded');

  const { BluetoothEscposPrinter, BluetoothManager } = mod;
  const { bluetoothDevice } = usePrinterStore.getState();

  if (!bluetoothDevice?.address) {
    throw new Error('No Bluetooth printer selected. Go to Settings → Printer Settings.');
  }

  // Connect (an already-open connection is fine; gives up after 15 s)
  await connectOrThrow(BluetoothManager, bluetoothDevice.address);

  const BT_STATION_TITLES = {
    kitchen: 'KOT',
    bar:     'BOT',
    buffet:  'BUFFET TICKET',
    service: 'SERVICE TICKET',
  };
  const BT_STATION_FOOTER = {
    kitchen: 'For kitchen preparation only',
    bar:     'For bar preparation only',
    buffet:  'For buffet station only',
    service: 'For service station only',
  };
  // Staff meal: one combined slip (no station filter) — all items, who ate it, no prices
  const staffSlip   = !stationFilter && !!order.is_staff_meal;
  const ticketTitle = staffSlip ? 'STAFF MEAL - NOT FOR SALE'
    : ((stationFilter && BT_STATION_TITLES[stationFilter]) || 'ORDER TICKET');
  const footerNote  = staffSlip ? 'Staff meal' : ((stationFilter && BT_STATION_FOOTER[stationFilter]) || 'For staff use only');

  const W   = lineWidth();   // 32 on 58 mm, 48 on 80 mm (Printer Settings)
  const pad = (l, r, w = W) => l + ' '.repeat(Math.max(1, w - l.length - r.length)) + r;
  const dash = '-'.repeat(W);
  const allItems = order.items || order.order_items || [];
  const items = stationFilter
    ? allItems.filter(i => (i.station || i.product?.station || 'kitchen') === stationFilter)
    : allItems;
  const A = BluetoothEscposPrinter.ALIGN;
  const say = makeSay(BluetoothEscposPrinter, W);

  await BluetoothEscposPrinter.printerInit();

  // Header
  await BluetoothEscposPrinter.printerAlign(A.CENTER);
  await say(ticketTitle + '\n\r', { bold: true, big: true });
  await say(restaurantName.toUpperCase() + '\n\r', {});
  await BluetoothEscposPrinter.printerAlign(A.LEFT);
  await say(dash + '\n\r', {});

  // Order info
  const orderNum = order.order_number || order.id || '';
  const tableNo  = order.table_number ?? order.table_no ?? 'Takeaway';
  const timeStr  = new Date(order.created_at || Date.now()).toLocaleTimeString();
  await say(pad('Order:', `#${orderNum}`) + '\n\r', {});
  await say(pad('Table:', String(tableNo)) + '\n\r', {});
  await say(`Time : ${timeStr}\n\r`, {});
  if (orderedBy) await say(pad('By:', orderedBy) + '\n\r', {});
  if (staffSlip && order.staff_meal) {
    const sm = order.staff_meal;
    const who = `${sm.staff_name || ''}${sm.staff_role ? ` (${sm.staff_role})` : ''}`;
    await say(`Staff: ${who}`.substring(0, W) + '\n\r', { bold: true });
    if (sm.approved_by) await say(`Approved by: ${sm.approved_by}`.substring(0, W) + '\n\r', {});
  }
  await say(dash + '\n\r', {});

  // Items — bold, no prices
  for (const item of items) {
    const name = String(item.product_name || item.name || '');   // never cut: the printer wraps it
    const qty  = item.quantity || 1;
    await say(`${qty}x  ${name}\n\r`, { bold: true });
    if (item.special_notes) {
      await say(`  -> ${item.special_notes}\n\r`, {});
    }
  }

  // Notes / special instructions — strip offline dedup tags before printing
  const notes = (order.special_instructions || '').replace(/\[offline(?:-append)?:[^\]]*\]/g, '').trim();
  if (notes) {
    await say(dash + '\n\r', {});
    await say(`Notes: ${notes}\n\r`, {});
  }

  // Totals line + station footer
  const totalItems = items.length;
  const totalQty   = items.reduce((acc, i) => acc + (i.quantity || 1), 0);
  await say(dash + '\n\r', {});
  await say(`Total Items: ${totalItems} | Total Qty: ${totalQty}\n\r`, {});
  await say(dash + '\n\r', {});
  await BluetoothEscposPrinter.printerAlign(A.CENTER);
  await say(footerNote + '\n\r', {});
  await say((staffSlip ? 'NO PAYMENT - NOT A SALE' : 'NOT FOR BILLING') + '\n\r', { bold: true });

  // Feed and cut — NO cash drawer (KOT/BOT don't open the drawer)
  await say('\n\r\n\r\n\r', {});
  await BluetoothEscposPrinter.printAndFeed(3);
  try { await BluetoothEscposPrinter.cutOnePoint(); } catch (_) {}
}

/**
 * Print an order ticket (KOT/BOT) using the user's selected mode.
 *
 * Called right after order placement when `localKotBot` is enabled in
 * Printer Settings. Does NOT open the cash drawer. No prices — kitchen
 * and bar staff only need to see item quantities.
 *
 * Fallback chain:
 *   'bluetooth' → BT Classic SPP → error (no dialog — KOT/BOT shouldn't open UI on cashier's phone)
 *   'auto'      → BT Classic SPP → System dialog
 *   'network' / 'system' → System dialog
 *
 * @param {object} order          - Order object returned by the API
 * @param {string} restaurantName
 * @returns {Promise<boolean>}
 */
export async function printOrderTicket(order, restaurantName = '', stationFilter = null, orderedBy = '') {
  await settingsReadyPromise;
  const { mode } = usePrinterStore.getState();
  const opts = { order, restaurantName, stationFilter, orderedBy };

  if (mode === 'bluetooth') {
    // Strict BT mode: no system-dialog fallback for KOT/BOT tickets.
    // Kitchen/bar staff shouldn't have a print dialog appear on the cashier's phone.
    if (!isBtClassicAvailable()) return false;
    await _printTicketBtClassic(opts); // throws on failure — caller catches
    return true;
  }

  if (mode === 'auto') {
    if (isBtClassicAvailable()) {
      try {
        await _printTicketBtClassic(opts);
        return true;
      } catch (btErr) {
        if (__DEV__) console.warn('[Printer] Ticket BT failed (silent — no native dialog for KOT/BOT):', btErr?.message);
      }
    }
    // Auto mode: KOT/BOT never fall back to the native OS dialog.
    // Showing a print dialog interrupts the waiter mid-order. The order
    // is already saved (offline queue or server); this is only the local print.
    return false;
  }

  // Network / system modes only → system dialog (explicit receipt/bill prints, not auto KOT/BOT)
  return printTicketLocal(opts);
}

// Re-export for screens that use them directly
export { printReceiptLocal as printReceiptSystem } from './printReceipt';
export { buildReceiptHtml }                        from './printReceipt';

// ─── Day summary (Print Day Summary permission) ─────────────────────────────

function _printDaySummaryBt(opts) {
  return runBtJob(() => _printDaySummaryBtNow(opts));
}

async function _printDaySummaryBtNow({ summary, currencySymbol = '', printedBy = '' }) {
  const mod = loadBtEscPos();
  if (!mod) throw new Error('BT Classic module not loaded');
  const { BluetoothEscposPrinter, BluetoothManager } = mod;
  const { bluetoothDevice } = usePrinterStore.getState();
  if (!bluetoothDevice?.address) {
    throw new Error('No Bluetooth printer selected. Go to Settings → Printer Settings to choose a printer.');
  }
  await connectOrThrow(BluetoothManager, bluetoothDevice.address);
  const lines = daySummaryLines(summary, lineWidth(), currencySymbol, printedBy);
  await BluetoothEscposPrinter.printerInit();
  await BluetoothEscposPrinter.printerAlign(BluetoothEscposPrinter.ALIGN.LEFT);
  const say = makeSay(BluetoothEscposPrinter, lineWidth());
  for (const l of lines) {
    const strong = /^(TOTAL SALES|PAID|UNPAID):/.test(l) || l.trim() === 'DAY SUMMARY';
    await say(l + '\n\r', strong ? { bold: true } : {});
  }
  await BluetoothEscposPrinter.printText('\n\r\n\r', {});
  await BluetoothEscposPrinter.printAndFeed(3);
  try { await BluetoothEscposPrinter.cutOnePoint(); } catch (_) {}   // never opens the cash drawer
}

/**
 * Print the day summary where this phone prints receipts (Printer Settings):
 * Bluetooth printer, the restaurant computer's receipt printer (Print Client), or the phone's
 * print window. Returns { ok, message } — message is for the person, when there is one.
 */
export async function printDaySummary({ summary, currencySymbol = '', printedBy = '' }) {
  await settingsReadyPromise;
  const { mode } = usePrinterStore.getState();
  const viaServer = async () => {
    const res = await client.post('/reports/day-summary/print/');
    if (!res.data?.success) throw new Error(res.data?.error || 'Could not print');
    return { ok: true, message: res.data.message };
  };
  // The phone's print window: closing it without printing is a choice, not an error
  const viaPhone = async () => {
    const printed = await printDaySummaryLocal({ summary, currencySymbol, printedBy });
    return { ok: printed, cancelled: !printed };
  };
  if (mode === 'system') {
    return viaPhone();
  }
  if (mode === 'network') {
    try { return await viaServer(); } catch (_) { /* fall back to the phone */ }
    return viaPhone();
  }
  if (isBtClassicAvailable()) {
    try {
      await _printDaySummaryBt({ summary, currencySymbol, printedBy });
      return { ok: true };
    } catch (btErr) {
      // Native errors read like "Error not specified.": show our own clear messages only
      const own = btErr?.message && (btErr.message.startsWith('No Bluetooth printer selected') || [BT_MSG_OFF, BT_MSG_NO_CONNECT, BT_MSG_DENIED].includes(btErr.message));
      if (mode === 'bluetooth') return { ok: false, message: own ? btErr.message : BT_MSG_NO_CONNECT };
    }
  } else if (mode === 'bluetooth') {
    return { ok: false, message: BT_MSG_NO_CONNECT };
  }
  try { return await viaServer(); } catch (_) { /* fall back to the phone */ }
  return viaPhone();
}
