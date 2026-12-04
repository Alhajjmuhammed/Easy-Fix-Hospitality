from django.shortcuts import render, redirect, get_object_or_404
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
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_protect
from django.db import transaction
from django.db.models import Count, Q, F, Sum
from django.utils import timezone
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from decimal import Decimal
import json
import uuid
import logging

from .models import Order, OrderItem, BillRequest
from .forms import TableSelectionForm, OrderForm, OrderStatusForm, CancelOrderForm
from restaurant.models import TableInfo, Product, MainCategory
from accounts.models import User, get_owner_filter, check_owner_permission
from accounts.security_utils import (
    validate_session_restaurant_id, 
    validate_session_table,
    validate_cart_data,
    sanitize_special_instructions,
    require_restaurant_context,
    require_table_selection,
    ajax_restaurant_required,
    get_client_ip,
    log_security_event
)
from .printing import auto_print_order, auto_print_new_items  # Server-side printing
from marketplace_link.services import hide_marketplace_tables, served_block_message  # EasyFix Marketplace add-on

from restaurant_system.db_utils import locked_get  # lock one row found through OR'd access filters
from .stock import take_for_item, give_back  # dish stock never below 0 (orders/stock.py)
from .closed_bills import hide_closed  # restaurant switch: paid orders leave cashier / customer care lists
logger = logging.getLogger(__name__)

# Initialize channel layer for WebSocket communication
channel_layer = get_channel_layer()


def _ws_send_on_commit(group, message):
    """Send a WebSocket group message once the current transaction commits.

    With ATOMIC_REQUESTS every view runs in a transaction, often holding row locks
    (select_for_update); a group_send there makes everyone wait on Redis, and if the
    transaction rolls back the screens were told about an order that doesn't exist.
    Same rule as mobile_api's _notify_ws. Runs immediately when no transaction is open.
    The message is built by the caller now (a plain data snapshot); failures are logged
    and never reach the request.
    """
    def _send():
        try:
            layer = get_channel_layer()
            if layer is not None:
                async_to_sync(layer.group_send)(group, message)
        except Exception as e:
            logger.warning('WebSocket notification failed (non-critical): %s', e)
    transaction.on_commit(_send)


def _customer_product_q(session, owner):
    """Products a customer may order in this session: only the ONE restaurant they are ordering
    from (the table's restaurant for dine-in, otherwise the owner's own restaurant). A main owner
    is also main_owner of every branch, so owner-based filters alone would mix branch menus in."""
    from restaurant.models_restaurant import Restaurant
    rid = None
    table_id = session.get('selected_table_id') if session.get('order_type', 'dine-in') == 'dine-in' else None
    if table_id:
        rid = TableInfo.objects.filter(pk=table_id).values_list('restaurant_id', flat=True).first()
    if rid is None:
        r = Restaurant.for_owner(owner)
        rid = r.pk if r else None
    if rid is None:
        return (Q(main_category__owner=owner) | Q(main_category__restaurant__main_owner=owner) |
                Q(main_category__restaurant__branch_owner=owner))
    return Q(main_category__restaurant_id=rid) | Q(main_category__restaurant__isnull=True, main_category__owner=owner)

def _checkout_key(request, cart):
    import hashlib
    digest = hashlib.sha256(json.dumps(cart, sort_keys=True, default=str).encode()).hexdigest()[:24]
    session = request.session.session_key or ''        # per browser: two devices never block each other
    return f'checkout:{request.user.pk}:{session}:{digest}'


def _duplicate_checkout(request, cart):
    """True when this user just submitted exactly this cart (a double tap on "Place order").
    A different cart, or the same one a little later, goes through. If the cache is down,
    django-redis (IGNORE_EXCEPTIONS) returns None: then nothing is blocked."""
    from django.core.cache import cache
    return cache.add(_checkout_key(request, cart), 1, 8) is False


def _checkout_failed(request, cart):
    """Placing the order did not succeed: allow an immediate retry of the same cart."""
    from django.core.cache import cache
    try:
        cache.delete(_checkout_key(request, cart))
    except Exception:
        pass



def _user_station(user):
    """'kitchen' / 'bar' / 'buffet' / 'service' for station staff, else None."""
    for station, check in (('kitchen', user.is_kitchen_staff), ('bar', user.is_bar_staff),
                           ('buffet', user.is_buffet_staff), ('service', user.is_service_staff)):
        if check():
            return station
    return None


def _station_may_cancel(user, order):
    """Station staff may cancel an unpaid, still-active order that has items for their station
    (e.g. out of an ingredient) — always with a reason. Paid orders need the cashier first."""
    station = _user_station(user)
    if station is None or order.status not in ('pending', 'confirmed', 'preparing', 'ready'):
        return False
    return order.order_items.filter(product__station=station).exists()

PAID_CANCEL_MESSAGE = 'This order has a payment. Void the payment at the cashier first, then cancel.'
HANDED_OVER_STATUSES = ('served', 'out_for_delivery', 'delivered')
NOT_PREPARED_STATUSES = ('cancelled', 'customer_refused', 'kitchen_error', 'quality_issue', 'wasted')
CUSTOMER_PAID_CANCEL_MESSAGE = 'This order is already paid. Please contact the restaurant to cancel it.'


def _has_live_payment(order):
    """A paid order is never cancelled directly: the money must be voided (and recorded) first."""
    return order.payments.filter(is_voided=False).exists()


def _remote_restaurant_for(owner):
    """Restaurant row used for a delivery/pickup order placed with this owner account."""
    from restaurant.models_restaurant import Restaurant as RestaurantModel
    return RestaurantModel.for_owner(owner)


def _session_order_owner(request):
    """Owner account an order from this session will be placed with (same rule as place_order)."""
    user = request.user
    if user.is_authenticated and (
        user.is_customer_care() or user.is_kitchen_staff() or user.is_bar_staff() or
        user.is_buffet_staff() or user.is_service_staff() or user.is_cashier()
    ):
        return user.get_owner()
    return validate_session_restaurant_id(request.session)


def _session_table(request, owner):
    """
    The table selected in this session. Uses the validated table id (unique) and only falls
    back to the table number, which can repeat across a main restaurant and its branches.
    """
    table_number, table_id = validate_session_table(request.session, owner)
    if not table_number:
        return None
    tq = Q(owner=owner) | Q(restaurant__main_owner=owner) | Q(restaurant__branch_owner=owner)
    if table_id:
        table = TableInfo.objects.filter(tq, id=table_id).distinct().first()
        if table is not None:
            return table
    return TableInfo.objects.filter(tq, tbl_no=table_number).distinct().first()


def _session_tax_rate(request, owner, is_remote):
    """Tax rate the order will actually be charged at, so cart/checkout pages match the bill."""
    if owner is not None:
        if is_remote:
            rest = _remote_restaurant_for(owner)
            if rest is not None:
                return Decimal(str(rest.tax_rate))
        else:
            table = _session_table(request, owner)
            if table is not None:
                return Decimal(str(table.get_tax_rate()))
        if getattr(owner, 'tax_rate', None) is not None:
            return Decimal(str(owner.tax_rate))
    return Decimal('0.0800')


def _checkout_preview(request, cart_total, order_type):
    """Tax, delivery fee and total exactly as place_order will charge them."""
    is_remote = order_type in ('delivery', 'pickup')
    owner = _session_order_owner(request)
    tax_rate = _session_tax_rate(request, owner, is_remote)
    food = Decimal(str(cart_total))
    fee, fee_taxed = Decimal('0'), False
    rest = _remote_restaurant_for(owner) if order_type == 'delivery' else None
    if rest is not None:
        fee, fee_taxed = rest.delivery_fee_for(food)
    total = Order.compute_total(food, tax_rate, fee, fee_taxed)
    return {
        'tax_rate': float(tax_rate),
        'tax_percentage': round(float(tax_rate) * 100, 2),
        'tax_amount': float(total - food - fee),
        'delivery_fee': float(fee),
        'final_total': float(total),
        'show_delivery_fee': rest is not None,
        # For the cart page JS (quantities change without a reload)
        'fee_setting': float(rest.delivery_fee) if rest is not None else 0.0,
        'fee_taxable': bool(rest is not None and rest.delivery_fee_taxable),
        'free_delivery_minimum': float(rest.free_delivery_minimum) if rest is not None and rest.free_delivery_minimum is not None else None,
    }


def _print_owner(order):
    from .printing import get_restaurant_print_settings
    try:
        return get_restaurant_print_settings(order).get('owner')
    except Exception:
        return None


def _send_station_ticket(order, station, mark_reprint):
    """
    Send a station ticket straight to the station printer through the Print Client.
    Only when this restaurant's Print Client is running — otherwise the job would print
    nothing (or in a burst much later) and the page falls back to the browser print window.
    Returns {'sent', 'marked', 'unsure', 'no_client'}.
    """
    res = {'sent': False, 'marked': False, 'unsure': False, 'no_client': False}
    if order.status == 'cancelled':
        return res
    try:
        from .printing import reprint_station_ticket, print_client_connected, station_printed_before
        if not print_client_connected(_print_owner(order)):
            # Printed from the browser instead: mark it exactly as the queued copy would be
            res.update(_ticket_marks(order, station, mark_reprint), no_client=True)
            return res
        r = reprint_station_ticket(order, station, mark_reprint=mark_reprint)
        res.update(sent=bool(r.get('printed')), marked=bool(r.get('marked')), unsure=bool(r.get('unsure')))
    except Exception:
        logger.exception('Sending the %s ticket to the printer failed for order %s', station, order.pk)
    return res


_JOB_TYPE = {'kitchen': 'kot', 'bar': 'bot', 'buffet': 'buffet', 'service': 'service'}


def _ticket_marks(order, station, mark_reprint):
    """How a ticket must be marked: a copy of a ticket that really printed says "do not
    prepare again"; an explicit reprint of one that never printed says "check first"."""
    from .printing import station_printed_before
    printed = station_printed_before(order, _JOB_TYPE[station])
    if printed and mark_reprint is not False:
        return {'marked': True, 'unsure': False}
    if mark_reprint:
        return {'marked': True, 'unsure': True}
    return {'marked': False, 'unsure': False}


def _station_print_page(request, order, station, reprint):
    """
    The KOT/BOT/buffet/service Print and Reprint buttons POST here (so a refresh, a restored
    tab or another website can never print again); the job is sent, then the ticket page is
    shown with the result (post/redirect/get). A plain GET only shows the page: the browser
    print window opens by itself for a first print (the fallback used when automatic printing
    failed), never for a reprint.
    Returns a redirect for POST, else the extra template context.
    """
    key = f'print_res_{station}_{order.pk}'
    if request.method == 'POST':
        request.session[key] = _send_station_ticket(order, station, mark_reprint=True if reprint else None)
        return redirect(request.path)
    res = request.session.pop(key, None)
    # Footer totals for this station's items only (same as the printed ticket)
    mine = [i for i in order.order_items.all() if i.product and i.product.station == station]
    counts = {'station_item_count': len(mine), 'station_qty': sum(i.quantity for i in mine)}
    if res is None:
        marks = _ticket_marks(order, station, True if reprint else None)
        return {'is_reprint': marks['marked'], 'reprint_unsure': marks['unsure'],
                'sent_to_printer': False, 'send_attempted': False,
                'auto_browser_print': not reprint, **counts}
    return {
        **counts,
        'is_reprint': reprint or res['marked'],
        'reprint_unsure': res['unsure'],
        'sent_to_printer': res['sent'],
        'send_attempted': True,
        'print_client_missing': res['no_client'],
        # No Print Client running: this computer's print window is the only way to print
        'auto_browser_print': not res['sent'],
    }


def _receipt_print_page(request, payment):
    """
    Receipt Reprint button (POST): the copy goes straight to the receipt printer, marked
    "REPRINT - COPY" — when the Print Client is running. Then the receipt page is shown with
    the result. Returns a redirect for POST, else the extra template context.
    """
    key = f'print_res_receipt_{payment.pk}'
    if request.method == 'POST':
        res = {'sent': False, 'no_client': False}
        try:
            from .printing import auto_print_receipt, print_client_connected
            if not print_client_connected(_print_owner(payment.order)):
                res['no_client'] = True
            else:
                res['sent'] = bool(auto_print_receipt(payment, copy=True).get('receipt_printed'))
        except Exception:
            logger.exception('Web receipt reprint to the printer failed for payment %s', payment.pk)
        request.session[key] = res
        return redirect(request.path)
    res = request.session.pop(key, None)
    if res is None:
        return {'sent_to_printer': False, 'send_attempted': False}
    return {'sent_to_printer': res['sent'], 'send_attempted': True, 'print_client_missing': res['no_client']}


def _resolve_order_owner(order, request):
    """Return the restaurant owner for an order, safely handling delivery/pickup orders."""
    if order.table_info:
        return order.table_info.owner
    if order.restaurant_owner_id:
        return order.restaurant_owner
    if order.ordered_by and order.ordered_by.owner:
        return order.ordered_by.owner
    try:
        return get_owner_filter(request.user)
    except PermissionDenied:
        return None


@login_required
def scan_qr(request):
    """Web QR code scanner for dine-in ordering."""
    if validate_session_restaurant_id(request.session):
        return redirect('orders:select_table')
    return render(request, 'orders/scan_qr.html')


@require_restaurant_context
def select_table(request):
    """Customer selects table from available tables in restaurant"""
    # Validate restaurant from session (already validated by decorator)
    restaurant = validate_session_restaurant_id(request.session)
    
    # For staff users, get their assigned restaurant
    if request.user.is_authenticated and (
        request.user.is_customer_care() or 
        request.user.is_kitchen_staff() or 
        request.user.is_bar_staff() or 
        request.user.is_buffet_staff() or 
        request.user.is_service_staff() or 
        request.user.is_cashier()
    ):
        restaurant = request.user.get_owner()
        if restaurant:
            request.session['selected_restaurant_id'] = restaurant.id
            request.session['selected_restaurant_name'] = restaurant.restaurant_name
        else:
            messages.error(request, 'You are not assigned to any restaurant. Please contact your administrator.')
            return redirect('accounts:login')
    
    if request.method == 'POST':
        # Handle table selection from visual interface
        selected_table_id = request.POST.get('table_id')
        action = request.POST.get('action')  # 'add' or 'new' for occupied tables
        
        if selected_table_id:
            try:
                # Validate table_id is numeric
                selected_table_id = int(selected_table_id)
                
                # Get the table by ID and verify it belongs to the restaurant
                _owner = restaurant or get_owner_filter(request.user)
                if _owner is None:
                    raise TableInfo.DoesNotExist
                _tq = (
                    Q(owner=_owner) |
                    Q(restaurant__main_owner=_owner) |
                    Q(restaurant__branch_owner=_owner)
                )
                table = hide_marketplace_tables(TableInfo.objects.filter(_tq)).distinct().get(id=selected_table_id)
                
                # Store table selection regardless of availability
                request.session['selected_table'] = table.tbl_no
                request.session['selected_table_id'] = table.id
                # Choosing a table means dine-in: drop leftovers from an abandoned
                # delivery/pickup or add-to-order flow.
                request.session['order_type'] = 'dine-in'
                for key in ('delivery_address', 'delivery_phone', 'delivery_lat', 'delivery_lng', 'add_to_order_id', 'order_mode'):
                    request.session.pop(key, None)
                # Store the restaurant owner for this session
                if restaurant:
                    request.session['selected_restaurant_owner'] = restaurant.id
                
                if table.is_truly_available():
                    # Table available - proceed to menu
                    messages.success(request, f'Table {table.tbl_no} selected. You can now browse the menu.')
                    return redirect('restaurant:menu')
                else:
                    # Table occupied - handle action from modal
                    if action == 'add':
                        # Add to existing order
                        return redirect('orders:add_to_existing_order')
                    elif action == 'new':
                        # Create new order
                        request.session['cart'] = {}
                        request.session['order_mode'] = 'new'
                        messages.info(request, f'Creating new order at Table {table.tbl_no}')
                        return redirect('restaurant:menu')
                    else:
                        # No action selected (shouldn't happen)
                        messages.error(request, 'Please select an action.')
                        return redirect('orders:select_table')
                        
            except (ValueError, TypeError):
                messages.error(request, 'Invalid table selection.')
                logger.warning(f"Invalid table_id format: {request.POST.get('table_id')} from IP {get_client_ip(request)}")
            except TableInfo.DoesNotExist:
                messages.error(request, 'Invalid table selection. Please try again.')
    
    # Get all available tables for the restaurant
    available_tables = []
    _avail_owner = restaurant
    if not _avail_owner and request.user.is_authenticated:
        _avail_owner = get_owner_filter(request.user)
    if _avail_owner:
        _atq = (
            Q(owner=_avail_owner) |
            Q(restaurant__main_owner=_avail_owner) |
            Q(restaurant__branch_owner=_avail_owner)
        )
        available_tables = hide_marketplace_tables(TableInfo.objects.filter(_atq)).distinct().order_by('tbl_no')
    
    # Determine base template based on user role
    if request.user.is_authenticated:
        if request.user.is_cashier() or request.user.is_customer_care():
            base_template = 'cashier_base.html'
        else:
            base_template = 'base.html'
    else:
        base_template = 'base.html'
    
    context = {
        'available_tables': available_tables,
        'restaurant': restaurant,
        'restaurant_name': request.session.get('selected_restaurant_name', 'Restaurant'),
        'base_template': base_template,
    }
    return render(request, 'orders/select_table.html', context)


@require_restaurant_context
@require_table_selection
def browse_menu(request):
    """Browse menu and add items to cart"""
    # Session validated by decorators
    table_number = request.session['selected_table']
    restaurant = validate_session_restaurant_id(request.session)
    
    # Filter categories by restaurant
    try:
        _cat_owner = restaurant
        if not _cat_owner and request.user.is_authenticated:
            _cat_owner = get_owner_filter(request.user)
        if _cat_owner:
            _cq = (
                Q(owner=_cat_owner) |
                Q(restaurant__main_owner=_cat_owner) |
                Q(restaurant__branch_owner=_cat_owner)
            )
            categories = MainCategory.objects.filter(
                _cq, is_active=True,
            ).distinct().prefetch_related('subcategories__products').order_by('name')
        elif request.user.is_authenticated:
            owner_filter = get_owner_filter(request.user)
            if owner_filter is None:
                categories = MainCategory.objects.filter(is_active=True).prefetch_related(
                    'subcategories__products'
                ).order_by('name')
        else:
            categories = MainCategory.objects.none()
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')
    
    # Get and validate cart from session
    cart = request.session.get('cart', {})
    cart = validate_cart_data(cart)
    request.session['cart'] = cart  # Store validated cart back
    
    cart_count = 0
    cart_total = 0
    
    if cart:
        cart_count = sum(item.get('quantity', 0) for item in cart.values())
        cart_total = sum(
            float(item.get('price', 0)) * item.get('quantity', 0) 
            for item in cart.values()
        )
    
    context = {
        'categories': categories,
        'table_number': table_number,
        'cart': cart,
        'cart_count': cart_count,
        'cart_total': cart_total,
    }
    
    return render(request, 'orders/browse_menu.html', context)


@csrf_protect
@require_POST
@ajax_restaurant_required
def add_to_cart(request):
    """Add item to cart via AJAX"""
    order_type = request.session.get('order_type', 'dine-in')
    if 'selected_table' not in request.session and order_type not in ('delivery', 'pickup'):
        return JsonResponse({'success': False, 'message': 'Please select a table first.'})
    
    # Validate restaurant context
    restaurant = validate_session_restaurant_id(request.session)
    if not restaurant:
        return JsonResponse({'success': False, 'message': 'Restaurant context lost. Please scan QR code again.'})
    
    try:
        data = json.loads(request.body)
        product_id = data.get('product_id')
        quantity = int(data.get('quantity', 1))
        
        # Validate product_id
        try:
            product_id = int(product_id)
        except (ValueError, TypeError):
            logger.warning(f"Invalid product_id: {data.get('product_id')} from IP {get_client_ip(request)}")
            return JsonResponse({'success': False, 'message': 'Invalid product.'})
        
        # Validate quantity
        if quantity < 1 or quantity > 100:
            return JsonResponse({'success': False, 'message': 'Invalid quantity.'})
        
        # Get product and verify it belongs to this restaurant
        product = Product.objects.filter(
            _customer_product_q(request.session, restaurant),
            id=product_id,
            is_available=True,
        ).distinct().first()
        
        if not product:
            return JsonResponse({'success': False, 'message': 'Product not found or not available.'})
        
        # Get and validate cart
        cart = validate_cart_data(request.session.get('cart', {}))
        
        # Resolve promo once; get_current_price() will reuse the cache (no 2nd DB hit)
        _active_promo = product.get_active_promotion()
        product._active_promotion_cache = _active_promo
        current_price = product.get_current_price()
        has_promotion = _active_promo is not None

        if str(product_id) in cart:
            # Update existing item with current promotional pricing
            new_quantity = cart[str(product_id)]['quantity'] + quantity
            if new_quantity > 100:
                return JsonResponse({'success': False, 'message': 'Maximum quantity exceeded.'})

            # Update quantity and recalculate promotional pricing
            cart[str(product_id)].update({
                'quantity': new_quantity,
                'price': str(current_price),
                'original_price': str(product.price),
                'has_promotion': has_promotion,
            })
        else:
            # Add new item with promotional pricing
            cart[str(product_id)] = {
                'name': product.name[:200],  # Limit name length
                'price': str(current_price),
                'original_price': str(product.price),
                'has_promotion': has_promotion,
                'quantity': quantity,
                'image': product.get_image().url if product.get_image() else None,
            }
        
        request.session['cart'] = cart
        request.session.modified = True
        
        # Calculate cart totals
        cart_count = sum(item['quantity'] for item in cart.values())
        cart_total = sum(float(item['price']) * item['quantity'] for item in cart.values())
        
        return JsonResponse({
            'success': True,
            'message': f'{product.name} added to cart!',
            'cart_count': cart_count,
            'cart_total': cart_total,
        })
        
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'Invalid request data.'})
    except Exception as e:
        logger.error(f"Error in add_to_cart: {e}", exc_info=True)
        return JsonResponse({'success': False, 'message': 'An error occurred.'})


