"""
Owner panel "Open Orders": orders from before today that were never paid or cancelled.
They keep their table "occupied" on every order screen and stay in the unpaid totals.
The owner cleans them up: pay them (Payments page, which can pay several at once) or
cancel the ones that were never really served or paid (same rules as every other cancel:
permission, no payment taken, stock given back, table freed).
"""
import json
import logging
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts.models import get_owner_filter
from orders.models import Order
from restaurant_system.db_utils import managed_owner_ids

logger = logging.getLogger(__name__)

OPEN_STATUSES = ['pending', 'confirmed', 'preparing', 'ready', 'served']
CANCEL_MAX = 200


def _is_management(user):
    return (user.is_administrator() or user.is_owner() or user.is_main_owner()
            or user.is_branch_owner() or user.is_manager())


def _scope(user):
    owner = get_owner_filter(user)
    if not owner:
        return Order.objects.all() if user.is_administrator() else Order.objects.none()
    return Order.objects.filter(
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )


def _old_open(user):
    """Open (unpaid / part-paid, not cancelled) orders created before today (local day)."""
    today_start = timezone.localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    return (_scope(user).filter(status__in=OPEN_STATUSES, payment_status__in=['unpaid', 'partial'],
                                created_at__lt=today_start).distinct())


@login_required
def open_orders(request):
    user = request.user
    if not _is_management(user):
        messages.error(request, 'Access denied.')
        return redirect('restaurant:home')
    if not user.has_feature('manage_orders'):
        messages.error(request, "You don't have permission to manage orders.")
        return redirect('admin_panel:admin_dashboard')

    qs = (_old_open(user).select_related('table_info', 'ordered_by')
          .prefetch_related('payments', 'order_items__product').order_by('created_at'))
    total_count = qs.count()
    tables_held = qs.filter(table_info__isnull=False).values('table_info').distinct().count()
    page_obj = Paginator(qs, 50).get_page(request.GET.get('page'))
    today = timezone.localtime(timezone.now()).date()
    rows = []
    for o in page_obj.object_list:
        live = [p for p in o.payments.all() if not p.is_voided]
        paid = sum((p.amount for p in live), Decimal('0.00'))
        day = timezone.localtime(o.created_at).date()
        rows.append({
            'order': o,
            'paid': paid,
            'balance': max(o.total_amount - paid, Decimal('0.00')),
            'age_days': (today - day).days,
            'day_iso': day.isoformat(),
            'cancellable': not live,          # an order with money taken is paid off, never cancelled
        })
    can_pay = user.has_feature('process_payments') and user.has_feature('owner_payments')
    return render(request, 'admin_panel/open_orders.html', {
        'rows': rows,
        'page_obj': page_obj,
        'total_count': total_count,
        'tables_held': tables_held,
        'can_cancel': user.has_feature('cancel_orders'),
        'can_pay': can_pay,
    })


@login_required
@require_http_methods(['POST'])
def cancel_open_orders(request):
    """Cancel several old open orders, one by one through the panel's normal cancel."""
    from admin_panel.views import _admin_cancel_order
    user = request.user
    if not _is_management(user) or not user.has_feature('manage_orders'):
        return JsonResponse({'success': False, 'message': 'Access denied'}, status=403)
    if not user.has_feature('cancel_orders'):
        return JsonResponse({'success': False, 'message': "You don't have permission to cancel orders."}, status=403)
    try:
        data = json.loads(request.body or b'{}')
        if not isinstance(data, dict):
            raise ValueError('not an object')
        ids = sorted({int(i) for i in (data.get('order_ids') or [])})
    except (TypeError, ValueError, AttributeError):
        return JsonResponse({'success': False, 'message': 'Invalid request'}, status=400)
    reason = str(data.get('reason') or '').strip()
    if not ids:
        return JsonResponse({'success': False, 'message': 'Select at least one order.'}, status=400)
    if len(ids) > CANCEL_MAX:
        return JsonResponse({'success': False, 'message': f'Select at most {CANCEL_MAX} orders at a time.'}, status=400)
    if not reason:
        return JsonResponse({'success': False, 'message': 'Cancellation reason is required.'}, status=400)
    allowed = {o.pk: o for o in _old_open(user).filter(pk__in=ids)}     # only this restaurant's old open orders
    cancelled, refused = [], []
    for oid in ids:
        order = allowed.get(oid)
        if order is None:
            refused.append({'id': oid, 'message': 'Not an open order of this restaurant from before today.'})
            continue
        ok, msg = _admin_cancel_order(request, order, reason)
        (cancelled if ok else refused).append({'id': oid, 'order_number': order.order_number, 'message': msg})
    return JsonResponse({'success': bool(cancelled), 'cancelled': len(cancelled), 'refused': refused,
                         'message': (f'{len(cancelled)} order(s) cancelled.' if cancelled else 'Nothing was cancelled.')
                                    + (f' {len(refused)} could not be cancelled.' if refused else '')})
