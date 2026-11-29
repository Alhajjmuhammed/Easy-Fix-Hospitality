"""
Staff meals: food given to the restaurant's own staff.

A staff meal is an ordinary order (same tables, stations, kitchen flow and stock) with
payment_status='staff_meal' and a StaffMeal record saying who ate it. Because the payment status
is neither unpaid/partial nor paid, every unpaid list, payment screen, bill and "paid" figure
already leaves it out; sales/revenue/tax figures leave it out through exclude_staff_meals() /
NOT_STAFF_MEAL. It never occupies a table and can never be paid.

Who may record one: owners and managers always; cashiers and customer care when the owner
gave their role the "staff_meals" permission.
"""
from django.core.exceptions import ValidationError
from django.db.models import Q

STAFF_MEAL = 'staff_meal'
NOT_STAFF_MEAL = ~Q(payment_status=STAFF_MEAL)
STAFF_MEAL_FEATURE = 'staff_meals'

# Roles that never appear in the "who ate" list
_NOT_STAFF_ROLES = ('customer', 'administrator')


def exclude_staff_meals(qs, prefix=''):
    """Leave staff meals out of a sales/revenue queryset (prefix e.g. 'order__' for payments/items)."""
    return qs.exclude(**{f'{prefix}payment_status': STAFF_MEAL})


def can_record_staff_meal(user):
    if not getattr(user, 'is_authenticated', False) or not getattr(user, 'role', None):
        return False
    role = user.role.name
    if role in ('owner', 'main_owner', 'branch_owner', 'manager'):
        return True
    if role in ('cashier', 'customer_care'):
        return user.has_feature(STAFF_MEAL_FEATURE)
    return False


def _team_owner_ids(user):
    """Owner accounts whose staff belong to this user's restaurant (a main owner: also his branches)."""
    owner = user.get_owner()
    if owner is None:
        return []
    ids = [owner.pk]
    if owner.role and owner.role.name in ('main_owner', 'owner'):
        from restaurant_system.db_utils import managed_owner_ids
        ids += [i for i in managed_owner_ids(owner).values_list('branch_owner', flat=True) if i]
    return ids


def staff_choices(user):
    """Active staff of the user's restaurant for the "who ate" list: [{id, name, role}]."""
    from accounts.models import User
    ids = _team_owner_ids(user)
    if not ids:
        return []
    qs = (User.objects.filter(Q(owner_id__in=ids) | Q(pk__in=ids), is_active=True)
          .exclude(role__name__in=_NOT_STAFF_ROLES).select_related('role')
          .order_by('first_name', 'last_name', 'username').distinct())
    return [{'id': u.pk, 'name': _full_name(u), 'role': _role_label(u)} for u in qs]


def _full_name(u):
    return (f'{u.first_name} {u.last_name}'.strip()) or u.username


def _role_label(u):
    return u.role.name.replace('_', ' ').title() if u.role else ''


def parse_staff_meal(data, user):
    """
    Read the staff-meal fields (web form or app JSON) and check them.
    data keys: staff_id (from the list) or staff_name (typed), staff_role, approved_by (optional).
    Returns a dict ready for StaffMeal, or raises ValidationError with a message for the user.
    """
    from accounts.security_utils import sanitize_plain_text
    if not can_record_staff_meal(user):
        raise ValidationError("You don't have permission to record staff meals.")
    data = data or {}
    staff_id = data.get('staff_id') or None
    role = sanitize_plain_text(str(data.get('staff_role') or ''), max_length=60, single_line=True).strip()
    approved_by = sanitize_plain_text(str(data.get('approved_by') or ''), max_length=150, single_line=True).strip()
    staff = None
    if staff_id not in (None, '', 'other'):
        try:
            staff_id = int(staff_id)
        except (TypeError, ValueError):
            raise ValidationError('Choose a staff member from the list.')
        allowed = {c['id']: c for c in staff_choices(user)}
        typed = sanitize_plain_text(str(data.get('staff_name') or ''), max_length=150, single_line=True).strip()
        if staff_id in allowed:
            from accounts.models import User
            staff = User.objects.get(pk=staff_id)
            name = allowed[staff_id]['name']
            role = role or allowed[staff_id]['role']
        elif typed:
            # e.g. recorded offline for someone no longer on the staff list: keep the name
            name = typed
        else:
            raise ValidationError('Choose a staff member from the list.')
    else:
        name = sanitize_plain_text(str(data.get('staff_name') or ''), max_length=150, single_line=True).strip()
        if not name:
            raise ValidationError("Enter the staff member's full name.")
    return {'staff': staff, 'staff_name': name, 'staff_role': role, 'approved_by': approved_by}


def record_staff_meal(order, info, recorded_by):
    """Attach the StaffMeal record (order already created with payment_status='staff_meal')."""
    from .models import StaffMeal
    return StaffMeal.objects.create(order=order, recorded_by=recorded_by, **info)


def staff_meal_value(subtotal):
    """A staff meal is worth its menu price: no tax or delivery fee is charged to staff."""
    from decimal import Decimal
    from .models import Order
    return Order.compute_total(subtotal, Decimal('0'))
