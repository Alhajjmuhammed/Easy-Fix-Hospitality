"""
Who is really stopped when a restaurant is blocked, expires, or is switched off?

One row per person (owner, branch owner, every staff role, branch staff, customer) and
per way in (web page with an open session, web login, app login, app with a saved token,
app endpoints with their own permission lists, print client, live WebSocket).

Run:  python manage.py test accounts.tests_blocking_matrix
"""
import datetime
import sys
from decimal import Decimal
from unittest import mock

import django.test.client as _dtc
from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.test import TestCase, Client, override_settings
from rest_framework.authtoken.models import Token

from accounts.models import Role, User, RestaurantSubscription
from restaurant.models_restaurant import Restaurant
from restaurant.models import TableInfo, MainCategory, SubCategory, Product

if sys.version_info >= (3, 14):
    _dtc.store_rendered_templates = lambda *a, **k: None

PW = 'Matrix-Strong-pw-4821!'
REST = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'mobile_api.authentication.ExpiringTokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    # Same as production_settings
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
        'mobile_api.permissions.IsSubscriptionActive',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 100,
}


def role(name):
    return Role.objects.get_or_create(name=name)[0]


@override_settings(REST_FRAMEWORK=REST,
                   CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class BlockingMatrix(TestCase):
    def setUp(self):
        cache.clear()
        self._p = [mock.patch('orders.push.send_push'),
                   mock.patch('orders.push._in_background', lambda fn, *a: None)]
        for p in self._p:
            p.start()
        mk = lambda u, r, **kw: User.objects.create_user(f'm_{u}', password=PW, role=role(r),
                                                         email=f'm_{u}@x.test', **kw)
        self.admin = User.objects.create_user('m_admin', password=PW, role=role('administrator'),
                                              is_staff=True, is_superuser=True)
        self.main = mk('main', 'main_owner', restaurant_name='Main R')
        self.bown = mk('bown', 'branch_owner', restaurant_name='Branch R')
        self.people = {
            'main_owner': self.main,
            'manager': mk('mgr', 'manager', owner=self.main),
            'cashier': mk('cash', 'cashier', owner=self.main),
            'customer_care': mk('cc', 'customer_care', owner=self.main),
            'kitchen': mk('kit', 'kitchen', owner=self.main),
            'bar': mk('bar', 'bar', owner=self.main),
            'rider': mk('rider', 'delivery_rider', owner=self.main),
            'branch_owner': self.bown,
            'branch_cashier': mk('bcash', 'cashier', owner=self.bown),
            'branch_kitchen': mk('bkit', 'kitchen', owner=self.bown),
        }
        self.single = mk('single', 'owner', restaurant_name='Single R')
        self.people['single_owner'] = self.single
        self.people['single_cashier'] = mk('scash', 'cashier', owner=self.single)
        self.customer = User.objects.create_user('m_customer', password=PW, role=role('customer'),
                                                 email='m_c@x.test')
        self.r_main = Restaurant.objects.create(
            name='Main R', address='a', main_owner=self.main, branch_owner=self.main,
            is_main_restaurant=True, qr_code='MQRMAIN', menu_qr_code='MMENUMAIN',
            allow_remote_orders=True, subscription_plan='PRO')
        self.r_branch = Restaurant.objects.create(
            name='Branch R', address='b', main_owner=self.main, branch_owner=self.bown,
            is_main_restaurant=False, parent_restaurant=self.r_main, qr_code='MQRBR',
            menu_qr_code='MMENUBR', allow_remote_orders=True, subscription_plan='PRO')
        self.r_single = Restaurant.objects.create(
            name='Single R', address='c', main_owner=self.single, branch_owner=self.single,
            is_main_restaurant=True, qr_code='MQRSINGLE', menu_qr_code='MMENUSINGLE',
            allow_remote_orders=True, subscription_plan='SINGLE')
        today = datetime.date.today()
        self.sub = RestaurantSubscription.objects.create(
            restaurant_owner=self.main, subscription_start_date=today - datetime.timedelta(days=1),
            subscription_end_date=today + datetime.timedelta(days=30))
        self.sub_single = RestaurantSubscription.objects.create(
            restaurant_owner=self.single, subscription_start_date=today - datetime.timedelta(days=1),
            subscription_end_date=today + datetime.timedelta(days=30))
        for r, owner in ((self.r_main, self.main), (self.r_branch, self.bown), (self.r_single, self.single)):
            TableInfo.objects.create(restaurant=r, owner=owner, tbl_no=f'T{r.id}')
            cat = MainCategory.objects.create(restaurant=r, owner=owner, name=f'Cat{r.id}')
            sc = SubCategory.objects.create(main_category=cat, name=f'Sub{r.id}')
            Product.objects.create(name=f'Dish{r.id}', description='d', main_category=cat, sub_category=sc,
                                   price=Decimal('100.00'), available_in_stock=50)
        self.tokens = {k: Token.objects.create(user=u).key for k, u in self.people.items()}
        self.cust_token = Token.objects.create(user=self.customer).key

    def tearDown(self):
        for p in self._p:
            p.stop()
        cache.clear()


    # ---------------------------------------------------------------- probes
    def web_session(self, user):
        c = Client()
        c.force_login(user)
        r = c.get('/admin-panel/')
        loc = r.headers.get('Location', '') if r.status_code == 302 else ''
        # stopped = sent to the blocked page, or logged out (switched-off account)
        return 'BLOCKED' if ('access-blocked' in loc or '/accounts/login' in loc) else f'open({r.status_code})'

    def web_login(self, user):
        c = Client()
        r = c.post('/accounts/login/', {'username': user.username, 'password': PW}, REMOTE_ADDR='10.9.9.9')
        if r.status_code == 302:
            loc = r.headers['Location']
            if 'access-blocked' in loc:
                return 'BLOCKED'
            r2 = c.get(loc)
            if r2.status_code == 302 and 'access-blocked' in r2.headers.get('Location', ''):
                return 'BLOCKED'
            return f'in({loc})'
        return 'refused'

    def app_login(self, user):
        r = Client().post('/api/v1/auth/login/', {'username': user.username, 'password': PW},
                          content_type='application/json', REMOTE_ADDR='10.9.9.8')
        if r.status_code == 200:
            return 'in'
        self.last_app_login_error = r.json().get('error', '')
        return f'refused({r.status_code})'

    def api(self, key, path, method='get'):
        r = getattr(Client(), method)(path, HTTP_AUTHORIZATION=f'Token {key}')
        body = r.content.decode()[:300]
        if r.status_code == 401:
            return 'SIGNEDOUT(401)'  # logged out without the reason: not good enough
        if r.status_code == 403 and ('access_blocked' in body or 'subscription' in body.lower()):
            return 'BLOCKED'
        return f'open({r.status_code})'

    def ws(self, user):
        from restaurant_system.asgi import application
        key = Token.objects.get_or_create(user=user)[0].key
        owner_id = (user.owner_id or user.id)

        async def go():
            com = WebsocketCommunicator(application, f'/ws/restaurant/{owner_id}/?token={key}',
                                        headers=[(b'origin', b'https://hospitality.easyfixsoft.com')])
            ok, _ = await com.connect()
            await com.disconnect()
            return ok
        # channels closes "old" DB connections around each database call; inside a TestCase on
        # PostgreSQL (CONN_MAX_AGE > 0) that would close the test's own connection
        with mock.patch('channels.db.close_old_connections'):
            return 'open' if async_to_sync(go)() else 'BLOCKED'

    def customer_view(self, restaurant):
        h = {'HTTP_AUTHORIZATION': f'Token {self.cust_token}'}
        data = Client().get('/api/v1/restaurants/', **h).json()
        rows = data.get('results', data.get('restaurants', [])) if isinstance(data, dict) else data
        listed = any(isinstance(r, dict) and r.get('id') == restaurant.id for r in rows)
        menu = Client().get(f'/api/v1/menu/?restaurant_id={restaurant.id}', **h)
        product = Product.objects.filter(main_category__restaurant=restaurant).first()
        order = Client().post('/api/v1/orders/', {
            'restaurant_id': restaurant.id, 'order_type': 'pickup', 'delivery_phone': '0700000000',
            'items': [{'product_id': product.id, 'quantity': 1, 'price': 100}]},
            content_type='application/json', HTTP_X_RESTAURANT_ID=str(restaurant.id), **h)
        return {'listed': listed, 'menu': menu.status_code == 200, 'order': order.status_code == 201,
                'raw': f'listed={listed} menu={menu.status_code} order={order.status_code}'}

    COLS = ['web-open', 'web-login', 'app-login', 'app-orders', 'app-me', 'loyalty', 'language',
            'printjobs', 'websocket']

    def matrix(self, title):
        # The refused logins of an earlier round must not lock anyone out (django-axes)
        from axes.utils import reset as axes_reset
        axes_reset()
        cache.clear()  # and the per-IP login rate limit of the earlier round
        print(f'\n===== {title}')
        print(f"{'person':16} " + ' '.join(f'{c:13}' for c in self.COLS))
        rows = {}
        for k, u in self.people.items():
            u.refresh_from_db()
            key = self.tokens[k]
            if not Token.objects.filter(key=key).exists():
                key = Token.objects.get_or_create(user=u)[0].key
                self.tokens[k] = key
            # token probes first: an app login replaces the user's tokens
            row = {'web-open': self.web_session(u), 'web-login': self.web_login(u),
                   'app-orders': self.api(key, '/api/v1/orders/'), 'app-me': self.api(key, '/api/v1/auth/me/'),
                   'loyalty': self.api(key, '/api/v1/loyalty/me/'),
                   'language': self.api(key, '/api/v1/auth/language/', 'post'),
                   'printjobs': self.api(key, '/orders/api/print-jobs/'), 'websocket': self.ws(u)}
            row['app-login'] = self.app_login(u)
            rows[k] = row
            print(f'{k:16} ' + ' '.join(f'{row[c]:13}' for c in self.COLS))
        cust = {}
        for r in (self.r_main, self.r_branch, self.r_single):
            cust[r.name] = self.customer_view(r)
            print(f"  customer -> {r.name:9}: {cust[r.name]['raw']}")
        return rows, cust

    def check(self, rows, cust, blocked, closed, disabled=()):
        """blocked: people who must be stopped everywhere; closed: restaurants customers must not use."""
        def stopped(v):
            return v.startswith('BLOCKED') or v.startswith('refused')
        for k, row in rows.items():
            if k in disabled:
                # switched off by the owner himself: simply logged out (no restaurant reason)
                for col in ('app-orders', 'app-me', 'loyalty', 'language', 'printjobs'):
                    self.assertEqual(row[col], 'SIGNEDOUT(401)', f'{k} at {col}: {row[col]}')
                self.assertTrue(stopped(row['web-login']) and stopped(row['app-login']))
            elif k in blocked:
                for col in self.COLS:
                    self.assertTrue(stopped(row[col]), f'{k} not stopped at {col}: {row[col]}')
            else:
                self.assertTrue(row['web-login'].startswith('in'), f'{k} wrongly stopped at web login')
                self.assertEqual(row['app-login'], 'in', f'{k} wrongly stopped at app login')
                self.assertEqual(row['app-orders'], 'open(200)', f'{k} wrongly stopped in the app')
                for col in ('web-open', 'app-me', 'loyalty', 'language'):
                    self.assertFalse(stopped(row[col]), f'{k} wrongly stopped at {col}: {row[col]}')
                if k != 'rider':
                    self.assertEqual(row['printjobs'], 'open(200)', f'{k} print queue wrongly refused')
                if k != 'rider':  # riders never use the restaurant screen / print queue
                    self.assertEqual(row['websocket'], 'open', f'{k} live screen wrongly refused')
        for name, c in cust.items():
            want = name not in closed
            self.assertEqual(c['listed'], want, f'customer list wrong for {name}')
            self.assertEqual(c['menu'], want, f'customer menu wrong for {name}')
            self.assertEqual(c['order'], want, f'customer order wrong for {name}: {c["raw"]}')

    MAIN_SIDE = {'main_owner', 'manager', 'cashier', 'customer_care', 'kitchen', 'bar', 'rider',
                 'branch_owner', 'branch_cashier', 'branch_kitchen'}
    BRANCH_SIDE = {'branch_owner', 'branch_cashier', 'branch_kitchen'}
    SINGLE_SIDE = {'single_owner', 'single_cashier'}

    # ---------------------------------------------------------------- scenarios
    def test_0_baseline(self):
        self.check(*self.matrix('BASELINE (all active)'), blocked=set(), closed=set())

    def test_1_admin_block_main(self):
        self.as_admin().post(f'/system-admin/block-restaurant/{self.main.id}/')
        self.check(*self.matrix('ADMIN BLOCK main restaurant'),
                   blocked=self.MAIN_SIDE, closed={'Main R', 'Branch R'})
        # the reason is shown at login, in the app too
        self.app_login(self.people['cashier'])
        self.assertIn('blocked', self.last_app_login_error.lower())
        # Unblock: everyone back
        self.as_admin().post(f'/system-admin/unblock-restaurant/{self.main.id}/')
        self.check(*self.matrix('UNBLOCKED main restaurant'), blocked=set(), closed=set())

    def test_2_expired_not_processed(self):
        self.expire(self.sub)
        self.check(*self.matrix('MAIN END DATE PASSED (+grace), nothing processed yet'),
                   blocked=self.MAIN_SIDE, closed={'Main R', 'Branch R'})

    def test_3_expired_processed(self):
        self.expire(self.sub_single)
        self.sub_single.update_subscription_status()
        self.check(*self.matrix('SINGLE END DATE PASSED and processed (accounts suspended)'),
                   blocked=self.SINGLE_SIDE, closed={'Single R'})
        self.app_login(self.people['single_cashier'])
        self.assertIn('expired', self.last_app_login_error.lower())

    def test_4_admin_block_branch_only(self):
        self.as_admin().post(f'/system-admin/block-restaurant/{self.bown.id}/')
        self.check(*self.matrix('ADMIN BLOCK the BRANCH only'),
                   blocked=self.BRANCH_SIDE, closed={'Branch R'})
        self.as_admin().post(f'/system-admin/unblock-restaurant/{self.bown.id}/')
        self.check(*self.matrix('UNBLOCKED the branch'), blocked=set(), closed=set())

    def test_5_deactivate_branch(self):
        self.as_admin().post('/system-admin/toggle-restaurant-status/', {'restaurant_id': self.r_branch.id})
        self.check(*self.matrix('DEACTIVATE BRANCH'), blocked=self.BRANCH_SIDE, closed={'Branch R'})
        self.as_admin().post('/system-admin/toggle-restaurant-status/', {'restaurant_id': self.r_branch.id})
        self.check(*self.matrix('REACTIVATE BRANCH'), blocked=set(), closed=set())

    def test_6_expired_then_given_more_days(self):
        """Days run out (accounts switched off), then the admin gives more days: everyone back,
        except a staff member the owner had disabled on purpose."""
        kitchen = self.people['kitchen']
        kitchen.is_active = False          # owner switched this account off himself
        kitchen.save()
        self.expire(self.sub)
        self.sub.update_subscription_status()
        self.check(*self.matrix('MAIN DAYS ENDED (processed)'),
                   blocked=self.MAIN_SIDE, closed={'Main R', 'Branch R'})
        self.as_admin().post(f'/system-admin/extend-subscription/{self.main.id}/', {'days': 30})
        self.check(*self.matrix('ADMIN GAVE 30 MORE DAYS'), blocked=set(), disabled={'kitchen'}, closed=set())

    def test_7_blocked_then_extended_stays_blocked_until_unblock(self):
        self.as_admin().post(f'/system-admin/block-restaurant/{self.main.id}/')
        self.as_admin().post(f'/system-admin/extend-subscription/{self.main.id}/', {'days': 30})
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.subscription_status, 'blocked', 'Unblock button must stay visible')
        self.check(*self.matrix('BLOCKED + EXTENDED (still blocked)'),
                   blocked=self.MAIN_SIDE, closed={'Main R', 'Branch R'})
        self.as_admin().post(f'/system-admin/unblock-restaurant/{self.main.id}/')
        self.check(*self.matrix('UNBLOCKED after extension'), blocked=set(), closed=set())

    def test_8_unblock_keeps_owner_disabled_staff_off(self):
        cashier = self.people['cashier']
        cashier.is_active = False
        cashier.save()
        self.as_admin().post(f'/system-admin/block-restaurant/{self.main.id}/')
        self.as_admin().post(f'/system-admin/unblock-restaurant/{self.main.id}/')
        self.check(*self.matrix('UNBLOCKED, cashier was disabled by the owner'),
                   blocked=set(), disabled={'cashier'}, closed=set())

    def test_9_global_rider_and_customers_never_stopped(self):
        from mobile_api.permissions import subscription_block_reason
        rider = User.objects.create_user('m_grider', password=PW, role=role('delivery_rider'),
                                         email='m_gr@x.test')          # no restaurant
        old_customer = User.objects.create_user('m_oldcust', password=PW, role=role('customer'),
                                                email='m_oc@x.test', owner=self.main)
        self.assertIsNone(subscription_block_reason(rider))
        self.as_admin().post(f'/system-admin/block-restaurant/{self.main.id}/')
        old_customer.refresh_from_db()
        self.assertTrue(old_customer.is_active, 'block switched off a customer account')
        self.assertEqual(self.app_login(rider), 'in')
        self.assertEqual(self.app_login(old_customer), 'in')

    def test_10_unblock_owner_running_own_branch_respects_dates(self):
        Restaurant.objects.create(name='Own Br', address='x', main_owner=self.main, branch_owner=self.main,
                                  is_main_restaurant=False, parent_restaurant=self.r_main,
                                  qr_code='MQROWN', menu_qr_code='MMENUOWN', subscription_plan='PRO')
        self.as_admin().post(f'/system-admin/block-restaurant/{self.main.id}/')
        self.expire(self.sub)
        self.as_admin().post(f'/system-admin/unblock-restaurant/{self.main.id}/')
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.subscription_status, 'expired')
        self.assertEqual(self.app_login(self.people['cashier'])[:7], 'refused')

    # helpers
    def as_admin(self):
        c = Client()
        c.force_login(self.admin)
        return c

    def expire(self, sub):
        today = datetime.date.today()
        sub.subscription_start_date = today - datetime.timedelta(days=60)
        sub.subscription_end_date = today - datetime.timedelta(days=sub.grace_period_days + 2)
        sub.save()
