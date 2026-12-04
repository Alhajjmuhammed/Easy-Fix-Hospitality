"""
December 2026 fixes and features:
- print tickets older than 12 hours expire (the Print Client was off) instead of printing late;
- a paid order that is still Pending becomes Confirmed;
- main owner pages: Track Order, branch chart, branch reports periods/exports, all-orders
  filters/totals/export, consolidated reports;
- managers can print bar/buffet/service tickets; product stock / preparation-time limits;
- plans change only through the system admin; owner sign-up is closed;
- subscription warning, payments and invoices (system admin and owner);
- system admin My Profile and audit log; language switch without a Referer; app version API.

Run:  python manage.py test orders.tests_dec_fixes
"""
import datetime
import json
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from datetime import timedelta
from decimal import Decimal as D

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.utils import timezone

from accounts.billing import add_months, notice_for, record_payment
from accounts.models import AdminSectionPermission, AuditLog, RestaurantSubscription, SubscriptionPayment, User
from cashier.models import Payment
from orders.models import Order, OrderItem
from orders.models_printjob import EXPIRED_MESSAGE, PrintJob, expire_old_jobs
from orders.tests_staff_meals import PW, Base, role


def web(user, **kw):
    c = Client(**kw)
    c.force_login(user)
    return c


class Orders:
    def order(self, status='pending', payment_status='unpaid', days_ago=0, items=None, total='1000.00'):
        o = Order.objects.create(order_number=f'DF-{Order.objects.count() + 1}', table_info=self.T, ordered_by=self.C,
                                 status=status, payment_status=payment_status, total_amount=D(total))
        for p in items or [self.food]:
            OrderItem.objects.create(order=o, product=p, quantity=1, unit_price=p.price)
        if days_ago:
            Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return o


# ── print tickets expire ──────────────────────────────────────────────────────

class PrintExpiryTests(Orders, Base):
    def job(self, hours_ago, status='pending', retry_count=0):
        j = PrintJob.objects.create(restaurant=self.M, job_type='kot', content='x', status=status, retry_count=retry_count)
        PrintJob.objects.filter(pk=j.pk).update(created_at=timezone.now() - timedelta(hours=hours_ago))
        return j

    def test_only_old_pending_tickets_expire(self):
        old, fresh, done = self.job(13), self.job(2), self.job(30, status='completed')
        self.assertEqual(expire_old_jobs(), 1)
        old.refresh_from_db(); fresh.refresh_from_db(); done.refresh_from_db()
        self.assertEqual((old.status, old.error_message), ('failed', EXPIRED_MESSAGE))
        self.assertEqual(fresh.status, 'pending')
        self.assertEqual(done.status, 'completed')

    def test_print_client_never_receives_an_old_ticket(self):
        old, fresh = self.job(20), self.job(1)
        r = web(self.M).get('/orders/api/print-jobs/pending/')
        self.assertEqual(r.status_code, 200, r.content)
        ids = {j['id'] for j in (r.json() if isinstance(r.json(), list) else r.json().get('results', r.json().get('jobs', [])))}
        self.assertIn(fresh.id, ids)
        self.assertNotIn(old.id, ids)
        self.assertEqual(PrintJob.objects.get(pk=old.pk).status, 'failed')

    def test_other_restaurants_tickets_are_left_alone_by_the_poll(self):
        theirs = PrintJob.objects.create(restaurant=self.other, job_type='kot', content='x')
        PrintJob.objects.filter(pk=theirs.pk).update(created_at=timezone.now() - timedelta(hours=20))
        web(self.M).get('/orders/api/print-jobs/pending/')
        self.assertEqual(PrintJob.objects.get(pk=theirs.pk).status, 'pending')


# ── paid orders leave Pending ─────────────────────────────────────────────────

