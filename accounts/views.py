from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django.views.decorators.cache import never_cache
from django.http import JsonResponse
from decimal import Decimal
import json
import logging
from .forms import UserRegistrationForm, UserLoginForm, OwnerRegistrationForm, CustomerRegistrationForm
from .models import Role, User

logger = logging.getLogger(__name__)

# Import security decorators
try:
    from restaurant_system.security_decorators import rate_limit_login, rate_limit_registration
    RATE_LIMITING_ENABLED = True
except ImportError:
    # Fallback if django-ratelimit not installed
    RATE_LIMITING_ENABLED = False
    def rate_limit_login(func):
        return func
    def rate_limit_registration(func):
        return func

def csrf_failure(request, reason=''):
    """
    Custom CSRF failure handler.
    On login page failures, redirect back to login with a fresh token.
    On other pages, redirect to login so a fresh token is issued.
    """
    logger.warning(f"CSRF failure: path={request.path}, reason={reason}, ip={request.META.get('REMOTE_ADDR', 'unknown')}")
    messages.warning(request, 'Your session has expired or your request could not be verified. Please try again.')
    # Redirect back to whatever page they were on, or login as fallback
    referer = request.META.get('HTTP_REFERER', '')
    if referer:
        from urllib.parse import urlparse
        path = urlparse(referer).path
        return redirect(path)
    return redirect('accounts:login')


@never_cache
@ensure_csrf_cookie
@rate_limit_login
def login_view(request):
    if request.user.is_authenticated:
        return redirect('restaurant:home')
    
    if request.method == 'POST':
        form = UserLoginForm(request.POST)
        if form.is_valid():
            username = form.cleaned_data['username']
            password = form.cleaned_data['password']

            # Right password, but the account was switched off because the restaurant's
            # subscription expired or was blocked: say so (instead of "Invalid username or
            # password", which also counted towards the lockout).
            blocked_reason = _subscription_blocked_login_reason(request, username, password)
            if blocked_reason:
                from urllib.parse import urlencode
                return redirect(f"{reverse('accounts:access_blocked')}?{urlencode({'reason': blocked_reason})}")

            user = authenticate(request, username=username, password=password)

            if user is not None:
                login(request, user)
                
                # Log successful login
                try:
                    from .security_utils import log_security_event, get_client_ip
                    log_security_event(
                        event_type='login',
                        user=user,
                        description=f"User '{user.username}' logged in successfully",
                        ip_address=get_client_ip(request),
                        extra_data={'role': user.role.name if user.role else 'no_role'}
                    )
                except Exception as e:
                    logger.warning(f"Failed to log login event: {e}")
                
                messages.success(request, f'Welcome back, {user.first_name or user.username}!')
                
                # Role-based redirect
                if user.is_administrator() or user.is_admin_staff():
                    return redirect('system_admin:dashboard')  # Redirect admins & admin staff to system dashboard
                elif user.is_owner():
                    return redirect('admin_panel:admin_dashboard')  # Owners now use admin panel
                elif user.is_manager():
                    return redirect('admin_panel:admin_dashboard')  # Managers use same dashboard as owners
                elif user.is_kitchen_staff():
                    return redirect('orders:kitchen_dashboard')
                elif user.is_customer_care():
                    return redirect('orders:customer_care_dashboard')
                elif user.is_cashier():
                    return redirect('cashier:dashboard')
                elif user.is_bar_staff():
                    return redirect('orders:bar_dashboard')
                elif user.is_buffet_staff():
                    return redirect('orders:buffet_dashboard')
                elif user.is_service_staff():
                    return redirect('orders:service_dashboard')
                elif user.is_delivery_rider():
                    return redirect('accounts:rider_home')  # riders work in the mobile app
                else:
                    return redirect('restaurant:menu')
            else:
                # Log failed login attempt
                try:
                    from .security_utils import log_security_event, get_client_ip
                    log_security_event(
                        event_type='login_failed',
                        user=None,
                        description=f"Failed login attempt for username: {username}",
                        ip_address=get_client_ip(request),
                        extra_data={'attempted_username': username}
                    )
                except Exception as e:
                    logger.warning(f"Failed to log login failure: {e}")
                
                # Add error to form instead of messages
                form.add_error(None, 'Invalid username or password.')
    else:
        form = UserLoginForm()
    
    return render(request, 'accounts/login.html', {'form': form})

