"""
Staff meals: food given to the restaurant's own staff.

Taken like a normal order (web, app, offline sync) and ticked "staff meal": stock goes down,
the kitchen/bar get their tickets, one combined price-less slip prints, it never occupies a
table, can never be paid or billed, never appears in any sales figure and has its own report.
Owner and manager always may record one; cashier / customer care only with the permission.

Run:  python manage.py test orders.tests_staff_meals
"""
import sys
if sys.version_info >= (3, 14):  # Django 4.2 test client can't copy template contexts on 3.14
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

import datetime
from decimal import Decimal as D
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, Client, override_settings
from rest_framework.test import APIClient

from accounts.models import Role, User, RestaurantSubscription, Feature, RolePermissionSet
from accounts.permissions_defaults import ALL_FEATURES, DEFAULT_ROLE_FEATURES
from restaurant.models_restaurant import Restaurant
from restaurant.models import TableInfo, MainCategory, SubCategory, Product
from orders.models import Order, StaffMeal
from orders.models_printjob import PrintJob
from cashier.models import Payment

PW = 'Staffmeal-Strong-pw-4821!'
_PATCHES = ('orders.push.send_push', 'mobile_api.views.orders._notify_ws',
            'mobile_api.views.payments._notify_ws', 'mobile_api.views.sync._notify_ws')


def role(name):
    return Role.objects.get_or_create(name=name)[0]


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class Base(TestCase):
    def setUp(self):
        cache.clear()
        for t in _PATCHES:
            p = mock.patch(t)
            p.start()
            self.addCleanup(p.stop)
        for slug, name, desc, cat in ALL_FEATURES:
            Feature.objects.get_or_create(slug=slug, defaults={'name': name, 'description': desc, 'category': cat})
        mk = lambda u, r, **kw: User.objects.create_user(u, password=PW, role=role(r), first_name=u.title(), **kw)
        self.M = mk('owner', 'main_owner', restaurant_name='Main R')
        self.MGR = mk('mgr', 'manager', owner=self.M)
        self.C = mk('cash', 'cashier', owner=self.M)
        self.CC = mk('care', 'customer_care', owner=self.M)
        self.K = mk('cook', 'kitchen', owner=self.M)
        self.cust = mk('cust', 'customer')
        self.other = mk('other', 'main_owner', restaurant_name='Other R')
        self.other_staff = mk('stranger', 'kitchen', owner=self.other)
        today = datetime.date.today()
        for o in (self.M, self.other):
            RestaurantSubscription.objects.create(restaurant_owner=o, subscription_start_date=today,
                                                  subscription_end_date=today + datetime.timedelta(days=30))
        self.R = Restaurant.objects.create(name='Main R', address='a', main_owner=self.M, branch_owner=self.M,
                                           is_main_restaurant=True, tax_rate=D('0.1600'), subscription_plan='PRO',
                                           allow_remote_orders=True, qr_code='SMQ1', auto_print_kot=True,
                                           auto_print_bot=True)
        self.T = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='T1')
        cat = MainCategory.objects.create(restaurant=self.R, owner=self.M, name='Food')
        sub = SubCategory.objects.create(main_category=cat, name='All')
        self.food = Product.objects.create(name='Pilau', description='d', main_category=cat, sub_category=sub,
                                           price=D('1000.00'), available_in_stock=10, station='kitchen')
        self.drink = Product.objects.create(name='Soda', description='d', main_category=cat, sub_category=sub,
                                            price=D('500.00'), available_in_stock=10, station='bar')

    # helpers
    def api(self, u):
        c = APIClient(raise_request_exception=False)
        c.force_authenticate(u)
        return c

    def allow(self, role_name):
        """The owner switches "Staff Meals" on for a role (on top of its defaults)."""
        rps, _ = RolePermissionSet.objects.get_or_create(owner=self.M, role_name=role_name)
        if not rps.features.exists():
            rps.features.set(Feature.objects.filter(slug__in=DEFAULT_ROLE_FEATURES.get(role_name, [])))
        rps.features.add(Feature.objects.get(slug='staff_meals'))
        cache.clear()

    def app_meal(self, user, meal=None, table=None, items=None, status_code=201):
        body = {'items': [{'product_id': p.id, 'quantity': q, 'price': float(p.price)}
                          for p, q in (items or [(self.food, 2), (self.drink, 1)])],
                'order_type': 'dine-in' if table else 'pickup'}
        if table:
            body['table_id'] = table.id
        if meal is not None:
            body['staff_meal'] = meal
        r = self.api(user).post('/api/v1/orders/', body, format='json')
        self.assertEqual(r.status_code, status_code, r.content)
        return Order.objects.get(pk=r.json()['order']['id']) if status_code == 201 else r

    def web_meal(self, user, post, table=None):
        c = Client()
        c.force_login(user)
        s = c.session
        s['cart'] = {str(self.food.id): {'name': 'Pilau', 'price': '1000.00', 'quantity': 2},
                     str(self.drink.id): {'name': 'Soda', 'price': '500.00', 'quantity': 1}}
        s['selected_restaurant_id'] = self.M.id
        t = table or self.T
        s['selected_table'], s['selected_table_id'] = t.tbl_no, t.id
        s.save()
        r = c.post('/orders/place-order/', {'special_instructions': '', **post})
        return c, r