@csrf_protect
@require_POST
@ajax_restaurant_required
def remove_from_cart(request):
    """Remove item from cart via AJAX"""
    try:
        # Validate restaurant context to prevent cross-restaurant manipulation
        restaurant = validate_session_restaurant_id(request.session)
        if not restaurant:
            return JsonResponse({'success': False, 'message': 'Invalid session. Please select a restaurant.'})
        
        data = json.loads(request.body)
        product_id = str(data.get('product_id'))
        
        # Validate product_id is numeric
        try:
            int(product_id)
        except (ValueError, TypeError):
            return JsonResponse({'success': False, 'message': 'Invalid product ID.'})
        
        cart = request.session.get('cart', {})
        
        if product_id in cart:
            del cart[product_id]
            request.session['cart'] = cart
            request.session.modified = True
            
            # Calculate cart totals
            cart_count = sum(item['quantity'] for item in cart.values())
            cart_total = sum(float(item['price']) * item['quantity'] for item in cart.values())
            
            return JsonResponse({
                'success': True,
                'message': 'Item removed from cart.',
                'cart_count': cart_count,
                'cart_total': cart_total,
            })
        
        return JsonResponse({'success': False, 'message': 'Item not found in cart.'})
        
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'Invalid request data.'})
    except Exception as e:
        logger.error(f"Error in remove_from_cart: {e}", exc_info=True)
        return JsonResponse({'success': False, 'message': 'An error occurred.'})


@csrf_protect
@require_POST
@ajax_restaurant_required
def update_cart_quantity(request):
    """Update item quantity in cart via AJAX"""
    try:
        data = json.loads(request.body)
        product_id = str(data.get('product_id'))
        quantity = int(data.get('quantity'))
        
        if quantity <= 0:
            return JsonResponse({'success': False, 'message': 'Quantity must be greater than 0.'})
        
        if quantity > 100:
            return JsonResponse({'success': False, 'message': 'Maximum quantity is 100.'})
        
        # Validate product_id is numeric
        try:
            int(product_id)
        except ValueError:
            return JsonResponse({'success': False, 'message': 'Invalid product.'})
        
        # Validate restaurant context
        restaurant = validate_session_restaurant_id(request.session)
        if not restaurant:
            return JsonResponse({'success': False, 'message': 'Restaurant context lost.'})
        
        # Get product and verify it belongs to this restaurant
        product = Product.objects.filter(
            _customer_product_q(request.session, restaurant),
            id=product_id,
        ).distinct().first()
        
        if not product:
            return JsonResponse({'success': False, 'message': 'Product not found.'})

        # Get and validate cart
        cart = validate_cart_data(request.session.get('cart', {}))
        
        if product_id in cart:
            # Resolve promo once; get_current_price() will reuse the cache (no 2nd DB hit)
            _active_promo = product.get_active_promotion()
            product._active_promotion_cache = _active_promo
            current_price = product.get_current_price()
            cart[product_id].update({
                'quantity': quantity,
                'price': str(current_price),
                'original_price': str(product.price),
                'has_promotion': _active_promo is not None,
            })
            request.session['cart'] = cart
            request.session.modified = True
            
            # Calculate cart totals
            cart_count = sum(item['quantity'] for item in cart.values())
            cart_total = sum(float(item['price']) * item['quantity'] for item in cart.values())
            item_total = float(cart[product_id]['price']) * quantity
            
            return JsonResponse({
                'success': True,
                'cart_count': cart_count,
                'cart_total': cart_total,
                'item_total': item_total,
            })
        
        return JsonResponse({'success': False, 'message': 'Item not found in cart.'})
        
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'Invalid request data.'})
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'message': 'Invalid quantity.'})
    except Exception as e:
        logger.error(f"Error in update_cart_quantity: {e}", exc_info=True)
        return JsonResponse({'success': False, 'message': 'An error occurred.'})


@require_restaurant_context
@require_table_selection
def view_cart(request):
    """View cart contents"""
    # Get and validate cart
    cart = validate_cart_data(request.session.get('cart', {}))
    request.session['cart'] = cart  # Store validated cart back
    
    if not cart:
        messages.info(request, 'Your cart is empty.')
        return redirect('restaurant:menu')
    
    # Calculate totals
    cart_items = []
    cart_total = 0
    
    for product_id, item in cart.items():
        item_total = float(item['price']) * item['quantity']
        cart_total += item_total
        cart_items.append({
            'product_id': product_id,
            'name': item['name'],
            'price': float(item['price']),
            'quantity': item['quantity'],
            'total': item_total,
            'image': item.get('image'),
        })
    
    # Tax, delivery fee and total exactly as the order will be charged
    preview = _checkout_preview(request, cart_total, request.session.get('order_type', 'dine-in'))

    # Determine base template based on user role
    if request.user.is_authenticated:
        if request.user.is_cashier() or request.user.is_customer_care():
            base_template = 'cashier_base.html'
        else:
            base_template = 'base.html'
    else:
        base_template = 'base.html'
    
    context = {
        'cart_items': cart_items,
        'cart_total': cart_total,
        **preview,
        'table_number': request.session.get('selected_table', ''),
        'order_type': request.session.get('order_type', 'dine-in'),
        'delivery_address': request.session.get('delivery_address', ''),
        'base_template': base_template,
    }

    return render(request, 'orders/view_cart.html', context)

@login_required
@require_restaurant_context
@require_table_selection
def place_order(request):
    """Place order from cart - handles both new orders and adding to existing"""
    if request.user.is_authenticated and not request.user.is_customer() and not request.user.has_feature('place_orders'):
        messages.error(request, "You don't have permission to place orders.")
        return redirect('restaurant:menu')

    # Roles whose staff can be "ordered for" by a cashier (defined once — used in both POST and GET)
    _STAFF_ROLES_FOR_ENTRY = ['customer_care', 'kitchen', 'bar', 'buffet', 'service']

    # Validate cart
    cart = validate_cart_data(request.session.get('cart', {}))
    request.session['cart'] = cart

    if not cart:
        messages.error(request, 'Your cart is empty.')
        return redirect('restaurant:menu')
    
    # Check if we're adding to existing order
    add_to_order_id = request.session.get('add_to_order_id')
    
    if add_to_order_id:
        # Adding to existing order - process immediately
        return handle_add_to_existing_order(request, add_to_order_id, cart)
    
    # Creating new order - continue with normal flow
    order_type_session = request.session.get('order_type', 'dine-in')
    is_remote_order = order_type_session in ('delivery', 'pickup')

    if request.method == 'POST':
        form = OrderForm(request.POST)
        if form.is_valid() and request.user.is_customer() and _duplicate_checkout(request, cart):
            # Same cart submitted twice within seconds (double tap): place it once
            messages.info(request, 'Your order is already being placed. Please wait a moment.')
            return redirect('orders:my_orders' if request.user.is_customer() else 'orders:select_table')
        # Staff meal (owner/manager, or cashier/customer care with the permission): checked
        # before anything is written, so a mistake keeps the cart and shows the message
        staff_meal_info = None
        if form.is_valid() and request.POST.get('staff_meal') == 'on' and not request.user.is_customer():
            from django.core.exceptions import ValidationError as _VE
            from .staff_meals import parse_staff_meal
            try:
                staff_meal_info = parse_staff_meal({
                    'staff_id': request.POST.get('staff_meal_staff', ''),
                    'staff_name': request.POST.get('staff_meal_name', ''),
                    'staff_role': request.POST.get('staff_meal_role', ''),
                    'approved_by': request.POST.get('staff_meal_approved_by', ''),
                }, request.user)
            except _VE as e:
                messages.error(request, e.messages[0])
                return redirect('orders:place_order')
        _pay_status = 'staff_meal' if staff_meal_info else 'unpaid'
        if form.is_valid():
            try:
                with transaction.atomic():
                    # Get current restaurant from validated session
                    current_restaurant = validate_session_restaurant_id(request.session)

                    # For staff users, use their assigned restaurant
                    if request.user.is_customer_care() or request.user.is_kitchen_staff() or request.user.is_bar_staff() or request.user.is_buffet_staff() or request.user.is_service_staff() or request.user.is_cashier():
                        current_restaurant = request.user.get_owner()
                        if not current_restaurant:
                            messages.error(request, 'You are not assigned to any restaurant. Please contact your administrator.')
                            return redirect('orders:select_table')

                    if not current_restaurant:
                        messages.error(request, 'Restaurant context not found. Please scan QR code again.')
                        return redirect('orders:select_table')

                    # Sanitize special instructions
                    special_instructions = sanitize_special_instructions(
                        form.cleaned_data['special_instructions']
                    )

                    # Cashier entering on behalf of another staff member
                    _order_placed_by = request.user
                    _order_entered_by = None
                    if request.user.is_cashier():
                        entered_for_id = request.POST.get('entered_for_id', '').strip()
                        if entered_for_id:
                            try:
                                _cc_owner = request.user.get_owner()
                                _cc_user = User.objects.get(
                                    id=entered_for_id,
                                    role__name__in=_STAFF_ROLES_FOR_ENTRY,
                                    owner=_cc_owner,
                                    is_active=True,
                                )
                                _order_placed_by = _cc_user
                                _order_entered_by = request.user
                            except (User.DoesNotExist, ValueError, TypeError):
                                pass

                    if is_remote_order:
                        # Delivery / Pickup — no table required
                        delivery_address = request.session.get('delivery_address', '')
                        delivery_phone = request.session.get('delivery_phone', '')

                        rest_obj = _remote_restaurant_for(current_restaurant)
                        if request.user.is_customer():
                            if not rest_obj or not rest_obj.allow_remote_orders or not rest_obj.is_active:
                                _checkout_failed(request, cart)
                                messages.error(request, 'This restaurant is not accepting delivery or pickup orders right now.')
                                return redirect('restaurant:browse_restaurants')
                            if order_type_session == 'delivery' and not (delivery_address.strip() and delivery_phone.strip()):
                                _checkout_failed(request, cart)
                                messages.error(request, 'Please enter your delivery address and phone number.')
                                return redirect('restaurant:delivery_info', restaurant_id=rest_obj.id)
                        remote_tax_rate = Decimal(str(rest_obj.tax_rate)) if rest_obj else Decimal(str(getattr(current_restaurant, 'tax_rate', None) or Decimal('0.08')))

                        order = Order.objects.create(
                            order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}",
                            table_info=None,
                            ordered_by=_order_placed_by,
                            entered_by=_order_entered_by,
                            special_instructions=special_instructions,
                            status='pending',
                            order_type=order_type_session,
                            restaurant_owner=current_restaurant,
                            payment_status=_pay_status,
                            delivery_address=delivery_address,
                            delivery_phone=delivery_phone,
                            delivery_lat=Decimal(request.session['delivery_lat']) if order_type_session == 'delivery' and request.session.get('delivery_lat') else None,
                            delivery_lng=Decimal(request.session['delivery_lng']) if order_type_session == 'delivery' and request.session.get('delivery_lng') else None,
                        )
                        table = None
                    else:
                        # Dine-in — table is required
                        table_number, _ = validate_session_table(request.session, current_restaurant)
                        if not table_number:
                            messages.error(request, 'Invalid table selection.')
                            return redirect('orders:select_table')

                        table = _session_table(request, current_restaurant)
                        if not table:
                            messages.error(request, f'Table {table_number} not found in {current_restaurant.restaurant_name}.')
                            return redirect('orders:select_table')

                        order = Order.objects.create(
                            order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}",
                            table_info=table,
                            ordered_by=_order_placed_by,
                            entered_by=_order_entered_by,
                            special_instructions=special_instructions,
                            status='pending',
                            order_type='dine-in',
                            payment_status=_pay_status,   # a staff meal never occupies the table
                        )

                    # Create order items - verify each product belongs to restaurant
                    total_amount = Decimal('0')
                    for product_id, item in cart.items():
                        product = Product.objects.select_for_update(of=('self',)).filter(
                            _customer_product_q(request.session, current_restaurant),
                            id=product_id,
                        ).first()

                        if not product:
                            raise Exception(f'Product not available')

                        # SECURITY: always re-fetch the authoritative price from the database.
                        unit_price_paid = product.get_current_price()

                        # Create order item with authoritative price
                        _line = OrderItem.objects.create(
                            order=order,
                            product=product,
                            quantity=item['quantity'],
                            unit_price=unit_price_paid
                        )

                        # Stock: never below 0 — the line remembers what it really took
                        take_for_item(_line)

                        total_amount += unit_price_paid * item['quantity']   # exact money, no floats

                    # Update order total — include tax and (for delivery) the restaurant's delivery fee
                    food_subtotal = total_amount
                    if is_remote_order:
                        tax_rate = remote_tax_rate
                        if order_type_session == 'delivery' and rest_obj is not None:
                            order.delivery_fee, order.delivery_fee_taxed = rest_obj.delivery_fee_for(food_subtotal)
                    else:
                        tax_rate = table.get_tax_rate()
                    order.total_amount = Order.compute_total(
                        food_subtotal, tax_rate, order.delivery_fee, order.delivery_fee_taxed
                    )
                    if staff_meal_info:
                        # Staff are not charged: the meal is worth its menu price (no tax, no fee)
                        from .staff_meals import record_staff_meal, staff_meal_value
                        order.delivery_fee, order.delivery_fee_taxed = Decimal('0.00'), False
                        order.total_amount = staff_meal_value(food_subtotal)
                        record_staff_meal(order, staff_meal_info, request.user)
                    order.save()
                    # --- transaction ends here, order is committed to DB ---

                # Log the order placement (outside transaction so it never breaks order)
                table_ref = table.tbl_no if table else order_type_session
                try:
                    log_security_event(
                        event_type='order_placed',
                        user=request.user,
                        description=f"Order {order.order_number} placed ({table_ref})",
                        ip_address=get_client_ip(request),
                        extra_data={
                            'order_id': order.id,
                            'order_number': order.order_number,
                            'table': table_ref,
                            'total': str(total_amount),
                            'items_count': len(cart)
                        }
                    )
                except Exception as log_err:
                    logger.warning(f"Audit log failed (non-critical): {log_err}")

                # Send real-time notifications (non-blocking - failures won't break order)
                try:
                    restaurant_id = current_restaurant.id
                    _ws_send_on_commit(
                        f'restaurant_{restaurant_id}',
                        {
                            'type': 'new_order',
                            'order_id': str(order.id),
                            'order_number': order.order_number,
                            'table_number': str(table_ref),
                            'customer_name': _order_placed_by.get_full_name() or _order_placed_by.username,
                            'items_count': len(cart),
                            'total_amount': str(total_amount),
                            'message': f'New order #{order.order_number} ({table_ref})',
                            'timestamp': order.created_at.isoformat()
                        }
                    )

                    _ws_send_on_commit(
                        f'order_{order.id}',
                        {
                            'type': 'order_status_update',
                            'order_id': str(order.id),
                            'status': order.status,
                            'status_display': order.get_status_display(),
                            'message': 'Order placed successfully! Kitchen will start preparing your order soon.',
                            'updated_by': request.user.get_full_name() or request.user.username,
                            'timestamp': order.created_at.isoformat()
                        }
                    )
                except Exception as ws_error:
                    # WebSocket notification failure shouldn't break order placement
                    logger.warning(f"WebSocket notification failed (non-critical): {ws_error}")

                try:
                    from orders.push import notify_new_order
                    notify_new_order(order)
                except Exception as push_error:
                    logger.warning(f"New-order push failed (non-critical): {push_error}")

                # Clear cart. Keep table for dine-in (allows adding more items); clear remote order state.
                del request.session['cart']
                if is_remote_order:
                    for key in ('order_type', 'delivery_address', 'delivery_phone', 'delivery_lat', 'delivery_lng'):
                        request.session.pop(key, None)
                request.session.modified = True

                # ✨ SERVER-SIDE AUTO-PRINT (NO BROWSER DIALOG!)
                print_result = {}
                try:
                    logger.info(f"Starting auto_print_order for Order #{order.order_number}")
                    logger.debug(f"Order ID: {order.id}, Table: {order.table_info.tbl_no if order.table_info else 'N/A'}")
                    print_result = auto_print_order(order)
                    logger.info(f"Print result: {print_result}")
                    if print_result.get('kot_printed'):
                        messages.success(request, '🖨️ KOT printed automatically!')
                    if print_result.get('bot_printed'):
                        messages.success(request, '🖨️ BOT printed automatically!')
                    if print_result.get('buffet_printed'):
                        messages.success(request, '🖨️ BUFFET printed automatically!')
                    if print_result.get('service_printed'):
                        messages.success(request, '🖨️ SERVICE printed automatically!')
                    for error in print_result.get('errors', []):
                        messages.warning(request, f'Print warning: {error}')
                except Exception as e:
                    # Print error doesn't stop order processing
                    messages.warning(request, 'Auto-print unavailable. Order was placed successfully.')
                    logger.exception(f"Auto-print exception for Order #{order.order_number}: {str(e)}")

                # Check if order has kitchen, bar, buffet, or service items for browser fallback
                # Fetch items once with product to avoid 4 separate queries
                order_item_stations = {
                    item.product.station
                    for item in order.order_items.select_related('product').all()
                    if item.product
                }
                has_kitchen_items = 'kitchen' in order_item_stations
                has_bar_items = 'bar' in order_item_stations
                has_buffet_items = 'buffet' in order_item_stations
                has_service_items = 'service' in order_item_stations

                # Store order ID and browser print flags (fallback if server print fails)
                request.session['new_order_id'] = order.id
                # Browser print window ONLY as a fallback when the silent print cannot come out:
                # the server print failed, or this restaurant's Print Client is not running.
                # Otherwise the ticket printed twice and a printer-choice window popped up.
                try:
                    from orders.printing import print_client_connected
                    _client_ok = print_client_connected(_print_owner(order))
                except Exception:
                    _client_ok = True
                _fallback = lambda key: (not _client_ok) or not print_result.get(key)
                request.session['print_kot'] = (has_kitchen_items and current_restaurant.auto_print_kot
                                                and _fallback('kot_printed'))
                request.session['print_bot'] = (has_bar_items and current_restaurant.auto_print_bot
                                                and _fallback('bot_printed'))
                request.session['print_buffet'] = (has_buffet_items and current_restaurant.auto_print_buffet
                                                   and _fallback('buffet_printed'))
                request.session['print_service'] = (has_service_items and current_restaurant.auto_print_service
                                                    and _fallback('service_printed'))
                if not _client_ok:
                    # The confirmation page prints these from the browser now; their queued
                    # originals would print again when the Print Client comes back.
                    _browser = [t for t, flag in (('kot', 'print_kot'), ('bot', 'print_bot'))
                                if request.session.get(flag)]
                    if _browser:
                        try:
                            from orders.printing import mark_queued_tickets_check_first
                            mark_queued_tickets_check_first(order, _browser)
                        except Exception:
                            logger.exception('Could not mark queued tickets of order %s', order.pk)

                messages.success(request, f'Order {order.order_number} placed successfully!')
                return redirect('orders:order_confirmation', order_id=order.id)
                    
            except Exception as e:
                logger.error(f'Error placing order: {str(e)} | type={type(e).__name__}', exc_info=True)
                _checkout_failed(request, cart)
                messages.error(request, 'Error placing order. Please try again.')
                return redirect('orders:view_cart')
    else:
        form = OrderForm()
    
    # Calculate cart total for display
    cart_total = sum(float(item['price']) * item['quantity'] for item in cart.values())
    # Display copy with per-line totals (never written back to the session cart)
    cart_display = {pid: {**item, 'total': float(item['price']) * item['quantity']} for pid, item in cart.items()}

    # Tax, delivery fee and total exactly as the order will be charged
    preview = _checkout_preview(request, cart_total, order_type_session)

    # Determine base template based on user role
    if request.user.is_cashier() or request.user.is_customer_care():
        base_template = 'cashier_base.html'
    else:
        base_template = 'base.html'

    # Cashier-only: list all staff who can have an order entered on their behalf.
    # Scoped to the same tenant (owner) as the cashier — cross-restaurant access
    # is impossible because each restaurant's staff has a different owner FK.
    customer_care_staff = []
    if request.user.is_cashier():
        _cashier_owner = request.user.get_owner()
        if _cashier_owner:
            _staff_qs = User.objects.filter(
                owner=_cashier_owner,
                role__name__in=_STAFF_ROLES_FOR_ENTRY,
                is_active=True,
            ).exclude(id=request.user.id).values('id', 'first_name', 'last_name', 'username', 'role__name')
            customer_care_staff = [
                {**s, 'role_display': s['role__name'].replace('_', ' ').title()}
                for s in _staff_qs
            ]

    context = {
        'form': form,
        'cart': cart_display,
        'cart_total': cart_total,
        **preview,
        'table_number': request.session.get('selected_table', ''),
        'order_type': order_type_session,
        'delivery_address': request.session.get('delivery_address', ''),
        'is_remote_order': is_remote_order,
        'base_template': base_template,
        'customer_care_staff': customer_care_staff,
    }
    # Staff meal option (owner/manager always; cashier/customer care with the permission)
    from .staff_meals import can_record_staff_meal, staff_choices
    if can_record_staff_meal(request.user):
        context['can_staff_meal'] = True
        context['staff_meal_choices'] = staff_choices(request.user)

    return render(request, 'orders/place_order.html', context)

