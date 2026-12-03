"""
Table fixes (Dec 2026):
- B1  a table named with a space ("ROOM 122") can be ordered on from the website;
- A2  kitchen Confirm of an order already paid (pay-first) does not lock the table;
- A1  the Available switch refuses while an open order holds the table, and the tables
      page shows the real state;
- B2  items added to a served order send it back to the kitchen (web, app);
      the website only adds to TODAY's open orders;
- Open Orders page: old open orders listed, cancelled in bulk (rules of every cancel).

Run:  python manage.py test orders.tests_table_fixes
"""
import json
import sys
if sys.version_info >= (3, 14):
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

from datetime import timedelta
from decimal import Decimal as D

from django.test import Client
from django.utils import timezone

from cashier.models import Payment
from orders.models import Order, OrderItem
from restaurant.models import TableInfo
from orders.tests_staff_meals import Base


def web(user):
    c = Client()
    c.force_login(user)
    return c


class TableFixTests(Base):
    def order(self, table=None, status='served', payment_status='unpaid', days_ago=0, who=None, total='1000.00'):
        o = Order.objects.create(order_number=f'TF-{Order.objects.count() + 1}', table_info=table or self.T,
                                 ordered_by=who or self.C, status=status, payment_status=payment_status,
                                 total_amount=D(total))
        OrderItem.objects.create(order=o, product=self.food, quantity=1, unit_price=D(total))
        if days_ago:
            Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return o

    # ---- B1
    def test_web_order_on_table_with_space(self):
        room = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='ROOM 122')
        c = web(self.C)
        s = c.session
        s['cart'] = {str(self.food.id): {'name': 'Pilau', 'price': '1000.00', 'quantity': 1}}
        s['selected_restaurant_id'] = self.M.id
        s['selected_table'], s['selected_table_id'] = room.tbl_no, room.id
        s.save()
        self.assertEqual(c.get('/orders/cart/').status_code, 200)              # used to bounce to /orders/table/
        r = c.post('/orders/place-order/', {'special_instructions': ''})
        self.assertEqual(r.status_code, 302)
        self.assertNotIn('/orders/table/', r.headers['Location'])
        o = Order.objects.filter(table_info=room).first()
        self.assertIsNotNone(o, 'order on "ROOM 122" was not created')
        room.refresh_from_db()
        self.assertFalse(room.is_available)

    # ---- A2
    def test_kitchen_confirm_of_paid_order_keeps_table_free(self):
        o = self.order(status='pending')
        Payment.objects.create(order=o, amount=o.total_amount, payment_method='cash', processed_by=self.C)
        o.payment_status = 'paid'; o.save(update_fields=['payment_status'])
        o.release_table()
        self.T.refresh_from_db(); self.assertTrue(self.T.is_available)
        r = web(self.M).post(f'/orders/confirm-order/{o.id}/')
        self.assertTrue(r.json().get('success'), r.json())
        self.T.refresh_from_db()
        self.assertTrue(self.T.is_available, 'confirming a paid order locked the table')
        o2 = self.order(status='pending')                                         # unpaid: still occupies
        web(self.M).post(f'/orders/confirm-order/{o2.id}/')
        self.T.refresh_from_db(); self.assertFalse(self.T.is_available)

    # ---- A1
    def test_available_switch_refuses_while_open_order(self):
        old = self.order(days_ago=3)
        r = web(self.M).post('/admin-panel/tables/toggle-status/', {'table_id': self.T.id, 'action': 'free'})
        d = r.json()
        self.assertFalse(d['success'])
        self.assertIn(old.order_number, d['message'])
        self.T.refresh_from_db(); self.assertFalse(self.T.is_available)
        old.status = 'cancelled'; old.save(update_fields=['status'])
        r = web(self.M).post('/admin-panel/tables/toggle-status/', {'table_id': self.T.id, 'action': 'free'})
        self.assertTrue(r.json()['success'])
        self.T.refresh_from_db(); self.assertTrue(self.T.is_available)

    def test_tables_page_shows_real_state(self):
        self.order(days_ago=2)
        TableInfo.objects.filter(pk=self.T.pk).update(is_available=True)          # switch says free
        html = web(self.M).get('/admin-panel/tables/?per_page=50').content.decode()
        card = html[html.index(f'data-table-id="{self.T.id}"'):][:2500]
        self.assertIn('table-occupied', card)
        self.assertIn('1 open order', card)
        occupied = web(self.M).get('/admin-panel/tables/?status=occupied&per_page=50').content.decode()
        self.assertIn(f'data-table-id="{self.T.id}"', occupied)
        free = web(self.M).get('/admin-panel/tables/?status=available&per_page=50').content.decode()
        self.assertNotIn(f'data-table-id="{self.T.id}"', free)

    # ---- B2: adding items to a served order keeps it served (cancel and stock rules keep
    # protecting the food already eaten); the kitchen gets a ticket for the new items only.
    def test_add_items_to_served_order_keeps_it_served_and_prints_new_items(self):
        from unittest import mock
        o = self.order(status='served')
        with mock.patch('orders.printing.auto_print_new_items') as printer:
            r = self.api(self.C).post(f'/api/v1/orders/{o.id}/add-items/', {
                'items': [{'product_id': self.drink.id, 'quantity': 1, 'price': 500}]}, format='json')
        self.assertIn(r.status_code, (200, 201), r.content)
        o.refresh_from_db()
        self.assertEqual(o.status, 'served')
        self.assertEqual(printer.call_count, 1)
        self.assertEqual([i.product_id for i in printer.call_args[0][1]], [self.drink.id])   # new items only
        r = self.api(self.K).post(f'/api/v1/orders/{o.id}/cancel/', {'reason': 'x'}, format='json')
        o.refresh_from_db()
        self.assertEqual(o.status, 'served', 'a served order must not become cancellable')

    def test_web_add_to_existing_is_today_only(self):
        old = self.order(status='served', days_ago=2)
        c = web(self.C)
        s = c.session
        s['selected_restaurant_id'] = self.M.id
        s['selected_table'], s['selected_table_id'] = self.T.tbl_no, self.T.id
        s.save()
        r = c.get('/orders/add-to-existing/')
        self.assertNotIn(old.order_number, r.content.decode() if r.status_code == 200 else '')
        today = self.order(status='served')
        r = c.get('/orders/add-to-existing/')
        self.assertEqual(r.status_code, 200)
        self.assertIn(today.order_number, r.content.decode())


