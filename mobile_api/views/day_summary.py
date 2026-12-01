"""
Day summary for the app (Print Day Summary permission):
  GET  /api/v1/reports/day-summary/        -> the day's orders with total, paid and unpaid
  POST /api/v1/reports/day-summary/print/  -> print it on the receipt printer (Windows Print Client)
The app prints the GET result itself when a Bluetooth printer is used.
"""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ..permissions import IsSubscriptionActive
from .helpers import get_restaurant_owner

DENIED = "You don't have permission to print the day summary. Ask the owner to allow it in Roles & Permissions."


def _as_json(s):
    money = ('total', 'paid', 'unpaid', 'staff_meal_value')
    out = {k: (float(v) if k in money else v) for k, v in s.items() if k not in ('orders', 'by_method')}
    out['orders'] = [{k: (float(v) if k in ('total', 'paid', 'balance') else v) for k, v in r.items()}
                     for r in s['orders']]
    out['by_method'] = [{**m, 'amount': float(m['amount'])} for m in s['by_method']]
    return out


def _summary_for(request):
    from orders.day_summary import can_print_day_summary, build_day_summary
    if not can_print_day_summary(request.user):
        return None, Response({'error': DENIED}, status=403)
    owner = get_restaurant_owner(request)
    if owner is None:
        return None, Response({'error': 'Restaurant not found.'}, status=404)
    return (owner, build_day_summary(owner)), None


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def day_summary(request):
    data, error = _summary_for(request)
    if error:
        return error
    return Response(_as_json(data[1]))


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsSubscriptionActive])
def print_day_summary(request):
    data, error = _summary_for(request)
    if error:
        return error
    owner, summary = data
    from orders.day_summary import summary_text, queue_day_summary
    user = request.user
    text = summary_text(summary, printed_by=user.get_full_name() or user.username)
    try:
        queued, client_running = queue_day_summary(owner, text)
    except Exception:
        return Response({'success': False, 'error': 'Could not send the day summary to the printer.'}, status=500)
    if not queued:
        return Response({'success': False, 'error': 'Printing through the restaurant computer is not set up.'})
    msg = ('Day summary sent to the receipt printer.' if client_running else
           'Day summary queued. It prints when the Print Client on the restaurant computer is running.')
    return Response({'success': True, 'message': msg, 'print_client_running': client_running})
