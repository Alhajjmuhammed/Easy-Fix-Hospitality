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
        self.assertIn('href="/orders/customer-care/payments/"', html, 'owner panel menu has no Payments link')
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

    def test_payments_page_shows_paid_and_balance(self):
        o = self.place(self.C, [(self.food, 2)], self.T)                      # 2 x 1000 (+ tax)
        total = o.total_amount
        c = self.web(self.M)
        r = c.post(f'/cashier/process-payment/{o.id}/', json.dumps({'amount': '500', 'payment_method': 'cash'}),
                   content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content[:300])
        left = total - D('500')
        html = c.get('/orders/customer-care/payments/').content.decode()
        pay = html[html.index(f"processPayment('{o.id}'"):][:120]
        self.assertIn(f', {left:.2f})', pay)                                                 # Pay offers what is left
        self.assertIn(f'500.00</span>', html)                                              # Paid column
        r = c.post(f'/cashier/process-payment/{o.id}/', json.dumps({'amount': f'{left:.2f}', 'payment_method': 'cash'}),
                   content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content[:300])
        o.refresh_from_db()
        self.assertEqual(o.payment_status, 'paid')
        html = c.get('/orders/customer-care/payments/').content.decode()
        self.assertNotIn(f"processPayment('{o.id}'", html)                                  # no Pay button once paid
        row = html[html.index(o.order_number):][:3000]
        self.assertIn(f'{total:.2f}</span>', row)                                           # Paid = total
        self.assertIn('0.00</strong>', row.split('text-danger', 2)[-1][:200])               # Balance = 0

    def test_payments_page_layout(self):
        """Owner and manager stay inside their own panel; customer care keeps its layout."""
        self.place(self.CC, [(self.food, 1)], order_type='pickup')
        for u in (self.M, self.MGR):
            html = self.web(u).get('/orders/customer-care/payments/').content.decode()
            self.assertIn('id="sidebarOverlay"', html, u.username)                 # owner panel layout
            self.assertIn('href="/admin-panel/orders/"', html, u.username)        # its Orders link
            self.assertIn("processPayment('", html, u.username)                    # Pay button still there
            self.assertIn('id="paymentModal"', html, u.username)                   # Pay window still there
        html = self.web(self.CC).get('/orders/customer-care/payments/').content.decode()
        self.assertNotIn('id="sidebarOverlay"', html)
        self.assertIn("processPayment('", html)


from unittest import mock
from django.core.cache import cache
from accounts.models import Feature, RolePermissionSet, RestaurantSubscription
from accounts.permissions_defaults import DEFAULT_ROLE_FEATURES

PAY_PAGE = '/orders/customer-care/payments/'