@login_required
def order_confirmation(request, order_id):
    """Order confirmation page"""
    if request.user.is_owner() or request.user.is_manager() or request.user.is_cashier():
        # Staff can view any order — verify it belongs to their restaurant
        order = get_object_or_404(Order.objects.prefetch_related('order_items__product'), id=order_id)
        order_owner = order.get_owner()
        user_owner = request.user.get_owner()
        if order_owner is None or user_owner is None or order_owner != user_owner:
            from django.http import Http404
            raise Http404
    else:
        order = get_object_or_404(
            Order.objects.prefetch_related('order_items__product'),
            Q(ordered_by=request.user) | Q(entered_by=request.user),
            id=order_id,
        )

    # Check if we should auto-print KOT and/or BOT
    should_auto_print_kot = request.session.pop('print_kot', False)
    should_auto_print_bot = request.session.pop('print_bot', False)
    new_order_id = request.session.pop('new_order_id', None)

    # Fetch items once using the prefetch cache — no additional DB hits
    items = list(order.order_items.all())
    stations = {item.product.station for item in items if item.product}
    has_kitchen_items = 'kitchen' in stations
    has_bar_items = 'bar' in stations
    
    # Determine if auto-print should trigger (for popup windows)
    auto_print_kot = should_auto_print_kot and new_order_id == order.id and has_kitchen_items
    auto_print_bot = should_auto_print_bot and new_order_id == order.id and has_bar_items
    
    # Determine base template based on user role
    if request.user.is_cashier() or request.user.is_customer_care():
        base_template = 'cashier_base.html'
    else:
        base_template = 'base.html'
    
    context = {
        'order': order,
        'has_kitchen_items': has_kitchen_items,
        'has_bar_items': has_bar_items,
        'should_print_kot': auto_print_kot,  # For auto-print popup
        'should_print_bot': auto_print_bot,  # For auto-print popup
        'base_template': base_template,
    }
    
    return render(request, 'orders/order_confirmation.html', context)

