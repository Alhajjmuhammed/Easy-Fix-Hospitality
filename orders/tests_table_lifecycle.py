"""
A table through a working day, on the app (API) and the website at the same time: an order
makes it busy everywhere, paying / cancelling the last open order frees it everywhere, a
second order keeps it busy, transfer moves the busy state, and "Available" is refused while
an open order holds it. "Everywhere" = the app's table list and sync, the website's table
picker and the owner's tables page.

Run:  python manage.py test orders.tests_table_lifecycle
"""
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from django.test import Client

from orders.models import Order
from restaurant.models import TableInfo
from orders.tests_staff_meals import Base


def web(user):
    c = Client()
    c.force_login(user)
    return c


class TableLifecycleTests(Base):
    def setUp(self):
        super().setUp()
        self.T2 = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='LC2')

    # what every screen says about a table
    def app_free(self, table, user=None):
        tables = self.api(user or self.C).get('/api/v1/tables/').json()['tables']
        return next(t['is_available'] for t in tables if t['id'] == table.id)

    def sync_free(self, table):
        tables = self.api(self.CC).get('/api/v1/sync/pull/').json()['tables']
        return next(t['is_available'] for t in tables if t['id'] == table.id)

    def owner_page_free(self, table):
        html = web(self.M).get('/admin-panel/tables/?per_page=100').content.decode()
        start = html.index(f'data-table-id="{table.id}"')
        end = html.find('data-table-id="', start + 20)              # this table's card only
        card = html[start:end if end > 0 else start + 2500]
        return 'table-occupied' not in card

    def assert_state(self, table, free):
        self.assertEqual(self.app_free(table), free, 'app table list (cashier)')
        self.assertEqual(self.app_free(table, self.CC), free, 'app table list (customer care)')
        self.assertEqual(self.sync_free(table), free, 'app sync (offline copy)')
        self.assertEqual(self.owner_page_free(table), free, 'owner tables page')
        self.assertEqual(self.picker_free(table), free, 'website table picker')

    def picker_free(self, table):
        html = web(self.CC).get('/orders/table/').content.decode()
        self.assertIn('id="tablesGrid"', html)                     # the grid the page refreshes
        start = html.index(f"selectTable({table.id},")
        card = html[html.rfind('table-card', 0, start):start]
        return 'available' in card and 'occupied' not in card

    def place(self, table, user=None):
        r = self.api(user or self.CC).post('/api/v1/orders/', {
            'items': [{'product_id': self.food.id, 'quantity': 1, 'price': 1000}],
            'order_type': 'dine-in', 'table_id': table.id}, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        return Order.objects.get(pk=r.json()['order']['id'])

    def pay(self, order, amount):
        r = self.api(self.C).post('/api/v1/payments/', {
            'order_id': order.id, 'amount': str(amount), 'payment_method': 'cash'}, format='json')
        self.assertEqual(r.status_code, 201, r.content)

    def test_a_table_through_the_day(self):
        self.assert_state(self.T, True)
        a = self.place(self.T)                                   # first guests order (app)
        self.assert_state(self.T, False)
        b = self.place(self.T, self.C)                           # a second order on the same table
        a.refresh_from_db()
        self.pay(a, a.total_amount)                              # first bill paid: second still open
        self.assert_state(self.T, False)
        b.refresh_from_db()
        self.pay(b, b.total_amount / 2)                          # part paid: still busy
        self.assert_state(self.T, False)
        self.pay(b, b.total_amount / 2)                          # last bill closed: free everywhere
        self.assert_state(self.T, True)

    def test_cancel_frees_and_transfer_moves(self):
        o = self.place(self.T)
        r = self.api(self.C).post(f'/api/v1/orders/{o.id}/transfer/', {'target_table_id': self.T2.id}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_state(self.T, True)
        self.assert_state(self.T2, False)
        r = self.api(self.C).post(f'/api/v1/orders/{o.id}/cancel/', {'reason': 'left'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_state(self.T2, True)

    def test_available_switch_on_the_website(self):
        o = self.place(self.T)
        owner = web(self.M)
        d = owner.post('/admin-panel/tables/toggle-status/', {'table_id': self.T.id, 'action': 'free'}).json()
        self.assertFalse(d['success'])                           # an open order holds it: refused, says which
        self.assertIn(o.order_number, d['message'])
        self.assert_state(self.T, False)
        self.pay(o, o.total_amount)
        self.assert_state(self.T, True)
        # owner marks an empty table occupied (e.g. reserved), then available again: seen everywhere
        self.assertTrue(owner.post('/admin-panel/tables/toggle-status/', {'table_id': self.T.id, 'action': 'occupy'}).json()['success'])
        self.assert_state(self.T, False)
        self.assertTrue(owner.post('/admin-panel/tables/toggle-status/', {'table_id': self.T.id, 'action': 'free'}).json()['success'])
        self.assert_state(self.T, True)
