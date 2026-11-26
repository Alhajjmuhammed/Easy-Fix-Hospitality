"""
Reprint checks: receipts and station tickets (KOT/BOT/buffet/service) printed again from the
web pages or the app are marked "REPRINT - COPY" (the kitchen must not cook an order twice; a
copy is never a second original receipt), voided payments and cancelled orders cannot be
reprinted, and nobody can reprint another restaurant's receipts or tickets.

Run:  python manage.py test orders.tests_reprint
"""
import sys
if sys.version_info >= (3, 14):  # Django 4.2 test client can't copy template contexts on 3.14
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

import datetime
from decimal import Decimal as D
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, Client
from rest_framework.authtoken.models import Token

from accounts.models import Role, User, RestaurantSubscription
from restaurant.models_restaurant import Restaurant
from restaurant.models import TableInfo, MainCategory, SubCategory, Product
from orders.models import Order, OrderItem
from orders.models_printjob import PrintJob
from cashier.models import Payment

PW = 'Reprint-Strong-pw-4821!'


def role(name):
    return Role.objects.get_or_create(name=name)[0]


class Tenant:
    def __init__(self, tag):
        mk = lambda u, r, **kw: User.objects.create_user(f'{tag}_{u}', password=PW, role=role(r),
                                                         email=f'{tag}_{u}@x.test', **kw)
        self.owner = mk('own', 'owner', restaurant_name=f'{tag} R')
        self.cashier = mk('cash', 'cashier', owner=self.owner)
        self.kitchen = mk('kit', 'kitchen', owner=self.owner)
        self.bar = mk('bar', 'bar', owner=self.owner)
        self.r = Restaurant.objects.create(
            name=f'{tag} R', address='a', main_owner=self.owner, branch_owner=self.owner,
            is_main_restaurant=True, qr_code=f'RPQR{tag}', menu_qr_code=f'RPMENU{tag}', subscription_plan='SINGLE')
        today = datetime.date.today()
        RestaurantSubscription.objects.create(
            restaurant_owner=self.owner, subscription_start_date=today - datetime.timedelta(days=1),
            subscription_end_date=today + datetime.timedelta(days=30))
        self.table = TableInfo.objects.create(restaurant=self.r, owner=self.owner, tbl_no=f'T{tag}')
        cat = MainCategory.objects.create(restaurant=self.r, owner=self.owner, name=f'{tag}Cat')
        sub = SubCategory.objects.create(main_category=cat, name=f'{tag}Sub')
        self.food = Product.objects.create(name=f'{tag}Chips', description='d', main_category=cat, sub_category=sub,
                                           price=D('100.00'), available_in_stock=50, station='kitchen')
        self.drink = Product.objects.create(name=f'{tag}Soda', description='d', main_category=cat, sub_category=sub,
                                            price=D('50.00'), available_in_stock=50, station='bar')
        self.n = 0

    def order(self, status='confirmed'):
        self.n += 1
        o = Order.objects.create(order_number=f'{self.owner.username}-{self.n}', table_info=self.table,
                                 ordered_by=self.cashier, status=status, total_amount=D('150.00'))
        OrderItem.objects.create(order=o, product=self.food, quantity=1, unit_price=self.food.price)
        OrderItem.objects.create(order=o, product=self.drink, quantity=1, unit_price=self.drink.price)
        return o

    def paid(self, voided=False):
        o = self.order(status='served')
        p = Payment.objects.create(order=o, amount=D('150.00'), payment_method='cash',
                                   processed_by=self.cashier, is_voided=voided)
        return o, p


