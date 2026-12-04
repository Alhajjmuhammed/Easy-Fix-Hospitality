"""
Closed bills (Dec 2026): a restaurant switch (system admin) hides paid orders from cashier and
customer care X hours after payment, on the web and in the app; reports for them then need the
owner's explicit permission. Off by default: nothing changes.

Run:  python manage.py test orders.tests_closed_bills
"""
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from datetime import timedelta
from decimal import Decimal as D

from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from accounts.models import Feature, RolePermissionSet, User
from accounts.permissions_defaults import DEFAULT_ROLE_FEATURES
from cashier.models import Payment
from orders.closed_bills import hide_after_hours
from orders.models import Order, OrderItem
from orders.tests_staff_meals import PW, Base, role


def web(user):
    c = Client()
    c.force_login(user)
    return c


class ClosedBillsTests(Base):
    def setUp(self):
        super().setUp()
        self.n = 0

    def switch(self, on=True, hours=1):
        self.R.hide_paid_orders = on
        self.R.hide_paid_after_hours = hours
        self.R.save(update_fields=['hide_paid_orders', 'hide_paid_after_hours'])

    def order(self, by=None, paid_hours_ago=None, status='served', payment_status=None):
        self.n += 1
        o = Order.objects.create(order_number=f'CB-{self.n:03d}', table_info=self.T, ordered_by=by or self.CC,
                                 status=status, total_amount=D('1000.00'))
        OrderItem.objects.create(order=o, product=self.food, quantity=1, unit_price=self.food.price)
        if paid_hours_ago is not None:
            Payment.objects.create(order=o, amount=D('1000.00'), payment_method='cash', processed_by=self.C)
            o.payment_status = payment_status or 'paid'
            o.save(update_fields=['payment_status'])
            when = timezone.now() - timedelta(hours=paid_hours_ago)
            Order.objects.filter(pk=o.pk).update(paid_at=when)
            Payment.objects.filter(order=o).update(created_at=when)
        return o

    # ── paid_at ──
    def test_paid_at_is_set_on_payment_and_cleared_when_reopened(self):
        o = self.order()
        o.payment_status = 'paid'
        o.save(update_fields=['payment_status'])
        o.refresh_from_db()
        self.assertIsNotNone(o.paid_at)
        o.payment_status = 'partial'
        o.save(update_fields=['payment_status'])
        o.refresh_from_db()
        self.assertIsNone(o.paid_at)
        o.payment_status = 'staff_meal'
        o.save(update_fields=['payment_status'])
        o.refresh_from_db()
        self.assertIsNotNone(o.paid_at)

    # ── switch off: nothing changes ──
    def test_switch_off_shows_everything(self):
        old = self.order(paid_hours_ago=3)
        self.assertIsNone(hide_after_hours(self.C))
        self.assertContains(web(self.C).get('/cashier/'), old.order_number)
        ids = [x['id'] for x in self.api(self.C).get('/api/v1/orders/').json()['orders']]
        self.assertIn(old.id, ids)
        self.assertIsNone(self.api(self.C).get('/api/v1/auth/me/').json()['hide_paid_after_hours'])

    # ── switch on ──
    def test_old_paid_orders_leave_cashier_and_customer_care_lists(self):
        self.switch(True, 1)
        old = self.order(paid_hours_ago=2)
        recent = self.order(paid_hours_ago=0.25)
        open_bill = self.order()
        meal = self.order(paid_hours_ago=2, payment_status='staff_meal')
        for user, url in ((self.C, '/cashier/'), (self.C, '/cashier/receipts/'),
                          (self.CC, '/orders/customer-care/'), (self.CC, '/orders/customer-care/payments/'),
                          (self.CC, '/orders/customer-care/receipts/'), (self.CC, '/orders/my-orders/')):
            body = web(user).get(url).content.decode()
            self.assertNotIn(old.order_number, body, url)
            self.assertNotIn(meal.order_number, body, url)
            if 'receipts' not in url:
                self.assertIn(open_bill.order_number, body, url)
        self.assertIn(recent.order_number, web(self.C).get('/cashier/').content.decode())
        for user in (self.C, self.CC):
            ids = [x['id'] for x in self.api(user).get('/api/v1/orders/').json()['orders']]
            self.assertNotIn(old.id, ids)
            self.assertNotIn(meal.id, ids)
            self.assertIn(recent.id, ids)
            self.assertIn(open_bill.id, ids)
        pay_orders = [p['order_id'] for p in self.api(self.C).get('/api/v1/payments/').json()['payments']]
        self.assertNotIn(old.id, pay_orders)
        self.assertIn(recent.id, pay_orders)
        self.assertEqual(self.api(self.C).get('/api/v1/auth/me/').json()['hide_paid_after_hours'], 1)

    def test_day_counts_include_hidden_bills(self):
        """Customer care home figures (app): every order of today, also the hidden paid ones."""
        self.switch(True, 1)
        old = self.order(paid_hours_ago=2)
        self.order(status='pending')
        self.order(status='cancelled')
        res = self.api(self.CC).get('/api/v1/orders/?period=today&with_counts=1').json()
        self.assertNotIn(old.id, [x['id'] for x in res['orders']])
        self.assertEqual(res['counts'], {'total': 3, 'pending': 1, 'completed': 1, 'cancelled': 1})
        # without the flag the answer is as before (the app installed today ignores it anyway)
        self.assertNotIn('counts', self.api(self.CC).get('/api/v1/orders/?period=today').json())

    def test_paid_orders_still_needing_staff_stay(self):
        # paid first, not accepted yet (Marketplace, customer-paid delivery) or on the road
        self.switch(True, 1)
        waiting = self.order(paid_hours_ago=3, status='pending')
        road = self.order(paid_hours_ago=3, status='out_for_delivery')
        Order.objects.filter(pk=waiting.pk).update(status='pending')  # (a dine-in test order auto-confirms on payment)
        cooking = self.order(paid_hours_ago=3, status='preparing')
        Order.objects.filter(pk=cooking.pk).update(order_type='pickup', table_info=None, restaurant_owner=self.M)
        dine_in = self.order(paid_hours_ago=3, status='confirmed')   # paid up front, never marked served
        ids = [x['id'] for x in self.api(self.C).get('/api/v1/orders/').json()['orders']]
        self.assertIn(waiting.id, ids)
        self.assertIn(road.id, ids)
        self.assertIn(cooking.id, ids)
        self.assertNotIn(dine_in.id, ids)
        # a finished pickup order goes like any other
        Order.objects.filter(pk=cooking.pk).update(status='served')
        ids = [x['id'] for x in self.api(self.C).get('/api/v1/orders/').json()['orders']]
        self.assertNotIn(cooking.id, ids)

    def test_owner_and_manager_still_see_everything(self):
        self.switch(True, 1)
        old = self.order(paid_hours_ago=5)
        self.assertIsNone(hide_after_hours(self.MGR))
        ids = [x['id'] for x in self.api(self.MGR).get('/api/v1/orders/').json()['orders']]
        self.assertIn(old.id, ids)
        self.assertTrue(Order.objects.filter(pk=old.pk).exists())  # nothing deleted

    def test_hours_setting_is_used(self):
        self.switch(True, 6)
        five = self.order(paid_hours_ago=5)
        seven = self.order(paid_hours_ago=7)
        ids = [x['id'] for x in self.api(self.C).get('/api/v1/orders/').json()['orders']]
        self.assertIn(five.id, ids)
        self.assertNotIn(seven.id, ids)

    def test_bill_paid_before_paid_at_existed_uses_order_time(self):
        self.switch(True, 1)
        o = self.order(paid_hours_ago=0)
        Order.objects.filter(pk=o.pk).update(paid_at=None, created_at=timezone.now() - timedelta(hours=3))
        ids = [x['id'] for x in self.api(self.C).get('/api/v1/orders/').json()['orders']]
        self.assertNotIn(o.id, ids)

    # ── reports ──
    def admin_turns_switch_on(self, hours=1):
        admin = User.objects.create_user('sysadmin', password=PW, role=role('administrator'), is_staff=True)
        self.M.refresh_from_db()
        r = web(admin).post(f'/system-admin/edit-restaurant/{self.R.id}/', {
            'restaurant_name': 'Main R', 'phone_number': '0712000000', 'address': 'a',
            'username': self.M.username, 'email': 'owner@example.com', 'first_name': 'O', 'last_name': 'W',
            'subscription_start_date': '2026-01-01', 'subscription_end_date': '2099-01-01',
            'subscription_status': 'active', 'is_active': 'true',
            'hide_paid_orders': 'on', 'hide_paid_after_hours': str(hours)})
        self.assertEqual(r.status_code, 200, r.content[:300])
        self.R.refresh_from_db()
        self.assertTrue(self.R.hide_paid_orders, r.content[:300])
        return admin

    def test_reports_need_the_owners_permission_when_on(self):
        self.assertEqual(self.api(self.C).get('/api/v1/reports/cashier/').status_code, 200)
        self.assertIn('/orders/customer-care/reports/', web(self.CC).get('/orders/customer-care/').content.decode())
        self.assertIn('/cashier/reports/', web(self.C).get('/cashier/').content.decode())
        # the owner once opened Staff Permissions: the default sets (with reports) are saved
        self.assertEqual(web(self.M).get('/admin-panel/roles-permissions/').status_code, 200)
        self.assertTrue(RolePermissionSet.objects.get(owner=self.M, role_name='cashier').features.filter(slug='view_reports').exists())
        self.admin_turns_switch_on()
        for user, url in ((self.C, '/api/v1/reports/cashier/'), (self.CC, '/api/v1/reports/cc/')):
            u = User.objects.get(pk=user.pk)
            self.assertEqual(self.api(u).get(url).status_code, 403, url)
            self.assertFalse(self.api(u).get('/api/v1/auth/me/').json()['can_view_reports'])
        self.assertNotEqual(web(User.objects.get(pk=self.C.pk)).get('/cashier/reports/').status_code, 200)
        self.assertNotIn('/orders/customer-care/reports/', web(User.objects.get(pk=self.CC.pk)).get('/orders/customer-care/').content.decode())
        self.assertNotIn('/cashier/reports/', web(User.objects.get(pk=self.C.pk)).get('/cashier/').content.decode())
        # the owner ticks "View Reports" for cashiers again
        RolePermissionSet.objects.get(owner=self.M, role_name='cashier').features.add(Feature.objects.get(slug='view_reports'))
        u = User.objects.get(pk=self.C.pk)
        self.assertEqual(self.api(u).get('/api/v1/reports/cashier/').status_code, 200)
        self.assertTrue(self.api(u).get('/api/v1/auth/me/').json()['can_view_reports'])
        self.assertIn('/cashier/reports/', web(u).get('/cashier/').content.decode())
        # managers are not affected; other features of cashier untouched
        self.assertTrue(User.objects.get(pk=self.MGR.pk).has_feature('view_reports'))
        self.assertTrue(u.has_feature('process_payments'))

    def test_turning_it_off_gives_reports_back(self):
        web(self.M).get('/admin-panel/roles-permissions/')
        admin = self.admin_turns_switch_on()
        self.assertFalse(User.objects.get(pk=self.C.pk).has_feature('view_reports'))
        r = web(admin).post(f'/system-admin/edit-restaurant/{self.R.id}/', {
            'restaurant_name': 'Main R', 'phone_number': '0712000000', 'address': 'a',
            'username': self.M.username, 'email': 'owner@example.com', 'first_name': 'O', 'last_name': 'W',
            'subscription_start_date': '2026-01-01', 'subscription_end_date': '2099-01-01',
            'subscription_status': 'active', 'is_active': 'true', 'hide_paid_after_hours': '1'})
        self.R.refresh_from_db()
        self.assertFalse(self.R.hide_paid_orders)
        self.assertTrue(User.objects.get(pk=self.C.pk).has_feature('view_reports'))
        self.assertTrue(User.objects.get(pk=self.CC.pk).has_feature('view_reports'))

    def admin_edit(self, admin, **extra):
        data = {'restaurant_name': 'Main R', 'phone_number': '0712000000', 'address': 'a',
                'username': self.M.username, 'email': 'owner@example.com', 'first_name': 'O', 'last_name': 'W',
                'subscription_start_date': '2026-01-01', 'subscription_end_date': '2099-01-01',
                'subscription_status': 'active', 'is_active': 'true', 'hide_paid_after_hours': '1'}
        data.update(extra)
        r = web(admin).post(f'/system-admin/edit-restaurant/{self.R.id}/', data)
        self.R.refresh_from_db()
        return r

    def test_turning_it_off_keeps_the_owners_own_choices(self):
        web(self.M).get('/admin-panel/roles-permissions/')
        view = Feature.objects.get(slug='view_reports')
        # before the switch: the owner had taken reports away from cashiers on purpose
        RolePermissionSet.objects.get(owner=self.M, role_name='cashier').features.remove(view)
        admin = self.admin_turns_switch_on()
        self.assertFalse(User.objects.get(pk=self.CC.pk).has_feature('view_reports'))
        self.admin_edit(admin)                      # switch off
        self.assertFalse(self.R.hide_paid_orders)
        self.assertIsNone(self.R.hide_paid_revoked)
        self.assertFalse(User.objects.get(pk=self.C.pk).has_feature('view_reports'))   # stays as the owner set it
        self.assertTrue(User.objects.get(pk=self.CC.pk).has_feature('view_reports'))  # given back
        # a second on/off round works the same
        self.admin_edit(admin, hide_paid_orders='on')
        self.assertTrue(self.R.hide_paid_orders)
        self.assertFalse(User.objects.get(pk=self.CC.pk).has_feature('view_reports'))
        self.admin_edit(admin)
        self.assertFalse(User.objects.get(pk=self.C.pk).has_feature('view_reports'))
        self.assertTrue(User.objects.get(pk=self.CC.pk).has_feature('view_reports'))

    def test_bad_hours_never_block_saving_when_the_switch_is_off(self):
        admin = User.objects.create_user('sysadmin', password=PW, role=role('administrator'), is_staff=True)
        self.R.hide_paid_after_hours = 5
        self.R.save(update_fields=['hide_paid_after_hours'])
        self.admin_edit(admin, hide_paid_after_hours='abc', address='new address')
        self.assertEqual((self.R.address, self.R.hide_paid_after_hours), ('new address', 5))
        # with the switch being turned on the hours must be right
        self.admin_edit(admin, hide_paid_orders='on', hide_paid_after_hours='0')
        self.assertFalse(self.R.hide_paid_orders)

    def test_marketplace_order_being_cooked_stays_without_its_table(self):
        from marketplace_link.models import MarketplaceLink, MarketplaceOrder
        self.switch(True, 1)
        o = self.order(paid_hours_ago=3, status='preparing')
        Order.objects.filter(pk=o.pk).update(status='preparing')
        link = MarketplaceLink.objects.create(restaurant=self.R, owner=self.M)    # no table (removed)
        MarketplaceOrder.objects.create(order=o, link=link, marketplace_order='MP-1')
        ids = [x['id'] for x in self.api(self.C).get('/api/v1/orders/').json()['orders']]
        self.assertIn(o.id, ids)
        Order.objects.filter(pk=o.pk).update(status='served')
        ids = [x['id'] for x in self.api(self.C).get('/api/v1/orders/').json()['orders']]
        self.assertNotIn(o.id, ids)

    def test_branch_run_by_the_main_owner_never_touches_the_main_restaurant(self):
        from orders.closed_bills import revoke_staff_reports, switch_applies
        from restaurant.models_restaurant import Restaurant
        web(self.M).get('/admin-panel/roles-permissions/')
        branch = Restaurant.objects.create(name='Own branch', address='b', main_owner=self.M, branch_owner=self.M,
                                           parent_restaurant=self.R, is_main_restaurant=False, qr_code='SMQB9')
        self.assertFalse(switch_applies(branch))
        revoke_staff_reports(branch)
        self.assertTrue(User.objects.get(pk=self.C.pk).has_feature('view_reports'))

    def test_new_permission_sets_leave_reports_out_while_on(self):
        self.switch(True, 1)
        web(self.M).get('/admin-panel/roles-permissions/')
        cc = RolePermissionSet.objects.get(owner=self.M, role_name='customer_care')
        self.assertFalse(cc.features.filter(slug='view_reports').exists())
        self.assertTrue(cc.features.exists())
        mgr = RolePermissionSet.objects.get(owner=self.M, role_name='manager')
        self.assertTrue(mgr.features.filter(slug='view_reports').exists())

    # ── system admin ──
    def test_system_admin_sees_the_setting(self):
        admin = User.objects.create_user('sysadmin', password=PW, role=role('administrator'), is_staff=True)
        self.switch(True, 4)
        d = web(admin).get(f'/system-admin/restaurant-details/{self.R.id}/').json()
        self.assertEqual((d['hide_paid_orders'], d['hide_paid_after_hours']), (True, 4))
        self.assertContains(web(admin).get('/system-admin/restaurants/'), 'edit_hide_paid_orders')