def _subscription_blocked_login_reason(request, username, password):
    """
    The access-blocked reason if this login is for an INACTIVE account whose password
    is correct and whose restaurant subscription is expired/blocked; otherwise None.

    Security: nothing is revealed for a wrong password (normal flow, counted by axes),
    and a username+IP that axes has locked out always takes the normal (locked) flow.
    """
    try:
        candidate = User.objects.select_related('role', 'owner').get(
            **{User.USERNAME_FIELD: username}, is_active=False)
    except (User.DoesNotExist, User.MultipleObjectsReturned):
        return None
    if candidate.is_administrator() or candidate.is_customer() or not candidate.role:
        return None
    try:
        from axes.handlers.proxy import AxesProxyHandler
        from axes.helpers import get_credentials
        if not AxesProxyHandler.is_allowed(request, get_credentials(username=username)):
            return None
    except Exception:
        return None
    if not candidate.check_password(password):
        return None
    sub_owner = candidate._subscription_owner()
    if sub_owner is None:
        return None
    from .models import RestaurantSubscription
    subscription = RestaurantSubscription.objects.filter(restaurant_owner=sub_owner).first()
    if subscription is None or subscription.is_active:
        # A branch blocked on its own (main restaurant fine) also gets its reason shown
        from mobile_api.permissions import branch_block_reason
        branch_reason = branch_block_reason(candidate)
        if branch_reason:
            return branch_reason
        return None  # inactive for another reason (e.g. disabled by the owner)
    if subscription.is_blocked_by_admin:
        reason = f"Restaurant access blocked: {subscription.block_reason}" if subscription.block_reason \
            else "Restaurant access blocked by the administrator"
    else:
        reason = "Your restaurant subscription has expired or is inactive"
    try:
        from .security_utils import log_security_event, get_client_ip
        log_security_event(
            event_type='login_failed',
            user=None,
            description=f"Login refused for '{username}': restaurant subscription inactive",
            ip_address=get_client_ip(request),
            extra_data={'attempted_username': username, 'subscription_inactive': True},
        )
    except Exception as e:
        logger.warning(f"Failed to log blocked login: {e}")
    return reason


@login_required
def rider_home(request):
    """Delivery riders work in the mobile app; the website has no rider screens."""
    if not request.user.is_delivery_rider():
        return redirect('restaurant:home')
    return render(request, 'accounts/rider_use_app.html')


@login_required
@require_POST
def logout_view(request):
    """Logout view - requires POST to prevent CSRF logout attacks"""
    # Log logout event before clearing session
    try:
        if request.user.is_authenticated:
            from .security_utils import log_security_event, get_client_ip
            log_security_event(
                event_type='logout',
                user=request.user,
                description=f"User '{request.user.username}' logged out",
                ip_address=get_client_ip(request)
            )
    except Exception as e:
        logger.warning(f"Failed to log logout event: {e}")
    
    # Clear cart and session data before logout
    if 'cart' in request.session:
        del request.session['cart']
    if 'selected_table' in request.session:
        del request.session['selected_table']
    if 'selected_restaurant_id' in request.session:
        del request.session['selected_restaurant_id']
    if 'selected_restaurant_name' in request.session:
        del request.session['selected_restaurant_name']
    
    logout(request)
    messages.success(request, 'You have been logged out successfully. Your cart has been cleared.')
    return redirect('accounts:login')

