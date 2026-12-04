"""
System admin: subscription billing (payments and invoices), My Profile and the audit log.
"""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.billing import WARN_DAYS, record_payment
from accounts.models import AuditLog, RestaurantSubscription, SubscriptionPayment, User
from .views import _can_access

MAX_PAYMENT = Decimal('9999999999.99')


def _subscriptions():
    return (RestaurantSubscription.objects
            .select_related('restaurant_owner', 'restaurant_owner__role')
            .order_by('subscription_end_date'))


def expiring_soon(today=None):
    """Subscriptions ending within WARN_DAYS, or ended but not yet blocked (grace), soonest first."""
    today = today or date.today()
    out = []
    for sub in _subscriptions().filter(subscription_end_date__lte=today + timedelta(days=WARN_DAYS),
                                       is_blocked_by_admin=False, subscription_status='active'):
        grace_end = sub.subscription_end_date + timedelta(days=sub.grace_period_days)
        if grace_end < today:
            continue
        out.append({'sub': sub, 'days_left': (sub.subscription_end_date - today).days,
                    'block_date': grace_end + timedelta(days=1)})
    return out


@login_required
def billing_list(request):
    if not _can_access(request.user, 'restaurants', 'view'):
        messages.error(request, 'Access denied.')
        return redirect('system_admin:dashboard')
    today = date.today()
    rows = []
    for sub in _subscriptions():
        owner = sub.restaurant_owner
        rows.append({
            'sub': sub,
            'name': owner.restaurant_name or owner.username,
            'days_left': (sub.subscription_end_date - today).days,
            'last_payment': sub.payments.first(),
        })
    return render(request, 'system_admin/billing_list.html', {
        'rows': rows, 'expiring': expiring_soon(today), 'warn_days': WARN_DAYS,
    })


@login_required
def billing_detail(request, owner_id):
    if not _can_access(request.user, 'restaurants', 'view'):
        messages.error(request, 'Access denied.')
        return redirect('system_admin:dashboard')
    owner = get_object_or_404(User, id=owner_id, role__name__in=['owner', 'main_owner', 'branch_owner'])
    sub = RestaurantSubscription.objects.filter(restaurant_owner=owner).first()
    can_edit = _can_access(request.user, 'restaurants', 'edit')

    if request.method == 'POST':
        if not can_edit:
            messages.error(request, 'Access denied.')
            return redirect('system_admin:billing_detail', owner_id=owner.id)
        if sub is None:
            messages.error(request, 'This restaurant has no subscription yet. Use "Extend subscription" on the Restaurants page first.')
            return redirect('system_admin:billing_detail', owner_id=owner.id)
        errors = []
        try:
            amount = Decimal((request.POST.get('amount') or '').replace(',', '').strip())
            if not amount.is_finite() or amount <= 0 or amount > MAX_PAYMENT:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append('Enter the amount paid (a number above 0).')
        try:
            months = int(request.POST.get('months') or 0)
            if not 1 <= months <= 36:
                raise ValueError
        except (TypeError, ValueError):
            errors.append('Months must be between 1 and 36.')
        try:
            paid_on = date.fromisoformat(request.POST.get('paid_on') or '')
            if paid_on > date.today():
                errors.append('The payment date cannot be in the future.')
        except ValueError:
            errors.append('Enter the date the money was received.')
        method = request.POST.get('method') or 'cash'
        if method not in dict(SubscriptionPayment.METHOD_CHOICES):
            errors.append('Choose how it was paid.')
        currency = (request.POST.get('currency') or '').strip().upper() or owner.currency_code or 'USD'
        if not (len(currency) == 3 and currency.isascii() and currency.isalpha()):
            errors.append('Currency must be a 3-letter code, e.g. TZS, KES, USD.')
        plan = request.POST.get('plan') or None
        if plan and plan not in dict(RestaurantSubscription.SUBSCRIPTION_PLAN_CHOICES):
            errors.append('Choose a valid plan.')
        if errors:
            for e in errors:
                messages.error(request, e)
            return redirect('system_admin:billing_detail', owner_id=owner.id)
        reference = (request.POST.get('reference') or '').strip()[:100]
        # A double click / page resubmit must not record (and extend) the same payment twice.
        if SubscriptionPayment.objects.filter(
                subscription=sub, amount=amount, months=months, method=method, paid_on=paid_on,
                reference=reference, recorded_by=request.user,
                created_at__gte=timezone.now() - timedelta(minutes=2)).exists():
            messages.warning(request, 'This payment was already recorded a moment ago. It was not recorded twice.')
            return redirect('system_admin:billing_detail', owner_id=owner.id)
        payment = record_payment(
            sub, amount=amount, currency=currency, method=method, months=months, paid_on=paid_on,
            recorded_by=request.user, reference=reference,
            notes=(request.POST.get('notes') or '').strip()[:2000], plan=plan)
        sub.refresh_from_db()
        messages.success(request, f'Payment {payment.invoice_number} recorded. The subscription now runs until '
                                  f'{sub.subscription_end_date:%d %b %Y}.')
        if sub.is_blocked_by_admin:
            messages.warning(request, 'This restaurant is still BLOCKED. Press Unblock on the Restaurants page to let them work again.')
        return redirect('system_admin:billing_detail', owner_id=owner.id)

    return render(request, 'system_admin/billing_detail.html', {
        'owner': owner, 'sub': sub, 'can_edit': can_edit,
        'name': owner.restaurant_name or owner.username,
        'payments': sub.payments.select_related('recorded_by') if sub else [],
        'days_left': (sub.subscription_end_date - date.today()).days if sub else None,
        'methods': SubscriptionPayment.METHOD_CHOICES,
        'plans': RestaurantSubscription.SUBSCRIPTION_PLAN_CHOICES,
        'today': date.today(),
        'default_plan': ('basic' if sub and sub.subscription_plan == 'trial' else (sub.subscription_plan if sub else 'basic')),
    })


