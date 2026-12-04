from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from restaurant_system.db_utils import managed_owner_ids


def _safe_csv(value):
    """Prevent CSV formula injection: prefix dangerous leading characters."""
    s = str(value) if value is not None else ''
    if s and s[0] in ('=', '+', '-', '@', '|', '%'):
        return '\t' + s
    return s
from django.contrib import messages
from django.http import JsonResponse
from django.db.models import Q, Sum, Prefetch
from django.db import transaction
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from decimal import Decimal, InvalidOperation
import json
import logging

from restaurant_system.db_utils import locked_get  # lock one row found through OR'd access filters
logger = logging.getLogger(__name__)

from accounts.models import get_owner_filter

try:
    from restaurant_system.security_decorators import rate_limit_payment
except ImportError:
    def rate_limit_payment(func):
        return func
from orders.models import Order, OrderItem
from orders.closed_bills import hide_closed  # restaurant switch: paid orders leave cashier views after X hours
from restaurant.models import TableInfo, Product
from waste_management.models import FoodWasteLog
from .models import Payment, OrderItemPayment, VoidTransaction
from orders.printing import auto_print_receipt, auto_print_bill  # Auto-print receipt and bill
from .mobile_money import NOT_PAYABLE_STATUSES  # cancelled / wasted orders: never paid, not revenue
from orders.day_summary import can_print_day_summary  # "Print Day Summary" button



def _safe_date(parse, value):
    """True when `value` is a real YYYY-MM-DD date."""
    try:
        return bool(value) and parse(value) is not None
    except ValueError:
        return False