@rate_limit_registration
def register_view(request):
    # Redirect already authenticated users
    if request.user.is_authenticated:
        messages.info(request, 'You are already logged in.')
        return redirect('restaurant:home')
        
    if request.method == 'POST':
        form = UserRegistrationForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.set_password(form.cleaned_data['password'])
            
            # Set default role as customer
            from .models import Role
            customer_role, created = Role.objects.get_or_create(
                name='customer',
                defaults={'description': 'Customer'}
            )
            user.role = customer_role
            user.owner = None  # Customers don't have an owner initially
            user.save()
            
            messages.success(request, 'Registration successful! You can now log in.')
            return redirect('accounts:login')
    else:
        form = UserRegistrationForm()
    
    return render(request, 'accounts/register.html', {'form': form})


@rate_limit_registration
def register_owner_view(request):
    """Separate registration for restaurant owners"""
    # Redirect already authenticated users
    if request.user.is_authenticated:
        messages.info(request, 'You are already logged in.')
        return redirect('restaurant:home')
        
    if request.method == 'POST':
        form = OwnerRegistrationForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.set_password(form.cleaned_data['password'])
            
            # Set role as owner
            owner_role, created = Role.objects.get_or_create(
                name='owner',
                defaults={'description': 'Restaurant Owner'}
            )
            user.role = owner_role
            user.owner = None  # Owners don't have an owner
            user.save()
            
            messages.success(request, f'Owner registration successful for {user.restaurant_name}! You can now log in.')
            return redirect('accounts:login')
    else:
        form = OwnerRegistrationForm()
    
    return render(request, 'accounts/register_owner.html', {'form': form})

@login_required
def profile_view(request):
    """Role-based profile view"""
    user = request.user
    
    # Get user's recent orders for customer care profiles only
    recent_orders = []
    if user.is_customer_care():
        from orders.models import Order
        from django.utils import timezone as _tz
        _start = _tz.localtime(_tz.now()).replace(hour=0, minute=0, second=0, microsecond=0)
        recent_orders = Order.objects.filter(ordered_by=user, created_at__gte=_start).order_by('-created_at')[:5]   # today only
    
    # Get staff management data for owner/admin/manager
    # Security: always scope to the owner's restaurant, never return all-system staff
    staff_users = []
    if user.is_owner():
        staff_users = User.objects.filter(
            role__name__in=['customer_care', 'kitchen'],
            owner=user,
        ).select_related('role')
    elif user.is_administrator() or user.is_manager():
        if user.owner_id:
            staff_users = User.objects.filter(
                role__name__in=['customer_care', 'kitchen'],
                owner=user.owner,
            ).select_related('role')
    
    context = {
        'user': user,
        'recent_orders': recent_orders,
        'staff_users': staff_users,
        'restaurant_name': user.get_restaurant_name(request) if user.is_customer() else None,
    }
    
    # Role-based template selection
    if user.is_administrator():
        template = 'accounts/profile_admin.html'
    elif user.is_owner():
        template = 'accounts/profile_owner.html'
    elif user.is_customer_care():
        template = 'accounts/profile_customer_care.html'
    elif user.is_kitchen_staff():
        template = 'accounts/profile_kitchen.html'
    elif user.is_cashier():
        template = 'accounts/profile_cashier.html'
        from restaurant.models import Product
        from .models import get_owner_filter
        _owner = get_owner_filter(user)
        if _owner:
            context['waste_products'] = Product.objects.filter(
                Q(main_category__owner=_owner) |
                Q(main_category__restaurant__main_owner=_owner) |
                Q(main_category__restaurant__branch_owner=_owner)
            ).distinct().order_by('name')
    else:  # customer
        template = 'accounts/profile_customer.html'
    
    return render(request, template, context)

