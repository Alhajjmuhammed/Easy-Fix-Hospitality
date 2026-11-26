from rest_framework.permissions import BasePermission
from rest_framework.exceptions import PermissionDenied


def resolve_subscription_owner(u):
    """
    Return the owner whose RestaurantSubscription governs this user's access:
    owners use their own; branch owners (and their staff) use the main owner of
    the parent restaurant, because a branch has no subscription of its own.
    Returns None for staff with no restaurant assignment.
    """
    role = u.role.name if getattr(u, 'role', None) else None
    if role in ('main_owner', 'owner'):
        return u
    if role == 'branch_owner':
        return _branch_subscription_owner(u)
    direct = getattr(u, 'owner', None)
    if direct is None:
        return None
    if getattr(direct, 'role', None) and direct.role.name == 'branch_owner':
        return _branch_subscription_owner(direct)
    return direct


def _branch_subscription_owner(branch_owner):
    from restaurant.models_restaurant import Restaurant as _R
    branch = _R.objects.filter(branch_owner=branch_owner).first()
    if branch and branch.parent_restaurant:
        return branch.parent_restaurant.main_owner
    return branch_owner


def branch_block_reason(u):
    """
    A branch can be blocked on its own by the system admin ("Block" on the branch owner):
    that stops the branch owner and the branch's staff, while the main restaurant and its
    other branches keep working. A branch has no paid period of its own, so only an
    explicit block counts here — never the dates on the branch's record.
    Returns the reason text, or None when the branch is not blocked.
    """
    role = u.role.name if getattr(u, 'role', None) else None
    if role == 'branch_owner':
        branch_owner = u
    else:
        direct = getattr(u, 'owner', None)
        if direct is None or not getattr(direct, 'role', None) or direct.role.name != 'branch_owner':
            return None
        branch_owner = direct
    from accounts.models import RestaurantSubscription
    sub = RestaurantSubscription.objects.filter(restaurant_owner=branch_owner).first()
    if sub and (sub.is_blocked_by_admin or sub.subscription_status == 'blocked'):
        return f"Branch access blocked: {sub.block_reason or 'Blocked by administrator'}"
    # Branch switched off ("Deactivate" by the system admin or the main owner): its owner
    # and staff stop too. The main restaurant and the other branches are not affected.
    from restaurant.models_restaurant import Restaurant as _R
    branches = _R.objects.filter(branch_owner=branch_owner, parent_restaurant__isnull=False)
    if branches.exists() and not branches.filter(is_active=True).exists():
        return 'This branch has been switched off. Please contact the restaurant owner.'
    return None


def subscription_block_reason(u):
    """
    Why this person may not use the system right now, or None when they may.
    One rule for every way in (web pages, app API, app login, live screens, print queue):
    owners and staff are stopped when their restaurant's subscription is blocked, past its
    end date (+ grace) or not started — branches follow the main restaurant — and when
    their own branch was blocked by the system admin. Customers and admins are never stopped.
    """
    if not getattr(u, 'is_authenticated', False) or u.is_superuser:
        return None
    role = u.role.name if getattr(u, 'role', None) else None
    if role in (None, 'customer', 'administrator'):
        return None
    owner = resolve_subscription_owner(u)
    if not owner:
        if role == 'delivery_rider':
            return None  # "global" rider (no restaurant): delivers for any restaurant
        return 'No restaurant associated with this account. Contact your administrator.'
    from accounts.models import RestaurantSubscription
    sub = RestaurantSubscription.objects.filter(restaurant_owner=owner).first()
    if sub is not None and not sub.is_active:
        if sub.is_blocked_by_admin:
            return f"Restaurant access blocked: {sub.block_reason or 'Blocked by administrator'}"
        return "Your restaurant subscription has expired or is inactive"
    return branch_block_reason(u)


class IsSubscriptionActive(BasePermission):
    """
    Blocks access for restaurant owners and staff whose subscription is
    expired or blocked.  Must run AFTER DRF authentication so request.user
    is the real user (not AnonymousUser).

    Mirrors the logic in subscription_middleware.py but runs inside the DRF
    permission pipeline so it works for token-authenticated mobile API calls.
    """

    def has_permission(self, request, view):
        u = request.user
        if not u.is_authenticated:
            return True  # authentication permission handles unauthenticated users
        reason = subscription_block_reason(u)
        if reason is None:
            return True
        if reason.startswith('No restaurant associated'):
            raise PermissionDenied({'error': reason})
        raise PermissionDenied(detail={'error': 'access_blocked', 'message': reason})


class IsStaffUser(BasePermission):
    """Cashier, Customer Care, Owner, Manager"""
    def has_permission(self, request, view):
        u = request.user
        return u.is_authenticated and (
            u.is_cashier() or u.is_customer_care() or
            u.is_owner() or u.is_main_owner() or
            u.is_branch_owner() or u.is_manager()
        )


class IsPaymentStaff(BasePermission):
    """Users allowed to process payments"""
    def has_permission(self, request, view):
        u = request.user
        return u.is_authenticated and (
            u.is_cashier() or u.is_customer_care() or
            u.is_owner() or u.is_main_owner() or
            u.is_branch_owner() or u.is_manager()
        )


class IsBillStaff(BasePermission):
    """Users allowed to manage bill requests"""
    def has_permission(self, request, view):
        u = request.user
        return u.is_authenticated and (
            u.is_cashier() or u.is_customer_care() or
            u.is_owner() or u.is_main_owner() or
            u.is_branch_owner() or u.is_manager()
        )
