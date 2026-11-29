"""
Staff Meals report: what the restaurant's staff ate (never part of the sales reports).

Same scope and permissions as the sales report (owner / branch owner / manager with
"view_reports"), same period choices. Shows the value at menu price, per staff member, per item
and per meal; no paid/unpaid columns because staff meals are never paid. CSV export included.
"""
import csv
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone

from orders.models import Order, StaffMeal
from .forecast import NOT_SOLD

PERIODS = ('today', 'yesterday', 'week', 'month', 'custom')


def _period_bounds(period, date_from, date_to):
    today = timezone.localtime(timezone.now()).date()
    aware = lambda d: timezone.make_aware(datetime.combine(d, datetime.min.time()))
    if period == 'yesterday':
        return aware(today - timedelta(days=1)), aware(today), today - timedelta(days=1), today - timedelta(days=1)
    if period == 'week':
        return aware(today - timedelta(days=6)), aware(today + timedelta(days=1)), today - timedelta(days=6), today
    if period == 'month':
        return aware(today.replace(day=1)), aware(today + timedelta(days=1)), today.replace(day=1), today
    if period == 'custom':
        try:
            d1 = datetime.strptime(date_from, '%Y-%m-%d').date() if date_from else today
            d2 = datetime.strptime(date_to, '%Y-%m-%d').date() if date_to else d1
        except ValueError:
            d1 = d2 = today
        if d2 < d1:
            d1, d2 = d2, d1
        return aware(d1), aware(d2 + timedelta(days=1)), d1, d2
    return aware(today), aware(today + timedelta(days=1)), today, today


def _scoped_orders(request):
    """This user's restaurant(s), exactly like the sales report."""
    from admin_panel.restaurant_utils import get_restaurant_context, restaurant_orders_q
    ctx = get_restaurant_context(request.user, request.session.get('selected_restaurant_id'), request)
    current, view_all = ctx['current_restaurant'], ctx['view_all_restaurants']
    if request.user.is_administrator():
        return Order.objects.all()
    if current and not view_all:
        return Order.objects.filter(restaurant_orders_q(current))
    q = Q()
    rests = list(ctx['accessible_restaurants'])
    for r in rests:
        q |= restaurant_orders_q(r)
    return Order.objects.filter(q) if rests else Order.objects.none()


@login_required
def staff_meals_report(request):
    u = request.user
    if not (u.is_administrator() or u.is_owner() or u.is_main_owner() or u.is_branch_owner() or u.is_manager()):
        messages.error(request, 'Access denied. Owner or manager role required.')
        return redirect('restaurant:home')
    if not u.has_feature('view_reports'):
        messages.error(request, "You don't have permission to view reports.")
        return redirect('restaurant:home')

    period = request.GET.get('period', 'today')
    if period not in PERIODS:
        period = 'today'
    date_from, date_to = request.GET.get('date_from', ''), request.GET.get('date_to', '')
    start, end, d1, d2 = _period_bounds(period, date_from, date_to)

    orders = (_scoped_orders(request)
              .filter(payment_status='staff_meal', created_at__gte=start, created_at__lt=end)
              .exclude(status__in=NOT_SOLD)      # a cancelled staff meal was never eaten
              .distinct())
    meals = (StaffMeal.objects.filter(order__in=orders)
             .select_related('order', 'order__table_info', 'staff', 'recorded_by')
             .prefetch_related('order__order_items__product')
             .order_by('-order__created_at'))

    rows, per_staff, per_item = [], {}, {}
    total_value, total_qty = Decimal('0'), 0
    for m in meals:
        items = list(m.order.order_items.all())
        qty = sum(i.quantity for i in items)
        value = sum((i.unit_price * i.quantity for i in items), Decimal('0'))
        total_value += value
        total_qty += qty
        key = ('id', m.staff_id) if m.staff_id else ('name', m.staff_name.strip().lower())
        s = per_staff.setdefault(key, {'name': m.staff_name, 'role': m.staff_role, 'meals': 0, 'qty': 0,
                                       'value': Decimal('0')})
        s['meals'] += 1
        s['qty'] += qty
        s['value'] += value
        for i in items:
            name = i.product.name if i.product else '—'
            it = per_item.setdefault(name, {'name': name, 'qty': 0, 'value': Decimal('0')})
            it['qty'] += i.quantity
            it['value'] += i.unit_price * i.quantity
        rows.append({
            'meal': m, 'order': m.order, 'value': value, 'qty': qty,
            'items': ', '.join(f"{i.quantity}x {i.product.name if i.product else '—'}" for i in items),
            'recorded_by': ((m.recorded_by.get_full_name() or m.recorded_by.username) if m.recorded_by else ''),
        })

    staff_rows = sorted(per_staff.values(), key=lambda s: s['value'], reverse=True)
    item_rows = sorted(per_item.values(), key=lambda s: s['qty'], reverse=True)

    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="staff_meals_{d1}_{d2}.csv"'
        response.write('﻿')
        w = csv.writer(response)
        safe = _csv_safe
        w.writerow(['Date', 'Order', 'Staff', 'Role', 'Approved by', 'Recorded by', 'Items', 'Quantity', 'Value'])
        for r in rows:
            w.writerow([timezone.localtime(r['order'].created_at).strftime('%Y-%m-%d %H:%M'),
                        safe(r['order'].order_number), safe(r['meal'].staff_name), safe(r['meal'].staff_role),
                        safe(r['meal'].approved_by), safe(r['recorded_by']), safe(r['items']), r['qty'],
                        f"{r['value']:.2f}"])
        w.writerow([])
        w.writerow(['Total', '', '', '', '', '', '', total_qty, f'{total_value:.2f}'])
        return response

    return render(request, 'reports/staff_meals.html', {
        'period': period, 'date_from': d1.isoformat(), 'date_to': d2.isoformat(),
        'rows': rows, 'staff_rows': staff_rows, 'item_rows': item_rows,
        'total_value': total_value, 'total_qty': total_qty, 'total_meals': len(rows),
        'currency_symbol': u.get_currency_symbol() if hasattr(u, 'get_currency_symbol') else '',
    })


def _csv_safe(value):
    """No spreadsheet formulas from typed names (=, +, -, @ at the start)."""
    s = str(value or '')
    return "'" + s if s[:1] in ('=', '+', '-', '@', '\t', '\r') else s
