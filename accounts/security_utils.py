"""
Security Utilities for Restaurant Ordering System
Provides session validation, input sanitization, and audit logging
"""

import logging
import bleach
from functools import wraps
from django.http import JsonResponse
from django.shortcuts import redirect
from django.contrib import messages
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.utils import timezone
from decimal import Decimal, InvalidOperation

logger = logging.getLogger(__name__)


# ============================================================================
# SESSION VALIDATION
# ============================================================================

def validate_session_restaurant_id(session):
    """
    Validate and sanitize the selected_restaurant_id from session.
    Returns the restaurant owner User object or None if invalid.
    """
    from accounts.models import User
    
    restaurant_id = session.get('selected_restaurant_id')
    if not restaurant_id:
        return None
    
    # Validate it's an integer
    try:
        restaurant_id = int(restaurant_id)
    except (ValueError, TypeError):
        logger.warning(f"Invalid restaurant_id in session: {restaurant_id}")
        # Clear invalid session data
        if 'selected_restaurant_id' in session:
            del session['selected_restaurant_id']
        return None
    
    # Validate the restaurant exists and is an owner
    try:
        restaurant = User.objects.get(
            id=restaurant_id,
            role__name__in=['owner', 'main_owner', 'branch_owner'],
            is_active=True
        )
    except User.DoesNotExist:
        logger.warning(f"Restaurant owner not found for id: {restaurant_id}")
        if 'selected_restaurant_id' in session:
            del session['selected_restaurant_id']
        return None

    # Customers may only use a restaurant that is open right now: not deactivated,
    # and its (main) subscription not expired or blocked. Same rule as the mobile API.
    if not restaurant_open_for_customers(restaurant):
        logger.info(f"Restaurant {restaurant_id} in session is not open for customers")
        if 'selected_restaurant_id' in session:
            del session['selected_restaurant_id']
        return None
    return restaurant


def restaurant_open_for_customers(owner):
    """
    True if customers may order from this owner account's restaurant right now
    (Restaurant.open_owner(): restaurant active, owner active, subscription not
    expired/blocked). Legacy owners without a Restaurant row: subscription check only.
    """
    from restaurant.models_restaurant import Restaurant
    from accounts.models import RestaurantSubscription
    restaurant_obj = Restaurant.for_owner(owner)
    if restaurant_obj is not None:
        return restaurant_obj.open_owner() is not None
    sub = RestaurantSubscription.objects.filter(restaurant_owner=owner).first()
    return not (sub is not None and not sub.is_active)


# Session keys that belong to one restaurant: the cart and anything tied to it.
RESTAURANT_BOUND_SESSION_KEYS = ('cart', 'selected_table', 'selected_table_id',
                                 'add_to_order_id', 'order_mode')


def set_session_restaurant(session, owner_id):
    """
    Select the restaurant (owner account id) for this session. Switching to a DIFFERENT
    restaurant empties the cart and table, so items from two restaurants never mix.
    """
    previous = session.get('selected_restaurant_id')
    if previous is not None and str(previous) != str(owner_id):
        for key in RESTAURANT_BOUND_SESSION_KEYS:
            session.pop(key, None)
    session['selected_restaurant_id'] = owner_id


def validate_session_table(session, restaurant=None):
    """
    Validate the selected_table from session.
    Returns (table_number, table_id) tuple or (None, None) if invalid.
    """
    from restaurant.models import TableInfo
    
    table_number = session.get('selected_table')
    table_id = session.get('selected_table_id')
    
    if not table_number:
        return None, None
    
    # Sanitize table number: what the admin allows when tables are made (letters, numbers,
    # spaces, hyphens) plus underscores. Spaces used to be refused here, so on the website an
    # order for a table like "ROOM 122" was silently not placed (85 live tables).
    import re
    if not re.match(r'^[\w\- ]{1,50}$', str(table_number)) or not str(table_number).strip():
        logger.warning(f"Invalid table number format: {table_number}")
        _clear_table_session(session)
        return None, None
    
    # Validate table exists if we have table_id
    if table_id:
        try:
            table_id = int(table_id)
            if restaurant:
                from django.db.models import Q as _Q
                _tq = (
                    _Q(owner=restaurant) |
                    _Q(restaurant__main_owner=restaurant) |
                    _Q(restaurant__branch_owner=restaurant)
                )
                TableInfo.objects.filter(_tq, id=table_id, tbl_no=table_number).distinct().get()
            else:
                TableInfo.objects.get(id=table_id, tbl_no=table_number)
        except (ValueError, TypeError, TableInfo.DoesNotExist):
            logger.warning(f"Table validation failed: {table_number} (id: {table_id})")
            _clear_table_session(session)
            return None, None
    
    return table_number, table_id