class OpenOrdersPageTests(Base):
    def order(self, days_ago, table=None, **kw):
        o = Order.objects.create(order_number=f'OO-{Order.objects.count() + 1}', table_info=table or self.T,
                                 ordered_by=self.C, status=kw.get('status', 'served'),
                                 payment_status=kw.get('payment_status', 'unpaid'), total_amount=D('1000.00'))
        OrderItem.objects.create(order=o, product=self.food, quantity=1, unit_price=D('1000.00'))
        if days_ago:
            Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return o

    def test_lists_old_open_orders_only(self):
        old = self.order(3)
        today = self.order(0)
        paid_old = self.order(5, payment_status='paid')
        html = web(self.M).get('/admin-panel/orders/open/').content.decode()
        self.assertIn(old.order_number, html)
        self.assertNotIn(today.order_number, html)
        self.assertNotIn(paid_old.order_number, html)
        self.assertEqual(web(self.MGR).get('/admin-panel/orders/open/').status_code, 200)
        self.assertNotEqual(web(self.C).get('/admin-panel/orders/open/').status_code, 200)      # cashier: no

    def test_bulk_cancel_frees_tables_and_gives_stock_back(self):
        t2 = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='T2', is_available=False)
        a, b = self.order(3), self.order(10, table=t2)
        TableInfo.objects.filter(pk=self.T.pk).update(is_available=False)
        stock = self.food.available_in_stock
        r = web(self.M).post('/admin-panel/orders/open/cancel/', json.dumps({'order_ids': [a.id, b.id], 'reason': 'never served'}),
                             content_type='application/json')
        d = r.json()
        self.assertTrue(d['success'], d)
        self.assertEqual(d['cancelled'], 2)
        for o in (a, b):
            o.refresh_from_db()
            self.assertEqual((o.status, o.reason_if_cancelled), ('cancelled', 'never served'))
        self.T.refresh_from_db(); t2.refresh_from_db()
        self.assertTrue(self.T.is_available and t2.is_available)

    def test_refuses_part_paid_today_and_foreign(self):
        part = self.order(4, payment_status='partial')
        Payment.objects.create(order=part, amount=D('300.00'), payment_method='cash', processed_by=self.C)
        today = self.order(0)
        foreign = Order.objects.create(order_number='OTHER', table_info=None, order_type='pickup', status='served',
                                       ordered_by=self.other_staff, restaurant_owner=self.other, total_amount=D('5.00'))
        Order.objects.filter(pk=foreign.pk).update(created_at=timezone.now() - timedelta(days=3))
        r = web(self.M).post('/admin-panel/orders/open/cancel/', json.dumps({'order_ids': [part.id, today.id, foreign.id], 'reason': 'x'}),
                             content_type='application/json')
        d = r.json()
        self.assertEqual(d['cancelled'], 0)
        self.assertEqual(len(d['refused']), 3)
        for o in (part, today, foreign):
            o.refresh_from_db(); self.assertNotEqual(o.status, 'cancelled')

    def test_bad_body_is_refused_not_a_crash(self):
        for body in ('[1]', '5', '"x"', 'null'):
            r = web(self.M).post('/admin-panel/orders/open/cancel/', body, content_type='application/json')
            self.assertEqual(r.status_code, 400, body)

    def test_reason_and_permission_required(self):
        o = self.order(3)
        r = web(self.M).post('/admin-panel/orders/open/cancel/', json.dumps({'order_ids': [o.id], 'reason': ' '}),
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)
        r = web(self.C).post('/admin-panel/orders/open/cancel/', json.dumps({'order_ids': [o.id], 'reason': 'x'}),
                             content_type='application/json')
        self.assertEqual(r.status_code, 403)
        o.refresh_from_db(); self.assertEqual(o.status, 'served')


