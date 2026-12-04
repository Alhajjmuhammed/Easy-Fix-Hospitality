"""
Tests for areas with little coverage so far:
- waste management (dashboard, recording, quantity checks, CSV/PDF export, other restaurants);
- menu import/export (CSV / Excel import, stock and preparation-time limits, exports);
- system admin category / product / table CRUD and admin-staff section permissions;
- kitchen / bar station screens and their status changes.

Run:  python manage.py test orders.tests_weak_areas --parallel 1
"""
import sys
if sys.version_info >= (3, 14):  # Django 4.2 test client can't copy template contexts on 3.14
    import django.test.client as _dtc
    _dtc.store_rendered_templates = lambda *a, **k: None

import base64
import csv
import io
import json
import re
import unittest
import zlib
from decimal import Decimal as D

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from accounts.models import AdminSectionPermission, User
from orders.models import Order, OrderItem
from orders.tests_staff_meals import PW, Base, role
from restaurant.models import MainCategory, Product, SubCategory, TableInfo
from restaurant.models_restaurant import Restaurant
from waste_management.models import FoodWasteLog


def web(user):
    c = Client()
    c.force_login(user)
    return c


def pdf_text(content):
    """All text of a (Flate-compressed) reportlab PDF, good enough for `in` checks."""
    out = [content]
    for m in re.finditer(rb'stream\r?\n(.*?)endstream', content, re.S):
        data = m.group(1).strip()
        try:
            if data.endswith(b'~>'):                     # reportlab: ASCII85 over Flate
                data = base64.a85decode(data[:-2].replace(b'\n', b'').replace(b'\r', b''))
            out.append(zlib.decompress(data))
        except (ValueError, zlib.error):
            pass
    return b'\n'.join(out).decode('latin-1')


class Two(Base):
    """Base plus a second restaurant (owner self.other) with its own table, category and product."""

    def setUp(self):
        super().setUp()
        self.R2 = Restaurant.objects.create(name='Other R', address='b', main_owner=self.other,
                                            branch_owner=self.other, is_main_restaurant=True,
                                            subscription_plan='PRO', qr_code='SMQ2')
        self.T2 = TableInfo.objects.create(restaurant=self.R2, owner=self.other, tbl_no='X1')
        cat2 = MainCategory.objects.create(restaurant=self.R2, owner=self.other, name='Theirs')
        sub2 = SubCategory.objects.create(main_category=cat2, name='All')
        self.ugali = Product.objects.create(name='Ugali', description='d', main_category=cat2, sub_category=sub2,
                                            price=D('800.00'), available_in_stock=10, station='kitchen')

    def order(self, table, items, status='pending', by=None, number=None):
        o = Order.objects.create(order_number=number or f'WA-{Order.objects.count() + 1}', table_info=table,
                                 ordered_by=by or self.C, status=status, total_amount=D('1000.00'))
        for p in items:
            OrderItem.objects.create(order=o, product=p, quantity=1, unit_price=p.price)
        return o


# ── waste management ──────────────────────────────────────────────────────────