def _clear_table_session(session):
    """Clear table-related session data"""
    for key in ['selected_table', 'selected_table_id', 'selected_restaurant_owner']:
        if key in session:
            del session[key]


def validate_cart_data(cart):
    """
    Validate and sanitize cart data from session.
    Returns sanitized cart dict or empty dict if invalid.
    """
    from restaurant.models import Product
    
    if not isinstance(cart, dict):
        return {}
    
    sanitized_cart = {}
    
    for product_id, item in cart.items():
        # Validate product_id is numeric
        try:
            pid = int(product_id)
        except (ValueError, TypeError):
            continue
        
        # Validate item structure
        if not isinstance(item, dict):
            continue
        
        # Validate required fields
        try:
            quantity = int(item.get('quantity', 0))
            price = Decimal(str(item.get('price', 0)))
            
            if quantity <= 0 or quantity > 1000:  # Reasonable max quantity
                continue
            if price < 0 or price > Decimal('1000000'):  # Reasonable max price
                continue
            
            # Verify product exists
            product = Product.objects.filter(id=pid, is_available=True).first()
            if not product:
                continue
            
            # Sanitize name
            name = sanitize_text(str(item.get('name', '')))[:200]
            
            sanitized_cart[str(pid)] = {
                'name': name,
                'price': str(price),
                'original_price': str(item.get('original_price', price)),
                'has_promotion': bool(item.get('has_promotion', False)),
                'quantity': quantity,
                'image': item.get('image'),
            }
        except (ValueError, TypeError, InvalidOperation):
            continue
    
    return sanitized_cart


# ============================================================================
# INPUT SANITIZATION
# ============================================================================

# Allowed HTML tags for rich text (very restrictive)
ALLOWED_TAGS = ['b', 'i', 'u', 'strong', 'em', 'br']
ALLOWED_ATTRIBUTES = {}


def sanitize_text(text, max_length=None, strip_html=True):
    """
    Sanitize text input - remove/escape dangerous content.
    
    Args:
        text: Input text to sanitize
        max_length: Maximum allowed length (None for no limit)
        strip_html: If True, strip all HTML. If False, allow safe subset.
    """
    if text is None:
        return ''
    
    text = str(text)
    
    if strip_html:
        # Remove all HTML tags
        text = bleach.clean(text, tags=[], strip=True)
    else:
        # Allow only safe HTML tags
        text = bleach.clean(text, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRIBUTES, strip=True)
    
    # Remove null bytes and other dangerous characters
    text = text.replace('\x00', '').replace('\r\n', '\n')
    
    # Truncate if needed
    if max_length and len(text) > max_length:
        text = text[:max_length]
    
    return text.strip()


def sanitize_plain_text(text, max_length=None, single_line=False):
    """
    Plain text for storage (names, role names, short descriptions): no HTML at all,
    but nothing readable is mangled.
    Strips HTML tags like sanitize_text, then undoes bleach's entity-escaping
    ("Tom & Jerry" stays as typed, not "Tom &amp; Jerry") and drops any leftover
    '<' / '>'. Apostrophes, quotes, hyphens and accented letters ("O'Brien", "José",
    "Ñúñez") are kept. single_line=True also folds tabs/newlines into single spaces.
    Templates still auto-escape the result when it is shown.
    """
    import html as _html
    text = sanitize_text(text, strip_html=True)
    text = _html.unescape(text).replace('<', '').replace('>', '')
    if single_line:
        text = ' '.join(text.split())
    else:
        text = text.strip()
    if max_length and len(text) > max_length:
        text = text[:max_length].rstrip()
    return text


def sanitize_name(text, max_length=150):
    """Sanitize a person's (or role's) name: sanitize_plain_text on a single line."""
    return sanitize_plain_text(text, max_length=max_length, single_line=True)


def sanitize_special_instructions(text):
    """Sanitize order special instructions: no HTML, but "&" stays "&" (it is printed on the
    kitchen ticket and shown in the app, which do not decode "&amp;")."""
    return sanitize_plain_text(text, max_length=500)


def sanitize_notes(text):
    """Sanitize general notes fields (payment notes / reference numbers): same rule."""
    return sanitize_plain_text(text, max_length=1000)


# ============================================================================
# VIEW DECORATORS
# ============================================================================