@login_required
def my_orders(request):
    """View user's orders - customers see restaurant-specific, customer care sees all their orders"""
    # Get current restaurant from session
    selected_restaurant_id = request.session.get('selected_restaurant_id')
    restaurant = None
    
    if selected_restaurant_id:
        try:
            # Support all owner types: owner, main_owner, branch_owner
            restaurant = User.objects.get(
                id=selected_restaurant_id,
                role__name__in=['owner', 'main_owner', 'branch_owner']
            )
        except User.DoesNotExist:
            restaurant = None
    
    # Filter orders by user type
    orders_query = Order.objects.filter(ordered_by=request.user)
    
    if request.user.is_customer() and restaurant:
        # Show orders from current restaurant + all remote orders (delivery/pickup have no table)
        orders_query = orders_query.filter(
            Q(table_info__owner=restaurant) |
            Q(table_info__restaurant__main_owner=restaurant) |
            Q(table_info__restaurant__branch_owner=restaurant) |
            Q(table_info__isnull=True)
        )
    elif request.user.is_customer() and request.user.owner:
        # For legacy customers tied to specific restaurant + remote orders
        orders_query = orders_query.filter(
            Q(table_info__owner=request.user.owner) |
            Q(table_info__restaurant__main_owner=request.user.owner) |
            Q(table_info__restaurant__branch_owner=request.user.owner) |
            Q(table_info__isnull=True)
        )
    elif request.user.is_customer_care():
        # For customer care users, show only their orders from their assigned restaurant
        try:
            owner_filter = get_owner_filter(request.user)
            if owner_filter:
                orders_query = orders_query.filter(
                    Q(table_info__owner=owner_filter) |
                    Q(table_info__restaurant__main_owner=owner_filter) |
                    Q(table_info__restaurant__branch_owner=owner_filter) |
                    (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                    (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
                )
            # If no restaurant assignment, show all their orders
        except PermissionDenied:
            # If no restaurant access, show all their orders
            pass
    
    orders = orders_query.select_related(
        'table_info', 'table_info__owner', 'confirmed_by'
    ).prefetch_related('order_items__product').order_by('-created_at')
    orders = hide_closed(orders, request.user)  # closed bills after X hours (restaurant switch)

    active_statuses = {'pending', 'confirmed', 'preparing', 'ready'}

    # Count active orders across ALL pages for the badge
    total_active_count = orders.filter(status__in=active_statuses).count()

    paginator = Paginator(orders, 10)
    page_obj = paginator.get_page(request.GET.get('page', 1))

    context = {
        'orders': page_obj,
        'page_obj': page_obj,
        'active_count': total_active_count,
        'restaurant_name': request.session.get('selected_restaurant_name', 'Restaurant'),
        'current_restaurant': restaurant,
        'is_customer_care': request.user.is_customer_care(),
    }

    return render(request, 'orders/my_orders.html', context)

@login_required
def order_detail(request, order_id):
    """View order details with tracking information"""
    # Allow staff with restaurant-level access to view any order from their restaurant
    _order_qs = Order.objects.prefetch_related('order_items__product')
    if (request.user.is_customer_care() or request.user.is_cashier() or
            request.user.is_owner() or request.user.is_main_owner() or
            request.user.is_branch_owner() or request.user.is_manager() or
            request.user.is_kitchen_staff()):
        owner = get_owner_filter(request.user)
        _oq_ord = (
            Q(table_info__owner=owner) |
            Q(table_info__restaurant__main_owner=owner) |
            Q(table_info__restaurant__branch_owner=owner) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
        )
        order = get_object_or_404(_order_qs.filter(_oq_ord), id=order_id)
    else:
        # Regular customers can only view their own orders
        order = get_object_or_404(_order_qs, id=order_id, ordered_by=request.user)
    
    is_remote_order = order.order_type in ('delivery', 'pickup')

    # Build progress steps based on order type
    if order.order_type == 'delivery':
        status_progress = [
            {'status': 'pending',          'label': 'Order Placed',    'icon': 'bi-receipt',        'description': 'Your order has been received'},
            {'status': 'confirmed',        'label': 'Confirmed',        'icon': 'bi-check-circle',   'description': 'Restaurant confirmed your order'},
            {'status': 'preparing',        'label': 'Being Prepared',   'icon': 'bi-hourglass-split','description': 'Kitchen is cooking your order'},
            {'status': 'out_for_delivery', 'label': 'Out for Delivery', 'icon': 'bi-bicycle',        'description': 'Your order is on the way'},
            {'status': 'delivered',        'label': 'Delivered',        'icon': 'bi-check2-all',     'description': 'Order delivered successfully'},
        ]
    elif order.order_type == 'pickup':
        status_progress = [
            {'status': 'pending',   'label': 'Order Placed',       'icon': 'bi-receipt',       'description': 'Your order has been received'},
            {'status': 'confirmed', 'label': 'Confirmed',           'icon': 'bi-check-circle',  'description': 'Restaurant confirmed your order'},
            {'status': 'preparing', 'label': 'Being Prepared',      'icon': 'bi-hourglass-split','description': 'Kitchen is preparing your order'},
            {'status': 'ready',     'label': 'Ready for Pickup',    'icon': 'bi-bag-check',     'description': 'Come pick up your order now'},
            {'status': 'served',    'label': 'Picked Up',           'icon': 'bi-check2-all',    'description': 'Order picked up successfully'},
        ]
    else:
        status_progress = [
            {'status': 'pending',   'label': 'Order Placed',  'icon': 'bi-receipt',        'description': 'Your order has been received'},
            {'status': 'confirmed', 'label': 'Confirmed',      'icon': 'bi-check-circle',   'description': 'Order confirmed by staff'},
            {'status': 'preparing', 'label': 'Preparing',      'icon': 'bi-hourglass-split','description': 'Kitchen is preparing your order'},
            {'status': 'ready',     'label': 'Ready',          'icon': 'bi-bell',           'description': 'Your order is ready to be served'},
            {'status': 'served',    'label': 'Served',         'icon': 'bi-check2-all',     'description': 'Enjoy your meal!'},
        ]

    if order.order_type == 'delivery':
        status_order = ['pending', 'confirmed', 'preparing', 'out_for_delivery', 'delivered']
    else:
        status_order = ['pending', 'confirmed', 'preparing', 'ready', 'served']
    try:
        current_step = status_order.index(order.status)
        completed_steps = current_step + 1 if order.status != 'cancelled' else 0
    except ValueError:
        current_step = -1
        completed_steps = 0

    payment_progress = {
        'unpaid':  {'label': 'Payment Pending',   'icon': 'bi-credit-card',         'class': 'warning'},
        'partial': {'label': 'Partial Payment',   'icon': 'bi-credit-card-2-front', 'class': 'info'},
        'paid':    {'label': 'Payment Complete',  'icon': 'bi-check-circle-fill',   'class': 'success'},
    }

    # Bill request only makes sense for dine-in orders at a table
    pending_bill_request = None
    if order.table_info and not is_remote_order and request.user.is_customer():
        pending_bill_request = BillRequest.objects.filter(
            table_info=order.table_info,
            status='pending'
        ).first()

    if request.user.is_authenticated:
        if request.user.is_cashier() or request.user.is_customer_care():
            base_template = 'cashier_base.html'
        else:
            base_template = 'base.html'
    else:
        base_template = 'base.html'

    context = {
        'order': order,
        'is_remote_order': is_remote_order,
        'status_progress': status_progress,
        'current_step': current_step,
        'completed_steps': completed_steps,
        'payment_info': payment_progress.get(order.payment_status, payment_progress['unpaid']),
        'is_cancelled': order.status == 'cancelled',
        'pending_bill_request': pending_bill_request,
        'base_template': base_template,
    }
    from .feedback import can_rate
    from .models_feedback import OrderRating
    context['rating'] = OrderRating.objects.filter(order=order).first()
    context['can_rate'] = context['rating'] is None and can_rate(order, request.user)
    # Customer's own unpaid order at a restaurant that takes mobile money online
    context['can_pay_mobile'] = False
    if request.user.is_customer() and order.payment_status != 'paid' and order.status not in (
            'cancelled', 'customer_refused', 'kitchen_error', 'quality_issue', 'wasted'):
        from cashier.mobile_money import PROVIDER_CURRENCIES, account_for_owner, restaurant_currency
        from .push import _restaurant_owner
        _owner = _restaurant_owner(order)
        _acc = account_for_owner(_owner) if _owner else None
        context['can_pay_mobile'] = bool(_acc and _acc.allow_customer_payments and
                                         restaurant_currency(_acc.owner) in PROVIDER_CURRENCIES[_acc.provider])

    return render(request, 'orders/order_detail.html', context)

@login_required
def track_order(request, order_number):
    """Track order by order number - for customer use"""
    order = get_object_or_404(
        Order,
        Q(ordered_by=request.user) | Q(entered_by=request.user),
        order_number=order_number,
    )
    
    # Redirect to the detailed order tracking view
    return redirect('orders:order_detail', order_id=order.id)

@login_required
def order_list(request):
    """Order list with role-based filtering"""
    if not request.user.has_feature('view_orders'):
        from django.contrib import messages
        messages.error(request, "You don't have permission to view orders.")
        return redirect('restaurant:home')
    # Customer care users can only see their own orders
    if request.user.is_customer_care():
        orders = Order.objects.filter(ordered_by=request.user)
    else:
        # Filter by restaurant owner - each owner/staff sees only their restaurant's orders
        owner_filter = get_owner_filter(request.user)
        if owner_filter:
            orders = Order.objects.filter(
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            ).distinct()
        else:
            # Only system admin (no owner) can see all orders
            orders = Order.objects.all()
    
    # Order by most recent first
    orders = orders.select_related('table_info', 'ordered_by').prefetch_related('order_items__product').order_by('-created_at')
    orders = hide_closed(orders, request.user)  # closed bills after X hours (restaurant switch)
    
    context = {
        'orders': orders,
        'is_customer_care': request.user.is_customer_care(),
    }
    
    return render(request, 'orders/order_list.html', context)

@login_required
def create_order(request):
    """Placeholder for create order - redirect to table selection"""
    return redirect('orders:select_table')

def _local_day_range(day=None):
    """[start, end) aware datetimes of a local calendar day (default: today in the current
    time zone, settings.TIME_ZONE). Exactly the rows `created_at__date=day` matches with
    USE_TZ=True, but as a range the created_at index can serve."""
    from datetime import datetime as _dt, time as _time, timedelta as _td
    if day is None:
        day = timezone.localtime(timezone.now()).date()
    start = timezone.make_aware(_dt.combine(day, _time.min))
    end = timezone.make_aware(_dt.combine(day + _td(days=1), _time.min))
    return start, end


@login_required
def kitchen_dashboard(request):
    """Kitchen staff dashboard to manage orders"""
    if not request.user.has_feature('kitchen_dashboard'):
        messages.error(request, 'Access denied. Kitchen dashboard access required.')
        return redirect('restaurant:home')
    
    # Get filter parameters
    status_filter = request.GET.get('status', 'pending')
    
    # Base queryset filtered by owner
    try:
        owner_filter = get_owner_filter(request.user)
        base_queryset = Order.objects.select_related('table_info', 'ordered_by__role', 'confirmed_by').prefetch_related('order_items__product')
        
        if owner_filter:
            # Filter orders where the customer belongs to the same owner as kitchen staff
            base_queryset = base_queryset.filter(
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
        # If administrator or no owner filter, show all orders

    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')

    # Only include orders that have at least one kitchen item (DB-level filter, no N+1)
    base_queryset = base_queryset.filter(order_items__product__station='kitchen').distinct()

    # Filter to today's orders only — local (EAT) midnight to midnight, so midnight-to-3am
    # orders aren't lost; a plain range on created_at can use its index (__date cannot).
    _day_start, _day_end = _local_day_range()
    base_queryset = base_queryset.filter(created_at__gte=_day_start, created_at__lt=_day_end)

    # Get orders by status
    pending_orders = base_queryset.filter(status='pending').order_by('-created_at')
    confirmed_orders = base_queryset.filter(status='confirmed').order_by('-created_at')
    preparing_orders = base_queryset.filter(status='preparing').order_by('-created_at')
    ready_orders = base_queryset.filter(status='ready').order_by('-created_at')
    served_orders_qs = base_queryset.filter(status='served').order_by('-created_at')

    # Paginate served orders (20 per page)
    served_paginator = Paginator(served_orders_qs, 20)
    served_page = served_paginator.get_page(request.GET.get('served_page', 1))

    # Resolve owner_id for WebSocket connection (kitchen staff connect to their owner's channel)
    _ws_owner_id = owner_filter.id if owner_filter else (request.user.id if request.user.is_owner() or request.user.is_main_owner() else None)

    context = {
        'pending_orders': pending_orders,
        'confirmed_orders': confirmed_orders,
        'preparing_orders': preparing_orders,
        'ready_orders': ready_orders,
        'served_orders': served_page,
        'pending_count': pending_orders.count(),
        'confirmed_count': confirmed_orders.count(),
        'preparing_count': preparing_orders.count(),
        'ready_count': ready_orders.count(),
        'served_count': served_paginator.count,
        'status_choices': Order.STATUS_CHOICES,
        'ws_owner_id': _ws_owner_id,
    }

    return render(request, 'orders/kitchen_dashboard.html', context)

@login_required
def bar_dashboard(request):
    """Bar staff dashboard to manage bar orders"""
    if not request.user.has_feature('bar_dashboard'):
        messages.error(request, 'Access denied. Bar dashboard access required.')
        return redirect('restaurant:home')

    # Get filter parameters
    status_filter = request.GET.get('status', 'pending')

    try:
        owner_filter = get_owner_filter(request.user)
        base_queryset = Order.objects.select_related('table_info', 'ordered_by__role', 'confirmed_by').prefetch_related('order_items__product')
        if owner_filter:
            base_queryset = base_queryset.filter(
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')

    # Only include orders that have at least one bar item (DB-level filter, no N+1)
    base_queryset = base_queryset.filter(order_items__product__station='bar').distinct()

    # Filter to today's orders only — local (EAT) midnight to midnight, so midnight-to-3am
    # orders aren't lost; a plain range on created_at can use its index (__date cannot).
    _day_start, _day_end = _local_day_range()
    base_queryset = base_queryset.filter(created_at__gte=_day_start, created_at__lt=_day_end)

    # Get orders by status
    pending_orders = base_queryset.filter(status='pending').order_by('-created_at')
    confirmed_orders = base_queryset.filter(status='confirmed').order_by('-created_at')
    preparing_orders = base_queryset.filter(status='preparing').order_by('-created_at')
    ready_orders = base_queryset.filter(status='ready').order_by('-created_at')
    served_orders_qs = base_queryset.filter(status='served').order_by('-created_at')

    # Paginate served orders (20 per page)
    served_paginator = Paginator(served_orders_qs, 20)
    served_page = served_paginator.get_page(request.GET.get('served_page', 1))

    context = {
        'pending_orders': pending_orders,
        'confirmed_orders': confirmed_orders,
        'preparing_orders': preparing_orders,
        'ready_orders': ready_orders,
        'served_orders': served_page,
        'pending_count': pending_orders.count(),
        'confirmed_count': confirmed_orders.count(),
        'preparing_count': preparing_orders.count(),
        'ready_count': ready_orders.count(),
        'served_count': served_paginator.count,
        'status_choices': Order.STATUS_CHOICES,
    }
    return render(request, 'orders/bar_dashboard.html', context)

@login_required
def buffet_dashboard(request):
    """Buffet staff dashboard to manage buffet orders"""
    if not request.user.has_feature('buffet_dashboard'):
        messages.error(request, 'Access denied. Buffet dashboard access required.')
        return redirect('restaurant:home')

    # Get filter parameters
    status_filter = request.GET.get('status', 'pending')

    try:
        owner_filter = get_owner_filter(request.user)
        base_queryset = Order.objects.select_related('table_info', 'ordered_by__role', 'confirmed_by').prefetch_related('order_items__product')
        
        # Filter by owner
        if owner_filter:
            base_queryset = base_queryset.filter(
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )

        # Filter to only include orders with buffet items (database-level)
        base_queryset = base_queryset.filter(order_items__product__station='buffet').distinct()
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')

    # Filter to today's orders only — local (EAT) midnight to midnight, so midnight-to-3am
    # orders aren't lost; a plain range on created_at can use its index (__date cannot).
    _day_start, _day_end = _local_day_range()
    base_queryset = base_queryset.filter(created_at__gte=_day_start, created_at__lt=_day_end)

    # Get orders by status
    pending_orders = base_queryset.filter(status='pending').order_by('-created_at')
    confirmed_orders = base_queryset.filter(status='confirmed').order_by('-created_at')
    preparing_orders = base_queryset.filter(status='preparing').order_by('-created_at')
    ready_orders = base_queryset.filter(status='ready').order_by('-created_at')
    served_orders_qs = base_queryset.filter(status='served').order_by('-created_at')

    # Paginate served orders (20 per page)
    served_paginator = Paginator(served_orders_qs, 20)
    served_page = served_paginator.get_page(request.GET.get('served_page', 1))

    context = {
        'pending_orders': pending_orders,
        'confirmed_orders': confirmed_orders,
        'preparing_orders': preparing_orders,
        'ready_orders': ready_orders,
        'served_orders': served_page,
        'pending_count': pending_orders.count(),
        'confirmed_count': confirmed_orders.count(),
        'preparing_count': preparing_orders.count(),
        'ready_count': ready_orders.count(),
        'served_count': served_paginator.count,
        'status_choices': Order.STATUS_CHOICES,
    }
    return render(request, 'orders/buffet_dashboard.html', context)

@login_required
def service_dashboard(request):
    """Service staff dashboard to manage service orders"""
    if not request.user.has_feature('service_dashboard'):
        messages.error(request, 'Access denied. Service dashboard access required.')
        return redirect('restaurant:home')

    # Get filter parameters
    status_filter = request.GET.get('status', 'pending')

    try:
        owner_filter = get_owner_filter(request.user)
        base_queryset = Order.objects.select_related('table_info', 'ordered_by__role', 'confirmed_by').prefetch_related('order_items__product')
        
        # Filter by owner
        if owner_filter:
            base_queryset = base_queryset.filter(
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )

        # Filter to only include orders with service items (database-level)
        base_queryset = base_queryset.filter(order_items__product__station='service').distinct()
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')

    # Filter to today's orders only — local (EAT) midnight to midnight, so midnight-to-3am
    # orders aren't lost; a plain range on created_at can use its index (__date cannot).
    _day_start, _day_end = _local_day_range()
    base_queryset = base_queryset.filter(created_at__gte=_day_start, created_at__lt=_day_end)

    # Get orders by status
    pending_orders = base_queryset.filter(status='pending').order_by('-created_at')
    confirmed_orders = base_queryset.filter(status='confirmed').order_by('-created_at')
    preparing_orders = base_queryset.filter(status='preparing').order_by('-created_at')
    ready_orders = base_queryset.filter(status='ready').order_by('-created_at')
    served_orders_qs = base_queryset.filter(status='served').order_by('-created_at')

    # Paginate served orders (20 per page)
    served_paginator = Paginator(served_orders_qs, 20)
    served_page = served_paginator.get_page(request.GET.get('served_page', 1))

    context = {
        'pending_orders': pending_orders,
        'confirmed_orders': confirmed_orders,
        'preparing_orders': preparing_orders,
        'ready_orders': ready_orders,
        'served_orders': served_page,
        'pending_count': pending_orders.count(),
        'confirmed_count': confirmed_orders.count(),
        'preparing_count': preparing_orders.count(),
        'ready_count': ready_orders.count(),
        'served_count': served_paginator.count,
        'status_choices': Order.STATUS_CHOICES,
    }
    return render(request, 'orders/service_dashboard.html', context)

@login_required
def kitchen_reports(request):
    """Kitchen staff daily and weekly reports"""
    if not request.user.has_feature('kitchen_dashboard'):
        messages.error(request, 'Access denied. Kitchen dashboard access required.')
        return redirect('restaurant:home')
    
    try:
        owner_filter = get_owner_filter(request.user)
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')
    
    # Get date range filter
    period = request.GET.get('period', 'today')
    from datetime import timedelta
    from django.utils.timezone import localtime

    today_start = localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)

    if period == 'today':
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'
    elif period == 'weekly':
        week_start = today_start - timedelta(days=today_start.weekday())
        start_date = week_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Week'
    elif period == 'monthly':
        month_start = today_start.replace(day=1)
        start_date = month_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Month'
    else:
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'

    # Get all orders with kitchen items — filter at DB level, then prefetch for in-Python stats
    base_queryset = Order.objects.filter(
        created_at__gte=start_date,
        created_at__lt=end_date,
        order_items__product__station='kitchen',
    ).distinct().select_related('table_info', 'ordered_by').prefetch_related('order_items__product')

    if owner_filter:
        base_queryset = base_queryset.filter(
            Q(table_info__owner=owner_filter) |
            Q(table_info__restaurant__main_owner=owner_filter) |
            Q(table_info__restaurant__branch_owner=owner_filter) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
        )

    orders_with_kitchen_items = list(base_queryset)

    # Calculate statistics — single pass over list instead of 6 separate list comprehensions
    total_orders = len(orders_with_kitchen_items)
    from collections import Counter as _Counter
    _sc = _Counter(o.status for o in orders_with_kitchen_items)
    status_counts = {k: _sc.get(k, 0) for k in ['pending', 'confirmed', 'preparing', 'ready', 'served', 'cancelled']}
    
    # Calculate total kitchen items prepared
    total_items = 0
    items_by_product = {}
    
    for order in orders_with_kitchen_items:
        if order.status in NOT_PREPARED_STATUSES:
            continue                     # cancelled orders: nothing was prepared/sold
        for item in order.order_items.all():
            if item.product and item.product.station == 'kitchen':
                total_items += item.quantity
                product_name = item.product.name
                if product_name in items_by_product:
                    items_by_product[product_name]['quantity'] += item.quantity
                    items_by_product[product_name]['orders'] += 1
                else:
                    items_by_product[product_name] = {
                        'quantity': item.quantity,
                        'orders': 1,
                        'product': item.product
                    }
    
    # Sort items by quantity (most popular first)
    popular_items = sorted(items_by_product.items(), key=lambda x: x[1]['quantity'], reverse=True)[:10]
    
    # Calculate average preparation time (served orders only)
    served_orders = [o for o in orders_with_kitchen_items if o.status == 'served']
    if served_orders:
        total_prep_time = sum(
            (o.updated_at - o.created_at).total_seconds() / 60  # minutes
            for o in served_orders
        )
        avg_prep_time = total_prep_time / len(served_orders)
    else:
        avg_prep_time = 0
    
    # Get currency symbol
    currency_symbol = request.user.get_currency_symbol()
    
    context = {
        'period': period,
        'period_label': period_label,
        'start_date': start_date,
        'end_date': end_date,
        'total_orders': total_orders,
        'status_counts': status_counts,
        'total_items': total_items,
        'popular_items': popular_items,
        'avg_prep_time': round(avg_prep_time, 1),
        'orders': orders_with_kitchen_items,
        'currency_symbol': currency_symbol,
    }
    
    return render(request, 'orders/kitchen_reports.html', context)

@login_required
def bar_reports(request):
    """Bar staff daily and weekly reports"""
    if not request.user.has_feature('bar_dashboard'):
        messages.error(request, 'Access denied. Bar dashboard access required.')
        return redirect('restaurant:home')
    
    try:
        owner_filter = get_owner_filter(request.user)
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')
    
    # Get date range filter
    period = request.GET.get('period', 'today')
    from datetime import timedelta
    from django.utils.timezone import localtime

    today_start = localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)

    if period == 'today':
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'
    elif period == 'weekly':
        week_start = today_start - timedelta(days=today_start.weekday())
        start_date = week_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Week'
    elif period == 'monthly':
        month_start = today_start.replace(day=1)
        start_date = month_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Month'
    else:
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'

    # Get all orders with bar items — filter at DB level, then prefetch for in-Python stats
    base_queryset = Order.objects.filter(
        created_at__gte=start_date,
        created_at__lt=end_date,
        order_items__product__station='bar',
    ).distinct().select_related('table_info', 'ordered_by').prefetch_related('order_items__product')

    if owner_filter:
        base_queryset = base_queryset.filter(
            Q(table_info__owner=owner_filter) |
            Q(table_info__restaurant__main_owner=owner_filter) |
            Q(table_info__restaurant__branch_owner=owner_filter) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
        )

    orders_with_bar_items = list(base_queryset)

    # Calculate statistics — single pass over list instead of 6 separate list comprehensions
    total_orders = len(orders_with_bar_items)
    from collections import Counter as _Counter
    _sc = _Counter(o.status for o in orders_with_bar_items)
    status_counts = {k: _sc.get(k, 0) for k in ['pending', 'confirmed', 'preparing', 'ready', 'served', 'cancelled']}
    
    # Calculate total bar items prepared
    total_items = 0
    items_by_product = {}
    
    for order in orders_with_bar_items:
        if order.status in NOT_PREPARED_STATUSES:
            continue                     # cancelled orders: nothing was prepared/sold
        for item in order.order_items.all():
            if item.product and item.product.station == 'bar':
                total_items += item.quantity
                product_name = item.product.name
                if product_name in items_by_product:
                    items_by_product[product_name]['quantity'] += item.quantity
                    items_by_product[product_name]['orders'] += 1
                else:
                    items_by_product[product_name] = {
                        'quantity': item.quantity,
                        'orders': 1,
                        'product': item.product
                    }
    
    # Sort items by quantity (most popular drinks first)
    popular_items = sorted(items_by_product.items(), key=lambda x: x[1]['quantity'], reverse=True)[:10]
    
    # Calculate average preparation time (served orders only)
    served_orders = [o for o in orders_with_bar_items if o.status == 'served']
    if served_orders:
        total_prep_time = sum(
            (o.updated_at - o.created_at).total_seconds() / 60  # minutes
            for o in served_orders
        )
        avg_prep_time = total_prep_time / len(served_orders)
    else:
        avg_prep_time = 0
    
    # Get currency symbol
    currency_symbol = request.user.get_currency_symbol()
    
    context = {
        'period': period,
        'period_label': period_label,
        'start_date': start_date,
        'end_date': end_date,
        'total_orders': total_orders,
        'status_counts': status_counts,
        'total_items': total_items,
        'popular_items': popular_items,
        'avg_prep_time': round(avg_prep_time, 1),
        'orders': orders_with_bar_items,
        'currency_symbol': currency_symbol,
    }
    
    return render(request, 'orders/bar_reports.html', context)

@login_required
def buffet_reports(request):
    """Buffet staff daily and weekly reports"""
    if not request.user.has_feature('buffet_dashboard'):
        messages.error(request, 'Access denied. Buffet dashboard access required.')
        return redirect('restaurant:home')

    try:
        owner_filter = get_owner_filter(request.user)
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')

    period = request.GET.get('period', 'today')
    from datetime import timedelta
    from django.utils.timezone import localtime

    today_start = localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)

    if period == 'today':
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'
    elif period == 'weekly':
        week_start = today_start - timedelta(days=today_start.weekday())
        start_date = week_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Week'
    elif period == 'monthly':
        month_start = today_start.replace(day=1)
        start_date = month_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Month'
    else:
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'

    # Get all orders with buffet items — filter at DB level, then prefetch for in-Python stats
    base_queryset = Order.objects.filter(
        created_at__gte=start_date,
        created_at__lt=end_date,
        order_items__product__station='buffet',
    ).distinct().select_related('table_info', 'ordered_by').prefetch_related('order_items__product')

    if owner_filter:
        base_queryset = base_queryset.filter(
            Q(table_info__owner=owner_filter) |
            Q(table_info__restaurant__main_owner=owner_filter) |
            Q(table_info__restaurant__branch_owner=owner_filter) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
        )

    orders_with_buffet_items = list(base_queryset)

    # Single pass over list instead of 6 separate list comprehensions
    total_orders = len(orders_with_buffet_items)
    from collections import Counter as _Counter
    _sc = _Counter(o.status for o in orders_with_buffet_items)
    status_counts = {k: _sc.get(k, 0) for k in ['pending', 'confirmed', 'preparing', 'ready', 'served', 'cancelled']}

    total_items = 0
    items_by_product = {}

    for order in orders_with_buffet_items:
        if order.status in NOT_PREPARED_STATUSES:
            continue                     # cancelled orders: nothing was prepared/sold
        for item in order.order_items.all():
            if item.product and item.product.station == 'buffet':
                total_items += item.quantity
                product_name = item.product.name
                if product_name in items_by_product:
                    items_by_product[product_name]['quantity'] += item.quantity
                    items_by_product[product_name]['orders'] += 1
                else:
                    items_by_product[product_name] = {
                        'quantity': item.quantity,
                        'orders': 1,
                        'product': item.product
                    }

    popular_items = sorted(items_by_product.items(), key=lambda x: x[1]['quantity'], reverse=True)[:10]

    served_orders = [o for o in orders_with_buffet_items if o.status == 'served']
    if served_orders:
        total_prep_time = sum(
            (o.updated_at - o.created_at).total_seconds() / 60
            for o in served_orders
        )
        avg_prep_time = total_prep_time / len(served_orders)
    else:
        avg_prep_time = 0

    currency_symbol = request.user.get_currency_symbol()

    context = {
        'period': period,
        'period_label': period_label,
        'start_date': start_date,
        'end_date': end_date,
        'total_orders': total_orders,
        'status_counts': status_counts,
        'total_items': total_items,
        'popular_items': popular_items,
        'avg_prep_time': round(avg_prep_time, 1),
        'orders': orders_with_buffet_items,
        'currency_symbol': currency_symbol,
    }

    return render(request, 'orders/buffet_reports.html', context)


@login_required
def service_reports(request):
    """Service staff daily and weekly reports"""
    if not request.user.has_feature('service_dashboard'):
        messages.error(request, 'Access denied. Service dashboard access required.')
        return redirect('restaurant:home')

    try:
        owner_filter = get_owner_filter(request.user)
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')

    period = request.GET.get('period', 'today')
    from datetime import timedelta
    from django.utils.timezone import localtime

    today_start = localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)

    if period == 'today':
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'
    elif period == 'weekly':
        week_start = today_start - timedelta(days=today_start.weekday())
        start_date = week_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Week'
    elif period == 'monthly':
        month_start = today_start.replace(day=1)
        start_date = month_start
        end_date = today_start + timedelta(days=1)
        period_label = 'This Month'
    else:
        start_date = today_start
        end_date = today_start + timedelta(days=1)
        period_label = 'Today'

    # Get all orders with service items — filter at DB level, then prefetch for in-Python stats
    base_queryset = Order.objects.filter(
        created_at__gte=start_date,
        created_at__lt=end_date,
        order_items__product__station='service',
    ).distinct().select_related('table_info', 'ordered_by').prefetch_related('order_items__product')

    if owner_filter:
        base_queryset = base_queryset.filter(
            Q(table_info__owner=owner_filter) |
            Q(table_info__restaurant__main_owner=owner_filter) |
            Q(table_info__restaurant__branch_owner=owner_filter) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
            (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
        )

    orders_with_service_items = list(base_queryset)

    # Single pass over list instead of 6 separate list comprehensions
    total_orders = len(orders_with_service_items)
    from collections import Counter as _Counter
    _sc = _Counter(o.status for o in orders_with_service_items)
    status_counts = {k: _sc.get(k, 0) for k in ['pending', 'confirmed', 'preparing', 'ready', 'served', 'cancelled']}

    total_items = 0
    items_by_product = {}

    for order in orders_with_service_items:
        if order.status in NOT_PREPARED_STATUSES:
            continue                     # cancelled orders: nothing was prepared/sold
        for item in order.order_items.all():
            if item.product and item.product.station == 'service':
                total_items += item.quantity
                product_name = item.product.name
                if product_name in items_by_product:
                    items_by_product[product_name]['quantity'] += item.quantity
                    items_by_product[product_name]['orders'] += 1
                else:
                    items_by_product[product_name] = {
                        'quantity': item.quantity,
                        'orders': 1,
                        'product': item.product
                    }

    popular_items = sorted(items_by_product.items(), key=lambda x: x[1]['quantity'], reverse=True)[:10]

    served_orders = [o for o in orders_with_service_items if o.status == 'served']
    if served_orders:
        total_prep_time = sum(
            (o.updated_at - o.created_at).total_seconds() / 60
            for o in served_orders
        )
        avg_prep_time = total_prep_time / len(served_orders)
    else:
        avg_prep_time = 0

    currency_symbol = request.user.get_currency_symbol()

    context = {
        'period': period,
        'period_label': period_label,
        'start_date': start_date,
        'end_date': end_date,
        'total_orders': total_orders,
        'status_counts': status_counts,
        'total_items': total_items,
        'popular_items': popular_items,
        'avg_prep_time': round(avg_prep_time, 1),
        'orders': orders_with_service_items,
        'currency_symbol': currency_symbol,
    }

    return render(request, 'orders/service_reports.html', context)


@login_required
@require_POST
@transaction.atomic
def confirm_order(request, order_id):
    """Kitchen staff confirms a pending order"""
    if not request.user.has_feature('kitchen_dashboard'):
        return JsonResponse({'success': False, 'message': 'Access denied.'})
    
    try:
        # Get owner filter to ensure kitchen staff can only confirm their restaurant's orders
        owner_filter = get_owner_filter(request.user)
        # Scope to orders that have at least one kitchen-station item (prevents cross-station access)
        kitchen_orders = Order.objects.filter(order_items__product__station='kitchen').distinct()
        if owner_filter:
            _oq_ko = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            # locked_get: PostgreSQL refuses SELECT DISTINCT ... FOR UPDATE (it made this page fail)
            order = locked_get(kitchen_orders.filter(_oq_ko), id=order_id)
        else:
            order = locked_get(kitchen_orders, id=order_id)
        if order.status == 'confirmed':
            # Paying a pending order confirms it (Dec 2026); a screen that had not refreshed yet
            # still shows Confirm. Nothing to do: say so instead of an error.
            return JsonResponse({'success': True, 'message': f'Order {order.order_number} is already confirmed.',
                                 'new_status': order.get_status_display()})
        if order.status != 'pending':
            return JsonResponse({'success': False,
                                 'message': f'Order {order.order_number} is {order.get_status_display()}, '
                                            f'it can no longer be confirmed. Refresh the page.'})

        order.status = 'confirmed'
        order.confirmed_by = request.user
        order.confirmed_at = timezone.now()
        order.save(update_fields=['status', 'confirmed_by', 'confirmed_at'])

        # Mark table as occupied when order is confirmed (delivery/pickup have no table) — only
        # while the order still holds it: a pay-first order is already paid (table freed), and
        # confirming it used to lock the table with no open order on it. A staff meal never holds it.
        if order.table_info and order.is_table_occupying():
            order.occupy_table()
            table_msg = f' Table {order.table_info.tbl_no} is now occupied.'
        else:
            table_msg = ''

        # Notify customer tracking WebSocket and restaurant staff
        _owner_id = None
        if order.ordered_by:
            _owner_id = getattr(order.ordered_by, 'owner_id', None) or (order.ordered_by.id if order.ordered_by.is_owner() else None)
        if not _owner_id and order.table_info:
            _owner_id = getattr(order.table_info, 'owner_id', None)
        if not _owner_id:
            _owner_id = order.restaurant_owner_id
        try:
            _ws_send_on_commit(
                f'order_{order.id}',
                {
                    'type': 'order_status_update',
                    'order_id': order.id,
                    'order_number': order.order_number,
                    'status': order.status,
                    'status_display': order.get_status_display(),
                    'message': f'Order {order.order_number} confirmed',
                    'updated_by': request.user.get_full_name() or request.user.username,
                    'timestamp': timezone.now().isoformat(),
                }
            )
        except Exception as _ws_err:
            logger.warning(f"WS order notify failed in confirm_order: {_ws_err}")
        if _owner_id:
            try:
                _ws_send_on_commit(
                    f'restaurant_{_owner_id}',
                    {
                        'type': 'order_status_update',
                        'order_id': order.id,
                        'order_number': order.order_number,
                        'status': order.status,
                        'status_display': order.get_status_display(),
                        'updated_by': request.user.get_full_name() or request.user.username,
                        'timestamp': timezone.now().isoformat(),
                    }
                )
            except Exception as _ws_err:
                logger.warning(f"WS restaurant notify failed in confirm_order: {_ws_err}")

        return JsonResponse({
            'success': True,
            'message': f'Order {order.order_number} confirmed successfully!{table_msg}',
            'new_status': order.get_status_display()
        })
        
    except Exception as e:
        logger.error(f"Error in confirm_order: {e}", exc_info=True)
        return JsonResponse({'success': False, 'message': 'An error occurred.'})

@login_required
@require_POST
@transaction.atomic
def update_order_status(request, order_id):
    """Update order status"""
    if not (request.user.has_feature('kitchen_dashboard') or request.user.has_feature('bar_dashboard') or request.user.has_feature('buffet_dashboard') or request.user.has_feature('service_dashboard')):
        return JsonResponse({'success': False, 'message': 'Access denied.'})
    
    try:
        # Get owner filter for current user
        owner_filter = get_owner_filter(request.user)
        
        # Handle both JSON and form data
        if request.content_type == 'application/json':
            data = json.loads(request.body)
            new_status = data.get('status')
        else:
            # Handle form data
            new_status = request.POST.get('status')
        
        if new_status not in ['confirmed', 'preparing', 'ready', 'served', 'out_for_delivery', 'delivered', 'cancelled']:
            return JsonResponse({'success': False, 'message': 'Invalid status.'})
        
        # Get order with owner filtering
        if owner_filter:
            _oq_uos3 = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            order = locked_get(Order.objects.filter(_oq_uos3), id=order_id)
        else:
            order = get_object_or_404(Order.objects.select_for_update(of=('self',)), id=order_id)
        
        # Load order items once — avoids up to 4 separate queries for station checks
        _order_items = list(order.order_items.select_related('product').all())

        # Check if bar staff is trying to update an order without bar items
        if request.user.is_bar_staff():
            has_bar_items = any(item.product and item.product.station == 'bar' for item in _order_items)
            if not has_bar_items:
                return JsonResponse({'success': False, 'message': 'Access denied. This order contains no bar items.'})

        # Check if kitchen staff is trying to update an order without kitchen items
        if request.user.is_kitchen_staff():
            has_kitchen_items = any(item.product and item.product.station == 'kitchen' for item in _order_items)
            if not has_kitchen_items:
                return JsonResponse({'success': False, 'message': 'Access denied. This order contains no kitchen items.'})

        # Check if buffet staff is trying to update an order without buffet items
        if request.user.is_buffet_staff():
            has_buffet_items = any(item.product and item.product.station == 'buffet' for item in _order_items)
            if not has_buffet_items:
                return JsonResponse({'success': False, 'message': 'Access denied. This order contains no buffet items.'})

        # Check if service staff is trying to update an order without service items
        if request.user.is_service_staff():
            has_service_items = any(item.product and item.product.station == 'service' for item in _order_items)
            if not has_service_items:
                return JsonResponse({'success': False, 'message': 'Access denied. This order contains no service items.'})
        
        # More flexible status transitions for mobile/real-world usage
        valid_transitions = {
            'pending': ['confirmed', 'cancelled'],
            'confirmed': ['preparing', 'cancelled'],
            'preparing': ['ready', 'cancelled'],
            'ready': ['served', 'out_for_delivery', 'cancelled'],
            'served': ['cancelled'],
            'out_for_delivery': ['delivered', 'cancelled'],
            'delivered': ['cancelled'],
            'cancelled': []
        }
        
        # Allow kitchen staff, bar staff, and managers to change status backwards for corrections
        if request.user.is_kitchen_staff() or request.user.is_bar_staff() or request.user.is_buffet_staff() or request.user.is_service_staff() or request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager():
            valid_transitions.update({
                'confirmed': ['pending', 'preparing', 'cancelled'],
                'preparing': ['confirmed', 'ready', 'cancelled'], 
                'ready': ['preparing', 'served', 'cancelled'],
                'served': ['ready', 'cancelled']  # Allow corrections
            })
        
        if new_status == 'confirmed' and order.status == 'confirmed':
            # already confirmed (e.g. by its payment): nothing to change
            return JsonResponse({'success': True, 'message': f'Order {order.order_number} is already confirmed.',
                                 'new_status': order.get_status_display()})
        if new_status not in valid_transitions.get(order.status, []):
            return JsonResponse({'success': False, 'message': 'Invalid status transition.'})
        
        # EasyFix Marketplace add-on: marketplace orders are served only through "Hand over" (pickup code).
        block_message = served_block_message(order, new_status)
        if block_message:
            if request.content_type == 'application/json':
                return JsonResponse({'success': False, 'message': block_message})
            messages.error(request, block_message)
            if request.user.is_bar_staff():
                return redirect('orders:bar_dashboard')
            elif request.user.is_buffet_staff():
                return redirect('orders:buffet_dashboard')
            elif request.user.is_service_staff():
                return redirect('orders:service_dashboard')
            return redirect('orders:kitchen_dashboard')
        
        # Handle cancellation reason
        if new_status == 'cancelled':
            if _has_live_payment(order):
                return JsonResponse({'success': False, 'message': PAID_CANCEL_MESSAGE})
            cancel_reason = request.POST.get('cancel_reason', '') if request.content_type != 'application/json' else data.get('cancel_reason', '')
            cancel_reason = (cancel_reason or '').strip()
            if _user_station(request.user) is not None:
                if not _station_may_cancel(request.user, order):
                    return JsonResponse({'success': False, 'message': 'Only orders that are still being prepared can be cancelled here.'})
                if not cancel_reason:
                    return JsonResponse({'success': False, 'message': 'Please give a reason for cancelling.'})
            order.reason_if_cancelled = cancel_reason

        previous_status = order.status
        order.status = new_status
        if new_status == 'confirmed' and not order.confirmed_by:
            order.confirmed_by = request.user

        # Stamp the transition time so kitchen timers work correctly
        _now = timezone.now()
        if new_status == 'confirmed' and not order.confirmed_at:
            order.confirmed_at = _now
        elif new_status == 'preparing' and not order.preparing_at:
            order.preparing_at = _now
        elif new_status == 'ready' and not order.ready_at:
            order.ready_at = _now
        elif new_status == 'served' and not order.served_at:
            order.served_at = _now

        # Release table and restore stock if order is cancelled through status change
        if new_status == 'cancelled':
            # Food already handed over is gone: only put stock back for orders not yet served
            if previous_status not in HANDED_OVER_STATUSES:
                for item in order.order_items.select_related('product').select_for_update(of=('self',)):
                    give_back(item)            # exactly what this line took (stock never below 0)
            order.release_table()

        fields_to_update = ['status', 'reason_if_cancelled', 'confirmed_at', 'preparing_at', 'ready_at', 'served_at']
        if hasattr(order, 'confirmed_by') and order.confirmed_by:
            fields_to_update.append('confirmed_by')
        order.save(update_fields=fields_to_update)

        # Send real-time notifications (non-critical — Redis failure must not roll back order.save())
        try:
            _ws_send_on_commit(
                f'order_{order.id}',
                {
                    'type': 'order_status_update',
                    'order_id': order.id,
                    'order_number': order.order_number,
                    'status': order.status,
                    'status_display': order.get_status_display(),
                    'message': f'Order updated to {order.get_status_display()}',
                    'updated_by': request.user.get_full_name() or request.user.username,
                    'timestamp': timezone.now().isoformat(),
                }
            )
        except Exception as ws_err:
            logger.warning(f"WS order notify failed (non-critical): {ws_err}")

        # Send notification to restaurant staff
        if order.ordered_by:
            if hasattr(order.ordered_by, 'is_owner') and order.ordered_by.is_owner():
                owner_id = order.ordered_by.id
            elif getattr(order.ordered_by, 'owner_id', None):
                owner_id = order.ordered_by.owner_id
            elif order.table_info and getattr(order.table_info, 'owner_id', None):
                owner_id = order.table_info.owner_id
            else:
                owner_id = order.restaurant_owner_id
        else:
            owner_id = None
        if owner_id:
            try:
                _ws_send_on_commit(
                    f'restaurant_{owner_id}',
                    {
                        'type': 'order_status_update',
                        'order_id': order.id,
                        'order_number': order.order_number,
                        'status': order.status,
                        'status_display': order.get_status_display(),
                        'updated_by': request.user.get_full_name() or request.user.username,
                        'timestamp': timezone.now().isoformat(),
                    }
                )
            except Exception as ws_err:
                logger.warning(f"WS restaurant notify failed (non-critical): {ws_err}")

        # Notify delivery WebSocket group when a delivery/pickup order status changes
        if order.order_type in ('delivery', 'pickup'):
            try:
                from .models import DeliveryAssignment
                _da = DeliveryAssignment.objects.select_related('rider__user').filter(
                    order=order, status__in=['assigned', 'picked_up', 'delivered']
                ).order_by('-assigned_at').first()
                _ws_send_on_commit(
                    f'delivery_{order.id}',
                    {
                        'type': 'delivery_status_update',
                        'status': order.status,
                        'status_display': order.get_status_display(),
                        'rider_name': (_da.rider.user.get_full_name() or _da.rider.user.username) if _da else '',
                        'vehicle': _da.rider.get_vehicle_type_display() if _da else '',
                        'timestamp': timezone.now().isoformat(),
                    }
                )
            except Exception as _ws_err:
                logger.warning(f"WS delivery notify failed (non-critical): {_ws_err}")

        # Return appropriate response based on request type
        if request.content_type == 'application/json':
            return JsonResponse({
                'success': True,
                'message': f'Order {order.order_number} updated to {order.get_status_display()}!',
                'new_status': order.get_status_display()
            })
        else:
            # For form submissions, redirect based on user role
            messages.success(request, f'Order {order.order_number} updated to {order.get_status_display()}!')
            if request.user.is_bar_staff():
                return redirect('orders:bar_dashboard')
            elif request.user.is_buffet_staff():
                return redirect('orders:buffet_dashboard')
            elif request.user.is_service_staff():
                return redirect('orders:service_dashboard')
            else:
                return redirect('orders:kitchen_dashboard')
        
    except Exception as e:
        logger.error(f"Error in update_order_status: {e}", exc_info=True)
        if request.content_type == 'application/json':
            return JsonResponse({'success': False, 'message': 'An error occurred.'})
        else:
            messages.error(request, 'An error occurred while updating the order.')
            if request.user.is_bar_staff():
                return redirect('orders:bar_dashboard')
            elif request.user.is_buffet_staff():
                return redirect('orders:buffet_dashboard')
            elif request.user.is_service_staff():
                return redirect('orders:service_dashboard')
            else:
                return redirect('orders:kitchen_dashboard')

@login_required
def cancel_order(request, order_id):
    """Cancel an order with reason"""
    has_cancel_permission = request.user.has_feature('cancel_orders')
    if not has_cancel_permission and _user_station(request.user) is None:
        if request.headers.get('Content-Type') == 'application/json':
            return JsonResponse({'success': False, 'message': 'Access denied.'})
        messages.error(request, 'Access denied. You do not have permission to cancel orders.')
        return redirect('restaurant:home')
    
    try:
        owner_filter = get_owner_filter(request.user)
        
        # Get order with owner filtering
        if owner_filter:
            _oq_cobk = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            order = get_object_or_404(
                Order.objects.prefetch_related('order_items__product').filter(_oq_cobk),
                id=order_id
            )
        else:
            order = get_object_or_404(
                Order.objects.prefetch_related('order_items__product'),
                id=order_id
            )
    except PermissionDenied:
        if request.headers.get('Content-Type') == 'application/json':
            return JsonResponse({'success': False, 'message': 'You are not associated with any restaurant.'})
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('orders:kitchen_dashboard')

    if order.status in ['served', 'cancelled']:
        if request.headers.get('Content-Type') == 'application/json':
            return JsonResponse({'success': False, 'message': 'Cannot cancel this order.'})
        messages.error(request, 'Cannot cancel this order.')
        return redirect('orders:kitchen_dashboard')

    # Kitchen/bar/buffet/service staff: only active orders with items for their own station
    if not has_cancel_permission and not _station_may_cancel(request.user, order):
        if request.headers.get('Content-Type') == 'application/json':
            return JsonResponse({'success': False, 'message': 'Access denied.'})
        messages.error(request, 'You can only cancel active orders that have items for your station.')
        return redirect('orders:kitchen_dashboard')
    
    if request.method == 'POST':
        # Handle AJAX request
        if request.headers.get('Content-Type') == 'application/json':
            try:
                data = json.loads(request.body)
                reason = data.get('reason', '').strip()
                
                if not reason:
                    return JsonResponse({'success': False, 'message': 'Cancellation reason is required.'})
                
                with transaction.atomic():
                    # Re-fetch with row lock to prevent concurrent cancellation race
                    if owner_filter:
                        order = locked_get(Order.objects.filter(_oq_cobk), id=order_id)
                    else:
                        order = get_object_or_404(
                            Order.objects.select_for_update(of=('self',)),
                            id=order_id
                        )
                    if order.status in ['served', 'cancelled']:
                        return JsonResponse({'success': False, 'message': 'Cannot cancel this order.'})
                    if _has_live_payment(order):
                        return JsonResponse({'success': False, 'message': PAID_CANCEL_MESSAGE})
                    if not has_cancel_permission and not _station_may_cancel(request.user, order):
                        return JsonResponse({'success': False, 'message': 'Cannot cancel this order.'})
                    # Restore product stock (not for food already handed over)
                    for item in (order.order_items.select_related('product').all()
                                 if order.status not in HANDED_OVER_STATUSES else []):
                        give_back(item)        # exactly what this line took (stock never below 0)

                    # Update order
                    order.status = 'cancelled'
                    order.reason_if_cancelled = reason
                    # Release the table when order is cancelled
                    order.release_table()
                    order._skip_status_push = request.user.is_customer()  # no push for own cancellation
                    order.save(update_fields=['status', 'reason_if_cancelled'])

                    return JsonResponse({
                        'success': True,
                        'message': f'Order {order.order_number} cancelled successfully.'
                    })

            except Exception as e:
                logger.error(f"Error cancelling order (AJAX): {e}", exc_info=True)
                return JsonResponse({'success': False, 'message': 'An error occurred while cancelling the order.'})

        # Handle regular form submission
        form = CancelOrderForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                # Re-fetch with row lock to prevent concurrent cancellation race
                if owner_filter:
                    order = locked_get(Order.objects.filter(_oq_cobk), id=order_id)
                else:
                    order = get_object_or_404(
                        Order.objects.select_for_update(of=('self',)),
                        id=order_id
                    )
                if order.status in ['served', 'cancelled']:
                    messages.error(request, 'Cannot cancel this order.')
                    return redirect('orders:kitchen_dashboard')
                if _has_live_payment(order):
                    messages.error(request, PAID_CANCEL_MESSAGE)
                    return redirect('orders:kitchen_dashboard')
                if not has_cancel_permission and not _station_may_cancel(request.user, order):
                    messages.error(request, 'Cannot cancel this order.')
                    return redirect('orders:kitchen_dashboard')
                # Restore product stock (not for food already handed over)
                for item in (order.order_items.select_related('product').all()
                             if order.status not in HANDED_OVER_STATUSES else []):
                    give_back(item)            # exactly what this line took (stock never below 0)

                # Update order
                order.status = 'cancelled'
                order.reason_if_cancelled = form.cleaned_data['reason']
                # Release the table when order is cancelled
                order.release_table()
                order.save(update_fields=['status', 'reason_if_cancelled'])

                messages.success(request, f'Order {order.order_number} cancelled successfully.')
                return redirect('orders:kitchen_dashboard')
    else:
        form = CancelOrderForm()
    
    return render(request, 'orders/cancel_order.html', {'form': form, 'order': order})

@login_required
def customer_cancel_order(request, order_id):
    """Allow customers and customer care to cancel pending orders"""
    if not (request.user.is_customer() or request.user.is_customer_care()):
        messages.error(request, 'Access denied. Customer privileges required.')
        return redirect('restaurant:home')
    if request.user.is_customer_care() and not request.user.has_feature('cancel_orders'):
        messages.error(request, "You don't have permission to cancel orders.")
        return redirect('orders:customer_care_dashboard')
    
    # Get the order - ensure it belongs to the user for customers
    _order_qs = Order.objects.prefetch_related('order_items__product')
    if request.user.is_customer():
        order = get_object_or_404(_order_qs, id=order_id, ordered_by=request.user)
    else:  # Customer care can cancel orders from their restaurant
        try:
            owner_filter = get_owner_filter(request.user)
            if owner_filter:
                _oq_cco = (
                    Q(table_info__owner=owner_filter) |
                    Q(table_info__restaurant__main_owner=owner_filter) |
                    Q(table_info__restaurant__branch_owner=owner_filter) |
                    (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                    (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
                )
                _cco_qs = _order_qs.filter(_oq_cco)
                if request.user.is_customer_care():
                    _cco_qs = _cco_qs.filter(ordered_by=request.user)       # own orders only (as in the app)
                order = get_object_or_404(_cco_qs, id=order_id)
            else:
                order = get_object_or_404(_order_qs, id=order_id)
        except PermissionDenied:
            messages.error(request, 'You are not associated with any restaurant.')
            return redirect('restaurant:home')
    
    # Check if order can be cancelled (only pending orders)
    if order.status != 'pending':
        if request.headers.get('Content-Type') == 'application/json':
            return JsonResponse({
                'success': False, 
                'message': 'Order cannot be cancelled. It has already been confirmed by the kitchen.'
            })
        messages.error(request, 'Order cannot be cancelled. It has already been confirmed by the kitchen.')
        return redirect('orders:my_orders' if request.user.is_customer() else 'orders:customer_care_dashboard')
    
    if request.method == 'POST':
        # Handle AJAX request
        if request.headers.get('Content-Type') == 'application/json':
            try:
                data = json.loads(request.body)
                reason = (data.get('reason') or '').strip() or 'Cancelled by customer'
                
                with transaction.atomic():
                    # Re-fetch with row lock to prevent concurrent cancellation race
                    if request.user.is_customer():
                        order = get_object_or_404(
                            Order.objects.select_for_update(of=('self',)),
                            id=order_id, ordered_by=request.user
                        )
                    elif owner_filter:
                        order = locked_get(Order.objects.filter(_oq_cco), id=order_id)
                    else:
                        order = get_object_or_404(
                            Order.objects.select_for_update(of=('self',)),
                            id=order_id
                        )
                    if order.status != 'pending':
                        return JsonResponse({
                            'success': False,
                            'message': 'Order cannot be cancelled. It has already been confirmed by the kitchen.'
                        })
                    if _has_live_payment(order):
                        return JsonResponse({'success': False, 'message': CUSTOMER_PAID_CANCEL_MESSAGE})
                    # Restore product stock
                    for item in order.order_items.select_related('product').all():
                        give_back(item)        # exactly what this line took (stock never below 0)

                    # Update order
                    order.status = 'cancelled'
                    order.reason_if_cancelled = reason
                    # Release the table when order is cancelled
                    order.release_table()
                    order._skip_status_push = request.user.is_customer()  # no push for own cancellation
                    order.save(update_fields=['status', 'reason_if_cancelled'])

                    return JsonResponse({
                        'success': True,
                        'message': f'Order {order.order_number} cancelled successfully.'
                    })

            except Exception as e:
                logger.error(f"Error cancelling order (customer AJAX): {e}", exc_info=True)
                return JsonResponse({'success': False, 'message': 'An error occurred while cancelling the order.'})

        # Handle regular form submission
        reason = request.POST.get('reason', 'Cancelled by customer').strip()

        try:
            with transaction.atomic():
                # Re-fetch with row lock to prevent concurrent cancellation race
                if request.user.is_customer():
                    order = get_object_or_404(
                        Order.objects.select_for_update(of=('self',)),
                        id=order_id, ordered_by=request.user
                    )
                elif owner_filter:
                    order = locked_get(Order.objects.filter(_oq_cco), id=order_id)
                else:
                    order = get_object_or_404(
                        Order.objects.select_for_update(of=('self',)),
                        id=order_id
                    )
                if order.status != 'pending':
                    messages.error(request, 'Order cannot be cancelled. It has already been confirmed by the kitchen.')
                    return redirect('orders:my_orders' if request.user.is_customer() else 'orders:customer_care_dashboard')
                if _has_live_payment(order):
                    messages.error(request, CUSTOMER_PAID_CANCEL_MESSAGE)
                    return redirect('orders:my_orders' if request.user.is_customer() else 'orders:customer_care_dashboard')
                # Restore product stock
                for item in order.order_items.select_related('product').all():
                    give_back(item)            # exactly what this line took (stock never below 0)

                # Update order
                order.status = 'cancelled'
                order.reason_if_cancelled = reason if reason else 'Cancelled by customer'
                # Release the table when order is cancelled
                order.release_table()
                order._skip_status_push = request.user.is_customer()  # no push for own cancellation
                order.save(update_fields=['status', 'reason_if_cancelled'])

                messages.success(request, f'Order {order.order_number} cancelled successfully.')
                return redirect('orders:my_orders' if request.user.is_customer() else 'orders:customer_care_dashboard')
        except Exception as e:
            logger.error(f"Error cancelling order (customer form): {e}", exc_info=True)
            messages.error(request, 'An error occurred while cancelling the order.')
    
    context = {
        'order': order,
        'can_cancel': order.status == 'pending',
        'is_customer_care': request.user.is_customer_care()
    }
    
    return render(request, 'orders/customer_cancel_order.html', context)

@login_required
def kitchen_order_detail(request, order_id):
    """Detailed view of order for kitchen staff"""
    if not request.user.has_feature('kitchen_dashboard'):
        messages.error(request, 'Access denied. Kitchen dashboard access required.')
        return redirect('restaurant:home')
    
    try:
        owner_filter = get_owner_filter(request.user)
        
        # Get order with owner filtering
        if owner_filter:
            _oq_kod = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            order = get_object_or_404(
                Order.objects.prefetch_related('order_items__product').filter(_oq_kod),
                id=order_id
            )
        else:
            order = get_object_or_404(
                Order.objects.prefetch_related('order_items__product'),
                id=order_id
            )
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('orders:kitchen_dashboard')
        
    return render(request, 'orders/kitchen_order_detail.html', {'order': order})

@login_required
def customer_care_dashboard(request):
    """Customer care dashboard with orders placed by this customer care user from their restaurant only"""
    if not (request.user.is_customer_care() or request.user.is_owner() or
            request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, 'Access denied. Customer care or management privileges required.')
        return redirect('restaurant:home')
    if not request.user.has_feature('manage_orders'):
        messages.error(request, "You don't have permission to access order management.")
        return redirect('restaurant:home')
    
    # Set restaurant context for customer care users
    if request.user.owner:
        request.session['selected_restaurant_id'] = request.user.owner.id
        request.session['selected_restaurant_name'] = request.user.owner.restaurant_name
    
    try:
        # Get customer care user's assigned restaurant
        owner_filter = get_owner_filter(request.user)
        
        if owner_filter:
            # Get orders placed BY this customer care user from their assigned restaurant only
            user_orders = Order.objects.filter(
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter))),
                ordered_by=request.user,
            ).distinct()
        else:
            # If no restaurant assignment, show all their orders
            user_orders = Order.objects.filter(ordered_by=request.user)
            
    except PermissionDenied:
        messages.error(request, 'You are not associated with any restaurant.')
        return redirect('restaurant:home')
    
    # Calculate statistics for today — use local EAT date so midnight-to-3am orders aren't lost
    from django.utils.timezone import localtime
    today = localtime(timezone.now()).date()
    today_orders = user_orders.filter(created_at__date=today)
    
    _stats = today_orders.aggregate(
        total_orders=Count('id'),
        pending_orders=Count('id', filter=Q(status__in=['pending', 'confirmed'])),
        completed_orders=Count('id', filter=Q(status='served')),
        cancelled_orders=Count('id', filter=Q(status='cancelled')),
    )
    stats = {
        'total_orders': _stats['total_orders'] or 0,
        'pending_orders': _stats['pending_orders'] or 0,
        'completed_orders': _stats['completed_orders'] or 0,
        'cancelled_orders': _stats['cancelled_orders'] or 0,
    }
    
    # Recent orders: the latest 10 of TODAY placed by this customer care user (older orders
    # are under "View All"); same day rule as the statistics above
    recent_orders = hide_closed(today_orders, request.user).select_related(
        'table_info', 'table_info__owner', 'confirmed_by'
    ).prefetch_related(
        'order_items__product'
    ).order_by('-created_at')[:10]
    
    # Get pending bill requests from the same restaurant
    pending_bill_requests = []
    if owner_filter:
        pending_bill_requests = BillRequest.objects.filter(
            Q(table_info__owner=owner_filter) |
            Q(table_info__restaurant__main_owner=owner_filter) |
            Q(table_info__restaurant__branch_owner=owner_filter),
            status='pending',
        ).distinct().select_related('table_info', 'requested_by').order_by('-created_at')
    
    waste_products = Product.objects.filter(
        Q(main_category__owner=owner_filter) |
        Q(main_category__restaurant__main_owner=owner_filter) |
        Q(main_category__restaurant__branch_owner=owner_filter)
    ).select_related('main_category', 'sub_category').distinct().order_by('name') if owner_filter else Product.objects.none()

    context = {
        'stats': stats,
        'recent_orders': recent_orders,
        'pending_bill_requests': pending_bill_requests,
        'user': request.user,
        'restaurant': owner_filter if owner_filter else None,
        'restaurant_name': owner_filter.restaurant_name if owner_filter else 'Restaurant',
        'waste_products': waste_products,
    }
    
    return render(request, 'orders/customer_care_dashboard.html', context)


