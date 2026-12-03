"""
Print Day Summary: the day's orders with total, paid and unpaid.
- owner always; manager by default; cashier / customer care only when the owner allows it;
- numbers: paid, part-paid and unpaid orders; cancelled orders and staff meals never in the money;
- only this restaurant's orders of today;
- the app gets the numbers (Bluetooth) or asks the server to print on the receipt printer.

Run:  python manage.py test orders.tests_day_summary
"""
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from datetime import timedelta
from decimal import Decimal as D

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from accounts.models import Feature, RolePermissionSet
from accounts.permissions_defaults import DEFAULT_ROLE_FEATURES
from cashier.models import Payment
from orders.models import Order, OrderItem
from orders.models_printjob import PrintJob
from orders.tests_staff_meals import Base

URL = '/api/v1/reports/day-summary/'


class DaySummaryTests(Base):
    def setUp(self):
        super().setUp()
        self.n = 0

    def allow_summary(self, role_name):
        rps, _ = RolePermissionSet.objects.get_or_create(owner=self.M, role_name=role_name)
        if not rps.features.exists():
            rps.features.set(Feature.objects.filter(slug__in=DEFAULT_ROLE_FEATURES.get(role_name, [])))
        rps.features.add(Feature.objects.get(slug='print_day_summary'))
        cache.clear()

    def make(self, total, status='served', payment_status='unpaid', paid=(), owner_table=True, days_ago=0, who=None):
        self.n += 1
        o = Order.objects.create(order_number=f'DS-{self.n}', table_info=self.T if owner_table else None,
                                 ordered_by=who or self.C, status=status, payment_status=payment_status,
                                 order_type='dine-in' if owner_table else 'pickup', total_amount=D(total),
                                 restaurant_owner=self.M if owner_table else self.other)
        OrderItem.objects.create(order=o, product=self.food, quantity=1, unit_price=D(total))
        for amount, method, voided in paid:
            Payment.objects.create(order=o, amount=D(amount), payment_method=method, processed_by=self.C,
                                   is_voided=voided)
        if days_ago:
            Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return o

    # ---- permission
    def test_who_may_print(self):
        self.assertEqual(self.api(self.M).get(URL).status_code, 200)          # owner always
        self.assertEqual(self.api(self.MGR).get(URL).status_code, 200)        # manager by default
        self.assertEqual(self.api(self.C).get(URL).status_code, 403)          # cashier: not yet
        self.assertEqual(self.api(self.CC).get(URL).status_code, 403)         # customer care: not yet
        self.assertEqual(self.api(self.K).get(URL).status_code, 403)          # kitchen: never
        self.assertIs(self.api(self.C).get('/api/v1/auth/me/').json()['can_print_day_summary'], False)
        self.assertIs(self.api(self.M).get('/api/v1/auth/me/').json()['can_print_day_summary'], True)
        self.allow_summary('cashier')
        self.allow_summary('customer_care')
        self.assertEqual(self.api(self.C).get(URL).status_code, 200)
        self.assertEqual(self.api(self.CC).get(URL).status_code, 200)
        self.assertIs(self.api(self.C).get('/api/v1/auth/me/').json()['can_print_day_summary'], True)
        self.assertEqual(self.api(self.K).get(URL).status_code, 403)

    def test_system_admin_can_switch_it_off(self):
        from accounts.models import RestaurantSubscription
        RestaurantSubscription.objects.get(restaurant_owner=self.M).disabled_features.add(
            Feature.objects.get(slug='print_day_summary'))
        cache.clear()
        self.assertEqual(self.api(self.M).get(URL).status_code, 403)

    # ---- numbers
    def test_numbers(self):
        self.make('1000.00', payment_status='paid', paid=[('1000.00', 'cash', False)])
        self.make('2000.00', payment_status='partial', paid=[('500.00', 'card', False), ('300.00', 'cash', True)])
        self.make('3000.00')                                                     # unpaid
        self.make('4000.00', status='cancelled')                                 # not counted
        sm = self.make('700.00', payment_status='staff_meal')                     # not sales
        self.make('9000.00', days_ago=1)                                          # yesterday
        self.make('8000.00', owner_table=False, who=self.other_staff)             # another restaurant
        s = self.api(self.M).get(URL).json()
        self.assertEqual(s['order_count'], 3)
        self.assertEqual((s['total'], s['paid'], s['unpaid']), (6000.0, 1500.0, 4500.0))
        self.assertEqual((s['paid_count'], s['partial_count'], s['unpaid_count']), (1, 1, 1))
        self.assertEqual(s['cancelled_count'], 1)
        self.assertEqual((s['staff_meal_count'], s['staff_meal_value']), (1, 700.0))
        self.assertEqual({m['method']: m['amount'] for m in s['by_method']}, {'cash': 1000.0, 'card': 500.0})
        self.assertNotIn(sm.order_number, [r['order_number'] for r in s['orders']])
        partial = [r for r in s['orders'] if r['payment_status'] == 'partial'][0]
        self.assertEqual((partial['paid'], partial['balance']), (500.0, 1500.0))

    def test_slip_text(self):
        from orders.day_summary import build_day_summary, summary_text
        self.make('1000.00', payment_status='paid', paid=[('1000.00', 'cash', False)])
        self.make('2500.00')
        text = summary_text(build_day_summary(self.M), printed_by='Neema')
        self.assertIn('DAY SUMMARY', text)
        self.assertIn('TOTAL SALES:', text); self.assertIn('3,500.00', text)
        self.assertIn('UNPAID:', text); self.assertIn('2,500.00', text)
        self.assertTrue(all(len(line) <= 48 for line in text.splitlines()), text)
        self.assertTrue(text.isascii())

    # ---- print on the receipt printer (Print Client)
    @override_settings(USE_PRINT_QUEUE=True)
    def test_print_through_print_client(self):
        self.make('1000.00')
        self.allow_summary('cashier')
        r = self.api(self.C).post(URL + 'print/')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()['success'])
        job = PrintJob.objects.get(job_type='day_summary')
        self.assertEqual(job.restaurant, self.M)
        self.assertIn('DAY SUMMARY', job.content)
        self.assertEqual(self.api(self.CC).post(URL + 'print/').status_code, 403)   # not allowed yet

    # ---- never to anyone the reports are hidden from (final review)
    def test_hidden_reports_hide_the_summary(self):
        from accounts.models import RestaurantSubscription
        rps, _ = RolePermissionSet.objects.get_or_create(owner=self.M, role_name='manager')
        rps.features.set(Feature.objects.filter(slug__in=[s for s in DEFAULT_ROLE_FEATURES['manager'] if s != 'view_reports']))
        cache.clear()
        self.assertEqual(self.api(self.MGR).get(URL).status_code, 403)          # owner hid reports from managers
        self.assertEqual(self.api(self.M).get(URL).status_code, 200)
        self.allow_summary('cashier')
        RestaurantSubscription.objects.get(restaurant_owner=self.M).disabled_features.add(
            Feature.objects.get(slug='view_reports'))
        cache.clear()
        self.assertEqual(self.api(self.M).get(URL).status_code, 403)            # admin switched reports off
        self.assertEqual(self.api(self.C).get(URL).status_code, 403)

    def test_migration_rules(self):
        """0035: managers who see reports get it; restaurants with reports switched off get it off."""
        import importlib
        mig = importlib.import_module('accounts.migrations.0035_print_day_summary_feature')
        from django.apps import apps as real_apps
        from accounts.models import RestaurantSubscription
        f = Feature.objects.get(slug='print_day_summary')
        with_reports = RolePermissionSet.objects.create(owner=self.M, role_name='manager')
        with_reports.features.set(Feature.objects.filter(slug__in=['view_reports', 'view_orders']))
        without = RolePermissionSet.objects.create(owner=self.other, role_name='manager')
        without.features.set(Feature.objects.filter(slug__in=['view_orders']))
        sub = RestaurantSubscription.objects.get(restaurant_owner=self.other)
        sub.disabled_features.add(Feature.objects.get(slug='view_reports'))
        mig.add_feature(real_apps, None)
        self.assertTrue(with_reports.features.filter(pk=f.pk).exists())
        self.assertFalse(without.features.filter(pk=f.pk).exists())
        self.assertTrue(sub.disabled_features.filter(pk=f.pk).exists())
        self.assertFalse(RestaurantSubscription.objects.get(restaurant_owner=self.M).disabled_features.filter(pk=f.pk).exists())


