import client from './client';

export const apiOrders = (params = {}) =>
  client.get('/orders/', { params }).then((r) => r.data.orders);
/** Orders plus the day's figures counted over all of them ({orders, counts}; counts is
 *  missing on a server that does not send it yet). */
export const apiOrdersWithCounts = (params = {}) =>
  client.get('/orders/', { params: { ...params, with_counts: '1' } })
    .then((r) => ({ orders: r.data.orders, counts: r.data.counts || null }));
export const apiOrderDetail = (orderId) =>
  client.get(`/orders/${orderId}/`).then((r) => r.data.order);
/** Staff a meal can be recorded for: [{id, name, role}] (owner/manager or with permission). */
export const apiStaffMealStaff = () =>
  client.get('/staff-meals/staff/').then((r) => r.data.staff || []);
export const apiPlaceOrder = (data, localPrint = false) =>
  client.post('/orders/', data, localPrint ? { headers: { 'X-Local-Print': 'true' } } : {}).then((r) => r.data);
export const apiUpdateOrderStatus = (orderId, orderStatus) =>
  client.patch(`/orders/${orderId}/status/`, { status: orderStatus }).then((r) => r.data);
export const apiPrintBill = (orderId) =>
  client.post(`/orders/${orderId}/print-bill/`).then((r) => {
    const data = r.data;
    if (data && data.success === false) {
      const err = new Error(data.message || 'Print failed');
      err.response = { data: { error: err.message } };
      return Promise.reject(err);
    }
    return data;
  });
export const apiPrintStationTicket = (orderId) =>
  client.post(`/orders/${orderId}/print-station-ticket/`).then((r) => {
    const data = r.data;
    if (data && data.success === false) {
      const err = new Error(data.message || 'Print failed');
      err.response = { data: { error: err.message } };
      return Promise.reject(err);
    }
    return data;
  });
export const apiTransferTable = (orderId, targetTableId) =>
  client.post(`/orders/${orderId}/transfer/`, { target_table_id: targetTableId }).then((r) => r.data);
export const apiCancelOrder = (orderId, reason = '') =>
  client.post(`/orders/${orderId}/cancel/`, { reason }).then((r) => r.data);
export const apiAddItemsToOrder = (orderId, data, localPrint = false) =>
  client.post(`/orders/${orderId}/add-items/`, data, localPrint ? { headers: { 'X-Local-Print': 'true' } } : {}).then((r) => r.data);
export const apiActiveOrderForTable = (tableId) =>
  client.get(`/tables/${tableId}/active-order/`).then((r) => r.data.order);
export const apiActiveOrdersForTable = (tableId) =>
  client.get(`/tables/${tableId}/active-orders/`).then((r) => r.data.orders);
export const apiCancelOrderItem = (itemId, reason = '') =>
  client.post(`/orders/items/${itemId}/cancel/`, { reason }).then((r) => r.data);