@login_required
def customer_care_payments(request):
    """Customer Care payment processing interface - separate from cashier dashboard"""
    if not (request.user.is_customer_care() or request.user.is_owner() or
            request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, "Access denied. Customer Care or Owner role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('process_payments'):
        messages.error(request, "You don't have permission to process payments.")
        return redirect('restaurant:home')
    _management = (request.user.is_owner() or request.user.is_main_owner()
                   or request.user.is_branch_owner() or request.user.is_manager())
    # Owners/managers: the "Owner Panel Payments" feature (system admin per restaurant; owner
    # for managers). Customer care's own payment page does not depend on it.
    if _management and not request.user.has_feature('owner_payments'):
        messages.error(request, "The Payments page is not enabled for your account.")
        return redirect('admin_panel:admin_dashboard')

    owner = get_owner_filter(request.user)

    # Get filters from request
    table_filter = request.GET.get('table', '')
    status_filter = request.GET.get('status', '')
    period_filter = request.GET.get('period', 'today')
    
    # Apply period filter
    from django.utils import timezone
    from django.utils.timezone import localtime
    today_start = localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)

    _oq_ccp = (
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner)))
    )
    # Same periods as the sales report: Today, Weekly (last 7 days), Monthly, Yearly,
    # All Time, Custom Range (From / To dates, local days)
    from datetime import timedelta as _td, datetime as _dt
    if period_filter not in ('today', 'weekly', 'monthly', 'yearly', 'all', 'custom'):
        period_filter = 'today'
    _today = today_start.date()
    _day = lambda d: timezone.make_aware(_dt.combine(d, _dt.min.time()))
    orders = Order.objects.filter(_oq_ccp)
    if period_filter == 'today':
        orders = orders.filter(created_at__gte=_day(_today), created_at__lt=_day(_today + _td(days=1)))
    elif period_filter == 'weekly':
        orders = orders.filter(created_at__gte=_day(_today - _td(days=6)))
    elif period_filter == 'monthly':
        orders = orders.filter(created_at__gte=_day(_today.replace(day=1)))
    elif period_filter == 'yearly':
        orders = orders.filter(created_at__gte=_day(_today.replace(month=1, day=1)))
    from_date = request.GET.get('from_date', '') if period_filter in ('all', 'custom') else ''
    to_date = request.GET.get('to_date', '') if period_filter in ('all', 'custom') else ''
    if from_date:
        try:
            orders = orders.filter(created_at__gte=_day(_dt.strptime(from_date, '%Y-%m-%d').date()))
        except (ValueError, TypeError, OverflowError):
            from_date = ''
    if to_date:
        try:
            orders = orders.filter(created_at__lt=_day(_dt.strptime(to_date, '%Y-%m-%d').date() + _td(days=1)))
        except (ValueError, TypeError, OverflowError):
            to_date = ''
    
    # Customer care sees only their own orders (unless they're owner/manager)
    if request.user.is_customer_care() and not (request.user.is_owner() or 
                                                  request.user.is_main_owner() or 
                                                  request.user.is_branch_owner() or 
                                                  request.user.is_manager()):
        orders = orders.filter(ordered_by=request.user)
    
    # Apply filters
    if table_filter:
        orders = orders.filter(table_info__tbl_no__icontains=table_filter)
    
    if status_filter:
        orders = orders.filter(payment_status=status_filter)

    orders = hide_closed(orders, request.user)  # closed bills after X hours (restaurant switch)
    
    # Prefetch related data
    from django.db.models import Prefetch
    orders = orders.select_related('table_info', 'ordered_by').prefetch_related(
        Prefetch('order_items', queryset=OrderItem.objects.select_related('product')),
        'payments'
    ).order_by('-created_at')
    
    # Get all tables for dropdown
    _tq_dash = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    tables = TableInfo.objects.filter(_tq_dash).distinct().order_by('tbl_no')

    from cashier.mobile_money import NOT_PAYABLE_STATUSES as _NOT_PAYABLE
    from orders.day_summary import can_print_day_summary as _can_print_day_summary
    # 50 orders a page: "All Time" can hold thousands of orders
    from django.core.paginator import Paginator
    page_obj = Paginator(orders, 50).get_page(request.GET.get('page'))
    _keep = request.GET.copy()
    _keep.pop('page', None)
    # Attach latest_payment to each order using prefetch cache (avoids queryset[-1])
    orders_list = list(page_obj.object_list)
    for order in orders_list:
        payments = list(order.payments.all())
        order.latest_payment = payments[-1] if payments else None
        # Paid / Balance columns and the Pay window's amount (voided payments do not count)
        order.paid_amount = sum((p.amount for p in payments if not p.is_voided), Decimal('0.00'))
        order.balance = (Decimal('0.00') if order.payment_status in ('paid', 'staff_meal')
                         else max(order.total_amount - order.paid_amount, Decimal('0.00')))
        # Owner panel "Pay selected": only orders the bulk payment accepts (same rules)
        order.bulk_payable = (order.balance > 0 and order.status not in _NOT_PAYABLE)
    
    # Get products for waste recording modal
    _pq_dash = (
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    )
    products = Product.objects.filter(
        _pq_dash, is_available=True,
    ).distinct().select_related('main_category', 'sub_category')

    context = {
        'orders': orders_list,
        'tables': tables,
        'products': products,
        'waste_products': products,
        'table_filter': table_filter,
        'status_filter': status_filter,
        'period_filter': period_filter,
        'from_date': from_date,
        'to_date': to_date,
        'today_iso': today_start.date().isoformat(),
        'page_obj': page_obj,
        'page_query': _keep.urlencode(),
        'user': request.user,
        'is_customer_care': True,  # Flag to identify this is customer care interface
        # Owners and managers stay inside their own panel (menu on the left); customer care
        # keeps its own layout.
        'base_template': 'admin_panel/base.html' if _management else 'cashier_base.html',
        # Owner panel: the receipt prints only when "Print receipt" is ticked (off by default)
        'receipt_optional': _management,
        # Owner panel: tick several unpaid orders and pay them at once
        'bulk_pay': _management and request.user.has_feature('process_payments'),
        # "Print Day Summary" (same permission as the app: owner/manager, cashier/customer care when allowed)
        'can_print_day_summary': _can_print_day_summary(request.user),
    }

    return render(request, 'orders/customer_care_payments.html', context)


