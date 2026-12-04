from django.db import transaction
from django.db.models.signals import post_delete, post_init, post_save
from django.dispatch import receiver

from .models import Order, OrderItem


@receiver(post_init, sender=Order)
def _remember_status(sender, instance, **kwargs):
    # __dict__ lookup: never triggers a query when 'status' was deferred (.only()/.defer()).
    instance._loaded_status = instance.__dict__.get('status')
    instance._loaded_payment_status = instance.__dict__.get('payment_status')


@receiver(post_save, sender=Order)
def _payment_status_changed(sender, instance, created, update_fields=None, **kwargs):
    """Loyalty points follow whether the order is fully paid (earned, or taken back after a void)."""
    if update_fields is not None and 'payment_status' not in update_fields:
        return
    old = None if created else getattr(instance, '_loaded_payment_status', None)
    instance._loaded_payment_status = instance.payment_status
    if old == instance.payment_status or (not created and old is None):
        return
    _stamp_paid_at(instance, old)
    if (instance.payment_status == 'paid' and instance.status == 'pending'
            and not _is_marketplace(instance) and not _customer_remote_order(instance)):
        _confirm_paid_order(instance)
    if instance.payment_status == 'paid' or old == 'paid':
        from cashier.loyalty import sync_order_points  # never raises
        sync_order_points(instance)
    if instance.payment_status == 'paid':
        from .sms import order_paid  # never raises
        order_paid(instance)


def _stamp_paid_at(order, old):
    """paid_at = when the bill closed (fully paid or staff meal); cleared when a void
    reopens it. Written with .update(): no signals, no other field touched."""
    closed = ('paid', 'staff_meal')
    if order.payment_status in closed and old not in closed:
        from django.utils import timezone
        order.paid_at = timezone.now()
    elif order.payment_status not in closed and old in closed:
        order.paid_at = None
    else:
        return
    Order.objects.filter(pk=order.pk).update(paid_at=order.paid_at)


def _is_marketplace(order):
    """EasyFix Marketplace orders are paid before the restaurant sees them; the restaurant must
    still accept or reject them, so they never confirm on payment. Asked from the database
    (the reverse accessor can hold a stale "none" from before the link was created)."""
    try:
        from marketplace_link.models import MarketplaceOrder
    except Exception:
        return False
    return MarketplaceOrder.objects.filter(order_id=order.pk).exists()


def _customer_remote_order(order):
    """A delivery / pickup order the customer placed (and paid) in the app: the restaurant
    still accepts it itself (owner's decision, Dec 2026), so paying does not confirm it.
    Dine-in and staff-entered orders confirm on payment as before."""
    if order.order_type not in ('delivery', 'pickup'):
        return False
    customer = order.ordered_by
    role = getattr(getattr(customer, 'role', None), 'name', None) if customer else None
    return role == 'customer'


def _confirm_paid_order(order):
    """
    A fully paid order that is still Pending becomes Confirmed (Dec 2026, owner's decision):
    most restaurants take the money first and never press Confirm, which left thousands of
    paid orders in Pending. Only the status changes: nothing is printed, stock is the same for
    both statuses, and the table rules are unchanged (a paid order holds no table). Open screens
    and the customer are told after the payment is saved (_announce_auto_confirm).
    The instance is updated too, so a later save() in the same request keeps Confirmed.
    """
    from django.utils import timezone
    now = timezone.now()
    if Order.objects.filter(pk=order.pk, status='pending').update(status='confirmed'):
        Order.objects.filter(pk=order.pk, confirmed_at__isnull=True).update(confirmed_at=now)
        order.status = 'confirmed'
        order._loaded_status = 'confirmed'
        if not order.confirmed_at:
            order.confirmed_at = now
        transaction.on_commit(lambda: _announce_auto_confirm(order.pk), robust=True)