def qr_code_access(request, qr_code):
    """Handle QR code access to restaurant"""
    try:
        # Clean the QR code - remove any trailing slashes or whitespace
        qr_code = qr_code.strip().rstrip('/')
        
        # First try to find restaurant by QR code in Restaurant model (new system)
        from restaurant.models_restaurant import Restaurant
        restaurant_obj = None
        user_restaurant = None
        
        try:
            restaurant_obj = Restaurant.objects.get(qr_code=qr_code)
            # Get the associated user (main_owner or branch_owner)
            # For branches, use branch_owner; for main restaurants, use main_owner
            user_restaurant = restaurant_obj.main_owner if restaurant_obj.is_main_restaurant else restaurant_obj.branch_owner
        except Restaurant.DoesNotExist:
            # Fallback: try to find in User model (legacy system)
            try:
                # No is_active filter here: an owner switched off by an expired/blocked
                # subscription must get the "unavailable" page, not "Invalid QR code".
                # A deactivated owner with a good subscription is still refused below.
                user_restaurant = User.objects.get(
                    restaurant_qr_code=qr_code,
                    role__name__in=['owner', 'main_owner', 'branch_owner'],
                )
                # Try to get the corresponding Restaurant object
                # Check if branch owner first, then main owner
                try:
                    if user_restaurant.is_branch_owner():
                        restaurant_obj = Restaurant.objects.get(branch_owner=user_restaurant, is_main_restaurant=False)
                    else:
                        restaurant_obj = Restaurant.objects.get(main_owner=user_restaurant, is_main_restaurant=True)
                except Restaurant.DoesNotExist:
                    # Legacy user without Restaurant object - create minimal context
                    restaurant_obj = None
            except User.DoesNotExist:
                raise User.DoesNotExist("QR code not found in either system")
        
        # Ensure we have a valid user (whether it is active is checked after the
        # subscription, so expired/blocked restaurants show "unavailable")
        if not user_restaurant:
            raise User.DoesNotExist("Restaurant owner not found")

        # For compatibility, set restaurant variable to user_restaurant for legacy code
        restaurant = user_restaurant
        
        # Check if restaurant subscription is active
        # For branches (PRO plan), check the MAIN owner's subscription
        from accounts.models import RestaurantSubscription
        
        # Determine which owner's subscription to check
        subscription_owner = restaurant
        if restaurant_obj and not restaurant_obj.is_main_restaurant:
            # This is a branch - check the main owner's subscription (PRO plan cascade)
            subscription_owner = restaurant_obj.main_owner
        
        try:
            subscription = RestaurantSubscription.objects.get(restaurant_owner=subscription_owner)
            if not subscription.is_active:
                # Restaurant is blocked - show unavailable message
                reason = "This restaurant is temporarily unavailable."
                if subscription.is_blocked_by_admin:
                    reason = "This restaurant is temporarily suspended. Please contact the restaurant for more information."
                elif subscription.subscription_status == 'expired':
                    reason = "This restaurant is temporarily unavailable due to expired subscription."
                
                from django.utils import timezone
                # Get display name for branches
                display_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
                if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
                    display_name = restaurant_obj.parent_restaurant.name
                
                return render(request, 'accounts/restaurant_unavailable.html', {
                    'restaurant': restaurant,
                    'restaurant_obj': restaurant_obj,  # Pass Restaurant object if available
                    'qr_code': qr_code,
                    'reason': reason,
                    'subscription_status': subscription.subscription_status,
                    'current_time': timezone.now(),
                    'display_name': display_name
                })
        except RestaurantSubscription.DoesNotExist:
            # No subscription - restaurant unavailable
            from django.utils import timezone
            # Get display name for branches
            display_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
            if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
                display_name = restaurant_obj.parent_restaurant.name
            
            return render(request, 'accounts/restaurant_unavailable.html', {
                'restaurant': restaurant,
                'restaurant_obj': restaurant_obj,  # Pass Restaurant object if available
                'qr_code': qr_code,
                'reason': "This restaurant is temporarily unavailable.",
                'subscription_status': 'no_subscription',
                'current_time': timezone.now(),
                'display_name': display_name
            })

        # Restaurant / branch switched off by the owner or the system admin
        if restaurant_obj is not None and not restaurant_obj.is_active:
            return _restaurant_unavailable(request, restaurant, restaurant_obj, qr_code)

        # Owner account deactivated by hand (subscription fine): treated as invalid, as before
        if not restaurant.is_active:
            raise User.DoesNotExist("Restaurant owner inactive")

        # Store restaurant in session - ALWAYS use User ID (owner)
        # select_table expects User.objects.get(id=selected_restaurant_id)
        # restaurant = user_restaurant (always a User object)
        # Scanning a different restaurant empties the cart (items never mix restaurants)
        from .security_utils import set_session_restaurant
        set_session_restaurant(request.session, restaurant.id)  # User ID
        request.session['selected_restaurant_name'] = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
        request.session['access_method'] = 'qr_code'
        # A table QR scan always starts a dine-in flow
        request.session['order_type'] = 'dine-in'
        for _key in ('delivery_address', 'delivery_phone', 'delivery_lat', 'delivery_lng', 'add_to_order_id', 'order_mode'):
            request.session.pop(_key, None)
        
        # If user is not logged in, show restaurant info and prompt for login/register
        if not request.user.is_authenticated:
            # Get the display name - for branches, show main restaurant name
            display_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
            if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
                display_name = restaurant_obj.parent_restaurant.name
            
            return render(request, 'accounts/qr_restaurant_access.html', {
                'restaurant': restaurant,
                'restaurant_obj': restaurant_obj,  # Pass Restaurant object if available
                'qr_code': qr_code,
                'display_name': display_name
            })
        
        # If user is already logged in as customer, switch restaurant context and continue
        if request.user.is_customer():
            restaurant_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
            messages.success(request, f'Welcome to {restaurant_name}!')
            return redirect('orders:select_table')
        
        # If user is staff of this restaurant, redirect to appropriate dashboard
        if request.user.get_owner() == restaurant:
            if request.user.is_kitchen_staff():
                return redirect('orders:kitchen_dashboard')
            elif request.user.is_cashier():
                return redirect('cashier:dashboard')
            elif request.user.is_owner():
                return redirect('admin_panel:admin_dashboard')
        
        # Default: redirect to menu
        restaurant_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
        messages.success(request, f'Welcome to {restaurant_name}!')
        return redirect('restaurant:menu')
        
    except User.DoesNotExist:
        # Log the QR code that failed for debugging
        logger.warning(f"QR Code Access Failed: '{qr_code}'")
        messages.error(request, f'Invalid QR code. Restaurant not found. (Code: {qr_code})')
        return redirect('accounts:login')