def require_restaurant_context(view_func):
    """
    Decorator that ensures valid restaurant context exists in session.
    Redirects to login if no valid restaurant is selected.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        # Staff users get their restaurant automatically
        if request.user.is_authenticated:
            if hasattr(request.user, 'is_customer_care') and (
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
                    return view_func(request, *args, **kwargs)
                else:
                    messages.error(request, 'You are not assigned to any restaurant.')
                    return redirect('accounts:login')
        
        # Validate restaurant from session
        restaurant = validate_session_restaurant_id(request.session)
        if not restaurant:
            if request.user.is_authenticated:
                # Authenticated customer with no restaurant session — redirect home silently
                return redirect('restaurant:home')
            # Unauthenticated user — redirect to login
            messages.warning(request, 'Please scan a restaurant QR code to start ordering.')
            return redirect('accounts:login')

        return view_func(request, *args, **kwargs)

    return wrapper


def require_table_selection(view_func):
    """
    Decorator that ensures a valid table is selected in session.
    Skipped for delivery/pickup remote orders (no table needed).
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        # Remote orders (delivery/pickup) don't need a table
        order_type = request.session.get('order_type', 'dine-in')
        if order_type in ('delivery', 'pickup'):
            return view_func(request, *args, **kwargs)

        restaurant = validate_session_restaurant_id(request.session)
        table_number, table_id = validate_session_table(request.session, restaurant)

        if not table_number:
            if not restaurant:
                # No restaurant context either — go home silently
                return redirect('restaurant:home')
            # Have restaurant but no table — send to table selection (no warning)
            return redirect('orders:select_table')

        return view_func(request, *args, **kwargs)

    return wrapper


def ajax_login_required(view_func):
    """
    Decorator for AJAX views that require authentication.
    Returns JSON error instead of redirect.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({
                'success': False,
                'error': 'Authentication required',
                'redirect': '/accounts/login/'
            }, status=401)
        return view_func(request, *args, **kwargs)
    
    return wrapper


def ajax_restaurant_required(view_func):
    """
    Decorator for AJAX views that require restaurant context.
    Returns JSON error instead of redirect.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        restaurant = validate_session_restaurant_id(request.session)
        if not restaurant:
            return JsonResponse({
                'success': False,
                'error': 'Restaurant context required. Please scan QR code.',
                'redirect': '/accounts/login/'
            }, status=400)
        return view_func(request, *args, **kwargs)
    
    return wrapper


# ============================================================================
# AUDIT LOGGING
# ============================================================================

def log_security_event(event_type, user, description, ip_address=None, extra_data=None):
    """
    Log security-related events for audit trail.
    Designed to be non-blocking - failures here should never break main operations.
    
    Args:
        event_type: Type of event (login, logout, failed_login, permission_denied, etc.)
        user: User object or None for anonymous
        description: Human-readable description
        ip_address: Client IP address
        extra_data: Dict of additional data to log
    """
    from django.db import connection
    
    try:
        # Import inside function to avoid circular imports
        from accounts.models import AuditLog
        
        # Check if table exists first to avoid transaction errors
        table_name = AuditLog._meta.db_table
        all_tables = connection.introspection.table_names()
        
        if table_name not in all_tables:
            logger.warning(f"AuditLog table '{table_name}' does not exist. Run migrations.")
            return
        
        # Safe to create the log entry
        AuditLog.objects.create(
            event_type=event_type,
            user=user if user and user.is_authenticated else None,
            username=user.username if user and hasattr(user, 'username') else 'anonymous',
            description=description,
            ip_address=ip_address or '',
            extra_data=extra_data or {}
        )
    except Exception as e:
        # Silently fail - audit logging should never break main application flow
        logger.warning(f"Audit log skipped (non-critical): {e}")


def get_client_ip(request):
    """Get client IP address from request, handling proxies"""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[-1].strip()
    else:
        ip = request.META.get('HTTP_X_REAL_IP')
        if not ip:
            ip = request.META.get('REMOTE_ADDR', '')
    return ip


def audit_action(action_type, model_name=None):
    """
    Decorator to automatically log view actions.
    
    Usage:
        @audit_action('create', 'Product')
        def create_product(request):
            ...
    """
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            response = view_func(request, *args, **kwargs)
            
            # Log successful actions (2xx responses)
            if hasattr(response, 'status_code') and 200 <= response.status_code < 300:
                description = f"{action_type.upper()} {model_name or 'resource'}"
                if kwargs:
                    description += f" (params: {kwargs})"
                
                log_security_event(
                    event_type=f'action_{action_type}',
                    user=request.user,
                    description=description,
                    ip_address=get_client_ip(request),
                    extra_data={
                        'view': view_func.__name__,
                        'method': request.method,
                        'path': request.path
                    }
                )
            
            return response
        return wrapper
    return decorator
