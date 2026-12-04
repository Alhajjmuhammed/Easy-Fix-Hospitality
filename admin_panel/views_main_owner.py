"""
Views for main owner monitoring of branch restaurants
Main owners can only VIEW data from branches, not manage them
"""

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse
from django.db.models import Sum, Count, Q, Subquery, OuterRef, Value
from django.utils import timezone
from datetime import timedelta
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from accounts.models import User
from restaurant.models_restaurant import Restaurant
from restaurant.models import Product, MainCategory, SubCategory, TableInfo
from orders.models import Order, OrderItem
from .restaurant_utils import (get_restaurant_context, restaurant_orders_q, restaurant_tables_products_q,
                               NON_REVENUE_STATUSES)
from restaurant_system.db_utils import managed_owner_ids


@login_required
def main_owner_dashboard(request):
    """Dashboard for main owners to monitor all their branches"""
    if not request.user.is_main_owner():
        messages.error(request, 'Only main owners can access this page.')
        return redirect('admin_panel:admin_dashboard')
    
    # Check PRO plan access for branch features
    if not request.user.can_access_branch_features():
        messages.error(request, 'Branch monitoring dashboard requires a PRO subscription. Please upgrade your plan.')
        return redirect('admin_panel:admin_dashboard')
    
    # Check if viewing a specific restaurant or all restaurants
    selected_restaurant_id = request.session.get('selected_restaurant_id')
    view_all_restaurants = request.session.get('view_all_restaurants', False)
    current_restaurant = None
    
    # Get base queryset of restaurants owned by this main owner
    base_restaurants = Restaurant.objects.filter(main_owner=request.user)
    
    if selected_restaurant_id and not view_all_restaurants:
        # Viewing a specific restaurant — resolved like every other admin-panel page
        # (session stores the owner USER id; see get_restaurant_context).
        try:
            current_restaurant = get_restaurant_context(
                request.user, selected_restaurant_id, request)['current_restaurant']
            if current_restaurant and current_restaurant.main_owner_id != request.user.id:
                current_restaurant = None
            if not current_restaurant:
                raise Restaurant.DoesNotExist
            restaurants = [current_restaurant]  # Only show selected restaurant
        except (User.DoesNotExist, Restaurant.DoesNotExist):
            # Invalid session value, clear it and show all
            if 'selected_restaurant_id' in request.session:
                del request.session['selected_restaurant_id']
            restaurants = base_restaurants.order_by('-is_main_restaurant', 'name')
    else:
        # Viewing all restaurants
        restaurants = base_restaurants.order_by('-is_main_restaurant', 'name')
    
    # Get main restaurant for context
    main_restaurant = base_restaurants.filter(is_main_restaurant=True).first()
    
    # Build per-restaurant stats using DB-level annotations — avoids 6 queries per restaurant
    from django.db.models import Case, When, DecimalField
    from django.utils.timezone import localtime
    today = localtime(timezone.now()).date()

    # Annotate directly on the restaurants queryset
    restaurant_ids = [r.id for r in restaurants]
    # Distinct counts are safe in one multi-join query; SUMs are not (each order would be
    # repeated once per joined product/staff row), so order figures are computed below
    # with one separate aggregate per restaurant.
    annotated = Restaurant.objects.filter(id__in=restaurant_ids).annotate(
        tables_count=Count('tables', distinct=True),
        products_count=Count('main_categories__products', distinct=True),
        staff_count=Count('branch_owner__owned_users', distinct=True),
    ).in_bulk()  # dict keyed by pk for O(1) lookup

    order_stats = {}
    for restaurant in restaurants:
        # Dine-in + this restaurant's pickup/delivery orders; revenue excludes
        # cancelled/refused/wasted orders.
        order_stats[restaurant.id] = Order.objects.filter(restaurant_orders_q(restaurant)).aggregate(
            orders_count=Count('id'),
            today_revenue=Sum('total_amount', filter=Q(created_at__date=today) & ~Q(status__in=NON_REVENUE_STATUSES) & ~Q(payment_status='staff_meal')),
            pending_orders=Count('id', filter=Q(status='pending')),
        )

    # Aggregate statistics
    total_orders = 0
    total_revenue = 0
    active_branches = 0
    total_staff = 0

    branch_stats = []

    for restaurant in restaurants:
        ann = annotated.get(restaurant.id, restaurant)
        _os = order_stats.get(restaurant.id, {})
        orders_count   = _os.get('orders_count')   or 0
        today_rev      = _os.get('today_revenue')  or 0
        staff_count    = getattr(ann, 'staff_count', 0)    or 0
        tables_count   = getattr(ann, 'tables_count', 0)   or 0
        products_count = getattr(ann, 'products_count', 0) or 0
        pending_count  = _os.get('pending_orders') or 0

        branch_stat = {
            'restaurant': restaurant,
            'orders_count': orders_count,
            'today_revenue': today_rev,
            'staff_count': staff_count,
            'tables_count': tables_count,
            'products_count': products_count,
            'pending_orders': pending_count,
            'is_active': restaurant.is_active,
        }
        branch_stats.append(branch_stat)

        # Add to totals
        total_orders  += orders_count
        total_revenue += today_rev
        total_staff   += staff_count
        if restaurant.is_active:
            active_branches += 1
    
    context = {
        'restaurants': restaurants,
        'branch_stats': branch_stats,
        'total_restaurants': len(restaurants),
        'total_orders': total_orders,
        'total_revenue': total_revenue,
        'active_branches': active_branches,
        'total_staff': total_staff,
        'main_restaurant': main_restaurant,
        'current_restaurant': current_restaurant,
        'view_all_restaurants': view_all_restaurants,
        'selected_restaurant_id': selected_restaurant_id,
        'can_manage_branches': True,  # main owners always can manage branches
        'can_switch_restaurants': True,
    }

    return render(request, 'admin_panel/main_owner_dashboard.html', context)