def _restaurant_unavailable(request, restaurant, restaurant_obj, qr_code,
                            reason="This restaurant is temporarily unavailable.",
                            subscription_status='inactive'):
    """The customer-facing "restaurant unavailable" page."""
    from django.utils import timezone
    display_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
    if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
        display_name = restaurant_obj.parent_restaurant.name
    return render(request, 'accounts/restaurant_unavailable.html', {
        'restaurant': restaurant,
        'restaurant_obj': restaurant_obj,
        'qr_code': qr_code,
        'reason': reason,
        'subscription_status': subscription_status,
        'current_time': timezone.now(),
        'display_name': display_name,
    })


@rate_limit_registration
def customer_register_view(request, qr_code):
    """Customer registration specifically for QR code access"""
    try:
        # Clean the QR code
        qr_code = qr_code.strip().rstrip('/')
        
        # First try to find restaurant by QR code in Restaurant model (new system)
        from restaurant.models_restaurant import Restaurant
        restaurant_obj = None
        user_restaurant = None
        
        try:
            restaurant_obj = Restaurant.objects.get(qr_code=qr_code)
            # Get the associated user (main_owner or branch_owner)
            # For branches, use branch_owner; for main restaurants, use main_owner
            user_restaurant = restaurant_obj.main_owner if restaurant_obj.is_main_restaurant else restaurant_obj.branch_owner
        except Restaurant.DoesNotExist:
            # Fallback: try to find in User model (legacy system)
            user_restaurant = User.objects.get(
                restaurant_qr_code=qr_code,
                role__name__in=['owner', 'main_owner', 'branch_owner'],
                is_active=True
            )
            # Try to get the corresponding Restaurant object
            try:
                if user_restaurant.is_branch_owner():
                    restaurant_obj = Restaurant.objects.get(branch_owner=user_restaurant, is_main_restaurant=False)
                else:
                    restaurant_obj = Restaurant.objects.get(main_owner=user_restaurant, is_main_restaurant=True)
            except Restaurant.DoesNotExist:
                restaurant_obj = None
        
        # For compatibility, set restaurant variable to user_restaurant for legacy code
        restaurant = user_restaurant
        
        # Check if restaurant subscription is active before allowing registration
        # For branches (PRO plan), check the MAIN owner's subscription
        from accounts.models import RestaurantSubscription
        
        # Determine which owner's subscription to check
        subscription_owner = restaurant
        if restaurant_obj and not restaurant_obj.is_main_restaurant:
            # This is a branch - check the main owner's subscription (PRO plan cascade)
            subscription_owner = restaurant_obj.main_owner
        
        try:
            subscription = RestaurantSubscription.objects.get(restaurant_owner=subscription_owner)
            if not subscription.is_active:
                # Restaurant is blocked - show unavailable message instead of registration
                reason = "This restaurant is temporarily unavailable for new registrations."
                if subscription.is_blocked_by_admin:
                    reason = "This restaurant is temporarily suspended. New registrations are not available."
                elif subscription.subscription_status == 'expired':
                    reason = "This restaurant is temporarily unavailable due to expired subscription."
                
                from django.utils import timezone
                # Get display name for branches
                display_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
                if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
                    display_name = restaurant_obj.parent_restaurant.name
                
                return render(request, 'accounts/restaurant_unavailable.html', {
                    'restaurant': restaurant,
                    'qr_code': qr_code,
                    'reason': reason,
                    'subscription_status': subscription.subscription_status,
                    'current_time': timezone.now(),
                    'display_name': display_name
                })
        except RestaurantSubscription.DoesNotExist:
            # No subscription - registration not available
            from django.utils import timezone
            # Get display name for branches
            display_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
            if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
                display_name = restaurant_obj.parent_restaurant.name
            
            return render(request, 'accounts/restaurant_unavailable.html', {
                'restaurant': restaurant,
                'qr_code': qr_code,
                'reason': "This restaurant is temporarily unavailable for new registrations.",
                'subscription_status': 'no_subscription',
                'current_time': timezone.now(),
                'display_name': display_name
            })
        
        if request.method == 'POST':
            form = CustomerRegistrationForm(request.POST)
            if form.is_valid():
                user = form.save(commit=False)
                user.set_password(form.cleaned_data['password'])
                
                # Set as customer role
                customer_role, created = Role.objects.get_or_create(
                    name='customer',
                    defaults={'description': 'Customer'}
                )
                user.role = customer_role
                user.owner = None  # Universal customer - not tied to specific restaurant
                user.save()
                
                # Auto-login the user
                user = authenticate(
                    request=request,
                    username=form.cleaned_data['username'],
                    password=form.cleaned_data['password']
                )
                if user:
                    login(request, user)
                    
                    # Store restaurant info in session AFTER login (login() cycles session)
                    # ALWAYS store the USER (owner) ID, NOT the Restaurant object ID
                    # This is what select_table expects: User.objects.get(id=selected_restaurant_id)
                    request.session['selected_restaurant_id'] = restaurant.id  # restaurant = user_restaurant (User model)
                    request.session['selected_restaurant_name'] = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
                    request.session['access_method'] = 'qr_code'
                    request.session.modified = True  # Force session save
                    
                    # Use display name for message (main restaurant name for branches)
                    display_name_msg = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
                    if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
                        display_name_msg = restaurant_obj.parent_restaurant.name
                    messages.success(request, f'Welcome to {display_name_msg}! Account created successfully.')
                    return redirect('orders:select_table')
                
        else:
            form = CustomerRegistrationForm()
            
            # Store restaurant info in session for GET requests too
            # This ensures session data is available even if user refreshes
            # ALWAYS store the USER (owner) ID, NOT the Restaurant object ID
            request.session['selected_restaurant_id'] = restaurant.id  # restaurant = user_restaurant (User model)
            request.session['selected_restaurant_name'] = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
            request.session['access_method'] = 'qr_code'
        
        # Get the display name - for branches, show main restaurant name
        display_name = restaurant_obj.name if restaurant_obj else restaurant.restaurant_name
        if restaurant_obj and not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
            display_name = restaurant_obj.parent_restaurant.name
        
        context = {
            'form': form,
            'restaurant': restaurant,
            'qr_code': qr_code,
            'display_name': display_name
        }
        return render(request, 'accounts/customer_register.html', context)
        
    except User.DoesNotExist:
        messages.error(request, 'Invalid QR code. Restaurant not found.')
        return redirect('accounts:login')


