// Order list helpers shared by the staff screens. No React Native imports (tested in Node).

const pad = (n) => String(n).padStart(2, '0');

/** 'YYYY-MM-DD' of `d` in the phone's local time zone (same as DateTimeChips isoDate). */
export const localIsoDate = (d = new Date()) =>
  `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;

/** True when the ISO timestamp falls on today's local date. */
export function isLocalToday(iso, now = new Date()) {
  if (!iso) return false;
  const d = new Date(iso);
  if (isNaN(d.getTime())) return false;
  return localIsoDate(d) === localIsoDate(now);
}

/** Orders still being worked on. */
export const IN_PROGRESS_STATUSES = ['pending', 'confirmed', 'preparing', 'ready', 'out_for_delivery'];
/** Finished for the kitchen but the bill may still be open. */
export const FINISHED_STATUSES = ['served', 'delivered'];

/** A staff meal is never paid: settled as soon as it is served. */
export const isSettled = (o) => !!o && (o.payment_status === 'paid' || o.payment_status === 'staff_meal');

/** Cashier "Active": in progress, or served/delivered and not fully paid. */
export function isActiveOrder(o) {
  if (!o) return false;
  if (IN_PROGRESS_STATUSES.includes(o.status)) return true;
  return FINISHED_STATUSES.includes(o.status) && !isSettled(o);
}

/** Merge order lists from several requests: one row per id, newest first. */
export function mergeOrders(...lists) {
  const seen = new Map();
  for (const list of lists) {
    for (const o of list || []) {
      if (o && o.id != null && !seen.has(o.id)) seen.set(o.id, o);
    }
  }
  const time = (o) => { const t = new Date(o.created_at || 0).getTime(); return isNaN(t) ? 0 : t; };
  return [...seen.values()].sort((a, b) => time(b) - time(a));
}

/**
 * Closed bills (restaurant switch set by the system admin): cashier / customer care stop
 * seeing a paid order (or staff meal) `hours` after its bill closed. `hours` comes from the
 * profile (user.hide_paid_after_hours, null = switch off = nothing hidden). The server already
 * leaves these out of its lists; this applies the same rule to the orders saved on the phone.
 * The close time is paid_at (server lists), else the last not-voided payment (orders saved
 * on the phone keep no paid_at), else the order time. Same rule as orders/closed_bills.py.
 */
/** Paid but still needing staff (waiting to be accepted, or on the road): never hidden. */
const STILL_OPEN_STATUSES = ['pending', 'out_for_delivery'];

export function isHiddenClosedBill(o, hours, now = Date.now()) {
  if (!hours || !o || o._is_offline_pending || !isSettled(o)) return false;
  if (STILL_OPEN_STATUSES.includes(o.status)) return false;
  // delivery / pickup orders are paid before they are cooked: kept until finished
  if (['confirmed', 'preparing', 'ready'].includes(o.status)
      && (o.order_type === 'delivery' || o.order_type === 'pickup')) return false;
  let closed = Date.parse(o.paid_at || '');
  if (isNaN(closed)) {
    const times = (o.payments || [])
      .filter((p) => p && !p.is_voided)
      .map((p) => Date.parse(p.created_at || ''))
      .filter((t) => !isNaN(t));
    closed = times.length ? Math.max(...times) : Date.parse(o.created_at || '');
  }
  if (isNaN(closed)) return false;
  return now - closed > hours * 3600 * 1000;
}

/** The orders this user may still see (all of them when the switch is off). */
export function visibleBills(orders, hours, now = Date.now()) {
  if (!hours) return orders;
  return (orders || []).filter((o) => !isHiddenClosedBill(o, hours, now));
}
