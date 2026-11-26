# SaaS Subscription Access Control Middleware
# ==========================================

from django.shortcuts import redirect
from django.urls import reverse
from django.utils.deprecation import MiddlewareMixin
from django.http import JsonResponse
from django.core.cache import cache
from accounts.models import RestaurantSubscription, User
import logging

logger = logging.getLogger(__name__)


class SubscriptionAccessMiddleware(MiddlewareMixin):
    """
    Middleware to enforce SaaS subscription access control
    Blocks access for expired/blocked restaurants
    """
    
    # URLs that are always accessible (authentication, system admin, etc.)
    EXEMPT_URLS = [
        '/accounts/login/',
        '/accounts/logout/',
        '/accounts/register/',
        '/accounts/access-blocked/',
        '/system-admin/',
        '/secure-management-portal/',  # Django admin (obscured URL)
        '/static/',
        '/media/',
        '/service-worker.js',
        '/health-check/',
        '/manifest.json',
        '/api/auth/',  # Only auth API endpoints exempt
        '/api/health/',  # Health check API
    ]
    
    def process_request(self, request):
        """
        Process incoming request to check subscription access
        """
        # Skip middleware for exempted URLs
        if self._is_exempt_url(request.path_info):
            return None
            
        # Skip for unauthenticated users (they'll be redirected to login)
        if not request.user.is_authenticated:
            return None
            
        # Skip for superusers and system administrators
        if request.user.is_superuser or (hasattr(request.user, 'role') and 
                                        request.user.role and request.user.role.name == 'administrator'):
            return None
            
        # Check subscription access for restaurant owners and staff
        if hasattr(request.user, 'role') and request.user.role:
            role_name = request.user.role.name
            
            # Define all owner roles
            owner_roles = ['owner', 'main_owner', 'branch_owner']
            
            # Define all staff roles
            staff_roles = ['manager', 'customer_care', 'kitchen', 'bar', 'buffet', 'service', 'cashier', 'delivery_rider']
            
            if role_name in owner_roles or role_name in staff_roles:
                # Log this for debugging
                logger.debug(f"Checking subscription access for {request.user.username} (role: {role_name})")
                blocked = self._check_subscription_access(request)
                if blocked is not None:
                    return blocked
                # A branch blocked on its own by the system admin stops its owner and staff
                try:
                    from mobile_api.permissions import branch_block_reason
                    reason = branch_block_reason(request.user)
                except Exception:
                    logger.exception('Branch block check failed for %s', request.user.pk)
                    reason = 'System error verifying subscription. Please try again.'  # fail closed
                if reason:
                    return self._redirect_to_blocked_page(request, reason)
                
        return None
    
    def _is_exempt_url(self, path):
        """
        Check if the URL is exempt from subscription checking
        """
        for exempt_url in self.EXEMPT_URLS:
            if path.startswith(exempt_url):
                return True
        return False
    
    def _check_subscription_access(self, request):
        """
        Check subscription access for restaurant users
        Handles cascade blocking: main_owner → branches → staff
        """
        try:
            # Get the restaurant owner whose subscription should be checked
            role_name = request.user.role.name
            restaurant_owner = None
            
            # Determine which owner's subscription to check
            if role_name == 'owner':
                # Legacy SINGLE plan owner
                restaurant_owner = request.user
                logger.debug(f"Owner {request.user.username} - checking own subscription")
                
            elif role_name == 'main_owner':
                # PRO plan main owner - check their own subscription
                restaurant_owner = request.user
                logger.debug(f"Main owner {request.user.username} - checking own subscription")
                
            elif role_name == 'branch_owner':
                # Branch owner - need to check MAIN owner's subscription (cascade)
                from restaurant.models import Restaurant
                
                # Find the branch this owner manages
                branch_restaurant = Restaurant.objects.filter(branch_owner=request.user).first()
                
                if branch_restaurant and branch_restaurant.parent_restaurant:
                    # Check the main owner's subscription
                    restaurant_owner = branch_restaurant.parent_restaurant.main_owner
                    logger.debug(f"Branch owner {request.user.username} - checking main owner {restaurant_owner.username}'s subscription (cascade)")
                else:
                    # Branch owner has no parent - check their own subscription
                    restaurant_owner = request.user
                    logger.debug(f"Branch owner {request.user.username} - no parent, checking own subscription")
                    
            elif role_name in ['manager', 'customer_care', 'kitchen', 'bar', 'buffet', 'service', 'cashier', 'delivery_rider']:
                # Staff member (including managers and delivery riders) - check their owner's subscription
                if request.user.owner:
                    direct_owner = request.user.owner
                    
                    # Check if direct owner is a branch_owner
                    if hasattr(direct_owner, 'role') and direct_owner.role.name == 'branch_owner':
                        # Staff of branch owner - need to check MAIN owner's subscription (cascade)
                        from restaurant.models import Restaurant
                        
                        branch_restaurant = Restaurant.objects.filter(branch_owner=direct_owner).first()
                        
                        if branch_restaurant and branch_restaurant.parent_restaurant:
                            restaurant_owner = branch_restaurant.parent_restaurant.main_owner
                            logger.debug(f"Staff {request.user.username} of branch owner {direct_owner.username} - checking main owner {restaurant_owner.username}'s subscription (cascade)")
                        else:
                            restaurant_owner = direct_owner
                            logger.debug(f"Staff {request.user.username} - checking direct owner {direct_owner.username}'s subscription")
                    else:
                        # Staff of regular owner or main_owner
                        restaurant_owner = direct_owner
                        logger.debug(f"Staff {request.user.username} - checking owner {restaurant_owner.username}'s subscription")
                elif role_name == 'delivery_rider':
                    return None  # "global" rider (no restaurant): delivers for any restaurant
                else:
                    logger.warning(f"Staff {request.user.username} has NO OWNER!")
            else:
                return None
                
            if not restaurant_owner:
                logger.warning(f"Could not determine restaurant owner for {request.user.username}")
                return self._redirect_to_blocked_page(request, "Account configuration error")
                
            # Get subscription for this restaurant owner
            try:
                subscription = RestaurantSubscription.objects.get(
                    restaurant_owner=restaurant_owner
                )
                
                # Update subscription status automatically to ensure real-time blocking
                # Cache the check for 5 minutes to avoid a DB lock on every request
                _cache_key = f'sub_status_ok_{subscription.pk}'
                if not cache.get(_cache_key):
                    subscription.update_subscription_status()
                    cache.set(_cache_key, True, 300)  # 5-minute TTL
                
                logger.debug(f"User: {request.user.username}, Checking: {restaurant_owner.username}, Status: {subscription.subscription_status}, Active: {subscription.is_active}")
                
            except RestaurantSubscription.DoesNotExist:
                # Auto-create a default subscription for existing restaurants
                logger.info(f"Creating default subscription for existing restaurant owner {restaurant_owner.username}")
                from django.utils import timezone
                from datetime import timedelta
                
                try:
                    subscription, _created = RestaurantSubscription.objects.get_or_create(
                        restaurant_owner=restaurant_owner,
                        defaults={
                            'subscription_start_date': timezone.now().date(),
                            'subscription_end_date': timezone.now().date() + timedelta(days=30),
                            'subscription_status': 'active',
                            'created_by': None,
                            'is_blocked_by_admin': False,
                        }
                    )

                    # Log the auto-creation (only when a new record was actually created)
                    if _created:
                        from accounts.models import SubscriptionLog
                        SubscriptionLog.objects.create(
                            subscription=subscription,
                            action='auto_created',
                            description=f"Auto-created default 30-day subscription for existing restaurant",
                            old_status='none',
                            new_status='active',
                            performed_by=None
                        )
                    
                    logger.info(f"Default subscription created successfully for {restaurant_owner.username}")
                except Exception as create_error:
                    logger.error('Failed to get/create subscription for owner %s', restaurant_owner.pk, exc_info=True)
                    # Don't lock out the owner — continue without subscription check
                    return self.get_response(request)
                
            # Check if subscription allows access
            if not subscription.is_active:
                reason = "Your restaurant subscription has expired or is inactive"
                if subscription.is_blocked_by_admin:
                    reason = f"Restaurant access blocked: {subscription.block_reason}"
                    
                # Add context about cascade blocking
                if restaurant_owner != request.user:
                    if role_name == 'branch_owner':
                        reason += f" (Main restaurant subscription blocked)"
                    elif role_name in ['customer_care', 'kitchen', 'bar', 'buffet', 'service', 'cashier', 'delivery_rider']:
                        reason += f" (Restaurant owner's subscription blocked)"
                    
                logger.info(f"Blocking access for {request.user.username}: {reason}")
                return self._redirect_to_blocked_page(request, reason)
                
        except Exception as e:
            logger.error(f"Subscription check error for {getattr(request.user, 'username', 'unknown')}: {e}")
            # Fail closed: deny access on system error
            return self._redirect_to_blocked_page(request, "System error verifying subscription. Please try again.")
            
        return None
    
    def _redirect_to_blocked_page(self, request, reason):
        """
        Redirect to blocked access page
        """
        # For AJAX requests or API/mobile clients, return JSON response
        is_api = (request.path.startswith('/api/') or
                  request.path.startswith('/orders/api/'))
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        accepts_json = 'application/json' in request.headers.get('Accept', '')
        if is_ajax or is_api or accepts_json:
            return JsonResponse({
                'error': 'access_blocked',
                'message': reason,
                'redirect_url': reverse('accounts:access_blocked')
            }, status=403)
            
        # For regular browser requests, redirect to access blocked page
        from django.shortcuts import redirect
        from urllib.parse import urlencode
        
        # Pass the reason as a URL parameter
        blocked_url = reverse('accounts:access_blocked')
        params = urlencode({'reason': reason})
        return redirect(f"{blocked_url}?{params}")


# Additional utility functions for subscription management
def check_restaurant_subscription(restaurant_owner):
    """
    Utility function to check restaurant subscription status
    """
    try:
        subscription = RestaurantSubscription.objects.get(
            restaurant_owner=restaurant_owner
        )
        subscription.update_subscription_status()
        return subscription.is_active
    except RestaurantSubscription.DoesNotExist:
        return False