def invoice_context(payment):
    sub = payment.subscription
    owner = sub.restaurant_owner
    return {'payment': payment, 'sub': sub, 'owner': owner, 'name': owner.restaurant_name or owner.username}


@login_required
def billing_invoice(request, payment_id):
    if not _can_access(request.user, 'restaurants', 'view'):
        return HttpResponseForbidden('Access denied.')
    payment = get_object_or_404(SubscriptionPayment.objects.select_related(
        'subscription__restaurant_owner', 'recorded_by'), id=payment_id)
    return render(request, 'billing/invoice.html', invoice_context(payment))


# ── My Profile ────────────────────────────────────────────────────────────────

@login_required
def my_profile(request):
    user = request.user
    if not (user.is_administrator() or user.is_admin_staff()):
        messages.error(request, 'Access denied.')
        return redirect('accounts:login')
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'update_profile':
            first = (request.POST.get('first_name') or '').strip()[:150]
            last = (request.POST.get('last_name') or '').strip()[:150]
            email = (request.POST.get('email') or '').strip()[:254]
            phone = (request.POST.get('phone_number') or '').strip()[:15]  # column is 15 long
            if not first:
                messages.error(request, 'First name is required.')
            elif email and User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
                messages.error(request, 'Another account already uses that email.')
            else:
                user.first_name, user.last_name, user.email = first, last, email
                fields = ['first_name', 'last_name', 'email']
                if hasattr(user, 'phone_number'):
                    user.phone_number = phone
                    fields.append('phone_number')
                user.save(update_fields=fields)
                messages.success(request, 'Profile updated.')
        elif action == 'change_password':
            current = request.POST.get('current_password') or ''
            new = request.POST.get('new_password') or ''
            confirm = request.POST.get('confirm_password') or ''
            if not user.check_password(current):
                messages.error(request, 'Your current password is not correct.')
            elif not new or new != confirm:
                messages.error(request, 'The new passwords do not match.')
            else:
                try:
                    validate_password(new, user)
                except ValidationError as e:
                    for m in e.messages:
                        messages.error(request, m)
                else:
                    user.set_password(new)
                    user.save(update_fields=['password'])
                    update_session_auth_hash(request, user)
                    messages.success(request, 'Password changed.')
        return redirect('system_admin:my_profile')
    return render(request, 'system_admin/my_profile.html', {'profile_user': user})


# ── Audit log ─────────────────────────────────────────────────────────────────

@login_required
def audit_log(request):
    if not request.user.is_administrator():
        messages.error(request, 'Access denied.')
        return redirect('system_admin:dashboard')
    qs = AuditLog.objects.all()
    event = request.GET.get('event') or ''
    search = (request.GET.get('q') or '').strip()
    date_from, date_to = request.GET.get('date_from') or '', request.GET.get('date_to') or ''
    if event:
        qs = qs.filter(event_type=event)
    if search:
        qs = qs.filter(Q(username__icontains=search) | Q(description__icontains=search) |
                       Q(ip_address__startswith=search) if _looks_like_ip(search) else
                       Q(username__icontains=search) | Q(description__icontains=search))
    try:
        if date_from:
            qs = qs.filter(created_at__date__gte=date.fromisoformat(date_from))
        if date_to:
            qs = qs.filter(created_at__date__lte=date.fromisoformat(date_to))
    except ValueError:
        messages.error(request, 'Dates must look like 2026-12-31.')
    page = Paginator(qs.only('event_type', 'username', 'description', 'ip_address', 'created_at',
                             'target_model', 'target_id'), 50).get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'system_admin/audit_log.html', {
        'page': page, 'events': AuditLog.EVENT_TYPE_CHOICES, 'event': event, 'q': search,
        'date_from': date_from, 'date_to': date_to, 'query_string': params.urlencode(),
    })


def _looks_like_ip(text):
    return all(part.isdigit() for part in text.split('.') if part) and '.' in text
