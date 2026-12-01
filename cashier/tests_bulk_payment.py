"""
Owner panel "Pay selected": pay the whole remaining balance of several orders at once.
- each order gets its own payment for exactly what it still owes (part-paid orders too);
- orders become paid and their tables are freed;
- all or nothing: one order that can't be paid (already paid, cancelled, staff meal,
  another restaurant's) means nothing is charged;
- owners and managers only, with the Payments permissions; receipts only when ticked.

Run:  python manage.py test cashier.tests_bulk_payment
"""
import json
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from decimal import Decimal as D
from unittest import mock

from django.core.cache import cache
from django.test import Client

from accounts.models import Feature, RestaurantSubscription
from cashier.models import Payment
from orders.models import Order, OrderItem
from restaurant.models import TableInfo
from orders.tests_staff_meals import Base

URL = '/cashier/process-bulk-payment/'
PAGE = '/orders/customer-care/payments/'


class BulkPaymentTests(Base):
    def setUp(self):
        super().setUp()
        self.n = 0
        self.T2 = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='T2')

    def order(self, total='1000.00', table=None, status='served', payment_status='unpaid', who=None):
        self.n += 1
        t = table or self.T
        o = Order.objects.create(order_number=f'BP-{self.n}', table_info=t, ordered_by=who or self.C,
                                 status=status, payment_status=payment_status, total_amount=D(total))
        OrderItem.objects.create(order=o, product=self.food, quantity=1, unit_price=D(total))
        if t and status not in ('cancelled',):
            TableInfo.objects.filter(pk=t.pk).update(is_available=False)
        return o

    def web(self, u):
        c = Client()
        c.force_login(u)
        return c

    def pay(self, user, orders, method='cash', print_receipt=False):
        with mock.patch('cashier.views.auto_print_receipt', return_value={'receipt_printed': True}) as printer:
            with self.captureOnCommitCallbacks(execute=True):
                r = self.web(user).post(URL, json.dumps({'order_ids': [o.id for o in orders], 'payment_method': method,
                                                         'print_receipt': print_receipt}),
                                        content_type='application/json')
        return r, printer.call_count

    def test_pays_each_order_its_remaining_balance(self):
        a = self.order('1000.00')
        b = self.order('2500.00', table=self.T2)
        c = self.order('4000.00', table=self.T2, payment_status='partial')
        Payment.objects.create(order=c, amount=D('1500.00'), payment_method='cash', processed_by=self.C)
        r, printed = self.pay(self.M, [a, b, c])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()['paid_count'], r.json()['total']), (3, 6000.0))       # 1000 + 2500 + 2500 left
        for o, amount in ((a, D('1000.00')), (b, D('2500.00')), (c, D('2500.00'))):
            o.refresh_from_db()
            self.assertEqual(o.payment_status, 'paid')
            self.assertEqual(Payment.objects.filter(order=o, processed_by=self.M).get().amount, amount)
        self.T.refresh_from_db(); self.T2.refresh_from_db()
        self.assertTrue(self.T.is_available and self.T2.is_available)                      # tables freed
        self.assertEqual(printed, 0)                                                       # no receipt unless ticked

    def test_receipts_when_ticked(self):
        a, b = self.order(), self.order(table=self.T2)
        r, printed = self.pay(self.MGR, [a, b], method='card', print_receipt=True)          # manager too
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(printed, 2)
        self.assertEqual(set(Payment.objects.filter(order__in=[a, b]).values_list('payment_method', flat=True)), {'card'})

    def test_all_or_nothing(self):
        good = self.order()
        for bad in (self.order(payment_status='paid'), self.order(status='cancelled'),
                    self.order(payment_status='staff_meal')):
            if bad.payment_status == 'paid':
                Payment.objects.create(order=bad, amount=bad.total_amount, payment_method='cash', processed_by=self.C)
            r, _ = self.pay(self.M, [good, bad])
            self.assertEqual(r.status_code, 400, r.content)
            self.assertIn(bad.order_number, r.json()['error'])
            self.assertIn('othing', r.json()['error'])                                    # "Nothing was charged"
            good.refresh_from_db()
            self.assertEqual(good.payment_status, 'unpaid')
            self.assertFalse(Payment.objects.filter(order=good).exists())

    def test_other_restaurant_order_refused(self):
        mine = self.order()
        theirs = Order.objects.create(order_number='OTHER-1', table_info=None, ordered_by=self.other_staff,
                                      order_type='pickup', status='served', total_amount=D('500.00'),
                                      restaurant_owner=self.other)
        r, _ = self.pay(self.M, [mine, theirs])
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Payment.objects.exists())

    def test_who_may_use_it(self):
        o = self.order()
        for u in (self.C, self.CC, self.K, self.cust):
            r, _ = self.pay(u, [o])
            self.assertEqual(r.status_code, 403, u.username)
        RestaurantSubscription.objects.get(restaurant_owner=self.M).disabled_features.add(
            Feature.objects.get(slug='owner_payments'))
        cache.clear()
        r, _ = self.pay(self.M, [o])
        self.assertEqual(r.status_code, 403)                                               # admin switched Payments off
        self.assertFalse(Payment.objects.exists())

    def test_bad_requests(self):
        o = self.order()
        for body in ({'order_ids': [], 'payment_method': 'cash'}, {'order_ids': [o.id]},
                     {'order_ids': [o.id], 'payment_method': 'loyalty'}, {'order_ids': ['x'], 'payment_method': 'cash'},
                     {'order_ids': list(range(1, 102)), 'payment_method': 'cash'}):
            r = self.web(self.M).post(URL, json.dumps(body), content_type='application/json')
            self.assertEqual(r.status_code, 400, (body, r.content))
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(self.web(self.M).get(URL).status_code, 405)

    def test_page_boxes(self):
        payable = self.order()
        paid = self.order(payment_status='paid', table=self.T2)
        Payment.objects.create(order=paid, amount=paid.total_amount, payment_method='cash', processed_by=self.C)
        cancelled = self.order(status='cancelled', table=self.T2)
        html = self.web(self.M).get(PAGE).content.decode()
        self.assertIn('id="bulkPayBtn"', html)
        self.assertIn(f'class="form-check-input bulk-pick" value="{payable.id}"', html)
        self.assertNotIn(f'bulk-pick" value="{paid.id}"', html)
        self.assertNotIn(f'bulk-pick" value="{cancelled.id}"', html)
        cc_order = self.order(who=self.CC)
        cc = self.web(self.CC).get(PAGE).content.decode()                                # customer care: unchanged
        self.assertNotIn('id="bulkPayBtn"', cc)
        self.assertNotIn('bulk-pick" value=', cc)