@login_required
def branch_reports(request):
    """Consolidated reports view for main owners"""
    if not request.user.is_main_owner():
        messages.error(request, 'Only main owners can access this page.')
        return redirect('admin_panel:admin_dashboard')
    
    # Check PRO plan access for branch features
    if not request.user.can_access_branch_features():
        messages.error(request, 'Branch reports require a PRO subscription. Please upgrade your plan.')
        return redirect('admin_panel:admin_dashboard')
    
    restaurants = Restaurant.objects.filter(main_owner=request.user).select_related('branch_owner').order_by('name')
    
    # Period: daily = today, weekly = last 7 days, monthly = last 30 days (default), custom = the dates
    report_type = request.GET.get('report_type') or ('custom' if (request.GET.get('date_from') or request.GET.get('date_to')) else 'monthly')
    today = timezone.localdate()
    if report_type == 'daily':
        date_from, date_to = today, today
    elif report_type == 'weekly':
        date_from, date_to = today - timedelta(days=6), today
    elif report_type == 'custom':
        date_from, date_to = _parse_day(request.GET.get('date_from')), _parse_day(request.GET.get('date_to'))
    else:
        report_type = 'monthly'
        date_from, date_to = today - timedelta(days=29), today
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    selected_restaurant = request.GET.get('restaurant')
    
    # Build query: each restaurant's own orders (restaurant_orders_q), so a branch the main
    # owner runs himself, or owner-only legacy tables, are never counted under two restaurants.
    restaurant_filter = restaurants
    if selected_restaurant and selected_restaurant != 'all':
        try:
            restaurants.get(id=selected_restaurant)
            restaurant_filter = restaurants.filter(id=selected_restaurant)
        except (Restaurant.DoesNotExist, ValueError, ValidationError):
            pass
    query = Q()
    for restaurant in restaurant_filter:
        query |= restaurant_orders_q(restaurant)

    if not query:
        orders = Order.objects.none()
    else:
        orders = Order.objects.filter(query)

    # Apply date filters (local days, last day included)
    if date_from:
        orders = orders.filter(created_at__gte=_day_start(date_from))
    if date_to:
        orders = orders.filter(created_at__lt=_day_start(date_to + timedelta(days=1)))
    
    # Calculate metrics — sales only (cancelled / not-sold orders are not revenue)
    sold = orders.exclude(status__in=NON_REVENUE_STATUSES).exclude(payment_status='staff_meal')
    total_orders = sold.count()
    total_revenue = sold.aggregate(total=Sum('total_amount'))['total'] or 0
    average_order = total_revenue / total_orders if total_orders > 0 else 0

    # Orders by status (every status, cancelled included, so the owner sees them)
    status_breakdown = orders.order_by().values('status').annotate(count=Count('id'))  # no default ordering in GROUP BY

    # Revenue by restaurant — one aggregate with a filtered Sum/Count per restaurant
    _rests = list(restaurant_filter)
    _agg = {}
    for restaurant in _rests:
        _rq = restaurant_orders_q(restaurant)
        _agg[f'rev_{restaurant.pk}'] = Sum('total_amount', filter=_rq)
        _agg[f'cnt_{restaurant.pk}'] = Count('id', filter=_rq)
    _per = sold.aggregate(**_agg) if _agg else {}

    restaurant_revenue = []
    for restaurant in _rests:
        rest_revenue = _per.get(f'rev_{restaurant.pk}') or 0
        rest_count = _per.get(f'cnt_{restaurant.pk}') or 0
        restaurant_revenue.append({
            'restaurant': restaurant,
            'revenue': rest_revenue,
            'orders': rest_count,
            'percentage': (rest_revenue / total_revenue * 100) if total_revenue > 0 else 0
        })
    
    # The per-branch table: each branch with its orders, sales, average and a score
    # (its sales as a share of the best branch's, 0-100)
    _top = max((r['revenue'] for r in restaurant_revenue), default=0)
    branches = []
    for row in restaurant_revenue:
        b = row['restaurant']
        b.total_orders = row['orders']
        b.total_revenue = row['revenue']
        b.avg_order_value = (row['revenue'] / row['orders']) if row['orders'] else 0
        b.performance_score = round(float(row['revenue']) / float(_top) * 100) if _top else 0
        branches.append(b)

    # Recent orders
    recent_orders = orders.order_by('-created_at')[:10]
    
    chart_labels, chart_data = _daily_revenue(sold, date_from, date_to)

    export = request.GET.get('export')
    if export in ('excel', 'pdf'):
        return _export_branch_report(export, restaurant_revenue, status_breakdown, total_orders,
                                     total_revenue, average_order, date_from, date_to)

    context = {
        'restaurants': restaurants,
        'selected_restaurant': selected_restaurant,
        'date_from': date_from,
        'date_to': date_to,
        'report_type': report_type,
        'total_orders': total_orders,
        'total_revenue': total_revenue,
        'average_order': average_order,
        'average_order_value': average_order,
        'branches': branches,
        'active_branches': sum(1 for r in _rests if getattr(r, 'is_active', True)),
        'status_breakdown': status_breakdown,
        'restaurant_revenue': restaurant_revenue,
        'recent_orders': recent_orders,
        'chart_labels': chart_labels,
        'chart_data': chart_data,
    }

    return render(request, 'admin_panel/branch_reports.html', context)