@login_required
def customer_care_receipt(request, payment_id):
    """Generate receipt for Customer Care - separate from cashier"""
    if not (request.user.is_customer_care() or request.user.is_owner() or
            request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, "Access denied. Customer Care or Owner role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_receipts'):
        messages.error(request, "You don't have permission to view receipts.")
        return redirect('orders:customer_care_dashboard')
    
    from cashier.models import Payment
    from decimal import Decimal
    
    owner = get_owner_filter(request.user)
    _pq_ccr = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    _receipts = Payment.objects.filter(_pq_ccr)
    if request.user.is_customer_care():
        _receipts = _receipts.filter(order__ordered_by=request.user)   # own orders only (as in the app)
    payment = get_object_or_404(_receipts, id=payment_id)
    
    # Fetch order with prefetch to avoid repeated order_items queries when calling get_total()
    order = Order.objects.prefetch_related('order_items__product').get(pk=payment.order_id)
    
    # Calculate change and remaining balance (compute total once)
    order_total = order.get_total()
    change_amount = payment.amount - order_total if payment.payment_method == 'cash' and payment.amount > order_total else Decimal('0.00')
    total_paid_cc = order.payments.filter(is_voided=False).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    remaining_balance = max(order_total - total_paid_cc, Decimal('0.00'))

    context = {
        'payment': payment,
        'order': order,
        'user': request.user,  # Current user viewing the receipt
        'change_amount': change_amount,
        'remaining_balance': remaining_balance,
        'is_customer_care_interface': True,  # Flag for template
    }
    
    return render(request, 'orders/customer_care_receipt.html', context)


@login_required
def customer_care_reprint_receipt(request, payment_id):
    """Reprint receipt for Customer Care"""
    if not (request.user.is_customer_care() or request.user.is_owner() or
            request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, "Access denied. Customer Care or Owner role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_receipts'):
        messages.error(request, "You don't have permission to view receipts.")
        return redirect('orders:customer_care_dashboard')
    
    from cashier.models import Payment
    from decimal import Decimal
    
    owner = get_owner_filter(request.user)
    _pq_ccrr = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    _receipts = Payment.objects.filter(_pq_ccrr)
    if request.user.is_customer_care():
        _receipts = _receipts.filter(order__ordered_by=request.user)   # own orders only (as in the app)
    payment = get_object_or_404(_receipts, id=payment_id)
    if payment.is_voided:
        messages.error(request, "This payment was voided. Its receipt cannot be reprinted.")
        return redirect('orders:customer_care_dashboard')
    _rp = _receipt_print_page(request, payment)   # Reprint button: copy to the receipt printer
    if not isinstance(_rp, dict):
        return _rp
    
    
    # Fetch order with prefetch to avoid repeated order_items queries when calling get_total()
    order = Order.objects.prefetch_related('order_items__product').get(pk=payment.order_id)
    
    # Calculate change and remaining balance (compute total once)
    order_total = order.get_total()
    change_amount = payment.amount - order_total if payment.payment_method == 'cash' and payment.amount > order_total else Decimal('0.00')
    total_paid_ccrr = order.payments.filter(is_voided=False).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    remaining_balance = max(order_total - total_paid_ccrr, Decimal('0.00'))

    context = {
        'payment': payment,
        'order': order,
        'user': request.user,
        'is_reprint': True,
        'change_amount': change_amount,
        'remaining_balance': remaining_balance,
        'is_customer_care_interface': True,
    }
    context.update(_rp)
    
    return render(request, 'orders/customer_care_receipt.html', context)


@login_required
def customer_care_receipt_management(request):
    """Manage receipts for Customer Care - search and reprint by order number or date"""
    if not (request.user.is_customer_care() or request.user.is_owner() or
            request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, "Access denied. Customer Care or Owner role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_receipts'):
        messages.error(request, "You don't have permission to view receipts.")
        return redirect('orders:customer_care_dashboard')
    
    from cashier.models import Payment
    from restaurant.models import Product
    from django.db.models import Q
    
    owner = get_owner_filter(request.user)
    
    # Get search parameters
    search_query = request.GET.get('search', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    
    # Base queryset for payments
    _pq_ccpm = (
        Q(order__table_info__owner=owner) |
        Q(order__table_info__restaurant__main_owner=owner) |
        Q(order__table_info__restaurant__branch_owner=owner) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
        (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
    )
    payments = Payment.objects.filter(
        _pq_ccpm,
        is_voided=False
    )
    if request.user.is_customer_care():
        payments = payments.filter(order__ordered_by=request.user)   # own orders only (as in the app)
    payments = payments.select_related(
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

    payments = hide_closed(payments, request.user, prefix='order__')  # restaurant switch
    
    # Limit results for performance
    payments = payments[:50]
    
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
        'user': request.user,
        'waste_products': waste_products,
    }
    
    return render(request, 'orders/customer_care_receipt_management.html', context)

@login_required
def view_receipt(request, order_id):
    """View receipt for a paid order"""
    # Get the order - ensure user has permission to view it
    _order_qs = Order.objects.prefetch_related('order_items__product')
    if request.user.is_customer():
        order = get_object_or_404(_order_qs, id=order_id, ordered_by=request.user)
    elif request.user.is_customer_care():
        try:
            owner_filter = get_owner_filter(request.user)
            if owner_filter:
                _oq_ccod = (
                    Q(table_info__owner=owner_filter) |
                    Q(table_info__restaurant__main_owner=owner_filter) |
                    Q(table_info__restaurant__branch_owner=owner_filter) |
                    (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                    (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
                )
                _ccod_qs = _order_qs.filter(_oq_ccod)
                if request.user.is_customer_care():
                    _ccod_qs = _ccod_qs.filter(ordered_by=request.user)     # own orders only
                order = get_object_or_404(_ccod_qs, id=order_id)
            else:
                order = get_object_or_404(_order_qs, id=order_id)
        except PermissionDenied:
            messages.error(request, 'You are not associated with any restaurant.')
            return redirect('orders:my_orders')
    else:
        messages.error(request, 'Access denied.')
        return redirect('orders:my_orders')
    
    # Check if order is paid
    if order.payment_status != 'paid':
        messages.error(request, 'Receipt is only available for paid orders.')
        return redirect('orders:my_orders')
    
    # Get payment information
    payments = order.payments.filter(is_voided=False).select_related('processed_by').order_by('created_at')
    
    # Calculate totals
    subtotal = order.get_subtotal()
    tax_amount = order.get_tax_amount()
    # Happy-hour prices are already in each line's unit price: a separate discount line
    # worked out from today's promotion would count it twice
    discount_amount = Decimal('0')
    total_amount = order.total_amount

    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        # For branch owners, show the main restaurant name
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'

    context = {
        'order': order,
        'payments': payments,
        'subtotal': subtotal,
        'tax_amount': tax_amount,
        'discount_amount': discount_amount,
        'total_amount': total_amount,
        'restaurant_name': restaurant_name,
        'restaurant_owner': owner,
    }
    
    return render(request, 'orders/receipt.html', context)


@login_required
def print_kot(request, order_id):
    """
    Generate Kitchen Order Ticket (KOT) for kitchen staff
    
    KOT is printed when:
    - Order is placed by customer or customer care
    - Kitchen staff needs to reprint order details
    - Order is confirmed and needs kitchen preparation
    
    Accessible by: Kitchen staff, Customer care, Cashier, Owner, Administrator
    """
    # Get the order
    order = get_object_or_404(Order.objects.prefetch_related('order_items__product'), id=order_id)
    
    # Permission check - only staff can print KOT
    if not (request.user.is_kitchen_staff() or
            request.user.is_customer_care() or
            request.user.is_cashier() or
            request.user.is_owner() or
            request.user.is_main_owner() or
            request.user.is_branch_owner() or
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required to print KOT.')
        return redirect('orders:my_orders')
    
    # Check owner permission (ensure user can access this restaurant's order)
    try:
        if not request.user.is_administrator():
            owner_filter = get_owner_filter(request.user)
            if owner_filter:
                if order.table_info:
                    if (order.table_info.owner != owner_filter and
                            not getattr(order.table_info.restaurant, 'main_owner', None) == owner_filter and
                            not getattr(order.table_info.restaurant, 'branch_owner', None) == owner_filter):
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:kitchen_dashboard')
                elif order.order_type in ('delivery', 'pickup'):
                    ordered_by_owner = getattr(order.ordered_by, 'owner', None) if order.ordered_by else None
                    # Self-registered customers have no owner: their order carries restaurant_owner
                    if ordered_by_owner != owner_filter and order.restaurant_owner_id != owner_filter.id:
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:kitchen_dashboard')
                else:
                    messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                    return redirect('orders:kitchen_dashboard')
    except Exception:
        messages.error(request, 'Permission error. Please contact administrator.')
        return redirect('orders:kitchen_dashboard')
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    # Context for KOT template
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be printed.')
        return redirect('orders:kitchen_dashboard')
    # Print button: straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'kitchen', reprint=False)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/kot.html', context)


@login_required  
def reprint_kot(request, order_id):
    """
    Reprint Kitchen Order Ticket for existing order
    Same as print_kot but with a different message for tracking
    """
    # Permission check
    if not (request.user.is_kitchen_staff() or 
            request.user.is_customer_care() or 
            request.user.is_cashier() or
            request.user.is_owner() or 
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('orders:my_orders')
    
    # Get order with owner filtering to prevent cross-restaurant access
    _order_qs = Order.objects.prefetch_related('order_items__product')
    if request.user.is_administrator():
        order = get_object_or_404(_order_qs, id=order_id)
    else:
        owner_filter = get_owner_filter(request.user)
        if owner_filter:
            _oq_rk = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            order = get_object_or_404(_order_qs.filter(_oq_rk), id=order_id)
        else:
            order = get_object_or_404(_order_qs, id=order_id)
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be reprinted.')
        return redirect('orders:kitchen_dashboard')

    
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    # Reprint button: the copy goes straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'kitchen', reprint=True)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/kot.html', context)


@login_required
def print_bot(request, order_id):
    """
    Generate Bar Order Ticket (BOT) for bar staff
    
    BOT is printed when:
    - Order contains bar items
    - Bar staff needs to prepare drinks
    - Order is confirmed and needs bar preparation
    
    Accessible by: Bar staff, Customer care, Cashier, Owner, Administrator
    """
    # Get the order
    order = get_object_or_404(Order.objects.prefetch_related('order_items__product'), id=order_id)
    
    # Permission check - only staff can print BOT
    if not request.user.is_bar_staff() and not (
            request.user.is_customer_care() or 
            request.user.is_cashier() or
            request.user.is_owner() or 
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required to print BOT.')
        return redirect('orders:my_orders')
    
    # Check owner permission (ensure user can access this restaurant's order)
    try:
        if not request.user.is_administrator():
            owner_filter = get_owner_filter(request.user)
            if owner_filter:
                if order.table_info:
                    if (order.table_info.owner != owner_filter and
                            not getattr(order.table_info.restaurant, 'main_owner', None) == owner_filter and
                            not getattr(order.table_info.restaurant, 'branch_owner', None) == owner_filter):
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:bar_dashboard')
                elif order.order_type in ('delivery', 'pickup'):
                    ordered_by_owner = getattr(order.ordered_by, 'owner', None) if order.ordered_by else None
                    # Self-registered customers have no owner: their order carries restaurant_owner
                    if ordered_by_owner != owner_filter and order.restaurant_owner_id != owner_filter.id:
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:bar_dashboard')
                else:
                    messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                    return redirect('orders:bar_dashboard')
    except Exception:
        messages.error(request, 'Permission error. Please contact administrator.')
        return redirect('orders:bar_dashboard')
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    # Context for BOT template
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be printed.')
        return redirect('orders:bar_dashboard')
    # Print button: straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'bar', reprint=False)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/bot.html', context)


@login_required  
def reprint_bot(request, order_id):
    """
    Reprint Bar Order Ticket for existing order
    Same as print_bot but with a different message for tracking
    """
    # Permission check
    if not request.user.is_bar_staff() and not (
            request.user.is_customer_care() or 
            request.user.is_cashier() or
            request.user.is_owner() or 
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('orders:my_orders')
    
    # Get order with owner filtering to prevent cross-restaurant access
    _order_qs = Order.objects.prefetch_related('order_items__product')
    if request.user.is_administrator():
        order = get_object_or_404(_order_qs, id=order_id)
    else:
        owner_filter = get_owner_filter(request.user)
        if owner_filter:
            _oq_rb = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            order = get_object_or_404(_order_qs.filter(_oq_rb), id=order_id)
        else:
            order = get_object_or_404(_order_qs, id=order_id)
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be reprinted.')
        return redirect('orders:bar_dashboard')

    
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    # Reprint button: the copy goes straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'bar', reprint=True)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/bot.html', context)


@login_required
def print_buffet(request, order_id):
    """
    Generate Buffet Order Ticket (BUFFET) for buffet staff
    
    BUFFET is printed when:
    - Order contains buffet items
    - Buffet staff needs to prepare food
    - Order is confirmed and needs buffet preparation
    
    Accessible by: Buffet staff, Customer care, Cashier, Owner, Administrator
    """
    # Get the order
    order = get_object_or_404(Order.objects.prefetch_related('order_items__product'), id=order_id)
    
    # Permission check - only staff can print BUFFET
    if not request.user.is_buffet_staff() and not (
            request.user.is_customer_care() or 
            request.user.is_cashier() or
            request.user.is_owner() or 
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required to print BUFFET.')
        return redirect('orders:my_orders')
    
    # Check owner permission (ensure user can access this restaurant's order)
    try:
        if not request.user.is_administrator():
            owner_filter = get_owner_filter(request.user)
            if owner_filter:
                if order.table_info:
                    if (order.table_info.owner != owner_filter and
                            not getattr(order.table_info.restaurant, 'main_owner', None) == owner_filter and
                            not getattr(order.table_info.restaurant, 'branch_owner', None) == owner_filter):
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:buffet_dashboard')
                elif order.order_type in ('delivery', 'pickup'):
                    ordered_by_owner = getattr(order.ordered_by, 'owner', None) if order.ordered_by else None
                    # Self-registered customers have no owner: their order carries restaurant_owner
                    if ordered_by_owner != owner_filter and order.restaurant_owner_id != owner_filter.id:
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:buffet_dashboard')
                else:
                    messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                    return redirect('orders:buffet_dashboard')
    except Exception:
        messages.error(request, 'Permission error. Please contact administrator.')
        return redirect('orders:buffet_dashboard')
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    # Context for BUFFET template
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be printed.')
        return redirect('orders:buffet_dashboard')
    # Print button: straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'buffet', reprint=False)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/buffet.html', context)


@login_required  
def reprint_buffet(request, order_id):
    """
    Reprint Buffet Order Ticket for existing order
    Same as print_buffet but with a different message for tracking
    """
    # Permission check
    if not request.user.is_buffet_staff() and not (
            request.user.is_customer_care() or 
            request.user.is_cashier() or
            request.user.is_owner() or 
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('orders:my_orders')
    
    # Get order with owner filtering to prevent cross-restaurant access
    _order_qs = Order.objects.prefetch_related('order_items__product')
    if request.user.is_administrator():
        order = get_object_or_404(_order_qs, id=order_id)
    else:
        owner_filter = get_owner_filter(request.user)
        if owner_filter:
            _oq_rbuf = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            order = get_object_or_404(_order_qs.filter(_oq_rbuf), id=order_id)
        else:
            order = get_object_or_404(_order_qs, id=order_id)
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be reprinted.')
        return redirect('orders:buffet_dashboard')

    
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    # Reprint button: the copy goes straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'buffet', reprint=True)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/buffet.html', context)


@login_required
def print_service(request, order_id):
    """
    Generate Service Order Ticket (SERVICE) for service staff
    
    SERVICE is printed when:
    - Order contains service items
    - Service staff needs to prepare items
    - Order is confirmed and needs service preparation
    
    Accessible by: Service staff, Customer care, Cashier, Owner, Administrator
    """
    # Get the order
    order = get_object_or_404(Order.objects.prefetch_related('order_items__product'), id=order_id)
    
    # Permission check - only staff can print SERVICE
    if not request.user.is_service_staff() and not (
            request.user.is_customer_care() or 
            request.user.is_cashier() or
            request.user.is_owner() or 
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required to print SERVICE.')
        return redirect('orders:my_orders')
    
    # Check owner permission (ensure user can access this restaurant's order)
    try:
        if not request.user.is_administrator():
            owner_filter = get_owner_filter(request.user)
            if owner_filter:
                if order.table_info:
                    if (order.table_info.owner != owner_filter and
                            not getattr(order.table_info.restaurant, 'main_owner', None) == owner_filter and
                            not getattr(order.table_info.restaurant, 'branch_owner', None) == owner_filter):
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:service_dashboard')
                elif order.order_type in ('delivery', 'pickup'):
                    ordered_by_owner = getattr(order.ordered_by, 'owner', None) if order.ordered_by else None
                    # Self-registered customers have no owner: their order carries restaurant_owner
                    if ordered_by_owner != owner_filter and order.restaurant_owner_id != owner_filter.id:
                        messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                        return redirect('orders:service_dashboard')
                else:
                    messages.error(request, 'Access denied. This order belongs to a different restaurant.')
                    return redirect('orders:service_dashboard')
    except Exception:
        messages.error(request, 'Permission error. Please contact administrator.')
        return redirect('orders:service_dashboard')
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    # Context for SERVICE template
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be printed.')
        return redirect('orders:service_dashboard')
    # Print button: straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'service', reprint=False)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/service.html', context)


@login_required  
def reprint_service(request, order_id):
    """
    Reprint Service Order Ticket for existing order
    Same as print_service but with a different message for tracking
    """
    # Permission check
    if not request.user.is_service_staff() and not (
            request.user.is_customer_care() or 
            request.user.is_cashier() or
            request.user.is_owner() or 
            request.user.is_manager() or
            request.user.is_administrator()):
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('orders:my_orders')
    
    # Get order with owner filtering to prevent cross-restaurant access
    _order_qs = Order.objects.prefetch_related('order_items__product')
    if request.user.is_administrator():
        order = get_object_or_404(_order_qs, id=order_id)
    else:
        owner_filter = get_owner_filter(request.user)
        if owner_filter:
            _oq_rsvc = (
                Q(table_info__owner=owner_filter) |
                Q(table_info__restaurant__main_owner=owner_filter) |
                Q(table_info__restaurant__branch_owner=owner_filter) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner_filter) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner_filter)) |
                (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner_filter)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner_filter)))
            )
            order = get_object_or_404(_order_qs.filter(_oq_rsvc), id=order_id)
        else:
            order = get_object_or_404(_order_qs, id=order_id)
    
    # Get restaurant name - use main restaurant name for branch staff
    owner = _resolve_order_owner(order, request)
    if owner and owner.is_branch_owner():
        from restaurant.models import Restaurant
        branch_restaurant = Restaurant.objects.filter(
            branch_owner=owner,
            is_main_restaurant=False
        ).first()
        if branch_restaurant and branch_restaurant.parent_restaurant:
            restaurant_name = branch_restaurant.parent_restaurant.name
        else:
            restaurant_name = owner.restaurant_name
    else:
        restaurant_name = owner.restaurant_name if owner else 'Restaurant'
    
    if order.status == 'cancelled':
        messages.error(request, f'Order #{order.order_number} was cancelled: its ticket cannot be reprinted.')
        return redirect('orders:service_dashboard')

    
    context = {
        'order': order,
        'now': timezone.now(),
        'restaurant_name': restaurant_name,
    }
    # Reprint button: the copy goes straight to the station printer (no browser print window)
    _pp = _station_print_page(request, order, 'service', reprint=True)
    if not isinstance(_pp, dict):
        return _pp
    context.update(_pp)
    
    return render(request, 'orders/service.html', context)



@login_required
def request_bill(request, table_id):
    """Customer requests bill for their table"""
    if not request.user.is_customer():
        messages.error(request, 'Access denied. Customer privileges required.')
        return redirect('orders:my_orders')
    
    try:
        table = TableInfo.objects.get(id=table_id)
        
        # Get restaurant context from QR code session (not user ownership)
        selected_restaurant_id = request.session.get('selected_restaurant_id')
        
        if not selected_restaurant_id:
            messages.error(request, 'Restaurant context not found. Please scan QR code again.')
            return redirect('orders:my_orders')
        
        # Verify the table belongs to the restaurant from QR code session
        try:
            # Support all owner types: owner, main_owner, branch_owner
            current_restaurant = User.objects.get(
                id=selected_restaurant_id,
                role__name__in=['owner', 'main_owner', 'branch_owner']
            )
        except User.DoesNotExist:
            messages.error(request, 'Invalid restaurant context. Please scan QR code again.')
            return redirect('orders:my_orders')
        
        # Verify table belongs to the restaurant (handles both legacy owner FK and new restaurant FK)
        table_in_restaurant = TableInfo.objects.filter(
            Q(pk=table.id) & (
                Q(owner=current_restaurant) |
                Q(restaurant__main_owner=current_restaurant) |
                Q(restaurant__branch_owner=current_restaurant)
            )
        ).exists()
        if not table_in_restaurant:
            messages.error(request, 'You can only request bill for tables in the current restaurant.')
            return redirect('orders:my_orders')
        
        # Verify the customer has an active order at this specific table (prevents IDOR)
        if not Order.objects.filter(
            table_info=table,
            ordered_by=request.user,
            status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
            payment_status__in=['unpaid', 'partial']
        ).exists():
            messages.error(request, 'You do not have an active order at this table.')
            return redirect('orders:my_orders')
        
        # Check if there's already a pending bill request for this table
        existing_request = BillRequest.objects.filter(
            table_info=table,
            status='pending'
        ).first()
        
        if existing_request:
            messages.warning(request, f'Bill request already submitted for Table {table.tbl_no}. Staff will bring your bill shortly.')
        else:
            # Create new bill request
            bill_request = BillRequest.objects.create(
                table_info=table,
                requested_by=request.user,
                status='pending'
            )
            messages.success(request, f'Bill requested for Table {table.tbl_no}! Staff will bring your bill shortly.')
        
    except TableInfo.DoesNotExist:
        messages.error(request, 'Table not found.')
    except Exception as e:
        logger.error(f"Error in request_bill: {e}", exc_info=True)
        messages.error(request, 'An error occurred. Please try again.')
    
    return redirect('orders:my_orders')


@login_required
def mark_bill_request_completed(request, request_id):
    """Staff marks bill request as completed"""
    if not (request.user.is_customer_care() or request.user.is_owner() or
            request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_cashier() or request.user.is_manager()):
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('orders:my_orders')
    if not request.user.has_feature('process_payments'):
        messages.error(request, "You don't have permission to process payments.")
        return redirect('restaurant:home')
    
    try:
        bill_request = BillRequest.objects.get(id=request_id)
        
        # Check ownership using Q-filter (handles both legacy owner FK and new restaurant FK)
        owner = request.user.get_owner()
        if owner:
            if not bill_request.table_info:
                table_belongs = False
            else:
                table_belongs = TableInfo.objects.filter(
                    Q(pk=bill_request.table_info_id) & (
                        Q(owner=owner) |
                        Q(restaurant__main_owner=owner) |
                        Q(restaurant__branch_owner=owner)
                    )
                ).exists()
            if not table_belongs:
                messages.error(request, 'Access denied.')
                return redirect('orders:customer_care_dashboard')
        
        # Mark as completed
        bill_request.status = 'completed'
        bill_request.completed_by = request.user
        bill_request.completed_at = timezone.now()
        bill_request.save()
        
        tbl_no = bill_request.table_info.tbl_no if bill_request.table_info else 'N/A'
        messages.success(request, f'Bill request for Table {tbl_no} marked as completed.')
        
    except BillRequest.DoesNotExist:
        messages.error(request, 'Bill request not found.')
    
    return redirect('orders:customer_care_dashboard')


# ============================================================================
# MULTI-CUSTOMER OCCUPIED TABLE ORDERING
# ============================================================================

@require_restaurant_context
@require_table_selection
def choose_order_action(request):
    """
    Let customer choose action when table is occupied:
    - Add to existing order (if they have one)
    - Create new order (always available)
    Works for all plans: SINGLE, PRO main, PRO branches
    """
    # Get table from session
    table_number = request.session.get('selected_table')
    table_id = request.session.get('selected_table_id')
    restaurant = validate_session_restaurant_id(request.session)
    
    if not table_number or not table_id:
        messages.error(request, 'Table selection lost. Please select a table again.')
        return redirect('orders:select_table')
    
    try:
        # Get table - works with both owner and restaurant fields (all plans)
        if restaurant:
            # Filter by owner (legacy) OR restaurant (new hierarchical)
            table = TableInfo.objects.filter(
                Q(id=table_id, owner=restaurant) |
                Q(id=table_id, restaurant__main_owner=restaurant) |
                Q(id=table_id, restaurant__branch_owner=restaurant)
            ).first()
        else:
            owner_filter = get_owner_filter(request.user)
            table = TableInfo.objects.filter(
                Q(id=table_id, owner=owner_filter) |
                Q(id=table_id, restaurant__main_owner=owner_filter) |
                Q(id=table_id, restaurant__branch_owner=owner_filter)
            ).first()
        
        if not table:
            messages.error(request, 'Table not found.')
            return redirect('orders:select_table')
        
        # Get all active orders at this table
        active_orders = table.get_active_orders()
        
        # Get current user's active orders at this table (including orders they entered for CC)
        _mine_q = Q(ordered_by=request.user) | Q(entered_by=request.user)
        _day_start, _day_end = _local_day_range()          # "add to my order": today's orders only
        customer_orders = active_orders.filter(_mine_q, created_at__gte=_day_start, created_at__lt=_day_end)

        # Get other customers' orders at this table
        other_orders_count = active_orders.exclude(_mine_q).count()
        
        if request.method == 'POST':
            action = request.POST.get('action')
            
            if action == 'new':
                # Create new order - clear any existing cart and go to menu
                request.session['cart'] = {}
                request.session['order_mode'] = 'new'
                request.session.pop('add_to_order_id', None)
                messages.info(request, f'Creating new order at Table {table.tbl_no}')
                return redirect('restaurant:menu')

            elif action == 'add':
                # Add to existing order - redirect to order selection
                return redirect('orders:add_to_existing_order')
        
        context = {
            'table': table,
            'customer_orders': customer_orders,
            'other_orders_count': other_orders_count,
            'total_orders': active_orders.count(),
            'has_customer_orders': customer_orders.exists(),
            'restaurant_name': request.session.get('selected_restaurant_name', 'Restaurant')
        }
        
        return render(request, 'orders/choose_order_action.html', context)
        
    except Exception as e:
        logger.error(f"Error in choose_order_action: {e}", exc_info=True)
        messages.error(request, 'An error occurred. Please try again.')
        return redirect('orders:select_table')


@require_restaurant_context
@require_table_selection
def add_to_existing_order(request):
    """
    Show order selection page for adding items to existing order
    Only handles GET - selection of which order to add to
    POST is handled by place_order
    """
    # Get table from session
    table_number = request.session.get('selected_table')
    table_id = request.session.get('selected_table_id')
    restaurant = validate_session_restaurant_id(request.session)
    
    if not table_number or not table_id:
        messages.error(request, 'Table selection lost. Please select a table again.')
        return redirect('orders:select_table')
    
    # Only handle GET - show order selection
    try:
        # Get table
        if restaurant:
            table = TableInfo.objects.filter(
                Q(id=table_id, owner=restaurant) |
                Q(id=table_id, restaurant__main_owner=restaurant) |
                Q(id=table_id, restaurant__branch_owner=restaurant)
            ).first()
        else:
            owner_filter = get_owner_filter(request.user)
            table = TableInfo.objects.filter(
                Q(id=table_id, owner=owner_filter) |
                Q(id=table_id, restaurant__main_owner=owner_filter) |
                Q(id=table_id, restaurant__branch_owner=owner_filter)
            ).first()
        
        if not table:
            messages.error(request, 'Table not found.')
            return redirect('orders:select_table')
        
        # Get customer's active orders at this table (include orders entered on behalf of CC) —
        # today's only, as in the app: items added to a days-old forgotten order showed on no list
        _day_start, _day_end = _local_day_range()
        customer_orders = Order.objects.filter(
            Q(ordered_by=request.user) | Q(entered_by=request.user),
            table_info=table,
            status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
            payment_status__in=['unpaid', 'partial'],
            created_at__gte=_day_start, created_at__lt=_day_end,
        ).select_related('table_info').prefetch_related('order_items__product').order_by('-created_at')
        
        if not customer_orders.exists():
            messages.error(request, 'You have no active orders at this table.')
            return redirect('orders:choose_order_action')
        
        # Handle POST - order selection
        if request.method == 'POST':
            order_id = request.POST.get('order_id')
            if not order_id:
                messages.error(request, 'Please select an order.')
                return redirect('orders:add_to_existing_order')
            
            # Store order ID for adding items
            request.session['add_to_order_id'] = order_id
            request.session['order_mode'] = 'add'
            messages.info(request, 'Select items to add to your order.')
            return redirect('restaurant:menu')
        
        # GET - show order selection
        context = {
            'table': table,
            'customer_orders': customer_orders,
            'restaurant': restaurant,
            'restaurant_name': request.session.get('selected_restaurant_name', 'Restaurant')
        }
        return render(request, 'orders/select_order_to_add.html', context)
        
    except Exception as e:
        logger.error(f"Error showing order selection: {str(e)}", exc_info=True)
        messages.error(request, 'Error loading orders.')
        return redirect('orders:choose_order_action')


def handle_add_to_existing_order(request, order_id, cart):
    """
    Helper function to add cart items to an existing order
    Called from place_order when add_to_order_id is set
    Works for all plans: SINGLE, PRO main, PRO branches
    """
    new_items = []  # Store new items for printing after transaction
    order_number = None
    
    try:
        with transaction.atomic():
            # Get the order — accept orders placed by OR entered by this user
            _day_start, _day_end = _local_day_range()       # today's open orders only (see above)
            order = Order.objects.select_for_update(of=('self',)).filter(
                Q(ordered_by=request.user) | Q(entered_by=request.user),
                id=order_id,
                status__in=['pending', 'confirmed', 'preparing', 'ready', 'served'],
                payment_status__in=['unpaid', 'partial'],
                created_at__gte=_day_start, created_at__lt=_day_end,
            ).get()
            
            order_number = order.order_number  # Store for later use
            
            # Verify order belongs to correct restaurant (all plans)
            # Uses Q-filter pattern to handle both legacy owner FK and new restaurant FK
            restaurant = validate_session_restaurant_id(request.session)
            if not restaurant:
                # Fallback for staff users whose session may not carry selected_restaurant_id
                restaurant = request.user.get_owner()

            if restaurant:
                if order.table_info_id:
                    table_in_restaurant = TableInfo.objects.filter(
                        Q(pk=order.table_info_id) & (
                            Q(owner=restaurant) |
                            Q(restaurant__main_owner=restaurant) |
                            Q(restaurant__branch_owner=restaurant)
                        )
                    ).exists()
                else:
                    # Delivery/pickup order: no table — check the restaurant it was placed with
                    table_in_restaurant = (order.restaurant_owner_id or getattr(order.ordered_by, 'owner_id', None)) == restaurant.id
                if not table_in_restaurant:
                    request.session.pop('add_to_order_id', None)
                    request.session.pop('order_mode', None)
                    messages.error(request, 'Order does not belong to this restaurant.')
                    return redirect('orders:select_table')

            # Determine owner filter for product scoping
            owner_filter = restaurant or get_owner_filter(request.user)

            # Add new items to order
            total_added = Decimal('0.00')
            # Only the order's own restaurant's products (a main owner's filter also covers branches)
            if order.table_info_id and order.table_info.restaurant_id:
                _menu_q = (Q(main_category__restaurant_id=order.table_info.restaurant_id) |
                           Q(main_category__restaurant__isnull=True, main_category__owner=owner_filter))
            else:
                _menu_q = _customer_product_q(request.session, owner_filter)
            for product_id, item in cart.items():
                product = Product.objects.select_for_update(of=('self',)).filter(
                    _menu_q,
                    id=product_id,
                ).first()
                
                if not product:
                    raise Exception(f'Product not available')
                
                # SECURITY: always re-fetch the authoritative price from the database.
                # Never trust the client-supplied session cart price — it can be tampered.
                unit_price_paid = product.get_current_price()
                
                # Create new order item with authoritative price
                order_item = OrderItem.objects.create(
                    order=order,
                    product=product,
                    quantity=item['quantity'],
                    unit_price=unit_price_paid
                )
                
                new_items.append(order_item)

                # Stock: never below 0 — the line remembers what it really took
                take_for_item(order_item)

                total_added += unit_price_paid * item['quantity']
            
            # Update order total — total_amount is tax-inclusive, so gross the added subtotal
            # Keep the rate the order was charged at, for every order type — today's rate may have
            # changed since (items already include the new ones). Same rule as the app.
            _sub_before = order.get_subtotal() - total_added
            tax_rate = order.charged_tax_rate(_sub_before)
            # Same formula and rounding as when the order was placed, for the new food subtotal
            order.total_amount = order.total_for_subtotal(_sub_before + total_added, tax_rate)
            order.save(update_fields=['total_amount'])

            # Log the action
            log_security_event(
                event_type='order_status_change',
                user=request.user,
                description=f"Added {len(cart)} items to Order {order.order_number}",
                ip_address=get_client_ip(request),
                extra_data={
                    'order_id': order.id,
                    'order_number': order.order_number,
                    'items_added': len(cart),
                    'amount_added': str(total_added)
                }
            )
            
            # Send real-time notifications (non-critical, wrapped in try-except)
            try:
                restaurant_id = (restaurant or owner_filter).id
                _ws_send_on_commit(
                    f'restaurant_{restaurant_id}',
                    {
                        'type': 'order_updated',
                        'order_id': str(order.id),
                        'order_number': order.order_number,
                        'message': f'Items added to Order #{order.order_number}',
                        'timestamp': timezone.now().isoformat()
                    }
                )
            except Exception as ws_error:
                logger.warning(f"WebSocket notification failed (non-critical): {ws_error}")
        
        # Transaction committed successfully - now safe to show success message and print
        
        # Clear cart and add_to_order mode
        if 'cart' in request.session:
            del request.session['cart']
        if 'add_to_order_id' in request.session:
            del request.session['add_to_order_id']
        if 'order_mode' in request.session:
            del request.session['order_mode']
        request.session.modified = True
        
        # Auto-print ONLY the newly added items (not the whole order)
        try:
            logger.info(f"Auto-printing {len(new_items)} new items for Order #{order_number}")
            # Re-fetch the order outside the transaction lock
            order = Order.objects.get(order_number=order_number)
            print_result = auto_print_new_items(order, new_items)
            if print_result.get('kot_printed'):
                messages.success(request, '🖨️ Additional KOT printed!')
            if print_result.get('bot_printed'):
                messages.success(request, '🖨️ Additional BOT printed!')
            if print_result.get('buffet_printed'):
                messages.success(request, '🖨️ Additional BUFFET ticket printed!')
            if print_result.get('service_printed'):
                messages.success(request, '🖨️ Additional SERVICE ticket printed!')
        except Exception as e:
            # Don't fail the whole operation if printing fails
            logger.warning(f"Auto-print of new items failed (non-critical): {e}")
        
        # Show success message AFTER transaction commits
        messages.success(request, f'✅ Added {len(new_items)} items to Order #{order_number}!')
        return redirect('orders:select_table')
            
    except Order.DoesNotExist:
        messages.error(request, 'Order not found or already completed.')
        # Clear the invalid order ID
        if 'add_to_order_id' in request.session:
            del request.session['add_to_order_id']
        if 'order_mode' in request.session:
            del request.session['order_mode']
        request.session.modified = True
        return redirect('orders:select_table')
    except Exception as e:
        logger.error(f'Error adding items to order: {str(e)}', exc_info=True)
        messages.error(request, 'Error adding items to order. Please try again.')
        return redirect('orders:view_cart')


@login_required
def customer_care_reports(request):
    """Customer Care Reports - showing only their own orders and sales"""
    from reports.forecast import NOT_SOLD
    if not (request.user.is_customer_care() or request.user.is_owner() or
            request.user.is_main_owner() or request.user.is_branch_owner() or request.user.is_manager()):
        messages.error(request, "Access denied. Customer Care or management role required.")
        return redirect('accounts:profile')
    if not request.user.has_feature('view_reports'):
        messages.error(request, "You don't have permission to view reports.")
        return redirect('orders:customer_care_dashboard')
    
    from django.utils import timezone
    from django.db.models import Sum, Count, Q
    from datetime import datetime, timedelta
    
    owner = get_owner_filter(request.user)
    
    # Get filter parameters
    period = request.GET.get('period', 'today')
    payment_status = request.GET.get('payment_status', 'all')
    category_id = request.GET.get('category_id', 'all')
    subcategory_id = request.GET.get('subcategory_id', 'all')
    station_filter = request.GET.get('station_filter', 'all')
    from_date = request.GET.get('from_date')
    to_date = request.GET.get('to_date')
    
    # Base queryset - customer care sees only their own orders
    orders = Order.objects.filter(
        Q(table_info__owner=owner) |
        Q(table_info__restaurant__main_owner=owner) |
        Q(table_info__restaurant__branch_owner=owner) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner=owner) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner=owner)) |
        (Q(order_type__in=['delivery', 'pickup'], ordered_by__owner__in=managed_owner_ids(owner)) | Q(order_type__in=['delivery', 'pickup'], restaurant_owner__in=managed_owner_ids(owner))),
        ordered_by=request.user,
    ).exclude(status__in=NOT_SOLD).exclude(payment_status='staff_meal').distinct()   # cancelled / not-sold orders and staff meals are not sales
    
    # Apply period filter — use local EAT date so midnight-to-3am orders aren't lost
    from django.utils.timezone import localtime
    today = localtime(timezone.now()).date()
    if period == 'today':
        orders = orders.filter(created_at__date=today)
    elif period == 'weekly':
        week_start = today - timedelta(days=today.weekday())
        orders = orders.filter(created_at__date__gte=week_start)
    elif period == 'monthly':
        month_start = today.replace(day=1)
        orders = orders.filter(created_at__date__gte=month_start)
    elif period == 'yearly':
        year_start = today.replace(month=1, day=1)
        orders = orders.filter(created_at__date__gte=year_start)
    
    # Apply custom date range if provided
    if from_date:
        try:
            from_date_obj = datetime.strptime(from_date, '%Y-%m-%d').date()
            orders = orders.filter(created_at__date__gte=from_date_obj)
        except ValueError:
            pass
    
    if to_date:
        try:
            to_date_obj = datetime.strptime(to_date, '%Y-%m-%d').date()
            orders = orders.filter(created_at__date__lte=to_date_obj)
        except ValueError:
            pass
    
    # Apply payment status filter (before related filters)
    if payment_status == 'paid':
        orders = orders.filter(payment_status='paid')
    elif payment_status == 'unpaid':
        orders = orders.filter(payment_status='unpaid')
    elif payment_status == 'partial':
        orders = orders.filter(payment_status='partial')
    
    # Store order IDs before applying related filters to avoid duplicates
    order_ids = list(orders.values_list('id', flat=True))
    
    # Apply category filter
    if category_id != 'all':
        filtered_order_ids = OrderItem.objects.filter(
            order_id__in=order_ids,
            product__main_category_id=category_id
        ).values_list('order_id', flat=True).distinct()
        order_ids = list(filtered_order_ids)
    
    # Apply subcategory filter
    if subcategory_id != 'all':
        filtered_order_ids = OrderItem.objects.filter(
            order_id__in=order_ids,
            product__sub_category_id=subcategory_id
        ).values_list('order_id', flat=True).distinct()
        order_ids = list(filtered_order_ids)
    
    # Apply station filter
    if station_filter != 'all':
        filtered_order_ids = OrderItem.objects.filter(
            order_id__in=order_ids,
            product__station=station_filter
        ).values_list('order_id', flat=True).distinct()
        order_ids = list(filtered_order_ids)
    
    # Get final filtered orders
    orders = Order.objects.filter(id__in=order_ids).select_related('table_info').prefetch_related(
        'order_items__product__main_category',
        'order_items__product__sub_category',
        'payments'
    ).order_by('-created_at')
    
    # Calculate statistics — single aggregate (6→2 queries, avoids double-count from order_items JOIN)
    _agg = orders.aggregate(
        total_revenue=Sum('total_amount'),
        total_orders=Count('id'),
        paid_orders=Count('id', filter=Q(payment_status='paid')),
        unpaid_orders=Count('id', filter=Q(payment_status='unpaid')),
        partial_orders=Count('id', filter=Q(payment_status='partial')),
    )
    total_revenue = _agg['total_revenue'] or 0
    total_orders = _agg['total_orders'] or 0
    total_items = OrderItem.objects.filter(order_id__in=order_ids).aggregate(total=Sum('quantity'))['total'] or 0
    avg_order_value = total_revenue / total_orders if total_orders > 0 else 0
    
    # Get currency symbol from owner's profile (customer care inherits from owner)
    currency_symbol = request.user.get_currency_symbol()
    
    # Payment status breakdown (from combined aggregate above)
    paid_orders = _agg['paid_orders'] or 0
    unpaid_orders = _agg['unpaid_orders'] or 0
    partial_orders = _agg['partial_orders'] or 0
    
    # Get categories and subcategories for dropdown
    from restaurant.models import MainCategory, SubCategory
    _cq_cc = (
        Q(owner=owner) |
        Q(restaurant__main_owner=owner) |
        Q(restaurant__branch_owner=owner)
    )
    categories = MainCategory.objects.filter(_cq_cc).distinct().order_by('name')
    subcategories = SubCategory.objects.filter(
        Q(main_category__owner=owner) |
        Q(main_category__restaurant__main_owner=owner) |
        Q(main_category__restaurant__branch_owner=owner)
    ).distinct().order_by('name')
    
    # Handle export requests
    export_format = request.GET.get('export')
    
    if export_format == 'csv':
        import csv
        from django.http import HttpResponse
        
        # Get currency symbol
        currency_symbol = request.user.get_currency_symbol()
        
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="customer_care_report_{timezone.now().strftime("%Y%m%d_%H%M%S")}.csv"'
        
        writer = csv.writer(response)
        writer.writerow(['Order #', 'Date', 'Time', 'Table', 'Items', 'Category', 'Sub Category', 'Station', 'Total Amount', 'Payment Status', 'Customer Care'])
        
        for order in orders:
            items_list = []
            categories_list = []
            subcategories_list = []
            stations_list = []
            
            for item in order.order_items.all():
                items_list.append(f"{_safe_csv(item.product.name if item.product else '[deleted]')} x{item.quantity}")
                categories_list.append(_safe_csv(item.product.main_category.name) if item.product and item.product.main_category else '-')
                subcategories_list.append(_safe_csv(item.product.sub_category.name) if item.product and item.product.sub_category else '-')
                stations_list.append(item.product.station.upper() if item.product and item.product.station else '-')
            
            writer.writerow([
                order.order_number,
                order.created_at.strftime('%Y-%m-%d'),
                order.created_at.strftime('%H:%M:%S'),
                order.table_info.tbl_no if order.table_info else 'N/A',
                ', '.join(items_list),
                ', '.join(categories_list),
                ', '.join(subcategories_list),
                ', '.join(stations_list),
                f"{currency_symbol}{order.total_amount:.2f}",
                order.payment_status.upper(),
                _safe_csv(request.user.get_full_name() or request.user.username)
            ])
        
        return response
    
    elif export_format == 'pdf':
        from django.http import HttpResponse
        from reportlab.lib.pagesizes import letter, landscape
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import inch
        from io import BytesIO
        
        # Get currency symbol
        currency_symbol = request.user.get_currency_symbol()
        
        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=landscape(letter), rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=18)
        
        elements = []
        styles = getSampleStyleSheet()
        
        # Title
        title_style = ParagraphStyle(
            'CustomTitle',
            parent=styles['Heading1'],
            fontSize=16,
            textColor=colors.HexColor('#2c5282'),
            spaceAfter=30,
            alignment=1
        )
        elements.append(Paragraph(f"Customer Care Sales Report - {request.user.get_full_name() or request.user.username}", title_style))
        elements.append(Paragraph(f"Generated: {timezone.now().strftime('%B %d, %Y at %H:%M')}", styles['Normal']))
        elements.append(Spacer(1, 0.3*inch))
        
        # Summary statistics
        summary_data = [
            ['Total Revenue', 'Total Orders', 'Items Sold'],
            [f"{currency_symbol}{total_revenue:.2f}", str(total_orders), str(total_items)]
        ]
        summary_table = Table(summary_data, colWidths=[2.5*inch, 2.5*inch, 2.5*inch])
        summary_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2c5282')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 12),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
            ('GRID', (0, 0), (-1, -1), 1, colors.black)
        ]))
        elements.append(summary_table)
        elements.append(Spacer(1, 0.3*inch))
        
        # Orders table
        table_data = [['Order #', 'Date & Time', 'Table', 'Items', 'Total', 'Payment']]
        
        for order in orders:
            _items = list(order.order_items.all())  # Uses prefetch cache
            items_str = ', '.join([f"{(item.product.name if item.product else '[deleted]')} x{item.quantity}" for item in _items[:3]])
            if len(_items) > 3:
                items_str += '...'
            
            table_data.append([
                order.order_number,
                order.created_at.strftime('%m/%d/%y %H:%M'),
                order.table_info.tbl_no if order.table_info else 'N/A',
                Paragraph(items_str, styles['Normal']),
                f"{currency_symbol}{order.total_amount:.2f}",
                order.payment_status.upper()
            ])
        
        order_table = Table(table_data, colWidths=[1.3*inch, 1.5*inch, 0.8*inch, 3*inch, 1.2*inch, 1.2*inch])
        order_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2c5282')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 10),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('BACKGROUND', (0, 1), (-1, -1), colors.white),
            ('GRID', (0, 0), (-1, -1), 1, colors.grey),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(order_table)
        
        doc.build(elements)
        
        pdf = buffer.getvalue()
        buffer.close()
        
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="customer_care_report_{timezone.now().strftime("%Y%m%d_%H%M%S")}.pdf"'
        response.write(pdf)
        
        return response
    
    context = {
        'orders': orders,
        'period': period,
        'payment_status': payment_status,
        'category_id': category_id,
        'subcategory_id': subcategory_id,
        'station_filter': station_filter,
        'from_date': from_date,
        'to_date': to_date,
        'total_revenue': total_revenue,
        'total_orders': total_orders,
        'total_items': total_items,
        'avg_order_value': avg_order_value,
        'paid_orders': paid_orders,
        'unpaid_orders': unpaid_orders,
        'partial_orders': partial_orders,
        'categories': categories,
        'subcategories': subcategories,
        'user': request.user,
        'currency_symbol': currency_symbol,
        'waste_products': Product.objects.filter(
            Q(main_category__owner=owner) |
            Q(main_category__restaurant__main_owner=owner) |
            Q(main_category__restaurant__branch_owner=owner)
        ).select_related('main_category', 'sub_category').distinct().order_by('name') if owner else Product.objects.none(),
    }
    
    return render(request, 'orders/customer_care_reports.html', context)


@login_required
def cancel_order_item(request, item_id):
    """Cancel individual item from an order - works for all plans"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Invalid request method'}, status=405)
    
    # Check permissions - customer care, cashier, or owners can cancel items
    if not (request.user.is_customer_care() or request.user.is_cashier() or
            request.user.is_owner() or request.user.is_main_owner() or
            request.user.is_branch_owner() or request.user.is_kitchen_staff() or
            request.user.is_manager()):
        return JsonResponse({'error': 'Access denied'}, status=403)
    if not request.user.has_feature('cancel_orders'):
        return JsonResponse({'error': 'Access denied'}, status=403)
    
    try:
        # Get owner filter for multi-tenant support (SINGLE, PRO main, PRO branches)
        owner = get_owner_filter(request.user)
        
        # Get the order item with owner filtering — use filter+first() so a
        # missing/cross-tenant item returns 404, not 500 via get_object_or_404
        _oiq = (
            Q(order__table_info__owner=owner) |
            Q(order__table_info__restaurant__main_owner=owner) |
            Q(order__table_info__restaurant__branch_owner=owner) |
            (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner=owner) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner=owner)) |
            (Q(order__order_type__in=['delivery', 'pickup'], order__ordered_by__owner__in=managed_owner_ids(owner)) | Q(order__order_type__in=['delivery', 'pickup'], order__restaurant_owner__in=managed_owner_ids(owner)))
        )
        item = OrderItem.objects.filter(_oiq, id=item_id).first()
        if item is None:
            return JsonResponse({'error': 'Order item not found'}, status=404)
        order = item.order
        
        # Validations
        if order.status == 'cancelled':
            return JsonResponse({'error': 'Cannot cancel item from a cancelled order'}, status=400)
        
        # EasyFix Marketplace add-on: the marketplace can't take partial changes.
        if order.is_marketplace_order():
            return JsonResponse({'error': "Marketplace orders can't be changed item by item — "
                                          "cancel the order or call the customer."}, status=400)
        
        if order.payment_status == 'paid':
            return JsonResponse({'error': 'Cannot cancel item from a fully paid order'}, status=400)
        
        # Check if this is the last item in the order
        if order.order_items.count() <= 1:
            return JsonResponse({
                'error': 'Cannot cancel the last item. Please cancel the entire order instead.'
            }, status=400)
        
        # Get cancellation reason
        import json
        try:
            data = json.loads(request.body) if request.body else {}
        except (ValueError, UnicodeDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        reason = (str(data.get('reason') or '') or 'Item cancelled by staff').strip()
        
        # Store item details before deletion
        item_name = item.product.name if item.product else '[deleted product]'
        item_quantity = item.quantity
        item_price = item.unit_price
        item_total = item.get_subtotal()

        with transaction.atomic():
            # Restore stock if product stock tracking is enabled
            if item.product:
                restored = give_back(item)     # exactly what this line took (stock never below 0)
                logger.info(f"Restored {restored} units of {item.product.name} to stock")

            # The rate this order was actually charged (not today's rate, which may have changed),
            # worked out BEFORE the item is removed
            tax_rate = order.charged_tax_rate()

            # Recalculate order total (tax + delivery fee as charged) after item cancellation
            subtotal = sum(oi.get_subtotal() for oi in order.order_items.select_related('product').all()
                           if oi.pk != item.pk)
            new_total = order.total_for_subtotal(subtotal, tax_rate)
            if order.payment_status == 'staff_meal':
                new_total = subtotal                    # staff meals: menu value, no tax or fee
            paid = order.payments.filter(is_voided=False).aggregate(t=Sum('amount'))['t'] or Decimal('0')
            if new_total < paid:
                # Removing it would leave the customer owed money: void/refund at the cashier first
                transaction.set_rollback(True)
                return JsonResponse({'error': 'This item is already paid for. Void the payment at the cashier '
                                              'first, then remove it.'}, status=400)

            # Delete the item
            item.delete()
            order.total_amount = new_total
            if order.payment_status != 'staff_meal':   # a staff meal stays a staff meal
                order.payment_status = ('paid' if paid >= new_total else 'partial') if paid > 0 else 'unpaid'
            if order.payment_status == 'paid':
                order.release_table()                  # fully paid now: the table is free (as the app does)
            order.save(update_fields=['total_amount', 'payment_status'])

        logger.info(
            f"Item cancelled: {item_name} x{item_quantity} (${item_total}) "
            f"from Order #{order.order_number} by {request.user.username}. "
            f"Reason: {reason}"
        )

        return JsonResponse({
            'success': True,
            'message': f'Item "{item_name}" cancelled successfully',
            'new_total': float(order.total_amount),
            'remaining_items': order.order_items.count()
        })
        
    except Exception as e:
        logger.error(f'Error cancelling order item: {str(e)}', exc_info=True)
        return JsonResponse({'error': 'Error cancelling item. Please try again.'}, status=500)