@login_required
def cashier_dashboard(request):
    """Main cashier dashboard with table filtering and order display - CASHIER ONLY"""
    if not request.user.is_cashier():
        messages.error(request, "Access denied. Cashier role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('manage_orders'):
        messages.error(request, "You don't have permission to access the cashier dashboard.")
        return redirect('accounts:profile')

    owner = get_owner_filter(request.user)
    
    # Get filters from request
    table_filter = request.GET.get('table', '')
    status_filter = request.GET.get('status', '')
    period = request.GET.get('period', 'today')
    staff_filter = request.GET.get('staff', 'all')  # Changed from customer_care_filter
    staff_role = request.GET.get('staff_role', 'all')  # New: filter by role
    
    # Base queryset for orders with period filter
    from datetime import timedelta
    from django.utils.timezone import localtime
    # Use local timezone (Africa/Nairobi) so that midnight means local midnight,
    # not UTC midnight — otherwise Monday EAT orders stored as Sunday UTC are invisible.
    local_now = localtime(timezone.now())
    today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    _oq_dash = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    if period == 'today':
        orders = Order.objects.filter(
            _oq_dash,
            created_at__gte=today_start,
            created_at__lt=today_start + timedelta(days=1)
        )
    elif period == 'weekly':
        week_start = today_start - timedelta(days=today_start.weekday())
        orders = Order.objects.filter(
            _oq_dash,
            created_at__gte=week_start
        )
    else:
        orders = Order.objects.filter(
            _oq_dash,
            created_at__gte=today_start,
            created_at__lt=today_start + timedelta(days=1)
        )
    
    # Apply staff filter (by specific user)
    if staff_filter != 'all':
        try:
            orders = orders.filter(ordered_by_id=int(staff_filter))
        except (ValueError, TypeError):
            pass
    # Apply staff role filter (by role type)
    elif staff_role == 'customer_care':
        orders = orders.filter(ordered_by__role__name='customer_care')
    elif staff_role == 'cashier':
        orders = orders.filter(ordered_by__role__name='cashier')

    # Apply filters
    if table_filter:
        orders = orders.filter(table_info__tbl_no__icontains=table_filter)
    
    if status_filter:
        orders = orders.filter(payment_status=status_filter)

    # Restaurant switch (system admin): closed bills drop out of the cashier's view after X hours
    orders = hide_closed(orders, request.user)
    
    # Prefetch related data
    orders = orders.select_related('table_info', 'ordered_by').prefetch_related(
        Prefetch('order_items', queryset=OrderItem.objects.select_related('product')),
        'payments'
    ).order_by('-created_at')
    
    # Get all tables for dropdown
    _tq_cashier = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    # EasyFix Marketplace add-on: its hidden table is not a real table
    tables = TableInfo.objects.filter(_tq_cashier, marketplace_link__isnull=True).distinct().order_by('tbl_no')
    
    # Get customer care users for filter
    from django.contrib.auth import get_user_model
    User = get_user_model()

    customer_care_users = User.objects.filter(
        role__name='customer_care', owner=owner
    ).order_by('first_name', 'username')

    # Get cashier users for filter
    cashier_users = User.objects.filter(
        role__name='cashier', owner=owner
    ).order_by('first_name', 'username')
    
    # Get products for waste recording modal (the dropdown shows category names: join them)
    waste_products = Product.objects.filter(
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    ).select_related('main_category', 'sub_category').distinct().order_by('name')
    
    # Calculate payment summaries using already-prefetched payments (avoids N+1)
    # Note: .filter().aggregate() would bypass the prefetch cache, so iterate in Python instead.
    for order in orders:
        total_paid = sum(p.amount for p in order.payments.all() if not p.is_voided) or Decimal('0.00')
        order.total_paid = total_paid
        order.balance_due = order.total_amount - total_paid
        if order.payment_status == 'staff_meal':      # never paid: nothing is owed
            order.balance_due = Decimal('0.00')
        order.is_fully_paid = order.balance_due <= Decimal('0.00')
    
    context = {
        'orders': orders,
        'tables': tables,
        'table_filter': table_filter,
        'status_filter': status_filter,
        'period': period,
        'staff_filter': staff_filter,
        'staff_role': staff_role,
        'customer_care_users': customer_care_users,
        'cashier_users': cashier_users,
        'payment_status_choices': Order.PAYMENT_STATUS_CHOICES,
        'waste_products': waste_products,
        # "Print Day Summary": only when the owner allowed it for cashiers (Roles & Permissions)
        'can_print_day_summary': can_print_day_summary(request.user),
    }
    
    return render(request, 'cashier/dashboard.html', context)


from django.utils.translation import gettext_lazy as _lazy

MY_ORDERS_PERIODS = (
    ('today', _lazy('Today')),
    ('yesterday', _lazy('Yesterday')),
    ('7d', _lazy('Last 7 days')),
    ('30d', _lazy('Last 30 days')),
    ('all', _lazy('All time')),
)
MY_ORDERS_PER_PAGE = 50


def _my_orders_range(period):
    """(start, end) aware datetimes for a my-orders period; None = open-ended.
    Local midnight, the same way the cashier dashboard computes "today"."""
    from datetime import timedelta
    today_start = timezone.localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'today':
        return today_start, today_start + timedelta(days=1)
    if period == 'yesterday':
        return today_start - timedelta(days=1), today_start
    if period == '7d':
        return today_start - timedelta(days=6), None
    if period == '30d':
        return today_start - timedelta(days=29), None
    return None, None


@login_required
def my_orders(request):
    """Cashier's own orders - orders they created"""
    if not request.user.is_cashier():
        messages.error(request, "Access denied. Cashier role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('manage_orders'):
        messages.error(request, "You don't have permission to view orders.")
        return redirect('accounts:profile')

    owner = get_owner_filter(request.user)
    
    # Get orders created by or entered by this cashier
    _oq_mo = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    # Period filter (default: today, in local time) + pagination: without them a busy
    # cashier's page loaded every order they ever took.
    period = request.GET.get('period', 'today')
    if period not in dict(MY_ORDERS_PERIODS):
        period = 'today'
    period_start, period_end = _my_orders_range(period)
    date_q = Q()
    if period_start is not None:
        date_q &= Q(created_at__gte=period_start)
    if period_end is not None:
        date_q &= Q(created_at__lt=period_end)
    if period == 'today':
        # "Today" also keeps older orders that still owe money (e.g. taken at 23:30 and
        # not paid before midnight), so an open bill never drops out of the default view.
        from reports.forecast import NOT_SOLD
        date_q |= Q(payment_status__in=['unpaid', 'partial']) & ~Q(status__in=NOT_SOLD)

    orders_qs = Order.objects.filter(
        _oq_mo,
        Q(ordered_by=request.user) | Q(entered_by=request.user),
        date_q,
    ).select_related('table_info', 'ordered_by').prefetch_related(
        Prefetch('order_items', queryset=OrderItem.objects.select_related('product')),
        'payments'
    ).order_by('-created_at')
    orders_qs = hide_closed(orders_qs, request.user)  # closed bills after X hours (restaurant switch)

    from django.core.paginator import Paginator
    paginator = Paginator(orders_qs, MY_ORDERS_PER_PAGE)
    page_obj = paginator.get_page(request.GET.get('page'))
    orders = list(page_obj.object_list)

    # Calculate payment summaries using already-prefetched payments (avoids N+1)
    for order in orders:
        total_paid = sum(p.amount for p in order.payments.all() if not p.is_voided) or Decimal('0.00')
        order.total_paid = total_paid
        order.balance_due = order.total_amount - total_paid
        if order.payment_status == 'staff_meal':      # never paid: nothing is owed
            order.balance_due = Decimal('0.00')
        order.is_fully_paid = order.balance_due <= Decimal('0.00')
    
    waste_products = Product.objects.filter(
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    ).select_related('main_category', 'sub_category').distinct().order_by('name')

    context = {
        'orders': orders,
        'page_obj': page_obj,
        'paginator': paginator,
        'period': period,
        'period_choices': MY_ORDERS_PERIODS,
        'payment_status_choices': Order.PAYMENT_STATUS_CHOICES,
        'waste_products': waste_products,
    }
    
    return render(request, 'cashier/my_orders.html', context)


@login_required
@require_http_methods(["GET", "POST"])
@rate_limit_payment
@transaction.atomic
def process_payment(request, order_id):
    """Process payment for an order - full or partial"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not request.user.has_feature('process_payments'):
        return JsonResponse({'success': False, 'message': 'Access denied'}, status=403)

    owner = get_owner_filter(request.user)
    _oq_pp = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    # Use select_for_update() on POST to prevent concurrent payment race conditions.
    # GET uses a plain queryset (no lock needed for read-only data).
    if request.method == 'POST':
        order = locked_get(Order.objects.filter(_oq_pp), id=order_id)
    else:
        order = get_object_or_404(Order.objects.filter(_oq_pp), id=order_id)

    # Customer care handles only the orders they placed (same rule as their payments page and the app)
    if request.user.is_customer_care() and order.ordered_by_id != request.user.id:
        return JsonResponse({'error': 'You can only take payments for orders you placed.'}, status=403)

    if request.method == 'GET':
        # Return order details for payment form
        # Batch query all paid quantities for this order's items in one DB round-trip
        paid_qty_map = {}
        for oip in OrderItemPayment.objects.filter(
            order_item__order=order,
            payment__is_voided=False
        ).values('order_item_id').annotate(total=Sum('quantity_paid')):
            paid_qty_map[oip['order_item_id']] = oip['total'] or 0

        order_items = []
        for item in order.order_items.select_related('product').all():
            paid_quantity = paid_qty_map.get(item.id, 0)
            
            remaining_quantity = item.quantity - paid_quantity
            
            if remaining_quantity > 0:
                order_items.append({
                    'id': item.id,
                    'product_name': item.product.name if item.product else '[deleted product]',
                    'unit_price': float(item.unit_price),
                    'total_quantity': item.quantity,
                    'paid_quantity': paid_quantity,
                    'remaining_quantity': remaining_quantity,
                    'remaining_amount': float(item.unit_price * remaining_quantity)
                })
        
        total_paid = order.payments.filter(is_voided=False).aggregate(
            total=Sum('amount'))['total'] or Decimal('0.00')
        
        return JsonResponse({
            'order_number': order.order_number,
            'table_number': order.table_info.tbl_no if order.table_info else 'N/A',
            'total_amount': float(order.total_amount),
            'total_paid': float(total_paid),
            'balance_due': float(order.total_amount - total_paid),
            'items': order_items
        })
    
    # POST - Process payment
    try:
        data = json.loads(request.body)

        # Never take money for an order that was cancelled (same rule as mobile money and loyalty)
        if order.status in NOT_PAYABLE_STATUSES:
            return JsonResponse({'error': 'This order is cancelled and cannot be paid.'}, status=400)
        if order.payment_status == 'staff_meal':
            return JsonResponse({'error': 'This is a staff meal: it is not paid.'}, status=400)

        # Better amount handling and validation
        amount_input = data.get('amount', '0')
        try:
            # Handle both string and numeric inputs
            if isinstance(amount_input, str):
                amount_input = amount_input.strip().replace(',', '')  # Remove commas
            amount = Decimal(str(amount_input))
            if not amount.is_finite():
                raise InvalidOperation
            amount = amount.quantize(Decimal('0.01'))      # money is stored to the cent
        except (ValueError, TypeError, InvalidOperation):
            return JsonResponse({'error': 'Invalid payment amount format'}, status=400)
        
        payment_method = data.get('payment_method', 'cash')
        selected_items = data.get('selected_items', [])
        from accounts.security_utils import sanitize_notes  # Payment.reference_number is max_length=50
        reference_number = (sanitize_notes(str(data.get('reference_number') or '')) or '')[:50]
        notes = sanitize_notes(str(data.get('notes') or '')) or ''
        
        # Validate amount
        if amount <= 0:
            return JsonResponse({'error': 'Payment amount must be greater than zero'}, status=400)
        
        # Check if order is already fully paid
        total_paid = order.payments.filter(is_voided=False).aggregate(
            total=Sum('amount'))['total'] or Decimal('0.00')
        
        remaining_balance = order.total_amount - total_paid
        
        if remaining_balance <= 0:
            return JsonResponse({'error': 'Order is already fully paid'}, status=400)
        
        if amount > remaining_balance:
            cur = getattr(request.user, 'currency_symbol', None) or '$'
            return JsonResponse({
                'error': f'Payment amount ({cur}{amount}) exceeds remaining balance ({cur}{remaining_balance})'
            }, status=400)

        # 'mobile' is still sent by the Customer Care payments page and stored as before
        if payment_method not in dict(Payment.PAYMENT_METHOD_CHOICES) and payment_method != 'mobile':
            return JsonResponse({'error': 'Invalid payment method'}, status=400)
        loyalty_redeem = None
        if payment_method == 'loyalty':
            from . import loyalty as loyalty_svc
            from django.core.exceptions import ValidationError as _VE
            if selected_items:
                return JsonResponse({'error': 'Loyalty points pay an amount, not selected items.'}, status=400)
            try:
                loyalty_redeem = loyalty_svc.prepare_redeem(order, amount, data.get('loyalty_code'))
            except _VE as e:
                return JsonResponse({'error': ' '.join(e.messages)}, status=400)
            amount = loyalty_redeem[3]     # exactly what the points taken are worth (rest stays due)

        # Create payment record (and take the points in the same step: both happen or neither)
        with transaction.atomic():
            payment = Payment.objects.create(
                order=order,
                amount=amount,
                payment_method=payment_method,
                processed_by=request.user,
                reference_number=reference_number,
                notes=notes
            )
            if loyalty_redeem:
                program, customer, points, _credited = loyalty_redeem
                loyalty_svc.record_redeem(program, customer, payment, points, request.user)
        
        # If specific items selected, create item payment records
        if selected_items:
            # Validate all quantities before any DB writes
            for item_data in selected_items:
                try:
                    qty = int(item_data.get('quantity', 0))
                except (ValueError, TypeError):
                    qty = 0
                if qty <= 0:
                    payment.delete()
                    return JsonResponse({'error': 'Item quantity must be positive'}, status=400)

            # Batch-load all requested order items in a single query
            item_ids = [item_data['id'] for item_data in selected_items]
            items_by_id = {
                oi.id: oi for oi in OrderItem.objects.filter(id__in=item_ids, order=order)
            }

            # Quantities already paid per item (other payments): an item can't be paid twice
            already_paid = {r['order_item_id']: r['total'] or 0 for r in OrderItemPayment.objects.filter(
                order_item__order=order, payment__is_voided=False).exclude(payment=payment)
                .values('order_item_id').annotate(total=Sum('quantity_paid'))}
            wanted = {}
            for item_data in selected_items:
                wanted[item_data['id']] = wanted.get(item_data['id'], 0) + int(item_data['quantity'])

            # Compute total and cache resolved items without writing yet
            total_item_amount = Decimal('0.00')
            item_details = []
            for item_id, quantity_paid in wanted.items():
                order_item = items_by_id.get(item_id)
                if order_item is None:
                    payment.delete()
                    return JsonResponse({'error': 'Invalid item selected'}, status=400)
                if quantity_paid > order_item.quantity - already_paid.get(order_item.id, 0):
                    payment.delete()
                    return JsonResponse({'error': 'More of an item selected than is still unpaid'}, status=400)
                item_amount = order_item.unit_price * quantity_paid
                total_item_amount += item_amount
                item_details.append((order_item, quantity_paid, item_amount))

            if total_item_amount <= 0:
                payment.delete()
                return JsonResponse({'error': 'Item quantity must be positive'}, status=400)

            if total_item_amount > remaining_balance:
                payment.delete()
                return JsonResponse({
                    'error': f'Selected items total (${total_item_amount}) exceeds remaining balance (${remaining_balance})'
                }, status=400)

            for order_item, quantity_paid, item_amount in item_details:
                OrderItemPayment.objects.create(
                    payment=payment,
                    order_item=order_item,
                    quantity_paid=quantity_paid,
                    amount_paid=item_amount
                )

            # Update payment amount to match selected items
            payment.amount = total_item_amount
            payment.save()
        
        # Update order payment status
        total_paid = order.payments.filter(is_voided=False).aggregate(
            total=Sum('amount'))['total'] or Decimal('0.00')
        
        if total_paid >= order.total_amount:
            order.payment_status = 'paid'
            # Release the table when order is fully paid
            order.release_table()
        elif total_paid > 0:
            order.payment_status = 'partial'
        else:
            order.payment_status = 'unpaid'

        order.save(update_fields=['payment_status'])
        
        # Log payment event for audit trail
        try:
            from accounts.security_utils import log_security_event, get_client_ip
            log_security_event(
                event_type='payment_processed',
                user=request.user,
                description=f"Payment of ${amount} for Order #{order.order_number}",
                ip_address=get_client_ip(request),
                extra_data={
                    'order_id': order.id,
                    'order_number': order.order_number,
                    'amount': str(amount),
                    'payment_method': payment_method,
                    'payment_status': order.payment_status,
                    'payment_id': str(payment.id),
                }
            )
        except Exception as audit_error:
            logger.warning(f"Failed to log payment audit: {audit_error}")
        
        # ✨ AUTO-PRINT RECEIPT (NO BROWSER DIALOG!)
        # "print_receipt": false only comes from the owner/manager Payments page when its
        # "Print receipt" box is not ticked. Not sent (cashier, customer care) = print as always.
        want_receipt = data.get('print_receipt', True) is not False
        receipt_printed = False
        if want_receipt:
            try:
                print_result = auto_print_receipt(payment)
                receipt_printed = print_result.get('receipt_printed', False)
                if receipt_printed:
                    logger.info(f"Auto-printed receipt for Payment #{payment.id}")
                else:
                    logger.warning(f"Receipt auto-print returned False for Payment #{payment.id}")
            except Exception as e:
                # Print error doesn't stop payment processing
                logger.warning(f"Receipt auto-print failed: {str(e)}", exc_info=True)
        
        return JsonResponse({
            'success': True,
            'message': f'Payment of ${payment.amount} processed successfully',
            'payment_id': payment.id,
            'new_balance': float(order.total_amount - total_paid),
            'receipt_printed': receipt_printed
        })
        
    except Exception as e:
        logger.error(f'Error processing payment for order {order_id}: {str(e)}', exc_info=True)
        # The client is told it failed, so nothing from this attempt may be kept (a retry
        # would otherwise record the payment, or spend loyalty points, twice).
        transaction.set_rollback(True)
        return JsonResponse({'error': 'Error processing payment. Please try again.'}, status=400)


BULK_PAY_MAX = 100
BULK_PAY_METHODS = ('cash', 'card', 'mobile', 'digital')


@login_required
@require_http_methods(["POST"])
@rate_limit_payment
@transaction.atomic
def process_bulk_payment(request):
    """
    Owner panel "Pay selected": pay the whole remaining balance of several orders at once.
    Each order gets its own Payment (reports, receipts and voids work as for a single
    payment). All or nothing: if any order cannot be paid, nothing is charged.
    Owners and managers only (the owner panel Payments page permissions).
    """
    user = request.user
    if not (user.is_owner() or user.is_main_owner() or user.is_branch_owner() or user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not (user.has_feature('process_payments') and user.has_feature('owner_payments')):
        return JsonResponse({'error': 'Access denied'}, status=403)
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'error': 'Invalid request'}, status=400)
    raw_ids = data.get('order_ids') or []
    try:
        order_ids = sorted({int(i) for i in raw_ids})      # sorted: rows are always locked in the same order
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid order list'}, status=400)
    if not order_ids:
        return JsonResponse({'error': 'Select at least one order.'}, status=400)
    if len(order_ids) > BULK_PAY_MAX:
        return JsonResponse({'error': f'Select at most {BULK_PAY_MAX} orders at a time.'}, status=400)
    payment_method = data.get('payment_method')
    if payment_method not in BULK_PAY_METHODS:
        return JsonResponse({'error': 'Choose how the customer paid (Cash, Card or Mobile).'}, status=400)
    from accounts.security_utils import sanitize_notes
    notes = sanitize_notes(str(data.get('notes') or '')) or ''

    owner = get_owner_filter(user)
    scope = Order.objects.filter(
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    # 1. Lock and check every order before any money is recorded
    plan = []
    for oid in order_ids:
        try:
            order = locked_get(scope, id=oid)
        except Exception:
            return JsonResponse({'error': 'One of the selected orders was not found. Refresh the page and try again.'}, status=400)
        if order.status in NOT_PAYABLE_STATUSES:
            return JsonResponse({'error': f'Order {order.order_number} is cancelled and cannot be paid. Nothing was charged.'}, status=400)
        if order.payment_status == 'staff_meal':
            return JsonResponse({'error': f'Order {order.order_number} is a staff meal: it is not paid. Nothing was charged.'}, status=400)
        paid = order.payments.filter(is_voided=False).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        remaining = (order.total_amount - paid).quantize(Decimal('0.01'))
        if remaining <= 0:
            return JsonResponse({'error': f'Order {order.order_number} is already paid. Refresh the page; nothing was charged.'}, status=400)
        plan.append((order, remaining))

    # 2. Record one payment per order (its whole remaining balance)
    payments, total = [], Decimal('0.00')
    for order, remaining in plan:
        payment = Payment.objects.create(order=order, amount=remaining, payment_method=payment_method,
                                         processed_by=user, notes=notes)
        order.payment_status = 'paid'
        order.save(update_fields=['payment_status'])
        order.release_table()
        payments.append(payment)
        total += remaining
        try:
            from accounts.security_utils import log_security_event, get_client_ip
            log_security_event(
                event_type='payment_processed', user=user,
                description=f"Bulk payment of {remaining} for Order #{order.order_number}",
                ip_address=get_client_ip(request),
                extra_data={'order_id': order.id, 'order_number': order.order_number, 'amount': str(remaining),
                            'payment_method': payment_method, 'payment_status': 'paid',
                            'payment_id': str(payment.id), 'bulk': True})
        except Exception as audit_error:
            logger.warning(f"Failed to log bulk payment audit: {audit_error}")

    # 3. Receipts only when ticked, after the payments are saved (a printer problem never undoes them)
    if data.get('print_receipt') is True:
        def _print_all(ids=[p.id for p in payments]):
            for p in Payment.objects.filter(id__in=ids).select_related('order'):
                try:
                    auto_print_receipt(p)
                except Exception as e:
                    logger.warning(f"Bulk receipt print failed for Payment #{p.id}: {e}")
        transaction.on_commit(_print_all)

    return JsonResponse({'success': True, 'paid_count': len(payments), 'total': float(total),
                         'payment_ids': [p.id for p in payments]})


@login_required
@require_http_methods(["POST"])
@rate_limit_payment
@transaction.atomic
def void_payment(request, payment_id):
    """Void a payment transaction"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not request.user.has_feature('void_payments'):
        return JsonResponse({'success': False, 'message': 'Access denied'}, status=403)

    owner = get_owner_filter(request.user)
    _pq_vp = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    # select_for_update prevents concurrent void of the same payment
    payment = locked_get(Payment.objects.filter(_pq_vp), id=payment_id)
    
    if payment.is_voided:
        return JsonResponse({'error': 'Payment already voided'}, status=400)
    
    try:
        data = json.loads(request.body)
        void_reason = data.get('reason', '')
        refund_method = data.get('refund_method', payment.payment_method)
        if payment.payment_method == 'loyalty':
            refund_method = 'loyalty'   # the points go back to the customer; never hand out money for them
        elif refund_method not in dict(Payment.PAYMENT_METHOD_CHOICES) and refund_method != 'mobile':
            refund_method = payment.payment_method
        
        # Create void transaction record
        void_transaction = VoidTransaction.objects.create(
            original_payment=payment,
            voided_by=request.user,
            void_reason=void_reason,
            refund_amount=payment.amount,
            refund_method=refund_method
        )
        
        # Mark payment as voided
        payment.is_voided = True
        payment.voided_by = request.user
        payment.void_reason = void_reason
        payment.voided_at = timezone.now()
        payment.save(update_fields=['is_voided', 'voided_by', 'voided_at', 'void_reason'])
        
        # Update order payment status — lock the order row to prevent concurrent payment/void races
        order = Order.objects.select_for_update(of=('self',)).get(pk=payment.order_id)
        total_paid = order.payments.filter(is_voided=False).aggregate(
            total=Sum('amount'))['total'] or Decimal('0.00')
        
        if total_paid >= order.total_amount:
            order.payment_status = 'paid'
            # Release the table when order is fully paid
            order.release_table()
        elif total_paid > 0:
            order.payment_status = 'partial'
            # Re-occupy table if payment becomes partial after void
            order.occupy_table()
        else:
            order.payment_status = 'unpaid'
            # Re-occupy table if payment becomes unpaid after void
            order.occupy_table()

        order.save(update_fields=['payment_status'])

        # Log void event for audit trail
        try:
            from accounts.security_utils import log_security_event, get_client_ip
            log_security_event(
                event_type='payment_voided',
                user=request.user,
                description=f"Payment #{payment.id} voided for Order #{order.order_number}. Reason: {void_reason[:100] if void_reason else 'Not specified'}",
                ip_address=get_client_ip(request),
                extra_data={
                    'order_id': order.id,
                    'order_number': order.order_number,
                    'voided_amount': str(payment.amount),
                    'void_reason': void_reason,
                    'refund_method': refund_method,
                    'payment_id': str(payment.id),
                }
            )
        except Exception as audit_error:
            logger.warning(f"Failed to log void audit: {audit_error}")
        
        return JsonResponse({
            'success': True,
            'message': ('Payment voided. The loyalty points were returned to the customer (no money to refund).'
                        if payment.payment_method == 'loyalty'
                        else f'Payment voided successfully. Refund: ${payment.amount}'),
            'void_id': void_transaction.id
        })
        
    except Exception as e:
        logger.error(f'Error voiding payment: {str(e)}')
        return JsonResponse({'error': 'Error voiding payment. Please try again.'}, status=400)


@login_required
@require_http_methods(["POST"])
@transaction.atomic
def transfer_table(request, order_id):
    """Transfer an active order to a different table"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or
            request.user.is_owner() or request.user.is_main_owner() or
            request.user.is_branch_owner() or request.user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not request.user.has_feature('transfer_orders'):
        return JsonResponse({'success': False, 'error': 'Access denied'}, status=403)

    owner = get_owner_filter(request.user)
    _oq_tt = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = locked_get(Order.objects.filter(_oq_tt), id=order_id)

    if order.status == 'cancelled':
        return JsonResponse({'error': 'Cannot transfer a cancelled order'}, status=400)
    if order.payment_status == 'paid':
        return JsonResponse({'error': 'Cannot transfer a fully paid order'}, status=400)

    try:
        data = json.loads(request.body)
        target_table_id = data.get('target_table_id')
    except (json.JSONDecodeError, KeyError):
        return JsonResponse({'error': 'Invalid request data'}, status=400)

    if not target_table_id:
        return JsonResponse({'error': 'Please select a target table'}, status=400)

    _ttq = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    target_table = locked_get(TableInfo.objects.filter(_ttq), id=target_table_id)

    if order.table_info is None:
        return JsonResponse({'error': 'Delivery and pickup orders cannot be transferred to a table'}, status=400)

    if target_table.id == order.table_info_id:
        return JsonResponse({'error': 'Order is already on this table'}, status=400)

    old_table = order.table_info

    # Move the order to the new table
    order.table_info = target_table
    order.save(update_fields=['table_info'])

    # Release old table if no other active orders remain on it
    other_active = Order.objects.filter(
        table_info=old_table,
        status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
        payment_status__in=['unpaid', 'partial']
    ).exclude(id=order.id).exists()
    if not other_active:
        old_table.is_available = True
        old_table.save(update_fields=['is_available'])

    # Mark new table as occupied (a staff meal never holds a table)
    if order.is_table_occupying():
        target_table.is_available = False
        target_table.save(update_fields=['is_available'])

    # Transfer any pending bill requests that were tied to the old table
    from orders.models import BillRequest
    BillRequest.objects.filter(table_info=old_table, status='pending').update(table_info=target_table)

    logger.info(f'Order {order.order_number} transferred from Table {old_table.tbl_no} to Table {target_table.tbl_no} by {request.user.username}')

    return JsonResponse({
        'success': True,
        'message': f'Order {order.order_number} transferred from Table {old_table.tbl_no} to Table {target_table.tbl_no}'
    })


@login_required
@require_http_methods(["POST"])
@transaction.atomic
def cancel_order(request, order_id):
    """Cancel an unpaid order"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not request.user.has_feature('cancel_orders'):
        return JsonResponse({'success': False, 'error': 'Access denied'}, status=403)
    
    owner = get_owner_filter(request.user)
    _oq_co = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = locked_get(Order.objects.filter(_oq_co), id=order_id)

    # Check if order status allows cancellation (mirrors mobile API and kitchen staff logic)
    if order.status in ['served', 'cancelled']:
        return JsonResponse({'error': f'Cannot cancel an order with status "{order.status}"'}, status=400)
    
    # Check if order has any non-voided payments
    has_payments = order.payments.filter(is_voided=False).exists()
    if has_payments:
        return JsonResponse({'error': 'Cannot cancel order with payments. Void payments first.'}, status=400)
    
    try:
        data = json.loads(request.body)
        cancel_reason = data.get('reason', '')
        
        # Put back what the lines took — only while the food is still in the kitchen. Served /
        # out for delivery / delivered food is gone (same rule as the app and kitchen cancel).
        from orders.stock import give_back_order
        give_back_order(order)                 # call before the status changes
        order.status = 'cancelled'
        if order.payment_status != 'staff_meal':      # a cancelled staff meal stays a staff meal
            order.payment_status = 'unpaid'
        order.reason_if_cancelled = cancel_reason
        # Release the table when order is cancelled
        order.release_table()
        order.save(update_fields=['status', 'payment_status', 'reason_if_cancelled'])

        return JsonResponse({
            'success': True,
            'message': f'Order {order.order_number} cancelled successfully'
        })
        
    except Exception as e:
        logger.error(f'Error cancelling order: {str(e)}')
        return JsonResponse({'error': 'Error cancelling order. Please try again.'}, status=400)


@login_required
def payment_history(request, order_id):
    """Get payment history for an order"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not request.user.has_feature('view_receipts'):
        return JsonResponse({'error': 'Access denied'}, status=403)
    
    owner = get_owner_filter(request.user)
    _oq_ph = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = get_object_or_404(Order.objects.filter(_oq_ph), id=order_id)
    
    payments = order.payments.select_related('processed_by', 'voided_by').order_by('-created_at')
    
    payment_data = []
    for payment in payments:
        payment_info = {
            'id': payment.id,
            'amount': float(payment.amount),
            'payment_method': payment.get_payment_method_display(),
            'processed_by': payment.processed_by.username,
            'created_at': payment.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'is_voided': payment.is_voided,
            'reference_number': payment.reference_number,
            'notes': payment.notes
        }
        
        if payment.is_voided:
            payment_info.update({
                'voided_by': payment.voided_by.username if payment.voided_by else '',
                'void_reason': payment.void_reason,
                'voided_at': payment.voided_at.strftime('%Y-%m-%d %H:%M:%S') if payment.voided_at else ''
            })
        
        payment_data.append(payment_info)
    
    return JsonResponse({
        'order_number': order.order_number,
        'payments': payment_data
    })


@login_required
def generate_receipt(request, payment_id):
    """Generate receipt for a specific payment"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, "Access denied. Cashier, Customer Care, or Owner role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_receipts'):
        messages.error(request, "You don't have permission to view receipts.")
        return redirect('cashier:dashboard')
    
    owner = get_owner_filter(request.user)
    _pq_gr = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    payment = get_object_or_404(
        Payment.objects.select_related('order')
            .prefetch_related('order__order_items__product')
            .filter(_pq_gr)
            .filter(**({'order__ordered_by': request.user} if request.user.is_customer_care() else {})),
        id=payment_id,
    )
    order = payment.order
    
    # Calculate change and remaining balance (compute total once)
    order_total = order.get_total()
    change_amount = payment.amount - order_total if payment.payment_method == 'cash' and payment.amount > order_total else Decimal('0.00')
    total_paid = order.payments.filter(is_voided=False).aggregate(
        total=Sum('amount'))['total'] or Decimal('0.00')
    remaining_balance = max(order_total - total_paid, Decimal('0.00'))

    context = {
        'payment': payment,
        'order': order,
        'user': request.user,  # For restaurant info
        'change_amount': change_amount,
        'remaining_balance': remaining_balance,
    }
    
    return render(request, 'cashier/receipt.html', context)


@login_required
def reprint_receipt(request, payment_id):
    """Reprint an existing receipt"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, "Access denied. Cashier, Customer Care, or Owner role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_receipts'):
        messages.error(request, "You don't have permission to view receipts.")
        return redirect('cashier:dashboard')
    
    owner = get_owner_filter(request.user)
    _pq_rr = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    payment = get_object_or_404(
        Payment.objects.select_related('order')
            .prefetch_related('order__order_items__product')
            .filter(_pq_rr)
            .filter(**({'order__ordered_by': request.user} if request.user.is_customer_care() else {})),
        id=payment_id,
    )

    if payment.is_voided:
        # The money was given back: no receipt may be printed for it any more
        messages.error(request, "This payment was voided. Its receipt cannot be reprinted.")
        return redirect('cashier:dashboard')
    from orders.views import _receipt_print_page
    _rp = _receipt_print_page(request, payment)   # Reprint button: copy to the receipt printer
    if not isinstance(_rp, dict):
        return _rp


    order = payment.order
    
    # Calculate change and remaining balance (compute total once)
    order_total = order.get_total()
    change_amount = payment.amount - order_total if payment.payment_method == 'cash' and payment.amount > order_total else Decimal('0.00')
    total_paid = order.payments.filter(is_voided=False).aggregate(
        total=Sum('amount'))['total'] or Decimal('0.00')
    remaining_balance = max(order_total - total_paid, Decimal('0.00'))

    context = {
        'payment': payment,
        'order': order,
        'user': request.user,
        'is_reprint': True,
        'change_amount': change_amount,
        'remaining_balance': remaining_balance,
    }
    context.update(_rp)

    return render(request, 'cashier/receipt.html', context)


@login_required
def receipt_management(request):
    """Manage receipts - search and reprint by order number or date - CASHIER ONLY"""
    if not request.user.is_cashier():
        messages.error(request, "Access denied. Cashier role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_receipts'):
        messages.error(request, "You don't have permission to manage receipts.")
        return redirect('cashier:dashboard')

    owner = get_owner_filter(request.user)
    
    # Get search parameters
    search_query = request.GET.get('search', '')
    from django.utils.dateparse import parse_date as _parse_date
    # A malformed date in the address is ignored instead of crashing the page
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    date_from = date_from if _safe_date(_parse_date, date_from) else ''
    date_to = date_to if _safe_date(_parse_date, date_to) else ''
    
    # Base queryset for payments
    _pq_rm = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    payments = Payment.objects.filter(
        _pq_rm,
        is_voided=False
    ).select_related(
        'order', 'order__table_info', 'processed_by'
    ).order_by('-created_at')
    
    # Apply filters
    if search_query:
        payments = payments.filter(
            Q(order__order_number__icontains=search_query) |
            Q(id=search_query if search_query.isdigit() else 0)
        )
    
    if date_from:
        payments = payments.filter(created_at__date__gte=date_from)
    
    if date_to:
        payments = payments.filter(created_at__date__lte=date_to)

    # receipts of bills closed more than X hours ago drop out too (restaurant switch)
    payments = hide_closed(payments, request.user, prefix='order__')
    
    # Limit results for performance
    payments = payments[:50]
    
    # Get products for waste recording modal (the dropdown shows category names: join them)
    waste_products = Product.objects.filter(
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    ).select_related('main_category', 'sub_category').distinct().order_by('name')
    
    context = {
        'payments': payments,
        'search_query': search_query,
        'date_from': date_from,
        'date_to': date_to,
        'waste_products': waste_products,
    }
    
    return render(request, 'cashier/receipt_management.html', context)


@login_required
@require_http_methods(["POST"])
def print_bill(request, order_id):
    """Print bill for an order (before payment) - shows what customer owes"""
    if not (request.user.is_cashier() or request.user.is_customer_care() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not request.user.has_feature('view_receipts'):
        return JsonResponse({'error': 'Access denied'}, status=403)

    owner = get_owner_filter(request.user)
    _oq_pb = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = get_object_or_404(
        Order.objects.prefetch_related('order_items__product').filter(_oq_pb),
        id=order_id
    )

    # Check if order is cancelled
    if order.status == 'cancelled':
        return JsonResponse({'error': 'Cannot print bill for cancelled order'}, status=400)
    
    # Check if order is already fully paid
    total_paid = order.payments.filter(is_voided=False).aggregate(
        total=Sum('amount'))['total'] or Decimal('0.00')
    
    if order.payment_status == 'staff_meal':
        # No bill for a staff meal: print its slip (no prices) instead
        from orders.printing import print_staff_meal_slip
        if print_staff_meal_slip(order):
            return JsonResponse({'success': True, 'message': 'Staff meal slip sent to the printer.'})
        return JsonResponse({'error': 'Could not print the staff meal slip.'}, status=400)
    if total_paid >= order.total_amount:
        return JsonResponse({'error': 'Order is already fully paid. Use receipt instead.'}, status=400)
    
    try:
        # Print the bill using the receipt printer
        print_result = auto_print_bill(order, printed_by=request.user)
        bill_printed = print_result.get('bill_printed', False)
        
        if bill_printed:
            return JsonResponse({
                'success': True,
                'message': f'Bill printed successfully for Order #{order.order_number}'
            })
        else:
            errors = print_result.get('errors', ['Unknown error'])
            return JsonResponse({
                'success': False,
                'message': f'Bill print failed: {", ".join(errors)}'
            })
            
    except Exception as e:
        logger.error(f'Error printing bill: {str(e)}')
        return JsonResponse({'error': 'Error printing bill. Please try again.'}, status=400)


@login_required
def cashier_reports(request):
    """Cashier Reports - showing only orders they processed payments for"""
    if not request.user.is_cashier():
        messages.error(request, "Access denied. Cashier role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_reports'):
        messages.error(request, "You don't have permission to view reports.")
        return redirect('cashier:dashboard')
    
    from django.utils import timezone
    from django.db.models import Sum, Count, Q
    from datetime import datetime, timedelta
    from django.http import HttpResponse
    import csv
    
    owner = get_owner_filter(request.user)
    
    # Get filter parameters
    period = request.GET.get('period', 'today')
    payment_status = request.GET.get('payment_status', 'all')
    category_id = request.GET.get('category_id', 'all')
    subcategory_id = request.GET.get('subcategory_id', 'all')
    # Anything but a number means "all" (a malformed address must not crash the report)
    category_id = category_id if str(category_id).isdigit() else 'all'
    subcategory_id = subcategory_id if str(subcategory_id).isdigit() else 'all'
    station_filter = request.GET.get('station_filter', 'all')
    staff_filter = request.GET.get('staff', 'all')  # Changed from customer_care_filter
    staff_role = request.GET.get('staff_role', 'all')  # New: filter by role
    export_format = request.GET.get('export')
    
    # Base queryset - cashier sees ALL orders from their restaurant
    _oq_cr = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    orders = Order.objects.filter(_oq_cr)
    
    # Apply staff filter (by specific user)
    if staff_filter != 'all':
        try:
            orders = orders.filter(ordered_by_id=int(staff_filter))
        except (ValueError, TypeError):
            pass
    # Apply staff role filter (by role type)
    elif staff_role == 'customer_care':
        orders = orders.filter(ordered_by__role__name='customer_care')
    elif staff_role == 'cashier':
        orders = orders.filter(ordered_by__role__name='cashier')

    # Apply period filter (only today and weekly) — use local EAT date so midnight-to-3am orders aren't lost
    from django.utils.timezone import localtime
    today = localtime(timezone.now()).date()
    if period == 'today':
        orders = orders.filter(created_at__date=today)
    elif period == 'weekly':
        week_start = today - timedelta(days=today.weekday())
        orders = orders.filter(created_at__date__gte=week_start)
    
    # Apply payment status filter
    if payment_status != 'all':
        orders = orders.filter(payment_status=payment_status)

    # EasyFix Marketplace add-on: Sales channel filter (All / In-store / EasyFix Marketplace)
    from marketplace_link.reporting import apply_sales_channel, get_channel
    sales_channel = get_channel(request)
    orders = apply_sales_channel(orders, sales_channel)
    
    # Apply category/subcategory/station filters using IDs approach
    order_ids = list(orders.exclude(payment_status='staff_meal').values_list('id', flat=True))  # staff meals: own report
    
    if category_id != 'all':
        filtered_items = OrderItem.objects.filter(
            order_id__in=order_ids,
            product__main_category_id=category_id
        ).values_list('order_id', flat=True).distinct()
        order_ids = list(set(order_ids) & set(filtered_items))
    
    if subcategory_id != 'all':
        filtered_items = OrderItem.objects.filter(
            order_id__in=order_ids,
            product__sub_category_id=subcategory_id
        ).values_list('order_id', flat=True).distinct()
        order_ids = list(set(order_ids) & set(filtered_items))
    
    if station_filter != 'all':
        filtered_items = OrderItem.objects.filter(
            order_id__in=order_ids,
            product__station=station_filter
        ).values_list('order_id', flat=True).distinct()
        order_ids = list(set(order_ids) & set(filtered_items))
    
    # Rebuild orders queryset with filtered IDs
    orders = Order.objects.filter(id__in=order_ids).select_related(
        'table_info', 'ordered_by'
    ).prefetch_related(
        'order_items__product__main_category',
        'order_items__product__sub_category',
        'payments__processed_by',
    ).order_by('-created_at')
    
    # Calculate statistics via DB aggregation (no Python iteration over orders)
    from django.db.models import Case, When, Value, DecimalField
    revenue_qs = Order.objects.filter(id__in=order_ids).exclude(status__in=NOT_PAYABLE_STATUSES).exclude(payment_status='staff_meal')  # no cancelled / wasted orders, no staff meals
    agg = revenue_qs.aggregate(
        total_revenue=Sum('total_amount'),
        total_orders_count=Count('id'),
    )
    total_revenue = agg['total_revenue'] or Decimal('0.00')
    total_orders = agg['total_orders_count'] or 0

    # Use actual Payment records for paid/partial orders to keep paid+unpaid=total consistently
    paid_amount = Payment.objects.filter(
        order_id__in=order_ids,
        is_voided=False,
        order__payment_status__in=['paid', 'partial'],
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    unpaid_amount = total_revenue - paid_amount

    # The same payments as "Paid Amount", split by method (their totals add up to it)
    _method_names = dict(Payment.PAYMENT_METHOD_CHOICES)
    _method_names.setdefault('mobile', 'Mobile money')     # older Customer Care payments
    payment_method_totals = [
        {'method': r['payment_method'], 'label': _method_names.get(r['payment_method'], r['payment_method']),
         'count': r['count'], 'total': r['total'] or Decimal('0.00')}
        for r in Payment.objects.filter(
            order_id__in=order_ids, is_voided=False, order__payment_status__in=['paid', 'partial'],
        ).values('payment_method').annotate(count=Count('id'), total=Sum('amount')).order_by('-total')
    ]

    # Dishes sold: quantities (not lines) of the orders counted in the revenue (no cancelled ones)
    total_items = OrderItem.objects.filter(order__in=revenue_qs).aggregate(t=Sum('quantity'))['t'] or 0
    
    # Handle CSV export
    if export_format == 'csv':
        # Get currency symbol
        currency_symbol = request.user.get_currency_symbol()
        
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="cashier_report_{timezone.now().strftime("%Y%m%d_%H%M%S")}.csv"'
        
        writer = csv.writer(response)
        writer.writerow(['Order #', 'Date', 'Time', 'Table', 'Items', 'Categories', 'Stations', 'Ordered By', 'Paid By', 'Total Amount', 'Payment Status'])
        
        for order in orders:
            _items = list(order.order_items.all())  # read prefetch cache once
            items_list = ', '.join([f"{item.quantity}x {_safe_csv(item.product.name if item.product else '[deleted]')}" for item in _items])
            categories = ', '.join(set([_safe_csv(item.product.main_category.name) for item in _items if item.product and item.product.main_category]))
            stations = ', '.join(set([item.product.get_station_display() for item in _items if item.product]))
            
            # Get paid by information — use prefetch cache (.all() not .filter())
            paid_by_list = []
            for payment in [p for p in order.payments.all() if not p.is_voided]:
                name = payment.processed_by.get_full_name() or payment.processed_by.username
                if payment.processed_by.is_cashier():
                    paid_by_list.append(f"{name}-cs")
                elif payment.processed_by.is_customer_care():
                    paid_by_list.append(f"{name}-cc")
                else:
                    paid_by_list.append(f"{name}-staff")
            paid_by = ', '.join(paid_by_list) if paid_by_list else '-'
            
            writer.writerow([
                order.order_number,
                order.created_at.strftime('%Y-%m-%d'),
                order.created_at.strftime('%H:%M:%S'),
                order.table_info.tbl_no if order.table_info else 'N/A',
                items_list,
                categories,
                stations,
                _safe_csv(order.ordered_by.get_full_name() or order.ordered_by.username),
                paid_by,
                f'{currency_symbol}{order.total_amount:.2f}',
                order.get_payment_status_display()
            ])

        # Totals by payment method (voided payments excluded)
        writer.writerow([])
        writer.writerow(['Payment Method', 'Payments', 'Amount'])
        for m in payment_method_totals:
            writer.writerow([m['label'], m['count'], f"{currency_symbol}{m['total']:.2f}"])
        writer.writerow(['Total paid', sum(m['count'] for m in payment_method_totals), f'{currency_symbol}{paid_amount:.2f}'])

        return response
    
    # Handle PDF export
    if export_format == 'pdf':
        # Get currency symbol
        currency_symbol = request.user.get_currency_symbol()
        
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib import colors
        from reportlab.lib.units import inch
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.enums import TA_CENTER, TA_RIGHT
        from io import BytesIO
        
        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), topMargin=0.5*inch, bottomMargin=0.5*inch)
        elements = []
        styles = getSampleStyleSheet()
        
        # Title
        title_style = ParagraphStyle(
            'CustomTitle',
            parent=styles['Heading1'],
            fontSize=16,
            textColor=colors.HexColor('#2c5282'),
            spaceAfter=30,
            alignment=TA_CENTER
        )
        elements.append(Paragraph(f"Restaurant Sales Report - {owner.restaurant_name}", title_style))
        
        # Summary statistics - 2 rows
        summary_data = [
            ['Total Amount', 'Paid Amount', 'Unpaid Amount'],
            [f'{currency_symbol}{total_revenue:.2f}', f'{currency_symbol}{paid_amount:.2f}', f'{currency_symbol}{unpaid_amount:.2f}'],
            ['Total Orders', 'Items Sold', ''],
            [str(total_orders), str(total_items), '']
        ]
        # Totals by payment method, as extra rows of the summary
        if payment_method_totals:
            summary_data.append(['Payment Method', 'Payments', 'Amount'])
            for m in payment_method_totals:
                summary_data.append([m['label'], str(m['count']), f"{currency_symbol}{m['total']:.2f}"])
        summary_table = Table(summary_data, colWidths=[2.5*inch, 2.5*inch, 2.5*inch])
        summary_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2c5282')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('BACKGROUND', (0, 2), (-1, 2), colors.HexColor('#2c5282')),
            ('TEXTCOLOR', (0, 2), (-1, 2), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTNAME', (0, 2), (-1, 2), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 12),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 12),
            ('BACKGROUND', (0, 1), (-1, 1), colors.white),
            ('BACKGROUND', (0, 3), (-1, 3), colors.white),
            ('GRID', (0, 0), (-1, -1), 1, colors.black)
        ]))
        elements.append(summary_table)
        elements.append(Spacer(1, 0.3*inch))
        
        # Orders table
        table_data = [['Order #', 'Date & Time', 'Table', 'Items', 'Category', 'Station', 'Ordered By', 'Paid By', 'Total', 'Payment']]
        
        for order in orders:
            _items = list(order.order_items.all())  # read prefetch cache once
            items_str = ', '.join([f"{item.quantity}x {(item.product.name if item.product else '[deleted]')[:15]}" for item in _items[:3]])
            if len(_items) > 3:
                items_str += '...'

            categories = ', '.join(set([item.product.main_category.name[:15] for item in _items if item.product and item.product.main_category]))
            stations = ', '.join(set([item.product.get_station_display()[:10] for item in _items if item.product]))
            
            # Get paid by information — use prefetch cache (.all() not .filter())
            paid_by_list = []
            for payment in [p for p in order.payments.all() if not p.is_voided]:
                name = (payment.processed_by.get_full_name() or payment.processed_by.username)[:10]
                if payment.processed_by.is_cashier():
                    paid_by_list.append(f"{name}-cs")
                elif payment.processed_by.is_customer_care():
                    paid_by_list.append(f"{name}-cc")
                else:
                    paid_by_list.append(f"{name}-st")
            paid_by = ', '.join(paid_by_list)[:20] if paid_by_list else '-'
            
            table_data.append([
                order.order_number[:15],
                order.created_at.strftime('%Y-%m-%d %H:%M'),
                order.table_info.tbl_no if order.table_info else 'N/A',
                items_str[:30],
                categories[:20],
                stations[:15],
                (order.ordered_by.get_full_name() or order.ordered_by.username)[:15],
                paid_by,
                f'{currency_symbol}{order.total_amount:.2f}',
                order.get_payment_status_display()
            ])
        
        orders_table = Table(table_data, colWidths=[0.9*inch, 1.1*inch, 0.5*inch, 1.5*inch, 0.9*inch, 0.8*inch, 0.9*inch, 0.9*inch, 0.7*inch, 0.7*inch])
        orders_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2c5282')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('BACKGROUND', (0, 1), (-1, -1), colors.white),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(orders_table)
        
        doc.build(elements)
        pdf = buffer.getvalue()
        buffer.close()
        
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="cashier_report_{timezone.now().strftime("%Y%m%d_%H%M%S")}.pdf"'
        response.write(pdf)
        return response
    
    # Get categories and subcategories for filters
    from restaurant.models import MainCategory, SubCategory
    from django.contrib.auth import get_user_model
    User = get_user_model()
    
    _cq_cashier = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    categories = MainCategory.objects.filter(_cq_cashier).distinct().order_by('name')
    subcategories = SubCategory.objects.filter(
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    ).distinct().order_by('name')
    
    # Get customer care users for filter
    customer_care_users = User.objects.filter(
        role__name='customer_care', owner=owner
    ).order_by('first_name', 'username')

    # Get cashier users for filter
    cashier_users = User.objects.filter(
        role__name='cashier', owner=owner
    ).order_by('first_name', 'username')
    
    # Station choices
    station_choices = [
        ('kitchen', 'Kitchen'),
        ('bar', 'Bar'),
        ('buffet', 'Buffet'),
        ('service', 'Service')
    ]
    
    waste_products = Product.objects.filter(
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    ).select_related('main_category', 'sub_category').distinct().order_by('name')

    context = {
        'not_payable_statuses': NOT_PAYABLE_STATUSES,  # list shows Cancelled instead of Unpaid
        'orders': orders,
        'total_revenue': total_revenue,
        'paid_amount': paid_amount,
        'unpaid_amount': unpaid_amount,
        'payment_method_totals': payment_method_totals,
        'total_orders': total_orders,
        'total_items': total_items,
        'categories': categories,
        'subcategories': subcategories,
        'station_choices': station_choices,
        'customer_care_users': customer_care_users,
        'cashier_users': cashier_users,
        'waste_products': waste_products,
        'filters': {
            'period': period,
            'payment_status': payment_status,
            'category_id': category_id,
            'subcategory_id': subcategory_id,
            'station_filter': station_filter,
            'staff': staff_filter,
            'staff_role': staff_role,
            'sales_channel': sales_channel,
        }
    }
    
    return render(request, 'cashier/reports.html', context)