def _daily_revenue(sold, date_from, date_to):
    """Labels + revenue per local day (per month when the range is longer than 92 days)."""
    from django.db.models.functions import TruncDate, TruncMonth
    today = timezone.localdate()
    date_to = date_to or today
    date_from = date_from or (date_to - timedelta(days=29))
    if (date_to - date_from).days > 92:
        rows = dict(sold.filter(created_at__gte=_day_start(date_from), created_at__lt=_day_start(date_to + timedelta(days=1)))
                    .annotate(m=TruncMonth('created_at')).order_by().values_list('m').annotate(t=Sum('total_amount')))
        labels, data = [], []
        y, m = date_from.year, date_from.month
        while (y, m) <= (date_to.year, date_to.month):
            key = next((k for k in rows if k and k.year == y and k.month == m), None)
            labels.append('%04d-%02d' % (y, m))
            data.append(float(rows.get(key) or 0))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return labels, data
    rows = dict(sold.filter(created_at__gte=_day_start(date_from), created_at__lt=_day_start(date_to + timedelta(days=1)))
                .annotate(d=TruncDate('created_at')).order_by().values_list('d').annotate(t=Sum('total_amount')))
    labels, data = [], []
    day = date_from
    while day <= date_to:
        labels.append(day.strftime('%d %b'))
        data.append(float(rows.get(day) or 0))
        day += timedelta(days=1)
    return labels, data