class PaidOrderConfirmTests(Orders, Base):
    def pay(self, o):
        o.payment_status = 'paid'
        o.save(update_fields=['payment_status'])
        o.refresh_from_db()
        return o

    def test_paid_pending_order_becomes_confirmed(self):
        o = self.pay(self.order())
        self.assertEqual(o.status, 'confirmed')
        self.assertIsNotNone(o.confirmed_at)

    def test_orders_further_along_keep_their_status(self):
        for st in ('preparing', 'ready', 'served'):
            self.assertEqual(self.pay(self.order(status=st)).status, st)

    def test_part_payment_leaves_it_pending(self):
        o = self.order()
        o.payment_status = 'partial'
        o.save(update_fields=['payment_status'])
        o.refresh_from_db()
        self.assertEqual(o.status, 'pending')

    def test_a_later_save_in_the_same_request_keeps_confirmed(self):
        o = self.order()
        o.payment_status = 'paid'
        o.save(update_fields=['payment_status'])
        o.save()  # e.g. a view saving the whole order afterwards
        o.refresh_from_db()
        self.assertEqual(o.status, 'confirmed')

    def test_customer_paid_delivery_waits_for_the_restaurant(self):
        o = Order.objects.create(order_number='DF-DEL', ordered_by=self.cust, restaurant_owner=self.M,
                                 order_type='delivery', status='pending', total_amount=D('1000.00'))
        self.assertEqual(self.pay(o).status, 'pending')
        # a delivery order entered by staff still confirms on payment
        s = Order.objects.create(order_number='DF-DEL2', ordered_by=self.C, restaurant_owner=self.M,
                                 order_type='pickup', status='pending', total_amount=D('1000.00'))
        self.assertEqual(self.pay(s).status, 'confirmed')

    def test_auto_confirm_tells_open_screens_and_the_customer(self):
        from unittest import mock
        o = Order.objects.create(order_number='DF-QR', table_info=self.T, ordered_by=self.cust,
                                 status='pending', total_amount=D('1000.00'))
        sent = []

        class Layer:
            async def group_send(self, group, msg):
                sent.append((group, msg['status']))
        with mock.patch('channels.layers.get_channel_layer', return_value=Layer()),                 mock.patch('orders.push.notify_customer_status') as push,                 self.captureOnCommitCallbacks(execute=True):
            self.pay(o)
        self.assertIn((f'order_{o.id}', 'confirmed'), sent)
        self.assertTrue(any(g.startswith('restaurant_') for g, _ in sent))
        push.assert_called_once()
        self.assertEqual(push.call_args[0][1], 'confirmed')

    def test_confirm_on_a_screen_that_had_not_refreshed_is_not_an_error(self):
        o = self.pay(self.order())
        for path in (f'/orders/confirm-order/{o.id}/',):
            d = web(self.K).post(path).json()
            self.assertTrue(d['success'], d)
            self.assertIn('already confirmed', d['message'])
        d = web(self.K).post(f'/orders/update-status/{o.id}/', {'status': 'confirmed'}).json()
        self.assertTrue(d['success'], d)
        r = self.api(self.MGR).patch(f'/api/v1/orders/{o.id}/status/', {'status': 'confirmed'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        o.refresh_from_db()
        self.assertEqual(o.status, 'confirmed')

    def test_confirm_of_a_served_order_is_still_refused(self):
        o = self.order(status='served')
        d = web(self.K).post(f'/orders/confirm-order/{o.id}/').json()
        self.assertFalse(d['success'])
        self.assertIn('can no longer be confirmed', d['message'])  # not "An error occurred"
        o.refresh_from_db()
        self.assertEqual(o.status, 'served')


# ── main owner pages ──────────────────────────────────────────────────────────

class MainOwnerPageTests(Orders, Base):
    def test_track_order_shows_the_steps_and_payments(self):
        o = self.order(status='served')
        Order.objects.filter(pk=o.pk).update(confirmed_at=timezone.now(), served_at=timezone.now())
        Payment.objects.create(order=o, amount=D('1000.00'), payment_method='cash', processed_by=self.C)
        d = web(self.M).get(f'/admin-panel/orders/{o.id}/timeline/').json()
        self.assertTrue(d['success'], d)
        steps = {s['key']: s for s in d['steps']}
        self.assertIsNotNone(steps['placed']['at'])
        self.assertIsNotNone(steps['served']['at'])
        self.assertIsNone(steps['ready']['at'])
        self.assertEqual(len(d['payments']), 1)

    def test_track_order_is_only_for_this_owners_orders(self):
        o = self.order()
        self.assertIn(web(self.other).get(f'/admin-panel/orders/{o.id}/timeline/').status_code, (403, 404))
        self.assertEqual(web(self.C).get(f'/admin-panel/orders/{o.id}/timeline/').status_code, 403)

    def test_branch_chart(self):
        self.order(status='served', total='2500.00')
        d = web(self.M).get(f'/admin-panel/branch-reports/{self.R.id}/chart/').json()
        self.assertTrue(d['success'], d)
        self.assertEqual(len(d['labels']), len(d['revenue']))
        self.assertEqual(sum(d['revenue']), 2500.0)
        self.assertIn(web(self.other).get(f'/admin-panel/branch-reports/{self.R.id}/chart/').status_code, (403, 404))

    def test_branch_reports_periods_and_exports(self):
        self.order(status='served')
        c = web(self.M)
        for rt in ('daily', 'weekly', 'monthly'):
            self.assertEqual(c.get('/admin-panel/branch-reports/', {'report_type': rt}).status_code, 200)
        r = c.get('/admin-panel/branch-reports/', {'export': 'excel'})
        self.assertIn('spreadsheet', r['Content-Type'])
        r = c.get('/admin-panel/branch-reports/', {'export': 'pdf'})
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertTrue(r.content.startswith(b'%PDF'))

    def test_all_orders_filters_totals_and_export(self):
        served = self.order(status='served', total='1000.00')
        cancelled = self.order(status='cancelled', total='700.00')
        old = self.order(status='served', total='300.00', days_ago=40)
        c = web(self.M)
        r = c.get('/admin-panel/view-all-orders/')
        self.assertContains(r, '1300.00')  # cancelled orders are not revenue
        r = c.get('/admin-panel/view-all-orders/', {'status': 'cancelled'})
        self.assertContains(r, '#%05d' % cancelled.id)
        self.assertNotContains(r, '#%05d' % served.id)
        day = (timezone.localdate() - timedelta(days=40)).isoformat()
        r = c.get('/admin-panel/view-all-orders/', {'date_from': day, 'date_to': day})
        self.assertContains(r, '#%05d' % old.id)
        self.assertNotContains(r, '#%05d' % served.id)
        r = c.get('/admin-panel/view-all-orders/', {'export': 'excel'})
        self.assertIn('spreadsheet', r['Content-Type'])

    def test_branch_reports_table_lists_the_branches(self):
        self.order(status='served', total='2500.00')
        r = web(self.M).get('/admin-panel/branch-reports/')
        self.assertNotContains(r, 'No Branch Data Available')
        self.assertContains(r, f'viewBranchChart({self.R.id})')
        self.assertContains(r, '2500.00')

    def test_hand_typed_extreme_dates_do_not_crash(self):
        c = web(self.M)
        for q in ({'date_to': '9999-12-31'}, {'date_from': '0001-01-01'}):
            self.assertEqual(c.get('/admin-panel/branch-reports/', q).status_code, 200)
            self.assertEqual(c.get('/admin-panel/view-all-orders/', q).status_code, 200)
            self.assertEqual(c.get(f'/admin-panel/branch-reports/{self.R.id}/chart/', q).status_code, 200)

    def test_consolidated_reports_opens_branch_reports(self):
        r = web(self.M).get('/admin-panel/consolidated-reports/')
        self.assertRedirects(r, '/admin-panel/branch-reports/', fetch_redirect_response=False)


# ── manager printing, product limits, plans, sign-up ─────────────────────────

class ManagerAndLimitsTests(Orders, Base):
    def test_manager_can_print_bar_tickets(self):
        o = self.order(items=[self.drink])
        r = web(self.MGR).get(f'/orders/bot/{o.id}/')
        self.assertNotEqual(r.status_code, 302, 'manager was refused')

    def product_post(self, **over):
        data = {'name': 'Chips', 'description': 'd', 'main_category': self.food.main_category_id,
                'sub_category': self.food.sub_category_id, 'price': '2000', 'available_in_stock': '5',
                'preparation_time': '10', 'station': 'kitchen'}
        data.update(over)
        return web(self.M).post('/admin-panel/products/add/', data, HTTP_X_REQUESTED_WITH='XMLHttpRequest').json()

    def test_add_product_limits(self):
        self.assertIn('1,000,000', self.product_post(available_in_stock='2000000')['message'])
        self.assertIn('1,440', self.product_post(preparation_time='5000')['message'])
        self.assertFalse(type(self.food).objects.filter(name='Chips').exists())

    def test_edit_product_limits(self):
        r = web(self.M).post(f'/admin-panel/products/{self.food.id}/update/', {
            'name': 'Pilau', 'price': '1000', 'available_in_stock': '99999999'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').json()
        self.assertFalse(r['success'])
        self.food.refresh_from_db()
        self.assertEqual(self.food.available_in_stock, 10)

    def test_owner_cannot_change_plan(self):
        for url in ('/admin-panel/upgrade-to-pro/', '/admin-panel/downgrade-to-single/'):
            r = web(self.M).post(url)
            self.assertEqual(r.status_code, 403)
        self.R.refresh_from_db()
        self.assertEqual(self.R.subscription_plan, 'PRO')

    def test_owner_sign_up_is_closed(self):
        before = User.objects.count()
        c = Client()
        self.assertContains(c.get('/accounts/register-owner/'), 'New restaurants are added by Easy Fix')
        c.post('/accounts/register-owner/', {'username': 'newowner', 'password1': PW, 'password2': PW,
                                             'restaurant_name': 'X', 'email': 'x@example.com'})
        self.assertEqual(User.objects.count(), before)


# ── subscription warning, payments, invoices ─────────────────────────────────

class BillingTests(Orders, Base):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user('sysadmin', password=PW, role=role('administrator'), is_staff=True)
        self.sub = RestaurantSubscription.objects.get(restaurant_owner=self.M)

    def set_end(self, days_from_today, **kw):
        RestaurantSubscription.objects.filter(pk=self.sub.pk).update(
            subscription_end_date=datetime.date.today() + timedelta(days=days_from_today), **kw)
        self.sub.refresh_from_db()

    def test_add_months(self):
        self.assertEqual(add_months(datetime.date(2026, 1, 31), 1), datetime.date(2026, 2, 28))
        self.assertEqual(add_months(datetime.date(2026, 12, 10), 2), datetime.date(2027, 2, 10))

    def test_notice_levels(self):
        self.set_end(30)
        self.assertIsNone(notice_for(self.sub))
        self.set_end(5)
        self.assertEqual(notice_for(self.sub)['level'], 'warning')
        self.set_end(-2)
        n = notice_for(self.sub)
        self.assertEqual(n['level'], 'danger')
        self.assertEqual(n['grace_days_left'], 5)
        self.set_end(5, is_blocked_by_admin=True)
        self.assertIsNone(notice_for(self.sub))

    def test_owner_and_manager_see_the_banner(self):
        self.set_end(5)
        self.assertContains(web(self.M).get('/admin-panel/'), 'Your Easy Fix subscription ends soon.')
        r = web(self.MGR).get('/admin-panel/')
        self.assertContains(r, 'Please tell the restaurant owner.')
        self.set_end(40)
        self.assertNotContains(web(self.M).get('/admin-panel/'), 'subscription ends soon')

    def test_banner_in_swahili(self):
        self.set_end(3)
        User.objects.filter(pk=self.M.pk).update(language='sw')
        self.M.refresh_from_db()
        self.assertContains(web(self.M).get('/admin-panel/'), 'Usajili wako wa Easy Fix unaisha hivi karibuni.')

    def test_payment_moves_the_end_date_from_the_old_end(self):
        self.set_end(5)
        old_end = self.sub.subscription_end_date
        p = record_payment(self.sub, amount=D('50000'), currency='TZS', method='mobile_money', months=2,
                           paid_on=datetime.date.today(), recorded_by=self.admin, reference='MP123')
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.subscription_end_date, add_months(old_end + timedelta(days=1), 2) - timedelta(days=1))
        self.assertEqual(p.period_start, old_end + timedelta(days=1))
        self.assertTrue(p.invoice_number.startswith(f'EF-{datetime.date.today().year}-'))
        self.assertEqual(self.sub.last_payment_date, datetime.date.today())
        self.assertTrue(self.sub.logs.filter(action='renewed').exists())

    def test_payment_after_expiry_counts_from_today_and_switches_back_on(self):
        self.set_end(-20)
        self.sub.update_subscription_status()
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.subscription_status, 'expired')
        self.assertFalse(User.objects.get(pk=self.MGR.pk).is_active)
        record_payment(self.sub, amount=D('29.99'), currency='USD', method='cash', months=1,
                       paid_on=datetime.date.today(), recorded_by=self.admin)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.subscription_status, 'active')
        self.assertEqual(self.sub.subscription_end_date, add_months(datetime.date.today(), 1))
        self.assertTrue(User.objects.get(pk=self.MGR.pk).is_active)
        self.assertTrue(User.objects.get(pk=self.M.pk).is_active)

    def test_a_blocked_restaurant_stays_blocked(self):
        self.sub.block_restaurant('unpaid', blocked_by=self.admin)
        record_payment(self.sub, amount=D('10'), currency='USD', method='cash', months=1,
                       paid_on=datetime.date.today(), recorded_by=self.admin)
        self.sub.refresh_from_db()
        self.assertTrue(self.sub.is_blocked_by_admin)

    def test_system_admin_records_a_payment_on_the_page(self):
        self.set_end(3)
        c = web(self.admin)
        self.assertContains(c.get('/system-admin/'), 'Subscriptions ending soon')
        self.assertEqual(c.get('/system-admin/billing/').status_code, 200)
        r = c.post(f'/system-admin/billing/{self.M.id}/', {
            'amount': '100', 'currency': 'usd', 'months': '3', 'paid_on': datetime.date.today().isoformat(),
            'method': 'bank', 'plan': 'basic', 'reference': 'BANK-1'})
        self.assertEqual(r.status_code, 302)
        p = SubscriptionPayment.objects.get()
        self.assertEqual((p.currency, p.months, p.method), ('USD', 3, 'bank'))
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.subscription_plan, 'basic')
        inv = c.get(f'/system-admin/billing/invoice/{p.id}/')
        self.assertContains(inv, p.invoice_number)
        self.assertContains(inv, 'Main R')

    def test_month_end_renewals_do_not_drift(self):
        # 31 Jan -> 28 Feb -> 31 Mar (it used to become 28 Mar, 28 Apr ...)
        RestaurantSubscription.objects.filter(pk=self.sub.pk).update(subscription_end_date=datetime.date(2099, 1, 31))
        ends = []
        for _ in range(3):
            self.sub.refresh_from_db()
            record_payment(self.sub, amount=D('10'), currency='USD', method='cash', months=1,
                           paid_on=datetime.date.today(), recorded_by=self.admin)
            self.sub.refresh_from_db()
            ends.append(self.sub.subscription_end_date)
        self.assertEqual(ends, [datetime.date(2099, 2, 28), datetime.date(2099, 3, 31), datetime.date(2099, 4, 30)])
        # an ordinary date moves by exactly the months paid
        RestaurantSubscription.objects.filter(pk=self.sub.pk).update(subscription_end_date=datetime.date(2099, 6, 15))
        self.sub.refresh_from_db()
        record_payment(self.sub, amount=D('10'), currency='USD', method='cash', months=2,
                       paid_on=datetime.date.today(), recorded_by=self.admin)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.subscription_end_date, datetime.date(2099, 8, 15))

    def test_double_submit_records_the_payment_once(self):
        self.set_end(3)
        c = web(self.admin)
        data = {'amount': '100', 'currency': 'USD', 'months': '1', 'paid_on': datetime.date.today().isoformat(),
                'method': 'cash', 'reference': 'R-1'}
        c.post(f'/system-admin/billing/{self.M.id}/', data)
        c.post(f'/system-admin/billing/{self.M.id}/', data)
        self.assertEqual(SubscriptionPayment.objects.count(), 1)
        # a different payment right after is recorded
        c.post(f'/system-admin/billing/{self.M.id}/', {**data, 'reference': 'R-2'})
        self.assertEqual(SubscriptionPayment.objects.count(), 2)

    def test_bad_payment_input_is_refused(self):
        c = web(self.admin)
        for bad in ({'amount': '-5'}, {'months': '0'}, {'months': '99'}, {'currency': '12'}, {'currency': 'US'},
                    {'paid_on': (datetime.date.today() + timedelta(days=3)).isoformat()}, {'method': 'gold'}):
            data = {'amount': '10', 'currency': 'USD', 'months': '1', 'paid_on': datetime.date.today().isoformat(),
                    'method': 'cash'}
            data.update(bad)
            c.post(f'/system-admin/billing/{self.M.id}/', data)
        self.assertFalse(SubscriptionPayment.objects.exists())

    def test_admin_staff_without_restaurant_rights_cannot_bill(self):
        staff = User.objects.create_user('helper', password=PW, role=role('admin_staff'))
        c = web(staff)
        self.assertEqual(c.get('/system-admin/billing/').status_code, 302)
        AdminSectionPermission.objects.create(staff=staff, section='restaurants', can_view=True)
        self.assertEqual(c.get('/system-admin/billing/').status_code, 200)
        c.post(f'/system-admin/billing/{self.M.id}/', {'amount': '10', 'currency': 'USD', 'months': '1',
                                                      'paid_on': datetime.date.today().isoformat(), 'method': 'cash'})
        self.assertFalse(SubscriptionPayment.objects.exists())

    def test_owner_sees_own_payments_and_invoice_only(self):
        p = record_payment(self.sub, amount=D('10'), currency='USD', method='cash', months=1,
                           paid_on=datetime.date.today(), recorded_by=self.admin)
        r = web(self.M).get('/admin-panel/subscription/')
        self.assertContains(r, p.invoice_number)
        self.assertContains(web(self.M).get(f'/admin-panel/subscription/invoice/{p.id}/'), p.invoice_number)
        self.assertEqual(web(self.other).get(f'/admin-panel/subscription/invoice/{p.id}/').status_code, 404)
        self.assertEqual(web(self.MGR).get('/admin-panel/subscription/').status_code, 302)

    def test_branch_owner_gets_no_subscription_link(self):
        from restaurant.models_restaurant import Restaurant
        bo = User.objects.create_user('bowner', password=PW, role=role('branch_owner'))
        Restaurant.objects.create(name='Branch B', address='b', main_owner=self.M, branch_owner=bo,
                                  parent_restaurant=self.R, is_main_restaurant=False, qr_code='SMQB')
        self.set_end(5)
        r = web(bo).get('/admin-panel/')
        self.assertNotContains(r, '/admin-panel/subscription/')
        self.assertContains(r, 'Please tell the restaurant owner.')

    def test_app_profile_has_the_end_date(self):
        self.set_end(4)
        d = self.api(self.MGR).get('/api/v1/auth/me/').json()
        self.assertEqual(d['subscription']['end_date'], self.sub.subscription_end_date.isoformat())
        self.assertEqual(d['subscription']['warning'], 'warning')
        self.assertNotIn('subscription', self.api(self.cust).get('/api/v1/auth/me/').json())


