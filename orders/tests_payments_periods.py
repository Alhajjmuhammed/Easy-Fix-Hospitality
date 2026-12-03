"""
Payments page periods, same as the sales report: Today, Weekly (last 7 days), Monthly,
Yearly, All Time, Custom Range (From / To), 50 orders a page.

Run:  python manage.py test orders.tests_payments_periods
"""
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from datetime import timedelta
from decimal import Decimal as D

from django.test import Client
from django.utils import timezone

from orders.models import Order
from orders.tests_staff_meals import Base

PAGE = '/orders/customer-care/payments/'


class PaymentsPeriodTests(Base):
    def setUp(self):
        super().setUp()
        self.c = Client()
        self.c.force_login(self.M)
        now = timezone.localtime(timezone.now())
        self.today = now.date()

        def mk(num, days_ago):
            o = Order.objects.create(order_number=num, table_info=self.T, ordered_by=self.C, status='served',
                                     total_amount=D('1000.00'))
            Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
            return o
        mk('P-TODAY', 0)
        mk('P-3DAYS', 3)
        mk('P-40DAYS', 40)
        mk('P-400DAYS', 400)

    def shown(self, **params):
        html = self.c.get(PAGE, params).content.decode()
        return {n for n in ('P-TODAY', 'P-3DAYS', 'P-40DAYS', 'P-400DAYS') if n in html}

    def test_periods(self):
        self.assertEqual(self.shown(), {'P-TODAY'})                                     # default: today
        self.assertEqual(self.shown(period='today'), {'P-TODAY'})
        self.assertEqual(self.shown(period='weekly'), {'P-TODAY', 'P-3DAYS'})
        self.assertEqual(self.shown(period='all'), {'P-TODAY', 'P-3DAYS', 'P-40DAYS', 'P-400DAYS'})
        monthly = self.shown(period='monthly')
        self.assertIn('P-TODAY', monthly)
        self.assertNotIn('P-40DAYS', monthly)
        self.assertNotIn('P-400DAYS', self.shown(period='yearly'))

    def test_custom_range(self):
        d = lambda days: (self.today - timedelta(days=days)).isoformat()
        self.assertEqual(self.shown(period='custom', from_date=d(45), to_date=d(30)), {'P-40DAYS'})
        self.assertEqual(self.shown(period='custom', from_date=d(5), to_date=d(0)), {'P-TODAY', 'P-3DAYS'})
        self.assertEqual(self.shown(period='custom', from_date='not-a-date'),
                         {'P-TODAY', 'P-3DAYS', 'P-40DAYS', 'P-400DAYS'})                 # bad date ignored
        self.assertEqual(self.shown(period='nonsense'), {'P-TODAY'})                    # unknown period = today
        r = self.c.get(PAGE, {'period': 'custom', 'to_date': '9999-12-31'})              # far future: no crash
        self.assertEqual(r.status_code, 200)

    def test_pages_of_50(self):
        for i in range(60):
            Order.objects.create(order_number=f'BULK-{i:03d}', table_info=self.T, ordered_by=self.C,
                                 status='served', total_amount=D('10.00'))
        p1 = self.c.get(PAGE, {'period': 'today'}).content.decode()
        self.assertEqual(p1.count('class="form-check-input bulk-pick"'), 50)
        self.assertIn('page=2', p1)
        self.assertIn('period=today', p1.split('page=2')[0][-200:])                       # filters kept on the link
        p2 = self.c.get(PAGE, {'period': 'today', 'page': 2}).content.decode()
        self.assertEqual(p2.count('class="form-check-input bulk-pick"'), 11)              # 61 today = 50 + 11
        self.assertEqual(self.c.get(PAGE, {'page': 999}).status_code, 200)                # out of range: last page

    def test_customer_care_still_own_orders_only(self):
        Order.objects.create(order_number='P-CC-MINE', table_info=self.T, ordered_by=self.CC, status='served',
                             total_amount=D('5.00'))
        c = Client(); c.force_login(self.CC)
        html = c.get(PAGE, {'period': 'all'}).content.decode()
        self.assertIn('P-CC-MINE', html)
        self.assertNotIn('P-TODAY', html)