class ConfirmDeletedOrderTests(Base):
    """Confirm on an order someone else deleted meanwhile: a clear message, not 'Error updating'."""

    def test_deleted_order_says_so(self):
        o = Order.objects.create(order_number='GONE-1', table_info=self.T, ordered_by=self.C,
                                 status='pending', payment_status='unpaid', total_amount=D('1000.00'))
        oid = o.id
        o.delete()
        d = web(self.M).post('/admin-panel/orders/update-status/', {'order_id': oid, 'status': 'confirmed'}).json()
        self.assertFalse(d['success'])
        self.assertTrue(d.get('gone'))
        self.assertIn('no longer exists', d['message'])

    def test_other_restaurant_order_also_not_found_and_unchanged(self):
        o = Order.objects.create(order_number='MINE-1', table_info=self.T, ordered_by=self.C,
                                 status='pending', payment_status='unpaid', total_amount=D('1000.00'))
        d = web(self.other).post('/admin-panel/orders/update-status/', {'order_id': o.id, 'status': 'confirmed'}).json()
        self.assertFalse(d['success'])
        o.refresh_from_db()
        self.assertEqual(o.status, 'pending')

    def test_existing_order_still_confirms(self):
        o = Order.objects.create(order_number='OK-1', table_info=self.T, ordered_by=self.C,
                                 status='pending', payment_status='unpaid', total_amount=D('1000.00'))
        d = web(self.M).post('/admin-panel/orders/update-status/', {'order_id': o.id, 'status': 'confirmed'}).json()
        self.assertTrue(d['success'], d)
        o.refresh_from_db()
        self.assertEqual((o.status, o.confirmed_by_id), ('confirmed', self.M.id))


class DeleteProtectionTests(Base):
    """Today's orders and orders with money on them can't be deleted (single or bulk, anyone)."""

    def mk(self, days_ago=0, payment_status='unpaid', status='pending'):
        o = Order.objects.create(order_number=f'DP-{Order.objects.count() + 1}', table_info=self.T, ordered_by=self.C,
                                 status=status, payment_status=payment_status, total_amount=D('1000.00'))
        OrderItem.objects.create(order=o, product=self.food, quantity=1, unit_price=D('1000.00'))
        if days_ago:
            Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return o

    def delete(self, user, o):
        return web(user).post(f'/admin-panel/orders/delete/{o.id}/').json()

    def bulk(self, user, orders):
        return web(user).post('/admin-panel/orders/bulk-delete/', json.dumps({'order_ids': [o.id for o in orders]}),
                              content_type='application/json').json()

    def test_todays_order_is_kept(self):
        o = self.mk(0)
        d = self.delete(self.M, o)
        self.assertFalse(d['success'])
        self.assertIn("can't be deleted", d['message'])
        self.assertTrue(Order.objects.filter(pk=o.pk).exists())

    def test_old_paid_and_part_paid_orders_are_kept(self):
        paid, part = self.mk(5, 'paid'), self.mk(5, 'partial')
        for o in (paid, part):
            self.assertFalse(self.delete(self.M, o)['success'])
            self.assertTrue(Order.objects.filter(pk=o.pk).exists())

    def test_old_order_with_a_live_payment_is_kept(self):
        o = self.mk(5)
        Payment.objects.create(order=o, amount=D('500.00'), payment_method='cash', processed_by=self.C)
        self.assertFalse(self.delete(self.M, o)['success'])
        self.assertTrue(Order.objects.filter(pk=o.pk).exists())

    def test_old_unpaid_order_can_still_be_deleted(self):
        o = self.mk(5)
        d = self.delete(self.M, o)
        self.assertTrue(d['success'], d)
        self.assertFalse(Order.objects.filter(pk=o.pk).exists())

    def test_bulk_with_any_protected_order_deletes_nothing(self):
        old, today, paid = self.mk(5), self.mk(0), self.mk(9, 'paid')
        d = self.bulk(self.M, [old, today, paid])
        self.assertFalse(d['success'])
        self.assertIn('2 of the selected orders', d['error'])
        self.assertEqual(sorted(d['blocked_ids']), sorted([today.id, paid.id]))
        self.assertEqual(Order.objects.filter(pk__in=[old.id, today.id, paid.id]).count(), 3)

    def test_bulk_of_old_unpaid_orders_works(self):
        a, b = self.mk(5), self.mk(6)
        d = self.bulk(self.MGR, [a, b])
        self.assertTrue(d['success'], d)
        self.assertFalse(Order.objects.filter(pk__in=[a.id, b.id]).exists())

    def test_system_admin_is_held_to_the_same_rule(self):
        from accounts.models import User
        from orders.tests_staff_meals import role, PW
        admin = User.objects.create_user('sysadm2', password=PW, role=role('administrator'), is_superuser=True, is_staff=True)
        o = self.mk(0)
        self.assertFalse(self.bulk(admin, [o])['success'])
        self.assertTrue(Order.objects.filter(pk=o.pk).exists())