@login_required
@require_POST
def update_tax_rate(request):
    """Update restaurant owner's tax rate"""
    if not (request.user.is_owner() or request.user.is_main_owner() or request.user.is_branch_owner()):
        # Managers included: the tax rate is the owner's setting (only the owner profile
        # page offers it); a manager's own tax_rate was saved but never used for orders.
        return JsonResponse({'success': False, 'message': 'Only the restaurant owner can update the tax rate.'})

    try:
        data = json.loads(request.body)
        tax_rate = Decimal(str(data.get('tax_rate', 0)))
        
        # Validate tax rate (0% to 99.99%)
        if tax_rate < 0 or tax_rate > Decimal('0.9999'):
            return JsonResponse({'success': False, 'message': 'Tax rate must be between 0% and 99.99%'})
        
        # Orders are charged with Restaurant.tax_rate, so keep it in sync —
        # same rows the admin-panel profile form updates.
        with transaction.atomic():
            request.user.tax_rate = tax_rate
            request.user.save()
            # Tax is per location: only the owner's own restaurant (branches keep their own rate,
            # set through Edit Branch) — the same rule as the admin-panel profile form
            from restaurant.models_restaurant import Restaurant
            own = Restaurant.for_owner(request.user)
            if own is not None:
                Restaurant.objects.filter(pk=own.pk).update(tax_rate=tax_rate)

        return JsonResponse({'success': True, 'message': 'Tax rate updated successfully',
                            'tax_rate_percentage': float(tax_rate * 100)})
        
    except (json.JSONDecodeError, ValueError, TypeError) as e:
        return JsonResponse({'success': False, 'message': 'Invalid tax rate value'})
    except Exception as e:
        logger.error(f"Unexpected error updating tax rate: {e}", exc_info=True)
        return JsonResponse({'success': False, 'message': 'An error occurred while updating tax rate'})