class OwnerPaymentsOptionsTests(Base):
    """Receipt only when ticked (owner panel), and the "Owner Panel Payments" switches."""

    def web(self, u):
        c = Client()
        c.force_login(u)
        return c

    def order(self, who=None):
        r = self.api(who or self.C).post('/api/v1/orders/', {
            'items': [{'product_id': self.food.id, 'quantity': 1, 'price': 1000}], 'order_type': 'pickup'},
            format='json')
        self.assertEqual(r.status_code, 201, r.content)
        return Order.objects.get(pk=r.json()['order']['id'])

    def pay(self, user, o, **extra):
        body = {'amount': str(o.total_amount), 'payment_method': 'cash', **extra}
        with mock.patch('cashier.views.auto_print_receipt', return_value={'receipt_printed': True}) as printer:
            r = self.web(user).post(f'/cashier/process-payment/{o.id}/', json.dumps(body),
                                    content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content[:300])
        o.refresh_from_db()
        self.assertEqual(o.payment_status, 'paid')
        return printer.call_count

    # ---- receipt
    def test_owner_panel_has_unticked_receipt_box(self):
        for u in (self.M, self.MGR):
            html = self.web(u).get(PAY_PAGE).content.decode()
            self.assertIn('id="printReceipt"', html, u.username)
            self.assertNotIn('id="printReceipt" checked', html)
        cc = self.web(self.CC).get(PAY_PAGE).content.decode()
        self.assertNotIn('id="printReceipt"', cc)                  # customer care: prints as before

    def test_receipt_only_when_ticked(self):
        self.assertEqual(self.pay(self.M, self.order(), print_receipt=False), 0)    # box not ticked
        self.assertEqual(self.pay(self.MGR, self.order(), print_receipt=False), 0)
        self.assertEqual(self.pay(self.M, self.order(), print_receipt=True), 1)     # ticked
        self.assertEqual(self.pay(self.C, self.order()), 1)                          # cashier: unchanged
        self.assertEqual(self.pay(self.CC, self.order(self.CC)), 1)                  # customer care: unchanged

    # ---- system admin switch (per restaurant)
    def test_system_admin_can_switch_it_off_for_a_restaurant(self):
        sub = RestaurantSubscription.objects.get(restaurant_owner=self.M)
        sub.disabled_features.add(Feature.objects.get(slug='owner_payments'))
        cache.clear()
        for u in (self.M, self.MGR):
            c = self.web(u)
            panel = c.get('/admin-panel/orders/?period=all').content.decode()
            self.assertNotIn('href="/orders/customer-care/payments/"', panel, u.username)   # no menu link
            r = c.get(PAY_PAGE)
            self.assertEqual(r.status_code, 302, u.username)                                # page closed
        self.assertEqual(self.web(self.CC).get(PAY_PAGE).status_code, 200)                  # customer care unaffected
        self.assertEqual(self.pay(self.C, self.order()), 1)                                  # cashier still takes payment
        sub.disabled_features.clear()                                                        # switched back on
        cache.clear()
        self.assertEqual(self.web(self.M).get(PAY_PAGE).status_code, 200)

    def test_system_admin_module_screen_lists_it(self):
        self.assertTrue(Feature.objects.filter(slug='owner_payments', category='payments').exists())

    # ---- owner switch for managers
    def test_owner_can_switch_it_off_for_managers(self):
        rps, _ = RolePermissionSet.objects.get_or_create(owner=self.M, role_name='manager')
        rps.features.set(Feature.objects.filter(slug__in=[s for s in DEFAULT_ROLE_FEATURES['manager']
                                                          if s != 'owner_payments']))
        cache.clear()
        self.assertEqual(self.web(self.MGR).get(PAY_PAGE).status_code, 302)
        self.assertNotIn('href="/orders/customer-care/payments/"',
                         self.web(self.MGR).get('/admin-panel/orders/?period=all').content.decode())
        self.assertEqual(self.web(self.M).get(PAY_PAGE).status_code, 200)                   # owner still has it

    def test_new_restaurants_managers_have_it_by_default(self):
        self.assertIn('owner_payments', DEFAULT_ROLE_FEATURES['manager'])
        self.assertEqual(self.web(self.MGR).get(PAY_PAGE).status_code, 200)

    # ---- order details: who took it, who was paid
    def test_order_window_shows_who_took_it_and_who_was_paid(self):
        o = self.order(self.C)                                                    # cashier "Cash"
        self.pay(self.MGR, o, print_receipt=False)                                # manager "Mgr" receives it
        for u in (self.M, self.MGR):
            r = self.web(u).get(f'/admin-panel/orders/view/{o.id}/')
            html = r.json()['html']
            self.assertIn('Taken by:', html)
            self.assertIn('Cash', html); self.assertIn('(Cashier)', html)         # who took the order
            self.assertIn('Received by', html); self.assertIn('Mgr', html)       # who received the money
            self.assertIn('(Manager)', html)
            self.assertNotIn('Customer:', html)                                   # a cashier is not "the customer"

    def test_order_window_customer_order(self):
        r = self.api(self.cust).post('/api/v1/orders/', {
            'items': [{'product_id': self.food.id, 'quantity': 1, 'price': 1000}], 'order_type': 'dine-in',
            'table_id': self.T.id, 'restaurant_id': self.R.id}, format='json', HTTP_X_RESTAURANT_ID=str(self.R.id))
        o = Order.objects.get(pk=r.json()['order']['id'])
        html = self.web(self.M).get(f'/admin-panel/orders/view/{o.id}/').json()['html']
        self.assertIn('Customer:', html)
        self.assertIn('(ordered by the customer)', html)

    def test_view_button_opens_owner_window_in_panel(self):
        o = self.order(self.C)
        html = self.web(self.M).get(PAY_PAGE).content.decode()
        self.assertIn(f'onclick="viewOrder({o.id})"', html)
        self.assertNotIn(f'href="/orders/order/{o.id}/"', html)                  # not the customer page
        self.assertIn('id="orderViewModal"', html)
        cc = self.web(self.CC).get(PAY_PAGE).content.decode()                     # customer care: unchanged
        self.assertNotIn('viewOrder(', cc.split('function viewOrder')[0])

    def test_pay_window_explains_missing_method_and_blocks_double_click(self):
        for u in (self.M, self.CC):
            html = self.web(u).get(PAY_PAGE).content.decode()
            self.assertIn('Choose how the customer paid', html)                   # lasting message, not a bubble
            self.assertIn('id="submitPaymentBtn"', html)
            self.assertIn('if (sendBtn.disabled) return;', html)                  # one payment per click

    def test_page_scripts_cannot_remove_the_pay_window_box(self):
        """The owner panel closes success/info alerts after 5 s; the Pay window's "Order #" box
        must not be one (it was, so Pay failed with "Cannot set properties of null")."""
        import re
        html = self.web(self.M).get(PAY_PAGE).content.decode()
        box = html[:html.index('id="modalOrderNumber"')].rsplit('<div', 1)[1]
        self.assertNotIn('alert', box)
        self.assertIn("querySelectorAll('.alert-dismissible.alert-success, .alert-dismissible.alert-info')", html)
        self.assertIsNone(re.search(r"querySelectorAll\('\.alert-success, \.alert-info'\)", html))


