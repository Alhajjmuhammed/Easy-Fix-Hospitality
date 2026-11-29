"""Shared prefetches for the app's order lists."""
from django.db.models import Prefetch


def pending_bill_requests():
    """
    The table's PENDING bill requests only. The order serializer only looks at pending ones
    (pending_bill_requested / _at), but prefetching 'table_info__bill_requests' loaded every
    bill request the table ever had: lists and sync got slower the longer a restaurant ran.
    Same output, far fewer rows.
    """
    from orders.models import BillRequest
    return Prefetch('table_info__bill_requests', queryset=BillRequest.objects.filter(status='pending'))