def _announce_auto_confirm(order_id):
    """After the payment is saved: open screens (kitchen, cashier, customer tracking) see
    Confirmed at once, and the customer gets the usual "confirmed" push. No SMS: the customer
    has just had the payment text. Never raises."""
    import logging
    log = logging.getLogger(__name__)
    try:
        order = Order.objects.select_related('ordered_by', 'table_info').get(pk=order_id)
    except Order.DoesNotExist:
        return
    if order.status != 'confirmed':
        return
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        from django.utils import timezone
        layer = get_channel_layer()
        if layer is not None:
            msg = {'type': 'order_status_update', 'order_id': order.id, 'order_number': order.order_number,
                   'status': order.status, 'status_display': order.get_status_display(),
                   'updated_by': 'Payment', 'timestamp': timezone.now().isoformat()}
            async_to_sync(layer.group_send)(f'order_{order.id}', {**msg, 'message': f'Order {order.order_number} confirmed'})
            owner_id = None
            if order.ordered_by:
                owner_id = getattr(order.ordered_by, 'owner_id', None) or (
                    order.ordered_by.id if order.ordered_by.is_owner() else None)
            if not owner_id and order.table_info:
                owner_id = getattr(order.table_info, 'owner_id', None)
            owner_id = owner_id or order.restaurant_owner_id
            if owner_id:
                async_to_sync(layer.group_send)(f'restaurant_{owner_id}', msg)
    except Exception:
        log.warning('Auto-confirm screen update failed for order %s', order_id, exc_info=True)
    try:
        from .push import notify_customer_status
        notify_customer_status(order, 'confirmed')
    except Exception:
        log.warning('Auto-confirm customer push failed for order %s', order_id, exc_info=True)


@receiver(post_save, sender=Order)
def _status_changed(sender, instance, created, update_fields=None, **kwargs):
    if created:
        instance._loaded_status = instance.status
        return
    if update_fields is not None and 'status' not in update_fields:
        return  # status not written — keep the last saved value for the next comparison
    old = getattr(instance, '_loaded_status', None)
    instance._loaded_status = instance.status
    if old is None or old == instance.status:
        return
    from inventory.recipes import stock_group
    if stock_group(old) != stock_group(instance.status):
        # Only moves like confirmed→preparing or served→wasted touch stock; normal kitchen
        # steps (preparing→ready→served) cost nothing extra.
        _sync_recipe_stock(instance)
    from .sms import order_status_changed  # never raises; restaurant chooses which texts
    order_status_changed(instance)
    if getattr(instance, '_skip_status_push', False):
        return  # e.g. the customer cancelled it themselves
    from .push import notify_customer_status
    try:
        notify_customer_status(instance, instance.status)
    except Exception:
        import logging
        logging.getLogger(__name__).warning('Customer status push failed for order %s', instance.pk, exc_info=True)


# ── Recipe stock: ingredients follow the order's status and items ──────────────

def _sync_recipe_stock(order):
    from inventory.recipes import sync_order_stock  # never raises
    sync_order_stock(order)


class _PendingOrders(set):
    """Order ids whose items changed in the current transaction; synced once each after commit."""

    done = False

    def __call__(self):
        self.done = True
        for order_id in list(self):
            _sync_recipe_stock_by_id(order_id)
        self.clear()


@receiver(post_save, sender=OrderItem)
@receiver(post_delete, sender=OrderItem)
def _order_item_changed(sender, instance, origin=None, **kwargs):
    if isinstance(origin, Order):
        return  # the whole order is being deleted: what was used stays used
    from django.db import connection
    if not connection.in_atomic_block:
        _sync_recipe_stock_by_id(instance.order_id)
        return
    # One after-commit callback per transaction (adding 10 items syncs the order once).
    # The callback is gone after a rollback, so look for it instead of remembering it.
    pending = getattr(connection, '_recipe_pending', None)
    if pending is None or pending.done or not any(entry[1] is pending for entry in connection.run_on_commit):
        pending = connection._recipe_pending = _PendingOrders()
        # robust: a failure here must never turn a saved order into an error or skip
        # the kitchen / push callbacks queued after it
        transaction.on_commit(pending, robust=True)
    pending.add(instance.order_id)


def _sync_recipe_stock_by_id(order_id):
    try:
        order = Order.objects.filter(pk=order_id).only('id', 'status').first()
        # Nothing is taken from stock before the kitchen starts, so most item edits need no work
        if order is not None and order.status not in ('pending', 'confirmed', 'cancelled', 'customer_refused'):
            _sync_recipe_stock(order)
    except Exception:
        import logging
        logging.getLogger(__name__).warning('Recipe stock sync failed for order %s', order_id, exc_info=True)
