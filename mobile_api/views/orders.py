import re
import uuid
import logging
from datetime import timedelta

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from ..prefetch import pending_bill_requests
from ..permissions import IsSubscriptionActive
from rest_framework.response import Response
from rest_framework import status
from rest_framework.throttling import SimpleRateThrottle
from django.db import transaction
from django.db.models import F, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

from orders.models import Order, OrderItem
from restaurant.models import TableInfo, Product
from cashier.models import Payment
from ..serializers import OrderSerializer, PlaceOrderSerializer
from .helpers import get_restaurant_owner, customer_restaurant_q, client_supports_delivery_fee
from accounts.security_utils import sanitize_special_instructions
from restaurant_system.db_utils import managed_owner_ids

logger = logging.getLogger(__name__)


class CustomerOrderThrottle(SimpleRateThrottle):
    """
    Per-customer limit on placing NEW orders (online POST /orders/ and offline sync push).
    Staff are never throttled here: a cashier legitimately takes hundreds of orders a day.
    The rate lives on the class so no settings change is needed.
    """
    scope = 'customer_orders'
    rate = '20/hour'

    def get_cache_key(self, request, view):
        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated or not user.is_customer():
            return None  # None = not throttled
        # pk + join time: a recycled pk (deleted account, test DB rollback) never inherits
        # another account's history.
        joined = getattr(user, 'date_joined', None)
        ident = f'{user.pk}-{int(joined.timestamp() * 1000000)}' if joined else str(user.pk)
        return self.cache_format % {'scope': self.scope, 'ident': ident}


ORDER_THROTTLED_MESSAGE = 'Too many orders placed. Please wait a while before placing another order.'


def customer_order_throttle_wait(user):
    """
    Record one new-order attempt for a customer. Returns None when allowed, else the
    number of seconds to wait. Works without a DRF request (sync push passes only the user).
    """
    from types import SimpleNamespace
    t = CustomerOrderThrottle()
    if t.allow_request(SimpleNamespace(user=user), None):
        return None
    return int(t.wait() or 0) or 1


_CLIENT_ID_UNSAFE = re.compile(r'[^A-Za-z0-9._:-]')


def safe_client_id(value):
    """
    Offline/client ids are stored inside special_instructions as "[offline:<id>]" tags.
    Keep only id characters (the app sends "<ms>-<base36>") so a crafted id can't close
    the tag early and smuggle markup into the notes. Identity for every id the app makes.
    """
    return _CLIENT_ID_UNSAFE.sub('', str(value or '').strip())[:64]


def _notify_ws(order, updated_by_user, event_type='order_status_update'):
    """
    Schedule real-time WebSocket notifications to fire AFTER the current transaction
    commits, using transaction.on_commit().

    WHY on_commit(): production_settings.py sets ATOMIC_REQUESTS=True, which wraps
    every HTTP request in a PostgreSQL transaction.  Calling async_to_sync() (used by
    channel_layer.group_send) inside an open PostgreSQL transaction corrupts the DB
    connection and causes a 500.  on_commit() defers the async call until after the
    outermost transaction commits, so it never runs inside a transaction.
    If there is no active transaction on_commit() fires the callback immediately.

    All ORM values are captured NOW (before the callback) so the closure is a pure
    data snapshot with no further DB access.
    """
    if event_type == 'new_order':
        try:
            from orders.push import notify_new_order
            notify_new_order(order)
        except Exception as e:
            logger.warning('New-order push failed for order %s: %s', order.id, e)

    # ── Capture all data now, before handing off to on_commit ────────────────
    _order_id       = order.id
    _order_number   = order.order_number
    _owner_id       = (
        order.table_info.owner_id if order.table_info
        else (order.restaurant_owner_id
              or (order.ordered_by.owner_id if order.ordered_by else None))
    )
    _table_no       = str(order.table_info.tbl_no) if order.table_info else 'N/A'
    _status         = order.status
    _status_display = order.get_status_display()
    _items_count    = len(order.order_items.all())
    _total          = str(order.total_amount)
    _customer_name  = (
        order.ordered_by.get_full_name() or order.ordered_by.username
        if order.ordered_by else 'Unknown'
    )
    _actor          = updated_by_user.get_full_name() or updated_by_user.username
    _ts             = timezone.now().isoformat()
    _event_type     = event_type

    def _send():
        try:
            channel_layer = get_channel_layer()
            if channel_layer is None:
                return

            if _event_type == 'new_order' and _owner_id is not None:
                async_to_sync(channel_layer.group_send)(
                    f'restaurant_{_owner_id}',
                    {
                        'type': 'new_order',
                        'order_id': str(_order_id),
                        'order_number': _order_number,
                        'table_number': _table_no,
                        'customer_name': _actor,
                        'items_count': _items_count,
                        'total_amount': _total,
                        'message': f'New order #{_order_number} from Table {_table_no}',
                        'timestamp': _ts,
                    }
                )
                async_to_sync(channel_layer.group_send)(
                    f'order_{_order_id}',
                    {
                        'type': 'order_status_update',
                        'order_id': str(_order_id),
                        'status': _status,
                        'status_display': _status_display,
                        'message': 'Order placed successfully!',
                        'updated_by': _actor,
                        'timestamp': _ts,
                    }
                )
            else:
                msg = f'Order {_order_number} updated to {_status_display}'
                async_to_sync(channel_layer.group_send)(
                    f'order_{_order_id}',
                    {
                        'type': 'order_status_update',
                        'order_id': str(_order_id),
                        'order_number': _order_number,
                        'status': _status,
                        'status_display': _status_display,
                        'message': msg,
                        'updated_by': _actor,
                        'timestamp': _ts,
                    }
                )
                if _owner_id is not None:
                    async_to_sync(channel_layer.group_send)(
                        f'restaurant_{_owner_id}',
                        {
                            'type': 'order_status_update',
                            'order_id': str(_order_id),
                            'order_number': _order_number,
                            'status': _status,
                            'status_display': _status_display,
                            'customer': _customer_name,
                            'message': msg,
                            'updated_by': _actor,
                            'timestamp': _ts,
                        }
                    )
        except Exception as e:
            logger.warning('WS notification failed (non-critical): %s', e)

    # Fire after the outermost transaction commits (or immediately if no transaction).
    transaction.on_commit(_send)


def _customer_order_qs(user):
    """
    Base queryset for a customer accessing their own orders.
    Customers can have null table_info (delivery/pickup) and null owner,
    so the restaurant-scoped _tq filter would silently exclude their orders.
    We bypass it entirely and filter only by ordered_by.
    """
    return (
        Order.objects
        .filter(ordered_by=user)
        .select_related('table_info', 'ordered_by', 'confirmed_by', 'entered_by')
        .prefetch_related('order_items__product', 'payments', pending_bill_requests())
    )


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def orders(request):
    if request.method == 'GET':
        return _list_orders(request)
    return _place_order(request)


