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
        # A.'s Print Client is running (it polls every 5 s); B. has none
        from orders.printing import mark_print_client_seen
        mark_print_client_seen(self.A.owner.pk)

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
    # ------------------------------------------------------------------ station tickets (app → queue)
    def test_station_print_marks_only_after_the_original_really_printed(self):
        o = self.A.order()
        url = f'/api/v1/orders/{o.id}/print-station-ticket/'
        r1 = Client().post(url, **self.app(self.A.kitchen))
        self.assertTrue(r1.json().get('success'), r1.content)
        first = PrintJob.objects.get(order=o, job_type='kot')
        self.assertNotIn('REPRINT', first.content)
        # pressed again while the first one has NOT printed yet: no "do not prepare" note
        Client().post(url, **self.app(self.A.kitchen))
        second = PrintJob.objects.filter(order=o, job_type='kot').order_by('-id').first()
        self.assertNotIn('DO NOT PREPARE AGAIN', second.content)
        # the Print Client confirms the first one: now a copy says so
        PrintJob.objects.filter(pk=first.pk).update(status='completed')
        Client().post(url, **self.app(self.A.kitchen))
        third = PrintJob.objects.filter(order=o, job_type='kot').order_by('-id').first()
        self.assertIn('REPRINT - COPY', third.content)
        self.assertIn('ALREADY PRINTED - DO NOT PREPARE AGAIN', third.content)
        self.assertIn(self.A.food.name, third.content)
        self.assertNotIn(self.A.drink.name, third.content)          # kitchen ticket: kitchen items only

    def test_app_print_refused_when_print_client_not_running(self):
        cache.clear()                                                # Print Client never polled
        o = self.A.order()
        r = Client().post(f'/api/v1/orders/{o.id}/print-station-ticket/', **self.app(self.A.kitchen))
        self.assertFalse(r.json().get('success'))
        self.assertIn('Print Client is not running', r.json()['message'])
        _, p = self.A.paid()
        r = Client().post(f'/api/v1/payments/{p.id}/reprint/', **self.app(self.A.cashier))
        self.assertFalse(r.json().get('success'))
        self.assertFalse(PrintJob.objects.exists())

    def test_print_client_poll_marks_it_running(self):
        cache.clear()
        from orders.printing import print_client_connected
        self.assertFalse(print_client_connected(self.A.owner))
        r = Client().get('/orders/api/print-jobs/pending/', **self.app(self.A.owner))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(print_client_connected(self.A.owner))
        self.assertFalse(print_client_connected(self.B.owner))

    def test_station_ticket_refused_for_cancelled_order_and_other_restaurant(self):
        o = self.A.order(status='cancelled')
        r = Client().post(f'/api/v1/orders/{o.id}/print-station-ticket/', **self.app(self.A.kitchen))
        self.assertEqual(r.status_code, 400)
        other = self.B.order()
        r = Client().post(f'/api/v1/orders/{other.id}/print-station-ticket/', **self.app(self.A.kitchen))
        self.assertEqual(r.status_code, 404)
        self.assertFalse(PrintJob.objects.exists())

    # ------------------------------------------------------------------ web: tickets
    def _onload(self, html):
        return html.split('setTimeout(function() {')[1][:120]

    def test_web_reprint_goes_straight_to_station_printer_no_window_no_repeat_on_refresh(self):
        o = self.A.order()
        c = self.web(self.A.kitchen)
        r = c.post(f'/orders/kot/reprint/{o.id}/')                  # the button
        self.assertEqual(r.status_code, 302)
        page = c.get(r.headers['Location']).content.decode()          # the page shown after it
        self.assertIn('Copy sent to the station printer', page)
        self.assertNotIn('window.print();', self._onload(page), 'no printer-choice window')
        self.assertEqual(PrintJob.objects.filter(order=o, job_type='kot').count(), 1)
        self.assertIn('REPRINT - COPY', PrintJob.objects.get(order=o).content)
        self.assertIn('ORIGINAL MAY NOT HAVE PRINTED', PrintJob.objects.get(order=o).content)
        page = c.get(f'/orders/kot/reprint/{o.id}/').content.decode()  # refresh / restored tab
        self.assertEqual(PrintJob.objects.filter(order=o).count(), 1, 'a refresh must not print again')
        self.assertNotIn('window.print();', self._onload(page))

    def test_web_print_button_first_plain_then_copy_after_it_printed(self):
        o = self.A.order()
        c = self.web(self.A.bar)
        r = c.post(f'/orders/bot/{o.id}/')
        page = c.get(r.headers['Location']).content.decode()
        self.assertIn('Sent to the station printer', page)
        self.assertNotIn('window.print();', self._onload(page))
        first = PrintJob.objects.get(order=o, job_type='bot')
        self.assertNotIn('REPRINT', first.content)
        PrintJob.objects.filter(pk=first.pk).update(status='completed')
        r = c.post(f'/orders/bot/{o.id}/')
        page = c.get(r.headers['Location']).content.decode()
        second = PrintJob.objects.filter(order=o, job_type='bot').order_by('-id').first()
        self.assertIn('ALREADY PRINTED - DO NOT PREPARE AGAIN', second.content)
        self.assertIn('REPRINT - COPY', page)                         # the page says it too

    def test_web_without_print_client_uses_this_computers_print_window(self):
        cache.clear()
        o = self.A.order()
        c = self.web(self.A.kitchen)
        r = c.post(f'/orders/kot/reprint/{o.id}/')
        page = c.get(r.headers['Location']).content.decode()
        self.assertFalse(PrintJob.objects.exists(), 'nothing queued that would print much later')
        self.assertIn('The Print Client is not running', page)
        self.assertIn('window.print();', self._onload(page))

    def test_web_without_print_client_browser_copy_is_marked_correctly(self):
        cache.clear()
        o = self.A.order()
        c = self.web(self.A.kitchen)
        # original never printed: the browser copy must NOT say "do not prepare again"
        page = c.get(c.post(f'/orders/kot/reprint/{o.id}/').headers['Location']).content.decode()
        self.assertIn('Original may not have printed', page)
        self.assertNotIn('Already sent - do not prepare again', page)
        # original did print: the browser copy says so, also from the first-print button
        from orders.printing import create_print_job, _generate_kot_content
        job = create_print_job(self.A.owner, 'kot', _generate_kot_content(o), order=o)
        PrintJob.objects.filter(pk=job.pk).update(status='completed')
        page = c.get(c.post(f'/orders/kot/{o.id}/').headers['Location']).content.decode()
        self.assertIn('REPRINT - COPY', page)
        self.assertIn('Already sent - do not prepare again', page)

    def test_tickets_queued_while_print_client_off_are_marked_check_first(self):
        from orders.printing import create_print_job, _generate_kot_content, mark_queued_tickets_check_first
        o = self.A.order()
        job = create_print_job(self.A.owner, 'kot', _generate_kot_content(o), order=o)
        mark_queued_tickets_check_first(o)
        mark_queued_tickets_check_first(o)                            # never twice
        job.refresh_from_db()
        self.assertIn('MAY BE PRINTED ALREADY - CHECK FIRST', job.content)
        self.assertEqual(job.content.count('REPRINT - COPY'), 2)      # one banner: top + bottom

    def test_dead_cache_counts_as_print_client_running(self):
        from orders import printing
        with mock.patch('django.core.cache.cache.get', return_value=None), \
                mock.patch('django.core.cache.cache.set'):
            self.assertTrue(printing.print_client_connected(self.B.owner))

    def test_web_plain_link_first_print_still_opens_browser_window(self):
        """The order-confirmation fallback popup opens the ticket with a plain GET."""
        o = self.A.order()
        page = self.web(self.A.kitchen).get(f'/orders/kot/{o.id}/').content.decode()
        self.assertIn('window.print();', self._onload(page))
        self.assertFalse(PrintJob.objects.exists())

    def test_web_tickets_cancelled_and_foreign_refused(self):
        cancelled = self.A.order(status='cancelled')
        for url in (f'/orders/kot/{cancelled.id}/', f'/orders/kot/reprint/{cancelled.id}/'):
            r = self.web(self.A.kitchen).post(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn('/orders/kitchen/', r.headers['Location'])
        foreign = self.B.order()
        r = self.web(self.A.kitchen).post(f'/orders/kot/reprint/{foreign.id}/')
        self.assertEqual(r.status_code, 404)
        self.assertFalse(PrintJob.objects.exists())

    def test_web_buttons_post_with_csrf(self):
        page = self.web(self.A.kitchen).get('/orders/kitchen/').content.decode()
        self.assertIn('a[data-print-post]', page)
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.A.kitchen)
        o = self.A.order()
        r = c.post(f'/orders/kot/reprint/{o.id}/')                     # no token: refused
        self.assertNotEqual(r.status_code, 200)
        self.assertNotIn('/orders/kot/reprint/', r.headers.get('Location', ''))
        self.assertFalse(PrintJob.objects.exists())

    # ------------------------------------------------------------------ web: receipts
    def test_web_receipt_reprint_to_receipt_printer_and_page_says_so(self):
        _, p = self.A.paid()
        c = self.web(self.A.cashier)
        r = c.post(f'/cashier/reprint/{p.id}/')
        self.assertEqual(r.status_code, 302)
        html = c.get(r.headers['Location']).content.decode()
        self.assertIn('Copy sent to the receipt printer', html)
        self.assertIn('REPRINT - COPY', html)
        self.assertIn('Duplicate of receipt #%06d' % p.id, html)
        job = PrintJob.objects.get(payment=p, job_type='receipt')
        self.assertIn('DUPLICATE OF RECEIPT #%06d' % p.id, job.content)
        c.get(f'/cashier/reprint/{p.id}/')                              # refresh
        self.assertEqual(PrintJob.objects.filter(payment=p).count(), 1)

    def test_web_original_receipt_page_not_marked(self):
        _, p = self.A.paid()
        r = self.web(self.A.cashier).get(f'/cashier/receipt/{p.id}/')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('REPRINT - COPY', r.content.decode())

    def test_web_voided_and_foreign_receipts_refused(self):
        _, voided = self.A.paid(voided=True)
        r = self.web(self.A.cashier).post(f'/cashier/reprint/{voided.id}/')
        self.assertEqual(r.status_code, 302)
        self.assertNotIn('reprint', r.headers['Location'])
        _, foreign = self.B.paid()
        r = self.web(self.A.cashier).post(f'/cashier/reprint/{foreign.id}/')
        self.assertEqual(r.status_code, 404)
        self.assertFalse(PrintJob.objects.exists())

    def test_swahili_reprint_marks(self):
        self.A.kitchen.language = 'sw'
        self.A.kitchen.save(update_fields=['language'])
        o = self.A.order()
        c = self.web(self.A.kitchen)
        r = c.post(f'/orders/kot/reprint/{o.id}/', HTTP_ACCEPT_LANGUAGE='sw')
        page = c.get(r.headers['Location'], HTTP_ACCEPT_LANGUAGE='sw').content.decode()
        self.assertIn('NAKALA - IMECHAPISHWA TENA', page)

    def test_web_kot_totals_count_kitchen_items_only(self):
        o = self.A.order()                                           # 1 kitchen dish + 1 bar drink
        OrderItem.objects.create(order=o, product=self.A.drink, quantity=4, unit_price=self.A.drink.price)
        OrderItem.objects.create(order=o, product=self.A.food, quantity=2, unit_price=self.A.food.price)
        c = self.web(self.A.kitchen)
        for page in (c.get(f'/orders/kot/{o.id}/').content.decode(),                       # first print
                     c.get(c.post(f'/orders/kot/reprint/{o.id}/').headers['Location']).content.decode()):  # reprint
            self.assertIn('Total Items: 2', page)        # kitchen lines only (bar's 2 lines not counted)
            self.assertIn('Total Quantity: 3', page)     # 1 + 2 kitchen (bar's 1 + 4 not counted)
