"""Staff meals for the app: the list of staff a meal can be recorded for."""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ..permissions import IsSubscriptionActive


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def staff_meal_staff(request):
    """GET /api/v1/staff-meals/staff/ -> {staff: [{id, name, role}]} (only for people allowed to record)."""
    from orders.staff_meals import can_record_staff_meal, staff_choices
    if not can_record_staff_meal(request.user):
        return Response({'error': "You don't have permission to record staff meals."}, status=403)
    return Response({'staff': staff_choices(request.user)})