class CustomerCareRecentOrdersTests(Base):
    def test_recent_orders_are_today_only(self):
        from datetime import timedelta
        from django.utils import timezone
        mk = lambda n: Order.objects.create(order_number=n, table_info=self.T, ordered_by=self.CC, status='pending',
                                            total_amount=D('1000.00'))
        old, new = mk('CC-OLD-1'), mk('CC-NEW-1')
        Order.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=1))
        c = Client(); c.force_login(self.CC)
        r = c.get('/orders/customer-care/')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('CC-NEW-1', html)
        self.assertNotIn('CC-OLD-1', html)
        Order.objects.filter(pk=new.pk).update(created_at=timezone.now() - timedelta(days=1))
        self.assertIn('No orders today', c.get('/orders/customer-care/').content.decode())


class RecentOrdersTodayOnlyTests(Base):
    """Every "recent orders" list shows today's orders only (customer care dashboard has its own test)."""

    def make(self, num, days_ago, who=None):
        from datetime import timedelta
        from django.utils import timezone
        o = Order.objects.create(order_number=num, table_info=self.T, ordered_by=who or self.C, status='pending',
                                 total_amount=D('1000.00'))
        if days_ago:
            Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return o

    def page(self, user, url):
        c = Client(); c.force_login(user)
        r = c.get(url)
        self.assertEqual(r.status_code, 200, (url, r.status_code))
        return r.content.decode()

    def test_owner_home_dashboard(self):
        self.make('RT-OLD-1', 2); self.make('RT-NEW-1', 0)
        html = self.page(self.M, '/restaurant/owner-dashboard/')
        self.assertIn('RT-NEW-1', html)
        self.assertNotIn('RT-OLD-1', html)

    def test_branch_page(self):
        old = self.make('RT-OLD-2', 3); new = self.make('RT-NEW-2', 0)
        html = self.page(self.M, f'/admin-panel/branch/{self.R.id}/detail/')
        self.assertIn(f'#{new.id:05d}', html)                    # the branch page shows the order id
        self.assertNotIn(f'#{old.id:05d}', html)

    def test_customer_care_profile(self):
        self.make('RT-OLD-3', 1, who=self.CC); self.make('RT-NEW-3', 0, who=self.CC)
        old = Order.objects.get(order_number='RT-OLD-3'); new = Order.objects.get(order_number='RT-NEW-3')
        html = self.page(self.CC, '/accounts/profile/')
        self.assertIn(f'Order #{new.id}', html)
        self.assertNotIn(f'Order #{old.id}', html)