class WebDaySummaryTests(DaySummaryTests):
    """Website "Print Day Summary": same permission and numbers as the app."""

    def web(self, user):
        from django.test import Client
        c = Client()
        c.force_login(user)
        return c

    def test_button_only_for_allowed(self):
        self.assertIn('id="daySummaryBtn"', self.web(self.M).get('/orders/customer-care/payments/').content.decode())
        self.assertIn('id="daySummaryBtn"', self.web(self.MGR).get('/orders/customer-care/payments/').content.decode())
        self.assertNotIn('id="daySummaryBtn"', self.web(self.C).get('/cashier/').content.decode())
        self.assertNotIn('id="daySummaryBtn"', self.web(self.CC).get('/orders/customer-care/payments/').content.decode())
        self.allow_summary('cashier')
        self.allow_summary('customer_care')
        cashier_page = self.web(self.C).get('/cashier/').content.decode()
        self.assertIn('id="daySummaryBtn"', cashier_page)
        self.assertEqual(cashier_page.count('onclick="printDaySummary(this)"'), 2)           # wide and narrow screens
        self.assertIn('id="daySummaryBtn"', self.web(self.CC).get('/orders/customer-care/payments/').content.decode())

    def test_print_view(self):
        self.make('1000.00', payment_status='paid', paid=[('1000.00', 'cash', False)])
        self.make('2500.00')
        r = self.web(self.M).get('/orders/day-summary/')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('DAY SUMMARY', html)
        self.assertIn('3,500.00', html)
        self.assertIn('window.print()', html)
        self.assertEqual(self.web(self.C).get('/orders/day-summary/').status_code, 302)       # cashier not allowed yet

    @override_settings(USE_PRINT_QUEUE=True)
    def test_print_client_running_or_not(self):
        from orders.printing import mark_print_client_seen
        self.make('1000.00')
        cache.clear()
        r = self.web(self.M).post('/orders/day-summary/print/', '{}', content_type='application/json')
        self.assertEqual(r.json(), {'success': True, 'sent': False})                          # no Print Client: print window
        self.assertFalse(PrintJob.objects.filter(job_type='day_summary').exists())             # nothing left to print later
        mark_print_client_seen(self.M.pk)
        r = self.web(self.M).post('/orders/day-summary/print/', '{}', content_type='application/json')
        self.assertTrue(r.json()['sent'])
        job = PrintJob.objects.get(job_type='day_summary')
        self.assertIn('DAY SUMMARY', job.content)
        self.assertEqual(self.web(self.C).post('/orders/day-summary/print/', '{}', content_type='application/json').status_code, 403)