def _export_branch_report(kind, rows, status_breakdown, total_orders, total_revenue, average_order, date_from, date_to):
    from django.http import HttpResponse
    period = '%s to %s' % (date_from or 'start', date_to or timezone.localdate())
    name = 'branch_report_%s' % timezone.localdate().isoformat()
    if kind == 'excel':
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Branches'
        ws.append(['Branch report', period])
        ws.append([])
        ws.append(['Branch', 'Orders', 'Revenue', 'Share %'])
        for r in rows:
            ws.append([r['restaurant'].name, r['orders'], float(r['revenue'] or 0), round(float(r['percentage'] or 0), 1)])
        ws.append([])
        ws.append(['Total orders', total_orders])
        ws.append(['Total revenue', float(total_revenue or 0)])
        ws.append(['Average order', round(float(average_order or 0), 2)])
        ws.append([])
        ws.append(['Status', 'Orders'])
        for s in status_breakdown:
            ws.append([s['status'], s['count']])
        resp = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="%s.xlsx"' % name
        wb.save(resp)
        return resp
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    st = getSampleStyleSheet()
    data = [['Branch', 'Orders', 'Revenue', 'Share %']]
    for r in rows:
        data.append([r['restaurant'].name, str(r['orders']), '{:,.2f}'.format(float(r['revenue'] or 0)),
                     '{:.1f}'.format(float(r['percentage'] or 0))])
    data.append(['Total', str(total_orders), '{:,.2f}'.format(float(total_revenue or 0)), '100.0' if total_revenue else '0.0'])
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
                               ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
                               ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                               ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold')]))
    doc.build([Paragraph('Branch report', st['Title']), Paragraph(period, st['Normal']), Spacer(1, 12), table,
               Spacer(1, 12), Paragraph('Average order: {:,.2f}'.format(float(average_order or 0)), st['Normal'])])
    resp = HttpResponse(buf.getvalue(), content_type='application/pdf')
    resp['Content-Disposition'] = 'attachment; filename="%s.pdf"' % name
    return resp


@login_required
def branch_chart_data(request, restaurant_id):
    """Branch chart: one branch's daily sales for the chosen period (default the last 30 days)."""
    if not request.user.is_main_owner() or not request.user.can_access_branch_features():
        return JsonResponse({'success': False, 'message': 'Access denied'}, status=403)
    restaurant = Restaurant.objects.filter(main_owner=request.user, pk=restaurant_id).select_related('branch_owner').first()
    if restaurant is None:
        return JsonResponse({'success': False, 'message': 'Branch not found'}, status=404)
    date_from, date_to = _parse_day(request.GET.get('date_from')), _parse_day(request.GET.get('date_to'))
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    sold = (Order.objects.filter(id__in=Order.objects.filter(restaurant_orders_q(restaurant)).values('id'))
            .exclude(status__in=NON_REVENUE_STATUSES).exclude(payment_status='staff_meal'))
    labels, data = _daily_revenue(sold, date_from, date_to)
    return JsonResponse({'success': True, 'branch': restaurant.name, 'labels': labels, 'revenue': data})


@login_required
def consolidated_reports(request):
    """Main owners with branches get the all-branches report; everyone else the normal reports page."""
    if request.user.is_main_owner() and request.user.can_access_branch_features():
        return redirect('admin_panel:branch_reports')
    return redirect('reports:dashboard')


