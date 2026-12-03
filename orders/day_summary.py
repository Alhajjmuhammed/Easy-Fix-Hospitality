"""
Day summary: every order of one day for a restaurant, with the total, what was paid and what
is still unpaid. Cashiers and customer care print it only when the owner has switched on
"Print Day Summary" for their role (Roles & Permissions); owners always can, managers by
default. The same numbers are used for the app's Bluetooth print and the Print Client slip.

Rules (same as the reports):
- sales = orders of the day that were not cancelled / not sold and are not staff meals;
- paid  = money received for those orders (voided payments do not count);
- unpaid = what is still owed on them;
- cancelled orders and staff meals are counted on their own lines, never in the money.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

FEATURE = 'print_day_summary'
ALLOWED_ROLES = ('owner', 'main_owner', 'branch_owner', 'manager', 'cashier', 'customer_care')
METHOD_LABELS = {'cash': 'Cash', 'card': 'Card', 'digital': 'Digital', 'mobile': 'Mobile',
                 'voucher': 'Voucher', 'loyalty': 'Loyalty', 'marketplace': 'Marketplace'}


def can_print_day_summary(user):
    if not getattr(user, 'is_authenticated', False) or not getattr(user, 'role', None):
        return False
    if user.role.name not in ALLOWED_ROLES:
        return False
    if not user.has_feature(FEATURE):
        return False
    # The summary shows the day's sales: never to anyone the reports are hidden from.
    if user.role.name in ('owner', 'main_owner', 'branch_owner', 'manager'):
        return bool(user.has_feature('view_reports'))       # owner unticked reports for managers / admin switched reports off
    try:                                                     # cashier / customer care: blocked when the system
        sub_owner = user._subscription_owner()               # admin switched reports off for the restaurant
        if sub_owner and sub_owner.subscription.disabled_features.filter(slug='view_reports').exists():
            return False
    except Exception:
        pass
    return True


def _restaurant_q(owner, prefix=''):
    from restaurant_system.db_utils import managed_owner_ids
    p = prefix
    return (
        Q(**{f'{p}table_info__owner': owner}) |
        Q(**{f'{p}table_info__restaurant__main_owner': owner}) |
        Q(**{f'{p}table_info__restaurant__branch_owner': owner}) |
        Q(**{f'{p}order_type__in': ['delivery', 'pickup'], f'{p}ordered_by__owner': owner}) |
        Q(**{f'{p}order_type__in': ['delivery', 'pickup'], f'{p}restaurant_owner': owner}) |
        Q(**{f'{p}order_type__in': ['delivery', 'pickup'], f'{p}ordered_by__owner__in': managed_owner_ids(owner)}) |
        Q(**{f'{p}order_type__in': ['delivery', 'pickup'], f'{p}restaurant_owner__in': managed_owner_ids(owner)})
    )


def restaurant_name_for(owner):
    from restaurant.models_restaurant import Restaurant
    r = (Restaurant.objects.filter(branch_owner=owner, is_main_restaurant=False).first()
         or Restaurant.objects.filter(main_owner=owner, is_main_restaurant=True).first()
         or Restaurant.objects.filter(Q(main_owner=owner) | Q(branch_owner=owner)).first())
    return (r.name if r else '') or getattr(owner, 'restaurant_name', '') or 'Restaurant'


def build_day_summary(owner, day=None):
    """All the numbers for one local day (default: today)."""
    from reports.forecast import NOT_SOLD
    from .models import Order
    from .staff_meals import STAFF_MEAL

    day = day or timezone.localtime(timezone.now()).date()
    start = timezone.make_aware(datetime.combine(day, time.min))
    end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
    day_orders = (Order.objects.filter(_restaurant_q(owner), created_at__gte=start, created_at__lt=end)
                  .distinct().select_related('table_info', 'ordered_by')
                  .prefetch_related('payments').order_by('created_at'))

    rows, by_method = [], {}
    total = paid = unpaid = Decimal('0.00')
    counts = {'paid': 0, 'partial': 0, 'unpaid': 0}
    cancelled = staff_meals = 0
    staff_meal_value = Decimal('0.00')
    for o in day_orders:
        if o.payment_status == STAFF_MEAL:
            staff_meals += 1
            staff_meal_value += o.total_amount
            continue
        if o.status in NOT_SOLD:
            cancelled += 1
            continue
        live = [p for p in o.payments.all() if not p.is_voided]
        got = sum((p.amount for p in live), Decimal('0.00'))
        for p in live:
            by_method[p.payment_method] = by_method.get(p.payment_method, Decimal('0.00')) + p.amount
        owed = Decimal('0.00') if o.payment_status == 'paid' else max(o.total_amount - got, Decimal('0.00'))
        state = o.payment_status if o.payment_status in counts else ('paid' if owed == 0 else 'unpaid')
        counts[state] += 1
        total += o.total_amount
        paid += got
        unpaid += owed
        by = o.ordered_by
        rows.append({
            'id': o.id,
            'order_number': o.order_number,
            'time': timezone.localtime(o.created_at).strftime('%H:%M'),
            'table': (o.table_info.tbl_no if o.table_info else o.get_order_type_display()),
            'taken_by': (by.get_full_name() or by.username) if by else '',
            'total': o.total_amount,
            'paid': got,
            'balance': owed,
            'payment_status': state,
        })
    return {
        'restaurant_name': restaurant_name_for(owner),
        'date': day.isoformat(),
        'orders': rows,
        'order_count': len(rows),
        'total': total,
        'paid': paid,
        'unpaid': unpaid,
        'paid_count': counts['paid'],
        'partial_count': counts['partial'],
        'unpaid_count': counts['unpaid'],
        'by_method': [{'method': m, 'label': METHOD_LABELS.get(m, m.title()), 'amount': a}
                      for m, a in sorted(by_method.items(), key=lambda kv: -kv[1])],
        'cancelled_count': cancelled,
        'staff_meal_count': staff_meals,
        'staff_meal_value': staff_meal_value,
    }


def _money(v, sym=''):
    return f'{sym}{Decimal(v):,.2f}'


def summary_text(s, width=48, printed_by='', currency=''):
    """The slip as plain text (Print Client). The app prints the same layout over Bluetooth."""
    def pad(l, r):
        return l + ' ' * max(1, width - len(l) - len(r)) + r
    line = '-' * width
    out = [s['restaurant_name'].upper().center(width), 'DAY SUMMARY'.center(width),
           datetime.fromisoformat(s['date']).strftime('%d/%m/%Y').center(width), line]
    for r in s['orders']:
        mark = {'paid': 'PAID', 'partial': 'PART', 'unpaid': 'UNPAID'}[r['payment_status']]
        out.append(pad(f"{r['time']} #{r['order_number'][-8:]} {str(r['table'])[:10]}", mark))
        out.append(pad(f"  {r['taken_by'][:width - 22]}", _money(r['total'])))
        if r['payment_status'] == 'partial':
            out.append(pad('  still owed:', _money(r['balance'])))
    if not s['orders']:
        out.append('No orders yet today.'.center(width))
    out += [line,
            pad('Orders:', str(s['order_count'])),
            pad(f"Paid ({s['paid_count']}) / Part ({s['partial_count']}) / Unpaid ({s['unpaid_count']})", ''),
            line,
            pad('TOTAL SALES:', _money(s['total'], currency)),
            pad('PAID:', _money(s['paid'], currency)),
            pad('UNPAID:', _money(s['unpaid'], currency))]
    if s['by_method']:
        out.append(line)
        out += [pad(f"  {m['label']}:", _money(m['amount'], currency)) for m in s['by_method']]
    if s['cancelled_count'] or s['staff_meal_count']:
        out.append(line)
        if s['cancelled_count']:
            out.append(pad('Cancelled (not counted):', str(s['cancelled_count'])))
        if s['staff_meal_count']:
            out.append(pad(f"Staff meals ({s['staff_meal_count']}, not sales):", _money(s['staff_meal_value'])))
    out += [line, f"Printed: {timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')}"]
    if printed_by:
        out.append(f'By: {printed_by}')
    return '\n'.join(out) + '\n'


def queue_day_summary(owner, text, only_if_running=False):
    """Send the slip to the receipt printer through the Windows Print Client (same printer and
    queue rules as receipts: a branch with no printers uses its parent restaurant's).
    Returns (queued, print_client_running)."""
    from django.conf import settings
    from restaurant.models_restaurant import Restaurant
    from .printing import create_print_job, print_client_connected

    def clean(name):
        return name.strip() if name and name.strip() and name.strip() != 'None' else None

    r = (Restaurant.objects.filter(branch_owner=owner, is_main_restaurant=False).first()
         or Restaurant.objects.filter(main_owner=owner, is_main_restaurant=True).first())
    queue_owner, printer = owner, clean(getattr(owner, 'receipt_printer_name', None))
    if r is not None:
        printers = [getattr(r, f, None) for f in ('kitchen_printer_name', 'bar_printer_name', 'buffet_printer_name',
                                                   'service_printer_name', 'receipt_printer_name')]
        if not any(clean(p) for p in printers) and not r.is_main_restaurant and r.parent_restaurant:
            parent = r.parent_restaurant
            queue_owner, printer = (parent.main_owner or parent.branch_owner), clean(parent.receipt_printer_name)
        else:
            queue_owner, printer = (r.branch_owner or r.main_owner or owner), clean(r.receipt_printer_name)
    if not getattr(settings, 'USE_PRINT_QUEUE', False):
        return False, False
    # Website: no Print Client running -> the computer's print window instead, and no job is
    # queued (it would print by surprise later, a second copy). The app queues as before.
    if only_if_running and not print_client_connected(queue_owner):
        return False, False
    create_print_job(queue_owner, 'day_summary', text, printer_name=printer)
    return True, print_client_connected(queue_owner)