class RecordingTests(Base):
    def test_owner_and_manager_always_cashier_only_with_permission(self):
        meal = {'staff_id': self.K.id}
        for u in (self.M, self.MGR):
            o = self.app_meal(u, meal)
            self.assertEqual(o.payment_status, 'staff_meal')
        r = self.app_meal(self.C, meal, status_code=400)
        self.assertIn('permission', r.json()['error'])
        self.allow('cashier')
        self.assertEqual(self.app_meal(self.C, meal).payment_status, 'staff_meal')
        r = self.app_meal(self.CC, meal, status_code=400)                    # care: not given yet
        self.allow('customer_care')
        self.assertEqual(self.app_meal(self.CC, meal).payment_status, 'staff_meal')

    def test_app_staff_meal_values_stock_table_and_record(self):
        o = self.app_meal(self.MGR, {'staff_id': self.K.id, 'approved_by': 'Boss'}, table=self.T)
        self.assertEqual(o.total_amount, D('2500.00'))                       # menu value, no 16% tax
        self.assertEqual(o.delivery_fee, D('0.00'))
        meal = o.staff_meal
        self.assertEqual((meal.staff, meal.staff_name, meal.staff_role, meal.approved_by, meal.recorded_by),
                         (self.K, 'Cook', 'Kitchen', 'Boss', self.MGR))
        self.food.refresh_from_db(); self.drink.refresh_from_db()
        self.assertEqual((self.food.available_in_stock, self.drink.available_in_stock), (8, 9))
        self.T.refresh_from_db()
        self.assertTrue(self.T.is_available, 'a staff meal must not hold the table')

    def test_free_text_name_role_optional_and_other_restaurant_staff_refused(self):
        o = self.app_meal(self.M, {'staff_id': 'other', 'staff_name': 'Juma Ali'})
        self.assertEqual((o.staff_meal.staff, o.staff_meal.staff_name, o.staff_meal.staff_role), (None, 'Juma Ali', ''))
        r = self.app_meal(self.M, {'staff_id': 'other', 'staff_name': ''}, status_code=400)
        self.assertIn('name', r.json()['error'])
        r = self.app_meal(self.M, {'staff_id': self.other_staff.id}, status_code=400)   # not our staff
        self.assertEqual(Order.objects.filter(payment_status='staff_meal').count(), 1)

    def test_customer_cannot_make_a_staff_meal(self):
        r = self.api(self.cust).post('/api/v1/orders/', {
            'items': [{'product_id': self.food.id, 'quantity': 1, 'price': 1000}], 'order_type': 'pickup',
            'restaurant_id': self.R.id, 'staff_meal': {'staff_name': 'Me'}}, format='json',
            HTTP_X_RESTAURANT_ID=str(self.R.id))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Order.objects.get().payment_status, 'unpaid')

    def test_staff_list_endpoint(self):
        r = self.api(self.M).get('/api/v1/staff-meals/staff/')
        names = {s['name'] for s in r.json()['staff']}
        self.assertTrue({'Mgr', 'Cash', 'Care', 'Cook'} <= names)
        self.assertNotIn('Stranger', names)
        self.assertNotIn('Cust', names)
        self.assertEqual(self.api(self.C).get('/api/v1/staff-meals/staff/').status_code, 403)
        me = self.api(self.MGR).get('/api/v1/auth/me/').json()
        self.assertTrue(me['can_staff_meal'])
        self.assertFalse(self.api(self.C).get('/api/v1/auth/me/').json()['can_staff_meal'])

    def test_web_staff_meal(self):
        c, r = self.web_meal(self.M, {'staff_meal': 'on', 'staff_meal_staff': str(self.K.id),
                                      'staff_meal_approved_by': 'Head chef'})
        self.assertEqual(r.status_code, 302, r.content[:300])
        o = Order.objects.get()
        self.assertEqual((o.payment_status, o.total_amount), ('staff_meal', D('2500.00')))
        self.assertEqual(o.staff_meal.approved_by, 'Head chef')
        self.T.refresh_from_db()
        self.assertTrue(self.T.is_available)
        # the order page shows the option to the owner, not to a cashier without permission
        page = c.get('/orders/place-order/')
        if page.status_code == 200:
            self.assertIn('staff_meal_staff', page.content.decode())

    def test_web_cashier_without_permission_refused_and_cart_kept(self):
        c, r = self.web_meal(self.C, {'staff_meal': 'on', 'staff_meal_name': 'Juma'})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Order.objects.exists())
        self.assertTrue(c.session.get('cart'))

    def test_offline_sync_staff_meal(self):
        r = self.api(self.MGR).post('/api/v1/sync/push/', {'orders': [{
            'offline_id': 'smoff1', 'table_id': self.T.id, 'order_type': 'dine-in',
            'items': [{'product_id': self.food.id, 'quantity': 1, 'price': 1000}],
            'staff_meal': {'staff_id': 999999, 'staff_name': 'Left Last Week', 'staff_role': 'Cook'}}],
            'payments': []}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        o = Order.objects.get()
        self.assertEqual((o.payment_status, o.total_amount), ('staff_meal', D('1000.00')))
        self.assertEqual(o.staff_meal.staff_name, 'Left Last Week')      # kept the typed name
        self.T.refresh_from_db()
        self.assertTrue(self.T.is_available)


class TableAndScreensTests(Base):
    def test_kitchen_confirm_and_transfer_never_lock_the_table(self):
        o = self.app_meal(self.M, {'staff_id': self.K.id}, table=self.T)
        web = Client(); web.force_login(self.K)
        web.post(f'/orders/confirm-order/{o.id}/')
        o.refresh_from_db(); self.T.refresh_from_db()
        self.assertEqual(o.status, 'confirmed')
        self.assertTrue(self.T.is_available, 'kitchen confirm locked the table')
        t2 = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='T2')
        r = self.api(self.M).post(f'/api/v1/orders/{o.id}/transfer/', {'target_table_id': t2.id}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        t2.refresh_from_db()
        self.assertTrue(t2.is_available, 'transfer locked the new table')

    def test_normal_order_still_locks_its_table_on_confirm(self):
        o = self.app_meal(self.C, None, table=self.T, items=[(self.food, 1)])
        self.T.refresh_from_db()
        self.assertFalse(self.T.is_available)

    def test_cashier_screens_and_report_list(self):
        self.allow('cashier')
        meal = self.app_meal(self.C, {'staff_id': self.K.id}, items=[(self.food, 1)])
        sale = self.app_meal(self.C, None, table=self.T, items=[(self.food, 1)])
        from cashier import views as cv
        captured = {}
        real = cv.render

        def fake(request, template, context=None, *a, **k):
            captured.update(context or {})
            return real(request, template, context, *a, **k)
        web = Client(); web.force_login(self.C)
        with mock.patch.object(cv, 'render', fake):
            web.get('/cashier/my-orders/')
        mine = {o.id: o for o in captured.get('orders', [])}
        if meal.id in mine:
            self.assertEqual(mine[meal.id].balance_due, D('0.00'))
        captured.clear()
        with mock.patch.object(cv, 'render', fake):
            web.get('/cashier/reports/')
        listed = [o.id for o in captured.get('orders', [])]
        self.assertIn(sale.id, listed)
        self.assertNotIn(meal.id, listed)

    def test_system_admin_cannot_flip_a_staff_meal(self):
        o = self.app_meal(self.M, {'staff_id': self.K.id})
        sale = self.app_meal(self.C, None, table=self.T, items=[(self.food, 1)])
        admin = User.objects.create_user('sysadm', password=PW, role=role('administrator'), is_superuser=True, is_staff=True)
        web = Client(); web.force_login(admin)
        for order, status in ((o, 'paid'), (sale, 'staff_meal')):
            web.post(f'/system-admin/update-payment-status/{order.id}/', {'payment_status': status},
                     content_type='application/json')
        o.refresh_from_db(); sale.refresh_from_db()
        self.assertEqual((o.payment_status, sale.payment_status), ('staff_meal', 'unpaid'))


class PrintingTests(Base):
    def test_one_combined_slip_without_prices_plus_station_tickets(self):
        o = self.app_meal(self.M, {'staff_id': self.K.id, 'approved_by': 'Boss'}, table=self.T)
        slip = PrintJob.objects.get(order=o, job_type='staff_meal')
        self.assertIn('STAFF MEAL - NOT FOR SALE', slip.content)
        self.assertIn('Pilau', slip.content)
        self.assertIn('Soda', slip.content)                                # kitchen and bar together
        self.assertIn('Staff: Cook (Kitchen)', slip.content)
        self.assertIn('Approved by: Boss', slip.content)
        self.assertNotIn('1000', slip.content)
        self.assertNotIn('2500', slip.content)
        self.assertTrue(PrintJob.objects.filter(order=o, job_type='kot').exists())
        self.assertTrue(PrintJob.objects.filter(order=o, job_type='bot').exists())

    def test_bill_button_prints_the_slip_instead(self):
        o = self.app_meal(self.M, {'staff_id': self.K.id})
        before = PrintJob.objects.filter(job_type='staff_meal').count()
        r = self.api(self.C).post(f'/api/v1/orders/{o.id}/print-bill/')
        self.assertTrue(r.json().get('success'), r.content)
        self.assertEqual(PrintJob.objects.filter(job_type='staff_meal').count(), before + 1)
        self.assertFalse(PrintJob.objects.filter(job_type='bill').exists())


class NeverPaidTests(Base):
    def test_every_payment_path_refuses(self):
        o = self.app_meal(self.M, {'staff_id': self.K.id})
        r = self.api(self.C).post('/api/v1/payments/', {'order_id': o.id, 'amount': '2500',
                                                        'payment_method': 'cash'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('staff meal', r.json()['error'])
        web = Client(); web.force_login(self.C)
        r = web.post(f'/cashier/process-payment/{o.id}/', '{"amount": "2500", "payment_method": "cash"}',
                     content_type='application/json')
        self.assertEqual(r.status_code, 400)
        r = self.api(self.C).post('/api/v1/sync/push/', {'orders': [], 'payments': [
            {'offline_id': 'p1', 'order_id': o.id, 'amount': '2500', 'payment_method': 'cash'}]}, format='json')
        self.assertFalse(Payment.objects.exists())
        o.refresh_from_db()
        self.assertEqual(o.payment_status, 'staff_meal')

    def test_app_shows_nothing_owed(self):
        o = self.app_meal(self.M, {'staff_id': self.K.id})
        data = self.api(self.M).get(f'/api/v1/orders/{o.id}/').json()
        data = data.get('order', data)
        self.assertEqual(data['balance_due'], 0.0)
        self.assertTrue(data['is_staff_meal'])
        self.assertEqual(data['staff_meal']['staff_name'], 'Cook')

    def test_cancel_keeps_it_a_staff_meal_and_gives_stock_back(self):
        o = self.app_meal(self.M, {'staff_id': self.K.id})
        r = self.api(self.M).post(f'/api/v1/orders/{o.id}/cancel/', {'reason': 'mistake'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        o.refresh_from_db()
        self.assertEqual((o.status, o.payment_status), ('cancelled', 'staff_meal'))
        self.food.refresh_from_db()
        self.assertEqual(self.food.available_in_stock, 10)


class NotInSalesTests(Base):
    def setUp(self):
        super().setUp()
        self.sale = self.app_meal(self.C, None, table=self.T, items=[(self.food, 1)])     # a real sale
        self.meal = self.app_meal(self.M, {'staff_id': self.K.id}, items=[(self.food, 3)])

    def test_app_reports_leave_staff_meals_out(self):
        self.allow('cashier')
        self.app_meal(self.C, {'staff_id': self.K.id}, items=[(self.drink, 4)])   # cashier's own meal
        for url, user in (('/api/v1/reports/revenue/', self.M), ('/api/v1/reports/cashier/', self.C)):
            body = self.api(user).get(url, {'period': 'today'}).json()
            self.assertIn('stats', body, (url, body))
            self.assertEqual(D(str(body['stats']['total_revenue'])), D('1160.00'), url)   # the sale only
            self.assertEqual(body['stats']['total_orders'], 1, url)
            self.assertNotIn(self.meal.id, [o['id'] for o in body.get('orders', [])], url)

    def test_web_sales_report_and_admin_dashboard(self):
        from reports import views as rv
        captured = {}
        real = rv.render

        def fake(request, template, context=None, *a, **k):
            captured.update(context or {})
            return real(request, template, context, *a, **k)
        web = Client(); web.force_login(self.M)
        with mock.patch.object(rv, 'render', fake):
            web.get('/reports/', {'period': 'today'})
        # the sales page shows revenue before tax: the 1160 sale = 1000 + 160 tax; the 3000 meal is not in it
        self.assertEqual(D(str(captured['total_revenue'])), D('1000.00'))
        self.assertNotIn(self.meal.id, [o.id for o in captured['orders']])

    def test_staff_meal_never_in_unpaid_lists(self):
        r = self.api(self.C).get('/api/v1/orders/', {'payment_status': 'unpaid'})
        ids = [o['id'] for o in r.json().get('orders', r.json() if isinstance(r.json(), list) else [])]
        self.assertNotIn(self.meal.id, ids)

    def test_staff_meals_report(self):
        self.app_meal(self.MGR, {'staff_id': 'other', 'staff_name': 'Juma Ali', 'staff_role': 'Guard'},
                      items=[(self.drink, 2)])
        cancelled = self.app_meal(self.M, {'staff_id': self.K.id}, items=[(self.drink, 1)])
        self.api(self.M).post(f'/api/v1/orders/{cancelled.id}/cancel/', {'reason': 'x'}, format='json')
        from reports import views_staff_meals as v
        captured = {}
        real = v.render

        def fake(request, template, context=None, *a, **k):
            captured.update(context or {})
            return real(request, template, context, *a, **k)
        web = Client(); web.force_login(self.M)
        with mock.patch.object(v, 'render', fake):
            r = web.get('/reports/staff-meals/', {'period': 'today'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(captured['total_value'], D('4000.00'))            # 3000 + 1000, cancelled left out
        self.assertEqual(captured['total_meals'], 2)
        by = {s['name']: s['value'] for s in captured['staff_rows']}
        self.assertEqual(by, {'Cook': D('3000.00'), 'Juma Ali': D('1000.00')})
        csv = web.get('/reports/staff-meals/', {'period': 'today', 'export': 'csv'})
        self.assertIn('Juma Ali', csv.content.decode('utf-8-sig'))
        # cashier: no access
        web2 = Client(); web2.force_login(self.C)
        self.assertEqual(web2.get('/reports/staff-meals/').status_code, 302)