@login_required
def view_all_orders(request):
    """View all orders from all branches (read-only for main owners): filters, totals, Excel export."""
    if not request.user.is_main_owner():
        messages.error(request, 'Only main owners can access this page.')
        return redirect('admin_panel:admin_dashboard')

    # Check PRO plan access for branch features
    if not request.user.can_access_branch_features():
        messages.error(request, 'All branch orders view requires a PRO subscription. Please upgrade your plan.')
        return redirect('admin_panel:admin_dashboard')

    restaurants = Restaurant.objects.filter(main_owner=request.user).select_related('branch_owner').order_by('name')

    # Branch filter (the page sends "branch"; older links sent "restaurant")
    selected_branch = request.GET.get('branch') or request.GET.get('restaurant') or ''
    scope = list(restaurants)
    if selected_branch and selected_branch != 'all':
        scope = [r for r in scope if str(r.pk) == str(selected_branch)] or scope
    query = Q()
    for restaurant in scope:
        query |= restaurant_orders_q(restaurant)

    if not query:
        orders = Order.objects.none()
    else:
        from django.db.models import Prefetch as _Prefetch
        from orders.models import OrderItem as _OrderItem
        # id subquery: the OR-joins can repeat a row
        orders = Order.objects.filter(id__in=Order.objects.filter(query).values('id')).select_related(
            'table_info__restaurant', 'table_info__owner', 'ordered_by',
        ).prefetch_related(
            _Prefetch('order_items', queryset=_OrderItem.objects.select_related('product')),
        )

    # Filters: status, dates, search
    status_filter = request.GET.get('status') or ''
    if status_filter:
        orders = orders.filter(status=status_filter)
    date_from = _parse_day(request.GET.get('date_from'))
    date_to = _parse_day(request.GET.get('date_to'))
    if date_from:
        orders = orders.filter(created_at__gte=_day_start(date_from))
    if date_to:
        orders = orders.filter(created_at__lt=_day_start(date_to + timedelta(days=1)))
    search = (request.GET.get('search') or '').strip()[:100]
    if search:
        orders = orders.filter(
            Q(order_number__icontains=search) | Q(table_info__tbl_no__icontains=search) |
            Q(ordered_by__username__icontains=search) | Q(ordered_by__first_name__icontains=search) |
            Q(ordered_by__last_name__icontains=search))

    # Totals for the cards (sales only, like every report)
    sold = orders.exclude(status__in=NON_REVENUE_STATUSES).exclude(payment_status='staff_meal')
    total_orders = orders.count()
    total_revenue = sold.aggregate(t=Sum('total_amount'))['t'] or 0
    sold_count = sold.count()
    average_order_value = (total_revenue / sold_count) if sold_count else 0
    pending_orders = orders.filter(status='pending').count()
    cancelled_orders = orders.filter(status='cancelled').count()

    sort_by = request.GET.get('sort_by') or '-created_at'
    order_field = {'-created_at': '-created_at', 'created_at': 'created_at',
                   '-total': '-total_amount', 'total': 'total_amount'}.get(sort_by, '-created_at')
    orders = orders.order_by(order_field, '-id')

    if request.GET.get('export') == 'excel':
        return _export_orders_excel(orders[:5000])

    per_page = request.GET.get('per_page') or '25'
    if per_page not in ('25', '50', '100'):
        per_page = '25'
    paginator = Paginator(orders, int(per_page))
    page_obj = paginator.get_page(request.GET.get('page'))

    context = {
        'orders': page_obj,
        'restaurants': restaurants,
        'branches': restaurants,
        'selected_branch': str(selected_branch),
        'order_statuses': Order.STATUS_CHOICES,
        'status': status_filter,
        'current_status': status_filter,
        'current_restaurant': selected_branch,
        'date_from': date_from,
        'date_to': date_to,
        'search': search,
        'per_page': per_page,
        'sort_by': sort_by,
        'total_orders': total_orders,
        'total_revenue': total_revenue,
        'average_order_value': average_order_value,
        'pending_orders': pending_orders,
        'cancelled_orders': cancelled_orders,
    }
    return render(request, 'admin_panel/view_all_orders.html', context)


def _parse_day(value):
    """'YYYY-MM-DD' -> date, anything else -> None."""
    from datetime import date as _date
    try:
        day = _date.fromisoformat((value or '').strip()[:10]) if value else None
    except (ValueError, TypeError):
        return None
    # a hand-typed year 0001 / 9999 overflowed the time-zone maths (500): ignore it
    return day if day is None or 2000 <= day.year <= 2100 else None


def _day_start(day):
    from datetime import datetime as _dt, time as _t
    return timezone.make_aware(_dt.combine(day, _t.min))


def _export_orders_excel(orders):
    import openpyxl
    from django.http import HttpResponse
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Orders'
    ws.append(['Order', 'Date', 'Branch', 'Table', 'Taken by', 'Status', 'Payment', 'Total'])
    for o in orders:
        t = o.table_info
        branch = (t.restaurant.name if t and t.restaurant_id else '') if t else ''
        by = o.ordered_by.get_full_name() or o.ordered_by.username if o.ordered_by_id else ''
        ws.append([o.order_number, timezone.localtime(o.created_at).strftime('%Y-%m-%d %H:%M'), branch,
                   t.tbl_no if t else o.get_order_type_display(), by, o.get_status_display(),
                   o.get_payment_status_display(), float(o.total_amount or 0)])
    resp = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = 'attachment; filename="all_branch_orders_%s.xlsx"' % timezone.localdate().isoformat()
    wb.save(resp)
    return resp


def _main_owner_order_or_none(user, order_id):
    """An order of one of this main owner's restaurants, or None."""
    query = Q()
    for restaurant in Restaurant.objects.filter(main_owner=user).select_related('branch_owner'):
        query |= restaurant_orders_q(restaurant)
    if not query:
        return None
    try:
        return Order.objects.filter(query).filter(id=int(order_id)).select_related(
            'table_info', 'ordered_by', 'confirmed_by').first()
    except (TypeError, ValueError):
        return None