def access_blocked_view(request):
    """
    View for displaying access blocked page when subscription is inactive
    """
    from django.utils import timezone
    
    # Get the reason from URL parameters
    reason = request.GET.get('reason', 'Your restaurant subscription has expired or access has been restricted.')
    
    context = {
        'reason': reason,
        'current_time': timezone.now(),
    }
    
    return render(request, 'accounts/access_blocked.html', context)


def menu_qr_access(request, menu_qr_code):
    """
    Handle view-only menu QR code access
    - No login required
    - Cannot add to cart or place orders
    - Just displays menu for viewing
    - Customer must call staff to place order
    """
    try:
        # Clean the QR code
        menu_qr_code = menu_qr_code.strip().rstrip('/')
        
        # Find restaurant by menu QR code
        from restaurant.models_restaurant import Restaurant
        from restaurant.models import MainCategory
        
        try:
            restaurant_obj = Restaurant.objects.get(menu_qr_code=menu_qr_code)
        except Restaurant.DoesNotExist:
            logger.warning(f"Menu QR Code Access Failed: '{menu_qr_code}'")
            messages.error(request, f'Invalid menu QR code. Restaurant not found.')
            return redirect('accounts:login')
        
        # Get the associated user (main_owner or branch_owner)
        user_restaurant = restaurant_obj.main_owner if restaurant_obj.is_main_restaurant else restaurant_obj.branch_owner
        
        if not user_restaurant:
            messages.error(request, 'This restaurant is currently unavailable.')
            return redirect('accounts:login')

        # Check subscription status (before the owner's is_active: an expired/blocked
        # subscription switches the owner off, and must show "unavailable")
        from accounts.models import RestaurantSubscription
        subscription_owner = user_restaurant
        if not restaurant_obj.is_main_restaurant:
            subscription_owner = restaurant_obj.main_owner
        
        try:
            subscription = RestaurantSubscription.objects.get(restaurant_owner=subscription_owner)
            if not subscription.is_active:
                from django.utils import timezone
                display_name = restaurant_obj.name
                if not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
                    display_name = restaurant_obj.parent_restaurant.name
                
                return render(request, 'accounts/restaurant_unavailable.html', {
                    'restaurant': user_restaurant,
                    'restaurant_obj': restaurant_obj,
                    'qr_code': menu_qr_code,
                    'reason': "This restaurant is temporarily unavailable.",
                    'subscription_status': subscription.subscription_status,
                    'current_time': timezone.now(),
                    'display_name': display_name
                })
        except RestaurantSubscription.DoesNotExist:
            messages.error(request, 'This restaurant is temporarily unavailable.')
            return redirect('accounts:login')

        # Restaurant / branch switched off by the owner or the system admin
        if not restaurant_obj.is_active:
            return _restaurant_unavailable(request, user_restaurant, restaurant_obj, menu_qr_code)

        # Owner account deactivated by hand (subscription fine): as before
        if not user_restaurant.is_active:
            messages.error(request, 'This restaurant is currently unavailable.')
            return redirect('accounts:login')

        # Get active categoriesand products for this restaurant
        categories = MainCategory.objects.filter(
            is_active=True,
            restaurant=restaurant_obj
        ).prefetch_related('subcategories__products').order_by('name')
        
        # If no categories found, try legacy owner field
        if not categories.exists():
            categories = MainCategory.objects.filter(
                is_active=True,
                owner=user_restaurant,
                restaurant__isnull=True
            ).prefetch_related('subcategories__products').order_by('name')
        
        # Get display name
        display_name = restaurant_obj.name
        if not restaurant_obj.is_main_restaurant and restaurant_obj.parent_restaurant:
            display_name = restaurant_obj.parent_restaurant.name
        
        # Get currency symbol
        currency_symbol = Restaurant.CURRENCY_SYMBOLS.get(restaurant_obj.currency_code, '$')
        
        # Render view-only menu template
        context = {
            'restaurant': user_restaurant,
            'restaurant_obj': restaurant_obj,
            'display_name': display_name,
            'categories': categories,
            'menu_qr_code': menu_qr_code,
            'currency_symbol': currency_symbol,
            'is_view_only': True,  # Flag to indicate this is view-only mode
        }
        
        return render(request, 'restaurant/menu_view_only.html', context)
        
    except Exception as e:
        logger.error(f"Error in menu QR access: {str(e)}", exc_info=True)
        messages.error(request, 'An error occurred while accessing the menu.')
        return redirect('accounts:login')