class WasteTests(Two):
    URL = '/waste-management/'

    def record(self, user, **body):
        data = {'product_id': self.food.id, 'quantity_wasted': 2, 'waste_reason': 'overcooking'}
        data.update(body)
        return web(user).post(self.URL + 'record-waste/', json.dumps(data), content_type='application/json')

    def log(self, product, user):
        return FoodWasteLog.objects.create(product=product, quantity_wasted=1, waste_reason='other', recorded_by=user)

    def test_dashboard_loads_for_owner_and_manager(self):
        for u in (self.M, self.MGR):
            r = web(u).get(self.URL)
            self.assertEqual(r.status_code, 200, (u.username, r.content[:300]))

    def test_dashboard_refuses_customer_and_sends_cashier_to_record_page(self):
        r = web(self.cust).get(self.URL)
        self.assertEqual(r.status_code, 302)
        self.assertNotIn('waste-management', r.url)
        r = web(self.C).get(self.URL)
        self.assertEqual(r.status_code, 302)
        self.assertIn('/waste-management/cashier-record/', r.url)

    def test_owner_records_waste_on_own_product(self):
        r = self.record(self.M, quantity_wasted=3, notes='burnt')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()['success'])
        log = FoodWasteLog.objects.get()
        self.assertEqual((log.product, log.quantity_wasted, log.recorded_by, log.notes),
                         (self.food, 3, self.M, 'burnt'))
        self.assertEqual(log.product.main_category.restaurant, self.R)

    def test_cashier_records_waste_and_sees_only_own_products(self):
        page = web(self.C).get(self.URL + 'cashier-record/')
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn('Pilau', html)
        self.assertNotIn('Ugali', html)
        r = self.record(self.C, product_id=self.drink.id, quantity_wasted='1', waste_reason='staff_error')
        self.assertEqual(r.status_code, 200, r.content)
        log = FoodWasteLog.objects.get()
        self.assertEqual((log.product, log.recorded_by), (self.drink, self.C))

    def test_cashier_record_page_refuses_non_cashier(self):
        r = web(self.K).get(self.URL + 'cashier-record/')
        self.assertEqual(r.status_code, 302)

    def test_quantity_must_be_a_positive_whole_number(self):
        for bad in (2.5, 0, -1, 'abc', True, '1.5'):
            r = self.record(self.M, quantity_wasted=bad)
            self.assertEqual(r.status_code, 400, bad)
        self.assertFalse(FoodWasteLog.objects.exists())

    def test_invalid_reason_or_disposal_refused(self):
        self.assertEqual(self.record(self.M, waste_reason='because').status_code, 400)
        self.assertEqual(self.record(self.M, disposal_method='river').status_code, 400)
        self.assertEqual(self.record(self.M, waste_reason=None).status_code, 400)
        self.assertFalse(FoodWasteLog.objects.exists())

    def test_cannot_record_waste_on_another_restaurants_product(self):
        r = self.record(self.M, product_id=self.ugali.id)
        self.assertEqual(r.status_code, 404)
        r = self.record(self.other, product_id=self.food.id)
        self.assertEqual(r.status_code, 404)
        self.assertFalse(FoodWasteLog.objects.exists())

    def test_customer_and_kitchen_cannot_record_waste(self):
        self.assertEqual(self.record(self.cust).status_code, 403)
        self.assertEqual(self.record(self.K).status_code, 403)
        self.assertFalse(FoodWasteLog.objects.exists())

    def test_csv_export_has_own_waste_only(self):
        self.log(self.food, self.M)
        self.log(self.ugali, self.other)
        r = web(self.M).get(self.URL + 'export-csv/?period=today')
        self.assertEqual(r.status_code, 200)
        self.assertIn('text/csv', r['Content-Type'])
        body = r.content.decode('utf-8-sig')
        self.assertIn('Pilau', body)
        self.assertNotIn('Ugali', body)
        theirs = web(self.other).get(self.URL + 'export-csv/?period=today').content.decode('utf-8-sig')
        self.assertIn('Ugali', theirs)
        self.assertNotIn('Pilau', theirs)

    def test_csv_export_restaurant_filter_cannot_reach_other_restaurant(self):
        self.log(self.ugali, self.other)
        r = web(self.M).get(self.URL + f'export-csv/?period=today&restaurant_filter={self.R2.id}')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('Ugali', r.content.decode('utf-8-sig'))

    def test_pdf_export_is_a_pdf_of_own_waste(self):
        self.log(self.food, self.M)
        self.log(self.ugali, self.other)
        r = web(self.M).get(self.URL + 'export-pdf/?period=today')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertTrue(r.content.startswith(b'%PDF'))
        text = pdf_text(r.content)
        self.assertIn('Pilau', text)
        self.assertNotIn('Ugali', text)

    def test_customer_cannot_export(self):
        r = web(self.cust).get(self.URL + 'export-csv/')
        self.assertEqual(r.status_code, 302)
        self.assertNotIn('text/csv', r.get('Content-Type', ''))

    def test_dashboard_does_not_show_other_restaurants_waste(self):
        self.log(self.ugali, self.other)
        r = web(self.M).get(self.URL + '?period=today')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('Ugali', r.content.decode())

    def test_other_owner_cannot_edit_or_delete_our_waste_log(self):
        log = self.log(self.food, self.M)
        c = web(self.other)
        r = c.post(self.URL + f'edit/{log.id}/', json.dumps({'quantity_wasted': 9}), content_type='application/json')
        self.assertEqual(r.status_code, 404)
        self.assertEqual(c.post(self.URL + f'delete/{log.id}/').status_code, 404)
        log.refresh_from_db()
        self.assertEqual(log.quantity_wasted, 1)

    def test_recent_records_lists_own_records_only(self):
        self.log(self.food, self.C)
        self.log(self.drink, self.M)
        names = [x['product_name'] for x in web(self.C).get(self.URL + 'api/recent-records/').json()['records']]
        self.assertEqual(names, ['Pilau'])


