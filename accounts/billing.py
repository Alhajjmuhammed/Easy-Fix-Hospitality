"""
Easy Fix subscription billing: who pays for a user's restaurant, the "your subscription ends
soon" warning, and recording a payment (which moves the end date forward).
"""
import calendar
import logging
from datetime import date, timedelta

from django.core.cache import cache
from django.db import transaction

logger = logging.getLogger(__name__)

WARN_DAYS = 14  # the owner is warned this many days before the end date (and during grace)
OWNER_ROLES = ('owner', 'main_owner', 'branch_owner')
NOTICE_ROLES = OWNER_ROLES + ('manager',)


def add_months(day, months):
    """day + n calendar months (31 Jan + 1 month = 28/29 Feb)."""
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def paying_owner(user):
    """The owner whose subscription covers this user (same rules as the subscription middleware)."""
    role = getattr(getattr(user, 'role', None), 'name', None)
    if role in ('owner', 'main_owner'):
        return user
    if role == 'branch_owner':
        from restaurant.models import Restaurant
        branch = Restaurant.objects.filter(branch_owner=user).select_related(
            'parent_restaurant__main_owner').first()
        if branch and branch.parent_restaurant and branch.parent_restaurant.main_owner_id:
            return branch.parent_restaurant.main_owner
        return user
    if role and getattr(user, 'owner_id', None):
        return paying_owner(user.owner) if user.owner.role and user.owner.role.name == 'branch_owner' else user.owner
    return None


def notice_for(subscription, today=None):
    """
    What to tell the restaurant about its subscription, or None when nothing is due.
    level: 'warning' (ends within WARN_DAYS) or 'danger' (ended; the grace days are running).
    """
    if subscription is None or subscription.is_blocked_by_admin or subscription.subscription_status != 'active':
        return None
    today = today or date.today()
    end = subscription.subscription_end_date
    days_left = (end - today).days
    if days_left > WARN_DAYS:
        return None
    if days_left >= 0:
        return {'level': 'warning', 'end_date': end, 'days_left': days_left, 'grace_days_left': None}
    grace_end = end + timedelta(days=subscription.grace_period_days)
    grace_left = (grace_end - today).days
    if grace_left < 0:
        return None  # past grace: the middleware blocks the restaurant
    return {'level': 'danger', 'end_date': end, 'days_left': days_left, 'grace_days_left': grace_left,
            'block_date': grace_end + timedelta(days=1)}


def notice_for_user(user):
    if not getattr(user, 'is_authenticated', False):
        return None
    role = getattr(getattr(user, 'role', None), 'name', None)
    if role not in NOTICE_ROLES:
        return None
    from accounts.models import RestaurantSubscription
    owner = paying_owner(user)
    if owner is None:
        return None
    subscription = RestaurantSubscription.objects.filter(restaurant_owner=owner).first()
    return notice_for(subscription)


def subscription_notice(request):
    """Context processor: {{ subscription_notice }} for owners and managers (one small query)."""
    user = getattr(request, 'user', None)
    if user is None or not getattr(user, 'is_authenticated', False) or request.path.startswith('/system-admin/'):
        return {}
    from django.utils.functional import SimpleLazyObject

    def _notice():
        try:
            return notice_for_user(user)
        except Exception:
            logger.warning('Subscription notice failed for user %s', getattr(user, 'pk', None), exc_info=True)
            return None
    return {'subscription_notice': SimpleLazyObject(_notice)}  # only queried by pages that show it


def record_payment(subscription, *, amount, currency, method, months, paid_on, recorded_by,
                   reference='', notes='', plan=None):
    """
    Save a payment and move the subscription forward by `months` from its end date (or from
    today when it already ended). An expired subscription becomes active again and the users the
    expiry switched off are switched back on; a restaurant the admin BLOCKED stays blocked (only
    Unblock lifts that). Returns the payment.
    """
    from accounts.models import RestaurantSubscription, SubscriptionLog, SubscriptionPayment
    with transaction.atomic():
        sub = RestaurantSubscription.objects.select_for_update().get(pk=subscription.pk)
        today = date.today()
        old_end, old_status = sub.subscription_end_date, sub.subscription_status
        if old_end >= today:
            period_start = old_end + timedelta(days=1)
            # counted from the day after the old end, minus one day: same date as before in
            # normal months, but a month-end stays a month-end (31 Jan -> 28 Feb -> 31 Mar;
            # it used to drift to 28 Mar, 28 Apr ...)
            new_end = add_months(period_start, months) - timedelta(days=1)
        else:
            period_start = today
            new_end = add_months(today, months)
        payment = SubscriptionPayment.objects.create(
            subscription=sub, amount=amount, currency=currency, method=method, months=months,
            paid_on=paid_on, period_start=period_start, period_end=new_end,
            reference=reference, notes=notes, recorded_by=recorded_by)
        sub.subscription_end_date = new_end
        sub.last_payment_date = paid_on
        sub.next_billing_date = new_end
        sub.expiration_warning_sent = False
        sub.warning_sent_date = None
        if sub.subscription_status in ('expired', 'blocked') and not sub.is_blocked_by_admin:
            sub.subscription_status = 'active'
        if plan and plan != sub.subscription_plan:
            sub.subscription_plan = plan
        sub.save()
        if sub.is_active:
            sub.reactivate_suspended_users()
        SubscriptionLog.objects.create(
            subscription=sub, action='renewed',
            description=(f"Payment {payment.invoice_number}: {currency} {amount} for {months} month(s); "
                         f"end date {old_end} -> {new_end}"),
            old_end_date=old_end, new_end_date=new_end,
            old_status=old_status, new_status=sub.subscription_status, performed_by=recorded_by)
    cache.delete(f'sub_status_ok_{sub.pk}')
    return payment
