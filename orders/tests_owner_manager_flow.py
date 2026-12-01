"""
The owner and the manager run the whole order flow themselves, on the website and in the app:
see every order of their restaurant (placed by a customer, a cashier, customer care; food,
drinks, both), confirm it, move it through preparing -> ready -> served, take the payment,
and cancel one. Another restaurant's orders stay invisible and untouchable.

Run:  python manage.py test orders.tests_owner_manager_flow
"""
import json
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from decimal import Decimal as D

from django.test import Client

from orders.models import Order
from cashier.models import Payment
from restaurant.models import TableInfo
from orders.tests_staff_meals import Base


class OwnerManagerOrderFlowTests(Base):
    def setUp(self):
        super().setUp()
        self.T2 = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='T2')
        self.T3 = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='T3')

    # ---- orders from everyone who can place one
    def place(self, who, items, table=None, order_type='dine-in'):
        body = {'items': [{'product_id': p.id, 'quantity': q, 'price': float(p.price)} for p, q in items],
                'order_type': order_type}
        if table:
            body['table_id'] = table.id
        extra = {}
        if who == self.cust:
            body['restaurant_id'] = self.R.id
            extra['HTTP_X_RESTAURANT_ID'] = str(self.R.id)
        r = self.api(who).post('/api/v1/orders/', body, format='json', **extra)
        self.assertEqual(r.status_code, 201, r.content)
        o = Order.objects.get(pk=r.json()['order']['id'])
        if o.status != 'pending':                     # staff orders may start confirmed
            Order.objects.filter(pk=o.pk).update(status='pending')
            o.refresh_from_db()
        return o

    def orders_from_everyone(self):
        return {
            'customer food+drink': self.place(self.cust, [(self.food, 1), (self.drink, 1)], self.T),
            'cashier drinks only': self.place(self.C, [(self.drink, 2)], self.T2),
            'customer care pickup': self.place(self.CC, [(self.food, 1)], order_type='pickup'),
        }

    def web(self, u):
        c = Client()
        c.force_login(u)
        return c

    def web_status(self, c, o, status):
        r = c.post(f'/orders/update-status/{o.id}/', json.dumps({'status': status}), content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content[:300])
        self.assertTrue(r.json().get('success'), (o.order_number, status, r.json()))

    def app_status(self, c, o, status):
        r = c.patch(f'/api/v1/orders/{o.id}/status/', {'status': status}, format='json')
        if r.status_code == 405:
            r = c.post(f'/api/v1/orders/{o.id}/status/', {'status': status}, format='json')
        self.assertIn(r.status_code, (200, 201), (o.order_number, status, r.content[:300]))

    # ---- website
    def _web_flow(self, actor):
        orders = self.orders_from_everyone()
        c = self.web(actor)
        page = c.get('/orders/')
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        for name, o in orders.items():
            self.assertIn(o.order_number, html, f'{actor.username} web list misses {name}')
        for url in ('/orders/kitchen/', '/orders/bar/'):
            self.assertEqual(c.get(url).status_code, 200, (actor.username, url))

        for name, o in orders.items():
            if name == 'cashier drinks only':          # no kitchen dish: confirmed from the bar side
                self.web_status(c, o, 'confirmed')
            else:
                r = c.post(f'/orders/confirm-order/{o.id}/')
                self.assertTrue(r.json().get('success'), (actor.username, name, r.json()))
            for s in ('preparing', 'ready', 'served'):
                self.web_status(c, o, s)
            o.refresh_from_db()
            self.assertEqual(o.status, 'served', (actor.username, name))
            r = c.post(f'/cashier/process-payment/{o.id}/', json.dumps({'amount': str(o.total_amount),
                       'payment_method': 'cash'}), content_type='application/json')
            self.assertEqual(r.status_code, 200, (actor.username, name, r.content[:300]))
            o.refresh_from_db()
            self.assertEqual(o.payment_status, 'paid', (actor.username, name))
        self.T.refresh_from_db(); self.T2.refresh_from_db()
        self.assertTrue(self.T.is_available and self.T2.is_available, 'tables freed after payment')

        # cancel a fresh order
        o = self.place(self.C, [(self.food, 1)], self.T3)
        r = c.post(f'/orders/cancel-order/{o.id}/', json.dumps({'reason': 'customer left'}),
                   content_type='application/json')
        o.refresh_from_db()
        self.assertEqual(o.status, 'cancelled', (actor.username, r.content[:300]))

    def test_owner_web(self):
        self._web_flow(self.M)

    def test_manager_web(self):
        self._web_flow(self.MGR)

    # ---- website, with the owner panel's own buttons: Manage Orders + Payments page
    def _panel_flow(self, actor):
        orders = self.orders_from_everyone()
        c = self.web(actor)
        html = c.get('/admin-panel/orders/?period=all').content.decode()
        for name, o in orders.items():
            self.assertIn(o.order_number, html, f'{actor.username} Manage Orders misses {name}')
        for name, o in orders.items():
            for s in ('confirmed', 'preparing', 'ready', 'served'):         # the row buttons
                r = c.post('/admin-panel/orders/update-status/', {'order_id': o.id, 'status': s})
                self.assertTrue(r.json().get('success'), (actor.username, name, s, r.json()))
            o.refresh_from_db()
            self.assertEqual(o.status, 'served')
            self.assertIsNotNone(o.confirmed_by)
        pay_page = c.get('/orders/customer-care/payments/')
        self.assertEqual(pay_page.status_code, 200)
        html = pay_page.content.decode()
        for name, o in orders.items():
            self.assertIn(o.order_number, html, f'{actor.username} Payments page misses {name}')
            self.assertIn(f"processPayment('{o.id}'", html, f'{actor.username} has no Pay button for {name}')
            r = c.post(f'/cashier/process-payment/{o.id}/', json.dumps({'amount': str(o.total_amount),
                       'payment_method': 'cash'}), content_type='application/json')
            self.assertEqual(r.status_code, 200, r.content[:300])
            o.refresh_from_db()
            self.assertEqual(o.payment_status, 'paid', (actor.username, name))
        o = self.place(self.C, [(self.food, 1)], self.T3)                     # the row's Cancel button
        r = c.post('/admin-panel/orders/update-status/', {'order_id': o.id, 'status': 'cancelled',
                                                         'cancel_reason': 'customer left'})
        o.refresh_from_db()
        self.assertEqual(o.status, 'cancelled', (actor.username, r.content[:300]))

    def test_owner_panel(self):
        self._panel_flow(self.M)

    def test_manager_panel(self):
        self._panel_flow(self.MGR)

    # ---- app
    def _app_flow(self, actor):
        orders = self.orders_from_everyone()
        c = self.api(actor)
        r = c.get('/api/v1/orders/')
        self.assertEqual(r.status_code, 200)
        data = r.json()
        rows = data.get('results', data.get('orders', data)) if isinstance(data, dict) else data
        ids = {x['id'] for x in rows}
        for name, o in orders.items():
            self.assertIn(o.id, ids, f'{actor.username} app list misses {name}')
        for name, o in orders.items():
            for s in ('confirmed', 'preparing', 'ready', 'served'):
                self.app_status(c, o, s)
            o.refresh_from_db()
            self.assertEqual(o.status, 'served', (actor.username, name))
            r = c.post('/api/v1/payments/', {'order_id': o.id, 'amount': str(o.total_amount),
                                              'payment_method': 'cash'}, format='json')
            self.assertIn(r.status_code, (200, 201), (actor.username, name, r.content[:300]))
            o.refresh_from_db()
            self.assertEqual(o.payment_status, 'paid', (actor.username, name))
            self.assertEqual(Payment.objects.filter(order=o, is_voided=False).count(), 1)
        o = self.place(self.C, [(self.food, 1)], self.T3)
        r = c.post(f'/api/v1/orders/{o.id}/cancel/', {'reason': 'customer left'}, format='json')
        o.refresh_from_db()
        self.assertEqual(o.status, 'cancelled', (actor.username, r.content[:300]))

    def test_owner_app(self):
        self._app_flow(self.M)

    def test_manager_app(self):
        self._app_flow(self.MGR)

    # ---- another restaurant's owner sees and touches nothing
    def test_other_restaurant_cannot(self):
        o = self.place(self.C, [(self.food, 1)], self.T)
        web = self.web(self.other)
        self.assertNotIn(o.order_number, web.get('/orders/').content.decode())
        self.assertFalse(web.post(f'/orders/confirm-order/{o.id}/').json().get('success'))
        app = self.api(self.other)
        rows = app.get('/api/v1/orders/').json()
        rows = rows.get('results', rows.get('orders', rows)) if isinstance(rows, dict) else rows
        self.assertNotIn(o.id, {x['id'] for x in rows})
        r = app.patch(f'/api/v1/orders/{o.id}/status/', {'status': 'confirmed'}, format='json')
        self.assertIn(r.status_code, (403, 404, 405))
        o.refresh_from_db()
        self.assertEqual(o.status, 'pending')
