"""
Closed bills (Dec 2026, set per restaurant by the system admin; off by default).

When a restaurant has `hide_paid_orders` on, cashier and customer care stop seeing an order
`hide_paid_after_hours` hours after its bill was closed (fully paid, or made a staff meal):
their order, payment and receipt lists show the open bills only. Owners, managers and every
other role see everything as before. Nothing is deleted or changed: only those lists skip them.

With the switch on, cashier and customer care also see reports only when the owner (or the
system admin) has given them the report permission on purpose (see User.has_feature).
"""
from datetime import timedelta

from django.db import transaction

from django.db.models import Q
from django.utils import timezone

CLOSED_STATUSES = ('paid', 'staff_meal')
HIDE_ROLES = ('cashier', 'customer_care')
REPORT_FEATURES = ('view_reports', 'export_reports')
# Paid but still needing staff: waiting to be accepted (Marketplace, customer-paid delivery /
# pickup) or on the road. These stay visible however long ago they were paid.
STILL_OPEN_STATUSES = ('pending', 'out_for_delivery')
# Delivery / pickup and EasyFix Marketplace orders are paid before they are cooked: they stay
# visible until finished (cashier / customer care may dispatch them). Dine-in orders paid up
# front are hidden after the hours even if nobody marked them served (most never do).
KITCHEN_STATUSES = ('confirmed', 'preparing', 'ready')

_UNSET = object()


def _role(user):
    return getattr(getattr(user, 'role', None), 'name', None)


def hiding_restaurant(user):
    """The restaurant whose 'hide paid orders' switch applies to this user, or None
    (not cashier / customer care, switch off, or no restaurant). Remembered on the user
    object for the rest of the request."""
    cached = getattr(user, '_closed_bills_restaurant', _UNSET)
    if cached is not _UNSET:
        return cached
    restaurant = None
    if user is not None and getattr(user, 'is_authenticated', False) and _role(user) in HIDE_ROLES:
        restaurant = restaurant_hiding_for_owner(user.get_owner())
    try:
        user._closed_bills_restaurant = restaurant
    except Exception:
        pass
    return restaurant


def restaurant_hiding_for_owner(owner):
    """The restaurant this owner account runs, if its 'hide paid orders' switch is on."""
    if owner is None:
        return None
    try:
        from restaurant.models_restaurant import Restaurant
        with transaction.atomic():  # a database error never spoils the caller's transaction
            found = Restaurant.for_owner(owner)
        return found if found is not None and found.hide_paid_orders else None
    except Exception:
        return None


def owner_of_restaurant(restaurant):
    """The owner account whose staff work in this restaurant (branch owner of a branch)."""
    if restaurant.is_main_restaurant:
        return restaurant.main_owner
    return restaurant.branch_owner or restaurant.main_owner


def default_features(owner, role_name, defaults):
    """Built-in features for a new permission set: without the reports for cashier /
    customer care while the restaurant hides paid orders (the owner gives them on purpose)."""
    if role_name in HIDE_ROLES and restaurant_hiding_for_owner(owner) is not None:
        return [s for s in defaults if s not in REPORT_FEATURES]
    return list(defaults)


def switch_applies(restaurant):
    """False for a branch whose staff belong to another restaurant's account (a branch the
    main owner runs himself, or with no branch owner): the switch there has no staff to affect."""
    from restaurant.models_restaurant import Restaurant
    owner = owner_of_restaurant(restaurant)
    return owner is not None and getattr(Restaurant.for_owner(owner), 'pk', None) == restaurant.pk


def revoke_staff_reports(restaurant):
    """Switch turned on: cashier / customer care lose the reports in this restaurant's Staff
    Permissions; the owner ticks them again for whoever may see reports. What was taken away
    is remembered on the restaurant, so turning the switch off gives back exactly that."""
    from accounts.models import RolePermissionSet
    if not switch_applies(restaurant):
        return
    owner = owner_of_restaurant(restaurant)
    revoked = {}
    for rps in RolePermissionSet.objects.filter(owner=owner, role_name__in=HIDE_ROLES):
        had = list(rps.features.filter(slug__in=REPORT_FEATURES))
        if had:
            rps.features.remove(*had)
        revoked[str(rps.pk)] = sorted(f.slug for f in had)   # every set there now ([] = had none)
    restaurant.hide_paid_revoked = revoked
    restaurant.save(update_fields=['hide_paid_revoked'])


def restore_staff_reports(restaurant):
    """Switch turned off: cashier / customer care get back the reports the switch took away
    (not ones the owner had removed before it was turned on). Permission sets made while the
    switch was on were made without reports, so they get their role's default reports."""
    from accounts.models import Feature, RolePermissionSet
    from accounts.permissions_defaults import DEFAULT_ROLE_FEATURES
    if not switch_applies(restaurant):
        return
    owner = owner_of_restaurant(restaurant)
    revoked = restaurant.hide_paid_revoked
    for rps in RolePermissionSet.objects.filter(owner=owner, role_name__in=HIDE_ROLES):
        if revoked is not None and str(rps.pk) in revoked:
            slugs = [s for s in revoked[str(rps.pk)] if s in REPORT_FEATURES]
        else:   # made while the switch was on (or switched on before this was remembered)
            slugs = [s for s in REPORT_FEATURES if s in DEFAULT_ROLE_FEATURES.get(rps.role_name, [])]
        rps.features.add(*Feature.objects.filter(slug__in=slugs))
    restaurant.hide_paid_revoked = None
    restaurant.save(update_fields=['hide_paid_revoked'])


def hide_after_hours(user):
    """Hours after which this user stops seeing a closed bill, or None (sees everything)."""
    restaurant = hiding_restaurant(user)
    return max(1, restaurant.hide_paid_after_hours or 1) if restaurant else None


def cutoff(user):
    """Closed before this moment = hidden for this user; None = nothing hidden."""
    hours = hide_after_hours(user)
    return timezone.now() - timedelta(hours=hours) if hours else None


def closed_before(cut, prefix=''):
    """Q for orders whose bill closed before `cut` and that need nobody any more. Bills closed
    before paid_at existed (or staff meals without a time) use the order time instead."""
    p = prefix
    still_needed = Q(**{f'{p}status__in': STILL_OPEN_STATUSES}) | (
        Q(**{f'{p}status__in': KITCHEN_STATUSES}) & (
            Q(**{f'{p}order_type__in': ('delivery', 'pickup')})
            | Q(**{f'{p}marketplace_order__isnull': False})        # EasyFix Marketplace order
            | Q(**{f'{p}table_info__marketplace_link__isnull': False})))
    return Q(**{f'{p}payment_status__in': CLOSED_STATUSES}) & ~still_needed & (
        Q(**{f'{p}paid_at__lt': cut}) | Q(**{f'{p}paid_at__isnull': True, f'{p}created_at__lt': cut}))


def hide_closed(qs, user, prefix=''):
    """Order queryset (or Payment queryset with prefix='order__') without the closed bills
    this user no longer sees. Unchanged when the switch is off or for other roles."""
    cut = cutoff(user)
    return qs.exclude(closed_before(cut, prefix)) if cut else qs


def is_hidden(order, user):
    cut = cutoff(user)
    return bool(cut) and type(order).objects.filter(pk=order.pk).filter(closed_before(cut)).exists()


def reports_need_explicit_permission(user):
    """With the switch on, cashier / customer care see reports only by the owner's choice."""
    return hiding_restaurant(user) is not None