def _list_orders(request):
    """List orders filtered by role."""
    user = request.user

    # Customers always see all their own orders directly — no restaurant filter needed.
    # Their orders may have null table_info (delivery/pickup) so the table-based _tq
    # would silently exclude them.
    if user.is_customer():
        qs = Order.objects.filter(ordered_by=user).select_related(
            'table_info', 'ordered_by', 'confirmed_by', 'entered_by'
        ).prefetch_related(
            'order_items__product',
            Prefetch('payments', queryset=Payment.objects.select_related('processed_by')),
            pending_bill_requests(),
        )
        qs = qs.order_by('-created_at')[:100]
        return Response({'orders': OrderSerializer(qs, many=True, context={'request': request}).data})

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    qs = Order.objects.filter(_tq).distinct().select_related(
        'table_info', 'ordered_by', 'confirmed_by', 'entered_by'
    ).prefetch_related(
        'order_items__product',
        Prefetch('payments', queryset=Payment.objects.select_related('processed_by')),
        pending_bill_requests(),
    )

    # Customer-care staff only see orders they placed themselves.
    if user.is_customer_care():
        qs = qs.filter(ordered_by=user)

    # Station staff: only orders containing items from their station.
    # Returns early so the generic period/payment/status filters do not override
    # the active-only constraint that is meaningful for kitchen/bar/buffet/service.
    _STATION_ROLES = {'kitchen', 'bar', 'buffet', 'service'}
    if user.role and user.role.name in _STATION_ROLES:
        qs = qs.filter(
            order_items__product__station=user.role.name
        ).distinct().filter(
            status__in=['pending', 'confirmed', 'preparing', 'ready']
        )
        qs = qs.order_by('-created_at')[:100]
        return Response({'orders': OrderSerializer(qs, many=True, context={'request': request}).data})

    # my_orders=true  → show only orders placed or entered by the requesting user (cashier "My Orders")
    if request.GET.get('my_orders') == 'true':
        qs = qs.filter(Q(ordered_by=user) | Q(entered_by=user))

    # Period filter: today | week — use local EAT date so midnight-to-3am orders aren't lost
    from django.utils.timezone import localtime
    period = request.GET.get('period', '')
    if period == 'today':
        today = localtime(timezone.now()).date()
        qs = qs.filter(created_at__date=today)
    elif period == 'week':
        today = localtime(timezone.now()).date()
        week_start = today - timedelta(days=today.weekday())
        qs = qs.filter(created_at__date__gte=week_start)

    VALID_PAYMENT_STATUSES = {'unpaid', 'partial', 'paid'}
    VALID_ORDER_STATUSES = {
        'pending', 'confirmed', 'preparing', 'ready', 'served',
        'cancelled', 'out_for_delivery', 'delivered',
        'customer_refused', 'kitchen_error', 'quality_issue', 'wasted'
    }

    # Payment status filter — supports comma-separated values (e.g. "unpaid,partial")
    payment_status = request.GET.get('payment_status', '')
    if payment_status:
        statuses = [s.strip() for s in payment_status.split(',') if s.strip()]
        invalid = [s for s in statuses if s not in VALID_PAYMENT_STATUSES]
        if invalid:
            return Response({'error': f'Invalid payment_status: {", ".join(invalid)}'}, status=400)
        if statuses:
            qs = qs.filter(payment_status__in=statuses)

    # Order status filter — supports comma-separated values (e.g. "pending,confirmed,preparing,ready")
    order_status = request.GET.get('status', '')
    if order_status:
        statuses = [s.strip() for s in order_status.split(',') if s.strip()]
        invalid = [s for s in statuses if s not in VALID_ORDER_STATUSES]
        if invalid:
            return Response({'error': f'Invalid status: {", ".join(invalid)}'}, status=400)
        if statuses:
            qs = qs.filter(status__in=statuses)

    # with_counts=1 (customer care home): the day's figures over ALL matching orders, counted
    # before closed bills are hidden and before the 100-row limit, the same way the website does
    counts = None
    if request.GET.get('with_counts') == '1':
        from django.db.models import Count
        counts = Order.objects.filter(pk__in=qs.values('pk')).aggregate(
            total=Count('id'),
            pending=Count('id', filter=Q(status__in=['pending', 'confirmed'])),
            completed=Count('id', filter=Q(status__in=['served', 'delivered'])),
            cancelled=Count('id', filter=Q(status='cancelled')),
        )

    from orders.closed_bills import hide_closed
    qs = hide_closed(qs, user)  # restaurant switch: closed bills leave cashier / customer care after X hours
    qs = qs.order_by('-created_at')[:100]
    data = {'orders': OrderSerializer(qs, many=True, context={'request': request}).data}
    if counts is not None:
        data['counts'] = counts
    return Response(data)


