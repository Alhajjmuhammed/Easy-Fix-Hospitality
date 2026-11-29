"""
apply_active_promotions() must give exactly the same promotion (and price) as
Product.get_active_promotion() for every product, in far fewer queries.

Run:  python manage.py test restaurant.tests_promotions
"""
import datetime
from decimal import Decimal as D

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Role, User
from restaurant.models import MainCategory, SubCategory, Product, HappyHourPromotion
from restaurant.models_restaurant import Restaurant
from restaurant.promotions import apply_active_promotions


def role(name):
    return Role.objects.get_or_create(name=name)[0]


class PromotionsAtOnceTests(TestCase):
    def setUp(self):
        self.now = timezone.localtime(timezone.now())
        t = self.now
        self.today = str(t.weekday() + 1)
        self.other_day = str((t.weekday() + 3) % 7 + 1)
        hour = datetime.timedelta(hours=1)
        self.running = ((t - hour).time(), (t + hour).time())
        self.over = ((t - 3 * hour).time(), (t - 2 * hour).time())
        self.owner = User.objects.create_user('pr_owner', password='x-Strong-pw-1!', role=role('main_owner'))
        self.other = User.objects.create_user('pr_other', password='x-Strong-pw-1!', role=role('main_owner'))
        r = Restaurant.objects.create(name='R', address='a', main_owner=self.owner, branch_owner=self.owner,
                                      is_main_restaurant=True, qr_code='PRQ1')
        self.cat_a = MainCategory.objects.create(restaurant=r, owner=self.owner, name='A')
        self.cat_b = MainCategory.objects.create(restaurant=r, owner=self.owner, name='B')
        self.sub_a1 = SubCategory.objects.create(main_category=self.cat_a, name='A1')
        self.sub_a2 = SubCategory.objects.create(main_category=self.cat_a, name='A2')
        mk = lambda n, c, s=None: Product.objects.create(name=n, description='d', main_category=c, sub_category=s,
                                                         price=D('1000.00'), available_in_stock=5)
        self.products = [mk('p1', self.cat_a, self.sub_a1), mk('p2', self.cat_a, self.sub_a2),
                         mk('p3', self.cat_a), mk('p4', self.cat_b), mk('p5', self.cat_b),
                         mk('p6', self.cat_a, self.sub_a1)]

    def promo(self, pct, times, days=None, owner=None, products=(), mains=(), subs=(), active=True):
        x = HappyHourPromotion.objects.create(
            owner=owner or self.owner, name=f'P{pct}', discount_percentage=D(pct), start_time=times[0],
            end_time=times[1], days_of_week=days or self.today, is_active=active)
        x.products.set(products); x.main_categories.set(mains); x.sub_categories.set(subs)
        return x

    def assert_same(self):
        fresh = {p.pk: (Product.objects.get(pk=p.pk).get_active_promotion(), Product.objects.get(pk=p.pk).get_current_price())
                 for p in self.products}
        batch = [Product.objects.select_related('main_category__restaurant', 'main_category__owner').get(pk=p.pk)
                 for p in self.products]
        apply_active_promotions(batch)
        for p in batch:
            self.assertEqual(p._active_promotion_cache, fresh[p.pk][0], p.name)
            self.assertEqual(p.get_current_price(), fresh[p.pk][1], p.name)

    def test_no_promotions(self):
        self.assert_same()

    def test_every_kind_of_promotion(self):
        p1, p2, p3, p4, p5, p6 = self.products
        self.promo('10', self.running, products=[p1, p4])
        self.promo('25', self.running, mains=[self.cat_b])               # category
        self.promo('15', self.running, subs=[self.sub_a2])               # sub-category
        self.promo('50', self.over, products=[p1])                       # already over today
        self.promo('60', self.running, days=self.other_day, products=[p3])   # another day
        self.promo('70', self.running, products=[p6], active=False)      # switched off
        self.promo('80', self.running, owner=self.other, products=[p5])  # another restaurant's
        self.assert_same()
        batch = list(Product.objects.filter(pk__in=[p.pk for p in self.products]))
        apply_active_promotions(batch)
        got = {p.name: (p._active_promotion_cache.discount_percentage if p._active_promotion_cache else None)
               for p in batch}
        self.assertEqual(got, {'p1': D('10'), 'p2': D('15'), 'p3': None, 'p4': D('25'), 'p5': D('25'), 'p6': None})

    def test_crossing_midnight(self):
        t = self.now
        start = (t - datetime.timedelta(hours=1)).time()
        end = (t - datetime.timedelta(hours=2)).time()     # start > end: runs through midnight, incl. now
        self.promo('30', (start, end), products=[self.products[0]])
        self.assert_same()

    def test_highest_discount_wins(self):
        p1 = self.products[0]
        self.promo('10', self.running, products=[p1])
        self.promo('40', self.running, mains=[self.cat_a])
        self.promo('20', self.running, subs=[self.sub_a1])
        self.assert_same()

    def test_far_fewer_queries(self):
        for i in range(30):
            self.products.append(Product.objects.create(name=f'x{i}', description='d', main_category=self.cat_b,
                                                        price=D('5.00'), available_in_stock=1))
        self.promo('10', self.running, mains=[self.cat_b])
        batch = list(Product.objects.select_related('main_category__restaurant__main_owner',
                                                    'main_category__restaurant__branch_owner',
                                                    'main_category__owner').filter(pk__in=[p.pk for p in self.products]))
        with CaptureQueriesContext(connection) as ctx:
            apply_active_promotions(batch)
            prices = [p.get_current_price() for p in batch]
        self.assertLessEqual(len(ctx.captured_queries), 4)
        self.assertEqual(len(prices), len(batch))