@login_required
def order_timeline(request, order_id):
    """Track Order: when the order was placed, confirmed, prepared, ready and served, and its payments."""
    if not request.user.is_main_owner() or not request.user.can_access_branch_features():
        return JsonResponse({'success': False, 'message': 'Access denied'}, status=403)
    order = _main_owner_order_or_none(request.user, order_id)
    if order is None:
        return JsonResponse({'success': False, 'message': 'This order no longer exists (it may have been deleted). Please refresh the page.'}, status=404)
    fmt = lambda d: timezone.localtime(d).strftime('%d %b %Y, %H:%M') if d else None
    who = lambda u: (u.get_full_name() or u.username) if u else ''
    steps = [
        {'key': 'placed', 'at': fmt(order.created_at), 'by': who(order.ordered_by)},
        {'key': 'confirmed', 'at': fmt(order.confirmed_at), 'by': who(order.confirmed_by)},
        {'key': 'preparing', 'at': fmt(order.preparing_at), 'by': ''},
        {'key': 'ready', 'at': fmt(order.ready_at), 'by': ''},
        {'key': 'served', 'at': fmt(order.served_at), 'by': ''},
    ]
    payments = [{'amount': str(p.amount), 'method': p.get_payment_method_display(), 'at': fmt(p.created_at),
                 'by': who(p.processed_by), 'voided': p.is_voided}
                for p in order.payments.select_related('processed_by').order_by('created_at')]
    return JsonResponse({
        'success': True, 'order_number': order.order_number, 'status': order.status,
        'status_display': order.get_status_display(), 'payment_status': order.get_payment_status_display(),
        'total': str(order.total_amount), 'table': order.table_info.tbl_no if order.table_info else '',
        'steps': steps, 'payments': payments,
    })


@login_required
def branch_detail(request, restaurant_id):
    """Detailed view of a specific branch (read-only for main owners)"""
    if not request.user.is_main_owner():
        messages.error(request, 'Only main owners can access this page.')
        return redirect('admin_panel:admin_dashboard')
    
    # Check PRO plan access for branch features
    if not request.user.can_access_branch_features():
        messages.error(request, 'Branch details require a PRO subscription. Please upgrade your plan.')
        return redirect('admin_panel:admin_dashboard')
    
    restaurant = get_object_or_404(Restaurant, id=restaurant_id, main_owner=request.user)
    
    # Branch statistics — this restaurant's own orders; revenue counts sales only
    orders = Order.objects.filter(restaurant_orders_q(restaurant))
    sold = orders.exclude(status__in=NON_REVENUE_STATUSES).exclude(payment_status='staff_meal')

    total_orders = sold.count()
    total_revenue = sold.aggregate(total=Sum('total_amount'))['total'] or 0
    
    # Today's stats
    from django.utils.timezone import localtime
    today = localtime(timezone.now()).date()
    today_orders = sold.filter(created_at__date=today)
    _today = today_orders.aggregate(total=Sum('total_amount'), count=Count('id'))
    today_revenue = _today['total'] or 0
    today_order_count = _today['count'] or 0
    
    # This week's stats
    week_start = timezone.now() - timedelta(days=7)
    _week = sold.filter(created_at__gte=week_start).aggregate(total=Sum('total_amount'), count=Count('id'))
    week_orders = _week['count'] or 0
    week_revenue = _week['total'] or 0
    
    # Staff information
    staff = User.objects.filter(owner=restaurant.branch_owner)
    
    # Tables
    _tables_q, _products_q = restaurant_tables_products_q(restaurant)
    tables = TableInfo.objects.filter(_tables_q)
    
    # Products
    products = Product.objects.filter(_products_q)
    
    # Recent orders
    _rs, _re = _today_range_local()                      # "recent orders": today only
    recent_orders = orders.filter(created_at__gte=_rs, created_at__lt=_re).prefetch_related('order_items').order_by('-created_at')[:10]
    
    context = {
        'restaurant': restaurant,
        'branch': restaurant,          # template uses {{ branch.* }} alias
        'total_orders': total_orders,
        'total_revenue': total_revenue,
        'today_revenue': today_revenue,
        'today_orders': today_order_count,
        'week_orders': week_orders,
        'week_revenue': week_revenue,
        'staff': staff,
        'staff_count': staff.count(),
        'tables': tables,
        'tables_count': tables.count(),
        'products_count': products.count(),
        'recent_orders': recent_orders,
    }
    
    return render(request, 'admin_panel/branch_detail.html', context)


def _today_range_local():
    """[start, end) of today, local time: "recent orders" lists show today's orders only."""
    from datetime import datetime as _dt, time as _t, timedelta as _td
    from django.utils import timezone as _tz
    day = _tz.localtime(_tz.now()).date()
    return (_tz.make_aware(_dt.combine(day, _t.min)), _tz.make_aware(_dt.combine(day + _td(days=1), _t.min)))