# ── menu import / export ──────────────────────────────────────────────────────

HEADER = 'name,description,main_category,sub_category,price,available_in_stock,is_available,preparation_time,station\n'


class MenuImportExportTests(Two):
    URL = '/admin-panel/products/'

    def import_csv(self, user, body, **post):
        f = SimpleUploadedFile('menu.csv', (HEADER + body).encode(), content_type='text/csv')
        return web(user).post(self.URL + 'import-csv/', {'csv_file': f, **post})

    def xlsx(self, rows, headers=None):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Products'
        ws.append(headers or ['Name', 'Description', 'Main Category', 'Sub Category', 'Price',
                              'Available Stock', 'Available', 'Preparation Time', 'Station'])
        for row in rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        return SimpleUploadedFile('menu.xlsx', buf.getvalue(),
                                  content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def test_csv_import_creates_products_in_owners_restaurant(self):
        r = self.import_csv(self.M, 'Chips,fries,Snacks,Hot,300,5,true,10,kitchen\n'
                                    'Juice,fresh,Drinks,,250,7,yes,3,bar\n')
        self.assertEqual(r.status_code, 302)
        chips = Product.objects.get(name='Chips')
        self.assertEqual((chips.main_category.restaurant, chips.main_category.owner), (self.R, self.M))
        self.assertEqual((chips.price, chips.available_in_stock, chips.preparation_time, chips.station, chips.sub_category.name),
                         (D('300.00'), 5, 10, 'kitchen', 'Hot'))
        juice = Product.objects.get(name='Juice')
        self.assertEqual((juice.station, juice.sub_category, juice.is_available), ('bar', None, True))

    def test_csv_import_clamps_stock_and_preparation_time(self):
        self.import_csv(self.M, 'Low,,Snacks,,100,-5,true,0,kitchen\n'
                                'High,,Snacks,,100,5000000,true,5000,kitchen\n')
        low, high = Product.objects.get(name='Low'), Product.objects.get(name='High')
        self.assertEqual((low.available_in_stock, low.preparation_time), (0, 1))
        self.assertEqual((high.available_in_stock, high.preparation_time), (1_000_000, 1440))

    def test_csv_import_skips_bad_rows_and_updates_existing_product(self):
        self.import_csv(self.M, 'Pilau,new,Food,,1200,4,true,20,kitchen\n'
                                'Free,,Food,,0,1,true,5,kitchen\n'
                                'NoPrice,,Food,,abc,1,true,5,kitchen\n'
                                ',,Food,,100,1,true,5,kitchen\n')
        self.food.refresh_from_db()
        self.assertEqual((self.food.price, self.food.available_in_stock), (D('1200.00'), 4))
        self.assertFalse(Product.objects.filter(name__in=['Free', 'NoPrice']).exists())
        self.assertEqual(Product.objects.filter(name='Pilau').count(), 1)

    def test_csv_import_by_other_owner_stays_in_their_restaurant(self):
        self.import_csv(self.other, 'Pilau,,Food,,999,1,true,5,kitchen\n')
        self.food.refresh_from_db()
        self.assertEqual(self.food.price, D('1000.00'))
        theirs = Product.objects.exclude(pk=self.food.pk).get(name='Pilau')
        self.assertEqual(theirs.main_category.restaurant, self.R2)

    def test_csv_import_into_another_owners_restaurant_refused(self):
        self.import_csv(self.other, 'Sneaky,,Food,,100,1,true,5,kitchen\n', restaurant=self.R.id)
        self.assertFalse(Product.objects.filter(name='Sneaky').exists())

    def test_csv_import_refused_for_cashier_and_customer(self):
        for u in (self.C, self.cust):
            self.import_csv(u, 'Nope,,Food,,100,1,true,5,kitchen\n')
        self.assertFalse(Product.objects.filter(name='Nope').exists())

    def test_excel_import_creates_and_clamps(self):
        f = self.xlsx([['Cake', 'sweet', 'Desserts', 'Slices', 450, 9_000_000, 'true', 3000, 'bar'],
                       ['Tea', '', 'Desserts', '', 100, -3, 'true', -3, 'kitchen']])
        r = web(self.M).post(self.URL + 'import-excel/', {'excel_file': f})
        self.assertEqual(r.status_code, 302)
        cake, tea = Product.objects.get(name='Cake'), Product.objects.get(name='Tea')
        self.assertEqual(cake.main_category.restaurant, self.R)
        self.assertEqual((cake.price, cake.available_in_stock, cake.preparation_time, cake.station, cake.sub_category.name),
                         (D('450.00'), 1_000_000, 1440, 'bar', 'Slices'))
        self.assertEqual((tea.available_in_stock, tea.preparation_time), (0, 1))

    def test_excel_import_without_stock_or_prep_time_columns(self):
        # Fixed Dec 2026: a missing column used to read column 0 (the name),
        # so int('Mandazi') fails and every row is rejected.
        f = self.xlsx([['Mandazi', 'Snacks', 150]], headers=['Name', 'Main Category', 'Price'])
        web(self.M).post(self.URL + 'import-excel/', {'excel_file': f})
        m = Product.objects.get(name='Mandazi')
        self.assertEqual((m.available_in_stock, m.preparation_time), (0, 15))

    def test_price_list_sheet_only_changes_prices_of_existing_products(self):
        # a sheet without stock/description/station columns must not reset them
        f = self.xlsx([['Pilau', 'Food', 1200]], headers=['Name', 'Main Category', 'Price'])
        web(self.M).post(self.URL + 'import-excel/', {'excel_file': f})
        self.food.refresh_from_db()
        self.assertEqual(self.food.price, D('1200.00'))
        self.assertEqual((self.food.available_in_stock, self.food.description, self.food.station), (10, 'd', 'kitchen'))

    def test_excel_zero_stock_and_false_available_are_applied(self):
        # openpyxl gives a 0 cell as int 0 and FALSE as bool False: real values, not empty cells
        f = self.xlsx([['Pilau', 'd', 'Food', '', 1000, 0, False, 15, 'kitchen']])
        web(self.M).post(self.URL + 'import-excel/', {'excel_file': f})
        self.food.refresh_from_db()
        self.assertEqual((self.food.available_in_stock, self.food.is_available), (0, False))

    def test_csv_price_list_keeps_stock_and_counts_updates_as_updates(self):
        f = SimpleUploadedFile('p.csv', b'name,main_category,price\nPilau,Food,1300\nChapati,Food,300\n', content_type='text/csv')
        r = web(self.M).post(self.URL + 'import-csv/', {'csv_file': f}, follow=True)
        self.food.refresh_from_db()
        self.assertEqual((self.food.price, self.food.available_in_stock, self.food.station), (D('1300.00'), 10, 'kitchen'))
        self.assertContains(r, 'Created 1 new products')
        self.assertContains(r, 'Updated 1 existing products')

    def test_csv_export_has_own_products_only(self):
        r = web(self.M).get(self.URL + 'export-csv/')
        self.assertEqual(r.status_code, 200)
        self.assertIn('text/csv', r['Content-Type'])
        names = [row['name'] for row in csv.DictReader(io.StringIO(r.content.decode()))]
        self.assertEqual(sorted(names), ['Pilau', 'Soda'])

    def test_excel_export_has_own_products_only(self):
        r = web(self.other).get(self.URL + 'export-excel/')
        self.assertEqual(r.status_code, 200)
        self.assertIn('spreadsheetml', r['Content-Type'])
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertEqual([c.value for c in ws['A']][1:], ['Ugali'])

    def test_pdf_export_has_own_products_only(self):
        r = web(self.M).get(self.URL + 'export-pdf/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        text = pdf_text(r.content)
        self.assertIn('Pilau', text)
        self.assertNotIn('Ugali', text)

    def test_manager_pdf_export_lists_the_restaurants_products(self):
        # Fixed Dec 2026: the PDF used to filter main_category__owner=request.user, so a
        # manager (who may export) always gets an empty product list.
        text = pdf_text(web(self.MGR).get(self.URL + 'export-pdf/').content)
        self.assertIn('Pilau', text)

    def test_exports_refused_for_cashier(self):
        for path in ('export-csv/', 'export-excel/', 'export-pdf/'):
            r = web(self.K).get(self.URL + path)
            self.assertEqual(r.status_code, 302, path)


# ── system admin CRUD ─────────────────────────────────────────────────────────

class SystemAdminCrudTests(Two):
    URL = '/system-admin/'

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user('sysadmin', password=PW, role=role('administrator'))
        self.staff = User.objects.create_user('helper', password=PW, role=role('admin_staff'))

    def post(self, user, path, body=None):
        return web(user).post(self.URL + path, json.dumps(body or {}), content_type='application/json')

    def grant(self, section, **perms):
        AdminSectionPermission.objects.update_or_create(staff=self.staff, section=section, defaults=perms)

    def test_admin_category_create_edit_delete(self):
        r = self.post(self.admin, 'create-category/', {'restaurant': self.M.id, 'name': 'Desserts'})
        self.assertTrue(r.json()['success'], r.content)
        cat = MainCategory.objects.get(name='Desserts')
        self.assertEqual(cat.owner, self.M)
        self.assertEqual(cat.restaurant, self.R)  # linked to the restaurant, so its pages and exports see it
        r = self.post(self.admin, f'edit-category/{cat.id}/', {'name': 'Sweets', 'description': 'x'})
        self.assertTrue(r.json()['success'], r.content)
        cat.refresh_from_db()
        self.assertEqual(cat.name, 'Sweets')
        r = self.post(self.admin, f'delete-category/{cat.id}/')
        self.assertTrue(r.json()['success'], r.content)
        self.assertFalse(MainCategory.objects.filter(pk=cat.pk).exists())

    def test_category_with_products_cannot_be_deleted(self):
        r = self.post(self.admin, f'delete-category/{self.food.main_category_id}/')
        self.assertFalse(r.json()['success'])
        self.assertTrue(MainCategory.objects.filter(pk=self.food.main_category_id).exists())

    def test_duplicate_category_name_refused(self):
        r = self.post(self.admin, 'create-category/', {'restaurant': self.M.id, 'name': 'Food'})
        self.assertFalse(r.json()['success'])
        self.assertEqual(MainCategory.objects.filter(name='Food').count(), 1)

    def test_admin_product_create_edit_delete(self):
        cat = self.food.main_category
        r = self.post(self.admin, 'create-product/', {'main_category': cat.id, 'name': 'Samosa', 'price': '150',
                                                      'station': 'nowhere'})
        self.assertTrue(r.json()['success'], r.content)
        p = Product.objects.get(name='Samosa')
        self.assertEqual((p.price, p.station), (D('150.00'), 'kitchen'))
        r = self.post(self.admin, f'edit-product/{p.id}/', {'name': 'Samosa XL', 'price': '200', 'station': 'bar',
                                                           'availability': False})
        self.assertTrue(r.json()['success'], r.content)
        p.refresh_from_db()
        self.assertEqual((p.name, p.price, p.station, p.is_available), ('Samosa XL', D('200.00'), 'bar', False))
        r = self.post(self.admin, f'delete-product/{p.id}/')
        self.assertTrue(r.json()['success'], r.content)
        self.assertFalse(Product.objects.filter(pk=p.pk).exists())

    def test_product_with_orders_cannot_be_deleted(self):
        self.order(self.T, [self.food])
        r = self.post(self.admin, f'delete-product/{self.food.id}/')
        self.assertFalse(r.json()['success'])
        self.assertTrue(Product.objects.filter(pk=self.food.pk).exists())

    def test_admin_table_create_edit_delete(self):
        r = self.post(self.admin, 'create-table/', {'restaurant': self.M.id, 'tbl_no': 'T9', 'capacity': 4})
        self.assertTrue(r.json()['success'], r.content)
        t = TableInfo.objects.get(tbl_no='T9')
        self.assertEqual((t.owner, t.capacity), (self.M, 4))
        r = self.post(self.admin, f'edit-table/{t.id}/', {'tbl_no': 'T10', 'capacity': 6})
        self.assertTrue(r.json()['success'], r.content)
        t.refresh_from_db()
        self.assertEqual((t.tbl_no, t.capacity), ('T10', 6))
        self.assertFalse(self.post(self.admin, f'edit-table/{t.id}/', {'tbl_no': 'T1', 'capacity': 6}).json()['success'])
        r = self.post(self.admin, f'delete-table/{t.id}/')
        self.assertTrue(r.json()['success'], r.content)
        self.assertFalse(TableInfo.objects.filter(pk=t.pk).exists())

    def test_table_capacity_must_be_positive(self):
        for cap in (0, -2, 'many'):
            r = self.post(self.admin, 'create-table/', {'restaurant': self.M.id, 'tbl_no': 'T8', 'capacity': cap})
            self.assertFalse(r.json()['success'], cap)
        self.assertFalse(TableInfo.objects.filter(tbl_no='T8').exists())

    def test_admin_staff_without_permission_refused(self):
        self.assertEqual(self.post(self.staff, 'create-category/', {'restaurant': self.M.id, 'name': 'X'}).status_code, 403)
        self.assertEqual(self.post(self.staff, f'edit-product/{self.food.id}/', {'name': 'Y', 'price': 1}).status_code, 403)
        self.assertEqual(self.post(self.staff, f'delete-table/{self.T.id}/').status_code, 403)
        self.assertFalse(MainCategory.objects.filter(name='X').exists())
        self.food.refresh_from_db()
        self.assertEqual(self.food.name, 'Pilau')
        self.assertTrue(TableInfo.objects.filter(pk=self.T.pk).exists())

    def test_admin_staff_view_only_cannot_create_or_delete(self):
        self.grant('categories', can_view=True)
        self.grant('tables', can_view=True, can_edit=True)
        self.assertEqual(self.post(self.staff, 'create-category/', {'restaurant': self.M.id, 'name': 'X'}).status_code, 403)
        self.assertEqual(self.post(self.staff, f'delete-table/{self.T.id}/').status_code, 403)
        self.assertTrue(TableInfo.objects.filter(pk=self.T.pk).exists())

    def test_admin_staff_with_permission_allowed(self):
        self.grant('categories', can_view=True, can_create=True)
        self.grant('products', can_view=True, can_edit=True)
        self.grant('tables', can_view=True, can_delete=True)
        r = self.post(self.staff, 'create-category/', {'restaurant': self.M.id, 'name': 'Staffmade'})
        self.assertTrue(r.json()['success'], r.content)
        r = self.post(self.staff, f'edit-product/{self.food.id}/', {'name': 'Pilau Special', 'price': '1100'})
        self.assertTrue(r.json()['success'], r.content)
        t = TableInfo.objects.create(restaurant=self.R, owner=self.M, tbl_no='T7')
        self.assertTrue(self.post(self.staff, f'delete-table/{t.id}/').json()['success'])
        self.assertTrue(MainCategory.objects.filter(name='Staffmade').exists())
        self.food.refresh_from_db()
        self.assertEqual(self.food.name, 'Pilau Special')
        self.assertFalse(TableInfo.objects.filter(pk=t.pk).exists())

    def test_restaurant_owner_and_manager_refused(self):
        for u in (self.M, self.MGR):
            self.assertEqual(self.post(u, 'create-category/', {'restaurant': u.id, 'name': 'Mine'}).status_code, 403)
            self.assertEqual(self.post(u, f'delete-product/{self.ugali.id}/').status_code, 403)
            self.assertEqual(self.post(u, 'create-table/', {'restaurant': self.M.id, 'tbl_no': 'Z', 'capacity': 2}).status_code, 403)
        self.assertFalse(MainCategory.objects.filter(name='Mine').exists())
        self.assertTrue(Product.objects.filter(pk=self.ugali.pk).exists())
        self.assertFalse(TableInfo.objects.filter(tbl_no='Z').exists())


# ── kitchen / bar station screens ─────────────────────────────────────────────

class StationTests(Two):
    def setUp(self):
        super().setUp()
        self.BAR = User.objects.create_user('barman', password=PW, role=role('bar'), owner=self.M)

    def status(self, user, order, new):
        return web(user).post(f'/orders/update-status/{order.id}/', json.dumps({'status': new}),
                              content_type='application/json')

    def test_kitchen_sees_own_kitchen_orders_only(self):
        self.order(self.T, [self.food], number='OURS-K1')
        self.order(self.T, [self.drink], number='OURS-B1')
        self.order(self.T2, [self.ugali], by=self.other, number='THEIRS-K1')
        r = web(self.K).get('/orders/kitchen/')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('OURS-K1', html)
        self.assertNotIn('OURS-B1', html)
        self.assertNotIn('THEIRS-K1', html)

    def test_other_restaurants_kitchen_does_not_see_our_orders(self):
        self.order(self.T, [self.food], number='OURS-K1')
        self.order(self.T2, [self.ugali], by=self.other, number='THEIRS-K1')
        html = web(self.other_staff).get('/orders/kitchen/').content.decode()
        self.assertIn('THEIRS-K1', html)
        self.assertNotIn('OURS-K1', html)

    def test_bar_sees_bar_orders_only(self):
        self.order(self.T, [self.food], number='OURS-K1')
        self.order(self.T, [self.drink], number='OURS-B1')
        r = web(self.BAR).get('/orders/bar/')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('OURS-B1', html)
        self.assertNotIn('OURS-K1', html)

    def test_customer_and_cashier_refused_station_pages(self):
        for u in (self.cust, self.C):
            for path in ('/orders/kitchen/', '/orders/bar/'):
                r = web(u).get(path)
                self.assertEqual(r.status_code, 302, (u.username, path))

    def test_kitchen_marks_order_ready(self):
        o = self.order(self.T, [self.food], status='preparing')
        r = self.status(self.K, o, 'ready')
        self.assertTrue(r.json()['success'], r.content)
        o.refresh_from_db()
        self.assertEqual(o.status, 'ready')
        self.assertIsNotNone(o.ready_at)

    def test_kitchen_walks_order_from_pending_to_served(self):
        o = self.order(self.T, [self.food])
        for s in ('confirmed', 'preparing', 'ready', 'served'):
            self.assertTrue(self.status(self.K, o, s).json()['success'], s)
        o.refresh_from_db()
        self.assertEqual((o.status, o.confirmed_by), ('served', self.K))

    def test_skipping_steps_refused(self):
        o = self.order(self.T, [self.food])
        self.assertFalse(self.status(self.K, o, 'ready').json()['success'])
        self.assertFalse(self.status(self.K, o, 'bogus').json()['success'])
        o.refresh_from_db()
        self.assertEqual(o.status, 'pending')

    def test_kitchen_cannot_change_bar_only_order_and_bar_cannot_change_kitchen_order(self):
        bar_order = self.order(self.T, [self.drink], status='preparing')
        kitchen_order = self.order(self.T, [self.food], status='preparing')
        self.assertFalse(self.status(self.K, bar_order, 'ready').json()['success'])
        self.assertFalse(self.status(self.BAR, kitchen_order, 'ready').json()['success'])
        self.assertTrue(self.status(self.BAR, bar_order, 'ready').json()['success'])
        kitchen_order.refresh_from_db()
        self.assertEqual(kitchen_order.status, 'preparing')

    def test_other_restaurants_kitchen_cannot_change_our_order(self):
        o = self.order(self.T, [self.food], status='preparing')
        self.assertFalse(self.status(self.other_staff, o, 'ready').json()['success'])
        o.refresh_from_db()
        self.assertEqual(o.status, 'preparing')

    def test_customer_cannot_change_status(self):
        o = self.order(self.T, [self.food], status='preparing', by=self.cust)
        r = self.status(self.cust, o, 'ready')
        self.assertFalse(r.json()['success'])
        o.refresh_from_db()
        self.assertEqual(o.status, 'preparing')

    def test_station_cancel_needs_a_reason(self):
        o = self.order(self.T, [self.food], status='preparing')
        self.assertFalse(self.status(self.K, o, 'cancelled').json()['success'])
        o.refresh_from_db()
        self.assertEqual(o.status, 'preparing')

    def test_kitchen_order_detail_scoped_to_own_restaurant(self):
        ours = self.order(self.T, [self.food], number='OURS-K1')
        self.assertEqual(web(self.K).get(f'/orders/kitchen/order/{ours.id}/').status_code, 200)
        self.assertEqual(web(self.other_staff).get(f'/orders/kitchen/order/{ours.id}/').status_code, 404)