# ── system admin profile and audit log; language; app version ────────────────

class AdminAccountTests(Base):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user('sysadmin', password=PW, role=role('administrator'), is_staff=True)

    def test_my_profile_updates_details(self):
        c = web(self.admin)
        self.assertEqual(c.get('/system-admin/my-profile/').status_code, 200)
        c.post('/system-admin/my-profile/', {'action': 'update_profile', 'first_name': 'Asha', 'last_name': 'K',
                                             'email': 'asha@example.com'})
        self.admin.refresh_from_db()
        self.assertEqual((self.admin.first_name, self.admin.email), ('Asha', 'asha@example.com'))

    def test_long_phone_is_cut_to_the_column_size(self):
        r = web(self.admin).post('/system-admin/my-profile/', {
            'action': 'update_profile', 'first_name': 'A', 'last_name': 'B', 'email': 'a@example.com',
            'phone_number': '+255 712 345 678 9'})
        self.assertEqual(r.status_code, 302)
        self.admin.refresh_from_db()
        self.assertLessEqual(len(self.admin.phone_number), 15)

    def test_password_change_needs_the_current_password(self):
        c = web(self.admin)
        new = 'Another-Strong-pw-9931!'
        c.post('/system-admin/my-profile/', {'action': 'change_password', 'current_password': 'wrong',
                                             'new_password': new, 'confirm_password': new})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(PW))
        c.post('/system-admin/my-profile/', {'action': 'change_password', 'current_password': PW,
                                             'new_password': new, 'confirm_password': new})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(new))

    def test_audit_log_is_for_the_administrator(self):
        AuditLog.objects.create(event_type='login', username='owner', description='Signed in')
        r = web(self.admin).get('/system-admin/audit-log/', {'q': 'owner'})
        self.assertContains(r, 'Signed in')
        self.assertEqual(web(self.M).get('/system-admin/audit-log/').status_code, 302)

    def test_language_switch_without_referer(self):
        c = web(self.M, enforce_csrf_checks=True)
        r = c.post('/language/', {'language': 'sw', 'next': '/admin-panel/'}, secure=True)
        self.assertEqual(r.status_code, 302)
        self.M.refresh_from_db()
        self.assertEqual(self.M.language, 'sw')
        r = c.get('/language/', {'language': 'en', 'next': 'https://evil.example/'})
        self.assertEqual(r['Location'], '/')
        self.M.refresh_from_db()
        self.assertEqual(self.M.language, 'en')

    def test_language_switch_from_another_website_changes_nothing(self):
        c = web(self.M)
        c.get('/language/', {'language': 'sw'}, HTTP_REFERER='https://evil.example/page')
        c.post('/language/', {'language': 'sw'}, HTTP_ORIGIN='https://evil.example')
        self.M.refresh_from_db()
        self.assertNotEqual(self.M.language, 'sw')
        # our own pages still switch it
        c.post('/language/', {'language': 'sw'}, HTTP_ORIGIN='http://testserver')
        self.M.refresh_from_db()
        self.assertEqual(self.M.language, 'sw')

    @override_settings(MEDIA_ROOT=__import__('tempfile').mkdtemp())
    def test_app_latest_version(self):
        from system_admin.models import MobileAppRelease
        self.assertIsNone(Client().get('/api/v1/app/latest/').json()['version'])
        MobileAppRelease.objects.create(version='1.3.3', apk_file=SimpleUploadedFile('a.apk', b'x'), release_notes='n')
        d = Client().get('/api/v1/app/latest/').json()
        self.assertEqual(d['version'], '1.3.3')
        self.assertTrue(d['download_url'].endswith('.apk'))
