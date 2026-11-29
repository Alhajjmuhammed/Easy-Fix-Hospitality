"""
Every app order path that involves a table, for a customer and for staff: list, detail,
add items, active orders for a table, bill, sync pull. These load the table's pending bill
requests through a shared prefetch; asking for it twice in one query is a server error,
so each path must answer normally.

Run:  python manage.py test mobile_api.tests_order_paths
"""
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from orders.models import Order, BillRequest
from orders.tests_staff_meals import Base


class OrderPathsWithTableTests(Base):
    def _customer_dine_in(self):
        r = self.api(self.cust).post('/api/v1/orders/', {
            'items': [{'product_id': self.food.id, 'quantity': 1, 'price': 1000}],
            'order_type': 'dine-in', 'table_id': self.T.id, 'restaurant_id': self.R.id},
            format='json', HTTP_X_RESTAURANT_ID=str(self.R.id))
        self.assertEqual(r.status_code, 201, r.content)
        o = Order.objects.get(pk=r.json()['order']['id'])
        BillRequest.objects.create(table_info=self.T, requested_by=self.cust, status='pending')
        return o

    def test_customer_paths(self):
        o = self._customer_dine_in()
        h = {'HTTP_X_RESTAURANT_ID': str(self.R.id)}
        c = self.api(self.cust)
        r = c.post(f'/api/v1/orders/{o.id}/add-items/', {
            'items': [{'product_id': self.drink.id, 'quantity': 2, 'price': 500}]}, format='json', **h)
        self.assertIn(r.status_code, (200, 201), r.content)
        for url in ('/api/v1/orders/', f'/api/v1/orders/{o.id}/'):
            r = c.get(url, **h)
            self.assertEqual(r.status_code, 200, (url, r.content[:300]))

    def test_staff_paths(self):
        o = self._customer_dine_in()
        c = self.api(self.C)
        r = c.post(f'/api/v1/orders/{o.id}/add-items/', {
            'items': [{'product_id': self.drink.id, 'quantity': 1, 'price': 500}]}, format='json')
        self.assertIn(r.status_code, (200, 201), r.content)
        for url in ('/api/v1/orders/', f'/api/v1/orders/{o.id}/', f'/api/v1/tables/{self.T.id}/active-orders/',
                    '/api/v1/sync/pull/', '/api/v1/menu/'):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, (url, r.content[:300]))
        data = c.get(f'/api/v1/orders/{o.id}/').json()
        data = data.get('order', data)
        self.assertTrue(data['pending_bill_requested'])
