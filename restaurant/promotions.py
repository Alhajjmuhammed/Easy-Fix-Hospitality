"""
Happy-hour promotions for many products at once.

Product.get_active_promotion() looks up the promotions with one query per product. The app's
menu and the offline-sync download serialize every product, so a menu of 200 dishes made
~200 extra queries per request. apply_active_promotions() finds the same answer for a whole
list of products with three queries and stores it in each product's `_active_promotion_cache`
(which Product.get_active_promotion() / get_current_price() already read).

Same rule as Product.get_active_promotion():
- promotions of the product's owner (its category's owner), switched on, running today;
- that name the product, its category, or its sub-category (only if it has one);
- running at this moment (a promotion may cross midnight);
- the highest discount wins.
"""
from django.utils import timezone


def _running_now(promo, now_time):
    if promo.start_time <= promo.end_time:
        return promo.start_time <= now_time <= promo.end_time
    return now_time >= promo.start_time or now_time <= promo.end_time      # crosses midnight


def apply_active_promotions(products, now=None):
    """Set `_active_promotion_cache` on every product (None when no promotion applies)."""
    from .models import HappyHourPromotion
    products = [p for p in products if not hasattr(p, '_active_promotion_cache')]
    if not products:
        return
    now = timezone.localtime(now or timezone.now())
    today, now_time = str(now.weekday() + 1), now.time()

    owner_of_category = {}
    for p in products:
        if p.main_category_id not in owner_of_category:
            owner = p.main_category.get_owner() if p.main_category_id else None
            owner_of_category[p.main_category_id] = owner.pk if owner else None
    owner_ids = {o for o in owner_of_category.values() if o}
    if not owner_ids:
        for p in products:
            p._active_promotion_cache = None
        return

    promos = [x for x in HappyHourPromotion.objects.filter(
        owner_id__in=owner_ids, is_active=True, days_of_week__contains=today,
    ) if _running_now(x, now_time)]
    if not promos:
        for p in products:
            p._active_promotion_cache = None
        return
    ids = [x.pk for x in promos]
    T = HappyHourPromotion
    by_product, by_main, by_sub = {}, {}, {}
    for pid, oid in T.products.through.objects.filter(happyhourpromotion_id__in=ids).values_list(
            'happyhourpromotion_id', 'product_id'):
        by_product.setdefault(pid, set()).add(oid)
    for pid, oid in T.main_categories.through.objects.filter(happyhourpromotion_id__in=ids).values_list(
            'happyhourpromotion_id', 'maincategory_id'):
        by_main.setdefault(pid, set()).add(oid)
    for pid, oid in T.sub_categories.through.objects.filter(happyhourpromotion_id__in=ids).values_list(
            'happyhourpromotion_id', 'subcategory_id'):
        by_sub.setdefault(pid, set()).add(oid)

    for p in products:
        owner_id = owner_of_category.get(p.main_category_id)
        best = None
        for x in promos:
            if x.owner_id != owner_id:
                continue
            if (p.pk in by_product.get(x.pk, ())
                    or (p.main_category_id and p.main_category_id in by_main.get(x.pk, ()))
                    or (p.sub_category_id and p.sub_category_id in by_sub.get(x.pk, ()))):
                if best is None or x.discount_percentage > best.discount_percentage:
                    best = x
        p._active_promotion_cache = best


def apply_to_categories(categories):
    """Precompute for every product reached through CategorySerializer's prefetches."""
    products = []
    for c in categories:
        for s in getattr(c, '_active_subs', []):
            products.extend(getattr(s, '_available_products', []))
    apply_active_promotions(products)