def _place_order(request):
    """Create a new order. Supports offline de-duplication via offline_id."""
    if not request.user.is_customer() and not request.user.has_feature('place_orders'):
        return Response({'error': 'Access denied.'}, status=403)
    s = PlaceOrderSerializer(data=request.data)
    if not s.is_valid():
        logger.warning('PlaceOrder validation failed for user %s: %s | raw data: %s',
                       request.user, s.errors, request.data)
        return Response(s.errors, status=status.HTTP_400_BAD_REQUEST)

    data = s.validated_data
    user = request.user
    offline_id = safe_client_id(data.get('offline_id', ''))

    # Staff meal (owner/manager, or cashier/customer care with the permission)
    staff_meal_info = None
    if data.get('staff_meal') and not user.is_customer():
        from django.core.exceptions import ValidationError as _VE
        from orders.staff_meals import parse_staff_meal
        try:
            staff_meal_info = parse_staff_meal(data['staff_meal'], user)
        except _VE as e:
            return Response({'error': e.messages[0]}, status=status.HTTP_400_BAD_REQUEST)

    if not offline_id:
        logger.warning(
            'PlaceOrder called without offline_id by user %s — '
            'retry after connectivity loss will create a duplicate order.',
            user,
        )

    # De-duplication: already synced?
    if offline_id:
        existing = Order.objects.filter(
            ordered_by=user,
            special_instructions__contains=f'[offline:{offline_id}]',
        ).first()
        if existing:
            return Response({
                'order': OrderSerializer(existing, context={'request': request}).data,
                'already_synced': True,
            })

    # Order-flood guard for customers (after the dedup check, so a retry of an order that
    # already went through never counts). Staff are not throttled.
    if user.is_customer():
        _wait = customer_order_throttle_wait(user)
        if _wait is not None:
            return Response({'error': ORDER_THROTTLED_MESSAGE, 'retry_after': _wait},
                            status=status.HTTP_429_TOO_MANY_REQUESTS,
                            headers={'Retry-After': str(_wait)})

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    order_type = data.get('order_type', 'dine-in')

    _tq_place = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    _product_q = (
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    )
    _cust_q = customer_restaurant_q(request, owner)
    if _cust_q is not None:
        _tq_place &= _cust_q
        _product_q &= customer_restaurant_q(request, owner, 'main_category__')

    # Delivery and pickup orders do not require a table.
    # Dine-in orders (default) still require a valid table_id.
    table = None
    if order_type == 'dine-in':
        if not data.get('table_id'):
            return Response({'error': 'table_id is required for dine-in orders.'}, status=400)
        table = get_object_or_404(TableInfo.objects.filter(_tq_place).distinct(), id=data['table_id'])
    elif data.get('table_id'):
        # Optional table for delivery/pickup — ignore silently if provided
        table = TableInfo.objects.filter(_tq_place, id=data['table_id']).first()

    # For delivery/pickup get tax rate from the Restaurant model
    _rest_obj = None
    if table is None:
        from restaurant.models_restaurant import Restaurant as _Restaurant
        _rq = Q(main_owner=owner) | Q(branch_owner=owner)
        _rid = (
            request.headers.get('X-Restaurant-ID')
            or (request.data.get('restaurant_id') if hasattr(request, 'data') else None)
        )
        try:
            _rest_obj = _Restaurant.objects.filter(_rq, id=int(_rid)).first() if _rid else None
        except (TypeError, ValueError):
            _rest_obj = None
        if _rest_obj is None:
            _rest_obj = _Restaurant.for_owner(owner)
        from decimal import Decimal as _D
        _delivery_tax_rate = _rest_obj.tax_rate if _rest_obj else getattr(owner, 'tax_rate', _D('0.08'))
    else:
        _delivery_tax_rate = None  # will use table.get_tax_rate() below

    if user.is_customer() and order_type in ('delivery', 'pickup'):
        _remote_rest = _rest_obj or (table.restaurant if table else None)
        if not _remote_rest or not _remote_rest.allow_remote_orders:
            return Response({'error': 'This restaurant is not accepting delivery or pickup orders.'}, status=400)
        if order_type == 'delivery' and not (data.get('delivery_phone') or '').strip():
            return Response({'error': 'A phone number is required for delivery orders.'}, status=400)

    # ── Phase 1: validate all items BEFORE opening the transaction ────────────
    # This ensures no return/error response happens inside the atomic block,
    # which would corrupt the PostgreSQL connection.
    pre_validated = []
    unavailable = []
    price_changes = []

    for item in data['items']:
        product_id = item.get('product_id')
        try:
            quantity = int(item.get('quantity', 1))
        except (TypeError, ValueError):
            return Response({'error': f'Invalid quantity for product {product_id}.'}, status=400)
        if quantity < 1 or quantity > 100:
            return Response(
                {'error': f'Quantity must be between 1 and 100 (got {quantity}).'},
                status=400,
            )
        client_price = float(item.get('price', 0))

        product = Product.objects.filter(_product_q).filter(id=product_id).first()

        if product is None:
            return Response({'error': f'Product {product_id} not found.'}, status=400)

        if not product.is_available:
            unavailable.append({'product_id': product_id, 'name': product.name})
            continue

        fn = getattr(product, 'get_current_price', None)
        server_price = float(fn()) if fn else float(product.price)

        if abs(server_price - client_price) > 0.01:
            price_changes.append({
                'product_id': product_id,
                'name': product.name,
                'old_price': client_price,
                'new_price': server_price,
            })

        pre_validated.append({'product_id': product_id, 'quantity': quantity, 'unit_price': server_price})

    if unavailable:
        return Response(
            {'error': 'Some items are no longer available.', 'unavailable_items': unavailable},
            status=status.HTTP_409_CONFLICT,
        )
    if price_changes:
        return Response(
            {'error': 'Prices have changed since you loaded the menu.', 'price_changes': price_changes},
            status=status.HTTP_409_CONFLICT,
        )
    if not pre_validated:
        return Response({'error': 'No valid items to order.'}, status=400)

    # App builds older than the delivery-fee release compute their total without a fee:
    # never charge such a client an amount its checkout screen did not show.
    if order_type == 'delivery' and not client_supports_delivery_fee(request):
        _fee_check_rest = _rest_obj or (table.restaurant if table is not None else None)
        if _fee_check_rest is not None:
            from decimal import Decimal as _DF
            _food = sum(_DF(str(pv['unit_price'])) * pv['quantity'] for pv in pre_validated)
            if _fee_check_rest.delivery_fee_for(_food)[0] > 0:
                return Response({
                    'error': 'This restaurant now charges a delivery fee. Please update the app to place delivery orders.',
                    'update_required': True,
                }, status=400)

    # Build special instructions before the transaction.
    raw_special = data.get('special_instructions', '') or ''
    special = sanitize_special_instructions(raw_special)
    if offline_id:
        special = f'[offline:{offline_id}] {special}'.strip()

    # Order number is generated INSIDE the atomic block (below) to avoid a
    # TOCTOU race where two concurrent requests both see the same candidate as
    # unused and then collide on the unique constraint → unhandled IntegrityError.
    order_number = None  # assigned inside the atomic block

    # ── Phase 2: DB writes inside atomic block (no return statements inside) ──
    # async_to_sync (used by _notify_ws) must NOT run inside a transaction on
    # PostgreSQL — it corrupts the connection. Keep only pure DB writes here.
    # Use a sentinel exception to signal validation failures so we can return a
    # clean JSON 409 from OUTSIDE the block without corrupting the transaction.
    class _ItemsUnavailable(Exception):
        pass

    class _DuplicateOrder(Exception):
        def __init__(self, order): self.order = order

    try:
      with transaction.atomic():
        # Generate the order number inside the transaction — eliminates TOCTOU where
        # two concurrent requests both see the same candidate as unused before either
        # has committed, then collide on the unique constraint → IntegrityError/500.
        for _attempt in range(5):
            _candidate = f'ORD-{uuid.uuid4().hex[:8].upper()}'
            if not Order.objects.filter(order_number=_candidate).exists():
                order_number = _candidate
                break
        else:
            order_number = f'ORD-{uuid.uuid4().hex[:12].upper()}'

        if offline_id:
            # Lock this user's row to serialize concurrent POSTs with the same offline_id.
            # The second request blocks here until the first transaction commits, then
            # sees the already-created order in the filter below — no migration required.
            from django.contrib.auth import get_user_model as _gum
            _gum().objects.select_for_update(of=('self',)).get(pk=user.pk)
            _dup = Order.objects.filter(
                ordered_by=user,
                special_instructions__contains=f'[offline:{offline_id}]',
            ).first()
            if _dup:
                raise _DuplicateOrder(_dup)

        # Lock the table row to prevent double-booking by concurrent requests
        if table is not None:
            table = TableInfo.objects.select_for_update(of=('self',)).get(pk=table.pk)

        validated_items = []
        for pv in pre_validated:
            # Re-fetch with row lock to prevent overselling under concurrent load
            product = Product.objects.select_for_update(of=('self',)).filter(
                _product_q,
                id=pv['product_id'],
            ).first()
            if product is None or not product.is_available:
                continue
            validated_items.append({'product': product, 'quantity': pv['quantity'], 'unit_price': pv['unit_price']})

        if not validated_items:
            raise _ItemsUnavailable()

        from decimal import Decimal as _Dec
        food_subtotal = sum(_Dec(str(i['unit_price'])) * _Dec(str(i['quantity'])) for i in validated_items)
        tax_rate = table.get_tax_rate() if table is not None else _delivery_tax_rate
        delivery_fee, delivery_fee_taxed = _Dec('0'), False
        if order_type == 'delivery':
            _fee_rest = _rest_obj or (table.restaurant if table is not None else None)
            if _fee_rest is not None:
                delivery_fee, delivery_fee_taxed = _fee_rest.delivery_fee_for(food_subtotal)
        total_amount = Order.compute_total(food_subtotal, tax_rate, delivery_fee, delivery_fee_taxed)
        if staff_meal_info:
            # Staff are not charged: menu value only, no tax or delivery fee
            from orders.staff_meals import staff_meal_value
            delivery_fee, delivery_fee_taxed = _Dec('0.00'), False
            total_amount = staff_meal_value(food_subtotal)

        order = Order.objects.create(
            order_number=order_number,
            table_info=table,
            ordered_by=user,
            status='pending',
            payment_status='staff_meal' if staff_meal_info else 'unpaid',
            total_amount=total_amount,
            delivery_fee=delivery_fee,
            delivery_fee_taxed=delivery_fee_taxed,
            special_instructions=special,
            order_type=order_type,
            restaurant_owner=owner if table is None else None,
            delivery_address=data.get('delivery_address', '') or '',
            delivery_phone=data.get('delivery_phone', '') or '',
            delivery_lat=round(data['delivery_lat'], 7) if data.get('delivery_lat') is not None else None,
            delivery_lng=round(data['delivery_lng'], 7) if data.get('delivery_lng') is not None else None,
        )

        from orders.stock import take_for_item
        for item in validated_items:
            _line = OrderItem.objects.create(
                order=order,
                product=item['product'],
                quantity=item['quantity'],
                unit_price=item['unit_price'],
            )
            take_for_item(_line)               # stock never below 0; the line records what it took
        if staff_meal_info:
            from orders.staff_meals import record_staff_meal
            record_staff_meal(order, staff_meal_info, user)
        # Mark table unavailable only for dine-in orders (a staff meal never holds the table)
        if table is not None and not staff_meal_info:
            table.is_available = False
            table.save(update_fields=['is_available'])
        # --- transaction commits here ---
    except _DuplicateOrder as _de:
        return Response(
            {'order': OrderSerializer(_de.order, context={'request': request}).data, 'already_synced': True}
        )
    except _ItemsUnavailable:
        return Response(
            {'error': 'All selected items became unavailable. Please refresh the menu and try again.'},
            status=status.HTTP_409_CONFLICT,
        )

    # ── Phase 3: outside transaction — WebSocket + print ─────────────────
    _notify_ws(order, user, event_type='new_order')

    # X-Local-Print: true means the mobile app is printing KOT/BOT itself
    # (Bluetooth or system dialog). Skip server queue to avoid orphan PrintJob
    # rows accumulating in the DB for restaurants without a Windows Print Client.
    # Default (header absent) = existing behaviour: server queue handles printing.
    if request.META.get('HTTP_X_LOCAL_PRINT') != 'true':
        try:
            from orders.printing import auto_print_order
            auto_print_order(order)
        except Exception as e:
            logger.warning('Auto-print failed for order %s: %s', order.order_number, e)

    logger.info('Mobile order created: %s by %s', order.order_number, user.username)

    return Response(
        {'order': OrderSerializer(order, context={'request': request}).data,
         'message': f'Order {order.order_number} placed successfully.'},
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def order_detail(request, order_id):
    """Retrieve a single order."""
    user = request.user

    if user.is_customer():
        order = get_object_or_404(_customer_order_qs(user), id=order_id)
        return Response({'order': OrderSerializer(order, context={'request': request}).data})

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = get_object_or_404(
        Order.objects.filter(_tq).distinct().select_related(
            'table_info', 'ordered_by', 'confirmed_by', 'entered_by'
        ).prefetch_related(
            'order_items__product', 'payments', pending_bill_requests()
        ),
        id=order_id,
    )

    if user.is_customer_care() and order.ordered_by != user:
        return Response({'error': 'Access denied.'}, status=403)

    return Response({'order': OrderSerializer(order, context={'request': request}).data})


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def update_order_status(request, order_id):
    """Update order status (staff only)."""
    user = request.user
    if not (user.has_feature('manage_orders') or
            user.has_feature('kitchen_dashboard') or
            user.has_feature('bar_dashboard') or
            user.has_feature('buffet_dashboard') or
            user.has_feature('service_dashboard')):
        return Response({'error': 'Access denied.'}, status=403)

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = get_object_or_404(
        Order.objects.filter(_tq).distinct().prefetch_related(
            'order_items__product', 'payments', pending_bill_requests(),
        ).select_related('confirmed_by', 'entered_by'),
        id=order_id,
    )
    # CC staff are scoped to orders they placed — consistent with cancel_order, order_detail.
    if user.is_customer_care() and order.ordered_by != user:
        return Response({'error': 'Access denied.'}, status=403)
    new_status = request.data.get('status')
    valid = [s[0] for s in Order.STATUS_CHOICES]

    if new_status not in valid:
        return Response({'error': f'Invalid status. Valid values: {valid}'}, status=400)

    # Station staff may only advance orders to 'preparing' or 'ready'.
    STATION_ALLOWED_STATUSES = ('preparing', 'ready')
    _is_station_staff = user.role and user.role.name in _STATION_ROLES
    if _is_station_staff and new_status not in STATION_ALLOWED_STATUSES:
        return Response(
            {'error': f'Station staff can only set status to: {", ".join(STATION_ALLOWED_STATUSES)}'},
            status=403,
        )
    # Station staff may only touch orders that contain items for their own station
    # (mirrors the web kitchen/bar/buffet/service update_order_status check).
    if _is_station_staff:
        _station = user.role.name
        if not any(oi.product and oi.product.station == _station for oi in order.order_items.all()):
            return Response(
                {'error': f'Access denied. This order contains no {_station} items.'},
                status=403,
            )

    # Cancelling through the status endpoint must enforce the same rules as the
    # cancel endpoint: cancel_orders permission and a mandatory reason
    # (the "void payments first" check is done under the row lock below).
    cancel_reason = ''
    if new_status == 'cancelled':
        if not user.is_customer() and not user.has_feature('cancel_orders'):
            return Response({'error': 'Access denied.'}, status=403)
        cancel_reason = (
            request.data.get('reason') or request.data.get('cancel_reason') or ''
        ).strip()
        if not cancel_reason:
            return Response({'error': 'Cancellation reason is required.'}, status=400)

    # EasyFix Marketplace add-on: marketplace orders are served only through "Hand over"
    # (pickup code checked) — same rule as the web screens.
    from marketplace_link.services import served_block_message
    _mp_block = served_block_message(order, new_status)
    if _mp_block:
        return Response({'error': _mp_block}, status=400)

    # Enforce directed status transition rules — mirrors web's update_order_status.
    valid_transitions = {
        'pending':          ['confirmed', 'cancelled'],
        'confirmed':        ['preparing', 'cancelled'],
        'preparing':        ['ready', 'cancelled'],
        'ready':            ['served', 'out_for_delivery', 'cancelled'],
        'served':           ['cancelled'],
        'out_for_delivery': ['delivered', 'cancelled'],
        'delivered':        [],
        'cancelled':        [],
    }
    # Owners, managers, and cashiers may step backwards for corrections.
    if (user.is_owner() or user.is_main_owner() or user.is_branch_owner()
            or user.is_manager() or user.is_cashier()):
        valid_transitions.update({
            'confirmed':        ['pending', 'preparing', 'cancelled'],
            'preparing':        ['confirmed', 'ready', 'cancelled'],
            'ready':            ['preparing', 'served', 'out_for_delivery', 'cancelled'],
            'served':           ['ready', 'cancelled'],
            'out_for_delivery': ['ready', 'delivered', 'cancelled'],
            'delivered':        ['out_for_delivery', 'cancelled'],
        })
    # The station app's "Start preparing" button is shown for pending orders too;
    # web kitchen staff can confirm, so let station staff start a pending order
    # directly (it is confirmed implicitly — see the stamps below).
    if _is_station_staff:
        valid_transitions['pending'] = valid_transitions['pending'] + ['preparing']

    with transaction.atomic():
        # Re-fetch under lock so two concurrent status transitions cannot both pass
        # the guard (TOCTOU fix). Use the same import pattern as cancel_order_item.
        from orders.models import Order as _Order
        order = _Order.objects.select_for_update(of=('self',)).get(pk=order.pk)
        # Re-check inside the lock — the status may have changed since the prefetch.
        # Return immediately so we release the lock as fast as possible on error paths.
        if new_status == 'confirmed' and order.status == 'confirmed':
            # already confirmed (e.g. by its payment, or a queued offline Confirm): nothing to change
            return Response(OrderSerializer(order, context={'request': request}).data)
        _allowed = valid_transitions.get(order.status, [])
        if new_status not in _allowed:
            return Response(
                {'error': f'Cannot transition order from "{order.status}" to "{new_status}".'},
                status=400,
            )
        if new_status == 'cancelled' and order.payments.filter(is_voided=False).exists():
            return Response(
                {'error': 'Cannot cancel order with payments. Void all payments first.'},
                status=400,
            )
        previous_status = order.status
        order.status = new_status
        update_fields = ['status', 'updated_at']
        # A pending order started directly by a station is confirmed implicitly.
        _confirming = new_status == 'confirmed' or (
            new_status == 'preparing' and previous_status == 'pending'
        )
        if _confirming and not order.confirmed_by:
            order.confirmed_by = user
            update_fields.append('confirmed_by')
        # Stamp the transition time so kitchen timers work (mirrors the web view).
        _now = timezone.now()
        if _confirming and not order.confirmed_at:
            order.confirmed_at = _now
            update_fields.append('confirmed_at')
        if new_status == 'preparing' and not order.preparing_at:
            order.preparing_at = _now
            update_fields.append('preparing_at')
        elif new_status == 'ready' and not order.ready_at:
            order.ready_at = _now
            update_fields.append('ready_at')
        elif new_status == 'served' and not order.served_at:
            order.served_at = _now
            update_fields.append('served_at')
        if new_status == 'cancelled':
            # Food already handed over is gone: only put stock back for orders not yet served.
            if previous_status not in ('served', 'out_for_delivery', 'delivered'):
                from restaurant.models import Product as _Product
                from django.db.models import F as _F
                from orders.stock import give_back
                for item in order.order_items.select_related('product').all():
                    give_back(item)            # exactly what this line took (stock never below 0)
            order.reason_if_cancelled = cancel_reason
            update_fields.append('reason_if_cancelled')
            order.release_table()
        order.save(update_fields=update_fields)
        # --- transaction commits here ---

    # Customer push notification is sent by the Order status-change signal (orders/signals.py).
    _notify_ws(order, user)

    order = Order.objects.select_related(
        'table_info', 'ordered_by', 'confirmed_by', 'entered_by'
    ).prefetch_related(
        Prefetch('payments', queryset=Payment.objects.select_related('processed_by')),
        'order_items__product',
        pending_bill_requests(),
    ).get(pk=order.pk)
    return Response(OrderSerializer(order, context={'request': request}).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def print_bill(request, order_id):
    """Print bill for an order (before payment) — same as web's /cashier/print-bill/<id>/"""
    user = request.user
    if not (user.is_cashier() or user.is_customer_care() or
            user.is_owner() or user.is_main_owner() or
            user.is_branch_owner() or user.is_manager()):
        return Response({'error': 'Access denied.'}, status=403)
    if not user.has_feature('view_receipts'):
        return Response({'error': 'Access denied.'}, status=403)

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = get_object_or_404(
        Order.objects.filter(_tq).distinct().prefetch_related('order_items__product'),
        id=order_id,
    )

    if user.is_customer_care() and order.ordered_by != user:
        return Response({'error': 'Access denied.'}, status=403)

    if order.status == 'cancelled':
        return Response({'error': 'Cannot print bill for a cancelled order.'}, status=400)

    from decimal import Decimal
    from django.db.models import Sum as _Sum
    total_paid = order.payments.filter(is_voided=False).aggregate(
        total=_Sum('amount'))['total'] or Decimal('0.00')
    if order.payment_status == 'staff_meal':
        # No bill for a staff meal: print its slip (no prices) instead
        from orders.printing import print_staff_meal_slip
        if print_staff_meal_slip(order):
            return Response({'success': True, 'message': 'Staff meal slip sent to the printer.'})
        return Response({'success': False, 'message': 'Could not print the staff meal slip.'})
    if total_paid >= order.total_amount:
        return Response({'error': 'Order is already fully paid. Use receipt instead.'}, status=400)

    try:
        from orders.printing import auto_print_bill
        result = auto_print_bill(order, printed_by=user)
        if result.get('bill_printed'):
            return Response({'success': True, 'message': f'Bill printed for Order #{order.order_number}'})
        errors = result.get('errors', ['Unknown error'])
        return Response({'success': False, 'message': f'Print failed: {", ".join(errors)}'})
    except Exception as e:
        logger.error('Mobile print_bill error for order %s: %s', order_id, e)
        return Response({'error': 'Bill print failed. Check printer connection.'}, status=500)


_STATION_ROLES = {'kitchen', 'bar', 'buffet', 'service'}

@api_view(['POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def print_station_ticket(request, order_id):
    """Reprint a KOT/BOT/buffet/service ticket for a specific order.
    Station staff always print their own station; managers/owners pass {'station': '...'}.
    """
    user = request.user
    role = user.role.name if user.role else None

    if role not in _STATION_ROLES and not (
        user.is_owner() or user.is_main_owner() or
        user.is_branch_owner() or user.is_manager() or
        user.is_cashier() or user.is_customer_care()
    ):
        return Response({'error': 'Access denied.'}, status=403)

    station = role if role in _STATION_ROLES else request.data.get('station')

    _station_feature_map = {
        'kitchen': 'kitchen_dashboard',
        'bar': 'bar_dashboard',
        'buffet': 'buffet_dashboard',
        'service': 'service_dashboard',
    }
    _required_feature = _station_feature_map.get(station, 'manage_orders')
    if not user.has_feature(_required_feature) and not user.has_feature('manage_orders'):
        return Response({'error': 'Access denied.'}, status=403)
    if station not in _STATION_ROLES:
        return Response({'error': 'Invalid or missing station.'}, status=400)

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = get_object_or_404(
        Order.objects.filter(_tq).distinct().prefetch_related('order_items__product'),
        id=order_id,
    )

    if order.status == 'cancelled':
        return Response({'error': 'Cannot print ticket for a cancelled order.'}, status=400)

    try:
        from orders.printing import reprint_station_ticket, print_client_connected, get_restaurant_print_settings
        if not print_client_connected(get_restaurant_print_settings(order).get('owner')):
            return Response({'success': False, 'message': 'The Print Client is not running on the restaurant computer, so nothing would print. Start it, or print from this phone.'})
        result = reprint_station_ticket(order, station)
        if result.get('printed'):
            return Response({'success': True, 'message': f'{station.upper()} ticket printed for Order #{order.order_number}'})
        errors = result.get('errors', ['Unknown error'])
        return Response({'success': False, 'message': f'Print failed: {", ".join(errors)}'})
    except Exception as e:
        logger.error('print_station_ticket error for order %s: %s', order_id, e)
        return Response({'error': 'Ticket print failed. Check printer connection.'}, status=500)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def transfer_table(request, order_id):
    """Transfer an order to a different table — same as web's /cashier/transfer-table/<id>/"""
    user = request.user
    if not (user.is_cashier() or user.is_customer_care() or
            user.is_owner() or user.is_main_owner() or
            user.is_branch_owner() or user.is_manager()):
        return Response({'error': 'Access denied.'}, status=403)
    if not user.has_feature('transfer_orders'):
        return Response({'error': 'Access denied.'}, status=403)

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    order = get_object_or_404(Order.objects.filter(_tq).distinct(), id=order_id)

    if user.is_customer_care() and order.ordered_by != user:
        return Response({'error': 'Access denied.'}, status=403)

    if order.order_type in ('delivery', 'pickup'):
        return Response({'error': 'Delivery and pickup orders cannot be transferred to a table.'}, status=400)
    if order.status == 'cancelled':
        return Response({'error': 'Cannot transfer a cancelled order.'}, status=400)
    if order.payment_status == 'paid':
        return Response({'error': 'Cannot transfer a fully paid order.'}, status=400)

    target_table_id = request.data.get('target_table_id')
    if not target_table_id:
        return Response({'error': 'target_table_id is required.'}, status=400)

    _ttq = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    target_table = get_object_or_404(TableInfo.objects.filter(_ttq).distinct(), id=target_table_id)

    if target_table.id == order.table_info_id:
        return Response({'error': 'Order is already on this table.'}, status=400)

    with transaction.atomic():
        # Lock both tables and the order so concurrent transfers to/from the
        # same tables don't double-assign or leave is_available in a bad state.
        from restaurant.models import TableInfo as _TI
        locked_tables = list(
            _TI.objects.select_for_update(of=('self',)).filter(id__in=[order.table_info_id, target_table.id])
        )
        from orders.models import Order as _Order
        order = _Order.objects.select_for_update(of=('self',)).get(pk=order.pk)

        old_table = order.table_info
        order.table_info = target_table
        order.save(update_fields=['table_info'])
        still_active = _Order.objects.filter(
            table_info=old_table,
            status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
            payment_status__in=['unpaid', 'partial'],
        ).exclude(id=order.id).exists()
        if not still_active:
            old_table.is_available = True
            old_table.save(update_fields=['is_available'])
        if order.is_table_occupying():                 # a staff meal never holds a table
            target_table.is_available = False
            target_table.save(update_fields=['is_available'])
        from orders.models import BillRequest
        BillRequest.objects.filter(table_info=old_table, status='pending').update(table_info=target_table)
        # --- transaction commits here ---

    logger.info('Mobile: Order %s transferred from Table %s to Table %s by %s',
                order.order_number, old_table.tbl_no, target_table.tbl_no, user.username)
    _notify_ws(order, user)

    return Response({
        'success': True,
        'message': f'Order {order.order_number} transferred to Table {target_table.tbl_no}',
        'order': OrderSerializer(order, context={'request': request}).data,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def cancel_order(request, order_id):
    """Cancel an order.
    - Customers / CC: can only cancel their own PENDING orders.
    - Owners, managers, cashiers: can cancel pending/confirmed/preparing/ready orders
      (mirrors web kitchen cancel_order which blocks only 'served' and 'cancelled').
    """
    user = request.user
    is_privileged = (user.is_owner() or user.is_main_owner() or
                     user.is_branch_owner() or user.is_manager() or user.is_cashier())
    # Kitchen/bar/buffet/service: unpaid, still-active orders with items for their station only
    from orders.views import _user_station
    station = _user_station(user)
    if not (user.is_customer() or user.is_customer_care() or is_privileged or station):
        return Response({'error': 'Access denied.'}, status=403)
    if not user.is_customer() and not station and not user.has_feature('cancel_orders'):
        return Response({'error': 'Access denied.'}, status=403)

    if user.is_customer():
        order = get_object_or_404(
            _customer_order_qs(user).prefetch_related('order_items__product'),
            id=order_id,
        )
    else:
        owner = get_restaurant_owner(request)
        if owner is None:
            return Response({'error': 'Restaurant not found.'}, status=404)

        _tq = (
            Q(table_info__owner=owner) |
            Q(table_info__restaurant__main_owner=owner) |
            Q(table_info__restaurant__branch_owner=owner) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
        )
        order = get_object_or_404(
            Order.objects.filter(_tq).distinct().prefetch_related('order_items__product'),
            id=order_id,
        )

    # CC can only cancel their own orders.
    if user.is_customer_care() and order.ordered_by != user:
        return Response({'error': 'Access denied.'}, status=403)

    # Station staff: the order must have items for their station and still be in the kitchen
    if station:
        if order.status not in ('pending', 'confirmed', 'preparing', 'ready'):
            return Response({'error': 'Only orders that are still being prepared can be cancelled.'}, status=400)
        if not order.order_items.filter(product__station=station).exists():
            return Response({'error': 'This order has no items for your station.'}, status=403)

    # Status guard: customers/CC → pending only; privileged staff → anything not served/cancelled.
    if user.is_customer() or user.is_customer_care():
        if order.status != 'pending':
            return Response({'error': 'Only pending orders can be cancelled.'}, status=400)
    else:
        if order.status in ['served', 'cancelled']:
            return Response(
                {'error': f'Cannot cancel an order with status "{order.status}".'},
                status=400,
            )

    reason = (request.data.get('reason', '') or '').strip()
    if not reason:
        # Require a reason from staff so the audit trail is meaningful.
        if is_privileged or station:
            return Response({'error': 'Cancellation reason is required.'}, status=400)
        reason = 'Cancelled by customer'

    with transaction.atomic():
        # Re-fetch under a row lock so two concurrent cancel requests cannot
        # both pass the status/payment guards above and each restore stock.
        from orders.models import Order as _CancelOrder
        from restaurant.models import Product as _Product
        from django.db.models import F as _F
        order = _CancelOrder.objects.select_for_update(of=('self',)).get(pk=order.pk)
        # Re-check status inside the lock — a concurrent request may have changed it.
        if order.status == 'cancelled':
            return Response({'error': 'Order is already cancelled.'}, status=400)
        # Station staff: re-check under the lock. The status may have moved on since the
        # check above (e.g. the cashier assigned a rider → out_for_delivery).
        if station:
            from orders.views import _station_may_cancel
            if not _station_may_cancel(user, order):
                return Response({'error': 'Only orders that are still being prepared can be cancelled.'}, status=400)
        # Same status rules as above, against the locked row.
        if (user.is_customer() or user.is_customer_care()) and order.status != 'pending':
            return Response({'error': 'Only pending orders can be cancelled.'}, status=400)
        if order.status == 'served':
            return Response({'error': f'Cannot cancel an order with status "{order.status}".'}, status=400)
        # Re-check payments inside the lock — a payment could have been created between
        # the outer status check and acquiring this lock.
        if order.payments.filter(is_voided=False).exists():
            return Response(
                {'error': 'Cannot cancel order with payments. Void all payments first.'},
                status=400,
            )
        # Food already handed over is gone: only put stock back for orders not yet served
        for item in (order.order_items.select_related('product').all()
                     if order.status not in ('served', 'out_for_delivery', 'delivered') else []):
            from orders.stock import give_back
            give_back(item)                    # exactly what this line took (stock never below 0)
        order.status = 'cancelled'
        order.reason_if_cancelled = reason
        order.release_table()
        order._skip_status_push = user.is_customer()  # no push for the customer's own cancellation
        order.save(update_fields=['status', 'reason_if_cancelled', 'updated_at'])
        # --- transaction commits here ---

    _notify_ws(order, user)
    logger.info('Mobile: Order %s cancelled by %s. Reason: %s', order.order_number, user.username, reason)
    return Response({'success': True, 'message': f'Order {order.order_number} cancelled.'})


def _append_tag(client_id):
    """Dedup tag for one 'add items' action; same format as sync.py _sync_order_append."""
    return f'[offline-append:{client_id}]' if client_id else ''


def _add_items_response(request, order, already_applied=False):
    """Response for an add-items replay whose items were already added: the current order."""
    order = Order.objects.select_related(
        'table_info', 'ordered_by', 'confirmed_by', 'entered_by'
    ).prefetch_related(
        Prefetch('payments', queryset=Payment.objects.select_related('processed_by')),
        'order_items__product',
        pending_bill_requests(),
    ).get(pk=order.pk)
    return Response({
        'order': OrderSerializer(order, context={'request': request}).data,
        'message': f'Items added to order {order.order_number}.',
        'already_applied': already_applied,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def add_items_to_order(request, order_id):
    """Add more items to an existing order.
    Staff can add to any order. Customers can only add to their own orders.
    Mirrors the web's handle_add_to_existing_order logic.
    """
    user = request.user
    is_staff = (user.is_customer_care() or user.is_cashier() or
                user.is_owner() or user.is_main_owner() or
                user.is_branch_owner() or user.is_manager())

    if not (is_staff or user.is_customer()):
        return Response({'error': 'Access denied.'}, status=403)
    if not user.is_customer() and not user.has_feature('place_orders'):
        return Response({'error': 'Access denied.'}, status=403)

    owner = None

    if user.is_customer():
        order = get_object_or_404(
            _customer_order_qs(user),   # already prefetches items, payments and pending bill requests
            id=order_id,
        )
        # Derive owner for product validation. Support both legacy (table.owner) and
        # new (table.restaurant.main/branch_owner) FK systems, then delivery/pickup.
        if order.table_info:
            ti = order.table_info
            owner = (
                ti.owner
                or (ti.restaurant.main_owner if ti.restaurant else None)
                or (ti.restaurant.branch_owner if ti.restaurant else None)
            )
        else:
            owner = None
    else:
        owner = get_restaurant_owner(request)
        if owner is None:
            return Response({'error': 'Restaurant not found.'}, status=404)

        _tq = (
            Q(table_info__owner=owner) |
            Q(table_info__restaurant__main_owner=owner) |
            Q(table_info__restaurant__branch_owner=owner) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
        )
        order = get_object_or_404(
            Order.objects.filter(_tq).distinct().prefetch_related(
                'order_items__product', 'payments', pending_bill_requests(),
            ),
            id=order_id,
        )

    # CC staff can only add to their own orders.
    if user.is_customer_care() and order.ordered_by != user:
        return Response({'error': 'Access denied.'}, status=403)

    # Idempotency: the app sends one client_id per "add items" action and reuses it for a
    # retry and for the offline-queue copy (synced with the same id as offline_id). The tag
    # is the one _sync_order_append in sync.py stamps, so a repeat on either path is a no-op.
    # Checked before the paid/cancelled guards: a replay must return the earlier result.
    # Older app builds send no client_id and keep the old behaviour.
    client_id = safe_client_id(request.data.get('client_id'))
    append_tag = _append_tag(client_id)
    if append_tag and append_tag in (order.special_instructions or ''):
        return _add_items_response(request, order, already_applied=True)

    # Block cancelled orders only.
    # 'served' is intentionally allowed for unpaid orders — the web's
    # handle_add_to_existing_order includes status='served' in its lookup so a
    # customer can order more (e.g. dessert) after the main course has been served.
    if order.status == 'cancelled':
        return Response({'error': 'Cannot add items to a cancelled order.'}, status=400)
    if order.payment_status == 'staff_meal':
        from orders.staff_meals import can_record_staff_meal
        if not can_record_staff_meal(request.user):
            return Response({'error': "You don't have permission to record staff meals."}, status=403)

    # Prevent adding items to an already-paid order — mirrors the web's
    # payment_status__in=['unpaid', 'partial'] guard in handle_add_to_existing_order.
    if order.payment_status == 'paid':
        return Response({'error': 'Cannot add items to an already-paid order.'}, status=400)

    items_data = request.data.get('items', [])
    if not items_data:
        return Response({'error': 'No items provided.'}, status=400)

    validated = []
    for item in items_data:
        product_id = item.get('product_id')
        try:
            quantity = int(item.get('quantity', 1))
        except (TypeError, ValueError):
            return Response({'error': f'Invalid quantity for product {product_id}.'}, status=400)
        if quantity < 1 or quantity > 100:
            return Response(
                {'error': f'Quantity must be between 1 and 100 (got {quantity}).'},
                status=400,
            )
        try:
            if owner is not None:
                _add_pq = (
                    Q(main_category__owner=owner) |
                    Q(main_category__restaurant__main_owner=owner) |
                    Q(main_category__restaurant__branch_owner=owner)
                )
                _cust_pq = customer_restaurant_q(request, owner, 'main_category__')
                if _cust_pq is not None:
                    _add_pq &= _cust_pq
                product = Product.objects.filter(_add_pq, id=product_id).first()
            else:
                # Customer with delivery/pickup order — no owner context available.
                # Restrict to products that already appear in this order to prevent
                # cross-restaurant injection.
                allowed_ids = order.order_items.values_list('product_id', flat=True)
                product = Product.objects.filter(id=product_id, id__in=allowed_ids).first()
                if product is None:
                    # Product exists in the catalogue but is not already in this order.
                    if Product.objects.filter(id=product_id).exists():
                        return Response(
                            {'error': 'New items cannot be added to an existing delivery or pickup order. Please place a new order.'},
                            status=400,
                        )
            if product is None:
                raise Product.DoesNotExist
        except Product.DoesNotExist:
            return Response({'error': f'Product {product_id} not found.'}, status=400)
        if not product.is_available:
            return Response({'error': f'Product {product.name} is not available.'}, status=400)
        fn = getattr(product, 'get_current_price', None)
        server_price = float(fn()) if fn else float(product.price)
        validated.append({'product': product, 'quantity': quantity, 'unit_price': server_price})

    if not validated:
        return Response({'error': 'No valid items to add.'}, status=400)

    from decimal import Decimal as _Dec

    class _StockConflict(Exception):
        def __init__(self, msg): self.msg = msg

    class _AlreadyApplied(Exception):
        pass

    new_items = []  # collect created OrderItem instances for targeted KOT/BOT printing
    try:
      with transaction.atomic():
        # Lock the order row: serialises two concurrent adds (same client_id → only one
        # applies) and makes the total below build on the latest committed total.
        _locked = Order.objects.select_for_update(of=('self',)).get(pk=order.pk)
        if append_tag and append_tag in (_locked.special_instructions or ''):
            raise _AlreadyApplied()
        order.total_amount = _locked.total_amount
        order.special_instructions = _locked.special_instructions or ''
        # Rate this order was charged (from the locked total, before items change; excludes the fee)
        _sub_before = _locked.get_subtotal()
        _add_tax_rate = _locked.charged_tax_rate(_sub_before)
        for item in validated:
            # Re-fetch product under SELECT FOR UPDATE so concurrent add-item
            # requests cannot both pass the stock check and together oversell.
            p = Product.objects.select_for_update(of=('self',)).get(id=item['product'].id)
            if not p.is_available:
                raise _StockConflict(f'"{p.name}" is no longer available.')
            oi = OrderItem.objects.create(
                order=order,
                product=p,
                quantity=item['quantity'],
                unit_price=item['unit_price'],
            )
            new_items.append(oi)
            from orders.stock import take_for_item
            take_for_item(oi)                  # stock never below 0; the line records what it took
        added = sum(_Dec(str(i['unit_price'])) * _Dec(str(i['quantity'])) for i in validated)
        # Same formula and rounding as when the order was placed, for the new food subtotal
        order.total_amount = _locked.total_for_subtotal(_sub_before + added, _add_tax_rate)
        extra_notes = sanitize_special_instructions(
            (request.data.get('special_instructions', '') or '').strip()
        )
        if extra_notes:
            order.special_instructions = (order.special_instructions + '\n' + extra_notes).strip()
        if append_tag:
            order.special_instructions = (order.special_instructions.rstrip() + f' {append_tag}').strip()
        order.save(update_fields=['total_amount', 'special_instructions', 'updated_at'])
        # --- transaction commits here ---
    except _StockConflict as e:
        return Response({'error': e.msg}, status=status.HTTP_409_CONFLICT)
    except _AlreadyApplied:
        return _add_items_response(request, Order.objects.get(pk=order.pk), already_applied=True)

    # Re-fetch with full select_related + prefetch — the atomic block created new
    # OrderItems so the original instance's prefetch cache is stale, and
    # refresh_from_db() clears select_related FKs causing extra FK queries on serialise.
    order = Order.objects.select_related(
        'table_info', 'ordered_by', 'confirmed_by', 'entered_by'
    ).prefetch_related(
        Prefetch('payments', queryset=Payment.objects.select_related('processed_by')),
        'order_items__product',
        pending_bill_requests(),
    ).get(pk=order.pk)

    # X-Local-Print: true → mobile prints locally (only new items via BT/system dialog).
    # Otherwise print only the newly added items server-side — NOT the full order.
    # auto_print_order prints ALL items and would re-print everything already in the kitchen.
    if request.META.get('HTTP_X_LOCAL_PRINT') != 'true':
        try:
            from orders.printing import auto_print_new_items
            auto_print_new_items(order, new_items)
        except Exception as e:
            logger.warning('Auto-print failed adding items to order %s: %s', order.order_number, e)

    _notify_ws(order, user)

    return Response({
        'order': OrderSerializer(order, context={'request': request}).data,
        'message': f'Items added to order {order.order_number}.',
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def active_order_for_table(request, table_id):
    """Return the active (non-cancelled, non-served) order for a table, or null."""
    user = request.user
    if not (user.is_customer_care() or user.is_cashier() or
            user.is_owner() or user.is_main_owner() or
            user.is_branch_owner() or user.is_manager()):
        return Response({'error': 'Access denied.'}, status=403)

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq_aot = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    table = get_object_or_404(TableInfo.objects.filter(_tq_aot).distinct(), id=table_id)

    active_qs = Order.objects.filter(
        table_info=table,
        status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
    ).select_related('table_info', 'ordered_by').prefetch_related(
        'order_items__product', 'payments'
    ).order_by('-created_at')

    # CC staff are scoped to orders they placed themselves (consistent with all other CC views).
    if user.is_customer_care():
        active_qs = active_qs.filter(ordered_by=user)

    active = active_qs.first()

    if not active:
        return Response({'order': None})

    return Response({'order': OrderSerializer(active, context={'request': request}).data})


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def active_orders_for_table(request, table_id):
    """Return the requesting user's own active unpaid orders for a table.

    Used exclusively for the 'Add to Existing Order' flow.
    Both customers and CC staff only see orders THEY placed — matching the web's
    add_to_existing_order view which always filters by ordered_by=request.user.
    """
    user = request.user
    is_staff = (user.is_customer_care() or user.is_cashier() or
                user.is_owner() or user.is_main_owner() or
                user.is_branch_owner() or user.is_manager())

    if not (is_staff or user.is_customer()):
        return Response({'error': 'Access denied.'}, status=403)

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _tq_aots = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    table = get_object_or_404(TableInfo.objects.filter(_tq_aots).distinct(), id=table_id)

    from django.utils.timezone import localtime
    today = localtime(timezone.now()).date()
    # Always filter by the requesting user and unpaid status — mirrors the web's
    # add_to_existing_order: ordered_by=request.user, payment_status__in=['unpaid','partial']
    # 'served' is included because the web allows adding to a served-but-unpaid order.
    qs = Order.objects.filter(
        table_info=table,
        ordered_by=user,
        status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
        payment_status__in=['unpaid', 'partial'],
        created_at__date=today,
    ).select_related('table_info', 'ordered_by').prefetch_related(
        'order_items__product', 'payments'
    )

    return Response({
        'orders': OrderSerializer(qs.order_by('-created_at'), many=True, context={'request': request}).data
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def cancel_order_item(request, item_id):
    """Cancel a single item from an order. Mirrors web /orders/cancel-item/<item_id>/"""
    user = request.user
    if not (user.is_customer_care() or user.is_cashier() or
            user.is_owner() or user.is_main_owner() or
            user.is_branch_owner() or user.is_manager()):
        return Response({'error': 'Access denied.'}, status=403)
    if not user.has_feature('cancel_orders'):
        return Response({'error': 'Access denied.'}, status=403)

    owner = get_restaurant_owner(request)
    if owner is None:
        return Response({'error': 'Restaurant not found.'}, status=404)

    _itq = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    item = get_object_or_404(
        OrderItem.objects.filter(_itq).distinct().select_related('order', 'product'),
        id=item_id,
    )
    order = item.order
    # CC staff are scoped to orders they placed — consistent with all other CC views.
    if user.is_customer_care() and order.ordered_by != user:
        return Response({'error': 'Access denied.'}, status=403)

    if order.status == 'cancelled':
        return Response({'error': 'Cannot cancel item from a cancelled order.'}, status=400)
    if order.payment_status == 'paid':
        return Response({'error': 'Cannot cancel item from a fully paid order.'}, status=400)

    reason = (request.data.get('reason', '') or '').strip() or 'Item cancelled by staff'
    item_name = item.product.name if item.product else 'Item'

    with transaction.atomic():
        # Re-fetch order with row lock so two concurrent cancel-item requests
        # cannot both pass the last-item guard simultaneously.
        from orders.models import Order as _Order, OrderItem as _OItem
        order = _Order.objects.select_for_update(of=('self',)).get(pk=order.pk)
        if order.order_items.count() <= 1:
            return Response({'error': 'Cannot cancel the last item. Please cancel the whole order instead.'}, status=400)

        # Re-fetch item inside the lock — a concurrent request may have already deleted it.
        item = _OItem.objects.select_for_update(of=('self',)).filter(
            order=order, id=item_id
        ).select_related('product').first()
        if item is None:
            return Response({'error': 'Item no longer exists (already cancelled).'}, status=404)

        from decimal import Decimal as _Dec
        # Recover effective tax rate BEFORE deleting the item.
        # For delivery/pickup orders (table_info=None) reverse-calculate from
        # the stored total so the original tax rate is preserved.
        # The rate the order was actually charged (today's rate may have changed since)
        tax_rate = order.charged_tax_rate()  # excludes the delivery fee
        # Work out the new total BEFORE touching anything: removing an item must not
        # push the total below what the customer has already paid (mirrors web).
        subtotal = sum(
            oi.get_subtotal() for oi in order.order_items.select_related('product').all()
            if oi.pk != item.pk
        )
        new_total = order.total_for_subtotal(subtotal, tax_rate)
        if order.payment_status == 'staff_meal':
            new_total = subtotal                        # staff meals: menu value, no tax or fee
        from django.db.models import Sum as _Sum
        paid = order.payments.filter(is_voided=False).aggregate(t=_Sum('amount'))['t'] or _Dec('0')
        if new_total < paid:
            return Response(
                {'error': 'This item is already paid for. Void the payment at the cashier first, then remove it.'},
                status=400,
            )
        from orders.stock import give_back
        give_back(item)                        # exactly what this line took (stock never below 0)
        item.delete()
        order.total_amount = new_total
        _was_paid = order.payment_status == 'paid'
        if order.payment_status != 'staff_meal':       # a staff meal stays a staff meal
            order.payment_status = ('paid' if paid >= new_total else 'partial') if paid > 0 else 'unpaid'
        if order.payment_status == 'paid' and not _was_paid:
            order.release_table()  # same as a completing payment
        order.save(update_fields=['total_amount', 'payment_status', 'updated_at'])
        # --- transaction commits here ---

    logger.info('Mobile: Item "%s" cancelled from Order %s by %s. Reason: %s',
                item_name, order.order_number, user.username, reason)
    _notify_ws(order, user)

    return Response({
        'success': True,
        'message': f'"{item_name}" removed from order.',
        'new_total': float(order.total_amount),
        'remaining_items': order.order_items.count(),
        'order': OrderSerializer(order, context={'request': request}).data,
    })
