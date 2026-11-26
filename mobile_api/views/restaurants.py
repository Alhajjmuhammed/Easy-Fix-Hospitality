import logging
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from ..permissions import IsSubscriptionActive
from rest_framework.response import Response

from restaurant.models_restaurant import Restaurant
from restaurant.reservations import open_for_bookings
from accounts.models import RestaurantSubscription

logger = logging.getLogger(__name__)


def _delivery_settings(r):
    return {
        'delivery_fee': float(r.delivery_fee or 0),
        'delivery_fee_taxable': r.delivery_fee_taxable,
        'free_delivery_minimum': float(r.free_delivery_minimum) if r.free_delivery_minimum is not None else None,
        # "Can a customer book here now?" — includes the Module Access switch
        'reservations_enabled': open_for_bookings(r) if r.reservations_enabled else False,
        'reservations_auto_confirm': r.reservations_auto_confirm,
    }


def _open_for_customers(r, subs):
    """
    Can customers order here right now? The restaurant/branch is switched on, its owner
    account is active, the governing subscription (a branch follows its main restaurant)
    is really active — dates and grace period included, not just the status word — and
    the branch was not blocked on its own. `subs` maps owner id -> RestaurantSubscription.
    """
    if not r.is_active:
        return False
    owner = r.branch_owner or r.main_owner
    if not owner or not owner.is_active:
        return False
    sub_owner = r.main_owner if (not r.is_main_restaurant and r.main_owner) else owner
    sub = subs.get(sub_owner.id)
    if sub is None or not sub.is_active:
        return False
    if not r.is_main_restaurant and r.branch_owner_id and r.branch_owner_id != sub_owner.id:
        own = subs.get(r.branch_owner_id)
        if own is not None and (own.is_blocked_by_admin or own.subscription_status == 'blocked'):
            return False
    return True


def _subs_for(owner_ids):
    return {s.restaurant_owner_id: s for s in
            RestaurantSubscription.objects.filter(restaurant_owner_id__in=set(owner_ids))}


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def restaurant_by_qr(request):
    """
    Resolve a QR code string to a restaurant.
    GET /api/mobile/restaurants/scan/?code=<qr_code>
    Returns the same restaurant object used by restaurants_list so the
    client can set its X-Restaurant-ID header and proceed to table selection.
    """
    qr_code = request.query_params.get('code', '').strip().rstrip('/')
    if not qr_code:
        return Response({'error': 'QR code is required.'}, status=400)

    try:
        restaurant_obj = Restaurant.objects.select_related(
            'branch_owner', 'main_owner', 'parent_restaurant'
        ).get(qr_code=qr_code)
    except Restaurant.DoesNotExist:
        return Response({'error': 'Invalid QR code. Restaurant not found.'}, status=404)

    owner = restaurant_obj.branch_owner or restaurant_obj.main_owner
    if not owner or not owner.is_active or not restaurant_obj.is_active:
        return Response({'error': 'This restaurant is currently unavailable.'}, status=404)

    # Subscription (branches follow the main restaurant), dates, own branch block
    subs = _subs_for([i for i in (restaurant_obj.main_owner_id, restaurant_obj.branch_owner_id) if i])
    if not _open_for_customers(restaurant_obj, subs):
        return Response({'error': 'This restaurant is temporarily unavailable.'}, status=403)

    logo_url = None
    if restaurant_obj.logo:
        try:
            logo_url = request.build_absolute_uri(restaurant_obj.logo.url)
        except Exception as e:
            logger.warning('Failed to build logo URL for restaurant %s: %s', restaurant_obj.id, e)

    return Response({
        'restaurant': {
            'id': restaurant_obj.id,
            'name': restaurant_obj.name,
            'description': restaurant_obj.description or '',
            'address': restaurant_obj.address or '',
            'logo_url': logo_url,
            'allow_remote_orders': restaurant_obj.allow_remote_orders,
            **_delivery_settings(restaurant_obj),
        }
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def restaurants_list(request):
    """
    Return all active restaurants available for customer ordering.
    Each entry uses `id` (Restaurant.id) as the identifier — clients send this
    as the X-Restaurant-ID header.  No internal User IDs are exposed.
    Only restaurants with an active subscription are returned — mirrors the
    subscription check performed by the web's qr_code_access view and the
    mobile's restaurant_by_qr endpoint.
    """
    restaurants = Restaurant.objects.select_related(
        'branch_owner', 'main_owner', 'parent_restaurant'
    ).order_by('name')

    restaurants = list(restaurants.filter(is_active=True))
    # All subscriptions needed, in one query (no N+1).
    subs = _subs_for([i for r in restaurants for i in (r.main_owner_id, r.branch_owner_id) if i])

    data = []
    for r in restaurants:
        if not _open_for_customers(r, subs):
            continue

        logo_url = None
        if r.logo:
            try:
                logo_url = request.build_absolute_uri(r.logo.url)
            except Exception as e:
                logger.warning('Failed to build logo URL for restaurant %s: %s', r.id, e)

        data.append({
            'id': r.id,          # use this as X-Restaurant-ID
            'name': r.name,
            'description': r.description or '',
            'address': r.address or '',
            'logo_url': logo_url,
            'allow_remote_orders': r.allow_remote_orders,
            **_delivery_settings(r),
        })

    return Response({'restaurants': data})