class ReprintTests(TestCase):
    def setUp(self):
        cache.clear()
        self._p = [mock.patch('orders.push.send_push'),
                   mock.patch('orders.push._in_background', lambda fn, *a: None)]
        for p in self._p:
            p.start()
        self.A = Tenant('ra')
        self.B = Tenant('rb')

    def tearDown(self):
        for p in self._p:
            p.stop()
        cache.clear()

    def app(self, user):
        return {'HTTP_AUTHORIZATION': f'Token {Token.objects.get_or_create(user=user)[0].key}'}

    def web(self, user):
        c = Client()
        c.force_login(user)
        return c

    # ------------------------------------------------------------------ receipts (app → queue)
    def test_app_receipt_reprint_is_marked_copy(self):
        _, p = self.A.paid()
        from orders.printing import auto_print_receipt
        auto_print_receipt(p)                                        # the original, at payment
        r = Client().post(f'/api/v1/payments/{p.id}/reprint/', **self.app(self.A.cashier))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json().get('success'))
        jobs = list(PrintJob.objects.filter(payment=p, job_type='receipt').order_by('id'))
        self.assertEqual(len(jobs), 2)
        self.assertNotIn('REPRINT', jobs[0].content)
        self.assertIn('REPRINT - COPY', jobs[1].content)
        self.assertIn('DUPLICATE OF RECEIPT #%06d' % p.id, jobs[1].content)

    def test_app_voided_payment_cannot_be_reprinted(self):
        _, p = self.A.paid(voided=True)
        r = Client().post(f'/api/v1/payments/{p.id}/reprint/', **self.app(self.A.cashier))
        self.assertEqual(r.status_code, 400)
        self.assertIn('voided', r.json()['error'])
        self.assertFalse(PrintJob.objects.filter(payment=p).exists())

    def test_app_cannot_reprint_other_restaurants_receipt(self):
        _, p = self.B.paid()
        r = Client().post(f'/api/v1/payments/{p.id}/reprint/', **self.app(self.A.cashier))
        self.assertEqual(r.status_code, 404)
        self.assertFalse(PrintJob.objects.filter(payment=p).exists())

    def test_app_receipt_data_tells_the_app_a_payment_was_voided(self):
        _, p = self.A.paid(voided=True)
        r = Client().get(f'/api/v1/payments/{p.id}/receipt/', **self.app(self.A.cashier))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()['payment']['is_voided'])

    # ------------------------------------------------------------------ station tickets (app → queue)
    def test_first_station_print_is_plain_second_is_marked_reprint(self):
        o = self.A.order()
        url = f'/api/v1/orders/{o.id}/print-station-ticket/'
        r1 = Client().post(url, **self.app(self.A.kitchen))
        r2 = Client().post(url, **self.app(self.A.kitchen))
        self.assertTrue(r1.json().get('success'), r1.content)
        self.assertTrue(r2.json().get('success'), r2.content)
        jobs = list(PrintJob.objects.filter(order=o, job_type='kot').order_by('id'))
        self.assertEqual(len(jobs), 2)
        self.assertNotIn('REPRINT', jobs[0].content)
        self.assertIn('REPRINT - COPY', jobs[1].content)
        self.assertIn('DO NOT PREPARE AGAIN', jobs[1].content)
        self.assertIn(self.A.food.name, jobs[1].content)
        self.assertNotIn(self.A.drink.name, jobs[1].content)          # kitchen ticket: kitchen items only

    def test_reprint_after_automatic_ticket_is_marked(self):
        o = self.A.order()
        from orders.printing import create_print_job, _generate_bot_content
        create_print_job(self.A.owner, 'bot', _generate_bot_content(o), order=o)   # the automatic one
        r = Client().post(f'/api/v1/orders/{o.id}/print-station-ticket/', **self.app(self.A.bar))
        self.assertTrue(r.json().get('success'), r.content)
        last = PrintJob.objects.filter(order=o, job_type='bot').order_by('-id').first()
        self.assertIn('REPRINT - COPY', last.content)

    def test_station_ticket_refused_for_cancelled_order_and_other_restaurant(self):
        o = self.A.order(status='cancelled')
        r = Client().post(f'/api/v1/orders/{o.id}/print-station-ticket/', **self.app(self.A.kitchen))
        self.assertEqual(r.status_code, 400)
        other = self.B.order()
        r = Client().post(f'/api/v1/orders/{other.id}/print-station-ticket/', **self.app(self.A.kitchen))
        self.assertEqual(r.status_code, 404)
        self.assertFalse(PrintJob.objects.exists())

    # ------------------------------------------------------------------ web pages
    def test_web_receipt_reprint_page_is_marked_copy(self):
        _, p = self.A.paid()
        r = self.web(self.A.cashier).get(f'/cashier/reprint/{p.id}/')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('REPRINT - COPY', html)
        self.assertIn('Duplicate of receipt #%06d' % p.id, html)
        # the original receipt page is not marked
        r = self.web(self.A.cashier).get(f'/cashier/receipt/{p.id}/')
        if r.status_code == 200:
            self.assertNotIn('REPRINT - COPY', r.content.decode())

    def test_web_voided_and_foreign_receipts_refused(self):
        _, voided = self.A.paid(voided=True)
        r = self.web(self.A.cashier).get(f'/cashier/reprint/{voided.id}/')
        self.assertEqual(r.status_code, 302)
        _, foreign = self.B.paid()
        r = self.web(self.A.cashier).get(f'/cashier/reprint/{foreign.id}/')
        self.assertEqual(r.status_code, 404)

    def test_web_station_reprints_marked_and_cancelled_refused(self):
        o = self.A.order()
        for path, user in (('kot', self.A.kitchen), ('bot', self.A.bar)):
            r = self.web(user).get(f'/orders/{path}/reprint/{o.id}/')
            self.assertEqual(r.status_code, 200, path)
            self.assertIn('REPRINT - COPY', r.content.decode(), path)
            self.assertIn('Already sent - do not prepare again', r.content.decode(), path)
        cancelled = self.A.order(status='cancelled')
        r = self.web(self.A.kitchen).get(f'/orders/kot/reprint/{cancelled.id}/')
        self.assertEqual(r.status_code, 302)
        foreign = self.B.order()
        r = self.web(self.A.kitchen).get(f'/orders/kot/reprint/{foreign.id}/')
        self.assertEqual(r.status_code, 404)

    # ------------------------------------------------------------------ same printer as the original
    def test_web_receipt_reprint_goes_to_the_receipt_printer(self):
        _, p = self.A.paid()
        r = self.web(self.A.cashier).get(f'/cashier/reprint/{p.id}/')
        self.assertEqual(r.status_code, 200)
        job = PrintJob.objects.get(payment=p, job_type='receipt')
        self.assertIn('REPRINT - COPY', job.content)
        self.assertIn('DUPLICATE OF RECEIPT', job.content)

    def test_web_ticket_reprint_goes_straight_to_the_station_printer_no_print_window(self):
        for auto in (True, False):   # whatever the automatic-print setting is
            Restaurant.objects.filter(pk=self.A.r.pk).update(auto_print_kot=auto)
            o = self.A.order()
            r = self.web(self.A.kitchen).get(f'/orders/kot/reprint/{o.id}/')
            self.assertEqual(r.status_code, 200)
            html = r.content.decode()
            job = PrintJob.objects.get(order=o, job_type='kot')
            self.assertIn('REPRINT - COPY', job.content)
            self.assertIn('Copy sent to the station printer', html)
            onload = html.split('setTimeout(function() {')[1][:120]
            self.assertNotIn('window.print();', onload, 'no browser print window on reprint')

    def test_swahili_reprint_marks(self):
        self.A.kitchen.language = 'sw'
        self.A.kitchen.save(update_fields=['language'])
        o = self.A.order()
        r = self.web(self.A.kitchen).get(f'/orders/kot/reprint/{o.id}/', HTTP_ACCEPT_LANGUAGE='sw')
        self.assertEqual(r.status_code, 200)
        self.assertIn('NAKALA - IMECHAPISHWA TENA', r.content.decode())
